---
sidebar_label: Steer, stop or retry a task
---

# How to steer, stop or retry a task

This guide shows you how to change what the bot is doing: send it a note while it works, stop it, answer a question it is waiting on, or run a failed task again. Send the commands in the room where the task is.

## Send a note to a running task

```
!steer only the last three months
```

The bot reads the note at its next step and keeps the work it has done. A command that is running finishes first. Up to ten notes can wait for one task.

In web chat, your note stands below the answer until the bot reads it. Then it moves into the answer, to the point where it was read. If it is still below the answer when the task has ended, it was probably not read.

If the bot is already writing its answer, it reads the note right after. On the Claude Code brain you then get both answers in one message, except from a scheduled job, which sends only the last. If that second answer fails, you get the first one with a line that says the note was not acted on. A note sent in the last moment of a task may not be read at all, and nothing tells you. Send it again as a normal message.

A personal briefing on the Claude Code brain cannot be steered, and the bot says so. `!brain` shows which brain a room runs on. Notes are not carried into a `!retry`.

## Stop a task

```
!stop
!stop #1234
```

`!stop` stops your latest task in this room, as the Stop button in web chat does for the task it shows. A task that runs goes before one that waits. One that waits, for its turn or for another attempt after an error, ends at once. What the task already did, such as a mail it sent, stays done.

If nothing of yours runs or waits here, the bot lists your tasks elsewhere with their ids. Stop one with its id, from any room. In a shared room the answer names a task from elsewhere only by its id. This is also how to stop a scheduled job that runs. An admin can stop another user's running task.

A task that waits for your answer is dropped. In the `istota repl` session, Ctrl-C stops the running turn.

## Answer a task that waits for you

The bot asks before it handles mail from a stranger, and before some actions.

```
!confirm              yes
!confirm no           no; nothing is run
!confirm trust        yes, and trust this sender from now on
```

**Read what is asked first.** Held mail was written by somebody else. `trust` lets every later mail from that address through, and lets the bot write to it without asking you.

With one open question that is enough. With several, the bot lists them and does nothing. Give the id then: `!confirm #1234`, `!confirm #1234 no`. `!yes` and `!no` do the same.

You can also answer under the bell in the web UI. An answer in one place closes the question everywhere. In a room with several people, answer in your private chat with the bot.

By SMS, some questions can only be declined. The bot tells you where to approve them.

## Run a task again

Use this when a task failed or was stopped.

```
!retry
!resume
!retry #1234
```

`!retry` starts over. `!resume` gives the bot the steps of the failed attempt and asks it to go on from there. If no steps were kept, it starts over and says so. In web chat, a failed answer has the buttons Retry and Continue, which do the same.

**The task can do again what it already did**, such as send a mail. Look at its steps with `!more #1234` first if that matters.

Files that were attached are not sent again. Attach them to a new message instead.

A scheduled job or a briefing needs its id. It runs as it is defined now, so a job that you corrected runs corrected, and `!resume` also starts it from the beginning. It is refused while the job runs, and for five minutes after its last run. A job that failed for good also has Run now under the bell.

The answer goes where that of the first run would have gone. For a task you asked for on WhatsApp that is the WhatsApp chat or group, also when you send the command from somewhere else. With Meta's Cloud API, it is sent only within 24 hours of your last WhatsApp message. After that, unless a template is set up, read it in the room in web chat.

A task that runs, waits or finished cannot be retried, and neither can one in a room that you have left or where the bot is switched off. A task that you asked for by SMS cannot be retried either, and neither command works by SMS.

## Check that it worked

Send `!status`. It lists your running and waiting tasks. In a room with several people, send it in your private chat.

## Related

- [Commands](../../reference/commands.md)
- [How to choose a model for a room](choose-a-model-for-a-room.md)
- [Notifications](../../reference/notifications.md)
