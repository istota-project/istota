---
sidebar_label: Chat commands
---

# Commands

A message that starts with `!` and the name of a command is carried out at once, without the model. Commands work in Nextcloud Talk, web chat, WhatsApp and, [in part](#by-sms), SMS. The answer goes into the same room. In a WhatsApp group, a command acts on the group and is answered in your own chat with the bot.

In the [`istota repl`](cli/istota.md#interactive-repl) session only `!stop` and `!confirm`, with its other spellings, are commands.

## Available commands

| Command | What it does |
|---|---|
| `!help` | Lists the commands |
| `!stop [#ID]` | [Stops](../how-to/chat/steer-stop-or-retry-a-task.md) your task in this room, running or waiting, or the one with this id |
| `!steer TEXT` | Sends a note to the running task. Also `!inject` |
| `!retry [#ID]` | Runs a failed or stopped task again from the start |
| `!resume [#ID]` | Runs it again from where it stopped |
| `!confirm [#ID] [no\|trust]` | Answers a held task: yes, no, or yes and trust the sender. Also `!yes`, `!y`, `!approve`, `!no`, `!n`, `!decline`, `!reject` |
| `!status` | Shows your running and waiting tasks. Admins also see the system |
| `!more #ID` | Shows what a finished task did, step by step |
| `!usage` | Shows [tokens and plan limits](#usage-and-plan-limits). Also `!limits` |
| `!models` | Lists the model aliases and the models you can pick |
| `!models all PROVIDER` | Lists everything a provider has. Admins only |
| `!room` | Shows the room's [model, effort, provider](#room-model-default) and brain |
| `!room model ALIAS`, `!room effort LEVEL` | Set them for the room. `default` clears |
| `!room provider ID` | Sets the provider of a room on the native brain. Admins only |
| `!room host` | Takes over a shared room whose host has left |
| `!room guests [off\|held\|direct]` | Shows or sets how guests are answered |
| `!room speak [mention\|classifier\|off\|default]` | Shows or sets [when the bot answers](shared-rooms.md#when-a-message-is-answered) what nobody addressed to it |
| `!room disposition [reserved\|friendly\|default]` | Shows or sets how ready it is to do so |
| `!room group [ID\|none]` | Shows or sets the [group](groups.md#where-a-group-is-used) of the room |
| `!room managed [on\|off]` | Shows who runs a Talk or WhatsApp room, [hands it to its group](groups.md#handing-a-room-over), or gives it back |
| `!room notes [ROOM]` | Lists your shared rooms, or shows [your notes](shared-rooms.md#my-notes) on one, by name or number |
| `!room deleted [on N]` | Lists your email threads and WhatsApp groups that are [switched off and whose room you deleted](shared-rooms.md#while-the-bot-is-off), or switches one on |
| `!brain` | Shows which [brain](#room-brain) the room runs on, and why |
| `!brain KIND`, `!brain default` | Sets it for the room, or clears it. Admins only |
| `!memory user` | Shows your `USER.md` |
| `!memory channel` | Shows the room's `CHANNEL.md` |
| `!memory facts [NAME]` | Shows stored facts with their numbers and dates, or those about one person or thing. With more than 20, only the names |
| `!search QUERY` | [Searches](#search) your conversations and memory |
| `!export [markdown\|text]` | [Saves the conversation](../how-to/chat/export-a-conversation.md) in your files |
| `!cron` | Lists your scheduled jobs |
| `!cron enable NAME`, `!cron disable NAME` | Turns one on or off |
| `!skills [NAME]` | Lists the skills, or shows one |
| `!trust [ADDRESS]` | Lists the [mail addresses you trust](#trust), or adds one |
| `!untrust ADDRESS` | Removes one |
| `!flagged` | Lists [senders of suspicious mail](#flagged-senders) |
| `!unflag ADDRESS` | Clears one |
| `!drafts` | Lists your mail that [waits for approval](#drafts) |
| `!drafts send [ID]`, `!drafts discard [ID]` | Sends or deletes one |
| `!relay reply ID TEXT` | Answers a [question from another user](relay.md) with exactly this text |
| `!relay list`, `!relay show ID` | Lists your questions, or shows one |
| `!relay cancel ID` | Closes an open question, yours or one that was put to you |
| `!relay block USER`, `!relay unblock USER`, `!relay blocked` | Stop questions from a user, allow them again, or list whom you blocked. Blocking closes their open questions |
| `!whatsapp` | Says whether your WhatsApp number is linked or [on hold](messaging/whatsapp.md#a-number-on-another-phone) |
| `!whatsapp confirm` | Confirms a number on hold. Not from WhatsApp itself, where the code from the mail does it |
| `!arr search film\|show\|album TITLE` | Looks a title up in the [media services](servarr.md#the-arr-command) |
| `!arr add film\|show\|album ID [MONITOR]` | Requests one, by its TMDB, TVDB or MusicBrainz id, or by its number in your last search in the room |

`!<bot name> off` and `!<bot name> on`, such as `!istota off`, [switch the bot off and on](../how-to/chat/switch-istota-off-in-a-room.md) in a shared room. The name is in small letters without spaces, and the message holds nothing else. Anyone in the room can send it, guests too.

`!model` at the start of a message is not a command but a [prefix](#model-override-prefix).

## By SMS

A phone number is weak proof of who writes, so a text can show and stop things but not start or release much.

| Command | By SMS |
|---|---|
| `!memory`, `!search`, `!export`, `!trust`, `!flagged`, `!unflag`, `!arr`, `!retry`, `!resume`, `!whatsapp` | Refused |
| `!room`, `!brain` | Show only |
| `!cron` | `disable` only |
| `!drafts` | `discard` only |
| `!relay` | All but `show` and `unblock` |
| `!stop`, `!more` | For tasks of this chat |
| `!steer` | For a task that a text in this chat started, and not for a scheduled job |
| `!confirm` | For questions that were asked in this chat. Some can only be declined there, and `trust` is refused |
| `!status` | Shows this chat's tasks only |
| The others | As anywhere |

## Usage and plan limits

`!usage` shows tokens, how much came from the cache, and cost, for the last 24 hours and the last 30 days. An admin sees the whole install, and everyone else their own. Admins get two more parts:

| Part | Shows |
|---|---|
| By brain | The 30 days for each brain |
| Claude Code subscription | How much of the plan is used in each of its periods, and when each starts again, in your time zone. It is there when a reading is, whichever brain is the default |

A cost is shown only for money that was charged. On a subscription there is none, so the plan's limits say what is left. The numbers can be up to half an hour old, and the last line says how old. `Extra usage:` is there when the account pays for use beyond the plan. See [Token usage and cost](usage.md#what-a-cost-is).

## Room model default

The room's model and effort hold for everyone in the room and on every channel of it. What a message asks for with `!model` goes first, then the room, then the install.

`!room provider` shows the provider and which others there are. Only an admin changes it, because it decides whose key pays. The room keeps its model if the new provider has it, and otherwise goes to that provider's default model. Without one, the change is refused. An admin can set both with `!room model PROVIDER/MODEL`. See [Models and providers](models.md#what-decides-the-model) and [How to choose a model for a room](../how-to/chat/choose-a-model-for-a-room.md).

## Shared rooms

In a room with several people, where the [reference on shared rooms](shared-rooms.md) has the rules:

- `!room model`, `!room effort`, `!room guests`, `!room speak`, `!room disposition`, `!room group` and `!brain` can be changed by the host only, and `!brain` only by a host who is an admin. In a room that a group runs, that is the group's owners who are in it, while any is. The others can look.
- `!room managed on` offers the room to the group it is linked to, or accepts the offer. `!room managed off` gives it back, or withdraws the offer. In a WhatsApp group the answer goes to your private chat. The group's owners who are in the room get a notification of the offer.
- `!room host` makes you the host of a room that has none. A host who is present stays. While an owner of the group that runs a room is there, only an owner can be its host.
- `!stop`, `!steer`, `!retry`, `!resume` and `!confirm` are for your own tasks. An admin can also stop, retry, resume and look at (`!more`) another user's task by its id. `!more` then shows that approval was asked for, not the question. In the room of a group they are not in, they can only stop it. A guest's commands are ignored.
- `!stop` with an id works from any room. In a shared room, the answer to it names a task of another room, or one from before somebody joined, only by its id. The same goes for an incognito room, for a task of one, and for a task in the room of a group that you or its author are not in.
- `!retry` and `!resume` answer into the room the task was asked in, so they are refused for a room its author has left and for one where the bot is switched off. A guest's request that the host runs again keeps the reach of a guest.

These are about you and not about the room, so in a shared room, a group's room and an incognito room they answer only that you should use your private chat: `!confirm`, `!status`, `!usage`, `!memory user`, `!memory facts`, the list of `!cron`, `!search`, the list of `!trust`, `!drafts`, `!flagged`, `!unflag`, `!whatsapp`, `!room notes` and `!room deleted`. `!more`, `!retry` and `!resume` reach a task of another room, or one from before somebody joined, only from there. Every `!relay` command needs a private chat that Istota has verified.

What the values mean: [`!room guests`](shared-rooms.md#guest-replies), [`!room speak`](shared-rooms.md#reply-modes) and [`!room disposition`](shared-rooms.md#disposition). Who can do what is in [Shared rooms](shared-rooms.md#who-can-change-what).

`!room share` and `!room unshare` no longer exist, and say so.

## Room brain

`!brain` says which brain the room runs on, what decided it, and what happens when that brain is not available. `!brain KIND` offers what the operator listed in [`[brain] room_selectable`](configuration/models-and-brain.md#brain), which is empty to begin with.

It holds for everyone's messages in the room, on Talk, web chat and by phone. It does not hold for mail in the room or for scheduled work that posts there. A job has [`brain` in `CRON.md`](files/cron-md.md#fields).

- **A room with a brain of its own has no backup.** When that brain is not available, a message fails and says why. `!brain default` brings the backup back.
- A brain that names models differently clears the room's model. The answer says so.

The web room settings have the same choice.

## Model override prefix

```
!model ALIAS[:EFFORT] PROMPT
```

Runs one message on another model, on Talk and web chat. `ALIAS` is a name that `!models` lists, or a model's whole name. `EFFORT` is `low`, `medium`, `high`, `xhigh` or `max`, as in `!model opus:high check this proof`. An unknown name is answered with help, and no task is started.

## Trust

`!trust` adds an address to one list with two effects: mail **from** it is answered without asking you, and mail **to** it is sent without your approval under the policy `untrusted`. `!untrust` takes both back. See [what trusting a sender means](messaging/email.md#the-trusted-list).

## Flagged senders

Istota notes the sender of mail that looks like an attempt to give it orders. After enough of those, mail from that address waits for you, even when a pattern in your trust list matches it. An address that you trusted by name does not wait. See [flagged senders](messaging/email.md#flagged-senders).

`!flagged` shows how often, when last, why, and whether mail from the address waits now. `!unflag` clears the address. Mail that already waits still needs an answer, and an answer with `!confirm` clears nothing.

## Drafts

Mail to somebody you did not approve [waits as a draft](messaging/email.md#which-outgoing-mail-waits). `!drafts` lists the drafts with their ids and recipients, and hidden recipients (Bcc) as a number. Without an id, `send` and `discard` work when exactly one draft waits.

A draft whose sending was interrupted is not listed, because nobody can tell whether it went out. The web UI shows it, with a Dismiss button that closes it without sending. Web chat also shows drafts as cards: see [answering a held draft](messaging/email.md#held-drafts).

## Search

`!search` looks in the conversations of this room and in your memory, and on Talk also in Talk's own search. Messages from a room where the bot is [switched off](shared-rooms.md#while-the-bot-is-off) are left out of Talk's results. A message with a one-use link, such as a held mail notice, is shown as a fixed text without the link.

| Option | Effect |
|---|---|
| `--all` | Every room of yours |
| `--room TOKEN` | One room |
| `--memories` | Memory only |
| `--since YYYY-MM-DD` | From this day on |
| `--week` | The last seven days |

## Used by

- [How to steer, stop or retry a task](../how-to/chat/steer-stop-or-retry-a-task.md)
- [How to choose a model for a room](../how-to/chat/choose-a-model-for-a-room.md)
- [How to export a conversation](../how-to/chat/export-a-conversation.md)
