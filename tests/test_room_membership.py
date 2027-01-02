"""ISSUE-134 — per-user room membership.

The unified room registry used to key a room to a single `user_id` (`rooms`
PK = token, `web_chat_rooms` UNIQUE token), so a group Talk room (bot + 2+
humans) surfaced in the web room list for exactly one arbitrary participant and
was invisible to the rest. These tests pin the membership model: a room is
shared (one token, one transcript) but *membership* is many-to-many, so every
participant sees it and each gets their own web handle.
"""

import pytest

from istota import db
from istota.config import Config


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


@pytest.fixture
def web_config(db_path):
    from istota.webui import app as web_app

    web_app._config = Config()
    web_app._config.db_path = db_path
    return web_app._config


class TestMembershipPrimitives:
    def test_register_room_makes_registering_user_a_member(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk", name="#x")
            assert db.is_room_member(conn, "tok", "alice")
            assert db.list_room_members(conn, "tok") == ["alice"]

    def test_add_remove_member_idempotent(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk")
            db.add_room_member(conn, "tok", "bob")
            db.add_room_member(conn, "tok", "bob")  # idempotent
            assert sorted(db.list_room_members(conn, "tok")) == ["alice", "bob"]
            db.remove_room_member(conn, "tok", "bob")
            assert db.list_room_members(conn, "tok") == ["alice"]
            assert not db.is_room_member(conn, "tok", "bob")

    def test_list_member_rooms_joins_membership_and_filters_archived(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "live", "alice", origin="talk", name="#live")
            db.register_room(conn, "gone", "alice", origin="talk", name="#gone")
            db.add_room_member(conn, "live", "bob")
            db.set_room_archived(conn, "gone", True)
            # alice sees both registry rows but gone is archived
            assert {r.token for r in db.list_member_rooms(conn, "alice")} == {"live"}
            # bob is only a member of live
            assert {r.token for r in db.list_member_rooms(conn, "bob")} == {"live"}
            # a non-member sees nothing
            assert db.list_member_rooms(conn, "carol") == []


def _stamp_room(conn, token: str, ts: str) -> None:
    conn.execute("UPDATE rooms SET created_at = ? WHERE token = ?", (ts, token))


def _stamp_message(conn, msg_id: int, ts: str) -> None:
    conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (ts, msg_id))


class TestActivityOrdering:
    """The sidebar orders rooms by latest activity, newest first. Activity is
    the newest row in the canonical `messages` store; a room that has never
    been spoken in falls back to its own creation time, so a brand-new room
    still sorts above a stale one."""

    def test_ordered_by_newest_message_first(self, db_path):
        with db.get_db(db_path) as conn:
            for token in ("first", "second", "third"):
                db.register_room(conn, token, "alice", origin="web", name=token)
            # Creation order is the reverse of the activity order below, so a
            # pass would be impossible under the old created_at ASC ordering.
            _stamp_room(conn, "first", "2026-01-01 00:00:00")
            _stamp_room(conn, "second", "2026-01-02 00:00:00")
            _stamp_room(conn, "third", "2026-01-03 00:00:00")
            for token, ts in (
                ("first", "2026-03-01 12:00:00"),
                ("second", "2026-02-01 12:00:00"),
                ("third", "2026-01-15 12:00:00"),
            ):
                mid = db.add_message(
                    conn, token, role="user", body="hi", origin_surface="web",
                )
                _stamp_message(conn, mid, ts)
            rooms = db.list_member_rooms(conn, "alice")
            assert [r.token for r in rooms] == ["first", "second", "third"]
            assert rooms[0].last_activity == "2026-03-01 12:00:00"

    def test_silent_room_falls_back_to_creation_time(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "talkative", "alice", origin="web", name="a")
            db.register_room(conn, "silent", "alice", origin="web", name="b")
            _stamp_room(conn, "talkative", "2026-01-01 00:00:00")
            # Created after the other room's only message, so it sorts on top.
            _stamp_room(conn, "silent", "2026-02-01 00:00:00")
            mid = db.add_message(
                conn, "talkative", role="user", body="hi", origin_surface="web",
            )
            _stamp_message(conn, mid, "2026-01-10 00:00:00")
            rooms = db.list_member_rooms(conn, "alice")
            assert [r.token for r in rooms] == ["silent", "talkative"]
            assert rooms[0].last_activity == "2026-02-01 00:00:00"

    def test_a_new_message_moves_a_room_to_the_top(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "quiet", "alice", origin="web", name="a")
            db.register_room(conn, "busy", "alice", origin="web", name="b")
            _stamp_room(conn, "quiet", "2026-01-01 00:00:00")
            _stamp_room(conn, "busy", "2026-01-02 00:00:00")
            assert [r.token for r in db.list_member_rooms(conn, "alice")] == [
                "busy", "quiet",
            ]
            mid = db.add_message(
                conn, "quiet", role="assistant", body="yo", origin_surface="web",
            )
            _stamp_message(conn, mid, "2026-01-03 00:00:00")
            assert [r.token for r in db.list_member_rooms(conn, "alice")] == [
                "quiet", "busy",
            ]

    def test_another_members_room_is_not_counted_as_activity(self, db_path):
        """`messages` is global; the subquery must be token-scoped or every
        room would inherit the whole store's newest timestamp."""
        with db.get_db(db_path) as conn:
            db.register_room(conn, "mine", "alice", origin="web", name="a")
            db.register_room(conn, "theirs", "bob", origin="web", name="b")
            _stamp_room(conn, "mine", "2026-01-01 00:00:00")
            mid = db.add_message(
                conn, "theirs", role="user", body="hi", origin_surface="web",
            )
            _stamp_message(conn, mid, "2026-06-01 00:00:00")
            rooms = db.list_member_rooms(conn, "alice")
            assert [r.token for r in rooms] == ["mine"]
            assert rooms[0].last_activity == "2026-01-01 00:00:00"


class TestSharedTalkRoomVisibleToAllMembers:
    def test_shared_room_second_human_sees_room(self, web_config, db_path):
        """The shared-room bug: erin registered the room first; dave's later
        turns must still make him a member and surface the room in his web list.
        """
        from istota.webui import app as web_app
        from istota.transport.ingest import record_inbound

        with db.get_db(db_path) as conn:
            # erin is first into the group Talk room — she registers it.
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            db.add_room_binding(conn, "r77", "talk", "r77")
            # dave later sends into the already-registered room.
            _inbound = record_inbound(
                conn,
                web_config,
                surface="talk",
                surface_ref="r77",
                user_id="dave",
                text="hi",
                source_type="talk",
                channel_name="#team",
                # Two members make the room shared (multiplayer Stage 7), so
                # only a turn addressed to the bot gets a task in it.
                addressed_to_bot=True,
            )
            room_token, task_id = _inbound.room_token, _inbound.task_id
            assert room_token == "r77"
            assert task_id is not None

        # Both humans now see #team in their own web room list.
        erin_rooms = {r["token"] for r in web_app._chat_list_rooms("erin")}
        dave_rooms = {r["token"] for r in web_app._chat_list_rooms("dave")}
        assert "r77" in erin_rooms
        assert "r77" in dave_rooms

    def test_each_member_gets_their_own_web_handle(self, web_config, db_path):
        from istota.webui import app as web_app

        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            db.add_room_member(conn, "r77", "dave")

        web_app._chat_list_rooms("erin")
        web_app._chat_list_rooms("dave")
        with db.get_db(db_path) as conn:
            rows = conn.execute(
                "SELECT user_id FROM web_chat_rooms WHERE token = 'r77' ORDER BY user_id"
            ).fetchall()
        owners = [r["user_id"] for r in rows]
        assert owners == ["dave", "erin"]

    def test_ensure_web_chat_handle_is_user_scoped(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            h1 = db.ensure_web_chat_handle(conn, "erin", "r77", "#team")
            h2 = db.ensure_web_chat_handle(conn, "dave", "r77", "#team")
            assert h1.user_id == "erin"
            assert h2.user_id == "dave"
            assert h1.id != h2.id
            assert h1.token == h2.token == "r77"


class TestPerUserHideDoesNotAffectOthers:
    def test_talk_room_delete_only_removes_requesters_membership(
        self, web_config, db_path
    ):
        from istota.webui import app as web_app

        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            db.add_room_binding(conn, "r77", "talk", "r77")
            db.add_room_member(conn, "r77", "dave")
        # dave opens it in web (mints his handle), then deletes it from web.
        rooms = web_app._chat_list_rooms("dave")
        rid = next(r["id"] for r in rooms if r["token"] == "r77")
        assert web_app._chat_delete_room("dave", rid) == "ok"

        # dave no longer sees it; erin still does; the room/transcript live.
        assert "r77" not in {r["token"] for r in web_app._chat_list_rooms("dave")}
        assert "r77" in {r["token"] for r in web_app._chat_list_rooms("erin")}
        with db.get_db(db_path) as conn:
            assert db.get_room(conn, "r77") is not None
            assert db.get_room(conn, "r77").archived is False

    def test_web_hide_writes_tombstone_surviving_poll_re_add(
        self, web_config, db_path
    ):
        """Hiding an imported room writes a dismissal tombstone, so the poll's
        membership re-seed can't resurface it (only re-engagement does)."""
        from istota.webui import app as web_app

        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "dave", origin="talk", name="#team")
            db.add_room_binding(conn, "r77", "talk", "r77")
        rooms = web_app._chat_list_rooms("dave")
        rid = next(r["id"] for r in rooms if r["token"] == "r77")
        assert web_app._chat_delete_room("dave", rid) == "ok"
        with db.get_db(db_path) as conn:
            assert db.is_room_dismissed(conn, "r77", "dave")
            db.add_room_member(conn, "r77", "dave")  # poll re-seed
        assert "r77" not in {r["token"] for r in web_app._chat_list_rooms("dave")}


class TestRemovalNamesWhatTheDeleteDoes:
    """`removal` in the room payloads is what `_chat_delete_room` would do for
    the caller, so the settings dialog does not promise a deletion (#1365)."""

    @pytest.fixture
    def rooms(self, web_config, db_path):
        with db.get_db(db_path) as conn:
            db.create_web_chat_room(conn, "erin", "solo")
            shared = db.create_web_chat_room(conn, "erin", "shared")
            db.add_web_room_member(conn, shared.token, "dave", display_name="Dave")
            promoted = db.create_web_chat_room(conn, "erin", "promoted")
            db.add_room_binding(conn, promoted.token, "talk", "t1")
            db.register_room(conn, "t2", "erin", origin="talk", name="imported")
            db.add_room_member(conn, "t2", "dave")
        return web_config

    @staticmethod
    def _listed(username):
        from istota.webui import app as web_app

        return {r["name"]: r for r in web_app._chat_list_rooms(username)}

    def test_each_room_names_its_action(self, rooms):
        erin, dave = self._listed("erin"), self._listed("dave")
        assert {name: r["removal"] for name, r in erin.items()} == {
            "solo": "delete", "shared": "delete", "promoted": "hide", "imported": "hide",
        }
        assert {name: r["removal"] for name, r in dave.items()} == {
            "shared": "leave", "imported": "hide",
        }

    def test_the_stream_snapshot_and_a_new_room_carry_it(self, rooms):
        from istota.webui import app as web_app

        for username in ("erin", "dave"):
            listed = {r["token"]: r["removal"] for r in self._listed(username).values()}
            snapshot = web_app._room_snapshot(username)
            assert {token: r["removal"] for token, r in snapshot.items()} == listed
        assert web_app._chat_create_room("erin", "fresh")["removal"] == "delete"

    def test_the_patch_and_promote_answers_carry_it(self, rooms):
        # The client merges both into the open settings dialog.
        from istota.webui import app as web_app

        shared = self._listed("dave")["shared"]
        patched = web_app._chat_update_room("dave", shared["id"], None, None, color="teal")
        assert patched["removal"] == "leave"
        promoted = self._listed("erin")["promoted"]
        answer = web_app._promoted_room_dict(promoted["id"], promoted["token"], "t1")
        assert answer["removal"] == "hide"

    @pytest.mark.parametrize("username, name", [
        ("erin", "solo"), ("erin", "shared"), ("erin", "promoted"),
        ("dave", "shared"), ("dave", "imported"),
    ])
    def test_the_delete_does_what_was_named(self, rooms, db_path, username, name):
        from istota.webui import app as web_app

        room = self._listed(username)[name]
        assert web_app._chat_delete_room(username, room["id"]) == "ok"
        with db.get_db(db_path) as conn:
            exists = db.get_room(conn, room["token"]) is not None
            hidden = db.is_room_dismissed(conn, room["token"], username)
        did = "delete" if not exists else "hide" if hidden else "leave"
        assert did == room["removal"]


class TestHideTombstone:
    """The per-user dismissal tombstone. The poll-time Talk-room registration
    backfill re-adds membership for every participant, so a hide can't rely on
    the dropped `room_members` row alone — `list_member_rooms` must also honor a
    tombstone, cleared only by the user's own re-engagement."""

    def test_dismiss_excludes_from_member_rooms_even_while_member(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk", name="#x")
            assert {r.token for r in db.list_member_rooms(conn, "alice")} == {"tok"}
            db.dismiss_room(conn, "tok", "alice")
            # Still a member, but hidden by the tombstone.
            assert db.is_room_member(conn, "tok", "alice")
            assert db.is_room_dismissed(conn, "tok", "alice")
            assert db.list_member_rooms(conn, "alice") == []

    def test_undismiss_restores(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk", name="#x")
            db.dismiss_room(conn, "tok", "alice")
            db.undismiss_room(conn, "tok", "alice")
            assert not db.is_room_dismissed(conn, "tok", "alice")
            assert {r.token for r in db.list_member_rooms(conn, "alice")} == {"tok"}

    def test_dismiss_is_per_user(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk", name="#x")
            db.add_room_member(conn, "tok", "bob")
            db.dismiss_room(conn, "tok", "alice")
            # alice hidden, bob unaffected.
            assert db.list_member_rooms(conn, "alice") == []
            assert {r.token for r in db.list_member_rooms(conn, "bob")} == {"tok"}

    def test_tombstone_survives_membership_re_add(self, db_path):
        """The core guarantee: re-adding membership (what the poll backfill does
        every cycle) does NOT resurrect a hidden room — only undismiss does."""
        with db.get_db(db_path) as conn:
            db.register_room(conn, "tok", "alice", origin="talk", name="#x")
            db.dismiss_room(conn, "tok", "alice")
            db.add_room_member(conn, "tok", "alice")  # poll re-seed
            assert db.list_member_rooms(conn, "alice") == []


class TestReviewFixes:
    """Edge cases surfaced by the Mulder/Scully review of the membership change."""

    def test_inbound_unarchives_a_rejoined_talk_room(self, web_config, db_path):
        from istota.transport.ingest import record_inbound

        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            db.set_room_archived(conn, "r77", True)  # bot was removed from NC
            # bot is re-added; erin messages again
            record_inbound(
                conn, web_config, surface="talk", surface_ref="r77",
                user_id="erin", text="back?", channel_name="#team",
            )
            assert db.get_room(conn, "r77").archived is False

    def test_rehidden_then_readded_room_not_reported_archived(
        self, web_config, db_path
    ):
        from istota.webui import app as web_app
        from istota.transport.ingest import record_inbound

        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk", name="#team")
            db.add_room_binding(conn, "r77", "talk", "r77")
            db.add_room_member(conn, "r77", "dave")
        # dave opens it, then hides (deletes from web).
        rooms = web_app._chat_list_rooms("dave")
        rid = next(r["id"] for r in rooms if r["token"] == "r77")
        web_app._chat_delete_room("dave", rid)
        assert "r77" not in {r["token"] for r in web_app._chat_list_rooms("dave")}
        # dave messages the room again → re-added as a member.
        with db.get_db(db_path) as conn:
            record_inbound(
                conn, web_config, surface="talk", surface_ref="r77",
                user_id="dave", text="hi again", channel_name="#team",
            )
        listed = {r["token"]: r for r in web_app._chat_list_rooms("dave")}
        assert "r77" in listed
        assert listed["r77"]["archived"] is False  # stale flag cleared

    def test_hard_delete_removes_all_participant_handles_no_empty_list(
        self, web_config, db_path
    ):
        from istota.webui import app as web_app

        with db.get_db(db_path) as conn:
            # A web-origin room carol created, that bob also became a member of
            # (as happens after an "Also open in Talk" promote + a second poster).
            room = db.create_web_chat_room(conn, "carol", "Shared")
            token = room.token
            db.add_room_member(conn, token, "bob")
        # bob lists it → mints his own handle.
        web_app._chat_list_rooms("bob")
        with db.get_db(db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) c FROM web_chat_rooms WHERE token = ?", (token,)
            ).fetchone()["c"] == 2
            # carol hard-deletes the room.
            db.get_web_chat_room_by_token(conn, token)
        carol_room_id = next(
            r["id"] for r in web_app._chat_list_rooms("carol") if r["token"] == token
        )
        assert web_app._chat_delete_room("carol", carol_room_id) == "ok"
        with db.get_db(db_path) as conn:
            # no orphan handle left for bob pointing at the dead token
            assert conn.execute(
                "SELECT COUNT(*) c FROM web_chat_rooms WHERE token = ?", (token,)
            ).fetchone()["c"] == 0
        # bob still gets a usable (non-empty) room list with a default room.
        bob_rooms = web_app._chat_list_rooms("bob")
        assert bob_rooms
        assert token not in {r["token"] for r in bob_rooms}


class TestMembershipBackfillMigration:
    def test_backfill_makes_every_talk_sender_a_member(self, db_path):
        with db.get_db(db_path) as conn:
            # A group Talk room registered (arbitrarily) under erin, no members.
            conn.execute(
                "INSERT INTO rooms (token, user_id, name, origin) "
                "VALUES ('r77', 'erin', '#team', 'talk')"
            )
            # Two distinct talk senders in the room's task history.
            for uid in ("erin", "dave", "dave"):
                conn.execute(
                    "INSERT INTO tasks (status, source_type, user_id, prompt, "
                    "conversation_token) VALUES ('completed', 'talk', ?, 'x', 'r77')",
                    (uid,),
                )
            # A web room for carol.
            conn.execute(
                "INSERT INTO web_chat_rooms (user_id, token, name) "
                "VALUES ('carol', 'web-carol-1', 'Ideas')"
            )
            conn.execute(
                "INSERT INTO rooms (token, user_id, name, origin) "
                "VALUES ('web-carol-1', 'carol', 'Ideas', 'web')"
            )
            # Reset the membership state so the backfill re-runs from scratch.
            conn.execute("DELETE FROM room_members")
            conn.execute("DELETE FROM _migration_state WHERE name = 'room_members_v1'")

            db._migrate_room_members(conn)

            assert sorted(db.list_room_members(conn, "r77")) == ["dave", "erin"]
            assert db.list_room_members(conn, "web-carol-1") == ["carol"]


class TestSetRoomArchivedFor:
    """The one writer of a person's archive: the tombstone and the handle flag."""

    @staticmethod
    def _room(conn):
        room = db.create_web_chat_room(conn, "alice", "plans")
        db.add_web_room_member(conn, room.token, "bob")
        db.ensure_web_chat_handle(conn, "bob", room.token, "plans")
        return room.token

    @staticmethod
    def _flags(conn):
        return {(r["user_id"], r["token"]): bool(r["archived"]) for r in conn.execute(
            "SELECT user_id, token, archived FROM web_chat_rooms")}

    def test_it_writes_both_places_for_one_person(self, db_path):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
            for archived in (True, False):
                assert db.set_room_archived_for(conn, token, "alice", archived) is True
                assert db.is_room_dismissed(conn, token, "alice") is archived
                assert not db.is_room_dismissed(conn, token, "bob")
                assert self._flags(conn) == {("alice", token): archived, ("bob", token): False}

    def test_a_retired_token_names_the_same_room(self, db_path):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
            conn.execute("INSERT INTO room_token_migration (old_token, new_token, migrated_at) "
                         "VALUES ('old-name', ?, '2026-01-01')", (token,))
            # A handle the relocation did not rename.
            conn.execute("UPDATE web_chat_rooms SET token = 'old-name' WHERE user_id = 'alice'")
            assert db.set_room_archived_for(conn, "old-name", "alice", True)
            assert db.is_room_dismissed(conn, token, "alice")
            assert self._flags(conn)[("alice", "old-name")]

    def test_archiving_twice_keeps_the_first_date(self, db_path):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
            db.set_room_archived_for(conn, token, "alice", True)
            conn.execute("UPDATE room_dismissals SET dismissed_at = '2026-01-02 03:04:05'")
            assert db.set_room_archived_for(conn, token, "alice", True) is False
            assert conn.execute(
                "SELECT dismissed_at FROM room_dismissals").fetchone()[0] == "2026-01-02 03:04:05"

    def test_only_a_real_unarchive_reads_the_room(self, db_path):
        with db.get_db(db_path) as conn:
            token = self._room(conn)

            def say():
                return db.add_message(conn, token, role="assistant", body="x", origin_surface="web")

            first = say()
            db.set_room_read_state(conn, token, "web", first, "alice")
            db.set_room_read_state(conn, token, "web", first, "bob")
            say()
            assert db.set_room_archived_for(conn, token, "alice", False) is False
            assert db.count_unread_messages(conn, token, "web", "alice") == 1

            db.set_room_archived_for(conn, token, "alice", True)
            newest = say()
            assert db.get_room_read_state(conn, token, "web", "alice") == first
            db.set_room_archived_for(conn, token, "alice", False)
            assert db.get_room_read_state(conn, token, "web", "alice") == newest
            assert db.get_room_read_state(conn, token, "web", "bob") == first

    def test_a_handle_made_later_agrees_with_the_archive(self, db_path):
        with db.get_db(db_path) as conn:
            token = db.register_room(conn, None, "alice", origin="talk", name="plans").token
            db.add_room_member(conn, token, "bob")
            db.set_room_archived_for(conn, token, "alice", True)
            assert db.ensure_web_chat_handle(conn, "alice", token, "plans").archived is True
            assert db.ensure_web_chat_handle(conn, "bob", token, "plans").archived is False


class TestLegacySchemaMigration:
    """The risky half: existing prod DBs carry the legacy single-owner shape
    (web_chat_rooms UNIQUE(token), read_state PK without user_id). These exercise
    the in-place rebuilds against that shape, not a fresh schema."""

    def test_web_chat_rooms_rebuilt_to_per_user_unique_preserving_ids(self, tmp_path):
        import sqlite3

        conn = sqlite3.connect(tmp_path / "legacy.db")
        conn.row_factory = sqlite3.Row
        conn.executescript(
            "CREATE TABLE web_chat_rooms ("
            " id INTEGER PRIMARY KEY, user_id TEXT NOT NULL,"
            " token TEXT NOT NULL UNIQUE, name TEXT NOT NULL,"
            " archived INTEGER NOT NULL DEFAULT 0,"
            " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
            " updated_at TEXT NOT NULL DEFAULT (datetime('now')));"
            "INSERT INTO web_chat_rooms (id, user_id, token, name)"
            " VALUES (5, 'erin', 'r77', '#team');"
        )
        db._migrate_web_chat_rooms_peruser(conn)
        # id preserved (a live frontend room id stays valid)
        assert conn.execute(
            "SELECT id FROM web_chat_rooms WHERE token='r77'"
        ).fetchone()["id"] == 5
        # a second participant can now hold a handle for the same Talk token
        conn.execute(
            "INSERT INTO web_chat_rooms (user_id, token, name) "
            "VALUES ('dave', 'r77', '#team')"
        )
        assert conn.execute(
            "SELECT COUNT(*) c FROM web_chat_rooms WHERE token='r77'"
        ).fetchone()["c"] == 2
        # idempotent: a second pass is a no-op (no exception, table intact)
        db._migrate_web_chat_rooms_peruser(conn)
        assert conn.execute(
            "SELECT COUNT(*) c FROM web_chat_rooms WHERE token='r77'"
        ).fetchone()["c"] == 2
        conn.close()

    def test_read_state_rebuilt_with_user_id(self, tmp_path):
        import sqlite3

        conn = sqlite3.connect(tmp_path / "legacy.db")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE room_read_state ("
            " room_token TEXT NOT NULL, surface TEXT NOT NULL,"
            " last_read_message_id INTEGER NOT NULL DEFAULT 0,"
            " PRIMARY KEY (room_token, surface))"
        )
        db._migrate_room_read_state_peruser(conn)
        sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='room_read_state'"
        ).fetchone()[0]
        assert "user_id" in sql
        # idempotent
        db._migrate_room_read_state_peruser(conn)
        conn.close()


class TestWebChatRoomsPerUserUnique:
    def test_two_users_one_token_both_handles_persist(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, "r77", "erin", origin="talk")
            db.ensure_web_chat_handle(conn, "erin", "r77", "#team")
            db.ensure_web_chat_handle(conn, "dave", "r77", "#team")
            count = conn.execute(
                "SELECT COUNT(*) c FROM web_chat_rooms WHERE token = 'r77'"
            ).fetchone()["c"]
            assert count == 2
