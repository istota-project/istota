"""Credential-free discovery through the real web middleware stack."""

from httpx import ASGITransport, AsyncClient
import pytest

from istota.config import Config, PushConfig, SiteConfig, WebConfig


URL = "/istota/api/mobile/config"


@pytest.fixture
def configured(monkeypatch):
    from istota.webui import app as web

    config = Config(site=SiteConfig(hostname="example.com"),
                    web=WebConfig(enabled=True, auth=["email"]))
    monkeypatch.setattr(web, "_config", config)
    monkeypatch.setattr(web.app.state, "istota_config", config, raising=False)
    return web


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app),
                           base_url="https://example.com") as client:
        yield client


async def test_anonymous_discovery_is_small_and_has_no_session(client):
    response = await client.get(URL)
    assert response.status_code == 200
    assert response.json() == {
        "product": "istota",
        "mobile_protocol": 1,
        "minimum_app_version": "0.12.0",
        "web_base_path": "/istota/",
        # Shipped apps match `mode` and `version` exactly and ignore `pairing`.
        "auth": {"mode": "browser_handoff", "version": 1, "pairing": {"versions": [1]}},
        "location_ingest_path": None,
        "push": {"delivery": "unavailable"},
    }
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert len(response.content) < 512
    assert int(response.headers["content-length"]) == len(response.content)
    assert "set-cookie" not in response.headers
    assert not client.cookies


@pytest.mark.parametrize("location", [False, True])
@pytest.mark.parametrize("push", [False, True])
async def test_capabilities_follow_deployment_config(client, configured, location, push):
    config = configured._config
    config.location.enabled = location
    config.push = PushConfig(enabled=push, apns_key_path="/run/secrets/apns-key",
                             apns_key_id="example-key", apns_team_id="example-team")
    response = await client.get(URL)
    assert response.status_code == 200
    body = response.json()
    assert body["location_ingest_path"] == ("/webhooks/location" if location else None)
    assert body["push"] == {"delivery": "direct" if push else "unavailable"}
    assert len(response.content) < 512


@pytest.mark.parametrize("content,key_path,advertised", [
    ("legacy", "", False), ("legacy", "/data/config/push/signing.key", False),
    ("private", "", False), ("private", "/data/config/push/signing.key", True),
])
async def test_private_push_is_a_separate_discovery_key(client, configured, content, key_path, advertised):
    config = configured._config
    config.push = PushConfig(enabled=True, apns_key_path="/run/secrets/apns-key",
                             apns_key_id="example-key", apns_team_id="example-team",
                             content=content, signing_key_path=key_path)
    response = await client.get(URL)
    push = response.json()["push"]
    # Shipped shells check `delivery` against a closed list, so private push never changes it.
    assert push["delivery"] == "direct"
    # Direct delivery offers envelope version 2 beside 1; the app picks one per enrollment.
    assert push.get("private") == ({"versions": [1, 2]} if advertised else None)
    assert ("private" in push) == advertised
    assert "signing.key" not in response.text
    assert len(response.content) < 512


async def test_private_push_is_not_advertised_without_direct_delivery(client, configured):
    config = configured._config
    config.push = PushConfig(enabled=False, content="private", signing_key_path="/data/config/push/signing.key")
    push = (await client.get(URL)).json()["push"]
    assert push == {"delivery": "unavailable"}


RELAY = "https://relay.example.com/istota"


def _relay_push(**overrides):
    fields = dict(enabled=True, delivery="relay", content="private",
                  signing_key_path="/data/config/push/signing.key", relay_url=RELAY)
    fields.update(overrides)
    return PushConfig(**fields)


async def test_relay_delivery_is_a_separate_key_and_delivery_stays_unavailable(client, configured):
    configured._config.push = _relay_push()
    response = await client.get(URL)
    # Shells 0.12 to 0.14 accept only `unavailable` and `direct`; the path is
    # part of the URL the app compares, so it is sent whole. Relay delivery is
    # private only, so the envelope versions ride beside the transport, and the
    # relay verifies both envelope versions (istota-relay#2).
    assert response.json()["push"] == {
        "delivery": "unavailable",
        "private": {"versions": [1, 2]},
        "relay": {"versions": [1], "url": RELAY},
    }
    assert "signing.key" not in response.text
    assert len(response.content) < 512


async def test_relay_delivery_never_reports_direct_even_with_apns_settings(client, configured):
    configured._config.push = _relay_push(apns_key_path="/run/secrets/apns-key",
                                          apns_key_id="example-key", apns_team_id="example-team")
    push = (await client.get(URL)).json()["push"]
    assert push["delivery"] == "unavailable"
    assert push["private"] == {"versions": [1, 2]}
    assert push["relay"] == {"versions": [1], "url": RELAY}


@pytest.mark.parametrize("overrides", [{"enabled": False}, {"dispatch_interval_seconds": 0}])
async def test_relay_is_not_advertised_while_push_is_off(client, configured, overrides):
    configured._config.push = _relay_push(**overrides)
    assert (await client.get(URL)).json()["push"] == {"delivery": "unavailable"}


async def test_direct_delivery_has_no_relay_key(client, configured):
    configured._config.push = PushConfig(enabled=True, apns_key_path="/run/secrets/apns-key",
                                         apns_key_id="example-key", apns_team_id="example-team",
                                         relay_url=RELAY)
    assert "relay" not in (await client.get(URL)).json()["push"]


@pytest.mark.parametrize("field,value", [
    ("apns_key_path", ""), ("apns_key_id", ""), ("apns_team_id", ""),
    ("apns_topic", ""), ("dispatch_interval_seconds", 0),
])
async def test_incomplete_push_configuration_is_unavailable(client, configured, field, value):
    config = configured._config
    config.push = PushConfig(enabled=True, apns_key_path="/run/secrets/apns-key",
                             apns_key_id="example-key", apns_team_id="example-team")
    setattr(config.push, field, value)
    assert (await client.get(URL)).json()["push"] == {"delivery": "unavailable"}


async def test_request_and_private_config_never_enter_manifest(client, configured):
    config = configured._config
    config.bot_name = "private display name" * 10000
    config.web.oauth2_provider = "https://identity.example.com/private"
    config.web.oauth2_client_secret = "test-only-oauth-secret"
    config.web.session_secret_key = "test-only-session-secret"
    response = await client.get(URL + "?server=https://other.example.com/", headers={
        "host": "other.example.com",
        "x-forwarded-host": "forwarded.example.com",
        "x-forwarded-proto": "http",
        "authorization": "Bearer test-only-ignored",
    })
    assert response.status_code == 200
    assert response.content == (await client.get(URL)).content
    assert len(response.content) < 512
    assert "example.com" not in response.text
    assert "secret" not in response.text
    assert "private" not in response.text
    assert "set-cookie" not in response.headers


async def test_pairing_is_advertised_beside_the_unchanged_handoff(client, configured):
    configured._config.location.enabled = True
    configured._config.push = _relay_push()
    response = await client.get(URL)
    auth = response.json()["auth"]
    assert auth["mode"] == "browser_handoff" and auth["version"] == 1
    assert auth["pairing"] == {"versions": [1]}
    assert len(response.content) < 512


@pytest.mark.parametrize("hostname", ["", "localhost:8766", "127.0.0.1:8766"])
async def test_missing_or_plaintext_public_origin_fails_closed(client, configured, hostname):
    configured._config.site.hostname = hostname
    response = await client.get(URL)
    assert response.status_code == 503
    assert response.json() == {"error": "mobile_configuration_unavailable"}
    assert response.headers["cache-control"] == "no-store"


async def test_unloaded_config_fails_closed(client, configured, monkeypatch):
    # The fixture has patched it already, and pytest 9.2 undoes each patch of a
    # Starlette `State` attribute by deleting it.
    monkeypatch.setitem(configured.app.state._state, "istota_config", None)
    response = await client.get(URL)
    assert response.status_code == 503
    assert response.json() == {"error": "mobile_configuration_unavailable"}


async def test_discovery_does_not_exempt_other_api_routes_or_request_bodies(client):
    assert (await client.get("/istota/api/me")).status_code == 401
    for path in (URL, "/istota/api/push/devices"):
        async def unread_body():
            pytest.fail("anonymous API body was consumed")
            yield b"{}"

        response = await client.post(path, content=unread_body())
        assert response.status_code == 401
    response = await client.request("GET", URL, content=unread_body())
    assert response.status_code == 401
    response = await client.get("/api/mobile/config")
    assert response.status_code == 404
