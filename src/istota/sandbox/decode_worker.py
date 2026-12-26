"""Decoding an image somebody else made, in a child that can reach nothing.

A picture from a chat, a mail or a page is parsed by C libraries, and the
processes that need its pixels hold everyone's credentials. So the bytes go to
a child (`decode_child`) that starts with an empty environment (`child_env`),
and what comes back is a re-encoded picture or a fixed error code (ISSUE-1506).

**On Linux with `[security] sandbox_enabled` the child runs in a namespace**
(`system_namespace`) with the system directories, the interpreter and the
source tree read-only: no network, no state directory, no workspace, no
`/proc`, its own process IDs. Where that namespace cannot be made nothing is
decoded: the answer is `unconfined`, never a decode in this process or in an
unconfined child. That is also why the web container decodes nothing itself
(`webui/avatar_requests`). With the sandbox off, or on a Mac checkout, it is the
same child without the namespace.

**The answer is untrusted.** A caller gets blobs whose signature and header
size were checked against what the child claimed and against the caller's own
limits, with no decode here. A field is used only after `field` or `size_field` has
checked its type.

**Bounds.** One deadline covers waiting for a slot and the child, which is
killed at it and has an alarm of its own. An answer over the caller's cap is
refused. On Linux each operation has an address-space cap
(`decode_child.MEMORY_BYTES`), which macOS does not honour. `MAX_CHILDREN` run
at once in one process, whatever the number of tasks and images, and OCR leaves
one of those slots to the rest.
"""

from __future__ import annotations

import builtins
import logging
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib import image_sniff
from istota.sandbox import child_pipe, decode_child
from istota.sandbox.child_env import clean_env
from istota.sandbox.system_namespace import wrap

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

__all__ = [
    "Answer", "DecodeError", "MAX_CHILDREN", "decode", "field", "image_blob",
    "must_confine", "size_field",
]

#: Children alive at once in this process. Several tasks may each carry twenty
#: pictures, and a full-size one takes a few hundred MB while it is decoded.
MAX_CHILDREN = 4
_slots = threading.BoundedSemaphore(MAX_CHILDREN)
#: Tesseract may take a minute, so one slot is always left to the operations
#: that take a second.
_ocr_slots = threading.BoundedSemaphore(MAX_CHILDREN - 1)
#: The longest wait after which a child that ran out of time is still its
#: file's fault, as a share of the caller's deadline.
_FAIR_WAIT = 0.1

#: A source is held in memory while it waits for a slot.
MAX_SOURCE_BYTES = 512 * 1024 * 1024

#: What the loader needs under `/etc`, and Debian's alternatives links.
_ETC = ("/etc/ld.so.cache", "/etc/alternatives")

_CHUNK = 256 * 1024


class DecodeError(Exception):
    """No picture. `code` is one of `decode_child.ERRORS`, or the parent's own:

    `unconfined` (no namespace where one is required), `start`, `busy` (no free
    slot before the deadline), `timeout`, `too_large` (more output than the
    caller takes), `crashed` (an exit with no answer) and `protocol` (an answer
    that is not one, or that claims what its bytes do not hold).

    `name` is the class of the exception the decoder raised where that is a
    built-in one, and `fields` what the child reported with the code.
    """

    def __init__(self, code: str, name: str = "", fields: dict | None = None):
        super().__init__(code)
        self.code = code
        self.name = name
        self.fields = fields or {}


#: Codes that say something about this host or this moment, not about the file.
HOST_CODES = frozenset({"unconfined", "start", "busy", "decoder_missing"})


@dataclass(frozen=True)
class Answer:
    fields: dict
    blobs: list[bytes]


def must_confine(config: "Config | None" = None) -> bool:
    """Whether a decode in this process has to be in a namespace.

    `config` None is a caller with no loaded config, such as a skill CLI: the
    file it was pointed at is read, and an unreadable one requires it.
    """
    if not sys.platform.startswith("linux"):
        return False
    if config is None:
        from istota.config import load_config

        path = os.environ.get("ISTOTA_CONFIG_PATH", "")
        try:
            config = load_config(Path(path) if path else None)
        except Exception as exc:  # noqa: BLE001 - unknown is not "off"
            logger.warning("decode.config_unreadable error=%s", type(exc).__name__)
            return True
    return bool(config.security.sandbox_enabled)


def decode(
    op: str,
    source: bytes | int,
    params: dict,
    *,
    timeout: float,
    max_output: int,
    config: "Config | None" = None,
) -> Answer:
    """Run `decode_child`'s `op` on `source`, bytes or an open descriptor.

    A descriptor is read from its start up to the size it has now, and is
    neither moved nor closed. It is read before a slot is taken, since a file
    on a stalled mount must not hold one. Raises `DecodeError`, and `OSError`
    where the descriptor cannot be read.
    """
    data = _read(source) if isinstance(source, int) else source
    started = time.monotonic()
    deadline = started + timeout
    env = clean_env(decode_child.ENVIRONMENT.get(op, ()), **decode_child.FIXED_ENVIRONMENT)
    argv = _command(op, timeout, must_confine(config), env)
    held = _take_slots(op, deadline)
    waited = time.monotonic() - started
    try:
        raw = child_pipe.exchange(
            argv, iter((decode_child.pack(params), data)),
            env=env, cap=max_output, timeout=max(0.0, deadline - time.monotonic()),
        )
    except child_pipe.ChildError as exc:
        code = _PIPE_CODES[type(exc)]
        if code == "timeout" and waited > timeout * _FAIR_WAIT:
            code = "busy"
        # How the decoder ended is the interesting half of a crash.
        logger.warning("decode.%s op=%s detail=%s", code, op, exc)
        raise DecodeError(code) from None
    finally:
        for slots in held:
            slots.release()
    return _parse(raw)


def _take_slots(op: str, deadline: float) -> list[threading.BoundedSemaphore]:
    held: list[threading.BoundedSemaphore] = []
    for slots in (_ocr_slots, _slots) if op == "ocr" else (_slots,):
        if not slots.acquire(timeout=max(0.0, deadline - time.monotonic())):
            for taken in held:
                taken.release()
            logger.warning("decode.busy op=%s", op)
            raise DecodeError("busy")
        held.append(slots)
    return held


_PIPE_CODES = {
    child_pipe.ChildNotStarted: "start",
    child_pipe.ChildTimeout: "timeout",
    child_pipe.ChildTooLarge: "too_large",
    child_pipe.ChildFailed: "crashed",
}


def _command(op: str, timeout: float, confine: bool, env: dict[str, str]) -> list[str]:
    tail = [
        "-I", "-m", "istota.sandbox.decode_child", op, str(max(1, math.ceil(timeout))),
    ]
    if not confine:
        return [sys.executable, *tail]
    from istota import executor

    source_tree, venv = executor._source_and_venv_paths()
    # Each at the path it has here: the interpreter and the editable install
    # name theirs absolutely.
    runtime = [Path(p) for p in (venv, source_tree, *executor.python_base_prefix_binds())]
    wrapped = wrap(
        [str(executor.sandbox_interpreter()), *tail],
        [(path, path, False) for path in runtime if path.exists()],
        chdir="/tmp", env=env, etc=_ETC,
    )
    if wrapped is None:
        logger.error(
            "decode.unconfined: [security] sandbox_enabled is on and no namespace "
            "can be made here, so nothing is decoded"
        )
        raise DecodeError("unconfined")
    return wrapped


def _read(fd: int) -> bytes:
    size = os.fstat(fd).st_size
    if size > MAX_SOURCE_BYTES:
        raise DecodeError("too_large")
    data = bytearray()
    while len(data) < size:
        chunk = os.pread(fd, min(_CHUNK, size - len(data)), len(data))
        if not chunk:
            break
        data += chunk
    return bytes(data)


# --------------------------------------------------------------------------
# reading an answer nobody vouches for
# --------------------------------------------------------------------------


def _parse(raw: bytes) -> Answer:
    try:
        header, rest = decode_child.unpack(raw)
    except (ValueError, RecursionError):
        raise DecodeError("protocol") from None
    fields = header.get("fields")
    if not isinstance(fields, dict):
        raise DecodeError("protocol")
    if header.get("ok") is not True:
        error, name = header.get("error"), header.get("name")
        if not isinstance(error, str) or error not in decode_child.ERRORS:
            raise DecodeError("protocol")
        raise DecodeError(error, _builtin_exception_name(name), fields)
    lengths = header.get("blobs")
    if not isinstance(lengths, list) or not all(_is_int(n) and n > 0 for n in lengths):
        raise DecodeError("protocol")
    if sum(lengths) != len(rest):
        raise DecodeError("protocol")
    blobs, offset = [], 0
    for length in lengths:
        blobs.append(bytes(rest[offset : offset + length]))
        offset += length
    return Answer(fields, blobs)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _builtin_exception_name(name: object) -> str:
    """`name` where it is a built-in exception's, else an empty string."""
    if not isinstance(name, str):
        return ""
    kind = getattr(builtins, name, None)
    return name if isinstance(kind, type) and issubclass(kind, BaseException) else ""


def field(fields: dict, name: str, kind: "type | tuple[type, ...]"):
    """`fields[name]`, which has to be a `kind`. An int is never a bool."""
    value = fields.get(name)
    if not isinstance(value, kind) or (kind is not bool and isinstance(value, bool)):
        raise DecodeError("protocol")
    return value


def size_field(fields: dict, name: str) -> tuple[int, int]:
    """A `[width, height]` pair of positive numbers."""
    value = field(fields, name, list)
    if len(value) != 2 or not all(_is_int(n) and 0 < n < 1 << 31 for n in value):
        raise DecodeError("protocol")
    return value[0], value[1]


def image_blob(answer: Answer, index: int, media_type: str, size: tuple[int, int]) -> bytes:
    """Blob `index`, whose own header has to say it is `media_type` at `size`."""
    if index >= len(answer.blobs):
        raise DecodeError("protocol")
    blob = answer.blobs[index]
    if (
        image_sniff.sniff_raster(blob[: image_sniff.SNIFF_BYTES]) != media_type
        or image_sniff.image_dimensions(blob) != tuple(size)
    ):
        raise DecodeError("protocol")
    return blob
