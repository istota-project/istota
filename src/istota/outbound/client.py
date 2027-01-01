"""The sender's side of the outbound checkpoint: the question, the answer, the socket.

Standard library only, because `istota_web` and every skill command import it. A
sender inside the daemon calls `checkpoint.Checkpoint`, which has the same `ask` and
`done`. The rules for a sender:

1. Run your own checks first. If they refuse, `done(refused=True)` and do not ask.
2. `ask` before anything leaves, the DNS lookup included.
3. A verdict that is not allowed: do not send, and give your usual refusal with the
   reason `outbound_refused`. The checkpoint has counted it already.
4. `done` with the byte counts you have. Leave out what you cannot count, and the URL
   and the text you asked with: `ask` has counted those, except for a URL that was given.

One JSON line in and one out, on a connection of its own. Asking never stops a
sender: whatever goes wrong here is `ON_FAILURE` and one WARNING per process, which
names no destination, since a host name can carry data by itself.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import socket
import threading
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: In a skill command's environment only, from the skill proxy's snapshot. Never the
#: model's.
SOCKET_VAR = "ISTOTA_OUTBOUND_SOCKET"

#: One request or answer, its newline included.
MAX_LINE_BYTES = 256 * 1024
#: What one URL or text may take of a line once encoded, so that two always fit.
_MAX_FIELD_BYTES = 120_000
#: Longer than any host name or mail address.
MAX_DESTINATION_CHARS = 320
#: For one whole exchange.
TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class Outgoing:
    path: str                 # a key of paths.PATHS
    destination: str          # host, or the recipient's address for mail
    port: int = 443
    url: str = ""             # web_fetch and browser: the whole URL
    text: str = ""            # browser: text the model types into a page
    redirect: bool = False    # the server chose this destination
    cleared: bool = False     # mail: own, trusted or granted address, or a released draft
    # The full size in UTF-8 bytes of a URL or text the client had to cut, else None.
    url_length: int | None = None
    text_length: int | None = None


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""


#: Why an address was not opened, or was in spite of a check that it failed.
HELD = "held"          # its user is asked
STOPPED = "stopped"    # nobody can be asked
CLEARED = "cleared"    # the classifier saw nothing wrong with it

URL_PATHS = ("web_fetch", "browser")


def is_judged(out: Outgoing) -> bool:
    """Whether the task chose an address to open. A redirect is the server's choice."""
    return out.path in URL_PATHS and bool(out.url) and not out.redirect


#: The answer when there is none. Right only while the checkpoint just records.
ON_FAILURE = Verdict(True)


class OutboundRefused(OSError):
    """The checkpoint said no."""


_failures = itertools.count()


def _failed(path: str, exc: Exception) -> None:
    if next(_failures) == 0:
        logger.warning("outbound_checkpoint_unavailable path=%s: %s", path, type(exc).__name__)


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8", "surrogatepass")


def _cut(value: str, budget: int) -> str:
    """The longest easy prefix of ``value`` that takes ``budget`` bytes as JSON."""
    while (size := len(_encoded(value))) > budget:
        value = value[:len(value) * budget // size]
    return value


def _fields(out: Outgoing) -> dict[str, Any]:
    fields = asdict(out)
    fields["destination"] = out.destination[:MAX_DESTINATION_CHARS]
    for name in ("url", "text"):
        whole = fields[name]
        fields[name] = _cut(whole, _MAX_FIELD_BYTES)
        if fields[name] != whole:
            fields[f"{name}_length"] = len(whole.encode("utf-8", "surrogatepass"))
    return {name: value for name, value in fields.items() if value is not None}


def _that_fit(urls: Iterable[str], budget: int) -> list[str]:
    kept = []
    for url in urls:
        budget -= len(_encoded(url)) + 2
        if budget < 0:
            break
        kept.append(url)
    return kept


class Client:
    """Asks a `Checkpoint` over its socket. Safe to use from several threads."""

    def __init__(self, socket_path: str):
        self.socket_path = socket_path

    def ask(self, out: Outgoing) -> Verdict:
        try:
            answer = self._exchange({"op": "ask", **_fields(out)})
            allowed, reason = answer["allowed"], answer["reason"]
            if type(allowed) is not bool or type(reason) is not str:
                raise ValueError("not a verdict")
            return Verdict(allowed, reason)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            _failed(out.path, exc)
            return ON_FAILURE

    def done(
        self, path: str, destination: str, *, port: int = 443,
        bytes_sent: int | None = None, bytes_received: int | None = None,
        refused: bool = False, other_key: bool = False,
        given_urls: Iterable[str] = (), given_text: str = "",
    ) -> None:
        """``given_urls`` and ``given_text`` are what a page the browser read had on it."""
        try:
            message: dict[str, Any] = {
                "op": "done", "path": path, "destination": destination[:MAX_DESTINATION_CHARS],
                "port": port, "refused": refused, "other_key": other_key,
                "given_urls": _that_fit(given_urls, _MAX_FIELD_BYTES),
                "given_text": _cut(given_text, _MAX_FIELD_BYTES),
            }
            if bytes_sent is not None:
                message["bytes_sent"] = bytes_sent
            if bytes_received is not None:
                message["bytes_received"] = bytes_received
            self._exchange(message)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            _failed(path, exc)

    def _exchange(self, message: dict[str, Any]) -> dict[str, Any]:
        deadline = time.monotonic() + TIMEOUT_SECONDS
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            _arm(sock, deadline)
            sock.connect(self.socket_path)
            _arm(sock, deadline)
            sock.sendall(_encoded(message) + b"\n")
            answer = json.loads(read_line(sock, deadline))
        if not isinstance(answer, dict):
            raise ValueError("not an answer")
        return answer


def _arm(sock: socket.socket, deadline: float) -> None:
    # As `sandbox.unix_server.arm_until`, which a sender would have to import from there.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("deadline passed")
    sock.settimeout(remaining)


def read_line(sock: socket.socket, deadline: float) -> bytes:
    """One line of at most `MAX_LINE_BYTES`, by ``deadline`` (monotonic). Both sides."""
    data = bytearray()
    while not data.endswith(b"\n"):
        _arm(sock, deadline)
        chunk = sock.recv(65536)
        if not chunk:
            raise ValueError("the line ended early")
        data += chunk
        if len(data) > MAX_LINE_BYTES:
            raise ValueError("the line is too long")
    return bytes(data)


_process_client: Client | None = None
_process_lock = threading.Lock()


def process_client() -> Client | None:
    """This process's client, or None where it has no checkpoint.

    Takes the path out of the environment, so programs this process starts do not
    inherit it.
    """
    global _process_client
    with _process_lock:
        path = os.environ.pop(SOCKET_VAR, "")
        if _process_client is None and path:
            _process_client = Client(path)
        return _process_client
