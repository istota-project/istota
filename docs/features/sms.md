# SMS

Istota can receive requests and send final replies through Twilio or Telnyx. SMS is one provider-neutral surface: user phone assignments, task history, routing, opt-out state, and delivery records do not change when the provider changes.

Your SMS conversation has a room. The first text you send creates a room named SMS, which you can rename; later texts keep using it. The conversation is recorded there: your texts, the answers, confirmation exchanges, the replies to `!commands` you text, and scheduled jobs and alerts sent to you by SMS, including ones whose send was blocked. Within a minute of the room being created, Istota copies your earlier texts and their answers into it, and the assistant recalls memories from those earlier texts there.

In web chat the room is marked with a phone icon and is read-only: there is no composer, and a question the assistant asked you by text says to reply by SMS. A question SMS may not approve is answered from the notification bell instead (see [Approvals](#approvals)). Your own texts show as yours, with a "Sent by SMS" line. Nothing written into the room is ever texted to you unless it was sent to SMS on purpose, so reading the room in web chat costs nothing. A reminder or scheduled job set up elsewhere to deliver by SMS is sent to your phone and also recorded in the room; you cannot set one up by text (see [What a text can reach](#what-a-text-can-reach)). The room is never chosen automatically as your default web room. Deleting the room also deletes the SMS task history from before it existed, and is refused while a task from that history is still running or waiting for an answer; your next text then creates a new, empty room. The room has one reader: web chat refuses to add anyone else to it.

## Identity and consent

Assigning a phone number gives that number authority to act as the user. Provider signatures prove which provider sent a webhook, but they do not prove that the same person still controls the SIM: a sender number can be faked, a SIM can be swapped or cloned, and a text crosses the carriers unencrypted. Whoever holds the number can talk to the assistant as you and reads every answer. Remove or change the assignment when a number is lost, transferred, or recycled.

Because of that, SMS is a weak surface, and the only weak surface Istota takes requests from. Your web session, Talk, WhatsApp and email are strong surfaces, and a text can do less than a message on any of them. The sections below say what a text can reach, which questions it can approve, what it cannot ask for, and which `!commands` work.

### What a text can reach

A request you send by text runs with a short list of skills. These are always available:

- `assignment`: list and show your [assignments](assignments.md), and pause one
- `calendar`: read and edit your calendars
- `markets`: market data
- `skills`: the skill list and a skill's instructions
- `transcribe` and `whisper`: read text in an image and transcribe audio
- `webui`: links to pages of the web app, such as the page where you can approve something

Web search and reading web pages also work. Everything else is out of reach: your files, your memory, your [groups](../reference/groups.md)' folders and notes, your mail, your credentials, the browser's saved sign-ins, and every other skill. `USER.md` and your per-skill additions still load, since a text cannot change them. Dated memories, recalled memories, knowledge facts and playbooks do not, because the text would be the search query and the answer goes to whoever holds the number. The assistant is told this, and says so when you ask for something a text cannot do.

You can add skills to the list in Settings → Preferences → Text messages. The card is shown only when a number is assigned to you. It lists the defaults as fixed and the skills you may add as checkboxes. An administrator can set the same list in a [settings plan](../reference/settings-plan.md) as the profile field `weak_turn_scopes`; a list set there is marked managed on the page.

Some skills can never be added: `files`, `memory`, `recall`, `memory_search`, `developer`, `devbox`, `email`, `google_workspace`, `wallet`, `location`, `schedules`, `reminders`, `heartbeat`, `tasks`, `kv`, `scripts`, `briefings` and `briefings_config`. They reach your mail, money, location or stored memory, run code with your repositories, or create work that runs later.

Reminders and scheduled jobs are on that list for the last reason. A job runs later as one of your own tasks, with nobody there to ask, and delivers its answer to the number. If a text could create one, a cloned number could set up a job that reads your mail an hour later and texts it back, which would undo every limit above. Set reminders and jobs from the web, Talk or WhatsApp; they can still deliver to you by SMS.

### Approvals

A text can approve only a question the assistant asked you by text, in your SMS chat. A bare `yes` or `no` answers that question, and `!confirm` by SMS lists and answers only those. While the question is still the last thing in the chat, an answer in your own words, in any language ("tak", "go ahead with it", "nie, zostaw"), answers it too: a small model reads that text and nothing else, never the question. Anything else it reads ("which ones?") is an ordinary message, and the question is cancelled as before. Questions waiting in web chat, Talk, WhatsApp or email are not listed and are not counted when you send a bare `!yes`, and naming one by id gets the same "not waiting" answer as an id that does not exist.

Some questions are never approved by text, even in your SMS chat: a relay question or room post, a purchase, a recovery-code fill, a location share, and an assignment waiting to be activated. `yes` to one of those answers "This needs approval on the web, in Talk or in WhatsApp. It's in your notifications." and leaves the question waiting. Approve it from the notification bell, which shows the full preview with a Confirm button. Where web chat shows the question's card, the card has the same Confirm. `no` declines it, since declining only stops something. An answer in your own words follows the same rules. `yes trust` by text approves what it may and trusts nobody, and `!confirm <id> trust` is refused.

A question a scheduled job asks in your SMS chat is not approved by text either. `yes` gets the same answer and leaves it waiting in the bell, and `no` declines it.

### What a text cannot ask for

A purchase, a recovery-code fill and a location share are refused when a text asks for them, with "This can't be asked by SMS. Ask from the web, Talk or WhatsApp." These refusals hold whatever skills you add. A relay question or a room post asked by text is always held for your approval, which you give on the web, in Talk or in WhatsApp.

A [secret link](../reference/credentials.md#secret-links) is never sent by SMS: asked for in your SMS chat, it goes to your default web room, your private Talk room or your WhatsApp chat, the first you have, and with none of them no link is sent. An assignment whose home room is your SMS chat still has its notices texted to you in full, ending with a line saying only pause works there.

### Commands

A text may read what its own turn could reach and may stop things. It may not start, release or widen anything, or read across your other rooms. `!help` by SMS lists only the commands that work by SMS, and any other gets "!name can't be used by SMS. Use the web, Talk or WhatsApp."

| Command | By SMS |
|---|---|
| `!help`, `!models`, `!usage`, `!skills`, `!untrust` | Work as anywhere. |
| `!status` | Lists only the tasks you asked by text in your SMS chat. |
| `!steer` | Steers the newest running task you asked by text in your SMS chat, never a scheduled job's. |
| `!stop` | Stops the task running in your SMS chat, or one named by id in that chat. |
| `!confirm`, `!yes`, `!no` | Only questions asked in your SMS chat; see [Approvals](#approvals). |
| `!brain`, `!room` | Show the setting; changing it is refused. `!room notes` is refused. |
| `!cron` | `!cron disable <name>` works; listing jobs and `!cron enable` are refused. |
| `!relay` | `reply`, `list`, `blocked`, `block` and `cancel` work; `show` and `unblock` are refused. |
| `!drafts` | `!drafts discard <id>` works, without naming the recipients or subject; listing and `send` are refused. |
| `!more` | Only for a task you asked by text in your SMS chat. |
| `!retry`, `!resume` | Only for a task you asked by text in your SMS chat, and running a scheduled job or briefing now is refused. Text-message tasks cannot be re-run from any chat today, so in practice neither works by SMS. |
| `!memory`, `!search`, `!export`, `!trust`, `!flagged`, `!unflag`, `!arr` | Refused. |

### Assigning a number

Phone numbers must use exact E.164 form and must be unique across users. Assign or clear one with the operator CLI:

```bash
istota user ensure --name alice --sms-number +15551234567
istota user ensure --name alice --clear-sms-number
```

Istota records STOP and START state by phone number, outside either provider's account. A provider switch therefore does not restore delivery to a number that opted out. HELP, STOP, and START are handled by the provider and recorded locally; Istota sends no second compliance response.

## Common configuration

Set the public hostname and common SMS block, then configure at least the active provider:

```toml
[site]
hostname = "assistant.example.com"

[sms]
enabled = true
provider = "twilio"                  # twilio | telnyx
service_numbers = ["+15551230000"]
default_sender_number = "+15551230000"
max_segments = 6
request_timeout_seconds = 10
```

`service_numbers` contains the numbers that may receive inbound messages. `default_sender_number` must be one of them. A direct reply prefers the number that received the request; other sends use the default. `max_segments` accepts 1 through 10. `request_timeout_seconds` accepts 1 through 30.

The sender's number must be assigned to a user before Istota accepts work from it. Unknown senders receive the provider's normal success acknowledgement, but create no task and leave no phone number or raw payload in the SMS tables.

Use a bare `sms` routing destination. `sms:+15551234567` is rejected because routing must not become an arbitrary-contact send API. Existing `all` and `both` destinations do not include SMS, so enabling the transport does not add paid delivery to old routes.

## Relay questions

Another user of the installation can send you a [relay question](../reference/relay.md) by SMS, when you or they choose SMS and your number is assigned. Answer it with `!relay reply RELAY_ID text`; SMS has no quoting, so an ordinary message is never an answer. The question is sent whole or not at all, within `max_segments`.

## Twilio setup

Create a Messaging Service, add every configured service number to its sender pool, and enable Advanced Opt-Out. Configure neutral provider-managed responses for START, STOP, and HELP because Istota deliberately sends no second compliance response. Configure both incoming messages and status callbacks to:

```text
https://assistant.example.com/webhooks/sms/twilio
```

Configure the provider block:

```toml
[sms.twilio]
account_sid = "AC..."
auth_token = "..."
api_key_sid = "SK..."
api_key_secret = "..."
messaging_service_sid = "MG..."
```

The Account SID and Auth Token authenticate inbound webhooks. Outbound sends use the restricted API key SID and secret. Istota does not fall back to the account Auth Token for sends. The Messaging Service controls the permitted sender pool.

Twilio signs the exact public URL and every form field. Do not point the provider at an internal container address or rewrite the path before it reaches Istota. If connection overrides are used, restrict retries to connection failures, timeouts, and server errors. An automatic retry after a normal client error is not useful.

See Twilio's [incoming message webhook guide](https://www.twilio.com/docs/messaging/guides/webhook-request), [webhook security guide](https://www.twilio.com/docs/usage/webhooks/webhooks-security), and [connection override guide](https://www.twilio.com/docs/usage/webhooks/webhooks-connection-overrides).

## Telnyx setup

Create a Messaging Profile, assign every configured service number, configure its opt-in and opt-out responses, and set its webhook URL to:

```text
https://assistant.example.com/webhooks/sms/telnyx
```

Configure the provider block:

```toml
[sms.telnyx]
api_key = "..."
public_key = "..."
messaging_profile_id = "..."
```

The public signing key authenticates the exact raw webhook body and timestamp. The API key authenticates outbound sends. The Messaging Profile identifies accepted inbound events and outbound policy. Keep separate profiles for separate programs because provider-managed opt-out blocking is profile-scoped.

Telnyx expects the webhook acknowledgement within two seconds. Istota verifies, records, and queues the event before acknowledging it; no model or provider API call runs on that request path. A failover URL may point to the same fixed endpoint on another instance only when both instances share the same database and task-claim guarantees.

See Telnyx's [inbound messaging guide](https://developers.telnyx.com/docs/messaging/messages/receive-message), [webhook event guide](https://developers.telnyx.com/docs/messaging/messages/receiving-webhooks), and [send guide](https://developers.telnyx.com/docs/messaging/messages/send-message).

## Deployment

Put the `[sms]` block and its provider block in `config.toml` and restart the stack. On a server the provider credentials can instead be files under `/srv/app/istota/secrets/`, which keeps them out of the config file: `istota_sms_telnyx_api_key`, `istota_sms_telnyx_public_key` and `istota_sms_telnyx_messaging_profile_id` for Telnyx, and `istota_sms_twilio_auth_token`, `istota_sms_twilio_api_key_sid` and `istota_sms_twilio_api_key_secret` for Twilio. The Twilio Account SID and Messaging Service SID stay in `[sms.twilio]`. The web service serves `/webhooks/sms/twilio` and `/webhooks/sms/telnyx` when SMS is on, or when a complete inactive provider block remains for callbacks; no compose profile is needed. Nginx is the public endpoint.

## Switching providers

Configure the new provider account and its full provider block first. Point its inbound and callback settings at the fixed endpoint, move the service numbers, then change `sms.provider`. User phone assignments, `sms` routes, opt-out rows, and the SMS conversation token remain the same.

Keep the old provider block until its outstanding messages reach a terminal state, or accept that later callbacks will be refused and those rows will retain their last state. A complete inactive adapter accepts signed delivery callbacks but does not accept new inbound tasks. Istota never resends an old logical message through the new provider.

## Delivery and cost states

Istota sends at most one provider message per logical response. It counts GSM-7 septets or UTF-16 code units, truncates within `max_segments`, and keeps links and ordinary line breaks. Carrier registration, country rules, and provider account approval remain operator responsibilities; `istota doctor` checks local configuration, not carrier reachability.

The provider's API response means accepted, not delivered. Task and operator views distinguish accepted, queued, sent, delivered, delivery unconfirmed, failed, blocked by opt-out, unconfigured, and delivery unknown. A definite rejection is failed. A timeout or connection loss after the provider may have accepted the request is unknown, and Istota does not retry or fail over that send because either action could create a duplicate.

Run `istota doctor --only sms.` after setup. Before relying on the transport, send and receive one real message through each configured provider and confirm that delivery callbacks reach the expected final state. Automated tests use provider SDK fixtures and cannot prove carrier delivery or portal configuration.
