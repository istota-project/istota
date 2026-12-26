"""One recording through the configured model, and subtitles from its timings."""

import time
from pathlib import Path

from istota.skills.whisper import engine, models

#: A run asked for by a command ends after this long plus this many times the
#: recording's length. The slowest model in the documentation needs up to 1.2
#: times the length.
_GRACE_SECONDS = 60.0
_TIMES_LENGTH = 3.0

#: The part of the time the language detector may take. It needs well under a
#: second, and hears the first 30 seconds only.
_DETECTOR_SHARE = 0.1

#: A subtitle ends at the end of a sentence, before a pause this long, or before
#: it is longer than two lines of 42 characters or 7 seconds.
_PAUSE_SECONDS = 0.7
_CUE_CHARACTERS = 84
_CUE_SECONDS = 7.0
_SENTENCE_ENDS = (".", "!", "?", "…", "。", "！", "？", "؟")
_CLOSING_MARKS = "\"'”’»)]」』"


def transcribe_audio(
    path: str,
    language: str | None = None,
    *,
    timings: bool = False,
    clean: bool = False,
    within: float | None = None,
) -> dict:
    """Transcribe an audio file with the configured model.

    `segments` is in the result only when `timings` asks for it. `within` is how
    many seconds the caller has, and otherwise the limit grows with the length
    of the recording.

    Returns a result dict with status, and on success the model, language (None
    when the model does not report one), duration, processing time and text.
    """
    start = time.monotonic()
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

    try:
        model, weights = models.ready_weights(models.configured_id())
        samples = engine.decode_audio(audio_path)
        seconds = len(samples) / engine.SAMPLE_RATE
        if engine.is_silent(samples):
            transcript = engine.Transcript("", language)
        else:
            deadline = start + (within if within is not None else _GRACE_SECONDS + _TIMES_LENGTH * seconds)
            detector = None if language else models.detector_weights()
            transcript = engine.transcribe(
                weights, samples, name=model.name, language=language, timings=timings, clean=clean,
                heard=detector and engine.hear_language(
                    samples, detector, seconds=(deadline - time.monotonic()) * _DETECTOR_SHARE,
                ),
                deadline=deadline,
            )
    except ImportError as e:
        return {
            "status": "error",
            "error": f"Speech transcription is not installed ({e}). Install with: uv sync --extra whisper",
            "reason": "not_installed",
        }
    except (models.ModelUnavailable, engine.TranscriptionError) as e:
        failed = {"status": "error", "error": str(e), "reason": e.reason}
        if (heard := getattr(e, "heard", None)) is not None:
            failed |= {"language": heard.code, "language_name": heard.name}
        return failed
    except Exception as e:  # noqa: BLE001 - the decoder and the runtime raise many kinds
        return {"status": "error", "error": str(e) or type(e).__name__}

    result = {
        "status": "ok",
        "model": model.name,
        "language": transcript.language,
        "duration_seconds": round(seconds, 2),
        "processing_seconds": round(time.monotonic() - start, 2),
        "text": transcript.text,
    }
    if not transcript.text:
        result["note"] = "No speech was heard in the recording"
    if timings:
        result["segments"] = transcript.segments
    return result


def subtitle_cues(segments: list[dict]) -> list[dict]:
    """`start`, `end` and `text` of each subtitle: from the words where the model
    gave any, and otherwise its own segments. Raises ValueError with neither."""
    cues = []
    for segment in segments:
        if segment["words"]:
            cues.extend(_cues_from_words(segment))
        elif segment["text"] and segment["end"] > segment["start"]:
            cues.append({key: segment[key] for key in ("start", "end", "text")})
    if not cues:
        raise ValueError("the model gives no timings, so there are no subtitles")
    return cues


def _cues_from_words(segment: dict) -> list[dict]:
    cues: list[dict] = []
    for word, text in _spaced(segment):
        cue = cues[-1] if cues else None
        if (
            cue is None
            or cue["text"].rstrip(_CLOSING_MARKS).endswith(_SENTENCE_ENDS)
            or word["start"] - cue["end"] >= _PAUSE_SECONDS
            or len(cue["text"]) + len(text) > _CUE_CHARACTERS
            or word["end"] - cue["start"] > _CUE_SECONDS
        ):
            cues.append({"start": word["start"], "end": word["end"], "text": text.lstrip()})
        else:
            cue["text"] += text
            cue["end"] = max(cue["end"], word["end"])
    return cues


def _spaced(segment: dict):
    """Each word with what stands before it in the segment's text, which is
    nothing in a language written without spaces."""
    text, at = segment["text"], 0
    for word in segment["words"]:
        found = text.find(word["word"], at)
        if found < 0:
            yield word, f" {word['word']}"
            continue
        yield word, text[at:found] + word["word"]
        at = found + len(word["word"])


def format_srt(cues: list[dict]) -> str:
    """Format cues as SRT subtitle format."""
    lines = []
    for i, cue in enumerate(cues, 1):
        start = _format_timestamp_srt(cue["start"])
        end = _format_timestamp_srt(cue["end"])
        lines.append(f"{i}")
        lines.append(f"{start} --> {end}")
        lines.append(cue["text"])
        lines.append("")
    return "\n".join(lines)


def format_vtt(cues: list[dict]) -> str:
    """Format cues as WebVTT subtitle format."""
    lines = ["WEBVTT", ""]
    for cue in cues:
        start = _format_timestamp_vtt(cue["start"])
        end = _format_timestamp_vtt(cue["end"])
        lines.append(f"{start} --> {end}")
        lines.append(cue["text"])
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
