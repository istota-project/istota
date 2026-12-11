"""Tests for the module-DB relocation migrator (mount -> local disk, WAL flip)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from istota.maintenance import db_relocate
from istota.config import Config, UserConfig


def _config(tmp_path: Path) -> Config:
    mount = tmp_path / "mount"
    mount.mkdir(exist_ok=True)
    return Config(
        workspace_path=mount,
        module_data_dir=tmp_path / "local",
        users={"alice": UserConfig()},
        bot_name="Istota",
        db_path=tmp_path / "istota.db",
    )


def _make_legacy_delete_db(config: Config, user_id: str, module: str) -> Path:
    """Create an old-style DELETE-mode DB at the on-mount legacy path."""
    old = db_relocate.legacy_db_path(config, user_id, module)
    old.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(old)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("CREATE TABLE marker (id INTEGER)")
    conn.execute("INSERT INTO marker (id) VALUES (42)")
    conn.commit()
    conn.close()
    return old


def _journal_mode(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA journal_mode").fetchone()[0].lower()
    finally:
        conn.close()


class TestRelocateModule:
    def test_no_source_when_nothing_on_mount(self, tmp_path):
        cfg = _config(tmp_path)
        r = db_relocate.relocate_module(cfg, "alice", "location")
        assert r["status"] == "no_source"
        assert not cfg.module_db_path("alice", "location").exists()

    def test_migrates_and_flips_to_wal(self, tmp_path):
        cfg = _config(tmp_path)
        old = _make_legacy_delete_db(cfg, "alice", "location")

        r = db_relocate.relocate_module(cfg, "alice", "location")
        assert r["status"] == "migrated"

        new = cfg.module_db_path("alice", "location")
        assert new.exists()
        assert _journal_mode(new) == "wal"

        # Data survived the copy.
        conn = sqlite3.connect(new)
        try:
            assert conn.execute("SELECT id FROM marker").fetchone()[0] == 42
        finally:
            conn.close()

        # Old file archived, not left in place.
        assert not old.exists()
        assert list(old.parent.glob("location.db.migrated-*"))

    def test_skips_when_destination_already_has_data(self, tmp_path):
        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", "location")
        first = db_relocate.relocate_module(cfg, "alice", "location")
        assert first["status"] == "migrated"

        # A second legacy file must NOT clobber a destination that holds data.
        _make_legacy_delete_db(cfg, "alice", "location")
        second = db_relocate.relocate_module(cfg, "alice", "location")
        assert second["status"] == "skip_dest_has_data"
        # destination data preserved
        new = cfg.module_db_path("alice", "location")
        conn = sqlite3.connect(new)
        try:
            assert conn.execute("SELECT id FROM marker").fetchone()[0] == 42
        finally:
            conn.close()

    def test_replaces_empty_premature_destination(self, tmp_path):
        """The exact ISSUE-156 rollout failure: a service auto-created an empty
        DB at the destination before relocation ran. The migrator must back it
        up and restore the real data from the mount, not silently skip."""
        from istota.location.db import init_db as loc_init

        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", "location")  # source has marker row 42
        new = cfg.module_db_path(_cfg_user := "alice", "location")
        loc_init(new)  # empty schema-only DB, as a prematurely-started service would create
        assert db_relocate._data_row_count(new) == 0

        r = db_relocate.relocate_module(cfg, "alice", "location")
        assert r["status"] == "migrated_over_empty"
        assert r.get("replaced_empty") is True

        # Real data restored, WAL, and the empty dest backed up (not deleted).
        assert _journal_mode(new) == "wal"
        conn = sqlite3.connect(new)
        try:
            assert conn.execute("SELECT id FROM marker").fetchone()[0] == 42
        finally:
            conn.close()
        assert list(new.parent.glob("location.db.premature-*"))

    def test_dry_run_moves_nothing(self, tmp_path):
        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", "location")
        r = db_relocate.relocate_module(cfg, "alice", "location", dry_run=True)
        assert r["status"] == "would_migrate"
        assert not cfg.module_db_path("alice", "location").exists()

    def test_dry_run_over_empty_destination_reports_without_moving(self, tmp_path):
        from istota.location.db import init_db as loc_init

        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", "location")
        new = cfg.module_db_path("alice", "location")
        loc_init(new)

        r = db_relocate.relocate_module(cfg, "alice", "location", dry_run=True)
        assert r["status"] == "would_migrate_over_empty"
        # nothing renamed aside, dest still empty
        assert not list(new.parent.glob("location.db.premature-*"))
        assert db_relocate._data_row_count(new) == 0


class TestRelocateAll:
    def test_sweep_reports_every_user_module(self, tmp_path):
        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", "health")

        results = db_relocate.relocate_all(cfg)
        # one row per user x module
        assert len(results) == len(db_relocate.MODULES)
        by_module = {r["module"]: r["status"] for r in results}
        assert by_module["health"] == "migrated"
        assert by_module["feeds"] == "no_source"


def _fresh_init_funcs() -> dict:
    """The real init for the framework DB and every module the backup covers."""
    import importlib

    from istota import db
    from istota.maintenance import db_backup

    funcs = {"framework": db.init_db}
    for module in db_backup.MODULES:
        funcs[module] = importlib.import_module(f"istota.{module}.db").init_db
    return funcs


class TestAFreshDatabaseCountsAsEmpty:
    """ISSUE-1144: "empty" is what a fresh init_db leaves, not zero rows."""

    @pytest.mark.parametrize("name", sorted(_fresh_init_funcs()))
    def test_fresh_init_counts_zero(self, tmp_path, name):
        path = tmp_path / f"{name}.db"
        _fresh_init_funcs()[name](path)
        assert db_relocate._data_row_count(path) == 0

    def test_shadow_tables_of_an_unloaded_virtual_table_do_not_count(self, tmp_path):
        # sqlite-vec writes rows into its shadow tables when the table is made.
        path = tmp_path / "x.db"
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE chunks_vec_info (key TEXT, value TEXT)")
            conn.execute("INSERT INTO chunks_vec_info VALUES ('version', '1')")
            conn.execute("PRAGMA writable_schema=ON")
            conn.execute(
                "INSERT INTO sqlite_master (type, name, tbl_name, rootpage, sql) VALUES "
                "('table', 'chunks_vec', 'chunks_vec', 0, "
                "'CREATE VIRTUAL TABLE chunks_vec USING vec0(chunk_id INTEGER PRIMARY KEY)')"
            )
            conn.commit()
        finally:
            conn.close()
        assert db_relocate._data_row_count(path) == 0

    def test_a_user_row_still_counts(self, tmp_path):
        from istota.feeds.db import init_db as feeds_init

        path = tmp_path / "feeds.db"
        feeds_init(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "INSERT INTO feed_entries (feed_id, guid, title, content_text, fetched_at) "
                "VALUES (1, 'g', 't', 'body', 0)"
            )
            conn.commit()
        finally:
            conn.close()
        assert db_relocate._data_row_count(path) == 1

    def test_classifications_from_before_the_source_column_count_as_data(self, tmp_path):
        path = tmp_path / "money.db"
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "CREATE TABLE portfolio_classifications "
                "(symbol_norm TEXT PRIMARY KEY, asset_class TEXT NOT NULL)"
            )
            conn.execute("INSERT INTO portfolio_classifications VALUES ('VTI', 'equity')")
            conn.commit()
        finally:
            conn.close()
        assert db_relocate._data_row_count(path) == 1

    def test_a_users_own_classification_counts(self, tmp_path):
        from istota.money.db import init_db as money_init

        path = tmp_path / "money.db"
        money_init(path)
        conn = sqlite3.connect(path)
        try:
            conn.execute(
                "UPDATE portfolio_classifications SET source = 'user' "
                "WHERE rowid = (SELECT min(rowid) FROM portfolio_classifications)"
            )
            conn.commit()
        finally:
            conn.close()
        assert db_relocate._data_row_count(path) == 1

    @pytest.mark.parametrize("module", ["feeds", "money"])
    def test_replaces_a_premature_destination_holding_only_init_rows(self, tmp_path, module):
        cfg = _config(tmp_path)
        _make_legacy_delete_db(cfg, "alice", module)
        new = cfg.module_db_path("alice", module)
        new.parent.mkdir(parents=True, exist_ok=True)
        _fresh_init_funcs()[module](new)

        r = db_relocate.relocate_module(cfg, "alice", module)
        assert r["status"] == "migrated_over_empty", r
