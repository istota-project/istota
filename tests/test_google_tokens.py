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


# ISSUE-1205: a refresh writes back only onto the grant it read.

OK = {"access_token": "refreshed-old", "expires_in": 3600}


def test_a_disconnect_during_the_refresh_stays_disconnected(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old", "old-refresh", PAST)

        def disconnect_then_answer(*args, **kwargs):
            with db.get_db(config.db_path) as other:
                db.delete_google_token(other, "alice")
            return httpx.Response(200, json=OK)

        with patch("httpx.post", side_effect=disconnect_then_answer):
            assert access_token_for(conn, config, "alice") is None
        assert db.google_token_state(conn, "alice") is None


@pytest.mark.parametrize("rotated", [False, True])
def test_a_reconnect_during_the_refresh_keeps_the_new_grant(tmp_path, monkeypatch, rotated):
    config = _config(tmp_path, monkeypatch)
    old_scopes = '["https://www.googleapis.com/auth/drive.readonly"]'
    new_scopes = (
        '["https://www.googleapis.com/auth/drive.readonly", '
        '"https://www.googleapis.com/auth/gmail.modify"]'
    )
    body = dict(OK, refresh_token="rotated-old") if rotated else OK
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old", "old-refresh", PAST, old_scopes)

        def reconnect_then_answer(*args, **kwargs):
            with db.get_db(config.db_path) as other:
                db.upsert_google_token(
                    other, "alice", "new", "new-refresh", "2099-01-01T00:00:00", new_scopes,
                )
            return httpx.Response(200, json=body)

        with patch("httpx.post", side_effect=reconnect_then_answer):
            assert access_token_for(conn, config, "alice") is None
        row = db.get_google_token(conn, "alice")
        assert row["access_token"] == "new"
        assert row["refresh_token"] == "new-refresh"
        assert row["scopes"] == new_scopes
        assert row["token_expiry"] == "2099-01-01T00:00:00"


def test_two_refreshes_of_the_same_grant_both_hand_out_their_token(tmp_path, monkeypatch):
    # Two tasks refresh at once; neither rotation-free answer changes the grant,
    # so the second write-back still lands and its caller is not refused.
    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old", "old-refresh", PAST)

        def other_refresh_then_answer(*args, **kwargs):
            with db.get_db(config.db_path) as other:
                with patch("httpx.post", return_value=httpx.Response(
                    200, json={"access_token": "first", "expires_in": 3600},
                )):
                    assert access_token_for(other, config, "alice") == "first"
            return httpx.Response(200, json={"access_token": "second", "expires_in": 3600})

        with patch("httpx.post", side_effect=other_refresh_then_answer):
            assert access_token_for(conn, config, "alice") == "second"
        row = db.get_google_token(conn, "alice")
        assert row["access_token"] == "second"
        assert row["refresh_token"] == "old-refresh"


# ISSUE-1207: a grant wider than the operator's ceiling is narrowed at refresh.

GMAIL = "https://www.googleapis.com/auth/gmail.modify"
DRIVE_RO = "https://www.googleapis.com/auth/drive.readonly"
FUTURE = "2099-01-01T00:00:00"
WIDE = f'["{GMAIL}", "{DRIVE_RO}"]'


class _Task:
    user_id = "alice"


class _Ctx:
    def __init__(self, config):
        self.config = config
        self.task = _Task()


def _sent_scope(post):
    return post.call_args.kwargs["data"].get("scope")


def test_a_service_off_the_ceiling_is_narrowed_out_of_the_task_token(tmp_path, monkeypatch):
    from istota.skills.google_workspace import setup_env

    config = _config(tmp_path, monkeypatch)
    with db.get_db(config.db_path) as conn:
        # Connected while the ceiling offered Gmail with send rights.
        db.upsert_google_token(conn, "alice", "wide-token", "ref", FUTURE, WIDE)
    # The operator then narrows the ceiling to read-only Drive.
    config.google_workspace.scopes = [DRIVE_RO]
    with patch("httpx.post", return_value=httpx.Response(
        200, json={"access_token": "drive-only", "expires_in": 3600, "scope": DRIVE_RO},
    )) as post:
        env = setup_env(_Ctx(config))
    assert env == {"GOOGLE_WORKSPACE_CLI_TOKEN": "drive-only"}
    assert _sent_scope(post) == DRIVE_RO

    # The narrowed token is kept and handed out again without another refresh.
    with patch("httpx.post") as unused:
        assert setup_env(_Ctx(config)) == {"GOOGLE_WORKSPACE_CLI_TOKEN": "drive-only"}
        unused.assert_not_called()
    with db.get_db(config.db_path) as conn:
        # The grant itself is left as Google made it.
        assert db.get_google_scopes(conn, "alice") == [GMAIL, DRIVE_RO]


def test_a_grant_inside_the_ceiling_reuses_its_token(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    config.google_workspace.scopes = [GMAIL, DRIVE_RO]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "wide-token", "ref", FUTURE, WIDE)
        with patch("httpx.post") as unused:
            assert access_token_for(conn, config, "alice") == "wide-token"
            unused.assert_not_called()


def test_every_refresh_asks_for_the_granted_scopes_within_the_ceiling(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    config.google_workspace.scopes = [GMAIL, DRIVE_RO]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "old", "ref", PAST, f'["openid", "{DRIVE_RO}"]')
        with patch("httpx.post", return_value=httpx.Response(200, json=OK)) as post:
            assert access_token_for(conn, config, "alice") == "refreshed-old"
        # Google's own boilerplate stays; it names no service.
        assert _sent_scope(post) == f"openid {DRIVE_RO}"


def test_nothing_left_in_the_ceiling_withholds_the_token(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    config.google_workspace.scopes = ["https://www.googleapis.com/auth/calendar.readonly"]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "wide-token", "ref", FUTURE, WIDE)
        with patch("httpx.post") as unused:
            assert access_token_for(conn, config, "alice") is None
            unused.assert_not_called()
        assert db.google_token_state(conn, "alice") == "connected"


@pytest.mark.parametrize("response", [
    httpx.Response(400, json={"error": "invalid_scope", "error_description": "Bad scope."}),
    # Google answered, but with more than was asked for.
    httpx.Response(200, json={"access_token": "still-wide", "expires_in": 3600,
                              "scope": f"{GMAIL} {DRIVE_RO}"}),
])
def test_a_refused_narrowing_withholds_and_asks_for_a_reconnect(tmp_path, monkeypatch, response):
    config = _config(tmp_path, monkeypatch)
    config.google_workspace.scopes = [DRIVE_RO]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "wide-token", "ref", FUTURE, WIDE)
        with patch("httpx.post", return_value=response) as post:
            assert access_token_for(conn, config, "alice") is None
            assert access_token_for(conn, config, "alice") is None
        post.assert_called_once()
        assert db.google_token_state(conn, "alice") == "refused"
        rows = _google_rows(conn)
        assert len(rows) == 1
        assert rows[0]["title"] == "Google Workspace needs to be reconnected"


def test_a_widened_ceiling_refreshes_a_narrowed_token_at_expiry(tmp_path, monkeypatch):
    config = _config(tmp_path, monkeypatch)
    config.google_workspace.scopes = [DRIVE_RO]
    with db.get_db(config.db_path) as conn:
        db.upsert_google_token(conn, "alice", "wide-token", "ref", PAST, WIDE)
        with patch("httpx.post", return_value=httpx.Response(200, json=OK)) as post:
            assert access_token_for(conn, config, "alice") == "refreshed-old"
        assert _sent_scope(post) == DRIVE_RO
        assert db.get_google_token(conn, "alice")["access_scopes"] == f'["{DRIVE_RO}"]'

        config.google_workspace.scopes = [GMAIL, DRIVE_RO]
        conn.execute("UPDATE google_oauth_tokens SET token_expiry = ?", (PAST,))
        conn.commit()
        with patch("httpx.post", return_value=httpx.Response(
            200, json={"access_token": "both", "expires_in": 3600},
        )) as post:
            assert access_token_for(conn, config, "alice") == "both"
        assert _sent_scope(post) == f"{GMAIL} {DRIVE_RO}"
