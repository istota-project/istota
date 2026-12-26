"""Core transcription logic: faster-whisper, and Cohere Transcribe when named."""

import time
from pathlib import Path

from istota.skills.whisper.models import cohere_file, is_cohere, model_directory, select_model


def transcribe_audio(
    path: str,
    model: str = "auto",
    language: str | None = None,
    voice_seconds: float | None = None,
) -> dict:
    """Transcribe an audio file.

    faster-whisper does it, unless `model` names a Cohere model, or this is a
    voice message, with `voice_seconds` to do it in and the model left to us, and
    `voice.transcribe` takes it.
    A result from Cohere has no `segments`.

    Returns a result dict with status, model used, detected language,
    duration, processing time, text, and segments.
    """
    audio_path = Path(path)
    if not audio_path.exists():
        return {"status": "error", "error": f"Audio file not found: {path}"}
    # Regular-ness, not just existence. Since ISSUE-447 `audio_path` arrives
    # resolved and inside a root, which establishes that it *is* there and
    # nothing more: `exists()` is true of a directory and of a fifo, and the
    # workspace is bound read-write into the sandbox, so a model-made fifo
    # would block a host-side proxy worker for the whole skill-proxy timeout.
    # A directory also makes `--save` derive `{dir}.txt`, a sibling of the
    # directory rather than a child — outside the roots when the directory is
    # a root itself. That half is no longer this guard's to catch: since
    # ISSUE-453 the derived destination is resolved before the transcription
    # runs, so a directory passed with `--save` is refused there and reaches
    # here only without it. The same guard `health attach-document` and
    # `memory_search index file` carry, for the first reason.
    if not audio_path.is_file():
        return {"status": "error", "error": f"Not a regular file: {path}"}

    if voice_seconds is not None and model == "auto":
        from istota.skills.whisper import voice

        start = time.monotonic()
        heard = voice.transcribe(audio_path, language, voice_seconds)
        if heard is not None:
            return {
                "status": "ok",
                "model": heard.model,
                "language": heard.language,
                "language_probability": None if heard.probability is None else round(heard.probability, 4),
                "duration_seconds": round(heard.seconds, 2),
                "processing_seconds": round(time.monotonic() - start, 2),
                "text": heard.text,
            }

    if is_cohere(model):
        return _transcribe_with_cohere(audio_path, model, language)

    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return {
            "status": "error",
            "error": "faster-whisper not installed. Install with: uv sync --extra whisper",
        }

    try:
        model_name = select_model(model)
    except ValueError as e:
        return {"status": "error", "error": str(e)}

    start = time.monotonic()
    whisper_model = WhisperModel(str(model_directory(model_name)), device="cpu", compute_type="int8")
    segments_iter, info = whisper_model.transcribe(
        str(audio_path),
        language=language,
        beam_size=5,
        word_timestamps=True,
    )

    segments = []
    full_text_parts = []
    for seg in segments_iter:
        words = []
        if seg.words:
            words = [
                {"start": w.start, "end": w.end, "word": w.word, "probability": round(w.probability, 4)}
                for w in seg.words
            ]
        segment_data = {
            "start": seg.start,
            "end": seg.end,
            "text": seg.text.strip(),
            "words": words,
        }
        segments.append(segment_data)
        full_text_parts.append(seg.text.strip())

    elapsed = time.monotonic() - start

    return {
        "status": "ok",
        "model": model_name,
        "language": info.language,
        "language_probability": round(info.language_probability, 4),
        "duration_seconds": round(info.duration, 2),
        "processing_seconds": round(elapsed, 2),
        "text": " ".join(full_text_parts),
        "segments": segments,
    }


def _transcribe_with_cohere(audio_path: Path, model: str, language: str | None) -> dict:
    from istota.skills.whisper import cohere

    if language and language not in cohere.LANGUAGES:
        return {
            "status": "error",
            "error": f"'{model}' does not know the language '{language}'. "
                     f"It knows: {', '.join(sorted(cohere.LANGUAGES))}. Use a Whisper model",
        }
    try:
        select_model(model)
        weights = cohere_file(model)
        start = time.monotonic()
        samples = cohere.decode_audio(audio_path)
        text = cohere.transcribe(weights, samples, language)
    except ImportError:
        return {
            "status": "error",
            "error": "transcribe-cpp not installed. Install with: uv sync --extra whisper",
        }
    except Exception as e:
        return {"status": "error", "error": str(e) or type(e).__name__}
    return {
        "status": "ok",
        "model": model,
        # It does not report what it heard, so this is what it was told.
        "language": language,
        "language_probability": None,
        "duration_seconds": round(len(samples) / cohere.SAMPLE_RATE, 2),
        "processing_seconds": round(time.monotonic() - start, 2),
        "text": text,
    }


def format_srt(segments: list[dict]) -> str:
    """Format segments as SRT subtitle format."""
    lines = []
    for i, seg in enumerate(segments, 1):
        start = _format_timestamp_srt(seg["start"])
        end = _format_timestamp_srt(seg["end"])
        lines.append(f"{i}")
        lines.append(f"{start} --> {end}")
        lines.append(seg["text"])
        lines.append("")
    return "\n".join(lines)


def format_vtt(segments: list[dict]) -> str:
    """Format segments as WebVTT subtitle format."""
    lines = ["WEBVTT", ""]
    for seg in segments:
        start = _format_timestamp_vtt(seg["start"])
        end = _format_timestamp_vtt(seg["end"])
        lines.append(f"{start} --> {end}")
        lines.append(seg["text"])
        lines.append("")
    return "\n".join(lines)


def _format_timestamp_srt(seconds: float) -> str:
    """Format seconds as SRT timestamp: HH:MM:SS,mmm"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _format_timestamp_vtt(seconds: float) -> str:
    """Format seconds as WebVTT timestamp: HH:MM:SS.mmm"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
