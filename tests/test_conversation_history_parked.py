"""An answer that asked for approval stays in the conversation it was part of.

A park moves the answer to a gate entry of the task's trace. The history
readers used to take a turn off its result alone, so the answer that was
approved, and every turn whose question closed without a yes, was gone from the
next task's prompt while the room's transcript still showed it.
"""

import json
from dataclasses import replace

import pytest

from istota import commands, confirmations, db
from istota.config import Config
from istota.relay import requests
from istota.context import _triage_older_messages, format_context_for_prompt
from istota.executor import (
    _detect_notification_reply, _ensure_reply_parent_in_history, _notification_text,
)

ROOM = "general"
WHY = "Shutters lose light on the skylights. Want me to order the blinds?"


@pytest.fixture
def config(tmp_path):
    db.init_db(tmp_path / "istota.db")
    return Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp")


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        db.register_room(c, ROOM, "alice", origin="web")
        yield c


@pytest.fixture(params=["messages", "tasks"])
def store(request, monkeypatch):
    """Both history readers, whichever the room would have used."""
    monkeypatch.setattr(db, "_messages_caught_up", lambda *a, **k: request.param == "messages")
    return request.param


def _gate(text, outcome=None, **extra):
    return {"type": "gate", "text": text, **({"outcome": outcome} if outcome else {}), **extra}


def _turn(conn, prompt, *gates, result=None, status="completed", ts="2026-09-01 10:00:00",
          room=ROOM, source_type="web", trace=None, **columns):
    """One task and the rows its room holds; a park that closed has no answer row."""
    ident = db.create_task(conn, prompt=prompt, user_id="alice", source_type=source_type,
                           conversation_token=room)
    entries = [{"type": "tool", "text": "Read a file"}, *gates]
    values = {
        "status": status, "result": result, "created_at": ts,
        "execution_trace": json.dumps(entries) if trace is None else trace,
        "confirmation_prompt": gates[-1]["text"] if gates else None, **columns,
    }
    conn.execute(f"UPDATE tasks SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                 (*values.values(), ident))
    db.add_message(conn, room, role="user", body=prompt, origin_surface="web", task_id=ident,
                   author_user_id="alice")
    if status == "completed" and result is not None:
        db.add_message(conn, room, role="assistant", body=result, origin_surface="web",
                       task_id=ident)
    return ident


def _shape(turns):
    return [(t.prompt, [(p.text, p.outcome) for p in t.parked], t.result) for t in turns]


class TestTheReaders:
    def test_an_approved_answer_comes_before_the_run_it_approved(self, conn, store):
        _turn(conn, "why not shutters?", _gate(WHY, "approved"), result="Ordered.")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [
            ("why not shutters?", [(WHY, "approved")], "Ordered."),
        ]

    @pytest.mark.parametrize("outcome", ["declined", "expired", "superseded"])
    def test_a_question_closed_without_a_yes_is_a_turn(self, conn, store, outcome):
        _turn(conn, "hello", result="Hi.", ts="2026-09-01 09:00:00")
        ident = _turn(conn, "why not shutters?", _gate(WHY, outcome), status="cancelled")
        _turn(conn, "bye", result="Bye.", ts="2026-09-01 11:00:00")
        history = db.get_conversation_history(conn, ROOM)
        assert _shape(history) == [
            ("hello", [], "Hi."),
            ("why not shutters?", [(WHY, outcome)], None),
            ("bye", [], "Bye."),
        ]
        assert history[1].id == ident

    def test_a_question_still_open_is_a_turn(self, conn, store):
        _turn(conn, "why not shutters?", _gate("Measure first?", "approved"), _gate(WHY),
              status="pending_confirmation")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [
            ("why not shutters?", [("Measure first?", "approved"), (WHY, "waiting")], None)]

    def test_a_task_that_parked_twice_keeps_both(self, conn, store):
        _turn(conn, "clean up", _gate("Delete A?", "approved"), _gate("Delete B?", "approved"),
              result="Both gone.")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [
            ("clean up", [("Delete A?", "approved"), ("Delete B?", "approved")], "Both gone."),
        ]

    def test_a_second_question_can_be_refused(self, conn, store):
        _turn(conn, "clean up", _gate("Delete A?", "approved"), _gate("Delete B?", "declined"),
              status="cancelled")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [
            ("clean up", [("Delete A?", "approved"), ("Delete B?", "declined")], None),
        ]

    def test_a_gate_stored_with_no_outcome_is_read(self, conn, store):
        _turn(conn, "one", _gate(WHY), result="Ordered.")
        _turn(conn, "two", _gate(WHY), status="cancelled", ts="2026-09-01 11:00:00")
        assert [t.parked[0].outcome for t in db.get_conversation_history(conn, ROOM)] == [
            "approved", "closed"]

    def test_a_run_that_failed_after_the_yes_keeps_the_answer(self, conn, store):
        _turn(conn, "one", _gate(WHY, "approved"), status="failed", error="boom")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [
            ("one", [(WHY, "approved")], None)]

    @pytest.mark.parametrize("columns", [
        {"status": "running"},
        {"status": "cancelled", "question_deleted": 1},
        {"status": "cancelled", "answer_deleted": 1},
        {"status": "cancelled", "private_park": 1},
        {"status": "cancelled", "guest_participant_id": 3},
        {"status": "cancelled", "execution_trace": None},
        {"status": "cancelled", "execution_trace": "not json"},
        {"status": "cancelled", "execution_trace": '["gate", 3, null]'},
    ])
    def test_these_are_no_turn(self, conn, store, columns):
        _turn(conn, "one", _gate(WHY, "superseded"), **columns)
        assert db.get_conversation_history(conn, ROOM) == []

    @pytest.mark.parametrize("gate", [
        _gate("To: Ana. Hello Ana.", "superseded", preview=True),
        _gate(confirmations.PRIVATE_GATE_TEXT, "superseded"),
    ])
    def test_a_preview_and_a_private_question_are_no_answer(self, conn, store, gate):
        _turn(conn, "one", gate, status="cancelled")
        _turn(conn, "two", {**gate, "outcome": "approved"}, result="Sent.")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [("two", [], "Sent.")]

    def test_what_is_left_out_takes_no_place_in_the_limit(self, conn, store):
        _turn(conn, "kept", result="Hi.", ts="2026-09-01 09:00:00")
        _turn(conn, "private", _gate(confirmations.PRIVATE_GATE_TEXT, "superseded"),
              status="cancelled")
        assert [t.prompt for t in db.get_conversation_history(conn, ROOM, limit=1)] == ["kept"]

    def test_the_excludes_hold(self, conn, store):
        ident = _turn(conn, "one", _gate(WHY, "declined"), status="cancelled")
        assert db.get_conversation_history(conn, ROOM, exclude_task_id=ident) == []
        assert db.get_conversation_history(conn, ROOM, exclude_source_types=["web"]) == []

    def test_an_older_hold_loses_its_preview_only(self, conn, store):
        ident = _turn(conn, "one", _gate(WHY, "approved"), _gate("To: Ana. Hello.", "approved"),
                      result="Sent.")
        requests._store_request(
            conn, actor_user_id="alice", task_id=ident, request_key="k", kind="purchase",
            recipient_user_id="alice", text="x", service_body="x", template_body=None,
            provider="room", binding_fingerprint="x", preview="To: Ana. Hello.",
            origin={"surface": "web"}, destination={}, task_may_have_ended=True)
        for _ in range(2):
            assert _shape(db.get_conversation_history(conn, ROOM)) == [
                ("one", [(WHY, "approved")], "Sent.")]
            conn.execute("UPDATE whatsapp_skill_requests SET preview = NULL")


class TestARoomOthersReadOrRead:
    """A question about a shared room is asked in private, and a trace stored
    before that rule holds it whole."""

    def _share(self, conn):
        db.add_room_member(conn, ROOM, "bob")

    def test_a_trace_stored_whole_gives_nothing(self, conn, store):
        self._share(conn)
        _turn(conn, "one", _gate(WHY, "approved"), result="Ordered.")
        _turn(conn, "two", _gate(WHY, "declined"), status="cancelled")
        assert _shape(db.get_conversation_history(conn, ROOM)) == [("one", [], "Ordered.")]

    def test_nor_for_a_turn_from_before_the_room_was_shared(self, conn, store):
        _turn(conn, "one", _gate(WHY, "approved"), result="Ordered.")
        self._share(conn)
        assert _shape(db.get_conversation_history(conn, ROOM)) == [("one", [], "Ordered.")]

    def test_nor_for_a_group_turn_of_an_unregistered_room(self, conn, store):
        ident = _turn(conn, "one", _gate(WHY, "approved"), result="Ordered.")
        conn.execute("UPDATE tasks SET is_group_chat = 1 WHERE id = ?", (ident,))
        assert _shape(db.get_conversation_history(conn, ROOM)) == [("one", [], "Ordered.")]


class TestWhatThePromptSays:
    def _turns(self, conn):
        _turn(conn, "why not shutters?", _gate(WHY, "approved"), result="Ordered.")
        _turn(conn, "and curtains?", _gate("Order curtains?", "superseded"), status="cancelled",
              ts="2026-09-01 11:00:00")
        return db.get_conversation_history(conn, ROOM)

    def test_the_answer_its_outcome_and_the_result_in_order(self, conn):
        text = format_context_for_prompt(self._turns(conn))
        assert text.index(WHY) < text.index("Ordered.") < text.index("Order curtains?")
        assert "approved by the user" in text
        assert "not approved" in text.split("and curtains?")[1]
        assert "not approved" not in text.split("and curtains?")[0]

    def test_a_long_answer_does_not_cut_the_result(self, conn):
        _turn(conn, "one", _gate("x" * 5000, "approved"), result="Ordered.")
        text = format_context_for_prompt(db.get_conversation_history(conn, ROOM), truncation=3000)
        assert "x" * 3000 + "...[truncated]" in text
        assert "Ordered." in text

    def test_a_failed_run_is_not_read_as_done(self, conn):
        _turn(conn, "one", _gate(WHY, "approved"), status="failed")
        text = format_context_for_prompt(db.get_conversation_history(conn, ROOM))
        assert "did not finish" in text

    def test_the_triage_reads_it(self, conn, config):
        seen = []

        def completer(prompt, *args, **kwargs):
            seen.append(prompt)
            return '{"relevant_ids": []}'

        _triage_older_messages("next", self._turns(conn), config, completer=completer)
        assert WHY in seen[0]
        assert "not approved" in seen[0]

    @pytest.mark.parametrize("render", [
        commands._format_history_markdown, commands._format_history_text])
    def test_an_export_holds_it(self, conn, render):
        text = render(self._turns(conn), "Istota")
        assert text.index(WHY) < text.index("Ordered.") < text.index("Order curtains?")
        assert "not approved" in text


class TestAReplyToIt:
    def _reply(self, conn, parent):
        cited = conn.execute("SELECT id FROM messages WHERE task_id = ?", (parent,)).fetchone()[0]
        ident = db.create_task(conn, prompt="ok", user_id="alice", source_type="web",
                               conversation_token=ROOM)
        return replace(db.get_task(conn, ident), reply_to_message_id=cited)

    def test_the_parent_is_put_in_history(self, conn, config):
        parent = _turn(conn, "one", _gate(WHY, "superseded"), status="cancelled")
        history, turn = _ensure_reply_parent_in_history(self._reply(conn, parent), [], config, conn)
        assert _shape(history) == [("one", [(WHY, "superseded")], None)]
        assert turn == history[0]

    def test_a_jobs_question_is_quoted(self, conn, config):
        parent = _turn(conn, "digest", _gate(WHY, "approved"), result="Ordered.",
                       source_type="scheduled")
        shown = _detect_notification_reply(self._reply(conn, parent), config, conn)
        text = _notification_text(shown, conn)
        assert text.index(WHY) < text.index("Ordered.")

    def test_a_long_question_leaves_room_for_the_note_and_the_result(self, conn, config):
        parent = _turn(conn, "digest", _gate("x" * 5000, "approved"), result="Ordered.",
                       source_type="scheduled")
        shown = _detect_notification_reply(self._reply(conn, parent), config, conn)
        text = _notification_text(shown, conn)
        assert "approved by the user" in text and text.endswith("Ordered.")
        assert len(text) < 2200

    def test_an_earlier_jobs_question_is_a_previous_task(self, conn):
        _turn(conn, "digest", _gate(WHY, "approved"), result="Ordered.", source_type="scheduled")
        _turn(conn, "digest", _gate(WHY, "declined"), status="cancelled",
              source_type="scheduled", ts="2026-09-01 11:00:00")
        assert _shape(db.get_previous_tasks(conn, ROOM)) == [
            ("digest", [(WHY, "approved")], "Ordered."),
            ("digest", [(WHY, "declined")], None),
        ]
