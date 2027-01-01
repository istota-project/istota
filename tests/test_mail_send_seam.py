"""The send seam, `mail.send.deliver`, with its SMTP and Gmail backends.

The SMTP backend is faked at `mail.connect.open_smtp`, the one place an SMTP
connection is built, and Gmail at its HTTP transport, so everything above them
(the message, the envelope, the gate, the draft row and its bell row) is the
real code.
"""

from __future__ import annotations

import ast
import logging
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from istota import db
from istota.config import Config, EmailConfig, UserConfig, load_config
from istota.lib.egress_log import EGRESS_LIMITED_REASON, EGRESS_LIMITED_VAR
from istota.mail import send
from istota.mail.outbound_policy import HOLD_ALL_MODE, HOLD_UNTRUSTED, effective_policy
from istota.mail.send import Held, OutboundMail, Refused, Sender, Sent, deliver
from istota.outbound import client as outbound_client
from istota.outbound.checkpoint import Checkpoint
from istota.outbound.client import Verdict
from istota.rooms import egress
from istota.skills.email import EmailConfig as SkillEmailConfig
from istota.skills.email import _outbound_gate, build_message, reply_subject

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

    def test_an_approved_job_follows_the_users_setting(self, tmp_path, smtp):
        """`forced_all` is apart from `limited`: the policy follows the user's own."""
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="off")
        assert isinstance(_deliver(config, TRUSTED, limited=True, forced_all=False), Sent)
        config = _config(tmp_path, floor="untrusted")
        held = _deliver(config, STRANGER, limited=True, forced_all=False)
        assert isinstance(held, Held) and held.reason == HOLD_UNTRUSTED

    @pytest.mark.parametrize("bot", [BOT, "bot+alice@example.com"])
    def test_an_approved_job_may_still_never_mail_the_bot(self, tmp_path, smtp, bot):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="off")
        result = _deliver(config, bot, limited=True, forced_all=False)
        assert isinstance(result, Refused) and result.reason == EGRESS_LIMITED_REASON
        assert smtp == []

    def test_forced_all_follows_limited_when_not_given(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="off")
        held = _deliver(config, TRUSTED, limited=True)
        assert isinstance(held, Held) and held.reason == HOLD_ALL_MODE

    def test_the_marker_lifts_the_forced_policy_only_beside_the_flag(self, config, monkeypatch):
        from istota.lib.egress_log import SEND_MAIL_POLICY_VAR, mail_forced_all

        monkeypatch.setenv(SEND_MAIL_POLICY_VAR, "1")
        assert mail_forced_all() is False
        assert effective_policy(config, USER) == "untrusted"
        monkeypatch.setenv(EGRESS_LIMITED_VAR, "1")
        assert mail_forced_all() is False
        assert effective_policy(config, USER) == "untrusted"
        monkeypatch.setenv(SEND_MAIL_POLICY_VAR, "yes")
        assert mail_forced_all() is True
        assert effective_policy(config, USER) == "all"
        monkeypatch.delenv(SEND_MAIL_POLICY_VAR)
        assert mail_forced_all() is True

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


THREAD = "rm_thread_one"
SECOND_STRANGER = "another@example.invalid"


def _grant(config, address=STRANGER, *, days_ago=0, thread=THREAD):
    from datetime import datetime, timedelta, timezone

    from istota.mail import thread_grants

    with db.get_db(config.db_path) as conn:
        thread_grants.grant(
            conn, user_id=USER, thread_key=thread, address=address,
            source="draft_release", task_id=None,
            now=datetime.now(timezone.utc) - timedelta(days=days_ago),
        )


def _grant_row(config, address=STRANGER, *, thread=THREAD):
    with db.get_db(config.db_path) as conn:
        return conn.execute(
            "SELECT granted_at, last_used_at FROM email_thread_grants "
            "WHERE user_id = ? AND thread_key = ? AND address = ?",
            (USER, thread, address),
        ).fetchone()


class TestThreadGrants:
    """`deliver` reads grants through `thread_key` and touches them after a send."""

    @pytest.fixture
    def config(self, tmp_path):
        db.init_db(tmp_path / "test.db")
        return _config(tmp_path, floor="outside_threads")

    def test_a_live_grant_on_the_thread_sends_and_is_touched(self, config, smtp):
        _grant(config, days_ago=3)
        result = _deliver(config, STRANGER, thread_key=THREAD)
        assert isinstance(result, Sent)
        assert [to for _, to in smtp] == [[STRANGER]]
        row = _grant_row(config)
        assert row["last_used_at"] is not None
        assert row["last_used_at"] > row["granted_at"]

    def test_without_the_thread_the_grant_does_not_clear(self, config, smtp):
        _grant(config)
        result = _deliver(config, STRANGER)
        assert isinstance(result, Held)
        assert result.reason == HOLD_UNTRUSTED
        assert smtp == []
        assert _grant_row(config)["last_used_at"] is None

    def test_a_hold_names_only_the_ungranted_recipient(self, config, smtp):
        _grant(config)
        mail = OutboundMail(to=(STRANGER,), cc=(SECOND_STRANGER, TRUSTED), body="x")
        result = _deliver(config, mail=mail, thread_key=THREAD)
        assert isinstance(result, Held)
        assert result.held_recipients == (SECOND_STRANGER,)
        assert smtp == []
        assert _grant_row(config)["last_used_at"] is None

    def test_a_lapsed_grant_holds_and_is_not_touched(self, config, smtp):
        _grant(config, days_ago=31)
        result = _deliver(config, STRANGER, thread_key=THREAD)
        assert isinstance(result, Held)
        assert _grant_row(config)["last_used_at"] is None

    def test_an_approved_send_on_the_thread_touches_every_recipient(self, config, smtp):
        _grant(config, days_ago=3)
        _grant(config, SECOND_STRANGER, days_ago=3)
        mail = OutboundMail(to=(STRANGER,), bcc=(SECOND_STRANGER,), body="x")
        assert isinstance(_deliver(config, mail=mail, origin="approved", thread_key=THREAD), Sent)
        assert _grant_row(config)["last_used_at"] is not None
        assert _grant_row(config, SECOND_STRANGER)["last_used_at"] is not None

    def test_a_send_with_no_thread_touches_nothing(self, config, smtp):
        _grant(config, days_ago=3)
        assert isinstance(_deliver(config, STRANGER, origin="approved"), Sent)
        assert _grant_row(config)["last_used_at"] is None

    def test_a_failed_touch_is_logged_and_the_send_stands(self, config, smtp, monkeypatch, caplog):
        _grant(config)

        def broken(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr("istota.mail.thread_grants.touch", broken)
        with caplog.at_level(logging.WARNING, logger="istota.mail.send"):
            result = _deliver(config, STRANGER, thread_key=THREAD)
        assert isinstance(result, Sent)
        assert len(smtp) == 1
        assert "could not refresh" in caplog.text
        assert STRANGER not in caplog.text

    def test_a_grant_read_that_fails_refuses(self, config, smtp):
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE email_thread_grants")
        result = _deliver(config, STRANGER, thread_key=THREAD)
        assert isinstance(result, Refused)
        assert result.reason == "gate_unavailable"
        assert smtp == []

    def test_untrusted_ignores_the_grant(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="untrusted")
        _grant(config)
        assert isinstance(_deliver(config, STRANGER, thread_key=THREAD), Held)


def _turn(config, prompt, *, user=USER, source_type="web", private=True) -> int:
    """A running task; in the user's own private web room unless told otherwise."""
    with db.get_db(config.db_path) as conn:
        room = db.register_room(conn, None, user, origin="web").token
        if not private:
            db.add_room_member(conn, room, "dave")
        task_id = db.create_task(
            conn, prompt=prompt, user_id=user, source_type=source_type,
            conversation_token=room if source_type == "web" else None,
        )
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
        return task_id


class TestFreshSend:
    """`fresh_send` clears the one address the user named, on the user's own turn only."""

    @pytest.fixture
    def config(self, tmp_path):
        db.init_db(tmp_path / "test.db")
        return _config(tmp_path, floor="outside_threads")

    def test_a_strong_user_turn_naming_the_recipient_sends(self, config, smtp):
        task_id = _turn(config, f"Email {STRANGER} about Thursday")
        result = _deliver(config, STRANGER, task_id=task_id, fresh_send=True)
        assert isinstance(result, Sent)
        assert result.own_send_address == STRANGER
        assert [to for _, to in smtp] == [[STRANGER]]

    def test_without_fresh_send_it_holds(self, config, smtp):
        task_id = _turn(config, f"Email {STRANGER} about Thursday")
        result = _deliver(config, STRANGER, task_id=task_id)
        assert isinstance(result, Held)
        assert smtp == []

    @pytest.mark.parametrize("make", [
        lambda c: _turn(c, f"Email {STRANGER}", source_type="scheduled"),
        lambda c: _turn(c, f"Email {STRANGER}", private=False),
        lambda c: _turn(c, f"Email {STRANGER}", user="bob"),
        lambda c: None,
    ], ids=["scheduled", "shared_room", "another_users_task", "no_task"])
    def test_any_other_task_holds(self, config, smtp, make):
        result = _deliver(config, STRANGER, task_id=make(config), fresh_send=True)
        assert isinstance(result, Held)
        assert smtp == []

    def test_a_trusted_recipient_beside_the_named_one_is_not_reported(self, config, smtp):
        task_id = _turn(config, f"Email {TRUSTED}")
        result = _deliver(config, TRUSTED, task_id=task_id, fresh_send=True)
        assert isinstance(result, Sent)
        assert result.own_send_address is None

    def test_untrusted_ignores_it(self, tmp_path, smtp):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="untrusted")
        task_id = _turn(config, f"Email {STRANGER}")
        assert isinstance(_deliver(config, STRANGER, task_id=task_id, fresh_send=True), Held)

    def test_off_reports_nothing(self, tmp_path, smtp):
        config = _config(tmp_path, floor="off")
        result = _deliver(config, STRANGER, task_id=1, fresh_send=True)
        assert isinstance(result, Sent)
        assert result.own_send_address is None

    def test_a_turn_that_cannot_be_read_holds(self, config, smtp, monkeypatch, caplog):
        task_id = _turn(config, f"Email {STRANGER}")

        def broken(*args, **kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr("istota.mail.thread_grants.own_send_address", broken)
        with caplog.at_level(logging.WARNING, logger="istota.mail.send"):
            result = _deliver(config, STRANGER, task_id=task_id, fresh_send=True)
        assert isinstance(result, Held)
        assert "named its recipient" in caplog.text
        assert STRANGER not in caplog.text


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

    def test_a_gmail_hold_outside_the_workspace_is_refused_before_gmail(
        self, config, gmail, workspace, tmp_path,
    ):
        outside = tmp_path / "temp" / "report.pdf"
        outside.parent.mkdir()
        outside.write_bytes(b"%PDF")
        mail = OutboundMail(to=(STRANGER,), body="x", attachments=(outside,),
                            gmail_thread_id="18c0beef01")
        result = deliver(config, user_id=USER, sender=_gmail_sender(), mail=mail,
                         origin="user", limited=False)
        assert isinstance(result, Refused)
        assert result.reason == "attachment_not_holdable"
        assert gmail["calls"] == [] and _drafts(config) == []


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


GMAIL_TOKEN = "ya29.seam-token"
GMAIL_ADDRESS = "alice@gmail.example"
GMAIL_STORED_ID = "<CAGstored01@mail.gmail.com>"
# Every byte value, so a transfer encoding that mangles binary shows.
ATTACHMENT_BYTES = b"%PDF-1.7\n" + bytes(range(256)) * 4


@pytest.fixture
def gmail(monkeypatch):
    """Gmail on an `httpx.MockTransport`: the send, the profile, the read-back."""
    import httpx

    from istota.mail import gmail_api

    calls: list = []
    state = {"send_status": 200, "read_back": 200}

    def handler(request):
        calls.append(request)
        path = request.url.path
        if path == "/upload/gmail/v1/users/me/messages/send":
            if state["send_status"] != 200:
                return httpx.Response(state["send_status"], text="limit for alice: detail")
            return httpx.Response(200, json={"id": "18c0sent01", "threadId": "18c0beef01"})
        if path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": GMAIL_ADDRESS})
        if path.endswith("/messages/18c0sent01"):
            if state["read_back"] != 200:
                return httpx.Response(state["read_back"])
            return httpx.Response(200, json={"id": "18c0sent01", "payload": {"headers": [
                {"name": "Message-ID", "value": GMAIL_STORED_ID},
            ]}})
        return httpx.Response(500)

    monkeypatch.setattr(
        gmail_api, "new_client", lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return {"calls": calls, "state": state}


def _gmail_sender(**overrides):
    fields = dict(backend="gmail_api", kind="gmail", email_config=None,
                  from_addr=GMAIL_ADDRESS, gmail_token=GMAIL_TOKEN)
    fields.update(overrides)
    return Sender(**fields)


def _uploaded(request):
    """The upload's JSON metadata and the RFC 822 message it carried."""
    import email
    import json

    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    meta, rfc822 = request.content.split(b"--" + boundary)[1:3]
    meta = json.loads(meta.partition(b"\r\n\r\n")[2])
    message = email.message_from_bytes(rfc822.partition(b"\r\n\r\n")[2])
    return meta, message


class TestTheGmailBackend:
    def _deliver(self, config, mail, *, origin="user", sender=None, **kwargs):
        return deliver(config, user_id=USER, sender=sender or _gmail_sender(), mail=mail,
                       origin=origin, limited=False, **kwargs)

    def test_a_send_uploads_the_message_and_reads_its_id_back(self, tmp_path, gmail, smtp):
        config = _config(tmp_path, floor="off")
        mail = OutboundMail(to=(STRANGER,), bcc=(TRUSTED,), subject="Lunch", body="Tuesday.",
                            gmail_thread_id="18c0beef01")
        result = self._deliver(config, mail)
        assert result == Sent(GMAIL_STORED_ID, "18c0beef01", "saved", gmail_message_id="18c0sent01")
        upload, read_back = gmail["calls"]
        assert upload.headers["authorization"] == f"Bearer {GMAIL_TOKEN}"
        meta, message = _uploaded(upload)
        assert meta == {"threadId": "18c0beef01"}
        assert message["From"] == GMAIL_ADDRESS
        assert message["To"] == STRANGER
        # Gmail removes Bcc itself and delivers to it.
        assert message["Bcc"] == TRUSTED
        assert message["Message-ID"].endswith("@gmail.example>")
        assert read_back.url.params["format"] == "metadata"
        assert smtp == []

    def test_no_from_address_asks_gmail_for_the_accounts(self, tmp_path, gmail):
        config = _config(tmp_path, floor="off")
        self._deliver(config, OutboundMail(to=(OWN,), body="x"), sender=_gmail_sender(from_addr=None))
        paths = [c.url.path.rsplit("/", 1)[-1] for c in gmail["calls"]]
        assert paths == ["profile", "send", "18c0sent01"]
        _, message = _uploaded(gmail["calls"][1])
        assert message["From"] == GMAIL_ADDRESS

    def test_a_failed_read_back_keeps_our_message_id(self, tmp_path, gmail, caplog):
        config = _config(tmp_path, floor="off")
        gmail["state"]["read_back"] = 503
        with caplog.at_level(logging.WARNING, logger="istota.mail.send"):
            result = self._deliver(config, OutboundMail(to=(OWN,), body="x"))
        _, message = _uploaded(gmail["calls"][0])
        assert result.message_id == message["Message-ID"]
        assert result.gmail_thread_id == "18c0beef01"
        assert "read-back" in caplog.text
        assert GMAIL_TOKEN not in caplog.text

    def test_a_refused_send_propagates(self, tmp_path, gmail):
        from istota.mail.gmail_api import GmailError
        config = _config(tmp_path, floor="off")
        gmail["state"]["send_status"] = 413
        with pytest.raises(GmailError) as raised:
            self._deliver(config, OutboundMail(to=(OWN,), body="x"))
        assert raised.value.reason == "message_too_large"
        assert len(gmail["calls"]) == 1

    def test_an_untrusted_recipient_is_held_as_a_gmail_draft(self, config, gmail):
        result = self._deliver(config, OutboundMail(to=(STRANGER,), subject="S", body="B",
                                                    gmail_thread_id="18c0beef01"))
        assert isinstance(result, Held)
        assert gmail["calls"] == []
        [row] = _drafts(config)
        assert row["account_backend"] == "gmail_api"
        assert row["account_id"] is None
        assert row["gmail_thread_id"] == "18c0beef01"

    def test_control_an_smtp_hold_names_no_backend(self, config, smtp):
        assert isinstance(_deliver(config, STRANGER), Held)
        assert _drafts(config)[0]["account_backend"] is None
        assert _drafts(config)[0]["gmail_thread_id"] is None

    def test_approved_mail_sends_under_all(self, tmp_path, gmail):
        db.init_db(tmp_path / "test.db")
        config = _config(tmp_path, floor="all")
        result = self._deliver(config, OutboundMail(to=(STRANGER,), body="x"), origin="approved")
        assert isinstance(result, Sent)
        assert _drafts(config) == []

    def test_an_attachment_is_uploaded_as_its_own_part(self, tmp_path, gmail):
        config = _config(tmp_path, floor="off")
        workspace = tmp_path / "mount" / "Users" / USER
        workspace.mkdir(parents=True)
        report = workspace / "q3-report.pdf"
        report.write_bytes(ATTACHMENT_BYTES)
        mail = OutboundMail(to=(STRANGER,), subject="Numbers", body="Attached.\nSee page 2.",
                            attachments=(report,))
        assert isinstance(self._deliver(config, mail), Sent)
        _, message = _uploaded(gmail["calls"][0])
        assert message.get_content_type() == "multipart/mixed"
        text, attachment = message.get_payload()
        assert text.get_content_type() == "text/plain"
        assert text.get_payload(decode=True).decode().splitlines() == ["Attached.", "See page 2."]
        assert attachment.get_filename() == "q3-report.pdf"
        assert attachment.get_content_type() == "application/pdf"
        assert attachment.get_payload(decode=True) == ATTACHMENT_BYTES

    def test_an_attachment_past_gmails_limit_is_refused_before_the_upload(
        self, tmp_path, gmail, monkeypatch,
    ):
        from istota.mail import gmail_api
        from istota.mail.gmail_api import GmailError

        config = _config(tmp_path, floor="off")
        monkeypatch.setattr(gmail_api, "MAX_MESSAGE_BYTES", 16 * 1024)
        big = tmp_path / "scan.pdf"
        big.write_bytes(b"\x00" * (16 * 1024))
        with pytest.raises(GmailError) as raised:
            self._deliver(config, OutboundMail(to=(OWN,), body="x", attachments=(big,)))
        assert raised.value.reason == "message_too_large"
        assert gmail["calls"] == []
        # Control: the same mail without the attachment fits.
        assert isinstance(self._deliver(config, OutboundMail(to=(OWN,), body="x")), Sent)

    def test_a_limited_task_may_not_mail_the_bot_from_gmail(self, config, gmail):
        result = deliver(config, user_id=USER, sender=_gmail_sender(),
                         mail=OutboundMail(to=(BOT,), body="x"), origin="user", limited=True)
        assert isinstance(result, Refused) and result.reason == EGRESS_LIMITED_REASON
        assert gmail["calls"] == []


def _own_send_rows(config):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT task_id, message_id, address, thread_key FROM email_own_sends").fetchall()]


class TestTheOwnSendRecord:
    """What `deliver` records of a fresh send, which is all the replay believes:
    on Gmail, the thread Gmail started for it."""

    @pytest.fixture
    def config(self, tmp_path):
        db.init_db(tmp_path / "test.db")
        return _config(tmp_path, floor="outside_threads")

    def test_a_fresh_gmail_send_records_the_thread_gmail_started(self, config, gmail):
        task_id = _turn(config, f"Email {STRANGER} about Thursday")
        result = deliver(config, user_id=USER, sender=_gmail_sender(),
                         mail=OutboundMail(to=(STRANGER,), body="x"), origin="user",
                         limited=False, task_id=task_id, fresh_send=True)
        assert isinstance(result, Sent)
        assert result.own_send_address == STRANGER
        assert _own_send_rows(config) == [{
            "task_id": task_id, "message_id": GMAIL_STORED_ID, "address": STRANGER,
            "thread_key": "gmail:gmail:18c0beef01",
        }]

    def test_a_gmail_send_filed_in_an_existing_thread_records_nothing(self, config, gmail):
        task_id = _turn(config, f"Email {STRANGER} about Thursday")
        result = deliver(config, user_id=USER, sender=_gmail_sender(),
                         mail=OutboundMail(to=(STRANGER,), body="x", gmail_thread_id="18c0beef01"),
                         origin="user", limited=False, task_id=task_id, fresh_send=True)
        assert result.own_send_address is None
        assert _own_send_rows(config) == []

    def test_a_bot_box_send_records_no_thread(self, config, smtp):
        task_id = _turn(config, f"Email {STRANGER} about Thursday")
        result = _deliver(config, STRANGER, task_id=task_id, fresh_send=True)
        assert result.own_send_address == STRANGER
        [row] = _own_send_rows(config)
        assert row["thread_key"] is None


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


class TestTaskMailLimits:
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
            assert send.task_mail_limits(conn, loaded, task) == send.MailLimits(True, True)

    def test_a_job_approved_to_send_mail_is_limited_and_not_forced(self, loaded):
        with db.get_db(loaded.db_path) as conn:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, send_mail) "
                "VALUES (?, 'enquiries', '0 9 * * *', 'Answer them.', 'policy')", (USER,),
            ).lastrowid
            row = egress.job_row_by_subject(conn, USER, "cron:enquiries")
            egress.approve_job(
                conn, USER, "cron:enquiries", "mail", egress.job_digest(row), decided_via="cli",
            )
            task_id = db.create_task(
                conn, prompt="Answer them.", user_id=USER, source_type="scheduled",
                scheduled_job_id=job_id,
            )
            conn.commit()
            task = db.get_task(conn, task_id)
            assert send.task_mail_limits(conn, loaded, task) == send.MailLimits(True, False)

    def test_control_an_attended_turn_is_not(self, loaded):
        with db.get_db(loaded.db_path) as conn:
            task_id = db.create_task(conn, prompt="Hi", user_id=USER, source_type="web")
            conn.commit()
            limits = send.task_mail_limits(conn, loaded, db.get_task(conn, task_id))
            assert limits == send.MailLimits(False, False)

    @pytest.mark.parametrize("read", ["turn_author", "is_weak_turn", "_egress_for"])
    def test_a_read_that_fails_answers_limited(self, loaded, monkeypatch, read):
        """`reach_for_task` narrows these to a guest's reach, which carries no hosts."""
        import sqlite3

        from istota.rooms import scopes

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(scopes, read, fails)
        with db.get_db(loaded.db_path) as conn:
            task_id = db.create_task(conn, prompt="Hi", user_id=USER, source_type="web")
            conn.commit()
            limits = send.task_mail_limits(conn, loaded, db.get_task(conn, task_id))
            assert limits == send.MailLimits(True, True)

    def test_a_database_that_will_not_open_answers_limited(self, loaded, monkeypatch):
        import sqlite3

        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        task = db.Task(id=1, prompt="Hi", user_id=USER, source_type="web", status="running")
        monkeypatch.setattr(db, "get_db", fails)
        assert send.task_mail_limits(None, loaded, task) == send.MailLimits(True, True)



class TestTheOperatorTestMail:
    def test_istota_email_test_is_system_mail_from_the_bot(self, tmp_path, caplog):
        import argparse

        from istota.cli import cmd_email
        from tests.support.mail_sends import capture_sends

        path = tmp_path / "config.toml"
        path.write_text(
            f'db_path = "{tmp_path / "istota.db"}"\n'
            "[email]\n"
            "enabled = true\n"
            f'bot_email = "{BOT}"\n'
        )
        args = argparse.Namespace(
            config=str(path), action="test", to=STRANGER, subject="Test", body="Hello",
        )
        with caplog.at_level(logging.INFO, logger="istota.mail.send"), capture_sends() as sends:
            cmd_email(args)
        assert sends.mail.to == (STRANGER,)
        assert sends.sender.kind == "bot" and sends.sender.from_addr == BOT
        assert "mail.send system caller=cli_email_test recipients=1" in caplog.text

# The guards below read `src/istota` off disk, so testmon never selects them
# (AGENTS.md, "Still uncovered"). Name this file in any run that touches a sender.

SRC = Path(__file__).resolve().parents[1] / "src" / "istota"

#: Calls that put a message on a wire. Anything else sends through `deliver`.
SEND_CALLS = frozenset({
    "_send_smtp", "_open_smtp", "open_smtp", "build_message",
    "SMTP", "SMTP_SSL", "LMTP", "send_raw",
})

#: Where those calls may be made, by module and then by enclosing function
#: (``*`` for any): the seam's backend, the smtp backend's own two steps, and
#: the one place an SMTP connection is built. `setup_checks` logs in to test the
#: settings it was given and sends nothing. By function, so a wrapper added
#: beside `_send_smtp` in the skill is caught as well as one added elsewhere.
SEND_ALLOWED = {
    "mail/send.py": {
        "_smtp_backend": frozenset({"build_message", "_send_smtp"}),
        "_gmail_backend": frozenset({"build_message", "send_raw"}),
    },
    "skills/email/__init__.py": {
        "_send_smtp": frozenset({"_open_smtp"}),
        "_open_smtp": frozenset({"open_smtp"}),
    },
    "mail/connect.py": {"*": SEND_CALLS},
    "webui/setup_checks.py": {"*": frozenset({"open_smtp"})},
}

#: Each system sender and the module it lives in (the spec's caller table). A
#: new one is a deliberate edit here.
SYSTEM_CALLERS = {
    "auth_mail": "webui/auth_mail.py",
    "group_briefing": "briefings/group_delivery.py",
    "notification": "notifications/delivery.py",
    "tasks_file": "tasks_file_poller.py",
    "cli_email_test": "cli.py",
    "mail_probe": "mail/probe.py",
}


def _called_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def sends_around_the_seam(source: str, allowed: dict[str, frozenset[str]] | None = None) -> list[str]:
    """Each send call, or import of one, in ``source`` that ``allowed`` does not cover.

    ``allowed`` maps an enclosing function's name (``*`` for any) to the calls
    it may make. An import is reported too, so ``from ... import _send_smtp as
    s`` cannot hide the call under another name.
    """
    allowed = allowed or {}
    found: list[str] = []

    def permitted(name: str, function: str | None) -> bool:
        return name in allowed.get("*", ()) or (
            function is not None and name in allowed.get(function, ())
        )

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            name = _called_name(node)
            if name in SEND_CALLS and not permitted(name, function):
                found.append(f"{node.lineno}: calls {name}")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in SEND_CALLS and not permitted(alias.name, function):
                    found.append(f"{node.lineno}: imports {alias.name}")
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def system_callers_in(source: str) -> list[tuple[int, str | None]]:
    """Each ``system_caller=`` passed to a ``deliver`` call; ``None`` if not a literal.

    A ``deliver(origin="system")`` with no ``system_caller`` is reported as
    ``None`` as well, since only a literal can be listed.
    """
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or _called_name(node) != "deliver":
            continue
        keywords = {k.arg: k.value for k in node.keywords if k.arg}
        value = keywords.get("system_caller")
        origin = keywords.get("origin")
        is_system = isinstance(origin, ast.Constant) and origin.value == "system"
        if value is None and not is_system:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            found.append((node.lineno, value.value))
        else:
            found.append((node.lineno, None))
    return found


def _sources():
    for path in sorted(SRC.rglob("*.py")):
        yield path.relative_to(SRC).as_posix(), path.read_text(encoding="utf-8")


class TestTheGuards:
    def test_nothing_sends_around_the_seam(self):
        offences = []
        for rel, source in _sources():
            for found in sends_around_the_seam(source, SEND_ALLOWED.get(rel)):
                offences.append(f"{rel}:{found}")
        assert offences == [], (
            "send through istota.mail.send.deliver, with origin 'system' and a "
            "system_caller for the system's own mail:\n" + "\n".join(offences)
        )

    def test_the_system_callers_are_the_listed_ones(self):
        found: dict[str, list[str]] = {}
        for rel, source in _sources():
            for line, caller in system_callers_in(source):
                assert caller is not None, f"{rel}:{line}: system_caller must be a string literal"
                found.setdefault(caller, []).append(rel)
        assert found == {caller: [rel] for caller, rel in SYSTEM_CALLERS.items()}

    def test_the_send_walker_sees_each_spelling(self):
        """The control: a walker that finds nothing would pass the guard above."""
        source = (
            "import smtplib\n"
            "from istota.skills.email import _send_smtp as quiet\n"
            "from istota.mail import connect\n"
            "def f(msg, cfg, mail):\n"
            "    smtplib.SMTP_SSL('h')\n"
            "    connect.open_smtp(cfg)\n"
            "    quiet(msg, cfg)\n"
            "    email_skill.build_message(mail, from_addr='a', domain='b')\n"
            "    gmail_api.send_raw('t', b'')\n"
        )
        found = sorted(f.split(": ", 1)[1] for f in sends_around_the_seam(source))
        assert found == [
            "calls SMTP_SSL", "calls build_message", "calls open_smtp",
            "calls send_raw", "imports _send_smtp",
        ]
        assert sends_around_the_seam(source, {"*": SEND_CALLS}) == []

    def test_an_allowance_is_for_its_own_function(self):
        """`_send_smtp` may open a session; a wrapper beside it may not send."""
        source = (
            "def _send_smtp(msg, config):\n"
            "    server = _open_smtp(config)\n"
            "def send_email(msg, config):\n"
            "    return _send_smtp(msg, config)\n"
        )
        allowed = SEND_ALLOWED["skills/email/__init__.py"]
        assert sends_around_the_seam(source, allowed) == ["4: calls _send_smtp"]

    def test_the_caller_walker_reports_a_computed_caller(self):
        source = (
            "deliver(config, origin='system', system_caller='auth_mail')\n"
            "deliver(config, origin='system', system_caller=name)\n"
            "deliver(config, origin='system')\n"
            "deliver(config, origin='user')\n"
        )
        assert [c for _, c in system_callers_in(source)] == ["auth_mail", None, None]

    def test_only_the_send_verb_asks_for_a_fresh_send(self):
        """`forward` and `reply` never clear on the address the user named."""
        found = set()
        for rel, source in _sources():
            for function, value in fresh_send_arguments(source):
                found.add((rel, function, value))
        assert found == {
            ("mail/send.py", "deliver", "fresh_send"),
            ("skills/email/__init__.py", "cmd_send", "True"),
            ("skills/email/__init__.py", "_deliver_user_mail", "fresh_send"),
        }

    def test_the_fresh_send_walker_sees_a_call(self):
        source = (
            "def cmd_forward(args):\n"
            "    _deliver_user_mail(sender, mail, fresh_send=True)\n"
            "deliver(config, fresh_send=flag)\n"
        )
        assert fresh_send_arguments(source) == [("cmd_forward", "True"), (None, "flag")]


def fresh_send_arguments(source: str) -> list[tuple[str | None, str]]:
    """Each ``fresh_send=`` keyword passed in ``source``: its enclosing function and value."""
    found: list[tuple[str | None, str]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if keyword.arg == "fresh_send":
                    found.append((function, ast.unparse(keyword.value)))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(ast.parse(source), None)
    return found


class TestTheOutboundCheckpoint:
    """Who is asked about, and what stays recorded, with real checkpoints and rows."""

    @pytest.fixture
    def config(self, tmp_path):
        db.init_db(tmp_path / "test.db")
        return _config(tmp_path, floor="off")

    @pytest.fixture
    def attempt(self, config, monkeypatch):
        """This process as a skill command of a running task, with its checkpoint."""
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, _turn(config, f"Write to {STRANGER}"))
        path = Path(tempfile.gettempdir()) / f"istota-test-mail-{os.getpid()}.sock"
        checkpoint = Checkpoint(config, task, socket_path=path)
        checkpoint.start()
        monkeypatch.setattr(outbound_client, "_process_client", outbound_client.Client(str(path)))
        yield checkpoint
        checkpoint.close()

    @staticmethod
    def _rows(config, *columns):
        with db.get_db(config.db_path) as conn:
            return {row["destination"]: tuple(row[column] for column in columns)
                    for row in conn.execute("SELECT * FROM task_traffic WHERE path = 'mail'")}

    SENDERS = {
        "bot": _sender,
        "account": lambda: replace(_sender(), kind="account", from_addr=OWN, account_id=3),
        "gmail": lambda: _gmail_sender(),
    }

    @staticmethod
    def _sent(smtp, gmail):
        return len(smtp) + sum(call.url.path.endswith("/send") for call in gmail["calls"])

    @pytest.mark.parametrize("sender", SENDERS)
    def test_one_row_per_recipient_from_every_mailbox(self, config, attempt, smtp, gmail, sender):
        mail = OutboundMail(to=(STRANGER, f"Alice <{OWN.upper()}>"), cc=("other@example.invalid",),
                            bcc=(TRUSTED, STRANGER), subject="S", body="Hello " * 50)
        result = deliver(config, user_id=USER, sender=self.SENDERS[sender](), mail=mail,
                         origin="user", limited=False)
        assert isinstance(result, Sent) and self._sent(smtp, gmail) == 1
        assert result.size > 300
        attempt.close()
        assert self._rows(config, "named_by", "count", "bytes_sent", "bytes_received", "refusals") == {
            # Named in the user's words, own, trusted, and an address nobody named.
            STRANGER: ("user", 1, result.size, None, 0),
            OWN: ("user", 1, result.size, None, 0),
            TRUSTED: ("user", 1, result.size, None, 0),
            "other@example.invalid": ("model", 1, result.size, None, 0),
        }

    @pytest.mark.parametrize("sender", SENDERS)
    def test_a_refusal_for_one_recipient_sends_nothing(self, config, attempt, smtp, gmail, sender):
        attempt.policy = lambda out, _facts: Verdict(out.destination != STRANGER)
        mail = OutboundMail(to=(OWN,), cc=(STRANGER,), subject="S", body="B")
        result = deliver(config, user_id=USER, sender=self.SENDERS[sender](), mail=mail,
                         origin="user", limited=False)
        assert isinstance(result, Refused) and result.reason == send.OUTBOUND_REFUSED
        assert STRANGER in result.message
        assert _outbound_gate(result)["reason"] == send.OUTBOUND_REFUSED
        assert self._sent(smtp, gmail) == 0
        attempt.close()
        assert self._rows(config, "count", "refusals", "bytes_sent") == {
            OWN: (1, 0, None), STRANGER: (0, 1, None)}

    def test_a_dead_socket_stops_nothing(self, config, attempt, smtp, caplog):
        attempt._server.stop()
        assert isinstance(_deliver(config, STRANGER), Sent)
        assert len(smtp) == 1
        assert STRANGER not in caplog.text

    def test_a_checkpoint_that_hangs_costs_a_long_list_a_bounded_time(self, config, attempt, smtp, monkeypatch):
        clock = [0.0]

        def hang(_client, _message, _seconds):
            clock[0] += outbound_client.TIMEOUT_SECONDS
            raise TimeoutError

        monkeypatch.setattr(outbound_client.Client, "_exchange", hang)
        monkeypatch.setattr(send, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        result = _deliver(config, *(f"p{n}@example.invalid" for n in range(100)))
        assert isinstance(result, Sent) and len(smtp) == 1
        assert clock[0] <= 2 * (send._CHECKPOINT_SECONDS + 2 * outbound_client.TIMEOUT_SECONDS)

    def test_the_seams_own_refusal_and_its_hold(self, tmp_path, config, attempt, smtp):
        assert _deliver(config, BOT, limited=True).reason == EGRESS_LIMITED_REASON
        held = _config(tmp_path, floor="untrusted")
        assert isinstance(_deliver(held, STRANGER), Held)
        assert _deliver(held, STRANGER, on_hold="refuse").reason == send.HELD
        attempt.close()
        assert self._rows(config, "count", "refusals") == {BOT: (0, 1)}

    def test_system_mail_is_not_asked_about(self, config, attempt, smtp):
        _deliver(config, STRANGER, origin="system", system_caller="test")
        attempt.close()
        assert len(smtp) == 1 and self._rows(config, "count") == {}

    @pytest.mark.parametrize("own_connection", [True, False])
    def test_mail_after_the_attempt_writes_its_rows_at_once(self, config, smtp, own_connection):
        task_id = _turn(config, f"Write to {TRUSTED}")
        with db.get_db(config.db_path) as conn:
            _deliver(config, TRUSTED, STRANGER, task_id=task_id, conn=conn if own_connection else None)
        assert len(smtp) == 1
        rows = self._rows(config, "task_id", "source_type", "named_by", "count")
        assert rows == {TRUSTED: (task_id, "web", "user", 1), STRANGER: (task_id, "web", None, 1)}

    def test_a_live_grant_on_the_thread_is_the_users_word(self, config, smtp):
        from istota.mail import thread_grants

        task_id = _turn(config, "Answer them")
        with db.get_db(config.db_path) as conn:
            thread_grants.grant(conn, user_id=USER, thread_key="email-thread-1", address=STRANGER,
                                source="draft_release", task_id=task_id)
        _deliver(config, STRANGER, "other@example.invalid", task_id=task_id, thread_key="email-thread-1")
        assert self._rows(config, "named_by") == {STRANGER: ("user",), "other@example.invalid": (None,)}

    def test_a_mail_no_task_made_leaves_no_row(self, config, smtp):
        _deliver(config, STRANGER)
        assert len(smtp) == 1 and self._rows(config, "count") == {}

    def test_a_refusal_after_the_attempt(self, config, smtp, monkeypatch):
        """As a later policy will have it: the daemon's own mail is stopped the same way."""
        monkeypatch.setattr(Checkpoint, "ask", lambda *_: Verdict(False))
        result = _deliver(config, STRANGER, task_id=_turn(config, "p"))
        assert result.reason == send.OUTBOUND_REFUSED and smtp == []

    def test_a_locked_database_sends_once(self, config, smtp, monkeypatch, caplog):
        """The record gives up, and nothing waits on a lock the caller holds."""
        from istota.outbound import checkpoint as checkpoint_module

        task_id = _turn(config, "p")
        monkeypatch.setattr(checkpoint_module, "BUSY_TIMEOUT_MS", 1)
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            result = _deliver(config, STRANGER, task_id=task_id)
        assert isinstance(result, Sent) and len(smtp) == 1
        assert self._rows(config, "count") == {}
        assert "outbound_record_failed" in caplog.text and STRANGER not in caplog.text

    def test_a_failed_send_is_a_contact_and_its_retry_another(self, config, smtp, monkeypatch):
        import smtplib

        task_id = _turn(config, "p")

        def down(_config, _sender, _mail):
            raise smtplib.SMTPServerDisconnected("gone")

        with monkeypatch.context() as patched:
            patched.setitem(send._BACKENDS, "smtp", down)
            with pytest.raises(smtplib.SMTPServerDisconnected):
                _deliver(config, STRANGER, task_id=task_id)
        assert self._rows(config, "count", "bytes_sent") == {STRANGER: (1, None)}
        result = _deliver(config, STRANGER, task_id=task_id)
        assert len(smtp) == 1
        assert self._rows(config, "count", "bytes_sent") == {STRANGER: (2, result.size)}

    @pytest.mark.parametrize("task_gone", [False, True])
    def test_a_released_draft(self, config, smtp, task_gone):
        """No row while it waits. Whoever releases it names the recipient."""
        from istota.mail import drafts

        held = _config(config.db_path.parent, floor="untrusted")
        held.email.smtp_host = "smtp.example.com"
        task_id = _turn(held, "p")
        draft = _deliver(held, STRANGER, task_id=task_id)
        assert isinstance(draft, Held) and self._rows(held, "count") == {}
        if task_gone:
            with db.get_db(held.db_path) as conn:
                conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        drafts.release(held, draft.draft_id)
        assert len(smtp) == 1
        assert self._rows(held, "task_id", "user_id", "source_type", "named_by", "count") == {
            STRANGER: (task_id, USER, "draft" if task_gone else "web", "user", 1)}

    def test_a_refused_release_leaves_the_draft_waiting(self, config, smtp, monkeypatch):
        from istota.mail import drafts

        held = _config(config.db_path.parent, floor="untrusted")
        held.email.smtp_host = "smtp.example.com"
        draft = _deliver(held, STRANGER, task_id=_turn(held, "p"))
        monkeypatch.setattr(Checkpoint, "ask", lambda *_: Verdict(False))
        with pytest.raises(drafts.DraftError, match=send.OUTBOUND_REFUSED):
            drafts.release(held, draft.draft_id)
        assert smtp == [] and [row["status"] for row in _drafts(held)] == ["pending"]

    def test_an_invitation_belongs_to_the_task_that_made_the_event(self, config, smtp, monkeypatch):
        from istota.sharing import events, itip

        config.email.smtp_host = "smtp.example.com"
        monkeypatch.setattr(events, "get_event", lambda *_a: SimpleNamespace(id=1, status="active"))
        monkeypatch.setattr(itip, "build_request", lambda *_a, **_k: b"BEGIN:VCALENDAR")
        monkeypatch.setattr(itip, "_message", lambda *_a: ("Lunch", "Tuesday"))
        task_id = _turn(config, "Lunch on Tuesday")
        itip.deliver_invitations(
            config, USER, ["uid"], limits=send.MailLimits(limited=False, forced_all=False), task_id=task_id)
        assert len(smtp) == 1
        assert self._rows(config, "task_id", "named_by") == {OWN: (task_id, "user")}
