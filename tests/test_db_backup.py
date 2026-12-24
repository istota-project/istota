"""Tests for the local-DB -> mount snapshot backup."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
import stat
import sys
import time
import tomllib
from datetime import date as _date
from datetime import timedelta
from pathlib import Path

import pytest

from istota import db
from istota.maintenance import db_backup
from tests.support import snapshots
from istota.config import (
    Config,
    EmailConfig,
    NextcloudConfig,
    SchedulerConfig,
    TalkConfig,
    UserConfig,
)

FIXED_DAY = "2026-07-12"


def _config(
    tmp_path: Path, *, nextcloud_url: str = "", mount_configured: bool = True,
    **sched,
) -> Config:
    mount = tmp_path / "mount"
    mount.mkdir(exist_ok=True)
    # Default to an explicit db_backup_dir *outside* the mount so integration
    # tests exercise the "operator-designated durable target" path and don't trip
    # the mount-liveness guard (a tmp dir isn't a real OS mountpoint). Pass
    # db_backup_dir="" to exercise the mount-derived default resolution.
    sched.setdefault("db_backup_dir", str(tmp_path / "backups"))
    return Config(
        db_path=tmp_path / "istota.db",
        nextcloud=NextcloudConfig(url=nextcloud_url),
        talk=TalkConfig(),
        email=EmailConfig(),
        scheduler=SchedulerConfig(**sched),
        workspace_path=mount,
        workspace_mount_path=mount if mount_configured else None,
        module_data_dir=tmp_path / "local",
        users={"alice": UserConfig()},
    )


def _seed_module_db(cfg: Config, user: str, module: str) -> Path:
    from istota.location.db import init_db  # any module init works for the shape

    path = cfg.module_db_path(user, module)
    init_db(path)
    return path


def _add_place(path: Path) -> None:
    """Insert one data row into a module DB so it has non-zero data rows."""
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO places (name, lat, lon) VALUES ('home', 1.0, 2.0)"
        )
        conn.commit()
    finally:
        conn.close()


def _root(tmp_path: Path) -> Path:
    # Matches the explicit db_backup_dir the _config helper sets by default.
    return tmp_path / "backups"


class TestBackupDestination:
    def test_defaults_under_mount(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir="")
        assert db_backup.backup_destination(cfg) == (
            tmp_path / "mount" / "Backups" / "db" / "snapshots"
        )

    def test_explicit_dir_wins(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir=str(tmp_path / "elsewhere"))
        assert db_backup.backup_destination(cfg) == (tmp_path / "elsewhere")

    def test_none_without_mount_or_dir(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir="")
        cfg.workspace_path = None
        assert db_backup.backup_destination(cfg) is None


class TestBackupDatabases:
    def test_snapshots_framework_and_module_dbs(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _seed_module_db(cfg, "alice", "location")

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        by_label = {r["label"]: r["status"] for r in results}

        assert by_label["framework"] == "ok"
        assert by_label["location:alice"] == "ok"
        # A module with no local DB is skipped, not errored.
        assert by_label["money:alice"] == "skip_missing"

        dated = _root(tmp_path) / FIXED_DAY
        assert (dated / "framework" / "istota.db.gz").exists()
        assert (dated / "alice" / "location.db.gz").exists()

    def test_snapshot_is_readable_and_has_data(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="hi", user_id="alice")

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        snap = _root(tmp_path) / FIXED_DAY / "framework" / "istota.db.gz"
        conn = sqlite3.connect(snapshots.read_copy(snap, tmp_path / "copy.db"))
        try:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
        finally:
            conn.close()

    def test_disabled_is_noop(self, tmp_path):
        cfg = _config(tmp_path, db_backup_enabled=False)
        db.init_db(cfg.db_path)
        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []
        assert not _root(tmp_path).exists()

    def test_no_destination_is_noop(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir="")
        cfg.workspace_path = None
        db.init_db(cfg.db_path)
        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []

    def test_defaults_to_real_date_when_today_none(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg)
        # Exactly one dated dir was created (today's real date).
        dated = [p for p in _root(tmp_path).iterdir() if p.is_dir()]
        assert len(dated) == 1
        assert (dated[0] / "framework" / "istota.db.gz").exists()


class TestBackupClockPersistence:
    """The daily-backup clock must survive scheduler restarts (else frequent
    deploys defer it forever). last_backup_time reads a persisted timestamp;
    backup_databases writes it after a real attempt."""

    def test_last_backup_time_zero_when_never_run(self, tmp_path):
        cfg = _config(tmp_path)
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_backup_persists_last_run(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        before = db_backup.last_backup_time(cfg)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        after = db_backup.last_backup_time(cfg)
        assert before == 0.0
        assert after > 0.0  # a real timestamp was written

    def test_noop_does_not_persist_last_run(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir="")
        cfg.workspace_path = None
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_a_snapshot_taken_for_someone_else_leaves_the_clock(self, tmp_path):
        """The bare-metal export snapshots through this function into its own
        scratch dir; advancing the clock would defer the install's real backup."""
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY, record_last_run=False)
        assert any(r["status"] == "ok" for r in results)
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_disabled_does_not_persist_last_run(self, tmp_path):
        cfg = _config(tmp_path, db_backup_enabled=False)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert db_backup.last_backup_time(cfg) == 0.0


class TestColdCopyIsDeleteMode:
    def test_snapshot_is_delete_journal_mode(self, tmp_path):
        # The cold copy on the mount must not carry a WAL header (its -shm would
        # SIGBUS on FUSE if ever opened in place).
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        snap = _root(tmp_path) / FIXED_DAY / "framework" / "istota.db"
        conn = sqlite3.connect(snap)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        finally:
            conn.close()


class TestDatedSnapshotsAndRetention:
    def test_each_run_writes_its_own_dated_dir(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        db_backup.backup_databases(cfg, today="2026-07-11")
        dates = sorted(p.name for p in _root(tmp_path).iterdir() if p.is_dir())
        assert dates == ["2026-07-10", "2026-07-11"]

    def test_retention_prunes_oldest_beyond_keep(self, tmp_path):
        cfg = _config(tmp_path, db_backup_retention=2)
        db.init_db(cfg.db_path)
        for day in ("2026-07-08", "2026-07-09", "2026-07-10", "2026-07-11"):
            db_backup.backup_databases(cfg, today=day)
        dates = sorted(p.name for p in _root(tmp_path).iterdir() if p.is_dir())
        # Only the 2 newest remain.
        assert dates == ["2026-07-10", "2026-07-11"]

    def test_retention_zero_disables_pruning(self, tmp_path):
        cfg = _config(tmp_path, db_backup_retention=0)
        db.init_db(cfg.db_path)
        for day in ("2026-07-08", "2026-07-09", "2026-07-10"):
            db_backup.backup_databases(cfg, today=day)
        dates = {p.name for p in _root(tmp_path).iterdir() if p.is_dir()}
        assert dates == {"2026-07-08", "2026-07-09", "2026-07-10"}

    def test_same_day_rerun_refreshes_today(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        dated = [p for p in _root(tmp_path).iterdir() if p.is_dir()]
        assert len(dated) == 1


class TestCollapseGuard:
    def test_emptied_module_db_marked_suspect(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)  # prior snapshot has data

        db_backup.backup_databases(cfg, today="2026-07-11")

        # Now the live DB is emptied (the ISSUE-156 empty-shadow scenario).
        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM places")
        conn.commit()
        conn.close()

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1
        assert loc["new_rows"] == 0

        dated = _root(tmp_path) / "2026-07-12" / "alice"
        # The fresh empty snapshot is quarantined, not treated as latest-good.
        assert (dated / "location.db.gz.suspect").exists()
        assert not (dated / "location.db.gz").exists()

    def test_prior_good_snapshot_survives_collapse(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-11")

        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM places")
        conn.commit()
        conn.close()
        db_backup.backup_databases(cfg, today="2026-07-12")

        good = _root(tmp_path) / "2026-07-11" / "alice" / "location.db.gz"
        assert good.exists()
        conn = sqlite3.connect(snapshots.read_copy(good, tmp_path / "copy.db"))
        try:
            assert conn.execute("SELECT COUNT(*) FROM places").fetchone()[0] == 1
        finally:
            conn.close()

    def test_zero_to_zero_is_not_suspect(self, tmp_path):
        # A DB that was legitimately empty and stays empty is fine, not suspect.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _seed_module_db(cfg, "alice", "location")  # 0 rows
        db_backup.backup_databases(cfg, today="2026-07-11")
        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "ok"

    def test_first_ever_snapshot_never_suspect(self, tmp_path):
        # No prior snapshot to compare against -> can't be a collapse.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _seed_module_db(cfg, "alice", "location")  # 0 rows, no prior
        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "ok"

    def test_a_fresh_framework_db_over_a_real_one_is_quarantined(self, tmp_path):
        # ISSUE-1144: the live DB is lost and init recreates it; the fresh one
        # carries only init's own rows and must not be recorded as good.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            for i in range(5):
                db.create_task(conn, prompt=f"t{i}", user_id="alice")
        db_backup.backup_databases(cfg, today="2026-07-10")

        for p in tmp_path.glob("istota.db*"):
            p.unlink()
        db.init_db(cfg.db_path)

        results = db_backup.backup_databases(cfg, today="2026-07-11")
        framework = next(r for r in results if r["label"] == "framework")
        assert framework["status"] == "suspect", framework
        assert framework["new_rows"] == 0

    def test_an_unused_module_db_is_not_suspect_against_a_format_1_manifest(self, tmp_path):
        # Format 1 recorded init's own rows, 3 for an untouched feeds.db; the
        # same DB counts 0 now and must not read as a collapse every day.
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        from istota.feeds.db import init_db as feeds_init

        feeds_init(cfg.module_db_path("alice", "feeds"))
        db_backup.backup_databases(cfg, today="2026-07-10")
        manifest = _root(tmp_path) / "2026-07-10" / "manifest.json"
        data = json.loads(manifest.read_text())
        data["format"] = 1
        data["rows"]["alice/feeds.db"] = 3
        manifest.write_text(json.dumps(data))

        results = db_backup.backup_databases(cfg, today="2026-07-11")
        feeds = next(r for r in results if r["label"] == "feeds:alice")
        assert feeds["status"] == "ok", feeds


def _empty_places(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM places")
    conn.commit()
    conn.close()


class TestStagedSnapshotAndManifest:
    """ISSUE-935: each snapshot is taken on local disk and checked there against
    the row counts an earlier run recorded, then uploaded once. Reading the
    prior snapshot back meant downloading it in full from the rclone mount."""

    def _seeded(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        # The framework DB holds data too, so its snapshot is never empty and
        # only the location DB's prior is ever read.
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="hi", user_id="alice")
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        return cfg, path

    def test_the_guard_reads_the_manifest_not_the_prior_file(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        # A prior snapshot that cannot be read counts -1, which a file-reading
        # guard takes as "no data" and lets an empty snapshot through.
        (_root(tmp_path) / "2026-07-11" / "alice" / "location.db.gz").write_bytes(b"not a database")
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1
        assert loc["new_rows"] == 0
        dated = _root(tmp_path) / "2026-07-12" / "alice"
        assert (dated / "location.db.gz.suspect").exists()
        assert not (dated / "location.db.gz").exists()

    def test_no_snapshot_under_the_backup_root_is_opened(self, tmp_path, monkeypatch):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        _empty_places(path)
        opened: list[Path] = []
        real_count = db_backup._data_row_count

        def _spy(p):
            opened.append(Path(p))
            return real_count(p)

        monkeypatch.setattr(db_backup, "_data_row_count", _spy)
        results = db_backup.backup_databases(cfg, today="2026-07-12")

        assert next(r for r in results if r["label"] == "location:alice")["status"] == "suspect"
        root = _root(tmp_path).resolve()
        assert opened
        assert not [p for p in opened if p.resolve().is_relative_to(root)]

    def _spies(self, monkeypatch, cfg):
        """Record every file counted and every file copied, and require each
        copy to be gone from staging by the next upload."""
        opened: list[Path] = []
        copied: list[Path] = []
        real_count = db_backup._data_row_count
        real_copy = db_backup.plain_copy
        real_upload = db_backup._upload

        def _count(p):
            opened.append(Path(p).resolve())
            return real_count(p)

        def _copy(snapshot, directory, **kw):
            copied.append(Path(snapshot).resolve())
            return real_copy(snapshot, directory, **kw)

        def _upload(staged, dest):
            assert not list(db_backup._staging_parent(cfg).rglob("*.prior"))
            return real_upload(staged, dest)

        monkeypatch.setattr(db_backup, "_data_row_count", _count)
        monkeypatch.setattr(db_backup, "plain_copy", _copy)
        monkeypatch.setattr(db_backup, "_upload", _upload)
        return opened, copied

    def test_without_a_manifest_a_snapshot_with_data_reads_no_prior(self, tmp_path, monkeypatch):
        """The transition: a dated dir from before the manifest existed. The
        guard acts only on an empty snapshot, so one with data never reads it."""
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        (_root(tmp_path) / "2026-07-11" / "manifest.json").unlink()
        opened, copied = self._spies(monkeypatch, cfg)
        root = _root(tmp_path).resolve()

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        assert next(r for r in results if r["label"] == "location:alice")["status"] == "ok"
        # The framework snapshot is read for its creation id (ISSUE-1144).
        assert [p.name for p in copied] == ["istota.db.gz"]
        assert not [p for p in opened if p.is_relative_to(root)]
        copied.clear()

        _empty_places(path)
        results = db_backup.backup_databases(cfg, today="2026-07-13")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1
        assert copied == []

    def test_without_a_manifest_an_empty_snapshot_copies_the_prior_down(self, tmp_path, monkeypatch):
        """ISSUE-937: SQLite's scattered reads of a file on an rclone mount
        turn into overlapping range GETs several times the file's size, so the
        prior is copied down in one sequential read and counted locally."""
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        (_root(tmp_path) / "2026-07-11" / "manifest.json").unlink()
        _empty_places(path)
        opened, copied = self._spies(monkeypatch, cfg)
        root = _root(tmp_path).resolve()

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1
        # The framework snapshot too, read for its creation id (ISSUE-1144).
        assert copied == [
            root / "2026-07-11" / "framework" / "istota.db.gz",
            root / "2026-07-11" / "alice" / "location.db.gz",
        ]
        assert not [p for p in opened if p.is_relative_to(root)]

    def test_a_user_named_like_the_copy_does_not_collide(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        cfg.users = {"prior.db": UserConfig(), "zed": UserConfig()}
        db.init_db(cfg.db_path)
        paths = [_seed_module_db(cfg, user, "location") for user in cfg.users]
        for p in paths:
            _add_place(p)
        db_backup.backup_databases(cfg, today="2026-07-11")
        (_root(tmp_path) / "2026-07-11" / "manifest.json").unlink()
        for p in paths:
            _empty_places(p)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        for user in cfg.users:
            assert next(r for r in results if r["label"] == f"location:{user}")["status"] == "suspect"

    def test_a_prior_that_will_not_copy_fails_closed(self, tmp_path, monkeypatch):
        """An empty snapshot whose prior cannot be downloaded is not uploaded
        as good: the DB errors, and the next run tries again."""
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        (_root(tmp_path) / "2026-07-11" / "manifest.json").unlink()
        _empty_places(path)

        def _fail(*_a, **_kw):
            raise OSError("no space left on device")

        monkeypatch.setattr(db_backup, "plain_copy", _fail)
        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "error"
        dated = _root(tmp_path) / "2026-07-12"
        assert not (dated / "alice" / "location.db.gz").exists()
        assert "alice/location.db" not in (db_backup._read_manifest(dated) or {})

    def test_a_prior_that_will_not_decompress_fails_closed(self, tmp_path):
        """A truncated upload of the prior is not counted as empty."""
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        earlier = _root(tmp_path) / "2026-07-11"
        (earlier / "manifest.json").unlink()
        packed = snapshots.compressed(earlier, "alice/location.db")
        packed.write_bytes(packed.read_bytes()[: packed.stat().st_size // 2])
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "error"
        assert not (_root(tmp_path) / "2026-07-12" / "alice" / "location.db.gz").exists()

    def test_a_newer_copy_without_a_manifest_entry_is_not_skipped(self, tmp_path):
        """A dir whose manifest write failed still holds the newest good copy.
        Comparing against an older manifest instead would take its 0 and let
        a DB that filled up and then emptied through."""
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        db_backup.backup_databases(cfg, today="2026-07-10")  # records 0
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        (_root(tmp_path) / "2026-07-11" / "manifest.json").unlink()
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1

    def test_a_failed_quarantine_upload_leaves_the_good_name_empty(self, tmp_path, monkeypatch):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        _empty_places(path)
        real_upload = db_backup._upload

        def _suspect_fails(staged, dest):
            if dest.name.endswith(".suspect"):
                raise OSError("simulated upload failure")
            return real_upload(staged, dest)

        monkeypatch.setattr(db_backup, "_upload", _suspect_fails)
        results = db_backup.backup_databases(cfg, today="2026-07-12")

        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert not (_root(tmp_path) / "2026-07-12" / "alice").exists() or not any(
            (_root(tmp_path) / "2026-07-12" / "alice").iterdir())
        assert (_root(tmp_path) / "2026-07-11" / "alice" / "location.db.gz").exists()

    def test_a_same_day_collapse_replaces_the_mornings_copy(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        db_backup.backup_databases(cfg, today="2026-07-12")
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        dated = _root(tmp_path) / "2026-07-12"
        assert (dated / "alice" / "location.db.gz.suspect").exists()
        assert not (dated / "alice" / "location.db.gz").exists()
        counts = json.loads((dated / "manifest.json").read_text())["rows"]
        assert "alice/location.db" not in counts

    def test_a_good_run_writes_the_manifest_and_leaves_nothing_staged(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="hi", user_id="alice")

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        dated = _root(tmp_path) / FIXED_DAY
        manifest = dated / "manifest.json"
        assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
        counts = json.loads(manifest.read_text())["rows"]
        assert counts["alice/location.db"] == 1
        assert counts["framework/istota.db"] == db_backup._data_row_count(
            snapshots.read_copy(dated / "framework" / "istota.db.gz", tmp_path / "copy.db"))
        assert "alice/money.db" not in counts
        names = {p.name for p in dated.rglob("*")}
        assert names == {"manifest.json", "framework", "istota.db.gz", "alice", "location.db.gz"}
        staging = cfg.db_path.parent / ".backup-staging"
        assert not staging.exists() or not any(staging.rglob("*"))

    def test_a_suspect_snapshot_is_not_in_the_manifest(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        _empty_places(path)
        db_backup.backup_databases(cfg, today="2026-07-12")

        counts = json.loads((_root(tmp_path) / "2026-07-12" / "manifest.json").read_text())["rows"]
        assert "alice/location.db" not in counts

        # The next day still compares against the last good count.
        results = db_backup.backup_databases(cfg, today="2026-07-13")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1

    def test_a_failed_upload_leaves_no_snapshot_and_no_staged_file(self, tmp_path, monkeypatch):
        cfg, _path = self._seeded(tmp_path)
        real_copy = db_backup.shutil.copyfileobj

        def _boom(src, dst, *a, **kw):
            real_copy(src, dst, *a, **kw)
            raise OSError("simulated upload failure")

        monkeypatch.setattr(db_backup.shutil, "copyfileobj", _boom)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)

        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "error"
        dated = _root(tmp_path) / FIXED_DAY
        assert not [p for p in dated.rglob("*") if p.is_file()]
        staging = cfg.db_path.parent / ".backup-staging"
        assert not staging.exists() or not any(staging.rglob("*"))
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_a_same_day_rerun_keeps_what_it_did_not_retake(self, tmp_path, monkeypatch):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        real_snapshot = db_backup._snapshot_one

        def _framework_fails(src, dest, label):
            if label == "framework":
                raise OSError("simulated")
            return real_snapshot(src, dest, label)

        monkeypatch.setattr(db_backup, "_snapshot_one", _framework_fails)
        db_backup.backup_databases(cfg, today=FIXED_DAY)

        counts = json.loads((_root(tmp_path) / FIXED_DAY / "manifest.json").read_text())["rows"]
        assert set(counts) == {"framework/istota.db", "alice/location.db"}

    def test_a_manifest_and_a_partial_upload_do_not_read_as_snapshots(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        dated = _root(tmp_path) / FIXED_DAY
        (dated / "alice" / ".location.db.abc123").write_bytes(b"partial")

        assert db_backup._good_db_relpaths(dated) == {"framework/istota.db", "alice/location.db"}


class TestALostRename:
    """#986: on the rclone mount the framework snapshot's rename found no
    staging file to move, while the bytes it had written went on to upload
    under the staging name."""

    def _seeded(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        _add_place(_seed_module_db(cfg, "alice", "location"))
        return cfg

    def test_a_rename_that_finds_nothing_is_retried_once(self, tmp_path, monkeypatch):
        from istota.lib import atomic_write

        cfg = self._seeded(tmp_path)
        real_replace = atomic_write.os.replace
        calls = []

        def _lost_once(src, dst, *a, **kw):
            calls.append(Path(dst).name)
            if Path(dst).name == "istota.db.gz" and calls.count("istota.db.gz") == 1:
                raise FileNotFoundError(2, "No such file or directory", str(src))
            return real_replace(src, dst, *a, **kw)

        monkeypatch.setattr(atomic_write.os, "replace", _lost_once)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)

        framework = next(r for r in results if r["label"] == "framework")
        assert framework["status"] == "ok"
        assert calls.count("istota.db.gz") == 2
        dated = _root(tmp_path) / FIXED_DAY
        assert (dated / "framework" / "istota.db.gz").is_file()
        counts = json.loads((dated / "manifest.json").read_text())["rows"]
        assert "framework/istota.db" in counts

    def test_a_second_lost_rename_is_an_error(self, tmp_path, monkeypatch):
        from istota.lib import atomic_write

        cfg = self._seeded(tmp_path)
        real_replace = atomic_write.os.replace

        def _always_lost(src, dst, *a, **kw):
            if Path(dst).name == "istota.db.gz":
                raise FileNotFoundError(2, "No such file or directory", str(src))
            return real_replace(src, dst, *a, **kw)

        monkeypatch.setattr(atomic_write.os, "replace", _always_lost)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)

        framework = next(r for r in results if r["label"] == "framework")
        assert framework["status"] == "error"
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "ok"

    def test_a_staging_file_left_on_an_earlier_run_is_removed(self, tmp_path):
        cfg = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        earlier = _root(tmp_path) / "2026-07-11"
        old = time.time() - 2 * 3600
        leftovers = [
            earlier / "framework" / ".istota.db.k3x9q2a_",
            earlier / "alice" / ".location.db.suspect.ab12cd34",
            earlier / ".manifest.json.zz99yy88",
        ]
        kept = [
            # Written within the hour: a run beside this one may own it.
            earlier / "alice" / ".location.db.fresh123",
            # Not a name the upload writes.
            earlier / "alice" / ".notes",
            earlier / "alice" / ".location.db.toolongsuffix",
        ]
        for path in leftovers + kept:
            path.write_bytes(b"partial")
        for path in leftovers + kept[1:]:
            os.utime(path, (old, old))
        target = tmp_path / "outside.db"
        target.write_bytes(b"keep me")
        link = earlier / "alice" / ".location.db.lnk12345"
        link.symlink_to(target)
        os.utime(link, (old, old), follow_symlinks=False)

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        assert [p for p in leftovers if p.exists()] == []
        assert all(p.exists() for p in kept)
        assert link.is_symlink() and target.read_bytes() == b"keep me"
        assert (earlier / "framework" / "istota.db.gz").exists()
        assert (earlier / "alice" / "location.db.gz").exists()
        assert (earlier / "manifest.json").exists()


class TestRetentionProtectsNewestGood:
    def test_prune_keeps_dir_holding_newest_good_copy(self, tmp_path):
        # keep=1, but the newest dir's copy is suspect -> the older good dir must
        # be protected from pruning so we don't lose the last good copy.
        cfg = _config(tmp_path, db_backup_retention=1)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-11")  # good

        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM places")
        conn.commit()
        conn.close()
        db_backup.backup_databases(cfg, today="2026-07-12")  # collapse -> suspect

        # The 07-11 dir holds the newest *good* location copy; keep it.
        assert (_root(tmp_path) / "2026-07-11" / "alice" / "location.db.gz").exists()


class TestBackupPermissions:
    def test_backup_tree_and_files_are_locked_down(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)

        dated = _root(tmp_path) / FIXED_DAY
        snap = dated / "framework" / "istota.db.gz"
        # Dir 0700, file 0600 -> no group/other bits.
        assert stat.S_IMODE(dated.stat().st_mode) == 0o700
        assert stat.S_IMODE(snap.stat().st_mode) == 0o600


class TestTheHostFolderMarker:
    """A host folder shared into the local VM that went away still reads as a
    mount of the same type; only `.istota-workspace` says it is the workspace
    (row L1). A snapshot into the empty stand-in would be lost with it."""

    @pytest.fixture(autouse=True)
    def _host_folder(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")

    def test_a_mount_without_its_marker_is_not_written(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path, db_backup_dir="")
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", "1")

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []
        assert not (tmp_path / "mount" / "Backups").exists()
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_a_mount_with_its_marker_is_written(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path, db_backup_dir="")
        db.init_db(cfg.db_path)
        (tmp_path / "mount" / ".istota-workspace").write_text("")
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)
        monkeypatch.setenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", "1")

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)


class TestAMountNothingVouchesFor:
    """config.toml names a workspace mount and the stack passes no type for it
    (host.env STORAGE=local while the config is still a host folder's). A bind
    of a plain host directory is a mount point too, so `ismount` reads it as
    the workspace; the snapshots would land in a directory nobody vouched for,
    as the daemon's workspace did on the vm tier's VM."""

    @pytest.fixture(autouse=True)
    def _nothing_declared(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_WORKSPACE_FSTYPE", raising=False)
        monkeypatch.delenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", raising=False)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)

    def test_no_snapshot_and_no_config_copy_is_written(self, tmp_path, monkeypatch):
        (tmp_path / "admins").write_text("alice\n")
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
        cfg = _config(tmp_path, db_backup_dir="")
        db.init_db(cfg.db_path)
        (tmp_path / "mount" / ".istota-workspace").write_text("")

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []
        assert not (tmp_path / "mount" / "Backups").exists()

    def test_a_declared_type_is_written(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        cfg = _config(tmp_path, db_backup_dir="")
        db.init_db(cfg.db_path)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)

    def test_full_integration_needs_no_declaration(self, tmp_path):
        cfg = _config(tmp_path, db_backup_dir="", nextcloud_url="https://cloud.example.com")
        db.init_db(cfg.db_path)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)


class TestTheConfigCopy:
    """`config.toml` and `admins` beside the snapshots, for a restore that has
    lost the VM: the snapshots alone cannot rebuild a stack (the local VM's
    recovery). Only where the workspace is a mount, which is off the VM."""

    @pytest.fixture
    def config_files(self, tmp_path, monkeypatch):
        directory = tmp_path / "config"
        directory.mkdir()
        (directory / "config.toml").write_text('bot_name = "Zed"\n')
        (directory / "admins").write_text("alice\n")
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(directory / "admins"))
        monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
        monkeypatch.delenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", raising=False)
        return directory

    def _cfg(self, tmp_path, config_files, **kw):
        cfg = _config(tmp_path, db_backup_dir="", **kw)
        cfg.config_path = config_files / "config.toml"
        db.init_db(cfg.db_path)
        return cfg

    def test_both_files_are_copied_private_beside_the_snapshots(
        self, tmp_path, config_files, monkeypatch,
    ):
        cfg = self._cfg(tmp_path, config_files)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        dated = tmp_path / "mount" / "Backups" / "config" / FIXED_DAY
        assert (dated / "config.toml").read_text() == 'bot_name = "Zed"\n'
        assert (dated / "admins").read_text() == "alice\n"
        assert stat.S_IMODE(dated.stat().st_mode) == 0o700
        for name in ("config.toml", "admins"):
            assert stat.S_IMODE((dated / name).stat().st_mode) == 0o600, name

    def test_nothing_is_copied_without_a_workspace_mount(self, tmp_path, config_files):
        cfg = self._cfg(tmp_path, config_files, mount_configured=False)

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        assert not (tmp_path / "mount" / "Backups" / "config").exists()

    def test_nothing_is_copied_into_an_unmounted_store(self, tmp_path, config_files, monkeypatch):
        cfg = self._cfg(tmp_path, config_files)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        assert not (tmp_path / "mount" / "Backups").exists()

    def test_the_copies_keep_the_snapshots_retention(self, tmp_path, config_files, monkeypatch):
        cfg = self._cfg(tmp_path, config_files, db_backup_retention=2)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)
        start = _date.fromisoformat(FIXED_DAY)

        for offset in range(4):
            db_backup.backup_databases(cfg, today=(start + timedelta(days=offset)).isoformat())

        kept = sorted(p.name for p in (tmp_path / "mount" / "Backups" / "config").iterdir())
        assert kept == [(start + timedelta(days=offset)).isoformat() for offset in (2, 3)]

    def test_the_newest_stack_env_copy_outlives_the_retention(self, tmp_path, config_files, monkeypatch):
        """`istota-stack` copies .env and host.env in only on update, setup and
        apply, so the newest set may be older than every day kept; a restore
        needs it all the same."""
        cfg = self._cfg(tmp_path, config_files, db_backup_retention=2)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)
        start = _date.fromisoformat(FIXED_DAY)
        root = tmp_path / "mount" / "Backups" / "config"
        for offset, env in ((0, "old"), (1, "new")):
            day = root / (start + timedelta(days=offset)).isoformat()
            day.mkdir(parents=True)
            (day / "stack.env").write_text(f"COMPOSE_PROFILES={env}\n")
            (day / "host.env").write_text("STORAGE=host-folder\n")

        for offset in range(2, 6):
            db_backup.backup_databases(cfg, today=(start + timedelta(days=offset)).isoformat())

        kept = sorted(p.name for p in root.iterdir())
        assert kept == [(start + timedelta(days=offset)).isoformat() for offset in (1, 4, 5)]

    def test_a_moved_credential_is_scrubbed_from_the_older_copies(
        self, tmp_path, config_files, monkeypatch,
    ):
        """ISSUE-769: an older day's copy of config.toml keeps a credential
        moved to its secret file since, unless the copy is scrubbed."""
        cfg = self._cfg(tmp_path, config_files)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)
        monkeypatch.delenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", raising=False)
        live = config_files / "config.toml"
        live.write_text('bot_name = "Zed"\n\n[nextcloud]\napp_password = "s3cret-moved"\n')
        start = _date.fromisoformat(FIXED_DAY)
        db_backup.backup_databases(cfg, today=FIXED_DAY)

        live.write_text('bot_name = "Zed"\n')
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", "s3cret-moved")
        db_backup.backup_databases(cfg, today=(start + timedelta(days=1)).isoformat())

        root = tmp_path / "mount" / "Backups" / "config"
        older = root / FIXED_DAY / "config.toml"
        assert "s3cret-moved" not in older.read_text()
        assert tomllib.loads(older.read_text()) == {"bot_name": "Zed"}
        assert stat.S_IMODE(older.stat().st_mode) == 0o600


class TestMountLiveness:
    """A destination under the Nextcloud mount must not be written when the mount
    is down — otherwise the 'backup' lands on local disk under a stale mountpoint
    and silently vanishes when the mount returns (Mulder #1).

    Durability follows the resolved destination, not the config branch that
    produced it (ISSUE-480): the mount-derived default and an explicit
    ``db_backup_dir`` under the mount carry the same exposure and get the same
    gate. A destination outside the mount stays the operator's claim.
    """

    NC = "https://cloud.example.com"

    def test_mount_derived_skips_when_not_mounted(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path, db_backup_dir="", nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert results == []
        # Nothing written, clock not advanced.
        assert not (tmp_path / "mount" / "Backups" / "db" / "snapshots").exists()
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_mount_derived_runs_when_mounted(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path, db_backup_dir="", nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)
        assert (
            tmp_path
            / "mount"
            / "Backups"
            / "db"
            / "snapshots"
            / FIXED_DAY
            / "framework"
            / "istota.db.gz"
        ).exists()

    def test_explicit_dir_outside_mount_is_trusted_without_ismount(self, tmp_path, monkeypatch):
        # A db_backup_dir the mount does not contain is the operator's claim
        # about a filesystem this module cannot check; don't ismount-gate it.
        cfg = _config(tmp_path, nextcloud_url=self.NC)  # explicit dir outside the mount
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)

    def test_explicit_dir_under_mount_skips_when_not_mounted(self, tmp_path, monkeypatch):
        # ISSUE-480: the same filesystem one directory over used to be trusted
        # purely because the operator had spelled it out.
        cfg = _config(
            tmp_path,
            db_backup_dir=str(tmp_path / "mount" / "Backups" / "snapshots"),
            nextcloud_url=self.NC,
        )
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert results == []
        assert not (tmp_path / "mount" / "Backups").exists()
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_explicit_dir_under_mount_runs_when_mounted(self, tmp_path, monkeypatch):
        cfg = _config(
            tmp_path,
            db_backup_dir=str(tmp_path / "mount" / "Backups" / "snapshots"),
            nextcloud_url=self.NC,
        )
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)
        snap = tmp_path / "mount" / "Backups" / "snapshots" / FIXED_DAY / "framework" / "istota.db.gz"
        assert snap.exists()

    def test_symlinked_explicit_dir_into_mount_is_gated(self, tmp_path, monkeypatch):
        # Containment is the resolved-path comparison, so a symlink landing
        # inside the mount is caught even though the spelling is outside it.
        (tmp_path / "mount" / "Backups").mkdir(parents=True)
        link = tmp_path / "backups-link"
        link.symlink_to(tmp_path / "mount" / "Backups")
        cfg = _config(tmp_path, db_backup_dir=str(link), nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []

    def _symlinked_mount(self, tmp_path):
        """Config whose workspace_mount_path is a symlink to the real mount."""
        real_mount = tmp_path / "real-mount"
        (real_mount / "Backups").mkdir(parents=True)
        link_mount = tmp_path / "linked-mount"
        link_mount.symlink_to(real_mount)
        cfg = _config(
            tmp_path,
            db_backup_dir=str(real_mount / "Backups"),
            nextcloud_url=self.NC,
        )
        cfg.workspace_path = link_mount
        cfg.workspace_mount_path = link_mount
        db.init_db(cfg.db_path)
        return cfg, real_mount

    def test_symlinked_mount_path_still_catches_destination(self, tmp_path, monkeypatch):
        # Both sides resolve: a mount path that is itself a symlink must not
        # hide a destination spelled through the real directory.
        cfg, _real = self._symlinked_mount(tmp_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []

    def test_symlinked_mount_path_runs_when_the_real_mount_is_up(self, tmp_path, monkeypatch):
        # The negative control for the test above, and the one that fails if the
        # liveness test is handed the unresolved path: `posixpath.ismount`
        # short-circuits to False for a symlink, so asking it about
        # `linked-mount` would report a healthy mount as down forever.
        cfg, real_mount = self._symlinked_mount(tmp_path)
        # Answers truthfully per path, the way the real ismount does.
        monkeypatch.setattr(
            db_backup.os.path, "ismount",
            lambda p: Path(p) == real_mount and not Path(p).is_symlink(),
        )

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)
        assert (real_mount / "Backups" / FIXED_DAY / "framework" / "istota.db.gz").exists()

    def test_unresolvable_destination_keeps_the_gate(self, tmp_path, monkeypatch):
        # "Can't tell" has to mean "still check the mount": the alternative is a
        # snapshot written to local disk under a stale mountpoint.
        cfg = _config(tmp_path, db_backup_dir=str(tmp_path / "somewhere"), nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        real_resolve = Path.resolve

        def _boom(self, *a, **kw):
            if self == Path(str(tmp_path / "somewhere")):
                raise OSError("simulated dead filesystem")
            return real_resolve(self, *a, **kw)

        monkeypatch.setattr(Path, "resolve", _boom)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []

    def test_unresolvable_mount_falls_back_to_the_raw_spelling(self, tmp_path, monkeypatch):
        # Both halves must still agree when the mount itself will not resolve.
        cfg = _config(
            tmp_path,
            db_backup_dir=str(tmp_path / "mount" / "Backups"),
            nextcloud_url=self.NC,
        )
        db.init_db(cfg.db_path)
        real_resolve = Path.resolve

        def _boom(self, *a, **kw):
            if self == Path(str(tmp_path / "mount")):
                raise OSError("simulated dead filesystem")
            return real_resolve(self, *a, **kw)

        monkeypatch.setattr(Path, "resolve", _boom)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []

    def test_textual_prefix_sibling_of_mount_is_trusted(self, tmp_path, monkeypatch):
        # ``<tmp>/mountains`` shares a prefix with ``<tmp>/mount`` and is not
        # under it; a string-prefix containment test would gate it wrongly.
        cfg = _config(tmp_path, db_backup_dir=str(tmp_path / "mountains"), nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)

    def test_explicit_dir_equal_to_mount_root_is_gated(self, tmp_path, monkeypatch):
        # The mount root itself counts as within the mount.
        cfg = _config(tmp_path, db_backup_dir=str(tmp_path / "mount"), nextcloud_url=self.NC)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        assert db_backup.backup_databases(cfg, today=FIXED_DAY) == []


class TestALocalWorkspaceIsNotGated:
    """A config with a plain local ``workspace_path``, never a mountpoint.
    Gating on the resolved path alone would refuse every backup there,
    including one that lives inside that workspace by design."""

    def _standalone(self, tmp_path, **kw):
        # What the removed standalone wizard wrote: the workspace is local,
        # there is no mount field, and backups sit inside the workspace.
        return _config(
            tmp_path,
            db_backup_dir=str(tmp_path / "mount" / "db-backups"),
            mount_configured=False,
            **kw,
        )

    def test_backup_dir_inside_workspace_runs_without_ismount(self, tmp_path, monkeypatch):
        cfg = self._standalone(tmp_path)
        assert not cfg.storage_is_nextcloud
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)
        assert (tmp_path / "mount" / "db-backups" / FIXED_DAY / "framework" / "istota.db.gz").exists()

    def test_derived_destination_runs_without_ismount(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path, db_backup_dir="", mount_configured=False)
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)

    def test_adding_a_nextcloud_url_does_not_arm_the_gate(self, tmp_path, monkeypatch):
        cfg = self._standalone(tmp_path, nextcloud_url="https://cloud.example.com")
        assert cfg.nextcloud_enabled
        assert cfg.workspace_mount_path is None
        db.init_db(cfg.db_path)
        monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: False)

        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert any(r["status"] == "ok" for r in results)


class TestClockOnlyAdvancesOnOk:
    def test_clock_not_advanced_when_all_error(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)

        def _boom(src, dest, label):
            raise OSError("simulated write failure")

        monkeypatch.setattr(db_backup, "_snapshot_one", _boom)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert results and all(r["status"] == "error" for r in results)
        # Clock stays stale so the staleness alert can eventually fire.
        assert db_backup.last_backup_time(cfg) == 0.0

    def test_clock_advances_on_partial_ok(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)  # framework will be ok even if modules are missing
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert db_backup.last_backup_time(cfg) > 0.0


class TestForceEntrypoint:
    def test_main_runs_backup_immediately(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        monkeypatch.setattr("istota.config.load_config", lambda: cfg)
        monkeypatch.setattr(sys, "argv", ["istota.maintenance.db_backup"])
        rc = db_backup.main()
        assert rc == 0
        # A dated dir for today's real date exists (main() ignores the interval).
        dated = [p for p in _root(tmp_path).iterdir() if p.is_dir()]
        assert len(dated) == 1


class TestModuleList:
    def test_modules_come_from_the_registry(self):
        """ISSUE-262: the Ansible backup script kept its own hand-maintained
        bash array of module names and had already lost ``briefings``. This
        tuple was a second copy of the same list, correct by coincidence."""
        from istota.modules import MODULE_NAMES

        assert db_backup.MODULES == tuple(sorted(MODULE_NAMES))


class TestVanishedModuleDb:
    """A module DB that had a good snapshot and now has none.

    ``skip_missing`` is the right answer for a module a user never opened —
    ``money:alice`` has no ``money.db`` and never will. It is the wrong answer
    for a DB that was being snapshotted yesterday and isn't today: that is the
    shape of ISSUE-262 itself (coverage silently shrinking), on the system now
    responsible for module DBs.
    """

    def test_never_existed_stays_skip_missing(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)
        money = next(r for r in results if r["label"] == "money:alice")
        assert money["status"] == "skip_missing"

    def test_disappeared_source_is_flagged(self, tmp_path):
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-11")

        path.unlink()

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "vanished"

    def test_a_suspect_prior_does_not_count_as_coverage(self, tmp_path):
        """``_prior_good_dir`` skips quarantined copies, so a DB whose only
        prior snapshot was quarantined and which then disappears reports
        ``skip_missing`` — the alert for it already fired as ``suspect``."""
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-10")

        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM places")
        conn.commit()
        conn.close()
        db_backup.backup_databases(cfg, today="2026-07-11")  # -> suspect

        # Drop the one good copy, leaving only the quarantined one behind.
        (_root(tmp_path) / "2026-07-10" / "alice" / "location.db.gz").unlink()
        path.unlink()

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "skip_missing"

    def test_stops_flagging_once_the_evidence_is_old(self, tmp_path):
        """Self-limiting on purpose. ``_prune_old_snapshots`` never prunes the
        dir holding the newest good copy of a DB, so the prior snapshot stays on
        disk forever and an unbounded lookback would alert once per interval for
        the rest of the deployment's life. An alert that repeats forever is one
        an operator learns to ignore."""
        cfg = _config(tmp_path)
        db.init_db(cfg.db_path)
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        path.unlink()

        stale_day = (
            _date.fromisoformat("2026-07-10")
            + timedelta(days=db_backup._VANISHED_LOOKBACK_DAYS + 1)
        ).isoformat()
        results = db_backup.backup_databases(cfg, today=stale_day)

        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "skip_missing"
        # The evidence is still there; it is the flag that ages out, not the copy.
        assert (_root(tmp_path) / "2026-07-10" / "alice" / "location.db.gz").exists()


def _gunzip_to(packed: Path, out: Path) -> Path:
    with gzip.open(packed, "rb") as src, open(out, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return out


class TestCompressedSnapshots:
    """#988: each snapshot is uploaded gzip-compressed as ``<rel>.gz``.
    Retention keeps about a week of plain snapshots from before the change,
    so every reader of the layout takes both forms."""

    def _seeded(self, tmp_path, **sched):
        cfg = _config(tmp_path, **sched)
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="hi", user_id="alice")
        path = _seed_module_db(cfg, "alice", "location")
        _add_place(path)
        return cfg, path

    def test_a_run_uploads_each_database_compressed(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        results = db_backup.backup_databases(cfg, today=FIXED_DAY)

        dated = _root(tmp_path) / FIXED_DAY
        assert (dated / "framework" / "istota.db.gz").is_file()
        assert (dated / "alice" / "location.db.gz").is_file()
        assert not (dated / "framework" / "istota.db").exists()
        assert not (dated / "alice" / "location.db").exists()
        assert stat.S_IMODE((dated / "framework" / "istota.db.gz").stat().st_mode) == 0o600
        framework = next(r for r in results if r["label"] == "framework")
        assert framework["dest"].endswith("framework/istota.db.gz")

        plain = _gunzip_to(dated / "framework" / "istota.db.gz", tmp_path / "out.db")
        conn = sqlite3.connect(plain)
        try:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        finally:
            conn.close()

    def test_the_manifest_keys_stay_the_relpaths(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        counts = json.loads((_root(tmp_path) / FIXED_DAY / "manifest.json").read_text())["rows"]
        assert set(counts) == {"framework/istota.db", "alice/location.db"}
        assert counts["alice/location.db"] == 1

    def test_a_plain_copy_an_older_release_left_today_is_replaced(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today=FIXED_DAY)
        dated = _root(tmp_path) / FIXED_DAY
        snapshots.plain(dated, "alice/location.db")

        db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert (dated / "alice" / "location.db.gz").is_file()
        assert not (dated / "alice" / "location.db").exists()

    def test_the_guard_reads_a_compressed_prior_snapshot(self, tmp_path):
        """No manifest records the prior, so the guard counts the snapshot
        itself, which is now compressed."""
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        earlier = _root(tmp_path) / "2026-07-11"
        snapshots.compressed(earlier, "alice/location.db")
        (earlier / "manifest.json").unlink()
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1
        assert loc["new_rows"] == 0

    def test_the_guard_reads_a_plain_prior_snapshot(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        earlier = _root(tmp_path) / "2026-07-11"
        snapshots.plain(earlier, "alice/location.db")
        (earlier / "manifest.json").unlink()
        _empty_places(path)

        results = db_backup.backup_databases(cfg, today="2026-07-12")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "suspect"
        assert loc["prior_rows"] == 1

    def test_a_quarantined_snapshot_is_named_gz_suspect(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        _empty_places(path)
        db_backup.backup_databases(cfg, today="2026-07-12")

        dated = _root(tmp_path) / "2026-07-12" / "alice"
        assert sorted(p.name for p in dated.iterdir()) == ["location.db.gz.suspect"]
        quarantined = _gunzip_to(dated / "location.db.gz.suspect", tmp_path / "q.db")
        conn = sqlite3.connect(quarantined)
        try:
            assert conn.execute("SELECT COUNT(*) FROM places").fetchone()[0] == 0
        finally:
            conn.close()

    def test_a_same_day_quarantine_removes_both_forms_of_the_mornings_copy(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        db_backup.backup_databases(cfg, today="2026-07-12")
        dated = _root(tmp_path) / "2026-07-12"
        # The morning's run was an older release's, which wrote the plain form.
        snapshots.plain(dated, "alice/location.db")
        _empty_places(path)

        db_backup.backup_databases(cfg, today="2026-07-12")
        assert sorted(p.name for p in (dated / "alice").iterdir()) == ["location.db.gz.suspect"]

    def test_the_leftover_sweep_takes_the_compressed_staging_names(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        earlier = _root(tmp_path) / "2026-07-11"
        old = time.time() - 2 * 3600
        leftovers = [
            earlier / "framework" / ".istota.db.gz.k3x9q2a_",
            earlier / "alice" / ".location.db.gz.suspect.ab12cd34",
        ]
        kept = [earlier / "alice" / ".location.db.gz.toolongsuffix"]
        for path in leftovers + kept:
            path.write_bytes(b"partial")
            os.utime(path, (old, old))

        db_backup.backup_databases(cfg, today=FIXED_DAY)

        assert [p for p in leftovers if p.exists()] == []
        assert all(p.exists() for p in kept)
        assert snapshots.compressed(earlier, "alice/location.db").is_file()

    def test_good_relpaths_are_one_name_whichever_form(self, tmp_path):
        dated = tmp_path / "2026-07-12"
        for name in (
            "framework/istota.db.gz", "alice/location.db", "alice/feeds.db.gz.suspect",
            "alice/money.db.suspect", "alice/.health.db.gz.ab12cd34",
            # What a macOS tar adds beside each member of an export.
            "framework/._istota.db.gz", "alice/._location.db",
        ):
            (dated / name).parent.mkdir(parents=True, exist_ok=True)
            (dated / name).write_bytes(b"x")
        assert db_backup._good_db_relpaths(dated) == {"framework/istota.db", "alice/location.db"}

    def test_retention_keeps_the_newest_good_copy_whichever_form(self, tmp_path):
        """The only good copy of location is plain, in a dir past the keep
        count; every newer dir holds a compressed framework copy alone."""
        root = tmp_path / "backups"

        def _put(day: str, name: str) -> None:
            path = root / day / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")

        _put("2026-07-08", "alice/location.db")
        _put("2026-07-08", "framework/istota.db")
        _put("2026-07-09", "framework/istota.db")
        _put("2026-07-09", "alice/location.db.gz.suspect")
        _put("2026-07-10", "framework/istota.db.gz")
        _put("2026-07-11", "framework/istota.db.gz")

        db_backup._prune_old_snapshots(root, keep=2)

        assert sorted(p.name for p in root.iterdir()) == ["2026-07-08", "2026-07-10", "2026-07-11"]

    def test_a_compressed_dir_is_counted_on_the_admin_page(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")
        db_backup.backup_databases(cfg, today="2026-07-12")
        snapshots.compress_tree(_root(tmp_path) / "2026-07-11")
        assert db_backup.snapshot_count(cfg) == 2

    def test_a_count_that_cannot_be_read_is_none_and_not_zero(self, tmp_path, monkeypatch):
        cfg, _path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-11")

        def _dead(_root):
            raise OSError("Transport endpoint is not connected")

        monkeypatch.setattr(db_backup, "_dated_dirs", _dead)
        assert db_backup.snapshot_count(cfg) is None

    def test_a_killed_dry_runs_copy_is_swept_from_staging(self, tmp_path):
        cfg, _path = self._seeded(tmp_path)
        staging = cfg.db_path.parent / ".backup-staging"
        staging.mkdir()
        old = time.time() - 2 * 24 * 3600
        stale = staging / ".snapshot-abc123.db"
        fresh = staging / ".snapshot-def456.db"
        other = staging / "notes.txt"
        for path in (stale, fresh, other):
            path.write_bytes(b"x")
        for path in (stale, other):
            os.utime(path, (old, old))

        db_backup.backup_databases(cfg, today=FIXED_DAY)
        assert not stale.exists()
        assert fresh.exists() and other.exists()

    def test_a_vanished_database_is_seen_through_a_compressed_snapshot(self, tmp_path):
        cfg, path = self._seeded(tmp_path)
        db_backup.backup_databases(cfg, today="2026-07-10")
        snapshots.compressed(_root(tmp_path) / "2026-07-10", "alice/location.db")
        path.unlink()

        results = db_backup.backup_databases(cfg, today="2026-07-11")
        loc = next(r for r in results if r["label"] == "location:alice")
        assert loc["status"] == "vanished"
