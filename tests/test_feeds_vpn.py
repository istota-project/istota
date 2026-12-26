"""Tumblr and Are.na through the VPN, from `poll_feed` to the sockets.

Both have an API client of their own, so each is held to what the RSS fetch
does: a listed host goes to the VPN's proxy by its checked address or fails,
and nothing goes out directly in its place. No real address is connected to:
`net` answers every lookup and records every direct attempt.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from istota.feeds import poller
from istota.feeds.models import FeedRecord
from istota.feeds.poller import poll_feed
from istota.feeds.providers import arena, tumblr
from istota.sandbox import guarded_http, vpn_route, vpn_session
from istota.sandbox.vpn_route import VpnRoute
from testbed import certs
from tests.support.connect_proxy import ACCEPTED, UNAVAILABLE, ConnectProxy
from tests.support.vpn_proxies import (
    DEAD, REFUSED_SITE, SILENT_SITE, STALLED, WORKS, VpnProxies, forget_relays,
)
from tests.support.vpn_state import StateFile

PUBLIC = "93.184.216.34"
KEY = "SEKRIT-KEY-123"
FEEDS = {
    "tumblr": ("https://someblog.tumblr.com", "api.tumblr.com"),
    "arena": ("arena:some-channel", "api.are.na"),
}
SOURCES = {**FEEDS, "rss": ("https://feeds.example/rss", "feeds.example")}
ANSWERS = {
    "api.tumblr.com": {"response": {"posts": [{"id": 1, "summary": "A post"}]}},
    "api.are.na": {"data": [{"id": 1, "type": "Text", "title": "A block"}]},
    "feeds.example": b"<rss><channel><title>F</title><item><guid>1</guid><title>A</title></item></channel></rss>",
}
LISTED = ("tumblr.com", "are.na")
UNREAD = "Could not read the feed through the VPN."


@pytest.fixture(params=sorted(FEEDS))
def source(request):
    return request.param


@pytest.fixture
def net(monkeypatch):
    """Every name has the address in `address`. A direct connection is recorded and
    refused, or reaches the port in `far`."""

    class Net:
        address = PUBLIC
        far = None
        relays = None
        direct: list = []

    seen = Net()
    seen.direct = []
    connect = socket.socket.connect

    def lookup(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in seen.address else socket.AF_INET
        target = (seen.address, port, 0, 0) if family == socket.AF_INET6 else (seen.address, port)
        if host in ("127.0.0.1", "localhost"):
            family, target = socket.AF_INET, ("127.0.0.1", port)
        if host.endswith(".relays.mullvad.net"):
            found = seen.relays.resolve(host, port)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port)) for address in found]
        return [(family, socket.SOCK_STREAM, 6, "", target)]

    def watched(self, address):
        if address[0] != "127.0.0.1":
            seen.direct.append(address[:2])
            if seen.far is not None:
                return connect(self, ("127.0.0.1", seen.far))
            raise ConnectionRefusedError("a direct connection")
        return connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket.socket, "connect", watched, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return seen


@pytest.fixture
def api(tmp_path, monkeypatch):
    """The two APIs behind one certificate both clients trust. `reply` changes the answer."""
    crt, key = certs.generate_self_signed(tmp_path / "cert", sans=tuple(ANSWERS))

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):
            host = self.headers["Host"]
            self.server.seen.append((host, self.path))
            status, headers, body = self.server.reply or (200, {}, ANSWERS.get(host, {}))
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.seen, server.reply = [], None
    server.handle_error = lambda *args: None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.port = server.server_address[1]
    monkeypatch.setenv("SSL_CERT_FILE", str(crt))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(crt))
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
        return stub

    yield start
    for stub in running:
        stub.close()


def _poll(source, hosts, address=("127.0.0.1", 1), *, route=None):
    feed = FeedRecord(
        id=1, url=SOURCES[source][0], title=None, site_url=None, category_id=None, source_type=source,
        etag=None, last_modified=None, last_fetched_at=None, last_error=None, error_count=0,
        poll_interval_minutes=30, next_poll_at=None,
    )
    return poll_feed(feed, tumblr_api_key=KEY, vpn=route or VpnRoute(tuple(hosts), tuple(address)))


@pytest.mark.parametrize("hosts", [LISTED, ("*",)], ids=["listed", "all"])
def test_a_listed_site_is_read_through_the_proxy_by_address(source, net, api, proxy, hosts):
    stub = proxy(api.port)
    result = _poll(source, hosts, stub.address)
    assert result.error is None and [item.guid for item in result.items] == ["1"]
    assert stub.asked == [f"{PUBLIC}:443"]
    assert [host for host, _path in api.seen] == [FEEDS[source][1]]
    assert net.direct == []


@pytest.mark.parametrize("hosts", [
    (), ("example.org",), ("*", "!tumblr.com", "!are.na"),
], ids=["no route", "unlisted", "left out"])
def test_any_other_is_read_directly(source, net, proxy, hosts):
    stub = proxy()
    result = _poll(source, hosts, stub.address)
    assert set(net.direct) == {(PUBLIC, 443)} and stub.heads == []
    assert result.unreachable and not result.vpn_failed


@pytest.mark.parametrize("reply", [UNAVAILABLE, b"", b"nonsense\r\n\r\n", ACCEPTED],
                         ids=["503", "closed", "nonsense", "dies after opening"])
def test_a_vpn_that_fails_is_never_replaced_by_a_direct_read(source, net, proxy, caplog, reply):
    stub = proxy(reply=reply)
    with caplog.at_level(logging.DEBUG, logger="istota"):
        result = _poll(source, LISTED, stub.address)
    assert result.error == UNREAD
    assert result.vpn_failed and not result.unreachable and not result.host_answered
    assert net.direct == [] and len(stub.heads) == 1
    assert KEY not in caplog.text and KEY.encode() not in stub.heads[0]


def test_no_vpn_container_is_never_replaced_by_a_direct_read(source, net):
    with socket.create_server(("127.0.0.1", 0)) as spare:
        address = spare.getsockname()[:2]
    result = _poll(source, LISTED, address)
    assert (result.error, result.vpn_failed, net.direct) == (UNREAD, True, [])


def test_a_host_with_ipv6_alone_is_not_read(source, net, proxy):
    net.address = "2606:4700::1111"
    stub = proxy()
    result = _poll(source, LISTED, stub.address)
    assert "no IPv4 address" in result.error and result.vpn_failed
    assert net.direct == [] and stub.heads == []


def test_a_listed_host_on_a_private_address_is_refused(source, net, proxy):
    net.address = "10.0.0.5"
    stub = proxy()
    result = _poll(source, LISTED, stub.address)
    assert "public host" in result.error
    assert net.direct == [] and stub.heads == []


def test_proxy_variables_do_not_take_over(source, net, api, proxy, monkeypatch):
    other, stub = proxy(api.port), proxy(api.port)
    for name in ("HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{other.address[1]}")
    assert _poll(source, LISTED, stub.address).error is None
    assert other.heads == [] and len(stub.heads) == 1


@pytest.mark.parametrize("status,limited", [(404, False), (429, True)])
def test_the_apis_own_refusals_read_the_same(source, net, api, proxy, caplog, status, limited):
    api.reply = (status, {"Retry-After": "300"}, {})
    with caplog.at_level(logging.DEBUG, logger="istota"):
        result = _poll(source, LISTED, proxy(api.port).address)
    assert result.rate_limited is limited and not result.vpn_failed
    if limited:
        assert result.retry_after_seconds == 300
    else:
        assert result.host_answered and "404" in result.error
        assert PUBLIC not in result.error and KEY not in result.error + caplog.text


@pytest.mark.parametrize("target,hosts,asked,direct", [
    ("http://other.example/", ("*",), [f"{PUBLIC}:443", f"{PUBLIC}:80"], []),
    ("https://other.example/", LISTED, [f"{PUBLIC}:443"], [(PUBLIC, 443)]),
], ids=["listed", "unlisted"])
def test_each_hop_of_a_tumblr_redirect_is_asked_about(net, api, proxy, target, hosts, asked, direct):
    api.reply = (302, {"Location": target}, {})
    stub = proxy(api.port)
    result = _poll("tumblr", hosts, stub.address)
    assert result.error and KEY not in result.error
    assert stub.asked == asked and net.direct == direct


@pytest.fixture
def host(tmp_path, monkeypatch):
    file = StateFile(tmp_path / "state.json")
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(file.path))
    return file


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_a_poll_follows_the_hosts_state(name, net, api, proxy, host):
    net.far = api.port
    stub = proxy(api.port)
    route = VpnRoute(("*",), stub.address)

    def way():
        through, direct = len(stub.asked), len(net.direct)
        result = _poll(name, (), route=route)
        assert result.error is None and [item.guid for item in result.items] == ["1"]
        return stub.asked[through:], net.direct[direct:]

    vpn, directly = ([f"{PUBLIC}:443"], []), ([], [(PUBLIC, 443)])
    assert way() == vpn
    host.write()
    assert way() == directly
    host.write(direct=False)
    assert way() == vpn
    host.write()
    assert way() == directly
    host.remove()
    assert way() == vpn


@pytest.mark.parametrize("name", sorted(SOURCES))
def test_a_suspended_vpn_that_blocks_reads_fails_them(name, net, host):
    host.write(direct=False)
    result = _poll(name, ("*",))
    assert (result.error, result.vpn_failed, net.direct) == (UNREAD, True, [])


@pytest.mark.parametrize("kind", ["guarded_http", "vpn_session"])
def test_a_kept_connection_does_not_outlive_the_state(kind, net, api, proxy, host):
    """A client keeps its idle direct connection, which must not serve the next
    read once the VPN is back."""
    net.far = api.port
    stub = proxy(api.port)
    route = VpnRoute(("*",), stub.address)
    url = "https://api.are.na/"
    if kind == "vpn_session":
        client = vpn_session.new_session(route)

        def read():
            return client.get(url, timeout=5)
    else:
        client = guarded_http.new_client(timeout=5, vpn=route)

        def read():
            return guarded_http.guarded_send(
                client, "GET", url, private_hosts=(), max_bytes=4096, timeout=5,
                deadline_seconds=10, vpn=route)

    with client:
        host.write()
        assert [read().status_code, read().status_code] == [200, 200]
        assert (len(net.direct), stub.asked) == (1, []), "the connection was kept"
        host.remove()
        assert read().status_code == 200
        assert (len(net.direct), len(stub.asked)) == (1, 1)
        host.write()
        assert read().status_code == 200
        assert len(stub.asked) == 1


class TestANamedExit:
    """A feed whose host has an exit of its own, by all three clients."""

    HOSTS = tuple(host for _url, host in SOURCES.values())

    @pytest.fixture(params=sorted(SOURCES))
    def feed(self, request):
        return request.param

    @pytest.fixture
    def exits(self, net, monkeypatch):
        """Start the stub with what its two relays do; the route that uses them."""
        forget_relays(monkeypatch)
        running = []

        def start(far_port=None, one=WORKS, two=WORKS, *, name="warsaw", relays=("one", "two"), **options):
            stub = VpnProxies(far_port, {"one": one, "two": two}, **options)
            running.append(stub)
            net.relays = stub
            return stub, VpnRoute(
                self.HOSTS, stub.address, exits=(("warsaw", relays),),
                host_exits=tuple((host, name) for host in self.HOSTS))

        yield start
        for stub in running:
            stub.close()

    def test_it_is_read_by_a_relay(self, feed, net, api, exits):
        """The lookup takes longer than the proxy waits for a client to speak."""
        stub, route = exits(api.port, silence=0.4, lookup_seconds=0.7)
        result = _poll(feed, (), route=route)
        assert result.error is None and [item.guid for item in result.items] == ["1"]
        assert stub.sites == [("one", f"{PUBLIC}:443")]
        assert stub.asked == [stub.relay_target("one")] and stub.dropped == 0
        assert net.direct == []

    def test_the_second_relay_follows_a_dead_first(self, feed, net, api, exits, caplog):
        stub, route = exits(api.port, one=DEAD)
        with caplog.at_level(logging.DEBUG, logger="istota"):
            assert _poll(feed, (), route=route).error is None
        assert stub.sites == [("two", f"{PUBLIC}:443")] and net.direct == []
        said = [r.getMessage() for r in caplog.records if "relay one" in r.getMessage()]
        assert len(said) == 1 and "warsaw" in said[0]
        assert KEY not in caplog.text and "https://" not in said[0]

    def test_a_stalled_relay_leaves_time_for_the_next(self, feed, api, exits, monkeypatch):
        monkeypatch.setattr(vpn_route, "RELAY_ANSWER_SECONDS", 0.4)
        stub, route = exits(api.port, one=STALLED)
        assert _poll(feed, (), route=route).error is None
        assert [name for name, _site in stub.sites] == ["two"]

    def test_every_relay_down_names_the_exit(self, feed, net, exits):
        stub, route = exits(one=DEAD, two=DEAD)
        result = _poll(feed, (), route=route)
        assert "VPN exit warsaw" in result.error and "10.124" not in result.error
        assert result.vpn_failed and not result.unreachable and not result.host_answered
        assert len(stub.asked) == 2 and net.direct == []

    @pytest.mark.parametrize("name,relays", [("warsaw", ()), ("", ("one",))], ids=["no relays", "no exit"])
    def test_a_misconfigured_exit_reads_nothing(self, feed, net, exits, name, relays):
        stub, route = exits(name=name, relays=relays)
        result = _poll(feed, (), route=route)
        assert "VPN exit" in result.error and result.vpn_failed
        assert stub.heads == [] and net.direct == []

    @pytest.mark.parametrize("does", [REFUSED_SITE, SILENT_SITE])
    def test_the_sites_failure_tries_no_second_relay(self, feed, net, exits, monkeypatch, does):
        for module, name in ((poller, "FETCH_TIMEOUT_SECONDS"), (arena, "TIMEOUT_SECONDS"),
                             (tumblr, "TIMEOUT_SECONDS")):
            monkeypatch.setattr(module, name, 0.6)
        stub, route = exits(one=does)
        result = _poll(feed, (), route=route)
        assert (result.error, result.vpn_failed, result.unreachable) == (UNREAD, True, False)
        assert [name for name, _site in stub.sites] == ["one"] and net.direct == []

    def test_no_container_is_the_vpns_failure(self, feed, net, exits):
        stub, route = exits()
        with socket.create_server(("127.0.0.1", 0)) as spare:
            address = spare.getsockname()[:2]
        result = _poll(feed, (), route=dataclasses.replace(route, proxy=address))
        assert (result.error, result.vpn_failed, net.direct) == (UNREAD, True, [])
        assert len(stub.looked_up) == 1

    def test_a_suspended_vpn_is_followed(self, feed, net, api, exits, host):
        net.far = api.port
        stub, route = exits(api.port)
        host.write()
        assert _poll(feed, (), route=route).error is None
        assert net.direct == [(PUBLIC, 443)] and stub.heads == []
        host.write(direct=False)
        assert _poll(feed, (), route=route).error is None
        assert [name for name, _site in stub.sites] == ["one"]

    def test_a_host_outside_the_exits_keeps_its_way(self, feed, net, api, exits):
        stub, route = exits(api.port)
        route = dataclasses.replace(route, host_exits=(("example.org", "warsaw"),))
        assert _poll(feed, (), route=route).error is None
        assert stub.asked == [f"{PUBLIC}:443"] and stub.sites == []
        net.far = api.port
        route = dataclasses.replace(route, hosts=("example.org",))
        assert _poll(feed, (), route=route).error is None
        assert net.direct == [(PUBLIC, 443)] and len(stub.heads) == 1
