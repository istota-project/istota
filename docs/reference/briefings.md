---
sidebar_label: Briefings
---

# Briefings

A briefing is a text that Istota writes and sends on a schedule. It belongs to one user, or to a [group](groups.md), which gets one common text. The commands are in the [command line reference](cli/istota.md#briefings), the settings of the install under [`[briefings]`](configuration/scheduler.md#briefings).

## Personal and group briefings

| | Personal | Group |
|---|---|---|
| Written by | Its user | The group's current owners. For All users, the admins |
| Made from | Blocks | Instructions, with web research if wanted, or blocks |
| Time zone | The user's | Its own |
| Delivery | [Any of the user's destinations](delivery-routing.md), several at once in `istota briefings` or from chat | One way for all: In app, Email, Talk or ntfy |
| Runs at once | No | Preview, and Generate now once it is enabled |
| Past editions | In the user's archive. The user can delete them | Read by every member, also those from before they joined. Nobody deletes them |
| Needs the Briefings [module](configuration/modules-and-users.md) | Yes | No for reading in Groups. A member who has it off gets no copies |

The name is made from the title and is what the commands use. `USER.md`, memories and the bot's persona are not used in either.

## Blocks

| Setting | Values | Meaning |
|---|---|---|
| Title | Text | The heading |
| Sources | One or more | [What is read](#sources). A source that is switched off is kept and not read. In a group it has to be removed |
| Width | Automatic, Wide, Full width | How much of the page it takes: one column, two, or all. On a phone each has one |
| Format | Summarized, As is | The model writes it, or the text is taken as it is. The command line calls these `synthesis` and `structured` |
| Instructions | Text | What the model is told about this block, `--directive` on the command line. In a group, a block that is shown as is has none, since no model reads it. The same goes for the next two |
| Story count | Number | How many stories to choose |
| Tone | Text | How to write |

The model gets everything that was read and has no tools. It cannot fetch anything more.

A block without content is left out. If no block has any, the run fails, nothing is sent, and it is tried again as [a failed task](files/cron-md.md) is. If some sources failed, the block has a warning sign in the web app. Point at it or tap it to see which sources and why. A source that was read and had nothing new, such as no newsletters since the last edition, gives no warning. The mail has no such note.

Changes are for future editions. An edition keeps its titles, order and widths.

## Presets

What Add block offers. Each is a block to start from.

| Preset | Id | Needs |
|---|---|---|
| News from feeds | `feeds` | The Feeds module and a subscription |
| News from websites | `websites` | The browser |
| Newsletters | `newsletters` | Email |
| My email | `my_email` | A mailbox that you may use |
| Calendar | `calendar` | |
| Markets | `markets` | |
| Tasks | `tasks` | A file that you name |
| Notes | `notes` | A file that you name |
| Reminder | `reminder` | A file that you name |
| Shared content | `shared` | A shared block |
| Custom | `custom` | |

## Sources

| Kind | Reads | Settings |
|---|---|---|
| `rss` | New entries of a feed or a category, from the last 12 hours unless set. If the feed is gone, nothing | Feed or category, Max entries (10), Unread only |
| `email` | Newsletters sent to the [shared address](messaging/email.md#the-shared-address). An admin's own briefing also reads mail to the bot's address that belongs to no user | All of them or chosen senders, and how many hours back, up to 720 |
| `my_email` | One mailbox of the user: mail that is theirs at the bot's address, Gmail, or a connected account. At most 50 messages, read without marking them. Istota's [sign-in mail](messaging/email.md#mail-the-bot-does-not-read) is left out | Account, and how many hours back (24) |
| `browse` | A web page, with the browser | A preset or an address |
| `markets` | Indices and futures, labelled with the hours of the New York exchange. A market overview after the close, if there is a browser | Which ones |
| `calendar` | The user's connected calendars and [Istota's own](sharing.md#istotas-calendar): today when it runs before noon, tomorrow when it runs later | None |
| `todos` | Open items of a file. See [below](#a-task-file) | File path |
| `reminders` | One line of a file at each run. Each comes once before one comes again | File path |
| `notes` | The text of a file | File path |
| `shared_block` | [A shared block](#shared-blocks) | Name, Max age (hours). Empty or `0` means any age |

Pages, mail and feeds reach the model marked as text of other people.

Calendars added by address and invitations from other people are not in the `calendar` source. An event that Istota also mailed as an invitation is shown once, as Istota has it: one that was moved or cancelled does not show at its old time. If only one side can be read, the block has its events and the same warning sign. If that side has none, the block is left out.

A file path starts at the user's own folder and names a `.txt`, `.md` or `.markdown` file of up to 256 KB. There is no default file. While the file does not exist, its source is left out.

From each source, 5,000 characters are read, and 20,000 from a web page, unless [`[briefings]`](configuration/scheduler.md#briefings) says otherwise.

### Website presets

`ap`, `reuters`, `bbc`, `guardian`, `npr`, `aljazeera`, `ft`, `lemonde`, `spiegel`, `dw`, `france24`, `japantimes`, `scmp`, `cnbc`, `politico`, `axios`, `techmeme`, `hackernews`

### A task file

| | |
|---|---|
| Items | `- [ ]`, bullets and numbered lines. `- [x]` is done and left out |
| Sections | Each item keeps the nearest heading above it, so the instructions can say "only what is under NOW" |
| Headings | One kind for each file, the first of these that it uses: `### NOW`, an underlined title, `**NOW**`, `NOW:` |
| Front matter | Left out |
| Too long | Whole items are left out from the end, and the model is told how many. The first one always stays |

## Sources for a group

| Kind | Reads |
|---|---|
| `browse`, `markets`, `email`, `shared_block` | As above. Web pages are read signed in as nobody |
| `group_memory` | The group's notebook |
| `group_file` | A text file in the group's folder, up to 64 KB |
| `personal_file` | A text file of one member, up to 64 KB, all of it. Needs [approval](#approval-of-a-members-source) |
| `personal_calendar` | One calendar of one member. Needs approval |

A calendar source names its details, `time`, `title`, `description`, `attendees`, `links` and `location`, with `time` and `title` as the default. It names its days as well: 0, 1, 7 or 30 back, and 1, 7, 14 or 30 ahead, where the day of the run counts as the first: 1 ahead is that day alone, and 7 ahead is that day and the 6 after it. Events that are marked private or confidential are left out unless "Include private-marked events" is on.

A personal block with another kind of source cannot be copied to a group as it is.

Web research has a prompt of its own. It sees neither the instructions nor the group's or anyone's sources. It cannot be limited to certain sites. The prompt goes to the model's provider and leads to the pages that are read.

## Approval of a member's source

| | |
|---|---|
| Who | The owner of the file or calendar, on the web. No owner of the group, admin or bot can do it for them |
| Holds for | That file or calendar, those days and details, that way of delivery, and all current and future members |
| Each run | Reads it afresh |
| Ends | When the owner stops sharing, leaves the group or is disabled, or when the source, its details or the delivery change |
| Then | Runs that use it are cancelled, and copies not yet sent are left out. The briefing does not run again before a new approval or without the source |
| Does not end | What was published, and what was sent |

A source that needs approval and has none, or that the group may not read, stops the whole edition. One that is empty or not reachable is left out. If one could not be read, the edition says "Incomplete sources".

## Editions of a group

| State | Meaning |
|---|---|
| `queued`, `researching`, `generating` | Under way |
| `preview_ready` | A preview. Only owners can read it, until the briefing or an approval changes |
| `published` | Readable by all members, and on its way to them |
| `failed` | Nothing was published. The last edition stays the latest |
| `superseded` | The briefing was changed meanwhile |
| `cancelled` | Stopped, for example by an approval that was taken back |

Each member who is neither excluded nor muted has a delivery for the notice in Istota, and one for the copy if the briefing is sent another way:

| State | Meaning |
|---|---|
| `pending`, `sending` | Under way |
| `sent` | Accepted by the service |
| `failed` | Not sent. An owner can retry it |
| `uncertain` | It may have arrived. A retry can send it twice, and asks first |
| `skipped` | Will not be sent: the member left, is excluded or muted, or the briefing was switched off, paused or changed |

Email goes to the first address in the member's profile, Talk to a private room of theirs, and ntfy in parts of up to 1,000 characters. A copy whose sending has begun can still arrive after the member was removed or an approval ended.

**Excluded members** (set by an owner) and **mutes** (set by the member) stop copies and notices, and not reading. An exclusion stays when somebody leaves and comes back. Lifting either sends nothing that was left out.

A save is refused when somebody else changed the briefing since it was opened. A new briefing is always saved switched off.

## Shared blocks

A section that is made once for the install and that any briefing can read. Only admins who are named in the admins file write them. Every user can read them.

| Format | In the web app | Made by |
|---|---|---|
| `synthesis` | Summarized | One model call over its sources: `browse`, `markets` or `email`. If the main brain is not available, the run is left out |
| `structured` | As is | The text of its sources, without a model |
| `agent` | Agent | A sandboxed task that has web reading and nothing of any user. Never trusted |

If a run brings nothing, the last content stays. A block runs once at a time.

A briefing's [`max_age_hours`](#sources) leaves out content that is older. Shared content is marked as text of other people, unless its writer stored it as trusted. The reader cannot change that.

A value that a job or a script writes to the namespace `briefing_shared_blocks` is a shared block too, under its key:

| Value | In a briefing |
|---|---|
| `{"text": "…"}`, or a JSON string | The text |
| `{"items": [{"title", "summary", "url"}, …]}`, or a JSON list | Items for the briefing's own model to write from |

Either object can have `"trusted": true`.

## Reading

Briefings in the web app shows personal and group editions, newest first, with a filter for the audience and an archive. An edition counts as read when its text has been shown there, not when it arrived by mail. The check in the header marks all as read, or those of the chosen briefing.

An edition is a page of cards in the order of the blocks. A narrow page has one column. An older edition without blocks is one card. Font, size and line spacing of the text follow your [reading preferences](web-interface.md#reading-preferences), and the preview for an author does not.

A personal briefing is given its own last edition when it writes the next one, so that it tells news once and returns to a story only when something changed.

An edition is kept for 90 days, or as long as [`archive_retention_days`](configuration/scheduler.md#briefings) says. A group edition with an unfinished or uncertain delivery stays longer.

## Admin → Briefings

Admins see every briefing of the install with its owner, schedule, delivery, state and last run, and not its blocks, sources, instructions or editions.

| Action | Personal | Group |
|---|---|---|
| Pause | It does not run, and waiting runs are cancelled. A run that has started goes on | The same, and copies not yet sent are left out |
| Resume | As the owner had left it: switched off stays off | The same |
| Delete, with its name typed and a code or the password | Schedule and blocks go. Editions stay in the archive | It stops, approvals end and the name is free. Members keep the editions |

While paused, the owner can change it and switch it off, but not on. The owner, or the owners of the group, get a notification of each action. Nobody does for All users, and nobody for what they did themselves. A briefing that is [being migrated](../how-to/install/migrate-group-briefings.md) cannot be deleted before the migration is finished or rolled back.

## From chat

| The bot can | Only on the web |
|---|---|
| Change a personal briefing's schedule, blocks and sources, and read its archive | Approve a member's file or calendar |
| Change, preview and publish a group's briefing, and set the user's own mutes, from the user's private chat only | Retry failed deliveries |
| Change, run and remove shared blocks, for admins | |

The same rules hold as on the web. Before it removes something or takes back an approval, it shows what goes and asks. Changes to the schedule and to shared blocks need a message by the user, and are refused while the bot answers somebody else's mail.

## Schedules

A cron expression has five parts. The clock change is treated as for [jobs](files/cron-md.md#time-zone). An expression that cannot be read or that never comes true is refused. Istota looks for due briefings every [`briefing_check_interval`](configuration/scheduler.md), 60 seconds by default, and a changed schedule needs no restart.

Schedules are stored in the database. A [settings plan](settings-plan.md) and `istota briefings` write the same ones as the web app. `[[users.<id>.briefings]]` in `config.toml` and `BRIEFINGS.md` in a user's folder are from older releases: each was read once, and what they say now changes nothing.

## Used by

- [How to build a briefing](../how-to/automate/build-a-briefing.md)
- [How to share a briefing with a group](../how-to/automate/share-a-briefing-with-a-group.md)
- [How to publish shared briefing content](../how-to/operate/publish-shared-briefing-content.md)
