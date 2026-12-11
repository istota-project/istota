"""ISSUE-1144: the framework database's creation id, and the backup guard and
restore that read it.

A recreated framework database is written to before its first backup (the
entrypoint's first admin profile, the scheduler's startup refresh), so a row
count cannot tell it from the real one. The id `init_db` stamps once can.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

from istota import db, user_profiles
from istota.maintenance import db_backup, db_relocate, db_restore
from tests.support import snapshots
from istota.config import (
    Config,
    EmailConfig,
    NextcloudConfig,
    SchedulerConfig,
    TalkConfig,
    UserConfig,
)

SCHEMA = Path(db.__file__).resolve().parent.parent.parent / "schema.sql"
REL = "framework/istota.db"


def _config(tmp_path: Path) -> Config:
    mount = tmp_path / "mount"
    mount.mkdir(exist_ok=True)
    return Config(
        db_path=tmp_path / "istota.db",
        nextcloud=NextcloudConfig(),
        talk=TalkConfig(),
        email=EmailConfig(),
        scheduler=SchedulerConfig(db_backup_dir=str(tmp_path / "backups")),
        workspace_path=mount,
        module_data_dir=tmp_path / "local",
        users={"alice": UserConfig()},
    )


def _creation_id(path: Path) -> str | None:
    conn = sqlite3.connect(path)
    try:
        return db.read_creation_id(conn)
    finally:
        conn.close()


def _with_tasks(cfg: Config, n: int = 5) -> None:
    with db.get_db(cfg.db_path) as conn:
        for i in range(n):
            db.create_task(conn, prompt=f"t{i}", user_id="alice")


def _recreate(cfg: Config) -> None:
    """The volume is lost; the entrypoint runs init and writes the first
    admin's profile before the scheduler's first backup."""
    for p in cfg.db_path.parent.glob("istota.db*"):
        p.unlink()
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")


def _drop_creation_id(path: Path) -> None:
    """Stand in for a database from before the creation id."""
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE db_creation")
    conn.commit()
    conn.close()


def _framework(results: list[dict]) -> dict:
    return next(r for r in results if r["label"] == "framework")


def _manifest(tmp_path: Path, day: str) -> dict:
    return json.loads((tmp_path / "backups" / day / "manifest.json").read_text())


class TestStamp:
    def test_init_stamps_one_id_and_keeps_it(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        first = _creation_id(path)
        db.init_db(path)
        assert first and re.fullmatch(r"[0-9a-f]{32}", first)
        assert _creation_id(path) == first

    def test_an_existing_database_without_one_is_stamped_once(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        _drop_creation_id(path)
        assert _creation_id(path) is None
        db.init_db(path)
        stamped = _creation_id(path)
        db.init_db(path)
        assert stamped is not None
        assert _creation_id(path) == stamped

    def test_two_databases_get_different_ids(self, tmp_path):
        db.init_db(tmp_path / "a.db")
        db.init_db(tmp_path / "b.db")
        assert _creation_id(tmp_path / "a.db") != _creation_id(tmp_path / "b.db")

    def test_the_stamp_is_not_counted_as_data(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        assert db_relocate._data_row_count(path) == 0

    def test_schema_sql_carries_the_same_ddl(self):
        squash = lambda s: re.sub(r"--[^\n]*", "", s)  # noqa: E731
        normal = lambda s: " ".join(squash(s).split()).rstrip(";")  # noqa: E731
        flat = " ".join(squash(SCHEMA.read_text()).split())
        for statement in db.CREATION_ID_DDL:
            assert normal(statement) in flat, statement.split("(")[0]


class TestBackupGuard:
    def test_a_recreated_database_with_rows_is_quarantined(self, tmp_path):
        # The open half of the issue: the new DB holds a profile row, so the
        # row guard passes it; the creation id does not.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        real = _creation_id(cfg.db_path)

        _recreate(cfg)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "suspect", res
        assert res["prior_creation_id"] == real
        assert res["creation_id"] == _creation_id(cfg.db_path)
        assert (tmp_path / "backups" / "2026-07-11" / f"{REL}.gz.suspect").exists()
        assert not (tmp_path / "backups" / "2026-07-11" / "manifest.json").exists()

        # And every day after, until someone restores or accepts it.
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-12"))
        assert res["status"] == "suspect", res

    def test_a_same_day_recreation_keeps_this_mornings_good_copy(self, tmp_path):
        # The lost volume took the last-run clock with it, so the recreated DB
        # is backed up the same day as the real one's good copy.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        _with_tasks(cfg, 3)
        db_backup.backup_databases(cfg, today="2026-07-11")
        real = _creation_id(cfg.db_path)

        _recreate(cfg)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "suspect", res
        today = tmp_path / "backups" / "2026-07-11"
        kept = db_backup.snapshot_file(today, REL)
        assert kept is not None and _creation_id(snapshots.read_copy(kept, tmp_path / "kept.db")) == real
        assert _manifest(tmp_path, "2026-07-11")["ids"][REL] == real

        res = _framework(db_backup.backup_databases(cfg, today="2026-07-12"))
        assert res["status"] == "suspect", res

    def test_a_same_day_recreation_on_the_first_day_of_ids_is_caught(self, tmp_path):
        # The older dir is from before ids; this morning's copy carries one.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        _drop_creation_id(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-11")

        _recreate(cfg)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "suspect", res

    def test_a_prior_dir_with_no_manifest_is_read_for_its_id(self, tmp_path):
        # A manifest write that failed must not let a recreated DB through.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        (tmp_path / "backups" / "2026-07-10" / "manifest.json").unlink()

        _recreate(cfg)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "suspect", res

    def test_a_format_1_manifest_is_not_a_reason_to_read_the_snapshot(self, tmp_path, monkeypatch):
        # Every dir from before ids has one; reading the framework snapshot
        # there would download it once per upgrade for an id it cannot hold.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        path = tmp_path / "backups" / "2026-07-10" / "manifest.json"
        data = json.loads(path.read_text())
        data["format"] = 1
        del data["ids"]
        path.write_text(json.dumps(data))
        copied = []
        real_copy = db_backup.plain_copy
        monkeypatch.setattr(
            db_backup, "plain_copy",
            lambda snapshot, *a, **kw: copied.append(snapshot) or real_copy(snapshot, *a, **kw),
        )
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "ok", res
        assert copied == []

    def test_the_manifest_records_the_id(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        assert _manifest(tmp_path, "2026-07-10")["ids"] == {REL: _creation_id(cfg.db_path)}

    def test_the_same_database_is_good(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        _with_tasks(cfg, 1)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "ok", res

    def test_the_first_snapshot_after_the_upgrade_is_not_quarantined(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        _drop_creation_id(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        assert "ids" not in _manifest(tmp_path, "2026-07-10") or \
            REL not in _manifest(tmp_path, "2026-07-10")["ids"]

        db.init_db(cfg.db_path)  # the upgrade
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "ok", res
        assert _manifest(tmp_path, "2026-07-11")["ids"][REL] == _creation_id(cfg.db_path)

    def test_a_manifest_from_before_the_id_does_not_compare(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        path = tmp_path / "backups" / "2026-07-10" / "manifest.json"
        data = json.loads(path.read_text())
        del data["ids"]
        path.write_text(json.dumps(data))

        db.init_db(cfg.db_path)
        res = _framework(db_backup.backup_databases(cfg, today="2026-07-11"))
        assert res["status"] == "ok", res


class TestRestoreRecordsTheChange:
    def test_restoring_the_last_good_snapshot_ends_the_quarantine(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        real = _creation_id(cfg.db_path)
        _recreate(cfg)
        assert _framework(db_backup.backup_databases(cfg, today="2026-07-11"))["status"] == "suspect"

        res = db_restore.restore_database(cfg, label="framework")
        assert res["status"] == "restored", res
        assert _creation_id(cfg.db_path) == real
        assert _framework(db_backup.backup_databases(cfg, today="2026-07-12"))["status"] == "ok"

    def test_restoring_an_older_database_is_accepted_once(self, tmp_path):
        # A snapshot from before the id: the restore stamps the copy it puts
        # in place and records that id, so the change from the newer good
        # snapshot's id is the restore's, not a collapse.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        _drop_creation_id(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        upgraded = _creation_id(cfg.db_path)

        res = db_restore.restore_database(cfg, label="framework", date="2026-07-10")
        assert res["status"] == "restored", res
        restored = _creation_id(cfg.db_path)
        assert restored is not None and restored != upgraded
        db.init_db(cfg.db_path)
        assert _creation_id(cfg.db_path) == restored

        assert _framework(db_backup.backup_databases(cfg, today="2026-07-12"))["status"] == "ok"
        assert not db_backup.accepted_creation_id_path(cfg).exists()

        # The record is spent: a later recreation is caught again.
        _recreate(cfg)
        assert _framework(db_backup.backup_databases(cfg, today="2026-07-13"))["status"] == "suspect"

    def test_a_dry_run_records_nothing(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        res = db_restore.restore_database(cfg, label="framework", dry_run=True)
        assert res["status"] == "would_restore", res
        assert not db_backup.accepted_creation_id_path(cfg).exists()


class TestAcceptingANewDatabase:
    def test_an_operator_can_accept_the_new_database(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _with_tasks(cfg)
        db_backup.backup_databases(cfg, today="2026-07-10")
        _recreate(cfg)
        assert _framework(db_backup.backup_databases(cfg, today="2026-07-11"))["status"] == "suspect"

        assert db_backup.accept_framework_database(cfg) == _creation_id(cfg.db_path)
        assert _framework(db_backup.backup_databases(cfg, today="2026-07-12"))["status"] == "ok"

    def test_accepting_reads_a_relative_db_path(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        monkeypatch.chdir(tmp_path)
        cfg.db_path = Path("istota.db")
        assert db_backup.accept_framework_database(cfg) == _creation_id(tmp_path / "istota.db")

    def test_accepting_needs_a_stamped_database(self, tmp_path):
        cfg = _config(tmp_path)
        assert db_backup.accept_framework_database(cfg) is None
        assert not db_backup.accepted_creation_id_path(cfg).exists()
