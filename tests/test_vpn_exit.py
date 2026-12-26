"""Reading the address web reads leave from, over a real TLS server and a stub proxy."""

from __future__ import annotations

import dataclasses
import json
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from istota.sandbox import net_guard, vpn_exit, vpn_route
from istota.sandbox.vpn_exit import Exit, Reading, parse_answer, read_exit
from testbed import certs
from tests.support.connect_proxy import UNAVAILABLE, ConnectProxy
from tests.support.vpn_proxies import DEAD, REFUSED_SITE, SILENT_SITE, WORKS, VpnProxies, forget_relays
from tests.support.vpn_relays import RelaysFile
from tests.support.vpn_state import StateFile

PUBLIC = "93.184.216.34"
ANSWER = {
    "ip": "198.51.100.7", "city": "Warsaw", "country": "Poland", "organization": "Example Hosting",
    "mullvad_exit_ip": True, "mullvad_exit_ip_hostname": "pl-waw-wg-101",
}
WARSAW = Exit("198.51.100.7", "Warsaw", "Poland", "Example Hosting", "pl-waw-wg-101")


@pytest.fixture
def service(tmp_path, monkeypatch):
    """The answering service, reached only through a proxy: its public address is not."""
    crt, key = certs.generate_self_signed(tmp_path / "cert", sans=(vpn_exit.EXIT_HOST,))

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(self.server.status)
            self.end_headers()
            self.wfile.write(self.server.body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.handle_error = lambda *args: None
    server.status, server.body = 200, json.dumps(ANSWER).encode()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(crt, key)
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    server.port = server.server_address[1]
    server.crt = crt
    threading.Thread(target=server.serve_forever, daemon=True).start()
    trust = ssl.create_default_context(cafile=str(crt))
    monkeypatch.setattr(httpx, "create_ssl_context", lambda **kw: trust)
    monkeypatch.setattr(net_guard, "resolve_host", lambda host, port: ["2606:2800:220:1::1", PUBLIC])
    monkeypatch.setattr(vpn_exit, "TIMEOUT_SECONDS", 2.0)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy():
    running = []

    def start(*args, **options):
        running.append(ConnectProxy(*args, **options))
        return running[-1]

    yield start
    for stub in running:
        stub.close()


def test_the_exit_is_read_through_the_proxy_over_ipv4(service, proxy):
    stub = proxy(service.port)
    assert read_exit(stub.address) == Reading(WARSAW)
    # The first is the look at whether the proxy is there, which asks for nothing.
    assert stub.asked == [f"{PUBLIC}:443"]


def test_a_suspended_vpn_is_still_asked_about_itself(service, proxy, monkeypatch, tmp_path):
    """Read directly, the server's own address would be called the exit."""
    host = StateFile(tmp_path / "state.json")
    host.write()
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(host.path))
    assert vpn_route.VpnRoute((vpn_exit.EXIT_HOST,)).way(vpn_exit.EXIT_HOST, True) is None
    stub = proxy(service.port)
    assert read_exit(stub.address) == Reading(WARSAW)
    assert stub.asked == [f"{PUBLIC}:443"]


def test_no_proxy_there():
    with socket.create_server(("127.0.0.1", 0)) as free:
        address = free.getsockname()[:2]
    assert read_exit(address) == Reading(None, "unreachable")


@pytest.mark.parametrize("reply", [UNAVAILABLE, None])
def test_a_proxy_that_opens_no_tunnel(service, proxy, reply):
    assert read_exit(proxy(service.port, reply=reply).address) == Reading(None, "no_tunnel")


@pytest.mark.parametrize("status,body", [(503, b"{}"), (200, b"<html>"), (200, b'{"ip": "nowhere"}')])
def test_a_service_that_answers_badly_is_not_a_dead_tunnel(service, proxy, status, body):
    service.status, service.body = status, body
    assert read_exit(proxy(service.port).address) == Reading(None, "no_answer")


def test_a_tunnel_whose_far_end_speaks_no_tls_is_not_a_dead_one(service, proxy):
    """httpx says ConnectError for this as it does for a refused tunnel."""
    with socket.create_server(("127.0.0.1", 0)) as mute:
        threading.Thread(target=lambda: mute.accept()[0].close(), daemon=True).start()
        assert read_exit(proxy(mute.getsockname()[1]).address) == Reading(None, "no_answer")


def test_an_endless_answer_is_cut_off(service, proxy):
    service.body = b" " * (vpn_exit._MAX_BYTES + 1) + json.dumps(ANSWER).encode()
    assert read_exit(proxy(service.port).address) == Reading(None, "no_answer")


@pytest.mark.parametrize("addresses", [[], ["2606:2800:220:1::1"], ["10.0.0.1"]])
def test_a_name_with_no_public_ipv4_address(service, proxy, monkeypatch, addresses):
    monkeypatch.setattr(net_guard, "resolve_host", lambda host, port: addresses)
    assert read_exit(proxy(service.port).address) == Reading(None, "not_asked")


def test_a_direct_read_goes_to_the_ipv4_address(service, monkeypatch):
    asked = []

    def refuse(address, *args, **kwargs):
        asked.append(address[0])
        raise ConnectionRefusedError

    monkeypatch.setattr(socket, "create_connection", refuse)
    assert read_exit().exit is None
    assert asked == [PUBLIC]


@pytest.mark.parametrize("change,expected", [
    ({}, WARSAW),
    ({"city": "War\x1b[2J\nsaw\u202e"}, Exit("198.51.100.7", "War [2J saw", *("Poland", "Example Hosting", "pl-waw-wg-101"))),
    ({"country": "P" * 5000}, Exit("198.51.100.7", "Warsaw", "P" * 80, "Example Hosting", "pl-waw-wg-101")),
    ({"mullvad_exit_ip_hostname": "x; rm"}, Exit("198.51.100.7", "Warsaw", "Poland", "Example Hosting")),
    ({"city": None, "country": 7, "organization": ["x"], "mullvad_exit_ip_hostname": None}, Exit("198.51.100.7")),
])
def test_the_answer_is_somebody_elses_text(change, expected):
    assert parse_answer(json.dumps({**ANSWER, **change}).encode()) == expected


@pytest.mark.parametrize("body", [b"", b"[]", b"null", b'"x"', b"{}", b"[" * 100_000, b"\xff\xfe", b'{"ip": {}}'])
def test_an_answer_with_no_address_is_none(body):
    assert parse_answer(body) is None


def test_what_istota_stack_reads(monkeypatch, capsys):
    monkeypatch.setattr(vpn_exit, "read_exit", lambda proxy: Reading(WARSAW))
    assert vpn_exit.main() == 0
    assert capsys.readouterr().out == (
        "address=198.51.100.7\nexit=198.51.100.7, Warsaw, Poland, Example Hosting, relay pl-waw-wg-101\n")
    monkeypatch.setattr(vpn_exit, "read_exit", lambda proxy: Reading(None, "no_tunnel"))
    assert vpn_exit.main() == 1
    assert capsys.readouterr().out.startswith("reason=")


@pytest.mark.parametrize("through,direct,verdict", [
    (Reading(WARSAW), Reading(WARSAW), "up"),
    (Reading(None, "unreachable"), Reading(WARSAW), "down"),
    (Reading(None, "no_tunnel"), Reading(WARSAW), "down"),
    (Reading(None, "no_tunnel"), Reading(None, "no_answer"), "unknown"),
    (Reading(None, "unreachable"), Reading(None, "not_asked"), "unknown"),
    (Reading(None, "no_answer"), Reading(WARSAW), "unknown"),
    (Reading(None, "not_asked"), Reading(WARSAW), "unknown"),
])
def test_the_verdict_for_the_watch(monkeypatch, capsys, through, direct, verdict):
    monkeypatch.setattr(vpn_exit, "read_exit", lambda proxy=None: direct if proxy is None else through)
    assert vpn_exit.main(["--watch"]) == 0
    assert capsys.readouterr().out == f"verdict={verdict}\n"


def test_the_verdict_during_a_suspension_is_the_proxys(service, proxy, monkeypatch, tmp_path):
    host = StateFile(tmp_path / "state.json")
    host.write()
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(host.path))
    stub = proxy(service.port)
    monkeypatch.setattr(vpn_exit, "VpnRoute", lambda *args, **kw: vpn_route.VpnRoute(
        *(args or ((),)), **({"proxy": stub.address} if not args else kw)))
    assert vpn_exit.watch_verdict() == "up"


class TestANamedExit:
    """`read_exit` by a route of `through_exit`: both hops are real sockets."""

    RELAYS = ("pl-waw-wg-101", "pl-waw-wg-102")

    @pytest.fixture
    def exits(self, service, monkeypatch):
        """``exits(does)`` is a route to an exit whose relays do that, and its stub."""
        forget_relays(monkeypatch)
        monkeypatch.setattr(vpn_exit, "TIMEOUT_SECONDS", 1.0)
        # A relay's proxy calls itself by its own name.
        service.body = json.dumps({**ANSWER, "mullvad_exit_ip_hostname": "pl-waw-wg-socks5-101"}).encode()
        running = []

        def start(*does, names=None):
            stub = VpnProxies(service.port, dict(zip(self.RELAYS, does)))
            running.append(stub)

            def resolve(host, port):
                if host == vpn_exit.EXIT_HOST:
                    return [PUBLIC]
                return stub.resolve(host, port) if names is None else names(host)

            monkeypatch.setattr(net_guard, "resolve_host", resolve)
            route = vpn_route.VpnRoute(
                (vpn_route.DIRECT_MARK + vpn_exit.EXIT_HOST,), stub.address,
                exits=(("warsaw", self.RELAYS[:len(does)]),),
            )
            return vpn_route.through_exit(route, "warsaw"), stub

        yield start
        for stub in running:
            stub.close()

    def test_the_relay_is_named_as_the_settings_name_it(self, exits):
        route, stub = exits(WORKS, WORKS)
        assert read_exit(route=route) == Reading(WARSAW)
        assert stub.asked == [stub.relay_target("pl-waw-wg-101")]
        assert stub.sites == [("pl-waw-wg-101", f"{PUBLIC}:443")]

    def test_the_next_relay_is_asked_after_a_dead_one(self, exits):
        route, stub = exits(DEAD, WORKS)
        assert read_exit(route=route).exit is not None
        assert [relay for relay, _site in stub.sites] == ["pl-waw-wg-102"]

    def test_no_relay_answers(self, exits):
        route, _stub = exits(DEAD, DEAD)
        assert read_exit(route=route) == Reading(None, "no_relay")

    @pytest.mark.parametrize("found", [[], ["93.184.216.35"], ["127.0.0.1"]])
    def test_no_relay_has_an_address(self, exits, found):
        route, stub = exits(WORKS, WORKS, names=lambda host: found)
        assert read_exit(route=route) == Reading(None, "relays_not_found")
        assert stub.asked == []

    def test_an_exit_that_is_a_place(self, exits, monkeypatch, tmp_path):
        published = RelaysFile(tmp_path / "relays.json").used_by(monkeypatch, vpn_route)
        by_relays, stub = exits(WORKS, WORKS, names=lambda host: [])
        route = dataclasses.replace(by_relays, exits=(("warsaw", vpn_route.Place("Poland", "Warsaw")),))
        published.write([[relay, "Poland", "Warsaw", True] for relay in self.RELAYS])
        assert read_exit(route=route) == Reading(None, "relays_not_found")
        published.remove()
        assert read_exit(route=route) == Reading(None, "no_relay")
        assert stub.asked == []

    def test_one_address_is_enough_to_clear_the_resolver(self, exits):
        first = vpn_route.relay_proxy_host(self.RELAYS[0])
        route, _stub = exits(DEAD, DEAD, names=lambda host: ["10.124.0.1"] if host == first else [])
        assert read_exit(route=route) == Reading(None, "no_relay")
        # And from the addresses kept, without a lookup that says so again.
        assert read_exit(route=route) == Reading(None, "no_relay")

    @pytest.mark.parametrize("does", [REFUSED_SITE, SILENT_SITE])
    def test_a_relay_that_does_not_reach_the_service(self, exits, does):
        route, stub = exits(does, WORKS)
        assert read_exit(route=route) == Reading(None, "no_tunnel")
        assert [relay for relay, _site in stub.sites] == ["pl-waw-wg-101"]

    def test_a_service_that_answers_badly_through_a_relay(self, exits, service):
        """The trace says the connection was open, which is httpcore's word for it."""
        service.status = 503
        route, _stub = exits(WORKS)
        assert read_exit(route=route) == Reading(None, "no_answer")

    def test_no_proxy_there(self, exits):
        with socket.create_server(("127.0.0.1", 0)) as free:
            address = free.getsockname()[:2]
        route = vpn_route.through_exit(vpn_route.VpnRoute((), address, exits=(("a", self.RELAYS),)), "a")
        assert read_exit(route=route) == Reading(None, "unreachable")


class TestReadingSeveralAtOnce:
    def _reads(self, monkeypatch, read):
        monkeypatch.setattr(vpn_exit, "read_exit", lambda *, route: read(route))

    def test_they_run_at_the_same_time(self, monkeypatch):
        together = threading.Barrier(17, timeout=5)

        def read(route):
            together.wait()
            return Reading(Exit(route or "direct"))

        self._reads(monkeypatch, read)
        routes = {"": None, **{f"e{n}": f"r{n}" for n in range(16)}}
        readings = vpn_exit.read_at_once(routes)
        assert list(readings) == list(routes)
        assert readings[""].exit.address == "direct" and readings["e15"].exit.address == "r15"

    def test_one_that_never_ends_is_left_behind(self, monkeypatch):
        """As a resolver that blocks, which no socket timeout ends."""
        monkeypatch.setattr(vpn_exit, "DEADLINE_SECONDS", 0.3)
        never = threading.Event()
        self._reads(monkeypatch, lambda route: Reading(WARSAW) if route else never.wait())
        started = time.monotonic()
        readings = vpn_exit.read_at_once({"slow": None, "stuck": None, "good": "route"})
        assert time.monotonic() - started < 2
        never.set()
        assert readings == {
            "slow": Reading(None, "too_slow"), "stuck": Reading(None, "too_slow"), "good": Reading(WARSAW),
        }

    def test_a_defect_is_raised_and_not_called_slow(self, monkeypatch):
        self._reads(monkeypatch, lambda route: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            vpn_exit.read_at_once({"a": None})

    def test_nothing_to_read(self):
        assert vpn_exit.read_at_once({}) == {}
