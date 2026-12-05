"""The number of attachments a mail can put in the inbox is bounded (ISSUE-1069).

The attachment caps were bytes only, so empty parts cost nothing against them:
one mail with thousands of empty attachments, held for confirmation, still
wrote every part into the user's inbox and listed every name in the prompt.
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


def _with_attachments(n, sender="alice@test.com"):
    parts = [
        f"From: {sender}\r\nTo: bot+alice@test.com\r\nSubject: files\r\n"
        "Message-ID: <many@test.com>\r\nDate: Mon, 01 Jan 2026 10:00:00 +0000\r\n"
        'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="B"\r\n\r\n'
        "--B\r\nContent-Type: text/plain\r\n\r\nsee attached\r\n"
    ]
    for i in range(n):
        parts.append(
            "--B\r\nContent-Type: application/octet-stream\r\n"
            f"Content-Disposition: attachment; filename=f{i}.bin\r\n\r\nx\r\n"
        )
    parts.append("--B--\r\n")
    return "".join(parts).encode()


class FakeFolder:
    def set(self, folder, readonly=False):
        pass

    def status(self, folder, items):
        return {"UIDVALIDITY": 1}


class FakeMailbox:
    email_message_class = MailMessage

    def __init__(self, raw_by_uid):
        self.raw_by_uid = raw_by_uid
        self.folder = FakeFolder()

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


def _poll(config, mailbox):
    @contextlib.contextmanager
    def session(_cfg):
        yield mailbox

    with (
        patch("istota.skills.email.imap_session", session),
        patch("istota.skills.email._folder_uidvalidity", return_value=1),
        patch("istota.transport.email.inbound.ensure_user_directories_v2"),
        patch("istota.transport.email.inbound.upload_file_to_inbox_v2",
              side_effect=lambda c, u, p, n: f"/Users/{u}/inbox/{n}") as upload,
    ):
        created = poll_emails(config)
    return created, upload


def _prompt(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT prompt FROM tasks ORDER BY id DESC LIMIT 1").fetchone()[0]


def test_a_mail_saves_at_most_the_configured_number_of_attachments(config):
    config.scheduler.email_max_attachments = 5
    created, upload = _poll(config, FakeMailbox({1: _with_attachments(2000)}))

    assert len(created) == 1
    assert upload.call_count == 5
    prompt = _prompt(config)
    assert len(prompt) < 4000
    # 5 saved; of the 1995 skipped, 20 are named and the rest counted.
    assert "and 1975 more" in prompt


def test_a_held_mail_from_a_stranger_saves_nothing_and_names_a_bounded_list(config):
    """A held mail leaves its attachments in the mailbox until it is approved
    (`test_email_held_attachments.py`); its prompt still lists a bounded set."""
    created, upload = _poll(
        config, FakeMailbox({1: _with_attachments(2000, sender="stranger@elsewhere.test")}),
    )

    assert len(created) == 1
    assert upload.call_count == 0
    prompt = _prompt(config)
    assert len(prompt) < 6000
    assert "and 1980 more" in prompt


def test_zero_means_no_cap(config):
    config.scheduler.email_max_attachments = 0
    _, upload = _poll(config, FakeMailbox({1: _with_attachments(30)}))

    assert upload.call_count == 30


def test_parts_sharing_one_name_are_still_counted_as_not_retrieved(config):
    """A name diff alone cannot see them: every declared `scan.pdf` matches
    the first saved copy, so the prompt said nothing about the rest."""
    config.scheduler.email_max_attachments = 5
    raw = _with_attachments(200).replace(b"filename=f", b"filename=scan").replace(
        b".bin", b".pdf")
    raw = re.sub(rb"filename=scan\d+\.pdf", b"filename=scan.pdf", raw)
    _, upload = _poll(config, FakeMailbox({1: raw}))

    assert upload.call_count == 5
    assert "195 attachments" in _prompt(config)


def test_a_negative_setting_means_no_cap_like_the_byte_caps(config):
    config.scheduler.email_max_attachments = -1
    _, upload = _poll(config, FakeMailbox({1: _with_attachments(30)}))

    assert upload.call_count == 30
