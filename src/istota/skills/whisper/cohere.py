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


def decode_audio(path: Path, *, longest_seconds: float | None = None) -> np.ndarray:
    """The recording as mono samples. Raises ValueError on one without audio, or
    as soon as it is longer than `longest_seconds`."""
    import av
    import numpy as np

    pieces = []
    decoded = 0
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
                for out in resampler.resample(frame):
                    pieces.append(out.to_ndarray().reshape(-1))
                    decoded += out.samples
            if longest_seconds is not None and decoded > longest_seconds * SAMPLE_RATE:
                raise ValueError(f"longer than {longest_seconds:.0f} seconds")
        pieces.extend(out.to_ndarray().reshape(-1) for out in resampler.resample(None))
    if not pieces:
        raise ValueError("the file has no audio")
    return np.concatenate(pieces)


def load_runtime():
    import transcribe_cpp

    # It writes its progress to stderr, which reaches the model from a skill. One
    # line, about the CPU backend, comes while it is imported.
    transcribe_cpp.set_log_callback(None)
    return transcribe_cpp


def transcribe(
    weights: Path, samples: np.ndarray, language: str | None, *, clean: bool = False,
    limit_seconds: float = float("inf"),
) -> str:
    """The recording's text. `clean` leaves out "um", repetitions and false starts.
    Raises when the run takes longer than `limit_seconds`."""
    runtime = load_runtime()
    with runtime.Model(weights, backend="cpu") as model:
        with model.session(n_threads=local_models.model_threads()) as session:
            limit = threading.Timer(
                min(limit_seconds, _GRACE_SECONDS + len(samples) / SAMPLE_RATE), session.cancel,
            )
            limit.daemon = True
            limit.start()
            try:
                result = session.run(
                    samples, language=language, transcript_style="clean" if clean else "verbatim",
                )
            finally:
                limit.cancel()
    return result.text.strip()
