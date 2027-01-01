---
sidebar_label: How Istota works
---

# About how Istota works

Istota is an assistant that runs on a machine of yours. You write to it from a chat, a phone or a mailbox, and it answers with your files, your calendar and its own memory at hand. This page explains which parts it has, what happens to a message on its way through them, and which parts you can leave out. It is for deciding whether to trust and run it, or for knowing where to look when something is slow or silent.

## What runs where

An install is a few containers on one machine.

The **daemon** does the work. It polls the places where messages arrive, keeps the clock for everything that is scheduled, and runs each request.

The **web** service is the app you open in a browser or on the phone: chat, files, settings, the module pages. It shares the databases with the daemon. It does not run requests. If you write in web chat, it puts the message in the queue and shows you what the daemon reports.

A small web server, **nginx**, stands in front of both. It is the only part that other machines can reach, unless you publish another one yourself.

Others run only if you use them: a browser for web pages that need one, a helper for WhatsApp through a paired phone, one that makes Nextcloud Talk react faster, [a VPN](../how-to/operate/send-web-reads-through-a-vpn.md) for the web pages you choose, and [a tunnel](../how-to/operate/reach-a-local-install-from-outside.md) that gives an install on your own computer a public address. A person who develops software with the bot can also have a container of their own to build in.

The databases, the configuration and the credentials are in a folder on that machine. The workspace, which has everybody's files, is there too, unless you keep it in Nextcloud, or in a folder of your Mac. Some state is elsewhere: the logins in the browser, the paired WhatsApp session and the files in development containers are in Docker volumes, which [no backup holds](../reference/stack.md#state-and-volumes). [About where Istota runs](deployment.md) says why the machine has to be its own.

The model usually runs somewhere else, though it can be on a server of your own. Istota sends each request to the provider you chose, with the text and the files that the task needs. It also calls a model without being asked: in a group, to decide whether a message is meant for the bot, and at night, to pick what is worth remembering from the day's conversations. So the provider sees more than your questions. What it sees is the largest question of trust in the design, and [about models and brains](models-and-brains.md) goes into the choice.

## The way of a message

```mermaid
flowchart LR
    In["Chat, phone, mail"] --> Rec["Recorded<br/>in the room"]
    Rec --> Q[("Queue")]
    Clock["Jobs, briefings,<br/>goals"] --> Q
    Q --> Prep["Memory, history<br/>and skills gathered"]
    Prep --> Run["The model works,<br/>tools in a sandbox"]
    Run --> Out["Answer delivered,<br/>changes saved"]
```

**It is recorded.** Istota checks who sent the message and writes it down in the room it belongs to. In a room with several people it then decides whether the message was meant for the bot at all. Most of what people say to each other is not. As a new install is set, a small model reads each message that does not address the bot and decides. [About shared rooms](shared-rooms.md) explains that decision.

**It waits its turn.** Every request becomes a task in a queue. The queue is on disk, so a restart does not lose what waits in it. A task that was interrupted starts again, unless you asked for it [too long ago](../reference/tasks.md#retries) or it has no attempt left. Each person has workers of their own, so one person's long task does not usually hold up another's. It can when many people are busy, because the install has a limit on [tasks at once](../reference/configuration/scheduler.md#workers). In one conversation, a second question waits for the first, and in a shared room that includes other people's questions.

**It is prepared.** The model remembers nothing between two requests. Whatever it should know has to be put in front of it each time. The daemon gathers the bot's own instructions, your memory, the part of the conversation that matters here, and the instructions of the skills that fit. It has one short line for each other skill and fetches the rest when needed. This is why a new chat still knows you, and also why the bot can overlook something you said long ago. See [about memory](memory.md) and [about skills](skills.md).

**The model works.** It reads, thinks, and uses tools: open a file, run a command, look up the calendar. The tools run in a sandbox that is made for this one task and thrown away after it. In there it sees your files, and the group and shared folders that you can reach. It does not see what belongs only to others, and no database. When a skill needs a password, a program outside the sandbox uses it for the bot. The bot sees a stored password only if its owner marked it as readable. [About Istota's security](security.md) describes the boundary and its limits.

**The answer goes out.** The daemon checks the answer, stores it and sends it where the question came from. Some things the bot wanted to change, such as a remembered fact or a health value, were only noted down during the work. They are applied now, and only if the task succeeded. If the bot has a question before it does something, the task waits for your reply.

## Work without a message

The same queue takes work that nobody typed. A scheduled job, a briefing or a goal that is due becomes a task and takes the same way. A job can also be a plain command, and then no model runs. At night Istota also reads the day's conversations and writes down what is worth keeping.

Between tasks the daemon looks after the install itself: it makes backups, deletes what is past its date, and checks that the parts it relies on still answer. [About unattended work](unattended-work.md) explains why a task that nobody watches is allowed less.

## What it keeps

Besides the conversations, Istota keeps records of feeds, health, location, money and briefings. Each of these modules has pages in the web app and commands. You can use them there without a model. With one, you can also ask about them in your own words, and one question can draw on several, such as a trip and what it cost.

The data is in SQLite databases and in plain files: Markdown, TOML, JSON, CSV, and Beancount for the ledgers. Other programs can read all of these.

Taken together with mail, a calendar and conversations, that is close to a complete record of a person. It is on your machine, or in your Nextcloud. You need no account with the Istota project, which has no server that controls your install. Some of the data still leaves. The model's provider gets what a task sends it, the results of tools included, unless the model runs on a server of your own. Every service that you connect gets the requests that using it takes.

## What you can leave out

Istota needs a model and a machine. The rest is your choice.

- **Nextcloud** is optional. Without it, files are in a folder on the machine and people sign in by email. [With or without Nextcloud](deployment.md#with-or-without-nextcloud) says what one adds.
- **Each way to write to it** is optional: Talk, email, WhatsApp and SMS. Web chat is always there.
- **Each module** (feeds, health, location, money, briefings) can be off for one person or for all. Each one keeps its data in a database per person.
- **The browser**, the paired phone for WhatsApp, the VPN and the development container are separate containers, started only when they are set up.

## What follows from the design

Some of its habits come from these choices.

- **An answer takes a moment to start**, because each task gathers its material and builds its sandbox first.
- **The bot can say that it did something, and you can check.** Requests, tool calls and answers are kept with the task for a while. Some actions wait for your yes, and a job that failed shows under the bell. What concerns the whole install is left to admins.
- **When something fails, it fails for one task.** The next one starts from the same state on disk. A few faults stop everything, because to go on would be worse: the daemon [refuses to start](../reference/stack.md#when-the-daemon-refuses-to-start) when it cannot build its sandbox, or when the workspace it was given is not there.
- **Much of what steers it is a text file.** Your memory, your jobs and your health checks are files you can read and edit without the bot.

## Read next

- [Tasks](../reference/tasks.md): each status a task can have, and what comes after it.
- [The stack](../reference/stack.md): the containers, folders and ports in detail.
- [About where Istota runs](deployment.md): the machine, and the Mac.
- [About Istota's security](security.md): what is protected from what.
- [Overview of the code](../development/internals/overview.md): the same design for somebody who is changing it.
