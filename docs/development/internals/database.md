# Database

Istota keeps its state in SQLite. The framework database is `istota.db`, and its schema is `schema.sql`. Most operations on it are in `db.py`, and some subsystems have a store module of their own, such as `memory/knowledge_graph.py`, `notifications/store.py`, `assignments/store.py` and `briefings/group_store.py`. The feeds, location, health, briefings and money modules each have a database per user, [below](#module-databases).

`tests/test_docs_inventories.py` holds the table names on this page to `schema.sql` and to the modules' own schemas. The columns are not repeated here in full: `schema.sql` has them, with comments.

## Tables

### Core

| Table | Purpose |
|---|---|
| `tasks` | Task queue with full lifecycle: id, status, source_type, user_id, prompt, conversation_token, talk_delivery_token, priority, attempts, `last_heartbeat` (the worker's sign of life), execution trace, model/effort overrides, plus `skill` / `skill_args` for skill-task dispatch. For a room turn, `audience` records who read the room (`private` \| `principals` \| `mixed`), `guest_participant_id` is set when the task answers a guest, and `is_group_chat` when the surface reported a group. `about_room_token` names the shared room a turn in a private room is linked to, and `private_park` marks a park whose question was asked privately ([private replies](rooms.md#private-replies)). For a scheduled job, `job_phase` is `precheck` on the run of its CRON.md `precheck` and empty on its prompt; a prompt task a precheck queued carries the precheck's capped stdout in `precheck_output`, and from `email watch` the trigger it printed (`trigger_key`) and the watch cursor to commit once the task succeeds (`trigger_cursor`), all written by the scheduler |
| `user_resources` | Per-user folder mounts (`folder`) + internal `shared_file` organizer state |
| `user_profiles` | Per-user profile fields (display_name, full_name, timezone, language, document_languages, channels, worker overrides, disabled_skills, disabled_modules, email_addresses, trusted_email_senders, correspondent_scopes, weak_turn_scopes, the purpose `routing` table, default room and destination, outbound approval, answer_unknown_senders and correspondent_user_md, mail_model, answers_to, answers_to_room and send_from_own_address for an account nobody signs in to, relay and calendar delivery, push and chat-display preferences, google_scopes, quick_notes_folder) |
| `profile_generation` | One counter, bumped by triggers on every write to `user_profiles` and `briefing_configs`. Each process re-applies the profile and briefing overlays only when it moved (`config.refresh_user_profiles_if_changed`), so a saved profile or briefing schedule reaches the scheduler, web app and webhook receiver without a restart |
| `user_profile_managed_fields` | Which profile fields `istota user ensure --managed` asserts on every converge, so the web refuses to edit them rather than let the edit be reverted |
| `user_avatars` / `bot_avatar` | Each user's picture, one row per source (`upload` or `nextcloud`, the latter fetched by the `avatar-import` gate; an upload wins), and the deployment's bot icon. The image bytes are stored in the row |
| `workspace_pins` | A user's pinned workspace items: provider, ref, name, MIME type and web URL |
| `reading_prefs` | How a user reads text (Settings, Preferences, Reading): font, size in percent, line spacing and column width. No row means the defaults |
| `workspace_file_index` / `workspace_folder_index` | The Files page's Recent list: each file in a user's home with when its content last changed and a hash of its Markdown body, and the ETag of each folder already indexed. Rebuilt by the `recent-files` gate, though a rebuild loses which past edits were frontmatter only |
| `config_change_requests` | The web config editor's pending change to `config.toml`, the deployment credentials or the admins file, waiting for the host applier (`istota config-request`). Secret leaves are stored as sentinels; new credential values are sealed with the master key and nulled when the host takes the row. At most one row is open |
| `briefing_configs` | Briefing schedule + delivery (cron, conversation_token, `output`, enabled flag). Content lives in the per-user briefings module DB, not here |
| `secrets` | Per-user encrypted credentials (Fernet over scrypt-derived `ISTOTA_SECRET_KEY`). Every update, delete and restore copies the old value to `secrets_history` ([below](#credentials-wallet-and-egress)) |
| `location_ingest_tokens` | One row per device that may post to `/webhooks/location`: `user_id`, the SHA-256 `token_hash` (never the token), `token_tail` (last four characters), `kind` (`app` for a token the iOS tracker minted for its own `device_id`, `code` for one shown as a QR code or pasted into Overland), `label`, `created_at`, `last_used_at`. Unique on `(user_id, device_id)` where `device_id` is set, so setting a phone up again replaces its row; at most 20 rows per user. Not tied to a web session. In the framework DB because the receiver resolves the user from the token before it opens a `location.db`. See [GPS location tracking](location.md#ingest-tokens) |
| `device_tokens` | One row per `(user_id, device_id)` for the iOS shell's native actions: the SHA-256 `token_hash` (never the token), `token_tail`, `scopes` (space-separated, sorted; `notes` and `voice`), `label`, `created_at`, `last_used_at` (written at most once a minute). Minting again for a device replaces the token in place. Accepted only by `POST /istota/api/workspace/notes`, `POST /istota/api/chat/voice` and `DELETE /istota/api/devices/self`; removed with the user's profile. Settings → Devices lists it joined with the same phone's `location_ingest_tokens` row on `device_id`, and `DELETE /istota/api/devices/phones/{device_id}` removes both in one transaction. See `istota.webui.device_tokens` |
| `quick_note_keys` | Idempotency keys for quick notes, `(user_id, client_note_id)` with the written file's `path` (NULL while the create is in flight). A retried create replays to the stored path. Pruned after 30 days on each create, and removed with the user's profile |
| `google_oauth_tokens` | Google OAuth access/refresh token pairs (Fernet-encrypted at rest) |
| `web_user_tokens` | Retained user-scoped Nextcloud OAuth pairs for post-as-user Talk mirroring; encrypted with the web-only `ISTOTA_WEB_TOKEN_KEY` (distinct salt + table from `secrets`, so "who can decrypt" stays greppable) |
| `task_logs` | Structured task-level observability |
| `task_steers` | Mid-run steering notes for a running task (`!steer`): per-task monotonic `seq`, `pending` / `consumed` / `dropped`, plus who steered and from which surface |
| `istota_kv` | Per-user key-value store for script runtime state |
| `shared_kv` | Cross-user namespaced JSON store. Reads are open; writes are admin-only and fail closed. Substrate for curated shared briefing content |
| `i18n_strings` | Translations of Istota's own messages, one row per language and template, with the hash of the English text they were made from |
| `geocode_cache` / `reverse_geocode_cache` | Answers of the geocoder, shared by all users and with no user column. Rows older than `location_ping_retention_days` are deleted |
| `_migration_state` | Markers for one-time data migrations, so each runs exactly once |
| `db_creation` | One row: a random `creation_id` stamped the first time `init_db` runs on the file. The backup records it with each snapshot and quarantines a framework snapshot whose id differs from the last good one, which is how a database recreated over a lost one is told apart from the real one. A restore stamps and records the id it puts in place |

### Messaging

| Table | Purpose |
|---|---|
| `talk_poll_state` | Last message ID per Talk conversation |
| `talk_messages` | Poller-fed message cache for conversation context |
| `processed_emails` | Email dedup with RFC 5322 thread tracking. For an account that answers strangers also `stranger_run` (the limit a run counts toward), `no_run_reason`, `classifier_answer` and `released_by` (who had a filed mail answered) ([email](email.md#the-poll)) |
| `email_poll_state` | Inbound poll cursor, one row per polled folder: `folder, uidvalidity, last_uid, updated_at`. Each tick takes the oldest `email_poll_batch_size` UIDs *above* `last_uid`, so a backlog drains over several ticks. A changed `uidvalidity` means that the mailbox was made anew, and the cursor resets |
| `sent_emails` | Outbound email tracking: threading replies onto the bot's sends |
| `mail_accounts` | Mail accounts a user connected: IMAP host, port, security and folder, plus optional SMTP and sender identity. Metadata only; the passwords are `secrets` rows under service `mail_account`. `mail/accounts.py` is the only writer |
| `processed_sms` / `sent_sms` | Inbound SMS dedup (provider, message and event ids, disposition, no body) and one row per logical outbound SMS (status, segments, body length and SHA-256, never the text) |
| `sms_opt_outs` | Phone numbers whose provider reported a STOP; a START removes the row |
| `sms_parked_status` | A delivery callback that arrived while its send was between claim and settle, held until the send settles; pruned past its window |
| `whatsapp_user_bindings` | Each user's WhatsApp identity, per adapter (`bsuid` for the Cloud API, `jid` for Baileys), with opt-out and last-message times for the 24-hour window. `lid` and `identity_key` are the account and phone it trusts, and the `hold_*` columns are for one set up on another phone |
| `processed_whatsapp` / `sent_whatsapp` | Inbound WhatsApp dedup (no body, number or payload stored) and one row per logical outbound message, inserted `pending` before the API call so a timeout leaves `unknown` rather than a resend; carries Meta's pricing fields |
| `whatsapp_parked_status` | A status callback that arrived while one of the bot's sends was between claim and settle, keyed by a fingerprint of the message id rather than the id; pruned past its window |
| `whatsapp_runtime` | One row: the Cloud API billing block, and the Baileys pairing request the web page or CLI wrote for the daemon to act on |
| `signup_tags` | One row per credential Istota created with a signup address: `tag, user_id, slug`, plus `reserved_at`, `opened_at` (null while the vault write is pending), `task_minted_at` and `closed_at`. `UNIQUE(user_id, slug)`. Deleting the credential from the vault closes the tag. See [signup addresses](../../reference/messaging/email.md) |
| `signup_emails` | Mail filed against an open signup tag: `tag, user_id, sender, subject, body, received_at`. Never used as a task prompt; read through `istota-skill email signup-inbox`. Bodies are blanked after `[email] signup_body_retention_days`, rows kept. The matching `processed_emails` row has `routing_method = 'signup'` |
| `email_aliases` | One row per address Istota made at its own domain (`[email] catchall_domain`): `alias` (the full address, unique across all users), `user_id`, `service`, `purpose` (`notify` \| `signup` \| `discard` \| `feed`), `status` (`reserved` \| `live` \| `revoked`), `label`, `received_count` and `last_received_at`, plus `window_opened_at` and `signup_task_id` for a signup, and `feed_ref` for `feed`: the token that `feed_sources.label_id` has in the owner's `feeds.db`. One open signup alias per user and service: `reserved` before its credential is written, `live` in the transaction that writes it, `revoked` when the credential is removed. A reservation older than five minutes is deleted. A revoked row stays, so its address stays taken. `mail/aliases.py` is the only writer besides account removal |
| `alias_messages` | Mail filed under an alias: `alias_id, user_id, sender_email, sender_domain, subject, body, message_id, references, reply_to, sign_in, received_at`. `sign_in` marks Istota's own sign-in mail, which the readers leave out. Untrusted, and never used as a task prompt. Bounded per alias by `[email.alias] max_filed_per_alias` and `max_filed_per_alias_per_hour`. A body blanked by retention leaves the row and `body_blanked_at` |
| `sent_as` | One row per mail sent from an address other than `bot_email`: `message_id` (primary key), `user_id`, `from_addr`, `sent_at`. The send seam writes it before the mail goes out. A Message-ID that was sent from an alias matches no thread and no room |
| `trusted_email_senders` | Per-user fnmatch allowlist for the email trust gate, read in both directions (inbound confirmation and outbound approval) |
| `email_sender_flags` | One row per mail flagged as a suspected injection attempt: `user_id`, `sender` (the lowercased address), `task_id`, `reason` (from a fixed set), `flagged_at`. `UNIQUE(user_id, task_id)`, so one mail counts once. Rows outlive their task, and those past `email_sender_flag_window_days` are pruned. No mail text or model wording is stored. See [flagged senders](../../reference/messaging/email.md#flagged-senders) |
| `outbound_drafts` | Outbound mail held by the approval gate: recipients, subject, body, headers and origin surface snapshotted at hold time, plus `status` (`pending` \| `sending` \| `sent` \| `discarded` \| `dismissed`, an interrupted send the user closed), the room it belongs to and the task that composed it. Released rows carry `sent_message_id`. `account_id` names the connected account it goes out through (NULL for the bot box), `account_backend` is `gmail_api` for the Gmail account, which has no `mail_accounts` row, and `gmail_thread_id` is the Gmail thread a held reply or forward goes out on. `from_addr` is the address at the bot's domain it goes out as, NULL for the bot writing as itself, `from_name` the name shown beside it, and `as_user` is 1 for a mail written as the user. Never expired — see [answering a held draft](../../reference/messaging/email.md#held-drafts) |
| `draft_answer_decisions` | How the reply classifier read each answer to a held draft or a parked question: which rule decided, the answer, model and latency. No text. Pruned after `[email] draft_reply_decision_retention_days` |
| `auth_mail_ids` | The Message-ID of each sign-in code, invitation and reset link Istota mailed, and when. No address, user or text. Read by `mail/marks.py`, so no task is shown such a mail. A row is pruned after 30 days, or later when a link can live longer |
| `email_thread_grants` | Who Istota may mail on one thread without approval under `outside_threads`: `user_id`, `thread_key` (a thread room token, or `gmail:gmail:<threadId>`), the folded `address`, `source` (`own_send` \| `draft_release` \| `inbound_admit`), `task_id`, `granted_at`, `last_used_at` (the bot's last send to that address on that thread) and `revoked_at`. `UNIQUE(user_id, thread_key, address)`. Written only by a human act on the thread (`mail/thread_grants.py`) — see [threads you are part of](../../reference/messaging/email.md#people-cleared-for-a-thread) |
| `email_own_sends` | A fresh send that cleared the one address the user named, written by the send seam once the mail has gone: `task_id`, `message_id`, `address`, `thread_key` (the Gmail thread it started; NULL on the bot box), `sent_at`. The deferred `own_send` grant is applied only to what a row here names |
| `mail_log_entries` | Entries owed to the mail log of an account that answers to somebody else (`user_profiles.answers_to`): `account_id`, `entry_key` (`mail:<task>` or `draft:<draft>`, unique per account), `task_id`, `content` (JSON, cleared once written), `written_at`. Appended to the account's `mail-log/YYYY-MM.md` by the scheduler's `mail-log` gate; deleted after 90 days, written or not |
| `mail_job_sends` | What a scheduled job sent from the Gmail account: `scheduled_job_id`, `account`, `gmail_thread_id`, `gmail_message_id`, `sent_at`. Read only by the correspondent posture's `email thread` filter, so a job sees its own replies on the trigger's thread and none of the user's other mail there. Holds no authorization; pruned with `task_usage` |
| `task_events` | Task-event-streaming log: `id, task_id, seq, kind, payload (JSON), created_at`, `UNIQUE(task_id, seq)`. One persisted, typed event stream per task feeding Talk / SSE / log / push consumers. `seq` is monotonic per task and assigned in the insert (`db.append_task_event`, the one writer; `EventWriter` passes a floor above its last event, resumed across retries via `get_max_task_event_seq`); rows are deleted only by `cleanup_old_tasks` (retention) |

### Web chat (per-user rooms)

| Table | Purpose |
|---|---|
| `web_chat_rooms` | One handle row per (user, room): `id, user_id, token (channel id), name, archived, color, listed, push_notifications, created_at, updated_at`. `archived` is a copy of the user's `room_dismissals` row, written with it by `db.set_room_archived_for`. One room = one `conversation_token`, each with its own `CHANNEL.md`; a shared room has one row per member, so `token` is unique per user, not globally |
| `web_chat_messages` | Bot-delivered (unsolicited) room messages — alerts / logs / notifications routed to the `web` surface via `WebTransport.deliver`: `id, user_id, token, role, title, text, created_at`. Distinct from task-backed turns; merged into room history by time |

### Rooms

The room model (defined in `schema.sql`) has one registry of rooms and one transcript for all surfaces. How the tables fit together for a room more than one person reads is in [rooms and multi-user chat](rooms.md).

| Table | Purpose |
|---|---|
| `rooms` | Canonical room registry keyed on `conversation_token`; `origin` (the surface it was created on: talk, web, email, sms or whatsapp), display name, `archived` flag (the room is dead on its surface for everybody: the bot left the Talk conversation, or the WhatsApp group lost its host or the bot; a person's own archive is in `room_dismissals`), the standing per-room `model` / `effort` / `brain` / `provider` defaults applied by `record_inbound` (with the `model_namespace` the model belongs to), `group_id` for a [group](../../reference/groups.md) link, `membership_source` (`room` for its own roster, `group` for the linked group's current members), `run_by_group` (the group a Talk or WhatsApp room was handed over to, which counts only while it equals `group_id`), `run_offered_by` (the host who made an open offer, which counts only while they are the host), `incognito` (set at creation, web rooms with one member only; `tasks.incognito` is what the memory writers read), `person_step_id` (on an email thread, the newest message when a person last stepped in) and `answered_unknown` (an email thread a stranger's first mail started and that was answered without asking; never cleared, and a correspondent's turn there loads `USER.md` only on an explicit `correspondent_user_md = on`) |
| `room_bindings` | One row per (room, surface) exposing a room; maps canonical token to each surface's ref. A ref is unique per surface |
| `room_token_migration` | Permanent forwarding from an old token (a pre-migration token, a phone room's pre-mint hash) to its room. Survives room deletion as a tombstone |
| `messages` | Canonical transcript (role user\|assistant\|system, `task_id`, `origin_surface`, `external_ids` mirror ledger). Who wrote a row is `author_user_id` for an Istota user, `author_label` for a sanitized outside sender, and `author_participant_id` for the `room_participants` row. `about_room_token` tags a private reply with the shared room it is about. `steered_task_id` is set on a `!steer` note, whose `task_id` stays NULL, and names the task it was sent to. `approval` is what the turn's task asked its user to approve and how that ended, as JSON, written when `cleanup_old_tasks` deletes the task (`rooms/approval_records.py`) |
| `messages_fts` | FTS5 index over `messages.body` and `title`, kept in step by triggers; backs message search |
| `room_members` | Per-user sidebar membership; web visibility resolves through this, not the single-owner `rooms.user_id` |
| `room_participants` | Everyone seen in a room, Istota user or not: `surface`, `surface_ref`, `user_id`, `kind` (`principal` \| `guest` \| `agent`), `display_name`, `joined_at`, `left_at`. A history: leaving stamps `left_at`, rejoining inserts a new row, and the partial unique index covers present rows only |
| `room_policy` | Created when a room is first shared or a guest writes in it: `host_user_id`, `speech_mode`, `disposition`, `guest_reply` (`off` \| `held` \| `direct`), `max_bot_turns_without_human`, the veto state, `announced_at` (never set for an email thread room) and `audience_told` (JSON: the group and the people a group-run room was last told keep its material out) |
| `room_vetoes` | One row per person who switched the bot off in a room, with `agreed_at` for their own `!<bot> on`. Emptied when the room comes back on. For an email thread or a WhatsApp group these rows, `room_policy`, the binding and the participants (as digests) outlive a deleted room, so the bot stays off there |
| `room_notices` | Veto replies owed to a Talk conversation or WhatsApp group by a process that cannot post there itself, and the notices about who keeps a group's material out, posted at most once by the scheduler's `room-notices` gate (which also posts the one-time announcement, tracked on `room_policy.announced_at`) |
| `room_epochs` | Who joined a room others already read, numbered per room. The `after_*` columns are unused. `epoch = 0` rows record a surface's first observed roster |
| `speech_gate_decisions` | The speech gate's audit log: rung, whether it spoke, model, latency, the disposition in force, the reply kind (`reply` or `ack`) when it spoke, the kind of ack the classifier read (`ack_type`), whether an ack was answered with a reaction (`reacted`) and with which emoji (`reaction`), and a pointer to the message, never its text. Pruned after `[speech_gate] decision_retention_days` |
| `room_dismissals` | One row per person and room they archived in web chat, with the time in `dismissed_at`. The `room_members` row stays, since the person still reads the room. Cleared when they unarchive the room or join it anew |
| `room_read_state` | Per-surface, per-user read cursors driving unread badges |
| `message_stars` | Per-user starred messages (Talk has no per-message star API, so this is web-only) |
| `id_high_water` | The highest id that `messages` and `message_deletions` ever issued. Both ids are stream cursors, so an id must not be given out twice after a deletion |
| `message_deletions` | Hard-delete ledger with its own stream cursor, so a reconnecting client learns what vanished while it was away. Pruned at 30 days |

### Groups

| Table | Purpose |
|---|---|
| `permissions` | What an admin gave a user or a group: `holder_kind, holder_id, permission, granted_by, granted_at`. Read through `permissions.may`, where an admin needs no row. A group's row gives its members nothing |
| `groups` | A named set of Istota users with a store of its own; `group_id` is also a directory under `{mount}/Groups/`. `kind` is display-only. Archived rather than deleted |
| `group_members` | Membership history: removal sets `ended_at` and a re-join inserts a new row |
| `group_kv` | Key-value store shared by a group's members; `written_by` is provenance, never authorization |
| `group_events` | Group audit log: actor, event type, subject user and details |
| `group_room_requests` | One row per group-room creation request, so a retried request returns the room the first one made; the same request id with different parameters is a conflict |

See [groups](../../reference/groups.md).

### Notifications

| Table | Purpose |
|---|---|
| `notifications` | The durable open set of what is waiting on a user — the inbox behind the app-bar bell. One row per thing needing attention: `source` (the registered producer), `dedup_key` (its stable identity), an optional `object_type` / `object_id` the resolver validates, `severity`, `actionable`, `title` / `body` / `params`, an in-app `link` checked against an allowlist on every read, `occurrences`, `seen_at`, and `state` (`open` \| `resolved` \| `dismissed` \| `stale`). `UNIQUE (user_id, source, dedup_key)` is what makes a producer idempotent |

`last_delivered_at` records only a send that reached a destination. `send_notification` returns False when none is configured, and a send that reached nobody must not suppress the next one.

The order is `updated_at DESC`, not `created_at DESC`. A reopened row keeps its `created_at`, and by that order it would raise the badge while it sorts below fifty newer rows.

`idx_notifications_object` leads with `user_id`, and so does `resolve_by_object`. Panel ids come from the per-user health module DB, where every user has a panel `12`, so a close path keyed on `(source, object_type, object_id)` alone would close other users' rows too.

See [notifications and the inbox](web.md#notifications).

### Web sign-in and devices

| Table | Purpose |
|---|---|
| `web_auth_identities` | Native web login identities: email, scrypt `password_hash`, `credential_epoch` (bumped to revoke sessions), `disabled`. Separate from inbound email routing addresses |
| `web_auth_retired_epochs` | The epoch of a user with no email identity: one whose identity was deleted, who was removed, or who signed out everywhere. Sessions with an older one stay revoked |
| `web_auth_ended_sessions` | Ids of web sessions that logged out, so a copy of the cookie is refused. Kept for `[web] auth_session_max_days` and seven days more |
| `web_auth_browser_watch` | Users whose sign-ins from a new browser are announced: everyone from their first sign-in on |
| `web_auth_tokens` | One-use enrol, reset and login links, stored as digests |
| `web_auth_sign_ins` | Pending email sign-ins: a code and a client secret, both stored as digests |
| `web_auth_attempts` | Sign-in attempts by kind and key, for throttling |
| `web_auth_step_ups` | Step-up confirmations for sensitive actions, bound to the session and the action |
| `web_mobile_auth_requests` | Short-lived browser approvals for the iOS app's sign-in; raw codes and verifiers are never stored |
| `web_mobile_pairings` | QR sign-in codes a signed-in browser shows for the iOS app ([mobile pairing](../../reference/protocols/mobile-pairing-v1.md)): a digest of each five-minute, single-use code, the minting user's sign-in method, credential epoch and time of sign-in, and the handoff request a spend created |
| `secret_links` | One-purpose links that let a user do one thing without a web session, such as entering a secret (`webui/secret_links.py`); token digests only, and `params` never holds a secret |
| `relics` | Pages Istota made for a user (`relics/store.py`): owner, name, title, digest and what the page has saved. The HTML is a file of its own under `{db_path.parent}/relics/` |
| `relic_devices` | Browsers allowed to open one relic each: digests of the cookie and of the home-screen launch key, the browser's name and the credential epoch it was allowed under. Foreign keys are not enforced, so whatever deletes a relic deletes these too |
| `relic_shares` | The one share of a relic: whether it follows later versions, the digest of the shared version, when it ends, whether it has a public link and the digests of that link's two keys. The token is an encrypted row of `secrets`, service `relic_share`, and the frozen copy a file beside the relic's. Deleted with the relic by hand too |
| `relic_share_readers` | The users and groups a share opens for. Group membership is checked on each request and not copied here. Deleted with the share by hand |
| `push_devices` | Native push registrations: platform token, auth binding, encryption keys, relay route and enrolment state |
| `push_state` | Per-user chat watermark: the last message pushed |
| `push_relay_revocations` | Relay routes still to be revoked after a device was removed or re-enrolled; names the capability file, never the capability |

### Credentials, wallet and egress

| Table | Purpose |
|---|---|
| `forge_accounts` | The Git account a user or a group connected, one row per forge, and the name and email for their commits (`name = 'commit_identity'`): `owner_kind, owner_id, name, sealed, updated_by, updated_at`. `sealed` is one JSON object under the master key, so the address and its token change together. `credentials/forge_accounts.py` is the only writer |
| `credential_bindings` | Which hosts and headers a stored credential may be sent to through the credential broker, whether it is revealable, and its source and kind |
| `credential_grants` / `credential_grant_rooms` | Where a user lets a credential be used: every room or listed rooms, which methods, whether scheduled tasks may use it |
| `credential_task_grants` | The grants a task was given, snapshotted with their policy revision |
| `secrets_history` | The previous encrypted value of a `secrets` row on each update, delete or restore. Pruned after `[security] credential_history_days` |
| `credential_audit` | Credential actions per user: name, action, actor, details. Pruned after `[security] credential_audit_days` |
| `recovery_code_state` | Per recovery-code set: format, total and which codes are spent |
| `recovery_fill_authorizations` | One explicit approval to fill one recovery code on one host |
| `wallet_cards` / `wallet_policies` | A user's payment cards (label, brand, last four, expiry; the card details themselves are `secrets` rows under service `wallet`) and their spending limits |
| `wallet_purchases` | Purchase requests: merchant, amount, state, approval and fill count. Expired by the cleanup pass |
| `egress_grants` | What an owner approved for a subject's network reach (`cron:<name>` or `assignment:<id>`), or an admin for a user's own chats (`chat`): a host, a skill, a stored credential, a public or open reach, or a job's mail that follows the owner's setting for sending mail. A row means approved |
| `network_requests` | A user's request that their own chats may reach one public host: host, reason, whether it came from a chat or from Settings, status, and who decided. `created_via = 'admin'` is an admin who allowed the host with no request. One pending row per user and host. Grants nothing: an approval is an `egress_grants` row under `chat`. A settled row is pruned after 180 days, except an approval still in force |
| `site_rules` | A site that an admin allowed for everyone, or blocked for everyone (`user_id = ''`) or one user: host, rule, note, who set it and when. An allow for one user is not here but in `egress_grants`, under `chat`. A block covers the names below its host. `rooms/network_decisions.py` is the only writer, and the removal of a user deletes their rows. A release without the table ignores it |
| `egress_refused` | What a subject tried and was refused, with a hit count, for the owner to review. Grants nothing |

See [wallet](../../reference/wallet.md), [Security](security.md) and [Network access](egress.md).

### Relays and sharing

| Table | Purpose |
|---|---|
| `message_relays` | Relay questions between users: asker, recipient, destination surface, question, state, the answer and its return to the asker |
| `relay_blocks` | A recipient's block on one asker. Asking is open by default between users of one installation |
| `relay_reply_candidates` | A recipient's early reply quoting a relay question still being sent, held until ingest can match it |
| `whatsapp_skill_requests` | Durable WhatsApp skill requests and relays awaiting approval or delivery: kind, recipient, previews and their digests, state. A held web address is the kind `outbound_url`, whose text is cleared once its task has ended |
| `location_share_grants` | Consent for a location share into a room: precision, duration, audience, state. Metadata only; observations stay in the owner's `location.db` |
| `location_share_cards` | One map card per share result: the projected observation and its map image, never a raw ping |
| `shared_sources` | Things shared with Istota over open protocols: an ICS feed or an Open Cloud Mesh folder share. The bearer secret is never here |
| `shared_feed_cache` | The last good body of each ICS feed, filled by the `sharing-ics-poll` gate so a task never makes the daemon fetch |
| `istota_events` | Events Istota organizes for a user on its own calendar; the confirmed ones are served at the user's calendar feed |
| `received_invitations` | Invitations other people sent a user, from authenticated mail whose sender is the organizer |
| `calendar_feed_tokens` | The SHA-256 digest of each user's calendar feed token; one live token per user |

See [Messaging](messaging.md) and [Connections](connections.md).

### Scheduling

| Table | Purpose |
|---|---|
| `scheduled_jobs` | Cron job definitions (synced from CRON.md, plus the auto-seeded `_module.*` rows): schedule, timezone, prompt, command or skill, model, effort and brain overrides, the failure counters and `auto_disabled_at`, the job's network `reach` and `egress_request`, `send_mail` (`held` \| `policy`), the `precheck` command, `mail_posture` (empty derives it, or `correspondent` \| `owner`), and `file_error`, why the job's entry in the file does not load. A job with a `file_error` keeps its row and its approvals and does not run |
| `briefing_state` | Last-run timestamps per briefing per user |
| `shared_block_configs` | Admin-managed definitions of module-owned shared briefing blocks (cron, render mode, trust flag, sources JSON). Seeded once from config, DB-authoritative thereafter |
| `briefing_shared_block_state` | Last-run timestamps for shared-block generation (global, not per user) |
| `istota_file_tasks` | Tasks sourced from TASKS.md files (content-hash identity) |
| `group_briefing_configs` | A group briefing edition and its audience: group, cron, timezone, generation mode, channel, exclusions, admin hold |
| `group_briefing_source_grants` | A member's grant of one of their sources to a group edition, with its audience and channel |
| `group_briefing_runs` | One generated occurrence of an edition: state, lease, the rendered subject, body and document |
| `group_briefing_recipients` / `group_briefing_parts` | Per-recipient delivery of a run, with retries and the destination, and the parts a long body is split into |
| `group_briefing_preferences` / `group_briefing_group_preferences` | A member's mutes for one edition, or for every edition of a group |
| `group_briefing_migrations` | Progress of the move from legacy shared briefings to group editions |

Group briefing runs are pruned at `[briefings] archive_retention_days` by the cleanup pass. See [briefings](briefings.md).

### Assignments

Goals Istota carries across days. Every timestamp in these tables is ISO-Z, like `task_usage`. See [Assignments](assignments.md).

| Table | Purpose |
|---|---|
| `assignments` | One goal: slug, title, autonomy, state, budget, deadline, cadence, model, the scratchpad directory and `next_wake_at` |
| `assignment_items` | The checklist, each item with an optional validator and its status |
| `assignment_frozen` | Frozen commitments, one per `(assignment_id, name)` |
| `assignment_wakes` | One row per wake: its task, what fired it, the outcome, the progress note and summary, and its cost |
| `assignment_snapshots` | Scratchpad snapshots taken around a wake, with a SHA-256 |
| `assignment_inbox` | Messages waiting for the next wake, marked trusted or not, and the wake that consumed each |
| `assignment_actions` | Hand-offs a wake left for the user, with status and due date |
| `assignment_attempts` | What a wake tried against a target and how it went; repeated failures on one target pause the assignment |
| `assignment_events` | Append-only audit log: kind, actor, payload |

### Memory

| Table | Purpose |
|---|---|
| `sleep_cycle_state` | Per-user nightly memory extraction state, and `facts_reviewed_at`, the last review of facts nobody has confirmed for a while |
| `channel_sleep_cycle_state` | Per-channel memory extraction state |
| `memory_chunks` | Text chunks for hybrid search; carries `valid_from` / `valid_until` episode-window columns, after which a chunk is no longer recalled. `user_id` and the nullable `room_namespace` both read a row, see [Memory](memory.md#who-reads-a-row) |
| `memory_chunks_fts` | FTS5 virtual table (trigger-synced from memory_chunks; the update trigger fires on `content` only) |
| `memory_chunks_vec` | sqlite-vec embeddings for `memory_chunks`, created on demand by `ensure_vec_table()`; not in `schema.sql` |
| `knowledge_facts` | Temporal subject/predicate/object triples (freeform predicates); `valid_from` / `valid_until` bound a fact's currency, and `last_confirmed_at` says when it was last stated |
| `knowledge_facts_audit` | Append-only audit trail of KG fact add/supersede/invalidate/delete ops, and of the nightly entries that were rejected |
| `user_skills_fingerprint` | Skills version tracking for "what's new" |

### Monitoring

| Table | Purpose |
|---|---|
| `heartbeat_state` | Per-check monitoring state (timestamps, consecutive errors) |
| `reminder_state` | Shuffle queue for briefing reminders |

### Usage

| Table | Purpose |
|---|---|
| `task_usage` | One row per brain attempt — tokens, cost, timing, and the identity to attribute them |
| `task_usage_models` | Per-model split of one `task_usage` row, where the brain reports one |
| `code_review_calls` | Rounds charged per task by the `code_review` skill's own model calls (`task_id, calls, updated_at`), counting rounds whether or not the response parsed. Cascades with the task |

`task_usage` has no foreign key to `tasks`, on purpose. `cleanup_old_tasks` deletes tasks at `task_retention_days` (7) and a usage row must outlive that, at `usage_retention_days` (180), so `task_id` dangles afterwards. It is NULL outright for the daemon's own model calls, which have no task — the sleep cycle, shared briefing blocks, health OCR, code review — and `origin` names which. The denormalized identity columns (`user_id`, `source_type`, `brain_kind`, `model`) keep every row self-sufficient, so no aggregate ever joins `tasks`. `tasks.id` is `AUTOINCREMENT`, so a dangling `task_id` can never be reassigned.

Two traps in this table. Every date comparison against it uses the ISO-Z format `created_at` stores, not the `datetime('now')` idiom `cleanup_old_tasks` uses. A space sorts below `T`, so mixing the two drops rows of the boundary day with no error. And every token aggregate must filter on `has_totals`: a run killed before its result frame has meaningless zeroes in the token columns.

The `task_usage_models` foreign key is there for the reader only. Istota never sets `PRAGMA foreign_keys=ON`, so `prune_old_usage` deletes children explicitly and parents second, on one connection.

### Outbound traffic

| Table | Purpose |
|---|---|
| `task_traffic` | Where a task sent something: one row per task, path and destination, with counts and byte totals that every attempt adds to. `would_stop` counts addresses that failed a check, and `held`, `stopped` and `cleared` what became of them where addresses are held. `blocked` (an admin's block) and `unlisted` (not on the task's list) are parts of `refusals`, as `held` and `stopped` are; what is left of it has another reason. The byte columns are NULL where the path cannot count, never 0. A destination of `*` stands for more than one, and `note` says why: `cut` past 200 destinations, `incomplete` when the record has gaps |
| `traffic_findings` | What a fixed rule found in those rows, with the numbers it looked at, and whether an admin closed it as expected or real. An open one with a `closed_at` was closed as real and happened again |
| `traffic_evidence` | A transcript that a finding keeps: the task, the attempt, the brain, and the name and size of the copy in `traffic-evidence/<user>/` beside the database. Written and deleted by `outbound/evidence.py`. Backups hold the row and not the file, and the clean-up deletes a row that has none |
| `traffic_reviews` | A [scheduled review](egress.md#the-record-of-traffic) of the other two: its period, the figures that code computed, the model's comments by finding, and how many entries of its answer did not count. Written as `failed` before the model is asked. With no `failure` such a row is still running, or its process died |

On the path `share`, `destination` is who received something, in lower case, as `outbound/recipients.py` spells it: a mail address as it is, `user/<id>`, `group/<id>`, `cloud/<account>@<server>`, `room/<token>`, `space/<id>`, `domain/<domain>`, `topic/<name>`, `public` for everybody or everybody with the link, and `unnamed`. No host and no mail address holds a slash, so these cannot be taken for one. An address has no prefix, which makes one that the user named for a mail known for a share too.

`outbound/store.py` owns all but `traffic_evidence`. Like `task_usage` the first two have no foreign key to `tasks`, name their user themselves and store ISO-Z times. They are pruned at `traffic_retention_days` (90), except findings that are still open. Reviews are pruned by their own age, and whatever deletes a finding takes the comments about it out of them, because the number of the last finding is given to the next one. `kept_tasks` works out from `task_ids` which tasks `cleanup_old_tasks` leaves: those of an open or real finding, until that many days after they ended. So a `tasks` row can be older than `task_retention_days`, and a reader that takes a row's presence for its age adds `db.within_retention_sql`. A row holds no path, query, subject or body. What writes and reads them: [Network access](egress.md#the-record-of-traffic).

See [token usage and cost](../../reference/usage.md) for what is recorded and how it is read back.

### Unused

| Table | Purpose |
|---|---|
| `monarch_synced_transactions` / `csv_imported_transactions` | Nothing reads or writes these two. The live ones have the same names and are in each user's `money.db`. They stay because dropping them would be a migration on installs that may have rows |

## Module databases

`Config.module_db_path(user_id, module)` gives the path, by default `{db_path.parent}/modules/{user}/{module}.db`. Every one is on local disk in WAL mode, as is the framework database. WAL needs a shared memory file that does not work on the rclone mount. `python -m istota.maintenance.db_relocate` moves the databases of an install that still has them there. Files a user sees, such as health uploads, ledgers and feed exports, stay in the workspace. `maintenance/db_backup.py` takes the snapshots and `maintenance/db_restore.py` puts them back. See [Backups](../../reference/backups.md).

### Feeds (per-user feeds.db)

| Table | Purpose |
|---|---|
| `feed_categories` | User-defined feed categories |
| `feeds` | Subscribed RSS/Atom/Tumblr/Are.na feeds with their poll state, and one row per feed of a source (`source_id` set, never polled itself) |
| `feed_sources` | Where mail is read into feeds (`provider`: `gmail` a label, `alias` an address, `imap` a folder of a mail account): its category, interval, grouping, filters, cursor, poll state and the counts of skipped mail |
| `mail_feeds` | Which mail of a source goes to which feed, by `identity` and `match_text`. A row with `feed_id` null and `removed_at` set is a removed feed, whose later mail is dropped |
| `feed_source_queue` | Messages found and not stored yet, by id, with the attempts so far. For an address, `payload` has the message itself, compressed |
| `feed_entries` | Aggregated feed content + read/star state, plus `embed_url` (an inline video player) and `file_url` (an attachment such as a PDF) |
| `feed_entries_fts` | FTS5 index over entry title, author and text, kept in step by triggers |
| `entry_images` | Repeat-image index (`entry_id`, `image_key`, `seen_ts`) backing the reader's reblog-image suppression |
| `schema_meta` | Schema version, the global default poll interval, and `feeds_settings.image_dedupe_window_days` |

A poll updates an entry it has already seen, so a correction by the publisher arrives. User state (`status`, `starred`, `starred_at`) and `fetched_at` are never overwritten: `fetched_at` is the first sighting. And a field is only overwritten by a non-empty value, so a sparser re-fetch cannot blank a title. The "N new entries" count still means newly inserted; refreshes are counted separately.

### Location (per-user location.db)

| Table | Purpose |
|---|---|
| `location_pings` | Raw GPS pings posted to `/webhooks/location` (Overland or the iOS app) or imported from Garmin, tagged by `source` |
| `places` | Named geofences |
| `visits` | Detected place visits |
| `location_state` | Per-user location tracking state |
| `dismissed_clusters` | Clusters the user chose not to save as places |
| `deleted_ranges` | Time the user deleted from their history, kept so that nothing fills it again |
| `schema_meta` | Schema version |

### Health (per-user health.db)

| Table | Purpose |
|---|---|
| `stats` | Body stat time series (metric, value, unit, date, source) |
| `panels` | Lab panels (blood, urine, stool, saliva) |
| `biomarkers` | Individual results linked to a panel |
| `biomarker_explainers` | Cached explainer text per (name, direction) |
| `biomarker_refs` | Bundled canonical reference ranges and aliases |
| `encounters` | Visits, procedures, screenings, hospitalizations |
| `diagnoses` | Conditions with status (active, resolved, chronic) |
| `diagnosis_encounters` | Which appointments a condition was seen at (many-to-many; real FKs, cascading) |
| `immunizations` | Vaccine administration records |
| `immunization_refs` | Bundled canonical vaccine list and schedules |
| `medications` | Prescriptions, OTC drugs and supplements; `active` marks the current regimen, a dose change is a new row |
| `documents` | Stored paperwork, one row per blob, deduped by content hash |
| `document_links` | Polymorphic join: which records a document evidences |
| `health_settings` | Profile (DOB, height, sex) and unit display preferences |
| `schema_meta` | Schema version |

### Briefings (per-user briefings.db)

Blocks, their sources, and the archive of rendered results live in a per-user `briefings.db`. Schedule and delivery stay framework-owned in `briefing_configs`.

| Table | Purpose |
|---|---|
| `briefing_blocks` | The blocks a user's briefing is assembled from, in order |
| `briefing_block_sources` | Per-block source rows (kind + config) |
| `briefing_items` | Items gathered for a block |
| `briefing_item_state` | Per-item seen/dismissed state for next-run dedup |
| `briefing_archive` | Rendered briefing results |
| `schema_meta` | Schema version |

Archived results are pruned by `[briefings] archive_retention_days` on insert, and individually deletable from the web reader.

### Money (per-user money.db)

The schema is in `money/db.py`, `money/config_store.py` and `money/portfolio.py`. The ledgers are files in the workspace.

| Tables | Purpose |
|---|---|
| `invoices`, `invoice_lines`, `invoice_payment_matches`, `invoice_schedule_state`, `invoice_overdue_notified` | Invoices, their lines (an entry is billed at most once), matched payments, and the scheduling and overdue-notice state |
| `invoicing_settings`, `invoicing_companies`, `invoicing_clients`, `invoicing_services` | Invoicing configuration |
| `work_entries` | Logged work, billed through `invoice_lines` |
| `money_transactions`, `money_bookings` | Imported transactions, and what each ledger did with each one |
| `money_import_batches`, `money_import_staged_rows` | One batch per uploaded file or sync, and the parsed rows that wait for the commit |
| `money_import_conversions`, `money_import_layouts` | Statements being converted to a CSV, and the layouts learned from them |
| `import_accounts`, `import_account_ledgers` | The accounts that imports come from, and the account each one is in each ledger |
| `ledger_routes` | What each ledger takes from an import, its order and whether it is archived |
| `money_categories`, `category_ledger_accounts`, `money_tags` | Categories, the account a category books to in a given ledger, and tags |
| `monarch_settings`, `monarch_profiles`, `monarch_tag_filters`, `monarch_synced_transactions` | Monarch sync configuration (`monarch_tag_filters` holds include tags only) and the transactions already synced |
| `csv_imported_transactions`, `transaction_rules_v2` | CSV import dedup and categorization rules |
| `transaction_rules`, `monarch_account_map`, `monarch_category_map` | Older rules. They exist until the migration to `transaction_rules_v2` has run, and are dropped then |
| `tax_settings`, `tax_schedules`, `tax_year_rates`, `tax_account_patterns` | Quarterly tax estimator inputs |
| `money_fx_rates` | Exchange rates from NBP and the ECB as published, with the table reference; never updated or deleted |
| `money_fx_coverage` | The range of days the exchange-rate sync has fetched, per source and currency |
| `portfolio_accounts`, `portfolio_positions`, `portfolio_snapshots`, `portfolio_classifications` | Portfolio holdings, snapshots and classifications |
| `kv_store`, `schema_meta` | Module key-value state and schema version |

See [Money](money.md).

## Key operations

### Task lifecycle

```python
create_task(conn, prompt, user_id, source_type="cli", ...)  # -> task_id
claim_task(conn, worker_id, user_id=None, queue=None)        # -> Task | None
update_task_status(conn, task_id, status, result=None, ...)  # completed/failed
set_task_pending_retry(conn, task_id, error, retry_delay_minutes)  # waits before the retry
set_task_confirmation(conn, task_id, confirmation_prompt)     # -> pending_confirmation
cancel_task(conn, task_id)                                    # sets status 'cancelled'
cancel_pending_task(conn, task_id)                            # the same, only while 'pending' -> bool
is_task_cancelled(conn, task_id)                              # reads cancel_requested
```

### Conversation history

```python
get_conversation_history(conn, token, exclude_task_id=None, limit=10, retention_days=None)
# Returns: list[ConversationMessage(id, prompt, result, created_at, actions_taken, source_type, user_id, ...)]
```

A running task is stopped by setting `tasks.cancel_requested = 1` (`!stop`, the web cancel endpoint), which the worker polls through `is_task_cancelled`. A `pending` one has no worker to read it and is ended with `cancel_pending_task`. `commands.stop_task` picks between the two.

### Cleanup

```python
expire_stale_confirmations(conn, timeout_minutes)  # -> list of expired tasks
fail_ancient_pending_tasks(conn, fail_hours)        # -> list of failed tasks
cleanup_old_tasks(conn, retention_days, *, traffic_retention_days=90)  # -> count deleted
prune_old_usage(conn, retention_days)               # -> count deleted (children first)
```

## Single source of truth for `Task` columns

Every helper that returns a `Task` selects the shared `_TASK_COLUMNS` list. [Adding a column to tasks](tasks.md#adding-a-column-to-tasks) has the six places that a new column goes to.

## WAL mode

SQLite WAL mode allows concurrent reads from multiple threads (talk poller, workers, CLI) while the scheduler thread writes. Each worker creates fresh DB connections per call. `init_db` sets `journal_mode=WAL` once, since the mode is stored in the file header; `get_db` opens each connection with a 30-second lock wait (the dispatch loop's read-only scans pass a shorter `busy_timeout_ms`), `synchronous=NORMAL`, and foreign keys off.

## Schema initialization

The CLI command `istota init` creates the database and calls `db.init_db`; an update runs it again. It refuses a database stamped by a newer release (`SchemaTooNew`, read from `PRAGMA user_version`) before writing anything, runs the `_migrate_*` steps in `_run_migrations` so new columns exist before `schema.sql` creates indexes on them, applies `schema.sql` (every statement is `IF NOT EXISTS`), and stamps `user_version` with `SCHEMA_VERSION`. `memory_chunks_vec` is the one framework table not in `schema.sql`: `memory/search.py` creates it (`ensure_vec_table`) when sqlite-vec is available. `knowledge_facts`, its audit table and `web_user_tokens` are in `schema.sql` and are also created by their own modules on first use.
