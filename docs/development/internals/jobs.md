---
sidebar_label: Jobs and health checks
---

# Jobs and health checks

This page covers how `CRON.md` and `HEARTBEAT.md` become work, for someone changing that code. What a user or an operator sees is in [`CRON.md`](../../reference/files/cron-md.md), [`HEARTBEAT.md`](../../reference/files/heartbeat-md.md) and the guides under Automate. Those pages carry no source paths, so a change to the code below has to be carried to them by hand. The network rule is in [Where a task may send bytes](../../architecture/egress.md), and the daemon's loop in [Scheduler](../../architecture/scheduler.md).

## From the file to the table

`cron_loader.py` parses the first TOML fence and `sync_cron_jobs_to_db` writes the `scheduled_jobs` table. The file is authoritative for the columns in `FILE_OWNED_COLUMNS`, and both write paths name exactly those. The scheduler's own columns are left alone: `last_run_at`, `consecutive_failures`, `last_error`, `auto_disabled_at`.

- The parser reports on two channels. An entry that is skipped is counted, so that a file whose entries all fail does not delete every row. An entry that is refused, for a `prompt_file` outside the owner's folder or a `room` that is no token, loses its row even then, because it would be refused on every tick.
- A `prompt_file` is read by the daemon outside any sandbox. It is opened under the owner's directory with no link followed.
- A `command` or `precheck` of the form `istota-skill <skill> [args]` is stored as a skill call, and `fj_is_disallowed_command` lets anybody write it. Everything else is for admins.
- `brain` and `provider` are dropped for non-admins at the sync and refused at dispatch when they are not listed. The first answers who may write the field, the second what may run. The file is writable by a task, and a brain decides which process holds the agent loop and which credentials it carries.
- `heartbeat.py` reads its file at each sweep and stores only `heartbeat_state`: the last check, alert, success and error, and the count of errors in a row. An alert that cannot be delivered because no channel is set up does not count as one.

A guard in `tests/test_docs_inventories.py` compares the field tables of the two reference pages with what the parsers read.

## Two kinds of off

`enabled` is what the user wrote. `auto_disabled_at` is the suspension, which the file cannot express. A job fires only with `enabled = 1` and no suspension. They are apart because the sync writes `enabled` again on every tick, so a suspension stored there would last a minute. `!cron` and the admin dashboard show `DISABLED` for the first and `SUSPENDED` for the second.

The sync lifts a suspension when a dispatch column changes: `cron_expression`, `prompt`, `command`, `skill`, `skill_args`, `precheck`. `model`, `effort` and `brain` are left out, so that the rule stays "what the job does".

## Firing

`check_scheduled_jobs` asks `next_fire_after` for the next slot after `last_run_at`, or after the row's creation, in the job's zone. Slots are found in wall-clock time and compared in UTC. A slot that is later than `cron_max_staleness_minutes` moves `last_run_at` on without a task. While a task of the job is queued or running, the slot is left as it is, so it comes due again afterwards.

A `once` job is exempt from the staleness rule until it has run. Its row and its entry go after a success, if the text that ran is still the text in the file. A task holds the text that it was made from, and an approval is compared with that and not with the row.

A failed task is tried again by `decide_retry`, with a wait of `4 ** attempt_count` minutes while `attempt_count < max_attempts - 1`. With the column's default of three, that is two retries, after 1 and 4 minutes. The count of failures of a job moves only when its task has failed for good.

A precheck is a task of its own, with `job_phase = 'precheck'`. Exit 0 queues the prompt task in the same transaction and hands it the output. It does not reset the count of failures, because the occurrence ends with the prompt task.

## Commands

A `command` job and a `shell-command` check go through `sandbox/confined_command.py`, so they get the runtime of a task's Bash call. `sandbox/shell_exec.py` turns the string into an argv with `bash -o pipefail -c`. Exit status 141 is a closed pipe. It fails the run and is not retried, since the retry would repeat a first stage that had done its work.

`url-health` runs in the daemon's network namespace, which is why it needs a grant for every host it asks.

## Writing the file back

Every change to an existing job renders the block again from the parsed jobs, so comments in it and unknown fields are lost. A `prompt` with several lines is moved into a file first, because a TOML multi-line string with a stray backslash would make the whole block unreadable. If any entry did not load, nothing is rendered. A removal cuts the entry's text out instead. If the entry cannot be told apart, for example because a prompt contains a `[[jobs]]` line, the file is not changed.

Settings > Scheduled jobs (`webui/job_routes.py`) goes through the same functions, under the lock of the file, and compares the revision that the page showed.
