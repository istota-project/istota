"""`messages.id` and `message_deletions.id` are never handed out twice (ISSUE-1162).

Both are `INTEGER PRIMARY KEY` without `AUTOINCREMENT`, so SQLite gives a
deleted newest row's id to the next insert. Every reader that cursors on these
ids (the room-event stream, its deletion tail, the web read cursor) asks for
`id > cursor` and never sees the reused one. `id_high_water` holds the highest
id each table has ever issued, and the insert paths take the next id from it.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from istota import db

from .test_chat_room_stream import _make_config, _needs_web_deps, _patch_app, _room

SCHEMA = Path(db.__file__).resolve().parent.parent.parent / "schema.sql"
TRIGGERS = ("messages_id_high_water", "message_deletions_id_high_water")


@pytest.fixture
def conn(tmp_path):
    db_path = tmp_path / "istota.db"
    db.init_db(db_path)
    with db.get_db(db_path) as c:
        yield c


def _msg(conn, token, *, role="assistant", body="hi", task_id=None):
    return db.add_message(
        conn, token, role=role, body=body, origin_surface="web", task_id=task_id,
    )


@_needs_web_deps
def test_a_message_written_into_a_deleted_rows_id_reaches_the_stream(tmp_path):
    import istota.webui.app as mod
    config = _make_config(tmp_path)
    _patch_app(config)
    with db.get_db(config.db_path) as conn:
        alice_room = _room(conn, "web-alice-1", "alice")
        bob_room = _room(conn, "web-bob-1", "bob")
        _msg(conn, alice_room, role="user", body="question")
        answer = _msg(conn, alice_room, body="answer")
    # Open tabs have caught up: both cursors sit at the newest id, Bob's too,
    # since the cursor advances past rows he cannot see.
    alice_cursor = mod._room_events_batch("alice", 0)["cursor"]
    bob_cursor = mod._room_events_batch("bob", 0)["cursor"]
    assert alice_cursor == bob_cursor == answer
    with db.get_db(config.db_path) as conn:
        db.delete_message(conn, answer, "alice")
        alert = db.add_message(conn, bob_room, role="system", body="Your 9:00 alert",
                               origin_surface="web", title="Reminder")
    assert alert > answer
    out = mod._room_events_batch("bob", bob_cursor)
    assert [e["msg_id"] for e in out["events"]] == [alert], out


def test_a_new_row_after_a_deleted_newest_row_rings_unread(conn):
    room = _room(conn, "web-alice-1", "alice")
    newest = _msg(conn, room)
    db.set_room_read_state(conn, room, "web", newest, user_id="alice")
    db.delete_message(conn, newest, "alice")
    _msg(conn, room, body="later")
    assert db.count_unread_messages(conn, room, "web", "alice") == 1


def test_a_deleted_rooms_newest_ids_are_not_reused(conn):
    doomed = db.create_web_chat_room(conn, "alice", "doomed")
    kept = _room(conn, "web-alice-1", "alice")
    _msg(conn, kept)
    last = _msg(conn, doomed.token)
    assert db.delete_web_chat_room(conn, doomed.id, "alice") is True
    assert _msg(conn, kept) > last


def test_a_backfilled_turn_does_not_reuse_a_deleted_id(conn):
    room = _room(conn, "web-alice-1", "alice")
    newest = _msg(conn, room)
    db.delete_message(conn, newest, "alice")
    assert db._insert_recovered_message(conn, room, "user", "hello", 77, None) == 1
    row = conn.execute(
        "SELECT id FROM messages WHERE task_id = 77"
    ).fetchone()
    assert row["id"] > newest


def test_an_ignored_backfill_does_not_spend_an_id(conn):
    room = _room(conn, "web-alice-1", "alice")
    _msg(conn, room, role="user", task_id=5)
    newest = _msg(conn, room, body="probe")
    db.delete_message(conn, newest, "alice")
    assert db._insert_recovered_message(conn, room, "user", "dup", 5, None) == 0
    assert _msg(conn, room) == newest + 1


# Writers left on SQLite's own rowid choice, each with the reason it is safe.
_ROWID_WRITERS = {
    # One-time fold of the pre-rooms web store, run before any row could have
    # been deleted; the trigger raises the counter past what it writes.
    "_fold_web_messages",
}


def test_every_writer_takes_its_id_from_the_counter():
    """A writer naming no `id` column is handed SQLite's choice, which is the
    reuse this table exists to stop. Read off disk, so `scripts/qt` cannot see
    the dependency: name this file when changing a writer."""
    src = Path(db.__file__).resolve().parent
    insert = re.compile(r"INTO\s+(messages|message_deletions)\b\s*\"?\s*\"?\s*\(([^)]*)\)")
    offenders = []
    for path in sorted(src.rglob("*.py")):
        text = path.read_text()
        for match in insert.finditer(text):
            columns = [c.strip(' "\n') for c in match.group(2).split(",")]
            if columns[0] == "id":
                continue
            defs = re.findall(r"def (\w+)\(", text[:match.start()])
            where = defs[-1] if defs else "<module>"
            if where not in _ROWID_WRITERS:
                offenders.append(f"{path.relative_to(src)}:{where}")
    assert offenders == []


def test_the_deletion_ledger_does_not_reuse_a_pruned_id(conn):
    room = _room(conn, "web-alice-1", "alice")
    db.delete_message(conn, _msg(conn, room), "alice")
    cursor = db.max_message_deletion_id(conn)
    conn.execute("UPDATE message_deletions SET deleted_at = datetime('now', '-60 days')")
    assert db.prune_message_deletions(conn, 30) == 1

    gone = _msg(conn, room)
    db.delete_message(conn, gone, "alice")
    rows = db.list_message_deletions_since(conn, "alice", since_id=cursor)
    assert [r["message_id"] for r in rows] == [gone]


class TestTheMigration:
    def _strip(self, path: Path) -> None:
        raw = sqlite3.connect(path)
        for trigger in TRIGGERS:
            raw.execute(f"DROP TRIGGER {trigger}")
        raw.execute("DROP TABLE id_high_water")
        raw.commit()
        raw.close()

    def _migrate(self, path: Path) -> None:
        raw = sqlite3.connect(path)
        raw.row_factory = sqlite3.Row
        db._run_migrations(raw)
        raw.commit()
        raw.close()

    def test_seeds_from_the_current_max_and_touches_no_row(self, tmp_path):
        path = tmp_path / "old.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            room = _room(conn, "web-alice-1", "alice")
            ids = [_msg(conn, room, body=f"m{i}") for i in range(3)]
            db.delete_message(conn, ids[0], "alice")
            ledger = db.max_message_deletion_id(conn)
            before = [tuple(r) for r in conn.execute("SELECT * FROM messages ORDER BY id")]
        self._strip(path)

        self._migrate(path)
        self._migrate(path)  # idempotent: a second run moves nothing

        with db.get_db(path) as conn:
            counters = dict(conn.execute("SELECT name, last_id FROM id_high_water"))
            after = [tuple(r) for r in conn.execute("SELECT * FROM messages ORDER BY id")]
        assert counters == {"messages": ids[-1], "message_deletions": ledger}
        assert after == before

    def test_an_existing_counter_is_not_lowered(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        with db.get_db(path) as conn:
            room = _room(conn, "web-alice-1", "alice")
            newest = _msg(conn, room)
            db.delete_message(conn, newest, "alice")
        self._migrate(path)
        db.init_db(path)
        with db.get_db(path) as conn:
            assert _msg(conn, room) > newest

    def test_a_database_without_messages_waits_for_schema_sql(self, tmp_path):
        conn = sqlite3.connect(tmp_path / "bare.db")
        db._migrate_id_high_water(conn)
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        conn.close()
        assert "id_high_water" in names
        assert not names & set(TRIGGERS)

    def test_the_migration_builds_what_schema_sql_declares(self, tmp_path):
        old = tmp_path / "old.db"
        db.init_db(old)
        self._strip(old)
        self._migrate(old)

        declared = tmp_path / "declared.db"
        raw = sqlite3.connect(declared)
        raw.executescript(SCHEMA.read_text())
        raw.close()

        def _objects(path):
            with sqlite3.connect(path) as c:
                rows = c.execute(
                    "SELECT name, sql FROM sqlite_master WHERE name IN (?, ?, ?)",
                    ("id_high_water", *TRIGGERS),
                ).fetchall()
            return {name: " ".join(sql.split()) for name, sql in rows}

        assert set(_objects(old)) == {"id_high_water", *TRIGGERS}
        assert _objects(old) == _objects(declared)

    def test_schema_sql_and_the_migration_carry_the_same_ddl(self):
        squash = lambda s: re.sub(r"--[^\n]*", "", s)  # noqa: E731
        normal = lambda s: " ".join(squash(s).split()).rstrip(";")  # noqa: E731
        flat = " ".join(squash(SCHEMA.read_text()).split())
        for statement in (db._ID_HIGH_WATER_TABLE_DDL, *db._ID_HIGH_WATER_TABLE_SEEDS,
                          *db._ID_HIGH_WATER_TRIGGER_DDL):
            assert normal(statement) in flat, statement.split("(")[0]
