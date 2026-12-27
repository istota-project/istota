"""`istota memory compact`: the empty space of the database file, given back.

It rebuilds the vector table and rewrites the whole framework database, so most
of these are about what a refused, failed or repeated run leaves behind.
"""
import dataclasses
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
import random
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from istota import cli, db
from istota.maintenance import db_restore
from istota.memory import compact
from istota.memory import search as memory_search
from istota.memory.search import VEC_TABLE_DDL, ensure_vec_table, index_conversation, search

from .test_memory_fold import fts_is_sound
from .test_memory_room_rows import add_row

BLOCK = 1024
#: Words of the fixture's rows, which no output may repeat.
WORDS = ["cottonwood", "heronstone", "quokkafern", "marlinspike", "tamarisk", "osprey", "gannet"]


def _embedding(seed):
    rng = random.Random(seed)
    return struct.pack("384f", *(rng.uniform(-1, 1) for _ in range(384)))


def _add_rows(conn, count):
    rng = random.Random(7)
    for i in range(1, count + 1):
        words = " ".join(rng.choice(WORDS) for _ in range(60))
        add_row(conn, "alice" if i % 3 else "bob", f"{words} number{i}", source_id=i,
                room="channel:r" if i % 5 == 0 else None, created_at="2026-03-01 12:00:00")


@pytest.fixture(scope="module")
def plain_file(tmp_path_factory):
    """An index with half its rows deleted, and no vector table."""
    path = tmp_path_factory.mktemp("plain") / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        _add_rows(conn, 3000)
        conn.commit()
        conn.execute("DELETE FROM memory_chunks WHERE id % 2 = 0")
    return path


@pytest.fixture(scope="module")
def vector_file(tmp_path_factory):
    """3,000 vectors in three blocks, 1,498 of them of a row that is there.

    Row 1 has no vector, and vector 9001 has no row."""
    pytest.importorskip("sqlite_vec")
    path = tmp_path_factory.mktemp("vectors") / "istota.db"
    db.init_db(path)
    memory_search._vec_available = None
    with db.get_db(path) as conn:
        assert ensure_vec_table(conn), memory_search._vec_failure
        _add_rows(conn, 3000)
        conn.executemany("INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                         [(i, _embedding(i)) for i in (*range(1, 3000), 9001)])
        conn.commit()
        conn.execute("DELETE FROM memory_chunks WHERE id % 2 = 0")
        conn.execute("DELETE FROM memory_chunks_vec WHERE chunk_id % 2 = 0 OR chunk_id = 1")
    return path


def _copy(source, tmp_path):
    directory = tmp_path / "db"
    directory.mkdir()
    return shutil.copy(source, directory / "istota.db")


@pytest.fixture(autouse=True)
def no_daemon(monkeypatch, tmp_path):
    """The lock of a daemon that is not there, whatever runs on this machine."""
    lock = tmp_path / "daemon.lock"
    monkeypatch.setattr(db_restore, "_daemon_running",
                        functools.partial(db_restore._daemon_running, lock))
    monkeypatch.setattr(memory_search, "_vec_available", None)
    monkeypatch.setattr(memory_search, "_vec_failure", None)
    return lock


@pytest.fixture
def plain(plain_file, tmp_path):
    return _copy(plain_file, tmp_path)


@pytest.fixture
def filled(vector_file, tmp_path):
    return _copy(vector_file, tmp_path)


@pytest.fixture
def verb(monkeypatch, capfd, tmp_path):
    """Runs the verb on a database, through the parser. Returns (exit code, stdout, stderr)."""
    def run(db_path, *args):
        config = tmp_path / "config.toml"
        config.write_text(f'db_path = "{db_path}"\n')
        monkeypatch.setattr(sys, "argv", ["istota", "-c", str(config), "memory", "compact", *args])
        capfd.readouterr()
        try:
            cli.main()
            code = 0
        except SystemExit as exc:
            code = exc.code
        out, err = capfd.readouterr()
        assert not any(word in out + err for word in WORDS), "chunk text was printed"
        return code, out, err
    return run


def files(db_path):
    """What is beside the database, whole."""
    found = {}
    for path in sorted(db_path.parent.rglob("*")):
        info = path.lstat()
        plain = stat.S_ISREG(info.st_mode)
        found[path.name] = (
            oct(info.st_mode), hashlib.sha256(path.read_bytes()).hexdigest() if plain else None)
    return found


def opened(db_path):
    conn = sqlite3.connect(db_path)
    memory_search.enable_vec_extension(conn)
    return conn


def contents(db_path):
    """Every row of the index and of a few tables beside it."""
    conn = opened(db_path)
    try:
        found = {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()
            for table in ("memory_chunks", "user_profiles", "istota_kv", "sqlite_master")
            if table != "sqlite_master"
        }
        found["objects"] = conn.execute(
            "SELECT type, name FROM sqlite_master ORDER BY 1, 2").fetchall()
        conn.row_factory = sqlite3.Row
        found["hits"] = [
            [(h.chunk_id, h.score) for h in search(conn, reader, words, vector=False, limit=20)]
            for reader in ("alice", "bob", "channel:r") for words in ("cottonwood", "osprey gannet")
        ]
        assert all(found["hits"]) and fts_is_sound(conn)
        return found
    finally:
        conn.close()


def vectors(db_path):
    conn = opened(db_path)
    try:
        return dict(conn.execute("SELECT chunk_id, embedding FROM memory_chunks_vec"))
    finally:
        conn.close()


def nearest(db_path):
    conn = opened(db_path)
    try:
        return [conn.execute(
            "SELECT chunk_id, distance FROM memory_chunks_vec WHERE embedding MATCH ? AND k = 30 "
            "ORDER BY distance", (_embedding(seed),)).fetchall() for seed in (5, 77777)]
    finally:
        conn.close()


def blocks(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return [r[0] for r in conn.execute(
            "SELECT chunk_id FROM memory_chunks_vec_chunks ORDER BY 1")]
    finally:
        conn.close()


class TestTheReport:
    def test_it_says_what_is_empty(self, filled, verb):
        found = compact.report(filled)
        pages = found.file_bytes // found.page_size
        assert found.file_bytes == filled.stat().st_size
        assert 0 < found.free_pages < pages
        assert found.needed_bytes == 2 * (pages - found.free_pages) * found.page_size + 64 * 1048576
        assert abs(found.disk_free_bytes - shutil.disk_usage(filled.parent).free) < 1 << 30
        # The orphan is not in use, and row 1 has none.
        assert (found.vectors, found.vector_slots) == (1499, 3 * BLOCK)
        assert found.text_index_bytes > 100_000

        code, out, err = verb(filled)

        assert (code, err) == (0, "")
        for line in ("nothing was written", f"{found.free_pages:,} free pages",
                     "1,499 of 3,072 slots in use", "text index:", "MiB needed", "--apply"):
            assert line in out, line
        assert "little to give back" not in out

    def test_it_writes_nothing(self, filled, verb):
        before = files(filled)
        assert verb(filled)[0] == 0
        assert files(filled) == before == {"istota.db": before["istota.db"]}

    def test_it_reads_a_database_in_use_and_leaves_it_alone(self, plain, verb):
        writer = sqlite3.connect(plain)
        try:
            writer.execute("DELETE FROM memory_chunks WHERE id < 100")
            writer.commit()
            before = files(plain)
            assert "istota.db-wal" in before
            assert verb(plain)[0] == 0
            after = files(plain)
            # Readers mark themselves in the shared-memory file.
            assert {**after, "istota.db-shm": None} == {**before, "istota.db-shm": None}
        finally:
            writer.close()

    def test_no_vector_table(self, plain, verb):
        found = compact.report(plain)
        assert (found.has_vectors, found.vectors, found.vector_slots) == (False, 0, 0)
        assert "vectors: none" in verb(plain)[1]

    def test_little_to_give_back_is_said_and_apply_still_runs(self, filled, verb):
        assert verb(filled, "--apply")[0] == 0
        code, out, _err = verb(filled)
        assert code == 0 and "little to give back" in out
        assert verb(filled, "--apply")[0] == 0

    def test_a_refusal_to_come_is_named_and_the_report_still_succeeds(
            self, plain, verb, monkeypatch):
        monkeypatch.setattr(db_restore, "_daemon_running", lambda: True)
        code, out, _err = verb(plain)
        assert code == 0 and "would be refused now: the daemon is running" in out

    @pytest.mark.parametrize("args", [(), ("--apply",)])
    def test_a_database_that_is_not_there_is_not_made(self, tmp_path, verb, args):
        missing = tmp_path / "db" / "istota.db"
        missing.parent.mkdir()
        code, _out, err = verb(missing, *args)
        assert code == 1 and len(err.splitlines()) == 1 and "ERROR" in err
        assert compact.main([str(missing)]) == 1
        assert files(missing) == {}


class TestARefusal:
    """Exit 2, one line, and nothing written."""

    def _refused(self, verb, db_path):
        before = files(db_path)
        code, out, err = verb(db_path, "--apply")
        assert code == 2, err
        assert files(db_path) == before
        assert out == "" and len(err.splitlines()) == 1
        assert "REFUSE" in err and "nothing was written" in err
        return err

    def test_the_daemon_holds_its_lock(self, plain, verb, no_daemon):
        with open(no_daemon, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            assert "the daemon is running" in self._refused(verb, plain)
        assert verb(plain, "--apply")[0] == 0

    @pytest.mark.parametrize("short", [1, 0])
    def test_too_little_free_space_shows_both_numbers(self, plain, verb, monkeypatch, short):
        needed = compact.report(plain).needed_bytes
        usage = shutil.disk_usage(plain.parent)
        monkeypatch.setattr(compact.shutil, "disk_usage",
                            lambda _path: usage._replace(free=needed - short))
        if not short:
            assert verb(plain, "--apply")[0] == 0
            return
        needed_mib = f"{math.ceil(needed / 1048576 * 10) / 10:,.1f}"
        free_mib = f"{math.floor((needed - 1) / 1048576 * 10) / 10:,.1f}"
        err = self._refused(verb, plain)
        assert f"{needed_mib} MiB" in err and f"{free_mib} MiB" in err

    def test_vectors_that_could_not_be_read(self, filled, verb, monkeypatch):
        monkeypatch.setattr(memory_search, "_vec_available", False)
        assert "sqlite-vec" in self._refused(verb, filled)

    def test_the_extension_is_not_needed_without_a_vector_table(self, plain, verb, monkeypatch):
        monkeypatch.setattr(memory_search, "_vec_available", False)
        assert verb(plain, "--apply")[0] == 0

    def test_another_run_on_the_same_database(self, plain, verb):
        fd = os.open(plain.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            assert "another compact" in verb(plain, "--apply")[2]
            before = files(plain)
            assert verb(plain, "--apply")[0] == 2
            assert files(plain) == before
        finally:
            os.close(fd)


class TestCompacting:
    @pytest.mark.parametrize("linked", [False, True])
    def test_the_file_shrinks_and_every_reader_finds_the_same(self, filled, verb, linked, tmp_path):
        rows, before, near = contents(filled), vectors(filled), nearest(filled)
        size = compact.report(filled)
        path = filled
        if linked:
            path = tmp_path / "link.db"
            path.symlink_to(filled)

        code, out, err = verb(path, "--apply")

        assert (code, err) == (0, "")
        assert contents(filled) == rows
        orphan = before.pop(9001)
        assert len(before) == 1499 and orphan == _embedding(9001)
        assert vectors(filled) == before
        # A 31st comes in where the orphan was among the 30.
        for hits, was in zip(nearest(filled), near):
            kept = [hit for hit in was if hit[0] != 9001]
            assert len(kept) >= 29 and hits[:len(kept)] == kept
        after = compact.report(filled)
        assert (after.vectors, after.vector_slots) == (1499, 2 * BLOCK)
        assert after.free_pages == 0
        assert after.file_bytes < size.file_bytes * 0.8
        assert after.text_index_bytes < size.text_index_bytes
        assert list(files(filled)) == ["istota.db"]
        assert re.search(r"before\n.*of 3,072 slots.*after\n.*of 2,048 slots", out, re.S), out

    def test_without_a_vector_table(self, plain, verb):
        rows, size = contents(plain), plain.stat().st_size
        code, _out, err = verb(plain, "--apply")
        assert (code, err) == (0, "")
        assert contents(plain) == rows
        assert plain.stat().st_size < size
        assert ("table", "memory_chunks_vec") not in contents(plain)["objects"]

    def test_the_table_is_the_one_ensure_vec_table_makes(self, filled, tmp_path):
        compact.run(filled)
        conn = opened(filled)
        fresh = opened(tmp_path / "fresh.db")
        try:
            assert ensure_vec_table(fresh)
            of = "SELECT name, sql FROM sqlite_master WHERE name LIKE 'memory_chunks_vec%' ORDER BY 1"
            assert conn.execute(of).fetchall() == fresh.execute(of).fetchall()
            assert "memory_chunks_vec" in VEC_TABLE_DDL
            conn.execute("INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (2, ?)",
                         (_embedding(2),))
            assert conn.execute("SELECT embedding FROM memory_chunks_vec WHERE chunk_id = 2"
                                ).fetchone()[0] == _embedding(2)
        finally:
            conn.close()
            fresh.close()

    def test_fewer_dead_slots_than_a_block_are_left_and_a_vacuum_keeps_them_readable(
            self, filled, monkeypatch):
        """Blocks 1 and 3 stay under their numbers, by which sqlite-vec reads them."""
        conn = opened(filled)
        try:
            conn.execute("DELETE FROM memory_chunks_vec WHERE chunk_id BETWEEN 1 AND 2100")
            conn.executemany(
                "INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                [(i, _embedding(i)) for i in range(3, 1100, 2)])
            conn.commit()
        finally:
            conn.close()
        numbers, before, near = blocks(filled), vectors(filled), nearest(filled)
        found = compact.report(filled)
        assert numbers != list(range(1, len(numbers) + 1))
        assert found.vector_slots - found.vectors < BLOCK

        def rebuilt(_conn):
            raise AssertionError("the table was rebuilt")
        monkeypatch.setattr(compact, "_fill_vectors", rebuilt)
        compact.run(filled)

        assert blocks(filled) == numbers
        assert vectors(filled) == before
        assert nearest(filled) == near

    def test_every_vector_dead(self, filled):
        conn = opened(filled)
        conn.execute("DELETE FROM memory_chunks")
        conn.commit()
        conn.close()
        after = compact.run(filled)
        assert (after.vectors, after.vector_slots) == (0, 0)
        assert vectors(filled) == {}


class TestAFailure:
    @pytest.mark.parametrize("fault", [
        "UPDATE memory_chunks_vec SET embedding = "
        "(SELECT embedding FROM memory_chunks_vec WHERE chunk_id = 5) WHERE chunk_id = 1501",
        "DELETE FROM memory_chunks_vec WHERE chunk_id = 2999",
        "INSERT INTO memory_chunks_vec (chunk_id, embedding) "
        "SELECT 4444, embedding FROM memory_chunks_vec WHERE chunk_id = 5",
    ], ids=["one vector differs", "one is missing", "one too many"])
    def test_a_failed_comparison_leaves_the_index_untouched(
            self, filled, monkeypatch, capsys, fault):
        rows, before, near = contents(filled), vectors(filled), nearest(filled)
        report, numbers = compact.report(filled), blocks(filled)
        real = compact._fill_vectors

        def fill(conn):
            real(conn)
            conn.execute(fault)
        monkeypatch.setattr(compact, "_fill_vectors", fill)

        assert compact.main([str(filled)]) == 1

        err = capsys.readouterr().err
        assert len(err.splitlines()) == 1 and "vectors" in err
        assert (contents(filled), vectors(filled), nearest(filled)) == (rows, before, near)
        assert blocks(filled) == numbers
        left = compact.report(filled)
        assert left == dataclasses.replace(report, disk_free_bytes=left.disk_free_bytes)

        monkeypatch.setattr(compact, "_fill_vectors", real)
        assert compact.run(filled).vector_slots == 2 * BLOCK

    def test_a_vector_that_cannot_be_read(self, filled):
        conn = opened(filled)
        conn.execute("INSERT INTO memory_chunks_vec_rowids (rowid, chunk_id, chunk_offset) "
                     "VALUES (1, 99, 5)")
        conn.commit()
        conn.close()
        before = files(filled)
        with pytest.raises(sqlite3.OperationalError, match="vector data"):
            compact.run(filled)
        assert files(filled) == before

    def test_a_copy_that_left_a_vector_out(self, filled, monkeypatch):
        before = files(filled)
        monkeypatch.setattr(compact, "_vector_slots", lambda _conn: (1500, 3 * BLOCK))
        with pytest.raises(compact.CompactFailed, match="1,500 vectors, 1,499 copied"):
            compact.run(filled)
        assert files(filled) == before

    @pytest.mark.parametrize("optimized", [False, True])
    def test_a_damaged_text_index_fails_and_stays_as_it_was(self, plain, capsys, optimized):
        """There is nothing to optimize in an index that is, so only the check looks at it."""
        if optimized:
            compact.run(plain)
        conn = sqlite3.connect(plain)
        conn.execute("UPDATE memory_chunks_fts_data SET block = zeroblob(40) WHERE id > 100")
        conn.commit()
        damaged = conn.execute("SELECT * FROM memory_chunks_fts_data ORDER BY 1").fetchall()
        conn.close()
        assert compact.main([str(plain)]) == 1
        assert len(capsys.readouterr().err.splitlines()) == 1
        conn = sqlite3.connect(plain)
        assert conn.execute("SELECT * FROM memory_chunks_fts_data ORDER BY 1").fetchall() == damaged
        conn.close()

    def test_a_writer_holds_the_database(self, plain, verb):
        """Through the real child."""
        rows = contents(plain)
        writer = sqlite3.connect(plain)
        try:
            writer.execute("BEGIN IMMEDIATE")
            code, _out, err = verb(plain, "--apply")
        finally:
            writer.close()
        assert code == 1
        assert len(err.splitlines()) == 1 and "ERROR" in err
        assert "database is locked" in err and "still has the database open" in err
        assert contents(plain) == rows
        assert list(files(plain)) == ["istota.db"]
        assert verb(plain, "--apply")[0] == 0

    def test_a_reader_keeps_the_file_from_shrinking(self, plain, monkeypatch, capsys):
        monkeypatch.setattr(compact, "_BUSY_SECONDS", 0.05)
        size = plain.stat().st_size
        reader = sqlite3.connect(plain)
        try:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()
            assert compact.main([str(plain)]) == 1
        finally:
            reader.close()
        assert "still has the database open" in capsys.readouterr().err
        assert compact.run(plain).file_bytes < size

    def test_a_full_disk(self, plain, monkeypatch, capsys):
        def full(_conn):
            raise sqlite3.OperationalError("database or disk is full")
        monkeypatch.setattr(compact, "_optimize_text_index", full)
        assert compact.main([str(plain)]) == 1
        assert "database or disk is full" in capsys.readouterr().err


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    """A child that writes down what it was given and exits with `status`."""
    out = tmp_path / "given.json"

    def install(status=0, says="", then=""):
        script = (
            "import json, os, stat, sys\n"
            "tmp = os.environ['SQLITE_TMPDIR']\n"
            "inodes = []\n"
            "for fd in range(3, 64):\n"
            "    try: inodes.append(os.fstat(fd).st_ino)\n"
            "    except OSError: pass\n"
            "given = dict(env=dict(os.environ), argv=sys.argv[1:], held=os.listdir(tmp),\n"
            "             mode=stat.S_IMODE(os.lstat(tmp).st_mode), inodes=inodes)\n"
            f"open({str(out)!r}, 'w').write(json.dumps(given))\n"
            "open(tmp + '/left', 'w').close()\n"
            f"sys.stderr.write({says!r})\n{then}\nsys.exit({status})\n"
        )
        monkeypatch.setattr(
            compact, "_command", lambda path: [sys.executable, "-I", "-c", script, str(path)])
        return lambda: json.loads(out.read_text())
    return install


class TestTheChild:
    @pytest.mark.parametrize("status", [0, 1])
    def test_what_it_is_given_and_what_is_left(self, plain, verb, stand_in, monkeypatch, status):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "s1")
        monkeypatch.setenv("SQLITE_TMPDIR", "/somewhere")
        given = stand_in(status)

        assert verb(plain, "--apply")[0] == status

        seen, beside = given(), plain.parent / ".compact-tmp"
        # macOS and Python's locale coercion add their own.
        env = {k: v for k, v in seen["env"].items()
               if k not in ("__CF_USER_TEXT_ENCODING", "LC_CTYPE")}
        assert env == {"PATH": os.defpath, "LANG": "C.UTF-8", "SQLITE_TMPDIR": str(beside)}
        assert seen["argv"] == [str(plain)]
        assert (seen["mode"], seen["held"]) == (0o700, [])
        # The directory's lock, so that a child whose parent was killed keeps it.
        assert plain.parent.stat().st_ino in seen["inodes"]
        assert list(files(plain)) == ["istota.db"]

    def test_a_database_behind_a_link_is_copied_beside_the_file(
            self, plain, verb, stand_in, tmp_path):
        given = stand_in()
        link = tmp_path / "link.db"
        link.symlink_to(plain)
        assert verb(link, "--apply")[0] == 0
        assert given()["env"]["SQLITE_TMPDIR"] == str(plain.parent.resolve() / ".compact-tmp")

    def test_its_last_line_is_the_reason(self, plain, verb, stand_in):
        stand_in(1, says="a warning\ndatabase or disk is full\n")
        code, _out, err = verb(plain, "--apply")
        assert code == 1
        assert err == "istota memory compact: ERROR: database or disk is full\n"

    def test_a_child_that_was_killed(self, plain, verb, stand_in):
        stand_in(then="os.kill(os.getpid(), 9)")
        code, _out, err = verb(plain, "--apply")
        assert code == 1 and "signal 9" in err and len(err.splitlines()) == 1
        assert list(files(plain)) == ["istota.db"]

    def test_a_child_that_does_not_start(self, plain, verb, monkeypatch):
        monkeypatch.setattr(compact, "_command", lambda _path: ["/nonexistent/python"])
        code, _out, err = verb(plain, "--apply")
        assert code == 1 and len(err.splitlines()) == 1
        assert list(files(plain)) == ["istota.db"]


class TestTheTemporaryDirectory:
    def test_what_a_killed_run_left_is_replaced(self, plain, verb, stand_in):
        given = stand_in()
        left = plain.parent / ".compact-tmp"
        (left / "deeper").mkdir(parents=True, mode=0o755)
        (left / "etilqs_0").write_bytes(b"x")
        assert verb(plain, "--apply")[0] == 0
        assert (given()["mode"], given()["held"]) == (0o700, [])
        assert not left.exists()

    @pytest.mark.parametrize("dangling", [False, True])
    def test_a_link_there_is_refused_and_not_followed(self, plain, verb, stand_in, tmp_path, dangling):
        given = stand_in()
        elsewhere = tmp_path / "elsewhere"
        if not dangling:
            elsewhere.mkdir()
            (elsewhere / "kept").write_text("x")
        link = plain.parent / ".compact-tmp"
        link.symlink_to(elsewhere)

        code, _out, err = verb(plain, "--apply")

        assert code == 2 and ".compact-tmp" in err and "nothing was written" in err
        assert link.is_symlink()
        assert not dangling or not elsewhere.exists()
        assert dangling or os.listdir(elsewhere) == ["kept"]
        with pytest.raises(OSError) as missing:
            given()
        assert missing.value.errno == errno.ENOENT, "the child ran"

    def test_a_file_there_is_refused_and_kept(self, plain, verb, stand_in):
        stand_in()
        (plain.parent / ".compact-tmp").write_text("mine")
        before = files(plain)
        assert verb(plain, "--apply")[0] == 2
        assert files(plain) == before


@pytest.mark.linux
class TestWhereTheVacuumWrites:
    """SQLite takes its directory from the environment it was started in.

    The stack's root is read-only and its /tmp is memory, so a temporary copy
    anywhere else is one the containers have no room for."""

    @pytest.fixture
    def large(self, plain):
        if sys.platform != "linux":
            pytest.skip("reads /proc")
        conn = sqlite3.connect(plain)
        conn.execute("CREATE TABLE filler (body BLOB)")
        conn.executemany("INSERT INTO filler VALUES (randomblob(1000000))", [()] * 150)
        conn.commit()
        conn.close()
        return plain

    @staticmethod
    def _watched(seen):
        """`subprocess.run`, looking at the child's open files until it ends."""
        def run(argv, **kwargs):
            process = subprocess.Popen(argv, **kwargs)
            while process.poll() is None:
                fds = f"/proc/{process.pid}/fd"
                try:
                    for fd in os.listdir(fds):
                        target = os.readlink(f"{fds}/{fd}")
                        if "etilqs_" in target:
                            seen.add(os.path.dirname(target))
                except OSError:
                    pass
                time.sleep(0.001)
            return SimpleNamespace(returncode=process.returncode, stderr=process.stderr.read())
        return run

    def _apply(self, db_path, monkeypatch):
        seen = set()
        monkeypatch.setattr(compact, "subprocess", SimpleNamespace(
            run=self._watched(seen), PIPE=subprocess.PIPE, DEVNULL=subprocess.DEVNULL))
        compact.apply(db_path)
        return seen

    def test_the_child_writes_beside_the_database(self, large, monkeypatch):
        assert self._apply(large, monkeypatch) == {str(large.parent / ".compact-tmp")}
        assert not (large.parent / ".compact-tmp").exists()

    def test_control_the_variable_set_in_the_running_process_is_ignored(self, large, monkeypatch):
        script = (
            "import os, sys\n"
            "wanted = os.environ.pop('SQLITE_TMPDIR')\n"
            "from istota.memory import compact\n"
            "os.environ['SQLITE_TMPDIR'] = wanted\n"
            "sys.exit(compact.main(sys.argv[1:]))\n"
        )
        monkeypatch.setattr(
            compact, "_command", lambda path: [sys.executable, "-I", "-c", script, str(path)])
        seen = self._apply(large, monkeypatch)
        assert seen and str(large.parent / ".compact-tmp") not in seen


@pytest.mark.ml
class TestWithTheRealModel:
    """`uv sync --all-extras`, then `-m ml -n0`."""

    def test_a_turn_is_found_by_meaning_as_before(self, db_path, verb):
        pytest.importorskip("tokenizers")
        pytest.importorskip("sqlite_vec")
        turns = [
            ("When is the dentist appointment?", "On Tuesday at nine in the morning."),
            ("Which paint did we choose?", "A pale green for the kitchen walls."),
            ("How long is the drive?", "About four hours with one stop."),
        ]
        with db.get_db(db_path) as conn:
            for task_id, (asked, answered) in enumerate(turns, 1):
                assert index_conversation(conn, "alice", task_id, asked, answered)
            conn.executemany("INSERT INTO memory_chunks_vec (chunk_id, embedding) VALUES (?, ?)",
                             [(i, _embedding(i)) for i in range(100, 2200)])

        def found():
            with db.get_db(db_path) as conn:
                return [
                    [(h.chunk_id, h.score) for h in search(conn, "alice", words)]
                    for words in ("the tooth doctor", "colour of the room", "travel time by car")
                ]
        before = found()
        assert [hits[0][0] for hits in before] == [1, 2, 3]
        assert verb(db_path, "--apply")[0] == 0
        assert found() == before
        assert len(vectors(db_path)) == 3 and blocks(db_path) == [1]
