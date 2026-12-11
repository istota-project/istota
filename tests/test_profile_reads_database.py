"""Reading user profiles must not create a missing framework database (#1264).

`Config.db_path` defaults to the relative `data/istota.db` and `sqlite3.connect`
creates a missing file, so a read that opens the path to find out leaves an
empty database in the working directory. Every later `db.database_present`
check then reads it as an install with no tables.
"""

from pathlib import Path

import pytest

from istota import user_briefings, user_profiles
from istota.config import Config, load_config


@pytest.fixture
def default_db(tmp_path, monkeypatch):
    """A cwd holding an empty `data/`, and the default relative db_path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data").mkdir()
    db_path = Config().db_path
    assert not Path(db_path).is_absolute()
    return tmp_path, Path(db_path)


def _nothing_created(tmp_path):
    assert [p.name for p in (tmp_path / "data").rglob("*")] == []


def test_load_config_with_the_default_db_path_creates_no_database(default_db):
    """A guard, not the repro: the overlay already checked for the file."""
    tmp_path, _ = default_db
    config_file = tmp_path / "config.toml"
    config_file.write_text('[users.alice]\ndisplay_name = "Alice"\n')

    config = load_config(config_file)

    assert "alice" in config.users
    _nothing_created(tmp_path)


def test_get_profile_on_a_missing_database_is_none(default_db):
    tmp_path, db_path = default_db
    assert user_profiles.get_profile(db_path, "alice") is None
    _nothing_created(tmp_path)


def test_list_profiles_on_a_missing_database_is_empty(default_db):
    tmp_path, db_path = default_db
    assert user_profiles.list_profiles(db_path) == {}
    assert user_profiles.list_profiles(db_path, users=["alice"]) == {}
    _nothing_created(tmp_path)


def test_read_profile_generation_on_a_missing_database_is_zero(default_db):
    tmp_path, db_path = default_db
    assert user_profiles.read_profile_generation(db_path) == 0
    _nothing_created(tmp_path)


def test_get_briefing_on_a_missing_database_is_none(default_db):
    tmp_path, db_path = default_db
    assert user_briefings.get_briefing(db_path, "alice", "morning") is None
    _nothing_created(tmp_path)


def test_a_read_still_finds_an_existing_database(default_db, db_path):
    """The control: a database that exists is read as before."""
    user_profiles.ensure_profile(db_path, "alice", display_name="Alice")

    assert user_profiles.get_profile(db_path, "alice").display_name == "Alice"
    assert list(user_profiles.list_profiles(db_path)) == ["alice"]
    assert user_profiles.read_profile_generation(db_path) > 0
