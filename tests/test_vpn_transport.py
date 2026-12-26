"""The two-pool httpx transports in `sandbox.vpn_transport`.

A stub proxy stands in for the VPN container and relays an accepted tunnel to a
real TLS server on loopback, so what is asserted is what went over the sockets:
the CONNECT names the address, and the certificate is checked against the name.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from istota.sandbox import vpn_route, vpn_transport
from istota.sandbox.vpn_route import VpnRoute, Way, openings
from testbed import certs
from tests.support.connect_proxy import ACCEPTED, UNAVAILABLE, ConnectProxy
from tests.support.vpn_proxies import (
    DEAD, NOT_SOCKS, REFUSED_SITE, SILENT_SITE, STALLED, WORKS, VpnProxies, forget_relays,
)

NAME = "www.listed.example"
PUBLIC = "93.184.216.34"


@pytest.fixture(params=["sync", "async"])
def fetch(request):
    """Send requests in turn through one client on the transport; the answers."""

    def sync(route, requests, verify):
        transport = vpn_transport.sync_transport(route, verify=verify)
        with httpx.Client(transport=transport, trust_env=False) as client:
            return [client.send(each) for each in requests]

    def through_asyncio(route, requests, verify):
        async def run():
            transport = vpn_transport.async_transport(route, verify=verify)
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                return [await client.send(each) for each in requests]

        return asyncio.run(run())

    send = sync if request.param == "sync" else through_asyncio
    return lambda route, *requests, verify=True: send(route, requests, verify)


@pytest.fixture
def far(tmp_path):
    """A TLS server with a certificate for NAME, recording each Host and connection."""
    crt, key = certs.generate_self_signed(tmp_path / "cert", sans=(NAME,))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            self.server.seen.append((self.headers["Host"], self.client_address))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen = []
    server.handle_error = lambda *args: None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)
    server.socket = context.wrap_socket(
        server.socket, server_side=True, do_handshake_on_connect=False)
    server.port = server.server_address[1]
    server.trust = ssl.create_default_context(cafile=str(crt))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy():
    running = []

    def start(far_port=None, **options):
        stub = ConnectProxy(far_port, **options)
        running.append(stub)
        return stub, VpnRoute(("listed.example",), stub.address)

    yield start
    for stub in running:
        stub.close()


def _request(
    address=PUBLIC, *, name=NAME, port=443, scheme="https", routed=True, connect=5.0,
    way=Way(), resolve=None,
):
    request = httpx.Request(
        "GET", f"{scheme}://{address}:{port}/", headers={"Host": name},
        extensions={"sni_hostname": name, "timeout": httpx.Timeout(5.0).as_dict()},
    )
    if routed:
        (opening,) = openings(way, [address.strip("[]")], port, connect, resolve)
        vpn_transport.route_request(request, opening)
    return request


def test_the_httpx_attribute_the_module_replaces_exists():
    """An httpx upgrade that renames it breaks this first."""
    assert hasattr(httpx.HTTPTransport(), "_pool")
    assert hasattr(httpx.AsyncHTTPTransport(), "_pool")


def test_connect_names_the_address_and_tls_the_name(fetch, far, proxy):
    stub, route = proxy(far.port)
    (answer,) = fetch(route, _request(), verify=far.trust)
    assert answer.status_code == 200 and answer.text == "ok"
    assert stub.asked == [f"{PUBLIC}:443"]
    assert NAME.encode() not in stub.heads[0]
    assert far.seen[0][0] == NAME


def test_a_certificate_for_another_name_fails(fetch, far, proxy):
    stub, route = proxy(far.port)
    with pytest.raises(httpx.ConnectError, match="(?i)certificate"):
        fetch(route, _request(name="other.listed.example"), verify=far.trust)
    assert stub.asked == [f"{PUBLIC}:443"]
    assert far.seen == []


def test_an_unlisted_then_a_listed_name_on_one_address_use_two_connections(fetch, far, proxy):
    """httpcore pools by address, which both names share."""
    stub, route = proxy(far.port)
    direct = _request("127.0.0.1", port=far.port, routed=False)
    listed = _request("127.0.0.1", port=far.port)
    answers = fetch(route, direct, listed, verify=far.trust)
    assert [a.status_code for a in answers] == [200, 200]
    assert stub.asked == [f"127.0.0.1:{far.port}"]
    assert far.seen[0][1] != far.seen[1][1]


def test_a_tunnel_is_not_reused(fetch, far, proxy):
    stub, route = proxy(far.port)
    fetch(route, _request(), _request(), verify=far.trust)
    assert len(stub.heads) == 2


@pytest.mark.parametrize("reply", [
    UNAVAILABLE, b"", b"HTTP/1.1 200 OK\r\n", b"HTTP/1.1 200 OK\r\nX: " + b"x" * 9000 + b"\r\n\r\n",
], ids=["503", "closed", "cut off", "too long"])
def test_a_refused_tunnel_is_a_connect_error(fetch, proxy, reply):
    _stub, route = proxy(reply=reply)
    # The long reply is read a byte at a time, which takes seconds on a busy machine.
    with pytest.raises(httpx.ConnectError):
        fetch(route, _request(connect=60))


def test_a_silent_proxy_is_a_connect_timeout(fetch, proxy):
    _stub, route = proxy(reply=None)
    started = time.monotonic()
    with pytest.raises(httpx.ConnectTimeout):
        fetch(route, _request(connect=0.3))
    assert time.monotonic() - started < 3


def test_no_container_is_a_connect_error(fetch):
    with socket.create_server(("127.0.0.1", 0)) as spare:
        address = spare.getsockname()[:2]
    with pytest.raises(httpx.ConnectError):
        fetch(VpnRoute(("listed.example",), address), _request())


def test_an_ipv6_address_is_refused_and_not_sent_directly(fetch, proxy):
    stub, route = proxy()
    with pytest.raises(httpx.ConnectError):
        fetch(route, _request("[2606:4700::1111]"))
    assert stub.heads == []


def test_a_read_that_times_out_keeps_its_type(fetch, proxy):
    _stub, route = proxy(reply=ACCEPTED)
    request = _request(scheme="http", port=80)
    request.extensions["timeout"]["read"] = 0.3
    with socket.create_server(("127.0.0.1", 0)) as silent:
        _stub.far_port = silent.getsockname()[1]
        with pytest.raises(httpx.ReadTimeout):
            fetch(route, request)


def test_what_the_site_sent_with_the_reply_is_kept(fetch, proxy):
    _stub, route = proxy(reply=ACCEPTED + b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nearly")
    (answer,) = fetch(route, _request(scheme="http", port=80))
    assert answer.text == "early"


def test_proxy_variables_are_ignored(fetch, far, proxy, monkeypatch):
    other, _route = proxy(far.port)
    stub, route = proxy(far.port)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{other.address[1]}")
        monkeypatch.setenv(name.lower(), f"http://127.0.0.1:{other.address[1]}")
    fetch(route, _request("127.0.0.1", port=far.port, routed=False), _request(), verify=far.trust)
    assert other.heads == []
    assert stub.asked == [f"{PUBLIC}:443"]


class TestByARelay:
    """A named exit: SOCKS5 to a relay inside the CONNECT, over httpcore's streams."""

    WAY = Way("warsaw", ("one", "two"))

    @pytest.fixture(autouse=True)
    def fresh(self, monkeypatch):
        forget_relays(monkeypatch)

    @pytest.fixture
    def relays(self):
        running = []

        def start(far_port=None, one=WORKS, two=WORKS, **options):
            stub = VpnProxies(far_port, {"one": one, "two": two}, **options)
            running.append(stub)
            return stub, VpnRoute(("listed.example",), stub.address)

        yield start
        for stub in running:
            stub.close()

    def _by_relay(self, stub, **options):
        return _request(way=self.WAY, resolve=stub.resolve, **options)

    def test_the_relay_is_asked_for_the_address_and_tls_for_the_name(self, fetch, far, relays):
        stub, route = relays(far.port)
        (answer,) = fetch(route, self._by_relay(stub), verify=far.trust)
        assert answer.text == "ok" and far.seen[0][0] == NAME
        assert stub.asked == [stub.relay_target("one")]
        assert stub.sites == [("one", f"{PUBLIC}:443")]

    def test_the_relay_is_looked_up_before_the_proxy_is_connected_to(self, fetch, far, relays):
        stub, route = relays(far.port, silence=0.3, lookup_seconds=0.6)
        (answer,) = fetch(route, self._by_relay(stub), verify=far.trust)
        assert answer.text == "ok" and stub.dropped == 0

    @pytest.mark.parametrize("does", [DEAD, STALLED, NOT_SOCKS])
    def test_the_second_relay_follows_one_that_is_down(self, fetch, far, relays, monkeypatch, does):
        monkeypatch.setattr(vpn_route, "RELAY_ANSWER_SECONDS", 0.4)
        stub, route = relays(far.port, one=does)
        first, second = self._by_relay(stub), self._by_relay(stub)
        answers = fetch(route, first, second, verify=far.trust)
        assert [a.text for a in answers] == ["ok", "ok"]
        assert [name for name, _site in stub.sites] == ["two", "two"]
        assert stub.asked == [stub.relay_target(name) for name in ("one", "two", "two")]

    def test_a_relay_that_is_not_found_is_down(self, fetch, far, relays):
        stub, route = relays(far.port)

        def resolve(host, port):
            return [] if "one" in host else stub.resolve(host, port)

        request = _request(way=Way("warsaw", ("one", "two")), resolve=resolve)
        (answer,) = fetch(route, request, verify=far.trust)
        assert answer.text == "ok" and stub.asked == [stub.relay_target("two")]

    def test_no_relay_left_names_the_exit(self, fetch, relays):
        stub, route = relays(one=DEAD, two=DEAD)
        with pytest.raises(httpx.ConnectError) as err:
            fetch(route, self._by_relay(stub))
        assert vpn_transport.failed_exit(err.value) == "warsaw"
        assert len(stub.asked) == 2

    @pytest.mark.parametrize("name", ["gone", ""])
    def test_an_exit_with_no_relays_reads_nothing(self, fetch, relays, name):
        stub, route = relays()
        with pytest.raises(httpx.ConnectError) as err:
            fetch(route, _request(way=Way(name), resolve=stub.resolve))
        assert vpn_transport.failed_exit(err.value) == name
        assert stub.heads == []

    @pytest.mark.parametrize("does", [REFUSED_SITE, SILENT_SITE])
    def test_the_sites_failure_tries_no_second_relay(self, fetch, relays, does):
        stub, route = relays(one=does)
        started = time.monotonic()
        with pytest.raises(httpx.ConnectError) as err:
            fetch(route, self._by_relay(stub, connect=0.6))
        assert vpn_transport.failed_exit(err.value) is None
        assert [name for name, _site in stub.sites] == ["one"]
        assert time.monotonic() - started < 3

    def test_no_container_tries_no_second_relay(self, fetch, relays):
        with socket.create_server(("127.0.0.1", 0)) as spare:
            address = spare.getsockname()[:2]
        stub, _route = relays()
        with pytest.raises(httpx.ConnectError) as err:
            fetch(VpnRoute(("listed.example",), address), self._by_relay(stub))
        assert vpn_transport.failed_exit(err.value) is None
        assert len(stub.looked_up) == 1

    def test_two_exits_on_one_address_use_their_own_relays(self, fetch, far, relays):
        stub, route = relays(far.port)
        ways = [Way("warsaw", ("one",)), Way("malmo", ("two",)), Way()]
        fetch(route, *(_request(way=way, resolve=stub.resolve) for way in ways), verify=far.trust)
        assert [name for name, _site in stub.sites] == ["one", "two"]
        assert stub.asked[2] == f"{PUBLIC}:443"

    def test_a_slow_lookup_of_a_relay_does_not_hold_the_event_loop(self, far, relays):
        stub, route = relays(far.port, lookup_seconds=0.5)
        ticks = []

        async def run():
            async def tick():
                while True:
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.02)

            ticking = asyncio.create_task(tick())
            transport = vpn_transport.async_transport(route, verify=far.trust)
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                await client.send(self._by_relay(stub))
            ticking.cancel()

        asyncio.run(run())
        assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.4

    def test_a_lookup_that_hangs_is_a_relay_that_is_down(self, relays, monkeypatch):
        monkeypatch.setattr(vpn_route, "RELAY_ANSWER_SECONDS", 0.2)
        stub, route = relays(lookup_seconds=0.8)

        async def run():
            transport = vpn_transport.async_transport(route)
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                started = time.monotonic()
                with pytest.raises(httpx.ConnectError) as err:
                    await client.send(self._by_relay(stub))
                return vpn_transport.failed_exit(err.value), time.monotonic() - started

        name, took = asyncio.run(run())
        assert name == "warsaw" and took < 0.7
        assert stub.heads == []
