"""A prompt job's precheck: a task of its own on the worker pool, whose exit code
decides whether the prompt runs.

The precheck runs where a `command:` job does (`sandbox.confined_command`), so
`email watch` reaches a connected account over the skill proxy's private channel
like any task in the job's sandbox. These tests fake the spawn at that seam,
`confined_command.run_capture`, and drive the rest for real: the task row,
`process_one_task`'s outcome branch, the prompt task, the cursor in KV.
"""

from __future__ import annotations

import json
import shlex
import subprocess
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from istota import db, scheduler
from istota.config import Config, UserConfig
from istota.lib.untrusted import frame_untrusted
from istota.mail import watch
from istota.rooms import egress

USER = "alice"
WATCH = "istota-skill email watch --account work --to 'enquiries+*@example.com'"
PROMPT = "Answer enquiries about the flat."


@pytest.fixture
def config(db_path, tmp_path):
    (tmp_path / "mount" / "Users" / USER).mkdir(parents=True)
    return Config(
        db_path=db_path,
        workspace_path=tmp_path / "mount",
        temp_dir=tmp_path / "temp",
        users={USER: UserConfig()},
    )


def _job(config, *, precheck=WATCH, prompt=PROMPT, name="enquiries", user_id=USER) -> int:
    """A daily job whose slot was a minute ago, so one tick queues it and the next
    queues nothing unless something left it due."""
    slot = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=1)
    with db.get_db(config.db_path) as conn:
        job_id = conn.execute(
            "INSERT INTO scheduled_jobs (user_id, name, cron_expression, timezone, prompt, "
            "precheck, created_at) VALUES (?, ?, ?, 'UTC', ?, ?, ?)",
            (user_id, name, f"{slot.minute} {slot.hour} * * *", prompt, precheck,
             (slot - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S")),
        ).lastrowid
    return job_id


def _tick(config) -> list[int]:
    with db.get_db(config.db_path) as conn, patch.object(scheduler, "_sync_cron_files"):
        return scheduler.check_scheduled_jobs(conn, config)


def _task(config, task_id) -> db.Task:
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id)


def _tasks(config, job_id) -> list[db.Task]:
    with db.get_db(config.db_path) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM tasks WHERE scheduled_job_id = ? ORDER BY id", (job_id,),
        )]
        return [db.get_task(conn, i) for i in ids]


def _job_row(config, job_id):
    with db.get_db(config.db_path) as conn:
        return db.get_scheduled_job(conn, job_id)


def _cursor(config, job_id, account="work"):
    with db.get_db(config.db_path) as conn:
        row = db.kv_get(conn, USER, watch.NAMESPACE, watch.cursor_key(job_id, account))
    return row["value"] if row else None


def _new(cursor="1234+abc", more=False):
    return {
        "status": "new", "account": "work",
        "trigger": {"kind": "imap", "account": "work", "folder": "INBOX",
                    "uidvalidity": 7, "uid": 42},
        "untrusted": True,
        "message": {"from": "stranger@example.net", "subject": "the flat",
                    "body": "Is it still available?"},
        "cursor": cursor, "more": more,
    }


def _none(cursor="7:43", reset=None):
    envelope = {"status": "none", "account": "work", "cursor": cursor, "more": False}
    if reset:
        envelope["reset"] = reset
    return envelope


def _run(config, *, code=0, stdout="", stderr=""):
    """Claim and process one task with the precheck's spawn answered by
    ``(code, stdout)``. Returns what the spawn was handed."""
    seen: dict = {}

    def fake(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    with (
        patch("istota.executor._bwrap_available", return_value=True),
        patch("istota.sandbox.confined_command.on_daemon_path", lambda name: f"/usr/bin/{name}"),
        patch("istota.sandbox.confined_command.run_capture", side_effect=fake),
        patch("istota.scheduler.discover_calendars_for_task", return_value=[]),
    ):
        scheduler.process_one_task(config)
    return seen


def _run_prompt(config, *, success=True):
    """Process the prompt task with the brain answering ``success``."""
    with (
        patch("istota.scheduler.execute_task",
              return_value=(success, "answered" if success else "boom", None, None)),
        patch("istota.scheduler.asyncio.run", return_value=42),
    ):
        scheduler.process_one_task(config)


def _last_attempt(config, task_id):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET attempt_count = max_attempts - 1 WHERE id = ?", (task_id,))


class TestTheTickQueuesAPrecheck:
    def test_a_due_job_with_a_precheck_queues_the_precheck_not_the_prompt(self, config):
        job_id = _job(config)
        created = _tick(config)

        assert len(created) == 1
        task = _task(config, created[0])
        assert task.job_phase == "precheck"
        assert task.command == WATCH
        assert task.prompt == ""
        assert task.queue == "background"
        assert task.heartbeat_silent and task.skip_log_channel
        assert task.output_target is None
        assert task.scheduled_job_id == job_id
        assert _job_row(config, job_id).last_run_at is not None

    def test_a_job_without_one_queues_its_prompt_as_before(self, config):
        job_id = _job(config, precheck="")
        created = _tick(config)
        task = _task(config, created[0])
        assert task.job_phase == "" and task.prompt == PROMPT
        assert task.precheck_output is None and task.trigger_key is None
        assert _job_row(config, job_id).precheck == ""

    def test_run_now_queues_the_precheck(self, config):
        job_id = _job(config)
        with db.get_db(config.db_path) as conn:
            task_id, refusal = scheduler.run_scheduled_job_now(
                conn, config, db.get_scheduled_job(conn, job_id),
            )
        assert refusal == ""
        assert _task(config, task_id).job_phase == "precheck"

    def test_a_running_precheck_holds_off_the_next_tick(self, config):
        _job(config)
        assert len(_tick(config)) == 1
        assert _tick(config) == []


class TestExitZeroRunsThePrompt:
    def test_the_prompt_task_carries_the_output_the_trigger_and_the_cursor(self, config):
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        stdout = json.dumps(_new())
        _run(config, code=0, stdout=stdout)

        precheck = _task(config, precheck_id)
        assert precheck.status == "completed"
        tasks = _tasks(config, job_id)
        assert len(tasks) == 2
        prompt_task = tasks[1]
        assert prompt_task.job_phase == ""
        assert prompt_task.prompt == PROMPT
        assert prompt_task.precheck_output == stdout
        assert json.loads(prompt_task.trigger_key) == _new()["trigger"]
        assert prompt_task.trigger_cursor == "1234+abc"
        assert prompt_task.status == "pending"
        # Nothing is committed until the prompt task has done its work.
        assert _cursor(config, job_id) is None

    def test_a_shell_precheck_hands_its_output_on_with_no_trigger(self, config):
        job_id = _job(config, precheck="test -s /tmp/inbox && cat /tmp/inbox")
        _tick(config)
        _run(config, code=0, stdout="two new files\n")
        prompt_task = _tasks(config, job_id)[1]
        assert prompt_task.precheck_output == "two new files\n"
        assert prompt_task.trigger_key is None and prompt_task.trigger_cursor is None

    def test_the_output_is_capped(self, config):
        job_id = _job(config, precheck="cat big")
        _tick(config)
        _run(config, code=0, stdout="x" * (scheduler.PRECHECK_OUTPUT_MAX_BYTES + 100))
        assert len(_tasks(config, job_id)[1].precheck_output) == scheduler.PRECHECK_OUTPUT_MAX_BYTES

    def test_a_watch_answer_that_does_not_read_is_a_failure(self, config):
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        _last_attempt(config, precheck_id)
        _run(config, code=0, stdout="not json")
        assert _task(config, precheck_id).status == "failed"
        assert len(_tasks(config, job_id)) == 1
        assert _job_row(config, job_id).consecutive_failures == 1

    def test_the_precheck_alone_does_not_clear_the_failure_counter(self, config):
        """A prompt task that keeps failing on the same message has to reach the
        suspension threshold: each failure is followed by a precheck that finds
        the message again, and that must not count as the job working."""
        job_id = _job(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET consecutive_failures = 2 WHERE id = ?", (job_id,))
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new()))
        assert _job_row(config, job_id).consecutive_failures == 2


class TestExitOneSkips:
    def test_nothing_new_queues_nothing_counts_nothing_and_moves_the_cursor(self, config, caplog):
        job_id = _job(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET consecutive_failures = 2 WHERE id = ?", (job_id,))
        precheck_id = _tick(config)[0]
        with caplog.at_level("INFO", logger="istota.scheduler"):
            _run(config, code=1, stdout=json.dumps(_none(reset="first_run")))

        precheck = _task(config, precheck_id)
        assert precheck.status == "completed"
        assert precheck.result == "nothing new"
        assert len(_tasks(config, job_id)) == 1
        assert _job_row(config, job_id).consecutive_failures == 0
        assert _cursor(config, job_id) == "7:43"
        assert any("first_run" in r.getMessage() for r in caplog.records)

    def test_a_shell_precheck_exiting_one_skips(self, config):
        job_id = _job(config, precheck="test -s /tmp/inbox")
        precheck_id = _tick(config)[0]
        _run(config, code=1)
        assert _task(config, precheck_id).status == "completed"
        assert len(_tasks(config, job_id)) == 1

    def test_a_watch_exit_one_without_its_answer_is_a_failure(self, config):
        """`istota-skill` exits 1 when it cannot reach the proxy at all. Read as
        "nothing new" that would hide a broken job for ever."""
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        _last_attempt(config, precheck_id)
        _run(config, code=1, stderr="Skill proxy socket not found: /x")
        assert _task(config, precheck_id).status == "failed"
        assert _job_row(config, job_id).consecutive_failures == 1
        assert _cursor(config, job_id) is None


class TestASkillPrecheckExitingOne:
    """Every skill CLI exits 1 on an error (`skills/_cli.fail`), and so does
    `istota-skill` when the proxy refuses or cannot be reached. Only a clean exit 1
    is "nothing new"; the rest is a broken job and must count as one."""

    SKILL = "istota-skill feeds has-new"

    def _failed(self, config, job_id, precheck_id, *, consecutive=2):
        assert _task(config, precheck_id).status == "failed"
        assert len(_tasks(config, job_id)) == 1
        row = _job_row(config, job_id)
        assert row.consecutive_failures == consecutive + 1
        return row

    def _with_failures(self, config, consecutive=2):
        job_id = _job(config, precheck=self.SKILL)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET consecutive_failures = ? WHERE id = ?",
                (consecutive, job_id),
            )
        precheck_id = _tick(config)[0]
        _last_attempt(config, precheck_id)
        return job_id, precheck_id

    def test_an_error_envelope_is_a_failure_and_resolves_nothing(self, config):
        from istota.notifications.resolvers import cron_job as cron_job_source

        job_id, precheck_id = self._with_failures(config)
        with patch.object(cron_job_source, "resolve_for_job") as resolve:
            _run(config, code=1, stdout=json.dumps({"status": "error", "error": "db_locked"}))
        row = self._failed(config, job_id, precheck_id)
        assert "db_locked" in (row.last_error or "")
        assert not any(call.args[2] == job_id for call in resolve.call_args_list)

    def test_a_withheld_skill_on_a_limited_job_is_a_failure(self, config):
        """What the proxy answers a limited job whose precheck names a skill the
        job has no `skill:` grant for (`SkillProxy`, `egress_not_approved`)."""
        job_id, precheck_id = self._with_failures(config)
        message = "egress_not_approved: the feeds skill is not approved for this task"
        _run(
            config, code=1, stderr=message,
            stdout=json.dumps({"status": "error", "reason": "egress_not_approved",
                               "skill": "feeds", "error": message}) + "\n",
        )
        row = self._failed(config, job_id, precheck_id)
        assert "egress_not_approved" in (row.last_error or "")

    def test_a_proxy_it_cannot_reach_is_a_failure(self, config):
        job_id, precheck_id = self._with_failures(config)
        _run(config, code=1, stderr="Skill proxy socket not found: /x")
        self._failed(config, job_id, precheck_id)

    def test_a_clean_exit_one_still_skips(self, config):
        job_id, precheck_id = self._with_failures(config)
        _run(config, code=1, stdout=json.dumps({"status": "ok", "new": 0}))
        assert _task(config, precheck_id).status == "completed"
        assert _task(config, precheck_id).result == "nothing new"
        assert _job_row(config, job_id).consecutive_failures == 0

    def test_a_shell_precheck_keeps_its_plain_exit_one(self, config):
        _job(config, precheck="test -s /tmp/inbox || echo empty >&2")
        precheck_id = _tick(config)[0]
        _run(config, code=1, stderr="empty")
        assert _task(config, precheck_id).status == "completed"


class TestAnythingElseFails:
    def test_exit_two_is_a_failed_occurrence(self, config):
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        _last_attempt(config, precheck_id)
        _run(config, code=2, stdout=json.dumps({"status": "error", "error": "connect_failed"}))
        assert _task(config, precheck_id).status == "failed"
        assert len(_tasks(config, job_id)) == 1
        row = _job_row(config, job_id)
        assert row.consecutive_failures == 1
        assert "connect_failed" in (row.last_error or "")

    def test_an_early_failure_retries_like_any_task(self, config):
        _job(config)
        precheck_id = _tick(config)[0]
        _run(config, code=2)
        assert _task(config, precheck_id).status == "pending"


class TestMore:
    def _drain_once(self, config, *, more):
        job_id = _job(config)
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new(more=more)))
        _run_prompt(config)
        return job_id

    def test_more_leaves_the_job_due_on_the_next_tick(self, config):
        job_id = self._drain_once(config, more=True)
        created = _tick(config)
        assert len(created) == 1
        assert _task(config, created[0]).job_phase == "precheck"
        assert _task(config, created[0]).scheduled_job_id == job_id

    def test_without_more_the_job_waits_for_its_next_slot(self, config):
        self._drain_once(config, more=False)
        assert _tick(config) == []


class TestTheCursorCommit:
    def test_it_commits_when_the_prompt_task_succeeds(self, config):
        job_id = _job(config)
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new()))
        _run_prompt(config, success=True)
        assert _cursor(config, job_id) == "1234+abc"

    def test_it_stays_when_the_prompt_task_fails(self, config):
        job_id = _job(config)
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new()))
        prompt_task = _tasks(config, job_id)[1]
        _last_attempt(config, prompt_task.id)
        _run_prompt(config, success=False)
        assert _task(config, prompt_task.id).status == "failed"
        assert _cursor(config, job_id) is None
        assert _job_row(config, job_id).consecutive_failures == 1


class TestTheAnswerIsNotIndexed:
    """A job answering a stranger's mail in the correspondent posture keeps the
    user's own turn, so the auto-index after its success must ask about the
    posture itself, for the user's namespace and the room's."""

    def _indexed(self, config, **job_columns):
        from istota.config import MemorySearchConfig

        config.memory_search = MemorySearchConfig(enabled=True, auto_index_conversations=True)
        job_id = _job(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE scheduled_jobs SET send_mail = 'policy', mail_posture = ? WHERE id = ?",
                (job_columns.get("mail_posture", ""), job_id),
            )
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new()))
        with patch("istota.memory.search.index_conversation") as index:
            _run_prompt(config)
        assert _tasks(config, job_id)[1].status == "completed"
        return [call.args[1] for call in index.call_args_list]

    def test_a_posture_answer_is_indexed_nowhere(self, config):
        assert self._indexed(config) == []

    def test_control_an_owner_jobs_answer_is_indexed(self, config):
        assert USER in self._indexed(config, mail_posture="owner")


class TestWhatRuns:
    def test_the_skill_form_runs_as_a_quoted_argv_in_the_task_sandbox(self, config):
        _job(config)
        _tick(config)
        seen = _run(config, code=1, stdout=json.dumps(_none()))
        assert seen["argv"][0].endswith("bwrap")
        tail = seen["argv"][seen["argv"].index("--") + 1:]
        script = tail[-1]
        assert script.endswith(shlex.join([
            "istota-skill", "email", "watch", "--account", "work",
            "--to", "enquiries+*@example.com",
        ]))

    def test_a_non_admin_runs_the_skill_form(self, config):
        config.users["bob"] = UserConfig()
        config.admin_users = {"bob"}
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        seen = _run(config, code=1, stdout=json.dumps(_none()))
        assert "argv" in seen
        assert _task(config, precheck_id).status == "completed"
        assert _cursor(config, job_id) == "7:43"

    def test_a_non_admin_shell_precheck_never_runs(self, config):
        config.users["bob"] = UserConfig()
        config.admin_users = {"bob"}
        _job(config, precheck="cat /etc/hostname")
        precheck_id = _tick(config)[0]
        _last_attempt(config, precheck_id)
        seen = _run(config, code=0, stdout="x")
        assert seen == {}
        assert _task(config, precheck_id).status == "failed"


class TestTheApprovalCoversThePrecheck:
    def test_a_precheck_occurrence_runs_its_job_s_text(self, config):
        job_id = _job(config)
        precheck_id = _tick(config)[0]
        with db.get_db(config.db_path) as conn:
            subject = egress.cron_subject("enquiries")
            row = egress.job_row_by_subject(conn, USER, subject)
            egress.approve_job(conn, USER, subject, "open", egress.job_digest(row), decided_via="cli")
            assert egress.job_approved(conn, db.get_task(conn, precheck_id), "open")
            # An edit of the precheck while the occurrence waited: it no longer runs
            # the approved text.
            conn.execute("UPDATE scheduled_jobs SET precheck = 'cat x' WHERE id = ?", (job_id,))
            assert not egress._task_runs_row_text(
                conn, db.get_task(conn, precheck_id), egress.job_row(conn, db.get_task(conn, precheck_id)),
            )

    def test_the_prompt_occurrence_runs_its_job_s_text(self, config):
        job_id = _job(config)
        _tick(config)
        _run(config, code=0, stdout=json.dumps(_new()))
        with db.get_db(config.db_path) as conn:
            prompt_task = db.get_task(conn, _tasks(config, job_id)[1].id)
            assert egress._task_runs_row_text(conn, prompt_task, egress.job_row(conn, prompt_task))
            assert egress.occurrence_text_digest(conn, prompt_task.id) == egress.task_text_digest(
                {c: getattr(db.get_scheduled_job(conn, job_id), c) for c in egress.TASK_TEXT_COLUMNS},
            )


class TestThePrompt:
    def test_the_output_reaches_the_request_fenced_and_the_row_keeps_its_prompt(self, config):
        from istota.executor import execute_task

        job_id = _job(config)
        _tick(config)
        stdout = json.dumps(_new())
        _run(config, code=0, stdout=stdout)
        prompt_task = _tasks(config, job_id)[1]

        _, rendered, _, _ = execute_task(prompt_task, config, [], dry_run=True)

        assert frame_untrusted(stdout, "JOB PRECHECK OUTPUT") in rendered
        user_half = rendered.split("===== USER =====", 1)[1]
        assert "JOB PRECHECK OUTPUT" in user_half
        assert _task(config, prompt_task.id).prompt == PROMPT
