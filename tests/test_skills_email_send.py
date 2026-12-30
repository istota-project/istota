"""Stage 2 — richer send (cc/bcc/attach/reply-to), reply/reply-all, gated mark/delete."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from istota import db
from istota.config import Config
from istota.config import EmailConfig as AppEmailConfig
from istota.config import UserConfig
from istota.skills.email import (
    Email,
    EmailConfig,
    _recipients,
    cmd_delete,
    delete_email,
    cmd_mark,
    cmd_reply,
    cmd_send,
    main,
    mark_email,
    reply_subject,
)
from istota.mail.ownership import same_mailbox
from istota.mail.send import OutboundMail, bot_sender, deliver

from tests.support.skill_cli import run_skill_main

BOT = "bot@example.com"


@pytest.fixture
def econf():
    return EmailConfig(
        imap_host="imap.test", imap_port=993, imap_user="u", imap_password="p",
        smtp_host="smtp.test", smtp_port=587, bot_email=BOT,
    )


@pytest.fixture
def skill_env(monkeypatch, tmp_path):
    dbp = tmp_path / "istota.db"
    db.init_db(dbp)
    cfg = Config(admin_users={"alice"})
    cfg.db_path = dbp
    # The outbound approval gate runs for real on `send` / `reply`, and the
    # default floor (`untrusted`) would hold every recipient below. These are
    # send-mechanics tests; the gate has its own files (test_outbound_gate.py,
    # test_outbound_gate_fires.py), so switch it off rather than patch it out.
    cfg.email = AppEmailConfig(
        enabled=True, bot_email=BOT, outbound_approval_floor="off",
    )
    cfg.users = {
        "alice": UserConfig(email_addresses=["alice@personal.com"]),
        "dana": UserConfig(email_addresses=["dana@personal.com"]),
    }
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: cfg)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    # An attachment path is scoped, because the skill CLI runs host-side with
    # the daemon's filesystem view and an unscoped path argument is an
    # arbitrary read. `--attach` is `EGRESS`, so the root is the caller's own
    # workspace and nothing else — not the deferred dir, and not the task's
    # channel directory — since the bytes leave the task. Give the fixture both
    # roots the executor exports and put the attachment in the workspace.
    deferred = tmp_path / "deferred"
    deferred.mkdir()
    (deferred / "x.txt").write_text("in the deferred dir")
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred))
    mount = tmp_path / "mount"
    (mount / "Users" / "alice").mkdir(parents=True)
    (mount / "Users" / "alice" / "x.txt").write_text("attachment")
    monkeypatch.setenv("NEXTCLOUD_MOUNT_PATH", str(mount))
    for k, v in {"SMTP_HOST": "smtp.test", "IMAP_HOST": "imap.test",
                 "IMAP_USER": "u", "IMAP_PASSWORD": "p", "SMTP_FROM": BOT}.items():
        monkeypatch.setenv(k, v)
    cfg._test_attachment = str(mount / "Users" / "alice" / "x.txt")
    cfg._test_deferred_attachment = str(deferred / "x.txt")
    return cfg


def _send(econf, **fields) -> str:
    """Send through the seam's SMTP backend; the Message-ID it reports."""
    result = deliver(
        Config(email=AppEmailConfig(bot_email=econf.bot_email)), user_id="alice", sender=bot_sender(econf),
        mail=OutboundMail(**fields), origin="approved", limited=False,
    )
    return result.message_id


@pytest.fixture
def smtp_sent():
    """Every message the seam's SMTP backend hands to `_send_smtp`.

    The verbs send through `mail.send.deliver`, so the message checked here is
    the one the seam built.
    """
    sent = []

    def fake(msg, config, recipients=None, sent_folder="", envelope_from=None):
        sent.append({"msg": msg, "recipients": recipients, "sent_folder": sent_folder})
        return "saved"

    with patch("istota.skills.email._send_smtp", side_effect=fake):
        yield sent


def _attachment_texts(msg) -> list[str]:
    return [part.get_content() for part in msg.iter_attachments()]


def _mail(uid, sender, *, to=(), cc=(), message_id=None, references=None, subject="Subj"):
    return Email(
        id=uid, subject=subject, sender=sender, date="Mon, 01 Jun 2026 00:00:00 +0000",
        body="body", attachments=[], message_id=message_id, references=references,
        to=tuple(to), cc=tuple(cc), body_text="body",
    )


# --- send enhancements -----------------------------------------------------


class TestSend:
    def test_bcc_not_transmitted_but_recipient_included(self, econf):
        captured = {}

        def fake_send(server_msg, to_addrs=None):
            captured["msg"] = server_msg
            captured["to_addrs"] = to_addrs

        server = MagicMock()
        server.__enter__ = MagicMock(return_value=server)
        server.__exit__ = MagicMock(return_value=False)
        server.send_message.side_effect = fake_send
        with patch("smtplib.SMTP", return_value=server), \
             patch("istota.skills.email._save_to_sent"):
            _send(
                econf, to=("a@out.com",), subject="Hi", body="b",
                cc=("c@out.com",), bcc=("secret@out.com",),
            )
        # Bcc stripped from headers, but present in envelope recipients.
        assert captured["msg"]["Bcc"] is None
        assert "secret@out.com" in captured["to_addrs"]
        assert "a@out.com" in captured["to_addrs"]
        assert "c@out.com" in captured["to_addrs"]
        assert captured["msg"]["Cc"] == "c@out.com"

    def test_a_teardown_failure_after_acceptance_is_not_a_failed_send(
        self, econf,
    ):
        """QUIT runs after the server accepted DATA, so a non-221 reply there
        must not read as a refusal.

        `smtplib.SMTP.__exit__` raises `SMTPResponseException` on any non-221
        QUIT reply — a relay answering 421 under load is the ordinary way to get
        one — and by then the message is irreversibly on its way. Propagating it
        makes a delivered message look refused, and `outbound_drafts.release`
        reverts its claim on any exception: the row returns to `pending`, the
        card offers Retry, and the retry sends the same mail a second time.
        """
        import smtplib

        server = MagicMock()
        server.quit.side_effect = smtplib.SMTPResponseException(
            421, b"Service not available, closing transmission channel",
        )
        with patch("smtplib.SMTP", return_value=server), \
             patch("istota.skills.email._save_to_sent"):
            message_id = _send(econf, to=("a@out.com",), subject="Hi", body="b")

        assert server.send_message.call_count == 1
        assert message_id  # reported as sent, because it was
        server.close.assert_called_once()  # socket still cleaned up

    def test_a_failure_before_acceptance_still_raises(self, econf):
        """The other direction: a refusal must not be swallowed with it."""
        import smtplib

        server = MagicMock()
        server.send_message.side_effect = smtplib.SMTPRecipientsRefused(
            {"a@out.com": (550, b"No such user")},
        )
        with patch("smtplib.SMTP", return_value=server), \
             patch("istota.skills.email._save_to_sent"):
            with pytest.raises(smtplib.SMTPRecipientsRefused):
                _send(econf, to=("a@out.com",), subject="Hi", body="b")

        # Closed rather than QUIT — the session is not in a state to be quit.
        server.close.assert_called_once()
        server.quit.assert_not_called()

    def test_the_smtp_socket_carries_a_timeout(self, econf):
        """Unbounded, `release` from a browser tap could pin a thread-pool
        worker forever and stall the room stream for every user."""
        from istota.skills.email import _SMTP_TIMEOUT_SECONDS

        server = MagicMock()
        with patch("smtplib.SMTP", return_value=server) as ctor, \
             patch("istota.skills.email._save_to_sent"):
            _send(econf, to=("a@out.com",), subject="Hi", body="b")

        assert ctor.call_args.kwargs["timeout"] == _SMTP_TIMEOUT_SECONDS

    def test_attachments_added(self, econf, tmp_path):
        f = tmp_path / "report.txt"
        f.write_text("data")
        captured = {}

        def fake_send(server_msg, to_addrs=None):
            captured["msg"] = server_msg

        server = MagicMock()
        server.__enter__ = MagicMock(return_value=server)
        server.__exit__ = MagicMock(return_value=False)
        server.send_message.side_effect = fake_send
        with patch("smtplib.SMTP", return_value=server), \
             patch("istota.skills.email._save_to_sent"):
            _send(econf, to=("a@out.com",), subject="S", body="b", attachments=(f,))
        names = [p.get_filename() for p in captured["msg"].iter_attachments()]
        assert "report.txt" in names

    def test_reply_to_header(self, econf):
        captured = {}
        server = MagicMock()
        server.__enter__ = MagicMock(return_value=server)
        server.__exit__ = MagicMock(return_value=False)
        server.send_message.side_effect = lambda m, to_addrs=None: captured.__setitem__("msg", m)
        with patch("smtplib.SMTP", return_value=server), \
             patch("istota.skills.email._save_to_sent"):
            _send(econf, to=("a@out.com",), subject="S", body="b",
                  reply_to="desk@example.com")
        assert captured["msg"]["Reply-To"] == "desk@example.com"

    def test_recipients_dedup(self):
        assert _recipients("a@x.com", ["a@x.com", "b@y.com"], None) == ["a@x.com", "b@y.com"]

    def test_cmd_send_passes_options(self, skill_env, smtp_sent):
        attachment = skill_env._test_attachment
        args = MagicMock(to="a@out.com", subject="S", body="hi", body_file=None,
                         html=False, cc="c@out.com", bcc="d@out.com",
                         attach=[attachment], reply_to="r@x.com", account=None, send_from=None, as_user=False)
        with patch("istota.skills.email._write_deferred_sent_email"):
            res = cmd_send(args)
        assert res["status"] == "ok"
        [sent] = smtp_sent
        msg = sent["msg"]
        assert msg["Cc"] == "c@out.com"
        assert msg["Bcc"] is None
        assert sent["recipients"] == ["a@out.com", "c@out.com", "d@out.com"]
        assert _attachment_texts(msg) == ["attachment"]
        assert msg["Reply-To"] == "r@x.com"
        assert msg["From"] == f"Istota <{BOT}>"
        assert sent["sent_folder"] == "Sent Items"

    def test_an_attachment_outside_the_workspace_is_refused(self, skill_env):
        """The CLI runs host-side with the daemon's filesystem view, so a path
        the model chose is an arbitrary read unless it is scoped.

        Driven through `main`: `--attach` is declared `EGRESS` and resolved by
        `parse_and_resolve`, so a hand-built namespace reaches no boundary at
        all and this would pass against a verb carrying no stamp.
        """
        with patch("istota.skills.email._send_smtp") as smtp, \
             patch("istota.skills.email._write_deferred_sent_email"):
            run = run_skill_main(main, [
                "send", "--to", "a@out.com", "--subject", "S", "--body", "hi",
                "--attach", "/etc/hosts",
            ])
        smtp.assert_not_called()
        assert run.exit_code == 1
        assert run.envelope["reason"] == "host_path_refused"

    def test_an_attachment_in_the_deferred_dir_is_sent(self, skill_env, smtp_sent):
        """The root `EGRESS` keeps, and the one it is easy to drop by accident.

        What `EGRESS` excludes is *shared* material — `{mount}/Talk` and the
        channel directory, asserted above. The deferred dir is neither: it is
        the user's own temp directory, shared with that user's other
        concurrent tasks and with nobody else, and on a deployment with no
        mount it is the only root a task has, so excluding it refused every
        attachment on that shape. The held-draft path is narrower still and
        stays so — `outbound_drafts._confined_attachment` re-checks against
        the workspace alone at release, because a draft outlives the temp dir
        — which is a durability rule rather than this one.
        """
        with patch("istota.skills.email._write_deferred_sent_email"):
            run = run_skill_main(main, [
                "send", "--to", "a@out.com", "--subject", "S", "--body", "hi",
                "--attach", skill_env._test_deferred_attachment,
            ])
        assert run.exit_code == 0, run.stdout
        [sent] = smtp_sent
        assert _attachment_texts(sent["msg"]) == ["in the deferred dir"]

    def test_an_attachment_in_the_workspace_is_sent(self, skill_env, smtp_sent):
        """The other half: the refusal above passes against a verb that refuses
        everything, so the admitted case has to be asserted beside it."""
        with patch("istota.skills.email._write_deferred_sent_email"):
            run = run_skill_main(main, [
                "send", "--to", "a@out.com", "--subject", "S", "--body", "hi",
                "--attach", skill_env._test_attachment,
            ])
        assert run.exit_code == 0, run.stdout
        [sent] = smtp_sent
        assert _attachment_texts(sent["msg"]) == ["attachment"]

    def test_cmd_send_echoes_message_id(self, skill_env, smtp_sent):
        """The ok envelope carries the sent Message-ID so 'sent' is backed by
        a concrete identifier the agent can quote (ISSUE-175)."""
        args = MagicMock(to="a@out.com", subject="S", body="hi", body_file=None,
                         html=False, cc=None, bcc=None, attach=None, reply_to=None,
                         account=None, send_from=None, as_user=False)
        with patch("istota.skills.email._write_deferred_sent_email"):
            res = cmd_send(args)
        [sent] = smtp_sent
        assert res["message_id"] == sent["msg"]["Message-ID"]
        assert res["message_id"].endswith("@example.com>")


# --- reply / reply-all -----------------------------------------------------


class TestReply:
    def test_reply_threads_from_fetched_message(self, skill_env, smtp_sent):
        orig = _mail("5", "client@out.com", to=[BOT], message_id="<orig@x>",
                     references="<older@x>", subject="Project")
        args = MagicMock(id="5", body="thanks", body_file=None, html=False,
                         attach=None, all=False, scope="all", command="reply",
                         account=None, folder=None, send_from=None, as_user=False)
        with patch("istota.skills.email.read_email", return_value=orig), \
             patch("istota.skills.email._write_deferred_sent_email"):
            res = cmd_reply(args)
        assert res["status"] == "ok"
        assert res["to"] == "client@out.com"
        [sent] = smtp_sent
        msg = sent["msg"]
        assert res["message_id"] == msg["Message-ID"]
        assert msg["To"] == "client@out.com"
        assert msg["In-Reply-To"] == "<orig@x>"
        assert msg["References"] == "<older@x> <orig@x>"
        assert msg["Subject"] == "Re: Project"
        assert sent["recipients"] == ["client@out.com"]

    def test_reply_all_includes_others_excludes_bot_and_self(self, skill_env, smtp_sent):
        orig = _mail(
            "5", "client@out.com",
            to=[BOT, "colleague@out.com", "bot+alice@example.com"],
            cc=["cc1@out.com", "client@out.com"], message_id="<orig@x>",
        )
        args = MagicMock(id="5", body="ok", body_file=None, html=False,
                         attach=None, all=True, scope="all", command="reply",
                         account=None, folder=None, send_from=None, as_user=False)
        with patch("istota.skills.email.read_email", return_value=orig), \
             patch("istota.skills.email._write_deferred_sent_email"):
            res = cmd_reply(args)
        cc = res["cc"]
        assert smtp_sent[0]["msg"]["Cc"] == ", ".join(cc)
        assert "colleague@out.com" in cc
        assert "cc1@out.com" in cc
        # bot base + plus-address + the original sender (already the To) excluded
        assert not any("bot@example.com" in c or "bot+" in c for c in cc)
        assert "client@out.com" not in cc

    def test_reply_to_other_users_mail_is_not_found(self, skill_env):
        orig = _mail("5", "x@out.com", to=["bot+dana@example.com"], message_id="<o@x>")
        args = MagicMock(id="5", body="ok", body_file=None, html=False,
                         attach=None, all=False, scope="all", command="reply",
                         account=None, folder=None)
        with patch("istota.skills.email.read_email", return_value=orig):
            res = cmd_reply(args)
        assert res["status"] == "not_found"

    def test_a_plus_address_is_the_same_mailbox(self):
        assert same_mailbox("bot@example.com", BOT)
        assert same_mailbox("bot+alice@example.com", BOT)
        assert not same_mailbox("someone@example.com", BOT)
        assert not same_mailbox("bot@example.com", "")


# --- gated mark / delete ---------------------------------------------------


class TestGatedOps:
    def test_mark_refuses_without_confirmed(self, skill_env):
        args = MagicMock(id="5", action="read", confirmed=False)
        res = cmd_mark(args)
        assert res["status"] == "error"
        assert res["needs_confirmation"] is True

    def test_delete_refuses_without_confirmed(self, skill_env):
        args = MagicMock(id="5", confirmed=False, account=None)
        res = cmd_delete(args)
        assert res["status"] == "error"
        assert res["needs_confirmation"] is True

    def test_mark_confirmed_on_own_mail(self, skill_env):
        orig = _mail("5", "x@out.com", to=["bot+alice@example.com"], message_id="<o@x>")
        args = MagicMock(id="5", action="read", confirmed=True, scope="all",
                         account=None, folder=None, send_from=None, as_user=False)
        with patch("istota.skills.email.read_email", return_value=orig), \
             patch("istota.skills.email.mark_email", return_value=True) as me:
            res = cmd_mark(args)
        assert res["status"] == "ok"
        me.assert_called_once()

    def test_delete_confirmed_refuses_other_users_mail(self, skill_env):
        orig = _mail("5", "x@out.com", to=["bot+dana@example.com"], message_id="<o@x>")
        args = MagicMock(id="5", confirmed=True, scope="all", account=None)
        with patch("istota.skills.email.read_email", return_value=orig), \
             patch("istota.skills.email.delete_email", return_value=True) as de:
            res = cmd_delete(args)
        assert res["status"] == "not_found"
        de.assert_not_called()

    @staticmethod
    def _wire(econf, email_id, action):
        """Run ``mark_email`` through the real imap-tools ``MailBox`` over a
        fake ``imaplib`` connection, and answer that connection."""
        client = MagicMock()
        client._simple_command.return_value = ("OK", [b"logged in"])
        client.select.return_value = ("OK", [b"1"])
        client.uid.return_value = ("OK", [b""])
        client.expunge.return_value = ("OK", [None])
        client.logout.return_value = ("BYE", [b""])
        with patch("imaplib.IMAP4_SSL", return_value=client):
            mark_email(email_id, action, config=econf)
        return client

    @pytest.mark.parametrize("action,store", [
        ("read", ("+FLAGS", "(\\Seen)")),
        ("unread", ("-FLAGS", "(\\Seen)")),
        ("flagged", ("+FLAGS", "(\\Flagged)")),
    ])
    def test_mark_email_flag_mapping(self, econf, action, store):
        client = self._wire(econf, "5", action)
        client.uid.assert_called_once_with("STORE", "5", *store)

    def test_mark_never_expunges(self, econf):
        """ISSUE-799: imap-tools' ``flag()`` runs a folder-wide ``EXPUNGE``
        after its STORE, which removes every message another client flagged
        ``\\Deleted``. A mark sends the STORE and nothing that removes mail."""
        client = self._wire(econf, "5", "read")
        client.expunge.assert_not_called()
        commands = [c.args[0].upper() for c in client.uid.call_args_list]
        assert "EXPUNGE" not in commands

    @pytest.mark.parametrize("bad_id", [
        "5 +FLAGS (\\Deleted)\r\nA1 EXPUNGE", "1:*", "5,9", "*", "", "\u00b2",
    ])
    def test_mark_and_delete_take_one_uid_only(self, econf, bad_id):
        """A set passes `clean_uids`, but the scope check reads only its first
        message, so `1:*` would flag or delete other users' mail."""
        with patch("imaplib.IMAP4_SSL") as ssl_client:
            with pytest.raises(ValueError):
                mark_email(bad_id, "read", config=econf)
            assert delete_email(bad_id, config=econf) is False
        ssl_client.assert_not_called()

    @pytest.mark.parametrize("cmd", [cmd_mark, cmd_delete])
    def test_a_uid_set_is_refused_before_the_scope_check(self, cmd):
        args = MagicMock(id="1:*", confirmed=True, action="read", account=None)
        with patch("istota.skills.email._read_scoped") as scoped:
            res = cmd(args)
        assert res["status"] == "error"
        scoped.assert_not_called()

    def test_mark_raises_when_the_server_refuses(self, econf):
        client = MagicMock()
        client._simple_command.return_value = ("OK", [b"logged in"])
        client.select.return_value = ("OK", [b"1"])
        client.uid.return_value = ("NO", [b"no such message"])
        client.logout.return_value = ("BYE", [b""])
        with patch("imaplib.IMAP4_SSL", return_value=client), \
             pytest.raises(RuntimeError, match="no such message"):
            mark_email("5", "read", config=econf)

    def test_mark_email_invalid_action(self, econf):
        with pytest.raises(ValueError):
            mark_email("5", "bogus", config=econf)


class TestGatedViaMain:
    def test_delete_without_confirmed_exits_nonzero(self, skill_env):
        from istota.skills.email import main
        with pytest.raises(SystemExit) as exc:
            main(["delete", "5"])
        assert exc.value.code == 1


# --- multipart/alternative (HTML briefing email) ---------------------------


def _capture_sent(fn):
    """Run ``fn`` with SMTP mocked; return the serialized EmailMessage."""
    captured = {}
    server = MagicMock()
    server.__enter__ = MagicMock(return_value=server)
    server.__exit__ = MagicMock(return_value=False)
    server.send_message.side_effect = (
        lambda m, to_addrs=None: captured.__setitem__("msg", m)
    )
    with patch("smtplib.SMTP", return_value=server), \
         patch("istota.skills.email._save_to_sent"):
        fn()
    return captured["msg"]


class TestMultipartAlternative:
    """``html_body`` turns a send into multipart/alternative (plain + HTML)."""

    def test_html_body_builds_both_parts(self, econf):
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject="S", body="plain text",
            html_body="<html><body><p>rich</p></body></html>",
        ))
        assert msg.get_content_type() == "multipart/alternative"
        types = [p.get_content_type() for p in msg.iter_parts()]
        assert types == ["text/plain", "text/html"]
        parts = list(msg.iter_parts())
        assert "plain text" in parts[0].get_content()
        assert "<p>rich</p>" in parts[1].get_content()

    def test_without_html_body_stays_single_part(self, econf):
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject="S", body="plain text",
        ))
        assert msg.get_content_type() == "text/plain"
        assert not msg.is_multipart()

    def test_blank_html_body_stays_single_part(self, econf):
        """An empty render (the renderer's failure signal) must not go multipart."""
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject="S", body="plain", html_body="",
        ))
        assert msg.get_content_type() == "text/plain"

    def test_multipart_with_attachment_keeps_both_alternatives(self, econf, tmp_path):
        f = tmp_path / "report.txt"
        f.write_text("data")
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject="S", body="plain",
            html_body="<html><body><p>rich</p></body></html>",
            attachments=(f,),
        ))
        assert msg.get_content_type() == "multipart/mixed"
        assert "report.txt" in [p.get_filename() for p in msg.iter_attachments()]
        body = msg.get_body(preferencelist=("html",))
        assert body is not None and "<p>rich</p>" in body.get_content()

    def test_a_reply_builds_both_parts(self, econf):
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject=reply_subject("Orig"), body="plain text",
            in_reply_to="<orig@x>",
            html_body="<html><body><p>rich</p></body></html>",
        ))
        assert msg.get_content_type() == "multipart/alternative"
        assert msg["Subject"] == "Re: Orig"
        assert msg["In-Reply-To"] == "<orig@x>"
        types = [p.get_content_type() for p in msg.iter_parts()]
        assert types == ["text/plain", "text/html"]

    def test_a_reply_without_html_body_stays_single_part(self, econf):
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject=reply_subject("Orig"), body="plain",
        ))
        assert msg.get_content_type() == "text/plain"

    def test_an_html_body_is_sent_with_a_derived_text_part(self, econf):
        """``content_type='html'`` alone used to send one text/html part, with
        nothing for a plain-text reader or the thread room card (ISSUE-770)."""
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject="S", body=_HTML, html=True,
        ))
        assert msg.get_content_type() == "multipart/alternative"
        plain, rich = list(msg.iter_parts())
        assert plain.get_content_type() == "text/plain"
        assert rich.get_content_type() == "text/html"
        assert rich.get_content().strip() == _HTML
        text = plain.get_content()
        assert "<" not in text
        assert "[the list](https://example.com/list)" in text
        assert "Books & films" in text

    def test_a_reply_with_an_html_body_is_sent_with_a_derived_text_part(self, econf):
        msg = _capture_sent(lambda: _send(
            econf, to=("a@out.com",), subject=reply_subject("Orig"), body=_HTML,
            in_reply_to="<orig@x>", html=True,
        ))
        assert msg.get_content_type() == "multipart/alternative"
        types = [p.get_content_type() for p in msg.iter_parts()]
        assert types == ["text/plain", "text/html"]
        assert "<" not in list(msg.iter_parts())[0].get_content()


_HTML = (
    '<p><strong>Books &amp; films</strong></p>'
    '<p>See <a href="https://example.com/list">the list</a>.</p>'
)
