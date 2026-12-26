"""One GIF-as-MP4 to one staged JPEG of its frames (ISSUE-647).

The clip is decoded in the confined child (`sandbox/decode_worker.py`, with
`lib/gif_frames.py` choosing and tiling the frames), on the inbound worker thread
before the batch's write lock is taken, never under it.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

from istota.lib import gif_frames
from istota.sandbox import decode_worker

if TYPE_CHECKING:
    from istota.config import Config

__all__ = ["DEFAULT_TIMEOUT_SECONDS", "ERROR_CODES", "extract_frames"]

logger = logging.getLogger(__name__)

#: The inbound worker is serial, so this bounds how long one GIF can hold
#: every message behind it.
DEFAULT_TIMEOUT_SECONDS = 20.0
_MAX_OUTPUT_BYTES = 8 * 1024 * 1024

#: Every reason a GIF gives no still.
ERROR_CODES = gif_frames.REFUSALS | {
    "decoder_missing", "write_failed", "timed_out", "no_result",
}


def extract_frames(
    src: str,
    dest: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    config: "Config | None" = None,
) -> str | None:
    """Tile the frames of *src* into a new JPEG at *dest*.

    `None` on success, else one of `ERROR_CODES`. Never raises.
    """
    try:
        still = _decode(src, timeout, config)
    except decode_worker.DecodeError as exc:
        reason = exc.fields.get("reason")
        if exc.code == "clip" and isinstance(reason, str) and reason in gif_frames.REFUSALS:
            return reason
        logger.warning("whatsapp.gif.no_still code=%s", exc.code)
        return {
            "timeout": "timed_out", "busy": "timed_out", "decoder_missing": "decoder_missing",
        }.get(exc.code, "no_result")
    except Exception as exc:  # noqa: BLE001 - a failed decode costs the GIF alone
        logger.warning("whatsapp.gif.failed: %s", type(exc).__name__)
        return "no_result"
    try:
        out = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(out, "wb") as handle:
            handle.write(still)
    except OSError:
        return "write_failed"
    return None


def _decode(src: str, timeout: float, config: "Config | None") -> bytes:
    fd = os.open(src, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        answer = decode_worker.decode(
            "clip", fd, {}, timeout=timeout, max_output=_MAX_OUTPUT_BYTES, config=config,
        )
    finally:
        os.close(fd)
    size = decode_worker.size_field(answer.fields, "size")
    if max(size) > gif_frames.CELL_EDGE * 2:
        raise decode_worker.DecodeError("protocol")
    return decode_worker.image_blob(answer, 0, "image/jpeg", size)
