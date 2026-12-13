"""The daemon-private staging directories under `temp_dir`."""

from __future__ import annotations

import stat

import pytest

from istota.config import Config, UserConfig
from istota.sandbox import daemon_staging


@pytest.fixture
def config(tmp_path):
    cfg = Config(users={"alice": UserConfig()})
    cfg.temp_dir = tmp_path / "temp"
    return cfg


def test_the_directory_is_made_owner_only_under_temp_dir(config):
    path = daemon_staging.staging_dir(config, ".money-convert")
    assert path == (config.temp_dir / ".money-convert").resolve()
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_an_existing_directory_is_returned(config):
    first = daemon_staging.staging_dir(config, ".health-extract")
    (first / "kept").write_bytes(b"x")
    assert daemon_staging.staging_dir(config, ".health-extract") == first
    assert (first / "kept").exists()


def test_a_user_named_like_the_directory_is_refused(config):
    config.users[".money-convert"] = UserConfig()
    with pytest.raises(RuntimeError, match="refusing to stage"):
        daemon_staging.staging_dir(config, ".money-convert")
    assert not (config.temp_dir / ".money-convert").exists()


@pytest.mark.parametrize("name", ["", ".", "..", "money", ".a/b", "./x"])
def test_a_name_that_is_not_one_dotted_component_is_refused(config, name):
    with pytest.raises(ValueError):
        daemon_staging.staging_dir(config, name)
