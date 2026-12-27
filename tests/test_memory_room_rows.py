"""A room turn stored as one row that two namespaces read.

`memory_chunks.user_id` is a row's first namespace and `room_namespace` the room
that reads it too. The rows here are made by hand, so each reader is held to the
rule on its own, whatever wrote the row.
"""
import sqlite3
from unittest.mock import patch

import pytest

from istota import db
from istota.memory import search as memory_search
from istota.memory.search import (
    _content_hash,
    _is_indexed,
    _serialize_embedding,
    channel_chunk_tokens,
    enable_vec_extension,
    ensure_vec_table,
    get_stats,
    search,
)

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
