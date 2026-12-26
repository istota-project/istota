"""Speech to text through `transcribe-cpp`, on 16 kHz mono samples.

One model does the whole recording. A small language detector hears it first, and
its only say is to refuse a language the model does not know: most speech models
write plausible nonsense for one, and say nothing. What it can do is read from
`Model.capabilities` and `Model.supports`, never from its name, so any model the
runtime knows works. The runtime takes samples and not files, so the decoding is
here. Both are imported inside the functions, and the model runs on the CPU
only: the memory figures in `lib/local_models.py` were measured there.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib import local_models

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger("istota.whisper.engine")

SAMPLE_RATE = 16_000

#: The most the detector may leave for all the languages a model knows together
#: before the recording is refused. Of 1400 clips in the 14 languages of the
#: default model, 100 each, this refused none of 3 seconds or longer, and 6 cut to
#: 1.5 seconds. Of 1020 in 34 others it refused 49% at 1.5 seconds, 70% at 3 and
#: 82% whole. Asking for one sure answer instead does worse: Croatian and Serbian
#: share theirs with each other.
MAX_LEFT_FOR_KNOWN = 0.0005

#: How sure the detector has to be of one language to report it, or to name it alone.
MIN_CONFIDENCE = 0.9

#: What a speech model may call a language, where the detector's code is an old
#: one or the two draw the line between close languages differently.
_KNOWN_AS = {
    "iw": ("he", "iw"),
    "jw": ("jv", "jw"),
    "no": ("no", "nb", "nn"),
    "nn": ("nn", "no", "nb"),
    "tl": ("tl", "fil"),
    "zh": ("zh", "cmn", "yue"),
}

#: Half a step of 16-bit audio. A recording that never reaches it comes from a
#: muted microphone, and is not given to a model: `cohere-nano` answered one with
#: a sentence. Loudness tells no more than that. Speech 3 dB above this was
#: transcribed correctly, and a hum far above it is not speech.
_SILENCE = 2 ** -16


class TranscriptionError(RuntimeError):
    """The recording cannot be transcribed, for a reason a person can act on.
    `reason` is a word for the caller, and `heard` the language that was refused."""

    def __init__(self, message: str, reason: str, heard: Heard | None = None):
        super().__init__(message)
        self.reason = reason
        self.heard = heard


@dataclass(frozen=True)
class Heard:
    """What the detector made of a recording: every language it knows as its code
    (its own, see `_KNOWN_AS`), its name and its share of 1, likeliest first."""

    languages: tuple[tuple[str, str, float], ...]

    @property
    def code(self) -> str:
        return self.languages[0][0]

    @property
    def name(self) -> str:
        """The language, or the two likeliest where neither is certain."""
        first, *rest = self.languages
        return first[1] if first[2] >= MIN_CONFIDENCE or not rest else f"{first[1]} or {rest[0][1]}"


@dataclass(frozen=True)
class Transcript:
    text: str
    language: str | None  # None when the model does not say
    #: Each with `start`, `end`, `text` and `words`, in seconds. Empty when no
    #: timings were asked for or the model has none.
    segments: list[dict] = field(default_factory=list)


def decode_audio(path: Path) -> np.ndarray:
    """The recording as mono samples. Raises ValueError on one without audio."""
    import av
    import numpy as np

    pieces = []
    with av.open(str(path), metadata_errors="ignore") as container:
        if not container.streams.audio:
            raise ValueError("the file has no audio")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        for packet in container.demux(audio=0):
            try:
                frames = packet.decode()
            except av.error.InvalidDataError:
                continue  # damaged; the next one may be whole
            for frame in frames:
                pieces.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(frame))
        pieces.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(None))
    if not pieces:
        raise ValueError("the file has no audio")
    return np.concatenate(pieces)


def is_silent(samples: np.ndarray) -> bool:
    return max(float(samples.max()), -float(samples.min())) < _SILENCE


def load_runtime():
    import transcribe_cpp

    # It writes its progress to stderr, which reaches the model from a skill. One
    # line, about the CPU backend, comes while it is imported.
    transcribe_cpp.set_log_callback(None)
    return transcribe_cpp


def hear_language(samples: np.ndarray, weights: Path, *, seconds: float) -> Heard | None:
    """What the detector makes of the recording, or None when it cannot say within
    `seconds`. The detector is gone from memory when this returns."""
    try:
        runtime = load_runtime()
        with runtime.Model(weights, backend="cpu") as model:
            with model.langid_session(n_threads=local_models.model_threads()) as session:
                with _cancelled_after(session, seconds):
                    found = session.run(samples).candidates
    except Exception as e:  # noqa: BLE001 - a recording is never lost to this check
        logger.info("The language of the recording is not known: %s", str(e) or type(e).__name__)
        return None
    return Heard(tuple((c.code, c.name, c.p) for c in found)) if found else None


def _is_foreign(heard: Heard, known) -> bool:
    """Whether the detector rules out every language the model knows."""
    left = sum(p for code, _, p in heard.languages if _known(code, known) is not None)
    return bool(known) and left < MAX_LEFT_FOR_KNOWN


def _known(code: str, languages) -> str | None:
    """The model's own code for a language the detector calls `code`, if it has one."""
    names = _KNOWN_AS.get(code, (code,))
    return next((known for known in languages if known.lower().split("-")[0] in names), None)


@contextlib.contextmanager
def _cancelled_after(session, seconds: float):
    done = threading.Event()

    def cancel() -> None:
        # Again until it stops: a run clears a cancel that came before it began.
        wait = max(0.0, seconds)
        while not done.wait(wait):
            session.cancel()
            wait = 0.5

    threading.Thread(target=cancel, daemon=True).start()
    try:
        yield
    finally:
        done.set()


def transcribe(
    weights: Path, samples: np.ndarray, *, name: str, language: str | None = None,
    heard: Heard | None = None, timings: bool = False, clean: bool = False, deadline: float,
) -> Transcript:
    """The recording's text, and its timings when `timings` asks for them, which
    takes longer. `clean` leaves out "um", repetitions and false starts where the
    model can. The run is cancelled at `deadline`, on the monotonic clock.

    `heard` is what the detector made of it, and only counts without `language`.
    When it rules out every language the model lists, the recording is refused.
    One it is sure of is reported and not forced on the model.
    """
    runtime = load_runtime()
    with runtime.Model(weights, backend="cpu") as model:
        known = model.capabilities.languages
        knows = f"{name} knows: {', '.join(sorted(known))}"
        # The command line has it in lower case, and a model may list `pt-BR`.
        language = next((code for code in known if code.lower() == language), language)
        if language and known and language not in known:
            raise TranscriptionError(
                f"{name} does not know the language {language!r}. {knows}", "unsupported_language",
            )
        language_heard = None
        if heard is not None and not language:
            if heard.languages[0][2] >= MIN_CONFIDENCE:
                language_heard = _known(heard.code, known)
            if _is_foreign(heard, known):
                raise TranscriptionError(
                    f"The recording sounds like {heard.name}, which {name} does not know, so there is no transcript. "
                    f"{knows}. If it is in one of those, name it with --language",
                    "unsupported_language", heard,
                )
        style = "clean" if clean else "verbatim"
        with model.session(n_threads=local_models.model_threads()) as session:
            try:
                with _cancelled_after(session, deadline - time.monotonic()):
                    result = session.run(
                        samples, language=language, timestamps="auto" if timings else "none",
                        transcript_style=style if model.supports("transcript_style") else "default",
                    )
            except runtime.OutputTruncated as e:
                raise TranscriptionError(
                    f"{name} could not finish this recording. That happens when the speech is in a language "
                    f"it does not know. {knows}", "incomplete",
                ) from e
            except runtime.Aborted as e:
                raise TranscriptionError(
                    f"{name} did not finish in time. A shorter recording may work, or a faster model in "
                    "[transcription] model", "too_slow",
                ) from e
            except runtime.InputTooLong as e:
                longest = model.capabilities.max_audio_ms
                limit = f" It takes up to {longest // 60_000} minutes." if longest else ""
                raise TranscriptionError(f"The recording is too long for {name}.{limit}", "too_long") from e
    return Transcript(
        text=result.text.strip(), language=result.language or language or language_heard,
        segments=_segments(result) if timings and result.timestamp_kind != "none" else [],
    )


def _segments(result) -> list[dict]:
    return [
        {
            "start": segment.t0_ms / 1000,
            "end": segment.t1_ms / 1000,
            "text": segment.text.strip(),
            "words": [
                {"start": word.t0_ms / 1000, "end": word.t1_ms / 1000, "word": word.text.strip()}
                for word in result.words if word.seg_index == index
            ],
        }
        for index, segment in enumerate(result.segments)
    ]
