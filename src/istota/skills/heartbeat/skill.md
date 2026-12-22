---
name: heartbeat
triggers: [heartbeat, monitoring, health check, alert, file watch, url health, disk space, backup check]
description: Heartbeat monitoring configuration in istota/config/
egress: local
---
HEARTBEAT.md is for monitoring: checking conditions and alerting on failures. For running tasks on a schedule (including AI-powered checks), use CRON.md instead.

The user can configure heartbeat monitoring checks in their `{BOT_DIR}/config/HEARTBEAT.md` file. The system evaluates these checks periodically and sends alerts when conditions fail.

## File Format

The `HEARTBEAT.md` file contains a TOML block with settings and check definitions:

```toml
[settings]
conversation_token = "ROOM_TOKEN"      # Talk room for alerts
quiet_hours = ["22:00-07:00"]          # Suppress alerts during these hours
default_cooldown_minutes = 60          # Default time between repeat alerts

[[checks]]
name = "backup-fresh"
type = "file-watch"
path = "/Users/alice/backups/latest.log"
max_age_hours = 25
cooldown_minutes = 120                 # Override default cooldown
interval_minutes = 15                  # Run this check every 15 min (default: every cycle)

[[checks]]
name = "disk-space"
type = "shell-command"
command = "df -h \"$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID\" | tail -1 | awk '{print $5}' | tr -d '%'"
condition = "< 90"
message = "Disk usage at {value}%"

[[checks]]
name = "api-health"
type = "url-health"
url = "https://api.example.com/health"
expected_status = 200
timeout = 10
```

## Check Types

### file-watch
Check file age or existence.
- `path`: path to the file inside your own folder, `/Users/<your id>/...`. A path anywhere else, one with `..` in it, or one that goes through a symlink reads as not found
- `max_age_hours`: Maximum file age in hours (optional)

### shell-command
Run a command and evaluate the output.
- `command`: Shell command to execute
- `condition`: Comparison expression:
  - `< N` / `> N`: numeric comparison
  - `== value`: exact string match
  - `contains:text`: substring match
  - `not-contains:text`: negative substring match
- `message`: Alert message (use `{value}` placeholder)
- `timeout`: Command timeout in seconds (default: 30)

### url-health
HTTP health check. Admin-only: for anyone else the check reports unhealthy without making a request. The host, and any host it redirects to, needs a `heartbeat` grant in the operator's `[private_hosts]` table in `config.toml`. Without one the check reports unhealthy without making a request. A task cannot add a grant, so ask the operator.
- `url`: URL to check
- `expected_status`: Expected HTTP status code (default: 200)
- `timeout`: Request timeout in seconds (default: 10, between 1 and 60)

### calendar-conflicts
Find overlapping calendar events.
- `lookahead_hours`: Hours to look ahead (default: 24)

### task-deadline
Check a file of the user's for overdue `- [ ]` items. Never point it at TASKS.md: that file is the bot's inbox, and every open line in it runs as a request within a minute.
- `path`: The file, inside `/Users/<user_id>/`. Without it the check is inactive and never alerts
- `warn_hours_before`: Hours before the start of the due date to warn (default: 24)

Tasks should use deadline markers: `@due(2024-01-15)` or `(due: 2024-01-15)`. Dates are read in the user's timezone, and a task is overdue from the midnight after its date.

### self-check
System health diagnostics: the `istota doctor` registry minus a short skip list, plus an optional live model execution test.
- `execution_test`: Whether to run a live Claude invocation test (default: true)

```toml
[[checks]]
name = "system-health"
type = "self-check"
interval_minutes = 30
cooldown_minutes = 60
execution_test = true
```

`conversation_token` and a check's `channel` must name a room the user is in now. An alert naming any other room is not sent, so take the token from `istota-skill rooms list` rather than guessing it.

A check's own settings go directly under its `[[checks]]` entry, as above. A nested `[checks.config]` table is not read: its values are ignored.

## Quiet Hours

Quiet hours suppress alert delivery but checks still run. When quiet hours end, the next failure triggers an immediate alert. Supports both same-day ranges (`09:00-17:00`) and cross-midnight ranges (`22:00-07:00`).

## Cooldown

After an alert is sent, no repeat alerts are sent for that check until the cooldown period expires. This prevents alert fatigue. Use `cooldown_minutes` per-check to override the global `default_cooldown_minutes`; `0` alerts on every failing run.

## Check Interval

By default, all checks run every scheduler cycle (`heartbeat_check_interval`, default 60s). Use `interval_minutes` per-check to run expensive checks less frequently. Checks without `interval_minutes` run every cycle.
