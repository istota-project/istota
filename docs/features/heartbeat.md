# Heartbeat monitoring

User-defined health checks evaluated on a schedule. Configure checks in `/Users/{user_id}/{bot_dir}/config/HEARTBEAT.md`.

Heartbeat needs a configured on-disk workspace. The config file lives there, so `load_heartbeat_config` returns nothing and the whole subsystem is inert when `workspace_path` is unset.

## Check types

| Type | What it does |
|---|---|
| `file-watch` | Monitors file age and existence. `path` must be in your own folder, `/Users/<you>/...`; anything else, a `..` or a symlink reads as not found |
| `shell-command` | Runs a command and evaluates a condition (**admin-only**) |
| `url-health` | Checks HTTP status codes (**admin-only**, granted hosts only) |
| `calendar-conflicts` | Detects overlapping timed events on your own calendars within `lookahead_hours` (default 24), counted from now in your timezone. All-day events are not counted |
| `task-deadline` | Finds open items (`- [ ]` with `@due(YYYY-MM-DD)` or `due: YYYY-MM-DD`) in the file named by `path` that are overdue or due within `warn_hours_before` (default 24). `path` must be in your own folder, `/Users/<you>/...`, as for `file-watch`. Dates are read in your timezone: an item warns from `warn_hours_before` ahead of the start of its date, and is overdue from the midnight after it. Don't point it at TASKS.md, which is the bot's inbox: every open line there runs as a request within a minute, so keep reminders in a file of your own. A check with no `path` is inactive: it is skipped without an alert, and `istota apply` and the daemon log say so once |
| `self-check` | Runs the `istota doctor` check registry and reports its verdict, including a live model execution test |

`shell-command` checks run in the same sandbox as a task's Bash call, because HEARTBEAT.md is a file the bot can edit. A check sees your own workspace and reaches the network through the task allowlist, so `df -h /` reads near zero whatever the host's disk holds (name a path in your workspace), and a probe of an internal service needs `url-health` or an `extra_hosts` entry. A check that needs the host belongs in a system timer. A skill call through `istota-skill` works and writes directly, except one the CLI refuses without a task row, such as `kv set --shared`. A non-admin's check returns unhealthy with "shell-command checks are admin-only" rather than running. `url-health` is admin-only too: the request goes out from the daemon's own network, outside the sandbox's allowlist, so for anyone but an admin it would probe internal addresses. The response body is never read, and `timeout` is held between 1 and 60 seconds.

A `url-health` check runs from the daemon's network, outside the sandbox, so it reaches internal services a task cannot. Because the bot can edit this file and a request carries data in its URL, the check fetches only a host with a `heartbeat` grant in [`[private_hosts]`](../reference/configuration/core.md#private_hosts), public or private, and the same goes for every redirect it follows. Any other host reports unhealthy with no request made. A redirect to another name needs that name granted too, up to five redirects.

`shell-command` runs under `bash -o pipefail -c`, so a probe ending in a pipe reports the first stage that failed rather than the last command. Two things follow. A non-final stage that exits non-zero to *report* something — `grep` with no match, `diff` — now makes the check unhealthy; append `|| true` where that is not what you mean. And a probe ending in `head` or `grep -q` reports status 141, which is the pipe being closed early rather than a failure; the alert message says so. Note also that these run under bash rather than `/bin/sh`, so `echo` no longer expands backslash escapes — if a check compares output against a `condition`, confirm it still matches.

The `self-check` execution test runs the `claude` CLI the way a task does and asks it to echo a known string through a Bash call in the sandboxed tool server, which is the only step that proves the whole path works end to end. It is on by default and costs a model call each time; set `execution_test = false` on the check to skip it. It is skipped when the brain is `native`, which runs no CLI. A few costly registry checks never run from the heartbeat (`runtime.framework_db`, `runtime.subscription_usage`, `developer.container`, `security.devbox_netfilter`).

A `self-check` alert names the failing checks for an admin; any other user gets only the count. It alerts when the set of failing checks changes, and stays quiet while the same set keeps failing, for up to 24 hours, after which the normal cooldown applies again.

## Per-check controls

| Setting | Purpose |
|---|---|
| `interval_minutes` | Run expensive checks less frequently |
| `cooldown_minutes` | Prevent alert fatigue (minimum time between alerts) |
| `channel` | Deliver this check's alerts to an explicit surface, overriding the user's routing |

## Global settings

Under `[settings]` in HEARTBEAT.md:

| Setting | Purpose |
|---|---|
| `quiet_hours` | Suppress alerts during off-hours (cross-midnight supported). Global, not per-check |
| `default_cooldown_minutes` | Cooldown for checks that don't set their own (default 60) |
| `conversation_token` | Default room for this user's heartbeat alerts |

State is tracked in the `heartbeat_state` table: last check time, last alert time, last healthy time, last error time, and consecutive error count.

## Alerts

When a check fails, the alert is routed through `surface_for_purpose(config, user_id, "alert")` — the user's purpose-keyed routing table, or the check's own `channel` when it sets one. See [per-user delivery routing](../configuration/per-user.md#delivery-routing).

If the resolved channel isn't configured, the alert is skipped with a warning and the consecutive-error count is *not* incremented — an undeliverable alert is a deployment gap, not a failing check.

A check's `channel` and the `conversation_token` setting may name only rooms the user is a member of now, the same rule a CRON.md job's room follows (see [scheduling](scheduling.md)). An alert naming any other room, or a room the user has since left, is not sent, and the daemon logs a warning naming the check.

For an immediate health check, independent of the heartbeat schedule, run `istota doctor` on the host or open the admin Health pane. There is no chat command for it.

## Configuration

Heartbeat checks are defined in HEARTBEAT.md as markdown with embedded TOML, similar to CRON.md. The scheduler evaluates checks every `[scheduler] heartbeat_check_interval` seconds (default 60; `0` turns heartbeat off).

A HEARTBEAT.md that does not parse, or whose `[settings]` or a check has the wrong shape (`settings = "quiet"`, say), is skipped and logged with its owner, and no checks run for that user until it is fixed; the web editor reports where the error is. Other users' checks are not affected, and a check that fails in some other unexpected way costs only that check.
