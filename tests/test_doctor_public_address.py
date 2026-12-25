"""`web.public_address`: what a visitor to `[site] public_hostname` gets.

`istota-stack public-address status` reads the `code` of this result, so each
answer the check tells apart is asserted by its code. The fetch itself is run
against a real local server.
"""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from istota import doctor, scheduler
from istota.config import Config, SiteConfig
from istota.sandbox import net_guard

NAME = "web.public_address"
PUBLIC = "istota.example.com"
CONFIGURED = json.dumps({"phase": "configured"}).encode()
CLOUDFLARE = {"Server": "cloudflare", "CF-RAY": "8f0-AMS"}


def _config(public=PUBLIC, tunnel="cloudflare"):
    return Config(site=SiteConfig(hostname="localhost:8181", public_hostname=public, tunnel=tunnel))


@pytest.fixture
def answer(monkeypatch):
    """Run the check against one answer, a status, headers and body, or an exception."""
    def run(status=200, headers=None, body=b"", *, exc=None, tunnel="cloudflare", leads_to=("104.16.0.1",)):
        asked = []
        monkeypatch.setattr(net_guard, "resolve_host", lambda host, port: list(leads_to))

        def fetch(url):
            asked.append(url)
            if exc is not None:
                raise exc
            return status, body, headers or {}

        monkeypatch.setattr(doctor, "_fetch_public_state", fetch)
        result = doctor.check_public_address(_config(tunnel=tunnel), True)
        assert asked == [f"https://{PUBLIC}/istota/api/setup/state"]
        return result
    return run


def test_it_is_a_registered_deployment_check():
    assert dict(doctor.CHECKS)[NAME] is doctor.check_public_address
    assert doctor.CHECK_SCOPES[NAME] == doctor.DEPLOYMENT


def test_the_boot_run_leaves_it_to_the_first_sweep():
    """nginx and the tunnel wait for the web app, which waits for the daemon."""
    assert NAME in scheduler.STARTUP_SKIPPED_CHECKS


def test_no_public_name_skips():
    result = doctor.check_public_address(_config(public=""), True)
    assert (result.name, result.status, result.code) == (NAME, doctor.SKIP, "")


def test_without_a_probe_nothing_is_fetched(monkeypatch):
    def refuse(url):
        raise AssertionError("probe=False opened a socket")

    monkeypatch.setattr(doctor, "_fetch_public_state", refuse)
    result = doctor.check_public_address(_config(), False)
    assert (result.status, result.code) == (doctor.OK, "not_checked")


def test_istotas_own_answer_is_ok(answer):
    result = answer(200, CLOUDFLARE, CONFIGURED)
    assert (result.status, result.code) == (doctor.OK, "")
    assert f"https://{PUBLIC}" in result.detail


@pytest.mark.parametrize("named, code", [(True, ""), (False, "host_rewritten"), (None, "")])
def test_an_answer_at_another_name_is_a_rewritten_host(answer, named, code):
    """An install without local codes answers at every name it has. None is a web app from before the field."""
    document = {"phase": "configured"} if named is None else {"phase": "configured", "public_name": named}
    result = answer(200, CLOUDFLARE, json.dumps(document).encode())
    assert (result.status, result.code) == (doctor.OK if not code else doctor.FAIL, code)


@pytest.mark.parametrize("visitor, code", [("known", ""), ("unknown", "visitor_hidden"), ("claimed", "visitor_hidden")])
def test_a_front_that_does_not_say_who_visits_is_a_warning(answer, visitor, code):
    body = json.dumps({"phase": "configured", "public_name": True, "visitor": visitor}).encode()
    result = answer(200, {}, body, tunnel="")
    assert (result.status, result.code) == (doctor.WARN if code else doctor.OK, code)
    assert ("X-Forwarded-For" in result.remedy) is bool(code)


@pytest.mark.parametrize("status, headers, body, code, level", [
    # Cloudflare has the name and no connected tunnel for it.
    (530, CLOUDFLARE, b"error code: 1033", "tunnel_down", doctor.WARN),
    (530, CLOUDFLARE, b"", "tunnel_down", doctor.WARN),
    (502, CLOUDFLARE, b"error code: 502", "service_unreachable", doctor.FAIL),
    (521, CLOUDFLARE, b"", "service_unreachable", doctor.FAIL),
    (526, CLOUDFLARE, b"", "service_unreachable", doctor.FAIL),
    (502, {}, b"", "service_unreachable", doctor.FAIL),
    (504, {}, b"", "service_unreachable", doctor.FAIL),
    # The stack's own nginx, while the web app restarts.
    (503, {**CLOUDFLARE, "X-Istota-Upstream": "unavailable"}, b"<html>", "starting", doctor.WARN),
    (302, {**CLOUDFLARE, "Location": "https://team.cloudflareaccess.com/cdn-cgi/access/login/x"}, b"",
     "access", doctor.FAIL),
    (403, CLOUDFLARE, b"error code: 1010", "blocked", doctor.FAIL),
    (403, CLOUDFLARE, b"<html>Attention Required!", "blocked", doctor.FAIL),
    (421, CLOUDFLARE, b"", "host_rewritten", doctor.FAIL),
    (421, {}, b"", "host_rewritten", doctor.FAIL),
    # The web app's own refusals, which Cloudflare passes on under its headers.
    (403, CLOUDFLARE, b"Unknown host", "host_rewritten", doctor.FAIL),
    (403, CLOUDFLARE, b"The proxy in front must pass the Host header on unchanged", "host_rewritten", doctor.FAIL),
    (301, {"Location": "https://www.example.com/"}, b"", "redirected", doctor.FAIL),
    (302, {}, b"", "redirected", doctor.FAIL),
    (302, {"Location": "https://cloudflareaccess.com.evil.example/"}, b"", "redirected", doctor.FAIL),
    (302, {"Location": "https://[broken"}, b"", "redirected", doctor.FAIL),
    (404, CLOUDFLARE, b"", "not_istota", doctor.FAIL),
    (403, {}, b"nope", "not_istota", doctor.FAIL),
    (530, {}, b"", "not_istota", doctor.FAIL),
    (503, {}, b"", "not_istota", doctor.FAIL),
    (200, {}, b"<html>parked</html>", "not_istota", doctor.FAIL),
    (200, {}, b"[1]", "not_istota", doctor.FAIL),
    (200, {}, b'{"phase": "locked"}', "not_istota", doctor.FAIL),
    (200, {}, b"\xff\xfe", "not_istota", doctor.FAIL),
    (200, {}, b"[" * 60000, "not_istota", doctor.FAIL),
])
def test_each_answer_has_its_code(answer, status, headers, body, code, level):
    result = answer(status, headers, body)
    assert (result.code, result.status) == (code, level)
    assert result.detail and result.remedy


def _chained(cause):
    error = urllib.error.URLError(cause)
    error.__context__ = cause
    return error


@pytest.mark.parametrize("exc, code, level", [
    (_chained(socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided")), "no_dns", doctor.FAIL),
    # The resolver did not answer: this machine is offline, or DNS is down.
    (_chained(socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")), "dns_failed", doctor.WARN),
    (_chained(ConnectionRefusedError(61, "Connection refused")), "refused", doctor.WARN),
    (_chained(TimeoutError("timed out")), "timed_out", doctor.WARN),
    (_chained(OSError(65, "No route to host")), "unreachable", doctor.WARN),
    (RuntimeError("anything"), "unreachable", doctor.WARN),
])
def test_each_failure_to_connect_has_its_code(answer, exc, code, level):
    result = answer(exc=exc)
    assert (result.code, result.status) == (code, level)
    assert result.remedy and "Errno" not in result.detail


def test_a_silence_behind_the_tunnel_is_not_blamed_on_it(answer):
    slow = _chained(TimeoutError("timed out"))
    assert "tunnel" not in answer(exc=slow, tunnel="cloudflare").remedy
    assert "proxy" in answer(exc=slow, tunnel="").remedy


REFUSED_CERTIFICATE = _chained(ssl.SSLError(1, "[SSL: TLSV1_UNRECOGNIZED_NAME] tlsv1 unrecognized name"))


class TestANameThatLeadsSomewhereElseHere:
    """A home router or a company's DNS may answer the name with an address of its own."""

    LAN = ("2606:4700::1", "192.168.1.10")

    @pytest.mark.parametrize("tunnel", ["cloudflare", ""])
    @pytest.mark.parametrize("exc", [REFUSED_CERTIFICATE, _chained(ConnectionRefusedError(61, "refused")),
                                     _chained(TimeoutError("timed out"))])
    def test_a_failure_to_connect_there_says_so(self, answer, exc, tunnel):
        result = answer(exc=exc, tunnel=tunnel, leads_to=self.LAN)
        assert (result.code, result.status) == ("private_address", doctor.WARN)
        assert "192.168.1.10" in result.detail and "ertificate" not in result.remedy

    def test_so_does_another_servers_page_there(self, answer):
        assert answer(404, body=b"nginx", leads_to=self.LAN).code == "private_address"

    def test_cloudflares_own_answer_stands(self, answer):
        assert answer(530, CLOUDFLARE, b"error code: 1033", leads_to=self.LAN).code == "tunnel_down"

    def test_what_a_front_of_ones_own_on_the_network_answers_stands(self, answer):
        assert answer(502, tunnel="", leads_to=self.LAN).code == "service_unreachable"

    def test_an_answer_from_this_install_stands(self, answer):
        assert answer(503, {"X-Istota-Upstream": "unavailable"}, leads_to=self.LAN).code == "starting"
        assert answer(200, body=CONFIGURED, leads_to=self.LAN).status == doctor.OK

    def test_a_public_name_keeps_its_own_finding(self, answer):
        assert answer(exc=REFUSED_CERTIFICATE).code == "tls_failed"


def test_a_tls_failure_says_what_cloudflares_free_certificate_covers(answer):
    import ssl

    result = answer(exc=_chained(ssl.SSLError("tlsv1 alert handshake failure")))
    assert (result.code, result.status) == ("tls_failed", doctor.FAIL)
    assert "one level" in result.remedy
    assert "one level" not in answer(exc=_chained(ssl.SSLError("x")), tunnel="").remedy


def test_the_remedy_names_the_service_this_front_reaches(answer):
    assert "http://istota:8080" in answer(502, CLOUDFLARE).remedy
    own = answer(502, CLOUDFLARE, tunnel="").remedy
    assert "http://127.0.0.1:8181" in own and "istota:8080" not in own


def test_a_portless_local_name_is_served_on_the_default_port():
    config = Config(site=SiteConfig(hostname="localhost", public_hostname=PUBLIC))
    assert doctor.own_front_service(config) == "http://127.0.0.1:8080"


def test_an_answer_puts_none_of_its_own_words_in_the_result(answer):
    """The detail reaches the boot log and the admin page."""
    result = answer(302, {"Location": "https://x<script>.example/?token=abc"}, b"words of a stranger")
    assert not any(part in result.detail + result.remedy for part in ("script", "abc", "stranger"))


def test_the_code_is_in_the_json():
    results = [doctor.CheckResult(NAME, doctor.FAIL, "d", "r", code="no_dns"),
               doctor.CheckResult("runtime.platform", doctor.OK, "d")]
    first, second = json.loads(doctor.render_json(results, secrets=()))
    assert (first["code"], second["code"]) == ("no_dns", "")


# --- the fetch -------------------------------------------------------------------


@pytest.fixture
def server():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, dict(self.headers)))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
            elif self.path == "/large":
                self.send_response(200)
                self.end_headers()
                try:
                    self.wfile.write(b"x" * (doctor.PUBLIC_ADDRESS_MAX_BODY * 4))
                except OSError:
                    pass
            elif self.path == "/drip":
                self.send_response(200)
                self.end_headers()
                try:
                    for _ in range(200):
                        self.wfile.write(b"x")
                        self.wfile.flush()
                        time.sleep(0.05)
                except OSError:
                    pass
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(CONFIGURED)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.seen = seen
    httpd.url = f"http://127.0.0.1:{httpd.server_port}"
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def test_the_fetch_follows_no_redirect(server):
    status, _body, headers = doctor._fetch_public_state(server.url + "/redirect")
    assert (status, headers["Location"]) == (302, "/elsewhere")
    assert [path for path, _ in server.seen] == ["/redirect"]


def test_the_fetch_names_itself(server):
    """Cloudflare refuses urllib's own User-Agent on a zone's default settings."""
    doctor._fetch_public_state(server.url + "/")
    [(_, headers)] = server.seen
    assert "urllib" not in headers["User-Agent"].lower()


def test_the_body_is_bounded(server):
    _status, body, _headers = doctor._fetch_public_state(server.url + "/large")
    assert len(body) == doctor.PUBLIC_ADDRESS_MAX_BODY


def test_the_whole_fetch_is_bounded_however_slowly_it_drips(server, monkeypatch):
    monkeypatch.setattr(doctor, "PUBLIC_ADDRESS_DEADLINE", 0.3)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        doctor._fetch_public_state(server.url + "/drip")
    assert time.monotonic() - started < 3


def test_a_server_that_speaks_no_tls_is_a_tls_failure(server, monkeypatch):
    fetch = doctor._fetch_public_state
    monkeypatch.setattr(
        doctor, "_fetch_public_state", lambda _url: fetch(server.url.replace("http:", "https:") + "/"))
    assert doctor.check_public_address(_config(), True).code == "tls_failed"


def test_nothing_listening_is_refused(monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    fetch = doctor._fetch_public_state
    monkeypatch.setattr(doctor, "_fetch_public_state", lambda _url: fetch(f"https://127.0.0.1:{port}/"))
    assert doctor.check_public_address(_config(), True).code == "refused"
