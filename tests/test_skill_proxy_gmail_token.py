"""A Gmail access token on the skill proxy's private channel (`gmail_token`).

The email CLI runs host-side without the master key, so it cannot read the
stored Google token itself; the channel mints one per call. What matters: a
token reaches only the `email` skill's own invocation, for this task's own
user, on a turn that user wrote, on a task whose reach keeps Google Workspace,
and a `send` token only for a Gmail grant at read and write. Each refusal is
checked in its order, so the earlier answer wins when two apply.
"""

from __future__ import annotations

import json
import logging
import socket
import threading

import pytest

from istota import db
from istota.config import Config, GoogleWorkspaceConfig
from istota.sandbox import credential_shim
from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR
from istota.sandbox.skill_proxy import SkillProxy

TOKEN = "placeholder-gmail-token"
GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        task_id = db.create_task(conn, user_id="alice", prompt="mail?", source_type="talk")
        conn.commit()
    config = Config(
        db_path=path,
        google_workspace=GoogleWorkspaceConfig(
            enabled=True, client_id="id", client_secret="secret",
            scopes=[GMAIL_READONLY, GMAIL_MODIFY, DRIVE_READONLY],
        ),
    )
    minted = []

    def access_token_for(conn, cfg, user_id):
        minted.append(user_id)
        return TOKEN

    monkeypatch.setattr("istota.credentials.google_tokens.access_token_for", access_token_for)
    return {"path": path, "config": config, "task_id": task_id, "minted": minted}


def grant(env, scopes, *, user="alice", refused=False):
    with db.get_db(env["path"]) as conn:
        conn.execute(
            "INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, "
            "token_expiry, scopes, refused_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user, b"x", b"x", "2099-01-01T00:00:00", json.dumps(scopes),
             "2026-01-01 00:00:00" if refused else None),
        )
        conn.commit()


def proxy_for(env, tmp_path, *, withheld=()):
    base_env = {WITHHELD_SCOPES_VAR: ",".join(sorted(withheld))} if withheld else {}
    return SkillProxy(tmp_path / "proxy.sock", {}, base_env, config=env["config"],
                      user_id="alice", task_id=env["task_id"])


def exchange(proxy, payload, *, skill="email", public=False):
    client, server = socket.socketpair()
    if public:
        worker = threading.Thread(target=proxy._handle_connection, args=(server,))
    else:
        worker = threading.Thread(target=proxy._serve_credential_channel, args=(server,),
                                  kwargs={"skill": skill})
    worker.start()
    try:
        client.settimeout(3)
        client.sendall(json.dumps(payload).encode() + b"\n")
        return json.loads(client.makefile("rb").readline())
    finally:
        client.close()
        worker.join(3)
        server.close()
        assert not worker.is_alive()


def ask(purpose="read"):
    return {"type": "gmail_token", "purpose": purpose}


def _turn(env, **author):
    with db.get_db(env["path"]) as conn:
        token = db.create_web_chat_room(conn, "alice", "general").token
        db.add_message(conn, token, role="user", body="check my gmail",
                       origin_surface="web", task_id=env["task_id"], **author)
        conn.commit()


class TestServed:
    def test_a_read_token_on_a_readonly_grant(self, env, tmp_path):
        grant(env, [GMAIL_READONLY])
        assert exchange(proxy_for(env, tmp_path), ask()) == {"token": TOKEN}
        assert env["minted"] == ["alice"]

    def test_a_send_token_on_a_full_grant(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        assert exchange(proxy_for(env, tmp_path), ask("send")) == {"token": TOKEN}

    def test_another_withheld_scope_does_not_matter(self, env, tmp_path):
        grant(env, [GMAIL_READONLY])
        proxy = proxy_for(env, tmp_path, withheld={"browse", "devbox"})
        assert exchange(proxy, ask()) == {"token": TOKEN}

    def test_the_token_is_never_logged(self, env, tmp_path, caplog):
        grant(env, [GMAIL_READONLY])
        with caplog.at_level(logging.DEBUG):
            exchange(proxy_for(env, tmp_path), ask())
            exchange(proxy_for(env, tmp_path), ask("send"))
        assert TOKEN not in caplog.text
        assert "gmail_token served" in caplog.text
        assert "reason=gmail_read_only" in caplog.text


class TestRefusedInOrder:
    # `feeds` reads Gmail with a token the daemon gives its scheduled poll, so
    # no command a model runs may get one here.
    @pytest.mark.parametrize("skill", ["google_workspace", "feeds"])
    def test_another_skill(self, env, tmp_path, skill):
        grant(env, [GMAIL_MODIFY])
        reply = exchange(proxy_for(env, tmp_path), {"type": "gmail_token", "purpose": "bogus"},
                         skill=skill)
        assert reply == {"ok": False, "reason": "skill_not_permitted"}
        assert env["minted"] == []

    def test_a_channel_with_no_skill_named(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        assert exchange(proxy_for(env, tmp_path), ask(), skill=None)["reason"] == "skill_not_permitted"

    @pytest.mark.parametrize("purpose", [None, "", "write", 1, ["read"]])
    def test_an_unknown_purpose(self, env, tmp_path, purpose):
        reply = exchange(proxy_for(env, tmp_path), {"type": "gmail_token", "purpose": purpose})
        assert reply == {"ok": False, "reason": "invalid_credential_request"}

    def test_a_proxy_with_no_task(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        proxy = proxy_for(env, tmp_path)
        proxy.task_id = None
        assert exchange(proxy, ask())["reason"] == "account_channel_unavailable"

    def test_no_google_row(self, env, tmp_path):
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "gmail_not_connected"

    def test_a_grant_without_gmail(self, env, tmp_path):
        grant(env, [DRIVE_READONLY])
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "gmail_not_connected"

    def test_google_off(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        env["config"].google_workspace.enabled = False
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "gmail_not_connected"

    def test_another_users_grant_is_not_this_users(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY], user="bob")
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "gmail_not_connected"

    def test_a_turn_somebody_else_wrote(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        _turn(env, author_label="mallory@elsewhere.example")
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "not_owner_turn"
        assert env["minted"] == []

    def test_not_connected_comes_before_the_turn(self, env, tmp_path):
        _turn(env, author_label="mallory@elsewhere.example")
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "gmail_not_connected"

    def test_a_task_withholding_google_workspace(self, env, tmp_path):
        # A limited job with no `skill:google_workspace` grant keeps `email`
        # (egress: local) but must not reach the mailbox gws would need the
        # grant for.
        grant(env, [GMAIL_MODIFY])
        proxy = proxy_for(env, tmp_path, withheld={"browse", "google_workspace"})
        assert exchange(proxy, ask())["reason"] == "gmail_not_granted_to_task"
        assert env["minted"] == []

    def test_the_turn_comes_before_the_task_grant(self, env, tmp_path):
        grant(env, [GMAIL_MODIFY])
        _turn(env, author_user_id="bob")
        proxy = proxy_for(env, tmp_path, withheld={"google_workspace"})
        assert exchange(proxy, ask())["reason"] == "not_owner_turn"

    def test_send_on_a_readonly_grant(self, env, tmp_path):
        grant(env, [GMAIL_READONLY])
        assert exchange(proxy_for(env, tmp_path), ask("send"))["reason"] == "gmail_read_only"
        assert env["minted"] == []

    def test_the_ceiling_cuts_send(self, env, tmp_path):
        grant(env, [GMAIL_READONLY, GMAIL_MODIFY])
        env["config"].google_workspace.scopes = [GMAIL_READONLY]
        assert exchange(proxy_for(env, tmp_path), ask("send"))["reason"] == "gmail_read_only"

    def test_the_task_grant_comes_before_read_only(self, env, tmp_path):
        grant(env, [GMAIL_READONLY])
        proxy = proxy_for(env, tmp_path, withheld={"google_workspace"})
        assert exchange(proxy, ask("send"))["reason"] == "gmail_not_granted_to_task"

    def test_no_token_after_the_checks_is_reconnect(self, env, tmp_path, monkeypatch):
        grant(env, [GMAIL_READONLY], refused=True)
        monkeypatch.setattr("istota.credentials.google_tokens.access_token_for",
                            lambda conn, cfg, user_id: None)
        assert exchange(proxy_for(env, tmp_path), ask())["reason"] == "reconnect_needed"

    def test_an_unexpected_error_is_redacted(self, env, tmp_path, monkeypatch, caplog):
        grant(env, [GMAIL_READONLY])

        def broken(conn, cfg, user_id):
            raise RuntimeError(TOKEN)
        monkeypatch.setattr("istota.credentials.google_tokens.access_token_for", broken)
        with caplog.at_level(logging.DEBUG):
            reply = exchange(proxy_for(env, tmp_path), ask())
        assert reply == {"ok": False, "reason": "gmail_token_error"}
        assert TOKEN not in caplog.text
        assert "RuntimeError" in caplog.text

    def test_the_public_socket_serves_nothing(self, env, tmp_path, monkeypatch):
        grant(env, [GMAIL_MODIFY])
        reply = exchange(proxy_for(env, tmp_path), ask(), public=True)
        assert reply == {"ok": False, "reason": "account_channel_unavailable"}
        assert env["minted"] == []


class TestTheShim:
    def _with_reply(self, monkeypatch, reply):
        monkeypatch.setattr(credential_shim, "_request", lambda payload, credential_fd: reply)

    def test_no_fd_is_unavailable(self):
        with pytest.raises(credential_shim.ProxyError, match="account_channel_unavailable"):
            credential_shim.fetch_gmail_token("read", credential_fd=None)

    def test_a_token(self, monkeypatch):
        self._with_reply(monkeypatch, {"token": TOKEN})
        assert credential_shim.fetch_gmail_token("read", credential_fd="5") == TOKEN

    @pytest.mark.parametrize("reason", sorted(credential_shim.GMAIL_TOKEN_REASONS))
    def test_a_known_refusal_is_passed_on(self, monkeypatch, reason):
        self._with_reply(monkeypatch, {"ok": False, "reason": reason})
        with pytest.raises(credential_shim.ProxyError) as raised:
            credential_shim.fetch_gmail_token("send", credential_fd="5")
        assert str(raised.value) == reason

    @pytest.mark.parametrize("reply", [
        {"ok": False, "reason": "something the proxy made up"},
        {"token": ""}, {"token": 7}, {"token": TOKEN, "extra": 1}, {}, [],
    ])
    def test_anything_else_is_an_error(self, monkeypatch, reply):
        self._with_reply(monkeypatch, reply)
        with pytest.raises(credential_shim.ProxyError) as raised:
            credential_shim.fetch_gmail_token("read", credential_fd="5")
        assert str(raised.value) == "gmail_token_error"

    def test_a_broken_channel_is_unavailable(self, monkeypatch):
        def broken(payload, credential_fd):
            raise credential_shim.ProxyError("socket closed")
        monkeypatch.setattr(credential_shim, "_request", broken)
        with pytest.raises(credential_shim.ProxyError, match="account_channel_unavailable"):
            credential_shim.fetch_gmail_token("read", credential_fd="5")
