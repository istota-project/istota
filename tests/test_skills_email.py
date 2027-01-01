"""Tests for skills/email.py module."""

import json
import smtplib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from istota.skills.email import (
    Email,
    EmailConfig,
    _config_from_env,
    _parse_email_date,
    _sanitize_header,
    _write_deferred_sent_email,
    cmd_send,
    list_emails,
    main,
    read_email,
    reply_subject,
)
from istota.config import Config, EmailConfig as AppEmailConfig
from istota.mail.send import OutboundMail, Sender, bot_sender, deliver


def _send(econf, **fields):
    """Send through the seam's SMTP backend."""
    return deliver(
        Config(email=AppEmailConfig(bot_email=econf.bot_email)), user_id="alice", sender=bot_sender(econf),
        mail=OutboundMail(**fields), origin="approved", limited=False,
    )


@pytest.fixture
def email_config():
    return EmailConfig(
        imap_host="imap.test.com",
        imap_port=993,
        imap_user="user@test.com",
        imap_password="secret",
        smtp_host="smtp.test.com",
        smtp_port=587,
        bot_email="bot@test.com",
    )


def _make_mock_mailbox(messages=None):
    """Create a mock MailBox context manager with optional messages."""
    mock_mb = MagicMock()
    mock_mb.__enter__ = MagicMock(return_value=mock_mb)
    mock_mb.__exit__ = MagicMock(return_value=False)
    if messages is not None:
        mock_mb.fetch.return_value = messages
    return mock_mb


def _make_mock_message(uid="123", subject="Test Subject", from_="alice@example.com",
                       date_str="Mon, 27 Jan 2025 12:00:00 +0000", flags=None,
                       text="Hello body", html="", attachments=None, headers=None):
    """Create a mock email message."""
    msg = MagicMock()
    msg.uid = uid
    msg.subject = subject
    msg.from_ = from_
    msg.date_str = date_str
    msg.flags = flags or []
    msg.text = text
    msg.html = html
    msg.attachments = attachments or []
    msg.headers = headers or {}
    return msg


# --- list_emails tests ---


class TestEmailOperations:
    @patch("istota.skills.email._get_mailbox")
    def test_list_emails(self, mock_get_mb, email_config):
        mock_msg = _make_mock_message()
        mock_mb = _make_mock_mailbox([mock_msg])
        mock_get_mb.return_value = mock_mb

        result = list_emails(config=email_config)

        assert len(result) == 1
        assert result[0].id == "123"
        assert result[0].subject == "Test Subject"
        assert result[0].sender == "alice@example.com"
        assert result[0].is_read is False
        mock_mb.login.assert_called_once_with("user@test.com", "secret")
        mock_mb.folder.set.assert_called_once_with("INBOX")

    @patch("istota.skills.email._get_mailbox")
    def test_list_emails_seen_flag(self, mock_get_mb, email_config):
        mock_msg = _make_mock_message(flags=["\\Seen"])
        mock_mb = _make_mock_mailbox([mock_msg])
        mock_get_mb.return_value = mock_mb

        result = list_emails(config=email_config)
        assert result[0].is_read is True

    @patch("istota.skills.email.AND", create=True)
    @patch("istota.skills.email._get_mailbox")
    def test_read_email(self, mock_get_mb, mock_and, email_config):
        mock_msg = _make_mock_message(
            uid="456",
            subject="Important",
            text="Email body content",
            headers={
                "message-id": ("<abc@example.com>",),
                "references": ("<ref1@example.com>",),
            },
        )
        mock_mb = _make_mock_mailbox([mock_msg])
        mock_get_mb.return_value = mock_mb

        result = read_email("456", config=email_config)

        assert isinstance(result, Email)
        assert result.id == "456"
        assert result.subject == "Important"
        assert result.body == "Email body content"
        assert result.message_id == "<abc@example.com>"
        assert result.references == "<ref1@example.com>"

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_send_email(self, mock_smtp_class, mock_save, email_config):
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(email_config, to=("bob@example.com",), subject="Hello", body="Test body")

        mock_smtp_class.assert_called_once_with("smtp.test.com", 587, timeout=60)
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("user@test.com", "secret")
        mock_server.send_message.assert_called_once()

        # Verify the message content
        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg["To"] == "bob@example.com"
        assert sent_msg["Subject"] == "Hello"
        assert sent_msg["From"] == "Istota <bot@test.com>"
        assert sent_msg["Message-ID"] is not None

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_reply_with_threading(self, mock_smtp_class, mock_save, email_config):
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(
            email_config,
            to=("alice@example.com",),
            subject=reply_subject("Meeting"),
            body="Sure, I'll be there",
            in_reply_to="<orig123@example.com>",
            references="<ref1@example.com> <orig123@example.com>",
        )

        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg["In-Reply-To"] == "<orig123@example.com>"
        assert sent_msg["References"] == "<ref1@example.com> <orig123@example.com>"
        assert sent_msg["Subject"] == "Re: Meeting"

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_reply_already_has_re_prefix(self, mock_smtp_class, mock_save, email_config):
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(
            email_config, to=("alice@example.com",),
            subject=reply_subject("Re: Meeting"), body="Confirmed",
        )

        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg["Subject"] == "Re: Meeting"
        # Should NOT double the Re: prefix
        assert not sent_msg["Subject"].startswith("Re: Re:")

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_reply_uses_in_reply_to_as_references_fallback(
        self, mock_smtp_class, mock_save, email_config
    ):
        """When references is None but in_reply_to is set, use it as References."""
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(
            email_config, to=("alice@example.com",), subject=reply_subject("Topic"),
            body="Reply", in_reply_to="<orig@example.com>", references=None,
        )

        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg["References"] == "<orig@example.com>"

    def test_the_smtp_backend_requires_an_email_config(self):
        sender = Sender(backend="smtp", kind="bot", email_config=None, from_addr="bot@test.com")
        with pytest.raises(ValueError, match="email_config"):
            deliver(Config(email=AppEmailConfig(bot_email="bot@test.com")), user_id="alice", sender=sender,
                    mail=OutboundMail(to=("x@y.com",)), origin="approved", limited=False)

    def test_list_emails_requires_config(self):
        with pytest.raises(ValueError, match="config is required"):
            list_emails(config=None)


# --- _parse_email_date tests ---


class TestParseEmailDate:
    def test_rfc2822_format(self):
        result = _parse_email_date("Tue, 27 Jan 2026 11:19:17 +0000")
        assert result is not None
        assert result.year == 2026
        assert result.month == 1
        assert result.day == 27

    def test_iso8601_format(self):
        result = _parse_email_date("2026-01-27 14:47+00:00")
        assert result is not None
        assert result.year == 2026
        assert result.hour == 14
        assert result.minute == 47

    def test_iso8601_with_timezone_offset(self):
        result = _parse_email_date("2026-01-26 08:17-08:00")
        assert result is not None
        assert result.year == 2026

    def test_invalid_date_returns_none(self):
        result = _parse_email_date("not a date at all")
        assert result is None

    def test_empty_string_returns_none(self):
        result = _parse_email_date("")
        assert result is None


# --- CLI tests ---


class TestConfigFromEnv:
    def test_builds_config_from_env(self, monkeypatch):
        monkeypatch.setenv("SMTP_HOST", "smtp.test.com")
        monkeypatch.setenv("SMTP_PORT", "465")
        monkeypatch.setenv("SMTP_USER", "sender@test.com")
        monkeypatch.setenv("SMTP_PASSWORD", "pass123")
        monkeypatch.setenv("SMTP_FROM", "bot@test.com")
        monkeypatch.setenv("IMAP_HOST", "imap.test.com")
        monkeypatch.setenv("IMAP_PORT", "993")
        monkeypatch.setenv("IMAP_USER", "imap@test.com")
        monkeypatch.setenv("IMAP_PASSWORD", "imappass")

        config = _config_from_env()

        assert config.smtp_host == "smtp.test.com"
        assert config.smtp_port == 465
        assert config.smtp_user == "sender@test.com"
        assert config.smtp_password == "pass123"
        assert config.bot_email == "bot@test.com"
        assert config.imap_host == "imap.test.com"
        assert config.imap_port == 993
        assert config.imap_user == "imap@test.com"
        assert config.imap_password == "imappass"

    def test_missing_smtp_host_raises(self, monkeypatch):
        monkeypatch.delenv("SMTP_HOST", raising=False)
        with pytest.raises(ValueError, match="SMTP_HOST"):
            _config_from_env()

    def test_defaults_for_optional_vars(self, monkeypatch):
        monkeypatch.setenv("SMTP_HOST", "smtp.test.com")
        # Clear everything else
        for var in ["SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                     "IMAP_HOST", "IMAP_PORT", "IMAP_USER", "IMAP_PASSWORD"]:
            monkeypatch.delenv(var, raising=False)

        config = _config_from_env()
        assert config.smtp_port == 587
        assert config.imap_port == 993
        assert config.smtp_user == ""
        assert config.bot_email == ""


class TestCmdSend:
    @pytest.fixture(autouse=True)
    def _gate_off(self, outbound_gate_off, monkeypatch):
        """Send mechanics, not approval policy — see the fixture's docstring.

        `SMTP_HOST` is what says the bot box is configured; the proxy exports
        it only when `[email]` is enabled.
        """
        monkeypatch.setenv("SMTP_HOST", "smtp.test.com")

    @patch("istota.skills.email._config_from_env")
    @patch("istota.skills.email._send_smtp", return_value="saved")
    def test_send_basic(self, mock_send, mock_config):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )
        args = MagicMock(account=None, send_from=None, as_user=False)
        args.to = "alice@example.com"
        args.subject = "Hello"
        args.body = "Test body"
        args.body_file = None
        args.html = False
        args.cc = None
        args.bcc = None
        args.attach = None
        args.reply_to = None

        result = cmd_send(args)

        mock_send.assert_called_once()
        msg, econf = mock_send.call_args.args
        assert econf is mock_config.return_value
        assert mock_send.call_args.kwargs == {
            "recipients": ["alice@example.com"], "sent_folder": "Sent Items",
            "envelope_from": None,
        }
        assert msg["To"] == "alice@example.com"
        assert msg["From"] == "Istota <bot@test.com>"
        assert msg["Subject"] == "Hello"
        assert msg["Reply-To"] == "bot+alice@test.com"
        assert msg.get_content().strip() == "Test body"
        assert result == {
            "status": "ok", "message_id": msg["Message-ID"],
            "to": "alice@example.com", "cc": [],
            "subject": "Hello", "attachments": [],
        }

    @patch("istota.skills.email._config_from_env")
    @patch("istota.skills.email._send_smtp", return_value="saved")
    def test_send_html(self, mock_send, mock_config):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )
        args = MagicMock(account=None, send_from=None, as_user=False)
        args.to = "bob@example.com"
        args.subject = "Report"
        args.body = "<h1>Report</h1>"
        args.body_file = None
        args.html = True

        cmd_send(args)

        mock_send.assert_called_once()
        msg = mock_send.call_args.args[0]
        html = msg.get_body(preferencelist=("html",))
        assert "<h1>Report</h1>" in html.get_content()

    @patch("istota.skills.email._config_from_env")
    @patch("istota.skills.email._send_smtp", return_value="saved")
    def test_send_body_file(self, mock_send, mock_config, tmp_path):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )
        body_file = tmp_path / "body.html"
        body_file.write_text("<p>Hello from file</p>")

        args = MagicMock(account=None, send_from=None, as_user=False)
        args.to = "bob@example.com"
        args.subject = "File body"
        args.body = None
        args.body_file = str(body_file)
        args.html = True

        cmd_send(args)

        mock_send.assert_called_once()
        msg = mock_send.call_args.args[0]
        html = msg.get_body(preferencelist=("html",))
        assert "<p>Hello from file</p>" in html.get_content()

    @patch("istota.skills.email._config_from_env")
    def test_send_no_body_raises(self, mock_config):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )
        args = MagicMock(account=None, send_from=None, as_user=False)
        args.to = "bob@example.com"
        args.subject = "Empty"
        args.body = None
        args.body_file = None
        args.html = False

        with pytest.raises(ValueError, match="--body or --body-file"):
            cmd_send(args)


class TestEmailCLIMain:
    @pytest.fixture(autouse=True)
    def _gate_off(self, outbound_gate_off, monkeypatch):
        """Send mechanics, not approval policy — see the fixture's docstring.

        `SMTP_HOST` is what says the bot box is configured; the proxy exports
        it only when `[email]` is enabled.
        """
        monkeypatch.setenv("SMTP_HOST", "smtp.test.com")

    @patch("istota.skills.email._config_from_env")
    @patch("istota.skills.email._send_smtp", return_value="saved")
    def test_main_send(self, mock_send, mock_config, capsys):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )

        main(["send", "--to", "alice@test.com", "--subject", "Hi", "--body", "Hello"])

        mock_send.assert_called_once()
        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"
        assert output["to"] == "alice@test.com"

    @patch("istota.skills.email._config_from_env")
    @patch("istota.skills.email._send_smtp")
    def test_main_send_error(self, mock_send, mock_config, capsys):
        mock_config.return_value = EmailConfig(
            imap_host="", imap_port=993, imap_user="", imap_password="",
            smtp_host="smtp.test.com", smtp_port=587, bot_email="bot@test.com",
        )
        mock_send.side_effect = smtplib.SMTPAuthenticationError(535, b"Auth failed")

        with pytest.raises(SystemExit) as exc_info:
            main(["send", "--to", "alice@test.com", "--subject", "Hi", "--body", "Hello"])

        assert exc_info.value.code == 1
        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "error"
        assert "Auth failed" in output["error"]

    def test_main_missing_command(self):
        with pytest.raises(SystemExit):
            main([])

    def test_main_output(self, tmp_path, capsys):
        deferred_dir = tmp_path / "deferred"
        deferred_dir.mkdir()
        env = {"ISTOTA_TASK_ID": "99", "ISTOTA_DEFERRED_DIR": str(deferred_dir)}
        with patch.dict("os.environ", env):
            main(["output", "--subject", "Test Subject", "--body", "Hello world"])

        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "ok"

        # Verify the deferred file was written correctly
        out_file = deferred_dir / "task_99_email_output.json"
        assert out_file.exists()
        data = json.loads(out_file.read_text())
        assert data["subject"] == "Test Subject"
        assert data["body"] == "Hello world"
        assert data["format"] == "plain"

    def test_main_output_html(self, tmp_path, capsys):
        deferred_dir = tmp_path / "deferred"
        deferred_dir.mkdir()
        env = {"ISTOTA_TASK_ID": "100", "ISTOTA_DEFERRED_DIR": str(deferred_dir)}
        with patch.dict("os.environ", env):
            main(["output", "--subject", "HTML", "--body", "<p>Hi</p>", "--html"])

        out_file = deferred_dir / "task_100_email_output.json"
        data = json.loads(out_file.read_text())
        assert data["format"] == "html"
        assert data["body"] == "<p>Hi</p>"

    def test_main_output_body_file(self, tmp_path, capsys):
        deferred_dir = tmp_path / "deferred"
        deferred_dir.mkdir()
        # `--body-file` is stamped `EGRESS` (ISSUE-447): the bytes become an
        # outgoing message, so the one root is the sender's own workspace —
        # not the deferred dir the op file goes to.
        workspace = tmp_path / "mount" / "Users" / "alice"
        workspace.mkdir(parents=True)
        body_file = workspace / "body.txt"
        body_file.write_text("Body from file")
        env = {
            "ISTOTA_TASK_ID": "101",
            "ISTOTA_DEFERRED_DIR": str(deferred_dir),
            "NEXTCLOUD_MOUNT_PATH": str(tmp_path / "mount"),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env):
            main(["output", "--subject", "S", "--body-file", str(body_file)])

        out_file = deferred_dir / "task_101_email_output.json"
        data = json.loads(out_file.read_text())
        assert data["body"] == "Body from file"

    def test_main_output_no_subject(self, tmp_path, capsys):
        deferred_dir = tmp_path / "deferred"
        deferred_dir.mkdir()
        env = {"ISTOTA_TASK_ID": "102", "ISTOTA_DEFERRED_DIR": str(deferred_dir)}
        with patch.dict("os.environ", env):
            main(["output", "--body", "Reply body"])

        out_file = deferred_dir / "task_102_email_output.json"
        data = json.loads(out_file.read_text())
        assert data["subject"] is None
        assert data["body"] == "Reply body"

    def test_output_missing_env_vars(self, capsys):
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(SystemExit):
                main(["output", "--body", "test"])
        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "error"


# --- _write_deferred_sent_email tests ---


class TestWriteDeferredSentEmail:
    def test_skips_when_env_vars_missing(self, tmp_path):
        with patch.dict("os.environ", {}, clear=True):
            _write_deferred_sent_email("<id@x>", "alice@example.com", "Hi")
        # Nothing should have been written anywhere
        assert list(tmp_path.iterdir()) == []

    def test_writes_entry(self, tmp_path):
        env = {
            "ISTOTA_TASK_ID": "42",
            "ISTOTA_DEFERRED_DIR": str(tmp_path),
            "ISTOTA_USER_ID": "alice",
            "ISTOTA_CONVERSATION_TOKEN": "tok123",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg-1@test.com>", "bob@example.com", "Hello")

        out_file = tmp_path / "task_42_sent_emails.json"
        assert out_file.exists()
        data = json.loads(out_file.read_text())
        assert data == [
            {
                "message_id": "<msg-1@test.com>",
                "to_addr": "bob@example.com",
                "to": ["bob@example.com"],
                "cc": [],
                "subject": "Hello",
                "in_reply_to": None,
                "references": None,
                "body": None,
                "conversation_token": "tok123",
                "user_id": "alice",
            }
        ]

    def test_cc_is_recorded_with_to(self, tmp_path):
        env = {"ISTOTA_TASK_ID": "42", "ISTOTA_DEFERRED_DIR": str(tmp_path)}
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<m@x>", "bob@example.com", "Hi",
                                       cc=["cy@example.com"], body="text")

        entry = json.loads((tmp_path / "task_42_sent_emails.json").read_text())[0]
        assert entry["to_addr"] == "bob@example.com, cy@example.com"
        assert (entry["to"], entry["cc"], entry["body"]) == (
            ["bob@example.com"], ["cy@example.com"], "text")

    def test_appends_multiple_entries(self, tmp_path):
        env = {
            "ISTOTA_TASK_ID": "42",
            "ISTOTA_DEFERRED_DIR": str(tmp_path),
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg-1@x>", "a@example.com", "First")
            _write_deferred_sent_email("<msg-2@x>", "b@example.com", "Second")

        data = json.loads((tmp_path / "task_42_sent_emails.json").read_text())
        assert [e["message_id"] for e in data] == ["<msg-1@x>", "<msg-2@x>"]
        assert [e["to_addr"] for e in data] == ["a@example.com", "b@example.com"]

    def test_recovers_from_corrupt_existing_file(self, tmp_path):
        env = {
            "ISTOTA_TASK_ID": "42",
            "ISTOTA_DEFERRED_DIR": str(tmp_path),
        }
        (tmp_path / "task_42_sent_emails.json").write_text("not json")

        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "a@example.com", "Subj")

        data = json.loads((tmp_path / "task_42_sent_emails.json").read_text())
        assert len(data) == 1
        assert data[0]["message_id"] == "<msg@x>"


class TestTheSendIsRecordedDirectly:
    """The row a correspondent's reply threads back against is written into
    the database at the send, deferred dir or not (ISSUE-233, ISSUE-1625)."""

    @pytest.fixture
    def task_db(self, tmp_path):
        from istota import db

        path = tmp_path / "istota.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            task_id = db.create_task(
                conn,
                prompt="send the invoice",
                user_id="alice",
                source_type="scheduled",
                conversation_token="room7",
            )
        return path, task_id

    def _rows(self, path):
        from istota import db

        with db.get_db(path) as conn:
            return conn.execute(
                'SELECT user_id, message_id, to_addr, subject, task_id, '
                'conversation_token, origin_target FROM sent_emails'
            ).fetchall()

    def test_direct_write_when_no_deferred_dir(self, task_db):
        path, task_id = task_db
        env = {
            "ISTOTA_TASK_ID": str(task_id),
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

        rows = self._rows(path)
        assert len(rows) == 1
        assert rows[0]["message_id"] == "<msg@x>"
        assert rows[0]["to_addr"] == "vendor@example.com"
        assert rows[0]["subject"] == "Invoice"

    def test_direct_write_carries_task_identity(self, task_db):
        """The row must be attributed the same way the deferred replay would —
        every identity field read off the task row, not off the env."""
        path, task_id = task_db
        env = {
            "ISTOTA_TASK_ID": str(task_id),
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

        row = self._rows(path)[0]
        assert row["user_id"] == "alice"
        assert row["task_id"] == task_id
        assert row["conversation_token"] == "room7"
        assert row["origin_target"]

    def test_refuses_when_env_user_is_not_the_tasks_user(self, task_db):
        """The task row is the identity, but the env chose which row. A
        disagreement means the env is not describing this task, so the send
        must not be attributed to another user's conversation."""
        path, task_id = task_db
        env = {
            "ISTOTA_TASK_ID": str(task_id),
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "mallory",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")
        assert self._rows(path) == []

    def test_reply_threads_back_against_the_direct_row(self, task_db):
        """The point of the row: an inbound reply quoting the Message-ID must
        resolve to the originating task."""
        from istota import db

        path, task_id = task_db
        env = {
            "ISTOTA_TASK_ID": str(task_id),
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

        with db.get_db(path) as conn:
            found = db.find_sent_email_by_references(conn, ["<msg@x>"])
        assert found is not None
        assert found.task_id == task_id

    def test_a_deferred_dir_does_not_put_the_record_off(self, task_db, tmp_path):
        """ISSUE-1625: a reply can arrive before the task ends, so the row is
        written at the send, and no file is left to record it again."""
        path, task_id = task_db
        deferred = tmp_path / "deferred"
        deferred.mkdir()
        env = {
            "ISTOTA_TASK_ID": str(task_id),
            "ISTOTA_DEFERRED_DIR": str(deferred),
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

        assert [r["message_id"] for r in self._rows(path)] == ["<msg@x>"]
        assert list(deferred.iterdir()) == []

    def test_a_send_the_database_refused_is_left_for_the_replay(self, tmp_path):
        broken = tmp_path / "istota.db"
        broken.write_text("this is not a sqlite file")
        deferred = tmp_path / "deferred"
        deferred.mkdir()
        env = {
            "ISTOTA_TASK_ID": "1",
            "ISTOTA_DEFERRED_DIR": str(deferred),
            "ISTOTA_DB_PATH": str(broken),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

        (entry,) = json.loads((deferred / "task_1_sent_emails.json").read_text())
        assert entry["message_id"] == "<msg@x>"

    def test_no_task_id_is_still_a_noop(self, task_db):
        """An ad-hoc CLI send outside any task has nothing to attribute the row
        to, so it stays untracked — unchanged behaviour."""
        path, _ = task_db
        with patch.dict("os.environ", {"ISTOTA_DB_PATH": str(path)}, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")
        assert self._rows(path) == []

    def test_no_db_path_is_a_noop(self):
        with patch.dict("os.environ", {"ISTOTA_TASK_ID": "1"}, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

    def test_db_failure_does_not_raise(self, tmp_path):
        """The mail is already gone by the time this runs — a DB problem must
        not turn a delivered send into a failed task."""
        broken = tmp_path / "istota.db"
        broken.write_text("this is not a sqlite file")
        env = {
            "ISTOTA_TASK_ID": "1",
            "ISTOTA_DB_PATH": str(broken),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")

    def test_missing_db_file_is_not_created(self, tmp_path):
        """A path pointing at no file is a misconfiguration. Connecting would
        create an empty DB as a side effect of a function that only records."""
        missing = tmp_path / "istota.db"
        env = {
            "ISTOTA_TASK_ID": "1",
            "ISTOTA_DB_PATH": str(missing),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")
        assert not missing.exists()

    def test_non_numeric_task_id_does_not_raise(self, task_db):
        path, _ = task_db
        env = {
            "ISTOTA_TASK_ID": "not-a-number",
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")
        assert self._rows(path) == []

    def test_unknown_task_id_is_a_noop(self, task_db):
        """A task id with no row cannot be attributed; recording it under the
        env's user id would let an unsandboxed caller forge attribution."""
        path, _ = task_db
        env = {
            "ISTOTA_TASK_ID": "99999",
            "ISTOTA_DB_PATH": str(path),
            "ISTOTA_USER_ID": "alice",
        }
        with patch.dict("os.environ", env, clear=True):
            _write_deferred_sent_email("<msg@x>", "vendor@example.com", "Invoice")
        assert self._rows(path) == []


# --- _sanitize_header tests ---


class TestSanitizeHeader:
    def test_strips_newlines(self):
        assert _sanitize_header("Hello\nWorld") == "Hello World"

    def test_strips_carriage_returns(self):
        assert _sanitize_header("Hello\r\nWorld") == "Hello  World"

    def test_strips_leading_trailing_whitespace(self):
        assert _sanitize_header("  Hello  ") == "Hello"

    def test_passthrough_clean_string(self):
        assert _sanitize_header("Normal Subject") == "Normal Subject"

    def test_multiple_newlines(self):
        assert _sanitize_header("Line1\nLine2\nLine3") == "Line1 Line2 Line3"


class TestSendEmailSanitizesSubject:
    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_newlines_stripped_from_subject(self, mock_smtp_class, mock_save, email_config):
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(email_config, to=("bob@example.com",), subject="Hello\nWorld", body="Test body")

        sent_msg = mock_server.send_message.call_args[0][0]
        assert "\n" not in sent_msg["Subject"]
        assert sent_msg["Subject"] == "Hello World"

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_reply_newlines_stripped_from_subject(self, mock_smtp_class, mock_save, email_config):
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        _send(
            email_config, to=("alice@example.com",),
            subject=reply_subject("Meeting\nNotes"), body="Reply body",
        )

        sent_msg = mock_server.send_message.call_args[0][0]
        assert "\n" not in sent_msg["Subject"]
        assert sent_msg["Subject"] == "Re: Meeting Notes"

    @patch("istota.skills.email._save_to_sent")
    @patch("smtplib.SMTP")
    def test_reply_sanitizes_threading_headers(self, mock_smtp_class, mock_save, email_config):
        """Folded newlines in References/In-Reply-To from original email are stripped."""
        # `_send_smtp` opens the session explicitly rather than with `with`, so
        # that a QUIT failure after the server accepted the message cannot be
        # raised as though the send had been refused. The session is therefore
        # the constructor's return value, not an `__enter__` result.
        mock_server = mock_smtp_class.return_value

        # Simulate folded References header from original email
        folded_refs = "<msg1@example.com>\r\n <msg2@example.com>\r\n <msg3@example.com>"
        folded_reply_to = "<msg3@example.com>\r\n"

        _send(
            email_config, to=("alice@example.com",), subject=reply_subject("Thread"),
            body="Reply", in_reply_to=folded_reply_to, references=folded_refs,
        )

        sent_msg = mock_server.send_message.call_args[0][0]
        assert "\n" not in sent_msg["In-Reply-To"]
        assert "\r" not in sent_msg["In-Reply-To"]
        assert "\n" not in sent_msg["References"]
        assert "\r" not in sent_msg["References"]
        assert sent_msg["In-Reply-To"] == "<msg3@example.com>"
        # \r\n each become space, plus original space = 3 spaces between IDs
        assert sent_msg["References"] == "<msg1@example.com>   <msg2@example.com>   <msg3@example.com>"


from istota.skills.email import AND as _AND


@pytest.mark.skipif(
    _AND is None,
    reason="imap_tools not installed (install with: uv sync --extra email)",
)
class TestACorrespondentsTurn:
    """On mail somebody else wrote only the reply can be made: the verbs that
    read the mailbox or send to an address of the model's choosing would hand
    the sender the host's mail, or a way past the thread's recipients."""

    REFUSED = [
        ["list"],
        ["read", "1"],
        ["search", "UNSEEN"],
        ["thread", "1"],
        ["attachments", "1", "--dest", "{deferred}/out"],
        ["from-senders", "--senders", "a@example.com"],
        ["newsletters", "--sources", "example.com"],
        ["signup-inbox", "--slug", "x"],
        ["accounts"],
        ["folders"],
        ["send", "--to", "a@example.com", "--subject", "s", "--body", "b"],
        ["reply", "1", "--body", "b"],
        ["reply-all", "1", "--body", "b"],
        ["forward", "1", "--to", "a@example.com"],
        ["mark", "1", "read", "--confirmed"],
        ["delete", "1", "--confirmed"],
        ["watch", "--account", "gmail"],
        ["alias", "list"],
        ["alias", "new", "--service", "x"],
        ["alias", "inbox", "x@example.com"],
        ["alias", "revoke", "x@example.com"],
        ["answer-note", "1"],
        ["unanswered"],
        ["answer-filed", "1"],
    ]

    @pytest.fixture
    def turn(self, tmp_path, monkeypatch):
        deferred_dir = tmp_path / "deferred"
        deferred_dir.mkdir()
        monkeypatch.setenv("ISTOTA_TASK_ID", "99")
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred_dir))
        monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(tmp_path / "mount"))
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files,memory,calendar")
        monkeypatch.setenv("ISTOTA_TURN_AUTHOR", "correspondent")
        return deferred_dir

    @pytest.mark.parametrize("argv", REFUSED, ids=lambda argv: "-".join(argv[:2]))
    def test_every_other_verb_is_refused_before_anything_is_opened(
        self, argv, turn, capsys,
    ):
        argv = [arg.replace("{deferred}", str(turn)) for arg in argv]
        no_touch = AssertionError("nothing may be opened on this turn")
        with patch("istota.skills.email._get_mailbox", side_effect=no_touch) as mailbox, \
                patch("istota.skills.email._config_from_env", side_effect=no_touch) as env_config, \
                patch("istota.skills.email.resolve_account", side_effect=no_touch) as account, \
                patch("istota.mail.send.deliver", side_effect=no_touch) as send, \
                patch("istota.skills.email._scope_context", side_effect=no_touch) as scope, \
                pytest.raises(SystemExit) as exit_info:
            main(argv)

        assert exit_info.value.code == 1
        output = json.loads(capsys.readouterr().out)
        assert output["status"] == "error"
        assert output["reason"] == "not_owner_turn"
        assert "alice" in output["error"]
        for seam in (mailbox, env_config, account, send, scope):
            seam.assert_not_called()
        assert list(turn.iterdir()) == []

    def test_the_refused_list_is_every_verb_but_output(self):
        from istota.skills.email import build_parser

        subparsers = next(
            action for action in build_parser()._actions
            if getattr(action, "dest", None) == "command"
        )
        assert set(subparsers.choices) == {argv[0] for argv in self.REFUSED} | {"output"}

    def test_output_still_writes_the_reply(self, turn, capsys):
        main(["output", "--subject", "Re: Thursday", "--body", "Nothing on Thursday."])

        assert json.loads(capsys.readouterr().out)["status"] == "ok"
        data = json.loads((turn / "task_99_email_output.json").read_text())
        assert data["body"] == "Nothing on Thursday."

    def test_output_reads_a_body_file_from_the_task_dir_and_not_the_workspace(
        self, turn, tmp_path, capsys,
    ):
        body = turn / "body.txt"
        body.write_text("From the task's own directory.", encoding="utf-8")
        main(["output", "--body-file", str(body)])
        capsys.readouterr()
        data = json.loads((turn / "task_99_email_output.json").read_text())
        assert data["body"] == "From the task's own directory."

        workspace = tmp_path / "mount" / "Users" / "alice"
        workspace.mkdir(parents=True)
        (workspace / "USER.md").write_text("private", encoding="utf-8")
        with pytest.raises(SystemExit):
            main(["output", "--body-file", str(workspace / "USER.md")])
        assert json.loads(capsys.readouterr().out)["reason"] == "host_path_refused"

    @pytest.mark.parametrize("author", ["own", None])
    def test_the_users_own_turn_reaches_the_verb(self, author, turn, monkeypatch, capsys):
        if author is None:
            monkeypatch.delenv("ISTOTA_TURN_AUTHOR")
        else:
            monkeypatch.setenv("ISTOTA_TURN_AUTHOR", author)
        with patch("istota.skills.email.cmd_list", return_value={"status": "ok"}) as verb:
            main(["list"])

        verb.assert_called_once()
        assert json.loads(capsys.readouterr().out)["status"] == "ok"


class TestDownloadAttachmentsSecurity:
    """Every attachment name is re-resolved under the destination directory.

    The name comes out of a MIME header, so it is chosen by the sender —
    which makes `target_dir / filename` the second case in Layer 3's
    derived-path rule: a component the code did not author, joined onto a
    path that was resolved. It goes back through the containment rule with
    the resolved destination as the only root.

    **Re-resolution rather than a basename**, which is the choice ISSUE-447
    left to this stage. Stripping `../../etc/passwd` down to `passwd` writes
    the sender's bytes under a name they did not send and reports success;
    refusing says what happened. It also keeps a legitimately nested name,
    which a basename would flatten. The root is the destination rather than
    the task's allowlist, because a traversing name that stays inside the
    workspace is still outside the directory the caller asked for — and
    because the daemon's own inbound poll calls this with a temp directory
    that is in no task's roots at all.
    """

    def test_path_traversal_refused(self, tmp_path, email_config):
        """A name that climbs out of the destination is skipped, not rewritten."""
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = "../../etc/passwd"
        mock_att.payload = b"evil content"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == []
        assert not (tmp_path / "passwd").exists()
        assert not (tmp_path / ".." / ".." / "etc" / "passwd").exists()

    def test_absolute_path_refused(self, tmp_path, email_config):
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = "/etc/shadow"
        mock_att.payload = b"evil"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == []
        assert not (tmp_path / "shadow").exists()

    def test_a_filename_that_names_no_file_is_skipped(self, tmp_path, email_config):
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = "../../"
        mock_att.payload = b"evil"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert len(result) == 0

    def _download(self, tmp_path, email_config, filename):
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = filename
        mock_att.payload = b"%PDF"
        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]
        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]
        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            return download_attachments("1", target_dir=tmp_path, config=email_config)

    def test_a_control_character_in_the_name_is_replaced(self, tmp_path, email_config):
        """ISSUE-593: a CR in a forwarded booking's filename reached the inbox
        and Nextcloud refused the upload. Unlike traversal, which is refused,
        a control character is replaced, since the attachment is legitimate."""
        result = self._download(
            tmp_path, email_config, "Your Booking Confirmation\r Receipt.pdf",
        )

        assert result == [tmp_path / "Your Booking Confirmation Receipt.pdf"]
        assert [p.name for p in tmp_path.iterdir()] == [
            "Your Booking Confirmation Receipt.pdf"
        ]

    def test_each_component_of_a_nested_name_is_sanitised(self, tmp_path, email_config):
        result = self._download(tmp_path, email_config, "scans\t/page:1.png")

        assert result == [tmp_path / "scans" / "page_1.png"]

    def test_two_names_that_sanitise_alike_both_land(self, tmp_path, email_config):
        """Without numbering the second write truncated the first, and the
        skipped-attachment diff reported nothing missing."""
        from istota.skills.email import download_attachments

        atts = []
        for name, payload in (("a:b.pdf", b"A"), ("a?b.pdf", b"B")):
            att = MagicMock()
            att.filename = name
            att.payload = payload
            atts.append(att)
        mock_msg = MagicMock()
        mock_msg.attachments = atts
        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]
        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == [tmp_path / "a_b.pdf", tmp_path / "a_b (2).pdf"]
        assert [p.read_bytes() for p in result] == [b"A", b"B"]

    def test_a_backslash_traversal_is_refused_not_renamed(self, tmp_path, email_config):
        assert self._download(tmp_path, email_config, "..\\..\\etc\\passwd") == []
        assert list(tmp_path.iterdir()) == []

    def test_the_numbered_name_survives_a_stem_at_the_cap(self):
        from istota.skills.email import _unclaimed_name

        first = Path("/r") / ("a" * 120 + ".pdf")
        second = _unclaimed_name(first, [first])
        assert second != first and second.name.endswith(" (2).pdf")

    def test_the_leaf_name_matches_what_was_written(self, tmp_path, email_config):
        """The two callers that report skipped attachments compare the declared
        name with the written one; both sides have to go through one rule."""
        from istota.skills.email import attachment_leaf_name

        raw = "dir/Booking-Ref\r Receipt.pdf"
        result = self._download(tmp_path, email_config, raw)

        assert [p.name for p in result] == [attachment_leaf_name(raw)]

    def test_a_nested_name_lands_under_the_destination(self, tmp_path, email_config):
        """The other half of the refusals above.

        Re-resolution was chosen over sanitising to a basename, so a name a
        mail client legitimately nests is kept rather than flattened — and
        the refusals mean something only beside a case that is admitted.
        """
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = "scans/page1.png"
        mock_att.payload = b"pixels"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == [tmp_path / "scans" / "page1.png"]
        assert result[0].read_bytes() == b"pixels"

    def test_a_symlink_at_the_attachment_name_is_refused(self, tmp_path, email_config):
        """The destination directory is model-writable, so the leaf is too.

        Refused by `resolve_in_roots`'s own leaf check, which is what this
        drives — the link is planted before the call, so `write_resolved`'s
        `O_NOFOLLOW` is never reached and this says nothing about it. The
        test that does exercise `O_NOFOLLOW` is
        `tests/test_nextcloud_dav.py::TestDownload::
        test_a_symlink_at_the_destination_is_not_followed`, where the write
        has no check in front of it.
        """
        from istota.skills.email import download_attachments

        target = tmp_path / "dest"
        target.mkdir()
        victim = tmp_path / "elsewhere.txt"
        victim.write_text("not yours")
        (target / "invoice.pdf").symlink_to(victim)

        mock_att = MagicMock()
        mock_att.filename = "invoice.pdf"
        mock_att.payload = b"evil"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=target, config=email_config)

        assert result == []
        assert victim.read_text() == "not yours"

    def test_a_name_pair_that_collides_on_disk_skips_one_rather_than_raising(
        self, tmp_path, email_config,
    ):
        """The failure a basename could not produce and re-resolution can.

        Names are no longer flattened, so `write_resolved` is handed a parent
        the sender influenced: `x` then `x/y.pdf` makes the second call's
        `mkdir(parents=True)` raise `FileExistsError`, and the reverse order
        makes `os.open` raise `IsADirectoryError`. Neither is a symlink or a
        traversal, so `_attachment_destination` admits both. Uncaught, the
        daemon's per-message handler files the message with no task ever
        built — deterministically, so the retry ladder never clears it, which
        would hand a sender a way to suppress ingest of their own message.
        """
        from istota.skills.email import download_attachments

        first = MagicMock()
        first.filename = "x"
        first.payload = b"one"
        second = MagicMock()
        second.filename = "x/y.pdf"
        second.payload = b"two"

        mock_msg = MagicMock()
        mock_msg.attachments = [first, second]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == [tmp_path / "x"]
        assert (tmp_path / "x").read_bytes() == b"one"

    def test_the_reverse_order_of_that_pair_is_also_survived(
        self, tmp_path, email_config,
    ):
        """`x/y.pdf` first makes `x` a directory, so the plain `x` fails at
        the open rather than at the mkdir. A different `OSError` subclass on a
        different line, so it is driven rather than assumed."""
        from istota.skills.email import download_attachments

        first = MagicMock()
        first.filename = "x/y.pdf"
        first.payload = b"two"
        second = MagicMock()
        second.filename = "x"
        second.payload = b"one"

        mock_msg = MagicMock()
        mock_msg.attachments = [first, second]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == [tmp_path / "x" / "y.pdf"]

    def test_a_non_string_filename_is_skipped(self, tmp_path, email_config):
        """`"\x00" in filename` raises `TypeError` on bytes, which is outside
        every guard below it. Defensive rather than observed — `imap_tools`
        yields `str | None` today — but the cost of being wrong is a message
        that never becomes a task."""
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = b"invoice.pdf"
        mock_att.payload = b"bytes"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == []

    def test_an_unusable_filename_is_skipped_rather_than_raising(
        self, tmp_path, email_config,
    ):
        """A NUL byte in a MIME filename must not reach the daemon's poller.

        `download_attachments` has a daemon-side caller — the inbound email
        poll — so an exception here fails a whole message rather than one
        attachment, and `os.lstat` raises `ValueError` rather than `OSError`
        on an embedded NUL.
        """
        from istota.skills.email import download_attachments

        mock_att = MagicMock()
        mock_att.filename = "in\x00voice.pdf"
        mock_att.payload = b"evil"

        mock_msg = MagicMock()
        mock_msg.attachments = [mock_att]

        mock_mailbox = MagicMock()
        mock_mailbox.__enter__ = MagicMock(return_value=mock_mailbox)
        mock_mailbox.__exit__ = MagicMock(return_value=False)
        mock_mailbox.fetch.return_value = [mock_msg]

        with patch("istota.skills.email._get_mailbox", return_value=mock_mailbox):
            result = download_attachments("1", target_dir=tmp_path, config=email_config)

        assert result == []
