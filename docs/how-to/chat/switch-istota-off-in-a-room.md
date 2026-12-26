---
sidebar_label: Switch Istota off in a room
---

# How to switch Istota off in a room

This guide shows you how to stop the bot from recording and answering in a room with several people, and how to bring it back. Anyone in the room can switch it off, guests too. No account is needed.

## Switch it off

Send its name as a command, with nothing else in the message:

```
!istota off
```

Use the name your bot has: a bot called Ada is `!ada off`. Capital letters and a full stop at the end do not matter. By email, put it on the first line of your reply to the thread.

In a WhatsApp group you can also remove the bot's number from the group.

From now on the bot records nothing that is written in the room and answers nobody. Nobody can have it read or search the Talk conversation from another chat either, until it is switched back on. Tasks that were waiting to start there are cancelled. A task that is running goes on to its end, and only its answer is not posted: a mail it was writing can still go out. To end it, send `!stop` before you switch the bot off. A task that waits for an approval still runs if it is approved, but cannot post into the room. Location sharing in the room ends for good, and has to be approved again later.

Three things stay as they are:

- What was recorded before is not deleted, and members can still search it.
- Progress that a running task had already posted stays in the room.
- The messages are still in Talk, WhatsApp or your mail, which keep their own copy.

The bot confirms in the room on Talk, web chat and WhatsApp. By email it confirms nothing, because the reply would go to everyone on the thread.

On an email thread, the bot does not read, search, answer or forward the thread's mail for you either, from any chat, and briefings leave it out. Mail in an account you connected yourself is not affected: there the bot can still read your own copy of the thread.

You can send `!istota off` to the bot alone, as a reply on the thread. Any other mail of yours to the bot alone is not part of the thread, and the bot still answers it, to you only.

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

If you delete the room of an email thread or a WhatsApp group that is switched off, the bot stays off there. On a thread it answers no new mail and still does not read the thread for you. To switch it on again:

1. In your private chat with the bot, send `!room deleted`. It lists these threads and groups. A thread has its subject, as long as the bot has it, and who switched it off. A group has only the date, because its name is not kept.
2. Send `!room deleted on 1`, with the number from the list.
3. If somebody else switched it off, ask them to agree: by mail as above, or with `!istota on` in the group. For a thread, the answer in your chat names them.

In a WhatsApp group, a member can also send `!istota on` in the group itself, as when the room is still there.

The next mail on the thread, or the next message from a member in the group, then makes a new room. In a group, the bot answers from the message after that one.

## Check that it worked

On Talk, web chat and WhatsApp, look for the bot's message: "is now switched off in this room" or "is back on in this room". Web chat also shows "This room is switched off" under the last message, with who switched it off.

If the bot answers as it would answer any other message, it did not take yours as the command. Look for other words in the message. In a room where you are the only person there is nothing to switch off.

## Related

- [While the bot is off](../../reference/shared-rooms.md#while-the-bot-is-off)
- [About shared rooms](../../explanation/shared-rooms.md)
- [How to set when Istota answers](set-when-istota-answers.md)
