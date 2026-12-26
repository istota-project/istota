"""Cohere Transcribe behind `istota-skill whisper transcribe`: named with
`--model` (`skills/whisper/cohere.py`), and for a voice message
(`skills/whisper/voice.py`), where whatever is missing or fails, the message
goes to Whisper and is transcribed.
"""

import contextlib
import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota.lib import local_models
from istota.skills.whisper import cli, cohere, models, voice
from istota.skills.whisper.out_of_process import STARTED, transcribe_audio_out_of_process
from istota.skills.whisper.transcribe import transcribe_audio
from tests.support.monotonic_spy import monotonic_spy

CLIPS = Path(__file__).parent / "fixtures" / "speech"
SAMPLES = [0.0] * cohere.SAMPLE_RATE
LIMIT = voice.MIN_CONFIDENCE


class FakeRuntime:
    """`transcribe_cpp` as `cohere.py` and `language.py` use it."""

    def __init__(self):
        self.runs = []
        self.loaded = []
        self.log_callback = "untouched"
        self.text = " Hello. "
        self.error = None
        self.heard = ("en", 0.99)

    def set_log_callback(self, handler):
        self.log_callback = handler

    def Model(self, path, *, backend):
        self.loaded.append((str(path), backend))
        return _Context(self)

    def session(self, *, n_threads):
        assert 1 <= n_threads <= 4
        return _Context(self)

    def langid_session(self, *, n_threads):
        assert 1 <= n_threads <= 4
        candidate = SimpleNamespace(code=self.heard[0], p=self.heard[1])
        return _Context(SimpleNamespace(run=lambda samples: SimpleNamespace(candidates=(candidate,))))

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
    monkeypatch.setattr(cohere, "decode_audio", lambda path, **kwargs: SAMPLES)
    return fake


@pytest.fixture
def machine(monkeypatch):
    """Every Cohere model downloaded, on a machine with memory to spare."""
    state = SimpleNamespace(installed={"cohere-2b", "cohere-nano", "language-detector"}, free_gb=16.0)
    monkeypatch.setattr(models, "get_available_memory_gb", lambda: state.free_gb)
    monkeypatch.setattr(models, "engine_installed", lambda module: True)
    monkeypatch.delenv("WHISPER_MAX_MODEL", raising=False)
    monkeypatch.delenv("RAM_HEADROOM_MB", raising=False)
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


@pytest.fixture
def whisper(monkeypatch, tmp_path):
    """faster-whisper, whose transcript is always "by whisper"."""
    segment = SimpleNamespace(start=0.0, end=1.0, text=" by whisper", words=[])
    info = SimpleNamespace(language="cs", language_probability=0.8, duration=1.0)
    fake = SimpleNamespace(loaded=[])

    class WhisperModel:
        def __init__(self, path, **kwargs):
            fake.loaded.append(path)

        def transcribe(self, path, **kwargs):
            return iter([segment]), info

    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=WhisperModel))
    monkeypatch.setattr("istota.skills.whisper.transcribe.model_directory", lambda name: tmp_path / name)
    return fake


def hear(path, **kwargs):
    result = transcribe_audio(path, voice_seconds=900.0, **kwargs)
    assert result["status"] == "ok"
    return result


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


@pytest.mark.usefixtures("whisper")
class TestCohereTakesIt:
    def test_a_language_it_knows(self, runtime, machine, audio, whisper):
        runtime.heard = ("pl", LIMIT)
        result = hear(audio)
        assert (result["model"], result["text"]) == ("cohere-2b", "Hello.")
        assert (result["language"], result["language_probability"]) == ("pl", LIMIT)
        assert runtime.runs == [{"language": "pl", "transcript_style": "clean"}]
        assert whisper.loaded == []

    def test_it_says_so_before_the_native_runtime_loads(self, runtime, machine, audio, monkeypatch, capsys):
        """The daemon reads it when that runtime kills the process."""
        said = []
        monkeypatch.setattr(voice, "detect_language", lambda samples: said.append(capsys.readouterr().err) or ("pl", 1.0))
        hear(audio)
        assert STARTED in said[0]

    def test_nano_when_the_large_one_does_not_fit_or_is_not_there(self, runtime, machine, audio):
        machine.free_gb = 2.0
        assert hear(audio)["model"] == "cohere-nano"
        machine.free_gb = 16.0
        machine.installed.discard("cohere-2b")
        assert hear(audio)["model"] == "cohere-nano"

    def test_a_named_language_needs_no_detecting(self, runtime, machine, audio):
        runtime.heard = ("xx", 0.0)
        assert hear(audio, language="de")["language"] == "de"


@pytest.mark.usefixtures("whisper")
class TestWhisperTakesIt:
    def _whisper(self, path, **kwargs):
        result = hear(path, **kwargs)
        assert (result["model"], result["text"]) == ("small", "by whisper")

    @pytest.mark.parametrize("heard", [("cs", 0.99), ("uk", 1.0), ("en", LIMIT - 0.01), ("iw", 0.99)])
    def test_another_language_or_an_unsure_answer(self, runtime, machine, audio, heard):
        runtime.heard = heard
        self._whisper(audio)
        assert runtime.runs == []

    def test_a_named_language_outside_the_14(self, runtime, machine, audio):
        self._whisper(audio, language="cs")
        assert runtime.loaded == []

    @pytest.mark.parametrize("missing", [{"cohere-2b", "cohere-nano"}, {"language-detector"}])
    def test_a_missing_file(self, runtime, machine, audio, missing):
        machine.installed -= missing
        self._whisper(audio)
        assert runtime.loaded == []

    def test_the_missing_package(self, machine, audio, monkeypatch):
        monkeypatch.setattr(models, "engine_installed", lambda module: module != "transcribe_cpp")
        monkeypatch.setitem(sys.modules, "transcribe_cpp", None)
        self._whisper(audio)

    def test_too_little_memory(self, runtime, machine, audio):
        machine.free_gb = 1.35
        assert hear(audio)["model"] == "tiny"
        assert runtime.loaded == []

    def test_a_failure_in_the_runtime(self, runtime, machine, audio):
        runtime.error = RuntimeError("aborted")
        self._whisper(audio)
        assert runtime.runs, "it was tried first"

    def test_an_empty_transcript(self, runtime, machine, audio):
        runtime.text = "  "
        self._whisper(audio)
        assert runtime.runs, "it was tried first"

    def test_no_time_left_after_the_detection(self, runtime, machine, audio, monkeypatch):
        monotonic_spy(monkeypatch, voice, iter([0.0, 451.0]).__next__)
        assert voice.transcribe(Path(audio), None, 900.0) is None
        assert runtime.runs == []

    def test_half_of_the_time_is_left_for_whisper(self, runtime, machine, audio, monkeypatch):
        seen = {}
        monkeypatch.setattr(cohere, "transcribe", lambda *a, **kwargs: seen.update(kwargs) or "text")
        monotonic_spy(monkeypatch, voice, iter([0.0, 50.0]).__next__)
        assert voice.transcribe(Path(audio), None, 900.0).text == "text"
        assert seen["limit_seconds"] == 400.0

    def test_a_recording_that_cannot_be_decoded_or_is_long(self, runtime, machine, audio, monkeypatch):
        def fail(path, *, longest_seconds):
            assert longest_seconds == voice.LONGEST_SECONDS
            raise ValueError("longer than 600 seconds")
        monkeypatch.setattr(cohere, "decode_audio", fail)
        self._whisper(audio)

    def test_a_transcription_that_is_not_a_voice_message(self, runtime, machine, audio):
        result = transcribe_audio(audio)
        assert result["model"] == "small" and "segments" in result
        assert runtime.loaded == []

    @pytest.mark.parametrize("output", ["srt", "vtt", "json"])
    def test_output_with_segments(self, runtime, machine, audio, output, monkeypatch):
        args = cli.build_parser().parse_args(["transcribe", "--output", output, "--voice-message", "900", "--", audio])
        monkeypatch.setattr(cli, "stage_resolved", contextlib.nullcontext)
        assert cli.cmd_transcribe(args)["model"] == "small"
        assert runtime.loaded == []


class TestTheLimit:
    """`WHISPER_MAX_MODEL` keeps its meaning for an install that set it."""

    @pytest.mark.parametrize(("limit", "voice_model", "whisper_model"), [
        ("tiny", None, "tiny"),
        ("small", None, "small"),
        ("cohere-nano", "cohere-nano", "small"),
        ("cohere-2b", "cohere-2b", "small"),
        ("medium", "cohere-2b", "medium"),
        ("nonsense", "cohere-2b", "small"),
        ("", "cohere-2b", "small"),
    ])
    def test_each_value(self, machine, monkeypatch, limit, voice_model, whisper_model):
        monkeypatch.setenv("WHISPER_MAX_MODEL", limit)
        assert models.voice_model() == voice_model
        assert models.select_model() == whisper_model

    def test_small_never_loads_the_large_model(self, runtime, machine, audio, whisper, monkeypatch):
        monkeypatch.setenv("WHISPER_MAX_MODEL", "small")
        assert hear(audio)["model"] == "small"
        assert runtime.loaded == []


class TestWhatIsInUse:
    @pytest.fixture(autouse=True)
    def total(self, monkeypatch):
        monkeypatch.setattr(models, "get_total_memory_gb", lambda: 8.0)

    def test_with_everything_downloaded(self, machine):
        in_use, never = models.usage()
        assert in_use == {"cohere-2b", "language-detector", "whisper-small"}
        assert set(never) == {"whisper-large-v3"}
        assert "cohere-nano" in models.takeover("cohere-2b")

    def test_without_the_detector(self, machine):
        machine.installed.discard("language-detector")
        assert models.usage()[0] == {"whisper-small"}


@pytest.mark.ml
class TestTheRealThing:
    """Through the daemon's own child, with its cleaned environment."""

    @pytest.mark.parametrize("language", ["pl", "en"])
    def test_a_voice_message(self, language, monkeypatch):
        for record in (local_models.LANGUAGE_DETECTOR, local_models.COHERE_NANO):
            local_models.fetch_model(record)
        monkeypatch.delenv("WHISPER_MAX_MODEL", raising=False)
        result = transcribe_audio_out_of_process(str(CLIPS / f"{language}.ogg"), deferred_dir=CLIPS)
        assert result["status"] == "ok", result
        assert result["model"].startswith("cohere-"), result
        assert result["language"] == language
        assert result["language_probability"] >= LIMIT
