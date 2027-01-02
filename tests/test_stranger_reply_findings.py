"""Which mail of an account that answers strangers opens a finding (#1653).

Answering the person who wrote is what such an account is for. Mail to anybody else,
a share with the writer and mail on any other ground still opens one. Driven from the
poll through the send seam, or through the checkpoint a running task asks.
"""

from __future__ import annotations

import functools

import pytest

from istota import commands, db
from istota.mail import send, stranger_limits
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Outgoing
from tests.support import mail_sends
from tests.test_note_answers import _finish, _pass_on, _say, room  # noqa: F401 - fixture
from tests.test_stranger_mail_keepers import STRANGER, _stranger, cli, desk  # noqa: F401 - fixtures
from tests.test_unmonitored_mail import (  # noqa: F401 - fixtures
    BOT, DESK, PLUS, _answer, _approve, _fresh_volume_state, _poll, _rows, _task, config, kept,
    sender_pass,
)

THIRD = "jean@layton.example"


@pytest.fixture(autouse=True)
def _mail_has_a_size(monkeypatch):
    """As from the real backend. A mail without one is no send to the rules."""
    monkeypatch.setattr(mail_sends, "Sent", functools.partial(send.Sent, size=900))


def _findings(config):  # noqa: F811
    return [(row["path"], row["destination"]) for row in _rows(
        config, "SELECT path, destination FROM traffic_findings ORDER BY id")]


def _told(config):  # noqa: F811
    return len(_rows(config, "SELECT id FROM notifications WHERE dedup_key LIKE 'finding:%'"))


def _recorded(config, task_id):  # noqa: F811
    return {row["destination"]: row["named_by"] for row in _rows(
        config, "SELECT destination, named_by FROM task_traffic WHERE task_id = ?", (task_id,))}


def _while_running(config, task, *destinations, path="mail"):  # noqa: F811
    """What a run that sends it itself leaves behind."""
    checkpoint = Checkpoint(config, task)
    checkpoint.start()
    for destination in destinations:
        checkpoint.ask(Outgoing(path, destination))
        if path == "mail":
            checkpoint.done(path, destination, bytes_sent=900)
    checkpoint.close()


def _new_task(config, **fields):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, db.create_task(conn, prompt="Write to them.", user_id=DESK, **fields))


class TestTheAnswerToTheWriter:
    def test_a_first_and_a_later_mail_answered_after_the_run(self, desk):  # noqa: F811
        for n in (1, 2):
            (task_id,) = _stranger(desk, n)
            assert len(_answer(desk, task_id, mailed="Yes, until five.")) == 1
            assert _recorded(desk, task_id) == {STRANGER: "content"}
        assert [row["stranger_run"] for row in _rows(
            desk, "SELECT stranger_run FROM processed_emails ORDER BY id")] == ["first", "thread"]
        assert (_findings(desk), _told(desk)) == ([], 0)

    def test_sent_while_the_task_runs(self, desk):  # noqa: F811
        (task_id,) = _stranger(desk)
        _while_running(desk, _task(desk, task_id), STRANGER.upper())
        assert _recorded(desk, task_id) == {STRANGER: "content"}
        assert (_findings(desk), _told(desk)) == ([], 0)

    def test_a_mail_answered_by_its_number(self, desk, room, cli):  # noqa: F811
        _stranger(desk, proven=False)
        calling = _say(desk, room, "answer it")
        (mail,) = cli("alice", calling, "unanswered")["mails"]
        assert cli("alice", calling, "answer-filed", str(mail["number"]))["queued"] is True
        _finish(desk, calling)
        uid = int(_rows(desk, "SELECT email_id FROM processed_emails")[0]["email_id"])
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr("tests.test_unmonitored_mail._UID", [uid - 1])
            (task_id,) = _stranger(desk, proven=False)
        assert _rows(desk, "SELECT stranger_run, released_by FROM processed_emails") == [
            {"stranger_run": None, "released_by": "alice"}]
        assert len(_answer(desk, task_id, mailed="Yes, until five.")) == 1
        assert _recorded(desk, task_id) == {STRANGER: "content"}
        assert _findings(desk) == []

    @pytest.mark.parametrize("run_again", [False, True])
    def test_a_keepers_answer_and_a_mail_run_again(self, desk, room, run_again):  # noqa: F811
        """Neither has a row of the mail. The second note is about a copy."""
        (note,) = _stranger(desk)
        _answer(desk, note, mailed="We pass it on.")
        if run_again:
            with db.get_db(desk.db_path) as conn:
                original = db.get_task(conn, note)
                note = commands._create_retry_task(conn, original, original.prompt)
            assert len(_answer(desk, note, mailed="We pass it on.")) == 1
        calling = _say(desk, room)
        queued = _pass_on(desk, calling, note)["task_id"]
        _finish(desk, calling)
        # The words release the reply that is sent after the run, so that one is the user's.
        _while_running(desk, _task(desk, queued), STRANGER, THIRD)
        assert _recorded(desk, queued)[STRANGER] == "content"
        assert _findings(desk) == [("mail", THIRD)]


class TestAnybodyElse:
    @pytest.mark.parametrize("field", ["to", "cc", "bcc"])
    def test_a_third_address_beside_the_writer(self, desk, field):  # noqa: F811
        """Also the Reply-To of the mail, which is an address like any other here."""
        (task_id,) = _stranger(desk)
        to = {"to": (STRANGER,)}
        to[field] = (*to.get(field, ()), THIRD)
        with mail_sends.capture_sends():
            sent = send.deliver(
                desk, user_id=DESK, sender=send.bot_sender(desk.email), origin="user", limited=False,
                mail=send.OutboundMail(**to, subject="Re: Hours", body="Yes."), task_id=task_id)
        assert isinstance(sent, send.Sent)
        assert set(_recorded(desk, task_id)) == {STRANGER, THIRD}
        assert _findings(desk) == [("mail", THIRD)]
        assert _told(desk) == 1

    def test_whom_the_sender_put_in_cc(self, desk):  # noqa: F811
        (task_id,) = _poll(desk, sender=STRANGER, to=(PLUS,), cc=(THIRD,), auth=(sender_pass(STRANGER),),
                           message_id="<s1@palmer.example>")
        sent = _answer(desk, task_id, mailed="Yes, until five.")
        assert (sent.mail.to, sent.mail.cc) == ((STRANGER,), (THIRD,))
        assert _findings(desk) == [("mail", THIRD)]


class TestTheWriterOnOtherGrounds:
    def test_a_share(self, desk):  # noqa: F811
        (task_id,) = _stranger(desk)
        _while_running(desk, _task(desk, task_id), STRANGER, path="share")
        _while_running(desk, _task(desk, task_id), STRANGER)
        assert _findings(desk) == [("share", STRANGER)]

    @pytest.mark.parametrize("child", [False, True])
    def test_a_later_task_and_a_subtask(self, desk, child):  # noqa: F811
        (task_id,) = _stranger(desk)
        _answer(desk, task_id, mailed="Yes.")
        later = _new_task(desk, source_type="subtask", parent_task_id=task_id) if child else (
            _new_task(desk, source_type="scheduled"))
        _while_running(desk, later, STRANGER)
        assert _findings(desk) == [("mail", STRANGER)]

    def test_an_unproved_sender_on_a_thread_the_account_started(self, desk):  # noqa: F811
        with db.get_db(desk.db_path) as conn:
            db.record_sent_email(conn, user_id=DESK, message_id="<s1@test.com>", to_addr=STRANGER,
                                 subject="Opening hours")
        (task_id,) = _poll(desk, sender=STRANGER, to=(BOT,), references="<s1@test.com>")
        assert _task(desk, task_id).status == "pending"
        _while_running(desk, _task(desk, task_id), STRANGER)
        assert _findings(desk) == [("mail", STRANGER)]

    def test_an_account_that_does_not_answer_strangers(self, desk):  # noqa: F811
        desk.users[DESK].answer_unknown_senders = "off"
        (task_id,) = _stranger(desk)
        _while_running(desk, _approve(desk, task_id), STRANGER)
        assert _findings(desk) == [("mail", STRANGER)]

    def test_a_lookup_that_fails(self, desk, monkeypatch, caplog):  # noqa: F811
        def broken(*_args):
            raise RuntimeError(STRANGER)

        (task_id,) = _stranger(desk)
        monkeypatch.setattr(stranger_limits, "answered_writer", broken)
        _while_running(desk, _task(desk, task_id), STRANGER)
        assert _findings(desk) == [("mail", STRANGER)]
        assert "RuntimeError" in caplog.text and STRANGER not in "".join(
            r.getMessage() for r in caplog.records if r.name == "istota.outbound.checkpoint")
