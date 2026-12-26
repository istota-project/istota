"""The speech model download of a daemon start (`skills/whisper/background_fetch.py`),
and what `istota doctor` says about the model (`runtime.speech_model`)."""

import logging
import subprocess
import sys
import threading
import time

import pytest

from istota import doctor
from istota.config import Config
from istota.lib import local_models
from istota.skills.whisper import background_fetch, fetch, models
from istota.skills.whisper.background_fetch import start  # the real one, `conftest.py` stubs the module's


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setattr(models, "engine_installed", lambda: True)
    return Config()


def _popen(monkeypatch, script):
    """Run `script` for every download child, and list the argv asked for."""
    asked, real = [], subprocess.Popen

    def popen(argv, **kwargs):
        asked.append(argv)
        return real([sys.executable, "-c", script], **kwargs)
    monkeypatch.setattr(background_fetch.subprocess, "Popen", popen)
    return asked


class TestWhenItRuns:
    def _started(self, config, monkeypatch):
        ran = threading.Event()
        monkeypatch.setattr(background_fetch, "keep_trying", lambda model, stopping: ran.set())
        start(config)()
        return ran.is_set()

    def test_an_install_that_transcribes(self, config, monkeypatch):
        assert self._started(config, monkeypatch)

    def test_one_that_turned_it_off(self, config, monkeypatch):
        config.transcription.model = ""
        assert not self._started(config, monkeypatch)

    def test_one_without_the_skill(self, config, monkeypatch):
        config.disabled_skills = frozenset({"whisper"})
        assert not self._started(config, monkeypatch)

    def test_one_without_the_packages(self, config, monkeypatch):
        monkeypatch.setattr(models, "engine_installed", lambda: False)
        assert not self._started(config, monkeypatch)

    def test_a_malformed_id_is_logged(self, config, monkeypatch, caplog):
        config.transcription.model = "nonsense"
        assert not self._started(config, monkeypatch)
        assert "nonsense" in caplog.text


class TestTrying:
    def test_until_one_works_with_growing_waits(self, monkeypatch, caplog):
        answers = iter(["no route to the Hub", "no route to the Hub", None])
        monkeypatch.setattr(background_fetch, "fetch_once", lambda model, stopping: next(answers))
        waited = []

        class Stopping(threading.Event):
            def wait(self, timeout=None):
                waited.append(timeout)
                return False
        with caplog.at_level(logging.INFO):
            background_fetch.keep_trying("cohere-2b", Stopping())
        assert waited == [60.0, 120.0]
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 2 and "no route to the Hub" in warnings[0]
        assert "cohere-2b is ready" in caplog.text

    def test_the_wait_has_a_limit(self):
        delays = background_fetch._retry_delays()
        assert [next(delays) for _ in range(12)][-1] == background_fetch.RETRY_MAX_DELAY

    def test_the_child_is_asked_for_the_configured_model(self, monkeypatch):
        asked = _popen(monkeypatch, "pass")
        assert background_fetch.fetch_once("org/r/m.gguf", threading.Event()) is None
        assert asked[0][-2:] == ["istota.skills.whisper.fetch", "org/r/m.gguf"]

    def test_an_interrupted_file_is_taken_up_again(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(background_fetch.subprocess, "Popen", lambda argv, **kw: seen.update(kw) or 1 / 0)
        with pytest.raises(ZeroDivisionError):
            background_fetch.fetch_once("cohere-2b", threading.Event())
        assert seen["env"]["HF_HUB_DISABLE_XET"] == "1"

    def test_its_last_line_says_what_went_wrong(self, monkeypatch):
        _popen(monkeypatch, "import sys; print('noise\\nthe disk is full', file=sys.stderr); sys.exit(1)")
        assert background_fetch.fetch_once("m", threading.Event()) == "the disk is full"

    def test_a_child_that_cannot_start(self, monkeypatch):
        def fail(*args, **kwargs):
            raise OSError("no memory")
        monkeypatch.setattr(background_fetch.subprocess, "Popen", fail)
        assert "no memory" in background_fetch.fetch_once("m", threading.Event())

    def test_stopping_kills_a_download(self, config, monkeypatch):
        monkeypatch.setattr(background_fetch, "_POLL_SECONDS", 0.05)
        children, real = [], subprocess.Popen

        def popen(argv, **kwargs):
            children.append(real([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs))
            return children[-1]
        monkeypatch.setattr(background_fetch.subprocess, "Popen", popen)
        stop = start(config)
        until = time.monotonic() + 20
        while not children and time.monotonic() < until:
            threading.Event().wait(0.01)
        stop()
        assert children[0].wait(20) != 0
        assert "speech-model-fetch" not in {t.name for t in threading.enumerate()}


class TestTheChild:
    def test_the_model_and_the_detector_when_they_are_missing(self, monkeypatch):
        fetched = []
        there = {"cohere-nano"}
        monkeypatch.setattr(local_models, "local_copy", lambda model: {} if model.name in there else None)
        monkeypatch.setattr(local_models, "fetch_model", lambda model: fetched.append(model.name))
        models.fetch_configured("cohere-nano")
        assert fetched == ["language-detector"]
        there.clear()
        models.fetch_configured("cohere-2b")
        assert fetched[1:] == ["cohere-2b", "language-detector"]

    def test_a_failure_is_one_line_and_a_status(self, monkeypatch, capsys):
        def fail(model_id):
            raise local_models.ModelFileError("wrong\n digest")
        monkeypatch.setattr(local_models, "quiet_hub", lambda: None)
        monkeypatch.setattr(fetch, "fetch_configured", fail)
        assert fetch.main(["cohere-2b"]) == 1
        assert capsys.readouterr().err == "wrong digest\n"


class TestDoctor:
    @pytest.fixture(autouse=True)
    def machine(self, config, monkeypatch):
        self.config, self.there = config, {"cohere-2b", "language-detector"}
        monkeypatch.setattr(local_models, "local_copy", lambda model: {"f": "/f"} if model.name in self.there else None)
        monkeypatch.setattr(local_models, "resolved_models", lambda: {})
        monkeypatch.setattr(models, "get_total_memory_gb", lambda: self.total)
        self.total = 8.0

    def _check(self):
        result = doctor.check_speech_model(self.config, probe=False)
        return result.status, f"{result.detail} {result.remedy or ''}"

    def test_a_model_that_is_ready(self):
        status, text = self._check()
        assert status == doctor.OK and "cohere-2b is downloaded" in text

    @pytest.mark.parametrize("model", ["cohere-nano", "org/repo/model.gguf"])
    def test_one_that_is_not_downloaded(self, model):
        self.config.transcription.model = model
        status, text = self._check()
        assert status == doctor.WARN and f"istota local-models download {model}" in text

    def test_one_that_can_never_fit(self):
        self.total = 1.5
        status, text = self._check()
        assert status == doctor.WARN and "cohere-nano" in text

    def test_without_the_detector(self):
        self.there.discard("language-detector")
        status, text = self._check()
        assert status == doctor.WARN and "download language-detector" in text

    def test_a_malformed_id(self):
        self.config.transcription.model = "nonsense"
        assert self._check()[0] == doctor.FAIL

    def test_turned_off(self):
        self.config.transcription.model = ""
        assert self._check()[0] == doctor.SKIP
