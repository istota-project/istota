---
sidebar_label: Use web chat
---

# How to use web chat

This guide shows you how to work with Istota in the browser: make rooms, send messages and files, answer what it asks, and go on when the connection drops.

Open Chat in the bar at the top. In a window narrower than 1,024 pixels, and on a phone, it is under the menu button at the top right.

## Find or make a room

The rooms are in the sidebar. On a phone, tap the name at the top of the page to open it.

- **To make a room,** press New room. For a conversation that should stay out of Istota's memory, [start an incognito room](start-an-incognito-room.md).
- **To read what is new in every room,** open All or Unread above the rooms. Unread opens at the oldest message. Starred has the messages you marked.
- **To change a room,** open the three-dot menu in its row and choose Settings. There you change its name and colour, how it notifies you, and [the model that answers](choose-a-model-for-a-room.md). [Room settings](../../reference/web-chat.md#room-settings) lists them all.
- **To put a room away,** choose Archive in its menu. Nothing is deleted. The room leaves your list and no longer alerts you in the web app or the iPhone app. You find it under Archived, above the rooms, and can read it there. Press Unarchive to have it back and write in it. [Archived rooms](../../reference/web-chat.md#archived-rooms) says what goes on in one.
- **To clear the unread counts,** press "Mark all rooms as read", the button with the check marks. This cannot be undone.

One conversation for each subject works best. The bot reads the earlier messages of the room with each new one.

Rooms with a phone or speech-bubble mark are your SMS and WhatsApp chats, and the ones under "Email threads" are mail. You read them here and answer them where they came from.

## Send a message

Write in the field at the bottom. On a computer, Enter sends and Shift+Enter starts a new line. On a phone, use the send button.

- **To send a file,** press `+`, or on a computer drag it in or paste it. A file needs no text with it. In the iPhone app, `+` lets you choose between your photos, the camera and a file.
- **To speak instead,** press the microphone. Press the check mark to finish, which attaches the recording to your message, or the bin to discard it. Then send. The microphone is missing on an address without HTTPS, and while the bot is working.
- **To answer one message in particular,** choose Reply under it. Hover over a message to see its buttons, or tap it on a phone.
- **To use a command,** start with `!`. [Commands](../../reference/commands.md) has the list.

While the bot works, you see which tools it uses. Press Stop to end its work.

You do not have to wait for an answer before you write again. The next message shows "Waiting to send" and goes out when the turn has finished. Until then you can press Edit or Remove. If you stop the turn, or it fails or asks you something, the waiting messages show "Held — not sent". Press Send on each one you still want to send.

They wait in this browser only, and go out while the room is open. If you leave the room, come back to it.

## Answer what the bot asks

Some actions wait for your approval. The question is in the chat, with Approve and Decline, and under the bell. If an earlier message of yours leads to a new question, it takes the place of the older one. Once a question is answered, its card stays in the conversation and says what was decided and when. An offer to do something more, such as "Want me to file both as issues?", gets the same buttons.

**Read what is asked before you approve.** "Approval asked for" is in the bot's own words. A held mail shows the recipients and the whole text; check both, since Send cannot be taken back. You can press Edit to change the text, but not the recipients.

If a held mail says that it may already have gone out, look in your Sent folder. The card offers no Send then, because pressing it could send the mail twice. When you have looked, press Dismiss there or under the bell. It closes the card and sends nothing.

## Go on after a failed answer

Press Retry to run the request again, or Continue to go on from the steps that were done. **Both can repeat what the first attempt already did**, such as sending a mail. See [how to run a task again](steer-stop-or-retry-a-task.md#run-a-task-again).

## Work without a connection

A notice says that you are offline. In rooms you opened lately you can still read the latest messages, and write. Your messages show "Waiting for a connection". They go out once the server answers again and the room is open. One that waited for more than a day is held until you press Send.

Keep the page open: a browser cannot load it without a connection. The messages wait in this browser, so clearing its data deletes them.

## Delete a message

1. Choose Delete under the message, and confirm.
2. The message goes for everyone in the room. In a room that is open in Talk it goes there too, where Talk allows it.

You cannot get it back, and while the bot is still answering you cannot delete the turn. In a room with other people you can delete only what you wrote and the answers to it.

Deleting takes the message out of the conversation. It does not take back what somebody has read, or what the bot did or noted because of it. [What deleting removes](../../reference/web-chat.md#what-deleting-removes) lists what stays and for how long. To delete a whole room, see [how to share a room](share-a-room.md#delete-a-web-room).

## On a computer that others use

Log out when you are done, and clear this site's data in the browser. Logging out ends the session but leaves the saved messages, drafts and waiting messages in the browser's storage.

## Check that it worked

Send a short message. The bot's answer appears under it. If the message shows "Couldn't send", press Retry. If you see an answer that never ends, reload the page: the work goes on at the server.

## Related

- [Web chat](../../reference/web-chat.md)
- [How to share a room](share-a-room.md)
- [How to steer, stop or retry a task](steer-stop-or-retry-a-task.md)
