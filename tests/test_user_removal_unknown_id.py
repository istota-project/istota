"""Removing an id nobody has is an error that writes nothing (#1372).

A mistyped id exited 0 and left an archive holding only its manifest, so it
read like a removal while the person meant kept all their access. The same
"no profile row" is right for a rerun of an interrupted removal, which has an
archive to continue.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from istota import cli, db, user_profiles
from istota.config import BrowserConfig, UserConfig
from istota.maintenance import removal_archive


@pytest.fixture
def config(make_config, tmp_path):
    (tmp_path / "state").mkdir()
    cfg = make_config(
        db_path=tmp_path / "state" / "istota.db",
        workspace_mount_path=None,
        users={"alice": UserConfig()},
    )
    db.init_db(cfg.db_path)
    user_profiles.ensure_profile(cfg.db_path, "alice")
    return cfg


def _remove(config, name):
    with patch("istota.cli.load_config", return_value=config):
        cli.cmd_user_remove(SimpleNamespace(config=None, name=name))


@pytest.mark.parametrize("name", ["bobb", "Bad Name"])
def test_an_id_nobody_has_is_refused_and_leaves_nothing(config, capsys, name):
    with pytest.raises(SystemExit) as exit_info:
        _remove(config, name)
    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert name in captured.err
    assert captured.out == ""
    assert not removal_archive.archive_root(config.db_path).exists()
    assert user_profiles.get_profile(config.db_path, "alice") is not None


def test_a_third_run_after_a_finished_removal_opens_no_second_archive(config):
    # A room kept because somebody else was in it is not a reason to open one.
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, "alice", "shared")
        db.add_web_room_member(conn, room.token, "bob")
    _remove(config, "alice")
    with pytest.raises(SystemExit) as exit_info:
        _remove(config, "alice")
    assert exit_info.value.code == 1
    assert len(list(removal_archive.archive_root(config.db_path).iterdir())) == 1


def test_an_interrupted_removal_is_resumed_without_a_profile_row(config, monkeypatch, capsys):
    root = config.workspace_root("alice")
    root.mkdir(parents=True)
    (root / "note.md").write_text("hers")

    def killed(*args, **kwargs):
        raise KeyboardInterrupt

    real = removal_archive._archive_user_files
    monkeypatch.setattr(removal_archive, "_archive_user_files", killed)
    with pytest.raises(KeyboardInterrupt):
        _remove(config, "alice")
    assert user_profiles.get_profile(config.db_path, "alice") is None
    monkeypatch.setattr(removal_archive, "_archive_user_files", real)

    _remove(config, "alice")  # exits 0

    [archive] = removal_archive.archive_root(config.db_path).iterdir()
    assert (archive / "files" / "Users" / "alice" / "note.md").read_text() == "hers"
    assert "No profile row" in capsys.readouterr().out


def test_an_interruption_with_nothing_left_still_finishes(config, monkeypatch):
    # Every row is gone and there were no files: only the open archive says
    # that a removal is to be finished.
    real = removal_archive._archive_user_files
    monkeypatch.setattr(removal_archive, "_archive_user_files", MagicMock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        removal_archive.remove_user(config, "alice")
    monkeypatch.setattr(removal_archive, "_archive_user_files", real)
    report = removal_archive.remove_user(config, "alice")
    assert report.found and report.complete
    assert len(list(removal_archive.archive_root(config.db_path).iterdir())) == 1


def test_an_id_with_only_files_left_is_still_removed(config):
    root = config.workspace_root("carol")
    root.mkdir(parents=True)
    (root / "note.md").write_text("left over")
    report = removal_archive.remove_user(config, "carol")
    assert report.found and report.complete
    assert not root.exists()


def test_an_id_with_only_a_deleted_credential_left_is_still_removed(config):
    # Nothing here is archived, only deleted, which still counts as found and
    # opens the archive before the delete commits.
    with db.get_db(config.db_path) as conn:
        conn.execute("INSERT INTO google_oauth_tokens (user_id, access_token, refresh_token, scopes, token_expiry) "
                     "VALUES ('carol', 'a', 'r', '', '2027-01-01')")
    report = removal_archive.remove_user(config, "carol")
    assert report.found and report.complete


def test_what_could_not_be_checked_is_said(config, monkeypatch, capsys):
    config.browser = BrowserConfig(enabled=True, api_url="http://browser.invalid:9223")
    monkeypatch.setattr("istota.browser.admission.browser_request",
                        MagicMock(side_effect=httpx.ConnectError("refused")))
    with pytest.raises(SystemExit) as exit_info:
        _remove(config, "bobb")
    assert exit_info.value.code == 1
    assert "browser" in capsys.readouterr().err
    assert not removal_archive.archive_root(config.db_path).exists()


@pytest.mark.parametrize("has_profile", [True, False])
def test_an_id_differing_only_in_case_from_a_user_is_refused(config, has_profile):
    if not has_profile:  # a user `config.toml` alone declares
        with db.get_db(config.db_path) as conn:
            conn.execute("DELETE FROM user_profiles")
    # On a case-insensitive workspace (a Mac folder) `Users/Alice` is alice's.
    root = config.workspace_root("alice")
    root.mkdir(parents=True)
    with pytest.raises(ValueError, match="alice"):
        removal_archive.remove_user(config, "Alice")
    assert root.exists()
    assert not removal_archive.archive_root(config.db_path).exists()
