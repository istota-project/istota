"""Cohere Transcribe 2 through `transcribe-cpp`, on 16 kHz mono samples.

The runtime takes samples and not files, so the decoding is here. It is imported
inside the functions, as faster-whisper is, and used on the CPU only: the memory
figures in `lib/local_models.py` were measured there.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import TYPE_CHECKING

from istota.lib import local_models

if TYPE_CHECKING:
    import numpy as np

SAMPLE_RATE = 16_000

LANGUAGES = frozenset(
    {"ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh"}
)

#: A run is cancelled after this long plus the length of the recording. Two
#: threads needed about a sixth of the recording's length.
_GRACE_SECONDS = 60.0


def decode_audio(path: Path) -> np.ndarray:
    import av
    import numpy as np

    pieces = []
    with av.open(str(path), metadata_errors="ignore") as container:
        if not container.streams.audio:
            raise ValueError("the file has no audio")
        resampler = av.AudioResampler(format="flt", layout="mono", rate=SAMPLE_RATE)
        frames = container.decode(audio=0)
        while True:
            try:
                frame = next(frames)
            except StopIteration:
                break
            except av.error.InvalidDataError:
                continue  # one damaged packet, as faster-whisper treats it
            pieces.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(frame))
        pieces.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(None))
    if not pieces:
        raise ValueError("the file has no audio")
    return np.concatenate(pieces)


def _runtime():
    import transcribe_cpp

    # It writes its progress to stderr, which reaches the model from a skill.
    transcribe_cpp.set_log_callback(None)
    return transcribe_cpp


def transcribe(
    weights: Path, samples: np.ndarray, language: str | None, *, clean: bool = False,
) -> str:
    """The recording's text. `clean` leaves out "um", repetitions and false starts."""
    runtime = _runtime()
    with runtime.Model(weights, backend="cpu") as model:
        with model.session(n_threads=local_models.model_threads()) as session:
            limit = threading.Timer(_GRACE_SECONDS + len(samples) / SAMPLE_RATE, session.cancel)
            limit.daemon = True
            limit.start()
            try:
                result = session.run(
                    samples, language=language, transcript_style="clean" if clean else "verbatim",
                )
            finally:
                limit.cancel()
    return result.text.strip()
