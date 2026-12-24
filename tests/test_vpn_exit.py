"""Reading the address web reads leave from, over a real TLS server and a stub proxy."""

from __future__ import annotations

import json
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from istota.sandbox import net_guard, vpn_exit, vpn_route
from istota.sandbox.vpn_exit import Exit, Reading, parse_answer, read_exit
from testbed import certs
from tests.support.connect_proxy import UNAVAILABLE, ConnectProxy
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
    assert vpn_route.VpnRoute((vpn_exit.EXIT_HOST,)).applies(vpn_exit.EXIT_HOST, True) is False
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
