"""Answering a parked question in any language on Talk (#1333).

Driven through `_process_poll_results`, the seam the poller and the signaling
drain share: the reply is classified before the poll's transaction, the offer
is re-checked inside it, and an approve or decline lands where a typed yes or
no would, with the same ack and the same exchange in the room.
"""

from __future__ import annotations

from istota import db

from . import test_talk_draft_replies as _talk
from .test_talk_draft_replies import _decisions, _poll, _rows, _task_count, _task_status

acks = _talk.acks
classifier = _talk.classifier
config = _talk.config
room = _talk.room

QUESTION_ID = 800


def _asked(config, room):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="book us a table", user_id="alice",
                                 source_type="talk", conversation_token=room.canonical)
        db.set_task_confirmation(conn, task_id, "Shall I book the table?")
        db.update_talk_response_id(conn, task_id, QUESTION_ID)
    return task_id


def _later_post(config, room):
    """A bot post after the question, which the poll's Talk cache holds."""
    with db.get_db(config.db_path) as conn:
        db.upsert_talk_messages(conn, room.talk_ref, [{
            "id": 850, "actorId": "istota", "actorType": "users",
            "actorDisplayName": "Istota", "message": "Heartbeat: disk at 91%",
            "messageType": "comment", "messageParameters": {},
            "timestamp": 1700000000,
        }])


class TestAFreeAnswer:
    async def test_an_approve_in_another_language_confirms_it(
        self, config, room, classifier, acks,
    ):
        parked = _asked(config, room)
        stub = classifier('{"answer": "approve"}')
        before = _task_count(config)

        created = await _poll(config, room, "tak, rezerwuj")

        assert created == [] and _task_count(config) == before
        assert stub.lock_free == [True], "the model is asked before the poll's transaction"
        assert _task_status(config, parked) == "pending"
        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == "Confirmed."
        exchange = _rows(config, "SELECT role, body FROM messages WHERE room_token = ? "
                                 "ORDER BY id", (room.canonical,))
        assert exchange[-2:] == [{"role": "user", "body": "tak, rezerwuj"},
                                 {"role": "system", "body": "Confirmed."}]
        (decision,) = _decisions(config)
        assert (decision["surface"], decision["answer"], decision["draft_id"]) == (
            "talk", "approve", None)

    async def test_a_decline_cancels_it(self, config, room, classifier, acks):
        parked = _asked(config, room)
        classifier('{"answer": "decline"}')

        created = await _poll(config, room, "nie, dzięki")

        assert created == []
        assert _task_status(config, parked) == "cancelled"
        assert [c.args[1] for c in acks.await_args_list] == ["Task cancelled."]

    async def test_other_is_an_ordinary_task(self, config, room, classifier, acks):
        parked = _asked(config, room)
        classifier('{"answer": "other"}')

        created = await _poll(config, room, "which restaurant?")

        assert len(created) == 1 and acks.await_args_list == []
        assert _task_status(config, parked) == "cancelled"

    async def test_a_reply_to_the_question_answers_it_after_a_later_post(
        self, config, room, classifier, acks,
    ):
        """Path A: the parent id rides from the pre-pass to the handler."""
        from unittest.mock import AsyncMock

        from istota.transport.talk.inbound import _process_poll_results

        from .test_talk_draft_replies import _msg

        parked = _asked(config, room)
        _later_post(config, room)
        classifier('{"answer": "approve"}')
        reply = {**_msg("tak, rezerwuj", 901), "parent": {"id": QUESTION_ID}}

        created = await _process_poll_results(
            config, AsyncMock(), [(room.talk_ref, [reply])], {room.talk_ref: 1},
            {room.talk_ref: "Alice"},
        )

        assert created == [] and _task_status(config, parked) == "pending"

    async def test_a_relay_hold_keeps_its_private_origin_check(
        self, config, room, classifier, acks, monkeypatch,
    ):
        """Negative control: the verdict reaches the same check a typed yes does."""
        from istota.relay.requests import RequestError

        parked = _asked(config, room)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET whatsapp_confirmation_request_id = 1 WHERE id = ?",
                         (parked,))

        def refuse(*args, **kwargs):
            raise RequestError("unsupported_origin")

        monkeypatch.setattr("istota.relay.relays.private_origin", refuse)
        classifier('{"answer": "approve"}')

        created = await _poll(config, room, "tak")

        assert created == [] and _task_status(config, parked) == "pending_confirmation"
        assert [c.args[1] for c in acks.await_args_list] == [
            "Confirm relay questions from a verified private conversation."]

    async def test_a_question_in_another_room_is_not_reached(
        self, config, room, classifier, acks,
    ):
        """Negative control, Path C: the classifier is not asked."""
        from .support.rooms import plain_talk_room

        with db.get_db(config.db_path) as conn:
            other = plain_talk_room(conn, "alice")
        elsewhere = _asked(config, other)
        stub = classifier('{"answer": "approve"}')

        created = await _poll(config, room, "sounds good")

        assert len(created) == 1 and stub.prompts == []
        assert _task_status(config, elsewhere) == "pending_confirmation"

    async def test_a_post_after_the_question_closes_it(self, config, room, classifier, acks):
        parked = _asked(config, room)
        _later_post(config, room)
        stub = classifier('{"answer": "approve"}')

        created = await _poll(config, room, "sounds good")

        assert len(created) == 1 and stub.prompts == []
        assert _task_status(config, parked) == "cancelled"
