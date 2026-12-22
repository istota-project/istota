# Database

Istota uses SQLite with WAL mode for concurrent access. The framework database is `istota.db`; most of its operations live in `db.py`, and some subsystems keep a store module of their own (`memory/knowledge_graph.py`, `notifications/store.py`, `assignments/store.py`, `briefings/group_store.py` and others). The schema is defined in `schema.sql`. Each per-user module (feeds, location, health, briefings, money) has a database of its own, described [below](#feeds-per-user-feedsdb).

## Tables

### Core

| Table | Purpose |
|---|---|
| `tasks` | Task queue with full lifecycle: id, status, source_type, user_id, prompt, conversation_token, talk_delivery_token, priority, attempts, `last_heartbeat` (worker-liveness ping for stuck-task reclaim, ISSUE-112), execution trace, model/effort overrides, plus `skill` / `skill_args` for skill-task dispatch. For a room turn, `audience` records who read the room (`private` \| `principals` \| `mixed`), `guest_participant_id` is set when the task answers a guest, and `is_group_chat` when the surface reported a group. `about_room_token` names the shared room a turn in a private room is linked to, and `private_park` marks a park whose question was asked privately ([private replies](../development/internals/rooms.md#private-replies)). For a scheduled job, `job_phase` is `precheck` on the run of its CRON.md `precheck` and empty on its prompt; a prompt task a precheck queued carries the precheck's capped stdout in `precheck_output`, and from `email watch` the trigger it printed (`trigger_key`) and the watch cursor to commit once the task succeeds (`trigger_cursor`), all written by the scheduler |
| `user_resources` | Per-user folder mounts (`folder`) + internal `shared_file` organizer state |
| `user_profiles` | Per-user profile fields (display_name, timezone, channels, worker overrides, disabled_skills, disabled_modules, email_addresses, trusted_email_senders, correspondent_scopes, weak_turn_scopes, the purpose `routing` table, default room and destination, outbound approval, answer_unknown_senders and correspondent_user_md, relay and calendar delivery, push and chat-display preferences, google_scopes, quick_notes_folder) |
| `profile_generation` | One counter, bumped by triggers on every write to `user_profiles` and `briefing_configs`. Each process re-applies the profile and briefing overlays only when it moved (`config.refresh_user_profiles_if_changed`), so a saved profile or briefing schedule reaches the scheduler, web app and webhook receiver without a restart |
| `user_profile_managed_fields` | Which profile fields `istota user ensure --managed` asserts on every converge, so the web refuses to edit them rather than let the edit be reverted |
| `user_avatars` / `bot_avatar` | Each user's picture, one row per source (`upload` or `nextcloud`, the latter fetched by the `avatar-import` gate; an upload wins), and the deployment's bot icon. The image bytes are stored in the row |
| `workspace_pins` | A user's pinned workspace items: provider, ref, name, MIME type and web URL |
| `config_change_requests` | The web config editor's pending change to `config.toml`, the deployment credentials or the admins file, waiting for the host applier (`istota config-request`). Secret leaves are stored as sentinels; new credential values are sealed with the master key and nulled when the host takes the row. At most one row is open |
| `briefing_configs` | Briefing schedule + delivery (cron, conversation_token, `output`, enabled flag). Content lives in the per-user briefings module DB, not here |
| `secrets` | Per-user encrypted credentials (Fernet over scrypt-derived `ISTOTA_SECRET_KEY`). Every update, delete and restore copies the old value to `secrets_history` ([below](#credentials-wallet-and-egress)) |
| `location_ingest_tokens` | One row per device that may post to `/webhooks/location`: `user_id`, the SHA-256 `token_hash` (never the token), `token_tail` (last four characters), `kind` (`app` for a token the iOS tracker minted for its own `device_id`, `code` for one shown as a QR code or pasted into Overland), `label`, `created_at`, `last_used_at`. Unique on `(user_id, device_id)` where `device_id` is set, so setting a phone up again replaces its row; at most 20 rows per user. Not tied to a web session. In the framework DB because the receiver resolves the user from the token before it opens a `location.db`. See [GPS location tracking](../development/internals/location.md#ingest-tokens) |
| `device_tokens` | One row per `(user_id, device_id)` for the iOS shell's native actions: the SHA-256 `token_hash` (never the token), `token_tail`, `scopes` (space-separated, sorted; `notes` and `voice`), `label`, `created_at`, `last_used_at` (written at most once a minute). Minting again for a device replaces the token in place. Accepted only by `POST /istota/api/workspace/notes`, `POST /istota/api/chat/voice` and `DELETE /istota/api/devices/self`; removed with the user's profile. Settings → Devices lists it joined with the same phone's `location_ingest_tokens` row on `device_id`, and `DELETE /istota/api/devices/phones/{device_id}` removes both in one transaction. See `istota.webui.device_tokens` |
| `quick_note_keys` | Idempotency keys for quick notes, `(user_id, client_note_id)` with the written file's `path` (NULL while the create is in flight). A retried create replays to the stored path. Pruned after 30 days on each create, and removed with the user's profile |
| `google_oauth_tokens` | Google OAuth access/refresh token pairs (Fernet-encrypted at rest) |
| `web_user_tokens` | Retained user-scoped Nextcloud OAuth pairs for post-as-user Talk mirroring; encrypted with the web-only `ISTOTA_WEB_TOKEN_KEY` (distinct salt + table from `secrets`, so "who can decrypt" stays greppable) |
| `task_logs` | Structured task-level observability |
| `task_steers` | Mid-run steering notes for a running task (`!steer`): per-task monotonic `seq`, `pending` / `consumed` / `dropped`, plus who steered and from which surface |
| `istota_kv` | Per-user key-value store for script runtime state |
| `shared_kv` | Cross-user namespaced JSON store. Reads are open; writes are admin-only and fail closed. Substrate for curated shared briefing content |
| `_migration_state` | Markers for one-time data migrations, so each runs exactly once |
| `db_creation` | One row: a random `creation_id` stamped the first time `init_db` runs on the file. The backup records it with each snapshot and quarantines a framework snapshot whose id differs from the last good one, which is how a database recreated over a lost one is told apart from the real one. A restore stamps and records the id it puts in place |

### Messaging

| Table | Purpose |
|---|---|
| `talk_poll_state` | Last message ID per Talk conversation |
| `talk_messages` | Poller-fed message cache for conversation context |
| `processed_emails` | Email dedup with RFC 5322 thread tracking |
| `email_poll_state` | Inbound poll cursor, one row per polled folder: `folder, uidvalidity, last_uid, updated_at`. Each tick takes the oldest `email_poll_batch_size` UIDs *above* `last_uid`, so the batch is a boundary rather than a window and a backlog drains instead of truncating. A changed `uidvalidity` means the mailbox was recreated and UIDs restarted, so the cursor is meaningless and resets (ISSUE-250) |
| `sent_emails` | Outbound email tracking: threading replies onto the bot's sends |
| `mail_accounts` | Mail accounts a user connected: IMAP host, port, security and folder, plus optional SMTP and sender identity. Metadata only; the passwords are `secrets` rows under service `mail_account`. `mail/accounts.py` is the only writer |
| `processed_sms` / `sent_sms` | Inbound SMS dedup (provider, message and event ids, disposition, no body) and one row per logical outbound SMS (status, segments, body length and SHA-256, never the text) |
| `sms_opt_outs` | Phone numbers whose provider reported a STOP; a START removes the row |
| `sms_parked_status` | A delivery callback that arrived while its send was between claim and settle, held until the send settles; pruned past its window |
| `whatsapp_user_bindings` | Each user's WhatsApp identity, per adapter (`bsuid` for the Cloud API, `jid` for Baileys), with opt-out and last-message times for the 24-hour window |
| `processed_whatsapp` / `sent_whatsapp` | Inbound WhatsApp dedup (no body, number or payload stored) and one row per logical outbound message, inserted `pending` before the API call so a timeout leaves `unknown` rather than a resend; carries Meta's pricing fields |
| `whatsapp_parked_status` | A status callback that arrived while one of the bot's sends was between claim and settle, keyed by a fingerprint of the message id rather than the id; pruned past its window |
| `whatsapp_runtime` | One row: the Cloud API billing block, and the Baileys pairing request the web page or CLI wrote for the daemon to act on |
| `signup_tags` | One row per credential Istota created with a signup address: `tag, user_id, slug`, plus `reserved_at`, `opened_at` (null while the vault write is pending), `task_minted_at` and `closed_at`. `UNIQUE(user_id, slug)`. Deleting the credential from the vault closes the tag. See [signup addresses](../reference/messaging/email.md) |
| `signup_emails` | Mail filed against an open signup tag: `tag, user_id, sender, subject, body, received_at`. Never used as a task prompt; read through `istota-skill email signup-inbox`. Bodies are blanked after `[email] signup_body_retention_days`, rows kept. The matching `processed_emails` row has `routing_method = 'signup'` |
| `trusted_email_senders` | Per-user fnmatch allowlist for the email trust gate, read in both directions (inbound confirmation and outbound approval) |
| `email_sender_flags` | One row per mail flagged as a suspected injection attempt: `user_id`, `sender` (the lowercased address), `task_id`, `reason` (from a fixed set), `flagged_at`. `UNIQUE(user_id, task_id)`, so one mail counts once. Rows outlive their task, and those past `email_sender_flag_window_days` are pruned. No mail text or model wording is stored. See [flagged senders](../reference/messaging/email.md#flagged-senders) |
| `outbound_drafts` | Outbound mail held by the approval gate: recipients, subject, body, headers and origin surface snapshotted at hold time, plus `status` (`pending` \| `sending` \| `sent` \| `discarded` \| `dismissed`, an interrupted send the user closed), the room it belongs to and the task that composed it. Released rows carry `sent_message_id`. `account_id` names the connected account it goes out through (NULL for the bot box), `account_backend` is `gmail_api` for the Gmail account, which has no `mail_accounts` row, and `gmail_thread_id` is the Gmail thread a held reply or forward goes out on. Never expired — see [answering a held draft](../reference/messaging/email.md#held-drafts) |
| `email_thread_grants` | Who Istota may mail on one thread without approval under `outside_threads`: `user_id`, `thread_key` (a thread room token, or `gmail:gmail:<threadId>`), the folded `address`, `source` (`own_send` \| `draft_release` \| `inbound_admit`), `task_id`, `granted_at`, `last_used_at` (the bot's last send to that address on that thread) and `revoked_at`. `UNIQUE(user_id, thread_key, address)`. Written only by a human act on the thread (`mail/thread_grants.py`) — see [threads you are part of](../reference/messaging/email.md#people-cleared-for-a-thread) |
| `email_own_sends` | A fresh send that cleared the one address the user named, written by the send seam once the mail has gone: `task_id`, `message_id`, `address`, `thread_key` (the Gmail thread it started; NULL on the bot box), `sent_at`. The deferred `own_send` grant is applied only to what a row here names |
| `mail_job_sends` | What a scheduled job sent from the Gmail account: `scheduled_job_id`, `account`, `gmail_thread_id`, `gmail_message_id`, `sent_at`. Read only by the correspondent posture's `email thread` filter, so a job sees its own replies on the trigger's thread and none of the user's other mail there. Holds no authorization; pruned with `task_usage` |
| `task_events` | Task-event-streaming log: `id, task_id, seq, kind, payload (JSON), created_at`, `UNIQUE(task_id, seq)`. One persisted, typed event stream per task feeding Talk / SSE / log / push consumers. `seq` is monotonic per task (writer-assigned, resumed across retries via `get_max_task_event_seq`); rows are deleted only by `cleanup_old_tasks` (retention) |

### Web chat (per-user rooms)

| Table | Purpose |
|---|---|
| `web_chat_rooms` | One handle row per (user, room): `id, user_id, token (channel id), name, archived, color, listed, push_notifications, created_at, updated_at`. One room = one `conversation_token`, each with its own `CHANNEL.md`; a shared room has one row per member, so `token` is unique per user, not globally |
| `web_chat_messages` | Bot-delivered (unsolicited) room messages — alerts / logs / notifications routed to the `web` surface via `WebTransport.deliver`: `id, user_id, token, role, title, text, created_at`. Distinct from task-backed turns; merged into room history by time |

### Rooms

The room model (defined in `schema.sql`) supersedes the de-facto tasks-as-history store with a surface-neutral room + message model. How the tables fit together for a room more than one person reads is in [rooms and multi-user chat](../development/internals/rooms.md).

| Table | Purpose |
|---|---|
| `rooms` | Canonical room registry keyed on `conversation_token`; `origin` (the surface it was created on: talk, web, email, sms or whatsapp), display name, `archived` flag, the standing per-room `model` / `effort` / `brain` / `provider` defaults applied by `record_inbound` (with the `model_namespace` the model belongs to), `group_id` for a [group](../reference/groups.md) link, `membership_source` (`room` for its own roster, `group` for the linked group's current members), `incognito` (set at creation, web rooms with one member only; `tasks.incognito` is what the memory writers read), and `answered_unknown` (an email thread a stranger's first mail started and that was answered without asking; never cleared, and a correspondent's turn there loads `USER.md` only on an explicit `correspondent_user_md = on`) |
| `room_bindings` | One row per (room, surface) exposing a room; maps canonical token to each surface's ref. A ref is unique per surface |
| `room_token_migration` | Permanent forwarding from an old token (a pre-migration token, a phone room's pre-mint hash) to its room. Survives room deletion as a tombstone |
| `messages` | Canonical transcript (role user\|assistant\|system, `task_id`, `origin_surface`, `external_ids` mirror ledger). Who wrote a row is `author_user_id` for an Istota user, `author_label` for a sanitized outside sender, and `author_participant_id` for the `room_participants` row. `about_room_token` tags a private reply with the shared room it is about |
| `messages_fts` | FTS5 index over `messages.body` and `title`, kept in step by triggers; backs message search |
| `room_members` | Per-user sidebar membership; web visibility resolves through this, not the single-owner `rooms.user_id` |
| `room_participants` | Everyone seen in a room, Istota user or not: `surface`, `surface_ref`, `user_id`, `kind` (`principal` \| `guest` \| `agent`), `display_name`, `joined_at`, `left_at`. A history: leaving stamps `left_at`, rejoining inserts a new row, and the partial unique index covers present rows only |
| `room_policy` | Created when a room is first shared or a guest writes in it: `host_user_id`, `speech_mode`, `disposition`, `guest_reply` (`off` \| `held` \| `direct`), `max_bot_turns_without_human`, the veto state and `announced_at` (never set for an email thread room) |
| `room_vetoes` | One row per person who switched the bot off in a room, with `agreed_at` for their own `!<bot> on`. Emptied when the room comes back on. For an email thread these rows, `room_policy`, the `email` binding and the participants (as address digests) outlive a deleted room, so the bot stays off on the thread |
| `room_notices` | Veto replies owed to a Talk conversation or WhatsApp group by a process that cannot post there itself, posted at most once by the scheduler's `room-notices` gate (which also posts the one-time announcement, tracked on `room_policy.announced_at`) |
| `room_epochs` | Who joined a room others already read, numbered per room. The `after_*` columns are unused. `epoch = 0` rows record a surface's first observed roster |
| `speech_gate_decisions` | The speech gate's audit log: rung, whether it spoke, model, latency, the disposition in force, the reply kind (`reply` or `ack`) when it spoke, the kind of ack the classifier read (`ack_type`), whether an ack was answered with a reaction (`reacted`) and with which emoji (`reaction`), and a pointer to the message, never its text. Pruned after `[speech_gate] decision_retention_days` |
| `room_dismissals` | Per-user "hide this room" tombstone, cleared by the user's own next inbound |
| `room_read_state` | Per-surface, per-user read cursors driving unread badges |
| `message_stars` | Per-user starred messages (Talk has no per-message star API, so this is web-only) |
| `message_deletions` | Hard-delete ledger with its own stream cursor, so a reconnecting client learns what vanished while it was away. Pruned at 30 days |

### Groups

| Table | Purpose |
|---|---|
| `groups` | A named set of Istota users with a store of its own; `group_id` is also a directory under `{mount}/Groups/`. `kind` is display-only. Archived rather than deleted |
| `group_members` | Membership history: removal sets `ended_at` and a re-join inserts a new row |
| `group_kv` | Key-value store shared by a group's members; `written_by` is provenance, never authorization |
| `group_events` | Group audit log: actor, event type, subject user and details |
| `group_room_requests` | One row per group-room creation request, so a retried request returns the room the first one made; the same request id with different parameters is a conflict |

See [groups](../reference/groups.md).

### Notifications

| Table | Purpose |
|---|---|
| `notifications` | The durable open set of what is waiting on a user — the inbox behind the app-bar bell. One row per thing needing attention: `source` (the registered producer), `dedup_key` (its stable identity), an optional `object_type` / `object_id` the resolver validates, `severity`, `actionable`, `title` / `body` / `params`, an in-app `link` checked against an allowlist on every read, `occurrences`, `seen_at`, and `state` (`open` \| `resolved` \| `dismissed` \| `stale`). `UNIQUE (user_id, source, dedup_key)` is what makes a producer idempotent |

Two things about this table are load-bearing and easy to undo by accident.

`last_delivered_at` records only a send that actually reached a destination. `send_notification` returns False when none is configured, and suppressing a re-delivery on the strength of a send that reached nobody is the exact failure the inbox exists to fix.

Ordering is `updated_at DESC`, not `created_at DESC` — hence `idx_notifications_user_state`. A reopen preserves `created_at` and refreshes `updated_at`; under `created_at` ordering an old row reopened today would deliver a push and bump the badge while sorting below fifty newer rows, so it would be unreachable in the panel. Never seen means never closed for an auto-resolving source.

`idx_notifications_object` leads with `user_id`, and so does `resolve_by_object`. Panel ids come from the per-user health module DB, where every user has a panel `12`, so a close path keyed on `(source, object_type, object_id)` alone would resolve every other user's row when one user confirms theirs.

See [notifications and the inbox](../development/internals/web.md#notifications).

### Web sign-in and devices

| Table | Purpose |
|---|---|
| `web_auth_identities` | Native web login identities: email, scrypt `password_hash`, `credential_epoch` (bumped to revoke sessions), `disabled`. Separate from inbound email routing addresses |
| `web_auth_retired_epochs` | Epochs of deleted email identities and removed users, so their sessions stay revoked |
| `web_auth_tokens` | One-use enrol, reset and login links, stored as digests |
| `web_auth_sign_ins` | Pending email sign-ins (ISSUE-574): a code and a client secret, both stored as digests |
| `web_auth_attempts` | Sign-in attempts by kind and key, for throttling |
| `web_auth_step_ups` | Step-up confirmations for sensitive actions, bound to the session and the action |
| `web_mobile_auth_requests` | Short-lived browser approvals for the iOS app's sign-in; raw codes and verifiers are never stored |
| `web_mobile_pairings` | QR sign-in codes a signed-in browser shows for the iOS app ([mobile pairing](../reference/protocols/mobile-pairing-v1.md)): a digest of each five-minute, single-use code, the minting user's sign-in method and credential epoch, and the handoff request a spend created |
| `secret_links` | One-purpose links that let a user enter a secret without a web session (`webui/secret_links.py`); token digests only, and `params` never holds a secret |
| `push_devices` | Native push registrations: platform token, auth binding, encryption keys, relay route and enrolment state |
| `push_state` | Per-user chat watermark: the last message pushed |
| `push_relay_revocations` | Relay routes still to be revoked after a device was removed or re-enrolled; names the capability file, never the capability |

### Credentials, wallet and egress

| Table | Purpose |
|---|---|
| `credential_bindings` | Which hosts and headers a stored credential may be sent to through the credential broker, whether it is revealable, and its source and kind |
| `credential_grants` / `credential_grant_rooms` | Where a user lets a credential be used: every room or listed rooms, which methods, whether scheduled tasks may use it |
| `credential_task_grants` | The grants a task was given, snapshotted with their policy revision |
| `secrets_history` | The previous encrypted value of a `secrets` row on each update, delete or restore. Pruned after `[security] credential_history_days` |
| `credential_audit` | Credential actions per user: name, action, actor, details. Pruned after `[security] credential_audit_days` |
| `recovery_code_state` | Per recovery-code set: format, total and which codes are spent |
| `recovery_fill_authorizations` | One explicit approval to fill one recovery code on one host |
| `wallet_cards` / `wallet_policies` | A user's payment cards (label, brand, last four, expiry; the card details themselves are `secrets` rows under service `wallet`) and their spending limits |
| `wallet_purchases` | Purchase requests: merchant, amount, state, approval and fill count. Expired by the cleanup pass |
| `egress_grants` | What an owner approved for a subject's network reach (`cron:<name>` or `assignment:<id>`): a host, a skill, or a public or open reach. A row means approved |
| `egress_refused` | What a subject tried and was refused, with a hit count, for the owner to review. Grants nothing |

See [wallet](../reference/wallet.md) and `.claude/rules/sandbox.md`.

### Relays and sharing

| Table | Purpose |
|---|---|
| `message_relays` | Relay questions between users: asker, recipient, destination surface, question, state, the answer and its return to the asker |
| `relay_blocks` | A recipient's block on one asker. Asking is open by default between users of one installation |
| `relay_reply_candidates` | A recipient's early reply quoting a relay question still being sent, held until ingest can match it |
| `whatsapp_skill_requests` | Durable WhatsApp skill requests and relays awaiting approval or delivery: kind, recipient, previews and their digests, state |
| `location_share_grants` | Consent for a location share into a room: precision, duration, audience, state. Metadata only; observations stay in the owner's `location.db` |
| `location_share_cards` | One map card per share result: the projected observation and its map image, never a raw ping |
| `shared_sources` | Things shared with Istota over open protocols: an ICS feed or an Open Cloud Mesh folder share. The bearer secret is never here |
| `shared_feed_cache` | The last good body of each ICS feed, filled by the `sharing-ics-poll` gate so a task never makes the daemon fetch |
| `istota_events` | Events Istota organizes for a user on its own calendar; the confirmed ones are served at the user's calendar feed |
| `received_invitations` | Invitations other people sent a user, from authenticated mail whose sender is the organizer |
| `calendar_feed_tokens` | The SHA-256 digest of each user's calendar feed token; one live token per user |

See `.claude/rules/relay.md` and `.claude/rules/sharing.md`.

### Scheduling

| Table | Purpose |
|---|---|
| `scheduled_jobs` | Cron job definitions (synced from CRON.md, plus the auto-seeded `_module.*` rows): schedule, timezone, prompt, command or skill, model, effort and brain overrides, the failure counters and `auto_disabled_at`, the job's network `reach` and `egress_request`, `send_mail` (`held` \| `policy`), the `precheck` command and `mail_posture` (empty derives it, or `correspondent` \| `owner`) |
| `briefing_configs` | Briefing schedule + delivery per user |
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

Group briefing runs are pruned at `[briefings] archive_retention_days` by the cleanup pass. See [briefings](../development/internals/briefings.md).

### Assignments

Goals Istota carries across days. Every timestamp in these tables is ISO-Z, like `task_usage`. See [assignments](../reference/assignments.md) and `.claude/rules/assignments.md`.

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
| `sleep_cycle_state` | Per-user nightly memory extraction state |
| `channel_sleep_cycle_state` | Per-channel memory extraction state |
| `memory_chunks` | Text chunks for hybrid search; carries `valid_from` / `valid_until` episode-window columns (ISSUE-109) so a chunk whose episode has closed self-suppresses from recall |
| `memory_chunks_fts` | FTS5 virtual table (trigger-synced from memory_chunks) |
| `memory_chunks_vec` | sqlite-vec embeddings for `memory_chunks`, created on demand by `ensure_vec_table()`; not in `schema.sql` |
| `knowledge_facts` | Temporal subject/predicate/object triples (freeform predicates, fuzzy dedup); `valid_from` / `valid_until` bound a fact's currency |
| `knowledge_facts_audit` | Append-only audit trail of KG fact add/invalidate/delete ops |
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

`task_usage` is deliberately **not** foreign-keyed to `tasks`. `cleanup_old_tasks` deletes tasks at `task_retention_days` (7) and a usage row must outlive that, at `usage_retention_days` (180), so `task_id` dangles afterwards. It is NULL outright for the daemon's own model calls, which have no task — the sleep cycle, shared briefing blocks, health OCR, code review — and `origin` names which. The denormalized identity columns (`user_id`, `source_type`, `brain_kind`, `model`) keep every row self-sufficient, so no aggregate ever joins `tasks`. `tasks.id` is `AUTOINCREMENT`, so a dangling `task_id` can never be reassigned.

Two traps in this table. Every date comparison against it uses the ISO-Z format `created_at` stores, **not** the `datetime('now')` idiom `cleanup_old_tasks` uses — `' '` (0x20) sorts below `'T'` (0x54), so mixing the two silently drops boundary-day rows instead of raising. And every token aggregate must filter on `has_totals`: a run killed before its result frame has meaningless zeroes in the token columns.

The `task_usage_models` foreign key is documentation only. Istota never sets `PRAGMA foreign_keys=ON`, so `prune_old_usage` deletes children explicitly and parents second, on one connection.

See [token usage and cost](../reference/usage.md) for what is recorded and how it is read back.

### Tracking

| Table | Purpose |
|---|---|
| `monarch_synced_transactions` | Unread. See below |
| `csv_imported_transactions` | Unread. See below |

Invoice timing tables (`invoice_schedule_state`, `invoice_overdue_notified`) live in the per-user money DB (`money/db.py`), not the framework `istota.db`.

Watch the names: `money/db.py` creates its *own* `monarch_synced_transactions`, `csv_imported_transactions`, and `kv_store` in the per-user money DB. **Those are the live ones.** The two framework tables above predate the money module and have had no writer since it arrived with its own copy; the framework code that read and wrote them is gone (ISSUE-427). The tables stay declared because two empty tables cost nothing and dropping them is a migration on deployments that may hold rows. Write nothing new against them.

### Feeds (per-user feeds.db)

| Table | Purpose |
|---|---|
| `feed_categories` | User-defined feed categories |
| `feeds` | Subscribed RSS/Atom/Tumblr/Are.na sources + per-feed poll state |
| `feed_entries` | Aggregated feed content + read/star state, plus `embed_url` (an inline video player) and `file_url` (an attachment such as a PDF) |
| `feed_entries_fts` | FTS5 index over entry title, author and text, kept in step by triggers |
| `entry_images` | Repeat-image index (`entry_id`, `image_key`, `seen_ts`) backing the reader's reblog-image suppression |
| `schema_meta` | Schema version, the global default poll interval, and `feeds_settings.image_dedupe_window_days` |

A poll **updates** an entry it has already seen rather than discarding it, so a provider fix or a richer render reaches entries already on file instead of applying only to new ones. User state (`status`, `starred`, `starred_at`) and `fetched_at` are never overwritten — `fetched_at` is the first sighting, which keeps "recently added" ordering and the image-dedupe look-back stable — and a field is only overwritten by a non-empty value, so a sparser re-fetch cannot blank a title. The "N new entries" count still means newly inserted; refreshes are counted separately.

### Location (per-user location.db)

Location tables live in a per-user `location.db`, not in the framework DB. The module package at `src/istota/location/` provides `resolve_for_user(user_id, config)`.

| Table | Purpose |
|---|---|
| `location_pings` | Raw GPS pings posted to `/webhooks/location` (Overland or the iOS app) or imported from Garmin, tagged by `source` |
| `places` | Named geofences |
| `visits` | Detected place visits |
| `location_state` | Per-user location tracking state |
| `dismissed_clusters` | Clusters the user chose not to save as places |
| `schema_meta` | Schema version |

The two Nominatim caches (`geocode_cache`, `reverse_geocode_cache`) remain in the framework `istota.db` for cross-user dedup. They have no user column. Rows older than `location_ping_retention_days` are deleted.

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

Only the `.db` is local; document and panel bytes stay in the workspace on the mount.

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

The money module keeps its ledgers' metadata, settings and bookkeeping state in a per-user `money.db` (`money/db.py`, `money/config_store.py`, `money/portfolio.py`). The ledgers themselves stay in the workspace.

| Tables | Purpose |
|---|---|
| `invoices`, `invoice_lines`, `invoice_payment_matches`, `invoice_schedule_state`, `invoice_overdue_notified` | Invoices, their lines (an entry is billed at most once), matched payments, and the scheduling and overdue-notice state |
| `invoicing_settings`, `invoicing_companies`, `invoicing_clients`, `invoicing_services` | Invoicing configuration |
| `work_entries` | Logged work, billed through `invoice_lines` |
| `monarch_settings`, `monarch_profiles`, `monarch_tag_filters`, `monarch_synced_transactions` | Monarch sync configuration (`monarch_tag_filters` holds include tags only) and the transactions already synced |
| `csv_imported_transactions`, `transaction_rules_v2` | CSV import dedup and categorization rules. The v1 `transaction_rules` table and the `monarch_account_map` and `monarch_category_map` tables exist only until the v2 rule migration has run, and are dropped then |
| `tax_settings`, `tax_schedules`, `tax_year_rates`, `tax_account_patterns` | Quarterly tax estimator inputs |
| `money_fx_rates` | Exchange rates from NBP and the ECB as published, with the table reference; never updated or deleted |
| `money_fx_coverage` | The range of days the exchange-rate sync has fetched, per source and currency |
| `portfolio_accounts`, `portfolio_positions`, `portfolio_snapshots`, `portfolio_classifications` | Portfolio holdings, snapshots and classifications |
| `kv_store`, `schema_meta` | Module key-value state and schema version |

See [money](../reference/modules/money.md).

### Module DB storage

The framework `istota.db` and all five per-user module DBs (feeds, health, location, money, briefings) run **WAL on local disk**, at `Config.module_db_path(user_id, module)` — by default `{db_path.parent}/modules/{user}/{module}.db`. Only the `.db` files are local; user-facing workspace files (health uploads, money ledgers, feeds exports) stay on the Nextcloud mount. Module DBs were moved off the mount because WAL's mmap'd `-shm` file SIGBUSes on the rclone FUSE mount, which had forced them onto `journal_mode=DELETE` and left them with no reader/writer concurrency. `python -m istota.maintenance.db_relocate` is the one-time idempotent migrator; `db_backup` snapshots the now-local DBs back to dated directories on the mount for off-host durability, and `db_restore` copies them back. Each snapshot is gzip-compressed (`framework/istota.db.gz`, `<user>/<module>.db.gz`, a quarantined one `<name>.db.gz.suspect`), and where a master key is set it is then encrypted with age (`<name>.db.gz.age`) under a passphrase derived from that key; [Encryption](../reference/encryption.md) gives the derivation. Snapshots written before compression are plain `.db` files, and `db_restore` and the importers read all three forms, the encrypted one only with the master key. `gunzip -k` turns a `.gz` one back into a database by hand, and [Opening an encrypted backup by hand](../reference/backups.md#encryption) does the same for a `.gz.age` one. A restore decompresses beside the live file and renames it into place, so it needs free space for a second copy of each database. A release from before compression sees only the plain files: after a rollback to one, or in a Mac app pinned to one, its restore takes the newest snapshot taken before the upgrade, or finds none once retention has removed them. A release from before encryption is in the same position with the `.gz.age` files.

## Key operations

### Task lifecycle

```python
create_task(conn, prompt, user_id, source_type="cli", ...)  # -> task_id
claim_task(conn, worker_id, user_id=None, queue=None)        # -> Task | None
update_task_status(conn, task_id, status, result=None, ...)  # completed/failed
set_task_pending_retry(conn, task_id, error, retry_delay_minutes)  # exponential backoff
set_task_confirmation(conn, task_id, confirmation_prompt)     # -> pending_confirmation
cancel_task(conn, task_id)                                    # sets status 'cancelled'
is_task_cancelled(conn, task_id)                              # reads cancel_requested
```

### Conversation history

```python
get_conversation_history(conn, token, exclude_task_id=None, limit=10)
# Returns: list[ConversationMessage(id, prompt, result, created_at, actions_taken, source_type, user_id, ...)]
```

A running task is stopped by setting `tasks.cancel_requested = 1` (`!stop`, the web cancel endpoint), which the worker polls through `is_task_cancelled`.

### Cleanup

```python
expire_stale_confirmations(conn, timeout_minutes)  # -> list of expired tasks
fail_ancient_pending_tasks(conn, fail_hours)        # -> list of failed tasks
cleanup_old_tasks(conn, retention_days)             # -> count deleted
prune_old_usage(conn, retention_days)               # -> count deleted (children first)
```

## Single source of truth for `Task` columns

Every `Task`-returning helper (`claim_task`, `get_task`, `get_pending_confirmation*`, `get_reply_parent_task`, `get_stale_pending_tasks`, `get_completed_*_since`) routes its `SELECT` / `RETURNING` clause through a single `_TASK_COLUMNS` constant. Adding a column means editing one place; missing columns now raise `IndexError` rather than silently returning `None`.

## WAL mode

SQLite WAL mode allows concurrent reads from multiple threads (talk poller, workers, CLI) while the scheduler thread writes. Each worker creates fresh DB connections per call. `init_db` sets `journal_mode=WAL` once, since the mode is stored in the file header; `get_db` opens each connection with a 30-second lock wait (the dispatch loop's read-only scans pass a shorter `busy_timeout_ms`), `synchronous=NORMAL`, and foreign keys off.

## Schema initialization

The CLI command `istota init` creates the database and calls `db.init_db`; an update runs it again. It refuses a database stamped by a newer release (`SchemaTooNew`, read from `PRAGMA user_version`) before writing anything, runs the `_migrate_*` steps in `_run_migrations` so new columns exist before `schema.sql` creates indexes on them, applies `schema.sql` (every statement is `IF NOT EXISTS`), and stamps `user_version` with `SCHEMA_VERSION`. `memory_chunks_vec` is the one framework table not in `schema.sql`: `memory/search.py` creates it (`ensure_vec_table`) when sqlite-vec is available. `knowledge_facts`, its audit table and `web_user_tokens` are in `schema.sql` and are also created by their own modules on first use.
