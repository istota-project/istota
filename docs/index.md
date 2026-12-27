# Istota

**Istota is a self-hosted personal AI operating system.** It is an assistant that runs on a server or an Apple silicon Mac of yours. You write to it in its web app, by mail, by text or in a chat program, and it answers with your files, your calendar and its own memory. It can also work on a schedule, and it keeps records of money, health, location, feeds and briefings, which have pages of their own and can be used without a model.

You choose the model: Claude, with a subscription or an API key, or another one through OpenRouter, any other OpenAI-compatible service or a model server of your own. Several people can use one install. Each has their own files, memory, credentials, records and private rooms.

> **Istota is pre-1.0 software under active development.** Interfaces, configuration and database schemas can change between releases. Read the [changelog](https://github.com/istota-project/istota/blob/main/CHANGELOG.md) before you update.

Requests from all channels go through one queue:

```text
Web chat ─────────┐
Nextcloud Talk ───┤
WhatsApp ─────────┤
SMS ──────────────┤
Email ────────────┤
TASKS.md ─────────┼──> task queue ──> prompt ──> model
CLI / REPL ───────┤                     │          ├──> skills, services
Scheduled jobs ───┤                     │          ├──> records
Briefings ────────┤                     │          └──> answer
Assignments ──────┘                     └──> memory, files, room history
```

## Explore the documentation

### New here

If you have no install yet, set one up first: [on a server](how-to/install/install-on-a-server.md), [with the Mac app](how-to/install/install-the-mac-app.md) or [on a Mac from the command line](how-to/install/install-on-a-mac-from-the-command-line.md). Read [about Istota's security](explanation/security.md) before you give it sensitive data.

Then start with these lessons, in this order.

1. [Your first conversation with Istota](tutorials/first-conversation.md)
2. [Build your first morning briefing](tutorials/first-briefing.md)
3. [Track a month of spending](tutorials/track-spending.md)

Three more lessons go further, beginning with [a script that collects data](tutorials/script-that-collects.md). If you write code, there is one on [your first skill plugin](tutorials/first-plugin.md).

### Do something

How-to guides give the steps for one job. A few from each group:

| Group | Guides |
| --- | --- |
| Install | [Check a new install](how-to/install/check-a-new-install.md), [move from the standalone install](how-to/install/move-from-the-standalone-install.md), [move from bare metal](how-to/install/move-from-bare-metal.md) |
| Operate | [Manage the stack](how-to/operate/manage-the-stack.md), [update Istota](how-to/operate/update.md), [back it up](how-to/operate/back-up-the-stack.md), [recover a lost installation](how-to/operate/recover-a-lost-installation.md) |
| Connect | [Choose a model provider](how-to/connect/choose-a-model-provider.md), [set up the bot's mailbox](how-to/connect/set-up-the-bot-mailbox.md), [connect WhatsApp](how-to/connect/connect-whatsapp-by-pairing.md), [connect a Nextcloud](how-to/connect/connect-nextcloud.md) |
| Chat | [Use web chat](how-to/chat/use-web-chat.md), [share a room](how-to/chat/share-a-room.md), [make a page or a small app](how-to/chat/make-a-small-app.md) |
| Automate | [Set a reminder](how-to/automate/set-a-reminder.md), [schedule a job](how-to/automate/schedule-a-job.md), [give Istota an assignment](how-to/automate/give-istota-an-assignment.md) |
| Records | [Import bank transactions](how-to/records/import-bank-transactions.md), [record health data](how-to/records/record-health-data.md), [read blogs, channels and newsletters in one place](how-to/records/follow-feeds.md) |
| Extend | [Find the right way](how-to/extend/index.md), [adjust a skill](how-to/extend/adjust-a-skill.md), [write a custom skill without code](how-to/extend/write-a-skill-without-code.md), [install a plugin](how-to/extend/install-a-plugin.md) |

### Look something up

Reference pages list what there is, with defaults and limits: [`config.toml`](reference/configuration/index.md), [chat commands](reference/commands.md), [the web app](reference/web-interface.md), [skills](reference/skills.md), [`CRON.md`](reference/files/cron-md.md), [`istota-stack`](reference/cli/istota-stack.md) and [the checks of `istota doctor`](reference/doctor-checks.md).

### Understand how it works

Start with [how Istota works](explanation/architecture.md), which follows a message from arrival to answer, and [where Istota runs](explanation/deployment.md), which covers the machine, the Mac and what Nextcloud adds. Other pages explain [shared rooms](explanation/shared-rooms.md), [memory](explanation/memory.md) and [unattended work](explanation/unattended-work.md).

To change Istota's own code, begin with the [development setup](development/setup.md).

## License

Istota is released under the [European Union Public Licence 1.2](https://github.com/istota-project/istota/blob/main/LICENSE) (EUPL v1.2). It permits commercial use, but modified versions distributed or provided to the public as a network service must keep their source available under the license terms.
