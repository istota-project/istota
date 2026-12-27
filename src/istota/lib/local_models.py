"""Model files Istota runs itself: which bytes, how to find them, and the one way to fetch them.

A record pins a Hugging Face repository, a commit and the SHA-256 of each file, so
a download is the file that was tested or it is not used. The Hub's own client
checks a download's size and not its digest.

An operator can configure a speech model that is not in the registry. Its record
is made from what the Hub says when the id is first used (`resolve`), and kept,
so it is pinned from then on.

Stdlib only at import. `huggingface_hub` is imported in the fetch, and no runtime
(onnxruntime and the like) is imported here at all, so listing or downloading a
model never loads one.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("istota.local_models")

_REACH_TIMEOUT_SECONDS = 5
_RETRY_AFTER_SECONDS = 300
#: What a download leaves free on the disk.
_DISK_SPARE_BYTES = 500_000_000
#: (repo, revision) -> when a download last failed, on the monotonic clock.
_failed_downloads: dict[tuple[str, str], float] = {}


@dataclass(frozen=True)
class ModelFile:
    path: str  # within the repository
    sha256: str
    size: int  # bytes


@dataclass(frozen=True)
class LocalModel:
    name: str
    repo: str
    revision: str  # a commit, never a branch
    files: tuple[ModelFile, ...]
    use: str  # what it does, for a list a person reads
    memory_gb: float  # what loading and running it needs, rounded up
    #: Files of this revision an earlier release loaded and nothing loads now.
    superseded: tuple[str, ...] = ()

    @property
    def size(self) -> int:
        return sum(file.size for file in self.files)


EMBEDDING = LocalModel(
    name="all-MiniLM-L6-v2",
    repo="sentence-transformers/all-MiniLM-L6-v2",
    revision="1110a243fdf4706b3f48f1d95db1a4f5529b4d41",
    files=(
        # The plain export. The quantised ones beside it give different vectors,
        # which would need every stored memory reindexed.
        ModelFile(
            "onnx/model.onnx",
            "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452",
            90_405_214,
        ),
        ModelFile(
            "tokenizer.json",
            "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
            466_247,
        ),
    ),
    use="memory search",
    memory_gb=0.5,
    superseded=("model.safetensors", "pytorch_model.bin"),
)

#: What both Cohere models know, by code and by name. The runtime reports the
#: codes itself; this is for text shown before a model is there.
COHERE_LANGUAGES: dict[str, str] = {
    "ar": "Arabic", "zh": "Chinese", "nl": "Dutch", "en": "English", "fr": "French", "de": "German", "el": "Greek",
    "it": "Italian", "ja": "Japanese", "ko": "Korean", "pl": "Polish", "pt": "Portuguese", "es": "Spanish",
    "vi": "Vietnamese",
}

COHERE_2B = LocalModel(
    name="cohere-2b",
    repo="handy-computer/cohere-transcribe-2.0-gguf",
    revision="c5ee570b152bafdede71a08da15a10526d889209",
    files=(ModelFile(
        "cohere-transcribe-2.0-Q4_K_M.gguf",
        "27ce7f9d9a69bf00353e8d69a17a4a79f070fad993a3e836ab76514589da8890",
        1_404_711_296,
    ),),
    use="speech to text, 14 languages",
    memory_gb=2.0,
)
COHERE_NANO = LocalModel(
    name="cohere-nano",
    repo="handy-computer/cohere-transcribe-2.0-nano-gguf",
    revision="e964315c3683c5c767418452ccce0819f455ac11",
    files=(ModelFile(
        "cohere-transcribe-2.0-nano-Q8_0.gguf",
        "2afb16bce03e75f2c25aefc3dbc0eaba8734a98a6ddb3bba50147d6b6fcbcd89",
        527_797_280,
    ),),
    use="speech to text, 14 languages",
    memory_gb=1.1,
)
#: VoxLingua107: which of 107 languages is spoken. Heard before the speech model,
#: so that a language it does not know is refused by name.
LANGUAGE_DETECTOR = LocalModel(
    name="language-detector",
    repo="handy-computer/lang-id-voxlingua107-ecapa-gguf",
    revision="e59f0f3847e77723b7d58447ef9456fa0c7e9436",
    files=(ModelFile(
        "lang-id-voxlingua107-ecapa-F16.gguf",
        "1f4f1a8279a3bf6eef63ff1fe2b6e5328adb184d43cacab55557592b6197530e",
        45_299_872,
    ),),
    use="which language is spoken, before speech to text",
    memory_gb=0.3,
)

#: What `[transcription] model` can name without a repository, the default first.
SPEECH_MODELS: dict[str, LocalModel] = {model.name: model for model in (COHERE_2B, COHERE_NANO)}

LOCAL_MODELS: dict[str, LocalModel] = {
    model.name: model for model in (EMBEDDING, *SPEECH_MODELS.values(), LANGUAGE_DETECTOR)
}


@dataclass(frozen=True)
class RetiredModel:
    """A model an earlier release downloaded and no release will load again."""

    name: str
    repo: str


RETIRED_MODELS: tuple[RetiredModel, ...] = tuple(
    RetiredModel(f"whisper-{size}", f"Systran/faster-whisper-{size}")
    for size in ("tiny", "base", "small", "medium", "large-v3")
)


class ModelFileError(RuntimeError):
    """A model file is missing, or is not the pinned one."""


@dataclass(frozen=True)
class HubFile:
    """One GGUF file on the Hugging Face Hub, as an operator names it."""

    id: str  # as configured
    repo: str
    path: str
    commit: str | None


_NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_HUB_FILE = re.compile(
    rf"(?P<repo>{_NAME}/{_NAME})/(?P<path>(?:{_NAME}/)*{_NAME}\.gguf)(?:@(?P<commit>[0-9a-f]{{40}}))?"
)

#: Memory a model outside the registry needs beside its weights. The two in the
#: documentation peaked at 0.2 and 0.7 GB over the size of their files.
_MEMORY_OVER_WEIGHTS_GB = 0.7


def parse_speech_model(value: str) -> LocalModel | HubFile | None:
    """What `[transcription] model` names: a model of `SPEECH_MODELS`, a file on
    the Hub, or None for an empty value, which turns transcription off. Raises
    ValueError on anything else. Asks nobody whether the file exists."""
    if not value:
        return None
    if value in SPEECH_MODELS:
        return SPEECH_MODELS[value]
    match = _HUB_FILE.fullmatch(value)
    if match is None:
        raise ValueError(
            f"{value!r} is not a speech model. Use {', '.join(SPEECH_MODELS)}, or a file on Hugging Face "
            "written <owner>/<repository>/<file>.gguf, with @ and a full 40-character commit after it if "
            "you want one version. An empty value turns transcription off"
        )
    return HubFile(value, match["repo"], match["path"], match["commit"])


def _memory_path() -> Path:
    # Beside the cache and not in it: it has to outlive a deleted repository,
    # and the client's own scan warns about a file it does not know.
    from huggingface_hub import constants

    return Path(constants.HF_HOME) / "istota-models.json"


def resolved_models() -> dict[str, LocalModel]:
    """The files outside the registry that were resolved here, by their id.

    The commit an id stood for when it was first used stays the one it means, so
    a repository's owner cannot change what runs by pushing. A record that does
    not parse counts as absent.
    """
    try:
        records = json.loads(_memory_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    found = {}
    for name, record in records.items() if isinstance(records, dict) else ():
        try:
            ref = parse_speech_model(name)
            size, sha256, commit = record["size"], record["sha256"], record["commit"]
            if not isinstance(ref, HubFile) or not isinstance(size, int) or size <= 0:
                continue
            if not re.fullmatch(r"[0-9a-f]{64}", sha256) or not re.fullmatch(r"[0-9a-f]{40}", commit):
                continue
        except (ValueError, KeyError, TypeError):
            continue
        found[name] = _hub_model(ref, commit, sha256, size)
    return found


def _hub_model(ref: HubFile, commit: str, sha256: str, size: int) -> LocalModel:
    return LocalModel(
        name=ref.id, repo=ref.repo, revision=commit, files=(ModelFile(ref.path, sha256, size),),
        use="speech to text", memory_gb=round(size / 1024**3 + _MEMORY_OVER_WEIGHTS_GB, 1),
    )


def resolve(ref: HubFile) -> LocalModel:
    """The file an id stands for, from the record or, once, from the Hub."""
    known = resolved_models().get(ref.id)
    if known is not None:
        return known
    from huggingface_hub import get_hf_file_metadata, hf_hub_url

    metadata = get_hf_file_metadata(
        hf_hub_url(ref.repo, ref.path, revision=ref.commit or "main"), timeout=_REACH_TIMEOUT_SECONDS,
    )
    # The Hub's etag is the SHA-256 for a file in its large-file storage, and a
    # git hash for a small one.
    if not re.fullmatch(r"[0-9a-f]{64}", metadata.etag or "") or not metadata.size:
        raise ModelFileError(f"Hugging Face lists no SHA-256 for {ref.id}, so a download cannot be checked")
    if ref.commit and metadata.commit_hash != ref.commit:
        raise ModelFileError(f"Hugging Face answered with another commit for {ref.id}")
    if not re.fullmatch(r"[0-9a-f]{40}", metadata.commit_hash or ""):
        raise ModelFileError(f"Hugging Face names no commit for {ref.id}")
    model = _hub_model(ref, metadata.commit_hash, metadata.etag, metadata.size)
    with _records_lock():
        models = resolved_models()
        # Another first use may have answered while this one asked the Hub.
        if ref.id in models:
            return models[ref.id]
        _write_records({**models, ref.id: model})
    logger.info("%s is commit %s from now on", ref.id, metadata.commit_hash)
    return model


def forget_resolved(name: str) -> None:
    """Drop the record of an id, so its next download takes the newest commit."""
    with _records_lock():
        models = resolved_models()
        if models.pop(name, None) is not None:
            _write_records(models)


@contextmanager
def _records_lock() -> Iterator[None]:
    """One change to the record at a time, among threads and processes alike."""
    path = _memory_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(f"{path.name}.lock"), "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


def _write_records(models: dict[str, LocalModel]) -> None:
    records = {
        name: {"commit": model.revision, "sha256": model.files[0].sha256, "size": model.files[0].size}
        for name, model in models.items()
    }
    # Under `_records_lock`, so no other writer has this name.
    path = _memory_path()
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(records, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def local_copy(model: LocalModel) -> dict[str, Path] | None:
    """The model's files already on disk, or None when any is missing.

    Presence and size only, never a digest: hashing 1.4 GB costs seconds on
    each voice message, and `fetch_model` hashed the file when it arrived and
    keeps none that failed. Makes no request. Raises ImportError without
    `huggingface_hub`.
    """
    from huggingface_hub import try_to_load_from_cache

    found = {}
    for file in model.files:
        cached = try_to_load_from_cache(model.repo, file.path, revision=model.revision)
        # A cached "no such file" answer is a sentinel object, not a path.
        if not isinstance(cached, str):
            return None
        path = Path(cached)
        if not path.is_file() or path.stat().st_size != file.size:
            return None
        found[file.path] = path
    return found


def model_threads() -> int:
    """How many threads to give a model."""
    if hasattr(os, "sched_getaffinity"):  # not on macOS
        usable = len(os.sched_getaffinity(0))
    else:
        usable = os.cpu_count() or 1
    # A task's CPU quota does not show here, and waiting threads spend it: on a
    # two-core quota, twelve took twice as long as four.
    return min(usable, 4)


def quiet_hub() -> None:
    """Turn off the Hub client's progress bars and warnings in this process,
    for a command whose stderr reaches the model."""
    from huggingface_hub.utils import disable_progress_bars
    from huggingface_hub.utils import logging as hub_logging

    disable_progress_bars()
    hub_logging.set_verbosity_error()


def fetch_model(model: LocalModel, *, download: bool = True) -> dict[str, Path]:
    """Each of the model's files on disk, checked, keyed by its repository path.

    A cached file with the right digest is used without a request. A missing or
    altered one is downloaded, and checked before it is returned. With
    `download=False` it raises `ModelFileError` instead, which is how to ask
    whether a model is here. A failed download raises what the Hub client raised,
    and for five minutes after it this process raises `ModelFileError` without
    trying again; a good local copy is still used at once. An install without
    `huggingface_hub` raises ImportError.
    """
    return {file.path: _fetch_file(model, file, download) for file in model.files}


def _fetch_file(model: LocalModel, file: ModelFile, download: bool) -> Path:
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    label = f"{model.repo}/{file.path}"
    cached = None
    try:
        cached = Path(hf_hub_download(
            model.repo, file.path, revision=model.revision, local_files_only=True,
        ))
    except LocalEntryNotFoundError:
        pass
    if cached is not None and _is_pinned(cached, file):
        return cached

    problem = "is not in the local cache" if cached is None else "does not match its pinned SHA-256"
    if not download:
        raise ModelFileError(f"{label} {problem}")
    key = (model.repo, model.revision)
    failed_at = _failed_downloads.get(key)
    if failed_at is not None and time.monotonic() - failed_at < _RETRY_AFTER_SECONDS:
        raise ModelFileError(f"{label} {problem}, and a download failed in the last few minutes")
    try:
        fetched = _download(model, file, label, problem, replace=cached is not None)
    except Exception:
        _failed_downloads[key] = time.monotonic()
        raise
    _failed_downloads.pop(key, None)
    return fetched


def _download(
    model: LocalModel, file: ModelFile, label: str, problem: str, *, replace: bool,
) -> Path:
    from huggingface_hub import get_hf_file_metadata, hf_hub_download, hf_hub_url

    _check_disk_space(file, label)
    logger.info("%s %s, downloading %d MB", label, problem, file.size // 1_000_000)
    # One short request first. The download itself retries a silent server for
    # over six minutes, and the caller may be holding up a reply.
    get_hf_file_metadata(
        hf_hub_url(model.repo, file.path, revision=model.revision),
        timeout=_REACH_TIMEOUT_SECONDS,
    )
    fetched = Path(hf_hub_download(
        # Without the force the client would hand back the altered copy.
        model.repo, file.path, revision=model.revision, force_download=replace,
    ))
    if not _is_pinned(fetched, file):
        # Left in the cache it would have the right name, and `local_copy` does
        # not hash.
        fetched.resolve().unlink(missing_ok=True)
        fetched.unlink(missing_ok=True)
        raise ModelFileError(f"{label} was downloaded and does not match its pinned SHA-256")
    return fetched


def _check_disk_space(file: ModelFile, label: str) -> None:
    from huggingface_hub import constants

    folder = Path(constants.HF_HUB_CACHE)
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    free = shutil.disk_usage(folder).free
    if free < file.size + _DISK_SPARE_BYTES:
        raise ModelFileError(
            f"{label} is {file.size / 1e9:.1f} GB and the disk under {folder} has {free / 1e9:.1f} GB free. "
            f"It needs {_DISK_SPARE_BYTES / 1e9:.1f} GB more than the file"
        )


def _is_pinned(path: Path, file: ModelFile) -> bool:
    if path.stat().st_size != file.size:
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == file.sha256
