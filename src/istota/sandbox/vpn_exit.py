"""Which address web reads leave from, asked of a public service.

Doctor's `runtime.vpn` reads it directly and through the VPN's proxy, and
`istota-stack vpn` runs this file in the daemon's container for the second, and
with ``--watch`` for whether the VPN is what fails. The
service is Mullvad's, and it answers for any address, whoever the provider is;
for a Mullvad exit it names the relay too.

A `Reading` without an exit says how far it got, since only some of these are
the VPN's fault: ``unreachable`` (no proxy takes a connection), ``no_tunnel``
(the proxy opened no connection to the service), ``no_answer`` (a connection was
open and no usable answer came) and ``not_asked`` (the service's name gave no
public IPv4 address).

The answer is somebody else's text, and it ends up in a log line, an alert and
a terminal: the body is bounded, control characters go, lengths are capped, and
any field but the address may be missing.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import sys
from collections.abc import Sequence
from dataclasses import dataclass

from istota.sandbox import guarded_http, net_guard
from istota.sandbox.vpn_route import VpnRoute, vpn_addresses

EXIT_HOST = "am.i.mullvad.net"
EXIT_URL = f"https://{EXIT_HOST}/json"
TIMEOUT_SECONDS = 8.0
DEADLINE_SECONDS = 15.0
_MAX_BYTES = 64 * 1024
_MAX_TEXT = 80
_RELAY = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")

REASONS = {
    "unreachable": "the VPN is not running or does not answer",
    "no_tunnel": f"the VPN did not connect to {EXIT_HOST}",
    "no_answer": f"{EXIT_HOST} gave no usable answer",
    "not_asked": f"{EXIT_HOST} has no public IPv4 address to ask",
}

# The reasons that can be the VPN's own fault.
_NOT_THROUGH = ("unreachable", "no_tunnel")


@dataclass(frozen=True)
class Exit:
    address: str
    city: str = ""
    country: str = ""
    company: str = ""
    relay: str = ""

    def place(self) -> str:
        return ", ".join(part for part in (self.city, self.country) if part)


@dataclass(frozen=True)
class Reading:
    exit: Exit | None
    reason: str = ""


def one_line(text: str, limit: int) -> str:
    """Somebody else's text as one printable line of at most ``limit`` characters."""
    printable = "".join(c if c.isprintable() else " " for c in text[:1000])
    return " ".join(printable.split())[:limit].rstrip()


def _text(value: object) -> str:
    return one_line(value, _MAX_TEXT) if isinstance(value, str) else ""


def parse_answer(body: bytes) -> Exit | None:
    """The exit in the service's answer, or None when it names no address."""
    try:
        answer = json.loads(body)
        address = str(ipaddress.ip_address(answer["ip"]))
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    relay = answer.get("mullvad_exit_ip_hostname")
    return Exit(
        address=address, city=_text(answer.get("city")), country=_text(answer.get("country")),
        company=_text(answer.get("organization")),
        relay=relay if isinstance(relay, str) and _RELAY.fullmatch(relay) else "",
    )


def _ipv4_only(host: str, port: int) -> list[str]:
    # The tunnel has an IPv4 address alone. A direct read over IPv6 would name an
    # address that never equals the exit's, whichever way the other read went.
    return vpn_addresses(net_guard.host_addresses(host, port))


def _proxy_answers(proxy: tuple[str, int]) -> bool:
    try:
        socket.create_connection(proxy, timeout=TIMEOUT_SECONDS).close()
    except OSError:
        return False
    return True


def read_exit(proxy: tuple[str, int] | None = None) -> Reading:
    """The address the service sees, through ``proxy``, or directly without one."""
    route = None
    if proxy is not None:
        if not _proxy_answers(proxy):
            return Reading(None, "unreachable")
        route = VpnRoute((EXIT_HOST,), proxy, follows_state=False)
    connected = False

    def trace(event: str, _info: dict) -> None:
        nonlocal connected
        if event == "connection.connect_tcp.complete":
            connected = True

    def watch(request) -> None:
        request.extensions = {**request.extensions, "trace": trace}

    with guarded_http.new_client(timeout=TIMEOUT_SECONDS, vpn=route) as client:
        client.event_hooks = {"request": [watch]}
        try:
            response = guarded_http.guarded_send(
                client, "GET", EXIT_URL, private_hosts=(), max_bytes=_MAX_BYTES,
                timeout=TIMEOUT_SECONDS, deadline_seconds=DEADLINE_SECONDS,
                resolve=_ipv4_only, vpn=route,
            )
        except guarded_http.GuardRefused as exc:
            if connected:
                return Reading(None, "no_answer")
            return Reading(None, "no_tunnel" if exc.code == "vpn_unavailable" else "not_asked")
    found = parse_answer(response.content) if response.status_code == 200 else None
    return Reading(found) if found is not None else Reading(None, "no_answer")


def is_down(through: Reading, direct: Reading) -> bool:
    """Whether the VPN is what fails: nothing gets through the proxy, and the same
    service answers a direct read. Otherwise the fault may be the service's, or this
    server's own connection."""
    return through.reason in _NOT_THROUGH and direct.exit is not None


def watch_verdict() -> str:
    """Whether the VPN is ``down`` (`is_down`), ``up`` or ``unknown``."""
    through = read_exit(VpnRoute().proxy)
    if through.exit is not None:
        return "up"
    if through.reason in _NOT_THROUGH and is_down(through, read_exit()):
        return "down"
    return "unknown"


def main(argv: Sequence[str] = ()) -> int:
    """For `istota-stack vpn`: the exit as KEY=VALUE lines, or ``reason=`` and 1.
    ``--watch`` prints `watch_verdict` as ``verdict=``."""
    if list(argv) == ["--watch"]:
        print(f"verdict={watch_verdict()}")
        return 0
    reading = read_exit(VpnRoute().proxy)
    if reading.exit is None:
        print(f"reason={REASONS[reading.reason]}")
        return 1
    found = reading.exit
    named = [found.address, found.place() or "place not reported", found.company]
    if found.relay:
        named.append(f"relay {found.relay}")
    print(f"address={found.address}")
    print(f"exit={', '.join(part for part in named if part)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
