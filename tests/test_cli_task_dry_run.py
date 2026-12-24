"""``istota task --dry-run`` must not queue real work.

The flag promises to show the prompt without executing. It used to create the
task row first and only consult ``--dry-run`` inside the ``--execute`` branch,
so a run without ``-x`` left a ``pending`` row behind — and any running
scheduler picks one of those up within a tick. On a live deployment the flag
whose whole promise is that nothing runs was the flag that queued a real model
call, billed it, and delivered its answer.

So the assertions here are about the task table as much as about stdout.
"""

from __future__ import annotations

import pytest

from istota import cli, db
from istota.config import UserConfig
from istota.executor import (
    DRY_RUN_PROMPT_HEADER,
    PROMPT_SYSTEM_LABEL,
    PROMPT_USER_LABEL,
    ComposedPrompt,
    render_composed_prompt,
)


class _Args:
    def __init__(self, **kwargs):
        defaults = {
            "config": None,
            "prompt": "say something",
            "user": "alice",
            "execute": False,
            "dry_run": False,
            "conversation_token": None,
            "source_type": None,
            "no_context": True,
        }
        defaults.update(kwargs)
        for key, value in defaults.items():
            setattr(self, key, value)


@pytest.fixture
def cli_env(monkeypatch, make_config, db_path):
    """Point the CLI at an initialized tmp database and stub the executor.

    ``make_config`` and the ``db_path`` fixture both use ``tmp_path/test.db``,
    so requesting both gives a config whose ``db_path`` has a real schema.
    """
    config = make_config(users={"alice": UserConfig()})
    assert config.db_path == db_path
    monkeypatch.setattr(cli, "load_config", lambda path=None: config)

    calls = []

    def _execute_task(task, cfg, resources, **kwargs):
        calls.append({"task": task, "kwargs": kwargs})
        # Built through the product's own renderer rather than pasted as a
        # literal: the CLI's job is to print what the executor returned, and a
        # stub carrying a stale format would keep asserting that while the real
        # dry run printed something else.
        rendered = render_composed_prompt(
            ComposedPrompt(system="assembled system half", user="assembled user half")
        )
        return True, f"{DRY_RUN_PROMPT_HEADER}\n\n{rendered}", None, None

    monkeypatch.setattr("istota.executor.execute_task", _execute_task)
    return config, calls


def _task_rows(db_path):
    with db.get_db(db_path) as conn:
        return conn.execute("SELECT id, status, prompt FROM tasks").fetchall()


class TestDryRunPersistsNothing:
    def test_dry_run_writes_no_task_row(self, cli_env, db_path, capsys):
        cli.cmd_task(_Args(dry_run=True))
        assert _task_rows(db_path) == []

    def test_dry_run_writes_no_row_even_with_execute(self, cli_env, db_path, capsys):
        """``--dry-run`` wins over ``-x``; neither persists nor runs for real."""
        cli.cmd_task(_Args(dry_run=True, execute=True))
        assert _task_rows(db_path) == []

    def test_dry_run_prints_both_labelled_halves(self, cli_env, capsys):
        """The prompt is two strings now, and both have to reach the operator.

        Printing only one half would look like a working dry run — the output
        is still a screenful of prompt — while hiding exactly the layer the
        reader came to check.
        """
        cli.cmd_task(_Args(dry_run=True))
        out = capsys.readouterr().out
        assert DRY_RUN_PROMPT_HEADER in out
        assert PROMPT_SYSTEM_LABEL in out
        assert PROMPT_USER_LABEL in out
        assert "assembled system half" in out
        assert "assembled user half" in out
        assert out.index(PROMPT_SYSTEM_LABEL) < out.index(PROMPT_USER_LABEL)
        assert "Task created:" not in out

    def test_dry_run_asks_the_executor_for_a_dry_run(self, cli_env):
        _config, calls = cli_env
        cli.cmd_task(_Args(dry_run=True))
        assert len(calls) == 1
        assert calls[0]["kwargs"]["dry_run"] is True

    def test_the_task_handed_to_the_executor_is_unsaved(self, cli_env):
        """id 0 is this codebase's marker for a task with no row behind it."""
        _config, calls = cli_env
        cli.cmd_task(_Args(dry_run=True, conversation_token="tok123"))
        task = calls[0]["task"]
        assert task.id == 0
        assert task.prompt == "say something"
        assert task.user_id == "alice"
        assert task.conversation_token == "tok123"
        assert task.source_type == "talk"  # inferred from the token

    def test_no_context_reaches_the_executor(self, cli_env):
        _config, calls = cli_env
        cli.cmd_task(_Args(dry_run=True, no_context=False))
        assert calls[0]["kwargs"]["use_context"] is True


class TestTheOrdinaryPathStillQueues:
    """Guard against over-fixing: without the flag, a row is still the point."""

    def test_a_plain_submit_creates_a_pending_row(self, cli_env, db_path, capsys):
        cli.cmd_task(_Args())
        rows = _task_rows(db_path)
        assert len(rows) == 1
        assert rows[0]["status"] == "pending"
        assert rows[0]["prompt"] == "say something"

    def test_a_plain_submit_does_not_execute(self, cli_env, capsys):
        _config, calls = cli_env
        cli.cmd_task(_Args())
        assert calls == []


@pytest.mark.parametrize("success", [True, False])
def test_immediate_execution_persists_result_without_caller_transaction(cli_env, db_path, monkeypatch, success):
    config, _ = cli_env
    def execute(task, cfg, resources, **kwargs):
        assert kwargs.get("conn") is None
        return success, "fixture result", None, None
    monkeypatch.setattr("istota.executor.execute_task", execute)
    if success:
        cli.cmd_task(_Args(execute=True))
    else:
        with pytest.raises(SystemExit) as exc:
            cli.cmd_task(_Args(execute=True))
        assert exc.value.code == 1
    assert _task_rows(db_path)[0]["status"] == ("completed" if success else "failed")


def test_immediate_task_cannot_be_claimed(cli_env, monkeypatch):
    def execute(task, config, resources, **kwargs):
        with db.get_db(config.db_path) as conn:
            db.save_task_selected_skills(conn, task.id, ["developer"])
        with db.get_db(config.db_path) as conn:
            claimed = db.claim_task(conn, "scheduler", user_id=task.user_id)
        assert claimed is None
        assert task.status == "running"
        return True, "ok", None, None

    monkeypatch.setattr("istota.executor.execute_task", execute)
    cli.cmd_task(_Args(execute=True))


def test_immediate_task_heartbeat_prevents_stale_reclaim(cli_env, monkeypatch):
    import time

    config, _ = cli_env
    config.scheduler.worker_heartbeat_seconds = 1

    def execute(task, config, resources, **kwargs):
        # Make the start old enough for fallback reclaim. A real heartbeat
        # must refresh this stale value while the CLI's model call is active.
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET started_at=datetime('now','-120 minutes'), "
                         "last_heartbeat=datetime('now','-120 minutes') WHERE id=?", (task.id,))
            stale = conn.execute("SELECT last_heartbeat FROM tasks WHERE id=?", (task.id,)).fetchone()[0]
        deadline = time.monotonic() + 3
        while True:
            with db.get_db(config.db_path) as conn:
                heartbeat = conn.execute("SELECT last_heartbeat FROM tasks WHERE id=?", (task.id,)).fetchone()[0]
            if heartbeat != stale:
                break
            assert time.monotonic() < deadline, "CLI execution did not refresh its heartbeat"
            time.sleep(.02)
        with db.get_db(config.db_path) as conn:
            assert db.claim_task(conn, "scheduler", user_id=task.user_id,
                                 stuck_running_minutes=1, heartbeat_stuck_minutes=1) is None
        return True, "ok", None, None

    monkeypatch.setattr("istota.executor.execute_task", execute)
    cli.cmd_task(_Args(execute=True))
