"""The email skill does not read a thread the bot is switched off in (#1377).

After `!<bot> off` on an email thread the poll records and answers nothing, but
the read verbs open the bot's mailbox themselves and asked only whose mail a
message is. So the host could have the bot read, from any chat, what was
written on the thread since. The rule is #1366's for Talk.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from istota import db
from istota.config import UserConfig
from istota.rooms import veto
from istota.skills import email as email_skill
from istota.skills.email import Email, EmailEnvelope
from istota.transport._types import ParticipantRef
from tests.test_room_veto import (
    ALICE_ADDR, BOB_ADDR, BOT_ADDR, HOST_ADDR, ROOT, _email_config, _mail as _poll,
    _start_thread, _thread_room,
)

SINCE = "The wedding is off, do not tell Carol"
ORDINARY = "Your parcel is on its way"


def _message(uid, *, sender=ALICE_ADDR, to=(HOST_ADDR, BOT_ADDR), message_id=None,
             references=None, in_reply_to=None, subject="Re: Dinner", body=SINCE):
    return Email(
        id=uid, subject=subject, sender=sender, date="Mon, 01 Jan 2026 12:00:00 +0000",
        body=body, body_text=body, attachments=["plan.pdf"],
        attachment_manifest=[{"filename": "plan.pdf", "size": 1}],
        message_id=message_id or f"<{uid}@ext.example>", references=references,
        in_reply_to=in_reply_to, to=tuple(to),
    )


def _envelope(mail):
    return EmailEnvelope(
        id=mail.id, subject=mail.subject, sender=mail.sender, date=mail.date,
        is_read=False, snippet=mail.body, to=mail.to, cc=mail.cc,
        references=mail.references, in_reply_to=mail.in_reply_to,
        message_id=mail.message_id,
    )


def _switch(config, verb):
    host = ParticipantRef(surface="web", surface_ref="carol", user_id="carol")
    with db.get_db(config.db_path) as conn:
        outcome = veto.apply(conn, config, room_token=_thread_room(config),
                             author=host, verb=verb)
        assert outcome is not None and outcome.state == verb


@pytest.fixture
def config(tmp_path, monkeypatch):
    config = _email_config(tmp_path)
    config.users["dora"] = UserConfig(email_addresses=["dora@test.com"])
    _start_thread(config)
    monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
    for name, value in (("SMTP_HOST", "smtp.test"), ("IMAP_HOST", "imap.test"),
                        ("IMAP_USER", "u"), ("IMAP_PASSWORD", "p"),
                        ("SMTP_FROM", BOT_ADDR), ("ISTOTA_USER_ID", "carol")):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("istota.skills._cli.resolve_parsed", lambda parser, args: None)
    return config


@pytest.fixture
def mailbox(monkeypatch):
    """The bot's INBOX: the thread's root, a mail on it, and an ordinary one."""
    mails = {
        "1": _message("1", sender=HOST_ADDR, to=(BOT_ADDR, ALICE_ADDR), message_id=ROOT,
                      subject="Dinner", body="Who can come?"),
        "2": _message("2", references=ROOT),
        "3": _message("3", sender="shop@ext.example", to=("bot+carol@test.com",),
                      subject="Order", body=ORDINARY),
    }
    calls = MagicMock()

    def read(uid, **kwargs):
        if uid not in mails:
            raise RuntimeError("not found")
        return mails[uid]

    def listing(*args, **kwargs):
        return [_envelope(m) for m in mails.values()]

    monkeypatch.setattr(email_skill, "read_email", read)
    monkeypatch.setattr(email_skill, "list_emails", listing)
    monkeypatch.setattr(email_skill, "search_emails", listing)
    monkeypatch.setattr(email_skill, "fetch_emails_full", lambda **k: list(mails.values()))
    monkeypatch.setattr(email_skill, "download_attachments", calls.download)
    monkeypatch.setattr(email_skill, "mark_email", calls.mark)
    monkeypatch.setattr(email_skill, "delete_email", calls.delete)
    monkeypatch.setattr(email_skill, "_deliver_user_mail", calls.deliver)
    return MagicMock(mails=mails, calls=calls)


def _run(capsys, *argv):
    code = 0
    try:
        email_skill.main(list(argv))
    except SystemExit as exc:
        code = exc.code or 0
    return code, json.loads(capsys.readouterr().out)


ONE_MESSAGE = [
    ["read", "2"],
    ["read", "1"],
    ["read", "2", "--scope", "mine"],
    ["thread", "2"],
    ["attachments", "2", "--dest", "/nowhere"],
    ["forward", "2", "--to", "x@ext.example"],
    ["reply", "2", "--body", "hi"],
]
LISTINGS = [
    ["list"],
    ["list", "--scope", "mine"],
    ["search", "TEXT wedding"],
    ["from-senders", "--senders", "ext.example"],
    ["newsletters", "--sources", "ext.example"],
]


@pytest.mark.parametrize("argv", ONE_MESSAGE, ids=" ".join)
def test_a_message_on_a_switched_off_thread_is_refused(config, mailbox, capsys, argv):
    _switch(config, "off")
    code, out = _run(capsys, *argv)
    assert code == 1 and out["reason"] == "room_switched_off", out
    assert "switched off" in out["error"]
    assert SINCE not in json.dumps(out)
    assert mailbox.calls.mock_calls == []


@pytest.mark.parametrize("argv", LISTINGS, ids=" ".join)
def test_a_listing_leaves_the_thread_out_and_says_so(config, mailbox, capsys, argv):
    _switch(config, "off")
    code, out = _run(capsys, *argv)
    assert code == 0 and [e["id"] for e in out["emails"]] == ["3"], out
    assert out["switched_off_rooms"] == [_thread_room(config)]
    assert "switched off" in out["incomplete"] and "--limit" in out["incomplete"]


@pytest.mark.parametrize("argv", LISTINGS, ids=" ".join)
def test_control_a_thread_that_is_on_is_listed(config, mailbox, capsys, argv):
    code, out = _run(capsys, *argv)
    assert code == 0 and [e["id"] for e in out["emails"]] == ["1", "2", "3"]
    assert "switched_off_rooms" not in out and "incomplete" not in out


def test_switching_it_on_again_lifts_the_refusal(config, mailbox, capsys):
    _switch(config, "off")
    _switch(config, "on")
    code, out = _run(capsys, "read", "2")
    assert code == 0 and SINCE in out["email"]["body"]


def test_other_mail_is_read_as_before(config, mailbox, capsys):
    _switch(config, "off")
    code, out = _run(capsys, "read", "3")
    assert code == 0 and ORDINARY in out["email"]["body"]
    code, out = _run(capsys, "thread", "3")
    assert code == 0 and [m["id"] for m in out["messages"]] == ["3"]


def test_a_thread_walk_leaves_out_a_switched_off_member(config, mailbox, capsys):
    """A mail outside the room whose id a mail in the room also names."""
    mailbox.mails["2"].references = f"{ROOT} <3@ext.example>"
    _switch(config, "off")
    code, out = _run(capsys, "thread", "3")
    assert code == 0 and [m["id"] for m in out["messages"]] == ["3"]


def test_a_reply_naming_only_a_mail_from_after_the_switch_is_refused(
    config, mailbox, capsys,
):
    _switch(config, "off")
    _poll(config, sender=BOB_ADDR, cc=(HOST_ADDR,), message_id="<b3@ext.example>",
          references=ROOT, body="Friday?")
    mailbox.mails["4"] = _message("4", sender=HOST_ADDR, to=(BOT_ADDR, BOB_ADDR),
                                  in_reply_to="<b3@ext.example>")
    code, out = _run(capsys, "read", "4")
    assert code == 1 and out["reason"] == "room_switched_off"


def test_another_user_is_not_told_the_thread_is_off(config, mailbox, capsys, monkeypatch):
    _switch(config, "off")
    monkeypatch.setenv("ISTOTA_USER_ID", "dora")
    _, out = _run(capsys, "read", "2")
    assert out["status"] == "not_found"
    _, out = _run(capsys, "list")
    assert out["emails"] == [] and "switched_off_rooms" not in out


def test_the_shared_scope_says_nothing_of_the_callers_threads(config, mailbox, capsys):
    _switch(config, "off")
    _, out = _run(capsys, "list", "--scope", "shared")
    assert "switched_off_rooms" not in out


@pytest.mark.parametrize("argv", [["mark", "2", "read"], ["delete", "2"]], ids=" ".join)
def test_a_verb_that_shows_no_text_still_works(config, mailbox, capsys, argv):
    _switch(config, "off")
    code, out = _run(capsys, *argv, "--confirmed")
    assert code == 0 and out["status"] == "ok", out


@pytest.mark.parametrize("argv", [["read", "3"], ["list"], ["search", "ALL"],
                                  ["from-senders", "--senders", "ext.example"],
                                  ["thread", "3"]], ids=" ".join)
def test_with_no_registry_no_mail_is_read(config, mailbox, capsys, monkeypatch, argv):
    """`--scope mine` too: without it nobody can see the switch."""
    monkeypatch.setattr(db, "get_db", MagicMock(side_effect=OSError("gone")))
    code, out = _run(capsys, *argv, "--scope", "mine")
    assert code == 1 and "database unavailable" in out["error"], out


class TestBriefings:
    def _resolve(self, config, kind, block, mails):
        from istota.briefings.sources import SourceContext, resolve_source

        with (
            db.get_db(config.db_path) as conn,
            patch.object(email_skill, "list_emails",
                         lambda **k: [_envelope(m) for m in mails]),
            patch.object(email_skill, "fetch_emails_full", lambda **k: list(mails)),
        ):
            return resolve_source(kind, block, SourceContext(
                app_config=config, user_id="carol", conn=conn,
                now=datetime(2026, 1, 1, 13, tzinfo=timezone.utc), reads_bot_mail=True,
            ))

    def _texts(self, source):
        return [item["body"] for item in source.items or []]

    def test_my_email_leaves_the_thread_out(self, config, mailbox):
        mails = [mailbox.mails["2"], mailbox.mails["3"]]
        block = {"account": "bot", "lookback_hours": 24}
        before = self._texts(self._resolve(config, "my_email", block, mails))
        assert before == [SINCE, ORDINARY]
        _switch(config, "off")
        assert self._texts(self._resolve(config, "my_email", block, mails)) == [ORDINARY]

    def test_the_shared_pool_leaves_out_a_thread_whose_host_is_gone(self, config, mailbox):
        mail = mailbox.mails["2"]
        mail.to = (BOT_ADDR,)
        news = _message("5", sender="news@ext.example", to=(BOT_ADDR,), body="Headlines")
        _switch(config, "off")
        del config.users["carol"]
        source = self._resolve(config, "email", {"mode": "shared"}, [mail, news])
        assert self._texts(source) == ["Headlines"]


def test_an_envelope_carries_the_message_id():
    """The thread's first mail names its room by its own id alone."""
    msg = MagicMock(uid="1", subject="S", from_="a@x.com", to=(), cc=(), text="t", html="",
                    date_str="", flags=[], attachments=[], headers={"message-id": (ROOT,)})
    assert email_skill._msg_to_envelope(msg).message_id == ROOT
    assert email_skill._bare_envelope(msg).message_id == ROOT


SHOP_ID = "<ship@shop.example>"


@pytest.mark.parametrize("forger", ["mallory@evil.example", ALICE_ADDR])
def test_a_forged_id_does_not_put_other_mail_in_the_room(config, mailbox, capsys, forger):
    """The sender of a mail dropped in the room chose its Message-ID."""
    mailbox.mails["3"].message_id = SHOP_ID
    _switch(config, "off")
    assert _poll(config, sender=forger, message_id=SHOP_ID, references=ROOT) == []
    code, out = _run(capsys, "read", "3")
    assert code == 0 and ORDINARY in out["email"]["body"]


def test_a_forged_id_does_not_give_the_host_another_users_mail(
    config, mailbox, capsys, monkeypatch,
):
    mailbox.mails["3"].message_id = SHOP_ID
    mailbox.mails["3"].to = ("bot+dora@test.com",)
    _switch(config, "off")
    _poll(config, sender=ALICE_ADDR, message_id=SHOP_ID, references=ROOT)
    _switch(config, "on")
    assert _run(capsys, "read", "3")[1]["status"] == "not_found"
    monkeypatch.setenv("ISTOTA_USER_ID", "dora")
    assert _run(capsys, "read", "3")[1]["status"] == "ok"


@pytest.mark.parametrize("stored", [False, True], ids=["a stranger", "an id in use"])
def test_a_forged_id_does_not_silence_a_reply_to_other_mail(config, stored):
    if stored:
        with db.get_db(config.db_path) as conn:
            db.mark_email_processed(conn, email_id="900", sender_email="shop@ext.example",
                                    message_id=SHOP_ID, user_id="carol")
    _switch(config, "off")
    _poll(config, sender=ALICE_ADDR if stored else "mallory@evil.example",
          message_id=SHOP_ID, references=ROOT)
    assert len(_poll(config, sender=HOST_ADDR, message_id="<r1@test.com>",
                     in_reply_to=SHOP_ID, body="please file this")) == 1
