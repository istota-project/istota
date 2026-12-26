---
name: whisper
triggers: [transcribe, whisper, audio, voice, speech, dictation, recording, voice memo]
description: Local transcription of speech in audio files, and subtitles
cli: true
file_types: [mp3, wav, ogg, flac, m4a, opus, webm, weba, mp4, aac, wma]
companion_skills: [untrusted_input]
dependencies: [transcribe_cpp]
env: [{"var":"ISTOTA_TRANSCRIPTION_MODEL","from":"setup_env","proxy_only":true}]
egress: local
---
# Speech transcription

Turn speech in an audio file into text on this server. The operator chose one speech model for the install, and you cannot pick another. A voice message in the conversation has been transcribed before you see it, or its prompt says why not.

```bash
istota-skill whisper transcribe /path/to/audio.wav
istota-skill whisper transcribe /path/to/audio.wav --no-segments        # the text without timings, faster
istota-skill whisper transcribe /path/to/audio.wav --language en        # when you know the language
istota-skill whisper transcribe /path/to/audio.wav --output srt --save  # or vtt, text
istota-skill whisper models                                             # the model, and whether it is ready
```

```json
{
  "status": "ok",
  "model": "cohere-2b",
  "language": "en",
  "duration_seconds": 45.2,
  "processing_seconds": 9.3,
  "text": "Hello, this is a test.",
  "segments": [
    {"start": 0.0, "end": 3.5, "text": "Hello, this is a test.", "words": [{"start": 0.3, "end": 0.6, "word": "Hello,"}]}
  ]
}
```

- `language` is `null` when it is not known. An empty `text` means no speech was heard.
- `--output srt` and `vtt` put the subtitles in `formatted_output`. `segments` is in the JSON output only.
- `--clean` leaves out "um", repetitions and false starts.
- `--save` writes beside the audio, so it only works where you could write yourself: a recording in the user's workspace, in this room's directory or in the task's own deferred directory saves. An attachment you were sent is a read-only copy, and `--save` is refused for it. Copy the audio into the workspace and transcribe that, or write the transcript where you want it.

## Languages, and when not to trust the text

The default models know 14 languages: ar, de, el, en, es, fr, it, ja, ko, nl, pl, pt, vi, zh. Another model may know others, and an error lists them.

- **Another language is usually refused by name** (`"reason": "unsupported_language"`). Tell the user which language was heard and that this server cannot transcribe it, and ask for the text. If they say the guess is wrong, run it again with `--language` and the right code.
- **Sometimes it is not recognised**, most often in a message of a few seconds. The text is then fluent, wrong, and looks like Polish or another of the 14, with nothing to mark it. If a transcript makes no sense, or the user is known to speak a language outside the list, say that it may be wrong. Do not act on it as if it were reliable.

## Other errors

Each says what to do. The common ones: the model is not downloaded yet (it downloads by itself after Istota starts), there is not enough free memory now, or transcription is turned off. Only an operator can change the model, with `[transcription] model` in `config.toml`.

A recording of ten minutes takes about two. Tell the user before you start a long one.
