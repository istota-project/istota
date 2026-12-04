"""One undecodable mail never stops the email poll (ISSUE-1068).

imap-tools' `decode_value` catches only LookupError, and a codec Python knows
but cannot decode with (`undefined`, `idna`) raises UnicodeError instead. It
raised while `list_emails` built the batch's envelopes, so the whole listing
failed, the per-message failure ladder never saw the message, the cursor did
not move, and every later poll failed on the same message.

Driven through the real `poll_emails`, `list_emails` and `read_email` over a
fake IMAP session built from raw message bytes.
"""

import contextlib
import re
from unittest.mock import patch

import pytest
from imap_tools import MailMessage

from istota import db
from istota.config import Config, EmailConfig as AppEmailConfig, UserConfig
from istota.transport.email import inbound
from istota.transport.email.inbound import poll_emails


@pytest.fixture
def config(tmp_path):
    config = Config()
    config.db_path = tmp_path / "test.db"
    db.init_db(config.db_path)
    config.temp_dir = tmp_path / "temp"
    config.temp_dir.mkdir()
    config.skills_dir = tmp_path / "skills"
    config.skills_dir.mkdir()
    config.email = AppEmailConfig(
        enabled=True, imap_host="imap.test", imap_port=993, imap_user="user",
        imap_password="pass", smtp_host="smtp.test", smtp_port=587,
        bot_email="bot@test.com",
    )
    config.users = {"alice": UserConfig(email_addresses=["alice@test.com"])}
    config.scheduler.email_rate_limit_messages = 0
    config.scheduler.email_sender_rate_limit_messages = 0
    inbound._reset_message_failures()
    inbound._reset_volume_state()
    return config


def _plain(uid, subject="hello", body="Please do the thing."):
    return (
        f"From: alice@test.com\r\nTo: bot@test.com\r\nSubject: {subject}\r\n"
        f"Message-ID: <m{uid}@test.com>\r\nDate: Mon, 01 Jan 2026 10:00:00 +0000\r\n"
        f"\r\n{body}\r\n"
    ).encode()


class FakeFolder:
    def set(self, folder, readonly=False):
        pass

    def status(self, folder, items):
        return {"UIDVALIDITY": 1}


class FakeMailbox:
    # Parsed through `email_message_class`, as imap-tools' fetch does.
    email_message_class = MailMessage

    def __init__(self, raw_by_uid):
        self.raw_by_uid = raw_by_uid
        self.folder = FakeFolder()

    def _msg(self, uid):
        return self.email_message_class(
            [(f"{uid} (UID {uid} FLAGS ())".encode(), self.raw_by_uid[uid])])

    def uids(self, criteria):
        m = re.search(r"UID (\d+):\*", str(criteria))
        start = int(m.group(1)) if m else 1
        found = [u for u in sorted(self.raw_by_uid) if u >= start]
        return [str(u) for u in (found or sorted(self.raw_by_uid)[-1:])]

    def fetch(self, criteria, limit=None, reverse=False, mark_seen=False):
        wanted = [int(u) for u in re.findall(r"\d+", str(criteria))]
        for uid in sorted(self.raw_by_uid):
            if uid in wanted:
                yield self._msg(uid)


def _poll(config, mailbox):
    @contextlib.contextmanager
    def session(_cfg):
        yield mailbox

    with (
        patch("istota.skills.email.imap_session", session),
        patch("istota.skills.email._folder_uidvalidity", return_value=1),
        patch("istota.transport.email.inbound.ensure_user_directories_v2"),
        patch("istota.transport.email.inbound.upload_file_to_inbox_v2",
              side_effect=lambda c, u, p, n: f"/Users/{u}/inbox/{n}"),
    ):
        return poll_emails(config)


def _tasked(config):
    with db.get_db(config.db_path) as conn:
        return {str(row[0]) for row in conn.execute(
            "SELECT email_id FROM processed_emails WHERE task_id IS NOT NULL")}


def _prompt(config, email_id):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT t.prompt FROM tasks t JOIN processed_emails p ON p.task_id = t.id"
            " WHERE p.email_id = ?", (email_id,)).fetchone()[0]


def test_an_undecodable_subject_neither_stalls_the_poll_nor_loses_the_mail(config):
    mailbox = FakeMailbox({
        1: _plain(1),
        2: _plain(2, subject="=?undefined?Q?hi?=", body="second request"),
        3: _plain(3),
    })

    created = _poll(config, mailbox)

    assert len(created) == 3
    assert _tasked(config) == {"1", "2", "3"}
    assert "second request" in _prompt(config, "2")


def test_an_undecodable_body_charset_neither_stalls_the_poll_nor_loses_the_mail(config):
    raw = (
        b"From: alice@test.com\r\nTo: bot@test.com\r\nSubject: s\r\n"
        b"Message-ID: <p@test.com>\r\nDate: Mon, 01 Jan 2026 10:00:00 +0000\r\n"
        b"Content-Type: text/plain; charset=idna\r\n\r\nplease do it\r\n"
    )
    mailbox = FakeMailbox({1: raw, 2: _plain(2)})

    created = _poll(config, mailbox)

    assert len(created) == 2
    assert "please do it" in _prompt(config, "1")


def _multipart(uid, *, boundary_param, attachment_header=""):
    return (
        f"From: alice@test.com\r\nTo: bot@test.com\r\nSubject: files\r\n"
        f"Message-ID: <mp{uid}@test.com>\r\nDate: Mon, 01 Jan 2026 10:00:00 +0000\r\n"
        f"MIME-Version: 1.0\r\nContent-Type: multipart/mixed; {boundary_param}\r\n\r\n"
        "--XX\r\nContent-Type: text/plain\r\n\r\nplease read the file\r\n"
        f"--XX\r\nContent-Type: application/octet-stream\r\n{attachment_header}\r\n\r\nabc\r\n"
        "--XX--\r\n"
    ).encode()


def test_an_undecodable_boundary_parameter_does_not_stop_the_poll(config):
    """RFC 2231 `boundary*=` goes through the stdlib's `collapse_rfc2231_value`
    while the message is constructed, before any envelope is built."""
    mailbox = FakeMailbox({
        1: _plain(1),
        2: _multipart(2, boundary_param="boundary*=undefined''XX"),
        3: _plain(3),
    })

    _poll(config, mailbox)

    assert {"1", "3"} <= _tasked(config)


def test_an_undecodable_attachment_name_still_becomes_a_task(config):
    mailbox = FakeMailbox({
        1: _multipart(
            1, boundary_param='boundary="XX"',
            attachment_header="Content-Disposition: attachment; filename*=undefined''a.txt",
        ),
    })

    created = _poll(config, mailbox)

    assert len(created) == 1
    assert "please read the file" in _prompt(config, "1")


class UnparseableMailbox(FakeMailbox):
    """A mailbox where one message raises while it is parsed, as imap-tools
    does inside its fetch generator for a parse failure nobody has seen yet."""

    def __init__(self, raw_by_uid, bad_uid):
        super().__init__(raw_by_uid)
        self.bad_uid = bad_uid

    def _msg(self, uid):
        if uid != self.bad_uid:
            return super()._msg(uid)
        # The same bytes fail every parse: a plain MailMessage raises (as
        # `read_email` sees it), and the listing's tolerant class sets it aside.
        if self.email_message_class is MailMessage:
            raise ValueError("a parse failure nobody has seen yet")
        from istota.skills import email as email_skill

        def raising(_fetch_item):
            raise ValueError("a parse failure nobody has seen yet")

        with patch.object(email_skill, "_parse_message", raising):
            return super()._msg(uid)


class FailingFetchMailbox(FakeMailbox):
    def fetch(self, criteria, limit=None, reverse=False, mark_seen=False):
        yield self._msg(1)
        raise OSError("connection reset by peer")


def test_a_server_failure_mid_fetch_still_fails_the_listing(config):
    """Only a parse failure is set aside; a broken connection must not file
    real mail as unreadable."""
    mailbox = FailingFetchMailbox({1: _plain(1), 2: _plain(2)})

    created = _poll(config, mailbox)

    assert created == []
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0] == 0


def test_a_message_that_cannot_be_parsed_at_all_does_not_stop_the_poll(config, caplog):
    mailbox = UnparseableMailbox({1: _plain(1), 2: _plain(2), 3: _plain(3)}, bad_uid=2)

    for _ in range(4):
        _poll(config, mailbox)

    assert _tasked(config) == {"1", "3"}
    with db.get_db(config.db_path) as conn:
        filed = conn.execute(
            "SELECT routing_method FROM processed_emails WHERE email_id = '2'").fetchone()
    assert filed is not None and filed[0] == "read_error"
    assert "uid=2" in caplog.text


def test_a_message_whose_envelope_cannot_be_built_does_not_stop_the_batch(config, caplog):
    """Whatever else fails while one envelope is built, the rest of the batch goes on."""
    from istota.skills import email as email_skill

    real = email_skill._msg_to_envelope

    def envelope(msg, uidvalidity=0):
        if str(msg.uid) == "2":
            raise ValueError("a decode failure nobody has seen yet")
        return real(msg, uidvalidity)

    mailbox = FakeMailbox({1: _plain(1), 2: _plain(2), 3: _plain(3)})
    with patch.object(email_skill, "_msg_to_envelope", envelope):
        _poll(config, mailbox)

    assert {"1", "3"} <= _tasked(config)
    assert "uid=2" in caplog.text


def test_a_full_fetch_leaves_out_an_unparseable_message_and_keeps_the_rest():
    """The briefing sources and the thread walk read through `fetch_emails_full`."""
    from istota.skills import email as email_skill

    mailbox = UnparseableMailbox({1: _plain(1), 2: _plain(2), 3: _plain(3)}, bad_uid=2)

    @contextlib.contextmanager
    def session(_cfg):
        yield mailbox

    with patch.object(email_skill, "imap_session", session):
        emails = email_skill.fetch_emails_full(
            config=email_skill.EmailConfig("imap.test", 993, "user", "pass", "smtp.test", 587),
            criteria="UID 1,2,3",  # the fake fetches the UIDs its criteria name
        )

    assert sorted(e.message_id for e in emails) == ["<m1@test.com>", "<m3@test.com>"]
