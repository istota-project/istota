"""`!retry` and `!resume` of a task asked for on WhatsApp (#1385).

Each case goes in through the decoder and `handle_whatsapp_batch`, runs the
command through `deliver_event_responses`, and takes the queued copy through
`process_one_task`, so what is asserted is the message the adapter is handed.
"""

# ruff: noqa: F811 - the fixtures are imported from the group suite
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import pytest

from istota import db
from istota.commands import retry_task
from istota.rooms import scopes
from istota.skills._loader import load_skill_index
from istota.scheduler import process_one_task
from istota.transport.registry import make_registry
from istota.transport.whatsapp import WhatsAppTransport
from istota.transport.whatsapp.webhook import (
    deliver_event_responses,
    handle_whatsapp_batch,
    normalize_payload,
)

from .test_whatsapp_delivery import _bind, _config, _FakeClient
from .test_whatsapp_groups import (  # noqa: F401 - pytest fixtures used by name
    ALICE_JID,
    BOB_JID,
    GROUP,
    GUEST_JID,
    _apply,
    _direct,
    _message,
    _room,
    _roster,
    _rows,
    _task,
    config,
    group,
    sent,
)
from .test_whatsapp_webhook import _text_payload

_TRACE = json.dumps([{"type": "tool", "text": "Read the log", "raw": "cat backup.log"}])


def _end(config, task_id, status="failed"):
    """The first run ends, and its notice has already used the task's own key
    in the send ledger."""
    task = _task(config, task_id)
    asyncio.run(WhatsAppTransport(config).deliver(
        task.conversation_token, "That did not work.", task=task))
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE tasks SET status = ?, execution_trace = ? WHERE id = ?",
            (status, _TRACE, task_id),
        )


def _command(config, event):
    """One typed command, answered as the bridge answers it."""
    (result,) = _apply(config, event)
    assert result.disposition == "command"
    asyncio.run(deliver_event_responses(config, [result]))


def _copy_of(config, task_id):
    rows = _rows(config, "SELECT id FROM tasks WHERE parent_task_id = ?", (task_id,))
    return _task(config, rows[0]["id"]) if rows else None


def _answer_with(monkeypatch, text):
    seen = []

    def fake_exec(task, *_args, **_kwargs):
        seen.append(task)
        return (True, text, None, None)

    monkeypatch.setattr("istota.scheduler.execute_task", fake_exec)
    return seen


def _withheld(config, task):
    index = load_skill_index(config.skills_dir)
    with db.get_db(config.db_path) as conn:
        return (scopes.reach_for_task(conn, task, skill_index=index).withheld,
                scopes.all_scopes(index))


class TestInThePrivateChat:
    @pytest.mark.parametrize("verb, status", [
        ("!retry", "failed"), ("!retry", "cancelled"), ("!resume", "failed"),
    ])
    def test_the_answer_comes_to_the_chat(
        self, config, sent, monkeypatch, verb, status,
    ):
        (asked,) = _apply(config, _direct("check the backup"))
        _end(config, asked.task_id, status)

        _command(config, _direct(verb, message_id="D2"))

        copy = _copy_of(config, asked.task_id)
        assert copy is not None, sent[-1].text
        assert ("cat backup.log" in copy.prompt) is (verb == "!resume")
        assert (sent[-1].to, f"as #{copy.id}" in sent[-1].text) == (ALICE_JID, True)

        _answer_with(monkeypatch, "The backup is fine.")
        assert process_one_task(config, user_id="alice") == (copy.id, True)

        assert (sent[-1].to, sent[-1].text) == (ALICE_JID, "The backup is fine.")
        assert _rows(config, "SELECT status FROM sent_whatsapp WHERE logical_key = ?",
                     (f"task-result:{copy.id}",)) == [{"status": "accepted"}]
        # Question and answer, as the first run's: the clean words, one row each.
        assert _rows(config, "SELECT room_token, role, body, author_user_id FROM messages "
                     "WHERE task_id = ? ORDER BY id", (copy.id,)) == [
            {"room_token": copy.conversation_token, "role": "user",
             "body": "check the backup", "author_user_id": "alice"},
            {"room_token": copy.conversation_token, "role": "assistant",
             "body": "The backup is fine.", "author_user_id": None},
        ]


class TestOnTheCloudAdapter:
    @pytest.fixture
    def cloud(self, tmp_path, monkeypatch):
        config = _config(tmp_path)
        client = _FakeClient()
        monkeypatch.setattr(
            "istota.transport.whatsapp.client.make_client", lambda _config: client,
        )
        return config, client

    def _receive(self, config, **message):
        with db.get_db(config.db_path) as conn:
            return handle_whatsapp_batch(
                conn, config, normalize_payload(config, _text_payload(**message)))

    def test_the_command_opens_the_window_its_answer_is_sent_in(self, cloud, monkeypatch):
        config, client = cloud
        _bind(config, window=timedelta(hours=30))
        (asked,) = self._receive(config, message_id="wamid.ask", text="check the backup")
        _end(config, asked.task_id)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE whatsapp_user_bindings SET "
                         "last_user_message_at = datetime('now', '-30 hours')")

        results = self._receive(config, message_id="wamid.retry", text="!retry")
        asyncio.run(deliver_event_responses(config, results))
        copy = _copy_of(config, asked.task_id)
        assert copy is not None, client.requests[-1].text
        _answer_with(monkeypatch, "The backup is fine.")
        assert process_one_task(config) == (copy.id, True)

        assert client.requests[-1].text == "The backup is fine."
        assert _rows(config, "SELECT status, send_kind FROM sent_whatsapp "
                     "WHERE logical_key = ?", (f"task-result:{copy.id}",)) == [
            {"status": "accepted", "send_kind": "service"}]


    def test_asked_elsewhere_after_the_window_closed_it_is_kept_in_the_room(
        self, cloud, monkeypatch,
    ):
        config, client = cloud
        _bind(config)
        (asked,) = self._receive(config, message_id="wamid.ask", text="check the backup")
        _end(config, asked.task_id)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE whatsapp_user_bindings SET "
                         "last_user_message_at = datetime('now', '-30 hours')")
            outcome = retry_task(conn, config, "alice", db.get_task(conn, asked.task_id),
                                 surface="web")
        before = len(client.requests)
        _answer_with(monkeypatch, "The backup is fine.")
        assert process_one_task(config) == (outcome.new_task_id, True)

        assert len(client.requests) == before
        assert _rows(config, "SELECT status FROM sent_whatsapp WHERE logical_key = ?",
                     (f"task-result:{outcome.new_task_id}",)) == [{"status": "window_closed"}]
        assert _rows(config, "SELECT body FROM messages WHERE task_id = ? "
                     "AND role = 'assistant'", (outcome.new_task_id,)) == [
            {"body": "The backup is fine."}]


class TestInAGroup:
    def test_the_answer_goes_to_the_group_and_the_command_reply_does_not(
        self, group, sent, monkeypatch,
    ):
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=BOB_JID))
        _end(group, asked.task_id)

        _command(group, _message("!retry", sender=BOB_JID, message_id="M2"))

        copy = _copy_of(group, asked.task_id)
        assert copy is not None, sent[-1].text
        assert sent[-1].to == BOB_JID
        assert (copy.user_id, copy.conversation_token, copy.is_group_chat) == (
            "bob", _room(group), True)
        _answer_with(monkeypatch, "At seven.")
        assert process_one_task(group, user_id="bob") == (copy.id, True)
        assert (sent[-1].to, sent[-1].text) == (GROUP, "At seven.")

    def test_a_member_cannot_run_another_members_task(self, group, sent):
        group.admin_users = {"operator"}
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=BOB_JID))
        _end(group, asked.task_id)

        _command(group, _message("!retry", message_id="M2"))
        assert "No failed or cancelled task" in sent[-1].text
        _command(group, _message(f"!retry #{asked.task_id}", message_id="M3"))
        assert "belongs to another user" in sent[-1].text
        _command(group, _direct(f"!resume #{asked.task_id}", message_id="D3"))
        assert "belongs to another user" in sent[-1].text

        assert _copy_of(group, asked.task_id) is None

    @pytest.mark.parametrize("verb", ["!retry", "!resume"])
    def test_a_guests_turn_the_host_runs_again_keeps_the_guests_reach(
        self, group, sent, verb,
    ):
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=GUEST_JID))
        first = _task(group, asked.task_id)
        assert first.guest_participant_id is not None
        _end(group, asked.task_id)

        _command(group, _message(verb, message_id="M2"))

        copy = _copy_of(group, asked.task_id)
        assert copy.guest_participant_id == first.guest_participant_id
        withheld, every = _withheld(group, copy)
        assert withheld == every
        assert _rows(group, "SELECT author_user_id, author_participant_id FROM messages "
                     "WHERE task_id = ?", (copy.id,)) == [
            {"author_user_id": None, "author_participant_id": first.guest_participant_id}]

    def test_a_guests_own_command_runs_nothing(self, group, sent):
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=GUEST_JID))
        _end(group, asked.task_id)

        (result,) = _apply(group, _message("!retry", sender=GUEST_JID, message_id="M2"))

        assert result.disposition != "command"
        assert _copy_of(group, asked.task_id) is None

    def test_a_member_who_left_cannot_answer_into_the_group(self, group, sent):
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=BOB_JID))
        _end(group, asked.task_id)
        _apply(group, _roster([ALICE_JID, GUEST_JID]))

        _command(group, _direct(f"!retry #{asked.task_id}", sender=BOB_JID, message_id="D2"))

        assert "no longer in" in sent[-1].text
        assert _copy_of(group, asked.task_id) is None

    def test_a_member_who_only_removed_the_room_from_the_web_can(self, group, sent):
        (asked,) = _apply(group, _message("Istota, when is the dinner?", sender=BOB_JID))
        _end(group, asked.task_id)
        with db.get_db(group.db_path) as conn:
            db.drop_web_room_member(conn, _room(group), "bob")

        _command(group, _message("!retry", sender=BOB_JID, message_id="M2"))

        assert _copy_of(group, asked.task_id) is not None, sent[-1].text

    @pytest.mark.parametrize("state", ["off", "archived"])
    def test_a_group_that_gets_no_answer_gets_no_run(self, group, sent, state):
        """The answer would be dropped, so the refusal says so instead."""
        (asked,) = _apply(group, _message("Istota, when is the dinner?"))
        _end(group, asked.task_id)
        if state == "off":
            _apply(group, _message("!istota off", message_id="M2"))
        else:
            with db.get_db(group.db_path) as conn:
                db.set_room_archived(conn, _room(group), True)

        _command(group, _direct(f"!retry #{asked.task_id}", message_id="D2"))

        assert ("switched off" if state == "off" else "archived") in sent[-1].text
        assert _copy_of(group, asked.task_id) is None


def test_asked_from_the_web_the_answer_still_goes_to_whatsapp(config, sent):
    """`POST /chat/tasks/{id}/retry` calls this with `surface="web"`."""
    from istota.transport.routing import resolve_delivery_plan

    (asked,) = _apply(config, _direct("check the backup"))
    _end(config, asked.task_id)
    with db.get_db(config.db_path) as conn:
        outcome = retry_task(conn, config, "alice", db.get_task(conn, asked.task_id),
                             surface="web")
    assert not isinstance(outcome, str), outcome
    copy = _task(config, outcome.new_task_id)
    plan = resolve_delivery_plan(config, copy, make_registry(config))
    assert [d.surface for d in plan] == ["whatsapp"]
