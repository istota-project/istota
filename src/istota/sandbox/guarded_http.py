"""HTTP to a host somebody else chose, from the daemon's own network.

The address rule is `net_guard`'s, and this is the HTTP half beside it: a
request built against the address that was checked, so DNS cannot change its
answer between the check and the connect, and one send path that applies the
rule to every hop.

`pinned_request` builds that request: the URL's host replaced by the checked
address, the ``Host`` header and TLS SNI on the name. The `wordpress` and
`servarr` skill clients build theirs with it and keep their own send loops,
because both refuse redirects and have retry and ``outcome_unknown`` rules of
their own.

`guarded_send` is the whole path for the callers that have no such rules (the
shared-source fetchers: ICS feeds, OCM discovery and WebDAV):

- plain ``http`` only to a host on ``private_hosts`` unless the caller passes
  ``allow_plain_http`` (the RSS poller, and the servers a user connects in
  `service_http`: that user chose the scheme, and the request carries nothing
  but what is theirs), and a
  non-public address only for a listed host either way;
- each checked address in turn on a refused connection;
- no redirect unless ``max_redirects`` allows it, and then every hop checked
  from scratch: a hop may reach a non-public address only when its host is
  listed and is the original request's host, so a public feed cannot bounce
  the daemon onto an internal one, and a hop to another origin carries no
  ``auth`` and no ``Authorization`` header;
- the body read to at most ``max_bytes``, counted as it is decoded, a piece at
  a time (`lib.capped_decode`): one gzip or deflate encoding, and any other is
  ``bad_encoding``.

`decoded_pieces` and `read_capped` are that reader alone, for the two skill
clients and their own send loops.

`guarded_stream` is the same first hop for a body too large to hold in
memory (a file the web process passes on to a browser): no redirect at all,
and the body handed over as it arrives, under the same cap and deadline.

Every refusal is a `GuardRefused` with one code from `CODES`, and its text is
the code alone: no URL, path, query or response text, since a feed URL and a
share secret are bearer credentials.

A caller that reads web pages passes a `VpnRoute` as ``vpn``, the same one to
`new_client` and `guarded_send`, and each hop to one of its hosts goes through
the VPN's proxy or fails (`vpn_transport`). Everyone else leaves it out and
connects directly.

``trust_env=False`` on the client so a proxy variable cannot redirect the
traffic; the TLS trust store still honours ``SSL_CERT_FILE``.
"""

from __future__ import annotations

import base64
import ipaddress
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from istota.lib.capped_decode import ACCEPT_ENCODING, BadEncoding, BodyDecoder
from istota.sandbox import net_guard, vpn_transport
from istota.sandbox.vpn_route import Opening, VpnRoute, Way, openings, vpn_addresses

CODES = (
    "host_refused", "too_large", "redirect_refused", "connection_failed", "timeout",
    "vpn_unavailable", "vpn_no_ipv4", "vpn_exit_unavailable", "bad_encoding",
)

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Headers that described the bytes on the wire; the answer handed back carries
# the decoded body, so they no longer describe it.
_WIRE_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})


class GuardRefused(Exception):
    """A refused or failed fetch: its ``code``, and whether anything was sent.

    ``nothing_sent`` is true when the request that failed reached no server. It
    says nothing about an earlier hop of a redirect. False is "not known".
    ``vpn_exit`` is the VPN exit that failed, for ``vpn_exit_unavailable``.
    """

    def __init__(self, code: str, *, nothing_sent: bool = False, vpn_exit: str = "") -> None:
        if code not in CODES:
            raise ValueError(f"unknown guard code {code!r}")
        super().__init__(code)
        self.code = code
        self.nothing_sent = nothing_sent
        self.vpn_exit = vpn_exit


def new_client(
    *, timeout: float, transport: httpx.BaseTransport | None = None, vpn: VpnRoute | None = None,
) -> httpx.Client:
    """A client for pinned requests: no proxy variables, no automatic redirects.

    `verify` is built with trust_env=True on its own: that reads only
    SSL_CERT_FILE / SSL_CERT_DIR, while the client's trust_env=False keeps
    proxy variables out. httpx couples the two otherwise.
    """
    if transport is None and vpn is not None and vpn.reads_any:
        transport = vpn_transport.sync_transport(
            vpn, verify=httpx.create_ssl_context(trust_env=True))
    verify = True if transport is not None else httpx.create_ssl_context(trust_env=True)
    return httpx.Client(
        transport=transport, trust_env=False, follow_redirects=False,
        verify=verify, timeout=timeout,
    )


def default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def host_header(host: str, port: int, scheme: str = "https") -> str:
    """The Host header, brackets on IPv6, the port only when not the scheme's default."""
    name = f"[{host}]" if ":" in host else host
    return name if port == default_port(scheme) else f"{name}:{port}"


def _without(headers: dict | None, names: set[str]) -> dict:
    return {key: value for key, value in (headers or {}).items() if key.lower() not in names}


def pinned_request(
    method: str,
    url: str,
    address: str,
    *,
    headers: dict | None = None,
    content: bytes | None = None,
    json: object = None,
    params: dict | None = None,
    auth: tuple[str, str] | None = None,
    timeout: float | None = None,
) -> httpx.Request:
    """``method url`` sent to ``address``, with the Host header and SNI on the name.

    The caller's headers go first, so they can never replace ``Host``, nor
    ``Authorization`` when ``auth`` (a username and password) is given. With no
    ``Accept-Encoding`` of the caller's, it names what `read_capped` undoes.
    """
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = parts.hostname or ""
    port = parts.port or default_port(scheme)
    # `params` replaces the URL's own query, so only pass it when given.
    base = httpx.URL(url) if params is None else httpx.URL(url, params=params)
    target = base.copy_with(host=address, port=port)
    replaced = {"host"} | ({"authorization"} if auth is not None else set())
    merged = _without(headers, replaced)
    if not any(key.lower() == "accept-encoding" for key in merged):
        merged["Accept-Encoding"] = ACCEPT_ENCODING
    merged["Host"] = host_header(host, port, scheme)
    if auth is not None:
        credentials = f"{auth[0]}:{auth[1]}".encode()
        merged["Authorization"] = "Basic " + base64.b64encode(credentials).decode()
    if content is not None:
        request = httpx.Request(method, target, headers=merged, content=content)
    else:
        request = httpx.Request(method, target, headers=merged, json=json)
    extensions = dict(request.extensions or {})
    if scheme == "https":
        extensions["sni_hostname"] = host
    if timeout is not None:
        extensions["timeout"] = httpx.Timeout(timeout).as_dict()
    request.extensions = extensions
    return request


def _parse(url: str) -> tuple[str, str, int]:
    """``(scheme, host, port)`` of a URL the guard will send to, or a refusal."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise GuardRefused("host_refused", nothing_sent=True) from None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise GuardRefused("host_refused", nothing_sent=True)
    if parts.username is not None or parts.password is not None:
        raise GuardRefused("host_refused", nothing_sent=True)
    return scheme, net_guard.normal_host(parts.hostname), port or default_port(scheme)


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise GuardRefused("timeout")
    return left


def decoded_pieces(response: httpx.Response) -> Iterator[bytes]:
    """The body decoded in bounded pieces, or `BadEncoding`; ``b""`` for a read with no output.

    Never `httpx.Response.iter_bytes`, which decodes a whole network read before
    the caller can count it.
    """
    if response.is_stream_consumed:
        # Already in memory and decoded, as a mock transport's answer is.
        yield response.content
        return
    decoder = BodyDecoder(response.headers.get("content-encoding"))
    for raw in response.iter_raw():
        yield b""
        yield from decoder.feed(raw)


def read_capped(response: httpx.Response, max_bytes: int, deadline: float | None = None) -> bytes:
    """The decoded body, or a `GuardRefused`: ``too_large`` or ``bad_encoding``."""
    buffer = bytearray()
    try:
        for piece in decoded_pieces(response):
            buffer.extend(piece)
            if len(buffer) > max_bytes:
                raise GuardRefused("too_large")
            # A per-read timeout alone lets a server drip one byte inside it forever.
            if deadline is not None:
                _remaining(deadline)
    except BadEncoding:
        raise GuardRefused("bad_encoding") from None
    return bytes(buffer)


def _open_pinned(client, method, url, addresses, *, headers, content, auth, timeout,
                 deadline, way=None, resolve=None) -> tuple[httpx.Response, httpx.Request]:
    """The first checked address that connects, its answer open and its body unread.

    Directly, each address has ``timeout`` to connect. By a `Way` through the VPN
    they share one, and ``resolve`` finds the relays.
    """
    last = "connection_failed"
    attempts: Iterator[tuple[str, Opening | None]] = ((address, None) for address in addresses)
    if way is not None:
        parts = urlsplit(url)
        port = parts.port or default_port(parts.scheme.lower())
        seconds = min(timeout, _remaining(deadline))
        attempts = (
            (opening.address, opening)
            for opening in openings(way, addresses, port, seconds, resolve or net_guard.resolve_host)
        )
    for address, opening in attempts:
        request = pinned_request(method, url, address, headers=headers, content=content,
                                 auth=auth, timeout=min(timeout, _remaining(deadline)))
        if opening is not None:
            vpn_transport.route_request(request, opening)
        try:
            return client.send(request, stream=True, follow_redirects=False), request
        except httpx.ConnectTimeout:
            last = "timeout"
        except httpx.ConnectError as exc:
            name = vpn_transport.failed_exit(exc)
            if name is not None:
                raise GuardRefused(
                    "vpn_exit_unavailable", nothing_sent=True, vpn_exit=name) from None
            last = "connection_failed"
        except httpx.TimeoutException:
            raise GuardRefused("timeout") from None
        except httpx.TransportError:
            raise GuardRefused("connection_failed") from None
    raise GuardRefused(last, nothing_sent=True)


def _send_pinned(client, method, url, addresses, *, headers, content, auth, timeout,
                 max_bytes, deadline, way=None, resolve=None) -> httpx.Response:
    response, request = _open_pinned(client, method, url, addresses, headers=headers,
                                     content=content, auth=auth, timeout=timeout,
                                     deadline=deadline, way=way, resolve=resolve)
    try:
        body = read_capped(response, max_bytes, deadline)
    except httpx.TimeoutException:
        raise GuardRefused("timeout") from None
    except httpx.TransportError:
        raise GuardRefused("connection_failed") from None
    finally:
        response.close()
    kept = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in _WIRE_HEADERS]
    return httpx.Response(response.status_code, headers=kept, content=body, request=request)


def _send_through_vpn(client, method, url, addresses, *, way: Way, **options) -> httpx.Response:
    """`_send_pinned` for a host of the VPN's.

    A failure after the tunnel opened is the VPN's too: a tunnel that dies then
    looks like a site that went quiet, and the caller must not read either as
    its own network being down.
    """
    reachable = vpn_addresses(addresses)
    if not reachable:
        raise GuardRefused("vpn_no_ipv4")
    try:
        return _send_pinned(client, method, url, reachable, way=way, **options)
    except GuardRefused as exc:
        if exc.code in ("connection_failed", "timeout"):
            raise GuardRefused("vpn_unavailable") from None
        raise


def guarded_send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    private_hosts,
    max_bytes: int,
    timeout: float,
    deadline_seconds: float,
    max_redirects: int = 0,
    auth: tuple[str, str] | None = None,
    headers: dict | None = None,
    content: bytes | None = None,
    resolve=None,
    allow_plain_http: bool = False,
    vpn: VpnRoute | None = None,
) -> httpx.Response:
    """One request under the guard, redirects included; the answer, body read.

    A 3xx with a ``Location`` is followed while ``max_redirects`` allows,
    re-checked as a new request; past it, ``redirect_refused``. Any other
    answer, error statuses included, is returned for the caller to read.
    ``timeout`` bounds each connect and read; ``deadline_seconds`` bounds the
    whole call, every hop and the body included, and passing it is required.
    ``resolve`` replaces the system resolver, taking ``(host, port)``.
    ``vpn`` is asked about every hop, and ``client`` must be `new_client`'s for
    the same route.
    """
    deadline = time.monotonic() + deadline_seconds
    listed = net_guard.host_set(private_hosts)
    method = method.upper()
    origin = _parse(url)
    carry_auth = True
    hops = 0
    while True:
        scheme, host, port = _parse(url)
        # Plain http, a first request or an https-to-http hop alike, goes only
        # to a listed host, unless the caller allows it for user-chosen URLs.
        if scheme == "http" and not allow_plain_http and not net_guard.is_listed(host, listed):
            raise GuardRefused("host_refused", nothing_sent=True)
        allowed_private: frozenset[str] = listed
        if hops:
            # The first host's own name, not the entry that covered it: a wildcard
            # would let a redirect move between the hosts below it.
            allowed_private = (
                frozenset({origin[1]}) if net_guard.is_listed(origin[1], listed) else frozenset()
            )
        addresses, refused = net_guard.checked_addresses(
            host, port, private_hosts=allowed_private, resolve=resolve,
        )
        if refused is not None:
            raise GuardRefused("host_refused", nothing_sent=True)
        if not addresses:
            raise GuardRefused("connection_failed", nothing_sent=True)
        carry_auth = carry_auth and (scheme, host, port) == origin
        hop_headers = headers if carry_auth else _without(headers, {"authorization"})
        public = net_guard.first_non_public(map(ipaddress.ip_address, addresses)) is None
        way = vpn.way(host, public) if vpn is not None else None
        options = {
            "headers": hop_headers, "content": content, "auth": auth if carry_auth else None,
            "timeout": timeout, "max_bytes": max_bytes, "deadline": deadline,
        }
        if way is None:
            response = _send_pinned(client, method, url, addresses, **options)
        else:
            response = _send_through_vpn(
                client, method, url, addresses, way=way, resolve=resolve, **options)
        location = response.headers.get("location")
        if response.status_code not in REDIRECT_STATUSES or not location:
            return response
        if hops >= max_redirects:
            raise GuardRefused("redirect_refused")
        hops += 1
        url = urljoin(url, location)
        if response.status_code == 303 or (
            response.status_code in (301, 302) and method not in ("GET", "HEAD")
        ):
            method = "GET"
            content = None


@dataclass
class Streamed:
    """An answer whose body is still on the wire: read it through `chunks`."""

    status_code: int
    headers: httpx.Headers
    chunks: Iterator[bytes]


@contextmanager
def guarded_stream(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    private_hosts,
    max_bytes: int,
    timeout: float,
    deadline_seconds: float,
    auth: tuple[str, str] | None = None,
    headers: dict | None = None,
    resolve=None,
) -> Iterator[Streamed]:
    """One request under the guard, with no redirect; the answer, its body unread.

    The address rule is `guarded_send`'s first hop. A 3xx with a ``Location``
    is ``redirect_refused``. ``chunks`` raises ``too_large`` past
    ``max_bytes``, ``timeout`` past the deadline and ``bad_encoding``, so a caller that has
    already sent its own headers can only end its body short. The response is
    closed when the block exits.
    """
    deadline = time.monotonic() + deadline_seconds
    scheme, host, port = _parse(url)
    if scheme == "http" and not net_guard.is_listed(host, private_hosts):
        raise GuardRefused("host_refused", nothing_sent=True)
    addresses, refused = net_guard.checked_addresses(
        host, port, private_hosts=private_hosts, resolve=resolve,
    )
    if refused is not None:
        raise GuardRefused("host_refused", nothing_sent=True)
    if not addresses:
        raise GuardRefused("connection_failed", nothing_sent=True)
    response, _request = _open_pinned(client, method, url, addresses, headers=headers,
                                      content=None, auth=auth, timeout=timeout,
                                      deadline=deadline)
    try:
        if response.status_code in REDIRECT_STATUSES and response.headers.get("location"):
            raise GuardRefused("redirect_refused")

        def chunks() -> Iterator[bytes]:
            total = 0
            try:
                for piece in decoded_pieces(response):
                    total += len(piece)
                    if total > max_bytes:
                        raise GuardRefused("too_large")
                    _remaining(deadline)
                    if piece:
                        yield piece
            except BadEncoding:
                raise GuardRefused("bad_encoding") from None
            except httpx.TimeoutException:
                raise GuardRefused("timeout") from None
            except httpx.TransportError:
                raise GuardRefused("connection_failed") from None

        yield Streamed(response.status_code, response.headers, chunks())
    finally:
        response.close()
