"""Who decides a room its group runs, and who hosts it.

The group's owners who are in the room decide its settings. With none of them
there the host rules of an ordinary shared room apply. An empty host seat goes
to one of those owners the next time anybody asks for the host. On WhatsApp the
bot stays when the host leaves the group and an owner can take over.

The tests set `rooms.run_by_group`; `test_group_room_handover.py` has the handover.
"""

import asyncio
import sqlite3
import time

import pytest

from istota import commands, db
from istota.config import Config, NextcloudConfig, TalkConfig, UserConfig
from istota.groups import rooms as group_rooms
from istota.rooms import policy as room_policy
from istota.rooms import private_replies, scopes
from istota.rooms import veto as room_veto
from istota.rooms.account_removal import leave_every_room
from istota.transport.talk import inbound
from tests.test_whatsapp_groups import (
    ALICE_JID, BOB_JID, GROUP, GUEST_JID, GUEST_LID, _apply, _message, _roster,
)
from tests.test_whatsapp_groups import _room as _whatsapp_room
from tests.test_whatsapp_groups import config as whatsapp_config  # noqa: F401 — fixture

TOKEN = "familytalk1"
CAROL_JID = "15550001111@s.whatsapp.net"
USERS = ("alice", "bob", "carol", "dana", "erin")


@pytest.fixture(autouse=True)
def _clean_caches():
    def clear():
        inbound._participant_cache.clear()
        inbound._roster_changed_at.clear()
        inbound._roster_applied.clear()
        inbound._conversation_cache = None
    clear()
    yield
    clear()


def _family(conn, *, owners=("bob",), members=("alice", "carol")):
    db.create_group(conn, "fam", kind="family", display_name="Family", created_by="operator")
    for user in owners:
        db.add_group_member(conn, "fam", user, role="owner", added_by="operator")
    for user in members:
        db.add_group_member(conn, "fam", user, added_by="operator")


def _role(conn, user, role):
    conn.execute("UPDATE group_members SET role = ? WHERE group_id = 'fam' AND user_id = ?",
                 (role, user))


def _leave_the_group(conn, user):
    conn.execute("UPDATE group_members SET ended_at = datetime('now') "
                 "WHERE group_id = 'fam' AND user_id = ?", (user,))


def _identity(conn, user, *, disabled):
    conn.execute(
        "INSERT INTO web_auth_identities (user_id, email, disabled) VALUES (?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET disabled = excluded.disabled",
        (user, f"{user}@example.com", int(disabled)))


def _seat(conn, token):
    return room_policy.get_policy(conn, token).host_user_id


def _host(conn, token):
    return room_policy.current_host(conn, room_policy.ensure_policy(conn, token))


# ---------------------------------------------------------------------------
# On Talk
# ---------------------------------------------------------------------------


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        _family(conn)
    return Config(
        db_path=path, temp_dir=tmp_path / "temp", workspace_path=tmp_path / "mount",
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="bot",
                                  app_password="secret"),
        talk=TalkConfig(enabled=True, bot_username="bot"),
        users={u: UserConfig(display_name=u.title()) for u in USERS},
        admin_users=set(USERS),
    )


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


def _listed(*users):
    people = [{"actorType": "users", "actorId": u, "displayName": u.title()} for u in users]
    return [*people, {"actorType": "users", "actorId": "bot", "displayName": "Bot"}]


def _talk_room(config, conn, *present, wrote=None, handed_over=True):
    """Alice's conversation with ``present`` in it. ``wrote`` (default:
    everyone) have a membership; the others are on Talk's list alone."""
    token = db.register_bound_room(
        conn, "alice", origin="talk", name="Family", surface="talk", surface_ref=TOKEN).token
    for user in present if wrote is None else wrote:
        db.add_room_member(conn, token, user, acknowledged=True)
    inbound._sync_talk_roster(conn, config, TOKEN, _listed("alice", *present), baseline=True)
    room_policy.ensure_policy(conn, token)
    db.set_room_group(conn, token, "fam")
    if handed_over:
        conn.execute("UPDATE rooms SET run_by_group = 'fam' WHERE token = ?", (token,))
    return token


def _roster_now(config, conn, *present):
    inbound._sync_talk_roster(conn, config, TOKEN, _listed(*present), current=True)


def _say(config, conn, user, text):
    return asyncio.run(commands.dispatch(
        config, user, db.resolve_room_token(conn, "talk", TOKEN), text,
        surface="web", conn=conn)).text or ""


OWNERS_ONLY = 'Only an owner of the group "Family"'
HOST_ONLY = "Only this room's host"

COMMANDS = [
    "!room guests off", "!room speak mention", "!room disposition friendly",
    "!room model default", "!room effort high", "!brain default", "!room provider default",
    "!room group none",
]


class TestWhoDecides:
    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_command_is_the_owners_and_not_the_hosts(self, config, conn, command):
        token = _talk_room(config, conn, "bob", "carol")
        assert _host(conn, token) == "alice"
        for user in ("alice", "carol"):
            assert OWNERS_ONLY in _say(config, conn, user, command)
        reply = _say(config, conn, "bob", command)
        assert OWNERS_ONLY not in reply and HOST_ONLY not in reply

    @pytest.mark.parametrize("command", COMMANDS)
    def test_a_linked_room_stays_its_hosts(self, config, conn, command):
        _talk_room(config, conn, "bob", handed_over=False)
        assert HOST_ONLY in _say(config, conn, "bob", command)
        assert HOST_ONLY not in _say(config, conn, "alice", command)

    @pytest.mark.parametrize("change", [
        {"name": "Kitchen"}, {"effort": "high"}, {"guest_reply": "off"},
        {"speech_mode": "mention"}, {"disposition": "friendly"},
    ])
    def test_the_web_app_asks_the_same(self, config, conn, monkeypatch, change):
        app = pytest.importorskip("istota.webui.app")
        monkeypatch.setattr(app, "_config", config)
        token = _talk_room(config, conn, "bob")
        handles = {u: db.ensure_web_chat_handle(conn, u, token, "Family").id
                   for u in ("alice", "bob")}
        conn.commit()

        def patch(user):
            kwargs = {"name": None, "archived": None, **change}
            return app._chat_update_room(user, handles[user], **kwargs)

        with pytest.raises(app._RoomSettingsRefused, match="Only an owner"):
            patch("alice")
        assert patch("bob") is not None

    def test_the_web_apps_link_asks_the_same(self, config, conn, monkeypatch):
        app = pytest.importorskip("istota.webui.app")
        monkeypatch.setattr(app, "_config", config)
        token = _talk_room(config, conn, "bob")
        handles = {u: db.ensure_web_chat_handle(conn, u, token, "Family").id
                   for u in ("alice", "bob")}
        conn.commit()
        assert app._chat_room_group("alice", handles["alice"], None)[0] == 403
        assert app._chat_room_group("bob", handles["bob"], None)[0] == 200
        assert db.get_room(conn, token).group_id is None

    def test_every_owner_in_the_room_decides(self, config, conn):
        token = _talk_room(config, conn, "bob", "carol")
        _role(conn, "carol", "owner")
        for user in ("bob", "carol"):
            assert room_policy.settings_refusal(conn, token, user) is None

    def test_an_owner_who_has_not_written_yet_decides(self, config, conn):
        token = _talk_room(config, conn, "bob", wrote=())
        assert not db.is_room_member(conn, token, "bob")
        assert group_rooms.governing_owners(conn, db.get_room(conn, token)) == ("bob",)
        assert room_policy.group_link_refusal(conn, token, "bob", None) is None

    def test_an_owner_outside_the_room_decides_nothing(self, config, conn):
        db.add_group_member(conn, "fam", "erin", role="owner", added_by="operator")
        token = _talk_room(config, conn, "bob")
        assert OWNERS_ONLY in room_policy.settings_refusal(conn, token, "erin")
        # With no owner left in the room its host decides again, not erin.
        _leave_the_group(conn, "bob")
        assert "host" in room_policy.settings_refusal(conn, token, "erin")

    @pytest.mark.parametrize("lost", ["left the room", "demoted", "disabled"])
    def test_with_no_owner_there_the_host_rules_apply_until_one_is_back(
        self, config, conn, lost,
    ):
        token = _talk_room(config, conn, "bob", "carol")
        if lost == "left the room":
            _roster_now(config, conn, "alice", "carol")
        elif lost == "demoted":
            _role(conn, "bob", "member")
        else:
            _identity(conn, "bob", disabled=True)
        room = db.get_room(conn, token)
        assert db.is_group_run_room(room)
        assert group_rooms.governing_owners(conn, room) == ()
        for ask in (room_policy.settings_refusal, room_policy.guest_reply_refusal,
                    room_policy.speech_mode_refusal):
            assert ask(conn, token, "alice") is None
            assert "host" in ask(conn, token, "carol")

        if lost == "left the room":
            _roster_now(config, conn, "alice", "bob", "carol")
        elif lost == "demoted":
            _role(conn, "bob", "owner")
        else:
            _identity(conn, "bob", disabled=False)
        assert OWNERS_ONLY in room_policy.settings_refusal(conn, token, "alice")
        assert room_policy.settings_refusal(conn, token, "bob") is None

    def test_one_member_left_is_not_locked_out(self, config, conn):
        token = _talk_room(config, conn, "bob")
        _roster_now(config, conn, "alice")
        assert room_policy.settings_refusal(conn, token, "alice") is None


class TestClaiming:
    def test_a_member_is_told_who_can_host_it(self, config, conn):
        _talk_room(config, conn, "bob", "carol")
        reply = _say(config, conn, "carol", "!room host")
        assert "fam" in reply and "owner" in reply
        assert "membership follows" not in reply

    def test_an_owner_is_told_who_the_host_is(self, config, conn):
        _talk_room(config, conn, "bob")
        assert "host is alice" in _say(config, conn, "bob", "!room host")

    def test_with_no_owner_there_any_member_claims_it(self, config, conn):
        token = _talk_room(config, conn, "bob", "carol", wrote=("bob",))
        _roster_now(config, conn, "carol")
        assert "You are now" in _say(config, conn, "carol", "!room host")
        # She had not written yet: the seat has to survive the next read.
        assert _host(conn, token) == "carol"

    def test_a_linked_room_waits_for_a_claim(self, config, conn):
        token = _talk_room(config, conn, "bob", handed_over=False)
        _roster_now(config, conn, "bob")
        assert _host(conn, token) is None
        assert room_policy.claim_host(conn, token, "bob") == "claimed"


def _host_leaves_talk(config, conn, token):
    _roster_now(config, conn, "bob", "carol")


def _account_removed(config, conn, token):
    _leave_the_group(conn, "alice")
    leave_every_room(conn, "alice")


def _already_cleared(config, conn, token):
    room_policy.lose_host(conn, token, "alice")


class TestTheSeat:
    @pytest.mark.parametrize("lose", [_host_leaves_talk, _account_removed, _already_cleared])
    def test_an_owner_takes_it_at_the_next_read(self, config, conn, lose):
        token = _talk_room(config, conn, "bob", "carol")
        lose(config, conn, token)
        assert _host(conn, token) == "bob"
        assert _seat(conn, token) == "bob"

    def test_the_longest_standing_owner_does(self, config, conn):
        # Bob's membership row is older than Alice's and Carol's.
        token = _talk_room(config, conn, "bob", "carol")
        _role(conn, "carol", "owner")
        room_policy.lose_host(conn, token, "alice")
        assert _host(conn, token) == "bob"

    def test_a_present_host_from_the_group_keeps_it(self, config, conn):
        token = _talk_room(config, conn, "bob")
        assert _host(conn, token) == "alice"

    def test_an_owner_who_never_wrote_keeps_what_they_are_given(self, config, conn):
        token = _talk_room(config, conn, "bob", wrote=())
        room_policy.lose_host(conn, token, "alice")
        assert (_host(conn, token), _host(conn, token)) == ("bob", "bob")
        assert db.is_room_member(conn, token, "bob")

    @pytest.mark.parametrize("arrives", ["joins the room", "is appointed", "is enabled"])
    def test_an_owner_who_turns_up_later_takes_an_empty_seat(self, config, conn, arrives):
        token = _talk_room(config, conn, "bob", "carol")
        if arrives == "joins the room":
            _roster_now(config, conn, "carol")
        elif arrives == "is appointed":
            _role(conn, "bob", "member")
        else:
            _identity(conn, "bob", disabled=True)
        room_policy.lose_host(conn, token, "alice")
        assert _host(conn, token) is None

        if arrives == "joins the room":
            _roster_now(config, conn, "bob", "carol")
        elif arrives == "is appointed":
            _role(conn, "bob", "owner")
        else:
            _identity(conn, "bob", disabled=False)
        assert _host(conn, token) == "bob"

    def test_a_host_outside_the_group_gives_way_to_an_owner(self, config, conn):
        token = _talk_room(config, conn, "bob")
        _leave_the_group(conn, "alice")
        assert _host(conn, token) == "bob"

    def test_a_host_outside_the_group_stays_while_no_owner_is_there(self, config, conn):
        token = _talk_room(config, conn, "carol")
        _leave_the_group(conn, "alice")
        assert (_host(conn, token), _seat(conn, token)) == ("alice", "alice")
        assert room_policy.settings_refusal(conn, token, "alice") is None
        _roster_now(config, conn, "alice", "bob", "carol")
        assert _host(conn, token) == "bob"

    @pytest.mark.parametrize("lose", [_host_leaves_talk, _already_cleared])
    def test_a_linked_room_stays_without_a_host(self, config, conn, lose):
        token = _talk_room(config, conn, "bob", "carol", handed_over=False)
        lose(config, conn, token)
        assert _host(conn, token) is None

    def test_a_linked_rooms_host_need_not_be_in_the_group(self, config, conn):
        token = _talk_room(config, conn, "bob", handed_over=False)
        _leave_the_group(conn, "alice")
        assert _host(conn, token) == "alice"


class TestReadingNeverFails:
    """Naming the host can write the seat. A connection that cannot write gets
    the same answer."""

    @pytest.fixture
    def seatless(self, config):
        with db.get_db(config.db_path) as conn:
            token = _talk_room(config, conn, "bob", wrote=())
            room_policy.lose_host(conn, token, "alice")
        return token

    def _reads(self, config, conn, token, monkeypatch):
        app = pytest.importorskip("istota.webui.app")
        monkeypatch.setattr(app, "_config", config)
        assert _host(conn, token) == "bob"
        shown = app._room_sharing(conn, db.get_room(conn, token), "bob")["policy"]
        assert (shown["host"], shown["is_host"]) == ("bob", True)
        assert _seat(conn, token) is None

    def test_a_read_only_connection(self, config, seatless, monkeypatch):
        conn = sqlite3.connect(f"file:{config.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            self._reads(config, conn, seatless, monkeypatch)
        finally:
            conn.close()

    def test_a_database_somebody_else_is_writing(self, config, seatless, monkeypatch):
        writer = sqlite3.connect(config.db_path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with db.get_db(config.db_path, busy_timeout_ms=1) as conn:
                self._reads(config, conn, seatless, monkeypatch)
        finally:
            writer.close()

    def test_what_the_caller_writes_next_is_not_lost_with_it(self, config, seatless):
        writer = sqlite3.connect(config.db_path, isolation_level=None)
        writer.execute("BEGIN IMMEDIATE")
        try:
            with db.get_db(config.db_path, busy_timeout_ms=1) as conn:
                assert _host(conn, seatless) == "bob"
                writer.execute("UPDATE rooms SET name = 'Kitchen'")
                writer.execute("COMMIT")
                db.dismiss_room(conn, seatless, "alice")
        finally:
            writer.close()

    def test_the_readers_name_the_next_host_and_write_nothing(self, conn, seatless):
        assert room_policy.room_readers(conn, seatless).host == "bob"
        assert _seat(conn, seatless) is None

    def test_the_web_app_shows_the_host_a_settings_read_never_asks_for(
        self, config, seatless, monkeypatch,
    ):
        app = pytest.importorskip("istota.webui.app")
        monkeypatch.setattr(app, "_config", config)
        with db.get_db(config.db_path) as conn:
            room = db.get_room(conn, seatless)
            assert app._room_sharing(conn, room, "alice")["policy"]["host"] == "bob"
            assert _seat(conn, seatless) == "bob"

    def test_a_guests_held_answer_goes_to_the_next_host(self, conn, seatless):
        guest = db.upsert_room_participant(
            conn, room_token=seatless, surface="talk", surface_ref="guests/x", kind="guest")
        room_policy.set_guest_reply(conn, seatless, "held")
        task = db.get_task(conn, db.create_task(
            conn, prompt="x", user_id="bob", source_type="talk",
            conversation_token=seatless, guest_participant_id=guest))
        assert private_replies.guest_reply_mode(conn, task) == "held"


async def test_the_poll_seats_an_owner_when_the_host_is_gone(config):
    """Through the batch transaction: the turn after the host left is answered
    rather than recorded only."""
    with db.get_db(config.db_path) as conn:
        token = _talk_room(config, conn, "bob", "carol")
    inbound._participant_cache[TOKEN] = (_listed("bob", "carol"), time.monotonic())
    message = {
        "id": 20, "actorId": "carol", "actorType": "users", "actorDisplayName": "Carol",
        "message": "{mention-user1} what is for dinner?", "messageType": "comment",
        "messageParameters": {"mention-user1": {
            "type": "user", "id": "bot", "name": "Bot"}},
        "timestamp": 1700000000,
    }
    from unittest.mock import AsyncMock

    client = AsyncMock()
    client.get_participants.return_value = _listed("bob", "carol")
    created = await inbound._process_poll_results(
        config, client, [(TOKEN, [message])], {TOKEN: 2}, {TOKEN: "Family"})
    with db.get_db(config.db_path) as conn:
        assert _seat(conn, token) == "bob"
        assert [db.get_task(conn, t).user_id for t in created] == ["carol"]


# ---------------------------------------------------------------------------
# On WhatsApp, through the group's list
# ---------------------------------------------------------------------------


@pytest.fixture
def family(whatsapp_config):  # noqa: F811 — the fixture imported above
    """Alice, Bob, Carol and a guest in a WhatsApp group that `fam` runs.
    Alice hosts it and has read it on the web; Bob owns the group."""
    config = whatsapp_config
    config.users["carol"] = UserConfig(display_name="Carol")
    with db.get_db(config.db_path) as conn:
        _family(conn)
        db.set_whatsapp_binding(conn, "carol", bootstrap_phone_number="+15550001111")
        db.latch_whatsapp_jid(conn, "carol", jid=CAROL_JID)
    _apply(config, _roster([ALICE_JID, BOB_JID, CAROL_JID, GUEST_JID], added_by=ALICE_JID))
    with db.get_db(config.db_path) as conn:
        token = _whatsapp_room(config)
        assert room_policy.ensure_policy(conn, token).host_user_id == "alice"
        db.set_room_group(conn, token, "fam")
        conn.execute("UPDATE rooms SET run_by_group = 'fam'")
        for user in ("alice", "bob"):
            _on_the_web(conn, token, user)
    return config


def _on_the_web(conn, token, user):
    db.ensure_web_chat_handle(conn, user, token, "Family")
    db.upsert_room_participant(conn, room_token=token, surface="web", surface_ref=user,
                               kind="principal", user_id=user)


def _state(config):
    with db.get_db(config.db_path) as conn:
        room = db.get_room(conn, _whatsapp_room(config))
        assert db.is_group_run_room(room)
        return _seat(conn, room.token), room.archived, db.room_reader_ids(conn, room.token)


def _hold(config, user):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE whatsapp_user_bindings SET held_at = datetime('now'), "
                     "hold_id = 'h' WHERE user_id = ?", (user,))


class TestTheHostLeavesTheWhatsAppGroup:
    def test_an_owner_takes_over_and_the_bot_stays(self, family):
        (result,) = _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))

        assert (result.disposition, result.leave_group_jid) == ("roster_synced", None)
        # The old host keeps no membership and no handle in a room that goes on.
        assert _state(family) == ("bob", False, {"bob", "carol"})

    def test_a_host_who_owns_the_group_is_not_picked_again(self, family):
        with db.get_db(family.db_path) as conn:
            _role(conn, "alice", "owner")
            conn.execute("UPDATE group_members SET id = -1 WHERE user_id = 'alice'")
        _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
        assert _state(family) == ("bob", False, {"bob", "carol"})

        with db.get_db(family.db_path) as conn:
            _role(conn, "bob", "member")
            token = _whatsapp_room(family)
            room_policy.lose_host(conn, token, "bob")
            assert _host(conn, token) is None

    def test_an_owner_who_never_wrote_takes_over(self, family):
        with db.get_db(family.db_path) as conn:
            token = _whatsapp_room(family)
            db.drop_web_room_member(conn, token, "bob")
        _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
        assert _state(family) == ("bob", False, {"bob", "carol"})
        with db.get_db(family.db_path) as conn:
            assert _host(conn, token) == "bob"

    @pytest.mark.parametrize("why", ["left too", "no owner", "on hold", "only on the web"])
    def test_without_one_the_bot_leaves_as_before(self, family, why):
        listed = [BOB_JID, CAROL_JID, GUEST_JID]
        if why == "left too":
            listed.remove(BOB_JID)
        elif why == "no owner":
            with db.get_db(family.db_path) as conn:
                _role(conn, "bob", "member")
        elif why == "on hold":
            _hold(family, "bob")
        else:
            with db.get_db(family.db_path) as conn:
                _role(conn, "bob", "member")
                db.add_group_member(conn, "fam", "erin", role="owner", added_by="operator")
                db.add_web_room_member(conn, _whatsapp_room(family), "erin")
        (result,) = _apply(family, _roster(listed))

        assert (result.disposition, result.leave_group_jid) == ("host_left", GROUP)
        host, archived, readers = _state(family)
        assert (host, archived) == (None, True)
        assert "alice" in readers

    def test_a_linked_group_is_still_left(self, family):
        with db.get_db(family.db_path) as conn:
            conn.execute("UPDATE rooms SET run_by_group = NULL")
        (result,) = _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
        assert result.leave_group_jid == GROUP

    def test_the_next_owner_on_the_list_is_found_past_a_held_number(self, family):
        _hold(family, "bob")
        with db.get_db(family.db_path) as conn:
            _role(conn, "carol", "owner")
        _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
        assert _state(family) == ("carol", False, {"bob", "carol"})


class TestAHeldNumber:
    def test_is_never_given_the_seat_and_still_decides_on_the_web(self, family):
        _hold(family, "bob")
        with db.get_db(family.db_path) as conn:
            token = _whatsapp_room(family)
            room_policy.lose_host(conn, token, "alice")
            assert _host(conn, token) is None
            assert room_policy.claim_host(conn, token, "bob") == "number_on_hold"
            assert room_policy.claim_host(conn, token, "carol") == "group_managed"
            assert room_policy.settings_refusal(conn, token, "bob") is None
            conn.execute("UPDATE whatsapp_user_bindings SET held_at = NULL")
            assert _host(conn, token) == "bob"

    def test_a_host_outside_the_group_does_not_give_way_to_one(self, family):
        _hold(family, "bob")
        with db.get_db(family.db_path) as conn:
            _leave_the_group(conn, "alice")
            assert _host(conn, _whatsapp_room(family)) == "alice"

    def test_a_linked_room_is_claimed_as_before(self, family):
        _hold(family, "bob")
        with db.get_db(family.db_path) as conn:
            conn.execute("UPDATE rooms SET run_by_group = NULL")
            token = _whatsapp_room(family)
            room_policy.lose_host(conn, token, "alice")
            assert room_policy.claim_host(conn, token, "bob") == "claimed"

    def test_in_a_talk_room_it_says_nothing(self, config, conn):
        token = _talk_room(config, conn, "bob")
        db.set_whatsapp_binding(conn, "bob", bootstrap_phone_number="+15557654321")
        conn.execute("UPDATE whatsapp_user_bindings SET held_at = datetime('now')")
        room_policy.lose_host(conn, token, "alice")
        assert _host(conn, token) == "bob"


def test_a_held_number_that_already_wrote_keeps_the_notes_out(family):
    everyone = [ALICE_JID, BOB_JID, CAROL_JID]
    _apply(family, _roster(everyone))
    _apply(family, _message("istota hello", sender=CAROL_JID, message_id="A1"))
    with db.get_db(family.db_path) as conn:
        assert room_policy.audience_gap(conn, _whatsapp_room(family), "fam") is None
    _hold(family, "carol")
    _apply(family, _roster(everyone))
    (result,) = _apply(family, _message("istota what is on", sender=ALICE_JID, message_id="A2"))
    with db.get_db(family.db_path) as conn:
        gap = room_policy.audience_gap(conn, _whatsapp_room(family), "fam")
        assert gap is not None and len(gap.unidentified) == 1 and not gap.users
        assert scopes.task_group_ids(conn, db.get_task(conn, result.task_id)) == []
        conn.execute("UPDATE whatsapp_user_bindings SET held_at = NULL")
        assert room_policy.audience_gap(conn, _whatsapp_room(family), "fam") is None


def test_an_owner_who_left_behind_an_unnamed_entry_decides_nothing(family):
    """The list cannot say Bob is gone, so he keeps his membership. WhatsApp
    no longer shows him, and that is what counts."""
    _apply(family, _roster([ALICE_JID, CAROL_JID, {"jid": "", "lid": GUEST_LID}]))
    with db.get_db(family.db_path) as conn:
        token = _whatsapp_room(family)
        assert db.is_room_member(conn, token, "bob")
        assert group_rooms.governing_owners(conn, db.get_room(conn, token)) == ()
        assert "host" in room_policy.settings_refusal(conn, token, "bob")
        assert room_policy.settings_refusal(conn, token, "alice") is None
        room_policy.lose_host(conn, token, "alice")
        assert _host(conn, token) is None


class TestComingBack:
    def _left(self, family):
        """The host left with no owner in the group, so the bot did."""
        _apply(family, _roster([ALICE_JID, CAROL_JID, GUEST_JID]))
        _apply(family, _roster([CAROL_JID, GUEST_JID]))
        assert _state(family) == (None, True, {"alice", "carol"})

    def test_an_owner_on_the_new_list_brings_it_back(self, family):
        self._left(family)
        (result,) = _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))

        assert (result.disposition, result.leave_group_jid) == ("roster_synced", None)
        # Alice kept the archived room to read. It goes on without her now.
        assert _state(family) == ("bob", False, {"bob", "carol"})

    @pytest.mark.parametrize("switched_off", [False, True])
    def test_the_bots_own_leaving_switches_nothing_off(self, family, switched_off):
        """WhatsApp reports the bot gone after it left with the host, as it
        does when somebody removes it. Nobody asked for it to be quiet."""
        if switched_off:
            with db.get_db(family.db_path) as conn:
                conn.execute("UPDATE room_policy SET vetoed_at = datetime('now')")
        self._left(family)
        _apply(family, _roster([], bot_present=False))
        _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))

        assert _state(family)[:2] == ("bob", False)
        with db.get_db(family.db_path) as conn:
            assert room_veto.is_vetoed(conn, _whatsapp_room(family)) is switched_off

    @pytest.mark.parametrize("why", ["no owner is there", "the owner is on hold"])
    def test_nobody_else_does(self, family, why):
        self._left(family)
        listed = [CAROL_JID, GUEST_JID]
        if why == "the owner is on hold":
            _hold(family, "bob")
            listed.append(BOB_JID)
        (result,) = _apply(family, _roster(listed))

        assert (result.disposition, result.leave_group_jid) == ("host_left", GROUP)
        assert _state(family)[:2] == (None, True)

    def test_reading_the_archived_room_seats_nobody(self, family):
        """Carol is made an owner while the bot is away. Only a list says who
        is in the group then, so she is host when one names her."""
        self._left(family)
        with db.get_db(family.db_path) as conn:
            _role(conn, "carol", "owner")
            _role(conn, "alice", "owner")
            assert _host(conn, _whatsapp_room(family)) is None
        (result,) = _apply(family, _roster([ALICE_JID, GUEST_JID]))
        assert result.disposition == "roster_synced"
        assert _state(family) == ("alice", False, {"alice"})

    def test_a_linked_group_stays_archived(self, family):
        with db.get_db(family.db_path) as conn:
            conn.execute("UPDATE rooms SET run_by_group = NULL")
        _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
        (result,) = _apply(family, _roster([ALICE_JID, BOB_JID, CAROL_JID, GUEST_JID]))
        assert result.leave_group_jid == GROUP

    def test_a_removed_bot_comes_back_to_the_same_host(self, family):
        _apply(family, _roster([], bot_present=False))
        (result,) = _apply(family, _roster([ALICE_JID, BOB_JID, CAROL_JID, GUEST_JID]))
        assert result.leave_group_jid is None
        assert _state(family)[:2] == ("alice", False)


def test_a_reader_whatsapp_does_not_list_gives_the_seat_back(family):
    """`_drop_unlisted`: a host who took the seat from the web."""
    with db.get_db(family.db_path) as conn:
        token = _whatsapp_room(family)
        db.add_web_room_member(conn, token, "erin")
        conn.execute("UPDATE room_policy SET host_user_id = 'erin'")
        db.add_group_member(conn, "fam", "erin", role="owner", added_by="operator")
    _apply(family, _roster([ALICE_JID, BOB_JID, CAROL_JID, GUEST_JID]))
    with db.get_db(family.db_path) as conn:
        assert _seat(conn, token) is None
        assert _host(conn, token) == "bob"


def test_a_guests_turn_after_the_host_left_runs_as_the_owner(family):
    _apply(family, _roster([BOB_JID, CAROL_JID, GUEST_JID]))
    (result,) = _apply(family, _message("istota, when is dinner?", sender=GUEST_JID))
    with db.get_db(family.db_path) as conn:
        assert db.get_task(conn, result.task_id).user_id == "bob"
