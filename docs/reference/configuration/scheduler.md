---
sidebar_label: Scheduler
---

# Scheduler settings

How often the daemon looks for work, how much it runs at once, how long it keeps things, the limits of assignments and briefings, and whether findings about traffic are sent. [`config.toml`](index.md) lists every table.

## `[scheduler]`

Seconds unless the name says otherwise. A `0` switches something off, or keeps things for good, only where the row says so. In a row that says nothing about it, do not use `0`.

### Intervals

| Setting | Default | Description |
|---|---|---|
| `poll_interval` | `5` | Between passes of the main loop |
| `dispatch_interval` | `0.5` | Between looks for a waiting task inside one pass. `0`, or a value of `poll_interval` or more, looks once per pass |
| `talk_poll_interval` | `10` | Between polls of Talk |
| `talk_poll_timeout` | `30` | How long Talk holds a poll open when there is nothing new. Must be above 0 |
| `talk_poll_wait` | `2.0` | How long the first rooms that answer wait for the others. It is also the slack a poll gets over `talk_poll_timeout`. Must be above 0 |
| `talk_poll_full_sweep_interval` | `300` | Between polls of every room. In between, only a room whose latest message is new is polled. `0` polls every room each time |
| `email_poll_interval` | `60` | Between polls of the mailbox |
| `briefing_check_interval` | `60` | Between checks of briefings, scheduled jobs, assignments, sleep cycles and clean-up |
| `tasks_file_poll_interval` | `30` | Between reads of `TASKS.md`. `0` turns them off. With full Nextcloud integration, the file is read only after `tree_watch_interval` saw a change, or once an hour |
| `shared_file_check_interval` | `120` | Between checks for files shared with the bot, with the same rule. `0` turns them off |
| `tree_watch_interval` | `30` | Between checks, with full Nextcloud integration, of whether anything in the bot's files changed. `0` turns it off: `TASKS.md`, `CRON.md` and shared files are then read on their own intervals, and a change made in Nextcloud can take ten minutes to show on the VM's mount |
| `recent_files_interval` | `60` | Between updates of the [Recent list](../files/workspace.md#recent) of the Files page. With full Nextcloud integration, only folders that changed are listed. `0` turns the list off |
| `heartbeat_check_interval` | `60` | Between checks of `HEARTBEAT.md`. `0` turns them off |
| `db_health_check_interval` | `86400` | Between SQLite checks (`quick_check`) of all databases, with a `REINDEX` where one helps. `0` turns them off |
| `doctor_check_interval` | `3600` | Between runs of the `istota doctor` checks. `0` turns them off |
| `worktree_reap_interval` | `21600` | Between clean-ups of developer worktrees. `0` turns them off. See `[developer] worktree_reap_enabled` |
| `sandbox_cache_sweep_interval` | `21600` | Between clean-ups of the package caches. `0` turns them off. See `[security] sandbox_cache_sweep_enabled` |
| `avatar_import_interval` | `21600` | Between imports of Nextcloud profile pictures. `0` turns them off. A new user's picture shows after the next one. See `[web] avatar_import_from_nextcloud` |
| `skill_overlay_reindex_interval` | `21600` | Between updates of the memory search index for users' [skill overlays](../files/skill-overlays.md), one of them right after a start. `0` turns them off. Needs `[memory_search] enabled` and `auto_index_memory_files`, and a workspace |
| `credential_backup_interval` | `86400` | Between scheduled credential backups. `0` turns them off. There are no backups for a user with no backup recipient registered |
| `scheduler_stats_interval` | `60` | Between `scheduler_stats` log lines with threads, open files, memory, running tasks and workers, on the `istota.scheduler.stats` logger. `0` turns them off |
| `loop_stall_alert_seconds` | `180` | Log an error and alert the operator once when the main loop has not completed a pass for this long. `0` turns it off |

### Incoming mail

Anyone who has had mail from the bot knows a user's `bot+<user>@` address, and each mail to it can start a task. These limits bound that.

| Setting | Default | Description |
|---|---|---|
| `email_poll_batch_size` | `50` | Messages read in one poll. The rest wait for the next |
| `email_rate_limit_messages` | `60` | Tasks that mail may start for one user in the window. Mail over the limit is filed as `throttled` and left in the mailbox, with one alert per window. `email from-senders` still reads it. `0` is unlimited |
| `email_sender_rate_limit_messages` | `20` | The same for one sender to one user. `0` is unlimited |
| `email_rate_limit_window_seconds` | `3600` | That window. Throttle alerts and collapsed prompts use it too |
| `email_stranger_hourly_limit` | `10` | The first of eight limits on [an account that answers strangers](../messaging/email.md#answering-people-the-user-does-not-know). Each is for one account, and `0` switches it off. This one is the first mails from strangers that are answered in an hour, all strangers together. A sender who is not proved and whom only a pattern on the trusted list names counts as a stranger. Mail over it is filed, with one alert per window |
| `email_stranger_daily_limit` | `30` | The same in 24 hours |
| `email_stranger_thread_daily_limit` | `60` | Tasks in 24 hours for later mail on the threads that strangers opened. Mail over it is passed on to a person |
| `email_stranger_sender_daily_limit` | `10` | Tasks in 24 hours for one stranger. A first mail over it is filed, a later one passed on |
| `email_trusted_sender_daily_limit` | `60` | The same for an address on the trusted list, when the mail server proved it. Passed on |
| `email_stranger_thread_answers` | `6` | Answers on one thread before a person has to step in. Mail after that is passed on |
| `email_trusted_thread_answers` | `20` | The same for a trusted sender that the mail server proved |
| `email_stranger_classifier_daily_limit` | `200` | First mails that the small model reads in 24 hours. Those after that are passed on |
| `email_passed_on_hourly_limit` | `10` | Notes in an hour about mail that was passed on, for one [account nobody reads](../messaging/email.md#what-its-people-get). After that, one note says that there is more. `0` is no limit |
| `email_confirmation_prompts_per_window` | `3` | Questions about one unknown sender in the window before they become one notice. The mail stays held and can still be approved with `!confirm <task-id>`. A sender held by flags gets one. `0` never collapses them |
| `email_sender_flag_hold_threshold` | `3` | Flags after which a sender's mail is held for the user's approval before a model sees it. A flag records a mail that looked like an injection attempt, and only mail that passed aligned DMARC earns one. `0` or less holds nothing; flags are still recorded |
| `email_sender_flag_window_days` | `90` | Days a flag counts. `0` or less counts it for good |
| `email_task_queue` | `"background"` | Worker queue for mail. With `foreground`, a flood of mail competes with live chat |
| `email_max_body_chars` | `32000` | Characters of the body that go into the prompt. The rest is cut with a marker, and the whole mail stays in the mailbox |
| `email_max_attachment_bytes` | `26214400` | Attachment bytes saved per message (25 MiB). An attachment that does not fit is skipped whole, and the prompt names it. The message itself is still downloaded in full. `0` is unlimited |
| `email_max_attachment_bytes_per_poll` | `104857600` | The same for one poll (100 MiB). `0` is unlimited |
| `email_max_attachments` | `20` | Attachments saved per message. The rest stay in the mailbox, and the prompt says how many. `0` is unlimited |

### Progress and events

| Setting | Default | Description |
|---|---|---|
| `progress_updates` | `true` | Show the progress of a task in Talk |
| `progress_show_tool_use` | `true` | Send `tool_start` and `tool_end` events |
| `progress_show_text` | `false` | Send `progress_text` events, the text between tool calls |
| `event_log_enabled` | `true` | Store events in the `task_events` table, which Talk, web chat, the log channel and push read |
| `stream_text_gate_chars` | `280` | In web chat and the terminal, text before a tool call is shown live only once it is this long. Shorter text is folded into the activity display. The final answer is never shortened. `0` shows all of it. The web app is built for the default |
| `log_channel_show_skills` | `true` | Name the selected skills in log channel messages |
| `push_notification_threshold_seconds` | `30` | Shortest task that sends an ntfy message when it is done |
| `push_notification_sources` | `[]` | Kinds of task that send one. Empty sends none. Jobs with [`target = "ntfy"`](../files/cron-md.md#rooms-and-delivery) and heartbeat alerts are sent either way |

### Workers

| Setting | Default | Description |
|---|---|---|
| `max_foreground_workers` | `5` | Interactive tasks at once |
| `max_background_workers` | `3` | Background tasks at once |
| `max_module_workers` | `3` | Module jobs at once, such as the feeds poll and the Garmin sync. One user never has more than one |
| `user_max_foreground_workers` | `2` | Interactive tasks at once for one user |
| `user_max_background_workers` | `1` | Background tasks at once for one user |
| `long_task_threshold_minutes` | `10` | An interactive task older than this stops counting against its user's limit. `0` turns this off |
| `user_max_long_workers` | `1` | How many such tasks may be left out of the count for one user. It adds to that user's limit |
| `max_long_workers` | `2` | The same for the whole install. `max_foreground_workers` stays the hard limit |
| `worker_idle_timeout` | `10` | How long an idle worker waits for another task before it exits |
| `worker_idle_poll_interval` | `0.5` | How often it looks in that time. `0`, or a value of `worker_idle_timeout` or more, looks once at the end |
| `main_loop_read_timeout_ms` | `2000` | Milliseconds the main loop waits for a locked database before it skips the pass. `0` waits SQLite's 30 seconds |

### Timeouts and failures

| Setting | Default | Description |
|---|---|---|
| `task_timeout_minutes` | `30` | Longest a task may run |
| `confirmation_timeout_minutes` | `120` | An unanswered confirmation is cancelled after this. `0` cancels each one at the next check |
| `confirmation_classifier` | `true` | When the end of an answer asks about an action, such as sending or deleting, or offers to do something, and the built-in rule does not see a request for approval, ask a model whether it is one, so that the task waits. It sees the last 1,500 characters. Off, or when the call fails, the answer is delivered as usual. Scheduled jobs, briefings and subtasks use the built-in rule alone |
| `confirmation_model` | `"classifier"` | Alias or model for that call |
| `confirmation_timeout_seconds` | `20.0` | Seconds it may take |
| `stale_pending_warn_minutes` | `30` | Log a warning for a task that has waited this long since it could last run |
| `stale_pending_fail_hours` | `2` | Fail a task that has waited this long since it could last run. A yes to a confirmation, a retry or a restart starts the wait again. `0` fails waiting tasks at the next check |
| `max_retry_age_minutes` | `60` | A stuck task is failed, and not run again, when you asked for it longer ago than this. A yes to its confirmation counts as asking again |
| `worker_heartbeat_seconds` | `60` | How often a running worker reports that it is alive. `0` turns this off |
| `worker_stuck_minutes` | `10` | Take a task back from a worker that has been silent this long. Lower recovers faster from a crash, and may run a task twice when a worker is only slow |
| `scheduled_job_max_consecutive_failures` | `5` | Suspend a scheduled job after this many failures in a row. `0` never does |
| `cron_max_staleness_minutes` | `60` | After an outage, skip runs of jobs and briefings missed by more than this. `0` runs them all |

### Retention

| Setting | Default | Description |
|---|---|---|
| `task_retention_days` | `7` | Finished tasks, with their logs, except those that [a finding keeps](../sandbox.md#findings). `0` does not keep them: it deletes every other finished task at the next clean-up |
| `usage_retention_days` | `180` | Token and cost records. `0` keeps them |
| `traffic_retention_days` | `90` | [The record of where tasks sent something](../sandbox.md#the-record-of-traffic), findings about it that an admin has closed, and reviews of it. Open findings stay. Also the tasks that an open finding or a problem lists, with their transcripts, counted from when each ended. `0` keeps all |
| `email_retention_days` | `7` | Mail in the bot's mailbox, which is deleted after this. `0` keeps it |
| `processed_email_retention_days` | `90` | The list of mail already handled. Never less than `email_retention_days` plus one, and kept for good when that is 0. A row that a stored conversation refers to is kept, and of an email thread the bot is switched off in, the Message-ID. `0` keeps all |
| `temp_file_retention_days` | `7` | Tasks' temporary files. `0` keeps them |
| `location_ping_retention_days` | `365` | Location points, also those of users who have turned the location module off, and the addresses looked up for stops and calendar events. Visits and saved places stay. `0` keeps all |
| `talk_cache_max_per_conversation` | `200` | Talk messages cached per room. A count, not days. `0` empties the cache |

### Subtasks

Only an admin's task can create subtasks.

| Setting | Default | Description |
|---|---|---|
| `max_subtasks_per_task` | `10` | Subtasks one task may create. `0` allows none |
| `max_subtask_depth` | `3` | How deep subtasks of subtasks may go. `0` allows no subtasks. A value above 100 counts as 100 |
| `max_subtask_prompt_chars` | `8000` | Longest prompt. A subtask with a longer one is skipped. `0` is unlimited |

### Database backup

[Backups](../backups.md) describes what a backup holds.

| Setting | Default | Description |
|---|---|---|
| `db_backup_enabled` | `true` | Copy the databases to dated directories |
| `db_backup_interval` | `86400` | Seconds between copies. `0` turns them off |
| `db_backup_dir` | `""` | Where they go. Empty means `{workspace_path}/Backups/db/snapshots`. A destination at or under `workspace_mount_path`, by whatever path or symbolic link, is skipped while the mount is not mounted. Any other destination is used without a check |
| `db_backup_retention` | `7` | Dated directories kept. An older one that holds the newest good copy of a database is kept as well. `0` keeps all |

### Host memory

| Setting | Default | Description |
|---|---|---|
| `host_pressure_enabled` | `true` | Measure the machine's memory. `false` turns off everything in this table |
| `host_pressure_breadcrumb_interval_seconds` | `300` | Between `host_pressure` log lines, written under pressure or not. `0` turns them off |
| `host_pressure_sample_interval_seconds` | `30` | Between the measurements that the limits below use. `0` turns them off |
| `min_available_memory_mb` | `768` | With less available memory than this, no new task starts. Waiting tasks stay in the queue, and running ones are not touched. `0` turns this limit off |
| `host_pressure_psi_threshold` | `40.0` | The same when `memory some avg10` is above this. `0` turns this limit off |
| `host_pressure_alert_cooldown_seconds` | `900` | Shortest time between two memory snapshots, two admin notices, and two `dispatch_admission_closed` log lines for one stretch |
| `host_pressure_shmem_unaccounted_alert_mb` | `1024` | Take a snapshot when more shared memory than this belongs to no file system. It never holds back tasks. `0` turns it off |
| `host_pressure_docker_socket` | `"/var/run/docker.sock"` | Used during a snapshot to ask Docker for a container's process id. Empty turns that off |

Without a usable measurement, tasks start as usual. [Host memory breadcrumb](../../development/internals/scheduler.md#host-memory-breadcrumb) explains the log line's fields.

### Per-task cgroups

| Setting | Default | Description |
|---|---|---|
| `task_cgroup_enabled` | `true` | Give each task a cgroup of its own, so that a build that runs out of memory is killed alone |
| `task_memory_max_mb` | `2048` | Memory of one task. `0` is unlimited |
| `task_swap_max_mb` | `512` | Swap of one task, on top of its memory. A task that needs more than the two together is killed. `0` is unlimited |
| `task_pids_max` | `512` | Processes of one task. `0` is unlimited |
| `task_cpu_max_percent` | `200` | CPU of one task, in percent of one core. `0` is unlimited |

They need a cgroup delegated to the daemon. The stack does that at start (`ISTOTA_TASK_CGROUP_ROOT`); a systemd unit needs `Delegate=` and `DelegateSubgroup=supervisor`. Without it none of these limits applies, and the daemon says so once in its log. On a kernel without swap accounting the swap limit alone is missing, and the log says that too.

One more limit is set by the sandbox and needs no cgroup:

| Setting | Default | Description |
|---|---|---|
| `task_tmp_max_mb` | `512` | Size of a task's own `/tmp`, which is memory. What is in it counts towards the task's memory as well. `0` sets no size. Needs a bubblewrap that accepts `--size`; without one there is no size and the log says so |

## `[assignments]`

Goals an admin gives the bot to work on over several days. See [assignments](../assignments.md).

| Setting | Default | Description |
|---|---|---|
| `max_workers` | `2` | Wakes running at once in the whole install |
| `user_max_workers` | `1` | Wakes running at once for one user |
| `max_active_per_user` | `3` | Assignments one user may have past the draft stage and not closed |
| `max_cost_usd_per_assignment` | `50.0` | Highest cost budget a charter may set |
| `max_wakes_per_assignment` | `500` | Highest wake budget a charter may set |
| `min_wake_interval_minutes` | `15` | Shortest time between two wakes of one assignment |
| `stall_wakes` | `3` | Wakes in a row without progress before it is paused |
| `failure_wakes` | `3` | Failed wakes in a row before it is paused |
| `budget_low_fraction` | `0.75` | Share of the budget spent at which a notice is sent |
| `scratchpad_prompt_chars` | `24000` | Characters of the scratchpad in a wake's prompt |
| `history_prompt_chars` | `12000` | Characters of earlier wakes' summaries in it |

## `[traffic]`

Findings about [where tasks sent something](../sandbox.md#the-record-of-traffic). How long the record is kept is `traffic_retention_days`, under [Retention](#retention).

| Setting | Default | Description |
|---|---|---|
| `notify` | `true` | Notify the admins of a new finding, and of a problem that happened again. With `false` the findings are only on the page |
| `review` | `false` | Every few days, one model call [reviews the record](../sandbox.md#the-scheduled-review) for patterns the fixed rules miss. It can comment on findings and add new ones, and cannot close or change one. It costs tokens, and it sends sites, mail addresses and what users asked for to the model |
| `review_every_days` | `7` | Days between two reviews, `1` at least. One looks back 30 days at most. A failed one is tried again after a day |
| `review_model` | `"general"` | Model or alias for it, on the configured brain |

## `[briefings]`

| Setting | Default | Description |
|---|---|---|
| `archive_retention_days` | `90` | Days a past briefing is kept. `0` keeps all |
| `default_lookback_hours` | `12` | How far back an `email` or `rss` source looks when it does not say |
| `max_source_chars` | `5000` | Characters taken from one source. A `todos` source drops whole items from the end and says how many |
| `max_browse_chars` | `20000` | The same for a `browse` source. Its own `max_chars` wins over this |
| `newsletter_max_links_per_source` | `20` | Links kept per newsletter. A link over the limit keeps its text and loses its address. `0` is unlimited |
| `shared_block_timezone` | `"UTC"` | Time zone of the shared blocks' schedules. An unknown name is read as UTC |

## `[[briefings.shared_blocks]]`

Blocks generated once for the whole install and read by any briefing through a `shared_block` source. Each entry is copied into the database when the daemon starts, if no block of that name is stored yet. After that the stored one runs, and it is changed in the web app or with `istota briefings shared`. With no entry in the file, the shipped blocks are used, `world-headlines` and `markets-summary`. `[briefings] shared_blocks = []` means none.

| Setting | Default | Description |
|---|---|---|
| `name` | required | Name of the block, which a `shared_block` source refers to |
| `cron` | required | Schedule, in `shared_block_timezone`. An entry with no name, no schedule or an invalid one is left out with a warning |
| `title` | `""` | Heading of the section |
| `directive` | unset | What the model is asked to write. Required with `agent` |
| `render_mode` | `"synthesis"` | `synthesis`: one model call over the gathered text. `structured`: the gathered text as it is. `agent`: a sandboxed task that researches by itself, with no sources and no `trusted` |
| `enabled` | `true` | `false` stops generating it |
| `trusted` | `false` | Show the content to readers' briefings without the marks for untrusted text. It takes effect only while every source that was read holds figures only, as `markets` does without headlines. Text from websites and mail stays marked |
| `sources` | `[]` | A list of tables with `kind` (`browse`, `markets` or `email`) and `config`. Other kinds are dropped with a warning |

The table was once the top-level `[[briefing_shared_blocks]]`, which still loads with a warning. [How to publish shared briefing content](../../how-to/operate/publish-shared-briefing-content.md) has examples.

## `[[default_briefings]]`

Deprecated. Entries with the old personal shape (`name`, `cron`, `output`, `blocks`) are read once, to keep the briefings that existing accounts had. New accounts get none, and what is stored wins afterwards. `istota briefings migrate` imports them as group briefings, disabled until they are reviewed: [how to migrate group briefings](../../how-to/install/migrate-group-briefings.md).

## Used by

- [How to manage the stack](../../how-to/operate/manage-the-stack.md)
- [Briefings](../briefings.md), [scheduled jobs](../files/cron-md.md) and [assignments](../assignments.md)
