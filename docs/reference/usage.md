---
sidebar_label: Usage records
---

# Usage records

What Istota records about each model call, and what the figures in `istota usage`, `!usage` and the admin dashboard mean. The commands are in the [command line reference](cli/istota.md#usage-and-cost) and under [`!usage`](commands.md#usage-and-plan-limits).

## What is recorded

One row for each attempt, not for each task. A task that was retried, or that moved to the backup brain, has a row for each try, and their sum is what it used.

| Group | Fields |
|---|---|
| Who and what | `user_id`, `task_id`, `assignment_id`, `attempt_seq`, `origin`, `source_type`, `brain_kind`, `is_fallback` |
| Model | `model`, the one with the largest share, `effort`, `stop_reason`, `success`. A second table has a row for each model, where the brain reports them apart |
| Tokens | `billed_input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, and `has_totals` |
| Cost | `cost_usd`, `cost_basis`, `totals_source`: `model_usage` from Claude Code's figures for each model, or `derived` from the provider's answers. Do not mix the two in a cost per token |
| Rate limit | `rate_limit_type`, `rate_limit_status`, `rate_limit_resets_at`, where the brain reports them |
| Shape | `turns`, `model_requests`, `subagent_requests`, `compacted_requests` |
| Context | `initial_context_tokens`, `peak_context_tokens`, `context_window`. Empty, never 0, when not measured. The native brain does not measure them |
| Time | `duration_ms`, `duration_api_ms`, `service_tier`, `session_id` |

An attempt that was stopped before its result has no totals (`has_totals`). It is left out of the sums, not counted as zero.

Rows are kept for `[scheduler] usage_retention_days`, 180 by default, much longer than the tasks they belong to.

## Where a call came from

| Origin | Call |
|---|---|
| `task` | A task |
| `sleep_cycle` | The nightly memory pass, and the [review of old facts](memory.md#the-review-of-old-facts) |
| `traffic_review` | The [scheduled review](configuration/scheduler.md#traffic) of where tasks sent something |
| `shared_blocks` | Making a shared briefing block |
| `code_review` | The reviewer of the `code_review` skill |
| `context_triage` | Choosing the earlier messages a task gets |
| `speech_gate` | Deciding whether to answer in a [shared room](shared-rooms.md#when-a-message-is-answered) |
| `outbound_url_check` | Deciding whether a web address that [failed a check](sandbox.md#when-an-address-is-held) may be opened |
| `mail_triage` | Sorting the [first mail of a stranger](messaging/email.md#first-mail-from-a-stranger) |
| `reply_answer` | Reading a reply that may answer a held draft or a question |
| `confirmation_detector` | Deciding whether an answer asks for a confirmation |
| `money_classifier` | Sorting transactions |
| `money_statement_conversion` | Reading an uploaded statement |
| `i18n` | Translating Istota's own texts |
| `health_ocr`, `health_encounter_ocr`, `health_immunization_ocr` | Reading an uploaded health document |
| `health_explainer` | Explaining a lab value or an immunization |

Work that belongs to no single user has `__system__` as its user. The use of [removed users](user-removal.md) is together under `/removed`.

## What a cost is

`cost_basis` says what kind of number the row holds:

| Basis | Meaning | Shown as |
|---|---|---|
| `api` | The provider's own figure for a call billed by the token | An amount |
| `subscription` | What the same work would have cost at list price. Nobody is charged it | `—` |
| `estimated` | Worked out from the prices in the [catalogue](models.md#the-model-catalogue), because the provider gave none. A model with no known price counts as zero in it | `—` |
| `unknown` | It could not be told which | `—` |

- **A dash does not mean that the work was free.** It means that Istota has no charged amount for it. Look at the tokens, and at your provider's bill.
- In a group with several kinds, the amount is the `api` part alone. Nothing says that other rows are in the group, and nothing is added up across kinds.
- An amount can be lower than the bill, since an attempt that was cut off has none.
- An amount under one cent has four decimals.
- `istota usage --json` has every kind, in `cost_by_basis`.

| Brain | Basis |
|---|---|
| `claude_code` | `api` when the `claude` program says it used an API key, `subscription` when it used a plan, and `unknown` when it does not say. Never guessed from the settings |
| `native` | `api` when the provider reported a cost for every request of the attempt. OpenRouter does. Otherwise `estimated`, or `unknown` when nothing was measured |

## Tasks without a record

Two counts say what the figures leave out.

| Count | Meaning |
|---|---|
| Tasks that recorded no usage | Tasks that ran a model and left no row. Jobs that call no model, tasks that have not run and tasks stopped before they started are not in it |
| Rows without context | Rows that are left out of the averages. On the dashboard only |

The first is counted from the tasks, which are kept for `task_retention_days`, 7 by default. For a longer period it starts there; the command prints the date, and JSON has it as `unmeasured_since`. It is `null` in JSON when it cannot be told: for a period before that date, or with `--model` or an `--origin` other than `task`.

## Dates and groups

`--since` and `--until` take `YYYY-MM-DD`, as days in UTC, with the last day included. `--days` is at least 1. `--by model` uses the rows for each model, and shows `(unattributed)` where there is none. `--user` is a filter for the operator and not a protection.

## The Claude plan's limits

With a Claude subscription, Istota asks Anthropic how much of the plan is used. The admin dashboard, `!usage` for admins and `istota doctor`'s `runtime.subscription_usage` show the same reading.

| | |
|---|---|
| How often | At most once in 30 minutes for the whole install, also after a failure. A `Retry-After` from the server counts instead, up to six hours |
| Credential | `CLAUDE_CODE_OAUTH_TOKEN`, then `~/.claude/.credentials.json`, then the macOS keychain. Read only; an expired one is not renewed |
| An old reading | Stays on the card with its age and the error. A window whose reset has passed shows no percentage |
| No reading | No card. The long-lived token of a server install is often refused here, which is not a fault |
| Extra usage | Shown when the plan allows paid use beyond its limits. This is real money, and its percentage can go above 100 |
| Doctor | Warns from `subscription_usage_warn_percent`, and never fails. Skips when there is no reading |

The [settings](configuration/models-and-brain.md#brainclaude_code) start with `subscription_usage`.

## Used by

- [How to track token usage and cost](../how-to/operate/track-token-usage-and-cost.md)
- [Commands](commands.md#usage-and-plan-limits)
- [The admin pages](web-interface.md#admin)
