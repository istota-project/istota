---
sidebar_label: Memory
---

# Memory

What Istota keeps about users, rooms and groups, when a task gets it, and what is left after something is deleted. [About memory](../explanation/memory.md) explains the reasons.

## What is kept

`<bot>` is the bot's folder in the [workspace](files/workspace.md).

| Kind | What is in it | Where | Written by |
|---|---|---|---|
| User memory | How the bot should act for you | `Users/<user>/<bot>/config/USER.md` | You, and the bot when you ask or when it judges a rule to be lasting. The nightly pass only if the operator turned that on |
| Facts | Short statements: who, what, and from when to when | The database | The nightly pass, and the bot in a task |
| Dated memories | What was worth keeping from a day | `Users/<user>/memories/<date>.md` | The nightly pass |
| Playbooks | How a longer task was done. Off unless the operator turns them on | `Users/<user>/<bot>/playbooks/` | The nightly pass |
| Room notes | What the bot should know in one room | `Channels/<room>/CHANNEL.md` | Everyone in the room, and the bot when asked |
| A room's dated memories | The same as yours, for a room | `Channels/<room>/memories/<date>.md` | The nightly pass, for private rooms too |
| Group notebook | What a [group](groups.md#the-notebook) keeps together | `Groups/<group>/GROUP.md` | The members, and the bot when a member asks. For All users, admins only |
| My notes | Your notes about a shared room | `Users/<user>/<bot>/config/rooms/<room>.md` | [You](shared-rooms.md#my-notes), and the bot from your private chat |
| Skill overlays | Your additions to a skill | `Users/<user>/<bot>/config/skills/<skill>.md` | [You](files/skill-overlays.md) |
| Search index | A searchable copy of finished turns and of the files above, except the group notebook and My notes | The database | Every finished task, and once a day from the files |

The bot is told not to write passwords, account numbers, other people's data or [health values](modules/health.md) into memory. That is an instruction. Nothing checks the text.

Not covered here: conversations themselves, your files, the bot's stored values (`kv`), and the data of modules such as [health](modules/health.md), [location](modules/location.md) and [money](modules/money.md).

## What a task gets

"Memory" in this table is `USER.md`, facts, dated memories, recalled passages and playbooks.

| Task | Memory | Room and group notes |
|---|---|---|
| Your message in a private room, on WhatsApp in your own chat, or without a room | All of it | The room's notes, and the notebooks of [your groups](groups.md#where-a-group-is-used) |
| Your message by SMS | `USER.md` and overlays | The room's notes |
| Your message in a shared room or a group's room | None | The room's notes, your My notes, and the notebooks of groups that everyone there is in |
| A guest's message | None | The room's notes, and the host's My notes unless guest replies are `direct` |
| Mail from you on an email thread | All of it | The thread's notes |
| Mail from somebody else | `USER.md` and overlays, unless [you leave them out](messaging/email.md#what-somebody-elses-mail-can-reach). If you let the bot answer unknown senders, they are left out until you choose to include them | The thread's notes |
| Your scheduled job in a private room or without one | As your message, but no playbooks | The same |
| A wake of an [assignment](assignments.md) in a private room | As your message | The same |
| A job with [`reach = "public"`](files/cron-md.md#network-access) | None | None |
| A job that answers mail [as a correspondent](files/cron-md.md) | As for mail from somebody else | None |
| A command job, or a job that calls a skill directly | None. No model runs | None |
| A briefing | None | What its sources name |
| Any other task in a shared room, also your own job | None | The room's notes |
| An [incognito room](web-chat.md#incognito-rooms) | None | The room's notes |

What is not loaded in a shared room can still be asked for. There, "what do you remember about my trip?" makes the bot look in your memory, and the answer is read by everyone in the room. A guest's message cannot do that. Neither can your own SMS, unless you allowed it, mail from somebody else, a public job, or an incognito room.

The notes of a room that was ever shared, group notebooks, and passages recalled from such notes are marked as other people's text.

### How much of each

| Kind | What is loaded |
|---|---|
| `USER.md`, room notes, group notebooks | The whole file |
| Facts | Always: [the lasting ones about you](#which-facts-are-loaded). Of the others, those that share a word with the request, best first, up to [`max_knowledge_facts`](configuration/core.md#top-level-settings), 50, in all. At least half of that number is kept for them, so there can be more than 50 |
| Dated memories | Yours, of the last [`auto_load_dated_days`](configuration/memory-and-skills.md#sleep_cycle), 3. Older ones, and all those of rooms, only when the bot searches |
| Recalled passages | None, unless the operator turned on [`auto_recall`](configuration/memory-and-skills.md#memory_search). Each comes with [its day](#searching) |
| Playbooks | The three that fit best, if they are on |

`max_memory_chars` limits all of it together. It is `0`, no limit. When it is exceeded, text is cut from recalled passages first, then facts, dated memories and playbooks. `USER.md`, room notes and notebooks are never cut, so a long `USER.md` pushes the others out. With `curate_user_memory` on, your log channel says so when it passes 8 KB.

## The nightly pass

Once a night, a model reads what you and the bot said and writes down what looks lasting. It is [on by default](configuration/memory-and-skills.md#sleep_cycle), at 2:00 in your time zone for users and at 3:00 UTC for rooms.

| | For you | For each active room |
|---|---|---|
| Read | Your finished turns since the last pass that read them, in all your private rooms, with the output of your jobs and briefings | The room's finished turns |
| Left out | Shared rooms, guests' messages, mail from others and jobs that answer it as a correspondent, incognito rooms, deleted messages, the output of command and skill jobs | Incognito rooms, deleted messages, skill and command output |
| Sent to the model with it | `USER.md` and your current facts | The room's notes |
| Size | Up to 50,000 characters. On a longer day the long turns are shortened so that every turn fits. With more than about 130 long conversations, some are left out | Up to 50,000 characters, shared equally between the turns. What still does not fit is left out from the middle |
| Written | One dated file, facts, and playbooks if they are on | One dated file |

The model is the one of the install's main [brain](models.md), in the `general` role unless set otherwise. It has no tools. The pass is skipped while that model is not available, without a fallback to another one.

Each of these is written for itself. A day with facts and nothing else gets no dated file, and one fact that cannot be read does not hold back the others.

A fact is changed without asking: a new employer, home or role ends the old one.

With [`curate_user_memory`](configuration/memory-and-skills.md#sleep_cycle), which is off by default, a second call then changes `USER.md` itself. It gets `USER.md`, the dated memories of the last three days, your facts, which of them the pass has just added, replaced or ended, and the names of your skill overlays. An item that such a fact contradicts is rewritten or removed: after a move, "Lives in Lisbon" becomes "Lives in Warsaw". The call is made on a night that wrote a dated memory or changed a fact. It can add, rewrite and remove list items, add sections and remove whole ones. To a [pinned section](#usermd) it can only add. A line in your log channel says how many of each.

### Turning it off

| Who | How | Effect |
|---|---|---|
| The operator | `enabled = false` in `[sleep_cycle]` and in `[channel_sleep_cycle]` | For the whole install. Nothing new is written, and dated memories are no longer loaded into prompts. What exists is kept |
| You | There is no switch for one user. Use an [incognito room](web-chat.md#incognito-rooms), or delete the message before the night | For that conversation |

## USER.md

The file is Markdown. The nightly pass works on list items under `## ` headings and does not change paragraphs, except when it removes a whole section.

A `## ` heading that ends in `<!-- pinned -->` keeps its section:

```markdown
## The desk <!-- pinned -->
- Answer mail sent to the shared address within a working day.

### Escalation
- Anything about billing goes to the account owner.
```

The nightly pass can add an item to a pinned section. It cannot rewrite or remove anything in it. You can, and so can the bot when you ask.

A pin ends at the next `## ` heading, so use `### ` inside. A `### ` heading of its own protects nothing. Two sections with the same name are treated as one.

## Facts

| Kind of fact | Examples | What happens |
|---|---|---|
| One value at a time | Employer, home, role | A new value ends the old one. A value that began before the current one is kept as history |
| Events | Bought, got rid of, finished, travelled to, interested in | End by themselves after 90 days, unless the fact has an end date. Said again, they last up to 90 days from then |
| Decisions | Decided | Stay |
| Stays and visits | Staying in, visiting | Kept beside the lasting ones |
| Everything else | Allergies, family, languages, tools, status notes | Several at a time |

A fact that ended is loaded only as one that is no longer true, and is kept. The bot finds it when it looks at the history of a person or thing. A deleted fact is gone from there too.

### Which facts are loaded

Lasting facts about you are in every request that gets your memory: home, employer, role, family, allergies, conditions, languages, where you were born and grew up, citizenship, preferences, and where you are staying or visiting. A stay that nobody mentioned for 30 days, or a visit for 14, is no longer one of them.

Every other fact has to share a word with your request, in the person or thing it is about or in what it says. Case and accents make no difference, and common English words such as "the" or "new", numbers of one or two digits, years and your own user name do not count. A word that few facts have counts for more. Of two that fit as well, the one said more recently comes first.

Each fact is shown to the bot with its number and its dates:

```
- [#12] alice lives_in warsaw (since 2026-12-01, confirmed 2026-12-20)
- [#31] bob lives_in lisbon (until 2027-03-01, confirmed 2026-11-02)
- [#58] bob lives_in porto (from 2027-03-01, confirmed 2026-12-14)
```

`confirmed` is the day the fact was last said. It reads `not confirmed since` when that was long ago: 14 to 120 days for things that change, such as projects and status notes, and 180 for most others. A lasting fact, such as your home, never gets it.

The bot is told that what you say now comes first, then the fact confirmed last, then older passages. It is also told how many stored facts it does not see. Up to five facts that ended in the last 180 days are listed as no longer true, with what replaced them, when your request or a recalled passage mentions them.

### How facts change

The same fact is stored once, with the date it was last said. What happens to a fact that is only close to a stored one depends on who writes it:

- In a conversation, the bot is shown the stored fact before anything is written, and says whether the new one replaces it or both are true.
- At night the bot sees your current facts. It can replace one with the new fact, and otherwise both are stored.

Either way a fact that was replaced is kept as history and points to the one that took its place.

The nightly pass also ends facts that the day's conversations show to be over, and renews the date of one you said again. It is held to these limits:

- A fact the bot stored during a conversation is ended or replaced only because of something you wrote, not because of a briefing or a scheduled job. A fact from an earlier night can end because of either.
- At most 20 facts end in one night.
- Each change is in the record of changes with the task it came from, and so is each one that was refused, with the reason.

At night, a start or end that cannot be read as a date is left out, and the fact is stored without it. In a conversation the bot is told, and gives a date.

### The review of old facts

A fact that reads [`not confirmed since`](#which-facts-are-loaded) stays stored until somebody ends it. With [`review_facts`](configuration/memory-and-skills.md#sleep_cycle), which is off by default, a model looks at such facts after the nightly pass. It gets up to 60 of them, the oldest first, each with up to two later passages from your own dated memories and conversations, and your other current facts. It proposes to end the ones that are finished, contradicted by something newer, or about a date that has passed.

| Rule | |
|---|---|
| When | Once in seven days, and every night while 60 or more are waiting. Without such a fact, no call is made |
| What may end | Facts that a nightly pass wrote down, at most 30 in one review |
| What may not | Facts the bot stored during a conversation, and stays and visits. They are named as "to check" |
| How it is kept | As history, with the reason in the record of changes, and with the fact that took its place if there is one |
| A fact that stays | Is looked at again after 30 days at the earliest |

A line in your log channel says how many facts ended, and gives the numbers of those to check. It does not quote them. No line is posted when nothing was found.

The operator can go through all old facts of a user at once, and read what would end before it does, with [`istota memory review-facts`](cli/istota.md#memory-review-facts). It works with `review_facts` on or off.

## Searching

The bot searches the index when it thinks an earlier conversation matters, or when you ask. `!search` and the [search dialog](search.md) use it too. The dialog shows files and notes, not passages of conversations.

| Entry | Added | Refreshed or removed |
|---|---|---|
| A turn | When its task succeeds. Not for incognito rooms, guests' messages, silent jobs, and command and skill jobs. A turn is also found by others in its room; mail from somebody else is added for the thread alone | With the message or the room, when you [delete it in web chat](web-chat.md#what-deleting-removes) |
| `USER.md`, room notes | Once a day | Once a day, also when the file was deleted |
| A dated file | The night it is written | Once a day, also when the file was deleted |
| A playbook | The night it is written | Within a day, while playbooks are on |
| An overlay | Every six hours | The same |

What the bot finds shows the day it is from: when the turn ended, or the day in a dated file's name, also when the file was changed or indexed again later. `USER.md`, room notes, playbooks and overlays have no day. A file that you had the bot index with `memory_search index file` has the day it was indexed.

Meaning is compared with a small model that runs on the server. Without it, search finds words only, and `istota doctor` says so under `memory.vector_search`.

## After something is deleted

| What you delete | No longer loaded | Still found by search | Can come back | Other copies |
|---|---|---|---|---|
| A line in `USER.md` | From the next task on | For up to a day | From the conversation, in the next nightly pass, as a fact or a dated memory. In `USER.md` itself only with `curate_user_memory` | If the bot changed it: the changed line, in a log in the database that has no end date |
| A fact | From the next task on | No | From a conversation or a stored text that says it again | The record of changes, for [365 days](configuration/memory-and-skills.md#sleep_cycle). The bot can read it |
| A dated memory of yours | From the next task on | For up to a day, or until you have it [indexed again](../how-to/records/correct-what-istota-remembers.md#correct-a-dated-memory) | No. A pass does not read a turn twice | Facts from the same day |
| A line in room notes | From the next task in the room | For up to a day | No | |
| A dated memory of a room | It never was | For up to a day, in that room | No | |
| A group notebook's line | From the next task on | It never was | No | The group's record of changes |
| A playbook | Within a day | Within a day | When a similar task succeeds again | |
| An addition to a skill | From the next task on | Up to six hours | No | |
| A message, in web chat | At once | No | No | [What deleting removes](web-chat.md#what-deleting-removes) |
| A room | At once | No | No | [The same](web-chat.md#what-deleting-removes). What the nightly pass wrote down from it for a member: dated memories, facts and playbooks |

A file is taken as deleted only while the workspace can be reached. If its mount is gone, search keeps the entries until it is back. A file you had the bot index with `memory_search index file` outside `memories` is not checked: its text stays in search until its entry gets too old.

An older release left the turns of a deleted room in search. They are removed once a day, except turns that only a member's own part of the index still has. Nothing tells those from any other old conversation, and they stay until they get too old.

"Too old" is `memory_retention_days` of [the user's](configuration/memory-and-skills.md#sleep_cycle) or [the room's](configuration/memory-and-skills.md#channel_sleep_cycle) setting. **It is `0` by default, and then nothing gets too old.** With a number, dated files and the entries for turns and dated files are deleted after that many days, counted from the day each is from. The entries of a dated file go together with it. `USER.md`, room notes and facts are not. A turn in a room is kept for its author and for the room by the setting of each, so one can still find it when it is too old for the other.

The database file does not get smaller when entries go. [`istota-stack compact`](cli/istota-stack.md#compact) gives the space back.

Also left, whatever you delete:

- tasks with their log for 7 days, and transcripts of the native brain for 14, unless set otherwise. Behind a traffic finding both [stay longer](web-chat.md#what-deleting-removes)
- [backups](backups.md) of the database, which hold facts, the index and conversations. Istota makes no backup of the workspace's files. The operator, or your Nextcloud, may
- what a model provider received with earlier requests, under its own rules
- anything the bot wrote elsewhere: a file, a mail, a calendar event

## Who can read it

| Who | What |
|---|---|
| You | All of yours |
| Other users | Nothing of yours, except what the bot says in a shared room |
| The bot of an admin, where the files are in Nextcloud | [Can list and share the files of every user](nextcloud.md), `USER.md` and dated memories included |
| Everyone in a room | Its notes. In a private room that is you |
| Members of a group | Its notebook, future members too |
| Admins, in the web UI | The logs of all tasks, which can quote memory |
| Whoever runs the server | Everything. Workspace files and the database are not encrypted against them. Backups are, with a key that is on the server |
| The admins of the Nextcloud, where it holds the workspace | The files: `USER.md`, dated memories, playbooks, notes |
| The model provider | What a prompt carries, and what the nightly pass sends |

## Used by

- [How to correct what Istota remembers](../how-to/records/correct-what-istota-remembers.md)
- [About memory](../explanation/memory.md)
- [Memory and skill settings](configuration/memory-and-skills.md)
