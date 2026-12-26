"""Which outgoing connections go through the VPN, and the CONNECT that asks for one.

The VPN container has an HTTP proxy whose connections leave through the tunnel.
A caller resolves and checks a host with `net_guard` as before, then asks
`VpnRoute.applies` about that one connection. When it applies, the caller sends
the proxy `connect_request` for the address it checked, never for the name: the
proxy would resolve a name again, to an address nobody checked. A connection the
VPN cannot carry fails; no caller goes out directly instead. The host may
suspend a VPN that stays down and let its sites be read directly, which it says
in `STATE_FILE`; `applies` reads that at each connection, so nothing restarts.

Two images hold this file, so it imports nothing from istota, and the callers
pass in what `net_guard` worked out, which has another import name in each. Each
caller does its own socket I/O.

stdlib-only leaf. Vendored byte for byte into
``docker/browser/lib/istota_vpn_route.py`` by ``scripts/sync-devbox-lib.sh``;
edit this copy and run the script.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass

# The service and port in `docker/docker-compose.vpn.yml`.
VPN_PROXY = ("vpn", 8888)

# `VpnRoute.hosts` entries that are no host name, so the one list that crosses to
# the browser image and WebFetch's policy says everything: every host, and a host
# read directly whatever else is listed.
ALL_HOSTS = "*"
DIRECT_MARK = "!"

# In `VpnRoute.host_exits`, the exit the tunnel itself has. No exit may be named so.
DEFAULT_EXIT = "default"

# Written by `istota-stack` on the host and bound by `docker-compose.vpn-state.yml`.
# No file means the VPN is in normal use.
STATE_FILE = "/run/istota-vpn/state.json"
_MAX_STATE_BYTES = 64 * 1024

# How much of a reply head a caller reads while looking for its blank line.
MAX_REPLY_HEAD_BYTES = 8 * 1024

_ACCEPTED = re.compile(rb"HTTP/1\.[01] 200(?: [^\r\n]*)?\r\n")


def host_suffix_match(host: str, suffixes) -> bool:
    """True if ``host`` equals or is a dot-boundary subdomain of any suffix.

    ``example.com`` matches ``example.com`` and ``api.example.com`` but not
    ``notexample.com``.
    """
    h = host.lower().rstrip(".")
    for s in suffixes or ():
        s = str(s).lower().strip().rstrip(".")
        if not s:
            continue
        if h == s or h.endswith("." + s):
            return True
    return False


def _resolved_name(host: str) -> str:
    """The name `getaddrinfo` looks up for ``host``, which it puts through Python's
    ``idna`` codec: that drops or folds characters, so a spelling the suffix match
    does not know can still be a listed site."""
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def _is_listed(host: str, entries) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return host_suffix_match(_resolved_name(host), entries)
    return host in entries


def reads_go_direct(path: str = STATE_FILE) -> bool:
    """Whether the host suspended the VPN and lets its sites be read directly.

    False for a file that is missing, damaged or anything but what the host
    writes: a read then goes to the VPN and may fail, but never leaves from the
    server's own address by mistake.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return False
            with open(fd, "rb", closefd=False) as file:
                body = file.read(_MAX_STATE_BYTES + 1)
        finally:
            os.close(fd)
        if len(body) > _MAX_STATE_BYTES:
            return False
        state = json.loads(body)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(state, dict):
        return False
    version = state.get("version")
    # JSON's `true` equals 1 in Python.
    return (
        type(version) is int and version == 1
        and state.get("phase") == "suspended" and state.get("direct") is True
    )


@dataclass(frozen=True)
class VpnRoute:
    """The hosts read through the VPN, and its proxy. No hosts when the VPN is off.

    ``ALL_HOSTS`` among them is every host. An entry after ``DIRECT_MARK``, with
    its subdomains, is read directly, and wins over the rest. ``follows_state``
    is off for a caller that asks about the VPN itself, which must not be answered
    by a direct read while the VPN is suspended. ``exits`` is each named exit's
    relays, and ``host_exits`` the exit of each host that has its own. Nothing
    asks for either yet: such a host is among ``hosts``, and leaves by the default.
    """

    hosts: tuple[str, ...] = ()
    proxy: tuple[str, int] = VPN_PROXY
    follows_state: bool = True
    exits: tuple[tuple[str, tuple[str, ...]], ...] = ()
    host_exits: tuple[tuple[str, str], ...] = ()

    def applies(self, host: str, public: bool) -> bool:
        """Whether a connection to ``host`` goes through the VPN.

        ``host`` has been through `net_guard.normal_host`. ``public`` says every
        checked address is public: a private one was granted by the operator and
        is on our own network, which the tunnel does not reach.
        """
        if not public:
            return False
        through = [entry for entry in self.hosts if not entry.startswith(DIRECT_MARK)]
        direct = [entry[len(DIRECT_MARK):] for entry in self.hosts if entry.startswith(DIRECT_MARK)]
        if _is_listed(host, direct):
            return False
        if not (ALL_HOSTS in through or _is_listed(host, through)):
            return False
        return not (self.follows_state and reads_go_direct(STATE_FILE))


def vpn_addresses(addresses) -> list[str]:
    """The IPv4 ones, as text and in order: the tunnel has an IPv4 address alone."""
    kept = []
    for address in addresses:
        try:
            kept.append(str(ipaddress.IPv4Address(str(address))))
        except ValueError:
            continue
    return kept


def connect_request(address: str, port: int) -> bytes:
    """The CONNECT for a checked address. ``ValueError`` for a name or IPv6."""
    target = f"{ipaddress.IPv4Address(str(address))}:{int(port)}"
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii")


def connect_accepted(head: bytes) -> bool:
    """Whether the proxy's reply opened the tunnel: a complete 200 status line."""
    return _ACCEPTED.match(head) is not None
