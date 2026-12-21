# Task lifecycle

A task moves through several stages from creation to completion. This document traces the full path, including which process owns each stage and where data is persisted.

## Status flow

```
pending → locked → running → completed
                           → failed
                           → pending (retry, after a backoff)
                           → cancelled (!stop, web cancel)
                           → pending_confirmation → pending (on confirm; the task runs again)
                                                  → cancelled (on deny, timeout, or a new
                                                    message in the same conversation)
```

A confirmed task goes back to `pending` with `confirmed_at` set (`db.confirm_task`) and is claimed and run again. `db.cancel_pending_confirmations` cancels a parked task when the user sends something else in the same conversation, unless the question was asked privately (`private_park`), and a confirmation left unanswered past its timeout is cancelled with the error "Confirmation request timed out".

## Creation

Tasks enter the queue from multiple sources:

| Source | Entry point | `source_type` |
|---|---|---|
| Talk message | Talk poller (`transport/talk/inbound.py`) | `talk` |
| Web chat | Web POST → `ingest_message` (`webui/app.py`) | `web` |
| Email | Email poller (`transport/email/inbound.py`) | `email` |
| SMS | Provider webhook (`transport/sms/webhook.py`) | `sms` |
| WhatsApp | Cloud API webhook or Baileys bridge (`transport/whatsapp/`) | `whatsapp` |
| TASKS.md file | File poller (`tasks_file_poller.py`) | `istota_file` |
| CLI | `istota task` command (`cli.py`) | `cli` |
| REPL | `istota repl` (inline, `run_task_inline`) | `repl` |
| Scheduled job | `check_scheduled_jobs()` in scheduler | `scheduled` |
| Briefing | `check_briefings()` in scheduler | `briefing` |
| Subtask | Deferred JSON from a parent task | `subtask` |
| Assignment wake | `assignments/wakes.py` | `assignment` |
| Group briefing and agent shared block | `briefings/group_runs.py`, `briefings/group_delivery.py`, `briefings/shared_block_agent.py` | `group_briefing_research`, `group_briefing_generation`, `group_briefing_delivery`, `shared_block_research` |

All sources call `db.create_task()`, which inserts a row with `status='pending'`. A REPL task is never claimed by a worker: `repl` is in `db.INLINE_ONLY_SOURCE_TYPES`, so only the REPL that created it runs it.

## Claiming and locking

`claim_task()` runs inside a worker thread. It uses an atomic `UPDATE...RETURNING` to grab the next pending task, setting `status='locked'` with the worker ID and timestamp. Before claiming, it runs stale lock cleanup:

1. Fail tasks locked > 30 min that are too old to retry
2. Release recent stale locks back to `pending`
3. Fail stuck `running` tasks that are too old to retry
4. Release recent stuck `running` tasks back to `pending`, counting the attempt. "Stuck" is decided by worker liveness, not a flat runtime (ISSUE-112): a `running` task is reclaimable once its `last_heartbeat` has been silent longer than `worker_stuck_minutes` (default 10), or, if it never heartbeated, once `started_at` exceeds `task_timeout_minutes` + grace. The running worker pings `last_heartbeat` every `worker_heartbeat_seconds` (default 60), so a slow-but-alive worker (e.g. the in-process native brain) is never reclaimed
5. Fail stuck `running` tasks that have used up `max_attempts`

"Too old" is `max_retry_age_minutes` (default 60) since the task was created. Tasks are ordered by `priority DESC, created_at ASC`, and a task whose `scheduled_for` (a retry backoff) is still in the future is skipped. Workers filter by `user_id` and `queue` type. A foreground claim also applies the per-channel gate: a pending foreground task is not claimable while another foreground task in the same conversation is `locked`, `running` or parked in `pending_confirmation` (unless that park is private).

## Execution

After claiming, the worker immediately updates status to `running` and closes the DB connection. Everything from here until result processing happens outside any DB transaction to avoid long locks.

`process_one_task` forks three ways: a `task.skill` goes to `_execute_skill_task()`, a `task.command` to `_execute_command_task()`, and everything else to the brain.

### Skill tasks

If the task names a `skill`, it runs via `_execute_skill_task()` — a direct host-side subprocess invocation of that skill's CLI (`python -m <skill module>`, through `sandbox.process_group.run_capture`), with the same manifest-derived env the prompt path would have resolved. No skill selection, no prompt assembly, no model call.

### Command tasks

If the task has a `command` field (shell scheduled jobs), it runs via `_execute_command_task()`, which is admin-only and hands the command to `sandbox.confined_command.run_confined_command`. That runs it in the task sandbox with both proxies, through `sandbox.process_group.run_capture` (a `Popen` with `start_new_session=True`, so a timeout SIGKILLs the whole process group rather than blocking on an orphaned grandchild), and its env is `build_task_runtime`'s, so credentials stay with the proxy. A failure to build the sandbox is a failed run, never a run outside it. No skill selection, no model, no prompt assembly.

### Prompt tasks

For all other tasks, `execute_task()` handles the full pipeline:

1. **Skill selection** — single axis: `select_skills()` runs deterministic matching (`always_include` / `source_types` / `file_types` / sticky / companions, minus `exclude_skills`) to produce the **eager** set (full body in the prompt). Keyword and resource matching are no longer selectors, and there is no progressive-disclosure partition. Every other eligible skill (`eligible_skill_names`) becomes a one-line **menu** entry the model pulls in on demand
2. **Persist selected skills** to DB via `save_task_selected_skills()`
3. **Load skill docs** and resolve env vars
4. **Context loading** (the Talk message cache for a Talk task, the DB transcript for every other surface and as Talk's fallback)
5. **Memory loading** (USER.md, knowledge facts, GROUP.md, CHANNEL.md, dated memories, recalled memories, playbooks)
6. **Prompt assembly** (see [executor docs](executor.md) for section order)
7. **Brain execution** — the executor picks the brain with `resolve_brain_kind(task.source_type, config.brain, override=task.brain)`: the room's or job's pinned kind, then `[brain.source_type_overrides]`, so a deployment can route (say) briefings to a cheaper brain than Talk, then `[brain] kind`. It builds a `BrainRequest` and calls `brain.execute(req)`. If the primary brain is unavailable, the fallback brain reruns the same request, unless the kind was pinned. The default `ClaudeCodeBrain` spawns `claude -p - --output-format stream-json` and parses the stream. `NativeBrain` runs an in-process agent loop over HTTP against any OpenAI-compatible model. See [brain](brain.md).
8. **Result composition** (still in executor, with the helpers in `session/result.py`) — `_compose_full_result(text, trace)` handles context-management boundaries and terse-result recovery; both brains produce the same `(result_text, execution_trace)` shape.

The executor returns `(success, result_text, actions_taken_json, execution_trace_json)`.

### Progress updates

Progress flows through task-event streaming, not per-consumer callbacks. The executor adapts the brain's `StreamEvent`s into typed `TaskEvent`s and writes them to the `task_events` log via an `EventWriter`. `process_one_task` subscribes three in-process consumers to that log:

- **`TalkEventSubscriber`**: edits the ack message in place with rate-limited progress
- **`LogChannelSubscriber`**: accumulating edit of the operator's log-channel message
- **`PushNotificationSubscriber`**: ntfy on long-running tasks

The web SSE endpoint reads the same `task_events` table directly (the table is the bus, no IPC). The old `_make_talk_progress_callback` / `_make_log_channel_callback` / `_composite_callback` chain is gone.

## Result processing

Back in the scheduler, `process_one_task()` handles the result inside a DB transaction:

### Success path

1. **API error guard**: detect API errors masquerading as success (exit 0 with error text)
2. **Malformed output guard**: detect leaked tool-call XML — reclassify as failure
3. **Confirmation check**: a declared ask (`istota-skill sensitive_actions ask`, whose marker `scheduler.consume_declared_ask` reads and removes after the run and before anything else reads its result, failed runs included) parks whatever the wording, on any surface that can hold the task, scheduled jobs included. Otherwise a regex match for confirmation requests in the answer's final paragraph, or in the last paragraph ending in `?` or `:` when that paragraph ends on the request and introduces a draft or list below it, skipping quoted, fenced and inline-code text (`scheduler.asks_for_confirmation`); then, for an attended answer, the confirmation classifier when any question in the last two paragraphs names an action (`scheduler.approval_question_candidate`) → `pending_confirmation`
4. **Update to `completed`**: stores result, actions_taken, execution_trace
5. **Memory search indexing**: index conversation under user and channel namespaces
6. **Delivery routing**: `transport.routing.resolve_delivery_plan` turns `output_target` into an ordered, channel-resolved destination list (Talk, email, ntfy, TASKS.md write-back, or stream surfaces web/REPL). Stream destinations need no push — the `task_events` log is the delivery

### Stopping a running task

Cancelling from chat (`!stop`) or the web cancel endpoint, and a task hitting `task_timeout_minutes`, all signal the **whole process group** rather than the brain's own process. `kill_process_group(pid, sig)` is the one implementation, shared by both kill paths in `ClaudeCodeBrain`'s streaming spawn, by `!stop` and the web endpoint, and by the scheduler's and the native brain's timeout kills.

Killing only the top-level process left everything it had launched still running with nothing to stop it — a cancelled test run kept every core on the host busy until the next restart.

`!stop` and the web endpoint signal only from the process that runs the scheduler: the daemon, or `istota serve`, where the scheduler and the web app share one process. The recorded pid is a number in that process's PID namespace, and on the Docker stack the web app runs in another container with a namespace of its own. There the cancel sets `cancel_requested` alone. The worker's own process watches that flag while the attempt runs and sends the recorded pid SIGTERM within about two seconds (ISSUE-812), so a Claude Code task stops in a long tool call, and on its non-streaming path, rather than at its next event or at exit. The same watch covers a group member's removal, which sets the flag from the web container too.

The function falls back to signalling the single process when the pid leads no group of its own. A non-leader shares the daemon's group, so signalling it would kill the scheduler; both of today's `worker_pid` writers record leaders, so the fallback guards a future caller rather than either brain. It never raises, because the brain's timeout calls it from a `threading.Timer` callback where an exception would report a timeout while leaving the process alive.

Background work the daemon starts on its own, such as the sleep cycle, is not covered yet and still stops only its top-level process.

### Failure path

1. Check if task was cancelled by user (`!stop` command)
2. Retry with exponential backoff (1, 4, 16 min) if attempts remain
3. Mark permanently `failed` after `max_attempts` (default 3)
4. Track scheduled job consecutive failures; auto-disable after threshold

## Post-completion

After the DB transaction closes:

1. **Deferred operations**: `_drain_deferred_ops` processes JSON files from the sandbox temp dir — a sweep for retired file types, then eleven handlers (subtasks, sent emails, mail grants, KV ops, KG ops, health ops, Garmin import, Istota calendar events, sender flags, user alerts, email output), each guarded so one that raises costs only its own files. A guest's turn and a briefing research task have their deferred files purged instead, and a correspondent's turn keeps only an allowlist of them. A scheduled job answering connected-account mail as a correspondent keeps its own list (`JOB_POSTURE_KEPT_SUFFIXES`: user alerts, sender flags, mail grants, and calendar events when `calendar` is allowed)
2. **Briefing digest**: save for next-run deduplication
3. **Talk progress finalize**: edit ack message with final summary
4. **Log channel finalize**: edit/post completion message with skills and tool summary
5. **Result delivery**: fan out to every push destination in the resolved plan (Talk, email, ntfy, TASKS.md); stream surfaces (web, REPL) deliver via the `task_events` SSE log

## Log channel messages

When a user has `log_channel` configured, each task gets a log channel entry showing:

```
**[#12345]** ✅ Done (3 actions) - #channel-name
Skills: calendar, email, files, memory, sensitive_actions
📅 Listed calendar events
📧 Sent email reply
📄 Read USER.md
```

The skills line is populated by reading `selected_skills` from the DB after task completion. Controlled by `log_channel_show_skills` (default: true) in the `[scheduler]` config section.

## Data flow gotchas

### Adding a column to tasks

Every query that rebuilds a `Task` selects the shared `_TASK_COLUMNS` list, not `SELECT *`. A new column on `tasks` goes in six places:

1. The `CREATE TABLE tasks` statement in `schema.sql`
2. The `_add_columns(conn, "tasks", …)` call in `_run_migrations()`, for an upgraded database
3. `_TASK_COLUMNS`
4. The `_row_to_task()` mapping
5. The `Task` dataclass
6. `create_task()`, when the column is set at creation

`_row_to_task` reads `row["name"]` directly, so a column in the mapping but missing from `_TASK_COLUMNS` raises `IndexError` rather than reading as `None`.

### Skills are saved before execution, read after

`save_task_selected_skills()` runs early in `execute_task()`, before the Claude subprocess launches. The log channel finalize reads them back from the DB after the task completes. Any code path that clears or overwrites the row between those points would lose the skills data.

### DB connections are short-lived

The scheduler opens and closes DB connections for each phase (claim, execute, result processing, finalize). This is intentional — long-held connections would block other workers via SQLite's write lock. Each `with db.get_db()` block is a separate transaction.

### Skill and command tasks skip the executor

Shell command tasks (`task.command` is set) and skill tasks (`task.skill` is set) bypass `execute_task()` entirely. They have no skill selection, no prompt, no streaming. Their log channel entries will never show skills.
