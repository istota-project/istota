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
import time
from urllib.parse import urlsplit

import httpcore
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import NewConnectionError

from istota.sandbox import net_guard
from istota.sandbox.guarded_http import GuardRefused, default_port
from istota.sandbox.vpn_route import VpnRoute, connect_request, vpn_addresses
from istota.sandbox.vpn_transport import _head_done, connect_shares

_CONNECT_SECONDS = 30.0


def new_session(route: VpnRoute) -> requests.Session:
    """A session for `route`; an ordinary one when it has no hosts.

    With hosts, no proxy variable is read, since one would take over from the
    route. The two variables that name a CA file are, as `requests` reads them.
    """
    session = requests.Session()
    if not route.hosts:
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
        if not self._route.applies(host, True):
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
            with _TunnelAdapter(self._route.proxy, reachable) as tunnel:
                response = tunnel.send(request, **kwargs)
                # Read here, so a tunnel that dies under the body is the VPN's failure too.
                response.content
                return response
        except (
            requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError,
        ):
            raise GuardRefused("vpn_unavailable") from None


class _TunnelAdapter(HTTPAdapter):
    """One request to a host at one of ``addresses``, through ``proxy``."""

    def __init__(self, proxy: tuple[str, int], addresses: list[str]) -> None:
        self._pools = _tunnel_pools(proxy, addresses)
        super().__init__()

    def __enter__(self) -> _TunnelAdapter:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def init_poolmanager(self, *args, **kwargs) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = self._pools


def _tunnel_pools(proxy: tuple[str, int], addresses: list[str]) -> dict[str, type]:
    class Http(HTTPConnection):
        def _new_conn(self):
            return _open_tunnel(self, proxy, addresses)

    class Https(HTTPSConnection):
        def _new_conn(self):
            return _open_tunnel(self, proxy, addresses)

    class HttpPool(HTTPConnectionPool):
        ConnectionCls = Http

    class HttpsPool(HTTPSConnectionPool):
        ConnectionCls = Https

    return {"http": HttpPool, "https": HttpsPool}


def _open_tunnel(connection, proxy: tuple[str, int], addresses: list[str]) -> socket.socket:
    """A socket to the first address that answers, the time to connect shared."""
    seconds = connection.timeout or _CONNECT_SECONDS
    for address, share in connect_shares(addresses, seconds):
        try:
            sock = _ask_for_tunnel(proxy, address, connection.port, share)
        except (OSError, httpcore.ConnectError):
            continue
        sock.settimeout(connection.timeout)
        return sock
    raise NewConnectionError(connection, "the VPN opened no connection")


def _ask_for_tunnel(proxy: tuple[str, int], address: str, port: int, seconds: float) -> socket.socket:
    deadline = time.monotonic() + seconds

    def left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the VPN proxy took too long")
        return remaining

    sock = socket.create_connection(proxy, timeout=seconds)
    try:
        sock.settimeout(left())
        sock.sendall(connect_request(address, port))
        head = byte = sock.recv(1)
        # A byte at a time: what follows the head is the site's.
        while not _head_done(head, byte):
            sock.settimeout(left())
            byte = sock.recv(1)
            head += byte
    except BaseException:
        sock.close()
        raise
    return sock
