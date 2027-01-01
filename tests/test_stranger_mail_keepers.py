"""Strangers' mail to an account nobody reads, as its people meet it (#1643).

They hear of the mail that was not answered, can have it answered from a chat, and
what they write or let go starts a thread's count of unseen answers again.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from istota import db, user_profiles
from istota.mail import drafts
from istota.skills import email as email_skill
from tests.support.mail_sends import capture_sends
from tests.test_note_answers import _finish, _pass_on, _say, room  # noqa: F401 - fixture
from tests.test_unmonitored_mail import (  # noqa: F401 - fixtures
    DESK, PLUS, _answer, _fresh_volume_state, _poll, _rows, _task, answer_strangers, config, kept,
    sender_pass,
)

STRANGER = "harry@palmer.example"


def _approval(config, policy):  # noqa: F811
    user_profiles.update_profile(config.db_path, DESK, outbound_approval=policy)
    config.users[DESK].outbound_approval = policy


@pytest.fixture
def desk(kept, room):  # noqa: F811
    kept.users[DESK].trusted_email_senders = []
    answer_strangers(kept, DESK)
    kept.email.outbound_approval_floor = "off"
    _approval(kept, "off")
    return kept


@pytest.fixture
def cli(desk, monkeypatch, capsys):
    monkeypatch.setattr(email_skill, "_account_settings", lambda: desk)
    monkeypatch.setenv("ISTOTA_DB_PATH", str(desk.db_path))

    def run(user, task_id, *argv):
        monkeypatch.setenv("ISTOTA_USER_ID", user)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        capsys.readouterr()
        try:
            email_skill.main(list(argv))
        except SystemExit:
            pass
        return json.loads(capsys.readouterr().out)

    return run


def _stranger(config, n=1, *, proven=True):  # noqa: F811
    return _poll(config, sender=STRANGER, to=(PLUS,), message_id=f"<s{n}@palmer.example>",
                 references="<s1@palmer.example>" if n > 1 else None,
                 auth=(sender_pass(STRANGER),) if proven else ())


def _unseen(config, task_id):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return db.answers_since_person(conn, db.get_task(conn, task_id).conversation_token)


def test_its_people_are_told_and_can_have_it_answered(desk, room, cli):  # noqa: F811
    with patch("istota.notifications.delivery.send_notification", return_value=True) as told:
        assert _stranger(desk, proven=False) == []
    assert told.call_args.args[1] == DESK

    calling = _say(desk, room, "what was not answered?")
    (mail,) = cli("alice", calling, "unanswered")["mails"]
    assert (mail["account"], mail["kind"]) == (DESK, "passed_on")
    assert STRANGER in mail["mail"] and mail["why"] == "the mail server did not confirm the sender"
    assert cli("alice", calling, "answer-filed", str(mail["number"]))["queued"] is True
    _finish(desk, calling)

    # The fake mailbox hands over whatever it is asked for, by its UID.
    uid = _rows(desk, "SELECT email_id FROM processed_emails")[0]["email_id"]
    with patch("tests.test_unmonitored_mail._UID", [int(uid) - 1]):
        (task_id,) = _stranger(desk, proven=False)
    assert _task(desk, task_id).status == "pending"
    assert _rows(desk, "SELECT released_by FROM processed_emails") == [{"released_by": "alice"}]
    assert len(_answer(desk, task_id, mailed="Yes, until five.")) == 1
    assert _unseen(desk, task_id) == 0


@pytest.mark.parametrize("who", ["a text message", "the stranger", "somebody else"])
def test_who_cannot_have_mail_answered(desk, room, cli, who):  # noqa: F811
    _stranger(desk, proven=False)
    number = _rows(desk, "SELECT id FROM processed_emails")[0]["id"]
    if who == "a text message":
        user, calling = "alice", _say(desk, room, surface="sms")
    elif who == "the stranger":
        user, (calling,) = DESK, _stranger(desk, 2)
    else:
        with db.get_db(desk.db_path) as conn:
            db.add_web_room_member(conn, room, "bob")
        user, calling = "bob", _say(desk, room, user="bob")
    expected = "mail_not_found" if who == "somebody else" else "not_owner_turn"
    assert cli(user, calling, "answer-filed", str(number))["reason"] == expected
    assert _rows(desk, "SELECT id FROM processed_emails WHERE released_by IS NOT NULL") == []
    if who == "somebody else":
        assert cli(user, calling, "unanswered")["mails"] == []
    else:
        assert cli(user, calling, "unanswered")["reason"] == "not_owner_turn"


class TestAPersonStepsIn:
    def test_an_answer_nobody_saw_counts(self, desk):
        (task_id,) = _stranger(desk)
        _answer(desk, task_id, mailed="Yes.")
        assert _unseen(desk, task_id) == 1

    def test_a_draft_that_was_let_go(self, desk):
        (first,) = _stranger(desk)
        _answer(desk, first, mailed="Yes.")
        _approval(desk, "all")
        (second,) = _stranger(desk, 2)
        _answer(desk, second, mailed="Until five.")
        assert _unseen(desk, second) == 1
        (draft,) = _rows(desk, "SELECT id FROM outbound_drafts WHERE task_id = ?", (second,))
        with capture_sends(message_id="<let-go@test.com>"):
            assert drafts.release(desk, draft["id"], by="user", actor="alice")
        assert _unseen(desk, second) == 0

    def test_a_draft_that_no_turn_on_the_thread_wrote(self, desk):
        (first,) = _stranger(desk)
        _answer(desk, first, mailed="Yes.")
        with db.get_db(desk.db_path) as conn:
            draft = drafts.hold(
                conn, user_id=DESK, task_id=None, room_token=None, to_addrs=[STRANGER],
                cc_addrs=[], bcc_addrs=[], subject="Re: Hours", body="One more thing.", html=False,
                in_reply_to="<s1@palmer.example>", references="<s1@palmer.example>",
                attachments=[], origin_target=None, hold_reason="policy")
        assert _unseen(desk, first) == 1
        with capture_sends(message_id="<job-draft@test.com>"):
            assert drafts.release(desk, draft, by="user", actor="alice")
        assert _unseen(desk, first) == 0

    def test_a_keepers_own_words(self, desk, room):  # noqa: F811
        (note,) = _stranger(desk)
        _answer(desk, note, mailed="We pass it on.")
        calling = _say(desk, room)
        queued = _pass_on(desk, calling, note)["task_id"]
        _finish(desk, calling)
        assert _unseen(desk, note) == 1
        _answer(desk, queued, mailed="Friday is fine.")
        assert _unseen(desk, note) == 0
