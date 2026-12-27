"""The OAuth sign-in and the Google connection through the installed authlib.

Every other web test replaces `_oauth` with a mock, so none of them would see
the library change its session state, its token request or its ID token checks.
Here the app's own clients talk to a small provider on loopback.
"""

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from httpx import ASGITransport, AsyncClient

from istota import db
from istota.config import Config, GoogleWorkspaceConfig, SiteConfig, UserConfig, WebConfig

DRIVE = "https://www.googleapis.com/auth/drive.readonly"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Provider:
    """Nextcloud's token endpoint and Google's OpenID one, on one loopback port."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.token_requests: list[tuple[str, dict, str]] = []
        self.token_status = 200
        self.token_body: dict = {}
        self.claims: dict | None = None
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, status, body):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/openid":
                    return self._answer(200, {
                        "issuer": provider.url,
                        "authorization_endpoint": f"{provider.url}/authorize",
                        "token_endpoint": f"{provider.url}/token",
                        "jwks_uri": f"{provider.url}/jwks",
                        "id_token_signing_alg_values_supported": ["RS256"],
                    })
                if self.path == "/jwks":
                    return self._answer(200, {"keys": [provider.jwk()]})
                return self._answer(404, {})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"])).decode()
                provider.token_requests.append((
                    self.path, {k: v[0] for k, v in parse_qs(body).items()},
                    self.headers.get("Authorization", ""),
                ))
                answer = dict(provider.token_body)
                if provider.claims is not None:
                    answer["id_token"] = provider.id_token(provider.claims)
                self._answer(provider.token_status, answer)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def jwk(self) -> dict:
        numbers = self.key.public_key().public_numbers()
        return {"kty": "RSA", "kid": "k1", "use": "sig", "alg": "RS256",
                "n": _b64(numbers.n.to_bytes(256, "big")), "e": _b64(b"\x01\x00\x01")}

    def id_token(self, claims: dict) -> str:
        head = _b64(json.dumps({"alg": "RS256", "kid": "k1", "typ": "JWT"}).encode())
        signed = f"{head}.{_b64(json.dumps(claims).encode())}"
        signature = self.key.sign(signed.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signed}.{_b64(signature)}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


@pytest.fixture
def provider():
    provider = Provider()
    yield provider
    provider.close()


@pytest.fixture
def app(tmp_path, monkeypatch, provider):
    import istota.webui.app as mod

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice")},
        web=WebConfig(
            enabled=True, oauth2_provider=provider.url,
            oauth2_client_id="istota-web", oauth2_client_secret="client-secret",
            session_secret_key="test-session-key",
        ),
        google_workspace=GoogleWorkspaceConfig(
            enabled=True, client_id="google-client", client_secret="google-secret",
            scopes=["openid", DRIVE],
        ),
    )
    db.init_db(config.db_path)
    for name in ("_config", "_oauth"):
        monkeypatch.setattr(mod, name, getattr(mod, name))
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(mod, "load_config", lambda *a, **k: config)
    mod._reload_config()
    # The one address the app does not take from its config.
    mod._oauth.google._server_metadata_url = f"{provider.url}/openid"
    return mod


@pytest.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app.app),
                           base_url="https://example.com") as client:
        yield client


async def _start(client, path) -> tuple[str, dict]:
    response = await client.get(path)
    assert response.status_code == 302, response.text
    address = urlsplit(response.headers["location"])
    return address._replace(query="").geturl(), {k: v[0] for k, v in parse_qs(address.query).items()}


class TestTheNextcloudSignIn:
    @pytest.fixture(autouse=True)
    def _token(self, provider):
        provider.token_body = {"access_token": "nc-access", "token_type": "Bearer",
                               "expires_in": 3600, "refresh_token": "nc-refresh", "user_id": "alice"}

    async def test_the_whole_round_trip_signs_the_user_in(self, client, provider):
        address, query = await _start(client, "/istota/login?go=1")
        assert address == f"{provider.url}/index.php/apps/oauth2/authorize"
        assert query["client_id"] == "istota-web"
        assert query["response_type"] == "code"
        assert query["redirect_uri"] == "https://example.com/istota/callback"

        response = await client.get("/istota/callback", params={"code": "c0de", "state": query["state"]})
        assert response.status_code == 302
        assert "/auth/error" not in response.headers["location"]

        (path, form, auth), = provider.token_requests
        assert path == "/index.php/apps/oauth2/api/v1/token"
        assert form["grant_type"] == "authorization_code"
        assert form["code"] == "c0de"
        assert form["redirect_uri"] == "https://example.com/istota/callback"
        # Nextcloud reads the client from the Basic header or the form.
        assert auth == "Basic " + base64.b64encode(b"istota-web:client-secret").decode()
        assert (await client.get("/istota/api/me")).json()["username"] == "alice"

    @pytest.mark.parametrize("change", ["another state", "no state", "another browser"])
    async def test_a_state_this_browser_did_not_start_is_refused(self, client, provider, change):
        _, query = await _start(client, "/istota/login?go=1")
        params = {"code": "c0de", "state": query["state"]}
        if change == "another state":
            params["state"] = "x" * len(query["state"])
        elif change == "no state":
            del params["state"]
        else:
            client.cookies.clear()

        response = await client.get("/istota/callback", params=params)

        assert response.headers["location"].endswith("reason=sign_in_expired")
        assert provider.token_requests == []
        assert (await client.get("/istota/api/me")).status_code == 401

    async def test_a_state_is_good_for_one_answer(self, client):
        _, query = await _start(client, "/istota/login?go=1")
        params = {"code": "c0de", "state": query["state"]}
        await client.get("/istota/callback", params=params)

        again = await client.get("/istota/callback", params=params)

        assert again.headers["location"].endswith("reason=sign_in_expired")

    async def test_a_refusal_by_the_provider_reads_as_declined(self, client, provider):
        _, query = await _start(client, "/istota/login?go=1")
        refused = await client.get("/istota/callback",
                                   params={"error": "access_denied", "state": query["state"]})
        assert refused.headers["location"].endswith("reason=sign_in_declined")

        provider.token_status, provider.token_body = 400, {"error": "invalid_grant"}
        _, query = await _start(client, "/istota/login?go=1")
        refused = await client.get("/istota/callback", params={"code": "c0de", "state": query["state"]})
        assert refused.headers["location"].endswith("reason=sign_in_declined")

    async def test_a_provider_that_is_down_reads_as_unavailable(self, client, provider):
        _, query = await _start(client, "/istota/login?go=1")
        provider.token_status = 503

        response = await client.get("/istota/callback", params={"code": "c0de", "state": query["state"]})

        assert response.headers["location"].endswith("reason=sign_in_unavailable")


class TestTheGoogleConnection:
    @pytest.fixture
    async def signed_in(self, client, provider):
        provider.token_body = {"access_token": "nc-access", "token_type": "Bearer", "user_id": "alice"}
        _, query = await _start(client, "/istota/login?go=1")
        await client.get("/istota/callback", params={"code": "c0de", "state": query["state"]})
        provider.token_requests.clear()
        provider.token_body = {"access_token": "g-access", "refresh_token": "g-refresh",
                               "token_type": "Bearer", "expires_in": 3599, "scope": f"openid {DRIVE}"}
        return client

    async def _callback(self, client, provider, **claims) -> str:
        address, query = await _start(client, "/istota/google/connect")
        assert address == f"{provider.url}/authorize"
        assert query["access_type"] == "offline"
        assert query["prompt"] == "consent"
        assert set(query["scope"].split()) == {"openid", DRIVE}
        assert query["redirect_uri"] == "https://example.com/istota/google/callback"
        now = int(time.time())
        provider.claims = {"iss": provider.url, "aud": "google-client", "sub": "1", "iat": now,
                           "exp": now + 3600, "nonce": query["nonce"], **claims}
        response = await client.get("/istota/google/callback",
                                    params={"code": "g0de", "state": query["state"]})
        assert response.status_code == 302
        return response.headers["location"]

    def _stored(self, app):
        with db.get_db(app._config.db_path) as conn:
            return db.get_google_token(conn, "alice")

    async def test_the_whole_round_trip_stores_the_token(self, app, signed_in, provider):
        location = await self._callback(signed_in, provider)

        assert "google=error" not in location
        (path, form, _), = provider.token_requests
        assert (path, form["code"]) == ("/token", "g0de")
        token = self._stored(app)
        assert (token["access_token"], token["refresh_token"]) == ("g-access", "g-refresh")

    @pytest.mark.parametrize("claims", [
        {"nonce": "somebody-elses"}, {"aud": "another-client"}, {"iss": "https://evil.example.com"},
        {"exp": 1_000_000_000, "iat": 999_999_000},
    ], ids=["nonce", "audience", "issuer", "expired"])
    async def test_an_id_token_for_something_else_stores_nothing(self, app, signed_in, provider, claims):
        assert "google=error" in await self._callback(signed_in, provider, **claims)
        assert self._stored(app) is None

    async def test_an_id_token_signed_by_another_key_stores_nothing(self, app, signed_in, provider):
        key = provider.key
        provider.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        provider.jwk = lambda: {**Provider.jwk(provider), "n": _b64(
            key.public_key().public_numbers().n.to_bytes(256, "big"))}

        assert "google=error" in await self._callback(signed_in, provider)
        assert self._stored(app) is None
