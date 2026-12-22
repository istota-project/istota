---
sidebar_label: How Istota works
---

# About how Istota works

Istota is an assistant that runs on a machine of yours. You write to it from a chat, a phone or a mailbox, and it answers with your files, your calendar and its own memory at hand. This page explains which parts it has, what happens to a message on its way through them, and which parts you can leave out. It is for deciding whether to trust and run it, or for knowing where to look when something is slow or silent.

## What runs where

An install is a few containers on one machine.

The **daemon** does the work. It polls the places where messages arrive, keeps the clock for everything that is scheduled, and runs each request.

The **web** service is the app you open in a browser or on the phone: chat, files, settings, the module pages. It shares the databases with the daemon. It does not run requests. If you write in web chat, it puts the message in the queue and shows you what the daemon reports.

A small web server, **nginx**, stands in front of both and is the only part that listens for connections.

Three more run only if you use them: a browser for web pages that need one, a helper for WhatsApp through a paired phone, and one that makes Nextcloud Talk react faster. A person who develops software with the bot can also have a container of their own to build in.

The state of the whole install is in a folder on that machine: the databases, the workspace with everybody's files, the configuration and the credentials. [About where Istota runs](deployment.md) says why the machine has to be its own.

The model is the one part that is somewhere else. Istota sends each request to the provider you chose, with the text and the files that the task needs. What that provider sees is the largest question of trust in the design, and [about models and brains](models-and-brains.md) goes into the choice.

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

**It is recorded.** Istota checks who sent the message and writes it down in the room it belongs to. In a room with several people it then decides whether the message was meant for the bot at all. Most of what people say to each other is not. [About shared rooms](shared-rooms.md) explains that decision.

**It waits its turn.** Every request becomes a task in a queue. The queue is on disk, so a restart loses nothing: a task that was interrupted starts again. Each person has workers of their own. One person's long task does not hold up another's, but a second question in the same conversation waits for the first.

**It is prepared.** The model remembers nothing between two requests. Whatever it should know has to be put in front of it each time. The daemon gathers the bot's own instructions, your memory, the part of the conversation that matters here, and the instructions of the skills that fit. It has one short line for each other skill and fetches the rest when needed. This is why a new chat still knows you, and also why the bot can overlook something you said long ago. See [about memory](memory.md) and [about skills](skills.md).

**The model works.** It reads, thinks, and uses tools: open a file, run a command, look up the calendar. The tools run in a sandbox that is made for this one task and thrown away after it. In there it sees your files and not those of other people, and neither the databases nor the passwords. When a skill needs a password, a program outside the sandbox uses it for the bot. [About Istota's security](security.md) describes the boundary and its limits.

**The answer goes out.** The daemon checks the answer, stores it and sends it where the question came from. Some things the bot wanted to change, such as a remembered fact or a health value, were only noted down during the work. They are applied now, and only if the task succeeded. If the bot has a question before it does something, the task waits for your reply.

## Work without a message

The same queue takes work that nobody typed. A scheduled job, a briefing or a goal that is due becomes a task and takes the same way. At night Istota also reads the day's conversations and writes down what is worth keeping.

Between tasks the daemon looks after the install itself: it makes backups, deletes what is past its date, and checks that the parts it relies on still answer. [About unattended work](unattended-work.md) explains why a task that nobody watches is allowed less.

## What you can leave out

Istota needs a model and a machine. The rest is your choice.

- **Nextcloud** is optional. Without it, files are in a folder on the machine and people sign in by email. With it, the bot is an ordinary user of your Nextcloud: it uses the files that you share with it, the calendars, and Talk as a chat. Nextcloud is never part of the install.
- **Each way to write to it** is optional: Talk, email, WhatsApp and SMS. Web chat is always there.
- **Each module** (feeds, health, location, money, briefings) can be off for one person or for all. Each one keeps its data in a database per person.
- **The browser**, the paired phone for WhatsApp and the development container are separate containers, started only when they are set up.

## What follows from the design

Some of its habits come from these choices.

- **An answer takes a moment to start**, because each task gathers its material and builds its sandbox first.
- **The bot can say that it did something, and you can check.** Requests, tool calls and answers are kept with the task for a while.
- **When something fails, it fails for one task.** The next one starts from the same state on disk. Only a sandbox that cannot be built stops everything, because Istota does not run tasks without it.
- **Much of what steers it is a text file.** Your memory, your jobs and your health checks are files you can read and edit without the bot.

## Read next

- [Tasks](../reference/tasks.md): each status a task can have, and what comes after it.
- [The stack](../reference/stack.md): the containers, folders and ports in detail.
- [About where Istota runs](deployment.md): the machine, and the Mac.
- [About Istota's security](security.md): what is protected from what.
- [Overview of the code](../development/internals/overview.md): the same design for somebody who is changing it.
