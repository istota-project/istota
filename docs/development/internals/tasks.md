# Tasks

This page follows one task through the code, from the insert to the delivered result: who owns each step, and where its data is kept. The statuses and source types as a user meets them are in [Tasks](../../reference/tasks.md). The loop that starts workers, the periodic checks and the deferred writes are in [Scheduler](scheduler.md).

## Creating a task

Every source ends in `db.create_task()`, which inserts a row with `status='pending'`.

| Source | Entry point | `source_type` |
|---|---|---|
| Talk message | `transport/talk/inbound.py` | `talk` |
| Web chat | `webui/app.py`, through `ingest_message` | `web` |
| Email | `transport/email/inbound.py` | `email` |
| SMS | `transport/sms/webhook.py` | `sms` |
| WhatsApp | `transport/whatsapp/`, from the webhook or the Baileys bridge | `whatsapp` |
| `TASKS.md` | `tasks_file_poller.py` | `istota_file` |
| `istota task` | `cli.py` | `cli` |
| `istota repl` | `repl/`, run inline by `run_task_inline` | `repl` |
| Scheduled job | `scheduler.check_scheduled_jobs` | `scheduled` |
| Briefing | `scheduler.check_briefings` | `briefing` |
| Subtask | the deferred file of a parent task | `subtask` |
| Assignment wake | `assignments/wakes.py` | `assignment` |
| Mail to a signup address | `db.create_signup_task`, when the mail is filed | `signup` |
| Group briefing | `briefings/group_runs.py`, `briefings/group_delivery.py` | `group_briefing_research`, `group_briefing_generation`, `group_briefing_delivery` |
| Shared block written by a model | `briefings/shared_block_agent.py` | `shared_block_research` |

No worker claims a `repl` task. The type is in `db.INLINE_ONLY_SOURCE_TYPES`, so only the REPL that created it runs it.

`tests/test_docs_inventories.py` holds the source types on the reference page to the ones the code creates. A new source needs a row there as well as here.

## Claiming a task

`claim_task()` runs in a worker thread. An atomic `UPDATE ... RETURNING` takes the next pending row and sets `status='locked'`, `locked_at` and `locked_by`. The order is `priority DESC, created_at ASC`. Workers filter by user and queue. A row whose `scheduled_for` is in the future is skipped, which is how a retry waits.

A foreground claim also applies the channel gate (`_CLAIM_CHANNEL_GATE_SQL`). A foreground task is not claimed while another one in the same conversation is `locked` or `running`. A task whose cancel was requested does not hold the gate, and neither does one that waits for an approval (`pending_confirmation`). A message that was already queued runs while the question is open. If its turn asks a question too, `confirmations.supersede_earlier_questions` closes the older one, so a chat has one open question from its own turns.

### Recovering tasks whose worker died

Before it claims, `claim_task` runs `fail_stuck_locked_running_tasks`. The cleanup gate runs the same pass, for rows that no claim touches.

| Row | Too old to retry | Otherwise |
|---|---|---|
| `locked` for more than 30 minutes | `failed` | back to `pending`, attempt not charged |
| `running` and stuck | `failed` | back to `pending`, attempt charged. `failed` when no attempt is left |

"Too old" is `max_retry_age_minutes` (60) since the user last asked for the task (`_REQUESTED_AT_SQL`): `confirmed_at` when it was confirmed, else `created_at`. A retry by the daemon does not start the count again. A `pending` task ages by another clock, `_PENDING_SINCE_SQL`: the last change that put it back to `pending`, or the end of its `scheduled_for`. `fail_ancient_pending_tasks` fails it after `stale_pending_fail_hours` (2). So a write to a pending row must leave `updated_at` alone, unless it makes the row runnable again.

"Stuck" is decided by the worker's heartbeat and not by how long the task ran. The worker writes `last_heartbeat` every `worker_heartbeat_seconds` (60) through the `_task_heartbeat` context manager. A running task is stuck when that has been silent for `worker_stuck_minutes` (10). If there was never a heartbeat, `started_at` must be older than `task_timeout_minutes` plus a margin. A slow task on the native brain, which has no process to look for, is therefore left alone. `_STUCK_RUNNING_PREDICATE` is the one statement of this rule. It has nothing to do with `HEARTBEAT.md`.

A worker can still lose its task that way and then finish. After the run, `process_one_task` compares the row's `attempt_count` with the one it claimed. If they differ, another worker owns the task and this result is dropped.

### After a restart

A restarted daemon does not have to infer anything. It holds a lock that allows one daemon, so every `locked` or `running` row at start belongs to the dead one. `recover_orphaned_tasks_on_startup` runs once before any worker starts. A row with a cancel request becomes `cancelled`. One that is out of attempts, too old, or a REPL task becomes `failed`. The rest go back to `pending` with the attempt charged and the heartbeat, lock and pid columns cleared. The final cases write a terminal event, so a web client that is watching does not wait for ever. `pending_confirmation` rows are left alone.

## Running a task

The worker sets the status to `running` and closes its database connection. The run itself holds no transaction.

`process_one_task` then takes one of three ways:

| Row | Function | What runs |
|---|---|---|
| `skill` is set | `_execute_skill_task` | The skill's CLI as a host-side subprocess, `python -m istota.skills.<skill>` for a bundled one. Its environment comes from `build_skill_env` over the whole skill index, so a variable that two skills declare is always there. No proxy: this is trusted code, not a model |
| `command` is set | `_execute_command_task` | A shell command in the task sandbox, with both proxies, through `sandbox.confined_command.run_confined_command`. Admins only, except for a precheck that names a skill CLI. A sandbox that cannot be built is a failed run |
| neither | `execute_task` | A model, through the [executor](executor.md) and a [brain](brain.md) |

The two steps of a group briefing that have no single prompt, `group_briefing_generation` and `group_briefing_delivery`, go to the briefings package before that choice.

Skill and command tasks have no skill selection, no prompt and no progress. Either one that prints a JSON object with `"status": "error"` has failed, even with exit code 0, because a skill CLI reports its own errors that way. A few health and location syncs run inside the daemon instead of a subprocess, since they need the encrypted store.

`execute_task` returns `(success, result_text, actions_taken_json, execution_trace_json)`. Progress goes through the [event stream](scheduler.md#task-event-streaming).

### From a schedule to the model

A scheduled job is not always a model task. A job has a `prompt` (or `prompt_file`), a `command` or a `skill`, and a command that is a plain `istota-skill` call is turned into a skill task. Only the first kind involves a model.

A run without a model can still hand work to one, by writing a subtask request:

```
$ISTOTA_DEFERRED_DIR/task_${ISTOTA_TASK_ID}_subtasks.json
```

After the run succeeds, `_process_deferred_subtasks` reads the file and creates a task with `source_type="subtask"`. The request must have a `prompt`. A `command` in it is refused, so the new task always goes to a model.

```mermaid
sequenceDiagram
    autonumber
    participant Cron as CRON.md job
    participant Sched as Scheduler
    participant Det as Skill or command run
    participant Dir as ISTOTA_DEFERRED_DIR
    participant Brain as Brain

    Cron->>Sched: due: create_task(source_type="scheduled")
    Sched->>Det: run, no model involved
    Det->>Dir: write task_ID_subtasks.json { prompt }
    Det-->>Sched: exit 0
    Sched->>Dir: apply deferred writes
    Dir-->>Sched: subtask prompts
    Sched->>Brain: create_task(source_type="subtask"): a model task
```

Only an admin's task may create subtasks. `max_subtasks_per_task`, `max_subtask_depth` and `max_subtask_prompt_chars` bound them. The child gets the parent's `conversation_token` and delivery target, so it cannot redirect its own output.

A command job is on the same rail as every other task, which has two effects. Its deferred writes are applied only if the whole command exits 0. And a read later in the same command does not see them, because reads go straight to the database.

### A precheck

A prompt job with a `precheck` fires as two tasks. The first has `tasks.job_phase = 'precheck'`. It runs the precheck as a command in the task's sandbox with the skill proxy, and posts nothing. Its exit code decides the rest:

- **Exit 0** completes it and, in the same transaction, queues the prompt task with the precheck's stdout in `precheck_output` (capped at 64 KiB). `execute_task` appends that output to the prompt in memory, fenced `JOB PRECHECK OUTPUT`. Exit 0 does not reset the job's failure count: a prompt that keeps failing on the same message must still reach the suspension threshold.
- **Exit 1** completes it as `nothing new` and resets the failure count. For the skill form (`istota-skill <skill> ...`) that holds only with no error envelope on stdout and nothing on stderr, since every skill CLI also exits 1 on an error; otherwise it is a failure. A shell precheck's exit 1 is always a skip.
- **Anything else** takes the ordinary failure path.

For `email watch`, exit 0 stores the `trigger` it printed in `trigger_key` and the new cursor in `trigger_cursor` on the prompt task. The scheduler, never the CLI, writes the cursor to the `_email_watch` KV namespace: on the prompt task's success, or at once on an exit 1. A failed prompt writes nothing, so the next precheck reports the same message. The job's cursors are deleted when it is re-enabled after being off or suspended and when it is deleted, so it starts as a first run rather than answering what arrived while it was stopped. When the envelope says `more`, `last_run_at` is rewound to the minute before the latest slot, so the job runs again once the in-flight guard allows.

## Handling the result

Back in the scheduler, the result is handled in one transaction.

### Success

1. An API error that arrived as an ordinary answer is a failure. So is an answer with a leaked tool call in it.
2. A question parks the task as `pending_confirmation`. What counts as one is [below](#deciding-that-an-answer-asks-for-approval).
3. Otherwise the status becomes `completed`, with the result, the actions and the trace.
4. The exchange is indexed for memory search.
5. `resolve_delivery_plan` turns the task's `output_target` into a list of destinations. See [delivery routing](scheduler.md#delivery-routing).

### Deciding that an answer asks for approval

Three rules, in this order:

- **A declared ask.** The model ran `istota-skill sensitive_actions ask`, which leaves a marker. `consume_declared_ask` reads and removes it right after the run, failed runs included, so that no later attempt finds it. It parks the task whatever the answer says, on any surface that can hold a task, for scheduled jobs too. With `--extra` the action is an optional addition to finished work, and it parks only where an offer does, as below.
- **The wording.** `asks_for_confirmation` matches a request for confirmation in the last paragraph. If that paragraph is a draft or a list, the paragraph above it counts when it ends in `?` or `:`. Quoted text, code fences and inline code are skipped.
- **The classifier.** For an answer somebody is waiting for, a small model decides when a question in the last two paragraphs names an action or offers to do something, such as "Want me to file both?" (`approval_question_candidate`). It is asked one thing: would a yes make the assistant create, change, send or delete something it can name?

A list of sources at the end of an answer is skipped, so the paragraph above it counts as the last one.

An offer is held only where the question is asked in place. In a shared room the question goes to one person in private, and the answer with it, so an offer there stays in the answer as text. So does one in an answer to mail, where the park would hold the reply. What the turn wrote is applied when it parks on an offer that was declared with `--extra` or found by the classifier. For any other approval it waits for the yes.

`db.confirm_task` puts a confirmed task back to `pending` with `confirmed_at` set, and it runs again. `db.cancel_pending_confirmations` cancels a parked task when the user writes something else in the same conversation, except for a private question.

### Failure

A task that was cancelled ends as `cancelled`. Any other failure goes to `decide_retry`.

A retry waits 1 minute, then 4 minutes, then 16, and so on: each wait is four times the last. With `max_attempts` at its default of 3 there are two retries, after 1 and 4 minutes. These are not retried:

- a cancelled task
- a policy refusal
- a task killed for using too much memory
- a permanent API error, such as an unknown model, an expired key or a prompt that is too long. The Claude Code CLI reports a status for these. Where there is none, the text of the error decides
- a command killed by SIGPIPE, since running the whole string again would repeat what it already did

Transient API errors are retried inside the brain first, so they do not use up an attempt. See [Brain](brain.md#api-error-helpers).

A shutdown is not a failure either. The stop signal reaches the whole process tree and can kill a model process while the daemon shuts down in good order. When a shutdown was requested and the error says that a signal ended the process, `db.release_task_for_restart` puts the task back to `pending`, with no attempt charged and no wait. The number of such releases has no limit. `fail_ancient_pending_tasks` counts from the last one, so it fails only a released task that no worker takes. The task's deferred files are deleted.

`worker_pid` is cleared whenever a task leaves `running`. The cancel paths signal whatever pid the row has, and an old one could belong to another process by then.

For a scheduled job, the failure also counts towards the job's own limit, which suspends it. See [Jobs and health checks](jobs.md).

## Stopping a running task

`!stop` and the web cancel endpoint share `commands.stop_task`. A `pending` task, queued or between two attempts, is set to `cancelled` in one conditional update, so a worker claiming it at that moment either loses the row or finds `cancel_requested` set. `stop_task` then writes the `cancelled` and `done` events itself, as no worker will. A task that was stopped while an attempt ran becomes `cancelled` also when that attempt fails for another reason, a policy refusal aside.

The rest of this section is about a task whose attempt runs.

Cancelling from chat (`!stop`) or the web cancel endpoint, and a task hitting `task_timeout_minutes`, all signal the **whole process group** rather than the brain's own process. `kill_process_group(pid, sig)` is the one implementation, shared by both kill paths in `ClaudeCodeBrain`'s streaming spawn, by `!stop` and the web endpoint, and by the scheduler's and the native brain's timeout kills.

Killing only the top-level process would leave everything it launched running with nothing to stop it.

`!stop` and the web endpoint signal only from the process that runs the scheduler: the daemon, or `istota serve`, where the scheduler and the web app share one process. The recorded pid is a number in that process's PID namespace, and on the Docker stack the web app runs in another container with a namespace of its own. There the cancel sets `cancel_requested` alone. The worker's own process watches that flag while the attempt runs and sends the recorded pid SIGTERM within about two seconds, so a Claude Code task stops in a long tool call, and on its non-streaming path, rather than at its next event or at exit. The same watch covers a group member's removal, which sets the flag from the web container too.

The function falls back to signalling the single process when the pid leads no group of its own. A non-leader shares the daemon's group, so signalling it would kill the scheduler; every `worker_pid` written today is a leader's. It never raises, because the brain's timeout calls it from a `threading.Timer` callback where an exception would report a timeout while leaving the process alive.

Background work the daemon starts on its own, such as the sleep cycle, stops only its top-level process.

## After the transaction

1. `_drain_deferred_ops` applies the [deferred writes](scheduler.md#deferred-db-operations).
2. The progress message in Talk and the log-channel message get their final text.
3. The result goes to every push destination in the plan. The web and the REPL read the event stream and need no push.
4. A briefing's edition is saved under the briefing's name if a destination took it, so that its next run does not repeat it.
5. For an assignment, `finish_wake` ends the wake. `process_one_task` is a thin wrapper around `_process_one_task` that does this, so no return path has to.

## Log channel messages

With a log destination configured, each task leaves an entry like this:

```
**[#12345]** ✅ Done (3 actions) - #channel-name
Skills: calendar, email, files, memory, sensitive_actions
📅 Listed calendar events
📧 Sent email reply
📄 Read USER.md
```

The skills line comes from `selected_skills` on the row. `execute_task` saves it with `save_task_selected_skills()` before the model starts, and the entry reads it back at the end, so code between the two must not clear it. `[scheduler] log_channel_show_skills` turns the line off. Skill and command tasks never have one.

## Adding a column to tasks

Every query that rebuilds a `Task` selects the shared `_TASK_COLUMNS` list, not `SELECT *`. A new column on `tasks` goes in six places:

1. The `CREATE TABLE tasks` statement in `schema.sql`
2. The `_add_columns(conn, "tasks", …)` call in `_run_migrations()`, for an upgraded database
3. `_TASK_COLUMNS`
4. The `_row_to_task()` mapping
5. The `Task` dataclass
6. `create_task()`, when the column is set at creation

`_row_to_task` reads `row["name"]` directly, so a column in the mapping but missing from `_TASK_COLUMNS` raises `IndexError` rather than reading as `None`.

## Database connections are short

The scheduler opens a connection for each phase and closes it: claim, result, finalize. Each `with db.get_db()` block is its own transaction. SQLite has one writer, so a connection held across a model run would stop every other worker.
