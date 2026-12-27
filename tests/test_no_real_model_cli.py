"""No test outside the `live` tier can start the machine's own `claude`."""

import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.executor import build_speech_gate_completer

from .support import model_cli


def _is_the_stub(path: str | None) -> bool:
    if path is None:
        return False
    done = subprocess.run([path, "-p", "-"], input="", capture_output=True, text=True)
    return done.returncode != 0 and model_cli.REFUSAL in done.stderr


# First, and by path alone: the tests below would reach the real CLI without it.
def test_the_claude_on_path_is_the_refusing_one():
    assert shutil.which("claude") is not None
    assert os.path.dirname(shutil.which("claude")) == os.environ["PATH"].split(os.pathsep)[0]
    assert model_cli.STUB_DIR_NAME in shutil.which("claude")
    assert _is_the_stub(shutil.which("claude"))


def test_the_speech_gate_classifier_gets_no_answer(tmp_path, caplog):
    config = Config(
        db_path=tmp_path / "t.db", temp_dir=tmp_path,
        users={"alice": UserConfig(display_name="Alice")},
    )
    db.init_db(config.db_path)
    completer = build_speech_gate_completer(config, user_id="alice", source_type="talk")

    with caplog.at_level("WARNING"):
        assert completer("Should the bot speak?") is None
    assert model_cli.REFUSAL in caplog.text


def test_a_child_process_gets_the_refusing_one_too():
    found = subprocess.run(
        [sys.executable, "-c", "import shutil; print(shutil.which('claude'))"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert found == shutil.which("claude")


@pytest.mark.parametrize("live", [True, False])
def test_only_the_live_tier_keeps_the_real_path(live, tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin")
    node = SimpleNamespace(
        get_closest_marker=lambda name: object() if live and name == "live" else None,
    )
    with model_cli.no_real_claude(node, tmp_path):
        during = os.environ["PATH"]

    assert during == ("/usr/bin" if live else f"{tmp_path}{os.pathsep}/usr/bin")
    assert os.environ["PATH"] == "/usr/bin"
