---
sidebar_label: Share your location
---

# How to share your location with a room

This guide shows you how to tell the people in a room where you are, once or for some hours, and how to end it.

You need [tracking](track-your-location.md) on your phone. It works in shared rooms on the web, in Nextcloud Talk, and in WhatsApp groups on a paired number. You cannot share by email or SMS.

## Share it once

In the room, write:

> Share my location here

The bot answers with a point on a map, its accuracy and the time. **It does so at once, without asking again.** Everyone in the room reads it, guests of a Talk room too, and it stays in the room.

From your private chat, name the room:

> Share my location with Hiking

You get the exact message to approve first. If you approve it later, it still has the position and the time that you saw.

To say less:

- "Share roughly where I am" gives an area of about a kilometre. This is not anonymous. Whoever knows you may guess the rest.
- "Share my location here, no map" leaves the picture out. The text still has the link.

If your phone sent nothing good in the last 15 minutes, the bot says that there is no fresh location. You can then ask for the last known one, up to 24 hours old. It is marked "Last known".

## Let the room ask for some hours

> Let this room see my location for two hours

1. You get a preview in your private chat or your notifications. It names the room, the people who can ask, exact or approximate, and how long.
2. Approve it. Nothing is shared before. The time starts now. It can be from 5 minutes to 24 hours. If you named no time, one hour is proposed.

Until it ends, any member can ask "Where is Alice?" or "Where is everyone?". They get your position at that moment and nothing else: not where you were, no names of your places, no battery. Nothing is posted by itself. The questions and the answers are in the room, and you get no notice of them.

The room can only have members with an account on this install. If somebody else is in it, such as a guest, a timed share is refused.

## End it

In the room, write "Stop sharing my location". To end all of them, write "Stop sharing everywhere" in any chat with the bot, also by SMS or email. Both also withdraw what waits for your approval, a time share or a single one, and a single one that you approved and that is not posted yet. Both work at once, also when tracking is off.

It also ends by itself: at the time you set, when somebody joins or leaves the room, when the bot leaves it, and when the bot is switched off in it. Then you have to approve a new one. Archiving the room in web chat does not end it.

**What was posted stays.** Stopping deletes no message, no picture and no map, and nobody forgets what they saw. Delete the message yourself where the room allows it. Others may have a copy.

## Check that it worked

Ask "What am I sharing?" **in your private chat**. The bot lists each room, how exact, and until when. After you stopped everything, the list is empty. In a shared room, the answer covers that room only.

## Related

- [What is shared, and its limits](../../reference/modules/location.md#sharing-with-a-room)
- [About location](../../explanation/location.md)
