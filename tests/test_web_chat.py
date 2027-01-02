"""Tests for the web chat surface (Phase 1 backend)."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from istota import db
from istota.brain.claude_code import OPUS
from istota.config import (
    Config,
    SiteConfig,
    UserConfig,
    WebChatConfig,
    WebConfig,
    load_config,
)
from istota.transport.registry import make_registry
from istota.transport.routing import plan_has_surface, resolve_delivery_plan

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

_needs_web_deps = pytest.mark.skipif(
    not _has_web_deps, reason="web dependencies not installed",
)

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "istota.db"
    db.init_db(db_path)
    with db.get_db(db_path) as c:
        yield c


# ---------------------------------------------------------------------------
# _trace_segments — ordered history segment reconstruction
# ---------------------------------------------------------------------------


@_needs_web_deps
class TestTraceSegments:
    def _fn(self):
        from istota.webui.app import _trace_segments
        return _trace_segments

    def test_ordered_trace_skips_cm_boundary_and_canonicalizes_answer(self):
        import json
        trace = json.dumps([
            {"type": "text", "text": "Let me check."},
            {"type": "cm_boundary"},
            {"type": "tool", "text": "calendar list"},
            {"type": "text", "text": "draft answer"},
        ])
        segs = self._fn()(trace, None, "final answer")
        assert segs == [
            {"kind": "text", "text": "Let me check."},
            {"kind": "tool", "text": "calendar list"},
            {"kind": "text", "text": "final answer"},
        ]

    def test_a_steer_note_keeps_its_place(self):
        import json
        trace = json.dumps([
            {"type": "tool", "text": "calendar list"},
            {"type": "steer", "text": "a joke too"},
            {"type": "text", "text": "draft answer"},
        ])
        assert self._fn()(trace, None, "final answer") == [
            {"kind": "tool", "text": "calendar list"},
            {"kind": "steer", "text": "a joke too"},
            {"kind": "text", "text": "final answer"},
        ]

    def test_trace_ending_in_tool_appends_result(self):
        import json
        trace = json.dumps([
            {"type": "text", "text": "narration"},
            {"type": "tool", "text": "ran a thing"},
        ])
        segs = self._fn()(trace, None, "the answer")
        assert segs == [
            {"kind": "text", "text": "narration"},
            {"kind": "tool", "text": "ran a thing"},
            {"kind": "text", "text": "the answer"},
        ]

    def test_no_trace_falls_back_to_actions_taken(self):
        import json
        actions = json.dumps(["Read a.txt", "Grep b"])
        segs = self._fn()(None, actions, "result text")
        assert segs == [
            {"kind": "tool", "text": "Read a.txt"},
            {"kind": "tool", "text": "Grep b"},
            {"kind": "text", "text": "result text"},
        ]

    def test_neither_trace_nor_actions_returns_result_only(self):
        assert self._fn()(None, None, "just the answer") == [
            {"kind": "text", "text": "just the answer"},
        ]

    def test_empty_result_with_nothing_is_empty(self):
        assert self._fn()(None, None, "") == []
        assert self._fn()(None, None, None) == []

    def test_malformed_trace_falls_back_without_raising(self):
        segs = self._fn()("{not json", '["Tool A"]', "answer")
        assert segs == [
            {"kind": "tool", "text": "Tool A"},
            {"kind": "text", "text": "answer"},
        ]

    def test_empty_result_keeps_trace_text(self):
        import json
        trace = json.dumps([{"type": "text", "text": "streamed"}])
        # An empty result leaves the trace's trailing text as the answer.
        assert self._fn()(trace, None, "") == [
            {"kind": "text", "text": "streamed"},
        ]

    def test_cancelled_appends_notice_without_overwriting_trace(self):
        import json
        trace = json.dumps([
            {"type": "tool", "text": "Read a.txt"},
            {"type": "text", "text": "partial analysis"},
        ])
        # ISSUE-183: a cancelled task's terminal notice is appended after the
        # trace's intermediate content — the trailing text is intermediate, not
        # a draft answer, so overwriting it (the completed-task path) would lose it.
        segs = self._fn()(trace, None, "Cancelled by user", status="cancelled")
        assert segs == [
            {"kind": "tool", "text": "Read a.txt"},
            {"kind": "text", "text": "partial analysis"},
            {"kind": "text", "text": "Cancelled by user"},
        ]

    def test_failed_appends_error_without_overwriting_trace(self):
        import json
        trace = json.dumps([
            {"type": "text", "text": "Let me check."},
            {"type": "tool", "text": "Bash: grep foo"},
        ])
        segs = self._fn()(trace, None, "API error: rate limited", status="failed")
        assert segs == [
            {"kind": "text", "text": "Let me check."},
            {"kind": "tool", "text": "Bash: grep foo"},
            {"kind": "text", "text": "API error: rate limited"},
        ]

    def test_cancelled_with_no_trace_appends_notice(self):
        # No trace + cancelled → just the cancel notice (not blank).
        assert self._fn()(None, None, "Cancelled by user", status="cancelled") == [
            {"kind": "text", "text": "Cancelled by user"},
        ]

    def test_failed_empty_error_keeps_trace_text(self):
        import json
        trace = json.dumps([{"type": "text", "text": "streamed"}])
        # An empty error leaves the trace intact (no blank trailing segment).
        assert self._fn()(trace, None, "", status="failed") == [
            {"kind": "text", "text": "streamed"},
        ]

    def test_trace_text_none_value_becomes_empty(self):
        import json
        # Robustness: a trace entry with an explicit null ``text`` must not
        # render as the literal string "None".
        trace = json.dumps([{"type": "text", "text": None}, {"type": "tool", "text": None}])
        segs = self._fn()(trace, None, "", status="cancelled")
        assert segs == [
            {"kind": "text", "text": ""},
            {"kind": "tool", "text": ""},
        ]

    def test_a_confirmed_turn_keeps_its_question_above_the_answer(self):
        """ISSUE-592: the gate renders, answered, between the two passes, and the
        canonical answer replaces the re-run's text rather than the question."""
        import json
        trace = json.dumps([
            {"type": "text", "text": "Looked."},
            {"type": "tool", "text": "listed"},
            {"type": "gate", "text": "May I delete it?"},
            {"type": "tool", "text": "deleted"},
            {"type": "text", "text": "draft"},
        ])
        assert self._fn()(trace, None, "Done.") == [
            {"kind": "text", "text": "Looked."},
            {"kind": "tool", "text": "listed"},
            {"kind": "gate", "text": "May I delete it?", "outcome": "approved"},
            {"kind": "tool", "text": "deleted"},
            {"kind": "text", "text": "Done."},
        ]

    def test_the_last_gate_is_open_while_parked_and_closed_when_cancelled(self):
        """An entry with no recorded outcome: a cancelled task does not say who
        cancelled it, so nobody is said to have declined."""
        import json
        trace = json.dumps([
            {"type": "tool", "text": "listed"},
            {"type": "gate", "text": "May I?"},
        ])
        parked = self._fn()(trace, None, "", status="pending_confirmation")
        assert parked[-1] == {"kind": "gate", "text": "May I?"}
        closed = self._fn()(trace, None, "", status="cancelled")
        assert closed[-1] == {"kind": "gate", "text": "May I?", "outcome": "closed"}

    def test_an_approved_run_stopped_early_stays_approved(self):
        """The re-run's stamp outranks the cancelled status around it."""
        import json
        trace = json.dumps([{"type": "gate", "text": "May I?", "outcome": "approved"}])
        segs = self._fn()(trace, None, "", status="cancelled")
        assert segs == [{"kind": "gate", "text": "May I?", "outcome": "approved"}]


# ---------------------------------------------------------------------------
# DB layer: rooms + rate-limit counter
# ---------------------------------------------------------------------------


class TestWebChatRoomsDB:
    def test_ensure_default_creates_general(self, conn):
        room = db.ensure_default_web_chat_room(conn, "alice")
        assert room.name == "general"
        assert room.user_id == "alice"
        assert db.is_canonical_room_token(room.token)
        assert not room.archived

    def test_ensure_default_idempotent(self, conn):
        first = db.ensure_default_web_chat_room(conn, "alice")
        second = db.ensure_default_web_chat_room(conn, "alice")
        assert first.id == second.id

    def test_create_and_list_rooms_oldest_first(self, conn):
        db.create_web_chat_room(conn, "alice", "general")
        db.create_web_chat_room(conn, "alice", "ideas")
        rooms = db.list_web_chat_rooms(conn, "alice")
        assert [r.name for r in rooms] == ["general", "ideas"]

    def test_rooms_are_per_user(self, conn):
        db.create_web_chat_room(conn, "alice", "general")
        db.create_web_chat_room(conn, "bob", "general")
        assert len(db.list_web_chat_rooms(conn, "alice")) == 1
        assert len(db.list_web_chat_rooms(conn, "bob")) == 1

    def test_tokens_are_unique(self, conn):
        a = db.create_web_chat_room(conn, "alice", "one")
        b = db.create_web_chat_room(conn, "alice", "two")
        assert a.token != b.token

    def test_rename_room(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        updated = db.update_web_chat_room(conn, room.id, name="renamed")
        assert updated.name == "renamed"

    def test_archive_hides_from_default_list(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        db.set_room_archived_for(conn, room.token, "alice", True)
        assert db.list_web_chat_rooms(conn, "alice") == []
        assert len(db.list_web_chat_rooms(conn, "alice", include_archived=True)) == 1

    def test_get_by_token(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        found = db.get_web_chat_room_by_token(conn, room.token)
        assert found.id == room.id

    def test_count_recent_web_sends(self, conn):
        from istota.rooms.speech_gate import GateDecision, record_decision

        room = db.create_web_chat_room(conn, "alice", "general")
        for _ in range(3):
            db.create_task(
                conn, prompt="hi", user_id="alice", source_type="web",
                conversation_token=room.token, output_target="web",
            )
        # A non-web task for the same user must not be counted.
        db.create_task(conn, prompt="x", user_id="alice", source_type="talk")
        # A web turn the gate recorded without answering counts; one it
        # answered is already counted by its task; a Talk one does not count.
        record_decision(conn, room_token=room.token, surface="web", user_id="alice",
                        message_id=1, decision=GateDecision(False, "mode_mention"))
        record_decision(conn, room_token=room.token, surface="web", user_id="alice",
                        message_id=2, decision=GateDecision(True, "addressed"))
        record_decision(conn, room_token=room.token, surface="talk", user_id="alice",
                        message_id=3, decision=GateDecision(False, "mode_mention"))
        assert db.count_recent_web_sends(conn, "alice", 300) == 4


def _add_system(conn, token: str, text: str, title: str | None = None) -> int:
    """A bot-delivered room message, the way WebTransport.deliver writes one."""
    return db.add_message(
        conn, token, role="system", body=text, origin_surface="web", title=title,
    )


class TestWebChatMessagesDB:
    """Bot-delivered (unsolicited) room messages — the `web` delivery surface.

    These live in the canonical `messages` store as role='system' rows now; the
    legacy `web_chat_messages` accessors are gone (live-web-chat-room-stream
    Stage 6), though the table itself survives for the delete cascade."""

    def test_add_and_list_oldest_first(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        _add_system(conn, room.token, "first")
        _add_system(conn, room.token, "second", title="T")
        msgs = db.list_system_messages(conn, room.token)
        assert [m.body for m in msgs] == ["first", "second"]
        assert msgs[0].role == "system"
        assert msgs[1].title == "T"

    def test_add_returns_id(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        mid = _add_system(conn, room.token, "x")
        assert isinstance(mid, int) and mid > 0

    def test_scoped_by_token(self, conn):
        a = db.create_web_chat_room(conn, "alice", "one")
        b = db.create_web_chat_room(conn, "alice", "two")
        _add_system(conn, a.token, "in-a")
        assert [m.body for m in db.list_system_messages(conn, a.token)] == ["in-a"]
        assert db.list_system_messages(conn, b.token) == []

    def test_limit_keeps_most_recent(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        for i in range(5):
            _add_system(conn, room.token, f"m{i}")
        msgs = db.list_system_messages(conn, room.token, limit=2)
        assert [m.body for m in msgs] == ["m3", "m4"]


def _seed_task_event(conn, task_id: int, seq: int = 1) -> None:
    """Insert a bare task_events row for a task (mirrors EventWriter.emit)."""
    conn.execute(
        "INSERT INTO task_events (task_id, seq, kind, payload, created_at) "
        "VALUES (?, ?, 'result', '{}', datetime('now'))",
        (task_id, seq),
    )


class TestWebChatRoomDelete:
    """Hard delete + cascade across every table keyed on a room's token."""

    def test_delete_removes_room(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        assert db.delete_web_chat_room(conn, room.id, "alice") is True
        assert db.list_web_chat_rooms(conn, "alice") == []

    def test_delete_cascades_tasks_and_events(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        other = db.create_web_chat_room(conn, "alice", "keep")
        tid = db.create_task(
            conn, prompt="hi", user_id="alice", source_type="web",
            conversation_token=room.token, output_target="web",
        )
        _seed_task_event(conn, tid)
        # A task in another room must survive.
        keep_tid = db.create_task(
            conn, prompt="stay", user_id="alice", source_type="web",
            conversation_token=other.token, output_target="web",
        )
        _seed_task_event(conn, keep_tid)

        assert db.delete_web_chat_room(conn, room.id, "alice") is True

        assert db.get_task(conn, tid) is None
        assert db.get_task_events(conn, tid) == []
        assert db.get_task(conn, keep_tid) is not None
        assert len(db.get_task_events(conn, keep_tid)) == 1

    def test_delete_cascades_web_chat_messages(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        other = db.create_web_chat_room(conn, "alice", "keep")
        _add_system(conn, room.token, "gone")
        _add_system(conn, other.token, "stays")

        assert db.delete_web_chat_room(conn, room.id, "alice") is True

        assert db.list_system_messages(conn, room.token) == []
        assert [m.body for m in db.list_system_messages(conn, other.token)] == ["stays"]

    def test_delete_cascades_channel_sleep_state(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        db.set_channel_sleep_cycle_last_run(conn, room.token, None)
        assert db.get_channel_sleep_cycle_last_run(conn, room.token)[0] is not None

        assert db.delete_web_chat_room(conn, room.id, "alice") is True

        assert db.get_channel_sleep_cycle_last_run(conn, room.token)[0] is None

    def test_delete_wrong_user_returns_false(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        assert db.delete_web_chat_room(conn, room.id, "bob") is False
        assert len(db.list_web_chat_rooms(conn, "alice")) == 1

    def test_delete_unknown_id_returns_false(self, conn):
        assert db.delete_web_chat_room(conn, 9999, "alice") is False

    def test_count_active_web_tasks(self, conn):
        room = db.create_web_chat_room(conn, "alice", "general")
        other = db.create_web_chat_room(conn, "alice", "other")
        # Two non-terminal tasks on the room token.
        for _ in range(2):
            db.create_task(
                conn, prompt="hi", user_id="alice", source_type="web",
                conversation_token=room.token, output_target="web",
            )
        # A terminal task on the same token must not be counted.
        done = db.create_task(
            conn, prompt="done", user_id="alice", source_type="web",
            conversation_token=room.token, output_target="web",
        )
        db.update_task_status(conn, done, "completed", result="ok")
        # A task in another room must not be counted.
        db.create_task(
            conn, prompt="elsewhere", user_id="alice", source_type="web",
            conversation_token=other.token, output_target="web",
        )

        assert db.count_active_web_tasks(conn, room.token, "alice") == 2

    def test_count_active_web_tasks_includes_foreign_push(self, conn):
        # An email reply routed INTO a room (source_type="email") targets the
        # room via conversation_token and will write to it — the busy-room
        # delete guard must count it, not just source_type="web" tasks.
        room = db.create_web_chat_room(conn, "alice", "general")
        db.create_task(
            conn, prompt="email reply", user_id="alice", source_type="email",
            conversation_token=room.token, output_target=f"web:{room.token},email",
        )
        assert db.count_active_web_tasks(conn, room.token, "alice") == 1


# ---------------------------------------------------------------------------
# Delivery routing: web is a stream surface (no Talk/email push)
# ---------------------------------------------------------------------------


class TestWebDeliveryRouting:
    def _config(self, tmp_path):
        return Config(db_path=tmp_path / "istota.db")

    def test_web_output_target_resolves_to_stream(self, tmp_path):
        config = self._config(tmp_path)
        task = db.Task(
            id=1, status="completed", source_type="web", user_id="alice",
            prompt="hi", conversation_token="web-alice-abc", output_target="web",
        )
        plan = resolve_delivery_plan(config, task, make_registry(config))
        assert plan_has_surface(plan, "web")
        assert not plan_has_surface(plan, "talk")
        assert not plan_has_surface(plan, "email")
        assert all(d.kind == "stream" for d in plan)

    def test_web_default_plan_when_target_unset(self, tmp_path):
        config = self._config(tmp_path)
        task = db.Task(
            id=1, status="completed", source_type="web", user_id="alice",
            prompt="hi", conversation_token="web-alice-abc", output_target=None,
        )
        plan = resolve_delivery_plan(config, task, make_registry(config))
        assert plan_has_surface(plan, "web")
        assert not plan_has_surface(plan, "talk")


# ---------------------------------------------------------------------------
# Config parsing
# ---------------------------------------------------------------------------


class TestWebChatConfig:
    def test_defaults(self):
        chat = WebChatConfig()
        assert chat.max_prompt_chars == 32000
        assert chat.rate_limit_messages == 30
        assert "pdf" in chat.attachment_extensions

    def test_camera_formats_are_accepted(self):
        """The formats a phone actually produces.

        `heic` is what an iPhone photo is before anything re-encodes it, and
        `webm` is what MediaRecorder hands the voice button on Chrome and
        Firefox. Either one falling out of this list is a 400 on the extension
        alone, which says nothing about the format having been the problem.
        """
        chat = WebChatConfig()
        for ext in ("heic", "jpeg", "webm", "m4a"):
            assert ext in chat.attachment_extensions, ext

    def test_parsed_from_toml(self, tmp_path):
        toml = tmp_path / "config.toml"
        toml.write_text(
            "[web]\nenabled = true\n\n"
            "[web.chat]\nmax_prompt_chars = 1000\nrate_limit_messages = 5\n"
        )
        config = load_config(toml)
        assert config.web.chat.max_prompt_chars == 1000
        assert config.web.chat.rate_limit_messages == 5
        # Untouched knobs keep defaults.
        assert config.web.chat.max_attachment_mb == 25

    @_needs_web_deps
    def test_sse_poll_interval_wired(self, tmp_path):
        """The SSE generator's poll cadence must come from config, not a
        hardcoded constant."""
        import istota.webui.app as mod
        config = _make_config(tmp_path)
        config.web.chat.sse_poll_interval_ms = 750
        mod._config = config
        assert mod._sse_poll_seconds() == 0.75


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------


def _make_config(tmp_path):
    db_path = tmp_path / "istota.db"
    db.init_db(db_path)
    return Config(
        db_path=db_path,
        workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice"),
               "bob": UserConfig(display_name="Bob")},
        web=WebConfig(
            enabled=True, port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="s",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )


def _patch_app(config):
    import istota.webui.app as mod
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    return mod.app


async def _login(client, username):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(
        return_value={"user_id": username},
    )
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


@pytest.fixture
async def chat_client(tmp_path):
    config = _make_config(tmp_path)
    app = _patch_app(config)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


@_needs_web_deps
class TestChatRoomsApi:
    async def test_rooms_requires_auth(self, chat_client):
        resp = await chat_client.get("/istota/api/chat/rooms")
        assert resp.status_code == 401

    async def test_list_rooms_autocreates_general(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get("/istota/api/chat/rooms", cookies=cookies)
        assert resp.status_code == 200
        rooms = resp.json()["rooms"]
        assert len(rooms) == 1
        assert rooms[0]["name"] == "general"

    async def test_create_room(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "ideas"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "ideas"
        # Carries the sidebar's sort key, so a just-created room sorts to the
        # top instead of below every room the user hasn't touched in weeks.
        assert resp.json()["last_activity"].endswith("Z")

    async def test_rename_room(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "old"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}", json={"name": "new"},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["name"] == "new"

    async def test_cannot_touch_other_users_room(self, chat_client):
        alice = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "secret"}, cookies=alice,
            headers={"origin": "https://example.com"},
        )).json()
        bob = await _login(chat_client, "bob")
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}", json={"name": "x"},
            cookies=bob, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404

    async def test_set_room_model_default(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "claude-opus-5", "effort": "high"},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["model"] == "claude-opus-5"  # stored as the id within its provider (D22)
        assert body["effort"] == "high"
        # Surfaced in the room listing too.
        rooms = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"]
        room = next(r for r in rooms if r["id"] == created["id"])
        assert room["model"] == "claude-opus-5"
        assert room["effort"] == "high"

    async def test_clear_room_model_default(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "claude-opus-5"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "", "effort": ""}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["model"] is None
        assert resp.json()["effort"] is None

    async def test_rename_preserves_model_default(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "claude-opus-5"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        # A name-only edit must not clobber the model default.
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}", json={"name": "renamed"},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.json()["model"] == "claude-opus-5"

    async def test_unknown_model_rejected(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "gpt-9"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 422  # a resolver refusal, with its code

    async def test_invalid_effort_rejected(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"effort": "turbo"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400


@_needs_web_deps
class TestRoomColour:
    """Per-user room colour (ISSUE-433).

    The colour lives on the `web_chat_rooms` handle rather than the canonical
    `rooms` registry, so two members of one shared Talk room can tint it
    differently. That is the whole reason it is not beside `model` / `effort` /
    `brain`, every one of which is deliberately room-global.
    """

    @pytest.fixture
    async def client_and_config(self, tmp_path):
        config = _make_config(tmp_path)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    async def _room(self, client, cookies, name="r"):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": name}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()

    async def test_colour_round_trips_through_patch_and_listing(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = await self._room(chat_client, cookies)
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "teal"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["color"] == "teal"
        # And it survives into the listing, which is a separate payload built
        # by the same `_room_to_dict`.
        listing = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"]
        row = next(r for r in listing if r["id"] == created["id"])
        assert row["color"] == "teal"

    async def test_unknown_colour_rejected(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = await self._room(chat_client, cookies)
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "chartreuse"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_a_raw_hex_is_rejected(self, chat_client):
        """The palette is ours, not the caller's. A free-form value is exactly
        what the design constraint rules out, and the route is the only thing
        standing between the database and a hex the theme cannot render."""
        cookies = await _login(chat_client, "alice")
        created = await self._room(chat_client, cookies)
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "#ff0000"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_empty_string_clears_the_colour(self, chat_client):
        cookies = await _login(chat_client, "alice")
        created = await self._room(chat_client, cookies)
        await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "plum"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": ""}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["color"] is None

    async def test_a_rename_leaves_the_colour_alone(self, chat_client):
        """Key-absence contract, same as `model`: absent leaves it untouched."""
        cookies = await _login(chat_client, "alice")
        created = await self._room(chat_client, cookies)
        await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "sky"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.patch(
            f"/istota/api/chat/rooms/{created['id']}", json={"name": "renamed"},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.json()["color"] == "sky"

    async def test_the_colour_is_per_user_on_a_shared_room(self, client_and_config):
        """The reason it is not on the canonical registry. Two members of one
        room hold two handles, so one member's tint must not reach the other.

        Bob's handle is given a colour of its own first, and that is what makes
        the assertion mean anything: asserting it is still `None` after alice's
        PATCH proves nothing, since it was `None` before the request and would
        read the same with no guard at all.
        """
        from istota import db
        client, config = client_and_config
        alice = await _login(client, "alice")
        created = await self._room(client, alice, name="shared")
        with db.get_db(config.db_path) as conn:
            room = db.get_web_chat_room(conn, created["id"])
            db.add_room_member(conn, room.token, "bob")
            bob_handle = db.ensure_web_chat_handle(conn, "bob", room.token, "shared")
            db.update_web_chat_room(conn, bob_handle.id, color="sky")
        await client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"color": "rose"}, cookies=alice,
            headers={"origin": "https://example.com"},
        )
        with db.get_db(config.db_path) as conn:
            assert db.get_web_chat_room(conn, created["id"]).color == "rose"
            assert db.get_web_chat_room(conn, bob_handle.id).color == "sky"

    async def test_a_member_cannot_write_another_members_colour(
        self, client_and_config,
    ):
        """The guard the test above cannot reach. `room_id` is a handle id, and
        a shared room has one per member, so alice naming bob's id is the way
        the per-user boundary is actually attacked. `_chat_update_room`'s
        `room.user_id != username` is what refuses it, and it reads as 404
        rather than 403 so the endpoint is no id oracle."""
        from istota import db
        client, config = client_and_config
        alice = await _login(client, "alice")
        created = await self._room(client, alice, name="shared")
        with db.get_db(config.db_path) as conn:
            room = db.get_web_chat_room(conn, created["id"])
            db.add_room_member(conn, room.token, "bob")
            bob_handle = db.ensure_web_chat_handle(conn, "bob", room.token, "shared")
            db.update_web_chat_room(conn, bob_handle.id, color="sky")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{bob_handle.id}",
            json={"color": "rose"}, cookies=alice,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404
        with db.get_db(config.db_path) as conn:
            assert db.get_web_chat_room(conn, bob_handle.id).color == "sky"


@_needs_web_deps
class TestChatMessagesApi:
    async def _room(self, client, cookies):
        return (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"][0]

    async def test_send_creates_web_task(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "what's on my calendar?"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task_id"] is not None
        assert "stream_url" in body
        # The task is a source_type=web task on the room token.
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, body["task_id"])
        assert task.source_type == "web"
        # output_target="room" fans out by the room's live bindings (a web-only
        # room resolves to just the web stream, same as the old "web").
        assert task.output_target == "room"
        assert task.conversation_token == room["token"]

    async def test_a_turn_the_gate_declines_is_recorded_with_no_stream(
        self, chat_client, monkeypatch,
    ):
        from istota.rooms.speech_gate import GateDecision

        monkeypatch.setattr(
            "istota.transport.ingest.speech_gate.should_speak",
            lambda **_kw: GateDecision(False, "mode_mention"),
        )
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await self._send(
            chat_client, cookies, room["id"], text="talking to bob", client_msg_id="c1",
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "recorded"
        assert body["task_id"] is None
        assert "stream_url" not in body
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            row = c.execute(
                "SELECT task_id, body FROM messages WHERE id = ?", (body["message_id"],),
            ).fetchone()
            assert c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert (row["task_id"], row["body"]) == (None, "talking to bob")

        # A retry of that send replays the recorded turn rather than storing it twice.
        again = await self._send(
            chat_client, cookies, room["id"], text="talking to bob", client_msg_id="c1",
        )
        assert again.json() == body

    async def test_the_send_says_whether_it_named_the_bot(
        self, chat_client, monkeypatch,
    ):
        from istota.rooms.speech_gate import GateDecision

        seen: list[bool] = []

        def _spy(**kw):
            seen.append(kw["addressed_to_bot"])
            return GateDecision(True, "not_multi_human")

        monkeypatch.setattr("istota.transport.ingest.speech_gate.should_speak", _spy)
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        import istota.webui.app as mod
        bot = mod._config.bot_name
        await self._send(chat_client, cookies, room["id"], text=f"@{bot} hello")
        await self._send(chat_client, cookies, room["id"], text="hello bob")
        assert seen == [True, False]

    async def test_a_reply_to_the_bots_message_addresses_it(
        self, chat_client, monkeypatch,
    ):
        """ISSUE-653: citing one of the bot's own rows is a structural address;
        citing a person's row is not."""
        from istota.rooms.speech_gate import GateDecision

        seen: list[bool] = []

        def _spy(**kw):
            seen.append(kw["addressed_to_bot"])
            return GateDecision(True, "not_multi_human")

        monkeypatch.setattr("istota.transport.ingest.speech_gate.should_speak", _spy)
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            bot_row = db.add_message(c, room["token"], role="assistant",
                                     body="It closes at 6pm.", origin_surface="web")
            person_row = db.add_message(c, room["token"], role="user",
                                        body="five then?", origin_surface="web",
                                        author_user_id="bob")
        await self._send(chat_client, cookies, room["id"], text="Thanks!",
                         reply_to_msg_id=bot_row)
        await self._send(chat_client, cookies, room["id"], text="sounds good",
                         reply_to_msg_id=person_row)
        assert seen == [True, False]

    async def test_recorded_turns_count_toward_the_send_rate_limit(
        self, chat_client, monkeypatch,
    ):
        """The cap counted tasks, so a turn the gate declined was free."""
        from istota.rooms.speech_gate import GateDecision

        monkeypatch.setattr(
            "istota.transport.ingest.speech_gate.should_speak",
            lambda **_kw: GateDecision(False, "mode_mention"),
        )
        import istota.webui.app as mod
        monkeypatch.setattr(mod._config.web.chat, "rate_limit_messages", 2)
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        for n in range(2):
            ok = await self._send(chat_client, cookies, room["id"], text=f"chat {n}")
            assert ok.json()["status"] == "recorded"
        refused = await self._send(chat_client, cookies, room["id"], text="chat 3")
        assert refused.status_code == 429

    async def test_a_recorded_turn_is_mirrored_by_its_message_id(
        self, chat_client, monkeypatch,
    ):
        """No task means no scheduler repost behind the mirror, so the send
        itself is the only thing that can put the turn in a bound Talk room."""
        from unittest.mock import AsyncMock

        from istota.rooms.speech_gate import GateDecision

        monkeypatch.setattr(
            "istota.transport.ingest.speech_gate.should_speak",
            lambda **_kw: GateDecision(False, "mode_mention"),
        )
        import istota.webui.app as mod
        mirror = AsyncMock()
        monkeypatch.setattr(mod, "_mirror_web_turn_as_user", mirror)
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        body = (await self._send(
            chat_client, cookies, room["id"], text="talking to bob",
        )).json()
        mirror.assert_awaited_once()
        args, kwargs = mirror.call_args
        assert args[:4] == ("alice", room["token"], "talking to bob", None)
        assert kwargs["message_id"] == body["message_id"]

    async def _send(self, client, cookies, room_id: int, **payload):
        return await client.post(
            f"/istota/api/chat/rooms/{room_id}/messages",
            json=payload, cookies=cookies,
            headers={"origin": "https://example.com"},
        )

    async def test_repeat_client_msg_id_replays_the_first_task(self, chat_client):
        """A retry of a send we accepted but never got to report resolves to the
        turn it already created, rather than a second one."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        first = await self._send(
            chat_client, cookies, room["id"], text="hello", client_msg_id="k-1",
        )
        second = await self._send(
            chat_client, cookies, room["id"], text="hello", client_msg_id="k-1",
        )
        assert first.status_code == second.status_code == 200
        assert second.json()["task_id"] == first.json()["task_id"]

        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            rows = c.execute(
                "SELECT id FROM messages WHERE room_token = ? AND role = 'user'",
                (room["token"],),
            ).fetchall()
            tasks = c.execute(
                "SELECT id FROM tasks WHERE conversation_token = ?",
                (room["token"],),
            ).fetchall()
        assert len(rows) == 1
        assert len(tasks) == 1

    async def test_empty_client_msg_id_is_stored_as_null(self, chat_client):
        """An empty string is a valid unique key, so left as-is it would
        collapse a room's whole history onto its first send."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        first = await self._send(chat_client, cookies, room["id"], text="one", client_msg_id="")
        second = await self._send(chat_client, cookies, room["id"], text="two", client_msg_id="")
        assert first.json()["task_id"] != second.json()["task_id"]

        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            stored = [
                r["client_msg_id"] for r in c.execute(
                    "SELECT client_msg_id FROM messages WHERE room_token = ? "
                    "AND role = 'user'",
                    (room["token"],),
                ).fetchall()
            ]
        assert stored == [None, None]

    async def test_same_client_msg_id_in_two_rooms_is_two_messages(self, chat_client):
        """The key is scoped to a room, so it cannot claim another room's turn."""
        cookies = await _login(chat_client, "alice")
        first_room = await self._room(chat_client, cookies)
        other = (await chat_client.post(
            "/istota/api/chat/rooms", json={"name": "second"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()

        a = await self._send(chat_client, cookies, first_room["id"], text="hi", client_msg_id="k")
        b = await self._send(chat_client, cookies, other["id"], text="hi", client_msg_id="k")
        assert a.json()["task_id"] != b.json()["task_id"]

    async def test_another_members_key_does_not_swallow_the_message(self, chat_client):
        """Rooms are shared and the key is arbitrary client text, so a
        co-member reusing one must not have their message dropped — nor be
        handed a task they aren't authorized to read."""
        import istota.webui.app as mod
        from istota import db as _db

        alice = await _login(chat_client, "alice")
        room = await self._room(chat_client, alice)
        first = await self._send(chat_client, alice, room["id"], text="mine", client_msg_id="k")

        # Bob shares the room. He is not the sender of the stored turn.
        with db.get_db(mod._config.db_path) as c:
            _db.add_room_member(c, room["token"], "bob")
            _db.ensure_web_chat_handle(c, "bob", room["token"], "shared")
        bob = await _login(chat_client, "bob")
        bob_room = next(
            r for r in (await chat_client.get(
                "/istota/api/chat/rooms", cookies=bob,
            )).json()["rooms"] if r["token"] == room["token"]
        )
        second = await self._send(
            chat_client, bob, bob_room["id"], text="also mine", client_msg_id="k",
        )

        assert second.status_code == 200
        assert second.json()["task_id"] != first.json()["task_id"]
        # Bob's send lands as its own turn; it simply gives up the key rather
        # than colliding on the room-scoped unique index.
        with db.get_db(mod._config.db_path) as c:
            bodies = [
                r["body"] for r in c.execute(
                    "SELECT body FROM messages WHERE room_token = ? AND role = 'user' "
                    "ORDER BY id",
                    (room["token"],),
                ).fetchall()
            ]
        assert bodies == ["mine", "also mine"]

    async def test_over_long_client_msg_id_is_ignored_not_truncated(self, chat_client):
        """Truncating would change the identity, so two keys sharing a 64-char
        prefix would resolve to one another and the second message would be
        silently lost."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        a = await self._send(
            chat_client, cookies, room["id"], text="one", client_msg_id="x" * 70 + "A",
        )
        b = await self._send(
            chat_client, cookies, room["id"], text="two", client_msg_id="x" * 70 + "B",
        )
        assert a.json()["task_id"] != b.json()["task_id"]

        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            stored = [
                r["client_msg_id"] for r in c.execute(
                    "SELECT client_msg_id FROM messages WHERE room_token = ? "
                    "AND role = 'user' ORDER BY id",
                    (room["token"],),
                ).fetchall()
            ]
        assert stored == [None, None]

    async def test_send_without_a_client_msg_id_stores_none(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        await self._send(chat_client, cookies, room["id"], text="no key here")
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            row = c.execute(
                "SELECT client_msg_id FROM messages WHERE room_token = ? "
                "AND role = 'user'",
                (room["token"],),
            ).fetchone()
        assert row["client_msg_id"] is None

    async def test_empty_text_rejected(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "   "}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def _upload_path(self, username: str, filename: str) -> str:
        """A real file under the user's web-chat upload root, so the send's
        attachment validation accepts it."""
        import istota.webui.app as mod
        root = mod._chat_upload_roots(username)[0]
        root.mkdir(parents=True, exist_ok=True)
        path = root / filename
        path.write_bytes(b"\x00\x01")
        return str(path)

    async def test_voice_memo_only_send_is_accepted(self, chat_client):
        """A composer voice memo with nothing typed is the message — the send
        creates a task whose prompt describes the recording (the executor's
        pre-transcription later folds in the spoken words)."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        audio = await self._upload_path("alice", "voice-abc123.webm")
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "", "attachments": [audio]}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        task_id = resp.json()["task_id"]
        assert task_id is not None
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, task_id)
        assert task.attachments == [audio]
        assert task.prompt == "Voice message (see attached audio)."

    async def test_attachment_only_send_describes_the_files(self, chat_client):
        """A non-audio attachment sent with no text gets a descriptor naming
        it, so the stored turn isn't blank in history or LLM context."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        image = await self._upload_path("alice", "receipt-99.png")
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "", "attachments": [image]}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, resp.json()["task_id"])
        assert task.prompt == "(Sent without a message — see attached: receipt-99.png)"

    async def test_attachment_only_turn_round_trips_in_history(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        audio = await self._upload_path("alice", "voice-xyz.webm")
        await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "", "attachments": [audio]}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        user_msgs = [m for m in data["messages"] if m["role"] == "user"]
        assert user_msgs
        assert user_msgs[0]["text"] == "Voice message (see attached audio)."

    async def test_history_round_trip(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "hello there"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["messages"][0]["role"] == "user"
        assert data["messages"][0]["text"] == "hello there"
        assert data["active_task"] is not None  # task is pending

    async def test_delivered_notification_surfaces_in_history(self, chat_client):
        """A message posted to the `web` surface (alert / log) shows up in the
        room transcript as a system message with a stable notif_id and no
        task_id — the user sees it on the next room load."""
        from istota import db
        from istota.webui.app import _config
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        # Bot-delivered notifications now land in the canonical messages store
        # (role='system') — the same lane WebTransport.deliver writes.
        with db.get_db(_config.db_path) as conn:
            db.add_message(
                conn, room["token"], role="system", body="disk almost full",
                origin_surface="web", title="Alert",
            )
        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        sys_msgs = [m for m in data["messages"] if m["role"] == "system"]
        assert len(sys_msgs) == 1
        assert "disk almost full" in sys_msgs[0]["text"]
        assert "Alert" in sys_msgs[0]["text"]
        assert "notif_id" in sys_msgs[0]
        assert "task_id" not in sys_msgs[0]

    async def test_notification_answer_is_preserved_once_in_history(self, chat_client):
        import json
        import istota.webui.app as mod
        from istota.session.result import _compose_full_result

        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        answer = "The completed analysis supports the current plan. " * 12
        note = "The background lookup returned no usable data. " * 5
        trace = [
            {"type": "tool", "text": "Read inputs"},
            {"type": "text", "text": answer},
            {"type": "notification"},
            {"type": "text", "text": note},
        ]
        result = _compose_full_result(note, trace)
        with db.get_db(mod._config.db_path) as conn:
            tid = db.create_task(
                conn, prompt="analyze inputs", user_id="alice", source_type="web",
                conversation_token=room["token"], output_target="web",
            )
            db.update_task_status(
                conn, tid, "completed", result=result, execution_trace=json.dumps(trace),
            )
        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        assistant = next(m for m in data["messages"] if m["role"] == "assistant")
        expected = answer.strip() + "\n\n" + note.strip()
        assert assistant["text"] == expected
        assert assistant["segments"] == [
            {"kind": "tool", "text": "Read inputs"},
            {"kind": "text", "text": expected},
        ]

    async def test_completed_task_history_carries_trace_and_duration(self, chat_client):
        """A completed web task surfaces its tool trace and wall-clock duration
        in history, so the action strip and timing persist as an inspectable
        done state across reloads / room switches (ISSUE-122)."""
        import json

        import istota.webui.app as mod

        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        trace = json.dumps([
            {"type": "tool", "text": "Read config.toml"},
            {"type": "text", "text": "thinking"},
            {"type": "tool", "text": "Grep for foo"},
        ])
        with db.get_db(mod._config.db_path) as conn:
            tid = db.create_task(
                conn, prompt="do the thing", user_id="alice", source_type="web",
                conversation_token=room["token"], output_target="web",
            )
            db.update_task_status(
                conn, tid, "completed", result="done!",
                actions_taken=json.dumps(["Read config.toml", "Grep for foo"]),
                execution_trace=trace,
            )
            # Stamp a deterministic 7-second wall clock.
            conn.execute(
                "UPDATE tasks SET started_at = '2026-06-07 10:00:00', "
                "completed_at = '2026-06-07 10:00:07' WHERE id = ?",
                (tid,),
            )

        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        assistant = next(
            m for m in data["messages"]
            if m["role"] == "assistant" and m.get("task_id") == tid
        )
        assert assistant["text"] == "done!"
        assert "tools" not in assistant  # the segments below carry the steps
        assert assistant["duration_seconds"] == 7.0
        # Ordered, interleaved segments reconstruct the live layout: tool, the
        # mid-turn narration, tool, then the canonical answer as a trailing text.
        assert assistant["segments"] == [
            {"kind": "tool", "text": "Read config.toml"},
            {"kind": "text", "text": "thinking"},
            {"kind": "tool", "text": "Grep for foo"},
            {"kind": "text", "text": "done!"},
        ]

    async def test_completed_task_history_carries_model(self, chat_client):
        """A completed web task surfaces the model that produced it, so the
        chat-message meta shows it on reload (verification-added test)."""
        import istota.webui.app as mod

        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        with db.get_db(mod._config.db_path) as conn:
            tid = db.create_task(
                conn, prompt="hi", user_id="alice", source_type="web",
                conversation_token=room["token"], output_target="web",
            )
            db.update_task_status(conn, tid, "completed", result="hello")
            db.set_task_model_used(conn, tid, "claude-opus-4-8")

        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        assistant = next(
            m for m in data["messages"]
            if m["role"] == "assistant" and m.get("task_id") == tid
        )
        assert assistant["model"] == "claude-opus-4-8"

    async def test_history_completed_task_without_model_returns_null(self, chat_client):
        """A completed web task with no recorded model returns model=None, not
        an error or a missing key (verification-added test)."""
        import istota.webui.app as mod

        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        with db.get_db(mod._config.db_path) as conn:
            tid = db.create_task(
                conn, prompt="hi", user_id="alice", source_type="web",
                conversation_token=room["token"], output_target="web",
            )
            db.update_task_status(conn, tid, "completed", result="hello")

        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()
        assistant = next(
            m for m in data["messages"]
            if m["role"] == "assistant" and m.get("task_id") == tid
        )
        assert assistant["model"] is None

    async def test_history_multiple_in_flight_ordered(self, chat_client):
        """Several queued messages each surface a user msg + an in-flight
        assistant placeholder, and active_tasks lists them oldest-first so the
        client can resume one and queue the rest in order."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        task_ids = []
        for text in ("first", "second", "third"):
            r = await chat_client.post(
                f"/istota/api/chat/rooms/{room['id']}/messages",
                json={"text": text}, cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            task_ids.append(r.json()["task_id"])

        data = (await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()

        # Oldest-first, all three in-flight.
        assert [t["id"] for t in data["active_tasks"]] == task_ids
        assert data["active_task"]["id"] == task_ids[0]

        # Each task contributes a user message and an in-flight assistant slot,
        # interleaved in order.
        roles = [(m["role"], m["task_id"]) for m in data["messages"]]
        assert roles == [
            ("user", task_ids[0]), ("assistant", task_ids[0]),
            ("user", task_ids[1]), ("assistant", task_ids[1]),
            ("user", task_ids[2]), ("assistant", task_ids[2]),
        ]
        assistants = [m for m in data["messages"] if m["role"] == "assistant"]
        assert all(m["text"] == "" and m["status"] == "pending" for m in assistants)

    async def test_rate_limit_returns_429(self, chat_client):
        import istota.webui.app as mod
        mod._config.web.chat.rate_limit_messages = 2
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        for _ in range(2):
            ok = await chat_client.post(
                f"/istota/api/chat/rooms/{room['id']}/messages",
                json={"text": "hi"}, cookies=cookies,
                headers={"origin": "https://example.com"},
            )
            assert ok.status_code == 200
        blocked = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "hi"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert blocked.status_code == 429
        assert "Retry-After" in blocked.headers
        mod._config.web.chat.rate_limit_messages = 30

    async def test_send_to_archived_room_rejected(self, chat_client):
        """An archived room must not accept new messages — it's hidden from the
        UI and shouldn't keep spawning tasks / churning its channel memory."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        await chat_client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"archived": True}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "anyone there?"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 409

    async def test_command_runs_inline_no_task(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "!help"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task_id"] is None
        assert "inline_result" in body
        assert "!help" in body["inline_result"]
        # A non-structured command carries no command_data payload.
        assert body.get("command_data") is None

    async def test_search_command_returns_structured_data(self, chat_client):
        """!search on the web surface forwards a structured `command_data`
        payload alongside the plain-text fallback."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "!search nonexistenttermxyz"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task_id"] is None
        assert body.get("command_data") is not None
        assert body["command_data"]["kind"] == "search_results"

    async def test_model_prefix_creates_task_with_override(self, chat_client):
        """`!model <alias> <prompt>` must create a real task carrying the model
        override — it's a prefix, not a command (this was broken before)."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "!model opus summarize my day"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task_id"] is not None
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, body["task_id"])
        assert task.model  # canonical Opus id
        assert task.prompt == "summarize my day"  # prefix stripped

    async def test_model_prefix_unknown_alias_returns_usage_inline(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "!model bogus do something"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["task_id"] is None
        assert "Aliases" in body["inline_result"]

    async def test_send_attaches_uploaded_file_to_task(self, chat_client):
        """An uploaded attachment's path must land on the task's attachments
        column so the brain actually sees the file."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("note.txt", b"hello world", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        path = up.json()["path"]
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "summarize this", "attachments": [path]},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, resp.json()["task_id"])
        assert task.attachments == [path]

    async def test_send_drops_foreign_attachment_path(self, chat_client):
        """A path outside the user's web-chat upload root is rejected — a client
        can't get the brain to read arbitrary host paths."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        resp = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "read this", "attachments": ["/etc/passwd"]},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400


@_needs_web_deps
class TestChatAttachmentPersistence:
    """An attachment chip must survive leaving the room and coming back.

    The chip is rendered from the *history payload*, so the display names have
    to be persisted on the canonical `messages` row — the composer's in-memory
    names are gone the moment the transcript is rebuilt, and `tasks` (the only
    place the paths lived) is GC'd by retention.
    """

    async def _room(self, client, cookies):
        return (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"][0]

    async def _upload_path(self, username: str, filename: str) -> str:
        import istota.webui.app as mod
        root = mod._chat_upload_roots(username)[0]
        root.mkdir(parents=True, exist_ok=True)
        path = root / filename
        path.write_bytes(b"\x00\x01")
        return str(path)

    async def _send(self, client, cookies, room, payload):
        return await client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json=payload, cookies=cookies,
            headers={"origin": "https://example.com"},
        )

    async def _history(self, client, cookies, room):
        return (await client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()["messages"]

    async def test_history_carries_the_client_supplied_display_names(self, chat_client):
        """The stored file is `note-a1b2c3d4.txt`; the chip must still read
        `note.txt`, so the client's display names are what get persisted."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("note.txt", b"hello world", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        path = up.json()["path"]
        resp = await self._send(chat_client, cookies, room, {
            "text": "summarize this",
            "attachments": [path],
            "attachment_names": ["note.txt"],
        })
        assert resp.status_code == 200
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs and user_msgs[0]["attachments"] == ["note.txt"]

    async def test_names_fall_back_to_the_stored_basename(self, chat_client):
        """A surface that supplies no display names (Talk, or an older web
        client) still gets a chip — derived from the path."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        path = await self._upload_path("alice", "receipt-99.png")
        await self._send(chat_client, cookies, room, {
            "text": "look", "attachments": [path],
        })
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs and user_msgs[0]["attachments"] == ["receipt-99.png"]

    async def test_mismatched_name_count_falls_back_to_basenames(self, chat_client):
        """Names are display-only and positional; a client that sends the wrong
        number of them can't shift a label onto the wrong file."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        one = await self._upload_path("alice", "a-1.png")
        two = await self._upload_path("alice", "b-2.png")
        await self._send(chat_client, cookies, room, {
            "text": "two files", "attachments": [one, two],
            "attachment_names": ["only-one.png"],
        })
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachments"] == ["a-1.png", "b-2.png"]

    async def test_chip_survives_task_retention_cleanup(self, chat_client):
        """`cleanup_old_tasks` deletes the `tasks` row that holds the paths, so
        a names-on-`tasks` fix would lose the chip after a few days."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        path = await self._upload_path("alice", "invoice-7.pdf")
        resp = await self._send(chat_client, cookies, room, {
            "text": "file this", "attachments": [path],
            "attachment_names": ["invoice.pdf"],
        })
        task_id = resp.json()["task_id"]
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            c.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs and user_msgs[0]["attachments"] == ["invoice.pdf"]

    async def test_turn_without_attachments_omits_the_field(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        await self._send(chat_client, cookies, room, {"text": "just text"})
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs and not user_msgs[0].get("attachments")

    async def test_aggregate_view_carries_attachments(self, chat_client):
        """The cross-room stream/aggregate rows go through the same client
        builder, so they must carry the same field."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        path = await self._upload_path("alice", "shot-3.png")
        await self._send(chat_client, cookies, room, {
            "text": "see this", "attachments": [path],
            "attachment_names": ["shot.png"],
        })
        data = (await chat_client.get(
            "/istota/api/chat/messages?view=all", cookies=cookies,
        )).json()
        user_msgs = [m for m in data["messages"] if m["role"] == "user"]
        assert user_msgs and user_msgs[0]["attachments"] == ["shot.png"]


@_needs_web_deps
class TestChatAttachmentLinks:
    """An attachment chip should open the file it names.

    The link is the session-scoped `/chat/files` endpoint — the user opening a
    file they already own — never a minted Nextcloud share, which would turn a
    private file public to solve a display problem. A file the endpoint can't
    serve (another user's, or one outside the workspace) carries no path, and
    the chip stays inert rather than becoming a dead link.
    """

    async def _room(self, client, cookies):
        return (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"][0]

    async def _send(self, client, cookies, room, payload):
        return await client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json=payload, cookies=cookies,
            headers={"origin": "https://example.com"},
        )

    async def _history(self, client, cookies, room):
        return (await client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )).json()["messages"]

    async def _upload(self, client, cookies, filename, body=b"hello world"):
        return (await client.post(
            "/istota/api/chat/attachments",
            files={"file": (filename, body, "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )).json()

    async def test_upload_returns_the_workspace_path(self, chat_client):
        """The composer needs it to link the chip it renders optimistically —
        the host path it already gets back is not what `/chat/files` takes."""
        cookies = await _login(chat_client, "alice")
        up = await self._upload(chat_client, cookies, "note.txt")
        assert up["workspace_path"].startswith("/Users/alice/inbox/web-chat/")
        assert up["workspace_path"].endswith(".txt")

    async def test_history_carries_the_link_path(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await self._upload(chat_client, cookies, "note.txt")
        await self._send(chat_client, cookies, room, {
            "text": "read this", "attachments": [up["path"]],
            "attachment_names": ["note.txt"],
        })
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachments"] == ["note.txt"]
        assert user_msgs[0]["attachment_paths"] == [up["workspace_path"]]

    async def test_the_link_path_actually_downloads(self, chat_client):
        """End to end: what history hands the chip is what `/chat/files` takes."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await self._upload(chat_client, cookies, "note.txt", b"file bytes")
        await self._send(chat_client, cookies, room, {
            "text": "read this", "attachments": [up["path"]],
            "attachment_names": ["note.txt"],
        })
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": user_msgs[0]["attachment_paths"][0]}, cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.content == b"file bytes"

    async def test_link_survives_task_retention_cleanup(self, chat_client):
        """The paths live only on the `tasks` row retention deletes, so the
        link has to be persisted beside the display names or it rots."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await self._upload(chat_client, cookies, "invoice.pdf")
        resp = await self._send(chat_client, cookies, room, {
            "text": "file this", "attachments": [up["path"]],
            "attachment_names": ["invoice.pdf"],
        })
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            c.execute("DELETE FROM tasks WHERE id = ?", (resp.json()["task_id"],))
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachment_paths"] == [up["workspace_path"]]

    async def test_attachment_outside_the_workspace_has_no_link(self, chat_client):
        """The temp-dir upload root (a mountless deployment's fallback) is not
        under `/Users/<uid>/`, so the endpoint can't serve it."""
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        import istota.webui.app as mod
        root = mod._chat_upload_roots("alice")[1]
        root.mkdir(parents=True, exist_ok=True)
        (root / "stray.png").write_bytes(b"\x00")
        await self._send(chat_client, cookies, room, {
            "text": "look", "attachments": [str(root / "stray.png")],
        })
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachments"] == ["stray.png"]
        assert user_msgs[0].get("attachment_paths") is None

    async def test_turn_without_attachments_omits_the_field(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        await self._send(chat_client, cookies, room, {"text": "just text"})
        user_msgs = [m for m in await self._history(chat_client, cookies, room)
                     if m["role"] == "user"]
        assert user_msgs and "attachment_paths" not in user_msgs[0]

    async def test_aggregate_view_carries_the_link_path(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._room(chat_client, cookies)
        up = await self._upload(chat_client, cookies, "shot.png")
        await self._send(chat_client, cookies, room, {
            "text": "see this", "attachments": [up["path"]],
            "attachment_names": ["shot.png"],
        })
        data = (await chat_client.get(
            "/istota/api/chat/messages?view=all", cookies=cookies,
        )).json()
        user_msgs = [m for m in data["messages"] if m["role"] == "user"]
        assert user_msgs[0]["attachment_paths"] == [up["workspace_path"]]

    async def _shared_room(
        self, client, *, group: str | None = None, members=("alice", "bob"),
        group_members=("alice", "bob"),
    ):
        """Alice's general room with ``members`` in it, linked to ``group`` if given."""
        import istota.webui.app as mod
        alice = await _login(client, "alice")
        room = await self._room(client, alice)
        with db.get_db(mod._config.db_path) as c:
            for member in members:
                if member != "alice":
                    db.add_room_member(c, room["token"], member)
                    db.ensure_web_chat_handle(c, member, room["token"], "general")
            if group is not None:
                db.create_group(c, group, kind="group", display_name="Family", created_by="alice")
                for member in group_members:
                    db.add_group_member(c, group, member, added_by="alice")
                db.set_room_group(c, room["token"], group)
        return alice, room

    async def _member_view(self, client, user, token):
        # The client keeps the session it last saw; a viewer gets theirs alone.
        client.cookies.clear()
        cookies = await _login(client, user)
        me = (await client.get("/istota/api/chat/config", cookies=cookies)).json()
        assert me["user_id"] == user
        room = next(
            r for r in (await client.get(
                "/istota/api/chat/rooms", cookies=cookies,
            )).json()["rooms"] if r["token"] == token
        )
        return cookies, room

    async def test_shared_room_upload_opens_for_every_member(self, chat_client):
        """A file sent into a room more than one person reads goes to the room's
        folder, which `/chat/files` serves to each of them, so bob's chip opens
        the same bytes alice's does."""
        alice, room = await self._shared_room(chat_client)
        up = await self._upload(chat_client, alice, "vet.pdf", b"pdf bytes")
        sent = await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
            "attachment_names": ["vet.pdf"],
        })
        # The sender's optimistic chip named the inbox copy; the ack hands it
        # the moved one.
        assert sent.json()["attachment_paths"][0].startswith(
            f"/Channels/{room['token']}/attachments/",
        )
        bob, bob_room = await self._member_view(chat_client, "bob", room["token"])
        for cookies, view in ((alice, room), (bob, bob_room)):
            user_msgs = [m for m in await self._history(chat_client, cookies, view)
                         if m["role"] == "user"]
            path = user_msgs[0]["attachment_paths"][0]
            assert path.startswith(f"/Channels/{room['token']}/attachments/")
            resp = await chat_client.get(
                "/istota/api/chat/files", params={"path": path}, cookies=cookies,
            )
            assert resp.status_code == 200
            assert resp.content == b"pdf bytes"

    async def test_shared_room_upload_leaves_the_senders_inbox(self, chat_client):
        """Moved, not copied, and the task carries the moved path, so any
        member's later turn in the room can read it too."""
        import istota.webui.app as mod
        alice, room = await self._shared_room(chat_client)
        up = await self._upload(chat_client, alice, "vet.pdf")
        resp = await self._send(chat_client, alice, room, {
            "text": "@Istota for the vet", "attachments": [up["path"]],
        })
        assert not Path(up["path"]).exists()
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, resp.json()["task_id"])
        moved = Path(task.attachments[0])
        assert moved.read_bytes() == b"hello world"
        assert moved.parent.parent == mod._config.workspace_path / "Channels" / room["token"] / "attachments"

    async def test_group_room_upload_goes_to_the_group_folder(self, chat_client):
        alice, room = await self._shared_room(chat_client, group="family")
        up = await self._upload(chat_client, alice, "vet.pdf", b"pdf bytes")
        await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
            "attachment_names": ["vet.pdf"],
        })
        bob, bob_room = await self._member_view(chat_client, "bob", room["token"])
        user_msgs = [m for m in await self._history(chat_client, bob, bob_room)
                     if m["role"] == "user"]
        path = user_msgs[0]["attachment_paths"][0]
        assert path.startswith("/Groups/family/attachments/")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": path}, cookies=bob,
        )
        assert resp.status_code == 200
        assert resp.content == b"pdf bytes"

    async def test_linked_room_with_a_non_member_uses_the_room_folder(self, chat_client):
        """Carol reads the room but is not in the group, so the group folder
        would be a file she could not open, and no task in the room binds it."""
        alice, room = await self._shared_room(
            chat_client, group="family", members=("alice", "bob", "carol"),
        )
        up = await self._upload(chat_client, alice, "vet.pdf")
        await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
        })
        user_msgs = [m for m in await self._history(chat_client, alice, room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachment_paths"][0].startswith(f"/Channels/{room['token']}/")

    async def test_a_group_wider_than_the_room_gets_the_room_folder(self, chat_client):
        """Bob is in the linked group but not in the room. The group folder is
        his to open, so a file sent to the room must not land there."""
        alice, room = await self._shared_room(
            chat_client, group="family", members=("alice", "carol"),
            group_members=("alice", "bob", "carol"),
        )
        up = await self._upload(chat_client, alice, "vet.pdf")
        sent = await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
        })
        path = sent.json()["attachment_paths"][0]
        assert path.startswith(f"/Channels/{room['token']}/attachments/")
        chat_client.cookies.clear()
        bob = await _login(chat_client, "bob")
        assert (await chat_client.get(
            "/istota/api/chat/config", cookies=bob,
        )).json()["user_id"] == "bob"
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": path}, cookies=bob,
        )
        assert resp.status_code == 403

    async def test_a_refused_send_leaves_the_file_in_the_inbox(self, chat_client):
        """A send refused before any turn is stored shares nothing: here the
        reply target is gone, so the 404 hands the message back to the
        composer, and its chip still names the inbox copy."""
        alice, room = await self._shared_room(chat_client)
        up = await self._upload(chat_client, alice, "vet.pdf")
        resp = await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
            "reply_to_msg_id": 999999,
        })
        assert resp.status_code == 404
        assert Path(up["path"]).exists()
        import istota.webui.app as mod
        shared = mod._config.workspace_path / "Channels" / room["token"] / "attachments"
        assert not shared.exists() or not any(shared.rglob("*.pdf"))

    async def test_a_replay_does_not_move_the_file_its_turn_holds(self, chat_client):
        """Accepted while alice read the room alone, so the turn holds the
        inbox path. Bob joins, and the client retries under the same key: the
        replay answers with that turn, and the file stays where it points."""
        import istota.webui.app as mod
        alice = await _login(chat_client, "alice")
        room = await self._room(chat_client, alice)
        up = await self._upload(chat_client, alice, "vet.pdf")
        body = {"text": "for the vet", "attachments": [up["path"]], "client_msg_id": "key-1"}
        first = await self._send(chat_client, alice, room, body)
        with db.get_db(mod._config.db_path) as c:
            db.add_room_member(c, room["token"], "bob")
            db.ensure_web_chat_handle(c, "bob", room["token"], "general")
        again = await self._send(chat_client, alice, room, body)
        assert again.json()["task_id"] == first.json()["task_id"]
        assert "attachment_paths" not in again.json()
        with db.get_db(mod._config.db_path) as c:
            task = db.get_task(c, first.json()["task_id"])
        assert Path(task.attachments[0]).exists()

    async def test_a_link_planted_in_the_room_folder_is_not_followed(self, chat_client, tmp_path):
        """Every task in the room can write `Channels/<token>`, so one could
        leave `attachments` as a link elsewhere. The move refuses it and the
        upload stays where it was."""
        import istota.webui.app as mod
        alice, room = await self._shared_room(chat_client)
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        channel = mod._config.workspace_path / "Channels" / room["token"]
        channel.mkdir(parents=True, exist_ok=True)
        (channel / "attachments").symlink_to(elsewhere)
        up = await self._upload(chat_client, alice, "vet.pdf")
        sent = await self._send(chat_client, alice, room, {
            "text": "for the vet", "attachments": [up["path"]],
        })
        assert sent.status_code == 200
        assert Path(up["path"]).exists()
        assert list(elsewhere.iterdir()) == []
        assert "attachment_paths" not in sent.json()

    async def test_resend_after_the_move_finds_the_moved_file(self, chat_client):
        """A retry carries the inbox path the client still holds; the file is
        in the room folder by then, and the turn must point there, not at a
        name that no longer exists."""
        alice, room = await self._shared_room(chat_client)
        up = await self._upload(chat_client, alice, "vet.pdf")
        first = await self._send(chat_client, alice, room, {
            "text": "one", "attachments": [up["path"]],
        })
        assert first.status_code == 200
        await self._send(chat_client, alice, room, {
            "text": "two", "attachments": [up["path"]],
        })
        user_msgs = [m for m in await self._history(chat_client, alice, room)
                     if m["role"] == "user"]
        paths = {m["attachment_paths"][0] for m in user_msgs}
        assert len(paths) == 1
        assert next(iter(paths)).startswith(f"/Channels/{room['token']}/attachments/")

    async def test_a_co_members_attachment_is_not_linked(self, chat_client):
        """Sent while alice was the room's only reader, the file stayed in her
        inbox. Bob, added later, may see the chip, but `/chat/files` would
        refuse him that path, so it must not be offered as a link to him."""
        import istota.webui.app as mod
        alice = await _login(chat_client, "alice")
        room = await self._room(chat_client, alice)
        up = await self._upload(chat_client, alice, "note.txt")
        await self._send(chat_client, alice, room, {
            "text": "shared", "attachments": [up["path"]],
            "attachment_names": ["note.txt"],
        })
        with db.get_db(mod._config.db_path) as c:
            db.add_room_member(c, room["token"], "bob")
            db.ensure_web_chat_handle(c, "bob", room["token"], "general")
        bob = await _login(chat_client, "bob")
        bob_room = next(
            r for r in (await chat_client.get(
                "/istota/api/chat/rooms", cookies=bob,
            )).json()["rooms"] if r["token"] == room["token"]
        )
        user_msgs = [m for m in await self._history(chat_client, bob, bob_room)
                     if m["role"] == "user"]
        assert user_msgs[0]["attachments"] == ["note.txt"]
        assert user_msgs[0].get("attachment_paths") is None


@_needs_web_deps
class TestChatDeleteApi:
    async def _create_room(self, client, cookies, name):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": name}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()

    async def test_delete_room_ok(self, chat_client):
        cookies = await _login(chat_client, "alice")
        # Establish the default `general` room so deleting `scratch` leaves a
        # room behind (deleting the only room just gets it auto-recreated).
        await chat_client.get("/istota/api/chat/rooms", cookies=cookies)
        room = await self._create_room(chat_client, cookies, "scratch")
        resp = await chat_client.delete(
            f"/istota/api/chat/rooms/{room['id']}", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        rooms = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"]
        assert room["id"] not in [r["id"] for r in rooms]

    async def test_delete_room_with_active_task_409(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"][0]
        # Sending a message creates a pending (non-terminal) task.
        await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "do a thing"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        resp = await chat_client.delete(
            f"/istota/api/chat/rooms/{room['id']}", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 409
        assert "progress" in resp.json()["error"]

    async def test_cannot_delete_other_users_room(self, chat_client):
        alice = await _login(chat_client, "alice")
        room = await self._create_room(chat_client, alice, "secret")
        bob = await _login(chat_client, "bob")
        resp = await chat_client.delete(
            f"/istota/api/chat/rooms/{room['id']}", cookies=bob,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404

    async def test_delete_unknown_room_404(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.delete(
            "/istota/api/chat/rooms/99999", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 404

    async def test_delete_requires_csrf(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._create_room(chat_client, cookies, "scratch")
        resp = await chat_client.delete(
            f"/istota/api/chat/rooms/{room['id']}", cookies=cookies,
        )
        assert resp.status_code == 403


@_needs_web_deps
class TestChatTaskActions:
    async def _seed_task(self, username, status="running"):
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            room = db.ensure_default_web_chat_room(c, username)
            tid = db.create_task(
                c, prompt="do a thing", user_id=username, source_type="web",
                conversation_token=room.token, output_target="web",
            )
            db.update_task_status(c, tid, status)
        return tid

    async def _seed_parked_pass(self, tid):
        """The event log a task parked at `pending_confirmation` leaves behind.

        Mirrors what `scheduler` emits on that path: the work, then the question
        and the terminal frame (`:2441`, `:2452`).
        """
        import istota.webui.app as mod
        kinds = ("task_started", "tool_start", "tool_end", "confirmation", "done")
        with db.get_db(mod._config.db_path) as c:
            for seq, kind in enumerate(kinds, start=1):
                c.execute(
                    "INSERT INTO task_events (task_id, seq, kind, payload)"
                    " VALUES (?,?,?,'{}')",
                    (tid, seq, kind),
                )

    async def test_confirm_preserves_the_parked_attempts_work(self, chat_client):
        """Confirming keeps what the agent did before it asked (ISSUE-235).

        For a task parked at `pending_confirmation` these rows are the only
        durable record of that first pass: the park path writes no
        `execution_trace` (only the completion path does), and the re-run
        overwrites that column with its own. The whole log used to be deleted
        here, which lost the pre-permission tools everywhere at once.
        """
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="pending_confirmation")
        await self._seed_parked_pass(tid)
        import istota.webui.app as mod
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/confirm", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        with db.get_db(mod._config.db_path) as c:
            assert db.get_task(c, tid).status == "pending"
            kinds = [e["kind"] for e in db.get_task_events(c, tid)]
        assert kinds == ["task_started", "tool_start", "tool_end", "confirmed"]

    async def test_confirm_drops_the_frames_that_would_end_a_replay(
        self, chat_client,
    ):
        """The parked attempt's `done` must not survive, nor a live question.

        A client streams a confirmed task from seq 0 after a reload — the
        confirm path then passes no `since_seq`, and neither does a reload that
        picks the task back up — so a surviving `done` closes the stream in
        `chat_task_stream` before any of the re-run reaches the client, and a
        surviving `confirmation` puts the answered card back with nothing to
        clear it. The question replays as `confirmed` instead (ISSUE-592).
        """
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="pending_confirmation")
        await self._seed_parked_pass(tid)
        import istota.webui.app as mod
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/confirm", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        # What a replaying client would be served, straight off the stream's
        # own loader rather than a hand-built query.
        replayed = mod._load_task_events(tid, 0, "alice")
        assert [e["kind"] for e in replayed] == [
            "task_started", "tool_start", "tool_end", "confirmed",
        ]

    async def test_confirmed_rerun_appends_above_kept_events(self, chat_client):
        """The re-run resumes the seq counter rather than colliding with it.

        This is the claim the removed `delete_task_events` call rested on, so it
        gets pinned: `EventWriter._resume_seq` seeds from
        `get_max_task_event_seq`, so UNIQUE(task_id, seq) holds with the prior
        attempt's rows still in place. Restore the delete and the re-run starts
        at 1 again.
        """
        from istota.events import EventWriter
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="pending_confirmation")
        await self._seed_parked_pass(tid)
        import istota.webui.app as mod
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/confirm", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        # What the confirmed re-run does: a fresh writer over the same task.
        # `_resume_seq` reads MAX(seq). `confirmed` keeps 4 and the pruned
        # `done` frees 5, so the re-run takes 5 — only safe because `done` is
        # really gone from the unique index. A client that saw the question at
        # 4 resumes past it without missing the re-run's first event.
        writer = EventWriter(tid, mod._config.db_path)
        assert writer.emit("task_started").seq == 5
        with db.get_db(mod._config.db_path) as c:
            assert [e["seq"] for e in db.get_task_events(c, tid)] == [1, 2, 3, 4, 5]

    async def test_cancel_pending_confirmation_cancels(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="pending_confirmation")
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/cancel", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            assert db.get_task(c, tid).status == "cancelled"

    async def test_the_snapshot_ends_at_done_as_the_stream_does(self, chat_client):
        """#1539: the stopped attempt's late retry notice is stored after `done`."""
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="cancelled")
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            for kind in ("task_started", "cancelled", "done", "progress_text"):
                db.append_task_event(c, tid, kind)
        resp = await chat_client.get(
            f"/istota/api/chat/tasks/{tid}/events", cookies=cookies)
        assert [e["kind"] for e in resp.json()["events"]] == [
            "task_started", "cancelled", "done"]

    async def test_cancel_during_the_retry_wait_ends_the_task(self, chat_client):
        """ISSUE-1485: the flag alone left the notice up and the retry scheduled."""
        import istota.webui.app as mod
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="running")
        with db.get_db(mod._config.db_path) as c:
            db.set_task_pending_retry(c, tid, "model error", 4)
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/cancel", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"status": "cancelled"}
        with db.get_db(mod._config.db_path) as c:
            assert db.get_task(c, tid).status == "cancelled"
        assert [e["kind"] for e in mod._load_task_events(tid, 0, "alice")] == ["cancelled", "done"]

    async def test_cancel_running_sets_flag(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="running")
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/cancel", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            flag = c.execute(
                "SELECT cancel_requested FROM tasks WHERE id = ?", (tid,)
            ).fetchone()[0]
            assert flag == 1

    async def test_cannot_confirm_other_users_task(self, chat_client):
        await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="pending_confirmation")
        cookies = await _login(chat_client, "bob")
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/confirm", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 403

    async def test_confirm_on_running_task_is_a_noop(self, chat_client):
        """Confirming a task that is NOT pending_confirmation approves nothing.

        `db.confirm_task` does not check the status itself, so the gate in
        `_chat_confirm_task` is the whole of it: without it a duplicate click on
        a task already re-running flips a live row back to `pending`.
        """
        cookies = await _login(chat_client, "alice")
        tid = await self._seed_task("alice", status="running")
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            c.execute(
                "INSERT INTO task_events (task_id, seq, kind, payload) VALUES (?,1,'tool_start','{}')",
                (tid,),
            )
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/confirm", cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        with db.get_db(mod._config.db_path) as c:
            # Status untouched, and none of `approve`'s side effects ran.
            assert db.get_task(c, tid).status == "running"
            approvals = c.execute(
                "SELECT COUNT(*) FROM task_logs WHERE task_id = ?"
                " AND message = 'User confirmed task'",
                (tid,),
            ).fetchone()[0]
            assert approvals == 0
            assert len(db.get_task_events(c, tid)) == 1


@_needs_web_deps
class TestChatTaskRetry:
    """ISSUE-631: `POST /chat/tasks/{id}/retry`, the web chat's Retry button."""

    def _seed(self, username, status="failed", trace=None, source_type="web"):
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            room = db.ensure_default_web_chat_room(c, username)
            tid = db.create_task(
                c, prompt="do a thing", user_id=username, source_type=source_type,
                conversation_token=room.token, output_target="web",
            )
            db.update_task_status(c, tid, status, error="boom")
            # Retries spent: an exhausted task is still retryable.
            c.execute("UPDATE tasks SET attempt_count = 2 WHERE id = ?", (tid,))
            if trace is not None:
                c.execute(
                    "UPDATE tasks SET execution_trace = ? WHERE id = ?",
                    (json.dumps(trace), tid),
                )
        return tid, room.token

    async def _post(self, client, cookies, tid, body=None):
        return await client.post(
            f"/istota/api/chat/tasks/{tid}/retry", cookies=cookies,
            headers={"origin": "https://example.com"},
            **({"json": body} if body is not None else {}),
        )

    async def test_retry_creates_a_linked_task_and_records_the_turn(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid, token = self._seed("alice")
        resp = await self._post(chat_client, cookies, tid, {"mode": "retry"})
        assert resp.status_code == 200, resp.text
        new_id = resp.json()["task_id"]
        assert resp.json()["retried_task_id"] == tid
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            new = db.get_task(c, new_id)
            old = db.get_task(c, tid)
            rows = c.execute(
                "SELECT role, body, task_id FROM messages WHERE room_token = ?",
                (token,),
            ).fetchall()
        assert new.parent_task_id == tid
        assert new.prompt == "do a thing"
        assert new.status == "pending"
        assert old.status == "failed"
        # The clean prompt as a user turn, and no `!retry` command row.
        assert [(r["role"], r["body"], r["task_id"]) for r in rows] == [
            ("user", "do a thing", new_id),
        ]

    async def test_no_body_means_retry(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed("alice", status="cancelled")
        resp = await self._post(chat_client, cookies, tid)
        assert resp.status_code == 200, resp.text

    async def test_resume_injects_the_trace(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed(
            "alice", trace=[{"type": "tool", "text": "Ran ls", "raw": "ls -la"}],
        )
        resp = await self._post(chat_client, cookies, tid, {"mode": "resume"})
        assert resp.status_code == 200, resp.text
        import istota.webui.app as mod
        with db.get_db(mod._config.db_path) as c:
            new = db.get_task(c, resp.json()["task_id"])
        assert "ran: ls -la" in new.prompt
        assert new.prompt.endswith("do a thing")

    @pytest.mark.parametrize("status", ["completed", "running", "pending_confirmation"])
    async def test_refusals_are_409(self, chat_client, status):
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed("alice", status=status)
        resp = await self._post(chat_client, cookies, tid)
        assert resp.status_code == 409
        assert f"Task #{tid}" in resp.json()["error"]

    async def test_another_users_task_is_refused(self, chat_client):
        import istota.webui.app as mod
        mod._config.admin_users = {"bob"}
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed("bob")
        resp = await self._post(chat_client, cookies, tid)
        assert resp.status_code == 403

    async def test_bad_mode_is_400(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed("alice")
        resp = await self._post(chat_client, cookies, tid, {"mode": "regenerate"})
        assert resp.status_code == 400

    async def test_requires_csrf(self, chat_client):
        cookies = await _login(chat_client, "alice")
        tid, _ = self._seed("alice")
        resp = await chat_client.post(
            f"/istota/api/chat/tasks/{tid}/retry", cookies=cookies,
        )
        assert resp.status_code == 403

    async def test_a_failed_job_runs_now(self, chat_client):
        """The same endpoint is the bell's Run-now action (ISSUE-632)."""
        import istota.webui.app as mod
        cookies = await _login(chat_client, "alice")
        with db.get_db(mod._config.db_path) as c:
            job_id = c.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, "
                "prompt, enabled) VALUES ('alice', 'digest', '0 7 * * *', "
                "'Write the digest', 1)",
            ).lastrowid
            tid = db.create_task(
                c, prompt="Write the digest", user_id="alice",
                source_type="scheduled", scheduled_job_id=job_id,
            )
            db.update_task_status(c, tid, "failed")
            c.execute(
                "UPDATE tasks SET created_at = datetime('now', '-1 hour') "
                "WHERE id = ?", (tid,),
            )
        resp = await self._post(chat_client, cookies, tid)
        assert resp.status_code == 200, resp.text
        assert resp.json()["run_now"] is True
        with db.get_db(mod._config.db_path) as c:
            new = db.get_task(c, resp.json()["task_id"])
        assert new.scheduled_job_id == job_id
        assert new.source_type == "scheduled"


@_needs_web_deps
class TestChatAttachments:
    async def test_workspace_writes_reject_cross_origin_requests(self, chat_client):
        cookies = await _login(chat_client, "alice")
        for headers in [{}, {"origin": "https://other.example.com"}]:
            response = await chat_client.post(
                "/istota/api/workspace/upload", files={"file": ("note.txt", b"x")},
                cookies=cookies, headers=headers,
            )
            assert response.status_code == 403
            response = await chat_client.post(
                "/istota/api/workspace/folders", json={"place": "home", "path": "", "name": "Notes"},
                cookies=cookies, headers=headers,
            )
            assert response.status_code == 403

    @pytest.mark.parametrize("component", ["inbox", "web-chat", "day", "temp"])
    @pytest.mark.parametrize("operation", ["upload", "send"])
    async def test_symlinked_upload_directories_are_refused(
        self, chat_client, tmp_path, component, operation,
    ):
        from datetime import date
        import istota.webui.app as mod

        cookies = await _login(chat_client, "alice")
        if component == "temp":
            mod._config.workspace_path = None
            mod._config.temp_dir = tmp_path / "temp"
            root = mod._config.temp_dir / "alice" / "web-chat-uploads"
            link = root
        else:
            inbox = mod._config.workspace_path / "Users" / "alice" / "inbox"
            root = inbox / "web-chat"
            link = {"inbox": inbox, "web-chat": root, "day": root / date.today().isoformat()}[component]
        link.parent.mkdir(parents=True, exist_ok=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        link.symlink_to(outside, target_is_directory=True)

        if operation == "upload":
            resp = await chat_client.post(
                "/istota/api/chat/attachments",
                files={"file": ("private.txt", b"private upload", "text/plain")},
                cookies=cookies, headers={"origin": "https://example.com"},
            )
            assert list(outside.rglob("*")) == []
        else:
            path = root / date.today().isoformat() / "existing.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("redirected attachment")
            room = (await chat_client.get(
                "/istota/api/chat/rooms", cookies=cookies,
            )).json()["rooms"][0]
            resp = await chat_client.post(
                f"/istota/api/chat/rooms/{room['id']}/messages",
                json={"text": "read this", "attachments": [str(path)]},
                cookies=cookies, headers={"origin": "https://example.com"},
            )
            with db.get_db(mod._config.db_path) as conn:
                assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
        assert resp.status_code == 400

    @pytest.mark.parametrize("workspace", [True, False])
    async def test_upload_then_send_with_a_configured_root_symlink(
        self, chat_client, tmp_path, workspace,
    ):
        from pathlib import Path
        import istota.webui.app as mod

        target = tmp_path / "configured-root"
        target.mkdir()
        alias = tmp_path / "root-alias"
        alias.symlink_to(target, target_is_directory=True)
        mod._config.workspace_path = alias if workspace else None
        mod._config.temp_dir = alias
        cookies = await _login(chat_client, "alice")
        uploaded = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("note.txt", b"hello", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert uploaded.status_code == 200
        path = uploaded.json()["path"]
        assert Path(path).read_bytes() == b"hello"
        assert (uploaded.json()["workspace_path"] is not None) == workspace
        room = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"][0]
        sent = await chat_client.post(
            f"/istota/api/chat/rooms/{room['id']}/messages",
            json={"text": "read this", "attachments": [path]},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert sent.status_code == 200
        with db.get_db(mod._config.db_path) as conn:
            assert db.get_task(conn, sent.json()["task_id"]).attachments == [path]

    @pytest.mark.parametrize("removed", ["file", "directory"])
    async def test_accepted_send_replays_after_attachment_removal(
        self, chat_client, removed,
    ):
        from pathlib import Path
        import istota.webui.app as mod

        cookies = await _login(chat_client, "alice")
        room = (await chat_client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"][0]
        path = Path(mod._save_chat_attachment("alice", "note.txt", b"hello"))
        payload = {"text": "read this", "attachments": [str(path)], "client_msg_id": "upload-replay"}
        url = f"/istota/api/chat/rooms/{room['id']}/messages"
        first = await chat_client.post(
            url, json=payload, cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert first.status_code == 200
        path.unlink()
        if removed == "directory":
            path.parent.rmdir()
        replay = await chat_client.post(
            url, json=payload, cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert replay.status_code == 200
        assert replay.json()["task_id"] == first.json()["task_id"]
        with db.get_db(mod._config.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1

    @pytest.mark.parametrize("kind", ["file", "directory"])
    @pytest.mark.parametrize("dangling", [False, True])
    async def test_validation_rejects_symlinks(self, chat_client, tmp_path, kind, dangling):
        import istota.webui.app as mod

        root = mod._chat_upload_roots("alice")[0]
        root.mkdir(parents=True)
        target = root / "real"
        if kind == "directory":
            target.mkdir()
            file = target / "note.txt"
        else:
            file = target
        file.write_text("hello")
        link = root / "link"
        link.symlink_to(target, target_is_directory=(kind == "directory"))
        path = link / "note.txt" if kind == "directory" else link
        if dangling:
            file.unlink()
            if kind == "directory":
                target.rmdir()
        assert mod._validate_chat_attachments("alice", [str(path)]) is None
        if not dangling:
            assert mod._validate_chat_attachments("alice", [str(file)]) == [str(file)]

    async def test_upload_saves_file(self, chat_client):
        import os
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("note.txt", b"hello world", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["name"] == "note.txt"
        assert body["size"] == 11
        assert os.path.exists(body["path"])
        assert "inbox/web-chat" in body["path"].replace(os.sep, "/")

    async def test_stored_name_keeps_the_uploaded_stem(self, chat_client):
        """The inbox is human-browsable: a voice message reads as
        `voice-…-<rand>.weba`, not a bare UUID."""
        import os
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("voice-20260726-131512.weba", b"OggS", "audio/webm")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        stored = os.path.basename(resp.json()["path"])
        assert stored.startswith("voice-20260726-131512-")
        assert stored.endswith(".weba")

    async def test_two_same_named_uploads_do_not_collide(self, chat_client):
        cookies = await _login(chat_client, "alice")
        paths = []
        for _ in range(2):
            resp = await chat_client.post(
                "/istota/api/chat/attachments",
                files={"file": ("note.txt", b"hello", "text/plain")},
                cookies=cookies, headers={"origin": "https://example.com"},
            )
            assert resp.status_code == 200
            paths.append(resp.json()["path"])
        assert paths[0] != paths[1]

    async def test_hostile_filename_cannot_escape_the_attachment_dir(self, chat_client):
        """The name comes from the client, so it is sanitised rather than
        trusted: no separators, no traversal, no leading dot."""
        import os
        from istota.webui.app import _attachment_stem

        assert _attachment_stem("../../../etc/passwd") == "passwd"
        assert _attachment_stem("..") == ""
        assert _attachment_stem("....") == ""
        # A Windows-style name reaches a POSIX host with its backslashes intact
        # (they are ordinary characters here, not separators) — the point is
        # that nothing path-shaped survives, not that the name stays pretty.
        for hostile in ("a/b\\c.txt", r"C:\Users\x\file.txt", "x/y.txt", "\u0000null.txt"):
            stem = _attachment_stem(hostile)
            assert "/" not in stem and "\\" not in stem and ".." not in stem

        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("../../escape.txt", b"x", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        path = resp.json()["path"].replace(os.sep, "/")
        assert "inbox/web-chat" in path
        assert ".." not in path

    async def test_unnamed_upload_still_stores(self, chat_client):
        """A name that sanitises to nothing falls back to a plain random one."""
        import os
        from istota.webui.app import _save_chat_attachment
        path = _save_chat_attachment("alice", "...", b"x")
        assert os.path.exists(path)
        assert not os.path.basename(path).startswith("-")

    async def test_the_allowlist_checks_the_extension_that_is_stored(self, chat_client):
        """ISSUE-593: the check and the name on disk use one rule."""
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("report.pdf ", b"%PDF", "application/pdf")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["path"].endswith(".pdf")

        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("report.pd\rf", b"%PDF", "application/pdf")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_disallowed_extension_rejected(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 400

    async def test_oversize_rejected(self, chat_client):
        import istota.webui.app as mod
        mod._config.web.chat.max_attachment_mb = 0  # everything is too big
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.post(
            "/istota/api/chat/attachments",
            files={"file": ("a.txt", b"x", "text/plain")},
            cookies=cookies, headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 413
        mod._config.web.chat.max_attachment_mb = 25


# ---------------------------------------------------------------------------
# GET /chat/files — authenticated file handover
# ---------------------------------------------------------------------------


def _workspace_file(tmp_root, username, relative, body="payload\n"):
    """Write a file into a user's workspace and return its Nextcloud path."""
    dest = tmp_root / "mount" / "Users" / username / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(body)
    return f"/Users/{username}/{relative}"


def _workspace_bytes(tmp_root, username, relative, body):
    """Same, for a file whose *bytes* are the subject."""
    dest = tmp_root / "mount" / "Users" / username / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(body)
    return f"/Users/{username}/{relative}"


# A one-pixel PNG, and an SVG that would run script if a browser ever rendered
# it as a document. The pair is the whole point of sniffing: the SVG is written
# to a `.png` below, and the extension must not save it.
_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
_SVG_BYTES = (
    b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
)


@_needs_web_deps
class TestChatFilePreview:
    async def _get(self, client, cookies, path):
        return await client.get(
            "/istota/api/chat/files/preview", params={"path": path}, cookies=cookies,
        )

    async def test_text_metadata(self, chat_client, tmp_path):
        import os
        path = _workspace_file(tmp_path, "alice", "notes.md", "# Notes\né\n")
        os.utime(tmp_path / "mount" / path.lstrip("/"), (1727104320, 1727104320))
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json() == {
            "name": "notes.md", "size": len("# Notes\né\n".encode()),
            "modified": "2024-09-23T15:12:00.000Z", "kind": "text",
            "text": "# Notes\né\n", "truncated": False,
        }
        assert resp.headers["cache-control"] == "private, no-store"

    @pytest.mark.parametrize("name,body,text", [
        ("empty", b"", ""),
        ("bom.txt", b"\xef\xbb\xbfhello", "hello"),
        ("document.svg", _SVG_BYTES, _SVG_BYTES.decode()),
        ("fake.png", _SVG_BYTES, _SVG_BYTES.decode()),
        ("fake.pdf", b"<script>alert(1)</script>", "<script>alert(1)</script>"),
        ("fake.mp4", b"plain text", "plain text"),
        ("fake.mp3", b"plain text", "plain text"),
    ])
    async def test_text_is_source(self, chat_client, tmp_path, name, body, text):
        path = _workspace_bytes(tmp_path, "alice", name, body)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json()["kind"] == "text"
        assert resp.json()["text"] == text
        assert "media_type" not in resp.json()

    @pytest.mark.parametrize("body", [b"a\x00b", b"\xff\xfe abc", b"incomplete\xc3"])
    async def test_binary(self, chat_client, tmp_path, body):
        path = _workspace_bytes(tmp_path, "alice", "data.bin", body)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json()["kind"] == "binary"
        assert resp.json()["truncated"] is False
        assert "text" not in resp.json()
        assert "media_type" not in resp.json()

    @pytest.mark.parametrize("name,body,kind,media_type", [
        ("x.txt", _PNG_BYTES, "image", "image/png"),
        ("x.txt", b"\xff\xd8\xff\xe0", "image", "image/jpeg"),
        ("x.txt", b"GIF89a", "image", "image/gif"),
        ("x.txt", b"RIFF\x00\x00\x00\x00WEBP", "image", "image/webp"),
        ("x.txt", b"%PDF-1.7\n", "pdf", "application/pdf"),
        ("x.mp3", b"ID3\x00", "audio", "audio/mpeg"),
        ("x.txt", b"\xff\xfb\x90", "audio", "audio/mpeg"),
        ("x.wav", b"RIFF\x00\x00\x00\x00WAVE", "audio", "audio/wav"),
        ("x.opus", b"OggS\x00", "audio", "audio/ogg"),
        ("x.ogg", b"OggS\x00", "audio", "audio/ogg"),
        ("x.ogv", b"OggS\x00", "video", "video/ogg"),
        ("x.flac", b"fLaC\x00", "audio", "audio/flac"),
        ("x.aac", b"\xff\xf1\x50", "audio", "audio/aac"),
        ("x.M4A", b"\x00\x00\x00\x18ftypisom", "audio", "audio/mp4"),
        ("x.m4b", b"\x00\x00\x00\x18ftypM4B ", "audio", "audio/mp4"),
        ("x.mp4", b"\x00\x00\x00\x18ftypisom", "video", "video/mp4"),
        ("x.txt", b"\x00\x00\x00\x18ftypM4A ", "video", "video/mp4"),
        ("x.mp4", b"\x00\x00\x00\x18ftypavc1", "video", "video/mp4"),
        ("x.webm", b"\x1a\x45\xdf\xa3", "video", "video/webm"),
        ("x.weba", b"\x1a\x45\xdf\xa3", "audio", "audio/webm"),
        ("x.opus", b"\x1a\x45\xdf\xa3", "audio", "audio/webm"),
    ])
    async def test_media_and_download_policy(
        self, chat_client, tmp_path, name, body, kind, media_type,
    ):
        path = _workspace_bytes(tmp_path, "alice", name, body)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        data = resp.json()
        assert data["kind"] == kind
        assert data["media_type"] == media_type
        assert data["truncated"] is False
        assert "text" not in data
        download = await chat_client.get(
            "/istota/api/chat/files", params={"path": path}, cookies=cookies,
        )
        assert download.content == body
        disposition = "inline" if kind == "image" else "attachment"
        assert download.headers["content-disposition"].startswith(disposition)
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert download.headers["cache-control"] == "private, no-store"

    @pytest.mark.parametrize("body,expected", [
        (b"a" * (1_048_576 + 10), "a" * 1_048_576),
        (b"a" + "é".encode() * 524_288, "a" + "é" * 524_287),
    ])
    async def test_bounded_text(self, chat_client, tmp_path, monkeypatch, body, expected):
        import istota.webui.app as mod
        path = _workspace_bytes(tmp_path, "alice", "large.txt", body)
        cookies = await _login(chat_client, "alice")
        real_read = mod.os.read
        reads = []

        def read(fd, count):
            chunk = real_read(fd, count)
            reads.append(len(chunk))
            return chunk

        monkeypatch.setattr(mod.os, "read", read)
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json()["kind"] == "text"
        assert resp.json()["text"] == expected
        assert resp.json()["truncated"] is True
        assert resp.json()["size"] == len(body)
        assert sum(reads) == mod.PREVIEW_MAX_BYTES == 1_048_576

    async def test_short_reads(self, chat_client, tmp_path, monkeypatch):
        import istota.webui.app as mod
        path = _workspace_file(tmp_path, "alice", "short.txt", "a" * 100)
        cookies = await _login(chat_client, "alice")
        real_read = mod.os.read
        monkeypatch.setattr(mod.os, "read", lambda fd, count: real_read(fd, min(count, 7)))
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json()["text"] == "a" * 100
        assert resp.json()["truncated"] is False

    @pytest.mark.parametrize("prefix,kind", [(b"%PDF-1.7\n", "pdf"), (b"\x00", "binary")])
    async def test_large_nontext_is_not_marked_truncated(
        self, chat_client, tmp_path, prefix, kind,
    ):
        path = _workspace_bytes(tmp_path, "alice", "large.bin", prefix + b"a" * 1_048_576)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 200
        assert resp.json()["kind"] == kind
        assert resp.json()["truncated"] is False
        assert "text" not in resp.json()

    async def test_later_read_error_closes_descriptor(self, chat_client, tmp_path, monkeypatch):
        import errno
        import istota.webui.app as mod
        path = _workspace_file(tmp_path, "alice", "read-error.txt", "a" * 100)
        cookies = await _login(chat_client, "alice")
        real_read = mod.os.read
        descriptors = []

        def read(fd, count):
            if descriptors:
                raise OSError(errno.EIO, "read failed")
            descriptors.append(fd)
            return real_read(fd, min(count, 7))

        monkeypatch.setattr(mod.os, "read", read)
        resp = await self._get(chat_client, cookies, path)
        assert resp.status_code == 404
        assert resp.json() == {"error": "file could not be read"}
        with pytest.raises(OSError) as exc:
            mod.os.fstat(descriptors[0])
        assert exc.value.errno == errno.EBADF

    @pytest.mark.parametrize("case,status", [
        ("outside", 403), ("traversal", 403), ("symlink", 403),
        ("directory", 400), ("missing", 404), ("fifo", 400),
        ("empty", 400), ("nul", 400), ("root", 400),
    ])
    async def test_refusal_parity(self, chat_client, tmp_path, case, status):
        import os
        root = tmp_path / "mount" / "Users" / "alice"
        root.mkdir(parents=True, exist_ok=True)
        outside = tmp_path / "outside.txt"
        outside.write_text("private")
        (root / "link").symlink_to(outside)
        (root / "directory").mkdir()
        os.mkfifo(root / "fifo")
        path = {
            "outside": "/Users/bob/private.txt", "traversal": "../bob/private.txt",
            "symlink": "link", "directory": "directory", "missing": "missing",
            "fifo": "fifo", "empty": " ", "nul": "x\x00", "root": "/Users/alice",
        }[case]
        cookies = await _login(chat_client, "alice")
        preview = await self._get(chat_client, cookies, path)
        download = await chat_client.get(
            "/istota/api/chat/files", params={"path": path}, cookies=cookies,
        )
        assert preview.status_code == download.status_code == status
        assert preview.json() == download.json()

    async def test_no_mount(self, chat_client, monkeypatch):
        import istota.webui.app as mod
        monkeypatch.setattr(mod._config, "workspace_path", None)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, "a.txt")
        assert resp.status_code == 503
        assert "share link" in resp.json()["error"]

    async def test_requires_auth(self, chat_client):
        resp = await self._get(chat_client, {}, "a.txt")
        assert resp.status_code == 401


@_needs_web_deps
class TestChatFileDownload:
    """Web chat has no outbound attachment channel, so this is how a task hands
    a file over. It exists specifically so the alternative — minting a public
    Nextcloud link to show a user their own file — is never the default."""

    async def test_requires_auth(self, chat_client):
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": "/Users/alice/a.txt"},
        )
        assert resp.status_code == 401

    async def test_serves_a_file_from_the_callers_workspace(self, chat_client, tmp_path):
        nc_path = _workspace_file(tmp_path, "alice", "istota/report.csv", "a,b\n1,2\n")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.text == "a,b\n1,2\n"

    async def test_html_is_served_as_an_attachment(self, chat_client, tmp_path):
        """Workspace HTML/SVG rendered inline would execute on the app's own
        origin, against the session cookie that just authorized the read. Only
        a sniffed raster is exempt — see TestChatFileInlineImages."""
        nc_path = _workspace_file(tmp_path, "alice", "page.html", "<script>x</script>")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")
        assert resp.headers["x-content-type-options"] == "nosniff"

    async def test_relative_path_resolves_inside_the_workspace(self, chat_client, tmp_path):
        _workspace_file(tmp_path, "alice", "istota/notes.md", "hi\n")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": "istota/notes.md"}, cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.text == "hi\n"

    async def test_cannot_read_another_users_workspace(self, chat_client, tmp_path):
        secret = _workspace_file(tmp_path, "bob", "private.txt", "bob's data\n")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": secret}, cookies=cookies,
        )
        assert resp.status_code == 403
        assert "bob's data" not in resp.text

    async def test_traversal_is_refused(self, chat_client, tmp_path):
        _workspace_file(tmp_path, "bob", "private.txt", "bob's data\n")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": "../bob/private.txt"}, cookies=cookies,
        )
        assert resp.status_code == 403

    async def test_symlink_out_of_the_workspace_is_refused(self, chat_client, tmp_path):
        """A lexical scope check cannot see this one; the no-follow walk can."""
        import os
        outside = tmp_path / "outside-secret.txt"
        outside.write_text("not yours\n")
        link_dir = tmp_path / "mount" / "Users" / "alice"
        link_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, link_dir / "escape.txt")

        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": "/Users/alice/escape.txt"}, cookies=cookies,
        )
        assert resp.status_code == 403
        assert "not yours" not in resp.text

    async def test_missing_file_is_404(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": "/Users/alice/nope.txt"}, cookies=cookies,
        )
        assert resp.status_code == 404

    async def test_directory_is_refused(self, chat_client, tmp_path):
        (tmp_path / "mount" / "Users" / "alice" / "istota").mkdir(parents=True)
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": "/Users/alice/istota"}, cookies=cookies,
        )
        assert resp.status_code == 400

    async def test_workspace_root_itself_is_refused(self, chat_client, tmp_path):
        (tmp_path / "mount" / "Users" / "alice").mkdir(parents=True)
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files",
            params={"path": "/Users/alice"}, cookies=cookies,
        )
        assert resp.status_code == 400

    async def test_empty_path_is_refused(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": "  "}, cookies=cookies,
        )
        assert resp.status_code == 400

    async def test_no_mount_says_so_rather_than_500ing(self, chat_client):
        """An rclone deployment has no local workspace; the refusal has to name
        the alternative instead of surfacing as a crash."""
        import istota.webui.app as mod
        saved = mod._config.workspace_path
        mod._config.workspace_path = None
        try:
            cookies = await _login(chat_client, "alice")
            resp = await chat_client.get(
                "/istota/api/chat/files",
                params={"path": "/Users/alice/a.txt"}, cookies=cookies,
            )
            assert resp.status_code == 503
            assert "share link" in resp.json()["error"]
        finally:
            mod._config.workspace_path = saved

    async def test_filename_survives_spaces(self, chat_client, tmp_path):
        nc_path = _workspace_file(tmp_path, "alice", "Q3 report.csv", "x\n")
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )
        assert resp.status_code == 200
        # RFC 5987 encoding — the browser decodes it back to the real name.
        disposition = resp.headers["content-disposition"]
        assert disposition.startswith("attachment")
        assert "Q3%20report.csv" in disposition


@_needs_web_deps
class TestChatFileInlineImages:
    """The one exception to attachment-always, so a task's screenshot can be
    embedded in the transcript instead of handed over as a download link.

    Every case here is about *which bytes decide*. The extension is a
    caller-supplied string on a file the model wrote, so it is consulted in
    neither direction: a PNG named `.txt` still renders, and an SVG named
    `.png` still does not.
    """

    async def _get(self, chat_client, cookies, nc_path):
        return await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )

    async def test_a_png_is_served_inline_with_its_sniffed_type(
        self, chat_client, tmp_path,
    ):
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/shot.png", _PNG_BYTES)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.content == _PNG_BYTES
        assert resp.headers["content-disposition"].startswith("inline")
        assert resp.headers["content-type"] == "image/png"
        # `nosniff` is what makes the explicit type binding: without it a
        # browser is free to re-interpret the body as a document.
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
        assert resp.headers["cache-control"] == "private, no-store"

    async def test_the_extension_is_not_consulted_for_a_hit(
        self, chat_client, tmp_path,
    ):
        """The same bytes named `.txt`. Starlette's filename guess would say
        `text/plain`; the sniff says PNG and the sniff is what is sent."""
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/shot.txt", _PNG_BYTES)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("inline")
        assert resp.headers["content-type"] == "image/png"

    async def test_an_svg_named_png_is_still_an_attachment(
        self, chat_client, tmp_path,
    ):
        """The case that decides the whole design. An SVG is a script-bearing
        document; served inline on our origin it runs against the session
        cookie that just authorized the read. Revert the branch to an
        extension test and this goes red on its own."""
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/evil.png", _SVG_BYTES)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")
        assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"

    async def test_an_svg_named_svg_is_an_attachment_under_its_own_type(
        self, chat_client, tmp_path,
    ):
        """The attachment branch's `Content-Type` comes from the filename:
        `image/svg+xml` here, a script-bearing type.

        That is safe only beside `attachment` and the sandbox CSP, so this pins
        the three together: a browser saves the file, and a web view that shows
        it as a page runs nothing in it. The `.png` case above cannot cover it — `evil.png` guesses to
        `image/png` on both branches, so a type assertion there is vacuously
        true whichever branch ran.
        """
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/evil.svg", _SVG_BYTES)
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")
        assert resp.headers["content-type"] == "image/svg+xml"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"

    async def test_an_html_file_is_a_sandboxed_attachment(self, chat_client, tmp_path):
        nc_path = _workspace_bytes(
            tmp_path, "alice", "istota/invoice.html", b"<script>document.title='x'</script>",
        )
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert resp.headers["content-disposition"].startswith("attachment")
        assert resp.headers.get_list("content-security-policy") == ["default-src 'none'; sandbox"]
        assert resp.headers.get_list("x-content-type-options") == ["nosniff"]

    async def test_html_named_png_is_still_an_attachment(self, chat_client, tmp_path):
        nc_path = _workspace_bytes(
            tmp_path, "alice", "istota/page.png", b"<!-- x --><html>hi</html>",
        )
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")

    async def test_a_zero_byte_file_is_an_attachment(self, chat_client, tmp_path):
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/empty.png", b"")
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.status_code == 200
        assert resp.headers["content-disposition"].startswith("attachment")

    async def test_a_polyglot_png_stays_a_png(self, chat_client, tmp_path):
        """Valid PNG bytes followed by markup. Served as `image/png` with
        `nosniff`, which is the whole of the risk the attachment rule covers."""
        nc_path = _workspace_bytes(
            tmp_path, "alice", "istota/poly.png",
            _PNG_BYTES + b"<script>alert(1)</script>",
        )
        cookies = await _login(chat_client, "alice")
        resp = await self._get(chat_client, cookies, nc_path)
        assert resp.headers["content-type"] == "image/png"
        assert resp.headers["content-disposition"].startswith("inline")
        assert resp.headers["x-content-type-options"] == "nosniff"

    async def test_the_other_three_rasters_are_admitted(self, chat_client, tmp_path):
        cases = [
            ("a.jpg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x00" * 32,
             "image/jpeg"),
            ("a.gif", b"GIF89a\x01\x00\x01\x00\x80\x00\x00" + b"\x00" * 32,
             "image/gif"),
            ("a.webp", b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 32,
             "image/webp"),
        ]
        cookies = await _login(chat_client, "alice")
        for name, body, expected in cases:
            nc_path = _workspace_bytes(tmp_path, "alice", f"istota/{name}", body)
            resp = await self._get(chat_client, cookies, nc_path)
            assert resp.headers["content-type"] == expected, name
            assert resp.headers["content-disposition"].startswith("inline"), name

    async def test_confinement_refuses_before_anything_is_read(
        self, chat_client, tmp_path, monkeypatch,
    ):
        """A path the confinement refuses never yields a readable descriptor
        on the file it names, so no head is read from it.

        **It records the files opened, not the sniff.** `sniff_raster` runs
        after the read in every ordering, so a sniff counter stays empty even
        for an implementation that read the head off an unvalidated path. The
        walk is the check (ISSUE-776), so directories are opened along the way;
        what must never happen is a regular-file descriptor on a refused
        target, which is what this compares by inode.

        The positive control is what makes the empty answer meaningful: a
        legitimate file in the same test does reach the open.
        """
        import stat as stat_mod
        from pathlib import Path

        opened = set()
        real_open = os.open

        def recording_open(path, flags, *a, **kw):
            fd = real_open(path, flags, *a, **kw)
            info = os.fstat(fd)
            if stat_mod.S_ISREG(info.st_mode):
                opened.add((info.st_dev, info.st_ino))
            return fd

        monkeypatch.setattr(os, "open", recording_open)

        outside = tmp_path / "outside-secret.txt"
        outside.write_text("not yours\n")
        alice_dir = tmp_path / "mount" / "Users" / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        os.symlink(outside, alice_dir / "escape.txt")
        _workspace_file(tmp_path, "bob", "private.txt", "bob's data\n")
        refused_files = [outside, tmp_path / "mount" / "Users" / "bob" / "private.txt"]
        if os.path.exists("/etc/passwd"):
            refused_files.append(Path("/etc/passwd"))
        refused_inodes = {(f.stat().st_dev, f.stat().st_ino) for f in refused_files}

        cookies = await _login(chat_client, "alice")
        for refused in (
            "/Users/alice/escape.txt",
            "/Users/bob/private.txt",
            "../bob/private.txt",
            "/etc/passwd",
            "/Users/alice/nope.png",
        ):
            resp = await self._get(chat_client, cookies, refused)
            assert resp.status_code in (400, 403, 404), refused
        assert opened & refused_inodes == set()

        allowed = _workspace_bytes(tmp_path, "alice", "istota/ok.png", _PNG_BYTES)
        resp = await self._get(chat_client, cookies, allowed)
        assert resp.status_code == 200
        ok = (tmp_path / "mount" / "Users" / "alice" / "istota" / "ok.png").stat()
        assert (ok.st_dev, ok.st_ino) in opened

    @pytest.mark.requires_dac
    async def test_an_unreadable_file_is_a_404_not_a_500(
        self, chat_client, tmp_path,
    ):
        """A file whose first bytes cannot be read is not going to serve, so it
        takes the refusal path the caller already handles."""
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/locked.png", _PNG_BYTES)
        target = tmp_path / "mount" / "Users" / "alice" / "istota" / "locked.png"
        target.chmod(0o000)
        try:
            cookies = await _login(chat_client, "alice")
            resp = await self._get(chat_client, cookies, nc_path)
            assert resp.status_code == 404
        finally:
            target.chmod(0o644)


@_needs_web_deps
class TestTheDownloadServesTheDescriptorItValidated:
    """ISSUE-776. The route used to validate and sniff through one open, close
    it, and hand the path to `FileResponse`, which opened it again by name. A
    workspace writer who swapped the file for a link in between was served the
    link's target, from outside the workspace.

    The swap is placed deterministically: `sniff_raster` runs after the
    validated open and before any byte is sent, in the old shape and the new,
    so a stand-in that swaps the file and then sniffs puts the swap exactly in
    the window.
    """

    @pytest.mark.parametrize("name,original", [
        ("istota/report.csv", b"a,b\n1,2\n"),
        ("istota/shot.png", _PNG_BYTES),
    ])
    async def test_a_link_swapped_in_after_the_check_does_not_change_the_bytes(
        self, chat_client, tmp_path, monkeypatch, name, original,
    ):
        import istota.webui.app as mod

        sentinel = tmp_path / "outside-secret.txt"
        sentinel.write_bytes(b"SENTINEL from outside the workspace\n")
        nc_path = _workspace_bytes(tmp_path, "alice", name, original)
        target = tmp_path / "mount" / nc_path.lstrip("/")
        real_sniff = mod.sniff_raster
        swaps = []

        def sniff_after_a_swap(head):
            target.rename(target.with_name(target.name + ".moved"))
            os.symlink(sentinel, target)
            swaps.append(target)
            return real_sniff(head)

        monkeypatch.setattr(mod, "sniff_raster", sniff_after_a_swap)
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )
        assert swaps == [target]
        assert b"SENTINEL" not in resp.content
        assert resp.status_code == 200
        assert resp.content == original
        # Control: the swap took, so reading the path by name now leaves the
        # workspace. The bytes above came from the descriptor, not the name.
        assert target.read_bytes() == sentinel.read_bytes()

    @pytest.mark.parametrize("shape", ["leaf", "directory"])
    async def test_a_link_inside_the_workspace_is_not_followed_either(
        self, chat_client, tmp_path, shape,
    ):
        """The walk refuses a link wherever it points: a resolve-then-compare
        check is only true until the next rename."""
        root = tmp_path / "mount" / "Users" / "alice"
        (root / "real").mkdir(parents=True)
        (root / "real" / "note.txt").write_text("inside")
        if shape == "leaf":
            (root / "alias.txt").symlink_to(root / "real" / "note.txt")
            path = "/Users/alice/alias.txt"
        else:
            (root / "alias").symlink_to(root / "real", target_is_directory=True)
            path = "/Users/alice/alias/note.txt"
        cookies = await _login(chat_client, "alice")
        for endpoint in ("files", "files/preview"):
            resp = await chat_client.get(
                f"/istota/api/chat/{endpoint}", params={"path": path}, cookies=cookies,
            )
            assert resp.status_code == 403, endpoint
            assert "inside" not in resp.text
        # Control: the file the link names is served under its own path.
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": "/Users/alice/real/note.txt"},
            cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.text == "inside"

    async def test_a_download_carries_the_headers_fileresponse_sent(
        self, chat_client, tmp_path,
    ):
        import hashlib
        from email.utils import formatdate

        body = b"a,b\n1,2\n"
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/report.csv", body)
        info = os.stat(tmp_path / "mount" / nc_path.lstrip("/"))
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
        )
        assert resp.status_code == 200
        assert resp.content == body
        headers = resp.headers
        assert headers["content-type"] == "text/csv; charset=utf-8"
        assert headers["content-length"] == str(len(body))
        assert headers["content-disposition"] == 'attachment; filename="report.csv"'
        assert headers["last-modified"] == formatdate(info.st_mtime, usegmt=True)
        digest = hashlib.md5(
            f"{info.st_mtime}-{info.st_size}".encode(), usedforsecurity=False,
        ).hexdigest()
        assert headers["etag"] == f'"{digest}"'
        assert headers["accept-ranges"] == "bytes"
        assert headers["cache-control"] == "private, no-store"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["content-security-policy"] == "default-src 'none'; sandbox"

    async def test_media_seeks_with_a_range_request(self, chat_client, tmp_path):
        """The viewer's `<audio>` and `<video>` load this URL and seek with
        Range; `FileResponse` answered 206, and the descriptor path must too."""
        body = b"ID3\x04" + bytes(range(256)) * 4
        nc_path = _workspace_bytes(tmp_path, "alice", "istota/clip.mp3", body)
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
            headers={"range": "bytes=100-199"},
        )
        assert resp.status_code == 206
        assert resp.content == body[100:200]
        assert resp.headers["content-range"] == f"bytes 100-199/{len(body)}"
        assert resp.headers["content-length"] == "100"
        assert resp.headers["content-disposition"].startswith("attachment")
        assert resp.headers["x-content-type-options"] == "nosniff"

        past = await chat_client.get(
            "/istota/api/chat/files", params={"path": nc_path}, cookies=cookies,
            headers={"range": f"bytes={len(body)}-"},
        )
        assert past.status_code == 416
        assert past.headers["content-range"] == f"bytes */{len(body)}"
        assert past.content == b""


@_needs_web_deps
class TestTheRoomPatchValidatesInTheRoomsNamespace:
    """D5 Rule 2, the web writer.

    `PATCH /api/chat/rooms/{id}` writes `rooms.model`, so an id from the wrong
    model namespace accepted here is the same standing-default defect `!room
    model` had. Both directions in one class, because a rejection alone passes
    against a validator that rejects everything.
    """

    @pytest.fixture
    async def pinned_client(self, tmp_path):
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        config.brain = BrainConfig(kind="claude_code", room_selectable=["native"])
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    async def _room(self, client, cookies):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )).json()

    async def test_a_native_room_rejects_an_anthropic_id(self, pinned_client):
        client, config = pinned_client
        cookies = await _login(client, "alice")
        created = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, created["token"], "native")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "claude-opus-5"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 422
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, created["token"]).model is None

    async def test_the_same_id_is_accepted_when_the_room_is_not_pinned(
        self, pinned_client,
    ):
        """The control. Same deployment, same payload, same endpoint — the only
        difference is the room's brain, which is what the assertion is about."""
        client, config = pinned_client
        cookies = await _login(client, "alice")
        created = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{created['id']}",
            json={"model": "claude-opus-5"}, cookies=cookies,
            headers={"origin": "https://example.com"},
        )
        assert resp.status_code == 200
        assert resp.json()["model"] == "claude-opus-5"


@_needs_web_deps
class TestRoomModelSelection:
    """`_room_model_selection`: the PATCH's one resolver call (D6, D9)."""

    def test_it_answers_for_the_brain_it_is_given(self, tmp_path):
        import istota.webui.app as mod
        from istota.config import BrainConfig

        _patch_app(_make_config(tmp_path))
        anthropic = BrainConfig(kind="claude_code")
        native = BrainConfig(kind="native")
        picked, refusal = mod._room_model_selection(anthropic, OPUS, is_admin=True)
        assert refusal is None
        assert (picked.model, picked.provider) == (OPUS, None)
        stored, refusal = mod._room_model_selection(native, OPUS, is_admin=True)
        assert stored is None
        assert refusal["code"] == "model_not_runnable"

    def test_an_alias_is_stored_as_the_alias(self, tmp_path):
        import istota.webui.app as mod
        from istota.config import BrainConfig

        _patch_app(_make_config(tmp_path))
        anthropic = BrainConfig(kind="claude_code")
        picked, refusal = mod._room_model_selection(anthropic, "opus", is_admin=False)
        assert (picked.model, refusal) == ("opus", None)

    def test_effort_suffixes_and_unknown_ids_are_refused(self, tmp_path):
        """Effort is its own field on the PATCH."""
        import istota.webui.app as mod
        from istota.config import BrainConfig

        _patch_app(_make_config(tmp_path))
        anthropic = BrainConfig(kind="claude_code")
        assert mod._room_model_selection(anthropic, f"{OPUS}:high", is_admin=True)[0] is None
        stored, refusal = mod._room_model_selection(anthropic, "gpt-4o", is_admin=True)
        assert stored is None
        assert refusal["code"] == "unknown"


@_needs_web_deps
class TestTheRoomPatchWritesTheBrain:
    """`PATCH /api/chat/rooms/{id}` is the web writer of `rooms.brain`.

    Three questions, each with its own branch and its own case: is the caller an
    admin (D8), is the kind one the operator offers (`room_selectable_kinds`),
    and does the change cross a model namespace (D5 Rule 1). The command layer
    answers all three already, so what these assert is that the endpoint reaches
    the same answers rather than growing a second copy of the rules.
    """

    HDRS = {"origin": "https://example.com"}

    async def _client(self, tmp_path, **brain_kwargs):
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        # Two users, so an empty admin set would make nobody admin (#745).
        config.admin_users = {"alice"}
        config.brain = BrainConfig(**brain_kwargs)
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    @pytest.fixture
    async def selectable(self, tmp_path):
        async for pair in self._client(
            tmp_path, kind="claude_code",
            room_selectable=["native", "claude_code"],
        ):
            yield pair

    @pytest.fixture
    async def feature_off(self, tmp_path):
        async for pair in self._client(tmp_path, kind="claude_code"):
            yield pair

    async def _room(self, client, cookies):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers=self.HDRS,
        )).json()

    def _brain(self, config, token):
        with db.get_db(config.db_path) as conn:
            return db.get_room(conn, token).brain

    async def test_it_sets_the_column_and_publishes_it(self, selectable):
        client, config = selectable
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        assert resp.json()["brain"] == "native"
        assert self._brain(config, room["token"]) == "native"

    async def test_an_absent_key_leaves_it_alone(self, selectable):
        """The key-presence contract `model` and `effort` already use: a
        name-only rename must not clear a pin the user set on another device."""
        client, config = selectable
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, room["token"], "native")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"name": "renamed"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        assert self._brain(config, room["token"]) == "native"

    @pytest.mark.parametrize("value", ["", None])
    async def test_an_empty_value_clears_it(self, selectable, value):
        client, config = selectable
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, room["token"], "native")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": value},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        assert resp.json()["brain"] is None
        assert self._brain(config, room["token"]) is None

    async def test_an_unknown_kind_is_refused(self, selectable):
        client, config = selectable
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "no-such-brain"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 400
        assert self._brain(config, room["token"]) is None

    async def test_a_buildable_kind_the_operator_did_not_list_is_refused(
        self, tmp_path,
    ):
        """A separate branch from the unknown-kind one: `claude_code` builds
        fine and is simply not on offer here. Refusing only unknown names would
        pass every case above while leaving the allowlist inert."""
        async for client, config in self._client(
            tmp_path, kind="native", room_selectable=["native"],
        ):
            cookies = await _login(client, "alice")
            room = await self._room(client, cookies)
            resp = await client.patch(
                f"/istota/api/chat/rooms/{room['id']}",
                json={"brain": "claude_code"}, cookies=cookies, headers=self.HDRS,
            )
            assert resp.status_code == 400
            assert self._brain(config, room["token"]) is None

    async def test_the_shipped_default_refuses_every_kind(self, feature_off):
        """`room_selectable` is empty out of the box, so the feature ships
        inert and the endpoint offers nothing — including the deployment's own
        kind, which is otherwise the most plausible thing to let through."""
        client, config = feature_off
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "claude_code"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 400
        assert self._brain(config, room["token"]) is None


@_needs_web_deps
class TestTheRoomPatchBrainIsAdminGated:
    """D8. The gate is on the *presence* of the key, so a non-admin is refused
    on the clear as well as on the set — and the ownership check that already
    guards this route is not it: every member of a shared room owns their own
    `web_chat_rooms` handle."""

    HDRS = {"origin": "https://example.com"}

    @pytest.fixture
    async def two_users(self, tmp_path):
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        config.admin_users = {"alice"}
        config.brain = BrainConfig(kind="claude_code", room_selectable=["native"])
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    async def _room(self, client, cookies):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers=self.HDRS,
        )).json()

    async def test_a_non_admin_cannot_set_it(self, two_users):
        client, config = two_users
        cookies = await _login(client, "bob")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 403
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).brain is None

    async def test_a_non_admin_cannot_clear_it_either(self, two_users):
        client, config = two_users
        cookies = await _login(client, "bob")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, room["token"], "native")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": ""},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 403
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).brain == "native"

    async def test_a_non_admin_may_still_set_the_model(self, two_users):
        """The control. The gate is on the `brain` key alone, so the rest of the
        route is unchanged for a non-admin — a 403 on every PATCH would pass
        both assertions above."""
        client, config = two_users
        cookies = await _login(client, "bob")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"model": "claude-opus-5"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).model == "claude-opus-5"

    async def test_an_admin_can_set_it(self, two_users):
        """The other control: the same request from an admin on the same
        deployment succeeds, so the 403s above are about the caller."""
        client, config = two_users
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).brain == "native"


@_needs_web_deps
class TestBrainAndModelInOneBody:
    """D5 Rule 1 on the web writer, and the precedence the spec states: the
    `model` key is applied first, then the brain change clears it if it crossed
    a namespace. The settings modal sends both keys in one PATCH, so this is the
    common path rather than an edge one."""

    HDRS = {"origin": "https://example.com"}

    @pytest.fixture
    async def client_and_config(self, tmp_path):
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        config.admin_users = {"alice"}
        config.brain = BrainConfig(
            kind="claude_code", room_selectable=["native"],
        )
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    async def _room(self, client, cookies):
        return (await client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers=self.HDRS,
        )).json()

    async def test_a_model_for_the_outgoing_brain_is_refused(
        self, client_and_config,
    ):
        """`model` is validated against the brain the request is moving *to*.

        This body used to be accepted and the model silently cleared, because
        the model was applied first and the brain change then took it back out.
        Since the two can now be chosen together (ISSUE-417), an id the incoming
        brain cannot run is a refusal rather than a silent drop — the picker
        offers that brain's own models, so this shape is a client bug rather
        than the ordinary edit it used to be.
        """
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"brain": "native", "model": "claude-opus-5"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 422
        # Nothing was written: the refusal happens before `_chat_update_room`.
        with db.get_db(config.db_path) as conn:
            stored = db.get_room(conn, room["token"])
        assert stored.brain is None
        assert stored.model is None

    async def test_a_brain_and_its_own_model_are_set_together(
        self, client_and_config,
    ):
        """The one-save flow this ordering exists for.

        The modal offers the incoming brain's models, so a crossing change and
        a model picked from that brain arrive in one body and both stick —
        where the user previously had to save the brain, wait, and come back to
        pick a model.
        """
        from istota.llm.catalog import ModelInfo, set_discovered

        client, config = client_and_config
        config.brain.native.provider = "openrouter"
        config.brain.native.model = "vendor/some-model"
        set_discovered({"openrouter": [ModelInfo(
            id="vendor/some-model", context_window=1000, max_output_tokens=100,
            provider="openrouter",
        )]})
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        # No discovery cache on disk: keep the layer installed above rather
        # than let the PATCH take up an empty one.
        with patch("istota.llm.discovery.install_from_cache_dir", return_value=False):
            resp = await client.patch(
                f"/istota/api/chat/rooms/{room['id']}",
                json={"brain": "native", "model": "vendor/some-model"},
                cookies=cookies, headers=self.HDRS,
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["brain"] == "native"
        # The bare id is stored as the id within its provider (D6, D22).
        assert body["model"] == "vendor/some-model"
        # Replaced, not lost, so the report says nothing was cleared.
        assert "cleared" not in body
        with db.get_db(config.db_path) as conn:
            stored = db.get_room(conn, room["token"])
        assert (stored.brain, stored.model) == ("native", "vendor/some-model")

    async def test_a_stored_pin_still_goes_when_the_body_replaces_nothing(
        self, client_and_config,
    ):
        """The clearing rule's own case, unchanged: a brain-only crossing PATCH
        over a room already holding an id from the outgoing namespace."""
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_model_effort(conn, room["token"], "claude-opus-5", None)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["brain"] == "native"
        assert body["model"] is None
        assert body["cleared"] == ["model"]

    async def test_a_move_inside_one_namespace_keeps_the_pin(
        self, client_and_config,
    ):
        """The converse, which is what stops the assertion above passing against
        an implementation that clears unconditionally. Pinning `claude_code`
        over the inherited `claude_code` changes the brain column but not the
        `anthropic` namespace, so the same id runs and there is nothing to
        lose."""
        client, config = client_and_config
        config.brain.room_selectable = ["native", "claude_code"]
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"brain": "claude_code", "model": "claude-opus-5"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["brain"] == "claude_code"
        assert body["model"] == "claude-opus-5"
        assert "cleared" not in body
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).model == "claude-opus-5"

    async def test_it_clears_a_pin_that_was_already_stored(
        self, client_and_config,
    ):
        """A brain-only PATCH still applies the rule — the modal's model select
        is disabled while a crossing change is pending, so this is the shape it
        actually sends."""
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_model_effort(conn, room["token"], "claude-opus-5", "high")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        # Both, because the rule moves the pair it was set as — and naming the
        # effort is what stops the caller finding it silently gone.
        assert resp.json()["cleared"] == ["model", "effort"]
        with db.get_db(config.db_path) as conn:
            stored = db.get_room(conn, room["token"])
        assert stored.model is None
        assert stored.effort is None

    async def test_a_room_with_no_pin_reports_nothing_cleared(
        self, client_and_config,
    ):
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"brain": "native"},
            cookies=cookies, headers=self.HDRS,
        )
        assert "cleared" not in resp.json()

    async def test_an_effort_in_the_body_survives_the_brain_change(
        self, client_and_config,
    ):
        """An effort the caller asked for in *this* request is a fresh choice.

        The stored pair still goes — the model was resolved in the outgoing
        namespace and the effort was set alongside it — but the effort named in
        the body is not part of that pair, and an effort level is a semantic
        rung every brain reads. So it is written after the clear and reported as
        replaced rather than lost.

        This is the ordering change (ISSUE-417) rather than a new rule: the
        model block used to run *first*, so the body's effort was written and
        then taken out again with the stored model, and the response named it in
        `cleared` to stop the caller finding their explicit value silently gone.
        """
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_model_effort(conn, room["token"], "claude-opus-5", "low")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"brain": "native", "effort": "high"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        # The model went and is named; the effort was replaced, so it is not.
        assert resp.json()["cleared"] == ["model"]
        with db.get_db(config.db_path) as conn:
            stored = db.get_room(conn, room["token"])
        assert stored.model is None
        assert stored.effort == "high"

    async def test_a_bare_effort_survives_a_brain_change(self, client_and_config):
        """The converse, and the command layer's own rule: with no model pin
        there is nothing namespaced to lose, so an effort level — a semantic
        rung every brain reads — is kept."""
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"brain": "native", "effort": "high"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 200
        assert "cleared" not in resp.json()
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).effort == "high"

    async def test_the_model_is_validated_against_the_outgoing_brain(
        self, client_and_config,
    ):
        """The order has a visible consequence: `model` is checked against the
        brain the room has *now*, so an anthropic id sent alongside a move to
        native is accepted by the validator and then cleared by the rule. The
        400 comes only when the room was already pinned."""
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._room(client, cookies)
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, room["token"], "native")
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}",
            json={"brain": "claude_code", "model": "claude-opus-5"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.status_code == 400
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, room["token"]).brain == "native"


@_needs_web_deps
class TestTheBrainRidesEveryRoomPayload:
    """The client merges a room payload into its own record, so a key one
    producer sends and another omits reads as absent to any consumer that
    replaces rather than spreads (ISSUE-342, the same argument `model` and
    `talk_token` are here for). Four producers, one assertion each."""

    HDRS = {"origin": "https://example.com"}

    @pytest.fixture
    async def client_and_config(self, tmp_path):
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        config.brain = BrainConfig(kind="claude_code", room_selectable=["native"])
        app = _patch_app(config)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="https://example.com") as c:
            yield c, config

    async def _pinned_room(self, client, config, cookies):
        room = (await client.post(
            "/istota/api/chat/rooms", json={"name": "r"}, cookies=cookies,
            headers=self.HDRS,
        )).json()
        with db.get_db(config.db_path) as conn:
            db.set_room_brain(conn, room["token"], "native")
        return room

    async def test_the_listing_carries_it(self, client_and_config):
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._pinned_room(client, config, cookies)
        listing = (await client.get(
            "/istota/api/chat/rooms", cookies=cookies,
        )).json()["rooms"]
        entry = next(r for r in listing if r["id"] == room["id"])
        assert entry["brain"] == "native"

    async def test_the_stream_snapshot_carries_it(self, client_and_config):
        import istota.webui.app as mod

        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._pinned_room(client, config, cookies)
        # The snapshot is read-only and skips a registry room with no handle;
        # the listing above minted one.
        await client.get("/istota/api/chat/rooms", cookies=cookies)
        snap = mod._room_snapshot("alice")
        assert snap[room["token"]]["brain"] == "native"

    async def test_the_patch_response_carries_it(self, client_and_config):
        client, config = client_and_config
        cookies = await _login(client, "alice")
        room = await self._pinned_room(client, config, cookies)
        resp = await client.patch(
            f"/istota/api/chat/rooms/{room['id']}", json={"name": "renamed"},
            cookies=cookies, headers=self.HDRS,
        )
        assert resp.json()["brain"] == "native"

    def test_the_promote_response_carries_it(self, tmp_path):
        """A fourth producer the spec's list predates. `_promoted_room_dict`'s
        own docstring gives the reason `model` and `effort` ride it, and the
        brain is the same kind of standing room default."""
        import istota.webui.app as mod
        from istota.config import BrainConfig

        config = _make_config(tmp_path)
        config.brain = BrainConfig(kind="claude_code", room_selectable=["native"])
        _patch_app(config)
        with db.get_db(config.db_path) as conn:
            db.register_room(conn, "web-alice-1", origin="web", user_id="alice",
                             name="general")
            db.add_room_member(conn, "web-alice-1", "alice")
            db.set_room_brain(conn, "web-alice-1", "native")
            handle = db.ensure_web_chat_handle(
                conn, "alice", "web-alice-1", "general",
            )
        payload = mod._promoted_room_dict(handle.id, "web-alice-1", "tk123")
        assert payload["brain"] == "native"


@_needs_web_deps
class TestWorkspaceFileRoots:
    @pytest.mark.parametrize("change", ["remove", "archive"])
    async def test_group_access_ends_on_next_request_without_widening_personal_scope(
        self, chat_client, change,
    ):
        import istota.webui.app as mod
        from istota.groups import service

        config = mod._config
        with db.get_db(config.db_path) as conn:
            db.create_group(conn, "team", kind="team", display_name="Team", created_by="bob")
            db.add_group_member(conn, "team", "bob", role="owner", added_by="bob")
            db.add_group_member(conn, "team", "alice", added_by="bob")
        for path, content in (
            ("Groups/team/GROUP.md", "Shared notebook"),
            ("Users/alice/note.txt", "Alice's note"),
            ("Users/bob/note.txt", "Bob's private note"),
        ):
            target = config.workspace_path / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        cookies = await _login(chat_client, "alice")
        for member in (True, False):
            if not member:
                with db.get_db(config.db_path) as conn:
                    revision = db.get_group(conn, "team")["revision"]
                    if change == "remove":
                        service.change_membership(
                            conn, config, "team", "alice", actor_id="bob",
                            expected_revision=revision, role=None,
                        )
                    else:
                        service.archive_group(
                            conn, "team", actor_id="operator", is_operator=True,
                            expected_revision=revision, confirm=True,
                        )
            places = await chat_client.get("/istota/api/workspace/places", cookies=cookies)
            assert places.status_code == 200
            assert ("group:team" in [p["id"] for p in places.json()["places"]]) is member
            listing = await chat_client.get(
                "/istota/api/workspace/list", params={"place": "group:team"}, cookies=cookies,
            )
            assert listing.status_code == (200 if member else 404)
            for endpoint in ("files", "files/preview"):
                for path, expected in (
                    ("/Groups/team/GROUP.md", 200 if member else 403),
                    ("/Users/alice/note.txt", 200),
                    ("/Users/bob/note.txt", 403),
                ):
                    response = await chat_client.get(
                        f"/istota/api/chat/{endpoint}", params={"path": path}, cookies=cookies,
                    )
                    assert response.status_code == expected
                    if expected != 200:
                        assert "Shared notebook" not in response.text
                        assert "Bob's private note" not in response.text
        assert (config.workspace_path / "Groups/team/GROUP.md").read_text() == "Shared notebook"

    async def test_room_membership_is_live_for_download_preview_and_links(self, chat_client):
        import istota.webui.app as mod
        from istota.webui.chat_files import check_chat_file_links

        config = mod._config
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "bob", "Shared")
            db.add_room_member(conn, room.token, "alice")
        path = f"/Channels/{room.token}/note.txt"
        target = config.workspace_path / path.lstrip("/")
        target.parent.mkdir(parents=True)
        target.write_text("room note")
        link = f"[note](/istota/api/chat/files?path={path})"
        cookies = await _login(chat_client, "alice")
        for member in (True, False):
            if not member:
                with db.get_db(config.db_path) as conn:
                    conn.execute("DELETE FROM room_members WHERE room_token = ? AND user_id = ?", (room.token, "alice"))
            for endpoint in ("files", "files/preview"):
                response = await chat_client.get(
                    f"/istota/api/chat/{endpoint}", params={"path": path}, cookies=cookies,
                )
                assert response.status_code == (200 if member else 403)
            checked = check_chat_file_links(config, "alice", link)
            assert (checked == link) is member
            if not member:
                assert "file unavailable: outside your workspace" in checked

    @pytest.mark.parametrize("case,status", [
        ("home", 200), ("group", 200), ("other_group", 403),
        ("linked", 200), ("shared_file", 200), ("talk", 403),
        ("prefix", 403), ("escape", 403), ("missing", 404),
        ("directory", 400),
    ])
    async def test_route_and_scheduler_verdicts_agree(self, chat_client, case, status):
        import istota.webui.app as mod
        from istota.webui.chat_files import check_chat_file_links

        config = mod._config
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Shared")
            db.create_group(conn, "team", kind="group", display_name="Team", created_by="alice")
            db.add_group_member(conn, "team", "alice", added_by="alice")
            db.create_group(conn, "other", kind="group", display_name="Other", created_by="bob")
            db.add_group_member(conn, "other", "bob", added_by="bob")
            db.add_user_resource(conn, "alice", "folder", "linked/notes", permissions="read")
            db.add_user_resource(conn, "alice", "shared_file", "linked/report.txt", permissions="read")
        paths = {
            "home": "/Users/alice/note.txt", "group": "/Groups/team/note.txt",
            "other_group": "/Groups/other/note.txt", "linked": "/linked/notes/note.txt",
            "shared_file": "/linked/report.txt", "talk": "/Talk/note.txt",
            "prefix": f"/Channels/{room.token}x/note.txt",
            "escape": "/linked/notes/escape.txt", "missing": "/linked/notes/missing.txt",
            "directory": "/linked/notes",
        }
        for name, path in paths.items():
            if name in {"escape", "missing", "directory"}:
                continue
            target = config.workspace_path / path.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("sample")
        (config.workspace_path / "Channels" / room.token).mkdir()
        (config.workspace_path / "linked/notes/escape.txt").symlink_to(
            config.workspace_path / "Groups/other/note.txt",
        )
        cookies = await _login(chat_client, "alice")
        path = paths[case]
        for endpoint in ("files", "files/preview"):
            response = await chat_client.get(
                f"/istota/api/chat/{endpoint}", params={"path": path}, cookies=cookies,
            )
            assert response.status_code == status
        link = f"[note](/istota/api/chat/files?path={path})"
        assert (check_chat_file_links(config, "alice", link) == link) is (status == 200)


@_needs_web_deps
class TestChatFileMountSpelling:
    """ISSUE-1422: the paths a task sees begin with the workspace mount."""

    async def _both(self, client, cookies, path):
        """The download and the preview, by an already encoded `path` value."""
        return [
            await client.get(f"/istota/api/chat/{endpoint}?path={path}", cookies=cookies)
            for endpoint in ("files", "files/preview")
        ]

    async def test_an_own_file_opens(self, chat_client, tmp_path):
        from urllib.parse import quote

        _workspace_file(tmp_path, "alice", "a b.md", "hers\n")
        cookies = await _login(chat_client, "alice")
        spelled = f"{tmp_path}/mount/Users/alice/a b.md"
        doubled = f"{tmp_path}/mount//Users/alice//a b.md"
        for path in (quote(spelled, safe=""), quote(spelled), quote(doubled, safe="")):
            download, preview = await self._both(chat_client, cookies, path)
            assert (download.status_code, download.text) == (200, "hers\n")
            assert (preview.status_code, preview.json()["text"]) == (200, "hers\n")

    async def test_nothing_new_is_reached(self, chat_client, tmp_path):
        from urllib.parse import quote

        mount = tmp_path / "mount"
        _workspace_file(tmp_path, "alice", "own.txt", "hers\n")
        _workspace_file(tmp_path, "bob", "private.txt", "bob's data\n")
        sibling = tmp_path / "mount-other" / "Users" / "alice"
        sibling.mkdir(parents=True)
        (sibling / "x.txt").write_text("bob's data\n")
        (mount / "Users/alice/link.txt").symlink_to(mount / "Users/bob/private.txt")
        cookies = await _login(chat_client, "alice")

        def encoded(path):
            return quote(path, safe="")

        cases = [
            (encoded(f"{mount}/Users/bob/private.txt"), 403),
            (encoded(f"{mount}/Users/alice/../bob/private.txt"), 403),
            (f"{encoded(f'{mount}/Users/alice/')}%2E%2E%2Fbob%2Fprivate.txt", 403),
            (encoded(f"{mount}/../mount-other/Users/alice/x.txt"), 403),
            (encoded(f"{mount}-other/Users/alice/x.txt"), 403),
            (encoded(f"/{mount}/Users/alice/own.txt"), 403),
            (encoded(str(mount)), 403),
            (encoded(f"{mount}/Users/alice"), 400),
            (encoded(f"{mount}/Users/alice/link.txt"), 403),
            # Decoded once, this is a relative name with percent signs in it.
            (encoded(encoded(f"{mount}/Users/alice/own.txt")), 404),
            (encoded(encoded(f"{mount}/Users/bob/private.txt")), 404),
        ]
        for path, status in cases:
            for response in await self._both(chat_client, cookies, path):
                assert response.status_code == status, path
                assert "bob's data" not in response.text

    async def test_a_refusal_is_the_same_for_a_file_that_is_not_there(
        self, chat_client, tmp_path,
    ):
        from urllib.parse import quote

        _workspace_file(tmp_path, "bob", "private.txt", "bob's data\n")
        cookies = await _login(chat_client, "alice")
        present, absent = [
            [(r.status_code, r.text) for r in await self._both(
                chat_client, cookies, quote(f"{tmp_path}/mount/Users/{name}", safe=""),
            )]
            for name in ("bob/private.txt", "nobody/absent.txt")
        ]
        assert present == absent

    @pytest.mark.parametrize("kind", ["room", "group"])
    async def test_a_shared_folder_opens_for_current_members_only(
        self, chat_client, kind,
    ):
        import istota.webui.app as mod
        from istota.webui.chat_files import check_chat_file_links

        config = mod._config
        with db.get_db(config.db_path) as conn:
            if kind == "room":
                room = db.create_web_chat_room(conn, "alice", "Shared")
                path = f"/Channels/{room.token}/note.txt"
            else:
                db.create_group(
                    conn, "team", kind="group", display_name="Team", created_by="alice",
                )
                db.add_group_member(conn, "team", "alice", added_by="alice")
                path = "/Groups/team/note.txt"
        target = config.workspace_path / path.lstrip("/")
        target.parent.mkdir(parents=True)
        target.write_text("shared note")
        for user, status in (("alice", 200), ("bob", 403)):
            cookies = await _login(chat_client, user)
            for response in await self._both(chat_client, cookies, str(target)):
                assert response.status_code == status
                assert ("shared note" in response.text) is (status == 200)
        link = "[note](/istota/api/chat/files?path={})"
        assert check_chat_file_links(config, "alice", link.format(target)) == (
            link.format(path.replace("/", "%2F"))
        )
        assert check_chat_file_links(config, "bob", link.format(target)) == (
            "note (file unavailable: outside your workspace)"
        )
