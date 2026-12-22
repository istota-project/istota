---
sidebar_label: The workspace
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

## What stays outside it

- The framework database and the module databases
- The master key
- `config.toml`, the admins file and the credential files; dated copies of the first two go into `Backups/config/`, encrypted
- Session transcripts

They are under `/srv/app/istota` on the machine or in the VM.

## On a Mac

| Behaviour | Detail |
|---|---|
| The marker | An empty file, `.istota-workspace`, at the folder's root. Istota does not start without it. If it goes missing while Istota runs, `istota doctor` reports a failure, admins are alerted and backups stop. It tells the real folder from the empty one that appears in its place when the folder was renamed or its disk is not mounted. |
| Speed | A file saved on either side is visible on the other within a fraction of a second. |
| Upper and lower case | As on the Mac volume, which normally ignores case: `Notes.md` and `notes.md` are one file. |
| Two writers | There is no locking between the Mac and the VM. When both write one file at the same time, the last write wins. |
| `.DS_Store` | Finder's files appear in the folder, and the bot may see them in a listing. |
| Downloads | A program the bot downloaded has no quarantine flag, so macOS does not check it before you open it. |

[What `create` refuses](../cli/istota-stack-on-the-mac.md#what-create-refuses) lists where the folder can be.

## Used by

- [How to manage users](../../how-to/operate/manage-users.md)
- [How to change the persona](../../how-to/extend/change-the-persona.md)
- [How to back up and restore a Mac install](../../how-to/operate/back-up-and-restore-a-mac-install.md)
- [How to move to a local workspace](../../how-to/install/move-to-a-local-workspace.md)
