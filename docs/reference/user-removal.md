---
sidebar_label: User removal
---

# What removing a user keeps

`istota user remove --name USER` takes an account out of the install. It asks for no confirmation, and there is no command that undoes it.

## The archive

It is a folder beside the framework database, `removed/<user>-<date>/`, readable by the daemon's user only. On the stack that is `/srv/app/istota/data/db/removed/` on the machine, printed as `/data/db/removed/`. No task sees it and the web app does not serve it. Istota never deletes it.

| In it | Holds |
|---|---|
| `rows.db` | The rows from the database, one table for each original one |
| `files/` | The user's folder in the workspace, and the folders of the rooms that were only theirs |
| `modules/` | The databases of their modules: money, health, location, feeds, briefings |
| `manifest.json` | What each step did, and when the archive was complete |

The profile of their browser is moved to `removed/<archive>/profile` on the browser's own volume.

## What happens to each thing

| Archived | Notes |
|---|---|
| Profile, linked folders, briefing schedules | |
| Knowledge facts and stored values | The search index is deleted, since it is made from other data |
| Held mail | Discarded first, so that it can never be sent |
| Private SMS, WhatsApp and email rooms, with their messages | The rooms are deleted afterwards. The next message from the same number starts an empty one |
| The switch of an email thread or WhatsApp group the bot was off in, when they had deleted its room | The bot is no longer off there for the other users |
| Rooms in the web app that nobody else was ever in, with their messages | The rooms and their part of the search index are deleted afterwards |
| Assignments and tasks | Assignments are abandoned and waiting tasks cancelled first. A running task is told to stop |
| Files and module databases | |

| Deleted and not archived | |
|---|---|
| Credentials | The user's sign-in and sessions, Google and Nextcloud connections, mail accounts, stored credentials with their history, wallet cards and phones |
| Addresses that need no sign-in | Secret links, location tokens, device tokens, the address of their calendar feed |
| Connections | WhatsApp binding, shared sources, network approvals |
| Istota's own calendar | The user's events in it |
| Others | Scheduled jobs in the database (`CRON.md` is with the files), notifications, profile pictures |

| Left in place | |
|---|---|
| Rooms and groups shared with others, with their messages | The user is taken out of them. When a group has no owner left, the admins are told |
| Rooms somebody else was in earlier, or that are also on Talk, WhatsApp or an email thread | With their messages, even when nobody is left in them. No one can open those then, and an account made later under the same ID does not get them |
| A web room where it cannot be told whether somebody else was in it | Named on a line that starts with `Kept`. It holds an old mail message whose sender was not recorded |
| The admins file and `config.toml` | A `[users.<id>]` table there brings the user back, empty, at the next start |
| Looked-up addresses | The coordinates and addresses of stops and calendar events are stored for all users together, without a name, so one user's cannot be taken out. Each is deleted [`location_ping_retention_days`](configuration/scheduler.md#retention) after it was looked up. When there are any, the output says so on a line that starts with `Kept` |
| Mail in the bot's mailbox | Until the bot's mail retention deletes it. The bot shows it to nobody |
| Backups | Until they are replaced |
| Session transcripts, repositories and a devbox | |

An account made later with the same ID starts empty.

## Exit codes

| Code | Output | Meaning |
|---|---|---|
| 0 | `Removed profile row for …` or `No profile row for …` | Complete. The second is what a run prints that continues an earlier one, or that found only other data left under the ID |
| 1 | `Error: …`, on stderr | Nothing was removed and no archive was made. There is no such user and nothing to remove under the ID, or the ID is not a valid one, or it differs from a user's only in upper and lower case. `Not checked: …` names a place that could not be looked at |
| 2 | `Not finished: …`, on stderr | Part of it could not be archived. The same command continues with the same archive |

`Not finished` names the workspace when it is not mounted, the browser when it did not answer, or a task that was still running. If the browser is switched off, its profile is not looked at, and the output says so without failing.

## Used by

- [How to manage users](../how-to/operate/manage-users.md#remove-a-user)
