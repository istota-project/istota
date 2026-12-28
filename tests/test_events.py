"""Tests for the task-event-streaming infrastructure (events.py + db helpers)."""


import logging
import sqlite3
from unittest.mock import patch

import pytest

from istota import db
from istota.events import PAYLOAD_MAX_BYTES, EventWriter


@pytest.fixture
def db_path(tmp_path):
    p = tmp_path / "events.db"
    db.init_db(p)
    return p


class _Recorder:
    def __init__(self):
        self.events = []
        self.finished = 0

    def on_event(self, event):
        self.events.append(event)

    def on_finish(self):
        self.finished += 1


class _Exploder:
    def on_event(self, event):
        raise RuntimeError("boom")

    def on_finish(self):
        raise RuntimeError("boom-finish")


# ---------------------------------------------------------------------------
# EventWriter
# ---------------------------------------------------------------------------


class TestEventWriterSeq:
    def test_seq_is_monotonic_from_one(self, db_path):
        w = EventWriter(1, str(db_path))
        e1 = w.emit("task_started")
        e2 = w.emit("tool_start", {"description": "x"})
        e3 = w.emit("done", {"stop_reason": "completed"})
        assert (e1.seq, e2.seq, e3.seq) == (1, 2, 3)
        assert e1.kind == "task_started"

    def test_events_persisted_and_readable(self, db_path):
        w = EventWriter(7, str(db_path))
        w.emit("task_started")
        w.emit("tool_start", {"tool_name": "Read", "description": "📄 Reading f"})
        rows = []
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 7)
        assert [r["seq"] for r in rows] == [1, 2]
        assert rows[1]["kind"] == "tool_start"
        # payload is decoded back to a dict
        assert rows[1]["payload"]["description"] == "📄 Reading f"

    def test_elapsed_is_nonnegative(self, db_path):
        w = EventWriter(1, str(db_path))
        assert w.elapsed_seconds() >= 0


class TestEmitOnce:
    """ISSUE-361: a notice that belongs to the turn, not to the attempt.

    A failing task is retried under the same id and the event log spans every
    attempt, so a per-attempt emit stacks the same sentence up in the
    transcript. `emit_once` looks back over the whole log, not just this
    writer's own emissions, because each attempt builds a fresh writer.
    """

    def test_first_call_emits(self, db_path):
        w = EventWriter(1, str(db_path))
        event = w.emit_once("brain_fallback", {"text": "switched"})
        assert event is not None and event.kind == "brain_fallback"

    def test_second_call_on_the_same_writer_is_suppressed(self, db_path):
        w = EventWriter(1, str(db_path))
        w.emit_once("brain_fallback", {"text": "switched"})
        assert w.emit_once("brain_fallback", {"text": "again"}) is None
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 1)
        assert [r["kind"] for r in rows] == ["brain_fallback"]

    def test_a_later_attempts_writer_is_suppressed_too(self, db_path):
        """The retry case, and the whole point: a fresh writer over the same
        task finds the earlier attempt's row and says nothing."""
        EventWriter(1, str(db_path)).emit_once("brain_fallback", {"text": "one"})
        retry = EventWriter(1, str(db_path))
        assert retry.emit_once("brain_fallback", {"text": "two"}) is None
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 1)
        assert [r["payload"]["text"] for r in rows] == ["one"]

    def test_a_plain_emit_by_an_earlier_attempt_still_counts(self, db_path):
        """The lookback is over the log, not over how the row got there."""
        EventWriter(1, str(db_path)).emit("brain_fallback", {"text": "one"})
        assert EventWriter(1, str(db_path)).emit_once("brain_fallback") is None

    def test_another_task_is_unaffected(self, db_path):
        EventWriter(1, str(db_path)).emit_once("brain_fallback", {"text": "one"})
        assert EventWriter(2, str(db_path)).emit_once("brain_fallback") is not None

    def test_a_different_payload_does_not_reopen_the_gate(self, db_path):
        """The dedup is on the kind and deliberately not on the reason, so a
        later attempt naming a different cause is dropped with the rest. The
        invariant asked for was one notice per message whatever failed, and the
        reported bug was one `usage_limit` followed by two `cooldown`s — which
        a reason-keyed dedup renders as two, not one."""
        w = EventWriter(1, str(db_path))
        w.emit_once("brain_fallback", {"reason": "cooldown"})
        assert w.emit_once("brain_fallback", {"reason": "usage_limit"}) is None

    def test_another_kind_is_unaffected(self, db_path):
        w = EventWriter(1, str(db_path))
        w.emit_once("brain_fallback", {"text": "one"})
        assert w.emit_once("context_management", {"text": "compacted"}) is not None

    def test_the_seq_is_not_spent_on_a_suppressed_emit(self, db_path):
        w = EventWriter(1, str(db_path))
        w.emit_once("brain_fallback", {"text": "one"})
        w.emit_once("brain_fallback", {"text": "two"})
        assert w.emit("done", {"stop_reason": "completed"}).seq == 2

    def test_subscribers_are_not_notified_of_a_suppressed_emit(self, db_path):
        rec = _Recorder()
        w = EventWriter(1, str(db_path))
        w.subscribe(rec)
        w.emit_once("brain_fallback", {"text": "one"})
        w.emit_once("brain_fallback", {"text": "two"})
        assert len(rec.events) == 1

    def test_with_the_log_off_the_dedup_narrows_to_this_writer(self, db_path):
        """`event_log_enabled = false` leaves nothing to look back at. Within
        one attempt the suppression still holds, which is the whole stream a
        surface gets in that configuration anyway."""
        w = EventWriter(1, str(db_path), enabled=False)
        assert w.emit_once("brain_fallback", {"text": "one"}) is not None
        assert w.emit_once("brain_fallback", {"text": "two"}) is None
        assert EventWriter(1, str(db_path), enabled=False).emit_once(
            "brain_fallback", {"text": "three"},
        ) is not None

    def test_an_unreadable_log_emits_rather_than_swallows(self, db_path, caplog):
        """Best-effort: a lookback that raises costs a repeated notice, never a
        missing one. The row is already there, so without the guard this would
        suppress — which is what tells the guard apart from an empty log."""
        EventWriter(1, str(db_path)).emit("brain_fallback", {"text": "one"})
        w = EventWriter(1, str(db_path))
        with patch.object(db, "has_task_event_kind", side_effect=sqlite3.Error("boom")):
            with caplog.at_level(logging.DEBUG, logger="istota.events"):
                assert w.emit_once("brain_fallback", {"text": "two"}) is not None
        assert "emit_once lookback failed" in caplog.text


class TestPayloadTruncation:
    def test_oversized_payload_is_truncated(self, db_path):
        # A non-deliverable kind (tool/progress output) is still capped so a
        # runaway tool result can't bloat the event log.
        w = EventWriter(1, str(db_path))
        big = "x" * (PAYLOAD_MAX_BYTES * 2)
        event = w.emit("progress_text", {"text": big})
        assert event.payload["_truncated"] is True
        assert event.payload["text"].endswith("… [truncated]")
        assert len(event.payload["text"]) < len(big)

    def test_small_payload_untouched(self, db_path):
        w = EventWriter(1, str(db_path))
        event = w.emit("progress_text", {"text": "short"})
        assert "_truncated" not in event.payload
        assert event.payload["text"] == "short"

    def test_result_event_is_never_truncated(self, db_path):
        # The `result` event carries the user-facing deliverable and must reach
        # the stream surface whole, however long (ISSUE-178).
        w = EventWriter(1, str(db_path))
        big = "x" * (PAYLOAD_MAX_BYTES * 2)
        event = w.emit("result", {"text": big, "truncated": False})
        assert "_truncated" not in event.payload
        assert event.payload["text"] == big
        # And it round-trips through the DB unclipped.
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 1)
        assert rows[-1]["payload"]["text"] == big

    def test_confirmation_event_is_never_truncated(self, db_path):
        w = EventWriter(1, str(db_path))
        big = "y" * (PAYLOAD_MAX_BYTES * 2)
        event = w.emit("confirmation", {"prompt": big})
        assert "_truncated" not in event.payload
        assert event.payload["prompt"] == big


class TestKillSwitch:
    def test_disabled_skips_db_but_notifies_subscribers(self, db_path):
        rec = _Recorder()
        w = EventWriter(1, str(db_path), enabled=False)
        w.subscribe(rec)
        w.emit("task_started")
        # Subscriber still saw it…
        assert len(rec.events) == 1
        # …but nothing was persisted.
        with db.get_db(db_path) as conn:
            assert db.get_task_events(conn, 1) == []


class TestSubscriberRobustness:
    def test_subscriber_exception_does_not_break_emit(self, db_path):
        rec = _Recorder()
        w = EventWriter(1, str(db_path))
        w.subscribe(_Exploder())
        w.subscribe(rec)
        # Must not raise; the healthy subscriber still runs and the row persists.
        w.emit("task_started")
        assert len(rec.events) == 1
        with db.get_db(db_path) as conn:
            assert len(db.get_task_events(conn, 1)) == 1

    def test_finish_calls_on_finish_and_swallows_errors(self, db_path):
        rec = _Recorder()
        w = EventWriter(1, str(db_path))
        w.subscribe(_Exploder())
        w.subscribe(rec)
        w.finish()  # must not raise
        assert rec.finished == 1


# ---------------------------------------------------------------------------
# db helpers
# ---------------------------------------------------------------------------


class TestGetTaskEvents:
    def test_since_seq_filters_and_orders(self, db_path):
        w = EventWriter(3, str(db_path))
        for i in range(5):
            w.emit("tool_start", {"i": i})
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 3, since_seq=2)
        assert [r["seq"] for r in rows] == [3, 4, 5]

    def test_isolated_per_task(self, db_path):
        EventWriter(1, str(db_path)).emit("task_started")
        EventWriter(2, str(db_path)).emit("task_started")
        with db.get_db(db_path) as conn:
            assert len(db.get_task_events(conn, 1)) == 1
            assert len(db.get_task_events(conn, 2)) == 1

    def test_limit(self, db_path):
        w = EventWriter(1, str(db_path))
        for _ in range(10):
            w.emit("tool_start", {})
        with db.get_db(db_path) as conn:
            assert len(db.get_task_events(conn, 1, limit=3)) == 3


class TestDeleteTaskEvents:
    def test_delete_clears_rows(self, db_path):
        w = EventWriter(5, str(db_path))
        w.emit("task_started")
        w.emit("tool_start", {})
        with db.get_db(db_path) as conn:
            assert db.delete_task_events(conn, 5) == 2
            assert db.get_task_events(conn, 5) == []

    def test_retry_restart_no_collision(self, db_path):
        # Attempt 1 writes seq 1..3, then we clear and a fresh writer (seq from
        # 1) must not collide on UNIQUE(task_id, seq).
        w1 = EventWriter(9, str(db_path))
        w1.emit("task_started")
        w1.emit("tool_start", {})
        w1.emit("error", {"message": "fail"})
        with db.get_db(db_path) as conn:
            db.delete_task_events(conn, 9)
        w2 = EventWriter(9, str(db_path))
        w2.emit("task_started")  # seq=1 again — would collide without the delete
        w2.emit("result", {"text": "ok"})
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 9)
        assert [r["seq"] for r in rows] == [1, 2]
        assert rows[1]["payload"]["text"] == "ok"  # only the retry's events survive

    def test_resumes_seq_without_delete(self, db_path):
        # New retry behavior: the log is NOT wiped, so a fresh writer for the
        # same task resumes seq from the max (keeps a watching web client's
        # resume cursor valid) instead of restarting at 1 and colliding.
        w1 = EventWriter(30, str(db_path))
        w1.emit("task_started")        # seq 1
        w1.emit("tool_start", {})      # seq 2
        w2 = EventWriter(30, str(db_path))  # same task id, no delete between
        ev = w2.emit("progress_text", {"text": "retrying"})
        assert ev.seq == 3
        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 30)
        assert [r["seq"] for r in rows] == [1, 2, 3]


class TestASecondWriterOnTheSameLog:
    """`!steer` and a stop append to a running task's log through
    `db.append_task_event`, from outside its `EventWriter` (#1539)."""

    @pytest.mark.parametrize("notes", [1, 2])
    def test_a_note_between_two_events_loses_neither(self, db_path, notes):
        rec = _Recorder()
        w = EventWriter(1, str(db_path))
        w.subscribe(rec)
        w.emit("task_started")
        w.emit("tool_start", {"description": "x"})
        with db.get_db(db_path) as conn:
            for _ in range(notes):
                db.append_task_event(conn, 1, "progress_text", {"text": "note"})
        w.emit("result", {"text": "ok"})
        w.emit("done", {"stop_reason": "completed"})

        with db.get_db(db_path) as conn:
            rows = db.get_task_events(conn, 1)
        assert [r["kind"] for r in rows] == [
            "task_started", "tool_start", *["progress_text"] * notes, "result", "done"]
        stored = [(r["seq"], r["kind"]) for r in rows if r["kind"] != "progress_text"]
        assert [(e.seq, e.kind) for e in rec.events] == stored

    def test_seq_stays_above_pruned_rows(self, db_path):
        """A client's resume cursor may stand on a row that is gone since."""
        w = EventWriter(1, str(db_path))
        w.emit("task_started")
        for _ in range(3):
            last = w.emit("text_delta", {"text": "a"})
        with db.get_db(db_path) as conn:
            db.delete_task_events_by_kind(conn, 1, "text_delta")
        assert w.emit("result", {"text": "ok"}).seq == last.seq + 1

    def test_the_writers_timestamp_is_the_stored_one(self, db_path):
        event = EventWriter(1, str(db_path)).emit("task_started")
        with db.get_db(db_path) as conn:
            db.append_task_event(conn, 1, "cancelled")
            rows = db.get_task_events(conn, 1)
        assert rows[0]["created_at"] == event.created_at
        assert rows[1]["created_at"].endswith("Z")


class TestMaxTaskEventSeq:
    def test_zero_when_no_events(self, db_path):
        with db.get_db(db_path) as conn:
            assert db.get_max_task_event_seq(conn, 99) == 0

    def test_returns_max(self, db_path):
        w = EventWriter(40, str(db_path))
        w.emit("task_started")
        w.emit("tool_start", {})
        with db.get_db(db_path) as conn:
            assert db.get_max_task_event_seq(conn, 40) == 2


class TestDeleteTaskEventsByKind:
    def test_deletes_only_named_kind_for_task(self, db_path):
        w = EventWriter(11, str(db_path))
        w.emit("task_started")
        w.emit("text_delta", {"text": "hel"})
        w.emit("text_delta", {"text": "lo"})
        w.emit("result", {"text": "hello"})
        with db.get_db(db_path) as conn:
            removed = db.delete_task_events_by_kind(conn, 11, "text_delta")
            assert removed == 2
            kinds = [r["kind"] for r in db.get_task_events(conn, 11)]
        # Lifecycle rows survive; only the deltas are pruned.
        assert kinds == ["task_started", "result"]

    def test_leaves_other_tasks_untouched(self, db_path):
        EventWriter(20, str(db_path)).emit("text_delta", {"text": "a"})
        EventWriter(21, str(db_path)).emit("text_delta", {"text": "b"})
        with db.get_db(db_path) as conn:
            assert db.delete_task_events_by_kind(conn, 20, "text_delta") == 1
            assert [r["kind"] for r in db.get_task_events(conn, 21)] == ["text_delta"]


class TestCleanupDeletesEvents:
    def test_cleanup_old_tasks_removes_events(self, db_path):
        with db.get_db(db_path) as conn:
            tid = db.create_task(conn, prompt="x", user_id="u", source_type="cli")
            db.update_task_status(conn, tid, "completed", result="done")
            # Backdate completion beyond the retention window.
            conn.execute(
                "UPDATE tasks SET completed_at = datetime('now', '-30 days') WHERE id = ?",
                (tid,),
            )
        EventWriter(tid, str(db_path)).emit("done", {"stop_reason": "completed"})
        with db.get_db(db_path) as conn:
            assert len(db.get_task_events(conn, tid)) == 1
            db.cleanup_old_tasks(conn, retention_days=7)
            assert db.get_task_events(conn, tid) == []
