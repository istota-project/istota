---
sidebar_label: Share a room
---

# How to share a room

This guide shows you how to use the bot together with other people: in web chat, in a Talk group, in a WhatsApp group or on an email thread. It also shows how to leave a room, remove somebody or delete the room.

What you ask in a shared room is answered in front of everyone there, with your own data. See [About shared rooms](../../explanation/shared-rooms.md).

**What was said in a room can come up in front of whoever joins it, on every surface.** Use a private room for the rest.

**On an install without a sandbox** (`istota serve` on macOS), do not share a room with people you do not trust with your files. A task for a guest can read and change files on the disk there, `CRON.md` included, whose jobs run as you.

## Add someone to a web room

You can add people to a room that you created. They need an account on this install. For somebody without one, use Talk, WhatsApp or email.

1. Open the room's menu in the sidebar and choose Settings.
2. Under Members, choose the person and press Add.
3. **Read the dialog.** It says how many messages the person will see. They get the whole conversation from before, with every answer the bot gave you there, but not the steps it took. This cannot be taken back once they have read it.
4. Press "Add and share the history".

The bot uses the earlier conversation in its answers too. To keep it to yourself, make a new room and add them there.

Some rooms take no one: an incognito room, your private chat by phone, an email thread and a [group's room](set-up-a-group.md#make-a-room-for-the-whole-group). The members of a room that is open in Talk are changed in Talk.

## Use it in a Talk group

1. Add the bot's Nextcloud user to the conversation, in Talk.
2. Write to it with an @mention.

The bot records what everyone writes from then on, also people who have no account with Istota. **It also reads what was written before you added it**, as a rule the last 100 messages, and can use them in its answers. For a conversation it should not know, make a new one. Somebody with an account is a member of the room at the latest when they first write there, and can read it in web chat too.

The first time a guest is there, the bot introduces itself and says how to switch it off.

## Use it in a WhatsApp group

This needs an install that is connected to WhatsApp [by pairing](../connect/connect-whatsapp-by-pairing.md). Some things in such a group are [particular to WhatsApp](../../reference/messaging/whatsapp.md#groups).

1. [Link your number](use-istota-by-text-or-whatsapp.md#link-your-number) to your account, if it is not linked yet.
2. Add the bot's number to the group from your phone. You become the host of the room, unless somebody else with an account added it.
3. Mention the bot, or start a message with its name.

A group in which nobody has an account is ignored. By default you approve each answer to a guest before it is posted.

If you, the host, leave the group, the bot leaves it too. The room then goes from everyone's list in web chat. To have it stay, [let a group run the room](set-up-a-group.md#let-the-group-run-a-talk-or-whatsapp-room).

The people in the room are the people in the group. Nobody can be added from web chat.

## Use it on an email thread

Put the bot's address in To. The thread becomes a room for you alone, and everybody else on it is a correspondent. **The bot's answer goes to everyone on the message, and a question of yours is answered with your own data.** Some replies wait for your approval first, and some do not. See [Email thread rooms](../../reference/messaging/email.md#email-threads).

## Leave a room, or remove somebody

- **A web room you were added to:** press Leave, under Members in the room's settings.
- **A web room you created:** you cannot leave it. Remove the others, or delete the room.
- **To remove somebody from your web room:** press Remove beside their name. While they have a task running there, or a question waiting for their answer, it is refused. Have them stop or answer it, then try again.
- **A Talk or WhatsApp group:** leave it, or remove the person, in that app. In an earlier version the host could add somebody to a WhatsApp group's room in web chat. They lose the room when Istota next reads the group's list. If they are still under Members, press Remove beside their name.

Whoever left no longer sees the room in web chat. Their messages stay, and the others can still read them. What they saw or saved before, they keep. So do you when you leave: your own notes about the room stay in your files.

If the host leaves a room on Talk, or the account of a web room's host is removed, the bot goes quiet. Any member can take over with `!room host`. Think first: answers to guests then run on your behalf.

## Delete a web room

**This is permanent, for everyone in the room.** It deletes the conversation, the room's notes and folder, and the notes each member kept about it. [Save the conversation](export-a-conversation.md) first if you need it.

1. Open Settings in the room's menu and press "Delete room".
2. Type the room's name and press "Delete this room".

It is refused while any member has a task running there, or a question waiting for an answer. Try again afterwards. Look at your list of rooms to see that the room is gone.

The room of an email thread or a WhatsApp group can be deleted in the same way. The next message from a member in the group makes a new one. So does the next mail you send on the thread, or a reply to a mail the bot sent there. Mail that others write to each other with the bot only in Cc makes none, and stays yours in the mailbox. If the bot is switched off there, it [stays off](switch-istota-off-in-a-room.md#switch-it-back-on).

The room's text leaves the search index with it. The transcripts of tasks, backups and what the bot noted in a member's own memory can still hold text from the room afterwards. See [Web chat](../../reference/web-chat.md#what-deleting-removes).

Only the creator can delete a room. Anyone else is offered Leave room there, which takes only them out of it. A room that is open in Talk cannot be deleted here, and neither can a WhatsApp group's room that a group runs. To take any room off your own list and leave it as it is for the others, [archive it](../../reference/web-chat.md#archived-rooms).

## Check that it worked

Open Settings in the room's menu. Members lists who is in the room. Ask one of them to write to the bot by name: it answers with their data, not with yours.

## Related

- [How to set when Istota answers](set-when-istota-answers.md)
- [Shared rooms](../../reference/shared-rooms.md)
- [How to share your location with a room](../records/share-your-location.md)
