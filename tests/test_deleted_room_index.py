"""ISSUE-1407: deleting a room takes its text out of the memory index.

What the room's `channel:<token>` namespace reads, and each turn asked there,
also where a former member asked it. What another room or a memory of the
user's holds stays. Every test runs on turns as the scheduler writes them, one
row that the user and the room read, and as an older release did, a row each.
"""

import sys
from unittest.mock import patch

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.memory import search as memory_search
from istota.memory.search import (
    index_conversation,
    index_file,
    reindex_all,
    release_chunk_ids,
    search,
)
from istota.memory.sleep_cycle import run_channel_memory_maintenance

WORD = "zebraquartz"
ONE_ROW = True


@pytest.fixture(autouse=True, params=[True, False], ids=["one-row", "a-row-each"])
def _shape(request, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "ONE_ROW", request.param)


@pytest.fixture
def no_vec():
    with patch("istota.memory.search.enable_vec_extension", return_value=False), \
            patch("istota.memory.search.ensure_vec_table", return_value=False):
        yield


@pytest.fixture
def config(tmp_path, db_path):
    (tmp_path / "mount").mkdir()
    return Config(
        db_path=db_path, temp_dir=tmp_path / "temp", workspace_path=tmp_path / "mount",
        users={"alice": UserConfig(), "bob": UserConfig()},
    )


@pytest.fixture
def web(config, monkeypatch):
    pytest.importorskip("fastapi")
    pytest.importorskip("authlib")
    from istota.webui import app

    monkeypatch.setattr(app, "_config", config)
    return app


def _room(conn, *members):
    room = db.create_web_chat_room(conn, "alice", "Trip")
    for member in members:
        db.add_web_room_member(conn, room.token, member)
    return room


def _turn(conn, token, user_id="alice", text=WORD, *, shown=None):
    """One finished turn, stored and indexed as the scheduler does it, now or
    in an older release."""
    task_id = db.create_task(
        conn, prompt=f"{text} asked by {user_id}", user_id=user_id, source_type="web",
        conversation_token=token,
    )
    db.update_task_status(conn, task_id, "completed", result="Noted.")
    room = shown or token
    if room:
        for role in ("user", "assistant"):
            db.add_message(conn, room, role=role, body=text, origin_surface="web", task_id=task_id)
    namespace = f"channel:{token}" if token else None
    index_conversation(conn, user_id, task_id, f"{text} asked by {user_id}", "Noted.",
                       room_namespace=namespace if ONE_ROW else None)
    if namespace and not ONE_ROW:
        index_conversation(conn, namespace, task_id, f"{text} asked by {user_id}", "Noted.")
    return task_id


def _expire(conn, task_id):
    """What task retention leaves of a turn: its messages."""
    conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def _found(config, *namespaces, word=WORD):
    with db.get_db(config.db_path) as conn:
        return {n for n in namespaces if search(conn, n, word, vector=False)}


def test_every_members_turns_and_the_rooms_own_rows_go(config, web, no_vec):
    with db.get_db(config.db_path) as conn:
        room = _room(conn, "bob")
        _turn(conn, room.token, "alice")
        _turn(conn, room.token, "bob")
        folder = config.workspace_path / "Channels" / room.token
        index_file(conn, f"channel:{room.token}", str(folder / "CHANNEL.md"),
                   f"- {WORD} note", "channel_memory_durable")
        index_file(conn, f"channel:{room.token}", str(folder / "memories/2026-12-01.md"),
                   f"- {WORD} that day", "channel_memory")
        # Bob has left; what he said there is the room's all the same.
        db.drop_web_room_member(conn, room.token, "bob")

    assert web._chat_delete_room("alice", room.id) == "ok"

    assert _found(config, "alice", "bob", f"channel:{room.token}") == set()
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0


def test_a_turn_whose_task_retention_deleted_goes(config, web, no_vec):
    with db.get_db(config.db_path) as conn:
        room = _room(conn)
        _expire(conn, _turn(conn, room.token))
        # The room can lose it sooner: its retention is a setting of its own.
        release_chunk_ids(conn, f"channel:{room.token}", [
            r[0] for r in conn.execute("SELECT id FROM memory_chunks")])
    assert _found(config, "alice", f"channel:{room.token}") == {"alice"}

    assert web._chat_delete_room("alice", room.id) == "ok"

    assert _found(config, "alice") == set()


def test_what_other_places_hold_stays(config, web, no_vec):
    with db.get_db(config.db_path) as conn:
        room, other = _room(conn), db.create_web_chat_room(conn, "alice", "Other")
        _turn(conn, room.token, text="lanternmoss")
        _turn(conn, other.token, text="heronlark")
        index_file(conn, "alice", "/w/Users/alice/memories/2026-12-01.md",
                   "- quillmoss that day", "memory_file")
        # Asked in the other room or in none, answered into this one.
        delivered = [
            _turn(conn, other.token, text="frostwillow", shown=room.token),
            _turn(conn, None, text="sablewren", shown=room.token),
        ]
        crossed = _turn(conn, other.token, text="ottersedge")
        db.add_message(conn, room.token, role="assistant", body="ottersedge",
                       origin_surface="web", task_id=crossed)
        _expire(conn, crossed)
        _expire(conn, delivered[0])
        # A job of no room, answered into this one, whose task has gone too.
        job = _turn(conn, None, text="plovergate")
        db.add_message(conn, room.token, role="assistant", body="plovergate",
                       origin_surface="web", task_id=job)
        _expire(conn, job)

    assert web._chat_delete_room("alice", room.id) == "ok"

    assert _found(config, "alice", word="lanternmoss") == set()
    for word in ("heronlark", "quillmoss", "frostwillow", "sablewren", "ottersedge", "plovergate"):
        assert _found(config, "alice", word=word) == {"alice"}, word


def test_leaving_or_hiding_a_room_takes_nothing(config, web, no_vec):
    with db.get_db(config.db_path) as conn:
        room = _room(conn, "bob")
        _turn(conn, room.token, "bob")
        handle = conn.execute(
            "SELECT id FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (room.token,),
        ).fetchone()
        if handle is None:
            conn.execute(
                "INSERT INTO web_chat_rooms (user_id, token, name) VALUES ('bob', ?, 'Trip')",
                (room.token,),
            )
            handle = conn.execute("SELECT last_insert_rowid()").fetchone()

    assert web._chat_delete_room("bob", handle[0]) == "ok"

    assert _found(config, "bob", f"channel:{room.token}") == {"bob", f"channel:{room.token}"}


def test_an_index_that_cannot_be_cleared_keeps_the_room_whole(config, web, no_vec, monkeypatch):
    with db.get_db(config.db_path) as conn:
        room = _room(conn)
        _turn(conn, room.token)

    def broken(*args):
        raise RuntimeError("index unreadable")

    monkeypatch.setattr(memory_search, "delete_chunk_ids", broken)
    with pytest.raises(RuntimeError):
        web._chat_delete_room("alice", room.id)

    with db.get_db(config.db_path) as conn:
        assert db.get_room(conn, room.token) is not None
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_the_vectors_go_with_the_text(config, web, monkeypatch):
    """The vector table has no trigger, so its rows need their own delete. A
    plain table stands in for sqlite-vec, which the test extra leaves out."""
    monkeypatch.setattr(memory_search, "enable_vec_extension", lambda conn: True)
    monkeypatch.setattr(memory_search, "ensure_vec_table", lambda conn: True)
    monkeypatch.setattr(memory_search, "embed_batch", lambda texts: [[0.1] * 384 for _ in texts])
    with db.get_db(config.db_path) as conn:
        conn.execute("CREATE TABLE memory_chunks_vec (chunk_id INTEGER PRIMARY KEY, embedding BLOB)")
        room, other = _room(conn), db.create_web_chat_room(conn, "alice", "Other")
        _turn(conn, room.token)
        kept = str(_turn(conn, other.token, text="heronlark"))
        assert {r[0] for r in conn.execute("SELECT chunk_id FROM memory_chunks_vec")} == {
            r[0] for r in conn.execute("SELECT id FROM memory_chunks")}

    assert web._chat_delete_room("alice", room.id) == "ok"

    with db.get_db(config.db_path) as conn:
        left = {r[0] for r in conn.execute("SELECT chunk_id FROM memory_chunks_vec")}
        assert left
        assert left == {r[0] for r in conn.execute(
            "SELECT id FROM memory_chunks WHERE source_id = ?", (kept,))}
    assert _found(config, "alice", f"channel:{other.token}", word="heronlark") == {
        "alice", f"channel:{other.token}"}


def test_an_account_removal_takes_the_other_members_copies(config, no_vec, tmp_path):
    """A private phone room is deleted with its account; somebody added to it
    has rows of their own."""
    from istota.maintenance.removal_archive import Archive, _archive_room

    with db.get_db(config.db_path) as conn:
        room = _room(conn, "bob")
        _turn(conn, room.token, "alice")
        _turn(conn, room.token, "bob")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        refs, _pids = _archive_room(conn, Archive(tmp_path / "removed", "alice"), room.token, "alice")
    assert refs == [room.token]

    assert _found(config, "alice", "bob", f"channel:{room.token}") == set()


class TestWhatEarlierDeletionsLeft:
    """The daily pass and a full reindex clear the rows of rooms deleted
    before the delete did."""

    @pytest.fixture(params=["nightly", "reindex_all"])
    def refresh(self, request, config, no_vec):
        def run():
            with db.get_db(config.db_path) as conn:
                if request.param == "nightly":
                    run_channel_memory_maintenance(conn, config)
                else:
                    reindex_all(conn, config, "alice")
        return run

    @staticmethod
    def _delete_as_before(conn, token):
        """The cascade as it was, which left the index alone."""
        with patch.object(db, "_delete_room_index_rows"):
            db._delete_room_rows(conn, token)

    def test_a_deleted_room_s_rows_go_from_every_namespace(self, config, refresh):
        with db.get_db(config.db_path) as conn:
            room = _room(conn, "bob")
            _turn(conn, room.token, "alice")
            _turn(conn, room.token, "bob")
            self._delete_as_before(conn, room.token)
        # Its folder could not be removed then: it must not be indexed again.
        folder = config.workspace_path / "Channels" / room.token
        (folder / "memories").mkdir(parents=True)
        (folder / "CHANNEL.md").write_text(f"- {WORD} note\n")
        (folder / "memories/2026-12-01.md").write_text(f"- {WORD} that day\n")
        config.memory_search.enabled = True
        config.memory_search.auto_index_memory_files = True

        refresh()

        assert _found(config, "alice", "bob", f"channel:{room.token}") == set()

    def test_the_old_name_of_a_deleted_room_goes(self, config, refresh):
        with db.get_db(config.db_path) as conn:
            room = _room(conn)
            conn.execute(
                "INSERT INTO room_token_migration VALUES ('oldname', ?, datetime('now'))",
                (room.token,),
            )
            index_conversation(conn, "channel:oldname", 7001, f"{WORD} long ago", "Noted.")
            index_conversation(conn, "alice", 7001, f"{WORD} long ago", "Noted.")
            self._delete_as_before(conn, room.token)

        refresh()

        assert _found(config, "alice", "channel:oldname") == set()

    def test_a_token_that_never_had_a_room_stays(self, config, refresh):
        """A Talk conversation or a mail thread can have rows and no room row:
        that is no sign of a deletion."""
        with db.get_db(config.db_path) as conn:
            _turn(conn, "talktok1", shown=_room(conn).token)
            live = _room(conn)
            conn.execute(
                "INSERT INTO room_token_migration VALUES ('livealias', ?, datetime('now'))",
                (live.token,),
            )
            index_conversation(conn, "channel:livealias", 7002, f"{WORD} earlier", "Noted.")

        refresh()

        assert _found(config, "alice", "channel:talktok1", "channel:livealias") == {
            "alice", "channel:talktok1", "channel:livealias",
        }
