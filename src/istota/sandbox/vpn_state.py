"""What the host wrote about a `[vpn]` outage, for doctor, the notices and the card.

`istota-stack vpn watch` is the one writer of the file (`vpn_state` in
`host/istota-stack`), and the directory is bound read-only. A read that only has
to know where to go asks `vpn_route.reads_go_direct` instead.

``reason`` can hold a line gluetun logged, so it is data: one printable line,
capped, with any key cut out. A caller redacts it like other outside text and
renders it as text.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from istota.config import without_wireguard_keys
from istota.sandbox import confined, vpn_exit, vpn_route

# The host records no more than this many, so a full list means "at least".
MAX_SERVERS = 20
_MAX_BYTES = 64 * 1024
_MAX_REASON = 300
_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


@dataclass(frozen=True)
class VpnState:
    """One outage. ``next_retry_at`` is empty when a missing setting or key is the cause:
    it is then tried again once they are corrected, and not on a timer."""

    phase: str
    direct: bool
    id: str
    since: str
    suspended_at: str
    reason: str
    servers: tuple[str, ...]
    misses: int
    attempts: int
    retries: int
    next_retry_at: str

    @property
    def suspended(self) -> bool:
        return self.phase == "suspended"


_REFUSED = "not a state istota-stack writes"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_REFUSED)


def _moment(value: object, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(_REFUSED)
    if not (empty and value == ""):
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    return value


def _count(value: object) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value < 10**6:
        raise ValueError(_REFUSED)
    return value


def _parse(body: bytes) -> VpnState:
    state = json.loads(body)
    _require(isinstance(state, dict))
    _require(type(state["version"]) is int and state["version"] == 1)
    _require(state["phase"] in ("failing", "suspended") and type(state["direct"]) is bool)
    _require(isinstance(state["id"], str) and _ID.fullmatch(state["id"]) is not None)
    _require(isinstance(state["reason"], str))
    _require(isinstance(state["servers"], list) and len(state["servers"]) <= MAX_SERVERS)
    _require(all(isinstance(server, str) for server in state["servers"]))
    suspended = state["phase"] == "suspended"
    return VpnState(
        phase=state["phase"],
        direct=suspended and state["direct"],
        id=state["id"],
        since=_moment(state["since"]),
        suspended_at=_moment(state["suspended_at"], empty=not suspended),
        reason=vpn_exit.one_line(without_wireguard_keys(state["reason"]), _MAX_REASON),
        servers=tuple(str(ipaddress.IPv4Address(server)) for server in state["servers"]),
        misses=_count(state["misses"]),
        attempts=_count(state["attempts"]),
        retries=_count(state["retries"]),
        next_retry_at=_moment(state["next_retry_at"], empty=True),
    )


def read_state(path: str | None = None) -> VpnState | None:
    """The outage the host recorded. None without one, and for a file that is
    not what the host writes; `present` tells the two apart."""
    file = Path(path or vpn_route.STATE_FILE)
    fd = confined.open_regular(file.parent, (file.name,))
    if fd is None:
        return None
    try:
        with open(fd, "rb") as stream:
            body = stream.read(_MAX_BYTES + 1)
        return _parse(body) if len(body) <= _MAX_BYTES else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def present() -> bool:
    """Whether there is a state file at all, readable or not."""
    return os.path.lexists(vpn_route.STATE_FILE)


def watched() -> bool:
    """Whether this stack's host checks the VPN: it binds the state's directory."""
    return os.path.isdir(os.path.dirname(vpn_route.STATE_FILE))


def reads_now(state: VpnState) -> str:
    """What a suspension does to the reads, as a sentence."""
    if state.direct:
        return ("The websites that use it are read directly, from this server's own "
                "address, until it is back.")
    return "Reads of the websites that use it are blocked until it is back."


def next_try(state: VpnState) -> str:
    """When a suspended VPN is tried again, and how to do it now."""
    if not state.next_retry_at:
        return ("It is tried again once that is corrected. `istota-stack vpn resume` "
                "on the VM then tries it at once.")
    when = datetime.strptime(state.next_retry_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (f"It is tried again at {when:%Y-%m-%d %H:%M} UTC. "
            "`istota-stack vpn resume` on the VM tries it now.")
