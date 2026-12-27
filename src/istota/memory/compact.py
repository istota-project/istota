"""Give the empty space of the memory index's database back to the disk.

sqlite-vec does not reuse the slot of a deleted vector, the text index keeps
deleted entries until it is optimized, and SQLite does not shrink a file without
a `VACUUM`. `report` counts that space and writes nothing. `apply` rebuilds the
vector table, optimizes the text index and vacuums, in a child process: SQLite
reads `SQLITE_TMPDIR` once, when it starts, and the containers' /tmp is memory,
so the temporary copy goes beside the database only in a process started with
the variable set. `python -m istota.memory.compact DB` is that child.

Every step leaves a usable database, so a run that stops can be repeated.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from istota.lib import sqlite_util
from istota.memory.search import VEC_TABLE_DDL, enable_vec_extension
from istota.sandbox.child_env import clean_env

EXIT_FAILED, EXIT_REFUSED = 1, 2

TEMP_DIR = ".compact-tmp"
#: sqlite-vec gives a table its room in blocks of this many slots.
_VECTOR_BLOCK = 1024
_VECTOR_BYTES = 384 * 4
_MIB = 1024 * 1024
_SPACE_MARGIN = 64 * _MIB
_BUSY_SECONDS = 5

_IN_USE = "something still has the database open. Stop the daemon and the web process, and run it again"


class CompactRefused(Exception):
    """Nothing was written."""


class CompactFailed(Exception):
    pass


#: What `failure_line` turns into one line.
FAILURES = (CompactFailed, sqlite3.Error, OSError)


@dataclass(frozen=True)
class CompactReport:
    file_bytes: int
    page_size: int
    pages: int
    free_pages: int
    has_vectors: bool
    vectors_load: bool
    #: Vectors whose row is there; the other slots are empty or orphaned.
    vectors: int
    vector_slots: int
    text_index_bytes: int
    needed_bytes: int
    disk_free_bytes: int


def _vector_slots(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """(slots in use, slots), or None without a vector table. Needs no sqlite-vec."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'memory_chunks_vec'").fetchone():
        return None
    used = conn.execute(
        "SELECT COUNT(*) FROM memory_chunks_vec_rowids WHERE rowid IN (SELECT id FROM memory_chunks)"
    ).fetchone()[0]
    slots = conn.execute("SELECT COALESCE(SUM(size), 0) FROM memory_chunks_vec_chunks").fetchone()[0]
    return used, slots


def report(db_path: Path) -> CompactReport:
    """The sizes, on a connection that writes nothing."""
    with contextlib.closing(sqlite_util.connect_read_only(db_path)) as conn:
        page_size, pages, free_pages = (
            conn.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("page_size", "page_count", "freelist_count"))
        found = _vector_slots(conn)
        vectors, slots = found or (0, 0)
        text_index = conn.execute(
            "SELECT COALESCE(SUM(LENGTH(block)), 0) FROM memory_chunks_fts_data").fetchone()[0]
        return CompactReport(
            file_bytes=os.stat(db_path).st_size,
            page_size=page_size,
            pages=pages,
            free_pages=free_pages,
            has_vectors=found is not None,
            vectors_load=found is None or enable_vec_extension(conn),
            vectors=vectors,
            vector_slots=slots,
            text_index_bytes=text_index,
            # A copy in the temporary directory and one in the write-ahead log.
            needed_bytes=2 * (pages - free_pages) * page_size + _SPACE_MARGIN,
            disk_free_bytes=shutil.disk_usage(Path(db_path).parent).free,
        )


def refusal(found: CompactReport) -> str | None:
    """Why the database may not be compacted now, or None."""
    from istota.maintenance import db_restore

    if db_restore._daemon_running():
        return "the daemon is running, stop it first"
    if found.disk_free_bytes < found.needed_bytes:
        return (f"it needs {_mib(found.needed_bytes, up=True)} of free space beside the database, "
                f"and {_mib(found.disk_free_bytes)} is free")
    if not found.vectors_load:
        return "the index has vectors and sqlite-vec does not load, so they cannot be copied"
    return None


def little_to_gain(found: CompactReport) -> bool:
    return (found.free_pages * 100 < found.pages
            and found.vector_slots - found.vectors < _VECTOR_BLOCK)


def _mib(size: int, *, up: bool = False) -> str:
    """Rounded down, or up, so that a shortage never reads as two equal numbers."""
    tenths = (-(-size * 10 // _MIB)) if up else size * 10 // _MIB
    return f"{tenths / 10:,.1f} MiB"


def describe(found: CompactReport) -> list[str]:
    vectors = "none"
    if found.has_vectors:
        empty = found.vector_slots - found.vectors
        vectors = (f"{found.vectors:,} of {found.vector_slots:,} slots in use, "
                   f"{_mib(empty * _VECTOR_BYTES)} empty")
    return [
        f"database file: {_mib(found.file_bytes)}, {found.free_pages:,} free pages "
        f"({_mib(found.free_pages * found.page_size)})",
        f"vectors: {vectors}",
        f"text index: {_mib(found.text_index_bytes)}",
        f"free space: {_mib(found.needed_bytes, up=True)} needed for --apply, "
        f"{_mib(found.disk_free_bytes)} free",
    ]


def failure_line(exc: BaseException) -> str:
    text = " ".join(str(exc).split()) or type(exc).__name__
    # The low byte: SQLite gives BUSY and LOCKED in several forms.
    if (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    ):
        return f"{text}: {_IN_USE}"
    return text


# --- the parent --------------------------------------------------------------


def _command(db_path: Path) -> list[str]:
    return [sys.executable, "-I", "-m", "istota.memory.compact", str(db_path)]


def apply(db_path: Path) -> None:
    """Run the child with its temporary directory beside `db_path`."""
    directory = Path(db_path).parent
    held = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # A second run would take the directory from under the first, and SQLite
        # would go on in /tmp. The child inherits the lock, so it outlives us.
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CompactRefused("another compact of this database is running") from None
        try:
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(TEMP_DIR, dir_fd=held)
            os.mkdir(TEMP_DIR, 0o700, dir_fd=held)
        except OSError as exc:
            raise CompactRefused(
                f"{directory / TEMP_DIR} cannot be made: {failure_line(exc)}") from None
        try:
            child = subprocess.run(
                _command(db_path),
                env=clean_env(SQLITE_TMPDIR=str(directory / TEMP_DIR)),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, errors="replace", pass_fds=(held,),
            )
        finally:
            shutil.rmtree(TEMP_DIR, dir_fd=held, ignore_errors=True)
    finally:
        os.close(held)
    if child.returncode < 0:
        raise CompactFailed(
            f"the process was ended by signal {-child.returncode}. The database is usable, run it again")
    if child.returncode:
        said = [line for line in child.stderr.splitlines() if line.strip()]
        raise CompactFailed(said[-1] if said else f"the process ended with status {child.returncode}")


# --- the child ---------------------------------------------------------------


def _connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite_util.connect(
        db_path, timeout=_BUSY_SECONDS, busy_timeout_ms=None, row_factory=False, create=False)
    conn.execute("PRAGMA temp_store = FILE")
    return conn


def _fill_vectors(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO memory_chunks_vec (chunk_id, embedding) "
        "SELECT chunk_id, embedding FROM temp.compact_vectors ORDER BY chunk_id")


def _rebuild_vectors(conn: sqlite3.Connection) -> None:
    """The vector table again, with the vectors whose row is there and no empty
    blocks, in one transaction. A rename would leave its other tables behind."""
    if not enable_vec_extension(conn):
        raise CompactFailed("sqlite-vec does not load, so the vectors cannot be copied")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        used, _slots = _vector_slots(conn) or (0, 0)
        conn.execute("CREATE TEMP TABLE compact_vectors (chunk_id INTEGER PRIMARY KEY, embedding BLOB)")
        copied = conn.execute(
            "INSERT INTO temp.compact_vectors SELECT chunk_id, embedding FROM memory_chunks_vec "
            "WHERE chunk_id IN (SELECT id FROM memory_chunks)").rowcount
        conn.execute("DROP TABLE memory_chunks_vec")
        conn.execute(VEC_TABLE_DDL)
        _fill_vectors(conn)
        written = conn.execute("SELECT COUNT(*) FROM memory_chunks_vec").fetchone()[0]
        differing = conn.execute(
            "SELECT COUNT(*) FROM temp.compact_vectors c "
            "LEFT JOIN memory_chunks_vec v ON v.chunk_id = c.chunk_id "
            "WHERE c.embedding IS NULL OR v.embedding IS NOT c.embedding").fetchone()[0]
        if differing or not used == copied == written:
            raise CompactFailed(
                f"the rebuilt vectors are not the ones that were there ({used:,} vectors, "
                f"{copied:,} copied, {written:,} written, {differing:,} different). "
                "The vector table was put back as it was")


def _optimize_text_index(conn: sqlite3.Connection) -> None:
    with conn:
        for command in ("optimize", "integrity-check"):
            conn.execute("INSERT INTO memory_chunks_fts (memory_chunks_fts) VALUES (?)", (command,))


def run(db_path: Path) -> CompactReport:
    """Compact in this process. The temporary copy goes where SQLite puts it."""
    # A connection for each step, so that its temporary files go before the next.
    with contextlib.closing(_connect(db_path)) as conn:
        found = _vector_slots(conn)
        if found and found[1] - found[0] >= _VECTOR_BLOCK:
            _rebuild_vectors(conn)
    with contextlib.closing(_connect(db_path)) as conn:
        _optimize_text_index(conn)
    with contextlib.closing(_connect(db_path)) as conn:
        conn.execute("VACUUM")
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if busy:
            raise CompactFailed(f"the file has not shrunk: {_IN_USE}")
    return report(db_path)


def main(argv: list[str] | None = None) -> int:
    (db_path,) = sys.argv[1:] if argv is None else argv
    try:
        run(Path(db_path))
    except FAILURES as exc:
        print(failure_line(exc), file=sys.stderr)
        return EXIT_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
