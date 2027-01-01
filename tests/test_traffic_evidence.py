"""What outlives a task's normal clean-up because a traffic finding lists the task.

A kept task stays whole, with its logs, steps and grants, for `traffic_retention_days`,
and nothing beside it does. The readers that take a task row's presence for its age must
not see one that is older than `task_retention_days`.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from istota import db
from istota.commands import CommandContext, cmd_retry
from istota.outbound import store

NORA, ROOM = "nora", "nora-room"
DROP = "drop.example"


@pytest.fixture
def config(make_config):
    cfg = make_config()
    cfg.email.enabled = False
    db.init_db(cfg.db_path)
    return cfg


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as conn:
        yield conn


def _task(conn, *, age=30, status="completed", source="web", prompt="find the minutes",
          result="Found.", room=ROOM):
    """A finished task of nora's that ended ``age`` days ago, with a row in each table
    that the clean-up empties along with it."""
    ident = db.create_task(
        conn, prompt=prompt, user_id=NORA, source_type=source, conversation_token=room)
    conn.execute(
        "UPDATE tasks SET status = ?, result = ?, created_at = datetime('now', ?), "
        "completed_at = datetime('now', ?) WHERE id = ?",
        (status, result, f"-{age} days", f"-{age} days", ident))
    db.log_task(conn, ident, "info", "a line")
    db.append_task_event(conn, ident, "tool_start", {"name": "WebFetch"})
    conn.execute(
        "INSERT INTO credential_task_grants (task_id, user_id, name, policy_revision) "
        "VALUES (?, ?, 'portal', 1)", (ident, NORA))
    return ident


def _finding(conn, *tasks, state="open", destination=DROP):
    return conn.execute(
        "INSERT INTO traffic_findings (rule, user_id, path, destination, task_ids, evidence, "
        "state, first_seen, last_seen) VALUES ('unasked_send', ?, 'web_fetch', ?, ?, '{}', ?, ?, ?)",
        (NORA, destination, json.dumps(tasks), state, *[db.iso_utc_now()] * 2)).lastrowid


def _left(conn):
    return {row[0] for row in conn.execute("SELECT id FROM tasks")}


TABLES = ("task_logs", "task_events", "credential_task_grants")


class TestKeptTasks:
    @pytest.mark.parametrize("state, kept", [("open", True), ("real", True), ("expected", False)])
    def test_by_the_state_of_the_finding(self, conn, state, kept):
        ident = _task(conn)
        _finding(conn, ident, state=state)
        assert store.kept_tasks(conn, 90) == ({ident} if kept else set())

    def test_any_finding_that_lists_it_is_enough(self, conn):
        shared, other = _task(conn), _task(conn)
        first = _finding(conn, shared, other)
        _finding(conn, shared, destination="other.example")
        store.set_state(conn, first, "expected", admin="dana")
        assert store.kept_tasks(conn, 90) == {shared}

    def test_up_to_the_age_limit(self, conn):
        young, old = _task(conn, age=89), _task(conn, age=91)
        _finding(conn, young, old)
        assert store.kept_tasks(conn, 90) == {young}
        assert store.kept_tasks(conn, 0) == {young, old}

    def test_one_that_has_not_finished_counts_and_one_that_is_gone_does_not(self, conn):
        running = db.create_task(conn, prompt="p", user_id=NORA, source_type="web")
        _finding(conn, running, running + 1000)
        assert store.kept_tasks(conn, 90) == {running}


class TestCleanup:
    def test_a_kept_task_stays_whole_and_its_neighbour_goes(self, conn):
        kept, neighbour = _task(conn), _task(conn)
        _finding(conn, kept)
        assert db.cleanup_old_tasks(conn, 7) == 1
        assert _left(conn) == {kept}
        for table in TABLES:
            assert [row[0] for row in conn.execute(f"SELECT task_id FROM {table}")] == [kept]
        assert neighbour not in _left(conn)

    def test_closing_as_expected_gives_the_task_up_and_reopening_keeps_it_again(self, conn):
        ident = _task(conn)
        finding = _finding(conn, ident)
        store.set_state(conn, finding, "expected", admin="dana")
        store.set_state(conn, finding, "open", admin="dana")
        assert db.cleanup_old_tasks(conn, 7) == 0
        store.set_state(conn, finding, "real", admin="dana")
        assert db.cleanup_old_tasks(conn, 7) == 0
        store.set_state(conn, finding, "open", admin="dana")
        store.set_state(conn, finding, "expected", admin="dana")
        assert db.cleanup_old_tasks(conn, 7) == 1

    def test_the_approval_record_is_written_only_when_the_task_goes(self, conn, monkeypatch):
        seen = []
        monkeypatch.setattr(
            "istota.rooms.approval_records.keep", lambda _conn, ids: seen.extend(ids))
        kept, gone, plain = _task(conn), _task(conn), _task(conn)
        conn.execute("UPDATE tasks SET confirmation_prompt = 'Send it?' WHERE id != ?", (plain,))
        _finding(conn, kept)
        db.cleanup_old_tasks(conn, 7)
        assert seen == [gone]

    def test_more_tasks_than_a_statement_takes_variables(self, conn):
        ids = [_task(conn) for _ in range(30)]
        _finding(conn, *ids[:5])
        before = conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 20)
        try:
            assert db.cleanup_old_tasks(conn, 7) == 25
        finally:
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, before)
        assert _left(conn) == set(ids[:5])

    @pytest.mark.parametrize("damage", [
        "DROP TABLE traffic_findings",
        "UPDATE traffic_findings SET task_ids = '[1'",
    ])
    def test_nothing_goes_when_the_kept_ones_cannot_be_read(self, conn, caplog, damage):
        idents = {_task(conn), _task(conn)}
        _finding(conn, *idents)
        conn.execute(damage)
        assert db.cleanup_old_tasks(conn, 7) == 0
        assert _left(conn) == idents
        for table in TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 2
        [warning] = [r.getMessage() for r in caplog.records if "task_cleanup_skipped" in r.getMessage()]
        assert DROP not in warning

    @pytest.mark.parametrize("setting, left", [(90, True), (20, False), (0, True)])
    def test_the_cleanup_pass_uses_the_setting(self, config, setting, left):
        from istota.scheduler import run_cleanup_checks

        config.scheduler.traffic_retention_days = setting
        with db.get_db(config.db_path) as conn:
            ident = _task(conn)
            _finding(conn, ident)
        run_cleanup_checks(config)
        with db.get_db(config.db_path) as conn:
            assert _left(conn) == ({ident} if left else set())


class TestReadersThatTookPresenceForAge:
    """With the task deleted after a week, none of these could reach a month-old turn."""

    @pytest.mark.parametrize("source", ["email", "web"])
    def test_a_kept_turn_does_not_take_a_quiet_room_off_its_transcript(self, conn, source):
        """What nobody answered is in the transcript and not in `tasks`."""
        db.add_message(conn, ROOM, role="user", body="see you at nine", origin_surface="web",
                       author_user_id=NORA)
        _finding(conn, _task(conn, source=source))
        history = db.get_conversation_history(conn, ROOM, retention_days=7)
        assert [turn.prompt for turn in history] == ["see you at nine"]

    def test_a_kept_turn_is_not_read_from_the_transcript(self, conn):
        turns = {age: _task(conn, age=age, prompt=f"{age} days ago") for age in (30, 1)}
        for age, ident in turns.items():
            for role in ("user", "assistant"):
                db.add_message(conn, ROOM, role=role, body=f"{age} days ago", origin_surface="web",
                               task_id=ident)
        _finding(conn, *turns.values())
        assert db._messages_caught_up(conn, ROOM, retention_days=7)
        history = db.get_conversation_history(conn, ROOM, retention_days=7)
        assert [turn.prompt for turn in history] == ["1 days ago"]

    def test_a_kept_turn_is_not_read_beside_a_recent_one(self, conn):
        old, new = _task(conn, prompt="old"), _task(conn, prompt="new", age=1)
        _finding(conn, old, new)
        for read in (db.get_conversation_history, db.get_previous_tasks):
            assert [turn.id for turn in read(conn, ROOM, retention_days=7)] == [new]
            assert [turn.id for turn in read(conn, ROOM)] == [old, new]

    def test_the_prompt_of_a_later_task_does_not_hold_it(self, config):
        from istota.executor import _build_db_context

        with db.get_db(config.db_path) as conn:
            for age, prompt in ((30, "the month-old question"), (1, "the question of yesterday")):
                _finding(conn, _task(conn, age=age, prompt=prompt), destination=f"{age}.example")
            now = db.get_task(conn, db.create_task(
                conn, prompt="and now?", user_id=NORA, source_type="web", conversation_token=ROOM))
        config.conversation.context_recency_hours = 0
        context, _ids = _build_db_context(now, config, None)
        assert "the question of yesterday" in context
        assert "the month-old question" not in context

    async def test_retry_without_a_number_takes_a_recent_one_only(self, config, conn):
        old = _task(conn, status="failed", prompt="old")
        _finding(conn, old)

        def ctx(args=""):
            return CommandContext(config=config, conn=conn, user_id=NORA, conversation_token=ROOM,
                                  args=args, surface="web")
        assert "No failed or cancelled task" in await cmd_retry(ctx())
        recent = _task(conn, status="failed", age=1)
        assert f"#{recent}" in await cmd_retry(ctx())
        assert f"#{old}" in await cmd_retry(ctx(f"#{old}"))
