"""The sender's side of the outbound checkpoint: the question, the answer, the socket.

Standard library only, because `istota_web` and every skill command import it. A
sender inside the daemon calls `checkpoint.Checkpoint`, which has the same `ask` and
`done`. The rules for a sender:

1. Run your own checks first. If they refuse, `done(refused=True)` and do not ask.
2. `ask` before anything leaves, the DNS lookup included.
3. A verdict that is not allowed: do not send, and give your usual refusal with the
   text of `refusal`. The checkpoint has counted it already, where it gave the verdict.
4. `done` with the byte counts you have. Leave out what you cannot count, and the URL
   and the text you asked with: `ask` has counted those, except for a URL that was given.

One JSON line in and one out, on a connection of its own. Whatever goes wrong here is
`on_failure` and one WARNING per process, which names no destination, since a host name
can carry data by itself.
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
#: Beside it, `Checkpoint.hold_seconds`.
HOLD_VAR = "ISTOTA_OUTBOUND_HOLD_SECONDS"
#: And "1" where `Checkpoint.strict` is true.
STRICT_VAR = "ISTOTA_OUTBOUND_STRICT"

#: One request or answer, its newline included.
MAX_LINE_BYTES = 256 * 1024
#: What one URL or text may take of a line once encoded, so that two always fit.
_MAX_FIELD_BYTES = 120_000
#: Longer than any host name or mail address.
MAX_DESTINATION_CHARS = 320
MAX_NAMES = 5
MAX_NAME_CHARS = 120
#: For one whole exchange, but where an address waits for its verdict.
TIMEOUT_SECONDS = 2.0
#: For the checks and the database, where the sender refuses after it.
VERDICT_SECONDS = 10.0


@dataclass(frozen=True)
class Outgoing:
    path: str                 # a key of paths.PATHS
    destination: str          # host, the address for mail, or as `recipients` for share
    port: int = 443
    url: str = ""             # web_fetch and browser: the whole URL
    text: str = ""            # browser: text the model types into a page
    redirect: bool = False    # the server chose this destination
    # mail and share: a check or a decision of the user stands behind the recipient.
    cleared: bool = False
    names: tuple[str, ...] = ()  # share: what else the user may call the recipient
    # The full size in UTF-8 bytes of a URL or text the client had to cut, else None.
    url_length: int | None = None
    text_length: int | None = None


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reason: str = ""


#: Why an address was not opened, or was in spite of a check that it failed.
HELD = "held"            # its user is asked
STOPPED = "stopped"      # nobody can be asked
UNCHECKED = "unchecked"  # there was no verdict
CLEARED = "cleared"      # the classifier saw nothing wrong with it
BLOCKED = "blocked"      # an admin blocked the site, whatever the address

#: What a tool says by reason. Neither the address nor the check is in it: a task that was
#: talked into this would learn how to get past the check.
_NOT_OPENED = {
    HELD: "outbound_held: this address was not opened, because it may carry something private. "
          "The user is being asked, and after a yes this request runs again from its beginning. "
          "Stop here: take no further action that changes or sends anything, do not try this "
          "address again, and do not send the same content another way. Say what you have found "
          "so far.",
    STOPPED: "outbound_refused: this address was not opened, because it may carry something "
             "private, and there is nobody to ask. Do not retry or rewrite it.",
    UNCHECKED: "outbound_refused: this address could not be checked, so it was not opened. "
               "Do not retry.",
    BLOCKED: "outbound_blocked: an administrator blocked this site. Do not retry, and do not "
             "look for another way to it.",
}


def code(verdict: Verdict) -> str:
    """The word `refusal` begins with, for an envelope's `reason`."""
    return refusal(verdict, "").partition(":")[0]


def refusal(verdict: Verdict, destination: str) -> str:
    """What a sender answers after ``verdict``. The word before the colon is its code."""
    return _NOT_OPENED.get(verdict.reason) or (
        f"outbound_refused: {destination} may not be contacted by this task. Do not retry.")


#: For a sender that refuses an address itself, where addresses are held.
USER_NAME_REFUSED = (
    "outbound_refused: an address with a user name or a password in it is not opened. Do not retry.")

URL_PATHS = ("web_fetch", "browser")
#: The paths that lead to a site, which an admin can block. Mail and shares go to people.
BLOCKABLE_PATHS = ("shell", "broker", *URL_PATHS, "skill")


def is_judged(out: Outgoing) -> bool:
    """Whether the task chose an address to open. A redirect is the server's choice."""
    return out.path in URL_PATHS and bool(out.url) and not out.redirect


def on_failure(out: Outgoing, *, hold: bool, strict: bool = False) -> Verdict:
    """The answer when there is none. ``hold`` says that addresses are refused here, and
    ``strict`` that some site is blocked, which this one may be. Only a client passes
    ``strict``: a daemon that got as far as failing has compared already."""
    refused = (strict and out.path in BLOCKABLE_PATHS) or (hold and is_judged(out))
    return Verdict(False, UNCHECKED) if refused else Verdict(True)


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
    fields["names"] = [name[:MAX_NAME_CHARS] for name in out.names[:MAX_NAMES]]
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
    """Asks a `Checkpoint` over its socket. Safe to use from several threads.

    ``hold_seconds`` is `Checkpoint.hold_seconds`: how long an address waits for its
    verdict, without which it is then refused. 0 where nothing is refused. ``strict`` is
    `Checkpoint.strict`: without an answer, no site is contacted.
    """

    def __init__(self, socket_path: str, hold_seconds: float = 0.0, *, strict: bool = False):
        self.socket_path = socket_path
        self.hold_seconds = hold_seconds
        self.strict = strict

    def ask(self, out: Outgoing) -> Verdict:
        hold = self.hold_seconds > 0
        seconds = TIMEOUT_SECONDS
        if hold and is_judged(out):
            seconds = self.hold_seconds
        elif self.strict and out.path in BLOCKABLE_PATHS:
            seconds = VERDICT_SECONDS
        try:
            answer = self._exchange({"op": "ask", **_fields(out)}, seconds)
            allowed, reason = answer["allowed"], answer["reason"]
            if type(allowed) is not bool or type(reason) is not str:
                raise ValueError("not a verdict")
            return Verdict(allowed, reason)
        except Exception as exc:  # noqa: BLE001 - whatever it is, there is no verdict
            _failed(out.path, exc)
            return on_failure(out, hold=hold, strict=self.strict)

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
            self._exchange(message, TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - recording never decides
            _failed(path, exc)

    def _exchange(self, message: dict[str, Any], seconds: float) -> dict[str, Any]:
        deadline = time.monotonic() + seconds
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
    """This process's client, or None where it has no checkpoint. One without a path is
    for a process that must refuse when it cannot ask.

    Takes what it was given out of the environment, so programs this process starts do not
    inherit it.
    """
    global _process_client
    with _process_lock:
        path = os.environ.pop(SOCKET_VAR, "")
        hold_seconds = float(os.environ.pop(HOLD_VAR, "") or 0)
        strict = bool(os.environ.pop(STRICT_VAR, ""))
        if _process_client is None and (path or hold_seconds or strict):
            _process_client = Client(path, hold_seconds, strict=strict)
        return _process_client
