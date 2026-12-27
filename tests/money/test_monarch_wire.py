"""What the Monarch client puts on the wire, against a TLS server on loopback.

Cloudflare decides whether a sign-in reaches Monarch from what the client looks
like, so the requests are compared whole: header order, names as written,
cookies and body.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json

import brotli
import pytest

from istota.credentials.broker.ca import load_or_create_ca, server_context
from istota.money._vendor import monarch_client
from istota.money._vendor.monarch_client import (
    MonarchAPIError,
    MonarchAuthError,
    MonarchClient,
    MonarchCookieAuth,
    fetch_live_client_version,
)

UA = monarch_client.USER_AGENT.encode()
JSON = "Content-Type: application/json"
ME = {"data": {"me": {"id": "u-1", "name": "Zoë"}}}
CSRF = "Set-Cookie: csrftoken=CSRF-BOOT; Path=/; Max-Age=999; SameSite=Lax"
SIGNED_IN = (
    "Set-Cookie: session_id=SID-new; Path=/; HttpOnly; Secure",
    "Set-Cookie: csrftoken=CSRF-new; Path=/; Secure",
)
DROP = object()
TRICKLE = object()


def answer(body=b"{}", *headers, status=200) -> bytes:
    if isinstance(body, dict):
        body = json.dumps(body, ensure_ascii=False).encode()
    lines = [f"HTTP/1.1 {status} X", *headers, f"Content-Length: {len(body)}"]
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


class _Server:
    """Gives out ``answers`` in turn and keeps the raw requests."""

    def __init__(self):
        self.answers: list = []
        self.requests: list[bytes] = []
        self.tasks: set = set()
        self.host = b""

    async def serve(self, reader, writer):
        self.tasks.add(asyncio.current_task())
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                _, _, length = head.lower().partition(b"content-length: ")
                body = await reader.readexactly(int(length.split(b"\r\n")[0] or 0))
                self.requests.append((head + body).replace(self.host, b"HOST"))
                reply = self.answers.pop(0)
                if reply is DROP:
                    break
                if reply is TRICKLE:
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 9999\r\n\r\n")
                    while True:
                        writer.write(b" ")
                        await writer.drain()
                        await asyncio.sleep(0.02)
                writer.write(reply)
                await writer.drain()
        writer.close()


@pytest.fixture(scope="module")
def authority(tmp_path_factory):
    from cryptography.hazmat.primitives.serialization import Encoding

    folder = tmp_path_factory.mktemp("monarch-ca")
    ca = load_or_create_ca(folder / "ca")
    ca_file = folder / "ca.pem"
    ca_file.write_bytes(ca.certificate.public_bytes(Encoding.PEM))
    return ca, ca_file


@pytest.fixture
async def monarch(authority, monkeypatch):
    ca, ca_file = authority
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", str(ca_file))
    server = _Server()
    listener = await asyncio.start_server(
        server.serve, "127.0.0.1", 0, ssl=server_context(ca, "localhost"),
    )
    host = f"localhost:{listener.sockets[0].getsockname()[1]}"
    server.host = host.encode()
    for name in ("VERSION_URL", "CSRF_URL", "WEB_LOGIN_URL", "GRAPHQL_URL"):
        path = getattr(monarch_client, name).split("/", 3)[3]
        monkeypatch.setattr(monarch_client, name, f"https://{host}/{path}")
    # Known, so that a sign-in here is the CSRF request and the POST.
    monkeypatch.setattr(monarch_client, "_discovered_version", "v1.0.7")
    yield server
    listener.close()
    for task in server.tasks:
        task.cancel()


def _login(**kwargs):
    return MonarchClient.login_with_credentials(
        email="alice@example.com", password='pâss"1', **kwargs)


def _whoami(session_id="SID", csrftoken="CSRF", **kwargs):
    return MonarchClient(MonarchCookieAuth(session_id, csrftoken), **kwargs).whoami()


async def test_the_requests_are_these_bytes(monarch):
    """These are the bytes that signed in and synced in production. A header
    added, dropped, renamed or moved is a different client to Cloudflare."""
    monarch.answers = [
        answer({"version": "v1.0.4242"}),
        answer(b"{}", CSRF, "Set-Cookie: __cf_bm=a.b-1; Path=/; HttpOnly; Secure; Partitioned"),
        answer(b"{}", *SIGNED_IN),
        answer(ME, JSON),
    ]
    monarch_client._discovered_version = None

    auth = await _login(mfa_totp="123456")
    who = await MonarchClient(auth).whoami()

    assert auth == MonarchCookieAuth(session_id="SID-new", csrftoken="CSRF-new")
    assert who == ME["data"]["me"]
    version, csrf, login, graphql = monarch.requests
    get_headers = (
        b" HTTP/1.1\r\nHost: HOST\r\nAccept: application/json\r\nUser-Agent: " + UA
        + b"\r\nAccept-Encoding: gzip, deflate, br\r\n\r\n"
    )
    assert version == b"GET /version.json" + get_headers
    assert csrf == b"GET /auth/csrf/" + get_headers
    assert login == (
        b"POST /auth/web/login/ HTTP/1.1\r\n"
        b"Host: HOST\r\n"
        b"Accept: application/json\r\n"
        b"Content-Type: application/json\r\n"
        b"User-Agent: " + UA + b"\r\n"
        b"Origin: https://app.monarch.com\r\n"
        b"Referer: https://app.monarch.com/\r\n"
        b"Client-Platform: web\r\n"
        b"Device-UUID: f7d4c216-0b0a-5181-9daa-b23f199b8a88\r\n"
        b"monarch-client: monarch-core-web-app-rest\r\n"
        b"monarch-client-version: v1.0.4242\r\n"
        b"X-CSRFToken: CSRF-BOOT\r\n"
        b"Accept-Encoding: gzip, deflate, br\r\n"
        b"Cookie: __cf_bm=a.b-1; csrftoken=CSRF-BOOT\r\n"
        b"Content-Length: 185\r\n"
        b"\r\n"
        b'{"username": "alice@example.com", "password": "p\\u00e2ss\\"1", '
        b'"supports_mfa": true, "supports_email_otp": true, '
        b'"supports_recaptcha": true, "web_stay_signed_in": true, '
        b'"totp": "123456"}'
    )
    assert graphql == (
        b"POST /graphql HTTP/1.1\r\n"
        b"Host: HOST\r\n"
        b"Accept: application/json\r\n"
        b"Content-Type: application/json\r\n"
        b"User-Agent: " + UA + b"\r\n"
        b"Origin: https://app.monarch.com\r\n"
        b"Referer: https://app.monarch.com/\r\n"
        b"X-Csrftoken: CSRF-new\r\n"
        b"monarch-client: monarch-core-web-app-graphql\r\n"
        b"monarch-client-version: v1.0.4242\r\n"
        b"Accept-Encoding: gzip, deflate, br\r\n"
        b"Cookie: csrftoken=CSRF-new; session_id=SID-new\r\n"
        b"Content-Length: 96\r\n"
        b"\r\n"
        b'{"operationName": "ProbeMe", "variables": {}, '
        b'"query": "query ProbeMe { me { id email name } }"}'
    )


@pytest.mark.parametrize("session_id, sent", [
    ("abc123", b"abc123"),
    ("abc:def.g_h-i", b"abc:def.g_h-i"),
    ("a/b==", b'"a/b=="'),
    ("a b,c;d", rb'"a b\054c\073d"'),
])
async def test_a_stored_session_is_sent_in_the_same_form(monarch, session_id, sent):
    monarch.answers = [answer(ME, JSON)]
    await _whoami(session_id)
    assert b"\r\nCookie: csrftoken=CSRF; session_id=" + sent + b"\r\n" in monarch.requests[0]


@pytest.mark.parametrize("size", [9_500, 65_000])
async def test_a_large_header_does_not_decide_whether_a_call_works(monarch, size):
    """app.monarch.com sends a Content-Security-Policy of over 9 KB."""
    policy = "Content-Security-Policy: " + "a" * size
    monarch.answers = [
        answer({"version": "v1.0.9"}, policy), answer(b"{}", CSRF, policy),
        answer(b"{}", *SIGNED_IN, policy), answer(ME, JSON, policy),
    ]
    assert await fetch_live_client_version() == "v1.0.9"
    assert (await _login()).session_id == "SID-new"
    assert await _whoami() == ME["data"]["me"]


@pytest.mark.parametrize("name, compress", [
    ("gzip", gzip.compress), ("br", brotli.compress),
])
async def test_the_encodings_it_offers_are_read(monarch, name, compress):
    body = compress(json.dumps(ME, ensure_ascii=False).encode())
    monarch.answers = [answer(body, JSON, f"Content-Encoding: {name}")]
    assert await _whoami() == ME["data"]["me"]


async def test_text_that_is_not_utf8_is_refused(monarch):
    monarch.answers = [answer(b'{"data": {"me": {"name": "\xff"}}}', JSON)]
    with pytest.raises(UnicodeDecodeError):
        await _whoami()


async def test_a_get_is_sent_again_after_a_dropped_connection(monarch):
    monarch.answers = [DROP, answer({"version": "v1.0.9"})]
    assert await fetch_live_client_version() == "v1.0.9"

    monarch.answers = [DROP, DROP, answer({"version": "v1.0.9"})]
    assert await fetch_live_client_version() is None
    assert len(monarch.answers) == 1


async def test_a_post_is_never_sent_again(monarch):
    """A second sign-in would spend the one-time code and an attempt."""
    monarch.answers = [answer(b"{}", CSRF), DROP, answer(b"{}", *SIGNED_IN)]
    with pytest.raises(MonarchAPIError, match="failed: .+"):
        await _login()
    monarch.answers = [DROP, answer(ME, JSON)]
    with pytest.raises(MonarchAPIError, match="failed: .+"):
        await _whoami()
    assert [r.split(b" ")[0] for r in monarch.requests] == [b"GET", b"POST", b"POST"]


async def test_the_time_limit_covers_the_whole_answer(monarch):
    """Each read of a trickling answer is quick, so a limit on reads alone
    would wait for ever."""
    monarch.answers = [TRICKLE]
    with pytest.raises(TimeoutError, match="did not answer within 0.3 seconds"):
        await _whoami(timeout_seconds=0.3)


async def test_no_proxy_variable_applies(monarch, monkeypatch):
    for name in ("HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monarch.answers = [answer(ME, JSON)]
    assert await _whoami() == ME["data"]["me"]


async def test_a_certificate_the_system_does_not_trust_is_refused(monarch, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE")
    with pytest.raises(MonarchAPIError, match="CERTIFICATE_VERIFY_FAILED"):
        await _whoami()
    assert monarch.requests == []


async def test_a_cookie_set_on_a_redirect_is_kept(monarch):
    monarch.answers = [
        answer(b"", CSRF, "Location: /auth/csrf/2", status=302), answer(),
        answer(b"", SIGNED_IN[0], "Location: /home", status=302), answer(b"<html>"),
    ]
    assert await _login() == MonarchCookieAuth("SID-new", "CSRF-BOOT")
    assert [r.split(b" HTTP")[0] for r in monarch.requests] == [
        b"GET /auth/csrf/", b"GET /auth/csrf/2", b"POST /auth/web/login/", b"GET /home",
    ]
    assert b"X-CSRFToken: CSRF-BOOT\r\n" in monarch.requests[2]


@pytest.mark.parametrize("hops, works", [(9, True), (10, False)])
async def test_redirects_are_followed_with_the_session_up_to_a_limit(monarch, hops, works):
    moved = answer(b"", "Location: /graphql", status=307)
    monarch.answers = [moved] * hops + [answer(ME, JSON)]
    if works:
        assert await _whoami() == ME["data"]["me"]
        assert all(b"session_id=SID" in r and b"ProbeMe" in r for r in monarch.requests)
    else:
        with pytest.raises(MonarchAPIError, match="redirects"):
            await _whoami()


async def test_a_cookie_set_twice_sends_the_token_the_server_reads(monarch):
    """Django takes the last cookie of a name and compares the header to it."""
    monarch.answers = [
        answer(b"{}", "Set-Cookie: csrftoken=FIRST; Path=/",
               "Set-Cookie: csrftoken=LAST; Path=/; Domain=localhost.local"),
        answer(b"{}", SIGNED_IN[0]),
    ]
    auth = await _login()
    login = monarch.requests[1]
    cookie = login.split(b"\r\nCookie: ")[1].split(b"\r\n")[0]
    token = login.split(b"\r\nX-CSRFToken: ")[1].split(b"\r\n")[0]
    assert cookie == b"csrftoken=FIRST; csrftoken=LAST"
    assert token == b"LAST"
    assert auth.csrftoken == "LAST"


async def test_a_quoted_cookie_is_stored_without_its_quotes(monarch):
    monarch.answers = [
        answer(b"{}", CSRF),
        answer(b"{}", 'Set-Cookie: session_id="a/b=="; Path=/', SIGNED_IN[1]),
        answer(ME, JSON),
    ]
    auth = await _login()
    assert auth.session_id == "a/b=="
    await MonarchClient(auth).whoami()
    assert b'session_id="a/b=="\r\n' in monarch.requests[2]


@pytest.mark.parametrize("token", ['"SECRET\\012X"', "SECRET\xe9"])
async def test_a_token_that_cannot_be_sent_does_not_stop_the_sign_in(monarch, token, caplog):
    monarch.answers = [
        answer(b"{}", f"Set-Cookie: csrftoken={token}; Path=/"), answer(b"{}", *SIGNED_IN),
    ]
    assert await _login() == MonarchCookieAuth("SID-new", "CSRF-new")
    assert b"SECRET" not in monarch.requests[1]
    assert "monarch_csrf_bootstrap_unusable" in caplog.text
    assert "SECRET" not in caplog.text


@pytest.mark.parametrize("bad", [
    "Set-Cookie: session_id=SECRET\x0b; Path=/", "Set-Cookie: session_id=SECRET\x00; Path=/",
    "Set-Cookie : session_id=SECRET; Path=/",
])
async def test_a_malformed_answer_is_not_quoted(monarch, bad, caplog):
    """h11 puts the whole refused line, a session with it, in its message."""
    monarch.answers = [answer(b"{}", bad)] * 2 + [answer(b"{}", bad)]
    with pytest.raises(MonarchAPIError) as exc:
        await _login()
    assert "SECRET" not in str(exc.value) + caplog.text
    assert exc.value.__suppress_context__


async def test_a_refused_session_is_an_auth_error(monarch):
    monarch.answers = [answer({"detail": "CSRF Failed"}, JSON, status=403)]
    with pytest.raises(MonarchAuthError, match="CSRF Failed"):
        await _whoami()
