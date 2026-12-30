---
sidebar_label: Set when Istota answers
---

# How to set when Istota answers

This guide shows you how to make the bot speak less or more in a room with several people, and how it treats guests.

Only the host of the room can change this. In a [group's room](../../reference/groups.md#group-rooms) it is the owners of the group, and in one on Talk or WhatsApp those who are in it. Everybody else can look. An email thread has fixed rules, and in a room where you are alone the bot answers everything.

Send the commands in the room, or use Settings in the room's menu in web chat.

## Make it quieter

When the bot takes part in conversations that are not for it, let it answer only when somebody addresses it:

```
!room speak mention
```

In web chat this is Replies, "Only when addressed". To address the bot, mention it, reply to one of its messages, or start with its name. On Talk the name alone is not enough.

If you want it to answer requests without its name but not to join in, keep the small model that decides, and make it reserved:

```
!room speak classifier
!room disposition reserved
```

It then no longer reacts to thanks and jokes.

In every one of these settings the bot still **records** each message. To stop that, [switch it off](switch-istota-off-in-a-room.md).

## Make it answer more

```
!room speak classifier
!room disposition friendly
```

This is what a new install does. In web chat it is "Decide from context" and Friendly. To have every message answered:

```
!room speak off
```

`off` turns off the choosing, not the bot. In web chat it is called "Every turn". The bot then answers messages between people too, and each costs a task.

## Choose how guests are answered

A guest is somebody in the room without an account here, or with one but not in the room. The bot answers them on your behalf as the host, without access to your data.

| You want | Send | In web chat, Guests |
|---|---|---|
| The bot answers them in the room | `!room guests direct` | Answer in the room |
| You see each answer first | `!room guests held` | Propose the answer to the host first |
| It never answers them | `!room guests off` | Record only, never answer |

With `held`, the answer arrives in your private chat with the bot, with the guest's words. Without a private chat it waits under the bell. Nothing is posted until you approve it.

`off` does not stop the recording either.

A WhatsApp group starts with `held`, a Talk or web room with `direct`.

## Go back to the install's setting

```
!room speak default
!room disposition default
```

`!room guests` has no `default`. Choose one of its three values.

## If nothing changes

- **The bot answers nobody:** the host may have left. A member takes over with `!room host`, and answers to guests then run on that member's behalf.
- **It says that only the host can change this:** `!room host` names the host, and makes you the host if there is none. A host who is still there cannot be replaced.
- **A disposition has no effect:** it counts only while Replies is "Decide from context".
- **A guest gets no more answers:** the bot stops answering guests after three answers in a row without a member writing. It goes on when a member writes.

## Check that it worked

Send `!room speak`, `!room disposition` and `!room guests` with nothing after them. Each says what holds in the room now.

## Related

- [When a message is answered](../../reference/shared-rooms.md#when-a-message-is-answered)
- [How to share a room](share-a-room.md)
- [The operator's defaults](../../reference/configuration/messaging.md#speech_gate)
