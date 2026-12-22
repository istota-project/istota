---
sidebar_label: Unattended work
---

# About unattended work

Istota can work while you sleep. A job writes the Monday summary, another watches a page, a third runs a script. A goal can take it days, and it comes back to it on its own. This page explains how that differs from a conversation, and why such work is allowed less and stopped sooner than the same request would be in a chat.

## A job is a request asked in advance

A scheduled job is not a program. Apart from commands, which an admin writes, it is a text and a time. When the time comes, the bot gets the text as if you had just typed it, with your files, your memory and most of your skills. That is why you can write a job in plain words, and why the bot can write one for you.

It is also why a job is less exact than a program. It may read the same page on two days and come to two answers. If a result has to be the same each time, a command is the better tool. If somebody has to weigh something up, the prompt is.

## Nobody is there to notice

In a chat you see what the bot does. If it misreads you, you say so, and if it goes to a strange website, you can stop it. A job has no such witness. Three things follow.

The first is about the web. A page can hold a sentence that is meant for the bot and not for you: collect this, send it there. In a chat Istota accepts that risk, because open browsing is what you asked for and you are present. In a job it does not. Unless your operator decided otherwise, a job starts with your data or with the open web, and not with both. If it needs both, you say so for this job.

The second is about mail. As long as a job has no wider access, what it writes to other people waits for you, whatever you have chosen for the mail of your own chats. You can give one job more freedom.

The third is about failure. A chat that fails says so in the chat. A job that writes an apology into the room every fifteen minutes would only be noise, and in the wrong place. So the room stays quiet, and the failure goes to your bell.

## Why the text is approved, and not the job

If a job is to have more, you approve its exact wording, since its text is what says what it does. The one that reads "summarise the news" and the one that reads "summarise the news and send my notes along" may have the same name, and only one of them did you agree to.

The bot can edit the file where jobs are kept. That is what makes "remind me tomorrow" work. The file can therefore only ask for more than your operator lets every job have. You give the answer, on the job's page or through a link that is sent to you. When the text changes, the answer has lost its question, and Istota asks again.

The answer covers the text and nothing the text points to. If a job follows a list in one of your files, or runs a script there, a later change to that file changes what the job does, and nobody asks you.

Single hosts are different. They say where a job may go and not what it does, so they stay when you correct a spelling mistake.

This protects less than it may seem to in one place. A public job has nothing of yours to give away, and so most installs let it run unasked. But its text can carry something private, and nobody has read that text. An operator can ask for approval there too.

## Why it gives up

A job that fails is tried again, because most failures pass: a server restarts, a line is down for a minute. After the third try it waits for its next time.

After five times in a row it is suspended. By then something is wrong that time will not heal, and each try costs something: model time, or a script that does the first half of its work once more. Trying again is only free of harm if the work can be done twice, and that is up to the text or the script.

You can see a suspension as a third state beside on and off. You did not switch the job off, so the file still says that it is on. Istota has stopped it, and starts it again when you correct it or say so.

## Time

A job belongs either to you or to a place. "Every morning at seven" goes with you when you travel. "When the market in New York closes" does not, and it cannot be written as a fixed time of your own either, since the two places change their clocks on different days. So a job follows you unless it names a zone.

If Istota was off for a while, it does not make up for everything. Ten reports for ten hours would arrive together, and nine of them would be old. A run that is only a little late still happens, and older ones are left out. A reminder is the exception. It has one chance, and late is better than never.

## A goal instead of a time

Some things have no time and do not fit in one answer: three quotes from firms that write back when they like, a plan that has to wait for a measurement of yours. A job is a bad tool for this, since each run starts from nothing. An assignment is made for it. The bot works a little, writes down how far it has come, says when it wants to look again, and lets go. Between two of these wakes nothing runs and nothing is paid.

What goes from one wake to the next is a file of notes and not a memory of the conversation. This is why the bot can go on after a week as after an hour. It is also why the notes are its own and not a letter to it. Any task of yours can write into your files, one that reads a stranger's mail too, so a line that appears there is not taken for your word. A note that you leave on the assignment's page is.

## Who says that it is done

A bot that judges its own work tends to be pleased with it. Three things are therefore kept out of its hands.

What is spent is counted from Istota's records, and when it is used up no new wake starts. Whether something moved is read from files, answers and results, since "good progress today" can be written without any. And before it may finish, Istota looks at the files itself.

These checks are simple. They see that a table has three rows with a price, and not that the prices are real. So the last item is best one that only you can confirm.

What you allow it in words is another matter. "May write to the installers on my list" tells the bot what you want, and it will mostly keep to it. It is not a wall. The walls are the same as for a job without wider access: the hosts you name, and mail that waits for you. They hold also when a page on the way has talked it into something else.

An assignment that gets nowhere stops as a job does, only for more reasons: no progress, failures, the same step again and again, no money, no time left. It could go on trying, and that is the most expensive way to fail.

## Checks are not jobs

Beside jobs there are health checks. A check compares something with a value and reports only when it does not match. It uses no model, so it can run every minute. A job understands what it sees and costs a model run each time. Between the two, a job can have a small check of its own that runs first, and wake the bot only when there is something to do.

## Read next

- [How to schedule a job](../how-to/automate/schedule-a-job.md)
- [How to give Istota an assignment](../how-to/automate/give-istota-an-assignment.md)
- [About network access](network-access.md)
