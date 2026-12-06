"""The encryption posture checks: the master key's form, backups with no key,
unsealed Google OAuth rows and plaintext key file modes.

`docs/reference/encryption.md` is the inventory these answer for. Inline
credentials in `config.toml` are `security.inline_credentials`, tested in
`test_doctor_inline_credentials.py`.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from pathlib import Path

import pytest

from istota import doctor
from istota.config import Config, SchedulerConfig

HEX_KEY = "5e" * 32
PASSPHRASE = "correct horse battery staple sentinel"


def _serialized(result) -> str:
    return json.dumps(dataclasses.asdict(result))


def _by_name(results):
    return {result.name: result for result in results}


@pytest.fixture(autouse=True)
def _daemon_env(monkeypatch):
    for name in ("ISTOTA_SECRET_KEY", "ISTOTA_TASK_ID", "ISTOTA_SANDBOXED"):
        monkeypatch.delenv(name, raising=False)


class TestTheMasterKeysForm:
    NAME = "security.secret_key"

    def _run(self, config):
        return _by_name(doctor.run_checks(config, only=(self.NAME,)))[self.NAME]

    def test_the_documented_form_is_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", HEX_KEY)
        assert self._run(Config(db_path=tmp_path / "istota.db")).status == doctor.OK

    def test_upper_case_hex_is_the_documented_form_too(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", HEX_KEY.upper())
        assert self._run(Config(db_path=tmp_path / "istota.db")).status == doctor.OK

    @pytest.mark.parametrize("key", [PASSPHRASE, "a" * 40, HEX_KEY + "00"])
    def test_a_key_past_the_floor_in_another_form_warns(self, tmp_path, monkeypatch, key):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", key)
        result = self._run(Config(db_path=tmp_path / "istota.db"))
        assert result.status == doctor.WARN
        assert "64" in result.detail
        assert str(len(key)) in result.detail
        assert result.remedy
        serialized = _serialized(result)
        assert key not in serialized
        assert key[:8] not in serialized

    def test_the_env_file_arm_checks_the_form_too(self, tmp_path):
        from istota.config import WebConfig

        config_path = tmp_path / "config.toml"
        config_path.write_text("")
        (tmp_path / "istota.env").write_text(f"ISTOTA_SECRET_KEY={PASSPHRASE}\n")
        config = Config(config_path=config_path, db_path=tmp_path / "istota.db",
                        web=WebConfig(auth="none"))
        result = self._run(config)
        assert result.status == doctor.WARN
        assert "istota.env" in result.detail
        assert PASSPHRASE not in _serialized(result)


class TestBackupsWithNoKey:
    NAME = "security.secret_key"

    def _config(self, tmp_path, *, backups: bool) -> Config:
        db_path = tmp_path / "db" / "istota.db"
        db_path.parent.mkdir()
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE secrets (id INTEGER PRIMARY KEY, encrypted_value BLOB)")
        conn.commit()
        conn.close()
        return Config(
            db_path=db_path,
            workspace_path=tmp_path / "workspace",
            scheduler=SchedulerConfig(db_backup_enabled=backups),
        )

    def _run(self, config):
        return _by_name(doctor.run_checks(config, only=(self.NAME,)))[self.NAME]

    def test_backups_on_and_no_key_says_snapshots_leave_unencrypted(self, tmp_path):
        result = self._run(self._config(tmp_path, backups=True))
        assert result.status == doctor.WARN
        assert "snapshot" in result.detail
        assert "unencrypted" in result.detail

    def test_backups_off_says_nothing_about_them(self, tmp_path):
        result = self._run(self._config(tmp_path, backups=False))
        assert result.status == doctor.WARN
        assert "snapshot" not in result.detail

    def test_a_key_present_says_nothing_about_backups(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ISTOTA_SECRET_KEY", HEX_KEY)
        result = self._run(self._config(tmp_path, backups=True))
        assert result.status == doctor.OK
        assert "unencrypted" not in result.detail


class TestGoogleOAuthSealed:
    NAME = "security.google_oauth_sealed"

    def _db(self, tmp_path, rows) -> Config:
        db_path = tmp_path / "istota.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE google_oauth_tokens (user_id TEXT PRIMARY KEY,"
            " access_token BLOB, refresh_token BLOB, token_expiry TEXT, scopes TEXT)"
        )
        for user_id, access, refresh in rows:
            conn.execute(
                "INSERT INTO google_oauth_tokens VALUES (?, ?, ?, '', '[]')",
                (user_id, access, refresh),
            )
        conn.commit()
        conn.close()
        return Config(db_path=db_path)

    @staticmethod
    def _sealed(text: str) -> bytes:
        from cryptography.fernet import Fernet

        return Fernet(Fernet.generate_key()).encrypt(text.encode())

    def test_it_is_registered_as_deployment(self):
        assert self.NAME in [name for name, _check in doctor.CHECKS]
        assert doctor.CHECK_SCOPES[self.NAME] == doctor.DEPLOYMENT

    def test_sealed_rows_are_ok(self, tmp_path):
        config = self._db(tmp_path, [
            ("alice", self._sealed("ya29.a"), self._sealed("1//r")),
            ("bob", self._sealed("ya29.b").decode(), self._sealed("1//s").decode()),
        ])
        result = doctor.check_google_oauth_sealed(config, probe=False)
        assert result.status == doctor.OK
        assert "2" in result.detail

    def test_a_plaintext_row_warns_with_a_count_and_no_value(self, tmp_path):
        config = self._db(tmp_path, [
            ("alice", self._sealed("ya29.a"), self._sealed("1//r")),
            ("bob", "ya29.PLAINTEXT-SENTINEL", "1//REFRESH-SENTINEL"),
            ("carol", self._sealed("ya29.c"), b"1//HALF-SENTINEL"),
        ])
        result = doctor.check_google_oauth_sealed(config, probe=False)
        assert result.status == doctor.WARN
        assert "2 of 3" in result.detail
        assert result.remedy
        serialized = _serialized(result)
        for value in ("PLAINTEXT-SENTINEL", "REFRESH-SENTINEL", "HALF-SENTINEL", "bob", "carol"):
            assert value not in serialized

    def test_the_remedy_names_the_key_when_there_is_none(self, tmp_path):
        config = self._db(tmp_path, [("bob", "ya29.x", "1//y")])
        assert "ISTOTA_SECRET_KEY" in doctor.check_google_oauth_sealed(config, probe=False).remedy

    def test_no_rows_is_ok(self, tmp_path):
        result = doctor.check_google_oauth_sealed(self._db(tmp_path, []), probe=False)
        assert result.status == doctor.OK

    def test_no_database_skips_and_creates_nothing(self, tmp_path):
        db_path = tmp_path / "istota.db"
        result = doctor.check_google_oauth_sealed(Config(db_path=db_path), probe=False)
        assert result.status == doctor.SKIP
        assert not db_path.exists()

    def test_no_table_skips(self, tmp_path):
        db_path = tmp_path / "istota.db"
        sqlite3.connect(db_path).close()
        result = doctor.check_google_oauth_sealed(Config(db_path=db_path), probe=False)
        assert result.status == doctor.SKIP


class TestKeyFileModes:
    NAME = "security.key_file_modes"

    @pytest.fixture
    def places(self, tmp_path, monkeypatch):
        data = tmp_path / "data"
        secrets_dir = tmp_path / "run-secrets"
        data.mkdir()
        secrets_dir.mkdir()
        monkeypatch.setattr(doctor, "_STACK_KEY_FILES",
                            (data / ".secret_key", data / ".web_token_key"))
        monkeypatch.setattr(doctor, "_SECRET_FILES_DIR", secrets_dir)
        return data, secrets_dir

    @staticmethod
    def _write(path: Path, text: str, mode: int) -> None:
        path.write_text(text)
        path.chmod(mode)

    def test_it_is_registered_as_deployment(self):
        assert self.NAME in [name for name, _check in doctor.CHECKS]
        assert doctor.CHECK_SCOPES[self.NAME] == doctor.DEPLOYMENT

    def test_private_files_are_ok(self, places):
        data, secrets_dir = places
        self._write(data / ".secret_key", HEX_KEY, 0o600)
        self._write(data / ".web_token_key", HEX_KEY, 0o600)
        self._write(secrets_dir / "istota_email_imap_password", "pw", 0o400)
        result = doctor.check_key_file_modes(Config(), probe=False)
        assert result.status == doctor.OK
        assert "3" in result.detail

    def test_a_readable_master_key_warns_naming_path_and_mode(self, places):
        data, _secrets_dir = places
        self._write(data / ".secret_key", HEX_KEY, 0o644)
        result = doctor.check_key_file_modes(Config(), probe=False)
        assert result.status == doctor.WARN
        assert str(data / ".secret_key") in result.detail
        assert "0644" in result.detail
        assert result.remedy
        assert HEX_KEY not in _serialized(result)

    def test_a_readable_secret_file_warns_and_an_empty_one_does_not(self, places):
        _data, secrets_dir = places
        self._write(secrets_dir / "istota_email_imap_password", "SECRET-SENTINEL", 0o444)
        self._write(secrets_dir / "istota_caldav_password", "", 0o444)
        result = doctor.check_key_file_modes(Config(), probe=False)
        assert result.status == doctor.WARN
        assert "istota_email_imap_password" in result.detail
        assert "istota_caldav_password" not in result.detail
        assert "SECRET-SENTINEL" not in _serialized(result)

    def test_the_serve_env_file_is_checked(self, places, tmp_path):
        config_path = tmp_path / "cfg" / "config.toml"
        config_path.parent.mkdir()
        config_path.write_text("")
        self._write(config_path.parent / "istota.env", f"ISTOTA_SECRET_KEY={HEX_KEY}\n", 0o640)
        result = doctor.check_key_file_modes(Config(config_path=config_path), probe=False)
        assert result.status == doctor.WARN
        assert "istota.env" in result.detail
        assert "0640" in result.detail

    def test_nothing_at_the_known_places_skips(self, places):
        assert doctor.check_key_file_modes(Config(), probe=False).status == doctor.SKIP
