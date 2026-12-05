"""A held mail leaves no files until it is approved.

A mail held for confirmation used to have its attachments downloaded and
uploaded to the user's inbox at once, before anyone said yes. They now stay in
the mailbox: the hold names them, and the approved task fetches them before it
runs (`transport/email/held_attachments.fetch_held_attachments`).
"""

import contextlib
import re
from unittest.mock import patch

import pytest
from imap_tools import MailMessage

from istota import db
from istota.config import Config, EmailConfig as AppEmailConfig, UserConfig
from istota.transport.email import inbound
from istota.transport.email.held_attachments import fetch_held_attachments
from istota.transport.email.inbound import poll_emails

STRANGER = "stranger@elsewhere.test"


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


def _mail(sender, names=("invoice.pdf", "photo.jpg")):
    parts = [
        f"From: {sender}\r\nTo: bot+alice@test.com\r\nSubject: files\r\n"
        "Message-ID: <held@test.com>\r\nDate: Mon, 01 Jan 2026 10:00:00 +0000\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/plain\r\n\r\nsee attached\r\n"
    ]
    for name in names:
        parts.append(
            "--B\r\nContent-Type: application/octet-stream\r\n"
            f"Content-Disposition: attachment; filename={name}\r\n\r\nbytes of {name}\r\n"
        )
    parts.append("--B--\r\n")
    return "".join(parts).encode()


class FakeFolder:
    def __init__(self, mailbox):
        self.mailbox = mailbox

    def set(self, folder, readonly=False):
        self.mailbox.client.untagged_responses = {
            "UIDVALIDITY": [str(self.mailbox.uidvalidity).encode()]}

    def status(self, folder, items):
        return {"UIDVALIDITY": self.mailbox.uidvalidity}


class FakeClient:
    untagged_responses: dict = {}


class FakeMailbox:
    email_message_class = MailMessage

    def __init__(self, raw_by_uid, uidvalidity=7):
        self.raw_by_uid = raw_by_uid
        self.uidvalidity = uidvalidity
        self.client = FakeClient()
        self.folder = FakeFolder(self)

    def uids(self, criteria):
        m = re.search(r"UID (\d+):\*", str(criteria))
        start = int(m.group(1)) if m else 1
        found = [u for u in sorted(self.raw_by_uid) if u >= start]
        return [str(u) for u in (found or sorted(self.raw_by_uid)[-1:])]

    def fetch(self, criteria, limit=None, reverse=False, mark_seen=False):
        wanted = [int(u) for u in re.findall(r"\d+", str(criteria))]
        for uid in sorted(self.raw_by_uid):
            if uid in wanted:
                yield self.email_message_class(
                    [(f"{uid} (UID {uid} FLAGS ())".encode(), self.raw_by_uid[uid])])


@contextlib.contextmanager
def _imap(mailbox):
    @contextlib.contextmanager
    def session(_cfg):
        yield mailbox

    with (
        patch("istota.skills.email.imap_session", session),
        patch("istota.skills.email._folder_uidvalidity",
              side_effect=lambda mb, folder: mb.uidvalidity),
        patch("istota.transport.email.inbound.ensure_user_directories_v2") as dirs,
        patch("istota.transport.email.held_attachments.ensure_user_directories_v2"),
        patch("istota.transport.email.inbound.upload_file_to_inbox_v2",
              side_effect=lambda c, u, p, n: f"/Users/{u}/inbox/{n}") as poll_upload,
        patch("istota.transport.email.held_attachments.upload_file_to_inbox_v2",
              side_effect=lambda c, u, p, n: f"/Users/{u}/inbox/{n}") as held_upload,
    ):
        yield {"poll_upload": poll_upload, "held_upload": held_upload, "dirs": dirs}


def _held_task(config):
    with db.get_db(config.db_path) as conn:
        row = conn.execute("SELECT task_id FROM processed_emails").fetchone()
        return db.get_task(conn, row["task_id"])


def _held_flag(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT attachments_held FROM processed_emails").fetchone()[0]


def _files_under(path):
    return [p for p in path.rglob("*") if p.is_file()]


def test_a_held_mail_writes_no_attachment_anywhere(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        created = poll_emails(config)

    assert len(created) == 1
    task = _held_task(config)
    assert task.status == "pending_confirmation"
    assert seen["poll_upload"].call_count == 0
    assert seen["dirs"].call_count == 0
    assert _files_under(config.temp_dir) == []
    assert not task.attachments
    assert "invoice.pdf" in task.prompt and "photo.jpg" in task.prompt
    assert "/inbox/" not in task.prompt
    assert _held_flag(config) == 1


def test_an_unheld_mail_still_saves_its_attachments_at_once(config):
    mailbox = FakeMailbox({1: _mail("alice@test.com")})
    with _imap(mailbox) as seen:
        poll_emails(config)

    assert seen["poll_upload"].call_count == 2
    assert _held_flag(config) == 0


def test_an_approved_mail_fetches_its_attachments_before_it_runs(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        task = fetch_held_attachments(config, _held_task(config))

        assert seen["held_upload"].call_count == 2
    assert sorted(p.rsplit("_", 1)[-1] for p in task.attachments) == ["invoice.pdf", "photo.jpg"]
    assert "saved to your inbox" in task.prompt
    assert "/inbox/" in task.prompt
    assert _held_flag(config) == 0
    with db.get_db(config.db_path) as conn:
        stored = db.get_task(conn, task.id)
    assert stored.attachments == task.attachments and stored.prompt == task.prompt


def test_a_second_run_does_not_fetch_again(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        task = fetch_held_attachments(config, _held_task(config))
        fetch_held_attachments(config, task)

        assert seen["held_upload"].call_count == 2


def test_a_mail_gone_from_the_mailbox_says_so_and_runs_without_them(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        mailbox.raw_by_uid.clear()
        task = fetch_held_attachments(config, _held_task(config))

        assert seen["held_upload"].call_count == 0
    assert not task.attachments
    assert "could not be retrieved" in task.prompt
    assert _held_flag(config) == 0


def test_a_recreated_mailbox_is_never_read_by_the_old_uid(config):
    """A new UIDVALIDITY means uid 1 may be somebody else's message now."""
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        mailbox.uidvalidity = 99
        mailbox.raw_by_uid[1] = _mail("someone@else.test", names=("other.pdf",))
        task = fetch_held_attachments(config, _held_task(config))

        assert seen["held_upload"].call_count == 0
    assert "other.pdf" not in task.prompt
    assert "could not be retrieved" in task.prompt


def test_a_mailbox_that_cannot_be_reached_leaves_the_mark_for_a_retry(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox):
        poll_emails(config)
    task = _held_task(config)

    @contextlib.contextmanager
    def down(_cfg):
        raise OSError("connection refused")
        yield

    with patch("istota.skills.email.imap_session", down), pytest.raises(OSError):
        fetch_held_attachments(config, task)
    assert _held_flag(config) == 1


def _approve(config):
    from istota import confirmations

    with db.get_db(config.db_path) as conn:
        assert confirmations.approve(conn, _held_task(config), config=config) is False


def test_approval_then_the_run_gets_the_attachments_through_the_scheduler(config):
    from istota.scheduler import process_one_task

    mailbox = FakeMailbox({1: _mail(STRANGER)})
    seen_tasks = []

    def fake_exec(task, config, user_resources, *, dry_run=False, event_writer=None, **kw):
        seen_tasks.append(task)
        return (True, "Done.", None, None)

    with _imap(mailbox) as seen:
        poll_emails(config)
        _approve(config)
        assert seen["held_upload"].call_count == 0  # approving alone fetches nothing
        with patch("istota.scheduler.execute_task", side_effect=fake_exec):
            process_one_task(config)

        assert seen["held_upload"].call_count == 2
    (ran,) = seen_tasks
    assert "saved to your inbox" in ran.prompt
    assert len(ran.attachments) == 2
    assert _held_flag(config) == 0


def test_an_unreachable_mailbox_fails_the_attempt_for_a_retry(config):
    from istota.scheduler import HELD_ATTACHMENTS_UNREACHABLE, process_one_task

    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox):
        poll_emails(config)
        _approve(config)

    @contextlib.contextmanager
    def down(_cfg):
        raise OSError("connection refused")
        yield

    with (patch("istota.skills.email.imap_session", down),
          patch("istota.scheduler.execute_task") as execute):
        process_one_task(config)

    assert execute.call_count == 0
    task = _held_task(config)
    assert task.status == "pending" and task.attempt_count == 1
    assert _held_flag(config) == 1
    assert HELD_ATTACHMENTS_UNREACHABLE in (task.error or task.result or "")


def test_a_retry_of_the_task_fetches_the_held_attachments_too(config):
    """Review of ISSUE-1113: `!retry` makes a new task, and the marked row is
    keyed to the original, so the retry ran with the held block and no files."""
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        original = _held_task(config)
        with db.get_db(config.db_path) as conn:
            child_id = db.create_task(conn, prompt=original.prompt, user_id="alice",
                                      source_type="email", parent_task_id=original.id)
            child = db.get_task(conn, child_id)
        task = fetch_held_attachments(config, child)

        assert seen["held_upload"].call_count == 2
    assert "saved to your inbox" in task.prompt
    assert _held_flag(config) == 0


def test_the_last_attempt_runs_without_them_and_says_so(config):
    """Review of ISSUE-1113: failing every attempt left an approved mail
    unanswered, and in a thread room nobody was told."""
    from istota.scheduler import process_one_task

    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox):
        poll_emails(config)
        _approve(config)
    with db.get_db(config.db_path) as conn:
        task = _held_task(config)
        conn.execute("UPDATE tasks SET attempt_count = max_attempts - 1 WHERE id = ?", (task.id,))

    @contextlib.contextmanager
    def down(_cfg):
        raise OSError("connection refused")
        yield

    seen_tasks = []

    def fake_exec(task, config, user_resources, *, dry_run=False, event_writer=None, **kw):
        seen_tasks.append(task)
        return (True, "Done.", None, None)

    with (patch("istota.skills.email.imap_session", down),
          patch("istota.scheduler.execute_task", side_effect=fake_exec)):
        process_one_task(config)

    (ran,) = seen_tasks
    assert "could not be retrieved" in ran.prompt
    assert "still in the mailbox; saved" not in ran.prompt
    assert _held_flag(config) == 0


def test_the_room_row_of_an_approved_mail_loses_the_held_block(config):
    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox):
        poll_emails(config)
        task = _held_task(config)
        with db.get_db(config.db_path) as conn:
            # The row approval stores in the mail's room, from the held prompt.
            conn.execute(
                "INSERT INTO messages (room_token, role, body, task_id, origin_surface) "
                "VALUES ('rm_mail', 'user', ?, ?, 'email')",
                (task.prompt, task.id),
            )
        fetch_held_attachments(config, task)

    with db.get_db(config.db_path) as conn:
        body = conn.execute("SELECT body FROM messages WHERE task_id = ?", (task.id,)).fetchone()[0]
    assert "still in the mailbox; saved" not in body
    assert "saved to your inbox" in body


def test_a_dry_run_fetches_nothing(config):
    from istota.scheduler import process_one_task

    mailbox = FakeMailbox({1: _mail(STRANGER)})
    with _imap(mailbox) as seen:
        poll_emails(config)
        _approve(config)
        with patch("istota.scheduler.execute_task", return_value=(True, "ok", None, None)):
            process_one_task(config, dry_run=True)

        assert seen["held_upload"].call_count == 0
    assert _held_flag(config) == 1
