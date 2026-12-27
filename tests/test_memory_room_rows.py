"""A room turn stored as one row that two namespaces read.

`memory_chunks.user_id` is a row's first namespace and `room_namespace` the room
that reads it too. The rows here are made by hand, so each reader is held to the
rule on its own, whatever wrote the row.
"""
import json
import sqlite3
from unittest.mock import patch

import pytest

from istota import db, user_profiles
from istota.maintenance import removal_archive
from istota.memory import search as memory_search
from istota.memory.search import (
    _content_hash,
    _delete_source_chunks,
    _is_indexed,
    _serialize_embedding,
    channel_chunk_tokens,
    cleanup_old_chunks,
    delete_room_chunks,
    delete_turn_chunks,
    enable_vec_extension,
    ensure_vec_table,
    forget_deleted_rooms,
    forget_unposted_jobs,
    get_stats,
    purge_program_output,
    release_chunk_ids,
    search,
)
from istota.memory.sleep_cycle import run_channel_memory_maintenance

from .support.rooms import plain_talk_room
from .test_audience_epochs import _cli_search, _config, _front_stage_task
from .test_room_shared_later import UNSHOWN, _own_room, _turn


def add_row(
    conn, namespace, text, *, room=None, source_id="1", chunk_index=0,
    source_type="conversation", **columns,
):
    """One index row, joined to `room` where one is given. Returns its id."""
    row = {
        "user_id": namespace, "room_namespace": room, "source_type": source_type,
        "source_id": str(source_id), "chunk_index": chunk_index, "content": text,
        "content_hash": _content_hash(text), **columns,
    }
    return conn.execute(
        f"INSERT INTO memory_chunks ({', '.join(row)}) "
        f"VALUES ({', '.join('?' for _ in row)})", tuple(row.values()),
    ).lastrowid


def add_joined_turn(conn, user, token, task_id, prompt, result="Noted.", **columns):
    """A user's own turn in a room, in the words `index_conversation` stores."""
    return add_row(
        conn, user, f"User: {prompt} Bot: {result}", room=f"channel:{token}",
        source_id=task_id, **columns,
    )


def read_set(conn, namespace):
    """`(content_hash, source_id)` of what one namespace reads.

    Written out rather than taken from the module under test, and it fails on a
    namespace that reads one text twice.
    """
    rows = conn.execute(
        "SELECT user_id, room_namespace, content_hash, source_id FROM memory_chunks",
    ).fetchall()
    mine = [(r[2], r[3]) for r in rows if namespace in (r[0], r[1])]
    hashes = [text for text, _source in mine]
    assert len(hashes) == len(set(hashes)), f"{namespace} reads one text twice"
    return set(mine)


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as opened:
        yield opened


@pytest.fixture
def no_vec():
    with patch("istota.memory.search.enable_vec_extension", return_value=False):
        yield


def _found(conn, query, namespace, *others):
    return [r.source_id for r in search(
        conn, namespace, query, include_user_ids=list(others), vector=False)]


class TestARoomSharedLater:
    """`db._indexed_for_room` is what still knows a turn's room once retention
    deleted its task. Missing the joined row there gives a shared room more
    than its transcript holds."""

    def _room_with_a_hidden_turn(self, conn, namespace=None):
        token = _own_room(conn)
        shown = _turn(conn, token, "the cottonwood permit is filed", "Noted.")
        hidden = _turn(conn, token, f"cottonwood permit {UNSHOWN}", "Noted.",
                       shown_prompt="the permit again")
        namespace = namespace or token
        add_joined_turn(conn, "alice", namespace, shown, "the cottonwood permit is filed")
        add_joined_turn(conn, "alice", namespace, hidden, f"cottonwood permit {UNSHOWN}")
        db.add_web_room_member(conn, token, "bob")
        conn.execute("DELETE FROM tasks WHERE id IN (?, ?)", (shown, hidden))
        conn.execute("UPDATE messages SET created_at = datetime('now', '-1 day')")
        return token, shown, hidden

    @pytest.mark.parametrize("reader", ["bob", "alice"])
    def test_a_joined_turn_without_its_task_is_cut_to_the_transcript(
        self, config, monkeypatch, reader,
    ):
        with db.get_db(config.db_path) as conn:
            token, _shown, _hidden = self._room_with_a_hidden_turn(conn)
            asking = _front_stage_task(conn, token, user=reader)
        contents = _cli_search(
            monkeypatch, config, reader, token, asking.id, "cottonwood permit")
        assert any("is filed" in c for c in contents)
        assert not any(UNSHOWN in c for c in contents)

    def test_a_joined_turn_under_a_rooms_older_name_is_this_rooms(self, conn):
        token = _own_room(conn)
        conn.execute(
            "INSERT INTO room_token_migration VALUES ('phone-hash', ?, datetime('now'))",
            (token,))
        add_joined_turn(conn, "alice", "phone-hash", 901, "cottonwood")
        add_joined_turn(conn, "alice", "elsewhere", 902, "heronstone")
        assert db._indexed_for_room(conn, token, {901, 902}) == {901}

    def test_the_owners_turn_from_another_room_is_not_this_rooms(self, conn):
        here, there = _own_room(conn, "Here"), _own_room(conn, "There")
        add_joined_turn(conn, "alice", there, 901, "cottonwood")
        add_row(conn, "alice", "cottonwood alone", source_id=902)
        assert db._indexed_for_room(conn, here, {901, 902}) == set()


class TestWhoRecallsAJoinedTurn:
    def test_the_room_and_the_owner_do_and_others_do_not(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            db.add_web_room_member(conn, token, "bob")
            task = _turn(conn, token, "the cottonwood permit", "Noted.")
            add_joined_turn(conn, "alice", token, task, "the cottonwood permit")
            elsewhere = _own_room(conn, "Garden")
            bobs = plain_talk_room(conn, "bob", token="bobs", name="Bob's").canonical

        def contents(user, room):
            return _cli_search(monkeypatch, config, user, room, 1, "cottonwood")

        assert len(contents("bob", token)) == 1
        assert len(contents("alice", token)) == 1
        assert len(contents("alice", elsewhere)) == 1
        assert contents("bob", bobs) == []
        assert contents("carol", bobs) == []

    def test_a_row_with_no_room_stays_its_owners(self, conn, no_vec):
        add_row(conn, "alice", "cottonwood alone", source_id=7)
        assert _found(conn, "cottonwood", "alice", "channel:r") == ["7"]
        assert _found(conn, "cottonwood", "bob", "channel:r") == []

    def test_one_turn_is_counted_once_with_its_room_in_scope(self, conn, no_vec):
        add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        add_row(conn, "channel:r", "a correspondent's cottonwood", source_id=8)
        add_row(conn, "bob", "bob's cottonwood", source_id=9)
        for namespace, others, count in (
            ("alice", [], 1), ("alice", ["channel:r"], 2), ("channel:r", [], 2),
            ("bob", ["channel:r"], 3), ("channel:other", [], 0),
        ):
            stats = get_stats(conn, namespace, others)
            assert stats["total_chunks"] == count, (namespace, others)

    def test_the_two_rows_of_one_text_are_one_hit(self, conn, no_vec):
        """The state a repeated text leaves: the user's row names the first
        turn, the room's own row the second."""
        add_row(conn, "alice", "cottonwood", source_id=7)
        add_row(conn, "channel:r", "cottonwood", source_id=8)
        assert len(_found(conn, "cottonwood", "alice", "channel:r")) == 1
        assert _found(conn, "cottonwood", "channel:r") == ["8"]

    def test_the_vector_search_reads_the_same_rows(self, conn):
        if not enable_vec_extension(conn):
            pytest.skip("sqlite-vec does not load here")
        assert ensure_vec_table(conn)
        embedding = [1.0] + [0.0] * 383
        joined = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        other = add_joined_turn(conn, "bob", "s", 8, "heronstone")
        conn.executemany(
            "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
            [(i, _serialize_embedding(embedding)) for i in (joined, other)])
        conn.commit()
        with patch.object(memory_search, "embed_text", return_value=embedding):
            hits = {
                namespace: [r.chunk_id for r in memory_search._search_vec(
                    conn, namespace, "permit", 5)]
                for namespace in ("alice", "channel:r", "channel:s", "carol")
            }
        assert hits == {
            "alice": [joined], "channel:r": [joined], "channel:s": [other], "carol": [],
        }
        assert get_stats(conn, "channel:r")["vec_chunks"] == 1


class TestTheOtherReaders:
    def test_a_text_is_indexed_for_both_its_readers(self, conn):
        add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        text = "User: cottonwood Bot: Noted."
        assert _is_indexed(conn, "alice", text)
        assert _is_indexed(conn, "channel:r", text)
        assert not _is_indexed(conn, "channel:s", text)
        assert not _is_indexed(conn, "channel:r", "another text")

    def test_the_rooms_with_rows_come_from_both_columns(self, conn):
        add_joined_turn(conn, "alice", "joined", 1, "one")
        add_joined_turn(conn, "alice", "both", 2, "two")
        add_row(conn, "channel:both", "three", source_id=3)
        add_row(conn, "channel:own", "four", source_id=4)
        add_row(conn, "alice", "five", source_id=5)
        assert sorted(channel_chunk_tokens(conn)) == ["both", "joined", "own"]


class TestTheTable:
    def test_a_namespace_reads_a_text_once_through_each_column(self, conn):
        add_joined_turn(conn, "alice", "r", 1, "ok", "Done.")
        add_joined_turn(conn, "alice", "s", 2, "another", "Done.")
        with pytest.raises(sqlite3.IntegrityError, match="room_namespace"):
            add_joined_turn(conn, "bob", "r", 3, "ok", "Done.")
        with pytest.raises(sqlite3.IntegrityError, match="user_id"):
            add_joined_turn(conn, "alice", "t", 4, "ok", "Done.")
        # The second user's row beside it, with no room.
        add_row(conn, "bob", "User: ok Bot: Done.", source_id=3)
        assert len(read_set(conn, "channel:r")) == 1

    def test_joining_a_room_leaves_the_text_index_alone(self, conn, no_vec):
        def fts():
            return conn.execute("SELECT * FROM memory_chunks_fts_data ORDER BY id").fetchall()

        row = add_row(conn, "alice", "cottonwood", source_id=7)
        before = [tuple(r) for r in fts()]
        conn.execute("UPDATE memory_chunks SET room_namespace = 'channel:r' WHERE id = ?", (row,))
        assert [tuple(r) for r in fts()] == before
        assert _found(conn, "cottonwood", "channel:r") == ["7"]

        conn.execute("UPDATE memory_chunks SET content = 'heronstone' WHERE id = ?", (row,))
        assert [tuple(r) for r in fts()] != before
        assert _found(conn, "cottonwood", "alice") == []
        assert _found(conn, "heronstone", "alice") == ["7"]


def rows(conn):
    """Every row as `(user_id, room_namespace, source_id)`."""
    return sorted((tuple(r) for r in conn.execute(
        "SELECT user_id, room_namespace, source_id FROM memory_chunks")), key=str)


@pytest.fixture
def vectors(conn, monkeypatch):
    """The real vector table, with a vector for each row given to `add`."""
    pytest.importorskip("sqlite_vec")
    monkeypatch.setattr(memory_search, "_vec_available", None)
    monkeypatch.setattr(memory_search, "_vec_failure", None)
    assert ensure_vec_table(conn), memory_search._vec_failure

    class Vectors:
        def add(self, *ids):
            conn.executemany(
                "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                [(i, _serialize_embedding([1.0] + [0.0] * 383)) for i in ids])
            conn.commit()

        def ids(self):
            return {r[0] for r in conn.execute("SELECT chunk_id FROM memory_chunks_vec")}

    return Vectors()


class TestReleasingARow:
    """One namespace gives up what it reads; the other reader keeps the row."""

    def test_the_room_gives_up_its_half(self, conn, vectors):
        row = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        vectors.add(row)
        release_chunk_ids(conn, "channel:r", [row])
        assert rows(conn) == [("alice", None, "7")]
        assert _found(conn, "cottonwood", "alice") == ["7"]
        assert _found(conn, "cottonwood", "channel:r") == []
        assert vectors.ids() == {row}

    def test_the_user_gives_up_theirs(self, conn, vectors):
        row = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        vectors.add(row)
        release_chunk_ids(conn, "alice", [row])
        assert rows(conn) == [("channel:r", None, "7")]
        assert _found(conn, "cottonwood", "alice") == []
        assert _found(conn, "cottonwood", "channel:r") == ["7"]
        assert vectors.ids() == {row}

    @pytest.mark.parametrize("order", [("alice", "channel:r"), ("channel:r", "alice")])
    def test_both_halves_released_is_no_row_and_no_vector(self, conn, vectors, order):
        row = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        kept = add_joined_turn(conn, "alice", "r", 8, "heronstone")
        vectors.add(row, kept)
        for namespace in order:
            release_chunk_ids(conn, namespace, [row])
        conn.commit()
        assert rows(conn) == [("alice", "channel:r", "8")]
        assert vectors.ids() == {kept}
        for namespace in order:
            assert _found(conn, "cottonwood", namespace) == []

    @pytest.mark.parametrize("namespace", ["alice", "channel:r"])
    def test_a_row_with_one_reader_goes(self, conn, vectors, namespace):
        row = add_row(conn, namespace, "cottonwood", source_id=7)
        vectors.add(row)
        release_chunk_ids(conn, namespace, [row])
        assert rows(conn) == []
        assert vectors.ids() == set()

    def test_a_text_the_room_already_has_is_not_given_to_it_twice(self, conn, vectors):
        """`UPDATE OR IGNORE` leaves the row under the user, who gave it up."""
        joined = add_row(conn, "alice", "cottonwood", room="channel:r", source_id=7)
        own = add_row(conn, "channel:r", "cottonwood", source_id=8)
        passed_on = add_row(conn, "alice", "heronstone", room="channel:r", source_id=9)
        vectors.add(joined, own, passed_on)
        release_chunk_ids(conn, "alice", [joined, passed_on])
        assert rows(conn) == [("channel:r", None, "8"), ("channel:r", None, "9")]
        assert vectors.ids() == {own, passed_on}
        assert len(read_set(conn, "channel:r")) == 2

    def test_rows_the_namespace_does_not_read_stay(self, conn, no_vec):
        mine = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        others = [
            add_joined_turn(conn, "bob", "r", 8, "heronstone"),
            add_joined_turn(conn, "bob", "s", 9, "cottonwood"),
            add_row(conn, "channel:r", "a correspondent's", source_id=10),
        ]
        release_chunk_ids(conn, "alice", [mine, *others])
        assert rows(conn) == sorted([
            ("channel:r", None, "7"), ("bob", "channel:r", "8"),
            ("bob", "channel:s", "9"), ("channel:r", None, "10"),
        ], key=str)

    @pytest.mark.parametrize("namespace,left", [
        ("alice", ("channel:r", None)), ("channel:r", ("alice", None)),
    ])
    def test_more_rows_than_one_statement_takes(self, conn, no_vec, namespace, left):
        joined = [add_joined_turn(conn, "alice", "r", i, f"turn {i}") for i in range(1200)]
        alone = [add_row(conn, namespace, f"alone {i}", source_id=5000 + i) for i in range(700)]
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 600)
        release_chunk_ids(conn, namespace, [*alone, *joined])
        assert {r[:2] for r in rows(conn)} == {left}
        assert {r[2] for r in rows(conn)} == {str(i) for i in range(1200)}

    def test_the_commit_is_the_callers(self, conn, vectors):
        joined = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        alone = add_row(conn, "alice", "heronstone", source_id=8)
        vectors.add(joined, alone)
        before = rows(conn)
        release_chunk_ids(conn, "alice", [joined, alone])
        assert conn.in_transaction
        conn.rollback()
        assert rows(conn) == before
        assert vectors.ids() == {joined, alone}

    def test_no_rows_is_nothing_to_do(self, conn):
        add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        conn.commit()
        release_chunk_ids(conn, "alice", [])
        assert not conn.in_transaction


OLD = "2026-01-01 00:00:00"


class TestRetention:
    def _old_and_new(self, conn):
        return [
            add_joined_turn(conn, "alice", "r", 1, "an old cottonwood", created_at=OLD),
            add_joined_turn(conn, "alice", "r", 2, "a new cottonwood"),
            add_row(conn, "alice", "an old one alone", source_id=3, created_at=OLD),
            add_row(conn, "channel:r", "a correspondent's old one", source_id=4, created_at=OLD),
        ]

    def test_the_users_expires_first(self, conn, vectors):
        ids = self._old_and_new(conn)
        vectors.add(*ids)
        assert cleanup_old_chunks(conn, "alice", 30) == 2
        assert rows(conn) == sorted([
            ("channel:r", None, "1"), ("alice", "channel:r", "2"), ("channel:r", None, "4"),
        ], key=str)
        assert vectors.ids() == set(ids) - {ids[2]}
        assert not conn.in_transaction

    def test_the_rooms_expires_first(self, conn, vectors):
        ids = self._old_and_new(conn)
        vectors.add(*ids)
        assert cleanup_old_chunks(conn, "channel:r", 30) == 2
        assert rows(conn) == sorted([
            ("alice", None, "1"), ("alice", "channel:r", "2"), ("alice", None, "3"),
        ], key=str)
        assert vectors.ids() == set(ids) - {ids[3]}

    def test_both_expire(self, conn, vectors):
        ids = self._old_and_new(conn)
        vectors.add(*ids)
        assert [cleanup_old_chunks(conn, n, 30) for n in ("alice", "channel:r")] == [2, 2]
        assert rows(conn) == [("alice", "channel:r", "2")]
        assert vectors.ids() == {ids[1]}
        assert cleanup_old_chunks(conn, "alice", 30) == 0

    def test_the_daily_pass_ends_the_rooms_half_only(self, config, conn, no_vec):
        config.channel_sleep_cycle.memory_retention_days = 30
        token = _own_room(conn)
        add_joined_turn(conn, "alice", token, 1, "an old cottonwood", created_at=OLD)
        add_joined_turn(conn, "alice", token, 2, "a new cottonwood")
        assert token in run_channel_memory_maintenance(conn, config)
        assert rows(conn) == sorted([
            ("alice", None, "1"), ("alice", f"channel:{token}", "2")], key=str)


class TestDeletingBySource:
    def test_a_files_rows_go_and_a_joined_source_keeps_its_other_reader(self, conn, vectors):
        file_row = add_row(conn, "alice", "a note", source_type="memory_file", source_id="/f.md")
        joined = add_joined_turn(conn, "alice", "r", 7, "cottonwood")
        vectors.add(file_row, joined)
        assert _delete_source_chunks(conn, "alice", "memory_file", "/f.md") == 1
        assert _delete_source_chunks(conn, "channel:r", "conversation", "7") == 1
        assert _delete_source_chunks(conn, "channel:r", "conversation", "7") == 0
        assert rows(conn) == [("alice", None, "7")]
        assert vectors.ids() == {joined}


class TestJobsASharedRoomWasNotShown:
    def test_only_the_rooms_half_goes(self, config, conn, vectors):
        token = _own_room(conn)
        db.add_web_room_member(conn, token, "bob")

        def job(*, posted):
            ident = db.create_task(
                conn, prompt="the digest", user_id="alice", source_type="scheduled",
                conversation_token=token)
            db.update_task_status(conn, ident, "completed", result="Noted.")
            if posted:
                db.store_turn_message(
                    conn, token, role="assistant", body="Noted.", task_id=ident,
                    origin_surface="scheduled")
            return ident

        hidden, shown = job(posted=False), job(posted=True)
        ids = [
            add_joined_turn(conn, "alice", token, hidden, "the hidden digest"),
            # A chunk the owner already had from an earlier turn: the room's own row.
            add_row(conn, f"channel:{token}", "a repeated part", source_id=hidden, chunk_index=1),
            add_joined_turn(conn, "alice", token, shown, "the shown digest"),
        ]
        vectors.add(*ids)
        assert forget_unposted_jobs(conn) == 2
        assert rows(conn) == sorted([
            ("alice", None, str(hidden)), ("alice", f"channel:{token}", str(shown))], key=str)
        assert vectors.ids() == {ids[0], ids[2]}
        assert forget_unposted_jobs(conn) == 0


class TestRemovingAUser:
    def test_their_turns_stay_with_the_rooms(self, tmp_path, conn, vectors):
        ids = [
            add_joined_turn(conn, "alice", "r", 1, "cottonwood"),
            add_row(conn, "alice", "hers alone", source_id=2),
            add_row(conn, "alice", "her note", source_type="memory_file", source_id="/f.md"),
            add_joined_turn(conn, "bob", "r", 3, "heronstone"),
        ]
        vectors.add(*ids)
        archive = removal_archive.Archive(tmp_path / "removed", "alice")
        moved = removal_archive.archive_memory(conn, archive, "alice")
        # What she no longer reads, the row the room keeps included.
        assert moved["memory_chunks_deleted"] == 3
        assert rows(conn) == sorted([
            ("channel:r", None, "1"), ("bob", "channel:r", "3")], key=str)
        assert vectors.ids() == {ids[0], ids[3]}

    def test_a_removal_leaves_a_shared_rooms_turns_and_takes_an_own_rooms(
        self, config, no_vec,
    ):
        with db.get_db(config.db_path) as conn:
            shared, own = _own_room(conn, "Shared"), _own_room(conn, "Own")
            db.add_web_room_member(conn, shared, "bob")
            db.add_message(conn, shared, role="user", body="hello", origin_surface="web",
                           author_user_id="bob")
            add_joined_turn(conn, "alice", shared, 901, "cottonwood")
            add_joined_turn(conn, "alice", own, 902, "heronstone")
        user_profiles.ensure_profile(config.db_path, "alice")
        user_profiles.delete_profile(config.db_path, "alice")
        with db.get_db(config.db_path) as conn:
            assert rows(conn) == [(f"channel:{shared}", None, "901")]


class TestDeletingATurn:
    def test_it_goes_for_every_reader(self, conn, vectors):
        ids = [
            add_joined_turn(conn, "alice", "r", 7, "cottonwood"),
            add_row(conn, "channel:r", "a repeated part", source_id=7, chunk_index=1),
            add_joined_turn(conn, "alice", "r", 8, "heronstone"),
            add_row(conn, "alice", "a note", source_type="memory_file", source_id="7"),
        ]
        vectors.add(*ids)
        delete_turn_chunks(conn, 7)
        assert rows(conn) == sorted([
            ("alice", "channel:r", "8"), ("alice", None, "7")], key=str)
        assert vectors.ids() == set(ids[2:])


class TestDeletingARoom:
    def test_a_joined_turn_says_it_ran_here(self, conn, vectors):
        """`here`: each member's turn, and the part of one the room read
        through somebody else's row."""
        gone = [
            add_joined_turn(conn, "alice", "r", 1, "cottonwood"),
            add_joined_turn(conn, "bob", "old-name", 2, "heronstone"),
            add_row(conn, "bob", "User: cottonwood Bot: Noted.", source_id=2, chunk_index=1),
            add_row(conn, "channel:r", "the room's note", source_type="channel_memory",
                    source_id="/r.md"),
        ]
        kept = [
            add_joined_turn(conn, "alice", "s", 3, "elsewhere"),
            add_row(conn, "alice", "of no room", source_id=4),
        ]
        vectors.add(*gone, *kept)
        assert delete_room_chunks(conn, ["r", "old-name"]) == len(gone)
        assert rows(conn) == sorted([
            ("alice", "channel:s", "3"), ("alice", None, "4")], key=str)
        assert vectors.ids() == set(kept)

    def test_a_joined_turn_says_it_ran_elsewhere(self, conn, no_vec):
        """`elsewhere`: a turn this transcript holds, joined to another room."""
        add_joined_turn(conn, "alice", "s", 5, "asked in the other room")
        add_row(conn, "alice", "only this transcript names it", source_id=6)
        assert delete_room_chunks(conn, ["r"], shown_ids={5, 6}) == 1
        assert rows(conn) == [("alice", "channel:s", "5")]

    def test_a_rooms_own_text_does_not_take_the_other_rooms_turn(self, conn, no_vec):
        """One user's text in two rooms: joined for the first, the second
        room's own row for the second."""
        add_row(conn, "alice", "ok", room="channel:r", source_id=1)
        add_row(conn, "channel:s", "ok", source_id=2)
        assert delete_room_chunks(conn, ["s"]) == 1
        assert rows(conn) == [("alice", "channel:r", "1")]

    def test_the_delete_reaches_a_turn_whose_task_and_message_are_gone(self, conn, no_vec):
        room, other = _own_room(conn), _own_room(conn, "Other")
        db.add_web_room_member(conn, room, "bob")
        add_joined_turn(conn, "alice", room, 901, "cottonwood")
        add_joined_turn(conn, "bob", room, 902, "heronstone")
        add_joined_turn(conn, "alice", other, 903, "elsewhere")
        db._delete_room_rows(conn, room)
        assert rows(conn) == [("alice", f"channel:{other}", "903")]

    def test_a_room_deleted_earlier_is_found_by_its_joined_turns(self, conn, no_vec):
        room, live = _own_room(conn), _own_room(conn, "Live")
        add_joined_turn(conn, "alice", room, 901, "cottonwood")
        add_joined_turn(conn, "alice", live, 902, "heronstone")
        with patch.object(db, "_delete_room_index_rows"):
            db._delete_room_rows(conn, room)
        assert forget_deleted_rooms(conn) == 1
        assert rows(conn) == [("alice", f"channel:{live}", "902")]


class TestPurgingProgramOutput:
    ENVELOPE = "Bot: " + json.dumps({"status": "ok", "polled": 2, "new_entries": 0})

    def _split_turn(self, conn):
        """A turn whose second chunk the owner had from an earlier turn, so
        that the room holds it in a row of its own."""
        gone = [
            add_row(conn, "alice", self.ENVELOPE, room="channel:r", source_id=900),
            add_row(conn, "channel:r", "a repeated tail", source_id=900, chunk_index=1),
        ]
        kept = [
            add_row(conn, "alice", "a repeated tail", source_id=800),
            add_joined_turn(conn, "alice", "r", 801, "cottonwood"),
            add_row(conn, "alice", "a note", source_type="memory_file", source_id="900"),
        ]
        return gone, kept

    def test_every_chunk_of_a_split_turn_goes(self, conn, vectors):
        gone, kept = self._split_turn(conn)
        vectors.add(*gone, *kept)
        report = purge_program_output(conn, apply=True)
        assert report["arms"]["feeds_envelope"]["sources"] == 1
        assert report["sources"] == 1
        assert report["chunks"] == report["deleted_chunks"] == 2
        assert {r[0] for r in conn.execute("SELECT id FROM memory_chunks")} == set(kept)
        assert vectors.ids() == set(kept)

    def test_the_report_counts_the_turn_once_and_shows_its_first_chunk(self, conn, no_vec):
        self._split_turn(conn)
        before = rows(conn)
        arm = purge_program_output(conn, apply=False)["arms"]["feeds_envelope"]
        assert (arm["sources"], arm["chunks"]) == (1, 2)
        assert arm["text_bytes"] == len(self.ENVELOPE) + len("a repeated tail")
        assert [(s["namespace"], s["source_id"]) for s in arm["samples"]] == [("alice", "900")]
        assert arm["samples"][0]["head"].startswith("Bot: {")
        assert rows(conn) == before

    def test_a_source_deleted_since_it_matched_is_not_an_error(self, conn, no_vec):
        self._split_turn(conn)
        matched = memory_search._program_output_arms(conn)
        delete_turn_chunks(conn, 900)
        with patch.object(memory_search, "_program_output_arms", return_value=matched):
            report = purge_program_output(conn, apply=True)
        assert report["deleted_chunks"] == 0
        assert report["arms"]["feeds_envelope"]["samples"] == []
