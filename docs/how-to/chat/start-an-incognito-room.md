---
sidebar_label: Start an incognito room
---

# How to start an incognito room

This guide shows you how to talk with Istota in a room that uses none of your memory and adds nothing to it, and what is left when you delete it.

It is a rule about memory, and no secret chat. The conversation is stored on the server until you delete the room, whoever runs the server can read it, and the model provider receives it as it does any other. [What an incognito room leaves out](../../reference/web-chat.md#incognito-rooms) has the full list.

## Make the room

1. In Chat, press the crossed-out eye beside New room.
2. Give a name and press "Create incognito room".

**A room cannot become incognito later, and cannot stop being it.** Decide before you write.

The room has the crossed-out eye beside its name. You are its only member, and it cannot be shared or opened in Talk.

## Use it

The bot knows what was said in this room, and nothing it remembers about you from elsewhere. Your files, calendar, mail and other tools work as usual, and what they do stays: a file it writes for you, an event, a sent mail. If you ask it to remember something, it writes that into the room's own notes, which only this room reads.

Your phone still shows this room's messages as notifications. To stop that, open Settings in the room's menu and set Notifications to Off. While message previews are off, a notification still has the room's name in it, so do not put into the name what nobody should see.

What you attach is kept in the room's own folder, sent or not, and goes when you delete the room. Up to version 0.58.0, files went to `inbox/web-chat` in My files, together with what you attached in other rooms. For a room from that time, look there after you delete it.

## Delete it

The conversation does not go away with time. Delete the room when you are done with it:

1. Open Settings in the room's menu and press "Delete room".
2. Type the room's name and press "Delete this room".

It is refused while a task runs there, or a question waits for your answer.

This removes the conversation, the room's notes, the files you attached, its tasks with their logs and transcripts, also the transcripts that were kept for [a finding](../../reference/sandbox.md#findings), and the mails it held. **It cannot be undone.** These stay:

- what a tool made or sent, and anything you saved with `!export`
- some files you attached on version 0.58.0 or earlier, in `inbox/web-chat` in My files: ones you did not send, voice notes, files of a message you had deleted, and files another room uses too
- copies in the server's backups, until those are deleted, normally after about a week
- the count of tokens used, without any text
- the names of the sites that its tasks contacted and the addresses they wrote to, for 90 days. Admins can see them
- a copy of the latest messages in every other browser or app in which you read the room, until chat is next opened there with a connection. Text you had not sent there stays

## Check that it worked

After you make the room, ask the bot what it knows about you. It should have only what this room says. It can still look into your files if you ask it to.

After you delete it, the room is gone from the sidebar on every device.

## Related

- [Web chat](../../reference/web-chat.md)
- [How to use web chat](use-web-chat.md)
- [How to get notifications on your phone](../connect/get-notifications-on-your-phone.md)
