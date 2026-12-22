---
sidebar_label: Ask someone a question
---

# How to ask someone a question through the bot

This guide shows you how to have the bot ask another user of the same install something and bring the answer back to you. It also shows how to answer such a question, and how to stop them.

## Ask

In your private chat with the bot, name the person and the question:

```
Ask bob whether he is free on Thursday.
```

You can ask from your own web chat room, your Talk conversation, WhatsApp or SMS. It does not work from a room with other people, or by mail.

Use the person's user id. With only a name, the bot may ask you for it. It can reach only people with an account here.

To choose how it reaches them, say so: "ask bob on WhatsApp whether he is free". If Bob has chosen a way himself, his choice is used.

## Check the question before it goes out

Most questions wait for you. The bot shows who gets it, where, and the exact words. Press Confirm, or send `!confirm`. If you asked by SMS, approve it under the bell or in another private chat.

**A simple question can go out without this step.** If you name the person and the bot does nothing else first, it is sent at once. To see the words first, ask the bot to write the question and show it to you, and to send nothing yet.

The other person sees your name with the question.

## Get the answer

The answer comes to the chat you asked from, in the person's own words. You have 24 hours to get one. After that, ask again.

To see how it stands, in a private chat:

```
!relay list
!relay show ID
!relay cancel ID
```

`show` also gives the answer if it could not be delivered, for 30 days, but not by SMS. `cancel` closes a question. One that was delivered already stays in the other person's chat, but an answer to it no longer reaches you.

You can have one open question to the same person at a time.

## Answer a question

Reply to the message with the question. On WhatsApp, quote it. By SMS, or instead of a reply, send this in the chat where the question came:

```
!relay reply ID your answer
```

**Your reply goes to the other person exactly as you write it**, and the first one counts. It cannot be changed afterwards. Only a reply is passed on, not what else you write in the chat, and no photos.

Your own bot also reads the reply and may write something back to you. That stays with you.

If you do not want to answer, do nothing. The question closes after a day. You can also close it with `!relay cancel ID`.

## Choose how questions reach you

Open Settings → Delivery and set "Questions from other users": the way the asker chooses, your default room, WhatsApp or SMS.

**The asker sees where a question goes:** on WhatsApp, by SMS, or the name of your default room. Give that room a name that anyone here may read.

## Stop questions from someone

In a private chat:

```
!relay block alice
```

This also closes the questions from her that are open. She is told only that you are not available, but can guess that you blocked her. An admin cannot get around it. `!relay blocked` lists whom you have blocked, and `!relay unblock alice` lets her ask again. By SMS you can block but not unblock.

## If the question is refused

- **The person is not available:** the bot is not told why. Ask them another way.
- **Not on WhatsApp or SMS:** leave out the way, and it goes to their default room.
- **No private room:** the person needs a room that only they are in. They choose it in Settings → Delivery.

The [other reasons](../../reference/relay.md#refusals) are in the reference.

## Check that it worked

`!relay list` shows the id and the state of your questions. `!relay show ID` shows the question.

## Related

- [Relay questions](../../reference/relay.md)
- [Commands](../../reference/commands.md)
- [Delivery routing](../../reference/delivery-routing.md)
