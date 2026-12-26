"""Model files Istota runs itself: which bytes, how to find them, and the one way to fetch them.

A record pins a Hugging Face repository, a commit and the SHA-256 of each file, so
a download is the file that was tested or it is not used. The Hub's own client
checks a download's size and not its digest.

Stdlib only at import. `huggingface_hub` is imported in the fetch, and no runtime
(onnxruntime and the like) is imported here at all, so listing or downloading a
model never loads one.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("istota.local_models")

_REACH_TIMEOUT_SECONDS = 5
_RETRY_AFTER_SECONDS = 300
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

_WHISPER_TOKENIZER = ModelFile(
    "tokenizer.json",
    "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    2_203_239,
)
_WHISPER_VOCABULARY = ModelFile(
    "vocabulary.txt",
    "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
    459_861,
)


def _whisper(
    size: str, memory_gb: float, revision: str, config: ModelFile, weights: ModelFile,
    rest: tuple[ModelFile, ...] = (_WHISPER_TOKENIZER, _WHISPER_VOCABULARY),
) -> LocalModel:
    return LocalModel(
        name=f"whisper-{size}",
        repo=f"Systran/faster-whisper-{size}",
        revision=revision,
        files=(config, weights, *rest),
        use="transcription, any language",
        memory_gb=memory_gb,
    )


#: Smallest first, which is the order transcription steps down through.
WHISPER = (
    _whisper(
        "tiny", 1.0, "d90ca5fe260221311c53c58e660288d3deb8d356",
        ModelFile("config.json", "a73a28cdfe1c43ccc7202fa333d1f89c202477271407ae9a7f19afa52039cac8", 2_249),
        ModelFile("model.bin", "dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1", 75_538_270),
    ),
    _whisper(
        "base", 1.5, "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66",
        ModelFile("config.json", "56a6d8110d311f19c8f0471e562832c7527f146b567275bfca59fcf7c184da9a", 2_309),
        ModelFile("model.bin", "d01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9", 145_217_532),
    ),
    _whisper(
        "small", 2.5, "536b0662742c02347bc0e980a01041f333bce120",
        ModelFile("config.json", "b55496ac7940a7ae47d2c01eab40edfd8701feec1229d9cce3b40014383fb828", 2_370),
        ModelFile("model.bin", "3e305921506d8872816023e4c273e75d2419fb89b24da97b4fe7bce14170d671", 483_546_902),
    ),
    _whisper(
        "medium", 5.0, "08e178d48790749d25932bbc082711ddcfdfbc4f",
        ModelFile("config.json", "3622a2ddc41ec0e0fd4e68c13c6830f03b90c38d89aaad184de02c8c642cf807", 2_257),
        ModelFile("model.bin", "9b45e1009dcc4ab601eff815b61d80e60ce3fd8c74c1a14f4a282258286b51ae", 1_527_906_378),
    ),
    _whisper(
        "large-v3", 10.0, "edaa852ec7e145841d8ffdb056a99866b5f0a478",
        ModelFile("config.json", "a9306624f5ec14270a014b647e5c316b6e03a662c369758d1b90697a7b0655b9", 2_394),
        ModelFile("model.bin", "69f74147e3334731bc3a76048724833325d2ec74642fb52620eda87352e3d4f1", 3_087_284_237),
        (
            ModelFile("preprocessor_config.json", "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711", 340),
            ModelFile("tokenizer.json", "6d8cbd7cd0d8d5815e478dac67b85a26bbe77c1f5e0c6d76d1ce2abc0e5f21ca", 2_480_617),
            ModelFile("vocabulary.json", "c69260f2ab26d659b7c398f9a2b2b48ed0df16c3b47d7326782fd9cba71690c1", 1_068_114),
        ),
    ),
)

COHERE_2B = LocalModel(
    name="cohere-2b",
    repo="handy-computer/cohere-transcribe-2.0-gguf",
    revision="c5ee570b152bafdede71a08da15a10526d889209",
    files=(ModelFile(
        "cohere-transcribe-2.0-Q4_K_M.gguf",
        "27ce7f9d9a69bf00353e8d69a17a4a79f070fad993a3e836ab76514589da8890",
        1_404_711_296,
    ),),
    use="transcription, 14 languages; voice messages with language-detector",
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
    use="transcription, 14 languages; voice messages with language-detector",
    memory_gb=1.1,
)
#: VoxLingua107: which of 107 languages is spoken. Says when a voice message is
#: in a language the Cohere models know.
LANGUAGE_DETECTOR = LocalModel(
    name="language-detector",
    repo="handy-computer/lang-id-voxlingua107-ecapa-gguf",
    revision="e59f0f3847e77723b7d58447ef9456fa0c7e9436",
    files=(ModelFile(
        "lang-id-voxlingua107-ecapa-F16.gguf",
        "1f4f1a8279a3bf6eef63ff1fe2b6e5328adb184d43cacab55557592b6197530e",
        45_299_872,
    ),),
    use="spoken language, for the cohere models",
    memory_gb=0.3,
)

LOCAL_MODELS: dict[str, LocalModel] = {
    model.name: model
    for model in (EMBEDDING, *WHISPER, COHERE_2B, COHERE_NANO, LANGUAGE_DETECTOR)
}


class ModelFileError(RuntimeError):
    """A model file is missing, or is not the pinned one."""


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


def _is_pinned(path: Path, file: ModelFile) -> bool:
    if path.stat().st_size != file.size:
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == file.sha256
