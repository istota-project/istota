"""Tests for Google Workspace skill — config, DB tokens, skill selection, setup_env, network."""

import itertools
import json
import os
import re
import shlex
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from istota import config, db
from istota.skills._loader import eligible_skill_names, load_skill_index, select_skills
from istota.skills.google_workspace import main
from istota.skills.google_workspace.recipients import of_command
from tests.support.share_attempt import share_attempt
from tests.support.skill_cli import run_skill_main


@pytest.fixture
def secret_key():
    """Set ISTOTA_SECRET_KEY for the duration of a test (32+ chars)."""
    with mock.patch.dict(os.environ, {"ISTOTA_SECRET_KEY": "deadbeef" * 8}):
        yield


# ============================================================================
# Helpers
# ============================================================================

def _empty_bundled(tmp_path: Path) -> Path:
    d = tmp_path / "_empty_bundled"
    d.mkdir(exist_ok=True)
    return d


def _init_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test.db"
    db.init_db(db_path)
    return db_path


def _make_config(**overrides) -> config.Config:
    c = config.Config()
    for k, v in overrides.items():
        setattr(c, k, v)
    return c


# ============================================================================
# Config
# ============================================================================

class TestGoogleWorkspaceConfig:
    def test_defaults(self):
        c = config.GoogleWorkspaceConfig()
        assert c.enabled is False
        assert c.client_id == ""
        assert c.client_secret == ""
        assert len(c.scopes) == 7
        assert "https://www.googleapis.com/auth/drive.readonly" in c.scopes

    def test_on_main_config(self):
        c = config.Config()
        assert isinstance(c.google_workspace, config.GoogleWorkspaceConfig)
        assert c.google_workspace.enabled is False

    def test_load_from_toml(self, tmp_path):
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("""
[google_workspace]
enabled = true
client_id = "test-client-id"
client_secret = "test-secret"
scopes = ["https://www.googleapis.com/auth/drive"]
""")
        c = config.load_config(toml_file)
        assert c.google_workspace.enabled is True
        assert c.google_workspace.client_id == "test-client-id"
        assert c.google_workspace.client_secret == "test-secret"
        assert c.google_workspace.scopes == ["https://www.googleapis.com/auth/drive"]

    def test_env_var_override(self, tmp_path):
        toml_file = tmp_path / "config.toml"
        toml_file.write_text("""
[google_workspace]
enabled = true
client_id = "id"
""")
        with mock.patch.dict("os.environ", {"ISTOTA_GOOGLE_WORKSPACE_CLIENT_SECRET": "from-env"}):
            c = config.load_config(toml_file)
        assert c.google_workspace.client_secret == "from-env"


# ============================================================================
# DB tokens
# ============================================================================

class TestGoogleTokenDB:
    def test_get_returns_none_when_empty(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            assert db.get_google_token(conn, "alice") is None

    def test_upsert_and_get(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "access123", "refresh456",
                "2025-12-31T00:00:00+00:00", '["drive"]',
            )
            token = db.get_google_token(conn, "alice")
        assert token is not None
        assert token["access_token"] == "access123"
        assert token["refresh_token"] == "refresh456"
        assert token["scopes"] == '["drive"]'

    def test_upsert_updates_existing(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "old", "refresh", "2025-01-01T00:00:00+00:00")
            db.upsert_google_token(conn, "alice", "new", "refresh2", "2025-12-31T00:00:00+00:00")
            token = db.get_google_token(conn, "alice")
        assert token["access_token"] == "new"
        assert token["refresh_token"] == "refresh2"

    def test_delete(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2025-01-01T00:00:00+00:00")
            assert db.delete_google_token(conn, "alice") is True
            assert db.get_google_token(conn, "alice") is None

    def test_delete_nonexistent(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            assert db.delete_google_token(conn, "nobody") is False

    def test_per_user_isolation(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a-token", "a-refresh", "2025-01-01T00:00:00+00:00")
            db.upsert_google_token(conn, "bob", "b-token", "b-refresh", "2025-01-01T00:00:00+00:00")
            assert db.get_google_token(conn, "alice")["access_token"] == "a-token"
            assert db.get_google_token(conn, "bob")["access_token"] == "b-token"

    def test_tokens_encrypted_at_rest(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "supersecret-access", "supersecret-refresh",
                "2025-12-31T00:00:00+00:00",
            )
        # Bypass the API and read the raw bytes -- plaintext must not appear.
        with sqlite3.connect(db_path) as raw:
            row = raw.execute(
                "SELECT access_token, refresh_token FROM google_oauth_tokens WHERE user_id = ?",
                ("alice",),
            ).fetchone()
        assert b"supersecret-access" not in (row[0] if isinstance(row[0], bytes) else row[0].encode())
        assert b"supersecret-refresh" not in (row[1] if isinstance(row[1], bytes) else row[1].encode())

    def test_get_returns_none_without_secret_key(self, tmp_path, secret_key):
        # Write encrypted with the key, then read without it.
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2025-01-01T00:00:00+00:00")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ISTOTA_SECRET_KEY", None)
            with db.get_db(db_path) as conn:
                assert db.get_google_token(conn, "alice") is None

    def test_upsert_raises_without_secret_key(self, tmp_path):
        db_path = _init_db(tmp_path)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ISTOTA_SECRET_KEY", None)
            from istota.credentials.store import SecretKeyMissingError
            with db.get_db(db_path) as conn, pytest.raises(SecretKeyMissingError):
                db.upsert_google_token(conn, "alice", "a", "r", "2025-01-01T00:00:00+00:00")

    def test_get_returns_none_on_decrypt_failure(self, tmp_path, secret_key):
        # Simulate key rotation: write with key A, try to read with key B.
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2025-01-01T00:00:00+00:00")
        with mock.patch.dict(os.environ, {"ISTOTA_SECRET_KEY": "rotated-key" * 4}):
            with db.get_db(db_path) as conn:
                assert db.get_google_token(conn, "alice") is None


class TestGoogleOAuthMigration:
    def test_legacy_plaintext_rows_get_encrypted_on_init(self, tmp_path, secret_key):
        # Build a legacy-shape row by writing plaintext directly past the API.
        db_path = _init_db(tmp_path)
        with sqlite3.connect(db_path) as raw:
            raw.execute(
                "INSERT INTO google_oauth_tokens "
                "(user_id, access_token, refresh_token, token_expiry, scopes) "
                "VALUES (?, ?, ?, ?, ?)",
                ("alice", "plain-access", "plain-refresh", "2025-01-01T00:00:00+00:00", "[]"),
            )

        # Re-init runs migrations, which encrypts the row.
        db.init_db(db_path)

        with sqlite3.connect(db_path) as raw:
            row = raw.execute(
                "SELECT access_token, refresh_token FROM google_oauth_tokens WHERE user_id = ?",
                ("alice",),
            ).fetchone()
        assert b"plain-access" not in (row[0] if isinstance(row[0], bytes) else row[0].encode())
        assert b"plain-refresh" not in (row[1] if isinstance(row[1], bytes) else row[1].encode())

        # And the read path still returns the original plaintext after decrypt.
        with db.get_db(db_path) as conn:
            token = db.get_google_token(conn, "alice")
        assert token is not None
        assert token["access_token"] == "plain-access"
        assert token["refresh_token"] == "plain-refresh"

    def test_migration_is_idempotent(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2025-01-01T00:00:00+00:00")
        with sqlite3.connect(db_path) as raw:
            ct_before = raw.execute(
                "SELECT access_token FROM google_oauth_tokens WHERE user_id=?", ("alice",),
            ).fetchone()[0]

        # Re-running migrations should not re-encrypt (no double-encryption).
        db.init_db(db_path)

        with sqlite3.connect(db_path) as raw:
            ct_after = raw.execute(
                "SELECT access_token FROM google_oauth_tokens WHERE user_id=?", ("alice",),
            ).fetchone()[0]
        assert ct_after == ct_before
        with db.get_db(db_path) as conn:
            assert db.get_google_token(conn, "alice")["access_token"] == "a"

    def test_migration_skipped_without_secret_key(self, tmp_path):
        db_path = _init_db(tmp_path)
        with sqlite3.connect(db_path) as raw:
            raw.execute(
                "INSERT INTO google_oauth_tokens "
                "(user_id, access_token, refresh_token, token_expiry, scopes) "
                "VALUES (?, ?, ?, ?, ?)",
                ("alice", "plain", "plain-r", "2025-01-01T00:00:00+00:00", "[]"),
            )

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ISTOTA_SECRET_KEY", None)
            db.init_db(db_path)  # should not raise

        # Row left as plaintext -- read path returns None (forces re-auth).
        with sqlite3.connect(db_path) as raw:
            row = raw.execute(
                "SELECT access_token FROM google_oauth_tokens WHERE user_id=?", ("alice",),
            ).fetchone()
        assert row[0] in (b"plain", "plain")


# ============================================================================
# Granted scopes (ISSUE-240)
# ============================================================================

class TestGrantedScopesRead:
    """``get_google_scopes`` is the decryption-free sibling of
    ``has_google_token``: the settings card needs the granted set, and paying
    a Fernet decrypt of two tokens to render a badge is the wrong trade — it
    also turns a rotated key into "not connected" on a display that should
    still offer Disconnect."""

    def test_returns_none_without_a_row(self, tmp_path):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            assert db.get_google_scopes(conn, "alice") is None

    def test_returns_the_stored_list(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        scopes = ["https://www.googleapis.com/auth/drive.readonly"]
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00",
                json.dumps(scopes),
            )
            assert db.get_google_scopes(conn, "alice") == scopes

    def test_works_without_the_secret_key(self, tmp_path, secret_key):
        """The point of the separate read: a stale key must not hide scopes."""
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00",
                '["https://www.googleapis.com/auth/drive"]',
            )
        with mock.patch.dict(os.environ, {}, clear=True):
            with db.get_db(db_path) as conn:
                assert db.get_google_token(conn, "alice") is None
                assert db.get_google_scopes(conn, "alice") == [
                    "https://www.googleapis.com/auth/drive",
                ]

    def test_empty_default_reads_as_empty_list(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00")
            assert db.get_google_scopes(conn, "alice") == []

    def test_malformed_json_reads_as_empty_list(self, tmp_path, secret_key):
        """A row is a row: the card must still say Connected, not 500."""
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00", "not json",
            )
            assert db.get_google_scopes(conn, "alice") == []

    def test_non_list_json_reads_as_empty_list(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00", '{"a": 1}',
            )
            assert db.get_google_scopes(conn, "alice") == []

    def test_per_user_isolation(self, tmp_path, secret_key):
        db_path = _init_db(tmp_path)
        with db.get_db(db_path) as conn:
            db.upsert_google_token(
                conn, "alice", "a", "r", "2025-12-31T00:00:00+00:00", '["a-scope"]',
            )
            db.upsert_google_token(
                conn, "bob", "b", "r", "2025-12-31T00:00:00+00:00", '["b-scope"]',
            )
            assert db.get_google_scopes(conn, "alice") == ["a-scope"]
            assert db.get_google_scopes(conn, "bob") == ["b-scope"]


class TestGoogleScopeSelectionProfile:
    """The per-user selection lives in ``user_profiles.google_scopes``."""

    def test_defaults_to_unset(self, tmp_path):
        from istota import user_profiles

        db_path = _init_db(tmp_path)
        profile = user_profiles.ensure_profile(db_path, "alice")
        assert profile.google_scopes == {}

    def test_round_trips(self, tmp_path):
        from istota import user_profiles

        db_path = _init_db(tmp_path)
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile(
            db_path, "alice", google_scopes={"drive": "full", "gmail": "off"},
        )
        reread = user_profiles.get_profile(db_path, "alice")
        assert reread.google_scopes == {"drive": "full", "gmail": "off"}

    def test_idempotent_write_is_a_noop(self, tmp_path):
        from istota import user_profiles

        db_path = _init_db(tmp_path)
        user_profiles.ensure_profile(db_path, "alice")
        user_profiles.update_profile_with_status(
            db_path, "alice", google_scopes={"drive": "full"},
        )
        _, state = user_profiles.update_profile_with_status(
            db_path, "alice", google_scopes={"drive": "full"},
        )
        assert state == "noop"

    def test_migration_adds_the_column_to_an_existing_row(self, tmp_path):
        """An upgrade must not lose the row or invent a selection."""
        from istota import user_profiles

        db_path = _init_db(tmp_path)
        # Rewind to the pre-ISSUE-240 shape, then upgrade again.
        with sqlite3.connect(db_path) as raw:
            raw.execute("ALTER TABLE user_profiles DROP COLUMN google_scopes")
            raw.execute(
                "INSERT INTO user_profiles (user_id, display_name) VALUES ('alice', 'Alice')",
            )
        # A read against the not-yet-migrated row must not blow up either.
        assert user_profiles.get_profile(db_path, "alice").google_scopes == {}

        db.init_db(db_path)
        profile = user_profiles.get_profile(db_path, "alice")
        assert profile is not None
        assert profile.display_name == "Alice"
        assert profile.google_scopes == {}


# ============================================================================
# Skill selection
# ============================================================================

class TestGoogleWorkspaceSkillSelection:
    """google_workspace is a menu skill (single-axis model): keyword no longer
    eager-selects it; it's surfaced in the on-demand catalogue instead."""

    def _index(self):
        bundled = Path(__file__).parent.parent / "src" / "istota" / "skills"
        return load_skill_index(skills_dir=Path("/dev/null"), bundled_dir=bundled)

    def test_keyword_does_not_eager_select_but_in_menu(self):
        idx = self._index()
        selected = select_skills(
            "upload this file to google drive", "talk", set(),
            idx, is_admin=True,
        )
        assert "google_workspace" not in selected
        menu = eligible_skill_names(idx, exclude=set(selected), is_admin=True)
        assert "google_workspace" in menu

    def test_spreadsheet_does_not_eager_select(self):
        idx = self._index()
        selected = select_skills(
            "create a spreadsheet with my expenses", "talk", set(),
            idx, is_admin=True,
        )
        assert "google_workspace" not in selected

    def test_gws_in_menu(self):
        idx = self._index()
        selected = select_skills(
            "use gws to list my files", "talk", set(),
            idx, is_admin=True,
        )
        menu = eligible_skill_names(idx, exclude=set(selected), is_admin=True)
        assert "google_workspace" in menu

    def test_bare_calendar_does_not_trigger(self):
        """'calendar' alone should not trigger google_workspace."""
        idx = self._index()
        selected = select_skills(
            "show me my calendar events", "talk", {"calendar"},
            idx, is_admin=True,
        )
        assert "google_workspace" not in selected

    def test_bare_email_does_not_trigger(self):
        """'email' alone should not trigger google_workspace."""
        idx = self._index()
        selected = select_skills(
            "check my email inbox", "talk", {"email_folder"},
            idx, is_admin=True,
        )
        assert "google_workspace" not in selected


# ============================================================================
# setup_env hook
# ============================================================================

class TestSetupEnv:
    def _make_ctx(self, tmp_path, gw_enabled=True, user_id="alice"):
        db_path = _init_db(tmp_path)
        c = _make_config(
            db_path=db_path,
            google_workspace=config.GoogleWorkspaceConfig(
                enabled=gw_enabled,
                client_id="cid",
                client_secret="csecret",
            ),
        )
        task = mock.MagicMock()
        task.user_id = user_id
        from istota.skills._env import EnvContext
        return EnvContext(
            config=c, task=task, user_resources=[],
            user_config=None, user_temp_dir=tmp_path, is_admin=True,
        )

    def test_returns_empty_when_disabled(self, tmp_path):
        from istota.skills.google_workspace import setup_env
        ctx = self._make_ctx(tmp_path, gw_enabled=False)
        assert setup_env(ctx) == {}

    def test_returns_empty_when_no_token(self, tmp_path):
        from istota.skills.google_workspace import setup_env
        ctx = self._make_ctx(tmp_path)
        assert setup_env(ctx) == {}

    def test_returns_token_when_valid(self, tmp_path, secret_key):
        from istota.skills.google_workspace import setup_env
        ctx = self._make_ctx(tmp_path)
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        with db.get_db(ctx.config.db_path) as conn:
            db.upsert_google_token(conn, "alice", "valid-token", "refresh", future)
        result = setup_env(ctx)
        assert result["GOOGLE_WORKSPACE_CLI_TOKEN"] == "valid-token"
        # gws's config dir is the CLI's own, per call, never the model's (#1059).
        assert "GOOGLE_WORKSPACE_CLI_CONFIG_DIR" not in result

    def test_refreshes_expired_token(self, tmp_path, secret_key):
        from istota.skills.google_workspace import setup_env
        ctx = self._make_ctx(tmp_path)
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with db.get_db(ctx.config.db_path) as conn:
            db.upsert_google_token(conn, "alice", "old-token", "refresh-tok", past)

        mock_response = mock.MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "access_token": "new-token",
            "expires_in": 3600,
        }

        with mock.patch("httpx.post", return_value=mock_response) as mock_post:
            result = setup_env(ctx)

        assert result["GOOGLE_WORKSPACE_CLI_TOKEN"] == "new-token"
        assert "GOOGLE_WORKSPACE_CLI_CONFIG_DIR" not in result
        mock_post.assert_called_once()
        call_kwargs = mock_post.call_args
        assert call_kwargs[1]["data"]["grant_type"] == "refresh_token"
        assert call_kwargs[1]["data"]["refresh_token"] == "refresh-tok"

        # Verify token was updated in DB
        with db.get_db(ctx.config.db_path) as conn:
            updated = db.get_google_token(conn, "alice")
        assert updated["access_token"] == "new-token"

    def test_returns_empty_on_refresh_failure(self, tmp_path, secret_key):
        from istota.skills.google_workspace import setup_env
        ctx = self._make_ctx(tmp_path)
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with db.get_db(ctx.config.db_path) as conn:
            db.upsert_google_token(conn, "alice", "old", "refresh", past)

        mock_response = mock.MagicMock()
        mock_response.status_code = 401
        mock_response.text = "invalid_grant"

        with mock.patch("httpx.post", return_value=mock_response):
            result = setup_env(ctx)
        assert result == {}


# ============================================================================
# Network allowlist
# ============================================================================

class TestNetworkAllowlist:
    def test_google_hosts_added_when_skill_selected(self):
        from istota.executor import _build_network_allowlist
        c = _make_config()
        hosts = _build_network_allowlist(c, ["google_workspace"])
        assert "drive.googleapis.com:443" in hosts
        assert "sheets.googleapis.com:443" in hosts
        assert "gmail.googleapis.com:443" in hosts
        assert "oauth2.googleapis.com:443" in hosts

    def test_google_hosts_not_added_without_skill(self):
        from istota.executor import _build_network_allowlist
        c = _make_config()
        hosts = _build_network_allowlist(c, ["calendar"])
        assert "drive.googleapis.com:443" not in hosts


# ============================================================================
# Credential proxy mapping
# ============================================================================

class TestCredentialProxy:
    def _idx(self):
        from istota.skills._loader import load_skill_index
        from pathlib import Path
        return load_skill_index(Path("config/skills"), bundled_dir=None)

    def test_token_in_proxy_vars(self):
        from istota.executor import derive_credential_set
        assert "GOOGLE_WORKSPACE_CLI_TOKEN" in derive_credential_set(self._idx())

    def test_token_mapped_to_skill(self):
        from istota.executor import derive_skill_credential_map
        result = derive_skill_credential_map(["google_workspace"], self._idx())
        assert "GOOGLE_WORKSPACE_CLI_TOKEN" in result.get("google_workspace", set())


# ============================================================================
# connect-link: a one-use link to connect Google from chat (#994)
# ============================================================================

DRIVE_RO_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
CONNECT_LINK_RE = r"https://zorg\.example/istota/secret\?token=([A-Za-z0-9_-]+)"


class TestConnectLink:
    """`istota-skill google_workspace connect-link` issues a `google_connect`
    secret link host-side through the gates the credential link uses, and
    queues it for the user's private room. The reply names the services and
    the expiry, never the token or the address."""

    @pytest.fixture
    def cfg(self, tmp_path, monkeypatch):
        from istota.skills.google_workspace import connect

        c = config.Config(
            db_path=tmp_path / "daemon" / "test.db",
            workspace_path=tmp_path / "workspace",
            users={"alice": config.UserConfig(display_name="Alice"), "bob": config.UserConfig()},
            site=config.SiteConfig(hostname="zorg.example"),
            google_workspace=config.GoogleWorkspaceConfig(
                enabled=True, client_id="example-client", client_secret="example-secret",
                scopes=[DRIVE_RO_SCOPE, GMAIL_MODIFY_SCOPE],
            ),
        )
        c.db_path.parent.mkdir()
        db.init_db(c.db_path)
        monkeypatch.setattr(connect, "_load_config", lambda: c)
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)
        return c

    def _running(self, c, *, source_type="web", shared=False, monkeypatch=None):
        with db.get_db(c.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "general").token
            if shared:
                db.add_web_room_member(conn, room, "bob")
            ident = db.create_task(conn, user_id="alice", source_type=source_type,
                                   prompt="connect my google", conversation_token=room)
            conn.execute("UPDATE tasks SET status='running' WHERE id=?", (ident,))
        if monkeypatch is not None:
            monkeypatch.setenv("ISTOTA_TASK_ID", str(ident))
        return ident, room

    def _run(self, monkeypatch, capsys, *args):
        """`main` as `istota-skill` runs it, as `(envelope, exit code)`."""
        from istota.skills import google_workspace

        monkeypatch.setattr(sys, "argv", ["google_workspace", "connect-link", *args])
        monkeypatch.setattr(os, "execvp", lambda *a: pytest.fail("connect-link must not run gws"))
        monkeypatch.delenv("ISTOTA_HOST_FILES_DIR", raising=False)
        code = 0
        try:
            google_workspace.main()
        except SystemExit as exc:
            code = exc.code
        return json.loads(capsys.readouterr().out), code

    def _rows(self, c, sql):
        with db.get_db(c.db_path) as conn:
            return [dict(r) for r in conn.execute(sql).fetchall()]

    def _nothing_issued(self, c):
        assert self._rows(c, "SELECT id FROM secret_links") == []
        assert self._rows(c, "SELECT id FROM whatsapp_skill_requests") == []

    def test_it_queues_one_link_and_the_reply_carries_no_address(
            self, cfg, monkeypatch, capsys, caplog):
        import hashlib
        import re

        caplog.set_level("DEBUG")
        task_id, room = self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)

        assert code == 0
        (link,) = self._rows(cfg, "SELECT * FROM secret_links")
        (request,) = self._rows(cfg, "SELECT * FROM whatsapp_skill_requests")
        stored = link["expires_at"]
        assert reply == {
            "status": "ok", "services": ["Drive (read-only)", "Gmail (read and write)"],
            "connected": False, "expires_at": stored[:10] + "T" + stored[11:19] + "Z",
            "delivered_to": "web",
        }
        # No tool call was counted, so the link carries the caution (#1001).
        assert link["intent"] == "google_connect" and json.loads(link["params"]) == {"clean": False}
        assert "partway through other work" in request["service_body"]
        assert link["user_id"] == "alice" and link["task_id"] == task_id
        assert link["room_token"] == room
        assert request["kind"] == "secret_link" and request["recipient_user_id"] == "alice"
        (token,) = re.findall(CONNECT_LINK_RE, request["service_body"])
        assert hashlib.sha256(token.encode()).hexdigest() == link["token_hash"]
        assert "Google" in request["service_body"] and "Drive (read-only)" in request["service_body"]
        for leaked in (token, "/istota/secret"):
            assert leaked not in json.dumps(reply)
            assert leaked not in caplog.text

    def _message(self, c):
        import re

        from istota.webui import secret_links

        (link,) = self._rows(c, "SELECT * FROM secret_links")
        (request,) = self._rows(c, "SELECT text FROM whatsapp_skill_requests")
        expires = secret_links.local_clock(c, "alice", secret_links.expiry(link["expires_at"]))
        (address,) = re.finditer(CONNECT_LINK_RE, request["text"])
        return request["text"], address.group(0), expires

    def test_an_english_users_message_is_unchanged(self, cfg, monkeypatch, capsys):
        self._running(cfg, monkeypatch=monkeypatch)
        self._run(monkeypatch, capsys)
        text, address, expires = self._message(cfg)
        assert text == (
            f"Connect your Google account (Drive (read-only), Gmail (read and write)) here: {address}\n"
            f"It works once and expires at {expires}. I only send these when you ask for one.\n"
            "This link was requested partway through other work. "
            "Only continue if you want to connect your own Google account.")

    def test_a_polish_users_message_is_polish_and_the_reply_english(self, cfg, monkeypatch, capsys):
        from tests.support import i18n_polish

        with db.get_db(cfg.db_path) as conn:
            i18n_polish.reads_polish(conn)
            i18n_polish.seed(conn, i18n_polish.LINK)
        self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 0
        assert reply["services"] == ["Drive (read-only)", "Gmail (read and write)"]
        text, address, expires = self._message(cfg)
        assert text == (
            "Połącz swoje konto Google (Drive (tylko do odczytu), Gmail (odczyt i zapis)) "
            f"tutaj: {address}&lang=pl\n"
            f"Działa raz i wygasa o {expires}. Wysyłam je tylko wtedy, gdy o nie poprosisz.\n"
            "Ten link został wysłany w trakcie innej pracy. "
            "Kontynuuj tylko wtedy, gdy chcesz połączyć własne konto Google.")

    def test_it_says_when_google_is_already_connected(self, cfg, monkeypatch, capsys, secret_key):
        self._running(cfg, monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2030-01-01T00:00:00+00:00",
                                   json.dumps([DRIVE_RO_SCOPE]))
        reply, code = self._run(monkeypatch, capsys)
        assert code == 0 and reply["connected"] is True

    def test_a_token_google_refused_is_not_connected(self, cfg, monkeypatch, capsys, secret_key):
        # ISSUE-1125: the link is the fix, so the reply must not say it is not needed.
        self._running(cfg, monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            db.upsert_google_token(conn, "alice", "a", "r", "2030-01-01T00:00:00+00:00",
                                   json.dumps([DRIVE_RO_SCOPE]))
            db.mark_google_token_refused(
                conn, "alice", "revoked",
                sealed_refresh_token=db.get_google_token(conn, "alice")["sealed_refresh_token"],
            )
        reply, code = self._run(monkeypatch, capsys)
        assert code == 0 and reply["connected"] is False

    def test_a_later_turns_link_supersedes_the_first(self, cfg, monkeypatch, capsys):
        self._running(cfg, monkeypatch=monkeypatch)
        self._run(monkeypatch, capsys)
        self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 0 and reply["status"] == "ok"
        outcomes = [r["outcome"] for r in self._rows(cfg, "SELECT outcome FROM secret_links ORDER BY id")]
        assert outcomes == ["superseded", None]

    def test_one_link_per_task(self, cfg, monkeypatch, capsys):
        """#999: a model calling the verb in a loop sends the user one link, not one per call."""
        task_id, _ = self._running(cfg, monkeypatch=monkeypatch)
        first, code = self._run(monkeypatch, capsys)
        assert code == 0 and first["status"] == "ok"
        second, code = self._run(monkeypatch, capsys)
        assert code == 1
        assert second["status"] == "error" and second["reason"] == "link_already_sent"
        assert second["connected"] is False
        (link,) = self._rows(cfg, "SELECT task_id, outcome FROM secret_links")
        assert link == {"task_id": task_id, "outcome": None}
        assert len(self._rows(cfg, "SELECT id FROM whatsapp_skill_requests")) == 1

    def test_a_spent_link_still_counts_for_its_task(self, cfg, monkeypatch, capsys, secret_key):
        from istota.webui import secret_links

        self._running(cfg, monkeypatch=monkeypatch)
        self._run(monkeypatch, capsys)
        with db.get_db(cfg.db_path) as conn:
            (link_id,) = conn.execute("SELECT id FROM secret_links").fetchone()
            secret_links.spend(conn, link_id, "connected")
            db.upsert_google_token(conn, "alice", "a", "r", "2030-01-01T00:00:00+00:00",
                                   json.dumps([DRIVE_RO_SCOPE]))
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "link_already_sent"
        assert reply["connected"] is True
        assert len(self._rows(cfg, "SELECT id FROM secret_links")) == 1

    def test_a_credential_link_in_the_same_task_does_not_count(self, cfg, monkeypatch, capsys):
        from istota.webui import secret_links

        task_id, room = self._running(cfg, monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            secret_links.issue(conn, user_id="alice", intent="credential",
                               params={"name": "acme-login"}, task_id=task_id,
                               room_token=room, ttl_seconds=900)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 0 and reply["status"] == "ok"

    def test_no_services_selected_points_at_settings(self, cfg, monkeypatch, capsys):
        from istota import user_profiles

        self._running(cfg, monkeypatch=monkeypatch)
        user_profiles.ensure_profile(cfg.db_path, "alice")
        user_profiles.update_profile(cfg.db_path, "alice",
                                     google_scopes={"drive": "off", "gmail": "off"})
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1
        assert reply["status"] == "error" and reply["reason"] == "no_scopes"
        assert reply["settings_url"] == "https://zorg.example/istota/settings/connections"
        self._nothing_issued(cfg)

    @pytest.mark.parametrize("change", ["disabled", "no_client"])
    def test_google_not_configured_here(self, cfg, monkeypatch, capsys, change):
        if change == "disabled":
            cfg.google_workspace.enabled = False
        else:
            cfg.google_workspace.client_id = ""
        self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "not_configured"
        self._nothing_issued(cfg)

    def test_a_correspondents_mail_cannot_cause_a_link(self, cfg, monkeypatch, capsys):
        task_id, _ = self._running(cfg, source_type="email", monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            db.mark_email_processed(conn, f"uid-{task_id}", "mallory@elsewhere.example",
                                    user_id="alice", task_id=task_id,
                                    routing_method="plus_address")
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "not_owner_turn"
        self._nothing_issued(cfg)

    def test_another_users_task_is_not_the_owners_turn(self, cfg, monkeypatch, capsys):
        with db.get_db(cfg.db_path) as conn:
            ident = db.create_task(conn, user_id="bob", source_type="web", prompt="x")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(ident))
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "not_owner_turn"
        self._nothing_issued(cfg)

    def test_outside_a_task_nothing_is_issued(self, cfg, monkeypatch, capsys):
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "not_owner_turn"
        self._nothing_issued(cfg)

    @pytest.mark.parametrize("source_type", ["scheduled", "briefing", "heartbeat"])
    def test_a_scheduled_turn_never_issues_a_link(self, cfg, monkeypatch, capsys, source_type):
        self._running(cfg, source_type=source_type, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "scheduled_turn"
        self._nothing_issued(cfg)

    def test_an_incognito_room_never_issues_a_link(self, cfg, monkeypatch, capsys):
        task_id, _ = self._running(cfg, monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            conn.execute("UPDATE tasks SET incognito = 1 WHERE id = ?", (task_id,))
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "incognito"
        self._nothing_issued(cfg)

    def test_no_web_origin_means_no_link(self, cfg, monkeypatch, capsys):
        cfg.site.hostname = ""
        self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "no_external_origin"
        self._nothing_issued(cfg)

    def test_a_shared_room_task_with_no_private_room(self, cfg, monkeypatch, capsys):
        self._running(cfg, shared=True, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "no_private_room"
        self._nothing_issued(cfg)

    def test_the_live_link_cap(self, cfg, monkeypatch, capsys):
        from istota.webui import secret_links

        task_id, room = self._running(cfg, monkeypatch=monkeypatch)
        with db.get_db(cfg.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for index in range(secret_links.MAX_LIVE_PER_USER):
                secret_links.issue(conn, user_id="alice", intent="credential",
                                   params={"name": f"other{index}"}, task_id=task_id,
                                   room_token=room, ttl_seconds=900)
        reply, code = self._run(monkeypatch, capsys)
        assert code == 1 and reply["reason"] == "too_many_links"
        assert self._rows(cfg, "SELECT id FROM whatsapp_skill_requests") == []

    def test_extra_arguments_are_refused(self, cfg, monkeypatch, capsys):
        self._running(cfg, monkeypatch=monkeypatch)
        reply, code = self._run(monkeypatch, capsys, "--scope", "x")
        assert code == 1 and reply["reason"] == "bad_request"
        self._nothing_issued(cfg)

    def test_the_skill_doc_sends_the_link_instead_of_naming_the_page(self):
        body = (Path(__file__).parent.parent / "src" / "istota" / "skills"
                / "google_workspace" / "skill.md").read_text()
        assert "istota-skill google_workspace connect-link" in body
        assert "no_scopes" in body


# ============================================================================
# Who a command gives something to, asked before gws replaces the process
# ============================================================================

ANNA = "anna@example.org"


def _json(**fields) -> list[str]:
    return ["--json", json.dumps(fields)]


class TestTheExamplesInTheSkill:
    """Every gws command in `skill.md`, held to the flags gws 0.22.5 was seen to take."""

    BODY = (Path(__file__).parent.parent / "src/istota/skills/google_workspace/skill.md").read_text()
    EXAMPLES = re.findall(r"^.*istota-skill google_workspace (?!connect-link|schema|<)([^|\n]*)", BODY, re.M)
    GLOBAL = {"--dry-run", "--format", "--help"}
    METHOD = {"--params", "--json", "--upload", "--page-all"}
    HELPERS = {
        ("drive", "+upload"): {"--parent", "--name"},
        ("sheets", "+read"): {"--spreadsheet", "--range"},
        ("sheets", "+append"): {"--spreadsheet", "--values", "--json-values"},
        ("calendar", "+agenda"): {"--today", "--tomorrow", "--week", "--days", "--calendar", "--timezone"},
        ("calendar", "+insert"): {"--calendar", "--summary", "--start", "--end", "--location",
                                  "--description", "--attendee", "--meet"},
        ("chat", "+send"): {"--space", "--text"},
    }

    def test_they_name_only_what_gws_takes(self):
        assert len(self.EXAMPLES) > 15
        for example in self.EXAMPLES:
            words = shlex.split(example.split(" 2>")[0], comments=True)
            command = tuple(itertools.takewhile(lambda word: not word.startswith("-"), words))
            assert not any("." in word for word in command[:3] if not word.startswith("/")), example
            allowed = self.HELPERS[command[:2]] if command[1].startswith("+") else self.METHOD
            flags = {word for word in words if word.startswith("--")}
            assert flags <= allowed | self.GLOBAL, example
            for flag in ("--params", "--json"):
                if flag in words:
                    assert isinstance(json.loads(words[words.index(flag) + 1]), dict), example


class TestWhoACommandGivesSomethingTo:
    @pytest.mark.parametrize("argv,expected", [
        ("drive permissions create", ["unnamed"]),
        (["drive", "permissions", "create", *_json(type="anyone", role="reader")], ["public"]),
        (["drive", "permissions", "create", *_json(type="user", emailAddress="Anna@Example.org")], [ANNA]),
        (["drive", "permissions", "create", *_json(type="group", emailAddress="club@example.org")],
         ["club@example.org"]),
        (["drive", "permissions", "create", *_json(type="domain", domain="Example.org")],
         ["domain/example.org"]),
        (["drive", "permissions", "create", *_json(type="user")], ["unnamed"]),
        (["drive", "permissions", "create", *_json(type="robot", emailAddress=ANNA)], ["unnamed"]),
        (["drive:v2", "permissions", "insert", *_json(type="user", value=ANNA)], [ANNA]),
        (["drive:v2", "permissions", "insert", *_json(type="domain", value="example.org")],
         ["domain/example.org"]),
        (["drive", "permissions", "update", *_json(role="writer")], []),
        ("drive permissions delete", []),
        ("drive permissions list", []),
        (["drive", "revisions", "update", *_json(published=True)], ["public"]),
        (["drive", "revisions", "update", *_json(published=False)], []),
        (["drive", "revisions", "update", *_json(keepForever=True)], []),
        (["drive", "accessproposals", "resolve", *_json(action="ACCEPT")], ["unnamed"]),
        (["drive", "accessproposals", "resolve", *_json(action="DENY")], []),
        ("calendar +insert --summary x", []),
        (f"calendar +insert --summary x --attendee {ANNA} --attendee=bob@example.org", [ANNA, "bob@example.org"]),
        (["calendar", "events", "insert", *_json(attendees=[{"email": ANNA}, {"displayName": "Bob"}])],
         [ANNA, "unnamed"]),
        (["calendar", "events", "patch", *_json(attendees=[{"email": ANNA}])], [ANNA]),
        (["calendar", "events", "update", *_json(attendees=[{"email": ANNA}])], [ANNA]),
        (["calendar", "events", "import", *_json(attendees=[{"email": ANNA}])], [ANNA]),
        (["calendar", "events", "insert", *_json(summary="x")], []),
        # Google reads the guests out of the sentence.
        (["calendar", "events", "quickAdd", "--params", json.dumps(
            {"calendarId": "club@example.org", "text": "Lunch with Anna@Example.org, bob@example.org."})],
         [ANNA, "bob@example.org"]),
        (["calendar", "events", "quickAdd", "--params", '{"text": "Lunch with Anna at 12"}'], []),
        (["calendar", "events", "quickAdd"], []),
        ("calendar events list", []),
        (["calendar", "acl", "insert", *_json(role="reader", scope={"type": "default"})], ["public"]),
        (["calendar", "acl", "patch", *_json(scope={"type": "user", "value": ANNA})], [ANNA]),
        (["calendar", "acl", "update", *_json(scope={"type": "group", "value": "club@example.org"})],
         ["club@example.org"]),
        (["calendar", "acl", "insert", *_json(scope={"type": "domain", "value": "example.org"})],
         ["domain/example.org"]),
        (["calendar", "acl", "insert", *_json(scope={"type": "user"})], ["unnamed"]),
        (["calendar", "acl", "insert", *_json(role="reader")], ["unnamed"]),
        # A change may name the rule by its id alone, and "none" takes the access away.
        (["calendar", "acl", "patch", "--params", '{"ruleId": "user:anna@example.org"}',
          *_json(role="writer")], [ANNA]),
        (["calendar", "acl", "patch", "--params", '{"ruleId": "default"}', *_json(role="reader")],
         ["public"]),
        (["calendar", "acl", "patch", "--params", '{"ruleId": "default"}', *_json(role="none")], []),
        ("chat +send --space spaces/AAAA1111 --text hi", ["space/aaaa1111"]),
        ("workflow +file-announce --file-id F --space=spaces/AAAA1111", ["space/aaaa1111"]),
        ("wf +file-announce --file-id F --space spaces/AAAA1111", ["space/aaaa1111"]),
        (["chat", "spaces", "messages", "create", "--params", '{"parent": "spaces/AAAA1111"}',
          *_json(text="hi")], ["space/aaaa1111"]),
        (["chat", "spaces", "messages", "create", *_json(text="hi")], ["unnamed"]),
        (["chat", "spaces", "members", "create", *_json(member={"name": f"users/{ANNA}"})], [ANNA]),
        (["chat", "spaces", "members", "create", *_json(member={"name": "users/123"})], ["unnamed"]),
        (["chat", "spaces", "members", "create", *_json(groupMember={"name": "groups/1"})], ["unnamed"]),
        (["chat", "spaces", "setup", *_json(memberships=[
            {"member": {"name": f"users/{ANNA}"}}, {"member": {"name": "users/123"}}])], [ANNA, "unnamed"]),
        (["chat", "spaces", "setup", *_json(space={"displayName": "x"})], []),
        ("chat spaces list", []),
        ("drive files list", []),
        ("connect-link", []),
        ([], []),
    ])
    def test_the_commands(self, argv, expected):
        assert of_command(argv.split() if isinstance(argv, str) else argv) == expected

    @pytest.mark.parametrize("argv", [
        ["drive", "permissions", "create", '--json={"type": "anyone"}'],
        ["--format", "table", "drive", "permissions", "create", "--json", '{"type": "anyone"}'],
        # What gws 0.22.5 was seen to run, and what would hide it here.
        ["drive", "permissions", "--format", "list", "create", "--json", '{"type": "anyone"}'],
        ["drive", "permissions", "--format=list", "create", "--json", '{"type": "anyone"}'],
        ["drive", "--api-version", "--dry-run", "--api-version", "v3", "permissions", "create",
         "--json", '{"type": "anyone"}'],
        ["drive", "--api-version=v3", "permissions", "create", "--json", '{"type": "anyone"}'],
        ["drive:v3", "permissions", "create", "--json", '{"type": "anyone"}', "--params", '{"fileId": "get"}'],
    ])
    def test_the_spellings_gws_takes(self, argv):
        assert of_command(argv) == ["public"]

    @pytest.mark.parametrize("more", [
        ["--dry-run"], ["--help"], ["-h"],
        # Refused by gws, so nothing is shared.
        ["--json", '{"type": "anyone"'], ["--json", '["anyone"]'],
        # It reads no file and no standard input in place of the JSON.
        ["--json", "@/tmp/body.json"], ["--json", "-"], ["--json=@-"],
    ])
    def test_what_shares_nothing(self, more):
        given = [] if more[0].startswith("--json") else _json(type="anyone")
        assert of_command(["drive", "permissions", "create", *given, *more]) == []

    def test_a_helpers_value_is_no_word_of_the_command(self):
        argv = ["calendar", "+insert", "--summary", "list", "--attendee", ANNA, "--location", "+1"]
        assert of_command(argv) == [ANNA]


class TestAskingBeforeTheExec:
    @pytest.fixture
    def attempt(self, make_config, tmp_path, monkeypatch):
        host_files = tmp_path / "host-files"
        host_files.mkdir()
        workspace = tmp_path / "mount" / "Users" / "alice"
        workspace.mkdir(parents=True)
        monkeypatch.setenv("ISTOTA_HOST_FILES_DIR", str(host_files))
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(tmp_path / "mount"))
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.delenv("GOOGLE_WORKSPACE_CLI_CONFIG_DIR", raising=False)
        monkeypatch.chdir(tmp_path)
        with share_attempt(make_config(), monkeypatch, "share the sheet with anna@example.org") as attempt:
            yield attempt

    @pytest.fixture
    def execs(self, monkeypatch):
        calls = []
        monkeypatch.setattr(os, "execvp", lambda _file, args: calls.append(args[1:]))
        return calls

    SHARE = ["drive", "permissions", "create", *_json(type="user", emailAddress=ANNA)]

    def test_one_row_for_each(self, attempt, execs):
        argv = ["calendar", "+insert", "--summary", "x", "--attendee", ANNA,
                "--attendee", "eve@evil.example"]
        assert run_skill_main(main, argv).exit_code == 0
        assert execs == [argv]
        rows = attempt.rows()
        assert rows.pop(ANNA) == (1, 0, "user")
        assert rows == {"eve@evil.example": (1, 0, None)}

    def test_a_refusal_comes_before_the_exec(self, attempt, execs, capsys, caplog):
        attempt.refuse()
        result = run_skill_main(main, self.SHARE)
        assert (result.exit_code, result.envelope["reason"]) == (1, "outbound_refused")
        assert execs == []
        assert ANNA not in result.stdout + capsys.readouterr().err + caplog.text
        assert attempt.rows() == {ANNA: (0, 1, None)}

    def test_a_dead_socket_stops_nothing(self, attempt, execs):
        attempt.lose_the_socket()
        assert run_skill_main(main, self.SHARE).exit_code == 0
        assert execs == [self.SHARE]

    def test_other_commands_ask_nothing(self, attempt, execs):
        assert run_skill_main(main, ["drive", "files", "list"]).exit_code == 0
        assert len(execs) == 1 and attempt.rows() == {}

    def test_what_cannot_be_read_runs_and_is_marked(self, attempt, execs, caplog):
        argv = ["drive", "permissions", "create", "--json", "[" * 100_000]
        assert run_skill_main(main, argv).exit_code == 0
        assert execs == [argv]
        assert "RecursionError" in caplog.text and "[[" not in caplog.text
        attempt.checkpoint.close()
        with db.get_db(attempt.config.db_path) as conn:
            [row] = conn.execute("SELECT destination, note FROM task_traffic WHERE path = 'share'")
        assert tuple(row) == ("*", "incomplete")
