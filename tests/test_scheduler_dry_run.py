"""``istota run --dry-run`` and ``istota-scheduler --dry-run`` change nothing.

Both used to claim each task and complete it: a ``command`` job ran, the whole
prompt was posted to the room as the answer, and the user's message was marked
answered (#1361). So these compare the database and the workspace before and
after, through the two entry points and the real `execute_task`.
"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from istota import cli, db, scheduler
from istota.config import BriefingConfig, NextcloudConfig, TalkConfig, UserConfig
from istota.user_briefings import ensure_briefing


def _rows(db_path: Path) -> dict:
    with db.get_db(db_path) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
        )]
        out = {}
        for table in tables:
            try:
                out[table] = [tuple(r) for r in conn.execute(f'SELECT * FROM "{table}"')]
            except db.sqlite3.OperationalError:  # a virtual table with no module loaded
                continue
        return out


def _tree(root: Path) -> dict:
    return {
        str(p.relative_to(root)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


@pytest.fixture
def config(make_config, db_path, monkeypatch):
    cfg = make_config(
        nextcloud=NextcloudConfig(
            url="https://nc.example.com", username="istota", app_password="s",
        ),
        talk=TalkConfig(enabled=True, bot_username="istota"),
        users={"alice": UserConfig(display_name="Alice")},
    )
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    monkeypatch.setattr("istota.executor.discover_calendars_for_task", lambda *a: [])
    return cfg


@pytest.fixture
def queued(config, tmp_path):
    """One pending task of each kind, a retried ``once`` job among them."""
    marker = tmp_path / "RAN"
    with db.get_db(config.db_path) as conn:
        job = conn.execute(
            "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, command, once, enabled) "
            "VALUES ('alice', 'touch', '0 9 * * *', '', ?, 1, 1)", (f"touch {marker}",),
        ).lastrowid
        ids = {
            "talk": db.create_task(
                conn, prompt="what is on today?", user_id="alice",
                source_type="talk", conversation_token="room1",
            ),
            "command": db.create_task(
                conn, prompt="", user_id="alice", source_type="scheduled",
                command=f"touch {marker}", scheduled_job_id=job, queue="background",
            ),
            "skill": db.create_task(
                conn, prompt="", user_id="alice", source_type="scheduled",
                skill="feeds", skill_args=json.dumps(["poll"]), queue="background",
            ),
        }
        conn.execute("UPDATE tasks SET attempt_count = 1 WHERE id = ?", (ids["talk"],))
    return ids, marker


def _istota_run(once=False, briefings=False):
    cli.cmd_run(argparse.Namespace(config=None, briefings=briefings, once=once, dry_run=True))


class TestADryRunChangesNothing:
    @pytest.mark.parametrize("entry", ["istota run", "istota-scheduler"])
    def test_rows_files_and_surfaces_are_as_they_were(self, config, queued, capsys, entry):
        ids, marker = queued
        rows, files = _rows(config.db_path), _tree(config.workspace_path)

        with patch.object(scheduler, "post_result_to_talk", new_callable=AsyncMock) as talk, \
                patch.object(scheduler, "_execute_skill_task", return_value=(True, "ok")) as skill, \
                patch.object(scheduler, "_run_interval_gates_once") as gates, \
                patch.object(scheduler, "hydrate_user_configs"), \
                patch("istota.transport.talk.poll_talk_conversations",
                      new_callable=AsyncMock, return_value=[]) as poll:
            if entry == "istota run":
                _istota_run()
            else:
                assert scheduler.run_scheduler(config, dry_run=True) == 3

        assert not marker.exists()
        for effect in (talk, skill, gates, poll):
            effect.assert_not_called()
        assert _rows(config.db_path) == rows
        assert _tree(config.workspace_path) == files

        out = capsys.readouterr().out
        assert "what is on today?" in out
        assert f"touch {marker}" in out
        assert 'feeds ["poll"]' in out
        for task_id in ids.values():
            assert f"Task {task_id}" in out

    def test_a_long_room_calls_no_model_and_books_no_usage(self, config, capsys):
        """Context triage runs a model once the room has more than a few turns."""
        with db.get_db(config.db_path) as conn:
            for i in range(12):
                done = db.create_task(
                    conn, prompt=f"question {i}", user_id="alice",
                    source_type="talk", conversation_token="room1",
                )
                conn.execute(
                    "UPDATE tasks SET status = 'completed', result = 'answer' WHERE id = ?", (done,),
                )
            db.create_task(
                conn, prompt="and now?", user_id="alice",
                source_type="talk", conversation_token="room1",
            )
        rows = _rows(config.db_path)
        with patch("istota.brain.claude_code.ClaudeCodeBrain.execute") as model:
            assert scheduler.run_scheduler(config, dry_run=True) == 1
        model.assert_not_called()
        assert _rows(config.db_path) == rows
        assert "question 0" in capsys.readouterr().out

    def test_a_briefing_is_named_and_not_built(self, config, tmp_path, capsys):
        """Building one takes the user's next reminder off the queue."""
        reminders = config.workspace_path / "Users" / "alice" / "REMINDERS.md"
        reminders.parent.mkdir(parents=True)
        reminders.write_text("- one\n- two\n- three\n")
        block = {"title": "Reminders", "sources": [
            {"kind": "reminders", "config": {"path": "REMINDERS.md"}},
        ]}
        config.users["alice"].briefings = [
            BriefingConfig(name="morning", cron="0 7 * * *", blocks=[block]),
        ]
        ensure_briefing(config.db_path, user_id="alice", name="morning", cron="0 7 * * *")
        with db.get_db(config.db_path) as conn:
            db.create_task(
                conn, prompt="placeholder", user_id="alice", source_type="briefing",
                briefing_name="morning", queue="background",
            )
        rows, files = _rows(config.db_path), _tree(config.workspace_path)
        assert scheduler.run_scheduler(config, dry_run=True) == 1
        assert _rows(config.db_path) == rows
        assert _tree(config.workspace_path) == files
        assert not (config.db_path.parent / "modules").exists()
        assert "Briefing: morning" in capsys.readouterr().out

    def test_it_stays_out_of_the_tasks_own_control_directory(self, config, queued):
        """The daemon may claim the task while it is being rendered."""
        from istota.executor import get_task_control_dir

        ids, _marker = queued
        scheduler.run_scheduler(config, dry_run=True)
        assert not get_task_control_dir(config, "alice", ids["talk"]).exists()

    def test_max_tasks_zero_is_no_limit_as_on_a_real_pass(self, config, queued):
        assert scheduler.run_scheduler(config, max_tasks=0, dry_run=True) == 3

    def test_a_limit_stops_after_that_many(self, config, queued, capsys):
        assert scheduler.run_scheduler(config, max_tasks=1, dry_run=True) == 1
        _istota_run(once=True)
        assert "Rendered 1 task(s)" in capsys.readouterr().out

    def test_briefings_are_not_queued(self, config, capsys):
        with patch.object(scheduler, "check_briefings") as check:
            _istota_run(briefings=True)
        check.assert_not_called()
        assert "No pending tasks" in capsys.readouterr().out

    def test_a_missing_database_is_not_created(self, config, tmp_path):
        missing = replace(config, db_path=tmp_path / "none" / "istota.db")
        missing.db_path.parent.mkdir()
        assert scheduler.run_scheduler(missing, dry_run=True) == 0
        assert not missing.db_path.exists()

    def test_a_task_that_cannot_be_rendered_does_not_stop_the_rest(self, config, queued, capsys):
        ids, _marker = queued
        with patch.object(scheduler, "execute_task", side_effect=RuntimeError("boom")):
            assert scheduler.run_scheduler(config, dry_run=True) == 3
        out = capsys.readouterr().out
        assert f"Task {ids['talk']} (talk, alice): cannot be rendered" in out
        assert "boom" in out


def test_run_briefings_queues_what_is_due(config, monkeypatch, capsys):
    """`check_briefings` takes the database path; the CLI passed a connection."""
    seen = []
    monkeypatch.setattr(scheduler, "check_briefings", lambda path, cfg: seen.append(path) or [])
    cli.cmd_run(argparse.Namespace(config=None, briefings=True, once=False, dry_run=False))
    assert seen == [config.db_path]


def test_rendering_a_prompt_seeds_no_group_folder_and_touches_no_playbook(config, tmp_path):
    from types import SimpleNamespace

    from istota import executor

    playbook = tmp_path / "playbook.md"
    playbook.write_text("steps")
    os.utime(playbook, (1000, 1000))
    config.playbooks.enabled = True
    task = db.Task(id=1, status="pending", source_type="talk", user_id="alice", prompt="hi")
    db.init_db(config.db_path)

    hit = SimpleNamespace(source_id=str(playbook), content="steps", source_type="playbook")
    with patch("istota.memory.search.search", return_value=[hit]):
        assert executor._recall_playbooks(config, None, task, "hi", dry_run=True) == "- steps"
        assert playbook.stat().st_mtime == 1000
        executor._recall_playbooks(config, None, task, "hi")
        assert playbook.stat().st_mtime > 1000

    assert "GROUP.md is empty" in executor._load_group_memory(config, None, ["family"], dry_run=True)
    assert not (config.workspace_path / "Groups").exists()
