---
sidebar_label: Run the native brain
---

# How to run the native brain

This guide shows you how to move an install, or part of it, from Claude Code to Istota's own loop, and how to go back. You need to be an admin and have a shell on the machine. On a Mac, leave out `sudo`.

First [connect a provider](../connect/choose-a-model-provider.md), so that `[brain.native]` has a `provider`, a `model` and a key. Leave `[brain] kind` as it is if you want to begin with a part. [About models and brains](../../explanation/models-and-brains.md) says what differs.

Each change restarts Istota, which interrupts running tasks. Make it in [Admin > Configuration](change-configuration-from-the-web.md#make-a-change).

## Set a model before anything uses the brain

Set `model` under `[brain.native]` even if the native brain is only your backup. Without one, its first request fails, and for a backup that is the moment you need it. Then check:

```bash
sudo istota doctor --only runtime.native_brain
```

The line names the setting that is missing, if there is one. It warns when no key is found, which is fine for a server of your own that needs none.

## Move background work first

Jobs and checks are a safe place to begin: nobody is waiting, and a poor answer is easy to see. Under `[brain]`, enter this in `source_type_overrides`:

```toml
[source_type_overrides]
scheduled = "native"
heartbeat = "native"
```

In the text of `config.toml` the table is called `[brain.source_type_overrides]`.

[The other kinds of task](../../reference/configuration/models-and-brain.md#brainsource_type_overrides) are listed. A misspelled brain does not stop a task: it is logged, and the task runs on the default brain. So look at what ran:

```bash
sudo istota usage --by brain --days 1
```

`native` has a line once a task of that kind has run. The log also has one for each such task, `brain routing: task`. Let it go on for some days and compare the results before you add more kinds.

## Move one room or one job

Add `native` to `room_selectable` under `[brain]`. This setting asks you to type a confirmation. An admin can then send `!brain native` in a room, or write `brain = "native"` for a job in their own `CRON.md`.

A pinned room or job has no backup. When the brain is not available, it fails and says so.

## Move the whole install

Set `kind` to `native` under `[brain]`. It asks for the typed confirmation too.

Then look at the rooms and jobs that name a model of their own. `!room` shows a room's. A name that only Claude Code knows does not work on another provider: set a new one, or go back to the default with `!room model default`. Do the same with `model` in `CRON.md`.

If tasks may go to Claude Code when the provider is down, set `fallback` to `claude_code`. That brain then needs its own sign-in, and those tasks are paid for there. Leave `fallback` empty if they must not go elsewhere.

## Turn on caching

For the `anthropic` and `openrouter` providers it is on. OpenRouter's Claude models and some of its Qwen models cache only what a request marks, so Istota marks it for them. A mark costs 1.25 times the input price to write, and a cached read about a tenth of it. OpenRouter's other models cache by themselves or not at all, and get no marks. To turn the marks off, set `prompt_caching = false` in the provider's table; `true` sends them to every model.

For a gateway that takes the same marks, set `prompt_caching = true`. Leave it unset for a server that does not know them, such as Ollama, LM Studio or vLLM.

Look at the result after a day, in the `cached` share that `!usage` shows. A task's own share is in the log, on a line that starts with `native cache hit_rate=`.

## Give a small model room

For a model of your own server, set its real `context_window` in the provider's `models`. Istota asks for answers of at most a quarter of that.

If tasks end with an error about the length, or the model loses the thread, look for `prefix_over_window` in the task's [session log](../../reference/configuration/models-and-brain.md#brainnativesession_log). It means that Istota's own instructions leave no room, and that the model needs a larger window.

## Allow or limit web fetches

Tasks on both brains can read public web pages with the `WebFetch` tool. It does not go through the sandbox's list of allowed hosts. To limit where it goes, set `allow_hosts` or `block_hosts` under [`[brain.native.web_fetch]`](../../reference/configuration/models-and-brain.md#brainnativeweb_fetch). `enabled = false` takes the tool away.

`require_url_provenance = true` allows only addresses that are in the prompt. It is the strictest choice, and it also stops the bot from opening what a web search found.

## Go back

1. In each room that is pinned to `native`, send `!brain default`. Then send `!room`. If it still shows a model that only the native brain knows, send `!room model default`. Look at rooms without a pin in the same way.
2. Remove `brain = "native"` from jobs in `CRON.md`, and their `model` if Claude Code does not know it.
3. Set `kind` back to `claude_code`, and remove `native` from `source_type_overrides` and `room_selectable`.

If you do the third step first, a pinned room runs on the default brain, but keeps its pin and its model. The pin works again as soon as `native` is listed.

Claude Code needs its [subscription token or key](../connect/choose-a-model-provider.md#use-a-claude-subscription). If the image was built without it, applying the change builds it first.

## Check that it worked

```bash
sudo istota doctor --only runtime.native_brain
sudo istota task "Read the list of my files and tell me how many there are" -u alice -x
sudo istota usage --by brain --days 1
```

The task should answer with a number, which shows that the model can call tools. The last command then counts it under `native`.

## Related

- [How to track token usage and cost](track-token-usage-and-cost.md)
- [Model and brain settings](../../reference/configuration/models-and-brain.md)
- [How to choose a model for a room](../chat/choose-a-model-for-a-room.md)
