---
sidebar_label: SMS
---

# SMS

How the bot receives, answers and sends text messages, through Twilio or Telnyx. The settings are in [`[sms]`](../configuration/messaging.md#sms).

A text is weak proof of who sent it: a sender can be forged, a SIM card swapped or copied, and texts are not encrypted on their way. So a text can do less than a message in the web app, in Talk, on WhatsApp or by mail. This page lists what it can.

## Who can text the bot

An admin gives a user one number. It is written as `+`, country code and number, and belongs to one user only.

- A text from that number runs as that user. From any other number it starts nothing and is not kept. The log has a fingerprint and the last four digits.
- **Whoever holds the number can write as the user, and reads the answers.**
- Pictures get "MMS is not supported. Please resend the request as text."

## What a text can reach

| | |
|---|---|
| Always | Web search and reading web pages, and the skills `assignment` (list, show and pause), `calendar` (read and edit), `markets`, `skills`, `transcribe`, `whisper` and `webui` (links to pages of the web app) |
| Loaded | `USER.md` and the user's skill additions |
| Not loaded | Memories, remembered facts, playbooks |
| Out of reach | The user's files, memory, groups' folders and notes, mail, credentials, the browser's sign-ins, and every other skill |

A user adds skills in Settings > Preferences, under Text messages, which is there when they have a number. An operator can set the list in the user's settings under "Also available to text messages", or in a [settings plan](../settings-plan.md) as `weak_turn_scopes`.

These can never be added: `files`, `memory`, `recall`, `memory_search`, `developer`, `devbox`, `email`, `google_workspace`, `wallet`, `location`, `schedules`, `reminders`, `heartbeat`, `tasks`, `kv`, `scripts`, `briefings`, `briefings_config` and `network_access`. They reach mail, money, location or stored memory, ask for more access, or make work that runs later as the user with nobody there to ask.

Without a [sandbox](../sandbox.md), the workspace is not closed off by the system.

A reminder or job made elsewhere can still deliver by SMS.

## Approvals

| A question | By text |
|---|---|
| Asked by text in this chat | `yes` or `no`, or the same in other words and any language while it is the last thing in the chat. `!confirm` lists these questions only |
| A relay question, a post into a room, a purchase, a recovery code, a location share, a web address that was held, an assignment waiting for activation | `no` only. `yes` gets "This needs approval on the web, in Talk or in WhatsApp. It's in your notifications.", and the question goes on waiting |
| Of a scheduled job that has this chat as its room | The same |
| Waiting in another chat | Not listed. Its number is answered as one that does not exist |

Any other text while a question waits cancels it. A text sent before the question is still answered, and if that leads to a new question, it takes the place of the older one. `yes trust` approves what a text may approve, and trusts nobody.

What a text cannot approve is approved with the buttons under the bell, or on the question's card in web chat.

## What a text cannot ask for

| Request | Answer |
|---|---|
| A web address that [fails a check](../sandbox.md#when-an-address-is-held), where the install holds those | It is not opened, and nobody is asked |
| A purchase, a recovery code, a location share | "This can't be asked by SMS. Ask from the web, Talk or WhatsApp." Also when skills were added |
| A [relay question](../relay.md), a post into a room | Always held for approval, which a text cannot give |
| A [secret link](../credentials.md#secret-links) | Goes to another private chat. Without one, none is sent |

The [commands that work by text](../commands.md#by-sms) show and stop things. Any other gets "!name can't be used by SMS. Use the web, Talk or WhatsApp." `!retry` and `!resume` are among those, since a task of an SMS chat cannot be run again.

## The room in web chat

The first text makes a room named SMS. It has all texts, answers, commands and their replies, and the alerts and job results sent there, also those whose sending failed.

| | |
|---|---|
| Writing | On the phone only. Nothing in the web app sends a text |
| Name | Can be changed |
| Readers | The user alone. Nobody can be added |
| Default room | Never chosen by itself |
| Deleting it | Deletes the older SMS tasks too. Refused while one runs or waits. The next text makes a new room |

## Opting out

The provider answers these words, and Istota records them for the number. It sends no answer of its own.

| Text | Effect |
|---|---|
| `STOP`, `STOPALL`, `UNSUBSCRIBE`, `CANCEL`, `END`, `QUIT` | Nothing is sent to the number |
| `START`, `UNSTOP` | Sending is on again |
| `HELP`, `INFO` | None |

What the provider reports as its opt-out counts, if it sends that. A send that the provider refuses because of an opt-out records one too. The record stays when the provider changes. **A text still runs as a request after `STOP`.** Its answer is in web chat.

## What the bot sends

- One text for each answer, in up to `max_segments` parts (6). A longer one is cut and ends with "[Reply shortened. Send a narrower follow-up.]".
- A part has 160 characters, or 153 when there are several. With a character outside the basic SMS alphabet, such as an emoji or many accented letters, it is 70, or 67.
- Markdown is turned into plain text. Links stay.
- An answer comes from the number that was texted, anything else from `default_sender_number`.
- It goes to the user's own number only. A number written into a [destination](../delivery-routing.md) is never used. The destinations `all` and `both` do not include SMS.
- A relay question by SMS is sent whole or not at all. It is answered with `!relay reply ID text`.

## Delivery states

Istota sends each text once. Nothing is sent again by itself, or through the other provider.

| State | Meaning |
|---|---|
| Accepted, queued, sent | The provider has it. Not yet delivered |
| Delivered | The provider reports delivery |
| Delivery unconfirmed | Telnyx got no confirmation from the carrier |
| Failed | Refused by the provider or the carrier |
| Delivery unknown | The connection broke during sending. **It may have arrived** |
| Blocked by opt-out | Not tried |
| Blocked by a hold on the number | Not tried. The number is also the user's on WhatsApp, where it is [on hold](whatsapp.md#a-number-on-another-phone). Until it is confirmed, texts from it are ignored too, except `STOP` and `START` |
| Unconfigured | Not tried. No number, or settings are missing |

A text that was not delivered raises an alert on another channel. The answer is in the room in any case.

## Webhooks

| | Twilio | Telnyx |
|---|---|---|
| Address | `https://<hostname>/webhooks/sms/twilio` | `https://<hostname>/webhooks/sms/telnyx` |
| Checked | Signature over the address and all fields, account, Messaging Service, number | Signature over the body and time, Messaging Profile, number |
| Delivery reports | To the same address. Istota names it with each text it sends | The same |
| Largest request | 64 KiB and 100 form fields | 64 KiB |

`<hostname>` is `[site] hostname`, or `public_hostname` where that is set. A wrong signature or id gets 403.

## Changing the provider

Numbers, rooms, opt-outs and history stay. A provider that is not active but has complete settings can still deliver its last reports. What it receives is ignored. Without its settings, the reports are refused and those texts keep their last state.

## Used by

- [How to connect SMS](../../how-to/connect/connect-sms.md)
- [How to use Istota by text or WhatsApp](../../how-to/chat/use-istota-by-text-or-whatsapp.md)
- [Notifications](../notifications.md)
