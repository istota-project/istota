"""The admin browser console: tickets, the relay count and the close codes.

An admin opens a user's live browser from Admin > Browsers. The ticket route
redeems a step-up proof and mints a ticket here; the websocket relay redeems
the ticket, since a websocket has no request body to carry a proof, and then
copies RFB bytes between the page and the user's x11vnc Unix socket.

x11vnc asks for the install's VNC password (#1245). The relay answers it with
the copy compose mounts on `web`, and offers the page no authentication, so the
password never reaches the admin's browser (#1268). Both handshakes are RFB
3.8, which x11vnc and noVNC both open with; after them the relay copies bytes.

Both stores are process memory: the web service runs one uvicorn process, and
a restart losing a 60-second ticket costs one more step-up.
"""

from __future__ import annotations

import asyncio
import base64
import errno
import logging
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Awaitable, Callable, NamedTuple

from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
from cryptography.hazmat.primitives.ciphers import Cipher, modes

from istota.lib.browser_console import console_socket_name
from istota.lib.unix_connect import connect_no_follow

logger = logging.getLogger(__name__)

CONSOLE_DIR = Path(os.environ.get("ISTOTA_BROWSER_CONSOLE_DIR") or "/run/istota-browser-console")

TICKET_TTL_SECONDS = 60
MAX_TICKETS = 64
MAX_RELAYS = 8


class _Ticket(NamedTuple):
    admin: str
    session_id: str
    target: str
    expires_at: float


class TicketStore:
    """Single-use console tickets, bound to the admin and session that minted them."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, _Ticket] = {}

    def mint(self, admin: str, session_id: str, target: str) -> str:
        ticket = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        now = self._clock()
        with self._lock:
            expired = [key for key, held in self._tickets.items() if held.expires_at <= now]
            for key in expired:
                del self._tickets[key]
            # Insertion order is mint order, so the first key is the oldest.
            while len(self._tickets) >= MAX_TICKETS:
                del self._tickets[next(iter(self._tickets))]
            self._tickets[ticket] = _Ticket(admin, session_id, target, now + TICKET_TTL_SECONDS)
        return ticket

    def redeem(self, ticket: str, admin: str, session_id: str) -> str | None:
        """The target user id, or None. The ticket is gone after any attempt."""
        with self._lock:
            held = self._tickets.pop(ticket, None)
        if held is None or held.expires_at <= self._clock():
            return None
        if not secrets.compare_digest(held.admin.encode(), admin.encode()):
            return None
        if not secrets.compare_digest(held.session_id.encode(), session_id.encode()):
            return None
        return held.target


class RelayCounter:
    """The open relays in this process, capped at `MAX_RELAYS`.

    The ticket route reads `full()` to refuse before the step-up is spent;
    the relay takes a slot with `try_acquire()` and gives it back on close.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._open = 0

    def full(self) -> bool:
        with self._lock:
            return self._open >= MAX_RELAYS

    def try_acquire(self) -> bool:
        with self._lock:
            if self._open >= MAX_RELAYS:
                return False
            self._open += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._open = max(0, self._open - 1)


TICKETS = TicketStore()
RELAYS = RelayCounter()


class CloseCode(NamedTuple):
    when: str
    retry: bool


CLOSE_NORMAL = 1000
CLOSE_ERROR = 1011
CLOSE_BAD_FRAME = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_NOT_RUNNING = 4404
CLOSE_TIME_LIMIT = 4408
CLOSE_TOO_MANY = 4429
CLOSE_VNC_REFUSED = 4502

# The codes the relay sends. 1005 and 1006 are seen only by the page, which
# holds the wording for every row in `web/src/lib/admin/browsers/consoleClose.ts`.
CLOSE_CODES: dict[int, CloseCode] = {
    CLOSE_NORMAL: CloseCode("x11vnc ended the stream", retry=True),
    CLOSE_ERROR: CloseCode("unexpected relay error, or a connect or x11vnc handshake "
                                "that timed out or met a full backlog", retry=True),
    CLOSE_BAD_FRAME: CloseCode("no ticket text frame within 5s, or malformed; or a page "
                               "handshake that is not RFB 3.8 with no authentication", retry=True),
    CLOSE_UNAUTHORIZED: CloseCode("ticket unknown, expired, used or for another session; "
                                  "or the periodic re-check failed", retry=False),
    CLOSE_FORBIDDEN: CloseCode("not signed in, not admin, or bad origin", retry=False),
    CLOSE_NOT_RUNNING: CloseCode("no socket for this user, refused, not a socket, or a symlink", retry=False),
    CLOSE_TIME_LIMIT: CloseCode("the one-hour limit", retry=True),
    CLOSE_TOO_MANY: CloseCode("relay cap reached", retry=True),
    CLOSE_VNC_REFUSED: CloseCode("the relay could not sign in to x11vnc: no VNC password "
                                 "to answer with, x11vnc refused it, or no security type "
                                 "the relay speaks", retry=False),
}


# ---- The relay ----
#
# Module constants rather than parameters, so tests patch them.
TICKET_WAIT_SECONDS = 5.0
MAX_TICKET_LENGTH = 128
CONNECT_TIMEOUT_SECONDS = 5.0
RECHECK_SECONDS = 30.0
LIFETIME_SECONDS = 3600.0
READ_SIZE = 64 * 1024
PAGE_CLOSE_WAIT_SECONDS = 1.0

# A connect failing with one of these means nothing is listening for this user.
# Anything else (a timeout, EAGAIN on a full backlog) is worth a retry.
_NOT_RUNNING_ERRNOS = frozenset({errno.ENOENT, errno.ECONNREFUSED, errno.ENOTSOCK, errno.ELOOP})


def _id(value: str | None) -> str:
    return "-" if value is None else repr(value)


def log_refused(admin: str | None, target: str | None, code: int | str) -> None:
    """A close code from the relay, or the `error` of a ticket-route refusal."""
    logger.info("browser_console_refused admin=%s user=%s code=%s", _id(admin), _id(target), code)


async def read_ticket(websocket) -> str | None:
    """The first frame, if it is a text frame of ticket length within the wait."""
    try:
        message = await asyncio.wait_for(websocket.receive(), TICKET_WAIT_SECONDS)
    except asyncio.TimeoutError:
        return None
    if message.get("type") != "websocket.receive":
        return None
    text = message.get("text")
    if not isinstance(text, str) or not text or len(text) > MAX_TICKET_LENGTH:
        return None
    return text


def _connect_blocking(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        # The timeout is on the socket, not a wait_for around the thread, so a
        # connect that lands late is closed here rather than leaked. With it set,
        # a full x11vnc backlog fails fast with EAGAIN rather than waiting.
        sock.settimeout(CONNECT_TIMEOUT_SECONDS)
        connect_no_follow(sock, str(path))
        sock.setblocking(False)
    except BaseException:
        sock.close()
        raise
    return sock


def _not_running(exc: OSError) -> bool:
    if isinstance(exc, (BlockingIOError, TimeoutError)):
        return False
    return exc.errno in _NOT_RUNNING_ERRNOS


async def _connect(target: str) -> socket.socket:
    # A thread, so the connect and its lstat stay off the event loop.
    return await asyncio.to_thread(_connect_blocking, CONSOLE_DIR / console_socket_name(target))


class _ClientClosed(Exception):
    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


class _PageGone(Exception):
    """A send to the page failed: it closed while screen updates were going out."""


# ---- RFB authentication ----
#
# The secret file compose mounts on `web`. `istota-secrets` exports none of it,
# so the password is in no process's environment unless `.env` set one.
VNC_PASSWORD_FILE = Path("/run/secrets/istota_browser_vnc_password")
HANDSHAKE_SECONDS = 10.0
RFB_VERSION = b"RFB 003.008\n"
SECURITY_NONE = 1
SECURITY_VNC_AUTH = 2
MAX_REASON_LENGTH = 1024


class _VncRefused(Exception):
    """The relay could not sign in to x11vnc. The message is safe to log."""


class _PageHandshakeFailed(Exception):
    """The page did not answer RFB 3.8 with no authentication."""


def vnc_password() -> str | None:
    """The password x11vnc was started with, picked as the browser's entrypoint
    picks it: `VNC_PASSWORD` when set, else the secret file. None when neither
    holds one."""
    from_env = os.environ.get("VNC_PASSWORD", "")
    if from_env:
        return from_env
    try:
        text = VNC_PASSWORD_FILE.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    # The entrypoint reads it with `$(cat …)`, which drops trailing newlines alone.
    return text.rstrip("\n") or None


def _reverse_bits(byte: int) -> int:
    reversed_byte = 0
    for _ in range(8):
        reversed_byte = (reversed_byte << 1) | (byte & 1)
        byte >>= 1
    return reversed_byte


def vnc_auth_response(password: str, challenge: bytes) -> bytes:
    """VNC authentication's answer: the 16-byte challenge under single DES,
    keyed by the password's first eight bytes, NUL-padded, each byte's bits
    reversed (RFC 6143 7.2.2, and the bit order every VNC server uses)."""
    raw = password.encode("utf-8")[:8].ljust(8, b"\0")
    key = bytes(_reverse_bits(byte) for byte in raw)
    # TripleDES with three equal keys is single DES, which cryptography no
    # longer offers on its own.
    encryptor = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()
    return encryptor.update(challenge) + encryptor.finalize()


async def _read_reason(reader: asyncio.StreamReader) -> str:
    length = int.from_bytes(await reader.readexactly(4), "big")
    reason = await reader.readexactly(min(length, MAX_REASON_LENGTH))
    return reason.decode("utf-8", "replace")


def _rfb_version(banner: bytes) -> tuple[int, int] | None:
    if len(banner) != 12 or not banner.startswith(b"RFB ") or banner[7:8] != b"." \
            or not banner.endswith(b"\n"):
        return None
    major, minor = banner[4:7], banner[8:11]
    if not (major.isdigit() and minor.isdigit()):
        return None
    return int(major), int(minor)


async def sign_in_to_vnc(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """RFB 3.8 as a client, up to x11vnc's SecurityResult; raises `_VncRefused`.

    What x11vnc sends after it, the ServerInit onward, stays in `reader` for
    the copy. A server offering no authentication is taken as it is: then there
    is no password to keep from the page.
    """
    version = _rfb_version(await reader.readexactly(12))
    if version is None or version < (3, 8):
        raise _VncRefused("x11vnc does not speak RFB 3.8")
    writer.write(RFB_VERSION)
    await writer.drain()

    count = (await reader.readexactly(1))[0]
    if count == 0:
        raise _VncRefused(f"x11vnc refused the connection: {await _read_reason(reader)!r}")
    offered = await reader.readexactly(count)
    if SECURITY_NONE in offered:
        writer.write(bytes([SECURITY_NONE]))
        await writer.drain()
    elif SECURITY_VNC_AUTH in offered:
        password = await asyncio.to_thread(vnc_password)
        if password is None:
            raise _VncRefused("no VNC password to answer x11vnc with")
        writer.write(bytes([SECURITY_VNC_AUTH]))
        await writer.drain()
        challenge = await reader.readexactly(16)
        writer.write(vnc_auth_response(password, challenge))
        await writer.drain()
    else:
        raise _VncRefused(f"x11vnc offers no security type the relay speaks: {list(offered)}")

    result = int.from_bytes(await reader.readexactly(4), "big")
    if result != 0:
        raise _VncRefused(f"x11vnc refused the password: {await _read_reason(reader)!r}")


class _PageBytes:
    """The page's binary frames as a byte stream, read by count in the handshake."""

    def __init__(self, websocket):
        self._websocket = websocket
        self._buffer = bytearray()

    async def read(self, size: int) -> bytes:
        while len(self._buffer) < size:
            message = await self._websocket.receive()
            if message["type"] == "websocket.disconnect":
                raise _ClientClosed(message.get("code") or 1005)
            data = message.get("bytes")
            if data:
                self._buffer += data
        taken = bytes(self._buffer[:size])
        del self._buffer[:size]
        return taken

    def rest(self) -> bytes:
        return bytes(self._buffer)


async def offer_no_auth(websocket, page: _PageBytes) -> None:
    """RFB 3.8 as a server to the page, offering only None; raises
    `_PageHandshakeFailed` on any other answer."""
    await websocket.send_bytes(RFB_VERSION)
    if await page.read(12) != RFB_VERSION:
        raise _PageHandshakeFailed()
    await websocket.send_bytes(bytes([1, SECURITY_NONE]))
    if (await page.read(1))[0] != SECURITY_NONE:
        raise _PageHandshakeFailed()
    await websocket.send_bytes((0).to_bytes(4, "big"))


async def _page_handshake(websocket, writer: asyncio.StreamWriter) -> None:
    page = _PageBytes(websocket)
    try:
        await asyncio.wait_for(offer_no_auth(websocket, page), HANDSHAKE_SECONDS)
    except asyncio.TimeoutError as exc:
        raise _PageHandshakeFailed() from exc
    leftover = page.rest()
    if leftover:
        writer.write(leftover)
        await writer.drain()


async def _copy_to_socket(websocket, writer: asyncio.StreamWriter) -> None:
    """Page to x11vnc: binary frames only. Raises `_ClientClosed` on the page's close."""
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            raise _ClientClosed(message.get("code") or 1005)
        data = message.get("bytes")
        if data:
            writer.write(data)
            await writer.drain()


async def _copy_to_page(reader: asyncio.StreamReader, websocket) -> int:
    """x11vnc to the page; returns 1000 when x11vnc ends the stream."""
    while True:
        data = await reader.read(READ_SIZE)
        if not data:
            return CLOSE_NORMAL
        try:
            await websocket.send_bytes(data)
        except Exception as exc:
            raise _PageGone() from exc


async def _recheck(authorized: Callable[[], Awaitable[bool]]) -> int:
    while True:
        await asyncio.sleep(RECHECK_SECONDS)
        if not await authorized():
            return CLOSE_UNAUTHORIZED


async def _close(websocket, code: int) -> None:
    try:
        await websocket.close(code)
    except Exception:
        # The page may already be gone; there is nobody left to tell.
        pass


async def _page_close_code(receiving: asyncio.Task) -> int:
    """The page's own close code once its receive side sees it, else 1006."""
    done, _ = await asyncio.wait([receiving], timeout=PAGE_CLOSE_WAIT_SECONDS)
    if receiving in done and not receiving.cancelled():
        error = receiving.exception()
        if isinstance(error, _ClientClosed):
            return error.code
    return 1006


async def relay(websocket, admin: str, target: str, *,
                authorized: Callable[[], Awaitable[bool]]) -> int:
    """Connect to `target`'s x11vnc socket and copy bytes both ways until one
    side ends it, the re-check fails or the lifetime runs out.

    The websocket is accepted and the ticket redeemed; this closes it with the
    code it returns, unless the page closed first.
    """
    try:
        sock = await _connect(target)
    except OSError as exc:
        if _not_running(exc):
            log_refused(admin, target, CLOSE_NOT_RUNNING)
            await _close(websocket, CLOSE_NOT_RUNNING)
            return CLOSE_NOT_RUNNING
        logger.info("browser_console_error admin=%r user=%r err=%s", admin, target, type(exc).__name__)
        await _close(websocket, CLOSE_ERROR)
        return CLOSE_ERROR

    started = time.monotonic()
    code = CLOSE_ERROR
    client_closed = False
    writer = None
    tasks: list[asyncio.Task] = []
    try:
        reader, writer = await asyncio.open_unix_connection(sock=sock)
        # Signed in before `ok`, so a refusal closes the page before noVNC starts.
        await asyncio.wait_for(sign_in_to_vnc(reader, writer), HANDSHAKE_SECONDS)
        await websocket.send_text("ok")
        await _page_handshake(websocket, writer)
        logger.info("browser_console_opened admin=%r user=%r", admin, target)
        tasks = [
            asyncio.create_task(_copy_to_socket(websocket, writer)),
            asyncio.create_task(_copy_to_page(reader, websocket)),
            asyncio.create_task(_recheck(authorized)),
        ]
        done, _ = await asyncio.wait(tasks, timeout=LIFETIME_SECONDS,
                                     return_when=asyncio.FIRST_COMPLETED)
        if not done:
            code = CLOSE_TIME_LIMIT
        else:
            # The page's close outranks anything that finished beside it.
            first = tasks[0] if tasks[0] in done else done.pop()
            error = first.exception()
            if isinstance(error, _PageGone):
                code, client_closed = await _page_close_code(tasks[0]), True
            elif isinstance(error, _ClientClosed):
                code, client_closed = error.code, True
            elif error is not None:
                logger.info("browser_console_error admin=%r user=%r err=%s",
                            admin, target, type(error).__name__)
                code = CLOSE_ERROR
            else:
                code = first.result()
    except _VncRefused as exc:
        logger.info("browser_console_vnc_refused admin=%r user=%r reason=%s", admin, target, exc)
        log_refused(admin, target, CLOSE_VNC_REFUSED)
        code = CLOSE_VNC_REFUSED
    except _PageHandshakeFailed:
        log_refused(admin, target, CLOSE_BAD_FRAME)
        code = CLOSE_BAD_FRAME
    except _ClientClosed as exc:
        code, client_closed = exc.code, True
    except Exception as exc:
        logger.info("browser_console_error admin=%r user=%r err=%s", admin, target, type(exc).__name__)
        code = CLOSE_ERROR
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if writer is not None:
            writer.close()
        else:
            sock.close()
    if not client_closed:
        await _close(websocket, code)
    logger.info("browser_console_closed admin=%r user=%r seconds=%d code=%d",
                admin, target, round(time.monotonic() - started), code)
    return code
