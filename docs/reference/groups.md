---
sidebar_label: Groups
---

# Groups

A group is a named set of users of one install, with a notebook, a folder, stored values, briefings and rooms that they share. The commands are in the [command line reference](cli/istota.md#groups).

## What a group has

| Part | Where |
|---|---|
| Notebook | `Groups/<id>/GROUP.md` in the workspace, on the Groups page as Notebook. The bot reads it by itself, where the [rules below](#where-a-group-is-used) allow |
| Shared files | The rest of `Groups/<id>/`, on the Groups page and in Files. The bot knows where they are and reads them when asked |
| Stored values | A key-value store, `group_kv`, for lists and counters that tasks keep |
| Rooms | [The group's own](#group-rooms), and rooms that are linked to it |
| Briefings | [Group briefings](briefings.md#sources-for-a-group) |
| Relics | [Relics](../how-to/chat/make-a-small-app.md#share-it-with-other-people) that members share with the group, on the Groups page as Relics. Each stays its owner's, who can take it back |

**The rule for all of it:** everything in a group may be said in front of every member, present and future, in any room where the group is used. No single line can be kept from a member.

Nothing is written there without somebody asking. The nightly memory work writes to a user's memory and to the dated memories of a room, never to a group's notebook or values.

## Who can do what

| | Member | Owner | Admin who is not a member |
|---|---|---|---|
| Read the notebook, files and briefings on the web | Yes | Yes | No |
| Change the notebook and files | Yes | Yes | No |
| See the members | Yes | Yes | Yes |
| Leave | Yes | Yes, see [below](#membership) | |
| Change the members, name and kind | No | Yes | Yes |
| Make a group room, and decide its settings | No | Yes | No |
| Manage group briefings | No | Yes | No |
| Create or archive a group, set up its storage | No | No | Yes |

**An admin can add themselves to a group, and then reads all of it.** The list of members and the history show it.

An owner has no access to another member's own memory, files or credentials. The kind is only a label.

Admin → Groups shows an admin the members, the history of memberships, and the newest 500 events. For a change to a file it shows what kind it was, who made it and when, not the file. `istota group show` on the server prints all of it. Whoever runs the server can read the workspace there.

A group is marked "Needs owner" when no owner can sign in. Each admin gets a notification when that comes from disabling, removing or leaving. Its members can go on using it.

## Membership

| Event | What happens |
|---|---|
| Added | Reads the notebook, files, stored values, briefings and group rooms, from the beginning. Whoever adds them has to acknowledge that. A web room that is only linked to the group is not opened to them |
| Role changed | Recorded, with the old and the new role |
| Leaves, or is removed | Loses all of it with the next request, also in a page that is open. Leaves the group rooms, where their unfinished tasks are stopped and nothing from them is posted. Their messages stay there. Relics they shared with the group no longer open for its members |
| Account disabled | Stays a member, but cannot sign in, manage the group or be made owner |
| Account [removed](user-removal.md) | The membership ends. It is never refused for want of an owner |

The last owner who can sign in needs a "Replacement owner" in the same step, as long as another such member remains.

What somebody has read, downloaded or been sent stays with them. A task that is already running may hold what it had read.

Periods of membership are kept apart when somebody leaves and comes back.

**Archiving** takes the group from all its members and closes its rooms. The data is kept on the server. There is no way to undo it, to delete a group, or to use its id again.

## Where a group is used

Whether a task gets the notebook, the folder and the stored values:

| Task | Gets |
|---|---|
| In a private room, your own WhatsApp chat, or no room | All your groups but All users |
| In a room with others | The groups that everyone in the room is a member of |
| In a room linked to a group | That group alone, and only if everyone in the room is in it |
| While a guest or another bot is in the room, or on a guest's message | None |
| From SMS, for mail from somebody else, in an incognito room, or in a room whose readers are not known | None |
| A personal briefing | None |
| A group briefing | What its owners chose as a source. Research on the web gets none |

The room's host links it, to a group the host is in, with `!room group ID` or Group in the room's settings. `!room group none` unlinks. A group that does not exist and one that the host is not in get the same answer. A linked group that is archived, or that no longer covers everyone in the room, stays linked and is not used.

Everyone on the list of a Talk conversation or a WhatsApp group counts, also before they have written anything. A member of the group who is added there changes nothing. A Nextcloud group or team that was added to a Talk conversation does not count itself, only the people in it. While Talk says that the list changed and the new one cannot be read, no group is used.

What the notebook and values say reaches the model marked as other people's text, because any member can write there. The notebook is not cut to fit, and above 32 KB the page and the log warn about it.

Where there is no sandbox (`istota serve` on macOS), a task's own file tools can reach other groups' folders on the disk.

## The notebook

A save on the web is refused when the file has changed since it was opened. Nothing is merged. A file that cannot be read, is too large, is not text or is not a plain file is not shown as an empty one, and cannot be saved over.

"Recorded changes" lists what was changed on the web and by the bot, with who and when. It is not a history of versions, and cannot bring an old one back. A change made to the file directly is not in it. On the server, `istota group kv-list ID _memory_audit` prints it. If the page says that recording failed, the text was saved all the same. Do not save again.

A value that a task writes with `kv --group` is stored after the task ends, if the user is still a member and the group was one the task could use. Each value has the name of who wrote it (`written_by`).

## Shared files

Every member can upload, make folders, edit text files and delete, in [Files](files/workspace.md#the-files-page). A file is not overwritten by an upload but gets a number. A folder has to be empty to be deleted. There is no renaming or moving. A deletion is for everyone, and a briefing that reads the file fails until it is back. No one is notified of a change.

`GROUP.md` and `memories` at the top of the folder cannot be changed in Files. The notebook has its own editor.

Recent changes lists the newest six made in Files, with who made them. Changes by a task or on the server are not in it.

## Group rooms

| | |
|---|---|
| Made by | An owner, on the Groups page. In web chat only |
| Members | Everyone in the group, and no one else. They come and go with the group |
| History | Everyone reads it from the beginning, whenever they joined |
| Host | The owner who made it. When they leave the group, the first of the other owners. Without one, nobody is answered |
| Settings | Every owner |
| Personal memory | Not loaded, even while one member is in the group |
| Groups used | This one alone |
| Questions to approve | In the asker's private chat |
| Hiding | Takes it off your list. You stay in it |
| Not possible | Adding or removing one person, guests, deleting, opening it in Talk, another link, turning an ordinary room into one |

A room that was linked to a group keeps its own members and host.

## All users

A built-in group of every account that is enabled. Its members cannot be changed by hand, and it cannot be archived. Everyone can read its notebook, files and past briefings, future users too. A task uses it only in a room that is linked to it.

| | Who can change it |
|---|---|
| Notebook, on the web | Admins |
| Files, on the web | Admins |
| Briefings | Admins |
| Notebook, files and stored values, by a task | Admins' tasks. Anyone else's task reads them |

## Refusals

The bot answers `not a member of group '<id>'` for any group a task cannot use, whatever the reason.

A group cannot be the target of a delivery. `group:<id>` in a job is dropped with a warning in the log.

Members cannot be changed from chat, and people without an account cannot be invited.

## Used by

- [How to set up a group](../how-to/chat/set-up-a-group.md)
- [About shared rooms](../explanation/shared-rooms.md)
- [About memory](../explanation/memory.md)
