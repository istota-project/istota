---
sidebar_label: HEARTBEAT.md
---

# `HEARTBEAT.md`

A user's health checks, in their folder at `Users/<user>/<bot>/config/HEARTBEAT.md`. Istota runs the checks on a schedule and sends an alert when one fails. They are in the file's first `toml` block. A new file has only commented lines and checks nothing. There is an example in `examples/HEARTBEAT.md` in the same folder.

````markdown
# Heartbeat

```toml
[settings]
quiet_hours = ["22:00-07:00"]

[[checks]]
name = "backup-fresh"
type = "file-watch"
path = "/Users/alice/backups/latest.log"
max_age_hours = 25

[[checks]]
name = "system-health"
type = "self-check"
interval_minutes = 60
execution_test = false
```
````

Istota reads the file at every sweep, every 60 seconds by default ([`heartbeat_check_interval`](../configuration/scheduler.md)). With `0`, no checks run.

The block is [TOML 1.1](https://toml.io/en/v1.1.0). If it is not valid TOML, or `[settings]` or a check has the wrong shape, none of the user's checks run until it is corrected. This is in the daemon's log, and the editor under Files > Configuration does not save such a file. Other users' checks go on.

## Settings

Under `[settings]`, for all checks of the file.

| Field | Default | Meaning |
|---|---|---|
| `quiet_hours` | `[]` | A list of times without alerts, such as `["22:00-07:00"]`, in the user's time zone. The checks go on. A check that still fails afterwards alerts then. A time that is not written as `HH:MM-HH:MM` is ignored |
| `default_cooldown_minutes` | `60` | Shortest time between two alerts of one check. With `0`, a check that fails alerts at every run |
| `conversation_token` | None | The Talk room for alerts that go to `talk` without naming a room |

## Fields of every check

Under `[[checks]]`.

| Field | Default | Meaning |
|---|---|---|
| `name` | Required | Shown in the alert. Give each check its own. A check without a name or a type is left out, and the editor under Files > Configuration says so |
| `type` | Required | One of the [types below](#check-types). Any other fails, and alerts |
| `interval_minutes` | Every sweep | Run the check only this often |
| `cooldown_minutes` | `default_cooldown_minutes` | Shortest time between two alerts of this check. With `0`, it alerts at every run that fails |
| `channel` | The user's [`alert` destination](../delivery-routing.md#purposes) | Where this check's alerts go, such as `email`, `ntfy` or `web:<room token>` |

## Check types

| Type | Fails when | Who |
|---|---|---|
| `file-watch` | A file is missing or too old | Everybody |
| `task-deadline` | An open item in a list is overdue or due soon | Everybody |
| `calendar-conflicts` | Two events overlap | Everybody |
| `self-check` | `istota doctor` finds a failure | Everybody |
| `shell-command` | A command fails, or its output does not meet a condition | Admins |
| `url-health` | A web address does not answer with the expected status | Admins |

An admins' type in another user's file fails and alerts, and nothing is run.

### `file-watch`

| Field | Default | Meaning |
|---|---|---|
| `path` | Required | A file or folder in the user's own folder, written `/Users/<user>/…`. Any other path, one with `..` and one through a link count as not found |
| `max_age_hours` | None | Fail when it was last changed longer ago. Without it, the file only has to exist |

### `task-deadline`

| Field | Default | Meaning |
|---|---|---|
| `path` | None | The list, in the user's own folder as above. Without a path the check does nothing, and only the daemon's log and `istota apply` say so |
| `warn_hours_before` | `24` | Hours before the start of the due date at which an item counts as due soon |

It looks at lines that start with `- [ ]` and have `@due(2026-05-01)` or `due: 2026-05-01`. An item is overdue when its date has ended in the user's time zone.

**Do not point it at `TASKS.md`.** Every open line there is [a request to the bot](tasks-md.md) and is carried out.

### `calendar-conflicts`

| Field | Default | Meaning |
|---|---|---|
| `lookahead_hours` | `24` | How far ahead to look, from now |

It compares the events with a time in the user's own calendars. All-day events do not count. A calendar that cannot be read is left out.

### `self-check`

| Field | Default | Meaning |
|---|---|---|
| `execution_test` | `true` | Also start the `claude` program with a short request. This calls the model each time the check runs. On the native brain it is left out |

It runs the checks of [`istota doctor`](../doctor-checks.md), without `runtime.framework_db`, `runtime.subscription_usage`, `developer.container` and `security.devbox_netfilter`. An admin's alert names what failed. Anybody else gets the number only.

While the same checks keep failing, it alerts once in 24 hours at most. When others fail, it alerts again after the usual cooldown.

### `shell-command`

| Field | Default | Meaning |
|---|---|---|
| `command` | Required | Runs under `bash -o pipefail -c`, in the sandbox |
| `condition` | None | What the output has to be: `< 90`, `> 10`, `== ok`, `contains:ready`, `not-contains:error`. Without it, status 0 is good, unless the output is a JSON object with `"status": "error"` |
| `message` | `Check failed: {value}` | The alert when the condition is not met. `{value}` stands for the output |
| `timeout` | `30` | Seconds before the command is ended and the check fails |

The command sees the user's folder, and not the host's files or other users'. `df -h /` therefore says nothing about the host: name a path in the workspace. Its network is the services that [the operator set up](../sandbox.md#network-access). Skill calls work, and what they change is changed at once. A check has no [stored credential](../credentials.md#access). A skill that reaches out itself, such as `browse`, is refused, and a check has no approval for it.

A pipeline fails when any part of it does. `grep` without a match counts as a failure, so add `|| true` where that is not meant. A pipeline that ends in `head` or `grep -q` can end with status 141, because the reader stopped early.

With a condition, the status of the command does not count.

### `url-health`

| Field | Default | Meaning |
|---|---|---|
| `url` | Required | The address to ask |
| `expected_status` | `200` | The status that is good |
| `timeout` | `10` | Seconds, from 1 to 60 |

The request leaves from the server's own network, so it reaches internal services that a task cannot. It goes only to a host with a `heartbeat` grant in [`[private_hosts]`](../configuration/core.md#private_hosts), public hosts included. For any other host the check fails and nothing is sent. Up to five redirects are followed, each to a host with such a grant. The page itself is not read.

## Alerts

An alert has the check's name and what it found. There is no message when a check is good again.

`channel` and `conversation_token` may name only a room that the user is in. An alert to another room is not sent, and neither is one to a destination that is not set up. Both are only in the daemon's log.

## Used by

- [How to set up health checks](../../how-to/automate/set-up-health-checks.md)
- [Delivery routing](../delivery-routing.md)
- [Checks of `istota doctor`](../doctor-checks.md)
