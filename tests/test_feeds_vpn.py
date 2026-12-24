"""Tumblr and Are.na through the VPN, from `poll_feed` to the sockets.

Both have an API client of their own, so each is held to what the RSS fetch
does: a listed host goes to the VPN's proxy by its checked address or fails,
and nothing goes out directly in its place. No real address is connected to:
`net` answers every lookup and records every direct attempt.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from istota.feeds.models import FeedRecord
from istota.feeds.poller import poll_feed
from istota.sandbox.vpn_route import VpnRoute
from testbed import certs
from tests.support.connect_proxy import ACCEPTED, UNAVAILABLE, ConnectProxy

PUBLIC = "93.184.216.34"
KEY = "SEKRIT-KEY-123"
FEEDS = {
    "tumblr": ("https://someblog.tumblr.com", "api.tumblr.com"),
    "arena": ("arena:some-channel", "api.are.na"),
}
ANSWERS = {
    "api.tumblr.com": {"response": {"posts": [{"id": 1, "summary": "A post"}]}},
    "api.are.na": {"data": [{"id": 1, "type": "Text", "title": "A block"}]},
}
LISTED = ("tumblr.com", "are.na")
UNREAD = "Could not read the feed through the VPN."


@pytest.fixture(params=sorted(FEEDS))
def source(request):
    return request.param


@pytest.fixture
def net(monkeypatch):
    """Every name has the address in `address`; a direct connection is recorded and refused."""

    class Net:
        address = PUBLIC
        direct: list = []

    seen = Net()
    seen.direct = []
    connect = socket.socket.connect

    def lookup(host, port, *args, **kwargs):
        family = socket.AF_INET6 if ":" in seen.address else socket.AF_INET
        target = (seen.address, port, 0, 0) if family == socket.AF_INET6 else (seen.address, port)
        if host in ("127.0.0.1", "localhost"):
            family, target = socket.AF_INET, ("127.0.0.1", port)
        return [(family, socket.SOCK_STREAM, 6, "", target)]

    def watched(self, address):
        if address[0] != "127.0.0.1":
            seen.direct.append(address[:2])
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
        def log_message(self, *args):
            pass

        def do_GET(self):
            host = self.headers["Host"]
            self.server.seen.append((host, self.path))
            status, headers, body = self.server.reply or (200, {}, ANSWERS.get(host, {}))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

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


def _poll(source, hosts, address=("127.0.0.1", 1)):
    feed = FeedRecord(
        id=1, url=FEEDS[source][0], title=None, site_url=None, category_id=None, source_type=source,
        etag=None, last_modified=None, last_fetched_at=None, last_error=None, error_count=0,
        poll_interval_minutes=30, next_poll_at=None,
    )
    return poll_feed(feed, tumblr_api_key=KEY, vpn=VpnRoute(tuple(hosts), tuple(address)))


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
