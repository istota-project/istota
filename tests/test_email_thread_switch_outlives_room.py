"""Deleting a switched-off email thread room does not switch the bot on (#1381).

The switch was stored with the room, so the host's delete took it away: the
thread's next mail made a new room and was answered, and the person who had
written `!<bot> off`, often somebody outside, was not told.
"""

from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import patch

import pytest

from istota import db, user_profiles
from istota.maintenance import removal_archive
from istota.rooms import veto
from istota.transport._types import ParticipantRef
from istota.transport.email import threads
from istota.commands import CommandContext, cmd_room
from tests.test_email_switched_off_reads import (
    LISTINGS, ONE_MESSAGE, SINCE, _run, config, mailbox,  # noqa: F401 — fixtures
)
from tests.test_room_veto import (
    ALICE_ADDR, BOB_ADDR, BOT_ADDR, HOST_ADDR, ROOT, _mail, _thread_room,
)

EXT_PASS = "mx.test; spf=pass; dmarc=pass header.from=ext.example"
HOST_PASS = "mx.test; spf=pass; dmarc=pass header.from=test.com"
KEPT = {"room_bindings", "room_participants", "room_policy", "room_vetoes"}


def _room_count(cfg):
    with db.get_db(cfg.db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]


def _off_by(cfg, sender, message_id="<off@ext.example>"):
    _mail(cfg, sender=sender, to=(BOT_ADDR, HOST_ADDR, ALICE_ADDR), cc=(BOB_ADDR,),
          message_id=message_id, references=ROOT, body="!zorg off")


def _delete(cfg):
    """The web route's own delete. Returns the token the room had."""
    from istota.webui import app as web_app

    token = _thread_room(cfg)
    with db.get_db(cfg.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed' WHERE conversation_token = ?",
                     (token,))
        conn.execute("INSERT OR IGNORE INTO web_chat_rooms (token, user_id, name) "
                     "VALUES (?, 'carol', 'Dinner')", (token,))
        room_id = conn.execute(
            "SELECT id FROM web_chat_rooms WHERE token = ? AND user_id = 'carol'", (token,),
        ).fetchone()[0]
    with patch.object(web_app, "_config", cfg):
        assert web_app._chat_delete_room("carol", room_id) == "ok"
    with db.get_db(cfg.db_path) as conn:
        assert db.get_room(conn, token) is None
    return token


def _host_mail(cfg, message_id, body="Zorg, book it", **kwargs):
    kwargs.setdefault("references", ROOT)
    return _mail(cfg, sender=HOST_ADDR, to=(BOT_ADDR, ALICE_ADDR), cc=(BOB_ADDR,),
                 message_id=message_id, body=body, **kwargs)


def _on(cfg, sender, message_id, stamp=None):
    return _mail(cfg, sender=sender, to=(BOT_ADDR, HOST_ADDR, ALICE_ADDR),
                 cc=(BOB_ADDR,), message_id=message_id, references=ROOT,
                 body="!zorg on", authentication_results=stamp)


def _command(cfg, args, *, user="carol", surface="web"):
    """`!room deleted …` in the user's private web room."""
    with db.get_db(cfg.db_path) as conn:
        rooms = db.list_web_chat_rooms(conn, user)
        token = rooms[0].token if rooms else db.create_web_chat_room(conn, user, "General").token
        return asyncio.run(cmd_room(CommandContext(
            config=cfg, conn=conn, user_id=user, conversation_token=token,
            args=args, surface=surface)))


def _is_off(cfg):
    with db.get_db(cfg.db_path) as conn:
        return veto.is_vetoed(conn, _thread_room(cfg))


@pytest.fixture
def off(config):  # noqa: F811
    """The thread switched off by a correspondent, and its room deleted."""
    _off_by(config, ALICE_ADDR)
    _delete(config)
    return config


# -- it stays off ------------------------------------------------------------


@pytest.mark.parametrize("sender", [HOST_ADDR, BOB_ADDR])
def test_new_mail_on_the_thread_is_not_answered(off, sender):
    assert _mail(off, sender=sender, to=(BOT_ADDR, HOST_ADDR, ALICE_ADDR),
                 message_id="<n1@ext.example>", references=ROOT,
                 body="Zorg, what about Friday?") == []
    assert _room_count(off) == 0
    with db.get_db(off.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        row = conn.execute("SELECT routing_method, subject, task_id FROM processed_emails "
                           "ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("room_off", None, None)


@pytest.mark.parametrize("aged", [False, True], ids=["now", "after the ledger's retention"])
@pytest.mark.parametrize("parent", ["<off@ext.example>", "<b2@ext.example>"])
def test_a_reply_naming_only_an_inner_mail_stays_off(config, parent, aged):  # noqa: F811
    """A client that keeps only In-Reply-To, on a mail from before the switch
    and on the switch itself."""
    _mail(config, sender=BOB_ADDR, to=(HOST_ADDR, BOT_ADDR), cc=(ALICE_ADDR,),
          message_id="<b2@ext.example>", references=ROOT, body="Friday?")
    _off_by(config, ALICE_ADDR)
    _delete(config)
    if aged:
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE processed_emails SET processed_at = datetime('now', '-400 days')")
            db.cleanup_old_processed_emails(conn, 90)
            assert conn.execute(
                "SELECT COUNT(*) FROM processed_emails WHERE sender_email != '' "
                "OR subject IS NOT NULL OR recipients IS NOT NULL").fetchone()[0] == 0
    assert _host_mail(config, "<c4@test.com>", references=None, in_reply_to=parent) == []
    assert _room_count(config) == 0


@pytest.mark.parametrize("aged", [False, True], ids=["now", "after the ledger's retention"])
def test_a_reply_naming_only_a_mail_from_after_the_delete_stays_off(off, aged):
    if aged:
        with db.get_db(off.db_path) as conn:
            conn.execute("UPDATE processed_emails SET processed_at = datetime('now', '-400 days')")
            db.cleanup_old_processed_emails(conn, 90)
    _mail(off, sender=BOB_ADDR, to=(HOST_ADDR, BOT_ADDR), message_id="<b9@ext.example>",
          references=ROOT, body="Friday?")
    assert _host_mail(off, "<c9@test.com>", references=None,
                      in_reply_to="<b9@ext.example>") == []


def test_a_mail_sent_from_elsewhere_onto_the_thread_makes_no_room(off):
    with db.get_db(off.db_path) as conn:
        assert threads.register_sent_thread(
            conn, off, user_id="carol", message_id="<s1@test.com>", references=ROOT,
            to=[ALICE_ADDR], subject="Dinner", body="x") is None
    assert _room_count(off) == 0


@pytest.mark.parametrize("argv", ONE_MESSAGE, ids=" ".join)
def test_reads_of_the_thread_are_still_refused(off, mailbox, capsys, argv):  # noqa: F811
    code, out = _run(capsys, *argv)
    assert code == 1 and out["reason"] == "room_switched_off", out
    assert SINCE not in str(out) and mailbox.calls.mock_calls == []


@pytest.mark.parametrize("argv", LISTINGS, ids=" ".join)
def test_listings_leave_it_out_and_say_so(off, mailbox, capsys, argv):  # noqa: F811
    code, out = _run(capsys, *argv)
    assert code == 0 and [e["id"] for e in out["emails"]] == ["3"], out
    assert out["switched_off_rooms"] == [_thread_room(off)]


def test_another_user_is_told_nothing_of_it(off, mailbox, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ISTOTA_USER_ID", "dora")
    assert _run(capsys, "read", "2")[1]["status"] == "not_found"
    assert "switched_off_rooms" not in _run(capsys, "list")[1]


def test_approving_mail_held_on_the_thread_does_not_admit_it(config):  # noqa: F811
    held = _mail(config, sender="stranger@else.example", to=(BOT_ADDR, HOST_ADDR),
                 message_id="<h1@else.example>", references=ROOT, body="Zorg, tell me")
    assert held
    _off_by(config, ALICE_ADDR)
    _delete(config)
    with db.get_db(config.db_path) as conn:
        assert threads.held_mail_room_vetoed(conn, config, db.get_task(conn, held[0]))


# -- what is kept ------------------------------------------------------------


def test_only_the_switch_outlives_the_room(config):  # noqa: F811
    _off_by(config, ALICE_ADDR)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE room_policy SET audience_told = ?", (f"email:{BOB_ADDR}",))
    token = _delete(config)
    with db.get_db(config.db_path) as conn:
        left = {}
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
            for column in ("room_token", "token", "conversation_token"):
                if column in columns:
                    rows = [dict(r) for r in conn.execute(
                        f'SELECT * FROM "{table}" WHERE "{column}" = ?', (token,))]
                    if rows:
                        left[table] = rows
    left.pop("sent_emails", None)  # the send ledger, which every delete leaves
    left.pop("speech_gate_decisions", None)
    assert set(left) == KEPT, left
    people = left["room_participants"]
    (binding,), (policy,), (vetoer,) = (
        left[t] for t in ("room_bindings", "room_policy", "room_vetoes"))
    assert len(people) == 3
    assert all(p["user_id"] is None and p["display_name"] is None for p in people)
    for address in (HOST_ADDR, BOB_ADDR):
        assert address not in str(left)
    assert binding["surface_ref"] == ROOT and binding["external_name"] is None
    assert policy["host_user_id"] == "carol" and policy["vetoed_by"] is None
    assert vetoer["person"] == f"email:{ALICE_ADDR}" and vetoer["participant_id"] is None
    assert "Dinner" not in str(left)


def test_the_ledger_prune_still_takes_other_mail(off):
    """A held mail is filed with a Message-ID and no thread."""
    with db.get_db(off.db_path) as conn:
        db.mark_email_processed(conn, email_id="9001", sender_email="x@y.example",
                                subject="secret", message_id="<held@y.example>",
                                user_id="dora", routing_method="plus_address")
        conn.execute("UPDATE processed_emails SET processed_at = datetime('now', '-400 days')")
        assert db.cleanup_old_processed_emails(conn, 90) == 1
        assert conn.execute("SELECT 1 FROM processed_emails WHERE email_id = '9001'").fetchone() is None


def test_a_thread_that_was_on_starts_again_as_before(config):  # noqa: F811
    token = _delete(config)
    with db.get_db(config.db_path) as conn:
        for table in KEPT:
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE room_token = ?",
                                (token,)).fetchone()[0] == 0
    assert len(_host_mail(config, "<n1@test.com>")) == 1
    assert _room_count(config) == 1 and _thread_room(config) != token


# -- switching it on again ---------------------------------------------------


def test_the_host_and_everyone_who_switched_it_off_bring_it_back(off):
    listed = _command(off, "deleted")
    assert "1. Email thread: Dinner, switched off" in listed and ALICE_ADDR in listed
    answer = _command(off, "deleted on 1")
    assert "Noted" in answer and ALICE_ADDR in answer and "!zorg on" in answer
    assert _is_off(off)
    assert _on(off, ALICE_ADDR, "<on2@ext.example>", EXT_PASS) == []
    with db.get_db(off.db_path) as conn:
        for table in KEPT:
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE room_token NOT IN "
                                "(SELECT token FROM rooms)").fetchone()[0] == 0
    assert "No room" in _command(off, "deleted")
    assert len(_host_mail(off, "<n1@test.com>")) == 1
    assert _thread_room(off) is not None and not _is_off(off)


def test_a_host_who_switched_it_off_themselves_needs_nobody(config, mailbox, capsys):  # noqa: F811
    _off_by(config, HOST_ADDR, "<off@test.com>")
    _delete(config)
    assert " by you" in _command(config, "deleted")
    assert "back on" in _command(config, "deleted on 1")
    assert _run(capsys, "read", "2")[1]["status"] == "ok"
    assert len(_host_mail(config, "<n1@test.com>")) == 1


def test_an_on_the_host_sent_in_web_chat_before_the_delete_still_counts(config):  # noqa: F811
    _off_by(config, ALICE_ADDR)
    with db.get_db(config.db_path) as conn:
        out = veto.apply(conn, config, room_token=_thread_room(config), verb="on",
                         author=ParticipantRef(surface="web", surface_ref="carol", user_id="carol"))
        assert out.state == "waiting"
    _delete(config)
    _on(config, ALICE_ADDR, "<on2@ext.example>", EXT_PASS)
    assert len(_host_mail(config, "<n1@test.com>")) == 1


@pytest.mark.parametrize("who, stamp", [
    (HOST_ADDR, HOST_PASS),
    (HOST_ADDR, None),
    (BOB_ADDR, EXT_PASS),
    ("mallory@evil.example", "mx.test; dmarc=pass header.from=evil.example"),
])
def test_no_mail_stands_for_the_hosts_switch(config, who, stamp):  # noqa: F811
    """The host alone switched it off, so their own `on` in chat is enough; a
    From proves nothing, and by mail it is agreement only, as in a live room."""
    _off_by(config, HOST_ADDR, "<off@test.com>")
    _delete(config)
    _on(config, who, "<on1@test.com>", stamp)
    assert _is_off(config)


def test_the_command_is_the_hosts_and_private(off):
    assert "No room" in _command(off, "deleted", user="dora")
    assert "No room" in _command(off, "deleted on 1", user="dora")
    with db.get_db(off.db_path) as conn:
        room = db.create_web_chat_room(conn, "carol", "Plans")
        db.add_web_room_member(conn, room.token, "dora")
        answer = asyncio.run(cmd_room(CommandContext(
            config=off, conn=conn, user_id="carol", conversation_token=room.token,
            args="deleted on 1", surface="web")))
    assert "private chat" in answer and "Dinner" not in answer
    assert "Dinner" not in _command(off, "deleted on 1", surface="sms")
    with db.get_db(off.db_path) as conn:
        assert conn.execute("SELECT veto_on_by FROM room_policy WHERE vetoed_at IS NOT NULL"
                            ).fetchone()[0] is None


@pytest.mark.parametrize("args", ["deleted on", "deleted on 0", "deleted on 2",
                                  "deleted on ²", "deleted off 1"])
def test_a_command_naming_no_thread_changes_nothing(config, args):  # noqa: F811
    _off_by(config, HOST_ADDR, "<off@test.com>")
    _delete(config)
    assert "1. " in _command(config, args)
    assert _is_off(config)


def test_another_correspondent_can_still_object(off):
    _off_by(off, BOB_ADDR, "<off2@ext.example>")
    _command(off, "deleted on 1")
    _on(off, ALICE_ADDR, "<on2@ext.example>", EXT_PASS)
    assert _is_off(off)
    _on(off, BOB_ADDR, "<on3@ext.example>", EXT_PASS)
    with db.get_db(off.db_path) as conn:
        assert db.resolve_room_token(conn, "email", ROOT) is None


def test_somebody_the_bot_wrote_to_can_object_too(config):  # noqa: F811
    """On the thread through the bot's own mail alone, so on no mail received."""
    with db.get_db(config.db_path) as conn:
        threads.register_sent_thread(conn, config, user_id="carol", message_id="<s2@test.com>",
                                     references=ROOT, to=["eve@ext.example"], body="Hello")
    _off_by(config, ALICE_ADDR)
    _delete(config)
    _off_by(config, "eve@ext.example", "<off3@ext.example>")
    assert "eve@ext.example" in _command(config, "deleted")


# -- forged references -------------------------------------------------------


OTHER = "<other@test.com>"


def test_a_forged_reference_does_not_switch_another_thread(off):
    """A mail naming both threads touches neither one's switch."""
    _mail(off, sender=HOST_ADDR, to=(BOT_ADDR, BOB_ADDR), cc=("eve@ext.example",),
          message_id=OTHER)
    for body in ("!zorg off", "!zorg on"):
        _mail(off, sender="mallory@evil.example", message_id=f"<{body[-2:]}@evil.example>",
              references=f"{ROOT} {OTHER}", body=body,
              authentication_results="mx.test; dmarc=pass header.from=evil.example")
    assert _is_off(off)
    with db.get_db(off.db_path) as conn:
        assert not veto.is_vetoed(conn, db.resolve_room_token(conn, "email", OTHER))
    assert len(_mail(off, sender=HOST_ADDR, to=(BOT_ADDR, BOB_ADDR), cc=("eve@ext.example",),
                     message_id="<o2@test.com>", references=OTHER, body="Zorg, go")) == 1


def test_a_strangers_message_id_does_not_drag_other_mail_in(off):
    _mail(off, sender="mallory@evil.example", message_id="<ship@shop.example>", references=ROOT)
    assert len(_host_mail(off, "<r1@test.com>", references=None,
                          in_reply_to="<ship@shop.example>")) == 1


# -- the user is removed -----------------------------------------------------


def test_removing_the_host_archives_and_drops_the_switch(off):
    user_profiles.ensure_profile(off.db_path, "carol")
    report = removal_archive.remove_user(off, "carol")
    with db.get_db(off.db_path) as conn:
        for table in KEPT:
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE room_token NOT IN "
                                "(SELECT token FROM rooms)").fetchone()[0] == 0, table
    rows = sqlite3.connect(report.archive / removal_archive.ROWS_FILE)
    assert rows.execute("SELECT surface_ref FROM room_bindings").fetchall() == [(ROOT,)]
    rows.close()


def test_removing_somebody_else_leaves_it(off):
    user_profiles.ensure_profile(off.db_path, "dora")
    removal_archive.remove_user(off, "dora")
    assert _is_off(off)
