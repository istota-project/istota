---
sidebar_label: TASKS.md
---

# `TASKS.md`

A list of tasks for the bot, in the user's folder at `Users/<user>/<bot>/config/TASKS.md`. Istota reads it every 30 seconds ([`tasks_file_poll_interval`](../configuration/scheduler.md)), starts a task for each new line, and writes the outcome into the line.

```markdown
# Tasks
- [ ] Send email to john about the meeting tomorrow
- [~] checking calendar for tomorrow's schedule...
- [x] 2025-01-26 12:34 | Summarized report | Result: Summary saved to exports/
- [!] 2025-01-26 12:35 | Failed task | Error: timeout (attempt 2/3)
```

## Markers

| Marker | Meaning |
|---|---|
| `[ ]` | To do. The task starts at the next read |
| `[~]` | Queued or running |
| `[x]` | Done, with the time and a short result |
| `[!]` | Failed, with the time and the error |

Lines with other markers, and all other text, are left alone.

## Rules

- A task is one line. It starts with `-` and the marker, and can be indented.
- Upper and lower case and extra spaces do not count when two lines are compared. The bot gets the text as you typed it. Two open lines that differ only in this run once, with the text of the first.
- A line runs once. To run it again, add it again, or change its marker back to `[ ]`. While an earlier run of the same text is queued or running, it is not started a second time.
- A finished line stays as it was when the same text runs again.
- Times are in the user's time zone.
- The folder and the one above it must be real folders and not links. Otherwise the file is neither read nor written.

## Used by

- [How to schedule a job](../../how-to/automate/schedule-a-job.md)
- [The workspace](workspace.md)
