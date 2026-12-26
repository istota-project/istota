"""What a child that parses somebody else's file finds in its environment.

The stack puts its secrets in the daemon's environment, so each spawn is driven
for real with a set of them present, and the child reports what it was given.
"""

import json
import sys

import pytest

from istota.sandbox.child_env import clean_env
from istota.skills.transcribe import out_of_process as ocr
from istota.skills.whisper import out_of_process as whisper
from istota.transport.whatsapp import gif_frames as gif

#: Stand-ins for what `istota-secrets` exports, one per naming habit.
SECRETS = {
    "ANTHROPIC_API_KEY": "s1", "CLAUDE_CODE_OAUTH_TOKEN": "s2",
    "ISTOTA_NEXTCLOUD_APP_PASSWORD": "s3", "ISTOTA_SECRET_KEY": "s4",
    "ISTOTA_WEB_SESSION_SECRET_KEY": "s5", "HF_TOKEN": "s6",
    "ISTOTA_CONFIG_PATH": "/data/config/config.toml",
}


def _report(tmp_path, answer):
    """Argv of a child that writes its environment down and prints `answer`."""
    out = tmp_path / "env.json"
    script = (
        "import json, os, sys; "
        f"open({str(out)!r}, 'w').write(json.dumps(dict(os.environ))); "
        f"print({json.dumps(answer)!r})"
    )
    return [sys.executable, "-c", script], out


@pytest.fixture
def daemon_env(monkeypatch):
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)


class TestCleanEnv:
    def test_it_starts_from_nothing(self, daemon_env):
        assert sorted(clean_env()) == ["LANG", "PATH"]

    def test_only_named_variables_that_are_set_come_across(self, monkeypatch):
        monkeypatch.setenv("OMP_NUM_THREADS", "2")
        monkeypatch.delenv("TESSDATA_PREFIX", raising=False)

        env = clean_env(("OMP_NUM_THREADS", "TESSDATA_PREFIX"), EXTRA="x")

        assert env["OMP_NUM_THREADS"] == "2"
        assert "TESSDATA_PREFIX" not in env
        assert env["EXTRA"] == "x"


class TestTheSpawnedChildren:
    def _assert_clean(self, out, allowed):
        seen = json.loads(out.read_text())
        assert set(SECRETS) & set(seen) == set()
        # macOS adds one of its own to every process.
        extra = set(seen) - set(allowed) - {
            "PATH", "LANG", "PYTHONIOENCODING", "__CF_USER_TEXT_ENCODING", "LC_CTYPE",
        }
        assert extra == set()

    def test_the_ocr_child(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {"status": "ok", "text": ""})
        monkeypatch.setattr(ocr, "child_argv", lambda path: argv)

        assert ocr.ocr_image_out_of_process("x.png")["status"] == "ok"
        self._assert_clean(out, ocr.CHILD_ENV)

    def test_the_gif_child(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {"status": "ok"})
        monkeypatch.setattr(gif, "child_argv", lambda src, dest: argv)

        assert gif.extract_frames("a", "b") is None
        self._assert_clean(out, ())

    def test_the_whisper_child(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {"status": "ok", "text": ""})
        real = whisper.subprocess.Popen
        monkeypatch.setattr(whisper.subprocess, "Popen", lambda _argv, **kw: real(argv, **kw))
        monkeypatch.setenv("HF_HOME", "/cache/hf")
        monkeypatch.setenv("https_proxy", "http://proxy.example:3128")

        whisper.transcribe_audio_out_of_process(
            "v.ogg", user_id="alice", mount_path="/m", deferred_dir="/d",
        )

        identity = {"ISTOTA_USER_ID", "ISTOTA_WORKSPACE_PATH", "NEXTCLOUD_MOUNT_PATH",
                    "ISTOTA_DEFERRED_DIR"}
        self._assert_clean(out, {*whisper.CHILD_ENV, *identity})
        seen = json.loads(out.read_text())
        assert identity <= set(seen)
        assert seen["HF_HOME"] == "/cache/hf"
        assert seen["https_proxy"] == "http://proxy.example:3128"


@pytest.mark.parametrize("allow", [ocr.CHILD_ENV, whisper.CHILD_ENV])
def test_no_allowlist_names_a_credential(allow):
    words = ("TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL")
    assert [name for name in allow if any(word in name.upper() for word in words)] == []
