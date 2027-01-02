---
sidebar_label: Relay questions
---

# Relay questions

A relay question is one that the bot puts to another user of the same install on behalf of a user. The explicit reply comes back unchanged. The `!relay` commands are in [Commands](commands.md).

## The skill

```bash
istota-skill relay ask USER_ID --request-key KEY [--via room|whatsapp|sms] "question"
istota-skill relay list
istota-skill relay status REQUEST_ID
```

`KEY` has 1 to 64 ASCII letters, digits, dashes and underscores. The same key with another text is refused. The bot runs these itself. A user asks in words.

## From where

| Can start one | Cannot |
|---|---|
| A private web or Talk room, the user's own WhatsApp or SMS chat | A shared or incognito room, email, the command line, `istota repl`, a scheduled job, a subtask |

## Approval

A question is held until the asker approves it. The preview shows the recipient, the destination, the exact text, where the answer goes, and the expiry. Approval releases that question and nothing else. One asked by SMS is not approved by SMS.

It is sent without approval when all of this holds:

- the asker wrote the request in web chat, Talk or WhatsApp
- that message names the recipient by user id or display name, as a whole word of two or more characters. File names and earlier messages do not count
- the ask is the task's first and only tool call, and a plain command with the text in it
- the task is not running again after an approval

`!relay show` says which way a question was released.

## Destination

Chosen when the question is asked. The first that applies:

1. The recipient's setting, in Settings → Delivery, "Questions from other users". If what they chose does not work any more, their default room.
2. What the asker named (`--via`). If the recipient has none, the ask is refused.
3. The recipient's [default room](delivery-routing.md#the-default-room), which has to be a room that only they are in. None is made for it.

If the destination changes before the question is sent, the question fails. It is not sent elsewhere.

A question in a room is shown in web chat, and in Talk if the room is open there. It is in the recipient's [notifications](notifications.md) until it closes. The push names the asker and not the question. A question by WhatsApp or SMS has no push of its own.

## What is shared

| Who | Gets |
|---|---|
| Recipient | The asker's name and user id, and the question. Nothing else of the asker's chat or memory |
| Asker | The recipient's user id and name, and the text of the reply. Also where the question goes: the name of the recipient's default room, WhatsApp or SMS, or that the recipient has no WhatsApp or SMS here. Nothing else the recipient writes |
| The recipient's bot | The question, the reply and what became of it, as an ordinary task for the recipient |

## Answers

| Where the question is | Answered by |
|---|---|
| Room | A reply to it, or `!relay reply ID TEXT` in that room |
| WhatsApp | A quote of it, or `!relay reply ID TEXT` there |
| SMS | `!relay reply ID TEXT` there |

- The first answer counts. A second, an empty or too long one, a photo, and one to a closed question are not passed on, and the recipient is told.
- A reply to a question never confirms another task, whatever it says. In a room, a reply that starts with `!` is run as a command.
- A reply starts a task for the recipient, also when it was not passed on. `!relay reply` in a room starts none.

The answer goes to the conversation that the question came from. If it cannot be delivered, or others now read that conversation, the asker gets a notice without the text, and reads it with `!relay show` in a private chat other than SMS. It is not sent to another conversation. An answer that may have arrived is not sent twice.

## Limits

| | |
|---|---|
| Length | 2,000 characters. A question that would not arrive whole is refused, never cut |
| First send | Within 10 minutes of the release |
| Expiry | 24 hours after the release |
| Open questions | One from a user to the same other user. 10 for each asker, 20 for each recipient. Held ones count |
| Text kept | 30 days after the question closes |
| `!relay list` | The newest 50, asked and received |

WhatsApp and SMS add their own rules: opt-out, the [service window](messaging/whatsapp.md#the-service-window) and budgets.

## Blocking and cancelling

A block stops one user's questions to the one who set it, and not the other way. It closes the open ones. Admins cannot get around it. The asker is told that the recipient is not available. No other cause gives that answer, so they can tell that it is a block. A question that was delivered stays where it is.

The asker and the recipient can both cancel an open question. When a question of theirs could not be delivered or was closed, the asker gets a "Relay update" that does not say why.

`STOP` by WhatsApp or SMS stops everything the bot sends there. `START` does not lift a block.

`!relay` commands work only in a private chat. In Talk, Istota first asks Nextcloud who is in the conversation, and refuses when it gets no answer.

## Refusals

| Code | Meaning |
|---|---|
| `unknown_user` | No user with that id |
| `use_send` | It is the asker's own id |
| `recipient_unavailable` | The recipient takes no questions from this user |
| `recipient_not_on_whatsapp`, `recipient_not_on_sms` | Not set up for the recipient |
| `whatsapp_unavailable`, `sms_unavailable` | Not set up on this install |
| `recipient_has_no_private_room` | No default room that only the recipient is in. Rooms they archived do not count |
| `relay_already_open` | There is an open question to this user |
| `relay_limit` | Too many open questions, of the asker or for the recipient |
| `confirmation_pending` | Another question of the task waits for approval |
| `unsupported_origin`, `incognito_room` | Not possible from this conversation |
| `audience_unavailable` | The list of people in the Talk conversation could not be read. Try later |
| `invalid_text`, `invalid_rendering`, `invalid_preview` | Empty or too long, for the question or for where it goes |
| `invalid_via`, `invalid_request_key`, `request_conflict` | An unknown way, a bad key, or a key that was used for another text |

A refused ask stores nothing.

## Used by

- [How to ask someone a question through the bot](../how-to/chat/ask-someone-a-question.md)
- [Commands](commands.md)
