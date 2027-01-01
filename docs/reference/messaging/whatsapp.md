---
sidebar_label: WhatsApp
---

# WhatsApp

How the bot receives, answers and sends on WhatsApp. An install has one number and one adapter: `baileys`, a session paired with a phone, or `whatsapp_cloud`, Meta's Cloud API. The settings are in [`[whatsapp]`](../configuration/messaging.md#whatsapp), the commands of an operator in [`istota whatsapp`](../cli/istota.md#whatsapp).

## What each adapter does

| | `baileys` | `whatsapp_cloud` |
|---|---|---|
| Receives through | A sidecar, the `whatsapp-baileys` container, over a local socket | `/webhooks/whatsapp`, signed by Meta, bodies up to 256 KiB |
| Text, photos, voice notes, audio files in | Yes | Yes |
| GIFs in | Yes | No |
| Pictures out | One in each answer | No. The description is sent |
| Groups | [Yes](#groups) | No |
| Yes and No to a question | Typed | Buttons, or typed |
| [Service window](#the-service-window), [billing stop](#limits-on-cost) | No | Yes |

## Who can write

An admin gives a user a number. The first message from it enrolls them.

| Shown in the user's settings | Meaning |
|---|---|
| Unbound | No number |
| Waiting for first message | A number, and nothing has come from it on this adapter |
| Enrolled · Baileys, Enrolled · Cloud API | Known by the account's id. On Baileys the id contains the number, on the Cloud API it is WhatsApp's own |
| On hold | The number was [set up on another phone](#a-number-on-another-phone), and nobody has confirmed it |
| Opted out | Sent `STOP` |

- After enrolling, the id decides. A number that later writes from another phone or account is [put on hold](#a-number-on-another-phone).
- "Reset identity" forgets the id and ends a hold, and the next message from the number enrolls again. A changed number also forgets the opt-out and the service window.
- A message from anyone else starts nothing and is not kept. The log has a fingerprint of the sender. On Baileys, the sidecar has fetched a photo or voice note by then, and it is deleted.

## A number on another phone

A phone number can change hands. When WhatsApp is set up for the user's number on another phone, Istota puts the number on hold until somebody confirms that it is still the user's. It also happens when the user changes phones or installs WhatsApp again, because the two look the same from outside.

| How it is noticed | Adapter |
|---|---|
| WhatsApp reports that the number is on another main phone | `baileys` |
| The main phone's encryption key is another one | `baileys` |
| The WhatsApp account behind the number is another one | Both |

While a number is on hold:

- Nothing from it runs as the user: no request, command, answer or file. What was sent in this time is not kept, and has to be sent again. In a group, the messages are recorded like those of a guest, and not answered.
- Nothing is sent to it, except the replies about the hold. Questions and private notes go to the user's web chat or Talk instead, and alerts to the user's other channels.
- If the user has the same number for [SMS](sms.md), that is on hold too.
- The user gets a [notification](../notifications.md), and the admins an alert.

To the next message in the private chat, Istota replies that the number was set up on another phone and that it has mailed a code to the account holder. The code goes to the address the user signs in with, or else to the first address in their profile. The reply names neither the user nor the address.

| Who | How to end the hold |
|---|---|
| The user | Send the code from the mail in the same chat |
| The user | "It's my number" on the notification, or `!whatsapp confirm` in a private Talk room or web chat |
| An admin | [`istota user ensure --name NAME --confirm-whatsapp-number`](../cli/istota.md), or `--clear-whatsapp` if the number belongs to somebody else now. If it is also the user's SMS number, that has to be changed or cleared with it |

- A code is valid for as long as [`auth_step_up_ttl_minutes`](../configuration/core.md#web) says, and for five attempts. Istota mails at most five in an hour. If the number is set up on yet another phone in the meantime, the code no longer works, and a new one is mailed.
- When there is no address, or mail is off, the reply says to confirm in the web app or in Talk.
- The hold does not end by itself.
- A group that the bot joins in the meantime gets no room through this user.

What Istota cannot notice: a number that changed hands before the user's own phone had written to the bot, and somebody who has both the number and the mailbox. **Remove a number from the user's account before it is given up.**

## What can be sent to the bot

| | |
|---|---|
| Text | A request, an answer, or a [command](../commands.md) |
| Photo | JPEG, PNG, GIF, WebP, HEIC. The caption is the request. Without one, the bot looks at the picture and answers |
| Voice note or audio file | Ogg, MP3, AAC, M4A, WAV, FLAC, WebM. It is [transcribed](../transcription.md). The words are never taken as a command, a yes or a `STOP` |
| GIF (Baileys) | Up to four frames are put side by side in one picture. At most two minutes, 3,000 frames and 4K |
| Video, document, sticker, contact, location, poll, AMR audio | "That WhatsApp message type is not supported yet. Please resend the request as text." |
| Reaction, edit, deletion | Ignored |

A file may have 16 MB. The format is read from the file itself. One that cannot be fetched gets "That image could not be fetched. Please send it again.", or the same for a voice message or a GIF.

A copy goes to `inbox/` in the user's files. That of a voice note is deleted once the task has completed with a transcript, and the room in web chat then shows the words.

| Whole message | Effect |
|---|---|
| `STOP` | "You will get no further WhatsApp messages. Send START to resume." Then nothing is sent to this user on WhatsApp, and what they write is ignored, except a yes or no to a waiting question |
| `START` | Sending is on again |
| `HELP` | A fixed text that explains the bot |

These work in the private chat only. An opt-out stays when the adapter changes.

## What the bot sends

- One message for each answer, up to 4,096 characters. A longer one is cut and ends with "[Reply shortened. Send a narrower follow-up.]". On Cloud, a question for approval has room for 1,024.
- Markdown is turned into plain text.
- A picture is one from the user's own files: PNG, JPEG, GIF or WebP. It is sent as a copy without location or camera data, at most 2,048 pixels on the long side, with the answer as its caption. A text over 1,024 characters follows as a message of its own. Other pictures in the answer are replaced by their descriptions.
- An answer, or a question for approval, quotes its message when others came in between. On Baileys this works for the last 256 messages, until the sidecar restarts.
- Files other than pictures are not sent.

A task can also send its user a separate message on WhatsApp, up to 2,000 characters and with a picture if wanted, while the answer goes to the room it was asked in. It goes to the user's own number only. Messages to other users are [relay questions](../relay.md), and there is no way to send to an arbitrary number: a number in a [destination](../delivery-routing.md) such as `whatsapp:+15551234567` is never used. The destinations `all` and `both` do not include WhatsApp.

## The room in web chat

The first message makes a room named WhatsApp. It has all messages, answers, commands and their replies, and the alerts and job results sent there, also those whose sending failed.

| | |
|---|---|
| Writing | On the phone only. What you write in the web app is not sent to WhatsApp. The one thing that is: the answer to a WhatsApp task that you run again with [`!retry`](../commands.md) from another room, within the [service window](#the-service-window) on Cloud |
| Name | Can be changed |
| Readers | The user alone. Nobody can be added |
| Default room | Never chosen by itself |
| Deleting it | Deletes the older WhatsApp tasks too. Refused while one runs or waits. The next message makes a new room |

## Questions in the chat

| Answer | Applies to |
|---|---|
| `yes`, `no`, or the same in other words and any language | The question asked in this chat, while it is the last thing there. With two waiting, the bot lists both |
| `!confirm <id> yes`, `!confirm <id> no` | The question with this number |
| A reply to the notice of a [held mail](email.md#held-drafts) | Sends or discards the mail |

A question of a scheduled job that has this chat as its room waits under the bell. A plain yes does not answer it, and the reply names the command that does.

Messages you sent before a question came are still answered. If one of them leads to a new question, it takes the place of the older one.

A yes or no is not used, and the bot asks for it again, when it:

- was sent before the open question reached the chat
- quotes a different question
- arrives more than ten minutes after it was sent

## Groups

Baileys only. A group in which at least one user of the install is a member becomes a [shared room](../shared-rooms.md): who is host and who is a guest, when the bot answers, what it can reach and what happens when the host leaves are described there. **Every message in the group is recorded**, whoever wrote it, until the bot is [switched off](../shared-rooms.md#while-the-bot-is-off) or removed. A group with no user in it is ignored. If its room is deleted in web chat, the next message from a user makes a new one, unless the bot was [switched off](../shared-rooms.md#while-the-bot-is-off): then it stays off.

What is particular to WhatsApp:

| | |
|---|---|
| Members | Those whose number belongs to a user. Others are guests. Someone whose number is added later is a member from their next message |
| Commands | The reply goes to the member's private chat. A task run again with `!retry` or `!resume` answers in the group |
| The host leaves | The bot leaves the group too, unless a group of the install [runs the room](../groups.md#rooms-on-talk-and-whatsapp) and an owner of it is there |
| `STOP`, `HELP`, unsupported files | No reply in the group. An opt-out in the private chat does not stop answers in groups |
| Sending there | Only the group's own answers, and [posts](../shared-rooms.md#private-replies) approved by a member. No jobs, alerts or messages from other rooms |
| Web chat | Members read it. Writing is on WhatsApp only, and nobody can be added from web chat. A waiting question can be answered in web chat too |

**Photos, GIFs and voice notes in a group.** The sidecar fetches each one as it arrives. What becomes of it depends on who sent it:

| File | What happens |
|---|---|
| From a member, in a message the bot answers | Opened. A copy goes to that member's `inbox/` |
| From a member, not for the bot | Deleted. The room has a line that says what was sent, with the caption |
| From a guest | The same. **It is never opened**, also not later |

A member can have a file from a member opened afterwards. Either they quote it in a message to the bot, up to a day later and only among the last 256 messages. Or it is their own, and they address the bot within two minutes, before it has answered anything else. The copy goes to whoever asks. A photo or GIF without a caption waits 30 seconds for its sender's next message (`group_bare_file_hold_seconds`).

## After an outage

| | |
|---|---|
| Istota restarts, the sidecar runs on | The sidecar keeps up to 100 messages for up to four minutes. More are lost, and `sidecar.log` says "reached nobody" |
| The sidecar restarts | What it was holding is lost |
| A message arrives over ten minutes after it was sent | It is answered in one reply for each chat, together with all the others. In a group, a guest's messages apart from those of members. `catch_up_after_seconds` sets the ten minutes |

## Delivery states

Istota sends each message once. Nothing is sent again by itself, and there is no change to the other adapter.

| State | Meaning |
|---|---|
| `accepted`, `sent`, `delivered`, `read` | As WhatsApp reports. `accepted` is not yet delivered |
| `failed` | Refused, or the connection was closed. It did not go out |
| `unknown` | The connection broke during sending. **It may have arrived** |
| `window_closed`, `budget_exhausted`, `billing_blocked` | Not tried, on Cloud: [window](#the-service-window), [monthly cap or billing stop](#limits-on-cost) |
| `opted_out` | Not tried. The user sent `STOP` |
| `number_held` | Not tried. The number is [on hold](#a-number-on-another-phone) |
| `unconfigured` | Not tried. No number, or settings are missing |

A message that was not delivered raises an alert on another channel than WhatsApp. The answer is in the room in any case.

## The service window

Cloud only. Istota treats the window as open for 23 hours and 55 minutes after the user's last message. Meta decides in the end, and can refuse a message that Istota thought allowed.

When it is closed, a message is not sent. With `billing_policy = "allow_paid"` and an approved template, the template carries the answer, as one line of up to 900 characters. Istota never makes, changes or chooses a template. A question sent this way has no buttons and is answered by typing.

## Limits on cost

Cloud only.

| | `free_guard` | `allow_paid` |
|---|---|---|
| Templates | Never | When the window is closed. **Not capped** |
| Attempts in a month | `monthly_service_attempt_limit`, 900 unless set, 1,000 at most | The same setting, `0` for no cap |
| First message that Meta reports as billable | Stops all sending until `istota whatsapp billing-unblock`, or until the policy is `allow_paid` | Nothing |

The cap counts attempts, failed ones included, by calendar month in `business_timezone`. It does not count templates, or what other programs send from the number. When it is used up, answers inside the window are refused, while templates still go out.

## The paired session

Baileys only.

| | |
|---|---|
| Where | `/data/db/whatsapp/whatsapp-baileys-session` in the `whatsapp` volume, readable by the service alone. `[whatsapp.baileys] session_dir` moves it |
| What it is | **Full access to the WhatsApp account.** It ends when the device is unlinked on the phone |
| Older sessions | `whatsapp-baileys-session.<time>` beside it, one for each new pairing. Each is a credential too. Istota deletes none |
| Backups | Not included. After a restore to a new machine, pair again |
| `sidecar.log`, in the same directory | Each closed connection with its status code |

| State | What Istota does |
|---|---|
| Unlinked by WhatsApp or on the phone | Alerts the admins and refuses to send. The sidecar tries again at growing intervals up to an hour, until the session is replaced |
| Another client uses the session (440) | After five closes in ten minutes it stops, and alerts. It tries again after 15 minutes, then twice more an hour apart, and then gives up with a second alert |
| Closed for another reason | Tries again after 3 seconds, and then less often, at most every five minutes |
| WhatsApp refuses the version of the client (405) | Looks up the current version. Tries again after 30 seconds, and then less often, at most every 15 minutes |
| Not connected for 15 minutes | One alert. It closes when the session is open again |

[How to fix a WhatsApp session](../../how-to/operate/fix-a-whatsapp-session.md) has the steps for each.

### Pairing

| | |
|---|---|
| Who | An admin in Admin > Connections, or an operator with `istota whatsapp pair` |
| How long | Five minutes from when Istota takes up the request (`pairing_window_seconds`). The code changes about every 20 seconds |
| Old session | Moved aside before the first code. If nobody scans, it stays aside and nothing is linked |
| Again | Refused within ten minutes of the last one |
| The code | Gives full access to the account. The web app shows it as a picture. Between the processes it is in a private file, and not in the database or a backup |
| Off in the browser | `pairing_enabled = false`. The terminal still works |
| Records | A notice to the admins says who paired and when |

## Changing the adapter

| | |
|---|---|
| Stays | Users' numbers, opt-outs, rooms, history, the records of what was sent |
| Is learned again | Each user's identity, from the first message after the change. There is one alert for each |
| Discarded | The service window, when changing to Baileys |
| Lost, when leaving Cloud | Messages and delivery reports that Meta still holds. The callback answers 404 from then on |

With `enabled = false` nothing is received or sent. All of the above is kept, the paired session too.

## What doctor checks

`istota doctor --only whatsapp.` looks at this install, and asks Meta nothing. Each check is in the [list](../doctor-checks.md). `whatsapp.baileys_bridge` has an answer only in the daemon, so read it in Admin > Health.

## Used by

- [How to use Istota by text or WhatsApp](../../how-to/chat/use-istota-by-text-or-whatsapp.md)
- [How to connect WhatsApp by pairing](../../how-to/connect/connect-whatsapp-by-pairing.md)
- [How to connect WhatsApp through Meta](../../how-to/connect/connect-whatsapp-through-meta.md)
- [How to fix a WhatsApp session](../../how-to/operate/fix-a-whatsapp-session.md)
- [How to share a room](../../how-to/chat/share-a-room.md#use-it-in-a-whatsapp-group)
