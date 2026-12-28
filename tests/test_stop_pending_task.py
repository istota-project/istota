"""Stop on a task no attempt is running: one that waits for its retry, or that
no worker has taken yet (ISSUE-1485).

`cancel_requested` is read by a running attempt alone, so on a `pending` row the
flag changed nothing and the retry still ran.
"""

import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from istota import commands, db, scheduler
from istota.config import Config, SchedulerConfig, UserConfig
from istota.events import EventWriter


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    (tmp_path / "temp").mkdir()
    cfg = Config(
        db_path=path, temp_dir=tmp_path / "temp", workspace_path=tmp_path / "mount",
        users={"alice": UserConfig()}, scheduler=SchedulerConfig(),
    )
    cfg.talk.enabled = False
    return cfg


def _queued(config, *, token="room1", source_type="web", **kwargs) -> int:
    with db.get_db(config.db_path) as conn:
        return db.create_task(
            conn, prompt="write the report", user_id="alice", source_type=source_type,
            conversation_token=token, **kwargs,
        )


def _waiting_for_retry(config, **kwargs) -> int:
    task_id = _queued(config, **kwargs)
    with db.get_db(config.db_path) as conn:
        db.update_task_status(conn, task_id, "running")
        db.set_task_pending_retry(conn, task_id, "model error", 4)
    return task_id


def _row(config, task_id):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()


def _event_kinds(config, task_id) -> list[str]:
    with db.get_db(config.db_path) as conn:
        return [e["kind"] for e in db.get_task_events(conn, task_id)]


async def _stop(config, args="", token="room1", user_id="alice") -> str:
    with db.get_db(config.db_path) as conn:
        return await commands.cmd_stop(commands.CommandContext(
            config=config, conn=conn, user_id=user_id, conversation_token=token,
            args=args, surface="web",
        ))


class TestStopCommand:
    async def test_a_task_waiting_for_its_retry_ends_at_once(self, config):
        task_id = _waiting_for_retry(config)
        writer = EventWriter(task_id, str(config.db_path))
        writer.emit("text_delta", {"text": "half an ans"})
        writer.emit("progress_text", {"text": "Attempt failed"})

        reply = await _stop(config)

        assert reply.startswith(f"Cancelled task #{task_id}")
        row = _row(config, task_id)
        assert row["status"] == "cancelled"
        assert row["completed_at"] is not None
        assert row["error"] == "Cancelled by user"
        assert _event_kinds(config, task_id) == ["progress_text", "cancelled", "done"]

    async def test_no_further_attempt_runs(self, config):
        task_id = _waiting_for_retry(config)
        await _stop(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET scheduled_for = NULL WHERE id = ?", (task_id,))
            assert db.claim_task(conn, "w1") is None

    async def test_a_task_that_never_started_ends_at_once(self, config):
        task_id = _queued(config)
        await _stop(config, args=str(task_id))
        assert _row(config, task_id)["status"] == "cancelled"
        assert _event_kinds(config, task_id) == ["cancelled", "done"]

    async def test_a_running_task_goes_before_a_newer_queued_one(self, config):
        running = _queued(config)
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, running, "running")
        queued = _queued(config)

        await _stop(config)

        assert _row(config, running)["cancel_requested"] == 1
        assert _row(config, queued)["status"] == "pending"

    async def test_an_idle_room_lists_a_task_waiting_elsewhere(self, config):
        task_id = _waiting_for_retry(config, token="room2")
        reply = await _stop(config)
        assert f"#{task_id}" in reply
        assert _row(config, task_id)["status"] == "pending"

    async def test_undelivered_steers_are_dropped(self, config):
        task_id = _waiting_for_retry(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO task_steers (task_id, seq, text, user_id, source) "
                "VALUES (?, 1, 'shorter', 'alice', 'web')",
                (task_id,),
            )
        await _stop(config)
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT status FROM task_steers").fetchone()[0] == "dropped"

    async def test_a_dated_one_time_job_does_not_come_round_in_a_year(self, config):
        """What a stop of its running occurrence already does (#1388)."""
        at = datetime.now(UTC) - timedelta(minutes=1)
        with db.get_db(config.db_path) as conn:
            job_id = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, once, last_run_at) "
                "VALUES ('alice', 'reminder', ?, 'write the report', 1, datetime('now')) RETURNING id",
                (f"{at.minute} {at.hour} {at.day} {at.month} *",),
            ).fetchone()[0]
        task_id = _queued(config, source_type="scheduled", scheduled_job_id=job_id)

        await _stop(config, args=str(task_id))

        with db.get_db(config.db_path) as conn:
            assert db.get_scheduled_job(conn, job_id).auto_disabled_at is not None


class TestTheRaceWithAWorker:
    def test_the_failed_attempts_late_notice_does_not_cost_the_cancelled_event(
        self, config, monkeypatch,
    ):
        """The worker commits the requeue, then writes "retrying" from its own
        writer, during the stop or after it. Losing `cancelled` would settle the
        turn as done."""
        task_id = _waiting_for_retry(config)
        worker = EventWriter(task_id, str(config.db_path))
        append = db.append_task_event

        def _append_then_late_notice(conn, tid, kind, *args, **kwargs):
            seq = append(conn, tid, kind, *args, **kwargs)
            if kind == "cancelled":
                worker.emit("progress_text", {"text": "retrying"})
            return seq

        monkeypatch.setattr(db, "append_task_event", _append_then_late_notice)
        with db.get_db(config.db_path) as conn:
            commands.stop_task(conn, config, task_id)
        worker.emit("progress_text", {"text": "retrying"})
        assert _event_kinds(config, task_id) == [
            "cancelled", "progress_text", "done", "progress_text"]

    def test_a_claimed_task_is_flagged_and_not_ended(self, config):
        task_id = _queued(config)
        with db.get_db(config.db_path) as conn:
            assert db.claim_task(conn, "w1").id == task_id
        with db.get_db(config.db_path) as conn:
            assert commands.stop_task(conn, config, task_id) == "cancelling"
        row = _row(config, task_id)
        assert (row["status"], row["cancel_requested"]) == ("locked", 1)
        assert _event_kinds(config, task_id) == []

    def test_a_finished_task_is_left_alone(self, config):
        task_id = _queued(config)
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, task_id, "completed", result="the answer")
        with db.get_db(config.db_path) as conn:
            assert commands.stop_task(conn, config, task_id) is None
        row = _row(config, task_id)
        assert (row["status"], row["cancel_requested"]) == ("completed", 0)

    def test_a_claim_at_the_same_moment_loses_the_row_or_sees_the_flag(self, config):
        for _ in range(20):
            task_id = _queued(config)
            barrier = threading.Barrier(2)
            seen = {}

            def _claim():
                with db.get_db(config.db_path) as conn:
                    barrier.wait()
                    seen["claimed"] = db.claim_task(conn, "w1")

            def _stop_it():
                with db.get_db(config.db_path) as conn:
                    barrier.wait()
                    seen["stopped"] = commands.stop_task(conn, config, task_id)

            threads = [threading.Thread(target=f) for f in (_claim, _stop_it)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            row = _row(config, task_id)
            if seen["claimed"] is None:
                assert (seen["stopped"], row["status"]) == ("cancelled", "cancelled")
            else:
                assert (seen["stopped"], row["status"], row["cancel_requested"]) == (
                    "cancelling", "locked", 1)
                with db.get_db(config.db_path) as conn:
                    db.update_task_status(conn, task_id, "cancelled")

    @pytest.mark.parametrize("error, shutting_down, attempts", [
        ("model error", False, 0),
        ("Claude Code was terminated by SIGTERM (signal 15)", True, 0),
        ("model error", False, 2),
    ], ids=["retry", "restart", "last-attempt"])
    def test_a_stop_during_an_attempt_that_then_fails_is_a_cancel(
        self, config, monkeypatch, error, shutting_down, attempts,
    ):
        """The other way into a flagged `pending` row: the attempt ended on its
        own error before its cancel check saw the flag."""
        task_id = _queued(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET attempt_count = ? WHERE id = ?", (attempts, task_id))
        monkeypatch.setattr(scheduler, "_shutdown_requested", shutting_down)

        def _attempt(*_args, **_kwargs):
            with db.get_db(config.db_path) as conn:
                assert commands.stop_task(conn, config, task_id) == "cancelling"
            return False, error, None, None

        with (
            patch("istota.scheduler.execute_task", side_effect=_attempt),
            patch("istota.scheduler.asyncio.run", return_value=None),
        ):
            scheduler.process_one_task(config)

        assert _row(config, task_id)["status"] == "cancelled"
        assert _event_kinds(config, task_id)[-2:] == ["cancelled", "done"]
