---
sidebar_label: CRON.md
---

# `CRON.md`

A user's scheduled jobs, in their folder at `Users/<user>/<bot>/config/CRON.md`. The jobs are in the file's first `toml` block, one `[[jobs]]` table for each. The block is [TOML 1.1](https://toml.io/en/v1.1.0). Settings > Scheduled jobs reads and writes the same file, and so does the bot. A commented example is in `examples/CRON.md` in the same folder.

````markdown
# Scheduled jobs

```toml
[[jobs]]
name = "daily-check"
cron = "0 9 * * *"
prompt = "Look at my calendar for today and tell me what is coming up"
target = "email"

[[jobs]]
name = "market-watch"
cron = "20 13 * * 1-5"
timezone = "America/New_York"
prompt = "Summarise the market so far today"
target = "web:web-alice-3f21c4d90ab7"
room = "web-alice-3f21c4d90ab7"
```
````

## When it is read

Istota reads the file about every minute, or when it sees that the file changed if the workspace is a mounted Nextcloud, and at least once an hour then.

| What it finds | What happens |
|---|---|
| Jobs that load | They replace what was known before. A job that is no longer in the file is deleted, and its approvals with it |
| An empty `toml` block | The user has no jobs. All are deleted |
| No file, no `toml` block, or a block with only comments | Counts as not filled in. If the user has jobs, they are written into the file |
| A block that is not valid TOML, or is never closed | Nothing changes. The jobs known before keep running |
| Some entries that do not load beside others that do | The others are taken over. The job of an entry that does not load is kept as it was, with its approvals, and does not run until the entry is corrected |
| A `prompt_file` that cannot be read just now | The job is kept as it was |
| Only entries that do not load | The same. If no name can be read in any of them, nothing changes and the jobs known before keep running |
| An entry whose name cannot be read, beside others | It may be any job that the file no longer names, so those jobs are kept and do not run until it is corrected |
| A `prompt_file` or a `room` that is not allowed, or a `command` from somebody who may not set it | The job is deleted, and its approvals with it |

Errors are shown on Settings > Scheduled jobs, by the editor under Files > Configuration, which does not save a file with an error, by `istota apply`, and by `istota-skill schedules check`, which the bot runs after an edit. A row under the bell tells the owner of the file once about each mistake, five at most at a time.

## Fields

A field that is not in this table is ignored without an error. "Reported" means that the error appears in the places above. "Logged" means that it is only in the daemon's log.

| Field | Type | Default | Values | An invalid value |
|---|---|---|---|---|
| `name` | string | Required | Any text that is unique in the file. Names that begin with `_module.` are reserved | Missing: the entry does not load, reported. Used twice: only the first entry runs, reported. Reserved: the entry never runs, reported |
| `cron` | string | Required | Five fields: minute, hour, day of the month, month, day of the week. Sunday is 0 or 7. With both a day of the month and a day of the week, either is enough | The entry does not load, reported. A schedule that can never come, such as `0 0 31 2 *`, loads and never runs, logged |
| `timezone` | string | The user's own time zone | `"user"`, `"UTC"`, or a zone name such as `"Europe/Warsaw"`, with upper and lower case as written there. [More](#time-zone) | The entry does not load, reported. It never falls back to another zone |
| `prompt` | string | | What the bot is to do | An entry needs exactly one of `prompt`, `prompt_file` and `command`. Otherwise it does not load, reported |
| `prompt_file` | string | | A text file with the prompt, written from the top of the workspace: `/Users/<user>/…`, in the job owner's folder | A path elsewhere, with `..`, through a link, or to something that is not a file: the job is deleted, reported. A file that cannot be read: the job stays as it was, reported |
| `command` | string | | A shell command, run without the bot. [Who may set it](#who-may-set-what), [how it runs](#command-jobs) | From somebody who may not set it: the job does not run, reported |
| `precheck` | string | None | A command that decides whether the prompt runs. [More](#prechecks) | Beside `command`: the entry does not load, reported. From somebody who may not set it: the job does not run, reported |
| `enabled` | true or false | `true` | `false` keeps the job in the file and does not run it | The default is used, reported |
| `once` | true or false | `false` | `true` removes the job from the file after a run that worked. [More](#one-time-jobs) | The default is used, reported |
| `target` | string | None: the result is posted nowhere | [Rooms and delivery](#rooms-and-delivery) | An unknown destination is left out at delivery, logged. A room the user is not in: the job does not run, reported |
| `room` | string | None | The token of the room the job runs in. **Without one, the job has only the [stored credentials](../credentials.md#assignments-and-jobs-without-a-room) approved on its page** while the credential broker is on, which is the default. With one, each credential's own access counts | A room the user is not in, or something that is not a room token: the job is deleted, reported |
| `silent_unless_action` | true or false | `false` | [What it does](#quiet-jobs) | The default is used, reported |
| `skip_log_channel` | true or false | `false` | `true` keeps the job's runs out of the user's [log destination](../delivery-routing.md#purposes) | The default is used, reported |
| `reach` | string | None: `limited`, or `full` where the operator's setting is `full` | `"limited"`, `"public"`, `"full"`. [More](#network-access) | `limited`, reported |
| `egress` | list of strings | Empty | Hosts, `host:port`, `skill:<name>` and `credential:<name>` that the job asks for, 17 at most | A bad entry asks for nothing, reported. Entries after the 17th are ignored, reported |
| `send_mail` | string | `"held"` | `"held"`, `"policy"`. [More](#mail) | `held`, reported |
| `mail_posture` | string | Decided by the job | `"correspondent"`, `"owner"`. [More](#mail) | The default is used, reported. `"correspondent"` without a `precheck` is ignored, reported |
| `model` | string | The usual model for scheduled work | A [model or alias](../models.md) | From somebody who is not an admin, a name that is not known or not enabled stays in the file, and the usual model runs, reported. From an admin it is used as written, logged |
| `effort` | string | The model's own | `low`, `medium`, `high`, `xhigh`, `max` | Another word is passed on as it is, logged |
| `brain` | string | The configured brain | `claude_code` or `native`, if it is in [`room_selectable`](../configuration/models-and-brain.md#brain) | The configured brain runs, logged |
| `provider` | string | The native brain's default provider | One of the [listed providers](../configuration/models-and-brain.md) | The default provider runs, logged |
| `publish_shared_kv` | string | None | Where to put the result for everybody's briefings: a name, or `<namespace>/<key>`. [More](#publishing-a-result) | The run counts as failed |
| `publish_shared_kv_trusted` | true or false | `false` | `true` lets briefings use the published text without marking it as untrusted | The default is used, reported |

`true` and `false` are written without quotes. `"false"` and `0` are not valid values, so `enabled = "false"` leaves the job on. A string field with a number or a list in it is treated as empty, reported.

## Who may set what

On an install with one user and an empty admins file, that user counts as an admin.

| Field | Who |
|---|---|
| `command`, `precheck` | Admins. Everybody may set a plain `istota-skill <skill> [arguments]` call without shell characters. `*` and `?` are allowed in such a precheck and are passed on as written |
| `brain`, `provider` | Admins. From anybody else the field is ignored and the job runs, logged |
| `publish_shared_kv`, `publish_shared_kv_trusted` | Admins named in the admins file. With an empty file, nobody |
| `model` | Everybody, among the models that the operator has [enabled](../configuration/models-and-brain.md#models). Admins may name any |

## Time zone

Without `timezone`, with an empty one or with `"user"`, a job follows the user's own time zone, also when that changes because the user travels. With a zone name, it stays with that zone and its daylight saving time. `"UTC"` has no daylight saving time. Abbreviations such as `PST` are not zone names.

| At a change of the clock | What runs |
|---|---|
| The hour that is skipped in spring | A run in it happens once, when the clock jumps. A job at 02:30 runs at 03:00 that day |
| The hour that comes twice in autumn | A job with `*` as its hour runs in both. Any other runs in the first only |

A change to `cron` or `timezone` counts from the moment it is read. A time that has already passed by then is not caught up, except for a [one-time job](#one-time-jobs).

Briefings, shared blocks and the nightly memory run follow the same rules.

## Missed and overlapping runs

- A run more than an hour late is skipped, and the job goes on with its next time. The operator sets this with [`cron_max_staleness_minutes`](../configuration/scheduler.md), and on a Mac install it is 12 hours. With `0`, a late run always happens. Of several missed runs of a job, only one happens.
- A `once` job that has never run is not skipped, however late it is.
- While a run of the job is queued or working, no second one starts. A time that comes meanwhile is made up for once when the run has ended, if it is not too late by then.
- A new job starts with its first time after Istota has read it. A time earlier that day is not made up for, except for a [one-time job](#one-time-jobs).

## Runs that fail

| Setting or event | Effect |
|---|---|
| A failed run | Tried again after 1 minute and again after 4, then given up. Each attempt starts from the beginning |
| Not tried again | A run that was stopped, ran out of memory, was refused by the model's rules, met a lasting error of the model's provider, or a command that ended with status 141 |
| Time limit | [`task_timeout_minutes`](../configuration/scheduler.md), 30 by default |
| Given up | One row under the bell with Run now. Nothing is posted in the job's room |
| Five given up in a row | The job is suspended. The operator sets the number with [`scheduled_job_max_consecutive_failures`](../configuration/scheduler.md), and `0` never suspends |
| A run that worked | Sets the count back to zero |

A suspension is not in the file: `enabled` stays `true`, and writing it again changes nothing. These end it:

- a run that works, such as one started with Run now
- Enable on the job's page, or `!cron enable <name>`
- a change in the file to `cron`, `prompt`, the text of a `prompt_file`, `command` or `precheck`

A change to `timezone`, `target`, `room`, `model`, `effort`, `brain` or a true-or-false field does not end it.

## One-time jobs

A `once` job runs once at its next time. After a run that worked it is deleted, from the file too. It stays when its text was changed during the run or when `once` was turned off. It also stays in a file that Istota cannot change safely, and then does not run again.

For a fixed date, such as `30 14 17 2 *`, there are more rules, because its next time is a year later:

- If the time passed within the hour before Istota read the entry, the job runs at once. Where the operator set [`cron_max_staleness_minutes`](../configuration/scheduler.md) to less than an hour, that limit counts.
- If it passed longer ago, the job waits for the next year. The owner is told under the bell, and `istota-skill schedules check` gives a warning. The same goes for a date that is really about a year ahead.
- After a run that was given up, stopped or refused, the job is suspended. Run now, or a new `cron`, `timezone` or text, starts it again.

A `once` job without a fixed date comes due again at its next time after a run that was given up.

A `once` job that waits for an approval of its `egress` or `reach` does not run until it has it, however late that is. It cannot be started by hand either.

## Command jobs

- The command runs under `bash -o pipefail -c`, so a pipeline fails when any part of it does. `grep` that finds nothing ends with status 1, and so does `diff` with a difference. Add `|| true` where that is no failure.
- A pipeline that ends in `head` or `grep -q` can end with status 141, because the reader stopped early. The run counts as failed and is not tried again.
- It runs in the [sandbox](../sandbox.md), like a command of the bot. It sees the user's folder and the user's temporary folder, which is its working directory. It does not see the files of the host, other users' folders or the databases, and has no credential in its environment. `/` is the sandbox's own, so `df -h /` says nothing about the host.
- Skills are called with `istota-skill`, which works outside the sandbox with its credentials.
- Its hosts are those of the job: see [Network access](#network-access).
- `ISTOTA_USER_TZ` has the user's time zone as a zone name. It is missing when the user has set none, or one that the server does not know. `TZ` is not set. Use it for a day in local time: `TZ="$ISTOTA_USER_TZ" date +%F` in the shell, `ZoneInfo(os.environ["ISTOTA_USER_TZ"])` in Python. A script should stop with an error when it is missing.
- Status 0 is success, unless the output is a JSON object with `"status": "error"`. The output is the result, and is delivered like a prompt job's.

A job for the host itself, such as a backup of the machine, belongs in the host's own cron or a systemd timer.

## Prechecks

The precheck runs first, at each time of the job, and its status decides:

| Status | What happens |
|---|---|
| 0 | The prompt runs. What the precheck printed is added after it, marked as untrusted, up to 64 KiB |
| 1 | Nothing new. Nothing is posted, no model runs, and the count of failures goes back to zero |
| Any other | A failed run |

An `istota-skill` call that ends with status 1 and printed an error is a failed run too.

It runs in the job's sandbox with the job's access. Its own output is posted nowhere, and changes that it leaves for Istota to make after the run are dropped. A precheck that ends with 0 does not set the count of failures back. The prompt after it does, when it works. Run now runs the precheck first.

`istota-skill email watch --account <name>` is the precheck for mail in a connected account. See [Watching an account](../messaging/email.md#watching-an-account).

## Rooms and delivery

`room` is the conversation that the job runs in. `target` is where the result goes. A job may name only rooms that its owner is in, and its owner's own log and alert rooms. If the owner leaves the room, one of those two included, its runs are skipped from then on, and at the next full read of the file the job is deleted.

| `target` | The result goes to |
|---|---|
| Not set, or `none` | Nowhere. It is in the job's task only. A [quiet job](#quiet-jobs) that sets none is the exception |
| `web:<token>` | That room in web chat |
| `talk:<talk token>` | That conversation in Talk |
| `web:<token>,talk:<talk token>` | A web room that is also open in Talk, both sides |
| `room:<token>` | That room, wherever it is open at the time |
| `web` | The user's [default room](../delivery-routing.md#the-default-room), and not the job's `room` |
| `talk` | The Talk side of `room`. Without a `room`, or with one that is only in web chat, it arrives nowhere |
| `email` | The first address in the user's profile. [More](#by-mail) |
| `ntfy`, `sms`, `whatsapp` | The user's own topic or phone. `sms` and `whatsapp` are left out where the channel is off, and no job posts in a WhatsApp group |
| `both`, `all` | `talk` and `email`; `talk`, `email` and `ntfy` |

Several are separated with commas. The bot can list a user's rooms with their tokens and a ready `target` (`istota-skill rooms list`). A room made in web chat has a token that starts with `web-`.

`room` is always the room's own token, never its Talk token. When `target` names the same room, the result shows as an answer in it. When it names another, it shows as a separate note there. A job does not post into a shared room other than its own `room`.

In a shared room the bot knows of a job only the answer the room was given. One that went elsewhere, or that a quiet job kept back, does not come up there. In a room of your own the bot can refer to the job's last results when you ask.

### By mail

With `email` in `target`, the answer is mailed as it is, and so is what a command printed. The prompt does not have to ask for a mail. The subject is the beginning of the prompt, or the job's name for a command.

- When the job has already mailed the user from the bot's own address, its answer is not mailed as well. Mail to somebody else does not count, and neither does one with the user in Bcc or one sent through an account that the user connected.
- A run that failed mails nothing, and neither does one that has nothing to say, such as a command that printed nothing.
- When the user has no address in their profile, or email is off, the mail is left out if `target` has another place too. The job's task log says so.
- When `email` is the only place and the mail cannot be sent, the run counts as failed and the answer is under the bell.

### Quiet jobs

With `silent_unless_action = true`:

| The answer | What is posted |
|---|---|
| Starts a line with `ACTION:` | The answer without the marker |
| Contains `NO_ACTION:` | Nothing |
| Has neither | The answer as it is |

The prompt has to tell the bot about the markers. What is posted goes to every place that `target` names, and never with the marker.

- Without a `target`, it goes to the Talk side of `room`. With `target = "none"`, or without a `target` in a room that is not in Talk, it goes nowhere, and the job's task log says so.
- When Talk is one of the places and ntfy is not, an answer that ends on a question such as "Should I proceed?" waits for a yes or no, as it does for any job that posts in Talk. The job does not run again until the question is answered or expires.

## Network access

`reach` says how the job runs. `egress` lists what it needs beyond that. Both ask and give nothing by themselves.

| `reach` | Private data | WebFetch | Shell commands |
|---|---|---|---|
| `limited` | The user's files, memory and skills. A skill that reaches out itself, such as `browse`, only with approval | The approved hosts | The services that the operator set up, and the approved hosts and `host:port` entries |
| `public` | None: no files, memory, credentials or notes of the room | Any public host | The Python package index and the services that the operator set up, and no approved host |
| `full` | Everything, with the user's browser profile and every skill | Any public host | As under `limited`, with the package registries, the hosts that the user's skills use, and the sites that an admin [allowed for everyone](../sandbox.md#allowed-and-blocked-sites) |

A site that an admin [blocked](../sandbox.md#allowed-and-blocked-sites) stays closed to every job, also when its owner approved it.

How far a job gets without approval is the operator's setting [`scheduled_job_max_unapproved`](../configuration/security.md):

| Setting | Without approval | Needs the owner's approval |
|---|---|---|
| `limited` | `limited` | `public` and `full` |
| `public`, the default | `limited`, and `public` for a job that asks for it | `full` |
| `full` | Everything. A job without `reach` runs as `full` | Nothing |

**Under `full`, any task that can write `CRON.md` can make a job with full access**, a limited task included. That job has the browser profile, every skill and every public host, and its mail follows the user's setting. `istota doctor` warns.

A job with `reach = "limited"` is limited under every setting. A job that waits for approval runs as `limited` until it has it, unless it is a `once` job.

| `egress` entry | Asks for |
|---|---|
| `"news.example.com"` | That host at port 443, and not `www.news.example.com`. No address with `https://`, a path or `*` |
| `"192.168.1.10:8080"` | One service in the operator's network, for shell commands. Only where the operator allows it with an `egress` grant in [`[private_hosts]`](../configuration/core.md#private_hosts) or in `extra_hosts`, or for a credential that an admin added. Over plain HTTP it needs a credential bound to it with HTTP allowed |
| `"skill:browse"` | A skill that reaches out itself. The others, such as `feeds` or `calendar`, need no approval, and to name one is an error |
| `"credential:portal"` | One of the user's [stored credentials](../credentials.md#assignments-and-jobs-without-a-room), by name and never by value. Only for a job without a `room`; on another job it is an error. The credential's site needs an entry of its own |

A limited job cannot add a feed or a bookmark, change what a briefing or a shared block reads, or send to another ntfy topic. [What each task may reach](../sandbox.md#what-each-task-may-reach) has the whole list, and the [proxy's refusals](../sandbox.md#what-the-proxy-checks) are with the sandbox.

### What ends an approval

| Approval | Ends when |
|---|---|
| A host, a `host:port` or a skill | It is removed on the job's page, or taken out of `egress` in the file, or the job is deleted or gets another name |
| Public access, full access | `reach` in the file asks for less, or is taken out |
| A stored credential | As for public access below, or its entry is taken out of `egress`, the credential is deleted, or the job gets a `room`, public access or mail from other people to answer |
| Public access, full access, mail | It is removed, the job is deleted or gets another name, or the job's text changes: `prompt`, the text of a `prompt_file`, `command`, `precheck`, `send_mail`, `mail_posture`, `publish_shared_kv` or `publish_shared_kv_trusted` |

A change to the schedule, the model or the delivery ends none, and neither does switching the job off. A change to `reach` or `egress` in the file can only take access away. It counts from the next time the file is read. A run that waits then gets the narrower access, and one that is under way keeps what it started with. To write the old value back asks again. To remove a job from the file and add it again later is to start without approvals.

## Mail

A limited job's mail to anybody but its owner waits as a draft. With `send_mail = "policy"` the job asks to follow the owner's Sending mail setting instead, and does so once that is approved. A job on public or full access follows that setting anyway. A limited job cannot write to the bot's own address.

Under "Ask me, except for people I trust and threads I'm part of", the job's first reply on a thread still waits. See [People cleared for a thread](../messaging/email.md#people-cleared-for-a-thread).

`mail_posture` decides what a job has while it reads mail that somebody else wrote:

| Value | The job has |
|---|---|
| `"correspondent"` | The message that the precheck found and little else: no files, memory or notes of the room, and no Google Workspace skill |
| `"owner"` | What the job has otherwise |
| Not set | As `correspondent` when the precheck is `email watch` on an account other than the bot's, and `send_mail` is `"policy"`. Otherwise as `owner` |

## Publishing a result

With `publish_shared_kv`, a run that worked puts its result where the [shared block](../briefings.md) of any user's briefing can read it. A name alone goes to the namespace `briefing_shared_blocks`. From a [quiet job](#quiet-jobs), that is the answer without the marker. Nothing is published, and the last result stays, when a quiet job answers `NO_ACTION:`, when the result is empty and when a command printed nothing. When the result cannot be published, the run counts as failed. Only an admin's job can publish. No approval is asked, also for a limited job, although its answer can contain what it read in the admin's files and memory.

## Brain, provider and model

A job with a `brain` that the operator allows runs on that brain only. If it is not available, the run fails, and no other brain takes over. A `brain` that is not allowed is left out, and the job runs on the configured one. An admin can name the provider in the model too, as in `model = "local/qwen3-32b"`. See [What decides the model](../models.md#what-decides-the-model).

## When Istota writes the file

`!cron enable` and `!cron disable`, the job's page and a finished `once` job change the file.

- Only the first `toml` block is written. Text around it and other blocks stay.
- A change to a job writes the whole block again. Comments in it and fields that are not in the table above are lost.
- A `prompt` of several lines is moved to `scripts/prompts/<job name>.txt` in the bot's folder, and the job gets a `prompt_file`.
- A deleted or finished job takes only its own entry out.
- While an entry does not load, the block is not written again. The job's page is read only then. `!cron` changes the running job, says so, and the next read of the file can undo it.

## Used by

- [How to schedule a job](../../how-to/automate/schedule-a-job.md)
- [How to set a reminder](../../how-to/automate/set-a-reminder.md)
- [How to fix a job that stopped](../../how-to/automate/fix-a-job-that-stopped.md)
