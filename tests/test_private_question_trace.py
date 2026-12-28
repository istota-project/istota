"""Who reads the question a turn parked on.

A task in a shared room asks its owner in private (`private_replies.park_about`).
The room's own record of the turn says only that approval was asked for: the
stored gate entry holds fixed text, and a trace stored before that is cut to the
same text for every reader but the task's owner.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota import confirmations, db, scheduler
from istota.agent.events import PRIVATE_RELAY_TOOL_DESCRIPTION
from istota.commands import CommandContext, cmd_export, cmd_more, cmd_steer
from istota.events import EventWriter
from istota.relay import requests
from istota.rooms import policy as room_policy
from istota.rooms import private_replies
from istota.scheduler import process_one_task

from .test_private_park_card import _held_post
from .test_web_chat import _login, _make_config, _needs_web_deps, _patch_app

MARKER = "the blue folder"
QUESTION = f"I need your confirmation before sending {MARKER} to Ana. Reply yes or no."
ACTION = f"Send {MARKER}"
ANSWER = "Done, that is taken care of."

#: Every kind the scheduler's park gives a gate entry: the authorization holds
#: it knows, a question the model asks in prose or declares, a guest proposal.
KINDS = (*scheduler._AUTHORIZATION_KINDS, "prose", "declared", "guest")


@pytest.fixture
def config(tmp_path):
    (tmp_path / "mount").mkdir()
    config = _make_config(tmp_path)
    config.temp_dir = tmp_path / "temp"
    config.scheduler.event_log_enabled = True
    _patch_app(config)
    return config


@pytest.fixture
def mod(config):
    import istota.webui.app as mod
    return mod


@pytest.fixture
def rooms(config):
    with db.get_db(config.db_path) as conn:
        shared = db.create_web_chat_room(conn, "alice", "Family").token
        db.add_web_room_member(conn, shared, "bob")
        private = db.create_web_chat_room(conn, "alice", "general").token
    return SimpleNamespace(shared=shared, private=private)


def _task(config, room, **kw):
    with db.get_db(config.db_path) as conn:
        ident = db.create_task(conn, user_id="alice", source_type="web", output_target="web",
                               prompt="sort it out", conversation_token=room,
                               audience="principals", **kw)
        db.add_message(conn, room, role="user", body="sort it out", origin_surface="web",
                       task_id=ident, author_user_id="alice")
    return ident


def _run(config, result, trace, *, before=None):
    def execute(task, *args, event_writer=None, **kwargs):
        if event_writer is not None:
            event_writer.emit("text_delta", {"text": result})
        if before is not None:
            before(task)
        return True, result, None, json.dumps(trace)

    with (patch("istota.scheduler.execute_task", side_effect=execute),
          patch("istota.notifications.delivery.send_notification", return_value=True)):
        process_one_task(config)


def _hold(config, kind):
    def hold(task):
        with db.get_db(config.db_path) as conn:
            requests._store_request(
                conn, actor_user_id="alice", task_id=task.id, request_key="k", kind=kind,
                recipient_user_id="alice", text=QUESTION, service_body=QUESTION,
                template_body=None, provider="room", binding_fingerprint="x",
                preview=QUESTION, origin={"surface": "web"}, destination={},
            )
    return hold


def _declare(config):
    def declare(task):
        from istota.executor import task_deferred_dir
        path = task_deferred_dir(config, task)
        path.mkdir(parents=True, exist_ok=True)
        (path / f"task_{task.id}_confirmation_ask.json").write_text(
            json.dumps([{"action": ACTION}]))
    return declare


def _park(config, room, kind):
    kw, before, said = {}, None, QUESTION
    if kind == "declared":
        before = _declare(config)
    elif kind == "guest":
        with db.get_db(config.db_path) as conn:
            room_policy.ensure_policy(conn, room)
            kw["guest_participant_id"] = db.upsert_room_participant(
                conn, room_token=room, kind="guest", surface="talk", surface_ref="guest/1",
                display_name="Carol")
    elif kind != "prose":
        before, said = _hold(config, kind), f"Waiting for approval of {MARKER}."
    ident = _task(config, room, **kw)
    _run(config, said, [{"type": "text", "text": f"I will ask about {MARKER}, 40 EUR."},
                        {"type": "tool", "text": "Listed files"},
                        {"type": "text", "text": said}], before=before)
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, ident)
    assert task.status == "pending_confirmation"
    assert MARKER in task.confirmation_prompt
    return task


def _answer(config, ident):
    """The approval's re-run, whatever each kind does to its own object."""
    with db.get_db(config.db_path) as conn:
        db.confirm_task(conn, ident)
        db.relabel_task_events_kind(conn, ident, "confirmation", "confirmed")
        db.delete_task_events_by_kind(conn, ident, "done")
        conn.execute("UPDATE whatsapp_skill_requests SET state='approved' WHERE origin_task_id=?",
                     (ident,))
    _run(config, ANSWER, [{"type": "tool", "text": "Did it"}, {"type": "text", "text": ANSWER}])
    with db.get_db(config.db_path) as conn:
        task = db.get_task(conn, ident)
    assert task.status == "completed", task.error
    return task


def _everything(mod, reader, room):
    """Each payload that carries a turn's steps to a reader of the room."""
    return {
        "history": mod._chat_room_messages(reader, room, 50),
        "all": mod._chat_aggregate_messages(reader, "all", 50, None),
        "stream": mod._room_events_batch(reader, 0),
    }


def _gates(payload):
    return [s for m in payload["messages"] for s in m.get("segments") or []
            if s["kind"] == "gate"]


def _stored_before(config, room, *, user="alice"):
    """A completed turn whose trace still holds the question it asked."""
    with db.get_db(config.db_path) as conn:
        ident = db.create_task(conn, user_id=user, source_type="web", output_target="web",
                               prompt="sort it out", conversation_token=room,
                               audience="principals")
        db.add_message(conn, room, role="user", body="sort it out", origin_surface="web",
                       task_id=ident, author_user_id=user)
        db.update_task_status(conn, ident, "running")
        db.update_task_status(conn, ident, "completed", result=ANSWER, execution_trace=json.dumps([
            {"type": "text", "text": "Looked at the folder."},
            {"type": "tool", "text": "Listed files", "raw": "ls"},
            {"type": "text", "text": f"May I send Ana {MARKER}, with 40 EUR in it?"},
            {"type": "tool", "text": f"Ask to send {MARKER}",
             "raw": f"istota-skill sensitive_actions ask '{ACTION}'"},
            {"type": "gate", "text": QUESTION, "action": ACTION, "outcome": "approved"},
            {"type": "tool", "text": "Did it"},
            {"type": "text", "text": ANSWER},
        ]))
        db.add_message(conn, room, role="assistant", body=ANSWER, origin_surface="web",
                       task_id=ident)
    return ident


# ---------------------------------------------------------------------------
# What the park stores
# ---------------------------------------------------------------------------


@_needs_web_deps
class TestTheStoredTrace:
    @pytest.mark.parametrize("kind", KINDS)
    def test_a_private_park_stores_fixed_text(self, config, mod, rooms, kind):
        task = _park(config, rooms.shared, kind)
        gate = json.loads(task.execution_trace)[-1]
        assert gate["type"] == "gate" and gate["text"] == confirmations.PRIVATE_GATE_TEXT
        # A hold's preview quotes a message, so its card shows all of it.
        previewed = kind in scheduler._AUTHORIZATION_KINDS
        assert gate.get("preview", False) is previewed
        with db.get_db(config.db_path) as conn:
            (frame,) = db.get_task_events(conn, task.id, 0, kinds=("confirmation",))
        assert frame["payload"].get("preview", False) is previewed
        action = gate.pop("action", None)
        assert (action, confirmations.declared_action(task)) == (
            (ACTION, ACTION) if kind == "declared" else (None, None))
        kept = json.loads(task.execution_trace)
        kept[-1].pop("action", None)
        assert MARKER not in json.dumps(kept)
        # The question is in the owner's private room, whole.
        with db.get_db(config.db_path) as conn:
            (row,) = conn.execute("SELECT body FROM messages WHERE room_token=? AND role='system'",
                                  (rooms.private,)).fetchall()
        assert MARKER in row["body"]
        for payload in _everything(mod, "bob", rooms.shared).values():
            assert MARKER not in json.dumps(payload)

    @pytest.mark.parametrize("kind", [k for k in KINDS if k != "guest"])
    def test_the_answered_turn_shows_that_approval_was_asked_for(
        self, config, mod, rooms, kind,
    ):
        task = _park(config, rooms.shared, kind)
        _answer(config, task.id)
        for reader in ("alice", "bob"):
            seen = _everything(mod, reader, rooms.shared)
            # The declared action is the owner's record of what they approved.
            action = {"action": ACTION} if (reader, kind) == ("alice", "declared") else {}
            assert _gates(seen["history"]) == [
                {"kind": "gate", "text": confirmations.PRIVATE_GATE_TEXT,
                 "outcome": "approved", **action}]
        for payload in seen.values():
            text = json.dumps(payload)
            assert ANSWER in text and MARKER not in text

    def test_the_steps_stay_and_the_text_between_them_goes(self, config, rooms):
        task = _park(config, rooms.shared, "prose")
        assert json.loads(task.execution_trace) == [
            {"type": "tool", "text": "Listed files"},
            {"type": "gate", "text": confirmations.PRIVATE_GATE_TEXT,
             "asked": private_replies.question_key(task.confirmation_prompt)},
        ]

    def test_a_question_asked_in_a_private_room_is_stored_whole(self, config, rooms):
        task = _park(config, rooms.private, "prose")
        assert json.loads(task.execution_trace)[-1] == {"type": "gate", "text": QUESTION}

    def test_a_relay_hold_stores_no_gate(self, config):
        """A relay question or room post parks through `park_question`."""
        with db.get_db(config.db_path) as conn:
            _shared, _private, ident = _held_post(conn, config)
            task = db.get_task(conn, ident)
        assert task.status == "pending_confirmation" and task.execution_trace is None

    def test_the_owner_reads_the_open_question_in_the_shared_room(self, config, mod, rooms):
        """The card under it approves, so it shows what it approves."""
        _park(config, rooms.shared, "prose")
        (turn,) = [m for m in mod._chat_room_messages("alice", rooms.shared, 50)["messages"]
                   if m.get("confirmation")]
        assert turn["text"] == QUESTION
        assert turn["segments"][-1] == {"kind": "gate", "text": QUESTION}


# ---------------------------------------------------------------------------
# What a stored trace gives each reader
# ---------------------------------------------------------------------------


@_needs_web_deps
class TestAStoredQuestion:
    def test_a_member_reads_that_approval_was_asked_for(self, config, mod, rooms):
        _stored_before(config, rooms.shared)
        seen = _everything(mod, "bob", rooms.shared)
        for payload in seen.values():
            text = json.dumps(payload)
            assert ANSWER in text and MARKER not in text
        (turn,) = [m for m in seen["history"]["messages"] if m["role"] == "assistant"]
        assert turn["segments"] == [
            {"kind": "tool", "text": "Listed files"},
            {"kind": "tool", "text": PRIVATE_RELAY_TOOL_DESCRIPTION},
            {"kind": "gate", "text": confirmations.PRIVATE_GATE_TEXT, "outcome": "approved"},
            {"kind": "tool", "text": "Did it"},
            {"kind": "text", "text": ANSWER},
        ]

    def test_an_admin_member_reads_the_same(self, config, mod, rooms):
        config.admin_users = {"bob"}
        _stored_before(config, rooms.shared)
        for payload in _everything(mod, "bob", rooms.shared).values():
            assert MARKER not in json.dumps(payload)

    def test_the_owner_keeps_the_question(self, config, mod, rooms):
        _stored_before(config, rooms.shared)
        for payload in _everything(mod, "alice", rooms.shared).values():
            assert QUESTION in json.dumps(payload)

    async def test_more_and_export(self, config, rooms):
        ident = _stored_before(config, rooms.shared)

        async def run(command, user, room, args=""):
            with db.get_db(config.db_path) as conn:
                return await command(CommandContext(
                    config=config, user_id=user, surface="web", args=args, conn=conn,
                    conversation_token=room))

        # The reply of a command in the shared room is the room's to read.
        for reply in (await run(cmd_more, "alice", rooms.shared, str(ident)),
                      await self._admin_more(config, run, ident)):
            assert confirmations.PRIVATE_GATE_TEXT in reply and MARKER not in reply
        assert QUESTION in await run(cmd_more, "alice", rooms.private, str(ident))
        assert "Exported" in await run(cmd_export, "bob", rooms.shared)
        exports = [p.read_text() for p in config.workspace_path.rglob("*") if p.is_file()]
        assert any(ANSWER in text for text in exports)
        assert not any(MARKER in text for text in exports)

    async def _admin_more(self, config, run, ident):
        with db.get_db(config.db_path) as conn:
            own = db.create_web_chat_room(conn, "bob", "general").token
        config.admin_users = {"bob"}
        return await run(cmd_more, "bob", own, str(ident))


# ---------------------------------------------------------------------------
# The task's own events
# ---------------------------------------------------------------------------


@_needs_web_deps
class TestTheTaskEvents:
    @pytest.mark.parametrize("answered", [False, True])
    def test_only_the_owner_gets_the_question(self, config, mod, rooms, answered):
        task = _park(config, rooms.shared, "declared")
        if answered:
            with db.get_db(config.db_path) as conn:
                db.relabel_task_events_kind(conn, task.id, "confirmation", "confirmed")
        kind = "confirmed" if answered else "confirmation"
        own = mod._load_task_events(task.id, 0, "alice")
        assert {"text_delta", kind} <= {e["kind"] for e in own}
        (event,) = [e for e in own if e["kind"] == kind]
        assert event["payload"]["prompt"] == QUESTION
        assert event["payload"].get("approval_action") == ACTION
        others = mod._load_task_events(task.id, 0, "bob")
        assert MARKER not in json.dumps(others)
        (event,) = [e for e in others if e["kind"] == kind]
        assert event["payload"] == {"prompt": confirmations.PRIVATE_GATE_TEXT}

    def test_progress_text_follows_the_setting_that_puts_model_text_in_it(
        self, config, mod, rooms,
    ):
        ident = _task(config, rooms.shared)
        EventWriter(ident, str(config.db_path)).emit("progress_text", {"text": "retrying"})
        assert len(mod._load_task_events(ident, 0, "bob")) == 1
        config.scheduler.progress_show_text = True
        assert mod._load_task_events(ident, 0, "bob") == []
        assert len(mod._load_task_events(ident, 0, "alice")) == 1

    @pytest.mark.parametrize("admin_view", [False, True])
    async def test_a_steer_note_is_its_senders_alone(self, config, mod, rooms, admin_view):
        """The words of a note are in two events: the preview when it is sent,
        and the step when the model gets it."""
        ident = _task(config, rooms.shared)
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, ident, "running")
            reply = await cmd_steer(CommandContext(
                config=config, user_id="alice", surface="web", args=MARKER, conn=conn,
                conversation_token=rooms.shared))
        assert "Steering" in reply
        EventWriter(ident, str(config.db_path)).emit("steer", {"text": MARKER})
        own = [e for e in mod._load_task_events(ident, 0, "alice") if MARKER in str(e["payload"])]
        assert [e["kind"] for e in own] == ["progress_text", "steer"]
        assert mod._load_task_events(ident, 0, "bob", admin_view=admin_view) == []
        stored = json.dumps([{"type": "tool", "text": "ls"}, {"type": "steer", "text": MARKER}])
        assert json.loads(confirmations.trace_for_others(stored)) == [
            {"type": "tool", "text": "ls"},
        ]

    async def test_an_admin_over_the_routes(self, config, mod, rooms):
        from httpx import ASGITransport, AsyncClient

        config.admin_users = {"bob"}
        task = await asyncio.to_thread(_park, config, rooms.shared, "prose")
        async with AsyncClient(transport=ASGITransport(app=mod.app),
                               base_url="https://example.com") as client:
            with patch.object(mod, "_user_is_web_admin", return_value=True):
                bob = await _login(client, "bob")
                for path in (f"chat/tasks/{task.id}/events", f"chat/tasks/{task.id}/stream",
                             f"admin/tasks/{task.id}/events"):
                    resp = await client.get(f"/istota/api/{path}", cookies=bob)
                    assert resp.status_code == 200, path
                    assert confirmations.PRIVATE_GATE_TEXT in resp.text, path
                    assert MARKER not in resp.text, path


def test_the_declared_ask_step_names_no_action():
    from istota.agent.events import _describe_tool_use, _tool_invocation
    call = {"command": f"istota-skill sensitive_actions ask '{ACTION}'",
            "description": f"Ask to send {MARKER}"}
    assert _describe_tool_use("Bash", call) == PRIVATE_RELAY_TOOL_DESCRIPTION
    assert _tool_invocation("Bash", call) is None
