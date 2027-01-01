"""Tests for istota.webui.app — authenticated web interface."""

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

_needs_web_deps = pytest.mark.skipif(
    not _has_web_deps,
    reason="web dependencies not installed (install with: uv sync --extra web)",
)

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient

from istota.config import (
    Config,
    LocationReceiverConfig,
    SiteConfig,
    UserConfig,
    WebConfig,
    load_config,
    refresh_user_profiles_if_changed,
)


def _make_config(tmp_path, users=None, mount_path=None, web=None):
    """Build a Config for testing."""
    if users is None:
        # Modules (feeds, money, location) are on by default. Bob explicitly
        # opts out of feeds via ``disabled_modules`` so the
        # "feeds=False" assertion in TestApiMe still has a way to fire.
        users = {
            "alice": UserConfig(display_name="Alice"),
            "bob": UserConfig(
                display_name="Bob",
                disabled_modules=["feeds", "money", "location"],
            ),
        }
    from istota import db

    db.init_db(tmp_path / "istota.db")
    return Config(
        db_path=tmp_path / "istota.db",
        workspace_path=Path(mount_path) if mount_path else tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users=users,
        web=web or WebConfig(
            enabled=True,
            port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web",
            oauth2_client_secret="test-secret",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )


@pytest.fixture
def config(tmp_path):
    return _make_config(tmp_path)


def _patch_app(config):
    """Inject config and mock OAuth into the web app module."""
    import istota.webui.app as mod
    mod._config = config
    mod.app.state.istota_config = config
    mock_oauth = MagicMock()
    mock_oauth.nextcloud = MagicMock()
    mod._oauth = mock_oauth
    return mod.app


@pytest.fixture
def app(config):
    return _patch_app(config)


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


def _login_cookies(client, app):
    """Helper: perform OIDC callback and return session cookies."""
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
        "user_id": "alice",
    })


@_needs_web_deps
class TestRootRedirect:
    async def test_bare_root_redirects_to_app(self, client):
        # The UI lives under /istota; opening the bare port must land in the app
        # (matters for standalone / direct-uvicorn where no nginx rewrites /).
        resp = await client.get("/", follow_redirects=False)
        assert resp.status_code == 307
        assert resp.headers["location"] == "/istota/"


@_needs_web_deps
class TestLoginRoute:
    async def test_login_page_offers_nextcloud(self, client, app):
        resp = await client.get("/istota/public/api/context", params={"page": "login"})
        assert resp.status_code == 200
        assert resp.json()["methods"] == ["nextcloud"]

    @pytest.mark.parametrize("page", [
        "", "login", "sign-in-code", "reset", "set-password", "local",
        "mobile-approve", "mobile-complete", "error",
    ])
    async def test_the_public_shell_is_handed_no_version(self, client, app, page):
        """ISSUE-569: a signed-out page names no version or commit, since an
        exact version tells a visitor which advisories apply. The shell
        (`PublicPage.svelte`) shows only what the context hands it; its
        footer's wording is the sign-in page's vitest."""
        from istota import __version__
        from istota.build_info import RUNNING_VERSION

        resp = await client.get("/istota/public/api/context", params={"page": page})
        assert resp.status_code == 200
        assert __version__ not in resp.text
        assert RUNNING_VERSION not in resp.text
        assert not re.search(r"\bv?\d+\.\d+\.\d+", resp.text)
        assert resp.json()["mark"] is None

    async def test_login_with_go_redirects_to_oidc(self, client, app):
        import istota.webui.app as mod

        from fastapi.responses import RedirectResponse
        mock_redirect = RedirectResponse(url="https://cloud.example.com/authorize?client_id=istota-web")
        mod._oauth.nextcloud.authorize_redirect = AsyncMock(return_value=mock_redirect)

        resp = await client.get("/istota/login?go=1", follow_redirects=False)
        assert resp.status_code in (302, 307)
        mod._oauth.nextcloud.authorize_redirect.assert_called_once()


@_needs_web_deps
class TestNoServerRenderedPage:
    """Every page is the web app's (the signed-out pages spec, stage 8). The one
    `HTMLResponse` left is `public_api.shell_response`, which serves a route's
    prerendered document; `webui/app.py` builds no HTML page of its own."""

    def test_the_app_module_builds_no_html_page(self):
        from istota.webui import app as web_app
        from tests.support.drift import source_of

        source = source_of(web_app)
        assert "<!doctype" not in source.lower()
        assert "<html" not in source.lower()
        assert "HTMLResponse" not in source

    def test_the_shell_helper_is_the_one_html_response(self):
        from istota.webui import public_api
        from tests.support.drift import source_of

        source = source_of(public_api)
        assert source.count("HTMLResponse(") == 1
        assert "HTMLResponse(" in source_of(public_api.shell_response)
        assert "<!doctype" not in source.lower()

    async def test_no_build_is_plain_text_with_the_signed_out_headers(
            self, client, app, tmp_path, monkeypatch):
        from istota import __version__
        from istota.build_info import RUNNING_VERSION
        import istota.webui.app as mod
        from istota.webui import public_api

        monkeypatch.setattr(mod, "_STATIC_DIR", tmp_path / "missing")
        resp = await client.get("/istota/login")
        assert resp.status_code == 503
        assert resp.headers["content-type"].startswith("text/plain")
        assert "build the web app" in resp.text
        assert __version__ not in resp.text and RUNNING_VERSION not in resp.text
        for name, value in public_api.HEADERS.items():
            assert resp.headers[name] == value


ERROR_PAGE = "/istota/auth/error?reason="


async def _refused_to(client, resp, reason):
    """A callback failure: a 302 to the signed-out error page with ``reason``, and no session."""
    assert resp.status_code == 302
    assert resp.headers["location"] == ERROR_PAGE + reason
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert (await client.get("/istota/api/me")).status_code == 401


@_needs_web_deps
class TestCallbackRoute:
    """Every failure ends on the signed-out error page (`routes/(public)/auth/error`)
    with a fixed code, so a monitor sees 302 then 200 where it saw 400, 403 or 502."""

    async def test_callback_valid_user_sets_session(self, client, app):
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })

        resp = await client.get("/istota/callback", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/istota/"
        assert any("istota_session" in c for c in resp.headers.get_list("set-cookie"))
        assert (await client.get("/istota/api/me")).status_code == 200

    @pytest.mark.parametrize("catchall, address", [
        (False, "istota+alice@bot.example.com"), (True, "alice@bot.example.com"),
    ])
    async def test_the_contact_card_has_the_users_address(self, client, app, config, catchall, address):
        import istota.webui.app as mod

        config.email.enabled = True
        config.email.bot_email = "istota@bot.example.com"
        config.email.catchall_domain = catchall
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
        await client.get("/istota/callback", follow_redirects=False)
        assert (await client.get("/istota/api/me")).json()["contact"]["email"] == address

    @pytest.mark.parametrize("admin", [True, False])
    async def test_the_contact_card_has_the_addresses_a_briefing_reads(self, client, app, config, admin):
        import istota.webui.app as mod

        config.email.enabled = True
        config.email.bot_email = "istota@bot.example.com"
        config.email.shared_address = "shared"
        config.admin_users = {"alice" if admin else "somebody"}
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
        await client.get("/istota/callback", follow_redirects=False)
        contact = (await client.get("/istota/api/me")).json()["contact"]
        assert contact["shared_address"] == "istota+shared@bot.example.com"
        assert contact["bot_address"] == ("istota@bot.example.com" if admin else None)

    async def test_callback_unknown_user_is_sent_to_the_error_page(self, client, app):
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "unknown_person",
        })

        resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "user_not_configured")
        assert "unknown_person" not in resp.headers["location"]

    async def test_callback_falls_back_to_ocs_userinfo(self, client, app, monkeypatch):
        """When NC's OAuth2 token response omits ``user_id`` (older NC or
        custom auth backend), the callback fetches identity from the OCS
        userinfo endpoint and discards the bearer token."""
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"access_token": "abc"})
        monkeypatch.setattr(mod, "_nc_oauth2_userinfo", AsyncMock(return_value={
            "id": "alice",
            "displayname": "Alice",
        }))

        resp = await client.get("/istota/callback", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/istota/"
        mod._nc_oauth2_userinfo.assert_called_once()

    async def test_callback_userinfo_failure_is_sent_to_the_error_page(
        self, client, app, monkeypatch, caplog,
    ):
        """The plain-text "identity verification failed" (502) became a code."""
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"access_token": "abc"})
        monkeypatch.setattr(mod, "_nc_oauth2_userinfo", AsyncMock(
            side_effect=RuntimeError("upstream said <script>x</script>")))

        with caplog.at_level("WARNING", logger="istota.webui.app"):
            resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "identity_unverified")
        assert "OAuth2 userinfo fetch failed" in caplog.text

    async def test_callback_state_mismatch_is_sent_to_the_error_page(self, client, app, caplog):
        """A failed state check is a recoverable client-side condition, not a
        server fault.

        It happens whenever the session cookie carrying the OAuth ``state`` is
        not the one the callback is read with: cookies cleared mid-login, a
        bookmarked or re-submitted callback URL, or an embedded WebView handing
        the authorize hop to the system browser (a separate cookie jar). Left
        unhandled it surfaces as a bare 500 with a traceback, which says
        nothing about how to recover; the error page offers a sign-in again.
        """
        import istota.webui.app as mod
        from authlib.integrations.base_client.errors import MismatchingStateError

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(
            side_effect=MismatchingStateError()
        )

        with caplog.at_level("WARNING", logger="istota.webui.app"):
            resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "sign_in_expired")
        assert "OAuth2 callback state mismatch" in caplog.text

    async def test_callback_provider_error_is_sent_to_the_error_page(self, client, app):
        """The provider declining (e.g. the user cancels consent) comes back as
        an OAuthError too, and is equally not a server fault."""
        import istota.webui.app as mod
        from authlib.integrations.base_client.errors import OAuthError

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(
            side_effect=OAuthError(error="access_denied")
        )

        resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "sign_in_declined")

    async def test_callback_token_exchange_failure_is_sent_to_the_error_page(self, client, app):
        """A token-endpoint failure is an upstream problem, so it keeps a code of
        its own rather than collapsing into the declined one."""
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(
            side_effect=RuntimeError("connection refused")
        )

        resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "sign_in_unavailable")

    async def test_callback_failure_does_not_leak_exception_text(self, client, app):
        """Whatever the provider put in the error, it is attacker-influenceable,
        so neither the address nor the body carries it."""
        import istota.webui.app as mod
        from authlib.integrations.base_client.errors import OAuthError

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(
            side_effect=OAuthError(description="<script>alert(1)</script>")
        )

        resp = await client.get("/istota/callback", follow_redirects=False)
        await _refused_to(client, resp, "sign_in_declined")
        assert "alert(1)" not in resp.headers["location"]
        assert "alert(1)" not in resp.text

    async def test_the_old_card_renderer_is_gone(self):
        from istota.webui import app as web_app

        assert not hasattr(web_app, "_render_login_error_page")
        assert not hasattr(web_app, "_render_form_page")


@_needs_web_deps
class TestGoogleConnectRoute:
    """The connect redirect must ask Google for offline access explicitly.

    ``google_callback`` hard-rejects a token response carrying no refresh
    token (it can't refresh an hour later, so there is nothing worth
    storing) and bounces to ``?google=error``. Google only issues a refresh
    token when ``access_type=offline`` is requested, and only on the *first*
    consent for a given grant unless ``prompt=consent`` re-prompts. Without
    both, a reconnect — the normal path after widening scopes, or after a
    user revokes access in their Google account — silently returns no
    refresh token and the connect fails with no clue why.
    """

    async def _connect(self, client, app):
        import istota.webui.app as mod

        from fastapi.responses import RedirectResponse
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        await client.get("/istota/callback", follow_redirects=False)

        mod._oauth.google.authorize_redirect = AsyncMock(
            return_value=RedirectResponse(url="https://accounts.google.com/o/oauth2/auth")
        )
        resp = await client.get("/istota/google/connect", follow_redirects=False)
        return resp, mod._oauth.google.authorize_redirect

    async def test_requests_offline_access_and_reconsent(self, client, app):
        resp, redirect = await self._connect(client, app)
        assert resp.status_code in (302, 307)
        redirect.assert_called_once()
        kwargs = redirect.call_args.kwargs
        assert kwargs["access_type"] == "offline"
        assert kwargs["prompt"] == "consent"

    async def test_redirect_uri_still_passed(self, client, app):
        """The added params must not displace the callback URI."""
        _, redirect = await self._connect(client, app)
        args = redirect.call_args.args
        assert args[1] == "https://example.com/istota/google/callback"

    async def test_unauthenticated_connect_redirects_to_login(self, client, app):
        resp = await client.get("/istota/google/connect", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/istota/login?next=google-connect"


DRIVE_RO = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_FULL = "https://www.googleapis.com/auth/drive"
GMAIL_RO = "https://www.googleapis.com/auth/gmail.readonly"
CAL_RO = "https://www.googleapis.com/auth/calendar.readonly"


@_needs_web_deps
class TestGoogleScopeSelection:
    """Per-user scope selection (ISSUE-240).

    The instance ``[google_workspace] scopes`` list is a *ceiling*, not a
    request: it names what the operator's Google Cloud project has enabled.
    Each user picks a subset of that, and the connect redirect carries the
    resolved set per request rather than the registered client default.
    """

    @pytest.fixture(autouse=True)
    def _db(self, tmp_path, monkeypatch):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _cfg(self, tmp_path, ceiling=None):
        from istota.config import GoogleWorkspaceConfig

        cfg = _make_config(tmp_path)
        cfg.db_path = self._db_path
        cfg.google_workspace = GoogleWorkspaceConfig(
            enabled=True,
            client_id="cid",
            scopes=list(ceiling if ceiling is not None else [DRIVE_RO, GMAIL_RO, CAL_RO]),
        )
        return cfg

    async def _login(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def _connect(self, client, app):
        import istota.webui.app as mod
        from fastapi.responses import RedirectResponse

        mod._oauth.google.authorize_redirect = AsyncMock(
            return_value=RedirectResponse(url="https://accounts.google.com/o/oauth2/auth")
        )
        resp = await client.get("/istota/google/connect", follow_redirects=False)
        return resp, mod._oauth.google.authorize_redirect

    def _store_selection(self, selection):
        from istota import user_profiles
        user_profiles.ensure_profile(self._db_path, "alice")
        user_profiles.update_profile(self._db_path, "alice", google_scopes=selection)

    # -- connect ---------------------------------------------------------

    async def test_unset_selection_requests_the_whole_ceiling(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        await self._login(client, app)
        _, redirect = await self._connect(client, app)
        assert redirect.call_args.kwargs["scope"] == f"{DRIVE_RO} {GMAIL_RO} {CAL_RO}"

    async def test_stored_selection_narrows_the_request(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        await self._login(client, app)
        self._store_selection({"drive": "readonly", "gmail": "off", "calendar": "off"})
        _, redirect = await self._connect(client, app)
        assert redirect.call_args.kwargs["scope"] == DRIVE_RO

    async def test_selection_is_clamped_to_the_operator_ceiling(self, tmp_path, client, app):
        """A scope the Cloud project has not enabled fails at Google's end, so
        asking for more than the ceiling is never sent."""
        _patch_app(self._cfg(tmp_path, ceiling=[DRIVE_RO]))
        await self._login(client, app)
        self._store_selection({"drive": "full"})
        _, redirect = await self._connect(client, app)
        assert redirect.call_args.kwargs["scope"] == DRIVE_RO

    async def test_offline_and_reconsent_survive_the_scope_param(self, tmp_path, client, app):
        """Changing the selection means re-consent; the refresh token must
        still be issued on that reconnect."""
        _patch_app(self._cfg(tmp_path))
        await self._login(client, app)
        _, redirect = await self._connect(client, app)
        kwargs = redirect.call_args.kwargs
        assert kwargs["access_type"] == "offline"
        assert kwargs["prompt"] == "consent"
        assert redirect.call_args.args[1] == "https://example.com/istota/google/callback"

    async def test_empty_selection_never_reaches_google(self, tmp_path, client, app):
        """An empty scope string would send the user to a consent screen for
        nothing; bounce with a cause instead."""
        _patch_app(self._cfg(tmp_path))
        await self._login(client, app)
        self._store_selection({"drive": "off", "gmail": "off", "calendar": "off"})
        resp, redirect = await self._connect(client, app)
        assert resp.status_code == 302
        assert "google=no_scopes" in resp.headers["location"]
        redirect.assert_not_called()

    async def test_empty_ceiling_never_reaches_google(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path, ceiling=[]))
        await self._login(client, app)
        resp, redirect = await self._connect(client, app)
        assert resp.status_code == 302
        assert "google=no_scopes" in resp.headers["location"]
        redirect.assert_not_called()

    async def test_a_ceiling_of_only_unmapped_scopes_still_connects(
        self, tmp_path, client, app,
    ):
        """An operator running narrow scopes (drive.file, gmail.send) has no
        picker row for any of them; dropping them would take connect away
        entirely rather than narrowing it."""
        narrow = [
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/drive.file",
        ]
        _patch_app(self._cfg(tmp_path, ceiling=narrow))
        await self._login(client, app)
        resp, redirect = await self._connect(client, app)
        assert resp.status_code in (302, 307)
        assert redirect.call_args.kwargs["scope"] == " ".join(narrow)

    async def test_unmapped_ceiling_scopes_survive_a_narrowing_selection(
        self, tmp_path, client, app,
    ):
        """No picker row can turn one off, so its absence is not a choice."""
        ceiling = [DRIVE_RO, "https://www.googleapis.com/auth/gmail.send"]
        _patch_app(self._cfg(tmp_path, ceiling=ceiling))
        await self._login(client, app)
        self._store_selection({"drive": "off"})
        _, redirect = await self._connect(client, app)
        assert (
            redirect.call_args.kwargs["scope"]
            == "https://www.googleapis.com/auth/gmail.send"
        )

    # -- status ----------------------------------------------------------

    async def test_status_reports_the_offered_ceiling(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.get("/istota/api/google/status", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is True
        assert body["connected"] is False
        offered = {o["service"]: o["max_level"] for o in body["offered"]}
        assert offered["drive"] == "readonly"
        # Not in the ceiling: "this instance does not offer it", which the UI
        # must render differently from "you have not granted it".
        assert offered["chat"] == "off"

    async def test_status_shows_granted_scopes_grouped_by_service(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_FULL, CAL_RO]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["connected"] is True
        granted = {g["service"]: g for g in body["granted"]}
        assert granted["drive"]["level"] == "full"
        assert granted["calendar"]["level"] == "readonly"
        assert "gmail" not in granted

    async def test_status_flags_a_grant_narrower_than_the_current_request(
        self, tmp_path, client, app,
    ):
        """The state that produces confusing task failures: the config moved,
        the grant did not."""
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["missing_scopes"] == [GMAIL_RO, CAL_RO]

    async def test_status_reports_no_shortfall_when_the_grant_matches(
        self, tmp_path, client, app,
    ):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO, GMAIL_RO, CAL_RO]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["missing_scopes"] == []

    async def test_status_surfaces_an_unrecognised_granted_scope(self, tmp_path, client, app):
        """The map lags a hand-edited config; a granted scope is never hidden."""
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO, "https://www.googleapis.com/auth/tasks"]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["unrecognized_scopes"] == ["https://www.googleapis.com/auth/tasks"]

    async def test_status_survives_a_rotated_secret_key(self, tmp_path, client, app, monkeypatch):
        """The scope read is decryption-free by design — a stale key must not
        blank the display on a row that still exists."""
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO]),
            )
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["connected"] is True
        assert [g["service"] for g in body["granted"]] == ["drive"]

    async def test_status_when_the_instance_has_google_disabled(self, tmp_path, client, app):
        cfg = self._cfg(tmp_path)
        cfg.google_workspace.enabled = False
        _patch_app(cfg)
        cookies = await self._login(client, app)
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["enabled"] is False
        assert body["connected"] is False
        assert body["offered"] == []

    async def test_status_names_the_scopes_no_picker_row_covers(
        self, tmp_path, client, app,
    ):
        ceiling = [DRIVE_RO, "https://www.googleapis.com/auth/gmail.send"]
        _patch_app(self._cfg(tmp_path, ceiling=ceiling))
        cookies = await self._login(client, app)
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["unoffered_scopes"] == ["https://www.googleapis.com/auth/gmail.send"]

    async def test_status_ignores_google_boilerplate_in_the_grant(
        self, tmp_path, client, app,
    ):
        """openid/userinfo ride along on any OIDC-discovered grant and are
        never requested back, so counting them as "extra" would pin a
        reconnect banner that reconnecting cannot clear."""
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO, GMAIL_RO, CAL_RO, "openid",
                            "https://www.googleapis.com/auth/userinfo.email"]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["extra_scopes"] == []
        assert body["unrecognized_scopes"] == []
        assert body["withheld_scopes"] == []

    async def test_status_names_granted_scopes_the_ceiling_withholds(
        self, tmp_path, client, app,
    ):
        """ISSUE-1207: a grant made before the operator narrowed the ceiling is
        narrowed for tasks, and the card says which scopes no longer work."""
        from istota import db
        _patch_app(self._cfg(tmp_path, ceiling=[DRIVE_RO]))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO, GMAIL_RO, "openid"]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["withheld_scopes"] == [GMAIL_RO]
        assert body["nothing_allowed"] is False

        _patch_app(self._cfg(tmp_path, ceiling=[CAL_RO]))
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["nothing_allowed"] is True

    async def test_status_clamps_a_selection_the_ceiling_no_longer_allows(
        self, tmp_path, client, app,
    ):
        """The picker's option list is truncated at the ceiling, so reporting
        the raw stored level would hand the control a value it cannot show."""
        _patch_app(self._cfg(tmp_path, ceiling=[DRIVE_RO]))
        cookies = await self._login(client, app)
        self._store_selection({"drive": "full"})
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["selection"]["drive"] == "readonly"
        # …and the stored value is left alone, so re-widening the ceiling
        # restores the user's original intent rather than their clamped one.
        from istota import user_profiles
        assert user_profiles.get_profile(self._db_path, "alice").google_scopes == {
            "drive": "full",
        }

    async def test_status_surfaces_a_db_failure_rather_than_reporting_disconnected(
        self, tmp_path, client, app,
    ):
        """A transient read failure used to render as "Not connected", which
        invites the user to redo a consent flow they do not need."""
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with patch("istota.db.get_google_scopes", side_effect=sqlite3.OperationalError("locked")):
            with pytest.raises(sqlite3.OperationalError):
                await client.get("/istota/api/google/status", cookies=cookies)

    async def test_status_reports_a_token_google_refused(self, tmp_path, client, app):
        # ISSUE-1125: the row stays, so the grant is still shown beside the refusal.
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00", json.dumps([DRIVE_RO]),
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["refused"] is False
        with db.get_db(self._db_path) as conn:
            db.mark_google_token_refused(
                conn, "alice", "Token has been expired or revoked.",
                sealed_refresh_token=db.get_google_token(conn, "alice")["sealed_refresh_token"],
            )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["connected"] is True and body["refused"] is True
        assert [g["service"] for g in body["granted"]] == ["drive"]

    async def test_disconnect_closes_the_reconnect_notice(self, tmp_path, client, app):
        from istota import db
        from istota.notifications.resolvers import connected_service
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00", json.dumps([DRIVE_RO]),
            )
            db.mark_google_token_refused(
                conn, "alice", "revoked",
                sealed_refresh_token=db.get_google_token(conn, "alice")["sealed_refresh_token"],
            )
            connected_service.write(conn, "alice", service="google")
            conn.commit()
        resp = await client.delete(
            "/istota/api/google/disconnect", cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 200 and resp.json()["was_connected"] is True
        with db.get_db(self._db_path) as conn:
            state, by = conn.execute(
                "SELECT state, resolved_by FROM notifications WHERE source = 'connected_service'"
            ).fetchone()
        assert (state, by) == ("resolved", "disconnect")

    async def test_disconnect_discards_pending_gmail_drafts(self, tmp_path, client, app):
        # A held Gmail draft has no account row to outlive; with the
        # connection gone nothing could ever send it.
        from istota import db
        from istota.mail import drafts
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        held = {
            "task_id": None, "room_token": None, "to_addrs": ["dana@example.org"],
            "cc_addrs": [], "bcc_addrs": [], "subject": "s", "body": "b", "html": False,
            "in_reply_to": None, "references": None, "attachments": [],
            "origin_target": None, "hold_reason": "untrusted_recipient",
        }
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00", json.dumps([DRIVE_RO]),
            )
            gmail = drafts.hold(conn, user_id="alice", account_backend="gmail_api", **held)
            bot = drafts.hold(conn, user_id="alice", **held)
            bobs = drafts.hold(conn, user_id="bob", account_backend="gmail_api", **held)
            conn.commit()
        resp = await client.delete(
            "/istota/api/google/disconnect", cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 200 and resp.json()["was_connected"] is True
        with db.get_db(self._db_path) as conn:
            assert drafts.get(conn, gmail).status == "discarded"
            assert drafts.get(conn, bot).status == "pending"
            assert drafts.get(conn, bobs).status == "pending"
            assert db.get_google_scopes(conn, "alice") is None

    async def test_status_requires_auth(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        resp = await client.get("/istota/api/google/status")
        assert resp.status_code == 401

    async def test_status_selection_defaults_to_the_ceiling(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["selection_set"] is False
        assert body["selection"] == {
            "drive": "readonly", "gmail": "readonly", "calendar": "readonly",
            "sheets": "off", "docs": "off", "chat": "off", "contacts": "off",
        }

    # -- saving the selection --------------------------------------------

    async def test_put_scopes_stores_the_selection(self, tmp_path, client, app):
        from istota import user_profiles
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "readonly", "gmail": "off", "calendar": "off"}},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 200
        stored = user_profiles.get_profile(self._db_path, "alice").google_scopes
        assert stored == {"drive": "readonly", "gmail": "off", "calendar": "off"}

    async def test_put_scopes_drops_unknown_services(self, tmp_path, client, app):
        from istota import user_profiles
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "full", "dropbox": "full", "gmail": "sideways"}},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert user_profiles.get_profile(self._db_path, "alice").google_scopes == {
            "drive": "full",
        }

    async def test_put_scopes_reports_the_resolved_request(self, tmp_path, client, app):
        """The response tells the card what a reconnect would now ask for."""
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "full", "gmail": "off", "calendar": "off"}},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        # Clamped: the ceiling only offers read-only Drive.
        assert resp.json()["requested_scopes"] == [DRIVE_RO]

    async def test_put_scopes_rejects_a_non_object_selection(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": ["drive"]},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_put_scopes_refuses_when_the_instance_has_google_off(
        self, tmp_path, client, app,
    ):
        cfg = self._cfg(tmp_path)
        cfg.google_workspace.enabled = False
        _patch_app(cfg)
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "readonly"}},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 409

    async def test_put_scopes_requires_auth(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {}},
            headers={"Origin": "https://example.com"},
        )
        assert resp.status_code == 401

    async def test_put_scopes_rejects_a_cross_origin_write(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "readonly"}},
            cookies=cookies,
            headers={"Origin": "https://evil.example"},
        )
        assert resp.status_code == 403

    async def test_saving_does_not_disturb_an_existing_grant(self, tmp_path, client, app):
        """Changing the selection needs a reconnect — it must not silently
        revoke or rewrite what the user already granted."""
        from istota import db
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login(client, app)
        with db.get_db(self._db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2099-01-01T00:00:00+00:00",
                json.dumps([DRIVE_RO, GMAIL_RO, CAL_RO]),
            )
        await client.put(
            "/istota/api/google/scopes",
            json={"selection": {"drive": "readonly", "gmail": "off", "calendar": "off"}},
            cookies=cookies,
            headers={"Origin": "https://example.com"},
        )
        body = (await client.get("/istota/api/google/status", cookies=cookies)).json()
        assert body["connected"] is True
        assert {g["service"] for g in body["granted"]} == {"drive", "gmail", "calendar"}
        # …but the card can now say the grant is wider than the request.
        assert body["extra_scopes"] == [GMAIL_RO, CAL_RO]


@_needs_web_deps
class TestUnauthenticatedAccess:
    async def test_api_me_returns_401(self, client):
        resp = await client.get("/istota/api/me")
        assert resp.status_code == 401

    async def test_api_feeds_returns_401(self, client):
        resp = await client.get("/istota/api/feeds")
        assert resp.status_code == 401


@_needs_web_deps
class TestApiMe:
    async def test_returns_user_info_with_feeds(self, client, app):
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        login_resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = login_resp.cookies

        resp = await client.get("/istota/api/me", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["username"] == "alice"
        # NC's built-in OAuth2 inlines user_id but not display_name; the
        # callback falls back to username when no OCS roundtrip happens.
        assert data["display_name"] == "alice"
        assert data["bot_name"] == "Istota"
        assert data["features"]["feeds"] is True

    async def test_returns_no_feeds_for_user_without_feeds_resource(self, client, app):
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "bob",
        })
        login_resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = login_resp.cookies

        resp = await client.get("/istota/api/me", cookies=cookies)
        assert resp.status_code == 200
        data = resp.json()
        assert data["features"]["feeds"] is False

    @pytest.mark.parametrize("mode,expected", [("local", True), ("none", False), ("nextcloud", True), ("drive", True), ("gmail", False)])
    async def test_workspace_feature(self, client, config, mode, expected):
        from istota import db
        import istota.webui.app as mod

        config.relics.enabled = False
        if mode == "nextcloud":
            # The mounted shape as load_config builds it: the mount is the workspace.
            config.nextcloud.url = "https://cloud.example.com"
            config.workspace_mount_path = config.workspace_path
        elif mode != "local":
            config.workspace_path = None
        if mode in {"drive", "gmail"}:
            config.google_workspace.enabled = True
            scope = f"https://www.googleapis.com/auth/{mode}.readonly"
            with db.get_db(config.db_path) as conn:
                conn.execute("INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, token_expiry, scopes) VALUES (?, ?, ?, ?, ?)",
                             ("alice", "test-access", "test-refresh", "2099-01-01", json.dumps([scope])))
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
        login = await client.get("/istota/callback", follow_redirects=False)
        response = await client.get("/istota/api/me", cookies=login.cookies)
        assert response.status_code == 200
        assert response.json()["features"]["workspace"] is expected
        # With OCM and relics off, the Files page is offered exactly where a workspace or a connection is.
        assert response.json()["features"]["files"] is expected
        config.relics.enabled = True
        response = await client.get("/istota/api/me", cookies=login.cookies)
        assert response.json()["features"]["files"] is True

    async def test_workspace_router_mounted(self, client):
        import istota.webui.app as mod

        assert (await client.get("/istota/api/workspace/places")).status_code == 401
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
        login = await client.get("/istota/callback", follow_redirects=False)
        response = await client.get("/istota/api/workspace/places", cookies=login.cookies)
        assert response.status_code == 200
        assert any(p["id"] == "home" for p in response.json()["places"])


@_needs_web_deps
class TestSanitizeHtml:
    def test_strips_disallowed_tags(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<div><script>alert(1)</script><p>Hello</p></div>')
        assert "<script>" not in result
        assert "<p>Hello</p>" in result

    def test_preserves_allowed_tags(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<p><strong>Bold</strong> and <em>italic</em></p>')
        assert "<strong>" in result
        assert "<em>" in result

    def test_strips_event_handler_attributes(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<p onmouseover="alert(1)">text</p>')
        assert "onmouseover" not in result
        assert "<p>" in result
        assert "text" in result

    def test_strips_event_handler_on_blockquote(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<blockquote onclick="alert(1)">quote</blockquote>')
        assert "onclick" not in result
        assert "<blockquote>" in result

    def test_strips_style_attribute(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<b style="color:red">bold</b>')
        assert "style" not in result
        assert "<b>" in result

    def test_blocks_javascript_href(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<a href="javascript:alert(1)">click</a>')
        assert "javascript" not in result
        assert "<a>" in result

    def test_blocks_javascript_href_case_insensitive(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<a href="JaVaScRiPt:alert(1)">click</a>')
        assert "javascript" not in result.lower()

    def test_allows_https_href(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<a href="https://example.com">link</a>')
        assert 'href="https://example.com"' in result

    def test_allows_mailto_href(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<a href="mailto:user@example.com">email</a>')
        assert "mailto:" in result

    def test_blocks_data_href(self):
        from istota.webui.app import _sanitize_html
        result = _sanitize_html('<a href="data:text/html,<script>alert(1)</script>">click</a>')
        assert "data:" not in result


@_needs_web_deps
class TestLogout:
    async def test_logout_clears_session(self, client, app):
        import istota.webui.app as mod

        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        login_resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = login_resp.cookies

        resp = await client.post("/istota/logout", cookies=cookies, headers={"origin": "https://example.com"})
        assert resp.status_code == 200

        # Session cleared — API should return 401
        resp = await client.get("/istota/api/me", cookies=resp.cookies)
        assert resp.status_code == 401


@_needs_web_deps
class TestCsrfOriginCheck:
    """Tests for Origin header CSRF protection on state-changing endpoints."""

    async def _login(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        login_resp = await client.get("/istota/callback", follow_redirects=False)
        return login_resp.cookies

    async def test_put_without_origin_returns_403(self, client, app):
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
        )
        assert resp.status_code == 403

    async def test_put_with_wrong_origin_returns_403(self, client, app):
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
            headers={"origin": "https://evil.com"},
        )
        assert resp.status_code == 403

    async def test_put_with_correct_origin_allowed(self, client, app):
        cookies = await self._login(client, app)
        # May succeed or fail downstream depending on whether the user's feeds
        # workspace exists, but must not be rejected at the CSRF gate.
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code != 403

    @pytest.mark.parametrize("origin", [
        "http://example.com",
        "https://example.com:8088",
        "http://example.com:8088",
    ])
    async def test_a_sibling_origin_on_the_hostname_is_refused(self, client, app, origin):
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
            headers={"origin": origin},
        )
        assert resp.status_code == 403

    @pytest.mark.parametrize("hostname, host, origin, allowed", [
        # `local` ingress publishes on 8080 when the hostname names no port.
        ("localhost", "localhost:8080", "http://localhost:8080", True),
        ("localhost", "localhost:8080", "http://localhost:9999", False),
        ("localhost", "localhost:8080", "https://localhost:8080", False),
        ("localhost:8181", "localhost:8181", "http://localhost:8181", True),
        ("localhost:8181", "localhost:9999", "http://localhost:9999", False),
    ])
    async def test_a_loopback_install_answers_only_its_own_port(
        self, client, app, monkeypatch, hostname, host, origin, allowed,
    ):
        import istota.webui.app as mod
        cookies = await self._login(client, app)
        monkeypatch.setattr(mod._config.site, "hostname", hostname)
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
            headers={"origin": origin, "host": host},
        )
        assert (resp.status_code != 403) is allowed

    @pytest.mark.parametrize("origin, host, allowed", [
        ("http://istota.test:8080", "istota.test:8080", True),
        ("https://istota.test", "istota.test", True),
        ("http://istota.test", "127.0.0.1:8080", True),
        ("http://istota.test:9999", "istota.test:8080", False),
        ("https://attacker.example", "istota.test", False),
    ])
    async def test_plain_http_cookies_widen_the_scheme_not_the_port(
        self, client, app, monkeypatch, origin, host, allowed,
    ):
        import istota.webui.app as mod
        cookies = await self._login(client, app)
        monkeypatch.setattr(mod, "_https_only", False)
        monkeypatch.setattr(mod._config.site, "hostname", "istota.test")
        resp = await client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [1], "status": "read"},
            cookies=cookies,
            headers={"origin": origin, "host": host},
        )
        assert (resp.status_code != 403) is allowed

    async def test_empty_hostname_returns_403(self, client, app):
        """When site.hostname is empty and Host header is missing, CSRF check must reject."""
        import istota.webui.app as mod
        cookies = await self._login(client, app)
        # Clear hostname after login to test CSRF with no hostname
        original = mod._config.site.hostname
        mod._config.site.hostname = ""
        try:
            resp = await client.put(
                "/istota/api/feeds/entries/batch",
                json={"entry_ids": [1], "status": "read"},
                cookies=cookies,
                headers={"origin": "https://evil.com", "host": ""},
            )
            assert resp.status_code == 403
        finally:
            mod._config.site.hostname = original


@_needs_web_deps
class TestSessionRotation:
    """Test that session is cleared before writing user info on login."""

    async def test_callback_clears_session_before_login(self, client, app):
        import istota.webui.app as mod

        # Set pre-existing session data (simulating a pre-login session)
        # First, make a request to establish a session with some data
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = resp.cookies

        # Log in again as bob — old session data should be cleared
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "bob",
        })
        resp = await client.get("/istota/callback", cookies=cookies, follow_redirects=False)
        cookies = resp.cookies

        resp = await client.get("/istota/api/me", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json()["username"] == "bob"


@_needs_web_deps
class TestAdminStats:
    """Phase 1 admin dashboard endpoint."""

    def _config_with_admin(self, tmp_path):
        from istota import db
        config = _make_config(tmp_path)
        config.db_path = tmp_path / "istota.db"
        config.admin_users = {"alice"}
        db.init_db(config.db_path)
        return config

    async def _login(self, client, username):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": username,
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_me_includes_is_admin(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/me", cookies=cookies)
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_admin"] is True
            assert data["features"]["admin"] is True

    async def test_me_non_admin(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "bob")
            resp = await client.get("/istota/api/me", cookies=cookies)
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_admin"] is False
            assert data["features"]["admin"] is False

    async def test_admin_stats_requires_auth(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            resp = await client.get("/istota/api/admin/stats")
            assert resp.status_code == 401

    async def test_admin_stats_forbidden_for_non_admin(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "bob")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.status_code == 403

    async def test_admin_stats_empty_db(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.status_code == 200
            data = resp.json()

            assert "system" in data
            from istota.build_info import RUNNING_VERSION
            # ISSUE-569: the commit-bearing label, not the bare pyproject version.
            assert data["system"]["version"] == RUNNING_VERSION
            assert data["system"]["python_version"]
            assert isinstance(data["system"]["uptime_seconds"], int)
            assert data["system"]["db_size_bytes"] >= 0

            assert isinstance(data["users"], list)
            usernames = {u["username"] for u in data["users"]}
            assert {"alice", "bob"}.issubset(usernames)
            alice_row = next(u for u in data["users"] if u["username"] == "alice")
            assert alice_row["is_admin"] is True
            assert alice_row["tasks_total"] == 0

            assert data["scheduler"]["jobs_total"] == 0
            assert data["tasks"]["total"] == 0
            assert "storage" in data
            assert "modules" in data

            # Usage rides the same payload. Present and empty rather than
            # absent, so the frontend has one shape to render either way.
            assert "usage" in data
            assert data["usage"]["totals_24h"]["rows"] == 0
            assert data["usage"]["totals_24h"]["cost_by_basis"] == {}
            # And on the user rows, beside the task counts.
            assert alice_row["usage_tokens_24h"] == 0
            assert alice_row["usage_cost_24h"] == {}
            assert alice_row["usage_avg_initial_context"] is None

    async def test_admin_stats_aggregates_tasks(self, tmp_path):
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "task one", "alice", source_type="talk")
            db.create_task(conn, "task two", "alice", source_type="email")
            db.create_task(conn, "task three", "bob", source_type="talk")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.status_code == 200
            data = resp.json()

            assert data["tasks"]["total"] == 3
            assert data["tasks"]["last_24h"] == 3
            assert data["tasks"]["by_source"]["talk"] == 2
            assert data["tasks"]["by_source"]["email"] == 1

            alice_row = next(u for u in data["users"] if u["username"] == "alice")
            assert alice_row["tasks_total"] == 2
            assert alice_row["tasks_last_24h"] == 2
            bob_row = next(u for u in data["users"] if u["username"] == "bob")
            assert bob_row["tasks_total"] == 1

    async def test_admin_stats_user_source_breakdown(self, tmp_path):
        """Per-user 24h breakdown must split by source_type so module pollers
        don't mask interactive activity."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "talk 1", "alice", source_type="talk")
            db.create_task(conn, "talk 2", "alice", source_type="talk")
            db.create_task(conn, "email 1", "alice", source_type="email")
            for _ in range(20):
                db.create_task(conn, "tick", "alice", source_type="scheduled")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            alice = next(u for u in data["users"] if u["username"] == "alice")

            assert alice["tasks_by_source_24h"]["talk"]["count"] == 2
            assert alice["tasks_by_source_24h"]["email"]["count"] == 1
            assert alice["tasks_by_source_24h"]["scheduled"]["count"] == 20

            assert alice["tasks_interactive_24h"] == 3
            assert alice["tasks_automated_24h"] == 20
            assert alice["tasks_failed_24h"] == 0

    async def test_admin_stats_user_failures_per_source(self, tmp_path):
        """Per-user failed counts must aggregate across source_types."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            t_talk = db.create_task(conn, "talk fail", "alice", source_type="talk")
            t_sched = db.create_task(conn, "sched fail", "alice", source_type="scheduled")
            db.create_task(conn, "talk ok", "alice", source_type="talk")
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id IN (?, ?)",
                         (t_talk, t_sched))
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            alice = next(u for u in data["users"] if u["username"] == "alice")
            assert alice["tasks_failed_24h"] == 2
            assert alice["tasks_by_source_24h"]["talk"]["failed"] == 1
            assert alice["tasks_by_source_24h"]["scheduled"]["failed"] == 1

    async def test_admin_stats_interactive_vs_automated_split(self, tmp_path):
        """Headline must split interactive (talk/email/cli/tasks_file) from
        automated (scheduled/briefing/heartbeat/subtask)."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "talk 1", "alice", source_type="talk")
            db.create_task(conn, "email 1", "alice", source_type="email")
            for _ in range(10):
                db.create_task(conn, "tick", "alice", source_type="scheduled")
            db.create_task(conn, "brief", "alice", source_type="briefing")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            tasks = resp.json()["tasks"]
            assert tasks["interactive_24h"] == 2
            assert tasks["automated_24h"] == 11

    async def test_admin_stats_unknown_sources_classified_as_automated(self, tmp_path):
        """``interactive_24h + automated_24h`` must equal ``last_24h``.

        Unrecognized ``source_type`` values used to land in an ``other``
        bucket excluded from both interactive and automated counters,
        which silently undercounted the headline split. Pin the invariant
        so adding a future source_type without updating the classifier
        doesn't quietly drift the headline.
        """
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "talk", "alice", source_type="talk")
            db.create_task(conn, "sched", "alice", source_type="scheduled")
            db.create_task(conn, "future thing", "alice", source_type="totally_new_kind")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            tasks = resp.json()["tasks"]
            assert tasks["interactive_24h"] + tasks["automated_24h"] == tasks["last_24h"]
            assert tasks["interactive_24h"] == 1
            assert tasks["automated_24h"] == 2  # scheduled + unrecognized

    async def test_admin_stats_no_model_tasks_counted_apart(self, tmp_path):
        """Command and skill tasks leave the automated figure for their own.

        The feed poller is a `skill` task every five minutes per user; counted
        as automated it buried the scheduled prompts and briefings."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "talk", "alice", source_type="talk")
            db.create_task(conn, "digest", "alice", source_type="scheduled")
            db.create_task(conn, "brief", "alice", source_type="briefing")
            for _ in range(5):
                db.create_task(
                    conn, "", "alice", source_type="scheduled",
                    skill="feeds", skill_args='["run-scheduled"]',
                )
            db.create_task(
                conn, "", "alice", source_type="scheduled", command="echo hi",
            )

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            tasks = data["tasks"]
            assert tasks["automated_24h"] == 2
            assert tasks["no_model_24h"] == 6
            assert tasks["interactive_24h"] == 1
            assert (
                tasks["interactive_24h"] + tasks["automated_24h"]
                + tasks["no_model_24h"] == tasks["last_24h"]
            )
            assert tasks["by_source"]["scheduled"] == 7

            alice = next(u for u in data["users"] if u["username"] == "alice")
            assert alice["tasks_automated_24h"] == 2
            assert alice["tasks_no_model_24h"] == 6
            assert alice["tasks_interactive_24h"] == 1
            assert alice["tasks_by_source_24h"]["scheduled"]["count"] == 7

    async def test_admin_stats_failed_count_and_per_source(self, tmp_path):
        """Tasks card must surface both failed_24h and per-source failures."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            t_talk_fail = db.create_task(conn, "talk fail", "alice", source_type="talk")
            t_sched_fail_a = db.create_task(conn, "sched fail a", "alice", source_type="scheduled")
            t_sched_fail_b = db.create_task(conn, "sched fail b", "bob", source_type="scheduled")
            db.create_task(conn, "ok", "alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status = 'failed' WHERE id IN (?, ?, ?)",
                (t_talk_fail, t_sched_fail_a, t_sched_fail_b),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            tasks = resp.json()["tasks"]
            assert tasks["failed_24h"] == 3
            assert tasks["failed_by_source_24h"]["talk"] == 1
            assert tasks["failed_by_source_24h"]["scheduled"] == 2

    async def test_admin_stats_user_avg_duration_per_source(self, tmp_path):
        """Per-user avg duration must be reported per source_type."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            t_talk = db.create_task(conn, "talk", "alice", source_type="talk")
            t_sched = db.create_task(conn, "sched", "alice", source_type="scheduled")
            conn.execute(
                "UPDATE tasks SET status='completed', "
                "started_at='2026-05-06 12:00:00', completed_at='2026-05-06 12:00:30' "
                "WHERE id = ?",
                (t_talk,),
            )
            conn.execute(
                "UPDATE tasks SET status='completed', "
                "started_at='2026-05-06 12:00:00', completed_at='2026-05-06 12:00:02' "
                "WHERE id = ?",
                (t_sched,),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            alice = next(u for u in data["users"] if u["username"] == "alice")
            assert alice["tasks_by_source_24h"]["talk"]["avg_duration_seconds"] == pytest.approx(30.0, abs=0.5)
            assert alice["tasks_by_source_24h"]["scheduled"]["avg_duration_seconds"] == pytest.approx(2.0, abs=0.5)

    async def test_me_admin_fails_closed_when_admins_unset(self, tmp_path):
        """Empty ``admin_users`` set must NOT grant admin via the web UI.

        ``Config.is_admin`` returns True for everyone when the admins file
        is missing (back-compat for sandbox/skill checks). The web admin
        dashboard requires an explicit allowlist — fail closed.
        """
        config = self._config_with_admin(tmp_path)
        config.admin_users = set()
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/me", cookies=cookies)
            assert resp.status_code == 200
            data = resp.json()
            assert data["is_admin"] is False
            assert data["features"]["admin"] is False

            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.status_code == 403

    async def test_admin_stats_error_rate_uses_terminal_states(self, tmp_path):
        """A quiet day with one failure and pending work must not read 100%."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            t1 = db.create_task(conn, "ok 1", "alice", source_type="talk")
            t2 = db.create_task(conn, "ok 2", "alice", source_type="talk")
            t3 = db.create_task(conn, "fail", "alice", source_type="talk")
            db.create_task(conn, "pending", "alice", source_type="talk")  # pending
            db.create_task(conn, "running", "alice", source_type="talk")  # pending → no terminal
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id IN (?, ?)", (t1, t2))
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (t3,))
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            # 1 failed / (2 completed + 1 failed) = 0.3333… not 0.2 (1/5)
            assert data["tasks"]["error_rate_24h"] == pytest.approx(0.3333, rel=1e-3)

    async def test_admin_stats_error_rate_zero_terminal_tasks(self, tmp_path):
        """All-pending day must not crash on zero division."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "pending 1", "alice", source_type="talk")
            db.create_task(conn, "pending 2", "alice", source_type="talk")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            assert data["tasks"]["error_rate_24h"] == 0.0

    async def _admin_system(self, config):
        transport = ASGITransport(app=_patch_app(config))
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            return resp.json()["system"]

    @staticmethod
    def _loop_seen(config, age_seconds):
        """The daemon's own record, with its stamp moved back."""
        from istota import db, doctor

        doctor.record_loop_alive(config)
        at = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        with db.get_db(config.db_path) as conn:
            row = db.shared_kv_get(conn, doctor.REPORT_NAMESPACE, doctor._LOOP_KEY)
            value = json.dumps({**json.loads(row["value"]), "at": at})
            db.shared_kv_set(conn, doctor.REPORT_NAMESPACE, doctor._LOOP_KEY, value, "daemon")
        return at

    @pytest.mark.parametrize("old_task", [True, False])
    async def test_admin_scheduler_is_healthy_on_an_idle_install(self, tmp_path, old_task):
        """#1536: the badge read the last task's time, so an install with
        nothing to do showed a running daemon as Stale."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        if old_task:
            with db.get_db(config.db_path) as conn:
                tid = db.create_task(conn, "old", "alice", source_type="talk")
                conn.execute("UPDATE tasks SET status = 'completed', "
                             "updated_at = '2026-01-01 00:00:00' WHERE id = ?", (tid,))
        at = self._loop_seen(config, 20)

        system = await self._admin_system(config)
        assert system["scheduler_healthy"] is True
        assert system["last_scheduler_run"] == at

    async def test_admin_scheduler_is_stale_when_only_tasks_are_fresh(self, tmp_path):
        """#1536: a message sent to a dead daemon inserts a task and must not
        renew the badge."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        at = self._loop_seen(config, 3600)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "unclaimed", "alice", source_type="web")

        system = await self._admin_system(config)
        assert system["scheduler_healthy"] is False
        assert system["last_scheduler_run"] == at

    async def test_admin_scheduler_is_stale_with_no_record(self, tmp_path):
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            db.create_task(conn, "unclaimed", "alice", source_type="web")

        system = await self._admin_system(config)
        assert system["scheduler_healthy"] is False
        assert system["last_scheduler_run"] is None

    @pytest.mark.parametrize("stall_seconds, age, healthy", [
        (180, 200, True),   # a pass just short of the watchdog's stall, plus a write interval
        (180, 300, False),
        (900, 800, True),
        (0, 200, True),     # the watchdog is off; the default still bounds the badge
        (0, 300, False),
    ])
    async def test_admin_scheduler_allows_a_pass_under_the_stall_threshold(
        self, tmp_path, stall_seconds, age, healthy,
    ):
        config = self._config_with_admin(tmp_path)
        config.scheduler.loop_stall_alert_seconds = stall_seconds
        self._loop_seen(config, age)
        assert (await self._admin_system(config))["scheduler_healthy"] is healthy

    async def test_admin_stats_timestamps_normalized_to_iso_z(self, tmp_path):
        """Backend must emit a single canonical timestamp shape."""
        from istota import db, doctor
        config = self._config_with_admin(tmp_path)
        doctor.record_loop_alive(config)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "task", "alice", source_type="talk")
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, "
                "enabled, last_run_at, last_success_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("alice", "j", "* * * * *", "p", 1,
                 "2026-05-04 12:00:00", "2026-05-04 11:45:00"),
            )
            conn.commit()
            assert tid > 0

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()

            iso_re = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
            assert re.match(iso_re, data["system"]["last_scheduler_run"])
            alice_row = next(u for u in data["users"] if u["username"] == "alice")
            assert re.match(iso_re, alice_row["last_active"])
            job = data["scheduler"]["jobs"][0]
            assert re.match(iso_re, job["last_run_at"])
            assert re.match(iso_re, job["last_success_at"])

    async def test_admin_stats_storage_backups(self, tmp_path):
        """Storage card reports db_backup's own snapshots (ISSUE-708).

        Two real runs on two days: the count is the dated snapshot dirs, the
        timestamp is the last-run record db_backup persists.
        """
        from datetime import datetime, timezone

        from istota.maintenance import db_backup
        config = self._config_with_admin(tmp_path)
        db_backup.backup_databases(config, today="2026-05-04")
        db_backup.backup_databases(config, today="2026-05-05")
        recorded = db_backup.last_backup_time(config)
        assert recorded > 0
        expected = datetime.fromtimestamp(recorded, tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.json()["storage"]["last_backup"] == expected
            resp = await client.get("/istota/api/admin/stats/backups", cookies=cookies)
            assert resp.json() == {"count": 2}

    async def test_admin_stats_storage_backups_none_taken(self, tmp_path):
        """No good snapshot → zero count, null timestamp. An empty dated dir
        from a failed run does not count, and the deleted Ansible role's
        ``backups/{daily,weekly}/*.db.gz`` layout is not read any more."""
        from istota.maintenance import db_backup
        config = self._config_with_admin(tmp_path)
        # A run that snapshots nothing still leaves its (empty) dated dir.
        import dataclasses
        nothing_to_back_up = dataclasses.replace(
            config, db_path=tmp_path / "absent" / "istota.db", users={})
        db_backup.backup_databases(nothing_to_back_up, today="2026-05-04")
        assert (db_backup.backup_destination(config) / "2026-05-04").is_dir()
        legacy = config.db_path.parent / "backups" / "daily"
        legacy.mkdir(parents=True)
        (legacy / "istota-2026-05-03_020000.db.gz").write_bytes(b"x")
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            assert resp.json()["storage"]["last_backup"] is None
            resp = await client.get("/istota/api/admin/stats/backups", cookies=cookies)
            assert resp.json() == {"count": 0}

    async def test_admin_stats_backups_with_the_mount_gone_is_no_answer(self, tmp_path):
        """A lost mount leaves an empty mountpoint behind, which would count as
        zero and put "0 backups" over the page's last good figure."""
        config = self._config_with_admin(tmp_path)
        config.workspace_mount_path = config.workspace_path
        config.workspace_path.mkdir(parents=True, exist_ok=True)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats/backups", cookies=cookies)
            assert resp.status_code == 503

    def test_admin_stats_says_when_the_module_figures_failed(self, tmp_path):
        import istota.webui.app as mod

        config = self._config_with_admin(tmp_path)
        _patch_app(config)
        with patch.object(
            mod, "_admin_modules_section",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            payload = mod._gather_admin_stats()
        assert payload["modules"] == {}
        assert payload["error"] == "database is locked"

    def test_admin_stats_waits_on_nothing_slow(self, tmp_path, monkeypatch):
        """The first payload looks at nothing below the workspace mount, makes
        no request for the plan limits, decrypts nothing, and opens the
        framework database a fixed number of times however many users there are.
        """
        from istota.credentials import store
        from istota.maintenance import db_backup
        from istota.usage import subscription

        config = self._config_with_admin(tmp_path)
        for n in range(6):
            config.users[f"user{n}"] = UserConfig(display_name=f"User {n}")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "k" * 40)
        store.set_secret(config.db_path, "alice", "feeds", "tumblr_api_key", "abc")

        called: list[str] = []

        def _recorder(name, result):
            def _record(*args, **kwargs):
                called.append(name)
                return result
            return _record

        monkeypatch.setattr(db_backup, "snapshot_count", _recorder("backups", 0))
        monkeypatch.setattr(subscription, "get_snapshot", _recorder("plan", None))
        monkeypatch.setattr(store, "get_secret", _recorder("secret", None))

        opened: list[str] = []
        real_connect = sqlite3.connect

        def _spy(target, *args, **kwargs):
            if str(config.db_path) in str(target):
                opened.append(str(target))
            return real_connect(target, *args, **kwargs)

        config.workspace_mount_path = config.workspace_path
        below_mount = f"{config.workspace_path}{os.sep}"
        touched: list[str] = []

        def _watch(name):
            real = getattr(os, name)

            def _call(path=".", *args, **kwargs):
                if str(path).startswith(below_mount):
                    touched.append(f"{name} {path}")
                return real(path, *args, **kwargs)
            monkeypatch.setattr(os, name, _call)

        import istota.webui.app as mod
        _patch_app(config)
        for name in ("stat", "lstat", "open", "listdir", "scandir"):
            _watch(name)
        with patch.object(sqlite3, "connect", _spy):
            payload = mod._gather_admin_stats()

        assert "error" not in payload
        # Everyone but bob, whom the fixture opts out of feeds.
        assert payload["modules"]["feeds"]["users_resolved"] == len(config.users) - 1
        assert payload["modules"]["health"]["users_configured"] == len(config.users)
        assert called == []
        assert touched == []
        assert len(opened) <= 3

    @pytest.mark.parametrize("path", ["backups", "subscription"])
    async def test_admin_stats_parts_are_admin_only(self, tmp_path, path):
        app = _patch_app(self._config_with_admin(tmp_path))
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            url = f"/istota/api/admin/stats/{path}"
            assert (await client.get(url)).status_code == 401
            cookies = await self._login(client, "bob")
            assert (await client.get(url, cookies=cookies)).status_code == 403

    async def test_admin_stats_feeds_module_unreachable_no_mount(self, tmp_path):
        """Native feeds users without resolvable mount must not vanish."""
        config = self._config_with_admin(tmp_path)
        config.users["alice"] = UserConfig(display_name="Alice")
        config.workspace_path = None  # docker-compose-style deploy

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            assert "feeds" in data["modules"]
            feeds = data["modules"]["feeds"]
            assert feeds["users_configured"] == 1
            assert feeds["users_resolved"] == 0
            assert feeds["status"] == "unreachable"

    def test_admin_stats_feeds_read_closes_and_uses_the_module_pragmas(self, tmp_path):
        """The feeds dashboard read goes through ``feeds.db.connect``.

        Two properties, both of which the hand-rolled
        ``with sqlite3.connect(...) as conn`` lacked (ISSUE-454). It is closed
        at the end of the read: that block commits and does not close, so the
        connection was released whenever the local fell out of scope — which is
        why the spy holding a reference is what makes the pre-fix state
        observable, rather than an accumulation across loads. And it carries the
        module's pragmas, where the read had sqlite3's 5s default busy timeout
        against a feeds poll that writes every five minutes.

        ``busy_timeout`` reads back 30000 from ``timeout=30.0`` alone, so that
        half pins the effective wait rather than proving a pragma ran (see the
        ``sqlite_util`` module docstring); ``foreign_keys`` is the pragma
        evidence.
        """
        import istota.webui.app as mod
        from istota.feeds import db as feeds_db

        config = self._config_with_admin(tmp_path)
        db_path = config.module_db_path("alice", "feeds")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        feeds_db.init_db(db_path)

        opened: list[sqlite3.Connection] = []
        pragmas: list[tuple[int, int]] = []
        real_connect = sqlite3.connect

        class _Recording(sqlite3.Connection):
            def close(self):
                pragmas.append((
                    self.execute("PRAGMA busy_timeout").fetchone()[0],
                    self.execute("PRAGMA foreign_keys").fetchone()[0],
                ))
                super().close()

        def _spy(target, *args, **kwargs):
            if str(target) != str(db_path):
                return real_connect(target, *args, **kwargs)
            conn = real_connect(target, *args, factory=_Recording, **kwargs)
            opened.append(conn)
            return conn

        _patch_app(config)
        with patch.object(sqlite3, "connect", _spy):
            stats = mod._admin_module_feeds()

        assert stats["users_resolved"] == 1
        assert stats["feeds_total"] == 0
        assert len(opened) == 1
        for conn in opened:
            with pytest.raises(sqlite3.ProgrammingError):
                conn.execute("SELECT 1")
        assert pragmas == [(30_000, 1)]

    def test_admin_stats_feeds_read_makes_no_database_for_a_user_who_has_none(
        self, tmp_path,
    ):
        """A user with feeds on but no DB yet is skipped, not opened.

        Opening creates the file, so the dashboard read used to mint an empty
        database under the user's module dir and then report the missing tables
        as a resolve error. ``_aggregate_module_db`` already skipped that case.
        """
        import istota.webui.app as mod

        config = self._config_with_admin(tmp_path)
        db_path = config.module_db_path("alice", "feeds")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        assert not db_path.exists()

        _patch_app(config)
        stats = mod._admin_module_feeds()

        assert not db_path.exists()
        assert stats["users_resolved"] == 1
        assert "resolve_errors" not in stats
        assert stats["feeds_total"] == 0

    def test_admin_stats_feeds_counts_the_polls_of_gmail_labels(self, tmp_path):
        """A label is polled in place of its newsletters' feeds, whose own rows
        never say a poll ran or failed. A database from before labels existed
        has no table for them yet, and is still read."""
        import istota.webui.app as mod
        from istota.feeds import db as feeds_db
        from istota.feeds import sources

        config = self._config_with_admin(tmp_path)
        db_path = config.module_db_path("alice", "feeds")
        db_path.parent.mkdir(parents=True, exist_ok=True)
        feeds_db.init_db(db_path)
        with feeds_db.connect(db_path) as conn:
            for label in ("Newsletters", "Reading"):
                sources.add_source(conn, f"gmail:{label}")
            conn.execute(
                "UPDATE feed_sources SET last_fetched_at = '2026-05-03T00:00:00+00:00', "
                "error_count = id - 1")
            conn.commit()

        _patch_app(config)
        stats = mod._admin_module_feeds()
        assert (stats["poll_errors_24h"], stats["feeds_total"]) == (1, 0)
        assert stats["last_poll"].startswith("2026-05-03T00:00:00")

        with feeds_db.connect(db_path) as conn:
            conn.execute("DROP TABLE feed_sources")
            conn.commit()
        stats = mod._admin_module_feeds()
        assert (stats["poll_errors_24h"], stats["last_poll"]) == (0, None)
        assert "resolve_errors" not in stats

    async def test_admin_stats_includes_health_module(self, tmp_path):
        """The health module surfaces per-user panel/stat counts + last update."""
        from istota import health as health_mod
        config = self._config_with_admin(tmp_path)

        health_db = config.module_db_path("alice", "health")
        health_db.parent.mkdir(parents=True, exist_ok=True)
        health_mod.init_db(health_db)
        with health_mod.connect(health_db) as conn:
            conn.execute(
                "INSERT INTO panels (drawn_at, lab_name) VALUES (?, ?)",
                ("2026-07-01", "Quest"),
            )
            conn.execute(
                "INSERT INTO stats (measured_at, metric, value, unit) "
                "VALUES (?, ?, ?, ?)",
                ("2026-07-10", "weight", 70.0, "kg"),
            )
            conn.execute("INSERT INTO medications (name) VALUES ('Atorvastatin')")
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            assert "health" in data["modules"]
            health = data["modules"]["health"]
            assert health["users_configured"] >= 1
            assert health["panels_total"] == 1
            assert health["biomarkers_total"] == 0
            assert health["medications_total"] == 1
            assert health["last_update"] == "2026-07-10T00:00:00Z"

    async def test_admin_stats_includes_briefings_module(self, tmp_path):
        """The briefings module surfaces block/source/archive counts."""
        from istota.briefings import db as briefings_db
        config = self._config_with_admin(tmp_path)

        bdb_path = config.module_db_path("alice", "briefings")
        bdb_path.parent.mkdir(parents=True, exist_ok=True)
        briefings_db.init_db(bdb_path)
        with briefings_db.connect(bdb_path) as conn:
            conn.execute(
                "INSERT INTO briefing_blocks "
                "(briefing_name, position, title, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("morning", 0, "Headlines", "2026-07-01 00:00:00", "2026-07-01 00:00:00"),
            )
            conn.execute(
                "INSERT INTO briefing_archive "
                "(briefing_name, body_md, generated_at) VALUES (?, ?, ?)",
                ("morning", "# hi", "2026-07-12 07:00:00"),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            assert "briefings" in data["modules"]
            briefings = data["modules"]["briefings"]
            assert briefings["users_configured"] >= 1
            assert briefings["blocks_total"] == 1
            assert briefings["archived_total"] == 1
            assert briefings["last_generated"] == "2026-07-12T07:00:00Z"

    async def test_admin_stats_includes_location_module(self, tmp_path):
        """Location surfaces on per-user module enablement (no receiver gate)."""
        from istota import location as location_mod
        config = self._config_with_admin(tmp_path)
        # Receiver flag defaults off; the module still surfaces from per-user
        # enablement alone.
        config.location.enabled = False

        loc_db = config.module_db_path("alice", "location")
        loc_db.parent.mkdir(parents=True, exist_ok=True)
        location_mod.init_db(loc_db)
        with location_mod.connect(loc_db) as conn:
            conn.execute(
                "INSERT INTO places (name, lat, lon) VALUES (?, ?, ?)",
                ("Home", 0.0, 0.0),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            loc = resp.json()["modules"]["location"]
            assert loc["users_configured"] >= 1
            assert loc["places_total"] == 1

    async def test_admin_stats_last_active_uses_created_at(self, tmp_path):
        """Background ``updated_at`` bumps must not skew last_active."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "old", "alice", source_type="talk")
            # Simulate a much later background retry stamping updated_at.
            conn.execute(
                "UPDATE tasks SET created_at = ?, updated_at = ? WHERE id = ?",
                ("2026-04-01 12:00:00", "2026-05-04 12:00:00", tid),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            alice = next(u for u in resp.json()["users"] if u["username"] == "alice")
            assert alice["last_active"] == "2026-04-01T12:00:00Z"

    async def test_admin_stats_last_active_ignores_automated_sources(self, tmp_path):
        """A user whose only traffic is scheduled has never been active."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            for source in ("scheduled", "briefing", "heartbeat", "subtask"):
                db.create_task(conn, source, "alice", source_type=source)
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            alice = next(u for u in resp.json()["users"] if u["username"] == "alice")
            assert alice["last_active"] is None
            # Volume is still all-sources; only presence is interactive-only.
            assert alice["tasks_total"] == 4

    async def test_admin_stats_last_active_counts_every_interactive_source(self, tmp_path):
        """Positive control per source type, spelled as its writer spells it.

        The list is deliberately duplicated rather than read off
        ``_INTERACTIVE_SOURCES``: the point is to catch the set drifting from
        what the tree actually stores. ``tasks_file`` sat in that set for
        months and matched nothing, because the poller writes ``istota_file``.

        That shape catches a *wrong* member and cannot catch a *missing* one,
        since this list and the set were written together — which is how
        ``sms`` and ``whatsapp`` stayed out of both for a month (ISSUE-499).
        ``test_every_routable_interactive_source_is_interactive_here`` covers
        the missing direction by comparing against a set with other writers.
        """
        from istota import db
        from istota.webui import app as web_app
        for source in ("talk", "email", "web", "cli", "repl", "istota_file",
                       "sms", "whatsapp"):
            root = tmp_path / source
            root.mkdir()
            config = self._config_with_admin(root)
            with db.get_db(config.db_path) as conn:
                tid = db.create_task(conn, "hello", "alice", source_type=source)
                conn.execute(
                    "UPDATE tasks SET created_at = ? WHERE id = ?",
                    ("2026-04-01 12:00:00", tid),
                )
                conn.commit()

            app = _patch_app(config)
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="https://example.com") as client:
                cookies = await self._login(client, "alice")
                resp = await client.get("/istota/api/admin/stats", cookies=cookies)
                alice = next(u for u in resp.json()["users"] if u["username"] == "alice")
                assert alice["last_active"] == "2026-04-01T12:00:00Z", source
                assert web_app._classify_source(source) == "interactive", source

    async def test_every_routable_interactive_source_is_interactive_here(self):
        """The routing seam's interactive set is a floor for this one.

        Both lists are hand-typed, so both drift; what stops them drifting
        *together* is that they have different authors and different reasons.
        ``transport.routing._INTERACTIVE_SOURCE_TYPES`` answers "can a reply
        be routed back to this surface" and is maintained by whoever adds a
        surface, while ``web_app._INTERACTIVE_SOURCES`` answers "is a person
        doing something" and is deliberately wider — ``cli`` and
        ``istota_file`` fail the first and pass the second. Wider in one
        direction only: a source type a reply can be routed back to is a
        person by construction, so the narrower set must be a subset.

        ``sms`` and ``whatsapp`` were in routing's set from the day each
        surface landed and in neither this one nor its positive control
        (ISSUE-499), so a user whose only traffic was either read as never
        active and had their messages booked as scheduler ticks.
        """
        from istota.webui import app as web_app
        from istota.transport import routing
        missing = routing._INTERACTIVE_SOURCE_TYPES - web_app._INTERACTIVE_SOURCES
        assert not missing, (
            f"routable interactive source types missing from "
            f"web_app._INTERACTIVE_SOURCES: {sorted(missing)}"
        )

    async def test_admin_stats_last_active_is_oldest_interactive_row(self, tmp_path):
        """Newer automated rows must not bury an older interactive one."""
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "the real one", "alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET created_at = ? WHERE id = ?",
                ("2026-04-01 12:00:00", tid),
            )
            for n in range(3):
                jid = db.create_task(conn, f"poll {n}", "alice", source_type="scheduled")
                conn.execute(
                    "UPDATE tasks SET created_at = ? WHERE id = ?",
                    (f"2026-05-0{n + 1} 12:00:00", jid),
                )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            alice = next(u for u in resp.json()["users"] if u["username"] == "alice")
            assert alice["last_active"] == "2026-04-01T12:00:00Z"

    async def test_admin_stats_includes_scheduled_jobs(self, tmp_path):
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                """
                INSERT INTO scheduled_jobs
                  (user_id, name, cron_expression, prompt, enabled,
                   consecutive_failures, last_error, last_run_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("alice", "morning", "0 7 * * *", "say hi", 1, 0, None, None),
            )
            conn.execute(
                """
                INSERT INTO scheduled_jobs
                  (user_id, name, cron_expression, prompt, enabled,
                   consecutive_failures, last_error, last_run_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("alice", "broken", "0 * * * *", "do thing", 0, 3,
                 "timeout after 30s", "2026-05-04 12:00:00"),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            data = resp.json()
            assert data["scheduler"]["jobs_total"] == 2
            assert data["scheduler"]["jobs_active"] == 1
            assert data["scheduler"]["jobs_paused"] == 1
            errs = data["scheduler"]["last_errors"]
            assert any(e["job_name"] == "alice/broken" for e in errs)

    async def test_a_suspended_job_is_not_active(self, tmp_path):
        """`enabled` alone is not whether a job runs.

        A job the scheduler suspended still has `enabled = 1` — the user never
        asked for it to stop — so counting that column on its own reports a
        dead job as active. Both facts travel in the payload, because the
        per-job label distinguishes them and the counts cannot.
        """
        from istota import db
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                """
                INSERT INTO scheduled_jobs
                  (user_id, name, cron_expression, prompt, enabled,
                   consecutive_failures, auto_disabled_at)
                VALUES (?, ?, ?, ?, 1, 5, '2026-05-04 12:00:00')
                """,
                ("alice", "suspended", "0 7 * * *", "say hi"),
            )
            conn.commit()

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/admin/stats", cookies=cookies)
            sched = resp.json()["scheduler"]

        assert (sched["jobs_active"], sched["jobs_paused"]) == (0, 1)
        job = sched["jobs"][0]
        assert job["enabled"] is True
        assert job["auto_disabled_at"] == "2026-05-04T12:00:00Z"


@_needs_web_deps
class TestAdminBrainStatus:
    """ISSUE-188 — live brain posture (degraded/fallback) on the admin dashboard.

    Distinct from the ``models`` section (configured brain): this consults the
    process-global availability breaker so a degraded primary (running on the
    fallback) is visible to the operator at a glance.
    """

    def _config_with_fallback(self, tmp_path):
        from istota import db
        from istota.config import BrainConfig
        config = _make_config(tmp_path)
        config.db_path = tmp_path / "istota.db"
        config.admin_users = {"alice"}
        config.brain = BrainConfig(
            kind="claude_code", fallback="native", fallback_cooldown_seconds=900
        )
        db.init_db(config.db_path)
        return config

    def _open_breaker(self, kind, cooldown=900):
        from istota.brain._fallback import get_availability_breaker
        get_availability_breaker().open(kind, cooldown)

    def _reset_breaker(self):
        from istota.brain._fallback import reset_availability_breaker
        reset_availability_breaker()

    def test_healthy_when_breaker_closed(self, tmp_path):
        import istota.webui.app as mod
        self._reset_breaker()
        mod._config = self._config_with_fallback(tmp_path)
        section = mod._admin_brain_status_section()
        assert section["degraded"] is False
        assert section["active"] == "claude_code"
        assert section["primary"] == "claude_code"

    def test_degraded_when_breaker_open(self, tmp_path):
        import istota.webui.app as mod
        mod._config = self._config_with_fallback(tmp_path)
        self._reset_breaker()
        self._open_breaker("claude_code")
        try:
            section = mod._admin_brain_status_section()
            assert section["degraded"] is True
            assert section["primary"] == "claude_code"
            assert section["active"] == "native"
            assert section["reason"]
        finally:
            self._reset_breaker()

    def test_degraded_from_scheduler_availability_state(self, tmp_path):
        """The web service has a separate process from the scheduler."""
        import istota.webui.app as mod
        from istota.brain_availability import record_unavailable

        config = self._config_with_fallback(tmp_path)
        record_unavailable(
            config, "claude_code", "usage_limit", cooldown_seconds=900
        )
        self._reset_breaker()
        mod._config = config

        section = mod._admin_brain_status_section()

        assert section["degraded"] is True
        assert section["primary"] == "claude_code"
        assert section["active"] == "native"
        assert section["reason"] == "usage_limit"

    def test_degraded_with_no_fallback_configured(self, tmp_path):
        import istota.webui.app as mod
        from istota.config import BrainConfig
        config = self._config_with_fallback(tmp_path)
        config.brain = BrainConfig(kind="claude_code", fallback_cooldown_seconds=900)
        mod._config = config
        self._reset_breaker()
        self._open_breaker("claude_code")
        try:
            section = mod._admin_brain_status_section()
            assert section["degraded"] is True
            assert section["primary"] == "claude_code"
            # No fallback configured — active is null so the frontend can say so.
            assert section["active"] is None
        finally:
            self._reset_breaker()

    def test_cooldown_zero_never_degrades(self, tmp_path):
        # Stickiness disabled: the breaker is never consulted for skipping, so
        # there's no persistent degraded posture to display.
        import istota.webui.app as mod
        from istota.config import BrainConfig
        config = self._config_with_fallback(tmp_path)
        config.brain = BrainConfig(
            kind="claude_code", fallback="native", fallback_cooldown_seconds=0
        )
        mod._config = config
        self._reset_breaker()
        self._open_breaker("claude_code", cooldown=0)
        try:
            section = mod._admin_brain_status_section()
            assert section["degraded"] is False
        finally:
            self._reset_breaker()

    async def _login(self, client, username):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": username,
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_brain_status_in_stats_payload(self, tmp_path):
        config = self._config_with_fallback(tmp_path)
        self._reset_breaker()
        self._open_breaker("claude_code")
        try:
            app = _patch_app(config)
            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="https://example.com") as client:
                cookies = await self._login(client, "alice")
                resp = await client.get("/istota/api/admin/stats", cookies=cookies)
                assert resp.status_code == 200
                bs = resp.json()["brain_status"]
                assert bs["degraded"] is True
                assert bs["active"] == "native"
                assert bs["primary"] == "claude_code"
        finally:
            self._reset_breaker()


@_needs_web_deps
class TestTaskEventEndpoints:
    """SSE / snapshot / admin consumers of the task_events table."""

    def _config_with_admin(self, tmp_path):
        from istota import db
        config = _make_config(tmp_path)
        config.db_path = tmp_path / "istota.db"
        config.admin_users = {"alice"}
        db.init_db(config.db_path)
        return config

    async def _login(self, client, username):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": username,
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    def _seed_task_with_events(self, config, user_id="alice"):
        from istota import db
        from istota.events import EventWriter
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "do a thing", user_id, source_type="talk")
        w = EventWriter(tid, str(config.db_path))
        w.emit("task_started")
        w.emit("tool_start", {"tool_name": "Read", "description": "📄 Reading f", "tool_call_id": "t1"})
        w.emit("result", {"text": "all done", "truncated": False})
        w.emit("done", {"stop_reason": "completed", "duration_seconds": 1.2})
        return tid

    async def test_snapshot_returns_events_for_owner(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(f"/istota/api/chat/tasks/{tid}/events", cookies=cookies)
            assert resp.status_code == 200
            events = resp.json()["events"]
            assert [e["kind"] for e in events] == [
                "task_started", "tool_start", "result", "done",
            ]
            assert events[1]["payload"]["description"] == "📄 Reading f"

    async def test_snapshot_since_seq(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(
                f"/istota/api/chat/tasks/{tid}/events?since_seq=2", cookies=cookies,
            )
            assert [e["seq"] for e in resp.json()["events"]] == [3, 4]

    async def test_snapshot_other_users_task_forbidden(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config, user_id="alice")
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "bob")
            resp = await client.get(f"/istota/api/chat/tasks/{tid}/events", cookies=cookies)
            assert resp.status_code == 403

    async def test_snapshot_unknown_task_404(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get("/istota/api/chat/tasks/999/events", cookies=cookies)
            assert resp.status_code == 404

    async def test_snapshot_requires_auth(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            resp = await client.get(f"/istota/api/chat/tasks/{tid}/events")
            assert resp.status_code == 401

    async def test_sse_stream_dumps_history_and_closes(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(f"/istota/api/chat/tasks/{tid}/stream", cookies=cookies)
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            body = resp.text
            # Each event framed with id / event / data; stream ends after done.
            assert "event: task_started" in body
            assert "event: done" in body
            assert "id: 4" in body

    def _seed_failed_task_no_done(self, config, user_id="alice"):
        """A terminal (failed) task whose event log has NO `done` — mimics the
        retry path deleting + seq-resetting the log so the final attempt's
        terminal frames are unreachable (seq below the client's cursor), or a
        crash skipping EventWriter.finish()."""
        from istota import db
        from istota.events import EventWriter
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "do a thing", user_id, source_type="web")
        w = EventWriter(tid, str(config.db_path))
        w.emit("task_started")
        w.emit("tool_start", {"tool_name": "Read", "description": "📄 Reading f",
                              "tool_call_id": "t1"})
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, tid, "failed",
                                  error="Stream parsing failed (rc=-15, 17 lines)")
        return tid

    async def test_snapshot_synthesizes_terminal_for_failed_task(self, tmp_path):
        """A failed task with no `done` in the log yields synthesized error+done
        (seq above the client's cursor) so the poll loop settles."""
        config = self._config_with_admin(tmp_path)
        tid = self._seed_failed_task_no_done(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            # Client parked past the surviving rows (mimics a retry seq-reset).
            resp = await client.get(
                f"/istota/api/chat/tasks/{tid}/events?since_seq=2", cookies=cookies,
            )
            assert resp.status_code == 200
            events = resp.json()["events"]
            assert [e["kind"] for e in events] == ["error", "done"]
            assert events[0]["payload"]["message"].startswith("Stream parsing failed")
            assert all(e["seq"] > 2 for e in events)

    async def test_snapshot_synthesized_result_is_not_truncated(self, tmp_path):
        """The synthetic/backstop `result` frame carries the full task body, not
        an 8000-char slice — the resume path must match what the live path now
        delivers whole (ISSUE-178)."""
        from istota import db
        from istota.events import EventWriter
        config = self._config_with_admin(tmp_path)
        long_result = "word " * 4000  # 20000 chars, well over the old 8000 cap
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "write a lot", "alice", source_type="web")
        w = EventWriter(tid, str(config.db_path))
        w.emit("task_started")
        w.emit("tool_start", {"tool_name": "Read", "description": "reading",
                              "tool_call_id": "t1"})
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, tid, "completed", result=long_result)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(
                f"/istota/api/chat/tasks/{tid}/events?since_seq=2", cookies=cookies,
            )
            assert resp.status_code == 200
            events = resp.json()["events"]
            assert [e["kind"] for e in events] == ["result", "done"]
            assert events[0]["payload"]["text"] == long_result

    async def test_snapshot_no_synthesis_while_running(self, tmp_path):
        """A still-running task gets no synthetic terminal frame."""
        from istota import db
        from istota.events import EventWriter
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "x", "alice", source_type="web")
            db.update_task_status(conn, tid, "running")
        EventWriter(tid, str(config.db_path)).emit("task_started")
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(
                f"/istota/api/chat/tasks/{tid}/events?since_seq=1", cookies=cookies,
            )
            assert resp.json()["events"] == []

    async def test_snapshot_no_double_terminal_when_done_present(self, tmp_path):
        """The normal completed-with-done task is untouched (no extra frames)."""
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(f"/istota/api/chat/tasks/{tid}/events", cookies=cookies)
            assert [e["kind"] for e in resp.json()["events"]] == [
                "task_started", "tool_start", "result", "done",
            ]

    async def test_sse_synthesizes_terminal_for_stuck_failed_task(self, tmp_path):
        """SSE for a failed task whose `done` is unreachable still ends the
        stream (synthesized error+done) instead of polling forever."""
        config = self._config_with_admin(tmp_path)
        tid = self._seed_failed_task_no_done(config)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")
            resp = await client.get(
                f"/istota/api/chat/tasks/{tid}/stream?since_seq=2", cookies=cookies,
            )
            assert resp.status_code == 200
            body = resp.text
            assert "event: error" in body
            assert "event: done" in body

    async def test_sse_stream_ends_on_a_stop_signal(self, tmp_path):
        """A stream tailing a task that is still running polls until the client
        goes away, so a shutdown could only end it by cancelling it — which
        reaches uvicorn's log as an `Exception in ASGI application` traceback.
        See `istota.webui.shutdown`."""
        import asyncio

        from istota import db
        from istota.webui import shutdown as web_shutdown
        from istota.events import EventWriter

        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "a long one", "alice", source_type="web")
            db.update_task_status(conn, tid, "running")
        EventWriter(tid, str(config.db_path)).emit("task_started")

        app = _patch_app(config)
        transport = ASGITransport(app=app)
        try:
            web_shutdown.begin_shutdown()
            async with AsyncClient(
                transport=transport, base_url="https://example.com",
            ) as client:
                cookies = await self._login(client, "alice")
                resp = await asyncio.wait_for(
                    client.get(
                        f"/istota/api/chat/tasks/{tid}/stream", cookies=cookies,
                    ),
                    timeout=10,
                )
                assert resp.status_code == 200
        finally:
            web_shutdown.reset_for_tests()

    async def test_admin_events_endpoint(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        config.users["bob"].display_name = "Bob Falfa"
        tid = self._seed_task_with_events(config, user_id="bob")
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "alice")  # admin
            resp = await client.get(f"/istota/api/admin/tasks/{tid}/events", cookies=cookies)
            assert resp.status_code == 200
            body = resp.json()
            assert len(body["events"]) == 4
            assert body["task"]["user"] == {"user_id": "bob", "display_name": "Bob Falfa"}
            assert (body["task"]["id"], body["task"]["source_type"]) == (tid, "talk")
            assert (body["task"]["runs"], body["task"]["job_name"]) == ("model", None)

    async def _admin_reads(self, config, tid, username="alice"):
        transport = ASGITransport(app=_patch_app(config))
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, username)
            resp = await client.get(f"/istota/api/admin/tasks/{tid}/events", cookies=cookies)
            assert resp.status_code == 200
            return resp

    async def test_admin_reads_an_answer_the_stream_left_out(self, tmp_path):
        """The frame of a mail answer has no text (`transport.registry`)."""
        from istota import db

        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "a mail", "bob", source_type="email")
            db.update_task_status(conn, tid, "completed", result="Sent the offer.")
        task = (await self._admin_reads(config, tid)).json()["task"]
        assert task["answer"] == "Sent the offer."
        assert task["status"] == "completed" and task["completed_at"].endswith("Z")

    async def test_admin_reads_no_answer_that_can_quote_a_private_question(self, tmp_path):
        from istota import db

        question = "May I send the blue folder to Ana?"
        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            tid = db.create_task(conn, "a mail", "bob", source_type="email")
            db.set_task_confirmation(conn, tid, question)
            db.update_task_status(conn, tid, "completed", result=f"You approved: {question}")
        resp = await self._admin_reads(config, tid)
        assert resp.json()["task"]["answer"] is None and "blue folder" not in resp.text

    async def test_admin_reads_what_a_job_runs_and_not_its_output(self, tmp_path):
        """A command job has no steps. Its output is its owner's."""
        from istota import db

        config = self._config_with_admin(tmp_path)
        with db.get_db(config.db_path) as conn:
            job = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, command) "
                "VALUES ('bob', 'nightly\u200b', '0 2 * * *', '', 'backup.sh')").lastrowid
            tid = db.create_task(conn, "", "bob", source_type="scheduled",
                                 command="backup.sh", scheduled_job_id=job)
            db.update_task_status(conn, tid, "completed", result="42 files")
        resp = await self._admin_reads(config, tid)
        task = resp.json()["task"]
        assert (task["runs"], task["answer"], resp.json()["events"]) == ("command", None, [])
        # A job's name is the task's to write, so nothing in it stays hidden.
        assert task["job_name"] == "nightly\\u{200b}"
        assert "42 files" not in resp.text

    async def test_admin_events_forbidden_for_non_admin(self, tmp_path):
        config = self._config_with_admin(tmp_path)
        tid = self._seed_task_with_events(config, user_id="bob")
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as client:
            cookies = await self._login(client, "bob")
            resp = await client.get(f"/istota/api/admin/tasks/{tid}/events", cookies=cookies)
            assert resp.status_code == 403


class TestWebConfigParsing:
    def test_web_config_defaults(self):
        cfg = Config()
        assert cfg.web.enabled is False
        assert cfg.web.port == 8766
        assert cfg.web.oauth2_provider == ""
        assert cfg.web.oauth2_client_id == ""
        assert cfg.web.oauth2_client_secret == ""
        assert cfg.web.session_secret_key == ""

    def test_web_config_from_toml(self, tmp_path):
        toml_content = """
[web]
enabled = true
port = 9000
oauth2_provider = "https://cloud.example.com"
oauth2_client_id = "my-client"
oauth2_client_secret = "my-secret"
session_secret_key = "my-key"
"""
        config_file = tmp_path / "config.toml"
        config_file.write_text(toml_content)
        cfg = load_config(config_file)
        assert cfg.web.enabled is True
        assert cfg.web.port == 9000
        assert cfg.web.oauth2_provider == "https://cloud.example.com"
        assert cfg.web.oauth2_client_id == "my-client"
        assert cfg.web.oauth2_client_secret == "my-secret"
        assert cfg.web.session_secret_key == "my-key"

    def test_env_var_overrides(self, tmp_path, monkeypatch):
        toml_content = """
[web]
enabled = true
oauth2_provider = "https://cloud.example.com"
oauth2_client_id = "my-client"
"""
        config_file = tmp_path / "config.toml"
        config_file.write_text(toml_content)
        monkeypatch.setenv("ISTOTA_WEB_OAUTH2_CLIENT_SECRET", "env-secret")
        monkeypatch.setenv("ISTOTA_WEB_SESSION_SECRET_KEY", "env-key")
        cfg = load_config(config_file)
        assert cfg.web.oauth2_client_secret == "env-secret"
        assert cfg.web.session_secret_key == "env-key"


@_needs_web_deps
class TestSessionSecretResolution:
    """ISSUE-124: the web session signing key must never fall back to a shared
    constant — it resolves from the env var, then config.toml, then fails
    closed unless an explicit dev override is set."""

    def test_env_var_wins(self, monkeypatch):
        from istota.webui import app as web_app
        monkeypatch.setenv("ISTOTA_WEB_SESSION_SECRET_KEY", "env-signing-key")
        # Even if config supplies one, the env var takes precedence.
        cfg = MagicMock()
        cfg.web.session_secret_key = "config-key"
        monkeypatch.setattr(web_app, "load_config", lambda: cfg)
        assert web_app._resolve_session_secret() == "env-signing-key"

    def test_falls_back_to_config_session_secret(self, monkeypatch):
        from istota.webui import app as web_app
        monkeypatch.delenv("ISTOTA_WEB_SESSION_SECRET_KEY", raising=False)
        cfg = MagicMock()
        cfg.web.session_secret_key = "config-signing-key"
        monkeypatch.setattr(web_app, "load_config", lambda: cfg)
        assert web_app._resolve_session_secret() == "config-signing-key"

    def test_dev_override_yields_random_per_process_key(self, monkeypatch):
        from istota.webui import app as web_app
        monkeypatch.delenv("ISTOTA_WEB_SESSION_SECRET_KEY", raising=False)
        monkeypatch.setenv("ISTOTA_WEB_ALLOW_INSECURE_SESSION", "1")
        cfg = MagicMock()
        cfg.web.session_secret_key = ""
        monkeypatch.setattr(web_app, "load_config", lambda: cfg)
        secret = web_app._resolve_session_secret()
        # Never the old public constant; long and random.
        assert secret != "change-me-insecure-default"
        assert len(secret) >= 32
        # A second call yields a different key (per-process random, no constant).
        assert web_app._resolve_session_secret() != secret

    def test_fails_closed_without_secret_or_override(self, monkeypatch):
        from istota.webui import app as web_app
        monkeypatch.delenv("ISTOTA_WEB_SESSION_SECRET_KEY", raising=False)
        monkeypatch.delenv("ISTOTA_WEB_ALLOW_INSECURE_SESSION", raising=False)
        cfg = MagicMock()
        cfg.web.session_secret_key = ""
        monkeypatch.setattr(web_app, "load_config", lambda: cfg)
        with pytest.raises(RuntimeError, match="session signing secret"):
            web_app._resolve_session_secret()

    def test_config_load_failure_is_not_fatal(self, monkeypatch):
        from istota.webui import app as web_app
        monkeypatch.delenv("ISTOTA_WEB_SESSION_SECRET_KEY", raising=False)
        monkeypatch.setenv("ISTOTA_WEB_ALLOW_INSECURE_SESSION", "1")

        def _boom():
            raise RuntimeError("config unreadable")

        monkeypatch.setattr(web_app, "load_config", _boom)
        # A broken config must not crash resolution — it degrades to the
        # dev-override path here, or would fail closed without it.
        assert len(web_app._resolve_session_secret()) >= 32


@_needs_web_deps
class TestResolveTz:
    """Client-supplied timezone is accepted when valid, else falls back (ISSUE-049)."""

    def test_valid_client_tz_overrides_fallback(self):
        from istota.webui.app import _resolve_tz
        assert _resolve_tz("Asia/Tokyo", "America/Los_Angeles") == "Asia/Tokyo"

    def test_empty_client_tz_returns_fallback(self):
        from istota.webui.app import _resolve_tz
        assert _resolve_tz("", "America/Los_Angeles") == "America/Los_Angeles"

    def test_invalid_client_tz_returns_fallback(self):
        from istota.webui.app import _resolve_tz
        assert _resolve_tz("Not/A/Real/Zone", "America/Los_Angeles") == "America/Los_Angeles"

    def test_malformed_client_tz_returns_fallback(self):
        from istota.webui.app import _resolve_tz
        # Null bytes and other oddities should not crash
        assert _resolve_tz("../etc/passwd", "UTC") == "UTC"


@_needs_web_deps
class TestSettingsEndpoints:
    """Web UI settings page: per-service credential cards + write-only secrets API."""

    @pytest.fixture(autouse=True)
    def _secret_key(self, monkeypatch, tmp_path):
        # Real DB so the secrets table exists.
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _make_test_config(self, tmp_path):
        cfg = _make_config(
            tmp_path,
            users={
                "alice": UserConfig(display_name="Alice"),
                "bob": UserConfig(
                    display_name="Bob",
                    disabled_modules=["feeds", "money", "location"],
                ),
            },
        )
        cfg.db_path = self._db_path
        return cfg

    async def _login_alice(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_services_returns_only_connected_cards(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/services", cookies=cookies)
        assert resp.status_code == 200
        services = {s["service"]: s for s in resp.json()["services"]}
        # Connected services only — karakeep + google_workspace (OAuth).
        # Module-owned services (monarch, feeds, overland) live on the
        # per-module endpoint and must NOT leak into /settings/services.
        assert "karakeep" in services
        assert "monarch" not in services
        assert "feeds" not in services
        assert "overland" not in services
        assert services["karakeep"]["status"] in ("missing", "partial", "configured")
        assert services["karakeep"]["used_by"] == ["bookmarks"]
        # provider_keys is CLI-only — it must not surface in the web UI even
        # though it's a connected service (operator-provisioned via
        # `istota secret`, never a per-user endpoint).
        assert "provider_keys" not in services
        assert "native_brain" not in services

    async def test_google_card_is_bespoke_and_carries_its_own_state(
        self, tmp_path, client, app,
    ):
        """The Google card outgrew the generic OAuth branch (ISSUE-240): it
        renders a scope picker, so it declares custom_ui like Garmin and reads
        the rest from /api/google/status."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/services", cookies=cookies)
        google = {s["service"]: s for s in resp.json()["services"]}["google_workspace"]
        assert google["oauth"] is True
        assert google["custom_ui"] is True
        assert google["connected"] is False
        assert "enabled" in google

    async def test_provider_keys_are_cli_only_but_still_known(self, tmp_path, client, app):
        # No web card, but CLI/runtime validation accepts provider_keys so
        # `istota secret ensure --service provider_keys --key <id>` and the executor's
        # per-user key keep working. Any provider id is a key; native_brain,
        # which it replaced, is gone (`istota init` moves its rows).
        from istota.credentials import schema as secret_schema

        assert "native_brain" not in secret_schema.all_known_services()
        assert secret_schema.CONNECTED_SERVICE_SCHEMA["provider_keys"].get("cli_only") is True
        assert secret_schema.service_accepts_key("provider_keys", "openrouter")
        assert secret_schema.service_accepts_key("provider_keys", "local_llm")
        assert not secret_schema.service_accepts_key("provider_keys", "Bad-Id")

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        # PUT still works (no UI offers it, but the route stays permissive).
        resp = await client.put(
            "/istota/api/settings/secrets/provider_keys/openrouter",
            json={"value": "user-byo-key"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_module_services_endpoint(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        resp = await client.get(
            "/istota/api/settings/module-services/money", cookies=cookies,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["module"] == "money"
        assert body["module_enabled"] is True
        services = {s["service"]: s for s in body["services"]}
        assert "monarch" in services
        assert services["monarch"]["used_by"] == ["money"]
        assert services["monarch"]["custom_ui"] is True
        assert services["monarch"]["refused"] is False

        resp = await client.get(
            "/istota/api/settings/module-services/location", cookies=cookies,
        )
        body = resp.json()
        services = {s["service"]: s for s in body["services"]}
        assert "overland" in services

        # Unknown module → 404.
        resp = await client.get(
            "/istota/api/settings/module-services/bogus", cookies=cookies,
        )
        assert resp.status_code == 404

    async def test_monarch_card_says_a_refused_session_until_a_new_sign_in(
        self, tmp_path, client, app,
    ):
        from istota.credentials import store as secrets_store
        from istota.money import config_store

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        money_db = cfg.module_db_path("alice", "money")
        money_db.parent.mkdir(parents=True, exist_ok=True)

        async def refused() -> bool:
            resp = await client.get(
                "/istota/api/settings/module-services/money", cookies=cookies,
            )
            return resp.json()["services"][0]["refused"]

        config_store.set_meta(
            money_db, config_store.MONARCH_SESSION_REFUSED_AT, "2999-01-01 00:00:00",
        )
        # Nothing stored, so there is no session to have been refused.
        assert await refused() is False
        for key in ("session_id", "csrftoken"):
            secrets_store.set_secret(self._db_path, "alice", "monarch", key, "v")
        assert await refused() is True
        config_store.set_meta(
            money_db, config_store.MONARCH_SESSION_REFUSED_AT, "2000-01-01 00:00:00",
        )
        assert await refused() is False

    async def test_module_services_disabled_module(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        # Bob has every module disabled in the shared fixture.
        _patch_app(cfg)
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "bob",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = resp.cookies
        resp = await client.get(
            "/istota/api/settings/module-services/money", cookies=cookies,
        )
        body = resp.json()
        assert body["module_enabled"] is False
        # Schema is still served so the page can render the banner + a
        # placeholder list, but the user is meant to see the banner first.

    async def test_modules_endpoint(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/modules", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert set(body["modules"]) == {"feeds", "money", "location", "health", "briefings"}
        # Alice has no disabled_modules in the fixture.
        assert body["disabled"] == []
        assert body["enabled_for_user"]["feeds"] is True
        assert body["enabled_for_user"]["health"] is True

    async def test_modules_endpoint_lists_the_skills_a_member_can_turn_off(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        cfg.admin_users = {"bob"}
        cfg.disabled_skills = ["notes"]
        cfg.users["alice"].disabled_skills = ["calendar"]
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/modules", cookies=cookies)
        assert resp.status_code == 200
        skills = resp.json()["skills"]
        assert skills == sorted(skills)
        assert "email" in skills
        # Her own disabled skill stays in the list, so the picker can turn it back on.
        assert "calendar" in skills
        # Admin-only, off for the instance, and missing its capability (no browser here).
        assert "tasks" not in skills
        assert "notes" not in skills
        assert "browse" not in skills

    async def test_modules_endpoint_offers_admin_only_skills_to_an_admin(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        cfg.admin_users = {"alice"}
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/modules", cookies=cookies)
        assert resp.status_code == 200
        assert "tasks" in resp.json()["skills"]

    async def test_services_never_returns_plaintext(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        from istota.credentials import store as secrets_store
        secrets_store.set_secret(self._db_path, "alice", "monarch", "session_id", "secret-sid-x")
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/services", cookies=cookies)
        body = resp.text
        assert "secret-sid-x" not in body

    async def test_plain_fields_return_their_values(self, tmp_path, client, app):
        """ntfy's server URL and topic are settings, not secrets, so the card
        shows them; the token stored beside them stays write-only."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        from istota.credentials import store as secrets_store
        secrets_store.set_secret(self._db_path, "alice", "ntfy", "server_url", "https://push.example.com")
        secrets_store.set_secret(self._db_path, "alice", "ntfy", "topic", "alerts-x")
        secrets_store.set_secret(self._db_path, "alice", "ntfy", "token", "tk-secret-x")
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/services", cookies=cookies)
        assert "tk-secret-x" not in resp.text
        ntfy = {s["service"]: s for s in resp.json()["services"]}["ntfy"]
        assert ntfy["values"] == {
            "server_url": "https://push.example.com",
            "topic": "alerts-x",
        }
        karakeep = {s["service"]: s for s in resp.json()["services"]}["karakeep"]
        assert karakeep["values"] == {}

    async def test_last_updated_is_a_utc_instant(self, tmp_path, client, app):
        """`secrets.updated_at` is naive UTC, which a browser reads as local time (#955)."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        from istota.credentials import store as secrets_store
        secrets_store.set_secret(self._db_path, "alice", "ntfy", "topic", "alerts-x")
        with sqlite3.connect(self._db_path) as conn:
            conn.execute("UPDATE secrets SET updated_at='2026-11-13 19:58:34' WHERE user_id='alice'")
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/settings/services", cookies=cookies)
        ntfy = {s["service"]: s for s in resp.json()["services"]}["ntfy"]
        assert ntfy["last_updated"] == "2026-11-13T19:58:34Z"

    async def test_set_secret_persists(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "SID-alice"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["configured"] is True
        from istota.credentials import store as secrets_store
        assert secrets_store.get_secret(self._db_path, "alice", "monarch", "session_id") == "SID-alice"

    async def test_set_secret_rejects_unknown_service(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/bogus/api_key",
            json={"value": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404

    async def test_set_secret_rejects_unknown_key(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/monarch/nonexistent_field",
            json={"value": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_set_secret_csrf_origin_required(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "x"},
            cookies=cookies,
            # wrong origin
            headers={"origin": "https://evil.example.com"},
        )
        assert resp.status_code == 403

    async def test_set_secret_requires_auth(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        resp = await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "x"},
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 401

    async def test_delete_secret(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        from istota.credentials import store as secrets_store
        secrets_store.set_secret(self._db_path, "alice", "monarch", "session_id", "SID-x")
        cookies = await self._login_alice(client, app)
        resp = await client.delete(
            "/istota/api/settings/secrets/monarch/session_id",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert secrets_store.get_secret(self._db_path, "alice", "monarch", "session_id") is None

    async def test_delete_rejects_unknown_key(self, tmp_path, client, app):
        """Symmetric with the PUT handler — DELETE must not let callers remove
        rows whose key is not part of the schema."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        resp = await client.delete(
            "/istota/api/settings/secrets/monarch/nonexistent_field",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_set_secret_per_user_scoping(self, tmp_path, client, app):
        """Alice setting a value must not affect bob's namespace."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)
        await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "SID-alice"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        from istota.credentials import store as secrets_store
        assert secrets_store.get_secret(self._db_path, "alice", "monarch", "session_id") == "SID-alice"
        assert secrets_store.get_secret(self._db_path, "bob", "monarch", "session_id") is None


@_needs_web_deps
class TestVaultOwnedServices:
    """§9: nothing is vault-owned any more, so nothing is refused.

    The 409 this class was written for refused a write on the claim that the
    next vault sync would overwrite it. The vault writes only its own
    `vault_entries` namespace now, so that claim is false for every typed
    service — a refusal that stood would be a lie, and the card's read-only
    branch disabled a form nothing competes for.

    What the class keeps is the **control**, which is the whole reason it is
    still here: a user who really does have a vault, driving both routes and
    both card builders, asserting that every one of them writes and that no card
    carries an ownership claim at all. A test written against a user with no
    vault would pass in a tree where the refusal was still there.
    """

    @pytest.fixture(autouse=True)
    def _secret_key(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "vault-web.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _vault_config(self, tmp_path):
        """Alice has a vault whose configured path resolves.

        The directory has to exist — `resolve_user_vault_path` walks the
        components above the leaf with `O_NOFOLLOW | O_DIRECTORY` — but the KDBX
        itself does not: nothing here opens the leaf, so this fixture
        deliberately writes no file, which also keeps the test off `pykeepass`.
        """
        mount = tmp_path / "vaultmount"
        # Lowercase, because `Config.bot_dir_name` is `bot_name.lower()` — a
        # `Istota/` here is self-consistent with a `vault_path` spelled the same
        # way and still wrong on the case-sensitive filesystem every Linux
        # deployment has.
        (mount / "Users" / "alice" / "istota" / "vault").mkdir(
            parents=True, exist_ok=True
        )
        cfg = _make_config(
            tmp_path,
            mount_path=str(mount),
            users={
                "alice": UserConfig(
                    display_name="Alice",
                    vault_path="istota/vault/credentials.kdbx",
                ),
                "bob": UserConfig(display_name="Bob"),
            },
        )
        cfg.db_path = self._db_path
        return cfg

    async def _login_alice(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_put_on_a_service_the_vault_used_to_own_writes(
        self, tmp_path, client, app,
    ):
        from istota.credentials import store as secrets_store

        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        resp = await client.put(
            "/istota/api/settings/secrets/karakeep/api_key",
            json={"value": "typed-into-the-form"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200
        assert secrets_store.get_secret(
            self._db_path, "alice", "karakeep", "api_key",
        ) == "typed-into-the-form"

    async def test_a_private_ntfy_or_karakeep_address_needs_a_grant(
        self, tmp_path, client, app,
    ):
        """Refused at the save with the line to add, and saved once it is there."""
        from istota.credentials import store as secrets_store

        config = self._vault_config(tmp_path)
        _patch_app(config)
        cookies = await self._login_alice(client, app)

        async def put(path, value):
            return await client.put(
                f"/istota/api/settings/secrets/{path}", json={"value": value},
                cookies=cookies, headers={"origin": "https://example.com"},
            )

        for path, consumer in (("ntfy/server_url", "ntfy"), ("karakeep/base_url", "bookmarks")):
            address = "http://192.168.1.5:8080/x"
            refused = await put(path, address)
            assert refused.status_code == 400
            assert f'below [private_hosts]: "192.168.1.5" = ["{consumer}"].' in refused.json()["detail"]
            service, key = path.split("/")
            assert secrets_store.get_secret(self._db_path, "alice", service, key) is None

            getattr(config, consumer).private_hosts = ["192.168.1.5"]
            assert (await put(path, address)).status_code == 200
            assert secrets_store.get_secret(self._db_path, "alice", service, key) == address
            assert (await put(path, "")).status_code == 200

    async def test_delete_on_a_service_the_vault_used_to_own_deletes(
        self, tmp_path, client, app,
    ):
        """The half that is easy to forget, and the same answer.

        The row a delete removes is one the user typed here; no vault cycle
        writes into a typed service any more, so there is nothing for a refusal
        to protect.
        """
        from istota.credentials import store as secrets_store

        secrets_store.set_secret(
            self._db_path, "alice", "karakeep", "api_key", "already-stored",
        )
        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        resp = await client.delete(
            "/istota/api/settings/secrets/karakeep/api_key",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200
        assert secrets_store.get_secret(
            self._db_path, "alice", "karakeep", "api_key",
        ) is None

    async def test_a_service_the_vault_does_not_own_still_writes(
        self, tmp_path, client, app,
    ):
        """The control. Without it the refusal could be refusing everything."""
        from istota.credentials import store as secrets_store

        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        resp = await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "SID-alice"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200
        assert secrets_store.get_secret(
            self._db_path, "alice", "monarch", "session_id",
        ) == "SID-alice"

    async def test_a_user_with_no_vault_is_unaffected(self, tmp_path, client, app):
        """Ownership is per user, and the refusal has to be too.

        Bob declares no vault, so karakeep is his to write even while alice's
        vault owns the same service name.
        """
        import istota.webui.app as mod
        from istota.credentials import store as secrets_store

        _patch_app(self._vault_config(tmp_path))
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "bob",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        cookies = resp.cookies

        resp = await client.put(
            "/istota/api/settings/secrets/karakeep/api_key",
            json={"value": "bobs-own-key"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200
        assert secrets_store.get_secret(
            self._db_path, "bob", "karakeep", "api_key",
        ) == "bobs-own-key"

    async def test_a_declared_service_whose_path_does_not_resolve_owns_nothing(
        self, tmp_path, client, app,
    ):
        """A configured line that does not work is not an authority.

        Refusing an operator's write on the strength of a `vault_path` that
        resolves to nothing is a refusal with no remedy behind it — the file
        they would be told to edit is one the daemon cannot read either.
        """
        from istota.credentials import store as secrets_store

        cfg = self._vault_config(tmp_path)
        cfg.users["alice"].vault_path = "no-such-dir/vault.kdbx"
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        resp = await client.put(
            "/istota/api/settings/secrets/karakeep/api_key",
            json={"value": "still-writable"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200
        assert secrets_store.get_secret(
            self._db_path, "alice", "karakeep", "api_key",
        ) == "still-writable"

    async def test_an_unknown_key_is_the_400_with_no_409_in_front_of_it(
        self, tmp_path, client, app,
    ):
        """The 409 used to sit between the unknown-service 404 and this 400,
        refusing the whole service before the key was looked at. With it gone
        the unknown key is what answers, on both verbs."""
        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        put = await client.put(
            "/istota/api/settings/secrets/karakeep/not_a_declared_key",
            json={"value": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert put.status_code == 400

        delete = await client.delete(
            "/istota/api/settings/secrets/karakeep/not_a_declared_key",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert delete.status_code == 400

    async def test_no_card_claims_the_vault_manages_it(
        self, tmp_path, client, app,
    ):
        """No card carries an ownership claim in any spelling.

        The key is gone rather than pinned False, so the assertion is about its
        absence: a `vault_managed` back on the payload is a `ServiceCard`
        branch back with it, disabling a form nothing overwrites.
        """
        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        services = await client.get(
            "/istota/api/settings/services", cookies=cookies,
        )
        feeds = await client.get(
            "/istota/api/settings/module-services/feeds", cookies=cookies,
        )

        cards = [
            *services.json()["services"],
            *feeds.json()["services"],
        ]
        assert cards, "no card was rendered, so the assertion below is vacuous"
        assert all("vault_managed" not in c for c in cards)

    async def test_an_unknown_service_is_still_a_404(self, tmp_path, client, app):
        """Ordering: the service lookup answers before the vault gate.

        A name that is in no schema is a service that does not exist, so a
        refusal here would be answering about one. There is no vault gate left
        to order against it; what the test holds is that adding one back cannot
        be put in front of the 404.
        """
        _patch_app(self._vault_config(tmp_path))
        cookies = await self._login_alice(client, app)

        resp = await client.put(
            "/istota/api/settings/secrets/bogus/api_key",
            json={"value": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404


#: The CSRF dependency wants a same-site Origin; the test config's web base
#: is `https://example.com`. A request without one is refused, which is what
#: `test_every_mutating_route_needs_a_session` leans on.
ORIGIN = {"Origin": "https://example.com"}


@_needs_web_deps
class TestIngestTokenSecretSignals:
    """A write to the legacy `overland` / `ingest_token` secret wakes the receiver.

    The per-device mint and its tests are in `tests/test_location_devices_routes.py`;
    this is the PUT path, which still writes the shared token.
    """

    @pytest.fixture(autouse=True)
    def _secret_key(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _make_test_config(self, tmp_path):
        cfg = _make_config(tmp_path, users={"alice": UserConfig(display_name="Alice")})
        cfg.db_path = self._db_path
        cfg.location = LocationReceiverConfig(enabled=True)
        return cfg

    async def _login(self, client, app, user_id="alice"):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": user_id,
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_manual_token_write_also_signals(self, tmp_path, client, app):
        """Otherwise a pasted token 403s until the receiver next reloads."""
        from istota.location import ingest_signal

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        before = ingest_signal.reload_stamp(self._db_path)
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/overland/ingest_token",
            json={"value": "hand-typed-" * 3},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert ingest_signal.reload_stamp(self._db_path) > before

    async def test_a_short_token_is_refused_and_the_stored_one_stays(self, tmp_path, client, app):
        from istota.credentials import store as secrets_store
        from istota.location import ingest_signal

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        secrets_store.set_secret(self._db_path, "alice", "overland", "ingest_token", "t")
        before = ingest_signal.reload_stamp(self._db_path)
        cookies = await self._login(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/overland/ingest_token",
            json={"value": "x" * 31},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400
        assert "at least 32 characters" in resp.json()["detail"]
        assert secrets_store.get_secret(self._db_path, "alice", "overland", "ingest_token") == "t"
        assert ingest_signal.reload_stamp(self._db_path) == before

    async def test_clearing_the_token_signals(self, tmp_path, client, app):
        """The Overland card's Clear revokes the shared token on the next request."""
        from istota.credentials import store as secrets_store
        from istota.location import ingest_signal

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        secrets_store.set_secret(self._db_path, "alice", "overland", "ingest_token", "t")
        before = ingest_signal.reload_stamp(self._db_path)
        cookies = await self._login(client, app)
        resp = await client.delete(
            "/istota/api/settings/secrets/overland/ingest_token",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert ingest_signal.reload_stamp(self._db_path) > before

    async def test_unrelated_secret_write_does_not_signal(self, tmp_path, client, app):
        from istota.location import ingest_signal

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, app)
        await client.put(
            "/istota/api/settings/secrets/monarch/session_id",
            json={"value": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert ingest_signal.reload_stamp(self._db_path) == 0.0


@_needs_web_deps
class TestMonarchLoginRoute:
    """The /money/monarch/login endpoint takes plaintext credentials,
    POSTs them to Monarch's /auth/login/ via the vendored client, and on
    success persists the returned session_id + csrftoken cookies. The
    plaintext credentials are never written to disk."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _make_test_config(self, tmp_path):
        cfg = _make_config(
            tmp_path,
            users={"alice": UserConfig(display_name="Alice")},
        )
        cfg.db_path = self._db_path
        return cfg

    async def _login_alice(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_login_persists_cookies_on_success(
        self, monkeypatch, tmp_path, client, app,
    ):
        from istota.credentials import store as secrets_store
        from istota.money._vendor.monarch_client import MonarchCookieAuth

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        # Stub the vendored client so the test never hits the network.
        async def fake_login(*, email, password, mfa_totp=None, **kw):
            assert email == "alice@example.com"
            assert password == "hunter2"
            assert mfa_totp == "123456"
            return MonarchCookieAuth(session_id="SID-new", csrftoken="CSRF-new")

        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={
                "email": "alice@example.com",
                "password": "hunter2",
                "mfa_totp": "123456",
            },
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        assert resp.status_code == 200, resp.text
        assert resp.json() == {"ok": True}
        # Cookies were persisted ...
        assert secrets_store.get_secret(
            self._db_path, "alice", "monarch", "session_id",
        ) == "SID-new"
        assert secrets_store.get_secret(
            self._db_path, "alice", "monarch", "csrftoken",
        ) == "CSRF-new"
        # ... and plaintext password did NOT leak into secrets.
        assert secrets_store.get_secret(
            self._db_path, "alice", "monarch", "password",
        ) is None

    async def test_login_returns_412_when_mfa_required(
        self, monkeypatch, tmp_path, client, app,
    ):
        from istota.money._vendor.monarch_client import MonarchMFARequired

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        async def fake_login(**kw):
            raise MonarchMFARequired("MFA token required")
        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "a@b.com", "password": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 412
        # Structured rather than prose: the client distinguishes the two
        # challenge kinds (and both from a bad password) on this code.
        detail = resp.json()["detail"]
        assert detail["code"] == "mfa_required"
        assert "MFA token required" in detail["message"]

    async def test_login_returns_503_when_cloudflare_blocks(
        self, monkeypatch, tmp_path, client, app,
    ):
        from istota.money._vendor.monarch_client import MonarchCloudflareBlocked

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        async def fake_login(**kw):
            raise MonarchCloudflareBlocked("blocked")
        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "a@b.com", "password": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 503

    async def test_login_returns_401_on_bad_credentials(
        self, monkeypatch, tmp_path, client, app,
    ):
        from istota.money._vendor.monarch_client import MonarchAuthError

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        async def fake_login(**kw):
            raise MonarchAuthError("wrong password")
        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "a@b.com", "password": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 401

    async def test_login_returns_structured_email_otp_challenge(
        self, monkeypatch, tmp_path, client, app,
    ):
        """The UI has to tell "we emailed you a code" apart from "wrong
        password" without matching on prose, so the code is machine-readable."""
        from istota.money._vendor.monarch_client import MonarchEmailOTPRequired

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        async def fake_login(**kw):
            raise MonarchEmailOTPRequired("Retrieve the code from your email")
        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "a@b.com", "password": "x"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 412
        assert resp.json()["detail"]["code"] == "email_otp_required"

    async def test_login_forwards_the_email_otp_code(
        self, monkeypatch, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        seen: dict = {}

        async def fake_login(**kw):
            seen.update(kw)
            from istota.money._vendor.monarch_client import MonarchCookieAuth
            return MonarchCookieAuth(session_id="s", csrftoken="c")
        monkeypatch.setattr(
            "istota.money._vendor.monarch_client.MonarchClient.login_with_credentials",
            staticmethod(fake_login),
        )

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "a@b.com", "password": "x", "email_otp": "820512"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert seen["email_otp"] == "820512"

    async def test_login_returns_400_on_missing_fields(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "", "password": ""},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_login_requires_auth(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "x", "password": "y"},
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 401

    async def test_login_rejects_bad_origin(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login_alice(client, app)

        resp = await client.post(
            "/istota/api/money/monarch/login",
            json={"email": "x", "password": "y"},
            cookies=cookies,
            headers={"origin": "https://evil.example.com"},
        )
        assert resp.status_code == 403


# ============================================================================
# Phase 6 — profile + resources endpoints
# ============================================================================

@_needs_web_deps
class TestProfileEndpoints:
    """Settings → profile section: scalars, list fields, validation, scoping."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        # Phase 5 store needs the secret key, but profile tests don't depend on it.
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path
        import istota.webui.app as mod
        # Patched here so teardown restores it; `_login` only sets its answer.
        monkeypatch.setattr(mod, "_nc_oauth2_userinfo", AsyncMock())

    def _make_test_config(self, tmp_path):
        cfg = _make_config(
            tmp_path,
            users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob")},
        )
        cfg.db_path = self._db_path
        return cfg

    async def _login(self, client, username="alice", display="Alice"):
        """Drive the login through the OCS userinfo path so the test can
        supply a separate display name (NC's built-in OAuth2 token
        response does not carry display_name; production fetches it from
        OCS when the token's ``user_id`` is absent)."""
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"access_token": "stub"})
        mod._nc_oauth2_userinfo.return_value = {
            "id": username,
            "displayname": display,
        }
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_callback_seeds_profile(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        await self._login(client, "alice", "Alice the Great")
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p is not None
        assert p.display_name == "Alice the Great"

    async def test_get_profile_returns_seeded_row(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert body["profile"]["user_id"] == "alice"
        # Never chosen (#978); the settings page shows it as UTC.
        assert body["profile"]["timezone"] == ""
        assert body["profile"]["briefing_email_html"] is True

    async def test_update_profile_briefing_email_html(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"briefing_email_html": False},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.briefing_email_html is False

        got = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert got.json()["profile"]["briefing_email_html"] is False

    async def test_update_profile_briefing_email_html_rejects_non_bool(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"briefing_email_html": 3},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_nav_badge_preference_live_save(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        profile = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert profile.json()["profile"]["show_nav_unread_badges"] is False
        for enabled in (True, False):
            saved = await client.put(
                "/istota/api/settings/profile", json={"show_nav_unread_badges": enabled},
                cookies=cookies, headers={"origin": "https://example.com"},
            )
            assert saved.status_code == 200
            me = await client.get("/istota/api/me", cookies=cookies)
            assert me.json()["show_nav_unread_badges"] is enabled
            profile = await client.get("/istota/api/settings/profile", cookies=cookies)
            assert profile.json()["profile"]["show_nav_unread_badges"] is enabled
            # The save reaches the running process's config on its next
            # refresh. Unthrottled here: the request path refreshes at most once
            # a second, so which of the two saves it saw depended on load
            # (ISSUE-1105), and the old final read of the cache passed on a
            # quiet machine only because no refresh had run at all.
            refresh_user_profiles_if_changed(cfg)
            assert cfg.users["alice"].show_nav_unread_badges is enabled

    @pytest.mark.parametrize("invalid", [1, "true", "invalid", None, [], {}])
    async def test_nav_badge_preference_rejects_invalid_boolean(self, tmp_path, client, app, invalid):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.put(
            "/istota/api/settings/profile", json={"show_nav_unread_badges": invalid},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_nav_badge_preference_managed(self, tmp_path, client, app):
        from istota import user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        user_profiles.provision_user(self._db_path, "alice", {"show_nav_unread_badges": True}, mode="managed")
        unchanged = await client.put(
            "/istota/api/settings/profile", json={"show_nav_unread_badges": True},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert unchanged.status_code == 200
        resp = await client.put(
            "/istota/api/settings/profile", json={"show_nav_unread_badges": False},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 409
        me = await client.get("/istota/api/me", cookies=cookies)
        assert me.json()["show_nav_unread_badges"] is True

    async def test_nav_badge_me_uses_config_when_profile_missing(self, tmp_path, client, app):
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        cfg.users["alice"].show_nav_unread_badges = True
        with db.get_db(self._db_path) as conn:
            conn.execute("DELETE FROM user_profiles WHERE user_id = 'alice'")
        me = await client.get("/istota/api/me", cookies=cookies)
        assert me.json()["show_nav_unread_badges"] is True
        profile = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert profile.json()["profile"]["show_nav_unread_badges"] is True

    async def test_get_profile_timezone_follow_location_defaults_off(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json()["profile"]["timezone_follow_location"] is False

    async def test_update_profile_timezone_follow_location(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"timezone_follow_location": True},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.timezone_follow_location is True

        got = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert got.json()["profile"]["timezone_follow_location"] is True

    async def test_update_profile_timezone_follow_location_rejects_non_bool(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"timezone_follow_location": 3},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_get_profile_external_turn_display_defaults_collapsed(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json()["profile"]["external_turn_display"] == "collapsed"

    async def test_update_profile_external_turn_display(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"external_turn_display": "hidden"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.external_turn_display == "hidden"

        got = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert got.json()["profile"]["external_turn_display"] == "hidden"

    async def test_get_profile_relay_delivery_defaults_to_no_preference(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert resp.status_code == 200
        profile = resp.json()["profile"]
        assert profile["relay_delivery"] == ""
        options = {o["value"]: o["available"] for o in profile["relay_delivery_options"]}
        # No room, no WhatsApp and no SMS on this config: only the default.
        assert options == {"": True, "room": False, "whatsapp": False, "sms": False}

    async def test_relay_delivery_options_reflect_a_private_room(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        from istota import db
        with db.get_db(self._db_path) as conn:
            db.create_web_chat_room(conn, "alice", "assistant")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        options = {o["value"]: o["available"]
                   for o in resp.json()["profile"]["relay_delivery_options"]}
        assert options["room"] is True

    async def test_update_profile_relay_delivery(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"relay_delivery": "whatsapp"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        assert user_profiles.get_profile(self._db_path, "alice").relay_delivery == "whatsapp"
        got = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert got.json()["profile"]["relay_delivery"] == "whatsapp"

    async def test_update_profile_relay_delivery_rejects_an_unknown_value(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"relay_delivery": "talk"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_external_turn_display_reaches_chat_config_without_a_restart(
        self, tmp_path, client, app,
    ):
        """The pane and the transcript must not disagree about the setting.

        `/chat/config` is the only place the chat store reads it, and it used to
        resolve it off `_config.users` — an in-memory snapshot rebuilt only at
        startup and on SIGHUP. `PUT /settings/profile` writes the row and
        deliberately syncs nothing in memory, so the pane showed the new value
        (its own read is live) while the transcript kept applying the old one
        until the web process was restarted.
        """
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        before = await client.get("/istota/api/chat/config", cookies=cookies)
        assert before.json()["external_turn_display"] == "collapsed"

        await client.put(
            "/istota/api/settings/profile",
            json={"external_turn_display": "full"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )

        after = await client.get("/istota/api/chat/config", cookies=cookies)
        assert after.json()["external_turn_display"] == "full"

    async def test_chat_read_on_view_saves_and_reaches_chat_config_live(
        self, tmp_path, client, app,
    ):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        profile = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert profile.json()["profile"]["chat_read_on_view"] is True
        before = await client.get("/istota/api/chat/config", cookies=cookies)
        assert before.json()["chat_read_on_view"] is True

        for enabled in (False, True):
            saved = await client.put(
                "/istota/api/settings/profile", json={"chat_read_on_view": enabled},
                cookies=cookies, headers={"origin": "https://example.com"},
            )
            assert saved.status_code == 200
            profile = await client.get("/istota/api/settings/profile", cookies=cookies)
            assert profile.json()["profile"]["chat_read_on_view"] is enabled
            after = await client.get("/istota/api/chat/config", cookies=cookies)
            assert after.json()["chat_read_on_view"] is enabled

    @pytest.mark.parametrize("invalid", [0, "false", None, []])
    async def test_chat_read_on_view_rejects_invalid_boolean(self, tmp_path, client, app, invalid):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile", json={"chat_read_on_view": invalid},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_chat_config_carries_the_authenticated_username(
        self, tmp_path, client, app,
    ):
        """The send queue's storage key is built from this (ISSUE-238).

        A queued message is persisted per room under `<user>:room:<token>`,
        because a shared Talk room has one token across every member — so on a
        browser profile two people take turns using, a bare token would restore
        one person's unsent message into the other's transcript. It rides this
        endpoint rather than `GET /me` because the chat store awaits this one
        before anything else, and the restore happens in that same `init()`.
        """
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/chat/config", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json()["user_id"] == "alice"

    async def test_update_profile_external_turn_display_rejects_unknown(
        self, tmp_path, client, app,
    ):
        # Three values, and a hand-supplied fourth is a 400 rather than a
        # silently stored string the client would fall back to `collapsed` on —
        # the pane would then show a selection nobody made.
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"external_turn_display": "sideways"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_partial(self, tmp_path, client, app):
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "logs-room", "alice", origin="talk", name="logs")
            db.add_room_member(conn, "logs-room", "alice")
            db.add_room_binding(conn, "logs-room", "talk", "alice-logs")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"timezone": "America/Los_Angeles", "log_channel": "alice-logs"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.timezone == "America/Los_Angeles"
        assert p.log_channel == "alice-logs"
        assert p.display_name == "Alice"  # untouched

    async def test_a_channel_field_may_not_name_someone_elses_conversation(
        self, tmp_path, client, app,
    ):
        """`alerts_channel` was the shortest way around the descriptor check and
        a standing write on its own: `merge_into_user_config` copies the row onto
        the runtime config and `resolve_destinations` returns it as the alert
        destination, so one unchecked PUT redirected every alert (ISSUE-475)."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "bobs-room", "bob", origin="talk", name="bob's")
            db.add_room_member(conn, "bobs-room", "bob")
            db.add_room_binding(conn, "bobs-room", "talk", "conv-bob")

        for field in ("alerts_channel", "log_channel"):
            resp = await client.put(
                "/istota/api/settings/profile",
                json={field: "conv-bob"},
                cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 400, field
            assert "conversation" in resp.json()["detail"].lower(), field

        p = user_profiles.get_profile(self._db_path, "alice")
        assert not p.alerts_channel
        assert not p.log_channel

    async def test_a_channel_field_cannot_authorize_a_route_to_itself(
        self, tmp_path, client, app,
    ):
        """The bypass the pair would otherwise make: set the channel to a
        stranger's conversation, and the descriptor check — which counts the
        user's own channels as authorized — then accepts a route to it. The
        channel write is checked against the room registry alone, never against
        the set it feeds."""
        from istota import user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")

        first = await client.put(
            "/istota/api/settings/profile",
            json={"alerts_channel": "conv-bob"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert first.status_code == 400

        second = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": "talk:conv-bob"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert second.status_code == 400

        p = user_profiles.get_profile(self._db_path, "alice")
        assert not p.alerts_channel
        assert p.routing == {}

    async def test_an_operator_set_route_survives_an_unrelated_save(
        self, tmp_path, client, app,
    ):
        """`routing` is one field carrying every purpose and the client diffs
        top-level keys, so editing the alert route resubmits the log route with
        it. A descriptor identical to the stored one is not re-judged, or an
        operator-set log route would refuse the user's own edit on a row the
        page offers no way to correct."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "mine", "alice", origin="talk", name="mine")
            db.add_room_member(conn, "mine", "alice")
            db.add_room_binding(conn, "mine", "talk", "conv-mine")
        # What `istota user ensure --route` leaves behind: a conversation the
        # room registry has never heard of.
        user_profiles.update_profile(
            self._db_path, "alice",
            routing={"log": "talk:conv-operator-set"},
            default_destination="web:web-operator-set",
        )

        resp = await client.put(
            "/istota/api/settings/profile",
            json={
                "routing": {
                    "log": "talk:conv-operator-set",
                    "alert": "talk:conv-mine",
                },
                "default_destination": "web:web-operator-set",
            },
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {
            "log": "talk:conv-operator-set",
            "alert": "talk:conv-mine",
        }
        assert p.default_destination == "web:web-operator-set"

    async def test_update_profile_lists(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"email_addresses": ["a@x.com", "b@x.com"], "trusted_email_senders": ["*@trusted.org"]},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.email_addresses == ["a@x.com", "b@x.com"]
        assert p.trusted_email_senders == ["*@trusted.org"]

    async def test_update_profile_routing_and_default_destination(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"default_destination": "both", "routing": {"alert": "email"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.default_destination == "both"
        assert p.routing == {"alert": "email"}

    async def test_update_profile_log_route_round_trips(self, tmp_path, client, app):
        # The log destination is stored as routing["log"] (D5: one descriptor
        # control, no separate raw log_channel field in the UI).
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"log": "ntfy"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {"log": "ntfy"}
        # And it comes back on the GET so the card can render it.
        got = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert got.json()["profile"]["routing"]["log"] == "ntfy"

    async def test_update_profile_log_route_none_disables(self, tmp_path, client, app):
        # "(off)" in the UI writes the explicit "none" sentinel so the log can be
        # turned off even when a log_channel is provisioned. It must validate.
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"log": "none"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        from istota import user_profiles
        assert user_profiles.get_profile(self._db_path, "alice").routing == {"log": "none"}

    async def test_update_profile_rejects_unknown_log_route_surface(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"log": "carrier-pigeon"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_accepts_web_routing_surface(self, tmp_path, client, app):
        # Web chat is a registered, user-routable surface (ISSUE-121), so an
        # alert/log route to it is valid on the wire.
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": "web", "log": "web"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_update_profile_rejects_unknown_routing_surface(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": "carrier-pigeon"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_rejects_unknown_routing_purpose(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"bogus_purpose": "email"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_rejects_unknown_field(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"evil": "value"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_rejects_bad_type(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"email_addresses": "not-a-list"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_update_profile_csrf_required(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"timezone": "UTC"},
            cookies=cookies,
            headers={"origin": "https://evil.example.com"},
        )
        assert resp.status_code == 403

    async def test_update_profile_requires_auth(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"timezone": "UTC"},
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 401

    async def test_per_user_scoping(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        await client.put(
            "/istota/api/settings/profile",
            json={"log_channel": "alice-only"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        from istota import user_profiles
        bob = user_profiles.get_profile(self._db_path, "bob")
        # Bob has no row yet; alice's update must not have created one.
        assert bob is None

    async def test_update_disabled_modules_takes_effect_immediately(self, tmp_path, client, app):
        # Regression: is_module_enabled must reflect the new value on the
        # very next call. Previously this only updated the user_profiles
        # row, while is_module_enabled kept reading the stale in-memory
        # UserConfig — the module stayed accessible until SIGHUP.
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        import istota.webui.app as mod
        assert mod._config.is_module_enabled("alice", "feeds") is True
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"disabled_modules": ["feeds"]},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert mod._config.is_module_enabled("alice", "feeds") is False

    async def test_disabled_modules_rejects_unknown(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"disabled_modules": ["bogus_module"]},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_disabled_modules_accepts_health(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.put(
            "/istota/api/settings/profile",
            json={"disabled_modules": ["health"]},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_web_is_offered_as_a_delivery_surface(self, tmp_path, client, app):
        # The routing dropdowns are built from this list, and nothing asserted
        # it carried `web` — the frontend's offline fallback names it, so a
        # server that stopped doing so would have looked fine in every test
        # (ISSUE-473).
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert "web" in resp.json()["profile"]["delivery_surfaces"]

    async def test_web_rooms_are_offered_as_route_targets(self, tmp_path, client, app):
        """The rooms a `web:<token>` route can name, so the UI can pin one
        instead of leaving a bare `web` to resolve to whichever room the server
        picks (ISSUE-473)."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            general = db.ensure_default_web_chat_room(conn, "alice")
            ideas = db.create_web_chat_room(conn, "alice", "ideas")
            # bob's room is his; a shared room is a delivery target the user can
            # choose deliberately, unlike the implicit default.
            db.create_web_chat_room(conn, "bob", "bob's room")

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        rooms = resp.json()["profile"]["web_rooms"]
        assert [r["token"] for r in rooms] == [general.token, ideas.token]
        assert [r["name"] for r in rooms] == ["general", "ideas"]
        assert rooms[0]["default"] is True
        assert rooms[1]["default"] is False

    async def test_web_rooms_omits_rooms_the_user_hid(self, tmp_path, client, app):
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            hidden = db.create_web_chat_room(conn, "alice", "old")
            db.update_web_chat_room(conn, hidden.id, archived=True)

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        rooms = resp.json()["profile"]["web_rooms"]
        assert hidden.token not in {r["token"] for r in rooms}

    async def test_web_rooms_omits_a_room_the_registry_archived(
        self, tmp_path, client, app,
    ):
        """`archive_orphaned_talk_rooms` sets `rooms.archived` when the bot
        leaves a Nextcloud conversation, and leaves the per-user handle and the
        membership row alone — so a picker filtering on the handle alone kept
        offering the room while the sidebar hid it. A route pinned to one
        delivers into a transcript no surface renders, and reports success
        (ISSUE-478)."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            for token, name in (("conv-live", "team"), ("conv-gone", "old crew")):
                db.register_room(conn, token, "alice", origin="talk", name=name)
                db.ensure_web_chat_handle(conn, "alice", token, name)
            # The real producer, rather than a hand-written UPDATE: the bot is
            # no longer in `conv-gone`.
            assert db.archive_orphaned_talk_rooms(conn, {"conv-live"}) == 1
        with db.get_db(self._db_path) as conn:
            # The two rows the archiver deliberately leaves behind, which are
            # the whole reason the handle-only filter went on offering it.
            assert db.is_room_member(conn, "conv-gone", "alice")
            assert "conv-gone" in {
                h.token for h in db.list_web_chat_rooms(conn, "alice")
            }

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        picker = {r["token"] for r in resp.json()["profile"]["web_rooms"]}
        assert "conv-gone" not in picker
        assert "conv-live" in picker

        # The picker is a *subset* of the sidebar, not its equal: the sidebar is
        # registry-driven and mints a missing handle as it lists, while this is
        # handle-driven, so a member room with no handle yet is in one and not
        # the other. Both rooms here have live handles, so the interesting half
        # is that the archived one is in neither.
        sidebar = {
            r["token"]
            for r in (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"]
        }
        assert "conv-gone" not in sidebar
        assert picker <= sidebar

    async def test_web_rooms_omits_a_room_whose_registry_row_is_gone(
        self, tmp_path, client, app,
    ):
        """No shipped path produces this — `delete_room` takes every handle with
        the row (ISSUE-134) — so the state is built by hand and the guard is
        defence in depth. It is worth holding because `db.room_display_name`
        papers over a missing row with the handle's own name, so such an option
        would render as an ordinary room rather than as anything wrong."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-dead", "alice", origin="talk", name="gone")
            db.ensure_web_chat_handle(conn, "alice", "conv-dead", "gone")
            conn.execute("DELETE FROM rooms WHERE token = ?", ("conv-dead",))

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert "conv-dead" not in {
            r["token"] for r in resp.json()["profile"]["web_rooms"]
        }

    async def test_web_rooms_omits_a_room_the_user_dismissed(
        self, tmp_path, client, app,
    ):
        """The web hide action tombstones the room, and the poll-time backfill
        re-adds membership — so membership alone cannot keep it hidden, and the
        picker has to read the tombstone the sidebar reads."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-hid", "alice", origin="talk", name="noise")
            db.ensure_web_chat_handle(conn, "alice", "conv-hid", "noise")
            db.dismiss_room(conn, "conv-hid", "alice")
            assert db.is_room_member(conn, "conv-hid", "alice")

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert "conv-hid" not in {
            r["token"] for r in resp.json()["profile"]["web_rooms"]
        }

    async def test_web_rooms_keep_shared_and_channel_rooms_the_user_can_see(
        self, tmp_path, client, app,
    ):
        """The control against reading the visibility filter as a licence to
        drop the two classes the picker offers on purpose. Both are refused as
        the *implicit* default and both stay pickable, marked."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "shared-1", "bob", origin="talk", name="team")
            db.add_room_member(conn, "shared-1", "alice")
            db.add_room_member(conn, "shared-1", "bob")
            db.ensure_web_chat_handle(conn, "alice", "shared-1", "team")
            db.register_room(conn, "chan-log", "alice", origin="talk", name="logs")
            db.ensure_web_chat_handle(conn, "alice", "chan-log", "logs")
            conn.execute(
                "UPDATE user_profiles SET log_channel = ? WHERE user_id = ?",
                ("chan-log", "alice"),
            )

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        by_token = {r["token"]: r for r in resp.json()["profile"]["web_rooms"]}
        assert by_token["shared-1"]["shared"] is True
        assert by_token["chan-log"]["channel"] is True

    async def test_web_rooms_keep_a_talk_room_the_bot_is_still_in(
        self, tmp_path, client, app,
    ):
        """The control against filtering by origin. A Talk-origin room bound to
        `web` is a legitimate `web:<token>` target — it is the room most users
        would actually pin, being the one the bot provisioned for them — so what
        is missing is a visibility filter, not an origin one (ISSUE-473)."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-gen", "alice", origin="talk", name="general")
            db.ensure_web_chat_handle(conn, "alice", "conv-gen", "general")
            assert db.archive_orphaned_talk_rooms(conn, {"conv-gen"}) == 0

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        by_token = {r["token"]: r for r in resp.json()["profile"]["web_rooms"]}
        assert by_token["conv-gen"]["name"] == "general"

    async def test_unavailable_web_rooms_names_a_dead_pin(
        self, tmp_path, client, app,
    ):
        """The mark on the pinned option is the server's assertion, not the
        client's inference (ISSUE-478). A route pinned to a room the archiver
        has taken out still delivers, into a transcript nothing renders."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-gone", "alice", origin="talk", name="old crew")
            db.ensure_web_chat_handle(conn, "alice", "conv-gone", "old crew")
        user_profiles.update_profile(
            self._db_path, "alice", routing={"alert": "web:conv-gone"},
        )
        with db.get_db(self._db_path) as conn:
            assert db.archive_orphaned_talk_rooms(conn, set()) == 1

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["unavailable_web_rooms"] == ["conv-gone"]
        assert "conv-gone" not in {r["token"] for r in p["web_rooms"]}

    async def test_unavailable_web_rooms_spares_a_room_with_no_handle(
        self, tmp_path, client, app,
    ):
        """The control that decides the whole design. `_user_web_rooms` is
        handle-driven, so a member room whose handle has not been minted yet —
        a Talk room belonging to someone who has never opened /chat — is absent
        from the picker and delivers perfectly well. Keying the mark on absence
        would call that working route broken, which is exactly what the Talk
        picker was spared."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            # Registered and joined, never listed — so no handle exists.
            db.register_room(conn, "conv-fresh", "alice", origin="talk", name="team")
            assert db.visible_room(conn, "alice", "conv-fresh") is not None
        user_profiles.update_profile(
            self._db_path, "alice", routing={"alert": "web:conv-fresh"},
        )

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert "conv-fresh" not in {r["token"] for r in p["web_rooms"]}
        assert p["unavailable_web_rooms"] == []

    async def test_unavailable_web_rooms_says_nothing_about_a_stranger_s_room(
        self, tmp_path, client, app,
    ):
        """Membership gates the answer, and that is security rather than
        filtering: replying "unavailable" for somebody else's archived room
        while staying silent about a token naming nothing would make this the
        room-directory oracle `_validate_descriptor_rooms` refuses to be."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "bobs-room", "bob", origin="web", name="bob's")
            db.set_room_archived(conn, "bobs-room", True)
        user_profiles.update_profile(
            self._db_path, "alice",
            routing={"alert": "web:bobs-room", "log": "web:no-such-room"},
        )

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["unavailable_web_rooms"] == []

    async def test_default_room_name_names_the_pinned_room(
        self, tmp_path, client, app,
    ):
        """The iOS voice sheet's label: the room a recording would land in,
        read without minting the pinned room's web view."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-pin", "alice", origin="talk", name="crew")
            db.add_room_member(conn, "conv-pin", "alice")
        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["default_room_name"] == "general"

        user_profiles.update_profile(self._db_path, "alice", default_room="conv-pin")
        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["default_room_name"] == "crew"
        with db.get_db(self._db_path) as conn:
            assert "conv-pin" not in {h.token for h in db.list_web_chat_rooms(conn, "alice")}

    async def test_ignored_default_room_names_a_pin_that_has_gone_dead(
        self, tmp_path, client, app,
    ):
        """ISSUE-479. `default_room` is the third pinned web token and ISSUE-478
        left it unmarked. An archived room trips a *terminal* arm — every reader
        discards the value and the heuristic answers instead — so the setting has
        silently stopped doing anything and the picker has to say so."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            general = db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-pin", "alice", origin="talk", name="crew")
            db.add_room_member(conn, "conv-pin", "alice")
            db.ensure_web_chat_handle(conn, "alice", "conv-pin", "crew")
        user_profiles.update_profile(self._db_path, "alice", default_room="conv-pin")
        with db.get_db(self._db_path) as conn:
            assert db.archive_orphaned_talk_rooms(conn, set()) == 1
            # The pin is dead, so delivery has quietly moved to the heuristic.
            assert db.default_web_room(conn, "alice").token == general.token

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["ignored_default_room"] == "conv-pin"
        assert "conv-pin" not in {r["token"] for r in p["web_rooms"]}

    async def test_ignored_default_room_spares_a_pin_the_user_merely_hid(
        self, tmp_path, client, app,
    ):
        """The control that decides which arms the mark covers (ISSUE-479). A
        dismissal is *recoverable*: `ensure_default_web_chat_room` un-hides the
        room on the next delivery, so the pin is working and marking it would be
        a false alarm. This is the case that made a single "unavailable"
        predicate over both fields wrong whichever way it was written."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-hid", "alice", origin="web", name="notes")
            db.add_room_member(conn, "conv-hid", "alice")
            db.ensure_web_chat_handle(conn, "alice", "conv-hid", "notes")
            db.dismiss_room(conn, "conv-hid", "alice")
        user_profiles.update_profile(self._db_path, "alice", default_room="conv-hid")

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["ignored_default_room"] == ""
        # And the pin really is honoured — the writer puts the room back.
        with db.get_db(self._db_path) as conn:
            assert db.ensure_default_web_chat_room(conn, "alice").token == "conv-hid"

    async def test_ignored_default_room_covers_a_room_the_user_left(
        self, tmp_path, client, app,
    ):
        """The arm a membership gate would have hidden. `_unavailable_web_room_pins`
        needs one to avoid being a room-directory oracle; this predicate is asked
        only about the caller's own profile value, so it can report the third
        terminal arm instead of going quiet on it (ISSUE-479)."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "conv-left", "bob", origin="web", name="team")
            db.ensure_web_chat_handle(conn, "alice", "conv-left", "team")
        user_profiles.update_profile(self._db_path, "alice", default_room="conv-left")

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["ignored_default_room"] == "conv-left"

    async def test_ignored_default_room_is_empty_when_the_pin_is_live(
        self, tmp_path, client, app,
    ):
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "ideas")
        user_profiles.update_profile(
            self._db_path, "alice", default_room=room.token,
        )

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["ignored_default_room"] == ""
        assert p["default_room"] == room.token

    async def test_ignored_default_room_echoes_the_stored_token_verbatim(
        self, tmp_path, client, app,
    ):
        """The mark is compared client-side against the payload's own
        `default_room`, so the two keys have to carry the same string. This
        endpoint strips a `room:` value on the way in, but the CLI and a direct
        write do not — and `configured_default_room` strips before reading for
        exactly that reason, so returning the stripped form would leave a padded
        pin permanently unmarkable."""
        from istota import user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        user_profiles.update_profile(
            self._db_path, "alice", default_room=" conv-padded ",
        )

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["ignored_default_room"] == p["default_room"] == " conv-padded "

    async def test_ignored_default_room_is_empty_when_nothing_is_pinned(
        self, tmp_path, client, app,
    ):
        # An unset field is not a dead pin, and `configured_default_room` answers
        # `None` for both — so the emptiness test has to come first.
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")

        p = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert p["default_room"] == ""
        assert p["ignored_default_room"] == ""

    async def test_a_web_route_may_name_a_room(self, tmp_path, client, app):
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "ideas")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": f"web:{room.token}"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {"alert": f"web:{room.token}"}

    async def test_the_default_room_round_trips(self, tmp_path, client, app):
        """ISSUE-477. One configured room token, answering for both surfaces,
        saved through the same membership check a `web:` route leaf gets."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "ideas")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"default_room": room.token},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert user_profiles.get_profile(
            self._db_path, "alice",
        ).default_room == room.token

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        assert resp.json()["profile"]["default_room"] == room.token

    async def test_the_default_room_may_not_name_someone_elses_room(
        self, tmp_path, client, app,
    ):
        """The setting decides where every bare `web` and bare `talk` lands, so
        an unchecked write here is the standing post ISSUE-473 closed, reached
        by a shorter route than a descriptor."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            bobs = db.create_web_chat_room(conn, "bob", "bob's room")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"default_room": bobs.token},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400
        assert "room" in resp.json()["detail"].lower()
        assert user_profiles.get_profile(self._db_path, "alice").default_room == ""

    async def test_an_unchanged_default_room_is_not_re_judged(
        self, tmp_path, client, app,
    ):
        """The operator exemption: a room only an operator could have set must
        not refuse the user's own unrelated edit, on a row the page offers no
        way to correct. Same skip `default_destination` and the routes get."""
        from istota import user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        user_profiles.ensure_profile(self._db_path, "alice", display_name="Alice")
        user_profiles.update_profile(
            self._db_path, "alice", default_room="room-operator-set",
        )

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"default_room": "room-operator-set", "display_name": "Alice B"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.default_room == "room-operator-set"
        assert p.display_name == "Alice B"

    async def test_the_default_room_can_be_cleared(self, tmp_path, client, app):
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "ideas")
        user_profiles.update_profile(
            self._db_path, "alice", default_room=room.token,
        )

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"default_room": ""},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert user_profiles.get_profile(self._db_path, "alice").default_room == ""

    async def test_a_web_route_may_not_name_someone_elses_room(
        self, tmp_path, client, app,
    ):
        """A room token is not a secret — the room settings pane offers a copy
        button — so accepting any token here is a write into a transcript the
        caller has no part in, on every alert (ISSUE-473)."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            bobs = db.create_web_chat_room(conn, "bob", "bob's room")

        for field, payload in (
            ("routing", {"routing": {"alert": f"web:{bobs.token}"}}),
            ("default_destination", {"default_destination": f"web:{bobs.token}"}),
        ):
            resp = await client.put(
                "/istota/api/settings/profile",
                json=payload,
                cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 400, field
            assert "room" in resp.json()["detail"].lower(), field

        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {}
        assert bobs.token not in (p.default_destination or "")

    async def test_a_web_route_may_not_name_a_room_shared_with_the_caller(
        self, tmp_path, client, app,
    ):
        # Membership is necessary and no longer sufficient (multiplayer Stage
        # 17): delivery drops personal content in a room another human reads,
        # so a route onto one would save and deliver nothing. Refused at save.
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "shared-1", "bob", origin="talk", name="team")
            db.add_room_member(conn, "shared-1", "alice")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": "web:shared-1"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400
        assert "shared" in resp.text
        p = user_profiles.get_profile(self._db_path, "alice")
        assert not (p and p.routing)

    async def test_a_talk_route_is_checked_against_the_talk_conversations(
        self, tmp_path, client, app,
    ):
        """A Talk token is a Nextcloud conversation id, not a row in the web
        registry, so the two surfaces ask different questions of different
        tables (ISSUE-475). Here the conversation is a valid Talk target and no
        kind of web room at all, and it is accepted."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            # A web room of alice's, so the web list is non-empty and the
            # assertion below is about the Talk ref being absent from it rather
            # than about the list being empty.
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "talk-1", "alice", origin="talk", name="team")
            db.add_room_member(conn, "talk-1", "alice")
            db.add_room_binding(conn, "talk-1", "talk", "p8vt2cnd")

        resp = await client.put(
            "/istota/api/settings/profile",
            json={"routing": {"alert": "talk:p8vt2cnd"}},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {"alert": "talk:p8vt2cnd"}

        profile = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]
        assert "p8vt2cnd" in {r["token"] for r in profile["talk_rooms"]}
        assert profile["web_rooms"]
        assert "p8vt2cnd" not in {r["token"] for r in profile["web_rooms"]}

    async def test_talk_conversations_are_offered_as_route_targets(
        self, tmp_path, client, app,
    ):
        """`talk:<token>` has been a valid descriptor everywhere and was offered
        nowhere — pinning alerts to a particular conversation was CLI-only, the
        same gap ISSUE-473 closed for web (ISSUE-475).

        Two sources, because the provisioned channels are the most useful picks
        and need not have registry rows: the user's own `alerts_channel` /
        `log_channel`, then every Talk-bound room they are a member of.
        """
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            conn.execute(
                "UPDATE user_profiles SET alerts_channel = ?, log_channel = ? "
                "WHERE user_id = ?",
                ("alerts-tok", "logs-tok", "alice"),
            )
            db.register_room(conn, "talk-1", "alice", origin="talk", name="team")
            db.add_room_member(conn, "talk-1", "alice")
            db.add_room_binding(conn, "talk-1", "talk", "conv-team")
            # bob's conversation: alice is not in it.
            db.register_room(conn, "talk-2", "bob", origin="talk", name="bob's")
            db.add_room_member(conn, "talk-2", "bob")
            db.add_room_binding(conn, "talk-2", "talk", "conv-bob")

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        rooms = resp.json()["profile"]["talk_rooms"]
        by_token = {r["token"]: r for r in rooms}
        assert set(by_token) == {"alerts-tok", "logs-tok", "conv-team"}
        assert by_token["alerts-tok"]["channel"] is True
        assert by_token["logs-tok"]["channel"] is True
        assert by_token["conv-team"]["channel"] is False
        assert by_token["conv-team"]["name"] == "team"

    async def test_an_alert_route_may_not_name_someone_elses_conversation(
        self, tmp_path, client, app,
    ):
        """The hole ISSUE-473 closed for web, open on Talk: the bot is a
        participant in every user's conversations, so a saved `talk:<token>`
        naming somebody else's is a standing write into their transcript on
        every alert. Membership, as on web."""
        from istota import db, user_profiles

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "talk-2", "bob", origin="talk", name="bob's")
            db.add_room_member(conn, "talk-2", "bob")
            db.add_room_binding(conn, "talk-2", "talk", "conv-bob")

        for field, payload in (
            ("routing", {"routing": {"alert": "talk:conv-bob"}}),
            ("default_destination", {"default_destination": "talk:conv-bob"}),
        ):
            resp = await client.put(
                "/istota/api/settings/profile",
                json=payload,
                cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 400, field
            assert "conversation" in resp.json()["detail"].lower(), field

        p = user_profiles.get_profile(self._db_path, "alice")
        assert p.routing == {}
        assert "conv-bob" not in (p.default_destination or "")

    async def test_the_offered_talk_list_and_the_save_agree(
        self, tmp_path, client, app,
    ):
        """The assertion that catches a dropdown/save split: every conversation
        the picker offers must be one the save accepts. `_user_talk_rooms` and
        `_validate_descriptor_rooms` read one set for exactly this reason."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            conn.execute(
                "UPDATE user_profiles SET alerts_channel = ?, log_channel = ? "
                "WHERE user_id = ?",
                ("alerts-tok", "logs-tok", "alice"),
            )
            db.register_room(conn, "talk-1", "alice", origin="talk", name="team")
            db.add_room_member(conn, "talk-1", "alice")
            db.add_room_binding(conn, "talk-1", "talk", "conv-team")

        offered = (await client.get(
            "/istota/api/settings/profile", cookies=cookies,
        )).json()["profile"]["talk_rooms"]
        assert offered
        for room in offered:
            resp = await client.put(
                "/istota/api/settings/profile",
                json={"routing": {"alert": f"talk:{room['token']}"}},
                cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 200, room

    async def test_web_rooms_omits_a_room_the_user_is_no_longer_in(
        self, tmp_path, client, app,
    ):
        # The list and the validation must agree, or the dropdown offers a room
        # the save then refuses.
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "shared-1", "bob", origin="talk", name="team")
            db.add_room_member(conn, "shared-1", "alice")
            db.ensure_web_chat_handle(conn, "alice", "shared-1", "team")
            db.remove_room_member(conn, "shared-1", "alice")

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        rooms = resp.json()["profile"]["web_rooms"]
        assert "shared-1" not in {r["token"] for r in rooms}

    async def test_web_rooms_flag_a_room_someone_else_reads(
        self, tmp_path, client, app,
    ):
        """The picker offers shared and machine-owned rooms — choosing one is
        allowed — but says which is which, since delivering a personal alert
        into a room another person reads is the thing the issue is about."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "shared-1", "bob", origin="talk", name="team")
            db.add_room_member(conn, "shared-1", "alice")
            db.add_room_member(conn, "shared-1", "bob")
            db.ensure_web_chat_handle(conn, "alice", "shared-1", "team")
            db.register_room(conn, "chan-log", "alice", origin="talk", name="logs")
            db.ensure_web_chat_handle(conn, "alice", "chan-log", "logs")
            conn.execute(
                "UPDATE user_profiles SET log_channel = ? WHERE user_id = ?",
                ("chan-log", "alice"),
            )

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        by_token = {r["token"]: r for r in resp.json()["profile"]["web_rooms"]}
        assert by_token["shared-1"]["shared"] is True
        assert by_token["shared-1"]["channel"] is False
        assert by_token["chan-log"]["channel"] is True
        general = next(r for r in by_token.values() if r["default"])
        assert general["shared"] is False and general["channel"] is False

    async def test_web_rooms_report_the_registry_name_not_the_stale_handle(
        self, tmp_path, client, app,
    ):
        """A handle minted before its room had a name keeps the "Talk room"
        placeholder for good — `ensure_web_chat_handle` is INSERT OR IGNORE and
        no writer refreshes it — so the picker listed a column of identical
        entries (ISSUE-474). The registry name is the current one."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            for token, later_name in (("talk-1", "team"), ("talk-2", "ops")):
                db.register_room(conn, token, "alice", origin="talk", name=None)
                db.add_room_member(conn, token, "alice")
                # What the web listing mints for a room with no name yet.
                db.ensure_web_chat_handle(conn, "alice", token, "Talk room")
                # What the Talk poller's backfill writes a cycle later.
                db.rename_room(conn, token, later_name)

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        by_token = {r["token"]: r for r in resp.json()["profile"]["web_rooms"]}
        assert by_token["talk-1"]["name"] == "team"
        assert by_token["talk-2"]["name"] == "ops"

    async def test_web_rooms_fall_back_to_the_handle_when_the_room_is_nameless(
        self, tmp_path, client, app,
    ):
        """The registry wins only when it has something. A room still waiting on
        its backfill keeps the placeholder rather than showing an empty label."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "talk-1", "alice", origin="talk", name=None)
            db.add_room_member(conn, "talk-1", "alice")
            db.ensure_web_chat_handle(conn, "alice", "talk-1", "Talk room")

        resp = await client.get("/istota/api/settings/profile", cookies=cookies)
        by_token = {r["token"]: r for r in resp.json()["profile"]["web_rooms"]}
        assert by_token["talk-1"]["name"] == "Talk room"

    async def test_the_room_picker_and_the_sidebar_agree_on_a_name(
        self, tmp_path, client, app,
    ):
        """The sidebar and the picker named the same room differently, because
        each spelled the registry-first rule out by hand and the picker did not.
        They read one helper now (ISSUE-474)."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client, "alice", "Alice")
        with db.get_db(self._db_path) as conn:
            db.ensure_default_web_chat_room(conn, "alice")
            db.register_room(conn, "talk-1", "alice", origin="talk", name=None)
            db.add_room_member(conn, "talk-1", "alice")
            db.ensure_web_chat_handle(conn, "alice", "talk-1", "Talk room")
            db.rename_room(conn, "talk-1", "team")

        listing = await client.get("/istota/api/chat/rooms", cookies=cookies)
        sidebar = {r["token"]: r["name"] for r in listing.json()["rooms"]}
        profile = await client.get("/istota/api/settings/profile", cookies=cookies)
        picker = {r["token"]: r["name"] for r in profile.json()["profile"]["web_rooms"]}
        assert picker == sidebar
        assert sidebar["talk-1"] == "team"

    async def test_a_colour_only_patch_answers_with_the_registry_name(
        self, tmp_path, client, app,
    ):
        """The client spreads this response over its room record, so a save that
        did not touch the name must not answer with the handle's mint-time one —
        that would overwrite a correct sidebar entry (ISSUE-474)."""
        from istota import db
        from istota.webui import app as web_app

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        with db.get_db(self._db_path) as conn:
            db.register_room(conn, "talk-1", "alice", origin="talk", name=None)
            db.add_room_member(conn, "talk-1", "alice")
            handle = db.ensure_web_chat_handle(conn, "alice", "talk-1", "Talk room")
            db.rename_room(conn, "talk-1", "team")

        d = web_app._chat_update_room("alice", handle.id, None, None, color="rose")
        assert d["name"] == "team"


@_needs_web_deps
class TestResourcesSettingsRemoved:
    """The /settings/resources surface was removed by the Resources sunset
    (folder mounts are now operator-only via `istota resource` / TOML; the
    web UI no longer lists resources). No API route handles it anymore — a
    GET falls through to the SvelteKit static catch-all as a 404, while a
    POST/DELETE hits the same catch-all and gets 405 (StaticFiles serves
    only GET/HEAD). Either proves the API handler is gone; the point is the
    request is never handled by a real resources endpoint."""

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._cfg = _make_config(tmp_path)

    async def _login(self, client):
        # Signed in, so the API's body guard lets the write reach routing.
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
        await client.get("/istota/callback", follow_redirects=False)

    async def test_get_returns_404(self, client, app):
        resp = await client.get("/istota/api/settings/resources")
        assert resp.status_code == 404

    async def test_post_is_unhandled(self, client, app):
        await self._login(client)
        resp = await client.post(
            "/istota/api/settings/resources",
            json={"type": "folder", "path": "/x"},
        )
        assert resp.status_code in (404, 405)

    async def test_delete_is_unhandled(self, client, app):
        await self._login(client)
        resp = await client.delete("/istota/api/settings/resources/1")
        assert resp.status_code in (404, 405)


@_needs_web_deps
class TestBriefingEndpoints:
    """Settings → briefings: list and upsert/delete briefing_configs rows."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _make_test_config(self, tmp_path):
        from istota.config import BriefingConfig
        cfg = _make_config(
            tmp_path,
            users={
                "alice": UserConfig(
                    display_name="Alice",
                    log_channel="logtoken",
                    alerts_channel="alertstoken",
                    briefings=[
                        BriefingConfig(
                            name="morning",
                            cron="0 7 * * 1-5",
                            conversation_token="logtoken",
                            output="talk",
                            components={"calendar": True},
                        ),
                    ],
                ),
            },
        )
        cfg.db_path = self._db_path
        return cfg

    async def _login(self, client):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_list_is_db_rows_only_each_with_an_id(self, tmp_path, client, app):
        # "morning" is only in the loaded config, never in briefing_configs:
        # with the TOML input retired, nothing outside the table is listed.
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        evening, _ = user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="evening",
            cron="0 19 * * *", conversation_token="logtoken", output="talk",
        )
        cookies = await self._login(client)
        resp = await client.get("/istota/api/settings/briefings", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert [(b["name"], b["id"]) for b in body["briefings"]] == [("evening", evening.id)]
        # Kept as a constant for one release so a cached client still works.
        assert all(b["managed"] == "db" for b in body["briefings"])
        # rooms come from log_channel / alerts_channel
        room_tokens = {r["token"] for r in body["rooms"]}
        assert "logtoken" in room_tokens
        assert "alertstoken" in room_tokens

    async def test_list_reports_an_admin_hold_by_display_name(self, tmp_path, client, app):
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        cfg.users["root"] = UserConfig(display_name="Rosa Admin")
        _patch_app(cfg)
        held, _ = user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="evening",
            cron="0 19 * * *", conversation_token="logtoken", output="talk",
        )
        user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="weekly",
            cron="0 9 * * 1", conversation_token="logtoken", output="talk",
        )
        user_briefings.set_hold(self._db_path, held.id, admin_id="root")
        cookies = await self._login(client)
        resp = await client.get("/istota/api/settings/briefings", cookies=cookies)
        rows = {b["name"]: b for b in resp.json()["briefings"]}
        assert rows["weekly"]["held"] is None
        assert rows["evening"]["held"]["by_label"] == "Rosa Admin"
        assert rows["evening"]["held"]["at"]
        assert "by" not in rows["evening"]["held"]

    async def test_owner_save_keeps_the_hold(self, tmp_path, client, app):
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        row, _ = user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="evening",
            cron="0 19 * * *", conversation_token="logtoken", output="talk",
            enabled=False,
        )
        user_briefings.set_hold(self._db_path, row.id, admin_id="root")
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "evening", "cron": "0 20 * * *",
                  "conversation_token": "logtoken", "output": "talk", "enabled": True},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        stored = user_briefings.get_briefing(self._db_path, "alice", "evening")
        assert stored.enabled is True
        assert stored.cron == "0 20 * * *"
        assert stored.admin_hold_by == "root"
        listed = await client.get("/istota/api/settings/briefings", cookies=cookies)
        assert listed.json()["briefings"][0]["held"] is not None

    async def test_post_creates_briefing(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={
                "name": "midday",
                "cron": "0 12 * * *",
                "conversation_token": "logtoken",
                "output": "talk",
            },
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["state"] == "created"
        assert body["id"] > 0

    async def test_post_idempotent_returns_noop(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        payload = {
            "name": "midday",
            "cron": "0 12 * * *",
            "conversation_token": "logtoken",
            "output": "talk",
        }
        await client.post(
            "/istota/api/settings/briefings",
            json=payload, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await client.post(
            "/istota/api/settings/briefings",
            json=payload, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["state"] == "noop"

    async def test_post_rejects_talk_without_token(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "x", "cron": "0 7 * * *", "output": "talk"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_post_rejects_unknown_output(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "x", "cron": "0 7 * * *", "output": "sms"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_outputs_lists_only_routable_surfaces(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        cfg.talk.enabled = True
        cfg.nextcloud.url = "https://cloud.example.com"
        cfg.email.enabled = True
        cfg.users["alice"].email_addresses = ["alice@example.com"]
        from istota.credentials import store
        store.set_secret(self._db_path, "alice", "ntfy", "topic", "alice-topic")
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.get(
            "/istota/api/settings/briefings", cookies=cookies,
        )
        assert resp.status_code == 200
        outputs = set(resp.json()["outputs"])
        # User-routable surfaces are offered — including web chat (ISSUE-121).
        assert {"talk", "email", "ntfy", "web"} <= outputs
        # Self-routing / inline surfaces are never offered.
        assert "istota_file" not in outputs
        assert "repl" not in outputs
        assert "stream" not in outputs

    async def test_an_output_nobody_set_up_is_not_offered(self, tmp_path, client, app):
        """#1414: ntfy is registered on every install, so it was offered, and
        preselected, to a user with no topic. The three pages read one list."""
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        cfg.talk.enabled = True  # registered, with no Nextcloud behind it
        cfg.email.enabled = True  # and alice has no address
        _patch_app(cfg)
        user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="pushed", cron="0 7 * * *", output="ntfy",
        )
        cookies = await self._login(client)

        async def get(path):
            resp = await client.get(f"/istota/api/settings/{path}", cookies=cookies)
            assert resp.status_code == 200
            return resp.json()

        briefings = await get("briefings")
        assert briefings["outputs"] == ["web"]
        # What is stored is reported as it is, and saves as it is.
        assert [b["output"] for b in briefings["briefings"]] == ["ntfy"]
        assert (await get("profile"))["profile"]["delivery_surfaces"] == ["web"]
        assert (await get("jobs"))["options"]["outputs"] == ["web"]
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "pushed", "cron": "0 8 * * *", "output": "ntfy"},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        stored = user_briefings.get_briefing(self._db_path, "alice", "pushed")
        assert (stored.cron, stored.output) == ("0 8 * * *", "ntfy")

    async def test_one_users_topic_offers_ntfy_to_nobody_else(self, tmp_path, client, app):
        from istota.credentials import store
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        store.set_secret(self._db_path, "bob", "ntfy", "topic", "bob-topic")
        cookies = await self._login(client)
        resp = await client.get("/istota/api/settings/briefings", cookies=cookies)
        assert "ntfy" not in resp.json()["outputs"]

    async def test_post_email_output_needs_no_token(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "e", "cron": "0 7 * * *", "output": "email"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_post_ntfy_output_accepted(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={"name": "n", "cron": "0 7 * * *", "output": "ntfy"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_post_legacy_both_still_parses(self, tmp_path, client, app):
        """`both` is kept as a silent back-compat alias — token still required
        because it expands to a talk leg."""
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.post(
            "/istota/api/settings/briefings",
            json={
                "name": "legacy", "cron": "0 7 * * *",
                "output": "both", "conversation_token": "logtoken",
            },
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200

    async def test_a_briefing_may_not_name_someone_elses_room(
        self, tmp_path, client, app,
    ):
        """The same standing write the alert route was hardened against, one row
        below it on the settings page and repeating on a cron schedule
        (ISSUE-475). Both spellings are checked: the descriptor's own room leaf,
        and the `conversation_token` beside a bare `talk`."""
        from istota import db

        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        with db.get_db(self._db_path) as conn:
            bobs = db.create_web_chat_room(conn, "bob", "bob's room")
            db.register_room(conn, "bobs-talk", "bob", origin="talk", name="bob's")
            db.add_room_member(conn, "bobs-talk", "bob")
            db.add_room_binding(conn, "bobs-talk", "talk", "conv-bob")

        for label, payload in (
            ("web descriptor", {"output": f"web:{bobs.token}"}),
            ("talk descriptor", {"output": "talk:conv-bob",
                                 "conversation_token": "logtoken"}),
            ("bare talk plus token", {"output": "talk",
                                      "conversation_token": "conv-bob"}),
        ):
            resp = await client.post(
                "/istota/api/settings/briefings",
                json={"name": "sneaky", "cron": "0 7 * * *", **payload},
                cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 400, label

    async def test_delete_db_briefing(self, tmp_path, client, app):
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        b, _ = user_briefings.ensure_briefing(
            self._db_path, user_id="alice", name="x",
            cron="0 7 * * *", conversation_token="t",
        )
        cookies = await self._login(client)
        resp = await client.delete(
            f"/istota/api/settings/briefings/{b.id}",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True

    async def test_delete_other_users_briefing_returns_404(self, tmp_path, client, app):
        from istota import user_briefings
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        b, _ = user_briefings.ensure_briefing(
            self._db_path, user_id="bob", name="x",
            cron="0 7 * * *", conversation_token="t",
        )
        cookies = await self._login(client)  # logged in as alice
        resp = await client.delete(
            f"/istota/api/settings/briefings/{b.id}",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404
        # Bob's briefing untouched
        rows = user_briefings.list_briefings(self._db_path, "bob")
        assert len(rows) == 1

    async def test_delete_negative_id_rejected(self, tmp_path, client, app):
        cfg = self._make_test_config(tmp_path)
        _patch_app(cfg)
        cookies = await self._login(client)
        resp = await client.delete(
            "/istota/api/settings/briefings/-1",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400


@_needs_web_deps
class TestChatUnreadRoomIndicators:
    """Stage 2 — unread counts in the rooms-list payload + mark-read endpoint."""

    @pytest.fixture(autouse=True)
    def _setup_db(self, tmp_path):
        from istota import db
        db_path = tmp_path / "test.db"
        db.init_db(db_path)
        self._db_path = db_path

    def _cfg(self, tmp_path):
        cfg = _make_config(tmp_path, users={"alice": UserConfig(display_name="Alice")})
        cfg.db_path = self._db_path
        return cfg

    async def _login(self, client):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={
            "user_id": "alice",
        })
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    def _room(self):
        from istota import db
        with db.get_db(self._db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Ideas")
        return room

    async def test_list_includes_unread_count(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        room = self._room()
        # first listing seeds the cursor at the (empty) max → 0, then we add
        # two assistant messages that should count as unread on the next list.
        import istota.webui.app as mod
        mod._chat_list_rooms("alice")  # first-surface init
        with db.get_db(self._db_path) as conn:
            db.add_message(conn, room.token, role="assistant", body="a1", origin_surface="web")
            db.add_message(conn, room.token, role="assistant", body="a2", origin_surface="web")
        cookies = await self._login(client)
        resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
        assert resp.status_code == 200
        rooms = {r["token"]: r for r in resp.json()["rooms"]}
        assert rooms[room.token]["unread_count"] == 2

    async def test_first_listing_initializes_to_zero(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        room = self._room()
        # pre-existing backlog before the room is ever listed in web
        with db.get_db(self._db_path) as conn:
            db.add_message(conn, room.token, role="assistant", body="old", origin_surface="web")
            db.add_message(conn, room.token, role="system", body="old2", origin_surface="web")
        cookies = await self._login(client)
        resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
        rooms = {r["token"]: r for r in resp.json()["rooms"]}
        # backlog treated as already-read → no flood
        assert rooms[room.token]["unread_count"] == 0

    async def test_mark_read_clears_count(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        room = self._room()
        import istota.webui.app as mod
        mod._chat_list_rooms("alice")
        with db.get_db(self._db_path) as conn:
            db.add_message(conn, room.token, role="assistant", body="a", origin_surface="web")
        cookies = await self._login(client)
        resp = await client.post(
            f"/istota/api/chat/rooms/{room.id}/read",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
        rooms = {r["token"]: r for r in resp.json()["rooms"]}
        assert rooms[room.token]["unread_count"] == 0

    async def test_mark_read_foreign_room_404(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        # a room owned by someone else
        with db.get_db(self._db_path) as conn:
            other = db.create_web_chat_room(conn, "mallory", "Secret")
        cookies = await self._login(client)
        resp = await client.post(
            f"/istota/api/chat/rooms/{other.id}/read",
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404
        # no cursor written for the foreign room
        with db.get_db(self._db_path) as conn:
            assert db.get_room_read_state(conn, other.token, "web", "alice") == 0

    async def test_count_excludes_user_role_over_endpoint(self, tmp_path, client, app):
        from istota import db
        _patch_app(self._cfg(tmp_path))
        room = self._room()
        import istota.webui.app as mod
        mod._chat_list_rooms("alice")
        with db.get_db(self._db_path) as conn:
            db.add_message(conn, room.token, role="user", body="my own turn", origin_surface="talk")
            db.add_message(conn, room.token, role="assistant", body="reply", origin_surface="web")
        cookies = await self._login(client)
        resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
        rooms = {r["token"]: r for r in resp.json()["rooms"]}
        assert rooms[room.token]["unread_count"] == 1


class TestBasemapEndpoint:
    """`GET /api/map/basemap` — the seam that replaced two hardcoded CARTO URLs.

    What these cover and the unit tests cannot: deployment config and a stored
    per-user key reaching the resolver, and the resolved key coming back
    embedded in a tile URL rather than as a readable field.
    """

    @pytest.fixture(autouse=True)
    def _secret_key(self, monkeypatch, tmp_path):
        from istota import db
        db_path = tmp_path / "basemap.db"
        db.init_db(db_path)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
        self._db_path = db_path

    def _cfg(self, tmp_path, **map_kwargs):
        from dataclasses import replace
        from istota.config import WebMapConfig

        cfg = _make_config(tmp_path, users={"alice": UserConfig(display_name="Alice")})
        cfg.db_path = self._db_path
        cfg.web = replace(cfg.web, map=WebMapConfig(**map_kwargs))
        return cfg

    async def _login_alice(self, client, app):
        import istota.webui.app as mod
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(
            return_value={"user_id": "alice"}
        )
        resp = await client.get("/istota/callback", follow_redirects=False)
        return resp.cookies

    async def test_it_requires_a_session(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path))
        resp = await client.get("/istota/api/map/basemap")
        assert resp.status_code in (401, 403)

    async def test_the_default_deployment_answers_with_a_keyless_provider(
        self, tmp_path, client, app,
    ):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/map/basemap", cookies=cookies)
        assert resp.status_code == 200
        body = resp.json()
        assert body["provider"] == "openfreemap"
        assert body["needs_key"] is False
        assert "cartocdn" not in body["dark"]

    async def test_deployment_config_reaches_the_browser(self, tmp_path, client, app):
        _patch_app(self._cfg(tmp_path, provider="osm"))
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert body["provider"] == "osm"
        assert body["kind"] == "raster"

    async def test_a_stored_user_key_selects_carto_and_lands_in_the_tile_url(
        self, tmp_path, client, app,
    ):
        """The whole point of the settings input: paste a key, get a map."""
        from istota.credentials import store as secrets_store

        _patch_app(self._cfg(tmp_path))
        secrets_store.set_secret(self._db_path, "alice", "carto", "api_key", "alicekey")
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert body["provider"] == "carto"
        assert body["needs_key"] is False
        assert "api_key=alicekey" in body["dark"]

    async def test_the_key_is_never_returned_as_a_field_of_its_own(
        self, tmp_path, client, app,
    ):
        """The secrets store stays write-only to the browser as a *value*."""
        from istota.credentials import store as secrets_store

        _patch_app(self._cfg(tmp_path))
        secrets_store.set_secret(self._db_path, "alice", "carto", "api_key", "alicekey")
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "api_key" not in body

    async def test_one_users_key_does_not_reach_another_user(
        self, tmp_path, client, app,
    ):
        from istota.credentials import store as secrets_store

        _patch_app(self._cfg(tmp_path))
        secrets_store.set_secret(self._db_path, "bob", "carto", "api_key", "bobkey")
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "bobkey" not in body["dark"]
        assert body["provider"] == "openfreemap"

    async def test_a_deployment_key_applies_when_the_user_has_none(
        self, tmp_path, client, app,
    ):
        _patch_app(self._cfg(tmp_path, provider="carto", api_key="deploykey"))
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "api_key=deploykey" in body["dark"]

    async def test_carto_with_no_key_anywhere_serves_the_fallback_not_watermarks(
        self, tmp_path, client, app,
    ):
        """The reported bug, end to end: the browser must never get those URLs."""
        _patch_app(self._cfg(tmp_path, provider="carto"))
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "cartocdn" not in body["dark"]
        assert "cartocdn" not in body["light"]
        assert body["needs_key"] is True

    async def test_a_whitespace_key_does_not_override_a_working_deployment_key(
        self, tmp_path, client, app,
    ):
        from istota.credentials import store as secrets_store

        _patch_app(self._cfg(tmp_path, provider="carto", api_key="deploykey"))
        secrets_store.set_secret(self._db_path, "alice", "carto", "api_key", "   ")
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "api_key=deploykey" in body["dark"]
        assert "%20" not in body["dark"]

    async def test_a_broken_secrets_store_still_returns_a_usable_map(
        self, tmp_path, client, app, monkeypatch,
    ):
        """A basemap that 500s is a blank rectangle, which is the failure again."""
        import istota.credentials.store as store

        def _boom(*args, **kwargs):
            raise RuntimeError("db is gone")

        _patch_app(self._cfg(tmp_path))
        monkeypatch.setattr(store, "get_secret", _boom)
        cookies = await self._login_alice(client, app)
        resp = await client.get("/istota/api/map/basemap", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json()["provider"] == "openfreemap"

    async def test_the_endpoint_answers_with_the_shared_helper(
        self, tmp_path, client, app, monkeypatch,
    ):
        """One resolution path, shared with the PNG renderer: not a copy of it."""
        from istota.webui import map_basemap

        cfg = self._cfg(tmp_path)
        _patch_app(cfg)
        seen = []

        def _helper(config, user_id):
            seen.append((config, user_id))
            return map_basemap.resolve_basemap(provider="osm")

        monkeypatch.setattr(map_basemap, "basemap_for_user", _helper)
        cookies = await self._login_alice(client, app)
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert body["provider"] == "osm"
        assert seen == [(cfg, "alice")]

    async def test_the_carto_service_card_is_offered_on_the_location_module(
        self, tmp_path, client, app,
    ):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login_alice(client, app)
        resp = await client.get(
            "/istota/api/settings/module-services/location", cookies=cookies
        )
        assert resp.status_code == 200
        cards = {s["service"]: s for s in resp.json()["services"]}
        assert "carto" in cards
        assert [f["key"] for f in cards["carto"]["fields"]] == ["api_key"]
        assert cards["carto"]["status"] == "missing"
        assert "carto.com" in cards["carto"]["hint"]

    async def test_adding_the_carto_card_did_not_disturb_the_overland_one(
        self, tmp_path, client, app,
    ):
        """A second field on `overland` would have flipped it to partial."""
        from istota.credentials import store as secrets_store

        _patch_app(self._cfg(tmp_path))
        secrets_store.set_secret(
            self._db_path, "alice", "overland", "ingest_token", "tok"
        )
        cookies = await self._login_alice(client, app)
        resp = await client.get(
            "/istota/api/settings/module-services/location", cookies=cookies
        )
        cards = {s["service"]: s for s in resp.json()["services"]}
        assert cards["overland"]["status"] == "configured"

    async def test_the_key_can_be_saved_through_the_ordinary_secrets_route(
        self, tmp_path, client, app,
    ):
        _patch_app(self._cfg(tmp_path))
        cookies = await self._login_alice(client, app)
        resp = await client.put(
            "/istota/api/settings/secrets/carto/api_key",
            json={"value": "typed-in-the-ui"},
            cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = (await client.get("/istota/api/map/basemap", cookies=cookies)).json()
        assert "api_key=typed-in-the-ui" in body["dark"]
