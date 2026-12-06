"""Encrypted config copies: `config.toml.age` and `admins.age` beside the
sealed snapshots, the ISSUE-769 scrub on them, and the restore that opens them
(spec: encryption-audit-and-pq-hardening, Design B, stage 4).

Every seal and open here is real age through pyrage, so each one costs a
scrypt derivation (about two seconds on a fast machine). The round trip runs
the whole chain once; the other cases call `copy_config_files` alone.
"""

from __future__ import annotations

import io
import logging
import os
import sqlite3
import stat
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from istota import db
from istota.config import Config, EmailConfig, NextcloudConfig, SchedulerConfig, TalkConfig, UserConfig
from istota.maintenance import age_worker, db_backup, db_restore, workspace_restore

KEY = "4b" * 32
OTHER_KEY = "a7" * 32
DAY = "2026-11-03"
NEXT_DAY = "2026-11-04"
CREDENTIAL = "s3cret-inline-value"


def _documented_passphrase(master_key: str) -> str:
    """The recipe's derivation, written out so a change to the product's fails here."""
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=None, info=b"istota-db-backup-v1",
    ).derive(master_key.encode("utf-8")).hex()


def _open(path: Path, master_key: str = KEY) -> bytes:
    import pyrage.passphrase

    return pyrage.passphrase.decrypt(path.read_bytes(), _documented_passphrase(master_key))


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    # No secret file dates a move unless a test writes one.
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    monkeypatch.setenv("ISTOTA_SECRETS_DIR", str(secrets))
    monkeypatch.setattr(db_restore, "_daemon_running", lambda *a, **k: False)
    monkeypatch.setenv("ISTOTA_WORKSPACE_FSTYPE", "virtiofs")
    monkeypatch.delenv("ISTOTA_WORKSPACE_MARKER_REQUIRED", raising=False)
    monkeypatch.delenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", raising=False)
    monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
    monkeypatch.setattr(db_backup.os.path, "ismount", lambda p: True)


class Install:
    """A config dir and a workspace mount, as `copy_config_files` sees them."""

    def __init__(self, root: Path, monkeypatch):
        self.root = root
        self.config_dir = root / "config"
        self.config_dir.mkdir()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.admins = self.config_dir / "admins"
        self.admins.write_text("alice\n")
        monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(self.admins))
        self.write_config(inline=True)

    @property
    def config_path(self) -> Path:
        return self.config_dir / "config.toml"

    def config_text(self, *, inline: bool) -> str:
        text = (
            f'db_path = "{self.root}/data/istota.db"\n'
            f'workspace_path = "{self.workspace}"\n'
            f'workspace_mount_path = "{self.workspace}"\n'
            'bot_name = "Zed"\n'
        )
        if inline:
            text += f'\n[nextcloud]\napp_password = "{CREDENTIAL}"\n'
        return text

    def write_config(self, *, inline: bool) -> None:
        self.config_path.write_text(self.config_text(inline=inline))

    def cfg(self) -> Config:
        cfg = Config(
            db_path=self.root / "data" / "istota.db",
            nextcloud=NextcloudConfig(),
            talk=TalkConfig(),
            email=EmailConfig(),
            scheduler=SchedulerConfig(db_backup_dir=""),
            workspace_path=self.workspace,
            workspace_mount_path=self.workspace,
            module_data_dir=self.root / "local",
            users={"alice": UserConfig()},
        )
        cfg.config_path = self.config_path
        return cfg

    def copy_dir(self, day: str = DAY) -> Path:
        return self.workspace / "Backups" / "config" / day


@pytest.fixture
def install(tmp_path, monkeypatch) -> Install:
    return Install(tmp_path, monkeypatch)


class TestTheCopiesAreSealed:
    def test_with_a_master_key_both_copies_are_standard_age_and_nothing_is_plain(self, install, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)

        dated = db_backup.copy_config_files(install.cfg(), DAY)

        assert dated == install.copy_dir()
        assert sorted(p.name for p in dated.iterdir()) == ["admins.age", "config.toml.age"]
        for name in ("admins.age", "config.toml.age"):
            data = (dated / name).read_bytes()
            assert data.startswith(b"age-encryption.org/v1\n-> scrypt "), name
            assert stat.S_IMODE((dated / name).stat().st_mode) == 0o600, name
        assert CREDENTIAL.encode() not in (dated / "config.toml.age").read_bytes()
        assert _open(dated / "config.toml.age") == install.config_path.read_bytes()
        assert _open(dated / "admins.age") == b"alice\n"

    def test_the_days_plain_copies_go_when_the_sealed_ones_land(self, install, monkeypatch):
        dated = install.copy_dir()
        dated.mkdir(parents=True)
        (dated / "config.toml").write_text("from a run with no key\n")
        (dated / "admins").write_text("bob\n")
        (dated / "stack.env").write_text("COMPOSE_PROFILES=x\n")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)

        db_backup.copy_config_files(install.cfg(), DAY)

        assert sorted(p.name for p in dated.iterdir()) == ["admins.age", "config.toml.age", "stack.env"]

    def test_without_a_key_the_copies_stay_plain(self, install):
        dated = db_backup.copy_config_files(install.cfg(), DAY)

        assert sorted(p.name for p in dated.iterdir()) == ["admins", "config.toml"]

    def test_a_key_under_the_floor_writes_no_copy_at_all(self, install, monkeypatch, caplog):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", "too-short")

        with caplog.at_level(logging.ERROR):
            assert db_backup.copy_config_files(install.cfg(), DAY) is None

        assert not any(install.copy_dir().glob("*"))
        assert "too-short" not in caplog.text
        assert "config copy" in caplog.text

    @pytest.mark.parametrize("script", [
        f"raise SystemExit({age_worker.EXIT_FAILED})",
        "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
    ], ids=["failed", "killed"])
    def test_a_failed_seal_leaves_no_plaintext_behind(self, install, monkeypatch, caplog, script):
        monkeypatch.setattr(age_worker, "default_command", lambda mode, *a: [sys.executable, "-c", script])
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)

        with caplog.at_level(logging.ERROR):
            assert db_backup.copy_config_files(install.cfg(), DAY) is None

        assert [p for p in install.copy_dir().glob("*") if not p.name.startswith(".")] == []
        assert KEY not in caplog.text
        assert _documented_passphrase(KEY) not in caplog.text


class TestTheScrubOnSealedCopies:
    """ISSUE-769 on the sealed form: a credential moved to its secret file
    leaves every older day's copy, which means opening and resealing it."""

    def test_a_moved_credential_leaves_an_older_sealed_copy(self, install, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        db_backup.copy_config_files(install.cfg(), DAY)
        assert CREDENTIAL.encode() in _open(install.copy_dir() / "config.toml.age")

        install.write_config(inline=False)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)
        db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        older = install.copy_dir() / "config.toml.age"
        assert older.read_bytes().startswith(b"age-encryption.org/v1\n")
        assert stat.S_IMODE(older.stat().st_mode) == 0o600
        scrubbed = tomllib.loads(_open(older).decode())
        assert "app_password" not in scrubbed.get("nextcloud", {})
        assert scrubbed["bot_name"] == "Zed"
        assert CREDENTIAL.encode() not in _open(install.copy_dir(NEXT_DAY) / "config.toml.age")

    def test_todays_copy_is_scrubbed_before_it_is_sealed(self, install, monkeypatch):
        """The live file still holds the value inline while its secret file
        holds it too: the copy carries neither."""
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)

        db_backup.copy_config_files(install.cfg(), DAY)

        assert CREDENTIAL.encode() not in _open(install.copy_dir() / "config.toml.age")

    @pytest.fixture
    def modes(self, monkeypatch):
        """Each mode the age worker was asked for, in order."""
        real = age_worker.run
        seen = []

        def _recorded(mode, *args, **kwargs):
            seen.append(mode)
            return real(mode, *args, **kwargs)

        monkeypatch.setattr(age_worker, "run", _recorded)
        return seen

    def _secret_file(self, install, value: str, *, age_seconds: float = 0) -> Path:
        path = Path(os.environ["ISTOTA_SECRETS_DIR"]) / "istota_nextcloud_app_password"
        path.write_text(value)
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def _age(self, path: Path, seconds: float) -> None:
        stamp = time.time() - seconds
        os.utime(path, (stamp, stamp))

    def test_with_no_credential_moved_no_sealed_copy_is_opened(self, install, monkeypatch, modes):
        """Opening one costs a scrypt derivation; with no secret file holding
        a value there is nothing any copy could lose."""
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        older = install.copy_dir()
        older.mkdir(parents=True)
        (older / "config.toml.age").write_bytes(b"not age at all")

        db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        assert age_worker.OPEN not in modes
        assert (older / "config.toml.age").read_bytes() == b"not age at all"

    def test_in_steady_state_no_sealed_copy_is_opened(self, install, monkeypatch, modes):
        """A credential moved long ago, and every copy written since: each was
        scrubbed before it was sealed, so none is opened."""
        install.write_config(inline=False)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)
        self._secret_file(install, CREDENTIAL, age_seconds=7200)
        older = install.copy_dir()
        older.mkdir(parents=True)
        (older / "config.toml.age").write_bytes(b"not age at all")
        self._age(older / "config.toml.age", 3600)

        db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        assert age_worker.OPEN not in modes
        assert age_worker.SEAL in modes
        assert (older / "config.toml.age").read_bytes() == b"not age at all"

    def test_a_copy_older_than_a_newly_written_secret_file_is_scrubbed(self, install, monkeypatch, modes):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        db_backup.copy_config_files(install.cfg(), DAY)
        older = install.copy_dir() / "config.toml.age"
        assert CREDENTIAL.encode() in _open(older)
        self._age(older, 3600)

        install.write_config(inline=False)
        self._secret_file(install, CREDENTIAL)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)
        modes.clear()
        db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        assert modes.count(age_worker.OPEN) == 1
        assert CREDENTIAL.encode() not in _open(older)
        assert tomllib.loads(_open(older).decode())["bot_name"] == "Zed"

        # Resealed after the move, so the next run leaves it.
        modes.clear()
        db_backup.copy_config_files(install.cfg(), NEXT_DAY)
        assert age_worker.OPEN not in modes

    def test_a_copy_opened_and_found_clean_is_not_opened_again(self, install, monkeypatch, modes):
        install.write_config(inline=False)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        db_backup.copy_config_files(install.cfg(), DAY)
        older = install.copy_dir() / "config.toml.age"
        sealed_bytes = older.read_bytes()
        self._age(older, 3600)
        self._secret_file(install, CREDENTIAL)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)

        modes.clear()
        db_backup.copy_config_files(install.cfg(), NEXT_DAY)
        assert modes.count(age_worker.OPEN) == 1
        assert older.read_bytes() == sealed_bytes

        modes.clear()
        db_backup.copy_config_files(install.cfg(), NEXT_DAY)
        assert age_worker.OPEN not in modes

    def test_a_copy_under_another_key_is_left_and_the_run_goes_on(self, install, monkeypatch, caplog):
        import pyrage.passphrase

        older = install.copy_dir()
        older.mkdir(parents=True)
        foreign = pyrage.passphrase.encrypt(
            install.config_path.read_bytes(), _documented_passphrase(OTHER_KEY))
        (older / "config.toml.age").write_bytes(foreign)
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)

        with caplog.at_level(logging.WARNING):
            dated = db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        assert dated == install.copy_dir(NEXT_DAY)
        assert (older / "config.toml.age").read_bytes() == foreign
        assert "scrub" in caplog.text
        assert KEY not in caplog.text

    def test_an_older_plain_copy_is_still_scrubbed_in_place(self, install, monkeypatch):
        older = install.copy_dir()
        older.mkdir(parents=True)
        (older / "config.toml").write_text(install.config_text(inline=True))
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)

        db_backup.copy_config_files(install.cfg(), NEXT_DAY)

        assert CREDENTIAL not in (older / "config.toml").read_text()


class TestTheRoundTrip:
    """Encrypt, scrub, restore: the stage's witness. A backup with an inline
    credential, a later one after the credential moved to its file, then the
    VM is lost and `restore-workspace` takes the older day back with the key
    on stdin."""

    def test_the_restored_config_is_the_scrubbed_one_and_the_databases_open(self, install, monkeypatch):
        scratch = install.root / "tmp"
        scratch.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch))
        cfg = install.cfg()
        cfg.db_path.parent.mkdir(parents=True)
        db.init_db(cfg.db_path)
        with db.get_db(cfg.db_path) as conn:
            db.create_task(conn, prompt="one", user_id="alice")
        monkeypatch.setenv("ISTOTA_SECRET_KEY", KEY)
        results = db_backup.backup_databases(cfg, today=DAY, record_last_run=False)
        assert {r["status"] for r in results} <= {"ok", "skip_missing"}, results

        install.write_config(inline=False)
        monkeypatch.setenv("ISTOTA_NEXTCLOUD_APP_PASSWORD", CREDENTIAL)
        db_backup.backup_databases(cfg, today=NEXT_DAY, record_last_run=False)
        monkeypatch.delenv("ISTOTA_SECRET_KEY")
        monkeypatch.delenv("ISTOTA_NEXTCLOUD_APP_PASSWORD")

        older = install.copy_dir()
        assert sorted(p.name for p in older.iterdir()) == ["admins.age", "config.toml.age"]
        for path in install.workspace.rglob("*"):
            if path.is_file():
                assert CREDENTIAL.encode() not in path.read_bytes(), path

        data = install.root / "new-vm"
        config_dir = data / "config"
        config_dir.mkdir(parents=True)
        os.rename(install.root / "data", install.root / "old-data")
        out, err = io.StringIO(), io.StringIO()
        rc = workspace_restore.main(
            ["--workspace", str(install.workspace), "--config-dir", str(config_dir),
             "--data-dir", str(data), "--date", DAY],
            stdin=io.StringIO(KEY + "\n"), out=out, err=err,
        )

        assert rc == 0, out.getvalue() + err.getvalue()
        restored = config_dir / "config.toml"
        assert restored.read_bytes() == _open(older / "config.toml.age")
        assert CREDENTIAL not in restored.read_text()
        assert tomllib.loads(restored.read_text())["bot_name"] == "Zed"
        assert (config_dir / "admins").read_text() == "alice\n"
        for name in ("config.toml", "admins"):
            assert stat.S_IMODE((config_dir / name).stat().st_mode) == 0o600, name
        assert list(scratch.iterdir()) == []
        conn = sqlite3.connect(install.root / "data" / "istota.db")
        try:
            assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        finally:
            conn.close()


class TestRestoreReadsTheSealedCopy:
    """`config_copy_dir` and the restore's checks on the sealed form, against
    copies planted by hand, so each case costs one seal or none."""

    def _plant(self, workspace: Path, day: str, master_key: str, text: str) -> Path:
        import pyrage.passphrase

        dated = workspace / "Backups" / "config" / day
        dated.mkdir(parents=True)
        (dated / "config.toml.age").write_bytes(
            pyrage.passphrase.encrypt(text.encode(), _documented_passphrase(master_key)))
        return dated

    def test_a_dated_dir_with_only_the_sealed_form_is_a_copy(self, tmp_path):
        dated = tmp_path / "Backups" / "config" / DAY
        dated.mkdir(parents=True)
        (dated / "config.toml.age").write_bytes(b"x")
        assert workspace_restore.config_copy_dir(tmp_path, None) == dated
        assert workspace_restore.config_copy_dir(tmp_path, DAY) == dated

    @pytest.mark.parametrize("newest", ["config.toml.age", "config.toml"])
    def test_with_both_forms_the_later_write_wins(self, tmp_path, newest):
        dated = tmp_path / DAY
        dated.mkdir()
        stamp = 1_700_000_000
        for name, offset in (("config.toml.age", 0), ("config.toml", 0)):
            path = dated / name
            path.write_bytes(b"x")
            os.utime(path, (stamp + offset, stamp + offset))
        os.utime(dated / newest, (stamp + 100, stamp + 100))
        assert db_backup.config_copy_file(dated, "config.toml") == dated / newest
        assert db_backup.config_copy_file(dated, "admins") is None

    def test_a_different_key_is_refused_naming_the_copy_with_nothing_written(self, tmp_path):
        workspace = tmp_path / "workspace"
        data = tmp_path / "data"
        config_dir = data / "config"
        config_dir.mkdir(parents=True)
        self._plant(workspace, DAY, KEY, f'db_path = "{data}/istota.db"\n')
        out, err = io.StringIO(), io.StringIO()

        rc = workspace_restore.main(
            ["--workspace", str(workspace), "--config-dir", str(config_dir), "--data-dir", str(data)],
            stdin=io.StringIO(OTHER_KEY + "\n"), out=out, err=err,
        )

        assert rc == 1, out.getvalue() + err.getvalue()
        assert "config.toml.age" in err.getvalue()
        assert "another master key" in err.getvalue()
        assert _documented_passphrase(OTHER_KEY) not in err.getvalue()
        assert not (data / ".secret_key").exists()
        assert list(config_dir.iterdir()) == []
