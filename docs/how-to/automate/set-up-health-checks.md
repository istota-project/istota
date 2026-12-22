---
sidebar_label: Set up health checks
---

# How to set up health checks

This guide shows you how to have Istota tell you when something is wrong: a backup that did not run, a list with overdue items, two appointments at once, a server that does not answer. The checks run every minute and use no model, apart from one test that you can turn off.

A check only looks and tells. If something is to be done as well, or judged, [schedule a job](schedule-a-job.md) instead.

## Choose where alerts go

Alerts go where your other alerts go. Look under Settings > Delivery, at "Send alerts to", and choose a destination if there is none. **Without one that works, a failing check is not heard**: nothing in the web app shows its result.

## Add a check

You can ask the bot in a private chat: "Tell me when `backups/latest.log` is older than a day." It writes the file. To write it yourself:

1. Open Files. Under the bot's name, open Configuration, then `HEARTBEAT.md`, and choose Edit.
2. Put the check between the two lines with three backticks. Lines that begin with `#` are switched off.

   ```toml
   [settings]
   quiet_hours = ["22:00-07:00"]

   [[checks]]
   name = "backup-fresh"
   type = "file-watch"
   path = "/Users/alice/backups/latest.log"
   max_age_hours = 25
   ```

   Put your user name in place of `alice`. During the quiet hours nothing is sent. What still fails in the morning is sent then.

3. Save. If the file cannot be read, the page says why and nothing is saved. **It does not notice a wrong path or a misspelt field**, so [try the check](#check-that-it-works).

## More checks

**Items that are due.** Keep a list of your own with lines such as `- [ ] Renew passport @due(2026-05-01)`:

```toml
[[checks]]
name = "deadlines"
type = "task-deadline"
path = "/Users/alice/notes/todo.md"
interval_minutes = 60
cooldown_minutes = 1440
```

Do not use `TASKS.md` for this. The bot carries out every open line in it.

**Appointments that overlap** in the next 24 hours:

```toml
[[checks]]
name = "overlaps"
type = "calendar-conflicts"
interval_minutes = 60
```

**Istota itself:**

```toml
[[checks]]
name = "system-health"
type = "self-check"
interval_minutes = 60
execution_test = false
```

Without the last line, each run also starts the model with a short request, which costs a little. If Istota is down altogether, this check is down with it.

### For admins

**A web address.** First [allow the host](../../reference/configuration/core.md#private_hosts), public or not: `"status.example.com" = ["heartbeat"]` under `[private_hosts]` in `config.toml`. [Changing it in the web app](../operate/change-configuration-from-the-web.md) restarts Istota for you. After a change by hand, restart it yourself. Then:

```toml
[[checks]]
name = "website"
type = "url-health"
url = "https://status.example.com/health"
```

**A command.** It runs in the sandbox and sees your folder, not the server. This one looks at the disk that your folder is on:

```toml
[[checks]]
name = "disk"
type = "shell-command"
command = "df -P \"$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID\" | tail -1 | awk '{print $5}' | tr -d '%'"
condition = "< 90"
message = "The disk is {value}% full"
```

## Check that it works

1. Make the check fail: set `max_age_hours = 0`, or name a file that does not exist.
2. Save, outside the quiet hours. Within about two minutes an alert arrives that begins "Heartbeat Alert". With an `interval_minutes`, it can take that long.
3. Put the right value back. No message says that all is well again. For the next hour, this check does not alert a second time.

If nothing arrives, compare the field names with [the reference](../../reference/files/heartbeat-md.md), and look at your alert destination.

## Get fewer alerts

A check that keeps failing alerts once an hour. Give it a `cooldown_minutes` of its own, or change `default_cooldown_minutes` under `[settings]` for all. `channel = "email"` sends one check's alerts somewhere else.

To stop a check, put `#` in front of each of its lines, or delete them.

## Related

- [`HEARTBEAT.md`](../../reference/files/heartbeat-md.md)
- [Checks of `istota doctor`](../../reference/doctor-checks.md)
- [Delivery routing](../../reference/delivery-routing.md)
