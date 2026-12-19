"""Answering a parked question in any language on WhatsApp (#1333).

A question asked in the user's own chat is answered by the reply classifier
while it is still the last thing there, through the same batch entry point
both adapters call: the model is asked before `BEGIN IMMEDIATE`, the offer is
re-checked inside it, and the verdict lands where a typed YES or NO would.
"""

from __future__ import annotations

import pytest

from istota import db

from .support.rooms import plain_talk_room
from istota.transport.whatsapp.webhook import record_whatsapp_turn

from . import test_whatsapp_draft_replies as _wa
from .test_reply_offers import question_sent
from .test_whatsapp_draft_replies import (
    _apply, _decisions, _room_rows, _status, _task_count, _task_status, _text,
)

classifier = _wa.classifier
config = _wa.config
room = _wa.room
sent = _wa.sent
smtp = _wa.smtp
wa_config = _wa.wa_config


def _asked(config, text="book us a table", question="Shall I book the table?", *, sent=True):
    """A turn in the chat that parked on a question, as the scheduler leaves
    it: the user row carries the task, and the question's send came last."""
    with db.get_db(config.db_path) as conn:
        turn = record_whatsapp_turn(conn, config, "alice", text)
        db.set_task_confirmation(conn, turn.task_id, question)
    if sent:
        question_sent(config, turn.room_token, turn.task_id)
    return turn.task_id


def _ids(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [row[0] for row in conn.execute(sql, params)]


class TestAFreeAnswer:
    def test_an_approve_in_another_language_confirms_it(self, config, room, classifier, sent):
        parked = _asked(config)
        stub = classifier('{"answer": "approve"}')
        before = _task_count(config)

        (result,) = _apply(config, _text("tak, rezerwuj"))

        assert stub.lock_free == [True], "the model is asked before the batch's lock"
        assert result.disposition == "confirmation_answer"
        assert result.response_text == "Confirmed."
        assert _task_status(config, parked) == "pending"
        assert _task_count(config) == before, "an answer creates no task"
        assert [(r["role"], r["body"]) for r in _room_rows(config, room)[-2:]] == [
            ("user", "tak, rezerwuj"), ("system", "Confirmed.")]
        (decision,) = _decisions(config)
        assert (decision["rung"], decision["answer"], decision["draft_id"]) == (
            "classifier", "approve", None)
        assert _ids(config, "SELECT task_id FROM draft_answer_decisions") == [parked]
        assert _ids(config, "SELECT offer_kind FROM draft_answer_decisions") == ["confirmation"]

    def test_a_decline_cancels_it(self, config, room, classifier):
        parked = _asked(config)
        classifier('{"answer": "decline"}')

        (result,) = _apply(config, _text("nie, zostaw to"))

        assert (result.disposition, result.response_text) == (
            "confirmation_answer", "Task cancelled.")
        assert _task_status(config, parked) == "cancelled"

    def test_other_is_an_ordinary_task(self, config, room, classifier):
        parked = _asked(config)
        classifier('{"answer": "other"}')

        (result,) = _apply(config, _text("which restaurant was it again?"))

        assert result.disposition == "task" and result.task_id is not None
        assert _task_status(config, parked) == "cancelled", "the new turn moves on, as before"
        (decision,) = _decisions(config)
        assert decision["answer"] == "other"

    def test_an_exact_word_takes_the_exact_path_with_no_model(self, config, room, classifier):
        parked = _asked(config)
        stub = classifier()

        (result,) = _apply(config, _text("yes"))

        assert result.disposition == "confirmation_answer"
        assert _task_status(config, parked) == "pending"
        assert stub.prompts == [] and _decisions(config) == []

    def test_a_question_no_longer_last_is_not_asked_about(self, config, room, classifier):
        parked = _asked(config)
        with db.get_db(config.db_path) as conn:
            db.add_message(conn, room, role="system", body="Heartbeat: disk at 91%",
                           origin_surface="whatsapp")
        stub = classifier()

        (result,) = _apply(config, _text("sounds good"))

        assert result.disposition == "task" and stub.prompts == []
        assert _task_status(config, parked) == "cancelled"

    def test_an_answer_before_the_question_was_sent_is_a_task(self, config, room, classifier):
        """Negative control: the question never reached the phone, so an
        approving message is not its answer."""
        parked = _asked(config, sent=False)
        stub = classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("sounds good, go for whatever's best"))

        assert result.disposition == "task" and stub.prompts == []
        assert _task_status(config, parked) == "cancelled"

    def test_a_late_approve_is_refused_as_stale(self, config, room, classifier):
        parked = _asked(config)
        classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("tak", hours_ago=21))

        assert result.disposition == "confirmation_stale"
        assert _task_status(config, parked) == "pending_confirmation"
        (decision,) = _decisions(config)
        assert (decision["rung"], decision["answer"]) == ("stale", "approve")


class TestTheVerdictActsOnNothing:
    """Negative controls: a classifier approve that must change nothing."""

    def test_two_questions_open_are_listed(self, config, room, classifier):
        first = _asked(config, sent=False)
        with db.get_db(config.db_path) as conn:
            second = db.create_task(conn, prompt="older", user_id="alice",
                                    source_type="whatsapp", conversation_token=room)
            db.set_task_confirmation(conn, second, "Shall I send the invite?")
            db.add_message(conn, room, role="system", body="Shall I send the invite?",
                           origin_surface="whatsapp",
                           delivery_reference=f"private-confirmation:{second}:abc")
        question_sent(config, room, first)
        classifier('{"answer": "approve"}')
        before = _task_count(config)

        (result,) = _apply(config, _text("tak"))

        assert result.disposition == "answer_ambiguous"
        assert result.response_text.startswith("2 things are waiting for your confirmation")
        assert _task_status(config, first) == "pending_confirmation"
        assert _task_status(config, second) == "pending_confirmation"
        assert _task_count(config) == before
        (decision,) = _decisions(config)
        assert decision["rung"] == "ambiguous"

    def test_a_question_asked_in_another_room_is_not_reached(self, config, room, classifier):
        """Path C: the classifier is never asked, and the reply is a task."""
        with db.get_db(config.db_path) as conn:
            talk = plain_talk_room(conn, "alice")
            elsewhere = db.create_task(conn, prompt="post it", user_id="alice",
                                       source_type="talk", conversation_token=talk.canonical)
            db.set_task_confirmation(conn, elsewhere, "Shall I post it?")
        stub = classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("sounds good"))

        assert result.disposition == "task" and stub.prompts == []
        assert _task_status(config, elsewhere) == "pending_confirmation"

    def test_a_draft_and_a_question_are_listed_together(
        self, config, room, classifier, smtp,
    ):
        from .test_draft_answers import _held, _notice

        parked = _asked(config)
        task_id, draft_id = _held(config, room)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
        _notice(config, task_id)
        classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("jasne"))

        assert result.disposition == "answer_ambiguous"
        assert result.release_draft_id is None
        assert f"`#{parked}` Shall I book the table?" in result.response_text
        assert f"`#{draft_id}` → stranger@example.invalid" in result.response_text
        assert _task_status(config, parked) == "pending_confirmation"
        assert smtp == [] and _status(config, draft_id) == "pending"
        (decision,) = _decisions(config)
        assert decision["rung"] == "ambiguous"
        assert _ids(config, "SELECT offer_kind FROM draft_answer_decisions") == ["both"]


@pytest.mark.parametrize("answer", ['{"answer": "approve"}'])
def test_a_relay_hold_in_the_chat_keeps_its_private_origin_check(
    config, room, classifier, answer, monkeypatch,
):
    """A classifier approve reaches the same `_answer_in_private_chat` a
    typed yes does, so the relay hold's private-origin check still runs."""
    from istota.relay.requests import RequestError

    parked = _asked(config)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET whatsapp_confirmation_request_id = 1 WHERE id = ?",
                     (parked,))

    def refuse(*args, **kwargs):
        raise RequestError("unsupported_origin")

    monkeypatch.setattr("istota.relay.relays.private_origin", refuse)
    classifier(answer)

    (result,) = _apply(config, _text("tak"))

    assert result.response_text == "Confirm relay questions from a verified private conversation."
    assert _task_status(config, parked) == "pending_confirmation"
