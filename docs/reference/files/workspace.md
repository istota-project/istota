---
sidebar_label: Workspace
---

# The workspace

The workspace is the folder tree where Istota keeps users' files. The databases, credentials and settings are not in it.

## Location

| Storage | On the machine | Where users see it |
|---|---|---|
| Local | `/srv/app/istota/data/workspace` | the web UI, under Files |
| Nextcloud, workspace on the server | `/srv/app/istota/data/workspace` | the web UI, under Files |
| Full Nextcloud integration | the bot's Nextcloud files, mounted at `/srv/mount/nextcloud/content` | Nextcloud and its clients, and the web UI |
| On a Mac | `~/Istota`, or the folder chosen at install | Finder, and the web UI |

[Storage](../stack.md#storage) has the settings behind each row.

## Layout

```
PERSONA.md                   # the bot's character, for every user
Users/
└── alice/
    ├── istota/              # named after the bot; shared with the user in Nextcloud
    │   ├── README.md            # what the folder is for
    │   ├── config/
    │   │   ├── USER.md          # what the bot remembers about the user
    │   │   ├── TASKS.md         # file-based task queue
    │   │   ├── CRON.md          # scheduled jobs
    │   │   └── HEARTBEAT.md     # monitoring checks
    │   ├── exports/             # files the bot makes
    │   ├── notes/               # notes the bot keeps for the user
    │   ├── mail-log/            # only for a mailbox nobody reads: its mail, one file a month
    │   ├── scripts/             # reusable scripts
    │   └── examples/            # documented examples, rewritten by each release
    ├── inbox/               # files from email attachments
    ├── memories/            # dated memories (YYYY-MM-DD.md)
    └── shared/              # files shared with the bot, sorted by it
Channels/
└── <room>/
    ├── CHANNEL.md           # what the bot remembers about the room
    └── memories/
Groups/
└── <group>/
    ├── GROUP.md             # what the bot remembers about the group
    └── memories/
Backups/
├── db/snapshots/            # encrypted database snapshots, by date
└── config/                  # copies of the settings, by date
```

Istota creates a user's folders and seeds `TASKS.md`, `CRON.md` and `HEARTBEAT.md` when it first runs for them. It never overwrites one that exists. Files under `examples/` are overwritten, so edits there are lost.

Workspace files have no versions and no trash of their own.

A folder `config/skills/` in the bot's folder holds the user's [skill overlays](skill-overlays.md). [`TASKS.md`](tasks-md.md) and [`PERSONA.md`](prompt-files.md#personamd) have pages of their own.

The bot's folder and `config/` in it must be real folders. When one of them is a link, even to a place in the same workspace, none of the files in `config/` is read or written.

## The Files page

| Place in the sidebar | What it is | You can change it here |
|---|---|---|
| Pinned | Files and folders you pinned, up to 50 | |
| My files | Your folder, `Users/<you>` | Yes |
| Recent | The files in My files that [changed last](#recent) | |
| Rooms | A folder for each room you are in, while you are in it | No |
| Groups | A folder for each of your groups | [Yes](../groups.md#shared-files). The one of All users only by admins |
| Relics | Your [relics](../../how-to/chat/make-a-small-app.md), unless they are [turned off](../configuration/core.md#relics). Below them, under "Shared with you", those that other users share with you | Share, add and remove devices, remove. Those of others only open |
| Configuration, Skill instructions | `USER.md`, `CRON.md`, `TASKS.md`, `HEARTBEAT.md`, and the [overlays](skill-overlays.md) | Edit, with a check |
| Scripts, Prompt files | What is in `scripts/`, and the jobs that use it | No |
| From other servers | Folders [shared with Istota](../sharing.md#folders) | No, except to accept or decline |
| Linked folders | Folders the operator added for you | No |
| Connections | Your own Nextcloud, and Google Drive | No |

Rooms and Groups open a list first. In the narrow layout, the button Files at the top opens the sidebar.

### What tasks may reach

A robot beside a place means that a task in your private room can reach it. The badge above a folder is about tasks too, and not about what you can do on the page:

| Badge | A task in your private room |
|---|---|
| Read-write | Reads and changes the files |
| Read-only | Reads them |
| Via skill | Reaches them through a skill, as with Google Drive |
| No access | Cannot reach them. A room's folder is there for that room's tasks only |
| Only you | Cannot reach them. Your Nextcloud is read with your own sign-in, which tasks do not use |

In a shared room, your own turn reaches your files as in private. A guest's turn, and a task that nobody asked for, does not. A group's folder "Depends on room": everyone who reads the room has to be in the group, with no guest and no other bot. See [Shared rooms](../shared-rooms.md).

"How Istota reaches your files" shows this for the open folder, with where its files are stored.

### Pins

A pin is a reference and no copy. The bot is told the names with each task in your private rooms, and on mail that it answers for you, and reads a file only when it needs to. In shared rooms it is not told. A pinned file that is gone stays under Pinned as Unavailable, and in what the bot is told, until you remove the pin.

### Viewing

- Text, Markdown, images, PDF, CSV and TSV open on the page. Text is shown up to 1 MB.
- Markdown and tables have Rendered and Source. A table can be sorted by a column, and shows its first 2,000 rows.
- A PDF is enlarged with two fingers, a double tap, Ctrl and the wheel, or `+`, `-` and `0`.
- A folder shows at most 2,000 entries, which need not be the first by name. Names that are not valid text are left out and counted.
- Links are listed and cannot be opened.
- "Show hidden" shows names that start with a dot. The browser remembers it.
- "Open in Nextcloud" appears for a file that is shared with your account.

### Changing files

| | |
|---|---|
| Upload | One file after the other, each up to [100 MB](../configuration/core.md#webworkspace) unless set otherwise. An existing name gets a number |
| Edit | Text up to 1 MB. Refused if the file changed since you opened it. Permissions and Windows line endings are kept |
| Not editable here | A group's `GROUP.md` and `memories`, which are changed on [its page](../groups.md) |
| Delete | For good. A folder has to be empty |
| `CRON.md`, `HEARTBEAT.md` | Not saved with an error in them, or with a `command` job by somebody who is not an admin |
| Skill instructions | Up to 32 KB each. Skills that keep the bot safe take none and are not listed |

### Recent

The 100 files in My files whose content changed last, newest first, whether you, the bot or an app on another device changed them. Files in room, group and linked folders are not in the list.

| | |
|---|---|
| Markdown files | A change to the frontmatter alone (the properties at the top, between two lines of `---`) does not count. The text below it has to change |
| Other files, and Markdown over 1 MB | Go by the time the file was last modified |
| Left out | Names that start with a dot, Office lock files (`~$…`), `node_modules` and `__pycache__`, links |
| Up to date | Within about [a minute](../configuration/scheduler.md). Up to a day for a change made outside Nextcloud on external storage |
| Very many files | Istota keeps track of the 50,000 files that changed last |

Istota has to have read a file once to tell a frontmatter change from another one. After the update that brings this list, and for files that are new to it, it reads them in the background, the newest first. Until it has read a file, any change to that file counts. The same goes for a file that it could not read for an hour.

### Scripts

A script's description is the comment or docstring at its top, up to 200 characters:

```python
#!/usr/bin/env python3
# Emails the weekly project summary.
```

For a file under `scripts/prompts/` it is the first line with text. The list goes four folders deep and up to 1,000 files.

"Used by" names jobs and checks whose command or prompt file is the script. "Not used by any job" means that none names it. The path may have your user name written out or `$ISTOTA_USER_ID` in its place. A relative path, and a script that another one starts, are not found.

### Quick notes

A note goes into the folder chosen under Quick notes in Settings > Preferences, a folder in My files. The first note makes it if it does not exist.

| | |
|---|---|
| Name | The first line, up to 60 characters. Without one, the date and time. An existing name gets a number |
| Size | Up to 256 KB |
| Saved | While you type, and with Done. Until then the text is in the browser |
| Conflict | If the note was changed, moved or deleted elsewhere, saving stops and "Save as a new note" is offered |

## What stays outside it

- The framework database and the module databases
- The master key
- `config.toml`, the admins file and the credential files; dated copies of the first two go into `Backups/config/`, encrypted
- Session transcripts

They are under `/srv/app/istota` on the machine or in the VM.

## On a Mac

| Behaviour | Detail |
|---|---|
| The marker | A file, `.istota-workspace`, at the folder's root. It is empty unless the folder has backups [under a later VM's master key](../backups.md#which-key-opens-a-backup-on-a-mac). Istota does not start without it. If it goes missing while Istota runs, `istota doctor` reports a failure, admins are alerted and backups stop. It tells the real folder from the empty one that appears in its place when the folder was renamed or its disk is not mounted. |
| Speed | A file saved on either side is visible on the other within a fraction of a second. |
| Upper and lower case | As on the Mac volume, which normally ignores case: `Notes.md` and `notes.md` are one file. |
| Two writers | There is no locking between the Mac and the VM. When both write one file at the same time, the last write wins. |
| `.DS_Store` | Finder's files appear in the folder, and the bot may see them in a listing. |
| Downloads | A program the bot downloaded has no quarantine flag, so macOS does not check it before you open it. |

[What `create` refuses](../cli/istota-stack-on-the-mac.md#what-create-refuses) lists where the folder can be.

## Used by

- [How to work with files](../../how-to/records/work-with-files.md)
- [How to manage users](../../how-to/operate/manage-users.md)
- [How to change the persona](../../how-to/extend/change-the-persona.md)
- [How to back up and restore a Mac install](../../how-to/operate/back-up-and-restore-a-mac-install.md)
- [How to move to a local workspace](../../how-to/install/move-to-a-local-workspace.md)
