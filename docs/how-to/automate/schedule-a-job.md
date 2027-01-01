---
sidebar_label: Schedule a job
---

# How to schedule a job

This guide shows you how to have the bot do something again and again without being asked: a summary on Monday morning, a look at a web page every day, a script at night. It is for everyone with an account.

For something once, at a set time, [set a reminder](set-a-reminder.md). For new mail as the trigger, [have a job watch the mailbox](watch-a-mailbox.md).

**A job works while nobody looks, with your files and your memory.** It can change and delete files without asking you first. Say in the job's text what it must leave alone.

## Ask the bot

In a private chat, say what, when and where to: "Every Monday at nine, write me a summary of last week's notes, and post it here."

The bot writes the job and says what it set up. Then [look at it](#check-that-it-works) once, above all at the time and at the place where the answer goes. If the job asks for [network access](give-a-job-network-access.md), it says that as well.

## Or fill in the form

1. Open Settings > Scheduled jobs and choose New job.
2. Give it a name, and leave that alone later. A job with a new name is a new job, and what you approved for the old one is gone.
3. Under Schedule, write the time as a cron expression. It has five parts: minute, hour, day of the month, month, day of the week.

   | Schedule | Runs |
   |---|---|
   | `0 9 * * *` | Every day at 9:00 |
   | `30 7 * * 1-5` | Monday to Friday at 7:30 |
   | `0 18 * * 0` | Sundays at 18:00 |
   | `0 9 1 * *` | On the first of each month at 9:00 |
   | `*/15 * * * *` | Every 15 minutes |

4. Under Timezone, leave your own if the job goes by your day. It then moves with you when you travel. Choose a zone by name for a time that belongs to a place, such as a market that closes at 16:00 in New York.
5. Under Prompt, write what the bot is to do, as you would in a chat. It has not read the chat you have open. Name the files, the length and what to leave out.
6. Under Delivery, choose where the answer goes, and the room if you are asked for one. For Email, say in the prompt that the bot is to mail you the result: only a [quiet job](#make-it-quiet) has its answer mailed by itself.
7. Under Access, leave Limited unless the job needs the web. [Give a job network access](give-a-job-network-access.md) explains the three.
8. Leave "Mail this job sends" on "Held for my approval". What the job writes to other people then waits for you, unless you give it full access and your own setting lets mail out.
9. Choose Create job. For about a minute it says "Waiting for the next sync".

The first run is at the next time after that. One that has passed today is not made up for.

On a phone, the table of jobs is wider than the screen. Swipe it sideways for the rest of the columns.

## Make it quiet

A job that looks for something every hour should not write every hour. Turn on "Stay quiet unless there is something to act on", and tell the bot in the prompt how to answer:

> Look at the opening hours on the page. If they changed since your last note in `hours.md`, start your answer with `ACTION:` and say what changed. If not, answer only `NO_ACTION:`.

**Without one of the two words, the answer is posted anyway.** It goes where you chose under Delivery, without the word.

A job that runs every few minutes also uses the model every few minutes. An admin, or you with a skill of the bot, can set a [precheck](../../reference/files/cron-md.md#prechecks), which looks first and starts the bot only when there is something to do. It is a line in `CRON.md`.

## Run a command instead

An admin can choose Command under Kind. The command runs without the bot, in the sandbox: it sees your folder and not the server. Put a script into your folder first:

```bash
bash "$NEXTCLOUD_MOUNT_PATH/Users/$ISTOTA_USER_ID/istota/scripts/tidy.sh"
```

`istota` in the path is the bot's folder, and can have another name on your install. Write the script so that it can run twice: when it fails, it is started again after one minute, and once more four minutes later, from the beginning. [Command jobs](../../reference/files/cron-md.md#command-jobs) has the rest.

The same is true of a prompt that fails halfway. What it had already done stays done.

## Check that it works

1. Open the job under Settings > Scheduled jobs. Compare Next run with what you meant.
2. Choose Run now. It does what the job does, so mail and changes to files are real. The schedule stays as it is.
3. Look where the answer should arrive. Last run and Last success on the job's page are the time of this run.

If nothing came, see [a job that stopped](fix-a-job-that-stopped.md).

## Change, stop or delete it

- **Change:** edit the fields on the job's page and choose Save. If you approved access for its text and changed the text, the page asks whether the new text may keep it.
- **Stop:** Disable. The job and its approvals stay. A run that has already started goes on: [stop it](../chat/steer-stop-or-retry-a-task.md#stop-a-task) with `!stop` and its number.
- **Delete:** it is gone from the file too, and cannot be brought back.

You can also tell the bot, use `!cron disable NAME` and `!cron enable NAME` in a chat, or edit the file: Files, then Configuration under the bot's name, then `CRON.md`.

## Related

- [`CRON.md`](../../reference/files/cron-md.md)
- [About unattended work](../../explanation/unattended-work.md)
- [How to give a job network access](give-a-job-network-access.md)
