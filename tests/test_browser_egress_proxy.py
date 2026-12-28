"""The forward proxy every Chrome connection goes through (#884).

The proxy runs for real on a loopback port, on its own thread's event loop, and
is driven over real sockets the way Chrome drives it. Only the resolver and the
outbound connect are replaced: a public name cannot be made to resolve to a
local test listener any other way.
"""

import asyncio
import importlib.util
import json
import logging
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.support.connect_proxy import ACCEPTED, UNAVAILABLE, ConnectProxy
from tests.support.vpn_proxies import (
    DEAD, NOT_SOCKS, REFUSED_SITE, SILENT_SITE, STALLED, WORKS, VpnProxies,
)
from tests.support.vpn_relays import RelaysFile
from tests.support.vpn_state import StateFile

BROWSER = Path(__file__).resolve().parents[1] / "docker" / "browser"
PUBLIC = "93.184.216.34"


@pytest.fixture
def proxy_module(monkeypatch):
    monkeypatch.syspath_prepend(str(BROWSER))
    for name in ("lib", "lib.istota_net_guard", "lib.istota_vpn_route"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    spec = importlib.util.spec_from_file_location("_egress_proxy", BROWSER / "egress_proxy.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "_egress_proxy", module)
    spec.loader.exec_module(module)
    return module


class Upstream:
    """A listener standing in for the far end: records bytes, answers once."""

    def __init__(self):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.received = []
        self.accepted = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        self.accepted.set()
        with conn:
            conn.settimeout(5)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.received.append(data)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            except OSError:
                pass

    def close(self):
        self.sock.close()


@pytest.fixture
def upstream():
    server = Upstream()
    yield server
    server.close()


@pytest.fixture
def run_proxy(proxy_module, upstream):
    """Start the proxy; ``dns`` maps a name to the addresses it resolves to.

    ``relays`` is a `VpnProxies`, whose names are resolved as well.
    """
    started = []

    def start(dns, private_hosts=(), far_port=None, fails=None, vpn=None, own_hosts=(), relays=None):
        connected = []

        def resolve(host, port):
            if host not in dns and relays is not None:
                return relays.resolve(host, port)
            return dns.get(host, [])

        async def connect(address, port):
            connected.append((address, port))
            error = (fails or {}).get(address)
            if error == "hang":
                await asyncio.sleep(60)
            if error is not None:
                raise error
            return await asyncio.open_connection("127.0.0.1", far_port or upstream.port)

        options = {} if vpn is None else {"vpn": vpn}
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        box = {}

        async def main():
            box["server"] = await proxy_module.serve(
                "127.0.0.1", 0, private_hosts=private_hosts, own_hosts=own_hosts, resolve=resolve,
                connect=connect, **options,
            )
            ready.set()

        thread = threading.Thread(
            target=lambda: (loop.run_until_complete(main()), loop.run_forever()), daemon=True,
        )
        thread.start()
        assert ready.wait(5)
        started.append((loop, thread, box["server"]))
        return box["server"].sockets[0].getsockname()[1], connected

    yield start

    for loop, thread, server in started:
        async def stop(server=server):
            server.close()
            tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        asyncio.run_coroutine_threadsafe(stop(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


def _ask(port, request: bytes, until: bytes = b"") -> bytes:
    """The whole answer. An opened tunnel nothing was sent into stays silent, so the
    reading stops at its 200, or at ``until`` for a site that speaks first."""
    bare_connect = request.startswith(b"CONNECT ") and request.index(b"\r\n\r\n") == len(request) - 4
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        out = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                out += chunk
                if bare_connect and out.startswith(b"HTTP/1.1 200") and out.endswith(until or b"\r\n\r\n"):
                    break
        except TimeoutError:
            pass
        return out


def _connect_request(authority: str) -> bytes:
    return f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n\r\n".encode()


class TestRefused:
    @pytest.mark.parametrize("authority", [
        "127.0.0.1:9223",  # the control API
        "localhost.:9301",  # a debugging port, by a name
        "169.254.169.254:80",  # cloud metadata
        "10.0.0.5:443",
        "[::1]:9223",
        "[::ffff:127.0.0.1]:9223",
        "0.0.0.0:9223",
    ])
    def test_connect_to_a_private_address(self, run_proxy, upstream, authority):
        port, connected = run_proxy({"localhost.": ["127.0.0.1"]})
        reply = _ask(port, _connect_request(authority))
        assert reply.startswith(b"HTTP/1.1 403")
        assert connected == []
        assert not upstream.accepted.is_set()

    def test_a_name_with_one_private_address_among_public_ones(self, run_proxy):
        port, connected = run_proxy({"mixed.example": [PUBLIC, "10.0.0.5"]})
        assert _ask(port, _connect_request("mixed.example:443")).startswith(b"HTTP/1.1 403")
        assert connected == []

    def test_plain_http_to_a_private_address_says_why(self, run_proxy, monkeypatch):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
        port, connected = run_proxy({})
        reply = _ask(port, b"GET http://127.0.0.1:9223/health HTTP/1.1\r\nHost: 127.0.0.1:9223\r\n\r\n")
        assert reply.startswith(b"HTTP/1.1 403")
        assert b"private address" in reply
        assert b"X-Istota-Refused: per-start-mark\r\n" in reply
        assert connected == []

    def test_each_request_resolves_again(self, run_proxy):
        """A rebinding answer: public on one lookup, private on the next."""
        dns = {"rebind.example": [PUBLIC]}
        port, connected = run_proxy(dns)
        assert _ask(port, _connect_request("rebind.example:443")).startswith(b"HTTP/1.1 200")
        dns["rebind.example"] = ["127.0.0.1"]
        assert _ask(port, _connect_request("rebind.example:443")).startswith(b"HTTP/1.1 403")
        assert connected == [(PUBLIC, 443)]

    @pytest.mark.parametrize("request_bytes", [
        b"GET /origin-form HTTP/1.1\r\nHost: example.com\r\n\r\n",
        b"GET ftp://example.com/ HTTP/1.1\r\n\r\n",
        b"CONNECT nonsense HTTP/1.1\r\n\r\n",
        b"not http at all\r\n\r\n",
    ])
    def test_a_request_it_cannot_place(self, run_proxy, request_bytes):
        port, connected = run_proxy({"example.com": [PUBLIC]})
        assert _ask(port, request_bytes).startswith(b"HTTP/1.1 400")
        assert connected == []

    def test_a_head_past_the_limit(self, run_proxy, proxy_module):
        port, connected = run_proxy({})
        filler = b"x" * (proxy_module.MAX_HEAD_BYTES + 1024)
        assert _ask(port, b"GET http://a.example/ HTTP/1.1\r\nX: " + filler + b"\r\n\r\n").startswith(b"HTTP/1.1 431")
        assert connected == []

    def test_a_name_that_does_not_resolve(self, run_proxy):
        port, connected = run_proxy({})
        assert _ask(port, _connect_request("gone.example:443")).startswith(b"HTTP/1.1 502")
        assert connected == []


class TestAllowed:
    def test_connect_tunnels_to_the_address_it_checked(self, run_proxy, upstream):
        port, connected = run_proxy({"public.example": [PUBLIC]})
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(_connect_request("public.example:443"))
            assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            sock.sendall(b"inside the tunnel\r\n\r\n")
            assert sock.recv(4096).startswith(b"HTTP/1.1 200 OK")
        assert connected == [(PUBLIC, 443)]
        assert upstream.received == [b"inside the tunnel\r\n\r\n"]

    def test_plain_http_goes_out_in_origin_form_without_proxy_headers(self, run_proxy, upstream):
        port, connected = run_proxy({"public.example": [PUBLIC]})
        reply = _ask(port, (
            b"GET http://public.example/a/b?c=1 HTTP/1.1\r\n"
            b"Host: public.example\r\n"
            b"Proxy-Connection: keep-alive\r\n"
            b"Proxy-Authorization: Basic x\r\n"
            b"Connection: keep-alive\r\n"
            b"User-Agent: test\r\n\r\n"
        ))
        assert reply.endswith(b"ok")
        assert connected == [(PUBLIC, 80)]
        sent = upstream.received[0]
        assert sent.startswith(b"GET /a/b?c=1 HTTP/1.1\r\n")
        assert b"Host: public.example\r\n" in sent
        assert b"User-Agent: test\r\n" in sent
        assert b"Connection: close\r\n" in sent
        assert b"roxy-" not in sent
        assert b"keep-alive" not in sent

    def test_a_listed_name_reaches_its_private_address(self, run_proxy):
        port, connected = run_proxy({"wiki.corp": ["10.0.0.5"]}, private_hosts=["wiki.corp"])
        assert _ask(port, _connect_request("wiki.corp:443")).startswith(b"HTTP/1.1 200")
        assert connected == [("10.0.0.5", 443)]

    def test_a_wildcard_reaches_the_names_below_it(self, run_proxy):
        names = {"a.b.corp.example": ["10.0.0.5"], "corp.example": ["10.0.0.6"]}
        port, connected = run_proxy(names, private_hosts=["*.corp.example"])
        assert _ask(port, _connect_request("a.b.corp.example:443")).startswith(b"HTTP/1.1 200")
        assert _ask(port, _connect_request("corp.example:443")).startswith(b"HTTP/1.1 403")
        assert connected == [("10.0.0.5", 443)]

    @pytest.mark.parametrize("granted", ["odd.corp", "*.odd.corp"])
    @pytest.mark.parametrize("address", ["127.0.0.1", "::1", "::ffff:127.0.0.1", "0.0.0.0"])
    def test_listing_a_name_never_reaches_this_container(self, run_proxy, address, granted):
        """The API and the debugging ports stay out of reach of a grant."""
        name = granted.replace("*", "api")
        port, connected = run_proxy({name: [address]}, private_hosts=[granted])
        assert _ask(port, _connect_request(f"{name}:9223")).startswith(b"HTTP/1.1 403")
        assert connected == []


class TestTheInstallsOwnName:
    """Refused by name, wherever it resolves and whatever is granted."""

    OWN = "istota.example.com"

    @pytest.mark.parametrize("authority", [
        "istota.example.com:443", "istota.example.com:8443", "ISTOTA.Example.COM:443",
        "istota.example.com.:443",
    ])
    def test_connect_is_refused(self, run_proxy, authority):
        port, connected = run_proxy({self.OWN: [PUBLIC]}, own_hosts=[self.OWN])
        reply = _ask(port, _connect_request(authority))
        assert reply.startswith(b"HTTP/1.1 403")
        assert b"Istota's own web address" in reply
        assert connected == []

    def test_plain_http_is_refused(self, run_proxy):
        port, connected = run_proxy({self.OWN: [PUBLIC]}, own_hosts=[self.OWN])
        reply = _ask(port, b"GET http://istota.example.com/istota/ HTTP/1.1\r\nHost: istota.example.com\r\n\r\n")
        assert reply.startswith(b"HTTP/1.1 403") and b"Istota's own web address" in reply
        assert connected == []

    def test_no_grant_and_no_vpn_route_opens_it(self, run_proxy, proxy_module):
        vpn = proxy_module.VpnRoute(("*",), ("127.0.0.1", 1))
        port, connected = run_proxy(
            {self.OWN: ["10.0.0.5"]}, private_hosts=[self.OWN], own_hosts=[self.OWN], vpn=vpn)
        assert _ask(port, _connect_request("istota.example.com:443")).startswith(b"HTTP/1.1 403")
        assert connected == []

    @pytest.mark.parametrize("name", ["example.com", "cloud.example.com", "a.istota.example.com", "notistota.example.com"])
    def test_a_name_beside_it_is_open(self, run_proxy, name):
        port, connected = run_proxy({name: [PUBLIC]}, own_hosts=[self.OWN])
        assert _ask(port, _connect_request(f"{name}:443")).startswith(b"HTTP/1.1 200")
        assert connected == [(PUBLIC, 443)]

    def test_the_cause_says_which_refusal_it_was(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
        port, _ = run_proxy({self.OWN: [PUBLIC]}, own_hosts=[self.OWN])
        assert b"X-Istota-Refused: per-start-mark" in _ask(port, _connect_request("istota.example.com:443"))
        monkeypatch.setattr(proxy_module, "PROXY_PORT", port)
        assert proxy_module.failure_cause(0, self.OWN, 443, 0.0) == "own_address_refused"

    def test_the_pdf_reader_refuses_it(self, proxy_module):
        import pdf_text

        with pytest.raises(pdf_text._Refused) as refused:
            pdf_text._target(
                "https://istota.example.com:8443/a.pdf", resolve=lambda host, port: [PUBLIC],
                private_hosts=[self.OWN], own_hosts=[self.OWN],
            )
        assert refused.value.reason == "pdf_own_address"
        assert "Istota's own web address" in pdf_text.MESSAGES["pdf_own_address"]

    def test_the_names_from_the_environment(self, proxy_module, monkeypatch):
        monkeypatch.setenv("BROWSER_OWN_HOSTS", "istota.example.com,other.example.com")
        assert proxy_module.own_hosts() == ["istota.example.com", "other.example.com"]
        monkeypatch.delenv("BROWSER_OWN_HOSTS")
        assert proxy_module.own_hosts() == []


class Stubborn:
    """A far end that answers once, ignores every close, and stays open."""

    def __init__(self, answer=b""):
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.answer = answer
        self.held = []
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.held.append(conn)
            if self.answer:
                conn.recv(4096)
                conn.sendall(self.answer)

    def close(self):
        for conn in self.held:
            conn.close()
        self.sock.close()


class TestAFarEndCannotHoldTheProxy:
    def test_a_far_end_ignoring_a_close_gives_its_slot_back(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setattr(proxy_module, "MAX_CONNECTIONS", 1)
        monkeypatch.setattr(proxy_module, "RELAY_TICK_S", 0.05)
        monkeypatch.setattr(proxy_module, "CLOSE_GRACE_S", 0.2)
        far = Stubborn()
        try:
            port, _ = run_proxy({"public.example": [PUBLIC]}, far_port=far.port)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(_connect_request("public.example:443"))
                assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            deadline = time.monotonic() + 5
            while True:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(_connect_request("public.example:443"))
                    reply = sock.recv(4096)
                if reply.startswith(b"HTTP/1.1 200") or time.monotonic() > deadline:
                    break
                time.sleep(0.05)
            assert reply.startswith(b"HTTP/1.1 200")
        finally:
            far.close()

    def test_a_silent_tunnel_is_closed(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setattr(proxy_module, "RELAY_TICK_S", 0.05)
        monkeypatch.setattr(proxy_module, "TUNNEL_IDLE_S", 0.2)
        far = Stubborn()
        try:
            port, _ = run_proxy({"public.example": [PUBLIC]}, far_port=far.port)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(_connect_request("public.example:443"))
                assert sock.recv(4096).startswith(b"HTTP/1.1 200")
                assert sock.recv(4096) == b""
        finally:
            far.close()

    def test_a_plain_response_says_the_connection_closes(self, run_proxy):
        far = Stubborn(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: keep-alive\r\n"
                       b"Keep-Alive: timeout=5\r\n\r\nok")
        try:
            port, _ = run_proxy({"public.example": [PUBLIC]}, far_port=far.port)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                sock.sendall(b"GET http://public.example/ HTTP/1.1\r\nHost: public.example\r\n\r\n")
                reply = b""
                while b"ok" not in reply:
                    reply += sock.recv(4096)
            assert b"Connection: close\r\n" in reply
            assert b"keep-alive" not in reply.lower()
            assert reply.endswith(b"\r\n\r\nok")
        finally:
            far.close()

    def test_a_lookup_past_its_deadline_is_a_bad_gateway(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setattr(proxy_module, "DNS_TIMEOUT_S", 0.05)
        release = threading.Event()

        class SlowDns(dict):
            def get(self, host, default=None):
                release.wait(5)
                return default

        port, connected = run_proxy(SlowDns())
        try:
            assert _ask(port, _connect_request("slow.example:443")).startswith(b"HTTP/1.1 502")
            assert connected == []
        finally:
            release.set()


class TestWhyItCouldNotConnect:
    """The 502 says nothing, and Chrome hides it, so browse_api asks (#1440)."""

    @pytest.fixture(autouse=True)
    def mark(self, monkeypatch, proxy_module):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 0.05)

    @staticmethod
    def _cause(proxy_module, monkeypatch, proxy_port, host, port, since=0.0):
        monkeypatch.setattr(proxy_module, "PROXY_PORT", proxy_port)
        return proxy_module.failure_cause(0, host, port, since)

    @pytest.mark.parametrize(("dns", "fails", "cause"), [
        ({}, {}, "dns_failure"),
        ({"far.example": [PUBLIC]}, {PUBLIC: "hang"}, "connect_timeout"),
        ({"far.example": [PUBLIC]}, {PUBLIC: ConnectionRefusedError()}, "connection_refused"),
        ({"far.example": [PUBLIC]}, {PUBLIC: OSError(113, "No route to host")}, "unreachable"),
        # An IPv6 address nothing here can route to does not hide the real reason.
        ({"far.example": ["2606:4700::1111", PUBLIC]},
         {"2606:4700::1111": OSError(101, "Network is unreachable"), PUBLIC: ConnectionRefusedError()},
         "connection_refused"),
    ])
    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_a_502_has_a_cause_and_a_log_line(
        self, run_proxy, proxy_module, monkeypatch, caplog, dns, fails, cause, scheme,
    ):
        caplog.set_level("INFO")
        port, _ = run_proxy(dns, fails=fails)
        if scheme == "https":
            request, far = _connect_request("far.example:443"), 443
        else:
            request, far = b"GET http://far.example/reset?token=hunter2 HTTP/1.1\r\nCookie: sid=s3cret\r\n\r\n", 80
        reply = _ask(port, request)
        assert reply.startswith(b"HTTP/1.1 502")
        # A page can read its own origin's headers, so the mark is not in this one.
        assert b"per-start-mark" not in reply
        assert self._cause(proxy_module, monkeypatch, port, "far.example", far) == cause
        assert f"far.example:{far}: {cause}" in caplog.text
        assert "hunter2" not in caplog.text and "s3cret" not in caplog.text and "/reset" not in caplog.text

    def test_a_private_address_is_named_without_the_address_or_a_connection(
        self, run_proxy, proxy_module, monkeypatch,
    ):
        port, connected = run_proxy({"inside.example": [PUBLIC, "10.0.0.5"]})
        assert _ask(port, _connect_request("inside.example:443")).startswith(b"HTTP/1.1 403")
        assert self._cause(proxy_module, monkeypatch, port, "inside.example", 443) == "private_address_refused"
        assert connected == []

    def test_only_what_was_asked_for_since_then_is_answered(self, run_proxy, proxy_module, monkeypatch):
        port, _ = run_proxy({})
        _ask(port, _connect_request("gone.example:443"))
        after = time.monotonic()
        assert self._cause(proxy_module, monkeypatch, port, "gone.example", 443, since=after) is None
        assert self._cause(proxy_module, monkeypatch, port, "gone.example", 8443) is None
        assert self._cause(proxy_module, monkeypatch, port, "other.example", 443) is None

    def test_another_chromes_failures_are_not_answered(self, run_proxy, proxy_module, monkeypatch):
        mine, _ = run_proxy({})
        theirs, _ = run_proxy({})
        _ask(theirs, _connect_request("gone.example:443"))
        assert self._cause(proxy_module, monkeypatch, theirs, "gone.example", 443) == "dns_failure"
        assert self._cause(proxy_module, monkeypatch, mine, "gone.example", 443) is None

    def test_a_connection_that_works_clears_the_cause(self, run_proxy, proxy_module, monkeypatch):
        fails = {"2606:4700::1111": OSError(101, "Network is unreachable")}
        port, _ = run_proxy({"far.example": ["2606:4700::1111", PUBLIC]}, fails=fails)
        assert _ask(port, _connect_request("far.example:443")).startswith(b"HTTP/1.1 200")
        assert self._cause(proxy_module, monkeypatch, port, "far.example", 443) is None

    def test_a_cause_is_there_while_other_addresses_are_still_tried(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 3)
        other = "93.184.216.35"
        port, connected = run_proxy({"far.example": [PUBLIC, other]},
                                    fails={PUBLIC: ConnectionRefusedError(), other: "hang"})
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(_connect_request("far.example:443"))
            deadline = time.monotonic() + 2
            while len(connected) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            assert self._cause(proxy_module, monkeypatch, port, "far.example", 443) == "connection_refused"

    def test_the_record_is_bounded_and_short_lived(self, run_proxy, proxy_module, monkeypatch):
        monkeypatch.setattr(proxy_module, "FAILURES_KEPT", 2)
        port, _ = run_proxy({})
        for name in ("a.example", "b.example", "c.example"):
            _ask(port, _connect_request(f"{name}:443"))
        assert self._cause(proxy_module, monkeypatch, port, "a.example", 443) is None
        assert self._cause(proxy_module, monkeypatch, port, "c.example", 443) == "dns_failure"
        monkeypatch.setattr(proxy_module, "FAILURE_TTL_S", -1)
        assert self._cause(proxy_module, monkeypatch, port, "c.example", 443) is None

    @pytest.mark.parametrize("target", [
        "/failure-cause?host=gone.example&port=443&since=0",
        "http://127.0.0.1:9225/failure-cause?host=gone.example&port=443&since=0",
    ])
    def test_a_page_cannot_ask(self, run_proxy, target):
        """Chrome only ever sends a proxy the second form, and the first needs the mark."""
        port, _ = run_proxy({})
        _ask(port, _connect_request("gone.example:443"))
        reply = _ask(port, f"GET {target} HTTP/1.1\r\nX-Istota-Refused: guessed\r\n\r\n".encode())
        assert reply.startswith((b"HTTP/1.1 400", b"HTTP/1.1 403"))
        assert b"dns_failure" not in reply

    def test_nobody_listening_is_no_cause(self, proxy_module, monkeypatch):
        with socket.create_server(("127.0.0.1", 0)) as spare:
            port = spare.getsockname()[1]
        assert self._cause(proxy_module, monkeypatch, port, "gone.example", 443) is None


class TestTheVpn:
    """A listed host is reached through the VPN's proxy, or not at all."""

    OTHER = "93.184.216.35"

    @pytest.fixture(autouse=True)
    def mark(self, monkeypatch):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")

    @pytest.fixture
    def vpn(self, proxy_module):
        """Start a stub VPN proxy; answers it and the route that uses it."""
        running = []

        def start(far_port=None, **options):
            stub = ConnectProxy(far_port, **options)
            running.append(stub)
            return stub, proxy_module.VpnRoute(("listed.example",), stub.address)

        yield start
        for stub in running:
            stub.close()

    _cause = staticmethod(TestWhyItCouldNotConnect._cause)

    @pytest.mark.parametrize("name", ["listed.example", "www.listed.example", "WWW.Listed.example."])
    def test_a_listed_host_arrives_there_as_the_checked_address(self, run_proxy, upstream, vpn, name):
        stub, route = vpn(upstream.port)
        port, connected = run_proxy({name: [PUBLIC], name.lower(): [PUBLIC]}, vpn=route)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(_connect_request(f"{name}:443"))
            assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            sock.sendall(b"inside the tunnel\r\n\r\n")
            assert sock.recv(4096).startswith(b"HTTP/1.1 200 OK")
        assert stub.heads == [f"CONNECT {PUBLIC}:443 HTTP/1.1\r\nHost: {PUBLIC}:443\r\n\r\n".encode()]
        assert connected == []
        assert upstream.received == [b"inside the tunnel\r\n\r\n"]

    def test_plain_http_goes_through_it_too(self, run_proxy, upstream, vpn):
        stub, route = vpn(upstream.port)
        port, connected = run_proxy({"listed.example": [PUBLIC]}, vpn=route)
        reply = _ask(port, b"GET http://listed.example/a HTTP/1.1\r\nHost: listed.example\r\n\r\n")
        assert reply.endswith(b"ok")
        assert stub.asked == [f"{PUBLIC}:80"]
        assert upstream.received[0].startswith(b"GET /a HTTP/1.1\r\n")
        assert connected == []

    def test_an_unlisted_host_does_not_arrive_there(self, run_proxy, upstream, vpn):
        stub, route = vpn(upstream.port)
        port, connected = run_proxy({"notlisted.example": [PUBLIC]}, vpn=route)
        assert _ask(port, _connect_request("notlisted.example:443")).startswith(b"HTTP/1.1 200")
        assert connected == [(PUBLIC, 443)]
        assert stub.heads == []

    def test_a_private_address_is_refused_before_it_sees_anything(self, run_proxy, vpn):
        stub, route = vpn()
        port, connected = run_proxy({"listed.example": [PUBLIC, "10.0.0.5"]}, vpn=route)
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 403")
        assert stub.heads == [] and connected == []

    def test_a_granted_private_address_is_reached_directly(self, run_proxy, vpn):
        stub, route = vpn()
        port, connected = run_proxy(
            {"listed.example": ["10.0.0.5"]}, private_hosts=["listed.example"], vpn=route,
        )
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 200")
        assert connected == [("10.0.0.5", 443)] and stub.heads == []

    @pytest.mark.parametrize("reply", [
        UNAVAILABLE,
        b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n",
        b"HTTP/1.1 200 OK\r\n",  # closed before the head ended
        b"HTTP/1.1 200 OK\r\nX: " + b"x" * 9000 + b"\r\n\r\n",
        b"",
    ], ids=["503", "407", "cut off", "too long", "closed"])
    def test_a_refusal_is_named_and_nothing_goes_out_directly(
        self, run_proxy, proxy_module, monkeypatch, vpn, reply,
    ):
        stub, route = vpn(reply=reply)
        port, connected = run_proxy({"listed.example": [PUBLIC]}, vpn=route)
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 502")
        assert self._cause(proxy_module, monkeypatch, port, "listed.example", 443) == "vpn_unavailable"
        assert stub.asked == [f"{PUBLIC}:443"]
        assert connected == []

    @pytest.mark.parametrize("where", ["closed port", "no such name"])
    def test_a_missing_container_is_named_at_once(self, run_proxy, proxy_module, monkeypatch, where):
        with socket.create_server(("127.0.0.1", 0)) as spare:
            address = spare.getsockname()
        if where == "no such name":
            address = ("vpn.invalid", 8888)
        route = proxy_module.VpnRoute(("listed.example",), address)
        port, connected = run_proxy({"listed.example": [PUBLIC]}, vpn=route)
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 502")
        assert self._cause(proxy_module, monkeypatch, port, "listed.example", 443) == "vpn_unavailable"
        assert connected == []

    def test_a_host_with_no_ipv4_address(self, run_proxy, proxy_module, monkeypatch, vpn):
        stub, route = vpn()
        port, connected = run_proxy({"listed.example": ["2606:4700::1111"]}, vpn=route)
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 502")
        assert self._cause(proxy_module, monkeypatch, port, "listed.example", 443) == "vpn_no_ipv4"
        assert stub.heads == [] and connected == []

    def test_an_address_that_never_answers_leaves_time_for_the_next(
        self, run_proxy, proxy_module, monkeypatch, upstream, vpn,
    ):
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 1)
        stub, route = vpn(upstream.port, replies={PUBLIC: None})
        port, _ = run_proxy({"listed.example": ["2606:4700::1111", PUBLIC, self.OTHER]}, vpn=route)
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 200")
        assert stub.asked == [f"{PUBLIC}:443", f"{self.OTHER}:443"]
        assert self._cause(proxy_module, monkeypatch, port, "listed.example", 443) is None

    def test_one_timeout_covers_every_address(self, run_proxy, proxy_module, monkeypatch, vpn):
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 0.6)
        stub, route = vpn(reply=None)
        port, connected = run_proxy({"listed.example": [PUBLIC, self.OTHER, "93.184.216.36"]}, vpn=route)
        started = time.monotonic()
        assert _ask(port, _connect_request("listed.example:443")).startswith(b"HTTP/1.1 502")
        assert time.monotonic() - started < 1.5
        assert len(stub.heads) == 3 and connected == []
        assert self._cause(proxy_module, monkeypatch, port, "listed.example", 443) == "vpn_unavailable"

    def test_what_the_site_sent_with_the_reply_is_kept(self, run_proxy, vpn):
        _stub, route = vpn(reply=ACCEPTED + b"220 the site speaks first\r\n")
        port, _ = run_proxy({"listed.example": [PUBLIC]}, vpn=route)
        reply = _ask(port, _connect_request("listed.example:443"), until=b"first\r\n")
        assert reply == b"HTTP/1.1 200 Connection Established\r\n\r\n220 the site speaks first\r\n"

    def test_a_running_proxy_follows_the_hosts_state(
        self, run_proxy, proxy_module, monkeypatch, tmp_path, vpn,
    ):
        host = StateFile(tmp_path / "state.json")
        monkeypatch.setattr(sys.modules["lib.istota_vpn_route"], "STATE_FILE", str(host.path))
        # Not `upstream`, which takes one connection.
        with socket.create_server(("127.0.0.1", 0)) as far:
            stub, route = vpn(far.getsockname()[1])
            port, connected = run_proxy(
                {"listed.example": [PUBLIC]}, far_port=far.getsockname()[1], vpn=route)

            def way():
                through, direct = len(stub.heads), len(connected)
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(_connect_request("listed.example:443"))
                    assert sock.recv(4096).startswith(b"HTTP/1.1 200")
                return len(stub.heads) - through, len(connected) - direct

            assert way() == (1, 0)
            host.write()
            assert way() == (0, 1)
            host.write(direct=False)
            assert way() == (1, 0)
            host.write()
            assert way() == (0, 1)
            host.remove()
            assert way() == (1, 0)


class TestANamedExit:
    """A host with an exit of its own leaves by a relay of that exit, or not at all."""

    OTHER = "93.184.216.35"
    FIRST, SECOND = "pl-waw-wg-101", "pl-waw-wg-102"

    @pytest.fixture(autouse=True)
    def mark(self, monkeypatch):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")

    @pytest.fixture
    def vpn(self, proxy_module):
        """Start the VPN's proxy and the relays behind it; answers both and the route."""
        running = []

        def start(far_port=None, first=WORKS, second=WORKS, hosts=(), host_exits=(("news.example", "warsaw"),),
                  **options):
            stub = VpnProxies(far_port, {self.FIRST: first, self.SECOND: second}, **options)
            running.append(stub)
            route = proxy_module.VpnRoute(
                hosts, stub.address, exits=(("warsaw", (self.FIRST, self.SECOND)), ("empty", ())),
                host_exits=host_exits,
            )
            return stub, route

        yield start
        for stub in running:
            stub.close()

    _cause = staticmethod(TestWhyItCouldNotConnect._cause)

    def _fails(self, proxy_module, monkeypatch, port, host="news.example"):
        """The cause of a CONNECT that got no tunnel."""
        assert _ask(port, _connect_request(f"{host}:443")).startswith(b"HTTP/1.1 502")
        return self._cause(proxy_module, monkeypatch, port, host, 443)

    def test_its_first_relay_is_asked_for_the_checked_address(self, run_proxy, upstream, vpn):
        stub, route = vpn(upstream.port)
        port, connected = run_proxy({"www.news.example": [PUBLIC]}, vpn=route, relays=stub)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(_connect_request("www.news.example:443"))
            assert sock.recv(4096).startswith(b"HTTP/1.1 200")
            sock.sendall(b"inside the tunnel\r\n\r\n")
            assert sock.recv(4096).startswith(b"HTTP/1.1 200 OK")
        assert stub.asked == [stub.relay_target(self.FIRST)]
        assert stub.sites == [(self.FIRST, f"{PUBLIC}:443")]
        assert upstream.received == [b"inside the tunnel\r\n\r\n"]
        assert connected == []

    def test_plain_http_leaves_by_it_too(self, run_proxy, upstream, vpn):
        stub, route = vpn(upstream.port)
        port, connected = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, b"GET http://news.example/a HTTP/1.1\r\nHost: news.example\r\n\r\n").endswith(b"ok")
        assert stub.sites == [(self.FIRST, f"{PUBLIC}:80")]
        assert connected == []

    @pytest.mark.parametrize("does", [DEAD, STALLED, NOT_SOCKS])
    def test_the_second_relay_follows_one_that_is_down(
        self, run_proxy, proxy_module, monkeypatch, upstream, vpn, does,
    ):
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 3)
        stub, route = vpn(upstream.port, first=does)
        port, connected = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        assert stub.asked == [stub.relay_target(self.FIRST), stub.relay_target(self.SECOND)]
        assert stub.sites == [(self.SECOND, f"{PUBLIC}:443")]
        assert connected == []

    def test_no_relay_left_is_the_exits_failure(
        self, run_proxy, proxy_module, monkeypatch, vpn, caplog,
    ):
        """Not the site's: its second address is not tried, and nor is another way out."""
        caplog.set_level(logging.INFO)
        stub, route = vpn(first=DEAD, second=DEAD)
        port, connected = run_proxy({"news.example": [PUBLIC, self.OTHER]}, vpn=route, relays=stub)
        assert self._fails(proxy_module, monkeypatch, port) == "vpn_exit_unavailable"
        assert stub.asked == [stub.relay_target(self.FIRST), stub.relay_target(self.SECOND)]
        assert stub.sites == [] and connected == []
        assert "'warsaw'" in caplog.text
        assert "10.124." not in caplog.text

    @pytest.mark.parametrize("does", [REFUSED_SITE, SILENT_SITE])
    def test_the_sites_failure_tries_no_second_relay(self, run_proxy, proxy_module, monkeypatch, vpn, does):
        monkeypatch.setattr(proxy_module, "CONNECT_TIMEOUT_S", 1)
        stub, route = vpn(first=does)
        port, connected = run_proxy({"news.example": [PUBLIC, self.OTHER]}, vpn=route, relays=stub)
        assert self._fails(proxy_module, monkeypatch, port) == "vpn_unavailable"
        assert stub.sites == [(self.FIRST, f"{PUBLIC}:443"), (self.FIRST, f"{self.OTHER}:443")]
        assert connected == []

    @pytest.mark.parametrize("exit_name", ["empty", "unknown", ""])
    def test_an_exit_with_no_relays_reads_nothing(self, run_proxy, proxy_module, monkeypatch, vpn, exit_name):
        stub, route = vpn(host_exits=(("news.example", exit_name),))
        port, connected = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert self._fails(proxy_module, monkeypatch, port) == "vpn_exit_unavailable"
        assert stub.heads == [] and connected == []

    def test_no_container_is_the_vpns_failure(self, run_proxy, proxy_module, monkeypatch, vpn):
        stub, route = vpn()
        stub.close()
        port, connected = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert self._fails(proxy_module, monkeypatch, port) == "vpn_unavailable"
        assert len(stub.looked_up) == 1 and connected == []

    def test_a_relay_is_looked_up_before_the_proxy_is_connected_to(self, run_proxy, upstream, vpn):
        """gluetun closes a connection that says nothing for a second."""
        stub, route = vpn(upstream.port, silence=0.2, lookup_seconds=0.5)
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        assert stub.sites == [(self.FIRST, f"{PUBLIC}:443")] and stub.dropped == 0

    def test_a_relays_lookup_leaves_the_loops_own_threads_alone(self, run_proxy, upstream, vpn, monkeypatch):
        """They look the VPN's proxy up, and a nameserver that is down holds a thread."""
        stub, route = vpn(upstream.port)
        threads = []
        resolve = stub.resolve
        monkeypatch.setattr(
            stub, "resolve", lambda *asked: threads.append(threading.current_thread().name) or resolve(*asked))
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        assert len(threads) == 1 and threads[0].startswith("egress-dns")

    def test_other_hosts_are_read_as_without_it(self, run_proxy, vpn):
        with socket.create_server(("127.0.0.1", 0)) as far:
            far_port = far.getsockname()[1]
            stub, route = vpn(far_port, hosts=("listed.example",))
            port, connected = run_proxy(
                {"listed.example": [PUBLIC], "other.example": [self.OTHER]}, far_port=far_port, vpn=route,
                relays=stub)
            for name in ("listed.example", "other.example"):
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(_connect_request(f"{name}:443"))
                    assert sock.recv(4096).startswith(b"HTTP/1.1 200")
        assert stub.asked == [f"{PUBLIC}:443"] and stub.sites == [] and stub.looked_up == []
        assert connected == [(self.OTHER, 443)]

    def test_a_suspended_vpn_reads_it_directly(self, run_proxy, vpn, monkeypatch, tmp_path):
        host = StateFile(tmp_path / "state.json")
        host.write()
        monkeypatch.setattr(sys.modules["lib.istota_vpn_route"], "STATE_FILE", str(host.path))
        stub, route = vpn()
        port, connected = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        assert stub.heads == [] and connected == [(PUBLIC, 443)]


class TestTheExitListeners:
    """One more proxy per Chrome and exit, for a page a task asked to read through it."""

    FIRST, SECOND = TestANamedExit.FIRST, TestANamedExit.SECOND
    EXITS = {"exits": {"warsaw": [FIRST, SECOND], "malmo": ["se-mma-wg-101"]}, "hosts": {"news.example": "malmo"}}

    @pytest.fixture(autouse=True)
    def configured(self, monkeypatch):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
        monkeypatch.setenv("VPN_HOSTS", "*,!bank.example")
        monkeypatch.setenv("VPN_EXITS", json.dumps(self.EXITS))

    vpn = TestANamedExit.vpn

    def _used(self, proxy_module, monkeypatch, port, host="news.example", since=0.0):
        """What browse_api learns of a listener on ``port``, taken for the exit `warsaw`'s."""
        monkeypatch.setattr(proxy_module, "EXIT_PORT", port - 1)
        return proxy_module.relay_used(0, "warsaw", host, 443, since)

    def test_the_ports(self, proxy_module):
        assert proxy_module.exit_names() == ("default", "warsaw", "malmo")
        assert [proxy_module.exit_port(0, name) for name in ("default", "warsaw", "malmo")] == [9400, 9401, 9402]
        assert proxy_module.exit_port(2, "malmo") == 9466

    @pytest.mark.parametrize("value", ["", "{", '{"exits": {}, "hosts": {}}'])
    def test_none_without_exits(self, proxy_module, monkeypatch, value):
        monkeypatch.setenv("VPN_EXITS", value)
        assert proxy_module.exit_names() == ()
        assert [port for port, _, _ in proxy_module.listeners(2, ("wiki.corp",))] == [9225, 9226]

    def test_each_reads_everything_by_its_exit_and_nothing_private(self, proxy_module):
        found = {port: (grants, route) for port, grants, route in proxy_module.listeners(2, ("wiki.corp",))}
        assert sorted(found) == [9225, 9226, 9400, 9401, 9402, 9432, 9433, 9434]
        for port in (9225, 9226):
            assert found[port] == (("wiki.corp",), proxy_module.vpn_route())
        for port, name in ((9400, "default"), (9401, "warsaw"), (9434, "malmo")):
            grants, route = found[port]
            assert grants == ()
            # A host read directly, and one with an exit of its own, too.
            for host in ("bank.example", "news.example", "other.example"):
                assert route.way(host, True).exit == name

    def test_the_vpns_own_exit_while_it_is_suspended(self, proxy_module, monkeypatch, tmp_path):
        host = StateFile(tmp_path / "state.json")
        host.write()
        monkeypatch.setattr(sys.modules["lib.istota_vpn_route"], "STATE_FILE", str(host.path))
        route = dict((port, route) for port, _, route in proxy_module.listeners(1, ()))
        assert route[9225].way("other.example", True) is None
        assert route[9400].way("other.example", True) == sys.modules["lib.istota_vpn_route"].Way("default", ())

    def test_the_relay_a_page_used(self, run_proxy, proxy_module, monkeypatch, upstream, vpn):
        stub, route = vpn(upstream.port, first=DEAD)
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        after = time.monotonic()
        assert self._used(proxy_module, monkeypatch, port) == self.SECOND
        assert self._used(proxy_module, monkeypatch, port, "other.example") is None
        assert self._used(proxy_module, monkeypatch, port, since=after) is None

    def test_no_relay_for_the_default_exit_or_a_failure(self, run_proxy, proxy_module, monkeypatch, upstream, vpn):
        stub, route = vpn(upstream.port, first=DEAD, second=DEAD, hosts=("plain.example",))
        port, _ = run_proxy({"news.example": [PUBLIC], "plain.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("plain.example:443")).startswith(b"HTTP/1.1 200")
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 502")
        assert self._used(proxy_module, monkeypatch, port, "plain.example") is None
        assert self._used(proxy_module, monkeypatch, port) is None

    def test_the_relays_kept_are_bounded(self, run_proxy, proxy_module, monkeypatch, vpn):
        monkeypatch.setattr(proxy_module, "RELAYS_KEPT", 2)
        with socket.create_server(("127.0.0.1", 0)) as far:
            stub, route = vpn(far.getsockname()[1], host_exits=(("*", "warsaw"),))
            names = ("a.example", "b.example", "c.example")
            port, _ = run_proxy({name: [PUBLIC] for name in names}, vpn=route, relays=stub)
            for name in names:
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(_connect_request(f"{name}:443"))
                    assert sock.recv(4096).startswith(b"HTTP/1.1 200")
        assert [self._used(proxy_module, monkeypatch, port, name) for name in names] == [None, self.FIRST, self.FIRST]

    @pytest.mark.parametrize("owned_only,relays,used", [
        (False, [[FIRST, "Poland", "Warsaw", False], [SECOND, "Poland", "Warsaw", True]], SECOND),
        (True, [[FIRST, "Poland", "Warsaw", True], [SECOND, "Poland", "Warsaw", False]], None),
        (False, [[FIRST, "Poland", "Warsaw", True]], None),
        (False, [], None),
    ], ids=["there", "rented", "gone from the list", "no usable list"])
    def test_the_relay_of_an_exit_that_is_a_place(
        self, run_proxy, proxy_module, monkeypatch, upstream, vpn, tmp_path, owned_only, relays, used,
    ):
        """Asked of the list as it is by then, which may have lost the relay."""
        published = RelaysFile(tmp_path / "relays.json").used_by(
            monkeypatch, sys.modules["lib.istota_vpn_route"])
        published.write(relays)
        monkeypatch.setenv("VPN_EXITS", json.dumps({
            "exits": {"warsaw": {"country": "Poland", "city": "Warsaw"}}, "hosts": {}, "owned_only": owned_only}))
        stub, route = vpn(upstream.port, first=DEAD)
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        assert _ask(port, _connect_request("news.example:443")).startswith(b"HTTP/1.1 200")
        assert self._used(proxy_module, monkeypatch, port) == used

    @pytest.mark.parametrize("target", [
        "/relay-used?host=news.example&port=443&since=0",
        "http://127.0.0.1:9401/relay-used?host=news.example&port=443&since=0",
    ])
    def test_a_page_cannot_ask_for_it(self, run_proxy, upstream, vpn, target):
        stub, route = vpn(upstream.port)
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        _ask(port, _connect_request("news.example:443"))
        reply = _ask(port, f"GET {target} HTTP/1.1\r\nX-Istota-Refused: guessed\r\n\r\n".encode())
        assert reply.startswith((b"HTTP/1.1 400", b"HTTP/1.1 403"))
        assert b"waw" not in reply

    def test_why_an_exit_could_not_read_a_page_is_asked_of_its_own_listener(
        self, run_proxy, proxy_module, monkeypatch, vpn,
    ):
        stub, route = vpn(first=DEAD, second=DEAD)
        port, _ = run_proxy({"news.example": [PUBLIC]}, vpn=route, relays=stub)
        _ask(port, _connect_request("news.example:443"))
        monkeypatch.setattr(proxy_module, "EXIT_PORT", port - 1)
        assert proxy_module.failure_cause(0, "news.example", 443, 0.0, "warsaw") == "vpn_exit_unavailable"
        assert proxy_module.failure_cause(0, "news.example", 443, 0.0, "gone") is None


class TestThePdfReaderTakesTheSameGrant:
    def test_a_listed_name_on_loopback_is_refused(self, proxy_module, monkeypatch):
        import pdf_text

        with pytest.raises(pdf_text._Refused):
            pdf_text._target(
                "http://odd.corp/a.pdf", resolve=lambda host, port: ["127.0.0.1"],
                private_hosts=["odd.corp"], deny_address=proxy_module.is_loopback,
            )

    def test_a_listed_name_on_a_private_address_is_allowed(self, proxy_module):
        import pdf_text

        target = pdf_text._target(
            "http://wiki.corp/a.pdf", resolve=lambda host, port: ["10.0.0.5"],
            private_hosts=["wiki.corp"], deny_address=proxy_module.is_loopback,
        )
        assert target[3] == ["10.0.0.5"]


class TestConfiguration:
    def test_private_hosts_from_the_environment(self, proxy_module):
        assert proxy_module.hosts_from(" wiki.corp, Git.Corp ,,") == ["wiki.corp", "Git.Corp"]
        assert proxy_module.hosts_from("") == []

    def test_the_vpns_hosts_from_the_environment(self, proxy_module, monkeypatch):
        monkeypatch.setenv("VPN_HOSTS", "listed.example,example.org")
        assert proxy_module.vpn_route() == proxy_module.VpnRoute(("listed.example", "example.org"))
        assert proxy_module.vpn_route().proxy == ("vpn", 8888)
        monkeypatch.setenv("VPN_HOSTS", "*,!bank.example")
        assert proxy_module.vpn_route().way("example.com", True) is not None
        assert proxy_module.vpn_route().way("www.bank.example", True) is None
        monkeypatch.setenv("VPN_HOSTS", "")
        assert proxy_module.vpn_route().hosts == ()

    def test_the_vpns_exits_from_the_environment(self, proxy_module, monkeypatch):
        monkeypatch.setenv("VPN_HOSTS", "listed.example")
        monkeypatch.setenv("VPN_EXITS", json.dumps(
            {"exits": {"warsaw": ["pl-waw-wg-101", "pl-waw-wg-102"], "empty": []},
             "hosts": {"pl": "warsaw", "news.example": ""}}))
        assert proxy_module.vpn_route() == proxy_module.VpnRoute(
            ("listed.example",),
            exits=(("warsaw", ("pl-waw-wg-101", "pl-waw-wg-102")), ("empty", ())),
            host_exits=(("pl", "warsaw"), ("news.example", "")),
        )

    @pytest.mark.parametrize("more,owned_only", [({}, False), ({"owned_only": False}, False), ({"owned_only": True}, True)])
    def test_an_exit_that_is_a_place(self, proxy_module, monkeypatch, more, owned_only):
        monkeypatch.setenv("VPN_HOSTS", "listed.example")
        monkeypatch.setenv("VPN_EXITS", json.dumps(
            {"exits": {"malmo": {"country": "Sweden", "city": "Malmö"}, "warsaw": []}, "hosts": {}, **more}))
        place = sys.modules["lib.istota_vpn_route"].Place("Sweden", "Malmö")
        assert proxy_module.vpn_route() == proxy_module.VpnRoute(
            ("listed.example",), exits=(("malmo", place), ("warsaw", ())), owned_only=owned_only)

    @pytest.mark.parametrize("value", [None, "", " "])
    def test_no_exits(self, proxy_module, monkeypatch, value):
        monkeypatch.setenv("VPN_HOSTS", "listed.example")
        if value is None:
            monkeypatch.delenv("VPN_EXITS", raising=False)
        else:
            monkeypatch.setenv("VPN_EXITS", value)
        assert proxy_module.vpn_route() == proxy_module.VpnRoute(("listed.example",))

    @pytest.mark.parametrize("value", [
        '{"exits": {"warsaw": ["pl-waw-wg-101"]}, "hosts": {"secret.example": "war',
        "[]", "null", '"text"', "{}", "[" * 100_000,
        '{"exits": {}}', '{"exits": [], "hosts": {}}', '{"exits": {}, "hosts": ["secret.example"]}',
        '{"exits": {"warsaw": "pl-waw-wg-101"}, "hosts": {}}', '{"exits": {"warsaw": [7]}, "hosts": {}}',
        '{"exits": {}, "hosts": {"secret.example": null}}',
        '{"exits": {"warsaw": {"country": "Poland"}}, "hosts": {}}',
        '{"exits": {"warsaw": ["pl-waw-wg-101"]}, "hosts": {}, "owned_only": 1}',
        '{"exits": {"warsaw": ["pl-waw-wg-101"]}, "hosts": {}, "owned_only": null}',
    ], ids=["cut off", "a list", "null", "text", "empty", "too deep", "no hosts", "exits a list", "hosts a list",
            "relays as text", "a relay as a number", "no exit's name", "half a place", "owned_only a number", "owned_only null"])
    def test_exits_it_cannot_read_fail_every_host(
        self, proxy_module, monkeypatch, tmp_path, caplog, value,
    ):
        """Without them a host's own exit is not known, and the default one may be wrong."""
        host = StateFile(tmp_path / "state.json")
        host.write()
        monkeypatch.setattr(sys.modules["lib.istota_vpn_route"], "STATE_FILE", str(host.path))
        monkeypatch.setenv("VPN_HOSTS", "listed.example,!bank.example")
        monkeypatch.setenv("VPN_EXITS", value)
        route = proxy_module.vpn_route()
        for name in ("listed.example", "bank.example", "other.example"):
            way = route.way(name, True)
            assert way.exit != "default" and way.relays == ()
        assert "VPN_EXITS" in caplog.text
        assert "secret.example" not in caplog.text and "waw" not in caplog.text

    def test_a_proxy_with_exits_it_cannot_read_connects_nowhere(
        self, proxy_module, run_proxy, monkeypatch,
    ):
        monkeypatch.setenv("BROWSER_REFUSAL_MARK", "per-start-mark")
        monkeypatch.setenv("VPN_HOSTS", "")
        monkeypatch.setenv("VPN_EXITS", "{")
        port, connected = run_proxy({"other.example": [PUBLIC]}, vpn=proxy_module.vpn_route())
        assert _ask(port, _connect_request("other.example:443")).startswith(b"HTTP/1.1 502")
        assert TestWhyItCouldNotConnect._cause(
            proxy_module, monkeypatch, port, "other.example", 443) == "vpn_exit_unavailable"
        assert connected == []

    def test_chrome_flags_leave_nothing_outside_the_proxy(self, proxy_module):
        flags = proxy_module.chrome_args()
        assert f"--proxy-server=http://127.0.0.1:{proxy_module.PROXY_PORT}" in flags
        # Each instance has its own port, so its failures are its own.
        assert f"--proxy-server=http://127.0.0.1:{proxy_module.PROXY_PORT + 1}" in proxy_module.chrome_args(1)
        # Chrome sends loopback direct unless told otherwise, and that is the API.
        assert "--proxy-bypass-list=<-loopback>" in flags
