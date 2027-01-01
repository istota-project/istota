# Scheduler

The scheduler is one process with one main loop. The loop starts worker threads for waiting tasks and runs every periodic check. This page covers that loop, the checks, the worker pool, the protection against memory pressure, the event stream, delivery and the deferred writes. What happens to one task is in [Tasks](tasks.md). The settings are in [`[scheduler]`](../../reference/configuration/scheduler.md).

## Modes

**Daemon mode** (`run_daemon`) is the long-running process with a `WorkerPool`. A file lock on `/tmp/istota-scheduler-daemon.lock` allows one instance. SIGTERM and SIGINT shut it down in order. It starts the `AsyncRuntime` described below and stops it on shutdown.

**Single-pass mode** (`run_scheduler`) runs the checks marked `one_shot` in the gate table once each (`_run_interval_gates_once`, synchronously and in table order), processes tasks until none remain or a `max_tasks` limit is hit, then exits. It is for tests and one-off runs. `process_one_task` starts the same asyncio runtime on first use here, and `run_scheduler` calls `reset_async_runtime()` before it returns.

## Persistent asyncio runtime

All of the daemon's Talk I/O runs on one asyncio loop, on its own thread, with one pooled `httpx.AsyncClient` (`src/istota/async_runtime.py`). Connections to Nextcloud are therefore reused, and no loop is built and torn down per call.

- **`AsyncRuntime`** owns the loop thread; `submit(coro, *, timeout=None)` bridges sync→async via `run_coroutine_threadsafe`. `stop(timeout=10)` cancels in-flight coroutines, runs cleanup hooks (closing the shared client), then stops the loop. It cancels first, so that no hook closes the client under a live request.
- **`run_coro(coro, *, timeout=None)`** is what every sync Talk call site uses (`run_coro(post_result_to_talk(...))`, `run_coro(poll_talk_conversations(config))`, …). It lazily starts the process-global runtime on first use.
- **`get_talk_client(config)`** is a process-global persistent `TalkClient` singleton; every Talk delivery path pulls from it so they share one connection pool.

In the daemon, every `TalkClient` method has to run on that loop, through `run_coro`, because the client is bound to it. Do not construct a `TalkClient` of your own there. Email delivery uses `asyncio.run`, since it is synchronous SMTP.

## Main loop

```python
recover_orphaned_tasks_on_startup()  # once, under the lock, before any worker starts
gates = build_interval_gates(config, ...)   # every periodic check, in run order
clocks = seed_interval_clocks(gates, config)

while not shutdown_requested:
    watchdog.tick()
    refresh_user_profiles_if_changed()  # one row read; picks up profile writes from other processes
    pool.dispatch()                     # FIRST — spawn workers for users with pending tasks
    _tick_interval_gates(gates, clocks, ...)  # run each gate that is due, in table order
    _dispatch_sleep()                   # rest of poll_interval (5s), re-dispatching every dispatch_interval
```

`pool.dispatch()` runs first, before the clock is read, since every check below it can delay a waiting task. `_dispatch_sleep` dispatches again every `dispatch_interval` without running the checks. With 0, or a value at or above `poll_interval`, there is one dispatch per tick.

Recovery at start is described in [After a restart](tasks.md#after-a-restart).

Each periodic check is one `IntervalGate` row in `build_interval_gates` (`scheduler.py`): its name, its interval (a `config.scheduler` field or a fixed number of seconds), an `enabled` condition, how its clock is seeded, whether it runs on a background thread, and whether `run_scheduler` runs it too. The list order is the run order, and parts of it matter: shared files are organized before TASKS.md is polled, and the backup staleness alert runs straight after the backup gate. `tests/test_docs_inventories.py` holds the table below to that function.

| Gate | Interval | Thread |
|---|---|---|
| `loop-alive` (the scheduler badge on the admin page) | 30s | loop |
| `briefings` (personal and group) | `briefing_check_interval` (60s) | loop |
| `shared-blocks` | `briefing_check_interval` | loop; generation on worker threads |
| `shared-block-request`, `health-extract-request`, `avatar-upload`, `money-classify-request`, `money-convert-request`, `mail-account-test-request`, `mail-probe-request`, `notification-handoff` | 1s | loop; each hands real work to a thread |
| `briefing-triggers` (NC-app trigger files) | `tasks_file_poll_interval` (30s) | loop |
| `tree-watch` | `tree_watch_interval` (30s); Nextcloud mount only | loop |
| `module-job-sync` (the `_module.*` rows) | 600s | loop |
| `scheduled-jobs` (syncs a changed CRON.md first) | `briefing_check_interval` | loop |
| `assignments` (reap orphaned wakes, then create due ones) | `briefing_check_interval` | background |
| `sleep-cycles` | `briefing_check_interval` | background |
| `travel-timezone` | 900s; `[location] enabled` | background |
| `email-poll` | `email_poll_interval` (60s) | background |
| `sharing-ics-poll` | 60s | background |
| `sharing-ocm-expire` | 3600s | loop |
| `shared-files` | `shared_file_check_interval` (120s); mount only | loop |
| `tasks-file-poll` | `tasks_file_poll_interval` (30s) | loop |
| `recent-files` | `recent_files_interval` (60s) | background |
| `cleanup` | `briefing_check_interval` | loop |
| `status-write` (PUTs on change, else every 300s) | 60s | loop |
| `db-health` | `db_health_check_interval` (24h) | background |
| `doctor` | `doctor_check_interval` (1h) | background |
| `doctor-request` (a run the admin Health pane asked for) | 1s | loop |
| `browser-instances` | 15s; `[browser] enabled` | background |
| `vpn-suspension` | 60s | background |
| `model-catalogue` | 900s | background |
| `worktree-reap` | `worktree_reap_interval` (6h) | background |
| `scratch-sweep` (finished tasks' `scratch-<id>` directories) | 1800s; `[developer] enabled` and `repos_dir` | background |
| `sandbox-cache-sweep` | `sandbox_cache_sweep_interval` (6h) | background |
| `avatar-import` | `avatar_import_interval` (6h) | background |
| `whatsapp-requests` | every tick | background |
| `room-notices` | 30s | background |
| `mail-log` (the log file of each account that answers to somebody else) | 30s | background |
| `mail-digest` (the daily list of mail an account that answers strangers did not answer, once its hour has come) | 600s | background |
| `room-offers` (the bell rows of owners a room was offered to) | 30s | background |
| `phone-room-backfill` | 60s | background |
| `closed-question-index` | 60s | background |
| `traffic-review` (a model's look at [the record of traffic](egress.md#the-record-of-traffic), when one is due) | 3600s; `[traffic] review` | background |
| `i18n-translate` (fills the string catalog) | 60s; `[i18n] enabled` | background |
| `whatsapp-pairing` | every tick; only when the Baileys bridge is wanted | loop |
| `skill-overlay-reindex` | `skill_overlay_reindex_interval` (6h) | background |
| `memory-maintenance` (memory retention) | 86400s | background |
| `vault-retire` | 3600s; only while a legacy vault import is pending | background |
| `credential-backup` | `credential_backup_interval` (24h) | background |
| `credential-maintenance` (history, audit, step-up, secret-link, config-request and network-request pruning) | 86400s | background |
| `relics-reconcile` (relic files and rows a crash or a restore left out of step) | 3600s | background |
| `operator-persona` | 300s | background |
| `db-backup` | `db_backup_interval` (24h) | background |
| `backup-stale-alert` | every tick | loop |
| `scheduler-stats` | `scheduler_stats_interval` (60s) | loop |
| `host-pressure-breadcrumb` | `host_pressure_breadcrumb_interval_seconds` (300s) | loop |
| `host-pressure-sample` (feeds the admission gate) | `host_pressure_sample_interval_seconds` (30s) | loop |
| `heartbeats` | `heartbeat_check_interval` (60s) | background |
| `push-dispatch` | `[push] dispatch_interval_seconds` (5s) | background |

### Intervals of zero

A gate whose interval is 0 or less runs on every tick, unless its `enabled` condition tests the interval too. Most gates with a config key do, so 0 turns them off: the `TASKS.md` poll and the briefing trigger files with it, the shared-file organizer, the tree watch, heartbeats, `db-health`, the doctor run, the worktree reap, the cache sweep, the recent-files index, the overlay reindex, the avatar import, both backups, the stats line, the two host-pressure gates and push. The email poll and the gates on `briefing_check_interval` have no such test, so a 0 there runs them on every tick.

### Reading a Nextcloud mount less often

On the Nextcloud mount, the `CRON.md` sync, the shared-file organizer and the `TASKS.md` poll read the mount only after the tree watch saw a change in the folders they read, and once an hour regardless. The watch sends one PROPFIND on the bot's root per interval and walks down only the folders whose ETag changed. It tells the mount's rclone rc which listings to drop, so the mount can keep its directory cache for ten minutes. Where the watch cannot answer (a local workspace, a failed pass, a root on external storage), each poller reads on its own interval.

### Jobs that modules add

Auto-seeded `_module.*` rows are synced by the `module-job-sync` gate every ten minutes, not with the CRON.md sync, so a newly enabled module, a new user or a Garmin connection is seeded within ten minutes. They dispatch as skill-tasks — `feeds.run_scheduled` and `feeds.prune`, `money.run_scheduled`, and `health.garmin_sync` for users with a Garmin connection. `_purge_obsolete_skill_jobs` removes rows whose skill name is no longer in the index. Before queuing `feeds.run_scheduled`, `check_scheduled_jobs` reads the user's feeds database in-process (`feeds.db.has_due_feeds`); when no feed is due it advances `last_run_at` and creates no task. A pre-check that fails queues the task as before.

### Skipping late work

`cron_max_staleness_minutes` (60) applies when `check_scheduled_jobs` and `check_briefings` insert a task. After a long outage a fire that is later than that is skipped, and the job resumes from its next time. Otherwise everything missed would start at once.

Talk polling runs in a separate daemon thread, started at scheduler launch.

### Answers to the web process

`webui/daemon_answers.py` is not a gate. `run_daemon` starts it, and its thread `web-requests` looks for requests every 0.2 s on a connection it keeps, because somebody is waiting for the answer and the gates run once per `poll_interval`. Each kind of request is a lane with threads of its own, so a slow one holds up no other:

| Lane | Threads | Asked by |
|---|---|---|
| `_web_cli` (`webui/cli_requests.py`) | 4 | The speech gate for a web room, and the reply classifier for an SMS or a WhatsApp webhook, where the web process cannot make the `claude` CLI its [network namespace](brain.md#claudecodebrain) |
| `_health_explain` (`health/explain_requests.py`) | 3 | The biomarker explainer |

A request holds a prompt or health values. The daemon takes it out of the database when it finds it and leaves a `taken:<id>` row without the contents. Reading the answer deletes it. A web process that stops waiting takes its request back, and the lane clears what a killed one left. After a restart the daemon answers what the one before it had taken, to say that nobody is at work on it.

The web process can tell a request that nobody worked on from one whose model gave no usable answer, and the explainer asks again at once after the first. The time limit of a classifier counts from when its request was left.

### Off-thread periodic checks

A gate marked background runs on a thread of its own, because it can outlast a tick. Inline, it would block `pool.dispatch()` for as long as it runs. The reasons:

| Check | Why it can run long |
|---|---|
| `assignments` | a wake's finish reads and writes the scratchpad and validated files on the mount, and both halves send bell notices |
| `db-health` | walks every per-user DB |
| `db-backup` | walks every per-user DB, writing to the rclone FUSE mount, where latency is unbounded |
| `sleep-cycles` | synchronous per-user LLM calls |
| `travel-timezone` | opens a per-user `location.db` and may send a notification |
| `email-poll` | one IMAP connection per message read and another per message with attachments, each attachment uploaded to Nextcloud over WebDAV — network I/O with no bound, whose duration an outside sender can influence |
| `doctor` | the model CLI and forge checks each spawn a `--version`, and a binary can hang |
| `worktree-reap` | fetches each bare clone and walks each candidate checkout, so it waits on the forge and the disk |
| `scratch-sweep` | deletes whole virtual environments and repository copies |
| `sandbox-cache-sweep` | walks every cache tree and shells to `uv` and `npm`, either of which can take minutes on a cold cache |
| `skill-overlay-reindex` | embeds every binding overlay, which can load the embedding model first |
| `sharing-ics-poll`, `model-catalogue` | network I/O to hosts outside the deployment |
| `heartbeats` | the `self-check` type runs the whole doctor registry; the sweep commits per check so it holds no long write transaction |

`_spawn_background_check(name, fn, inflight, *, overlap_expected=False)` starts a `bgcheck-<name>` daemon thread. It skips the tick when the last run under that name is still going, so a stuck check cannot pile up threads. The skip is logged. `overlap_expected=True` lowers that line to DEBUG for the checks that often run longer than their interval: sleep cycles, travel timezone, email poll, ICS poll, the recent-files index, browser instances, translations, heartbeats and push. Exceptions are contained and logged.

The clock advances when the thread starts. The backup staleness alert therefore reads the last good run from the database instead, which only a finished backup writes.

`doctor` runs again and again, and not only at boot, because what it catches happens later: a mount drops, a credential expires, a program disappears.

A stall watchdog covers the whole loop and alerts after `loop_stall_alert_seconds`.

## Memory pressure

### Host memory breadcrumb

Every `host_pressure_breadcrumb_interval_seconds` (default 300), the loop writes one `host_pressure` line carrying `MemAvailable`, `Shmem`, `SwapFree`, the PSI memory figures, per-tmpfs usage, and `shmem_unaccounted_kb` — `Shmem` minus the summed tmpfs usage. It runs whether or not the host is under pressure, because a slow leak crosses no threshold until the day it is fatal.

`shmem_unaccounted_kb` separates shared memory that a mount accounts for from memory that is in no filesystem at all.

The line goes to its own logger (`istota.scheduler.pressure`), so a series over several days can be taken from the log with one `grep host_pressure`. A sampling failure logs under `host_pressure_error`, so a parsed series never has a row without fields. An error here never reaches the loop.

It costs a few small file reads, so it stays on the loop thread. `host_pressure_enabled = false` turns it off; so does an interval of 0. On a platform with no PSI interface (macOS, a kernel without `CONFIG_PSI`) it says so once and then no-ops.

`maintenance/host_pressure.py` uses only the standard library. Every reader takes its `/proc` root as a parameter and none of them raise. `python -m istota.maintenance.host_pressure --snapshot` produces the threshold snapshot that attributes shmem to mounts, containers and `memfd` fd holders.

### Admission gate

`_check_host_pressure()` samples on its own cadence (`host_pressure_sample_interval_seconds`, default 30 — faster than the breadcrumb, because this reading feeds a decision rather than a series) and hands the sample to the worker pool. `WorkerPool._admission_decision()` reads it: below `min_available_memory_mb` of `MemAvailable` (default 768), or with PSI `memory some avg10` above `host_pressure_psi_threshold` (default 40), the gate is shut.

The gate is about starting work, never about stopping it. Running tasks are not touched. The pending row waits, as it does when a worker cap is full. The gate is asked in `dispatch()` and again by each worker before it claims. Without the second check a live worker would go on taking tasks in the slot it has.

It is open in every uncertain case: sampling disabled, both thresholds at 0, no sample yet, a sample that would not parse. `update_pressure(None)` clears rather than latches, so a sampler that starts failing cannot leave a stale bad reading holding the queue shut for the life of the process. One task too many on a busy host is a slow task, while a broken sampler that stops all work is an outage with no visible cause.

A shut gate logs `dispatch_admission_closed` once on the first closed tick and then at most once per `host_pressure_alert_cooldown_seconds` (default 900), and again when the gate has been open in between. The same cooldown bounds the threshold snapshot and the operator alert. `host_pressure_shmem_unaccounted_alert_mb` (default 1024) is a third reason to take a snapshot. It does not close the gate, since memory that swap absorbs is no reason to refuse work.

### Per-task cgroups

`sandbox/cgroup.py` puts each task's subprocesses in `<unit cgroup>/task-<id>/` with `memory.max`, `memory.swap.max`, `pids.max` and `cpu.max` set from `task_memory_max_mb` (2048), `task_swap_max_mb` (512), `task_pids_max` (512) and `task_cpu_max_percent` (200, a percentage of one core). A tree that overruns is OOM-killed inside its own group: one failed task instead of a problem for the host. bwrap isolates a task's files and network, and the one resource it bounds is the size of `/tmp` (`task_tmp_max_mb`, 512).

Swap has a limit of its own because `memory.max` does not count swapped pages. On a provisioned host swap is zram, which is memory too, so a task with unbounded swap would go on taking memory from the rest of the machine after it reached its limit. A kernel without swap accounting has no `memory.swap.max`: the write fails, one line is logged, and the other limits stay.

The directory is a sibling of the daemon's own leaf, not a child of it. cgroup v2 forbids a non-root cgroup from both holding processes and enabling controllers for its children, so a `task-<id>/` made inside the daemon's cgroup would exist and have no `memory.max` at all. In the stack the container runs with `cgroup: private`. Its root phase (`docker/istota/root-phase.sh`) delegates the container's own cgroup, moves itself and so the daemon into a `supervisor` leaf, and names the delegation root in `ISTOTA_TASK_CGROUP_ROOT`. `task_cgroup_enabled = false` turns the per-task groups off.

There is no separate probe. The kernel makes the interface files, so a write to `memory.max` that succeeds is the proof that the controller is there. After a failure the directory is removed again.

Without a delegated cgroup, `create()` returns `None` and the task runs without limits. The reason is logged once per process.

## Worker pool

`WorkerPool` runs `UserWorker` threads. These limits apply:

**Instance-level caps**: `max_foreground_workers` (default 5) and `max_background_workers` (default 3) limit total concurrent workers by queue type. Dispatch has four phases: foreground, background, the assignment lane and the module lane. The assignment lane has its own caps (`[assignments] max_workers`, default 2, and `user_max_workers`, default 1), so an assignment wake never takes a foreground or background slot.

**The module lane** runs the jobs the modules seed for themselves (`_module.*`: the feeds poll and prune, the Garmin sync and track import, the daily money run), so a user's long prompt job does not hold up their feeds. `max_module_workers` (default 3) caps it for the install. One user never has more than one worker in it, and no setting changes that, because the feeds poll and prune write to one database and must not overlap. Module jobs can run beside the same user's prompt jobs.

**Per-user limits**: `user_max_foreground_workers` (default 2) and `user_max_background_workers` (default 1) cap how many workers a single user can have. Individual users can override these in their config.

**Long-task reclassification**: A *running* foreground task whose `started_at` is older than `long_task_threshold_minutes` (default 10) stops counting against its user's interactive cap and counts against a separate long allowance instead. The task itself is untouched — it keeps running on the same worker. So a forty-minute job does not block a short question in another room. Per user the allowance is additive (`user_max_long_workers`, default 1, so the ceiling becomes 3 threads); instance-wide it is partitioned (`max_long_workers`, default 2, inside the unchanged `max_foreground_workers` ceiling). Long tasks beyond the allowance keep counting against the ordinary cap. Once the long task ends, a user over their cap has the surplus worker finish its current task and exit. A follow-up in the same conversation as the long task is still held by the channel gate.

**Channel gate**: one active foreground task per conversation. [`claim_task` enforces it](tasks.md#claiming-a-task). The Talk poller also answers a message that has to wait with "Still working on a previous request".

Workers are keyed by `(user_id, queue_type, slot)`. Each `UserWorker` is a thread that processes tasks serially, re-checking for work every `worker_idle_poll_interval` (0.5s) and exiting after `worker_idle_timeout` (10s) of cumulative idle time. Thread safety: fresh DB connections per call, `threading.Lock` on the workers dict. Talk I/O goes through the persistent asyncio runtime above rather than a loop per worker.

## Task event streaming

One persistent, typed event stream per task feeds every output surface. `process_one_task` builds an `EventWriter` (`events.py`) per brain-path task and subscribes the in-process consumers (`TalkEventSubscriber`, `LogChannelSubscriber`, `PushNotificationSubscriber`) before passing the writer to `execute_task(event_writer=…)`. The executor adapts the brain's `StreamEvent` stream into `TaskEvent`s, persisted to the `task_events` table (WAL, shared scheduler ⇄ web). When the task reaches a non-retry terminal state the scheduler emits the terminal event (`confirmation` / `result` / `cancelled` / `error` + `done`) and calls `writer.finish()`.

The event log survives a retry. The retry branch emits a `progress_text` "⏳ Attempt failed — retrying in N min…" notice, and the next attempt's `EventWriter` resumes `seq` from `db.get_max_task_event_seq` so it keeps rising across attempts and a web client that is watching follows the retry. If a crash skipped `finish()`, the web endpoints make up the terminal frame from the task row (`webui.app._synthetic_terminal_events`).

Config under `[scheduler]`: `progress_show_tool_use`, `progress_show_text`, `event_log_enabled`, `stream_text_gate_chars`, `push_notification_threshold_seconds`, `push_notification_sources`.

## Delivery routing

Where a task's result goes is resolved by `transport.routing.resolve_delivery_plan(config, task, registry)`, which turns a task into an ordered, deduplicated, channel-resolved list of destinations. Precedence: explicit `output_target` > reply-to-origin (interactive source types) > source-type default > drop. `process_one_task` builds the plan once and fans out to every push destination; `stream` destinations (REPL, web) contribute no push work because the `task_events` log is the delivery. A per-user routing table, keyed by purpose (`UserConfig.routing`, purposes `reply`/`alert`/`log`/`briefing`/`notification`), routes notifications via `notifications.delivery.send_notification(..., purpose=…)`. See [Messaging](messaging.md).

## Deferred DB operations

No database is reachable in the sandbox: the last mounts cover the framework database directory and the per-user module databases with empty, read-only filesystems. Tools and skill CLIs write JSON files to a temp directory instead, and the scheduler applies them after the task succeeds. The handlers are in `scheduler_deferred.py`, except for the email reply, which belongs to delivery.

| File | Handler | Purpose |
|---|---|---|
| `task_{id}_subtasks.json` | `_process_deferred_subtasks` | Subtask creation (admin-only, depth- and rate-capped) |
| `task_{id}_sent_emails.json` | `_process_deferred_sent_emails` | What is left of a send, which the `email` skill records in the database as it makes it: the `own_send` grant, which waits for the task to succeed, and a record that could not be written then |
| `task_{id}_mail_grants.json` | `_process_deferred_mail_grants` | Grants on a Gmail thread for the one address a fresh Gmail send named (`own_send` only). Each entry applies only when the send seam's own record of this task's send matches it and Gmail is still connected |
| `task_{id}_kv_ops.json` | `_process_deferred_kv_ops` | KV store set/delete operations |
| `task_{id}_kg_ops.json` | `_process_deferred_kg_ops` | Knowledge-graph fact add/invalidate/delete (per-op commit). An add may carry `valid_until`, `replaces` and `keep_both` |
| `task_{id}_user_alerts.json` | `_process_deferred_user_alerts` | Model-raised notices, one row per `(task, grade)`. `security` and `action_needed` are pushed; `note` is written to the panel and never delivered |
| `task_{id}_sender_flags.json` | `_process_deferred_sender_flags` | The model's flag that the mail it answered looks like an injection attempt. Only the first entry's `reason` is read; the sender and user come from the task and its `processed_emails` row, and `sender_flags.record_flag` decides whether it counts. Kept on a correspondent's turn, recorded for nobody else |
| `task_{id}_health_ops.json` | `_process_deferred_health_ops` | Health module inserts/updates replayed against the per-user `health.db` |
| `task_{id}_email_output.json` | `_deliver_deferred_email_output` | Structured email reply (preferred over JSON in the answer itself) |
| `task_{id}_garmin_import.json` | `_process_deferred_garmin_import` | Garmin Connect sync requested from inside the sandbox |
| `task_{id}_istota_events.json` | `_process_deferred_istota_events` | Upserts and cancellations on Istota's own calendar, written by the calendar skill. The user comes from the task, a UID another user owns is refused, at most `[sharing] events_per_task` entries apply, and nothing applies when the task's `calendar` scope is withheld |
| `task_{id}_confirmation_ask.json` | `consume_declared_ask` | A declared question. Read right after the run and not with the others, see [Tasks](tasks.md#deciding-that-an-answer-asks-for-approval) |

`_KNOWN_DEFERRED_SUFFIXES` is the list of recognized suffixes. `tracked_transactions` is on it but retired (`_RETIRED_DEFERRED_SUFFIXES`): such a file is logged and discarded.

Each handler is guarded, so one that raises costs only its own files. `_drain_deferred_ops` runs them in a fixed order: retired files, subtasks, sent emails, mail grants, KV, knowledge graph, health, Garmin, calendar events, sender flags, user alerts, email output.

A turn with less reach keeps fewer files. The rest are deleted unapplied:

| Turn | What is kept |
|---|---|
| A guest's, or group briefing research | nothing |
| A correspondent's | email output, user alerts, sender flags, and calendar events when `calendar` is allowed |
| One that arrived over SMS | user alerts, subtasks, calendar events |
| A scheduled job that answers mail as a correspondent (`JOB_POSTURE_KEPT_SUFFIXES`) | user alerts, sender flags, mail grants, and calendar events when `calendar` is allowed |
| A public job | subtasks |
| In an incognito room | everything except KV, knowledge graph and user alerts |

`_load_deferred_json(user_temp_dir, task_id, suffix, expected_type=...)` reads a file: it parses the JSON, checks the top-level shape (`list` or `dict`), and logs and deletes a malformed one. Each handler deletes its own file when it is done.

`_purge_deferred_files_for_retry` deletes the files of an earlier attempt when a task is claimed again after a crash, a restart or a failure. Otherwise an operation such as a knowledge-graph `invalidate` could apply twice. A confirmed task is the exception on its first run after the answer: what it wrote before it asked is still waiting to be applied, unless it asked about [an optional extra](tasks.md#deciding-that-an-answer-asks-for-approval). `_warn_unconsumed_deferred_files` scans the user temp dir after the drain phase and logs WARN for files missing the `task_` prefix or carrying an unknown suffix; the misnamed file is left on disk for inspection.

`task_{id}_health_op_failures.json` (`_KNOWN_ARTIFACT_SUFFIXES`) is never deleted. A handler writes it: the rows that a health operation lost, kept so that an operator can recover them.

Identity fields (`user_id`, `conversation_token`) always come from the task, never from the JSON, which the model wrote.

## Cleanup

Runs every `briefing_check_interval`:

- Expire wallet purchases and recovery-code fills whose approval window has passed
- Cancel confirmations older than `confirmation_timeout_minutes` (120) and tell the user
- [Recover tasks whose worker died](tasks.md#recovering-tasks-whose-worker-died)
- Log a warning for tasks pending longer than `stale_pending_warn_minutes` (30). This and the next step count from when the task could last run, [not from its creation](tasks.md#recovering-tasks-whose-worker-died)
- Fail tasks pending longer than `stale_pending_fail_hours` (2), except those scheduled for later, and tell the user unless the task was automated
- Delete completed tasks older than `task_retention_days` (7), after copying what each asked its user to approve to `messages.approval`; location map cards no answer carries, and group briefing runs past `[briefings] archive_retention_days`. A task that a [traffic finding](egress.md#the-record-of-traffic) keeps stays, and when those cannot be read no task is deleted in that pass
- Prune `task_usage` / `task_usage_models` rows older than `usage_retention_days` (180). This is longer than for tasks, so that the spending history outlives them
- Prune the [record of traffic](egress.md#the-record-of-traffic) older than `traffic_retention_days` (90), by when a row was last added to. Findings that are still open stay. Reviews go by the day they were made. Then delete the [transcripts kept for findings](egress.md#the-record-of-traffic) whose task is not kept any more
- Prune `processed_emails` rows older than `processed_email_retention_days` (90, floored at `email_retention_days + 1`), except those the stored transcript still refers to. A row on an email thread the bot is switched off in is stripped to its Message-ID instead
- Blank the bodies of signup mail and of mail to an alias past `[email] signup_body_retention_days`, delete signup aliases whose credential was never stored, and prune email sender flags past `email_sender_flag_window_days` (90)
- Prune the `message_deletions` ledger (fixed 30 days) which tells a client that reconnects what was deleted while it was away
- Prune speech-gate decisions past `[speech_gate] decision_retention_days`, and rows of the mail log queue older than 90 days, written or not
- Close open [notification](web.md#notifications) rows that announce an event and are older than 14 days, then delete closed rows past 30 days. Each is its own transaction, and the delete runs in chunks of 500, so that neither holds the write lock for long. A row that stands for an object is never closed by age, and neither is one whose source failed to load in this process, since the web process may still show it
- For accounts nobody signs in to: tell the admins, at most once a day for each account, when nobody is left to receive its notices, and tell its keepers about mail whose run was cut off in the last hour
- Delete processed emails from IMAP older than `email_retention_days` (7), via one server-side `BEFORE` search
- Trim the Talk message cache to `talk_cache_max_per_conversation` (200) per conversation
- Delete temp files older than `temp_file_retention_days` (7)
- On a local workspace with Nextcloud, remove Talk attachment folders past `[talk] attachment_retention_days`
- Sweep native-brain session transcripts by age and total size (`[brain.native.session_log]` `retention_days` and `max_total_gb`)
- Delete location pings older than `location_ping_retention_days` (365) from the `location.db` of every configured user, whether or not their location module is on, and rows past the same age from the two shared geocode caches
- Rebuild visits from pings, with `[location] reconcile_enabled`
- Delete old Claude session logs
- Prune the records of the bot's own sends, of mail that jobs sent, and of how a reply to a held draft was read (`[email] draft_reply_decision_retention_days`)
- Notify users about held outbound drafts left unanswered for 24 hours
