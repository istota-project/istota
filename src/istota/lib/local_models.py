"""Model files Istota runs itself: which bytes, and the one way to fetch them.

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
)

LOCAL_MODELS: dict[str, LocalModel] = {model.name: model for model in (EMBEDDING,)}


class ModelFileError(RuntimeError):
    """A model file is missing, or is not the pinned one."""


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
        raise ModelFileError(f"{label} was downloaded and does not match its pinned SHA-256")
    return fetched


def _is_pinned(path: Path, file: ModelFile) -> bool:
    if path.stat().st_size != file.size:
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == file.sha256
