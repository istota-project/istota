"""How long a pending task has waited, and how old a request is (ISSUE-1408).

A task goes back to ``pending`` long after it was made: a yes, a retry whose
backoff ran out, a restart. The sweep counted from ``created_at``, so it could
fail one of those before a worker looked at it.
"""

import pytest

from istota import db


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as connection:
        yield connection


def _task(conn, *, minutes_old, **kwargs) -> int:
    """A task made ``minutes_old`` minutes ago and not touched since."""
    task_id = db.create_task(conn, prompt="p", user_id="alice", source_type="talk", **kwargs)
    conn.execute(
        "UPDATE tasks SET created_at = datetime('now', ?), updated_at = datetime('now', ?) "
        "WHERE id = ?",
        (f"-{minutes_old} minutes", f"-{minutes_old} minutes", task_id),
    )
    return task_id


def _shift(conn, task_id, column, minutes) -> None:
    conn.execute(
        f"UPDATE tasks SET {column} = datetime('now', ?) WHERE id = ?",
        (f"-{minutes} minutes", task_id),
    )


def _confirm(conn, task_id) -> None:
    db.set_task_confirmation(conn, task_id, "Send it?")
    db.confirm_task(conn, task_id)


def _swept(conn, task_id) -> bool:
    """Whether the two-hour sweep fails the task; the warning agrees with it."""
    warned = [t.id for t in db.get_stale_pending_tasks(conn, 120)]
    failed = [t["id"] for t in db.fail_ancient_pending_tasks(conn, 2)]
    assert warned == failed
    return task_id in failed


class TestHowLongAPendingTaskHasWaited:
    def test_a_task_nobody_took_is_failed(self, conn):
        assert _swept(conn, _task(conn, minutes_old=125))

    def test_a_yes_given_late_is_not_an_old_task(self, conn):
        task_id = _task(conn, minutes_old=125)
        db.set_task_confirmation(conn, task_id, "Send it?")
        _shift(conn, task_id, "updated_at", 115)
        assert db.expire_stale_confirmations(conn, 120) == []
        db.confirm_task(conn, task_id)

        assert not _swept(conn, task_id)
        assert db.claim_task(conn, "w").id == task_id

    def test_a_confirmed_task_that_then_waits_is_failed(self, conn):
        task_id = _task(conn, minutes_old=600)
        _confirm(conn, task_id)
        _shift(conn, task_id, "updated_at", 125)
        _shift(conn, task_id, "confirmed_at", 125)
        assert _swept(conn, task_id)

    def test_a_second_yes_counts_from_itself(self, conn):
        task_id = _task(conn, minutes_old=600)
        _confirm(conn, task_id)
        _shift(conn, task_id, "updated_at", 300)
        _shift(conn, task_id, "confirmed_at", 300)
        _confirm(conn, task_id)
        assert not _swept(conn, task_id)

    def test_a_retry_counts_from_the_end_of_its_backoff(self, conn):
        task_id = _task(conn, minutes_old=600)
        db.set_task_pending_retry(conn, task_id, "transient", 16)
        _shift(conn, task_id, "updated_at", 126)
        _shift(conn, task_id, "scheduled_for", 110)
        assert not _swept(conn, task_id)
        _shift(conn, task_id, "scheduled_for", 125)
        assert _swept(conn, task_id)

    def test_a_task_handed_back_by_a_restart(self, conn):
        task_id = _task(conn, minutes_old=125)
        db.claim_task(conn, "w")
        db.update_task_status(conn, task_id, "running")
        db.release_task_for_restart(conn, task_id, "terminated")
        assert not _swept(conn, task_id)

    def test_an_orphan_requeued_at_startup(self, conn):
        task_id = _task(conn, minutes_old=125)
        db.claim_task(conn, "w")
        assert db.recover_orphaned_tasks(conn, 600)[0]["action"] == "released"
        assert not _swept(conn, task_id)

    @pytest.mark.parametrize("status", ["locked", "running"])
    def test_a_task_released_from_a_dead_worker(self, conn, status):
        task_id = _task(conn, minutes_old=200)
        db.claim_task(conn, "w")
        if status == "running":
            db.update_task_status(conn, task_id, "running")
        for column in ("updated_at", "locked_at", "started_at"):
            _shift(conn, task_id, column, 190)
        assert db.fail_stuck_locked_running_tasks(conn, 600) == []
        assert db.get_task(conn, task_id).status == "pending"
        assert not _swept(conn, task_id)


class TestHowOldARequestIs:
    """`max_retry_age_minutes`: a request nobody has repeated is not run again
    after an hour, and a yes repeats it. A retry of the daemon's own does not."""

    def _interrupted(self, conn, *, confirmed_ago=None, status="running") -> int:
        task_id = _task(conn, minutes_old=115)
        if confirmed_ago is not None:
            _confirm(conn, task_id)
            _shift(conn, task_id, "confirmed_at", confirmed_ago)
        db.claim_task(conn, "w")
        if status == "running":
            db.update_task_status(conn, task_id, "running")
        for column in ("locked_at", "started_at"):
            _shift(conn, task_id, column, 40)
        return task_id

    @pytest.mark.parametrize("status", ["locked", "running"])
    @pytest.mark.parametrize(
        ("confirmed_ago", "outcome"), [(None, "failed"), (45, "pending"), (70, "failed")],
    )
    def test_after_a_restart(self, conn, status, confirmed_ago, outcome):
        task_id = self._interrupted(conn, confirmed_ago=confirmed_ago, status=status)
        db.recover_orphaned_tasks(conn, 60)
        assert db.get_task(conn, task_id).status == outcome

    @pytest.mark.parametrize("status", ["locked", "running"])
    @pytest.mark.parametrize(
        ("confirmed_ago", "outcome"), [(None, "failed"), (45, "pending"), (70, "failed")],
    )
    def test_after_a_worker_died(self, conn, status, confirmed_ago, outcome):
        task_id = self._interrupted(conn, confirmed_ago=confirmed_ago, status=status)
        db.fail_stuck_locked_running_tasks(conn, 60)
        assert db.get_task(conn, task_id).status == outcome

    def test_a_retry_does_not_renew_the_request(self, conn):
        task_id = _task(conn, minutes_old=115)
        db.set_task_pending_retry(conn, task_id, "transient", 0)
        db.claim_task(conn, "w")
        db.update_task_status(conn, task_id, "running")
        db.recover_orphaned_tasks(conn, 60)
        assert db.get_task(conn, task_id).status == "failed"
