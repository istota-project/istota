"""Answering a parked question in any language by SMS (#1333).

The SMS webhook classifies a free answer to the chat's own question before it
takes `BEGIN IMMEDIATE`, and the verdict keeps SMS's gates: it may decline
anything it reaches and approve only what `weak_surface_may_approve` allows.
"""

from __future__ import annotations

import asyncio

import pytest

from istota import db
from istota.config import UserConfig
from istota.transport.sms.providers._types import SmsSendResult

from .test_reply_offers import question_sent
from .test_sms_core import _adapter, _config, _handle, _inbound, _providers
from .test_talk_draft_replies import _Classifier


@pytest.fixture
def config(tmp_path):
    cfg = _config(tmp_path)
    cfg.users["bob"] = UserConfig()
    return cfg


@pytest.fixture
def classifier(monkeypatch, config):
    def install(*answers):
        stub = _Classifier(config.db_path, *answers)
        monkeypatch.setattr("istota.executor.build_narrow_completer", stub)
        return stub
    return install


def _asked(config, question="May I delete the old backups?"):
    """An SMS turn that parked on its own question, nothing after it."""
    from istota.transport.sms.webhook import record_sms_turn

    with db.get_db(config.db_path) as conn:
        turn = record_sms_turn(conn, config, "alice", "clean up the backups")
        db.set_task_confirmation(conn, turn.task_id, question)
    question_sent(config, turn.room_token, turn.task_id, surface="sms")
    return turn.task_id, turn.room_token


def _send(config, text, ident=1):
    calls: list[str] = []

    def send(req):
        calls.append(req.text)
        return SmsSendResult(f"opaque-{ident}", "accepted", 1)

    result = asyncio.run(_handle(config, _providers(_adapter(send)), _inbound(
        provider_message_id=f"m-{ident}", provider_event_id=f"e-{ident}", text=text,
    )))
    return result, calls


def _status(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id).status


def _decisions(config):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT surface, rung, answer, task_id, offer_kind FROM draft_answer_decisions")]


class TestAFreeAnswer:
    def test_a_decline_in_another_language_cancels_it(self, config, classifier):
        parked, _room = _asked(config)
        stub = classifier('{"answer": "decline"}')

        result, calls = _send(config, "nie, zostaw")

        assert stub.lock_free == [True], "the model is asked before the webhook's lock"
        assert result.disposition == "confirmation_answer"
        assert calls == ["Task cancelled."]
        assert _status(config, parked) == "cancelled"
        assert _decisions(config) == [{"surface": "sms", "rung": "classifier",
                                       "answer": "decline", "task_id": parked,
                                       "offer_kind": "confirmation"}]

    def test_an_approve_on_its_own_question_confirms_it(self, config, classifier):
        parked, _room = _asked(config)
        classifier('{"answer": "approve"}')

        result, calls = _send(config, "tak, usuń")

        assert result.disposition == "confirmation_answer" and calls == ["Confirmed."]
        assert _status(config, parked) == "pending"

    def test_other_is_an_ordinary_task(self, config, classifier):
        parked, _room = _asked(config)
        classifier('{"answer": "other"}')

        result, _calls = _send(config, "which ones are old?")

        assert result.disposition == "task" and result.task_id is not None
        assert _status(config, parked) == "cancelled"

    def test_an_exact_word_asks_no_model(self, config, classifier):
        parked, _room = _asked(config)
        stub = classifier()

        result, _calls = _send(config, "YES")

        assert result.disposition == "confirmation_answer"
        assert _status(config, parked) == "pending" and stub.prompts == []


class TestTheVerdictActsOnNothing:
    def test_an_approve_on_a_relay_hold_is_refused(self, config, classifier):
        """Negative control: SMS never approves a relay-held question, and a
        classifier approve is no way round that."""
        from .test_phone_room_web import _relay_held
        from istota.transport.sms.webhook import record_sms_turn

        with db.get_db(config.db_path) as conn:
            room = record_sms_turn(conn, config, "alice", "first", record_only=True).room_token
            held = _relay_held(conn, config, token=room, source_type="sms", name="a")
            # As the scheduler leaves an SMS-origin park: the turn is the last row.
            db.add_message(conn, room, role="user", body="post it", origin_surface="sms",
                           task_id=held)
            before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
        question_sent(config, room, held, surface="sms")
        stub = classifier('{"answer": "approve"}')

        result, calls = _send(config, "tak, wyślij")

        assert len(stub.prompts) == 1, "the question was offered, so this tests the gate"
        assert result.disposition == "confirmation_refused"
        assert calls == [
            "This needs approval on the web, in Talk or in WhatsApp. It's in your notifications."]
        assert _status(config, held) == "pending_confirmation"
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before
