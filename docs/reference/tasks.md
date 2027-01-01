# Tasks

Everything Istota does for a user is a task: an answer in a chat, a scheduled job, a briefing, a step towards a goal. This page lists the statuses a task can have, how failures are retried, and the source types that say where a task came from. The numbers are the defaults. Their settings are in [`[scheduler]`](configuration/scheduler.md).

## Statuses

| Status | Meaning | What comes next |
|---|---|---|
| `pending` | In the queue. A retry waits here for its time | `locked` when a worker takes it. `failed` if no worker takes it within 2 hours after it could start |
| `locked` | A worker has taken it and is about to start | `running` within moments |
| `running` | The model, the skill or the command is at work | One of the statuses below, or `pending` for a retry. It is stopped after 30 minutes |
| `pending_confirmation` | It asked a question and waits for the answer | Yes: `pending`, and it runs again. No, a new message in the same conversation, or 2 hours without an answer: `cancelled` |
| `completed` | Done. The answer is stored and delivered | Nothing |
| `failed` | It did not succeed, and no attempt is left or none would help | Nothing by itself. [`!retry` or `!resume`](commands.md) starts a new task with the same request |
| `cancelled` | Stopped by the user, or its question was not answered with yes | Nothing by itself. [`!retry` or `!resume`](commands.md) starts a new task with the same request |

`!retry` and `!resume` without a number take the last failed or cancelled task of the conversation, if it came from Talk, web chat, WhatsApp, email or `istota repl`. A scheduled job or a personal briefing needs its number, and then runs as it is defined now. Tasks of the other source types cannot be repeated this way.

A question that the bot asked in private about a shared room is not cancelled by a new message in that room.

In one conversation, a chat message waits while an earlier one is `locked` or `running`. It does not wait behind a question: a message that was already queued runs while the question is open, and if its own turn asks something, that question takes the place of the older one.

Tasks that are `completed`, `failed` or `cancelled` are deleted after 7 days. One behind a traffic finding [stays longer](sandbox.md#findings). The conversation itself stays.

## Retries

A failed attempt is repeated twice, 1 minute and then 4 minutes after the failure. The task is `pending` in between, and `failed` after the third attempt. A wake of an assignment has one attempt, since the next wake takes its place.

These failures are not repeated:

- the user stopped the task
- a rule refused what it tried
- it used more memory than a task may
- the model provider refused the request itself, for example for an unknown model, a wrong key or a text that is too long
- a command job whose output was cut off by its own pipeline (exit code 141)

A restart of Istota is not a failed attempt when the task was stopped in good order. The task goes back to `pending` and starts again. After a crash the attempt counts. A task that was asked for over an hour ago is then `failed` instead. For a task that asked you a question, the hour counts from your yes.

## Errors that name a status change

| Error | Status | Cause |
|---|---|---|
| `Cancelled by user` | `cancelled` | The user stopped it, or nobody may read the result any more |
| `Confirmation request timed out` | `cancelled` | No answer to its question in time |
| `Task timed out - pending too long without being processed` | `failed` | No worker was free for 2 hours, or the daemon was down. The time counts from when the task could start: its creation, your yes, the end of a wait before a retry |
| `Task too old to retry (stale lock)`, `Task too old to retry (stuck running)` | `failed` | Its worker disappeared, and the task was asked for over an hour ago |
| `Task stuck in running state - worker may have crashed` | `failed` | Its worker disappeared on the last attempt |
| `Worker died mid-task (scheduler restart); not retried` | `failed` | The daemon restarted, and the task was asked for over an hour ago, out of attempts, or from `istota repl` |

## Source types

The source type says what created the task. It also decides which queue the task is in: chat messages and other direct requests are in the foreground, jobs, briefings and (unless changed) mail are in the background, and assignments have a queue of their own.

| Source type | Created by |
|---|---|
| `talk` | A message in Nextcloud Talk |
| `web` | A message in web chat |
| `email` | A mail to the bot |
| `sms` | A text message |
| `whatsapp` | A WhatsApp message |
| `istota_file` | A line in `TASKS.md` |
| `cli` | `istota task` |
| `repl` | A line in `istota repl` |
| `scheduled` | A job in `CRON.md`, or a job that a module adds, such as fetching feeds |
| `briefing` | A personal briefing |
| `subtask` | Another task that handed on a part of its work |
| `assignment` | A wake of an [assignment](assignments.md) |
| `signup` | A mail that arrived at the address of an account the bot is signing up for |
| `group_briefing_research` | A group briefing: gathering material |
| `group_briefing_generation` | A group briefing: writing it |
| `group_briefing_delivery` | A group briefing: sending it out |
| `shared_block_research` | A briefing block that several people share, written by a model |

`[brain.source_type_overrides]` takes these names to run one kind of task on another [brain](configuration/models-and-brain.md).

## Where they are shown

| Place | What it shows |
|---|---|
| `!status` in a private chat | The user's open tasks: `...` for `pending`, and `[locked]`, `[running]` or `[confirm?]`. A task that no person sent, such as a job, a briefing, a subtask or an assignment's wake, is under "Background" with its source type |
| `istota list` | Id, status, user and the start of the prompt, with `--status`, `--user` and `--limit` |
| `istota show <id>` | One task: status, source, attempts, prompt, result, error and log |

`!status` leaves out tasks from incognito rooms. [Commands](commands.md) has `!stop`, `!confirm`, `!retry` and the others.
