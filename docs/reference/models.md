---
sidebar_label: Models and providers
---

# Models and providers

Which models Istota knows, how each is named and reached, who may choose one, and what decides which one runs. Every setting named here is in [model and brain settings](configuration/models-and-brain.md).

## Providers

A provider is one endpoint and the key for it.

| Provider | Kind | Base URL | API used |
|---|---|---|---|
| `anthropic`, built in | `anthropic` | `https://api.anthropic.com` | Anthropic's Messages API, at `{base_url}/v1/messages` |
| `openrouter`, built in | `openrouter` | `https://openrouter.ai/api/v1` | The OpenAI-compatible chat completions API |
| Any other id, defined in `config.toml` | One of the two above, or `openai_compat` | Its own | By its kind; `openai_compat` is the chat completions API |

A provider that exists, or that has a key, is not used until a brain is told to use it:

| Brain | Providers it reaches |
|---|---|
| `claude_code` | `anthropic` only |
| `native` | `[brain.native] provider`, and those in `[brain.native] providers` |

So a key for `anthropic` that is there for Claude Code does not make Anthropic a provider of the native brain. On an install whose native brain uses only OpenRouter, a model id that starts with `anthropic/` is OpenRouter's and is billed by OpenRouter.

A gateway is a provider of the kind whose API it speaks, whoever's models it serves. Anthropic's own OpenAI-compatible endpoint works as an `openai_compat` provider, but it ignores cache marks and the effort, and reports no cached tokens, so every request pays the full input price.

### Whose key a request carries

A request carries the key of the provider it goes to.

| Request | Key |
|---|---|
| A task of a user with a key of their own for that provider | The user's |
| Any other task | The install's |
| Work for the install, such as the speech gate, the choice of context, the nightly memory pass and briefings | The install's |

A user's own key is stored with [`istota secret ensure`](cli/istota.md#secrets), service `provider_keys`, with the provider's id as the key. A user cannot add an endpoint. With `[brain.claude_code] auth = "api_key"`, a user's `anthropic` key is also used by Claude Code in their tasks.

## The model catalogue

Every place that names a model reads one list, the catalogue. A model's details come from the first of these that has them, field by field:

1. `[models.overrides]`
2. The `models` declared on the provider
3. The list fetched from the provider
4. The list of Anthropic's models that a release carries, with limits, prices, effort levels and families
5. For a model that nothing knows: a window of 200,000 tokens, no price and no known output limit

### Fetched lists

The daemon fetches lists in the background, never during a task. It looks every 15 minutes for lists older than the provider's `discover_ttl_hours`. At a first start it fetches missing lists together for up to ten seconds before tasks run.

| Provider | Fetched |
|---|---|
| `openrouter` | When the native brain uses it, or the install has a key for it |
| One of your own | While `discover` is on. Most servers list only ids, so windows, limits and reasoning have to be declared |
| `anthropic` | Only with a [model-listing key](#the-model-listing-key). It adds new models and marks retired ones. Prices still come with the release |

When a fetch fails or returns nothing, the old list stays. A model that drops out of a list stays known for seven days. The Models card on the admin dashboard and `istota doctor --only models.catalogue` show the last fetch and its error.

The lists are files in `model-catalogue/`, beside the database.

### The model-listing key

A key that is used for one request only, `GET https://api.anthropic.com/v1/models`. It is never used for a model call, and no task, skill or `claude` program gets it.

- It is read from a file only, never from the text of `config.toml` or a variable: the secret file `istota_anthropic_listing_key`, or the path in `[models] anthropic_listing_key_file`. The file must have mode 0400 or 0600 and belong to the daemon's user.
- Only the daemon has the file, not the web service. Admin > Configuration therefore shows what the last run of `istota doctor` found, and "Unknown here" before the first.
- The request does not go through `HTTPS_PROXY`.
- Without the key, the list in the release is used.

[How to choose a model provider](../how-to/connect/choose-a-model-provider.md#see-new-anthropic-models-at-once) shows how to make one that cannot cost anything.

## Output cap

Two fields of a model decide how long an answer the native brain asks for. Both can be set in `[models.overrides]` or on a declared model.

| Field | Default | Meaning |
|---|---|---|
| `max_output_tokens` | From the provider or the release's list | What the model can produce. `0` is not known |
| `output_cap` | `0` | What Istota asks for on this model, above or below the general setting. `0` follows `[brain.native] max_tokens` (32000) |

```toml
[models.overrides."openrouter/z-ai/glm-5.3-flash"]
output_cap = 64000
```

The number sent is the cap, lowered to `max_output_tokens` where that is known and to a quarter of the context window. With the default of 32000, a model with a window of 32,768 tokens is asked for 8192. An `output_cap` of 64000 on a window of 200,000 tokens sends 50000.

A model whose window is not known counts as having 200,000 tokens, so its cap is not lowered for the window. A server with a small model may then refuse the request: set `context_window` on the model.

Thinking counts toward the cap, and the effort does not change it. A model that runs at `xhigh` or `max` may need a higher `output_cap`.

The `claude_code` brain ignores both fields, since the `claude` program chooses its own cap. An `output_cap` in an override is ignored when it is not a positive whole number, or when the entry has no provider in its name. `istota doctor`'s `models.catalogue` warns about both, and about a cap above the model's limit.

## Names of models

| Form | Example | Meaning |
|---|---|---|
| A tier | `fast`, `general`, `smart`, `classifier` | On Anthropic, the family that [`[models.aliases]`](configuration/models-and-brain.md#modelsaliases) gives. On another provider, that provider's default model, unless the table gives a target for it |
| A family | `opus`, `sonnet`, `haiku` | The newest current model of the family. Only where the provider is `anthropic` |
| `default` | | No choice: the brain's default |
| An alias of your own | | What `[models.aliases]` gives it for the provider. Without a target there it cannot be picked |
| A reference | `openrouter/z-ai/glm-5.3-flash` | The provider, a slash, and the provider's own id |
| A bare id | `z-ai/glm-5.3-flash` | Works where one provider lists it. With several, the brain's own provider wins; otherwise the choice is refused with the candidates |
| A part of a name | `glm` | In `!model` and `!room model` only, never in a file |

Each may end in `:effort`, such as `smart:high`.

## Who may choose

| Choice | Who |
|---|---|
| An alias | Everyone |
| A model in `[models] enabled`; unset, that is `anthropic/*` and the native brain's own model | Everyone |
| Any other model in the catalogue | Admins |
| A provider, for a room or a job on the native brain | Admins, among those in `[brain.native] providers` |
| A brain, for a room or a job | Admins, among those in `[brain] room_selectable`. Empty, the default, allows none |

In a room with several people, only its host can change the room's settings.

The rules decide who may choose, not what runs. A room that an admin gave a model keeps it for every member. What a non-admin writes in `CRON.md` and may not choose is dropped with a warning, and the job runs on the default.

## What decides the model

First the brain, then the provider, then the model. For each, the first line that has a value wins.

| | Order |
|---|---|
| **Brain** | 1. The room's or the job's pin. 2. `[brain.source_type_overrides]` for the kind of task. 3. `[brain] kind` |
| **Provider**, native only | 1. The room's or the job's. 2. `[brain.native] provider` |
| **Model** | 1. `!model` at the start of a Talk or web message. 2. The room's, or the job's `model`. 3. The default: `[brain.claude_code] model`, `[brain.native] model`, or `default_model` of another provider |
| **Effort** | 1. The one typed with `!model`. 2. The room's or the job's own, unless the message began with `!model`. 3. The one stored with the model's alias. 4. The brain's default `effort`, when nothing named a model |

- A room's settings apply to turns on Talk, web chat, SMS and WhatsApp. They do not apply to mail, or to jobs and briefings that post in the room.
- The choice is fixed when a task is created. A later change does not touch a running task, and a retry or a subtask keeps the task's brain and provider.
- A pinned brain that is unknown, not set up or no longer allowed is ignored with a warning, and the next line decides.
- A provider that is no longer listed is ignored in the same way, and the native brain's own is used. `istota doctor` names each such room and job. Listing it again brings the choice back.
- A room's change to `claude_code` clears its provider. A change to a brain that names models differently clears its model and effort. A change of provider keeps the model only if the new provider has it, and is refused when that leaves no model at all.

### What is stored

A room or a job stores the alias or the id that was chosen, and looks it up for each task. A room on `smart` therefore moves to the next Opus once the catalogue has it, and a room on an exact model stays. The model that ran is recorded for each task.

### When a brain is not available

With `[brain] fallback` set, a task reruns on the other brain when its own hits a usage limit, lacks its program, or keeps getting temporary errors.

| Task | What happens |
|---|---|
| Pinned by its room or job | No fallback. It fails, with the brain's own reason |
| Asked for a tier, or an alias with `portable = true` | The name is looked up again on the other brain |
| Asked for an exact model | The model is kept only if the other brain reaches the provider it ran on. Otherwise the other brain's default runs, and the reply says so |

## Effort levels

`low`, `medium`, `high`, `xhigh` and `max`. Istota fits the level to the model when it sends the request:

- A model without reasoning gets none.
- `xhigh` and `max` are used only where the catalogue has them for the model.
- A level the model lacks moves up to the nearest it has, and down if there is none above. `xhigh` becomes `high` on a model that ends at `high`, and `low` becomes `medium` on one that starts there.

The room and the task keep the level you asked for, and the task's trace notes the change.

## Checks when settings are applied

`istota-stack apply` and the web configuration page check each setting that names a model.

| Problem | Result |
|---|---|
| `model` or `advisor_model` of `[brain.claude_code]` names another provider | Refused |
| Any other value that cannot be found | A warning, since a provider may have a model that has not been fetched yet |

On the page, a stored value that the catalogue does not know stays as it is until you change it, and "Other…" takes an id that is not in the list.

## Names from before providers

Before release 0.48.0 the native brain had one endpoint, in `[brain.native]`. The old names are still read, and a later release will stop. A current setting always wins. `istota doctor` names each old one in use.

| Old name | Read as | Now |
|---|---|---|
| `[brain.native] base_url`, `api_key`, `extra_headers` and the request settings | The provider that the address implies: `api.anthropic.com` is `anthropic`, `openrouter.ai` is `openrouter`, any other is a provider called `native` | `[brain.native] provider`, and `[providers.<id>]` for an endpoint of your own |
| `[brain.native] model_catalog_fetch`, `model_catalog_cache_ttl_hours` | `discover`, `discover_ttl_hours` | `[providers.<id>]` |
| `[brain.native] model_overrides` | `[models.overrides]` | `[models.overrides."<provider>/<id>"]` |
| `ISTOTA_BRAIN_NATIVE_API_KEY`, `ISTOTA_BRAIN_NATIVE_EXTRA_HEADERS`, and the secret files `istota_brain_native_*` | The implied provider's key and headers | `ISTOTA_PROVIDER_<ID>_API_KEY`, `ISTOTA_PROVIDER_<ID>_EXTRA_HEADERS`, and the secret files `istota_provider_<id>_*` |
| `ANTHROPIC_API_KEY`, and the secret file `anthropic_api_key` | The key of `anthropic`. Also `auth = "api_key"`, when `auth` is empty and there is no subscription token | `istota_provider_anthropic_api_key` and `[brain.claude_code] auth = "api_key"` |
| A user's stored `native_brain` / `api_key` | Moved to `provider_keys` once, when the database is updated | `provider_keys` / `<provider id>` |

When `ANTHROPIC_API_KEY` and an old native key for `api.anthropic.com` differ, the native brain gets a provider called `native` with its own key, so that both keep working as they did.

With neither `base_url` nor `provider` in `[brain.native]`, the native brain has no provider and does not run. An older configuration that relied on Anthropic there needs `provider = "anthropic"`.

[Moving to the current settings](../how-to/connect/choose-a-model-provider.md#move-from-the-settings-before-providers) has the steps, and what going back needs.

## Used by

- [How to choose a model provider](../how-to/connect/choose-a-model-provider.md)
- [How to choose a model for a room](../how-to/chat/choose-a-model-for-a-room.md)
- [How to run the native brain](../how-to/operate/run-the-native-brain.md)
