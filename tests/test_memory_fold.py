"""The daily pass that makes one row of a room turn stored as two.

Releases before `room_namespace` wrote a finished turn under its user and again
under its room. `fold_room_copies` deletes the room's row and lets the room read
the user's. That row is the only copy of most old turns, so most of these are
about what it must leave alone.
"""
import logging
import sqlite3
from unittest.mock import patch

import pytest

from istota import db
from istota.config import (
    ChannelSleepCycleConfig,
    Config,
    MemorySearchConfig,
    SleepCycleConfig,
    UserConfig,
)
from istota.memory import search as memory_search
from istota.memory.search import (
    _serialize_embedding,
    ensure_vec_table,
    fold_room_copies,
    index_conversation,
    search,
)
from istota.memory.sleep_cycle import run_channel_memory_maintenance
from istota.scheduler import check_memory_maintenance

from .support.sleep_spy import sleep_spy
from .test_memory_room_rows import add_row, read_set, rows

WHEN = "2026-03-01 12:00:00"


def add_twins(conn, task_id, text, *, user="alice", room="channel:r", room_row=None, **columns):
    """One turn in the two rows an older release wrote. `room_row` overrides
    columns of the room's. Returns both ids, the user's first."""
    columns = {
        "source_id": task_id, "created_at": WHEN, "metadata_json": f'{{"task_id": "{task_id}"}}',
        **columns,
    }
    return (add_row(conn, user, text, **columns),
            add_row(conn, room, text, **{**columns, **(room_row or {})}))


def table(conn):
    """Every row, whole, by id."""
    return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM memory_chunks")}


def namespaces(conn):
    return {n for r in conn.execute("SELECT user_id, room_namespace FROM memory_chunks")
            for n in r if n}


def read_sets(conn):
    return {n: read_set(conn, n) for n in namespaces(conn)}


def fts_is_sound(conn):
    """Raises where the text index does not match the rows."""
    conn.execute(
        "INSERT INTO memory_chunks_fts(memory_chunks_fts, rank) VALUES ('integrity-check', 1)")
    conn.commit()
    return True


@pytest.fixture
def config(db_path, tmp_path):
    """Every switch of memory search and of the sleep cycles off."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return Config(
        db_path=db_path, temp_dir=tmp_path / "temp", workspace_path=workspace,
        memory_search=MemorySearchConfig(
            enabled=False, auto_index_conversations=False, auto_index_memory_files=False),
        sleep_cycle=SleepCycleConfig(enabled=False, memory_retention_days=0),
        channel_sleep_cycle=ChannelSleepCycleConfig(enabled=False, memory_retention_days=0),
        users={"alice": UserConfig(), "bob": UserConfig()},
    )


@pytest.fixture
def conn(db_path):
    with db.get_db(db_path) as opened:
        yield opened


class TestFolding:
    def test_twins_become_one_row_and_no_reader_sees_a_difference(self, conn):
        kept = [
            add_twins(conn, 1, "the cottonwood permit")[0],
            add_twins(conn, 1, "and its second half", chunk_index=1)[0],
            add_twins(conn, 2, "the heronstone delivery", user="bob", topic="work",
                      entities='["acme"]', valid_from="2026-03-01", valid_until="2026-04-01")[0],
            add_twins(conn, 3, "the quokkafern code", room="channel:s")[0],
        ]
        alone = [
            add_row(conn, "alice", "hers alone", source_id=4),
            add_row(conn, "channel:r", "a correspondent's", source_id=5),
            # One text of two turns: the user's row names the first.
            add_row(conn, "alice", "ok", source_id=6),
            add_row(conn, "channel:r", "ok", source_id=7),
            add_row(conn, "alice", "already one row", room="channel:r", source_id=8),
            add_row(conn, "channel:r", "a note", source_type="channel_memory", source_id="/n.md"),
        ]
        conn.commit()
        before, whole = read_sets(conn), table(conn)

        assert fold_room_copies(conn) == 4

        assert read_sets(conn) == before
        assert not conn.in_transaction
        rooms = dict(zip(kept, ["channel:r", "channel:r", "channel:r", "channel:s"]))
        assert table(conn) == {
            i: {**whole[i], "room_namespace": rooms.get(i, whole[i]["room_namespace"])}
            for i in [*kept, *alone]
        }
        assert fts_is_sound(conn)
        for reader, words, found in (
            ("alice", "cottonwood", ["1"]), ("channel:r", "cottonwood", ["1"]),
            ("bob", "cottonwood", []), ("channel:s", "cottonwood", []),
            ("channel:s", "quokkafern", ["3"]), ("bob", "heronstone", []),
        ):
            hits = search(conn, reader, words, vector=False)
            assert [h.source_id for h in hits] == found, (reader, words)

    def test_a_second_run_writes_nothing(self, conn):
        add_twins(conn, 1, "cottonwood")
        add_twins(conn, 2, "heronstone", room_row={"topic": "work"})
        conn.commit()
        assert fold_room_copies(conn) == 1
        before, whole = conn.total_changes, table(conn)
        assert fold_room_copies(conn) == 0
        assert conn.total_changes == before
        assert table(conn) == whole

    @pytest.mark.parametrize("columns,room_row", [
        ({}, {"topic": "work"}),
        ({"topic": "work"}, {"topic": None}),
        ({"topic": "work"}, {"topic": "tech"}),
        ({}, {"entities": '["acme"]'}),
        ({"entities": '["acme"]'}, {"entities": '["acme", "beta"]'}),
        ({"valid_from": "2026-03-01"}, {"valid_from": None}),
        ({}, {"valid_until": "2026-04-01"}),
        ({"valid_until": "2026-04-01"}, {"valid_until": "2026-04-02"}),
        ({}, {"metadata_json": '{"task_id": "1", "k": "v"}'}),
        ({}, {"metadata_json": None}),
        ({}, {"created_at": "2026-03-01 13:00:01"}),
        ({}, {"created_at": "2026-03-01 10:59:59"}),
        ({}, {"created_at": "2026-04-01 12:00:00"}),
        ({}, {"created_at": None}),
        ({"created_at": None}, {}),
        ({}, {"source_id": "2"}),
        ({}, {"chunk_index": 1}),
        ({}, {"source_type": "channel_memory"}),
        ({"source_type": "memory_file"}, {"source_type": "memory_file"}),
    ])
    def test_rows_that_differ_stay_two(self, conn, columns, room_row):
        add_twins(conn, 1, "cottonwood", room_row=room_row, **columns)
        folds = add_twins(conn, 9, "heronstone")
        conn.commit()
        before = table(conn)
        assert fold_room_copies(conn) == 1
        assert {i: row for i, row in table(conn).items() if i not in folds} \
            == {i: row for i, row in before.items() if i not in folds}

    @pytest.mark.parametrize("other", ["2026-03-01 13:00:00", "2026-03-01 11:00:00"])
    def test_an_hour_apart_is_one_turn_and_keeps_the_users_time(self, conn, other):
        row, _ = add_twins(conn, 1, "cottonwood", room_row={"created_at": other})
        conn.commit()
        assert fold_room_copies(conn) == 1
        assert table(conn)[row]["created_at"] == WHEN

    def test_two_users_of_one_text_keep_a_row_each(self, conn):
        add_row(conn, "alice", "ok", source_id=1, created_at=WHEN)
        add_row(conn, "bob", "ok", source_id=1, created_at=WHEN)
        conn.commit()
        assert fold_room_copies(conn) == 0
        assert rows(conn) == [("alice", None, "1"), ("bob", None, "1")]


class TestOneRowWithTwoPartners:
    """A task has one user and one room, but a phone room's turns can be under
    two of its names, and the table does not hold the rule."""

    def test_a_users_row_takes_one_room_and_the_other_keeps_its_own(self, conn):
        add_twins(conn, 1, "cottonwood", room="channel:r")
        add_row(conn, "channel:s", "cottonwood", source_id=1, created_at=WHEN,
                metadata_json='{"task_id": "1"}')
        conn.commit()
        before = read_sets(conn)
        assert fold_room_copies(conn) == 1
        assert rows(conn) == sorted([("alice", "channel:r", "1"), ("channel:s", None, "1")], key=str)
        assert read_sets(conn) == before
        assert fold_room_copies(conn) == 0

    def test_a_rooms_row_goes_to_one_user_and_the_other_keeps_theirs(self, conn):
        add_twins(conn, 1, "cottonwood", user="alice")
        add_row(conn, "bob", "cottonwood", source_id=1, created_at=WHEN,
                metadata_json='{"task_id": "1"}')
        conn.commit()
        before = read_sets(conn)
        assert fold_room_copies(conn) == 1
        assert rows(conn) == [("alice", "channel:r", "1"), ("bob", None, "1")]
        assert read_sets(conn) == before

    def test_a_fold_the_room_index_would_refuse_is_left_and_costs_no_other(self, conn):
        """After a time on an older release: the room reads the text through an
        earlier turn's joined row, which that release did not know of, and has
        the later turn in a row of its own."""
        add_row(conn, "alice", "ok", room="channel:r", source_id=1, created_at=WHEN)
        refused = add_twins(conn, 2, "ok", user="bob")
        after = add_twins(conn, 3, "heronstone", user="bob")
        conn.commit()
        whole = table(conn)
        assert fold_room_copies(conn) == 1
        left = table(conn)
        assert [left[i] for i in refused] == [whole[i] for i in refused]
        assert left[after[0]]["room_namespace"] == "channel:r"
        assert after[1] not in left


class Interleaved(sqlite3.Connection):
    """Calls `before_batch(number)` as each batch is about to take the lock."""

    before_batch = staticmethod(lambda number: None)
    batches = 0

    def execute(self, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            self.batches += 1
            self.before_batch(self.batches)
        return super().execute(sql, *args)


@pytest.fixture
def interleaved(db_path):
    opened = sqlite3.connect(db_path, factory=Interleaved)
    opened.row_factory = sqlite3.Row
    yield opened
    opened.close()


@pytest.fixture
def batches_of_two(monkeypatch):
    monkeypatch.setattr(memory_search, "_FOLD_BATCH", 2)


class TestBatches:
    @pytest.mark.parametrize("change", [
        "DELETE FROM memory_chunks WHERE id = {user}",
        "DELETE FROM memory_chunks WHERE id = {room}",
        "UPDATE memory_chunks SET topic = 'work' WHERE id = {user}",
        "UPDATE memory_chunks SET valid_until = '2026-03-02' WHERE id = {room}",
        "UPDATE memory_chunks SET created_at = '2026-03-01 14:00:00' WHERE id = {room}",
        "UPDATE memory_chunks SET room_namespace = 'channel:s' WHERE id = {user}",
        "UPDATE memory_chunks SET user_id = 'bob' WHERE id = {room}",
        "UPDATE memory_chunks SET source_id = '77' WHERE id = {user}",
        "UPDATE memory_chunks SET content = 'other', content_hash = 'h' WHERE id = {user}",
    ])
    def test_a_row_that_changed_since_it_was_listed_is_judged_again(
        self, db_path, interleaved, change,
    ):
        user, room = add_twins(interleaved, 1, "cottonwood")
        folds, gone = add_twins(interleaved, 2, "heronstone")
        interleaved.commit()
        after = {}

        def write(_number):
            with db.get_db(db_path) as other:
                assert other.execute(change.format(user=user, room=room)).rowcount == 1
                after.update(table(other))

        interleaved.before_batch = write
        assert fold_room_copies(interleaved) == 1
        del after[gone]
        after[folds]["room_namespace"] = "channel:r"
        assert table(interleaved) == after

    def test_the_lock_is_free_between_batches(self, db_path, interleaved, batches_of_two):
        for i in range(5):
            add_twins(interleaved, i, f"turn {i}")
        interleaved.commit()

        def write(number):
            with db.get_db(db_path, busy_timeout_ms=0) as other:
                add_row(other, "bob", f"written before batch {number}", source_id=100 + number)

        interleaved.before_batch = write
        assert fold_room_copies(interleaved) == 5
        assert interleaved.batches == 3
        assert {r[2] for r in rows(interleaved) if r[0] == "bob"} == {"101", "102", "103"}

    def test_a_waiting_writer_gets_a_turn_between_batches(
        self, conn, batches_of_two, monkeypatch,
    ):
        """SQLite's waiting writers look again every 100 ms at most, so a gap
        shorter than that could pass them by for the whole run."""
        for i in range(5):
            add_twins(conn, i, f"turn {i}")
        conn.commit()
        holding = []
        waits = sleep_spy(
            monkeypatch, memory_search, on_sleep=lambda _s: holding.append(conn.in_transaction))
        assert fold_room_copies(conn) == 5
        assert holding == [False, False]
        assert all(seconds > 0.1 for seconds in waits)

    def test_an_error_costs_its_own_batch_and_those_after_it(self, conn, batches_of_two):
        twins = [add_twins(conn, i, f"turn {i}") for i in range(8)]
        conn.commit()
        before, whole = read_sets(conn), table(conn)
        delete, calls = memory_search.delete_chunk_ids, []

        def fails_on_the_sixth(conn, ids):
            delete(conn, ids)
            calls.append(ids)
            if len(calls) == 6:
                raise sqlite3.OperationalError("disk I/O error")

        with patch.object(memory_search, "delete_chunk_ids", fails_on_the_sixth), \
                pytest.raises(sqlite3.OperationalError):
            fold_room_copies(conn)

        assert not conn.in_transaction
        left = table(conn)
        for number, (user, room) in enumerate(twins):
            if number < 4:
                assert left[user]["room_namespace"] == "channel:r"
                assert room not in left
            else:
                assert (left[user], left[room]) == (whole[user], whole[room])
        assert read_sets(conn) == before
        assert fts_is_sound(conn)

        assert fold_room_copies(conn) == 4
        assert read_sets(conn) == before
        assert len(rows(conn)) == 8

    def test_a_transaction_the_caller_left_open_is_not_touched(self, conn):
        add_twins(conn, 1, "cottonwood")
        conn.commit()
        add_row(conn, "bob", "not committed yet", source_id=2)
        with pytest.raises(sqlite3.OperationalError, match="within a transaction"):
            fold_room_copies(conn)
        assert conn.in_transaction
        conn.commit()
        assert len(rows(conn)) == 3


def vector(seed):
    return _serialize_embedding([float(seed), 1.0, *([0.0] * 382)])


@pytest.fixture
def vectors(conn, monkeypatch):
    """The real vector table: `add({id: seed})`, and `all()` as `{id: bytes}`."""
    pytest.importorskip("sqlite_vec")
    monkeypatch.setattr(memory_search, "_vec_available", None)
    monkeypatch.setattr(memory_search, "_vec_failure", None)
    assert ensure_vec_table(conn), memory_search._vec_failure

    class Vectors:
        def add(self, seeds):
            conn.executemany(
                "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                [(i, vector(seed)) for i, seed in seeds.items()])
            conn.commit()

        def all(self):
            return dict(tuple(r) for r in conn.execute(
                "SELECT chunk_id, embedding FROM memory_chunks_vec"))

    return Vectors()


class TestVectors:
    def test_none_is_lost_and_none_is_left_without_a_row(self, conn, vectors):
        both = add_twins(conn, 1, "both rows have one")
        rooms_only = add_twins(conn, 2, "the room's row has it")
        users_only = add_twins(conn, 3, "the user's row has it")
        neither = add_twins(conn, 4, "neither has one")
        apart = add_twins(conn, 5, "stays two rows", room_row={"topic": "work"})
        vectors.add({both[0]: 1, both[1]: 2, rooms_only[1]: 3, users_only[0]: 4,
                     apart[0]: 5, apart[1]: 6})
        assert fold_room_copies(conn) == 4
        assert set(table(conn)) == {both[0], rooms_only[0], users_only[0], neither[0], *apart}
        assert vectors.all() == {
            both[0]: vector(1), rooms_only[0]: vector(3), users_only[0]: vector(4),
            apart[0]: vector(5), apart[1]: vector(6),
        }

    def test_an_error_puts_a_batchs_vectors_back(self, conn, vectors, monkeypatch):
        monkeypatch.setattr(memory_search, "_FOLD_BATCH", 1)
        first, copied = add_twins(conn, 1, "folded"), add_twins(conn, 2, "not folded")
        vectors.add({first[0]: 1, first[1]: 2, copied[1]: 3})
        delete = memory_search.delete_chunk_ids

        def fails_on_the_second(conn, ids):
            delete(conn, ids)
            if ids == [copied[1]]:
                raise sqlite3.OperationalError("disk I/O error")

        with patch.object(memory_search, "delete_chunk_ids", fails_on_the_second), \
                pytest.raises(sqlite3.OperationalError):
            fold_room_copies(conn)
        assert vectors.all() == {first[0]: vector(1), copied[1]: vector(3)}
        assert set(table(conn)) == {first[0], *copied}

    def test_a_vector_that_will_not_go_keeps_its_row(self, conn):
        """`delete_chunk_ids` passes over a vector it could not delete."""
        conn.execute("CREATE TABLE memory_chunks_vec (chunk_id INTEGER PRIMARY KEY, embedding BLOB)")
        twins = add_twins(conn, 1, "cottonwood")
        conn.executemany("INSERT INTO memory_chunks_vec VALUES (?, x'00')", [(i,) for i in twins])
        conn.execute("CREATE TRIGGER stuck BEFORE DELETE ON memory_chunks_vec "
                     "BEGIN SELECT RAISE(ABORT, 'stuck'); END")
        conn.commit()
        whole = table(conn)
        with patch.object(memory_search, "enable_vec_extension", return_value=True), \
                pytest.raises(sqlite3.Error):
            fold_room_copies(conn)
        assert table(conn) == whole
        assert not conn.in_transaction

    def test_vectors_that_cannot_be_reached_stop_the_pass(self, conn):
        conn.execute("CREATE TABLE memory_chunks_vec (chunk_id INTEGER PRIMARY KEY, embedding BLOB)")
        add_twins(conn, 1, "cottonwood")
        conn.commit()
        whole, changes = table(conn), conn.total_changes
        with patch.object(memory_search, "enable_vec_extension", return_value=False):
            assert fold_room_copies(conn) == 0
        assert (table(conn), conn.total_changes) == (whole, changes)

    @pytest.mark.parametrize("loads", [True, False])
    def test_an_index_with_no_vector_table_is_folded(self, conn, loads):
        add_twins(conn, 1, "cottonwood")
        conn.commit()
        with patch.object(memory_search, "enable_vec_extension", return_value=loads):
            assert fold_room_copies(conn) == 1
        assert rows(conn) == [("alice", "channel:r", "1")]


class TestTheDailyPass:
    def _twins(self, config, count=1, **columns):
        with db.get_db(config.db_path) as conn:
            for i in range(count):
                add_twins(conn, i, f"cottonwood {i}", **columns)
            return read_sets(conn)

    def test_the_schedulers_pass_folds_with_search_and_the_sleep_cycles_off(self, config, caplog):
        before = self._twins(config, 3)
        with caplog.at_level(logging.INFO):
            check_memory_maintenance(config)
        with db.get_db(config.db_path) as conn:
            assert {r[:2] for r in rows(conn)} == {("alice", "channel:r")}
            assert read_sets(conn) == before
        folded = [r for r in caplog.records if "olded" in r.getMessage()]
        assert [(r.levelno, "3" in r.getMessage()) for r in folded] == [(logging.INFO, True)]
        assert "cottonwood" not in caplog.text

    def test_nothing_is_logged_with_nothing_to_fold(self, config, caplog):
        with caplog.at_level(logging.INFO):
            check_memory_maintenance(config)
        assert "olded" not in caplog.text

    def test_the_rooms_retention_comes_first(self, config):
        config.channel_sleep_cycle.memory_retention_days = 30
        self._twins(config, created_at="2026-01-01 00:00:00")
        with db.get_db(config.db_path) as conn:
            run_channel_memory_maintenance(conn, config)
            assert rows(conn) == [("alice", None, "0")]

    def test_a_failure_is_logged_and_the_next_day_goes_on(self, config, caplog, monkeypatch):
        monkeypatch.setattr(memory_search, "_FOLD_BATCH", 1)
        before = self._twins(config, 3)
        delete, calls = memory_search.delete_chunk_ids, []

        def fails_on_the_second(conn, ids):
            calls.append(ids)
            delete(conn, ids)
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")

        with db.get_db(config.db_path) as conn:
            with patch.object(memory_search, "delete_chunk_ids", fails_on_the_second):
                assert run_channel_memory_maintenance(conn, config) == ["r"]
            assert not conn.in_transaction
            assert len(rows(conn)) == 5
            assert read_sets(conn) == before
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1 and "disk I/O error" in errors[0]

        check_memory_maintenance(config)
        with db.get_db(config.db_path) as conn:
            assert len(rows(conn)) == 3
            assert read_sets(conn) == before


@pytest.mark.ml
class TestWithTheRealModel:
    """`uv sync --all-extras`, then `-m ml -n0`."""

    def test_a_folded_turn_is_found_by_meaning_from_both_sides(self, conn, monkeypatch):
        pytest.importorskip("tokenizers")
        pytest.importorskip("sqlite_vec")
        monkeypatch.setattr(memory_search, "_vec_available", None)
        monkeypatch.setattr(memory_search, "_vec_failure", None)
        turns = {
            1: ("When is the dentist appointment?", "On Tuesday at nine in the morning."),
            2: ("Which paint did we choose?", "A pale green for the kitchen walls."),
            3: ("How long is the drive?", "About four hours with one stop. " * 200),
        }
        for task_id, (asked, answered) in turns.items():
            for namespace in ("alice", "channel:r"):
                assert index_conversation(conn, namespace, task_id, asked, answered)

        def stored():
            return {
                (r[0], r[1]): r[2] for r in conn.execute(
                    "SELECT mc.source_id, mc.chunk_index, v.embedding FROM memory_chunks mc "
                    "JOIN memory_chunks_vec v ON v.chunk_id = mc.id WHERE mc.user_id = 'alice'")
            }

        vectors_before, before = stored(), read_sets(conn)
        assert len(vectors_before) > 3 and all(len(v) == 384 * 4 for v in vectors_before.values())
        # The second turn's vector is on the room's row alone.
        conn.execute("DELETE FROM memory_chunks_vec WHERE chunk_id IN "
                     "(SELECT id FROM memory_chunks WHERE user_id = 'alice' AND source_id = '2')")
        conn.commit()

        def nearest(namespace, words):
            return [(h.source_id, h.content) for h in memory_search._search_vec(
                conn, namespace, words, 3)]

        questions = ("a visit to the tooth doctor", "colour of the room", "travel time by car")
        seen = {words: nearest("channel:r", words) for words in questions}
        assert [hits[0][0] for hits in seen.values()] == ["1", "2", "3"]

        assert fold_room_copies(conn) == len(vectors_before)

        assert stored() == vectors_before
        assert {r[0] for r in conn.execute("SELECT chunk_id FROM memory_chunks_vec")} \
            == set(table(conn))
        assert read_sets(conn) == before
        for words, hits in seen.items():
            assert nearest("channel:r", words) == nearest("alice", words) == hits
