"""Chrome's only way out of the container: a forward proxy holding the SSRF rule.

A page runs attacker-chosen code, and a task chooses where the browser goes, so
what Chrome may connect to cannot be decided by checking the URL a caller asked
for: redirects, subresources, WebSockets and a DNS answer that changes all
happen later, inside Chrome. Every one of them reaches this process as a request
to connect, with the name still unresolved (Chrome resolves nothing itself when
it has a proxy), so the check sits where the connection is made. It is the rule
WebFetch uses, `lib/istota_net_guard.py`, applied to every resolved address, and
the connection goes to an address it checked.

That covers the rest of the container too. The API on 9223, the liveness port,
the debugging ports and VNC all answer on loopback, which a page would otherwise
reach directly, since Chrome sends loopback past a proxy unless told otherwise
(`chrome_args`). WebRTC's UDP is the one route a proxy does not see, and the
managed policy in `chrome-policy.json` turns it off.

`BROWSER_PRIVATE_HOSTS` is the operator's grant, `[browser] private_hosts` in
istota's config: names that may resolve to a private address, or `*.corp.example`
for every name below one. No grant reaches loopback. A granted name that resolves
to the container's own network address would reach the API, which wants a token no
page has.

`BROWSER_OWN_HOSTS` is the install's own names (`webui.origin.own_hosts`), which
`istota-stack` reads from `[site]`. A request to one is refused by name, on any
port, before a grant is read or the name resolved: it is Istota's web app, which
a task has no business in, and its public name resolves to a public address.

`VPN_HOSTS` is `[vpn]`'s `VpnRoute.hosts`: names whose connections go through the VPN
container's proxy (`lib/istota_vpn_route.py`), decided after the address check and
once per connection. The proxy is given the checked address. When it cannot
connect, the request fails; nothing here goes out directly instead, unless the
host has suspended the VPN and lets its sites be read so (`reads_go_direct` there).
`VPN_EXITS` is the same route's named exits and the hosts that have one, as JSON. An
exit none of whose relays answers fails the request; it leaves by no other exit.

A task can ask to read a page by an exit, whatever the settings say of its host.
browse_api then gives that page's context a port of its own (`exit_port`), one per
Chrome and exit, whose listener sends every host by that exit and has no private
grants. The port is what picks the exit, and a page can reach none of them. The
listener also keeps which relay each connection left by (`relay_used`).

This is not a sandbox. Code that escapes Chrome's sandbox could open its own
sockets; only a firewall outside the container stops that.
TLS is tunnelled untouched, so a site sees Chrome's own fingerprint.

Chrome reports every refused CONNECT as one code, so this process also keeps why
it could not connect, for browse_api to name (`failure_cause`). Each Chrome has a
port of its own here, and the record is kept per port: one user's lookup finds
only what that user's own Chrome asked for.

stdlib and the vendored guard only, one process, started by `entrypoint.sh`. If
it is down Chrome reaches nothing, which is the side to fail on.
"""

import asyncio
from collections import OrderedDict
import http.client
import ipaddress
import json
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import socket
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from lib.istota_net_guard import (
    checked_addresses, first_non_public, is_own_host, normal_host, resolve_host,
)
from lib.istota_vpn_route import (
    ALL_HOSTS, DEFAULT_EXIT, ExitUnavailable, VpnRoute, exit_from_json, open_connection_async, openings,
    through_exit, vpn_addresses,
)

log = logging.getLogger("egress_proxy")

PROXY_PORT = 9225  # the first instance's; slot N listens on PROXY_PORT + N
EXIT_PORT = 9400  # the first instance's first exit; `exit_port` has the rest
EXITS_PER_SLOT = 32
MAX_HEAD_BYTES = 64 * 1024
MAX_CONNECTIONS = 1024
HEAD_TIMEOUT_S = 30
CONNECT_TIMEOUT_S = 15
DNS_TIMEOUT_S = 15
PUMP_BUFFER_BYTES = 64 * 1024
# A far end can ignore a close, and a slot it holds is every user's.
RELAY_TICK_S = 5
CLOSE_GRACE_S = 30
TUNNEL_IDLE_S = 600

# A black-hole nameserver stalls a lookup past its deadline; the thread stays
# busy, so this pool is its own and lookups cannot take the loop's default one.
_dns_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="egress-dns")

REFUSED_BODY = b"Refused: this is a private address, which the browser may not reach.\n"
OWN_ADDRESS_BODY = b"Refused: this is Istota's own web address, which the browser may not open.\n"
# How browse_api tells this refusal from a site's own 403. A site can send any
# header, and this relay does not read a head as Chrome does (1xx heads, bare LF),
# so what proves it is a value entrypoint.sh makes per start, not removing a name.
REFUSED_HEADER = "X-Istota-Refused"

DNS_FAILURE = "dns_failure"
CONNECT_TIMEOUT = "connect_timeout"
CONNECTION_REFUSED = "connection_refused"
UNREACHABLE = "unreachable"
PRIVATE_ADDRESS = "private_address_refused"
OWN_ADDRESS = "own_address_refused"
VPN_UNAVAILABLE = "vpn_unavailable"
VPN_NO_IPV4 = "vpn_no_ipv4"
VPN_EXIT_UNAVAILABLE = "vpn_exit_unavailable"
# With several addresses, the first of these any of them gave is the answer.
# `failure_cause` drops a word that is not here, and browse_api then repeats the
# navigation for nothing.
CAUSES = (
    CONNECT_TIMEOUT, CONNECTION_REFUSED, UNREACHABLE, DNS_FAILURE, PRIVATE_ADDRESS,
    OWN_ADDRESS, VPN_UNAVAILABLE, VPN_NO_IPV4, VPN_EXIT_UNAVAILABLE,
)

# Origin-form, which Chrome never sends a proxy, so no page can ask it.
CAUSE_PATH = "/failure-cause"
RELAY_PATH = "/relay-used"
FAILURES_KEPT = 64
RELAYS_KEPT = 512  # above the hosts one page connects to, which come after its own
FAILURE_TTL_S = 120


def chrome_args(slot=0):
    """The flags that put every Chrome connection through this proxy."""
    return [
        f"--proxy-server=http://127.0.0.1:{PROXY_PORT + slot}",
        "--proxy-bypass-list=<-loopback>",
    ]


def refusal_mark():
    return os.environ.get("BROWSER_REFUSAL_MARK", "")


def hosts_from(value):
    return [name.strip() for name in (value or "").split(",") if name.strip()]


def granted_hosts():
    return hosts_from(os.environ.get("BROWSER_PRIVATE_HOSTS", ""))


def own_hosts():
    return hosts_from(os.environ.get("BROWSER_OWN_HOSTS", ""))


def vpn_route():
    """The route of `VPN_HOSTS` and `VPN_EXITS`.

    With exits it cannot read, every host is one with an exit that has no relays,
    and fails: which of them must not use the default exit is not known.
    """
    try:
        named = _named_exits(os.environ.get("VPN_EXITS", ""))
    except (ValueError, RecursionError):
        log.error("VPN_EXITS cannot be read, so every public site is refused")
        return VpnRoute((ALL_HOSTS,), follows_state=False, host_exits=((ALL_HOSTS, ""),))
    return VpnRoute(tuple(hosts_from(os.environ.get("VPN_HOSTS", ""))), **named)


def _named_exits(text):
    """`VpnRoute`'s fields that `VPN_EXITS` has, by name, or ValueError."""
    if not text.strip():
        return {}
    settings = json.loads(text)
    exits = settings.get("exits") if isinstance(settings, dict) else None
    hosts = settings.get("hosts") if isinstance(settings, dict) else None
    if not isinstance(exits, dict) or not isinstance(hosts, dict):
        raise ValueError("not the two tables")
    if not all(isinstance(name, str) for name in hosts.values()):
        raise ValueError("a host with no exit's name")
    owned_only = settings.get("owned_only", False)
    if not isinstance(owned_only, bool):
        raise ValueError("owned_only is no bool")
    return {
        "exits": tuple((name, exit_from_json(value)) for name, value in exits.items()),
        "host_exits": tuple(hosts.items()),
        "owned_only": owned_only,
    }


def is_up(timeout=1):
    """Whether the proxy accepts a connection, for the deep liveness probe."""
    try:
        socket.create_connection(("127.0.0.1", PROXY_PORT), timeout=timeout).close()
        return True
    except OSError:
        return False


def exit_names(route=None):
    """The exits a page can be read by: the tunnel's own first, or none when none is configured."""
    exits = (route or vpn_route()).exits
    return (DEFAULT_EXIT, *(name for name, _ in exits))[:EXITS_PER_SLOT] if exits else ()


def exit_port(slot, name, route=None):
    """The port that reads for that slot's Chrome by the exit ``name``, or ValueError."""
    return EXIT_PORT + EXITS_PER_SLOT * slot + exit_names(route).index(name)


def listeners(instances, private_hosts, route=None):
    """``(port, private grants, route)`` for every port this process listens on."""
    route = route or vpn_route()
    found = [(PROXY_PORT + slot, private_hosts, route) for slot in range(instances)]
    for slot in range(instances):
        for name in exit_names(route):
            found.append((exit_port(slot, name, route), (), through_exit(route, name)))
    return found


def _asked_of(port, path, host, host_port, since):
    """What the listener on ``port`` has at ``path`` for host:host_port, or "". Never raises."""
    query = urlencode({"host": host, "port": host_port, "since": since})
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", f"{path}?{query}", headers={REFUSED_HEADER: refusal_mark()})
        response = connection.getresponse()
        answer = response.read(64).decode("ascii", "replace")
        return answer if response.status == 200 else ""
    except (OSError, http.client.HTTPException, ValueError):
        return ""
    finally:
        connection.close()


def failure_cause(slot, host, port, since, exit_name=None):
    """Why this proxy last failed to connect that slot's Chrome to host:port, or None.

    ``exit_name`` is the exit a task asked for, whose listener keeps its own.
    ``since`` is a ``time.monotonic()`` reading, one clock for every process here:
    nothing older is answered. Never raises, since it only words an error.
    """
    if exit_name is None:
        asked = PROXY_PORT + slot
    elif exit_name in exit_names():
        asked = exit_port(slot, exit_name)
    else:
        return None
    cause = _asked_of(asked, CAUSE_PATH, host, port, since)
    return cause if cause in CAUSES else None


def relay_used(slot, exit_name, host, port, since):
    """The relay that slot's Chrome last reached host:port by, on the exit's listener.

    None when nothing is known, as for the tunnel's own exit, and for a relay that
    is no longer one of the exit's. ``since`` is `failure_cause`'s, and this never
    raises either.
    """
    relays = vpn_route().relays_of(exit_name)
    if not relays:
        return None
    relay = _asked_of(exit_port(slot, exit_name), RELAY_PATH, host, port, since)
    return relay if relay in relays else None


def _remember(record, host, port, value, kept):
    record.pop((host, port), None)
    record[(host, port)] = (time.monotonic(), value)
    while len(record) > kept:
        record.popitem(last=False)
    _expire(record)


def _expire(record):
    oldest = time.monotonic() - FAILURE_TTL_S
    while record and next(iter(record.values()))[0] < oldest:
        record.popitem(last=False)


def _asked(head, records):
    """The answer to `_asked_of` out of ``records``, by path: a value, "" for none, or
    None if this is not that.

    Behind the per-start value as well, which nothing outside this container's
    own processes is given.
    """
    lines = head.decode("latin-1").split("\r\n")
    path = next((path for path in records if lines[0].startswith(f"GET {path}?")), None)
    if path is None:
        return None
    sent = [line.split(":", 1)[1].strip() for line in lines[1:]
            if line.lower().startswith(f"{REFUSED_HEADER.lower()}:")]
    if not refusal_mark() or sent != [refusal_mark()]:
        return None
    try:
        query = parse_qs(urlsplit(lines[0].split(" ")[1]).query)
        wanted = (query["host"][0], int(query["port"][0]))
        since = float(query["since"][0])
    except (KeyError, ValueError):
        return None
    _expire(records[path])
    at, value = records[path].get(wanted, (0.0, ""))
    return value if at >= since else ""


def is_loopback(address):
    """Loopback in any spelling, and the unspecified address, which connects to it."""
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_unspecified


def _split_authority(authority):
    """``(host, port)`` from ``host:port`` or ``[v6]:port``, or None."""
    try:
        parts = urlsplit(f"//{authority}")
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host or port is None or parts.path or parts.query or parts.username:
        return None
    return host, port


def _parse_head(head):
    """``(method, host, port, outgoing head or None)``, or None if it cannot be placed.

    The outgoing head is None for CONNECT, which sends nothing of its own.
    """
    try:
        lines = head.decode("latin-1").split("\r\n")
        method, target, version = lines[0].split(" ")
    except ValueError:
        return None
    if not version.startswith("HTTP/"):
        return None
    if method == "CONNECT":
        authority = _split_authority(target)
        return None if authority is None else (method, *authority, None)
    try:
        parts = urlsplit(target)
        host, port = parts.hostname, parts.port or 80
    except ValueError:
        return None
    if parts.scheme != "http" or not host:
        return None
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    kept = [f"{method} {path} {version}"]
    for line in lines[1:]:
        if not line:
            continue
        name = line.split(":", 1)[0].strip().lower()
        if name == "connection" or name.startswith("proxy-"):
            continue
        kept.append(line)
    # One request per connection, with the response saying so too: the relay does
    # not read framing, so a second request on this socket would go to this host.
    kept.append("Connection: close")
    return method, host, port, ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


async def _answer(writer, status, reason, body=b"", extra_headers=""):
    writer.write(
        f"HTTP/1.1 {status} {reason}\r\nContent-Type: text/plain\r\n{extra_headers}"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body
    )
    await writer.drain()


async def _forward_response_head(reader, writer):
    """Pass the response head on saying the connection closes, as the request did."""
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        writer.write(exc.partial)
        return
    lines = head.decode("latin-1").split("\r\n")
    kept = [lines[0]]
    for line in lines[1:]:
        if not line:
            continue
        name = line.split(":", 1)[0].strip().lower()
        if name in ("connection", "keep-alive", "proxy-connection"):
            continue
        kept.append(line)
    kept.append("Connection: close")
    writer.write(("\r\n".join(kept) + "\r\n\r\n").encode("latin-1"))


async def _pump(reader, writer, activity, *, head=None):
    try:
        if head is not None:
            await head(reader, writer)
            await writer.drain()
            activity[0] = time.monotonic()
        while True:
            data = await reader.read(PUMP_BUFFER_BYTES)
            if not data:
                break
            activity[0] = time.monotonic()
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        pass
    finally:
        if writer.can_write_eof():
            try:
                writer.write_eof()
            except (OSError, RuntimeError):
                pass


async def _relay(reader, writer, upstream_reader, upstream_writer, *, plain_http):
    """Carry both directions until both end, an end goes unanswered, or nothing moves."""
    activity = [time.monotonic()]
    head = _forward_response_head if plain_http else None
    pending = {
        asyncio.create_task(_pump(reader, upstream_writer, activity)),
        asyncio.create_task(_pump(upstream_reader, writer, activity, head=head)),
    }
    first_end = None
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=RELAY_TICK_S, return_when=asyncio.FIRST_COMPLETED,
            )
            now = time.monotonic()
            if done and first_end is None:
                first_end = now
            if first_end is not None and now - max(first_end, activity[0]) >= CLOSE_GRACE_S:
                break
            if now - activity[0] >= TUNNEL_IDLE_S:
                break
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


def _connect_failure(error):
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return CONNECT_TIMEOUT
    if isinstance(error, ConnectionRefusedError):
        return CONNECTION_REFUSED
    return UNREACHABLE


async def _open_checked(addresses, port, connect, remember):
    """``(streams, None)``, or ``(None, cause)`` when no address answered.

    A cause is remembered as soon as an address gives one: the rest can take
    longer to fail than browse_api waits for the page.
    """
    causes = set()
    for address in addresses:
        try:
            return await asyncio.wait_for(connect(address, port), CONNECT_TIMEOUT_S), None
        except (OSError, asyncio.TimeoutError) as error:
            causes.add(_connect_failure(error))
            cause = next(known for known in CAUSES if known in causes)
            remember(cause)
    return None, cause


class _ProxyStream:
    """A connection to the VPN's proxy, as the stream `open_connection_async` asks for.

    What the site sends early stays in the reader.
    """

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer

    async def read(self, count, timeout):
        return await asyncio.wait_for(self.reader.read(count), timeout)

    async def write(self, data, timeout):
        self.writer.write(data)
        await asyncio.wait_for(self.writer.drain(), timeout)

    async def aclose(self):
        self.writer.close()


async def _open_checked_via_vpn(way, addresses, port, proxy, resolve, remember, left_by):
    """`_open_checked` through the VPN's proxy, one CONNECT_TIMEOUT_S for them all.

    ``left_by`` is told the relay of a connection that has one.
    """
    addresses = vpn_addresses(addresses)
    if not addresses:
        return None, VPN_NO_IPV4

    async def connect(seconds):
        return _ProxyStream(*await asyncio.wait_for(asyncio.open_connection(*proxy), seconds))

    for opening in openings(way, addresses, port, CONNECT_TIMEOUT_S, resolve):
        try:
            stream = await open_connection_async(opening, connect, executor=_dns_pool)
            if opening.relay:
                left_by(opening.relay)
            return (stream.reader, stream.writer), None
        except ExitUnavailable as error:
            log.info("%s", error)
            return None, VPN_EXIT_UNAVAILABLE
        except OSError:
            remember(VPN_UNAVAILABLE)
    return None, VPN_UNAVAILABLE


async def _handle(reader, writer, *, private_hosts, own_hosts, resolve, connect, slots, failures, relays, vpn):
    upstream_writer = None
    try:
        if slots.locked():
            await _answer(writer, 503, "Service Unavailable")
            return
        async with slots:
            try:
                head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_S)
            except asyncio.LimitOverrunError:
                await _answer(writer, 431, "Request Header Fields Too Large")
                return
            except (asyncio.IncompleteReadError, asyncio.TimeoutError):
                return
            answer = _asked(head, {CAUSE_PATH: failures, RELAY_PATH: relays})
            if answer is not None:
                await _answer(writer, 200, "OK", answer.encode())
                return
            parsed = _parse_head(head)
            if parsed is None:
                await _answer(writer, 400, "Bad Request")
                return
            method, host, port, outgoing = parsed

            def remember(cause):
                _remember(failures, host, port, cause, FAILURES_KEPT)

            def left_by(relay):
                _remember(relays, host, port, relay, RELAYS_KEPT)

            async def bad_gateway(cause):
                # Host and port only: a plain-http target's path can hold a secret.
                log.info("failed %s %s:%s: %s", method, host, port, cause)
                remember(cause)
                await _answer(writer, 502, "Bad Gateway")

            async def refuse(cause, body):
                remember(cause)
                await _answer(writer, 403, "Forbidden", body, f"{REFUSED_HEADER}: {refusal_mark()}\r\n")

            if is_own_host(host, own_hosts):
                log.info("refused %s %s:%s, which is istota's own address", method, host, port)
                await refuse(OWN_ADDRESS, OWN_ADDRESS_BODY)
                return
            loop = asyncio.get_running_loop()
            try:
                addresses, refused = await asyncio.wait_for(
                    loop.run_in_executor(
                        _dns_pool,
                        lambda: checked_addresses(host, port, private_hosts=private_hosts, resolve=resolve),
                    ),
                    DNS_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                await bad_gateway(DNS_FAILURE)
                return
            if refused is None and any(is_loopback(address) for address in addresses):
                refused = next(a for a in addresses if is_loopback(a))
                addresses = []
            if refused is not None:
                log.info("refused %s %s:%s, which resolves to %s", method, host, port, refused)
                await refuse(PRIVATE_ADDRESS, REFUSED_BODY)
                return
            if not addresses:
                await bad_gateway(DNS_FAILURE)
                return
            way = vpn.way(normal_host(host), first_non_public(map(ipaddress.ip_address, addresses)) is None)
            if way is None:
                opened, cause = await _open_checked(addresses, port, connect, remember)
            else:
                opened, cause = await _open_checked_via_vpn(
                    way, addresses, port, vpn.proxy, resolve or resolve_host, remember, left_by)
            if opened is None:
                await bad_gateway(cause)
                return
            failures.pop((host, port), None)
            upstream_reader, upstream_writer = opened

            if outgoing is None:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                upstream_writer.write(outgoing)
                await upstream_writer.drain()
            await _relay(reader, writer, upstream_reader, upstream_writer, plain_http=outgoing is not None)
    except (ConnectionError, OSError):
        pass
    finally:
        for stream in (upstream_writer, writer):
            if stream is not None:
                stream.close()


async def _open_connection(address, port):
    return await asyncio.open_connection(address, port)


async def serve(host, port, *, private_hosts=(), own_hosts=(), resolve=None, connect=_open_connection, slots=None,
                vpn=VpnRoute()):
    slots = slots or asyncio.Semaphore(MAX_CONNECTIONS)
    # Both (host, port) -> (when, what), oldest first.
    failures, relays = OrderedDict(), OrderedDict()

    async def handler(reader, writer):
        await _handle(reader, writer, private_hosts=private_hosts, own_hosts=own_hosts, resolve=resolve,
                      connect=connect, slots=slots, failures=failures, relays=relays, vpn=vpn)

    return await asyncio.start_server(handler, host, port, limit=MAX_HEAD_BYTES)


async def _main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    private_hosts = granted_hosts()
    own = own_hosts()
    vpn = vpn_route()
    # One limit over every instance, as when they shared a port.
    slots = asyncio.Semaphore(MAX_CONNECTIONS)
    instances = max(1, int(os.environ.get("BROWSER_MAX_INSTANCES", "2")))
    servers = [
        await serve("127.0.0.1", port, private_hosts=grants, own_hosts=own, slots=slots, vpn=route)
        for port, grants, route in listeners(instances, private_hosts, vpn)
    ]
    log.info(
        "listening on 127.0.0.1:%d-%d, %d private host(s) granted, own names: %s, through the VPN: %s, "
        "by an exit of their own: %s, exits a page can be read by: %s",
        PROXY_PORT, PROXY_PORT + instances - 1, len(private_hosts), ", ".join(own) or "none",
        ", ".join(vpn.hosts) or "none",
        ", ".join(f"{name} ({exit_name})" for name, exit_name in vpn.host_exits) or "none",
        ", ".join(exit_names(vpn)) or "none",
    )
    await asyncio.gather(*(server.serve_forever() for server in servers))


if __name__ == "__main__":
    asyncio.run(_main())
