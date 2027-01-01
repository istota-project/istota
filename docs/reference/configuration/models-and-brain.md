---
sidebar_label: Models and brain
---

# Model and brain settings

Which program runs a task, which provider and model it uses, and what the aliases mean. [Models and providers](../models.md) says what decides which model runs, and [About models and brains](../../explanation/models-and-brains.md) how the parts fit together. [`config.toml`](index.md) lists every table.

## `[brain]`

| Setting | Default | Description |
|---|---|---|
| `kind` | `"claude_code"` | `claude_code`: the `claude` CLI. `native`: Istota's own loop against the provider in `[brain.native]`. `tmux_claude` was removed and is read as `claude_code` with a warning, and `[brain.tmux]` is ignored |
| `source_type_overrides` | `{}` | Another brain for one kind of task, [below](#brainsource_type_overrides) |
| `room_selectable` | `[]` | Brains that an admin may pin to a room (`!brain`, or its settings) or to a scheduled job (`brain` in `CRON.md`). Empty allows none. Anyone else's `brain` in `CRON.md` is dropped with a warning. An unknown name warns and is not offered. `istota doctor` also checks what each listed brain needs. A pinned room or job never falls back: it runs on its brain or fails and says why |
| `custom_system_prompt` | `false` | Use `config/system-prompt.md`. `claude_code` takes it in place of Claude Code's own prompt, and `native` adds it to its own. Tasks cannot read the file |
| `fallback` | `""` | Brain that runs a task when the first is not available, because of a usage limit or a missing program. It uses its own settings. A tier (`fast`, `general`, `smart`, `classifier`) carries over; an exact model is kept only if that brain reaches its provider, and otherwise dropped, with a note in the reply. There is one level. Empty is none. A value equal to the task's own brain has no effect for that task, and an unknown one is ignored with a warning |
| `fallback_on_transient` | `true` | Also fall back when temporary API errors persist (`transient_api_error`) |
| `fallback_cooldown_seconds` | `900` | Longest time the first brain is skipped before it is tried again. A Claude subscription's usage limit ends when the quota resets instead, after at least 60 seconds. `0` always tries it |

### `[brain.source_type_overrides]`

The key is a kind of task and the value a brain. The kinds are `talk`, `web`, `email`, `sms`, `whatsapp`, `briefing`, `scheduled`, `heartbeat`, `subtask`, `cli`, `istota_file` and `assignment`. An unknown brain is ignored and logged.

```toml
[brain.source_type_overrides]
scheduled = "native"
heartbeat = "native"
```

## `[brain.claude_code]`

Read whatever `kind` is, since a fallback or an override can use this brain.

| Setting | Default | Description |
|---|---|---|
| `model` | `""` | Model of a task that names none: a model id, a family (`opus`) or a tier (`smart`), with `:effort` after it if wanted. A family moves to its newest model with new releases; an id does not. Empty is the CLI's own default |
| `effort` | `""` | `low`, `medium`, `high`, `xhigh` or `max`. Empty is the model's own. A task that names a model does not take this |
| `auth` | `""` | How the CLI signs in, [below](#how-the-cli-signs-in) |
| `advisor_model` | `""` | Model for the CLI's `--advisor`, by the same names as `model` and without an effort. It must be able to act as an advisor; a cheap model fails every task it is used on. Not used for a task that names its own model (`!model`, `!room model`, a job's `model`), nor on the native brain |
| `extra_hosts` | `[]` | What the CLI may reach besides its model endpoint, each `host` (port 443) or `host:port`. What it sends there is not looked at. See [the `claude` program's connections](../sandbox.md#the-claude-programs-connections) |
| `subscription_usage` | `true` | Ask Anthropic how much of the Claude plan is used, for the admin dashboard and `istota doctor`. Off: no card, and the check is skipped. See [the Claude plan's limits](../usage.md#the-claude-plans-limits) |
| `subscription_usage_cache_ttl_seconds` | `1800` | One request per this many seconds for the whole install, and the shortest wait after a failure. A `Retry-After` from the server wins, up to six hours. At least 1 |
| `subscription_usage_timeout_seconds` | `10.0` | Timeout of that request, at least 1 |
| `subscription_usage_warn_percent` | `80.0` | From here, doctor warns and the card is amber. 0 to 100. A value above the next one is lowered to it |
| `subscription_usage_high_percent` | `95.0` | From here the card is red. Doctor still only warns. 0 to 100 |
| `subscription_usage_stale_after_seconds` | `3600` | A stored reading older than this is not shown as current |

The usage request reads the token from `CLAUDE_CODE_OAUTH_TOKEN`, then `~/.claude/.credentials.json`, then the macOS keychain. It never writes or refreshes it.

### How the CLI signs in

| `auth` | The CLI gets |
|---|---|
| `"subscription"` | The token (`CLAUDE_CODE_OAUTH_TOKEN`, secret file `claude_code_oauth_token`), never an API key. `[providers.anthropic] base_url` must be Anthropic's |
| `"api_key"` | The key and base URL of `[providers.anthropic]`, never the token |
| `""` | The token when there is one. A provider's key alone never starts billing by API. The [old `ANTHROPIC_API_KEY`](../models.md#names-from-before-providers) without a token counts as `"api_key"` |

The credential is in the environment of the `claude` program only, which runs outside the sandbox. No task's environment has it. Without a sandbox, a Bash command can read it from any process of the daemon's user. `istota doctor`'s `models.cli_auth` reports the mode.

## `[brain.native]`

Used when `kind`, `fallback` or an override names `native`, or a room or job is pinned to it.

| Setting | Default | Description |
|---|---|---|
| `provider` | `""` | Id of the [provider](#providersid) it uses. There is no default, and without one this brain is not available |
| `providers` | `[]` | Other providers an admin may choose for a room or a job. `provider` is always one of them |
| `model` | `""` | Model of a task that names none, as an id of that provider. The tiers mean it too, unless `[models.aliases]` says otherwise. With `native` as brain or fallback and no model, requests fail |
| `effort` | `""` | `low`, `medium`, `high`, `xhigh` or `max`, [fitted to what the model supports](../models.md#effort-levels). Sent only to a reasoning model. Empty sends none |
| `context_window` | `0` | Context size in tokens. `0` takes it from the catalogue, or 200,000 for a model it does not know. A local server's models need their real size here or on the provider's table |
| `max_turns` | `100` | Most turns in one task |
| `max_tokens` | `32000` | Longest answer asked for in one request, thinking included, for a model without an `output_cap` of its own. It is lowered to the model's known limit and to a quarter of the context window ([output cap](../models.md#output-cap)) |
| `soft_deadline_percent` | `90` | Stop at this share of `[scheduler] task_timeout_minutes` and deliver what there is. At the timeout itself the work is lost. `0`, or 100 and more, turns it off |
| `compaction_reserve_tokens` | `0` | Free space kept in the context window; older messages are summarised to keep it. `0` works it out from the window, never less than the output cap that is sent |
| `compaction_keep_recent_tokens` | `0` | Newest part kept word for word. `0` works it out |
| `compaction_background` | `false` | Start the summary before it is needed, while the task goes on |
| `compaction_background_tokens` | `0` | How long before. `0` is an eighth of the window, at most 32768 |
| `turn_budget_nudge` | `true` | Tell the model when it is running out of turns or time |
| `turn_budget_nudge_early_percent` | `50` | First notice, in percent of the turns |
| `turn_budget_nudge_remaining` | `[15, 5]` | Later notices, by turns left |
| `tool_failure_nudge_after` | `0` | Tell the model once to change its approach after this many failed tool calls in a row. `0` never does |
| `bash_spill_full_output` | `true` | Save a long Bash output to a temporary file the model can read. Off: the end is lost |

These settings moved to `[providers.<id>]`. For one release they are still read, for the provider that `base_url` implies, and a current table or variable wins. `istota doctor` names each one in use.

| Old setting | Default | Now |
|---|---|---|
| `base_url` | `""` | `base_url` |
| `api_key` | `""` | `api_key` |
| `extra_headers` | `{}` | `extra_headers` |
| `prompt_caching` | unset | `prompt_caching` |
| `prompt_cache_key` | unset | `prompt_cache_key` |
| `prompt_cache_ttl` | `"5m"` | `prompt_cache_ttl` |
| `strict_tool_schemas` | `"auto"` | `strict_tool_schemas` |
| `reasoning_replay` | `"auto"` | `reasoning_replay` |
| `model_catalog_fetch` | `true` | `discover` |
| `model_catalog_cache_ttl_hours` | `24.0` | `discover_ttl_hours` |
| `model_overrides` | `{}` | [`[models.overrides]`](#modelsoverrides), which wins. This one is keyed by the bare model id |

### How a task runs on the native brain

| Part | Behaviour |
|---|---|
| Output | Each request, summaries included, asks for the [output cap](../models.md#output-cap). It is worked out once for each attempt. The session log's first record has the number sent (`max_tokens`) and the setting (`max_tokens_configured`) |
| When context is cut | When it comes within `compaction_reserve_tokens` of the window. Unset, that is a quarter of the window, at most 16384 and at least the output cap. A cap of 32000 on a window of 200,000 cuts at 168,000. A value you set is used as written, even below the cap |
| What is kept | The instructions and tool schemas, which cannot be cut, and as much of the newest part as leaves the result under the threshold. If nothing fits, cutting is off for the attempt and the session log says `compaction_unfit`. If the instructions alone are over, it also says `prefix_over_window`: the window is too small |
| A failed summary | Nothing is cut. It is tried once more at a later turn, and after two failures no more in that attempt |
| A request that is too long | The conversation is summarized and the task goes on, at most twice, within the same time limit. If that summary fails, the task fails |
| Cache marks | With `prompt_caching`, on the tool schemas, the system prompt, the first message and the newest one. Summaries are sent without. The log has one line for each task, `native cache hit_rate=` |
| Reasoning | Sent back within one attempt, and never into a summary. An `anthropic` provider gets Claude's thinking blocks unchanged; blocks in the part kept after a cut are dropped. `reasoning_replay = "off"` there also asks for no thinking |
| Thinking on `anthropic` | Asked for on every request to a model with `adaptive_thinking`, whatever the effort. Its text comes back empty, so chat shows none |
| A refused feature | When the endpoint answers 400 to reasoning or a strict schema, the request is sent once more without it, and it stays off for the attempt |
| Images from tools | Given to a model that accepts images. For another, a note takes their place |
| Time | `[scheduler] task_timeout_minutes` ends the task, and running commands with it. `max_turns = 0` leaves that as the only limit |
| `!stop` | Ends the model call, the tools and any wait between retries |

### `[brain.native.web_fetch]`

The `WebFetch` tool, which tasks on both brains get. A fetch leaves from the daemon's network and not through the sandbox's allowlist. It sends no credentials, takes text only, and refuses private and reserved addresses, and [Istota's own names](core.md#site), at every redirect. `allow_hosts` does not open those. These settings limit where it may go, for every user alike.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | `false` takes the tool from everyone |
| `admin_only` | `false` | `true` gives it to admins only |
| `allow_hosts` | `[]` | When not empty, only these hosts and names below them |
| `block_hosts` | `[]` | Hosts, and names below them, that are always refused |
| `allowed_ports` | `[80, 443]` | Ports it may connect to |
| `extra_blocked_cidrs` | `[]` | Address ranges refused besides the built-in ones |
| `allow_http` | `false` | Allow plain `http://`. Anyone on the way can change such a page, and its text reaches the model |
| `require_url_provenance` | `false` | Fetch only addresses that are in the task's prompt. It stops the model from putting data it read into an address, and also from opening what a web search found |
| `timeout_seconds` | `20.0` | Seconds for the whole fetch |
| `max_bytes` | `5000000` | Bytes of a page read, counted uncompressed. The rest is cut off. A page may be sent compressed with gzip or deflate, and no other way |
| `max_content_chars` | `100000` | Characters of text given to the model |
| `max_redirects` | `5` | Most redirects followed |
| `user_agent` | `"IstotaBot/1.0"` | The `User-Agent` header |

### `[brain.native.session_log]`

A file for each attempt of a task on the native brain, with the whole prompt, every turn, the tool calls and their results.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Write the files. `false` stops new ones; old ones are still cleaned up |
| `dir` | `""` | Where they go. Empty means `{db_path.parent}/logs`, `/data/db/logs` on the stack. Use an absolute path to a directory that holds nothing else, [below](#the-directory) |
| `retention_days` | `14` | Days a file is kept. `0` keeps it, up to the size below |
| `max_total_gb` | `2.0` | Most space for all users together, at least 0.5. Over it, the user with the most loses the oldest files first. Doctor warns when that happened. `0` is no limit |
| `max_content_chars` | `32768` | Characters of one block of text. A longer one keeps its start and end, and notes its length. `0` keeps all |
| `max_args_chars` | `8192` | Characters of one tool call's arguments. A longer one is replaced by a marker. `0` keeps all |
| `include_thinking` | `true` | Include the model's thinking |

The files hold `USER.md` and whatever commands printed, which can include a credential. They have mode 0600 in a directory per user with mode 0700, on local disk. No sandbox sees them and nothing copies them elsewhere. `enabled = false` keeps none.

#### The directory

`dir` is used as written, without expanding `~`. A relative path means a different place for each process. `/`, and other values that name no directory of their own, are refused. A path outside `db_path.parent` gets a warning from `istota doctor`.

The clean-up treats each directory in it as a user's and deletes the `*.jsonl` files anywhere below it. It never follows a symbolic link, never deletes a file at the top level, and removes only directories it emptied itself.

## `[models]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | unset | Models that someone who is not an admin may pick with `!model`, `!room model`, a room's settings or `model` in `CRON.md`. Unset means `anthropic/*` and the native brain's own model. `[]` leaves only the aliases |
| `anthropic_listing_key_file` | `""` | Path of the file with the key used only to list Anthropic's models (`GET /v1/models`). A path, never the key. Empty means `/run/secrets/istota_anthropic_listing_key`. With no such file, or an empty one, Anthropic's list is not fetched. The file must be a regular file with mode 0400 or 0600 that belongs to the daemon's user, which `istota doctor`'s `models.catalogue` checks. See [the model-listing key](../models.md#the-model-listing-key) |

`enabled` is a list of patterns over `provider/id`, in any case:

```toml
[models]
enabled = ["anthropic/*", "openrouter/z-ai/glm-5*", "openrouter/moonshotai/kimi-k2*:high"]
```

- An entry may end in `:effort`, the effort offered with the model. It does not narrow the pattern.
- A deprecated model is matched only by an entry that names it exactly. `models.catalogue` warns about an entry that matches nothing.
- An admin picks from every model, and everyone may pick an alias.
- The list decides who may choose a model, not what runs. A room that an admin gave another model keeps it for every member.
- A room or job stores the alias or reference it was given, and looks it up for each task.

## `[models.aliases]`

Names for models. A table here adds to these:

| Alias | Means |
|---|---|
| `fast` | `haiku` |
| `general` | `sonnet` |
| `smart` | `opus` |
| `classifier` | What `fast` means |
| `opus`, `sonnet`, `haiku` | The newest current model of that family in the [catalogue](../models.md#the-model-catalogue) |
| `default` | No model of its own, so the brain's default |

`!models` shows what each is now. On the native brain, a tier that is not set here means the default model of the room's provider.

An alias has one of two forms. The first applies to every provider, the second gives one target for each:

```toml
[models.aliases]
smart = "claude-opus-4-6:high"
deep  = "opus:max"

[models.aliases.general]
anthropic  = "claude-sonnet-5"
openrouter = { model = "anthropic/claude-opus-4.8", effort = "high" }

[models.aliases.classifier]
anthropic = "haiku"
local     = "some-classifier-model"
portable  = true
```

- `anthropic` is the `claude_code` brain, and a native room on that provider. Any other key is a native room on the provider of that id. The old key `openai_compat` is read for one release as the native brain's own provider, before that provider's key.
- A target may carry an effort, as `:high` or as `effort`, which wins. A table with only `effort` keeps the target and changes the effort.
- Without a target for a room's provider, a shipped alias keeps its meaning there, and one of your own cannot be picked. An alias never leads to another provider.
- An alias of your own is dropped when a task falls back to another brain, unless it has `portable = true`.
- A target for `anthropic` that is neither an alias nor a Claude model id gets a warning. Other targets are sent as written.
- `[models.roles]` is the old name of this table and is not read. Efforts in the name, such as `opus-high`, are not read either.

`classifier` is the default of `[speech_gate] model`, `[conversation] selection_model`, `[money] classifier_model`, `[scheduler] confirmation_model`, `[email] draft_reply_model` and `stranger_classifier_model`, `[security.outbound] url_classifier_model` and `[i18n] check_model`. `general` is the default of the sleep cycles, `[money] statement_model`, `[traffic] review_model` and `[i18n] model`.

## `[models.overrides]`

Corrections to the catalogue, one table per model:

```toml
[models.overrides."openrouter/z-ai/glm-5.3-flash"]
context_window = 202752
reasoning = true
```

An entry for a model that nothing lists is ignored, and `istota doctor` warns.

| Setting | Description |
|---|---|
| `output_cap` | Longest answer the native brain asks for, in place of `[brain.native] max_tokens`. `0` follows that setting. It needs the key `<provider>/<id>`. See [output cap](../models.md#output-cap) |
| `max_output_tokens` | What the model can produce. `0` is not known |
| `context_window` | Context size in tokens |
| `input_price_per_mtok`, `output_price_per_mtok`, `cache_read_price_per_mtok`, `cache_write_price_per_mtok` | Prices per million tokens, in dollars |
| `input` | What it accepts, such as `["text", "image"]` |
| `reasoning` | Whether it is a reasoning model |
| `effort_map` | What each effort is called for this model |
| `supports_tools`, `supports_structured_outputs` | Whether it takes tools, and strict tool schemas |
| `adaptive_thinking` | Whether Anthropic's Messages API takes adaptive thinking for it |
| `price_tiers` | Other prices for long requests: a list of tables with `input_tokens_above` and the four price keys |
| `price_source` | Where the prices come from. `unknown` marks them as not known |
| `name`, `family`, `released` | Its name, model family and release date, used to list and find models |
| `deprecated` | Leave it out of the model lists, and warn where it is used |

## `[providers.<id>]`

An endpoint and its key. `anthropic` (`https://api.anthropic.com`) and `openrouter` (`https://openrouter.ai/api/v1`) exist without a table, and a table changes them. Any other id is one of your own: lower-case letters, digits and `_`, starting with a letter.

| Setting | Default | Description |
|---|---|---|
| `kind` | `""` | `anthropic`, `openrouter` or `openai_compat`. Required for a provider of your own. That of a built-in one cannot be changed |
| `base_url` | `""` | The endpoint, `http` or `https`. Required for a provider of your own |
| `api_key` | `""` | The key. `ISTOTA_PROVIDER_<ID>_API_KEY` overrides it. On the stack, a built-in provider's is the secret file `istota_provider_<id>_api_key`, and that of your own stays in this file |
| `extra_headers` | `{}` | Headers sent with each request. `ISTOTA_PROVIDER_<ID>_EXTRA_HEADERS`, a JSON object, replaces the table |
| `default_model` | `""` | Model of a native room on this provider that names none. The native brain's own provider uses `[brain.native] model` |
| `discover` | `true` | Fetch the provider's list of models in the background |
| `discover_ttl_hours` | `24.0` | Hours before the list is fetched again |
| `models` | `[]` | Models the list lacks, each a table with an `id` and the fields of [`[models.overrides]`](#modelsoverrides) |
| `prompt_caching` | unset | Mark what the endpoint should cache. Unset: on for `anthropic`, and on `openrouter` for the Claude and Qwen models that cache only what is marked. `true` marks for every model, `false` for none |
| `prompt_cache_key` | unset | Send a `prompt_cache_key`. Unset: on for `openrouter` and `api.openai.com`. No effect on `anthropic` |
| `prompt_cache_ttl` | unset | `"5m"` or `"1h"`. An hour costs twice the input price to write, five minutes 1.25 times. Unset: `"5m"` |
| `strict_tool_schemas` | unset | `"off"`, `"auto"` or `"on"`: send tool schemas as strict. `auto` does so for models known to support it. Unset: `"auto"` |
| `reasoning_replay` | unset | `"off"`, `"auto"` or `"on"`: send the model's reasoning back to it within a task. `auto` sends structured reasoning, `on` plain text too. Unset: `"auto"` |
| `compat` | `{}` | More details of the endpoint, below |

A table that cannot be used, because of an unknown `kind`, a bad `base_url` or a model with no `id`, is left out and the rest of the file loads. `istota apply --check` refuses it, and `models.catalogue` fails.

### `[providers.<id>.compat]`

| Setting | Unset means | Description |
|---|---|---|
| `cost_accounting` | On for `openrouter` | Ask the endpoint to report the cost |
| `attribution_headers` | On for `openrouter` | Send OpenRouter's `HTTP-Referer` and `X-Title` headers |
| `max_completion_tokens` | By model, on `api.openai.com` | Send `max_completion_tokens` in place of `max_tokens` |
| `reasoning_effort` | On | Send the effort. `false` for an endpoint that rejects it. The only one of these that an `anthropic` provider reads |

## Used by

- [Models and providers](../models.md)
- [How to run the native brain](../../how-to/operate/run-the-native-brain.md)
- [How to choose a model provider](../../how-to/connect/choose-a-model-provider.md)
