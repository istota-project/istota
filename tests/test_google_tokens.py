"""The shared token path keeps refresh, rotation and stored grants intact."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from istota import db
from istota.config import Config
from istota.credentials.google_tokens import access_token_for


@pytest.mark.parametrize("rotated", [False, True])
def test_refresh_and_store(tmp_path, monkeypatch, rotated):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(db_path=tmp_path / "test.db")
    config.google_workspace.enabled = True
    db.init_db(config.db_path)
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    scopes = '["https://www.googleapis.com/auth/drive.readonly"]'
    body = {"access_token": "new-token", "expires_in": 1200}
    if rotated:
        body["refresh_token"] = "rotated-token"
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", past, scopes)
        with patch("httpx.post", return_value=httpx.Response(200, json=body)) as post:
            assert access_token_for(conn, config, "alice") == "new-token"
        updated = db.get_google_token(conn, "alice")
        assert updated["refresh_token"] == ("rotated-token" if rotated else "refresh-token")
        assert updated["scopes"] == scopes
        assert 1198 < (datetime.fromisoformat(updated["token_expiry"]) - datetime.now(timezone.utc)).total_seconds() <= 1200
        with patch("httpx.post") as unused:
            assert access_token_for(conn, config, "alice") == "new-token"
            assert access_token_for(conn, config, "bob") is None
            unused.assert_not_called()
        post.assert_called_once()


def test_failed_refresh_keeps_row(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(db_path=tmp_path / "test.db")
    config.google_workspace.enabled = True
    db.init_db(config.db_path)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", "invalid-expiry")
        original = db.get_google_token(conn, "alice")
        with patch("httpx.post", return_value=httpx.Response(503, text="unavailable")):
            assert access_token_for(conn, config, "alice") is None
        assert db.get_google_token(conn, "alice") == original


# ISSUE-1125: a refresh token Google refuses is recorded, said once, and not retried.

PAST = "2000-01-01T00:00:00+00:00"
REFUSED = {"error": "invalid_grant", "error_description": "Token has been expired or revoked."}


def _config(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(db_path=tmp_path / "test.db")
    config.google_workspace.enabled = True
    db.init_db(config.db_path)
    return config


def _google_rows(conn, user_id="alice"):
    return conn.execute(
        "SELECT state, title, body FROM notifications "
        "WHERE user_id = ? AND source = 'connected_service' AND object_id = 'google'",
        (user_id,),
    ).fetchall()


def _handed_off(conn):
    return conn.execute(
        "SELECT COUNT(*) FROM shared_kv WHERE namespace = '_notification_delivery'"
    ).fetchone()[0]


def _row(conn):
    from istota.notifications.sources import NotificationRow

    row_id = conn.execute(
        "SELECT id FROM notifications WHERE source = 'connected_service' AND object_id = 'google'"
    ).fetchone()[0]
    return NotificationRow(
        id=row_id, user_id="alice", source="connected_service",
        dedup_key="service:google", object_type="secret", object_id="google",
        severity="warning", actionable=True, title="t", body="b",
    )


def test_invalid_grant_marks_the_row_and_tells_the_user_once(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    scopes = '["https://www.googleapis.com/auth/drive.readonly"]'
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", PAST, scopes)
        with patch("httpx.post", return_value=httpx.Response(400, json=REFUSED)) as post:
            assert access_token_for(conn, config, "alice") is None
            assert access_token_for(conn, config, "alice") is None
            assert access_token_for(conn, config, "alice") is None
        post.assert_called_once()

        assert db.google_token_state(conn, "alice") == "refused"
        assert db.get_google_scopes(conn, "alice") == [
            "https://www.googleapis.com/auth/drive.readonly"
        ]
        rows = _google_rows(conn)
        assert len(rows) == 1
        assert rows[0]["state"] == "open"
        assert rows[0]["title"] == "Google Workspace needs to be reconnected"
        assert "expired or revoked" in rows[0]["body"]
        assert _handed_off(conn) == 1


@pytest.mark.parametrize("response", [
    httpx.Response(500, text="backend error"),
    httpx.Response(400, json={"error": "invalid_request"}),
    httpx.Response(401, json={"error": "invalid_client"}),
    httpx.Response(400, text="not json"),
])
def test_other_refresh_failures_stay_transient(tmp_path, monkeypatch, response):
    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", PAST)
        with patch("httpx.post", return_value=response) as post:
            assert access_token_for(conn, config, "alice") is None
            assert access_token_for(conn, config, "alice") is None
        assert post.call_count == 2
        assert db.google_token_state(conn, "alice") == "connected"
        assert _google_rows(conn) == []


def test_a_network_error_stays_transient(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", PAST)
        with patch("httpx.post", side_effect=httpx.ConnectError("down")):
            assert access_token_for(conn, config, "alice") is None
        assert db.google_token_state(conn, "alice") == "connected"


def test_a_refusal_of_the_old_token_does_not_mark_a_reconnect_made_meanwhile(
    tmp_path, monkeypatch,
):
    # The refresh read the old token; the user reconnected while Google answered.
    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "old-refresh", PAST)

        def reconnect_then_refuse(*args, **kwargs):
            with db.get_db(config.db_path) as other:
                db.upsert_google_token(other, "alice", "new", "new-refresh", "2099-01-01T00:00:00")
            return httpx.Response(400, json=REFUSED)

        with patch("httpx.post", side_effect=reconnect_then_refuse):
            assert access_token_for(conn, config, "alice") is None
        assert db.google_token_state(conn, "alice") == "connected"
        assert _google_rows(conn) == []
        assert access_token_for(conn, config, "alice") == "new"


def test_reconnecting_clears_the_refusal_and_the_resolver_closes(tmp_path, monkeypatch):
    from istota.notifications.resolvers import connected_service

    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old-token", "refresh-token", PAST)
        with patch("httpx.post", return_value=httpx.Response(400, json=REFUSED)):
            access_token_for(conn, config, "alice")
        row = _row(conn)
        view = connected_service.RESOLVER.resolve(config, conn, row)
        assert view is not None
        assert view.actions[0].href == "/settings/connections"

        db.upsert_google_token(conn, "alice", "new-token", "new-refresh", PAST)
        assert db.google_token_state(conn, "alice") == "connected"
        assert connected_service.RESOLVER.resolve(config, conn, row) is None
        with patch("httpx.post", return_value=httpx.Response(
            200, json={"access_token": "fresh", "expires_in": 3600},
        )) as post:
            assert access_token_for(conn, config, "alice") == "fresh"
        post.assert_called_once()

        # A deliberate disconnect closes it too: nothing is left to reconnect.
        db.delete_google_token(conn, "alice")
        assert db.google_token_state(conn, "alice") is None
        assert connected_service.RESOLVER.resolve(config, conn, row) is None
