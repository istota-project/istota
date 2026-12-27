"""One OCR pass over one image file, in the confined decode child.

`image_attachments` calls this for every attachment, and the `ocr` command for
the file it is pointed at. The child (`sandbox/decode_worker.py`) opens the image
and runs Tesseract over it (`lib/ocr_leaf.py`), so the pixels and a wedged
Tesseract stay in a process that can reach nothing and is killed at the deadline.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from typing import TYPE_CHECKING

from istota.sandbox import decode_worker

if TYPE_CHECKING:
    from istota.config import Config

__all__ = ["DEFAULT_TIMEOUT_SECONDS", "ocr_image_out_of_process", "ocr_text"]

logger = logging.getLogger("istota.transcribe_out_of_process")

# The whole automatic-OCR pass shares one 60-second deadline, so this default
# is the caller's *total* budget rather than a per-image one. `prepare_image_
# attachments` hands each call what is left of it, which is why nothing here
# tries to divide anything up.
DEFAULT_TIMEOUT_SECONDS = 60.0

#: What one page of text may weigh on its way back.
_MAX_OUTPUT_BYTES = 4 * 1024 * 1024

_ERRORS = {
    "ocr_missing": "pytesseract not installed. Install with: uv sync --extra transcribe",
    "tesseract_missing": (
        "tesseract is not installed or it's not in your PATH. "
        "See README file for more information."
    ),
    "tesseract_failed": "Tesseract failed on this image",
    "unidentified": "cannot identify image file",
    "too_many_pixels": "the image has too many pixels",
    "bomb": "the image has too many pixels",
    "memory": "the image needs too much memory",
    "decoder_missing": "Pillow is not installed",
    "unconfined": "the server cannot confine an image decoder, so none runs",
    "busy": "the server was busy with other images",
}


def ocr_image_out_of_process(
    path: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    *,
    preprocess: bool = False,
    languages: Sequence[str] = (),
    config: "Config | None" = None,
) -> dict:
    """OCR `path` and return the `ocr` command's result.

    `languages` is the codes of `i18n.document_languages.resolve`; none is
    Tesseract's default, English.

    A dict carrying `status` of `"ok"` or `"error"`, and on success `text`,
    `confidence` and `word_count`. Never raises: the caller treats OCR as
    best-effort context beside an image the model can see for itself.
    """
    try:
        params = {"words": True, "preprocess": preprocess, "languages": list(languages)}
        fields = _read(path, params, timeout, config)
        confidence = decode_worker.field(fields, "confidence", (int, float))
        words = decode_worker.field(fields, "word_count", int)
        if not 0 <= confidence <= 1 or words < 0:
            raise decode_worker.DecodeError("protocol")
        return {
            "status": "ok", "text": _text(fields), "confidence": confidence,
            "word_count": words,
        }
    except FileNotFoundError:
        return {"status": "error", "error": f"Image not found: {path}"}
    except decode_worker.DecodeError as exc:
        return {"status": "error", "error": _message(exc, timeout)}
    except Exception as exc:  # noqa: BLE001 - the contract above
        logger.warning("OCR failed: %s", type(exc).__name__)
        return {"status": "error", "error": f"OCR failed ({type(exc).__name__})"}


def ocr_text(
    path: str, timeout: float, *, languages: Sequence[str] = (), config: "Config | None" = None,
) -> str:
    """Tesseract's plain text of `path`. Raises `DecodeError` or `OSError`."""
    params = {"words": False, "preprocess": False, "languages": list(languages)}
    return _text(_read(path, params, timeout, config))


def _read(path: str, params: dict, timeout: float, config: "Config | None") -> dict:
    # Never a device or a FIFO: `O_NONBLOCK` opens one without waiting for the
    # other end, and the decoder is fed the size `fstat` reports, which is zero.
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        return decode_worker.decode(
            "ocr", fd, params, timeout=timeout, max_output=_MAX_OUTPUT_BYTES, config=config,
        ).fields
    finally:
        os.close(fd)


def _text(fields: dict) -> str:
    # JSON can spell a lone surrogate, which nothing downstream can encode.
    return decode_worker.field(fields, "text", str).encode("utf-8", "replace").decode("utf-8")


def _message(exc: decode_worker.DecodeError, timeout: float) -> str:
    if exc.code == "timeout":
        return f"OCR timed out after {timeout:.0f}s"
    return _ERRORS.get(exc.code) or f"the image could not be read ({exc.name or exc.code})"
