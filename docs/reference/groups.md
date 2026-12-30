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
| Rooms | [The group's own](#group-rooms) in web chat, [Talk and WhatsApp rooms](#rooms-on-talk-and-whatsapp) that it runs, and rooms that are only linked to it |
| Briefings | [Group briefings](briefings.md#sources-for-a-group) |
| Relics | [Relics](../how-to/chat/make-a-small-app.md#share-it-with-other-people) that members share with the group, on the Groups page as Relics. Each stays its owner's, who can take it back |
| Accounts | [Mailboxes nobody reads](messaging/email.md#accounts-nobody-reads) that answer to the group, on the Groups page as Accounts. Every member gets their notes, alerts and questions, and can answer for them |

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
| Accept a Talk or WhatsApp room they are in, and decide its settings | No | Yes | No |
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
| Leaves, or is removed | Loses all of it with the next request, also in a page that is open. Leaves the group rooms, where their unfinished tasks are stopped and nothing from them is posted. Their messages stay there. In a Talk or WhatsApp room that the group runs they stay, and their unfinished tasks there are stopped. Relics they shared with the group no longer open for its members |
| Account disabled | Stays a member, but cannot sign in, manage the group or be made owner |
| Account [removed](user-removal.md) | The membership ends. It is never refused for want of an owner |

The last owner who can sign in needs a "Replacement owner" in the same step, as long as another such member remains.

What somebody has read, downloaded or been sent stays with them. A task that is already running may hold what it had read.

Periods of membership are kept apart when somebody leaves and comes back.

**Archiving** takes the group from all its members and closes its rooms in web chat. A Talk or WhatsApp room that it ran goes on as its host's, with every unfinished task there stopped. The data is kept on the server. There is no way to undo it, to delete a group, or to use its id again.

## Where a group is used

Whether a task gets the notebook, the folder and the stored values:

| Task | Gets |
|---|---|
| In a private room, your own WhatsApp chat, or no room | All your groups but All users |
| In a room with others | The groups that everyone in the room is a member of |
| In a room linked to a group, or run by it | That group alone, and only if everyone in the room is in it |
| While a guest or another bot is in the room, or on a guest's message | None |
| From SMS, for mail from somebody else, in an incognito room, or in a room whose readers are not known | None |
| A personal briefing | None |
| A group briefing | What its owners chose as a source. Research on the web gets none |

The room's host links it, to a group the host is in, with `!room group ID` or Group in the room's settings. `!room group none` unlinks. A group that does not exist and one that the host is not in get the same answer. A linked group that is archived, or that no longer covers everyone in the room, stays linked and is not used.

Everyone on the list of a Talk conversation or a WhatsApp group counts, also before they have written anything. A member of the group who is added there changes nothing. A Nextcloud group or team that was added to a Talk conversation does not count itself, only the people in it. While Talk says that the list changed and the new one cannot be read, no group is used.

While somebody keeps a linked group's notes and files out, Group in the room's settings says who. A room that the group runs is [told as well](#when-the-notes-and-files-are-not-used).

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
| Host | The owner who made it. When they leave the group, the other owner who has been in it longest. Without one, nobody is answered |
| Settings | Every owner |
| Personal memory | Not loaded, even while one member is in the group |
| Groups used | This one alone |
| Questions to approve | In the asker's private chat |
| Personal deliveries | None, even while one member is in the group |
| Hiding | Takes it off your list. You stay in it |
| Not possible | Adding or removing one person, guests, deleting, opening it in Talk, another link, turning an ordinary room into one |

## Rooms on Talk and WhatsApp

A Talk conversation or a WhatsApp group that is linked to a group keeps its own members and host. Its host can hand it to the group, which then runs it. The people in it are still those on the app's list, and Istota adds and removes nobody there.

| | Linked | Run by the group |
|---|---|---|
| Settings | The host | The group's owners who are in the room. While none is there, the host |
| The host leaves the room | See [Joining and leaving](shared-rooms.md#joining-and-leaving) | The owner in the room who has been in the group longest becomes the host. While no owner is there, as in a linked room |
| The host leaves the group | They stay the host | The same owner becomes the host. While none is there, they stay the host |
| A member leaves the group, or is removed | Nothing is stopped | Their unfinished tasks in the room are stopped. They stay in the room |
| The group is archived | Nothing is stopped | Every unfinished task in the room is stopped, and the host has the room again |
| Personal memory | Not loaded while others read the room | Not loaded, even with one person left |
| Personal deliveries | None while others read the room | None, even with one person left |
| Archiving or deleting it in web chat | [As in any room](shared-rooms.md#who-can-change-what) | Hides it from your own list |

**On WhatsApp the bot leaves when the host does**, unless the group runs the room and one of its owners there takes over. If the bot left a room that the group runs, an owner in the WhatsApp group can add it again. That owner is then the host, and the room goes on with its history. The bot is not [switched off](shared-rooms.md#while-the-bot-is-off) by that, as it is when somebody removes it.

An owner whose WhatsApp number is on hold does not become the host.

### Handing a room over

By [`!room managed`](commands.md#shared-rooms), or under Group in the room's settings.

| Step | By | Command | Button |
|---|---|---|---|
| Offer it | The host, who has to be in the group. If they own the group, the group runs the room at once | `!room managed on` | "Let the group run this room" |
| Accept it | An owner of the group who is in the room | `!room managed on` | "Accept" |
| Withdraw the offer | The host | `!room managed off` | "Withdraw" |
| Give it back | Whoever decides the settings | `!room managed off` | "Give it back to" and the host's name, or "Take it back" for the host |

The owners who are in the room get a [notification](notifications.md) of the offer, and can accept it there. If no owner is in the room, the bot says so, and an owner who joins later gets the notification then.

An offer ends when the host changes, when the room is linked to another group and when the group is archived. After a room is given back, the link stays. A host from outside the group then makes way for an owner who is in the room.

Refused for a room that

- is not linked to a group, or is linked to All users
- is in web chat alone, or is an email thread, a private chat or an incognito room
- has nobody else in it
- is archived.

Somebody in the room who is not in the group is no reason to refuse. The answer then says why the group's notes and files are not used.

### When the notes and files are not used

A room that the group runs is told once who is in the way, before the bot's next answer:

| In the way | What the room is told |
|---|---|
| A user who is not in the group | "I'm not using the notes and files of the group "Website" here, because Dana isn't in that group. An owner can add Dana on the Groups page." |
| Somebody without an account here | The same, "because I can't match Dana to anyone in that group." |
| Somebody whose name cannot be shown | The same, "because there is someone here I can't identify." |
| Another bot | The same, "because another bot reads this room. A new conversation without it would work." |

It is one message, with up to three names and the number of the others, in the host's [language](languages.md). It comes again when somebody new is in the way, or somebody who was not for a time. A name with an address, a link, a mention or a phone number in it is not shown. There is no message while the bot is off, while Talk's list cannot be read, for a job, or in a room that is only linked.

### In the web app

On the Groups page, a room that the group runs has the badges "Group room" and "Talk" or "WhatsApp". One that is only linked has "Linked". The chat header shows the group's name beside the room's, in every group room. A WhatsApp group's room is read-only in web chat, so it is handed over there in the settings.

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
