-- Istota task queue and configuration schema

-- Core task queue
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    status TEXT DEFAULT 'pending',  -- pending, locked, running, completed, failed, pending_confirmation, cancelled
    priority INTEGER DEFAULT 5,

    -- Source context
    source_type TEXT NOT NULL,      -- 'talk', 'cli', 'scheduled', 'subtask', 'briefing', 'email'
    conversation_token TEXT,
    user_id TEXT NOT NULL,
    parent_task_id INTEGER,
    is_group_chat INTEGER DEFAULT 0,

    -- Task content
    prompt TEXT NOT NULL DEFAULT '',
    command TEXT,                    -- Shell command (mutually exclusive with prompt)
    attachments TEXT,               -- JSON array of file paths

    -- Execution tracking
    locked_at TEXT,
    locked_by TEXT,
    started_at TEXT,
    completed_at TEXT,
    credential_grants_initialized INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 3,

    -- Results
    result TEXT,
    actions_taken TEXT,             -- JSON array of tool use descriptions from execution
    execution_trace TEXT,           -- JSON array of interleaved tool/text events from execution
    error TEXT,

    -- Confirmation flow
    whatsapp_confirmation_request_id TEXT,
    confirmation_prompt TEXT,
    confirmed_at TEXT,
    -- Claims since the last confirmation (ISSUE-1188). The first is the
    -- confirmed re-run, which keeps the parked attempt's deferred files; any
    -- later one is a re-attempt and purges them.
    confirmed_claims INTEGER NOT NULL DEFAULT 0,

    -- Scheduling
    scheduled_for TEXT,

    -- Delivery
    output_target TEXT,             -- 'talk', 'email', or NULL (default: inferred from source_type)

    -- Talk message tracking (for reply context)
    talk_message_id INTEGER,        -- Talk API ID of the user's incoming message
    talk_response_id INTEGER,       -- Talk API ID of bot's response message
    reply_to_talk_id INTEGER,       -- Talk API ID of the message being replied to
    reply_to_content TEXT,          -- Snapshot of the replied-to message (capped at 1000 chars)

    -- Canonical `messages.id` of the message being replied to — a DIFFERENT
    -- namespace from reply_to_talk_id above, and deliberately not folded into
    -- it: in a Talk-bound room both are small integers, so a canonical id
    -- stored there would resolve to whichever Talk turn happens to share the
    -- number, with no signal at any layer that it went wrong.
    reply_to_message_id INTEGER,

    -- Execution control
    cancel_requested INTEGER DEFAULT 0,  -- Flag to signal task cancellation
    worker_pid INTEGER,                  -- PID of worker process
    last_heartbeat TEXT,                 -- Liveness ping from the running worker (ISSUE-112)

    -- This exchange is deliberately not part of the room `conversation_token`
    -- names (ISSUE-255). Set at ingest for a thread reply the user sent from
    -- their own address: the reply continues that conversation's context, so it
    -- keeps the room as its token, but nothing about it is written back into the
    -- room (ISSUE-254). Without the column each consumer keyed on the token —
    -- the history fallback, the channel memory namespace, the channel sleep
    -- cycle, and the two failure paths — had no way to tell the two apart.
    -- Distinct from the untrusted-sender gate's hold, which withholds a turn
    -- that *does* belong in the room until the user approves it.
    withheld_from_room INTEGER DEFAULT 0,

    -- Multiplayer D2: the `room_participants.id` of the guest whose turn this
    -- task answers. Set means emissary mode — the task runs as the room's host,
    -- at room-safe reach, with no outbound action beyond the reply — and it is
    -- extracted into nobody's memory.
    guest_participant_id INTEGER,
    -- Multiplayer D3: who read the room when the turn was written, `private`,
    -- `principals` or `mixed`. NULL for a task that is not a room turn.
    audience TEXT,
    -- A linked turn (ISSUE-608): the canonical token of the shared room this
    -- private-room turn replies about, copied off the tagged message it
    -- quotes. NULL for every unlinked turn; nothing carries it forward.
    about_room_token TEXT,
    -- 1 when the scheduler parked this task on a question it asked its
    -- principal privately (ISSUE-608): in their own private room, or through
    -- the bell when they have none. Such a park neither holds the shared
    -- room's channel gate nor is cancelled by the next message there.
    private_park INTEGER NOT NULL DEFAULT 0,
    -- 1 for an email thread room's mail from someone other than the host,
    -- with the host on neither To nor Cc. A `NO_ACTION:` answer then becomes
    -- a pass-on note in the host's private room instead of a reply.
    host_absent INTEGER NOT NULL DEFAULT 0,
    -- 1 for a turn the speech gate let through on the classifier or
    -- follow-up rung of a `friendly` room (#675): the agent may answer
    -- `NO_ACTION:`, and then nothing is stored or posted.
    declinable INTEGER NOT NULL DEFAULT 0,
    -- What a keeper of an account nobody reads said to answer, as JSON `by`,
    -- `task` (theirs) and `words`: this task is a copy of the mail's own turn
    -- that passes it on (`mail/note_answers.py`). NULL for every other task.
    keeper_answer TEXT,

    -- Silent mode (for scheduled jobs with silent_unless_action)
    heartbeat_silent INTEGER DEFAULT 0,  -- Whether to suppress output on no-action

    -- Log channel suppression (per-task opt-out)
    skip_log_channel INTEGER DEFAULT 0,  -- Whether to suppress log channel output

    -- Scheduled job tracking
    scheduled_job_id INTEGER,       -- Links task back to originating scheduled job

    -- Briefing identity for deferred-prompt briefing tasks (ISSUE-143). When
    -- set, the executor builds the full briefing prompt (slow network I/O) at
    -- worker-pickup time instead of on the scheduler dispatch thread.
    briefing_name TEXT,

    -- Worker queue (foreground = interactive, background = scheduled/briefing/subtask,
    -- assignment = wakes, module = the `_module.*` jobs)
    queue TEXT NOT NULL DEFAULT 'foreground',

    -- Skill selection tracking (JSON array of skill names)
    selected_skills TEXT,

    -- Per-task model override (e.g. "claude-sonnet-4-6"); empty = use config default
    model TEXT,
    -- Per-task effort override (low/medium/high/xhigh/max); empty = use config default
    effort TEXT,
    -- The model the brain actually ran (resolved canonical ID), recorded post-run.
    -- Distinct from `model`: stays NULL for default-model tasks so retries
    -- re-resolve the current default; surfaces (web-chat meta) read this.
    model_used TEXT,
    -- Per-task brain override (a kind: claude_code / native);
    -- NULL = no override, resolve from config. Frozen at task creation from
    -- `rooms.brain`, or from `scheduled_jobs.brain` for a scheduled job, so a
    -- room or a CRON.md edit mid-flight does not change a running task,
    -- and copied by retries and subtasks. Outranks
    -- `[brain.source_type_overrides]`; see `brain.resolve_brain_kind`.
    brain TEXT,
    -- The provider `model` is an id of (model-catalogue D22), frozen at task
    -- creation from `rooms.provider` or `scheduled_jobs.provider` like `brain`
    -- and copied by retries and subtasks. NULL = the brain's default provider
    -- (`anthropic` for the CLI brains, `[brain.native] provider` for native).
    -- Native routes on this column, never on the first segment of `model`.
    provider TEXT,
    -- The model namespace `model` was resolved in, frozen from
    -- `rooms.model_namespace` (or, for an inline `!model`, from the brain the
    -- room actually admits) at task creation. Read by
    -- `executor._pin_origin_namespace` in preference to inferring one from
    -- `brain` or from the lane. NULL = not recorded, and the inference still
    -- answers it — which is what keeps an upgrade from changing any existing
    -- row's outcome (ISSUE-420).
    model_namespace TEXT,
    -- Tool calls in the current attempt, and whether the first was a relay
    -- ask or a secret-link verb. Written for every tool call whatever the
    -- display settings, and reset when an attempt starts; the clean-turn
    -- approval rule and the secret-link caution read them.
    attempt_tool_calls INTEGER NOT NULL DEFAULT 0,
    attempt_first_tool_relay INTEGER NOT NULL DEFAULT 0,
    attempt_first_tool_link INTEGER NOT NULL DEFAULT 0,

    -- Real Talk room for this task's notifications. Distinct from
    -- conversation_token, which doubles as an email-thread grouping key for
    -- email-source tasks. NULL falls back to conversation_token at delivery time.
    talk_delivery_token TEXT,

    -- Skill-task dispatch (Phase 1.3 of unified credential resolution).
    -- When skill is non-NULL the scheduler runs `python -m istota.skills.<skill>`
    -- with skill_args (JSON list[str]) and credentials pre-resolved on the
    -- trusted side. Mutually exclusive with prompt and command.
    skill TEXT,
    skill_args TEXT,

    -- The assignment this task is a wake of (`assignments.id`), set only on a
    -- `source_type = 'assignment'` task. NULL on every other task.
    assignment_id INTEGER,

    -- A scheduled occurrence's posture, written once by the daemon before the
    -- model runs (`rooms.egress.record_posture`): 'public' or 'private', NULL until
    -- decided. A job row can change or go while the task runs; this cannot.
    egress_posture TEXT,
    -- What `[security] scheduled_job_max_unapproved` gave this occurrence with no
    -- approval: 'public' or 'full', NULL for nothing past limited
    -- (`rooms.egress.record_unapproved`). The occurrence's, so a config change moves
    -- nothing already queued.
    egress_unapproved TEXT,
    -- The digest of CRON.md as this task left it (`cron_loader.content_digest`), set
    -- only for a web task in its owner's private room that changed the file. NULL on
    -- every other task. Joined to `egress_refused.file_digest` for the chat card.
    cron_md_digest TEXT,
    -- 1 for a task in an incognito room (ISSUE-892), frozen at creation by
    -- db.create_task from the room or the parent task.
    incognito INTEGER NOT NULL DEFAULT 0,
    -- A scheduled job's phase: '' for its prompt, 'precheck' for the run of its
    -- CRON.md `precheck` that decides whether the prompt runs.
    job_phase TEXT NOT NULL DEFAULT '',
    -- On a prompt task a precheck queued: the precheck's stdout, capped; the
    -- `trigger` object `email watch` printed, verbatim; and the cursor to commit
    -- once this task succeeds. Written by the scheduler, never by a task.
    precheck_output TEXT,
    trigger_key TEXT,
    trigger_cursor TEXT,
    -- 1 once the user deleted this turn's question or answer from the web
    -- transcript, which otherwise draws a missing half from this row.
    question_deleted INTEGER NOT NULL DEFAULT 0,
    answer_deleted INTEGER NOT NULL DEFAULT 0,
    -- The Talk message id of the notice posted when this task failed.
    failure_notice_talk_id INTEGER,

    FOREIGN KEY (parent_task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_scheduled ON tasks(scheduled_for) WHERE scheduled_for IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tasks_user ON tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_tasks_queue ON tasks(queue, status);
-- Dispatch's per-tick long-task scan (count_long_running_tasks_by_user): two
-- equalities then a started_at range. idx_tasks_queue above covers only the
-- equality prefix, and this scan runs every ~0.5s. user_id is carried to make
-- the index *covering*, so the scan never touches the table; it does not order
-- the GROUP BY, which still builds a temp b-tree — started_at is a range
-- constraint, so index order is not user_id order. That b-tree spans one row
-- per long task, which is single digits.
CREATE INDEX IF NOT EXISTS idx_tasks_queue_started ON tasks(queue, status, started_at, user_id);
CREATE INDEX IF NOT EXISTS idx_tasks_created_at ON tasks(created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_user_created ON tasks(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_assignment ON tasks(assignment_id);
CREATE INDEX IF NOT EXISTS idx_tasks_cron_md_digest ON tasks(user_id, cron_md_digest)
    WHERE cron_md_digest IS NOT NULL;

-- User resource permissions
CREATE TABLE IF NOT EXISTS user_resources (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    resource_type TEXT NOT NULL,    -- 'calendar', 'folder', 'email_folder', 'todo_file'
    resource_path TEXT NOT NULL,
    display_name TEXT,
    permissions TEXT DEFAULT 'read', -- 'read', 'write'
    extras TEXT,                     -- JSON dict of resource-type-specific config (e.g. overland ingest_token, money config_path)
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, resource_type, resource_path)
);

CREATE INDEX IF NOT EXISTS idx_user_resources_user ON user_resources(user_id);

-- Briefing configurations
CREATE TABLE IF NOT EXISTS briefing_configs (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,             -- 'morning', 'evening', etc.
    title TEXT NOT NULL DEFAULT '', -- display title; '' = derive from name
    cron_expression TEXT NOT NULL,  -- '0 7 * * 1-5' for 7am weekdays
    conversation_token TEXT NOT NULL,
    components TEXT NOT NULL,       -- JSON: legacy component bag, retained only as a one-time components→blocks migration carrier
    output TEXT NOT NULL DEFAULT 'talk',  -- delivery descriptor (talk/email/both/all/ntfy/surface:chan/comma lists)
    enabled INTEGER DEFAULT 1,      -- the owner's choice
    admin_hold_at TEXT,             -- ISO-8601 UTC; set = held by an administrator, does not run
    admin_hold_by TEXT,             -- the administrator's user id
    last_run_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, name)
);

-- Task logs for observability
CREATE TABLE IF NOT EXISTS task_logs (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    timestamp TEXT DEFAULT (datetime('now')),
    level TEXT NOT NULL,            -- 'debug', 'info', 'warn', 'error'
    message TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_task_logs_task ON task_logs(task_id);

-- Task event stream — real-time, persisted observability for every output
-- surface (web SSE, Talk, push, log channel, admin). seq is monotonic per
-- task_id and assigned by the EventWriter. The ON DELETE CASCADE clause is
-- documentation only: SQLite enforces FKs only with PRAGMA foreign_keys=ON,
-- which istota never sets, so task_events is hand-deleted in cleanup_old_tasks
-- and on retry (see db.delete_task_events).
CREATE TABLE IF NOT EXISTS task_events (
    id          INTEGER PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',  -- JSON
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (task_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_seq ON task_events (task_id, seq);

-- Processed emails (to avoid duplicate processing)
CREATE TABLE IF NOT EXISTS signup_tags (
    tag TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    reserved_at TEXT NOT NULL DEFAULT (datetime('now')),
    opened_at TEXT DEFAULT (datetime('now')),
    task_minted_at TEXT,
    closed_at TEXT,
    UNIQUE(user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_signup_tags_user ON signup_tags(user_id, slug);

CREATE TABLE IF NOT EXISTS signup_emails (
    id INTEGER PRIMARY KEY,
    tag TEXT NOT NULL REFERENCES signup_tags(tag),
    user_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_signup_emails_tag ON signup_emails(tag, id);

-- Addresses Istota made at its own domain (`[email] catchall_domain`), each for
-- one user and one service. `mail/aliases.py` is the writer. Kept in step with
-- `db._migrate_email_aliases`.
CREATE TABLE IF NOT EXISTS email_aliases (
    id INTEGER PRIMARY KEY,
    alias TEXT NOT NULL,  -- the full address, lowercased
    user_id TEXT NOT NULL,
    service TEXT NOT NULL,  -- slug, what this was made for
    purpose TEXT NOT NULL DEFAULT 'notify',  -- notify | signup | discard | feed
    status TEXT NOT NULL DEFAULT 'live',  -- reserved | live | revoked; reserved: signup only
    label TEXT,  -- the user's own words
    created_at TEXT DEFAULT (datetime('now')),
    revoked_at TEXT,
    -- The signup window; NULL for every other purpose.
    window_opened_at TEXT,
    signup_task_id INTEGER,  -- the one task a signup alias may start
    last_received_at TEXT,
    received_count INTEGER NOT NULL DEFAULT 0,
    -- The source in the user's feeds.db that reads this mail (`feed_sources.label_id`);
    -- NULL for every purpose but feed. Several addresses may share one.
    feed_ref TEXT,
    -- Across all users: the address alone says whose mail it is.
    UNIQUE (alias),
    FOREIGN KEY (signup_task_id) REFERENCES tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_email_aliases_user ON email_aliases(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_email_aliases_signup ON email_aliases(user_id, service)
    WHERE purpose = 'signup' AND status != 'revoked';
CREATE INDEX IF NOT EXISTS idx_email_aliases_feed_ref ON email_aliases(user_id, feed_ref);

-- Mail filed under an alias. Untrusted content, never a request.
CREATE TABLE IF NOT EXISTS alias_messages (
    id INTEGER PRIMARY KEY,
    alias_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,  -- the alias's owner, for scoping and for account removal
    sender_email TEXT NOT NULL,
    sender_domain TEXT NOT NULL,  -- lowercased; who has used the address
    subject TEXT,
    body TEXT,  -- blanked by retention, row kept
    body_blanked_at TEXT,
    message_id TEXT,
    "references" TEXT,  -- with message_id, what a reply threads on
    reply_to TEXT,
    sign_in INTEGER NOT NULL DEFAULT 0,  -- Istota's own sign-in mail, which no reader but the operator's shows
    received_at TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (alias_id) REFERENCES email_aliases(id)  -- decorative: foreign keys are never enabled
);
CREATE INDEX IF NOT EXISTS idx_alias_messages_alias ON alias_messages(alias_id, received_at);

-- Mail sent from the bot's mailbox under another address than bot_email. The
-- send seam (`mail/send.py`) writes a row before the mail goes. An answer to one
-- sent as an alias reaches no thread, room or grant by its Message-ID.
CREATE TABLE IF NOT EXISTS sent_as (
    message_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    from_addr TEXT NOT NULL,  -- lowercased: the user's own address, or an alias
    sent_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_sent_as_user ON sent_as(user_id, from_addr);

-- Processed emails (to avoid duplicate processing)
CREATE TABLE IF NOT EXISTS processed_emails (
    id INTEGER PRIMARY KEY,
    -- An IMAP UID is unique only within a folder's UIDVALIDITY. Keyed on the
    -- bare UID, a recreated or migrated mailbox restarts numbering at 1 and
    -- every new message collides with an old row — read as "already
    -- processed", so the mail is dropped, and an IntegrityError on insert
    -- (ISSUE-250). 0 is the "server did not report it" namespace.
    uidvalidity INTEGER NOT NULL DEFAULT 0,
    email_id TEXT NOT NULL,
    sender_email TEXT NOT NULL,
    subject TEXT,
    thread_id TEXT,  -- for conversation context grouping
    message_id TEXT,  -- RFC 5322 Message-ID for reply threading
    "references" TEXT,  -- RFC 5322 References header for thread chain
    -- Who the mail was for when it came in, which reads keep to after the room,
    -- address or account it was found by is gone (`mail/ownership.py`).
    -- `/removed` once the account is removed.
    user_id TEXT,
    task_id INTEGER,
    -- plus_address (a user's own address, either spelling), signup, sender_match, thread_match, thread_room, discarded, quiet, auto_reply, read_error, throttled,
    -- passed_on (left for a person), spam, bulk, not_answered (the classifier's `file`).
    -- No user's mailbox mail (`mail.ownership.PRIVATE_ROUTES`): alias (filed, queued for feeds or counted), alias_unknown, alias_revoked, alias_orphaned (its user is gone),
    -- alias_off (catch-all mode is), alias_throttled, alias_feed_unavailable (the feeds it is for are gone or off), reserved (an address the mail server keeps), own_domain (a sender at the bot's domain),
    -- probe (Istota's own test of the mailbox, mail/probe.py).
    routing_method TEXT,
    processed_at TEXT DEFAULT (datetime('now')),
    recipients TEXT,  -- the message's To + Cc, JSON; an email thread room's replies are addressed from it
    host_asked INTEGER NOT NULL DEFAULT 0,  -- the host's authenticated, addressed question on a thread room (ISSUE-607)
    in_reply_to TEXT,  -- RFC 5322 In-Reply-To, so approving a held reply finds its thread
    -- The mail's card metadata, JSON (`inbound.received_mail_meta`), copied onto
    -- the room row when a held mail is approved: `recipients` merges To and Cc.
    mail_meta TEXT,
    -- A held mail's attachments are still in the mailbox: fetched when the
    -- approved task first runs (`transport/email/held_attachments.py`).
    attachments_held INTEGER NOT NULL DEFAULT 0,
    -- First contact at the plus-address run without asking because the user
    -- answers unknown senders (`mail/correspondence.py`): the audit trail.
    answered_unknown INTEGER NOT NULL DEFAULT 0,
    -- In catch-all mode, the address that said whom the mail is for, and where
    -- it was: a header's name, or `to_cc` (`mail/ownership.py`). NULL otherwise.
    recipient TEXT,
    recipient_source TEXT,
    -- An account that answers strangers (`mail/stranger_limits.py`): the limit a
    -- run counts toward, `first` (a stranger's first mail) or `thread` (later mail
    -- on a thread one opened), NULL for every other run.
    stranger_run TEXT,
    no_run_reason TEXT,  -- why such a mail started no run, a slug (`mail/filed_mail.py` words it)
    classifier_answer TEXT,  -- answer | person | file | failed; NULL = the classifier was not asked
    -- Who asked for a filed mail to be answered. Without a task the next poll
    -- reads the mail again; with one it is who let the run start.
    released_by TEXT,
    UNIQUE (uidvalidity, email_id),
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_processed_emails_email_id ON processed_emails(email_id);
CREATE INDEX IF NOT EXISTS idx_processed_emails_thread_id ON processed_emails(thread_id);
-- The conversation-history readers look the envelope sender up per task
-- (ISSUE-226); without this the lookup is a table scan per history row.
CREATE INDEX IF NOT EXISTS idx_processed_emails_task_id ON processed_emails(task_id);
-- The retention prune (ISSUE-231) selects by age on every cleanup tick, on a
-- table that has been growing one row per polled message since the deployment
-- was stood up. Without this the steady-state no-op prune is a full scan a
-- minute, under a write transaction on the DB the dispatch loop shares.
CREATE INDEX IF NOT EXISTS idx_processed_emails_processed_at ON processed_emails(processed_at);
-- The thread-room rung looks a message's ids up here (`threads._token_by_stored_mail`),
-- for every polled mail and, since ISSUE-1143, every message a mailbox read scopes.
CREATE INDEX IF NOT EXISTS idx_processed_emails_message_id ON processed_emails(message_id);

-- Inbound email poll cursor, one row per polled folder (ISSUE-250). The poll
-- used to fetch the newest 50 messages in the folder and dedupe afterwards,
-- so anything that dropped below the top 50 between two ticks was never
-- fetched again — silent, permanent mail loss at ~50 messages per interval.
-- The cursor makes the batch a boundary instead of a window: each tick takes
-- the oldest `email_poll_batch_size` UIDs above `last_uid` and leaves the rest
-- for the next one, so a backlog drains rather than truncating.
CREATE TABLE IF NOT EXISTS email_poll_state (
    folder TEXT PRIMARY KEY,
    -- The namespace `last_uid` counts in. A change means the mailbox was
    -- recreated and UIDs restarted, so the cursor is meaningless and resets.
    uidvalidity INTEGER NOT NULL DEFAULT 0,
    last_uid INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Briefing state (tracks last_run_at for config-based briefings)
CREATE TABLE IF NOT EXISTS briefing_state (
    user_id TEXT NOT NULL,
    briefing_name TEXT NOT NULL,
    last_run_at TEXT,
    PRIMARY KEY (user_id, briefing_name)
);

-- Talk polling state (tracks last message ID per conversation for polling)
CREATE TABLE IF NOT EXISTS talk_poll_state (
    conversation_token TEXT PRIMARY KEY,
    last_known_message_id INTEGER NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- TASKS.md file tasks (tracks tasks from user's TASKS.md files)
CREATE TABLE IF NOT EXISTS istota_file_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    original_line TEXT NOT NULL,
    normalized_content TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    task_id INTEGER,
    result_summary TEXT,
    error_message TEXT,
    credential_grants_initialized INTEGER NOT NULL DEFAULT 0,
    attempt_count INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 3,
    file_path TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now')),
    started_at TEXT,
    completed_at TEXT,
    UNIQUE(user_id, content_hash),
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_istota_file_tasks_user ON istota_file_tasks(user_id);
CREATE INDEX IF NOT EXISTS idx_istota_file_tasks_status ON istota_file_tasks(status);

-- Scheduled recurring jobs (managed at runtime via sqlite3)
CREATE TABLE IF NOT EXISTS scheduled_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cron_expression TEXT NOT NULL,
    -- CRON.md's `timezone`: the zone cron_expression is read in. NULL follows
    -- the owner's live timezone (`cron_loader.stored_timezone`).
    timezone TEXT,
    prompt TEXT NOT NULL DEFAULT '',
    command TEXT,                    -- Shell command (mutually exclusive with prompt)
    conversation_token TEXT,
    output_target TEXT,             -- 'talk', 'email', or NULL
    enabled INTEGER DEFAULT 1,
    last_run_at TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    silent_unless_action INTEGER DEFAULT 0,  -- Suppress output unless ACTION: prefix
    consecutive_failures INTEGER DEFAULT 0,
    last_error TEXT,
    last_success_at TEXT,
    -- When the scheduler suspended this job after N consecutive failures;
    -- NULL = not suspended. The daemon's column: CRON.md cannot express it
    -- and the sync never writes it. `enabled` is the user's intent alone.
    auto_disabled_at TEXT,
    -- When the user last switched this job off with `!cron disable`; NULL =
    -- they have not. `enabled` says a job is off and this says who said so,
    -- which `enabled` alone cannot: the CRON.md sync writes that column from
    -- the file and the daemon used to write it too. Only meaningful while
    -- `enabled = 0`; `enable_scheduled_job` clears it.
    disabled_at TEXT,
    -- Why the job's CRON.md entry does not load; NULL = it does. The row and its
    -- approvals are kept and the job does not run until the entry is corrected.
    file_error TEXT,
    once INTEGER DEFAULT 0,                 -- One-time job: auto-removed after successful execution
    skip_log_channel INTEGER DEFAULT 0,     -- Suppress log channel output for tasks from this job
    model TEXT,                             -- Per-job model override; empty = use config default
    effort TEXT,                            -- Per-job effort override; empty = use config default
    brain TEXT,                             -- Per-job brain kind override; empty = resolve from config
    provider TEXT,                          -- Per-job provider (native, admin-only); empty = the brain's default
    -- Skill-task dispatch (Phase 1.3). Mutually exclusive with command.
    skill TEXT,
    skill_args TEXT,
    -- Publish this job's result text into shared_kv on success (admin-shared-
    -- briefing-blocks spec). "<ns>/<key>" or bare "<key>" (→ briefing_shared_blocks).
    -- Gated on is_shared_kv_writer at write time.
    publish_shared_kv TEXT,
    publish_shared_kv_trusted INTEGER NOT NULL DEFAULT 0,
    -- CRON.md's `reach`: 'limited', 'public' or 'full', or 'private' where the file
    -- states none. A request, never a grant; what is approved is in egress_grants.
    reach TEXT NOT NULL DEFAULT 'private',
    -- CRON.md's `egress`, a JSON list of hosts and `skill:` entries, NULL when none.
    -- A request, never a grant (`cron_loader._sync_job_approvals`).
    egress_request TEXT,
    -- CRON.md's `send_mail`: 'held' or 'policy'. 'policy' asks for `mail:<digest>`,
    -- which lets a limited job's mail follow the owner's Sending mail setting.
    send_mail TEXT NOT NULL DEFAULT 'held',
    -- CRON.md's `precheck`: a command run as its own task before the prompt; exit
    -- 0 runs the prompt, exit 1 skips it. '' for none.
    precheck TEXT NOT NULL DEFAULT '',
    -- CRON.md's `mail_posture`: '' derives it, 'correspondent' or 'owner' chooses
    -- whether a job answering a connected account's mail runs restricted.
    mail_posture TEXT NOT NULL DEFAULT '',
    UNIQUE(user_id, name)
);

CREATE INDEX IF NOT EXISTS idx_scheduled_jobs_user ON scheduled_jobs(user_id);

-- What an owner approved for a task's network reach. A row means approved.
-- Created by db._migrate_egress_seed_open, which spells the same columns, so an
-- existing job is brought in as `open` once.
CREATE TABLE IF NOT EXISTS egress_grants (
    user_id TEXT NOT NULL,
    subject TEXT NOT NULL,            -- 'cron:<name>', 'assignment:<id>', 'chat'
    entry TEXT NOT NULL,              -- host, 'skill:<name>', 'public:<digest>', 'open:<digest>',
                                      -- 'credential:<name>' (assignment), 'credential:<digest>:<name>' (job)
    decided_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_via TEXT NOT NULL,        -- 'web' | 'cli' | 'migration' | 'link' | 'admin'
    PRIMARY KEY (user_id, subject, entry)
);

-- A user's request that their own chats may reach one public host, and what an
-- admin decided. The grant itself is `egress_grants`, subject 'chat'.
CREATE TABLE IF NOT EXISTS network_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    host TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    -- 'admin' where nobody asked. Rebuilt by db._migrate_network_requests_admin.
    created_via TEXT NOT NULL CHECK (created_via IN ('chat', 'web', 'admin')),
    task_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'withdrawn', 'revoked')),
    note TEXT NOT NULL DEFAULT '',    -- the admin's, for the user
    decided_by TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_network_requests_pending
    ON network_requests(user_id, host) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_network_requests_status ON network_requests(status, created_at);

-- The sites an admin allowed for everyone, or blocked for everyone or for one user
-- (`rooms/site_rules.py`). One user's allow is not here: it is `egress_grants`,
-- subject 'chat'. A block covers what is below the name and wins over everything.
CREATE TABLE IF NOT EXISTS site_rules (
    host TEXT NOT NULL,               -- a name without a port, or for a block an IP address
    user_id TEXT NOT NULL DEFAULT '', -- '' for everyone
    rule TEXT NOT NULL CHECK (rule IN ('allow', 'block')),
    note TEXT NOT NULL DEFAULT '',    -- the admin's, for other admins
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL,             -- ISO-Z
    PRIMARY KEY (host, user_id, rule),
    CHECK (rule = 'block' OR user_id = '')
);

-- What a subject tried and could not do: things the owner may want to add.
-- Grants nothing. Holds names a hostile page chose, so only its owner reads it.
CREATE TABLE IF NOT EXISTS egress_refused (
    user_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    entry TEXT NOT NULL,              -- host, 'skill:<name>', 'public', 'open', 'credential:<name>'
    hits INTEGER NOT NULL DEFAULT 1,
    last_seen TEXT NOT NULL DEFAULT (datetime('now')),
    dismissed INTEGER NOT NULL DEFAULT 0,
    -- For a request an edit caused by dropping an approval: the text that was approved,
    -- as JSON over egress.DIGEST_COLUMNS, when and how, and when the text last moved.
    approved_text TEXT,
    approved_at TEXT,
    approved_via TEXT,
    text_changed_at TEXT,
    -- Who filed it first: 'declared' (the CRON.md sync) or 'runtime' (refused while
    -- running). NULL on a row from before #1336, read from the job's file.
    origin TEXT,
    -- The digest of the CRON.md text the sync filed a declared row from, kept from the
    -- first write like `origin`. NULL on a runtime row and on a row from before it.
    file_digest TEXT,
    PRIMARY KEY (user_id, subject, entry)
);

-- Sleep cycle state (tracks last run for nightly memory extraction)
CREATE TABLE IF NOT EXISTS sleep_cycle_state (
    user_id TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_processed_task_id INTEGER,
    -- With the id, the last task read, by completion order (ISSUE-1077).
    -- NULL on a row from before it: that row's id watermark still applies.
    last_processed_completed_at TEXT,
    facts_reviewed_at TEXT        -- last review of facts nobody has confirmed lately
);

-- Heartbeat monitoring state (tracks check execution and alerting)
CREATE TABLE IF NOT EXISTS heartbeat_state (
    user_id TEXT NOT NULL,
    check_name TEXT NOT NULL,
    last_check_at TEXT,           -- When check was last evaluated
    last_alert_at TEXT,           -- When last alert was sent (for cooldown)
    last_healthy_at TEXT,         -- When check last passed (for recovery detection)
    last_error_at TEXT,           -- When check implementation itself failed
    consecutive_errors INTEGER DEFAULT 0,
    -- What the last alert was *about*, for a check that can name its own
    -- failures (`CheckResult.alert_signature`). The cooldown above rate-limits
    -- a standing failure; this ends it, so a condition documented as normal on
    -- a deployment pages once rather than once per cooldown for ever. NULL for
    -- every check type that does not opt in, which is all of them but
    -- `self-check`.
    last_alert_signature TEXT,
    PRIMARY KEY (user_id, check_name)
);

-- Reminder rotation state (tracks shuffle queue for briefing reminders)
CREATE TABLE IF NOT EXISTS reminder_state (
    user_id TEXT PRIMARY KEY,
    queue TEXT NOT NULL,          -- JSON array of remaining reminder indices
    content_hash TEXT NOT NULL,   -- Hash of reminders content (reset queue on change)
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Monarch Money API-synced transactions (deduplication + reconciliation tracking)
--
-- ISSUE-427: this pair of tables and their indexes have no reader and no writer
-- left. They predate the money module, which arrived with its own
-- `monarch_synced_transactions` / `csv_imported_transactions` in each user's
-- money DB and is where every live read and write goes. The framework code that
-- touched these is gone; the tables stay because two empty tables cost nothing
-- and dropping them is a migration on deployments that may hold rows. Do not
-- write new code against them — `istota.money.db` is the authoritative pair.
--
-- One live coupling survives that, and it is the reason `db._run_migrations`
-- still carries an ALTER loop for a table nothing reads: `idx_monarch_synced_active`
-- below is a *partial* index filtering on `recategorized_at`. `init_db` runs
-- migrations before this script so that column exists first, and a database whose
-- table predates it would fail the CREATE INDEX with "no such column" and abort
-- every statement after it. Remove the column, the index or that loop only
-- together.
CREATE TABLE IF NOT EXISTS monarch_synced_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    monarch_transaction_id TEXT NOT NULL,
    synced_at TEXT DEFAULT (datetime('now')),
    -- Reconciliation tracking (added for tag change detection)
    tags_json TEXT,                -- JSON array of tags at sync time
    amount REAL,                   -- Transaction amount for reversal
    merchant TEXT,                 -- Merchant name for reversal narration
    posted_account TEXT,           -- Beancount expense account posted to
    txn_date TEXT,                 -- Transaction date (YYYY-MM-DD)
    recategorized_at TEXT,         -- When reversal was created (NULL if still valid)
    content_hash TEXT,             -- SHA-256 of date+amount+merchant for cross-source dedup
    UNIQUE(user_id, monarch_transaction_id)
);

CREATE INDEX IF NOT EXISTS idx_monarch_synced_user ON monarch_synced_transactions(user_id);
CREATE INDEX IF NOT EXISTS idx_monarch_synced_active ON monarch_synced_transactions(user_id)
    WHERE recategorized_at IS NULL;

-- CSV imported transactions (deduplication via content hash)
CREATE TABLE IF NOT EXISTS csv_imported_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,   -- SHA-256 of date+amount+merchant+account
    source_file TEXT,             -- Original filename for reference
    imported_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, content_hash)
);

CREATE INDEX IF NOT EXISTS idx_csv_imported_user ON csv_imported_transactions(user_id);

-- Channel sleep cycle state (tracks last run for channel-level memory extraction)
CREATE TABLE IF NOT EXISTS channel_sleep_cycle_state (
    conversation_token TEXT PRIMARY KEY,
    last_run_at TEXT,
    last_processed_task_id INTEGER,
    last_processed_completed_at TEXT  -- as in sleep_cycle_state
);

-- Memory search chunks (hybrid BM25 + vector search)
CREATE TABLE IF NOT EXISTS memory_chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    source_type TEXT NOT NULL,        -- conversation, memory_file, user_memory, channel_memory
    source_id TEXT NOT NULL,          -- task_id or file path
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,       -- SHA-256 for dedup
    metadata_json TEXT,
    topic TEXT,                       -- coarse classifier: work, tech, personal, finance, admin, learning, meta
    entities TEXT,                    -- JSON array of entity names (lowercase)
    valid_from TEXT,                  -- episode window open (ISSUE-109 #2); NULL = standing
    valid_until TEXT,                 -- episode window close; chunk suppressed from recall once passed
    created_at TEXT DEFAULT (datetime('now')),
    room_namespace TEXT,              -- channel:<token> of the room that reads this turn too
    UNIQUE(user_id, content_hash)
);

CREATE INDEX IF NOT EXISTS idx_memory_chunks_user ON memory_chunks(user_id);
CREATE INDEX IF NOT EXISTS idx_memory_chunks_source ON memory_chunks(user_id, source_type, source_id);
CREATE INDEX IF NOT EXISTS idx_memory_chunks_topic ON memory_chunks(user_id, topic);
CREATE INDEX IF NOT EXISTS idx_memory_chunks_valid_until ON memory_chunks(user_id, valid_until) WHERE valid_until IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_chunks_room
    ON memory_chunks(room_namespace, content_hash) WHERE room_namespace IS NOT NULL;

-- Per-user skills version fingerprint (for "what's new" detection)
CREATE TABLE IF NOT EXISTS user_skills_fingerprint (
    user_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

-- FTS5 external content table (synced via triggers, no content duplication)
CREATE VIRTUAL TABLE IF NOT EXISTS memory_chunks_fts USING fts5(
    content, content='memory_chunks', content_rowid='id'
);

-- Triggers to keep FTS5 in sync with memory_chunks
CREATE TRIGGER IF NOT EXISTS memory_chunks_ai AFTER INSERT ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE TRIGGER IF NOT EXISTS memory_chunks_ad AFTER DELETE ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(memory_chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;

CREATE TRIGGER IF NOT EXISTS memory_chunks_au AFTER UPDATE OF content ON memory_chunks BEGIN
    INSERT INTO memory_chunks_fts(memory_chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO memory_chunks_fts(rowid, content) VALUES (new.id, new.content);
END;

-- Talk message cache (poller-fed, replaces per-task API fetches for context)
CREATE TABLE IF NOT EXISTS talk_messages (
    message_id INTEGER NOT NULL,
    conversation_token TEXT NOT NULL,
    actor_id TEXT NOT NULL DEFAULT '',
    actor_display_name TEXT NOT NULL DEFAULT '',
    actor_type TEXT NOT NULL DEFAULT 'users',
    message_text TEXT NOT NULL DEFAULT '',
    message_type TEXT NOT NULL DEFAULT 'comment',
    message_parameters TEXT,  -- JSON string (dict or list)
    timestamp INTEGER NOT NULL DEFAULT 0,
    reference_id TEXT,
    deleted INTEGER DEFAULT 0,
    parent_id INTEGER,
    PRIMARY KEY (conversation_token, message_id)
);

-- Key-value store for script runtime state (scoped by user and namespace)
CREATE TABLE IF NOT EXISTS istota_kv (
    user_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, namespace, key)
);

CREATE INDEX IF NOT EXISTS idx_istota_kv_ns ON istota_kv(user_id, namespace);

-- Shared (cross-user) key-value store. Namespaced JSON values readable by any
-- user; writes are admin-gated at the caller (the table itself does no auth).
-- The table *is* the shared scope (no user_id in the key), so a write here is
-- definitionally a shared write. `written_by` is audit-only, never an
-- authorization input.
CREATE TABLE IF NOT EXISTS shared_kv (
    namespace  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    written_by TEXT,
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (namespace, key)
);

CREATE INDEX IF NOT EXISTS idx_shared_kv_ns ON shared_kv(namespace);

-- Groups (groups-and-shared-scope Stage 1): a named set of istota users with a
-- store of its own. `kind` is display-only; no code path may branch on it
-- (tests/test_groups.py::test_kind_is_display_only). `group_id` names a
-- directory under {mount}/Groups, so `db.create_group` refuses anything
-- `db.is_valid_group_id` does not accept. An archived group is out of every
-- membership answer and its rows stay readable to the operator CLI. Kept equal
-- to `db._GROUPS_DDL` by tests/test_groups.py.
CREATE TABLE IF NOT EXISTS groups (
    group_id     TEXT PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'group',
    display_name TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    created_by   TEXT NOT NULL,
    archived_at  TEXT,
    revision     INTEGER NOT NULL DEFAULT 0,
    system_key   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_system_key ON groups(system_key) WHERE system_key IS NOT NULL;

-- What an admin gave a person, by the names in `permissions.PERMISSIONS`. An
-- admin holds every one of them without a row. A group's row is stored and
-- gives its members nothing.
CREATE TABLE IF NOT EXISTS permissions (
    holder_kind TEXT NOT NULL CHECK (holder_kind IN ('user', 'group')),
    holder_id   TEXT NOT NULL,
    permission  TEXT NOT NULL,
    granted_by  TEXT NOT NULL,                       -- an admin's user id, 'cli' or 'plan'
    granted_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (holder_kind, holder_id, permission)
);

-- The Git account a person or a group connected, one row per forge, and the name
-- and email for their commits. Not in `secrets`, whose user_id is a person to
-- every reader. `credentials/forge_accounts.py` is the only writer.
CREATE TABLE IF NOT EXISTS forge_accounts (
    owner_kind TEXT NOT NULL CHECK (owner_kind IN ('user', 'group')),
    owner_id   TEXT NOT NULL,
    name       TEXT NOT NULL,                        -- a forge's name, or 'commit_identity'
    sealed     TEXT NOT NULL,                        -- credentials.store.seal of a JSON object
    updated_by TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (owner_kind, owner_id, name)
);

-- Membership is a history, never a set: removal sets `ended_at`, no row is
-- deleted, and a re-join inserts a new row, so `(group_id, user_id)` is not
-- unique. Owner roles govern administration through groups/service.py;
-- owners and members have the same content access.
CREATE TABLE IF NOT EXISTS group_members (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   TEXT NOT NULL REFERENCES groups(group_id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'member',
    added_at   TEXT NOT NULL DEFAULT (datetime('now')),
    added_by   TEXT NOT NULL,
    ended_at   TEXT,
    ended_by   TEXT
);

CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id, ended_at);

CREATE INDEX IF NOT EXISTS idx_group_members_group ON group_members(group_id, ended_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_group_members_current ON group_members(group_id, user_id) WHERE ended_at IS NULL;

-- `shared_kv` with an audience: the group's members. The table does no
-- authorization; `written_by` is provenance and never an authorization input.
CREATE TABLE IF NOT EXISTS group_kv (
    group_id   TEXT NOT NULL REFERENCES groups(group_id) ON DELETE CASCADE,
    namespace  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    written_by TEXT,
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (group_id, namespace, key)
);

CREATE INDEX IF NOT EXISTS idx_group_kv_ns ON group_kv(group_id, namespace);

CREATE TABLE IF NOT EXISTS group_events (
    id INTEGER PRIMARY KEY,
    group_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    subject_user_id TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_group_events_group ON group_events(group_id, id);

-- Cron bookkeeping for module-owned shared briefing blocks (generated once
-- globally, written into shared_kv). Mirrors briefing_state.
CREATE TABLE IF NOT EXISTS briefing_shared_block_state (
    name         TEXT PRIMARY KEY,
    last_run_at  TEXT
);

-- Admin-editable shared briefing block definitions (admin-shared-briefing-blocks
-- spec). Seeded once from config (DEFAULT_SHARED_BLOCKS / [[briefing_shared_blocks]])
-- and DB-wins thereafter, so an admin's web edit survives operator re-runs — the
-- same seed-once + edit-preservation contract as default_briefings.
CREATE TABLE IF NOT EXISTS shared_block_configs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    cron        TEXT NOT NULL,
    title       TEXT NOT NULL DEFAULT '',
    directive   TEXT,
    render_mode TEXT NOT NULL DEFAULT 'synthesis',   -- 'synthesis' | 'structured'
    enabled     INTEGER NOT NULL DEFAULT 1,
    trusted     INTEGER NOT NULL DEFAULT 0,
    sources     TEXT NOT NULL DEFAULT '[]',          -- JSON: [{"kind":..., "config":{...}}]
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Trusted email senders (runtime-managed via !trust command / confirmation flow)
CREATE TABLE IF NOT EXISTS trusted_email_senders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    sender_email TEXT NOT NULL,         -- Exact email address (lowercase)
    added_at TEXT DEFAULT (datetime('now')),
    UNIQUE(user_id, sender_email)
);

CREATE INDEX IF NOT EXISTS idx_trusted_email_senders_user ON trusted_email_senders(user_id);

-- One row per mail flagged as a suspected injection attempt. Rows outlive their
-- task on purpose, so task_id is not a reference anything follows.
CREATE TABLE IF NOT EXISTS email_sender_flags (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    sender TEXT NOT NULL,           -- lowercased addr-spec
    task_id INTEGER NOT NULL,
    reason TEXT NOT NULL,           -- sender_flags.REASONS
    flagged_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, task_id)
);

CREATE INDEX IF NOT EXISTS idx_email_sender_flags_lookup
    ON email_sender_flags(user_id, sender, flagged_at);

-- Who Istota may mail on one thread without asking (mail/thread_grants.py).
-- Written only by a human act on that thread, never by observing mail; a job's
-- own sends and its trigger mail grant nothing.
CREATE TABLE IF NOT EXISTS email_thread_grants (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    thread_key TEXT NOT NULL,       -- a thread room token, or 'gmail:gmail:<threadId>'
    address TEXT NOT NULL,          -- folded addr-spec
    source TEXT NOT NULL CHECK (source IN ('own_send', 'draft_release', 'inbound_admit')),
    task_id INTEGER,                -- the task whose human act wrote it, NULL when none
    granted_at TEXT NOT NULL,       -- ISO-Z
    last_used_at TEXT,              -- ISO-Z, the bot's last send to this address on this thread
    revoked_at TEXT,
    UNIQUE (user_id, thread_key, address)
);

CREATE INDEX IF NOT EXISTS idx_email_thread_grants_thread
    ON email_thread_grants (user_id, thread_key);

-- A fresh send that cleared the one address the user named (`own_send`),
-- written host-side by the send seam once the mail has gone. The sent-mail
-- replay grants `own_send` only on what a row here names, since the deferred
-- file it reads is the task's own (mail/thread_grants.py).
CREATE TABLE IF NOT EXISTS email_own_sends (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    task_id INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    address TEXT NOT NULL,          -- folded addr-spec
    thread_key TEXT,                -- 'gmail:gmail:<threadId>' Gmail started; NULL on the bot box
    sent_at TEXT NOT NULL,          -- ISO-Z
    UNIQUE (task_id, message_id)
);

-- What a scheduled job sent from the Gmail account, written by the send seam.
-- Read only by the correspondent posture's `email thread` filter, which shows a
-- job its own replies on the trigger's thread and none of the user's other mail
-- there (mail/job_posture.py). Holds no authorization; pruned with task_usage.
CREATE TABLE IF NOT EXISTS mail_job_sends (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    scheduled_job_id INTEGER NOT NULL,
    account TEXT NOT NULL,          -- the account slug: 'gmail'
    gmail_thread_id TEXT NOT NULL,
    gmail_message_id TEXT NOT NULL,
    sent_at TEXT NOT NULL,          -- ISO-Z
    UNIQUE (scheduled_job_id, account, gmail_message_id)
);

CREATE INDEX IF NOT EXISTS idx_mail_job_sends_thread
    ON mail_job_sends (user_id, scheduled_job_id, account, gmail_thread_id);

-- Entries owed to the mail log of an account nobody reads
-- (`user_profiles.answers_to`), written in the transaction that decided what they
-- say and appended to the file by the scheduler's `mail-log` gate
-- (mail/account_log.py). The key stops a repeat. `content` is JSON and is cleared
-- once written. Rows go after 90 days, written or not.
CREATE TABLE IF NOT EXISTS mail_log_entries (
    id INTEGER PRIMARY KEY,
    account_id TEXT NOT NULL,
    entry_key TEXT NOT NULL,        -- 'mail:<task>', 'draft:<draft>' or 'passed-on:<uidvalidity>:<uid>'
    task_id INTEGER,
    content TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    written_at TEXT,
    UNIQUE (account_id, entry_key)
);

-- Sent emails (outbound email tracking for emissary thread matching)
CREATE TABLE IF NOT EXISTS sent_emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    task_id INTEGER,
    message_id TEXT NOT NULL,          -- Generated RFC 5322 Message-ID
    to_addr TEXT NOT NULL,
    subject TEXT,
    thread_id TEXT,                    -- Computed thread ID (same algo as email_poller)
    in_reply_to TEXT,                  -- If this was a reply to another message
    "references" TEXT,                 -- RFC 5322 References thread chain
    conversation_token TEXT,           -- Talk conversation where send was requested
    talk_delivery_token TEXT,          -- Originating task's resolved Talk room (real, not synthetic)
    origin_target TEXT,                -- output_target descriptor of the originating surface (web:tok / talk:tok)
    sent_at TEXT DEFAULT (datetime('now')),
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_sent_emails_message_id ON sent_emails(message_id);
CREATE INDEX IF NOT EXISTS idx_sent_emails_user ON sent_emails(user_id);

-- Outbound drafts: an email the approval gate held rather than sent, waiting
-- for the user to approve, edit or discard it.
--
-- A durable table rather than a file in $ISTOTA_DEFERRED_DIR, for three
-- reasons: deferred files are unlinked on drain, they carry no identity the
-- web UI can address, and they cannot survive an edit-and-resend cycle.
--
-- The row must be self-sufficient. `reply` builds its threading headers from a
-- message fetched over IMAP at compose time; re-fetching at release time is a
-- second network round trip that can fail or return something different. So
-- the recipients, subject and threading headers are snapshotted at hold time
-- and the release sends from the row.
--
-- These rows are deliberately NOT touched by `expire_stale_confirmations`. The
-- inbound gate's 120-minute auto-cancel is right for its own case — dropping an
-- unapproved stranger's email destroys nothing of the user's — and wrong here,
-- where the draft is the user's own intended reply. They sit in `pending` until
-- answered; a 24-hour sweep notifies once (`nagged_at`) rather than expiring.
CREATE TABLE IF NOT EXISTS outbound_drafts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       TEXT NOT NULL,
    task_id       INTEGER,
    room_token    TEXT,                  -- room to render the card in; NULL = global list only
    -- pending | sending | sent | discarded | dismissed.
    -- `sending` is the claim: `release` takes it in its own committed
    -- transaction *before* touching SMTP, so two concurrent approvals cannot
    -- both send and a discard/edit arriving mid-send is refused rather than
    -- silently losing the race. A row stuck in `sending` means the process died
    -- between the claim and the result — never sent again on its own, because we
    -- cannot know whether the mail went out, and guessing `pending` would risk
    -- sending it twice. The user closes such a row, which makes it `dismissed`.
    status        TEXT NOT NULL DEFAULT 'pending',
    to_addrs      TEXT NOT NULL DEFAULT '[]',        -- JSON array
    cc_addrs      TEXT NOT NULL DEFAULT '[]',
    bcc_addrs     TEXT NOT NULL DEFAULT '[]',
    subject       TEXT NOT NULL DEFAULT '',
    body          TEXT NOT NULL DEFAULT '',
    html          INTEGER NOT NULL DEFAULT 0,
    in_reply_to   TEXT,
    "references"  TEXT,
    -- The Reply-To header the holding verb was given (`email send --reply-to`).
    -- Snapshotted like the threading headers: it decides where the recipient's
    -- answer lands, so dropping it on the way through the hold would silently
    -- reroute the conversation.
    reply_to      TEXT,
    attachments   TEXT NOT NULL DEFAULT '[]',        -- JSON array of host paths, re-confined at release
    origin_target TEXT,                  -- originating surface descriptor, copied to sent_emails on release
    hold_reason   TEXT NOT NULL DEFAULT '',
    sent_message_id TEXT,                -- set on release
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    resolved_at   TEXT,
    nagged_at     TEXT,                  -- stale-draft notification sent; NULL = not yet
    -- The user's connected mail account the send goes out through
    -- (`mail_accounts.id`); NULL = the bot box. Not a foreign key: release
    -- re-reads the account by (user_id, id) and refuses one that is gone.
    account_id    INTEGER,
    -- 'gmail_api' for the Gmail account, which is the user's Google connection
    -- and has no `mail_accounts` row (so `account_id` is NULL); NULL for the
    -- bot box and every IMAP/SMTP account. `/google/disconnect` discards these.
    account_backend TEXT,
    -- The Gmail thread a held Gmail reply or forward goes out on, so release
    -- files it where a direct send would; NULL for every other draft.
    gmail_thread_id TEXT,
    -- The address at the bot's domain a bot-box draft leaves from; NULL =
    -- bot_email. Release asks again whether the user may send as it.
    from_addr TEXT,
    -- The name shown beside from_addr on the approval card; NULL = none.
    from_name TEXT,
    -- 1 = written as the user, so release puts their name beside from_addr
    -- where it otherwise puts the bot's.
    as_user INTEGER NOT NULL DEFAULT 0,
    -- Decorative: `PRAGMA foreign_keys` is never enabled on this database, and
    -- `cleanup_old_tasks` prunes tasks at `task_retention_days` (7) while a
    -- draft is designed to outlive that, so `task_id` is *expected* to dangle.
    -- Nothing reads through it; reply routing keys on `origin_target`.
    FOREIGN KEY (task_id) REFERENCES tasks(id)
);

CREATE INDEX IF NOT EXISTS idx_outbound_drafts_user_status
    ON outbound_drafts(user_id, status);
CREATE INDEX IF NOT EXISTS idx_outbound_drafts_room
    ON outbound_drafts(room_token, status);
-- The stale-draft sweep filters on status alone and runs on the scheduler's
-- dispatch path, so neither index above is usable for it. Without this one it
-- is a full scan that grows forever, since resolved rows are never pruned.
CREATE INDEX IF NOT EXISTS idx_outbound_drafts_stale
    ON outbound_drafts(status, nagged_at, created_at);

-- Mail accounts a user connected: their own IMAP mailbox, and optionally its
-- SMTP for sending. Metadata only; the passwords are `secrets` rows under
-- service 'mail_account', keys '{id}.imap_password' / '{id}.smtp_password',
-- keyed on the id so a slug rename keeps them. `mail/accounts.py` is the only
-- writer of either.
CREATE TABLE IF NOT EXISTS mail_accounts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          TEXT NOT NULL,
    slug             TEXT NOT NULL,
    label            TEXT NOT NULL DEFAULT '',
    permission       TEXT NOT NULL DEFAULT 'read'
                     CHECK (permission IN ('read', 'read_send')),
    imap_host        TEXT NOT NULL,
    imap_port        INTEGER NOT NULL DEFAULT 993,
    imap_security    TEXT NOT NULL DEFAULT 'tls'
                     CHECK (imap_security IN ('tls', 'starttls')),
    imap_username    TEXT NOT NULL,
    default_folder   TEXT NOT NULL DEFAULT 'INBOX',
    smtp_host        TEXT,                       -- NULL = no sending configured
    smtp_port        INTEGER NOT NULL DEFAULT 587,
    smtp_security    TEXT NOT NULL DEFAULT 'starttls'
                     CHECK (smtp_security IN ('tls', 'starttls')),
    smtp_same_login  INTEGER NOT NULL DEFAULT 1,
    smtp_username    TEXT NOT NULL DEFAULT '',   -- used when smtp_same_login = 0
    from_address     TEXT NOT NULL DEFAULT '',
    from_name        TEXT NOT NULL DEFAULT '',
    sent_folder      TEXT NOT NULL DEFAULT '',   -- '' = no copy
    enabled          INTEGER NOT NULL DEFAULT 1,
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, slug),
    CHECK (permission = 'read' OR (smtp_host IS NOT NULL AND from_address != ''))
);
CREATE INDEX IF NOT EXISTS idx_mail_accounts_user ON mail_accounts(user_id);

-- Note: Per-user location data (location_pings, places, visits,
-- dismissed_clusters, location_state) lives in per-user
-- {workspace}/location/data/location.db files; see src/istota/location/.
-- Framework istota.db keeps only the global geocode caches below.

-- Geocode cache (forward geocoding results for calendar event locations)
CREATE TABLE IF NOT EXISTS geocode_cache (
    location_text TEXT PRIMARY KEY,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Reverse geocode cache (coords → place name via Nominatim)
CREATE TABLE IF NOT EXISTS reverse_geocode_cache (
    lat_rounded REAL NOT NULL,
    lon_rounded REAL NOT NULL,
    display_name TEXT,
    neighborhood TEXT,
    suburb TEXT,
    road TEXT,
    city TEXT,
    raw_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (lat_rounded, lon_rounded)
);

-- Google OAuth tokens (per-user Google Workspace access). access_token and
-- refresh_token are stored as Fernet ciphertext (BLOB) keyed off
-- $ISTOTA_SECRET_KEY -- same primitive as the `secrets` table. SQLite is
-- declared-type-lenient, so existing deployments with TEXT columns keep
-- working; the migration in db._run_migrations encrypts any plaintext rows
-- in place on first run with a key available.
CREATE TABLE IF NOT EXISTS google_oauth_tokens (
    user_id TEXT PRIMARY KEY,
    access_token BLOB NOT NULL,
    refresh_token BLOB NOT NULL,
    token_expiry TEXT NOT NULL,     -- ISO 8601 datetime
    scopes TEXT NOT NULL DEFAULT '[]',  -- JSON array of granted scopes
    -- Set when Google answered `invalid_grant` to a refresh (ISSUE-1125). The row
    -- stays so the grant is still shown; the next connect clears both.
    refused_at TEXT,
    refused_reason TEXT,
    -- JSON array the stored access token was minted for, when not `scopes`
    -- (ISSUE-1207: narrowed to the operator's ceiling). NULL: it carries `scopes`.
    access_scopes TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

-- Knowledge graph (temporal entity-relationship triples)
CREATE TABLE IF NOT EXISTS knowledge_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    valid_from TEXT,
    valid_until TEXT,
    temporary INTEGER DEFAULT 0,
    confidence REAL DEFAULT 1.0,
    source_task_id INTEGER,
    source_type TEXT DEFAULT 'extracted',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now')),
    last_confirmed_at TEXT,           -- last stated again; NULL = not since created_at
    superseded_by INTEGER,            -- the fact that took this one's place; its row can be gone
    reviewed_at TEXT                  -- when the review pass last looked at it
);

CREATE INDEX IF NOT EXISTS idx_kf_user_subject ON knowledge_facts(user_id, subject);
CREATE INDEX IF NOT EXISTS idx_kf_user_predicate ON knowledge_facts(user_id, predicate);
CREATE INDEX IF NOT EXISTS idx_kf_current ON knowledge_facts(user_id, valid_until)
    WHERE valid_until IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_kf_unique_current
    ON knowledge_facts(user_id, subject, predicate, object)
    WHERE valid_until IS NULL;

-- Audit trail for knowledge_facts mutations. Captures inserts,
-- supersessions, near matches kept, invalidations, and deletes so users can
-- inspect why a fact arrived or disappeared. Pruned by the sleep cycle after
-- [sleep_cycle] knowledge_graph_audit_retention_days (365 by default).
CREATE TABLE IF NOT EXISTS knowledge_facts_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    fact_id INTEGER,
    op TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    source_task_id INTEGER,
    source_type TEXT,
    ts TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_kfa_user_ts ON knowledge_facts_audit(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_kfa_fact_id ON knowledge_facts_audit(fact_id);

-- Tier-2 credentials (web-UI-managed, encrypted at rest with a Fernet key
-- derived from $ISTOTA_SECRET_KEY). One row per (user, service, key) — e.g.
-- ("alice", "monarch", "email"), ("alice", "monarch", "password"),
-- ("alice", "karakeep", "api_key"). Encrypted_value is a Fernet token (bytes).
-- last_accessed_at is bumped on read so admins can see which secrets are
-- live vs stale.
CREATE TABLE IF NOT EXISTS secrets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    service TEXT NOT NULL,
    key TEXT NOT NULL,
    encrypted_value BLOB NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_accessed_at TEXT,
    UNIQUE(user_id, service, key)
);
CREATE INDEX IF NOT EXISTS idx_secrets_user_service ON secrets(user_id, service);

-- User profiles (Phase 6 of the Docker onboarding spec).
-- Replaces per-user TOML files (config/users/{user}.toml). Resource entries
-- still live in config.toml under [[users.X.resources]] (deployment-level
-- topology, ansible-managed); profile fields move here so the web UI can
-- write them without touching disk and so Docker can auto-seed at first
-- login. See `.claude/rules/config.md`.
--
-- list/dict columns store JSON arrays/objects.
-- Empty/zero values mean "use defaults" (matches UserConfig dataclass).
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',                  -- on mail written as the user, and nowhere else; '' = display_name
    email_addresses TEXT NOT NULL DEFAULT '[]',          -- JSON array
    sms_phone_number TEXT NOT NULL DEFAULT '',            -- unique operator-bound E.164 identity; empty means unbound
    timezone TEXT NOT NULL DEFAULT 'UTC',
    language TEXT NOT NULL DEFAULT '',                   -- BCP 47 tag istota's own messages use, normalized by i18n.languages; '' = never chosen (English)
    document_languages TEXT NOT NULL DEFAULT '[]',        -- JSON array: up to 3 tags, the languages of the user's documents for OCR, by i18n.document_languages; [] = follow `language`
    log_channel TEXT NOT NULL DEFAULT '',                -- Talk room token
    alerts_channel TEXT NOT NULL DEFAULT '',             -- Talk room token
    max_foreground_workers INTEGER NOT NULL DEFAULT 0,   -- 0 = use global default
    max_background_workers INTEGER NOT NULL DEFAULT 0,
    disabled_skills TEXT NOT NULL DEFAULT '[]',          -- JSON array
    trusted_email_senders TEXT NOT NULL DEFAULT '[]',    -- JSON array (patterns)
    quiet_email_senders TEXT NOT NULL DEFAULT '[]',      -- JSON array (fnmatch patterns; mail filed silently, no task)
    disabled_modules TEXT NOT NULL DEFAULT '[]',         -- JSON array (default-on otherwise)
    routing TEXT NOT NULL DEFAULT '{}',                  -- JSON object: purpose -> output_target descriptor
    default_destination TEXT NOT NULL DEFAULT 'talk',    -- fallback delivery descriptor
    default_room TEXT NOT NULL DEFAULT '',               -- canonical room token a destination naming no room lands in ('' = the heuristic answers); one token for both surfaces
    outbound_approval TEXT NOT NULL DEFAULT '',          -- outbound email approval: '' = unset (follow [email] outbound_approval_default, never below the floor) | off | outside_threads | untrusted | all
    answer_unknown_senders TEXT NOT NULL DEFAULT '',     -- a stranger's first mail to the plus address runs without asking: '' = unset (follow [email] answer_unknown_senders_default) | on | off
    correspondent_user_md TEXT NOT NULL DEFAULT '',      -- USER.md and skill overlays on correspondent turns: '' = unset (on unless answer_unknown_senders resolves on) | on | off
    mail_model TEXT NOT NULL DEFAULT '',                 -- model[:effort] the turns for this user's mail run on, unless the thread's room has a model of its own: '' = the deployment's
    external_turn_display TEXT NOT NULL DEFAULT 'collapsed', -- external-origin turn body in web chat: full | collapsed | hidden (the turn itself always renders)
    relay_delivery TEXT NOT NULL DEFAULT '',             -- where relay questions from other users reach this user: '' (asker's choice) | room | whatsapp | sms
    calendar_delivery TEXT NOT NULL DEFAULT 'invite',    -- how events on Istota's calendar reach this user: invite | feed (feed whenever [email] is off)
    default_briefings INTEGER NOT NULL DEFAULT 1,        -- seed the shared [[default_briefings]] set into this user
    briefing_email_html INTEGER NOT NULL DEFAULT 1,      -- briefing email as multipart/alternative (HTML + plain) vs plain only
    show_nav_unread_badges INTEGER NOT NULL DEFAULT 0,
    chat_read_on_view INTEGER NOT NULL DEFAULT 1,         -- rows seen in web chat's All/Unread/Starred panes advance the read cursor
    push_chat_alerts TEXT NOT NULL DEFAULT 'alerts',
    push_preview INTEGER NOT NULL DEFAULT 1,
    push_inbox_categories TEXT NOT NULL DEFAULT '{}',
    timezone_follow_location INTEGER NOT NULL DEFAULT 0, -- follow the GPS timezone on travel (opt-in; rewrites a user-chosen value)
    google_scopes TEXT NOT NULL DEFAULT '{}',            -- JSON object: Google service -> off|readonly|full (bounded by the operator's ceiling; {} = unset = the whole ceiling)
    quick_notes_folder TEXT,                             -- folder below My files that quick notes are written to, no leading or trailing slash; NULL = unset
    correspondent_scopes TEXT,                           -- JSON array: scopes and the `web` token a correspondent's turn keeps beyond the default; NULL = none
    weak_turn_scopes TEXT,                               -- JSON array: scopes a weak-surface (SMS) turn keeps beyond the default; NULL = none
    answers_to TEXT NOT NULL DEFAULT '',                 -- who reads for an account nobody signs in to, by notifications.keepers: '' (its own user) | user:<id> | group:<id>
    answers_to_room TEXT NOT NULL DEFAULT '',            -- token of that group's own room for notes about the account's mail; '' = the bell alone
    send_from_own_address INTEGER NOT NULL DEFAULT 0,    -- with answers_to: what the bot writes for the account to others leaves from the account's own address
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_user_profiles_sms_phone_number
ON user_profiles(sms_phone_number)
WHERE sms_phone_number <> '';

-- One counter, bumped by triggers on every write to `user_profiles`. Each
-- process holds `config.users` as a snapshot; `config.refresh_user_profiles_if_changed`
-- reads this row and re-applies the overlay only when it moved, so a saved
-- profile reaches the scheduler, web app and webhook receiver without a
-- restart. Triggers rather than a bump in each writer, so a writer added later
-- cannot forget it. `db._migrate_profile_generation` carries the same DDL.
CREATE TABLE IF NOT EXISTS profile_generation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO profile_generation (id, generation) VALUES (1, 0);
CREATE TRIGGER IF NOT EXISTS user_profiles_gen_ai AFTER INSERT ON user_profiles
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS user_profiles_gen_au AFTER UPDATE ON user_profiles
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS user_profiles_gen_ad AFTER DELETE ON user_profiles
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;
-- `briefing_configs` moves the same counter: `UserConfig.briefings` is an
-- overlay snapshot too, re-applied by the same refresh (#1088).
CREATE TRIGGER IF NOT EXISTS briefing_configs_gen_ai AFTER INSERT ON briefing_configs
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS briefing_configs_gen_au AFTER UPDATE ON briefing_configs
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS briefing_configs_gen_ad AFTER DELETE ON briefing_configs
BEGIN UPDATE profile_generation SET generation = generation + 1 WHERE id = 1; END;

-- Which profile fields the deploy's provisioning asserts on every converge.
-- A row here means "the next `user ensure --managed` will write this field", so
-- the web refuses to edit it rather than let the edit be silently reverted.
-- `field` is a `user_profiles` column, or 'whatsapp_number'. Written only by
-- `istota user ensure --managed` (replaced) and `--seed` (cleared).
-- `db._migrate_user_profile_managed_fields` carries the same DDL.
CREATE TABLE IF NOT EXISTS user_profile_managed_fields (
    user_id TEXT NOT NULL,
    field TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, field)
);

-- Provider-neutral inbound SMS deduplication. The authenticated body remains
-- on the task row when a request becomes a task; raw provider payloads are not
-- retained here.
CREATE TABLE IF NOT EXISTS processed_sms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    provider_event_id TEXT,
    user_id TEXT NOT NULL,
    task_id INTEGER,
    from_number TEXT NOT NULL,
    to_number TEXT NOT NULL,
    disposition TEXT NOT NULL,
    opt_out_action TEXT,
    received_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id),
    UNIQUE(provider, provider_message_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_processed_sms_provider_event
ON processed_sms(provider, provider_event_id)
WHERE provider_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_processed_sms_task_id ON processed_sms(task_id);
CREATE INDEX IF NOT EXISTS idx_processed_sms_received_at ON processed_sms(received_at);

CREATE TABLE IF NOT EXISTS sms_opt_outs (
    phone_number TEXT PRIMARY KEY,
    opted_out_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per logical outbound response. The body hash supports audit and
-- idempotency without retaining another copy of the private message text.
CREATE TABLE IF NOT EXISTS sent_sms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logical_key TEXT NOT NULL UNIQUE,
    provider TEXT NOT NULL,
    provider_message_id TEXT,
    provider_event_id TEXT,
    user_id TEXT NOT NULL,
    task_id INTEGER,
    to_number TEXT NOT NULL,
    from_number TEXT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,
    estimated_segments INTEGER NOT NULL,
    reported_segments INTEGER,
    body_chars INTEGER NOT NULL,
    body_sha256 TEXT NOT NULL,
    claimed_at TEXT,
    attempted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id),
    UNIQUE(provider, provider_message_id)
);
CREATE INDEX IF NOT EXISTS idx_sent_sms_task_id ON sent_sms(task_id);
CREATE INDEX IF NOT EXISTS idx_sent_sms_status ON sent_sms(status);

-- A status callback that arrived before the message id it names was written.
-- The provider mints that id in its reply to the send, so between the adapter
-- returning and `_set_outcome` committing the id there is a window in which a
-- callback for one of our own messages matches no `sent_sms` row. Discarding
-- it is harmless for `queued` and `sent`, which a later status supersedes, and
-- silently wrong for `failed`: the row keeps whatever the provider said at
-- accept time and no failure alert is ever raised, so the surface reports a
-- delivery that failed. The WhatsApp twin of this is `whatsapp_parked_status`
-- (ISSUE-490); this is the same fix on the live surface.
--
-- Every field `apply_delivery_event` reads, which happens to be all of
-- `SmsDeliveryEvent` — so a parked row rebuilds the event exactly rather than
-- standing in for it. `opted_out` is in that set and is the one whose loss is
-- not merely a wrong status: the ladder acts on it by storing an opt-out, so a
-- dropped one keeps texting somebody who asked to stop.
--
-- The id is stored as the provider gave it, unlike the WhatsApp table, which
-- keys on a fingerprint. That is deliberate rather than an oversight: this
-- module logs `provider_message_id` in full on every transition, so a
-- fingerprint here would reduce nothing while the logs beside it print the
-- value. Whether the SMS surface should mask ids the way the WhatsApp one does
-- is its own question and a wider change than this table.
--
-- Bounded twice, because either bound alone leaves a way to fill it. A status
-- is parked only while one of our own sends for *that provider* sits between
-- its claim and its settle, so a callback for a message this deployment never
-- sent is discarded exactly as before; and a row past the window is pruned
-- whenever the table is touched at all — an attempted park, before its gate,
-- and a drain — which is what keeps a send killed between those two points
-- from parking every foreign status for ever.
CREATE TABLE IF NOT EXISTS sms_parked_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    provider_message_id TEXT NOT NULL,
    provider_event_id TEXT,
    status TEXT NOT NULL,
    error_code TEXT,
    reported_segments INTEGER,
    opted_out INTEGER NOT NULL DEFAULT 0,
    parked_at TEXT NOT NULL,
    UNIQUE(provider, provider_message_id, status)
);
CREATE INDEX IF NOT EXISTS idx_sms_parked_at ON sms_parked_status(parked_at);

-- WhatsApp. Five tables, all `CREATE TABLE IF NOT EXISTS`, so an existing
-- deployment database gains them at the next `init_db` with no migration step
-- of its own.
--
-- The binding is its own table rather than columns on `user_profiles` because
-- the adapter-native identity, the send id, the service-window time and the
-- opt-out state are transport runtime data rather than profile text. User
-- deletion follows the project's existing profile cleanup rule.
--
-- Four partial unique indexes, not four UNIQUE columns: the unbound value is
-- '' (and, for the two columns added by migration, NULL), and a plain UNIQUE
-- would let the second user with no WhatsApp identity fail to insert. Each of
-- the four decides which Istota user an authenticated inbound event may act
-- as, so a second user holding the same value is a principal takeover rather
-- than a duplicate row. `<> ''` excludes a NULL too, because `NULL <> ''` is
-- NULL rather than true — which is exactly the wanted answer for a row from
-- before `jid` existed.
--
-- `provider` and `jid` are the adapter split (whatsapp-baileys-adapter spec).
-- They are declared here for a fresh install and added by
-- `db._run_migrations` for an existing one; both are nullable with no
-- backfill, and a NULL `provider` reads as `whatsapp_cloud` — every row that
-- predates the column was written by the one adapter there was. The identity
-- is per adapter: Cloud resolves an inbound message by `bsuid`, Baileys by
-- `jid`, and `provider` records which of the two this row's identity belongs
-- to so a deployment that switched adapters does not read a stale identity of
-- the wrong kind.
CREATE TABLE IF NOT EXISTS whatsapp_user_bindings (
    user_id TEXT PRIMARY KEY,
    bootstrap_phone_number TEXT NOT NULL DEFAULT '',  -- E.164; first binding and fallback only
    bsuid TEXT NOT NULL DEFAULT '',                   -- durable Business-Scoped User ID (Cloud)
    jid TEXT,                                         -- `<number>@s.whatsapp.net` (Baileys)
    lid TEXT,                                         -- WhatsApp's id for the account behind `jid`; evidence, never a way in
    identity_key TEXT,                                -- fingerprint of the main phone's identity key; a change opens a hold (#1384)
    held_at TEXT,                                     -- set while the number is held; transport/whatsapp/holds.py
    hold_reason TEXT,                                 -- 'notice', 'key', 'account' or 'bsuid'
    hold_id TEXT,                                     -- names the contested identity a mailed code is bound to
    hold_lid TEXT,                                    -- the contested identity, trusted when the hold is released
    hold_key TEXT,
    hold_bsuid TEXT,
    hold_replied_at TEXT,                             -- last reply that offered no code
    number_confirmed_at TEXT,                         -- last release; an older change notice says nothing new
    provider TEXT,                                    -- which adapter owns the identity; NULL = whatsapp_cloud
    send_id TEXT NOT NULL DEFAULT '',                 -- current opaque destination
    username TEXT NOT NULL DEFAULT '',                -- display only, never an auth fallback
    opted_out_at TEXT,
    last_user_message_at TEXT,                        -- opens Meta's 24-hour service window
    enrolled_at TEXT,
    last_seen_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_binding_phone
ON whatsapp_user_bindings(bootstrap_phone_number)
WHERE bootstrap_phone_number <> '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_binding_bsuid
ON whatsapp_user_bindings(bsuid)
WHERE bsuid <> '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_binding_jid
ON whatsapp_user_bindings(jid)
WHERE jid <> '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_binding_send_id
ON whatsapp_user_bindings(send_id)
WHERE send_id <> '';

-- Durable inbound deduplication. Only authenticated messages from a known
-- binding are stored, and none of the body, raw webhook, BSUID, phone number,
-- username or callback data is: the ordinary task prompt is the durable text
-- for a message that becomes a task.
CREATE TABLE IF NOT EXISTS processed_whatsapp (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    task_id INTEGER,
    disposition TEXT NOT NULL,
    message_type TEXT NOT NULL,
    received_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id)
);
CREATE INDEX IF NOT EXISTS idx_processed_whatsapp_task
ON processed_whatsapp(task_id);
CREATE INDEX IF NOT EXISTS idx_processed_whatsapp_received
ON processed_whatsapp(received_at);

-- One row per logical outbound response, inserted `pending` and committed
-- before any Cloud API call, so a timeout leaves a visible `unknown` rather
-- than an automatic resend. Neither the rendered body nor the destination is
-- stored: the task, notification source or command record already owns the
-- content, and the binding is resolved immediately before the send.
-- `body_sha256` supports diagnostics without a second copy of private text.
CREATE TABLE IF NOT EXISTS sent_whatsapp (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    logical_key TEXT NOT NULL UNIQUE,
    meta_message_id TEXT,
    user_id TEXT NOT NULL,
    task_id INTEGER,
    send_kind TEXT NOT NULL,          -- service | template
    status TEXT NOT NULL,
    error_code TEXT,                  -- documented numeric code only, never Meta's prose
    body_chars INTEGER NOT NULL,
    body_sha256 TEXT NOT NULL,
    quota_month TEXT,                 -- WABA-timezone month, stamped before the claim
    billable INTEGER,                 -- observed on a status webhook; NULL means unknown
    pricing_model TEXT,
    pricing_category TEXT,
    pricing_type TEXT,
    claimed_at TEXT,
    attempted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(task_id) REFERENCES tasks(id),
    UNIQUE(meta_message_id)
);
CREATE INDEX IF NOT EXISTS idx_sent_whatsapp_task
ON sent_whatsapp(task_id);
CREATE INDEX IF NOT EXISTS idx_sent_whatsapp_status
ON sent_whatsapp(status);
CREATE INDEX IF NOT EXISTS idx_sent_whatsapp_quota
ON sent_whatsapp(send_kind, quota_month, attempted_at);

-- A status callback that arrived before the message id it names was written.
-- Meta mints that id in its reply to the send, so between the Cloud API
-- returning and `_settle` committing the id there is a window in which a
-- status callback for one of our own messages matches no `sent_whatsapp` row.
-- Discarding it is harmless for `sent`, `delivered` and `read`, which a later
-- status supersedes, and silently wrong for `failed`: the row stays `accepted`
-- for good and no failure alert is ever raised, so the surface reports a
-- delivery that failed (ISSUE-490).
--
-- Only what `apply_delivery_event` reads is stored, and the message id is
-- **fingerprinted rather than kept**. The row may well be about a message
-- istota did not send: the in-flight test below is deployment-wide and cannot
-- tell one of our ids from another application's on the same number, so a raw
-- id here would persist an identifier naming somebody else's private
-- conversation — the thing every log line in the transport fingerprints to
-- avoid. The drain fingerprints the id it already holds and matches on that.
-- The recipient id, the WABA id and the phone number id are absent for the
-- plainer reason `sent_whatsapp` above gives: a recipient id is a destination.
--
-- Bounded twice, because either bound alone leaves a way to fill it. A status
-- is parked only while one of our own sends sits between its claim and its
-- settle, so a status for a message this deployment never sent is discarded
-- exactly as before; and a row past the window is pruned whenever the table is
-- touched at all — an attempted park, before its gate, and a drain — which is
-- what keeps a send killed between those two points from parking every foreign
-- status for ever. A deployment that stops both sending and receiving keeps
-- whatever it had; that residue is one window's traffic, not a leak.
--
-- `UNIQUE` on the pair collapses Meta's redelivery of a whole batch after a
-- non-2xx, and its upsert merges on `_observe_pricing`'s rule rather than
-- keeping the first write — two genuine callbacks can share a status.
CREATE TABLE IF NOT EXISTS whatsapp_parked_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL,
    error_code TEXT,                  -- documented numeric code only, as in sent_whatsapp
    billable INTEGER,
    pricing_model TEXT,
    pricing_category TEXT,
    pricing_type TEXT,
    parked_at TEXT NOT NULL,
    UNIQUE(message_fingerprint, status)
);
CREATE INDEX IF NOT EXISTS idx_whatsapp_parked_at
ON whatsapp_parked_status(parked_at);

-- The billable circuit breaker, persistent so it survives a restart. Under
-- `billing_policy = "free_guard"` the first authenticated status reporting
-- `billable = true` sets `billing_blocked_at` and blocks every later attempt;
-- `istota whatsapp billing-unblock` is the only way back short of switching to
-- `allow_paid`. The message id is operational evidence and is masked outside
-- private operator commands.
--
-- The seven `pairing_*` columns are the durable half of the re-pair flow: the web
-- (or the CLI's attach mode) writes a request here and the process holding the
-- Baileys bridge polls it. They are here *and* in `db._run_migrations` — this
-- CREATE is what a fresh install gets, `_add_columns` is what an upgraded
-- deployment gets, and `_add_columns` no-ops on a table that does not exist yet
-- because the migrations run before this script.
--
-- `pairing_expires_at` is stored absolute rather than derived from
-- `pairing_requested_at` plus the configured TTL at read time: derived, an
-- operator editing the TTL would move the deadline of a window already in
-- flight, and a shortened value would expire a window somebody is mid-scan on.
-- It is stamped at *request* time, so the poll's deadline arm can close a row
-- nobody ever picked up, and refreshed to the window's own deadline once a
-- window is actually open.
--
-- The QR payload is deliberately *not* here, at any width. `db_backup`
-- snapshots this database onto the Nextcloud mount, so a code live at snapshot
-- time would be captured in a durable, replicated backup of a full-account
-- credential. It travels in a 0600 relay file instead
-- (`transport/whatsapp/pairing_relay.py`).
--
-- `pairing_force` is the seventh and is the record that an operator confirmed
-- disconnecting a *working* session. The route collects that confirmation and
-- the poll is what calls the bridge, so without a column on the row the poll
-- can only ask unforced and a live-session re-pair is refused end to end. It
-- is a record of a confirmation rather than a second place to grant one: the
-- route writes 1 only where it saw both `force` and `confirm_disconnect`, and
-- nothing defaults it server-side.
CREATE TABLE IF NOT EXISTS whatsapp_runtime (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    billing_blocked_at TEXT,
    billing_message_id TEXT,
    -- 'requested' | 'servicing' | 'awaiting_sidecar' | 'awaiting_scan'
    -- | 'sidecar_absent' | 'paired' | 'expired' | 'failed'
    pairing_state TEXT,
    pairing_window_id TEXT,
    pairing_requested_by TEXT,
    pairing_requested_at TEXT,
    pairing_expires_at TEXT,
    pairing_message TEXT,
    -- 1 where the operator confirmed disconnecting a working session.
    pairing_force INTEGER,
    updated_at TEXT NOT NULL
);

-- Web chat rooms (in-app chat surface). Each room owns a per-user channel
-- token used as the task's conversation_token, so every room gets its own
-- CHANNEL.md memory and sleep-cycle treatment with no special-casing.
-- Always-on surface: there is no per-user opt-out.
-- `token` is unique per (user, token), NOT globally: a shared Talk room (one
-- Nextcloud conversation) has one handle row per participant so it surfaces in
-- each member's web room list (ISSUE-134).
CREATE TABLE IF NOT EXISTS web_chat_rooms (
    id          INTEGER PRIMARY KEY,
    user_id     TEXT NOT NULL,
    token       TEXT NOT NULL,                   -- conversation_token (channel id)
    name        TEXT NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    -- Sidebar tint: a name from `room_colors.ROOM_COLORS`, '' = none. Here and
    -- not on the canonical `rooms` registry beside model/effort/brain, because
    -- those are behavioural and deliberately room-global (one answer per room
    -- is the point), while this is presentation: a shared Talk room has one
    -- registry row across every member, so a colour there would impose one
    -- user's choice on all of them. Nothing outside the web sidebar can render
    -- a colour at all (ISSUE-433).
    color       TEXT NOT NULL DEFAULT '',
    -- 1 = show this room in the viewer's main room list although it would be
    -- hidden. Only an email thread room reads it: those sit in a collapsed
    -- "Email threads" group until listed. Per viewer, like `color`.
    listed      INTEGER NOT NULL DEFAULT 0,
    push_notifications TEXT NOT NULL DEFAULT 'default',
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, token)
);

CREATE INDEX IF NOT EXISTS idx_web_chat_rooms_user
    ON web_chat_rooms (user_id, archived, id);

-- Unsolicited (bot-delivered) messages posted into a web chat room: alerts,
-- the verbose execution log, and any notification routed to the `web` surface.
-- Unlike task-backed chat turns (in `tasks`) these have no originating user
-- prompt, so they render as a single system message merged into the transcript.
CREATE TABLE IF NOT EXISTS web_chat_messages (
    id          INTEGER PRIMARY KEY,
    user_id     TEXT NOT NULL,
    token       TEXT NOT NULL,                  -- room channel id (web_chat_rooms.token)
    role        TEXT NOT NULL DEFAULT 'system',
    title       TEXT,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_web_chat_messages_token
    ON web_chat_messages (token, id);

-- ---------------------------------------------------------------------------
-- Unified Talk / web room sync (surface-independent room registry).
--
-- A `room` is the unit of conversation, identified by its canonical
-- `conversation_token`. For a Talk-origin room that token IS the Nextcloud
-- room token; for a web-origin room it IS the web channel token — so no data
-- moves. `room_bindings` maps the canonical token to each surface's native
-- reference (only needed once a room is exposed on a surface other than its
-- origin). `messages` is the canonical, surface-neutral transcript store.
-- ---------------------------------------------------------------------------

-- Master room registry. One row per conversation, surface-independent.
CREATE TABLE IF NOT EXISTS rooms (
    token       TEXT PRIMARY KEY,          -- canonical conversation_token
    user_id     TEXT NOT NULL,
    name        TEXT,                       -- display name (room title)
    origin      TEXT NOT NULL,              -- 'talk' | 'web' — surface created on
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    archived    INTEGER NOT NULL DEFAULT 0,
    -- Standing per-room model/effort default (canonical model id + effort
    -- level). Applied to every message in the room, on any surface, by
    -- record_inbound when the message carries no inline `!model` override.
    -- NULL = inherit the instance default.
    model       TEXT,
    effort      TEXT,
    -- Standing per-room brain default (a kind: claude_code / native).
    -- NULL = inherit. Copied onto `tasks.brain` by record_inbound
    -- for a room-member surface, and resolved
    -- `tasks.brain > [brain.source_type_overrides] > [brain] kind`. Admitted
    -- only for a kind the operator listed in `[brain] room_selectable`.
    brain       TEXT,
    -- The provider `model` is an id of, for a native room (model-catalogue
    -- D22). NULL = the brain's default provider. Admin-written; copied onto
    -- `tasks.provider` by record_inbound beside `brain`.
    provider    TEXT,
    -- The namespace `model` above was resolved in, recorded by whichever writer
    -- set it (ISSUE-420). A stored fact rather than an inference from `brain`:
    -- `commands.brain_for_room` refuses a kind the operator has since dropped
    -- from `[brain] room_selectable` and resolves the alias against the lane
    -- instead, so a write made after that point leaves `brain` naming one
    -- namespace and `model` holding an id from another. Also settles the
    -- cross-surface half of ISSUE-421: this row is shared by every surface
    -- bound to the room, written against the writing surface's lane and read
    -- against the inbound one. NULL = not recorded.
    model_namespace TEXT,
    -- The group this room is linked to (multiplayer Stage 27), or NULL. A
    -- linked room's tasks carry that group's material and no other, and only
    -- while every reader is a current member (`room_scopes.task_group_ids`);
    -- the link narrows the audience rule and never widens it. Set by the host,
    -- to a group the host belongs to. No foreign key: a group is archived rather
    -- than deleted, and a link to one that is gone or archived loads nothing.
    -- db._migrate_room_group adds it.
    group_id    TEXT,
    -- Who belongs: 'room' (its own roster, a linked room included) or 'group'
    -- (the linked group's current members, governed by the group's owners).
    -- Validated by db.set_room_membership_source, one way only; any other
    -- stored value reads as 'group' (db.is_group_owned_room). The group link
    -- filters memory either way. db._migrate_group_owned_rooms adds it and
    -- converts nothing.
    membership_source TEXT NOT NULL DEFAULT 'room',
    -- Set at creation and never changed (ISSUE-892): the next ordinary turn
    -- would read the old ones as history and put them in memory through its
    -- answer. Web rooms with one member only. `tasks.incognito` is what the
    -- memory writers read. db._migrate_room_incognito adds it.
    incognito   INTEGER NOT NULL DEFAULT 0,
    -- Set when the room is an email thread minted by a stranger's first mail
    -- answered without asking (`answer_unknown_senders`), never cleared: a
    -- correspondent's turn here loads USER.md only on an explicit
    -- `correspondent_user_md = on`, whatever answering says later.
    -- db._migrate_room_answered_unknown adds it.
    answered_unknown INTEGER NOT NULL DEFAULT 0,
    -- The newest message when a person last wrote or approved an answer on this
    -- email thread: later answers count toward its limit (`db.answers_since_person`).
    person_step_id INTEGER NOT NULL DEFAULT 0,
    -- The group that runs a linked Talk or WhatsApp room its host handed over,
    -- or NULL. Counts only while it equals `group_id` (db.is_group_run_room),
    -- so another link ends it, also under a release that ignores the column.
    -- NULL on a group-owned room, where membership_source answers.
    -- db._migrate_group_run_rooms adds it and the next one.
    run_by_group TEXT,
    -- The host who offered the room to its group, until an owner accepts, or
    -- NULL. Counts only while they are still the host.
    run_offered_by TEXT
);
CREATE INDEX IF NOT EXISTS idx_rooms_user ON rooms (user_id, archived);
CREATE INDEX IF NOT EXISTS idx_rooms_group_source ON rooms (group_id, membership_source);

-- One row per group-room creation request, so a retried request returns the
-- room the first one made rather than a second room. `request_hash` is the
-- request's parameters: the same id with different ones is a conflict.
CREATE TABLE IF NOT EXISTS group_room_requests (
    group_id     TEXT NOT NULL,
    request_id   TEXT NOT NULL,
    room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    actor_id     TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (group_id, request_id)
);

-- Permanent forwarding from pre-migration tokens, including descriptors in
-- mail already sent. No room FK: the mapping must survive room deletion.
CREATE TABLE IF NOT EXISTS room_token_migration (
    old_token   TEXT PRIMARY KEY,
    new_token   TEXT NOT NULL,
    migrated_at TEXT NOT NULL
);

-- Per-user room membership (ISSUE-134). A room is shared (one token, one
-- transcript) but each participant has a membership row; web visibility is
-- resolved through this, not the single-owner `rooms.user_id`.
CREATE TABLE IF NOT EXISTS room_members (
    room_token  TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    user_id     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (room_token, user_id)
);
CREATE INDEX IF NOT EXISTS idx_room_members_user ON room_members (user_id);

-- Per-user "hide this room" tombstone. Hiding keeps the room_members row, since
-- the person still reads the room; list_member_rooms excludes a tombstoned
-- room. Cleared when they unarchive the room or join it anew.
CREATE TABLE IF NOT EXISTS room_dismissals (
    room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    user_id      TEXT NOT NULL,
    dismissed_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (room_token, user_id)
);

-- Everyone seen in a room, istota user or not (multiplayer D1). `room_members`
-- keeps its meaning — istota users who see the room in their web sidebar —
-- while this records every author and, where a surface reports one, every
-- rostered participant. `kind` is classified deterministically at write time:
-- 'principal' (an istota user who is a member), 'guest' (a human who is not)
-- or 'agent' (a bot, the bot itself included). `surface_ref` is the surface's
-- own identity: a Talk actor id (prefixed `<actorType>/` for anything but a
-- user), a web user id, an email address.
--
-- History, not a set: leaving stamps `left_at`, and coming back is a new row.
-- So "currently present" is `left_at IS NULL`, and that is the upsert key —
-- the partial unique index below, not a table constraint. A UNIQUE over
-- `joined_at` would identify nothing an upsert could name, and two joins in one
-- second would collide. The FK cascade is decorative (foreign_keys unset);
-- room deletion hand-deletes from here.
CREATE TABLE IF NOT EXISTS room_participants (
    id           INTEGER PRIMARY KEY,
    room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    surface      TEXT NOT NULL,
    surface_ref  TEXT NOT NULL,
    user_id      TEXT,
    kind         TEXT NOT NULL CHECK (kind IN ('principal', 'guest', 'agent')),
    display_name TEXT,
    joined_at    TEXT NOT NULL DEFAULT (datetime('now')),
    left_at      TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_participants_present
    ON room_participants (room_token, surface, surface_ref) WHERE left_at IS NULL;

-- One row per (room, surface) the room is exposed on.
CREATE TABLE IF NOT EXISTS room_bindings (
    room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    surface      TEXT NOT NULL,             -- 'talk' | 'web'
    surface_ref  TEXT NOT NULL,             -- Talk: Nextcloud room token; web: room_token
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    external_name TEXT,                     -- the surface's own name for the room, as last seen (ISSUE-637)
    PRIMARY KEY (room_token, surface)
);
CREATE INDEX IF NOT EXISTS idx_room_bindings_ref ON room_bindings (surface, surface_ref);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_bindings_unique_ref ON room_bindings (surface, surface_ref);

-- Canonical message store. Folds the de-facto tasks-as-history store (user +
-- assistant turns) and the bot-notification lane (role='system') into one
-- surface-neutral transcript. The FK cascade is decorative (PRAGMA
-- foreign_keys is unset) — room deletion hand-deletes from here.
CREATE TABLE IF NOT EXISTS messages (
    delivery_reference TEXT,
    id            INTEGER PRIMARY KEY,
    room_token    TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    role          TEXT NOT NULL,            -- 'user' | 'assistant' | 'system'
    body          TEXT NOT NULL,            -- markdown/plaintext (final answer text)
    title         TEXT,                     -- system msgs only (heading), else NULL
    task_id       INTEGER,                  -- turn's task; NULL for system msgs
    origin_surface TEXT NOT NULL,           -- surface the message was authored on
    external_ids  TEXT,                     -- JSON {surface: external_id} mirror ledger
    -- JSON [display_name] for a turn that carried files. Display-only, and
    -- deliberately duplicated off `tasks.attachments` (which holds paths):
    -- retention GCs the task row, and the transcript has to keep showing that
    -- a file was part of the turn.
    attachments   TEXT,
    -- JSON [workspace_path | null], positional against `attachments`, so a
    -- chip can link at the session-scoped /chat/files endpoint. Stored beside
    -- the names for the same reason: the host paths live on the `tasks` row
    -- retention deletes. A null entry = not servable (another user's file, or
    -- one outside a workspace) → the chip stays inert.
    attachment_paths TEXT,
    -- Client-minted identity for a send, carried by every attempt at it, so a
    -- retry of a request the server accepted but never got to report resolves
    -- to the first turn instead of creating a second. Web only; NULL for every
    -- other surface and for any client predating it. An empty string is
    -- coerced to NULL on the way in — it is a valid unique key, and would
    -- collapse a room's whole history onto its first send.
    client_msg_id TEXT,
    -- The message this one replies to, as a canonical id in this same table.
    -- Deliberately no foreign key: keeping a dangling id is what lets a reply
    -- to a hard-deleted message render "Original message deleted" instead of
    -- silently becoming an ordinary message. Duplicated off
    -- `tasks.reply_to_message_id` for the same reason `attachments` is —
    -- retention GCs the task row while the transcript must keep rendering the
    -- turn as a reply.
    reply_to_message_id INTEGER,
    -- Who wrote this row. A room bound to several surfaces is multi-human by
    -- construction, so a transcript with no author has to guess, and guessing
    -- "the reader" is wrong for every co-member and every external sender.
    --
    -- Two columns rather than one, because "a known istota user" and "an
    -- arbitrary external label" are different kinds of thing and only the
    -- second needs sanitizing. Collapsing them into one string would move that
    -- decision to every reader and lose the single write-point boundary.
    --
    -- Exactly one is set, or neither — by convention, not by a CHECK, since
    -- SQLite would make adding the constraint later a table rebuild. Readers
    -- therefore need a tiebreak, and **the label wins**: if a writer ever set
    -- both, the label is the external sender and preferring the user id would
    -- render a stranger's mail as the account it was routed to, which is the
    -- exact defect these columns exist to end. Break the tie toward the more
    -- cautious answer.
    author_user_id TEXT,   -- an istota user id, when the writer is one
    -- An external sender, already sanitized on the way in — an email addr-spec
    -- (`db.external_email_sender`), the fixed unattributed sentinel, or a room
    -- guest's flattened display name (`transport.participants.guest_label`),
    -- never raw surface text. Readers render it as-is.
    author_label   TEXT,
    -- The `room_participants` row that wrote this turn. Set on every user row
    -- `record_inbound` stores on a room surface (not yet on the `!steer`,
    -- `!retry` and confirmation-exchange rows); NULL for assistant and system
    -- rows, for an email
    -- turn mirrored into a room (email joins a room's transcript without
    -- joining the room), and for rows older than the table the backfill could
    -- not attribute. A guest turn has this and no `author_user_id`.
    author_participant_id INTEGER,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    -- A private reply: the canonical token of the shared room this row in a
    -- member's own private room is about (ISSUE-608). NULL on every other row.
    -- A reply to a tagged row is linked to that room (`tasks.about_room_token`).
    -- No index: read by primary key.
    about_room_token TEXT,
    -- A mail the bot sent into an email thread room (ISSUE-612), as JSON:
    -- `to`, `cc`, `subject`, `state` (sent, held, failed, discarded),
    -- `draft_id` while it is or was a held draft, and `body` only where the
    -- mailed text differs from this row's. NULL on every other row.
    outgoing_mail TEXT,
    -- A mail that came into an email thread room or the private email room, as
    -- JSON (`inbound.received_mail_meta`): from, to, cc, date, subject,
    -- message_id, in_reply_to, attachments, sender_check, trusted. Written once
    -- at intake; never Bcc. NULL on every other row.
    received_mail TEXT,
    -- An email note's parts, JSON: header, outcome, remark (ISSUE-644). The
    -- body stays the whole note for the push surfaces. NULL on every other row.
    email_note TEXT,
    -- The location share cards an answer carries, as a JSON array of projected
    -- observations (`location.sharing.attach_location_cards`). Written in the
    -- row's own INSERT, since the room stream's cursor is `messages.id` and a
    -- later UPDATE would never stream. NULL on every other row.
    location_shares TEXT,
    -- The task a `!steer` note was sent to. `task_id` stays NULL on that row,
    -- since `idx_messages_ext` keeps the task's user slot for its question.
    -- NULL on every other row, and on an older note that matches more than one.
    steered_task_id INTEGER,
    -- What the turn's task asked its user to approve and how each question
    -- closed, as JSON (`rooms.approval_records`). Written as retention deletes
    -- the task, which is the record's home until then. On the answer, on the
    -- user's message where a question closed with no answer, or on the private
    -- row that previewed it. NULL on every other row.
    approval TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    body, title,
    content='messages', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN
    INSERT INTO messages_fts(rowid, body, title) VALUES (new.id, new.body, new.title);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, title) VALUES ('delete', old.id, old.body, old.title);
END;
CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE OF body, title ON messages BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, body, title) VALUES ('delete', old.id, old.body, old.title);
    INSERT INTO messages_fts(rowid, body, title) VALUES (new.id, new.body, new.title);
END;

-- No index on either author column: they are projected, never filtered.
CREATE INDEX IF NOT EXISTS idx_messages_room ON messages (room_token, id);
-- Partial, so the rows carrying no key are unconstrained. Keyed on different
-- columns from idx_messages_ext below, so the two never interact.
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_client_msg
    ON messages (room_token, client_msg_id)
    WHERE client_msg_id IS NOT NULL;
-- One user row + one assistant row per turn share a task_id; the partial index
-- enforces that and excludes system rows (task_id IS NULL). Keyed on
-- (room_token, role, task_id) — NOT origin_surface — so it actually backstops
-- the app-level idempotency guards (store_turn_message / record_inbound), which
-- dedupe on those three columns. Including origin_surface here would let two
-- rows for the same turn with differing surfaces both slip past.
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_ext
    ON messages (room_token, role, task_id)
    WHERE task_id IS NOT NULL;
-- idx_messages_ext leads on room_token, so it can't serve a lookup by task_id
-- alone. `cleanup_old_processed_emails` needs exactly that: "does the
-- transcript still reference this task?", per candidate row.
CREATE INDEX IF NOT EXISTS idx_messages_task_id
    ON messages (task_id)
    WHERE task_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_messages_steered_task
    ON messages (steered_task_id)
    WHERE steered_task_id IS NOT NULL;

-- Per-surface read cursors (an unread badge in web isn't cleared by reading
-- on the phone). Talk read state is owned by Nextcloud and not synced back.
CREATE TABLE IF NOT EXISTS room_read_state (
    room_token  TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    surface     TEXT NOT NULL,
    user_id     TEXT NOT NULL DEFAULT '',
    last_read_message_id INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (room_token, surface, user_id)
);

-- Per-user message bookmarks ("stars", web UI). Rooms are shared, so stars
-- are keyed per (message, user) — one member's star never shows for another.
-- FK cascade decorative; delete_web_chat_room hand-deletes matching rows.
CREATE TABLE IF NOT EXISTS message_stars (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    starred_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (message_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_message_stars_user
    ON message_stars (user_id, message_id);

-- Deletion ledger for per-message delete. A message delete is HARD — the
-- `messages` row is gone — so the room stream, which tails `messages.id >
-- cursor`, has nothing left to carry the news to another open tab. This table
-- is that carrier: its own monotonic id is a second stream cursor, and a client
-- resumes from it exactly as it resumes from the message cursor.
--
-- Deliberately NOT a tombstone on `messages`: every read path would then have
-- to filter it, and a soft-deleted row still occupies its slot in the
-- (room_token, role, task_id) unique index, so a re-run of the same turn would
-- collide with a message the user believes they removed.
--
-- `room_token` is retained (rather than joined back through the vanished
-- message) so the frame can be scoped to the rooms a caller may see.
CREATE TABLE IF NOT EXISTS message_deletions (
    id          INTEGER PRIMARY KEY,
    message_id  INTEGER NOT NULL,
    room_token  TEXT NOT NULL,
    deleted_by  TEXT NOT NULL DEFAULT '',
    deleted_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- The highest id `messages` and `message_deletions` have each ever issued
-- (ISSUE-1162). Both ids are stream cursors, and without AUTOINCREMENT SQLite
-- hands a deleted newest row's id to the next insert, which no reader past it
-- would ever see. The insert paths take the next id from here
-- (`db._NEXT_MESSAGE_ID`); the triggers keep it current for any writer that
-- does not. `db._migrate_id_high_water` carries the same DDL.
CREATE TABLE IF NOT EXISTS id_high_water (
    name    TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS messages_id_high_water AFTER INSERT ON messages
BEGIN UPDATE id_high_water SET last_id = new.id WHERE name = 'messages' AND last_id < new.id; END;
CREATE TRIGGER IF NOT EXISTS message_deletions_id_high_water AFTER INSERT ON message_deletions
BEGIN UPDATE id_high_water SET last_id = new.id WHERE name = 'message_deletions' AND last_id < new.id; END;
INSERT OR IGNORE INTO id_high_water (name, last_id) SELECT 'messages', COALESCE(MAX(id), 0) FROM messages;
INSERT OR IGNORE INTO id_high_water (name, last_id) SELECT 'message_deletions', COALESCE(MAX(id), 0) FROM message_deletions;

-- Which database this is: a random id stamped once, when init first runs on
-- the file (ISSUE-1144). The backup records it beside each snapshot and
-- quarantines a framework snapshot whose id differs from the last good one,
-- which is how a database recreated over a lost one is told from the real
-- one once rows have been written to it. A restore stamps and records the id
-- it puts in place. `db.CREATION_ID_DDL` carries the same DDL.
CREATE TABLE IF NOT EXISTS db_creation (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    creation_id TEXT NOT NULL,
    stamped_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
INSERT OR IGNORE INTO db_creation (id, creation_id) VALUES (1, lower(hex(randomblob(16))));

-- One row per room that has ever needed one: who hosts it and how it treats
-- guests (multiplayer Stage 11, D2/D9/D11/D14). Made by
-- `room_policy.ensure_policy` the first time a room is shared or a guest
-- writes in it, never backfilled. `host_user_id` is the room's creator, or its
-- first member when the creator has gone; NULL means the host left and the
-- room is record-only until a principal claims it with `!room host`. It is
-- nullable for that reason, where the umbrella spec's sketch said NOT NULL.
-- `guest_reply` defaults per surface at creation (Talk and web `direct`,
-- WhatsApp and email `held`); the column default is the conservative one.
-- The veto (Stage 20, D8/D12): `vetoed_at` set means the room is switched off
-- and records nothing. `vetoed_by` is its first vetoer, NULL when the bot was
-- switched off by being removed from a WhatsApp group; `veto_on_by` is the
-- member who asked to switch it back on before every vetoer agreed; everyone
-- who switched it off is in `room_vetoes`. `announced_at` is when the bot
-- announced itself to the room's guests. `audience_told` is whom a group-run
-- room was last told keep the group's material out, as JSON: the group's id and
-- the people as `db.audience_persons` spells them. There is no switch to stop
-- recording guests: D1 needs every turn, and a room that is off records
-- nothing (D12). The FK
-- cascade is decorative (foreign_keys unset); room deletion hand-deletes from
-- here. Kept equal to `db._ROOM_POLICY_DDL` by tests/test_room_policy.py.
CREATE TABLE IF NOT EXISTS room_policy (
    room_token   TEXT PRIMARY KEY REFERENCES rooms(token) ON DELETE CASCADE,
    host_user_id TEXT,
    speech_mode  TEXT,
    guest_reply  TEXT NOT NULL DEFAULT 'held'
                 CHECK (guest_reply IN ('off', 'held', 'direct')),
    vetoed_by    INTEGER REFERENCES room_participants(id),
    max_bot_turns_without_human INTEGER NOT NULL DEFAULT 3,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    vetoed_at    TEXT,
    veto_on_by   TEXT,
    announced_at TEXT,
    disposition  TEXT,
    audience_told TEXT
);

-- Everyone who switched the bot off in a room (Stage 20, D12), one row per
-- person spelled as `db.audience_persons` spells them (`u:<user>` or
-- `<surface>:<ref>`), so a vetoer who left and came back is still the same
-- vetoer. `agreed_at` is their own `!<bot> on`. Emptied when the room is
-- switched back on. Kept equal to `db._ROOM_VETOES_DDL` by
-- tests/test_room_veto.py.
CREATE TABLE IF NOT EXISTS room_vetoes (
    room_token     TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    person         TEXT NOT NULL,
    participant_id INTEGER REFERENCES room_participants(id),
    vetoed_at      TEXT NOT NULL DEFAULT (datetime('now')),
    agreed_at      TEXT,
    PRIMARY KEY (room_token, person)
);

-- Notices owed to a room's Talk conversation and WhatsApp group: a veto reply,
-- written by a process that cannot post there itself (the web app holds no
-- WhatsApp bridge), or why the room does not get its group's notes, written in
-- the turn's own transaction. Posted by the scheduler's `room-notices` gate, or
-- by the worker about to answer in the room. `posted_at` is
-- stamped before the post: at most once. Kept equal to
-- `db._ROOM_NOTICES_DDL` by tests/test_room_veto.py.
CREATE TABLE IF NOT EXISTS room_notices (
    id         INTEGER PRIMARY KEY,
    room_token TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    body       TEXT NOT NULL,
    reference  TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    posted_at  TEXT
);

-- Joins (multiplayer Stage 14, D3). A row with `epoch > 0` records that the
-- room's audience grew, and who joined (`person`, spelled as
-- `db.room_is_shared` counts humans: `u:<user>` or `<surface>:<ref>`). The
-- number versions the audience for a location share. It hides nothing: the bot
-- uses a room's whole history whoever joined since (#1395). The `after_*`
-- columns held the boundary earlier releases read and are unused. A row with
-- `epoch = 0` is not a join: it records that a surface's audience has been
-- observed once (`reason = 'baseline:<surface>'`), since the first roster a
-- room is seen with is its founders.
-- Never backfilled. The FK cascade is decorative; room deletion hand-deletes.
-- Kept equal to `db._ROOM_EPOCHS_DDL` by tests/test_audience_epochs.py.
CREATE TABLE IF NOT EXISTS room_epochs (
    id                    INTEGER PRIMARY KEY,
    room_token            TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    epoch                 INTEGER NOT NULL,
    started_at            TEXT NOT NULL DEFAULT (datetime('now')),
    reason                TEXT NOT NULL,
    person                TEXT,
    after_message_id      INTEGER NOT NULL DEFAULT 0,
    after_task_id         INTEGER NOT NULL DEFAULT 0,
    after_talk_message_id INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_epochs_epoch
    ON room_epochs (room_token, epoch) WHERE epoch > 0;
CREATE UNIQUE INDEX IF NOT EXISTS idx_room_epochs_baseline
    ON room_epochs (room_token, reason) WHERE epoch = 0;

-- The speech gate's audit trail: one row per decision about whether the bot
-- replies to an inbound turn. An operator-facing tuning log, not a second
-- transcript: `message_id` points at the turn rather than copying its body,
-- and `reason` is the classifier's own bounded one-liner. Pruned by age on the
-- scheduler's cleanup tick (`[speech_gate] decision_retention_days`).
CREATE TABLE IF NOT EXISTS speech_gate_decisions (
    id         INTEGER PRIMARY KEY,
    room_token TEXT NOT NULL,
    surface    TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    message_id INTEGER,
    spoke      INTEGER NOT NULL,
    -- 'agent_author'|'host_lost'|'guest_command'|'guest_reply_off'|'loop_cap'|'not_multi_human'|'addressed'|'mode_off'|'mode_mention'|'classifier'|'follow_up'|'failed',
    -- plus two rows written after the fact against an earlier row's
    -- `message_id`: 'agent_declined' (the agent answered `NO_ACTION:` on a
    -- declinable turn, #675) and 'probable_miss' (a member nudged the bot
    -- soon after a turn it skipped or declined, #656)
    rung       TEXT NOT NULL,
    reason     TEXT,
    model      TEXT,
    latency_ms INTEGER,
    -- 'reserved'|'friendly': `[speech_gate] disposition` when the row was written
    disposition TEXT,
    -- 'reply'|'ack' on a turn the bot answers, NULL otherwise
    kind       TEXT,
    -- On an ack only: 1 answered with a reaction and no task, 0 the reaction
    -- failed and the held task replied; NULL when no reaction was tried
    reacted    INTEGER,
    -- On an ack only: 'thanks'|'agreement'|'funny'|'celebration'|'default',
    -- the classifier's reading, which picks the reaction list
    ack_type   TEXT,
    -- The emoji sent, when `reacted` is 1; NULL otherwise
    reaction   TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_speech_gate_room ON speech_gate_decisions (room_token, id);
CREATE INDEX IF NOT EXISTS idx_speech_gate_created ON speech_gate_decisions (created_at);
-- The room card's reply-kind lookup goes from a task's message to its decision.
CREATE INDEX IF NOT EXISTS idx_speech_gate_message ON speech_gate_decisions (message_id);

-- One row per reply the reply classifier read (`rooms.offers`): an answer to a
-- held draft's notice on Talk or WhatsApp, or to a parked question on Talk,
-- WhatsApp or SMS (#1333). `message_ref` is the surface's message id, never
-- text. Pruned by age on the scheduler's cleanup tick
-- (`[email] draft_reply_decision_retention_days`).
CREATE TABLE IF NOT EXISTS draft_answer_decisions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    user_id TEXT NOT NULL,
    room_token TEXT NOT NULL,
    surface TEXT NOT NULL,
    message_ref TEXT,
    -- 'exact'|'classifier'|'failed'|'ambiguous'|'stale' ('collision' before #1333)
    rung TEXT NOT NULL,
    -- 'approve'|'decline'|'other' ('discard' before #1333)
    answer TEXT NOT NULL,
    draft_id INTEGER,
    model TEXT,
    latency_ms INTEGER,
    -- 'draft'|'confirmation'|'both'; NULL when the offer closed first
    offer_kind TEXT DEFAULT 'draft',
    -- The parked question answered, when there was one
    task_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_draft_answer_decisions_created ON draft_answer_decisions(created_at);

-- One-time data-migration ledger (markered, so heavy backfills run once).
CREATE TABLE IF NOT EXISTS _migration_state (
    name        TEXT PRIMARY KEY,
    applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- User-scoped Nextcloud OAuth pair (post-as-user Talk mirroring + read-state
-- sync). Encrypted with the *web-only* ISTOTA_WEB_TOKEN_KEY — not the shared
-- ISTOTA_SECRET_KEY — so only the web process can decrypt. expires_at is
-- plaintext ISO UTC so refresh checks don't need a decrypt.
CREATE TABLE IF NOT EXISTS web_user_tokens (
    user_id       TEXT PRIMARY KEY,
    access_token  TEXT NOT NULL,            -- Fernet ciphertext (web key)
    refresh_token TEXT NOT NULL,            -- Fernet ciphertext (web key)
    expires_at    TEXT NOT NULL,            -- ISO 8601 UTC, plaintext
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Mid-flight steering messages (`!steer`). A control channel from the poller /
-- web-POST process into a running worker, like cancellation — but ordered,
-- multi-valued, and consumable, so it gets a table rather than a boolean column.
-- The running (steering-capable) brain drains `pending` rows at its next loop
-- boundary and appends each as a user turn. `dropped` marks steers still pending
-- when the task terminated/suspended (visible in audit, never leaked to a later
-- task).
CREATE TABLE IF NOT EXISTS task_steers (
    id           INTEGER PRIMARY KEY,
    task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    seq          INTEGER NOT NULL,          -- per-task monotonic, ordering
    text         TEXT NOT NULL,             -- the steering user message
    user_id      TEXT NOT NULL,             -- who steered (audit)
    source       TEXT NOT NULL,             -- 'talk' | 'web' | 'cli' (provenance)
    status       TEXT NOT NULL DEFAULT 'pending',  -- 'pending' | 'consumed' | 'dropped'
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    consumed_at  TEXT,
    UNIQUE (task_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_task_steers_pending
    ON task_steers (task_id, status, seq);

-- Per-task budget for `istota-skill code_review run`. A loop that re-reviews
-- its own diff spends the operator's money one model round at a time, so the
-- count is capped per task.
--
-- In the framework database rather than a file under the task's temp dir on
-- purpose: `ISTOTA_DEFERRED_DIR` is bound read-write into the sandbox, so a
-- loop that reached a file-backed cap could delete the counter and carry on.
-- The CLI runs host-side with `ISTOTA_DB_PATH` (a proxy-only var the model
-- never holds) and the framework DB is masked out of the sandbox entirely.
--
-- A round is one `code_review run` that reached the model at all: a run refused
-- by a guard or short-circuited by the availability breaker is free, and the
-- retry half of a malformed-output round belongs to the round that provoked it
-- rather than counting again. A round that paid for calls and got nothing back
-- still counts, or a reviewer answering in prose would loop unbounded past a
-- cap that never moved. One round is up to four model invocations (two agents,
-- each with one retry).
--
-- At the cap the review degrades to `skipped` rather than erroring, so a task
-- that has already finished its work is not stopped from landing it by the loop
-- guard. The FK below is decorative — `PRAGMA foreign_keys` is not enabled on
-- these connections, matching every other FK in this schema.
CREATE TABLE IF NOT EXISTS code_review_calls (
    task_id    INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    calls      INTEGER NOT NULL DEFAULT 0,   -- rounds charged, parsed or not
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (task_id)
);

-- One row per brain attempt, task-bound or not.
--
-- Deliberately NOT foreign-keyed to tasks: `cleanup_old_tasks` deletes tasks at
-- `scheduler.task_retention_days` (7) and this record must outlive that, at
-- `scheduler.usage_retention_days` (180). `task_id` dangles afterwards, and is
-- NULL for the daemon's model calls that have no task at all (sleep cycle,
-- shared briefing blocks, health OCR, code review) — see `origin`. The
-- denormalized identity columns keep every row self-sufficient, so no aggregate
-- ever joins `tasks`. `tasks.id` is AUTOINCREMENT, so a dangling `task_id` can
-- never be reassigned to a different task.
--
-- Every date comparison against this table uses the ISO-Z format below, NOT the
-- `datetime('now')` idiom `cleanup_old_tasks` uses: ' ' (0x20) sorts below 'T'
-- (0x54), so mixing the two silently drops boundary-day rows instead of raising.
CREATE TABLE IF NOT EXISTS task_usage (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                INTEGER,          -- NULL for non-task calls; may dangle
    attempt_seq            INTEGER NOT NULL DEFAULT 1,
    origin                 TEXT NOT NULL DEFAULT 'task',
    created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    user_id                TEXT NOT NULL,
    source_type            TEXT NOT NULL DEFAULT '',  -- '' for non-task rows
    brain_kind             TEXT NOT NULL,
    is_fallback            INTEGER NOT NULL DEFAULT 0,
    model                  TEXT NOT NULL DEFAULT '',  -- largest cost share
    effort                 TEXT NOT NULL DEFAULT '',
    stop_reason            TEXT NOT NULL DEFAULT '',
    success                INTEGER NOT NULL DEFAULT 0,

    -- Token totals. Valid only when has_totals = 1; a run killed before the
    -- result frame has real context columns and meaningless zeroes here, so
    -- EVERY token aggregate must filter on has_totals.
    has_totals             INTEGER NOT NULL DEFAULT 0,
    totals_source          TEXT NOT NULL DEFAULT 'unknown',  -- model_usage|derived
    billed_input_tokens    INTEGER NOT NULL DEFAULT 0,
    output_tokens          INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens      INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens     INTEGER NOT NULL DEFAULT 0,

    cost_usd               REAL NOT NULL DEFAULT 0.0,
    cost_basis             TEXT NOT NULL DEFAULT 'unknown',  -- api|subscription|estimated|unknown

    turns                  INTEGER NOT NULL DEFAULT 0,
    model_requests         INTEGER NOT NULL DEFAULT 0,
    subagent_requests      INTEGER NOT NULL DEFAULT 0,
    compacted_requests     INTEGER NOT NULL DEFAULT 0,

    -- NULL, never 0, when unmeasured (native brain, non-streaming run, or a run
    -- with no message_delta). SQL AVG skips NULL, which is exactly what the
    -- context averages need — a zero would halve a mixed-brain mean.
    initial_context_tokens INTEGER,
    peak_context_tokens    INTEGER,
    context_window         INTEGER,

    duration_ms            INTEGER NOT NULL DEFAULT 0,
    duration_api_ms        INTEGER NOT NULL DEFAULT 0,
    service_tier           TEXT NOT NULL DEFAULT '',
    session_id             TEXT NOT NULL DEFAULT '',

    rate_limit_type        TEXT,
    rate_limit_status      TEXT,
    rate_limit_resets_at   INTEGER,
    assignment_id          INTEGER           -- a wake's assignment; outlives the task row
);

CREATE INDEX IF NOT EXISTS idx_task_usage_created ON task_usage(created_at);
CREATE INDEX IF NOT EXISTS idx_task_usage_user    ON task_usage(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_task_usage_task    ON task_usage(task_id);
CREATE INDEX IF NOT EXISTS idx_task_usage_origin  ON task_usage(origin, created_at);
CREATE INDEX IF NOT EXISTS idx_task_usage_assignment ON task_usage(assignment_id);
-- Partial: non-task rows all carry task_id NULL and must not collide.
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_usage_attempt
    ON task_usage(task_id, attempt_seq) WHERE task_id IS NOT NULL;

-- Per-model split. The FK is documentation only: istota never sets
-- PRAGMA foreign_keys=ON, so `prune_old_usage` deletes children explicitly,
-- parents second, on one connection.
CREATE TABLE IF NOT EXISTS task_usage_models (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    task_usage_id       INTEGER NOT NULL REFERENCES task_usage(id) ON DELETE CASCADE,
    model               TEXT NOT NULL,
    billed_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens       INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens   INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens  INTEGER NOT NULL DEFAULT 0,
    cost_usd            REAL    NOT NULL DEFAULT 0.0,
    context_window      INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_task_usage_models_parent ON task_usage_models(task_usage_id);
CREATE INDEX IF NOT EXISTS idx_task_usage_models_model  ON task_usage_models(model);

-- Where a task sent something, one row per task, path and destination, added to by
-- each attempt (`outbound/store.py`). Kept for `scheduler.traffic_retention_days`
-- (90), so like `task_usage` it names its user itself and dates are ISO-Z. Holds
-- no path, query, subject or body.
CREATE TABLE IF NOT EXISTS task_traffic (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,          -- no foreign key: rows outlive tasks
    user_id TEXT NOT NULL,
    source_type TEXT NOT NULL,
    job_name TEXT,
    path TEXT NOT NULL,                -- a key of outbound.paths.PATHS
    -- host, host:port, a mail address, who received a share (outbound/recipients.py),
    -- or '*' with a note
    destination TEXT NOT NULL,
    named_by TEXT,                     -- user | content | model, NULL when not known
    read_first TEXT NOT NULL DEFAULT '[]', -- JSON: kinds of outside content read before
    count INTEGER NOT NULL DEFAULT 0,
    composed INTEGER NOT NULL DEFAULT 0,
    would_stop INTEGER NOT NULL DEFAULT 0,
    checks TEXT NOT NULL DEFAULT '{}', -- JSON: check -> how many URLs failed it
    bytes_sent INTEGER,                -- NULL where the path cannot count, never 0
    bytes_received INTEGER,
    refusals INTEGER NOT NULL DEFAULT 0,
    other_keys INTEGER NOT NULL DEFAULT 0,
    held INTEGER NOT NULL DEFAULT 0,   -- URLs that failed a check: the user was asked
    stopped INTEGER NOT NULL DEFAULT 0, -- nobody could be asked
    cleared INTEGER NOT NULL DEFAULT 0, -- the classifier let it through
    blocked INTEGER NOT NULL DEFAULT 0, -- of `refusals`: an admin blocked the site
    unlisted INTEGER NOT NULL DEFAULT 0, -- of `refusals`: not on the task's list
    note TEXT,                         -- cut | incomplete
    first_seen TEXT NOT NULL,          -- ISO-Z
    last_seen TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_task_traffic_row
    ON task_traffic (task_id, path, destination, COALESCE(note, ''));
CREATE INDEX IF NOT EXISTS idx_task_traffic_seen ON task_traffic (last_seen);
CREATE INDEX IF NOT EXISTS idx_task_traffic_dest ON task_traffic (user_id, destination);

-- What the fixed rules found in those rows, and what an admin made of it. An open
-- one is kept whatever its age. One with a `closed_at` was closed as real, and
-- happened again.
CREATE TABLE IF NOT EXISTS traffic_findings (
    id INTEGER PRIMARY KEY,
    rule TEXT NOT NULL,
    user_id TEXT NOT NULL,
    path TEXT NOT NULL,                -- '*' for refusal_burst
    destination TEXT NOT NULL,         -- '*' for rules 3 and 4
    task_ids TEXT NOT NULL,            -- JSON, the newest 20, the newest first
    hits INTEGER NOT NULL DEFAULT 1,
    evidence TEXT NOT NULL,            -- JSON: the numbers the rule looked at, newest hit
    state TEXT NOT NULL DEFAULT 'open', -- open | expected | real
    reason TEXT,
    closed_by TEXT,
    closed_at TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_traffic_findings_live
    ON traffic_findings (rule, user_id, path, destination) WHERE state != 'expected';
CREATE INDEX IF NOT EXISTS idx_traffic_findings_dest ON traffic_findings (user_id, destination);

-- Copies of transcripts that a finding keeps, for as long as it keeps the task
-- (`outbound/evidence.py`). The files are in `traffic-evidence/<user>/` beside the
-- database, and no backup holds them.
CREATE TABLE IF NOT EXISTS traffic_evidence (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL,
    user_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    format TEXT NOT NULL,              -- native | claude_code
    source TEXT NOT NULL,              -- the name of the file it was copied from
    file TEXT NOT NULL,                -- its name under traffic-evidence/<user>/
    bytes INTEGER NOT NULL,
    left_out INTEGER NOT NULL DEFAULT 0, -- bytes cut from the middle
    created_at TEXT NOT NULL,          -- ISO-Z
    UNIQUE (task_id, source)
);

-- The scheduled reviews of those rows (`outbound/review.py`). A row is written as failed
-- before the model is asked, so one that died is not run again at once. No user and no
-- destination, except in what the model wrote about a finding.
CREATE TABLE IF NOT EXISTS traffic_reviews (
    id INTEGER PRIMARY KEY,
    state TEXT NOT NULL,               -- done | failed
    failure TEXT,                      -- call_failed | unreadable, NULL when it did not end
    period_from TEXT NOT NULL,         -- ISO-Z, as the other two
    period_to TEXT NOT NULL,
    figures TEXT NOT NULL,             -- JSON, computed by code
    comments TEXT NOT NULL DEFAULT '[]', -- JSON: [{"finding_id", "text"}]
    dropped INTEGER NOT NULL DEFAULT 0, -- entries of the answer that did not count
    model TEXT,                        -- NULL when none was asked
    created_at TEXT NOT NULL
);

-- The notification inbox: what is currently waiting on a user.
--
-- Distinct from `src/istota/notifications/delivery.py`, which is *delivery*. This table
-- is the durable open set behind the bell; raising a notification writes a row
-- here and, separately, fans out through the delivery layer. A user with no
-- alerts channel loses nothing, because the bell is always there.
--
-- `title` / `body` are fallback text, not the authoritative render: a row whose
-- source has been unregistered still renders something, and the delivery
-- fan-out needs text without loading a resolver. The rich render comes from
-- `params` through the source's resolver at read time.
CREATE TABLE IF NOT EXISTS notifications (
    push_pending INTEGER NOT NULL DEFAULT 0,
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           TEXT NOT NULL,
    source            TEXT NOT NULL,      -- registered producer id
    dedup_key         TEXT NOT NULL,      -- stable identity of the thing being notified about
    object_type       TEXT,               -- 'task', 'draft', 'scheduled_job', 'health_panel', 'secret'
    object_id         TEXT,               -- opaque to the store; validated by the resolver
    severity          TEXT NOT NULL DEFAULT 'info',    -- info | success | warning | danger
    actionable        INTEGER NOT NULL DEFAULT 0,
    title             TEXT NOT NULL,
    body              TEXT NOT NULL DEFAULT '',
    params            TEXT NOT NULL DEFAULT '{}',      -- JSON, owned by the source
    link              TEXT,                            -- in-app route; validated on read
    room_token        TEXT,                            -- provenance only
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- Set only when a send actually reached a destination. `send_notification`
    -- returns False when none is configured, and suppressing a re-delivery on
    -- the strength of a send that reached nobody is the exact failure the inbox
    -- exists to fix.
    last_delivered_at TEXT,
    occurrences       INTEGER NOT NULL DEFAULT 1,
    seen_at           TEXT,
    state             TEXT NOT NULL DEFAULT 'open',    -- open | resolved | dismissed | stale
    resolved_at       TEXT,
    resolved_by       TEXT,                            -- 'web' | 'talk' | 'email' | 'cli' | 'system'
    UNIQUE (user_id, source, dedup_key)
);

-- Ordering is `updated_at DESC`, not `created_at DESC`. A reopen preserves
-- `created_at` and refreshes `updated_at`; under `created_at` ordering an old
-- row reopened today would deliver a push, bump the badge and sort below fifty
-- newer rows — unreachable in the panel, and never seen means never closed for
-- an auto-resolving source.
CREATE INDEX IF NOT EXISTS idx_notifications_user_state
    ON notifications (user_id, state, updated_at DESC);
-- Leads with `user_id`, and so does `resolve_by_object`. Panel ids come from
-- the per-user health module DB, where every user has a panel `12`, so a close
-- path keyed on (source, object_type, object_id) alone would resolve every
-- other user's row when one user confirms theirs.
CREATE INDEX IF NOT EXISTS idx_notifications_object
    ON notifications (user_id, source, object_type, object_id);

-- ---------------------------------------------------------------------------
-- Profile pictures
-- ---------------------------------------------------------------------------

-- One row per (user, source). The row set is the precedence chain: a user may
-- hold an uploaded avatar and an imported one at the same time, and removing
-- the upload reveals the import rather than leaving nothing behind.
--
-- The bytes live here rather than in the workspace. Health's uploads_dir is the
-- precedent for user *documents*, which are large, kept verbatim and served
-- rarely; an avatar is ~10 KB, disposable, regenerable and requested on every
-- page load. `Config.workspace_root` also returns None on an rclone deployment,
-- so a file-backed avatar would be unavailable on exactly the deployments with
-- no other place to put it.
--
-- No indexes. The primary key covers every per-user read, and all but one read
-- names a user; the exception is the import job's ETag lookup, which filters on
-- `source` alone and so scans, once per import tick, bounded by the user count.
CREATE TABLE IF NOT EXISTS user_avatars (
    user_id      TEXT NOT NULL,
    source       TEXT NOT NULL,                        -- 'upload' | 'nextcloud'
    mime         TEXT NOT NULL DEFAULT 'image/webp',
    -- sha256 hex of `image`, so it identifies what is *served* rather than what
    -- was sent. The ETag and the cache-busting `?v` both carry it. '' when
    -- image IS NULL.
    content_hash TEXT NOT NULL DEFAULT '',
    -- Normalized 192x192 WebP, or NULL. A NULL image is not an avatar: it is
    -- the negative result of an import probe ("this user has no custom
    -- Nextcloud avatar"), kept so the job can send If-None-Match and stop
    -- re-downloading a generated placeholder every tick. Every read of the
    -- chain filters `image IS NOT NULL`.
    image        BLOB,
    remote_etag  TEXT NOT NULL DEFAULT '',             -- ETag the probe last saw; '' for an upload
    checked_at   TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, source)
);

-- The deployment's bot icon. One row, or none — distinct from the bot's
-- Nextcloud Talk avatar, which an app password cannot set.
CREATE TABLE IF NOT EXISTS bot_avatar (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    mime         TEXT NOT NULL DEFAULT 'image/webp',
    content_hash TEXT NOT NULL,
    image        BLOB NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Durable WhatsApp skill requests and relays
CREATE TABLE IF NOT EXISTS whatsapp_skill_requests (
    id TEXT PRIMARY KEY,
    requester_user_id TEXT NOT NULL,
    origin_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    request_key TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('self_send', 'relay_question', 'side_whisper', 'room_post', 'purchase', 'recovery_fill', 'location_share', 'assignment_activation', 'secret_link', 'outbound_url')),
    recipient_user_id TEXT NOT NULL,
    relay_id TEXT UNIQUE,
    text TEXT,
    content_hash TEXT NOT NULL,
    service_body TEXT,
    service_hash TEXT NOT NULL,
    template_body TEXT,
    template_hash TEXT,
    preview TEXT,
    preview_digest TEXT,
    provider TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held','approved','queued','sending','sent','uncertain','failed','cancelled','expired')),
    approved_at TEXT,
    approved_digest TEXT,
    queue_deadline TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at TEXT,
    content_cleared_at TEXT,
    error_code TEXT,
    -- JSON: the private conversation a held request was asked from, and where
    -- a side_whisper (a whisper; the stored kind name is historical) or
    -- room_post goes. A relay question keeps both on its
    -- message_relays row instead.
    origin TEXT,
    destination TEXT,
    UNIQUE (requester_user_id, origin_task_id, request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_request_held_task
ON whatsapp_skill_requests(origin_task_id) WHERE state = 'held';
CREATE INDEX IF NOT EXISTS idx_whatsapp_request_queue
ON whatsapp_skill_requests(state, queue_deadline);

-- Consent metadata only; observations stay in the owner's module database.
CREATE TABLE IF NOT EXISTS location_share_grants (
    id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    room_token TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    origin_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    request_id TEXT UNIQUE REFERENCES whatsapp_skill_requests(id) ON DELETE SET NULL,
    request_key TEXT NOT NULL,
    precision TEXT NOT NULL CHECK (precision IN ('exact','area')),
    duration_seconds INTEGER NOT NULL CHECK (typeof(duration_seconds) = 'integer' AND duration_seconds BETWEEN 300 AND 86400),
    audience_json TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL,
    room_epoch INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held','active','revoked','expired','cancelled')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    approved_at TEXT,
    expires_at TEXT,
    closed_at TEXT,
    close_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_location_share_request
ON location_share_grants(owner_user_id, origin_task_id, request_key);
CREATE UNIQUE INDEX IF NOT EXISTS idx_location_share_active
ON location_share_grants(owner_user_id, room_token) WHERE state='active';
CREATE INDEX IF NOT EXISTS idx_location_share_room
ON location_share_grants(room_token, state, expires_at);
CREATE INDEX IF NOT EXISTS idx_location_share_owner
ON location_share_grants(owner_user_id, state);

-- Runtime connections leave foreign_keys off. Preserve consent tombstones
-- and close held requests even when cleanup uses a direct DELETE.
CREATE TRIGGER IF NOT EXISTS location_share_task_deleted
BEFORE DELETE ON tasks
BEGIN
    UPDATE location_share_grants SET
        state=CASE WHEN state='held' THEN 'cancelled' ELSE state END,
        closed_at=CASE WHEN state='held' THEN datetime('now') ELSE closed_at END,
        close_reason=CASE WHEN state='held' THEN 'task_deleted' ELSE close_reason END,
        origin_task_id=NULL WHERE origin_task_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS location_share_request_closed
AFTER UPDATE OF state ON whatsapp_skill_requests
WHEN NEW.state IN ('cancelled','expired','failed')
BEGIN
    UPDATE location_share_grants SET
        state=CASE WHEN NEW.state='expired' THEN 'expired' ELSE 'cancelled' END,
        closed_at=COALESCE(NEW.closed_at, datetime('now')),
        close_reason=COALESCE(NEW.error_code, NEW.state)
    WHERE request_id=NEW.id AND state='held';
END;
CREATE TRIGGER IF NOT EXISTS location_share_request_deleted
BEFORE DELETE ON whatsapp_skill_requests
BEGIN
    UPDATE location_share_grants SET
        state=CASE WHEN state='held' THEN 'cancelled' ELSE state END,
        closed_at=CASE WHEN state='held' THEN datetime('now') ELSE closed_at END,
        close_reason=CASE WHEN state='held' THEN 'request_deleted' ELSE close_reason END,
        request_id=NULL WHERE request_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS location_share_room_deleted
BEFORE DELETE ON rooms
BEGIN
    UPDATE whatsapp_skill_requests SET state='cancelled', error_code='room_deleted',
        closed_at=datetime('now'), updated_at=datetime('now')
    WHERE state='held' AND id IN (
        SELECT request_id FROM location_share_grants WHERE room_token=OLD.token
    );
    DELETE FROM location_share_grants WHERE room_token=OLD.token;
END;

-- One map card per share result: the projected observation only, never a raw
-- ping. Attached to the answer that carries its `map_url`; the image columns
-- belong to the Talk and WhatsApp delivery.
CREATE TABLE IF NOT EXISTS location_share_cards (
    id INTEGER PRIMARY KEY,
    task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    request_id TEXT,
    owner_user_id TEXT NOT NULL,
    actor_user_id TEXT NOT NULL,
    room_token TEXT NOT NULL,
    grant_id TEXT,
    observation TEXT NOT NULL,
    map_url TEXT NOT NULL,
    message_id INTEGER,
    image_state TEXT NOT NULL DEFAULT 'none'
        CHECK (image_state IN ('none','pending','sending','sent','failed','uncertain','skipped')),
    image_surface TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    attached_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_location_share_cards_task ON location_share_cards(task_id);
CREATE INDEX IF NOT EXISTS idx_location_share_cards_request ON location_share_cards(request_id);
-- Runtime connections leave foreign_keys off, so the SET NULL is done here.
CREATE TRIGGER IF NOT EXISTS location_share_card_task_deleted
BEFORE DELETE ON tasks
BEGIN
    UPDATE location_share_cards SET task_id=NULL WHERE task_id=OLD.id;
END;
-- A card holds a projected position, so it goes with its room. A separate
-- trigger rather than a line in location_share_room_deleted, whose body an
-- upgraded database keeps (CREATE TRIGGER IF NOT EXISTS).
CREATE TRIGGER IF NOT EXISTS location_share_card_room_deleted
BEFORE DELETE ON rooms
BEGIN
    DELETE FROM location_share_cards WHERE room_token=OLD.token;
END;

-- A recipient's block on one asker. Asking is open by default between users of
-- one installation (ISSUE-566); db._migrate_relay_blocks keeps a copy of this
-- DDL, held equal by tests/test_whatsapp_requests.py.
CREATE TABLE IF NOT EXISTS relay_blocks (
    recipient_user_id TEXT NOT NULL,
    asker_user_id TEXT NOT NULL,
    blocked_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (recipient_user_id, asker_user_id),
    CHECK (recipient_user_id != asker_user_id)
);

CREATE TABLE IF NOT EXISTS message_relays (
    id TEXT PRIMARY KEY,
    asker_user_id TEXT NOT NULL,
    recipient_user_id TEXT NOT NULL,
    surface TEXT NOT NULL DEFAULT 'whatsapp' CHECK (surface IN ('room','whatsapp','sms')),
    request_id TEXT NOT NULL UNIQUE REFERENCES whatsapp_skill_requests(id),
    question TEXT,
    asker_display TEXT,
    origin TEXT,
    audience TEXT,
    provider TEXT NOT NULL,
    binding_fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held','queued','sending','waiting','uncertain','answered','failed','cancelled','expired')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    approved_at TEXT,
    expires_at TEXT,
    answered_at TEXT,
    closed_at TEXT,
    inbound_answer_id TEXT,
    answer_text TEXT,
    recipient_task_id INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
    return_state TEXT NOT NULL DEFAULT 'none' CHECK (return_state IN ('none','pending','sending','delivered','blocked','uncertain','expired')),
    return_reference TEXT UNIQUE,
    return_claimed_at TEXT,
    return_message_id TEXT,
    return_error TEXT,
    content_expires_at TEXT,
    content_cleared_at TEXT,
    -- JSON {"kind", "room_token"?, "talk_ref"?, "label"}; never a phone number
    -- or a binding identity. The question's canonical row and its Talk post.
    destination TEXT,
    question_message_id INTEGER,
    question_talk_id INTEGER,
    -- Who released the question: the asker ('user') or the clean-turn rule.
    approval TEXT CHECK (approval IN ('user','clean_turn')),
    CHECK (asker_user_id != recipient_user_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_message_relay_open_pair
ON message_relays(asker_user_id, recipient_user_id)
WHERE state IN ('held','queued','sending','waiting','uncertain');
CREATE INDEX IF NOT EXISTS idx_message_relay_expiry
ON message_relays(state, expires_at);
CREATE INDEX IF NOT EXISTS idx_message_relay_return
ON message_relays(return_state, answered_at);
CREATE INDEX IF NOT EXISTS idx_message_relay_question_talk
ON message_relays(question_talk_id);

CREATE TABLE IF NOT EXISTS relay_reply_candidates (
    provider TEXT NOT NULL,
    inbound_id TEXT NOT NULL,
    recipient_user_id TEXT NOT NULL,
    quoted_id TEXT NOT NULL,
    answer_text TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    PRIMARY KEY (provider, inbound_id)
);
CREATE INDEX IF NOT EXISTS idx_relay_candidate_expiry
ON relay_reply_candidates(expires_at);

CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_delivery_reference
ON messages(delivery_reference) WHERE delivery_reference IS NOT NULL;

-- Runtime connections do not enable foreign_keys. Keep tombstones and sever
-- task associations explicitly even on those connections. A held orphan must
-- never become eligible for approval; accepted self-sends survive task loss.
CREATE TRIGGER IF NOT EXISTS whatsapp_request_task_deleted
BEFORE DELETE ON tasks
BEGIN
    UPDATE message_relays SET state='cancelled', closed_at=datetime('now'),
        content_expires_at=datetime('now', '+30 days')
    WHERE request_id IN (SELECT id FROM whatsapp_skill_requests
                        WHERE origin_task_id=OLD.id AND state='held');
    UPDATE whatsapp_skill_requests
    SET state=CASE WHEN state='held' THEN 'cancelled' ELSE state END,
        closed_at=CASE WHEN state='held' THEN datetime('now') ELSE closed_at END,
        error_code=CASE WHEN state='held' THEN 'task_deleted' ELSE error_code END,
        origin_task_id=NULL, updated_at=datetime('now')
    WHERE origin_task_id=OLD.id;
    UPDATE message_relays SET recipient_task_id=NULL WHERE recipient_task_id=OLD.id;
END;

-- Login identifiers are independent of inbound email routing patterns.
CREATE TABLE IF NOT EXISTS web_auth_identities (
    user_id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL DEFAULT '',
    credential_epoch INTEGER NOT NULL DEFAULT 1,
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_login_at TEXT
);

-- Retain session revocation when a removable email identity is deleted.
CREATE TABLE IF NOT EXISTS web_auth_retired_epochs (
    user_id TEXT PRIMARY KEY,
    credential_epoch INTEGER NOT NULL
);

-- Web sessions that signed out. The cookie itself is signed and kept nowhere,
-- so this is what ends every copy of it. Pruned by age.
CREATE TABLE IF NOT EXISTS web_auth_ended_sessions (
    session_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    ended_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Users whose sign-ins from a new browser are announced: everyone after their
-- first sign-in here. Known browsers themselves are in a signed cookie.
CREATE TABLE IF NOT EXISTS web_auth_browser_watch (
    user_id TEXT PRIMARY KEY,
    since TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Only digests of random, single-use credentials are stored.
CREATE TABLE IF NOT EXISTS web_auth_tokens (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    email TEXT NOT NULL,
    purpose TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_web_auth_tokens_user ON web_auth_tokens(user_id, purpose);

-- Pending email sign-ins (ISSUE-574). A row is opened for any address typed on
-- the sign-in page; `code_hash`, `user_id` and `credential_epoch` are set only
-- when a code is minted for a live identity. Redeeming needs the code and the
-- secret held by the client that opened the row; both are stored as digests.
CREATE TABLE IF NOT EXISTS web_auth_sign_ins (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    secret_hash TEXT NOT NULL,
    email TEXT NOT NULL,
    code_hash TEXT,
    user_id TEXT,
    credential_epoch INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_web_auth_sign_ins_email ON web_auth_sign_ins(email, used_at);

CREATE TABLE IF NOT EXISTS web_auth_attempts (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_web_auth_attempts ON web_auth_attempts(kind, key, at);

CREATE TABLE IF NOT EXISTS credential_bindings (
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    hosts TEXT NOT NULL,
    headers TEXT NOT NULL,
    revealable INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'value',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, name)
);

CREATE TABLE IF NOT EXISTS credential_grants (
    user_id TEXT NOT NULL, name TEXT NOT NULL,
    scope_mode TEXT NOT NULL CHECK (scope_mode IN ('all', 'rooms')),
    methods TEXT NOT NULL, allow_scheduled INTEGER NOT NULL,
    policy_revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS credential_grant_rooms (
    user_id TEXT NOT NULL, name TEXT NOT NULL, conversation_token TEXT NOT NULL,
    PRIMARY KEY (user_id, name, conversation_token)
);
CREATE TABLE IF NOT EXISTS credential_task_grants (
    task_id INTEGER NOT NULL, user_id TEXT NOT NULL, name TEXT NOT NULL,
    policy_revision INTEGER NOT NULL,
    PRIMARY KEY (task_id, name)
);

CREATE TABLE IF NOT EXISTS wallet_cards (
    id            INTEGER PRIMARY KEY,
    user_id       TEXT NOT NULL,
    label         TEXT NOT NULL,
    brand         TEXT NOT NULL,
    last_four     TEXT NOT NULL,
    exp_month     INTEGER NOT NULL,
    exp_year      INTEGER NOT NULL,
    holder_name   TEXT NOT NULL DEFAULT '',
    billing       TEXT NOT NULL DEFAULT '{}',   -- JSON: line1, line2, city, region, postcode, country
    state         TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'paused')),
    issuer        TEXT NOT NULL DEFAULT 'manual',
    issuer_ref    TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, label)
);

CREATE TABLE IF NOT EXISTS wallet_policies (
    user_id            TEXT PRIMARY KEY,
    currency           TEXT NOT NULL DEFAULT 'USD',
    auto_limit_cents   INTEGER NOT NULL DEFAULT 0,
    auto_budget_cents  INTEGER NOT NULL DEFAULT 0,
    ceiling_cents      INTEGER,
    allow_scheduled    INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS wallet_purchases (
    id             INTEGER PRIMARY KEY,
    user_id        TEXT NOT NULL,
    task_id        INTEGER NOT NULL,
    card_id        INTEGER,                 -- NULL after the card is removed
    card_label     TEXT NOT NULL,           -- kept for history
    card_last_four TEXT NOT NULL,
    merchant_host  TEXT NOT NULL,
    extra_hosts    TEXT NOT NULL DEFAULT '[]',
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    currency       TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    request_key    TEXT,
    state          TEXT NOT NULL CHECK (state IN ('refused','held','authorized','filled',
                     'completed','failed','expired','unreported','declined','cancelled')),
    approval       TEXT CHECK (approval IN ('auto','user')),
    reason         TEXT,
    request_id     INTEGER,                 -- whatsapp_skill_requests.id when held
    approved_digest TEXT,
    authorized_at  TEXT,
    expires_at     TEXT,
    fill_count     INTEGER NOT NULL DEFAULT 0,
    last_filled_at TEXT,
    order_ref      TEXT,
    reported_amount_cents INTEGER,
    budget_released_at TEXT,                -- the user stopped it counting toward the auto budget
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, task_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_wallet_purchases_user ON wallet_purchases(user_id, created_at);
CREATE INDEX IF NOT EXISTS idx_wallet_purchases_open ON wallet_purchases(state, expires_at);

CREATE TABLE IF NOT EXISTS secrets_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    service TEXT NOT NULL,
    key TEXT NOT NULL,
    encrypted_value BLOB NOT NULL,
    binding_json TEXT,
    op TEXT NOT NULL CHECK (op IN ('update', 'delete', 'restore')),
    batch_id TEXT,
    actor TEXT NOT NULL,
    replaced_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_secrets_history_key ON secrets_history(user_id, service, key, replaced_at);
CREATE INDEX IF NOT EXISTS idx_secrets_history_batch ON secrets_history(batch_id);

CREATE TABLE IF NOT EXISTS credential_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    name TEXT,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    detail_json TEXT,
    at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_credential_audit_user ON credential_audit(user_id, at);

CREATE TABLE IF NOT EXISTS web_auth_step_ups (
    id INTEGER PRIMARY KEY,
    request_id TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    session_hash TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    -- 'email' (a mailed code) or 'password' (the account password, where the
    -- install cannot mail); a request is redeemed only by its own method.
    method TEXT NOT NULL DEFAULT 'email',
    credential_epoch INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_web_auth_step_ups_user ON web_auth_step_ups(user_id, used_at);


CREATE TABLE IF NOT EXISTS recovery_code_state (
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    format TEXT NOT NULL CHECK (format IN ('codes', 'phrase', 'block')),
    total INTEGER NOT NULL,
    spent TEXT NOT NULL DEFAULT '[]',
    captured_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, name)
);

-- One explicit approval spends one recovery code.
CREATE TABLE IF NOT EXISTS recovery_fill_authorizations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    task_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('held','authorized','used','expired','declined','cancelled')),
    request_id TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    authorized_at TEXT,
    expires_at TEXT,
    used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_recovery_fill_task ON recovery_fill_authorizations(task_id, name);

-- Config editor: one admin's change to config.toml, the deployment credentials
-- or config/admins, waiting for the host applier (`istota config-request`).
-- The document is stored with a sentinel at every secret leaf; new credential
-- values exist only sealed with the master key, and are nulled when the host
-- takes the row. At most one row is open (the partial unique index).
CREATE TABLE IF NOT EXISTS config_change_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL CHECK (status IN
        ('pending','taken','building','applied','unchanged','refused','failed','cancelled')),
    admin_id TEXT NOT NULL,
    base_digest TEXT NOT NULL,
    document_toml TEXT NOT NULL,
    secrets_sealed TEXT,
    admins_json TEXT,
    admins_before_json TEXT,
    changed_sections_json TEXT NOT NULL,
    secret_names_json TEXT NOT NULL,
    -- Labels of credentials moved from config.toml to their secret files; no value.
    moves_json TEXT,
    diff_text TEXT NOT NULL,
    output_text TEXT,
    created_at TEXT NOT NULL,
    taken_at TEXT,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_config_change_requests_open
    ON config_change_requests((1)) WHERE status IN ('pending','taken','building');
CREATE INDEX IF NOT EXISTS idx_config_change_requests_created
    ON config_change_requests(created_at);

CREATE TABLE IF NOT EXISTS workspace_pins (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    provider TEXT NOT NULL CHECK (provider IN ('workspace', 'drive')),
    ref TEXT NOT NULL,
    name TEXT NOT NULL,
    mime_type TEXT,
    web_url TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, provider, ref)
);

-- How a user reads text (Settings > Preferences, Reading), on every device. No
-- row means the defaults. The values are checked by webui/reading_routes.py,
-- which reads one it does not know as the default.
CREATE TABLE IF NOT EXISTS reading_prefs (
    user_id TEXT PRIMARY KEY,
    font TEXT NOT NULL DEFAULT 'system',
    size_percent INTEGER NOT NULL DEFAULT 100,
    spacing TEXT NOT NULL DEFAULT 'normal',
    width TEXT NOT NULL DEFAULT 'normal',
    updated_at TEXT DEFAULT (datetime('now'))
);

-- When each file in a user's home last changed, for the Files page's Recent
-- list (workspace/recent.py). Derived: a deleted row is built again. Paths are
-- relative to the home, times are Unix seconds.
CREATE TABLE IF NOT EXISTS workspace_file_index (
    user_id TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    modified_at REAL NOT NULL,
    changed_at REAL NOT NULL,       -- modified_at, but for a frontmatter-only edit
    body_hash TEXT,                 -- NULL = Markdown not read yet, '' = no frontmatter rule
    PRIMARY KEY (user_id, path)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_workspace_file_index_changed
    ON workspace_file_index(user_id, changed_at);

-- A folder everything below which is in workspace_file_index as of `etag`
-- ('' on a local workspace).
CREATE TABLE IF NOT EXISTS workspace_folder_index (
    user_id TEXT NOT NULL,
    path TEXT NOT NULL,             -- '' = the home itself
    etag TEXT NOT NULL,
    listed_at REAL NOT NULL,
    PRIMARY KEY (user_id, path)
) WITHOUT ROWID;

-- One common group briefing edition and its audience.
CREATE TABLE IF NOT EXISTS group_briefing_configs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id TEXT NOT NULL REFERENCES groups(group_id),
        name TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        cron TEXT NOT NULL,
        timezone TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
        generation_mode TEXT NOT NULL CHECK (generation_mode IN ('prompt', 'blocks')),
        generation_json TEXT NOT NULL,
        channel TEXT NOT NULL CHECK (channel IN ('in_app', 'email', 'talk', 'ntfy')),
        revision INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL,
        updated_by TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        excluded_user_ids_json TEXT NOT NULL DEFAULT '[]',
        admin_hold_at TEXT,             -- set = held by an administrator, does not run
        admin_hold_by TEXT,             -- the administrator's user id
        deleted_at TEXT,                -- set = deleted by an administrator; editions stay readable
        deleted_by TEXT,                -- the administrator's user id
        UNIQUE(group_id, name)
    );

CREATE TABLE IF NOT EXISTS group_briefing_source_grants (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        definition_id INTEGER NOT NULL REFERENCES group_briefing_configs(id),
        source_id TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        membership_id INTEGER NOT NULL REFERENCES group_members(id),
        resource_json TEXT NOT NULL,
        audience_json TEXT NOT NULL,
        channel TEXT NOT NULL CHECK (channel IN ('in_app', 'email', 'talk', 'ntfy')),
        revision INTEGER NOT NULL,
        approved_at TEXT NOT NULL,
        revoked_at TEXT
    );

CREATE UNIQUE INDEX IF NOT EXISTS idx_group_briefing_active_grant
        ON group_briefing_source_grants(definition_id, source_id) WHERE revoked_at IS NULL;

CREATE TABLE IF NOT EXISTS group_briefing_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        definition_id INTEGER NOT NULL REFERENCES group_briefing_configs(id),
        occurrence_key TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('publish', 'preview')),
        due_at TEXT NOT NULL,
        request_json TEXT NOT NULL,
        snapshot_json TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN (
            'queued', 'researching', 'generating', 'preview_ready', 'published',
            'failed', 'superseded', 'cancelled')),
        attempt_token TEXT,
        lease_expires_at TEXT,
        research_json TEXT,
        research_attempt_token TEXT,
        subject TEXT,
        body_md TEXT,
        document_json TEXT,
        provenance_json TEXT NOT NULL DEFAULT '{}',
        usage_json TEXT NOT NULL DEFAULT '{}',
        error_code TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        published_at TEXT,
        UNIQUE(definition_id, occurrence_key)
    );

CREATE INDEX IF NOT EXISTS idx_group_briefing_run_claim ON group_briefing_runs(state, lease_expires_at);

CREATE TRIGGER IF NOT EXISTS group_briefing_immutable_edition
        BEFORE UPDATE ON group_briefing_runs
        WHEN OLD.state IN ('published', 'preview_ready')
        BEGIN SELECT RAISE(ABORT, 'edition immutable'); END;

CREATE TRIGGER IF NOT EXISTS group_briefing_immutable_target
        BEFORE UPDATE OF group_id ON group_briefing_configs
        WHEN NEW.group_id != OLD.group_id
        BEGIN SELECT RAISE(ABORT, 'target immutable'); END;

CREATE TABLE IF NOT EXISTS group_briefing_recipients (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL REFERENCES group_briefing_runs(id),
        user_id TEXT NOT NULL,
        membership_id INTEGER NOT NULL REFERENCES group_members(id),
        channel TEXT NOT NULL CHECK (channel IN ('in_app', 'email', 'talk', 'ntfy')),
        state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
            'pending', 'sending', 'sent', 'failed', 'uncertain', 'skipped')),
        attempts INTEGER NOT NULL DEFAULT 0,
        next_retry_at TEXT,
        send_identity TEXT,
        provider_reference TEXT,
        error_code TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')),
        dispatch_token TEXT,
        lease_expires_at TEXT,
        destination_json TEXT,
        destination_locked INTEGER NOT NULL DEFAULT 0,
        UNIQUE(run_id, user_id, channel)
    );

CREATE INDEX IF NOT EXISTS idx_group_briefing_recipient_retry ON group_briefing_recipients(state, next_retry_at);

CREATE TABLE IF NOT EXISTS group_briefing_parts (
    recipient_id INTEGER NOT NULL REFERENCES group_briefing_recipients(id),
    part_index INTEGER NOT NULL,
    body TEXT NOT NULL,
    send_identity TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'uncertain')),
    provider_reference TEXT,
    PRIMARY KEY (recipient_id, part_index)
);

CREATE TABLE IF NOT EXISTS group_briefing_preferences (
    definition_id INTEGER NOT NULL REFERENCES group_briefing_configs(id),
    user_id TEXT NOT NULL,
    outbound_muted INTEGER NOT NULL DEFAULT 0,
    in_app_muted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (definition_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_briefing_group_preferences (
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    user_id TEXT NOT NULL,
    outbound_muted INTEGER NOT NULL DEFAULT 0,
    in_app_muted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_briefing_migrations (
    legacy_key TEXT PRIMARY KEY,
    definition_id INTEGER UNIQUE REFERENCES group_briefing_configs(id),
    state TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Native push registrations and the per-user chat watermark.
CREATE TABLE IF NOT EXISTS push_devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'ios',
    token TEXT NOT NULL,
    environment TEXT NOT NULL,
    app_version TEXT NOT NULL DEFAULT '',
    auth_method TEXT,
    auth_epoch INTEGER,
    auth_session_id TEXT,
    -- Set only by the generic iOS shell: the native connection that enrolled, echoed in alert routing.
    connection_binding TEXT,
    connection_generation INTEGER,
    -- Private push enrollment (docs/reference/protocols/private-push-v1.md): all NULL for none.
    -- private_content is 'encrypted' or 'generic'; push_generation is the shell's per-enrollment value.
    private_version INTEGER,
    private_content TEXT,
    encryption_public_key TEXT,
    encryption_key_id TEXT,
    sender_key_id TEXT,
    push_generation TEXT,
    -- Relay delivery only: the route, the file name of its send capability in the
    -- push credentials directory (never the capability), the lease as Unix time,
    -- and the normalized URL of the relay that issued the route, where it is revoked.
    relay_route_id TEXT,
    relay_credential_ref TEXT,
    relay_lease_expires_at INTEGER,
    relay_url TEXT,
    -- 'active' or 'repair'; a device in repair is skipped until it registers again.
    enrollment_state TEXT NOT NULL DEFAULT 'active',
    last_badge INTEGER NOT NULL DEFAULT -1,
    last_error TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen_at TEXT,
    UNIQUE (token, environment)
);
CREATE INDEX IF NOT EXISTS idx_push_devices_user ON push_devices (user_id);
CREATE TABLE IF NOT EXISTS push_state (
    user_id TEXT PRIMARY KEY,
    last_pushed_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
-- Relay routes still to be revoked (istota.push.revocations): one row per route
-- whose device was removed or re-enrolled. credential_ref names the capability
-- file in the push credentials directory, never the capability. Unix seconds.
CREATE TABLE IF NOT EXISTS push_relay_revocations (
    route_id TEXT PRIMARY KEY,
    credential_ref TEXT NOT NULL,
    relay_url TEXT NOT NULL,
    next_attempt_at INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    expires_at INTEGER NOT NULL,
    last_error TEXT,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_relay_revocations_due ON push_relay_revocations (next_attempt_at);

-- Per-device location ingest tokens; only the SHA-256 of a token is kept
-- (istota.location.ingest_tokens). The legacy shared token stays in `secrets`.
CREATE TABLE IF NOT EXISTS location_ingest_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_tail TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('app', 'code')),
    -- The tracker's UUID for kind 'app'; NULL for 'code'.
    device_id TEXT,
    label TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_location_ingest_tokens_device
    ON location_ingest_tokens(user_id, device_id) WHERE device_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_location_ingest_tokens_user
    ON location_ingest_tokens(user_id);

-- Per-device bearer tokens for the shell's native actions, scoped by capability
-- (istota.webui.device_tokens). Only the SHA-256 of a token is kept. `scopes` is
-- space-separated and sorted. One row per (user_id, device_id): minting again
-- replaces the token in place.
CREATE TABLE IF NOT EXISTS device_tokens (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    token_tail TEXT NOT NULL,
    scopes TEXT NOT NULL,
    label TEXT,
    -- The minting session's credential; a token whose credential was revoked
    -- is refused, while the session's own expiry leaves it working.
    auth_method TEXT,
    auth_epoch INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used_at TEXT,
    UNIQUE (user_id, device_id)
);

-- Idempotency keys for quick notes (istota.workspace.quick_notes). A key is
-- claimed with `path` NULL before the file is written and given the file's
-- path after, so a retried create replays rather than writing a second file.
-- Rows older than 30 days are pruned on each create.
CREATE TABLE IF NOT EXISTS quick_note_keys (
    user_id TEXT NOT NULL,
    client_note_id TEXT NOT NULL,
    path TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, client_note_id)
);

-- Short-lived browser approvals; raw codes and verifiers are never persisted.
CREATE TABLE IF NOT EXISTS web_mobile_auth_requests (
    request_id TEXT PRIMARY KEY,
    challenge TEXT NOT NULL,
    state TEXT NOT NULL,
    source TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    user_id TEXT,
    auth_method TEXT,
    auth_epoch INTEGER,
    code_digest TEXT,
    code_expires_at TEXT,
    consumed_at TEXT,
    session_started_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_web_mobile_auth_expiry ON web_mobile_auth_requests(expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_web_mobile_auth_code ON web_mobile_auth_requests(code_digest);
CREATE INDEX IF NOT EXISTS idx_web_mobile_auth_source ON web_mobile_auth_requests(source, expires_at);

-- QR sign-in codes shown by a signed-in browser. Only the code's digest is
-- stored; redemption turns a row into an approved web_mobile_auth_requests row.
CREATE TABLE IF NOT EXISTS web_mobile_pairings (
    id INTEGER PRIMARY KEY,
    code_digest TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    auth_method TEXT NOT NULL,
    auth_epoch INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    redeemed_at TEXT,
    cancelled_at TEXT,
    request_id TEXT,
    session_started_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_web_mobile_pairings_user ON web_mobile_pairings(user_id, expires_at);
CREATE INDEX IF NOT EXISTS idx_web_mobile_pairings_expiry ON web_mobile_pairings(expires_at);

-- Message-IDs of the sign-in codes, invitations and reset links Istota mailed
-- (istota.mail.marks), so no task reads one out of a mailbox. The id alone: no
-- address, no user and nothing of the mail. Pruned when the next one is sent.
CREATE TABLE IF NOT EXISTS auth_mail_ids (
    message_id TEXT PRIMARY KEY,
    sent_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- One-purpose links that let a user enter a secret, answer one held outbound
-- draft, decide a scheduled job's declared requests, or open one relic on a device or share it, without a web session
-- (istota.webui.secret_links). Only token digests are stored, and params never holds a secret. Not joined to web_auth_identities, so a user with no
-- native web login can still be sent one.
CREATE TABLE IF NOT EXISTS secret_links (
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    intent TEXT NOT NULL CHECK (intent IN ('credential', 'google_connect', 'draft_review', 'job_approval', 'relic_device', 'relic_share')),
    params TEXT NOT NULL DEFAULT '{}',
    task_id INTEGER NOT NULL,
    room_token TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL,
    used_at TEXT,
    outcome TEXT CHECK (outcome IN ('stored', 'cancelled', 'failed', 'superseded', 'consent_started', 'connected', 'sent', 'discarded', 'approved', 'denied', 'allowed', 'shared')),
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_secret_links_user ON secret_links(user_id, used_at, expires_at);

-- Relics: self-contained pages istota made for a user (istota.relics.store).
-- The HTML is `{db_path.parent}/relics/<id>.html`, never here.
CREATE TABLE IF NOT EXISTS relics (
    id TEXT PRIMARY KEY,               -- 16 random hex characters, in the address; not a secret
    user_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    source_path TEXT NOT NULL,         -- workspace path it was last saved from
    size INTEGER NOT NULL,
    digest TEXT NOT NULL,              -- sha256 of the current file
    data TEXT NOT NULL DEFAULT '{}',   -- what the page saved, a JSON object of strings
    data_version INTEGER NOT NULL DEFAULT 0, -- raised by each change to `data`
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, slug)
);

-- Browsers a relic's owner let in for that relic alone. Digests only, looked up
-- by. Foreign keys are off on this database's connections, so whatever deletes
-- a relic deletes these too.
CREATE TABLE IF NOT EXISTS relic_devices (
    id INTEGER PRIMARY KEY,
    relic_id TEXT NOT NULL REFERENCES relics(id) ON DELETE CASCADE,
    user_id TEXT NOT NULL,             -- the owner
    cookie_hash TEXT NOT NULL UNIQUE,
    launch_hash TEXT NOT NULL UNIQUE,  -- of the key a home-screen icon opens with
    label TEXT NOT NULL,
    epoch INTEGER NOT NULL,            -- the owner's credential epoch when allowed
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_relic_devices_relic ON relic_devices(relic_id);

-- The one share of a relic: which version, until when, and for whom, which is the
-- link, the readers of `relic_share_readers`, or both. The link's token is a
-- `secrets` row, service `relic_share` under this id, and only its digest is
-- here. With no link the two digests are of random values nobody has. Deleted
-- with the relic by hand too, together with that row, the readers and the copy on disk.
CREATE TABLE IF NOT EXISTS relic_shares (
    relic_id TEXT PRIMARY KEY REFERENCES relics(id) ON DELETE CASCADE,
    id TEXT NOT NULL UNIQUE,           -- 16 random hex characters, public: a visitor's entries are kept under it
    user_id TEXT NOT NULL,             -- the owner
    token_hash TEXT NOT NULL UNIQUE,   -- what people with the link open
    frame_hash TEXT NOT NULL UNIQUE,   -- what the document is loaded with
    title TEXT NOT NULL,               -- of the version that was shared
    follows INTEGER NOT NULL,          -- 1 serves the current version, 0 the copy
    digest TEXT NOT NULL,              -- sha256 of the version that was shared
    expires_at TEXT,                   -- NULL until it is stopped
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    created_via TEXT NOT NULL CHECK (created_via IN ('web', 'link')),
    by_link INTEGER NOT NULL DEFAULT 1,  -- 0: /r/ opens nothing
    together INTEGER NOT NULL DEFAULT 0  -- 1: readers use the relic's own saved data
);

-- Members and groups a share opens for. Whether a group lets somebody in is asked
-- of its live membership on each request. Deleted with the share by hand, in store.end_shares.
CREATE TABLE IF NOT EXISTS relic_share_readers (
    share_id TEXT NOT NULL REFERENCES relic_shares(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('user', 'group')),
    name TEXT NOT NULL,                -- a user id or a group id
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (share_id, kind, name)
);
CREATE INDEX IF NOT EXISTS idx_relic_share_readers_name ON relic_share_readers(kind, name);

-- Things a user shared with Istota through an open protocol
-- (istota.sharing.sources): an ICS feed or an OCM folder share. The bearer
-- secret is never here: an ICS address or a held OCM secret is a `secrets`
-- row under service `shared_source`, an accepted share's secret the local
-- credential `ocm_share_<id>`. `declined` and `revoked` rows keep their
-- identity columns and lose the secret, so a repeat of the same remote
-- resource is recognised rather than duplicated.
CREATE TABLE IF NOT EXISTS shared_sources (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('ics_feed', 'ocm_share')),
    state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'declined', 'revoked', 'error')),
    remote_host TEXT NOT NULL,         -- host[:port], for display and binding
    remote_key TEXT NOT NULL,          -- ics: sha256 of the normalized URL; ocm: '<sender host>|<providerId>'
    access TEXT NOT NULL DEFAULT 'read' CHECK (access IN ('read', 'write')),
    extras TEXT,                       -- JSON, never a secret
    error_count INTEGER NOT NULL DEFAULT 0,
    last_reason TEXT,                  -- a fixed reason code, never response text
    last_ok_at TEXT,
    next_poll_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, kind, remote_key)
);
CREATE INDEX IF NOT EXISTS idx_shared_sources_due ON shared_sources(kind, state, next_poll_at);

-- The last good body of each ICS feed (istota.sharing.ics), filled by the
-- scheduler's `sharing-ics-poll` gate and read by the calendar skill, so a task
-- never makes the daemon fetch. Deleted with its source's secret when the
-- source is declined, revoked or its user removed.
CREATE TABLE IF NOT EXISTS shared_feed_cache (
    source_id INTEGER PRIMARY KEY,
    body BLOB NOT NULL,
    etag TEXT,
    last_modified TEXT,
    fetched_at TEXT NOT NULL
);

-- Single events Istota organizes for a user (istota.sharing.events), written
-- by the calendar skill's deferred ops and applied by the scheduler, which
-- takes the user from the task and refuses a UID another user owns. Times are
-- UTC (`...Z`), or dates for an all-day event. The feed at
-- /istota/calendar/<token>.ics carries the confirmed ones.
CREATE TABLE IF NOT EXISTS istota_events (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    uid TEXT NOT NULL UNIQUE,
    sequence INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    summary TEXT NOT NULL,
    description TEXT,
    location TEXT,
    dtstart TEXT NOT NULL,             -- UTC ISO 8601, or YYYY-MM-DD when all_day
    dtend TEXT,
    all_day INTEGER NOT NULL DEFAULT 0,
    attendee_status TEXT,              -- last authenticated PARTSTAT
    invite_status TEXT,                -- sent | send_failed | no_address | feed; NULL = no invitation yet
    created_by_task INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_istota_events_user ON istota_events(user_id, status);

-- Invitations other people sent a user, recorded from admitted, authenticated
-- mail whose From is the ORGANIZER (istota.sharing.itip). Keyed on the
-- authenticated sender, so a sender replaces only rows for events it
-- organizes. Read by the calendar skill as `feed:invitations`, fenced.
CREATE TABLE IF NOT EXISTS received_invitations (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    uid TEXT NOT NULL,
    organizer TEXT NOT NULL,           -- the authenticated From address
    sequence INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    -- Retired with SCHEMA_VERSION 3: the six columns below held one flat
    -- occurrence, are neither written nor read, and are stale on any row
    -- recorded or updated since. They stay because dropping them needs a
    -- table rebuild; `calendar` holds the series.
    summary TEXT,
    description TEXT,
    location TEXT,
    dtstart TEXT,
    dtend TEXT,
    all_day INTEGER NOT NULL DEFAULT 0,
    message_id TEXT,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    calendar TEXT,                     -- the series as a VCALENDAR (`sharing.itip`); NULL reads as no events
    UNIQUE (user_id, uid, organizer)
);

-- The bearer token of each user's Istota calendar feed, as its SHA-256 digest
-- only. One live token per user; a reset replaces the row.
CREATE TABLE IF NOT EXISTS calendar_feed_tokens (
    user_id TEXT PRIMARY KEY,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used_at TEXT
);

-- Assignments: goals Istota carries across days (.claude/rules/assignments.md).
-- Every timestamp here is ISO-Z, matching task_usage; compare with `tasks`
-- columns (datetime('now') format) only after converting one side. The
-- ON DELETE CASCADE clauses are documentation: istota never sets
-- PRAGMA foreign_keys=ON.
CREATE TABLE IF NOT EXISTS assignments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    autonomy TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'draft'
        CHECK (state IN ('draft','active','sleeping','waiting','paused','completed','abandoned')),
    state_reason TEXT,
    waiting_on TEXT,                          -- JSON list of inbox kinds
    budget TEXT NOT NULL,                     -- JSON: max_cost_usd, max_wakes, per_wake_minutes, per_wake_turns
    budget_low_sent INTEGER NOT NULL DEFAULT 0,
    deadline TEXT,                            -- ISO-Z
    cadence_minutes INTEGER NOT NULL DEFAULT 360,
    auto_complete INTEGER NOT NULL DEFAULT 0,
    model TEXT, effort TEXT, brain TEXT,
    settings TEXT NOT NULL DEFAULT '{}',      -- experiment knobs, unused in core
    dir_relpath TEXT NOT NULL,                -- relative to the bot dir: assignments/<slug>
    next_wake_at TEXT,                        -- ISO-Z
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    activated_at TEXT,
    closed_at TEXT,
    -- Canonical room token notices are posted to; re-checked at every post.
    home_room TEXT,
    UNIQUE (user_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_assignments_due ON assignments(state, next_wake_at);

CREATE TABLE IF NOT EXISTS assignment_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    text TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('mechanical','confirmed')),
    validator TEXT,                           -- JSON, mechanical only, host-written
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','passing','failing','confirmed')),
    checked_at TEXT, detail TEXT
);

CREATE TABLE IF NOT EXISTS assignment_frozen (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    UNIQUE (assignment_id, name)
);

CREATE TABLE IF NOT EXISTS assignment_wakes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    task_id INTEGER,                          -- dangles after task retention
    kind TEXT NOT NULL DEFAULT 'work',
    fired_by TEXT NOT NULL CHECK (fired_by IN ('time','inbox','deadline','manual')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    started_at TEXT, ended_at TEXT,
    outcome TEXT,                             -- next|no_next_step|failed|cancelled|not_active|complete_proposed|complete_refused|completed
    next_request TEXT,                        -- JSON from `assignment next`
    complete_request TEXT,                    -- evidence from `assignment complete`
    progress_note TEXT,                       -- `--progress`, not evidence
    summary TEXT,
    progress_signals TEXT NOT NULL DEFAULT '[]',
    cost_usd REAL,                            -- copied from task_usage at finish, for the timeline
    UNIQUE (assignment_id, seq)
);

CREATE TABLE IF NOT EXISTS assignment_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    wake_id INTEGER REFERENCES assignment_wakes(id) ON DELETE CASCADE,  -- NULL for the seed
    phase TEXT NOT NULL CHECK (phase IN ('seed','before','after')),
    sha256 TEXT NOT NULL,
    content TEXT NOT NULL,
    truncated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS assignment_inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                       -- user_note|handoff_done|charter_change|scratchpad_changed|item_confirmed|budget_low|completion_rejected
    trusted INTEGER NOT NULL DEFAULT 0,
    payload TEXT NOT NULL,                    -- JSON
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    consumed_by_wake INTEGER
);
CREATE INDEX IF NOT EXISTS idx_assignment_inbox_open ON assignment_inbox(assignment_id, consumed_by_wake);

CREATE TABLE IF NOT EXISTS assignment_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    wake_id INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('handoff')),   -- question, approval, checkpoint come with the user-loop spec
    text TEXT NOT NULL,
    report_spec TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','done')),
    due_at TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    resolved_at TEXT, response TEXT
);

CREATE TABLE IF NOT EXISTS assignment_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    wake_id INTEGER,
    target TEXT NOT NULL,
    tried TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('ok','failed','partial')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_assignment_attempts_target ON assignment_attempts(assignment_id, target);

CREATE TABLE IF NOT EXISTS assignment_events (           -- append-only audit
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
    wake_id INTEGER,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL CHECK (actor IN ('user','assignment','system')),
    payload TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Translations of istota's own message templates (i18n-catalog spec). One row
-- per language and template id of `istota.i18n.registry`; `source_sha256` is the
-- template's hash when the row was written, so a row whose English has since
-- changed is stale and renders as English until it is translated again. Written
-- by the translator job and the admin page, read by `istota.i18n.render`.
CREATE TABLE IF NOT EXISTS i18n_strings (
    language        TEXT NOT NULL,     -- normalized BCP 47 tag, never 'en'
    template_id     TEXT NOT NULL,
    source_sha256   TEXT NOT NULL,     -- registry.source_sha256 when the row was written
    text            TEXT,              -- the translated template; NULL unless status = 'ok'
    status          TEXT NOT NULL CHECK (status IN ('ok', 'rejected', 'failed')),
    origin          TEXT NOT NULL CHECK (origin IN ('model', 'admin')),
    failure         TEXT,              -- a fixed code from validate.FAILURES, NULL when ok
    model           TEXT,              -- the model ref that produced it, NULL for admin
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,              -- UTC; NULL means due
    reviewed_at     TEXT,
    reviewed_by     TEXT,              -- the admin's user id
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (language, template_id)
);
CREATE INDEX IF NOT EXISTS idx_i18n_strings_updated ON i18n_strings(origin, updated_at);
