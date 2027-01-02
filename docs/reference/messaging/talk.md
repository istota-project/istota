---
sidebar_label: Nextcloud Talk
---

# Nextcloud Talk

How the bot takes part in Talk. It does so as an ordinary Nextcloud user, and not through Talk's bots. The settings are in [`[talk]`](../configuration/messaging.md#talk), those for reading in [`[scheduler]`](../configuration/scheduler.md).

## Who is who

| In Talk | For Istota |
|---|---|
| A Nextcloud user whose user name is a user ID in Istota | That user |
| Any other Nextcloud user, a guest, someone from another Nextcloud | A guest |
| The user named in `bot_username` | The bot |
| Another bot | A bot. It is recorded and never answered |

## When it answers

In a conversation of two it answers everything. In one with more people the rules for [shared rooms](../shared-rooms.md#when-a-message-is-answered) hold: it records every message, answers when it is mentioned or one of its messages is replied to, and decides about the rest as the room is set. Mentioning everyone does not address it.

| Message | |
|---|---|
| Only a mention of the bot, alone with it | Ignored |
| `@bot !help` | The command, as without the mention |
| `@bot yes` | Answers a waiting question |
| A mention of someone else | Read as `@` and their name |

A new conversation is noticed within a minute or so. When Talk reports that somebody was added or removed, or that guests are allowed or no longer allowed, Istota looks up at once who is in the conversation. A guest who joins through a link and a person invited by mail are reported by nothing: Istota sees them when they write, or at the next message after at most five minutes. Such a guest who leaves again counts as present for up to five minutes longer. In a conversation that receives your alerts, log, briefings or job results, it looks every five minutes without a message.

## The answer

| | |
|---|---|
| While it works | One message that it edits, with the last step and the time. `progress_updates` turns that off, `progress_show_tool_use` and `progress_show_text` choose what is shown. For a guest's message it shows no steps |
| Length | One message up to 30,000 characters. A longer one is split |
| Quote | When something else was posted since the question |
| Mention | In a group, of the user who asked in Talk. Not for a guest, or for a message written in web chat |
| Reaction instead | For thanks and similar, in a [friendly room](../shared-rooms.md#acknowledgements) |
| Failed job or briefing | No error message in the conversation. It is in the logs |

## Questions

A question that waits for approval is answered with yes or no, or in other words and any language while it is the last thing in the conversation. A reply to the question itself works too. A yes or no written before the question, or as a reply to a different one, is not used, and the bot asks for it again. When a message you sent earlier leads to a new question, it takes the place of the older one. A question from another room is answered there, with `!confirm <id>`, or under the bell. `yes trust` has to be written like that.

In a private conversation there are also notices with a one-use link, for [held mail](email.md#held-drafts) and for a [job that asks for network access](../../how-to/automate/give-a-job-network-access.md). The first reply to a notice about one mail can send or discard it. A job's request is decided through the link only.

## Files

A file that is posted where the bot reads is attached to the request. Voice messages are [transcribed](../transcription.md) first.

| Workspace | |
|---|---|
| In Nextcloud | The file is read where Talk put it, in the bot's `Talk/` folder. If it does not show there yet, it is fetched as below |
| In Nextcloud, in a folder of its own (`dav_prefix`), or on the machine | It is fetched into `Channels/<token>/media/<message id>/` in the workspace. A file over `attachment_max_mb` (50) is skipped, and the bot answers without it. It is deleted after `attachment_retention_days` (30) |

A file from your own folder in the bot's workspace is read from there. Any other file that the bot owns, such as one from a group's folder or from another user's, is not opened, and neither is a file while Nextcloud does not answer. The bot then answers without it.

## Rooms in web chat

A conversation with the bot is also a room in web chat, for each user who is in it. Messages written on either side show on both. In web chat it can be [archived](../web-chat.md#archived-rooms) and not deleted.

## How messages reach Istota

| | |
|---|---|
| By asking (the default) | Every 10 seconds (`talk_poll_interval`) Istota looks which conversations have something new and reads those. Every five minutes (`talk_poll_full_sweep_interval`) it reads all |
| By [signaling](../configuration/messaging.md#talksignaling) | Nextcloud reports each message at once. Every five minutes (`room_sync_interval`) Istota compares, in case it missed one |

Only one of them is in use, and Istota does not change to asking when signaling fails.

## Alerts and logs

Which conversation gets alerts and the detailed log is in [Delivery routing](../delivery-routing.md).

## Used by

- [How to connect Nextcloud Talk](../../how-to/connect/connect-nextcloud-talk.md)
- [How to run the Talk signaling server](../../how-to/connect/run-the-talk-signaling-server.md)
- [How to share a room](../../how-to/chat/share-a-room.md#use-it-in-a-talk-group)
