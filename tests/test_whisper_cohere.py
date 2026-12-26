"""The Cohere engine behind `istota-skill whisper transcribe` (`skills/whisper/cohere.py`)."""

import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota.lib import local_models
from istota.skills.whisper import cli, cohere, models
from istota.skills.whisper.transcribe import transcribe_audio

CLIPS = Path(__file__).parent / "fixtures" / "speech"
SAMPLES = [0.0] * cohere.SAMPLE_RATE


class FakeRuntime:
    """`transcribe_cpp` as `cohere.py` and `language.py` use it."""

    def __init__(self):
        self.runs = []
        self.loaded = []
        self.log_callback = "untouched"
        self.text = " Hello. "
        self.error = None

    def set_log_callback(self, handler):
        self.log_callback = handler

    def Model(self, path, *, backend):
        self.loaded.append((str(path), backend))
        return _Context(self)

    def session(self, *, n_threads):
        assert 1 <= n_threads <= 4
        return _Context(self)

    def cancel(self):
        pass

    def run(self, samples, **kwargs):
        self.runs.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(text=self.text)


class _Context:
    def __init__(self, target):
        self.target = target

    def __enter__(self):
        return self.target

    def __exit__(self, *exc):
        return None


@pytest.fixture
def runtime(monkeypatch):
    fake = FakeRuntime()
    monkeypatch.setitem(sys.modules, "transcribe_cpp", fake)
    monkeypatch.setattr(cohere, "decode_audio", lambda path: SAMPLES)
    return fake


@pytest.fixture
def machine(monkeypatch):
    """Every Cohere model downloaded, on a machine with memory to spare."""
    state = SimpleNamespace(installed={"cohere-2b", "cohere-nano"}, free_gb=16.0)
    monkeypatch.setattr(models, "get_available_memory_gb", lambda: state.free_gb)
    monkeypatch.setattr(
        local_models, "local_copy",
        lambda model: {f.path: Path("/models") / f.path for f in model.files}
        if model.name in state.installed else None,
    )
    monkeypatch.setattr(local_models, "fetch_model", None)
    return state


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "message.ogg"
    path.write_bytes(b"audio")
    return str(path)


class TestByName:
    def test_the_text_and_no_segments(self, runtime, machine, audio):
        result = transcribe_audio(audio, model="cohere-2b", language="pl")
        assert result["status"] == "ok"
        assert (result["model"], result["text"], result["language"]) == ("cohere-2b", "Hello.", "pl")
        assert result["duration_seconds"] == 1.0
        assert "segments" not in result
        assert runtime.loaded == [("/models/cohere-transcribe-2.0-Q4_K_M.gguf", "cpu")]
        assert runtime.log_callback is None, "its progress would reach the model"

    def test_an_explicit_transcription_keeps_every_word(self, runtime, machine, audio):
        transcribe_audio(audio, model="cohere-nano")
        assert runtime.runs == [{"language": None, "transcript_style": "verbatim"}]

    def test_a_language_it_does_not_know(self, runtime, machine, audio):
        result = transcribe_audio(audio, model="cohere-2b", language="cs")
        assert result["status"] == "error" and "'cs'" in result["error"]
        assert runtime.loaded == []

    def test_it_is_never_downloaded_by_a_transcription(self, runtime, machine, audio):
        machine.installed.clear()
        result = transcribe_audio(audio, model="cohere-2b")
        assert result["status"] == "error"
        assert "istota local-models download cohere-2b" in result["error"]

    def test_too_little_memory(self, runtime, machine, audio):
        machine.free_gb = 2.0
        result = transcribe_audio(audio, model="cohere-2b")
        assert result["status"] == "error" and "2.0 GB" in result["error"]

    def test_without_the_package(self, machine, audio, monkeypatch):
        monkeypatch.setattr(cohere, "decode_audio", lambda path: SAMPLES)
        monkeypatch.setitem(sys.modules, "transcribe_cpp", None)
        result = transcribe_audio(audio, model="cohere-2b")
        assert result["status"] == "error" and "not installed" in result["error"]

    @pytest.mark.parametrize("output", ["srt", "vtt"])
    def test_no_subtitles(self, runtime, machine, audio, output):
        args = SimpleNamespace(audio_path=audio, model="cohere-2b", output=output, save=False)
        result = cli.cmd_transcribe(args)
        assert result["status"] == "error" and output in result["error"]
        assert runtime.runs == []

    def test_it_is_listed(self, machine):
        listed = {m["name"]: m["downloaded"] for m in models.list_models()}
        assert listed["cohere-2b"] is True and listed["small"] is False


def test_a_run_that_does_not_end_is_cancelled(runtime, monkeypatch):
    monkeypatch.setattr(cohere, "_GRACE_SECONDS", -1.0)
    cancelled = threading.Event()
    runtime.cancel = cancelled.set
    runtime.run = lambda samples, **kwargs: cancelled.wait(20) and SimpleNamespace(text="") or None
    cohere.transcribe(Path("/w"), SAMPLES, None)
    assert cancelled.is_set()


@pytest.mark.ml
class TestTheRealModels:
    """Needs the `whisper` extra. Downloads 528 MB for `cohere-nano`; `cohere-2b`
    (1.4 GB) is used when it is there already."""

    SENTENCES = {
        "pl": "jakiekolwiek korekty lub żądania powinny trafiać najpierw do biura podróży "
              "a nie bezpośrednio do hotelu",
        "en": "when you call someone who is thousands of miles away you are using a satellite",
    }

    @pytest.fixture(params=["cohere-nano", "cohere-2b"])
    def model(self, request):
        record = local_models.LOCAL_MODELS[request.param]
        if request.param == "cohere-2b" and local_models.local_copy(record) is None:
            pytest.skip("cohere-2b is not downloaded")
        local_models.fetch_model(record)
        return request.param

    @pytest.mark.parametrize("language", ["pl", "en"])
    def test_a_short_clip(self, model, language):
        result = transcribe_audio(str(CLIPS / f"{language}.ogg"), model=model, language=language)
        assert result["status"] == "ok", result
        assert re.sub(r"[^\w ]", "", result["text"].lower()) == self.SENTENCES[language]
