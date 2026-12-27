"""One send is one request, whatever the provider answers."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import threading
from urllib.parse import parse_qsl

import httpx
import pytest

from istota.config import Config, SiteConfig, SmsConfig, TelnyxSmsConfig, TwilioSmsConfig
from istota.transport.sms.providers import _http, telnyx, twilio
from istota.transport.sms.providers._types import (
    SmsSendFailure,
    SmsSendRequest,
    SmsSendResult,
)
from tests.support.sms_provider import answer_sends

SERVICE_NUMBER = "+12025550100"
USER_NUMBER = "+12025550123"
CALLBACK = "https://assistant.example.test/webhooks/sms"
UNKNOWN = SmsSendFailure(False, None, False, "delivery outcome unknown")
REQUEST = SmsSendRequest(
    USER_NUMBER, SERVICE_NUMBER, "Zażółć 🦊 & more = 1+1", "ucs2", CALLBACK,
)


@pytest.fixture(autouse=True)
def _no_ambient_settings(monkeypatch):
    for name in (
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "TWILIO_EDGE",
        "TWILIO_REGION", "TELNYX_BASE_URL", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    ):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


def _config() -> Config:
    return Config(
        site=SiteConfig(hostname="assistant.example.test"),
        sms=SmsConfig(
            enabled=True, service_numbers=[SERVICE_NUMBER],
            default_sender_number=SERVICE_NUMBER, request_timeout_seconds=7,
            twilio=TwilioSmsConfig(
                account_sid="AC-fake", auth_token="fake-auth-token", api_key_sid="SK-fake",
                api_key_secret="fake-secret", messaging_service_sid="MG-fake",
            ),
            telnyx=TelnyxSmsConfig(
                api_key="fake-key", public_key="fake-public-key", messaging_profile_id="fake-profile",
            ),
        ),
    )


def _send(provider: str):
    module = {"twilio": twilio, "telnyx": telnyx}[provider]
    return module.build_adapter(_config()).send(REQUEST)


def test_the_twilio_request(monkeypatch):
    sent = answer_sends(monkeypatch, httpx.Response(
        201, json={"sid": "SM-fake", "status": "accepted", "num_segments": "2"}))
    assert _send("twilio") == SmsSendResult("SM-fake", "accepted", 2)

    [request] = sent
    assert request.method == "POST"
    assert str(request.url) == "https://api.twilio.com/2010-04-01/Accounts/AC-fake/Messages.json"
    assert request.headers["authorization"] == "Basic U0stZmFrZTpmYWtlLXNlY3JldA=="
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert request.headers["accept"] == "application/json"
    assert parse_qsl(request.content.decode(), strict_parsing=True) == [
        ("To", USER_NUMBER),
        ("StatusCallback", CALLBACK),
        ("From", SERVICE_NUMBER),
        ("MessagingServiceSid", "MG-fake"),
        ("Body", REQUEST.text),
    ]
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 7)


@pytest.mark.parametrize("edge, region, host", [
    ("dublin", "ie1", "api.dublin.ie1.twilio.com"),
    ("", "ie1", "api.ie1.twilio.com"),
    ("dublin", "", "api.dublin.us1.twilio.com"),
    ("", "", "api.twilio.com"),
])
def test_twilio_sends_to_the_configured_region(monkeypatch, edge, region, host):
    monkeypatch.setenv("TWILIO_EDGE", edge)
    monkeypatch.setenv("TWILIO_REGION", region)
    sent = answer_sends(monkeypatch, httpx.Response(201, json={"sid": "SM-fake", "status": "queued"}))
    assert _send("twilio") == SmsSendResult("SM-fake", "queued", None)
    assert sent[0].url.host == host


def test_the_telnyx_request(monkeypatch):
    sent = answer_sends(monkeypatch, httpx.Response(200, json={"data": {
        "id": "fake-id", "to": [{"phone_number": USER_NUMBER, "status": "queued"}], "parts": 2,
    }}))
    assert _send("telnyx") == SmsSendResult("fake-id", "queued", 2)

    [request] = sent
    assert request.method == "POST"
    assert str(request.url) == "https://api.telnyx.com/v2/messages"
    assert request.headers["authorization"] == "Bearer fake-key"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept"] == "application/json"
    assert json.loads(request.content) == {
        "to": USER_NUMBER,
        "encoding": "ucs2",
        "from": SERVICE_NUMBER,
        "messaging_profile_id": "fake-profile",
        "text": REQUEST.text,
        "type": "SMS",
        "use_profile_webhooks": False,
        "webhook_url": CALLBACK,
    }
    assert request.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 7)


REJECTIONS = [
    ("twilio", 400, {"code": 21211, "message": f"bad {USER_NUMBER}", "status": 400}, "21211"),
    ("twilio", 400, {"code": 21610, "message": "unsubscribed", "status": 400}, "21610"),
    ("twilio", 401, {"code": 20003, "message": "fake-secret"}, "20003"),
    ("twilio", 400, {"type": "t", "title": "t", "status": 400, "code": 21610}, "21610"),
    ("twilio", 429, {"message": "slow down"}, "429"),
    ("twilio", 400, {"code": None}, None),
    ("twilio", 503, "<html>unavailable</html>", "503"),
    ("twilio", 500, ["unexpected"], "500"),
    ("twilio", 307, "", "307"),
    ("telnyx", 400, {"errors": [{"code": "40300", "detail": USER_NUMBER}]}, "40300"),
    ("telnyx", 422, {"errors": [{"title": "no code"}, {"code": 40001}]}, "40001"),
    ("telnyx", 401, {"errors": [{"code": "not a public code!"}]}, None),
    ("telnyx", 429, {"message": "slow down"}, None),
    ("telnyx", 503, "<html>unavailable</html>", None),
    ("telnyx", 308, "", None),
]


@pytest.mark.parametrize("provider, status, body, code", REJECTIONS)
def test_an_error_status_is_a_rejection_with_the_providers_code(
    monkeypatch, provider, status, body, code,
):
    content = body if isinstance(body, str) else json.dumps(body)
    sent = answer_sends(monkeypatch, httpx.Response(
        status, content=content, headers={"location": "https://elsewhere.example.test/"}))
    outcome = _send(provider)
    assert outcome == SmsSendFailure(
        True, code, code in ("21610", "40300"), "provider rejected message",
    )
    assert len(sent) == 1


UNREADABLE = [
    ("twilio", ""), ("twilio", "<html>ok</html>"), ("twilio", "[]"), ("twilio", "null"),
    ("twilio", "{}"), ("twilio", '{"sid": "", "status": "queued"}'),
    ("twilio", '{"sid": "SM-fake"}'), ("twilio", '{"sid": "SM-fake", "status": "new state"}'),
    ("telnyx", ""), ("telnyx", "<html>ok</html>"), ("telnyx", "[]"), ("telnyx", "null"),
    ("telnyx", "{}"), ("telnyx", '{"data": null}'), ("telnyx", '{"data": ["fake-id"]}'),
    ("telnyx", '{"data": {"to": [{"status": "queued"}]}}'),
    ("telnyx", '{"data": {"id": "fake-id", "to": []}}'),
    ("telnyx", '{"data": {"id": "fake-id", "to": ["queued"]}}'),
    ("telnyx", '{"data": {"id": "fake-id", "to": [{"status": "queued"}, {"status": "queued"}]}}'),
    ("telnyx", '{"data": {"id": "fake-id", "to": [{"status": "new state"}]}}'),
]


@pytest.mark.parametrize("provider, body", UNREADABLE)
def test_an_unreadable_acceptance_is_an_unknown_outcome(monkeypatch, provider, body):
    sent = answer_sends(monkeypatch, httpx.Response(200, content=body))
    assert _send(provider) == UNKNOWN
    assert len(sent) == 1


@pytest.mark.parametrize("provider", ["twilio", "telnyx"])
@pytest.mark.parametrize("failure", [
    httpx.ConnectError("refused"), httpx.ConnectTimeout("fake-secret"),
    httpx.ReadTimeout("fake-key"), httpx.WriteError("broken"), httpx.ReadError("broken"),
    httpx.RemoteProtocolError("broken"), httpx.ProxyError("broken"), RuntimeError("fake-key"),
], ids=lambda failure: type(failure).__name__)
def test_a_failed_exchange_is_an_unknown_outcome_and_is_not_repeated(
    monkeypatch, provider, failure,
):
    sent = answer_sends(monkeypatch, failure)
    assert _send(provider) == UNKNOWN
    assert len(sent) == 1


@pytest.fixture
def server():
    """A provider on loopback. `server.reply` answers; `server.paths` is what came."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["content-length"]))
            self.server.paths.append(self.path)
            self.server.reply(self)

        do_GET = do_POST

        def log_message(self, *_args):
            pass

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, *_args):
            pass

    httpd = Server(("127.0.0.1", 0), Handler)
    httpd.paths = []
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()
    thread.join()


def _at(server, monkeypatch) -> None:
    monkeypatch.setenv("TELNYX_BASE_URL", f"http://127.0.0.1:{server.server_port}/v2/")


def test_a_redirect_is_not_followed(server, monkeypatch):
    def reply(handler):
        handler.send_response(307)
        handler.send_header("Location", "/elsewhere")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    server.reply = reply
    _at(server, monkeypatch)
    assert _send("telnyx") == SmsSendFailure(True, None, False, "provider rejected message")
    assert server.paths == ["/v2/messages"]


@pytest.mark.parametrize("partial", [
    b"", b"HTTP/1.1 200 OK\r\nContent-Length: 90\r\n\r\n{\"data\"",
    b"HTTP/1.1 400 Bad Request\r\nContent-Length: 90\r\n\r\n{\"errors\"",
], ids=["no answer", "cut acceptance", "cut refusal"])
def test_a_connection_broken_after_the_request_is_unknown_and_not_repeated(
    server, monkeypatch, partial,
):
    def reply(handler):
        handler.wfile.write(partial)
        handler.wfile.flush()
        handler.close_connection = True

    server.reply = reply
    _at(server, monkeypatch)
    assert _send("telnyx") == UNKNOWN
    assert server.paths == ["/v2/messages"]


def _accept(handler) -> None:
    body = json.dumps({"data": {"id": "fake-id", "to": [{"status": "queued"}]}}).encode()
    handler.send_response(200)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def test_a_send_goes_through_the_environments_proxy(server, monkeypatch):
    server.reply = _accept
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("TELNYX_BASE_URL", "http://telnyx.example.test/v2")
    assert _send("telnyx") == SmsSendResult("fake-id", "queued", None)
    assert server.paths == ["http://telnyx.example.test/v2/messages"]


@pytest.mark.parametrize("provider", ["twilio", "telnyx"])
def test_an_unusable_proxy_setting_costs_the_send_and_not_the_webhooks(monkeypatch, provider):
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9")
    assert _send(provider) == UNKNOWN


@pytest.fixture
def private_ca(server, tmp_path, monkeypatch):
    """The loopback provider behind TLS, and the files of the CA it is under."""
    from cryptography.hazmat.primitives.serialization import Encoding

    from istota.credentials.broker.ca import load_or_create_ca, server_context

    authority = load_or_create_ca(tmp_path / "ca")
    server.socket = server_context(authority, "localhost").wrap_socket(
        server.socket, server_side=True)
    monkeypatch.setenv("TELNYX_BASE_URL", f"https://localhost:{server.server_port}/v2")
    server.reply = _accept
    file = tmp_path / "private-ca.pem"
    file.write_bytes(authority.certificate.public_bytes(Encoding.PEM))
    return file


@pytest.mark.parametrize("name", ["SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"])
def test_a_ca_file_the_environment_names_is_trusted(private_ca, monkeypatch, name):
    assert _send("telnyx") == UNKNOWN
    monkeypatch.setenv(name, str(private_ca))
    assert _send("telnyx") == SmsSendResult("fake-id", "queued", None)


def test_each_directory_in_ssl_cert_dir_is_trusted(private_ca, tmp_path, monkeypatch):
    named = subprocess.run(
        ["openssl", "x509", "-subject_hash", "-noout", "-in", str(private_ca)],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (second / f"{named}.0").write_bytes(private_ca.read_bytes())
    monkeypatch.setenv("SSL_CERT_DIR", os.pathsep.join((str(first), str(second))))
    assert _send("telnyx") == SmsSendResult("fake-id", "queued", None)


def test_the_public_roots_stay_trusted_beside_a_named_file(private_ca, monkeypatch):
    public = _http.trusted_roots().cert_store_stats()["x509_ca"]
    monkeypatch.setenv("SSL_CERT_FILE", str(private_ca))
    assert _http.trusted_roots().cert_store_stats()["x509_ca"] == public + 1
