# Scheduling

Istota supports cron-based scheduling through CRON.md files and natural-language reminders.

## CRON.md

Each user can define scheduled jobs in `/Users/{user_id}/{bot_dir}/config/CRON.md`. The file uses markdown with an embedded TOML block:

````markdown
# Scheduled jobs

```toml
[[jobs]]
name = "daily-check"
cron = "0 9 * * *"
prompt = "Check my calendar for today and summarize what's coming up"
room = "room123"

[[jobs]]
name = "backup-reminder"
cron = "0 10 * * 1"
prompt = "Remind me to check the backup logs"
target = "talk"
silent_unless_action = true

[[jobs]]
name = "disk-check"
cron = "0 */6 * * *"
command = "df -h \"$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID\" | tail -1"
```
````

**Shell semantics for `command` jobs.** The command runs under `bash -o pipefail -c`, so a pipeline reports the first stage that failed rather than the last command — `<runner> … | tail` no longer comes back clean on a run that failed. Three consequences worth knowing when you write one:

- A non-final stage that exits non-zero to *report* something rather than to fail now fails the whole job. `grep` finding no match is the common one; `diff` and `git diff --quiet` behave the same way. Put those on their own line, or append `|| true` where the status genuinely does not matter.
- A pipeline ending in `head` or `grep -q` closes the pipe early and reports status 141. That is SIGPIPE rather than a failure, the job's `last_error` says so, and it is failed without retrying — the retry would re-run a command whose first stage already did its work.
- The interpreter is bash, not `/bin/sh`. If a job was written against dash, note that `echo` no longer expands backslash escapes such as `\t`.

**Where a `command` job runs.** In the same sandbox as a task's Bash call. CRON.md is a file the bot can edit, so a job has no more reach than the bot has. It sees your own workspace and its per-user temp directory, reaches the network through the task allowlist, and calls skills through `istota-skill`, which runs them outside the sandbox with their credentials. It does not see the host's files, another user's workspace or the databases, and neither a credential nor a database path is in its environment. Its working directory is your temp directory. A script it runs has to live in your workspace. `/` is the sandbox's own empty root, so `df -h /` reads near zero whatever the host's disk holds: name a path in your workspace instead. A nested `bash script.sh` runs with `pipefail` on as well. A job that needs the host, such as a backup of the machine, belongs in a system cron entry or a systemd timer, outside anything the bot can write.

**Your timezone in a `command` job.** `ISTOTA_USER_TZ` holds your timezone as a zone name, read from Settings each time the job runs, so it follows you when you travel. A script that has to cut a day in local time should use it, for example `ZoneInfo(os.environ["ISTOTA_USER_TZ"])` in Python or `TZ="$ISTOTA_USER_TZ" date +%F` in shell, rather than a zone written into the script. `TZ` itself is not set. When the variable is missing, you have not chosen a timezone in Settings, or the stored zone is not one the server can load: have the script stop with an error rather than fall back to a guess.

CRON.md is the source of truth. `cron_loader.py` reads it and syncs job definitions to the `scheduled_jobs` DB table.

Deleting a job from the file deletes it. That includes the last one: a file whose TOML block is empty means you have no jobs, and the sync removes the rows to match. Two shapes are not that, and neither deletes anything:

- A file with no TOML block, or one holding only comments, has had no job list written into it. That is what a freshly seeded CRON.md looks like, so if the table holds jobs they are written into the file instead — which is how a workspace whose CRON.md went missing fills back in. Emptying the block by hand but leaving a comment in it lands here too; delete the comment as well if you meant the jobs to go.
- A file that lists jobs the loader cannot use — a typo in a required key, a `prompt_file` that is missing or unreadable — is left alone with a warning in the log, and so are the existing rows. Fix the file and the next tick picks it up. A `prompt_file` the path rule refuses (outside your own folder, `..`, a symlink, not a regular file) is not held this way: that job's row is removed, because the rule will refuse it on every tick.

Rewriting CRON.md replaces the first TOML block and nothing else. Notes you keep above or below the fence, a second fenced block, the header you rewrote — all of it survives `!cron disable`, the removal of a `once` job and the rest. Comments inside the block and any key the loader does not read do not survive, because the block is re-rendered. A file holding a job entry the loader skipped is not re-rendered at all. `!cron enable` and `!cron disable` then leave the file alone and warn you, and the next sync can undo the change until the file is fixed. Removing a job, including a finished `once` job, cuts out that job's entry and leaves the other entries and comments as they were. If the entry cannot be separated with certainty, for example because a job's text contains a `[[jobs]]` line, the file is not changed and a finished `once` job stays in it, where it can run again. The one case that still rewrites the whole file is the seeded-template restore above, which has no job list to splice into.

## Job types

There is no `type` field. The loader infers the kind from which of `prompt`, `prompt_file`, or `command` a job sets, and a job that sets more than one is skipped with a warning rather than guessed at.

**Prompt jobs** (default): Run through the brain like any other task. The prompt is sent to the executor with full skill and context support.

**Prompt file jobs**: Like prompt jobs, but the prompt is loaded from an external file. The path is written from the workspace root and must name a file in the job owner's own folder, `/Users/<owner>/...`. The scheduler reads it outside any sandbox, so another user's folder, a room's `Channels/` folder, a `..` component and a symlink at any level are all refused, and the job is dropped from the schedule until the path is fixed. `prompt_file` cannot be combined with `prompt` or `command`.

A multiline `prompt` becomes one of these the first time anything rewrites the file — `!cron enable` / `!cron disable`, the removal of a `once` job, or a schedule migration (ISSUE-330). The text is written to `{bot_dir}/scripts/prompts/<job-name>.txt` and the job is left pointing at it. This is not tidiness: the rewriter used to re-serialize a multiline prompt as a TOML block, where a single stray backslash made *every* job in the file fail to load. A `prompt_file` you set yourself is never touched, and an existing file is only reused when its contents already match.

**Command jobs**: Run a shell command in the task sandbox described above, with no brain invocation. The output is captured and delivered like any other result. A run that exits 0 but prints a JSON object with `"status": "error"` counts as a failure. Command jobs are admin-only: a non-admin's `command` job is dropped by the sync. The exception is a plain `istota-skill <skill> [args...]` call with no shell syntax, which is stored as a skill call and may be written by anyone.

All job types go through the same task queue with retry logic, `!stop` support, failure tracking, and auto-disable.

## Configuration options

| Field | Required | Description |
|---|---|---|
| `name` | yes | Job identifier, unique within the file. A later job repeating a name is refused with an error in the file check, the web editor and `istota apply`, and only the first one runs |
| `cron` | yes | Cron expression, read in the zone `timezone` names |
| `timezone` | no | `"UTC"` or a zone name such as `"America/New_York"`. Left out, or `"user"`, the job follows your own timezone. See "Which clock a job follows" below |
| `prompt` | for prompt jobs | The prompt to send to Claude |
| `prompt_file` | for prompt_file jobs | Path to prompt file, `/Users/<owner>/...` |
| `command` | for command jobs | Shell command to execute. Admin-only, except a plain `istota-skill <skill> [args...]` call |
| `room` | no | The room the job runs in, as its canonical token. A room made in web chat has a `web-…` token, not a Talk one — see "Delivering into a room" below |
| `target` | no | `talk`, `email`, `ntfy`, `sms`, `whatsapp`, `both` (talk and email), `all` (talk, email and ntfy), or a `surface:channel` / comma-list descriptor. `sms` and `whatsapp` deliver to your own phone room; a job cannot post into a WhatsApp group. See "Delivering into a room" below |
| `enabled` | no | `false` parks a job without deleting it (default `true`) |
| `once` | no | Auto-delete after successful execution. If you edit the prompt, command or skill while a run is in flight, or turn `once` off, the job stays. An entry that no longer loads stays in the file for you to fix |
| `silent_unless_action` | no | Suppress output unless response has `ACTION:` prefix |
| `skip_log_channel` | no | Suppress log channel output for frequent jobs |
| `model` | no | Model override for this job (e.g. `"general"` for the active brain's current general model). For a non-admin, a model outside `[models] enabled` stays in the file and is not used |
| `effort` | no | Effort override: `low`, `medium`, `high`, `xhigh`, or `max` |
| `brain` | no | Brain kind this job runs on: `claude_code` or `native`. Admin-only, and bounded by `[brain] room_selectable`. See below |
| `provider` | no | Which of the native brain's providers a native job runs on. Admin-only. See below |
| `reach` | no | `limited` (the default if left out), `public` or `full`. Says what the job runs as, and asks you for what your operator's setting does not cover. See "Network access" below |
| `egress` | no | The hosts and skills the job needs, such as `["news.example.com", "skill:browse"]`. Asks you ahead of the first run and grants nothing. See "Network access" below |
| `send_mail` | no | `"held"` (the default if left out) or `"policy"`. `"policy"` asks you to let a limited job's mail follow your Sending mail setting instead of all waiting for you. See "Mail a limited job sends" below |
| `precheck` | no | A command run before a prompt job, deciding whether the prompt runs at all. Only beside `prompt` or `prompt_file`. A plain `istota-skill <skill> [args...]` call may be written by anyone; anything else is admin-only. See "Prechecks" below |
| `mail_posture` | no | `"correspondent"` or `"owner"`, for a job whose precheck watches a mail account. Left out, the job decides. See "Answering mail in a connected account" below |
| `publish_shared_kv` | no | On success, publish the result text to the shared KV store as `"<namespace>/<key>"` (a bare key means the `briefing_shared_blocks` namespace) |
| `publish_shared_kv_trusted` | no | Mark the published value trusted, so consuming briefings splice it without the untrusted-content wrapper |

The five flags — `enabled`, `once`, `silent_unless_action`, `skip_log_channel` and `publish_shared_kv_trusted` — take a bare TOML boolean, `true` or `false`. A quoted `"false"` is a string and a bare `1` is an integer; either one logs a warning and the field takes its default rather than being read for truthiness. `enabled = "false"` used to leave the job running, and `once = "false"` used to delete it after one run.

## Which clock a job follows

A job's `cron` is read as wall-clock time in one zone, and `timezone` says which:

- Left out, empty, or `"user"`: your own timezone, as set in Settings. When it changes, the job moves with it, and that includes the automatic switch when location tracking sees you in another zone. A reminder at 9:00 stays at 9:00 wherever you are.
- `"UTC"`: UTC, which has no daylight saving.
- A zone name such as `"America/New_York"` or `"Europe/Warsaw"`: that zone, with its own daylight saving changes. Use this when the time belongs to a place or a market rather than to you. A job written as `20 13 * * 1-5` with `timezone = "America/New_York"` runs at 13:20 New York time all year and does not move when you travel.

```toml
[[jobs]]
name = "market-watch"
cron = "20 13 * * 1-5"
timezone = "America/New_York"
prompt = "Summarise today's close"
```

UTC alone cannot say "after the US close" all year: the close is 21:00 UTC in winter and 20:00 UTC in summer.

Across a daylight saving change a job keeps its schedule. A slot in the hour that is skipped in spring runs once, as soon as the clock jumps, so a job at 02:30 runs at 03:00 that day. In the hour that repeats in autumn, a job whose hour field is `*` runs in both passes and keeps its real cadence, and any other job runs in the first pass only. Briefings, group briefings, shared blocks and the nightly memory pass follow the same rule. A cron that is valid but never fires, such as `0 0 31 2 *`, is skipped with a warning.

Changing a job's zone is a schedule change, like editing its `cron`. The job's last run is set to the moment of the change, so a slot that falls between the old last run and now in the new zone does not fire as a catch-up. It does not lift a suspension; use `!cron enable` for that.

A zone the server does not know is an error for that job, and the job is dropped from the schedule until the name is fixed. It never falls back to UTC or to your own zone, because a typo would then move the job by hours with nothing said. `istota-skill schedules check` and the web editor report the error. Zone names are case-sensitive: `"america/new_york"` is not one, and abbreviations such as `"PST"` or `"EST"` are not zones.

## Delivering into a room

A room is one conversation bound to several surfaces, not a Talk conversation. A room made in web chat has a `web-…` token and may never have been opened in Talk at all, so `target = "talk"` with that token posts nowhere: the Talk API is handed a token naming no conversation, the job records success, and nobody sees anything. Before ISSUE-509 nothing said so, and the room a web-chat user was sitting in appeared in no listing a task could reach — so a task asked to schedule something "in this room" created a Talk conversation of the same name instead, bound to no room and watched by nobody.

The descriptor comes from the room rather than being written by hand. `istota-skill rooms list` names every room a user is in, and the model's task prompt already names the one it is in; both hand back a ready-made `target`:

| The room | `target` |
|---|---|
| Made in Talk | `talk:<talk_token>` |
| Made in web chat | `web:<token>` |
| Web chat, also open in Talk | `web:<token>,talk:<talk_token>` |

The last one is two legs because the web leg writes the room's own transcript and pushes nothing to Talk, so naming only the web half leaves the room's Talk members with nothing.

Set `room` to the room's canonical token, never its Talk token. `target` decides where the result goes; `room` decides which conversation the job runs in, and it is what makes the result render as a reply in the room rather than as a standalone system note.

```toml
[[jobs]]
name = "weekly-digest"
cron = "0 9 * * 1"
prompt = "Summarise this week's activity"
target = "web:web-alice-3f21c4d90ab7"
room = "web-alice-3f21c4d90ab7"
```

One spelling that does not do what it looks like: bare `web` is the user's default `general` room, not the job's `room` field.

A job may name only rooms you are in now. A `room` that is not a room token, or a `room`, `room:`, `web:` or `talk:` target naming a room you are not a member of, drops the job from the schedule, and the Scheduled jobs page and the editor say why. Your own alerts and log channels count as yours. A shared room you are in is accepted. Leaving a room stops its jobs at their next run, and rejoining starts them again within the hour. HEARTBEAT.md's `channel` and `conversation_token` follow the same rule: an alert naming a room you are not in is not sent.

When a `web:` or `room:` target names a different room from the job's `room` field, the loader logs a warning and loads the job anyway. A `talk:` target is not compared, since a Talk descriptor can be a binding reference rather than the canonical token.

`room:<token>` is the third form, and it means "this room, whichever surfaces it is on when the job runs" — the bindings are re-read at every delivery rather than baked into the descriptor. The token must be the room's canonical one — the value `istota-skill rooms list` reports as `token`, and the same string you put in the job's `room` field — rather than a per-surface reference such as a promoted room's Talk conversation id. That is what the form is for: a web-only room later opened in Talk starts reaching the room's Talk members with no edit to the job, where `web:<token>` written months earlier goes on reaching the web leg alone. The surface-qualified forms in the table are still the better default, because they say which surfaces the job was written for, so a room that loses a binding is legible instead of quietly narrowing.

Until ISSUE-511 this form delivered nothing at all from a scheduled job. The expansion assumed the task had originated on one of the room's own surfaces and skipped both of its bindings as legs that origin had already covered; a scheduled task originates on none, so the plan came out empty, the job reported success and the only trace was one line in the daemon log. A deployment running an older release should keep to the surface-qualified forms.

## Choosing a brain per job

`brain` pins one job to one brain kind — a nightly summary on `native`, a repo-touching job on `claude_code` — without moving the instance default. It is the same mechanism a chat room's `!brain` uses, bounded by the same operator allowlist, `[brain] room_selectable`. That list is empty by default, so nothing here works until an operator names kinds.

Writing the field is admin-only. CRON.md is a file on the mount and is also written by the model through the `schedules` skill, and a brain kind decides which process holds the agent loop, which credentials it carries and which sandbox profile is built — so it should not be the one enforcement-shaped setting a task can choose for its own next run. A non-admin's `brain` is dropped at each sync, with a warning, and the rest of the job is kept and runs the configured brain. That gate is the multi-user deployment's, as the one on `command` jobs already is: an empty admins file makes the sole user an admin, so on the single-user install nothing is dropped and a task writing CRON.md can pin a brain.

The sync answers who may write the field, not what they may write. `!cron` shows the stored value, so the listing never shows a pin the author was not allowed to write — but an admin's pin is stored whatever it names, and a kind the operator has not allowlisted is refused later, at dispatch. A kind that is not a real brain kind is warned about when the file is read; an unlisted one is warned about when the job fires. Neither fails the job, and neither is visible in the listing: it falls through to whatever the deployment would have run anyway.

**A pinned job does not fail over.** If the pinned brain is unavailable — a usage limit, a missing binary — the run fails with that brain's own reason instead of being answered by the deployment's backup brain, which for unattended work is the safer of the two. The failure is not silent: the task's retries run out, at 1, 4 and 16 minutes or immediately for an error that cannot be retried, `consecutive_failures` climbs, the job auto-disables at five and raises a notice in the inbox. `!cron enable <name>` restarts it once the brain is back.

`model` is resolved by whichever brain the job will actually run. A portable name like `smart` therefore lands on that brain's own model rather than on the deployment default's, which is what makes a per-job brain and a per-job model usable together. The loader checks the name in that brain's namespace and logs a warning for one that cannot resolve (usually a typo); the job still loads. An admin's `brain` pin selects the namespace checked; for anyone else it is the scheduled default brain's.

`provider` picks which of the native brain's listed providers a native job runs on, `[brain.native] providers` bounding it as `room_selectable` bounds `brain`. It is admin-only for the same reason as `brain`, and because it decides whose key the job is billed to: a non-admin's is dropped at sync with a warning. An admin's `model = "local/qwen3-32b"` names the provider too, and is stored as the provider and the model's own id. Unset, the job runs on native's default provider. A provider the operator later drops from the list falls back to the default, with a warning when the job fires. See [Models and providers](../reference/models.md#what-decides-the-model).

## Publishing to shared content

`publish_shared_kv` lets an admin's job write its result where every user's briefings can read it — the escape hatch for shared content the built-in shared-block generator can't produce (it runs tool-less, while a scheduled `prompt` job gets the full sandbox and tools). Shared-KV writes are admin-only: the job's user must pass the writer check, and an unauthorized or failed publish fails loudly (error log, operator alert, and a job-failure increment that the success path withholds). An empty result is a clean skip, leaving the last-known-good value in place.

Consume the published value with a `shared_block` source on a briefing block. See [briefings](briefings.md#shared-curated-content).

## Prechecks

A prompt job that polls something every few minutes pays for a model run each time, whether anything changed or not. A `precheck` is a command the scheduler runs first, and its exit status decides whether the prompt runs:

- **Exit 0**: the prompt runs, with what the precheck printed added after the request and marked as untrusted input. Up to 64 KiB of it is kept.
- **Exit 1**: nothing new. No prompt runs, nothing is delivered, and the failure count resets as on any successful run. A plain `istota-skill` precheck counts as nothing new only when it printed no error: every skill exits 1 on an error too, so an exit 1 with an error on its output, or anything on stderr, is a failed run.
- **Anything else**: a failed run, retried and counted like any other. Five in a row suspend the job.

```toml
[[jobs]]
name = "flat-enquiries"
cron = "*/5 * * * *"
precheck = "istota-skill email watch --account gmail --to 'enquiries+*@example.com'"
send_mail = "policy"
prompt = "Answer enquiries about the flat: price, viewing times, availability. Don't agree to anything else."
```

A precheck goes only with `prompt` or `prompt_file`. Beside `command` the job is refused. A plain `istota-skill <skill> [args...]` precheck may be written by anyone, and `*` and `?` in its arguments are passed on as written, since no shell reads them. Any other command is admin-only, and a non-admin's job with one is dropped at sync, as a non-admin `command` job is.

The precheck runs as a task of its own, in the job's sandbox with the job's network access and approvals, the way a `command` job does. Its result is posted nowhere, and anything it leaves for after the task is discarded: its answer is what it prints. While the precheck or the prompt it started is running, the job does not fire again. The precheck is part of the job's approved text, so editing it drops an approval, and an edit to it also lifts a suspension.

A precheck that exits 0 has not finished the run; the prompt it starts finishes it. So exit 0 does not reset the failure count, and a prompt that keeps failing on the same work still reaches the suspension threshold.

Run now on a job with a precheck runs the precheck first, as a tick would. The page does not yet say when that found nothing; the precheck's task records `nothing new`.

### Watching a mail account

`istota-skill email watch --account <slug>` is the precheck for a job that answers mail in an account you connected (see [watching a connected account](../reference/messaging/email.md#watching-an-account)). It reports one new message per run and exits 0, or exits 1 when nothing new has arrived. The scheduler keeps the job's place in the mailbox, not the job, and moves it past a message only when the prompt that answered it succeeds. A prompt that fails leaves the message to be reported again on the next run.

When more mail is waiting than one run reports, the job comes due again straight away (its last run is set back to just before the current slot), so a backlog drains one message per tick, each after the one before has finished. A backlog that takes longer than `cron_max_staleness_minutes` to drain carries on at the next slot.

## Answering mail in a connected account

A job that answers mail strangers wrote should not read it with your memory and files loaded. `mail_posture` decides how such a job runs:

- `"correspondent"`: the way Istota answers someone else's mail in its own mailbox. No memory, no files, no notes in the job's room, and no Google Workspace skill. Your `USER.md` follows [your profile on correspondents' turns](../how-to/chat/let-istota-answer-people-you-dont-know.md#turn-it-on). The email skill reaches only the message the precheck found. See [watching a connected account](../reference/messaging/email.md#watching-an-account).
- `"owner"`: an ordinary job, with your full context.
- Left out: correspondent when the precheck is `email watch` on an account other than the bot mailbox and `send_mail = "policy"`, owner otherwise.

A job without a precheck always runs as owner, because the precheck is the only trusted source of the message the posture is bound to. `mail_posture = "correspondent"` without one is reported as an error and ignored.

On the job's page, "How it answers mail" appears once the job has a precheck, with "Decided by the job", "As a correspondent" and "With my full context". The Network access card shows the choice beside the job's text, and says so when an explicit owner setting runs a job with your full context that would otherwise answer as a correspondent. `mail_posture` is part of the approved text: turning it off is the change that widens what a stranger's mail can reach, so changing it drops the approval. The precheck has no field on the page; write it in CRON.md.

## Network access

A job runs with nobody watching, and a page it reads can tell it to send your data somewhere. So a new job can fetch only hosts you approved, plus services your operator configured. The same holds for an assignment wake. Each job's page under Settings, Scheduled jobs has a Network access card, and that is where you decide.

Two kinds of unattended work have nothing to decide. A personal briefing's model has no tools, because Istota gathers its sources before the model starts. A TASKS.md line always runs limited, with no hosts or skills, because a limited task can write a line into that file. Nothing can be approved for a line, so one that needs the web fails with a refusal in its result.

A shell command the network proxy refuses gets `403 Forbidden` with an `X-Istota-Refused` header naming why: `host_not_allowed` for a host the job may not reach, `address_not_public` for an allowed name that answered with a private address, `plain_http_not_brokered` for plain HTTP to a host with no credential bound to it. When a job is refused a host, the bell shows one row for that job. It names no host, and it opens the job's page, whose card lists what was refused with Add and Dismiss. A page the job reads can make it ask for a host, so add one only if you expect the job to use it. Hosts are exact: `news.example.com` does not cover `www.news.example.com`.

A job is in one of three states:

- **Limited**: the hosts and skills you listed, and nothing else. A new job starts here.
- **Public**: open web and nothing private: no memory, no files, no credentials and no notes in its room. For research that only reads the web. WebFetch reaches any public host. Its shell commands reach only the services your operator configured, not the hosts it lists, because a page it reads could point them at your network. Choose it on the page or set `reach = "public"`. It needs no approval on a default install. A job that needs to keep state should stay limited and use hosts.
- **Full access**: it runs with your browser profile and every skill, and WebFetch reaches any public host. Its shell commands, such as `curl` or `git`, reach the services your operator configured plus the hosts you added for the job, as a limited job's do, and nothing else. Choose it on the page, or set `reach = "full"` to ask for it and approve its text there. Every job that existed when this feature arrived starts here. Choose Limited on the page to narrow it, and expect the next run to be refused the hosts it needs.

The card has an Access control with these three states. It writes your choice to the job's `reach` in CRON.md, because the file is what the job is read from, and CRON.md is rewritten inside its TOML block when it does, so comments in the block go. Choosing Public or Full access shows you the job's text first. If the file cannot be written, or holds an entry that does not load, a wider choice changes nothing and you are told. Limited still takes any approval off, so a job cannot stay on Full access because of a bad file. A task can edit CRON.md too, so this page does not stop a later edit changing `reach`: what that edit can reach is still bound by the table below.

Where they need approval, Public and Full access are approved against the exact text of the job, which the page shows you. Characters a browser draws as nothing, such as zero-width or Unicode tag characters, are spelled out there as `\u{…}` with a warning, because the job reads them. Saving an edit on the page can keep the approval only while the text under your edit is text you approved: if CRON.md changed since, the job runs limited and asks again, showing what changed. Editing `prompt`, a `prompt_file`, `command`, `skill`, `skill_args`, `publish_shared_kv`, `publish_shared_kv_trusted`, `send_mail`, `precheck` or `mail_posture` drops the approval, and the job runs limited until you approve the new text, unless your operator's setting (below) already covers its `reach`. The job's page says what was approved and when, shows what has changed since, names the next run if it would run with less, and has one button to approve the new text at the same level. Changing the schedule, model or delivery does not drop an approval. Host and skill entries stay through an edit.

A job can ask ahead of its first run. `egress = ["news.example.com", "skill:browse"]` lists what it needs, and the job's page and the bell show the request as soon as the job is written. Nothing is granted until you add it, and a recurring job runs with what it has until then. A `once` job with an unmet `egress`, or a `reach` your operator's setting does not cover, does not fire until you approve, however long that takes, because it would otherwise run limited and delete itself along with the request. Running it by hand is refused for the same reason. Dismissing a request does not release the job: add the entry or remove the job from CRON.md. A `once` job that asks for nothing still fires limited and is gone afterwards.

A `skill:` entry names a skill that reaches the network itself, such as `browse`. A skill that runs on Istota's side, such as `feeds` or `calendar`, needs no entry, and naming one is reported as an error and asks for nothing. After Istota edits CRON.md it runs `istota-skill schedules check`, which reads the file the way the scheduler does and lists every problem, including the skills a `skill:` entry may name. It then runs `istota-skill schedules access`, which says what each job still waits on you for under this deployment's default, so it can tell you there is nothing to approve when that is so.

In Settings, Scheduled jobs, a job waiting on you shows "Needs your decision" and is listed first. On its page, what the job declared in CRON.md is listed apart from hosts it was refused while running. Declared entries have Approve and Deny, and Approve all or Deny all decide all of them at once; when the job also asks for full or public access, Approve all shows its text first and approves the access with it. Hosts refused while running are added one at a time, since a page the job read can choose them.

When Istota writes such a job for you in web chat, in your own room, a card appears under its reply once the job is synced, usually within a minute. It names the job and its schedule, lists what the job declared, and has the same Approve, Deny, Approve all and Deny all, with a link to the job's page. Approve all asks the same confirmation as the page: every name, a warning for a skill that can send data to any host, and the job's text when it asks for public or full access. The card goes away once the requests are decided, wherever you decide them. There is no card in a shared or incognito room, in Talk, WhatsApp or SMS, or when something else changed CRON.md after Istota did; the bell and the job's page still have the request.

In your private Talk room or your own WhatsApp chat, which have no card, Istota posts a notice instead once the job is synced: the job's name, what it asks for, and a link that works once, for a day by default (your operator sets that with `[secret_links] job_link_ttl_seconds`). The link opens a page on your Istota's web address, and you do not need to be signed in. It shows the job, its schedule and next run, every request, a warning for a skill that can send data to any host, what full or public access lets the job do, and the job's whole text, then Approve all and Deny all. There is no second confirmation, because the page is the confirmation. Signed in, the page also links to the job in Settings, where you can decide each request on its own. Opening the link changes nothing, so a chat app's link preview does not use it up. A reply to the notice approves nothing; use the link.

The link decides only the requests and the text it was sent for. Once you decide them anywhere else, it stops working. If the job's text or requests change after the notice, the old link no longer opens, and Istota posts a new notice when it made the change from that chat. If the job changed while the page was open, the page asks you to read it again before anything is approved. A request for an internal address your deployment does not allow refuses the whole set, with nothing approved and the link still usable; decide on the job's page instead. A shared room, such as a Talk or WhatsApp group, and SMS get no notice, only the bell.

A job that needs an internal service can name it as `host:port`, such as `192.168.1.10:8080`, on its page or in `egress`. It takes effect only if your deployment already allows that endpoint: your operator lists it with `"192.168.1.10" = ["egress"]` in [`[private_hosts]`](../reference/configuration/core.md#private_hosts) or in `extra_hosts`, or you are an admin and it is the address of a credential you added, where a name must also resolve to a public address. Otherwise the page says the address is not one this deployment allows, and CRON.md reports it as an error and does not ask. An endpoint is for the job's shell commands, not WebFetch. A public job's shell gets none of the job's hosts or endpoints. A service on plain HTTP also needs a credential bound to it with HTTP allowed.

Your operator sets how far a job gets with no approval, with `[security] scheduled_job_max_unapproved`. Past that it runs limited and asks you, and a `once` job waits.

| Setting | With no approval | Needs your approval |
| --- | --- | --- |
| `limited` | Limited | Public and Full access |
| `public` (default) | Limited, and Public for a job with `reach = "public"` | Full access |
| `full` | Everything; a job with no `reach` runs on Full access | Nothing |

Under `public`, read a public job you did not write. It holds nothing private, but a task can write a job into CRON.md and put what it knows in the job's text. Under `full`, a task can write a job that then has your browser profile, every skill, any public host and mail that is not held as a draft. A job with `reach = "limited"` stays limited under every setting.

Renaming a job counts as removing it and adding a new one: the new name starts with nothing.

Disabling a job does not remove what you approved. The page keeps disabled jobs under a closed Disabled jobs group at the bottom, which opens by itself when one of them has a request to answer. A job Istota suspended after repeated failures stays in the main list with a Suspended badge, since a refused host can be what made it fail.

While limited, a job cannot add a feed or a bookmark, change a briefing's sources, a shared block or a group briefing, or push to another ntfy topic. Its mail to anyone but you waits as a draft, unless you let it send mail (below). An operator can use `istota egress list|grant|revoke`. What stays open is in [Where a task may send bytes](../architecture/egress.md).

### Mail a limited job sends

A limited job's mail is held whatever your Sending mail setting says: every mail it writes to anyone but you waits as a draft. A job that answers mail for you can ask to follow your setting instead, with `send_mail = "policy"` in CRON.md, or "Follows my Sending mail setting" under Mail this job sends on its page. This asks and grants nothing. The job's page shows the request on its Network access card, beside the job's text, and the bell raises it. Once you approve it, the job's mail follows your setting as your own turns' mail does: under "Approve mail to untrusted recipients", mail to people on your trusted list goes out and the rest waits for you. Under "Approve mail to untrusted recipients, except on threads I'm part of" a job never writes a grant, so its first reply on each thread waits until you release it (see [threads you are part of](../reference/messaging/email.md#people-cleared-for-a-thread)).

The approval is of the job's exact text, `send_mail` included, like Public and Full access. Editing the text drops it, and the job holds its mail again until you approve the new text. An edit made while a run is queued does not carry the approval to that run. "Hold its mail again" on the card takes the approval back.

A job with Public or Full access already follows your setting, so it asks nothing. Mail to Istota's own address is refused for a limited job whatever you approve, because it would come back as your own turn with full access.

An operator can approve it with `istota egress grant <user> cron:<job> mail --digest <digest>`, using the digest `istota egress list` prints beside the job's text.

## Failure handling

Jobs auto-disable after 5 consecutive failures (`[scheduler] scheduled_job_max_consecutive_failures`; `0` never disables). Failures reset on success. A suspension raises a notice in the inbox.

A job stopped that way is *suspended*, which is a different thing from the `enabled = false` you write in CRON.md. Suspension is recorded in `scheduled_jobs.auto_disabled_at`, a column the file cannot express and the sync never writes; `enabled` stays whatever the file says, because the user never asked for the job to stop. A job runs only when it is enabled and not suspended. `!cron` and the admin dashboard render the two apart — `DISABLED` for the first, `SUSPENDED` for the second.

Until this split the sync wrote `enabled` back from CRON.md on every tick, roughly once a minute, so auto-disable did nothing at all for a job defined in a file and a job that failed every run kept running every run.

Three things lift a suspension:

- a successful run;
- `!cron enable <name>` in chat, which lifts the suspension, clears the failure count and writes `enabled = true` back into CRON.md;
- an edit in CRON.md to what the job dispatches — `cron`, `prompt`, `command`, `skill`, `skill_args` or `precheck`. Fixing the thing that was failing is how most people will expect to restart a job, so it counts. Changing `target`, `room`, `model`, `effort`, `brain` or a flag does not.

`brain` is outside that set for the same reason `model` and `effort` are: the set is what the job dispatches, and a rule a reader can hold is worth more than covering one more plausible repair. A job suspended because its pinned brain was down is restarted by `!cron enable` after the brain comes back, not by editing the field.

## Catch-up suppression after outages

When the daemon returns from a long outage, it does not fire every missed cron instance at once. If a job or briefing's computed next fire time is more than `cron_max_staleness_minutes` (default 60) behind the current time, the fire is skipped and `last_run_at` is bumped so the schedule resumes from the next future fire. Lateness is measured in real time, so a daylight saving change does not make a slot look an hour late. This prevents a thundering herd of stale tasks from flooding the queue after a restart. A `once` job that has not run yet is exempt and fires late, since skipping its slot could leave it waiting a year.

Set `cron_max_staleness_minutes = 0` in `[scheduler]` to restore the prior behavior (unconditional catch-up of all missed fires).

## Context isolation

Scheduled job results are excluded from interactive conversation context. This prevents cron output from cluttering a user's chat history.

## Reminders

Natural-language reminders are implemented as one-shot cron entries (`once = true`). When a user asks "remind me to do X tomorrow at 9am", the bot creates a CRON.md entry that fires once and auto-deletes.

## Managing jobs

Settings, Scheduled jobs lists your jobs with each one's schedule, timezone, state, access, last run and failures in a row. The Timezone column shows a job's own zone, or "User" for a job that follows yours. New job adds one, and opening a job shows its form, its last error and its Network access card. Saving writes CRON.md, and the job shows as waiting for the next sync until the daemon reads it, within about a minute. From the list or the job's page you can run a job now, disable or enable it, and delete it, which takes it out of CRON.md too. Enabling a job Istota suspended after repeated failures starts it again.

The form covers what CRON.md authors, for whoever may set it. Timezone, beside Schedule, is "Your timezone" or any zone name, and the job's summary shows its next run in that zone. Model and run holds the model and effort, with a brain and provider for an admin. Publish holds the shared target and trust, for someone who may publish. Asks ahead of its first run holds the `egress` entries. A model or brain you may no longer pick stays as the file has it until you change or remove it, and the form says the job does not use it.

If you change what a job dispatches or where it publishes and it holds an approval, the page asks whether to keep that access for the new text or save and run limited. Renaming a job starts its network access over, since a new name is a new job, and the page says so first. While CRON.md has a job that does not load, every job is read only, because a rewrite would drop the one that failed.

Some rows have fewer actions:

- A job you just added to CRON.md reads "Waiting for the next sync" until the daemon has read the file, about a minute.
- If CRON.md holds an entry that does not load, the page says so and links to the file. Jobs are read only until it is fixed, because a rewrite would drop the entry that did not load. Delete is refused for the same reason. Enable and Disable change only the running job, and warn you that the next sync will undo them.
- A `command` job you are not allowed to run is dropped by the sync, so it stays in the file and never gets a row. The page shows why and links to CRON.md, which is where to fix it.
- A module's own job appears only when it was refused something, and can only be opened.

In chat, use `!cron` to list, enable, or disable scheduled jobs:

```
!cron              # List all jobs with status, and the zone of a job that has its own
!cron enable NAME  # Re-enable a disabled job, or lift a suspension
!cron disable NAME # Disable a job
```
