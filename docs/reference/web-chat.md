---
sidebar_label: Web chat
---

# Web chat

Chat in the web app: its rooms, what each state of a message means, how a message is sent, and what is kept where. The settings an operator can change are under [`[web.chat]`](configuration/core.md#webchat). Rooms with more than one person have [a page of their own](shared-rooms.md).

## Kinds of room

| Mark | Room | You can write in it here |
|---|---|---|
| Speech bubble | Web room | Yes |
| Cloud | Open in Nextcloud Talk too. Both show the same conversation | Yes |
| People | More than one person reads it | Yes |
| Crossed-out eye | [Incognito](#incognito-rooms) | Yes |
| Phone | Your [SMS](messaging/sms.md) chat | No. You answer by text. Your own texts are marked "Sent by SMS" |
| Green speech bubble, or two for a group | [WhatsApp](messaging/whatsapp.md) | No. You write on WhatsApp. Your own texts are marked "Sent on WhatsApp" |
| Envelope | Your [private email room](messaging/email.md#the-private-email-room) | No. You answer by mail |
| No mark of its own | An [email thread](messaging/email.md#the-thread-in-web-chat) | No. Ask about it in your private chat |

Email threads are in the collapsed group "Email threads" below the other rooms. They are not in All, Unread and Starred, and not in the unread total. "Show in room list" in a thread's menu puts it with the other rooms, for you only. One that you [archived](#archived-rooms) is under Archived only.

A question from an SMS or WhatsApp chat is answered by text. One that SMS may not approve is answered [under the bell](messaging/sms.md#approvals). A question in a WhatsApp group can be answered here.

## Room settings

In the room's three-dot menu, under Settings. Hosts and guests are explained in [Shared rooms](shared-rooms.md#people-in-a-room).

| Setting | Who sees or changes it | Effect |
|---|---|---|
| Name | The host changes it | The room's name for everyone. Its token stays the same |
| Colour | You, for yourself | One of eight colours for the row in your sidebar |
| Notifications | You, for yourself | [Alerts, badge or nothing](notifications.md#push-settings) in the iPhone app for this room |
| Brain, Provider | Admins, where the operator allows a choice | [What runs the room's tasks](models.md) |
| Model, Effort | The host changes it | The model for this room |
| Guests, Replies, Disposition | The host, in a shared room | [How the bot answers](shared-rooms.md#reply-modes) |
| Members | The creator adds and removes. Others can leave | Who reads the room |
| Group | The host | [The group](groups.md#where-a-group-is-used) the room is linked to, whether [the group runs it](groups.md#rooms-on-talk-and-whatsapp), and who keeps its notes and files out |
| Room token | Everyone in it | The room's address, to use as `web:<token>` in [routing](delivery-routing.md) |
| Nextcloud Talk | The host, in a room made here | "Also open in Talk" makes a Talk conversation for the room. "Reconnect to Talk" makes a new one when the old one was deleted |
| Show in room list | You, for an email thread | Lists it with your other rooms. Only you see the change |
| Mail without approval | The host of an email thread | Shows and takes back the [addresses the bot may answer without asking](messaging/email.md#people-cleared-for-a-thread) |
| Leave | A member of somebody else's web room | Takes you out of it. The room and its messages stay |
| Delete | The creator | Deletes the room for everyone. Not there for a room that is open in Talk, or that a group runs on WhatsApp |

The menu also has Archive, [below](#archived-rooms), and Memory, the room's notes (`CHANNEL.md`). In a shared room it is Room notes, which everyone in the room reads, and [My notes](shared-rooms.md#my-notes), which only you read.

A group's room in web chat has neither Leave nor Delete, and its settings are changed by [the group's owners](groups.md#group-rooms). In a Talk or WhatsApp room that a group runs, the owners who are in it change what the table leaves to the host.

## Archived rooms

Archive, in a room's three-dot menu, puts the room away for you alone. Every kind of room can be archived, and nobody else in it notices. The room is then under Archived in the sidebar, where the one you archived last is first. It stays there until you choose Unarchive, in that list, in its menu or in the open room. It also ends if you leave the room and join it again.

| | In an archived room |
|---|---|
| Reading | You can open it and read everything, also what was written since. What arrives while it is open is there when you open it again |
| Writing | Not in web chat. In Talk, on WhatsApp, by text or by mail you write as before, and the room stays archived |
| The bot | Answers as before in those apps, and to the other people in the room. A task that was running goes on |
| Alerts | No unread count, no alert on your phone, and not part of the number on the app's icon |
| All, Unread and Starred | Its messages are left out. Your stars are back when you unarchive it |
| Search | [Finds it](search.md#sources), marked "archived" |
| Questions, held mail, failed tasks | Still under the bell, where Open leads to the room. You can answer a question in the room too |
| An email thread | You get [a note](messaging/email.md#the-note-in-the-private-chat) only for what needs you |
| Jobs, briefings and assignments | Go on writing there if they name the room |
| As your default room | [Passed over](delivery-routing.md#the-default-room) until you unarchive it |
| Messages waiting to be sent | Kept in this browser as long as [any other](#sending-while-a-turn-runs), and back when you unarchive the room. One that says "Couldn't send" is gone |

Unarchiving marks the room as read. Talk and WhatsApp notify you by the settings in those apps, which an archive does not change.

With every room archived, the page says "No room is open" and has a New room button.

## States of a message

| Shown | Meaning |
|---|---|
| Sending… | On its way to the server |
| Waiting to send | Written while a turn was running. It goes out when the turn ends normally |
| Waiting for a connection | Written while the server could not be reached. It goes out by itself when it can be, while the room is open |
| Held — not sent | It goes out only when you press Send |
| Couldn't send. | The server refused it or did not answer. Retry sends it again |
| Working…, with tool names | A task is answering |
| A line with an action and a number | What the task did last, and how many steps it took. Open it for the list. A step that failed has a cross. A command that the model did not describe is "Running a command", and "Private request" is a step whose content is not shown |
| Retried as #N | The failed or stopped turn was run again as that task |
| Original message deleted | The message that this one replies to is gone |
| A small dot | You have not read it yet |

## Sending while a turn runs

| Rule | |
|---|---|
| Joined | Several waiting messages go out as one, with a blank line between them and all their files |
| Sent apart | A command, a held message, a reply to another message, a file that still waits for a connection, and what would make the message too long |
| Held | After Stop, after a failure, while the turn waits for an approval, after a reload, and after more than a day without a connection |
| Order | As written. A message behind a held one waits for it |
| Limit | Ten in a room. After that the text stays in the field |
| Expiry | Deleted after seven days if it never goes out |
| Where | In this browser. Another device does not see them. Deleting the room deletes them |
| Edit | Puts text and files back in the field, once the field is empty |
| Remove | Deletes the message. A file it carried was already uploaded and stays on the server |

A command is answered at once, also while a turn runs, so `!stop` and `!steer` work.

## Message actions

| Action | Effect |
|---|---|
| Copy | The message as Markdown, without the tool steps. Not while it is being written |
| Star | Shows it under Starred. Only you see your stars |
| Reply | The bot gets the message you picked as what you are answering, up to its stored text. If it was deleted in the meantime, nothing is sent and your text comes back. Not in All, Unread and Starred, nor in rooms you cannot write in, archived ones included. In a room open in Talk it is a Talk reply as well |
| Delete | [Below](#what-deleting-removes) |
| Retry, Continue | On a failed or stopped answer. Continue is there when the turn had used tools. Both do what [`!retry` and `!resume`](commands.md) do |

The bot quotes the message it answers when something else was written after it.

A message can carry only files that you uploaded. Another person's file in a shared room, or one attached in Talk, can be a plain name without a link.

## Drafts

Text you typed and did not send, with the message it replies to, is kept for each room in this browser: 50 drafts, 30 days. Attached files are not part of it, and are gone from the field when you leave the room.

## Read marks

Opening a room marks it read. In All, Unread and Starred, a message counts as read after half of it was on the screen for half a second. A room is never marked read past a message that you have not seen there. When a room that is open in Talk becomes fully read, Istota marks it read in Talk too, [where it keeps your Nextcloud sign-in](configuration/core.md#web).

"Mark chat messages read in All and Unread" in Settings > Preferences turns off the second way.

Other people in the room do not see what you have read.

## Without a connection

| | |
|---|---|
| Kept in the browser | The latest 50 messages of the 20 rooms you looked at last, for 30 days, incognito rooms included |
| Not kept | Older messages, search, and the lists under All, Unread and Starred |
| Starting the app | The browser and the iPhone app both need a connection to open. On versions 0.10 and 0.11 of the iPhone app, the app opens without one |
| Files written offline | Kept with the message, up to 10 MB each and 50 MB together, and uploaded first |
| Signing out | The iPhone app deletes what it kept. **A browser keeps it** until you clear the site's data, or until it is out of date and chat is opened again |
| Clear offline data | In Settings > Preferences, in the iPhone app only. Messages that wait to be sent stay, but a file one of them carries is lost |

The browser or iOS can delete this storage by itself when space is short or the site was not used for a long time. What you had not sent is then gone.

## What deleting removes

A message, for everyone in the room:

| Removed at once | Stays |
|---|---|
| The message, from chat and from what the bot reads of the conversation | What the bot had already noted in a memory file |
| Its stars, and its entry in the search index | The task that belongs to it, with its text and log, until finished tasks are deleted, after [7 days](configuration/scheduler.md) unless set otherwise |
| Its copy in Talk, where Talk allows it | Files that were attached |
| | The [transcript](configuration/models-and-brain.md#brainnativesession_log) of the task on the native brain, 14 days unless set otherwise |
| | A task behind a [traffic finding](sandbox.md#findings), and the copy of its transcript, for up to 90 days. Admins can read both |
| | Backups, for as long as they are kept |

In a room with other people you delete only your own messages and the answers to them. A turn that is still running cannot be deleted. A failed or stopped answer is seen only by whoever asked, and only they can delete it.

A room, for everyone in it:

| Removed | Stays |
|---|---|
| Messages, stars, tasks and their logs, members and settings | Files that were attached, in `inbox/web-chat` in the files of whoever attached them |
| The room's folder with its notes | Transcripts of its tasks, up to 14 days |
| Every member's My notes about it | What the bot noted about a member elsewhere: `USER.md`, dated memories, facts and playbooks |
| Its entries in the search index, for every member and for people who have left | The search entry of something not asked here, such as a job of another room that was answered here |
| | Held mail, and what is under the bell |
| | The record of mails that were sent |
| | For an email thread or a WhatsApp group the bot is switched off in, [the switch](shared-rooms.md#while-the-bot-is-off) |
| | A copy of the latest messages in a browser in which chat was not open at that moment, until chat is opened there with a connection |
| | Backups |

Only the creator deletes a room. Anyone else is offered Leave instead. A room that is open in Talk, or that a group runs on WhatsApp, can be [archived](#archived-rooms) and not deleted. Deleting is refused while a member's task runs or waits in the room. If the search index cannot be cleared, nothing is deleted and the room stays. The notes folder can remain if the workspace cannot be reached at that moment.

## Incognito rooms

| | In an incognito room |
|---|---|
| Loaded | The room's conversation and its notes. Not `USER.md`, dated or recalled memories, facts, playbooks, pins or group notes |
| Remembered | Nothing outside the room. It is not in the search index or the nightly summaries. "Remember this" goes to the room's own notes |
| Refused | Search in memory, stored values, relay questions, assignments, commands about other rooms and personal commands such as `!search` and `!status` |
| Elsewhere | Other rooms cannot find it or read its tasks. It is not in the search dialog. `!confirm` and `!drafts` in other rooms do not list what waits in it |
| Members | One. No sharing, no Talk, no group |
| Deliveries | None. It cannot be a default room or a route, its log goes nowhere, and an alert the model writes in it is dropped |
| Still visible | In your list, in Unread and Starred, and in notifications on your phone, as its setting says |
| Tools | As everywhere. They can open the files of your workspace, `USER.md` too. The bot is told not to read or change your memory there |
| Read by | You. Admins see the logs of its tasks in the web app, and where they connected, and whoever runs the server can read all that is stored |

Deleting it removes more than for another room: also its entries in the index, the mails it held, its items under the bell and the record of its sent mails. The transcripts of its tasks go too, also the ones [kept for a finding](sandbox.md#findings), and the files attached in it. Those are in the room's own folder, sent or not. Backups, token counts without text and whatever a tool made stay. So does [the record of traffic](sandbox.md#the-record-of-traffic): which sites its tasks contacted and whom they wrote to, with no contents.

Files attached on version 0.58.0 or earlier are in `inbox/web-chat` in your files. Deleting the room removes the ones its messages name, unless another room, a task or a held mail uses the file. It cannot find a file that was never sent, a voice note, or a file of a deleted message.

If some part cannot be removed, the room is gone from the app all the same and the server logs it.

## Questions and held mail

| Card | Buttons | |
|---|---|---|
| Approval request | Approve, Decline | "Approval asked for" is the bot's own summary. After Approve the task runs again and is told that this was approved |
| Approval request that has closed | None | The question, how it ended and when, below |
| A question from your phone | None | "Reply by SMS to answer." or "Reply by WhatsApp to answer." |
| Held mail | Send, Edit, Discard | Shows recipients, subject and the whole text, and under "This task also" what else the task did. Recipients cannot be changed. Discard does not undo the rest |
| Held mail that is being sent | None | |
| Held mail whose send was interrupted | Dismiss | It may already have gone out. Dismiss closes the card and sends nothing |
| Network access | | [Hosts a job asks for](../how-to/automate/give-a-job-network-access.md) |

Held mail from a job, or from a turn further back than what is loaded, is listed above the conversation. An answer given on any surface closes the card everywhere.

The card holds the request alone: the paragraph that asks, with any text put up under it. The rest of the answer is above the card, as in any other turn, and so is a list of sources that stood under the request.

An approval request stays where it was asked, with one of these:

| It says | When |
|---|---|
| Approved | You approved it, here, under the bell or by typing yes |
| Declined | You declined it. The turn offers no Retry |
| Expired | Nobody answered in time |
| Not answered | Another message of yours or a newer question took its place |
| Not approved | The task was cancelled some other way |

The question, how it ended and when are kept for as long as the message they belong to. For an approved request that is the answer, and otherwise your own message, so deleting your message deletes them too. The steps shown above the question go with the finished task, after [7 days](configuration/scheduler.md) unless set otherwise, and so does Retry. For a task behind a traffic finding, both [stay longer](#what-deleting-removes). In a room with other people only you read the question. The others see that you were asked, where the bot then answered.

## Mail and messages from outside

A message from outside the room is shown with its origin and sender. How much of it, "Email from outside, in chat" in Settings > Preferences decides:

| In Settings | Value | Shown |
|---|---|---|
| Show the whole message | `full` | The whole text |
| Sender, subject and first line | `collapsed` | One line of it, which opens. The value unless set |
| Sender and subject only | `hidden` | None of the text |

An operator sets it with `istota user ensure --external-turn-display`. The text is shown as written, without formatting.

## Deliveries to web chat

Alerts and results routed to `web` appear as system messages in your default room, or in the room named in `web:<token>`. They start no task. See [Delivery routing](delivery-routing.md).

## Used by

- [How to use web chat](../how-to/chat/use-web-chat.md)
- [How to start an incognito room](../how-to/chat/start-an-incognito-room.md)
- [How to share a room](../how-to/chat/share-a-room.md)
