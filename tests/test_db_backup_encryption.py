"""Encrypted database snapshots: `<rel>.gz.age` under a passphrase derived from
the master key (spec: encryption-audit-and-pq-hardening, Design B).

Every encryption and decryption here is real age through pyrage, so each one
costs a scrypt derivation (about two seconds and up to a GiB on a fast
machine). The tests that only need a file's name or its mtime write bytes that
are not age at all.
"""

from __future__ import annotations

import gzip
import io
import logging
import os
import sqlite3
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from istota import db
from istota.config import Config, EmailConfig, NextcloudConfig, SchedulerConfig, TalkConfig, UserConfig
from istota.credentials.store import SecretKeyTooWeakError
from istota.maintenance import db_backup, db_restore

KEY = "3c" * 32
OTHER_KEY = "9d" * 32
DAY = "2026-11-02"
OLDER = "2026-11-01"
FRAMEWORK = "framework/istota.db"


def _documented_passphrase(master_key: str) -> str:
    """The derivation the spec and the recovery recipe state, written out here
    rather than imported, so a change to the product's is a failing test."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"istota-db-backup-v1",
    ).derive(master_key.encode("utf-8")).hex()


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


def _with_tasks(cfg: Config, count: int) -> None:
    db.init_db(cfg.db_path)
    with db.get_db(cfg.db_path) as conn:
        for n in range(count):
            db.create_task(conn, prompt=f"task {n}", user_id="alice")


def _tasks_in(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _no_daemon(monkeypatch):
    monkeypatch.setattr(db_restore, "_daemon_running", lambda *a, **k: False)


@pytest.fixture(scope="module")
def sealed_framework(tmp_path_factory) -> bytes:
    """One framework snapshot with three tasks, sealed under KEY: the bytes a
    run with a master key uploads. Built once per worker, since each seal costs
    a scrypt derivation."""
    import pyrage.passphrase

    root = tmp_path_factory.mktemp("sealed")
    path = root / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        for n in range(3):
            db.create_task(conn, prompt=f"task {n}", user_id="alice")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()
    packed = gzip.compress(path.read_bytes())
    return pyrage.passphrase.encrypt(packed, _documented_passphrase(KEY))


def _plant(dated: Path, rel: str, data: bytes) -> Path:
    path = dated / (rel + ".gz.age")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class TestThePassphrase:
    def test_none_without_a_master_key(self, monkeypatch):
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        assert db_backup.backup_passphrase() is None
        assert db_backup.backup_passphrase("") is None

    def test_derived_by_the_documented_formula(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", f"  {KEY}\n")
        assert db_backup.backup_passphrase() == _documented_passphrase(KEY)
        assert db_backup.backup_passphrase(OTHER_KEY) == _documented_passphrase(OTHER_KEY)

    def test_it_is_not_the_key_and_not_the_stores_fernet_key(self, monkeypatch):
        from istota.credentials.store import _derive_fernet_key

        passphrase = db_backup.backup_passphrase(KEY)
        assert passphrase != KEY
        assert passphrase.encode() != _derive_fernet_key(KEY)

    def test_a_key_under_the_floor_is_refused_not_used(self, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "short")
        with pytest.raises(SecretKeyTooWeakError):
            db_backup.backup_passphrase()


class TestARunWithAMasterKey:
    def test_the_snapshot_round_trips_and_is_standard_age(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        cfg = _config(tmp_path)
        _with_tasks(cfg, 2)

        results = db_backup.backup_databases(cfg, today=DAY)

        assert {r["label"]: r["status"] for r in results}["framework"] == "ok"
        dated = tmp_path / "backups" / DAY
        sealed = dated / "framework" / "istota.db.gz.age"
        assert sealed.is_file()
        assert not (dated / "framework" / "istota.db.gz").exists()
        assert not (dated / FRAMEWORK).exists()
        assert sealed.stat().st_mode & 0o777 == 0o600
        data = sealed.read_bytes()
        assert data.startswith(b"age-encryption.org/v1\n-> scrypt ")
        assert b"SQLite format 3" not in data
        # What the stock `age -d` with the derived passphrase gives back: the gzip stream.
        import pyrage.passphrase

        inner = pyrage.passphrase.decrypt(data, _documented_passphrase(KEY))
        assert gzip.decompress(inner).startswith(b"SQLite format 3\x00")

        local = db_backup.plain_copy(sealed, tmp_path, key=db_backup.backup_passphrase())
        try:
            assert _tasks_in(local) == 2
        finally:
            local.unlink()
        manifest = db_backup._read_manifest(dated)
        assert manifest is not None and manifest[FRAMEWORK] > 0
        assert db_backup.snapshot_file(dated, FRAMEWORK) == sealed
        assert FRAMEWORK in db_backup._good_db_relpaths(dated)

    def test_the_days_older_forms_go_when_the_sealed_one_lands(self, tmp_path, monkeypatch):
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)
        dated = tmp_path / "backups" / DAY
        (dated / "framework").mkdir(parents=True)
        (dated / FRAMEWORK).write_bytes(b"plain from an older release")
        (dated / (FRAMEWORK + ".gz")).write_bytes(b"gz from a run with no key")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)

        db_backup.backup_databases(cfg, today=DAY)

        assert sorted(p.name for p in (dated / "framework").iterdir()) == ["istota.db.gz.age"]

    def test_a_failed_seal_fails_that_database_and_uploads_nothing(self, tmp_path, monkeypatch, caplog):
        from istota.maintenance import age_worker

        real = age_worker.default_command
        calls = []

        def _first_fails(mode, *args):
            calls.append(mode)
            if len(calls) == 1:
                return [sys.executable, "-c", f"raise SystemExit({age_worker.EXIT_FAILED})"]
            return real(mode, *args)

        monkeypatch.setattr(age_worker, "default_command", _first_fails)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)
        from istota.location.db import init_db as init_location

        init_location(cfg.module_db_path("alice", "location"))

        with caplog.at_level(logging.ERROR):
            results = db_backup.backup_databases(cfg, today=DAY)

        by_label = {r["label"]: r["status"] for r in results}
        assert by_label["framework"] == "error"
        assert by_label["location:alice"] == "ok"
        dated = tmp_path / "backups" / DAY
        assert not list(dated.glob("framework/*istota.db*"))
        assert (dated / "alice" / "location.db.gz.age").is_file()
        assert "framework" in caplog.text
        assert KEY not in caplog.text
        assert db_backup.backup_passphrase(KEY) not in caplog.text

    def test_a_key_under_the_floor_fails_every_database_rather_than_writing_plaintext(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "too-short")
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)

        results = db_backup.backup_databases(cfg, today=DAY)

        assert [r["status"] for r in results if r["label"] == "framework"] == ["error"]
        dated = tmp_path / "backups" / DAY
        assert not any(p.is_file() and ".db" in p.name for p in dated.rglob("*"))

    def test_without_a_key_the_snapshot_stays_gzip(self, tmp_path, monkeypatch):
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)

        db_backup.backup_databases(cfg, today=DAY)

        dated = tmp_path / "backups" / DAY
        assert (dated / (FRAMEWORK + ".gz")).is_file()
        assert not (dated / (FRAMEWORK + ".gz.age")).exists()


class TestReadingASealedSnapshot:
    def test_without_a_key_the_error_names_the_master_key(self, tmp_path, sealed_framework):
        sealed = _plant(tmp_path / DAY, FRAMEWORK, sealed_framework)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with pytest.raises(db_backup.SnapshotKeyMissing) as raised:
            db_backup.plain_copy(sealed, scratch)
        assert isinstance(raised.value, OSError)
        assert "master key" in str(raised.value)
        assert list(scratch.iterdir()) == []

    def test_the_wrong_key_reads_as_unreadable(self, tmp_path, sealed_framework):
        sealed = _plant(tmp_path / DAY, FRAMEWORK, sealed_framework)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with pytest.raises(db_backup.SnapshotUnreadable) as raised:
            db_backup.plain_copy(sealed, scratch, key=_documented_passphrase(OTHER_KEY))
        assert isinstance(raised.value, OSError)
        assert _documented_passphrase(OTHER_KEY) not in str(raised.value)
        assert list(scratch.iterdir()) == []

    def test_a_truncated_upload_reads_as_unreadable(self, tmp_path, sealed_framework):
        sealed = _plant(tmp_path / DAY, FRAMEWORK, sealed_framework[: len(sealed_framework) // 2])
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with pytest.raises(db_backup.SnapshotUnreadable):
            db_backup.plain_copy(sealed, scratch, key=_documented_passphrase(KEY))
        assert list(scratch.iterdir()) == []

    def test_plain_snapshot_hands_sqlite_a_decrypted_copy(self, tmp_path, sealed_framework):
        sealed = _plant(tmp_path / DAY, FRAMEWORK, sealed_framework)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        with db_backup.plain_snapshot(sealed, scratch, key=_documented_passphrase(KEY)) as local:
            assert _tasks_in(local) == 3
        assert list(scratch.iterdir()) == []


class TestTheAgeWorkRunsInAChild:
    """pyrage holds the GIL for a whole scrypt derivation and allocates 1 GiB
    for it, so neither seal nor open may run in the process that called it."""

    @pytest.fixture
    def modes(self, monkeypatch):
        from istota.maintenance import age_worker

        real = age_worker.default_command
        seen = []

        def _recorded(mode, *args):
            seen.append(mode)
            return real(mode, *args)

        monkeypatch.setattr(age_worker, "default_command", _recorded)
        return seen

    @pytest.fixture
    def no_pyrage_here(self, monkeypatch):
        import pyrage.passphrase

        def _called(*args):
            raise AssertionError("pyrage ran in the calling process")

        monkeypatch.setattr(pyrage.passphrase, "encrypt", _called)
        monkeypatch.setattr(pyrage.passphrase, "decrypt", _called)

    def test_a_seal_and_an_open_each_spawn_the_worker(self, tmp_path, monkeypatch, modes, no_pyrage_here):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        cfg = _config(tmp_path)
        _with_tasks(cfg, 2)

        results = db_backup.backup_databases(cfg, today=DAY)

        assert {r["label"]: r["status"] for r in results}["framework"] == "ok"
        assert modes == ["seal"]
        sealed = tmp_path / "backups" / DAY / (FRAMEWORK + ".gz.age")
        local = db_backup.plain_copy(sealed, tmp_path, key=db_backup.backup_passphrase())
        try:
            assert _tasks_in(local) == 2
        finally:
            local.unlink()
        assert modes == ["seal", "open"]

    def _crashing(self, monkeypatch, script: str) -> None:
        from istota.maintenance import age_worker

        monkeypatch.setattr(age_worker, "default_command", lambda mode, *a: [sys.executable, "-c", script])

    def test_a_child_killed_mid_seal_fails_the_database_and_uploads_nothing(self, tmp_path, monkeypatch):
        self._crashing(monkeypatch, "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)

        results = db_backup.backup_databases(cfg, today=DAY)

        framework = next(r for r in results if r["label"] == "framework")
        assert framework["status"] == "error"
        assert "killed" in framework["error"]
        assert not list((tmp_path / "backups" / DAY).rglob("*istota.db*"))

    @pytest.mark.parametrize("script", [
        "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
        "raise SystemExit(4)",
        # Part of a gzip stream, then killed: what a child dying mid-answer leaves.
        "import os, signal, sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'\\x1f\\x8b\\x08\\x00');"
        " sys.stdout.flush(); os.kill(os.getpid(), signal.SIGKILL)",
    ], ids=["killed", "failed", "killed-mid-answer"])
    def test_a_child_that_fails_an_open_reads_as_unreadable(self, tmp_path, monkeypatch, sealed_framework, script):
        sealed = _plant(tmp_path / DAY, FRAMEWORK, sealed_framework)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        self._crashing(monkeypatch, script)

        with pytest.raises(db_backup.SnapshotUnreadable):
            db_backup.plain_copy(sealed, scratch, key=_documented_passphrase(KEY))
        assert list(scratch.iterdir()) == []


class TestThreeFormsInOneDay:
    @pytest.mark.parametrize("newest", [".gz.age", ".gz", ""])
    def test_the_later_write_wins(self, tmp_path, newest):
        dated = tmp_path / DAY
        (dated / "framework").mkdir(parents=True)
        stamp = 1_700_000_000
        for n, suffix in enumerate(s for s in (".gz.age", ".gz", "") if s != newest):
            path = dated / (FRAMEWORK + suffix)
            path.write_bytes(b"x")
            os.utime(path, (stamp + n, stamp + n))
        winner = dated / (FRAMEWORK + newest)
        winner.write_bytes(b"x")
        os.utime(winner, (stamp + 100, stamp + 100))

        assert db_backup.snapshot_file(dated, FRAMEWORK) == winner
        assert db_backup._good_db_relpaths(dated) == {FRAMEWORK}

    def test_a_quarantined_sealed_copy_is_not_a_snapshot(self, tmp_path):
        dated = tmp_path / DAY
        (dated / "framework").mkdir(parents=True)
        (dated / (FRAMEWORK + ".gz.age.suspect")).write_bytes(b"x")
        assert db_backup.snapshot_file(dated, FRAMEWORK) is None
        assert db_backup._good_db_relpaths(dated) == set()

    def test_a_sealed_uploads_staging_name_is_swept(self):
        assert db_backup._UPLOAD_STAGING_RE.match(".istota.db.gz.age.ab12cd_3")
        assert db_backup._UPLOAD_STAGING_RE.match(".istota.db.gz.age.suspect.ab12cd_3")


class TestRestore:
    def _two_days(self, tmp_path, monkeypatch) -> Config:
        """OLDER backed up with no key (one task), DAY with KEY (two tasks)."""
        cfg = _config(tmp_path)
        _with_tasks(cfg, 1)
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        db_backup.backup_databases(cfg, today=OLDER)
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="another", user_id="alice")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        db_backup.backup_databases(cfg, today=DAY)
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        cfg.db_path.unlink()
        return cfg

    def test_the_right_key_restores_the_newest(self, tmp_path, monkeypatch):
        cfg = self._two_days(tmp_path, monkeypatch)
        result = db_restore.restore_database(cfg, label="framework", key=_documented_passphrase(KEY))
        assert result["status"] == "restored", result
        assert result["date"] == DAY
        assert _tasks_in(cfg.db_path) == 2
        assert "skipped" not in result

    def test_the_wrong_key_falls_back_to_an_older_snapshot_and_says_so(self, tmp_path, monkeypatch):
        cfg = self._two_days(tmp_path, monkeypatch)
        result = db_restore.restore_database(cfg, label="framework", key=_documented_passphrase(OTHER_KEY))
        assert result["status"] == "restored", result
        assert result["date"] == OLDER
        assert _tasks_in(cfg.db_path) == 1
        assert [s["date"] for s in result["skipped"]] == [DAY]

    def test_with_a_date_the_wrong_key_is_an_error_and_nothing_moves(self, tmp_path, monkeypatch):
        cfg = self._two_days(tmp_path, monkeypatch)
        result = db_restore.restore_database(
            cfg, label="framework", date=DAY, key=_documented_passphrase(OTHER_KEY))
        assert result["status"] == "error"
        assert result["date"] == DAY
        assert not cfg.db_path.exists()
        assert [p.name for p in cfg.db_path.parent.iterdir() if p.name.startswith(".snapshot-")] == []

    def test_no_key_is_an_error_naming_the_master_key_not_a_fallback(self, tmp_path, monkeypatch):
        cfg = self._two_days(tmp_path, monkeypatch)
        result = db_restore.restore_database(cfg, label="framework")
        assert result["status"] == "error"
        assert result["date"] == DAY
        assert "master key" in result["error"]
        assert not cfg.db_path.exists()

    def test_the_cli_reads_the_key_from_the_environment(self, tmp_path, monkeypatch, capsys):
        cfg = self._two_days(tmp_path, monkeypatch)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        monkeypatch.setattr("istota.config.load_config", lambda *a, **k: cfg)
        monkeypatch.setattr("sys.argv", ["db_restore", "--framework"])
        assert db_restore.main() == 0, capsys.readouterr()
        assert _tasks_in(cfg.db_path) == 2


class TestTheWorkspaceRestore:
    """`istota migrate restore-workspace` with the master key on stdin reads a
    sealed snapshot; a different key is a refusal with nothing written."""

    def _backed_up(self, tmp_path, monkeypatch, *, config_key: str = KEY):
        import pyrage.passphrase

        from istota.config import load_config

        workspace = tmp_path / "workspace"
        data = tmp_path / "data"
        config_dir = data / "config"
        config_dir.mkdir(parents=True)
        workspace.mkdir()
        config_text = f'db_path = "{data}/db/istota.db"\nworkspace_path = "{workspace}"\n'
        (config_dir / "config.toml").write_text(config_text)
        cfg = load_config(config_dir / "config.toml")
        Path(cfg.db_path).parent.mkdir(parents=True)
        _with_tasks(cfg, 2)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        results = db_backup.backup_databases(cfg, today=DAY, record_last_run=False)
        assert {r["status"] for r in results} <= {"ok", "skip_missing"}, results
        monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
        copy = workspace / "Backups" / "config" / DAY
        copy.mkdir(parents=True)
        for name, text in (("config.toml", config_text), ("admins", "alice\n")):
            (copy / f"{name}.age").write_bytes(
                pyrage.passphrase.encrypt(text.encode(), _documented_passphrase(config_key)))
        import shutil

        shutil.rmtree(data)
        config_dir.mkdir(parents=True)
        return workspace, data, config_dir

    def _restore(self, workspace, data, config_dir, key):
        from istota.maintenance import workspace_restore

        out, err = io.StringIO(), io.StringIO()
        rc = workspace_restore.main(
            ["--workspace", str(workspace), "--config-dir", str(config_dir), "--data-dir", str(data)],
            stdin=io.StringIO(key + "\n"), out=out, err=err,
        )
        return rc, out.getvalue(), err.getvalue()

    def test_the_key_on_stdin_opens_the_snapshot(self, tmp_path, monkeypatch):
        workspace, data, config_dir = self._backed_up(tmp_path, monkeypatch)
        rc, out, err = self._restore(workspace, data, config_dir, KEY)
        assert rc == 0, out + err
        assert _tasks_in(data / "db" / "istota.db") == 2

    def test_a_different_key_is_refused_with_nothing_written(self, tmp_path, monkeypatch):
        # The config opens, so it is the snapshot that is refused.
        workspace, data, config_dir = self._backed_up(tmp_path, monkeypatch, config_key=OTHER_KEY)
        rc, out, err = self._restore(workspace, data, config_dir, OTHER_KEY)
        assert rc == 1, out + err
        assert "cannot be read" in err
        assert not (data / ".secret_key").exists()
        assert not (config_dir / "config.toml").exists()
