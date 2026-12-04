"""Two CRON.md jobs with one name, and a sync that fails part-way (#1019).

`scheduled_jobs` is unique on (user, name) and nothing refused a repeated name,
so the sync's second INSERT raised. The handler logged it without a rollback,
and the gate's `get_db` committed the half it had written. Later passes found
the row and let the last entry overwrite the first, which never ran.
"""

import sqlite3

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.cron_loader import cron_document_errors, parse_cron_document
from istota.storage import get_user_cron_path

DUPLICATES = '''```toml
[[jobs]]
name = "digest"
cron = "0 8 * * *"
prompt = "morning"

[[jobs]]
name = "digest"
cron = "0 18 * * *"
prompt = "evening"

[[jobs]]
name = "other"
cron = "0 9 * * *"
prompt = "x"
```
'''

TWO_JOBS = '''```toml
[[jobs]]
name = "first"
cron = "0 8 * * *"
prompt = "a"

[[jobs]]
name = "second"
cron = "0 9 * * *"
prompt = "b"
```
'''


@pytest.fixture
def cfg(tmp_path):
    mount = tmp_path / "mount"
    (mount / "Users" / "alice").mkdir(parents=True)
    db_path = tmp_path / "t.db"
    db.init_db(db_path)
    return Config(
        db_path=db_path, workspace_path=mount, temp_dir=tmp_path / "temp",
        users={"alice": UserConfig(timezone="UTC")},
    )


def _write(cfg, text):
    path = cfg.workspace_path / get_user_cron_path("alice", "istota").lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _rows(cfg):
    with db.get_db(cfg.db_path) as conn:
        return sorted(
            (row["name"], row["cron_expression"]) for row in conn.execute(
                "SELECT name, cron_expression FROM scheduled_jobs WHERE user_id = 'alice'",
            )
        )


class TestTheParserRefusesARepeatedName:
    def test_the_first_entry_is_kept(self, cfg):
        doc = parse_cron_document(DUPLICATES, cfg, "alice")
        assert [(j.name, j.cron) for j in doc.jobs] == [
            ("digest", "0 8 * * *"), ("other", "0 9 * * *"),
        ]

    def test_the_check_names_the_repeat(self, cfg):
        errors = cron_document_errors(DUPLICATES, cfg, "alice")
        assert any("digest" in e and "name" in e for e in errors), errors

    def test_a_file_of_one_name_twice_is_not_read_as_no_jobs(self, cfg):
        doc = parse_cron_document(
            DUPLICATES.split("[[jobs]]\nname = \"other\"")[0] + "```\n", cfg, "alice",
        )
        assert [j.name for j in doc.jobs] == ["digest"]
        assert not doc.states_no_jobs


BROKEN_FIRST_COPY = '''```toml
[[jobs]]
name = "digest"
cron = "0 25 * * *"
prompt = "old, broken"

[[jobs]]
name = "digest"
cron = "0 8 * * *"
prompt = "fixed copy"

[[jobs]]
name = "other"
cron = "0 9 * * *"
prompt = "x"
```
'''


class TestABrokenFirstCopy:
    """Review finding: a check before validation let a broken first copy claim
    the name, and the orphan sweep then deleted the job the fixed copy keeps."""

    def test_the_fixed_copy_is_the_job(self, cfg):
        doc = parse_cron_document(BROKEN_FIRST_COPY, cfg, "alice")
        assert [(j.name, j.cron) for j in doc.jobs] == [
            ("digest", "0 8 * * *"), ("other", "0 9 * * *"),
        ]
        assert not any("already has this name" in e for e in doc.errors)

    def test_the_row_survives_the_sync(self, cfg):
        from istota.scheduler import _sync_cron_files

        _write(cfg, BROKEN_FIRST_COPY)
        with db.get_db(cfg.db_path) as conn:
            _sync_cron_files(conn, cfg)

        assert _rows(cfg) == [("digest", "0 8 * * *"), ("other", "0 9 * * *")]


class TestTheSyncThroughTheScheduler:
    def test_one_row_per_name_and_the_rest_of_the_file_synced(self, cfg):
        from istota.scheduler import _sync_cron_files

        _write(cfg, DUPLICATES)
        with db.get_db(cfg.db_path) as conn:
            _sync_cron_files(conn, cfg)

        assert _rows(cfg) == [("digest", "0 8 * * *"), ("other", "0 9 * * *")]


class TestAFailedSyncCommitsNothing:
    def test_a_cron_sync_that_raises_part_way_is_rolled_back(self, cfg, monkeypatch):
        from istota import cron_loader
        from istota.scheduler import _sync_cron_files

        _write(cfg, TWO_JOBS)
        real = cron_loader._sync_job_approvals
        calls = []

        def fail_on_second(conn, user_id, fj, *args, **kwargs):
            calls.append(fj.name)
            if fj.name == "second":
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, user_id, fj, *args, **kwargs)

        monkeypatch.setattr(cron_loader, "_sync_job_approvals", fail_on_second)
        # The gate's own connection, which commits on exit.
        with db.get_db(cfg.db_path) as conn:
            _sync_cron_files(conn, cfg)

        assert calls == ["first", "second"]
        assert _rows(cfg) == []

    def test_a_module_sync_that_raises_keeps_the_users_before_it(self, cfg, monkeypatch):
        from istota.scheduler import _sync_all_module_jobs

        cfg.users = {"alice": UserConfig(), "bob": UserConfig()}
        real = db.create_task

        # Fails after bob's rows are inserted, in the feeds first-seed poll.
        def fail_for_bob(conn, *args, **kwargs):
            if kwargs.get("user_id") == "bob":
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, *args, **kwargs)

        monkeypatch.setattr(db, "create_task", fail_for_bob)
        with db.get_db(cfg.db_path) as conn:
            _sync_all_module_jobs(conn, cfg)
            assert not conn.in_transaction

        with db.get_db(cfg.db_path) as conn:
            owners = {
                row[0] for row in conn.execute(
                    "SELECT user_id FROM scheduled_jobs WHERE name LIKE '_module.feeds.%'",
                )
            }
            queued = {row[0] for row in conn.execute("SELECT user_id FROM tasks")}
        assert owners == {"alice"}
        assert queued == {"alice"}
