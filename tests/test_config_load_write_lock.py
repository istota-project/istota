"""Loading the config on a migrated database takes no write lock (ISSUE-1532).

The All users reconciliation and two one-time migrations opened a write on every
load, so each command waited out the busy timeout, once for each, whenever
another process held the lock.
"""

import json
import sqlite3
import sys
from contextlib import contextmanager

import pytest

from istota import cli, db, user_briefings, user_profiles
from istota.config import load_config
from istota.groups.system import refresh_all_users
from istota.lib import sqlite_util, toml_write


@pytest.fixture
def install(tmp_path, monkeypatch):
    """An upgraded install with one retired default briefing, not yet loaded."""
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "x" * 64)
    (tmp_path / "admins").write_text("alice\n")
    database = tmp_path / "framework.db"
    db.init_db(database)
    for user in ("alice", "bob"):
        user_profiles.provision_user(database, user, {})
    with db.get_db(database) as conn:
        conn.execute("DROP TABLE group_briefing_migrations")
    db.init_db(database)
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(database), "workspace_path": str(tmp_path / "workspace"),
        "briefings": {"shared_blocks": []},
        "default_briefings": [{
            "name": "daily", "title": "Daily", "cron": "0 7 * * *", "output": "email",
            "blocks": [{"title": "News", "render_mode": "structured", "sources": [
                {"kind": "shared_block", "config": {"name": "news"}}]}]}],
    }))
    return path, database


@contextmanager
def write_lock(database):
    holder = sqlite3.connect(database, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        yield
        holder.execute("ROLLBACK")
    finally:
        holder.close()


@pytest.fixture
def statements(monkeypatch):
    """Every statement run through `sqlite_util`, with no wait for a lock."""
    seen = []
    connect = sqlite_util.connect

    def traced(path, **options):
        conn = connect(path, **{**options, "timeout": 0, "busy_timeout_ms": None})
        conn.set_trace_callback(seen.append)
        return conn

    monkeypatch.setattr(sqlite_util, "connect", traced)
    return seen


def _writes(statements):
    verbs = ("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "ALTER", "DROP")
    return [text for text in statements if text.lstrip().upper().startswith(verbs)]


def test_a_load_with_nothing_to_migrate_never_asks_for_the_write_lock(install, statements):
    path, database = install
    load_config(path)
    statements.clear()

    with write_lock(database):
        config = load_config(path)

    assert [item.name for item in config.users["alice"].briefings] == ["daily"]
    assert any("group_briefing_migrations" in text for text in statements)
    assert _writes(statements) == []


def _all_users(database):
    with db.get_db(database) as conn:
        group = conn.execute("SELECT group_id FROM groups WHERE system_key='all_users'").fetchone()
        return db.list_group_members(conn, group["group_id"])


def test_a_load_still_reconciles_all_users_when_the_accounts_moved(install):
    path, database = install
    load_config(path)
    assert _all_users(database) == ["alice", "bob"]
    with db.get_db(database) as conn:
        # Behind the lifecycle hooks, so only the reconciliation can see it.
        conn.execute("UPDATE web_auth_identities SET disabled=1 WHERE user_id='bob'")
        conn.execute("DELETE FROM user_profiles WHERE user_id='bob'")
        conn.execute("INSERT INTO user_profiles (user_id) VALUES ('carol')")

    load_config(path)

    assert _all_users(database) == ["alice", "carol"]


@pytest.mark.parametrize("owns", ["resource", "briefing"])
def test_an_owner_with_no_account_does_not_join_and_leave_again(install, statements, owns):
    path, database = install
    load_config(path)
    if owns == "resource":
        with db.get_db(database) as conn:
            db.add_user_resource(conn, user_id="carol", resource_type="folder",
                                 resource_path="/Docs", display_name="Docs")
    else:
        user_briefings.ensure_briefing(database, user_id="carol", name="weekly", cron="0 7 * * 1")
    refresh_all_users(load_config(path), provision=True)
    assert _all_users(database) == ["alice", "bob"]
    statements.clear()

    with write_lock(database):
        load_config(path)

    assert _writes(statements) == []


def test_a_start_with_nothing_to_reconcile_takes_no_write_lock(install, statements):
    path, database = install
    config = load_config(path)
    statements.clear()

    with write_lock(database):
        refresh_all_users(config, provision=True)

    assert statements and _writes(statements) == []


def test_a_retired_resource_row_is_still_dropped_on_a_migrated_database(install):
    path, database = install
    load_config(path)
    with db.get_db(database) as conn:
        db.add_user_resource(conn, user_id="alice", resource_type="karakeep",
                             resource_path="karakeep", display_name="Bookmarks")

    load_config(path)

    with db.get_db(database) as conn:
        assert db.get_user_resources(conn, "alice") == []


def test_a_cleanup_blocked_by_the_lock_is_reported(install, statements, caplog):
    path, database = install
    load_config(path)
    with db.get_db(database) as conn:
        db.add_user_resource(conn, user_id="alice", resource_type="karakeep",
                             resource_path="karakeep", display_name="Bookmarks")

    with write_lock(database):
        config = load_config(path)

    assert "obsolete resource cleanup failed: database is locked" in caplog.text
    assert config.users["alice"].resources == []


def _set_record(database, key, change):
    with db.get_db(database) as conn:
        data = json.loads(conn.execute(
            "SELECT data_json FROM group_briefing_migrations WHERE legacy_key=?", (key,)).fetchone()[0])
        change(data)
        conn.execute("UPDATE group_briefing_migrations SET data_json=? WHERE legacy_key=?",
                     (json.dumps(data), key))


def _state(database):
    with db.get_db(database) as conn:
        row = conn.execute("SELECT state FROM group_briefing_migrations WHERE legacy_key='default:daily'").fetchone()
        return row and row[0]


def test_an_interrupted_preservation_resumes_on_the_next_load(install):
    path, database = install
    load_config(path)
    with db.get_db(database) as conn:
        conn.execute("UPDATE group_briefing_migrations SET state='preserving' WHERE legacy_key='default:daily'")
        conn.execute("DELETE FROM briefing_configs WHERE user_id='bob'")
    _set_record(database, "default:daily", lambda data: data["users"]["bob"].update(preserved=False))

    load_config(path)

    assert _state(database) == "preserved"
    assert user_briefings.get_briefing(database, "bob", "daily") is not None


def test_a_captured_default_with_no_record_is_still_preserved(install):
    path, database = install
    load_config(path)
    with db.get_db(database) as conn:
        conn.execute("DELETE FROM group_briefing_migrations WHERE legacy_key='default:daily'")

    load_config(path)

    assert _state(database) == "preserved"


def test_a_command_on_a_locked_database_ends_in_one_line(install, statements, monkeypatch, capsys):
    path, database = install  # not loaded yet, so the capture still has to write
    monkeypatch.setattr(sys, "argv", ["istota", "-c", str(path), "user", "list"])

    with write_lock(database), pytest.raises(SystemExit) as stopped:
        cli.main()

    assert stopped.value.code == 1
    err = capsys.readouterr().err
    assert err.splitlines()[-1].startswith("Error: a database is locked")
    assert "Traceback" not in err


def test_another_database_error_still_raises(monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: tasks")

    monkeypatch.setattr(cli, "load_config", broken)
    monkeypatch.setattr(sys, "argv", ["istota", "user", "list"])

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        cli.main()
