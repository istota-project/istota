"""A removed user's web session ends with the removal (#1057).

A user who signs in only with Nextcloud has no `web_auth_identities` row, so
removing them retired no epoch, and a Nextcloud session was valid without a
profile. The old cookie kept working, and the first Settings request
re-created the profile, which made them a configured user again.
"""
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig, _apply_user_profiles
from istota.webui import auth as web_auth

ORIGIN = {"Origin": "https://example.com"}
# The callback's refusal of a user it does not know, on the signed-out error page.
NOT_CONFIGURED = "/istota/auth/error?reason=user_not_configured"


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as mod

    config = Config(
        db_path=db_path, site=SiteConfig(hostname="example.com"),
        web=WebConfig(auth=["email", "nextcloud"]),
        users={"alice": UserConfig(display_name="Alice")},
        admin_users={"alice"},
    )
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(mod, "_login_ingress", OrderedDict())
    monkeypatch.setattr(mod, "_mail_link_pending", set())
    oauth = MagicMock()
    oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "bob"})
    monkeypatch.setattr(mod, "_oauth", oauth)
    user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
    # bob signs in with Nextcloud only: a profile and no web identity, and,
    # as every user on the stack, no config.toml entry.
    user_profiles.ensure_profile(db_path, "bob", display_name="Bob")
    _apply_user_profiles(config)
    return mod


def _client(mod):
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com")


async def _sign_in_bob(client):
    response = await client.get("/istota/callback")
    assert (response.status_code, response.headers["location"]) == (302, "/istota/")
    assert (await client.get("/istota/api/settings/profile")).status_code == 200


def _remove_bob(mod):
    assert user_profiles.delete_profile(mod._config.db_path, "bob")
    # The restart after `istota user remove`: the new process has no bob.
    mod._config.users = {"alice": mod._config.users["alice"]}


async def test_the_old_cookie_stops_working(configured):
    async with _client(configured) as client:
        await _sign_in_bob(client)
        _remove_bob(configured)
        assert (await client.get("/istota/api/settings/profile")).status_code == 401
        assert (await client.put("/istota/api/settings/profile", json={}, headers=ORIGIN)).status_code == 401
        assert (await client.get("/istota/api/me")).status_code == 401


async def test_settings_do_not_bring_the_account_back(configured):
    async with _client(configured) as client:
        await _sign_in_bob(client)
        _remove_bob(configured)
        await client.get("/istota/api/settings/profile")
        await client.put("/istota/api/settings/profile", json={}, headers=ORIGIN)
    assert user_profiles.get_profile(configured._config.db_path, "bob") is None
    async with _client(configured) as fresh:
        assert (await fresh.get("/istota/callback")).headers["location"] == NOT_CONFIGURED


async def test_re_adding_the_user_does_not_revive_the_old_cookie(configured):
    async with _client(configured) as client:
        await _sign_in_bob(client)
        _remove_bob(configured)
        user_profiles.ensure_profile(configured._config.db_path, "bob", display_name="Bob")
        configured._config.users["bob"] = UserConfig(display_name="Bob")
        assert (await client.get("/istota/api/settings/profile")).status_code == 401
    # A fresh sign-in works and is the session that counts.
    async with _client(configured) as fresh:
        await _sign_in_bob(fresh)
        assert (await fresh.get("/istota/api/me")).status_code == 200


async def test_removal_retires_an_epoch_with_no_identity(configured):
    path = configured._config.db_path
    assert web_auth.get_retired_epoch(path, "bob") == 0
    user_profiles.delete_profile(path, "bob")
    assert web_auth.get_retired_epoch(path, "bob") == 1


async def test_an_email_user_is_unchanged(configured):
    path = configured._config.db_path
    web_auth.upsert_identity(path, "alice", "alice@example.com")
    before = web_auth.get_identity(path, "alice").credential_epoch
    user_profiles.delete_profile(path, "alice")
    assert web_auth.get_retired_epoch(path, "alice") == before + 1


async def test_a_fresh_sign_in_before_any_restart_is_refused(configured):
    # Review finding: the running process still held bob, so the callback's
    # gate passed and its profile seed re-created him. The refresh before the
    # gate now drops a user whose row is gone (#1016).
    async with _client(configured) as client:
        await _sign_in_bob(client)
        assert user_profiles.delete_profile(configured._config.db_path, "bob")
        assert (await client.get("/istota/api/settings/profile")).status_code == 401
    async with _client(configured) as fresh:
        assert (await fresh.get("/istota/callback")).headers["location"] == NOT_CONFIGURED
    assert user_profiles.get_profile(configured._config.db_path, "bob") is None
