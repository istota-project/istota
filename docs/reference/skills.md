---
sidebar_label: Skills
---

# Skills

The skills that Istota ships with, who can use each, and what loads it. What a skill is, and why the bot reads most of them only when it needs them, is in [About skills](../explanation/skills.md).

An install can have custom skills too: [plugins](plugin-packages.md), and skills of the operator's own. `!skills` lists what you have.

## The skills

- **Who**: "Admins" are skills that others are not offered. "With `develop`" are for users an admin [lets write code](../how-to/operate/manage-users.md#let-the-bot-write-code-for-a-user), and for admins.
- **Loaded at once**: "Always" is with every task. A name in code is a [type of task](files/cron-md.md), or an ending of an attached file. For all others, the bot loads the skill when it needs it.
- **Needs**: without it, the skill is not offered to anyone. For `contacts` and `gitea`, this is decided for each user.

| Skill | For | Who | Loaded at once | Needs |
|---|---|---|---|---|
| `assignment` | [Assignments](assignments.md): goals the bot works on over days | Admins | `assignment` | |
| `bookmarks` | Searching and managing your bookmarks in Karakeep | Everyone | | |
| `briefing` | How a briefing is written | Everyone | `briefing` | |
| `briefings` | The contents and sources of your [briefings](briefings.md), and their archive | Everyone | | |
| `briefings_config` | The schedule of your briefings, and those of your groups. Shared content, for admins | Everyone | | |
| `browse` | Reading and using websites in a browser | Everyone | `group_briefing_research`, `shared_block_research` | The browser |
| `calendar` | Your calendars | Everyone | `briefing` | |
| `code_review` | A review of a change to code, by a second model | With `develop` | | |
| `commit` | How a commit message is written, and what must not be in one | Everyone | | |
| `contacts` | [Contacts](contacts.md) in Nextcloud and Google | Everyone | | Nextcloud contacts, or Google with contacts allowed |
| `devbox` | A Linux container of your own, for programs the sandbox does not have | Everyone | | Devboxes |
| `developer` | [Work on repositories](#repositories) | With `develop` | | |
| `editing` | Changing a text somebody else wrote, and keeping it theirs | Everyone | | |
| `email` | Reading and sending [mail](messaging/email.md), from the bot's mailbox and your own accounts | Everyone | `email`, `signup` | |
| `feeds` | Your [feeds](modules/feeds.md) | Everyone | | |
| `files` | Files in your workspace | Everyone | Always | |
| `gitea` | Pull requests, issues and CI on [Gitea and Forgejo](#repositories) | With `develop` | | A Gitea or Forgejo account, or `gitea_url` |
| `google_workspace` | Drive, Gmail, Docs, Sheets, Calendar and Chat, with [your Google account](google-workspace.md) | Everyone | | |
| `health` | Your [health records](modules/health.md) | Everyone | | |
| `heartbeat` | Setting up [health checks](files/heartbeat-md.md) in `HEARTBEAT.md` | Everyone | | |
| `kv` | Small values the bot keeps between tasks | Everyone | Always | |
| `location` | Your [places and visits](modules/location.md), and sharing where you are | Everyone | | |
| `markets` | Market prices | Everyone | `briefing` | |
| `memory` | Changing `USER.md`, room notes and [facts](memory.md) | Everyone | Always | |
| `memory_search` | Searching earlier conversations and memories | Everyone | Always | |
| `money` | [Accounts](modules/money.md), invoices, taxes and your portfolio | Everyone | | |
| `network_access` | Asking an administrator to let your chats reach one more site, after you agree | Everyone | | |
| `nextcloud` | Users, groups and shares in [Nextcloud](nextcloud.md) | Everyone | | A Nextcloud |
| `notes` | How notes are named and where they go | Everyone | | |
| `ntfy` | A push message to your [ntfy](configuration/messaging.md#ntfy-push-notifications) | Everyone | | |
| `relay` | [Asking another user](relay.md) something, usually after you approve it | Everyone | | |
| `relics` | Pages, documents, dashboards and small apps made for you, each at its own address | Everyone | | The web app, Relics |
| `reminders` | Reminders, by way of [`CRON.md`](files/cron-md.md) | Everyone | | |
| `room` | In a [shared room](shared-rooms.md): sharing where you are, and writing to you privately | Everyone | | |
| `rooms` | Which rooms you are in, and how to deliver to one | Everyone | | |
| `schedules` | [Scheduled jobs](files/cron-md.md) | Everyone | | |
| `scripts` | Making scripts and using them again | Everyone | Always | |
| `sensitive_actions` | What the bot must ask you about first | Everyone | Always | |
| `servarr` | [Films, shows and music](servarr.md): requests and downloads. Everything for admins, requests for those the operator listed | Everyone | | A media app |
| `shares` | Folders that [other servers share](sharing.md) with Istota | Everyone | | |
| `skills` | Loading the other skills, and reading your additions to them | Everyone | Always | |
| `spec` | Writing plans for software, and keeping track of them | Everyone | | |
| `tasks` | The bot's own tasks: their state, their record, and starting new ones | Admins | | |
| `todos` | The format of to-do files | Everyone | | |
| `transcribe` | Text in pictures, in your [document languages](languages.md#document-languages) or one you name | Everyone | `png`, `jpg`, `jpeg`, `gif`, `webp`, `bmp`, `tiff`, `tif`, `heic`, `heif` | |
| `untrusted_input` | How the bot reads what somebody else wrote | Everyone | | |
| `usage` | [Tokens and cost](usage.md) | Everyone | | |
| `wallet` | [Buying something](wallet.md) with a card, after you approve it or within limits you set | Everyone | | |
| `webui` | Links to the pages of the web app | Everyone | | The web app |
| `whatsapp` | An extra message to your own [WhatsApp](messaging/whatsapp.md) | Everyone | | WhatsApp |
| `whisper` | Text of recordings | Everyone | `mp3`, `wav`, `ogg`, `flac`, `m4a`, `opus`, `webm`, `weba`, `mp4`, `aac`, `wma` | |
| `wordpress` | [WordPress sites](wordpress.md) | Everyone | | |
| `writing` | How the bot writes, in every reply and every text | Everyone | Always | |

A skill that is offered may still have nothing to work with. `bookmarks`, for one, says that no Karakeep is connected until you enter your access in the web app's settings. A Karakeep on a private address also needs a `bookmarks` grant from the operator in [`[private_hosts]`](configuration/core.md#private_hosts).

### What a skill needs

| Need | Set up with |
|---|---|
| The browser | [`[browser]`](configuration/core.md#browser) |
| Devboxes | [`[devbox]`](configuration/integrations.md#devbox) |
| A Nextcloud | [`[nextcloud]`](configuration/integrations.md#nextcloud) |
| A media app | [`[servarr.apps.<app>]`](configuration/integrations.md#servarrappsapp), for one app or more |
| The web app | [`[web]`](configuration/core.md#web) turned on, and a public address under [`[site]`](configuration/core.md#site) |
| Relics | [`[relics]`](configuration/core.md#relics), which is on unless you turn it off |
| WhatsApp | [`[whatsapp]`](configuration/messaging.md#whatsapp) |

`calendar`, `contacts`, `email`, `markets`, `transcribe` and `whisper` need Python libraries too. The stack's image has them all. A checkout may not.

### Skills that come with others

When the first is loaded, so are the others.

| Skill | Comes with |
|---|---|
| `briefing` | `writing` |
| `developer` | `commit`, `code_review`, `untrusted_input` |
| `spec` | `notes`, `files` |
| `transcribe` | `notes`, `untrusted_input` |
| `nextcloud`, `relay`, `wallet`, `whatsapp` | `sensitive_actions`, `untrusted_input` |
| `ntfy` | `sensitive_actions` |
| `bookmarks`, `briefings`, `browse`, `calendar`, `code_review`, `contacts`, `email`, `feeds`, `room`, `rooms`, `servarr`, `shares`, `tasks`, `whisper`, `wordpress` | `untrusted_input` |

`untrusted_input` is also loaded whenever the bot can fetch web pages, and with the results of a scheduled job's precheck. `briefing` keeps `email` out.

### Skills with limits

| Where | Skills |
|---|---|
| A guest's message in a shared room may use only | `editing`, `room`, `sensitive_actions`, `untrusted_input`, `writing` |
| A scheduled job with [limited network access](files/cron-md.md#network-access) needs your approval for | `browse`, `devbox`, `google_workspace`, `nextcloud`, `relay`, `servarr`, `shares`, `wordpress`, and every plugin |

What each may do in a shared room beyond that is in [Shared rooms](shared-rooms.md#what-a-task-can-reach).

## What is loaded

| Order | Loaded at once |
|---|---|
| 1 | The skills marked "Always" |
| 2 | Those for this type of task |
| 3 | Those for the attached files |
| 4 | Those that the last two tasks of the conversation used, if they were in the last 30 minutes, and those of the message you reply to. In chat, mail, SMS and WhatsApp |
| 5 | The ones that come with these |

All others that the user may have are in the prompt as a list of names, with one line about each. The bot loads the text of one with `istota-skill skills show <name>`. The words that `!skills` shows as `keywords` choose nothing.

The log has two lines for each task, with what was loaded and why:

```
pass1_selection count=9: files(always_include), kv(always_include), …
skills: eager=9 menu=36
```

## Switching skills off

| For | How |
|---|---|
| Yourself | Settings > Preferences > Disabled skills |
| One user | Admin > Users > the user > Disabled skills, or [`istota user ensure --disabled-skill NAME`](cli/istota.md) |
| Everyone | [`disabled_skills`](configuration/core.md#top-level-settings) in `config.toml` |

A skill that is off in one place is off, whatever the others say. The bot is then no longer offered it, not even by a type of task or a file.

**This is a choice of what the bot is offered, and not an access rule.** To keep the bot out of a service, take its credential away, or turn the service off.

## Which version is used

If several have the same name, the last one counts:

| Order | Where | |
|---|---|---|
| 1 | Shipped with Istota | |
| 2 | A [plugin](plugin-packages.md) | Never in place of a shipped one. It is refused instead |
| 3 | The operator's, `<skills_dir>/<name>/skill.md` | Replaces the whole skill for everyone. Updates to the shipped one no longer arrive. A name that no other skill has adds a new skill, which is only text |

[A user's additions](files/skill-overlays.md) come on top of whichever it is.

[`skills_dir`](configuration/core.md#top-level-settings) is `config/skills`, seen from where Istota runs. On the stack that is inside the image, where nothing can be added. To use a folder of your own there, copy the image's whole `config/` folder, since the prompt texts such as `emissaries.md` are looked for beside `skills_dir`. Those copies then no longer change with updates.

After an update that changed a shipped skill, the bot gets a short note on what is new, once, with your next message. Plugins and your additions are not part of it.

## Finding out what you have

| Command | Shows |
|---|---|
| `!skills` | The skills you can use, those that are not available, and those switched off |
| `!skills NAME` | One skill: what it is for, its status, who may use it, and the plugin it comes from |
| `istota-skill skills list` | The same for the bot, as JSON, with the `origin` of each |
| `istota-skill skills show NAME` | The instructions of a skill, with your additions |

What a skill can do is in its instructions. Ask the bot: "What can you do with the money skill?"

## Repositories

`developer` is for Git repositories on GitLab, GitHub, Gitea and Forgejo. It needs [`[developer]`](configuration/integrations.md#developer) with `repos_dir`, and the permission `develop`, which admins have and [give to others](../how-to/operate/manage-users.md#let-the-bot-write-code-for-a-user). Each user has repositories of their own on the server, and no other user's tasks see them. A task works with the [Git account](../how-to/connect/connect-a-git-account.md) of the user it runs for, and without one it reads public repositories only.

| | |
|---|---|
| Clones | `istota-dev` makes the bot's clones and worktrees, prints files from the remote, and checks a repository before a push. It adds no rights. A repository with a credential in its Git configuration is refused, with exit status 3 and the name of the setting |
| `gh`, `glab` and `tea` | The real programs, behind a check that refuses some commands and passes the token along. Refused is what deletes or changes a project as a whole. It is there against accidents. [Two settings](configuration/integrations.md#developer) change the list |
| Token | GitLab: `api`. GitHub: `repo`. Gitea and Forgejo: `repository` and `issue`, each with "Read and write". With less, the commands of the forge fail |
| Reviewer | The one you name in the request, else the one of your Git account |
| Review | When you ask for one, or your [workflow](../how-to/extend/set-your-developer-workflow.md) does. A second model reads the change and what surrounds it. It says what it is sure of and what not. Without a review, a merge request still opens, and says that there was none |

`spec` keeps its plans in `Specs/` in your notes folder, or in that of a project, in `Drafts`, `Active` and `Done`.

## Used by

- [How to adjust a skill](../how-to/extend/adjust-a-skill.md)
- [How to write a skill without code](../how-to/extend/write-a-skill-without-code.md)
- [How to install a plugin](../how-to/extend/install-a-plugin.md)
- [How to set your developer workflow](../how-to/extend/set-your-developer-workflow.md)
