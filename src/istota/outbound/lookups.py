"""The hosts a skill command looks up, asked about at the outbound checkpoint.

A skill command runs beside the daemon, outside the task's proxy, and its libraries
open their own connections. Python raises an audit event before each name lookup, so
one hook sees them all and no command has to know of it. It asks once per host and
process, and a refusal comes out of the lookup as `OutboundRefused`. What it cannot see
is in `paths.NOT_COVERED`.

`istota.skills` calls `watch` where a command starts. A hook cannot be taken out again,
so nothing else may. The names the install itself answers at are left out by the
checkpoint, since they are in the config, which a command would have to load for this.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
from typing import Any

from istota.outbound.client import (
    BLOCKED, Client, Outgoing, OutboundRefused, Verdict, code, process_client, refusal,
)
from istota.sandbox import net_guard

_LOOKUPS = frozenset({"socket.getaddrinfo", "socket.gethostbyname"})

_lock = threading.Lock()
_verdicts: dict[str, Verdict] = {}


def watch() -> None:
    """Ask from now on, if this process was given a checkpoint."""
    client = process_client()
    if client is None:
        return

    def hook(event: str, args: tuple[Any, ...]) -> None:
        if event in _LOOKUPS:
            _ask(client, *args[:2])
        elif event == net_guard.RESOLVED_EVENT:
            _belongs_to_a_name(args[0])

    sys.addaudithook(hook)


def refused() -> str:
    """The code of a refusal this process had, or "". A block before any other, since it
    says more: an admin decided, and no other try helps."""
    with _lock:
        verdicts = [verdict for verdict in _verdicts.values() if not verdict.allowed]
    verdicts.sort(key=lambda verdict: verdict.reason != BLOCKED)
    return code(verdicts[0]) if verdicts else ""


def _ask(client: Client, host: object, port: object = None) -> None:
    name = _destination(host)
    if not name:
        return
    # Held over the question, so that two threads after one host ask once. The client
    # looks nothing up itself.
    with _lock:
        verdict = _verdicts.get(name)
        if verdict is None:
            verdict = client.ask(Outgoing("skill", name, port=_number(port)))
            _verdicts[name] = verdict
    if not verdict.allowed:
        raise OutboundRefused(refusal(verdict, name))


def _belongs_to_a_name(addresses: list[str]) -> None:
    """A checked connection goes to the address, which is then looked up like a name.
    That is the contact already asked about."""
    with _lock:
        for address in addresses:
            _verdicts.setdefault(_destination(address), Verdict(True))


def _destination(host: object) -> str:
    """``host`` as the checkpoint is asked about it, or "" for this machine and for a
    name without a dot, which is a service of the stack."""
    if isinstance(host, (bytes, bytearray)):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return ""
    name = net_guard.resolved_name(host)
    try:
        address = ipaddress.ip_address(name.partition("%")[0])
    except ValueError:
        return name if "." in name else ""
    return "" if address.is_loopback else str(address)


def _number(port: object) -> int:
    """``getaddrinfo`` also takes no port, and one as text or by a service's name."""
    if isinstance(port, (str, bytes)) and port.isdigit():
        port = int(port)
    return port if isinstance(port, int) and port > 0 else 443
