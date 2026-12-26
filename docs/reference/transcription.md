---
sidebar_label: Speech transcription
---

# Speech transcription

Istota turns voice messages and other recordings into text on the server itself, with one speech model that the operator chooses. This page lists the models, what they cannot do, what they cost in disk, memory and time, and what happens when a recording gives no text. To change the model or turn transcription off, see [How to choose or turn off speech transcription](../how-to/operate/choose-a-speech-model.md).

The model is the [`[transcription] model`](configuration/memory-and-skills.md#transcription) setting. The whole install uses it. A user or the bot cannot choose another one.

## The built-in models

| | `cohere-2b` (the default) | `cohere-nano` |
|---|---|---|
| Model | Cohere Transcribe 2, 2B | Cohere Transcribe 2, Nano |
| Download | 1.4 GB | 0.5 GB |
| Memory while it transcribes | 2 GB | 1.1 GB |
| Accuracy | The better of the two | Makes more mistakes |
| Languages | 14 | The same 14 |

The language detector is 45 MB more, with either model. No memory is used between recordings.

## Languages

Both built-in models know 14 languages: Arabic, Chinese, Dutch, English, French, German, Greek, Italian, Japanese, Korean, Polish, Portuguese, Spanish and Vietnamese.

A speech model does not say when it hears a language it does not know. It writes fluent sentences that nobody said. So a small language detector hears the first 30 seconds of a recording before the model does:

- When the speech is clearly in another language, there is no transcript. The bot is told which language it sounded like, tells the sender, and asks for the message as text. Of two close languages, such as Croatian and Serbian, it may name both or the wrong one.
- When it is not sure, the recording is transcribed.

**Some speech in other languages gets through, and comes back as wrong text with nothing to mark it.** Very short messages are the weak case. This is what the detector did with clips of recorded speech:

| Clip | Refused, of 1020 clips in 34 other languages | Refused by mistake, of 1400 clips in the 14 languages |
|---|---|---|
| Whole, about 10 seconds | 82% | 0 |
| First 5 seconds | 78% | 0 |
| First 3 seconds | 70% | 0 |
| First 1.5 seconds, cut in the middle of a word | 49% | 6 |

The share differs a lot between languages. Of the whole clips it refused every one in Croatian, Lithuanian, Turkish and Ukrainian, nine of ten in Swedish and Russian, half in Danish and Afrikaans, and four of ten in Czech. It refused almost none in Galician, Asturian and Occitan, which are close to languages the models know. Cantonese counts as Chinese and is not refused.

Someone who speaks another language to the bot should write, or the operator should choose [a model that knows it](#other-models). A user who knows the language can also say so ("this is in Polish"), and the bot transcribes the recording again without the detector.

## Silence and noise

A recording that is exactly silent, as from a muted microphone, gives no text. Everything louder goes to the model, since quiet speech is transcribed well.

With no language named, `cohere-2b` wrote nothing for 74 recordings of silence, noise, hum, a tone and music, 1 to 60 seconds long. `cohere-nano` wrote a short sentence for 2 of 24. With a language named, `cohere-2b` wrote one for 1 of 40. So a short sentence that has nothing to do with the conversation can come from a recording with no speech in it.

## Time and long recordings

With four CPU cores, a minute of speech took `cohere-2b` about 14 seconds and `cohere-nano` about 3. A recording of ten minutes took 2 minutes 15 seconds and 25 seconds. These were measured on four cores of an Apple silicon Mac that was doing other work. A small server is slower, and two cores take about twice as long. Subtitles can take up to twice as long as plain text.

A voice message or an audio attachment has 15 minutes, which all recordings of one message share. A transcription that the bot runs itself has one minute plus three times the length of the recording.

## When there is no transcript

The bot always learns why, and is told not to guess what was said. It answers in its own words:

| What happened | What the sender is told |
|---|---|
| The speech is in a language the model does not know | Which language it sounded like, and to send it as text |
| The model is not downloaded yet | To try later, or to send it as text |
| Not enough memory is free | The same. The next recording is tried again |
| The time ran out | To send a shorter recording, or text |
| No speech was heard | That |
| Transcription is off or not installed | To send it as text |

The daemon's log has the reason too. `istota doctor` says in `runtime.speech_model` whether the model is downloaded and fits in the machine's memory.

## Where the model comes from

The daemon downloads the model and the language detector from Hugging Face in the background after it starts, once. Everything else works in the meantime. When the download fails, it tries again after a minute, then after longer waits up to six hours. Nothing is downloaded while transcription is off. [`istota local-models`](cli/istota.md#local-models) downloads by hand, lists what is there and deletes files.

The files of the built-in models are pinned: Istota refuses a file with another checksum. For another model, the version found at the first download is written to `istota-models.json` in the Hugging Face cache, and the install stays on it. `istota local-models remove` forgets it.

Recordings do not leave the server.

## Subtitles

The bot can make SRT and VTT subtitles. Their timing comes from the times the model gives for each word. A subtitle ends at the end of a sentence, at a pause, or before it is longer than two lines or 7 seconds. A model that times whole sentences only gives one subtitle for each, and with a model that gives no times, subtitles are refused.

## Other models

`model` also takes a speech model file on Hugging Face, in the GGUF format that [transcribe.cpp](https://github.com/handy-computer/transcribe.cpp) reads, written `<owner>/<repository>/<file>.gguf`. Add `@` and a full commit to choose a version. Two have been tried:

| | Parakeet TDT 0.6B v3 | Whisper large-v3-turbo |
|---|---|---|
| `model` | `handy-computer/parakeet-tdt-0.6b-v3-gguf/parakeet-tdt-0.6b-v3-Q8_0.gguf` | `handy-computer/whisper-large-v3-turbo-gguf/whisper-large-v3-turbo-Q8_0.gguf` |
| Choose it for | Speed, and European languages outside the 14 | A language that no other model here knows |
| Languages | 25 European ones | About 100 |
| Download | 0.7 GB | 0.9 GB |
| Drawback | More mistakes. It sometimes writes English in Cyrillic letters, a [known fault](https://github.com/cjpais/Handy/issues/2719): 2 of 42 real messages | About as slow as the recording is long. Writes text for silence and noise, and loses very quiet speech |

Their word errors, time and memory beside the default, for 20 recorded clips in each language, on two processor threads without a graphics processor, with no language named:

| | `cohere-2b` | Parakeet | Whisper turbo |
|---|---|---|---|
| Polish | 2.8% | 7.1% | 5.1% |
| Ukrainian | unusable | 15.7% | 19.0% |
| Czech | unusable | 8.1% | 12.7% |
| Swedish | not tried | 20.9% | 15.0% |
| Seconds for each second of audio | 0.2 | 0.08 | 0.9 to 1.2 |
| Peak memory | 1.7 GB | 1.4 GB | 1.1 GB |

These are the median figures of a small test, enough to choose by and no more.

The language detector works in front of these too, with the languages that model lists. The memory Istota wants free for such a model is worked out from the size of its file. `istota local-models list` shows it.

## How it was measured

The speech is from [FLEURS](https://huggingface.co/datasets/google/fleurs), people reading single sentences aloud. A voice message recorded on a street is harder. The detector's figures are for the 14 languages with 100 clips each and 34 others with 30 each. With a quiet background noise and a pause around the first 1.5 or 3 seconds of the same 1400 clips, it refused none by mistake.
