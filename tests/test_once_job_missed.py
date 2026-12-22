"""A one-time job whose minute has passed runs soon after or not at all, never in a
year with nothing said (#1388)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from istota import cron_loader, db, scheduler
from istota.config import Config, SchedulerConfig, UserConfig
from istota.notifications.resolvers import cron_entry
from istota.skills import schedules

USER = "alice"
NAME = "reminder-1"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    mount = tmp_path / "mount"
    (mount / "Users" / USER / "istota" / "config").mkdir(parents=True)
    return Config(
        db_path=path, temp_dir=tmp_path / "temp", workspace_path=mount,
        users={USER: UserConfig()}, scheduler=SchedulerConfig(),
    )


def _cron(**ago) -> str:
    at = datetime.now(UTC) - timedelta(**ago)
    return f"{at.minute} {at.hour} {at.day} {at.month} *"


def _path(config):
    return config.workspace_path / "Users" / USER / "istota" / "config" / "CRON.md"


def _write(config, cron, prompt="take the bread out", extra=""):
    _path(config).write_text(
        f'```toml\n[[jobs]]\nname = "{NAME}"\ncron = "{cron}"\n'
        f'prompt = "{prompt}"\nonce = true\n{extra}```\n'
    )


def _tick(config) -> list[int]:
    with db.get_db(config.db_path) as conn:
        return scheduler.check_scheduled_jobs(conn, config)


def _row(config):
    with db.get_db(config.db_path) as conn:
        return db.get_scheduled_job_by_name(conn, USER, NAME)


def _run(config, ok=True):
    """Run what is queued to its end, past the retries."""
    with (
        patch("istota.scheduler.execute_task", return_value=(ok, "done" if ok else "boom", None, None)),
        patch("istota.scheduler.asyncio.run", return_value=42),
    ):
        while True:
            with db.get_db(config.db_path) as conn:
                conn.execute("UPDATE tasks SET scheduled_for = NULL")
            if scheduler.process_one_task(config) is None:
                return


def _bell(config, source):
    with db.get_db(config.db_path) as conn:
        return [row[0] for row in conn.execute(
            "SELECT body FROM notifications WHERE source = ? AND state = 'open'", (source,),
        )]


class TestAMinuteThatPassedBeforeTheFileWasRead:
    @pytest.mark.parametrize("minutes", [1, 5, 58])
    def test_it_runs_at_once_and_only_once(self, config, minutes):
        _write(config, _cron(minutes=minutes))
        assert len(_tick(config)) == 1
        assert _tick(config) == []
        _run(config)
        assert _row(config) is None and NAME not in _path(config).read_text()
        assert _tick(config) == []

    def test_longer_ago_it_does_not_run_and_its_owner_is_told(self, config):
        _write(config, _cron(hours=3))
        for _ in range(2):
            assert _tick(config) == []
        assert len(_bell(config, cron_entry.SOURCE)) == 1

    def test_the_operators_shorter_staleness_limit_is_kept(self, config):
        config.scheduler.cron_max_staleness_minutes = 5
        _write(config, _cron(minutes=20))
        assert _tick(config) == []

    def test_moving_a_waiting_job_to_a_minute_that_passed_runs_it(self, config):
        _write(config, _cron(days=-3))
        assert _tick(config) == []
        _write(config, _cron(minutes=2))
        assert len(_tick(config)) == 1
        assert _tick(config) == []

    def test_a_switched_off_one_is_not_started(self, config):
        _write(config, _cron(minutes=2), extra="enabled = false\n")
        assert _tick(config) == []

    def test_a_daily_time_that_passed_is_still_tomorrows(self, config):
        at = datetime.now(UTC) - timedelta(minutes=5)
        _write(config, f"{at.minute} {at.hour} * * *")
        assert _tick(config) == []
        assert _bell(config, cron_entry.SOURCE) == []

    def test_a_recurring_job_is_not_caught_up(self, config):
        _write(config, _cron(minutes=2))
        text = _path(config).read_text().replace("once = true\n", "")
        _path(config).write_text(text)
        assert _tick(config) == []

    def test_an_old_row_whose_time_passed_long_ago_does_not_start_on_an_upgrade(self, config):
        cron = _cron(minutes=5)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, once) "
                "VALUES (?, ?, ?, 'take the bread out', 1)", (USER, NAME, cron),
            )
        _write(config, cron)
        assert _tick(config) == []


class TestMonthsAhead:
    def test_a_reminder_months_ahead_waits_and_is_no_problem(self, config):
        _write(config, _cron(days=-200))
        assert _tick(config) == []
        assert _bell(config, cron_entry.SOURCE) == []

    def test_one_almost_a_year_ahead_still_waits_and_is_named(self, config):
        _write(config, _cron(days=-350))
        assert _tick(config) == []
        assert _row(config).auto_disabled_at is None
        assert NAME in _bell(config, cron_entry.SOURCE)[0]

    @pytest.mark.parametrize("ago,named", [
        ({"hours": 3}, True), ({"days": -350}, True), ({"days": -200}, False), ({"minutes": 3}, False),
    ])
    def test_the_check_names_it_without_refusing_the_file(self, config, monkeypatch, ago, named):
        monkeypatch.setenv("ISTOTA_USER_ID", USER)
        monkeypatch.setattr("istota.config.load_config", lambda *a, **k: config)
        _write(config, _cron(**ago))
        answer = schedules.cmd_check(None)
        assert answer["status"] == "ok" and answer["problems"] == []
        assert bool(answer["warnings"]) is named


class TestNeverTwice:
    def test_a_file_that_keeps_the_finished_job(self, config, monkeypatch):
        """The write that takes it out is refused, then the daemon restarts and reads
        the file again."""
        _write(config, _cron(minutes=2))
        assert len(_tick(config)) == 1
        monkeypatch.setattr(cron_loader, "_write_cron_md", lambda *a, **k: False)
        _run(config)
        assert NAME in _path(config).read_text()
        for _ in range(3):
            assert _tick(config) == []

    def test_a_schedule_that_comes_round_again_does_not_bring_it_back(self, config, monkeypatch):
        _write(config, "* * * * *")
        with db.get_db(config.db_path) as conn:
            scheduler._sync_cron_files(conn, config)
            conn.execute("UPDATE scheduled_jobs SET created_at = datetime('now', '-3 minutes')")
        assert len(_tick(config)) == 1
        monkeypatch.setattr(cron_loader, "_write_cron_md", lambda *a, **k: False)
        _run(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE scheduled_jobs SET last_run_at = datetime('now', '-3 minutes')")
        assert _tick(config) == []

    def test_a_row_made_again_for_text_that_ran_at_that_time(self, config):
        _write(config, _cron(minutes=2))
        assert len(_tick(config)) == 1
        _run(config)
        _write(config, _cron(minutes=2))
        assert _tick(config) == []

    def test_an_edit_of_its_time_while_it_runs(self, config):
        _write(config, _cron(minutes=5))
        assert len(_tick(config)) == 1
        _write(config, _cron(minutes=2))
        assert _tick(config) == []
        _run(config)
        assert _row(config) is None and _tick(config) == []


class TestFailedForGood:
    def test_it_does_not_come_due_in_a_year_and_the_bell_says_so(self, config):
        _write(config, _cron(minutes=2))
        _tick(config)
        _run(config, ok=False)
        assert _row(config).auto_disabled_at
        body, = _bell(config, "job_failure")
        assert "next scheduled time" not in body and "one-time" in body
        assert _tick(config) == []
        assert _bell(config, cron_entry.SOURCE) == []

    def test_run_now_that_works_finishes_it(self, config):
        _write(config, _cron(minutes=2))
        _tick(config)
        _run(config, ok=False)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-1 hour'), "
                         "completed_at = datetime('now', '-1 hour')")
            task_id, refusal = scheduler.run_scheduled_job_now(conn, config, _row(config))
        assert refusal == "" and task_id
        _run(config)
        assert _row(config) is None and NAME not in _path(config).read_text()

    def test_a_new_time_starts_it_again(self, config):
        _write(config, _cron(minutes=30))
        _tick(config)
        _run(config, ok=False)
        _write(config, _cron(days=-2))
        assert _tick(config) == []
        assert _row(config).auto_disabled_at is None

    def test_one_with_a_near_next_time_keeps_it(self, config):
        _write(config, "* * * * *")
        with db.get_db(config.db_path) as conn:
            scheduler._sync_cron_files(conn, config)
            conn.execute("UPDATE scheduled_jobs SET created_at = datetime('now', '-3 minutes')")
        _tick(config)
        _run(config, ok=False)
        assert _row(config).auto_disabled_at is None
        assert "next scheduled time" in _bell(config, "job_failure")[0]

    def test_a_failed_trial_run_leaves_a_reminder_a_year_ahead_alone(self, config):
        _write(config, _cron(days=-350))
        _tick(config)
        with db.get_db(config.db_path) as conn:
            scheduler.run_scheduled_job_now(conn, config, _row(config))
        _run(config, ok=False)
        assert _row(config).auto_disabled_at is None


class TestFoundInReview:
    def test_a_cron_that_names_a_year_does_not_stop_the_sync(self, config, monkeypatch):
        year = datetime.now(UTC).year + 2
        _write(config, f"30 14 17 2 * 0 {year}")
        text = _path(config).read_text().replace(
            "```toml\n", '```toml\n[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "p"\n', 1)
        _path(config).write_text(text)
        assert _tick(config) == []
        assert _row(config) is not None
        with db.get_db(config.db_path) as conn:
            assert db.get_scheduled_job_by_name(conn, USER, "daily") is not None
        assert str(year) in _bell(config, cron_entry.SOURCE)[0]

    def test_a_corrected_timezone_starts_a_failed_one_again(self, config):
        cron = _cron(minutes=1)
        _write(config, cron)
        _tick(config)
        _run(config, ok=False)
        assert _row(config).auto_disabled_at
        _write(config, cron, extra='timezone = "Atlantic/Azores"\n')
        _tick(config)
        assert _row(config).auto_disabled_at is None

    def test_a_stale_copy_saved_after_a_run_by_hand_does_not_run_it_again(self, config):
        _write(config, _cron(minutes=-5))
        _tick(config)
        with db.get_db(config.db_path) as conn:
            scheduler.run_scheduled_job_now(conn, config, _row(config))
        _run(config)
        assert _row(config) is None
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-12 minutes')")
        _write(config, _cron(minutes=2))
        assert _tick(config) == []

    def _prechecked(self, config):
        _write(config, _cron(minutes=2), extra='precheck = "istota-skill feeds list"\n')
        precheck, = _tick(config)
        outcome = scheduler.PrecheckOutcome(True, "found")
        return precheck, outcome

    def _hand_over(self, config, precheck, outcome):
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (precheck,))
            return scheduler._queue_prompt_after_precheck(
                conn, config, db.get_task(conn, precheck), _row(config), outcome)

    def test_a_prompt_that_fails_after_a_slow_precheck_is_over_too(self, config):
        precheck, outcome = self._prechecked(config)
        self._hand_over(config, precheck, outcome)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-5 minutes') WHERE id = ?",
                         (precheck,))
            conn.execute("UPDATE scheduled_jobs SET last_run_at = datetime('now', '-5 minutes')")
        _run(config, ok=False)
        assert _row(config).auto_disabled_at
        assert "one-time" in _bell(config, "job_failure")[0]

    def test_run_now_gets_past_the_precheck_of_a_suspended_job(self, config):
        precheck, outcome = self._prechecked(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'failed', "
                         "created_at = datetime('now', '-1 hour')")
            conn.execute("UPDATE scheduled_jobs SET auto_disabled_at = datetime('now', '-30 minutes')")
            again, refusal = scheduler.run_scheduled_job_now(conn, config, _row(config))
        assert refusal == ""
        assert "queued task" in self._hand_over(config, again, outcome)
