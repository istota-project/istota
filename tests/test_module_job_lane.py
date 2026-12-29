"""Module jobs (`_module.*`) run in a lane of their own (#1542).

They used to share the user's one background worker with their prompt jobs, so
a feeds poll waited for as long as a digest ran.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from istota import db
from istota import scheduler as sched
from istota.config import SchedulerConfig, UserConfig
from istota.health import garmin

FEEDS_POLL = "_module.feeds.run_scheduled"


@pytest.fixture
def config(make_config, tmp_path):
    config = make_config(
        db_path=tmp_path / "istota.db",
        users={name: UserConfig(timezone="UTC") for name in ("alice", "bob")},
        scheduler=SchedulerConfig(
            worker_idle_timeout=1, worker_idle_poll_interval=0.02, poll_interval=1,
        ),
    )
    db.init_db(config.db_path)
    return config


def _insert_job(conn, name, *, user_id="alice", **columns):
    ten_minutes_ago = datetime.now(timezone.utc) - timedelta(minutes=10)
    values = {
        "user_id": user_id, "name": name, "cron_expression": "*/5 * * * *", "prompt": "",
        "enabled": 1, "last_run_at": ten_minutes_ago.isoformat(), **columns,
    }
    conn.execute(
        f"INSERT INTO scheduled_jobs ({', '.join(values)}) "
        f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()),
    )


def _module_task(conn, user_id="alice"):
    return db.create_task(
        conn, prompt="", user_id=user_id, source_type="scheduled", skill="feeds",
        skill_args='["run-scheduled"]', queue="module",
    )


def _wait_for(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return False


class _Runner:
    """Stands in for `process_one_task`: claims for real, and holds a prompt
    task until released. Records how many module tasks ran at once."""

    def __init__(self):
        self.release = threading.Event()
        self.prompt_started = threading.Event()
        self.lock = threading.Lock()
        self.finished: list[int] = []
        self.active_module = 0
        self.most_module = 0

    def __call__(self, config, user_id=None, queue=None):
        with db.get_db(config.db_path) as conn:
            task = db.claim_task(conn, f"test-{user_id}-{queue}", user_id=user_id, queue=queue)
        if task is None:
            return None
        if task.skill:
            with self.lock:
                self.active_module += 1
                self.most_module = max(self.most_module, self.active_module)
            time.sleep(0.05)
            with self.lock:
                self.active_module -= 1
        else:
            self.prompt_started.set()
            self.release.wait(20)
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, task.id, "completed", result="ok")
        with self.lock:
            self.finished.append(task.id)
        return task.id, True


@pytest.fixture
def pool(config):
    runner = _Runner()
    with patch("istota.scheduler.process_one_task", runner):
        pool = sched.WorkerPool(config)
        pool.runner = runner
        yield pool
        runner.release.set()
        pool.shutdown()


class TestTheLane:
    def test_a_due_feeds_poll_runs_beside_a_long_prompt_job(self, config, pool):
        with db.get_db(config.db_path) as conn:
            long_task = db.create_task(
                conn, prompt="digest", user_id="alice", source_type="scheduled",
                queue="background",
            )
        pool.dispatch()
        assert pool.runner.prompt_started.wait(10)

        with db.get_db(config.db_path) as conn:
            _insert_job(conn, FEEDS_POLL, skill="feeds", skill_args='["run-scheduled"]')
            [poll] = sched.check_scheduled_jobs(conn, config)
        pool.dispatch()

        assert _wait_for(lambda: poll in pool.runner.finished)
        assert long_task not in pool.runner.finished

    def test_one_users_module_jobs_never_overlap(self, config, pool):
        config.scheduler.user_max_background_workers = 4
        with db.get_db(config.db_path) as conn:
            tasks = {_module_task(conn) for _ in range(4)}
        for _ in range(3):
            pool.dispatch()
            assert len(pool._workers) <= 1

        assert _wait_for(lambda: set(pool.runner.finished) == tasks)
        assert pool.runner.most_module == 1

    def test_the_instance_cap_binds(self, config, pool):
        config.scheduler.max_module_workers = 1
        with db.get_db(config.db_path) as conn:
            _module_task(conn, "alice")
            _module_task(conn, "bob")
        pool.dispatch()
        assert pool.active_count == 1

    def test_a_module_job_queued_before_the_upgrade_is_still_claimed(self, config, pool):
        with db.get_db(config.db_path) as conn:
            old = db.create_task(
                conn, prompt="", user_id="alice", source_type="scheduled",
                skill="feeds", queue="background",
            )
        pool.dispatch()
        assert _wait_for(lambda: old in pool.runner.finished)


class TestWhatGoesInIt:
    def test_only_module_jobs(self, config):
        with db.get_db(config.db_path) as conn:
            _insert_job(conn, FEEDS_POLL, skill="feeds", skill_args='["run-scheduled"]')
            _insert_job(conn, "digest", prompt="Write the digest")
            _insert_job(conn, "backup", command="true")
            sched.check_scheduled_jobs(conn, config)
            queues = dict(conn.execute(
                "SELECT j.name, t.queue FROM tasks t "
                "JOIN scheduled_jobs j ON j.id = t.scheduled_job_id"
            ).fetchall())
        assert queues == {FEEDS_POLL: "module", "digest": "background", "backup": "background"}

    def test_the_first_poll_and_the_garmin_backfill(self, config, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key-" * 5)
        garmin.store_tokens(
            config.db_path, "alice", {"oauth1_token": "abc"}, email="user@example.com",
        )
        with db.get_db(config.db_path) as conn:
            sched._sync_all_module_jobs(conn, config)
            rows = conn.execute(
                "SELECT skill, queue FROM tasks WHERE user_id = 'alice'"
            ).fetchall()
        assert {tuple(row) for row in rows} >= {("feeds", "module"), ("health", "module")}
        assert {row["queue"] for row in rows} == {"module"}


class TestItIsCounted:
    def test_in_the_backlog_and_the_status_file(self, config):
        with db.get_db(config.db_path) as conn:
            _module_task(conn)
        assert sched._claimable_backlog(config) == 1

        gates = sched.build_interval_gates(config, pool=sched.WorkerPool(config))
        gate = {g.name: g for g in gates}["status-write"]
        with patch("istota.status_writer.write_status") as write_status:
            gate.run(0.0)
        assert write_status.call_args.kwargs["pending_module"] == 1
        assert write_status.call_args.args[3] == 0
