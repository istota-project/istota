"""The location module's Garmin track import job (ISSUE-1012).

Seeded like the health module's Garmin sync: only for a user with the location
module on and Garmin tokens stored, run in the daemon by the scheduler, gone
once the tokens are.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.health import garmin as gm
from istota.location import garmin_import as gi
from istota.location.jobs import GARMIN_TRACK_IMPORT_JOB, MODULE_PREFIX, jobs_for_user


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key-test-key-test-key-test-key-test-key")


@pytest.fixture
def fdb(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


def _config(tmp_path, fdb, *, disabled=()):
    return Config(
        db_path=fdb,
        temp_dir=tmp_path / "tmp",
        workspace_path=tmp_path / "ws",
        users={"alice": UserConfig(disabled_modules=list(disabled))},
    )


def _conn(fdb):
    conn = sqlite3.connect(fdb)
    conn.row_factory = sqlite3.Row
    return conn


def _connect(fdb):
    gm.store_tokens(fdb, "alice", {"oauth1_token": "abc"}, email="user@example.com")


def _job_names(conn):
    return [
        r["name"] for r in conn.execute(
            "SELECT name FROM scheduled_jobs WHERE user_id = 'alice' ORDER BY name"
        )
    ]


class TestJobsForUser:
    def test_no_tokens_no_jobs(self, fdb):
        assert jobs_for_user(fdb, "alice") == []

    def test_one_nightly_import_when_garmin_is_connected(self, fdb):
        _connect(fdb)
        jobs = jobs_for_user(fdb, "alice")
        assert len(jobs) == 1
        job = jobs[0]
        assert job["name"] == f"{MODULE_PREFIX}garmin_track_import"
        assert job["skill"] == "location"
        assert json.loads(job["skill_args"]) == ["import-garmin-tracks", "--days-back", "7"]
        assert job["cron"] == GARMIN_TRACK_IMPORT_JOB.cron

    def test_the_probe_records_no_access(self, fdb):
        """The module sync probes every user inside an open transaction, where a
        `last_accessed_at` write waits out its busy timeout each time."""
        _connect(fdb)
        conn = _conn(fdb)
        conn.execute("UPDATE secrets SET last_accessed_at = NULL")
        conn.commit()
        assert jobs_for_user(fdb, "alice")
        touched = conn.execute(
            "SELECT COUNT(*) FROM secrets WHERE last_accessed_at IS NOT NULL"
        ).fetchone()[0]
        assert touched == 0

    def test_no_framework_db_no_jobs(self):
        assert jobs_for_user(None, "alice") == []

    def test_prefix_is_the_location_modules(self):
        assert MODULE_PREFIX == "_module.location."
        assert GARMIN_TRACK_IMPORT_JOB.name.startswith(MODULE_PREFIX)


class TestTheModuleSync:
    def test_seeded_when_location_is_on_and_garmin_connected(self, tmp_path, fdb):
        from istota.scheduler import _sync_all_module_jobs

        _connect(fdb)
        conn = _conn(fdb)
        _sync_all_module_jobs(conn, _config(tmp_path, fdb))
        assert f"{MODULE_PREFIX}garmin_track_import" in _job_names(conn)

    def test_not_seeded_with_the_location_module_off(self, tmp_path, fdb):
        from istota.scheduler import _sync_all_module_jobs

        _connect(fdb)
        conn = _conn(fdb)
        _sync_all_module_jobs(conn, _config(tmp_path, fdb, disabled=["location"]))
        assert f"{MODULE_PREFIX}garmin_track_import" not in _job_names(conn)

    def test_removed_when_garmin_is_disconnected(self, tmp_path, fdb):
        from istota.scheduler import _sync_all_module_jobs

        _connect(fdb)
        conn = _conn(fdb)
        config = _config(tmp_path, fdb)
        _sync_all_module_jobs(conn, config)
        gm.clear_tokens(fdb, "alice")
        _sync_all_module_jobs(conn, config)
        assert f"{MODULE_PREFIX}garmin_track_import" not in _job_names(conn)

    def test_a_switched_off_module_spends_the_slot(self, tmp_path, fdb):
        from istota.scheduler import _module_job_switched_off

        job = db.ScheduledJob(
            id=1, user_id="alice", name=GARMIN_TRACK_IMPORT_JOB.name,
            cron_expression=GARMIN_TRACK_IMPORT_JOB.cron, prompt="",
            conversation_token=None, output_target=None, enabled=True,
            last_run_at=None, created_at=None,
        )
        conn = _conn(fdb)
        assert _module_job_switched_off(conn, _config(tmp_path, fdb, disabled=["location"]), job)
        assert not _module_job_switched_off(conn, _config(tmp_path, fdb), job)


def _task(*, attempt_count=0, max_attempts=3, args=("import-garmin-tracks", "--days-back", "7")):
    return db.Task(
        id=11, status="running", source_type="scheduled", user_id="alice",
        prompt="", skill="location", skill_args=json.dumps(list(args)),
        attempt_count=attempt_count, max_attempts=max_attempts,
    )


@pytest.fixture
def sent(monkeypatch):
    import istota.notifications.delivery as notif

    out = []
    monkeypatch.setattr(
        notif, "send_notification",
        lambda cfg, uid, msg, **k: out.append((uid, msg, k.get("purpose"))) or True,
    )
    return out


class TestTheImportRunsInTheDaemon:
    def test_success_is_quiet_and_reports_the_counts(self, tmp_path, fdb, monkeypatch, sent):
        from istota.scheduler import _run_garmin_track_import_inprocess

        seen = {}

        def fake_import(user_id, *, framework_db_path, config, options):
            seen.update(user_id=user_id, days_back=options.days_back, dry_run=options.dry_run)
            return gi.ImportResult(False, 12, 2, [])

        _connect(fdb)
        monkeypatch.setattr(gi, "import_tracks", fake_import)
        ok, text = _run_garmin_track_import_inprocess(
            _task(), _config(tmp_path, fdb), ["import-garmin-tracks", "--days-back", "7"],
        )
        assert ok
        assert seen == {"user_id": "alice", "days_back": 7, "dry_run": False}
        assert json.loads(text)["inserted"] == 12
        assert sent == []

    def test_dead_tokens_ask_for_a_reconnect_and_end_the_job(
        self, tmp_path, fdb, monkeypatch, sent,
    ):
        """The job exists only while tokens do, so an auth failure is the last
        run that will notice: it marks the token dead, which raises the
        reconnect row and lets the next sync remove the job."""
        from istota.notifications.resolvers import connected_service
        from istota.scheduler import _run_garmin_track_import_inprocess, _sync_all_module_jobs

        raised = []
        monkeypatch.setattr(
            connected_service, "raise_for_service",
            lambda cfg, uid, service, **k: raised.append((uid, service)),
        )
        _connect(fdb)
        config = _config(tmp_path, fdb)
        conn = _conn(fdb)
        _sync_all_module_jobs(conn, config)

        def dead(*a, **k):
            raise gm.GarminAuthError("token rejected")

        monkeypatch.setattr(gi, "import_tracks", dead)
        ok, text = _run_garmin_track_import_inprocess(
            _task(), config, ["import-garmin-tracks", "--days-back", "7"],
        )
        assert not ok
        assert raised == [("alice", gm.SECRET_SERVICE)]
        assert gm.load_tokens(fdb, "alice") is None
        _sync_all_module_jobs(conn, config)
        assert f"{MODULE_PREFIX}garmin_track_import" not in _job_names(conn)

    def test_a_disconnect_during_the_import_is_a_quiet_skip(
        self, tmp_path, fdb, monkeypatch, sent,
    ):
        """ISSUE-1210: the tokens went because the user disconnected, not
        because Garmin refused them, so nothing asks for a reconnect."""
        from istota.notifications.resolvers import connected_service
        from istota.scheduler import _run_garmin_track_import_inprocess

        raised = []
        monkeypatch.setattr(
            connected_service, "raise_for_service",
            lambda cfg, uid, service, **k: raised.append((uid, service)),
        )
        _connect(fdb)

        def disconnected(*a, **k):
            raise gm.GarminDisconnected("disconnected mid-sync")

        monkeypatch.setattr(gi, "import_tracks", disconnected)
        ok, text = _run_garmin_track_import_inprocess(
            _task(), _config(tmp_path, fdb), ["import-garmin-tracks"],
        )
        assert ok
        assert json.loads(text) == {"status": "skipped", "reason": "not_connected"}
        assert raised == []
        assert gm.get_status(fdb, "alice")["error"] is None
        assert sent == []

    def test_a_rate_limit_waits_for_the_next_night(self, tmp_path, fdb, monkeypatch, sent):
        """A retry at 1, 4 and 16 minutes is the wrong answer to a rate limit."""
        from istota.scheduler import _run_garmin_track_import_inprocess

        def slow(*a, **k):
            raise gm.GarminRateLimited("slow down")

        _connect(fdb)
        monkeypatch.setattr(gi, "import_tracks", slow)
        ok, text = _run_garmin_track_import_inprocess(
            _task(), _config(tmp_path, fdb), ["import-garmin-tracks"],
        )
        assert ok
        assert json.loads(text)["status"] == "rate_limited"
        assert sent == []

    def test_a_failure_alerts_once_on_the_last_attempt(self, tmp_path, fdb, monkeypatch, sent):
        from istota.scheduler import _run_garmin_track_import_inprocess

        def broken(*a, **k):
            raise RuntimeError("garmin answered nonsense")

        _connect(fdb)
        monkeypatch.setattr(gi, "import_tracks", broken)
        config = _config(tmp_path, fdb)
        args = ["import-garmin-tracks"]

        ok, _ = _run_garmin_track_import_inprocess(_task(attempt_count=0), config, args)
        assert not ok
        assert sent == []

        ok, _ = _run_garmin_track_import_inprocess(_task(attempt_count=2), config, args)
        assert not ok
        assert len(sent) == 1
        uid, msg, purpose = sent[0]
        assert uid == "alice" and purpose == "alert"
        assert "Garmin track import failed" in msg

    def test_the_alert_comes_exactly_when_the_retry_ladder_gives_up(
        self, tmp_path, fdb, monkeypatch, sent,
    ):
        from istota.scheduler import _run_garmin_track_import_inprocess, decide_retry

        def broken(*a, **k):
            raise RuntimeError("garmin answered nonsense")

        _connect(fdb)
        monkeypatch.setattr(gi, "import_tracks", broken)
        config = _config(tmp_path, fdb)
        flags = dict(
            is_cancelled=False, is_policy=False, is_oom=False,
            is_requeued=False, is_permanent=False, is_sigpipe=False,
        )
        for max_attempts in (1, 3, 5):
            for attempt in range(max_attempts):
                task = _task(attempt_count=attempt, max_attempts=max_attempts)
                sent.clear()
                _run_garmin_track_import_inprocess(task, config, ["import-garmin-tracks"])
                gives_up = not decide_retry(task, "", **flags).will_retry
                assert bool(sent) == gives_up, (max_attempts, attempt)

    def test_a_dry_run_writes_nothing(self, tmp_path, fdb, monkeypatch, sent):
        """A CRON.md `skill:` row naming the verb reaches this runner too, so a
        `--dry-run` there must stay a dry run."""
        from istota.scheduler import _run_garmin_track_import_inprocess

        seen = {}

        def fake_import(user_id, *, framework_db_path, config, options):
            seen["dry_run"] = options.dry_run
            return gi.ImportResult(True, 0, 1, [])

        _connect(fdb)
        monkeypatch.setattr(gi, "import_tracks", fake_import)
        ok, _ = _run_garmin_track_import_inprocess(
            _task(), _config(tmp_path, fdb), ["import-garmin-tracks", "--dry-run"],
        )
        assert ok and seen == {"dry_run": True}

    def test_a_retry_after_dead_tokens_does_nothing(self, tmp_path, fdb, monkeypatch, sent):
        """The first attempt wiped the tokens; the retries must not mark them
        dead and raise the reconnect row again."""
        from istota.notifications.resolvers import connected_service
        from istota.scheduler import _run_garmin_track_import_inprocess

        raised = []
        monkeypatch.setattr(
            connected_service, "raise_for_service",
            lambda *a, **k: raised.append(a),
        )
        monkeypatch.setattr(
            gi, "import_tracks",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")),
        )
        ok, text = _run_garmin_track_import_inprocess(
            _task(attempt_count=1), _config(tmp_path, fdb), ["import-garmin-tracks"],
        )
        assert ok
        assert json.loads(text) == {"status": "skipped", "reason": "not_connected"}
        assert raised == [] and sent == []

    def test_the_skill_task_routes_here(self, tmp_path, fdb, monkeypatch):
        """Through `_execute_skill_task`, so the CLI's subprocess path (which
        has no master key) is never reached for this job."""
        from istota import scheduler

        calls = []
        monkeypatch.setattr(
            scheduler, "_run_garmin_track_import_inprocess",
            lambda task, config, args: calls.append(args) or (True, "{}"),
        )
        ok, _ = scheduler._execute_skill_task(_task(), _config(tmp_path, fdb))
        assert ok
        assert calls == [["import-garmin-tracks", "--days-back", "7"]]
