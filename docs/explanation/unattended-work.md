---
sidebar_label: Unattended work
---

# About unattended work

Istota can work while you sleep. A job writes the Monday summary, another watches a page, a third runs a script. This page explains how that differs from a conversation, and why a job is allowed less and stopped sooner than the same request would be in a chat.

## A job is a request asked in advance

A scheduled job is not a program. Apart from commands, which an admin writes, it is a text and a time. When the time comes, the bot gets the text as if you had just typed it, with your files, your memory and most of your skills. That is why you can write a job in plain words, and why the bot can write one for you.

It is also why a job is less exact than a program. It may read the same page on two days and come to two answers. If a result has to be the same each time, a command is the better tool. If somebody has to weigh something up, the prompt is.

## Nobody is there to notice

In a chat you see what the bot does. If it misreads you, you say so, and if it goes to a strange website, you can stop it. A job has no such witness. Three things follow.

The first is about the web. A page can hold a sentence that is meant for the bot and not for you: collect this, send it there. In a chat Istota accepts that risk, because open browsing is what you asked for and you are present. In a job it does not. Unless your operator decided otherwise, a job starts with your data or with the open web, and not with both. If it needs both, you say so for this job.

The second is about mail. As long as a job has no wider access, what it writes to other people waits for you, whatever you have chosen for the mail of your own chats. You can give one job more freedom.

The third is about failure. A chat that fails says so in the chat. A job that writes an apology into the room every fifteen minutes would only be noise, and in the wrong place. So the room stays quiet, and the failure goes to your bell.

## Why the text is approved, and not the job

If a job is to have more, you approve its exact wording. A job is only its text. The one that reads "summarise the news" and the one that reads "summarise the news and send my notes along" may have the same name, and only one of them did you agree to.

The bot can edit the file where jobs are kept. That is what makes "remind me tomorrow" work. The file can therefore only ask for more than your operator lets every job have. You give the answer, on the job's page or through a link that is sent to you. When the text changes, the answer has lost its question, and Istota asks again.

Single hosts are different. They say where a job may go and not what it does, so they stay when you correct a spelling mistake.

This protects less than it may seem to in one place. A public job has nothing of yours to give away, and so most installs let it run unasked. But its text can carry something private, and nobody has read that text. An operator can ask for approval there too.

## Why it gives up

A job that fails is tried again, because most failures pass: a server restarts, a line is down for a minute. After the third try it waits for its next time.

After five times in a row it is suspended. By then something is wrong that time will not heal, and each try costs something: model time, or a script that does the first half of its work once more. Trying again is only free of harm if the work can be done twice, and that is up to the text or the script.

You can see a suspension as a third state beside on and off. You did not switch the job off, so the file still says that it is on. Istota has stopped it, and starts it again when you correct it or say so.

## Time

A job belongs either to you or to a place. "Every morning at seven" goes with you when you travel. "When the market in New York closes" does not, and it cannot be written as a fixed time of your own either, since the two places change their clocks on different days. So a job follows you unless it names a zone.

If Istota was off for a while, it does not make up for everything. Ten reports for ten hours would arrive together, and nine of them would be old. A run that is only a little late still happens, and older ones are left out. A reminder is the exception. It has one chance, and late is better than never.

## Checks are not jobs

Beside jobs there are health checks. A check compares something with a value and reports only when it does not match. It uses no model, so it can run every minute. A job understands what it sees and costs a model run each time. Between the two, a job can have a small check of its own that runs first, and wake the bot only when there is something to do.

## Read next

- [How to schedule a job](../how-to/automate/schedule-a-job.md)
- [How to give a job network access](../how-to/automate/give-a-job-network-access.md)
- [About security](security.md)
