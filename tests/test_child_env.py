"""What a child that parses somebody else's file finds in its environment.

The stack puts its secrets in the daemon's environment, so each spawn is driven
for real with a set of them present, and the child reports what it was given.
"""

import json
import sys
import threading

import pytest

from istota.relics import check
from istota.sandbox import decode_child, decode_worker
from istota.sandbox.child_env import clean_env
from istota.skills.whisper import background_fetch
from istota.skills.whisper import out_of_process as whisper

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

    @pytest.mark.parametrize("op", sorted(decode_child.OPERATIONS))
    def test_the_decode_child(self, op, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {})
        monkeypatch.setattr(decode_worker, "_command", lambda *args: argv)

        with pytest.raises(decode_worker.DecodeError):
            decode_worker.decode(op, b"", {}, timeout=60, max_output=1 << 16)
        self._assert_clean(
            out, (*decode_child.ENVIRONMENT.get(op, ()), *decode_child.FIXED_ENVIRONMENT),
        )

    def test_the_whisper_child(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {"status": "ok", "text": ""})
        real = whisper.subprocess.Popen
        monkeypatch.setattr(whisper.subprocess, "Popen", lambda _argv, **kw: real(argv, **kw))
        monkeypatch.setenv("HF_HOME", "/cache/hf")
        monkeypatch.setenv("https_proxy", "http://proxy.example:3128")

        whisper.transcribe_audio_out_of_process(
            "v.ogg", "cohere-2b", user_id="alice", mount_path="/m", deferred_dir="/d",
        )

        identity = {"ISTOTA_USER_ID", "ISTOTA_WORKSPACE_PATH", "NEXTCLOUD_MOUNT_PATH",
                    "ISTOTA_DEFERRED_DIR"}
        self._assert_clean(out, {*whisper.CHILD_ENV, *identity, "ISTOTA_TRANSCRIPTION_MODEL"})
        seen = json.loads(out.read_text())
        assert identity <= set(seen)
        assert seen["HF_HOME"] == "/cache/hf"
        assert seen["https_proxy"] == "http://proxy.example:3128"

    def test_the_model_download(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {})
        real = background_fetch.subprocess.Popen
        monkeypatch.setattr(background_fetch.subprocess, "Popen", lambda _argv, **kw: real(argv, **kw))
        assert background_fetch.fetch_once("cohere-2b", threading.Event()) is None
        self._assert_clean(out, whisper.CHILD_ENV)

    def test_the_check_of_a_relic(self, tmp_path, monkeypatch, daemon_env):
        argv, out = _report(tmp_path, {"found": [], "more": 0})
        monkeypatch.setattr(check, "_command", lambda _timeout: argv)
        assert check.unloadable(b"<p>") == check.Unloadable()
        self._assert_clean(out, ())


@pytest.mark.parametrize("allow", [*decode_child.ENVIRONMENT.values(), whisper.CHILD_ENV])
def test_no_allowlist_names_a_credential(allow):
    words = ("TOKEN", "SECRET", "PASSWORD", "KEY", "CREDENTIAL")
    assert [name for name in allow if any(word in name.upper() for word in words)] == []
