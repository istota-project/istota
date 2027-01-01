---
sidebar_label: Set up a group
---

# How to set up a group

This guide shows you how to give a family or a team a notebook, files and rooms that all of them share with the bot. An admin creates the group. After that its owners run it.

**What a group writes down can be read by everyone who ever joins it**, also what was written before they came. Keep in it only what may be said in front of all of them.

## Create the group (admins)

1. Open Admin → Groups and press "Create group".
2. Fill in the Group ID, such as `family`. **It cannot be changed later, or used again after the group is archived.** Name and Kind can be changed. Kind is only a label.
3. Choose at least one owner. You do not have to be in the group yourself. If you are not, you cannot read its notebook or files in the web UI.
4. Press "Create group".

If it says that storage is unavailable, the group exists all the same. Do not create it again: press "Retry storage setup" once the workspace is back.

The same works from [the command line](../../reference/cli/istota.md#groups).

## Add members (owners)

1. Open Groups, choose the group and press "Add member".
2. Choose the user and the role. An owner can change members, details and the group's rooms.
3. Read what the person will get: the notebook, the files, past briefings, and every room of the group with its whole history.
4. Tick "I acknowledge access to this existing history", and press "Add member".

They need an account on this install that is not disabled.

## Fill the notebook

Any member can press "Edit notebook" on the group's page, or tell the bot: "remember for the family that the plumber is called Ada". The bot does not write in it unless somebody asks. The notebook of All users is changed only by admins, on the page and through the bot.

If another member saved while you were writing, your save is refused and theirs stays. Copy your text, reload and add it again.

For documents, use Upload under Shared files. Every member can change and delete them. A page or a small app that the bot made for you can be [shared with the group](make-a-small-app.md#share-it-with-other-people) too.

## Choose where the bot uses it

In a private chat, the bot knows the notebooks of all your groups, but not that of All users. In a room with other people it uses a group's notebook only if everyone there is in the group, and no guest is.

To limit a room to one group, its host sends `!room group family` in it, or sets Group in the room's settings. `!room group none` undoes it. A link does not let anyone into the room or the group.

## Make a room for the whole group

An owner can create a room that always has the group's members in it:

1. Under Rooms on the group's page, enter a name in "Room name".
2. Press "Create room".

Who joins the group later is in this room too and can read all of it. Who leaves the group is out of it. It exists in web chat only, and nobody can be added to it alone.

## Let the group run a Talk or WhatsApp room

If the group already talks in a Talk conversation or a WhatsApp group, its owners can decide that room's settings, and one of them takes over when the host leaves. The people in it are still the ones on Talk or WhatsApp.

1. If you are the host, open the room's menu in web chat and choose Settings. Under Group, choose the group.
2. Press "Let the group run this room". If you own the group, you are done.
3. Otherwise an owner who is in the room gets a notification, and accepts there or in the same settings. If the settings say that an owner has to join, add one to the room first.

In the room itself, `!room group family` and then `!room managed on` do the same, and the owner sends `!room managed on` too. In a Talk conversation, mention the bot in front of each command. In a WhatsApp group the answers go to each person's private chat with the bot.

An owner gives the room back with the button in the same place, or with `!room managed off`.

## Remove a member, or leave

- **Remove somebody:** open the menu of the member and choose "Remove member".
- **Leave:** press "Leave group".

The last owner has to name another member as "Replacement owner" first.

The person loses the notebook, the files and the group's rooms at once. Their tasks in those rooms are stopped and nothing more is posted from them. This does not take back what they have read, downloaded or got by mail. In rooms that are only linked to the group they stay, and there the bot stops using the group's notebook while they are present. The same holds for a Talk or WhatsApp room that the group runs, but their tasks there are stopped. Remove them in the app if they should be out of it.

## Archive the group (admins)

**This cannot be undone, and there is no way to delete a group.** Archiving takes the notebook, the files and the group's rooms in web chat away from all members, and stops tasks that run in those rooms. A Talk or WhatsApp room that the group ran goes on as its host's. The data stays on the server.

Have the members save what they need first. Then choose "Archive group" on the group's page in Admin → Groups.

## Check that it worked

Ask the bot in a private chat: "what is in the family notebook?" It should know the lines you wrote. Then have another member do the same.

If it knows nothing in a room that is linked to the group, look under Group in the room's settings. It names who is not in the group, and one person is enough. An owner can add them on the Groups page.

## Related

- [Groups](../../reference/groups.md)
- [About shared rooms](../../explanation/shared-rooms.md)
- [How to share a briefing with a group](../automate/share-a-briefing-with-a-group.md)
