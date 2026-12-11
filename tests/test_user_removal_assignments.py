"""Removing a user stops and archives their assignments and tasks (#1251).

A removed user's live assignment kept waking at its cadence, each wake a model
run for an account that no longer existed, and their queued tasks still ran.
A re-created account under the id then listed the assignments and could
answer a task parked on the previous person's question.
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from istota import db, user_profiles
from istota.assignments import charter, store, wakes
from istota.config import UserConfig
from istota.maintenance import removal_archive

BUDGET = {"max_cost_usd": 20.0, "max_wakes": 40, "per_wake_minutes": 20, "per_wake_turns": 60}


def _archived(archive_dir: Path, table: str) -> list[dict]:
    conn = sqlite3.connect(archive_dir / removal_archive.ROWS_FILE)
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
            return []
        return [dict(row) for row in conn.execute(f'SELECT * FROM "{table}"')]
    finally:
        conn.close()


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_mount_path=None,
        users={"alice": UserConfig(timezone="UTC"), "bob": UserConfig(timezone="UTC")},
    )
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    return cfg


def _due_assignment(conn, user="alice", slug="quotes") -> int:
    due = charter.iso_z(datetime.now(timezone.utc) - timedelta(minutes=1))
    assignment_id = store.insert_assignment(
        conn, user_id=user, slug=slug, title="Heat pump quotes",
        goal="Get three quotes", budget=BUDGET, dir_relpath=f"assignments/{slug}",
        deadline=None, cadence_minutes=360, model=None, effort=None, brain=None,
    )
    store.set_state(conn, assignment_id, "sleeping")
    store.update_assignment(conn, assignment_id, next_wake_at=due)
    return assignment_id


def test_a_removed_users_assignment_keeps_waking(config):
    with db.get_db(config.db_path) as conn:
        _due_assignment(conn)

    assert user_profiles.delete_profile(config.db_path, "alice") is True
    config.users.pop("alice")  # the refresh after the removal

    with db.get_db(config.db_path) as conn:
        created = wakes.dispatch_due(conn, config)
        claimed = db.claim_task(conn, "worker-1", user_id="alice")
    assert created == [] and claimed is None, (created, claimed and claimed.source_type)


def test_the_assignment_is_abandoned_archived_and_gone_from_the_live_tables(config):
    with db.get_db(config.db_path) as conn:
        assignment_id = _due_assignment(conn)
        store.insert_event(conn, assignment_id, kind="note", actor="user", payload={})
        bobs = _due_assignment(conn, user="bob", slug="bobs")

    report = removal_archive.remove_user(config, "alice")
    user_profiles.ensure_profile(config.db_path, "alice")

    with db.get_db(config.db_path) as conn:
        assert store.get_assignment(conn, assignment_id) is None
        assert conn.execute(
            "SELECT COUNT(*) FROM assignment_events WHERE assignment_id = ?", (assignment_id,),
        ).fetchone()[0] == 0
        assert store.get_assignment(conn, bobs).state == "sleeping"
    [row] = _archived(report.archive, "assignments")
    assert (row["id"], row["state"]) == (assignment_id, "abandoned")
    kinds = {e["kind"] for e in _archived(report.archive, "assignment_events")}
    assert {"note", "abandoned"} <= kinds


def test_a_missing_owner_is_skipped_without_touching_the_row(config):
    # A registry that failed to load looks the same as a removed user.
    with db.get_db(config.db_path) as conn:
        assignment_id = _due_assignment(conn)
    config.users.pop("alice")

    with db.get_db(config.db_path) as conn:
        assert wakes.dispatch_due(conn, config) == []
        assignment = store.get_assignment(conn, assignment_id)
    assert assignment.state == "sleeping"
    assert assignment.next_wake_at is not None


def test_the_users_tasks_are_stopped_and_archived(config):
    with db.get_db(config.db_path) as conn:
        pending = db.create_task(conn, prompt="queued", user_id="alice", source_type="web")
        parked = db.create_task(conn, prompt="asks first", user_id="alice", source_type="web")
        conn.execute("UPDATE tasks SET status = 'pending_confirmation' WHERE id = ?", (parked,))
        running = db.create_task(conn, prompt="running", user_id="alice", source_type="web")
        conn.execute("UPDATE tasks SET status = 'running', worker_pid = 0 WHERE id = ?", (running,))
        done = db.create_task(conn, prompt="my therapist is dr quillmoss", user_id="alice",
                              source_type="web")
        conn.execute("UPDATE tasks SET status = 'completed', result = 'Noted.', "
                     "completed_at = datetime('now') WHERE id = ?", (done,))
        bobs = db.create_task(conn, prompt="bob's", user_id="bob", source_type="web")

    report = removal_archive.remove_user(config, "alice")

    with db.get_db(config.db_path) as conn:
        left = {r["id"]: (r["status"], r["cancel_requested"]) for r in conn.execute(
            "SELECT id, status, cancel_requested FROM tasks WHERE user_id = 'alice'")}
        assert db.get_task(conn, bobs).status == "pending"
    # A worker holds the running row; it is told to stop and left to finish.
    assert left == {running: ("running", 1)}
    archived = {r["id"]: r["status"] for r in _archived(report.archive, "tasks")}
    assert archived == {pending: "cancelled", parked: "cancelled", done: "completed"}


def test_a_rerun_takes_a_task_that_finished_after_the_first(config):
    with db.get_db(config.db_path) as conn:
        running = db.create_task(conn, prompt="running", user_id="alice", source_type="web")
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (running,))
    first = removal_archive.remove_user(config, "alice")
    assert first.complete is False
    assert any(str(running) in problem for problem in first.problems)
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'cancelled', completed_at = datetime('now') "
                     "WHERE id = ?", (running,))

    report = removal_archive.remove_user(config, "alice")

    assert report.complete, report.problems
    assert report.archive == first.archive
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, running) is None
    assert [r["id"] for r in _archived(report.archive, "tasks")] == [running]
