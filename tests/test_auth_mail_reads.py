"""No reader of a mailbox hands a task a sign-in code or a password link.

Istota mails those itself, so they arrive in mailboxes its tasks can read. Each
reader is driven through its own entry point over a mail that
`send_auth_email` really composed, in the shapes a provider gives it back, next
to an ordinary mail that quotes a code and has to stay readable.
"""

from __future__ import annotations

import ast
import base64
import email as email_lib
import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from email.message import EmailMessage
from email.mime.application import MIMEApplication
from email.mime.message import MIMEMessage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import pytest
from imap_tools import MailMessage

from istota import db
from istota.mail import marks
from istota.mail.gmail_message import gmail_email
from istota.mail.send import OutboundMail
from istota.skills import email as email_skill
from istota.webui import auth_mail
from tests import test_briefings_my_email as briefing_tests
from tests.support.mail_sends import capture_sends
from tests.test_briefings_my_email import cfg, conn, fake_imap, mail_accounts  # noqa: F401 — fixtures
from tests.test_email_skill_accounts import (  # noqa: F401 — fixtures
    bot_box, channel, gmail, google, imap, run, store,
)

CODE = "042917"
LINK = "https://bot.example/istota/auth/set-password?token=synthetic-token"
AUTH_MAILS = {
    "code": auth_mail.build_sign_in_code_email("Istota", "Alice", CODE, 10),
    "reset": auth_mail.build_reset_email("Istota", "Alice", LINK, 1),
}
QUOTES_A_CODE = f"{CODE} is your Istota sign-in code"


def _auth_message(config, kind: str = "code") -> EmailMessage:
    """What `send_auth_email` puts on the wire."""
    with capture_sends() as sends:
        assert auth_mail.send_auth_email(config, "alice@work.example", *AUTH_MAILS[kind])
    message, _ = email_skill.build_message(
        sends.mail, from_addr="bot@bot.example", domain="bot.example")
    return message


def _ordinary(uid_text: str = "1", **mail) -> EmailMessage:
    message, _ = email_skill.build_message(
        OutboundMail(to=("alice@work.example",), subject=f"Re: {QUOTES_A_CODE}",
                     body=f"Why did I get '{QUOTES_A_CODE}'?", **mail),
        from_addr="dana@example.org", domain="example.org")
    return message


def _with_id(message, message_id: str):
    del message["Message-ID"]
    message["Message-ID"] = message_id
    return message


def _without_header(message):
    del message[marks.AUTH_HEADER]
    return message


def _wrapped(part) -> MIMEMultipart:
    outer = MIMEMultipart()
    outer["From"], outer["To"] = "alice@home.example", "alice@work.example"
    outer["Subject"], outer["Message-ID"] = "Fwd: see attached", "<fwd@home.example>"
    outer.attach(MIMEText("see attached"))
    outer.attach(part)
    return outer


def _as_file(message) -> MIMEApplication:
    part = MIMEApplication(message.as_bytes(), "octet-stream")
    part.add_header("Content-Disposition", "attachment", filename="mail.eml")
    return part


def _as_named_file(message, filename: str) -> MIMEApplication:
    part = MIMEApplication(message.as_bytes(), "octet-stream")
    part["Content-Disposition"] = f'attachment; filename="{filename}"'
    return part


def _answer(message) -> EmailMessage:
    answer = EmailMessage()
    answer["From"], answer["To"] = "alice@work.example", "bot@bot.example"
    answer["Subject"] = f"Re: {message['Subject']}"
    answer["Message-ID"], answer["References"] = "<answer@work.example>", message["Message-ID"]
    answer.set_content(f"> {QUOTES_A_CODE}")
    return answer


SHAPES = {
    "as sent": lambda m: m,
    "with a Message-ID a relay wrote": lambda m: _with_id(m, "<relay-1@relay.example>"),
    "with the header dropped": _without_header,
    "forwarded as an attachment": lambda m: _wrapped(MIMEMessage(_without_header(m))),
    "forwarded with a new id": lambda m: _wrapped(MIMEMessage(_with_id(m, "<r@relay.example>"))),
    "forwarded as a file": lambda m: _wrapped(_as_file(_without_header(m))),
    "answered": _answer,
}


def _fetched(uid: int, message) -> MailMessage:
    """``message`` as imap-tools hands it back."""
    raw = message.as_bytes()
    return MailMessage([(f"{uid} (UID {uid} FLAGS () BODY[] {{{len(raw)}}}".encode(), raw), b")"])


def _raw_ids() -> bytes:
    """A mail whose id headers hold a byte that is not ASCII."""
    return (b"From: x@example.org\r\nTo: alice@work.example\r\nSubject: Hello\r\n"
            b"Message-ID: <a\xe9@x>\r\nIn-Reply-To: <b\xe9@x>\r\n\r\nHello.\r\n")


def _payload(message, *, attachments: dict | None = None) -> dict:
    """``message`` as Gmail's ``format=full`` payload."""
    part = {
        "mimeType": message.get_content_type(), "filename": message.get_filename() or "",
        "headers": [{"name": k, "value": str(v)} for k, v in message.items()], "body": {},
    }
    if message.is_multipart():
        part["parts"] = [_payload(p, attachments=attachments) for p in message.get_payload()]
    elif part["filename"] and attachments is not None:
        attachments["att1"] = message.get_payload(decode=True)
        part["body"] = {"attachmentId": "att1", "size": 1}
    else:
        data = message.get_payload(decode=True) or b""
        part["body"] = {"data": base64.urlsafe_b64encode(data).decode().rstrip("="),
                        "size": len(data)}
    return part


def _gmail_json(mid: str, message, *, thread: str = "18c0beef01") -> dict:
    return {"id": mid, "threadId": thread, "labelIds": ["INBOX"], "snippet": message["Subject"],
            "internalDate": "1780000000000", "payload": _payload(message)}


def _carries_secret(out) -> bool:
    text = json.dumps(out)
    return CODE in text or LINK in text


# ---------------------------------------------------------------------------
# The sender
# ---------------------------------------------------------------------------


def test_every_auth_mail_is_marked_and_its_id_recorded_before_it_is_sent(store):  # noqa: F811
    recorded = []

    def at_send(sender, mail):
        with sqlite3.connect(store["path"]) as other:
            recorded.extend(r[0] for r in other.execute("SELECT message_id FROM auth_mail_ids"))

    with capture_sends(side_effect=at_send) as sends:
        assert auth_mail.send_auth_email(store["config"], "alice@work.example", *AUTH_MAILS["reset"])
    assert recorded == [sends.mail.message_id]
    message, _ = email_skill.build_message(
        sends.mail, from_addr="bot@bot.example", domain="bot.example")
    assert message["Message-ID"] == sends.mail.message_id
    assert message[marks.AUTH_HEADER] == "1"
    assert message["Message-ID"].endswith("@bot.example>")


def test_a_failed_record_still_sends_a_marked_mail(store, monkeypatch, caplog):  # noqa: F811
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("locked, alice@work.example")

    monkeypatch.setattr(marks, "record_auth_mail", broken)
    with capture_sends() as sends:
        assert auth_mail.send_auth_email(store["config"], "alice@work.example", *AUTH_MAILS["code"])
    assert (marks.AUTH_HEADER, "1") in sends.mail.headers
    assert "OperationalError" in caplog.text
    assert "alice@work.example" not in caplog.text and CODE not in caplog.text


def test_no_database_is_made_to_record_an_id(tmp_path, store):  # noqa: F811
    store["config"].db_path = tmp_path / "absent" / "istota.db"
    with capture_sends() as sends:
        assert auth_mail.send_auth_email(store["config"], "a@work.example", *AUTH_MAILS["code"])
    assert len(sends) == 1 and not store["config"].db_path.exists()


def test_an_id_is_kept_as_long_as_the_longest_link_lives(store):  # noqa: F811
    store["config"].web.auth_enrol_ttl_hours = 24 * 60
    with db.get_db(store["path"]) as conn_:
        for name, age in (("<old@x>", 70), ("<live@x>", 50)):
            conn_.execute("INSERT INTO auth_mail_ids VALUES (?, datetime('now', ?))",
                          (name, f"-{age} days"))
    with capture_sends():
        auth_mail.send_auth_email(store["config"], "a@work.example", *AUTH_MAILS["code"])
    with db.get_db(store["path"]) as conn_:
        kept = {r[0] for r in conn_.execute("SELECT message_id FROM auth_mail_ids")}
    assert "<live@x>" in kept and "<old@x>" not in kept and len(kept) == 2


# ---------------------------------------------------------------------------
# The question every reader asks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("kind", AUTH_MAILS)
def test_a_mail_is_recognised_in_every_shape(store, shape, kind):  # noqa: F811
    message = SHAPES[shape](_auth_message(store["config"], kind))
    fetched = _fetched(7, message)
    with db.get_db(store["path"]) as conn_:
        for read in (email_skill._msg_to_email, email_skill._msg_to_envelope,
                     email_skill._bare_envelope):
            assert marks.is_auth_mail(conn_, read(fetched)), read.__name__
        assert marks.is_auth_mail(conn_, gmail_email(_gmail_json("18c1", message)))


def test_an_ordinary_mail_that_quotes_a_code_is_not_one(store):  # noqa: F811
    _auth_message(store["config"])
    for message in (_ordinary(), _wrapped(MIMEMessage(_ordinary()))):
        with db.get_db(store["path"]) as conn_:
            assert not marks.is_auth_mail(conn_, email_skill._msg_to_email(_fetched(7, message)))
            assert not marks.is_auth_mail(
                conn_, gmail_email(_gmail_json("18c1", message)))


def test_a_refill_is_bounded():
    asked = []

    def fetch(limit):
        asked.append(limit)
        return [True] * limit

    assert email_skill._shown(fetch, 20, lambda item: item) == []
    assert asked == [20, 40, 80, 160, 220]


@pytest.mark.parametrize("filename", ["=?utf-8?B?S29kw7wuZW1s?=", "code"])
def test_a_mail_file_under_another_name_is_opened(store, filename):  # noqa: F811
    carrier = _wrapped(_as_named_file(_auth_message(store["config"]), filename))
    with db.get_db(store["config"].db_path) as conn_:
        assert marks.is_auth_mail(conn_, email_skill._msg_to_email(_fetched(1, carrier)))


def test_a_message_sent_base64_encoded_inside_another_is_opened(store):  # noqa: F811
    raw = base64.encodebytes(_without_header(_auth_message(store["config"])).as_bytes())
    outer = (b"From: a@work.example\r\nMIME-Version: 1.0\r\n"
             b"Content-Type: message/rfc822\r\nContent-Transfer-Encoding: base64\r\n\r\n" + raw)
    with db.get_db(store["path"]) as conn_:
        mail = email_skill._msg_to_email(_fetched(7, email_lib.message_from_bytes(outer)))
        assert marks.is_auth_mail(conn_, mail)


def test_a_long_reference_chain_is_asked_in_full(store):  # noqa: F811
    message = _auth_message(store["config"])
    chain = " ".join(f"<r{i}@example.org>" for i in range(1200)) + f" {message['Message-ID']}"
    mail = email_skill.Email(id="1", subject="s", sender="a@b.c", date="", body="",
                             attachments=[], references=chain)
    with db.get_db(store["path"]) as conn_:
        assert marks.is_auth_mail(conn_, mail)


# ---------------------------------------------------------------------------
# The email skill
# ---------------------------------------------------------------------------


@pytest.fixture
def mailbox(store, imap):  # noqa: F811
    """An IMAP mailbox that honours a UID criteria and the limit, newest first."""
    held: dict[int, MailMessage] = {}
    limits = []

    def fetch(criteria, *, limit=None, reverse=False, **kwargs):
        limits.append(limit)
        text = str(criteria)
        uids = sorted(held, reverse=True)
        if "UID " in text:
            wanted = text.split("UID ", 1)[1].strip(") ").split(",")
            uids = [u for u in uids if str(u) in wanted]
        return [held[u] for u in uids[:limit]]

    imap["mailbox"].fetch.side_effect = fetch
    imap["mailbox"].fetch.return_value = None
    held[7] = _fetched(7, _auth_message(store["config"]))
    held[5] = _fetched(5, _ordinary())
    held[4] = _fetched(4, _ordinary())
    return {"held": held, "limits": limits, **imap}


LISTINGS = [["list"], ["search", "ALL"], ["from-senders", "--senders", "example"],
            ["newsletters", "--sources", "example"]]
ONE_MESSAGE = [["read", "7"], ["thread", "7"], ["attachments", "7", "--dest", "/nowhere"],
               ["reply", "7", "--body", "hi"], ["reply-all", "7", "--body", "hi"],
               ["forward", "7", "--to", "x@example.org"]]


@pytest.mark.parametrize("argv", LISTINGS, ids=" ".join)
def test_a_listing_leaves_it_out(store, channel, mailbox, capsys, argv):  # noqa: F811
    code, out = run(capsys, *argv, "--account", "work")
    assert code == 0, out
    assert [e["id"] for e in out["emails"]] == ["5", "4"] and out["count"] == 2
    assert QUOTES_A_CODE in out["emails"][0]["subject"]


def test_an_odd_id_header_does_not_stop_a_listing(store, channel, mailbox, capsys):  # noqa: F811
    raw = _raw_ids()
    mailbox["held"][6] = MailMessage([(b"6 (UID 6 FLAGS () BODY[] {1}", raw), b")"])
    code, out = run(capsys, "list", "--account", "work")
    assert code == 0 and [e["id"] for e in out["emails"]] == ["6", "5", "4"], out


@pytest.mark.parametrize("argv", [a for a in LISTINGS if a[0] != "newsletters"], ids=" ".join)
def test_the_limit_counts_only_what_is_shown(store, channel, mailbox, capsys, argv):  # noqa: F811
    """Otherwise a search that matches one shows in what is missing."""
    _, out = run(capsys, *argv, "--limit", "1", "--account", "work")
    assert [e["id"] for e in out["emails"]] == ["5"]
    _, out = run(capsys, *argv, "--limit", "2", "--account", "work")
    assert [e["id"] for e in out["emails"]] == ["5", "4"]


@pytest.mark.parametrize("argv", ONE_MESSAGE, ids=" ".join)
def test_a_message_verb_refuses_it(
    store, channel, mailbox, capsys, monkeypatch, argv,  # noqa: F811
):
    monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
    monkeypatch.setattr(email_skill, "_deliver_user_mail", lambda *a, **k: pytest.fail("sent"))
    code, out = run(capsys, *argv, "--account", "home")
    assert code == 1 and out["reason"] == "sign_in_mail_withheld", out
    assert not _carries_secret(out)


def test_the_ordinary_mail_is_read(store, channel, mailbox, capsys):  # noqa: F811
    code, out = run(capsys, "read", "5", "--account", "work")
    assert code == 0 and QUOTES_A_CODE in out["email"]["body"]


def test_a_thread_leaves_it_out(store, channel, mailbox, capsys):  # noqa: F811
    auth = _auth_message(store["config"])
    root = _with_id(_ordinary(), "<root@example.org>")
    auth["In-Reply-To"] = "<root@example.org>"
    mailbox["held"].clear()
    mailbox["held"].update({8: _fetched(8, root), 9: _fetched(9, auth)})
    code, out = run(capsys, "thread", "8", "--account", "work")
    assert code == 0 and [m["id"] for m in out["messages"]] == ["8"]


@pytest.mark.parametrize("argv", [["list"], ["search", "ALL"],
                                  ["from-senders", "--senders", "example"]], ids=" ".join)
def test_the_bot_mailbox_leaves_it_out(store, bot_box, mailbox, capsys, argv):  # noqa: F811
    code, out = run(capsys, *argv)
    assert code == 0 and [e["id"] for e in out["emails"]] == ["5", "4"], out
    _, out = run(capsys, *argv, "--limit", "1")
    assert [e["id"] for e in out["emails"]] == ["5"]


def test_the_bot_mailbox_refuses_to_read_it(store, bot_box, mailbox, capsys):  # noqa: F811
    code, out = run(capsys, "read", "7")
    assert code == 1 and out["reason"] == "sign_in_mail_withheld"


@pytest.mark.parametrize("argv", [["mark", "7", "read"], ["delete", "7"]], ids=" ".join)
def test_a_verb_that_shows_no_text_still_works(
    store, bot_box, mailbox, capsys, monkeypatch, argv,  # noqa: F811
):
    monkeypatch.setattr(email_skill, "mark_email", lambda *a, **k: True)
    monkeypatch.setattr(email_skill, "delete_email", lambda *a, **k: True)
    code, out = run(capsys, *argv, "--confirmed")
    assert code == 0 and out["status"] == "ok", out


def test_nothing_is_read_when_the_check_cannot_be_made(
    store, channel, mailbox, capsys, monkeypatch,  # noqa: F811
):
    def broken(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(email_skill, "is_auth_mail", broken)
    for argv in (["list"], ["read", "5"], ["thread", "5"]):
        code, out = run(capsys, *argv, "--account", "work")
        assert code == 1 and out["reason"] == "mail_check_unavailable", out


class TestGmail:
    @pytest.fixture
    def inbox(self, store, gmail):  # noqa: F811
        gmail["messages"].clear()
        gmail["messages"].update({
            "18c7": _gmail_json("18c7", _auth_message(store["config"])),
            "18c5": _gmail_json("18c5", _ordinary()),
        })
        return gmail

    @pytest.mark.parametrize("argv", [["list"], ["search", CODE]], ids=" ".join)
    def test_a_listing_leaves_it_out(self, store, channel, inbox, capsys, argv):  # noqa: F811
        code, out = run(capsys, *argv, "--account", "gmail")
        assert code == 0 and [e["id"] for e in out["emails"]] == ["18c5"], out

    def test_a_listing_asks_for_every_parts_headers(self, store, channel, inbox, capsys):  # noqa: F811
        run(capsys, "list", "--account", "gmail")
        fields = next(c.url.params["fields"] for c in inbox["calls"] if "fields" in c.url.params)
        assert fields.count("headers") == 6

    def test_a_listing_pages_past_it(self, store, channel, inbox, capsys, monkeypatch):  # noqa: F811
        from istota.mail import gmail_api

        pages = {None: (["18c7"], "p2"), "p2": (["18c5"], "p3"), "p3": (["18c7"], None)}
        asked = []

        def list_messages(token, *, page_token=None, **kwargs):
            asked.append(page_token)
            ids, following = pages[page_token]
            return {"messages": [{"id": i} for i in ids], "nextPageToken": following}

        monkeypatch.setattr(gmail_api, "list_messages", list_messages)
        _, out = run(capsys, "list", "--limit", "1", "--account", "gmail")
        assert [e["id"] for e in out["emails"]] == ["18c5"] and asked == [None, "p2"]

    @pytest.mark.parametrize("argv", [[a[0], "18c7", *a[2:]] for a in ONE_MESSAGE], ids=" ".join)
    def test_a_message_verb_refuses_it(
        self, store, channel, inbox, capsys, monkeypatch, argv,  # noqa: F811
    ):
        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        monkeypatch.setattr(email_skill, "_deliver_user_mail", lambda *a, **k: pytest.fail("sent"))
        code, out = run(capsys, *argv, "--account", "gmail")
        assert code == 1 and out["reason"] == "sign_in_mail_withheld", out
        assert not _carries_secret(out)

    def test_a_thread_leaves_it_out(self, store, channel, inbox, capsys):  # noqa: F811
        code, out = run(capsys, "thread", "18c5", "--account", "gmail")
        assert code == 0 and [m["id"] for m in out["messages"]] == ["18c5"]

    def test_an_attached_mail_file_is_not_saved(
        self, store, channel, inbox, capsys, tmp_path, monkeypatch,  # noqa: F811
    ):
        """Gmail does not open a `.eml` file, so its marks show at the download."""
        from istota.mail import gmail_api

        monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
        attachments: dict = {}
        message = _wrapped(_as_file(_without_header(_auth_message(store["config"]))))
        inbox["messages"]["18c9"] = {
            **_gmail_json("18c9", message), "payload": _payload(message, attachments=attachments)}
        monkeypatch.setattr(gmail_api, "get_attachment", lambda token, mid, aid, **k: {
            "data": base64.urlsafe_b64encode(attachments[aid]).decode()})
        dest = tmp_path / "out" / "files"
        code, out = run(capsys, "attachments", "18c9", "--dest", str(dest), "--account", "gmail")
        assert code == 1 and out["reason"] == "sign_in_mail_withheld", out
        assert not list(dest.rglob("*.eml"))
        code, out = run(capsys, "read", "18c9", "--account", "gmail")
        assert code == 1 and out["reason"] == "sign_in_mail_withheld", out

    def test_a_listing_stops_looking_after_a_while(
        self, store, channel, inbox, capsys, monkeypatch,  # noqa: F811
    ):
        from istota.mail import gmail_api

        asked = []

        def list_messages(token, *, max_results, **kwargs):
            asked.append(max_results)
            return {"messages": [{"id": "18c7"}] * max_results, "nextPageToken": "more"}

        monkeypatch.setattr(gmail_api, "list_messages", list_messages)
        _, out = run(capsys, "list", "--limit", "5", "--account", "gmail")
        assert out["emails"] == [] and asked == [5, 50, 50, 50, 50]


# ---------------------------------------------------------------------------
# Briefings
# ---------------------------------------------------------------------------


class TestBriefings:
    NOW = briefing_tests.NOW

    def _resolve(self, cfg, conn, kind, block):  # noqa: F811
        from istota.briefings.sources import resolve_source

        ctx = replace(briefing_tests._ctx(cfg, conn), reads_bot_mail=True)
        return resolve_source(kind, block, ctx)

    def _mails(self, cfg, *, to="bot+alice@example.com"):  # noqa: F811
        cfg.email.enabled = True
        cfg.email.bot_email = "bot@example.com"
        auth, ordinary = _auth_message(cfg), _ordinary()
        for message in (auth, ordinary):
            message.replace_header("From", "noreply@relay.example")
            message.replace_header("To", to)
        return [_fetched(1, auth), _fetched(2, ordinary)]

    def test_a_connected_account(self, cfg, conn, mail_accounts, fake_imap):  # noqa: F811
        fake_imap["mailbox"].fetch.return_value = self._mails(cfg)
        conn.commit()
        got = self._resolve(cfg, conn, "my_email", {"account": f"imap:{mail_accounts['work']}"})
        assert [item["subject"] for item in got.items] == [f"Re: {QUOTES_A_CODE}"]

    def test_the_bot_mailbox(self, cfg, conn, fake_imap):  # noqa: F811
        fake_imap["mailbox"].fetch.return_value = self._mails(cfg)
        got = self._resolve(cfg, conn, "my_email", {"account": "bot"})
        assert [item["subject"] for item in got.items] == [f"Re: {QUOTES_A_CODE}"]

    def test_the_shared_pool(self, cfg, conn, fake_imap):  # noqa: F811
        fake_imap["mailbox"].fetch.return_value = self._mails(cfg, to="bot@example.com")
        got = self._resolve(cfg, conn, "email", {"mode": "shared"})
        assert [item["subject"] for item in got.items] == [f"Re: {QUOTES_A_CODE}"]

    def test_gmail(self, cfg, conn, monkeypatch):  # noqa: F811
        from istota.mail import gmail_api

        auth = _auth_message(cfg)
        messages = {"a1": auth, "a2": _ordinary()}
        received = str(int(datetime(2026, 10, 15, 11, tzinfo=timezone.utc).timestamp() * 1000))
        monkeypatch.setattr(gmail_api, "gmail_access", lambda *a: object())
        monkeypatch.setattr("istota.credentials.google_tokens.access_token_for", lambda *a: "t")
        monkeypatch.setattr(gmail_api, "list_messages", lambda *a, **k: {
            "messages": [{"id": m} for m in messages]})
        monkeypatch.setattr(gmail_api, "get_message", lambda token, mid, **k: {
            **_gmail_json(mid, messages[mid]), "internalDate": received})
        got = self._resolve(cfg, conn, "my_email", {"account": "google"})
        assert [item["subject"] for item in got.items] == [f"Re: {QUOTES_A_CODE}"]


# ---------------------------------------------------------------------------
# A reader added later
# ---------------------------------------------------------------------------

_FETCHES = {"list_emails", "read_email", "fetch_emails_full", "search_emails",
            "get_emails_from_senders", "get_newsletters", "get_message", "get_thread",
            "download_attachments", "download_held_attachments", "read_from_open_folder"}
# Each function that fetches mail, and why what it returns may reach a task.
_KNOWN = {
    # Asks `is_auth_mail` itself, or hands the mail to a function that does.
    "skills/email/__init__.py": {
        "cmd_list", "cmd_search", "cmd_from_senders", "cmd_thread", "cmd_attachments",
        "_read_one", "_gmail_list", "_gmail_message", "_gmail_source", "_gmail_thread", "_posture_thread",
        "_watch_gmail",
        "_read_scoped",  # `_read_one` asks; `mark` and `delete` show no text
        "get_emails_from_senders", "get_newsletters",  # library, with no caller in a task
    },
    "briefings/sources/email.py": {"resolve"},
    "briefings/sources/my_email.py": {
        "_resolve_bot", "_resolve_mail_account", "_window_items", "_resolve_gmail"},
    "feeds/providers/gmail.py": {"_read_message"},
    "feeds/providers/imap.py": {"_read_message"},
    # The poller moves its cursor over every mail and skips the bot's own.
    "transport/email/inbound.py": None,
    "transport/email/held_attachments.py": None,  # a mail the user approved
    "mail/aliases.py": {"reply_to"},              # asks through `without_sign_in_mail`
    "mail/watch.py": {"_gmail_seen"},             # headers; `read_full` asks
    "mail/gmail_api.py": {"message_id_header"},   # one header of a sent mail
    "cli.py": None,                               # the operator's terminal
}


def test_every_function_that_fetches_mail_is_known():
    root = Path(email_skill.__file__).parents[2]
    unknown = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text()
        if not any(name + "(" in text for name in _FETCHES):
            continue
        name = path.relative_to(root).as_posix()
        for node in ast.parse(text).body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            called = {
                getattr(c.func, "id", getattr(c.func, "attr", None))
                for c in ast.walk(node) if isinstance(c, ast.Call)
            } & _FETCHES
            known = _KNOWN.get(name, set())
            if called and known is not None and node.name not in known:
                unknown.append(f"{name}:{node.name} calls {sorted(called)}")
    assert unknown == [], (
        "a function that fetches mail must ask `mail.marks.is_auth_mail` before "
        "its answer reaches a task; then name it here")
