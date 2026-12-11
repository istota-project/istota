"""Every terminal task row carries `completed_at`, so retention reaps it (ISSUE-1171).

`cleanup_old_tasks` matches on `completed_at < now - retention`; a NULL never
matches, so a terminal row written without it was kept forever.
"""

import pytest

from istota import db


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


def _held(conn, token="room1"):
    tid = db.create_task(conn, prompt="held mail body", user_id="alice",
                         source_type="email", conversation_token=token)
    db.set_task_confirmation(conn, tid, "Run this?")
    return tid


def _completed_at(conn, task_id):
    return conn.execute(
        "SELECT completed_at FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()["completed_at"]


def _age_everything(conn, days=30):
    conn.execute(
        "UPDATE tasks SET created_at = datetime('now', ?), updated_at = datetime('now', ?), "
        "completed_at = CASE WHEN completed_at IS NULL THEN NULL ELSE datetime('now', ?) END",
        (f"-{days} days", f"-{days} days", f"-{days} days"),
    )


def _remaining_ids(conn):
    return {r[0] for r in conn.execute("SELECT id FROM tasks")}


class TestTerminalWritersSetCompletedAt:
    def test_declined_expired_and_reclaimed_tasks_are_reaped(self, db_path):
        # The issue's own probe.
        with db.get_db(db_path) as conn:
            declined = _held(conn)
            db.cancel_task(conn, declined)
            expired = _held(conn)
            conn.execute(
                "UPDATE tasks SET updated_at = datetime('now', '-3 hours') WHERE id = ?",
                (expired,),
            )
            db.expire_stale_confirmations(conn, 120)
            stuck = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status='running', started_at=datetime('now','-2 hours'), "
                "last_heartbeat=datetime('now','-2 hours'), created_at=datetime('now','-3 hours') "
                "WHERE id = ?", (stuck,))
            db.claim_task(conn, "w", 60, stuck_running_minutes=35, heartbeat_stuck_minutes=10)
            statuses = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM tasks")}
            assert statuses == {declined: "cancelled", expired: "cancelled", stuck: "failed"}
            _age_everything(conn)
            db.cleanup_old_tasks(conn, 7)
            assert _remaining_ids(conn) == set()

    def test_cancel_pending_confirmations_sets_it(self, db_path):
        with db.get_db(db_path) as conn:
            tid = _held(conn, token="room1")
            assert db.cancel_pending_confirmations(conn, "room1", "alice") == 1
            assert _completed_at(conn, tid) is not None

    def test_a_held_room_post_cancelled_by_a_new_message_sets_it(self, db_path):
        # The question's own close cancels the task first, so the room cancel's
        # UPDATE matches nothing; the close has to set it.
        with db.get_db(db_path) as conn:
            tid = _held(conn, token="room1")
            conn.execute(
                "INSERT INTO whatsapp_skill_requests (id, requester_user_id, origin_task_id,"
                " request_key, kind, recipient_user_id, content_hash, service_hash, provider,"
                " binding_fingerprint, state) VALUES ('r1', 'alice', ?, 'k', 'room_post',"
                " 'alice', 'h', 'h', 'baileys', 'f', 'held')", (tid,))
            conn.execute(
                "UPDATE tasks SET whatsapp_confirmation_request_id = 'r1' WHERE id = ?", (tid,))
            assert db.cancel_pending_confirmations(conn, "room1", "alice") == 1
            assert db.get_task(conn, tid).status == "cancelled"
            assert _completed_at(conn, tid) is not None

    def test_orphan_recovery_cancel_branch_sets_it(self, db_path):
        with db.get_db(db_path) as conn:
            tid = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status = 'running', cancel_requested = 1 WHERE id = ?", (tid,)
            )
            recovered = db.recover_orphaned_tasks(conn)
            assert [r["action"] for r in recovered] == ["cancelled"]
            assert _completed_at(conn, tid) is not None

    def test_claim_task_stale_lock_and_exhausted_arms_set_it(self, db_path):
        with db.get_db(db_path) as conn:
            stale = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status = 'locked', locked_at = datetime('now', '-45 minutes'), "
                "created_at = datetime('now', '-90 minutes') WHERE id = ?", (stale,))
            exhausted = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status = 'running', started_at = datetime('now', '-20 minutes'), "
                "last_heartbeat = datetime('now', '-20 minutes'), attempt_count = max_attempts "
                "WHERE id = ?", (exhausted,))
            db.claim_task(conn, "w", 60, stuck_running_minutes=15, heartbeat_stuck_minutes=5)
            for tid in (stale, exhausted):
                assert db.get_task(conn, tid).status == "failed"
                assert _completed_at(conn, tid) is not None


class TestCompletedAtBackfill:
    """`db._migrate_task_completed_at`: stranded terminal rows get the migration time, once."""

    MARKER = "task_completed_at_v1"

    def _strand(self, conn, status):
        tid = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
        conn.execute(
            "UPDATE tasks SET status = ?, completed_at = NULL, "
            "created_at = datetime('now', '-90 days'), updated_at = datetime('now', '-90 days') "
            "WHERE id = ?", (status, tid))
        return tid

    def _rerun(self, conn):
        conn.execute("DELETE FROM _migration_state WHERE name = ?", (self.MARKER,))
        db._migrate_task_completed_at(conn)

    def test_a_fresh_database_is_marked_done(self, db_path):
        with db.get_db(db_path) as conn:
            assert conn.execute(
                "SELECT 1 FROM _migration_state WHERE name = ?", (self.MARKER,),
            ).fetchone() is not None

    def test_stranded_terminal_rows_get_the_migration_time(self, db_path):
        with db.get_db(db_path) as conn:
            cancelled = self._strand(conn, "cancelled")
            failed = self._strand(conn, "failed")
            completed = self._strand(conn, "completed")
            self._rerun(conn)
            for tid in (cancelled, failed, completed):
                age = conn.execute(
                    "SELECT (julianday('now') - julianday(completed_at)) * 86400 "
                    "FROM tasks WHERE id = ?", (tid,)).fetchone()[0]
                assert age is not None and 0 <= age < 60
            # Aged out from the upgrade, not deleted on the next cleanup.
            assert db.cleanup_old_tasks(conn, 7) == 0
            assert {cancelled, failed, completed} <= _remaining_ids(conn)

    def test_live_rows_and_set_timestamps_are_left_alone(self, db_path):
        with db.get_db(db_path) as conn:
            pending = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            held = _held(conn)
            done = db.create_task(conn, prompt="p", user_id="alice", source_type="talk")
            conn.execute(
                "UPDATE tasks SET status = 'completed', completed_at = '2026-01-02 03:04:05' "
                "WHERE id = ?", (done,))
            before = conn.execute("SELECT count(*) FROM tasks").fetchone()[0]
            self._rerun(conn)
            assert _completed_at(conn, pending) is None
            assert _completed_at(conn, held) is None
            assert _completed_at(conn, done) == "2026-01-02 03:04:05"
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == before

    def test_it_runs_once(self, db_path):
        with db.get_db(db_path) as conn:
            tid = self._strand(conn, "cancelled")
            db._migrate_task_completed_at(conn)  # marker already set by init_db
            assert _completed_at(conn, tid) is None
            self._rerun(conn)
            assert _completed_at(conn, tid) is not None
            conn.execute("UPDATE tasks SET completed_at = NULL WHERE id = ?", (tid,))
            db._migrate_task_completed_at(conn)
            assert _completed_at(conn, tid) is None
