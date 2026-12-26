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
public IPv4 address). A read by a named exit can also end in ``no_relay`` (none
answered) or ``relays_not_found`` (none has an address in the relays' network),
and one of several in ``too_slow``.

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
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from istota.sandbox import guarded_http, net_guard
from istota.sandbox.vpn_route import (
    RELAY_PROXY_NETWORK,
    VpnRoute,
    relay_proxy_host,
    vpn_addresses,
)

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
    "no_relay": "no relay of the exit answered",
    "relays_not_found": "no address was found for the exit's relays",
    "too_slow": f"it gave no answer in {DEADLINE_SECONDS:.0f} seconds",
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
    if isinstance(relay, str):
        # A relay's own proxy is reported under its name, not the relay's.
        relay = relay.replace("-wg-socks5-", "-wg-", 1)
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


def read_exit(proxy: tuple[str, int] | None = None, *, route: VpnRoute | None = None) -> Reading:
    """The address the service sees, through ``proxy``, or directly without one.

    ``route`` is `vpn_route.through_exit`'s, for a read by a named exit.
    """
    if route is None and proxy is not None:
        route = VpnRoute((EXIT_HOST,), proxy, follows_state=False)
    if route is not None and not _proxy_answers(route.proxy):
        return Reading(None, "unreachable")
    connected = False
    not_relays: set[str] = set()

    def resolve(host: str, port: int) -> list[str]:
        addresses = _ipv4_only(host, port)
        if not any(ipaddress.IPv4Address(address) in RELAY_PROXY_NETWORK for address in addresses):
            not_relays.add(host)
        return addresses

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
                resolve=resolve, vpn=route,
            )
        except guarded_http.GuardRefused as exc:
            if connected:
                return Reading(None, "no_answer")
            if exc.code == "vpn_exit_unavailable":
                exits = dict(route.exits) if route is not None else {}
                relays = exits.get(exc.vpn_exit, ())
                lost = relays and all(relay_proxy_host(relay) in not_relays for relay in relays)
                return Reading(None, "relays_not_found" if lost else "no_relay")
            return Reading(None, "no_tunnel" if exc.code == "vpn_unavailable" else "not_asked")
    found = parse_answer(response.content) if response.status_code == 200 else None
    return Reading(found) if found is not None else Reading(None, "no_answer")


def read_at_once(routes: Mapping[str, VpnRoute | None]) -> dict[str, Reading]:
    """`read_exit` for each route, None being a direct read, all at the same time.

    They have ``DEADLINE_SECONDS`` together, and one that takes longer is
    ``too_slow``. Its thread is left behind, since nothing ends a lookup that blocks.
    """
    done: dict[str, Reading | Exception] = {}

    def run(name: str, route: VpnRoute | None) -> None:
        try:
            done[name] = read_exit(route=route)
        except Exception as exc:  # noqa: BLE001 - raised below, in the caller's thread
            done[name] = exc

    threads = [
        threading.Thread(target=run, args=item, name="vpn-exit-read", daemon=True)
        for item in routes.items()
    ]
    until = time.monotonic() + DEADLINE_SECONDS
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, until - time.monotonic()))
    readings = {}
    for name in routes:
        reading = done.get(name, Reading(None, "too_slow"))
        if isinstance(reading, Exception):
            raise reading
        readings[name] = reading
    return readings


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
