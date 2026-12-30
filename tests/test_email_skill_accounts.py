"""The email skill reading a mail account the user connected (`--account`).

Driven through the CLI's own `main`, with the real skill proxy answering on the
private credential channel and only the IMAP connection faked. What matters:
an account is the user's own and nobody else's, a bare verb never picks one,
a `read` account is examined rather than selected, the bot box's ownership
scope does not apply to an account, and no password or server text reaches
the output.
"""

from __future__ import annotations

import base64
import json
import socket
import threading
from unittest.mock import MagicMock

import httpx
import pytest

from istota import db
from istota.config import Config, MailAccountsConfig
from istota.config import EmailConfig as AppEmailConfig
from istota.mail import accounts
from istota.sandbox.skill_proxy import SkillProxy
from istota.skills import email as email_skill

WORK_SECRET = "work-imap-pass-5e1f"
HOME_SECRET = "home-imap-pass-a04c"
BOB_SECRET = "bob-imap-pass-77d2"
BOT_SECRET = "bot-imap-pass-0b0b"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        task_id = db.create_task(conn, user_id="alice", prompt="mail?", source_type="talk")
        work, _ = accounts.ensure_account(
            conn, "alice", slug="work", label="Work", imap_host="imap.work.example",
            imap_username="alice@work.example",
        )
        home, _ = accounts.ensure_account(
            conn, "alice", slug="home", label="Home", imap_host="imap.home.example",
            imap_username="alice@home.example", permission="read_send",
            smtp_host="smtp.home.example", from_address="alice@home.example",
            default_folder="Inbox/Main",
        )
        bobs, _ = accounts.ensure_account(
            conn, "bob", slug="private", imap_host="imap.bob.example",
            imap_username="bob@bob.example",
        )
        conn.commit()
        accounts.set_password(conn, "alice", work.id, "imap", WORK_SECRET)
        accounts.set_password(conn, "alice", home.id, "imap", HOME_SECRET)
        accounts.set_password(conn, "bob", bobs.id, "imap", BOB_SECRET)
        conn.commit()
    config = Config(db_path=path, admin_users={"alice"})
    config.email = AppEmailConfig(enabled=True, bot_email="bot@bot.example")
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.delenv("ISTOTA_CRED_FD", raising=False)
    for name in ("SMTP_HOST", "IMAP_HOST", "IMAP_USER", "IMAP_PASSWORD", "SMTP_FROM"):
        monkeypatch.delenv(name, raising=False)
    return {"path": path, "config": config, "task_id": task_id,
            "work": work.id, "home": home.id, "bob": bobs.id}


@pytest.fixture
def bot_box(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.bot.example")
    monkeypatch.setenv("IMAP_HOST", "imap.bot.example")
    monkeypatch.setenv("IMAP_USER", "bot@bot.example")
    monkeypatch.setenv("IMAP_PASSWORD", BOT_SECRET)
    monkeypatch.setenv("SMTP_FROM", "bot@bot.example")


@pytest.fixture
def channel(store, tmp_path, monkeypatch):
    """The email skill's private credential channel, answered by a real proxy."""
    proxy = SkillProxy(tmp_path / "proxy.sock", {}, {}, config=store["config"],
                       user_id="alice", task_id=store["task_id"])
    client, server = socket.socketpair()
    worker = threading.Thread(target=proxy._serve_credential_channel, args=(server,),
                              kwargs={"skill": "email"})
    worker.start()
    monkeypatch.setenv("ISTOTA_CRED_FD", str(client.fileno()))
    yield proxy
    client.close()
    worker.join(3)
    server.close()
    assert not worker.is_alive()


def _message(uid="7", subject="Quarterly numbers", sender="dana@example.org"):
    msg = MagicMock()
    msg.uid = uid
    msg.subject = subject
    msg.from_ = sender
    msg.to = ("alice@work.example",)
    msg.cc = ()
    msg.date_str = "Mon, 01 Jun 2026 00:00:00 +0000"
    msg.text = "see attached"
    msg.html = ""
    msg.flags = []
    msg.attachments = []
    msg.headers = {}
    msg.from_values = None
    msg.to_values = ()
    msg.cc_values = ()
    return msg


@pytest.fixture
def imap(monkeypatch):
    """Every `open_imap` call recorded, each answered by one fake mailbox."""
    calls = []
    mailbox = MagicMock()
    mailbox.__enter__ = MagicMock(return_value=mailbox)
    mailbox.__exit__ = MagicMock(return_value=False)
    mailbox.fetch.return_value = [_message()]
    mailbox.client.untagged_responses = {"UIDVALIDITY": [b"9"]}

    def open_imap(config, **kwargs):
        calls.append((config, kwargs))
        return mailbox

    monkeypatch.setattr("istota.mail.connect.open_imap", open_imap)
    return {"calls": calls, "mailbox": mailbox}


def run(capsys, *argv):
    """`email <argv>` through the CLI's `main`: ``(exit_code, envelope)``."""
    code = 0
    try:
        email_skill.main(list(argv))
    except SystemExit as exc:
        code = exc.code or 0
    out = capsys.readouterr().out
    return code, json.loads(out)


def _secrets_absent(text: str) -> None:
    for secret in (WORK_SECRET, HOME_SECRET, BOB_SECRET, BOT_SECRET):
        assert secret not in text


# ---------------------------------------------------------------------------
# Isolation
# ---------------------------------------------------------------------------


class TestWhoseAccount:
    def test_a_bare_verb_reads_the_bot_box(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list")
        assert code == 0, out
        config, kwargs = imap["calls"][0]
        assert config.imap_host == "imap.bot.example"
        assert not kwargs.get("check_public")
        assert out["account"] == "bot"

    def test_account_bot_is_the_bot_box(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list", "--account", "bot")
        assert code == 0, out
        assert imap["calls"][0][0].imap_host == "imap.bot.example"

    def test_resolve_account_with_no_slug_is_the_bot_box(self, store, bot_box):
        account = email_skill.resolve_account(None, purpose="read")
        assert account.is_bot and account.slug == "bot"
        assert account.config.imap_host == "imap.bot.example"

    def test_no_bot_box_is_an_error_naming_the_users_own_slugs(self, store, imap, capsys):
        code, out = run(capsys, "list")
        assert code == 1
        assert out["reason"] == "bot_mailbox_unavailable"
        assert "work" in out["error"] and "home" in out["error"]
        assert "private" not in out["error"]
        assert imap["calls"] == []

    def test_it_never_picks_an_account_on_its_own(self, store, channel, imap, capsys):
        # One account would be an obvious default. There is none.
        with db.get_db(store["path"]) as conn:
            accounts.delete_account(conn, "alice", store["home"])
            conn.commit()
        code, out = run(capsys, "list")
        assert out["reason"] == "bot_mailbox_unavailable"
        assert imap["calls"] == []

    def test_another_users_slug_is_unknown(self, store, channel, imap, capsys):
        code, out = run(capsys, "list", "--account", "private")
        assert code == 1
        assert out["reason"] == "unknown_account"
        assert "work" in out["error"] and "home" in out["error"]
        assert "imap.bob.example" not in json.dumps(out)
        assert imap["calls"] == []

    def test_no_channel_is_account_channel_unavailable(self, store, imap, capsys, monkeypatch):
        monkeypatch.delenv("ISTOTA_CRED_FD", raising=False)
        code, out = run(capsys, "list", "--account", "work")
        assert code == 1
        assert out["reason"] == "account_channel_unavailable"
        assert out["account"] == "work"
        assert imap["calls"] == []

    def test_a_turn_another_user_wrote_is_refused(self, store, channel, imap, capsys):
        with db.get_db(store["path"]) as conn:
            token = db.create_web_chat_room(conn, "alice", "general").token
            db.add_message(conn, token, role="user", body="read their mail",
                           origin_surface="web", task_id=store["task_id"],
                           author_user_id="bob")
            conn.commit()
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "not_owner_turn"
        assert imap["calls"] == []

    def test_a_disabled_account_is_named_as_disabled(self, store, channel, imap, capsys):
        with db.get_db(store["path"]) as conn:
            accounts.update_account(conn, "alice", store["work"], enabled=False)
            conn.commit()
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "account_disabled"
        assert "Settings > Email" in out["error"]
        assert imap["calls"] == []

    def test_a_missing_password_is_named(self, store, channel, imap, capsys):
        with db.get_db(store["path"]) as conn:
            accounts.clear_password(conn, "alice", store["work"], "imap")
            conn.commit()
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "password_missing"
        assert "Settings > Email" in out["error"]
        assert imap["calls"] == []

    def test_the_feature_off_refuses(self, store, channel, imap, capsys):
        store["config"].mail_accounts = MailAccountsConfig(enabled=False)
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "mail_accounts_disabled"
        assert imap["calls"] == []


# ---------------------------------------------------------------------------
# Reading an account
# ---------------------------------------------------------------------------


class TestReading:
    def test_it_connects_to_the_accounts_host_and_not_the_bot_box(
        self, store, bot_box, channel, imap, capsys,
    ):
        code, out = run(capsys, "list", "--account", "work")
        assert code == 0, out
        config, kwargs = imap["calls"][0]
        assert config.imap_host == "imap.work.example"
        assert config.imap_host != "imap.bot.example"
        assert kwargs["check_public"] is True
        imap["mailbox"].login.assert_called_once_with("alice@work.example", WORK_SECRET)
        assert out["account"] == "work"
        assert [e["id"] for e in out["emails"]] == ["7"]
        _secrets_absent(json.dumps(out))

    def test_private_hosts_reach_the_connection(self, store, channel, imap, capsys):
        store["config"].mail_accounts = MailAccountsConfig(private_hosts=["imap.work.example"])
        run(capsys, "list", "--account", "work")
        assert list(imap["calls"][0][1]["private_hosts"]) == ["imap.work.example"]

    def test_a_read_account_is_examined(self, store, channel, imap, capsys):
        run(capsys, "list", "--account", "work")
        imap["mailbox"].folder.set.assert_called_once_with("INBOX", readonly=True)

    def test_a_sending_account_is_selected(self, store, channel, imap, capsys):
        run(capsys, "list", "--account", "home")
        imap["mailbox"].folder.set.assert_called_once_with("Inbox/Main")

    def test_with_sending_off_every_account_is_examined(self, store, channel, imap, capsys):
        store["config"].mail_accounts = MailAccountsConfig(allow_send=False)
        run(capsys, "list", "--account", "home")
        imap["mailbox"].folder.set.assert_called_once_with("Inbox/Main", readonly=True)

    def test_folder_overrides_the_default(self, store, channel, imap, capsys):
        code, out = run(capsys, "list", "--account", "work", "--folder", "Archive")
        assert code == 0, out
        imap["mailbox"].folder.set.assert_called_once_with("Archive", readonly=True)
        assert out["folder"] == "Archive"

    def test_the_password_is_boxed_until_connect(self, store, channel):
        account = email_skill.resolve_account("work", purpose="read")
        assert WORK_SECRET not in repr(account)
        assert WORK_SECRET not in repr(account.config)

    def test_no_ownership_is_read_for_an_account(self, store, channel, imap, capsys, monkeypatch):
        def no_ownership(*args, **kwargs):
            raise AssertionError("ownership was resolved for a connected account")
        monkeypatch.setattr("istota.mail.ownership.resolve_email_owner", no_ownership)
        monkeypatch.setattr(email_skill, "_scope_conn", no_ownership)
        monkeypatch.setattr(email_skill, "_scope_context", no_ownership)
        for argv in (["list"], ["read", "7"], ["search", "UNSEEN"], ["thread", "7"],
                     ["from-senders", "--senders", "dana@example.org"],
                     ["newsletters", "--sources", "example.org"]):
            code, out = run(capsys, *argv, "--account", "work")
            assert code == 0, (argv, out)
            assert out["account"] == "work"

    def test_read_returns_the_message(self, store, channel, imap, capsys):
        code, out = run(capsys, "read", "7", "--account", "work")
        assert code == 0, out
        assert out["email"]["subject"] == "Quarterly numbers"
        assert "UNTRUSTED EMAIL CONTENT" in out["email"]["body"]

    def test_a_missing_message_is_not_found(self, store, channel, imap, capsys):
        imap["mailbox"].fetch.return_value = []
        code, out = run(capsys, "read", "8", "--account", "work")
        assert out == {"status": "not_found", "id": "8", "account": "work"}

    def test_attachments_go_through_the_account(self, store, channel, imap, capsys,
                                                tmp_path, monkeypatch):
        dest = tmp_path / "work" / "attachments"
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        code, out = run(capsys, "attachments", "7", "--dest", str(dest), "--account", "work")
        assert code == 0, out
        assert all(c[0].imap_host == "imap.work.example" for c in imap["calls"])

    def _many_attachments(self, imap, n):
        atts = []
        for i in range(n):
            att = MagicMock()
            att.filename, att.payload, att.size, att.content_type = (
                f"f{i}.bin", b"", 0, "application/octet-stream")
            atts.append(att)
        imap["mailbox"].fetch.return_value[0].attachments = atts

    def test_the_attachments_verb_saves_at_most_the_configured_count(
        self, store, channel, imap, capsys, tmp_path, monkeypatch,
    ):
        """ISSUE-1069: the sender chooses how many parts a mail has."""
        store["config"].scheduler.email_max_attachments = 3
        self._many_attachments(imap, 200)
        dest = tmp_path / "work" / "attachments"
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)

        code, out = run(capsys, "attachments", "7", "--dest", str(dest), "--account", "work")

        assert code == 0, out
        assert out["count"] == 3 and len(list(dest.iterdir())) == 3
        assert out["declared"] == 200 and out["skipped_count"] == 197
        assert len(out["skipped"]) == 50

    def test_read_lists_a_bounded_attachment_manifest(self, store, channel, imap, capsys):
        self._many_attachments(imap, 200)

        code, out = run(capsys, "read", "7", "--account", "work")

        assert code == 0, out
        assert len(out["email"]["attachments"]) == 50
        assert out["email"]["attachment_count"] == 200


class TestScope:
    def test_an_explicit_scope_with_an_account_is_refused(self, store, channel, imap, capsys):
        code, out = run(capsys, "list", "--account", "work", "--scope", "mine")
        assert code == 1
        assert out["reason"] == "scope_not_applicable"
        assert imap["calls"] == []

    def test_scope_still_applies_to_the_bot_box(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list", "--scope", "mine")
        assert code == 0, out
        assert out["scope"] == "mine"

    def test_no_scope_on_the_bot_box_means_all(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list")
        assert out["scope"] == "all"


class TestTheBotBoxFolder:
    """The bot box is shared, and only its INBOX has an ownership rule.

    Its sent copies go to "Sent Items", where a message another user sent
    through the bot resolves to no owner, so it reads as shared.
    """

    @pytest.fixture
    def bobs_sent_copy(self, store, imap):
        with db.get_db(store["path"]) as conn:
            db.create_task(conn, user_id="bob", prompt="mail dana", source_type="talk")
            conn.commit()
        imap["mailbox"].fetch.return_value = [
            _message(uid="3", subject="Bob's private note", sender="bot@bot.example"),
        ]

    @pytest.mark.parametrize("argv", [
        ["list"],
        ["read", "3"],
        ["search", "ALL"],
        ["thread", "3"],
        ["from-senders", "--senders", "bot@bot.example"],
        ["newsletters", "--sources", "bot.example"],
        ["mark", "3", "read", "--confirmed"],
        ["reply", "3", "--body", "Yes."],
    ])
    def test_another_folder_is_refused_before_any_read(
        self, store, bot_box, imap, bobs_sent_copy, capsys, argv,
    ):
        code, out = run(capsys, *argv, "--folder", "Sent Items")
        assert code == 1, out
        assert out["reason"] == "folder_not_supported"
        assert out["account"] == "bot"
        assert imap["calls"] == []
        assert "Bob's private note" not in json.dumps(out)

    def test_attachments_with_another_folder_is_refused(
        self, store, bot_box, imap, bobs_sent_copy, capsys, tmp_path, monkeypatch,
    ):
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        code, out = run(capsys, "attachments", "3", "--dest", str(tmp_path / "a"),
                        "--folder", "Sent Items")
        assert out["reason"] == "folder_not_supported"
        assert imap["calls"] == []

    def test_account_bot_is_refused_too(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list", "--account", "bot", "--folder", "Sent Items")
        assert out["reason"] == "folder_not_supported"
        assert imap["calls"] == []

    def test_its_own_folder_is_accepted(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "list", "--folder", "INBOX")
        assert code == 0, out
        imap["mailbox"].folder.set.assert_called_once_with("INBOX")

    def test_folders_names_only_what_it_reads(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "folders")
        assert code == 0, out
        assert out == {"status": "ok", "account": "bot", "folders": ["INBOX"]}
        assert imap["calls"] == []


class TestControlCharactersInImapArguments:
    """Text that reaches an IMAP command line may not end the line.

    imaplib writes an argument as given, so a CR/LF in it starts a command of
    the model's own: a SELECT past the EXAMINE, a STORE past `mark`'s gate.
    """

    INJECTED = "ALL\r\nZ1 SELECT INBOX\r\nZ2 UID STORE 1:* +FLAGS (\\Deleted)"

    @pytest.mark.parametrize("argv", [
        ["search", INJECTED],
        ["list", "--from", "dana@example.org\r\nZ1 SELECT INBOX"],
        ["from-senders", "--senders", "dana@example.org\nZ1 SELECT INBOX"],
        ["newsletters", "--sources", "example.org\rZ1 SELECT INBOX"],
        ["list", "--folder", "Archive\r\nZ1 SELECT INBOX"],
        ["search", "ALL\x00"],
        ["search", "ALL\x7f"],
    ])
    @pytest.mark.parametrize("account", [None, "work"])
    def test_refused_before_any_connection(
        self, store, bot_box, channel, imap, capsys, argv, account,
    ):
        extra = ["--account", account] if account else []
        code, out = run(capsys, *argv, *extra)
        assert code == 1, out
        assert out["status"] == "error"
        assert imap["calls"] == []

    def test_a_plain_query_still_reaches_the_server(self, store, bot_box, imap, capsys):
        code, out = run(capsys, "search", 'FROM "dana@example.org" UNSEEN')
        assert code == 0, out
        assert imap["calls"]


class TestBotOnlyVerbs:
    @pytest.mark.parametrize("argv", [
        ["delete", "7", "--confirmed"],
        ["output", "--body", "hi"],
    ])
    def test_refused_with_an_account(self, store, channel, imap, capsys, argv):
        code, out = run(capsys, *argv, "--account", "work")
        assert code == 1
        assert out["reason"] == "not_supported_for_account"
        assert imap["calls"] == []


# ---------------------------------------------------------------------------
# Errors carry no server text
# ---------------------------------------------------------------------------


class TestErrors:
    def test_a_missing_folder_is_named(self, store, channel, imap, capsys):
        from imap_tools.errors import MailboxFolderSelectError
        imap["mailbox"].folder.set.side_effect = MailboxFolderSelectError(
            ("NO", [b"Mailbox doesn't exist: Archive-server-detail"]), "OK",
        )
        code, out = run(capsys, "list", "--account", "work", "--folder", "Archive")
        assert code == 1
        assert out["reason"] == "folder_not_found"
        assert "Archive" in out["error"]
        assert "server-detail" not in json.dumps(out)

    def test_a_failed_sign_in_is_classified(self, store, channel, imap, capsys):
        from imap_tools.errors import MailboxLoginError
        imap["mailbox"].login.side_effect = MailboxLoginError(
            ("NO", [b"login failed for alice@work.example with " + WORK_SECRET.encode()]), "OK",
        )
        code, out = run(capsys, "list", "--account", "work")
        assert code == 1
        assert out["reason"] == "auth_failed"
        assert "Settings > Email" in out["error"]
        assert out["account"] == "work"
        assert "alice@work.example" not in json.dumps(out)
        _secrets_absent(json.dumps(out))

    def test_a_non_ascii_imap_password_is_not_quoted(self, store, channel, imap, capsys):
        with db.get_db(store["path"]) as conn:
            accounts.set_password(conn, "alice", store["work"], "imap", "pässwort-5e1f")
            conn.commit()
        # What imaplib does with a LOGIN argument: `bytes(arg, 'ascii')`.
        imap["mailbox"].login.side_effect = lambda user, password: bytes(password, "ascii")
        code, out = run(capsys, "list", "--account", "work")
        assert code == 1, out
        assert out["reason"] == "connect_failed"
        assert out["account"] == "work"
        text = json.dumps(out, ensure_ascii=False)
        assert "ä" not in text and "\\xe4" not in text and "position" not in text

    def test_a_non_ascii_smtp_password_is_not_quoted(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        with db.get_db(store["path"]) as conn:
            accounts.set_password(conn, "alice", store["home"], "smtp", "pässwort-a04c")
            accounts.update_account(conn, "alice", store["home"], smtp_same_login=False,
                                    smtp_username="alice-smtp")
            conn.commit()
        # What smtplib does before AUTH: `password.encode('ascii')`.
        smtp["server"].login.side_effect = lambda user, password: password.encode("ascii")
        code, out = run(capsys, "send", "--to", "dana@example.org", "--subject", "Hi",
                        "--body", "Yes.", "--account", "home")
        assert code == 1, out
        assert out["reason"] == "connect_failed"
        text = json.dumps(out, ensure_ascii=False)
        assert "ä" not in text and "\\xe4" not in text and "position" not in text

    def test_an_argument_error_still_names_the_argument(self, store, channel, imap, capsys):
        code, out = run(capsys, "list", "--account", "work", "--since", "2026")
        assert code == 1
        assert "--since" in out["error"]
        assert imap["calls"] == []

    def test_any_other_failure_on_an_account_is_classified(
        self, store, channel, imap, capsys,
    ):
        imap["mailbox"].fetch.side_effect = KeyError("server said: alice@work.example")
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "connect_failed"
        assert "alice@work.example" not in json.dumps(out)

    def test_a_private_address_names_the_host(self, store, channel, monkeypatch, capsys):
        from istota.mail import connect
        monkeypatch.setattr(connect.socket, "getaddrinfo", lambda *a, **k: [
            (connect.socket.AF_INET, connect.socket.SOCK_STREAM, 6, "", ("10.0.0.5", 993)),
        ])
        code, out = run(capsys, "list", "--account", "work")
        assert out["reason"] == "address_not_public"
        assert "imap.work.example" in out["error"]
        assert "10.0.0.5" not in out["error"]


# ---------------------------------------------------------------------------
# accounts and folders
# ---------------------------------------------------------------------------


class TestAccountsVerb:
    def test_lists_the_bot_box_and_the_users_accounts(self, store, bot_box, capsys):
        code, out = run(capsys, "accounts")
        assert code == 0, out
        assert out["accounts"] == [
            {"slug": "bot", "label": "Bot mailbox", "backend": "smtp",
             "permission": "read_send", "available": True},
            {"slug": "home", "label": "Home", "backend": "imap", "permission": "read_send",
             "has_smtp": True, "default_folder": "Inbox/Main", "available": True},
            {"slug": "work", "label": "Work", "backend": "imap", "permission": "read",
             "has_smtp": False, "default_folder": "INBOX", "available": True},
        ]
        text = json.dumps(out)
        for private in ("imap.work.example", "alice@work.example", "smtp.home.example",
                        "alice@home.example", "private", "imap.bob.example"):
            assert private not in text
        _secrets_absent(text)

    def test_no_bot_row_without_the_bot_box(self, store, capsys):
        code, out = run(capsys, "accounts")
        assert [a["slug"] for a in out["accounts"]] == ["home", "work"]

    def test_sending_off_lists_every_account_as_read(self, store, capsys):
        store["config"].mail_accounts = MailAccountsConfig(allow_send=False)
        code, out = run(capsys, "accounts")
        assert {a["permission"] for a in out["accounts"]} == {"read"}

    def test_unavailable_accounts_say_why(self, store, capsys):
        with db.get_db(store["path"]) as conn:
            accounts.update_account(conn, "alice", store["work"], enabled=False)
            accounts.clear_password(conn, "alice", store["home"], "imap")
            conn.commit()
        code, out = run(capsys, "accounts")
        by_slug = {a["slug"]: a for a in out["accounts"]}
        assert by_slug["work"]["available"] is False
        assert by_slug["work"]["reason"] == "account_disabled"
        assert by_slug["home"]["reason"] == "password_missing"

    def test_the_feature_off_lists_the_bot_box_only(self, store, bot_box, capsys):
        store["config"].mail_accounts = MailAccountsConfig(enabled=False)
        code, out = run(capsys, "accounts")
        assert [a["slug"] for a in out["accounts"]] == ["bot"]


GMAIL_TOKEN = "ya29.alice-gmail-token"
GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"


@pytest.fixture
def google(store, monkeypatch):
    """Google Workspace on, and a recorder for every token the daemon mints."""
    from istota.config import GoogleWorkspaceConfig
    store["config"].google_workspace = GoogleWorkspaceConfig(
        enabled=True, client_id="id", client_secret="secret",
        scopes=[GMAIL_READONLY, GMAIL_MODIFY, DRIVE_READONLY],
    )
    minted = []

    def access_token_for(conn, cfg, user_id):
        minted.append(user_id)
        return GMAIL_TOKEN

    monkeypatch.setattr("istota.credentials.google_tokens.access_token_for", access_token_for)

    def grant(scopes, *, refused=False):
        with db.get_db(store["path"]) as conn:
            conn.execute(
                "INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, "
                "token_expiry, scopes, refused_at) VALUES (?, ?, ?, ?, ?, ?)",
                ("alice", b"x", b"x", "2099-01-01T00:00:00", json.dumps(scopes),
                 "2026-01-01 00:00:00" if refused else None),
            )
            conn.commit()

    return {"grant": grant, "minted": minted}


class TestTheGmailAccount:
    """The Google connection is an account, `gmail`, resolved live from the
    grant: no `mail_accounts` row, and its token minted over the channel."""

    def _gmail(self, out):
        return [a for a in out["accounts"] if a["slug"] == "gmail"]

    def test_listed_with_the_grants_permission(self, store, google, capsys):
        google["grant"]([GMAIL_MODIFY])
        code, out = run(capsys, "accounts")
        assert code == 0, out
        assert self._gmail(out) == [{
            "slug": "gmail", "label": "Gmail", "backend": "gmail_api",
            "permission": "read_send", "available": True,
        }]
        assert google["minted"] == []

    def test_a_readonly_grant_lists_read(self, store, google, capsys):
        google["grant"]([GMAIL_READONLY])
        [entry] = self._gmail(run(capsys, "accounts")[1])
        assert entry["permission"] == "read"

    def test_a_refused_grant_asks_to_reconnect(self, store, google, capsys):
        google["grant"]([GMAIL_READONLY], refused=True)
        [entry] = self._gmail(run(capsys, "accounts")[1])
        assert entry["available"] is False
        assert entry["reason"] == "reconnect_needed"

    def test_not_listed_without_a_gmail_grant(self, store, google, capsys):
        assert self._gmail(run(capsys, "accounts")[1]) == []
        google["grant"]([DRIVE_READONLY])
        assert self._gmail(run(capsys, "accounts")[1]) == []

    def test_not_listed_with_google_off(self, store, google, capsys):
        google["grant"]([GMAIL_MODIFY])
        store["config"].google_workspace.enabled = False
        assert self._gmail(run(capsys, "accounts")[1]) == []

    def test_listed_with_connected_accounts_off(self, store, google, capsys):
        # The Google scope ceiling is the operator's control here, not
        # `[mail_accounts]`.
        google["grant"]([GMAIL_MODIFY])
        store["config"].mail_accounts = MailAccountsConfig(enabled=False, allow_send=False)
        [entry] = self._gmail(run(capsys, "accounts")[1])
        assert entry["permission"] == "read_send"

    def test_resolves_with_a_token_from_the_channel(self, store, google, channel):
        google["grant"]([GMAIL_READONLY])
        account = email_skill.resolve_account("gmail", purpose="read")
        assert account.backend == "gmail_api"
        assert account.gmail_token == GMAIL_TOKEN
        assert account.permission == "read"
        assert account.is_bot is False and account.account_id is None
        assert GMAIL_TOKEN not in repr(account)
        assert google["minted"] == ["alice"]

    def test_the_other_backends_are_named(self, store, bot_box, channel):
        assert email_skill.resolve_account(None, purpose="read").backend == "smtp"
        assert email_skill.resolve_account("work", purpose="read").backend == "imap"

    def test_resolves_with_connected_accounts_off(self, store, google, channel):
        google["grant"]([GMAIL_MODIFY])
        store["config"].mail_accounts = MailAccountsConfig(enabled=False)
        assert email_skill.resolve_account("gmail", purpose="send").permission == "read_send"

    @pytest.mark.parametrize("purpose, changes", [("send", False), ("read", True)])
    def test_a_readonly_grant_refuses_a_change_before_the_channel(
        self, store, google, channel, purpose, changes,
    ):
        google["grant"]([GMAIL_READONLY])
        with pytest.raises(email_skill.AccountError) as raised:
            email_skill.resolve_account("gmail", purpose=purpose, changes=changes)
        assert raised.value.reason == "gmail_read_only"
        assert raised.value.account == "gmail"
        assert google["minted"] == []

    def test_no_grant_is_not_connected(self, store, google, channel):
        with pytest.raises(email_skill.AccountError) as raised:
            email_skill.resolve_account("gmail", purpose="read")
        assert raised.value.reason == "gmail_not_connected"
        assert "Settings > Connections" in str(raised.value)
        assert google["minted"] == []

    def test_a_refused_grant_needs_a_reconnect(self, store, google, channel):
        google["grant"]([GMAIL_READONLY], refused=True)
        with pytest.raises(email_skill.AccountError) as raised:
            email_skill.resolve_account("gmail", purpose="read")
        assert raised.value.reason == "reconnect_needed"

    def test_the_channels_refusal_is_the_answer(self, store, google, channel):
        # A limited job with no `skill:google_workspace` grant.
        from istota.sandbox.host_paths import WITHHELD_SCOPES_VAR
        google["grant"]([GMAIL_MODIFY])
        channel.base_env = {WITHHELD_SCOPES_VAR: "google_workspace"}
        with pytest.raises(email_skill.AccountError) as raised:
            email_skill.resolve_account("gmail", purpose="read")
        assert raised.value.reason == "gmail_not_granted_to_task"
        assert google["minted"] == []

    def test_no_channel_is_unavailable(self, store, google):
        google["grant"]([GMAIL_READONLY])
        with pytest.raises(email_skill.AccountError) as raised:
            email_skill.resolve_account("gmail", purpose="read")
        assert raised.value.reason == "account_channel_unavailable"

    def test_a_verb_with_no_gmail_arm_refuses_without_reaching_imap(
        self, store, google, channel, imap, capsys,
    ):
        google["grant"]([GMAIL_MODIFY])
        code, out = run(capsys, "from-senders", "--senders", "dana@example.org",
                        "--account", "gmail")
        assert code == 1
        assert out["reason"] == "not_supported_for_account"
        assert out["account"] == "gmail"
        assert imap["calls"] == []
        assert GMAIL_TOKEN not in json.dumps(out)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


ATTACHMENT_ID = "ANGjdJ8-q3_report"
PDF = b"%PDF-1.7 q3"


def _gmail_message(
    mid="18c0ffee01", *, thread="18c0beef01", subject="Quarterly numbers",
    sender="Dana Example <dana@example.org>", labels=("INBOX", "UNREAD"),
):
    """A Gmail `format=full` answer: a text part and one PDF fetched by id."""
    return {
        "id": mid, "threadId": thread, "labelIds": list(labels),
        "snippet": "see &amp; attached", "internalDate": "1780000000000",
        "payload": {
            "mimeType": "multipart/mixed", "filename": "",
            "headers": [
                {"name": "Subject", "value": subject},
                {"name": "From", "value": sender},
                {"name": "To", "value": "Alice <alice@gmail.example>"},
                {"name": "Cc", "value": "erin@example.net"},
                {"name": "Date", "value": "Mon, 01 Jun 2026 00:00:00 +0000"},
                {"name": "Message-ID", "value": f"<{mid}@mail.example.org>"},
            ],
            "parts": [
                {"mimeType": "text/plain", "filename": "",
                 "body": {"size": 12, "data": _b64(b"see attached")}},
                {"mimeType": "application/pdf", "filename": "q3.pdf",
                 "body": {"size": len(PDF), "attachmentId": ATTACHMENT_ID}},
            ],
        },
    }


SENT_ID = "18c0sent01"
SENT_MESSAGE_ID = "<CAGsent01@mail.gmail.com>"


def _uploaded(request: httpx.Request):
    """A Gmail send's JSON metadata and the RFC 822 message it uploaded."""
    import email as email_lib
    boundary = request.headers["content-type"].split("boundary=", 1)[1].encode()
    meta, rfc822 = request.content.split(b"--" + boundary)[1:3]
    return (json.loads(meta.partition(b"\r\n\r\n")[2]),
            email_lib.message_from_bytes(rfc822.partition(b"\r\n\r\n")[2]))


@pytest.fixture
def gmail(google, monkeypatch):
    """Gmail on an `httpx.MockTransport`: every request recorded, answered by path."""
    from istota.mail import gmail_api
    google["grant"]([GMAIL_MODIFY])
    messages = {m["id"]: m for m in (
        _gmail_message(),
        _gmail_message("18c0ffee02", subject="Re: Quarterly numbers",
                       sender="alice@gmail.example", labels=("SENT",)),
    )}
    labels = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "SENT", "name": "SENT", "type": "system"},
        {"id": "Label_12", "name": "Clients/Acme", "type": "user"},
    ]
    calls: list[httpx.Request] = []
    raws: dict[str, bytes] = {}
    state = {"status": None}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if state["status"]:
            return httpx.Response(state["status"], text="quota for alice@gmail.example: secret detail")
        if request.url.path == "/upload/gmail/v1/users/me/messages/send":
            # Stored as Gmail stores a sent message, under an id and a
            # Message-ID of its own, so the read-back has something to find.
            meta, _ = _uploaded(request)
            thread = meta.get("threadId") or "18c0new001"
            messages[SENT_ID] = {
                "id": SENT_ID, "threadId": thread, "labelIds": ["SENT"],
                "payload": {"headers": [{"name": "Message-ID", "value": SENT_MESSAGE_ID}]},
            }
            return httpx.Response(200, json={"id": SENT_ID, "threadId": thread})
        path = request.url.path.removeprefix("/gmail/v1/users/me/")
        if path == "profile":
            return httpx.Response(200, json={"emailAddress": "alice@gmail.example"})
        parts = path.split("/")
        if path == "messages":
            return httpx.Response(200, json={"messages": [
                {"id": mid, "threadId": m["threadId"]} for mid, m in messages.items()
            ]})
        if path == "labels":
            return httpx.Response(200, json={"labels": labels})
        if parts[0] == "threads":
            return httpx.Response(200, json={"id": parts[1], "messages": [
                m for m in messages.values() if m["threadId"] == parts[1]
            ]})
        if parts[0] == "messages" and parts[1] not in messages:
            return httpx.Response(404, json={"error": {"message": "Requested entity was not found."}})
        if parts[0] == "messages" and len(parts) == 2:
            if request.url.params.get("format") == "raw":
                if parts[1] not in raws:
                    return httpx.Response(404)
                stored = {k: v for k, v in messages[parts[1]].items() if k != "payload"}
                return httpx.Response(200, json={**stored, "raw": _b64(raws[parts[1]])})
            return httpx.Response(200, json=messages[parts[1]])
        if parts[0] == "messages" and parts[2] == "attachments":
            return httpx.Response(200, json={"size": len(PDF), "data": _b64(PDF)})
        if parts[0] == "messages" and parts[2] in ("modify", "trash"):
            return httpx.Response(200, json={"id": parts[1]})
        return httpx.Response(500)

    monkeypatch.setattr(
        gmail_api, "new_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return {"calls": calls, "state": state, "messages": messages, "raws": raws, **google}


def _paths(calls) -> list[str]:
    return [f"{c.method} {c.url.path.removeprefix('/gmail/v1/users/me/')}" for c in calls]


class TestGmailReads:
    """Each read verb on `--account gmail`, through the real channel and a fake
    Gmail: the IMAP arm's envelope, no IMAP connection, no token in the output."""

    def _run(self, capsys, gmail, *argv):
        code, out = run(capsys, *argv, "--account", "gmail")
        assert GMAIL_TOKEN not in json.dumps(out)
        for request in gmail["calls"]:
            assert request.headers["authorization"] == f"Bearer {GMAIL_TOKEN}"
        return code, out

    def test_list_reads_the_inbox_label(self, store, channel, gmail, imap, capsys):
        code, out = self._run(capsys, gmail, "list", "--limit", "5")
        assert code == 0, out
        listing, first_get = gmail["calls"][0], gmail["calls"][1]
        assert listing.url.params.get_list("labelIds") == ["INBOX"]
        assert listing.url.params["maxResults"] == "5"
        assert first_get.url.params["format"] == "full"
        assert "payload(headers," in first_get.url.params["fields"]
        assert out["account"] == "gmail" and out["folder"] == "INBOX"
        assert "scope" not in out
        first = out["emails"][0]
        assert first["id"] == "18c0ffee01"
        assert first["from"] == "dana@example.org"
        assert first["subject"] == "Quarterly numbers"
        assert first["is_read"] is False and first["has_attachments"] is True
        assert "see & attached" in first["snippet"]
        assert "UNTRUSTED EMAIL CONTENT" in first["snippet"]
        assert out["emails"][1]["is_read"] is True
        assert imap["calls"] == []

    def test_list_filters_become_a_gmail_query(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "list", "--since", "2026-06-01",
                              "--from", 'dana"@example.org', "--unread")
        assert code == 0, out
        q = gmail["calls"][0].url.params["q"]
        assert q == 'after:2026/06/01 from:"dana@example.org" is:unread'

    def test_list_takes_a_label_name_as_its_folder(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "list", "--folder", "Clients/Acme")
        assert code == 0, out
        assert _paths(gmail["calls"])[:2] == ["GET labels", "GET messages"]
        assert gmail["calls"][1].url.params.get_list("labelIds") == ["Label_12"]
        assert out["folder"] == "Clients/Acme"

    def test_an_unknown_label_is_named(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "list", "--folder", "Nope")
        assert code == 1
        assert out["reason"] == "folder_not_found" and out["account"] == "gmail"
        assert _paths(gmail["calls"]) == ["GET labels"]

    def test_scope_is_refused(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "list", "--scope", "mine")
        assert out["reason"] == "scope_not_applicable"
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_read_returns_the_imap_envelope_with_the_thread(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "read", "18c0ffee01")
        assert code == 0, out
        email = out["email"]
        assert email["id"] == "18c0ffee01" and email["thread_id"] == "18c0beef01"
        assert email["labels"] == ["INBOX", "UNREAD"]
        assert email["from"] == "dana@example.org"
        assert email["to"] == ["alice@gmail.example"] and email["cc"] == ["erin@example.net"]
        assert email["message_id"] == "<18c0ffee01@mail.example.org>"
        assert email["attachments"] == [
            {"filename": "q3.pdf", "size": len(PDF), "content_type": "application/pdf"},
        ]
        assert "see attached" in email["body"]
        assert "UNTRUSTED EMAIL CONTENT" in email["body"]
        assert _paths(gmail["calls"]) == ["GET messages/18c0ffee01"]

    def test_a_missing_message_is_not_found(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "read", "18c0dead")
        assert out == {"status": "not_found", "id": "18c0dead", "account": "gmail"}

    def test_an_id_that_is_not_gmails_sends_nothing(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "read", "../labels")
        assert out["status"] == "not_found"
        assert gmail["calls"] == []

    def test_search_passes_the_gmail_query_over_the_whole_mailbox(
        self, store, channel, gmail, capsys,
    ):
        code, out = self._run(capsys, gmail, "search", "from:dana has:attachment")
        assert code == 0, out
        listing = gmail["calls"][0]
        assert listing.url.params["q"] == "from:dana has:attachment"
        assert listing.url.params.get_list("labelIds") == []
        assert out["folder"] is None and out["count"] == 2

    def test_search_with_a_folder_names_the_label(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "search", "older_than:1y", "--folder", "INBOX")
        assert code == 0, out
        assert gmail["calls"][0].url.params.get_list("labelIds") == ["INBOX"]

    def test_thread_is_the_thread_gmail_groups(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "thread", "18c0ffee02")
        assert code == 0, out
        assert _paths(gmail["calls"]) == ["GET messages/18c0ffee02", "GET threads/18c0beef01"]
        assert gmail["calls"][0].url.params["format"] == "minimal"
        assert [m["id"] for m in out["messages"]] == ["18c0ffee01", "18c0ffee02"]
        assert out["count"] == 2

    def test_attachments_are_fetched_by_id_and_saved(
        self, store, channel, gmail, capsys, tmp_path, monkeypatch,
    ):
        dest = tmp_path / "work" / "attachments"
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        code, out = self._run(capsys, gmail, "attachments", "18c0ffee01", "--dest", str(dest))
        assert code == 0, out
        assert (dest / "q3.pdf").read_bytes() == PDF
        assert out["count"] == 1 and out["declared"] == 1 and out["skipped"] == []
        assert _paths(gmail["calls"]) == [
            "GET messages/18c0ffee01", f"GET messages/18c0ffee01/attachments/{ATTACHMENT_ID}",
        ]

    def test_attachments_past_the_cap_are_not_fetched(
        self, store, channel, gmail, capsys, tmp_path, monkeypatch,
    ):
        store["config"].scheduler.email_max_attachments = 1
        message = gmail["messages"]["18c0ffee01"]
        message["payload"]["parts"].append(dict(message["payload"]["parts"][1], filename="q4.pdf"))
        dest = tmp_path / "work" / "attachments"
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        code, out = self._run(capsys, gmail, "attachments", "18c0ffee01", "--dest", str(dest))
        assert code == 0, out
        assert out["count"] == 1 and out["skipped"] == ["q4.pdf"]
        assert [p for p in _paths(gmail["calls"]) if "attachments" in p] == [
            f"GET messages/18c0ffee01/attachments/{ATTACHMENT_ID}",
        ]

    def test_folders_are_the_label_names(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "folders")
        assert code == 0, out
        assert out == {"status": "ok", "account": "gmail",
                       "folders": ["INBOX", "SENT", "Clients/Acme"]}

    @pytest.mark.parametrize("action, add, remove", [
        ("read", [], ["UNREAD"]), ("unread", ["UNREAD"], []), ("flagged", ["STARRED"], []),
    ])
    def test_mark_changes_labels(self, store, channel, gmail, capsys, action, add, remove):
        code, out = self._run(capsys, gmail, "mark", "18c0ffee01", action, "--confirmed")
        assert code == 0, out
        [request] = gmail["calls"]
        assert _paths([request]) == ["POST messages/18c0ffee01/modify"]
        assert json.loads(request.content) == {"addLabelIds": add, "removeLabelIds": remove}
        assert out == {"status": "ok", "id": "18c0ffee01", "action": action, "account": "gmail"}

    def test_mark_needs_confirmation_first(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "mark", "18c0ffee01", "read")
        assert out["needs_confirmation"] is True
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_mark_checks_the_id_against_gmails_shape_not_a_uid(
        self, store, channel, gmail, capsys,
    ):
        code, out = self._run(capsys, gmail, "mark", "18c0/ffee", "read", "--confirmed")
        assert code == 1 and out["status"] == "error"
        assert gmail["calls"] == [] and gmail["minted"] == []

    @pytest.mark.parametrize("argv", [
        ["mark", "18c0ffee01", "read", "--confirmed"],
        ["delete", "18c0ffee01", "--confirmed"],
    ])
    def test_a_change_on_a_readonly_grant_is_refused(self, store, channel, gmail, capsys, argv):
        with db.get_db(store["path"]) as conn:
            conn.execute("DELETE FROM google_oauth_tokens")
            conn.commit()
        gmail["grant"]([GMAIL_READONLY])
        code, out = self._run(capsys, gmail, *argv)
        assert out["reason"] == "gmail_read_only"
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_delete_moves_the_message_to_the_trash(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "delete", "18c0ffee01", "--confirmed")
        assert code == 0, out
        assert _paths(gmail["calls"]) == ["POST messages/18c0ffee01/trash"]
        assert out == {"status": "ok", "id": "18c0ffee01", "trashed": True, "account": "gmail"}

    def test_delete_needs_confirmation_first(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "delete", "18c0ffee01")
        assert out["needs_confirmation"] is True
        assert gmail["calls"] == []

    @pytest.mark.parametrize("argv", [
        ["from-senders", "--senders", "dana@example.org"],
        ["newsletters", "--sources", "example.org"],
    ])
    def test_sender_batches_point_at_search(self, store, channel, gmail, capsys, argv):
        code, out = self._run(capsys, gmail, *argv)
        assert code == 1
        assert out["reason"] == "not_supported_for_account"
        assert "search --account gmail" in out["error"] and "from:" in out["error"]
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_output_is_refused(self, store, channel, gmail, capsys):
        code, out = self._run(capsys, gmail, "output", "--body", "hi")
        assert code == 1
        assert out["reason"] == "not_supported_for_account"
        assert gmail["calls"] == [] and gmail["minted"] == []


class TestGmailSends:
    """`send`, `reply`, `reply-all` and `forward` on `--account gmail`: through
    the seam's Gmail backend, on the original's thread, with Gmail's own
    Message-ID read back, and held like any other send."""

    def _run(self, capsys, gmail, *argv):
        code, out = run(capsys, *argv, "--account", "gmail")
        assert GMAIL_TOKEN not in json.dumps(out)
        return code, out

    def _upload(self, gmail):
        [upload] = [c for c in gmail["calls"] if c.url.path.startswith("/upload/")]
        return _uploaded(upload)

    def test_send_goes_out_through_gmail(self, store, channel, gmail, smtp, task_env, capsys):
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "send", "--to", "dana@example.org",
                              "--subject", "Lunch", "--body", "Tuesday works.",
                              "--bcc", "lee@example.org")
        assert code == 0, out
        meta, message = self._upload(gmail)
        assert meta == {}
        assert message["From"] == "alice@gmail.example"
        assert message["To"] == "dana@example.org"
        assert message["Bcc"] == "lee@example.org"
        assert out["status"] == "ok" and out["account"] == "gmail"
        assert out["message_id"] == SENT_MESSAGE_ID
        assert out["thread_id"] == "18c0new001"
        assert out["sent_copy"] == "saved"
        assert smtp["calls"] == []
        # Nothing polls Gmail for the reply, so no sent-emails file.
        assert list(task_env.iterdir()) == []

    def test_reply_is_on_the_originals_thread(self, store, channel, gmail, smtp, task_env, capsys):
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "reply", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        meta, message = self._upload(gmail)
        assert meta == {"threadId": "18c0beef01"}
        assert message["To"] == "dana@example.org"
        assert message["Subject"] == "Re: Quarterly numbers"
        assert message["In-Reply-To"] == "<18c0ffee01@mail.example.org>"
        assert out["in_reply_to"] == "<18c0ffee01@mail.example.org>"
        assert out["thread_id"] == "18c0beef01"

    def test_reply_all_leaves_out_the_accounts_own_address(
        self, store, channel, gmail, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "reply-all", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        # To was alice@gmail.example and Cc erin@example.net.
        assert out["cc"] == ["erin@example.net"]
        _, message = self._upload(gmail)
        assert message["Cc"] == "erin@example.net"
        assert message["From"] == "alice@gmail.example"

    @pytest.mark.parametrize("limited", [False, True])
    def test_reply_all_leaves_out_the_bots_address(
        self, store, channel, gmail, smtp, task_env, capsys, monkeypatch, limited,
    ):
        """As on the bot box: the bot is never mailed a copy of the user's own
        reply. On a limited task that copy would refuse the whole reply."""
        from istota.lib.egress_log import EGRESS_LIMITED_VAR

        headers = gmail["messages"]["18c0ffee01"]["payload"]["headers"]
        for header in headers:
            if header["name"] == "Cc":
                header["value"] = "erin@example.net, Istota <bot+alice@bot.example>"
        if limited:
            monkeypatch.setenv(EGRESS_LIMITED_VAR, "1")
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "reply-all", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        if limited:
            assert out["status"] == "held", out
            [draft] = _drafts(store)
            assert json.loads(draft["cc_addrs"]) == ["erin@example.net"]
        else:
            assert out["cc"] == ["erin@example.net"]
            _, message = self._upload(gmail)
            assert message["Cc"] == "erin@example.net"

    def test_a_reply_under_outside_threads_reads_no_bot_box_grant(
        self, store, channel, gmail, smtp, task_env, capsys,
    ):
        """A Gmail reply reads grants on its Gmail thread only, never on a
        bot-box thread room bound to the same Message-ID."""
        from istota.config import UserConfig
        from istota.mail import thread_grants
        from istota.transport.email import threads

        _policy(store, "outside_threads")
        store["config"].users["alice"] = UserConfig(email_addresses=["alice@gmail.example"])
        with db.get_db(store["path"]) as conn:
            room = threads.register_sent_thread(
                conn, store["config"], user_id="alice",
                message_id="<18c0ffee01@mail.example.org>", to=["dana@example.org"],
                subject="Quarterly numbers",
            )
            assert room is not None
            thread_grants.grant(conn, user_id="alice", thread_key=room.token,
                                address="dana@example.org", source="draft_release",
                                task_id=None)
        code, out = self._run(capsys, gmail, "reply", "18c0ffee01", "--body", "Yes.")
        assert code == 0, out
        assert out["status"] == "held"
        assert [c for c in gmail["calls"] if c.url.path.startswith("/upload/")] == []

    def test_a_held_send_is_a_gmail_draft(self, store, channel, gmail, smtp, task_env, capsys):
        _policy(store, "all")
        code, out = self._run(capsys, gmail, "send", "--to", "dana@example.org",
                              "--subject", "Lunch", "--body", "Tuesday works.")
        assert code == 0, out
        assert out["status"] == "held"
        [draft] = _drafts(store)
        assert draft["account_backend"] == "gmail_api" and draft["account_id"] is None
        assert [c for c in gmail["calls"] if c.url.path.startswith("/upload/")] == []

    @pytest.mark.parametrize("argv", [
        ["send", "--to", "dana@example.org", "--subject", "Hi", "--body", "Yes."],
        ["reply", "18c0ffee01", "--body", "Yes."],
        ["forward", "18c0ffee01", "--to", "lee@example.org"],
    ])
    def test_a_readonly_grant_refuses_before_any_request(
        self, store, channel, gmail, smtp, capsys, argv,
    ):
        with db.get_db(store["path"]) as conn:
            conn.execute("DELETE FROM google_oauth_tokens")
            conn.commit()
        gmail["grant"]([GMAIL_READONLY])
        code, out = self._run(capsys, gmail, *argv)
        assert code == 1 and out["reason"] == "gmail_read_only"
        assert gmail["calls"] == [] and gmail["minted"] == []

    def test_a_refused_upload_is_a_reason(self, store, channel, gmail, smtp, task_env, capsys):
        _policy(store, "off")
        gmail["state"]["status"] = 413
        code, out = self._run(capsys, gmail, "send", "--to", "dana@example.org",
                              "--subject", "Lunch", "--body", "Tuesday works.")
        assert code == 1
        assert out["reason"] == "message_too_large" and out["account"] == "gmail"
        assert "secret detail" not in json.dumps(out)

    def test_forward_is_filed_with_the_original(self, store, channel, gmail, smtp, task_env, capsys):
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "forward", "18c0ffee01", "--to", "lee@example.org",
                              "--body", "FYI, see below.")
        assert code == 0, out
        meta, message = self._upload(gmail)
        assert meta == {"threadId": "18c0beef01"}
        assert message["Subject"] == "Fwd: Quarterly numbers"
        assert message["To"] == "lee@example.org"
        assert message["In-Reply-To"] is None and message["References"] is None
        body = message.get_payload(decode=True).decode().replace("\r\n", "\n")
        assert body.startswith("FYI, see below.\n\n---------- Forwarded message ---------\n")
        assert "From: Dana Example <dana@example.org>\n" in body
        assert "Subject: Quarterly numbers\n" in body
        assert "To: alice@gmail.example\n" in body
        assert body.rstrip().endswith("see attached")
        assert out["status"] == "ok" and out["subject"] == "Fwd: Quarterly numbers"
        assert out["forwarded"] == "18c0ffee01"

    @pytest.mark.asyncio
    async def test_held_mail_is_released_from_drafts_through_gmail(
        self, store, channel, gmail, smtp, task_env, capsys,
    ):
        """The whole path: held on the turn, `!drafts send` from Talk, out
        through Gmail with a freshly minted token, and the Message-ID Gmail
        stored is what the draft records."""
        from istota.commands import CommandContext, cmd_drafts
        from istota.mail import drafts

        _policy(store, "all")
        code, out = self._run(capsys, gmail, "reply", "18c0ffee01", "--body", "Yes.")
        assert out["status"] == "held"
        draft_id = out["draft_id"]
        minted_on_the_turn = list(gmail["minted"])
        gmail["calls"].clear()

        with db.get_db(store["path"]) as conn:
            listing = await cmd_drafts(CommandContext(
                config=store["config"], conn=conn, user_id="alice",
                conversation_token="room-1", args="", surface="talk",
            ))
            assert "(from your Gmail account)" in listing
            conn.commit()
            text = await cmd_drafts(CommandContext(
                config=store["config"], conn=conn, user_id="alice",
                conversation_token="room-1", args=f"send {draft_id}", surface="talk",
            ))
        assert text.startswith(f"Sent #{draft_id}"), text
        assert gmail["minted"] == minted_on_the_turn + ["alice"]
        meta, message = self._upload(gmail)
        # Filed in the original's thread, as a direct reply would be.
        assert meta == {"threadId": "18c0beef01"}
        assert message["In-Reply-To"] == "<18c0ffee01@mail.example.org>"
        assert message["From"] == "alice@gmail.example"
        assert smtp["calls"] == []
        with db.get_db(store["path"]) as conn:
            draft = drafts.get(conn, draft_id)
        assert draft.status == "sent" and draft.sent_message_id == SENT_MESSAGE_ID

    @pytest.fixture
    def report(self, store, tmp_path, monkeypatch):
        """A binary file in alice's workspace, the one root `--attach` and release admit."""
        mount = tmp_path / "mount"
        workspace = mount / "Users" / "alice"
        workspace.mkdir(parents=True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_PATH", str(mount))
        store["config"].workspace_path = mount
        path = workspace / "q3-report.pdf"
        path.write_bytes(REPORT_BYTES)
        return path

    def _assert_carries_the_report(self, message, body):
        assert message.get_content_type() == "multipart/mixed"
        text, attachment = message.get_payload()
        assert text.get_payload(decode=True).decode().strip() == body
        assert attachment.get_filename() == "q3-report.pdf"
        assert attachment.get_content_type() == "application/pdf"
        assert attachment.get_payload(decode=True) == REPORT_BYTES

    def test_send_with_an_attachment_goes_out_through_gmail(
        self, store, channel, gmail, smtp, task_env, report, capsys,
    ):
        _policy(store, "off")
        code, out = self._run(capsys, gmail, "send", "--to", "dana@example.org",
                              "--subject", "Numbers", "--body", "Attached.",
                              "--attach", str(report))
        assert code == 0, out
        assert out["status"] == "ok" and out["message_id"] == SENT_MESSAGE_ID
        _, message = self._upload(gmail)
        self._assert_carries_the_report(message, "Attached.")
        assert smtp["calls"] == []

    @pytest.mark.asyncio
    async def test_a_held_reply_with_an_attachment_is_released_through_gmail(
        self, store, channel, gmail, smtp, task_env, report, capsys,
    ):
        from istota.commands import CommandContext, cmd_drafts
        from istota.mail import drafts

        _policy(store, "all")
        code, out = self._run(capsys, gmail, "reply", "18c0ffee01", "--body", "Attached.",
                              "--attach", str(report))
        assert out["status"] == "held", out
        draft_id = out["draft_id"]
        [row] = _drafts(store)
        assert row["gmail_thread_id"] == "18c0beef01"
        assert json.loads(row["attachments"]) == [str(report.resolve())]
        assert [c for c in gmail["calls"] if c.url.path.startswith("/upload/")] == []

        with db.get_db(store["path"]) as conn:
            text = await cmd_drafts(CommandContext(
                config=store["config"], conn=conn, user_id="alice",
                conversation_token="room-1", args=f"send {draft_id}", surface="talk",
            ))
        assert text.startswith(f"Sent #{draft_id}"), text
        meta, message = self._upload(gmail)
        assert meta == {"threadId": "18c0beef01"}
        assert message["In-Reply-To"] == "<18c0ffee01@mail.example.org>"
        self._assert_carries_the_report(message, "Attached.")
        assert smtp["calls"] == []
        with db.get_db(store["path"]) as conn:
            assert drafts.get(conn, draft_id).status == "sent"


# Every byte value, so a transfer encoding that mangles binary shows.
REPORT_BYTES = b"%PDF-1.7\n" + bytes(range(256)) * 4


class TestForward:
    """`forward` on the bot box and a connected account: a new message, held
    like any send, with the original below the user's note."""

    def test_forward_from_a_connected_account(self, store, channel, imap, smtp, task_env, capsys):
        _policy(store, "off")
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org",
                        "--cc", "erin@example.net", "--account", "home")
        assert code == 0, out
        msg, to_addrs = smtp["sent"][0]
        assert msg["From"] == "alice@home.example"
        assert msg["Subject"] == "Fwd: Quarterly numbers"
        assert to_addrs == ["lee@example.org", "erin@example.net"]
        body = msg.get_content()
        assert body.startswith("---------- Forwarded message ---------\nFrom: dana@example.org\n")
        assert "To: alice@work.example\n" in body
        assert "see attached" in body
        assert out["account"] == "home" and out["forwarded"] == "7"
        assert list(task_env.iterdir()) == []

    def test_the_prefix_is_not_doubled(self, store, channel, imap, smtp, task_env, capsys):
        _policy(store, "off")
        imap["mailbox"].fetch.return_value = [_message(subject="FWD: Quarterly numbers")]
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org", "--account", "home")
        assert out["subject"] == "FWD: Quarterly numbers"

    def test_a_forward_is_held_like_a_send(self, store, channel, imap, smtp, task_env, capsys):
        _policy(store, "untrusted")
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org", "--account", "home")
        assert code == 0, out
        assert out["status"] == "held"
        [draft] = _drafts(store)
        assert draft["account_id"] == store["home"]
        assert draft["subject"] == "Fwd: Quarterly numbers"
        assert smtp["calls"] == []

    def test_a_read_account_cannot_forward(self, store, channel, imap, smtp, capsys):
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org", "--account", "work")
        assert out["reason"] == "permission_denied"
        assert imap["calls"] == [] and smtp["calls"] == []

    def test_from_the_bot_box_it_is_recorded_for_replies(
        self, store, bot_box, imap, smtp, task_env, capsys, monkeypatch,
    ):
        _policy(store, "off")
        monkeypatch.setattr(email_skill, "_read_scoped",
                            lambda *a, **k: (email_skill._msg_to_email(_message()), None))
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org")
        assert code == 0, out
        assert smtp["calls"][0][0].smtp_host == "smtp.bot.example"
        assert [p.name for p in task_env.iterdir()] == [
            f"task_{store['task_id']}_sent_emails.json",
        ]

    def test_a_correspondents_turn_cannot_forward(self, store, channel, imap, smtp, capsys,
                                                  monkeypatch):
        from istota.skills.email import TURN_AUTHOR_VAR
        monkeypatch.setenv(TURN_AUTHOR_VAR, "correspondent")
        code, out = run(capsys, "forward", "7", "--to", "lee@example.org", "--account", "home")
        assert code == 1 and out["reason"] == "not_owner_turn"
        assert imap["calls"] == [] and smtp["calls"] == []


class TestGmailErrors:
    """`_exception_envelope`'s Gmail arm: a reason from the closed set, and
    nothing Gmail wrote in the answer."""

    @pytest.mark.parametrize("status, reason", [
        (401, "reconnect_needed"), (403, "gmail_refused"),
        (413, "message_too_large"), (500, "gmail_unavailable"), (503, "gmail_unavailable"),
    ])
    def test_a_failed_call_is_a_reason(self, store, channel, gmail, capsys, status, reason):
        gmail["state"]["status"] = status
        code, out = run(capsys, "list", "--account", "gmail")
        assert code == 1
        assert out["reason"] == reason and out["account"] == "gmail"
        assert reason in email_skill.ACCOUNT_REASONS
        text = json.dumps(out)
        assert "secret detail" not in text and "alice@gmail.example" not in text
        assert GMAIL_TOKEN not in text

    def test_a_mark_on_a_gone_message_is_not_found(self, store, channel, gmail, capsys):
        code, out = run(capsys, "mark", "18c0dead", "read", "--confirmed", "--account", "gmail")
        assert code == 1
        assert out["reason"] == "not_found" and out["account"] == "gmail"

    def test_a_connected_account_still_refuses_delete(self, store, channel, imap, capsys):
        code, out = run(capsys, "delete", "7", "--confirmed", "--account", "work")
        assert out["reason"] == "not_supported_for_account"


class TestFoldersVerb:
    def test_lists_an_accounts_folders(self, store, channel, imap, capsys):
        imap["mailbox"].folder.list.return_value = [
            MagicMock(name="INBOX"), MagicMock(name="Archive"),
        ]
        for info, name in zip(imap["mailbox"].folder.list.return_value, ("INBOX", "Archive")):
            info.name = name
        code, out = run(capsys, "folders", "--account", "work")
        assert code == 0, out
        assert out == {"status": "ok", "account": "work", "folders": ["INBOX", "Archive"]}
        assert imap["calls"][0][0].imap_host == "imap.work.example"


# ---------------------------------------------------------------------------
# Sending from an account
# ---------------------------------------------------------------------------


@pytest.fixture
def smtp(monkeypatch):
    """Every `open_smtp` call recorded, each answered by one fake server."""
    calls = []
    server = MagicMock()
    sent = []
    server.send_message.side_effect = lambda msg, to_addrs=None: sent.append((msg, to_addrs))

    def open_smtp(config, **kwargs):
        calls.append((config, kwargs))
        return server

    monkeypatch.setattr("istota.mail.connect.open_smtp", open_smtp)
    return {"calls": calls, "server": server, "sent": sent}


@pytest.fixture
def task_env(store, tmp_path, monkeypatch):
    """The env a task's skill call carries, with a deferred dir to watch."""
    deferred = tmp_path / "deferred"
    deferred.mkdir()
    monkeypatch.setenv("ISTOTA_TASK_ID", str(store["task_id"]))
    monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(deferred))
    return deferred


def _policy(store, floor):
    store["config"].email.outbound_approval_floor = floor


def _sent_rows(store):
    with db.get_db(store["path"]) as conn:
        return conn.execute("SELECT * FROM sent_emails").fetchall()


def _drafts(store):
    with db.get_db(store["path"]) as conn:
        return conn.execute("SELECT * FROM outbound_drafts").fetchall()


class TestSendingNeedsPermission:
    """Refused before any connection, and before the gate writes a draft."""

    @pytest.mark.parametrize("argv", [
        ["send", "--to", "dana@example.org", "--subject", "Hi", "--body", "Yes."],
        ["reply", "7", "--body", "Yes."],
        ["reply-all", "7", "--body", "Yes."],
        ["mark", "7", "read", "--confirmed"],
    ])
    def test_a_read_account_refuses(self, store, channel, imap, smtp, capsys, argv):
        _policy(store, "all")
        code, out = run(capsys, *argv, "--account", "work")
        assert code == 1, out
        assert out["reason"] == "permission_denied"
        assert out["account"] == "work"
        assert imap["calls"] == [] and smtp["calls"] == []
        assert _drafts(store) == []

    def test_sending_off_refuses_every_account(self, store, channel, imap, smtp, capsys):
        store["config"].mail_accounts = MailAccountsConfig(allow_send=False)
        code, out = run(capsys, "send", "--to", "dana@example.org", "--subject", "Hi",
                        "--body", "Yes.", "--account", "home")
        assert out["reason"] == "permission_denied"
        assert smtp["calls"] == []

    def test_mark_with_sending_off_refuses(self, store, channel, imap, capsys):
        store["config"].mail_accounts = MailAccountsConfig(allow_send=False)
        code, out = run(capsys, "mark", "7", "read", "--confirmed", "--account", "home")
        assert out["reason"] == "permission_denied"
        assert imap["calls"] == []


class TestDirectSend:
    def _send(self, capsys, *extra):
        return run(capsys, "send", "--to", "dana@example.org", "--subject", "Lunch",
                   "--body", "Tuesday works.", "--account", "home", *extra)

    def test_it_goes_out_through_the_accounts_smtp_with_its_from(
        self, store, bot_box, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        code, out = self._send(capsys)
        assert code == 0, out
        config, kwargs = smtp["calls"][0]
        assert config.smtp_host == "smtp.home.example"
        assert kwargs["check_public"] is True
        smtp["server"].login.assert_called_once_with("alice@home.example", HOME_SECRET)
        msg, to_addrs = smtp["sent"][0]
        assert msg["From"] == "alice@home.example"
        assert to_addrs == ["dana@example.org"]
        assert out["status"] == "ok" and out["account"] == "home"
        _secrets_absent(json.dumps(out))

    def test_from_name_is_on_the_from_line(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        with db.get_db(store["path"]) as conn:
            accounts.update_account(conn, "alice", store["home"], from_name="Alice Example")
            conn.commit()
        self._send(capsys)
        msg, _ = smtp["sent"][0]
        assert msg["From"] == "Alice Example <alice@home.example>"
        assert msg["Message-ID"].endswith("@home.example>")

    def test_no_sent_emails_file_and_no_row(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        code, out = self._send(capsys)
        assert code == 0, out
        assert list(task_env.iterdir()) == []
        assert _sent_rows(store) == []

    def test_the_bot_box_still_writes_its_sent_emails_file(
        self, store, bot_box, smtp, imap, task_env, capsys,
    ):
        # The control: the same send from the bot box does write the file.
        _policy(store, "off")
        code, out = run(capsys, "send", "--to", "dana@example.org", "--subject", "Lunch",
                        "--body", "Tuesday works.")
        assert code == 0, out
        assert [p.name for p in task_env.iterdir()] == [
            f"task_{store['task_id']}_sent_emails.json",
        ]
        assert smtp["calls"][0][0].smtp_host == "smtp.bot.example"

    def test_no_sent_folder_means_no_copy(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        code, out = self._send(capsys)
        assert out["sent_copy"] == "none"
        imap["mailbox"].append.assert_not_called()

    def test_a_sent_folder_gets_a_seen_copy(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        with db.get_db(store["path"]) as conn:
            accounts.update_account(conn, "alice", store["home"], sent_folder="Sent")
            conn.commit()
        code, out = self._send(capsys)
        assert out["sent_copy"] == "saved"
        args, kwargs = imap["mailbox"].append.call_args
        assert args[1] == "Sent"
        assert kwargs["flag_set"] == ["\\Seen"]
        assert imap["calls"][0][0].imap_host == "imap.home.example"

    def test_a_failed_copy_does_not_fail_the_send(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        with db.get_db(store["path"]) as conn:
            accounts.update_account(conn, "alice", store["home"], sent_folder="Sent")
            conn.commit()
        imap["mailbox"].append.side_effect = OSError("quota")
        code, out = self._send(capsys)
        assert code == 0, out
        assert out["status"] == "ok"
        assert out["sent_copy"] == "failed"

    def test_a_refused_sign_in_is_classified(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        import smtplib
        _policy(store, "off")
        smtp["server"].login.side_effect = smtplib.SMTPAuthenticationError(
            535, ("bad password for alice@home.example " + HOME_SECRET).encode(),
        )
        code, out = self._send(capsys)
        assert code == 1
        assert out["reason"] == "auth_failed"
        assert "alice@home.example" not in json.dumps(out)
        _secrets_absent(json.dumps(out))


class TestHeldSend:
    def test_the_draft_records_the_account(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "all")
        code, out = run(capsys, "send", "--to", "dana@example.org", "--subject", "Lunch",
                        "--body", "Tuesday works.", "--account", "home")
        assert code == 0, out
        assert out["status"] == "held"
        [draft] = _drafts(store)
        assert draft["account_id"] == store["home"]
        assert smtp["calls"] == []

    def test_a_bot_box_draft_has_no_account(
        self, store, bot_box, imap, smtp, task_env, capsys,
    ):
        _policy(store, "all")
        code, out = run(capsys, "send", "--to", "dana@example.org", "--subject", "Lunch",
                        "--body", "Tuesday works.")
        assert out["status"] == "held"
        [draft] = _drafts(store)
        assert draft["account_id"] is None


class TestReplyFromAnAccount:
    def test_reply_reads_and_sends_through_the_account(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        code, out = run(capsys, "reply", "7", "--body", "Yes.", "--account", "home")
        assert code == 0, out
        assert all(c[0].imap_host == "imap.home.example" for c in imap["calls"])
        imap["mailbox"].folder.set.assert_called_with("Inbox/Main")
        msg, _ = smtp["sent"][0]
        assert msg["From"] == "alice@home.example"
        assert msg["To"] == "dana@example.org"
        assert out["account"] == "home"
        assert list(task_env.iterdir()) == []

    def test_reply_all_leaves_out_the_accounts_own_address(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        original = _message()
        original.to = ("alice@home.example", "lee@example.org")
        imap["mailbox"].fetch.return_value = [original]
        code, out = run(capsys, "reply-all", "7", "--body", "Yes.", "--account", "home")
        assert code == 0, out
        assert out["cc"] == ["lee@example.org"]

    def test_reply_all_leaves_out_the_bots_address(
        self, store, channel, imap, smtp, task_env, capsys,
    ):
        _policy(store, "off")
        original = _message()
        original.to = ("alice@home.example", "lee@example.org")
        original.cc = ("bot@bot.example",)
        imap["mailbox"].fetch.return_value = [original]
        code, out = run(capsys, "reply-all", "7", "--body", "Yes.", "--account", "home")
        assert code == 0, out
        assert out["cc"] == ["lee@example.org"]

    def test_reply_with_a_folder(self, store, channel, imap, smtp, task_env, capsys):
        _policy(store, "off")
        code, out = run(capsys, "reply", "7", "--body", "Yes.", "--account", "home",
                        "--folder", "Archive")
        assert code == 0, out
        imap["mailbox"].folder.set.assert_called_with("Archive")

    def test_scope_with_an_account_is_refused(self, store, channel, imap, smtp, capsys):
        code, out = run(capsys, "reply", "7", "--body", "Yes.", "--account", "home",
                        "--scope", "mine")
        assert out["reason"] == "scope_not_applicable"
        assert imap["calls"] == [] and smtp["calls"] == []

    def test_a_missing_original_is_not_found(self, store, channel, imap, smtp, capsys):
        _policy(store, "off")
        imap["mailbox"].fetch.return_value = []
        code, out = run(capsys, "reply", "8", "--body", "Yes.", "--account", "home")
        assert out == {"status": "not_found", "id": "8", "account": "home"}
        assert smtp["calls"] == []


class TestMarkOnAnAccount:
    def test_mark_stores_the_flag_in_the_accounts_folder(
        self, store, channel, imap, capsys,
    ):
        imap["mailbox"].client.uid.return_value = ("OK", [b""])
        code, out = run(capsys, "mark", "7", "read", "--confirmed", "--account", "home")
        assert code == 0, out
        assert imap["calls"][0][0].imap_host == "imap.home.example"
        imap["mailbox"].folder.set.assert_called_once_with("Inbox/Main")
        imap["mailbox"].client.uid.assert_called_once_with("STORE", "7", "+FLAGS", "(\\Seen)")
        assert out["account"] == "home"

    def test_mark_with_a_folder(self, store, channel, imap, capsys):
        imap["mailbox"].client.uid.return_value = ("OK", [b""])
        code, out = run(capsys, "mark", "7", "flagged", "--confirmed", "--account", "home",
                        "--folder", "Archive")
        assert code == 0, out
        imap["mailbox"].folder.set.assert_called_once_with("Archive")
