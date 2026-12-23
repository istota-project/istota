"""``init_db`` on an up-to-date module database takes no write lock (#1430).

The web routes, the skill CLIs and the nav badges call it before every read, so
a schema pass there makes each read wait for whatever is writing.
"""

import hashlib
import sqlite3
import threading

import pytest

from istota.briefings import db as briefings_db
from istota.feeds import db as feeds_db
from istota.lib import sqlite_util
from istota.location import db as location_db

MODULES = {"location": location_db, "feeds": feeds_db, "briefings": briefings_db}
# An index the schema pass makes, dropped to stand for one an upgrade adds.
INDEXES = {
    location_db: "idx_location_pings_visit",
    feeds_db: "idx_entries_feed_fetched_unstarred",
    briefings_db: "idx_archive_unread",
}


@pytest.fixture(params=sorted(MODULES))
def module(request):
    return MODULES[request.param]


@pytest.fixture
def path(module, tmp_path):
    path = tmp_path / "module.db"
    module.init_db(path)
    return path


def _schema(path):
    """Every object and column, without the SQL text."""
    conn = sqlite3.connect(path)
    try:
        objects = conn.execute(
            "SELECT type, name, tbl_name FROM sqlite_master ORDER BY type, name").fetchall()
        columns = [
            (name, *column[1:])
            for kind, name, _table in objects if kind == "table"
            for column in conn.execute(f'PRAGMA table_info("{name}")')
        ]
    finally:
        conn.close()
    return objects, columns


def _execute(path, sql):
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        return conn.execute(sql).fetchone()
    finally:
        conn.close()


def _put_behind(module, path):
    _execute(path, f"DROP INDEX {INDEXES[module]}")
    _execute(path, "UPDATE schema_meta SET value = '1' WHERE key = 'version'")


def _init_while_locked(module, path):
    """Whether ``init_db`` returns while another connection holds the write lock."""
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    worker = threading.Thread(target=module.init_db, args=(path,), daemon=True)
    try:
        worker.start()
        worker.join(1.5)
        return not worker.is_alive()
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        worker.join(10)


def test_a_current_database_is_not_locked(module, path):
    assert _init_while_locked(module, path)


def test_a_database_behind_is_brought_up_and_waits_for_the_writer(module, path):
    before = _schema(path)
    _put_behind(module, path)

    assert not _init_while_locked(module, path)
    assert _schema(path) == before
    assert _execute(path, "SELECT value FROM schema_meta WHERE key = 'version'") == (
        str(module.SCHEMA_VERSION),)


def test_an_interrupted_upgrade_is_finished_by_the_next_open(module, path, monkeypatch):
    """The version is stamped last, or the next open would take it for done."""
    before = _schema(path)
    _put_behind(module, path)
    with monkeypatch.context() as patch:
        patch.setattr(module, "SCHEMA_SQL", "SELECT 1;\nnot sql;")
        with pytest.raises(sqlite3.Error):
            module.init_db(path)
    assert not sqlite_util.schema_is_current(path, module.SCHEMA_VERSION)

    module.init_db(path)
    assert _schema(path) == before


def test_a_database_replaced_under_the_process_is_checked_again(module, path, tmp_path):
    """A restore puts another file at the path; nothing remembers the old one."""
    before = _schema(path)
    for suffix in ("", "-wal", "-shm"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    module.init_db(path)
    assert _schema(path) == before

    _execute(path, "PRAGMA journal_mode = DELETE")
    module.init_db(path)
    assert _execute(path, "PRAGMA journal_mode") == ("wal",)


def test_concurrent_first_opens_of_a_location_database_all_succeed(tmp_path):
    path = tmp_path / "cold" / "location.db"
    start = threading.Barrier(8)
    errors = []

    def open_it():
        start.wait()
        try:
            location_db.init_db(path)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=open_it) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert sqlite_util.schema_is_current(path, location_db.SCHEMA_VERSION)
    assert _execute(path, "SELECT 1 FROM schema_meta WHERE key = 'schema_only_at'") == (1,)


@pytest.mark.parametrize("content", [None, b"", b"not a database" * 100])
def test_a_file_that_is_no_database_is_not_current(tmp_path, content):
    path = tmp_path / "x.db"
    if content is not None:
        path.write_bytes(content)
    assert not sqlite_util.schema_is_current(path, 1)
    assert path.exists() == (content is not None)


# A database at the current version skips the schema pass, so a table, column or
# index added without raising SCHEMA_VERSION would never reach one that exists.
# On a failure here: raise the module's version, then record the new pair.
SCHEMAS = {
    "location": (6, "0faa11901414a519"),
    "feeds": (12, "26427ed2b785b66a"),
    "briefings": (3, "dca5a3f173e68db2"),
}


@pytest.mark.parametrize("name", sorted(SCHEMAS))
def test_a_schema_change_raises_the_version(name, tmp_path):
    path = tmp_path / "module.db"
    MODULES[name].init_db(path)
    digest = hashlib.sha256(repr(_schema(path)).encode()).hexdigest()[:16]
    assert (MODULES[name].SCHEMA_VERSION, digest) == SCHEMAS[name]
