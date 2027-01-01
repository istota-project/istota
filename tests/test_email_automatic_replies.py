"""A mail a machine sent in answer to another starts no task (#1642).

Driven through `poll_emails` with real MIME messages, since the decision is read
off the headers where a message is parsed.
"""

from email.message import EmailMessage
from unittest.mock import patch

import pytest
from imap_tools import MailMessage

from istota import db
from istota.skills import email as skill
from istota.transport.email import threads
from istota.transport.email.inbound import poll_emails
from tests.test_delivery_report_owner import _report
from tests.test_email_thread_rooms import (  # noqa: F401 — fixtures
    ALICE, BOB, BOT, DAVE, HOST, HOST_ADDR, _rows, config, db_path,
)
from tests.test_mail_watch import (  # noqa: F401 — fixtures
    _gmail_message, _gmail_watch, _imap_watch, _record, _set_cursor, channel, gmail, imap, store,
)

SENT = "<sent-1@test.com>"
PLUS = "bot+carol@test.com"
EXCHANGE = {"Auto-Submitted": "auto-generated", "X-Auto-Response-Suppress": "All",
            "X-MS-Exchange-Generated-Message-Source": "Mailbox Rules Agent"}

# Counted whatever they answer.
REPLIES = {
    "gmail": {"Auto-Submitted": "auto-replied", "X-Autoreply": "yes", "Precedence": "bulk"},
    "with parameters": {"Auto-Submitted": 'Auto-Replied; owner-email="alice@ext.example"'},
    "with a comment": {"Auto-Submitted": "(vacation) auto-replied (rejected)"},
    "null path": {"Auto-Submitted": "auto-replied", "Return-Path": "<>"},
    "x-autoreply": {"X-Autoreply": "yes"},
    "x-autorespond": {"X-Autorespond": "Away"},
    "precedence": {"Precedence": "auto_reply"},
}
# Counted only as the answer to a mail the bot sent.
GENERATED = {
    "exchange": EXCHANGE,
    "generated, null path": {"Auto-Submitted": "auto-generated", "Return-Path": "<>"},
}
ORDINARY = {
    "no header": {},
    "said to be no": {"Auto-Submitted": "no"},
    "help desk": {"Auto-Submitted": "auto-generated", "X-Auto-Response-Suppress": "All",
                  "Return-Path": "<support@ext.example>"},
    "list": {"Precedence": "bulk", "List-Id": "<news.ext.example>"},
    "another kind": {"Auto-Submitted": "auto-notified"},
}

_UID = [500]


def _mime(sender, *, to=(BOT,), cc=(), answers=None, headers=None,
          subject="Automatic reply: Dinner", body="Away until 10 January") -> EmailMessage:
    _UID[0] += 1
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, ", ".join(to), subject
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Date"] = "Mon, 01 Jan 2026 12:00:00 +0000"
    message["Message-ID"] = f"<in-{_UID[0]}@ext.example>"
    if answers:
        message["In-Reply-To"] = message["References"] = answers
    for name, value in (headers or {}).items():
        message[name] = value
    message.set_content(body)
    return message


def _poll(config, message):  # noqa: F811
    """Poll one MIME message: the created tasks and the questions asked."""
    _UID[0] += 1
    parsed = MailMessage([
        (f"1 (UID {_UID[0]} RFC822 {{1}}".encode(), message.as_bytes()), b")"])
    inbound = "istota.transport.email.inbound"
    with (
        patch(f"{inbound}.list_emails", return_value=[skill._msg_to_envelope(parsed)]),
        patch(f"{inbound}.read_email", return_value=skill._msg_to_email(parsed)),
        patch(f"{inbound}.download_attachments", return_value=[]),
        patch(f"{inbound}._deliver_confirmation_prompts") as prompts,
        patch(f"{inbound}._deliver_throttle_notices") as throttled,
        patch(f"{inbound}._deliver_dmarc_alerts"),
    ):
        created = poll_emails(config)
    return created, list(prompts.call_args.args[1]), dict(throttled.call_args.args[1])


def _ledger(db_path) -> dict:  # noqa: F811
    return _rows(db_path, "SELECT * FROM processed_emails ORDER BY id DESC LIMIT 1")[0]


@pytest.fixture
def thread(config):  # noqa: F811
    """The room of a thread the bot started with Alice, the host in Cc."""
    with db.get_db(config.db_path) as conn:
        db.record_sent_email(
            conn, user_id=HOST, message_id=SENT, to_addr=f"{ALICE}, {HOST_ADDR}",
            subject="Dinner")
        return threads.register_sent_thread(
            conn, config, user_id=HOST, message_id=SENT, to=[ALICE], cc=[HOST_ADDR],
            subject="Dinner", body="Friday?").token


def _turns(db_path, token) -> list[dict]:  # noqa: F811
    return _rows(db_path, "SELECT body, task_id, received_mail FROM messages "
                 "WHERE room_token = ? AND role = 'user'", (token,))


def _nothing_asked(config, asked, throttled) -> None:  # noqa: F811
    assert asked == [] and throttled == {}
    assert _rows(config.db_path, "SELECT id FROM tasks") == []
    assert _rows(config.db_path, "SELECT id FROM notifications") == []


class TestWhatCounts:
    @pytest.mark.parametrize("headers", REPLIES.values(), ids=REPLIES.keys())
    def test_first_contact_is_filed(self, config, db_path, headers):  # noqa: F811
        config.users[HOST].trusted_email_senders = []
        created, asked, throttled = _poll(config, _mime(ALICE, to=(PLUS,), headers=headers))
        assert created == []
        _nothing_asked(config, asked, throttled)
        row = _ledger(db_path)
        assert (row["routing_method"], row["user_id"], row["task_id"], row["thread_id"]) == (
            "auto_reply", HOST, None, None)
        assert _rows(db_path, "SELECT token FROM rooms") == []

    @pytest.mark.parametrize(
        "headers", [*REPLIES.values(), *GENERATED.values()], ids=[*REPLIES, *GENERATED])
    def test_on_a_thread_it_is_a_message_in_the_room(self, config, db_path, thread, headers):  # noqa: F811
        created, asked, throttled = _poll(config, _mime(ALICE, answers=SENT, headers=headers))
        assert created == []
        _nothing_asked(config, asked, throttled)
        (turn,) = _turns(db_path, thread)
        assert "Away until 10 January" in turn["body"] and turn["task_id"] is None
        assert turn["received_mail"]
        row = _ledger(db_path)
        assert (row["routing_method"], row["thread_id"]) == ("auto_reply", thread)
        assert _rows(db_path, "SELECT spoke FROM speech_gate_decisions") == [{"spoke": 0}]

    @pytest.mark.parametrize(
        "headers", [*GENERATED.values(), *ORDINARY.values()], ids=[*GENERATED, *ORDINARY])
    def test_ordinary_first_contact_starts_a_task(self, config, db_path, headers):  # noqa: F811
        """The subject alone says "Automatic reply", which a person can write."""
        created, _, _ = _poll(config, _mime(ALICE, to=(PLUS,), headers=headers))
        assert len(created) == 1 and _ledger(db_path)["routing_method"] == "plus_address"

    @pytest.mark.parametrize("headers", ORDINARY.values(), ids=ORDINARY.keys())
    def test_ordinary_mail_on_a_thread_starts_a_task(self, config, thread, headers):  # noqa: F811
        """A help desk marks what a person wrote there as generated too. The
        host is not on the mail, so the bot is asked."""
        created, _, _ = _poll(config, _mime(ALICE, answers=SENT, headers=headers))
        assert len(created) == 1

    def test_an_exchange_rules_forward_of_somebody_elses_mail_starts_a_task(self, config):  # noqa: F811
        """A forward by an inbox rule has an automatic reply's headers, and names
        the mail it forwards."""
        created, _, _ = _poll(config, _mime(
            ALICE, to=(PLUS,), answers="<form-1@shop.example>", headers=EXCHANGE))
        assert len(created) == 1


class TestWhoWroteIt:
    def test_a_sender_not_on_the_thread_stays_out_of_its_room(self, config, db_path, thread):  # noqa: F811
        """A mail no gate has passed is not put in front of the thread's readers."""
        config.users[HOST].trusted_email_senders = []
        created, asked, throttled = _poll(
            config, _mime(DAVE, answers=SENT, headers=REPLIES["gmail"]))
        assert created == []
        _nothing_asked(config, asked, throttled)
        assert _turns(db_path, thread) == []
        assert _ledger(db_path)["thread_id"] is None

    @pytest.mark.parametrize("answers", [None, SENT])
    def test_the_users_own_notice_starts_nothing(self, config, db_path, thread, answers):  # noqa: F811
        config.email.confirm_sender_match = "gate"
        created, asked, throttled = _poll(config, _mime(
            HOST_ADDR, answers=answers, headers=REPLIES["null path"]))
        assert created == []
        _nothing_asked(config, asked, throttled)
        row = _ledger(db_path)
        assert (row["routing_method"], row["user_id"]) == ("auto_reply", HOST)

    def test_a_user_who_answers_unknown_senders_answers_no_machine(self, config, db_path):  # noqa: F811
        config.users[HOST].trusted_email_senders = []
        config.users[HOST].answer_unknown_senders = "on"
        created, _, _ = _poll(config, _mime(ALICE, to=(PLUS,), headers=REPLIES["gmail"]))
        assert created == [] and _rows(db_path, "SELECT token FROM rooms") == []


class TestWhatItLeavesAlone:
    @pytest.mark.parametrize("sender", ["MAILER-DAEMON@mx.ext.example", "noreply@mx.ext.example"])
    def test_a_bounce_is_handled_as_before(self, config, db_path, thread, sender):  # noqa: F811
        """Mail servers mark a delivery report as an automatic reply."""
        config.users[HOST].trusted_email_senders = ["*"]

        def outcome(**headers):
            report = _report(sender=sender, return_path="<>")
            report.replace_header("To", BOT)
            report.replace_header("Message-ID", f"<bounce-{len(headers)}@mx.ext.example>")
            report["In-Reply-To"] = SENT
            for name, value in headers.items():
                report[name.replace("_", "-")] = value
            created, _, _ = _poll(config, report)
            row = _ledger(db_path)
            return len(created), row["routing_method"], row["thread_id"]

        assert outcome(Auto_Submitted="auto-replied") == outcome() == (1, "thread_room", thread)

    def test_it_neither_spends_nor_meets_the_volume_budget(self, config, db_path, thread):  # noqa: F811
        config.scheduler.email_sender_rate_limit_messages = 1
        _poll(config, _mime(ALICE, answers=SENT, headers=REPLIES["gmail"]))
        created, _, _ = _poll(config, _mime(ALICE, answers=SENT))
        assert len(created) == 1
        created, _, throttled = _poll(config, _mime(ALICE, answers=SENT, headers=REPLIES["gmail"]))
        assert created == [] and throttled == {}
        assert _ledger(db_path)["routing_method"] == "auto_reply"
        _poll(config, _mime(ALICE, answers=SENT))
        assert _ledger(db_path)["routing_method"] == "throttled"

    def test_it_does_not_decide_who_a_later_answer_goes_to(self, config, thread):  # noqa: F811
        """It goes to the bot alone, or to a few of the people, and says nothing
        about who is on the thread."""
        (task,), _, _ = _poll(config, _mime(
            ALICE, cc=(HOST_ADDR, BOB), answers=SENT, body="Zorg, can you book it?"))
        _poll(config, _mime(BOB, cc=(HOST_ADDR,), answers=SENT, headers=REPLIES["gmail"]))
        with db.get_db(config.db_path) as conn:
            for task_id in (task, None):
                answer = threads.reply_all(conn, config, thread, task_id=task_id)
                assert (answer.to, answer.cc) == (ALICE, [HOST_ADDR, BOB])


class TestWatchingJobs:
    @pytest.mark.parametrize("posture, seen", [("correspondent", 52), ("owner", 51)])
    def test_imap(self, store, imap, capsys, posture, seen):  # noqa: F811
        """A job that answers as a correspondent could go on answering a machine.
        One that runs for its owner may be there to tell them who is away."""
        self._posture(store, posture)
        _set_cursor(store, "work", "9:51")
        imap["add"](*(
            MailMessage([(f"{uid} (UID {uid} FLAGS () BODY[] {{1}}".encode(), raw), b")"])
            for uid, raw in ((51, _mime(ALICE, headers=REPLIES["gmail"]).as_bytes()),
                             (52, _mime(ALICE).as_bytes()))))
        code, out = _imap_watch(capsys)
        assert code == 0 and out["trigger"]["uid"] == seen, out

    @pytest.mark.parametrize("answers_the_job, seen", [(True, 52), (False, 51)])
    def test_imap_exchange(self, store, imap, capsys, answers_the_job, seen):  # noqa: F811
        """What the account sent is in no table, and its Message-ID says so. An
        inbox rule's forward of somebody else's mail is still reported."""
        self._posture(store, "correspondent")
        _set_cursor(store, "work", "9:51")
        named = skill._generate_message_id("work.example") if answers_the_job else "<1@shop.example>"
        imap["add"](*(
            MailMessage([(f"{uid} (UID {uid} FLAGS () BODY[] {{1}}".encode(), raw), b")"])
            for uid, raw in ((51, _mime(ALICE, answers=named, headers=EXCHANGE).as_bytes()),
                             (52, _mime(ALICE).as_bytes()))))
        code, out = _imap_watch(capsys)
        assert code == 0 and out["trigger"]["uid"] == seen, out

    @pytest.mark.parametrize("sent, status", [({"sent-1@test.com"}, "none"), (set(), "new")])
    def test_gmail(self, store, gmail, capsys, sent, status):  # noqa: F811
        self._posture(store, "correspondent")
        gmail["state"]["sent"] = sent
        away = _gmail_message("18c7")
        away["payload"]["headers"] += [
            {"name": name, "value": value}
            for name, value in {**EXCHANGE, "In-Reply-To": SENT}.items()]
        gmail["add"](away)
        gmail["state"]["pages"] = [{"history": [_record("101", "18c7")]}]
        _set_cursor(store, "gmail", "100")
        _, out = _gmail_watch(capsys)
        assert out["status"] == status, out

    @staticmethod
    def _posture(store, value):  # noqa: F811
        with db.get_db(store["path"]) as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET precheck = 'istota-skill email watch --account work', "
                "mail_posture = ? WHERE id = ?", (value, store["job"]))
