"""httpx transports that send a marked request through the VPN's proxy.

The daemon's fetchers put the checked address in the request's URL and the name
in the Host header and the TLS name (`guarded_http.pinned_request`,
`web_fetch._build_pinned_request`). httpx's own ``proxy=`` does not fit that: it
takes the TLS name from the URL. A connection made by httpcore's network backend
does, since httpcore starts TLS on whatever the backend returns, with the
request's ``sni_hostname``. That backend sees only the address, and httpcore
pools connections by address, so it cannot choose the way out itself: an
unlisted name's idle connection would serve a listed one on the same address.

So the caller, which knows the name, marks a request with `route_request` when
`VpnRoute.way` gives it a way, and a marked request gets a pool of its own. It
goes through the proxy or fails, and no later request uses its connection. Only
these transports read the mark. A client without one sends a marked request out
directly, so a caller that marks builds its client here.

One request is one address. A caller with several makes one request for each of
`vpn_route.openings`, which share the time to connect.

What fails before the site is connected to is an `httpx.ConnectError` or
`ConnectTimeout`, as it is for a direct connection. `failed_exit` tells a named
exit's failure from the others: another address would not change that one.
"""

from __future__ import annotations

import ssl

import httpcore
import httpx

from istota.sandbox.vpn_route import (
    ExitUnavailable,
    Opening,
    VpnRoute,
    open_connection,
    open_connection_async,
)

_EXTENSION = "istota_vpn"
_MIN_SHARE_SECONDS = 0.01


def route_request(request: httpx.Request, opening: Opening) -> None:
    """Mark ``request`` for the VPN, to connect as ``opening`` says.

    The connect timeout is what httpcore gives the TLS handshake.
    """
    connect = max(_MIN_SHARE_SECONDS, opening.share_seconds)
    timeouts = {**request.extensions.get("timeout", {}), "connect": connect}
    request.extensions = {**request.extensions, _EXTENSION: opening, "timeout": timeouts}


def failed_exit(error: httpx.ConnectError) -> str | None:
    """The named exit no relay of which answered, or None for any other failure."""
    cause = error.__cause__
    return cause.exit if isinstance(cause, _ExitConnectError) else None


class _ExitConnectError(httpcore.ConnectError):
    """`ExitUnavailable` for httpcore, whose pool drops an exception's cause."""

    def __init__(self, exc: ExitUnavailable) -> None:
        super().__init__(str(exc))
        self.exit = exc.exit


class _TunnelBackend(httpcore.NetworkBackend):
    """Connects one request. ``connect_tcp`` is told the address and port again, which
    the opening has."""

    def __init__(self, proxy: tuple[str, int], opening: Opening) -> None:
        self._proxy = proxy
        self._opening = opening
        self._backend = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        def connect(seconds):
            return self._backend.connect_tcp(
                *self._proxy, timeout=seconds, local_address=local_address,
                socket_options=socket_options,
            )

        try:
            return open_connection(self._opening, connect)
        except (OSError, ValueError, httpcore.TimeoutException, httpcore.NetworkError) as exc:
            raise _connect_failure(exc) from None


class _AsyncTunnelBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, proxy: tuple[str, int], opening: Opening) -> None:
        self._proxy = proxy
        self._opening = opening
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        def connect(seconds):
            return self._backend.connect_tcp(
                *self._proxy, timeout=seconds, local_address=local_address,
                socket_options=socket_options,
            )

        try:
            return await open_connection_async(self._opening, connect)
        except (OSError, ValueError, httpcore.TimeoutException, httpcore.NetworkError) as exc:
            raise _connect_failure(exc) from None


def _connect_failure(exc: Exception) -> Exception:
    """What failed before the site was connected to, as a failure to connect."""
    if isinstance(exc, ExitUnavailable):
        return _ExitConnectError(exc)
    if isinstance(exc, (TimeoutError, httpcore.TimeoutException)):
        return httpcore.ConnectTimeout(str(exc))
    return httpcore.ConnectError(str(exc))


def _context(verify: ssl.SSLContext | bool) -> ssl.SSLContext:
    if isinstance(verify, ssl.SSLContext):
        return verify
    return httpx.create_ssl_context(verify=verify, trust_env=False)


class _RoutedTransport(httpx.BaseTransport):
    def __init__(self, route: VpnRoute, verify: ssl.SSLContext | bool) -> None:
        self._proxy = route.proxy
        self._context = _context(verify)
        self._direct = httpx.HTTPTransport(verify=self._context, trust_env=False)
        self._routed: list[httpx.HTTPTransport] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        opening = request.extensions.get(_EXTENSION)
        if opening is None:
            return self._direct.handle_request(request)
        transport = httpx.HTTPTransport(verify=self._context, trust_env=False)
        # httpx has no argument for the backend, only for the pool's settings.
        transport._pool = httpcore.ConnectionPool(
            ssl_context=self._context, max_keepalive_connections=0,
            network_backend=_TunnelBackend(self._proxy, opening),
        )
        self._routed.append(transport)
        return transport.handle_request(request)

    def close(self) -> None:
        self._direct.close()
        for transport in self._routed:
            transport.close()


class _AsyncRoutedTransport(httpx.AsyncBaseTransport):
    def __init__(self, route: VpnRoute, verify: ssl.SSLContext | bool) -> None:
        self._proxy = route.proxy
        self._context = _context(verify)
        self._direct = httpx.AsyncHTTPTransport(verify=self._context, trust_env=False)
        self._routed: list[httpx.AsyncHTTPTransport] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        opening = request.extensions.get(_EXTENSION)
        if opening is None:
            return await self._direct.handle_async_request(request)
        transport = httpx.AsyncHTTPTransport(verify=self._context, trust_env=False)
        transport._pool = httpcore.AsyncConnectionPool(
            ssl_context=self._context, max_keepalive_connections=0,
            network_backend=_AsyncTunnelBackend(self._proxy, opening),
        )
        self._routed.append(transport)
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self._direct.aclose()
        for transport in self._routed:
            await transport.aclose()


def sync_transport(route: VpnRoute, *, verify: ssl.SSLContext | bool = True) -> httpx.BaseTransport:
    """For an `httpx.Client`. A client given a transport ignores its own ``verify``."""
    return _RoutedTransport(route, verify)


def async_transport(
    route: VpnRoute, *, verify: ssl.SSLContext | bool = True,
) -> httpx.AsyncBaseTransport:
    """For an `httpx.AsyncClient`. A client given a transport ignores its own ``verify``."""
    return _AsyncRoutedTransport(route, verify)
