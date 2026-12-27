"""Scheduled jobs, briefings and shared blocks across a DST change (#1090, #1100).

America/New_York, 2026: on 8 March 02:00 EST jumps to 03:00 EDT at 07:00 UTC; on
1 November 02:00 EDT falls back to 01:00 EST at 06:00 UTC, so 01:00-01:59 happens
twice. `cron_max_staleness_minutes` stays at 60 so the staleness gate runs.
"""

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from istota import db, scheduler
from istota.config import (
    BriefingConfig,
    Config,
    SchedulerConfig,
    UserConfig,
)
from istota.cron_loader import day_start, last_fire_at_or_before, next_fire_after, slot_instants
from istota.scheduler import check_briefings, check_scheduled_jobs

from .support.briefing_rows import briefing_row

NY = ZoneInfo("America/New_York")


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def _clock(mock_now, instant: datetime) -> None:
    mock_now.side_effect = lambda tz=None: instant.astimezone(tz)


def _stale_warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "Skipping stale fire" in r.getMessage()]


class TestSlotInstants:
    def test_an_ordinary_time_is_one_instant(self):
        assert slot_instants(datetime(2026, 7, 1, 9, 0), NY) == [_utc(2026, 7, 1, 13, 0)]

    @pytest.mark.parametrize("minute", [0, 30, 59])
    def test_a_time_in_the_spring_forward_gap_is_the_instant_of_the_jump(self, minute):
        assert slot_instants(datetime(2026, 3, 8, 2, minute), NY) == [_utc(2026, 3, 8, 7, 0)]

    def test_a_time_in_the_repeated_hour_is_two_instants_earliest_first(self):
        assert slot_instants(datetime(2026, 11, 1, 1, 30), NY) == [
            _utc(2026, 11, 1, 5, 30), _utc(2026, 11, 1, 6, 30),
        ]


class TestNextFireAfter:
    def test_aware_croniter_double_fire_stays_fixed(self):
        # ISSUE-14's case: 22:00 PST on 7 March, next 22:00 PDT on the 8th.
        la = ZoneInfo("America/Los_Angeles")
        assert next_fire_after("0 22 * * *", _utc(2026, 3, 8, 6, 0), la) == _utc(2026, 3, 9, 5, 0)

    def test_every_hour_runs_through_the_repeated_hour(self):
        after = _utc(2026, 11, 1, 5, 55)  # 01:55 EDT
        assert next_fire_after("*/5 * * * *", after, NY) == _utc(2026, 11, 1, 6, 0)  # 01:00 EST

    def test_in_the_first_pass_the_next_slot_is_still_the_nearest(self):
        # 01:00 EST is earlier on the wall than 01:55 EDT and an hour later in real time.
        after = _utc(2026, 11, 1, 5, 50)  # 01:50 EDT
        assert next_fire_after("*/5 * * * *", after, NY) == _utc(2026, 11, 1, 5, 55)

    def test_a_fixed_hour_runs_once_in_the_repeated_hour(self):
        after = _utc(2026, 11, 1, 5, 30)  # 01:30 EDT, the job's first pass
        assert next_fire_after("30 1 * * *", after, NY) == _utc(2026, 11, 2, 6, 30)

    def test_the_second_pass_moves_on_from_its_own_slot(self):
        after = _utc(2026, 11, 1, 6, 0)  # 01:00 EST
        assert next_fire_after("*/5 * * * *", after, NY) == _utc(2026, 11, 1, 6, 5)


@pytest.mark.parametrize("cron, days", [
    ("0 9 */5 * 0-6", [6, 11, 16]),
    ("0 9 13 * fri#2", [10, 14]),
    ("0 9 13 * 5", [3, 10, 13, 17]),
])
def test_a_stored_schedule_keeps_the_days_it_was_written_for(cron, days):
    """croniter 7 and 8 read the first two differently, and nobody edited the job."""
    fires, at = [], _utc(2026, 7, 1, 12, 0)
    while len(fires) < len(days):
        at = next_fire_after(cron, at, timezone.utc)
        fires.append(at.day)
    assert fires == days


class TestDayStart:
    def test_a_midnight_slot_belongs_to_tomorrow(self):
        start = day_start(_utc(2026, 7, 1, 15, 0), NY)
        assert next_fire_after("0 0 * * *", start, NY) == _utc(2026, 7, 2, 4, 0)

    def test_where_midnight_is_in_the_gap_a_slot_in_the_gap_still_runs(self):
        # America/Santiago, 2026-09-06: 00:00 jumps to 01:00 (04:00 UTC).
        santiago = ZoneInfo("America/Santiago")
        start = day_start(_utc(2026, 9, 6, 4, 0, 30), santiago)
        assert next_fire_after("30 0 * * *", start, santiago) == _utc(2026, 9, 6, 4, 0)


def _job_config(db_path) -> Config:
    return Config(
        db_path=db_path,
        users={"alice": UserConfig(timezone="America/New_York")},
        scheduler=SchedulerConfig(cron_max_staleness_minutes=60),
    )


def _seed_job(db_path, cron, last_run, name="job"):
    with db.get_db(db_path) as conn:
        db.register_room(conn, "room1", "alice", origin="talk")
        conn.execute(
            """INSERT INTO scheduled_jobs
               (user_id, name, cron_expression, prompt, conversation_token, enabled,
                last_run_at, created_at, timezone)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("alice", name, cron, "Run", "room1", 1, last_run, last_run, "America/New_York"),
        )


@patch("istota.scheduler._sync_cron_files")
@patch("istota.scheduler._now")
def test_a_cron_that_never_fires_costs_only_its_own_job(mock_now, _sync, db_path, caplog):
    # `0 0 31 2 *` passes croniter.is_valid and has no next date.
    _seed_job(db_path, "0 0 31 2 *", "2026-07-01 12:00:00", name="a-never")
    _seed_job(db_path, "* * * * *", "2026-07-01 12:00:00", name="b-every-minute")
    with caplog.at_level(logging.WARNING, "istota.scheduler"):
        created = _jobs_at(db_path, mock_now, _utc(2026, 7, 1, 12, 1, 30))
    assert len(created) == 1
    assert any("a-never" in r.getMessage() for r in caplog.records)


def _jobs_at(db_path, mock_now, instant) -> list[int]:
    _clock(mock_now, instant)
    with db.get_db(db_path) as conn:
        return check_scheduled_jobs(conn, _job_config(db_path))


@patch("istota.scheduler._sync_cron_files")
@patch("istota.scheduler._now")
class TestScheduledJobsSpringForward:
    def test_hourly_job_fires_in_the_first_minute_after_the_jump(self, mock_now, _sync, db_path, caplog):
        _seed_job(db_path, "0 * * * *", "2026-03-08 06:00:00")  # 01:00 EST
        with caplog.at_level(logging.WARNING, "istota.scheduler"):
            assert len(_jobs_at(db_path, mock_now, _utc(2026, 3, 8, 7, 0, 30))) == 1
        assert _stale_warnings(caplog) == []

    def test_two_am_daily_job_runs_once_right_after_the_jump(self, mock_now, _sync, db_path, caplog):
        _seed_job(db_path, "0 2 * * *", "2026-03-07 07:00:00")  # 02:00 EST on the 7th
        with caplog.at_level(logging.WARNING, "istota.scheduler"):
            assert len(_jobs_at(db_path, mock_now, _utc(2026, 3, 8, 7, 0, 30))) == 1
        assert _stale_warnings(caplog) == []

    def test_a_slot_inside_the_gap_runs_at_the_jump(self, mock_now, _sync, db_path):
        _seed_job(db_path, "30 2 * * *", "2026-03-07 07:30:00")
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 3, 8, 7, 0, 30))) == 1

    def test_the_gap_does_not_run_twice(self, mock_now, _sync, db_path):
        # Stamped by the run at the jump (03:00 EDT); 02:30 shares that instant.
        _seed_job(db_path, "*/30 * * * *", "2026-03-08 07:00:00")
        assert _jobs_at(db_path, mock_now, _utc(2026, 3, 8, 7, 20)) == []
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 3, 8, 7, 30, 30))) == 1


@patch("istota.scheduler._sync_cron_files")
@patch("istota.scheduler._now")
class TestScheduledJobsFallBack:
    def test_five_minute_job_keeps_firing_through_fall_back(self, mock_now, _sync, db_path):
        _seed_job(db_path, "*/5 * * * *", "2026-11-01 05:55:00")  # 01:55 EDT
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 0, 30))) == 1

    def test_in_the_second_pass_the_next_slot_is_five_real_minutes_on(self, mock_now, _sync, db_path):
        _seed_job(db_path, "*/5 * * * *", "2026-11-01 06:00:00")  # 01:00 EST
        assert _jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 3)) == []
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 5, 30))) == 1

    def test_hourly_job_runs_in_both_passes(self, mock_now, _sync, db_path):
        _seed_job(db_path, "0 * * * *", "2026-11-01 05:00:00")  # 01:00 EDT
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 0, 30))) == 1

    def test_hourly_job_does_not_refire_inside_the_second_pass(self, mock_now, _sync, db_path):
        _seed_job(db_path, "0 * * * *", "2026-11-01 06:00:00")  # 01:00 EST
        assert _jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 30)) == []

    def test_daily_job_in_the_repeated_hour_runs_at_its_first_pass(self, mock_now, _sync, db_path):
        _seed_job(db_path, "30 1 * * *", "2026-10-31 05:30:00")
        assert len(_jobs_at(db_path, mock_now, _utc(2026, 11, 1, 5, 30, 30))) == 1

    def test_daily_job_in_the_repeated_hour_does_not_run_again(self, mock_now, _sync, db_path):
        _seed_job(db_path, "30 1 * * *", "2026-11-01 05:30:00")  # ran 01:30 EDT
        assert _jobs_at(db_path, mock_now, _utc(2026, 11, 1, 6, 30, 30)) == []


def _briefing_config(db_path, cron) -> Config:
    briefing = BriefingConfig(name="b", cron=cron, conversation_token="room1", components={})
    config = Config(
        db_path=db_path,
        users={"alice": UserConfig(timezone="America/New_York", briefings=[briefing])},
        scheduler=SchedulerConfig(cron_max_staleness_minutes=60),
    )
    with db.get_db(db_path) as conn:
        briefing_row(conn, "alice", "b", cron=cron)
    return config


def _briefings_at(db_path, config, mock_now, instant, last_run) -> list[int]:
    _clock(mock_now, instant)
    with db.get_db(db_path) as conn:
        conn.execute(
            "INSERT INTO briefing_state (user_id, briefing_name, last_run_at) VALUES (?, ?, ?)",
            ("alice", "b", last_run),
        )
    return check_briefings(db_path, config)


@patch("istota.scheduler._now")
class TestBriefings:
    def test_two_am_briefing_runs_on_the_spring_forward_day(self, mock_now, db_path, caplog):
        config = _briefing_config(db_path, "0 2 * * *")
        with caplog.at_level(logging.WARNING, "istota.scheduler"):
            created = _briefings_at(
                db_path, config, mock_now, _utc(2026, 3, 8, 7, 0, 30), "2026-03-07 07:00:00",
            )
        assert len(created) == 1
        assert _stale_warnings(caplog) == []

    def test_hourly_briefing_fires_in_the_first_minute_after_the_jump(self, mock_now, db_path):
        config = _briefing_config(db_path, "0 * * * *")
        created = _briefings_at(
            db_path, config, mock_now, _utc(2026, 3, 8, 7, 0, 30), "2026-03-08 06:00:00",
        )
        assert len(created) == 1

    def test_hourly_briefing_runs_in_both_passes_of_fall_back(self, mock_now, db_path):
        config = _briefing_config(db_path, "0 * * * *")
        created = _briefings_at(
            db_path, config, mock_now, _utc(2026, 11, 1, 6, 0, 30), "2026-11-01 05:00:00",
        )
        assert len(created) == 1


def _block_config(tmp_path, cron) -> Config:
    cfg = Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "mount",
        users={"alice": UserConfig(timezone="UTC")},
        scheduler=SchedulerConfig(cron_max_staleness_minutes=60),
    )
    cfg.briefings.shared_block_timezone = "America/New_York"
    db.init_db(cfg.db_path)
    with db.get_db(cfg.db_path) as conn:
        db.upsert_shared_block_config(
            conn, name="hl", cron=cron, title="", directive="",
            render_mode="synthesis", enabled=True, trusted=False, sources=[],
        )
    return cfg


def _blocks_at(monkeypatch, cfg, instant) -> list[str]:
    monkeypatch.setattr(scheduler, "_now", lambda tz=None: instant.astimezone(tz))
    return scheduler.check_shared_blocks(cfg, run_inline=True)


class TestSharedBlocks:
    @pytest.fixture(autouse=True)
    def _no_generation(self, monkeypatch):
        monkeypatch.setattr(
            "istota.briefings.shared_blocks.run_shared_block",
            lambda b, config, now=None: {"text": "news"},
        )

    def test_two_am_block_runs_on_the_spring_forward_day(self, tmp_path, monkeypatch):
        cfg = _block_config(tmp_path, "0 2 * * *")
        with db.get_db(cfg.db_path) as conn:
            # A stamp from before this change: naive wall-clock time in the block's zone.
            db.set_briefing_shared_block_last_run(conn, "hl", "2026-03-07T02:00:00")
        assert _blocks_at(monkeypatch, cfg, _utc(2026, 3, 8, 7, 0, 30)) == ["hl"]

    def test_five_minute_block_runs_through_fall_back_without_refiring(self, tmp_path, monkeypatch):
        cfg = _block_config(tmp_path, "*/5 * * * *")
        with db.get_db(cfg.db_path) as conn:
            db.set_briefing_shared_block_last_run(conn, "hl", "2026-11-01T01:50:00")
        assert _blocks_at(monkeypatch, cfg, _utc(2026, 11, 1, 5, 55, 10)) == ["hl"]
        assert _blocks_at(monkeypatch, cfg, _utc(2026, 11, 1, 6, 0, 10)) == ["hl"]
        # The stamp just written is 01:00 EST; read as 01:00 EDT it would refire every tick.
        assert _blocks_at(monkeypatch, cfg, _utc(2026, 11, 1, 6, 2)) == []
        assert _blocks_at(monkeypatch, cfg, _utc(2026, 11, 1, 6, 5, 10)) == ["hl"]


def test_a_stale_slot_is_measured_in_real_minutes():
    # 02:00 on the spring-forward day is the 07:00 UTC jump: 30 seconds late, not 60.5 minutes.
    due = slot_instants(datetime(2026, 3, 8, 2, 0), NY)[0]
    assert not scheduler._is_stale_fire("x", due, _utc(2026, 3, 8, 7, 0, 30), 60)
    assert scheduler._is_stale_fire("x", due, due + timedelta(minutes=61), 60)


class TestLastFireAtOrBefore:
    def test_an_ordinary_slot_is_the_latest_one_behind(self):
        assert last_fire_at_or_before("0 7 * * *", _utc(2026, 7, 1, 15, 0), NY) == _utc(2026, 7, 1, 11, 0)

    def test_a_slot_at_the_instant_counts(self):
        assert last_fire_at_or_before("0 7 * * *", _utc(2026, 7, 1, 11, 0), NY) == _utc(2026, 7, 1, 11, 0)

    def test_hourly_in_the_second_pass_is_its_own_instant(self):
        assert last_fire_at_or_before("0 * * * *", _utc(2026, 11, 1, 6, 0, 30), NY) == _utc(2026, 11, 1, 6, 0)

    def test_a_gap_slot_is_the_jump(self):
        assert last_fire_at_or_before("0 2 * * *", _utc(2026, 3, 8, 7, 0, 30), NY) == _utc(2026, 3, 8, 7, 0)

    def test_a_sparse_cron_reaches_back_past_the_slack(self):
        assert last_fire_at_or_before("0 9 1 * *", _utc(2026, 7, 20, 0, 0), NY) == _utc(2026, 7, 1, 13, 0)


class TestGroupBriefings:
    """#1115: group briefings take the same rule, with the occurrence as the run's key."""

    @pytest.fixture
    def group_env(self, tmp_path, monkeypatch):
        from istota.briefings import group_runs, group_delivery

        config = Config(
            db_path=tmp_path / "app.db",
            users={"alice": UserConfig(), "bob": UserConfig()},
            scheduler=SchedulerConfig(cron_max_staleness_minutes=60),
        )
        db.init_db(config.db_path)
        with db.get_db(config.db_path) as conn:
            db.create_group(conn, "team", kind="group", display_name="Team", created_by="alice")
            db.add_group_member(conn, "team", "alice", role="owner", added_by="alice")
            db.add_group_member(conn, "team", "bob", added_by="alice")
        monkeypatch.setattr(group_runs, "advance_runs", lambda conn, config, now: [])
        monkeypatch.setattr(group_delivery, "queue_deliveries", lambda conn, config, now: [])
        monkeypatch.setattr(scheduler, "_group_stale_reported", {})
        return config

    def _define(self, config, cron):
        from tests.test_group_briefing_store import define
        with db.get_db(config.db_path) as conn:
            return define(conn, config, cron=cron, timezone="America/New_York", channel="in_app")

    def _tick(self, monkeypatch, config, instant):
        from istota.briefings import group_store
        original = group_store._timestamp
        monkeypatch.setattr(group_store, "_timestamp", lambda value=None: original(value or instant))
        monkeypatch.setattr(scheduler, "_now", lambda tz=None: instant.astimezone(tz))
        scheduler.check_group_briefings(config)

    def _due(self, config):
        with db.get_db(config.db_path) as conn:
            return [r[0] for r in conn.execute("SELECT due_at FROM group_briefing_runs ORDER BY due_at")]

    def test_hourly_runs_in_both_passes_of_the_repeated_hour(self, group_env, monkeypatch):
        self._define(group_env, "0 * * * *")
        self._tick(monkeypatch, group_env, _utc(2026, 11, 1, 5, 0, 30))  # 01:00 EDT
        self._tick(monkeypatch, group_env, _utc(2026, 11, 1, 6, 0, 30))  # 01:00 EST
        assert self._due(group_env) == ["2026-11-01T05:00:00.000000Z", "2026-11-01T06:00:00.000000Z"]

    def test_a_two_am_daily_briefing_runs_at_the_jump(self, group_env, monkeypatch):
        self._define(group_env, "0 2 * * *")
        self._tick(monkeypatch, group_env, _utc(2026, 3, 8, 7, 0, 30))  # 03:00:30 EDT
        assert self._due(group_env) == ["2026-03-08T07:00:00.000000Z"]

    def test_hourly_runs_once_across_the_gap(self, group_env, monkeypatch):
        self._define(group_env, "0 * * * *")
        self._tick(monkeypatch, group_env, _utc(2026, 3, 8, 7, 0, 30))
        self._tick(monkeypatch, group_env, _utc(2026, 3, 8, 7, 30))
        assert self._due(group_env) == ["2026-03-08T07:00:00.000000Z"]

    def test_a_run_occurrence_is_not_reported_stale_on_later_ticks(self, group_env, monkeypatch, caplog):
        self._define(group_env, "0 7 * * *")
        self._tick(monkeypatch, group_env, _utc(2026, 7, 1, 11, 0, 30))
        with caplog.at_level(logging.WARNING, "istota.scheduler"):
            self._tick(monkeypatch, group_env, _utc(2026, 7, 1, 13, 0))
        assert _stale_warnings(caplog) == []

    def test_a_missed_occurrence_is_reported_once(self, group_env, monkeypatch, caplog):
        self._define(group_env, "0 7 * * *")
        with caplog.at_level(logging.WARNING, "istota.scheduler"):
            self._tick(monkeypatch, group_env, _utc(2026, 7, 1, 13, 0))
            self._tick(monkeypatch, group_env, _utc(2026, 7, 1, 13, 1))
        assert len(_stale_warnings(caplog)) == 1
        assert self._due(group_env) == []


# The user sleep cycle (#1114), America/Los_Angeles: on 8 March 2026 02:00 PST
# jumps to 03:00 PDT at 10:00 UTC; on 1 November 02:00 PDT falls back to 01:00
# PST at 09:00 UTC.
LA = ZoneInfo("America/Los_Angeles")


def _sleep_runs(db_path, cron, start, end, last_run=None):
    """Tick the sleep cycle every five minutes from `start` to `end` and return
    the local wall times it ran at, stamping each run as the cycle does."""
    from istota.config import SleepCycleConfig
    from istota.memory import sleep_cycle

    cfg = Config(
        db_path=db_path,
        users={"alice": UserConfig(timezone="America/Los_Angeles")},
        sleep_cycle=SleepCycleConfig(enabled=True, cron=cron),
    )
    clock = {"now": start}
    runs = []

    def _stamp(conn, instant):
        conn.execute(
            "INSERT INTO sleep_cycle_state (user_id, last_run_at) VALUES ('alice', ?) "
            "ON CONFLICT (user_id) DO UPDATE SET last_run_at = excluded.last_run_at",
            (instant.strftime("%Y-%m-%d %H:%M:%S"),),
        )

    def _process(config, conn, user_id):
        _stamp(conn, clock["now"])
        runs.append(clock["now"].astimezone(LA).strftime("%m-%d %H:%M %Z"))
        return True

    with db.get_db(db_path) as conn:
        if last_run is not None:
            _stamp(conn, last_run)
        with patch.object(sleep_cycle, "_now", lambda: clock["now"]), \
                patch.object(sleep_cycle, "process_user_sleep_cycle", _process):
            while clock["now"] <= end:
                sleep_cycle.check_sleep_cycles(conn, cfg)
                clock["now"] += timedelta(minutes=5)
    return runs


class TestUserSleepCycle:
    def test_a_slot_in_the_shifted_hour_runs_once_after_spring_forward(self, db_path):
        runs = _sleep_runs(
            db_path, "30 1 * * *", _utc(2026, 3, 7, 9, 0), _utc(2026, 3, 10, 12, 0),
            last_run=_utc(2026, 3, 6, 9, 30),
        )
        assert runs == [
            "03-07 01:30 PST", "03-08 01:30 PST", "03-09 01:30 PDT", "03-10 01:30 PDT",
        ]

    def test_the_default_slot_runs_at_the_jump_on_the_spring_forward_day(self, db_path):
        runs = _sleep_runs(
            db_path, "0 2 * * *", _utc(2026, 3, 7, 9, 0), _utc(2026, 3, 10, 12, 0),
            last_run=_utc(2026, 3, 6, 10, 0),
        )
        assert runs == [
            "03-07 02:00 PST", "03-08 03:00 PDT", "03-09 02:00 PDT", "03-10 02:00 PDT",
        ]

    def test_a_slot_in_the_repeated_hour_runs_once_on_time_through_fall_back(self, db_path):
        runs = _sleep_runs(
            db_path, "30 1 * * *", _utc(2026, 10, 31, 8, 0), _utc(2026, 11, 3, 12, 0),
            last_run=_utc(2026, 10, 30, 8, 30),
        )
        assert runs == [
            "10-31 01:30 PDT", "11-01 01:30 PDT", "11-02 01:30 PST", "11-03 01:30 PST",
        ]

    def test_the_default_slot_runs_on_time_through_fall_back(self, db_path):
        runs = _sleep_runs(
            db_path, "0 2 * * *", _utc(2026, 10, 31, 8, 0), _utc(2026, 11, 3, 12, 0),
            last_run=_utc(2026, 10, 30, 9, 0),
        )
        assert runs == [
            "10-31 02:00 PDT", "11-01 02:00 PST", "11-02 02:00 PST", "11-03 02:00 PST",
        ]

    def test_a_user_who_never_ran_starts_on_the_fall_back_day(self, db_path):
        # 00:00 PDT on 1 November, nothing recorded for alice yet.
        runs = _sleep_runs(
            db_path, "0 2 * * *", _utc(2026, 11, 1, 7, 0), _utc(2026, 11, 2, 12, 0),
        )
        assert runs == ["11-01 02:00 PST", "11-02 02:00 PST"]

    def test_a_user_who_never_ran_starts_on_the_spring_forward_day(self, db_path):
        # 00:00 PST on 8 March; 02:00 does not exist that day and runs at the jump.
        runs = _sleep_runs(
            db_path, "0 2 * * *", _utc(2026, 3, 8, 8, 0), _utc(2026, 3, 9, 12, 0),
        )
        assert runs == ["03-08 03:00 PDT", "03-09 02:00 PDT"]
