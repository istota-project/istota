---
sidebar_label: Messaging
---

# Messaging settings

The channels people reach Istota through, and what decides how it answers on them. Polling intervals, mail volume limits and progress updates are in [`[scheduler]`](scheduler.md#scheduler). Web chat's limits are in [`[web.chat]`](core.md#webchat). [`config.toml`](index.md) lists every table.

## `[talk]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Read and answer Nextcloud Talk |
| `bot_username` | `"istota"` | The bot's Nextcloud user id, by which its own messages are recognised and skipped |
| `attachment_max_mb` | `50` | Largest file fetched from Talk. A file is fetched when the workspace does not show it: on the machine, in one folder of the bot's Nextcloud files (`dav_prefix`), or just after it was posted. A file is fetched once, into `Channels/<room>/media/<message id>/`. A larger one is skipped and the task runs without it |
| `attachment_retention_days` | `30` | Days a fetched file is kept. `0` keeps it. |

### `[talk.signaling]`

Messages pushed by Nextcloud's signaling server (the high-performance backend). While it is on, the poll loop does not run. The connection needs no credential of its own: Talk gives the bot's account what it takes.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Take Talk messages from the signaling server |
| `url` | `""` | The server's base URL. Empty uses the one Talk advertises. Needed only when the daemon reaches the server by another route than browsers do |
| `room_sync_interval` | `300` | Seconds between comparisons of every room's latest message with what was read. It bounds how long a gap lasts while the event stream is down, and how long the first message in a new room may take |
| `reconnect_backoff_max` | `60` | Longest wait between reconnects, in seconds |
| `payload_direct` | `false` | Use the message that comes with the event instead of reading the room again. Talk sends it from about version 21; before that this has no effect. Off by default because a wrong event would then change what the bot reads, and not only when |

The daemon does not start when `enabled = true` and Talk has no signaling server registered (`occ talk:signaling:list`), or the `websockets` library is missing. It does not fall back to polling. The library is in the `signaling`, `all` and `test` extras, and not in `local`.

The bot shows as present in every room it watches. It never joins a call. A second daemon on the same Nextcloud receives every event too. See [how to run the Talk signaling server](../../how-to/connect/run-the-talk-signaling-server.md).

## `[email]`

The bot's own mailbox. [Email](../messaging/email.md) describes how mail is routed, held and answered.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Read and send mail |
| `provider` | `""` | Who hosts the mailbox: `self_hosted`, `purelymail`, `migadu`, `fastmail`, `google_workspace` or `gmail`. Empty is any other. It decides which setup steps are shown and nothing else: Istota connects to the servers below. An unknown value is a warning |
| `imap_host` | `""` | IMAP server |
| `imap_port` | `993` | IMAP port |
| `imap_user` | `""` | IMAP user name |
| `imap_password` | `""` | IMAP password. On the stack, the secret file `istota_email_imap_password` |
| `imap_timeout_seconds` | `30` | IMAP socket timeout. `0` is read as 30 |
| `imap_security` | `""` | `"tls"` or `"starttls"`. Empty picks by port: TLS on 993, STARTTLS on any other. Certificates are always verified |
| `smtp_host` | `""` | SMTP server |
| `smtp_port` | `587` | SMTP port |
| `smtp_user` | `""` | SMTP user name. Empty uses `imap_user` |
| `smtp_password` | `""` | SMTP password. Empty uses `imap_password`. On the stack, `istota_email_smtp_password` |
| `smtp_security` | `""` | The same for SMTP: TLS on 465, STARTTLS on any other |
| `poll_folder` | `"INBOX"` | Folder that is read |
| `bot_email` | `""` | The bot's address |
| `catchall_domain` | `false` | Istota receives all mail for the domain of `bot_email`, except the addresses the mail server keeps for itself. The domain must have no other users or mailboxes. It names no second mailbox: the server of this account must already deliver every address at the domain into it. Each user's address is then `user@` that domain, and the plus address goes on working. Needs `enabled` and a `bot_email` with a domain, and is read as `false` without them |
| `send_as` | `"off"` | Whether mail may leave from another address at the domain of `bot_email`: a user's own there, for [mail written as them](../messaging/email.md#what-a-recipient-sees), or a live alias for its owner. What the bot writes itself leaves from `bot_email` in any case. `off` sends everything as `bot_email`. `header` puts the other address in From and keeps `bot_email` as the envelope sender, so the bot's address **stays visible in the raw message**. `full` changes both, and the mail server has to allow it. `istota email probe` says which one works. Needs `catchall_domain`, and is read as `off` without it and for any other value |
| `shared_address` | `""` | The part before the `@` of the [shared address](../messaging/email.md#the-shared-address), whose mail every user can read. `"shared"` gives `istota+shared@example.com`, or `shared@` the domain with `catchall_domain`. It cannot be the bot's own name, one in `reserved_local_parts`, a user's ID or an alias, and it has no `+`. A value that cannot be used is read as empty, with a warning. Needs `enabled` and a `bot_email` with a domain. Empty means that there is no such address |
| `signup_task_window_minutes` | `30` | How long after it opens the first message to a [signup address](../messaging/email.md) may start one follow-up task. Later messages are filed with a notification. `0` files every message and starts no task |
| `signup_body_retention_days` | `14` | Days before the bodies of filed signup messages and of mail to an alias are cleared. The rows stay. `0` clears them at the next clean-up |
| `outbound_approval_floor` | `"untrusted"` | The weakest [approval policy](../messaging/email.md#which-outgoing-mail-waits) any user may have, [below](#approval-policies). An invalid value fails the load |
| `outbound_approval_default` | `""` | The policy of a user who has not chosen one. Empty follows the floor. A value below the floor, or an unknown one, fails the load |
| `thread_grant_idle_days` | `30` | Under `outside_threads`, how many days the permission to mail one address on one thread lasts with no mail from the bot to it there. Only the bot's sends restart the clock. `0` never lapses. A negative value fails the load. Raising it brings back older permissions that were not revoked ([threads you are part of](../messaging/email.md#people-cleared-for-a-thread)) |
| `answer_unknown_senders_default` | `false` | Whether the first mail a stranger sends to a user's plus-address runs without asking that user, for users who have not chosen. Mail from a flagged sender is still held, and so is mail that claims to be from the user, as far as `confirm_sender_match` holds it. Mail from a quiet sender is filed. Only a sender that the mail server proves is answered, which needs `authserv_id`, and there are [checks and limits](../messaging/email.md#answering-people-the-user-does-not-know). The reply still follows the user's approval policy. A user who answers strangers leaves `USER.md` out of those turns unless they choose otherwise ([answering people you don't know](../../how-to/chat/let-istota-answer-people-you-dont-know.md)) |
| `answer_senders_without_dmarc` | `false` | Whether a stranger whose domain has no DMARC policy is answered, when the mail has a valid DKIM signature of that domain. Off, such mail is passed on. [Count it](../../how-to/operate/run-a-mailbox-nobody-reads.md#decide-about-senders-without-a-dmarc-policy) before you turn this on |
| `spam_header` | `"X-Spam-Status"` | The header in which your mail server writes its spam verdict. A stranger's first mail is filed when the value starts with `Yes`, `True` or `Spam`. Only a line above the topmost `Received` counts, where neither a sender nor a forwarding server can write. Empty reads none |
| `stranger_classifier` | `true` | Have a small model read a stranger's first mail before it is answered, and sort out what needs no answer and what a person should see. An [account nobody reads](../messaging/email.md#first-mail-from-a-stranger) works on what a person should see, and tells its people |
| `stranger_classifier_model` | `"classifier"` | Alias or model for that call |
| `stranger_classifier_timeout_seconds` | `20.0` | Seconds it may take, at least 1. On a timeout the mail is passed on |
| `filed_mail_digest_hour` | `8` | The hour, 0 to 23 in the account's time zone, of the [daily list](../messaging/email.md#the-daily-list) of mail that was not answered |
| `draft_links` | `true` | After a task holds mail in a private Talk room or the user's WhatsApp chat, post a notice there with a one-use review link for each mail, and a new link with the 24-hour reminder. Needs `[web] enabled` and `[site] hostname`. Off: no notice and no link, so no answer by reply either ([answering a held draft](../messaging/email.md#held-drafts)) |
| `draft_link_ttl_seconds` | `86400` | Seconds a review link works, and a notice can be answered by reply. Moved into 300 to 172800 with a warning |
| `draft_reply_answers` | `true` | Read the user's first message after a notice for one held mail with a small model that sees only that message, and send or discard the mail when the answer is clear. Off: every reply is an ordinary task |
| `draft_reply_model` | `"classifier"` | Alias or model for that call |
| `draft_reply_timeout_seconds` | `8.0` | Seconds it may take, at least 1. On a timeout the reply is an ordinary task |
| `draft_reply_decision_retention_days` | `30` | Days the record of each such reply (`draft_answer_decisions`) is kept. `0` keeps it |
| `confirm_sender_match` | `"off"` | What a mail from a user's own address proves, [below](#mail-from-a-users-own-address) |
| `authserv_id` | `""` | The name your receiving mail server puts first in the `Authentication-Results` header it adds: the one word before the semicolon, without a version number. Headers under any other name are then discarded. Empty reads the topmost header only, which a sender can forge if the server stops adding its own |
| `dmarc_canary` | `true` | Warn when mail accepted on a user's own address has no `dmarc=pass` from the receiving server. It never blocks mail ([the DMARC canary](../messaging/email.md#what-doctor-checks)) |
| `dmarc_canary_warn_on_missing` | `false`, or `true` when `authserv_id` is set | Warn as well when the server gives no DMARC verdict at all. It is the only sign of a mailbox that moved to a provider that does not check DMARC. A server that never gives one would cause a warning for every message |
| `thread_disclosure_footer` | `false` | End each plain-text mail to a thread of several people with a line that names the bot, the host and the `!<name> off` switch |

### Approval policies

From weakest to strictest. A user may be stricter than the floor and never weaker.

| Policy | Holds a mail unless |
|---|---|
| `off` | Never held |
| `outside_threads` | Every recipient is trusted, or may be mailed on that thread. A new address on a thread the user is part of is held |
| `untrusted` | Every recipient is trusted |
| `all` | Every recipient is one of the user's own addresses |

### Mail from a user's own address

| `confirm_sender_match` | Effect |
|---|---|
| `off` | The `From` header is proof. This is safe only when the receiving mail server rejects mail that fails DMARC |
| `verify` | Proof only when the receiving server's own header says so. Needs `authserv_id`, and the config does not load without it |
| `gate` | Never proof. Every mail a user sends to the bot is held |

`off` applies while the key is missing. Where email is turned on without the key, by setup, a settings plan or Admin > Configuration, it is written: `verify` when `authserv_id` is set, otherwise `gate`. After that, a plan that leaves the key out keeps the value in the file, except that a new `authserv_id` gives `verify`, and removing it turns `verify` into `gate`. An install that already reads mail without the key is not changed until an `authserv_id` is added.

`false` and `true` are read as `off` and `gate`. See [`confirm_sender_match`](../../how-to/connect/set-up-the-bot-mailbox.md#check-whose-mail-counts-as-yours).

### `[email.alias]`

Read when `catchall_domain` is true. An alias is a random address at the bot's domain, made for one user and one service. The operator makes, lists, reads and turns off everybody's with `istota alias`. Users do so for themselves in Settings > Email, or in the feed settings for [an address whose mail becomes posts](../modules/feeds.md#addresses), and so do their tasks, with [`alias_mints_per_task`](security.md#stored-credentials) as the limit on new ones.

| Setting | Default | Description |
|---|---|---|
| `recipient_headers` | `["X-Original-To", "X-Gm-Original-To", "Envelope-To", "Delivered-To"]` | Headers in which the mail server may name the address a message was delivered to. An empty list is read as the default |
| `local_part_length` | `12` | Characters before the `@`, 8 to 64. An alias is safe only because nobody can guess it, so another value is read as 12 |
| `max_aliases_per_user` | `0` | Aliases one user may have, those of saved signups and of feeds included. Revoked ones are not counted. `0` is unlimited |
| `max_filed_per_alias` | `200` | Messages kept for each alias. Over it, the oldest is deleted when a new one arrives |
| `max_filed_per_alias_per_hour` | `30` | Messages filed for each alias in an hour. Over it, mail is counted and not filed. A value above `max_filed_per_alias` has the effect of that one |
| `max_body_chars` | `65536` | Longest body that is kept. A longer one keeps its start and its end |
| `reserved_local_parts` | `["postmaster", "abuse", "hostmaster", "webmaster", "mailer-daemon"]` | Names the mail server answers itself, never the address of a user or an alias. The bot's own name in the list is ignored |

While `catchall_domain` is on, no user can be created whose ID is the bot's own name or one in `reserved_local_parts`. A user who has such an ID already keeps the plus address, and so does one whose ID cannot stand before the `@`, such as `DOMAIN\user`. Turning the setting on names the first kind in a warning. The name in `shared_address` can be nobody's ID and no alias, whether `catchall_domain` is on or off.

A value of `catchall_domain` or of this table that cannot be used is replaced with a warning when it is in the file already. Admin > Configuration, `istota apply` and `istota setup` refuse it.

## `[mail_accounts]`

Mail accounts that users connect themselves in Settings > Email, or an operator with `istota mail-account`. A server on a private address needs a `mail_accounts` grant in [`[private_hosts]`](core.md#private_hosts).

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Off keeps the stored accounts and makes them unreachable |
| `allow_send` | `true` | Off makes every account read-only |
| `max_per_user` | `10` | Accounts one user may connect |

## `[sms]`

See [SMS](../messaging/sms.md) for the providers, whose number means what, and opt-outs.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Accept SMS and send through the active provider |
| `provider` | `"twilio"` | `twilio` or `telnyx` |
| `service_numbers` | `[]` | The numbers that receive messages, in E.164 form |
| `default_sender_number` | `""` | The number messages are sent from. One of `service_numbers` |
| `max_segments` | `6` | Most segments in one message, 1 to 10 |
| `request_timeout_seconds` | `10` | Timeout of a provider request, 1 to 30 seconds |

An unknown `provider` fails the load even while SMS is off. With `enabled = true`, the load also fails when `service_numbers` is empty or has a duplicate or a number in another form, when `default_sender_number` is not in it, when `[site] hostname` is empty, or when a limit is out of range.

A provider table must be complete, or have nothing in it. A missing credential does not fail the load. `istota doctor` reports it, and messages through that provider are recorded as `unconfigured` and not sent. A complete table for the provider that is not active keeps its late delivery reports working after a switch.

### `[sms.twilio]`

| Setting | Default | Description |
|---|---|---|
| `account_sid` | `""` | The account that inbound events must come from |
| `auth_token` | `""` | Checks Twilio's webhook signatures. Secret file `istota_sms_twilio_auth_token` |
| `api_key_sid` | `""` | The restricted API key messages are sent with. Secret file `istota_sms_twilio_api_key_sid` |
| `api_key_secret` | `""` | That key's secret. Secret file `istota_sms_twilio_api_key_secret` |
| `messaging_service_sid` | `""` | The Messaging Service that sends |

### `[sms.telnyx]`

| Setting | Default | Description |
|---|---|---|
| `api_key` | `""` | The key messages are sent with. Secret file `istota_sms_telnyx_api_key` |
| `public_key` | `""` | The Ed25519 public key that checks webhook signatures. Secret file `istota_sms_telnyx_public_key` |
| `messaging_profile_id` | `""` | The Messaging Profile that sends, and that inbound events must name. Secret file `istota_sms_telnyx_messaging_profile_id` |

## `[whatsapp]`

One number, reached through one adapter. See [WhatsApp](../messaging/whatsapp.md) for what each does, and for what the cost controls can see.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Accept WhatsApp messages and send |
| `provider` | `"baileys"` | `baileys`, a paired WhatsApp Web session with no Meta account and no charge, or `whatsapp_cloud`, Meta's Cloud API. An unknown value fails the load, on or off |
| `business_phone_number` | `""` | The number messages are sent from, in E.164 form. Required under `whatsapp_cloud`, and masked in Admin > Configuration |
| `group_bare_file_hold_seconds` | `30` | In a group, a photo or GIF with no caption waits this long for the same person's next message, which is then read as its caption. `0` answers the file at once |
| `catch_up_after_seconds` | `600` | A message that arrives more than this long after it was sent, as after an outage, is answered in one reply per chat with the rest of the backlog. A late answer to a waiting question is refused. `0` answers each message on its own |

The settings of `[whatsapp.cloud]` are also read directly under `[whatsapp]`, where they once were. Such a config with a `waba_id`, a `phone_number_id` or one of the three credentials, and no `provider`, is read as `whatsapp_cloud`. This spelling is deprecated and will be removed.

### `[whatsapp.cloud]`

Read and checked only with `provider = "whatsapp_cloud"`.

| Setting | Default | Description |
|---|---|---|
| `waba_id` | `""` | The WhatsApp Business Account's id, in digits. Events from another account are rejected |
| `phone_number_id` | `""` | The id of the business number in the Meta app, in digits. Not the phone number |
| `access_token` | `""` | A system user's token with `whatsapp_business_messaging`. Secret file `istota_whatsapp_access_token` (`ISTOTA_WHATSAPP_ACCESS_TOKEN`) |
| `app_secret` | `""` | The Meta app's secret, which checks the `X-Hub-Signature-256` of each webhook. Secret file `istota_whatsapp_app_secret` (`ISTOTA_WHATSAPP_APP_SECRET`) |
| `verify_token` | `""` | The word Meta sends back when the webhook is registered. Secret file `istota_whatsapp_verify_token` (`ISTOTA_WHATSAPP_VERIFY_TOKEN`) |
| `graph_api_version` | `""` | Empty follows the version the installed library uses. A value looks like `v23.0` |
| `business_timezone` | `"UTC"` | Time zone the monthly count runs in |
| `request_timeout_seconds` | `10` | Timeout of a request to Meta, 1 to 30 seconds |
| `billing_policy` | `"free_guard"` | `free_guard`: no templates, a cap on attempts, and sending stops at the first status Meta reports as billable. `allow_paid`: sending may cost money |
| `monthly_service_attempt_limit` | `900` | Attempts to send per number and calendar month. 1 to 1000 under `free_guard`. Under `allow_paid`, `0` means no cap |

The cap counts what Istota tries to send. A message sent from another app on the same number uses Meta's allowance without being counted, so `free_guard` does not guarantee a bill of zero.

The three credentials are never put in a task's environment, a prompt, a log or the admin configuration page.

### `[whatsapp.cloud.proactive_template]`

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Send one approved utility template when the 24-hour window has closed. Valid only with `billing_policy = "allow_paid"` |
| `name` | `""` | The approved template's name: lower-case letters, digits and underscores |
| `language` | `"en_US"` | The approved language code, exactly. Istota never creates, submits or replaces a template |

### `[whatsapp.baileys]`

| Setting | Default | Description |
|---|---|---|
| `session_dir` | `""` | Where the paired session is kept. Empty puts it beside the database. The session gives full access to the WhatsApp account |
| `library_version` | `""` | Version of the Baileys library in the sidecar. Empty uses the one shipped |
| `sidecar_command` | `""` | Command that starts the sidecar, split like a shell command and run without a shell. Empty: the daemon starts nothing and waits for a sidecar run as its own service, as on the stack |
| `pairing_enabled` | `true` | Allow pairing from Admin > Connections. `false` makes those pages answer 404. `istota whatsapp pair` still works |
| `pairing_window_seconds` | `300` | How long a pairing code may be shown and scanned. The code gives full access to the WhatsApp account, and is passed to the admin page for this long |
| `pairing_relay_path` | `""` | File the pairing code is passed through between processes. Empty puts it beside the database with mode 0600. A path that a task's sandbox can see is refused |
| `restart_interval_seconds` | `0` | Seconds the supervisor waits before it restarts the sidecar, such as a systemd unit's `RestartSec`. Used only to decide when a pairing window reports the sidecar missing. `0` means not known, which is right for Docker |

## `[conversation]`

What of a room's history goes into a prompt.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `true` | Include earlier messages |
| `lookback_count` | `25` | Messages considered |
| `skip_selection_threshold` | `3` | Include all of them when there are no more than this |
| `use_selection` | `true` | Have a model pick the relevant ones |
| `selection_model` | `"classifier"` | Alias or model that picks |
| `selection_timeout` | `30.0` | Seconds it may take |
| `always_include_recent` | `5` | Newest messages always included |
| `context_truncation` | `0` | Characters of each bot answer that are included. `0` is no limit |
| `context_recency_hours` | `0` | Leave out messages this much older than the newest one. `0` turns this off |
| `context_min_messages` | `10` | Messages kept even when they are older than that |
| `previous_tasks_count` | `3` | Latest tasks of the room added without selection, scheduled jobs and briefings included |
| `talk_context_limit` | `100` | Messages read from Talk |

## `[speech_gate]`

Whether the bot answers a message that does not address it, in a room with several people. A direct conversation is never gated, and a message that mentions the bot is always answered. Every message is recorded in any mode. See [shared rooms](../shared-rooms.md#when-a-message-is-answered).

| Setting | Default | Description |
|---|---|---|
| `mode` | `"classifier"` | `mention`: answers only when addressed. `classifier`: a small model decides, and the bot stays quiet when that fails. `off`: answers everything. An unknown value stays quiet |
| `disposition` | `"friendly"` | With the classifier. `reserved`: answers what is addressed to the bot, asks it for something or answers its question. `friendly`: also reacts to thanks and other replies to its last answer, and may still decline a message the classifier let through, posting nothing. An unknown value is `reserved`. A room's host overrides it with `!room disposition` |
| `ack_reaction` | `"👍"` | Under `friendly`, the reaction given on Talk and in WhatsApp groups to a message that only acknowledges the bot, when `ack_reactions` has none for its kind. One emoji; anything else is ignored with a warning. Empty turns reactions off, `ack_reactions` included, and each such message gets one short line. So does one whose reaction could not be sent, and every one in web chat, SMS and email |
| `model` | `"classifier"` | Alias or model of the classifier |
| `window_messages` | `8` | Messages the classifier sees |
| `max_message_chars` | `400` | Characters of each older message it sees |
| `recent_message_chars` | `8000` | Characters of the newest message, the one before it and the bot's last answer |
| `timeout_seconds` | `20.0` | Seconds it may take. A timeout means no answer. On the `claude_code` brain one call takes 4 to 8 seconds |
| `decision_retention_days` | `30` | Days `speech_gate_decisions` rows are kept. `0` keeps them |

### `[speech_gate.ack_reactions]`

A list of emoji for each kind of acknowledgement. One is picked by the message's id, so the same message always gets the same one.

| Setting | Default | Description |
|---|---|---|
| `thanks` | `["👍", "🐙"]` | Thanks |
| `agreement` | `["👌"]` | Agreement |
| `funny` | `["😄", "🐙"]` | A joke |
| `celebration` | `["🎉"]` | Good news |
| `default` | unset | Used for a kind that is missing, empty or has no valid emoji. With no `default`, `ack_reaction` is used |

A table in the file replaces all of these lists. An empty one leaves only `ack_reaction`.

## `[push]`

Push notifications to the iOS app. They need the `push` extra installed.

| Setting | Default | Description |
|---|---|---|
| `enabled` | `false` | Turn on push |
| `delivery` | `"direct"` | `direct`: to Apple, with the APNs key below. `relay`: through the push relay, with each device's own permission and no APNs settings. `relay` needs `content = "private"` and `signing_key_path`. Any other value fails the load |
| `content` | `"legacy"` | `legacy`: previews in plain text, which Apple can read. `private`: previews encrypted for devices that enrolled a key, and a fixed text for all others ([private push v1](../protocols/private-push-v1.md)). Any other value fails the load |
| `apns_key_path` | `""` | Path of the `.p8` key, readable only by the service's user. `ISTOTA_APNS_KEY_PATH` overrides it |
| `apns_key_id` | `""` | The key's id |
| `apns_team_id` | `""` | Your Apple team id |
| `apns_topic` | `"com.cynium.istota"` | The app's bundle id |
| `signing_key_path` | `""` | The Ed25519 key for private push, with its public half in `<path>.pub`. Required with `content = "private"`. Made by `istota push keygen`, or `istota-stack push-key create` on the stack; `istota push import-key` and `istota-stack push-key import` write a saved key from stdin. After `--force` replaces it, every enrolled device has to enrol again. `ISTOTA_PUSH_SIGNING_KEY_PATH` overrides it |
| `relay_url` | `""` | The relay's base URL, such as `https://relay.example.com/istota`. Required under `relay`: `https://`, at most 256 characters, with no user name, query or fragment and no `..`, `//`, `%2f` or `%2e` in the path. The load lowercases scheme and host and drops port 443 and a final slash; the app compares that form. `ISTOTA_PUSH_RELAY_URL` overrides it |
| `relay_timeout_seconds` | `15` | Seconds a request to the relay may take, at least 1 |
| `push_credentials_dir` | `""` | Where each relay device's permission is kept, as `<device id>.cap` or, while an old route waits to be revoked, `revoke-<route id>.cap` (files 0600, directory 0700). Empty means `push/relay` beside the database, `/data/db/push/relay` on the stack. The web process has to be able to write it, so it cannot be the config directory on the stack, and it must be outside the workspace |
| `dispatch_interval_seconds` | `5` | Seconds between sweeps. `0` turns them off |
| `chat_delay_seconds` | `15` | Age an unread chat message must have before it is pushed. One read in the web app before that is never pushed |
| `max_age_seconds` | `300` | Chat messages older than this are skipped |
| `alert_batch_limit` | `200` | Notifications read in one sweep |

`istota push test --user U` sends one. `istota doctor --only push.credentials`, `push.signing_key` and `push.relay` check the APNs key, the private push key (mode 0600, the right owner, matching its `.pub`) and the relay with the permissions stored for it.

## `[secret_links]`

One-use links to a form on `[site] hostname`, which Istota sends when a user asks to give it a password or key. See [secret links](../credentials.md#secret-links).

| Setting | Default | Description |
|---|---|---|
| `ttl_seconds` | `900` | Seconds a link works, 60 to 3600 |
| `job_link_ttl_seconds` | `86400` | Seconds the link sent with a scheduled job's network requests works, 300 to 172800 |

A value outside its range is moved to the nearer end.

## ntfy push notifications

There is no `[ntfy]` table. ntfy is a service each user connects, in Settings > Connections or with the CLI, and its values are stored as that user's [credentials](../credentials.md):

```bash
istota secret ensure --user alice --service ntfy --key topic --value alice-alerts
istota secret ensure --user alice --service ntfy --key server_url --value https://ntfy.example.com
istota secret ensure --user alice --service ntfy --key token --value tk_…
```

Without a `server_url`, pushes go to `https://ntfy.sh`. The address may have a path, but no user name, `?` or `#`. A redirect is not followed.

A server on a private, loopback or reserved address, such as one in the local network or in a container beside Istota, needs an `ntfy` grant in [`[private_hosts]`](core.md#private_hosts), whoever stored the address:

```toml
[private_hosts]
"ntfy.example.internal" = ["ntfy"]
```

Without it, nothing is sent. Settings refuses to save the address and names the line to add. The log says the same for an address that is already stored, and so does the [`services.user_addresses`](../doctor-checks.md#connections-and-sharing) check.

ntfy carries heartbeat alerts and the output of scheduled jobs with `target = "ntfy"`, always at priority `3`. It is one-way: nothing can be answered through it.

## Used by

- [How to run the Talk signaling server](../../how-to/connect/run-the-talk-signaling-server.md)
- [Email](../messaging/email.md), [SMS](../messaging/sms.md), [WhatsApp](../messaging/whatsapp.md) and [Talk](../messaging/talk.md)
- [Shared rooms](../shared-rooms.md)
