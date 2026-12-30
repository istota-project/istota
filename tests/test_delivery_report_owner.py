"""Whose a delivery report in the bot's mailbox is (`mail.ownership`).

A report carries the mail it is about, so it belongs to whoever that mail was
sent for, and to nobody a reader may name when that is not known.
"""

from dataclasses import replace
from email import message_from_bytes
from email.message import EmailMessage, Message
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from types import SimpleNamespace

import pytest
from imap_tools import MailMessage

from istota import db
from istota.config import Config, EmailConfig, UserConfig
from istota.mail.ownership import owner_in_scope, resolve_email_owner
from istota.skills import email as skill
from tests.test_briefings_my_email import _ctx, cfg, fake_imap  # noqa: F401 — fixtures

SENT_ID = "<sent-1@example.com>"
BOT = "bot@example.com"
SECRET = "Your visit is on Thursday"


@pytest.fixture
def config(tmp_path):
    config = Config(
        db_path=tmp_path / "istota.db",
        users={"alice": UserConfig(email_addresses=["alice@example.net"]),
               "bob": UserConfig(email_addresses=["bob@example.net", "postmaster@example.net"])},
        email=EmailConfig(enabled=True, bot_email=BOT, imap_host="imap.example.com"),
    )
    db.init_db(config.db_path)
    return config


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as conn:
        yield conn


def _original(message_id: str = SENT_ID, **headers) -> EmailMessage:
    sent = EmailMessage()
    sent["From"], sent["To"], sent["Subject"] = BOT, "carol@typo.example", "Your visit"
    sent["Message-ID"] = message_id
    for name, value in headers.items():
        sent[name.replace("_", "-")] = value
    sent.set_content(SECRET)
    return sent


def _report(*parts, sender="MAILER-DAEMON@mx.example.com", return_path=None) -> Message:
    """A delivery report as a mail server writes one (RFC 3464)."""
    report = MIMEMultipart("report", report_type="delivery-status")
    if return_path is not None:
        report["Return-Path"] = return_path
    report["From"], report["To"] = sender, BOT
    report["Subject"] = "Undelivered Mail Returned to Sender"
    report["Message-ID"] = "<report-1@mx.example.com>"
    report.attach(MIMEText("User unknown."))
    status = Message()
    status["Content-Type"] = "message/delivery-status"
    recipient = Message()
    recipient["Action"] = "failed"
    status.set_payload([recipient])
    report.attach(status)
    for part in parts:
        report.attach(part)
    return report


def _plain_bounce(body: str, *, sender: str, return_path: str) -> EmailMessage:
    bounce = EmailMessage()
    bounce["Return-Path"] = return_path
    bounce["From"], bounce["To"], bounce["Subject"] = sender, BOT, "failure notice"
    bounce.set_content(body)
    return bounce


def _headers_part(message: Message) -> MIMEText:
    text = "".join(f"{name}: {value}\n" for name, value in message.items())
    return MIMEText(text, "rfc822-headers")


def _parsed(message: Message, uid: int = 7) -> MailMessage:
    return MailMessage([(f"1 (UID {uid} RFC822 {{1}}".encode(), message.as_bytes()), b")"])


def _owner(config, conn, message: Message) -> str | None:
    """The owner by both readers' shapes, which must agree."""
    parsed = _parsed(message)
    owners = {
        resolve_email_owner(config, conn, item)
        for item in (skill._msg_to_email(parsed), skill._msg_to_envelope(parsed))
    }
    assert len(owners) == 1, owners
    return owners.pop()


def _private(owner: str | None) -> bool:
    """Not even an admin, who may read the bot's unowned mail, has it."""
    return not any(owner_in_scope(owner, scope, user, reads_bot_mail=True)
                   for scope in ("mine", "shared", "bot", "all") for user in ("alice", "bob"))


def _sent(conn, user: str, message_id: str = SENT_ID) -> None:
    db.record_sent_email(
        conn, user_id=user, message_id=message_id, to_addr="carol@typo.example", subject="s")


class TestAReportOnNobodysMail:
    def _shapes(self):
        original = _original()
        return {
            "report": _report(MIMEMessage(original)),
            "headers only": _report(_headers_part(original)),
            "named by a person's address": _report(
                MIMEMessage(original), sender="Mail Server <noreply@mx.example.com>"),
            "from a user's own address": _report(
                MIMEMessage(original), sender="postmaster@example.net"),
            "null return path": _plain_bounce(
                f"This is a permanent error.\n\n{SECRET}", sender="noreply@mx.example.com",
                return_path="<>"),
            "daemon": _plain_bounce(
                SECRET, sender="Mail Delivery <Mailer-Daemon@mx.example.com>",
                return_path="<x@mx.example.com>"),
            "postmaster": _plain_bounce(
                SECRET, sender="postmaster@mx.example.com", return_path="<x@mx.example.com>"),
        }

    @pytest.mark.parametrize("shape", [
        "report", "headers only", "named by a person's address", "from a user's own address",
        "null return path", "daemon", "postmaster",
    ])
    def test_it_is_in_no_users_mail(self, config, conn, shape):
        assert _private(_owner(config, conn, self._shapes()[shape]))

    def test_it_is_not_read_by_an_admin(self, config, monkeypatch):
        config.admin_users = {"bob"}
        mail = skill._msg_to_email(_parsed(_report(MIMEMessage(_original()))))
        monkeypatch.setattr(skill, "read_email", lambda *a, **k: mail)
        got, err = skill._read_scoped(config, "bob", "all", None, "7")
        assert got is None and err == {"status": "not_found", "id": "7"}

    def test_it_is_not_shared_when_the_database_is_not_there(self, config):
        mail = skill._msg_to_email(_parsed(_report(MIMEMessage(_original()))))
        assert _private(resolve_email_owner(config, None, mail))


class TestAReportOnAUsersMail:
    @pytest.mark.parametrize("report", [
        _report(MIMEMessage(_original())),
        _report(_headers_part(_original())),
        _plain_bounce(
            "Sorry.\n\n--- Below this line is a copy of the message.\n\n"
            + _original().as_string(),
            sender="MAILER-DAEMON@mx.example.com", return_path="<>"),
    ], ids=["whole message", "headers only", "copied into the text"])
    def test_the_mail_it_returns_decides(self, config, conn, report):
        _sent(conn, "alice")
        assert report["References"] is None and report["In-Reply-To"] is None
        assert _owner(config, conn, report) == "alice"

    @pytest.mark.parametrize("header", ["In-Reply-To", "References"])
    def test_a_report_that_only_names_the_mail(self, config, conn, header):
        _sent(conn, "alice")
        report = _report()
        report[header] = SENT_ID
        assert _owner(config, conn, report) == "alice"

    def test_the_returned_mail_outranks_the_thread_it_was_on(self, config, conn):
        """Bob's reply on a thread Alice's mail began is Bob's."""
        _sent(conn, "alice", "<first@example.com>")
        _sent(conn, "bob")
        report = _report(MIMEMessage(_original(References="<first@example.com>")))
        report["References"] = f"<first@example.com> {SENT_ID}"
        assert _owner(config, conn, report) == "bob"

    def test_a_returned_mail_that_is_nobodys_is_not_the_threads(self, config, conn):
        _sent(conn, "alice", "<first@example.com>")
        report = _report(MIMEMessage(_original(References="<first@example.com>")))
        report["References"] = f"<first@example.com> {SENT_ID}"
        assert _private(_owner(config, conn, report))

    def test_a_report_to_a_plus_address_is_that_users(self, config, conn):
        report = _report(MIMEMessage(_original()))
        report.replace_header("To", "bot+alice@example.com")
        assert _owner(config, conn, report) == "alice"

    def test_an_object_with_no_marks_still_works(self, config, conn):
        bounce = SimpleNamespace(
            sender="MAILER-DAEMON@mx.example.com", to=[BOT], cc=[],
            references=SENT_ID, in_reply_to=None)
        assert _private(resolve_email_owner(config, conn, bounce))
        _sent(conn, "alice")
        assert resolve_email_owner(config, conn, bounce) == "alice"


class TestWhatIsNotAReport:
    def _newsletter(self, **headers) -> EmailMessage:
        mail = EmailMessage()
        mail["Return-Path"] = "<bounce+7f3a=bot=example.com@lists.example.org>"
        mail["From"], mail["To"] = "News <news@lists.example.org>", BOT
        mail["Subject"] = "This week"
        mail["List-Unsubscribe"] = "<https://lists.example.org/u>"
        for name, value in headers.items():
            mail[name.replace("_", "-")] = value
        mail.set_content("Nothing bounced this week.\nMessage-ID: <x@lists.example.org>")
        return mail

    def test_a_newsletter_stays_shared(self, config, conn):
        assert _owner(config, conn, self._newsletter()) is None

    def test_a_mail_with_a_report_attached_stays_shared(self, config, conn):
        mail = self._newsletter()
        mail.make_mixed()
        mail.attach(MIMEMessage(_report()))
        assert _owner(config, conn, message_from_bytes(mail.as_bytes())) is None

    def test_an_automatic_reply_of_a_user_is_theirs(self, config, conn):
        mail = _plain_bounce("I am away.", sender="alice@example.net", return_path="<>")
        assert _owner(config, conn, mail) == "alice"

    def test_a_raw_byte_in_an_id_header_costs_only_that_id(self, config, conn):
        _sent(conn, "alice")
        raw = b"From: x@example.org\r\nTo: " + BOT.encode() + (
            b"\r\nMessage-ID: <a\xe9@x>\r\nReferences: <b\xe9@x> " + SENT_ID.encode()
            + b"\r\n\r\nHello.\r\n")
        parsed = MailMessage([(b"1 (UID 7 RFC822 {1}", raw), b")"])
        assert resolve_email_owner(config, conn, skill._msg_to_email(parsed)) == "alice"

    def test_a_user_whose_address_is_postmaster_keeps_their_mail(self, config, conn):
        mail = _plain_bounce(
            "Hello.", sender="postmaster@example.net", return_path="<postmaster@example.net>")
        assert _owner(config, conn, mail) == "bob"


class TestTheBriefingSources:
    def _subjects(self, cfg, box, user, kind):  # noqa: F811
        from istota.briefings.sources import resolve_source

        cfg.email.enabled = True
        cfg.email.bot_email = BOT
        cfg.users.setdefault("bob", UserConfig(email_addresses=["bob@example.net"]))
        report = _report(MIMEMessage(_original()))
        news = _plain_bounce("The news.", sender="news@lists.example.org",
                             return_path="<x@lists.example.org>")
        news.replace_header("Subject", "This week")
        for message in (report, news):
            message["Date"] = "Thu, 15 Oct 2026 09:00:00 +0000"
        box["mailbox"].fetch.return_value = [_parsed(report, 7), _parsed(news, 8)]
        with db.get_db(cfg.db_path) as conn:
            ctx = replace(_ctx(cfg, conn, user), reads_bot_mail=kind == "email")
            got = resolve_source(kind, {"account": "bot", "mode": "shared"}, ctx)
        return [item["subject"] for item in got.items]

    def test_the_shared_pool_leaves_it_out(self, cfg, fake_imap):  # noqa: F811
        assert self._subjects(cfg, fake_imap, "bob", "email") == ["This week"]

    def test_my_email_has_it_for_its_owner_only(self, cfg, fake_imap):  # noqa: F811
        with db.get_db(cfg.db_path) as conn:
            _sent(conn, "alice")
        assert self._subjects(cfg, fake_imap, "bob", "my_email") == []
        assert self._subjects(cfg, fake_imap, "alice", "my_email") == [
            "Undelivered Mail Returned to Sender"]
