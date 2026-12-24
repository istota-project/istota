"""httpx transports that send a marked request through the VPN's proxy.

The daemon's fetchers put the checked address in the request's URL and the name
in the Host header and the TLS name (`guarded_http.pinned_request`,
`web_fetch._build_pinned_request`). httpx's own ``proxy=`` does not fit that: it
takes the TLS name from the URL. A connection made by httpcore's network backend
does, since httpcore starts TLS on whatever the backend returns, with the
request's ``sni_hostname``. That backend sees only the address, and httpcore
pools connections by address, so it cannot choose the way out itself: an
unlisted name's idle connection would serve a listed one on the same address.

So a transport here holds two pools, and the caller, which knows the name,
marks a request with `route_request` when `VpnRoute.applies` says so. A marked
request goes through the proxy or fails; the VPN pool keeps no idle connection.
Only these transports read the mark. A client without one sends a marked
request out directly, so a caller that marks builds its client here.

One request is one address. A caller with several tries them in turn with the
shares `connect_shares` gives: gluetun is silent while an address does not
answer, so without shares the first would use up the time of the rest.

What fails before the tunnel is open is an `httpx.ConnectError` or
`ConnectTimeout`, as it is for a direct connection.
"""

from __future__ import annotations

import ssl
import time
from collections.abc import Callable, Iterator, Sequence

import httpcore
import httpx

from istota.sandbox.vpn_route import (
    MAX_REPLY_HEAD_BYTES,
    VpnRoute,
    connect_accepted,
    connect_request,
)

_EXTENSION = "istota_vpn"
_MIN_SHARE_SECONDS = 0.01


def route_request(request: httpx.Request, *, connect_timeout: float) -> None:
    """Mark ``request`` for the VPN, with its share of the time to connect."""
    timeouts = {**request.extensions.get("timeout", {}), "connect": connect_timeout}
    request.extensions = {**request.extensions, _EXTENSION: True, "timeout": timeouts}


def connect_shares(
    addresses: Sequence[str], seconds: float, *, clock: Callable[[], float] = time.monotonic,
) -> Iterator[tuple[str, float]]:
    """Each address with an equal share of what is left of ``seconds``."""
    deadline = clock() + seconds
    for index, address in enumerate(addresses):
        share = (deadline - clock()) / (len(addresses) - index)
        yield address, max(_MIN_SHARE_SECONDS, share)


def _tunnel_request(host: str, port: int) -> bytes:
    try:
        return connect_request(host, port)
    except ValueError:
        raise httpcore.ConnectError("not an IPv4 address") from None


def _head_done(head: bytes, byte: bytes) -> bool:
    """Whether ``head``, which ends in the ``byte`` just read, is the whole reply."""
    if not byte or len(head) > MAX_REPLY_HEAD_BYTES:
        raise httpcore.ConnectError("the VPN proxy gave no answer")
    if not head.endswith(b"\r\n\r\n"):
        return False
    if not connect_accepted(head):
        raise httpcore.ConnectError("the VPN proxy opened no tunnel")
    return True


def _left(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise httpcore.ConnectTimeout("the VPN proxy took too long")
    return left


class _TunnelBackend(httpcore.NetworkBackend):
    def __init__(self, proxy: tuple[str, int]) -> None:
        self._proxy = proxy
        self._backend = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ask = _tunnel_request(host, port)
        deadline = None if timeout is None else time.monotonic() + timeout
        stream = self._backend.connect_tcp(
            *self._proxy, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )
        try:
            stream.write(ask, timeout=_left(deadline))
            head = byte = stream.read(1, timeout=_left(deadline))
            # A byte at a time: what follows the head is the site's.
            while not _head_done(head, byte):
                byte = stream.read(1, timeout=_left(deadline))
                head += byte
        except BaseException as exc:
            stream.close()
            raise _as_connect_failure(exc) from None
        return stream


class _AsyncTunnelBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, proxy: tuple[str, int]) -> None:
        self._proxy = proxy
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        ask = _tunnel_request(host, port)
        deadline = None if timeout is None else time.monotonic() + timeout
        stream = await self._backend.connect_tcp(
            *self._proxy, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )
        try:
            await stream.write(ask, timeout=_left(deadline))
            head = byte = await stream.read(1, timeout=_left(deadline))
            while not _head_done(head, byte):
                byte = await stream.read(1, timeout=_left(deadline))
                head += byte
        except BaseException as exc:
            await stream.aclose()
            raise _as_connect_failure(exc) from None
        return stream


def _as_connect_failure(exc: BaseException) -> BaseException:
    """A read or write that failed on the way to the tunnel, as a failure to connect."""
    if isinstance(exc, httpcore.TimeoutException):
        return httpcore.ConnectTimeout(str(exc))
    if isinstance(exc, httpcore.NetworkError):
        return httpcore.ConnectError(str(exc))
    return exc


def _context(verify: ssl.SSLContext | bool) -> ssl.SSLContext:
    if isinstance(verify, ssl.SSLContext):
        return verify
    return httpx.create_ssl_context(verify=verify, trust_env=False)


class _RoutedTransport(httpx.BaseTransport):
    def __init__(self, route: VpnRoute, verify: ssl.SSLContext | bool) -> None:
        context = _context(verify)
        self._direct = httpx.HTTPTransport(verify=context, trust_env=False)
        self._vpn = httpx.HTTPTransport(verify=context, trust_env=False)
        # httpx has no argument for the backend, only for the pool's settings.
        self._vpn._pool = httpcore.ConnectionPool(
            ssl_context=context, max_keepalive_connections=0,
            network_backend=_TunnelBackend(route.proxy),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._vpn if request.extensions.get(_EXTENSION) else self._direct
        return transport.handle_request(request)

    def close(self) -> None:
        self._direct.close()
        self._vpn.close()


class _AsyncRoutedTransport(httpx.AsyncBaseTransport):
    def __init__(self, route: VpnRoute, verify: ssl.SSLContext | bool) -> None:
        context = _context(verify)
        self._direct = httpx.AsyncHTTPTransport(verify=context, trust_env=False)
        self._vpn = httpx.AsyncHTTPTransport(verify=context, trust_env=False)
        self._vpn._pool = httpcore.AsyncConnectionPool(
            ssl_context=context, max_keepalive_connections=0,
            network_backend=_AsyncTunnelBackend(route.proxy),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._vpn if request.extensions.get(_EXTENSION) else self._direct
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct.aclose()
        await self._vpn.aclose()


def sync_transport(route: VpnRoute, *, verify: ssl.SSLContext | bool = True) -> httpx.BaseTransport:
    """For an `httpx.Client`. A client given a transport ignores its own ``verify``."""
    return _RoutedTransport(route, verify)


def async_transport(
    route: VpnRoute, *, verify: ssl.SSLContext | bool = True,
) -> httpx.AsyncBaseTransport:
    """For an `httpx.AsyncClient`. A client given a transport ignores its own ``verify``."""
    return _AsyncRoutedTransport(route, verify)
