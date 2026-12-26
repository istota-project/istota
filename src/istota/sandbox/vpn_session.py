"""A `requests` session that reads the VPN's hosts through its proxy.

`vpn_transport` is the httpx half. This one is for Tumblr's API, whose edge
hangs up on httpx, so its client is `requests`. `new_session` applies the rule
`guarded_http.guarded_send` does, to every redirect hop: a host the route
applies to is resolved and checked by `net_guard`, and reached at a checked
IPv4 address through the proxy, or the request fails with `GuardRefused` and
the guard's own codes. Nothing goes out directly in its place.

The proxy is reached by the connection class urllib3's pool makes. The request
keeps its URL, so the TLS name and the Host header are the site's own.
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

from istota.sandbox import net_guard
from istota.sandbox.guarded_http import GuardRefused, default_port
from istota.sandbox.vpn_route import (
    ExitUnavailable,
    VpnRoute,
    Way,
    open_connection,
    openings,
    vpn_addresses,
)

_CONNECT_SECONDS = 30.0


def new_session(route: VpnRoute) -> requests.Session:
    """A session for `route`; an ordinary one when it has no hosts.

    With hosts, no proxy variable is read, since one would take over from the
    route. The two variables that name a CA file are, as `requests` reads them.
    """
    session = requests.Session()
    if not route.reads_any:
        return session
    session.trust_env = False
    session.verify = (
        os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("CURL_CA_BUNDLE") or True
    )
    for scheme in ("http://", "https://"):
        session.mount(scheme, _RoutedAdapter(route))
    return session


class _RoutedAdapter(HTTPAdapter):
    """Sends each request directly or through the VPN, as the route says."""

    def __init__(self, route: VpnRoute) -> None:
        self._route = route
        super().__init__()

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        host = net_guard.normal_host(parts.hostname or "")
        way = self._route.way(host, True)
        if way is None:
            return super().send(request, **kwargs)
        addresses, refused = net_guard.checked_addresses(
            host, parts.port or default_port(parts.scheme), private_hosts=(),
        )
        if refused is not None:
            raise GuardRefused("host_refused")
        if not addresses:
            raise GuardRefused("connection_failed")
        reachable = vpn_addresses(addresses)
        if not reachable:
            raise GuardRefused("vpn_no_ipv4")
        try:
            with _TunnelAdapter(self._route, way, reachable) as tunnel:
                response = tunnel.send(request, **kwargs)
                # Read here, so a tunnel that dies under the body is the VPN's failure too.
                response.content
                return response
        except (
            requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
        ):
            raise GuardRefused("vpn_unavailable") from None


class _TunnelAdapter(HTTPAdapter):
    """One request to a host at one of ``addresses``, through the route's proxy."""

    def __init__(self, route: VpnRoute, way: Way, addresses: list[str]) -> None:
        self._pools = _tunnel_pools(route, way, addresses)
        super().__init__()

    def __enter__(self) -> _TunnelAdapter:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = self._pools


def _tunnel_pools(route: VpnRoute, way: Way, addresses: list[str]) -> dict[str, type]:
    class Http(HTTPConnection):
        def _new_conn(self):
            return _open_tunnel(self, route, way, addresses)

    class Https(HTTPSConnection):
        def _new_conn(self):
            return _open_tunnel(self, route, way, addresses)

    class HttpPool(HTTPConnectionPool):
        ConnectionCls = Http

    class HttpsPool(HTTPSConnectionPool):
        ConnectionCls = Https

    return {"http": HttpPool, "https": HttpsPool}


def _open_tunnel(connection, route: VpnRoute, way: Way, addresses: list[str]) -> socket.socket:
    """A socket to the first address that answers, the time to connect shared."""
    seconds = connection.timeout or _CONNECT_SECONDS
    for opening in openings(way, addresses, connection.port, seconds, net_guard.resolve_host):
        try:
            sock = open_connection(opening, lambda left: _ProxySocket(route.proxy, left)).sock
        except ExitUnavailable as exc:
            raise GuardRefused("vpn_exit_unavailable", nothing_sent=True, vpn_exit=exc.exit) from None
        except OSError:
            continue
        sock.settimeout(connection.timeout)
        return sock
    raise NewConnectionError(connection, "the VPN opened no connection")


class _ProxySocket:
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
