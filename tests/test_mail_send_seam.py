"""The send seam, `mail.send.deliver`, with its SMTP backend.

The backend is faked at `mail.connect.open_smtp`, the one place an SMTP
connection is built, so everything above it (the message, the envelope, the
gate, the draft row and its bell row) is the real code.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from istota import db
from istota.config import Config, EmailConfig, UserConfig, load_config
from istota.lib.egress_log import EGRESS_LIMITED_REASON, EGRESS_LIMITED_VAR
from istota.mail import send
from istota.mail.outbound_policy import HOLD_ALL_MODE, HOLD_UNTRUSTED, effective_policy
from istota.mail.send import Held, OutboundMail, Refused, Sender, Sent, deliver
from istota.rooms import egress
from istota.skills.email import EmailConfig as SkillEmailConfig
from istota.skills.email import build_message, reply_subject

USER = "alice"
OWN = "alice@example.com"
TRUSTED = "colleague@partner.example.org"
STRANGER = "stranger@example.invalid"
BOT = "bot@example.com"


def _config(tmp_path, *, floor="untrusted"):
    return Config(
        db_path=tmp_path / "test.db",
        email=EmailConfig(enabled=True, bot_email=BOT, outbound_approval_floor=floor),
        users={
            USER: UserConfig(
                display_name="Alice",
                email_addresses=[OWN],
                trusted_email_senders=["*@partner.example.org"],
            ),
        },
    )


@pytest.fixture
def config(tmp_path):
    db.init_db(tmp_path / "test.db")
    return _config(tmp_path)


@pytest.fixture
def smtp(monkeypatch):
    """Every message the SMTP backend hands to a server, with its envelope."""
    sent = []
    server = MagicMock()
    server.send_message.side_effect = lambda msg, to_addrs=None: sent.append((msg, to_addrs))
    monkeypatch.setattr("istota.mail.connect.open_smtp", lambda config, **kw: server)
    return sent


def _sender():
    econf = SkillEmailConfig(
        imap_host="imap.example.com", imap_port=993, imap_user=BOT, imap_password="pw",
        smtp_host="smtp.example.com", smtp_port=465, bot_email=BOT,
    )
    return Sender(backend="smtp", kind="bot", email_config=econf, from_addr=BOT)


def _deliver(config, *to, origin="user", limited=False, **kwargs):
    mail = kwargs.pop("mail", None) or OutboundMail(to=to, subject="Hello", body="Hi there.")
    return deliver(
        config, user_id=USER, sender=_sender(), mail=mail, origin=origin,
        limited=limited, **kwargs,
    )


def _drafts(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT * FROM outbound_drafts").fetchall()


def _bell_rows(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT * FROM notifications WHERE source = 'outbound_draft'"
        ).fetchall()


class TestUserMailUnderEachPolicy:
    def test_off_sends_to_a_stranger_without_opening_a_database(self, tmp_path, smtp):
        config = _config(tmp_path, floor="off")
        config.db_path = tmp_path / "missing" / "never.db"
        result = _deliver(config, STRANGER)
        assert isinstance(result, Sent)
        assert [to for _, to in smtp] == [[STRANGER]]
        assert not (tmp_path / "missing").exists()

    @pytest.mark.parametrize("recipient", [OWN, TRUSTED])
    def test_untrusted_sends_to_an_authorized_recipient(self, config, smtp, recipient):
        result = _deliver(config, recipient)
        assert isinstance(result, Sent)
        assert len(smtp) == 1
        assert _drafts(config) == []

    def test_untrusted_holds_a_stranger_as_a_draft_with_its_bell_row(self, config, smtp):
        result = _deliver(
            config, mail=OutboundMail(to=(TRUSTED,), cc=(STRANGER,), subject="S", body="B"),
            origin_target="web:general",
        )
        assert isinstance(result, Held)
        assert result.reason == HOLD_UNTRUSTED
        assert result.held_recipients == (STRANGER,)
        assert smtp == []
        rows = _drafts(config)
        assert [r["id"] for r in rows] == [result.draft_id]
        assert rows[0]["hold_reason"] == HOLD_UNTRUSTED
        assert rows[0]["origin_target"] == "web:general"
        assert rows[0]["account_id"] is None
        assert [b["object_id"] for b in _bell_rows(config)] == [str(result.draft_id)]

    def test_all_sends_to_the_users_own_address_only(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="all")
        assert isinstance(_deliver(config, OWN), Sent)
        held = _deliver(config, TRUSTED)
        assert isinstance(held, Held)
        assert held.reason == HOLD_ALL_MODE
        assert len(smtp) == 1

    def test_a_hold_on_the_callers_connection_is_committed(self, config, smtp):
        with db.get_db(config.db_path) as conn:
            result = _deliver(config, STRANGER, conn=conn)
            assert isinstance(result, Held)
            # Seen from another connection before the caller's closes.
            assert [r["id"] for r in _drafts(config)] == [result.draft_id]


class TestLimited:
    def test_limited_holds_under_an_off_policy(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="off")
        result = _deliver(config, TRUSTED, limited=True)
        assert isinstance(result, Held)
        assert result.reason == HOLD_ALL_MODE
        assert smtp == []

    def test_limited_still_sends_to_the_users_own_address(self, config, smtp):
        assert isinstance(_deliver(config, OWN, limited=True), Sent)

    @pytest.mark.parametrize("bot", [BOT, "bot+alice@example.com"])
    def test_limited_refuses_mail_to_the_bots_address(self, config, smtp, bot):
        result = _deliver(config, mail=OutboundMail(to=(OWN,), bcc=(bot,), body="x"), limited=True)
        assert isinstance(result, Refused)
        assert result.reason == EGRESS_LIMITED_REASON
        assert smtp == [] and _drafts(config) == []

    def test_control_an_unlimited_task_may_mail_the_bot(self, tmp_path, smtp):
        config = _config(tmp_path, floor="off")
        assert isinstance(_deliver(config, BOT), Sent)

    def test_the_argument_outranks_the_environment(self, config, monkeypatch):
        monkeypatch.setenv(EGRESS_LIMITED_VAR, "1")
        assert effective_policy(config, USER) == "all"
        assert effective_policy(config, USER, limited=False) == "untrusted"
        monkeypatch.delenv(EGRESS_LIMITED_VAR)
        assert effective_policy(config, USER, limited=True) == "all"


class TestOnHoldRefuse:
    def test_a_hold_is_refused_and_writes_nothing(self, config, smtp):
        result = _deliver(config, STRANGER, on_hold="refuse")
        assert isinstance(result, Refused)
        assert result.reason == "held"
        assert smtp == [] and _drafts(config) == [] and _bell_rows(config) == []

    def test_control_a_trusted_recipient_still_sends(self, config, smtp):
        assert isinstance(_deliver(config, OWN, on_hold="refuse"), Sent)


class TestOtherOrigins:
    def test_approved_mail_is_not_gated(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="all")
        assert isinstance(_deliver(config, STRANGER, origin="approved"), Sent)
        assert _drafts(config) == []

    def test_system_mail_must_name_its_caller(self, config, smtp):
        with pytest.raises(ValueError, match="system_caller"):
            _deliver(config, STRANGER, origin="system")
        assert smtp == []

    def test_system_mail_is_not_gated_and_is_logged_with_its_caller(self, tmp_path, smtp, caplog):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="all")
        with caplog.at_level(logging.INFO, logger="istota.mail.send"):
            result = _deliver(
                config, mail=OutboundMail(to=(STRANGER,), cc=(TRUSTED,), body="x"),
                origin="system", system_caller="auth_mail",
            )
        assert isinstance(result, Sent)
        assert "mail.send system caller=auth_mail recipients=2" in caplog.text
        # The log names a count, never an address.
        assert STRANGER not in caplog.text

    def test_an_unknown_origin_is_refused(self, config, smtp):
        with pytest.raises(ValueError):
            _deliver(config, OWN, origin="trusted")


class TestTheGateFailsClosed:
    def test_a_gate_exception_refuses_and_sends_nothing(self, config, smtp, monkeypatch):
        def broken(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr("istota.mail.outbound_policy.recipients_require_hold", broken)
        result = _deliver(config, OWN)
        assert isinstance(result, Refused)
        assert result.reason == "gate_unavailable"
        assert "could not run" in result.message
        assert smtp == []

    def test_an_unopenable_database_refuses(self, tmp_path, smtp):
        config = _config(tmp_path)
        config.db_path = tmp_path / "missing" / "never.db"
        result = _deliver(config, STRANGER)
        assert isinstance(result, Refused) and result.reason == "gate_unavailable"
        assert smtp == []


class TestHeldAttachments:
    """The root is the one `drafts.release` confines to, read from config.

    No skill CLI environment is set here: a daemon caller has none, and the
    check must give it the same answer the CLI gets.
    """

    @pytest.fixture
    def workspace(self, config, tmp_path):
        mount = tmp_path / "mount"
        (mount / "Users" / USER).mkdir(parents=True)
        config.workspace_path = mount
        return mount / "Users" / USER

    def test_an_attachment_outside_the_workspace_is_refused(self, config, smtp, workspace, tmp_path):
        outside = tmp_path / "temp" / "report.pdf"
        outside.parent.mkdir()
        outside.write_bytes(b"%PDF")
        mail = OutboundMail(to=(STRANGER,), body="x", attachments=(outside,))
        result = _deliver(config, mail=mail)
        assert isinstance(result, Refused)
        assert result.reason == "attachment_not_holdable"
        assert "report.pdf" in result.message
        assert smtp == [] and _drafts(config) == []

    def test_control_one_inside_the_workspace_is_held(self, config, smtp, workspace):
        inside = workspace / "report.pdf"
        inside.write_bytes(b"%PDF")
        result = _deliver(config, mail=OutboundMail(to=(STRANGER,), body="x", attachments=(inside,)))
        assert isinstance(result, Held)
        assert str(inside) in _drafts(config)[0]["attachments"]

    def test_with_no_workspace_release_is_left_to_judge(self, config, smtp, tmp_path):
        """No root to check against: held, and `release` refuses it there."""
        elsewhere = tmp_path / "report.pdf"
        elsewhere.write_bytes(b"%PDF")
        result = _deliver(config, mail=OutboundMail(to=(STRANGER,), body="x", attachments=(elsewhere,)))
        assert isinstance(result, Held)


class TestTheSmtpBackend:
    def test_bcc_is_in_the_envelope_and_not_the_message(self, config, smtp):
        mail = OutboundMail(to=(OWN,), cc=("Me <alice@example.com>",), bcc=("alice@example.com",),
                            subject="S", body="B")
        result = _deliver(config, mail=mail, origin="approved")
        msg, envelope = smtp[0]
        assert msg["Bcc"] is None
        assert envelope == [OWN]
        assert result.message_id == msg["Message-ID"]
        assert result.gmail_thread_id is None
        assert result.sent_copy == "none"

    def test_a_fixed_message_id_is_kept(self, config, smtp):
        mail = OutboundMail(to=(OWN,), body="B", message_id="<fixed@example.com>")
        result = _deliver(config, mail=mail, origin="system", system_caller="group_briefing")
        assert result.message_id == "<fixed@example.com>"
        assert smtp[0][0]["Message-ID"] == "<fixed@example.com>"

    def test_an_smtp_failure_propagates(self, config, monkeypatch):
        server = MagicMock()
        server.send_message.side_effect = OSError("connection reset")
        monkeypatch.setattr("istota.mail.connect.open_smtp", lambda config, **kw: server)
        with pytest.raises(OSError, match="connection reset"):
            _deliver(config, OWN, origin="approved")

    def test_an_unknown_backend_is_refused_before_anything(self, config, smtp):
        sender = Sender(backend="carrier_pigeon", kind="bot", email_config=None, from_addr=BOT)
        with pytest.raises(ValueError, match="backend"):
            deliver(config, user_id=USER, sender=sender, mail=OutboundMail(to=(OWN,)),
                    origin="approved", limited=False)


class TestBuildMessage:
    def test_headers_body_and_recipients(self):
        mail = OutboundMail(
            to=("a@example.com, b@example.com",), cc=("c@example.com",), bcc=("d@example.com",),
            subject="Line\nbreak", body="Hello", reply_to="r@example.com",
            in_reply_to="<parent@example.com>",
        )
        msg, recipients = build_message(mail, from_addr=BOT, from_name="Istota", domain="example.com")
        assert msg["To"] == "a@example.com, b@example.com"
        assert msg["Cc"] == "c@example.com"
        assert msg["Bcc"] is None
        assert msg["Subject"] == "Line break"
        assert msg["From"] == f"Istota <{BOT}>"
        assert msg["References"] == "<parent@example.com>"
        assert msg["Message-ID"].endswith("@example.com>")
        assert recipients == ["a@example.com", "b@example.com", "c@example.com", "d@example.com"]

    def test_keep_bcc_sets_the_header(self):
        msg, _ = build_message(
            OutboundMail(to=(OWN,), bcc=("d@example.com",)), from_addr=BOT, domain="example.com",
            keep_bcc=True,
        )
        assert msg["Bcc"] == "d@example.com"

    def test_html_gets_a_text_part(self):
        msg, _ = build_message(
            OutboundMail(to=(OWN,), body="<p>Hi <b>there</b></p>", html=True),
            from_addr=BOT, domain="example.com",
        )
        assert msg.get_content_type() == "multipart/alternative"


class TestReplySubject:
    @pytest.mark.parametrize(("subject", "expected"), [
        ("Lunch", "Re: Lunch"),
        ("Re: Lunch", "Re: Lunch"),
        ("RE: Lunch", "RE: Lunch"),
        ("", "Re:"),
        ("Two\nlines", "Re: Two lines"),
    ])
    def test_re_is_added_once(self, subject, expected):
        assert reply_subject(subject) == expected


class TestTaskIsLimited:
    """Read off the task's real reach, as the daemon's gate will."""

    @pytest.fixture
    def loaded(self, tmp_path):
        (tmp_path / "db").mkdir()
        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "db" / "istota.db"}"\n'
            "[email]\n"
            "enabled = true\n"
            f'bot_email = "{BOT}"\n'
            f"[users.{USER}]\n"
            'display_name = "Alice"\n'
            f'email_addresses = ["{OWN}"]\n'
        )
        config = load_config(path)
        db.init_db(config.db_path)
        return config

    def test_a_job_with_a_host_grant_is_limited(self, loaded):
        with db.get_db(loaded.db_path) as conn:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
                "VALUES (?, 'digest', '0 9 * * *', 'Read the news.')", (USER,),
            ).lastrowid
            egress.add_grant(conn, USER, "cron:digest", "news.example.com", decided_via="cli")
            task_id = db.create_task(
                conn, prompt="Read the news.", user_id=USER, source_type="scheduled",
                scheduled_job_id=job_id,
            )
            conn.commit()
            task = db.get_task(conn, task_id)
            assert send.task_is_limited(conn, loaded, task) is True

    def test_control_an_attended_turn_is_not(self, loaded):
        with db.get_db(loaded.db_path) as conn:
            task_id = db.create_task(conn, prompt="Hi", user_id=USER, source_type="web")
            conn.commit()
            assert send.task_is_limited(conn, loaded, db.get_task(conn, task_id)) is False
