"""Deleting a switched-off WhatsApp group's room leaves the bot off there (#1403).

The switch was stored with the room, so the host's delete took it away: the
group's next roster made a new room, the bot answered in it, and whoever had
sent `!<bot> off` was not told. #1381 fixed the same for email threads. The
other surfaces are checked at the end.
"""

from __future__ import annotations

import asyncio
import sqlite3
from unittest.mock import patch

import pytest

from istota import db, user_profiles
from istota.commands import CommandContext, cmd_room
from istota.maintenance import removal_archive
from istota.rooms import policy as room_policy
from istota.rooms import veto
from istota.transport.whatsapp.webhook import deliver_event_responses
from tests.test_room_veto import (
    _poll, _talk_config, _talk_group, _talk_msg,
)
from tests.test_whatsapp_groups import (
    ALICE_JID, BOB_JID, GROUP, GUEST_JID, GUEST_LID, _apply, _message, _room, _roster,
    _rows, config, sent,  # noqa: F401 — fixtures
)

GUEST2_JID = "15558880000@s.whatsapp.net"
KEPT = {"room_bindings", "room_participants", "room_policy", "room_vetoes"}
EVERYONE = [ALICE_JID, BOB_JID, GUEST_JID]
_IDS = iter(range(10_000))


def _say(cfg, text, *, sender, lid="", **kwargs):
    (result,) = _apply(cfg, _message(text, sender=sender, lid=lid,
                                     message_id=f"S{next(_IDS)}", **kwargs))
    return result


def _delete(cfg, user="alice", token=None):
    """The web route's own delete. Returns the token the room had."""
    from istota.webui import app as web_app

    token = token or _room(cfg)
    with db.get_db(cfg.db_path) as conn:
        db.ensure_web_chat_handle(conn, user, token, "Family")
        room_id = conn.execute(
            "SELECT id FROM web_chat_rooms WHERE token = ? AND user_id = ?", (token, user),
        ).fetchone()[0]
    with patch.object(web_app, "_config", cfg):
        assert web_app._chat_delete_room(user, room_id) == "ok"
    return token


def _rooms(cfg):
    return _rows(cfg, "SELECT COUNT(*) AS n FROM rooms WHERE origin = 'whatsapp'")[0]["n"]


def _is_off(cfg):
    with db.get_db(cfg.db_path) as conn:
        return veto.is_vetoed_ref(conn, "whatsapp", GROUP)


def _off_and_deleted(cfg, by, members=EVERYONE):
    _apply(cfg, _roster(members, added_by=ALICE_JID))
    assert _say(cfg, "!istota off", sender=by).disposition == "room_veto"
    return _delete(cfg)


def _command(cfg, args, *, user="alice", surface="web"):
    """`!room deleted …` in the user's private web room."""
    with db.get_db(cfg.db_path) as conn:
        room = db.create_web_chat_room(conn, user, "General")
        return asyncio.run(cmd_room(CommandContext(
            config=cfg, conn=conn, user_id=user, conversation_token=room.token,
            args=args, surface=surface)))


@pytest.fixture
def off(config):  # noqa: F811
    """The group switched off by a guest, and its room deleted by the host."""
    _off_and_deleted(config, GUEST_JID)
    return config


# -- it stays off ------------------------------------------------------------


def test_the_next_roster_makes_no_room_and_no_message_is_answered(off):
    (roster,) = _apply(off, _roster(EVERYONE, added_by=ALICE_JID))
    assert roster.disposition == "group_switched_off"
    for sender in EVERYONE:
        result = _say(off, "istota, what about Friday?", sender=sender, mentions_bot=True)
        assert result.disposition == "group_vetoed"
        assert result.task_id is None and result.response_text is None
        assert result.roster_group_jid is None
    assert _rooms(off) == 0 and _is_off(off)
    assert _rows(off, "SELECT 1 FROM messages") == _rows(off, "SELECT 1 FROM tasks") == []


def test_a_message_before_any_roster_stays_off_too(off):
    assert _say(off, "istota?", sender=ALICE_JID, mentions_bot=True).disposition == "group_vetoed"


def test_a_group_that_was_on_starts_again_with_the_next_message(config):  # noqa: F811
    """The sidecar sent the group's list once and would not send it again."""
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    token = _delete(config)
    for table in KEPT:
        assert _rows(config, f"SELECT 1 FROM {table} WHERE room_token = ?", (token,)) == []
    assert _say(config, "hello", sender=GUEST_JID).roster_group_jid is None
    result = _say(config, "istota, hello", sender=ALICE_JID)
    assert result.disposition == "group_unregistered" and result.roster_group_jid == GROUP
    _apply(config, _roster(EVERYONE))
    assert _say(config, "istota, hello", sender=ALICE_JID).task_id is not None


# -- what is kept ------------------------------------------------------------


def test_only_the_switch_outlives_the_room(config):  # noqa: F811
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "istota, hello", sender=GUEST_JID, username="Gina")
    _say(config, "!istota off", sender=GUEST_JID, username="Gina")
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed'")
    token = _delete(config)
    left = {}
    with db.get_db(config.db_path) as conn:
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            columns = [r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')]
            for column in ("room_token", "token", "conversation_token"):
                if column in columns:
                    rows = [dict(r) for r in conn.execute(
                        f'SELECT * FROM "{table}" WHERE "{column}" = ?', (token,))]
                    if rows:
                        left[table] = rows
    left.pop("speech_gate_decisions", None)
    assert set(left) == KEPT, left
    for text in ("15559990000", "15551234567", "15557654321", "Gina", "Family", "hello"):
        assert text not in str(left)
    # Only the one who objected: anyone who can write in the group is in it.
    assert len(left["room_participants"]) == len(left["room_vetoes"]) == 1
    assert left["room_policy"][0]["host_user_id"] == "alice"


# -- switching it on again from the group ------------------------------------


def test_a_member_alone_cannot_overrule_a_guest_who_is_still_there(off, sent):  # noqa: F811
    answer = _say(off, "!istota on", sender=ALICE_JID)
    assert answer.disposition == "room_veto" and "stays off" in answer.response_text
    asyncio.run(deliver_event_responses(off, [answer]))
    assert [r.to for r in sent] == [GROUP]
    assert _is_off(off) and answer.roster_group_jid is None

    agreed = _say(off, "!istota on", sender=GUEST_JID)
    assert "back on" in agreed.response_text and agreed.roster_group_jid == GROUP
    # Only the lift itself is asked for outside the bridge's limit.
    assert agreed.disposition == "group_switched_on"
    assert _say(off, "!istota on", sender=GUEST_JID).disposition == "room_veto"
    asyncio.run(deliver_event_responses(off, [agreed]))
    assert [r.to for r in sent] == [GROUP, GROUP]
    _apply(off, _roster(EVERYONE))
    assert _rooms(off) == 1 and not _is_off(off)
    assert _rows(off, "SELECT 1 FROM room_policy p WHERE NOT EXISTS "
                      "(SELECT 1 FROM rooms r WHERE r.token = p.room_token)") == []
    assert _say(off, "istota, hello", sender=ALICE_JID).task_id is not None


def test_any_istota_user_in_the_group_counts_as_a_member(config):  # noqa: F811
    """Not the host alone: the group's next room would make them one."""
    _off_and_deleted(config, ALICE_JID)
    assert "stays off" in _say(config, "!istota on", sender=BOB_JID).response_text
    assert "back on" in _say(config, "!istota on", sender=ALICE_JID).response_text


def test_a_guest_cannot_switch_it_on_alone(off):
    assert "a member" in _say(off, "!istota on", sender=GUEST_JID).response_text
    assert _is_off(off)


def test_a_vetoer_who_leaves_the_group_no_longer_holds_it(off):
    _apply(off, _roster([ALICE_JID, BOB_JID]))
    assert _is_off(off)
    assert "back on" in _say(off, "!istota on", sender=ALICE_JID).response_text


def test_a_vetoer_who_left_before_the_delete_does_not_hold_it(config):  # noqa: F811
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=GUEST_JID)
    _apply(config, _roster([ALICE_JID, BOB_JID]))
    _delete(config)
    assert "back on" in _say(config, "!istota on", sender=ALICE_JID).response_text


def test_a_vetoer_who_comes_back_holds_it_again(off):
    _apply(off, _roster([ALICE_JID, BOB_JID]))
    _apply(off, _roster(EVERYONE))
    assert "stays off" in _say(off, "!istota on", sender=ALICE_JID).response_text


@pytest.mark.parametrize("order", ["kept", "roster, delete", "delete, roster"])
@pytest.mark.parametrize("complete", [True, False])
def test_a_user_the_roster_does_not_name_still_holds_it(config, order, complete):  # noqa: F811
    """A roster that cannot say who everyone is proves nobody's absence. The
    room that still exists is the control."""
    unnamed = ([ALICE_JID, {"jid": "", "lid": "100000000000077@lid"}] if complete
               else [ALICE_JID])
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=BOB_JID)
    if order == "delete, roster":
        _delete(config)
    _apply(config, _roster(unnamed, complete=complete))
    if order == "roster, delete":
        _delete(config)
    assert "stays off" in _say(config, "!istota on", sender=ALICE_JID).response_text
    assert "back on" in _say(config, "!istota on", sender=BOB_JID).response_text


def test_a_user_kept_through_such_a_roster_stops_counting_once_gone(config):  # noqa: F811
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=BOB_JID)
    _apply(config, _roster([ALICE_JID], complete=False))
    _delete(config)
    _apply(config, _roster([ALICE_JID, GUEST_JID]))
    assert "back on" in _say(config, "!istota on", sender=ALICE_JID).response_text


def test_a_number_two_vetoers_had_does_not_stop_the_delete(config):  # noqa: F811
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=BOB_JID)
    _apply(config, _roster([ALICE_JID], complete=False))
    with db.get_db(config.db_path) as conn:
        db.clear_whatsapp_binding(conn, "bob")
    _say(config, "!istota off", sender=BOB_JID)
    _delete(config)
    assert _is_off(config)
    assert len(_rows(config, "SELECT 1 FROM room_participants")) == 2


def test_a_number_that_went_to_another_user_leaves_the_hold_with_the_first(config):  # noqa: F811
    from istota.config import UserConfig

    unnamed = _roster([ALICE_JID, BOB_JID], complete=False)
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=BOB_JID)
    _apply(config, _roster([ALICE_JID], complete=False))
    config.users["carol"] = UserConfig(display_name="Carol")
    with db.get_db(config.db_path) as conn:
        db.clear_whatsapp_binding(conn, "bob")
        db.set_whatsapp_binding(conn, "carol", bootstrap_phone_number="+15557654321")
        db.latch_whatsapp_jid(conn, "carol", jid=BOB_JID)
    _apply(config, unnamed)
    _delete(config)
    _apply(config, unnamed)
    assert "stays off" in _say(config, "!istota on", sender=ALICE_JID).response_text


def test_nothing_but_the_switchs_own_answer_reaches_the_group(off, sent):  # noqa: F811
    from istota.transport.whatsapp.outbound import deliver_whatsapp

    token = _rows(off, "SELECT room_token FROM room_policy")[0]["room_token"]
    asyncio.run(deliver_whatsapp(off, logical_key="private-room_post:1", user_id="alice",
                                 text="a post", group_room=token))
    assert sent == []


@pytest.mark.parametrize("how", ["roster", "message"])
def test_a_vetoer_known_by_lid_is_the_same_person_under_their_number(config, how):  # noqa: F811
    lid_only = {"jid": "", "lid": GUEST_LID}
    _apply(config, _roster([ALICE_JID, lid_only], added_by=ALICE_JID))
    _say(config, "!istota off", sender="", lid=GUEST_LID)
    _delete(config)
    if how == "roster":
        _apply(config, _roster([ALICE_JID, {"jid": GUEST_JID, "lid": GUEST_LID}]))
    else:
        _say(config, "hello", sender=GUEST_JID, lid=GUEST_LID)
    assert "stays off" in _say(config, "!istota on", sender=ALICE_JID).response_text
    assert "back on" in _say(config, "!istota on", sender=GUEST_JID).response_text


@pytest.mark.parametrize("how", ["roster", "message"])
def test_a_vetoer_who_became_a_user_is_the_same_person(off, how):
    from istota.config import UserConfig

    off.users["gina"] = UserConfig(display_name="Gina")
    with db.get_db(off.db_path) as conn:
        db.set_whatsapp_binding(conn, "gina", bootstrap_phone_number="+15559990000")
    if how == "roster":
        _apply(off, _roster(EVERYONE))
        assert "stays off" in _say(off, "!istota on", sender=ALICE_JID).response_text
    assert "back on" in _say(off, "!istota on", sender=GUEST_JID).response_text


def test_another_person_can_still_object(off):
    assert "already" in _say(off, "!istota off", sender=GUEST2_JID).response_text
    _say(off, "!istota on", sender=ALICE_JID)
    assert "stays off" in _say(off, "!istota on", sender=GUEST_JID).response_text
    assert GUEST2_JID.split("@")[0] not in str(_rows(off, "SELECT * FROM room_vetoes"))
    assert "back on" in _say(off, "!istota on", sender=GUEST2_JID).response_text


def test_an_off_between_the_switch_on_and_the_new_room_holds(config):  # noqa: F811
    _off_and_deleted(config, ALICE_JID)
    _say(config, "!istota on", sender=ALICE_JID)
    assert "switched off" in _say(config, "!istota off", sender=GUEST_JID).response_text
    _apply(config, _roster(EVERYONE))
    assert _rooms(config) == 0 and _is_off(config)
    assert _rows(config, "SELECT 1 FROM messages") == []


def test_an_on_from_before_the_delete_still_counts(config):  # noqa: F811
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    _say(config, "!istota off", sender=GUEST_JID)
    _say(config, "!istota on", sender=BOB_JID)
    _delete(config)
    assert "back on" in _say(config, "!istota on", sender=GUEST_JID).response_text


# -- the bot was removed from the group --------------------------------------


def _removed_and_deleted(cfg):
    _apply(cfg, _roster(EVERYONE, added_by=ALICE_JID))
    _apply(cfg, _roster([], bot_present=False))
    _delete(cfg)


def test_a_re_add_after_a_removal_stays_off_until_a_member_says_on(config):  # noqa: F811
    """As with a room that still exists: nobody is named as the remover, so
    one member's `on` is enough."""
    _removed_and_deleted(config)
    _apply(config, _roster(EVERYONE, added_by=ALICE_JID))
    assert _say(config, "istota, hi", sender=ALICE_JID).disposition == "group_vetoed"
    assert _rooms(config) == 0
    assert "a member" in _say(config, "!istota on", sender=GUEST_JID).response_text
    assert "back on" in _say(config, "!istota on", sender=BOB_JID).response_text


def test_a_removal_after_the_delete_takes_back_an_earlier_on(off):
    _say(off, "!istota on", sender=ALICE_JID)
    _apply(off, _roster([], bot_present=False))
    _apply(off, _roster(EVERYONE))
    assert "a member" in _say(off, "!istota on", sender=GUEST_JID).response_text


# -- the host's own list -----------------------------------------------------


def test_the_host_switches_it_on_from_a_private_chat(config):  # noqa: F811
    _off_and_deleted(config, ALICE_JID)
    listed = _command(config, "deleted")
    assert "1. A WhatsApp group" in listed and "by you" in listed
    assert "No room" in _command(config, "deleted on 1", user="bob")
    assert "back on" in _command(config, "deleted on 1")
    assert "No room" in _command(config, "deleted") and not _is_off(config)
    assert _say(config, "istota, hi", sender=BOB_JID).roster_group_jid == GROUP
    _apply(config, _roster(EVERYONE))
    assert _rooms(config) == 1


def test_the_list_names_no_guest_and_the_guest_still_has_to_agree(off):
    answer = _command(off, "deleted on 1")
    assert "!istota on" in answer and "in the group" in answer and _is_off(off)
    listed = _command(off, "deleted")
    vetoer = _rows(off, "SELECT person FROM room_vetoes")[0]["person"]
    assert "a guest" in listed and vetoer.partition(":")[2] not in listed + answer
    assert "back on" in _say(off, "!istota on", sender=GUEST_JID).response_text


def test_a_host_who_leaves_the_group_hands_the_switch_to_a_user_in_it(off):
    _apply(off, _roster([BOB_JID, {"jid": "", "lid": GUEST_LID}]))
    assert "WhatsApp group" in _command(off, "deleted")
    (result,) = _apply(off, _roster([BOB_JID, GUEST_JID]))
    assert result.leave_group_jid is None
    assert "No room" in _command(off, "deleted")
    assert "WhatsApp group" in _command(off, "deleted", user="bob")


# -- the host's account is removed -------------------------------------------


def test_removing_the_host_archives_and_drops_the_switch(off):
    user_profiles.ensure_profile(off.db_path, "alice")
    report = removal_archive.remove_user(off, "alice")
    for table in KEPT:
        assert _rows(off, f"SELECT 1 FROM {table} WHERE room_token NOT IN "
                          "(SELECT token FROM rooms)") == [], table
    rows = sqlite3.connect(report.archive / removal_archive.ROWS_FILE)
    assert rows.execute("SELECT surface_ref FROM room_bindings").fetchall() == [(GROUP,)]
    rows.close()


def test_removing_somebody_else_leaves_it(off):
    user_profiles.ensure_profile(off.db_path, "bob")
    removal_archive.remove_user(off, "bob")
    assert _is_off(off)


# -- the other surfaces ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_talk_room_is_never_deleted_so_its_switch_stays(tmp_path):
    """Web hides a Talk-backed room, the creator's included."""
    cfg = _talk_config(tmp_path)
    _talk_group(cfg)
    await _poll(cfg, _talk_msg(101, "max", "!zorg off", actor_type="guests"))
    for user in ("alice", "bob"):
        _delete(cfg, user, "group1")
    with db.get_db(cfg.db_path) as conn:
        assert db.get_room(conn, "group1") is not None
        assert db.list_room_members(conn, "group1") == ["alice", "bob"]
        assert all(db.is_room_dismissed(conn, "group1", u) for u in ("alice", "bob"))
    created, _ = await _poll(cfg, _talk_msg(102, "alice", "@istota what is on today?"))
    with db.get_db(cfg.db_path) as conn:
        assert created == [] and veto.is_vetoed(conn, "group1")
        assert conn.execute("SELECT 1 FROM messages WHERE role = 'user'").fetchone() is None
    # And the members who hid it can still agree there.
    await _poll(cfg, _talk_msg(103, "max", "!zorg on", actor_type="guests"),
                _talk_msg(104, "alice", "!zorg on"))
    with db.get_db(cfg.db_path) as conn:
        assert not veto.is_vetoed(conn, "group1")


@pytest.mark.parametrize("surface", ["sms", "whatsapp", "web"])
def test_a_private_chat_or_web_room_keeps_nothing(config, surface):  # noqa: F811
    """A private chat's next message is from its one user, and nothing outside
    the web app brings a web room back, so nobody is left who objected."""
    from istota.transport.routing import private_phone_ref

    with db.get_db(config.db_path) as conn:
        if surface == "web":
            token = db.create_web_chat_room(conn, "alice", "Plans").token
        else:
            token = db.register_bound_room(
                conn, "alice", origin=surface, name="x", surface=surface,
                surface_ref=private_phone_ref(surface, "alice")).token
        # Shared before a phone room refused members.
        db.add_web_room_member(conn, token, "bob")
        room_policy.ensure_policy(conn, token)
        conn.execute("UPDATE room_policy SET vetoed_at = datetime('now') WHERE room_token = ?",
                     (token,))
        conn.execute("INSERT INTO room_vetoes (room_token, person) VALUES (?, 'u:bob')", (token,))
    _delete(config, token=token)
    for table in KEPT:
        assert _rows(config, f"SELECT 1 FROM {table} WHERE room_token = ?", (token,)) == []
