"""A removed user's scheduled jobs go with them and never fire again (#1016).

`istota user remove` deleted the profile and left every `scheduled_jobs` row,
and `check_scheduled_jobs` reads the table rather than `config.users`. The
running process also kept the removed user in `config.users` until restart, so
the CRON.md and module syncs would have re-created what the removal deleted.
"""

from datetime import datetime, timedelta, timezone

import pytest

from istota import db, user_profiles
from istota.config import (
    Config,
    SchedulerConfig,
    UserConfig,
    _apply_user_profiles,
    refresh_user_profiles_if_changed,
)
from istota.storage import get_user_cron_path

CRON_DOC = '```toml\n[[jobs]]\nname = "daily"\ncron = "0 9 * * *"\nprompt = "summarize"\n```\n'


@pytest.fixture
def cfg(tmp_path):
    mount = tmp_path / "mount"
    for user in ("alice", "bob"):
        (mount / "Users" / user).mkdir(parents=True)
    db_path = tmp_path / "t.db"
    db.init_db(db_path)
    config = Config(
        db_path=db_path, workspace_path=mount, temp_dir=tmp_path / "temp",
        users={"alice": UserConfig(timezone="UTC")},
        scheduler=SchedulerConfig(cron_max_staleness_minutes=0),
    )
    # bob exists only as a profile row, as every user on the stack does.
    user_profiles.ensure_profile(db_path, "bob")
    _apply_user_profiles(config)
    for user in ("alice", "bob"):
        path = mount / get_user_cron_path(user, "istota").lstrip("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(CRON_DOC)
    return config


def _sync_everything(config):
    from istota.scheduler import _sync_all_module_jobs, _sync_cron_files

    with db.get_db(config.db_path) as conn:
        _sync_cron_files(conn, config)
        _sync_all_module_jobs(conn, config)
        conn.commit()


def _job_names(config, user_id):
    with db.get_db(config.db_path) as conn:
        return sorted(
            row["name"] for row in conn.execute(
                "SELECT name FROM scheduled_jobs WHERE user_id = ?", (user_id,),
            )
        )


def _make_due(config, user_id):
    past = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
    with db.get_db(config.db_path) as conn:
        conn.execute(
            "UPDATE scheduled_jobs SET last_run_at = ?, created_at = ? "
            "WHERE user_id = ? AND name = 'daily'",
            (past, past, user_id),
        )
        conn.commit()


def _queued_users(config):
    from istota.scheduler import check_scheduled_jobs

    with db.get_db(config.db_path) as conn:
        task_ids = check_scheduled_jobs(conn, config)
        conn.commit()
        return sorted(db.get_task(conn, tid).user_id for tid in task_ids)


class TestRemovalDeletesTheJobs:
    def test_delete_profile_takes_the_users_jobs_and_no_one_elses(self, cfg):
        _sync_everything(cfg)
        assert "daily" in _job_names(cfg, "bob")
        assert any(n.startswith("_module.") for n in _job_names(cfg, "bob"))

        user_profiles.delete_profile(cfg.db_path, "bob")

        assert _job_names(cfg, "bob") == []
        assert "daily" in _job_names(cfg, "alice")


class TestTheRunningProcessDoesNotBringThemBack:
    def test_the_syncs_do_not_reseed_a_removed_user(self, cfg):
        _sync_everything(cfg)
        user_profiles.delete_profile(cfg.db_path, "bob")
        refresh_user_profiles_if_changed(cfg)
        # His CRON.md is still on disk.

        _sync_everything(cfg)

        assert _job_names(cfg, "bob") == []
        assert "daily" in _job_names(cfg, "alice")

    def test_a_leftover_row_of_a_removed_user_does_not_fire(self, cfg):
        _sync_everything(cfg)
        user_profiles.delete_profile(cfg.db_path, "bob")
        refresh_user_profiles_if_changed(cfg)
        # A row a release before this fix left behind.
        with db.get_db(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
                "VALUES ('bob', 'daily', '0 9 * * *', 'summarize')",
            )
            conn.commit()
        _make_due(cfg, "bob")
        _make_due(cfg, "alice")

        assert _queued_users(cfg) == ["alice"]

    def test_a_row_whose_owner_is_not_configured_at_all_does_not_fire(self, cfg):
        # After a restart the removed user is not in `config.users` either.
        with db.get_db(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
                "VALUES ('carol', 'daily', '0 9 * * *', 'summarize')",
            )
            conn.commit()
        _sync_everything(cfg)
        _make_due(cfg, "carol")
        _make_due(cfg, "alice")

        assert _queued_users(cfg) == ["alice"]

    def test_a_skipped_row_keeps_its_slot(self, cfg):
        # Not configured may be a registry that failed to load; the row's
        # schedule is left as it was so nothing is lost if the user returns.
        with db.get_db(cfg.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt) "
                "VALUES ('carol', 'daily', '0 9 * * *', 'summarize')",
            )
            conn.commit()
        _make_due(cfg, "carol")
        with db.get_db(cfg.db_path) as conn:
            before = conn.execute(
                "SELECT last_run_at FROM scheduled_jobs WHERE user_id = 'carol'",
            ).fetchone()[0]

        _queued_users(cfg)

        with db.get_db(cfg.db_path) as conn:
            after = conn.execute(
                "SELECT last_run_at FROM scheduled_jobs WHERE user_id = 'carol'",
            ).fetchone()[0]
        assert after == before


class TestARestartDoesNotBringThemBack:
    """The briefing and resource overlays add a user for any row of theirs, and
    run after the profile overlay, so rows left behind re-created the user at
    the next load (review finding on #1016)."""

    def test_a_removed_user_with_a_briefing_and_a_resource_stays_gone(self, cfg):
        from istota.config import _apply_user_briefings, _apply_user_resources
        from istota.user_briefings import ensure_briefing

        ensure_briefing(cfg.db_path, user_id="bob", name="morning", cron="0 7 * * *")
        with db.get_db(cfg.db_path) as conn:
            db.add_user_resource(conn, "bob", "folder", "/Users/bob/notes")
            conn.commit()
        _sync_everything(cfg)
        user_profiles.delete_profile(cfg.db_path, "bob")

        # A fresh process: the TOML users, then the overlays in load order.
        restarted = Config(
            db_path=cfg.db_path, workspace_path=cfg.workspace_path,
            temp_dir=cfg.temp_dir, users={"alice": UserConfig(timezone="UTC")},
        )
        _apply_user_profiles(restarted)
        _apply_user_resources(restarted)
        _apply_user_briefings(restarted)
        assert "bob" not in restarted.users

        _sync_everything(restarted)
        assert _job_names(restarted, "bob") == []


class TestTheRefreshForgetsARemovedUser:
    def test_a_deleted_profile_leaves_the_snapshot(self, cfg):
        user_profiles.delete_profile(cfg.db_path, "bob")
        assert refresh_user_profiles_if_changed(cfg)
        assert "bob" not in cfg.users
        assert "alice" in cfg.users

    def test_a_user_configured_in_toml_stays(self, cfg):
        user_profiles.ensure_profile(cfg.db_path, "alice")
        refresh_user_profiles_if_changed(cfg)
        user_profiles.delete_profile(cfg.db_path, "alice")
        refresh_user_profiles_if_changed(cfg)
        assert "alice" in cfg.users

    def test_a_recreated_profile_comes_back(self, cfg):
        user_profiles.delete_profile(cfg.db_path, "bob")
        refresh_user_profiles_if_changed(cfg)
        user_profiles.ensure_profile(cfg.db_path, "bob")
        refresh_user_profiles_if_changed(cfg)
        assert "bob" in cfg.users


def test_a_group_email_to_a_removed_member_is_refused_not_raised(cfg):
    from istota.briefings.group_delivery import _destination
    from istota.groups.policy import GroupError

    user_profiles.delete_profile(cfg.db_path, "bob")
    refresh_user_profiles_if_changed(cfg)
    with pytest.raises(GroupError) as refused:
        _destination(cfg, {"user_id": "bob", "channel": "email"})
    assert refused.value.code == "missing_email"
