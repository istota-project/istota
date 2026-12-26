"""Which engine transcribes a voice message, and in which language.

Cohere Transcribe knows 14 languages and says nothing when it is given another:
it writes nonsense. So a language detector listens first, and Cohere gets the
recording only when the detector is sure of one of the 14. Everything else, and
every failure, is Whisper's.
"""

from __future__ import annotations

import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib import local_models
from istota.skills.whisper import cohere, models
from istota.skills.whisper.out_of_process import STARTED

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger("istota.whisper.voice")

#: Below this the detector's answer is not used. On 1,074 public clips in 27
#: languages, cut to 3 seconds: 86% of the 14 reached Cohere, 1 in the wrong
#: language, and 2 of 518 clips in other languages did. From 5 seconds, 93% and
#: none. Silence and noise score below 0.5.
MIN_CONFIDENCE = 0.9

#: Longer recordings are Whisper's. The memory for the samples and the run grows
#: with the length.
LONGEST_SECONDS = 600.0

#: How much of the time for the message Cohere may take. The rest is Whisper's.
SHARE = 0.5


@dataclass(frozen=True)
class VoiceResult:
    model: str
    text: str
    language: str
    probability: float | None
    seconds: float


def detect_language(samples: np.ndarray) -> tuple[str, float]:
    """The likeliest of the detector's 107 languages, and its probability. It
    has no "none of them", and hears the first 30 seconds."""
    files = local_models.local_copy(local_models.LANGUAGE_DETECTOR)
    if files is None:
        raise local_models.ModelFileError("the language detector is not downloaded")
    runtime = cohere.load_runtime()
    with runtime.Model(next(iter(files.values())), backend="cpu") as model:
        with model.langid_session(n_threads=local_models.model_threads()) as session:
            best = session.run(samples).candidates[0]
    return best.code, best.p


def transcribe(path: Path, language: str | None, seconds: float) -> VoiceResult | None:
    """The message through Cohere, or None when it is Whisper's to do. `seconds`
    is what the caller has for the message, Whisper's turn included.

    Never raises: whatever goes wrong here, the message still gets a transcript.
    """
    try:
        return _transcribe(path, language, time.monotonic() + seconds * SHARE)
    except Exception as e:
        logger.warning("Voice message left to Whisper: %s", str(e) or type(e).__name__)
        return None


def _transcribe(path: Path, language: str | None, deadline: float) -> VoiceResult | None:
    if language and language not in cohere.LANGUAGES:
        return None
    # First, and cheap: most installs have none of these files.
    name = models.voice_model()
    if name is None:
        return None
    weights = models.cohere_file(name)
    samples = cohere.decode_audio(path, longest_seconds=LONGEST_SECONDS)
    print(STARTED, file=sys.stderr, flush=True)
    probability = None
    if not language:
        language, probability = detect_language(samples)
        if language not in cohere.LANGUAGES or probability < MIN_CONFIDENCE:
            logger.info("Voice message left to Whisper: heard %s at %.2f", language, probability)
            return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("no time left")
    text = cohere.transcribe(weights, samples, language, clean=True, limit_seconds=left)
    if not text:
        raise ValueError("cohere returned no text")
    return VoiceResult(name, text, language, probability, len(samples) / cohere.SAMPLE_RATE)
