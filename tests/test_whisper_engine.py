"""One recording through the configured speech model (`skills/whisper`): the
language check in front of it, what the engine is asked for, and each way a
recording gets no transcript."""

import re
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from istota.lib import local_models
from istota.skills.whisper import engine, models
from istota.skills.whisper import transcribe as transcribe_module
from istota.skills.whisper.out_of_process import transcribe_audio_out_of_process
from istota.skills.whisper.transcribe import subtitle_cues, transcribe_audio
from tests.support.monotonic_spy import monotonic_spy

CLIPS = Path(__file__).parent / "fixtures" / "speech"


class Samples:
    """As much of an array as the code outside the runtime uses: numpy comes
    with the `whisper` extra."""

    def __init__(self, peak=0.1, seconds=1):
        self.peak, self.seconds = peak, seconds

    def __len__(self):
        return self.seconds * engine.SAMPLE_RATE

    def max(self):
        return self.peak

    def min(self):
        return -self.peak


SPEECH = Samples()
KNOWN = ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh")
SURE = engine.MIN_CONFIDENCE


class FakeRuntime:
    """`transcribe_cpp` as `engine.py` uses it."""

    class Aborted(Exception):
        pass

    class OutputTruncated(Exception):
        pass

    class InputTooLong(Exception):
        pass

    def __init__(self):
        self.runs = []
        self.loaded = []
        self.open = 0
        self.log_callback = "untouched"
        self.text = " Hello. "
        self.language = ""
        self.languages = KNOWN
        self.styles = True
        self.error = None
        self.heard = [("en", "English", 0.99)]
        self.detector_error = None
        self.segments = ()
        self.words = ()
        self.timestamp_kind = "none"
        self.max_audio_ms = 0

    def set_log_callback(self, handler):
        self.log_callback = handler

    def Model(self, path, *, backend):
        assert self.open == 0, "the detector and the model are never in memory together"
        self.loaded.append((Path(path).name, backend))
        return _Context(self, self)

    @property
    def capabilities(self):
        return SimpleNamespace(languages=self.languages, max_audio_ms=self.max_audio_ms)

    def supports(self, feature):
        return self.styles

    def session(self, *, n_threads):
        assert 1 <= n_threads <= 4
        return _Context(self)

    def langid_session(self, *, n_threads):
        return _Context(SimpleNamespace(run=self._detect, cancel=lambda: None))

    def _detect(self, samples):
        if self.detector_error:
            raise self.detector_error
        return SimpleNamespace(
            candidates=tuple(SimpleNamespace(code=code, name=name, p=p) for code, name, p in self.heard),
        )

    def cancel(self):
        pass

    def run(self, samples, **kwargs):
        self.runs.append(kwargs)
        if self.error:
            raise self.error
        return SimpleNamespace(
            text=self.text, language=self.language, segments=self.segments, words=self.words,
            timestamp_kind=self.timestamp_kind,
        )


class _Context:
    def __init__(self, target, counted=None):
        self.target = target
        self.counted = counted

    def __enter__(self):
        if self.counted:
            self.counted.open += 1
        return self.target

    def __exit__(self, *exc):
        if self.counted:
            self.counted.open -= 1


@pytest.fixture
def runtime(monkeypatch):
    fake = FakeRuntime()
    monkeypatch.setitem(sys.modules, "transcribe_cpp", fake)
    monkeypatch.setattr(engine, "decode_audio", lambda path: SPEECH)
    return fake


@pytest.fixture
def machine(monkeypatch):
    """Both files downloaded, on a machine with memory to spare."""
    state = SimpleNamespace(installed={"cohere-2b", "language-detector"}, free_gb=16.0)
    monkeypatch.setattr(models, "get_available_memory_gb", lambda: state.free_gb)
    monkeypatch.delenv("RAM_HEADROOM_MB", raising=False)
    monkeypatch.delenv(models.MODEL_VAR, raising=False)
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


WEIGHTS = "cohere-transcribe-2.0-Q4_K_M.gguf"
DETECTOR = "lang-id-voxlingua107-ecapa-F16.gguf"


@pytest.mark.usefixtures("machine")
class TestATranscription:
    def test_the_default_model_and_its_text(self, runtime, audio):
        result = transcribe_audio(audio)
        assert result["status"] == "ok"
        assert (result["model"], result["text"], result["language"]) == ("cohere-2b", "Hello.", "en")
        assert result["duration_seconds"] == 1.0
        assert "segments" not in result and "language_probability" not in result
        assert runtime.loaded == [(DETECTOR, "cpu"), (WEIGHTS, "cpu")]
        assert runtime.log_callback is None, "its progress would reach the model"

    def test_no_timings_unless_they_are_wanted(self, runtime, audio):
        transcribe_audio(audio)
        transcribe_audio(audio, timings=True)
        assert [run["timestamps"] for run in runtime.runs] == ["none", "auto"]

    def test_the_language_heard_is_reported_and_not_forced_on_the_model(self, runtime, audio):
        runtime.heard = [("pl", "Polish", SURE)]
        assert transcribe_audio(audio)["language"] == "pl"
        assert runtime.runs[0]["language"] is None

    def test_every_word_unless_asked_to_clean_up(self, runtime, audio):
        transcribe_audio(audio)
        transcribe_audio(audio, clean=True)
        runtime.styles = False
        transcribe_audio(audio, clean=True)
        assert [run["transcript_style"] for run in runtime.runs] == ["verbatim", "clean", "default"]

    def test_the_configured_model(self, runtime, machine, audio, monkeypatch):
        monkeypatch.setenv(models.MODEL_VAR, "cohere-nano")
        machine.installed.add("cohere-nano")
        assert transcribe_audio(audio)["model"] == "cohere-nano"

    def test_nothing_is_heard(self, runtime, audio):
        runtime.text = " "
        result = transcribe_audio(audio)
        assert (result["status"], result["text"]) == ("ok", "") and "No speech" in result["note"]

    def test_a_silent_recording_loads_nothing(self, runtime, audio, monkeypatch):
        monkeypatch.setattr(engine, "decode_audio", lambda path: Samples(peak=0.0))
        assert transcribe_audio(audio)["text"] == ""
        assert runtime.loaded == []

    def test_quiet_speech_is_not_silence(self, runtime, audio, monkeypatch):
        """A peak at -90 dB, below any real recording of a voice."""
        monkeypatch.setattr(engine, "decode_audio", lambda path: Samples(peak=10 ** (-90 / 20)))
        assert transcribe_audio(audio)["text"] == "Hello."


@pytest.mark.usefixtures("machine")
class TestALanguageTheModelDoesNotKnow:
    def test_a_sure_answer_is_refused_by_name(self, runtime, audio):
        runtime.heard = [("cs", "Czech", SURE)]
        result = transcribe_audio(audio)
        assert (result["status"], result["reason"]) == ("error", "unsupported_language")
        assert (result["language"], result["language_name"]) == ("cs", "Czech")
        assert "Czech" in result["error"] and "--language" in result["error"]
        assert "text" not in result and runtime.runs == []

    def test_two_close_languages_are_refused_together(self, runtime, audio):
        """Neither is likely alone, and the model knows neither."""
        runtime.heard = [("hr", "Croatian", 0.6), ("bs", "Bosnian", 0.3999), ("pl", "Polish", 0.0001)]
        result = transcribe_audio(audio)
        assert (result["reason"], result["language_name"]) == ("unsupported_language", "Croatian or Bosnian")

    @pytest.mark.parametrize("heard", [
        [("lb", "Luxembourgish", 0.99), ("de", "German", engine.MAX_LEFT_FOR_KNOWN)],
        [("ro", "Romanian", 0.9), ("yi", "Yiddish", 0.09), ("de", "German", 0.01)],
    ])
    def test_a_language_the_model_knows_and_the_detector_left_open(self, runtime, audio, heard):
        runtime.heard = heard
        result = transcribe_audio(audio)
        assert (result["text"], result["language"]) == ("Hello.", None)

    def test_an_unsure_answer_is_not_reported(self, runtime, audio):
        runtime.heard = [("de", "German", SURE - 0.01), ("nl", "Dutch", 0.1)]
        assert transcribe_audio(audio)["language"] is None

    def test_a_named_language_skips_the_check(self, runtime, audio):
        runtime.heard = [("cs", "Czech", 1.0)]
        assert transcribe_audio(audio, language="pl")["language"] == "pl"
        assert runtime.loaded == [(WEIGHTS, "cpu")]
        assert runtime.runs[0]["language"] == "pl"

    @pytest.mark.parametrize("failure", ["missing", "raises"])
    def test_a_detector_that_cannot_answer_costs_no_transcript(self, runtime, machine, audio, failure):
        if failure == "missing":
            machine.installed.discard("language-detector")
        else:
            runtime.detector_error = FakeRuntime.Aborted("cancelled")
        assert transcribe_audio(audio)["text"] == "Hello."

    def test_a_model_that_lists_the_language_or_lists_none(self, runtime, audio):
        runtime.heard = [("cs", "Czech", 1.0)]
        runtime.languages = (*KNOWN, "cs")
        assert transcribe_audio(audio)["language"] == "cs"
        runtime.languages = ()
        assert transcribe_audio(audio)["text"] == "Hello."

    @pytest.mark.parametrize(("heard", "listed"), [
        ("iw", "he"), ("jw", "jv"), ("nn", "no"), ("nn", "nb"), ("no", "nn"), ("tl", "fil"), ("zh", "yue"),
        ("pt", "pt-BR"),
    ])
    def test_the_same_language_under_another_code(self, runtime, audio, heard, listed):
        runtime.heard = [(heard, "Its name", 1.0)]
        runtime.languages = ("en", listed)
        assert transcribe_audio(audio)["language"] == listed

    def test_a_named_language_in_the_models_own_spelling(self, runtime, audio):
        runtime.languages = ("en", "pt-BR")
        transcribe_audio(audio, language="pt-br")
        assert runtime.runs[0]["language"] == "pt-BR"

    def test_a_named_language_it_does_not_know(self, runtime, audio):
        result = transcribe_audio(audio, language="cs")
        assert result["status"] == "error"
        assert "'cs'" in result["error"] and "ar, de, el" in result["error"]
        assert runtime.runs == []

    def test_a_model_that_names_the_language_itself(self, runtime, audio):
        runtime.language = "sv"
        assert transcribe_audio(audio)["language"] == "sv"


class TestNoTranscript:
    def _reason(self, audio, said):
        result = transcribe_audio(audio)
        assert result["status"] == "error" and said in result["error"], result
        assert "text" not in result
        return result.get("reason")

    def test_a_model_that_is_not_downloaded_is_not_downloaded_now(self, runtime, machine, audio):
        machine.installed.clear()
        assert self._reason(audio, "istota local-models download cohere-2b") == "not_downloaded"

    def test_too_little_memory_names_the_setting_and_loads_no_smaller_model(self, runtime, machine, audio):
        machine.free_gb = 1.5
        machine.installed.add("cohere-nano")
        assert self._reason(audio, "[transcription] model") == "no_memory"
        assert runtime.loaded == []

    def test_turned_off(self, runtime, machine, audio, monkeypatch):
        monkeypatch.setenv(models.MODEL_VAR, "")
        assert self._reason(audio, "turned off") == "off"

    def test_a_malformed_id(self, runtime, machine, audio, monkeypatch):
        monkeypatch.setenv(models.MODEL_VAR, "../weights.bin")
        assert self._reason(audio, "[transcription] model") == "bad_setting"

    def test_without_the_package(self, machine, audio, monkeypatch):
        monkeypatch.setattr(engine, "decode_audio", lambda path: SPEECH)
        monkeypatch.setitem(sys.modules, "transcribe_cpp", None)
        machine.installed.discard("language-detector")
        assert self._reason(audio, "--extra whisper") == "not_installed"

    def test_a_truncated_answer_is_no_transcript(self, runtime, machine, audio):
        """It is what a language the model does not know ends in, and the text
        before the cut is as wrong as the rest."""
        runtime.error = FakeRuntime.OutputTruncated()
        assert self._reason(audio, "a language it does not know") == "incomplete"

    def test_out_of_time(self, runtime, machine, audio):
        runtime.error = FakeRuntime.Aborted()
        assert self._reason(audio, "in time") == "too_slow"

    def test_too_long_for_the_model(self, runtime, machine, audio):
        runtime.error = FakeRuntime.InputTooLong()
        runtime.max_audio_ms = 24 * 60_000
        assert self._reason(audio, "up to 24 minutes") == "too_long"

    def test_another_failure_keeps_its_message(self, runtime, machine, audio):
        runtime.error = RuntimeError("backend failed")
        assert self._reason(audio, "backend failed") is None


class TestTheTimeLimit:
    def _deadline(self, runtime, monkeypatch, audio, **kwargs):
        seen = {}
        monkeypatch.setattr(engine, "transcribe", lambda *a, **k: seen.update(k) or engine.Transcript("x", None))
        monotonic_spy(monkeypatch, transcribe_module, lambda: 100.0)
        transcribe_audio(audio, language="en", **kwargs)
        return seen["deadline"] - 100.0

    def test_it_grows_with_the_recording(self, runtime, machine, audio, monkeypatch):
        """Three times the length: the slowest documented model needs 1.2."""
        monkeypatch.setattr(engine, "decode_audio", lambda path: Samples(seconds=600))
        assert self._deadline(runtime, monkeypatch, audio) == 60 + 3 * 600

    def test_a_voice_message_gets_what_its_caller_has(self, runtime, machine, audio, monkeypatch):
        assert self._deadline(runtime, monkeypatch, audio, within=33.0) == 33.0

    def test_a_run_past_it_is_cancelled(self, runtime):
        cancelled = threading.Event()
        runtime.cancel = cancelled.set

        def run(samples, **kwargs):
            # The library forgets a cancel from before the run.
            cancelled.clear()
            assert cancelled.wait(20)
            raise FakeRuntime.Aborted
        runtime.run = run
        with pytest.raises(engine.TranscriptionError):
            engine.transcribe(Path("/w"), SPEECH, name="m", deadline=0.0)


def _word(start, end, text):
    return {"start": start, "end": end, "word": text}


class TestSubtitles:
    def test_words_break_at_sentences_and_pauses(self):
        cues = subtitle_cues([{
            "start": 0.0, "end": 9.0, "text": 'One two. "Three" four five',
            "words": [_word(0, .4, "One"), _word(.5, .9, "two."), _word(1.0, 1.4, '"Three"'), _word(1.5, 1.9, "four"),
                      _word(4.0, 4.4, "five")],
        }])
        assert [(c["start"], c["end"], c["text"]) for c in cues] == [
            (0, .9, "One two."), (1.0, 1.9, '"Three" four'), (4.0, 4.4, "five"),
        ]

    def test_a_long_sentence_is_split(self):
        words = [_word(i * .3, i * .3 + .3, "word") for i in range(60)]
        cues = subtitle_cues([{"start": 0, "end": 18, "text": " ".join(["word"] * 60), "words": words}])
        assert len(cues) >= 3
        assert all(c["end"] - c["start"] <= 7.0 and len(c["text"]) <= 84 for c in cues)
        assert " ".join(c["text"] for c in cues) == " ".join(["word"] * 60)

    def test_a_language_without_spaces_gets_none(self):
        cues = subtitle_cues([{
            "start": 0, "end": 2, "text": "今日は雨です。明日", "words": [_word(0, .5, "今日は"), _word(.5, 1, "雨です。"), _word(1, 2, "明日")],
        }])
        assert [c["text"] for c in cues] == ["今日は雨です。", "明日"]

    def test_segments_where_the_model_gives_no_words(self):
        segments = [{"start": 0.0, "end": 2.0, "text": "Hello there.", "words": []}]
        assert subtitle_cues(segments) == [{"start": 0.0, "end": 2.0, "text": "Hello there."}]

    @pytest.mark.parametrize("segments", [[], [{"start": 0.0, "end": 0.0, "text": "Hello.", "words": []}]])
    def test_no_timings_at_all(self, segments):
        with pytest.raises(ValueError, match="no timings"):
            subtitle_cues(segments)

    @pytest.mark.usefixtures("machine")
    def test_the_runtime_s_own_timings(self, runtime, audio):
        runtime.timestamp_kind = "word"
        runtime.segments = (SimpleNamespace(t0_ms=0, t1_ms=900, text=" Hello there."),)
        runtime.words = (
            SimpleNamespace(t0_ms=100, t1_ms=400, text=" Hello", seg_index=0),
            SimpleNamespace(t0_ms=500, t1_ms=900, text=" there.", seg_index=0),
        )
        segments = transcribe_audio(audio, timings=True)["segments"]
        assert segments == [{
            "start": 0.0, "end": 0.9, "text": "Hello there.",
            "words": [_word(.1, .4, "Hello"), _word(.5, .9, "there.")],
        }]


def test_the_language_table_is_only_for_codes_that_differ():
    assert engine._known("de", KNOWN) == "de"
    assert engine._known("cs", KNOWN) is None
    assert engine._known("gl", KNOWN) is None, "Galician is not Portuguese"


@pytest.mark.ml
class TestTheRealDecoder:
    """Needs the `whisper` extra, and no model."""

    @pytest.mark.parametrize("name, codec, rate", [
        ("voice.ogg", "libopus", 48_000), ("memo.m4a", "aac", 44_100),
        ("call.mp3", "libmp3lame", 44_100), ("old.wav", "pcm_s16le", 16_000),
    ])
    def test_a_recording_becomes_mono_samples(self, tmp_path, name, codec, rate):
        import av
        import numpy as np

        tone = 0.4 * np.sin(2 * np.pi * 440 * np.arange(rate * 2) / rate).astype(np.float32)
        with av.open(str(tmp_path / name), "w") as container:
            stream = container.add_stream(codec, rate=rate, layout="mono")
            resampler = av.AudioResampler(
                format=stream.codec_context.format.name, layout="mono", rate=rate,
                frame_size=stream.codec_context.frame_size or 1024,
            )
            frame = av.AudioFrame.from_ndarray(tone.reshape(1, -1), format="flt", layout="mono")
            frame.sample_rate = rate
            for piece in [*resampler.resample(frame), *resampler.resample(None)]:
                container.mux(stream.encode(piece))
            container.mux(stream.encode(None))

        samples = engine.decode_audio(tmp_path / name)
        assert len(samples) == pytest.approx(2 * engine.SAMPLE_RATE, rel=0.05)
        middle = samples[engine.SAMPLE_RATE // 2:engine.SAMPLE_RATE]
        assert np.abs(middle).max() == pytest.approx(0.4, abs=0.05)

    def test_a_title_that_is_not_utf_8_does_not_lose_the_recording(self, tmp_path):
        import struct
        import wave

        path = tmp_path / "memo.wav"
        with wave.open(str(path), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(engine.SAMPLE_RATE)
            out.writeframes(b"\x00\x10" * engine.SAMPLE_RATE)
        written = path.read_bytes()
        title = "Zażółć!!".encode("iso-8859-2")
        info = b"INFO" + b"INAM" + struct.pack("<I", len(title)) + title
        body = b"WAVE" + b"LIST" + struct.pack("<I", len(info)) + info + written[12:]
        path.write_bytes(b"RIFF" + struct.pack("<I", len(body)) + body)

        assert len(engine.decode_audio(path)) == engine.SAMPLE_RATE


@pytest.mark.ml
class TestTheRealModels:
    """Needs the `whisper` extra. Downloads 528 MB for `cohere-nano` and 45 MB for
    the detector; `cohere-2b` (1.4 GB) is used when it is there already."""

    SENTENCES = {
        "pl": "jakiekolwiek korekty lub żądania powinny trafiać najpierw do biura podróży "
              "a nie bezpośrednio do hotelu",
        "en": "when you call someone who is thousands of miles away you are using a satellite",
    }

    @pytest.fixture(params=["cohere-nano", "cohere-2b"])
    def model(self, request, monkeypatch):
        record = local_models.SPEECH_MODELS[request.param]
        if request.param == "cohere-2b" and local_models.local_copy(record) is None:
            pytest.skip("cohere-2b is not downloaded")
        local_models.fetch_model(record)
        local_models.fetch_model(local_models.LANGUAGE_DETECTOR)
        monkeypatch.setenv(models.MODEL_VAR, request.param)
        return request.param

    @pytest.mark.parametrize("language", ["pl", "en"])
    def test_a_short_clip(self, model, language):
        result = transcribe_audio(str(CLIPS / f"{language}.ogg"), timings=True)
        assert result["status"] == "ok", result
        assert result["language"] == language
        assert re.sub(r"[^\w ]", "", result["text"].lower()) == self.SENTENCES[language]
        cues = subtitle_cues(result["segments"])
        assert cues[-1]["end"] <= result["duration_seconds"] + 0.5
        assert " ".join(c["text"] for c in cues) == result["text"]

    @pytest.mark.parametrize("sound", ["silence", "noise"])
    def test_no_speech_gives_no_text(self, model, sound, monkeypatch):
        if model == "cohere-nano" and sound == "noise":
            pytest.skip("a documented limit of cohere-nano")
        import numpy as np

        samples = np.zeros(8 * 16_000, dtype=np.float32)
        if sound == "noise":
            samples = np.random.default_rng(0).normal(0, 0.01, samples.size).astype(np.float32)
        monkeypatch.setattr(engine, "decode_audio", lambda path: samples)
        result = transcribe_audio(str(CLIPS / "en.ogg"))
        assert (result["status"], result["text"]) == ("ok", "")

    def test_the_daemons_own_child(self, model):
        """With its cleaned environment."""
        result = transcribe_audio_out_of_process(str(CLIPS / "pl.ogg"), model, deferred_dir=CLIPS)
        assert result["status"] == "ok", result
        assert (result["model"], result["language"]) == (model, "pl")
