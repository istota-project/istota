"""Answering a held mail notice by reply on WhatsApp (#1316, stage 6).

`handle_whatsapp_batch` classifies the first reply after an open offer in the
user's own chat before it takes `BEGIN IMMEDIATE`, resolving the sender read
only, and re-checks the offer inside the transaction. A discard runs there; a
send comes out on `release_draft_id` and is released by
`deliver_event_responses` after the commit, its ack sent under
`draft-answer:<message id>` and mirrored into the room once. Driven through
the batch, the entry point both the Cloud route and the Baileys worker call.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.mail import drafts
from istota.transport.whatsapp import baileys_protocol as proto, identity
from istota.transport.whatsapp.webhook import deliver_event_responses, handle_whatsapp_batch

from .support import i18n_polish
from .test_draft_answers import _held, _notice
from .test_draft_notices import wa_config as _wa_config_fixture
from .test_private_replies import ALICE_JID, _phone_room, sent as _sent_fixture
from .test_talk_draft_replies import SENT_ID, _Classifier, _lock_free
from istota.mail import send as mail_send
from istota.mail.send import Sent

BAILEYS = db.WHATSAPP_BAILEYS_PROVIDER
GROUP = "120363000000000001@g.us"
INBOX_COPY = "/Users/alice/inbox/whatsapp_0123456789abcdef.jpg"
wa_config = _wa_config_fixture
sent = _sent_fixture


@pytest.fixture
def config(wa_config):
    wa_config.email.enabled = True
    wa_config.email.smtp_host = "smtp.example.invalid"
    wa_config.email.bot_email = "istota@example.invalid"
    return wa_config


@pytest.fixture
def room(config):
    with db.get_db(config.db_path) as conn:
        return _phone_room(conn)


@pytest.fixture
def offer(config, room):
    """A finished task that held one draft, and its notice in the chat's room."""
    task_id, draft_id = _held(config, room)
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
    mails: list[dict] = []

    def smtp_backend(cfg, sender, mail):
        mails.append({"to": ", ".join(mail.to), "lock_free": _lock_free(config.db_path)})
        return Sent(SENT_ID, None, "saved")

    # The send seam's SMTP backend: release, the gate above it, is real.
    monkeypatch.setitem(mail_send._BACKENDS, "smtp", smtp_backend)
    return mails


def _stamp(hours_ago: float = 0.0) -> int:
    return int((datetime.now(timezone.utc) - timedelta(hours=hours_ago)).timestamp())


def _text(text, message_id="M1", *, hours_ago=0.0, jid=ALICE_JID):
    return proto.inbound_event({
        "message_id": message_id, "jid": jid, "message_type": "text", "text": text,
        "timestamp": _stamp(hours_ago),
    })


def _image(text, message_id="M1"):
    event = proto.inbound_event({
        "message_id": message_id, "jid": ALICE_JID, "message_type": "image",
        "text": text, "media_name": "0123456789abcdef0123456789abcdef.jpg",
        "timestamp": _stamp(),
    })
    return dataclasses.replace(event, media=dataclasses.replace(
        event.media, staged_path=INBOX_COPY, attached_for_user="alice", error=None,
    ))


def _group(text, message_id="G1"):
    return proto.inbound_event({
        "message_id": message_id, "jid": GROUP, "group": True,
        "sender_jid": ALICE_JID, "sender_lid": "", "mentions_bot": True,
        "mentions": [], "message_type": "text", "text": text,
        "username": "Alice", "reply_to_message_id": None, "timestamp": _stamp(),
    })


def _apply(config, *events):
    with db.get_db(config.db_path) as conn:
        return handle_whatsapp_batch(conn, config, list(events), provider=BAILEYS)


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
    """A question asked in the chat, which a bare yes or no answers."""
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="book us a table", user_id="alice",
                                 source_type="whatsapp", conversation_token=room)
        db.set_task_confirmation(conn, task_id, "Shall I book the table?")
    return task_id


def _task_status(config, task_id):
    return _rows(config, "SELECT status FROM tasks WHERE id = ?", (task_id,))[0]["status"]


def _room_rows(config, room):
    return _rows(config, "SELECT role, body, delivery_reference FROM messages "
                         "WHERE room_token = ? ORDER BY id", (room,))


class TestAnApprove:
    async def test_it_sends_after_the_commit_and_creates_no_task(
        self, config, room, offer, classifier, smtp, sent,
    ):
        stub = classifier('{"answer": "approve"}')
        before = _task_count(config)

        (result,) = _apply(config, _text("tak, wyślij"))

        assert stub.lock_free == [True], "the model is asked before the batch's lock"
        assert result.disposition == "draft_approved"
        assert result.release_draft_id == offer and result.task_id is None
        assert _task_count(config) == before
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING, \
            "nothing is sent inside the batch's transaction"

        await deliver_event_responses(config, [result])

        (mail,) = smtp
        assert mail["lock_free"] and mail["to"] == "stranger@example.invalid"
        assert _status(config, offer) == drafts.STATUS_SENT
        ack = f"Sent #{offer} to stranger@example.invalid (+1 bcc) (`{SENT_ID}`)."
        assert [request.text for request in sent] == [ack.replace("`", "")]
        (ledger,) = _rows(config, "SELECT logical_key FROM sent_whatsapp "
                                  "WHERE logical_key NOT LIKE 'private-reply:%'")
        assert ledger["logical_key"] == "draft-answer:M1"
        assert _room_rows(config, room)[-2:] == [
            {"role": "user", "body": "tak, wyślij", "delivery_reference": None},
            {"role": "system", "body": ack,
             "delivery_reference": "whatsapp-draft-answer:alice:draft-answer:M1"},
        ]
        assert _decisions(config) == [{
            "user_id": "alice", "room_token": room, "surface": "whatsapp",
            "message_ref": "M1", "rung": "classifier", "answer": "approve",
            "draft_id": offer}]

    async def test_a_retried_delivery_sends_once_and_mirrors_once(
        self, config, room, offer, classifier, smtp, sent,
    ):
        classifier('{"answer": "approve"}')
        (result,) = _apply(config, _text("send it"))

        await deliver_event_responses(config, [result])
        await deliver_event_responses(config, [result])

        assert len(smtp) == 1 and len(sent) == 1
        mirrored = [row for row in _room_rows(config, room)
                    if row["delivery_reference"] == "whatsapp-draft-answer:alice:draft-answer:M1"]
        assert len(mirrored) == 1


class TestADiscard:
    async def test_it_discards_in_the_transaction_and_creates_no_task(
        self, config, room, offer, classifier, smtp, sent,
    ):
        classifier('{"answer": "decline"}')
        before = _task_count(config)

        (result,) = _apply(config, _text("no, don't send it"))

        ack = f"Discarded #{offer}. Nothing was sent to stranger@example.invalid (+1 bcc)."
        assert result.disposition == "draft_discarded" and result.release_draft_id is None
        assert (result.response_text, result.response_logical_key) == (ack, "draft-answer:M1")
        assert _status(config, offer) == drafts.STATUS_DISCARDED
        assert _task_count(config) == before
        assert [(r["role"], r["body"]) for r in _room_rows(config, room)[-2:]] == [
            ("user", "no, don't send it"), ("system", ack)]

        await deliver_event_responses(config, [result])

        assert smtp == [] and [request.text for request in sent] == [ack]
        assert len([r for r in _room_rows(config, room) if r["body"] == ack]) == 1


@pytest.fixture
def polish(config):
    with db.get_db(config.db_path) as conn:
        i18n_polish.reads_polish(conn)
        i18n_polish.seed(conn)


class TestAPolishReader:
    async def test_the_discard_ack_and_its_room_row_are_polish(
        self, config, room, offer, classifier, smtp, sent, polish,
    ):
        classifier('{"answer": "decline"}')

        (result,) = _apply(config, _text("nie, nie wysyłaj"))

        ack = f"Odrzucono #{offer}. Nic nie zostało wysłane do stranger@example.invalid (+1 UDW)."
        assert result.disposition == "draft_discarded" and result.response_text == ack
        assert _status(config, offer) == drafts.STATUS_DISCARDED
        assert [(r["role"], r["body"]) for r in _room_rows(config, room)[-2:]] == [
            ("user", "nie, nie wysyłaj"), ("system", ack)]

        await deliver_event_responses(config, [result])

        assert [request.text for request in sent] == [ack]

    async def test_the_send_report_is_polish(
        self, config, room, offer, classifier, smtp, sent, polish,
    ):
        classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("tak, wyślij"))

        assert (result.release_recipients, result.release_language) == (
            "stranger@example.invalid (+1 UDW)", "pl")

        await deliver_event_responses(config, [result])

        ack = f"Wysłano #{offer} do stranger@example.invalid (+1 UDW) (`{SENT_ID}`)."
        assert [request.text for request in sent] == [ack.replace("`", "")]
        assert _room_rows(config, room)[-1]["body"] == ack


class TestAReplyThatIsATask:
    @pytest.mark.parametrize("answer", ['{"answer": "other"}', "not json at all"])
    def test_other_or_a_failed_call_becomes_a_task(
        self, config, room, offer, classifier, smtp, answer,
    ):
        stub = classifier(answer)

        (result,) = _apply(config, _text("can you change the subject first?"))

        assert result.disposition == "task" and result.task_id is not None
        assert len(stub.prompts) == 1
        assert _status(config, offer) == drafts.STATUS_PENDING
        (decision,) = _decisions(config)
        assert (decision["answer"], decision["draft_id"]) == ("other", offer)

    def test_only_the_first_message_in_a_batch_is_classified(
        self, config, room, offer, classifier, smtp,
    ):
        stub = classifier('{"answer": "other"}')

        results = _apply(config, _text("thanks", "M1"), _text("send it", "M2"))

        assert [r.disposition for r in results] == ["task", "task"]
        assert len(stub.prompts) == 1 and "thanks" in stub.prompts[0]
        assert _status(config, offer) == drafts.STATUS_PENDING

    def test_the_second_message_after_the_notice_is_not_classified(
        self, config, room, offer, classifier, smtp,
    ):
        stub = classifier('{"answer": "other"}')
        _apply(config, _text("can you change the subject first?", "M1"))

        (result,) = _apply(config, _text("ok, send it", "M2"))

        assert result.disposition == "task" and len(stub.prompts) == 1
        assert _status(config, offer) == drafts.STATUS_PENDING

    def test_an_offer_closed_meanwhile_is_rechecked_in_the_transaction(
        self, config, room, offer, classifier, smtp,
    ):
        def discarded_from_the_bell():
            with db.get_db(config.db_path) as conn:
                drafts.discard(conn, offer, by="bell")

        classifier('{"answer": "approve"}', during=discarded_from_the_bell)

        (result,) = _apply(config, _text("send it"))

        assert result.disposition == "task" and result.release_draft_id is None
        (decision,) = _decisions(config)
        assert (decision["answer"], decision["draft_id"]) == ("approve", None)

    def test_the_setting_off_asks_no_model(self, config, room, offer, classifier, smtp):
        config.email.draft_reply_answers = False
        stub = classifier()

        (result,) = _apply(config, _text("send it"))

        assert result.disposition == "task" and stub.prompts == []
        assert _decisions(config) == []

    @pytest.mark.parametrize("build", [
        lambda: _text("!help"), lambda: _text("HELP"), lambda: _image("send it"),
        lambda: _group("send it"),
    ], ids=["command", "keyword", "attachment", "group"])
    def test_these_are_never_classified(self, config, room, offer, classifier, smtp, build):
        stub = classifier()

        _apply(config, build())

        assert stub.prompts == [] and _decisions(config) == []
        assert _status(config, offer) == drafts.STATUS_PENDING


class TestTheSenderIsResolvedReadOnly:
    def test_a_bootstrap_row_is_not_latched_by_the_lookup(self, config):
        with db.get_db(config.db_path) as conn:
            db.reset_whatsapp_identity(conn, "alice")
            event = _text("send it")
            assert identity.bound_user(conn, event.from_user, provider=BAILEYS) is None
            assert db.get_whatsapp_binding(conn, "alice").jid in (None, "")

    def test_a_sender_who_would_latch_gets_no_verdict(
        self, config, room, offer, classifier, smtp, monkeypatch,
    ):
        with db.get_db(config.db_path) as conn:
            db.reset_whatsapp_identity(conn, "alice")
        seen = []
        real = identity.bound_user

        def spy(conn, who, *, provider):
            answer = real(conn, who, provider=provider)
            with db.get_db(config.db_path) as probe:
                seen.append((answer, db.get_whatsapp_binding(probe, "alice").jid))
            return answer

        monkeypatch.setattr(identity, "bound_user", spy)
        stub = classifier()

        (result,) = _apply(config, _text("send it"))

        assert seen == [(None, None)] or seen == [(None, "")]
        assert stub.prompts == [] and result.disposition == "task"
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").jid == ALICE_JID, \
                "the transaction latches as before"


class TestALateTurn:
    async def test_an_approve_is_refused_as_stale(
        self, config, room, offer, classifier, smtp, sent,
    ):
        classifier('{"answer": "approve"}')

        (result,) = _apply(config, _text("send it", hours_ago=21))

        assert result.disposition == "confirmation_stale"
        assert result.release_draft_id is None
        await deliver_event_responses(config, [result])
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING
        assert "have not acted on it" in sent[0].text
        (decision,) = _decisions(config)
        assert (decision["rung"], decision["answer"]) == ("stale", "approve")


class TestACollisionWithAParkedQuestion:
    async def test_both_are_listed_and_nothing_acts(
        self, config, room, offer, classifier, smtp, sent,
    ):
        parked = _park(config, room)
        classifier('{"answer": "approve"}')
        before = _task_count(config)

        (result,) = _apply(config, _text("yes"))

        assert result.disposition == "answer_ambiguous"
        assert result.release_draft_id is None and _task_count(config) == before
        listing = result.response_text
        assert listing.startswith("2 things are waiting for your answer")
        assert f"`#{parked}` Shall I book the table?" in listing
        assert f"`#{offer}` → stranger@example.invalid" in listing
        assert _task_status(config, parked) == "pending_confirmation"
        await deliver_event_responses(config, [result])
        assert smtp == [] and _status(config, offer) == drafts.STATUS_PENDING
        (decision,) = _decisions(config)
        assert (decision["rung"], decision["answer"]) == ("ambiguous", "approve")
