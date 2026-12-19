"""Answering a held mail notice by reply on Talk (#1316, stage 5).

The poll classifies the first reply after an open offer before it opens its
transaction (`_classify_replies_ahead`), and `handle_offer_reply`
re-checks the offer inside it. Driven through the real seam,
`_process_poll_results` with its own connection: no model call and no SMTP
send runs while the poll holds the write lock, an approve or discard creates
no task, and a reply while a question is also parked in the room lists
both and acts on neither.
"""

from __future__ import annotations

import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from istota import db
from istota.mail import drafts
from istota.transport.talk.inbound import _process_poll_results

from .support import i18n_polish
from .support.rooms import plain_talk_room
from .test_draft_answers import NOTICE_TALK_ID, _held, _notice
from .test_draft_notices import _talk_config
from istota.mail import send as mail_send
from istota.mail.send import Sent

SENT_ID = "<sent@test.invalid>"


def _lock_free(db_path) -> bool:
    """Whether a second connection can take the write lock with no wait."""
    probe = sqlite3.connect(db_path, timeout=0)
    try:
        probe.execute("BEGIN IMMEDIATE")
        probe.rollback()
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        probe.close()


class _Classifier:
    """Stands in for `executor.build_narrow_completer`; each call probes the lock."""

    def __init__(self, db_path, *answers, during=None):
        self.db_path = db_path
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.lock_free: list[bool] = []
        self.during = during

    def __call__(self, config, **kwargs):
        def completer(prompt):
            self.prompts.append(prompt)
            self.lock_free.append(_lock_free(self.db_path))
            if self.during is not None:
                self.during()
            return self.answers.pop(0)
        return completer


@pytest.fixture
def config(db_path, tmp_path):
    cfg = _talk_config(db_path, tmp_path)
    cfg.email.enabled = True
    cfg.email.smtp_host = "smtp.example.invalid"
    cfg.email.bot_email = "istota@example.invalid"
    return cfg


@pytest.fixture
def room(config):
    with db.get_db(config.db_path) as conn:
        return plain_talk_room(conn, "alice")


@pytest.fixture
def offer(config, room):
    """A finished task that held one draft, and its notice in the room."""
    task_id, draft_id = _held(config, room.canonical, source_type="talk")
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
    _notice(config, task_id)
    return draft_id


@pytest.fixture
def classifier(monkeypatch, config):
    def install(*answers, during=None):
        stub = _Classifier(config.db_path, *answers, during=during)
        monkeypatch.setattr("istota.executor.build_narrow_completer", stub)
        return stub
    return install


@pytest.fixture
def smtp(monkeypatch, config):
    sent: list[dict] = []

    def smtp_backend(cfg, sender, mail):
        sent.append({"to": ", ".join(mail.to), "lock_free": _lock_free(config.db_path)})
        return Sent(SENT_ID, None, "saved")

    # The send seam's SMTP backend: release, the gate above it, is real.
    monkeypatch.setitem(mail_send._BACKENDS, "smtp", smtp_backend)
    return sent


@pytest.fixture
def acks(monkeypatch):
    client = MagicMock()
    client.send_message = AsyncMock()
    monkeypatch.setattr("istota.transport.talk.inbound.get_talk_client", lambda config: client)
    return client.send_message


def _msg(text, mid):
    return {"id": mid, "actorId": "alice", "actorType": "users", "actorDisplayName": "Alice",
            "message": text, "messageType": "comment", "messageParameters": {},
            "timestamp": 1700000000}


async def _poll(config, room, *texts, first_id=901):
    messages = [_msg(text, first_id + i) for i, text in enumerate(texts)]
    token = room.talk_ref
    return await _process_poll_results(
        config, AsyncMock(), [(token, messages)], {token: 1}, {token: "Alice"},
    )


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params)]


def _status(config, draft_id):
    with db.get_db(config.db_path) as conn:
        return drafts.get(conn, draft_id).status


def _task_count(config):
    return _rows(config, "SELECT COUNT(*) AS n FROM tasks")[0]["n"]


def _decisions(config):
    return _rows(config, "SELECT user_id, room_token, surface, message_ref, rung, answer, "
                         "draft_id FROM draft_answer_decisions ORDER BY id")


def _park(config, room):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="book us a table", user_id="alice",
                                 source_type="talk", conversation_token=room.canonical)
        db.set_task_confirmation(conn, task_id, "Shall I book the table?")
    return task_id


def offer_notice(config):
    (row,) = _rows(config, "SELECT id FROM messages WHERE delivery_reference LIKE "
                           "'private-draft_review:%'")
    return row["id"]


def _task_status(config, task_id):
    return _rows(config, "SELECT status FROM tasks WHERE id = ?", (task_id,))[0]["status"]


class TestAnApprove:
    async def test_it_sends_after_the_poll_commits_and_creates_no_task(
        self, config, room, offer, classifier, smtp, acks,
    ):
        stub = classifier('{"answer": "approve"}')
        before = _task_count(config)

        created = await _poll(config, room, "tak, wyślij")

        assert created == []
        assert _task_count(config) == before
        assert stub.lock_free == [True], "the model is asked before the poll's transaction"
        (sent,) = smtp
        assert sent["lock_free"], "the release runs after the poll's commit"
        assert sent["to"] == "stranger@example.invalid"
        assert _status(config, offer) == drafts.STATUS_SENT
        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == f"Sent #{offer} to stranger@example.invalid (+1 bcc) (`{SENT_ID}`)."
        assert _decisions(config) == [{
            "user_id": "alice", "room_token": room.canonical, "surface": "talk",
            "message_ref": "901", "rung": "classifier", "answer": "approve",
            "draft_id": offer}]
        exchange = _rows(config, "SELECT role, body, author_user_id FROM messages "
                                 "WHERE room_token = ? ORDER BY id", (room.canonical,))
        assert exchange[-2:] == [
            {"role": "user", "body": "tak, wyślij", "author_user_id": "alice"},
            {"role": "system", "body": ack, "author_user_id": None},
        ]


class TestADiscard:
    async def test_it_discards_in_the_transaction_and_creates_no_task(
        self, config, room, offer, classifier, smtp, acks,
    ):
        classifier('{"answer": "decline"}')
        before = _task_count(config)

        created = await _poll(config, room, "no, don't send it")

        assert created == [] and _task_count(config) == before
        assert smtp == []
        assert _status(config, offer) == drafts.STATUS_DISCARDED
        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == (f"Discarded #{offer}. Nothing was sent to "
                       "stranger@example.invalid (+1 bcc).")
        assert [d["answer"] for d in _decisions(config)] == ["decline"]


@pytest.fixture
def polish(config):
    with db.get_db(config.db_path) as conn:
        i18n_polish.reads_polish(conn)
        i18n_polish.seed(conn)


class TestAPolishReader:
    async def test_the_send_report_is_polish(
        self, config, room, offer, classifier, smtp, acks, polish,
    ):
        classifier('{"answer": "approve"}')

        await _poll(config, room, "tak, wyślij")

        assert _status(config, offer) == drafts.STATUS_SENT
        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == f"Wysłano #{offer} do stranger@example.invalid (+1 UDW) (`{SENT_ID}`)."

    async def test_the_discard_ack_is_polish(
        self, config, room, offer, classifier, smtp, acks, polish,
    ):
        classifier('{"answer": "decline"}')

        await _poll(config, room, "nie")

        assert _status(config, offer) == drafts.STATUS_DISCARDED
        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == (f"Odrzucono #{offer}. Nic nie zostało wysłane do "
                       "stranger@example.invalid (+1 UDW).")

    async def test_the_not_waiting_ack_is_polish(
        self, config, room, offer, classifier, smtp, acks, polish, monkeypatch,
    ):
        # The discard refused inside the transaction, as when the draft left
        # pending between the re-check and the write.
        def refuse(conn, draft_id, *, by):
            raise drafts.DraftError("not pending")

        monkeypatch.setattr(drafts, "discard", refuse)
        classifier('{"answer": "decline"}')

        await _poll(config, room, "nie")

        (ack,) = [c.args[1] for c in acks.await_args_list]
        assert ack == f"Szkic #{offer} już nie czeka."


class TestAReplyThatIsATask:
    @pytest.mark.parametrize("answer", ['{"answer": "other"}', "not json at all"])
    async def test_other_or_a_failed_call_becomes_a_task(
        self, config, room, offer, classifier, smtp, acks, answer,
    ):
        stub = classifier(answer)

        created = await _poll(config, room, "can you change the subject first?")

        assert len(created) == 1 and len(stub.prompts) == 1
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING
        assert acks.await_args_list == []
        (decision,) = _decisions(config)
        assert (decision["answer"], decision["draft_id"]) == ("other", offer)

    async def test_only_the_first_message_in_a_batch_is_classified(
        self, config, room, offer, classifier, smtp,
    ):
        stub = classifier('{"answer": "other"}')

        created = await _poll(config, room, "thanks", "send it")

        assert len(created) == 2
        assert len(stub.prompts) == 1 and "thanks" in stub.prompts[0]
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING

    async def test_the_second_message_after_the_notice_is_not_classified(
        self, config, room, offer, classifier, smtp,
    ):
        stub = classifier('{"answer": "other"}')
        await _poll(config, room, "can you change the subject first?")

        created = await _poll(config, room, "ok, send it", first_id=950)

        assert len(created) == 1 and len(stub.prompts) == 1
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING

    async def test_an_offer_closed_meanwhile_is_rechecked_in_the_transaction(
        self, config, room, offer, classifier, smtp, acks,
    ):
        def released_from_the_bell():
            with db.get_db(config.db_path) as conn:
                drafts.discard(conn, offer, by="bell")

        classifier('{"answer": "approve"}', during=released_from_the_bell)

        created = await _poll(config, room, "send it")

        assert len(created) == 1
        assert smtp == [] and acks.await_args_list == []
        (decision,) = _decisions(config)
        assert (decision["answer"], decision["draft_id"]) == ("approve", None)

    async def test_the_setting_off_asks_no_model(self, config, room, offer, classifier, smtp):
        config.email.draft_reply_answers = False
        stub = classifier()

        created = await _poll(config, room, "send it")

        assert len(created) == 1 and stub.prompts == []
        assert _status(config, offer) == drafts.STATUS_PENDING and _decisions(config) == []

    async def test_a_command_is_not_classified(self, config, room, offer, classifier, smtp):
        stub = classifier()
        await _poll(config, room, "!help")
        assert stub.prompts == [] and _status(config, offer) == drafts.STATUS_PENDING

    async def test_a_command_after_the_notice_closes_the_offer(
        self, config, room, offer, classifier, smtp, fake_talk,
    ):
        # `!drafts` lists every held mail; "send 40" after it answers that
        # listing, not the notice, though the command left no room row.
        stub = classifier('{"answer": "approve"}')
        await _poll(config, room, "!drafts")

        assert _rows(config, "SELECT 1 FROM messages WHERE room_token = ? AND id > ?",
                     (room.canonical, offer_notice(config))) == [], \
            "the command wrote no room row; only the Talk cache saw it"

        created = await _poll(config, room, f"send {offer}", first_id=950)

        assert len(created) == 1 and stub.prompts == []
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING

    async def test_a_reply_older_than_the_notice_answers_nothing(
        self, config, room, offer, classifier, smtp,
    ):
        # Typed before the notice was posted, polled after it was recorded.
        stub = classifier('{"answer": "approve"}')

        created = await _poll(config, room, "sure", first_id=NOTICE_TALK_ID - 50)

        assert len(created) == 1 and stub.prompts == []
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING


class TestACollisionWithAParkedQuestion:
    async def test_both_are_listed_and_nothing_acts(
        self, config, room, offer, classifier, smtp, acks,
    ):
        parked = _park(config, room)
        classifier('{"answer": "approve"}')
        before = _task_count(config)

        created = await _poll(config, room, "yes")

        assert created == [] and _task_count(config) == before
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING
        assert _task_status(config, parked) == "pending_confirmation"
        (listing,) = [c.args[1] for c in acks.await_args_list]
        assert listing.startswith("2 things are waiting for your answer")
        assert f"`#{parked}` Shall I book the table?" in listing
        assert f"`#{offer}` → stranger@example.invalid" in listing
        (decision,) = _decisions(config)
        assert (decision["rung"], decision["answer"]) == ("ambiguous", "approve")
