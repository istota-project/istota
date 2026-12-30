"""Handing a Talk or WhatsApp room over to its group, and giving it back.

The host gives up a room and the group takes it on, so two people act unless
they are one person. Alice hosts the room, Bob owns the group "Family", Carol
is a member of it and Dana is in the room without being in it.
"""

# The fixtures come from the tests of the succession, so every argument of their
# name reads as a redefinition.
# ruff: noqa: F811

import asyncio
import json
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest

from istota import commands, db
from istota.groups import rooms as group_rooms
from istota.groups import service, system
from istota.groups.policy import GroupError
from istota.rooms import policy as room_policy
from istota.transport.talk import TalkTransport, inbound
from istota.transport.whatsapp.webhook import resolve_event_response
from tests.support.rooms import plain_talk_room
from tests.test_group_room_succession import (  # noqa: F401 — fixtures among them
    TOKEN, _clean_caches, _hold, _host, _identity, _leave_the_group, _listed, _role,
    _roster_now, _say, _seat, _talk_room, config, conn, family,
)
from tests.test_whatsapp_groups import (  # noqa: F401 — fixture among them
    ALICE_JID, BOB_JID, GUEST_JID, _apply, _message, _roster,
)
from tests.test_whatsapp_groups import _room as _whatsapp_room
from tests.test_whatsapp_groups import config as whatsapp_config  # noqa: F401 — fixture

OFFERED = 'Offered to the group "Family". One of its owners in this room accepts with `!room managed on`.'
OFFERED_ON_TALK = OFFERED.replace("accepts with", "accepts by mentioning me with")
RUN = 'The group "Family" now runs this room.'


def _state(conn, token):
    room = db.get_room(conn, token)
    return room.run_by_group, room.run_offered_by


def _events(conn):
    return [(row["event_type"], row["actor_id"], json.loads(row["details_json"]))
            for row in conn.execute("SELECT * FROM group_events WHERE group_id = 'fam' ORDER BY id")]


def _revision(conn):
    return db.get_group(conn, "fam")["revision"]


@pytest.fixture
def linked(config, conn):
    return _talk_room(config, conn, "bob", "carol", handed_over=False)


@pytest.fixture
def run(config, conn):
    token = _talk_room(config, conn, "bob", "carol", handed_over=False)
    group_rooms.offer_room(conn, token, "alice")
    group_rooms.accept_room(conn, token, "bob")
    return token


# ---------------------------------------------------------------------------
# On Talk, inside the poll's own transaction
# ---------------------------------------------------------------------------


@pytest.fixture
def poll(config, monkeypatch):
    """Say something in the conversation; the answers the bot posted there."""
    posted = []

    async def deliver(self, target, text, **kwargs):
        posted.append(text)

    monkeypatch.setattr(TalkTransport, "deliver", deliver)
    ids = iter(range(100, 200))

    def say(user, text, *present):
        people = _listed(*(present or ("alice", "bob", "carol")))
        inbound._participant_cache[TOKEN] = (people, time.monotonic())
        message = {
            "id": next(ids), "actorId": user, "actorType": "users",
            "actorDisplayName": user.title(), "message": "{mention-user1} " + text,
            "messageType": "comment", "timestamp": 1700000000,
            "messageParameters": {"mention-user1": {"type": "user", "id": "bot", "name": "Bot"}},
        }
        client = AsyncMock()
        client.get_participants.return_value = people
        del posted[:]
        asyncio.run(inbound._process_poll_results(
            config, client, [(TOKEN, [message])], {TOKEN: 2}, {TOKEN: "Family"}))
        return "\n".join(posted)

    return say


@pytest.fixture
def talk_room(config):
    with db.get_db(config.db_path) as conn:
        return _talk_room(config, conn, "bob", "carol", handed_over=False)


class TestOnTalk:
    def test_the_host_offers_and_an_owner_accepts(self, config, poll, talk_room):
        assert poll("alice", "!room managed on") == OFFERED_ON_TALK
        with db.get_db(config.db_path) as conn:
            assert _state(conn, talk_room) == (None, "alice")
            before = _revision(conn)

        assert poll("bob", "!room managed on").startswith(RUN)
        with db.get_db(config.db_path) as conn:
            assert _state(conn, talk_room) == ("fam", None)
            assert _events(conn) == [
                ("room_managed", "bob", {"room_token": talk_room, "host": "alice"})]
            assert _revision(conn) == before + 1

    def test_an_owner_gives_it_back(self, config, poll, talk_room):
        poll("alice", "!room managed on")
        poll("bob", "!room managed on")
        assert "alice" in poll("bob", "!room managed off")
        with db.get_db(config.db_path) as conn:
            assert _state(conn, talk_room) == (None, None)
            assert db.get_room(conn, talk_room).group_id == "fam"
            assert [(kind, by) for kind, by, _ in _events(conn)] == [
                ("room_managed", "bob"), ("room_released", "bob")]
        # Alice decides again, and Bob does not.
        assert "host" in poll("bob", "!room guests off")
        assert "now `off`" in poll("alice", "!room guests off")

    def test_a_failure_leaves_the_rest_of_the_poll_in_place(
        self, config, poll, talk_room, monkeypatch,
    ):
        poll("alice", "!room managed on")

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(service, "_finish", locked)
        assert poll("bob", "!room managed on") == "Who runs this room could not be changed; try again."
        with db.get_db(config.db_path) as conn:
            assert _state(conn, talk_room) == (None, "alice")
            assert _events(conn) == []
            assert conn.execute("SELECT COUNT(*) FROM talk_messages").fetchone()[0] == 2


# ---------------------------------------------------------------------------
# On WhatsApp, through the webhook's batch and its own connection
# ---------------------------------------------------------------------------


@pytest.fixture
def whatsapp(family):
    """The family's WhatsApp group, linked and still Alice's."""
    with db.get_db(family.db_path) as conn:
        conn.execute("UPDATE rooms SET run_by_group = NULL")
    ids = iter(range(100))

    def say(sender, text):
        (result,) = _apply(family, _message(text, sender=sender, message_id=f"H{next(ids)}"))
        return asyncio.run(resolve_event_response(family, result))

    return family, say


def _from_web(config, conn, user, text):
    return asyncio.run(commands.dispatch(
        config, user, _whatsapp_room(config), text, surface="web", conn=conn)).text


class TestOnWhatsApp:
    def test_offer_accept_and_give_back(self, whatsapp):
        config, say = whatsapp
        assert say(ALICE_JID, "!room managed on") == OFFERED
        # The guest in the group is why its notes stay out.
        reply = say(BOB_JID, "!room managed on")
        assert reply.startswith(RUN)
        assert "I'm not using the notes and files" in reply
        with db.get_db(config.db_path) as conn:
            token = _whatsapp_room(config)
            assert _state(conn, token) == ("fam", None)
        assert "alice" in say(BOB_JID, "!room managed off")
        with db.get_db(config.db_path) as conn:
            assert _state(conn, token) == (None, None)

    def test_a_guests_command_is_ignored(self, whatsapp):
        config, say = whatsapp
        assert say(GUEST_JID, "!room managed on") is None
        with db.get_db(config.db_path) as conn:
            assert _state(conn, _whatsapp_room(config)) == (None, None)

    def test_an_archived_room_is_neither_taken_nor_given_back(self, whatsapp):
        config, _ = whatsapp
        token = _whatsapp_room(config)
        with db.get_db(config.db_path) as conn:
            db.set_room_archived(conn, token, True)
            assert "archived" in _from_web(config, conn, "alice", "!room managed on")
            assert _state(conn, token) == (None, None)
            # Back in the group with an owner, it would go on as the group's. Given
            # back while it has no host, nobody could bring the bot back.
            conn.execute("UPDATE rooms SET run_by_group = 'fam'")
            assert "archived" in _from_web(config, conn, "bob", "!room managed off")
            assert _state(conn, token) == ("fam", None)

    def test_a_withdrawn_offer_does_not_wait_for_the_archive(self, whatsapp):
        config, say = whatsapp
        say(ALICE_JID, "!room managed on")
        with db.get_db(config.db_path) as conn:
            token = _whatsapp_room(config)
            db.set_room_archived(conn, token, True)
            assert "archived" in _from_web(config, conn, "bob", "!room managed on")
            assert "withdrawn" in _from_web(config, conn, "alice", "!room managed off")
            assert _state(conn, token) == (None, None)

    def test_an_owner_whose_number_is_on_hold_gives_it_back_to_whoever_claims_it(self, whatsapp):
        """Nobody can take the seat for the group, so there is no host to give it to."""
        config, say = whatsapp
        say(ALICE_JID, "!room managed on")
        say(BOB_JID, "!room managed on")
        _hold(config, "bob")
        with db.get_db(config.db_path) as conn:
            token = _whatsapp_room(config)
            room_policy.lose_host(conn, token, "alice")
            assert "`!room host`" in _from_web(config, conn, "bob", "!room managed off")
            assert _state(conn, token) == (None, None)
            assert "You are now" in _from_web(config, conn, "carol", "!room host")
            assert room_policy.settings_refusal(conn, token, "carol") is None


# ---------------------------------------------------------------------------
# In web chat
# ---------------------------------------------------------------------------


async def test_the_web_app_sends_the_same_command(tmp_path):
    from httpx import ASGITransport, AsyncClient

    from tests.test_web_chat_commands import _login, _make_config, _patch_app

    config = _make_config(tmp_path)
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "fam", kind="family", display_name="Family", created_by="operator")
        db.add_group_member(conn, "fam", "alice", role="owner", added_by="operator")
        token = plain_talk_room(conn, "alice", name="Kitchen").canonical
        db.add_room_member(conn, token, "bob", acknowledged=True)
        db.set_room_group(conn, token, "fam")
        handle = db.ensure_web_chat_handle(conn, "alice", token, "Kitchen").id
    async with AsyncClient(transport=ASGITransport(app=_patch_app(config)),
                           base_url="https://example.com") as client:
        cookies = await _login(client, "alice")
        answer = await client.post(
            f"/istota/api/chat/rooms/{handle}/messages", cookies=cookies,
            headers={"origin": "https://example.com"}, json={"text": "!room managed on"})
    assert answer.json()["inline_result"].startswith(RUN)
    with db.get_db(config.db_path) as conn:
        assert _state(conn, token) == ("fam", None)


# ---------------------------------------------------------------------------
# Who does what
# ---------------------------------------------------------------------------


class TestTaking:
    def test_a_host_who_owns_the_group_needs_nobody_else(self, config, conn, linked):
        _role(conn, "alice", "owner")
        assert _say(config, conn, "alice", "!room managed on").startswith(RUN)
        assert _state(conn, linked) == ("fam", None)
        assert [kind for kind, _, _ in _events(conn)] == ["room_managed"]

    def test_a_host_made_owner_after_offering_takes_it_too(self, config, conn, linked):
        _say(config, conn, "alice", "!room managed on")
        _role(conn, "alice", "owner")
        assert _say(config, conn, "alice", "!room managed on").startswith(RUN)
        assert _state(conn, linked) == ("fam", None)

    def test_offering_twice_is_one_offer(self, config, conn, linked):
        for _ in range(2):
            assert _say(config, conn, "alice", "!room managed on") == OFFERED_ON_TALK
        assert _state(conn, linked) == (None, "alice")
        assert _events(conn) == []

    def test_an_owner_who_never_wrote_accepts(self, config, conn):
        token = _talk_room(config, conn, "bob", wrote=(), handed_over=False)
        group_rooms.offer_room(conn, token, "alice")
        assert not db.is_room_member(conn, token, "bob")
        assert _say(config, conn, "bob", "!room managed on").startswith(RUN)

    def test_the_second_of_two_accepts_finds_it_done(self, config, conn, linked):
        _role(conn, "carol", "owner")
        _say(config, conn, "alice", "!room managed on")
        first = _say(config, conn, "bob", "!room managed on")
        assert _say(config, conn, "carol", "!room managed on") == first
        assert _say(config, conn, "alice", "!room managed on") == first
        assert len(_events(conn)) == 1

    def test_no_reason_is_given_while_everyone_is_in_the_group(self, config, conn, linked):
        _role(conn, "alice", "owner")
        assert "notes and files" not in _say(config, conn, "alice", "!room managed on")

    def test_an_outsider_does_not_stop_it_and_is_named(self, config, conn):
        token = _talk_room(config, conn, "bob", "dana", handed_over=False)
        _say(config, conn, "alice", "!room managed on")
        reply = _say(config, conn, "bob", "!room managed on")
        assert _state(conn, token) == ("fam", None)
        assert ('I\'m not using the notes and files of the group "Family" here, because Dana '
                "isn't in that group. An owner can add Dana on the Groups page.") in reply


def _web_only(config, conn):
    token = db.create_web_chat_room(conn, "alice", "Desk").token
    db.add_web_room_member(conn, token, "bob")
    return token


def _bound(surface, ref):
    def shape(config, conn):
        token = _talk_room(config, conn, "bob", handed_over=False)
        conn.execute("INSERT INTO room_bindings (room_token, surface, surface_ref) "
                     "VALUES (?, ?, ?)", (token, surface, ref))
        return token
    return shape


def _private_whatsapp(config, conn):
    from istota.transport.routing import private_phone_ref

    token = _talk_room(config, conn, "bob", handed_over=False)
    db.add_room_binding(conn, token, "whatsapp", private_phone_ref("whatsapp", "alice"))
    return token


def _alone(config, conn):
    return _talk_room(config, conn, handed_over=False)


def _incognito(config, conn):
    token = _talk_room(config, conn, "bob", handed_over=False)
    conn.execute("UPDATE rooms SET incognito = 1 WHERE token = ?", (token,))
    return token


def _groups_own(config, conn):
    token = _web_only(config, conn)
    db.set_room_group(conn, token, "fam")
    db.set_room_membership_source(conn, token, "group")
    return token


class TestRoomsItIsNotFor:
    @pytest.mark.parametrize(("shape", "why"), [
        (_web_only, "Talk conversation or a WhatsApp group"),
        (_bound("email", "<root@example.com>"), "Talk conversation or a WhatsApp group"),
        (_bound("sms", "sms-1"), "Talk conversation or a WhatsApp group"),
        (_private_whatsapp, "Talk conversation or a WhatsApp group"),
        (_alone, "nobody else"),
        (_incognito, "incognito"),
        (_groups_own, "already"),
    ])
    def test_the_host_is_told_why(self, config, conn, shape, why):
        _role(conn, "alice", "owner")
        token = shape(config, conn)
        if db.get_room(conn, token).group_id is None:
            db.set_room_group(conn, token, "fam")
        with pytest.raises(GroupError, match=why) as refused:
            group_rooms.hand_over_room(conn, token, "alice")
        assert refused.value.status_code == 409
        assert "\n" not in str(refused.value)
        assert _state(conn, token) == (None, None)
        assert _events(conn) == []

    @pytest.mark.parametrize("link", [None, "archived", "all users"])
    def test_a_link_to_no_group_that_could_run_it(self, config, conn, linked, link):
        if link == "archived":
            db.archive_group(conn, "fam")
        else:
            db.set_room_group(conn, linked, None)
        if link == "all users":
            conn.commit()
            system.reconcile_all_users(conn, config)
            group = conn.execute(
                "SELECT group_id FROM groups WHERE system_key = 'all_users'").fetchone()[0]
            db.set_room_group(conn, linked, group)
        reply = _say(config, conn, "alice", "!room managed on")
        assert ("no owners" if link == "all users" else "not linked to a group") in reply
        assert _state(conn, linked) == (None, None)


class TestWhoIsRefused:
    def test_a_member_neither_offers_nor_accepts(self, config, conn, linked):
        assert "host (alice)" in _say(config, conn, "carol", "!room managed on")
        _say(config, conn, "alice", "!room managed on")
        assert "Only an owner" in _say(config, conn, "carol", "!room managed on")
        assert _state(conn, linked) == (None, "alice")

    def test_an_owner_cannot_take_what_nobody_offered(self, config, conn, linked):
        assert "host (alice)" in _say(config, conn, "bob", "!room managed on")
        assert _state(conn, linked) == (None, None)

    def test_an_owner_outside_the_room_cannot_accept(self, config, conn, linked):
        db.add_group_member(conn, "fam", "erin", role="owner", added_by="operator")
        group_rooms.offer_room(conn, linked, "alice")
        with pytest.raises(GroupError) as refused:
            group_rooms.accept_room(conn, linked, "erin")
        assert refused.value.status_code == 403
        assert _state(conn, linked) == (None, "alice")

    def test_a_disabled_owner_cannot_accept(self, config, conn, linked):
        group_rooms.offer_room(conn, linked, "alice")
        _identity(conn, "bob", disabled=True)
        with pytest.raises(GroupError):
            group_rooms.accept_room(conn, linked, "bob")

    def test_a_host_outside_the_group_cannot_offer_it(self, config, conn, linked):
        _leave_the_group(conn, "alice")
        assert "not in the group" in _say(config, conn, "alice", "!room managed on")
        assert _state(conn, linked) == (None, None)

    def test_an_offer_does_not_outlast_the_hosts_membership(self, config, conn, linked):
        _say(config, conn, "alice", "!room managed on")
        _leave_the_group(conn, "alice")
        assert "not in the group" in _say(config, conn, "bob", "!room managed on")
        assert _state(conn, linked)[0] is None
        assert _events(conn) == []

    def test_with_no_host_the_owner_is_told_how_to_go_on(self, config, conn, linked):
        room_policy.lose_host(conn, linked, "alice")
        assert "`!room host`" in _say(config, conn, "bob", "!room managed on")
        _say(config, conn, "bob", "!room host")
        assert _say(config, conn, "bob", "!room managed on").startswith(RUN)


class TestAnOfferEnds:
    @pytest.fixture
    def offered(self, conn, linked):
        group_rooms.offer_room(conn, linked, "alice")
        return linked

    def test_when_the_host_withdraws_it(self, config, conn, offered):
        assert "withdrawn" in _say(config, conn, "alice", "!room managed off")
        assert _state(conn, offered) == (None, None)
        assert "host (alice)" in _say(config, conn, "bob", "!room managed on")
        assert _events(conn) == []

    @pytest.mark.parametrize("user", ["bob", "carol"])
    def test_nobody_else_withdraws_it(self, config, conn, offered, user):
        assert "alice" in _say(config, conn, user, "!room managed off")
        assert _state(conn, offered) == (None, "alice")

    def test_when_the_link_changes(self, config, conn, offered):
        _say(config, conn, "alice", "!room group none")
        _say(config, conn, "alice", "!room group fam")
        assert "host (alice)" in _say(config, conn, "bob", "!room managed on")

    def test_when_the_host_is_gone_and_for_good(self, config, conn, offered):
        _roster_now(config, conn, "bob", "carol")
        assert "`!room host`" in _say(config, conn, "bob", "!room managed on")
        # The next turn finds her gone.
        assert _host(conn, offered) is None
        # Alice comes back and takes the empty seat: her old offer stays over.
        _roster_now(config, conn, "alice", "bob", "carol")
        db.add_room_member(conn, offered, "alice", acknowledged=True)
        assert "You are now" in _say(config, conn, "alice", "!room host")
        assert "host (alice)" in _say(config, conn, "bob", "!room managed on")
        assert _state(conn, offered) == (None, None)


# ---------------------------------------------------------------------------
# Giving back: who may, and who is host then
# ---------------------------------------------------------------------------


def _is_the_hosts(conn, token, host):
    """An ordinary linked room whose settings somebody can change."""
    assert _state(conn, token) == (None, None)
    assert _host(conn, token) == host
    assert room_policy.settings_refusal(conn, token, host) is None


class TestGivingBack:
    @pytest.mark.parametrize("user", ["alice", "carol"])
    def test_only_an_owner_while_one_is_there(self, config, conn, run, user):
        assert "Only an owner" in _say(config, conn, user, "!room managed off")
        assert _state(conn, run) == ("fam", None)

    def test_the_host_keeps_the_seat(self, config, conn, run):
        _say(config, conn, "bob", "!room managed off")
        _is_the_hosts(conn, run, "alice")
        assert room_policy.settings_refusal(conn, run, "bob") is not None

    def test_an_empty_seat_goes_to_an_owner_first(self, config, conn, run):
        room_policy.lose_host(conn, run, "alice")
        assert "bob" in _say(config, conn, "bob", "!room managed off")
        _is_the_hosts(conn, run, "bob")

    def test_a_host_outside_the_group_does_not_get_it_back(self, config, conn, run):
        _leave_the_group(conn, "alice")
        _say(config, conn, "bob", "!room managed off")
        _is_the_hosts(conn, run, "bob")

    @pytest.mark.parametrize("in_the_group", [True, False])
    def test_with_no_owner_there_the_host_takes_it_back(
        self, config, conn, run, in_the_group,
    ):
        _roster_now(config, conn, "alice", "carol")
        if not in_the_group:
            _leave_the_group(conn, "alice")
        assert "host (alice)" in _say(config, conn, "carol", "!room managed off")
        assert "alice" in _say(config, conn, "alice", "!room managed off")
        _is_the_hosts(conn, run, "alice")
        assert _events(conn)[-1] == ("room_released", "alice", {"room_token": run, "host": "alice"})

    def test_with_neither_whoever_claims_the_seat_does(self, config, conn, run):
        _roster_now(config, conn, "carol")
        assert "`!room host`" in _say(config, conn, "carol", "!room managed off")
        _say(config, conn, "carol", "!room host")
        _say(config, conn, "carol", "!room managed off")
        _is_the_hosts(conn, run, "carol")

    def test_a_room_that_is_not_the_groups(self, config, conn, linked):
        assert "not run by a group" in _say(config, conn, "alice", "!room managed off")
        assert _events(conn) == []

    def test_it_has_to_be_offered_again(self, config, conn, run):
        _say(config, conn, "bob", "!room managed off")
        assert "host (alice)" in _say(config, conn, "bob", "!room managed on")

    def test_a_groups_own_room_is_not_given_to_anybody(self, config, conn):
        token = _groups_own(config, conn)
        with pytest.raises(GroupError, match="membership"):
            group_rooms.release_room(conn, token, "bob")
        assert db.is_group_owned_room(db.get_room(conn, token))


# ---------------------------------------------------------------------------
# The command alone, and what goes wrong
# ---------------------------------------------------------------------------


class TestAsking:
    def test_it_says_who_runs_the_room(self, config, conn, linked):
        def shown(user="carol"):
            return _say(config, conn, user, "!room managed")

        assert "host (alice)" in shown() and "!room managed on" in shown()
        _say(config, conn, "alice", "!room managed on")
        assert "offered" in shown().lower() and "alice" in shown()
        _say(config, conn, "bob", "!room managed on")
        assert 'The group "Family" runs this room' in shown() and "bob" in shown()
        _roster_now(config, conn, "alice", "carol")
        assert "host (alice)" in shown()

        db.set_room_group(conn, linked, None)
        assert "not linked to a group" in shown()

    def test_a_groups_own_room(self, config, conn):
        token = _groups_own(config, conn)
        reply = asyncio.run(commands.dispatch(
            config, "alice", token, "!room managed", surface="web", conn=conn)).text
        assert "Family" in reply and "membership" in reply

    def test_anything_else_is_answered_with_the_usage(self, config, conn, linked):
        assert "`!room managed [on|off]`" in _say(config, conn, "alice", "!room managed maybe")
        assert "`!room managed [on|off]`" in _say(config, conn, "alice", "!room what")
        assert _state(conn, linked) == (None, None)


def test_a_busy_database_is_a_retryable_refusal(config, linked, conn):
    conn.commit()
    writer = sqlite3.connect(config.db_path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        with db.get_db(config.db_path, busy_timeout_ms=1) as other:
            with pytest.raises(GroupError) as failed:
                group_rooms.offer_room(other, linked, "alice")
    finally:
        writer.close()
    assert (failed.value.status_code, failed.value.details) == (503, {"retryable": True})
    assert _state(conn, linked) == (None, None)


class TestTheSetter:
    def test_a_groups_own_room_has_neither(self, config, conn):
        token = _groups_own(config, conn)
        with pytest.raises(ValueError):
            db.set_room_run_by(conn, token, "fam")

    def test_only_the_linked_group_can_run_it(self, config, conn, linked):
        with pytest.raises(ValueError):
            db.set_room_run_by(conn, linked, "club")
