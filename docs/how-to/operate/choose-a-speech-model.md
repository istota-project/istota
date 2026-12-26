---
sidebar_label: Choose a speech model
---

# How to choose or turn off speech transcription

This guide shows you how to change the model that turns voice messages into text, and how to turn transcription off. Setup asks this question too, so on a new install you can answer it there. [Speech transcription](../../reference/transcription.md) says what each model can and cannot do.

## Choose the model

| Your case | `model` |
|---|---|
| Speech in the [14 languages](../../reference/transcription.md#languages), and 6 GB of memory or more | `cohere-2b`, the default |
| The same languages on a smaller machine | `cohere-nano` |
| Other European languages | [Parakeet](../../reference/transcription.md#other-models) |
| Any other language | [Whisper turbo](../../reference/transcription.md#other-models) |
| No recordings are sent, or they must not be transcribed | empty |

Then:

1. As a web admin, open Admin > Configuration and find the `[transcription]` section.
2. Set `model`. For a model that is not built in, enter the whole id of the file, such as:

   ```toml
   [transcription]
   model = "handy-computer/parakeet-tdt-0.6b-v3-gguf/parakeet-tdt-0.6b-v3-Q8_0.gguf"
   ```

3. Save. Istota restarts and downloads the model in the background.

On an install that Ansible manages, set it in [the plan](manage-a-vm-with-ansible.md) instead: `istota_plan.config.transcription.model`. The web page is read-only there.

## Check that it is ready

On the server, run:

```bash
sudo istota doctor
sudo istota local-models list
```

`runtime.speech_model` says whether the model is downloaded. To not wait for the background download, or to see why it fails, run it yourself with the name from the list:

```bash
sudo istota local-models download cohere-nano
```

Then send the bot a voice message.

## Delete the model you no longer use

A model that is no longer configured stays on the disk. See what is there and delete it:

```bash
sudo istota local-models prune          # what nothing uses
sudo istota local-models prune --yes    # delete it
sudo istota local-models remove cohere-2b
```

`prune` keeps a built-in model that could still be used, and says so. `remove` deletes it by name.

## Turn transcription off

Set `model = ""`. The bot then says it cannot listen to a recording and asks for text. No model is downloaded, and `prune --yes` deletes the ones that are there.

Leaving the setting out is not the same: that is the default model. Listing `whisper` in [`disabled_skills`](../../reference/configuration/core.md#top-level-settings) has the same effect as an empty `model`.
