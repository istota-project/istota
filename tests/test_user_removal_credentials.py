"""Removing a user removes their credentials for outside accounts (ISSUE-1015).

`istota user remove` deleted the profile and a list of per-user rows but none of
the user's credentials: the Google token, the Nextcloud OAuth pair, connected
mail accounts and every `secrets` row stayed live, so an account re-created
under the same id was connected to the previous person's accounts.
"""

from __future__ import annotations

import pytest

from istota import db, user_profiles
from istota.credentials import local
from istota.credentials import store as secrets_store
from istota.mail import accounts
from istota.wallet import cards
from istota.webui import auth
from istota.webui import tokens as web_tokens
from tests.support.wallet import card_input

ROUTE = "AAAAAAAAAAAAAAAAAAAAAA"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    monkeypatch.setenv("ISTOTA_WEB_TOKEN_KEY", "cafebabe" * 8)
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


def _connect_everything(db_path, user):
    user_profiles.ensure_profile(db_path, user)
    with db.get_db(db_path) as conn:
        db.upsert_google_token(conn, user, "ya29.access", "1//refresh",
                               "2099-01-01T00:00:00+00:00", '["https://mail.google.com/"]')
    web_tokens.store_tokens(db_path, user, "nc-access", "nc-refresh", 3600)
    with db.get_db(db_path) as conn:
        account, _ = accounts.ensure_account(
            conn, user, slug="work", imap_host="imap.example.com", imap_username=f"{user}@example.com",
        )
        accounts.set_password(conn, user, account.id, "imap", "imap-secret")
    secrets_store.set_secret(db_path, user, "monarch", "password", "monarch-secret")
    with db.get_db(db_path) as conn:
        local.create(conn, user, local.LocalCredential(
            name="acme", value="vault-secret", url="https://acme.example.com",
        ))
        conn.execute(
            "INSERT INTO credential_grants (user_id, name, scope_mode, methods, allow_scheduled)"
            " VALUES (?, 'acme', 'all', '[]', 0)", (user,),
        )
        cards.add_card(conn, user, card_input(label="visa"))
        conn.execute(
            "INSERT INTO push_devices (user_id, token, environment, relay_route_id,"
            " relay_credential_ref, relay_url) VALUES (?, ?, 'production', ?, ?, 'https://relay.example.com')",
            (user, f"tok-{user}", ROUTE if user == "alice" else "BBBBBBBBBBBBBBBBBBBBBB", f"{user}.cap"),
        )
        conn.execute("INSERT INTO push_state (user_id, last_pushed_message_id) VALUES (?, 7)", (user,))
        conn.execute("INSERT INTO wallet_policies (user_id, auto_limit_cents) VALUES (?, 5000)", (user,))
        conn.execute(
            "INSERT INTO credential_grant_rooms (user_id, name, conversation_token) VALUES (?, 'acme', 'room')",
            (user,),
        )
        conn.execute(
            "INSERT INTO credential_task_grants (task_id, user_id, name, policy_revision) VALUES (?, ?, 'acme', 1)",
            (len(user), user),
        )
        for key in ("revision:acme", "granted_existing", "auto:acme"):
            db.kv_set(conn, user, "_credential_grants", key, "1")
        db.kv_set(conn, user, "_credential_fields", "acme", "acme")
        conn.execute(
            "INSERT INTO web_mobile_pairings (code_digest, user_id, auth_method, auth_epoch, created_at, expires_at)"
            " VALUES (?, ?, 'nextcloud', 0, '2026-01-01', '2099-01-01')", (f"digest-{user}", user),
        )
    auth.upsert_identity(db_path, user, f"{user}@example.com")
    auth.set_password(db_path, user, "correct horse battery staple")


def _what_is_left(db_path, user):
    with db.get_db(db_path) as conn:
        counts = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (user,)).fetchone()[0]
            for table in (
                "google_oauth_tokens", "web_user_tokens", "mail_accounts", "secrets",
                "secrets_history", "credential_bindings", "credential_grants",
                "credential_grant_rooms", "credential_task_grants", "credential_audit",
                "wallet_cards", "wallet_policies", "push_devices", "push_state",
                "web_auth_identities", "web_mobile_pairings",
            )
        }
        counts["istota_kv"] = conn.execute(
            "SELECT COUNT(*) FROM istota_kv WHERE user_id = ? AND namespace LIKE '\\_cred%' ESCAPE '\\'"
            " AND key != 'revision:acme'", (user,),
        ).fetchone()[0]
    return {table: count for table, count in counts.items() if count}


class TestRemovingAUser:
    def test_every_credential_goes_with_the_profile(self, db_path):
        _connect_everything(db_path, "alice")
        assert _what_is_left(db_path, "alice")

        assert user_profiles.delete_profile(db_path, "alice") is True

        assert _what_is_left(db_path, "alice") == {}

    def test_an_account_recreated_under_the_id_is_connected_to_nothing(self, db_path):
        _connect_everything(db_path, "alice")
        user_profiles.delete_profile(db_path, "alice")
        user_profiles.ensure_profile(db_path, "alice")

        with db.get_db(db_path) as conn:
            assert db.get_google_token(conn, "alice") is None
            assert accounts.list_accounts(conn, "alice") == []
            assert cards.list_cards(conn, "alice") == []
        assert web_tokens.get_access_token(db_path, _config(db_path), "alice") is None
        assert secrets_store.get_secret(db_path, "alice", "monarch", "password") is None
        assert secrets_store.get_secret(db_path, "alice", "vault_entries", "acme") is None

    def test_the_old_login_no_longer_signs_in_to_a_recreated_account(self, db_path):
        _connect_everything(db_path, "alice")
        old_epoch = auth.get_identity(db_path, "alice").credential_epoch

        user_profiles.delete_profile(db_path, "alice")
        user_profiles.ensure_profile(db_path, "alice")

        assert auth.get_identity(db_path, "alice") is None
        assert auth.get_identity_by_email(db_path, "alice@example.com") is None
        web_config = _config(db_path).web
        web_config.auth = ["email", "nextcloud"]
        with pytest.raises(ValueError):
            auth.validate_session_credential(db_path, "alice", "email", old_epoch, web_config)
        with pytest.raises(ValueError, match="revoked"):
            auth.validate_session_credential(db_path, "alice", "nextcloud", old_epoch, web_config)

    def test_grant_revisions_outlive_the_removal(self, db_path):
        _connect_everything(db_path, "alice")

        user_profiles.delete_profile(db_path, "alice")

        with db.get_db(db_path) as conn:
            keys = [row[0] for row in conn.execute(
                "SELECT key FROM istota_kv WHERE user_id = 'alice' AND namespace = '_credential_grants'")]
        assert keys == ["revision:acme"]

    def test_a_failed_credential_delete_keeps_the_profile(self, db_path):
        _connect_everything(db_path, "alice")
        with db.get_db(db_path) as conn:
            conn.execute(
                "CREATE TRIGGER refuse BEFORE DELETE ON web_user_tokens BEGIN SELECT RAISE(ABORT, 'refused'); END"
            )

        with pytest.raises(Exception, match="refused"):
            user_profiles.delete_profile(db_path, "alice")

        assert user_profiles.get_profile(db_path, "alice") is not None
        assert _what_is_left(db_path, "alice").get("google_oauth_tokens") == 1
        assert auth.get_identity(db_path, "alice") is not None

    def test_another_users_credentials_are_untouched(self, db_path):
        _connect_everything(db_path, "alice")
        _connect_everything(db_path, "bob")
        before = _what_is_left(db_path, "bob")

        user_profiles.delete_profile(db_path, "alice")

        assert _what_is_left(db_path, "bob") == before
        assert secrets_store.get_secret(db_path, "bob", "vault_entries", "acme") == "vault-secret"

    def test_a_relay_route_is_queued_for_revocation(self, db_path):
        _connect_everything(db_path, "alice")

        user_profiles.delete_profile(db_path, "alice")

        with db.get_db(db_path) as conn:
            queued = [row[0] for row in conn.execute("SELECT route_id FROM push_relay_revocations")]
        assert queued == [ROUTE]


def _config(db_path):
    from istota.config import Config

    config = Config()
    config.db_path = db_path
    config.web.token_storage = "encrypted"
    return config
