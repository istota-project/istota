---
sidebar_label: Fix a job that stopped
---

# How to fix a job that stopped

This guide shows you how to find out why a scheduled job, or a reminder, does not run or does not say anything, and how to start it again.

Open Settings > Scheduled jobs. **If the page says "CRON.md has a problem"**, begin [there](#the-file-has-a-problem). Otherwise look at the job's State:

| You see | Go to |
|---|---|
| Suspended | [It failed too often](#suspended), or it runs once and its time is over |
| Disabled | Somebody switched it off. Choose Enable |
| Not running | Its entry in the file has a mistake, names a room that you are not in, or has a command that only an admin may set. The line under its name says which. [Correct it](#the-file-has-a-problem) |
| Waiting for the next sync | Wait a minute and load the page again. If it stays, [the file has a problem](#the-file-has-a-problem) |
| Needs your decision | [It waits for you](#it-waits-for-you) |
| Running, and it does not run | [It runs at another time](#running-but-nothing-happens) |
| Running, with a new Last run | [It runs, and you see nothing](#it-runs-and-you-see-nothing) |
| No such job | [It is not in the list](#it-is-not-in-the-list) |

The list in a chat, `!cron`, shows the same in short.

## Suspended

A job is suspended when five runs in a row have failed, unless your operator chose another number. The bell says so. Most failures were tried three times before they counted.

1. Open the job and read "Last error".
2. Remove the cause:

   | The error speaks of | Do |
   |---|---|
   | A host or a skill that was refused | [Approve it](give-a-job-network-access.md#approve-single-hosts-or-a-skill), if you know why the job needs it |
   | A sign-in or a password | Renew it under Settings > Connections or Credentials. For a stored credential, also check that "Allow scheduled tasks" is on for it. If the job has no `room`, [approve the credential on its page](give-a-job-network-access.md#let-it-use-a-stored-credential) instead |
   | A time limit | Give the job less to do at once |
   | A usage limit, or a model that does not answer | Wait. If the job names a brain, no other steps in for it |
   | A command that ended with a number | Run the script by hand, and correct it |

3. Choose Enable. This also sets the count of failures back to zero.
4. Choose Run now and wait for the result.

In a chat, `!cron enable NAME` does the same as Enable. Correcting the prompt, the command or the schedule starts the job again too. **To write `enabled = true` in the file does not**, and neither does another room or model.

Enable a job only once the cause is gone. A job that sends or deletes does that again on every try.

## The file has a problem

Your jobs are in one file, `CRON.md`. The page lists what is wrong in it.

**Do not leave this for later.** A job whose entry cannot be read does not run until you correct it. What you approved for it is kept. If it names a room that you are not in, or a prompt file outside your folder, the job is dropped and its approvals are forgotten. If the whole block cannot be read, all jobs go on as they last were, and no change takes effect.

1. Follow the link, or open Files, then Configuration under the bot's name, then `CRON.md`.
2. Correct what the message names. Common ones:

   | Message | Correct it so |
   |---|---|
   | is not a cron schedule | Five parts with spaces between, such as `0 9 * * 1` |
   | is not a timezone Istota knows | A name such as `America/New_York`, not `PST` |
   | must be a TOML boolean | `true` or `false` without quotes |
   | another job above already has this name | Give one of them another name |
   | is not one of your rooms | The token of a room that you are in |
   | command jobs are admin-only | Ask an admin, or use a prompt |
   | cannot read prompt_file | A file in your own folder that exists |

3. Save. While something is wrong, the page does not save and says what.
4. Look at the list again a minute later. If a job was dropped, approve again what it asks for.

You can also ask the bot to repair the file.

## It waits for you

A job that repeats runs in the meantime with less than it asks for, and may fail because of it. A job that runs once does not start before you have answered. Open it, and [decide](give-a-job-network-access.md).

Dismissing does not release a job that runs once. Take out what it asks for, or delete the job.

## Running, but nothing happens

- **Look at Next run** on the job's page. If it is not when you expect, look at Schedule and Timezone.
- **The job is new.** A time that had passed when you saved it is not made up for, except within the last hour for a job that runs once.
- **Istota was not running at the time.** A run more than an hour late is left out, and the next one comes as usual. On a Mac it is twelve hours.
- **An earlier run is still going.** No second one starts beside it. `!status` lists it, and `!stop` with its number ends it.
- **It runs once, and Next run is a year away.** Its time had passed when it was read. Change its schedule.
- **You left its room.** The job is then taken out of the schedule, and its approvals are forgotten. Choose another place under Delivery. If you are let into the room again, the job starts by itself within an hour.

## It runs, and you see nothing

- **Delivery** names another room, or none. `CRON.md` without a `target` posts nowhere.
- **"Stay quiet unless there is something to act on"** is on. Nothing is posted when the answer says `NO_ACTION:`.
- **Delivery is Email.** The answer goes to the first address in your profile. Check that it is the right one, and look in the spam folder. An empty answer is not mailed. One that could not be sent is under the bell.
- **It failed.** A failed job does not write in its room. Look under the bell and at "Last error".

## It is not in the list

- It ran once and is done. Such a job removes itself.
- It is new, and its entry in the file cannot be read. The page then says so [at the top](#the-file-has-a-problem).
- Its name begins with `_module.`, which is reserved. Give it another in `CRON.md`.

## Check that it works

Choose Run now. Last success on the job's page changes to the time of that run, Failures in a row is 0, and the answer is where it should be. Run now is refused while the job runs, and for five minutes after a run.

## Related

- [`CRON.md`: runs that fail](../../reference/files/cron-md.md#runs-that-fail)
- [How to steer, stop or retry a task](../chat/steer-stop-or-retry-a-task.md)
- [Notifications](../../reference/notifications.md)
