"""Google configuration facts on the real admin Connections index."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from httpx import ASGITransport, AsyncClient, AsyncHTTPTransport, HTTPTransport

from istota import db
from istota.config import Config, GoogleWorkspaceConfig, SiteConfig, UserConfig, WebConfig

INDEX = "/istota/api/admin/connections"
SECRET = "synthetic-google-secret-for-redaction-test"
SCOPE_BASE = "https://www.googleapis.com/auth/"


@pytest.fixture
def config(tmp_path):
    config = Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "workspace",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(), "bob": UserConfig()},
        web=WebConfig(
            enabled=True,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="example-web-client",
            oauth2_client_secret="test-secret",
            session_secret_key="test-session-key",
        ),
        google_workspace=GoogleWorkspaceConfig(
            enabled=True,
            client_id="example-google-client",
            client_secret=SECRET,
            scopes=[f"{SCOPE_BASE}drive.readonly", f"{SCOPE_BASE}gmail.modify"],
        ),
    )
    config.admin_users = {"alice"}
    db.init_db(config.db_path)
    return config


@pytest.fixture(autouse=True)
def no_outbound_http(monkeypatch):
    sync = MagicMock(side_effect=AssertionError("Connections must not probe HTTP"))
    async_ = AsyncMock(side_effect=AssertionError("Connections must not probe HTTP"))
    monkeypatch.setattr(HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", async_)
    yield
    sync.assert_not_called()
    async_.assert_not_called()


@pytest.fixture
def index(config, monkeypatch):
    import istota.webui.app as mod

    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    oauth = MagicMock()
    monkeypatch.setattr(mod, "_oauth", oauth)

    async def get(username="alice", base_url="https://example.com"):
        async with AsyncClient(transport=ASGITransport(app=mod.app),
                               base_url=base_url) as client:
            if username is not None:
                oauth.nextcloud.authorize_access_token = AsyncMock(
                    return_value={"user_id": username},
                )
                login = await client.get("/istota/callback", follow_redirects=False)
                assert login.status_code == 302
            return await client.get(INDEX)

    return get


def google_entry(response):
    assert response.status_code == 200, response.text
    entries = response.json()["connections"]
    assert [entry["id"] for entry in entries][:5] == [
        "nextcloud", "whatsapp", "google_workspace", "servarr", "vpn",
    ]
    return entries[2]


async def test_configured_facts_and_exact_secret_safe_shape(index):
    response = await index()
    entry = google_entry(response)
    assert set(entry) == {
        "id", "label", "enabled", "client_id", "client_secret_set", "redirect_uris",
        "services", "additional_scopes", "narrowed_users", "missing", "status",
    }
    assert entry["label"] == "Google Workspace"
    assert entry["enabled"] is True
    assert entry["client_id"] == "example-google-client"
    assert entry["client_secret_set"] is True
    assert entry["redirect_uris"] == ["https://example.com/istota/google/callback"]
    assert entry["status"] == "configured"
    assert entry["missing"] == []
    assert SECRET not in response.text
    assert entry["services"] == [
        {"service": "drive", "label": "Drive", "max_level": "readonly"},
        {"service": "gmail", "label": "Gmail", "max_level": "full"},
        {"service": "calendar", "label": "Calendar", "max_level": "off"},
        {"service": "sheets", "label": "Sheets", "max_level": "off"},
        {"service": "docs", "label": "Docs", "max_level": "off"},
        {"service": "chat", "label": "Chat", "max_level": "off"},
        {"service": "contacts", "label": "Contacts", "max_level": "off"},
    ]
    assert entry["additional_scopes"] == []
    assert entry["narrowed_users"] == []


async def test_grants_the_ceiling_no_longer_covers_are_named(config, index, monkeypatch):
    # ISSUE-1207: the operator sees who still holds what the instance stopped offering.
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "bob", "a", "r", "2099-01-01T00:00:00",
                               json.dumps([f"{SCOPE_BASE}drive.readonly"]))
        db.upsert_google_token(conn, "carol", "a", "r", "2099-01-01T00:00:00",
                               json.dumps([f"{SCOPE_BASE}calendar", "openid"]))
    assert google_entry(await index())["narrowed_users"] == ["carol"]


@pytest.mark.parametrize("enabled", [False, True])
async def test_disabled_or_incomplete_with_ordered_missing_fields(config, index, enabled):
    config.google_workspace = GoogleWorkspaceConfig(
        enabled=enabled, client_id="  ", client_secret=" \t", scopes=[],
    )
    config.site.hostname = ""
    entry = google_entry(await index())
    assert entry["enabled"] is enabled
    assert entry["status"] == ("incomplete" if enabled else "disabled")
    assert entry["missing"] == ["client_id", "client_secret", "site_hostname", "scopes"]
    assert entry["client_secret_set"] is False
    assert entry["redirect_uris"] == []


async def test_disabled_even_with_complete_configuration(config, index):
    config.google_workspace.enabled = False
    entry = google_entry(await index())
    assert entry["status"] == "disabled"
    assert entry["missing"] == []


async def test_missing_hostname_keeps_other_cards_available(config, index):
    config.site.hostname = ""
    entry = google_entry(await index())
    assert entry["status"] == "incomplete"
    assert entry["missing"] == ["site_hostname"]
    assert entry["redirect_uris"] == []


@pytest.mark.parametrize("hostname, names", [
    ("localhost:8766", ["127.0.0.1:8766", "localhost:8766"]), ("127.0.0.1:8766", ["127.0.0.1:8766"]),
])
async def test_a_loopback_install_lists_each_callback_it_uses(config, index, hostname, names):
    config.site.hostname = hostname
    entry = google_entry(await index())
    assert entry["redirect_uris"] == [f"http://{name}/istota/google/callback" for name in names]
    assert entry["status"] == "configured"


@pytest.mark.parametrize("additional", [False, True])
async def test_empty_and_additional_only_scope_lists(config, index, additional):
    scopes = [f"{SCOPE_BASE}drive.file"] if additional else []
    config.google_workspace.scopes = scopes
    entry = google_entry(await index())
    assert len(entry["services"]) == 7
    assert all(row["max_level"] == "off" for row in entry["services"])
    assert entry["additional_scopes"] == scopes
    assert entry["status"] == ("configured" if additional else "incomplete")
    assert entry["missing"] == ([] if additional else ["scopes"])


async def test_mapped_and_additional_scopes_are_both_preserved(config, index):
    config.google_workspace.scopes += [f"{SCOPE_BASE}drive.file"]
    entry = google_entry(await index())
    assert entry["services"][0]["max_level"] == "readonly"
    assert entry["additional_scopes"] == [f"{SCOPE_BASE}drive.file"]


@pytest.mark.parametrize("username,status", [("alice", 200), ("bob", 403), (None, 401)])
async def test_admin_gate(index, username, status):
    response = await index(username)
    assert response.status_code == status
    if status == 200:
        google_entry(response)
    else:
        assert SECRET not in response.text
        assert "example-google-client" not in response.text


async def test_empty_admin_allowlist_refuses_authenticated_user(config, index):
    config.admin_users = set()
    assert (await index()).status_code == 403


async def test_local_no_auth_user_keeps_access(config, index):
    config.web.auth = ["none"]
    config.users = {"alice": UserConfig()}
    config.admin_users = set()
    assert config.local_user_id == "alice"
    # No-auth answers only at its loopback names (ISSUE-778).
    response = await index(None, base_url="http://localhost:8766")
    assert google_entry(response)["status"] == "configured"


async def test_unloaded_config_retains_503(index, monkeypatch):
    import istota.webui.app as mod

    # With no config the real auth dependency refuses before reaching this guard.
    monkeypatch.setitem(mod.app.dependency_overrides, mod._require_admin, lambda: {})
    monkeypatch.setattr(mod, "_config", None)
    response = await index(None)
    assert response.status_code == 503
    assert response.json() == {"detail": "config not loaded"}


# ---------------------------------------------------------------------------
# Connecting Google from a secret link (#994, secret-entry-links Stage 6)
# ---------------------------------------------------------------------------

DRIVE_RO = f"{SCOPE_BASE}drive.readonly"
GMAIL_MODIFY = f"{SCOPE_BASE}gmail.modify"
CALLBACK = "/istota/google/callback"
CONNECTED = "/istota/google/connected"
VIEW = "/istota/public/api/google-link"
LOOKUP = "/istota/public/api/secret-link"
ERROR_PAGE = "/istota/auth/error"
NOT_CONNECTED = f"{ERROR_PAGE}?reason=google_not_connected"
GOOGLE = "https://accounts.google.com/o/oauth2/auth?state=example-state"
ORIGIN = {"Origin": "https://example.com"}
SHELL = '<!doctype html><html><head><script src="./_app/start.js"></script></head></html>'


def _assert_public_headers(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert response.headers["x-robots-tag"] == "noindex"


class TestConnectingFromALink:
    """A `google_connect` link opens the signed-out page with no login; its
    JSON POST spends the link, binds the link's user to the browser session
    and answers Google's consent address for that user's scopes, and the
    callback stores the token for that user and nobody else."""

    @pytest.fixture
    def app(self, config, monkeypatch, tmp_path):
        import istota.webui.app as mod
        from starlette.responses import RedirectResponse

        from istota import user_profiles

        monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
        config.bot_name = "Ada"
        config.users["alice"].display_name = "Alice"
        monkeypatch.setattr(mod, "_config", config)
        monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
        oauth = MagicMock()
        oauth.google.authorize_redirect = AsyncMock(return_value=RedirectResponse(GOOGLE))
        oauth.google.authorize_access_token = AsyncMock(return_value={
            "access_token": "test-access", "refresh_token": "test-refresh",
            "expires_in": 3600, "scope": DRIVE_RO,
        })
        monkeypatch.setattr(mod, "_oauth", oauth)
        static = tmp_path / "build"
        (static / "google").mkdir(parents=True)
        (static / "auth").mkdir()
        for page in ("secret", "google/connected", "auth/error"):
            (static / f"{page}.html").write_text(SHELL)
        monkeypatch.setattr(mod, "_STATIC_DIR", static)
        for user_id, name in (("alice", "Alice"), ("bob", "Bob")):
            user_profiles.ensure_profile(config.db_path, user_id, display_name=name)
        return mod

    @pytest.fixture
    async def client(self, app):
        async with AsyncClient(transport=ASGITransport(app=app.app),
                               base_url="https://example.com") as client:
            yield client

    def _issue(self, config, user_id="alice", params=None):
        from istota.webui import secret_links

        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, user_id, "general").token
            task_id = db.create_task(conn, user_id=user_id, source_type="web",
                                     prompt="connect google", conversation_token=room)
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            token, link = secret_links.issue(conn, user_id=user_id, intent="google_connect",
                                             params=params or {}, task_id=task_id, room_token=room,
                                             ttl_seconds=900)
        return token, link

    def _row(self, config, link_id):
        with db.get_db(config.db_path) as conn:
            return dict(conn.execute("SELECT * FROM secret_links WHERE id=?", (link_id,)).fetchone())

    def _scopes(self, config, user_id):
        with db.get_db(config.db_path) as conn:
            return db.get_google_scopes(conn, user_id)

    def _notices(self, config, user_id="alice"):
        with db.get_db(config.db_path) as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM notifications WHERE user_id=? ORDER BY id", (user_id,))]

    async def _view(self, client, token):
        return await client.get(VIEW, params={"token": token})

    async def _csrf(self, client, token):
        return (await self._view(client, token)).json()["csrf"]

    async def _post(self, client, token, action="connect", csrf=None):
        """What the page sends: the token, the action, the origin and the view's CSRF token."""
        if csrf is None:
            csrf = await self._csrf(client, token)
        return await client.post(VIEW, json={"token": token, "action": action},
                                 headers={**ORIGIN, "X-CSRF-Token": csrf})

    async def _sign_in(self, app, client, username):
        app._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": username})
        assert (await client.get("/istota/callback", follow_redirects=False)).status_code == 302

    async def test_the_address_is_the_page_and_writes_nothing(self, app, client, config):
        token, link = self._issue(config)
        before = self._row(config, link.id)
        page = await client.get("/istota/secret", params={"token": token})
        assert page.status_code == 200 and page.text == SHELL
        _assert_public_headers(page)
        lookup = await client.get(LOOKUP, params={"token": token})
        assert lookup.json()["state"] == "live" and lookup.json()["intent"] == "google_connect"
        assert self._row(config, link.id) == before
        app._oauth.google.authorize_redirect.assert_not_awaited()

    async def test_the_view_names_the_account_and_services_and_writes_nothing(
            self, app, client, config):
        token, link = self._issue(config)
        before = self._row(config, link.id)
        for _ in range(3):
            view = await self._view(client, token)
        assert view.status_code == 200
        body = view.json()
        assert body["state"] == "pending" and body["bot_name"] == "Ada" and body["csrf"]
        assert body["google"] == {
            "account": "Alice",
            "services": [{"label": "Drive", "level": "Read-only"},
                         {"label": "Gmail", "level": "Read and write"}],
        }
        assert "UTC" in body["expires"]
        assert token not in view.text
        _assert_public_headers(view)
        assert self._row(config, link.id) == before
        assert self._notices(config) == []
        app._oauth.google.authorize_redirect.assert_not_awaited()

    @pytest.mark.parametrize("clean,cautioned", [(True, False), (False, True)])
    async def test_a_link_not_asked_for_cleanly_says_so(self, app, client, config, clean, cautioned):
        token, _ = self._issue(config, params={"clean": clean})
        caution = (await self._view(client, token)).json()["caution"]
        assert (caution is not None) is cautioned
        if cautioned:
            assert "partway through other work" in caution
            assert "Only continue if you want to connect your own Google account" in caution

    async def test_continue_answers_googles_address_with_the_users_own_scopes(
            self, app, client, config):
        from istota import user_profiles

        user_profiles.update_profile(config.db_path, "alice",
                                     google_scopes={"drive": "readonly", "gmail": "off"})
        token, link = self._issue(config)
        response = await self._post(client, token)
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "redirect" and response.json()["redirect"] == GOOGLE
        _assert_public_headers(response)
        redirect = app._oauth.google.authorize_redirect
        redirect.assert_awaited_once()
        assert redirect.call_args.args[1] == "https://example.com/istota/google/callback"
        assert redirect.call_args.kwargs == {"scope": DRIVE_RO, "access_type": "offline",
                                             "prompt": "consent"}
        row = self._row(config, link.id)
        assert row["used_at"] is not None and row["outcome"] == "consent_started"
        # The link is spent: a second continue goes nowhere near Google.
        view = await self._view(client, token)
        assert view.status_code == 400 and view.json()["state"] == "dead"
        again = await self._post(client, token, csrf=view.json()["csrf"])
        assert again.status_code == 400 and again.json()["state"] == "dead"
        redirect.assert_awaited_once()

    async def test_the_callback_stores_the_token_for_the_link_user_and_clears_the_binding(
            self, app, client, config):
        token, link = self._issue(config)
        await self._post(client, token)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == CONNECTED
        assert self._scopes(config, "alice") == [DRIVE_RO]
        assert self._scopes(config, "bob") is None
        assert self._row(config, link.id)["outcome"] == "connected"
        (notice,) = self._notices(config)
        assert notice["title"] == "Google connected"
        again = await client.get(CALLBACK)
        assert again.status_code == 302 and again.headers["location"] == "/istota/login"
        app._oauth.google.authorize_access_token.assert_awaited_once()

    async def test_a_grant_wider_than_the_ceiling_is_stored_clamped(
            self, app, client, config):
        # ISSUE-1207: the scope list rides in the browser's redirect, so Google
        # can grant a service this instance does not offer.
        from unittest.mock import patch

        import httpx

        from istota.credentials.google_tokens import access_token_for

        calendar = f"{SCOPE_BASE}calendar"
        app._oauth.google.authorize_access_token = AsyncMock(return_value={
            "access_token": "wide-access", "refresh_token": "test-refresh",
            "expires_in": 3600, "scope": f"openid {DRIVE_RO} {calendar}",
        })
        token, link = self._issue(config)
        await self._post(client, token)
        assert (await client.get(CALLBACK)).headers["location"] == CONNECTED
        assert self._scopes(config, "alice") == ["openid", DRIVE_RO]

        # The access token in hand carries Calendar, so it is never handed out.
        answer = httpx.Response(200, json={"access_token": "narrow", "expires_in": 3600})
        with db.get_db(config.db_path) as conn, patch("httpx.post", return_value=answer) as post:
            assert access_token_for(conn, config, "alice") == "narrow"
        assert post.call_args.kwargs["data"]["scope"] == f"openid {DRIVE_RO}"

    async def test_a_reconnect_clears_a_refused_token_and_closes_its_notice(
            self, app, client, config):
        # ISSUE-1125: the reconnect notice closes in the callback's own transaction.
        from istota.notifications.resolvers import connected_service

        with db.get_db(config.db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2000-01-01T00:00:00+00:00",
                                   json.dumps([DRIVE_RO]))
            assert db.mark_google_token_refused(
                conn, "alice", "Token has been expired or revoked.",
                sealed_refresh_token=db.get_google_token(conn, "alice")["sealed_refresh_token"],
            )
            connected_service.write(conn, "alice", service="google", reason="expired")
            conn.commit()
        token, link = self._issue(config)
        await self._post(client, token)
        assert (await client.get(CALLBACK)).headers["location"] == CONNECTED
        with db.get_db(config.db_path) as conn:
            assert db.google_token_state(conn, "alice") == "connected"
        (reconnect,) = [n for n in self._notices(config) if n["source"] == "connected_service"]
        assert reconnect["state"] == "resolved" and reconnect["resolved_by"] == "reconnect"

    async def test_an_abandoned_consent_leaves_the_link_consent_started(self, app, client, config):
        # #1000: pressing Continue is not a connection. Nothing came back from Google.
        token, link = self._issue(config)
        await self._post(client, token)
        row = self._row(config, link.id)
        assert row["used_at"] is not None and row["outcome"] == "consent_started"
        assert self._scopes(config, "alice") is None
        assert self._notices(config) == []

    async def test_a_replayed_binding_for_a_connected_link_is_refused(self, app, client, config):
        # The session cookie from the POST, sent again after the link already
        # connected, must not store a second token with no login behind it.
        token, link = self._issue(config)
        await self._post(client, token)
        bound = dict(client.cookies)
        assert (await client.get(CALLBACK)).headers["location"] == CONNECTED
        app._oauth.google.authorize_access_token = AsyncMock(return_value={
            "access_token": "other-access", "refresh_token": "other-refresh",
            "expires_in": 3600, "scope": GMAIL_MODIFY,
        })
        client.cookies.clear()
        client.cookies.update(bound)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == NOT_CONNECTED
        assert self._scopes(config, "alice") == [DRIVE_RO]
        assert self._row(config, link.id)["outcome"] == "connected"
        assert len(self._notices(config)) == 1

    async def test_the_link_and_the_token_are_written_together(
            self, app, client, config, monkeypatch):
        # `upsert_google_token` commits, so the link must be marked before it:
        # a failed mark stores no token and ends on the error page, not a 500.
        import sqlite3

        from istota.webui import secret_links

        def locked(conn, link_id):
            raise sqlite3.OperationalError("database is locked")

        token, link = self._issue(config)
        await self._post(client, token)
        monkeypatch.setattr(secret_links, "finish_consent", locked)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == NOT_CONNECTED
        assert self._scopes(config, "alice") is None
        assert self._row(config, link.id)["outcome"] == "consent_started"
        assert self._notices(config) == []

    async def test_a_callback_with_neither_login_nor_link_goes_to_login(self, app, client, config):
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == "/istota/login"
        app._oauth.google.authorize_access_token.assert_not_awaited()
        assert self._scopes(config, "alice") is None

    async def test_a_binding_past_the_link_lifetime_goes_to_login(
            self, app, client, config, monkeypatch):
        token, _ = self._issue(config)
        await self._post(client, token)
        later = app.time.time() + config.secret_links.ttl_seconds + 5
        monkeypatch.setattr(app.time, "time", lambda: later)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == "/istota/login"
        assert self._scopes(config, "alice") is None

    async def test_a_failed_exchange_ends_on_the_error_page(self, app, client, config):
        app._oauth.google.authorize_access_token = AsyncMock(
            side_effect=RuntimeError("provider said access_denied for code=abc"))
        token, link = self._issue(config)
        await self._post(client, token)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == NOT_CONNECTED
        assert "code=abc" not in response.text
        assert self._scopes(config, "alice") is None
        assert self._row(config, link.id)["outcome"] == "consent_started"
        assert (await client.get(CALLBACK)).headers["location"] == "/istota/login"

    async def test_no_refresh_token_ends_on_the_error_page(self, app, client, config):
        app._oauth.google.authorize_access_token = AsyncMock(return_value={"access_token": "a"})
        token, _ = self._issue(config)
        await self._post(client, token)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == NOT_CONNECTED
        assert self._scopes(config, "alice") is None

    async def test_an_account_removed_since_stores_nothing(self, app, client, config):
        token, _ = self._issue(config)
        await self._post(client, token)
        del config.users["alice"]
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == NOT_CONNECTED
        assert self._scopes(config, "alice") is None

    async def test_google_gone_by_the_callback_ends_on_the_error_page(
            self, app, client, config, monkeypatch):
        token, _ = self._issue(config)
        await self._post(client, token)
        monkeypatch.setattr(app, "_oauth", MagicMock(spec=["nextcloud"]))
        response = await client.get(CALLBACK)
        assert response.status_code == 302
        assert response.headers["location"] == f"{ERROR_PAGE}?reason=google_unavailable"
        assert self._scopes(config, "alice") is None

    async def test_a_signed_in_owner_lands_on_the_connected_page(self, app, client, config):
        await self._sign_in(app, client, "alice")
        token, link = self._issue(config)
        await self._post(client, token)
        response = await client.get(CALLBACK)
        assert response.status_code == 302 and response.headers["location"] == CONNECTED
        assert self._scopes(config, "alice") == [DRIVE_RO]
        assert self._row(config, link.id)["outcome"] == "connected"

    async def test_another_accounts_session_is_refused(self, app, client, config):
        await self._sign_in(app, client, "bob")
        token, link = self._issue(config)
        view = await self._view(client, token)
        assert view.status_code == 403 and view.json()["state"] == "other_account"
        assert "google" not in view.json()
        answer = await self._post(client, token, csrf=view.json()["csrf"])
        assert answer.status_code == 403 and answer.json()["state"] == "other_account"
        assert self._row(config, link.id)["used_at"] is None
        app._oauth.google.authorize_redirect.assert_not_awaited()

    async def test_a_post_without_its_csrf_token_is_refused(self, app, client, config):
        token, link = self._issue(config)
        await self._view(client, token)
        response = await self._post(client, token, csrf="forged")
        assert response.status_code == 403 and response.json()["state"] == "expired"
        assert self._row(config, link.id)["used_at"] is None
        app._oauth.google.authorize_redirect.assert_not_awaited()

    async def test_a_post_from_another_origin_is_refused(self, app, client, config):
        token, link = self._issue(config)
        csrf = await self._csrf(client, token)
        response = await client.post(VIEW, json={"token": token, "action": "connect"},
                                     headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf})
        assert response.status_code == 403 and response.json()["state"] == "forbidden"
        assert self._row(config, link.id)["used_at"] is None

    @pytest.mark.parametrize("body", [{"action": "store"}, {}, {"action": "connect", "extra": "x"}],
                             ids=["unknown_action", "no_action", "extra_field"])
    async def test_a_body_that_is_not_the_shape_is_refused(self, app, client, config, body):
        token, link = self._issue(config)
        csrf = await self._csrf(client, token)
        response = await client.post(VIEW, json={"token": token, **body},
                                     headers={**ORIGIN, "X-CSRF-Token": csrf})
        assert response.status_code == 400 and response.json()["state"] == "invalid_request"
        assert self._row(config, link.id)["used_at"] is None

    async def test_cancel_spends_the_link_and_tells_the_owner(self, app, client, config):
        token, link = self._issue(config)
        response = await self._post(client, token, action="cancel")
        assert response.status_code == 200 and response.json()["state"] == "cancelled"
        assert self._row(config, link.id)["outcome"] == "cancelled"
        (notice,) = self._notices(config)
        assert "cancelled" in notice["title"]
        app._oauth.google.authorize_redirect.assert_not_awaited()

    async def test_without_google_here_the_page_says_so_and_the_link_stays_live(
            self, app, client, config, monkeypatch):
        monkeypatch.setattr(app, "_oauth", MagicMock(spec=["nextcloud"]))
        token, link = self._issue(config)
        view = await self._view(client, token)
        assert view.status_code == 503 and view.json()["state"] == "unavailable"
        assert "google" not in view.json()
        answer = await self._post(client, token, csrf=view.json()["csrf"])
        assert answer.status_code == 503 and answer.json()["state"] == "unavailable"
        assert self._row(config, link.id)["used_at"] is None

    async def test_no_services_selected_since_issue_keeps_the_link(self, app, client, config):
        from istota import user_profiles

        token, link = self._issue(config)
        csrf = await self._csrf(client, token)
        user_profiles.update_profile(config.db_path, "alice",
                                     google_scopes={"drive": "off", "gmail": "off"})
        view = await self._view(client, token)
        assert view.status_code == 200 and view.json()["state"] == "no_services"
        response = await self._post(client, token, csrf=csrf)
        assert response.status_code == 400 and response.json()["state"] == "no_services"
        assert self._row(config, link.id)["used_at"] is None
        app._oauth.google.authorize_redirect.assert_not_awaited()

    async def test_google_unreachable_keeps_the_link_and_says_only_that(
            self, app, client, config):
        app._oauth.google.authorize_redirect = AsyncMock(
            side_effect=RuntimeError("metadata fetch failed for client example-google-client"))
        token, link = self._issue(config)
        response = await self._post(client, token)
        assert response.status_code == 502 and response.json()["state"] == "google_unreachable"
        assert "example-google-client" not in response.text and "metadata" not in response.text
        assert self._row(config, link.id)["used_at"] is None

    async def test_the_connected_page(self, app, client):
        page = await client.get(CONNECTED)
        assert page.status_code == 200 and page.text == SHELL
        _assert_public_headers(page)

    @pytest.mark.parametrize("reason", ["google_not_connected", "google_unavailable", "nonsense"])
    async def test_the_error_page_is_one_document_whatever_the_reason(self, app, client, reason):
        page = await client.get(ERROR_PAGE, params={"reason": reason})
        assert page.status_code == 200 and page.text == SHELL
        _assert_public_headers(page)

    async def test_the_context_names_the_bot_and_its_mark(self, app, client):
        answer = await client.get("/istota/public/api/context")
        assert answer.status_code == 200
        assert answer.json() == {"state": "ok", "bot_name": "Ada", "mark": None,
                                 "methods": app._config.web.auth, "sheet": False, "next": None}
        _assert_public_headers(answer)
