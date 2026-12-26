"""Which outgoing connections go through the VPN, and the CONNECT that asks for one.

The VPN container has an HTTP proxy whose connections leave through the tunnel.
A caller resolves and checks a host with `net_guard` as before, then asks
`VpnRoute.way` about that one connection. With a `Way` it tries the site's
addresses with `openings`, each through `open_connection`, which names the
address it checked and never the host: the proxy would resolve a name again, to
an address nobody checked. A connection the VPN cannot carry fails; no caller
goes out directly instead. The host may suspend a VPN that stays down and let
its sites be read directly, which it says in `STATE_FILE`; `way` reads that at
each connection, so nothing restarts.

A host can have an exit of its own, a list of Mullvad relays or a `Place` whose
relays are taken from the list the host publishes (`read_relays`): each relay has
a SOCKS5 proxy that the tunnel reaches, and a connection made through that one
leaves from the relay. An exit that does not work fails the read, which never
leaves from another one.

Two images hold this file, so it imports nothing from istota, and the callers
pass in what `net_guard` worked out, which has another import name in each. Each
caller brings its own connection to the proxy, `ProxySocket` for a plain socket.

stdlib-only leaf. Vendored byte for byte into
``docker/browser/lib/istota_vpn_route.py`` by ``scripts/sync-devbox-lib.sh``;
edit this copy and run the script.
"""

from __future__ import annotations

import asyncio
import difflib
import functools
import ipaddress
import json
import logging
import os
import re
import socket
import stat
import time
import unicodedata
from collections.abc import Awaitable, Callable, Generator, Iterable, Iterator
from concurrent.futures import Executor
from dataclasses import dataclass
from typing import Protocol, TypeVar

log = logging.getLogger(__name__)

# The service and port in `docker/docker-compose.vpn.yml`.
VPN_PROXY = ("vpn", 8888)

# `VpnRoute.hosts` entries that are no host name, so the one list that crosses to
# the browser image and WebFetch's policy says everything: every host, and a host
# read directly whatever else is listed.
ALL_HOSTS = "*"
DIRECT_MARK = "!"

# In `VpnRoute.host_exits`, the exit the tunnel itself has. No exit may be named so.
DEFAULT_EXIT = "default"

# A relay's proxy, which only the tunnel reaches.
RELAY_PROXY_PORT = 1080
RELAY_PROXY_NETWORK = ipaddress.IPv4Network("10.124.0.0/16")
# The most a caller waits for a relay to answer, before it tries the next one.
RELAY_ANSWER_SECONDS = 5.0
_RELAY_ADDRESS_KEPT_SECONDS = 3600
_RELAY_FAILURE_SECONDS = 300

# Written by `istota-stack` on the host and bound by `docker-compose.vpn-state.yml`.
# No file means the VPN is in normal use.
STATE_FILE = "/run/istota-vpn/state.json"
_MAX_STATE_BYTES = 64 * 1024

# Mullvad's relays, written there by the same script.
RELAYS_FILE = "/run/istota-vpn/relays.json"
_MAX_RELAYS_BYTES = 512 * 1024
_MAX_PLACE_CHARS = 64
_LAST_MOMENT = 253402300799  # what a datetime can hold
_RELAY_NAME = re.compile(r"[a-z]{2}-[a-z]{3}-wg-[0-9]{3}")
MAX_EXIT_RELAYS = 10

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


_FileKey = tuple[int, int, int]


def _file_key(status: os.stat_result) -> _FileKey:
    return status.st_ino, status.st_mtime_ns, status.st_size


def _read_host_file(
    path: str, limit: int, *, unless: _FileKey | None = None,
) -> tuple[bytes, os.stat_result] | None:
    """A file the host writes, or None when it is missing, over ``limit`` or no
    regular file. The bytes are empty, and were not read, when ``unless`` is its key."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode):
                return None
            if _file_key(status) == unless:
                return b"", status
            with open(fd, "rb", closefd=False) as file:
                body = file.read(limit + 1)
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None
    return (body, status) if len(body) <= limit else None


def reads_go_direct(path: str = STATE_FILE) -> bool:
    """Whether the host suspended the VPN and lets its sites be read directly.

    False for a file that is missing, damaged or anything but what the host
    writes: a read then goes to the VPN and may fail, but never leaves from the
    server's own address by mistake.
    """
    found = _read_host_file(path, _MAX_STATE_BYTES)
    if found is None:
        return False
    try:
        state = json.loads(found[0])
    except (ValueError, RecursionError):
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
class Place:
    """An exit given as a place. ``city`` empty is the whole country."""

    country: str
    city: str = ""


@dataclass(frozen=True)
class Relay:
    name: str
    country: str
    city: str
    owned: bool


@dataclass(frozen=True)
class RelayList:
    """Every relay Mullvad had at ``fetched_at``, in seconds since 1970."""

    fetched_at: int
    relays: tuple[Relay, ...]


def _relays_from(body: bytes) -> RelayList | None:
    """The document in ``RELAYS_FILE``, or None for anything but what the host writes."""
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or set(document) != {"version", "fetched_at", "relays"}:
        return None
    version, fetched_at, entries = document["version"], document["fetched_at"], document["relays"]
    # JSON's `true` equals 1 in Python.
    if type(version) is not int or version != 1:
        return None
    if type(fetched_at) is not int or not 0 <= fetched_at <= _LAST_MOMENT:
        return None
    if not isinstance(entries, list) or not entries:
        return None
    relays: dict[str, Relay] = {}
    for entry in entries:
        if not isinstance(entry, list) or len(entry) != 4:
            return None
        name, country, city, owned = entry
        if not isinstance(name, str) or not _RELAY_NAME.fullmatch(name) or name in relays:
            return None
        for text in (country, city):
            if not isinstance(text, str) or len(text) > _MAX_PLACE_CHARS or not text.isprintable():
                return None
        if type(owned) is not bool:
            return None
        relays[name] = Relay(name, country, city, owned)
    return RelayList(fetched_at, tuple(relays.values()))


# By path, in this process: what the file with that key held, and the paths whose
# file could not be used, which the log says once.
_relays_kept: dict[str, tuple[_FileKey, RelayList | None]] = {}
_relays_unusable: set[str] = set()


def read_relays(path: str | None = None) -> RelayList | None:
    """The relays the host published, or None without a usable file.

    Asked at each connection, so that a new file is followed by a process that
    keeps one route for as long as it runs. An unchanged one is not read again.
    """
    path = RELAYS_FILE if path is None else path
    kept = _relays_kept.get(path)
    found = _read_host_file(path, _MAX_RELAYS_BYTES, unless=kept[0] if kept else None)
    if found is None:
        known = None
    elif kept is not None and _file_key(found[1]) == kept[0]:
        known = kept[1]
    else:
        known = _relays_from(found[0])
        _relays_kept[path] = (_file_key(found[1]), known)
    if known is not None:
        _relays_unusable.discard(path)
    elif path not in _relays_unusable:
        _relays_unusable.add(path)
        log.warning("%s is missing or damaged, so a VPN exit that needs it has no relay", path)
    return known


@functools.lru_cache(maxsize=1024)
def _folded(name: str) -> str:
    """A place's name without case, accents and punctuation, to compare it by."""
    letters = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", letters.casefold()).strip()


def _named(name: str, relays: Iterable[Relay], key: Callable[[Relay], str]) -> list[Relay]:
    """The ``relays`` whose country or city, by ``key``, is the one called ``name``.
    A name with no letter or digit is nobody's."""
    wanted = _folded(name)
    return [relay for relay in relays if wanted and _folded(key(relay)) == wanted]


def _country_of(relay: Relay) -> str:
    return relay.country


def _city_of(relay: Relay) -> str:
    return relay.city


def choose_relays(
    wanted: tuple[str, ...] | Place, owned_only: bool, known: RelayList | None,
) -> tuple[str, ...]:
    """The relays of an exit, in the order to try them; none when nothing matches.

    A place takes its first ``MAX_EXIT_RELAYS`` by name, a fixed order, so that a
    site keeps seeing one address. A written list keeps its own order. With
    ``owned_only`` a relay that is not known to be Mullvad's own counts as rented.
    """
    listed = known.relays if known is not None else ()
    if isinstance(wanted, Place):
        there = _named(wanted.country, listed, _country_of)
        if wanted.city:
            there = _named(wanted.city, there, _city_of)
        return tuple(sorted(relay.name for relay in there if relay.owned or not owned_only)[:MAX_EXIT_RELAYS])
    if not owned_only:
        return wanted
    owned = {relay.name for relay in listed if relay.owned}
    return tuple(name for name in wanted if name in owned)


def _close_to(name: str, known: Iterable[str]) -> str:
    """The end of a message about a name nothing has: up to three that are near it."""
    wanted = _folded(name)
    by_folded = {_folded(other): other for other in sorted(set(known))}
    longer = [folded for folded in by_folded if wanted and folded.startswith(wanted)]
    alike = difflib.get_close_matches(wanted, by_folded, n=3)
    near = [by_folded[folded] for folded in dict.fromkeys(longer + alike)][:3]
    return f". Close to it: {', '.join(near)}" if near else ""


def why_no_relay(
    wanted: tuple[str, ...] | Place, owned_only: bool, known: RelayList | None,
) -> str:
    """Why `choose_relays` found none, as one sentence, or ``""`` when it found some.

    It repeats the place as it was written, so a caller that shows it takes out
    what may be a key pasted by mistake.
    """
    if choose_relays(wanted, owned_only, known):
        return ""
    if not isinstance(wanted, Place) and not wanted:
        return "it names no relay"
    if known is None:
        return "there is no usable list of mullvad's servers"
    if not isinstance(wanted, Place):
        return "mullvad owns none of its relays"
    there = _named(wanted.country, known.relays, _country_of)
    if not there:
        near = _close_to(wanted.country, map(_country_of, known.relays))
        return f'mullvad has no country "{wanted.country}"{near}'
    place = there[0].country
    if wanted.city:
        in_city = _named(wanted.city, there, _city_of)
        if not in_city:
            return f'mullvad has no city "{wanted.city}" in {place}{_close_to(wanted.city, map(_city_of, there))}'
        place = f"{in_city[0].city}, {place}"
    return f"mullvad has servers in {place}, and owns none of them"


def exit_from_json(value: object) -> tuple[str, ...] | Place:
    """What an exit is in ``VPN_EXITS`` and WebFetch's config: a list of relays, or
    an object with ``country`` and ``city`` alone. ``ValueError`` for anything else."""
    if isinstance(value, list) and all(isinstance(relay, str) for relay in value):
        return tuple(value)
    if (
        isinstance(value, dict) and set(value) == {"country", "city"}
        and all(isinstance(name, str) for name in value.values())
    ):
        return Place(value["country"], value["city"])
    raise ValueError("an exit that is no list of relays and no place")


@dataclass(frozen=True)
class Way:
    """How one connection goes through the VPN: by the tunnel's own exit, or by
    the first of ``relays`` that works.

    Ask ``exit`` which of the two it is, never whether there are relays. An exit
    with another name than ``DEFAULT_EXIT`` and none is misconfigured, and the
    read fails.
    """

    exit: str = DEFAULT_EXIT
    relays: tuple[str, ...] = ()


@dataclass(frozen=True)
class VpnRoute:
    """The hosts read through the VPN, and its proxy. No hosts when the VPN is off.

    ``ALL_HOSTS`` among them is every host. An entry after ``DIRECT_MARK``, with
    its subdomains, is read directly, and wins over the rest. ``follows_state``
    is off for a caller that asks about the VPN itself, which must not be answered
    by a direct read while the VPN is suspended. ``exits`` is what each named exit
    was given, and `relays_of` the relays that makes, those Mullvad owns alone with
    ``owned_only``. ``host_exits`` is the exit of each host that has its own, with
    its subdomains, whether or not ``hosts`` has it.
    """

    hosts: tuple[str, ...] = ()
    proxy: tuple[str, int] = VPN_PROXY
    follows_state: bool = True
    exits: tuple[tuple[str, tuple[str, ...] | Place], ...] = ()
    host_exits: tuple[tuple[str, str], ...] = ()
    owned_only: bool = False

    @property
    def reads_any(self) -> bool:
        """Whether any host is read through the VPN, so that a caller's client has
        to know the route."""
        return bool(self.hosts or self.host_exits)

    def way(self, host: str, public: bool) -> Way | None:
        """How a connection to ``host`` goes through the VPN, or None when it is
        a direct one.

        ``host`` has been through `net_guard.normal_host`. ``public`` says every
        checked address is public: a private one was granted by the operator and
        is on our own network, which the tunnel does not reach.
        """
        if not public:
            return None
        through = [entry for entry in self.hosts if not entry.startswith(DIRECT_MARK)]
        direct = [entry[len(DIRECT_MARK):] for entry in self.hosts if entry.startswith(DIRECT_MARK)]
        if _is_listed(host, direct):
            return None
        name = self._own_exit(host)
        if name is None:
            if not (ALL_HOSTS in through or _is_listed(host, through)):
                return None
            name = DEFAULT_EXIT
        if self.follows_state and reads_go_direct(STATE_FILE):
            return None
        if name == DEFAULT_EXIT:
            return Way()
        return Way(name, self.relays_of(name))

    def relays_of(self, name: str) -> tuple[str, ...]:
        """The relays of the exit ``name`` as the published list has them now. None
        for a name that is no exit. An answer kept would miss the next list."""
        wanted = dict(self.exits).get(name, ())
        needs_list = isinstance(wanted, Place) or (self.owned_only and wanted)
        return choose_relays(wanted, self.owned_only, read_relays() if needs_list else None)

    def _own_exit(self, host: str) -> str | None:
        """The exit of the ``host_exits`` entry with the most labels, or None."""
        best, name = -1, None
        for entry, exit_name in self.host_exits:
            if entry == ALL_HOSTS:
                labels = 0
            elif _is_listed(host, (entry,)):
                labels = entry.count(".") + 1
            else:
                continue
            if labels > best:
                best, name = labels, exit_name
        return name


def through_exit(route: VpnRoute, name: str) -> VpnRoute:
    """``route`` for a read told to leave by the exit ``name``: every public host
    does, whatever the settings say of it and with the VPN suspended or not."""
    return VpnRoute(
        (ALL_HOSTS,), route.proxy, follows_state=False,
        exits=route.exits, host_exits=((ALL_HOSTS, name),), owned_only=route.owned_only,
    )


def vpn_addresses(addresses) -> list[str]:
    """The IPv4 ones, as text and in order: the tunnel has an IPv4 address alone."""
    kept = []
    for address in addresses:
        try:
            kept.append(str(ipaddress.IPv4Address(str(address))))
        except ValueError:
            continue
    return kept


def _connect_request(address: str, port: int) -> bytes:
    """The CONNECT for a checked address. ``ValueError`` for a name or IPv6."""
    target = f"{ipaddress.IPv4Address(str(address))}:{int(port)}"
    return f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode("ascii")


def _connect_accepted(head: bytes) -> bool:
    """Whether the proxy's reply opened the tunnel: a complete 200 status line."""
    return _ACCEPTED.match(head) is not None


# By relay, in this process: the address found with when, and when it last failed.
_relay_addresses: dict[str, tuple[str, float]] = {}
_relay_failures: dict[str, float] = {}


def relay_proxy_host(relay: str) -> str:
    """The name of the SOCKS5 proxy on a relay such as ``pl-waw-wg-101``."""
    return f"{relay.replace('-wg-', '-wg-socks5-', 1)}.relays.mullvad.net"


def relay_address(
    relay: str, resolve: Callable[[str, int], Iterable], *, clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """The address of a relay's proxy, or None, which counts as a relay that is down.

    ``resolve`` takes a name and a port, as `net_guard`'s does, and may block for
    as long as it likes: this comes before the VPN's proxy is connected to. An
    answer outside ``RELAY_PROXY_NETWORK`` is not taken, or DNS would choose what
    the VPN container connects to. One inside it is kept for an hour.
    """
    found = _relay_addresses.get(relay)
    if found is not None and clock() - found[1] < _RELAY_ADDRESS_KEPT_SECONDS:
        return found[0]
    try:
        answers = vpn_addresses(resolve(relay_proxy_host(relay), RELAY_PROXY_PORT))
    except OSError:
        return None
    for address in answers:
        if ipaddress.IPv4Address(address) in RELAY_PROXY_NETWORK:
            _relay_addresses[relay] = (address, clock())
            return address
    return None


def relay_failed(relay: str, *, clock: Callable[[], float] = time.monotonic) -> None:
    """Put ``relay`` last in `relay_order` for five minutes."""
    _relay_failures[relay] = clock()


def relay_order(relays: Iterable[str], *, clock: Callable[[], float] = time.monotonic) -> list[str]:
    """``relays`` in the order to try them: as written, those that failed lately last.

    As written, so that a site keeps seeing one address from every reader.
    """
    now = clock()
    working: list[str] = []
    failed: list[str] = []
    for relay in relays:
        at = _relay_failures.get(relay)
        lately = at is not None and now - at < _RELAY_FAILURE_SECONDS
        (failed if lately else working).append(relay)
    return working + failed


class RelayFailed(ConnectionError):
    """The relay's proxy was not reached, or is no SOCKS5 proxy. Try the next relay."""


class SiteFailed(ConnectionError):
    """The relay answered and did not reach the site. Another relay is not tried."""


#: What an exchange yields, and is sent, as `Handshake` says.
_Steps = Generator[bytes | int, bytes | None, None]


class Handshake:
    """The exchange that opens a connection, as steps for a caller's own I/O.

    `handshake` makes one. It is used like a generator: ``send(None)`` first, then
    ``send`` with the answer to each step until ``StopIteration``. A step is bytes
    to write, answered with None, or a count of bytes to read, answered with
    exactly that many, or with fewer when the connection ended. No step reads past
    the exchange, since what follows is the site's.

    When the caller's own clock or socket ends it, `failure` says whose fault that
    is. Until ``relay_answered`` the caller waits ``RELAY_ANSWER_SECONDS`` at most.
    """

    def __init__(self, address: str, port: int, relay_address: str) -> None:
        self.relay_answered = False
        site = ipaddress.IPv4Address(str(address))
        self._through_relay = relay_address != ""
        if not self._through_relay:
            self._steps: _Steps = self._open_tunnel(_connect_request(str(site), port))
            return
        relay = ipaddress.IPv4Address(str(relay_address))
        if relay not in RELAY_PROXY_NETWORK:
            raise ValueError("not a relay's address")
        self._steps = self._ask_relay(
            _connect_request(str(relay), RELAY_PROXY_PORT),
            b"\x05\x01\x00\x01" + site.packed + int(port).to_bytes(2, "big"),
        )

    def __iter__(self) -> Handshake:
        return self

    def __next__(self) -> bytes | int:
        return next(self._steps)

    def send(self, answer: bytes | None) -> bytes | int:
        return self._steps.send(answer)

    def failure(self, reason: str) -> ConnectionError:
        """The error for an exchange that ended here."""
        if not self._through_relay:
            return ConnectionError(reason)
        return SiteFailed(reason) if self.relay_answered else RelayFailed(reason)

    def _read(self, count: int) -> Generator[bytes | int, bytes | None, bytes]:
        answer = yield count
        if answer is None or len(answer) != count:
            raise self.failure("the connection ended in the middle of an answer")
        return answer

    def _open_tunnel(self, request: bytes) -> _Steps:
        yield request
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            if len(head) >= MAX_REPLY_HEAD_BYTES:
                raise self.failure("the VPN proxy's answer is too long")
            head += yield from self._read(1)
        if not _connect_accepted(head):
            raise self.failure("the VPN proxy opened no tunnel")

    def _ask_relay(self, request: bytes, site: bytes) -> _Steps:
        yield from self._open_tunnel(request)
        yield b"\x05\x01\x00"
        if (yield from self._read(2)) != b"\x05\x00":
            raise RelayFailed("the relay's proxy does not speak SOCKS5")
        self.relay_answered = True
        yield site
        version, code, reserved, kind = yield from self._read(4)
        if version != 5:
            raise RelayFailed("the relay's proxy does not speak SOCKS5")
        if code != 0:
            raise SiteFailed(f"the relay did not reach the site (SOCKS5 error {code})")
        if reserved != 0 or kind not in (1, 3, 4):
            raise RelayFailed("the relay's proxy does not speak SOCKS5")
        # The address the relay connected from, which nothing needs.
        if kind == 3:
            length = (yield from self._read(1))[0]
        else:
            length = 4 if kind == 1 else 16
        yield from self._read(length + 2)


def handshake(address: str, port: int, relay_address: str = "") -> Handshake:
    """What to say to the VPN's proxy for a connection to a checked site address.

    Make it before connecting to the proxy, which closes a connection that says
    nothing for one second: a relay is given by its address, so `relay_address`
    has been asked by then. A proxy that cannot be connected to is the VPN's
    failure, whatever the relay. ``""`` is the tunnel's own exit. ``ValueError`` for a
    site or relay that is not an IPv4 address, or a relay outside its network,
    the None of a relay that was not found included.
    """
    return Handshake(address, port, relay_address)


class ExitUnavailable(ConnectionError):
    """No relay of a named exit answered, or it has none. The read fails: another of
    the site's addresses would go by the same exit."""

    def __init__(self, name: str) -> None:
        super().__init__(f"no relay of the VPN exit {name!r} answered")
        self.exit = name


class Opening:
    """One attempt at one of a site's addresses, by one `Way`: which relay is next,
    how long each step may take, and whose fault a failure is.

    `openings` makes them, and `open_connection` or `open_connection_async` uses
    one. Afterwards ``relay`` is the relay the connection leaves from, or ``""``.
    """

    def __init__(
        self, way: Way, address: str, port: int, *, resolve: Callable[[str, int], Iterable],
        deadline: float, addresses_left: int, clock: Callable[[], float],
    ) -> None:
        self.way = way
        self.address = address
        self.port = port
        self.relay = ""
        self._resolve = resolve
        self._clock = clock
        self._deadline = deadline
        self._addresses_left = addresses_left
        self._relays_left = 0
        self._until = clock() + self.share_seconds
        self._waits_for_relay = False

    @property
    def share_seconds(self) -> float:
        """An equal share of the time left for this and the addresses after it."""
        return max(0.0, self._deadline - self._clock()) / self._addresses_left

    def relays(self) -> Iterator[str]:
        """The relays to try, or ``""`` alone for the tunnel's own exit."""
        if self.way.exit == DEFAULT_EXIT:
            yield ""
            return
        order = relay_order(self.way.relays, clock=self._clock)
        for index, relay in enumerate(order):
            if self._clock() >= self._deadline:
                return
            self._relays_left = len(order) - index
            yield relay

    @property
    def relay_seconds(self) -> float:
        """The most to wait for this relay. It leaves an equal part to each relay
        after it and to the site, where that is less than ``RELAY_ANSWER_SECONDS``."""
        left = max(0.0, self._deadline - self._clock())
        return min(RELAY_ANSWER_SECONDS, left / (self._relays_left + 1))

    def look_up(self, relay: str) -> str | None:
        """`relay_address`, which may block, and ``""`` for no relay."""
        return relay and relay_address(relay, self._resolve, clock=self._clock)

    def start(self, relay: str, found: str | None) -> Handshake | None:
        """What to say to the proxy, or None when the relay was not found in time."""
        if found is None:
            self._relay_is_down(relay, "its address was not found")
            return None
        if relay and self._clock() >= self._deadline:
            # The name server was slow, not the relay, and the address is kept now.
            log.info("VPN exit %s: no time left after looking up relay %s", self.way.exit, relay)
            return None
        self.relay = relay
        self._steps = handshake(self.address, self.port, found)
        if relay:
            self._until = self._clock() + self.relay_seconds
            self._waits_for_relay = True
        return self._steps

    def seconds_left(self) -> float:
        """The timeout of the next connect, read or write; ``TimeoutError`` for none."""
        if self._waits_for_relay and self._steps.relay_answered:
            self._waits_for_relay = False
            self._until = self._clock() + self.share_seconds
        left = self._until - self._clock()
        if left <= 0:
            raise TimeoutError("the VPN took too long")
        return left

    def failed(self, error: Exception) -> None:
        """Say that the exchange ended with ``error``. Returns when the next relay is
        to be tried, and raises for a failure that another one would not change."""
        if not self.relay:
            raise error
        if not isinstance(error, (RelayFailed, SiteFailed)):
            error = self._steps.failure(type(error).__name__)
        if isinstance(error, RelayFailed):
            self._relay_is_down(self.relay, str(error))
            return
        log.info("VPN exit %s: no site through relay %s: %s", self.way.exit, self.relay, error)
        raise error

    def _relay_is_down(self, relay: str, reason: str) -> None:
        relay_failed(relay, clock=self._clock)
        log.info("VPN exit %s: no answer from relay %s: %s", self.way.exit, relay, reason)


def openings(
    way: Way, addresses: Iterable[str], port: int, seconds: float, resolve: Callable[[str, int], Iterable],
    *, clock: Callable[[], float] = time.monotonic,
) -> Iterator[Opening]:
    """An `Opening` for each of a site's addresses, which share ``seconds`` to connect.

    ``addresses`` have been through `vpn_addresses`. A relay's answer is waited for
    first, and the site's addresses share what is left then: the proxy is silent
    while an address does not answer, so without shares the first would use up the
    time of the rest. ``resolve`` finds a relay, as for `relay_address`.
    """
    addresses = list(addresses)
    deadline = clock() + seconds
    for index, address in enumerate(addresses):
        if index and clock() >= deadline:
            return
        yield Opening(
            way, address, port, resolve=resolve, deadline=deadline,
            addresses_left=len(addresses) - index, clock=clock,
        )


class ProxyStream(Protocol):
    def read(self, count: int, /, timeout: float) -> bytes: ...

    def write(self, data: bytes, /, timeout: float) -> None: ...

    def close(self) -> None: ...


_Stream = TypeVar("_Stream", bound=ProxyStream)


def open_connection(opening: Opening, connect: Callable[[float], _Stream]) -> _Stream:
    """A connection to the opening's site, on a stream to the VPN's proxy.

    ``connect`` takes a timeout and returns the stream: ``read(count, timeout=)``,
    ``write(data, timeout=)`` and ``close()``, as httpcore's have. What it raises is
    the VPN's failure and is passed on, since no other relay would answer either.
    Raises `ExitUnavailable` when no relay answered, `SiteFailed` when one did and
    the site did not, and for the tunnel's own exit whatever ended the exchange.
    """
    for relay in opening.relays():
        steps = opening.start(relay, opening.look_up(relay))
        if steps is None:
            continue
        stream = connect(opening.seconds_left())
        try:
            answer = None
            while True:
                try:
                    step = steps.send(answer)
                except StopIteration:
                    return stream
                if isinstance(step, bytes):
                    stream.write(step, timeout=opening.seconds_left())
                    answer = None
                    continue
                answer = b""
                while len(answer) < step:
                    piece = stream.read(step - len(answer), timeout=opening.seconds_left())
                    if not piece:
                        break
                    answer += piece
        except Exception as error:
            stream.close()
            opening.failed(error)
        except BaseException:
            stream.close()
            raise
    raise ExitUnavailable(opening.way.exit)


class ProxySocket:
    """A socket to the VPN's proxy, as the stream `open_connection` asks for."""

    def __init__(self, proxy: tuple[str, int], seconds: float) -> None:
        self.sock = socket.create_connection(proxy, timeout=seconds)

    def read(self, count: int, timeout: float) -> bytes:
        self.sock.settimeout(timeout)
        return self.sock.recv(count)

    def write(self, data: bytes, timeout: float) -> None:
        self.sock.settimeout(timeout)
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


async def open_connection_async(
    opening: Opening, connect: Callable[[float], Awaitable], *, executor: Executor | None = None,
):
    """`open_connection` on asyncio, with the stream's ``aclose()``. A relay is looked
    up in ``executor``, or the loop's own, for as long as its answer is waited for."""
    loop = asyncio.get_running_loop()
    for relay in opening.relays():
        found = "" if not relay else None
        if relay:
            try:
                found = await asyncio.wait_for(
                    loop.run_in_executor(executor, opening.look_up, relay), opening.relay_seconds)
            except TimeoutError:
                pass
        steps = opening.start(relay, found)
        if steps is None:
            continue
        stream = await connect(opening.seconds_left())
        try:
            answer = None
            while True:
                try:
                    step = steps.send(answer)
                except StopIteration:
                    return stream
                if isinstance(step, bytes):
                    await stream.write(step, timeout=opening.seconds_left())
                    answer = None
                    continue
                answer = b""
                while len(answer) < step:
                    piece = await stream.read(step - len(answer), timeout=opening.seconds_left())
                    if not piece:
                        break
                    answer += piece
        except Exception as error:
            await stream.aclose()
            opening.failed(error)
        except BaseException:
            await stream.aclose()
            raise
    raise ExitUnavailable(opening.way.exit)
