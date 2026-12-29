---
sidebar_label: Reply privately from a shared room
---

# How to reply privately from a shared room

This guide shows you how to keep something between you and the bot while you are in a room with other people: get an answer only you see, approve something, write into the room from your private chat, and keep notes about it.

You need a private chat with the bot. A web room that only you are in will do, or your own Talk conversation with it. On WhatsApp, write to the bot's number yourself first. Being in a group with it is not enough.

## Get a private answer

If the question itself is private, ask it in your private chat, not in the room. Others read what you type in the room, whatever happens to the answer.

If only the answer is private, ask in the room and add "answer me privately":

```
@istota what is on my calendar on Friday? Answer me privately.
```

The bot puts your question into your private chat, answers it there, and tells the room that it did.

It is also told to do this by itself when you ask about your health, your money, your mail or what it knows about you. Do not count on it: a model decides, and what is posted in the room cannot be taken back.

## Ask more about the room

A message the bot sends you about a room starts with "re:" and the room's name. In web chat this is a small label.

Reply to that message, or quote it. The bot then sees the room's latest messages, and its answer stays in your private chat. This holds for the one message. Reply to a message with the label again to go on.

For an email thread you can also choose "Discuss in private chat" in the menu of a mail in web chat.

## Write into the room from your private chat

1. Reply to a message about the room and say what to post: "post in the group that Friday works". Or name the room: "post in Family that I'll be late".
2. The bot shows the exact text. **Read it: everyone in the room will.**
3. Approve it, or answer no.

If the text is your own words and the posting is the first thing the bot does, it is posted without step 2. A text sent by SMS is always shown first.

This is refused for an email thread, for a room where the bot is switched off, and for a room you are no longer in. For an email thread, ask the bot to draft a reply.

## Answer what the bot asks you

When a task in the shared room needs your approval, the question comes to your private chat. A "yes" in the shared room does not answer it.

Answer there with yes or no. With several open questions, use the id from the message: `!confirm #1234 yes`. In web chat you can also use the buttons, or the bell.

## Keep your own notes about a room

- **In web chat:** choose My notes in the room's menu. Do not confuse it with Room notes, which everyone in the room reads and can change.
- **In your private chat:** ask for it, "add to my notes about Family that the party is a surprise".

`!room notes`, in your private chat, lists your shared rooms. `!room notes 2` or `!room notes Family` shows what you wrote.

The bot reads your notes when you write in that room, so that it can heed them. If you are the host, it also reads them when it answers a guest, unless guests are answered directly (`!room guests direct`). It is told not to repeat them there. If something must on no account come out in the room, do not write it in the notes.

## If you have no private chat

Questions and notes go to the bell in the web UI. A private answer is refused, and the bot says in the room that you should write to it directly.

## Check that it worked

Ask something harmless with "answer me privately". The answer is in your private chat with the room's name, and the room shows only that you were answered.

## Related

- [Private replies](../../reference/shared-rooms.md#private-replies)
- [About shared rooms](../../explanation/shared-rooms.md)
- [How to share a room](share-a-room.md)
