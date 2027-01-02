"""Hiding a room leaves its member a reader of it (ISSUE-1493).

A hide is the dismissal alone: it takes the room off the person's list and
keeps their membership and web presence, so whoever can still open the room is
counted among its readers. `db._migrate_hidden_room_members` gives an earlier
hide of a Talk-backed room its member row back, where the record shows a hide
and not a departure.
"""
import sqlite3
from unittest.mock import AsyncMock, patch

import pytest

from istota import db
from istota.config import NextcloudConfig, TalkConfig
from istota.rooms import policy, private_replies
from istota.rooms.scopes import is_current_member
from istota.transport.talk import inbound
from istota.transport.talk.inbound import _sync_talk_roster, poll_talk_conversations

from .support import upgrade
from .test_configured_default_room import _schema_at
from .test_room_web_ui_api import (  # noqa: F401 — fixtures
    ORIGIN, _config, _listed, _login, _shared_room, client, db_path,
)

API = "/istota/api/chat/rooms"
ALICE = {"actorType": "users", "actorId": "alice", "displayName": "Alice"}
BOB = {"actorType": "users", "actorId": "bob", "displayName": "Bob"}
BOT = {"actorType": "users", "actorId": "istota"}


@pytest.fixture
def config(db_path, tmp_path):  # noqa: F811
    cfg = _config(db_path, tmp_path)
    cfg.nextcloud = NextcloudConfig(url="https://cloud.example.com", username="istota",
                                    app_password="secret")
    cfg.talk = TalkConfig(enabled=True, bot_username="istota")
    return cfg


def _promoted(db_path, config):  # noqa: F811
    """A web room of alice and bob, opened in Talk with alice alone."""
    room = _shared_room(db_path)
    with db.get_db(db_path) as conn:
        assert db.add_room_binding(conn, room.token, "talk", "talkref1")
        _sync_talk_roster(conn, config, "talkref1", [ALICE, BOT], current=True)
    return room


async def _hide(client, cookies, room_id, how):  # noqa: F811
    if how == "archive":
        resp = await client.patch(f"{API}/{room_id}", json={"archived": True},
                                  cookies=cookies, headers=ORIGIN)
    else:
        resp = await client.delete(f"{API}/{room_id}", cookies=cookies, headers=ORIGIN)
    assert resp.status_code in (200, 204), resp.text


async def _tokens(client, cookies):  # noqa: F811
    """The rooms of the main list. The listing carries the archived ones too."""
    rooms = (await client.get(API, cookies=cookies)).json()["rooms"]
    return {r["token"] for r in rooms if not r["archived"]}


@pytest.mark.parametrize("how", ["archive", "delete"])
class TestAHiddenMemberIsStillAReader:
    async def test_the_room_stays_shared(self, client, db_path, config, how):  # noqa: F811
        room = _promoted(db_path, config)
        alice, bob = await _login(client, "alice"), await _login(client, "bob")
        mine = (await _listed(client, bob, room.token))["id"]
        await _hide(client, bob, mine, how)

        assert room.token not in await _tokens(client, bob)
        assert (await client.get(f"{API}/{mine}/messages", cookies=bob)).status_code == 200
        hers = (await _listed(client, alice, room.token))["id"]
        people = (await client.get(f"{API}/{hers}/members", cookies=alice)).json()["members"]
        assert [m["user_id"] for m in people] == ["alice", "bob"]
        with db.get_db(db_path) as conn:
            assert db.room_is_shared(conn, room.token)
            assert policy.audience_class(conn, room.token) == policy.PRINCIPALS
            assert not db.is_private_room_of(conn, room.token, "alice")
            assert is_current_member(conn, room.token, "bob")

    async def test_a_private_note_goes_elsewhere(self, client, db_path, config, how):  # noqa: F811
        room = _promoted(db_path, config)
        bob = await _login(client, "bob")
        await _hide(client, bob, (await _listed(client, bob, room.token))["id"], how)
        with db.get_db(db_path) as conn:
            other = db.create_web_chat_room(conn, "alice", "Work").token
            db.add_web_room_member(conn, other, "carol")
            dest = private_replies.private_room_for(conn, config, "alice", other)
            assert dest is None or dest.room_token != room.token

    async def test_a_talk_poll_leaves_it_hidden(self, client, db_path, config, how):  # noqa: F811
        room = _promoted(db_path, config)
        bob = await _login(client, "bob")
        await _hide(client, bob, (await _listed(client, bob, room.token))["id"], how)
        inbound._participant_cache.clear()
        message = {
            "id": 60, "actorType": "users", "actorId": "alice", "actorDisplayName": "Alice",
            "message": "anyone around?", "messageType": "comment", "messageParameters": {},
            "timestamp": 1700000000,
        }
        with db.get_db(db_path) as conn:
            db.set_talk_poll_state(conn, "talkref1", 50)
        with patch("istota.transport.talk.inbound.get_talk_client") as made:
            talk = made.return_value
            talk.list_conversations = AsyncMock(return_value=[
                {"token": "talkref1", "type": 2, "displayName": "plans"}])
            talk.poll_messages = AsyncMock(return_value=[message])
            talk.get_participants = AsyncMock(return_value=[ALICE, BOT])
            await poll_talk_conversations(config)
        with db.get_db(db_path) as conn:
            assert db.get_talk_poll_state(conn, "talkref1") == 60  # the poll ran
            assert db.is_room_member(conn, room.token, "bob")
            assert db.is_room_dismissed(conn, room.token, "bob")
        assert room.token not in await _tokens(client, bob)

    async def test_unhiding_brings_it_back(self, client, db_path, config, how):  # noqa: F811
        room = _promoted(db_path, config)
        bob = await _login(client, "bob")
        mine = (await _listed(client, bob, room.token))["id"]
        await _hide(client, bob, mine, how)
        resp = await client.patch(f"{API}/{mine}", json={"archived": False},
                                  cookies=bob, headers=ORIGIN)
        assert resp.status_code == 200
        assert room.token in await _tokens(client, bob)
        with db.get_db(db_path) as conn:
            assert is_current_member(conn, room.token, "bob")

    async def test_nothing_in_it_counts_as_unread_for_them(self, client, db_path, config, how):  # noqa: F811
        room = _promoted(db_path, config)
        bob = await _login(client, "bob")
        await _hide(client, bob, (await _listed(client, bob, room.token))["id"], how)
        with db.get_db(db_path) as conn:
            db.add_message(conn, room.token, role="assistant", body="news", origin_surface="web")
            assert db.total_unread_messages(conn, "bob", "web", push_default="alerts") == 0
            assert db.unread_rooms_since(conn, "bob", "web", 0, 10_000) == []
            # Control: the member who did not hide it has one.
            assert db.unread_rooms_since(conn, "alice", "web", 0, 10_000) != []

    async def test_hiding_ones_own_room_does_not_make_it_a_note_destination(
        self, client, db_path, config, how,  # noqa: F811
    ):
        """Alone in a room opened in Talk and hidden: its one member again, and
        still nowhere to put a note."""
        with db.get_db(db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Mine")
            db.add_room_binding(conn, room.token, "talk", "talkref2")
        alice = await _login(client, "alice")
        await _hide(client, alice, room.id, how)
        with db.get_db(db_path) as conn:
            assert db.default_web_room(conn, "alice") is None
            assert private_replies.private_room_for(conn, config, "alice", "") is None


# ---------------------------------------------------------------------------
# Archiving, for every kind of room
# ---------------------------------------------------------------------------


def _group_run(conn):
    """A WhatsApp room of alice and bob, handed over to their group."""
    db.create_group(conn, "team", kind="team", display_name="Team", created_by="operator")
    for user in ("alice", "bob"):
        db.add_group_member(conn, "team", user, added_by="operator")
    token = db.register_bound_room(
        conn, "alice", origin="whatsapp", name="Team chat",
        surface="whatsapp", surface_ref="12036304@g.us").token
    db.add_room_member(conn, token, "bob", acknowledged=True)
    db.set_room_group(conn, token, "team")
    conn.execute("UPDATE rooms SET run_by_group = group_id WHERE token = ?", (token,))
    return token


#: kind -> (who archives, who else is in the room, does DELETE hide it)
KINDS = {
    "private": ("alice", None, False),
    "shared, its creator": ("alice", "bob", False),
    "shared, a member": ("bob", "alice", False),
    "promoted": ("alice", "bob", True),
    "group-run": ("alice", "bob", True),
}


@pytest.mark.parametrize(("kind", "how"), [
    *((kind, "archive") for kind in KINDS),
    *((kind, "delete") for kind, (_, _, hides) in KINDS.items() if hides),
])
async def test_archiving_is_for_the_one_who_archives(client, db_path, config, kind, how):  # noqa: F811
    who, other, _ = KINDS[kind]
    if kind == "promoted":
        token = _promoted(db_path, config).token
    elif kind == "group-run":
        with db.get_db(db_path) as conn:
            token = _group_run(conn)
    elif kind == "private":
        with db.get_db(db_path) as conn:
            token = db.create_web_chat_room(conn, "alice", "Mine").token
    else:
        token = _shared_room(db_path).token
    me = await _login(client, who)
    mine = (await _listed(client, me, token))["id"]
    await _hide(client, me, mine, how)

    with db.get_db(db_path) as conn:
        # The flag that takes the room from everybody stays clear.
        assert not db.get_room(conn, token).archived
        assert db.is_room_dismissed(conn, token, who)
        assert db.get_web_chat_room(conn, mine).archived
        assert db.is_room_member(conn, token, who)
        conn.execute("UPDATE room_dismissals SET dismissed_at = '2026-12-03 09:30:00'")
    listed = await _listed(client, me, token)
    assert (listed["id"], listed["archived"]) == (mine, True)
    assert listed["archived_at"] == "2026-12-03T09:30:00Z"
    if other is not None:
        theirs = await _login(client, other)
        listed = await _listed(client, theirs, token)
        assert (listed["archived"], listed["archived_at"]) == (False, None)
        with db.get_db(db_path) as conn:
            assert not db.is_room_dismissed(conn, token, other)


async def test_the_answer_to_an_archive_carries_the_new_state(client, db_path, config):  # noqa: F811
    room = _shared_room(db_path)
    alice = await _login(client, "alice")
    mine = (await _listed(client, alice, room.token))["id"]
    for archived in (True, False):
        resp = await client.patch(f"{API}/{mine}", json={"archived": archived},
                                  cookies=alice, headers=ORIGIN)
        assert resp.json()["archived"] is archived
        listed = await _listed(client, alice, room.token)
        assert resp.json()["archived_at"] == listed["archived_at"]
        assert bool(listed["archived_at"]) is archived
    assert room.token in await _tokens(client, alice)


# ---------------------------------------------------------------------------
# The migration
# ---------------------------------------------------------------------------


def _old_hide(conn, token, user):
    """An earlier hide: the dismissal and the handle, with no member row."""
    db.ensure_web_chat_handle(conn, user, token, "plans")
    conn.execute("DELETE FROM room_members WHERE room_token = ? AND user_id = ?", (token, user))
    conn.execute(
        "UPDATE room_participants SET left_at = '2026-06-02 00:00:00' WHERE room_token = ? "
        "AND user_id = ? AND surface = 'web' AND left_at IS NULL", (token, user))
    db.dismiss_room(conn, token, user)


def _rerun(path):
    with db.get_db(path) as conn:
        conn.execute("DELETE FROM _migration_state WHERE name = 'hidden_room_members_v1'")
        db._migrate_hidden_room_members(conn)


def _talk_group(conn, config, token="grp"):
    db.register_room(conn, token, "alice", origin="talk", name="Family")
    db.add_room_binding(conn, token, "talk", token)
    db.add_room_member(conn, token, "bob")
    _sync_talk_roster(conn, config, token, [ALICE, BOB, BOT], baseline=True, current=True)
    return token


class TestTheRestoreOfEarlierHides:
    def test_a_web_member_of_a_promoted_room(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            assert not db.room_is_shared(conn, room.token)
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert is_current_member(conn, room.token, "bob")
            assert db.room_is_shared(conn, room.token)
            assert db.is_room_dismissed(conn, room.token, "bob")
            assert room.token not in {r.token for r in db.list_member_rooms(conn, "bob")}

    def test_a_talk_member(self, db_path, config):  # noqa: F811
        with db.get_db(db_path) as conn:
            token = _talk_group(conn, config)
            _old_hide(conn, token, "bob")
            # A roster read since then took them for a guest.
            _sync_talk_roster(conn, config, token, [ALICE, BOB, BOT])
            assert not is_current_member(conn, token, "bob")
            assert conn.execute(
                "SELECT kind FROM room_participants WHERE room_token = ? AND user_id = 'bob' "
                "AND surface = 'talk' AND left_at IS NULL", (token,)).fetchone()[0] == "guest"
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert is_current_member(conn, token, "bob")
            assert policy.audience_class(conn, token) == policy.PRINCIPALS

    def test_someone_who_had_hidden_it_and_brought_it_back(self, db_path, config):  # noqa: F811
        """Un-hiding gave back the member row and left the presence ended."""
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            db.add_room_member(conn, room.token, "bob", acknowledged=True)
            db.undismiss_room(conn, room.token, "bob")
            assert not is_current_member(conn, room.token, "bob")
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert is_current_member(conn, room.token, "bob")
            assert not db.is_room_dismissed(conn, room.token, "bob")

    def test_the_old_stay_keeps_its_end(self, db_path, config):  # noqa: F811
        """A turn with no recorded audience is dated by the stays."""
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            conn.execute("UPDATE room_members SET created_at = '2026-06-01 00:00:00'")
            conn.execute("UPDATE room_participants SET joined_at = '2026-06-01 00:00:00'")
            during, before = (db.create_task(
                conn, prompt="p", user_id="alice", source_type="web",
                conversation_token=room.token) for _ in range(2))
            for ident, when in ((before, "2026-06-01 12:00:00"), (during, "2026-06-03 12:00:00")):
                conn.execute("UPDATE tasks SET audience = NULL, created_at = ? WHERE id = ?",
                             (when, ident))
            _old_hide(conn, room.token, "bob")
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert db.turns_hidden_from(conn, room.token, "bob", [before, during]) == {during}

    def test_the_creator_of_a_promoted_room_nobody_has_spoken_in(self, db_path, config):  # noqa: F811
        with db.get_db(db_path) as conn:
            token = db.create_web_chat_room(conn, "alice", "Mine").token
            db.add_room_binding(conn, token, "talk", "talkref2")
            _old_hide(conn, token, "alice")
            conn.execute("DELETE FROM room_participants")
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert is_current_member(conn, token, "alice")

    def test_it_is_not_a_join(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            epochs = conn.execute("SELECT COUNT(*) FROM room_epochs").fetchone()[0]
        _rerun(db_path)
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM room_epochs").fetchone()[0] == epochs

    def test_a_second_run_changes_nothing(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")

        def rows():
            with db.get_db(db_path) as conn:
                return [[tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
                        for table in ("room_members", "room_participants", "room_dismissals")]

        _rerun(db_path)
        first = rows()
        _rerun(db_path)
        assert rows() == first

    def test_it_runs_once(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
        db.init_db(db_path)  # the marker is already set
        with db.get_db(db_path) as conn:
            assert not db.is_room_member(conn, room.token, "bob")


class TestTheRestoreBringsNobodyBack:
    """Each of these starts as a hide the restore would otherwise act on."""

    def _absent(self, path, token):
        _rerun(path)
        with db.get_db(path) as conn:
            assert not db.is_room_member(conn, token, "bob")

    def test_someone_who_hid_it_and_left_the_talk_conversation(self, db_path, config):  # noqa: F811
        with db.get_db(db_path) as conn:
            token = _talk_group(conn, config)
            _old_hide(conn, token, "bob")
            # The departure is recorded; no fresh roster has taken the handle.
            db.sync_room_roster(conn, room_token=token, surface="talk", present=["alice"])
        self._absent(db_path, token)

    def test_someone_who_left_the_talk_conversation_of_a_promoted_room(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _sync_talk_roster(conn, config, "talkref1", [ALICE, BOB, BOT])
            _old_hide(conn, room.token, "bob")
            db.sync_room_roster(conn, room_token=room.token, surface="talk",
                                present=["alice"])
        self._absent(db_path, room.token)

    def test_someone_dropped_from_the_room(self, db_path, config):  # noqa: F811
        """The dismissal outlives a departure; the handle does not."""
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            db.drop_web_room_member(conn, room.token, "bob")
            assert db.is_room_dismissed(conn, room.token, "bob")
        self._absent(db_path, room.token)

    def test_a_handle_with_no_dismissal(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            db.undismiss_room(conn, room.token, "bob")
        self._absent(db_path, room.token)

    def test_a_talk_room_with_no_record_of_them_on_its_roster(self, db_path, config):  # noqa: F811
        with db.get_db(db_path) as conn:
            token = _talk_group(conn, config)
            _old_hide(conn, token, "bob")
            conn.execute("DELETE FROM room_participants WHERE user_id = 'bob'")
        self._absent(db_path, token)

    def test_a_promoted_room_with_no_record_of_them(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            conn.execute("DELETE FROM room_participants WHERE user_id = 'bob'")
        self._absent(db_path, room.token)

    def test_a_talk_room_whose_roster_was_never_read(self, db_path, config):  # noqa: F811
        """A present row there is a backfill from their old messages."""
        with db.get_db(db_path) as conn:
            token = _talk_group(conn, config)
            _old_hide(conn, token, "bob")
            conn.execute("DELETE FROM room_epochs WHERE room_token = ?", (token,))
            conn.execute("INSERT INTO room_epochs (room_token, epoch, reason) "
                         "VALUES (?, 0, 'pending:talk')", (token,))
        self._absent(db_path, token)

    def test_a_room_that_is_not_talk_backed(self, db_path):  # noqa: F811
        room = _shared_room(db_path)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
        self._absent(db_path, room.token)

    def test_a_group_room_whose_group_removed_them(self, db_path, config):  # noqa: F811
        room = _promoted(db_path, config)
        with db.get_db(db_path) as conn:
            _old_hide(conn, room.token, "bob")
            conn.execute("UPDATE rooms SET membership_source = 'group', group_id = 'none' "
                         "WHERE token = ?", (room.token,))
        self._absent(db_path, room.token)


@pytest.mark.parametrize("tag", [upgrade.read_floor(upgrade.FLOOR_FILE), "v0.59.0"])
def test_the_restore_lands_on_the_first_boot_of_an_upgrade(tmp_path, caplog, tag):
    schema = _schema_at(tag)
    if schema is None:
        pytest.skip(f"{tag} does not resolve in this clone")
    path = tmp_path / "istota.db"
    conn = sqlite3.connect(path)
    conn.executescript(schema)
    has_participants = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'room_participants'").fetchone()
    # An install of that release ran this on its own first boot.
    conn.execute("CREATE TABLE IF NOT EXISTS _migration_state (name TEXT PRIMARY KEY, "
                 "applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO _migration_state (name) VALUES ('room_members_v1')")
    for token, origin in (("web-room", "web"), ("grp", "talk")):
        conn.execute("INSERT INTO rooms (token, user_id, name, origin) "
                     "VALUES (?, 'alice', 'Family', ?)", (token, origin))
        conn.execute("INSERT INTO room_bindings (room_token, surface, surface_ref) "
                     "VALUES (?, 'talk', ?)", (token, f"ref-{token}"))
        conn.execute("INSERT INTO room_members (room_token, user_id) VALUES (?, 'alice')",
                     (token,))
        for user in ("alice", "bob"):
            conn.execute("INSERT INTO web_chat_rooms (user_id, token, name) "
                         "VALUES (?, ?, 'Family')", (user, token))
        conn.execute("INSERT INTO room_dismissals (room_token, user_id) VALUES (?, 'bob')",
                     (token,))
        if has_participants:
            conn.execute(
                "INSERT INTO room_participants (room_token, surface, surface_ref, user_id, "
                "kind, left_at) VALUES (?, ?, 'bob', 'bob', 'principal', datetime('now'))",
                (token, "web" if origin == "web" else "talk"))
    conn.commit()
    conn.close()

    db.init_db(path)

    assert "hidden room member restore failed" not in caplog.text
    with db.get_db(path) as conn:
        assert conn.execute("SELECT 1 FROM _migration_state "
                            "WHERE name = 'hidden_room_members_v1'").fetchone()
        # The floor's schema records nobody's presence, so nothing says how bob
        # was in the room; alice made it and is a member either way.
        assert is_current_member(conn, "web-room", "bob") is bool(has_participants)
        assert is_current_member(conn, "web-room", "alice")
        assert db.is_room_dismissed(conn, "web-room", "bob")
        assert not db.is_room_member(conn, "grp", "bob")


# ---------------------------------------------------------------------------
# The migration to one archive per person
# ---------------------------------------------------------------------------


def _archive_rows(path):
    with db.get_db(path) as conn:
        return (
            {r["token"]: r["archived"] for r in conn.execute("SELECT token, archived FROM rooms")},
            {(r["room_token"], r["user_id"], r["dismissed_at"]) for r in conn.execute(
                "SELECT room_token, user_id, dismissed_at FROM room_dismissals")},
            {(r["token"], r["user_id"]): r["archived"] for r in conn.execute(
                "SELECT token, user_id, archived FROM web_chat_rooms")},
        )


@pytest.mark.parametrize("tag", [upgrade.read_floor(upgrade.FLOOR_FILE), "v0.59.0"])
def test_an_upgrade_turns_global_archives_into_the_creators_own(tmp_path, caplog, tag):
    schema = _schema_at(tag)
    if schema is None:
        pytest.skip(f"{tag} does not resolve in this clone")
    path = tmp_path / "istota.db"
    conn = sqlite3.connect(path)
    conn.executescript(schema)
    # token: origin, binding, rooms.archived, members
    rooms = {
        "web-shared": ("web", None, 1, ("alice", "bob")),
        "web-promoted": ("web", "talk", 1, ("alice",)),
        "web-left": ("web", None, 1, ("bob",)),
        "web-on-whatsapp": ("web", "whatsapp", 1, ("alice",)),
        "wa-group": ("whatsapp", "whatsapp", 1, ("alice", "bob")),
        "orphaned-talk": ("talk", "talk", 1, ("alice",)),
        "live": ("web", None, 0, ("alice", "bob")),
    }
    # (token, user): the handle's own flag before the upgrade
    handles = {
        ("web-shared", "alice"): 1, ("web-shared", "bob"): 0,
        ("live", "alice"): 1,  # stale: nothing says alice hid it
        ("live", "bob"): 0,    # stale: bob did hide it
    }
    conn.execute("CREATE TABLE IF NOT EXISTS _migration_state (name TEXT PRIMARY KEY, "
                 "applied_at TEXT NOT NULL DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO _migration_state (name) VALUES ('room_members_v1')")
    for token, (origin, surface, archived, members) in rooms.items():
        conn.execute("INSERT INTO rooms (token, user_id, name, origin, archived) "
                     "VALUES (?, 'alice', 'Plans', ?, ?)", (token, origin, archived))
        if surface:
            conn.execute("INSERT INTO room_bindings (room_token, surface, surface_ref) "
                         "VALUES (?, ?, ?)", (token, surface, f"ref-{token}"))
        for user in members:
            conn.execute("INSERT INTO room_members (room_token, user_id) VALUES (?, ?)",
                         (token, user))
    for (token, user), archived in handles.items():
        conn.execute("INSERT INTO web_chat_rooms (user_id, token, name, archived) "
                     "VALUES (?, ?, 'Plans', ?)", (user, token, archived))
    conn.execute("INSERT INTO room_dismissals (room_token, user_id, dismissed_at) "
                 "VALUES ('live', 'bob', '2026-01-02 03:04:05')")
    conn.commit()
    conn.close()

    db.init_db(path)

    registry, dismissals, flags = first = _archive_rows(path)
    assert registry == {
        "web-shared": 0, "web-promoted": 0, "web-left": 0, "live": 0,
        # A dead room stays dead: the bot is not on its surface.
        "web-on-whatsapp": 1, "wa-group": 1, "orphaned-talk": 1,
    }
    assert {(token, user) for token, user, _ in dismissals} == {
        ("web-shared", "alice"), ("web-promoted", "alice"), ("live", "bob"),
    }
    assert ("live", "bob", "2026-01-02 03:04:05") in dismissals
    assert flags == {
        ("web-shared", "alice"): 1, ("web-shared", "bob"): 0,
        ("live", "alice"): 0, ("live", "bob"): 1,
    }
    with db.get_db(path) as conn:
        assert "web-shared" in {r.token for r in db.list_member_rooms(conn, "bob")}
        assert conn.execute("SELECT 1 FROM _migration_state "
                            "WHERE name = 'archived_rooms_per_user_v1'").fetchone()
        # Again from the start, as after a run that failed before the marker.
        conn.execute("DELETE FROM _migration_state WHERE name = 'archived_rooms_per_user_v1'")
    db.init_db(path)
    assert _archive_rows(path) == first
    assert "archived rooms per person migration failed" not in caplog.text


def test_a_failed_archive_migration_runs_again(db_path, caplog):  # noqa: F811
    room = _shared_room(db_path)
    with db.get_db(db_path) as conn:
        db.set_room_archived(conn, room.token, True)
        conn.execute("DELETE FROM _migration_state WHERE name = 'archived_rooms_per_user_v1'")
        conn.execute("ALTER TABLE room_dismissals RENAME TO gone")
        db._migrate_archived_rooms_per_user(conn)
        assert "archived rooms per person migration failed" in caplog.text
        assert db.get_room(conn, room.token).archived
        conn.execute("ALTER TABLE gone RENAME TO room_dismissals")
        db._migrate_archived_rooms_per_user(conn)
        assert not db.get_room(conn, room.token).archived
        # Once it has succeeded the flag means a dead room and is left alone.
        db.set_room_archived(conn, room.token, True)
        db._migrate_archived_rooms_per_user(conn)
        assert db.get_room(conn, room.token).archived
