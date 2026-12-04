"""A Garmin token probe that could not answer leaves the module jobs alone (ISSUE-1018).

`tokens_stored` used to answer False when the probe raised, which the module
sync read as "Garmin disconnected": it deleted the user's Garmin jobs and
re-seeded them on the next pass, lifting a suspension, losing a user's
`!cron disable` and queuing another 30-day backfill.
"""

from __future__ import annotations

import sqlite3

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.health import garmin as gm

GARMIN_JOBS = ("_module.health.garmin_sync", "_module.location.garmin_track_import")


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key-test-key-test-key-test-key-test-key")


@pytest.fixture
def setup(tmp_path):
    fdb = tmp_path / "istota.db"
    db.init_db(fdb)
    gm.store_tokens(fdb, "alice", {"oauth1_token": "abc"}, email="user@example.com")
    conn = sqlite3.connect(fdb)
    conn.row_factory = sqlite3.Row
    cfg = Config(
        db_path=fdb, temp_dir=tmp_path / "t", workspace_path=tmp_path / "ws",
        users={"alice": UserConfig()},
    )
    return fdb, conn, cfg


def _locked(*a, **k):
    raise sqlite3.OperationalError("database is locked")


def test_one_failed_probe_keeps_the_rows_and_queues_nothing(setup, monkeypatch):
    from istota.scheduler import _sync_all_module_jobs

    fdb, conn, cfg = setup
    _sync_all_module_jobs(conn, cfg)
    conn.execute("UPDATE tasks SET status='completed'")
    conn.execute(
        "UPDATE scheduled_jobs SET last_run_at=datetime('now','-1 hour'), "
        "auto_disabled_at=datetime('now','-5 minutes'), consecutive_failures=5 "
        "WHERE name LIKE '_module.health.%'"
    )
    conn.commit()
    ids_before = {
        r["name"]: r["id"] for r in conn.execute(
            "SELECT id, name FROM scheduled_jobs WHERE name IN (?, ?)", GARMIN_JOBS,
        )
    }
    assert set(ids_before) == set(GARMIN_JOBS)

    real = gm.load_tokens
    monkeypatch.setattr(gm, "load_tokens", _locked)
    _sync_all_module_jobs(conn, cfg)
    monkeypatch.setattr(gm, "load_tokens", real)
    _sync_all_module_jobs(conn, cfg)

    rows = {
        r["name"]: r for r in conn.execute(
            "SELECT id, name, auto_disabled_at FROM scheduled_jobs WHERE name IN (?, ?)",
            GARMIN_JOBS,
        )
    }
    assert {n: r["id"] for n, r in rows.items()} == ids_before
    assert rows["_module.health.garmin_sync"]["auto_disabled_at"] is not None
    pending = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE status='pending'"
    ).fetchone()[0]
    assert pending == 0


def test_a_disconnect_still_removes_them(setup):
    from istota.scheduler import _sync_all_module_jobs

    fdb, conn, cfg = setup
    _sync_all_module_jobs(conn, cfg)
    gm.clear_tokens(fdb, "alice")
    _sync_all_module_jobs(conn, cfg)
    left = conn.execute(
        "SELECT COUNT(*) FROM scheduled_jobs WHERE name IN (?, ?)", GARMIN_JOBS,
    ).fetchone()[0]
    assert left == 0


def test_the_probe_answers_none_when_it_cannot_tell(setup, monkeypatch):
    fdb, _conn, _cfg = setup
    assert gm.tokens_stored(fdb, "alice") is True
    monkeypatch.setattr(gm, "load_tokens", _locked)
    assert gm.tokens_stored(fdb, "alice") is None
    assert gm.tokens_stored(None, "alice") is False
