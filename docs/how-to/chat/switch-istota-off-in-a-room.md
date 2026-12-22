---
sidebar_label: Switch the bot off in a room
---

# How to switch the bot off in a room

This guide shows you how to stop the bot from recording and answering in a room with several people, and how to bring it back. Anyone in the room can switch it off, guests too. No account is needed.

## Switch it off

Send its name as a command, with nothing else in the message:

```
!istota off
```

Use the name your bot has: a bot called Ada is `!ada off`. Capital letters and a full stop at the end do not matter. By email, put it on the first line of your reply to the thread.

In a WhatsApp group you can also remove the bot's number from the group.

From now on the bot records nothing that is written in the room and answers nobody. Tasks that were waiting to start there are cancelled. A task that is running goes on to its end, and only its answer is not posted: a mail it was writing can still go out. To end it, send `!stop` before you switch the bot off. A task that waits for an approval still runs if it is approved, but cannot post into the room. Location sharing in the room ends for good, and has to be approved again later.

Four things stay as they are:

- What was recorded before is not deleted.
- Progress that a running task had already posted stays in the room.
- The messages are still in Talk, WhatsApp or your mail, which keep their own copy.
- **A member can still have the bot read a Talk conversation**, from their private chat, with what was written after it was switched off. To prevent that, remove the bot's user from the conversation in Talk.

The bot confirms in the room on Talk, web chat and WhatsApp. By email it confirms nothing, because the reply would go to everyone on the thread.

On an email thread, the bot does not read, search, answer or forward the thread's mail for you either, from any chat, and briefings leave it out. Mail in an account you connected yourself is not affected: there the bot can still read your own copy of the thread.

## Switch it back on

A member of the room sends:

```
!istota on
```

Everyone who switched it off also has to agree, by sending the same, or has to have left the room. The bot says what is still missing. If you are a member and were the only one to switch it off, your own message is enough.

In a WhatsApp group the bot was removed from, add its number again. It stays off until a member sends `!istota on`.

For an email thread:

- A member has to send `!istota on` in web chat, in the thread's room. By mail it counts only as that person's own agreement.
- A guest who switched it off agrees by mail, on the first line. This counts only if the mail passes the sender check (DMARC).
- Nobody can leave an email thread. If a guest does not agree, or their mail cannot pass the check, the bot stays off there. Start a new thread to use it again.

## Check that it worked

On Talk, web chat and WhatsApp, look for the bot's message: "is now switched off in this room" or "is back on in this room". Web chat also shows "This room is switched off" under the last message, with who switched it off.

If the bot answers as it would answer any other message, it did not take yours as the command. Look for other words in the message. In a room where you are the only person there is nothing to switch off.

## Related

- [While the bot is off](../../reference/shared-rooms.md#while-the-bot-is-off)
- [About shared rooms](../../explanation/shared-rooms.md)
- [How to set when the bot answers](set-when-istota-answers.md)
