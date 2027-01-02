"""Database operations for istota task queue."""

import hashlib
import json
import logging
import re
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path
from typing import Any, Collection, Iterable, Iterator, Mapping, Sequence

from istota.lib import sqlite_util
from istota.sandbox.user_scope import is_scopable_user_id

logger = logging.getLogger("istota.db")

#: The `whatsapp_runtime.pairing_*` columns, in one statement, because they are
#: declared twice — here for `_run_migrations` and again in `schema.sql`'s
#: CREATE for a fresh install. `tests/test_whatsapp_pairing_db.py` holds the two
#: lists equal; a column added to one and not the other is a deployment where
#: half the flow writes to a column that is not there.
WHATSAPP_PAIRING_COLUMNS: dict[str, str] = {
    "pairing_state": "TEXT",
    "pairing_window_id": "TEXT",
    "pairing_requested_by": "TEXT",
    "pairing_requested_at": "TEXT",
    "pairing_expires_at": "TEXT",
    "pairing_message": "TEXT",
    # The record that an operator confirmed disconnecting a working session.
    # **A record of a confirmation, not a second place to grant one**: the
    # route writes 1 only where it saw both `force` and `confirm_disconnect`,
    # and the poll passes `force=True` only where it reads 1. Without it the
    # poll can only call `repair_session` unforced — it is not the process the
    # operator spoke to — so a live-session re-pair is refused `session_live`
    # end to end and the whole `force` half of the design is unreachable
    # through the durable channel. Deriving it from the bridge's live state
    # instead was considered and refused: a request written while a fatal was
    # latched, serviced after the session recovered, would disconnect a
    # working session nobody confirmed.
    "pairing_force": "INTEGER",
}

#: The request row's state vocabulary. Six of these are
#: `transport.whatsapp.pairing_relay.STATE_*` — the relay file and the row say
#: the same thing about a live window — and `requested` / `servicing` are the
#: row's own, for the span before a bridge has opened one. Restated here rather
#: than imported because this module sits below `transport` and must not take
#: its graph; `tests/test_whatsapp_pairing_db.py` holds the six equal to the
#: relay's spellings.
WHATSAPP_PAIRING_REQUESTED = "requested"
WHATSAPP_PAIRING_SERVICING = "servicing"
WHATSAPP_PAIRING_AWAITING_SIDECAR = "awaiting_sidecar"
WHATSAPP_PAIRING_AWAITING_SCAN = "awaiting_scan"
WHATSAPP_PAIRING_SIDECAR_ABSENT = "sidecar_absent"
WHATSAPP_PAIRING_PAIRED = "paired"
WHATSAPP_PAIRING_EXPIRED = "expired"
WHATSAPP_PAIRING_FAILED = "failed"

#: A row in one of these is closed: nothing reopens it, and a fresh request is
#: allowed over it. Every guarded write carries this set as a `WHERE` clause,
#: the discipline `_set_outcome` already applies to `sent_whatsapp` — without
#: it a coroutine finishing after the poll's deadline arm expired its row
#: resurrects a closed window, because the window-id guard alone passes.
WHATSAPP_PAIRING_TERMINAL_STATES = frozenset({
    WHATSAPP_PAIRING_PAIRED,
    WHATSAPP_PAIRING_EXPIRED,
    WHATSAPP_PAIRING_FAILED,
})

#: The states that imply a bridge opened a window, which is what the poll's
#: orphan arm keys on: no in-memory window behind one of these means the
#: process that owned it is gone. `requested` and `servicing` are deliberately
#: absent — a fresh `requested` row has no window behind it *by construction*,
#: and an arm that read them would expire the request it exists to service.
WHATSAPP_PAIRING_WINDOW_STATES = frozenset({
    WHATSAPP_PAIRING_AWAITING_SIDECAR,
    WHATSAPP_PAIRING_AWAITING_SCAN,
    WHATSAPP_PAIRING_SIDECAR_ABSENT,
})

#: The request-time TTL, restated from
#: `transport.whatsapp.baileys_bridge.PAIRING_WINDOW_SECONDS` for the same
#: import reason and held equal by test. It bounds the wait for a bridge to
#: pick the row up; once one has, `record_whatsapp_pairing_state` refreshes the
#: deadline to that window's own.
WHATSAPP_PAIRING_WINDOW_SECONDS = 300.0

#: `tasks.job_phase` of a scheduled job's precheck run.
JOB_PHASE_PRECHECK = "precheck"


@dataclass
class Task:
    id: int
    status: str
    source_type: str
    user_id: str
    prompt: str
    command: str | None = None
    conversation_token: str | None = None
    parent_task_id: int | None = None
    is_group_chat: bool = False
    attachments: list[str] | None = None
    result: str | None = None
    actions_taken: str | None = None
    execution_trace: str | None = None
    error: str | None = None
    confirmation_prompt: str | None = None
    whatsapp_confirmation_request_id: str | None = None
    priority: int = 5
    attempt_count: int = 0
    max_attempts: int = 3
    created_at: str | None = None
    # The sleep cycles' watermark orders by it (ISSUE-1077).
    completed_at: str | None = None
    scheduled_for: str | None = None
    output_target: str | None = None
    talk_message_id: int | None = None
    talk_response_id: int | None = None
    reply_to_talk_id: int | None = None
    reply_to_content: str | None = None
    #: Canonical `messages.id` of the cited parent. A *different namespace*
    #: from `reply_to_talk_id` — never assign one to the other.
    reply_to_message_id: int | None = None
    #: The guest whose turn this task answers, as a `room_participants.id`
    #: (multiplayer D2). Set means emissary mode: the task runs as the room's
    #: host, at room-safe reach, with no outbound action beyond the reply.
    guest_participant_id: int | None = None
    #: Who reads the room this turn was written in: `private`, `principals`
    #: or `mixed` (multiplayer D3), computed at ingest. None off a room.
    audience: str | None = None
    #: The shared room this turn is linked to (ISSUE-608): set when the turn
    #: replies to or quotes a message tagged with that room, in the private
    #: room it was written in. Canonical token; None for an unlinked turn.
    about_room_token: str | None = None
    #: An email thread room's turn from someone other than the host, with the
    #: host on neither To nor Cc. A `NO_ACTION:` answer then becomes a pass-on
    #: note to the host instead of a reply.
    host_absent: bool = False
    #: A turn the speech gate let through on its classifier or follow-up rung
    #: in a `friendly` room (#675): `NO_ACTION:` then posts nothing.
    declinable: bool = False
    #: What a keeper said to answer to this task's mail, as JSON
    #: (`mail.note_answers.keeper_answer`); None for every other task.
    keeper_answer: str | None = None
    heartbeat_silent: bool = False
    skip_log_channel: bool = False
    scheduled_job_id: int | None = None
    # Briefing identity for deferred-prompt briefing tasks (ISSUE-143). When
    # set, the executor builds the full briefing prompt (slow network I/O) at
    # worker-pickup time instead of on the scheduler dispatch thread.
    briefing_name: str | None = None
    queue: str = "foreground"
    confirmed_at: str | None = None
    # Claims since the last confirmation; 1 is the confirmed re-run's own.
    confirmed_claims: int = 0
    selected_skills: str | None = None  # JSON array of skill names
    model: str | None = None  # Per-task model override; empty/None = use config default
    effort: str | None = None  # Per-task effort override; empty/None = use config default
    model_used: str | None = None  # Model the brain actually ran (resolved canonical ID), set post-run
    # Per-task brain override (a kind: claude_code / native);
    # None = resolve from config. Frozen here at creation from `rooms.brain` so
    # a room edited while this task runs cannot change what it is, and copied by
    # retries and subtasks. Outranks `[brain.source_type_overrides]`.
    brain: str | None = None
    # The provider this task's model is an id of (D22 of the model-catalogue
    # spec), frozen at creation from `rooms.provider` or
    # `scheduled_jobs.provider` like `brain`, and copied by retries and
    # subtasks. None = the brain's default provider.
    provider: str | None = None
    #: The assignment this task is a wake of (`assignments.id`); None for
    #: every task that is not `source_type = 'assignment'`.
    assignment_id: int | None = None
    #: In an incognito room (ISSUE-892), frozen at creation by `create_task`,
    #: so it outlives the room's row. What every memory writer asks.
    incognito: bool = False
    # The namespace `model` was resolved in, frozen at creation beside it
    # (ISSUE-420). `executor._pin_origin_namespace` prefers it to inferring one
    # from `brain` or from the lane, because neither inference can tell a pin
    # written while a room's brain was still admitted from one written after
    # the operator dropped that kind from `[brain] room_selectable` — the two
    # leave identical rows and want opposite answers. None = not recorded, and
    # the inference answers as it did before.
    model_namespace: str | None = None
    talk_delivery_token: str | None = None  # Real Talk room for this task's notifications; NULL falls back to conversation_token
    # Phase 1.3 (unified credential resolution refactor): skill-task
    # dispatch. Set when the task should run a single CLI skill (e.g.
    # auto-seeded `_module.feeds.run_scheduled`) without going through
    # Claude. ``skill_args`` is a JSON-encoded ``list[str]`` of argv to
    # the skill module. When ``skill`` is non-NULL the scheduler routes
    # the task through ``_execute_skill_task`` instead of the prompt /
    # command paths.
    skill: str | None = None
    skill_args: str | None = None
    #: A scheduled job's phase: '' for its prompt, `JOB_PHASE_PRECHECK` for the run
    #: of its precheck. The three below are set on a prompt task a precheck queued.
    job_phase: str = ""
    precheck_output: str | None = None
    trigger_key: str | None = None
    trigger_cursor: str | None = None
    # What the model had written when a run was cancelled or timed out
    # (ISSUE-372). Set post-run by the executor, read by the scheduler in the
    # same process, and never loaded from a row — it is a hand-off between two
    # halves of one attempt, not task state. The durable copy is what the
    # scheduler writes into the `result` column; there is no column here.
    partial_result: str | None = None
    # The HTTP status of a provider failure that a retry cannot change
    # (`BrainResult.permanent_api_status`, ISSUE-1530). The same hand-off as
    # `partial_result`: set post-run by the executor, never loaded from a row.
    permanent_api_status: int | None = None
    # The audio attachments that produced a non-empty transcript this attempt,
    # as the executor was handed them, each with its own text (ISSUE-611,
    # ISSUE-613). The same kind of hand-off as `partial_result`: the scheduler
    # deletes these WhatsApp inbox copies once the task completes and puts the
    # text into the room's user row. Never loaded from a row.
    transcribed_audio: dict[str, str] = field(default_factory=dict)


def answered_by_model(task: Task) -> bool:
    """Whether a task's result is a model's answer (ISSUE-987).

    A skill or command task runs a program, and its result is that program's
    output, which has no recall value. Every writer that turns a completed task
    into memory asks this, or `answered_by_model_sql` where it reads rows.
    """
    return not (task.skill or task.command)


def answered_by_model_sql(table: str = "") -> str:
    """`answered_by_model` as a WHERE clause, columns qualified by ``table``."""
    prefix = f"{table}." if table else ""
    return f"(COALESCE({prefix}skill, '') = '' AND COALESCE({prefix}command, '') = '')"


@dataclass
class UserResource:
    id: int
    user_id: str
    resource_type: str
    resource_path: str
    display_name: str | None
    permissions: str
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProcessedEmail:
    id: int
    email_id: str
    sender_email: str
    subject: str | None
    thread_id: str | None
    message_id: str | None  # RFC 5322 Message-ID for reply threading
    references: str | None  # RFC 5322 References header for thread chain
    user_id: str | None
    task_id: int | None
    processed_at: str
    # `plus_address` is mail to either spelling of a user's address, the bare
    # `{user_id}@` of catch-all mode included: the gate and the budget ask for it.
    # The rest: sender_match, thread_room, discarded, quiet, auto_reply, read_error, throttled,
    # and for no user's mail (`mail.ownership.PRIVATE_ROUTES`) alias, alias_unknown,
    # alias_revoked, alias_orphaned, alias_off, alias_throttled, reserved, own_domain, probe.
    # `shared` is mail to `[email] shared_address`, which every user reads.
    routing_method: str | None = None
    # The namespace `email_id` counts in; the two together are the key
    # (ISSUE-250). 0 means the server never reported a UIDVALIDITY.
    uidvalidity: int = 0
    # In catch-all mode, the address that said whom the mail is for and where it
    # was: a header's name, or `to_cc` (`mail.ownership.classify_recipient`).
    recipient: str | None = None
    recipient_source: str | None = None


@dataclass
class SentEmail:
    """Outbound email tracked for emissary thread matching."""
    id: int
    user_id: str
    task_id: int | None
    message_id: str
    to_addr: str
    subject: str | None
    thread_id: str | None
    in_reply_to: str | None
    references: str | None
    conversation_token: str | None
    sent_at: str
    talk_delivery_token: str | None = None  # Originating task's resolved Talk room
    origin_target: str | None = None  # output_target descriptor of the originating surface


@dataclass
class IstotaFileTask:
    """Task tracked from a user's TASKS.md file."""
    id: int
    user_id: str
    content_hash: str
    original_line: str
    normalized_content: str
    status: str
    task_id: int | None
    result_summary: str | None
    error_message: str | None
    attempt_count: int
    max_attempts: int
    file_path: str
    created_at: str | None
    started_at: str | None
    completed_at: str | None


@dataclass
class ScheduledJob:
    id: int
    user_id: str
    name: str
    cron_expression: str
    prompt: str
    conversation_token: str | None
    output_target: str | None
    enabled: bool
    last_run_at: str | None
    created_at: str | None
    command: str | None = None
    silent_unless_action: bool = False
    skip_log_channel: bool = False
    consecutive_failures: int = 0
    last_error: str | None = None
    last_success_at: str | None = None
    #: When the scheduler suspended this job; None = not suspended. The
    #: daemon's column, distinct from ``enabled`` (the user's intent).
    auto_disabled_at: str | None = None
    #: When ``!cron disable`` last switched this job off; None = it has not.
    #: Records the *author* of an ``enabled = 0``, which that column cannot
    #: carry on its own. Only meaningful while ``enabled`` is False.
    disabled_at: str | None = None
    #: Why the job's CRON.md entry does not load; None = it does. The daemon's
    #: column. The job is kept as it was and does not run meanwhile.
    file_error: str | None = None
    once: bool = False
    model: str | None = None  # Per-job model override; empty/None = use config default
    effort: str | None = None  # Per-job effort override; empty/None = use config default
    #: Per-job brain kind pin (cron-per-job-brain-override spec). None/empty
    #: = resolve from config. Written from CRON.md only for an admin; see
    #: ``cron_loader.fj_brain_or_none``.
    brain: str | None = None
    #: Per-job provider for a native job, admin-only like ``brain``. None =
    #: the brain's default provider.
    provider: str | None = None
    # Phase 1.3 — skill-task dispatch (mirrors ``Task.skill`` / ``skill_args``).
    skill: str | None = None
    skill_args: str | None = None
    # admin-shared-briefing-blocks spec: post-success shared_kv publish target
    # ("<ns>/<key>" or bare "<key>") + trusted flag.
    publish_shared_kv: str | None = None
    publish_shared_kv_trusted: bool = False
    #: CRON.md's `reach`: 'limited', 'public', 'full', or 'private' where the file
    #: states none. A request, never a grant
    #: (`rooms.egress`).
    reach: str = "private"
    #: CRON.md's `egress`, a JSON list; what the job asks its owner for.
    egress_request: str | None = None
    #: CRON.md's `send_mail`: 'held', or 'policy' to ask that a limited job's mail
    #: follow the owner's setting (`rooms.egress`, the `mail` approval).
    send_mail: str = "held"
    #: CRON.md's `precheck`: run as its own task before the prompt, '' for none.
    precheck: str = ""
    #: CRON.md's `mail_posture`: '', 'correspondent' or 'owner' (`mail.job_posture`).
    mail_posture: str = ""
    #: The zone ``cron_expression`` is read in; None follows the owner's live
    #: timezone (``cron_loader.job_timezone_name``).
    timezone: str | None = None


@dataclass
class SharedBlockConfigRow:
    """An admin-editable shared briefing block definition row.

    Mirrors :class:`istota.config.BriefingSharedBlock` plus the DB-only ``id`` /
    timestamps. ``sources`` is decoded from the stored JSON into a list of
    ``{"kind", "config"}`` dicts.
    """
    id: int
    name: str
    cron: str
    title: str = ""
    directive: str | None = None
    render_mode: str = "synthesis"
    enabled: bool = True
    trusted: bool = False
    sources: list = field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


def _migrate_drafts_the_bot_wrote_as_the_user(conn: sqlite3.Connection) -> None:
    """Give a waiting draft the bot wrote from its user's address back to the bot.

    The bot wrote from that address by default for a while, and the send seam
    refuses it now on a mail not written as the user (#1629). With no address
    the draft leaves from ``bot_email``, which the card then shows, and release
    adds the Reply-To. An alias spelled like the user's id is left alone. The
    seam holds no new such row, so a second run finds nothing.
    """
    alias = ""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'email_aliases'"
    ).fetchone():
        alias = ("AND NOT EXISTS (SELECT 1 FROM email_aliases a "
                 "WHERE a.alias = lower(outbound_drafts.from_addr))")
    changed = conn.execute(
        "UPDATE outbound_drafts SET from_addr = NULL, from_name = NULL "
        "WHERE status = 'pending' AND as_user = 0 "
        "AND account_id IS NULL AND account_backend IS NULL "
        "AND substr(lower(from_addr), 1, instr(from_addr, '@') - 1) = lower(user_id) " + alias
    ).rowcount
    if changed:
        logger.info("outbound drafts: %d now leave from the bot's own address", changed)


def _migrate_reserved_mail_slugs(conn: sqlite3.Connection) -> None:
    """Rename a connected mail account slugged ``gmail`` to ``gmail-imap[-N]``.

    ``gmail`` names the Google connection's account now. The row keeps its id,
    so its passwords and drafts follow it. A fresh database has no table yet;
    a second run finds nothing to rename.
    """
    present = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'mail_accounts'"
    ).fetchone()
    if not present:
        return
    rows = conn.execute(
        "SELECT id, user_id FROM mail_accounts WHERE slug = 'gmail' ORDER BY id"
    ).fetchall()
    for row in rows:
        taken = {
            r[0] for r in conn.execute(
                "SELECT slug FROM mail_accounts WHERE user_id = ?", (row[1],),
            )
        }
        new_slug = "gmail-imap"
        number = 2
        while new_slug in taken:
            new_slug = f"gmail-imap-{number}"
            number += 1
        conn.execute(
            "UPDATE mail_accounts SET slug = ?, updated_at = datetime('now') WHERE id = ?",
            (new_slug, row[0]),
        )
        logger.info(
            "mail accounts: renamed user %s's account 'gmail' to %r; "
            "'gmail' is the Google connection now", row[1], new_slug,
        )


def _backfill_briefing_output(conn: sqlite3.Connection) -> None:
    """Hoist a legacy ``__output__`` component key into the ``output`` column.

    Per-row best-effort: a bad row is left intact (its ``output`` stays at the
    default) rather than failing startup. Runs after the add-column migration;
    a no-op once every row has been migrated (no row still carries
    ``__output__``).
    """
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(briefing_configs)").fetchall()}
    except sqlite3.OperationalError:
        return  # Table doesn't exist yet.
    if "output" not in cols or "components" not in cols:
        return

    try:
        rows = conn.execute(
            "SELECT id, components FROM briefing_configs"
        ).fetchall()
    except sqlite3.OperationalError:
        return

    for row in rows:
        raw = row[1]
        if not raw or "__output__" not in raw:
            continue
        try:
            comps = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(comps, dict) or "__output__" not in comps:
            continue
        output = comps.pop("__output__")
        if not (isinstance(output, str) and output.strip()):
            output = "talk"
        try:
            conn.execute(
                "UPDATE briefing_configs SET output = ?, components = ? WHERE id = ?",
                (output, json.dumps(comps, sort_keys=True), row[0]),
            )
        except sqlite3.OperationalError:
            continue


def _add_columns(
    conn: sqlite3.Connection, table: str, columns: dict[str, str]
) -> list[str]:
    """`sqlite_util.add_columns` with this file's tolerance, stated once.

    Every framework migration below used to be a bare
    `try: ALTER / except sqlite3.OperationalError: pass`, whose one handler
    carried three conditions: the column is already there, the *table* is not
    there yet (these run before `schema.sql`), and anything else — a lock, in
    practice. The helper answers the first two by reading the schema instead of
    by catching, which is what closes the check-then-ALTER race two connections
    reach at a first post-upgrade boot; `tolerate_errors` keeps the third
    exactly as it was, and the reasoning for that is at the `user_profiles`
    block. `outbound_drafts.reply_to` is the one site here that must not
    tolerate it, and it calls `sqlite_util.add_columns` directly.
    """
    return sqlite_util.add_columns(conn, table, columns, tolerate_errors=True)


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Run ALTER TABLE migrations before schema to avoid index failures on new columns.

    Every migration below shares one connection, in Python's legacy
    `isolation_level` mode. DDL autocommits, but any DML opens an implicit
    transaction and holds it open until someone commits — a zero-row UPDATE is
    enough — so whether a transaction is already open at a given migration
    depends on which tables happen to exist in the DB being upgraded.

    The contract for a migration that wants its own transaction: commit the
    inherited one first, then `BEGIN`. Skipping that raises "cannot start a
    transaction within a transaction" on exactly the DBs that have the most to
    lose — the upgraded ones — and passes on a fresh install, which is how
    ISSUE-261 shipped green and killed inbound email for two days.
    """
    _add_columns(conn, "message_relays", {"return_claimed_at": "TEXT"})
    # A config change moving credentials into their secret files. NULL, on
    # every older row, is a request that moves nothing.
    _add_columns(conn, "config_change_requests", {"moves_json": "TEXT"})
    # ISSUE-768: a pending move from before the digest marker, so a release
    # without moves refuses it rather than dropping the credential.
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='config_change_requests'"
    ).fetchone():
        conn.execute(
            "UPDATE config_change_requests SET base_digest = 'moves:' || base_digest"
            " WHERE status = 'pending' AND moves_json IS NOT NULL"
            " AND base_digest NOT LIKE 'moves:%'"
        )
        # The UPDATE opened a write transaction; holding it through the ALTERs
        # below would block a concurrent init_db on the lock rather than let
        # add_columns see the race, and tolerate_errors would swallow that.
        conn.commit()
    # #1392: NULL on every older row, so a purchase that was filled counts.
    _add_columns(conn, "wallet_purchases", {"budget_released_at": "TEXT"})
    # A password step-up where the install cannot mail. Every older row was
    # a mailed code, which the constant default says.
    _add_columns(conn, "web_auth_step_ups", {"method": "TEXT NOT NULL DEFAULT 'email'"})
    # No backfill: NULL is what a row from before the disposition existed is.
    _add_columns(conn, "speech_gate_decisions", {"disposition": "TEXT", "kind": "TEXT"})
    # #1333: the reply classifier reads parked questions too. Every older row
    # answered a held draft, which the constant default says.
    _add_columns(conn, "draft_answer_decisions",
                 {"offer_kind": "TEXT DEFAULT 'draft'", "task_id": "INTEGER"})
    # ISSUE-655: whether an ack was answered with a reaction. NULL on every
    # older row, which is what "no reaction was tried" is.
    _add_columns(conn, "speech_gate_decisions", {"reacted": "INTEGER"})
    # ISSUE-657: what kind of ack the classifier read, and the emoji sent.
    _add_columns(conn, "speech_gate_decisions", {"ack_type": "TEXT", "reaction": "TEXT"})
    # Tasks table migrations
    _add_columns(conn, "tasks", {
        "whatsapp_confirmation_request_id": "TEXT",
        "talk_message_id": "INTEGER",
        "talk_response_id": "INTEGER",
        "reply_to_talk_id": "INTEGER",
        "reply_to_content": "TEXT",
        # Canonical `messages.id` — a different namespace from
        # `reply_to_talk_id`; see the schema.sql comment.
        "reply_to_message_id": "INTEGER",
        "cancel_requested": "INTEGER DEFAULT 0",
        "worker_pid": "INTEGER",
        "last_heartbeat": "TEXT",
        # This exchange is deliberately not part of the room its
        # `conversation_token` names (ISSUE-255); see the schema.sql comment.
        # A constant DEFAULT, so SQLite backfills every existing row with 0 —
        # which is the right answer for all of them: nothing before this wrote
        # the flag, and every consumer's filter reads 0 as "part of the room".
        "withheld_from_room": "INTEGER DEFAULT 0",
        "heartbeat_silent": "INTEGER DEFAULT 0",
        "skip_log_channel": "INTEGER DEFAULT 0",
        "scheduled_job_id": "INTEGER",
        "credential_grants_initialized": "INTEGER NOT NULL DEFAULT 0",
        "briefing_name": "TEXT",
        "command": "TEXT",
        "queue": "TEXT DEFAULT 'foreground'",
        "actions_taken": "TEXT",
        "execution_trace": "TEXT",
        "selected_skills": "TEXT",
        "model": "TEXT",
        "effort": "TEXT",
        # The model the brain actually used (resolved canonical ID), recorded
        # post-run. Distinct from `model` (the per-task override): `model` stays
        # empty for default-model tasks so retries re-resolve the current
        # default, while `model_used` records what ran for display/audit.
        "model_used": "TEXT",
        "talk_delivery_token": "TEXT",
        # Phase 1.3 — skill-task dispatch
        "skill": "TEXT",
        "skill_args": "TEXT",
        # Per-task brain override, frozen from `rooms.brain` at creation. No
        # backfill: NULL is the right answer for every existing row and reads
        # as "resolve from config", which is what they all did.
        "brain": "TEXT",
        # The provider `model` is an id of (model-catalogue D22). No backfill:
        # NULL is the brain's default provider, which is where every existing
        # row ran.
        "provider": "TEXT",
        # The namespace `model` was resolved in (ISSUE-420). No backfill, and
        # for the same reason as `brain` but with more riding on it: NULL means
        # "not recorded", which `executor._pin_origin_namespace` answers with
        # the inference it used before this column, so no existing row's
        # outcome moves. A backfill would have to guess between the two cases
        # this column exists to tell apart, and they leave identical rows.
        "model_namespace": "TEXT",
        # Per-attempt tool-call count for the relay clean-turn rule; see
        # schema.sql. Constant defaults, so every existing row reads 0.
        "attempt_tool_calls": "INTEGER NOT NULL DEFAULT 0",
        "attempt_first_tool_relay": "INTEGER NOT NULL DEFAULT 0",
        "attempt_first_tool_link": "INTEGER NOT NULL DEFAULT 0",
        # Multiplayer Stage 11; see schema.sql. No backfill: no guest turn
        # created a task before this, and the audience of a past turn is not
        # recoverable.
        "guest_participant_id": "INTEGER",
        "audience": "TEXT",
        # Assignments: the wake's assignment. No backfill; no older task was one.
        "assignment_id": "INTEGER",
        # ISSUE-892. No backfill: no room was incognito before this column.
        "incognito": "INTEGER NOT NULL DEFAULT 0",
        # `rooms.egress.record_posture`. No backfill: NULL is "not decided", and a
        # task from before this column is decided when it next runs.
        "egress_posture": "TEXT",
        # `rooms.egress.record_unapproved`. No backfill: an older occurrence was
        # created needing approval.
        "egress_unapproved": "TEXT",
        # `record_task_cron_md_digest` (#1336). No backfill: an older task has no
        # card under its reply.
        "cron_md_digest": "TEXT",
        # A job's precheck phase and what it hands its prompt task. No backfill:
        # no task before this column was either.
        "job_phase": "TEXT NOT NULL DEFAULT ''",
        "precheck_output": "TEXT",
        "trigger_key": "TEXT",
        "trigger_cursor": "TEXT",
        # No backfill: which turns lost a row to a delete was not recorded.
        "question_deleted": "INTEGER NOT NULL DEFAULT 0",
        "answer_deleted": "INTEGER NOT NULL DEFAULT 0",
        "failure_notice_talk_id": "INTEGER",
    })
    # The same for a wake's spend, so the ledger outlives the task row.
    _add_columns(conn, "task_usage", {"assignment_id": "INTEGER"})
    # Backfilled once by `_migrate_assignment_home_room`, after the request
    # table's rebuilds.
    _add_columns(conn, "assignments", {"home_room": "TEXT"})

    # The Gmail thread a fresh Gmail send started; NULL, on every older row,
    # is a bot-box send.
    _add_columns(conn, "email_own_sends", {"thread_key": "TEXT"})

    # Sent emails: carry the originating task's resolved Talk room so
    # thread-match follow-ups can deliver to the right channel without re-resolving.
    _add_columns(conn, "sent_emails", {
        "talk_delivery_token": "TEXT",
        "origin_target": "TEXT",
    })

    # Scheduled jobs table migrations
    _add_columns(conn, "scheduled_jobs", {
        "silent_unless_action": "INTEGER DEFAULT 0",
        "command": "TEXT",
        "consecutive_failures": "INTEGER DEFAULT 0",
        "last_error": "TEXT",
        "last_success_at": "TEXT",
        # cron-enabled-authority-split spec: the daemon's own disable,
        # kept out of the user-authored `enabled` column the CRON.md sync
        # overwrites every tick. No backfill — nothing on an existing
        # `enabled = 0` row separates an operator disable from an
        # auto-disable, so every existing row starts unsuspended.
        "auto_disabled_at": "TEXT",
        # ISSUE-392: the user's counterpart to the column above — when
        # `!cron disable` last switched this job off. No backfill, for the
        # same reason: an existing `enabled = 0` row does not say who wrote
        # it. That ambiguity is what the module sync's legacy rescue arm
        # exists to resolve, and backfilling either strands the rows it was
        # written for or claims a user disabled something they did not.
        "disabled_at": "TEXT",
        # ISSUE-1387: why the job's CRON.md entry does not load. NULL is loaded.
        "file_error": "TEXT",
        "once": "INTEGER DEFAULT 0",
        "skip_log_channel": "INTEGER DEFAULT 0",
        "model": "TEXT",
        "effort": "TEXT",
        # cron-per-job-brain-override spec: per-job brain kind pin. No
        # backfill — NULL reads as "resolve from config", which is what
        # every existing row already means.
        "brain": "TEXT",
        # model-catalogue D22: per-job provider. NULL = the brain's default.
        "provider": "TEXT",
        # Phase 1.3 — skill-task dispatch
        "skill": "TEXT",
        "skill_args": "TEXT",
        # admin-shared-briefing-blocks spec: publish a job's result text into
        # shared_kv on success (gated on is_shared_kv_writer at write time).
        "publish_shared_kv": "TEXT",
        "publish_shared_kv_trusted": "INTEGER NOT NULL DEFAULT 0",
        # Unified egress policy: CRON.md's `reach`, a request and never a grant.
        "reach": "TEXT NOT NULL DEFAULT 'private'",
        # CRON.md's `egress`: what a job asks its owner for. A request, never a grant.
        "egress_request": "TEXT",
        # CRON.md's `send_mail`. 'held' is what every existing job already does.
        "send_mail": "TEXT NOT NULL DEFAULT 'held'",
        # CRON.md's `precheck`. '' is what every existing job already does.
        "precheck": "TEXT NOT NULL DEFAULT ''",
        # CRON.md's `mail_posture`. '' derives it, as every existing job would.
        "mail_posture": "TEXT NOT NULL DEFAULT ''",
        # CRON.md's `timezone` (#976). No backfill: NULL follows the owner's
        # live timezone, which is what every existing row already means.
        "timezone": "TEXT",
    })

    _add_columns(conn, "task_traffic", {
        name: "INTEGER NOT NULL DEFAULT 0"
        for name in ("held", "stopped", "cleared", "blocked", "unlisted")
    })

    # What an edit's dropped approval had approved, so the re-ask can show it (#925).
    _add_columns(conn, "egress_refused", {
        "approved_text": "TEXT",
        "approved_at": "TEXT",
        "approved_via": "TEXT",
        "text_changed_at": "TEXT",
        # Who filed the request first (#1336). No backfill: NULL reads from the job's file.
        "origin": "TEXT",
        # The CRON.md text a declared row was filed from (#1336). No backfill: an older
        # row joins no task.
        "file_digest": "TEXT",
    })

    # Places table: drop source column (moved to config)
    try:
        conn.execute("ALTER TABLE places DROP COLUMN source")
    except sqlite3.OperationalError:
        pass  # Column already dropped or doesn't exist

    # Heartbeat state: what the last alert was about, so a standing failure
    # pages once rather than once per cooldown for ever. Nullable and read as
    # "no signature recorded", so an upgraded database is simply a deployment
    # whose next alert establishes one.
    _add_columns(conn, "heartbeat_state", {"last_alert_signature": "TEXT"})

    # ISSUE-1077: the sleep cycles' watermark is the last task read by
    # completion order, (completed_at, id). NULL on an older row, which keeps
    # its id-only watermark until its next run that reads something.
    _add_columns(conn, "sleep_cycle_state", {"last_processed_completed_at": "TEXT"})
    _add_columns(conn, "channel_sleep_cycle_state", {"last_processed_completed_at": "TEXT"})

    # ISSUE-1634: when a fact was last confirmed, what replaced it, and when it
    # was last reviewed. NULL on every older row; `created_at` stands in for the
    # first. `knowledge_graph.ensure_table` adds the same three.
    _add_columns(conn, "knowledge_facts", {
        "last_confirmed_at": "TEXT", "superseded_by": "INTEGER", "reviewed_at": "TEXT",
    })
    _add_columns(conn, "sleep_cycle_state", {"facts_reviewed_at": "TEXT"})

    # Processed emails migrations
    _add_columns(conn, "processed_emails", {"routing_method": "TEXT"})
    # The message's To and Cc, so an email thread room's reply-all can be
    # addressed to the people of the mail it answers (multiplayer D6).
    _add_columns(conn, "processed_emails", {"recipients": "TEXT"})
    # The host's own authenticated, addressed question on an email thread
    # room, whose answer is not held by the outbound gate (ISSUE-607).
    _add_columns(conn, "processed_emails", {
        "host_asked": "INTEGER NOT NULL DEFAULT 0",
    })
    # In-Reply-To, which `threads.admit_approved_mail` rebuilds the held mail
    # from: a reply naming its parent there alone otherwise finds no thread.
    _add_columns(conn, "processed_emails", {"in_reply_to": "TEXT"})
    # The mail card's metadata (hidden email threads, stage 3), which approving
    # a held mail copies onto its room row. Nothing to backfill.
    _add_columns(conn, "processed_emails", {"mail_meta": "TEXT"})
    # A held mail leaves its attachments in the mailbox until it is approved.
    _add_columns(conn, "processed_emails", {
        "attachments_held": "INTEGER NOT NULL DEFAULT 0",
    })
    # First contact run without asking under `answer_unknown_senders`.
    _add_columns(conn, "processed_emails", {
        "answered_unknown": "INTEGER NOT NULL DEFAULT 0",
    })
    # Which address decided whom a mail is for, in catch-all mode.
    _add_columns(conn, "processed_emails", {"recipient": "TEXT", "recipient_source": "TEXT"})
    # An account that answers strangers (#1643): which of its limits a run
    # counts toward, why a mail started none, what the first-mail classifier
    # said, and the person who asked for the mail to be answered after all.
    _add_columns(conn, "processed_emails", {
        "stranger_run": "TEXT", "no_run_reason": "TEXT",
        "classifier_answer": "TEXT", "released_by": "TEXT",
    })

    # WhatsApp bindings: the adapter split (whatsapp-baileys-adapter spec).
    # `jid` is the Baileys-native identity and `provider` says which adapter
    # the row's identity belongs to.
    #
    # No backfill, and the absence is the migration's whole safety argument: a
    # NULL `provider` reads as `whatsapp_cloud` (`_whatsapp_binding_from_row`),
    # which is what every existing row is — there was one adapter when they
    # were written. Writing the name in would claim the rows had been examined.
    # `jid` stays NULL for the same reason: no Cloud row has one, and a
    # Baileys identity is latched by an authenticated message, never guessed
    # from a number an operator typed.
    #
    # Ahead of `schema.sql`, which is what the ordering at the top of this
    # function exists for: `idx_whatsapp_binding_jid` names `jid`, so on an
    # upgraded database the column has to be there before `executescript`
    # reaches that CREATE INDEX or the whole script aborts on "no such
    # column" — taking every table declared after it with it.
    _add_columns(conn, "whatsapp_user_bindings", {
        "jid": "TEXT",
        "provider": "TEXT",
        # #1384. Not backfilled: only a message says which account holds a
        # number, so a NULL waits for the next one that carries a LID.
        "lid": "TEXT",
        # #1384, the hold on a number set up on another phone. NULL is "no
        # key seen yet" and "not held", so nothing is backfilled.
        "identity_key": "TEXT",
        "held_at": "TEXT",
        "hold_reason": "TEXT",
        "hold_id": "TEXT",
        "hold_lid": "TEXT",
        "hold_key": "TEXT",
        "hold_bsuid": "TEXT",
        "hold_replied_at": "TEXT",
        "number_confirmed_at": "TEXT",
    })

    # WhatsApp pairing: the durable request channel behind the re-pair flow.
    # The web writes a row and the process holding the Baileys bridge polls it.
    #
    # Every column is nullable with no default, which is the whole of the
    # migration's safety argument: nothing is backfilled, so a deployment that
    # has never paired through this flow reads NULL everywhere and behaves
    # exactly as it did — and a build rolled back to before this change ignores
    # seven columns it never selects. `whatsapp_runtime` carries the live billing
    # circuit breaker, so this must add and never rewrite: `_add_columns` reads
    # the schema rather than catching `OperationalError`, which is what closes
    # the check-then-ALTER race two connections reach at a first post-upgrade
    # boot and what keeps a re-run from touching `billing_blocked_at`.
    #
    # Ahead of `schema.sql` like every other migration here. No index names one
    # of these columns — the table is a singleton read by primary key — so the
    # ordering is convention rather than load-bearing in this one case.
    _add_columns(conn, "whatsapp_runtime", WHATSAPP_PAIRING_COLUMNS)

    # Memory chunks metadata columns
    _add_columns(conn, "memory_chunks", {
        "topic": "TEXT",
        "entities": "TEXT",
        # ISSUE-109 #2 — episode window for retrieval-time suppression of
        # closed episodic memories.
        "valid_from": "TEXT",
        "valid_until": "TEXT",
        # #485: the room that reads a user's turn too. NULL on older rows.
        "room_namespace": "TEXT",
    })
    # Dropped for schema.sql to create again: it ran for every column, and
    # joining a row to a room must not rewrite the row's text entry.
    old_trigger = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger' AND name = 'memory_chunks_au'"
    ).fetchone()
    if old_trigger and "UPDATE OF content" not in old_trigger[0]:
        conn.execute("DROP TRIGGER IF EXISTS memory_chunks_au")

    # NOT vestigial, unlike everything else about these two tables (ISSUE-427).
    # `schema.sql` keeps a *partial* index on monarch_synced_transactions
    # filtered on `recategorized_at`, and `init_db` runs migrations before
    # `executescript` exactly so a column an index names exists first. A
    # database whose table predates these seven columns would otherwise fail
    # that CREATE INDEX with "no such column" and abort the rest of the
    # script — every table declared after it. The framework code that read and
    # wrote these tables is gone; this loop and the index it feeds are what
    # remain, and they stand or fall together.
    for col, col_type in [
        ("tags_json", "TEXT"),
        ("amount", "REAL"),
        ("merchant", "TEXT"),
        ("posted_account", "TEXT"),
        ("txn_date", "TEXT"),
        ("recategorized_at", "TEXT"),
        ("content_hash", "TEXT"),
    ]:
        try:
            conn.execute(f"ALTER TABLE monarch_synced_transactions ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError:
            pass

    # User resources: JSON extras for resource-type-specific config
    # (overland ingest_token, money config_path/data_dir, feeds tumblr_api_key, etc.).
    # Lets DB-managed resources carry the same payload that TOML rows do, so
    # ansible can drive resource provisioning through `istota resource ensure`
    # instead of templating per-user TOML.
    _add_columns(conn, "user_resources", {"extras": "TEXT"})

    # User profiles: per-user disabled modules list (Phase 1 of the modules /
    # connected services refactor). Default-on, JSON array of disabled module
    # names from istota.modules.MODULE_NAMES.
    #
    # Ahead of the DROP below, because ADD COLUMN appends and the resulting
    # column order is the order these ran in.
    _add_columns(conn, "user_profiles", {
        "disabled_modules": "TEXT NOT NULL DEFAULT '[]'",
    })

    # User profiles: drop legacy ntfy_topic column. ntfy is now a per-user
    # connected service stored in the encrypted secrets table; the profile
    # column is unused.
    try:
        conn.execute("ALTER TABLE user_profiles DROP COLUMN ntfy_topic")
    except sqlite3.OperationalError:
        pass  # Column already dropped or never existed.

    # User profiles: drop the email-reply mirror policy. A reply to mail the
    # bot sent is a turn in the thread's own room, so nothing routes on it.
    try:
        conn.execute("ALTER TABLE user_profiles DROP COLUMN email_reply_routing")
    except sqlite3.OperationalError:
        pass  # Column already dropped or never existed.

    # Every column below swallows OperationalError beyond the two `add_columns`
    # handles itself, which covers the third expected case: a *lock*. There the
    # degradation is asymmetric but safe — reads go through `_row_get` and fall
    # back to a defined default ('' = follow the floor, 'collapsed'), both safe
    # directions, while every write names the column explicitly and fails loudly
    # with "no such column" rather than silently dropping the setting. That is
    # what `_add_columns` passes for this file; `outbound_drafts.reply_to` below
    # is the site where it is not safe and does not.
    _add_columns(conn, "user_profiles", {
        # One operator-bound E.164 identity per user. The schema creates the
        # partial unique index only after this migration has added the column
        # on an upgraded database.
        "sms_phone_number": "TEXT NOT NULL DEFAULT ''",
        # Purpose-keyed delivery routing. `routing` is a JSON object
        # {purpose -> output_target descriptor}; `default_destination` is the
        # fallback descriptor. Defaults reproduce current behaviour
        # (everything → Talk).
        "routing": "TEXT NOT NULL DEFAULT '{}'",
        "default_destination": "TEXT NOT NULL DEFAULT 'talk'",
        # The room a destination naming no room of its own lands in (ISSUE-477).
        # A canonical room token; '' means unset and the per-surface heuristic
        # answers instead. `_migrate_default_room` backfills existing rows with
        # whatever that heuristic answers today, so nothing moves on upgrade.
        "default_room": "TEXT NOT NULL DEFAULT ''",
        # Quiet email senders: fnmatch patterns whose mail is filed silently
        # (no task, no session). Mirrors trusted_email_senders. JSON array.
        "quiet_email_senders": "TEXT NOT NULL DEFAULT '[]'",
        # Per-user default-briefings opt-in (retire-legacy-briefing-components
        # spec). Default-on; when true the shared [[default_briefings]] set is
        # seeded into the user's briefings. Mirrors disabled_modules handling.
        "default_briefings": "INTEGER NOT NULL DEFAULT 1",
        # Per-user HTML briefing email opt-out (briefing-newsletter-links-html-
        # email spec). Default-on; when true a briefing email is sent
        # multipart/alternative (HTML + plain fallback) so links are clickable.
        "briefing_email_html": "INTEGER NOT NULL DEFAULT 1",
        # Follow the GPS timezone on travel (ISSUE-096). Default OFF — this
        # rewrites a value the user chose, so it is opted into rather than
        # inferred, and an existing row must not start following on upgrade.
        "timezone_follow_location": "INTEGER NOT NULL DEFAULT 0",
        "show_nav_unread_badges": "INTEGER NOT NULL DEFAULT 0",
        # The name on mail written as the user; '' is their display name, as
        # before the column existed.
        "full_name": "TEXT NOT NULL DEFAULT ''",
        # Who reads for an account nobody signs in to (`notifications.keepers`).
        # '' for existing rows: every account has its own user.
        "answers_to": "TEXT NOT NULL DEFAULT ''",
        "answers_to_room": "TEXT NOT NULL DEFAULT ''",
        # Off for existing rows: their mail goes on leaving from the bot's address.
        "send_from_own_address": "INTEGER NOT NULL DEFAULT 0",
        # On for existing rows too: the behaviour is the default after upgrade.
        "chat_read_on_view": "INTEGER NOT NULL DEFAULT 1",
        "push_chat_alerts": "TEXT NOT NULL DEFAULT 'alerts'",
        "push_preview": "INTEGER NOT NULL DEFAULT 1",
        "push_inbox_categories": "TEXT NOT NULL DEFAULT '{}'",
        # Per-user Google Workspace scope selection (ISSUE-240). JSON object
        # {service -> off|readonly|full}, bounded by the operator's
        # [google_workspace] scopes ceiling. Empty means "unset", which
        # resolves to the whole ceiling — so an existing user's next reconnect
        # asks for exactly what it asked for before this column existed.
        "google_scopes": "TEXT NOT NULL DEFAULT '{}'",
        # Outbound email approval policy. '' means unset and resolves to the
        # operator's [email] outbound_approval_floor — deliberately, so a user
        # who never touched the setting follows the operator when the operator
        # raises the floor, which is what a floor is for.
        "outbound_approval": "TEXT NOT NULL DEFAULT ''",
        # Inbound mail settings, '' (unset) | on | off, resolved by
        # `mail.correspondence`. '' for existing rows, so nothing changes for a
        # user until they or the install default choose.
        "answer_unknown_senders": "TEXT NOT NULL DEFAULT ''",
        "correspondent_user_md": "TEXT NOT NULL DEFAULT ''",
        # model[:effort] for turns on this user's mail; '' runs the deployment's.
        "mail_model": "TEXT NOT NULL DEFAULT ''",
        # How an external-origin turn renders in web chat. full | collapsed |
        # hidden — body only. 'collapsed' for existing rows because the
        # alternative is a stranger's full mail body rendered as an ordinary
        # user bubble, which is what this setting exists to stop.
        "external_turn_display": "TEXT NOT NULL DEFAULT 'collapsed'",
        # Where relay questions from other users reach this user. '' means no
        # preference: the asker's choice, else the default room.
        "relay_delivery": "TEXT NOT NULL DEFAULT ''",
        # How events on Istota's own calendar reach this user: invite | feed.
        "calendar_delivery": "TEXT NOT NULL DEFAULT 'invite'",
        # The language istota's own messages use, a normalized BCP 47 tag. ''
        # for existing rows: English, as every user had before.
        "language": "TEXT NOT NULL DEFAULT ''",
        # The languages of the user's documents, for OCR. JSON array of tags;
        # empty follows `language`, and English where that is unset too.
        "document_languages": "TEXT NOT NULL DEFAULT '[]'",
        # Folder below My files that quick notes are written to. NULL is unset,
        # and a create then answers `notes_folder_unset`.
        "quick_notes_folder": "TEXT",
    })

    # Outbound drafts: emails the approval gate held instead of sending.
    # Created here for existing DBs; schema.sql also has it (with the full
    # commentary) for fresh installs.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS outbound_drafts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id       TEXT NOT NULL,
            task_id       INTEGER,
            room_token    TEXT,
            status        TEXT NOT NULL DEFAULT 'pending',
            to_addrs      TEXT NOT NULL DEFAULT '[]',
            cc_addrs      TEXT NOT NULL DEFAULT '[]',
            bcc_addrs     TEXT NOT NULL DEFAULT '[]',
            subject       TEXT NOT NULL DEFAULT '',
            body          TEXT NOT NULL DEFAULT '',
            html          INTEGER NOT NULL DEFAULT 0,
            in_reply_to   TEXT,
            "references"  TEXT,
            reply_to      TEXT,
            attachments   TEXT NOT NULL DEFAULT '[]',
            origin_target TEXT,
            hold_reason   TEXT NOT NULL DEFAULT '',
            sent_message_id TEXT,
            created_at    TEXT NOT NULL DEFAULT (datetime('now')),
            resolved_at   TEXT,
            nagged_at     TEXT,
            FOREIGN KEY (task_id) REFERENCES tasks(id)
        )
        """
    )

    # `reply_to` arrived after the table did (the gate wires up `email send
    # --reply-to`, which the store had nowhere to put). Dropping the header
    # would reroute the recipient's answer, so an existing draft table gets the
    # column rather than the gate refusing to hold such a send.
    #
    # The one site in this function that does **not** take `_add_columns`'
    # tolerance, unlike the `user_profiles` ALTERs above, because here the
    # degradation is not safe. Those columns are read through `_row_get` and
    # fall back to a defined default; this one is read unconditionally by
    # `outbound_drafts._row`, so a swallowed lock leaves every draft read
    # raising `IndexError` and every `hold` failing with `no such column` —
    # which the gate turns into "refusing to send", stopping all outbound mail
    # on the instance. Better to fail the open loudly. The race is still
    # absorbed; nothing else is. `add_columns` would also absorb a table that
    # does not exist yet, which the old handler here re-raised — unreachable,
    # because the CREATE TABLE IF NOT EXISTS above is unconditional, so read it
    # as an unreachable arm rather than as a relaxation. Pinned by
    # `tests/test_guarded_column_migrations.py::TestTheOneSiteThatDoesNotTolerate`.
    sqlite_util.add_columns(conn, "outbound_drafts", {"reply_to": "TEXT"})
    # `account_id` (the connected mail account a held send goes out through)
    # is strict for the same reason: `hold` writes it and release reads it on
    # every draft, so a swallowed lock would stop all held mail, not one field.
    sqlite_util.add_columns(conn, "outbound_drafts", {"account_id": "INTEGER"})
    # 'gmail_api' for a draft held for the Gmail account, which has no
    # `mail_accounts` row; NULL otherwise. Strict for `account_id`'s reason.
    sqlite_util.add_columns(conn, "outbound_drafts", {"account_backend": "TEXT"})
    # The Gmail thread a held Gmail draft is sent on; NULL otherwise. Strict
    # for the same reason: `hold` writes it on every draft.
    sqlite_util.add_columns(conn, "outbound_drafts", {"gmail_thread_id": "TEXT"})
    # The address a bot-box draft leaves from; NULL is bot_email. Strict: a
    # draft whose From was lost would name the bot to the recipient.
    sqlite_util.add_columns(conn, "outbound_drafts", {"from_addr": "TEXT"})
    # Whose name stands beside it, and whether that is the user's own.
    sqlite_util.add_columns(conn, "outbound_drafts", {
        "from_name": "TEXT", "as_user": "INTEGER NOT NULL DEFAULT 0"})
    _migrate_drafts_the_bot_wrote_as_the_user(conn)
    _migrate_reserved_mail_slugs(conn)

    # Briefing configs: real `output` delivery column (retire-legacy-briefing-
    # components spec). Previously smuggled into components JSON under the
    # reserved `__output__` key. Add the column, then hoist `__output__` out of
    # each row's components into the column and rewrite components without it.
    # Idempotent: a re-run is a no-op once the column exists and no row still
    # carries `__output__`.
    _add_columns(conn, "briefing_configs", {"output": "TEXT NOT NULL DEFAULT 'talk'"})
    _backfill_briefing_output(conn)

    # Briefing configs: explicit display `title`. Empty means "derive from the
    # briefing name", which reproduces the previous behaviour for every
    # existing row — no backfill needed.
    _add_columns(conn, "briefing_configs", {"title": "TEXT NOT NULL DEFAULT ''"})

    # Briefing configs: an administrator's hold, separate from the owner's
    # `enabled`. Only an administrator sets or lifts it.
    _add_columns(conn, "briefing_configs", {"admin_hold_at": "TEXT", "admin_hold_by": "TEXT"})

    # Knowledge facts dedup: invalidate older duplicate current facts so the
    # partial unique index in schema.sql can be created without IntegrityError
    # on legacy DBs written before ISSUE-042's fix landed. Keeps the newest id
    # per (user_id, subject, predicate, object) group as current; older rows
    # get valid_until = today so they stay in the historical record.
    try:
        conn.execute("""
            UPDATE knowledge_facts
            SET valid_until = date('now'), updated_at = datetime('now')
            WHERE valid_until IS NULL
              AND id NOT IN (
                  SELECT MAX(id) FROM knowledge_facts
                  WHERE valid_until IS NULL
                  GROUP BY user_id, subject, predicate, object
              )
        """)
    except sqlite3.OperationalError:
        pass  # Table doesn't exist yet (fresh install before schema.sql runs)

    # Task event stream table (task-event-streaming spec). Created here for
    # existing DBs; schema.sql also has it for fresh installs. The cascade
    # clause is decorative (PRAGMA foreign_keys is unset) — events are
    # hand-deleted in cleanup_old_tasks and delete_task_events.
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_events (
                id          INTEGER PRIMARY KEY,
                task_id     INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                seq         INTEGER NOT NULL,
                kind        TEXT NOT NULL,
                payload     TEXT NOT NULL DEFAULT '{}',
                created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                UNIQUE (task_id, seq)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_events_task_seq "
            "ON task_events (task_id, seq)"
        )
    except sqlite3.OperationalError:
        pass

    # Web chat rooms (web chat surface). Created here for existing DBs;
    # schema.sql also has it for fresh installs. Each room's token is the
    # conversation_token used by its tasks, so each room gets its own
    # CHANNEL.md + sleep-cycle handling.
    try:
        # `token` is NOT globally unique: a shared Talk room (one Nextcloud
        # conversation) has one handle row per participant so it can surface in
        # each member's web room list (ISSUE-134). Uniqueness is per (user, token).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS web_chat_rooms (
                id          INTEGER PRIMARY KEY,
                user_id     TEXT NOT NULL,
                token       TEXT NOT NULL,
                name        TEXT NOT NULL,
                archived    INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE (user_id, token)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_chat_rooms_user "
            "ON web_chat_rooms (user_id, archived, id)"
        )
        # Per-user sidebar tint (ISSUE-433). Backfilled on an existing table the
        # same way the `rooms` columns above are, and after the CREATE for the
        # same reason: the table has to exist before the ALTER. NOT NULL with a
        # '' default, so an existing row reads as "no colour" rather than NULL —
        # `_row_to_web_chat_room` maps '' to None either way, but the default
        # keeps the column's contract identical on a fresh install and on a
        # migrated one.
        _add_columns(
            conn, "web_chat_rooms", {
                "color": "TEXT NOT NULL DEFAULT ''",
                # Show a hidden email thread room in the main list anyway
                # (hidden email threads, stage 6). 0 on every existing handle,
                # so threads move into the collapsed group on upgrade.
                "listed": "INTEGER NOT NULL DEFAULT 0",
                "push_notifications": "TEXT NOT NULL DEFAULT 'default'",
            }
        )
        # Unsolicited (bot-delivered) messages posted into a web chat room —
        # alerts, the verbose execution log, and any notification routed to the
        # `web` surface. Distinct from task-backed chat turns (which live in
        # `tasks`): these have no originating user prompt, so they render as a
        # single system message merged into the room transcript by time.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS web_chat_messages (
                id          INTEGER PRIMARY KEY,
                user_id     TEXT NOT NULL,
                token       TEXT NOT NULL,
                role        TEXT NOT NULL DEFAULT 'system',
                title       TEXT,
                text        TEXT NOT NULL,
                created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_chat_messages_token "
            "ON web_chat_messages (token, id)"
        )
    except sqlite3.OperationalError:
        pass

    # Unified Talk / web room sync (surface-independent room registry).
    # Created here for existing DBs; schema.sql also has these for fresh
    # installs. The cascade clauses are decorative (PRAGMA foreign_keys unset).
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rooms (
                token       TEXT PRIMARY KEY,
                user_id     TEXT NOT NULL,
                name        TEXT,
                origin      TEXT NOT NULL,
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                archived    INTEGER NOT NULL DEFAULT 0,
                model       TEXT,
                effort      TEXT,
                brain       TEXT,
                provider    TEXT
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_rooms_user ON rooms (user_id, archived)")
        # Backfill the per-room model / effort / brain columns on an existing
        # rooms table (created by an earlier build without them). Placed here,
        # after the CREATE, so the table exists before the ALTER.
        _add_columns(conn, "rooms", {
            "model": "TEXT",
            "effort": "TEXT",
            "brain": "TEXT",
            "model_namespace": "TEXT",
            # model-catalogue D22. NULL = the brain's default provider.
            "provider": "TEXT",
        })
        # Per-user room membership (ISSUE-134). A room is shared (one token, one
        # transcript) but each participant has a membership row; web visibility is
        # resolved through this, not the single-owner `rooms.user_id`.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS room_members (
                room_token  TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                user_id     TEXT NOT NULL,
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (room_token, user_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_room_members_user "
            "ON room_members (user_id)"
        )
        # Per-user "hide this room" tombstone, the whole of a hide: the
        # `room_members` row stays, since whoever hid a room still reads it.
        # Written on hide, consulted by `list_member_rooms` (excluded from the
        # web list even while a member), and cleared when they unarchive the
        # room or join it anew (`add_room_member`).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS room_dismissals (
                room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                user_id      TEXT NOT NULL,
                dismissed_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (room_token, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS room_bindings (
                room_token   TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                surface      TEXT NOT NULL,
                surface_ref  TEXT NOT NULL,
                created_at   TEXT NOT NULL DEFAULT (datetime('now')),
                external_name TEXT,
                PRIMARY KEY (room_token, surface)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_room_bindings_ref "
            "ON room_bindings (surface, surface_ref)"
        )
        if _add_columns(conn, "room_bindings", {"external_name": "TEXT"}):
            # A Talk binding's last-seen name starts as the room's own: the old
            # writers renamed from Talk within one poll, so the two agree. A
            # WhatsApp group's subject was taken only on a roster frame, so a
            # web rename can be standing there, and NULL reads as unknown.
            conn.execute(
                "UPDATE room_bindings SET external_name = "
                "(SELECT name FROM rooms WHERE rooms.token = room_bindings.room_token) "
                "WHERE surface = 'talk'"
            )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id            INTEGER PRIMARY KEY,
                room_token    TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                role          TEXT NOT NULL,
                body          TEXT NOT NULL,
                title         TEXT,
                task_id       INTEGER,
                origin_surface TEXT NOT NULL,
                external_ids  TEXT,
                attachments   TEXT,
                attachment_paths TEXT,
                created_at    TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # Existing deploys: the transcript has to keep showing that a turn
        # carried a file after retention deletes the `tasks` row holding the
        # paths, so the display names live on the message row too — and, for
        # the ones that sit in the sender's own workspace, the path the chip
        # links at.
        _add_columns(conn, "messages", {
            "delivery_reference": "TEXT",
            "attachments": "TEXT",
            "attachment_paths": "TEXT",
            "client_msg_id": "TEXT",
        })
        # Who wrote the row. A room bound to several surfaces is multi-human by
        # construction, so a transcript with no author has to guess, and the
        # guess ("the reader") is wrong for every co-member and every external
        # sender. Two columns because "a known istota user" and "an arbitrary
        # external label" are different kinds of thing and only the second needs
        # sanitizing — see the schema.sql comment. No index: projected, never
        # filtered.
        _add_columns(conn, "messages", {
            "author_user_id": "TEXT",
            "author_label": "TEXT",
            # The `room_participants` row that wrote the turn (multiplayer D1);
            # backfilled by `_migrate_room_participants`.
            "author_participant_id": "INTEGER",
        })
        # The citation, so the transcript can render a reply as a reply after
        # retention has deleted the task row that also carries it.
        _add_columns(conn, "messages", {"reply_to_message_id": "INTEGER"})
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_room ON messages (room_token, id)")
        # A retry of a send the client gave up on but the server accepted must
        # resolve to the first turn rather than a second one. Partial, so the
        # rows that carry no key (every surface but web, and any web client
        # predating it) are unconstrained. Distinct columns from idx_messages_ext,
        # so the two do not interact.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_client_msg "
            "ON messages (room_token, client_msg_id) "
            "WHERE client_msg_id IS NOT NULL"
        )
        # Correct an existing deploy's looser index in place. The original keyed
        # on (room_token, origin_surface, role, task_id); drop it so the tighter
        # (room_token, role, task_id) form below replaces it (CREATE IF NOT
        # EXISTS alone would keep the stale definition).
        # Index by position, not name: _run_migrations also runs under init_db's
        # plain (non-Row-factory) connection, where row["sql"] would raise.
        _old_ext = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_messages_ext'"
        ).fetchone()
        if _old_ext and _old_ext[0] and "origin_surface" in _old_ext[0]:
            conn.execute("DROP INDEX idx_messages_ext")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_ext "
            "ON messages (room_token, role, task_id) "
            "WHERE task_id IS NOT NULL"
        )
        # Read cursors are per (room, surface, user) — an unread badge in one
        # member's web view isn't cleared by another member reading (ISSUE-134).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS room_read_state (
                room_token  TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                surface     TEXT NOT NULL,
                user_id     TEXT NOT NULL DEFAULT '',
                last_read_message_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (room_token, surface, user_id)
            )
        """)
        # Per-user message bookmarks ("stars", web UI). Rooms are shared, so
        # stars are keyed per (message, user) — one member's star never shows
        # for another. The FK cascade is decorative (PRAGMA foreign_keys
        # unset); delete_web_chat_room hand-deletes matching rows.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS message_stars (
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                user_id    TEXT NOT NULL,
                starred_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (message_id, user_id)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_message_stars_user "
            "ON message_stars (user_id, message_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS _migration_state (
                name        TEXT PRIMARY KEY,
                applied_at  TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # User-scoped Nextcloud OAuth pair, encrypted with the *web-only* key
        # (ISTOTA_WEB_TOKEN_KEY — not the shared ISTOTA_SECRET_KEY). Written and
        # decrypted only by the web process (istota.webui.tokens); the scheduler
        # reads nothing here. expires_at is plaintext ISO UTC so refresh checks
        # don't need a decrypt.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS web_user_tokens (
                user_id       TEXT PRIMARY KEY,
                access_token  TEXT NOT NULL,
                refresh_token TEXT NOT NULL,
                expires_at    TEXT NOT NULL,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # Mid-flight steering channel (`!steer`). Created here for existing DBs;
        # schema.sql also has it for fresh installs. The cascade clause is
        # decorative (PRAGMA foreign_keys unset).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_steers (
                id           INTEGER PRIMARY KEY,
                task_id      INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                seq          INTEGER NOT NULL,
                text         TEXT NOT NULL,
                user_id      TEXT NOT NULL,
                source       TEXT NOT NULL,
                status       TEXT NOT NULL DEFAULT 'pending',
                created_at   TEXT NOT NULL DEFAULT (datetime('now')),
                consumed_at  TEXT,
                UNIQUE (task_id, seq)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_steers_pending "
            "ON task_steers (task_id, status, seq)"
        )
        # Shared (cross-user) KV store. Created here for existing DBs; schema.sql
        # also has it for fresh installs. Admin-gated at the caller — the table
        # itself does no auth (see shared_kv_* below + Config.is_shared_kv_writer).
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shared_kv (
                namespace  TEXT NOT NULL,
                key        TEXT NOT NULL,
                value      TEXT NOT NULL,
                written_by TEXT,
                updated_at TEXT DEFAULT (datetime('now')),
                PRIMARY KEY (namespace, key)
            )
        """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_shared_kv_ns ON shared_kv(namespace)"
        )
        # Cron bookkeeping for module-owned shared briefing blocks.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS briefing_shared_block_state (
                name         TEXT PRIMARY KEY,
                last_run_at  TEXT
            )
        """)
        # Admin-editable shared briefing block definitions (admin-shared-briefing-
        # blocks spec). Seeded once from config, DB-wins thereafter. Created here
        # for existing DBs; schema.sql also has it for fresh installs.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shared_block_configs (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT NOT NULL UNIQUE,
                cron        TEXT NOT NULL,
                title       TEXT NOT NULL DEFAULT '',
                directive   TEXT,
                render_mode TEXT NOT NULL DEFAULT 'synthesis',
                enabled     INTEGER NOT NULL DEFAULT 1,
                trusted     INTEGER NOT NULL DEFAULT 0,
                sources     TEXT NOT NULL DEFAULT '[]',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
        """)
    except sqlite3.OperationalError:
        pass

    # Profile pictures. Created here for existing DBs; schema.sql also has both
    # (with the full commentary) for fresh installs. Deliberately outside the
    # try/except above: that block swallows OperationalError, and a swallowed
    # failure here is a daemon that 500s on /me rather than one that says so.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_avatars (
            user_id      TEXT NOT NULL,
            source       TEXT NOT NULL,
            mime         TEXT NOT NULL DEFAULT 'image/webp',
            content_hash TEXT NOT NULL DEFAULT '',
            image        BLOB,
            remote_etag  TEXT NOT NULL DEFAULT '',
            checked_at   TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at   TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, source)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_avatar (
            id           INTEGER PRIMARY KEY CHECK (id = 1),
            mime         TEXT NOT NULL DEFAULT 'image/webp',
            content_hash TEXT NOT NULL,
            image        BLOB NOT NULL,
            updated_at   TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )

    # Before anything below writes a `messages` row: those writers take their
    # id from this counter.
    _migrate_id_high_water(conn)
    _migrate_processed_emails_uidvalidity(conn)
    _migrate_unified_rooms(conn)
    _migrate_scheduled_transcript_cleanup(conn)
    _migrate_nonconversational_transcript_cleanup(conn)
    _migrate_web_chat_rooms_peruser(conn)
    _migrate_room_read_state_peruser(conn)
    _migrate_room_members(conn)
    # Last of the `messages` migrations, so it does not attribute rows the
    # cleanup passes above are about to delete. Ordering only — deliberately not
    # gated on their markers: those re-arm on failure, and blocking attribution
    # behind an unrelated retry would leave every transcript unattributed for as
    # long as that failure persists. Attributing a row that a later re-run then
    # deletes costs nothing.
    _migrate_messages_author(conn)
    _migrate_messages_fts(conn)
    # After the author backfill, which is what it reads.
    _migrate_room_participants(conn)
    _migrate_drop_room_data_grants(conn)
    _migrate_private_replies(conn)
    _migrate_room_policy(conn)
    _migrate_room_veto(conn)
    _migrate_room_epochs(conn)
    _migrate_email_thread_members(conn)
    _migrate_groups(conn)
    _migrate_group_management(conn)
    _migrate_system_groups(conn)
    _migrate_group_briefings(conn)
    _migrate_room_group(conn)
    _migrate_group_owned_rooms(conn)
    _migrate_room_incognito(conn)
    _migrate_room_answered_unknown(conn)
    _migrate_group_run_rooms(conn)
    # After every migration that shapes a room, since the backfill reads them
    # all through `default_web_room`: membership (a shared room judged private
    # is the one ISSUE-473 keeps out), `room_participants` and
    # `rooms.incognito`. Run before any of them, it failed on every upgrade from
    # before those existed and pinned a restart later (ISSUE-1254).
    _migrate_default_room(conn)
    # ISSUE-612. Nothing to backfill: no earlier row recorded its mail.
    _add_columns(conn, "messages", {"outgoing_mail": "TEXT"})
    # Hidden email threads, stage 3. A row from before it renders the card from
    # the wrapper alone, so nothing is backfilled.
    _add_columns(conn, "messages", {"received_mail": "TEXT"})
    # ISSUE-644. An earlier note keeps rendering from its body alone.
    _add_columns(conn, "messages", {"email_note": "TEXT"})
    # Location share map cards. An earlier answer carries no card.
    _add_columns(conn, "messages", {"location_shares": "TEXT"})
    # ISSUE-1531.
    _add_columns(conn, "messages", {"steered_task_id": "INTEGER"})
    _migrate_messages_steered_task(conn)
    # Approval records. A task still inside retention is recorded when it goes;
    # what an earlier clean-up deleted is not recoverable.
    _add_columns(conn, "messages", {"approval": "TEXT"})
    # Email on rooms, stage 2. Nothing to backfill: no earlier task was asked
    # whether its host was on the message.
    _add_columns(conn, "tasks", {"host_absent": "INTEGER NOT NULL DEFAULT 0"})
    # #675. Nothing to backfill: no earlier task could decline.
    _add_columns(conn, "tasks", {"declinable": "INTEGER NOT NULL DEFAULT 0"})
    _add_columns(conn, "tasks", {"keeper_answer": "TEXT"})
    # ISSUE-1188; see schema.sql. A confirmed row already locked or running
    # has had its re-run's claim, so its next one purges.
    if _add_columns(conn, "tasks", {"confirmed_claims": "INTEGER NOT NULL DEFAULT 0"}):
        conn.execute(
            "UPDATE tasks SET confirmed_claims = 1 "
            "WHERE confirmed_at IS NOT NULL AND status IN ('locked', 'running')"
        )
    # ISSUE-1125. A row refused before this reads as connected until its next refresh.
    _add_columns(conn, "google_oauth_tokens", {"refused_at": "TEXT", "refused_reason": "TEXT"})
    # ISSUE-1207. NULL is a token minted for the whole stored grant, which every
    # earlier row's is.
    _add_columns(conn, "google_oauth_tokens", {"access_scopes": "TEXT"})

    # Encrypt any plaintext Google OAuth tokens at rest. Idempotent --
    # rows already in Fernet form (the new write path) are detected via
    # decrypt-or-fail and skipped. No-op on fresh installs (table not
    # created until schema.sql runs below) and on deployments without
    # $ISTOTA_SECRET_KEY (the read path will fail loudly so operators
    # notice and the user re-auths).
    _migrate_google_oauth_encryption(conn)

    conn.executescript("""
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
    """)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS credential_bindings (
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            hosts TEXT NOT NULL,
            headers TEXT NOT NULL,
            revealable INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, name)
        );
    """)
    _add_columns(conn, "credential_bindings", {"kind": "TEXT NOT NULL DEFAULT 'value'"})
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='istota_kv'").fetchone():
        # Preserve the old source until the final import has compared ownership.
        conn.execute("""UPDATE credential_bindings SET source='local' WHERE source='vault'
            AND user_id IN (SELECT user_id FROM istota_kv
                            WHERE namespace='_credential_migration' AND key='vault_retired')""")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS signup_tags (
            tag TEXT PRIMARY KEY, user_id TEXT NOT NULL, slug TEXT NOT NULL,
            reserved_at TEXT NOT NULL DEFAULT (datetime('now')),
            opened_at TEXT DEFAULT (datetime('now')),
            task_minted_at TEXT, closed_at TEXT, UNIQUE(user_id, slug)
        );
        CREATE INDEX IF NOT EXISTS idx_signup_tags_user ON signup_tags(user_id, slug);
        CREATE TABLE IF NOT EXISTS signup_emails (
            id INTEGER PRIMARY KEY, tag TEXT NOT NULL REFERENCES signup_tags(tag),
            user_id TEXT NOT NULL, sender TEXT NOT NULL, subject TEXT NOT NULL,
            body TEXT NOT NULL, received_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_signup_emails_tag ON signup_emails(tag, id);
    """)
    if "reserved_at" not in {row[1] for row in conn.execute("PRAGMA table_info(signup_tags)")}:
        conn.execute("ALTER TABLE signup_tags ADD COLUMN reserved_at TEXT")
        conn.execute("UPDATE signup_tags SET reserved_at = datetime('now')")
    _migrate_email_aliases(conn)
    # Pure DDL with no marker — see the docstring. Last because it depends on
    # nothing above it.
    _migrate_notifications(conn)
    _migrate_push_tables(conn)
    _migrate_location_ingest_tokens(conn)
    _migrate_quick_note_keys(conn)
    _migrate_shared_sources(conn)
    _migrate_shared_feed_cache(conn)
    _migrate_istota_events(conn)
    _migrate_received_invitations(conn)
    _backfill_received_invitation_calendars(conn)
    _migrate_device_tokens(conn)
    _migrate_mobile_auth_requests(conn)
    _migrate_mobile_pairings(conn)
    _migrate_notifications_push_pending(conn)
    # Same shape: pure DDL, no marker, no transaction of its own.
    _migrate_profile_generation(conn)
    # Same shape again.
    _migrate_user_profile_managed_fields(conn)
    _migrate_correspondent_scopes(conn)
    _migrate_weak_turn_scopes(conn)
    _migrate_relics_data_version(conn)
    _migrate_relic_share_audience(conn)
    # After the schema-creating migrations and before `executescript`, which is
    # what makes it one-way: `schema.sql` no longer declares the table, so
    # nothing recreates what this drops.
    _migrate_drop_retired_vault_table(conn)
    # Same position and the same one-way reasoning: schema.sql declares only
    # the replacement table.
    _migrate_relay_blocks(conn)
    # Rebuilds `message_relays` in place; recreates its indexes itself, so the
    # open-pair constraint is never absent between this and `schema.sql`.
    _migrate_message_relays_surfaces(conn)
    # The request table the relays point at, for the same reason and in the
    # same way: a CHECK cannot be altered, so it is rebuilt.
    _migrate_skill_request_room_kinds(conn)
    _migrate_skill_request_purchase_kind(conn)
    _rebuild_skill_request_kinds(conn, "recovery_fill")
    _rebuild_skill_request_kinds(conn, "location_share")
    _rebuild_skill_request_kinds(conn, "assignment_activation")
    _rebuild_skill_request_kinds(conn, "secret_link")
    _rebuild_skill_request_kinds(conn, "outbound_url")
    _migrate_network_requests_admin(conn)
    _migrate_secret_links_checks(conn)
    # Reads the `scheduled_jobs` columns added above. Its own transaction.
    _migrate_egress_seed_open(conn)
    _migrate_egress_retire_subjects(conn)
    _migrate_departed_room_members(conn)
    _migrate_hidden_room_members(conn)
    _migrate_archived_rooms_per_user(conn)
    _migrate_assignment_home_room(conn)
    _migrate_task_completed_at(conn)
    # And then the inbox's one-shot seed, which needs that table to exist. It
    # takes a transaction of its own, so it commits whatever the migrations
    # above left open first (ISSUE-261); nothing after it depends on the
    # inherited one, which is the other reason it goes last.
    _backfill_notifications(conn)


def _resolve_schema_path() -> Path:
    """Locate schema.sql for both a source checkout and an installed wheel.

    In a source checkout db.py lives at ``<repo>/src/istota/db.py`` and the
    schema is ``<repo>/schema.sql`` (``parent.parent.parent``). In a non-editable
    install (``uv tool install`` / pip wheel) there is no repo root — the schema
    is force-included into the package as ``istota/schema.sql`` (``parent``).
    Prefer the packaged copy, fall back to the source-tree copy.
    """
    here = Path(__file__).resolve().parent
    candidates = [
        here / "schema.sql",              # packaged wheel (force-include)
        here.parent.parent / "schema.sql",  # source checkout: <repo>/schema.sql
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    # Nothing found — return the packaged path so the FileNotFoundError names the
    # location an installed user would expect.
    return candidates[0]


def _migrate_room_binding_uniqueness(conn: sqlite3.Connection) -> None:
    """Refuse ambiguous legacy bindings before any upgrade mutates the DB."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_bindings'",
    ).fetchone():
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        ambiguous = conn.execute(
            "SELECT surface, surface_ref FROM room_bindings "
            "GROUP BY surface, surface_ref HAVING count(*) > 1 LIMIT 1",
        ).fetchone()
        if ambiguous:
            raise RuntimeError(
                "ambiguous room bindings: resolve duplicate (surface, surface_ref) "
                "rows in room_bindings before retrying the upgrade"
            )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_room_bindings_unique_ref "
            "ON room_bindings (surface, surface_ref)"
        )


_MESSAGES_FTS_DDL = """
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
"""


def _migrate_messages_fts(conn: sqlite3.Connection) -> None:
    """Build the transcript index once, atomically with its write triggers."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages'").fetchone():
        return
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Recheck under the writer lock if two processes initialized together.
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone():
            statement = ""
            for line in _MESSAGES_FTS_DDL.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild')")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


#: The schema level this code migrates a database to, stamped into the file
#: header as `PRAGMA user_version` by `init_db`. Raise it by one in the commit
#: that adds a migration an older release cannot run against: a rollback's older
#: image then refuses the database rather than running its own migrations over a
#: schema it does not know. An additive column an older reader ignores does not
#: need a bump. 3: received invitations are read from `calendar` only, and
#: the flat columns an older image lists from are no longer written.
SCHEMA_VERSION = 3


class SchemaTooNew(Exception):
    """The database was stamped by a newer istota than this one."""

    def __init__(self, found: int, known: int) -> None:
        self.found = found
        self.known = known
        super().__init__(
            f"the database is at schema {found}, written by a newer istota; "
            f"this one knows schema {known}"
        )


def _schema_refusal(conn: sqlite3.Connection) -> SchemaTooNew | None:
    found = conn.execute("PRAGMA user_version").fetchone()[0]
    if found > SCHEMA_VERSION:
        return SchemaTooNew(found, SCHEMA_VERSION)
    return None


def check_schema_version(db_path: Path) -> SchemaTooNew | None:
    """The refusal `init_db` would raise for this database, without migrating it.

    Reads the header only, read-only, and answers None for a missing database.
    """
    if not database_present(db_path):
        return None
    with sqlite_util.connect_read_only(Path(db_path)) as conn:
        return _schema_refusal(conn)


def init_db(db_path: Path) -> None:
    """Initialize database with schema.

    Raises `SchemaTooNew`, before any migration, for a database a newer release
    stamped.
    """
    schema_path = _resolve_schema_path()
    # timeout=30.0 to match `get_db`, not sqlite3's 5s default. Migrations run
    # against a live daemon — the auto-update script calls this from its own
    # process while the services are still up — and the uidvalidity rebuild
    # takes a write lock of its own after committing the earlier migrations
    # (ISSUE-261). A 5s budget turns ordinary writer contention into a rebuild
    # that logs a warning and leaves the schema unmigrated.
    with sqlite3.connect(db_path, timeout=30.0) as conn:
        # First, before the journal mode or anything else writes to the file.
        refusal = _schema_refusal(conn)
        if refusal is not None:
            raise refusal
        # WAL is set ONCE here, not on every get_db open. journal_mode is
        # persistent in the SQLite file header, so re-issuing it per
        # connection only buys a needless write-lock acquisition that races
        # sibling readers (the dispatch-loop stall root cause). istota.db is
        # on local disk, so WAL's mmap'd -shm is safe (unlike the per-user
        # module DBs, which historically lived on the FUSE mount).
        conn.execute("PRAGMA journal_mode=WAL")
        # Migrations read rows by column name (e.g. the unified-rooms backfill),
        # so this connection needs the same Row factory the runtime get_db path
        # uses — a raw connection yields tuples and name-indexing raises
        # TypeError mid-migration (crashed init on upgrade DBs that already held
        # completed tasks). Row supports both name and positional access, so it's
        # a safe superset for every migration step.
        conn.row_factory = sqlite3.Row
        # Run migrations first so new columns exist before schema creates indexes on them
        _migrate_room_binding_uniqueness(conn)
        _run_migrations(conn)
        conn.executescript(schema_path.read_text())
        # Raised, never lowered: the check above has already refused a higher one.
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


@contextmanager
def get_db(
    db_path: Path, *, busy_timeout_ms: int | None = None
) -> Iterator[sqlite3.Connection]:
    """Get database connection with row factory.

    ``busy_timeout_ms`` overrides the default 30s lock wait — pass a small
    value (e.g. 2000) for the main dispatch loop's read-only scans so a lock
    held past that budget raises ``OperationalError`` (caller skips the tick)
    instead of blocking the loop for 30s and tripping the stall watchdog.
    """
    # timeout=30.0 waits up to 30s for locks instead of failing immediately, and
    # is itself what installs the busy handler — `busy_timeout_ms` overrides it
    # for this connection. journal_mode is NOT re-issued here; see sqlite_util.
    # synchronous is a per-connection setting (not stored in the file header),
    # so it is set each open; NORMAL is the safe, faster choice under WAL.
    with sqlite_util.open_db(
        db_path,
        timeout=30.0,
        busy_timeout_ms=busy_timeout_ms,
        foreign_keys=False,
        synchronous="NORMAL",
        commit=True,
    ) as conn:
        yield conn


def database_present(db_path: "Path | str | None") -> bool:
    """Whether `db_path` names an existing database file.

    `sqlite3.connect` creates a missing file, and `Config.db_path` defaults to
    the relative `data/istota.db`, so opening one to find out leaves a stray
    database in the cwd (ISSUE-570, ISSUE-571).
    """
    return bool(db_path) and Path(db_path).is_file()


@contextmanager
def get_db_if_present(
    db_path: "Path | str | None", conn: "sqlite3.Connection | None" = None,
) -> Iterator["sqlite3.Connection | None"]:
    """The caller's connection, else one on an existing database, else None.

    For the optional reads and writes that open the framework database only
    when no connection was passed: a missing database means there is nothing
    to read, and nowhere a write could matter, since a real task's row lives
    in that database. Each caller skips on None.
    """
    if conn is not None:
        yield conn
        return
    if not database_present(db_path):
        yield None
        return
    with get_db(Path(db_path)) as opened:
        yield opened


def find_task_by_talk_message_id(
    conn: sqlite3.Connection, talk_message_id: int, conversation_token: str | None,
) -> int | None:
    """The task already created for this Talk message in this conversation, or None."""
    row = conn.execute(
        "SELECT id FROM tasks WHERE talk_message_id = ? AND conversation_token = ?",
        (talk_message_id, conversation_token),
    ).fetchone()
    return int(row[0]) if row else None


def _new_task_is_incognito(
    conn: sqlite3.Connection, token: str | None, parent_task_id: int | None,
) -> bool:
    """Whether a task being created belongs to an incognito room (ISSUE-892).

    Asked here rather than by each producer, so a subtask, a retry, a cron job
    aimed at the room and whatever is added next cannot leave it out. A parent's
    flag counts on its own, for a child that carries no room.
    """
    if token and room_is_incognito(conn, token):
        return True
    if parent_task_id is None:
        return False
    row = conn.execute(
        "SELECT incognito FROM tasks WHERE id = ?", (parent_task_id,),
    ).fetchone()
    return bool(row and row[0])


def create_task(
    conn: sqlite3.Connection,
    prompt: str = "",
    user_id: str = "",  # not a usable default — see the guard below
    source_type: str = "cli",
    conversation_token: str | None = None,
    parent_task_id: int | None = None,
    is_group_chat: bool = False,
    attachments: list[str] | None = None,
    priority: int = 5,
    scheduled_for: str | None = None,
    output_target: str | None = None,
    talk_message_id: int | None = None,
    reply_to_talk_id: int | None = None,
    reply_to_content: str | None = None,
    reply_to_message_id: int | None = None,
    # Multiplayer D2/D3: the guest this task answers (emissary mode), and who
    # reads the room. Written only by `record_inbound`.
    guest_participant_id: int | None = None,
    audience: str | None = None,
    # The shared room a reply to a tagged message is linked to (ISSUE-608).
    # Written only by `record_inbound`, from the parent row.
    about_room_token: str | None = None,
    # An email thread room's turn the host is not on (`Task.host_absent`).
    # Written only by `record_inbound`, from the email poller's intake facts.
    host_absent: bool = False,
    # A friendly room's classifier turn the agent may decline (`Task.declinable`).
    # Written only by `record_inbound`, from the speech gate's decision.
    declinable: bool = False,
    # Written only by `mail.note_answers.pass_on` and a `!retry` of its task.
    keeper_answer: str | None = None,
    heartbeat_silent: bool = False,
    skip_log_channel: bool = False,
    scheduled_job_id: int | None = None,
    briefing_name: str | None = None,
    command: str | None = None,
    queue: str = "foreground",
    model: str | None = None,
    effort: str | None = None,
    brain: str | None = None,
    model_namespace: str | None = None,
    provider: str | None = None,
    talk_delivery_token: str | None = None,
    skill: str | None = None,
    skill_args: str | None = None,
    assignment_id: int | None = None,
    # A scheduled job's precheck phase, and what a precheck hands its prompt task.
    # Written only by `scheduler._create_scheduled_job_task`.
    job_phase: str = "",
    precheck_output: str | None = None,
    trigger_key: str | None = None,
    trigger_cursor: str | None = None,
    # None leaves the column's own default (3). An assignment wake passes 1:
    # the assignment's next wake is its retry.
    max_attempts: int | None = None,
) -> int:
    """Create a new task and return its ID.

    Raises ``ValueError`` for a ``user_id`` that cannot name a directory of its
    own. The column is ``TEXT NOT NULL``, which SQLite satisfies with ``''``,
    and this function used to default the parameter to ``''`` and validate
    nothing — so an unowned task row was one omitted argument away, and every
    path derived from it collapsed to the shared parent (ISSUE-402). Every
    network-facing producer already gates on membership in ``config.users``, as
    do ``istota task`` and ``istota repl``; what this covers is
    ``execute_task_interactive``, which does not, and the omitted argument
    itself. The path joins fail closed on their own — this is the second layer,
    at the source, so the row never exists rather than existing and binding
    nothing.
    """
    if not is_scopable_user_id(user_id):
        raise ValueError(
            f"create_task: user_id {user_id!r} cannot name a per-user directory; "
            "it must be a non-empty path component other than '.' or '..'."
        )
    if max_attempts is not None and max_attempts < 1:
        raise ValueError(f"create_task: max_attempts must be at least 1, not {max_attempts}")
    incognito = _new_task_is_incognito(conn, conversation_token, parent_task_id)
    if source_type == "briefing" and briefing_name:
        from istota.briefings.group_migrate import require_personal_schedule
        require_personal_schedule(conn, user_id, briefing_name)
        from istota.user_briefings import require_runnable
        require_runnable(conn, user_id, briefing_name)
    if scheduled_job_id is not None:
        from istota.briefings.group_migrate import publisher_retired
        job = get_scheduled_job(conn, scheduled_job_id)
        if job and publisher_retired(conn, job.user_id, job.name):
            raise ValueError("publisher_retired")
    # Guard against duplicate Talk messages (race between overlapping poll cycles)
    if talk_message_id is not None:
        existing = find_task_by_talk_message_id(
            conn, talk_message_id, conversation_token,
        )
        if existing is not None:
            logger.warning(
                "Duplicate talk_message_id %d in conversation %s — "
                "task %d already exists, skipping",
                talk_message_id, conversation_token, existing,
            )
            return existing

    # max_attempts is named only when set, so the schema stays the one place
    # its default is written.
    extra_columns = ", max_attempts" if max_attempts is not None else ""
    extra_values = (max_attempts,) if max_attempts is not None else ()
    cursor = conn.execute(
        f"""
        INSERT INTO tasks (
            prompt, command, user_id, source_type, conversation_token,
            parent_task_id, is_group_chat, attachments, priority, scheduled_for,
            output_target, talk_message_id, reply_to_talk_id, reply_to_content,
            reply_to_message_id, guest_participant_id, audience,
            about_room_token, host_absent, declinable, keeper_answer,
            heartbeat_silent, skip_log_channel, scheduled_job_id, briefing_name,
            queue, model, effort, brain, model_namespace, provider,
            talk_delivery_token, skill, skill_args, assignment_id, incognito,
            job_phase, precheck_output, trigger_key, trigger_cursor{extra_columns}
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{", ?" * len(extra_values)})
        RETURNING id
        """,
        (
            prompt,
            command,
            user_id,
            source_type,
            conversation_token,
            parent_task_id,
            1 if is_group_chat else 0,
            json.dumps(attachments) if attachments else None,
            priority,
            scheduled_for,
            output_target,
            talk_message_id,
            reply_to_talk_id,
            reply_to_content,
            reply_to_message_id,
            guest_participant_id,
            audience,
            about_room_token or None,
            1 if host_absent else 0,
            1 if declinable else 0,
            keeper_answer,
            1 if heartbeat_silent else 0,
            1 if skip_log_channel else 0,
            scheduled_job_id,
            briefing_name,
            queue,
            model or None,
            effort or None,
            brain or None,
            model_namespace or None,
            provider or None,
            talk_delivery_token,
            skill,
            skill_args,
            assignment_id,
            1 if incognito else 0,
            job_phase,
            precheck_output,
            trigger_key,
            trigger_cursor,
            *extra_values,
        ),
    )
    task_id = cursor.fetchone()[0]
    logger.debug("Created task %d for user %s (source: %s)", task_id, user_id, source_type)
    return task_id


# Canonical SELECT/RETURNING column list for any query that reconstructs a
# `Task` via `_row_to_task`. Update this when adding a column to `tasks`;
# `_row_to_task` will then trip an `IndexError` from any SELECT that forgot
# to include the column, surfacing the omission as a test failure rather
# than a silent `None` (see commit 027eb1a — a missed `skill, skill_args`
# in `claim_task`'s RETURNING caused a 5-minute-loop production bug).
_TASK_COLUMNS = (
    "id, status, source_type, user_id, prompt, command, "
    "conversation_token, parent_task_id, is_group_chat, attachments, "
    "result, actions_taken, execution_trace, error, confirmation_prompt, "
    "priority, attempt_count, max_attempts, created_at, completed_at, scheduled_for, "
    "output_target, talk_message_id, talk_response_id, reply_to_talk_id, "
    "reply_to_content, reply_to_message_id, "
    "guest_participant_id, audience, about_room_token, host_absent, declinable, keeper_answer, heartbeat_silent, skip_log_channel, scheduled_job_id, "
    "briefing_name, queue, confirmed_at, confirmed_claims, selected_skills, model, effort, model_used, "
    "brain, provider, model_namespace, talk_delivery_token, skill, skill_args, whatsapp_confirmation_request_id, "
    "assignment_id, incognito, job_phase, precheck_output, trigger_key, trigger_cursor"
)


def _row_to_task(row: sqlite3.Row) -> Task:
    """Convert a database row to a Task object.

    The row must include every column in `_TASK_COLUMNS`. Callers should
    use `_TASK_COLUMNS` in their SELECT/RETURNING clause; missing columns
    raise `IndexError` from `sqlite3.Row` rather than producing a silent
    `None`.
    """
    return Task(
        id=row["id"],
        status=row["status"],
        source_type=row["source_type"],
        user_id=row["user_id"],
        prompt=row["prompt"],
        command=row["command"],
        conversation_token=row["conversation_token"],
        parent_task_id=row["parent_task_id"],
        is_group_chat=bool(row["is_group_chat"]),
        attachments=json.loads(row["attachments"]) if row["attachments"] else None,
        result=row["result"],
        actions_taken=row["actions_taken"],
        execution_trace=row["execution_trace"],
        error=row["error"],
        confirmation_prompt=row["confirmation_prompt"],
        whatsapp_confirmation_request_id=row["whatsapp_confirmation_request_id"],
        priority=row["priority"],
        attempt_count=row["attempt_count"],
        max_attempts=row["max_attempts"],
        created_at=row["created_at"],
        completed_at=row["completed_at"],
        scheduled_for=row["scheduled_for"],
        output_target=row["output_target"],
        talk_message_id=row["talk_message_id"],
        talk_response_id=row["talk_response_id"],
        reply_to_talk_id=row["reply_to_talk_id"],
        reply_to_content=row["reply_to_content"],
        reply_to_message_id=row["reply_to_message_id"],
        guest_participant_id=row["guest_participant_id"],
        audience=row["audience"],
        about_room_token=row["about_room_token"],
        host_absent=bool(row["host_absent"]),
        declinable=bool(row["declinable"]),
        keeper_answer=row["keeper_answer"],
        heartbeat_silent=bool(row["heartbeat_silent"]),
        skip_log_channel=bool(row["skip_log_channel"]),
        scheduled_job_id=row["scheduled_job_id"],
        briefing_name=row["briefing_name"],
        queue=row["queue"],
        confirmed_at=row["confirmed_at"],
        confirmed_claims=row["confirmed_claims"],
        selected_skills=row["selected_skills"],
        model=row["model"],
        effort=row["effort"],
        model_used=row["model_used"],
        brain=row["brain"],
        provider=row["provider"],
        model_namespace=row["model_namespace"],
        talk_delivery_token=row["talk_delivery_token"],
        skill=row["skill"],
        skill_args=row["skill_args"],
        assignment_id=row["assignment_id"],
        incognito=bool(row["incognito"]),
        job_phase=row["job_phase"] or "",
        precheck_output=row["precheck_output"],
        trigger_key=row["trigger_key"],
        trigger_cursor=row["trigger_cursor"],
    )


# A 'running' task counts as stuck (its worker presumed dead) when its liveness
# ping has gone silent — last_heartbeat older than ``heartbeat_stuck_minutes`` —
# or, when the worker never recorded a heartbeat (legacy rows, or a worker whose
# pinger never started), when it has simply been running past
# ``stuck_running_minutes``. A live worker refreshes last_heartbeat every cycle,
# so a healthy long task is never reclaimed regardless of how long it runs
# (ISSUE-112). The fragment binds two params, in this order: heartbeat window
# then started_at window — build them with ``_stuck_running_params``.
_STUCK_RUNNING_PREDICATE = (
    "((last_heartbeat IS NOT NULL "
    "AND last_heartbeat < datetime('now', ? || ' minutes')) "
    "OR (last_heartbeat IS NULL "
    "AND started_at < datetime('now', ? || ' minutes')))"
)

# Source types whose tasks are executed inline by their creator
# (`scheduler.run_task_inline`), never by a daemon worker. The daemon must not
# claim or dispatch these — a REPL turn creates a `pending` row and runs it
# in-process, so a concurrently-running daemon worker for the same user would
# otherwise claim and double-execute it (second brain run + second deferred-op
# drain). `claim_task` is the enforcement boundary; the discovery helpers below
# exclude them too so the daemon never spawns an idle worker for an inline task.
INLINE_ONLY_SOURCE_TYPES = ("repl",)
_INLINE_ONLY_IN = ", ".join(f"'{s}'" for s in INLINE_ONLY_SOURCE_TYPES)

# Per-channel gate: one active foreground task per conversation_token.
# A pending fg task is unclaimable while another fg task in the same channel is
# locked/running. One parked on a question does not hold the room (ISSUE-1633):
# a message sent before the question was asked is no answer to it, and nothing
# but an answer or `confirmation_timeout_minutes` would let it run. If the queued
# turn asks a question of its own, that one replaces the open one
# (`confirmations.supersede_earlier_questions`).
# Tasks with no conversation_token (cron, email) and background-queue
# tasks are unaffected. References the outer query's `tasks` alias.
#
# Part of _claimable_where, which claim_task (what it will actually claim) and
# count_claimable_tasks_for_user_queue (what dispatch / the idle pre-check use
# to decide whether to spawn or poll a worker) share, so the count can never disagree
# with claimability — otherwise a worker spun up for a gated task busy-polls
# claim_task (and its stale-lock maintenance UPDATEs) until the gate clears.
_CLAIM_CHANNEL_GATE_SQL = """
            NOT (
                tasks.queue = 'foreground'
                AND tasks.conversation_token IS NOT NULL
                AND tasks.conversation_token != ''
                AND EXISTS (
                    SELECT 1 FROM tasks t2
                    WHERE t2.conversation_token = tasks.conversation_token
                    AND t2.queue = 'foreground'
                    AND t2.status IN ('locked', 'running')
                    AND t2.cancel_requested = 0
                    AND t2.id != tasks.id
                )
            )
            """

# A shared-room task parked on a question it asked its principal privately
# (multiplayer D4, ISSUE-608). Such a park is not cancelled by the principal's
# next message in the room (`cancel_pending_confirmations`): the room never saw
# the question, so its conversation is not an answer to it. A column
# rather than the private room's row, because a park with no private room goes
# to the bell and writes no row anywhere. The scheduler's park sets it
# (`set_task_private_park`); `set_task_confirmation` clears it.
PRIVATE_PARK_SQL = "tasks.private_park = 1"


def _stuck_running_params(heartbeat_stuck_minutes: int, stuck_running_minutes: int) -> tuple:
    return (f"-{heartbeat_stuck_minutes}", f"-{stuck_running_minutes}")


_CLAIM_ORDER_SQL = "priority DESC, created_at ASC"


def _claimable_where(user_id: str | None, queue: str | None) -> tuple[str, list]:
    """The WHERE clause, and its parameters, of a task `claim_task` could claim now.

    Inline-only source types (REPL) are never claimed: their creator runs them
    in-process via run_task_inline.
    """
    filters = [
        "status = 'pending'",
        f"source_type NOT IN ({_INLINE_ONLY_IN})",
        "(scheduled_for IS NULL OR scheduled_for <= datetime('now'))",
    ]
    params: list = []
    if user_id is not None:
        filters.append("user_id = ?")
        params.append(user_id)
    if queue is not None:
        filters.append("queue = ?")
        params.append(queue)
    if queue == "foreground" or queue is None:
        filters.append(_CLAIM_CHANNEL_GATE_SQL)
    return " AND ".join(filters), params


def list_claimable_tasks(conn: sqlite3.Connection, *, limit: int | None = None) -> list[Task]:
    """The tasks `claim_task` could claim now, in its order, with none claimed.

    Like `count_claimable_tasks_for_user_queue`, it does not release a stuck
    task first, so one is not listed.
    """
    where_clause, params = _claimable_where(None, None)
    cursor = conn.execute(
        f"SELECT {_TASK_COLUMNS} FROM tasks WHERE {where_clause} "
        f"ORDER BY {_CLAIM_ORDER_SQL} LIMIT ?",
        [*params, -1 if limit is None else limit],
    )
    return [_row_to_task(row) for row in cursor.fetchall()]


def claim_task(
    conn: sqlite3.Connection,
    worker_id: str,
    max_retry_age_minutes: int = 60,
    user_id: str | None = None,
    queue: str | None = None,
    stuck_running_minutes: int = 15,
    heartbeat_stuck_minutes: int = 5,
) -> Task | None:
    """Atomically claim the next available task. Returns None if no tasks available.

    Args:
        worker_id: Unique identifier for the claiming worker.
        max_retry_age_minutes: Tasks asked for longer ago than this
            (`_REQUESTED_AT_SQL`) are failed instead of retried.
        user_id: If provided, only claim tasks for this user.
        queue: If provided, only claim tasks in this queue ('foreground', 'background', 'assignment' or 'module').
        stuck_running_minutes: Fallback stuck threshold for a 'running' task that
            never recorded a heartbeat (legacy rows). Must exceed the task
            timeout, or a healthy still-running worker — especially the in-process
            native brain, which has no killable PID — gets reclaimed and a second
            worker runs a duplicate (ISSUE-112). Callers pass
            ``task_timeout_minutes`` + a grace margin.
        heartbeat_stuck_minutes: Stuck threshold once the worker has recorded a
            heartbeat — how long last_heartbeat may go silent before the worker is
            presumed dead. Small (a few missed pings); independent of the timeout.
    """
    # The same recovery the scheduler runs on its own, so a claim never fails a
    # row differently from it: one copy left `completed_at` NULL, and retention
    # never reaped what it failed (ISSUE-1171).
    fail_stuck_locked_running_tasks(
        conn, max_retry_age_minutes,
        stuck_running_minutes=stuck_running_minutes,
        heartbeat_stuck_minutes=heartbeat_stuck_minutes,
    )

    where_clause, where_params = _claimable_where(user_id, queue)
    params: list = [worker_id, *where_params]

    # Reset liveness (last_heartbeat + started_at) on claim so the new owner
    # starts with a clean slate. Without this, a task re-claimed from the
    # stuck-running path carries the dead worker's stale heartbeat into its
    # running window — until the new worker's first ping lands — and a second
    # worker calling claim_task in that window re-reclaims and re-runs it
    # (the duplicate-execution race; ISSUE-112). update_task_status('running')
    # sets started_at=now immediately after, before the row can look stuck.
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'locked', locked_at = datetime('now'), locked_by = ?,
            last_heartbeat = NULL, started_at = NULL,
            confirmed_claims = confirmed_claims + (confirmed_at IS NOT NULL)
        WHERE id = (
            SELECT id FROM tasks
            WHERE {where_clause}
            ORDER BY {_CLAIM_ORDER_SQL}
            LIMIT 1
        )
        RETURNING {_TASK_COLUMNS}
        """,
        params,
    )
    row = cursor.fetchone()
    if not row:
        return None

    return _row_to_task(row)


def get_users_with_pending_tasks(conn: sqlite3.Connection) -> list[str]:
    """Get distinct user IDs that have pending tasks ready to run."""
    cursor = conn.execute(
        f"""
        SELECT DISTINCT user_id FROM tasks
        WHERE status = 'pending'
        AND source_type NOT IN ({_INLINE_ONLY_IN})
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        """
    )
    return [row[0] for row in cursor.fetchall()]


def get_task(conn: sqlite3.Connection, task_id: int) -> Task | None:
    """Get a task by ID."""
    cursor = conn.execute(
        f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?",
        (task_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None

    return _row_to_task(row)


# Lifecycle columns for the narrow, user-scoped task read surface behind
# `istota-skill tasks` (ISSUE-237). Deliberately NOT `_TASK_COLUMNS`: that list
# exists to rebuild a full `Task` and omits `started_at`, one of the two fields
# a caller waiting on an out-of-band job actually needs. It
# also carries `prompt`, `attachments` and the whole reply/delivery block, none
# of which belong in an answer handed back to a sandboxed agent.
#
# ``conversation_token`` is included so a caller can see which room a task
# belongs to. The scope here is the user, not the room — a scheduled job's run
# and the chat asking about it are in different rooms, so a room predicate
# would break the main use — but that makes it the reader's job to notice when
# a result came from somewhere else, and it can only notice if we say.
_TASK_STATE_COLUMNS = (
    "id, status, source_type, user_id, queue, conversation_token, "
    "created_at, updated_at, started_at, completed_at, "
    "attempt_count, max_attempts, "
    "parent_task_id, scheduled_job_id, briefing_name"
)

# Prompt text is echoed back only as an identifying excerpt — enough to tell
# two of your own queued jobs apart, not a way to page prompts back out.
_TASK_PROMPT_EXCERPT_CHARS = 160


def _incognito_read_filter(
    conn: sqlite3.Connection, viewer_task_id: int | None,
) -> tuple[str, list]:
    """The SQL narrowing a task's read of other tasks across the incognito line.

    A task in an incognito room reads that room alone, and a task anywhere else
    reads no incognito task at all, so one room's answer cannot carry another's
    turns into memory. ``None`` is a read from outside any task: the operator's.
    """
    if viewer_task_id is None:
        return "", []
    viewer = conn.execute(
        "SELECT conversation_token, incognito FROM tasks WHERE id = ?", (viewer_task_id,),
    ).fetchone()
    if viewer is not None and viewer["incognito"]:
        return " AND conversation_token = ?", [viewer["conversation_token"]]
    return " AND incognito = 0", []


def task_readable_from(
    conn: sqlite3.Connection, task_id: int, viewer_task_id: int | None,
) -> bool:
    """Whether a task may read ``task_id``, by `_incognito_read_filter`. A task
    with no row has nothing to hide, and the caller's own lookup answers it."""
    if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,)).fetchone() is None:
        return True
    clause, params = _incognito_read_filter(conn, viewer_task_id)
    return conn.execute(
        f"SELECT 1 FROM tasks WHERE id = ?{clause}", (task_id, *params),
    ).fetchone() is not None


def get_task_state_for_user(
    conn: sqlite3.Connection, task_id: int, user_id: str,
    *, viewer_task_id: int | None = None,
) -> dict | None:
    """Read one task's lifecycle state and result, scoped to its owner.

    ``user_id`` is a mandatory ownership predicate, not an optional filter:
    this backs a read surface reachable from a task, so a caller must never be
    able to name another user's task id and learn anything about it. Returns
    ``None`` both when the task does not exist and when it belongs to someone
    else, so the surface is not an existence oracle for task ids.

    Returns a plain dict rather than a ``Task`` because one of the two most
    useful fields here, ``started_at``, is not on the dataclass.
    ``viewer_task_id`` is the calling task, for `_incognito_read_filter`.
    """
    clause, clause_params = _incognito_read_filter(conn, viewer_task_id)
    cursor = conn.execute(
        f"SELECT {_TASK_STATE_COLUMNS}, result, error, "
        f"substr(prompt, 1, {_TASK_PROMPT_EXCERPT_CHARS}) AS prompt_excerpt "
        f"FROM tasks WHERE id = ? AND user_id = ?{clause}",
        (task_id, user_id, *clause_params),
    )
    row = cursor.fetchone()
    return dict(row) if row else None


def list_recent_tasks_for_user(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    since: str | None = None,
    parent_task_id: int | None = None,
    status: str | None = None,
    source_type: str | None = None,
    limit: int = 20,
    viewer_task_id: int | None = None,
) -> list[dict]:
    """List a user's own recent tasks, newest first.

    The index view for the read surface above: it answers "did the subtask /
    scheduled run I kicked off finish yet", so it carries no ``result`` column
    — a caller reads one result with ``get_task_state_for_user``. Returning
    them here would page every stored result body back through a single
    response.

    ``since`` is compared against ``created_at``, which SQLite writes as a UTC
    ``YYYY-MM-DD HH:MM:SS`` string; pass the same shape.
    """
    query = f"SELECT {_TASK_STATE_COLUMNS}, " \
            f"substr(prompt, 1, {_TASK_PROMPT_EXCERPT_CHARS}) AS prompt_excerpt " \
            "FROM tasks WHERE user_id = ?"
    params: list = [user_id]

    if since:
        query += " AND created_at >= ?"
        params.append(since)
    if parent_task_id is not None:
        query += " AND parent_task_id = ?"
        params.append(parent_task_id)
    if status:
        query += " AND status = ?"
        params.append(status)
    if source_type:
        query += " AND source_type = ?"
        params.append(source_type)

    # id DESC, not created_at DESC: created_at has one-second granularity, so
    # two tasks queued in the same second (a parent and its subtask) would come
    # back in arbitrary order.
    clause, clause_params = _incognito_read_filter(conn, viewer_task_id)
    query += clause
    params.extend(clause_params)

    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)

    return [dict(row) for row in conn.execute(query, params).fetchall()]


SUBTASK_DEPTH_HARD_CAP = 100


def get_subtask_depth(conn: sqlite3.Connection, task_id: int) -> int:
    """Walk parent_task_id chain and return how deep `task_id` sits.

    A user-initiated task (no parent) returns 0; its first child returns 1, etc.
    Capped at SUBTASK_DEPTH_HARD_CAP to terminate on pathological chains;
    callers should treat the cap as "very deep, refuse further work."
    """
    depth = 0
    current = task_id
    while depth < SUBTASK_DEPTH_HARD_CAP:
        row = conn.execute(
            "SELECT parent_task_id FROM tasks WHERE id = ?", (current,),
        ).fetchone()
        if row is None or row["parent_task_id"] is None:
            return depth
        current = row["parent_task_id"]
        depth += 1
    return depth


def update_task_prompt(conn: sqlite3.Connection, task_id: int, prompt: str) -> None:
    """Replace a task's stored prompt, for the voice-note transcript (ISSUE-611)."""
    conn.execute("UPDATE tasks SET prompt = ? WHERE id = ?", (prompt, task_id))


def replace_voice_notes_in_turn(
    conn: sqlite3.Connection,
    task_id: int,
    *,
    stand_in: str,
    transcript: str,
    drop_indexes: "set[int]",
    attachment_count: int,
) -> int | None:
    """Put a voice note's transcript into its task's stored user turn (ISSUE-613).

    The one place a stored user row is edited after the fact. The body becomes
    `transcript` when it is still the transport's `stand_in`, and gains it on a
    line of its own otherwise, so typed text is kept; a body already holding
    it is left alone, so a second completion does not repeat it. `drop_indexes` are
    positions in the task's attachment list, which the row's `attachments` and
    `attachment_paths` mirror; a row whose list is not that length is left
    with its chips rather than losing the wrong one. Both columns are written
    as lists, `[]` included, because the history reader falls back to the task
    row's paths for a NULL column and would bring the chip back. Returns the
    row id, or None when the task stored no user row.
    """
    row = conn.execute(
        "SELECT id, body, attachments, attachment_paths FROM messages "
        "WHERE task_id = ? AND role = 'user' ORDER BY id LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    body = row["body"] or ""
    if transcript in body:
        new_body = body
    elif body.strip() == stand_in.strip():
        new_body = transcript
    else:
        new_body = f"{body}\n\n{transcript}"

    def _items(raw: str | None) -> list | None:
        try:
            items = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None
        return items if isinstance(items, list) else None

    names = _items(row["attachments"])
    paths = _items(row["attachment_paths"])
    attachments, attachment_paths = row["attachments"], row["attachment_paths"]
    if names is not None and len(names) == attachment_count:
        if paths is None or len(paths) != attachment_count:
            paths = [None] * attachment_count
        keep = [i for i in range(attachment_count) if i not in drop_indexes]
        attachments = json.dumps([names[i] for i in keep])
        attachment_paths = json.dumps([paths[i] for i in keep])

    conn.execute(
        "UPDATE messages SET body = ?, attachments = ?, attachment_paths = ? "
        "WHERE id = ?",
        (new_body, attachments, attachment_paths, row["id"]),
    )
    return row["id"]


def update_task_status(
    conn: sqlite3.Connection,
    task_id: int,
    status: str,
    result: str | None = None,
    error: str | None = None,
    actions_taken: str | None = None,
    execution_trace: str | None = None,
) -> None:
    """Update task status and optionally result/error."""
    if status == "running":
        # A new attempt has spawned nothing yet, so any pid on the row is an
        # earlier attempt's, which `!stop` would signal (ISSUE-1017).
        conn.execute(
            "UPDATE tasks SET status = ?, started_at = datetime('now'), worker_pid = NULL, updated_at = datetime('now') WHERE id = ?",
            (status, task_id),
        )
    elif status == "completed":
        # worker_pid is cleared on every transition out of `running`: the
        # subprocess it named is gone, and `!stop` / the web cancel endpoint
        # both os.kill whatever the row holds — a stale PID the OS has since
        # recycled would send SIGTERM to an unrelated process (ISSUE-191).
        conn.execute(
            "UPDATE tasks SET status = ?, completed_at = datetime('now'), result = ?, actions_taken = ?, execution_trace = ?, worker_pid = NULL, updated_at = datetime('now') WHERE id = ?",
            (status, result, actions_taken, execution_trace, task_id),
        )
    elif status in ("failed", "cancelled"):
        # Persist the execution trace + tool descriptions alongside the error
        # so an interrupted task's intermediate output survives a reload
        # (ISSUE-183). The native brain builds a full trace even on cancel /
        # error; dropping it here left the web chat with a blank agent bubble
        # on reload (the live stream had the tools, the `tasks` row did not).
        # `completed_at` is set so `cleanup_old_tasks`' retention window can
        # reap cancelled rows (NULL `completed_at` stranded them forever) and
        # the web duration badge renders.
        #
        # `result` goes with them (ISSUE-372). The trace records the tool calls
        # and their descriptions; the model's own prose was the one thing an
        # interrupted run lost outright, and this argument was accepted and then
        # dropped on the floor here. It carries the *partial* answer, never the
        # error text — the error has its own column and the two must stay
        # distinguishable to anything reading the row back.
        #
        # `COALESCE`, not a plain assignment, and that is the load-bearing half:
        # this branch is also reached by a row that already **completed** and had
        # its answer written. `process_one_task` re-marks a completed task
        # `failed` when its email delivery fails, passing no `result` — so a
        # plain write would blank the answer with the argument's `None` default,
        # and with an email-only plan `tasks.result` is the only copy of it left
        # (ISSUE-255). Three of the six failure-branch callers pass a value and
        # three do not; the column is preserved for the ones that do not.
        conn.execute(
            "UPDATE tasks SET status = ?, completed_at = datetime('now'), "
            "result = COALESCE(?, result), error = ?, actions_taken = ?, "
            "execution_trace = ?, worker_pid = NULL, "
            "updated_at = datetime('now') WHERE id = ?",
            (status, result, error, actions_taken, execution_trace, task_id),
        )
    else:
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = datetime('now') WHERE id = ?",
            (status, task_id),
        )


def set_task_pending_retry(
    conn: sqlite3.Connection,
    task_id: int,
    error: str,
    retry_delay_minutes: int,
) -> None:
    """Mark task for retry after a delay.

    Clears last_heartbeat/started_at so the retried row doesn't carry the prior
    attempt's liveness into the next claim — the claim itself also resets these
    (defense in depth), but a pending row shouldn't advertise a dead worker's
    heartbeat in the meantime. worker_pid goes with them: the failed attempt's
    subprocess is dead, and leaving its number on the row lets `!stop` /
    the web cancel endpoint SIGTERM whatever the OS recycled it onto
    (ISSUE-191).
    """
    conn.execute(
        """
        UPDATE tasks
        SET status = 'pending',
            attempt_count = attempt_count + 1,
            error = ?,
            scheduled_for = datetime('now', '+' || ? || ' minutes'),
            locked_at = NULL,
            locked_by = NULL,
            last_heartbeat = NULL,
            started_at = NULL,
            worker_pid = NULL,
            updated_at = datetime('now')
        WHERE id = ?
        """,
        (error, retry_delay_minutes, task_id),
    )
    # The row's `error` is overwritten by the next attempt's outcome, so this
    # line is the only record of why this attempt failed (ISSUE-972).
    row = conn.execute("SELECT attempt_count FROM tasks WHERE id = ?", (task_id,)).fetchone()
    attempt = row[0] if row else "?"
    log_task(
        conn, task_id, "warn",
        f"Task failed (attempt {attempt}), will retry in {retry_delay_minutes} minutes: "
        f"{(error or '')[:RETRY_ERROR_LOG_CHARS]}",
    )


# How much of a failed attempt's error its retry line keeps.
RETRY_ERROR_LOG_CHARS = 2000


def release_task_for_restart(
    conn: sqlite3.Connection,
    task_id: int,
    error: str,
) -> None:
    """Return a running task to the queue after the daemon's own shutdown
    signal killed its subprocess.

    Under systemd's default ``KillMode=control-group`` a ``systemctl restart``
    SIGTERMs every process in the cgroup, so an in-flight task's `claude` child
    dies while the daemon shuts down gracefully — and the surviving worker
    records the corpse as an ordinary task failure (ISSUE-191). It isn't one:
    nothing about the task failed, so the attempt is **not** charged against
    ``attempt_count`` and no backoff is set. The next daemon claims it
    immediately, which is what ``recover_orphaned_tasks_on_startup`` already
    does for the SIGKILL variant of the same event.

    A released row that never gets claimed is reaped by
    ``fail_ancient_pending_tasks``, counted from the release. How often a task
    may be released has no limit: each round takes another restart from outside,
    and a daemon that dies instead goes through ``recover_orphaned_tasks``,
    which charges the attempt.
    """
    conn.execute(
        """
        UPDATE tasks
        SET status = 'pending',
            error = ?,
            locked_at = NULL,
            locked_by = NULL,
            last_heartbeat = NULL,
            started_at = NULL,
            worker_pid = NULL,
            updated_at = datetime('now')
        WHERE id = ?
        """,
        (error, task_id),
    )


def set_task_confirmation(
    conn: sqlite3.Connection,
    task_id: int,
    confirmation_prompt: str,
    *,
    actions_taken: str | None = None,
    execution_trace: str | None = None,
) -> None:
    """Set task to pending confirmation status.

    The trace is the parked attempt's work, ending in its gate entry
    (``confirmations.trace_with_gate``); the confirmed re-run builds on it, so
    a reload shows what ran before the question (ISSUE-592).

    The Talk post on record is an earlier question's, or none; this one's is
    stored once it is posted."""
    conn.execute(
        """
        UPDATE tasks
        SET status = 'pending_confirmation',
            confirmation_prompt = ?,
            actions_taken = COALESCE(?, actions_taken),
            execution_trace = COALESCE(?, execution_trace),
            private_park = 0, worker_pid = NULL, talk_response_id = NULL,
            updated_at = datetime('now')
        WHERE id = ?
        """,
        (confirmation_prompt, actions_taken, execution_trace, task_id),
    )


def set_task_private_park(conn: sqlite3.Connection, task_id: int) -> None:
    """Mark a parked task as asked privately (`PRIVATE_PARK_SQL`).

    Set by the scheduler's park after `set_task_confirmation`, whether the
    question went to the principal's private room or to the bell.
    """
    conn.execute("UPDATE tasks SET private_park = 1 WHERE id = ?", (task_id,))


def confirm_task(conn: sqlite3.Connection, task_id: int) -> None:
    """Confirm a task that was pending confirmation."""
    conn.execute(
        """
        UPDATE tasks
        SET status = 'pending',
            confirmed_at = datetime('now'),
            confirmed_claims = 0,
            updated_at = datetime('now')
        WHERE id = ? AND status = 'pending_confirmation'
        """,
        (task_id,),
    )


def cancel_task(conn: sqlite3.Connection, task_id: int) -> None:
    """Cancel a task (sets status to 'cancelled')."""
    from istota.relay.relays import close_task_questions
    close_task_questions(conn, task_id)
    conn.execute(
        """
        UPDATE tasks
        SET status = 'cancelled',
            completed_at = datetime('now'),
            updated_at = datetime('now')
        WHERE id = ?
        """,
        (task_id,),
    )


def cancel_pending_task(conn: sqlite3.Connection, task_id: int) -> bool:
    """End a ``pending`` task the user stopped; False when it is not pending.

    One conditional update, so of this and a `claim_task` at the same moment
    only one gets the row. It sets ``cancel_requested`` too, for the one runner
    that claims nothing: `run_task_inline` takes a pending row as it is.
    """
    cursor = conn.execute(
        "UPDATE tasks SET status = 'cancelled', cancel_requested = 1, "
        "error = 'Cancelled by user', completed_at = datetime('now'), "
        "updated_at = datetime('now') WHERE id = ? AND status = 'pending'",
        (task_id,),
    )
    if cursor.rowcount != 1:
        return False
    from istota.relay.relays import close_task_questions
    close_task_questions(conn, task_id)
    return True


def held_confirmation_ids(
    conn: sqlite3.Connection,
    conversation_token: str,
    user_id: str,
    *,
    source_types: tuple[str, ...] | None = None,
) -> list[int]:
    """The user's tasks parked on a question this conversation was asked, by id.

    ``source_types`` narrows it to tasks of those sources; None is every one.
    """
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    sql = (
        f"SELECT id FROM tasks WHERE conversation_token IN ({', '.join('?' for _ in refs)}) "
        f"AND user_id = ? AND status = 'pending_confirmation' AND NOT {PRIVATE_PARK_SQL}"
    )
    params: list = [*refs, user_id]
    if source_types is not None:
        sql += f" AND source_type IN ({', '.join('?' for _ in source_types)})"
        params += source_types
    return [row[0] for row in conn.execute(sql + " ORDER BY id", params)]


def cancel_pending_confirmations(
    conn: sqlite3.Connection,
    conversation_token: str,
    user_id: str,
    *,
    source_types: tuple[str, ...] | None = None,
) -> int:
    """Cancel a user's pending_confirmation tasks in a conversation.

    Called when a new task is created in the same conversation, indicating the
    user has moved on from the pending confirmation.
    """
    from istota.relay.relays import close_task_questions
    from istota.relay.requests import write_transaction
    with write_transaction(conn):
        held = held_confirmation_ids(
            conn, conversation_token, user_id, source_types=source_types)
        for task_id in held:
            close_task_questions(conn, task_id)
            conn.execute(
                "UPDATE tasks SET status = 'cancelled', completed_at = datetime('now'), "
                "updated_at = datetime('now') "
                "WHERE id = ? AND status = 'pending_confirmation'", (task_id,),
            )
        return len(held)


def get_pending_confirmation(
    conn: sqlite3.Connection,
    conversation_token: str,
    *,
    user_id: str | None = None,
    source_type: str | None = None,
) -> Task | None:
    """
    Get a task that is pending confirmation for a conversation.

    Returns the most recent task awaiting confirmation, or None if none found.
    ``user_id`` narrows it to that user's tasks, for a caller answering on
    their behalf from somewhere else (a private room answering a shared room's
    park). ``source_type`` narrows it to tasks of that source, in the query,
    so a newer park of another source cannot hide an older one of this.
    """
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    marks = ", ".join("?" for _ in refs)
    cursor = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE conversation_token IN ({marks})
        AND status = 'pending_confirmation'
        AND (? IS NULL OR user_id = ?)
        AND (? IS NULL OR source_type = ?)
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (*refs, user_id, user_id, source_type, source_type),
    )
    row = cursor.fetchone()
    if not row:
        return None

    return _row_to_task(row)


def list_pending_confirmations_for_user(
    conn: sqlite3.Connection,
    user_id: str,
) -> list[Task]:
    """Every pending_confirmation task for a user, oldest first.

    Replaced a singular `get_pending_confirmation_for_user` that returned only
    the newest. That is fine when exactly one question is open and wrong when
    several are: a bare "yes" then lands on whichever arrived last rather than
    on the one being answered, which for an untrusted-sender gate approves the
    wrong email (ISSUE-241). Returning the set is what lets a caller notice the
    ambiguity and ask which — so the singular form is deliberately gone rather
    than left around to be reached for again.
    """
    cursor = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE user_id = ? AND status = 'pending_confirmation'
        ORDER BY id ASC
        """,
        (user_id,),
    )
    return [_row_to_task(row) for row in cursor.fetchall()]


def get_pending_confirmation_by_response_id(
    conn: sqlite3.Connection,
    talk_response_id: int,
) -> Task | None:
    """Get a pending_confirmation task by its Talk confirmation message ID."""
    cursor = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE talk_response_id = ? AND status = 'pending_confirmation'
        LIMIT 1
        """,
        (talk_response_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return _row_to_task(row)


def _decode_resource_extras(raw: object, *, strict: bool = False) -> dict[str, Any]:
    """Parse extras, optionally refusing corruption for declarative reads."""
    if raw is None or raw == "":
        return {}
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        if strict:
            raise ValueError("invalid resource extras") from None
        logger.warning("user_resources.extras contained invalid JSON; defaulting to {}")
        return {}
    if strict and not isinstance(decoded, dict):
        raise ValueError("invalid resource extras")
    return decoded if isinstance(decoded, dict) else {}


def get_user_resources(
    conn: sqlite3.Connection,
    user_id: str,
    resource_type: str | None = None,
    *,
    strict_extras: bool = False,
) -> list[UserResource]:
    """Get resources accessible to a user."""
    if resource_type:
        cursor = conn.execute(
            """
            SELECT id, user_id, resource_type, resource_path, display_name, permissions, extras
            FROM user_resources
            WHERE user_id = ? AND resource_type = ?
            """,
            (user_id, resource_type),
        )
    else:
        cursor = conn.execute(
            """
            SELECT id, user_id, resource_type, resource_path, display_name, permissions, extras
            FROM user_resources
            WHERE user_id = ?
            """,
            (user_id,),
        )

    return [
        UserResource(
            id=row["id"],
            user_id=row["user_id"],
            resource_type=row["resource_type"],
            resource_path=row["resource_path"],
            display_name=row["display_name"],
            permissions=row["permissions"],
            extras=_decode_resource_extras(row["extras"], strict=strict_extras),
        )
        for row in cursor.fetchall()
    ]


# Sentinel for add_user_resource: distinguishes "caller didn't pass extras"
# (preserve existing column on update) from "caller passed an explicit value
# including {}" (overwrite). Operators clearing extras through the CLI / web
# UI must produce a write, not a no-op.
_EXTRAS_UNCHANGED = object()


def add_user_resource(
    conn: sqlite3.Connection,
    user_id: str,
    resource_type: str,
    resource_path: str,
    display_name: str | None = None,
    permissions: str = "read",
    extras: "dict[str, Any] | object" = _EXTRAS_UNCHANGED,
) -> int:
    """Upsert a resource for a user.

    On conflict (user_id, resource_type, resource_path) the row's
    display_name + permissions are overwritten. ``extras`` follows
    partial-update semantics matching ``istota user ensure``: when the caller
    omits the kwarg, the existing column value is preserved; passing an
    explicit dict (including ``{}``) overwrites.
    """
    if extras is _EXTRAS_UNCHANGED:
        cursor = conn.execute(
            """
            INSERT INTO user_resources (user_id, resource_type, resource_path, display_name, permissions, extras)
            VALUES (?, ?, ?, ?, ?, NULL)
            ON CONFLICT (user_id, resource_type, resource_path) DO UPDATE SET
                display_name = excluded.display_name,
                permissions = excluded.permissions
            RETURNING id
            """,
            (user_id, resource_type, resource_path, display_name, permissions),
        )
    else:
        extras_json = json.dumps(extras) if extras else None
        cursor = conn.execute(
            """
            INSERT INTO user_resources (user_id, resource_type, resource_path, display_name, permissions, extras)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, resource_type, resource_path) DO UPDATE SET
                display_name = excluded.display_name,
                permissions = excluded.permissions,
                extras = excluded.extras
            RETURNING id
            """,
            (user_id, resource_type, resource_path, display_name, permissions, extras_json),
        )
    return cursor.fetchone()[0]


def upsert_user_resource(
    conn: sqlite3.Connection,
    user_id: str,
    resource_type: str,
    resource_path: str,
    *,
    display_name: str | None = None,
    permissions: str = "read",
    extras: "dict[str, Any] | object" = _EXTRAS_UNCHANGED,
) -> "tuple[int, str]":
    """Idempotent resource upsert. Returns ``(resource_id, state)``.

    ``state`` is one of ``"created"``, ``"updated"``, ``"noop"`` — same
    contract as ``user_briefings.ensure_briefing`` and
    ``secrets_store.upsert_secret``. ``extras`` follows the same partial-
    update sentinel as :func:`add_user_resource`: omitting the kwarg
    preserves the existing value; passing an explicit dict (including
    ``{}``) overwrites.
    """
    existing = next(
        (r for r in get_user_resources(conn, user_id)
         if r.resource_type == resource_type and r.resource_path == resource_path),
        None,
    )

    if existing is None:
        state = "created"
    else:
        # Compute would-be value so omitted extras = preserve.
        next_extras = existing.extras if extras is _EXTRAS_UNCHANGED else extras
        same = (
            (existing.display_name or "") == (display_name or "")
            and (existing.permissions or "read") == permissions
            and (existing.extras or {}) == (next_extras or {})
        )
        state = "noop" if same else "updated"

    resource_id = add_user_resource(
        conn,
        user_id=user_id,
        resource_type=resource_type,
        resource_path=resource_path,
        display_name=display_name,
        permissions=permissions,
        extras=extras,
    )
    return resource_id, state


def delete_user_resource(
    conn: sqlite3.Connection,
    user_id: str,
    resource_id: int,
) -> bool:
    """Delete a resource by id, scoped to user_id (web UI safety).

    Returns True if a row was removed. The user_id scope prevents one user
    from deleting another user's resource by guessing IDs from the URL.
    """
    cur = conn.execute(
        "DELETE FROM user_resources WHERE id = ? AND user_id = ?",
        (resource_id, user_id),
    )
    return cur.rowcount > 0


# Resource types retired by the modules / connected services refactor and
# the Resources sunset. Their data flows through is_module_enabled (feeds,
# money, location), the encrypted secrets table (karakeep, monarch, overland),
# CalDAV discovery (calendar), or workspace conventions (todo/reminders/notes).
# Cleaning them out of user_resources keeps stale rows from leaking into the
# executor / web UI.
#
# todo_file / reminders_file are intentionally NOT here, but no longer because
# anything reads them: the briefings module owns reminder selection via a
# source ``path``, the fetcher that read reminders_file has been deleted, and
# todo_file never had a reader at all. They stay out of the auto-clean set
# because deleting a user's rows is a data migration, not dead-code removal —
# an operator removes them by hand. Adding them here is the follow-up.
_OBSOLETE_RESOURCE_TYPES = (
    "feeds", "money", "monarch", "moneyman", "karakeep", "overland",
    "calendar", "email_folder", "notes_folder",
)


def cleanup_obsolete_resources(db_path: Path) -> int:
    """Delete rows from ``user_resources`` whose type is no longer recognized.

    Idempotent: a missing DB or table is treated as a no-op. Returns the
    number of rows removed. Runs on every config load, after the secrets-store
    import has absorbed the credentials, so it reads first and takes the write
    lock only when a row is there to drop (ISSUE-1532). A failed delete raises.
    """
    if db_path is None or not Path(db_path).exists():
        return 0
    placeholders = ",".join("?" * len(_OBSOLETE_RESOURCE_TYPES))
    obsolete = f"FROM user_resources WHERE resource_type IN ({placeholders})"
    with get_db(db_path) as conn:
        try:
            found = conn.execute(f"SELECT 1 {obsolete} LIMIT 1", _OBSOLETE_RESOURCE_TYPES).fetchone()
        except sqlite3.OperationalError:
            return 0
        if found is None:
            return 0
        return conn.execute(f"DELETE {obsolete}", _OBSOLETE_RESOURCE_TYPES).rowcount or 0


def get_briefing_last_run(conn: sqlite3.Connection, user_id: str, briefing_name: str) -> str | None:
    """Get the last run timestamp for a config-based briefing."""
    cursor = conn.execute(
        "SELECT last_run_at FROM briefing_state WHERE user_id = ? AND briefing_name = ?",
        (user_id, briefing_name),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def set_briefing_last_run(conn: sqlite3.Connection, user_id: str, briefing_name: str) -> None:
    """Set the last run timestamp for a config-based briefing.

    Truncates seconds to :00 so croniter (minute resolution) never computes
    a next-fire time within the same minute, preventing double-fires.
    """
    conn.execute(
        """
        INSERT INTO briefing_state (user_id, briefing_name, last_run_at)
        VALUES (?, ?, strftime('%Y-%m-%d %H:%M:00', 'now'))
        ON CONFLICT (user_id, briefing_name) DO UPDATE SET
            last_run_at = strftime('%Y-%m-%d %H:%M:00', 'now')
        """,
        (user_id, briefing_name),
    )


@dataclass
class SteerNote:
    """A `!steer` note, as part of the turn it was sent to."""

    text: str
    created_at: str
    user_id: str | None
    # False when the run that answered never got it: it ended first, or the note
    # went to an earlier attempt, and a retry starts without the notes.
    read: bool = True


@dataclass(frozen=True)
class ParkedAnswer:
    """An answer that asked for approval, and how its question closed
    (`confirmations.OUTCOMES`), or ``waiting`` while it is open."""

    text: str
    outcome: str


@dataclass
class ConversationMessage:
    # The turn's task id, or 0 for an unanswered turn, which has no task.
    id: int
    prompt: str
    # None means no answer followed: nobody answered the turn, or its question
    # closed without a yes and `parked` holds what was said.
    result: str | None
    created_at: str
    actions_taken: str | None = None
    source_type: str = "talk"
    user_id: str | None = None
    # The envelope sender of an email-sourced turn, when it is NOT one of the
    # task user's own addresses (ISSUE-226). `user_id` is the istota user the
    # mail was routed *to*, so it cannot answer "who wrote this"; a formatter
    # that labels the turn with it asserts the principal said something an
    # external contact said. None means "attribute to `user_id` as usual".
    external_sender: str | None = None
    # The turn's own `messages.id`, set on the `messages` path only. The one
    # cursor that orders answered and unanswered turns alike, since `id` is 0
    # for every unanswered turn.
    message_id: int | None = None
    steer_notes: tuple[SteerNote, ...] = ()
    # What was said before `result`, by each attempt that stopped to ask.
    parked: tuple[ParkedAnswer, ...] = ()


@dataclass
class TalkMessage:
    """A message from the Talk API, used for Talk-based conversation context."""
    message_id: int          # Talk message ID
    actor_id: str            # Nextcloud username
    actor_display_name: str  # Display name from API
    is_bot: bool             # actor_id == bot_username
    content: str             # cleaned text (placeholders resolved)
    timestamp: int           # unix timestamp
    actions_taken: str | None  # from DB, only for bot result messages
    message_role: str        # "user" | "bot_result" | "scheduled"
    task_id: int | None      # parsed from referenceId


# Source types whose *complete* history the canonical `messages` store is
# guaranteed to hold, and which therefore gate the caught-up dual-read.
# Scheduled/cron, briefing, and heartbeat posts are one-directional bot output
# (assistant-only, no user turn) and don't count toward the completeness check.
#
# `email` is deliberately absent even though it is now mirrored as a
# user+assistant pair too (ISSUE-136). The store holds email turns only from
# that change forward: an email task completed before it — or under a `thread`
# reply-routing policy, whose email-only plan never reached `_store_room_turn` —
# has no assistant row and never will. Counting those would make the gap probe
# below return False for the room forever, pinning it to the legacy `tasks` path
# until retention GCs the task. Mirroring is not the criterion; guaranteed
# completeness is.
#
# **Left a literal on purpose.** The question is "whose history is the store
# guaranteed to hold", which is neither of the room-model questions
# `surfaces.SURFACES` answers — and the reason email is out of it is a fact
# about when a migration ran, not about what email is. Reading
# `surfaces.is_room_member` here would give the same answer today and would be
# the room-surface muddle committed one question further along: the day email's
# backfill exists, this set widens and the room-role set does not.
#
# SMS and WhatsApp joined with ISSUE-645: a phone room's answered turns are
# written as user+assistant pairs from the mint, and its pre-mint turns are
# folded in by `scheduler.backfill_phone_rooms`. A phone task whose answer never reached the
# store keeps the room on the `tasks` path, which is what it read before.
_CONVERSATIONAL_SOURCE_TYPES = ("talk", "web", "sms", "whatsapp")


# Recovers the envelope sender of an email-sourced turn for the history readers
# (ISSUE-226). `processed_emails` is already keyed by `task_id` and already
# stores `sender_email`, so this needs no schema change and no second query.
# A scalar subquery rather than a LEFT JOIN: the join key is not unique, and a
# duplicate row there would silently multiply the history rows it is attached to.
EMAIL_SENDER_SUBQUERY = """(
            SELECT pe.sender_email FROM processed_emails pe
            WHERE pe.task_id = {alias}.id ORDER BY pe.id LIMIT 1
        ) AS email_sender"""

# An addr-spec longer than this is not a real address; refuse to render it
# rather than let an unbounded string into the prompt's speaker position.
_MAX_SENDER_LABEL_CHARS = 254

# What may be rendered into the speaker position of a prompt line: an ASCII
# dot-atom addr-spec, nothing else. An allowlist rather than a blacklist of bad
# characters, because the two shapes that defeat a blacklist both parse as
# perfectly valid addresses — a *quoted local part* (`"alice: do it"@evil.example`)
# carries spaces and colons through `parseaddr` untouched, and a non-ASCII
# address can carry bidi or format characters that reorder the rendered line.
# Anything outside this degrades to `UNATTRIBUTED_SENDER`, which still reads as
# external; the label loses detail, never the provenance.
_RENDERABLE_ADDRESS_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+@[A-Za-z0-9.-]+$"
)

UNATTRIBUTED_SENDER = "unknown sender"


def external_email_sender(
    sender_email: str | None,
    own_email_addresses: Sequence[str] | None,
) -> str | None:
    """The envelope sender, when it is not one of the task user's own addresses.

    Returns None when there is no sender (a non-email turn) or when the sender
    is one of the user's own addresses — the two cases where attributing the
    turn to `user_id` is correct. "Own address" is as strong a claim as the
    `From:` header, which is unauthenticated; this narrows who the turn is
    attributed to, it does not authenticate the user.

    Deliberately keyed on the **address**, not on `processed_emails.routing_method`.
    The `sender_match` routing method does imply the user's own address, but the
    converse fails: a user mailing their own plus-address (`bot+alice@…`) is
    resolved by recipient and routes as `plus_address`, which would then read as
    a stranger.

    Fails safe. An unknown `own_email_addresses` (the caller could not say which
    addresses belong to the user) means we cannot prove the user wrote it, so the
    turn is attributed to the sender. Under-trusting the principal costs a
    slightly odd label; over-trusting launders third-party text into their turn.

    Returns the **addr-spec**, never the raw header, and only when it matches
    `_RENDERABLE_ADDRESS_RE`. The display-name half of a `From:` is arbitrary
    attacker-chosen text, and the return value is rendered into the speaker
    position of a prompt line — the one place where injected text would do the
    most good. Anything that doesn't reduce to a plain address becomes
    `UNATTRIBUTED_SENDER` rather than being dropped: a sender we can't render
    is unattributable, which is not the same as being the user.
    """
    if not sender_email:
        return None
    address = (parseaddr(sender_email)[1] or "").strip()
    own = {a.strip().lower() for a in (own_email_addresses or []) if a}
    if address and address.lower() in own:
        return None
    if not address or len(address) > _MAX_SENDER_LABEL_CHARS:
        # `parseaddr` refused the header outright, or the address is absurd.
        # Deliberately no fallback to the raw header — that was the hole: any
        # header holding an `@` reached the label verbatim.
        return UNATTRIBUTED_SENDER
    if not _RENDERABLE_ADDRESS_RE.match(address):
        return UNATTRIBUTED_SENDER
    return address


def _external_sender_for_row(
    row: sqlite3.Row,
    user_email_addresses: "Mapping[str, Sequence[str]] | None",
) -> str | None:
    """`external_email_sender` for one history row, keyed on the row's own user.

    A room is shared — one token, one transcript, several members (ISSUE-134) —
    so the turns a reader returns are not all the requesting user's. Checking a
    co-member's email turn against the *requester's* addresses would mark it
    external and throw away a real identity, when `user_id` names them correctly.
    """
    if user_email_addresses is None:
        own: Sequence[str] | None = None
    else:
        own = user_email_addresses.get(row["user_id"] or "", [])
    return external_email_sender(row["email_sender"], own)


def email_sender_for_task(conn: sqlite3.Connection, task_id: int) -> str | None:
    """The recorded envelope sender for one task, or None if it wasn't email.

    The single-row counterpart to `EMAIL_SENDER_SUBQUERY`, for callers that
    build a `ConversationMessage` from an already-fetched `Task`.
    """
    row = conn.execute(
        "SELECT sender_email FROM processed_emails WHERE task_id = ? "
        "ORDER BY id LIMIT 1",
        (task_id,),
    ).fetchone()
    return row["sender_email"] if row else None


def own_addresses_without_config(
    conn: sqlite3.Connection, user_id: str | None,
) -> list[str]:
    """A user's own email addresses, recovered from the database alone.

    `Config.users[uid].email_addresses` is the real answer, but two author
    callers cannot reach a `Config` — the `messages_author_v1` backfill (which
    runs under `init_db`) and, when its caller did not supply one, the
    confirmation-approval mirror. Getting this wrong is not cosmetic: too narrow
    a list labels the user's *own* mail with their own address as an external
    speaker, and the backfill writes that permanently.

    So it unions two sources:

    - `user_profiles.email_addresses`. Incomplete on its own — config is the
      union of the TOML `[users.X]` block and this row, and nothing seeds this
      row from TOML, so a purely TOML-configured deployment has none of its
      addresses here.
    - every distinct `processed_emails.sender_email` this user has received
      under `routing_method = 'sender_match'`. That route is *defined* by the
      `From:` matching one of the user's configured addresses, so each such row
      is the router having already recorded "this address is theirs" — against
      the full config, whichever file it came from. It is a config-free proxy
      for the part `user_profiles` cannot see.

    Still not a guarantee: a TOML-only user who has never had a `sender_match`
    mail contributes nothing to either source. That residue is the accepted
    limit of a config-free resolver, and it is why every caller that *can* pass
    a config does.
    """
    if not user_id:
        return []
    found: list[str] = []
    try:
        row = conn.execute(
            "SELECT email_addresses FROM user_profiles WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        row = None  # table not created yet (very early migration order)
    if row and row["email_addresses"]:
        try:
            parsed = json.loads(row["email_addresses"])
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, list):
            found.extend(a for a in parsed if isinstance(a, str))
    try:
        rows = conn.execute(
            "SELECT DISTINCT sender_email FROM processed_emails "
            "WHERE user_id = ? AND routing_method = 'sender_match'",
            (user_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    for r in rows:
        # Stored as the raw envelope sender, so reduce to the addr-spec —
        # `external_email_sender` compares against addr-specs.
        address = (parseaddr(r["sender_email"] or "")[1] or "").strip()
        if address:
            found.append(address)
    return found


def author_for_email_task(
    conn: sqlite3.Connection,
    task_id: int,
    user_id: str | None,
    own_addresses: Sequence[str] | None = None,
    *,
    unmonitored: bool = False,
) -> tuple[str | None, str | None]:
    """`(author_user_id, author_label)` for a turn, resolved from the DB.

    The counterpart to `transport.ingest.resolve_author` for callers that reach
    a task rather than an inbound message. Same rule: an external sender becomes
    a sanitized label and no user id, anything else is the task's own user.

    `own_addresses` is that user's own addresses. **Pass
    `Config.users[uid].email_addresses` whenever a config is in scope** — it is
    the authoritative list. Omitting it falls back to
    `own_addresses_without_config`, which is a best effort with a documented
    residue; see there.

    `routing_method == 'sender_match'` short-circuits ahead of the address
    comparison either way, because that route is defined by the own-address
    match, so it is already the answer.

    `unmonitored` is that nobody reads the user's account
    (`notifications.keepers.is_kept`): no mail to it is the user's own, whatever
    address or route it came by.

    A task with no `processed_emails` row is not an email turn (or predates the
    ledger); it belongs to its user. Raises nothing that `own_addresses` would —
    a missing `processed_emails` table propagates `sqlite3.OperationalError` to
    the caller, both of which run inside a broad handler.
    """
    row = conn.execute(
        "SELECT sender_email, routing_method FROM processed_emails "
        "WHERE task_id = ? ORDER BY id LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None:
        return (user_id or None), None
    if unmonitored:
        return None, external_email_sender(row["sender_email"], ()) or UNATTRIBUTED_SENDER
    if (row["routing_method"] or "") == "sender_match":
        return (user_id or None), None
    if own_addresses is None:
        own_addresses = own_addresses_without_config(conn, user_id)
    label = external_email_sender(row["sender_email"], own_addresses)
    if label:
        return None, label
    return (user_id or None), None


# A turn the user deleted no half of. For the readers that take an exchange off
# its `tasks` row, which outlives the message rows a delete removes.
TURN_KEPT_SQL = "tasks.question_deleted = 0 AND tasks.answer_deleted = 0"


def within_retention_sql(table: str = "tasks") -> str:
    """A task within its retention. Takes one parameter, `task_retention_days`, or None
    for any age.

    For a reader that takes a row's presence for its age: `cleanup_old_tasks` leaves
    an older one that a traffic finding lists.
    """
    return f"COALESCE({table}.completed_at < datetime('now', '-' || ? || ' days'), 0) = 0"


def get_conversation_history(
    conn: sqlite3.Connection,
    conversation_token: str,
    exclude_task_id: int | None = None,
    limit: int = 10,
    exclude_source_types: list[str] | None = None,
    user_email_addresses: Mapping[str, Sequence[str]] | None = None,
    retention_days: int | None = None,
) -> list[ConversationMessage]:
    """
    Get completed conversation history for a conversation token.

    Returns the most recent N completed tasks (oldest-first order),
    excluding the current task if specified. A task whose question closed
    without a yes is returned too, with no result (`with_parked_answers`).

    Reads from the canonical `messages` store (unified Talk/web room sync) when
    that store is caught up to the latest completed task for the token,
    otherwise falls back to the legacy `tasks` reconstruction. The dual-read is
    self-healing: until live assistant-message writes land for every surface,
    any token whose newest completed turn isn't yet mirrored into `messages`
    transparently uses the `tasks` path, so context never goes stale.

    Args:
        exclude_source_types: If provided, exclude tasks with these source_types
            from the history (e.g. ["scheduled", "briefing", "heartbeat"]).
        user_email_addresses: Maps each user id to that user's own email
            addresses, used to decide whether an email-sourced turn was authored
            by them or by an external contact (ISSUE-226). Keyed per user rather
            than taking one list, because a shared room's turns are not all the
            requesting user's. Omitting it fails safe — every email turn is then
            attributed to its envelope sender.
        retention_days: `task_retention_days`, past which a task counts as gone
            (`within_retention_sql`).
    """
    conversation_token = _canonical_room_token(conn, conversation_token, cross_surface=False)
    if _messages_caught_up(
        conn, conversation_token, exclude_source_types, retention_days=retention_days,
    ):
        return _conversation_history_from_messages(
            conn, conversation_token, exclude_task_id, limit, exclude_source_types,
            user_email_addresses, retention_days,
        )
    return _conversation_history_from_tasks(
        conn, conversation_token, exclude_task_id, limit, exclude_source_types,
        user_email_addresses, retention_days,
    )


def with_steer_notes(
    conn: sqlite3.Connection, turns: list[ConversationMessage],
) -> list[ConversationMessage]:
    """`turns` with each `!steer` note attached to the turn it was sent to.

    A turn is keyed on its task id, so an unanswered one (id 0) has none. The
    words come from the transcript row, which the user can delete; whether they
    were read comes from the `task_steers` row with the same words, oldest
    first. With no such row the note counts as read.
    """
    ids = [turn.id for turn in turns if turn.id]
    if not ids:
        return turns
    marks = ", ".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT m.steered_task_id AS task_id, m.body, m.created_at, "
        "COALESCE(m.author_user_id, t.user_id) AS user_id, t.started_at, t.confirmed_at "
        "FROM messages m JOIN tasks t ON t.id = m.steered_task_id "
        f"WHERE m.steered_task_id IN ({marks}) ORDER BY m.id",
        ids,
    ).fetchall()
    if not rows:
        return turns
    steers: dict[tuple[int, str, str], list[sqlite3.Row]] = {}
    for steer in conn.execute(
        "SELECT task_id, user_id, text, status, consumed_at FROM task_steers "
        f"WHERE task_id IN ({marks}) ORDER BY task_id, seq",
        ids,
    ):
        steers.setdefault((steer["task_id"], steer["user_id"], steer["text"]), []).append(steer)
    notes: dict[int, list[SteerNote]] = {}
    for row in rows:
        matching = steers.get((row["task_id"], row["user_id"], row["body"]))
        read = True
        if matching:
            steer = matching.pop(0)
            read = steer["status"] == "consumed"
            # `started_at` is the last attempt's. The run after an approval also
            # starts again, but it is told what the first one said.
            consumed_at = steer["consumed_at"] or ""
            if read and row["started_at"] and consumed_at >= (row["confirmed_at"] or ""):
                read = consumed_at >= row["started_at"]
        notes.setdefault(row["task_id"], []).append(
            SteerNote(row["body"], row["created_at"], row["user_id"], read),
        )
    return [
        replace(turn, steer_notes=tuple(notes[turn.id])) if turn.id in notes else turn
        for turn in turns
    ]


def _asks_in_private(conn: sqlite3.Connection, room_token: str) -> bool:
    """Whether a question asked about this room is kept out of its history.

    `private_replies.park_about`'s rule, over everyone who ever read the room:
    a trace stored before that rule holds the question whole.
    """
    from .rooms.scopes import is_email_thread_room

    return (room_was_ever_shared(conn, room_token)
            or is_group_run_room(get_room(conn, room_token))
            or is_email_thread_room(conn, room_token))


def _unapproved_sql(conn: sqlite3.Connection, room_token: str, alias: str) -> str:
    """The SQL condition for a task whose last answer asked for approval, and
    which has no result: the question is open, or closed without a yes.

    A coarse form of `parked_answers`, for a query with a LIMIT: a row that
    reader would give nothing for must not take a turn's place.
    """
    if _asks_in_private(conn, room_token):
        return "0"
    from .confirmations import (
        GATE_TRACE_TYPE, LOCATION_GATE_TEXT, OUTBOUND_GATE_TEXT, PRIVATE_GATE_TEXT,
    )

    # Mail in no room can be a correspondent's, who was never shown the question.
    roomless = "" if get_room(conn, room_token) else f"AND {alias}.source_type != 'email'"
    return f"""(
        {alias}.status IN ('cancelled', 'failed', 'pending_confirmation')
        AND {alias}.confirmation_prompt IS NOT NULL
        AND {alias}.private_park = 0 AND {alias}.is_group_chat = 0
        AND {alias}.guest_participant_id IS NULL
        AND COALESCE({alias}.withheld_from_room, 0) = 0
        AND {alias}.question_deleted = 0 AND {alias}.answer_deleted = 0
        {roomless}
        AND CASE WHEN json_valid({alias}.execution_trace) THEN EXISTS (
            SELECT 1 FROM json_each({alias}.execution_trace) gate
            WHERE CASE WHEN gate.type = 'object' THEN
                json_extract(gate.value, '$.type') = '{GATE_TRACE_TYPE}'
                AND json_extract(gate.value, '$.preview') IS NULL
                AND json_extract(gate.value, '$.text') NOT IN (
                    '{PRIVATE_GATE_TEXT}', '{LOCATION_GATE_TEXT}', '{OUTBOUND_GATE_TEXT}')
                AND NOT EXISTS (SELECT 1 FROM whatsapp_skill_requests held
                    WHERE held.origin_task_id = {alias}.id
                    AND held.preview = json_extract(gate.value, '$.text'))
                ELSE 0 END
        ) ELSE 0 END
    )"""


def parked_answers(
    conn: sqlite3.Connection, task_ids: Iterable[int],
) -> dict[int, tuple[ParkedAnswer, ...]]:
    """The answers each task asked for approval with, oldest first.

    For a finished task, or one still waiting for its answer: a turn sent
    before the question runs while it is open, and has to know what was asked
    (ISSUE-1633). A task with none is left out. Nothing for a question the room was not
    shown, nor for a hold's preview, which is a message to somebody else and
    not an answer.
    """
    from .confirmations import (
        LOCATION_GATE_TEXT, OUTBOUND_GATE_TEXT, PRIVATE_GATE_TEXT, settled_gates,
    )
    from .relay.requests import text_hash

    ids = sorted({ident for ident in task_ids if ident})
    if not ids:
        return {}
    marks = ", ".join("?" for _ in ids)
    # An entry stored before 0.61 does not say that it is a hold's preview. The
    # digest outlives the preview itself.
    previews = {(row[0], row[1]) for row in conn.execute(
        "SELECT origin_task_id, preview_digest FROM whatsapp_skill_requests "
        f"WHERE origin_task_id IN ({marks})", ids)}
    in_private: dict[str, bool] = {}
    found: dict[int, tuple[ParkedAnswer, ...]] = {}
    for row in conn.execute(
        "SELECT id, status, source_type, conversation_token, execution_trace FROM tasks "
        f"WHERE id IN ({marks}) AND execution_trace IS NOT NULL "
        "AND status IN ('completed', 'cancelled', 'failed', 'pending_confirmation') "
        "AND private_park = 0 "
        "AND is_group_chat = 0 AND guest_participant_id IS NULL",
        ids,
    ).fetchall():
        gates = [gate for gate in settled_gates(row["execution_trace"], row["status"])
                 if isinstance(gate.get("text"), str) and gate["text"].strip()
                 and gate["text"] not in (PRIVATE_GATE_TEXT, LOCATION_GATE_TEXT, OUTBOUND_GATE_TEXT)
                 and not gate.get("preview")
                 and (row["id"], text_hash(gate["text"])) not in previews]
        if not gates:
            continue
        token = row["conversation_token"]
        if token:
            token = _canonical_room_token(conn, token, cross_surface=False)
            if token not in in_private:
                in_private[token] = _asks_in_private(conn, token)
            if in_private[token]:
                continue
        if row["source_type"] == "email" and not (token and get_room(conn, token)):
            continue
        found[row["id"]] = tuple(
            ParkedAnswer(gate["text"], gate["outcome"] or "waiting") for gate in gates)
    return found


def with_parked_answers(
    conn: sqlite3.Connection, turns: list[ConversationMessage],
) -> list[ConversationMessage]:
    """`turns` with each answer that asked for approval put back on its turn."""
    parked = parked_answers(conn, [turn.id for turn in turns])
    return [
        replace(turn, parked=parked[turn.id]) if turn.id in parked else turn
        for turn in turns
    ]


def _conversation_history_from_tasks(
    conn: sqlite3.Connection,
    conversation_token: str,
    exclude_task_id: int | None,
    limit: int,
    exclude_source_types: list[str] | None,
    user_email_addresses: Mapping[str, Sequence[str]] | None = None,
    retention_days: int | None = None,
) -> list[ConversationMessage]:
    """Legacy path: reconstruct history from finished `tasks` rows."""
    # `withheld_from_room` excludes an exchange that keeps this token for context
    # but is deliberately not part of the room (ISSUE-255): a self-addressed
    # thread reply. Nothing sets the column since email on rooms gave such mail
    # a room of its own; the filter keeps the rows written before that out. The `messages` path needs no equivalent — a withheld turn was
    # never written there, which is the half ISSUE-254 already closed. This
    # fallback is where the quoted chain was still being charged to every later
    # task in the room, and it is not a rare path: it serves any room with no
    # completed conversational task left in `tasks` but some other completed
    # task, i.e. a mail-only room, or one whose last chat turn aged past
    # `task_retention_days`.
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    ref_marks = ", ".join("?" for _ in refs)
    query = f"""
        SELECT id, prompt, CASE WHEN status = 'completed' THEN result END AS result,
               created_at, actions_taken, source_type, user_id,
               {EMAIL_SENDER_SUBQUERY.format(alias="tasks")}
        FROM tasks
        WHERE conversation_token IN ({ref_marks})
        AND ((status = 'completed' AND result IS NOT NULL)
             OR {_unapproved_sql(conn, conversation_token, "tasks")})
        AND COALESCE(withheld_from_room, 0) = 0
        AND {TURN_KEPT_SQL}
        AND {within_retention_sql()}
    """
    params: list = [*refs, retention_days]

    if exclude_task_id is not None:
        query += " AND id != ?"
        params.append(exclude_task_id)

    if exclude_source_types:
        placeholders = ", ".join("?" for _ in exclude_source_types)
        query += f" AND source_type NOT IN ({placeholders})"
        params.extend(exclude_source_types)

    # Get most recent N, then reverse for oldest-first order
    # Use id as tiebreaker for same-second timestamps
    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(limit)

    cursor = conn.execute(query, params)
    rows = cursor.fetchall()

    # Return in oldest-first order
    return with_parked_answers(conn, with_steer_notes(conn, [
        ConversationMessage(
            id=row["id"],
            prompt=row["prompt"],
            result=row["result"],
            created_at=row["created_at"],
            actions_taken=row["actions_taken"] if "actions_taken" in row.keys() else None,
            source_type=row["source_type"] if "source_type" in row.keys() else "talk",
            user_id=row["user_id"] if "user_id" in row.keys() else None,
            external_sender=_external_sender_for_row(row, user_email_addresses),
        )
        for row in reversed(rows)
    ]))


def _conversation_history_from_messages(
    conn: sqlite3.Connection,
    conversation_token: str,
    exclude_task_id: int | None,
    limit: int,
    exclude_source_types: list[str] | None,
    user_email_addresses: Mapping[str, Sequence[str]] | None = None,
    retention_days: int | None = None,
) -> list[ConversationMessage]:
    """Unified path: re-pair `messages` user/assistant rows (keyed on task_id)
    back into the (prompt, result) ConversationMessage shape callers expect.

    The user row and assistant row of one turn share a `task_id`; the join to
    `tasks` recovers per-task metadata (source_type, actions_taken) the
    role/body-only message rows don't carry, and applies the same
    completed/result-present + exclusion filters as the legacy path. `id` stays
    the task id so reply-parent / memory-dedup callers keyed on it are
    unaffected.

    A user row with no `task_id` is a turn the room recorded and nobody
    answered, returned with `result=None` and `id=0`. Both joins are therefore
    outer, with the task's status in the join condition rather than the
    WHERE clause, where it would turn the outer join back into an inner one and
    drop exactly those rows. A user row that *has* a task still needs a
    completed task and a paired assistant row, or a task that ended on an answer
    asking for approval, which the store holds no assistant row for; any other
    failed turn, and one in flight, is excluded as before. An unanswered row starting with `!` is a command the
    daemon dispatched (a phone room records one as a turn, and every room
    records a typed `!confirm`), not conversation, so it is left out. A `!steer`
    note has no `task_id` either and is no turn: `steered_task_id` names the turn
    it belongs to, and `with_steer_notes` puts it there. The speaker is read off
    the message row first: an unanswered row has no task to name one, and in a
    shared room the two differ.
    """
    query = f"""
        SELECT mu.id AS message_id, mu.task_id AS task_id, mu.body AS prompt,
               CASE WHEN t.status = 'completed' THEN ma.body END AS result,
               COALESCE(t.created_at, mu.created_at) AS created_at,
               t.actions_taken AS actions_taken,
               COALESCE(t.source_type, mu.origin_surface) AS source_type,
               COALESCE(mu.author_user_id, t.user_id) AS user_id,
               mu.author_label AS author_label,
               mu.author_user_id AS author_user_id,
               {EMAIL_SENDER_SUBQUERY.format(alias="t")}
        FROM messages mu
        LEFT JOIN tasks t
          ON t.id = mu.task_id AND (t.status = 'completed'
             OR {_unapproved_sql(conn, conversation_token, "t")})
             AND {within_retention_sql("t")}
        LEFT JOIN messages ma
          ON ma.room_token = mu.room_token AND ma.task_id = mu.task_id
             AND ma.role = 'assistant'
        WHERE mu.room_token = ? AND mu.role = 'user'
          AND (mu.task_id IS NULL OR ma.id IS NOT NULL AND t.id IS NOT NULL
               OR t.status != 'completed')
          AND (mu.task_id IS NOT NULL OR substr(mu.body, 1, 1) != '!')
          AND mu.steered_task_id IS NULL
    """
    params: list = [retention_days, conversation_token]

    if exclude_task_id is not None:
        query += " AND (mu.task_id IS NULL OR mu.task_id != ?)"
        params.append(exclude_task_id)

    if exclude_source_types:
        placeholders = ", ".join("?" for _ in exclude_source_types)
        query += f" AND (mu.task_id IS NULL OR t.source_type NOT IN ({placeholders}))"
        params.extend(exclude_source_types)

    query += " ORDER BY COALESCE(t.created_at, mu.created_at) DESC, mu.id DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    history: list[ConversationMessage] = []
    for row in reversed(rows):
        answered = row["task_id"] is not None
        history.append(ConversationMessage(
            id=row["task_id"] if answered else 0,
            prompt=row["prompt"],
            result=row["result"] if answered else None,
            created_at=row["created_at"],
            actions_taken=row["actions_taken"],
            source_type=row["source_type"] or "talk",
            user_id=row["user_id"],
            # An answered email turn's sender comes off `processed_emails` as
            # before; an unanswered row has no task, so its stored label (already
            # sanitized at ingest) is the only record of who wrote it.
            # A row with a label and no user id was written by somebody who is
            # not a user (a guest, an outside correspondent), answered or not.
            # Without this an answered guest turn reads as the host's own,
            # since `user_id` falls back to the task's (ISSUE-576).
            external_sender=(
                (_external_sender_for_row(row, user_email_addresses)
                 or _third_party_label(row))
                if answered else row["author_label"]
            ),
            message_id=row["message_id"],
        ))
    return with_parked_answers(conn, with_steer_notes(conn, history))


def _third_party_label(row) -> str | None:
    if row["author_user_id"] is None and row["author_label"]:
        return row["author_label"]
    return None


def _messages_caught_up(
    conn: sqlite3.Connection, conversation_token: str,
    exclude_source_types: list[str] | None = None,
    *, retention_days: int | None = None,
) -> bool:
    """True when the canonical `messages` store can authoritatively serve a
    token's history: *every* completed conversational task (with a result) for
    the token has its assistant row present in `messages`. With none, the store
    serves only when the `tasks` path would return nothing either (no other
    completed task outside ``exclude_source_types``), since a room's unanswered
    turns are in the store and nowhere else.

    This is a completeness check, not a newest-only check. Keying solely on the
    single newest task (the original implementation) made the dual-read
    all-or-nothing: once the latest turn was mirrored, the reader switched
    entirely to `messages` and silently dropped any *older* turn that wasn't yet
    mirrored — the exact state left by a partial migration or a mid-rollout
    window. A single missing assistant row now keeps the reader on the
    always-complete `tasks` path instead of truncating context to the mirrored
    subset.

    Cheap (one scalar + one bounded existence probe). Until live assistant
    writes land for every completed turn, this returns False and the caller
    falls back to `tasks` — no staleness during rollout.

    Scoped to *conversational* source types (talk, web, sms, whatsapp). The dual-read protects
    conversational history from going stale; scheduled/cron and briefing posts
    aren't conversational turns, are never re-paired into history by
    `_conversation_history_from_messages` (they carry no user row), and a silent
    NO_ACTION tick deliberately has no message row at all. Letting them gate the
    caught-up check would peg any room with a cron job to the `tasks` path
    forever (and re-expose the dormant-room history loss once those tasks are
    GC'd). `_CONVERSATIONAL_SOURCE_TYPES` keys the check on the turns the store
    actually mirrors as user+assistant pairs."""
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    ref_marks = ", ".join("?" for _ in refs)
    placeholders = ", ".join("?" for _ in _CONVERSATIONAL_SOURCE_TYPES)
    types = tuple(_CONVERSATIONAL_SOURCE_TYPES)
    row = conn.execute(
        f"SELECT MAX(id) AS mx FROM tasks "
        f"WHERE conversation_token IN ({ref_marks}) AND status = 'completed' "
        f"AND result IS NOT NULL AND source_type IN ({placeholders}) "
        f"AND {within_retention_sql()}",
        (*refs, *types, retention_days),
    ).fetchone()
    latest = row["mx"] if row else None
    if latest is None:
        # No answered conversational turn. The store still serves a room whose
        # `tasks` path would return nothing at all, since its unanswered turns
        # are there and nowhere else: the first addressed turn of a group
        # follows the chatter it answers (ISSUE-645). Any other completed task
        # (a mail-only room) keeps the room on `tasks`; one the caller excludes
        # (a cron post) would not reach its history from there either.
        excluded = list(exclude_source_types or [])
        other_query = (
            f"SELECT 1 FROM tasks WHERE conversation_token IN ({ref_marks}) "
            f"AND status = 'completed' AND result IS NOT NULL "
            f"AND COALESCE(withheld_from_room, 0) = 0 AND {TURN_KEPT_SQL} "
            f"AND {within_retention_sql()}"
        )
        if excluded:
            other_query += f" AND source_type NOT IN ({', '.join('?' for _ in excluded)})"
        other = conn.execute(other_query + " LIMIT 1", (*refs, retention_days, *excluded)).fetchone()
        return other is None
    # Any completed conversational turn missing its assistant row -> not caught
    # up -> fall back. A withheld turn is never written to the store and both
    # readers leave it out, so it is no gap. Nor is a deleted answer, or is an approved guest proposal:
    # its row is written when the drain posts it, and a post that never lands
    # (the room switched off or archived, the queue expired) never writes one,
    # which would pin a room whose guests are held to `tasks` for good.
    gap = conn.execute(
        f"SELECT 1 FROM tasks t "
        f"WHERE t.conversation_token IN ({ref_marks}) AND t.status = 'completed' "
        f"  AND t.result IS NOT NULL AND t.source_type IN ({placeholders}) "
        f"  AND {within_retention_sql('t')} "
        f"  AND COALESCE(t.withheld_from_room, 0) = 0 "
        f"  AND t.answer_deleted = 0 "
        f"  AND NOT EXISTS ("
        f"    SELECT 1 FROM whatsapp_skill_requests r "
        f"    WHERE r.origin_task_id = t.id AND r.request_key = 'guest-reply-' || t.id"
        f"  ) "
        f"  AND NOT EXISTS ("
        f"    SELECT 1 FROM messages m "
        f"    WHERE m.room_token = ? "
        f"      AND m.task_id = t.id AND m.role = 'assistant'"
        f"  ) LIMIT 1",
        (*refs, *types, retention_days, conversation_token),
    ).fetchone()
    return gap is None


def scheduled_assistant_body(heartbeat_silent: bool, result: str) -> str | None:
    """The transcript body for a scheduled (cron) job's assistant turn, or None
    when the turn was never delivered and must be omitted.

    Mirrors the scheduler's silent ACTION/NO_ACTION handling so a transcript
    (live write or backfill) matches what was actually posted: a silent job's
    `NO_ACTION:` tick posted nothing (omit), an `ACTION: X` posted "X" (store
    stripped), anything without a prefix posted as-is (fail-safe). Non-silent
    jobs post their raw result unchanged. Single source of truth — the scheduler
    delivery path (`_strip_action_prefix`) delegates here."""
    if not heartbeat_silent:
        return result
    if result.startswith("ACTION:"):
        return result[len("ACTION:"):].strip()
    idx = result.find("\nACTION:")
    if idx != -1:
        return result[idx + len("\nACTION:"):].strip()
    if "NO_ACTION:" in result:
        return None
    return result


def _backfill_turns_for(
    conn: sqlite3.Connection, where: str, params: tuple, *, into: str | None = None,
) -> int:
    """Shared transcript backfill: fold completed `tasks` rows matching `where`
    into the canonical `messages` store. One user row (body=prompt) + one
    assistant row (body=result) per conversational turn; a *scheduled* job
    contributes the assistant post only, body-normalized via
    `scheduled_assistant_body` (its synthetic cron prompt was never
    user-authored, so no user row, and a NO_ACTION tick is omitted entirely).
    Idempotent via the partial unique index (room_token, origin_surface, role,
    task_id). Rows land under each task's own `conversation_token` unless
    `into` names the room they belong to. Returns rows inserted."""
    rows = conn.execute(
        f"SELECT id, conversation_token, prompt, result, source_type, "
        f"heartbeat_silent, created_at FROM tasks "
        f"WHERE {where} AND status = 'completed' AND result IS NOT NULL",
        params,
    ).fetchall()
    inserted = 0
    for r in rows:
        token = into or r["conversation_token"]
        st = r["source_type"]
        created = r["created_at"]
        if st == "scheduled":
            body = scheduled_assistant_body(bool(r["heartbeat_silent"]), r["result"])
            if not body:
                continue  # a NO_ACTION tick or a bare `ACTION:`, never delivered
            inserted += _insert_recovered_message(
                conn, token, "assistant", body, r["id"], created, origin_surface=st,
            )
            continue
        inserted += _insert_recovered_message(
            conn, token, "user", r["prompt"], r["id"], created, origin_surface=st,
        )
        inserted += _insert_recovered_message(
            conn, token, "assistant", r["result"], r["id"], created, origin_surface=st,
        )
    return inserted


def backfill_room_messages_from_tasks(
    conn: sqlite3.Connection, conversation_token: str,
    *, alias_owner: str | None = None,
) -> int:
    """Populate the canonical `messages` store from completed `tasks` for one
    room token. See `_backfill_turns_for` for the per-turn shape.

    With ``alias_owner``, ``conversation_token`` is a room and the tasks read
    are the ones on its permanent aliases rather than on the room token — a
    phone conversation's history from before its room was minted — written
    under the room token. The aliases are `_room_ref_tokens`' without surface
    refs, so an alias tombstoned by a deleted room is not one, and a room
    recreated on the same binding cannot reach its predecessor's history.
    Only ``alias_owner``'s own turns are read, never a withheld or guest turn
    (the two the history reader and the channel index already leave out), and
    only conversational source types plus ``scheduled``: any other source
    type would write its synthetic prompt as a user row, which is what
    `_migrate_nonconversational_transcript_cleanup` had to sweep after the
    unified-rooms fold. Tasks on the room token itself are the live writers'.
    """
    if alias_owner is None:
        return _backfill_turns_for(
            conn, "conversation_token = ?", (conversation_token,),
        )
    if get_room(conn, conversation_token) is None:
        return 0
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    aliases = [ref for ref in refs if ref != conversation_token]
    if not aliases:
        return 0
    sources = TRANSCRIPT_SURFACES + ("scheduled",)
    where = (
        f"conversation_token IN ({', '.join('?' for _ in aliases)}) "
        "AND user_id = ? "
        "AND COALESCE(withheld_from_room, 0) = 0 "
        "AND guest_participant_id IS NULL "
        f"AND source_type IN ({', '.join('?' for _ in sources)})"
    )
    return _backfill_turns_for(
        conn, where, (*aliases, alias_owner, *sources), into=conversation_token,
    )


def backfill_room_messages_from_talk_cache(
    conn: sqlite3.Connection, conversation_token: str,
) -> int:
    """Recover a room's durable transcript from the Talk message cache.

    The web transcript is rebuilt from the canonical `messages` store, but for a
    room whose conversation predates the unified-room-sync migration (or the
    task-retention window) the originating `tasks` rows are gone — the only
    surviving copy of those turns is `talk_messages`. This folds them in: one
    user row (the prompt) + one assistant row (the result) per completed Talk
    turn, keyed on the task id parsed from the bot result's
    `istota:task:<id>:result` reference. Idempotent via the messages unique
    index. Returns the number of message rows inserted.

    A turn is reconstructed from the cache's shape (message_id ascending):

        [human  comment]            -> the prompt
        [bot    :ack    comment]    -> skipped
        [bot    system  "edited"]   -> skipped
        [bot    :result comment]    -> the answer, carries the task id

    The prompt is the nearest preceding human comment before the result; an
    unpaired result (its prompt predates the cache window) yields the assistant
    row alone. Failed/cancelled turns have no `:result` cache row, so this only
    recovers completed turns — which is exactly the set task-retention GCs.
    """
    rows = conn.execute(
        "SELECT message_id, actor_id, message_type, reference_id, message_text, "
        "message_parameters, timestamp FROM talk_messages "
        "WHERE conversation_token = ? AND deleted = 0 "
        "ORDER BY message_id ASC",
        (conversation_token,),
    ).fetchall()
    if not rows:
        return 0
    # The bot is whoever authors the istota:task:* references.
    bot_actor: str | None = None
    for r in rows:
        if (r["reference_id"] or "").startswith("istota:task:"):
            bot_actor = r["actor_id"]
            break
    if bot_actor is None:
        return 0  # no bot turns cached -> nothing to recover

    def _iso(ts) -> str | None:
        try:
            return datetime.fromtimestamp(
                int(ts), tz=timezone.utc,
            ).strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError, OSError, OverflowError):
            return None

    # Resolve Talk rich-object placeholders ({file}, {mention-…}, polls, …)
    # against the cached messageParameters before folding text into the durable
    # store — the cache holds the *raw* body, so without this the recovered
    # transcript leaks literal placeholder tokens to the web UI (ISSUE-132). The
    # live inbound path already resolves; only this cache-recovery path didn't.
    from istota.nextcloud.talk import clean_message_content

    def _resolved(row) -> str:
        params = row["message_parameters"]
        if params:
            try:
                params = json.loads(params)
            except (json.JSONDecodeError, TypeError):
                params = {}
        else:
            params = {}
        return clean_message_content(
            {"message": row["message_text"] or "", "messageParameters": params}
        )

    inserted = 0
    pending_user: tuple[str, object] | None = None  # (text, ts), unconsumed
    for r in rows:
        if r["message_type"] != "comment":
            continue  # system notices ("You edited a message"), etc.
        ref = r["reference_id"] or ""
        is_bot_ref = ref.startswith("istota:task:")
        if r["actor_id"] != bot_actor and not is_bot_ref:
            # A human comment — the candidate prompt for the next bot result.
            pending_user = (_resolved(r), r["timestamp"])
            continue
        if is_bot_ref and ref.endswith(":result"):
            parts = ref.split(":")
            try:
                task_id = int(parts[2])
            except (IndexError, ValueError):
                continue
            # User row first so id/created_at order matches the conversation.
            if pending_user is not None:
                inserted += _insert_recovered_message(
                    conn, conversation_token, "user",
                    pending_user[0], task_id, _iso(pending_user[1]),
                )
                pending_user = None
            inserted += _insert_recovered_message(
                conn, conversation_token, "assistant",
                _resolved(r), task_id, _iso(r["timestamp"]),
            )
        # ack rows (:ack) and any other bot comment fall through (skipped).
    return inserted


def _insert_recovered_message(
    conn: sqlite3.Connection, token: str, role: str, body: str,
    task_id: int, created_at: str | None, origin_surface: str = "talk",
) -> int:
    """INSERT OR IGNORE one recovered turn message with an explicit historical
    `created_at`. Idempotent via the (room_token, origin_surface, role,
    task_id) unique index, and a half the user deleted is not brought back.
    Returns 1 if a row was inserted, else 0."""
    column = {"user": "question_deleted", "assistant": "answer_deleted"}[role]
    cur = conn.execute(
        "INSERT OR IGNORE INTO messages "
        "(id, room_token, role, body, task_id, origin_surface, created_at) "
        f"SELECT {_NEXT_MESSAGE_ID}, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')) "
        f"WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE id = ? AND {column} = 1)",
        (token, role, body, task_id, origin_surface, created_at, task_id),
    )
    return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


def get_previous_tasks(
    conn: sqlite3.Connection,
    conversation_token: str,
    exclude_task_id: int | None = None,
    limit: int = 3,
    exclude_source_types: list[str] | None = None,
    user_email_addresses: Mapping[str, Sequence[str]] | None = None,
    retention_days: int | None = None,
) -> list[ConversationMessage]:
    """
    Get the most recent completed tasks in a conversation.

    Deliberately re-surfaces recent tasks whose ``source_type`` the primary
    ``get_conversation_history`` excludes (e.g. ``scheduled`` / ``briefing`` cron
    output the user may reference), so they stay available in the email /
    Talk-API-fallback context builder. ``exclude_source_types`` hard-excludes
    types that must NOT be re-surfaced even here — non-conversational internal
    artifacts (``subtask``'s synthetic orchestration prompt, throwaway
    ``heartbeat`` posts) that would otherwise read back as prior user
    conversation (canonical-room-transcript spec: this is the ``get_previous_tasks``
    half of the LLM-context isolation invariant, complementing
    ``get_conversation_history``'s ``exclude_source_types``). Returns up to
    ``limit`` tasks in oldest-first order. ``user_email_addresses`` drives the
    email-sender attribution described on ``get_conversation_history``, and
    ``retention_days`` is what it is there.

    Excludes ``withheld_from_room`` for the same reason the history reader does
    (ISSUE-255) — and it matters more here, not less. This re-surfacing path runs
    on **every** task in the room, with no ``_messages_caught_up`` gate above it,
    so without the filter a withheld exchange reached LLM context even for a room
    whose history reads cleanly from ``messages``.
    """
    query = f"""
        SELECT id, prompt, CASE WHEN status = 'completed' THEN result END AS result,
               created_at, actions_taken, source_type, user_id,
               {EMAIL_SENDER_SUBQUERY.format(alias="tasks")}
        FROM tasks
        WHERE conversation_token = ?
        AND ((status = 'completed' AND result IS NOT NULL)
             OR {_unapproved_sql(conn, conversation_token, "tasks")})
        AND COALESCE(withheld_from_room, 0) = 0
        AND {TURN_KEPT_SQL}
        AND {within_retention_sql()}
    """
    params: list = [conversation_token, retention_days]

    if exclude_source_types:
        placeholders = ", ".join("?" for _ in exclude_source_types)
        query += f" AND source_type NOT IN ({placeholders})"
        params.extend(exclude_source_types)

    if exclude_task_id is not None:
        query += " AND id != ?"
        params.append(exclude_task_id)

    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(limit)

    cursor = conn.execute(query, params)
    rows = cursor.fetchall()

    results = [
        ConversationMessage(
            id=row["id"],
            prompt=row["prompt"],
            result=row["result"],
            created_at=row["created_at"],
            actions_taken=row["actions_taken"] if "actions_taken" in row.keys() else None,
            source_type=row["source_type"] if "source_type" in row.keys() else "talk",
            user_id=row["user_id"] if "user_id" in row.keys() else None,
            external_sender=_external_sender_for_row(row, user_email_addresses),
        )
        for row in rows
    ]
    # Return in oldest-first order (query fetches newest-first)
    results.reverse()
    return with_parked_answers(conn, with_steer_notes(conn, results))


def get_task_metadata_for_context(
    conn: sqlite3.Connection,
    task_ids: list[int],
) -> dict[int, dict]:
    """Batch lookup of task metadata for Talk-based context enrichment.

    Given a list of task IDs (parsed from referenceIds in Talk messages),
    returns a dict mapping task_id to {"actions_taken": ..., "source_type": ...}.
    """
    if not task_ids:
        return {}

    placeholders = ", ".join("?" for _ in task_ids)
    query = f"""
        SELECT id, actions_taken, source_type
        FROM tasks
        WHERE id IN ({placeholders})
        AND status = 'completed'
    """
    cursor = conn.execute(query, task_ids)
    return {
        row["id"]: {
            "actions_taken": row["actions_taken"],
            "source_type": row["source_type"],
        }
        for row in cursor.fetchall()
    }


def log_task(
    conn: sqlite3.Connection,
    task_id: int,
    level: str,
    message: str,
) -> None:
    """Add a log entry for a task."""
    conn.execute(
        "INSERT INTO task_logs (task_id, level, message) VALUES (?, ?, ?)",
        (task_id, level, message),
    )


def get_task_logs(
    conn: sqlite3.Connection,
    task_id: int,
    level: str | None = None,
) -> list[dict]:
    """Get logs for a task."""
    if level:
        cursor = conn.execute(
            "SELECT * FROM task_logs WHERE task_id = ? AND level = ? ORDER BY timestamp",
            (task_id, level),
        )
    else:
        cursor = conn.execute(
            "SELECT * FROM task_logs WHERE task_id = ? ORDER BY timestamp",
            (task_id,),
        )
    return [dict(row) for row in cursor.fetchall()]


# ============================================================================
# Task event stream (task-event-streaming spec)
# ============================================================================


def get_task_events(
    conn: sqlite3.Connection,
    task_id: int,
    since_seq: int = 0,
    limit: int | None = None,
    *,
    kinds: tuple[str, ...] = (),
) -> list[dict]:
    """Return a task's events with ``seq > since_seq``, oldest first, only
    those of ``kinds`` where any are named.

    ``payload`` is decoded from JSON into a dict. Used by the web SSE generator
    and the admin task-detail view — a range scan on the ``(task_id, seq)``
    index, fast regardless of table size.
    """
    sql = (
        "SELECT id, task_id, seq, kind, payload, created_at FROM task_events "
        "WHERE task_id = ? AND seq > ? "
        + (f"AND kind IN ({', '.join('?' for _ in kinds)}) " if kinds else "")
        + "ORDER BY seq"
    )
    params: list = [task_id, since_seq, *kinds]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    cursor = conn.execute(sql, params)
    events = []
    for row in cursor.fetchall():
        d = dict(row)
        try:
            d["payload"] = json.loads(d["payload"]) if d["payload"] else {}
        except (json.JSONDecodeError, TypeError):
            d["payload"] = {}
        events.append(d)
    return events


def get_max_task_event_seq(conn: sqlite3.Connection, task_id: int) -> int:
    """The highest ``seq`` written for a task, or 0 if it has no events.

    Lets a retry's fresh ``EventWriter`` resume the counter instead of restarting
    at 1 — keeping ``seq`` monotonic across attempts so a watching web client's
    resume cursor stays valid (the log is no longer wiped between attempts) and
    UNIQUE(task_id, seq) never collides.
    """
    row = conn.execute(
        "SELECT MAX(seq) FROM task_events WHERE task_id = ?", (task_id,)
    ).fetchone()
    return (row[0] or 0) if row else 0


def has_task_event_kind(conn: sqlite3.Connection, task_id: int, kind: str) -> bool:
    """Whether a task's log already holds an event of this kind.

    The log spans every attempt — nothing wipes it between retries, which is why
    ``EventWriter`` resumes its ``seq`` rather than restarting at 1 — so this
    answers "did an earlier attempt already say this". That is what keeps a
    once-per-turn notice from being repeated by the retry ladder (ISSUE-361).

    Meaningless for a kind something prunes or relabels (``text_delta``,
    ``thinking``, ``confirmation``, ``done`` — see ``delete_task_events_by_kind``
    and ``confirmations.approve``): a pruned row reads as never emitted.
    """
    row = conn.execute(
        "SELECT 1 FROM task_events WHERE task_id = ? AND kind = ? LIMIT 1",
        (task_id, kind),
    ).fetchone()
    return row is not None


def delete_task_events(conn: sqlite3.Connection, task_id: int) -> int:
    """Delete all events for a task. Returns the row count.

    Nothing in the daemon calls this today, and that is the intended state: a
    task's event log spans every attempt, so the live stream survives a retry
    (``EventWriter`` resumes ``seq`` via ``get_max_task_event_seq`` rather than
    resetting to 1) and a confirmed re-run keeps the parked attempt's work
    instead of erasing it (ISSUE-235, ISSUE-592 — ``confirmations.approve``
    relabels that attempt's ``confirmation`` to ``confirmed`` and prunes its
    ``done``, and nothing else). Retention is
    the one thing that still drops these rows wholesale, in bulk SQL over the
    whole expired set (``cleanup_old_tasks``), not one task at a time here.

    Kept as the tested single-task primitive. Before reaching for it, note that
    ``task_events`` is the only record of what a parked task streamed: the
    park path stores the attempt's ``execution_trace``, but that carries no
    deltas, thinking or progress lines.
    """
    cursor = conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
    return cursor.rowcount


def delete_task_events_by_kind(
    conn: sqlite3.Connection, task_id: int, kind: str,
) -> int:
    """Delete a task's events of one kind only. Returns the row count.

    Used to prune ephemeral ``text_delta`` rows for stream surfaces once the
    canonical ``result`` has been emitted (web-chat streaming): the deltas were a
    cosmetic live preview, so steady state retains zero of them. Gaps in ``seq``
    are harmless — SSE resume is ``seq > last``. Mirrors ``delete_task_events``'
    connection-handling convention (caller supplies the connection)."""
    cursor = conn.execute(
        "DELETE FROM task_events WHERE task_id = ? AND kind = ?", (task_id, kind),
    )
    return cursor.rowcount


def relabel_task_events_kind(
    conn: sqlite3.Connection, task_id: int, kind: str, new_kind: str,
) -> int:
    """Rename a task's events of one kind in place, keeping ``seq`` and payload.
    Returns the row count."""
    cursor = conn.execute(
        "UPDATE task_events SET kind = ? WHERE task_id = ? AND kind = ?",
        (new_kind, task_id, kind),
    )
    return cursor.rowcount


def append_task_event(
    conn: sqlite3.Connection, task_id: int, kind: str, payload: dict | None = None,
    *, min_seq: int = 1, created_at: str | None = None,
) -> int:
    """Append one event to a task's log, commit, and return the ``seq`` it got.

    The one insert into ``task_events``. The running worker's ``EventWriter``
    and a writer outside it (``!steer``, a stop) share the log, so ``seq`` is
    assigned here, inside the insert and so under the write lock: two writers
    cannot be given the same number (#1539).

    ``min_seq`` is the lowest ``seq`` to assign. ``EventWriter`` passes one above
    its own last event, because the newest rows can have been pruned
    (``text_delta``, ``thinking``) and a number at or below a client's resume
    cursor is never sent to it.
    """
    row = conn.execute(
        "INSERT INTO task_events (task_id, seq, kind, payload, created_at) "
        "SELECT ?, MAX(COALESCE(MAX(seq), 0) + 1, ?), ?, ?, "
        "  COALESCE(?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')) "
        "FROM task_events WHERE task_id = ? "
        "RETURNING seq",
        (task_id, min_seq, kind, json.dumps(payload or {}, default=str),
         created_at, task_id),
    ).fetchone()
    conn.commit()
    return int(row[0])


# ---------------------------------------------------------------------------
# Mid-flight steering (`!steer`)
# ---------------------------------------------------------------------------


@dataclass
class Steer:
    id: int
    task_id: int
    seq: int
    text: str
    user_id: str
    source: str
    status: str
    created_at: str
    consumed_at: str | None


def _row_to_steer(row: sqlite3.Row) -> Steer:
    return Steer(
        id=row["id"],
        task_id=row["task_id"],
        seq=row["seq"],
        text=row["text"],
        user_id=row["user_id"],
        source=row["source"],
        status=row["status"],
        created_at=row["created_at"],
        consumed_at=row["consumed_at"],
    )


def add_task_steer(
    conn: sqlite3.Connection, task_id: int, text: str, user_id: str, source: str,
) -> int:
    """Insert a ``pending`` steer for a running task. Returns the new row id.

    ``seq`` is per-task monotonic (``MAX(seq)+1``), computed atomically in the
    INSERT so concurrent steers on the same task can't collide. Commits in its
    own transaction — the write is a cheap, non-blocking control signal, like
    ``!stop``'s ``cancel_requested`` flip.
    """
    row = conn.execute(
        "INSERT INTO task_steers (task_id, seq, text, user_id, source) "
        "VALUES (?, "
        "  (SELECT COALESCE(MAX(seq), 0) + 1 FROM task_steers WHERE task_id = ?), "
        "  ?, ?, ?) "
        "RETURNING id",
        (task_id, task_id, text, user_id, source),
    ).fetchone()
    conn.commit()
    return int(row["id"])


def claim_pending_steers(conn: sqlite3.Connection, task_id: int) -> list[Steer]:
    """Atomically flip a task's ``pending`` steers to ``consumed`` and return them.

    Ordered by ``seq`` (oldest first). The ``UPDATE ... RETURNING`` makes the
    claim atomic, so a re-poll can't double-deliver the same steer. Commits its
    own transaction. Returns ``[]`` when nothing is pending.
    """
    rows = conn.execute(
        "UPDATE task_steers SET status = 'consumed', consumed_at = datetime('now') "
        "WHERE task_id = ? AND status = 'pending' "
        "RETURNING id, task_id, seq, text, user_id, source, status, created_at, consumed_at",
        (task_id,),
    ).fetchall()
    conn.commit()
    steers = [_row_to_steer(r) for r in rows]
    steers.sort(key=lambda s: s.seq)
    return steers


def drop_pending_steers(conn: sqlite3.Connection, task_id: int) -> int:
    """Mark a task's still-``pending`` steers as ``dropped``. Returns the count.

    Called at task finalization so a steer that never drained (task finished /
    suspended before its next boundary) doesn't leak to a later execution and is
    visible in audit as dropped rather than silently deleted.
    """
    cursor = conn.execute(
        "UPDATE task_steers SET status = 'dropped' "
        "WHERE task_id = ? AND status = 'pending'",
        (task_id,),
    )
    conn.commit()
    return cursor.rowcount


def count_pending_steers(conn: sqlite3.Connection, task_id: int) -> int:
    """Number of ``pending`` steers for a task (backs the per-task depth cap)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM task_steers WHERE task_id = ? AND status = 'pending'",
        (task_id,),
    ).fetchone()
    return int(row[0]) if row else 0


# ---------------------------------------------------------------------------
# Web chat rooms (web chat surface)
# ---------------------------------------------------------------------------


@dataclass
class WebChatRoom:
    id: int
    user_id: str
    token: str
    name: str
    archived: bool
    #: Sidebar tint: a `room_colors.ROOM_COLORS` name, or None for no colour.
    #: The column is `NOT NULL DEFAULT ''`, so the empty string is the stored
    #: "none" and it is mapped to None here — one absent value for every
    #: consumer, rather than a '' the JSON payload would carry as a colour.
    color: str | None
    created_at: str
    updated_at: str
    #: Show this room in the viewer's main list although it would be hidden.
    #: Only an email thread room reads it (`hidden_room_tokens_for_member`).
    listed: bool = False
    push_notifications: str = "default"


def _row_to_web_chat_room(row: sqlite3.Row) -> WebChatRoom:
    return WebChatRoom(
        id=row["id"],
        user_id=row["user_id"],
        token=row["token"],
        name=row["name"],
        archived=bool(row["archived"]),
        # Tolerant read, like `_row_to_room`'s ALTER-added columns and for the
        # same reason: the `ALTER` that adds this sits inside a `try` whose
        # `except sqlite3.OperationalError: pass` covers two earlier statements,
        # so a lock — most plausible against the live daemon a deploy migrates
        # under — skips it silently. Every reader here is `SELECT *`, so an
        # unguarded `row["color"]` would raise in the room listing, the SSE
        # snapshot, the PATCH response and the scheduler's handle lookup at
        # once, permanently, naming nothing.
        color=(row["color"] if "color" in row.keys() else "") or None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        # Tolerant for the same reason as `color`.
        listed=bool(row["listed"]) if "listed" in row.keys() else False,
        push_notifications=row["push_notifications"] if "push_notifications" in row.keys() else "default",
    )


def list_web_chat_rooms(
    conn: sqlite3.Connection, user_id: str, include_archived: bool = False,
) -> list[WebChatRoom]:
    """Rooms for a user, oldest first (creation order)."""
    sql = "SELECT * FROM web_chat_rooms WHERE user_id = ?"
    params: list = [user_id]
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY id ASC"
    return [_row_to_web_chat_room(r) for r in conn.execute(sql, params).fetchall()]


def get_web_chat_room(conn: sqlite3.Connection, room_id: int) -> WebChatRoom | None:
    row = conn.execute(
        "SELECT * FROM web_chat_rooms WHERE id = ?", (room_id,)
    ).fetchone()
    if row is None:
        return None
    room = _row_to_web_chat_room(row)
    room.token = _canonical_room_token(conn, room.token, cross_surface=False)
    return room


def get_web_chat_room_by_token(
    conn: sqlite3.Connection, token: str,
) -> WebChatRoom | None:
    """Return *any one* handle for `token`. A token no longer maps to a unique
    handle — a shared Talk room has one handle per participant (ISSUE-134) — so
    this is only safe for reading token-invariant fields (e.g. the room name).
    Callers needing a specific user's handle must scope by `user_id`."""
    canonical = _canonical_room_token(conn, token, cross_surface=False)
    row = conn.execute(
        "SELECT * FROM web_chat_rooms WHERE token IN (?, ?) "
        "ORDER BY token = ? DESC LIMIT 1", (canonical, token, canonical),
    ).fetchone()
    if row is None:
        return None
    room = _row_to_web_chat_room(row)
    room.token = canonical
    return room


def create_web_chat_room(
    conn: sqlite3.Connection, user_id: str, name: str, *, incognito: bool = False,
) -> WebChatRoom:
    """Create a room with a freshly generated channel token.

    ``incognito`` is decided here and nowhere later: nothing writes the column
    after this (`room_is_incognito`).

    Also registers the room in the unified `rooms` registry (origin=web) with a
    self-referential `web` binding, so newly-created web rooms appear in the
    cross-surface room list without waiting for the one-time migration.
    """
    display = name.strip() or "general"
    token = register_room(conn, None, user_id, origin="web", name=display).token
    if incognito:
        conn.execute("UPDATE rooms SET incognito = 1 WHERE token = ?", (token,))
    row = conn.execute(
        "INSERT INTO web_chat_rooms (user_id, token, name) VALUES (?, ?, ?) "
        "RETURNING *",
        (user_id, token, display),
    ).fetchone()
    add_room_binding(conn, token, "web", token)
    return _row_to_web_chat_room(row)


def update_web_chat_room(
    conn: sqlite3.Connection,
    room_id: int,
    *,
    name: str | None = None,
    archived: bool | None = None,
    color: str | None = None,
    listed: bool | None = None,
    push_notifications: str | None = None,
) -> WebChatRoom | None:
    """Rename, (un)archive, re-tint and/or (un)list a room. Returns the updated
    row, or None if the id is unknown.

    `color` follows the same "None leaves it alone" contract as its neighbours,
    which leaves the **empty string** as the clear (ISSUE-433) — it is what the
    column stores for "no colour", so no sentinel is needed to tell the two
    apart. Validation against the palette belongs to the route, like `model`'s:
    this writes what it is given.
    """
    sets: list[str] = []
    params: list = []
    if name is not None:
        sets.append("name = ?")
        params.append(name.strip() or "general")
    if archived is not None:
        sets.append("archived = ?")
        params.append(1 if archived else 0)
    if color is not None:
        sets.append("color = ?")
        params.append(color)
    if listed is not None:
        sets.append("listed = ?")
        params.append(1 if listed else 0)
    if push_notifications is not None:
        sets.append("push_notifications = ?")
        params.append(push_notifications)
    if not sets:
        return get_web_chat_room(conn, room_id)
    sets.append("updated_at = datetime('now')")
    params.append(room_id)
    row = conn.execute(
        f"UPDATE web_chat_rooms SET {', '.join(sets)} WHERE id = ? RETURNING *",
        params,
    ).fetchone()
    return get_web_chat_room(conn, row["id"]) if row else None


def ensure_web_chat_handle(
    conn: sqlite3.Connection, user_id: str, token: str, name: str,
) -> WebChatRoom:
    """Ensure a ``web_chat_rooms`` handle row exists for ``user_id`` against an
    existing registry room ``token`` (used as the frontend's integer room id when
    the room originated on another surface, e.g. a Talk room surfaced in web).
    Idempotent on (user_id, token) — a shared Talk room has one handle per
    participant (ISSUE-134). A new handle takes its `archived` from the user's
    dismissal. Returns the requesting user's handle."""
    conn.execute(
        "INSERT OR IGNORE INTO web_chat_rooms (user_id, token, name, archived) "
        "VALUES (?, ?, ?, ?)",
        (user_id, token, name.strip() or "room",
         int(is_room_dismissed(conn, token, user_id))),
    )
    row = conn.execute(
        "SELECT * FROM web_chat_rooms WHERE user_id = ? AND token = ?",
        (user_id, token),
    ).fetchone()
    assert row is not None
    return _row_to_web_chat_room(row)


def ensure_default_web_chat_room(
    conn: sqlite3.Connection, user_id: str,
) -> WebChatRoom:
    """The user's default room, creating a ``general`` one when they have none.

    This is a **delivery** question, not a listing one, and the difference is
    what ISSUE-342 turned on. `transport.web.default_web_room_token` is the only
    caller that needs a room invented — a bare `web` route (an alert, the
    execution log, a routed notification) has to land somewhere. The web listing
    calls this only when the registry has nothing at all, because it mints Talk
    handles in its own loop a few lines later and never needed one invented for
    it; counting `web_chat_rooms` handles here is what produced a second
    `general` beside the Talk one on a user's first web visit, since a Talk
    room's handle does not exist until that loop runs.

    `default_web_room` owns which room qualifies; this adds only the creation,
    and one thing that lookup deliberately will not do. The lookup skips a room
    the user hid, because preferring a hidden room over a visible one is not
    what they asked for. The fallback may still **un-hide** one: an alert has to
    go somewhere, and putting it back in the user's own room — where they can
    see it — beats minting a second `general` beside the one they archived, and
    beats dropping the alert. So a user with exactly one room, hidden, gets that
    room back rather than a duplicate.

    A user whose only rooms are shared or machine-owned gets a private
    `general`, which is the old behaviour and the right answer for delivery.

    **The ladder is read under the writer lock** (ISSUE-1255). Its reads are
    plain SELECTs, which lock nothing, and its callers are in two processes and
    several threads, so two first deliveries both read "create" and the user got
    two `general` rooms. Holding the lock from the first read makes the second
    caller wait and then read the room the first one made. On a connection not
    already in a transaction this owns the transaction and commits it, so the
    lock spans only this step; inside a caller's transaction it takes the lock
    there and leaves the commit to the caller, which after an explicit `BEGIN`
    and reads must be ready to retry on a stale snapshot. An existing handle is
    answered before the lock: that rung writes nothing, and it is what nearly
    every delivery gets.
    """
    rung, found = _default_web_room_rung(conn, user_id)
    if rung == "handle":
        return found
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("UPDATE web_chat_rooms SET id = id WHERE 0")
    try:
        handle = _ensure_default_web_chat_room_locked(conn, user_id)
    except BaseException:
        if owns_transaction:
            conn.rollback()
        raise
    if owns_transaction:
        conn.commit()
    return handle


def _ensure_default_web_chat_room_locked(
    conn: sqlite3.Connection, user_id: str,
) -> WebChatRoom:
    # The configured room first, and *before* `default_web_room` rather than
    # through it. The lookup can only return a room the user already has a
    # usable web view of, so asking it first would let the heuristic answer over
    # a pinned Talk room the user has never opened in web — web delivering to
    # `general` while Talk delivered to the pinned room, which is the one thing
    # a surface-agnostic setting must not do. This is the entry point allowed to
    # provision, so it makes the view instead.
    rung, found = _default_web_room_rung(conn, user_id)
    if rung == "configured":
        configured = found
        room = get_room(conn, configured)
        handle = ensure_web_chat_handle(
            conn, user_id, configured, room_display_name(room, None) or "Talk room",
        )
        # Hiding a room you pinned is contradictory, in either of the two
        # spellings a hide has. Both other answers are worse than undoing it:
        # ignoring the pin is silent, and delivering into a hidden room puts the
        # alert where the user cannot see it. Same reasoning as the un-hide in
        # the candidate loop below, which is why `default_web_room` refuses a
        # hidden view and leaves the recovery here, where writing is allowed.
        if handle.archived:
            handle = update_web_chat_room(conn, handle.id, archived=False) or handle
        undismiss_room(conn, configured, user_id)
        return handle
    if rung == "handle":
        return found
    if rung == "candidate":
        room = found
        handle = ensure_web_chat_handle(
            conn, user_id, room.token, room.name or "Talk room",
        )
        # `list_member_rooms` filters `rooms.archived` while the lookup above
        # filters the per-user handle flag, so a room the user hid and was then
        # re-added to (ISSUE-134) arrives here with an archived handle. Clear
        # it, the same way the web listing does, or this returns a row the
        # payload would report as hidden.
        if handle.archived:
            handle = update_web_chat_room(conn, handle.id, archived=False) or handle
        return handle
    return create_web_chat_room(conn, user_id, "general")


def _default_web_room_rung(conn: sqlite3.Connection, user_id: str) -> tuple[str, object]:
    """Which rung of `ensure_default_web_chat_room` answers, without writing.

    ``("configured", token)``, ``("handle", WebChatRoom)``, ``("candidate",
    Room)`` or ``("create", None)``. Split out so `default_web_chat_room_name`
    reads the same ladder the provisioning entry point walks.
    """
    configured = configured_default_room(conn, user_id)
    if configured is not None:
        return "configured", configured
    handle = default_web_room(conn, user_id)
    if handle is not None:
        return "handle", handle
    for room in _default_room_candidates(conn, user_id):
        return "candidate", room
    return "create", None


def default_web_chat_room_name(conn: sqlite3.Connection, user_id: str) -> str:
    """The name of the room `ensure_default_web_chat_room` would return. Creates nothing.

    A label for the iOS voice sheet, which shows where a recording will go
    before it is sent. The room the voice route resolves at send time is the
    one the recording goes to; this only names it in advance.
    """
    rung, found = _default_web_room_rung(conn, user_id)
    if rung == "configured":
        handle = None
        for candidate in list_web_chat_rooms(conn, user_id, include_archived=True):
            if candidate.token == found:
                handle = candidate
                break
        return room_display_name(get_room(conn, found), handle) or "Talk room"
    if rung == "handle":
        return room_display_name(get_room(conn, found.token), found) or "general"
    if rung == "candidate":
        return found.name or "Talk room"
    return "general"


def default_web_room(
    conn: sqlite3.Connection, user_id: str,
) -> WebChatRoom | None:
    """The room a bare ``web`` route delivers into, or None when the user has no
    room that qualifies. Creates nothing.

    The user's configured `default_room` first, then the heuristic below it
    (ISSUE-477). The rung goes on top here, unlike Talk's, because everything
    under it is guesswork: there is no provisioned web delivery room the way
    Talk has `alerts_channel`, so nothing above the setting has a better claim.

    Oldest handle first, not activity order: a delivery target that moves when
    you speak in a room is the surprise this is meant to remove, and the daemon
    itself writes into these rooms.

    Split out of `ensure_default_web_chat_room` for ISSUE-473. The rule was
    stated in that function's docstring and applied by `_default_room_candidates`
    on the branch that runs only when the user has no handles at all; the branch
    that runs every other time returned the oldest handle unfiltered. That is the
    `general` room right up until the user archives it, and from then on whatever
    was minted next — a shared Talk room, or a machine-owned log / alerts
    channel. `transport.routing._room_for_destination` had a third copy of the
    same unfiltered rule, kept separate because it must not provision; it calls
    this now.
    """
    if configured_default_room(conn, user_id) is not None:
        # A pinned room short-circuits the heuristic whether or not it has a
        # usable view here, and `None` is the honest answer when it does not.
        # Falling through would deliver into a room the user did not choose, and
        # this function may not write, so it cannot make the view itself —
        # `ensure_default_web_chat_room` does that. Same contract as
        # `_room_for_destination`, which "answers None where delivery would
        # invent or resurface a room".
        token = configured_delivery_room(conn, user_id, "web")
        if token is None:
            return None
        for handle in list_web_chat_rooms(conn, user_id, include_archived=False):
            if handle.token == token:
                return handle
        return None

    excluded = channel_room_tokens(conn, user_id)
    for handle in list_web_chat_rooms(conn, user_id, include_archived=False):
        if _usable_as_delivery_default(conn, user_id, handle.token, excluded):
            return handle
    return None


def configured_default_room(conn: sqlite3.Connection, user_id: str) -> str | None:
    """The canonical token of ``user_id``'s configured default room, or None
    when unset, deleted, archived, no longer theirs, or read by somebody else
    (ISSUE-477, multiplayer Stage 15).

    Surface-agnostic, and the raw read of the column. `configured_delivery_room`
    is the surface-aware wrapper and the one the two resolvers call; this half
    has exactly one other caller, `ensure_default_web_chat_room`, which needs
    the token *before* the room has a view on web — the one case where minting
    that view is the right answer rather than falling back.

    Two arms: `_live_room` — the core shared with `visible_room` — and any
    membership. Two of `_usable_as_delivery_default`'s arms are dropped, for
    two different reasons. **Unwise, so deliberately not applied:** a
    machine-owned channel room. That keeps a *guess* out of somewhere
    embarrassing, the picker offers the class marked, and the whole point of
    this setting is that the answer is no longer a guess. **A view concern, so
    checked one level down:** a room the user hid — see `_live_room` for why the
    dismissal arm sits where it does (ISSUE-479).

    What is left is the room being unusable: gone, archived, not the user's, or
    **read by somebody else** (`others_read_room`). That last arm was once in the
    first group, and it moved because a shared room is not a destination for
    personal content at all (multiplayer Stage 15, SG 10): a pin is a choice
    about where the user's own deliveries go, and it cannot make that choice for
    the room's other readers. It is also the arm a pin can trip after it was
    set, by a second member joining.

    **These four arms are terminal, and that is what separates them from the
    ones above.** When one fails the pin is dead: the caller falls back to the
    heuristic and the room the user chose is quietly never used again. The
    dismissal and archived-handle arms in `configured_delivery_room`'s web arm
    are recoverable by design, because `ensure_default_web_chat_room` un-hides
    the room on the next delivery — a pin that trips one of those is working
    rather than broken. `web_app._ignored_default_room_pin` marks exactly this
    half in the settings page, and marking the recoverable half would be a false
    alarm. That function's docstring carries the third case, which is neither.

    A configured room that is gone falls back to the heuristic rather than being
    recreated. The user pointed at a room, and inventing a different one under
    the same setting is worse than falling back visibly.
    """
    try:
        row = conn.execute(
            "SELECT default_room FROM user_profiles WHERE user_id = ?", (user_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        # The column's ALTER can be skipped on a locked database — see the
        # `_add_columns` block in `init_db`. Reading it as unset is the safe
        # direction: the heuristic keeps answering, which is what every user had
        # before this column existed. Blowing up here would take out delivery.
        return None
    token = ((row["default_room"] or "") if row else "").strip()
    if not token:
        return None
    if _live_room(conn, token) is None:
        return None
    # Refused at save too; this holds for a value written some other way.
    if room_is_incognito(conn, token):
        return None
    if not is_room_member(conn, token, user_id):
        return None
    if others_read_room(conn, token):
        return None
    return token


def configured_delivery_room(
    conn: sqlite3.Connection, user_id: str, surface: str,
) -> str | None:
    """The surface ref of ``user_id``'s configured default room on ``surface``,
    or None when there is none that answers there (ISSUE-477).

    **The one surface-aware reader of `user_profiles.default_room`**, called by
    the two resolvers that already exist — `default_web_room` on web,
    `notifications.resolve_conversation_token` on Talk — and by nothing else.
    (`configured_default_room` beneath it is the raw read, with one further
    caller; see its docstring.) A per-surface pair of columns would be two
    settings for one question and would drift; a third resolver would be the
    parallel path this issue exists to avoid.

    Returns the ref the surface actually addresses, which is not the same string
    on both: on web the canonical token *is* the room's id, while a `talk:` leaf
    carries the Nextcloud conversation id held in the room's `talk` binding. A
    room with no view on the surface asked for returns None and the caller's own
    ladder carries on — so a web-only room does not answer a bare `talk`, and a
    promoted room answers both.

    "Has a view" is per surface because the two are stored differently: web's is
    the user's own `web_chat_rooms` handle, Talk's is the room's binding. Web
    additionally asks that the view be *usable* — a handle the user archived or
    a room they dismissed is one they cannot see, and neither this nor
    `default_web_room` may write, so the answer here is None and the recovery is
    `ensure_default_web_chat_room`'s. Talk has no per-user view state to check.

    **Three kinds of `None` leave this function and only one of them is a
    fault** (ISSUE-479). The two *web view* arms — the room is dismissed, the
    handle is archived or absent — are **recoverable**: the next delivery
    through `ensure_default_web_chat_room` un-hides the room and clears the
    dismissal, so a pin that trips one is working. The **has-no-view** arms are
    neither recoverable nor a fault — they are the surface asymmetry two
    paragraphs up, and a web-only room refusing a bare `talk` is this setting
    behaving as specified. Nothing repairs those: the writer is web-only and
    mints no `talk` binding, which only the promote button writes (ISSUE-401).
    Terminal *and* a fault is `configured_default_room`'s four arms beneath,
    and that is the set the settings page marks — see
    `web_app._ignored_default_room_pin`. Do not read a `None` from here as
    benign on its own; which arm answered decides.
    """
    token = configured_default_room(conn, user_id)
    if token is None:
        return None
    if surface == "web":
        if is_room_dismissed(conn, token, user_id):
            return None
        for handle in list_web_chat_rooms(conn, user_id, include_archived=False):
            if handle.token == token:
                return token
        return None
    if surface == "talk":
        return talk_refs_for_member(conn, user_id).get(token) or None
    return None


def channel_room_tokens(conn: sqlite3.Connection, user_id: str) -> set[str]:
    """The user's machine-owned channel room tokens (`log_channel` /
    `alerts_channel`). Public because the settings payload flags them too."""
    row = conn.execute(
        "SELECT log_channel, alerts_channel FROM user_profiles WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    channels = {
        (row["log_channel"] or ""), (row["alerts_channel"] or "")
    } if row else set()
    channels.discard("")
    return channels


def _live_room(conn: sqlite3.Connection, token: str) -> "Room | None":
    """``token``'s registry row when the room exists and is not archived, else
    ``None``. The shared core of the four predicates below (ISSUE-479).

    Four of them answer some form of "can this room be delivered to" —
    `visible_room`, `_usable_as_delivery_default`, `configured_default_room` and
    `configured_delivery_room` — and this pair of tests is the whole of what they
    share: every one wants it and none of them disagrees about it. It was written
    out twice before, and held in agreement by comments cross-referencing each
    other, which is the failure ISSUE-473 was filed about re-forming one level up.

    Deliberately the *whole* of the shared part. Two arms stay out:

    - **Dismissal**, which is the decision ISSUE-479 existed to make.
      `visible_room` counts a hide, because "can this user open it" is the
      question the picker needs answered. The configured pin does not: a hide is
      a fact about the *web sidebar's view* of a room, so it is asked one level
      down in `configured_delivery_room` and undone by
      `ensure_default_web_chat_room`. Two things depend on that placement — Talk
      has no dismissal at all, so a room hidden in web must still answer a bare
      `talk`, and the pin outranks the hide as the more recent deliberate act.
      Folding it in here would break both at once.
    - **Membership**, because the callers that ask want different answers: sole
      membership for `_usable_as_delivery_default`, any membership for
      `configured_default_room`, and `visible_room` does not ask at all. Three
      questions that happen to touch one table.

    Takes no ``user_id``: both tests are facts about the room rather than about
    anyone's view of it, which is what keeps this a core rather than a predicate
    with a flag per caller. Returns the `Room` for the reason `visible_room`
    does — a caller that needs the name gets it off the same lookup.
    """
    room = get_room(conn, token)
    if room is None or room.archived:
        return None
    return room


def visible_room(
    conn: sqlite3.Connection, user_id: str, token: str,
) -> "Room | None":
    """``token``'s registry row when ``user_id`` can still open the room, else
    ``None``. Membership is the caller's question, not this one's.

    The same three tests `list_member_rooms` applies by default, for a single
    token: the row exists (its `JOIN` on `rooms`), `archived = 0`, and no
    `room_dismissals` tombstone. The first two are `_live_room`'s, shared
    with the configured pin; the dismissal is this predicate's own, and
    `_live_room`'s docstring says why it stays here rather than moving down.
    Two of the three have a live producer:

    - **A room the registry has archived.** `archive_orphaned_talk_rooms` sets
      `rooms.archived` when the bot leaves a Nextcloud conversation or the
      conversation is deleted, and leaves the per-user handle and the
      `room_members` row alone — so the room is invisible in web and dead on
      Talk while every handle-shaped test still passes it, and `deliver` writes
      into it perfectly happily. This is the one ISSUE-478 was filed on.
    - **A room the user hid.** `dismiss_room` keeps the membership, so
      membership alone cannot say a room is hidden.
    - **A room that no longer exists** has no producer, and the guard is
      defence in depth rather than a case anything reaches: `delete_room` takes
      `room_members`, `room_dismissals` and *every* participant's handle with
      the row, deliberately (ISSUE-134). It is kept because it is one comparison
      on a row already fetched, and because `room_display_name` would otherwise
      paper over the absence with the handle's own name.

    Split out of `_usable_as_delivery_default` for `web_app._user_web_rooms`
    (ISSUE-478), which needs exactly these three and must **not** have that
    function's other two: a shared or machine-owned room is refused as the
    *implicit* default and offered as a deliberate pin. Returning the `Room`
    rather than a bool is what lets the picker take the name off the same
    lookup instead of asking twice.
    """
    room = _live_room(conn, token)
    if room is None:
        return None
    if is_room_dismissed(conn, token, user_id):
        return None
    return room


def _usable_as_delivery_default(
    conn: sqlite3.Connection, user_id: str, token: str, channels: set[str],
) -> bool:
    """Whether ``token`` may be ``user_id``'s default delivery room.

    Seven exclusions, each about the room being written to unprompted. Three of
    them are `visible_room`'s — the room exists, is not archived, and the user
    has not hidden it — and are shared with the picker. The others are the
    ones that separate an *implicit* default from a room a user may pin:

    - **A room somebody else reads.** A shared Talk room is one other people are
      in, and a personal alert delivered there is delivered in front of them.
      Two tests: `room_is_shared`, which also counts a guest in the surface's
      roster, and "no member but this user", since a handle can outlive
      membership and a room whose one member is somebody else is not shared.
    - **A channel room.** `log_channel` and `alerts_channel` are machine-owned;
      the entrypoint even posts into `alerts` at boot, so activity alone would
      hand a user's default to whichever the daemon last wrote to.
    - **A phone room** (room-surface-model Stage 24). A private SMS or
      WhatsApp room is a read-only transcript of a phone thread, and a bare
      web delivery or a relay question landing there would sit in a room the
      user reads only from web and answers only by text. Any phone binding
      excludes, not only a private one: a WhatsApp group is shared and the
      arm below refuses it anyway.
    - **A room its group runs** (`is_group_run_room`). Later members read its
      history, so one with a single member is not private either.
    """
    if room_is_incognito(conn, token):
        return False
    if token in channels:
        return False
    room = visible_room(conn, user_id, token)
    if room is None or is_group_run_room(room):
        return False
    if room_has_phone_binding(conn, token):
        return False
    if room_is_shared(conn, token):
        return False
    return not (set(list_room_members(conn, token)) - {user_id})


def _default_room_candidates(
    conn: sqlite3.Connection, user_id: str,
) -> "list[Room]":
    """Registry rooms usable as ``user_id``'s default delivery target.

    Oldest first, **not** `list_member_rooms`' activity order, and that
    re-sort is the point: this feeds the branch that mints the handle a bare
    `web` route then lands on for good, so taking the most recently active room
    would make a permanent delivery target out of whichever room the user
    happened to speak in last — the surprise `default_web_room` exists to
    remove. `created_at` then `token`, so the order is total.

    The exclusions are `_usable_as_delivery_default`'s, shared with
    `default_web_room`. The two lists still differ on one axis, deliberately:
    this one is drawn from the registry (`rooms.archived`) while the lookup is
    drawn from the per-user handles (`web_chat_rooms.archived`), so a room the
    user hid is absent from the lookup and present here. That is what lets the
    fallback un-hide the user's own room rather than mint a second one — see
    `ensure_default_web_chat_room`.
    """
    channels = channel_room_tokens(conn, user_id)
    candidates = [
        room
        for room in list_member_rooms(conn, user_id, include_archived=False)
        if _usable_as_delivery_default(conn, user_id, room.token, channels)
    ]
    return sorted(candidates, key=lambda r: (r.created_at, r.token))


# The legacy `web_chat_messages` accessors (`add_web_chat_message` /
# `list_web_chat_messages` / `WebChatMessage`) are gone. Bot-delivered room
# messages — alerts, the verbose execution log, any notification routed to
# `web` — are written by `WebTransport.deliver` into the canonical `messages`
# store as `role='system'` rows and read back by `list_system_messages` /
# `list_system_messages_in_band` / `list_room_events_since`. The table itself
# is kept for now (its `delete_web_chat_room` cascade still references it);
# dropping it is a migration and out of scope.


def count_recent_web_sends(
    conn: sqlite3.Connection, user_id: str, window_seconds: int,
) -> int:
    """Count this user's web-chat sends within the last ``window_seconds`` —
    backs the per-user rate limit (no extra state).

    A send is a task, or a turn the speech gate recorded without answering,
    which has no task and is counted off its `speech_gate_decisions` row. That
    row is the exact set: a `task_id IS NULL` user row is also what a
    confirmation answer and a `!steer` note write, and neither is a send here.
    """
    window = f"-{int(window_seconds)} seconds"
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM tasks WHERE user_id = ? "
        "AND source_type = 'web' AND created_at > datetime('now', ?)) "
        "+ (SELECT COUNT(*) FROM speech_gate_decisions WHERE user_id = ? "
        "AND surface = 'web' AND spoke = 0 AND created_at > datetime('now', ?))",
        (user_id, window, user_id, window),
    ).fetchone()
    return int(row[0]) if row else 0


def count_recent_email_tasks(
    conn: sqlite3.Connection, user_id: str, window_seconds: int,
) -> int:
    """Count this user's email-origin tasks created within the last
    ``window_seconds`` — backs the per-user inbound volume budget (ISSUE-250).

    The email twin of ``count_recent_web_sends``, and deliberately the same
    shape: counting `tasks` rather than keeping a separate counter means the
    budget survives a daemon restart and cannot drift from what was actually
    created. A held (`pending_confirmation`) task counts — it cost a prompt and
    it will cost an invocation the moment it is approved. Strangers' runs count
    toward limits of their own (`mail.stranger_limits`) and not here.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE user_id = ? AND source_type = 'email' "
        "AND created_at > datetime('now', ?) AND NOT EXISTS ("
        "SELECT 1 FROM processed_emails p WHERE p.task_id = tasks.id "
        "AND p.stranger_run IS NOT NULL)",
        (user_id, f"-{int(window_seconds)} seconds"),
    ).fetchone()
    return int(row[0]) if row else 0


def count_recent_email_tasks_from_sender(
    conn: sqlite3.Connection, user_id: str, sender_email: str, window_seconds: int,
) -> int:
    """The same count, narrowed to one correspondent — the per-sender sub-budget.

    Read off `processed_emails` rather than `tasks`, because that is where the
    sender lives; `tasks` has no column for it. Only rows that actually produced
    a task count: a `quiet`, `discarded` or `throttled` row cost nothing, and
    counting the throttled ones would make throttling self-sustaining — a sender
    over budget could never come back under it.

    Compared on the addr-spec, not the raw header. The ledger stores the
    envelope sender verbatim, so the same person arrives as
    ``Loud <loud@example.com>`` on one message and ``loud@example.com`` on the
    next; treating those as two senders would leave the budget trivially
    evadable by varying the display name.
    """
    address = (parseaddr(sender_email or "")[1] or "").strip().lower()
    if not address:
        return 0
    rows = conn.execute(
        'SELECT sender_email FROM processed_emails WHERE user_id = ? '
        "AND task_id IS NOT NULL AND processed_at > datetime('now', ?)",
        (user_id, f"-{int(window_seconds)} seconds"),
    ).fetchall()
    count = 0
    for row in rows:
        other = (parseaddr(row["sender_email"] or "")[1] or "").strip().lower()
        if other == address:
            count += 1
    return count


def count_inflight_tasks_for_scheduled_job(
    conn: sqlite3.Connection, scheduled_job_id: int,
) -> int:
    """Count non-terminal tasks already queued for a scheduled job — backs the
    overlap guard in check_scheduled_jobs. A cron that can't keep up (e.g. a
    ``* * * * *`` job behind a wedged single background worker) must not stack a
    new run each tick; that grew a 130+ deep backlog one row/minute in the
    location-alert incident."""
    row = conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE scheduled_job_id = ? "
        "AND status IN ('pending', 'locked', 'running', 'pending_confirmation')",
        (scheduled_job_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def count_active_web_tasks(
    conn: sqlite3.Connection, token: str, user_id: str,
) -> int:
    """Count non-terminal tasks targeting a room's token — backs the busy-room
    guard on delete (won't drop a room a worker is still writing against).

    Counts every source_type, not just ``web``: a foreign task routed into the
    room (e.g. an email reply with ``conversation_token`` set to the room token)
    will also write to it via WebTransport.deliver, so deletion must wait on it
    too.

    Counts the room's permanent aliases too (`_room_ref_tokens` without
    surface refs): a phone room's pre-room tasks carry its hash token, and the
    delete removes them, so an unfinished one there blocks it the same way."""
    refs = _room_ref_tokens(conn, token, include_surface_refs=False)
    marks = ", ".join("?" for _ in refs)
    row = conn.execute(
        f"SELECT COUNT(*) FROM tasks WHERE conversation_token IN ({marks}) "
        "AND user_id = ? "
        "AND status IN ('pending', 'locked', 'running', 'pending_confirmation')",
        (*refs, user_id),
    ).fetchone()
    return int(row[0]) if row else 0


def count_active_room_tasks(conn: sqlite3.Connection, token: str) -> int:
    """Count non-terminal tasks targeting a room's token, **across every user**.

    The token-scoped sibling of `count_active_web_tasks`, for a guard on state
    that is room-global rather than per-user. A room's `CHANNEL.md` is one file
    shared by every member, so any member's worker may be writing it — filtering
    by the caller the way the delete guard does would refuse nothing in exactly
    the shared-room case that needs the guard most. A member leaving waits on
    their own tasks only; the creator's delete, which destroys the room for
    everyone, waits on this. Aliases included, as in `count_active_web_tasks`.
    """
    refs = _room_ref_tokens(conn, token, include_surface_refs=False)
    marks = ", ".join("?" for _ in refs)
    row = conn.execute(
        f"SELECT COUNT(*) FROM tasks WHERE conversation_token IN ({marks}) "
        "AND status IN ('pending', 'locked', 'running', 'pending_confirmation')",
        refs,
    ).fetchone()
    return int(row[0]) if row else 0


def delete_web_chat_room(
    conn: sqlite3.Connection, room_id: int, user_id: str,
) -> bool:
    """Hard-delete a room and every row keyed on its token, in one transaction.

    Returns ``False`` (deleting nothing) when the room is unknown or owned by
    another user. Removes, in order: the room's tasks' ``task_events``, grants,
    ``task_logs`` and ``task_steers``, those tasks, its ``web_chat_messages``, its ``channel_sleep_cycle_state``, and the
    room row itself, after the room's entries in the memory index
    (`_delete_room_index_rows`). The ``CHANNEL.md`` directory is not touched
    here: the caller removes it best-effort.

    An email thread or WhatsApp group the bot is switched off in keeps its
    switch (`_keep_switch`, #1381, #1403).
    """
    room = get_web_chat_room(conn, room_id)
    if room is None or room.user_id != user_id:
        return False
    kept = _keep_switch(conn, room.token)
    _delete_room_rows(conn, room.token, keep_switch=kept)
    return True


def _keep_switch(conn: sqlite3.Connection, token: str) -> str | None:
    """Reduce a room being deleted to its switch when the bot is off in an email
    thread or a WhatsApp group; that surface, or None when nothing outlives it.

    No `rooms` row stays, only: the binding (the thread's root Message-ID, the
    group's JID), the policy (whose room it was, when it was switched off),
    `room_vetoes` (who has to agree before it comes back) and people as
    `switch_person_digest`: everyone on a thread, since a mail's sender is
    looked up among them, and of a group the present vetoers, since leaving it
    agrees for them. A guest's veto is spelled by address on a thread, so the
    host can be told whom to ask, and by digest in a group, where they are
    asked in the group itself. Read by `transport.email.threads` and
    `transport.whatsapp.groups`, lifted by `rooms.veto.apply`, archived with
    its user by `removal_archive`.

    No other surface needs it: web hides a Talk room rather than deleting it, a
    private chat's next message is from its one user, and a web room has no
    conversation outside istota that would bring it back.
    """
    token = _canonical_room_token(conn, token, cross_surface=False)
    row = conn.execute(
        "SELECT b.surface FROM room_policy p JOIN room_bindings b "
        "ON b.room_token = p.room_token AND (b.surface = 'email' "
        "OR (b.surface = 'whatsapp' AND b.surface_ref LIKE '%@g.us')) "
        "WHERE p.room_token = ? AND p.vetoed_at IS NOT NULL", (token,),
    ).fetchone()
    if row is None:
        return None
    surface = row[0]
    conn.execute(
        "UPDATE room_policy SET vetoed_by = NULL, speech_mode = NULL, "
        "disposition = NULL, audience_told = NULL, "
        "host_user_id = COALESCE(host_user_id, "
        "(SELECT user_id FROM rooms WHERE token = room_policy.room_token)) "
        "WHERE room_token = ?", (token,),
    )
    conn.execute(
        "UPDATE room_vetoes SET participant_id = NULL WHERE room_token = ?", (token,),
    )
    conn.execute(
        "UPDATE room_bindings SET external_name = NULL WHERE room_token = ?", (token,),
    )
    people = {
        (row["surface_ref"], row["user_id"]) for row in conn.execute(
            "SELECT surface_ref, user_id FROM room_participants "
            "WHERE room_token = ? AND surface = ? AND left_at IS NULL", (token, surface),
        )
    }
    if surface == "email":
        people = {(ref, None) for ref, _ in people}
    else:
        vetoers = {row[0] for row in conn.execute(
            "SELECT person FROM room_vetoes WHERE room_token = ?", (token,))}
        taken = {ref for ref, _ in people}
        people = {
            (ref, user_id) for ref, user_id in people
            if (f"u:{user_id}" if user_id else f"{surface}:{ref}") in vetoers
        }
        # A user a roster did not name is still a member of the room, so still
        # holds it (`audience_persons`); the kept rows have no members table.
        for user_id in (set(list_room_members(conn, token))
                        - {user_id for _, user_id in people}):
            if f"u:{user_id}" in vetoers:
                last = conn.execute(
                    "SELECT surface_ref FROM room_participants WHERE room_token = ? "
                    "AND surface = ? AND user_id = ? ORDER BY id DESC LIMIT 1",
                    (token, surface, user_id),
                ).fetchone()
                ref = last[0] if last else None
                # Their number may be somebody else's by now.
                if ref is None or ref in taken:
                    ref = f"u:{user_id}"
                taken.add(ref)
                people.add((ref, user_id))
        for person in vetoers:
            if person.startswith(f"{surface}:"):
                digest = switch_person_digest(token, person.partition(":")[2])
                conn.execute(
                    "UPDATE room_vetoes SET person = ? WHERE room_token = ? AND person = ?",
                    (f"{surface}:{digest}", token, person),
                )
    conn.execute("DELETE FROM room_participants WHERE room_token = ?", (token,))
    conn.executemany(
        "INSERT INTO room_participants (room_token, surface, surface_ref, user_id, kind) "
        "VALUES (?, ?, ?, ?, 'guest')",
        [(token, surface, switch_person_digest(token, ref), user_id)
         for ref, user_id in sorted(people, key=str)],
    )
    return surface


def switch_person_digest(token: str, ref: str) -> str:
    """How `_keep_switch` records a person: enough to recognise them when they
    write, without their address or number. ``""`` stays ``""``."""
    return hashlib.sha256(f"{token}\0{ref}".encode()).hexdigest() if ref else ""


def drop_kept_switch(conn: sqlite3.Connection, token: str) -> None:
    """Forget what `_keep_switch` left of a deleted room."""
    for table in ("room_vetoes", "room_policy", "room_bindings", "room_participants"):
        conn.execute(f"DELETE FROM {table} WHERE room_token = ?", (token,))


def _delete_room_index_rows(conn: sqlite3.Connection, refs: list[str]) -> None:
    """The room's entries in the memory index, every member's and its own
    (ISSUE-1407).

    A turn is found by its task. Retention deletes tasks and keeps messages, so
    an older turn is found by the message that asked it here. An answer alone
    is not enough: a task of another room, or of none, can deliver into this one.
    """
    from istota.memory.search import delete_room_chunks

    marks = ", ".join("?" for _ in refs)
    turn_ids = {row[0] for row in conn.execute(
        f"SELECT id FROM tasks WHERE conversation_token IN ({marks})", refs,
    )}
    shown_ids = {row[0] for row in conn.execute(
        "SELECT DISTINCT m.task_id FROM messages m "
        f"WHERE m.room_token IN ({marks}) AND m.task_id IS NOT NULL "
        "AND m.role = 'user' "
        "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = m.task_id)",
        refs,
    )}
    delete_room_chunks(conn, refs, turn_ids=turn_ids, shown_ids=shown_ids)


def _delete_room_rows(
    conn: sqlite3.Connection, token: str, *, keep_switch: str | None = None,
) -> None:
    """Every row keyed on a room's token, the room itself included.

    The body of `delete_web_chat_room`, shared with the side-room removal in
    `_migrate_private_replies`. Commits nothing: the caller's transaction
    holds it. ``keep_switch`` is the surface `_keep_switch` kept the switch of,
    whose rows stay.
    """
    refs = _room_ref_tokens(conn, token, include_surface_refs=False)
    ref_marks = ", ".join("?" for _ in refs)
    # First, while the tasks and messages that say which turns were the room's
    # are there, and in the same transaction: a delete that cannot clear the
    # index fails whole rather than leaving the room's text searchable.
    _delete_room_index_rows(conn, refs)
    # Every member's tasks, not only the caller's: a web room can hold more
    # than one member, and a co-member's row would otherwise outlive its room.
    conn.execute(
        "DELETE FROM task_events WHERE task_id IN "
        f"(SELECT id FROM tasks WHERE conversation_token IN ({ref_marks}))",
        refs,
    )
    conn.execute(
        "DELETE FROM credential_task_grants WHERE task_id IN "
        f"(SELECT id FROM tasks WHERE conversation_token IN ({ref_marks}))",
        refs,
    )
    for table in ("task_logs", "task_steers"):
        conn.execute(
            f"DELETE FROM {table} WHERE task_id IN "
            f"(SELECT id FROM tasks WHERE conversation_token IN ({ref_marks}))",
            refs,
        )
    conn.execute(f"DELETE FROM tasks WHERE conversation_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM web_chat_messages WHERE token IN ({ref_marks})", refs)
    conn.execute(
        f"DELETE FROM channel_sleep_cycle_state WHERE conversation_token IN ({ref_marks})",
        refs,
    )
    # Unified-rooms tables — FK cascades are decorative (foreign_keys unset),
    # so hand-delete every row keyed on the token. Stars first: they key on
    # message ids that are about to disappear.
    conn.execute(
        "DELETE FROM message_stars WHERE message_id IN "
        f"(SELECT id FROM messages WHERE room_token IN ({ref_marks}))",
        refs,
    )
    conn.execute(f"DELETE FROM messages WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM message_deletions WHERE room_token IN ({ref_marks})", refs)
    if keep_switch:
        conn.execute(
            f"DELETE FROM room_bindings WHERE room_token IN ({ref_marks}) "
            "AND surface != ?", (*refs, keep_switch),
        )
    else:
        conn.execute(f"DELETE FROM room_bindings WHERE room_token IN ({ref_marks})", refs)
        conn.execute(f"DELETE FROM room_policy WHERE room_token IN ({ref_marks})", refs)
        conn.execute(f"DELETE FROM room_vetoes WHERE room_token IN ({ref_marks})", refs)
        conn.execute(f"DELETE FROM room_participants WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM room_read_state WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM room_members WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM room_dismissals WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM room_notices WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM room_epochs WHERE room_token IN ({ref_marks})", refs)
    conn.execute(f"DELETE FROM rooms WHERE token IN ({ref_marks})", refs)
    # Drop every participant's handle for the token, not just the requester's
    # (room_id): a promoted web room can accrue handles for other members, and
    # leaving an orphan handle pointing at a now-deleted room would suppress
    # their default-room creation and yield an empty room list (ISSUE-134).
    conn.execute(f"DELETE FROM web_chat_rooms WHERE token IN ({ref_marks})", refs)


# ---------------------------------------------------------------------------
# Unified Talk / web room sync — registry, bindings, canonical messages
# ---------------------------------------------------------------------------


@dataclass
class Room:
    """A surface-independent conversation. `token` is the canonical
    conversation_token; `origin` is the surface it was created on."""

    token: str
    user_id: str
    name: str | None
    origin: str
    created_at: str
    archived: bool
    model: str | None = None
    effort: str | None = None
    #: Standing brain default for this room (a kind), or None to inherit the
    #: instance default. Copied onto `tasks.brain` at `record_inbound`.
    brain: str | None = None
    #: The model namespace `model` was resolved in, recorded when it was
    #: written. Not derivable from `brain`: a kind the operator has dropped
    #: from `[brain] room_selectable` is refused at resolution time, so a
    #: `!room model` typed afterwards lands in the lane's namespace while
    #: `brain` still names the refused kind (ISSUE-420). None = not recorded.
    model_namespace: str | None = None
    #: The provider `model` is an id of, for a native room (model-catalogue
    #: D22). None = the brain's default provider. Admin-written only; copied
    #: onto `tasks.provider` at `record_inbound` beside `brain`.
    provider: str | None = None
    # Newest row in the room's canonical transcript, falling back to the room's
    # own creation time when it has never been spoken in. Populated only by the
    # queries that compute it (`list_member_rooms`) — a room fetched by token
    # carries None rather than a stale stamp.
    last_activity: str | None = None
    #: The group the room is linked to (multiplayer Stage 27), or None.
    group_id: str | None = None
    #: ``room`` keeps its own roster; ``group`` holds the linked group's
    #: current membership. See `is_group_owned_room`.
    membership_source: str = "room"
    #: Set at creation and never changed (ISSUE-892). See `room_is_incognito`.
    incognito: bool = False
    #: The group that runs the room, counted only while it is ``group_id``. Ask
    #: `is_group_run_room`.
    run_by_group: str | None = None
    #: The host who made an open offer to the group, counted only while they
    #: are the host.
    run_offered_by: str | None = None


@dataclass
class RoomBinding:
    """Maps a room's canonical token to one surface's native reference."""

    room_token: str
    surface: str
    surface_ref: str
    created_at: str


@dataclass
class Message:
    """One canonical, surface-neutral message in a room transcript."""

    id: int
    room_token: str
    role: str
    body: str
    title: str | None
    task_id: int | None
    origin_surface: str
    external_ids: dict | None
    created_at: str
    #: Display names of files the turn carried (display-only; the host paths
    #: live on the task row, which retention eventually deletes).
    attachments: list[str] | None = None
    #: Workspace paths for those files, positional against `attachments`, for
    #: linking a chip at `/chat/files`. A None entry isn't servable.
    attachment_paths: list[str | None] | None = None
    #: Canonical id of the message this one replies to, or None. May dangle —
    #: the parent can be hard-deleted, and the citation outlives it.
    reply_to_message_id: int | None = None
    #: Who wrote the row: an istota user id, or a sanitized external label. At
    #: most one is set by convention; a reader that finds both prefers the label.
    author_user_id: str | None = None
    author_label: str | None = None
    #: Canonical token of the shared room a private reply is about, or None.
    about_room_token: str | None = None
    #: The row's idempotency key, which names a privately parked task's
    #: question (`private_replies.PARK_PREFIXES`).
    delivery_reference: str | None = None


def _row_to_room(row: sqlite3.Row) -> Room:
    keys = row.keys()
    return Room(
        token=row["token"],
        user_id=row["user_id"],
        name=row["name"],
        origin=row["origin"],
        created_at=row["created_at"],
        archived=bool(row["archived"]),
        # Older DBs mid-migration may lack these columns; default to None.
        model=row["model"] if "model" in keys else None,
        effort=row["effort"] if "effort" in keys else None,
        brain=row["brain"] if "brain" in keys else None,
        model_namespace=(
            row["model_namespace"] if "model_namespace" in keys else None
        ),
        provider=row["provider"] if "provider" in keys else None,
        last_activity=row["last_activity"] if "last_activity" in keys else None,
        group_id=row["group_id"] if "group_id" in keys else None,
        membership_source=(
            row["membership_source"] if "membership_source" in keys else "room"
        ),
        incognito=bool(row["incognito"]) if "incognito" in keys else False,
        run_by_group=row["run_by_group"] if "run_by_group" in keys else None,
        run_offered_by=row["run_offered_by"] if "run_offered_by" in keys else None,
    )


def _row_to_room_binding(row: sqlite3.Row) -> RoomBinding:
    return RoomBinding(
        room_token=row["room_token"],
        surface=row["surface"],
        surface_ref=row["surface_ref"],
        created_at=row["created_at"],
    )


def _row_to_message(row: sqlite3.Row) -> Message:
    raw = row["external_ids"]
    external = json.loads(raw) if raw else None
    keys = row.keys()
    raw_att = row["attachments"] if "attachments" in keys else None
    raw_paths = row["attachment_paths"] if "attachment_paths" in keys else None
    return Message(
        attachments=json.loads(raw_att) if raw_att else None,
        attachment_paths=json.loads(raw_paths) if raw_paths else None,
        reply_to_message_id=(
            row["reply_to_message_id"] if "reply_to_message_id" in keys else None
        ),
        author_user_id=row["author_user_id"] if "author_user_id" in keys else None,
        author_label=row["author_label"] if "author_label" in keys else None,
        about_room_token=row["about_room_token"] if "about_room_token" in keys else None,
        delivery_reference=(
            row["delivery_reference"] if "delivery_reference" in keys else None
        ),
        id=row["id"],
        room_token=row["room_token"],
        role=row["role"],
        body=row["body"],
        title=row["title"],
        task_id=row["task_id"],
        origin_surface=row["origin_surface"],
        external_ids=external,
        created_at=row["created_at"],
    )


def mint_room_token() -> str:
    """Mint a path-safe, surface-independent room identity with 128 random bits."""
    return "rm_" + secrets.token_urlsafe(16)


def is_canonical_room_token(token: object) -> bool:
    """Recognise the minted namespace, without checking format or existence."""
    return isinstance(token, str) and token.startswith("rm_")


def register_room(
    conn: sqlite3.Connection,
    token: str | None,
    user_id: str,
    *,
    origin: str,
    name: str | None = None,
) -> Room:
    """Mint a room when `token` is None; explicit tokens support legacy imports.

    Idempotently register a room. If a row already exists for `token` it is
    returned unchanged (name/origin are not overwritten — first writer wins).

    The registering user is recorded as a member either way: `rooms.user_id` is
    only the creator/origin owner, but visibility is resolved through
    `room_members` (ISSUE-134), so a second participant registering against an
    existing room still becomes a member."""
    if token is None:
        token = mint_room_token()
    conn.execute(
        "INSERT OR IGNORE INTO rooms (token, user_id, name, origin) "
        "VALUES (?, ?, ?, ?)",
        (token, user_id, name, origin),
    )
    add_room_member(conn, token, user_id)
    room = get_room(conn, token)
    assert room is not None  # just inserted or already present
    return room


def register_bound_room(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    origin: str,
    name: str | None,
    surface: str,
    surface_ref: str,
) -> Room | None:
    """Mint a room and bind it to ``surface_ref``, or mint nothing.

    None when the bind is refused (another room already holds the ref), with the
    just-minted room removed again, so a caller can never be left holding a room
    no surface reaches (ISSUE-581). Callers still resolve first; this is the
    check behind that, not a replacement for it.
    """
    room = register_room(conn, None, user_id, origin=origin, name=name)
    if add_room_binding(conn, room.token, surface, surface_ref):
        return room
    # Nothing but register_room has written under this token yet.
    conn.execute("DELETE FROM room_members WHERE room_token = ?", (room.token,))
    conn.execute("DELETE FROM rooms WHERE token = ?", (room.token,))
    return None


def _invalidate_room_location_shares(
    conn: sqlite3.Connection, room_token: str, *, reason: str = "audience_changed",
) -> None:
    """Close room consent inside the roster writer's existing transaction."""
    # Older databases run roster migrations before schema.sql creates grants.
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='location_share_grants'",
    ).fetchone() is None:
        return
    rows = conn.execute(
        "UPDATE location_share_grants SET state=CASE WHEN state='held' THEN 'cancelled' "
        "ELSE 'revoked' END, closed_at=datetime('now'), close_reason=? "
        "WHERE room_token=? AND state IN ('held','active') RETURNING request_id",
        (reason, room_token),
    ).fetchall()
    for row in rows:
        task = conn.execute(
            "SELECT id FROM tasks WHERE whatsapp_confirmation_request_id=? "
            "AND status='pending_confirmation'",
            (row["request_id"],),
        ).fetchone()
        if task is not None:
            cancel_task(conn, task["id"])
        conn.execute(
            "UPDATE whatsapp_skill_requests SET state='cancelled', error_code=?, "
            "closed_at=datetime('now'), updated_at=datetime('now') WHERE id=? AND state='held'",
            (reason, row["request_id"]),
        )


def add_room_member(
    conn: sqlite3.Connection, room_token: str, user_id: str,
    *, acknowledged: bool = False, keep_archived: bool = False,
) -> None:
    """Idempotently record that `user_id` is a participant in `room_token`.

    A member reads the room, so a new one grows its audience, which is recorded
    unless `acknowledged` — see `note_audience_join`.

    An archive from an earlier stay ends with the join, unless `keep_archived`,
    which is for giving back a member row that hiding took. For somebody on the
    roster already nothing changes, so neither their own messages nor being
    added again unarchives the room.

    A joiner's web cursor is seeded at the room's history, the rule the sidebar
    applies on first listing, so the push badge agrees with it before any
    listing (ISSUE-1204). An empty room seeds nothing: no row is cursor 0
    anyway, and the listing's seed still covers a backlog mirrored in later.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    joining = not _on_room_roster(conn, room_token, user_id)
    audience = audience_persons(conn, room_token) if joining else set()
    conn.execute(
        "INSERT OR IGNORE INTO room_members (room_token, user_id) VALUES (?, ?)",
        (room_token, user_id),
    )
    if joining:
        if not keep_archived:
            set_room_archived_for(conn, room_token, user_id, False)
        if room_max_message_id(conn, room_token):
            initialize_room_read_state(conn, room_token, "web", user_id)
        _invalidate_room_location_shares(conn, room_token)
        note_audience_join(
            conn, room_token, f"u:{user_id}", audience,
            reason="member_add", acknowledged=acknowledged,
        )


def remove_room_member(conn: sqlite3.Connection, room_token: str, user_id: str) -> None:
    """Drop `user_id`'s membership and web presence, the roster half of
    `drop_web_room_member`. Never a hide: `dismiss_room` is that, and keeps the
    membership. The shared room, its transcript, and other members are untouched.

    Their web presence in `room_participants` ends with it: web has no roster
    to sync, so membership is the only thing saying they are still there, and a
    row left present would keep `room_is_shared` true for a room they left.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    removed = conn.execute(
        "DELETE FROM room_members WHERE room_token = ? AND user_id = ?",
        (room_token, user_id),
    )
    departed = conn.execute(
        "UPDATE room_participants SET left_at = datetime('now') "
        "WHERE room_token = ? AND surface = 'web' AND user_id = ? "
        "AND left_at IS NULL",
        (room_token, user_id),
    )
    if removed.rowcount or departed.rowcount:
        _invalidate_room_location_shares(conn, room_token)


def is_room_member(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """Whether ``user_id`` is in the room: a roster row the room admits.

    The access answer, so it asks `group_room_admits_sql` too: a group-owned
    room whose group was archived, or a roster row written around the group,
    admits nobody, whatever the roster says. `_on_room_roster` is the bare
    roster fact, for the writers that keep the roster.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        "SELECT 1 FROM room_members m LEFT JOIN rooms r ON r.token = m.room_token "
        "WHERE m.room_token = ? AND m.user_id = ? "
        f"AND (r.token IS NULL OR {group_room_admits_sql('r', 'm.user_id')}) LIMIT 1",
        (room_token, user_id),
    ).fetchone()
    return row is not None


def _on_room_roster(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM room_members WHERE room_token = ? AND user_id = ? LIMIT 1",
        (room_token, user_id),
    ).fetchone()
    return row is not None


def shares_room_with(conn: sqlite3.Connection, user_a: str, user_b: str) -> bool:
    """True when both users are members of at least one room in common.

    The visibility predicate for a co-member's avatar. Written now rather than
    when web rooms gain a second member, because retrofitting an authorization
    predicate onto a URL clients have already cached is the worse order — and
    group Talk rooms are already multi-member, so it is not purely future work.

    Wider than "a co-member sees a co-member", and deliberately so rather than
    by oversight: `_istota_members_for_conversation` seeds `room_members` for
    every istota user in a Talk conversation the first time the poll registers
    it, and `ingest.record_inbound` adds any sender. So the real predicate is
    "anyone who can put A in a Talk room with them can read A's face" — the
    same access they already have to A's name and presence in Talk. Accepted
    for a face; a future source with more to disclose must not inherit it
    unexamined.

    **Membership here, and not what the room list renders.** `room_dismissals`
    and `rooms.archived` are deliberately not subtracted, though
    `list_member_rooms` subtracts both. Hiding a room in the web UI is a
    display decision, not leaving the conversation: it writes the dismissal and
    keeps the `room_members` row, so the two people are still in that room
    together.

    The consequence for the avatar endpoint is stated where the cache policy
    is: the five-minute window bounds how long a client may hold whatever this
    answers, and claims nothing about what ends the grant.

    `idx_room_members_user` covers both sides of the self-join.
    """
    row = conn.execute(
        """
        SELECT 1 FROM room_members a
        JOIN room_members b ON a.room_token = b.room_token
        WHERE a.user_id = ? AND b.user_id = ? LIMIT 1
        """,
        (user_a, user_b),
    ).fetchone()
    return row is not None


def dismiss_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> None:
    """Tombstone a room as archived for `user_id`. They stay a member, and so
    one of the room's readers; `list_member_rooms` excludes a dismissed room
    whatever the membership. Cleared by `undismiss_room`. The web routes go
    through `set_room_archived_for`, which keeps the handle in step."""
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    conn.execute(
        "INSERT OR IGNORE INTO room_dismissals (room_token, user_id) VALUES (?, ?)",
        (room_token, user_id),
    )


def undismiss_room(conn: sqlite3.Connection, room_token: str, user_id: str) -> None:
    """Clear the tombstone alone. Call `set_room_archived_for`, which keeps the
    handle in step."""
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    conn.execute(
        "DELETE FROM room_dismissals WHERE room_token = ? AND user_id = ?",
        (room_token, user_id),
    )


def is_room_dismissed(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        "SELECT 1 FROM room_dismissals WHERE room_token = ? AND user_id = ? LIMIT 1",
        (room_token, user_id),
    ).fetchone()
    return row is not None


def archived_rooms_for_member(
    conn: sqlite3.Connection, user_id: str,
) -> dict[str, str]:
    """Canonical token -> when `user_id` archived the room, in SQLite's format.

    Every dismissal of theirs, a room they have left included: the caller holds
    the rooms, as with `talk_refs_for_member`.
    """
    rows = conn.execute(
        "SELECT room_token, dismissed_at FROM room_dismissals WHERE user_id = ?",
        (user_id,),
    ).fetchall()
    return {row["room_token"]: row["dismissed_at"] for row in rows}


def set_room_archived_for(
    conn: sqlite3.Connection, room_token: str, user_id: str, archived: bool,
) -> bool:
    """Archive or unarchive a room for one person. True if it changed.

    The dismissal is the fact and `web_chat_rooms.archived` the copy of it on
    the person's handle. Nobody else's view of the room changes, and neither
    does `rooms.archived`, which says the room is dead on its surface
    (`set_room_archived`).

    Unarchiving moves their web read cursor to the newest message, or all that
    was said meanwhile would arrive as unread at once.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    changed = is_room_dismissed(conn, room_token, user_id) != archived
    if archived:
        dismiss_room(conn, room_token, user_id)
    else:
        undismiss_room(conn, room_token, user_id)
    refs = _room_ref_tokens(conn, room_token, include_surface_refs=False)
    placeholders = ", ".join("?" for _ in refs)
    conn.execute(
        "UPDATE web_chat_rooms SET archived = ?, updated_at = datetime('now') "
        f"WHERE user_id = ? AND archived != ? AND token IN ({placeholders})",
        (int(archived), user_id, int(archived), *refs),
    )
    if changed and not archived:
        advance_room_read_state(
            conn, room_token, "web", room_max_message_id(conn, room_token), user_id,
        )
    return changed


def list_room_members(conn: sqlite3.Connection, room_token: str) -> list[str]:
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    rows = conn.execute(
        "SELECT user_id FROM room_members WHERE room_token = ? ORDER BY user_id",
        (room_token,),
    ).fetchall()
    return [r["user_id"] for r in rows]


def room_reader_ids(conn: sqlite3.Connection, room_token: str) -> set[str]:
    """Every user with a way into the room from web: on the roster, present on
    web, or holding a handle. What `drop_web_room_member` ends."""
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    refs = _room_ref_tokens(conn, room_token, include_surface_refs=False)
    placeholders = ", ".join("?" for _ in refs)
    return {row["user_id"] for row in conn.execute(
        "SELECT user_id FROM room_members WHERE room_token = ? "
        "UNION SELECT user_id FROM room_participants WHERE room_token = ? "
        "AND surface = 'web' AND user_id IS NOT NULL AND left_at IS NULL "
        f"UNION SELECT user_id FROM web_chat_rooms WHERE token IN ({placeholders})",
        (room_token, room_token, *refs),
    )}


def count_room_messages(conn: sqlite3.Connection, room_token: str) -> int:
    """How many transcript rows the room holds: what adding a member discloses."""
    return int(conn.execute(
        "SELECT COUNT(*) FROM messages WHERE room_token = ?", (room_token,),
    ).fetchone()[0])


def note_member_turn(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """An istota user spoke in this room: make them a member.

    Every sender is a member, so a shared room surfaces in each participant's
    web list (ISSUE-134). A member who archived it keeps it archived, whatever
    they write there; only a new join ends that (`add_room_member`). One helper
    because two paths reach it: `record_inbound` for every stored turn, and the
    Talk poller for a turn it consumes before ingest (a `!command`, a
    confirmation answer).

    False, writing nothing, when the room refuses them (`group_room_admits`):
    speaking in a group-owned room never brings back someone the group
    removed, so the caller drops the turn.
    """
    if not group_room_admits(conn, room_token, user_id):
        return False
    add_room_member(conn, room_token, user_id)
    return True


def add_web_room_member(
    conn: sqlite3.Connection, room_token: str, user_id: str,
    *, display_name: str | None = None,
) -> bool:
    """Make an istota user a member of a web room by the creator's act; True if new.

    Two writes, because each answers a different reader: the membership row
    puts the room in their sidebar, and a present `principal` web participant
    row counts them in the room's audience before they have said anything.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    added = not _on_room_roster(conn, room_token, user_id)
    add_room_member(conn, room_token, user_id, acknowledged=True)
    upsert_room_participant(
        conn, room_token=room_token, surface="web", surface_ref=user_id,
        kind="principal", user_id=user_id, display_name=display_name,
        acknowledged=True,
    )
    return added


def drop_web_room_member(
    conn: sqlite3.Connection, room_token: str, user_id: str,
) -> None:
    """Take a user out of a web room for good: membership, presence and handle.

    The handle goes too: with it, a removed member could read on, or post once
    and be re-added by `record_inbound`. Their messages stay.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    remove_room_member(conn, room_token, user_id)
    refs = _room_ref_tokens(conn, room_token, include_surface_refs=False)
    placeholders = ", ".join("?" for _ in refs)
    conn.execute(
        f"DELETE FROM web_chat_rooms WHERE user_id = ? AND token IN ({placeholders})",
        (user_id, *refs),
    )


PARTICIPANT_KINDS = ("principal", "guest", "agent")


def upsert_room_participant(
    conn: sqlite3.Connection,
    *,
    room_token: str,
    surface: str,
    surface_ref: str,
    kind: str,
    user_id: str | None = None,
    display_name: str | None = None,
    acknowledged: bool = False,
    is_own_bot: bool = False,
) -> int:
    """Record a participant as present in a room; the row's id.

    A human who was not already in the room's audience grows it, which is
    recorded unless `acknowledged` — see `note_audience_join`.

    Keyed on the *present* row — `(room_token, surface, surface_ref)` with
    `left_at IS NULL`, the partial unique index — so a participant still here is
    one row however often they speak, and one who left and came back is a new
    row. `kind` is overwritten with the caller's current classification (a guest
    who became a member is a principal from their next turn); `user_id` and
    `display_name` are overwritten only by a value, so a later ref that could
    not be mapped does not erase an earlier mapping.
    """
    if kind not in PARTICIPANT_KINDS:
        raise ValueError(f"unknown participant kind: {kind!r}")
    if kind == "guest" and is_group_owned_room(get_room(conn, room_token)):
        # Every reader of a group-owned room is a group member; a guest would
        # be an audience the group never agreed to.
        raise ValueError("a group-owned room takes no guests")
    previous = conn.execute(
        "SELECT kind, user_id FROM room_participants WHERE room_token = ? AND surface = ? "
        "AND surface_ref = ? AND left_at IS NULL",
        (room_token, surface, surface_ref),
    ).fetchone()
    if previous is not None and previous["user_id"] is None and user_id:
        bind_room_participant_user(
            conn, room_token, surface=surface, surface_ref=surface_ref,
            user_id=user_id,
        )
        previous = {"kind": previous["kind"], "user_id": user_id}
    joining = kind != "agent" and previous is None
    audience = audience_persons(conn, room_token) if joining else set()
    row = conn.execute(
        "INSERT INTO room_participants "
        "(room_token, surface, surface_ref, user_id, kind, display_name) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (room_token, surface, surface_ref) WHERE left_at IS NULL "
        "DO UPDATE SET kind = excluded.kind, "
        "  user_id = COALESCE(excluded.user_id, room_participants.user_id), "
        "  display_name = COALESCE(excluded.display_name, room_participants.display_name) "
        "RETURNING id",
        (room_token, surface, surface_ref, user_id or None, kind, display_name or None),
    ).fetchone()
    if ((previous is None and not (is_own_bot and kind == "agent"))
            or (previous is not None and (previous["kind"] != kind
                or (user_id and previous["user_id"] != user_id)))):
        _invalidate_room_location_shares(conn, room_token)
    if joining:
        note_audience_join(
            conn, room_token,
            f"u:{user_id}" if user_id else f"{surface}:{surface_ref}", audience,
            reason=f"{surface}_join", acknowledged=acknowledged,
        )
    return int(row[0])


def bind_room_participant_user(
    conn: sqlite3.Connection,
    room_token: str,
    *,
    surface: str,
    surface_ref: str,
    user_id: str,
) -> bool:
    """A present participant nobody had mapped is now `user_id`; True if so.

    The audience spells them `u:<user>` from here on instead of
    `<surface>:<ref>`, so what is recorded under the old spelling moves with
    them (ISSUE-995, `respell_audience_person`). Only a row with no `user_id`
    is bound, so an existing mapping is never replaced.
    """
    bound = conn.execute(
        "UPDATE room_participants SET user_id = ? "
        "WHERE room_token = ? AND surface = ? AND surface_ref = ? "
        "AND left_at IS NULL AND user_id IS NULL",
        (user_id, room_token, surface, surface_ref),
    ).rowcount
    if not bound:
        return False
    respell_audience_person(
        conn, room_token, old=f"{surface}:{surface_ref}", new=f"u:{user_id}",
    )
    _invalidate_room_location_shares(conn, room_token)
    return True


def respell_audience_person(
    conn: sqlite3.Connection, room_token: str, *, old: str, new: str,
) -> None:
    """A present participant's `audience_persons` spelling changed.

    Every table keyed on that spelling moves with them: their recorded joins
    (ISSUE-995), the veto they hold (ISSUE-1147) and whom the room was told
    about, so nobody is announced twice. A veto left on the old
    spelling matches nobody present, so a vetoer still in the room reads as
    having left. A veto row already under the new spelling is merged into, and
    the merge stays an objection if either row was one.
    """
    if old == new:
        return
    conn.execute(
        "UPDATE room_epochs SET person = ? WHERE room_token = ? AND person = ?",
        (new, room_token, old),
    )
    row = conn.execute(
        "SELECT audience_told FROM room_policy WHERE room_token = ?", (room_token,),
    ).fetchone()
    group_id, told = audience_told(row[0] if row is not None else None)
    if old in told:
        set_audience_told(conn, room_token, group_id, told - {old} | {new})
    conn.execute(
        "INSERT INTO room_vetoes "
        "(room_token, person, participant_id, vetoed_at, agreed_at) "
        "SELECT room_token, ?, participant_id, vetoed_at, agreed_at "
        "FROM room_vetoes WHERE room_token = ? AND person = ? "
        "ON CONFLICT (room_token, person) DO UPDATE SET "
        "  vetoed_at = MIN(room_vetoes.vetoed_at, excluded.vetoed_at), "
        "  agreed_at = CASE WHEN room_vetoes.agreed_at IS NULL "
        "    OR excluded.agreed_at IS NULL THEN NULL "
        "    ELSE MAX(room_vetoes.agreed_at, excluded.agreed_at) END, "
        "  participant_id = COALESCE(excluded.participant_id, "
        "    room_vetoes.participant_id)",
        (new, room_token, old),
    )
    conn.execute(
        "DELETE FROM room_vetoes WHERE room_token = ? AND person = ?",
        (room_token, old),
    )


def sync_room_roster(
    conn: sqlite3.Connection,
    *,
    room_token: str,
    surface: str,
    present: Sequence[str],
) -> int:
    """Stamp `left_at` on every present participant of `surface` not in `present`.

    `present` is the surface's own roster, as refs. Only that surface's rows are
    touched: a surface reports who is on it, never who is on another. The
    caller upserts the present ones itself. Returns how many rows left. A caller
    whose roster fetch failed must not call this — an empty list here means
    everyone left.

    Agents are exempt: a Talk bot posts without ever being on the roster, so
    ending its row here would mint a new one on each of its turns.
    """
    placeholders = ", ".join("?" for _ in present)
    exclusion = f"AND surface_ref NOT IN ({placeholders})" if present else ""
    cur = conn.execute(
        "UPDATE room_participants SET left_at = datetime('now') "
        "WHERE room_token = ? AND surface = ? AND left_at IS NULL "
        f"AND kind != 'agent' {exclusion}",
        (room_token, surface, *present),
    )
    if cur.rowcount:
        _invalidate_room_location_shares(conn, room_token)
    return cur.rowcount or 0


def room_is_shared(conn: sqlite3.Connection, room_token: str) -> bool:
    """More than one human is in this room: present participants, or members.

    Humans are counted, not rows — one istota user present on both Talk and web
    is one person — and agents are not humans. The member half covers the
    istota users who read the room in the web view without being in the
    surface's roster: they are part of whoever reads an answer posted there.

    A room whose roster is known to be out of date (`mark_roster_unknown`)
    counts as shared until it is read again.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    if roster_unknown(conn, room_token):
        return True
    humans = conn.execute(
        "SELECT COUNT(DISTINCT CASE WHEN user_id IS NOT NULL THEN 'u:' || user_id "
        "  ELSE surface || ':' || surface_ref END) "
        "FROM room_participants "
        "WHERE room_token = ? AND left_at IS NULL AND kind != 'agent'",
        (room_token,),
    ).fetchone()[0]
    if humans > 1:
        return True
    members = conn.execute(
        "SELECT COUNT(*) FROM room_members WHERE room_token = ?", (room_token,),
    ).fetchone()[0]
    return members > 1


def roster_unknown(conn: sqlite3.Connection, room_token: str) -> bool:
    """Whether a surface said this room's people changed and could not then say
    who they are."""
    return conn.execute(
        "SELECT 1 FROM room_epochs WHERE room_token = ? AND epoch = 0 "
        "AND reason GLOB 'roster_unknown:*' LIMIT 1", (room_token,),
    ).fetchone() is not None


def mark_roster_unknown(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> None:
    """Record that `surface`'s roster here changed and could not be read.

    Only for a change that was announced: a failed read alone says nothing
    about a room, and marking one would stop its deliveries in every outage.
    Kept beside the baseline markers (`audience_baseline_pending`), so it
    outlives a restart and goes with the room.
    """
    added = conn.execute(
        "INSERT OR IGNORE INTO room_epochs (room_token, epoch, reason) "
        "VALUES (?, 0, ?)", (room_token, f"roster_unknown:{surface}"),
    ).rowcount
    if added:
        _invalidate_room_location_shares(conn, room_token)


def clear_roster_unknown(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> None:
    """`surface`'s roster for this room has been read again."""
    conn.execute(
        "DELETE FROM room_epochs WHERE room_token = ? AND epoch = 0 AND reason = ?",
        (room_token, f"roster_unknown:{surface}"),
    )


def others_read_room(conn: sqlite3.Connection, room_token: str) -> bool:
    """Whether what one person alone was given must stay out of this room.

    `room_is_shared`, and a room its group runs at any headcount, since later
    members read its history.
    """
    room = get_room(conn, _canonical_room_token(conn, room_token, cross_surface=False))
    return is_group_run_room(room) or room_is_shared(conn, room_token)


def room_was_ever_shared(conn: sqlite3.Connection, room_token: str) -> bool:
    """More than one human has ever been in this room, present or not.

    `room_is_shared` answers who reads the room now; this answers who could
    have written its notes. Participant rows are a history (`left_at`, never a
    delete), so a member or guest who left still counts, counted the way
    `room_is_shared` counts.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    humans = conn.execute(
        "SELECT COUNT(*) FROM ("
        "SELECT CASE WHEN user_id IS NOT NULL THEN 'u:' || user_id "
        "  ELSE surface || ':' || surface_ref END "
        "FROM room_participants WHERE room_token = ? AND kind != 'agent' "
        "UNION SELECT 'u:' || user_id FROM room_members WHERE room_token = ?)",
        (room_token, room_token),
    ).fetchone()[0]
    return humans > 1


# ---------------------------------------------------------------------------
# Who reads a room, and what a room shows of its own past
# ---------------------------------------------------------------------------

_PERSON_SQL = (
    "CASE WHEN user_id IS NOT NULL THEN 'u:' || user_id "
    "ELSE surface || ':' || surface_ref END"
)

_AUDIENCE_PERSONS_SQL = (
    f"SELECT {_PERSON_SQL} FROM room_participants "
    "WHERE room_token = ? AND left_at IS NULL AND kind != 'agent' "
    "UNION SELECT 'u:' || user_id FROM room_members WHERE room_token = ?"
)


def audience_persons(conn: sqlite3.Connection, room_token: str) -> set[str]:
    """Who reads a room now: present human participants and members.

    Spelled as `room_is_shared` counts them — `u:<user>` for an istota user on
    any surface, `<surface>:<ref>` for anyone else — so one person on Talk and
    web is one reader.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    return {
        r[0] for r in conn.execute(_AUDIENCE_PERSONS_SQL, (room_token, room_token))
    }


def participant_persons(conn: sqlite3.Connection, ids: Collection[int]) -> set[str]:
    """These `room_participants` rows as `audience_persons` spells people,
    another bot's included."""
    marks = ", ".join("?" for _ in ids)
    return {row[0] for row in conn.execute(
        f"SELECT {_PERSON_SQL} FROM room_participants WHERE id IN ({marks})", tuple(ids))}


def audience_told(stored: str | None) -> tuple[str, set[str]]:
    """``room_policy.audience_told`` read back: the group a room was last told
    about, and the people who kept its material out, as `audience_persons`
    spells them. No group and nobody for a value that says neither."""
    try:
        told = json.loads(stored or "")
        return str(told["group"]), set(told["people"])
    except (ValueError, KeyError, TypeError):
        return "", set()


def set_audience_told(
    conn: sqlite3.Connection, room_token: str, group_id: str, people: Collection[str],
) -> None:
    """The writer beside `audience_told`. NULL is a room told nothing yet."""
    conn.execute(
        "UPDATE room_policy SET audience_told = ? WHERE room_token = ?",
        (json.dumps({"group": group_id, "people": sorted(people)}), room_token),
    )


def clear_audience_told(conn: sqlite3.Connection, room_token: str) -> None:
    """Whoever is in the way next is announced, whoever was told before."""
    conn.execute(
        "UPDATE room_policy SET audience_told = NULL "
        "WHERE room_token = ? AND audience_told IS NOT NULL", (room_token,),
    )


def _only_reader(conn: sqlite3.Connection, room_token: str) -> str | None:
    """The istota user who alone reads this room, or None: several people do,
    nobody does, the one who is left is no user here, or it is a group's own."""
    if others_read_room(conn, room_token):
        return None
    persons = audience_persons(conn, _canonical_room_token(conn, room_token))
    if len(persons) != 1:
        return None
    person = persons.pop()
    return person.removeprefix("u:") if person.startswith("u:") else None


def _canonical_room_token(
    conn: sqlite3.Connection, token: str, *, surface: str = "",
    cross_surface: bool = True,
) -> str:
    """Resolve a room identity, a permitted binding, then a permanent alias.

    Unknown tokens stay unchanged for history callers. Delivery callers pass
    their surface and disable cross-surface binding lookup, then verify the
    result names a room. A mapping to a deleted room is not a live identity.
    """
    if get_room(conn, token) is not None:
        return token
    mapping = conn.execute(
        "SELECT m.new_token, r.token FROM room_token_migration m "
        "LEFT JOIN rooms r ON r.token = m.new_token WHERE m.old_token = ?",
        (token,),
    ).fetchone()
    if mapping is not None and mapping[1] is None:
        # The permanent alias is also a tombstone. A reused surface ref must
        # not turn an old bookmark or descriptor into access to another room.
        return token
    bound = resolve_room_token(conn, surface, token) if surface else None
    if bound is None and cross_surface:
        bound = find_room_token_by_ref(conn, token)
    if bound is not None:
        return bound
    return mapping[0] if mapping is not None else token


def room_ref_tokens(
    conn: sqlite3.Connection, room_token: str, *, include_surface_refs: bool = True,
) -> list[str]:
    """`_room_ref_tokens`, for callers outside this module."""
    return _room_ref_tokens(conn, room_token, include_surface_refs=include_surface_refs)


def _room_ref_tokens(
    conn: sqlite3.Connection, room_token: str, *, include_surface_refs: bool = True,
) -> list[str]:
    """The current identity, permanent aliases and optionally bound surface refs.

    History keeps its existing token namespace by excluding surface refs.
    """
    room_token = _canonical_room_token(conn, room_token, cross_surface=include_surface_refs)
    refs = [room_token]
    if include_surface_refs:
        for row in conn.execute(
            "SELECT surface_ref FROM room_bindings WHERE room_token = ?", (room_token,),
        ):
            if row[0] not in refs:
                refs.append(row[0])
    for row in conn.execute(
        "SELECT old_token FROM room_token_migration WHERE new_token = ? ORDER BY old_token",
        (room_token,),
    ):
        if row[0] not in refs and _canonical_room_token(
            conn, row[0], cross_surface=False,
        ) == room_token:
            refs.append(row[0])
    return refs


def room_is_deleted(conn: sqlite3.Connection, token: str) -> bool:
    """Whether ``token`` certainly named a room that has been deleted.

    Only a token that cannot have come from anywhere else: one `register_room`
    minted, or an old name in `room_token_migration`, which outlives its room.
    Any other token without a room (a Talk conversation not registered, a mail
    thread's hash, a name given on the command line) answers False.
    """
    if get_room(conn, token) is not None:
        return False
    alias = conn.execute(
        "SELECT new_token FROM room_token_migration WHERE old_token = ?", (token,),
    ).fetchone()
    if alias is not None:
        return get_room(conn, alias[0]) is None
    return is_canonical_room_token(token)


def note_audience_join(
    conn: sqlite3.Connection,
    room_token: str,
    person: str,
    audience_before: set[str],
    *,
    reason: str,
    acknowledged: bool = False,
) -> int | None:
    """Record `person` joining as the room's next epoch; its number, or None.

    Recorded only when somebody else was already reading the room, the person
    was not among them (the same user on a second surface is not a join), and
    the caller did not say `acknowledged` (founders, and web's add).

    An epoch hides nothing: the bot uses a room's whole history whoever joined
    since (#1395). The number versions the audience for a location share
    (`location.sharing`), and the person is a trace that somebody else was here
    (`maintenance.removal_archive`). The `after_*` columns held the boundary
    earlier releases read; nothing writes or reads them now.
    """
    if acknowledged or not audience_before or person in audience_before:
        return None
    row = conn.execute(
        "INSERT INTO room_epochs (room_token, epoch, reason, person) "
        "SELECT ?, COALESCE(MAX(epoch), 0) + 1, ?, ? "
        "FROM room_epochs WHERE room_token = ? "
        "RETURNING epoch",
        (room_token, reason, person, room_token),
    ).fetchone()
    return int(row[0])


def audience_baseline_pending(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> bool:
    """Whether this room's next `surface` roster is its baseline, not joins.

    True only for a room the `room_epochs_v1` migration found already bound to
    `surface` and whose roster has not been observed since. A room made after
    that records its baseline where its roster is first known (Talk
    registration, promotion to Talk), so a roster first seen later — once
    somebody could already have been added — is compared against the room's
    audience like any other.
    """
    return (
        _has_epoch_marker(conn, room_token, f"pending:{surface}")
        and not audience_baseline_taken(conn, room_token, surface)
    )


def audience_baseline_taken(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> bool:
    """Whether a first `surface` roster is on record (`mark_audience_baseline`)."""
    return _has_epoch_marker(conn, room_token, f"baseline:{surface}")


def _has_epoch_marker(conn: sqlite3.Connection, room_token: str, reason: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM room_epochs WHERE room_token = ? AND epoch = 0 AND reason = ?",
        (room_token, reason),
    ).fetchone() is not None


def mark_audience_baseline(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> None:
    """Record that `surface`'s roster has now been observed for this room.

    The first roster a room is seen with is a new room's founders, or on the
    day this shipped every existing room's people, not somebody joining. That observation writes this row
    instead of epochs, and only a later roster can grow the audience.
    """
    conn.execute(
        "INSERT OR IGNORE INTO room_epochs (room_token, epoch, reason) "
        "VALUES (?, 0, ?)", (room_token, f"baseline:{surface}"),
    )


def turns_before_sharing(
    conn: sqlite3.Connection, room_token: str, task_ids: Iterable[int],
) -> set[int]:
    """Which of `task_ids` ran while one person alone read the room.

    Such a turn could use the reader's own memory and anything else of theirs,
    so once somebody joins, only what the transcript shows of it may be used:
    not its actions, its trace or a result that was never posted (#1395).

    Read off `tasks.audience`, and for a turn without one (a job, or a task
    from before the column) off who was in the room when it was created. One
    whose task row retention deleted is dated by its first message here, and an
    id with neither counts, since nothing says who read it. A group's own room
    has none: its turns run for the group's later members from the start.
    """
    ids = sorted({int(i) for i in task_ids})
    room_token = _canonical_room_token(conn, room_token)
    room = get_room(conn, room_token)
    if not ids or room is None or is_group_owned_room(room):
        return set()
    marks = ", ".join("?" for _ in ids)
    stays: dict[str, list[tuple[str, str | None]]] | None = None
    before = set(ids)
    for row in conn.execute(
        "SELECT id, audience, is_group_chat, created_at FROM tasks "
        f"WHERE id IN ({marks}) "
        "UNION ALL SELECT task_id, NULL, 0, MIN(created_at) FROM messages "
        f"WHERE room_token = ? AND task_id IN ({marks}) "
        "AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.id = messages.task_id) "
        "GROUP BY task_id", (*ids, room_token, *ids),
    ).fetchall():
        if row["audience"]:
            shared = row["audience"] != "private"
        elif row["is_group_chat"]:
            shared = True
        else:
            if stays is None:
                stays = _audience_stays(conn, room_token)
            when = row["created_at"] or ""
            shared = sum(
                any(joined < when and (left is None or left > when)
                    for joined, left in spans)
                for spans in stays.values()
            ) > 1
        if shared:
            before.discard(row["id"])
    return before


def turns_hidden_from(
    conn: sqlite3.Connection, room_token: str, viewer: str, task_ids: Iterable[int],
) -> set[int]:
    """Which of `task_ids` `viewer` may see only as the room's transcript shows
    them (#1418): `turns_before_sharing`, without the viewer's own.

    The person who was alone in the room keeps all of their turns. One whose
    task row retention deleted names nobody, so it is the viewer's where they
    were in the room then, or where nobody else has ever been.
    """
    ids = {int(i) for i in task_ids}
    if not ids:
        return set()
    marks = ", ".join("?" for _ in ids)
    owners = dict(conn.execute(
        f"SELECT id, user_id FROM tasks WHERE id IN ({marks})", tuple(ids),
    ).fetchall())
    others = {i for i in ids if owners.get(i) != viewer}
    if not others:
        return set()
    hidden = turns_before_sharing(conn, room_token, others)
    deleted = hidden - owners.keys()
    if not deleted:
        return hidden
    room_token = _canonical_room_token(conn, room_token)
    if not room_was_ever_shared(conn, room_token):
        return hidden - deleted
    spans = _audience_stays(conn, room_token).get(f"u:{viewer}", [])
    marks = ", ".join("?" for _ in deleted)
    for ident, when in conn.execute(
        "SELECT task_id, MIN(created_at) FROM messages WHERE room_token = ? "
        f"AND task_id IN ({marks}) GROUP BY task_id", (room_token, *deleted),
    ).fetchall():
        if any(joined < when and (left is None or left > when) for joined, left in spans):
            hidden.discard(ident)
    return hidden


JOB_SOURCE_TYPES = ("scheduled", "briefing")

# Has a room, and nobody in it wrote its prompt: a job's or a briefing's run,
# and a subtask, whose prompt the task that made it wrote.
_UNASKED_SOURCE_TYPES = (*JOB_SOURCE_TYPES, "subtask")


def _job_turns(
    conn: sqlite3.Connection, room_token: str, task_ids: Iterable[int],
    viewer: str | None,
) -> set[int]:
    """Which of `task_ids` are jobs, briefings or subtasks, without those of
    `viewer`.

    They run at their owner's reach, and the room was asked nothing: a prompt
    it never saw, and an answer that may have gone elsewhere. Once retention
    deleted the row nothing names an owner, so it counts wherever others have
    been in the room, by the source its message kept, or with no message at all.
    """
    ids = sorted({int(i) for i in task_ids})
    room_token = _canonical_room_token(conn, room_token)
    if not ids or get_room(conn, room_token) is None:
        return set()
    marks = ", ".join("?" for _ in ids)
    rows = {
        r["id"]: r for r in conn.execute(
            f"SELECT id, source_type, user_id FROM tasks WHERE id IN ({marks})", ids,
        )
    }
    jobs = {
        i for i, r in rows.items()
        if r["source_type"] in _UNASKED_SOURCE_TYPES and (viewer is None or r["user_id"] != viewer)
    }
    deleted = [i for i in ids if i not in rows]
    if deleted and (viewer is None or room_was_ever_shared(conn, room_token)):
        marks = ", ".join("?" for _ in deleted)
        asked = {
            r[0] for r in conn.execute(
                f"SELECT task_id FROM messages WHERE room_token = ? AND task_id IN ({marks}) "
                f"AND origin_surface NOT IN ({', '.join('?' for _ in _UNASKED_SOURCE_TYPES)})",
                (room_token, *deleted, *_UNASKED_SOURCE_TYPES),
            )
        }
        jobs.update(i for i in deleted if i not in asked)
    return jobs


def turns_cut_to_transcript(
    conn: sqlite3.Connection, room_token: str, task_ids: Iterable[int],
    *, viewer: str | None = None,
) -> set[int]:
    """Which of `task_ids` may be used only as the room's transcript shows them.

    Turns from when one person alone read the room, and every job, briefing and
    subtask (`_job_turns`). With `viewer`, for a reader nobody else reads along
    with, their own are left out (`turns_hidden_from`).
    """
    ids = {int(i) for i in task_ids}
    before = (
        turns_before_sharing(conn, room_token, ids) if viewer is None
        else turns_hidden_from(conn, room_token, viewer, ids)
    )
    return before | _job_turns(conn, room_token, ids, viewer)


def unposted_jobs(
    conn: sqlite3.Connection, room_token: str, task_ids: Iterable[int],
    *, source_types: tuple[str, ...] = _UNASKED_SOURCE_TYPES,
) -> set[int]:
    """Which of `task_ids` are jobs, briefings or subtasks whose answer the
    room's transcript does not hold. One whose task row is gone is not named."""
    ids = sorted({int(i) for i in task_ids})
    if not ids:
        return set()
    return {
        r[0] for r in conn.execute(
            f"SELECT id FROM tasks WHERE id IN ({', '.join('?' for _ in ids)}) "
            f"AND source_type IN ({', '.join('?' for _ in source_types)}) "
            "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.room_token = ? "
            "  AND m.task_id = tasks.id AND m.role = 'assistant')",
            (*ids, *source_types, _canonical_room_token(conn, room_token)),
        )
    }


def _audience_stays(
    conn: sqlite3.Connection, room_token: str,
) -> dict[str, list[tuple[str, str | None]]]:
    """When each human was in the room, as `(joined, left)` per person."""
    stays: dict[str, list[tuple[str, str | None]]] = {}
    for person, joined, left in conn.execute(
        "SELECT CASE WHEN user_id IS NOT NULL THEN 'u:' || user_id "
        "  ELSE surface || ':' || surface_ref END, joined_at, left_at "
        "FROM room_participants WHERE room_token = ? AND kind != 'agent' "
        "UNION ALL SELECT 'u:' || user_id, created_at, NULL "
        "FROM room_members WHERE room_token = ?",
        (room_token, room_token),
    ).fetchall():
        stays.setdefault(person, []).append((joined, left))
    return stays


def _shown_bodies(
    conn: sqlite3.Connection, room_token: str, task_ids: Iterable[int],
) -> dict[int, tuple[str, str]]:
    """`(question, answer)` as the room's transcript shows each task's turn.

    A task whose answer is not in the transcript is left out; a question the
    transcript does not show (a job's prompt) is ''.
    """
    ids = sorted(set(task_ids))
    if not ids:
        return {}
    bodies: dict[int, dict[str, str]] = {}
    for row in conn.execute(
        "SELECT task_id, role, body FROM messages WHERE room_token = ? "
        f"AND task_id IN ({', '.join('?' for _ in ids)}) "
        "AND role IN ('user', 'assistant') ORDER BY id",
        (_canonical_room_token(conn, room_token), *ids),
    ).fetchall():
        bodies.setdefault(row["task_id"], {})[row["role"]] = row["body"]
    return {
        ident: (turn.get("user", ""), turn["assistant"])
        for ident, turn in bodies.items() if "assistant" in turn
    }


def turns_as_the_room_shows(
    conn: sqlite3.Connection, room_token: str, turns: list, *, viewer: str | None = None,
) -> list:
    """`turns` with those of `turns_cut_to_transcript` cut to the transcript.

    For a reader whose output other people see, or with `viewer` for what one
    person sees, who keeps their own. `turns` are `Task` or
    `ConversationMessage`, both keyed on the task id; a turn with no task (id 0)
    is a transcript row already.
    """
    ids = [t.id for t in turns if t.id]
    cut = turns_cut_to_transcript(conn, room_token, ids, viewer=viewer)
    if not cut:
        return turns
    bodies = _shown_bodies(conn, room_token, cut)
    kept = []
    for turn in turns:
        if turn.id in cut:
            if turn.id not in bodies:
                continue
            prompt, result = bodies[turn.id]
            turn = replace(turn, prompt=prompt, result=result, actions_taken=None)
            if isinstance(turn, Task):
                turn = replace(turn, execution_trace=None)
            else:
                turn = replace(turn, parked=())
        kept.append(turn)
    return kept


def drop_unshown_turns(
    conn: sqlite3.Connection, token: str | None, results: list, *, viewer: str,
) -> list:
    """Memory-search hits `viewer` may see of this room's own turns.

    In a room others read, the turns of `turns_cut_to_transcript` are cut,
    since others read the answer. In a room only `viewer` reads, their own are
    left whole.

    An indexed turn holds the task's prompt and result, which for one from
    before the room was shared, or a job, can be more than the transcript
    shows. Such a hit is cut to what the transcript holds: whole, the answer
    alone (a job's post, whose prompt nobody was shown), or nothing. Hits from
    elsewhere are the reader's own reach and stay.

    `results` are `memory.search` results. When this cannot be told, every
    conversation hit goes rather than a guess.
    """
    turns = [
        r for r in results
        if r.source_type == "conversation" and str(r.source_id).isdigit()
    ]
    if not turns or not token:
        return results
    try:
        room_token = _canonical_room_token(conn, token)
        here = _indexed_for_room(conn, room_token, {int(r.source_id) for r in turns})
        cut = turns_cut_to_transcript(
            conn, room_token, here,
            viewer=None if others_read_room(conn, room_token) else viewer,
        )
        shown = {
            ident: " ".join(f"User: {prompt} Bot: {result}".split())
            for ident, (prompt, result) in _shown_bodies(conn, room_token, cut).items()
        }
    except Exception:  # noqa: BLE001 - fail toward hiding
        logger.debug("Could not read the room's turns for memory search", exc_info=True)
        return [r for r in results if r.source_type != "conversation"]
    turn_ids = {id(r) for r in turns}
    kept = []
    for hit in results:
        if id(hit) in turn_ids and int(hit.source_id) in cut:
            transcript = shown.get(int(hit.source_id), "")
            text = " ".join(hit.content.split())
            if text not in transcript:
                _, marker, answer = text.partition(" Bot: ")
                if not answer or marker + answer not in transcript:
                    continue
                hit = replace(hit, content=f"Bot: {answer}")
        kept.append(hit)
    return kept


def _indexed_for_room(
    conn: sqlite3.Connection, room_token: str, task_ids: set[int],
) -> set[int]:
    """Which of `task_ids` are this room's turns: by the task's own room, or,
    once retention deleted the row, by the room's `channel:` namespace, which
    reads a turn through either column (`memory.search._reads_sql`). A turn
    missed here is not cut to the transcript."""
    refs = _room_ref_tokens(conn, room_token)
    namespaces = [f"channel:{ref}" for ref in refs]
    ref_marks = ", ".join("?" for _ in refs)
    id_marks = ", ".join("?" for _ in task_ids)
    return {
        int(r[0]) for r in conn.execute(
            f"SELECT id FROM tasks WHERE id IN ({id_marks}) "
            f"AND conversation_token IN ({ref_marks}) "
            "UNION SELECT CAST(source_id AS INTEGER) FROM memory_chunks "
            "WHERE source_type = 'conversation' "
            f"AND (user_id IN ({ref_marks}) OR room_namespace IN ({ref_marks})) "
            f"AND source_id IN ({id_marks})",
            (*task_ids, *refs, *namespaces, *namespaces, *(str(i) for i in task_ids)),
        )
    }


def list_member_rooms(
    conn: sqlite3.Connection, user_id: str, include_archived: bool = False,
    include_dismissed: bool = False,
) -> list[Room]:
    """Rooms `user_id` is a member of, **most recently active first**. This is
    the query behind the web room list (ISSUE-134) — it replaces the
    single-owner `list_rooms`, so a shared Talk room surfaces for every
    participant — and it is also the order the sidebar renders in, so the room
    someone just spoke in is at the top.

    Activity is the newest row in the room's canonical transcript, taken as the
    `created_at` of its highest `messages.id` rather than a `MAX(created_at)`:
    the ids are the same order and `idx_messages_room (room_token, id)` turns
    the lookup into one index seek per room instead of a scan over every
    message the room ever carried. A room nobody has spoken in falls back to
    its own creation time, so a brand-new room still sorts above a stale one.
    Ties break on creation time, then token, so the order is total.

    A room the user has archived (`room_dismissals` tombstone) is excluded even
    while they remain a member, which archiving leaves them. `include_dismissed`
    lifts that, for a caller that asks about membership or whether the room
    exists rather than what is in the main list: the `nextcloud talk create`
    guard against a duplicate (ISSUE-509), a credential grant's rooms, and the
    web room list itself, which sends an archived room with a flag
    (`archived_rooms_for_member`). A caller that counts, alerts or picks a room
    to show wants the default."""
    sql = (
        "SELECT r.*, COALESCE(("
        "  SELECT msg.created_at FROM messages msg "
        f"  WHERE msg.room_token = r.token AND {web_shows_row_sql('msg')} "
        "  ORDER BY msg.id DESC LIMIT 1"
        "), r.created_at) AS last_activity "
        "FROM rooms r "
        "JOIN room_members m ON m.room_token = r.token "
        "WHERE m.user_id = ? "
        f"AND {group_room_admits_sql('r', 'm.user_id')}"
    )
    if not include_dismissed:
        sql += (
            " AND NOT EXISTS ("
            "  SELECT 1 FROM room_dismissals d "
            "  WHERE d.room_token = r.token AND d.user_id = m.user_id"
            ")"
        )
    params: list = [user_id]
    if not include_archived:
        sql += " AND r.archived = 0"
    sql += " ORDER BY last_activity DESC, r.created_at DESC, r.token ASC"
    return [_row_to_room(r) for r in conn.execute(sql, params).fetchall()]


def get_room(conn: sqlite3.Connection, token: str) -> Room | None:
    row = conn.execute("SELECT * FROM rooms WHERE token = ?", (token,)).fetchone()
    return _row_to_room(row) if row else None


def list_rooms(
    conn: sqlite3.Connection, user_id: str, include_archived: bool = False,
) -> list[Room]:
    """Rooms for a user, oldest-first (creation order)."""
    sql = "SELECT * FROM rooms WHERE user_id = ?"
    params: list = [user_id]
    if not include_archived:
        sql += " AND archived = 0"
    sql += " ORDER BY created_at ASC, token ASC"
    return [_row_to_room(r) for r in conn.execute(sql, params).fetchall()]


def set_room_archived(conn: sqlite3.Connection, token: str, archived: bool) -> None:
    """Mark a room dead on its surface, or alive again, for everybody in it: the
    bot left the conversation, or a WhatsApp group lost its host. A person's own
    archive is `set_room_archived_for`."""
    cur = conn.execute(
        "UPDATE rooms SET archived = ? WHERE token = ? AND archived != ?",
        (1 if archived else 0, token, 1 if archived else 0),
    )
    if cur.rowcount:
        _invalidate_room_location_shares(conn, token, reason="room_archived")


def archive_orphaned_talk_rooms(
    conn: sqlite3.Connection, live_tokens: set[str],
) -> int:
    """Archive Talk-origin registry rooms whose Talk ref is no longer among the
    bot's live Talk conversations (`live_tokens`) — i.e. the conversation was
    deleted in Nextcloud, or the bot was removed from it. Without this a deleted
    Talk room keeps surfacing in the web room list forever, because its registry
    row is never reconciled against Nextcloud.

    Archive, not hard-delete: a re-add (or a later reconcile) shouldn't destroy
    mirrored history, and this mirrors the web-side delete of a Talk room.
    Web-origin rooms are never touched. Returns the number archived.

    The caller MUST pass a *complete* live-token set from a successful Talk
    `list_conversations` (not a partial/failed fetch) — an empty set here means
    the bot is genuinely in zero Talk rooms and archives all of them."""
    rows = conn.execute(
        "SELECT r.token, COALESCE(b.surface_ref, r.token) AS talk_ref "
        "FROM rooms r LEFT JOIN room_bindings b "
        "ON b.room_token = r.token AND b.surface = 'talk' "
        "WHERE r.origin = 'talk' AND r.archived = 0"
    ).fetchall()
    archived = 0
    for row in rows:
        if row["talk_ref"] not in live_tokens:
            set_room_archived(conn, row["token"], True)
            archived += 1
    return archived


def rename_room(conn: sqlite3.Connection, token: str, name: str) -> None:
    """Rename a room. Writes `rooms.name` only — see `room_display_name` for
    why the per-user handle is not kept in step."""
    conn.execute("UPDATE rooms SET name = ? WHERE token = ?", (name, token))


def observe_external_room_name(
    conn: sqlite3.Connection, token: str, surface: str, name: str | None,
) -> bool:
    """Take a surface's name for a room into `rooms.name`, only when it moved there.

    The Talk ingest, the Talk poller's title backfill and the WhatsApp roster
    each see the room's name on its own surface, and each used to rename
    whenever that name differed from `rooms.name`. So a web rename lasted until
    the next frame carrying the unchanged external name (ISSUE-637). The
    comparison is against the name last seen on that surface instead, kept on
    the binding, so a rename on either side stands until the other side
    renames again. Returns whether `rooms.name` was written.

    With no last-seen name there is nothing to say whether the external name
    moved, so it is recorded and taken only by a room with no name of its own.
    That is a WhatsApp binding from before the column (the migration seeds Talk
    ones), and a room with no binding on the surface, which has nowhere to keep
    the name at all.
    """
    if not name:
        return False
    room = conn.execute("SELECT name FROM rooms WHERE token = ?", (token,)).fetchone()
    if room is None:
        return False
    binding = conn.execute(
        "SELECT external_name FROM room_bindings WHERE room_token = ? AND surface = ?",
        (token, surface),
    ).fetchone()
    if binding is None:
        if room["name"]:
            return False
        rename_room(conn, token, name)
        return True
    last_seen = binding["external_name"]
    if last_seen != name:
        record_external_room_name(conn, token, surface, name)
    if last_seen is None and room["name"]:
        return False
    if name == last_seen or name == room["name"]:
        return False
    rename_room(conn, token, name)
    return True


def record_external_room_name(
    conn: sqlite3.Connection, token: str, surface: str, name: str,
) -> None:
    """Note a room's name on one surface as seen, without renaming the room.

    For a name we put there ourselves: the web rename's push to Talk, which
    the next poll would otherwise read as a rename made in Talk.
    """
    conn.execute(
        "UPDATE room_bindings SET external_name = ? "
        "WHERE room_token = ? AND surface = ?",
        (name, token, surface),
    )


def room_display_name(room: Room | None, handle: WebChatRoom | None) -> str:
    """The name to show for a room: the registry's, falling back to the handle's.

    A room carries two names and only one of them is kept current. `rooms.name`
    is canonical — the room PATCH writes it through `rename_room`, and the Talk
    poller's title backfill, `transport.ingest` and the WhatsApp roster write it
    through `observe_external_room_name` when their surface renames the room.
    `web_chat_rooms.name` is a mint-time snapshot:
    `ensure_web_chat_handle` is INSERT OR IGNORE, so a handle minted before its
    room's name was known keeps the `"Talk room"` placeholder its caller passed,
    for good. Every reader must therefore prefer the registry.

    This is that rule, in one place. Seven readers needed it and four had it,
    each spelled out by hand; the three without it are ISSUE-474. The visible
    one was the settings room picker, listing a column of identical `Talk room`
    entries while the sidebar, two hundred lines away in the same file, named
    the same rooms correctly. `_CROSS_ROOM_COLUMNS` applies the same rule in
    SQL, since a join is cheaper there than a lookup per row.

    Both arguments are optional because the callers differ in what they hold —
    a promoted room's registry row may not be there yet, and a Talk token
    resolved from a command has no handle of its own. With neither name the
    token is all a caller has left, so this returns `""` and they supply it.
    """
    return (room.name if room else None) or (handle.name if handle else "") or ""


def set_room_model_effort(
    conn: sqlite3.Connection,
    token: str,
    model: str | None,
    effort: str | None,
    *,
    namespace: str | None = None,
) -> None:
    """Set the room's standing model + effort as a pair (both canonical values,
    or None to clear). This is the `!room model <alias>` / room-settings write —
    an alias resolves to a (model, effort) pair, so both columns move together.

    ``namespace`` is the model namespace ``model`` was resolved in, and it moves
    with the model rather than being a third knob (ISSUE-420): a caller clearing
    the pin passes nothing and the column clears too, because a namespace left
    behind by a model that is gone would be read as describing whatever is
    written next. It defaults to ``None`` rather than being required so that the
    clearing callers read as clears; a *setting* caller that omits it stores
    "not recorded", which is the pre-column behaviour and not a new state.

    **Keyword-only, and that is a guard rather than a style choice.** The
    four-positional call was the whole API until this parameter existed, and it
    now means "set a model and erase its recorded namespace" — the shape every
    existing test call site still has, so a future producer written from one as
    a template would inherit it with nothing going red. Requiring the keyword
    makes the omission visible at the call site instead.
    """
    conn.execute(
        "UPDATE rooms SET model = ?, effort = ?, model_namespace = ? "
        "WHERE token = ?",
        (model, effort, namespace, token),
    )


def set_room_effort(conn: sqlite3.Connection, token: str, effort: str | None) -> None:
    """Set only the room's effort level (None clears it), leaving the model
    default untouched — the `!room effort <level>` convenience knob."""
    conn.execute(
        "UPDATE rooms SET effort = ? WHERE token = ?", (effort, token)
    )


def set_room_model(
    conn: sqlite3.Connection,
    token: str,
    model: str | None,
    *,
    namespace: str | None = None,
) -> None:
    """Set only the room's model default (None clears it), leaving the effort
    level untouched — so `!room model <alias>` and `!room effort <level>` are
    orthogonal knobs. (An effort-bearing alias like `opus-high` still sets both
    via set_room_model_effort — that's the caller's explicit both-pick.)

    ``namespace`` moves with the model, as in `set_room_model_effort`. Effort is
    the knob that stays put here; the namespace is a property of the model and
    would be stale the moment the model changed without it.
    """
    conn.execute(
        "UPDATE rooms SET model = ?, model_namespace = ? WHERE token = ?",
        (model, namespace, token),
    )


def set_room_brain(conn: sqlite3.Connection, token: str, brain: str | None) -> None:
    """Set the room's standing brain default (a kind), or None to clear it.

    Its own knob: unlike the alias resolution behind `set_room_model_effort`,
    nothing about a brain kind implies a model or an effort. Clearing a model
    pin that the new brain's namespace cannot resolve is a decision the command
    and HTTP layers make, above this, because only they know what the outgoing
    brain was.

    The value is stored as given and validated at *dispatch* rather than here,
    so that an operator shortening `[brain] room_selectable` takes effect at the
    next turn without a sweep, and a later restoration brings the room's setting
    back rather than finding it erased.
    """
    conn.execute(
        "UPDATE rooms SET brain = ? WHERE token = ?", (brain, token)
    )


def set_room_provider(conn: sqlite3.Connection, token: str, provider: str | None) -> None:
    """Set the provider a native room's model is an id of, or None for the
    brain's default. Stored as given and judged at dispatch, like
    `set_room_brain`, so a provider dropped from `[brain.native] providers`
    falls back without a sweep and comes back when it is listed again."""
    conn.execute(
        "UPDATE rooms SET provider = ? WHERE token = ?", (provider or None, token)
    )


def set_room_group(conn: sqlite3.Connection, token: str, group_id: str | None) -> None:
    """Link the room to a group, or None to unlink it (multiplayer Stage 27).

    Stored as given: who may write it is `room_policy.group_link_refusal`'s
    question, and whether it loads anything is asked per turn by
    `room_scopes.task_group_ids`, so a link outlives a membership change
    without being trusted across it. A new link ends the room's handover and
    an open offer, so linking it back does not bring either back. Raises
    ``ValueError`` for a change to a group-owned room's link, since there the
    link is the membership.
    """
    room = get_room(conn, token)
    if is_group_owned_room(room) and room.group_id != group_id:
        raise ValueError(f"room {token!r} is group-owned; its group link is fixed")
    conn.execute(
        "UPDATE rooms SET group_id = ?, run_by_group = NULL, run_offered_by = NULL "
        "WHERE token = ? AND group_id IS NOT ?", (group_id, token, group_id),
    )


def set_room_run_by(
    conn: sqlite3.Connection, token: str, group_id: str | None, *,
    offered_by: str | None = None,
) -> None:
    """Record who runs a linked room: its group, or with None its host, who may
    have an offer to the group open (``offered_by``).

    Stored as given: who may is `groups.rooms`' question (`offer_room`,
    `accept_room`, `release_room`). Raises ``ValueError`` for a group the room
    is not linked to, and for a group-owned room, which `membership_source`
    answers for. Every step starts afresh with whom the room was told about.
    """
    room = get_room(conn, token)
    if room is None or is_group_owned_room(room):
        raise ValueError(f"room {token!r} cannot be handed over")
    if group_id is not None and group_id != room.group_id:
        raise ValueError(f"room {token!r} is not linked to group {group_id!r}")
    conn.execute(
        "UPDATE rooms SET run_by_group = ?, run_offered_by = ? WHERE token = ?",
        (group_id, None if group_id else offered_by, token),
    )
    clear_audience_told(conn, token)


ROOM_MEMBERSHIP_SOURCES = ("room", "group")


def is_group_owned_room(room: Room | None) -> bool:
    """Whether the room's membership follows its linked group.

    Any stored value but ``room`` counts, so a row written around
    `set_room_membership_source` fails toward the stricter relationship.
    """
    return room is not None and room.membership_source != "room"


def is_group_run_room(room: Room | None) -> bool:
    """Whether the room's group governs it: group-owned, or handed over.

    `is_group_owned_room` asks whose members the room has and this asks whose
    room it is. A room that was handed over keeps the members its app lists.
    `tests/test_group_run_rooms.py` holds every caller to one of the two.
    """
    return is_group_owned_room(room) or (
        room is not None and bool(room.group_id) and room.run_by_group == room.group_id
    )


def _live_group_member_sql(group: str, user: str) -> str:
    """`is_group_member`'s rule as an SQL ``EXISTS``, over the given SQL
    expressions for the group id and the user id. The one spelling of it, so
    the access predicate below and the Python gate cannot disagree.

    The inner aliases carry a prefix no caller uses: an outer ``gm`` passed in
    as ``gm.user_id`` would otherwise bind to the inner row and compare it
    with itself."""
    return (
        "EXISTS (SELECT 1 FROM group_members live_gm JOIN groups live_g "
        "ON live_g.group_id = live_gm.group_id "
        f"WHERE live_gm.group_id = {group} AND live_gm.user_id = {user} "
        "AND live_gm.ended_at IS NULL AND live_g.archived_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM web_auth_identities live_i "
        "WHERE live_i.user_id = live_gm.user_id AND live_i.disabled = 1))"
    )


def group_room_admits_sql(room: str, user: str) -> str:
    """SQL true when the group relationship lets ``user`` into the ``room`` row.

    ``room`` is a `rooms` alias, ``user`` an SQL expression. A room with its
    own roster always passes, so the roster decides; a group-owned one (any
    value but ``room``, as `is_group_owned_room` reads it) passes only for a
    current member of its live linked group. Every reader that turns room
    membership into access appends this: `is_room_member`, `list_member_rooms`,
    the cross-room views and the room stream, and the unread counts.
    """
    return (
        f"({room}.membership_source = 'room' OR "
        f"{_live_group_member_sql(f'{room}.group_id', user)})"
    )


def group_room_admits(
    conn: sqlite3.Connection, room_token: str | None, user_id: str,
) -> bool:
    """Whether the group relationship lets ``user_id`` into ``room_token``.

    The one Python predicate for group-room admission: `group_room_admits_sql`
    evaluated for one room, so the access queries and every Python gate read
    the same rule. A group-owned room admits a current member of its live
    linked group and nobody else; a broken group-owned row admits nobody.

    True for a room the group does not own, for an unknown token and for no
    token at all: the group refuses only in rooms it owns, and the roster
    (`is_room_member`) or the caller's own checks decide the rest. A caller
    asking whether to refuse something already addressed to a room (a chat
    handle, a task, a delivery) takes ``not group_room_admits(...)``.
    """
    if not room_token:
        return True
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        f"SELECT {group_room_admits_sql('r', '?')} FROM rooms r WHERE r.token = ?",
        (user_id, room_token),
    ).fetchone()
    return row is None or bool(row[0])


def set_room_membership_source(
    conn: sqlite3.Connection, token: str, source: str,
) -> None:
    """Set who belongs to the room: its own roster (``room``) or its linked
    group's current members (``group``).

    One way only: ``group`` needs a live linked group, and a group-owned room
    never becomes ordinary again. Raises ``ValueError`` otherwise. Writes the
    column alone; reconciling the roster is the caller's.
    """
    if source not in ROOM_MEMBERSHIP_SOURCES:
        raise ValueError(f"invalid membership source: {source!r}")
    room = get_room(conn, token)
    if room is None:
        raise ValueError(f"no such room: {token!r}")
    if is_group_owned_room(room):
        if source != "group":
            raise ValueError(f"room {token!r} is group-owned and stays so")
        return
    if source == "room":
        return
    if not room.group_id or get_group(conn, room.group_id) is None:
        raise ValueError(f"room {token!r} is not linked to a live group")
    conn.execute(
        "UPDATE rooms SET membership_source = 'group' WHERE token = ?",
        (room.token,),
    )


def _refuses_external_binding(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> bool:
    """Whether binding ``surface`` would give a group-owned room an audience
    outside its group. Talk, WhatsApp, email and SMS keep rosters of their own
    that nothing synchronizes with the group, so only ``web`` binds."""
    if surface == "web":
        return False
    room = get_room(conn, _canonical_room_token(conn, room_token, cross_surface=False))
    if not is_group_owned_room(room):
        return False
    logger.warning("room_binding.refused room=%s surface=%s: group-owned room",
                   room.token, surface)
    return True


def add_room_binding(
    conn: sqlite3.Connection, room_token: str, surface: str, surface_ref: str,
) -> bool:
    """Idempotently bind a room to a surface. Returns whether the room now
    holds exactly this binding.

    True when the row landed or was already there. False when the insert was
    ignored for any other reason: the ref belongs to another room (the UNIQUE
    `(surface, surface_ref)` index) or this room is bound to a different ref on
    that surface (the PK). Neither raises, because the Talk poller binds inside
    a whole-batch transaction and one exception would roll back the batch; a
    caller that minted the room checks the result instead (ISSUE-581).

    A group-owned room takes no surface but its own web binding
    (`_refuses_external_binding`), and False comes back for any other.
    """
    if _refuses_external_binding(conn, room_token, surface):
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO room_bindings (room_token, surface, surface_ref) "
        "VALUES (?, ?, ?)",
        (room_token, surface, surface_ref),
    )
    if cur.rowcount > 0:
        _invalidate_room_location_shares(conn, room_token, reason="binding_changed")
        return True
    row = conn.execute(
        "SELECT room_token FROM room_bindings WHERE surface = ? AND surface_ref = ?",
        (surface, surface_ref),
    ).fetchone()
    if row is not None and row["room_token"] == room_token:
        return True
    # Quiet when the room is bound to another ref on this surface: a room the
    # token migration rewrote keeps its legacy web ref, and the room list and
    # every web send self-bind it. The ref is surface-native (a group JID, a
    # Message-ID) and stays out of the log.
    if row is not None:
        logger.warning(
            "room_binding.refused room=%s surface=%s: ref held by another room %s",
            room_token, surface, row["room_token"],
        )
    return False


def replace_room_binding(
    conn: sqlite3.Connection,
    room_token: str,
    surface: str,
    surface_ref: str,
    *,
    expected_ref: str | None,
) -> bool:
    """Point a room's binding at a different ref. Compare-and-set; returns
    whether the write landed.

    `add_room_binding` is `INSERT OR IGNORE` and stays that way (it reports a
    refused bind but never overwrites one): it is called on
    every inbound poll by three writers, and an `ON CONFLICT DO UPDATE` there
    would let a stale or misrouted inbound rewrite a good binding. Replacement
    is a separate verb with one caller — the promote path, which has established
    that the bound conversation is gone (ISSUE-401).

    `expected_ref` is what the caller saw when it looked: `None` for no binding
    at all, otherwise the ref it read. A binding that changed in between is left
    alone and False comes back. That matters because the caller's check and its
    write are separated by an OCS round trip that creates a conversation, so two
    concurrent promotes can interleave — and the loser overwriting the winner
    would point the room at a conversation the winner is not using, on top of
    the orphan it already made.
    """
    if _refuses_external_binding(conn, room_token, surface):
        return False
    if expected_ref is None:
        cur = conn.execute(
            "INSERT OR IGNORE INTO room_bindings (room_token, surface, surface_ref) "
            "VALUES (?, ?, ?)",
            (room_token, surface, surface_ref),
        )
    else:
        cur = conn.execute(
            "UPDATE room_bindings SET surface_ref = ? "
            "WHERE room_token = ? AND surface = ? AND surface_ref = ?",
            (surface_ref, room_token, surface, expected_ref),
        )
    if cur.rowcount > 0 and expected_ref != surface_ref:
        _invalidate_room_location_shares(conn, room_token, reason="binding_changed")
    return cur.rowcount > 0


def get_room_binding(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> RoomBinding | None:
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    row = conn.execute(
        "SELECT * FROM room_bindings WHERE room_token = ? AND surface = ?",
        (room_token, surface),
    ).fetchone()
    return _row_to_room_binding(row) if row else None


def list_room_bindings(
    conn: sqlite3.Connection, room_token: str,
) -> list[RoomBinding]:
    room_token = _canonical_room_token(conn, room_token, cross_surface=False)
    rows = conn.execute(
        "SELECT * FROM room_bindings WHERE room_token = ? ORDER BY surface",
        (room_token,),
    ).fetchall()
    return [_row_to_room_binding(r) for r in rows]


def talk_refs_for_member(
    conn: sqlite3.Connection, user_id: str,
) -> dict[str, str]:
    """Canonical room token -> its Talk conversation ref, for one user's rooms.

    One query rather than a binding lookup per room: the web room listing needs
    this for every entry it renders and is polled. Scoped by membership rather
    than by a token list, so it takes one host parameter however many rooms the
    user is in — an `IN (...)` built from `list_member_rooms` is unbounded, and
    that query has no `LIMIT`. A room with no Talk binding is absent from the
    result rather than present with None, so the caller decides what "not on
    Talk" renders as; a room the caller has already filtered out is harmless.
    """
    rows = conn.execute(
        "SELECT b.room_token, b.surface_ref FROM room_bindings b "
        "JOIN room_members m ON m.room_token = b.room_token "
        "WHERE b.surface = 'talk' AND m.user_id = ?",
        (user_id,),
    ).fetchall()
    return {row["room_token"]: row["surface_ref"] for row in rows}


#: Surfaces whose binding makes a room the transcript of a phone thread
#: (room-surface-model Phase 6). Any such room is read-only in web; whether a
#: binding is private or a WhatsApp group is `transport.routing.phone_room`'s test.
PHONE_ROOM_SURFACES = ("sms", "whatsapp")


def phone_bindings_for_member(
    conn: sqlite3.Connection, user_id: str,
) -> dict[str, RoomBinding]:
    """Canonical room token -> its SMS or WhatsApp binding, for one user's rooms.

    `talk_refs_for_member`'s shape and reason: one query for the polled room
    listing rather than a lookup per room. A WhatsApp group room is in it too,
    since its binding is a phone surface's; the listing badges both and asks
    the private-thread question only of these. So is an email binding shaped
    like a private email room's ref (`transport.email.private_room`), which
    the listing then checks exactly; a thread room's ref is a Message-ID.
    """
    rows = conn.execute(
        "SELECT b.* FROM room_bindings b "
        "JOIN room_members m ON m.room_token = b.room_token "
        "WHERE (b.surface IN (?, ?) OR (b.surface = 'email' "
        "AND b.surface_ref LIKE 'email-%')) AND m.user_id = ? ORDER BY b.surface",
        (*PHONE_ROOM_SURFACES, user_id),
    ).fetchall()
    out: dict[str, RoomBinding] = {}
    for row in rows:
        out.setdefault(row["room_token"], _row_to_room_binding(row))
    return out


def email_thread_tokens_for_member(
    conn: sqlite3.Connection, user_id: str,
) -> set[str]:
    """Canonical tokens of the email thread rooms among one user's rooms.

    The listing's batch form of `rooms.scopes.is_email_thread_room`, with the
    same rule: an email binding whose ref is not the room creator's private
    email room. One query, for the reason `talk_refs_for_member` gives;
    `tests/test_email_thread_listed.py` holds the two forms equal.
    """
    from istota.transport.email.private_room import is_private_email_ref

    rows = conn.execute(
        "SELECT b.room_token, b.surface_ref, r.user_id AS owner FROM room_bindings b "
        "JOIN room_members m ON m.room_token = b.room_token "
        "JOIN rooms r ON r.token = b.room_token "
        "WHERE b.surface = 'email' AND m.user_id = ?",
        (user_id,),
    ).fetchall()
    return {
        row["room_token"] for row in rows
        if not is_private_email_ref(row["surface_ref"], row["owner"])
    }


def hidden_room_tokens_for_member(
    conn: sqlite3.Connection, user_id: str,
) -> set[str]:
    """The email thread rooms one user keeps out of their main room list.

    An email thread room is hidden unless the user's own handle says
    `listed`. A room with no handle yet is hidden too, since a handle is only
    minted by the listing and a fresh row reads `listed = 0` anyway. The web
    client applies the same rule to the listing it is given; the aggregate
    panes read this.
    """
    threads = email_thread_tokens_for_member(conn, user_id)
    if not threads:
        return set()
    listed = {
        h.token for h in list_web_chat_rooms(conn, user_id, include_archived=True)
        if h.listed
    }
    return threads - listed


def room_is_incognito(conn: sqlite3.Connection, room_token: str) -> bool:
    """Whether this is an incognito room (ISSUE-892): one member, web only,
    loading nothing of the user's memory and adding nothing to it. A task's own
    flag (`Task.incognito`) is the answer for a task; this one is for a room."""
    row = conn.execute(
        "SELECT incognito FROM rooms WHERE token = ?", (room_token,),
    ).fetchone()
    return bool(row and row[0])


def incognito_room_tokens(conn: sqlite3.Connection, user_id: str) -> set[str]:
    """One user's incognito rooms, for the search that leaves them out."""
    return {row[0] for row in conn.execute(
        "SELECT r.token FROM rooms r "
        "JOIN room_members m ON m.room_token = r.token "
        "WHERE m.user_id = ? AND r.incognito = 1", (user_id,),
    )}


def room_has_phone_binding(conn: sqlite3.Connection, room_token: str) -> bool:
    """Whether the room is bound to SMS or WhatsApp at all, or is a user's
    private email room: each is a read-only transcript in web."""
    from istota.transport.email.private_room import is_private_email_ref

    if conn.execute(
        "SELECT 1 FROM room_bindings WHERE room_token = ? AND surface IN (?, ?) "
        "LIMIT 1",
        (room_token, *PHONE_ROOM_SURFACES),
    ).fetchone() is not None:
        return True
    binding = get_room_binding(conn, room_token, "email")
    room = get_room(conn, room_token) if binding is not None else None
    return room is not None and is_private_email_ref(binding.surface_ref, room.user_id)


def is_private_room_of(
    conn: sqlite3.Connection, token: str | None, user_id: str, *, allow_phone: bool = False,
) -> bool:
    """Whether ``token`` is a live room whose only member is ``user_id``.

    The one test for "a room only this user reads", shared by the relay's
    default-room destination and the private-reply resolver. Not archived,
    members exactly ``[user_id]``, and no SMS or WhatsApp binding unless
    ``allow_phone``: a phone room is a read-only transcript in web, so only a
    caller that sends on the phone surface itself may choose one. Never a room
    its group runs, whatever its headcount: every future member reads it.
    """
    room = get_room(conn, token) if token else None
    # An incognito room takes nothing from outside itself, and what lands there
    # would go when it is deleted.
    if room is None or room.archived or room.incognito or is_group_run_room(room):
        return False
    if list_room_members(conn, room.token) != [user_id]:
        return False
    return allow_phone or not room_has_phone_binding(conn, room.token)

def resolve_room_token(
    conn: sqlite3.Connection, surface: str, surface_ref: str,
) -> str | None:
    """Find the canonical room token for a surface's native reference, or None
    if no binding exists. New member rooms mint an identity before binding
    this reference; private guest threads keep their own identifiers."""
    row = conn.execute(
        "SELECT room_token FROM room_bindings WHERE surface = ? AND surface_ref = ?",
        (surface, surface_ref),
    ).fetchone()
    return row["room_token"] if row else None


def find_room_token_by_ref(
    conn: sqlite3.Connection, surface_ref: str,
) -> str | None:
    """The canonical room token for a surface ref, whichever surface owns it.

    `resolve_room_token` needs to be told which surface's namespace a ref
    belongs to, which a caller holding a token from *another* surface cannot
    say. The live case is an email continuation: its `conversation_token` is
    whatever the originating send recorded — on a promoted room that is the Talk
    ref — while the task's own surface is `email`, which has no bindings at all,
    so the surface-scoped lookup always misses and the room reads as
    unregistered.

    Prefer `resolve_room_token` when the surface is known; refs are only unique
    *within* a surface, so this orders deterministically rather than pretending
    the answer cannot be ambiguous.
    """
    row = conn.execute(
        "SELECT room_token FROM room_bindings WHERE surface_ref = ? "
        "ORDER BY room_token LIMIT 1",
        (surface_ref,),
    ).fetchone()
    return row["room_token"] if row else None


def add_message(
    conn: sqlite3.Connection,
    room_token: str,
    *,
    role: str,
    body: str,
    origin_surface: str,
    title: str | None = None,
    task_id: int | None = None,
    external_ids: dict | None = None,
    attachments: list[str] | None = None,
    attachment_paths: list[str | None] | None = None,
    client_msg_id: str | None = None,
    reply_to_message_id: int | None = None,
    author_user_id: str | None = None,
    author_label: str | None = None,
    delivery_reference: str | None = None,
    author_participant_id: int | None = None,
    about_room_token: str | None = None,
    location_shares: list[dict] | None = None,
    steered_task_id: int | None = None,
) -> int:
    """Append a message to a room's canonical transcript. Returns the new id.

    `reply_to_message_id` is a canonical id in this same table — the message
    being replied to. Never a Talk id (see `tasks.reply_to_talk_id`).

    `author_user_id` names an istota user; `author_label` is an external sender
    and **must already be sanitized** — pass it through `external_email_sender`,
    never a raw `From:` header. Set at most one; both NULL means "the room
    owner", which is what every pre-migration row falls back to. Readers resolve
    in that order.

    `steered_task_id` is the running task a `!steer` note was sent to.
    """
    if delivery_reference:
        existing = conn.execute("SELECT id FROM messages WHERE delivery_reference=?",
                                (delivery_reference,)).fetchone()
        if existing:
            return int(existing["id"])
    row = conn.execute(
        "INSERT INTO messages "
        "(id, room_token, role, body, title, task_id, origin_surface, external_ids, "
        " attachments, attachment_paths, client_msg_id, reply_to_message_id, "
        " author_user_id, author_label, delivery_reference, author_participant_id, "
        " about_room_token, location_shares, steered_task_id) "
        f"VALUES ({_NEXT_MESSAGE_ID}, "
        "?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id",
        (
            room_token,
            role,
            body,
            title,
            task_id,
            origin_surface,
            json.dumps(external_ids) if external_ids else None,
            json.dumps(attachments) if attachments else None,
            json.dumps(attachment_paths) if attachment_paths else None,
            # An empty string is a perfectly valid unique key, so it would
            # collapse a room's entire history onto whichever send stored it
            # first. Same rule as `location_pings.client_id`.
            client_msg_id or None,
            reply_to_message_id,
            author_user_id or None,
            author_label or None,
            delivery_reference or None,
            author_participant_id,
            about_room_token or None,
            json.dumps(location_shares) if location_shares else None,
            steered_task_id,
        ),
    ).fetchone()
    return int(row["id"])


def find_send_by_client_msg_id(
    conn: sqlite3.Connection, room_token: str | None, client_msg_id: str,
    *, sender: str | None = None,
) -> tuple[int, int | None, str | None, str] | None:
    """``(message_id, task_id, sender, room_token)`` for a stored send under
    this key in this room, or None.

    With ``room_token`` None the lookup is ``sender``'s own sends in any room,
    oldest first: a client whose destination room is the server's choice
    (the voice route) retries into whatever room is current, so its replay
    has to find the key wherever the first attempt landed. ``sender`` is
    required then, since across rooms a key is only meaningful per author.

    ``task_id`` is None for a turn the room recorded without answering, and for
    one whose task retention has since deleted; the sender then comes off the
    row's own ``author_user_id``. Both are still stored turns under this key,
    and the room-scoped unique index would refuse a second one.

    What makes a retry of an accepted-but-unreported send idempotent: the
    client cannot tell a request that never arrived from one whose answer was
    lost, so it re-sends, and this is how the second POST resolves to the first
    turn rather than a duplicate of it.

    The sender comes back with it rather than being filtered on, because a room
    is shared and the key is arbitrary client-supplied text. Filtering would
    make a co-member's reused key miss the lookup and then collide on the
    room-scoped unique index; returning it lets the caller tell "my own retry"
    from "somebody else's key" and degrade rather than fail. The index stays
    room-scoped — it is the storage invariant, not the resolution rule.
    """
    if not client_msg_id:
        return None
    select = (
        "SELECT m.id, m.room_token, t.id AS task_id, "
        "COALESCE(t.user_id, m.author_user_id) AS sender FROM messages m "
        "LEFT JOIN tasks t ON t.id = m.task_id "
    )
    if room_token is not None:
        row = conn.execute(
            select + "WHERE m.room_token = ? AND m.client_msg_id = ? LIMIT 1",
            (room_token, client_msg_id),
        ).fetchone()
    elif sender:
        row = conn.execute(
            select + "WHERE m.client_msg_id = ? "
            "AND COALESCE(t.user_id, m.author_user_id) = ? ORDER BY m.id LIMIT 1",
            (client_msg_id, sender),
        ).fetchone()
    else:
        raise ValueError("a lookup across rooms needs a sender")
    if row is None:
        return None
    task_id = int(row["task_id"]) if row["task_id"] is not None else None
    return int(row["id"]), task_id, row["sender"], row["room_token"]


def find_confirmation_exchange(
    conn: sqlite3.Connection, room_token: str, client_msg_id: str | None,
) -> tuple[int, int, str] | None:
    """``(user_msg_id, system_msg_id, ack)`` of an answer already recorded under
    this key in this room, or None.

    The sibling of :func:`find_send_by_client_msg_id` for the one exchange that
    is *not* a task. `confirmations.record_exchange` writes a `task_id IS NULL`
    pair, and the answer path needs the ack beside it, which the send lookup
    does not return. Without it a retried "yes" re-resolves from scratch: with
    a second gate parked in the meantime it approves a question the user never
    answered. That was found in review and is an authorization defect.

    The ack is the `system` row written immediately after the answer in the
    same transaction, so it is the next system row in the room by id.
    """
    if not client_msg_id:
        return None
    answer = conn.execute(
        "SELECT id FROM messages "
        "WHERE room_token = ? AND client_msg_id = ? AND role = 'user' "
        "AND task_id IS NULL LIMIT 1",
        (room_token, client_msg_id),
    ).fetchone()
    if answer is None:
        return None
    ack = conn.execute(
        "SELECT id, body FROM messages "
        "WHERE room_token = ? AND role = 'system' AND id > ? "
        "ORDER BY id ASC LIMIT 1",
        (room_token, answer["id"]),
    ).fetchone()
    if ack is None:
        return None
    return (int(answer["id"]), int(ack["id"]), ack["body"])


def get_messages(
    conn: sqlite3.Connection, room_token: str, limit: int | None = None,
    *, roles: tuple[str, ...] | None = None,
) -> list[Message]:
    """A room's messages, oldest-first (by id). With `limit`, returns the most
    recent `limit` messages, still oldest-first. With `roles`, only rows of
    those roles are returned and counted against `limit`."""
    where = "room_token = ?"
    params: list = [room_token]
    if roles is not None:
        if not roles:
            return []
        where += f" AND role IN ({','.join('?' * len(roles))})"
        params.extend(roles)
    if limit is None:
        rows = conn.execute(
            f"SELECT * FROM messages WHERE {where} ORDER BY id ASC",
            params,
        ).fetchall()
        return [_row_to_message(r) for r in rows]
    rows = conn.execute(
        f"SELECT * FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
        (*params, limit),
    ).fetchall()
    return [_row_to_message(r) for r in reversed(rows)]


def store_turn_message(
    conn: sqlite3.Connection,
    room_token: str,
    *,
    role: str,
    body: str,
    task_id: int,
    origin_surface: str,
    about_room_token: str | None = None,
    reply_to_message_id: int | None = None,
    location_shares: list[dict] | None = None,
) -> int | None:
    """Idempotently store a turn's user/assistant message. Returns the new id,
    or None if a row for (room_token, role, task_id) already exists — so a retry
    that re-completes a task, or a duplicate inbound poll, won't duplicate it.

    ``reply_to_message_id`` is the canonical row the message quotes (ISSUE-641
    quotes an answer's trigger once the room has moved on)."""
    existing = conn.execute(
        "SELECT id FROM messages WHERE room_token = ? AND task_id = ? "
        "AND role = ? LIMIT 1",
        (room_token, task_id, role),
    ).fetchone()
    if existing:
        return None
    return add_message(
        conn, room_token, role=role, body=body,
        origin_surface=origin_surface, task_id=task_id,
        about_room_token=about_room_token,
        reply_to_message_id=reply_to_message_id,
        location_shares=location_shares,
    )


def mailed_body_differs(row_body: str | None, mailed: str | None) -> bool:
    """Whether a mail's text says something the row that shows it does not.

    Exact, apart from a trailing `--` footer block, so the disclosure footer a
    send appends (ISSUE-605) does not make every post carry its body twice.
    """
    row = (row_body or "").strip()
    sent = (mailed or "").strip()
    if sent == row:
        return False
    head, sep, _footer = sent.rpartition("\n\n--\n")
    return not (sep and head.strip() == row)


def set_outgoing_mail(conn: sqlite3.Connection, message_id: int, mail: dict) -> None:
    """Record the mail a row sent into an email thread room (ISSUE-612).

    Replaces the whole record, since each writer knows the mail's full state.
    """
    conn.execute("UPDATE messages SET outgoing_mail = ? WHERE id = ?",
                 (json.dumps(mail), message_id))


def set_received_mail(conn: sqlite3.Connection, message_id: int, meta: dict) -> None:
    """Record the metadata of the mail a room row received (hidden email
    threads, stage 3). Written once, at intake or at a held mail's approval."""
    conn.execute("UPDATE messages SET received_mail = ? WHERE id = ?",
                 (json.dumps(meta), message_id))


def set_email_note(conn: sqlite3.Connection, message_id: int, parts: dict) -> None:
    """Record an email note's parts beside its body (ISSUE-644): the
    code-built ``header`` and ``outcome`` and the model's ``remark``, so the
    web can render the remark as the bot's words and the rest as cards.

    Written once: a repeated delivery returns the existing row with its first
    body, so the parts stay the first delivery's too."""
    conn.execute("UPDATE messages SET email_note = ? WHERE id = ? AND email_note IS NULL",
                 (json.dumps(parts), message_id))


def settle_draft_mail(
    conn: sqlite3.Connection, room_token: str | None, draft_id: int, *,
    state: str, body: str | None = None, markdown: bool | None = None,
) -> None:
    """Move the card of a held draft to ``state`` once the draft is decided.

    ``body`` is what was finally mailed, recorded when it differs from the row
    (an edited draft), and ``markdown`` whether that is converted from an HTML
    part, which an edit can change (#831). A draft held outside an email thread room has no card,
    and this does nothing. Filtered on the room so the read uses its index; the
    thread send files the draft under the room it stamps.
    """
    if not room_token:
        return
    rows = conn.execute(
        "SELECT id, body, outgoing_mail FROM messages WHERE room_token = ? "
        "AND outgoing_mail IS NOT NULL AND json_extract(outgoing_mail, '$.draft_id') = ?",
        (room_token, draft_id),
    ).fetchall()
    for row in rows:
        mail = json.loads(row["outgoing_mail"])
        mail["state"] = state
        if body is not None and mailed_body_differs(row["body"], body):
            mail["body"] = body
        if markdown is not None:
            mail.pop("markdown", None)
            if markdown:
                mail["markdown"] = True
        set_outgoing_mail(conn, row["id"], mail)
    if rows and state == "sent":
        note_person_step(conn, room_token)


def get_message_room_for_task(conn: sqlite3.Connection, task_id: int) -> str | None:
    """The canonical room token for a task's stored turn, or None if absent.

    A thin read over the durable `messages` store so a conversation search hit
    keeps its room scope after the `tasks` row ages out of retention (the tasks
    table is a display concern; `messages` holds the durable room↔turn mapping).
    Returns the room of the first message carrying this task_id."""
    row = conn.execute(
        "SELECT room_token FROM messages WHERE task_id = ? LIMIT 1",
        (task_id,),
    ).fetchone()
    return row["room_token"] if row else None


def get_turn_message_id(
    conn: sqlite3.Connection,
    room_token: str,
    task_id: int,
    role: str = "assistant",
) -> int | None:
    """The durable `messages.id` of a task's stored turn, or None if absent.

    The star key the web transcript gates on. Recovers the id when
    `store_turn_message` returned None (a retry that re-completed a task —
    the row already existed) and lets the terminal event / synthetic backstop
    tell a freshly-settled turn its id so it becomes starrable without a
    history refetch (ISSUE-172)."""
    row = conn.execute(
        "SELECT id FROM messages WHERE room_token = ? AND task_id = ? "
        "AND role = ? LIMIT 1",
        (room_token, task_id, role),
    ).fetchone()
    return row["id"] if row else None


def room_for_task_turn(
    conn: sqlite3.Connection, task_id: int, role: str = "user",
) -> str | None:
    """The room a task's stored turn lives in, or None if it has none.

    The inverse of `get_turn_message_id`: that one asks "is this task's turn in
    *this* room", which presumes the caller already knows which room. An email
    task does not — its `conversation_token` is a thread hash, and the room its
    exchange landed in was resolved from the routing (ISSUE-247). Asking the
    store where the question actually went is what makes the answer land under
    it rather than in a second place derived a second way.

    Oldest row wins. The `(room_token, role, task_id)` uniqueness is per room,
    not global, so nothing structurally forbids a second row in a second room;
    this being the strongest rung of the resolution ladder, an arbitrary answer
    would be a hard bug to see.
    """
    row = conn.execute(
        "SELECT room_token FROM messages WHERE task_id = ? AND role = ? "
        "ORDER BY id ASC LIMIT 1",
        (task_id, role),
    ).fetchone()
    return row["room_token"] if row else None


# Which tasks a room's web transcript renders from the task row rather than
# from the spine: a web or Talk task conversing in the room, or an email task
# whose user turn the room stored. `webui.app._AUX_ROOM_SCOPE` reads it (its
# comment says why it stays a literal), and so does `task_shown_in_room`. Both
# `?` bind the room token.
TASK_ROOM_SCOPE_SQL = (
    "((source_type IN ('web', 'talk') AND conversation_token = ?) "
    "OR (source_type = 'email' AND EXISTS ("
    "SELECT 1 FROM messages m2 WHERE m2.room_token = ? "
    "AND m2.task_id = tasks.id AND m2.role = 'user')))"
)


def task_shown_in_room(
    conn: sqlite3.Connection, task_id: int, user_id: str, room_token: str | None,
) -> bool:
    """Whether the web view of `room_token` renders this task from its row.

    A parked task's question has no transcript row of its own; the web view
    renders it from `tasks.confirmation_prompt`, and only for a task inside
    `TASK_ROOM_SCOPE_SQL`. So this is the answer to "is the question on screen
    anywhere" once its push has failed (#635). False for no room, and for an
    email thread room, whose view renders no parked question (#665); a thread
    park is a private park, so its row in the private room shows it."""
    from istota.rooms.scopes import is_email_thread_room

    if not room_token or get_room(conn, room_token) is None:
        return False
    if is_email_thread_room(conn, room_token):
        return False
    row = conn.execute(
        "SELECT 1 FROM tasks WHERE id = ? AND user_id = ? AND " + TASK_ROOM_SCOPE_SQL,
        (task_id, user_id, room_token, room_token),
    ).fetchone()
    return row is not None


def list_system_messages(
    conn: sqlite3.Connection, room_token: str, limit: int = 50,
    *, before: tuple[str, int] | None = None,
) -> list[Message]:
    """The most recent bot-delivered system messages for a room (role='system',
    task_id NULL) — alerts / verbose log / web-routed notifications. Oldest-first.
    Replaces the legacy web_chat_messages read path."""
    cursor_sql = "AND (created_at, id) < (?, ?) " if before is not None else ""
    rows = conn.execute(
        "SELECT * FROM messages WHERE room_token = ? AND role = 'system' "
        f"AND {web_shows_row_sql('messages')} "
        + cursor_sql + "ORDER BY created_at DESC, id DESC LIMIT ?",
        (room_token, *(before or ()), limit),
    ).fetchall()
    return [_row_to_message(r) for r in reversed(rows)]


def list_system_messages_in_band(
    conn: sqlite3.Connection, room_token: str, *, lo_ts: str, hi_ts: str | None = None,
    lo_id: int | None = None, hi_id: int | None = None,
) -> list[Message]:
    """System messages within the half-open band ``lo_ts <= created_at < hi_ts``
    (the web-chat paging path — ISSUE-131). Oldest-first. ``lo_ts`` / ``hi_ts``
    are *raw* stored `created_at` strings (`YYYY-MM-DD HH:MM:SS`), the same format
    the keyset cursor travels in — not the `_iso_utc` display value. ``hi_ts``
    None leaves the band open above, for the first page (ISSUE-1184). Supplying
    both ids uses tuple bounds, so a search jump can resolve a timestamp tie."""
    if lo_id is not None and hi_id is not None and hi_ts is not None:
        band = "(created_at, id) >= (?, ?) AND (created_at, id) < (?, ?)"
        params = (lo_ts, lo_id, hi_ts, hi_id)
    elif hi_ts is not None:
        band = "created_at >= ? AND created_at < ?"
        params = (lo_ts, hi_ts)
    else:
        band = "created_at >= ?"
        params = (lo_ts,)
    rows = conn.execute(
        "SELECT * FROM messages WHERE room_token = ? AND role = 'system' "
        f"AND {web_shows_row_sql('messages')} "
        f"AND {band} ORDER BY created_at DESC, id DESC",
        (room_token, *params),
    ).fetchall()
    return [_row_to_message(r) for r in reversed(rows)]


def set_message_external_id(
    conn: sqlite3.Connection, message_id: int, surface: str, external_id: str,
) -> None:
    """Record where a message has been materialized on a surface (the
    loop-prevention ledger). Merges into the existing JSON map.

    The merge is a read-modify-write with no locking above SQLite's own, and
    since ISSUE-287 two processes reach it for the same row — the web send
    path and the Talk poller's echo reconciliation. That is safe only because
    both write the same key (`talk`) with the same value (the echo *is* the
    post), so a lost update loses nothing. A second surface key landing on a
    web-origin user row would make it a real lost-update hazard; make this one
    statement (`json_patch`) before adding one.
    """
    row = conn.execute(
        "SELECT external_ids FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None:
        return
    current = json.loads(row["external_ids"]) if row["external_ids"] else {}
    current[surface] = external_id
    conn.execute(
        "UPDATE messages SET external_ids = ? WHERE id = ?",
        (json.dumps(current), message_id),
    )


def clear_stale_talk_delivery_token(
    conn: sqlite3.Connection, room_token: str, stale_ref: str,
) -> int:
    """Drop `tasks.talk_delivery_token` where it still names a Talk conversation
    that is gone. Returns how many rows changed.

    The other half of a rebind (ISSUE-401). `talk_channel_for_task`'s rung 0
    returns this column **absolutely**, before the binding is ever consulted, so
    a task carrying it keeps delivering to the dead conversation no matter what
    the binding now says. Clearing it drops those tasks to rung 1, which is the
    repaired binding.

    Scoped to non-terminal tasks in this room whose value is exactly the ref
    being replaced: a finished task's column is a record of where its answer
    went and is not rewritten, and a task naming some other conversation is not
    this room's problem to fix.
    """
    cur = conn.execute(
        "UPDATE tasks SET talk_delivery_token = NULL "
        "WHERE conversation_token = ? AND talk_delivery_token = ? "
        "AND status IN ('pending', 'locked', 'running', 'pending_confirmation')",
        (room_token, stale_ref),
    )
    return cur.rowcount


def clear_room_external_ids(
    conn: sqlite3.Connection, room_token: str, surface: str,
) -> int:
    """Drop one surface's recorded ids for every message in a room. Returns how
    many rows changed.

    The counterpart to a binding being repointed (ISSUE-401). A surface id is a
    claim that this message exists over there, and it is only meaningful
    relative to the conversation the binding named when it was written — Talk
    message ids are per-conversation and start low, so after a rebind a stale
    id does not merely fail to resolve, it can name a *different* message in
    the new conversation. `get_message_external_id` feeds a web reply's Talk
    `replyTo`, so keeping them would attach replies to whatever happens to
    share the number.

    A read-modify-write per row rather than one `json_remove`, matching
    `set_message_external_id` above; the row count is bounded by one room's
    stamped messages and this runs on a rare, explicit user action.
    """
    rows = conn.execute(
        "SELECT id, external_ids FROM messages "
        "WHERE room_token = ? AND external_ids IS NOT NULL",
        (room_token,),
    ).fetchall()
    changed = 0
    for r in rows:
        try:
            ext = json.loads(r["external_ids"])
        except (ValueError, TypeError):
            continue
        if not isinstance(ext, dict) or surface not in ext:
            continue
        del ext[surface]
        conn.execute(
            "UPDATE messages SET external_ids = ? WHERE id = ?",
            (json.dumps(ext) if ext else None, r["id"]),
        )
        changed += 1
    return changed


def task_has_assistant_row(
    conn: sqlite3.Connection, room_token: str, task_id: int,
) -> bool:
    """True when a room's transcript holds this task's answer."""
    return conn.execute(
        "SELECT 1 FROM messages "
        "WHERE room_token = ? AND task_id = ? AND role = 'assistant' LIMIT 1",
        (room_token, task_id),
    ).fetchone() is not None


def user_turn_has_external_id(
    conn: sqlite3.Connection, task_id: int, surface: str,
) -> bool:
    """True when a task's user turn already carries an external id on
    `surface` — the scheduler's signal that the web process already posted the
    turn as the user (post-as-user mirroring), so the legacy attributed repost
    must be suppressed. A pure framework-DB read; the scheduler never touches
    the token itself."""
    row = conn.execute(
        "SELECT external_ids FROM messages "
        "WHERE task_id = ? AND role = 'user' LIMIT 1",
        (task_id,),
    ).fetchone()
    if row is None or not row["external_ids"]:
        return False
    try:
        ext = json.loads(row["external_ids"])
    except (ValueError, TypeError):
        return False
    return isinstance(ext, dict) and surface in ext


def stamp_webmirror_echo(
    conn: sqlite3.Connection, room_token: str, message_id: int, talk_id: str,
    actor_id: str,
) -> bool:
    """Record a post-as-user mirror's Talk id from the echo of the message
    itself, when the send-time stamp never landed. Returns whether it stamped.

    `_post_as_user` runs inline in the web send path under a 5 s timeout, so a
    slow Nextcloud hands the caller a timeout for a post it has already stored.
    Nothing then records the Talk id; the scheduler reads the missing stamp as
    "the web process never mirrored this turn" and posts its legacy attributed
    repost, so the question shows twice. The echo carries both halves — the
    canonical row id in `referenceId`, the Talk id in the message — so the
    poller can close the gap with no extra request, and it closes it for a
    crash or a web restart as well as for a timeout.

    **`message_id` is untrusted, and so is `talk_id`.** Both are read off a
    message any participant in the room can compose: `referenceId` is free
    text on Talk's chat API, and `messages.id` is a sequential integer, so
    without a check on *who sent the echo* a participant could spray
    `istota:webmirror:<n>` over a range and stamp every unstamped web turn in
    the room with Talk ids of their choosing. Scoping the row is not enough to
    stop that — it bounds which row may be stamped and not which id it gets,
    and the ledger is read back by the scheduler's repost suppression (which
    would then drop the question from Talk entirely), by the `replyTo`
    resolution for web replies, and by the Talk-side delete path. `actor_id`
    is the echo's author, and it must match the row's own `author_user_id`:
    a genuine post-as-user echo is authored by the same user as the turn it
    mirrors, so equality is the whole test. A NULL `author_user_id` fails it,
    leaving such a row unreconciled rather than reconciled on no evidence.
    """
    if not actor_id:
        return False
    row = conn.execute(
        "SELECT role, origin_surface, author_user_id, external_ids "
        "FROM messages WHERE id = ? AND room_token = ?",
        (message_id, room_token),
    ).fetchone()
    if row is None or row["role"] != "user" or row["origin_surface"] != "web":
        return False
    if row["author_user_id"] != actor_id:
        return False
    if row["external_ids"]:
        try:
            ext = json.loads(row["external_ids"])
        except (ValueError, TypeError):
            ext = {}
        if isinstance(ext, dict) and "talk" in ext:
            return False
    set_message_external_id(conn, message_id, "talk", talk_id)
    return True


def room_max_talk_synced_message_id(
    conn: sqlite3.Connection, room_token: str,
) -> int:
    """The highest `messages.id` in a room that has a `"talk"` external id —
    i.e. the newest canonical message that demonstrably exists in Talk. The
    Talk→web read-sync cursor is capped here so Talk read-state can't swallow
    web-only rows (WebTransport system messages) the user never saw in Talk.
    0 when nothing is stamped yet (sync starts working for post-deploy rows)."""
    rows = conn.execute(
        "SELECT id, external_ids FROM messages "
        "WHERE room_token = ? AND external_ids IS NOT NULL ORDER BY id DESC",
        (room_token,),
    ).fetchall()
    for r in rows:
        try:
            ext = json.loads(r["external_ids"])
        except (ValueError, TypeError):
            continue
        if isinstance(ext, dict) and "talk" in ext:
            return int(r["id"])
    return 0


def get_message_external_id(
    conn: sqlite3.Connection, message_id: int, surface: str,
) -> str | None:
    """Where a message exists on `surface`, or None.

    The value-returning sibling of `message_has_external_id`, which only
    answers yes/no over a whole room. Used to mirror a web reply into Talk as a
    real Talk reply: the parent's Talk id is what `replyTo` takes, so a bool
    would say the citation is mirrorable without saying what to send.
    """
    row = conn.execute(
        "SELECT external_ids FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None or not row["external_ids"]:
        return None
    try:
        ext = json.loads(row["external_ids"])
    except (TypeError, ValueError):
        return None
    value = ext.get(surface) if isinstance(ext, dict) else None
    return str(value) if value is not None else None


def find_message_by_external_id(
    conn: sqlite3.Connection, room_token: str, surface: str, external_id: str,
) -> int | None:
    """The canonical id of the room's message carrying `external_id` on
    `surface`, or None.

    What lets a Talk-native reply parent be recorded canonically too. Scoped to
    the room because a Talk message id is per-conversation, so an unscoped
    lookup would match an unrelated turn elsewhere.

    `external_ids` is a JSON blob, so this is an unindexed scan of the room's
    stamped rows — the same shape `message_has_external_id` and
    `room_max_talk_synced_message_id` already use. Bounded by the room, and run
    once per inbound reply rather than per message.
    """
    rows = conn.execute(
        "SELECT id, external_ids FROM messages "
        "WHERE room_token = ? AND external_ids IS NOT NULL ORDER BY id DESC",
        (room_token,),
    ).fetchall()
    for r in rows:
        try:
            ext = json.loads(r["external_ids"])
        except (TypeError, ValueError):
            continue
        if isinstance(ext, dict) and str(ext.get(surface)) == str(external_id):
            return int(r["id"])
    return None


def talk_message_reference(
    conn: sqlite3.Connection, talk_token: str, message_id: object,
) -> str | None:
    """The delivery reference a Talk message was posted under, or None.

    For a reader that has a message's id and not its `referenceId`, as a search
    hit and a notification do. The poll's cache answers by key; a message it
    never held, or has pruned, is looked up by the id stamped on its room row.
    """
    row = conn.execute(
        "SELECT reference_id FROM talk_messages WHERE conversation_token = ? AND message_id = ?",
        (talk_token, str(message_id)),
    ).fetchone()
    if row is not None and row[0]:
        return row[0]
    room_token = resolve_room_token(conn, "talk", talk_token) or talk_token
    row = conn.execute(
        "SELECT delivery_reference FROM messages "
        "WHERE room_token = ? AND delivery_reference IS NOT NULL "
        "AND CASE WHEN json_valid(external_ids) "
        "THEN CAST(json_extract(external_ids, '$.talk') AS TEXT) = ? ELSE 0 END LIMIT 1",
        (room_token, str(message_id)),
    ).fetchone()
    return row[0] if row is not None else None


def message_has_external_id(
    conn: sqlite3.Connection,
    room_token: str,
    surface: str,
    external_id: str,
    *,
    exclude_origin: str | None = None,
) -> bool:
    """True if any message in the room already records `external_id` on
    `surface` — used by inbound echo detection.

    ``exclude_origin`` skips rows whose `origin_surface` matches: a row that
    originated on the inbound surface itself isn't a mirror echo — it's the
    same message re-polled (inbound Talk ids are stamped at ingest now), and
    that case must fall through to `record_inbound`'s replay probe so the
    caller gets the existing turn instead of an echo drop."""
    rows = conn.execute(
        "SELECT origin_surface, external_ids FROM messages "
        "WHERE room_token = ? AND external_ids IS NOT NULL",
        (room_token,),
    ).fetchall()
    for r in rows:
        if exclude_origin is not None and r["origin_surface"] == exclude_origin:
            continue
        try:
            ext = json.loads(r["external_ids"])
        except (ValueError, TypeError):
            continue
        if isinstance(ext, dict) and ext.get(surface) == external_id:
            return True
    return False


def get_room_read_state(
    conn: sqlite3.Connection, room_token: str, surface: str, user_id: str = "",
) -> int:
    row = conn.execute(
        "SELECT last_read_message_id FROM room_read_state "
        "WHERE room_token = ? AND surface = ? AND user_id = ?",
        (room_token, surface, user_id),
    ).fetchone()
    return int(row["last_read_message_id"]) if row else 0


def set_room_read_state(
    conn: sqlite3.Connection,
    room_token: str,
    surface: str,
    last_read_message_id: int,
    user_id: str = "",
) -> None:
    conn.execute(
        "INSERT INTO room_read_state "
        "(room_token, surface, user_id, last_read_message_id) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT (room_token, surface, user_id) DO UPDATE SET "
        "last_read_message_id = excluded.last_read_message_id",
        (room_token, surface, user_id, last_read_message_id),
    )


def advance_room_read_state(
    conn: sqlite3.Connection,
    room_token: str,
    surface: str,
    last_read_message_id: int,
    user_id: str = "",
) -> None:
    """`set_room_read_state`, forward only: an existing cursor past
    `last_read_message_id` is kept, so two tabs or a pane flush racing a
    room-view mark-read can never move a cursor backwards."""
    conn.execute(
        "INSERT INTO room_read_state "
        "(room_token, surface, user_id, last_read_message_id) "
        "VALUES (?, ?, ?, ?) "
        "ON CONFLICT (room_token, surface, user_id) DO UPDATE SET "
        "last_read_message_id = MAX(last_read_message_id, excluded.last_read_message_id)",
        (room_token, surface, user_id, last_read_message_id),
    )


def room_max_message_id(conn: sqlite3.Connection, room_token: str) -> int:
    """The highest `messages.id` in a room, or 0 when the room is empty. Used to
    seed / advance a read cursor to "everything so far"."""
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM messages WHERE room_token = ?",
        (room_token,),
    ).fetchone()
    return int(row["m"])


def count_unread_messages(
    conn: sqlite3.Connection, room_token: str, surface: str, user_id: str = "",
) -> int:
    """Number of unread bot/system messages in a room for a user on a surface:
    messages past the surface's read cursor, excluding the user's own turns
    (`role = 'user'`) so a user's input — including Talk turns mirrored into the
    canonical store — never rings their own room as unread."""
    cursor = get_room_read_state(conn, room_token, surface, user_id)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM messages "
        "WHERE room_token = ? AND id > ? AND role != 'user' "
        f"AND {web_shows_row_sql('messages')}",
        (room_token, cursor),
    ).fetchone()
    return int(row["n"])


def initialize_room_read_state(
    conn: sqlite3.Connection, room_token: str, surface: str, user_id: str = "",
) -> bool:
    """Seed a read cursor for a room the first time it's surfaced on a surface.

    When no `room_read_state` row yet exists for `(room_token, surface,
    user_id)`, insert one at the room's current `MAX(messages.id)` so a
    pre-existing backlog (e.g. a Talk room newly mirrored into web) reads as
    already-seen instead of flooding the unread indicator. Returns True if it
    seeded a row, False if one already existed (left untouched)."""
    existing = conn.execute(
        "SELECT 1 FROM room_read_state "
        "WHERE room_token = ? AND surface = ? AND user_id = ?",
        (room_token, surface, user_id),
    ).fetchone()
    if existing:
        return False
    conn.execute(
        "INSERT INTO room_read_state "
        "(room_token, surface, user_id, last_read_message_id) VALUES (?, ?, ?, ?)",
        (room_token, surface, user_id, room_max_message_id(conn, room_token)),
    )
    return True


def total_unread_messages(
    conn: sqlite3.Connection, user_id: str, surface: str, *, push_default: str | None = None,
) -> int:
    """Count unread messages in visible member rooms, without moving cursors."""
    hidden = hidden_room_tokens_for_member(conn, user_id)
    sql = """
        SELECT COUNT(*) FROM messages m
        JOIN rooms r ON r.token = m.room_token
        JOIN room_members rm ON rm.room_token = r.token AND rm.user_id = ?
        LEFT JOIN web_chat_rooms w ON w.token = r.token AND w.user_id = rm.user_id
        LEFT JOIN room_read_state rs ON rs.room_token = r.token
            AND rs.user_id = rm.user_id AND rs.surface = ?
        WHERE r.archived = 0 AND m.role != 'user'
          AND """ + web_shows_row_sql('m') + """
          AND """ + group_room_admits_sql('r', 'rm.user_id') + """
          AND m.id > COALESCE(rs.last_read_message_id, 0)
          AND NOT EXISTS (SELECT 1 FROM room_dismissals d
                          WHERE d.room_token = r.token AND d.user_id = rm.user_id)
    """
    params = [user_id, surface]
    if push_default is not None:
        sql += " AND COALESCE(NULLIF(w.push_notifications, 'default'), ?) IN ('alerts', 'badge')"
        params.append(push_default)
    if hidden:
        sql += " AND r.token NOT IN (" + ",".join("?" for _ in hidden) + ")"
        params.extend(sorted(hidden))
    return int(conn.execute(sql, params).fetchone()[0])


def unread_rooms_since(
    conn: sqlite3.Connection, user_id: str, surface: str, floor: int, ceiling: int,
) -> list[dict]:
    """Unread candidates in the same visible rooms as the badge aggregate."""
    hidden = hidden_room_tokens_for_member(conn, user_id)
    sql = """
        SELECT m.*, r.name AS room_name, w.id AS room_id,
               COALESCE(w.push_notifications, 'default') AS push_notifications
        FROM messages m
        JOIN rooms r ON r.token = m.room_token
        JOIN room_members rm ON rm.room_token = r.token AND rm.user_id = ?
        LEFT JOIN web_chat_rooms w ON w.token = r.token AND w.user_id = rm.user_id
        LEFT JOIN room_read_state rs ON rs.room_token = r.token
            AND rs.user_id = rm.user_id AND rs.surface = ?
        WHERE r.archived = 0 AND m.role != 'user'
          AND """ + web_shows_row_sql('m') + """
          AND """ + group_room_admits_sql('r', 'rm.user_id') + """
          AND m.id > ? AND m.id <= ?
          AND m.id > COALESCE(rs.last_read_message_id, 0)
          AND NOT EXISTS (SELECT 1 FROM room_dismissals d
                          WHERE d.room_token = r.token AND d.user_id = rm.user_id)
    """
    params = [user_id, surface, floor, ceiling]
    if hidden:
        sql += " AND r.token NOT IN (" + ",".join("?" for _ in hidden) + ")"
        params.extend(sorted(hidden))
    return [dict(row) for row in conn.execute(sql + " ORDER BY m.id", params)]


def count_user_web_unread_messages(conn: sqlite3.Connection, user_id: str) -> int:
    """Sum visible rooms using the web sidebar's cursors and unread rules."""
    hidden = hidden_room_tokens_for_member(conn, user_id)
    for room in list_member_rooms(conn, user_id):
        if room.token in hidden:
            continue
        initialize_room_read_state(conn, room.token, "web", user_id)
    return total_unread_messages(conn, user_id, "web")


# ---------------------------------------------------------------------------
# Per-message stars + cross-room aggregate views (web chat)
# ---------------------------------------------------------------------------

# Which `messages` rows render as transcript turns. Shared by the per-room
# spine query (web_app._SPINE_SURFACE) and the cross-room aggregate below.
#
# Storage is the real filter now: an assistant row only exists in a room
# because a task delivered a result into that web-visible room (via
# scheduler._store_room_turn, for ANY source type — subtask/scheduled/briefing/
# heartbeat/talk/web), so "render every assistant row" is exactly right. The
# origin_surface guard is retained only on role='user' rows, whose sole job was
# to hide the synthetic prompt of a non-conversational post — and since the
# producer never writes a user row for those, this guard is belt-and-suspenders
# against any future code that does. Expects the messages table aliased as `m`.
#
# `email` joins web/talk here (ISSUE-136): an inbound email continuing a room
# the user can already see is a conversational turn, so hiding it left the room
# showing the bot's reply with no question above it. The one-directional bot
# source types (scheduled/briefing/heartbeat/subtask) stay out — that is the
# case the guard exists for.
#
# Two writers produce email user rows, not one: `record_inbound`'s mirror-only
# path (live) and `_backfill_turns_for` (migration, `origin_surface` = the task's
# source type). Keep this list in sync with the DELETE in
# `_migrate_nonconversational_transcript_cleanup` — that migration is what
# decides which of those rows survive, and the two disagreeing is how live turns
# get silently swept.
# Declared once here and imported by `commands.py` (`_TRANSCRIPT_SURFACES`),
# which used to carry a hand copy of the same tuple. It answers the third of
# the three questions the room-surface literals used to share — "may this
# surface deposit a `role='user'` row in a room at all" — and is deliberately
# **not** derived from `surfaces.SURFACES`: the column it filters holds
# `source_type` values rather than surface names, and the DELETE below must
# stay in sync with a fourth value (`scheduled`) no surface table will ever
# have. Its members happen to equal `room_role == "member"` plus the one
# `guest`, which is a coincidence rather than a derivation — the room-ownership
# question is `surfaces.is_room_member`, and reading that one here would stop
# an email `!confirm` recording its exchange.
#
# `sms` and `whatsapp` joined when their conversations became rooms (Phase 6
# of the room-surface model): a texted turn is a real user turn in a room the
# user can read in web, on the same durable-place grounds as email. For both,
# the `source_type` a task carries and the surface name are the same string,
# which `tests/test_surface_table_is_load_bearing.py` asserts rather than
# assumes. The migration DELETE below spares both too; see the comment there.
TRANSCRIPT_SURFACES = ("web", "talk", "email", "sms", "whatsapp")

TRANSCRIPT_SURFACE_FILTER = (
    "(m.role = 'assistant' "
    "OR (m.origin_surface IN ("
    + ", ".join(f"'{s}'" for s in TRANSCRIPT_SURFACES)
    + ") AND m.role = 'user'))"
)

#: The delivery reference of a held mail notice (`mail.draft_answers`).
DRAFT_REVIEW_REFERENCE_PREFIX = "private-draft_review:"
#: What a reply to or quote of a held mail notice reads as.
DRAFT_REVIEW_SNAPSHOT = "the held mail notice"
#: The delivery reference of a scheduled job's approval notice (`rooms.job_approval_links`).
JOB_APPROVAL_REFERENCE_PREFIX = "private-job_approval:"
#: What a reply to or quote of a job's approval notice reads as.
JOB_APPROVAL_SNAPSHOT = "the job approval notice"
#: The delivery reference of a secret-link row (`private_replies.enqueue_secret_link`).
SECRET_LINK_REFERENCE_PREFIX = "private-secret_link:"
#: What a reply to or quote of a secret-link row reads as.
SECRET_LINK_SNAPSHOT = "the secret link message"


def reply_excerpt_sql(parent: str) -> str:
    """A cited parent's excerpt, fixed text for a row whose body is a live link.

    The prompt's snapshot (`private_replies.reply_snapshot`) follows the same rule.
    The 200 must track `webui.app._REPLY_EXCERPT_CHARS`.
    """
    return (f"CASE WHEN {parent}.delivery_reference GLOB '{SECRET_LINK_REFERENCE_PREFIX}*' "
            f"THEN '{SECRET_LINK_SNAPSHOT}' "
            f"WHEN {parent}.delivery_reference GLOB '{DRAFT_REVIEW_REFERENCE_PREFIX}*' "
            f"THEN '{DRAFT_REVIEW_SNAPSHOT}' "
            f"WHEN {parent}.delivery_reference GLOB '{JOB_APPROVAL_REFERENCE_PREFIX}*' "
            f"THEN '{JOB_APPROVAL_SNAPSHOT}' "
            f"ELSE substr({parent}.body, 1, 200) END")


def web_shows_row_sql(alias: str) -> str:
    """Whether web reads a `messages` row: every row but a held mail notice (#1332)
    and a job's approval notice (#1336).

    Each notice's one-use link is for a surface with no card, and web draws the
    card under the answer or in the bell. A row web never shows must not count
    as unread either, or read-on-view could never pass it.
    """
    return (f"({alias}.delivery_reference IS NULL "
            f"OR ({alias}.delivery_reference NOT GLOB '{DRAFT_REVIEW_REFERENCE_PREFIX}*' "
            f"AND {alias}.delivery_reference NOT GLOB '{JOB_APPROVAL_REFERENCE_PREFIX}*'))")


def set_message_starred(
    conn: sqlite3.Connection, message_id: int, user_id: str, starred: bool,
) -> bool:
    """Star/unstar a durable message for one user. Idempotent both ways.
    Returns False only when the message id doesn't exist (the star state then
    matches the request by definition of there being nothing to star)."""
    exists = conn.execute(
        "SELECT 1 FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if exists is None:
        return False
    if starred:
        conn.execute(
            "INSERT OR IGNORE INTO message_stars (message_id, user_id) "
            "VALUES (?, ?)",
            (message_id, user_id),
        )
    else:
        conn.execute(
            "DELETE FROM message_stars WHERE message_id = ? AND user_id = ?",
            (message_id, user_id),
        )
    return True


def delete_message(
    conn: sqlite3.Connection, message_id: int, user_id: str,
) -> str | None:
    """Hard-delete one transcript row. Returns the room token it belonged to,
    or None when the id is unknown (so a repeat delete is a clean no-op rather
    than a fabricated success).

    Hard, not a tombstone: the row is gone from every read path at once, which
    is the whole point of the affordance. Every other row keyed on the message
    id has to go by hand — `PRAGMA foreign_keys` is unset, so the schema's
    cascades are decorative — and the deletion is recorded in
    `message_deletions` so the room stream can tell other open clients.

    Read cursors (`room_read_state.last_read_message_id`) are deliberately left
    alone: they are a high-water mark, not a reference, so a deleted id simply
    stops existing below the line.

    The turn's task is told too, under the room's token or an alias of it: the
    web transcript, the context readers and the backfills all draw a missing
    question or answer from the task row, which would bring a deleted one back.
    """
    row = conn.execute(
        "SELECT room_token, role, task_id FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None:
        return None
    token = row["room_token"]
    conn.execute("DELETE FROM message_stars WHERE message_id = ?", (message_id,))
    conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
    conn.execute(
        "INSERT INTO message_deletions (id, message_id, room_token, deleted_by) "
        f"VALUES ({_NEXT_MESSAGE_DELETION_ID}, ?, ?, ?)",
        (message_id, token, user_id),
    )
    column = {"user": "question_deleted", "assistant": "answer_deleted"}.get(row["role"])
    if column is not None and row["task_id"] is not None:
        refs = _room_ref_tokens(conn, token, include_surface_refs=False)
        conn.execute(
            f"UPDATE tasks SET {column} = 1 WHERE id = ? "
            f"AND (conversation_token IN ({', '.join('?' for _ in refs)}) "
            "OR source_type = 'email')",
            (row["task_id"], *refs),
        )
    return token


def delete_unstored_half(
    conn: sqlite3.Connection, task_id: int, user_id: str, role: str,
) -> bool:
    """Take a finished turn's question or answer out of the web transcript when
    it has no `messages` row, by marking the task the transcript draws it from.

    `role` is 'user' or 'assistant'. False when the task is not `user_id`'s,
    has not finished, or has that half stored, which is deleted by its id."""
    column = {"user": "question_deleted", "assistant": "answer_deleted"}[role]
    return conn.execute(
        f"UPDATE tasks SET {column} = 1 "
        "WHERE id = ? AND user_id = ? "
        "AND status IN ('completed', 'failed', 'cancelled') "
        "AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.task_id = tasks.id "
        "AND m.role = ? AND (m.room_token = tasks.conversation_token "
        "OR tasks.source_type = 'email'))",
        (task_id, user_id, role),
    ).rowcount > 0


def mark_cached_talk_turn_deleted(
    conn: sqlite3.Connection, talk_ref: str, *,
    message_id: str | int | None, task_id: int | None, role: str,
) -> None:
    """Mark a deleted message's cached Talk posts `deleted`, which every reader
    of the cache skips: Talk's own deletion reaches the cache late or never.

    By id, and by the reference the bot's posts carry, since a long answer goes
    out as several and only one id is recorded."""
    tag = "prompt" if role == "user" else "result"
    ref = f"istota:task:{task_id}:{tag}" if task_id is not None else None
    conn.execute(
        "UPDATE talk_messages SET deleted = 1 WHERE conversation_token = ? "
        "AND (CAST(message_id AS TEXT) = ? OR reference_id = ?)",
        (talk_ref, str(message_id) if message_id else None, ref),
    )


def get_message_external_ids(
    conn: sqlite3.Connection, message_id: int,
) -> dict[str, str]:
    """The `{surface: external_id}` mirror ledger for one message, or `{}`.

    Read *before* a delete by the Talk-propagation path — the row is gone
    afterwards, and the Talk message id lives nowhere else."""
    row = conn.execute(
        "SELECT external_ids FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None or not row["external_ids"]:
        return {}
    try:
        ext = json.loads(row["external_ids"])
    except (ValueError, TypeError):
        return {}
    return {str(k): str(v) for k, v in ext.items()} if isinstance(ext, dict) else {}


def max_message_deletion_id(conn: sqlite3.Connection) -> int:
    """The highest `message_deletions.id`, or 0 when nothing was ever deleted.

    The room stream's O(1) gate for the deletion tail, mirroring
    `max_message_id` — on a deployment where nobody deletes anything (the
    overwhelming case) the per-user visibility join never runs at all."""
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS m FROM message_deletions"
    ).fetchone()
    return int(row["m"])


def list_message_deletions_since(
    conn: sqlite3.Connection, user_id: str, *, since_id: int, limit: int = 500,
) -> list[sqlite3.Row]:
    """Deletions with `id > since_id` in rooms ``user_id`` can see, oldest-first.

    Scoped by the same membership-minus-dismissal-minus-archived predicate the
    message tail uses, so a deletion frame can never disclose that a message
    existed in a room the caller was never in.
    """
    return conn.execute(
        "SELECT d.id AS id, d.message_id AS message_id, "
        "  d.room_token AS room_token "
        "FROM message_deletions d "
        "JOIN rooms r ON r.token = d.room_token AND r.archived = 0 "
        "JOIN room_members mm ON mm.room_token = d.room_token "
        "  AND mm.user_id = :user "
        "WHERE NOT EXISTS (SELECT 1 FROM room_dismissals dd "
        "  WHERE dd.room_token = d.room_token AND dd.user_id = :user) "
        f"AND {group_room_admits_sql('r', ':user')} "
        "AND d.id > :since_id ORDER BY d.id ASC LIMIT :limit",
        {"user": user_id, "since_id": since_id, "limit": limit},
    ).fetchall()


def prune_message_deletions(conn: sqlite3.Connection, retention_days: int) -> int:
    """Drop ledger rows older than ``retention_days`` (0 = keep forever).

    The ledger only exists to catch clients up, and a client further behind
    than this has long since reloaded from scratch. Returns rows removed."""
    if retention_days <= 0:
        return 0
    cur = conn.execute(
        "DELETE FROM message_deletions "
        "WHERE deleted_at < datetime('now', ?)",
        (f"-{int(retention_days)} days",),
    )
    return cur.rowcount or 0


def get_message_room(conn: sqlite3.Connection, message_id: int) -> str | None:
    """The room token a message belongs to (for server-side membership checks
    on the star and delete endpoints), or None for an unknown id."""
    row = conn.execute(
        "SELECT room_token FROM messages WHERE id = ?", (message_id,)
    ).fetchone()
    return row["room_token"] if row else None


def get_reply_target(
    conn: sqlite3.Connection, message_id: int,
) -> tuple[str, str, str | None] | None:
    """``(room_token, body, delivery_reference)`` for a message a client wants to cite, or None.

    One read serving both halves of the send-side validation: the room the
    parent lives in (which must equal the room being posted into) and the body
    the server snapshots into `tasks.reply_to_content`. The snapshot is derived
    here rather than accepted from the client — it becomes text the model reads
    as an authoritative record of what it previously said, and there is no
    reason to trust a caller for a row we hold. The reference is what
    `private_replies.reply_snapshot` reads to keep a secret link out of it.
    """
    row = conn.execute(
        "SELECT room_token, body, delivery_reference FROM messages WHERE id = ?",
        (message_id,),
    ).fetchone()
    return (row["room_token"], row["body"], row["delivery_reference"]) if row else None


def is_bot_message_in_room(
    conn: sqlite3.Connection, room_token: str, message_id: int,
) -> bool:
    """Whether ``message_id`` is one of the bot's own answers in this room.

    A reply to one is a structural address for the speech gate (ISSUE-653).
    Scoped to the room, so a cited row from elsewhere addresses nothing, and an
    approved room post is a member's words, not the bot's.
    """
    from istota.rooms.speech_gate import is_bots_own_words

    row = conn.execute(
        "SELECT delivery_reference FROM messages "
        "WHERE id = ? AND room_token = ? AND role = 'assistant'",
        (message_id, room_token),
    ).fetchone()
    return row is not None and is_bots_own_words(row[0])


def get_starred_message_ids(
    conn: sqlite3.Connection, user_id: str, message_ids: list[int],
) -> set[int]:
    """The subset of `message_ids` this user has starred."""
    ids = [int(i) for i in message_ids]
    if not ids:
        return set()
    placeholders = ",".join("?" * len(ids))
    rows = conn.execute(
        f"SELECT message_id FROM message_stars "
        f"WHERE user_id = ? AND message_id IN ({placeholders})",
        [user_id, *ids],
    ).fetchall()
    return {int(r["message_id"]) for r in rows}


# --- Shared cross-room read fragments -------------------------------------
#
# The paginated aggregate views (`list_messages_across_rooms`) and the live
# room-event tail (`list_room_events_since`, the web chat stream) must never
# disagree about what a user is allowed to see, so both are assembled from
# these fragments rather than each spelling the join out. Visibility =
# membership, minus dismissals, minus archived rooms — matching
# `list_member_rooms`. Bind parameter `:user` throughout.
_CROSS_ROOM_COLUMNS = (
    "SELECT m.role AS role, m.body AS body, m.title AS title, "
    "  m.task_id AS task_id, m.id AS msg_id, m.created_at AS created_at, "
    # `room_display_name`'s rule in SQL: the registry name, then the reader's
    # own handle. A room registered before Talk reported a title has a NULL
    # `rooms.name`, and the client hides the room chip on an empty one — so
    # without the fallback a message in the All / Unread / Starred panes named
    # no room at all (ISSUE-474).
    "  m.room_token AS room_token, COALESCE(r.name, h.name) AS room_name, "
    "  m.attachments AS attachments, t.attachments AS task_attachments, "
    "  m.attachment_paths AS attachment_paths, "
    "  t.status AS status, t.declinable AS declinable, "
    "  t.user_id AS task_user_id, "
    "  t.actions_taken AS actions_taken, "
    "  t.execution_trace AS execution_trace, t.started_at AS started_at, "
    "  t.completed_at AS completed_at, t.model_used AS model_used, "
    "  (s.message_id IS NOT NULL) AS starred, "
    "  m.reply_to_message_id AS reply_to_message_id, "
    # Who wrote a `role='user'` row, for the cases where it is not the reader: a
    # co-member of a shared room, or the external contact whose mail was
    # mirrored in. Read off the row now that it records this. The recovery this
    # replaces re-derived the sender per read through a scalar subquery on
    # `processed_emails` (ISSUE-226) — correct, but it answered for email alone
    # and pinned a retention rule on the ledger to stay correct.
    "  m.author_user_id AS author_user_id, m.author_label AS author_label, "
    # Where the turn entered from. Already on the row and long dropped on the
    # way out, so a stranger's mail reached the client as an ordinary user
    # bubble with an unfamiliar name in it — no provenance, no collapse. The
    # dict builder decides what to publish (see `web_app._user_row_display`);
    # this fragment's job is only to stop losing it. Selected in the per-room
    # spine too (`web_app._SPINE_COLUMNS`), or a turn would read as external in
    # one view and ordinary in the other.
    "  m.origin_surface AS origin_surface, "
    # The turn a `!steer` note was sent to. In the per-room spine too.
    "  m.steered_task_id AS steered_task_id, "
    # The shared room a private reply is about (ISSUE-608), for the web chip.
    "  m.about_room_token AS about_room_token, "
    # The mail an assistant row sent into an email thread room (ISSUE-612).
    # Selected in the per-room spine too, so both views show the same card.
    "  m.outgoing_mail AS outgoing_mail, "
    # The mail a user row received in a mail room (hidden email threads,
    # stage 3), for the incoming-mail card.
    "  m.received_mail AS received_mail, "
    # The answer's location share cards, in both views like the mail card.
    "  m.location_shares AS location_shares, "
    # The turn's questions, once its task is gone (`rooms.approval_records`).
    "  m.approval AS approval, "
    # A private park's question names its task here; the room stream marks
    # such a row as a confirmation while that task waits (#624).
    "  m.delivery_reference AS delivery_reference, "
    # Truncated in SQLite rather than in the dict builder: this fragment also
    # backs the live room-event stream, which is byte-budgeted, and a reply to
    # a long answer would otherwise carry that whole answer a second time.
    # The literal must track `web_app._REPLY_EXCERPT_CHARS`, which the dict
    # builder still slices at — shorten this and that slice quietly no-ops.
    f"  p.role AS reply_role, {reply_excerpt_sql('p')} AS reply_body, "
    # Who wrote the parent, for the citation's author label (#764).
    "  p.author_user_id AS reply_author_user_id, "
    "  p.author_label AS reply_author_label "
)
_CROSS_ROOM_FROM = (
    "FROM messages m "
    "JOIN rooms r ON r.token = m.room_token AND r.archived = 0 "
    "JOIN room_members mm ON mm.room_token = m.room_token "
    "  AND mm.user_id = :user "
    # The reader's own handle, for the name fallback in the column list. LEFT,
    # because membership does not imply a handle — the web listing is what mints
    # one, and these views are reachable before it has run.
    "LEFT JOIN web_chat_rooms h ON h.token = m.room_token "
    "  AND h.user_id = :user "
    "LEFT JOIN message_stars s ON s.message_id = m.id "
    "  AND s.user_id = :user "
    "LEFT JOIN tasks t ON t.id = m.task_id "
    # The cited parent (primary-key lookup). A NULL result against a non-NULL
    # `reply_to_message_id` is the deleted-parent case, which the client
    # renders muted rather than dropping.
    "LEFT JOIN messages p ON p.id = m.reply_to_message_id "
)
# System rows (alerts / logs / web-routed notifications) render in the
# aggregate views and stream too — count_unread_messages counts them, so
# Unread (and the live unread badge) must show them.
_CROSS_ROOM_WHERE = (
    "WHERE NOT EXISTS (SELECT 1 FROM room_dismissals d "
    "  WHERE d.room_token = m.room_token AND d.user_id = :user) "
    f"AND ({TRANSCRIPT_SURFACE_FILTER} OR m.role = 'system') "
    f"AND {web_shows_row_sql('m')} "
    f"AND {group_room_admits_sql('r', ':user')} "
)


def count_starred_messages_by_room(
    conn: sqlite3.Connection, user_id: str,
) -> dict[str, int]:
    """Count stars with the aggregate view's visibility rules, without paging."""
    rows = conn.execute(
        "SELECT m.room_token, COUNT(*) AS n "
        + _CROSS_ROOM_FROM + _CROSS_ROOM_WHERE
        + "AND s.message_id IS NOT NULL GROUP BY m.room_token",
        {"user": user_id},
    ).fetchall()
    return {row["room_token"]: row["n"] for row in rows}


def max_message_id(conn: sqlite3.Connection) -> int:
    """The highest `messages.id` in the whole store, or 0 when empty.

    The O(1) primary-key probe the room-event stream uses as a cheap gate: only
    when it exceeds a connection's cursor does the per-user visibility join run,
    so an idle deployment costs one trivial query per connection per tick."""
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()
    return int(row["m"])


def list_room_events_since(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    since_id: int,
    limit: int = 500,
) -> list[sqlite3.Row]:
    """Every message visible to ``user_id`` with ``id > since_id``, oldest-first.

    The tail behind the live web-chat room stream. Same visibility predicate and
    row shape as `list_messages_across_rooms` (shared SQL fragments), but
    cursored on the raw monotonic `messages.id` rather than the
    `(created_at, id)` keyset — one integer covering user turns, assistant
    turns and system messages across every room the user is a member of.

    ``limit`` is the caller's resource guard; pass ``max_batch + 1`` to detect
    truncation.
    """
    sql = (
        _CROSS_ROOM_COLUMNS + _CROSS_ROOM_FROM + _CROSS_ROOM_WHERE
        + "AND m.id > :since_id ORDER BY m.id ASC LIMIT :limit"
    )
    return conn.execute(sql, {
        "user": user_id,
        "since_id": since_id,
        "limit": limit,
    }).fetchall()


def list_others_working_tasks(conn: sqlite3.Connection, user_id: str) -> list[int]:
    """Running tasks of other users whose question ``user_id`` can read.

    Their steps stay their owner's, so this is all a co-member is told of a turn
    until its answer is stored. Left out: a turn the bot may still decline (#675),
    and one waiting for an approval, whose question is its owner's. The first query
    almost always answers nothing, so an idle tick never reaches the visibility join.
    """
    running = [int(r["id"]) for r in conn.execute(
        "SELECT id FROM tasks WHERE status IN ('pending', 'locked', 'running') "
        "AND user_id != ? AND COALESCE(declinable, 0) = 0",
        (user_id,),
    ).fetchall()]
    if not running:
        return []
    names = {f"t{i}": task_id for i, task_id in enumerate(running)}
    rows = conn.execute(
        "SELECT DISTINCT m.task_id AS task_id " + _CROSS_ROOM_FROM + _CROSS_ROOM_WHERE
        + f"AND m.role = 'user' AND m.task_id IN ({', '.join(':' + n for n in names)}) "
        "ORDER BY m.task_id",
        {"user": user_id, **names},
    ).fetchall()
    return [int(r["task_id"]) for r in rows]


def list_messages_across_rooms(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    view: str = "all",
    limit: int = 50,
    before_ts: str | None = None,
    before_id: int | None = None,
    exclude_tokens: set[str] | frozenset[str] = frozenset(),
) -> list[sqlite3.Row]:
    """One page of the cross-room message stream for the All / Unread / Starred
    web views, newest-first, keyset-paginated on ``(created_at, id)``.

    ``exclude_tokens`` are rooms left out of all three views: the web passes
    the hidden email thread rooms (`hidden_room_tokens_for_member`), since the
    panes cover the main room list only.

    Reads the durable `messages` store only (no `tasks` gap-fill, no in-flight
    placeholders — a cross-room reading surface doesn't need the live-room aux
    merge). Visibility = membership minus dismissals minus archived rooms,
    matching `list_member_rooms`. Rows carry the room token/name, the LEFT JOIN
    `tasks` enrichment columns the per-room spine also selects, and a `starred`
    flag for the requesting user.

    Views:
    - ``all``: every transcript-rendered row, own turns included.
    - ``unread``: rows past the user's per-room web read cursor, excluding
      their own turns — the same math as `count_unread_messages`, so the view
      and the sidebar badges always agree. A room with no cursor row yet
      contributes everything (COALESCE to 0); in practice the rooms listing
      seeds cursors on every load.
    - ``starred``: rows the user has starred, still in transcript order.

    Every row carries ``unread``: past the reader's web cursor and not their
    own turn, the same test the ``unread`` view filters on. Selected here
    rather than in `_CROSS_ROOM_COLUMNS`, which the search and the room-event
    stream share without the read-state join.
    """
    if view not in ("all", "unread", "starred"):
        raise ValueError(f"unknown view: {view!r}")
    sql = (
        _CROSS_ROOM_COLUMNS
        + ", (m.role != 'user' AND m.id > COALESCE(rs.last_read_message_id, 0)) AS unread "
        + _CROSS_ROOM_FROM
        + "LEFT JOIN room_read_state rs ON rs.room_token = m.room_token "
        + "  AND rs.surface = 'web' AND rs.user_id = :user "
        + _CROSS_ROOM_WHERE
    )
    if view == "unread":
        sql += (
            "AND m.role != 'user' "
            "AND m.id > COALESCE(rs.last_read_message_id, 0) "
        )
    elif view == "starred":
        sql += "AND s.message_id IS NOT NULL "
    if exclude_tokens:
        sql += "AND m.room_token NOT IN (SELECT value FROM json_each(:exclude)) "
    if before_ts is not None:
        sql += "AND (m.created_at, m.id) < (:before_ts, :before_id) "
    sql += "ORDER BY m.created_at DESC, m.id DESC LIMIT :limit"
    return conn.execute(sql, {
        "user": user_id,
        "limit": limit,
        "before_ts": before_ts,
        "before_id": before_id,
        "exclude": json.dumps(sorted(exclude_tokens)),
    }).fetchall()


def advance_read_cursors_for_seen(
    conn: sqlite3.Connection,
    user_id: str,
    seen_ids: list[int],
    *,
    exclude_tokens: set[str] | frozenset[str] | None = None,
) -> list[dict]:
    """Advance the user's web read cursors for message ids seen in the All /
    Unread / Starred panes.

    Ids resolve to rooms with the panes' own visibility (`_CROSS_ROOM_FROM` /
    `_CROSS_ROOM_WHERE`, minus ``exclude_tokens``). ``exclude_tokens`` defaults
    to `hidden_room_tokens_for_member`, the set the web passes to
    `list_messages_across_rooms`; pass a set only to override it. An id that
    does not exist or resolves to no visible room is dropped silently.

    Per room the cursor moves to the end of the unbroken run of seen unread
    rows just past it, so an unseen older row stops it. When every unread row
    up to the room's newest message was seen, it moves to that newest id, which
    covers trailing user turns. The newest id is read before the unread list
    and bounds it, so a row inserted meanwhile stays past the cursor. Writes go
    through `advance_room_read_state` and never lower a cursor.

    Returns one dict per room touched, sorted by token: ``token``,
    ``last_read_message_id`` (after the write), ``unread_count``
    (`count_unread_messages` after it), ``advanced`` (this call moved the
    cursor) and ``fully_read`` (the cursor is at the room's newest message).
    """
    seen = {int(i) for i in seen_ids}
    if not seen:
        return []
    if exclude_tokens is None:
        exclude_tokens = hidden_room_tokens_for_member(conn, user_id)
    sql = (
        "SELECT DISTINCT m.room_token AS room_token "
        + _CROSS_ROOM_FROM + _CROSS_ROOM_WHERE
        + "AND m.id IN (SELECT value FROM json_each(:seen)) "
    )
    if exclude_tokens:
        sql += "AND m.room_token NOT IN (SELECT value FROM json_each(:exclude)) "
    rows = conn.execute(sql, {
        "user": user_id,
        "seen": json.dumps(sorted(seen)),
        "exclude": json.dumps(sorted(exclude_tokens)),
    }).fetchall()

    results: list[dict] = []
    for token in sorted(row["room_token"] for row in rows):
        cursor = get_room_read_state(conn, token, "web", user_id)
        max_id = room_max_message_id(conn, token)
        unread = [
            int(r["id"]) for r in conn.execute(
                "SELECT id FROM messages "
                "WHERE room_token = ? AND id > ? AND id <= ? AND role != 'user' "
                f"AND {web_shows_row_sql('messages')} "
                "ORDER BY id",
                (token, cursor, max_id),
            ).fetchall()
        ]
        new = cursor
        all_seen = True
        for mid in unread:
            if mid not in seen:
                all_seen = False
                break
            new = mid
        if all_seen:
            new = max_id
        advanced = new > cursor
        if advanced:
            advance_room_read_state(conn, token, "web", new, user_id)
        last_read = get_room_read_state(conn, token, "web", user_id)
        results.append({
            "token": token,
            "last_read_message_id": last_read,
            "unread_count": count_unread_messages(conn, token, "web", user_id),
            "advanced": advanced,
            "fully_read": last_read >= max_id,
        })
    return results


def search_messages(
    conn: sqlite3.Connection,
    user_id: str,
    match: str,
    *,
    limit: int,
    offset: int,
    exclude_tokens: set[str] | frozenset[str],
) -> list[dict]:
    """Ranked transcript matches in the same room scope as the All pane."""
    from istota.lib.text_match import MARK_OPEN, markers_to_offsets

    sql = (
        _CROSS_ROOM_COLUMNS
        + ", snippet(messages_fts, 0, char(57344), char(57345), '…', 24) AS body_snippet "
        + ", snippet(messages_fts, 1, char(57344), char(57345), '…', 24) AS title_snippet "
        + ", (SELECT count(*) > 1 FROM room_members members "
        + "   WHERE members.room_token = m.room_token) AS shared "
        + _CROSS_ROOM_FROM
        + "JOIN messages_fts ON messages_fts.rowid = m.id "
        + _CROSS_ROOM_WHERE
        + "AND messages_fts MATCH :match "
    )
    if exclude_tokens:
        sql += "AND m.room_token NOT IN (SELECT value FROM json_each(:exclude)) "
    sql += "ORDER BY bm25(messages_fts, 1.0, 0.5), m.created_at DESC, m.id DESC LIMIT :limit OFFSET :offset"
    rows = conn.execute(sql, {
        "user": user_id, "match": match, "limit": limit, "offset": offset,
        "exclude": json.dumps(sorted(exclude_tokens)),
    }).fetchall()
    results = []
    for row in rows:
        hit = dict(row)
        body = hit.pop("body_snippet") or ""
        title = hit.pop("title_snippet") or ""
        marked = body if MARK_OPEN in body else title if MARK_OPEN in title else body
        hit["snippet"], hit["highlights"] = markers_to_offsets(marked)
        results.append(hit)
    return results


def mark_all_rooms_read(conn: sqlite3.Connection, user_id: str) -> int:
    """Advance the user's web read cursor to the newest message in every room
    they can see (same visibility as `list_member_rooms`). Returns the number
    of rooms whose cursor actually moved."""
    return len(mark_all_rooms_read_tokens(conn, user_id))


def mark_all_rooms_read_tokens(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """Same as `mark_all_rooms_read`, returning the tokens of the rooms whose
    cursor actually moved — the web→Talk read-sync push needs the identities,
    not just the count (only actually-advanced rooms get an NC call)."""
    moved: list[str] = []
    for room in list_member_rooms(conn, user_id):
        max_id = room_max_message_id(conn, room.token)
        if max_id > get_room_read_state(conn, room.token, "web", user_id):
            set_room_read_state(conn, room.token, "web", max_id, user_id)
            moved.append(room.token)
    return moved


def _migrate_unified_rooms(conn: sqlite3.Connection) -> None:
    """One-time fold of legacy stores into the unified room model.

    Markered (`unified_rooms_v1`) so the heavier backfills (web_chat_messages
    copy, distinct-Talk-token scan over `tasks`) run once. Each step is also
    structurally idempotent (INSERT OR IGNORE / marker), so a re-run before the
    marker is set is harmless. No-op on fresh installs (legacy tables empty or
    not yet created — wrapped in try/except)."""
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'unified_rooms_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return

    def _step(fn) -> bool:
        """Run one backfill step. A genuinely-absent legacy table ("no such
        table") is the fresh-install path and is benign — skip it and keep
        going. Any other OperationalError (disk I/O, locked, constraint) is a
        real mid-backfill failure: log it and signal abort so the completion
        marker is *not* written and the next boot retries the whole fold. Every
        step is structurally idempotent (INSERT OR IGNORE / NOT EXISTS), so a
        partial first run replays cleanly."""
        try:
            fn()
            return True
        except sqlite3.OperationalError as e:
            if "no such table" in str(e).lower():
                return True  # legacy table absent -> nothing to fold, not a failure
            logger.warning("unified_rooms migration step failed, will retry: %s", e)
            return False

    def _fold_web_rooms():
        # web_chat_rooms -> rooms (origin=web) + self-referential web binding.
        conn.execute(
            "INSERT OR IGNORE INTO rooms (token, user_id, name, origin, archived) "
            "SELECT token, user_id, name, 'web', archived FROM web_chat_rooms"
        )
        conn.execute(
            "INSERT OR IGNORE INTO room_bindings (room_token, surface, surface_ref) "
            "SELECT token, 'web', token FROM web_chat_rooms"
        )

    def _fold_talk_rooms():
        # Distinct Talk conversation_tokens -> rooms (origin=talk) + talk binding.
        # Only interactive Talk tasks; scheduled/briefing/etc tokens aren't rooms.
        conn.execute(
            "INSERT OR IGNORE INTO rooms (token, user_id, name, origin) "
            "SELECT conversation_token, user_id, NULL, 'talk' FROM tasks "
            "WHERE source_type = 'talk' AND conversation_token IS NOT NULL "
            "GROUP BY conversation_token"
        )
        conn.execute(
            "INSERT OR IGNORE INTO room_bindings (room_token, surface, surface_ref) "
            "SELECT token, 'talk', token FROM rooms WHERE origin = 'talk'"
        )

    def _fold_web_messages():
        # web_chat_messages -> messages (role=system, task_id NULL). Guarded so
        # this one-time copy isn't duplicated on the rare pre-marker re-run.
        conn.execute(
            "INSERT INTO messages "
            "(room_token, role, body, title, task_id, origin_surface, created_at) "
            "SELECT w.token, w.role, w.text, w.title, NULL, 'web', w.created_at "
            "FROM web_chat_messages w "
            "WHERE w.token IN (SELECT token FROM rooms) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM messages m "
            "  WHERE m.room_token = w.token AND m.origin_surface = 'web' "
            "    AND m.task_id IS NULL AND m.body = w.text "
            "    AND IFNULL(m.title,'') = IFNULL(w.title,'') "
            "    AND m.created_at = w.created_at"
            ")"
        )

    def _backfill_turns():
        # Backfill the canonical messages store (user+assistant turns) from
        # completed tasks for every registered room, so the unified history
        # reader has the historical backlog. Live writes (Stage 3/4) keep it
        # current going forward. Scheduled-job turns are normalized (assistant
        # post only, NO_ACTION ticks omitted) — see `_backfill_turns_for`.
        _backfill_turns_for(
            conn, "conversation_token IN (SELECT token FROM rooms)", (),
        )

    ok = True
    for step in (_fold_web_rooms, _fold_talk_rooms, _fold_web_messages, _backfill_turns):
        if not _step(step):
            ok = False
            break

    # Only mark the fold complete if every step succeeded. A swallowed
    # mid-backfill failure used to set the marker anyway, stranding a partially
    # populated `messages` store that never retried.
    if ok:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('unified_rooms_v1')"
        )


def _migrate_processed_emails_uidvalidity(conn: sqlite3.Connection) -> None:
    """Rebuild `processed_emails` so the dedupe key is (uidvalidity, email_id)
    rather than the bare IMAP UID (ISSUE-250).

    A UID identifies a message only within its folder's UIDVALIDITY. On the old
    key, a mailbox recreation or a server migration restarted numbering at 1
    and every new message matched an existing row: `is_email_processed` said
    yes, so the mail was dropped, and the insert that eventually ran raised
    IntegrityError. `UNIQUE` was declared inline on the column, which makes it
    an implicit index no `DROP INDEX` can reach, so widening it needs a table
    rebuild.

    Self-guarding on the live DDL, like `_migrate_web_chat_rooms_peruser`: a
    no-op on a fresh install (already composite) and on re-runs. Existing rows
    get `uidvalidity = 0`, the same "not reported" namespace a server that will
    not answer STATUS produces — so a deployment whose UIDVALIDITY is readable
    starts a fresh namespace on the next poll and re-ingests nothing, because
    the cursor starts from 0 and the rows it walks past are its own.
    """
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'processed_emails'"
        ).fetchone()
    except sqlite3.OperationalError:
        return
    sql = row[0] if row and row[0] else ""
    if not sql or "UNIQUE (uidvalidity, email_id)" in sql:
        return  # already migrated (or fresh install with the new DDL)
    # Explicitly transactional. SQLite makes DDL transactional, but Python's
    # legacy `isolation_level` only opens a transaction for DML — so left to
    # autocommit, a failure after the RENAME leaves no `processed_emails` at
    # all. `init_db` runs `schema.sql` immediately afterwards, whose
    # `CREATE TABLE IF NOT EXISTS` would then recreate it *empty*, the next run
    # would see the new DDL and no-op forever, and the first poll against an
    # empty ledger re-ingests every message in the mailbox as a fresh task.
    # A dropped dedupe ledger is a mail storm, so it gets a real rollback.
    #
    # Commit whatever the earlier migrations left open first (ISSUE-261).
    # `_run_migrations` runs every migration on one connection in Python's
    # legacy `isolation_level` mode, where a DML statement opens an implicit
    # transaction and holds it until someone commits — and a zero-row UPDATE
    # is enough. Two earlier migrations are DML (the `briefing_configs` output
    # backfill and the `knowledge_facts` dedupe, the latter unconditional on
    # any DB that has the table, which is every released one), so `BEGIN
    # IMMEDIATE` here raised "cannot start a transaction within a transaction"
    # on every upgraded DB. The rebuild rolled back and re-armed, so it failed
    # identically every time migrations ran, while the poller shipped in the
    # same commit queried a `uidvalidity` column that was therefore never
    # created: inbound email was dead. Nothing on the daemon or web startup
    # path runs framework migrations — only `istota init` and the auto-update
    # script do — so a service restart never cleared it either. Committing
    # also scopes the handler's ROLLBACK below to this rebuild's own work,
    # instead of discarding the earlier migrations'.
    if conn.in_transaction:
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Re-read the guard now that the write lock is held. The check above
        # ran under the inherited transaction's snapshot, and the commit that
        # followed dropped the lock — so a concurrent `istota init` (the
        # auto-update script runs one against a live daemon) could have
        # completed the rebuild in between. Acting on the stale answer would
        # rename the already-migrated table and re-copy it with `uidvalidity`
        # forced back to 0, and since adoption only runs on a folder's first
        # poll those rows would never be re-namespaced: the next poll would
        # re-ingest the whole mailbox.
        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'processed_emails'"
        ).fetchone()
        sql = row[0] if row and row[0] else ""
        if not sql or "UNIQUE (uidvalidity, email_id)" in sql:
            conn.execute("COMMIT")
            return
        conn.execute(
            "ALTER TABLE processed_emails RENAME TO _processed_emails_old"
        )
        conn.execute("""
            CREATE TABLE processed_emails (
                id INTEGER PRIMARY KEY,
                uidvalidity INTEGER NOT NULL DEFAULT 0,
                email_id TEXT NOT NULL,
                sender_email TEXT NOT NULL,
                subject TEXT,
                thread_id TEXT,
                message_id TEXT,
                "references" TEXT,
                user_id TEXT,
                task_id INTEGER,
                routing_method TEXT,
                processed_at TEXT DEFAULT (datetime('now')),
                recipients TEXT,
                host_asked INTEGER NOT NULL DEFAULT 0,
                in_reply_to TEXT,
                mail_meta TEXT,
                attachments_held INTEGER NOT NULL DEFAULT 0,
                answered_unknown INTEGER NOT NULL DEFAULT 0,
                recipient TEXT,
                recipient_source TEXT,
                stranger_run TEXT,
                no_run_reason TEXT,
                classifier_answer TEXT,
                released_by TEXT,
                UNIQUE (uidvalidity, email_id),
                FOREIGN KEY (task_id) REFERENCES tasks(id)
            )
        """)
        # Preserve ids: `get_email_for_task` and the conversation-history
        # readers join on task_id, but the row identity is worth keeping stable
        # for anything holding one.
        conn.execute("""
            INSERT INTO processed_emails
            (id, uidvalidity, email_id, sender_email, subject, thread_id,
             message_id, "references", user_id, task_id, routing_method,
             processed_at, recipients)
            SELECT id, 0, email_id, sender_email, subject, thread_id,
                   message_id, "references", user_id, task_id, routing_method,
                   processed_at, recipients
            FROM _processed_emails_old
        """)
        conn.execute("DROP TABLE _processed_emails_old")
        conn.execute("COMMIT")
    except sqlite3.Error as e:
        # `sqlite3.Error`, not just OperationalError: an IntegrityError or a
        # DatabaseError out of the INSERT…SELECT would otherwise escape and
        # abort `init_db` outright, leaving the renamed table behind.
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        logger.warning(
            "processed_emails uidvalidity rebuild failed and was rolled back; "
            "the ledger is unchanged and the rebuild will be retried: %s", e,
        )


def _migrate_web_chat_rooms_peruser(conn: sqlite3.Connection) -> None:
    """Rebuild `web_chat_rooms` so `token` is unique per (user, token) rather
    than globally (ISSUE-134), letting every participant of a shared Talk room
    hold their own handle. Self-guarding: inspects the live table DDL and only
    rebuilds the legacy single-token-UNIQUE shape, so it's a no-op on fresh
    installs (already composite) and on re-runs."""
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'web_chat_rooms'"
        ).fetchone()
    except sqlite3.OperationalError:
        return
    sql = row[0] if row and row[0] else ""
    if not sql or "UNIQUE (user_id, token)" in sql:
        return  # already migrated (or fresh install with the new DDL)
    try:
        conn.execute("ALTER TABLE web_chat_rooms RENAME TO _web_chat_rooms_old")
        conn.execute("""
            CREATE TABLE web_chat_rooms (
                id          INTEGER PRIMARY KEY,
                user_id     TEXT NOT NULL,
                token       TEXT NOT NULL,
                name        TEXT NOT NULL,
                archived    INTEGER NOT NULL DEFAULT 0,
                color       TEXT NOT NULL DEFAULT '',
                listed      INTEGER NOT NULL DEFAULT 0,
                push_notifications TEXT NOT NULL DEFAULT 'default',
                created_at  TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at  TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE (user_id, token)
            )
        """)
        # Preserve ids so any in-flight frontend room id stays valid.
        #
        # `color` (ISSUE-433) is in the CREATE above because this rebuild runs
        # *after* the ALTER that adds it, so omitting it would drop the column
        # again on exactly the legacy-shape database this function exists for.
        # It is carried in the INSERT only when the old table actually has it,
        # rather than being named unconditionally or left to its default:
        # naming it unconditionally makes the statement depend on a shape this
        # function cannot assume, and the failure arm below merely warns, so a
        # raise here would strand every row in `_web_chat_rooms_old`. Leaving
        # it to the default silently resets every colour on one narrow path —
        # the ALTER succeeds, this rebuild fails and only warns, the deployment
        # runs and colours are set against the legacy-shaped table, and the
        # next boot's successful rebuild drops them. Asking the table closes
        # that without assuming anything.
        old_cols = {
            r[1] for r in conn.execute("PRAGMA table_info(_web_chat_rooms_old)")
        }
        carried = ["id", "user_id", "token", "name", "archived",
                   "created_at", "updated_at"]
        # `listed` for the same reason, and on the same old-table test.
        for optional in ("color", "listed", "push_notifications"):
            if optional in old_cols:
                carried.append(optional)
        cols = ", ".join(carried)  # code-owned literals, never user input
        conn.execute(
            f"INSERT INTO web_chat_rooms ({cols}) "
            f"SELECT {cols} FROM _web_chat_rooms_old"
        )
        conn.execute("DROP TABLE _web_chat_rooms_old")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_chat_rooms_user "
            "ON web_chat_rooms (user_id, archived, id)"
        )
    except sqlite3.OperationalError as e:
        logger.warning("web_chat_rooms per-user rebuild failed: %s", e)


def _migrate_room_read_state_peruser(conn: sqlite3.Connection) -> None:
    """Add `user_id` to `room_read_state`'s key (ISSUE-134) so an unread cursor
    is per participant. Read cursors are ephemeral and there are no readers yet,
    so the legacy table is dropped and recreated rather than backfilled.
    Self-guarding on the DDL; no-op once `user_id` is present."""
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'room_read_state'"
        ).fetchone()
    except sqlite3.OperationalError:
        return
    sql = row[0] if row and row[0] else ""
    if not sql or "user_id" in sql:
        return
    try:
        conn.execute("DROP TABLE room_read_state")
        conn.execute("""
            CREATE TABLE room_read_state (
                room_token  TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
                surface     TEXT NOT NULL,
                user_id     TEXT NOT NULL DEFAULT '',
                last_read_message_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (room_token, surface, user_id)
            )
        """)
    except sqlite3.OperationalError as e:
        logger.warning("room_read_state per-user rebuild failed: %s", e)


def _migrate_drop_retired_vault_table(conn: sqlite3.Connection) -> None:
    """Drop the retired per-user vault selection table.

    It held a path and a list of services the file owned. Both are gone: what a
    user sets is a filename in the reserved `_vault_file` KV namespace, and what
    an operator sets is `[users.<id>] vault_path` in `config.toml`. A vault owns
    no typed service any more, so there is nothing for the second column to
    mean and nothing to migrate the first one into — a stored path was a path
    into the user's workspace, and the folder resolver takes a *name* out of
    one directory, which is not the same value expressed differently.

    **One way, with no rollback path**, which is what "no compatibility shims"
    means here: a checkout rolled back past this recreates an empty table from
    `schema.sql`'s older copy and reads it as "nothing configured", which is
    the same state every user is in by default.

    The table is named **once** in this file, in the statement below, and
    `tests/test_vault_removal.py` requires exactly that: the drift guard that
    sweeps the rest of the tree for the name exempts this file by name and then
    asserts the one occurrence is this `DROP TABLE`. So the function and the log
    line are spelled around it rather than after it.

    `IF EXISTS` rather than a marker, and it runs on every `init_db`: the
    statement is idempotent by construction, so a marker would be a row to
    maintain for a DDL that costs nothing when there is nothing to drop. The
    one *other* thing a marker buys — knowing a failed run needs retrying — is
    covered by the same thing, since the next boot tries again.
    """
    try:
        conn.execute("DROP TABLE IF EXISTS user_vault_config")
    except sqlite3.OperationalError as e:
        # Swallowed on the same rule as its neighbours: a migration that cannot
        # run must not stop a daemon booting, and a table left standing is
        # inert rather than harmful — nothing in the tree reads it.
        logger.warning("retired vault table drop failed: %s", e)


def _migrate_relay_blocks(conn: sqlite3.Connection) -> None:
    """Replace relay grants with blocks (ISSUE-566).

    Asking another user of the installation no longer needs their grant, so an
    active grant carries nothing forward. A revoked one was the recipient's
    explicit "no", and becomes a block rather than being dropped with the rest.
    Copy and drop share one transaction, so a failure leaves the old table for
    the next boot to retry instead of losing a revocation. One way: a checkout
    rolled back past this recreates an empty grant table and refuses every ask
    until someone allows again.
    """
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS relay_blocks (
            recipient_user_id TEXT NOT NULL,
            asker_user_id TEXT NOT NULL,
            blocked_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (recipient_user_id, asker_user_id),
            CHECK (recipient_user_id != asker_user_id)
        )""")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='relay_permissions'",
        ).fetchone() is None:
            return
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT OR IGNORE INTO relay_blocks (recipient_user_id,asker_user_id,blocked_at) "
                "SELECT recipient_user_id,asker_user_id,revoked_at FROM relay_permissions "
                "WHERE revoked_at IS NOT NULL AND recipient_user_id != asker_user_id"
            )
            conn.execute("DROP TABLE relay_permissions")
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    except sqlite3.OperationalError as e:
        logger.warning("relay grant migration failed: %s", e)


# The rebuilt `message_relays`. A copy of schema.sql's, because this runs before
# schema.sql; `tests/test_whatsapp_requests.py` holds the two equal.
_MESSAGE_RELAYS_DDL = """CREATE TABLE message_relays_rebuild (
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
    destination TEXT,
    question_message_id INTEGER,
    question_talk_id INTEGER,
    approval TEXT CHECK (approval IN ('user','clean_turn')),
    CHECK (asker_user_id != recipient_user_id)
)"""

_MESSAGE_RELAYS_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_message_relay_open_pair "
    "ON message_relays(asker_user_id, recipient_user_id) "
    "WHERE state IN ('held','queued','sending','waiting','uncertain')",
    "CREATE INDEX IF NOT EXISTS idx_message_relay_expiry ON message_relays(state, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_message_relay_return ON message_relays(return_state, answered_at)",
    "CREATE INDEX IF NOT EXISTS idx_message_relay_question_talk ON message_relays(question_talk_id)",
)

# Columns every pre-rebuild table has, copied across by name.
_MESSAGE_RELAYS_CARRIED = (
    "id", "asker_user_id", "recipient_user_id", "surface", "request_id",
    "question", "asker_display", "origin", "audience", "provider",
    "binding_fingerprint", "state", "created_at", "approved_at", "expires_at",
    "answered_at", "closed_at", "inbound_answer_id", "answer_text",
    "recipient_task_id", "return_state", "return_reference",
    "return_claimed_at", "return_message_id", "return_error",
    "content_expires_at", "content_cleared_at",
)

_MESSAGE_RELAYS_ADDED = {
    "destination": "TEXT",
    "question_message_id": "INTEGER",
    "question_talk_id": "INTEGER",
    "approval": "TEXT CHECK (approval IN ('user','clean_turn'))",
}


def _migrate_message_relays_surfaces(conn: sqlite3.Connection) -> None:
    """Widen `message_relays` to room and SMS questions.

    SQLite cannot alter a CHECK, so the table is rebuilt by its documented
    procedure: foreign keys off, create, copy, drop, rename, indexes back, and
    a `foreign_key_check` before commit, all in one transaction. A failure or a
    violation rolls back and leaves the old table for the next boot. Existing
    rows are WhatsApp questions; one the asker approved records `approval =
    'user'`, and one never approved has none.

    `legacy_alter_table` is on for the rename: the `whatsapp_request_task_deleted`
    trigger on `tasks` names `message_relays`, which does not exist between the
    drop and the rename, and the modern rename re-parses every trigger and
    refuses on that. The trigger text needs no rewrite, since the name it uses
    is the name the table ends with.

    Idempotent on the table's own SQL: only the old single-surface CHECK
    triggers a rebuild, so a fresh install (no table yet) and a rebuilt one
    both pass through.

    The new columns are added by `_add_columns` first, so a refused or failed
    rebuild still leaves every column schema.sql's indexes name: boot goes on,
    and only a room or SMS row is refused, by the CHECK still standing.
    """
    _add_columns(conn, "message_relays", _MESSAGE_RELAYS_ADDED)
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='message_relays'"
        ).fetchone()
        if row is None or not re.search(r"surface\s*=\s*'whatsapp'", row[0] or ""):
            return
        conn.commit()
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DROP TABLE IF EXISTS message_relays_rebuild")
                conn.execute(_MESSAGE_RELAYS_DDL)
                cols = ",".join(_MESSAGE_RELAYS_CARRIED)
                conn.execute(
                    f"INSERT INTO message_relays_rebuild ({cols},destination,"
                    "question_message_id,question_talk_id,approval) "
                    f"SELECT {cols},COALESCE(destination,json_object('kind','whatsapp')),"
                    "question_message_id,question_talk_id,"
                    "COALESCE(approval,CASE WHEN approved_at IS NOT NULL THEN 'user' END) "
                    "FROM message_relays"
                )
                conn.execute("DROP TABLE message_relays")
                conn.execute("ALTER TABLE message_relays_rebuild RENAME TO message_relays")
                for statement in _MESSAGE_RELAYS_INDEXES:
                    conn.execute(statement)
                violations = conn.execute("PRAGMA foreign_key_check(message_relays)").fetchall()
                if violations:
                    raise sqlite3.IntegrityError(
                        f"{len(violations)} foreign key violation(s) in message_relays"
                    )
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
        finally:
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    except sqlite3.Error as e:
        logger.warning("message_relays rebuild failed, will retry: %s", e)


# The rebuilt `whatsapp_skill_requests`. A copy of schema.sql's, because this
# runs before schema.sql; `tests/test_whatsapp_requests.py` holds the two equal.
_SKILL_REQUESTS_DDL = """CREATE TABLE whatsapp_skill_requests_rebuild (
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
    origin TEXT,
    destination TEXT,
    UNIQUE (requester_user_id, origin_task_id, request_key)
)"""

_SKILL_REQUESTS_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_whatsapp_request_held_task "
    "ON whatsapp_skill_requests(origin_task_id) WHERE state = 'held'",
    "CREATE INDEX IF NOT EXISTS idx_whatsapp_request_queue "
    "ON whatsapp_skill_requests(state, queue_deadline)",
)


def _migrate_skill_request_room_kinds(conn: sqlite3.Connection) -> None:
    """Widen `whatsapp_skill_requests` to the room kinds (multiplayer D16).

    `side_whisper` and `room_post` ride the relay request table rather than a
    second hold table, so its `kind` CHECK is rebuilt by the procedure
    `_migrate_message_relays_surfaces` documents: foreign keys off,
    `legacy_alter_table` on for the rename (the `whatsapp_request_task_deleted`
    trigger and `message_relays`' foreign key both name this table), create,
    copy, drop, rename, indexes back, and a `foreign_key_check` of this table
    before commit. A failure rolls back and the next boot retries.

    The two new columns are added first, so a refused rebuild still leaves
    every column the code reads; only a row of a new kind is refused, by the
    CHECK still standing. Idempotent on the table's own SQL.
    """
    _add_columns(conn, "whatsapp_skill_requests", {"origin": "TEXT", "destination": "TEXT"})
    _rebuild_skill_request_kinds(conn, "room_post")


def _migrate_skill_request_purchase_kind(conn: sqlite3.Connection) -> None:
    """Admit purchase holds and their terminal approved state."""
    _rebuild_skill_request_kinds(conn, "purchase")


def _rebuild_skill_request_kinds(conn: sqlite3.Connection, kind: str) -> None:
    try:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='whatsapp_skill_requests'"
        ).fetchone()
        if row is None or kind in (row[0] or ""):
            return
        cols = [r[1] for r in conn.execute("PRAGMA table_info(whatsapp_skill_requests)")]
        attached = [r[0] for r in conn.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='whatsapp_skill_requests' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
        )]
        conn.commit()
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("DROP TABLE IF EXISTS whatsapp_skill_requests_rebuild")
                conn.execute(_SKILL_REQUESTS_DDL)
                listed = ",".join(cols)
                conn.execute(
                    f"INSERT INTO whatsapp_skill_requests_rebuild ({listed}) "
                    f"SELECT {listed} FROM whatsapp_skill_requests"
                )
                conn.execute("DROP TABLE whatsapp_skill_requests")
                conn.execute(
                    "ALTER TABLE whatsapp_skill_requests_rebuild "
                    "RENAME TO whatsapp_skill_requests"
                )
                for statement in attached:
                    conn.execute(statement)
                for statement in _SKILL_REQUESTS_INDEXES:
                    conn.execute(statement)
                violations = conn.execute(
                    "PRAGMA foreign_key_check(whatsapp_skill_requests)"
                ).fetchall()
                if violations:
                    raise sqlite3.IntegrityError(
                        f"{len(violations)} foreign key violation(s) in "
                        "whatsapp_skill_requests"
                    )
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
        finally:
            conn.execute("PRAGMA legacy_alter_table=OFF")
            conn.execute(f"PRAGMA foreign_keys={'ON' if foreign_keys else 'OFF'}")
    except sqlite3.Error as e:
        logger.warning("whatsapp_skill_requests rebuild failed, will retry: %s", e)


# The rebuilt `network_requests`. A copy of schema.sql's, because this runs before
# schema.sql; `tests/test_network_requests.py` holds an upgraded table to a fresh one.
_NETWORK_REQUESTS_DDL = """CREATE TABLE network_requests_rebuild (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    host TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_via TEXT NOT NULL CHECK (created_via IN ('chat', 'web', 'admin')),
    task_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'withdrawn', 'revoked')),
    note TEXT NOT NULL DEFAULT '',
    decided_by TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
)"""


def _migrate_network_requests_admin(conn: sqlite3.Connection) -> None:
    """Admit `created_via = 'admin'`: a site an admin allowed a user who had not asked.

    By the procedure of `_migrate_secret_links_checks`, and like that table nothing
    references this one. The id counter is carried over too, since a notification names a
    request by its id and the newest row may have been deleted.
    """
    def current() -> bool:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='network_requests'"
        ).fetchone()
        return row is None or "'admin'" in (row[0] or "")

    try:
        if current():
            return
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if current():
                conn.rollback()
                return
            cols = ",".join(r[1] for r in conn.execute("PRAGMA table_info(network_requests)"))
            indexes = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name='network_requests' "
                "AND type='index' AND sql IS NOT NULL"
            )]
            conn.execute("DROP TABLE IF EXISTS network_requests_rebuild")
            conn.execute(_NETWORK_REQUESTS_DDL)
            conn.execute(
                f"INSERT INTO network_requests_rebuild ({cols}) SELECT {cols} FROM network_requests"
            )
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'network_requests_rebuild'")
            conn.execute(
                "INSERT INTO sqlite_sequence (name, seq) SELECT 'network_requests_rebuild', seq "
                "FROM sqlite_sequence WHERE name = 'network_requests'"
            )
            conn.execute("DROP TABLE network_requests")
            conn.execute("ALTER TABLE network_requests_rebuild RENAME TO network_requests")
            for statement in indexes:
                conn.execute(statement)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    except sqlite3.Error as e:
        logger.warning("network_requests rebuild failed, will retry: %s", e)


# The rebuilt `secret_links`. A copy of schema.sql's, because this runs before
# schema.sql; `tests/test_secret_links.py` holds an upgraded table to a fresh one.
_SECRET_LINKS_DDL = """CREATE TABLE secret_links_rebuild (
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
)"""


def _migrate_secret_links_checks(conn: sqlite3.Connection) -> None:
    """Bring the `secret_links` CHECKs up to schema.sql's.

    Admits the `consent_started` outcome a Google link is spent with (#1000),
    the `draft_review` intent with its `sent` and `discarded` outcomes
    (#1316), the `job_approval` intent with its `approved` and `denied`
    outcomes (#1336), and the relic intents with `allowed` and `shared`. A
    table from before any of them is rebuilt once, to all.

    A CHECK cannot be altered, so the table is rebuilt: create, copy, drop,
    rename, indexes back, in one transaction. Nothing references the table
    by foreign key or trigger. Existing `connected` rows stay as they are:
    they may be consents that never finished, and nothing now can tell.
    A failure rolls back and the next boot retries. Idempotent on the
    table's own SQL, which is read again under the write lock: the web and the
    daemon start together, and the second one must not rebuild the first's.
    """
    def current() -> bool:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='secret_links'"
        ).fetchone()
        return row is None or "'relic_device'" in (row[0] or "")

    try:
        if current():
            return
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if current():
                conn.rollback()
                return
            cols = ",".join(r[1] for r in conn.execute("PRAGMA table_info(secret_links)"))
            indexes = [r[0] for r in conn.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name='secret_links' "
                "AND type='index' AND sql IS NOT NULL"
            )]
            conn.execute("DROP TABLE IF EXISTS secret_links_rebuild")
            conn.execute(_SECRET_LINKS_DDL)
            conn.execute(
                f"INSERT INTO secret_links_rebuild ({cols}) SELECT {cols} FROM secret_links"
            )
            conn.execute("DROP TABLE secret_links")
            conn.execute("ALTER TABLE secret_links_rebuild RENAME TO secret_links")
            for statement in indexes:
                conn.execute(statement)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    except sqlite3.Error as e:
        logger.warning("secret_links rebuild failed, will retry: %s", e)


def _migrate_room_members(conn: sqlite3.Connection) -> None:
    """Backfill `room_members` for existing deploys (ISSUE-134). Folds in every
    participant of every registered room so a shared Talk room surfaces for all
    of them, not just the arbitrary `rooms.user_id` the unified-rooms fold picked.

    Markered (`room_members_v1`); each insert is `OR IGNORE` so a pre-marker
    re-run is harmless. Sources: the registry owner, every web handle's user, and
    every distinct Talk-task sender for a token that is a room."""
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'room_members_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return

    # `rooms` / `web_chat_rooms` always exist by now (created in init_db's CREATE
    # block before migrations run), so a failure on those is a real error and
    # must NOT mark the migration done. `tasks`, however, is created by schema.sql
    # which runs *after* migrations on a fresh install — its absence is the
    # benign fresh-install case (nothing to backfill), tolerated like
    # `_migrate_unified_rooms._step` does. Mirrors that per-step contract.
    try:
        # The registry owner is always a member.
        conn.execute(
            "INSERT OR IGNORE INTO room_members (room_token, user_id) "
            "SELECT token, user_id FROM rooms"
        )
        # Every web handle's owner (covers web-origin rooms + any prior handle).
        conn.execute(
            "INSERT OR IGNORE INTO room_members (room_token, user_id) "
            "SELECT token, user_id FROM web_chat_rooms "
            "WHERE token IN (SELECT token FROM rooms)"
        )
    except sqlite3.OperationalError as e:
        logger.warning("room_members backfill failed, will retry: %s", e)
        return  # leave the marker unset so the next boot retries

    try:
        # Every distinct human who sent an interactive Talk turn into the room.
        conn.execute(
            "INSERT OR IGNORE INTO room_members (room_token, user_id) "
            "SELECT conversation_token, user_id FROM tasks "
            "WHERE source_type = 'talk' AND conversation_token IS NOT NULL "
            "AND conversation_token IN (SELECT token FROM rooms) "
            "GROUP BY conversation_token, user_id"
        )
    except sqlite3.OperationalError as e:
        if "no such table" not in str(e).lower():
            logger.warning("room_members talk backfill failed, will retry: %s", e)
            return
        # `tasks` absent → fresh install, nothing to fold; fall through and mark.

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('room_members_v1')"
    )


def _migrate_default_room(conn: sqlite3.Connection) -> None:
    """Pin every existing profile to the room its heuristic answers today, so
    ISSUE-477's setting changes nothing on upgrade.

    Leaving the column empty and letting the heuristic keep answering would be
    quieter now and worse later: the first time a user archives their `general`,
    delivery moves to whatever handle was minted next, silently — which is the
    ISSUE-473 complaint arriving again through the setting meant to end it.

    **A room with a `talk` binding is never backfilled, and that is the whole
    reason this is not a one-line UPDATE.** The value computed here is the *web*
    heuristic's answer, and the setting answers for both surfaces: pinning a
    Talk-bound room would insert it into `resolve_conversation_token`'s ladder
    above the briefing token and the auto-DM, so a user whose Talk alerts land
    in a briefing conversation today would find them somewhere else after an
    upgrade. That is precisely what this migration exists to prevent, arriving
    through the migration itself. It cannot be decided more finely from here:
    briefings live in TOML and this runs inside `init_db`, which has no
    `Config`. So it freezes what it can prove — the web guess — and declines to
    make a Talk decision it cannot check. Those accounts keep '' and both
    surfaces keep behaving exactly as they did; the control is there to choose.

    Markered (`default_room_v1`) rather than "backfill any empty column", and
    that distinction is the point: '' is a real value a user can choose, so a
    re-run must not re-pin a setting somebody deliberately cleared. One gap
    survives, knowingly: the marker is written after the loop, so a user who
    clears the setting between a failed boot and its retry is re-pinned. A
    per-user sentinel would close it and is not worth a second column for one
    boot's window.

    Accounts with no qualifying room stay empty and keep the provisioning path —
    `ensure_default_web_chat_room` still mints them a `general` on first
    delivery, which is what they got before this column existed.

    The loop is O(users x rooms) reads inside `init_db`'s single upgrade
    transaction, which the auto-update cron runs against a live daemon. Fine at
    this scale and worth knowing before anything expensive is added to
    `default_web_room`.
    """
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'default_room_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return

    try:
        user_ids = [
            r["user_id"] for r in conn.execute("SELECT user_id FROM user_profiles")
        ]
        for user_id in user_ids:
            room = default_web_room(conn, user_id)
            if room is None:
                continue
            if get_room_binding(conn, room.token, "talk") is not None:
                continue  # would move this user's Talk delivery — see above
            conn.execute(
                "UPDATE user_profiles SET default_room = ? "
                "WHERE user_id = ? AND default_room = ''",
                (room.token, user_id),
            )
    except sqlite3.OperationalError as e:
        # Scoped to the one table whose absence means "fresh install"
        # (schema.sql runs after the migrations), rather than to "no such table"
        # at large: the loop below touches six others, and marking the migration
        # done because one of *those* is missing — a half-restored snapshot, or
        # an earlier migration that failed on the same boot — would leave every
        # profile '' forever, which is the silent drift this exists to prevent.
        if "user_profiles" not in str(e).lower():
            logger.warning("default_room backfill failed, will retry: %s", e)
            return  # leave the marker unset so the next boot retries
        # Fresh install: no pre-existing rows to protect, so the backfill is
        # done by definition. Same per-step contract as `_migrate_room_members`'
        # `tasks` branch.

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('default_room_v1')"
    )


def _migrate_departed_room_members(conn: sqlite3.Connection) -> None:
    """Take out of WhatsApp group rooms the people who left before #1058.

    The roster used the per-user hide for a member who left, so their web
    handle survived (and a member who had hidden the room first kept handle and
    dismissal). A WhatsApp roster comes from the group itself, so a user whose
    every `whatsapp` participant row in a room has left has left the group:
    their membership and handle go (`drop_web_room_member`). Talk is not
    handled here: its participant rows can show a stale departure, so its
    roster sync decides against a freshly fetched roster instead
    (`_drop_departed_talk_members`), which also catches the earlier cases.

    Then any handle left with no roster entry (`_on_room_roster`, not the
    access check, which also refuses an archived group or a disabled identity)
    and no dismissal: a hide always writes a dismissal, and every other way
    out deletes the handle. Once, under `departed_room_members_v1`.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'departed_room_members_v1'"
        ).fetchone():
            return
    except sqlite3.OperationalError:
        return

    try:
        departed = conn.execute(
            "SELECT DISTINCT p.room_token, p.user_id FROM room_participants p "
            "JOIN room_bindings b ON b.room_token = p.room_token AND b.surface = 'whatsapp' "
            "WHERE p.surface = 'whatsapp' AND p.user_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM room_participants q WHERE q.room_token = p.room_token "
            "  AND q.surface = 'whatsapp' AND q.user_id = p.user_id AND q.left_at IS NULL)"
        ).fetchall()
        for row in departed:
            if get_room(conn, row["room_token"]) is None:
                continue
            if _whatsapp_former_host(conn, row["room_token"], row["user_id"]):
                continue
            drop_web_room_member(conn, row["room_token"], row["user_id"])

        for handle in conn.execute("SELECT id, user_id, token FROM web_chat_rooms").fetchall():
            token = _canonical_room_token(conn, handle["token"], cross_surface=False)
            if get_room(conn, token) is None:
                continue
            if _on_room_roster(conn, token, handle["user_id"]):
                continue
            if is_room_dismissed(conn, token, handle["user_id"]):
                continue
            conn.execute("DELETE FROM web_chat_rooms WHERE id = ?", (handle["id"],))
    except sqlite3.OperationalError as e:
        missing = str(e).lower()
        if "no such table" not in missing or not any(
            table in missing
            for table in ("room_members", "room_participants", "room_bindings", "web_chat_rooms")
        ):
            logger.warning("departed room member cleanup failed, will retry: %s", e)
            return
        # Fresh install: nobody has left anything yet.

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('departed_room_members_v1')"
    )


def _migrate_hidden_room_members(conn: sqlite3.Connection) -> None:
    """Give back the membership that hiding a Talk-backed room used to take.

    Hiding keeps membership (`dismiss_room`); an earlier hide left only the
    dismissal and the handle. Restored where all of this holds:

    - they hold a handle, which every way out of a room deletes
      (`drop_web_room_member`);
    - they dismissed the room, or are a member again: un-hiding gave back the
      member row and not the presence;
    - the room is Talk-backed, since no other hide touched membership;
    - the record does not say they left: they have no Talk or WhatsApp row that
      is only a past one;
    - the record says how they were in it: present on the surface the room began
      on, or, for a room made in web, its creator, on record there, or present
      on Talk. A Talk row counts once a roster has been read for the room; until
      then it only says they once wrote there. Without any of these nothing
      tells a hidden member from one who left before rosters were recorded, so
      that hide stays as it was;
    - a group-owned room's group still admits them.

    The dismissal stays, so the room does not come back to their list. The
    presence is a new row and the old one keeps its `left_at`, which
    `_audience_stays` reads. After `_migrate_departed_room_members`. Once, under
    `hidden_room_members_v1`.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'hidden_room_members_v1'"
        ).fetchone():
            return
        handles = conn.execute(
            "SELECT user_id, token FROM web_chat_rooms ORDER BY id"
        ).fetchall()
    except sqlite3.OperationalError:
        return

    try:
        for handle in handles:
            user_id = handle["user_id"]
            token = _canonical_room_token(conn, handle["token"], cross_surface=False)
            room = get_room(conn, token)
            if room is None:
                continue
            # Asked of a group's room only: the query reads tables schema.sql
            # adds after the migrations on an older database.
            if is_group_owned_room(room) and not group_room_admits(conn, token, user_id):
                continue
            if room.origin != "talk" and get_room_binding(conn, token, "talk") is None:
                continue
            member = _on_room_roster(conn, token, user_id)
            if not member and not is_room_dismissed(conn, token, user_id):
                continue
            # Surface -> whether they are present on it now.
            on: dict[str, bool] = {
                row["surface"]: bool(row["present"]) for row in conn.execute(
                    "SELECT surface, SUM(left_at IS NULL) AS present "
                    "FROM room_participants WHERE room_token = ? AND user_id = ? "
                    "GROUP BY surface", (token, user_id),
                )
            }
            rosters = [on[s] for s in ("talk", "whatsapp") if s in on]
            if not all(rosters):
                continue
            if not member:
                if "talk" in on and audience_baseline_pending(conn, token, "talk"):
                    continue
                if room.origin in ("talk", "whatsapp"):
                    known = on.get(room.origin)
                else:
                    known = room.user_id == user_id or "web" in on or on.get("talk")
                if not known:
                    continue
                add_room_member(
                    conn, token, user_id, acknowledged=True, keep_archived=True)
                # Rosters synced since the hide recorded a non-member as a guest.
                conn.execute(
                    "UPDATE room_participants SET kind = 'principal' "
                    "WHERE room_token = ? AND user_id = ? AND kind = 'guest' "
                    "AND left_at IS NULL", (token, user_id),
                )
            if on.get("web") is False:
                upsert_room_participant(
                    conn, room_token=token, surface="web", surface_ref=user_id,
                    kind="principal", user_id=user_id, acknowledged=True,
                )
    except sqlite3.OperationalError as e:
        logger.warning("hidden room member restore failed, will retry: %s", e)
        return

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('hidden_room_members_v1')"
    )


def _migrate_archived_rooms_per_user(conn: sqlite3.Connection) -> None:
    """Turn a creator's archive of a web room into their own, and nobody else's.

    Archiving a web room one had made used to set `rooms.archived`, which took
    it from every member. That flag means the room is dead on its surface, and
    nothing else set it on a web room outside WhatsApp, so there it becomes the
    creator's dismissal and is cleared. Then each handle's `archived` is set
    from its person's dismissal, since the two were not written together.

    After `_migrate_hidden_room_members`, which reads dismissals. Once, under
    `archived_rooms_per_user_v1`; both halves can be repeated after a failure.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'archived_rooms_per_user_v1'"
        ).fetchone():
            return
    except sqlite3.OperationalError:
        return

    try:
        rooms = conn.execute(
            "SELECT r.token, r.user_id FROM rooms r "
            "WHERE r.origin = 'web' AND r.archived = 1 "
            "AND NOT EXISTS (SELECT 1 FROM room_bindings b "
            "  WHERE b.room_token = r.token AND b.surface = 'whatsapp')"
        ).fetchall()
        for room in rooms:
            if _on_room_roster(conn, room["token"], room["user_id"]):
                dismiss_room(conn, room["token"], room["user_id"])
            set_room_archived(conn, room["token"], False)

        handles = 0
        for handle in conn.execute(
            "SELECT id, user_id, token, archived FROM web_chat_rooms"
        ).fetchall():
            archived = is_room_dismissed(conn, handle["token"], handle["user_id"])
            if bool(handle["archived"]) != archived:
                conn.execute(
                    "UPDATE web_chat_rooms SET archived = ? WHERE id = ?",
                    (int(archived), handle["id"]),
                )
                handles += 1
    except sqlite3.OperationalError as e:
        logger.warning("archived rooms per person migration failed, will retry: %s", e)
        return

    if rooms or handles:
        logger.warning(
            "archived rooms are now per person: %d room(s) archived for their creator "
            "alone, %d web handle(s) corrected", len(rooms), handles,
        )
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('archived_rooms_per_user_v1')"
    )


def _migrate_assignment_home_room(conn: sqlite3.Connection) -> None:
    """Give each activated assignment the room its activation was approved in.

    The room "Open in chat" used to resolve at view time: the `origin` of the
    newest `approved` activation request. For every non-draft assignment with
    no `home_room`, that token, followed through `room_token_migration`, is
    written when a `rooms` row exists. No privacy check here: every post
    re-checks the room. Once, under `assignment_home_room_v1`; a failure logs
    and leaves the marker unset, so the next start tries again.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'assignment_home_room_v1'"
        ).fetchone():
            return
    except sqlite3.OperationalError:
        return

    has_assignments = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'assignments'"
    ).fetchone()
    if has_assignments:
        try:
            pending = conn.execute(
                "SELECT id, user_id FROM assignments WHERE home_room IS NULL AND state != 'draft'"
            ).fetchall()
            for assignment in pending:
                row = conn.execute(
                    "SELECT origin FROM whatsapp_skill_requests"
                    " WHERE kind = 'assignment_activation' AND requester_user_id = ?"
                    " AND state = 'approved' AND json_extract(destination, '$.assignment_id') = ?"
                    " ORDER BY approved_at DESC, rowid DESC LIMIT 1",
                    (assignment["user_id"], assignment["id"]),
                ).fetchone()
                if row is None:
                    continue
                try:
                    origin = json.loads(row["origin"] or "{}")
                except ValueError:
                    continue
                token = origin.get("room_token") if isinstance(origin, dict) else None
                if not isinstance(token, str) or not token:
                    continue
                # The origin's own surface finds a Talk ref by its binding,
                # as the view-time lookup this replaced did.
                surface = origin.get("surface")
                token = _canonical_room_token(
                    conn, token, surface=surface if isinstance(surface, str) else "",
                    cross_surface=False,
                )
                if get_room(conn, token) is None:
                    continue
                conn.execute(
                    "UPDATE assignments SET home_room = ? WHERE id = ? AND home_room IS NULL",
                    (token, assignment["id"]),
                )
        except sqlite3.OperationalError as e:
            logger.warning("assignment home room backfill failed, will retry: %s", e)
            return
    # No assignments table: a fresh install, created by schema.sql with no rows.

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('assignment_home_room_v1')"
    )


def _migrate_task_completed_at(conn: sqlite3.Connection) -> None:
    """Give a terminal task stranded with no `completed_at` the migration time.

    Cancels, expired confirmations and claim-time failures were written without
    it, and `cleanup_old_tasks` never matches a NULL, so those rows were kept
    forever (ISSUE-1171). The migration time, not `updated_at`, so they age out
    on the normal retention schedule from the upgrade rather than all at once
    on the next cleanup. Sets only NULLs and deletes nothing. Once, under
    `task_completed_at_v1`.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'task_completed_at_v1'"
        ).fetchone():
            return
    except sqlite3.OperationalError:
        return

    has_tasks = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tasks'"
    ).fetchone()
    if has_tasks:
        conn.execute(
            "UPDATE tasks SET completed_at = datetime('now') "
            "WHERE completed_at IS NULL AND status IN ('completed', 'failed', 'cancelled')"
        )
    # No tasks table: a fresh install, created by schema.sql with no rows.

    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('task_completed_at_v1')"
    )


def _whatsapp_former_host(conn: sqlite3.Connection, room_token: str, user_id: str) -> bool:
    """A D14 room keeps its host's membership: the host left, the room archived."""
    room = get_room(conn, room_token)
    return bool(room is not None and room.archived and _on_room_roster(conn, room_token, user_id)
                and room.user_id == user_id)


def _migrate_scheduled_transcript_cleanup(conn: sqlite3.Connection) -> None:
    """Repair scheduled-job rows the earlier blanket backfill folded into the
    canonical `messages` store verbatim (ISSUE-133 follow-up).

    `_migrate_unified_rooms._backfill_turns` originally copied every completed
    task's raw `result` into `messages`, so silent location/monitor crons left a
    trail of literal `NO_ACTION:` and `ACTION: …`-prefixed assistant rows plus
    empty synthetic-prompt user rows — all of which the web transcript reader
    renders (it shows `origin_surface='scheduled'` assistant posts). This brings
    the historical rows in line with what was actually delivered:

      * drop scheduled `user` rows (the cron prompt was never user-authored),
      * drop scheduled `NO_ACTION:` assistant rows (never posted anywhere),
      * strip the `ACTION:` prefix from the rest.

    Markered (`scheduled_transcript_cleanup_v1`); idempotent regardless. No-op on
    fresh installs (nothing matches)."""
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'scheduled_transcript_cleanup_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return
    try:
        conn.execute(
            "DELETE FROM messages WHERE origin_surface = 'scheduled' AND role = 'user'"
        )
        conn.execute(
            "DELETE FROM messages WHERE origin_surface = 'scheduled' "
            "AND role = 'assistant' AND body LIKE 'NO_ACTION:%'"
        )
        conn.execute(
            "UPDATE messages SET body = TRIM(SUBSTR(body, 8)) "
            "WHERE origin_surface = 'scheduled' AND role = 'assistant' "
            "AND body LIKE 'ACTION:%'"
        )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install, messages not created yet
        logger.warning("scheduled transcript cleanup failed: %s", e)
        return
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('scheduled_transcript_cleanup_v1')"
    )


def _migrate_nonconversational_transcript_cleanup(conn: sqlite3.Connection) -> None:
    """Normalize the non-conversational rows the `unified_rooms_v1` blanket
    backfill folded into the canonical `messages` store (ISSUE-176).

    `_migrate_unified_rooms._backfill_turns` ran with no source-type filter, so
    it inserted a `user` row (raw synthetic prompt) and an `assistant` row (raw
    `result`) for every completed task of every registered room — including
    `subtask` / `briefing` / etc., not just conversational turns. When the
    generalized `TRANSCRIPT_SURFACE_FILTER` (assistant-any) goes live, those
    hidden rows would surface at read time: briefing assistant rows as raw
    `{"subject":…,"body":…}` JSON, and the synthetic user rows would re-pair
    into LLM context (breaking the "user rows conversational-only" invariant).

    This one-shot generalizes `_migrate_scheduled_transcript_cleanup` from
    scheduled-only to every non-conversational source type. Over rows whose
    `origin_surface NOT IN ('web','talk','scheduled','email','sms','whatsapp')`
    (scheduled is owned by its own marker, conversational surfaces are real
    turns, `email` joined them at ISSUE-136 and the two phone surfaces when
    their conversations became rooms — see the comment on the statement
    itself), and
    never touching
    `role='system'` (the notification/log lane), it:

      * drops the `role='user'` rows — synthetic prompts, never user-authored;
        this is what restores the invariant for every reader without touching
        the context builders,
      * repairs `role='briefing'` assistant bodies that are stored JSON to the
        delivered body (the same parse live delivery does), leaving anything
        that doesn't parse — and every other source type's verbatim body — as-is
        (a plain-text subtask block is already exactly what was delivered).

    Markered (`nonconversational_transcript_cleanup_v1`); idempotent regardless.
    No-op on fresh installs (nothing matches). Must ship with the filter flip —
    it is what makes the read-time reveal clean."""
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state "
            "WHERE name = 'nonconversational_transcript_cleanup_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return
    try:
        # Resolve the briefing parser BEFORE any mutation: init_db commits this
        # migration in one transaction, so a mid-migration import failure after
        # the DELETE would commit a half-applied state (user rows dropped) with
        # no marker, leaving briefing rows to reveal as raw JSON until a later
        # deploy re-runs it. Importing first means a failure aborts cleanly with
        # zero mutation, and the unmarked retry re-applies the whole thing.
        from .skills.briefing import parse_briefing_json

        # Drop synthetic non-conversational user rows (restore the invariant).
        #
        # `email` is spared alongside the conversational surfaces (ISSUE-136):
        # an email user row is a real inbound message continuing a real room, not
        # a synthesized prompt, and `TRANSCRIPT_SURFACE_FILTER` now renders it.
        # This list and that filter must stay in sync — the two `except` branches
        # below `return` *after* this DELETE without writing the marker, so a
        # partial run re-arms the migration, and a DB restored from a
        # pre-migration snapshot re-runs it from scratch. Either would silently
        # strip live email turns back to the orphaned-reply state ISSUE-136 fixed.
        #
        # **Spelled out rather than built from `TRANSCRIPT_SURFACES`**, which is
        # the question it is asking one step removed: this list is that set plus
        # `scheduled`, whose synthetic user rows the `unified_rooms_v1` backfill
        # inserted and which no surface table will ever hold. The relation is a
        # superset, not an equality, so a pinned string cannot express it and
        # interpolating the tuple would quietly drop the fourth value on the
        # next reader who assumed the two were the same list.
        #
        # `sms` and `whatsapp` are spared for the same reason as `email`, and
        # widening this list cannot reclassify a row it already processed: the
        # DELETE and the marker commit together, so a marked database never
        # runs this again. On an unmarked one (a partial run, a restored
        # snapshot) every `sms` or `whatsapp` user row is a real inbound turn —
        # a WhatsApp group's, or a phone room's since those rooms were minted —
        # and the narrower list would have swept them.
        conn.execute(
            "DELETE FROM messages "
            "WHERE role = 'user' "
            "AND origin_surface NOT IN "
            "('web', 'talk', 'scheduled', 'email', 'sms', 'whatsapp')"
        )
        # Normalize briefing assistant bodies that were stored as raw JSON.
        briefing_rows = conn.execute(
            "SELECT id, body FROM messages "
            "WHERE role = 'assistant' AND origin_surface = 'briefing'"
        ).fetchall()
        for row in briefing_rows:
            parsed = parse_briefing_json(row["body"] or "")
            if parsed and parsed.get("body") is not None:
                conn.execute(
                    "UPDATE messages SET body = ? WHERE id = ?",
                    (parsed["body"], row["id"]),
                )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install, messages not created yet
        logger.warning("nonconversational transcript cleanup failed: %s", e)
        return
    except Exception as e:  # briefing parser import / edge — don't wedge init
        logger.warning("nonconversational transcript cleanup failed: %s", e)
        return
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('nonconversational_transcript_cleanup_v1')"
    )


def _migrate_messages_author(conn: sqlite3.Connection) -> None:
    """Backfill `messages.author_user_id` / `author_label` for existing rows.

    Every `role='user'` row whose author is recoverable belongs to that task's
    user, except the email turns an external contact wrote — those get the
    sanitized sender label and no user id. Rows with no task (the `task_id IS
    NULL` confirmation-exchange and steer rows) keep both columns NULL and fall
    back to the room owner. They predate the columns, so nothing recorded who
    typed them; new ones carry an author.

    Assistant and system rows are left alone. The bot is not a user and has no
    label; readers already know an assistant row is the assistant.

    **The email pass runs first, and its identity comes from `processed_emails`
    rather than from `tasks`.** Both matter. `messages` is never age-pruned
    while `tasks` is (`task_retention_days`, default 7), and
    `cleanup_old_processed_emails` deliberately refuses to prune a row a
    `messages` row still references — precisely so an email turn's attribution
    outlives its task. Joining `tasks` would therefore drop the label for every
    turn older than a week and, because the marker is one-shot, drop it
    permanently. Running it before the blanket pass matters because `init_db`
    commits all migrations in one transaction with no rollback on the handled
    error paths: with the order reversed, a failure between the two would
    durably commit "this external contact's mail is the room owner's own
    words" — a positive mislabelling rather than a neutral NULL.

    Markered (`messages_author_v1`) and idempotent regardless — each pass is
    scoped to rows that are still unattributed, so a re-run after a partial pass
    finishes the job rather than rewriting it. Any failure returns without
    writing the marker, re-arming the whole migration; a partially backfilled
    table renders correctly in the meantime, because a NULL author falls back to
    the room owner exactly as it did before the columns existed.
    """
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'messages_author_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return
    try:
        # Pass 1: the exception, and the one that has to run first (see above).
        # An email turn whose sender is not the task's own user was written by
        # someone else, and saying otherwise is the mislabelling these columns
        # exist to end.
        #
        # Row by row, because the sanitizer (`external_email_sender`) is Python
        # — a regex and a length bound SQL cannot express, and the one thing
        # standing between a raw `From:` header and the rendered speaker
        # position. `tasks` is LEFT JOINed for its `user_id` only, falling back
        # to the `processed_emails` copy when retention has taken the task.
        email_rows = conn.execute(
            "SELECT m.id AS mid, pe.sender_email AS sender_email, "
            "  pe.routing_method AS routing_method, "
            "  COALESCE(t.user_id, pe.user_id) AS user_id "
            "FROM messages m "
            "JOIN processed_emails pe ON pe.task_id = m.task_id "
            "LEFT JOIN tasks t ON t.id = m.task_id "
            "WHERE m.role = 'user' AND m.origin_surface = 'email' "
            "AND m.author_user_id IS NULL AND m.author_label IS NULL "
            # `processed_emails.task_id` is not unique, so a message with two
            # ledger rows comes back twice; the loop keeps the first. Ordering
            # by `pe.id` makes "first" the oldest row, matching what
            # `EMAIL_SENDER_SUBQUERY` picks for the same message.
            "ORDER BY m.id, pe.id"
        ).fetchall()
        # One address lookup per user, not per row: this holds init_db's write
        # transaction, and the same user owns most of a room's mail.
        own_by_user: dict[str, list[str]] = {}
        seen_messages: set[int] = set()
        for row in email_rows:
            if row["mid"] in seen_messages:
                continue
            seen_messages.add(row["mid"])
            user_id = row["user_id"]
            if (row["routing_method"] or "") == "sender_match":
                continue  # defined as the own-address match; leave to pass 2
            if user_id not in own_by_user:
                own_by_user[user_id] = own_addresses_without_config(conn, user_id)
            author_label = external_email_sender(
                row["sender_email"], own_by_user[user_id],
            )
            if author_label:
                conn.execute(
                    "UPDATE messages SET author_user_id = NULL, author_label = ? "
                    "WHERE id = ?",
                    (author_label, row["mid"]),
                )
        # Pass 2: the common case, in one statement. Everything still
        # unattributed and still joinable to a task belongs to that task's user.
        conn.execute(
            "UPDATE messages SET author_user_id = ("
            "  SELECT t.user_id FROM tasks t WHERE t.id = messages.task_id"
            ") "
            "WHERE role = 'user' AND task_id IS NOT NULL "
            "AND author_user_id IS NULL AND author_label IS NULL "
            "AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = messages.task_id)"
        )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install, messages/tasks not created yet
        logger.warning("messages author backfill failed: %s", e)
        return
    except Exception as e:  # never wedge init over an attribution backfill
        logger.warning("messages author backfill failed: %s", e)
        return
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('messages_author_v1')"
    )


def _migrate_messages_steered_task(conn: sqlite3.Connection) -> None:
    """Link the `!steer` notes stored before `messages.steered_task_id`.

    Nothing recorded which row a steer wrote, so the pair is matched on room,
    user and text, and only where one steer and one unlinked message match. The
    same words sent twice are left as they are. A steer whose task retention
    deleted has no room to look in, and is left too.

    Markered (`messages_steered_task_v1`). It reads only the unanswered user
    rows of the rooms that were steered in.
    """
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'messages_steered_task_v1'"
        ).fetchone():
            return
        by_room: dict[str, dict[tuple[str, str], list[int]]] = {}
        for row in conn.execute(
            "SELECT s.task_id, s.user_id, s.text, t.conversation_token AS room "
            "FROM task_steers s JOIN tasks t ON t.id = s.task_id"
        ).fetchall():
            steers = by_room.setdefault(row["room"], {})
            steers.setdefault((row["user_id"], row["text"]), []).append(row["task_id"])
        for room, steers in by_room.items():
            notes: dict[tuple[str, str], list[int]] = {}
            for row in conn.execute(
                "SELECT id, author_user_id, body FROM messages WHERE room_token = ? "
                "AND role = 'user' AND task_id IS NULL AND steered_task_id IS NULL",
                (room,),
            ):
                key = (row["author_user_id"], row["body"])
                if key in steers:
                    notes.setdefault(key, []).append(row["id"])
            for key, message_ids in notes.items():
                if len(message_ids) == 1 and len(steers[key]) == 1:
                    conn.execute(
                        "UPDATE messages SET steered_task_id = ? WHERE id = ?",
                        (steers[key][0], message_ids[0]),
                    )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install, messages/tasks not created yet
        logger.warning("steer note backfill failed: %s", e)
        return
    except Exception as e:  # never wedge init over a backfill
        logger.warning("steer note backfill failed: %s", e)
        return
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('messages_steered_task_v1')"
    )


# Kept equal to schema.sql's copy by the fresh-versus-upgraded parity test in
# tests/test_room_participants.py.
_ROOM_PARTICIPANTS_DDL = """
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
"""


def _migrate_room_participants(conn: sqlite3.Connection) -> None:
    """Create `room_participants` and backfill it from the turns already stored.

    Every distinct istota author of a Talk or web `role='user'` row in a
    registered room becomes a present participant — `principal` when they are a
    member now, `guest` otherwise — joined at their first turn, and each of
    those rows is linked through `messages.author_participant_id`. For both
    surfaces the author's user id *is* the surface ref: a Talk actor reaches
    `author_user_id` only as a configured user, whose actor id is the key.

    Email rows are not backfilled, deliberately: email joins a room's transcript
    without joining the room, and its sender is not in the room's audience.
    Nobody who never wrote is backfilled either; the Talk roster sync adds them
    on the room's next group turn.

    Markered (`room_participants_v1`), and idempotent regardless: the insert
    ignores a present row and the link touches only unlinked rows. Runs after
    `_migrate_messages_author`, whose columns it reads. The DDL runs on every
    boot, before the marker check, so a fresh install has the table before
    `schema.sql` does.
    """
    # `execute` per statement rather than `executescript`, which would commit
    # whatever transaction the migrations above left open.
    for statement in _ROOM_PARTICIPANTS_DDL.split(";"):
        if statement.strip():
            conn.execute(statement)
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'room_participants_v1'"
        ).fetchone()
        # The author backfill re-arms on failure; linking before it has finished
        # would mark this done over rows it has yet to attribute.
        authored = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'messages_author_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already or not authored:
        return
    try:
        conn.execute(
            "INSERT OR IGNORE INTO room_participants "
            "(room_token, surface, surface_ref, user_id, kind, joined_at) "
            "SELECT m.room_token, m.origin_surface, m.author_user_id, "
            "  m.author_user_id, "
            "  CASE WHEN EXISTS (SELECT 1 FROM room_members rm "
            "    WHERE rm.room_token = m.room_token AND rm.user_id = m.author_user_id) "
            "  THEN 'principal' ELSE 'guest' END, "
            "  MIN(m.created_at) "
            "FROM messages m "
            "WHERE m.role = 'user' AND m.origin_surface IN ('talk', 'web') "
            "AND m.author_user_id IS NOT NULL AND m.author_label IS NULL "
            "AND m.room_token IN (SELECT token FROM rooms) "
            "GROUP BY m.room_token, m.origin_surface, m.author_user_id"
        )
        conn.execute(
            "UPDATE messages SET author_participant_id = ("
            "  SELECT p.id FROM room_participants p "
            "  WHERE p.room_token = messages.room_token "
            "  AND p.surface = messages.origin_surface "
            "  AND p.surface_ref = messages.author_user_id AND p.left_at IS NULL"
            ") "
            "WHERE role = 'user' AND author_participant_id IS NULL "
            "AND origin_surface IN ('talk', 'web') "
            "AND author_user_id IS NOT NULL AND author_label IS NULL"
        )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install, nothing to fold yet
        logger.warning("room participants backfill failed: %s", e)
        return
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('room_participants_v1')"
    )


def _migrate_drop_room_data_grants(conn: sqlite3.Connection) -> None:
    """Drop the retired per-room scope grants (ISSUE-576).

    A member's turn in a shared room now runs at full reach, so a grant decides
    nothing and its rows carry nothing forward. One way: a checkout rolled back
    past this recreates the table empty from its own `schema.sql`, which reads
    as "nothing granted", the default every member had before granting.

    `IF EXISTS` and no marker, as `_migrate_drop_retired_vault_table`: the
    statement is idempotent and a failed run is retried by the next boot.
    """
    try:
        conn.execute("DROP TABLE IF EXISTS room_data_grants")
    except sqlite3.OperationalError as e:
        logger.warning("retired room grants table drop failed: %s", e)


def _migrate_private_replies(conn: sqlite3.Connection) -> None:
    """Private replies replace side rooms (ISSUE-608).

    Adds `messages.about_room_token`, `tasks.about_room_token` (the shared
    room a private reply, or a linked turn, is about) and `tasks.private_park`.
    Nothing is backfilled: no row was tagged before this.

    Then removes side rooms, which were never rolled out and are deleted
    rather than migrated: every room with `side_of` set and every row keyed on
    it (`_delete_room_rows`, the body `delete_web_chat_room` runs), the
    whispers bound for a side room and any `room_post` asked from one, then
    the index and the two columns. One transaction of its own, after
    committing the one it inherited (`_run_migrations`), so a failure rolls
    back whole and the next boot retries. The `Channels/<token>` directories
    are left: a migration has no config, and nothing reads them.

    Markered (`private_replies_v1`). A fresh database never has the columns,
    since `schema.sql` no longer declares them.
    """
    _add_columns(conn, "messages", {"about_room_token": "TEXT"})
    _add_columns(conn, "tasks", {
        "about_room_token": "TEXT",
        "private_park": "INTEGER NOT NULL DEFAULT 0",
    })
    try:
        if conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'private_replies_v1'"
        ).fetchone():
            return
    except sqlite3.OperationalError:
        return  # marker table not created yet: a fresh database
    room_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(rooms)").fetchall()
    }
    if conn.in_transaction:
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        request_columns = {
            row[1] for row in conn.execute(
                "PRAGMA table_info(whatsapp_skill_requests)"
            ).fetchall()
        }
        # A request table from before the room kinds has neither column, and
        # no side-room request either; `_migrate_skill_request_room_kinds`
        # adds them later in this boot.
        has_requests = {"origin", "destination"} <= request_columns
        if "side_of" in room_columns:
            # A question still parked in a side room was asked privately, so
            # it keeps not holding the shared room once its row is gone.
            conn.execute(
                "UPDATE tasks SET private_park = 1 "
                "WHERE status = 'pending_confirmation' AND EXISTS ("
                "SELECT 1 FROM messages m WHERE m.delivery_reference "
                "LIKE 'side-confirmation:' || tasks.id || ':%')"
            )
            sides = [
                row[0] for row in conn.execute(
                    "SELECT token FROM rooms WHERE side_of IS NOT NULL"
                ).fetchall()
            ]
            if sides and has_requests:
                marks = ", ".join("?" for _ in sides)
                conn.execute(
                    "DELETE FROM whatsapp_skill_requests WHERE kind = 'room_post' "
                    "AND CASE WHEN json_valid(origin) "
                    "THEN json_extract(origin, '$.room_token') END IN "
                    f"({marks})",
                    sides,
                )
            for token in sides:
                _delete_room_rows(conn, token)
        if has_requests:
            # A whisper bound for a side room; one bound for a private room
            # (`destination.kind = 'private_reply'`) keeps the stored kind name.
            conn.execute(
                "DELETE FROM whatsapp_skill_requests WHERE kind = 'side_whisper' "
                "AND COALESCE(CASE WHEN json_valid(destination) "
                "THEN json_extract(destination, '$.kind') END, '') != 'private_reply'"
            )
        if "side_of" in room_columns:
            # The index first: SQLite refuses to drop an indexed column.
            conn.execute("DROP INDEX IF EXISTS idx_rooms_side")
            conn.execute("ALTER TABLE rooms DROP COLUMN side_of")
            conn.execute("ALTER TABLE rooms DROP COLUMN side_for_user")
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) "
            "VALUES ('private_replies_v1')"
        )
        conn.execute("COMMIT")
    except sqlite3.Error as e:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        logger.warning("side-room removal failed, will retry: %s", e)


def _migrate_group_owned_rooms(conn: sqlite3.Connection) -> None:
    """Add `rooms.membership_source` (group-owned rooms, Stage 1).

    Markered (`group_owned_rooms_v1`). Nothing is backfilled: every existing
    room keeps its own roster, a linked room included, since making one
    group-owned would hand its history to the group. `group_room_requests` and
    the `(group_id, membership_source)` index are `schema.sql`'s, which runs
    after this and creates both on an upgraded database too.
    """
    _add_columns(
        conn, "rooms", {"membership_source": "TEXT NOT NULL DEFAULT 'room'"},
    )
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) "
            "VALUES ('group_owned_rooms_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet


def _migrate_group_run_rooms(conn: sqlite3.Connection) -> None:
    """Add `rooms.run_by_group`, `rooms.run_offered_by` and
    `room_policy.audience_told`.

    Markered (`group_run_rooms_v1`). Nothing is backfilled: every linked room
    stays its host's until the host hands it over.
    """
    _add_columns(conn, "rooms", {"run_by_group": "TEXT", "run_offered_by": "TEXT"})
    _add_columns(conn, "room_policy", {"audience_told": "TEXT"})
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('group_run_rooms_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet


def _migrate_egress_seed_open(conn: sqlite3.Connection) -> None:
    """Bring each existing scheduled job in as `open`, once (unified egress policy).

    Upgrading breaks no job: each runs as it did until its owner narrows it. The
    table's absence is the marker, so the table and the seed are one transaction:
    a crash between them would leave every job limited and nothing to say why. On
    a fresh install `scheduled_jobs` does not exist yet and nothing is seeded.
    """
    from istota.rooms import egress

    def _table_exists(name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
        ).fetchone() is not None

    if _table_exists("egress_grants"):
        return
    if conn.in_transaction:
        conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Asked again under the lock: another process may have run this.
        if not _table_exists("egress_grants"):
            conn.execute(
                """
                CREATE TABLE egress_grants (
                    user_id TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    entry TEXT NOT NULL,
                    decided_at TEXT NOT NULL DEFAULT (datetime('now')),
                    decided_via TEXT NOT NULL,
                    PRIMARY KEY (user_id, subject, entry)
                )
                """
            )
            rows = []
            if _table_exists("scheduled_jobs"):
                rows = conn.execute(
                    "SELECT user_id, name, prompt, command, skill, skill_args, "
                    "publish_shared_kv, publish_shared_kv_trusted FROM scheduled_jobs"
                ).fetchall()
            for row in rows:
                egress.add_grant(
                    conn, row["user_id"], egress.cron_subject(row["name"]),
                    f"open:{egress.job_digest(row)}", decided_via="migration",
                )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _migrate_egress_retire_subjects(conn: sqlite3.Connection) -> None:
    """Delete what the retired `briefing:` and `tasks-file` subjects still hold.

    Nothing reads these rows, and an open bell row would stay counted, because
    `store.counts` is plain SQL and only a panel open sweeps a stale row. So the close
    is here too, and it is `store.resolve_by_object`'s UPDATE over every user; the
    store imports this module. Runs on every start and changes nothing a second time.
    """

    def _table_exists(name: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
        ).fetchone() is not None

    def _retired(column: str) -> str:
        return f"({column} = 'tasks-file' OR substr({column}, 1, 9) = 'briefing:')"

    removed = {"egress_grants": 0, "egress_refused": 0}
    for table in removed:
        if _table_exists(table):
            removed[table] = conn.execute(
                f"DELETE FROM {table} WHERE {_retired('subject')}"
            ).rowcount
    closed = 0
    if _table_exists("notifications"):
        now = iso_utc_now()
        closed = conn.execute(
            "UPDATE notifications "
            "   SET state = 'resolved', resolved_at = ?, resolved_by = 'system', updated_at = ? "
            " WHERE source = 'egress_refused' AND object_type = 'egress_subject' "
            f"  AND state = 'open' AND {_retired('object_id')}",
            (now, now),
        ).rowcount
    if removed["egress_grants"] or removed["egress_refused"] or closed:
        logger.info(
            "egress_subjects_retired grants=%d refused=%d bell=%d",
            removed["egress_grants"], removed["egress_refused"], closed,
        )


def _migrate_room_incognito(conn: sqlite3.Connection) -> None:
    """Add `rooms.incognito` (ISSUE-892). Nothing is backfilled: the flag is
    set when a room is created, so no existing room can have it."""
    _add_columns(conn, "rooms", {"incognito": "INTEGER NOT NULL DEFAULT 0"})


def _migrate_room_answered_unknown(conn: sqlite3.Connection) -> None:
    """Add `rooms.answered_unknown` and `rooms.person_step_id`. Nothing is
    backfilled for the first: no release minted a room by answering an unknown
    sender before the column. The second starts each existing thread's count of
    answers at now, since no row says which of its answers a person let go."""
    added = _add_columns(conn, "rooms", {"answered_unknown": "INTEGER NOT NULL DEFAULT 0",
                                         "person_step_id": "INTEGER NOT NULL DEFAULT 0"})
    if "person_step_id" in added:
        try:
            conn.execute(
                "UPDATE rooms SET person_step_id = (SELECT COALESCE(MAX(id), 0) "
                "FROM messages WHERE room_token = rooms.token) WHERE origin = 'email'"
            )
        except sqlite3.OperationalError as e:
            logger.warning("rooms.person_step_id was not backfilled: %s", e)


def mark_room_answered_unknown(conn: sqlite3.Connection, token: str) -> None:
    """Record that ``token``'s room was minted by a stranger's first mail
    answered without asking. Never cleared."""
    conn.execute("UPDATE rooms SET answered_unknown = 1 WHERE token = ?", (token,))


def note_person_step(conn: sqlite3.Connection, token: str) -> None:
    """A person wrote or approved something on ``token``'s email thread, so the
    count of answers nobody saw starts again after its newest message."""
    conn.execute(
        "UPDATE rooms SET person_step_id = "
        "(SELECT COALESCE(MAX(id), 0) FROM messages WHERE room_token = ?) WHERE token = ?",
        (token, token),
    )


def answers_since_person(conn: sqlite3.Connection, token: str) -> int:
    """How many answers the bot sent on ``token``'s thread, or is writing now,
    since a person last stepped in (`note_person_step`).

    An answer's row is stored when the turn completes and learns what became of
    its mail after the send, so a row with no outcome yet counts as sent.
    """
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM messages m WHERE m.room_token = r.token "
        "AND m.role = 'assistant' AND m.id > r.person_step_id "
        "AND COALESCE(json_extract(m.outgoing_mail, '$.state'), 'sent') = 'sent') "
        "+ (SELECT COUNT(*) FROM tasks t WHERE t.conversation_token = r.token "
        "AND t.source_type = 'email' AND t.keeper_answer IS NULL "
        "AND t.status IN ('pending', 'locked', 'running')) "
        "FROM rooms r WHERE r.token = ?", (token,),
    ).fetchone()
    return int(row[0]) if row else 0


def room_answered_unknown(conn: sqlite3.Connection, token: str) -> bool:
    """Whether `mark_room_answered_unknown` marked ``token``'s room. Raises what
    the read raises; the caller chooses its failure direction."""
    row = conn.execute(
        "SELECT answered_unknown FROM rooms WHERE token = ?", (token,),
    ).fetchone()
    return bool(row and row[0])


def _migrate_room_group(conn: sqlite3.Connection) -> None:
    """Add `rooms.group_id` (multiplayer Stage 27).

    Markered (`room_group_v1`). Nothing is
    backfilled: no room was linked to a group before this, and a link is the
    host's choice, never an inference from who happens to be in the room.
    """
    _add_columns(conn, "rooms", {"group_id": "TEXT"})
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('room_group_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet


# Kept equal to schema.sql's copy by tests/test_room_policy.py.
_ROOM_POLICY_DDL = """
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
)
"""


def _migrate_room_policy(conn: sqlite3.Connection) -> None:
    """Create `room_policy`, empty (multiplayer Stage 11).

    Markered (`room_policy_v1`) and never backfilled: `room_policy.ensure_policy`
    makes a room's row the first time the room needs one, from the room as it
    is then, which is the same answer a backfill would give and costs nothing
    for the rooms that are never shared.
    """
    conn.execute(_ROOM_POLICY_DDL)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('room_policy_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)


# Kept equal to schema.sql's copy by tests/test_room_veto.py.
_ROOM_VETOES_DDL = """
CREATE TABLE IF NOT EXISTS room_vetoes (
    room_token     TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    person         TEXT NOT NULL,
    participant_id INTEGER REFERENCES room_participants(id),
    vetoed_at      TEXT NOT NULL DEFAULT (datetime('now')),
    agreed_at      TEXT,
    PRIMARY KEY (room_token, person)
)
"""

# Kept equal to schema.sql's copy by tests/test_room_veto.py.
_ROOM_NOTICES_DDL = """
CREATE TABLE IF NOT EXISTS room_notices (
    id         INTEGER PRIMARY KEY,
    room_token TEXT NOT NULL REFERENCES rooms(token) ON DELETE CASCADE,
    body       TEXT NOT NULL,
    reference  TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    posted_at  TEXT
)
"""


def _migrate_room_veto(conn: sqlite3.Connection) -> None:
    """The participant veto and the announcement (multiplayer Stage 20).

    Three `room_policy` columns and the `room_vetoes` and `room_notices`
    tables. Markered
    (`room_veto_v1`), nothing backfilled: no room is off before somebody
    switches it off, and a room with a guest that was never announced to is
    owed its announcement.
    """
    _add_columns(conn, "room_policy", {
        "vetoed_at": "TEXT", "veto_on_by": "TEXT", "announced_at": "TEXT",
    })
    # ISSUE-654: the room's own speech gate disposition. NULL follows
    # `[speech_gate] disposition`, so nothing is backfilled.
    _add_columns(conn, "room_policy", {"disposition": "TEXT"})
    conn.execute(_ROOM_VETOES_DDL)
    conn.execute(_ROOM_NOTICES_DDL)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('room_veto_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)


# Kept equal to schema.sql's copy by tests/test_audience_epochs.py.
_ROOM_EPOCHS_DDL = """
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
)
"""

_ROOM_EPOCHS_INDEXES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_room_epochs_epoch\n"
    "    ON room_epochs (room_token, epoch) WHERE epoch > 0",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_room_epochs_baseline\n"
    "    ON room_epochs (room_token, reason) WHERE epoch = 0",
)


def _migrate_room_epochs(conn: sqlite3.Connection) -> None:
    """Create `room_epochs`, empty (multiplayer Stage 14).

    Markered (`room_epochs_v1`). No epoch is backfilled: nothing recorded
    when anybody joined a room before this, so every existing room starts in
    epoch 0. Each existing Talk-bound room gets a `pending:talk` row instead,
    so its next roster observation is taken as its baseline rather than as
    everybody on it joining at once. Only when the table is new here: on a fresh
    install `schema.sql` creates it and the marker can only land on a later
    boot, by which time any room is one made under epochs, whose baseline was
    recorded where its roster was first known.
    """
    existed = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'room_epochs'"
    ).fetchone() is not None
    conn.execute(_ROOM_EPOCHS_DDL)
    for statement in _ROOM_EPOCHS_INDEXES:
        conn.execute(statement)
    try:
        if existed:
            conn.execute(
                "INSERT OR IGNORE INTO _migration_state (name) "
                "VALUES ('room_epochs_v1')"
            )
            return
        conn.execute(
            "INSERT OR IGNORE INTO room_epochs (room_token, epoch, reason) "
            "SELECT DISTINCT room_token, 0, 'pending:talk' FROM room_bindings "
            "WHERE surface = 'talk'"
        )
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('room_epochs_v1')"
        )
    except sqlite3.OperationalError:
        return  # rooms or the marker table not created yet (fresh install)


# Kept equal to schema.sql's copy by tests/test_groups.py.
_GROUPS_DDL = (
    """CREATE TABLE IF NOT EXISTS groups (
    group_id     TEXT PRIMARY KEY,
    kind         TEXT NOT NULL DEFAULT 'group',
    display_name TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    created_by   TEXT NOT NULL,
    archived_at  TEXT,
    revision     INTEGER NOT NULL DEFAULT 0,
    system_key   TEXT
)""",
    """CREATE TABLE IF NOT EXISTS group_members (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id   TEXT NOT NULL REFERENCES groups(group_id) ON DELETE CASCADE,
    user_id    TEXT NOT NULL,
    role       TEXT NOT NULL DEFAULT 'member',
    added_at   TEXT NOT NULL DEFAULT (datetime('now')),
    added_by   TEXT NOT NULL,
    ended_at   TEXT,
    ended_by   TEXT
)""",
    "CREATE INDEX IF NOT EXISTS idx_group_members_user ON group_members(user_id, ended_at)",
    "CREATE INDEX IF NOT EXISTS idx_group_members_group ON group_members(group_id, ended_at)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_group_members_current "
    "ON group_members(group_id, user_id) WHERE ended_at IS NULL",
    """CREATE TABLE IF NOT EXISTS group_kv (
    group_id   TEXT NOT NULL REFERENCES groups(group_id) ON DELETE CASCADE,
    namespace  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    written_by TEXT,
    updated_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (group_id, namespace, key)
)""",
    "CREATE INDEX IF NOT EXISTS idx_group_kv_ns ON group_kv(group_id, namespace)",
    """CREATE TABLE IF NOT EXISTS group_events (
    id INTEGER PRIMARY KEY,
    group_id TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    subject_user_id TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
)""",
    "CREATE INDEX IF NOT EXISTS idx_group_events_group ON group_events(group_id, id)",
)


def _migrate_email_thread_members(conn: sqlite3.Connection) -> None:
    """An email thread room has one member, its host (ISSUE-606).

    The web used to let the host add another istota user, whose turns on the
    thread then ran as them, at their own reach, and could make the bot mail
    the host's correspondents under the member's own trust list. Every other
    membership of an email-bound room is dropped the way the web's remove does
    (`drop_web_room_member`: membership, web presence and handle), and their
    email participant rows become guests, which is what the next mail would
    classify them as. They lose nothing they cannot already read: every
    message on the thread reached their own inbox.

    Markered (`email_thread_members_v1`); a re-run finds nothing to drop.
    """
    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = 'email_thread_members_v1'"
        ).fetchone()
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)
    if already:
        return
    try:
        rows = conn.execute(
            "SELECT DISTINCT m.room_token, m.user_id, "
            "COALESCE(p.host_user_id, r.user_id) AS host "
            "FROM room_members m "
            "JOIN rooms r ON r.token = m.room_token "
            "JOIN room_bindings b ON b.room_token = m.room_token AND b.surface = 'email' "
            "LEFT JOIN room_policy p ON p.room_token = m.room_token"
        ).fetchall()
    except sqlite3.OperationalError as e:
        if "no such" in str(e).lower():
            return  # fresh install, room tables not created yet
        raise
    for row in rows:
        if row["host"] is None or row["user_id"] == row["host"]:
            continue
        drop_web_room_member(conn, row["room_token"], row["user_id"])
        conn.execute(
            "UPDATE room_participants SET kind = 'guest' "
            "WHERE room_token = ? AND user_id = ? AND kind = 'principal' "
            "AND surface = 'email' AND left_at IS NULL",
            (row["room_token"], row["user_id"]),
        )
        logger.info(
            "email thread room %s: removed member %s (ISSUE-606)",
            row["room_token"], row["user_id"],
        )
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) "
        "VALUES ('email_thread_members_v1')"
    )


_GROUP_BRIEFINGS_DDL = (
    """CREATE TABLE IF NOT EXISTS group_briefing_configs (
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
        UNIQUE(group_id, name)
    )""",
    """CREATE TABLE IF NOT EXISTS group_briefing_source_grants (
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
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_group_briefing_active_grant
        ON group_briefing_source_grants(definition_id, source_id) WHERE revoked_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS group_briefing_runs (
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
    )""",
    "CREATE INDEX IF NOT EXISTS idx_group_briefing_run_claim ON group_briefing_runs(state, lease_expires_at)",
    """CREATE TRIGGER IF NOT EXISTS group_briefing_immutable_edition
        BEFORE UPDATE ON group_briefing_runs
        WHEN OLD.state IN ('published', 'preview_ready')
        BEGIN SELECT RAISE(ABORT, 'edition immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS group_briefing_immutable_target
        BEFORE UPDATE OF group_id ON group_briefing_configs
        WHEN NEW.group_id != OLD.group_id
        BEGIN SELECT RAISE(ABORT, 'target immutable'); END""",
    """CREATE TABLE IF NOT EXISTS group_briefing_recipients (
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
        UNIQUE(run_id, user_id, channel)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_group_briefing_recipient_retry ON group_briefing_recipients(state, next_retry_at)",
)


_GROUP_BRIEFING_MIGRATIONS_DDL = """CREATE TABLE IF NOT EXISTS group_briefing_migrations (
    legacy_key TEXT PRIMARY KEY,
    definition_id INTEGER UNIQUE REFERENCES group_briefing_configs(id),
    state TEXT NOT NULL,
    data_json TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
)"""


def _migrate_group_briefings(conn: sqlite3.Connection) -> None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='group_briefing_migrations'").fetchone():
        upgrading = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='tasks'").fetchone())
        conn.execute(_GROUP_BRIEFING_MIGRATIONS_DDL)
        conn.execute("INSERT INTO group_briefing_migrations (legacy_key, state, data_json) VALUES (?, ?, ?)",
                     ("registry:v1", "registry", json.dumps({"capture": upgrading, "users": []})))
    for statement in _GROUP_BRIEFINGS_DDL:
        conn.execute(statement)
    _add_columns(conn, "group_briefing_configs", {"excluded_user_ids_json": "TEXT NOT NULL DEFAULT '[]'"})
    _add_columns(conn, "group_briefing_configs", {"admin_hold_at": "TEXT", "admin_hold_by": "TEXT"})
    _add_columns(conn, "group_briefing_configs", {"deleted_at": "TEXT", "deleted_by": "TEXT"})
    _add_columns(conn, "group_briefing_runs", {"document_json": "TEXT"})
    _add_columns(conn, "group_briefing_recipients", {'dispatch_token': 'TEXT', 'lease_expires_at': 'TEXT', 'destination_json': 'TEXT', 'destination_locked': 'INTEGER NOT NULL DEFAULT 0'})
    conn.execute("""CREATE TABLE IF NOT EXISTS group_briefing_parts (
    recipient_id INTEGER NOT NULL REFERENCES group_briefing_recipients(id),
    part_index INTEGER NOT NULL,
    body TEXT NOT NULL,
    send_identity TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'uncertain')),
    provider_reference TEXT,
    PRIMARY KEY (recipient_id, part_index)
)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS group_briefing_preferences (
    definition_id INTEGER NOT NULL REFERENCES group_briefing_configs(id),
    user_id TEXT NOT NULL,
    outbound_muted INTEGER NOT NULL DEFAULT 0,
    in_app_muted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (definition_id, user_id)
)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS group_briefing_group_preferences (
    group_id TEXT NOT NULL REFERENCES groups(group_id),
    user_id TEXT NOT NULL,
    outbound_muted INTEGER NOT NULL DEFAULT 0,
    in_app_muted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, user_id)
)""")



def _migrate_system_groups(conn: sqlite3.Connection) -> None:
    _add_columns(conn, "groups", {"system_key": "TEXT"})
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_system_key ON groups(system_key) WHERE system_key IS NOT NULL")
    conn.execute("INSERT OR IGNORE INTO _migration_state (name) VALUES ('system_groups_v1')")


def _migrate_group_management(conn: sqlite3.Connection) -> None:
    """Retain legacy roles; no owner is inferred from group provenance."""
    _add_columns(conn, "groups", {"revision": "INTEGER NOT NULL DEFAULT 0"})
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES ('group_management_v1')"
    )


def _migrate_groups(conn: sqlite3.Connection) -> None:
    """Create `groups`, `group_members` and `group_kv`, empty (groups Stage 1).

    Markered (`groups_v1`), nothing backfilled: no group exists before an
    operator creates one. `schema.sql` would create the three on its own; the
    migration is here so an upgraded database is built from one copy of the
    DDL that a test holds equal to the fresh one.
    """
    for statement in _GROUPS_DDL:
        conn.execute(statement)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES ('groups_v1')"
        )
    except sqlite3.OperationalError:
        return  # marker table not created yet (very early fresh install)


_PROFILE_GENERATION_TABLE_DDL = (
    """CREATE TABLE IF NOT EXISTS profile_generation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    generation INTEGER NOT NULL DEFAULT 0
)""",
    "INSERT OR IGNORE INTO profile_generation (id, generation) VALUES (1, 0)",
)

_PROFILE_GENERATION_TRIGGER_DDL = tuple(
    f"CREATE TRIGGER IF NOT EXISTS user_profiles_gen_{suffix} "
    f"AFTER {event} ON user_profiles\n"
    "BEGIN UPDATE profile_generation SET generation = generation + 1 "
    "WHERE id = 1; END"
    for suffix, event in (("ai", "INSERT"), ("au", "UPDATE"), ("ad", "DELETE"))
)

# `UserConfig.briefings` is the same kind of snapshot, re-applied by the same
# refresh, so its table moves the same counter (#1088).
_BRIEFING_GENERATION_TRIGGER_DDL = tuple(
    f"CREATE TRIGGER IF NOT EXISTS briefing_configs_gen_{suffix} "
    f"AFTER {event} ON briefing_configs\n"
    "BEGIN UPDATE profile_generation SET generation = generation + 1 "
    "WHERE id = 1; END"
    for suffix, event in (("ai", "INSERT"), ("au", "UPDATE"), ("ad", "DELETE"))
)


#: Tables whose ids are stream cursors, so an id must never be handed out
#: twice (ISSUE-1162). Without `AUTOINCREMENT` SQLite gives a deleted newest
#: row's id to the next insert, and a reader holding `id > cursor` never sees
#: it. `id_high_water` keeps the highest id each table has issued; the insert
#: paths take the next one from it (`_NEXT_MESSAGE_ID`), and a trigger keeps it
#: current for any writer that does not.
_ID_HIGH_WATER_TABLES = ("messages", "message_deletions")

_ID_HIGH_WATER_TABLE_DDL = """CREATE TABLE IF NOT EXISTS id_high_water (
    name    TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL
)"""

_ID_HIGH_WATER_TRIGGER_DDL = tuple(
    f"CREATE TRIGGER IF NOT EXISTS {table}_id_high_water AFTER INSERT ON {table}\n"
    f"BEGIN UPDATE id_high_water SET last_id = new.id "
    f"WHERE name = '{table}' AND last_id < new.id; END"
    for table in _ID_HIGH_WATER_TABLES
)

_ID_HIGH_WATER_TABLE_SEEDS = tuple(
    f"INSERT OR IGNORE INTO id_high_water (name, last_id) "
    f"SELECT '{table}', COALESCE(MAX(id), 0) FROM {table}"
    for table in _ID_HIGH_WATER_TABLES
)


def _next_id_sql(table: str) -> str:
    # The table's own MAX(id) as well, so a counter that somehow fell behind
    # costs nothing rather than a primary-key collision. No counter row yields
    # NULL, which SQLite answers with its own rowid choice: the old behaviour.
    return (
        f"(SELECT MAX(h.last_id, (SELECT COALESCE(MAX(id), 0) FROM {table})) + 1 "
        f"FROM id_high_water h WHERE h.name = '{table}')"
    )


_NEXT_MESSAGE_ID = _next_id_sql("messages")
_NEXT_MESSAGE_DELETION_ID = _next_id_sql("message_deletions")


#: The framework database's creation id (ISSUE-1144): a random id stamped once,
#: never changed by init, so a database recreated over a lost one reads as a
#: different database to the backup guard however many rows it holds.
#: `schema.sql` runs the same statements on every init, which is what stamps
#: an existing database the first time a release with it starts.
CREATION_ID_DDL = (
    """CREATE TABLE IF NOT EXISTS db_creation (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    creation_id TEXT NOT NULL,
    stamped_at  TEXT NOT NULL DEFAULT (datetime('now'))
)""",
    "INSERT OR IGNORE INTO db_creation (id, creation_id) VALUES (1, lower(hex(randomblob(16))))",
)

#: A new id for a byte copy of another database; the test template's copies.
RESTAMP_CREATION_ID = (
    "UPDATE db_creation SET creation_id = lower(hex(randomblob(16))), "
    "stamped_at = datetime('now') WHERE id = 1"
)


def read_creation_id(conn: sqlite3.Connection) -> str | None:
    """The database's creation id, or None for one no release with it has
    initialised (or that is not an istota framework database at all)."""
    try:
        row = conn.execute("SELECT creation_id FROM db_creation WHERE id = 1").fetchone()
    except sqlite3.DatabaseError:
        return None
    return row[0] if row else None


def stamp_creation_id(conn: sqlite3.Connection) -> str:
    """Stamp a creation id if the database has none, and return its id.
    The caller commits."""
    for statement in CREATION_ID_DDL:
        conn.execute(statement)
    return read_creation_id(conn)


def _migrate_id_high_water(conn: sqlite3.Connection) -> None:
    """Create `id_high_water`, its triggers, and seed each row from MAX(id).

    Idempotent with no marker: `CREATE ... IF NOT EXISTS` and `INSERT OR
    IGNORE`, so an existing counter is never lowered and no other row is read
    for anything but its MAX(id). Each trigger is created before its seed, so
    a row another process inserts in between is in the MAX the seed reads. A
    table not created yet is left to `schema.sql`, which carries the same DDL.
    Errors are not swallowed: the message backfills later in the migrations
    insert through `_NEXT_MESSAGE_ID`, and the unified-rooms fold treats a
    "no such table" there as an absent legacy table and marks itself done.
    """
    conn.execute(_ID_HIGH_WATER_TABLE_DDL)
    for table, trigger, seed in zip(
        _ID_HIGH_WATER_TABLES, _ID_HIGH_WATER_TRIGGER_DDL, _ID_HIGH_WATER_TABLE_SEEDS,
    ):
        present = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,),
        ).fetchone()
        if present:
            conn.execute(trigger)
            conn.execute(seed)


def _migrate_profile_generation(conn: sqlite3.Connection) -> None:
    """Create `profile_generation` and the triggers that bump it.

    Pure DDL plus an `INSERT OR IGNORE`, so idempotent with no marker row, and
    safe inside whatever transaction the migrations before it left open (the
    `_migrate_notifications` reasoning). The triggers need `user_profiles` and
    `briefing_configs`, which a fresh database does not have yet at this point;
    there `schema.sql` creates all of it a moment later, so they are skipped
    rather than failed. Kept equal to the block beside `user_profiles` in
    `schema.sql`.
    """
    try:
        for statement in _PROFILE_GENERATION_TABLE_DDL:
            conn.execute(statement)
        for table, triggers in (
            ("user_profiles", _PROFILE_GENERATION_TRIGGER_DDL),
            ("briefing_configs", _BRIEFING_GENERATION_TRIGGER_DDL),
        ):
            present = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if present:
                for statement in triggers:
                    conn.execute(statement)
    except sqlite3.OperationalError as e:
        # The next boot retries; until then profile edits reach a running
        # process only on restart, which is the behaviour before this table.
        logger.warning("profile_generation migration failed: %s", e)


_USER_PROFILE_MANAGED_FIELDS_DDL = """CREATE TABLE IF NOT EXISTS user_profile_managed_fields (
    user_id TEXT NOT NULL,
    field TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, field)
)"""


def _migrate_user_profile_managed_fields(conn: sqlite3.Connection) -> None:
    """Create `user_profile_managed_fields` on an existing database.

    Pure DDL, idempotent with no marker, the `_migrate_profile_generation`
    shape. Kept equal to the table in `schema.sql`. Until it exists every
    reader treats a user as having no managed fields, which is the behaviour
    before the table.
    """
    try:
        conn.execute(_USER_PROFILE_MANAGED_FIELDS_DDL)
    except sqlite3.OperationalError as e:
        logger.warning("user_profile_managed_fields migration failed: %s", e)


def _migrate_mobile_auth_requests(conn: sqlite3.Connection) -> None:
    """Add handoffs without committing the caller's transaction."""
    conn.execute("""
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
        )
    """)
    _add_columns(conn, "web_mobile_auth_requests", {"session_started_at": "INTEGER"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_mobile_auth_expiry ON web_mobile_auth_requests(expires_at)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_mobile_auth_code ON web_mobile_auth_requests(code_digest)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_mobile_auth_source ON web_mobile_auth_requests(source, expires_at)")


def _migrate_mobile_pairings(conn: sqlite3.Connection) -> None:
    """Add QR sign-in codes without committing the caller's transaction."""
    conn.execute("""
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
        )
    """)
    _add_columns(conn, "web_mobile_pairings", {"session_started_at": "INTEGER"})
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_mobile_pairings_user ON web_mobile_pairings(user_id, expires_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_web_mobile_pairings_expiry ON web_mobile_pairings(expires_at)")


def _migrate_push_tables(conn: sqlite3.Connection) -> None:
    """Create push state without committing the caller's transaction."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_devices (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'ios',
            token TEXT NOT NULL,
            environment TEXT NOT NULL,
            app_version TEXT NOT NULL DEFAULT '',
            last_badge INTEGER NOT NULL DEFAULT -1,
            last_error TEXT,
            created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
            last_seen_at TEXT,
            UNIQUE (token, environment)
        )
    """)
    _add_columns(conn, "push_devices", {
        "auth_method": "TEXT", "auth_epoch": "INTEGER", "auth_session_id": "TEXT",
        "connection_binding": "TEXT", "connection_generation": "INTEGER",
        "private_version": "INTEGER", "private_content": "TEXT", "encryption_public_key": "TEXT",
        "encryption_key_id": "TEXT", "sender_key_id": "TEXT", "push_generation": "TEXT",
        "relay_route_id": "TEXT", "relay_credential_ref": "TEXT", "relay_lease_expires_at": "INTEGER",
        "relay_url": "TEXT", "enrollment_state": "TEXT NOT NULL DEFAULT 'active'",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS idx_push_devices_user ON push_devices (user_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_state (
            user_id TEXT PRIMARY KEY,
            last_pushed_message_id INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_relay_revocations (
            route_id TEXT PRIMARY KEY,
            credential_ref TEXT NOT NULL,
            relay_url TEXT NOT NULL,
            next_attempt_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            expires_at INTEGER NOT NULL,
            last_error TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_push_relay_revocations_due ON push_relay_revocations (next_attempt_at)"
    )


def _migrate_location_ingest_tokens(conn: sqlite3.Connection) -> None:
    """Create the per-device ingest token table without committing the caller's transaction.

    Pure DDL, all `IF NOT EXISTS`; kept in step with its block in `schema.sql`.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS location_ingest_tokens (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            token_tail TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('app', 'code')),
            device_id TEXT,
            label TEXT NOT NULL,
            created_at TEXT NOT NULL,
            last_used_at TEXT
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_location_ingest_tokens_device"
        " ON location_ingest_tokens(user_id, device_id) WHERE device_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_location_ingest_tokens_user ON location_ingest_tokens(user_id)"
    )

def _migrate_quick_note_keys(conn: sqlite3.Connection) -> None:
    """Create the quick note idempotency table. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS quick_note_keys (
            user_id TEXT NOT NULL,
            client_note_id TEXT NOT NULL,
            path TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            PRIMARY KEY (user_id, client_note_id)
        )
    """)


def _migrate_shared_sources(conn: sqlite3.Connection) -> None:
    """Create the open-protocol shared sources table. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shared_sources (
            id INTEGER PRIMARY KEY,
            user_id TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('ics_feed', 'ocm_share')),
            state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'declined', 'revoked', 'error')),
            remote_host TEXT NOT NULL,
            remote_key TEXT NOT NULL,
            access TEXT NOT NULL DEFAULT 'read' CHECK (access IN ('read', 'write')),
            extras TEXT,
            error_count INTEGER NOT NULL DEFAULT 0,
            last_reason TEXT,
            last_ok_at TEXT,
            next_poll_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (user_id, kind, remote_key)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shared_sources_due"
        " ON shared_sources(kind, state, next_poll_at)"
    )


def _migrate_shared_feed_cache(conn: sqlite3.Connection) -> None:
    """Create the ICS feed cache table. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS shared_feed_cache (
            source_id INTEGER PRIMARY KEY,
            body BLOB NOT NULL,
            etag TEXT,
            last_modified TEXT,
            fetched_at TEXT NOT NULL
        )
    """)


def _migrate_istota_events(conn: sqlite3.Connection) -> None:
    """Create Istota's own calendar and its feed tokens. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS istota_events (
            id INTEGER PRIMARY KEY,
            user_id TEXT NOT NULL,
            uid TEXT NOT NULL UNIQUE,
            sequence INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
            summary TEXT NOT NULL,
            description TEXT,
            location TEXT,
            dtstart TEXT NOT NULL,
            dtend TEXT,
            all_day INTEGER NOT NULL DEFAULT 0,
            attendee_status TEXT,
            invite_status TEXT,
            created_by_task INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            cancelled_at TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_istota_events_user ON istota_events(user_id, status)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS calendar_feed_tokens (
            user_id TEXT PRIMARY KEY,
            token_sha256 TEXT NOT NULL UNIQUE,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            last_used_at TEXT
        )
    """)


def _migrate_received_invitations(conn: sqlite3.Connection) -> None:
    """Create the store of invitations other people sent a user. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS received_invitations (
            id INTEGER PRIMARY KEY,
            user_id TEXT NOT NULL,
            uid TEXT NOT NULL,
            organizer TEXT NOT NULL,
            sequence INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
            summary TEXT,
            description TEXT,
            location TEXT,
            dtstart TEXT,
            dtend TEXT,
            all_day INTEGER NOT NULL DEFAULT 0,
            message_id TEXT,
            received_at TEXT NOT NULL DEFAULT (datetime('now')),
            calendar TEXT,
            UNIQUE (user_id, uid, organizer)
        )
    """)
    _add_columns(conn, "received_invitations", {"calendar": "TEXT"})


def _backfill_received_invitation_calendars(conn: sqlite3.Connection) -> None:
    """Give every received invitation with no ``calendar`` one built from its flat columns.

    No marker: ``calendar IS NULL`` is the selection, so a second run changes
    nothing. A row `itip.legacy_calendar` cannot build is logged by id and
    left NULL, which the reader takes as no events.
    """
    from istota.sharing import itip

    cursor = conn.execute(
        "SELECT id, uid, sequence, summary, description, location, dtstart, dtend, all_day,"
        " received_at FROM received_invitations WHERE calendar IS NULL"
    )
    # By name from the cursor, so a caller's plain connection reads the same.
    names = [d[0] for d in cursor.description]
    rows = [dict(zip(names, values)) for values in cursor.fetchall()]
    filled = 0
    for row in rows:
        try:
            calendar = itip.legacy_calendar(row).decode()
        except Exception:  # noqa: BLE001 - one unreadable row leaves the rest to fill
            logger.warning("Received invitation %d: no calendar could be built from its columns", row["id"])
            continue
        conn.execute(
            "UPDATE received_invitations SET calendar = ? WHERE id = ? AND calendar IS NULL",
            (calendar, row["id"]),
        )
        filled += 1
    if filled:
        # Release the write lock before the ALTERs below, as at ISSUE-768.
        conn.commit()


def _migrate_device_tokens(conn: sqlite3.Connection) -> None:
    """Create the native-action device token table. Pure DDL, kept in step with `schema.sql`."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS device_tokens (
            id INTEGER PRIMARY KEY,
            user_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            token_tail TEXT NOT NULL,
            scopes TEXT NOT NULL,
            label TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            last_used_at TEXT,
            UNIQUE (user_id, device_id)
        )
    """)
    _add_columns(conn, "device_tokens", {"auth_method": "TEXT", "auth_epoch": "INTEGER"})


def _migrate_correspondent_scopes(conn: sqlite3.Connection) -> None:
    """What a user's correspondents' turns keep beyond the default. NULL is none,
    so every row that predates the column stays at the default set."""
    _add_columns(conn, "user_profiles", {"correspondent_scopes": "TEXT"})


def _migrate_weak_turn_scopes(conn: sqlite3.Connection) -> None:
    """What a user's weak-surface (SMS) turns keep beyond the default. NULL is
    none, so every row that predates the column stays at the default set."""
    _add_columns(conn, "user_profiles", {"weak_turn_scopes": "TEXT"})


def _migrate_relics_data_version(conn: sqlite3.Connection) -> None:
    """The counter an open relic compares, so that it can say its entries changed elsewhere."""
    _add_columns(conn, "relics", {"data_version": "INTEGER NOT NULL DEFAULT 0"})


def _migrate_relic_share_audience(conn: sqlite3.Connection) -> None:
    """Whether a share has a link and whether its readers share entries. An older share is a link alone."""
    _add_columns(conn, "relic_shares", {
        "by_link": "INTEGER NOT NULL DEFAULT 1",
        "together": "INTEGER NOT NULL DEFAULT 0",
    })


def _migrate_notifications_push_pending(conn: sqlite3.Connection) -> None:
    _add_columns(conn, "notifications", {"push_pending": "INTEGER NOT NULL DEFAULT 0"})


def _migrate_email_aliases(conn: sqlite3.Connection) -> None:
    """Create the alias tables on existing DBs: pure DDL, as `_migrate_notifications` is.

    Kept in step with `schema.sql`, which has the column commentary, by
    `tests/test_mail_aliases.py`.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS email_aliases (
            id INTEGER PRIMARY KEY, alias TEXT NOT NULL, user_id TEXT NOT NULL,
            service TEXT NOT NULL, purpose TEXT NOT NULL DEFAULT 'notify',
            status TEXT NOT NULL DEFAULT 'live', label TEXT,
            created_at TEXT DEFAULT (datetime('now')), revoked_at TEXT,
            window_opened_at TEXT, signup_task_id INTEGER, last_received_at TEXT,
            received_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE (alias), FOREIGN KEY (signup_task_id) REFERENCES tasks(id)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_email_aliases_user ON email_aliases(user_id)")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_email_aliases_signup ON email_aliases(user_id, service) "
        "WHERE purpose = 'signup' AND status != 'revoked'"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS alias_messages (
            id INTEGER PRIMARY KEY, alias_id INTEGER NOT NULL, user_id TEXT NOT NULL,
            sender_email TEXT NOT NULL, sender_domain TEXT NOT NULL, subject TEXT,
            body TEXT, body_blanked_at TEXT, message_id TEXT, "references" TEXT, reply_to TEXT,
            sign_in INTEGER NOT NULL DEFAULT 0, received_at TEXT DEFAULT (datetime('now')),
            FOREIGN KEY (alias_id) REFERENCES email_aliases(id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_alias_messages_alias ON alias_messages(alias_id, received_at)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sent_as (
            message_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, from_addr TEXT NOT NULL,
            sent_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sent_as_user ON sent_as(user_id, from_addr)")


def _migrate_notifications(conn: sqlite3.Connection) -> None:
    """Create the `notifications` inbox table and its indexes on existing DBs.

    Pure DDL, all `IF NOT EXISTS`, so it is idempotent and needs no marker row —
    there is nothing here that a second run could do twice, and no backfill to
    skip. It also wants no transaction of its own, which is what makes it safe
    wherever in the shared-connection list it sits: sqlite3's legacy
    `isolation_level` mode issues an implicit BEGIN for DML only, so these
    statements join whichever transaction the migrations before them left open
    instead of colliding with it (the ISSUE-261 shape). It reads and alters no
    existing table, so there is nothing for a failure here to leave half done.

    Kept in sync with the block at the end of `schema.sql`, which is what a
    fresh install gets. See there for the column and index commentary.
    """
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS notifications (
                push_pending INTEGER NOT NULL DEFAULT 0,
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id           TEXT NOT NULL,
                source            TEXT NOT NULL,
                dedup_key         TEXT NOT NULL,
                object_type       TEXT,
                object_id         TEXT,
                severity          TEXT NOT NULL DEFAULT 'info',
                actionable        INTEGER NOT NULL DEFAULT 0,
                title             TEXT NOT NULL,
                body              TEXT NOT NULL DEFAULT '',
                params            TEXT NOT NULL DEFAULT '{}',
                link              TEXT,
                room_token        TEXT,
                created_at        TEXT NOT NULL
                                  DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                updated_at        TEXT NOT NULL
                                  DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                last_delivered_at TEXT,
                occurrences       INTEGER NOT NULL DEFAULT 1,
                seen_at           TEXT,
                state             TEXT NOT NULL DEFAULT 'open',
                resolved_at       TEXT,
                resolved_by       TEXT,
                UNIQUE (user_id, source, dedup_key)
            )
        """)
        # Leads with `user_id` — see the schema.sql comment; without it every
        # per-user-module source resolves across users.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_user_state "
            "ON notifications (user_id, state, updated_at DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_notifications_object "
            "ON notifications (user_id, source, object_type, object_id)"
        )
    except sqlite3.OperationalError as e:
        # The next boot retries; the bell is empty until then rather than init
        # failing outright.
        logger.warning("notifications table migration failed, will retry: %s", e)


# The one-shot guard on `_backfill_notifications`.
_NOTIFICATIONS_BACKFILL_MARKER = "notifications_backfill_v1"


def _iso_z_from_sql_datetime(value: str | None) -> str:
    """A `datetime('now')` timestamp in the notifications table's ISO-Z form.

    Named for both formats on purpose. `web_app` has its own `_iso_z`, which
    takes a `datetime` and is the other half of the same hazard `web-ui.md`
    records: this database stores two timestamp spellings, `' '` sorts below
    `'T'`, and a bound built in the wrong one silently drops a boundary day.

    `tasks.created_at` and `outbound_drafts.created_at` store
    `YYYY-MM-DD HH:MM:SS`; `notifications.created_at` stores the ISO-Z
    millisecond form `iso_utc_now` writes. The column is compared
    lexicographically — by the two sweeps' bounds, by `ORDER BY updated_at`, and
    by `mark_seen`'s version check — so a second spelling in it would sort and
    compare against the first in ways nobody intended. Anything unparseable
    falls back to now: a first-seen date is worth having right and is not worth
    dropping an inbox row over.
    """
    text = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return parsed.strftime("%Y-%m-%dT%H:%M:%S.") + "000Z"
    return iso_utc_now()


def _backfill_notifications(conn: sqlite3.Connection) -> None:
    """Seed the inbox from the two queues that already exist (one-shot).

    Every task in `pending_confirmation` and every `outbound_drafts` row in
    `pending` is something waiting on a user *right now*. Before the inbox, the
    web UI showed both in two floating strips above the chat transcript; those
    come out in the same change as this, so without the backfill an upgrade
    silently empties a user's held queue — the objects stay parked, and nothing
    in the app says so.

    Three things this has to get right, all of them load-bearing:

    **The keys are the producers' own.** `source`, `dedup_key`, `object_type`
    and `object_id` all come from the resolver modules the producers call, not
    from strings retyped here. Idempotency is claimed from
    `UNIQUE (user_id, source, dedup_key)`, so one character of drift means every
    held item shows twice, permanently, with only one of the two closable — and
    the constraint that is supposed to catch it never fires, because the keys
    differ. `INSERT OR IGNORE` rather than the store's own `write_notification`:
    that call is a read-modify-write whose `open` branch bumps `occurrences`, and
    a backfill is not a second occurrence of the thing being notified about.

    **It commits the transaction it inherited before beginning its own.**
    `_run_migrations` shares one connection in Python's legacy `isolation_level`
    mode, where a DML statement — a zero-row UPDATE is enough — opens an implicit
    transaction and holds it open. `BEGIN IMMEDIATE` under one of those raises
    "cannot start a transaction within a transaction" on exactly the DBs with
    the most to lose, and passes on a fresh install: the ISSUE-261 shape, which
    shipped green and killed inbound email for two days. It wants its own
    transaction so the rows and the marker land together — a marker written over
    a half-inserted pass would strand the rest for good.

    **The title never comes from `tasks.prompt`.** For a gated email that column
    is the untrusted body the gate is withholding. It comes from
    `confirmations.describe`, which reads sender and subject off
    `processed_emails` and flattens both. `confirmations` imports this module,
    so the import is function-local.

    Nothing here delivers. A migration that pushed would fan every held item in
    the backlog out to Talk and ntfy at once, and `last_delivered_at` is left
    null so nothing later mistakes these for rows a user was told about.

    Two scope calls worth stating rather than leaving to be discovered:

    `pending` drafts only, not `sending`. A row stuck in `sending` is one whose
    process died between the claim and the finalize, and the resolver *does*
    render it — with a status note and only a Dismiss, because nobody can say
    whether the mail went out. Seeding it here would need a per-row `actionable`
    and a stored body that does not say "Nothing was sent", which the spec
    scoped to `pending` and this stage is not the place to widen. A pre-upgrade
    row in that state stays invisible; noted so somebody can decide it.

    The keys are the producers' own; the stored *text* deliberately is not
    everywhere. The daemon's draft producer names only the single recipient it
    held on, while this names the whole To/Cc set (Bcc by count) because the row
    is right here to read. Both are fallback text — the resolver rebuilds title
    and body from the live draft on every panel read — and the fuller one is the
    better fallback.

    Markered (`notifications_backfill_v1`) and structurally idempotent
    regardless. Any failure returns without writing the marker, so the next
    `istota init` retries the whole pass.
    """
    from . import confirmations  # noqa: PLC0415 — `confirmations` imports db
    from istota.mail import drafts  # noqa: PLC0415
    from istota.notifications.resolvers import confirmation as confirmation_source  # noqa: PLC0415
    from istota.notifications.resolvers import outbound_draft as draft_source  # noqa: PLC0415

    try:
        already = conn.execute(
            "SELECT 1 FROM _migration_state WHERE name = ?",
            (_NOTIFICATIONS_BACKFILL_MARKER,),
        ).fetchone()
    except sqlite3.OperationalError:
        # Not the fresh-install path — `_migration_state` is created earlier in
        # `_run_migrations`, on this same connection. Reaching here means an
        # earlier statement in that block already failed, so the honest move is
        # to do nothing and let the next run try again.
        return
    if already:
        return

    # Read before the write lock is taken, so a large backlog is not held over
    # the whole scan. Re-reading under the lock would buy nothing: the objects
    # can only stop being held, and `INSERT OR IGNORE` plus the resolvers'
    # close paths handle one that did.
    #
    # Every read below is inside this block, not only the two queries. The row
    # build calls `get_task` and `confirmations.describe`, both of which read —
    # and `describe` reads `processed_emails`, whose `uidvalidity` column is
    # created by a migration that logs and re-arms on failure rather than
    # raising. An unguarded build therefore turned that migration's documented
    # retry state into "no such column: uidvalidity" escaping out of
    # `_run_migrations`, which aborts `init_db` before `schema.sql` runs and so
    # kills every migration after this one. That is the ISSUE-261 blast radius
    # reached by a different road.
    rows: list[tuple] = []
    try:
        held_tasks = conn.execute(
            "SELECT id FROM tasks WHERE status = ? ORDER BY id",
            (confirmation_source.HELD_STATUS,),
        ).fetchall()
        # The statuses come from the modules that write them, never re-spelled
        # here — the same rule the resolvers state about their own literals, and
        # the other half of the keys being the producers' own.
        held_drafts = conn.execute(
            "SELECT id, user_id, to_addrs, cc_addrs, bcc_addrs, subject, "
            "       room_token, created_at "
            "  FROM outbound_drafts WHERE status = ? ORDER BY id",
            (drafts.STATUS_PENDING,),
        ).fetchall()
        rows = _notification_backfill_rows(
            conn, held_tasks, held_drafts, confirmations, confirmation_source,
            draft_source,
        )
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return  # fresh install — the tables arrive with schema.sql below
        logger.warning("notification backfill could not read the queues: %s", e)
        return
    except Exception as e:  # noqa: BLE001 — never be what aborts init_db
        logger.warning("notification backfill could not read the queues: %s", e)
        return

    _notification_backfill_write(conn, rows)


def _notification_backfill_rows(
    conn, held_tasks, held_drafts, confirmations, confirmation_source, draft_source,
) -> list[tuple]:
    """The rows to insert. Reads only; the caller owns the guard."""
    rows: list[tuple] = []
    now = iso_utc_now()
    for record in held_tasks:
        task = get_task(conn, record[0])
        if task is None or not task.user_id:
            continue
        rows.append((
            task.user_id,
            confirmation_source.SOURCE,
            confirmation_source.dedup_key(task.id),
            confirmation_source.OBJECT_TYPE,
            str(task.id),
            confirmation_source.SEVERITY,
            confirmations.describe(conn, task),
            confirmation_source.body_for(task.confirmation_prompt),
            # Deliberately null, unlike the draft rows below. `room_token` is
            # provenance and nothing reads it yet; the two producers disagree
            # about it (the email gate writes none), and a held task's
            # `conversation_token` may be a synthetic thread hash naming no room
            # at all — which is the case the strips existed for. A guess is
            # worse than the absence.
            None,
            _iso_z_from_sql_datetime(task.created_at),
            now,
        ))
    for record in held_drafts:
        user_id = record["user_id"]
        if not user_id:
            # `notifications.user_id` is NOT NULL and the panel is per-user, so
            # a row nobody owns is unreachable — writing one would only fail
            # the pass that rescues everybody else's.
            logger.warning(
                "notification backfill skipped draft %s: no user", record["id"],
            )
            continue
        to_addrs = _json_list(record["to_addrs"])
        # To and Cc by address, Bcc by count only — `!drafts`' rule, and the
        # same reason: a row's stored text can be delivered into a shared room.
        recipients = draft_source.visible_recipients(
            to_addrs,
            _json_list(record["cc_addrs"]),
            _json_list(record["bcc_addrs"]),
        )
        rows.append((
            user_id,
            draft_source.SOURCE,
            draft_source.dedup_key(record["id"]),
            draft_source.OBJECT_TYPE,
            str(record["id"]),
            draft_source.SEVERITY,
            draft_source.title_for(to_addrs[0] if to_addrs else ""),
            draft_source.delivery_body_for(
                record["subject"], record["id"], recipients,
            ),
            record["room_token"],
            _iso_z_from_sql_datetime(record["created_at"]),
            now,
        ))
    return rows


def _notification_backfill_write(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """Insert the rows and stamp the marker, in one transaction of our own."""
    # See the docstring: commit the inherited transaction, then take our own.
    if conn.in_transaction:
        conn.commit()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.executemany(
            "INSERT OR IGNORE INTO notifications "
            "(user_id, source, dedup_key, object_type, object_id, severity, "
            " actionable, title, body, room_token, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
            rows,
        )
        # `OR IGNORE` is here for `UNIQUE (user_id, source, dedup_key)`, but it
        # swallows NOT NULL and CHECK too — and the marker below lands in the
        # same transaction, so a row dropped for any other reason is stranded
        # for good with nothing said. Every skip is a duplicate today; counting
        # them is what makes the day one is not into something greppable rather
        # than an item silently missing from somebody's bell.
        #
        # `rowcount` is -1 when the driver will not say (an empty `executemany`
        # among others), which is "unknown", not "none written" — so treat it as
        # no information rather than letting it report a negative skip and a
        # negative seed.
        inserted = cursor.rowcount
        skipped = len(rows) - inserted if inserted >= 0 else 0
        if skipped > 0:
            logger.warning(
                "notification backfill skipped %d of %d row(s); expected only "
                "rows a producer had already written", skipped, len(rows),
            )
        conn.execute(
            "INSERT OR IGNORE INTO _migration_state (name) VALUES (?)",
            (_NOTIFICATIONS_BACKFILL_MARKER,),
        )
        conn.execute("COMMIT")
        # Rows written, not rows offered. `OR IGNORE` means the two differ on
        # the path `test_a_second_run_before_the_marker_lands_is_still_one_row`
        # drives, where every row is a duplicate and none is inserted — and a
        # log line claiming to have seeded them is one an operator would read as
        # proof the queue came across.
        written = inserted if inserted >= 0 else len(rows)
        if written > 0:
            logger.info("notification backfill seeded %d held item(s)", written)
    except sqlite3.Error as e:
        # `sqlite3.Error`, not OperationalError alone: an IntegrityError out of
        # the insert would otherwise escape and abort `init_db` outright.
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        logger.warning(
            "notification backfill failed and was rolled back; the held queue "
            "is unchanged and the backfill will be retried: %s", e,
        )


def _json_list(value) -> list[str]:
    """A stored JSON array of addresses, or an empty list."""
    try:
        parsed = json.loads(value or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    return [a for a in parsed if isinstance(a, str)] if isinstance(parsed, list) else []


def list_tasks(
    conn: sqlite3.Connection,
    status: str | None = None,
    user_id: str | None = None,
    limit: int = 50,
) -> list[Task]:
    """List tasks with optional filters."""
    query = "SELECT * FROM tasks WHERE 1=1"
    params: list = []

    if status:
        query += " AND status = ?"
        params.append(status)
    if user_id:
        query += " AND user_id = ?"
        params.append(user_id)

    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    cursor = conn.execute(query, params)
    return [_row_to_task(row) for row in cursor.fetchall()]


def is_email_processed(
    conn: sqlite3.Connection, email_id: str, uidvalidity: int = 0,
) -> bool:
    """Check if an email has already been processed.

    Scoped to the UID's namespace: the same UID under a different UIDVALIDITY
    is a different message, not a duplicate (ISSUE-250).
    """
    cursor = conn.execute(
        "SELECT 1 FROM processed_emails WHERE uidvalidity = ? AND email_id = ?",
        (uidvalidity, email_id),
    )
    return cursor.fetchone() is not None


def get_email_poll_cursor(
    conn: sqlite3.Connection, folder: str,
) -> tuple[int, int] | None:
    """`(uidvalidity, last_uid)` for a polled folder, or None if never polled."""
    row = conn.execute(
        "SELECT uidvalidity, last_uid FROM email_poll_state WHERE folder = ?",
        (folder,),
    ).fetchone()
    if row is None:
        return None
    return (row["uidvalidity"], row["last_uid"])


def set_email_poll_cursor(
    conn: sqlite3.Connection, folder: str, uidvalidity: int, last_uid: int,
) -> None:
    """Record how far the inbound poll has walked this folder."""
    conn.execute(
        """
        INSERT INTO email_poll_state (folder, uidvalidity, last_uid, updated_at)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT(folder) DO UPDATE SET
            uidvalidity = excluded.uidvalidity,
            last_uid = excluded.last_uid,
            updated_at = excluded.updated_at
        """,
        (folder, uidvalidity, last_uid),
    )


def highest_processed_uid(
    conn: sqlite3.Connection, uidvalidity: int,
) -> int | None:
    """Highest UID already in the ledger for a namespace, or None if empty.

    `CAST` because `email_id` is TEXT — a lexicographic MAX puts "9" above
    "10". Rows whose id is not a number sort to 0 and cannot win.
    """
    row = conn.execute(
        "SELECT MAX(CAST(email_id AS INTEGER)) AS top FROM processed_emails "
        "WHERE uidvalidity = ?",
        (uidvalidity,),
    ).fetchone()
    if row is None or row["top"] is None:
        return None
    return int(row["top"])


def adopt_legacy_email_namespace(
    conn: sqlite3.Connection, uidvalidity: int,
) -> int:
    """Move pre-ISSUE-250 ledger rows into the namespace they were written in.

    Rows that predate the UIDVALIDITY column carry 0, the "not reported"
    namespace. Left there, the first poll after the upgrade would find no
    match for any real UID and re-ingest every message still in the mailbox as
    a new task — a task storm on deploy, which is the opposite of the fix.

    They were written against this same server, so the validity now observed is
    the one they belong to. Claiming that is a one-time act, done only on the
    first poll of a folder (no cursor row yet), which is also why it cannot
    swallow a genuine mailbox recreation: after this runs, a later validity
    change finds the rows namespaced and correctly treats the new UIDs as new
    mail. Returns the number of rows adopted.
    """
    if not uidvalidity:
        return 0
    cursor = conn.execute(
        "UPDATE processed_emails SET uidvalidity = ? WHERE uidvalidity = 0",
        (uidvalidity,),
    )
    return cursor.rowcount or 0


@dataclass(frozen=True)
class SignupFiled:
    task_id: int | None
    notify: bool


def reserve_signup_tag(conn: sqlite3.Connection, user_id: str, slug: str) -> bool:
    """Claim a tail before vault I/O; pending rows never accept inbound mail."""
    if not is_scopable_user_id(user_id) or not re.fullmatch(r"[a-z0-9_]+", slug):
        return False
    try:
        conn.execute(
            "INSERT INTO signup_tags (tag, user_id, slug, opened_at) VALUES (?, ?, ?, NULL)",
            (f"{user_id}+{slug}", user_id, slug),
        )
    except sqlite3.IntegrityError:
        return False
    return True


def reconcile_stale_signup_tag(
    conn: sqlite3.Connection, user_id: str, slug: str, *, present_in_vault: bool,
) -> bool:
    """Recover a pending reservation after its lease, under the private vault lock.

    Return whether this call acquired a fresh reservation. A prior completed
    vault write opens the old tag, so its address remains able to receive mail.
    """
    row = conn.execute(
        "SELECT reserved_at FROM signup_tags WHERE user_id = ? AND slug = ? "
        "AND opened_at IS NULL AND closed_at IS NULL",
        (user_id, slug),
    ).fetchone()
    if row is None or row[0] is None:
        return False
    if conn.execute("SELECT ? <= datetime('now', '-5 minutes')", (row[0],)).fetchone()[0] != 1:
        return False
    if present_in_vault:
        activate_signup_tag(conn, user_id, slug)
        return False
    cancel_signup_tag(conn, user_id, slug)
    return reserve_signup_tag(conn, user_id, slug)


def activate_signup_tag(conn: sqlite3.Connection, user_id: str, slug: str) -> bool:
    cursor = conn.execute(
        "UPDATE signup_tags SET opened_at = datetime('now') "
        "WHERE user_id = ? AND slug = ? AND opened_at IS NULL AND closed_at IS NULL",
        (user_id, slug),
    )
    return cursor.rowcount == 1


def cancel_signup_tag(conn: sqlite3.Connection, user_id: str, slug: str) -> None:
    conn.execute(
        "DELETE FROM signup_tags WHERE user_id = ? AND slug = ? AND opened_at IS NULL",
        (user_id, slug),
    )


def close_signup_tag(conn: sqlite3.Connection, user_id: str, slug: str) -> None:
    conn.execute(
        "UPDATE signup_tags SET closed_at = datetime('now') "
        "WHERE user_id = ? AND slug = ? AND closed_at IS NULL",
        (user_id, slug),
    )


def close_missing_signup_tags(conn: sqlite3.Connection, user_id: str, present: set[str]) -> int:
    """Close tags whose password name a complete vault read no longer holds."""
    rows = list(conn.execute(
        "SELECT slug FROM signup_tags WHERE user_id = ? AND opened_at IS NOT NULL "
        "AND closed_at IS NULL", (user_id,),
    ))
    closed = 0
    for row in rows:
        if f"generated_{row['slug']}" not in present:
            close_signup_tag(conn, user_id, row["slug"])
            closed += 1
    return closed


def signup_tag(conn: sqlite3.Connection, tail: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT tag, user_id, slug, opened_at, task_minted_at FROM signup_tags "
        "WHERE tag = ? AND opened_at IS NOT NULL AND closed_at IS NULL", (tail,),
    ).fetchone()


def signup_inbox(conn: sqlite3.Connection, user_id: str, slug: str) -> list[sqlite3.Row] | None:
    tag = conn.execute(
        "SELECT tag FROM signup_tags WHERE user_id = ? AND slug = ?",
        (user_id, slug),
    ).fetchone()
    if tag is None:
        return None
    return list(conn.execute(
        "SELECT sender, subject, body, received_at FROM signup_emails "
        "WHERE tag = ? ORDER BY id", (tag[0],),
    ))


def signup_window_open(opened_at: str | None, window_minutes: int) -> bool:
    """Whether mail to a signup address opened at ``opened_at`` may still start a task."""
    if not opened_at or window_minutes <= 0:
        return False
    age = datetime.now(timezone.utc).replace(tzinfo=None) - datetime.fromisoformat(opened_at)
    return age < timedelta(minutes=window_minutes)


def create_signup_task(conn: sqlite3.Connection, user_id: str, slug: str) -> int:
    """The task that completes a confirmation, for a plus tag and an alias alike.

    ``slug`` was checked before its address was opened, and the prompt carries no
    header or body field from the inbound message.
    """
    return create_task(
        conn, user_id=user_id, source_type="signup",
        prompt=f"A confirmation arrived for signup {slug}. Read it with "
               f"email signup-inbox --slug {slug} and complete the confirmation.",
    )


def file_signup_email(
    conn: sqlite3.Connection, tail: str, *, sender: str, subject: str,
    body: str, window_minutes: int,
) -> SignupFiled | None:
    """File a message and mint at most one task, inside the opening window."""
    tag = signup_tag(conn, tail)
    if tag is None:
        return None
    count = conn.execute(
        "SELECT COUNT(*) FROM signup_emails WHERE tag = ?", (tail,),
    ).fetchone()[0]
    if count >= 100:
        raise ValueError("signup inbox is full")
    # Cap both characters and bytes; malformed MIME and long subjects cannot
    # turn the framework DB into an unbounded message store.
    def bounded(value: str) -> str:
        return value.encode("utf-8", "replace")[:65536].decode("utf-8", "ignore")

    conn.execute(
        "INSERT INTO signup_emails (tag, user_id, sender, subject, body) "
        "VALUES (?, ?, ?, ?, ?)",
        (tail, tag["user_id"], bounded(sender), bounded(subject), bounded(body)),
    )
    if tag["task_minted_at"] is None and signup_window_open(tag["opened_at"], window_minutes):
        task_id = create_signup_task(conn, tag["user_id"], tag["slug"])
        conn.execute(
            "UPDATE signup_tags SET task_minted_at = datetime('now') WHERE tag = ?",
            (tail,),
        )
        return SignupFiled(task_id, False)
    return SignupFiled(None, True)


def prune_signup_bodies(conn: sqlite3.Connection, retention_days: int) -> int:
    cursor = conn.execute(
        "UPDATE signup_emails SET body = '' WHERE body != '' "
        "AND received_at < datetime('now', ?)",
        (f"-{max(0, retention_days)} days",),
    )
    return cursor.rowcount


#: The user id in a row that outlives its removed account: a ledger row, a usage
#: row, the other person's half of a relay. A slash, so that no account can be
#: created under it (`user_scope.is_scopable_user_id`).
REMOVED_USER = "/removed"

#: The same id as the owner of mail (`processed_emails`, `sent_emails`).
REMOVED_MAIL_OWNER = REMOVED_USER


def mark_email_processed(
    conn: sqlite3.Connection,
    email_id: str,
    sender_email: str,
    subject: str | None = None,
    thread_id: str | None = None,
    message_id: str | None = None,
    references: str | None = None,
    user_id: str | None = None,
    task_id: int | None = None,
    routing_method: str | None = None,
    uidvalidity: int = 0,
    recipients: str | None = None,
    host_asked: bool = False,
    in_reply_to: str | None = None,
    mail_meta: dict | None = None,
    attachments_held: bool = False,
    answered_unknown: bool = False,
    recipient: str | None = None,
    recipient_source: str | None = None,
    stranger_run: str | None = None,
    no_run_reason: str | None = None,
    classifier_answer: str | None = None,
    released_by: str | None = None,
) -> int:
    """Record a processed email, keyed by (uidvalidity, email_id).

    ``recipients`` is the message's To and Cc as a JSON list; ``thread_id`` is
    the room token for a message on an email thread room. ``host_asked`` marks
    the host's own authenticated, addressed question there (ISSUE-607).
    ``mail_meta`` is the card metadata a held mail's approval copies onto its
    room row (`mail_card.received_mail_meta`). ``attachments_held`` marks a held
    mail whose attachments were left in the mailbox until it is approved.
    ``answered_unknown`` marks first contact run without asking because the
    user answers unknown senders. ``recipient`` and ``recipient_source`` are the
    ``address`` and ``source`` of `mail.ownership.classify_recipient`'s answer.

    ``stranger_run``, ``no_run_reason`` and ``classifier_answer`` are
    `mail.stranger_limits`' record of a mail on an account that answers
    strangers, and ``released_by`` the person who asked for it to be answered
    after it was filed (`mail.filed_mail`). Such a mail is read a second time,
    so its first row gives way to this one.
    """
    conn.execute(
        "DELETE FROM processed_emails WHERE uidvalidity = ? AND email_id = ? "
        "AND task_id IS NULL AND released_by IS NOT NULL",
        (uidvalidity, email_id),
    )
    cursor = conn.execute(
        """
        INSERT INTO processed_emails (uidvalidity, email_id, sender_email, subject, thread_id, message_id, "references", user_id, task_id, routing_method, recipients, host_asked, in_reply_to, mail_meta, attachments_held, answered_unknown, recipient, recipient_source, stranger_run, no_run_reason, classifier_answer, released_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (uidvalidity, email_id, sender_email, subject, thread_id, message_id, references, user_id, task_id, routing_method, recipients, int(bool(host_asked)), in_reply_to,
         json.dumps(mail_meta) if mail_meta is not None else None, int(bool(attachments_held)),
         int(bool(answered_unknown)), recipient, recipient_source,
         stranger_run, no_run_reason, classifier_answer, released_by),
    )
    return cursor.fetchone()[0]


def get_email_for_task(conn: sqlite3.Connection, task_id: int) -> ProcessedEmail | None:
    """Get the original email info for a task."""
    cursor = conn.execute(
        """
        SELECT id, uidvalidity, email_id, sender_email, subject, thread_id, message_id, "references", user_id, task_id, processed_at, routing_method,
               recipient, recipient_source
        FROM processed_emails
        WHERE task_id = ?
        """,
        (task_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return ProcessedEmail(
        id=row["id"],
        email_id=row["email_id"],
        sender_email=row["sender_email"],
        subject=row["subject"],
        thread_id=row["thread_id"],
        message_id=row["message_id"],
        references=row["references"],
        user_id=row["user_id"],
        task_id=row["task_id"],
        processed_at=row["processed_at"],
        routing_method=row["routing_method"],
        uidvalidity=row["uidvalidity"],
        recipient=row["recipient"],
        recipient_source=row["recipient_source"],
    )


# ============================================================================
# Sent email tracking (outbound emails for emissary thread matching)
# ============================================================================


def record_sent_email(
    conn: sqlite3.Connection,
    user_id: str,
    message_id: str,
    to_addr: str,
    subject: str | None = None,
    task_id: int | None = None,
    thread_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    conversation_token: str | None = None,
    talk_delivery_token: str | None = None,
    origin_target: str | None = None,
) -> int:
    """Record an outbound email for thread matching.

    One sent as an alias (`mail.aliases.sent_as_alias`) is kept without the
    room it was asked for in: an answer to it has no thread to go back to,
    whatever the caller, or a file a task wrote, says.
    """
    from istota.mail.aliases import sent_as_alias

    if sent_as_alias(conn, [message_id]):
        conversation_token = talk_delivery_token = origin_target = None
    cursor = conn.execute(
        """
        INSERT INTO sent_emails
            (user_id, task_id, message_id, to_addr, subject, thread_id,
             in_reply_to, "references", conversation_token, talk_delivery_token,
             origin_target)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (user_id, task_id, message_id, to_addr, subject, thread_id,
         in_reply_to, references, conversation_token, talk_delivery_token,
         origin_target),
    )
    return cursor.fetchone()[0]


def sent_email_recorded(
    conn: sqlite3.Connection, *, user_id: str, task_id: int, message_id: str,
) -> bool:
    """Whether this task's send of ``message_id`` is recorded already."""
    return conn.execute(
        "SELECT 1 FROM sent_emails WHERE message_id = ? AND user_id = ? AND task_id = ? LIMIT 1",
        (message_id, user_id, task_id),
    ).fetchone() is not None


def find_sent_email_by_message_id(
    conn: sqlite3.Connection,
    message_id: str,
) -> SentEmail | None:
    """Look up a sent email by its Message-ID (for In-Reply-To matching)."""
    cursor = conn.execute(
        """
        SELECT id, user_id, task_id, message_id, to_addr, subject, thread_id,
               in_reply_to, "references", conversation_token, sent_at,
               talk_delivery_token, origin_target
        FROM sent_emails
        WHERE message_id = ?
        """,
        (message_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return SentEmail(
        id=row["id"],
        user_id=row["user_id"],
        task_id=row["task_id"],
        message_id=row["message_id"],
        to_addr=row["to_addr"],
        subject=row["subject"],
        thread_id=row["thread_id"],
        in_reply_to=row["in_reply_to"],
        references=row["references"],
        conversation_token=row["conversation_token"],
        sent_at=row["sent_at"],
        talk_delivery_token=row["talk_delivery_token"] if "talk_delivery_token" in row.keys() else None,
        origin_target=row["origin_target"] if "origin_target" in row.keys() else None,
    )


def list_sent_message_ids(
    conn: sqlite3.Connection,
    user_id: str,
    limit: int = 50,
) -> list[str]:
    """Message-IDs this user's outbound mail went out under, most recent first.

    Feeds the thread arm of the read-side ``--scope mine`` prefilter: a reply
    carrying one of these in References / In-Reply-To belongs to ``user_id``
    even though it has no plus tag and an external sender, which is the one
    ownership route with no server-side IMAP form of its own.

    ``limit`` is the only bound, and it is the real one — every id returned
    becomes IMAP search terms, so the count is what keeps the SEARCH command a
    sane length. There is deliberately no date window on top of it: a date cut
    can only ever remove ids the limit would otherwise have kept, so it narrows
    coverage without buying any further bound. Most-recent-first is the right
    bias when the limit bites, since a reply is far likelier to quote a recent
    send than an old one.

    Grouped by ``message_id`` because the cap should mean N distinct threads
    rather than N rows: nothing constrains the column to be unique
    (``idx_sent_emails_message_id`` is a plain index), so a re-recorded id would
    otherwise spend the budget twice.
    """
    rows = conn.execute(
        """
        SELECT message_id, MAX(sent_at) AS last_sent
        FROM sent_emails
        WHERE user_id = ? AND message_id IS NOT NULL AND message_id != ''
        GROUP BY message_id
        ORDER BY last_sent DESC, message_id DESC
        LIMIT ?
        """,
        (user_id, int(limit)),
    )
    return [row["message_id"] for row in rows]


def list_thread_room_roots(
    conn: sqlite3.Connection,
    user_id: str,
    limit: int = 50,
) -> list[str]:
    """Root Message-IDs of the email thread rooms holding this user's mail.

    The thread-room half of the ``--scope mine`` prefilter (ISSUE-1143): a
    correspondent's reply on a thread room is the host's mail, routed by the
    room rather than by a plus tag, a sender or one of our own sends. A reply
    names the root first in References, so one id per room covers it.

    Rooms are found through the mail filed under the user, the same rows the
    poll writes, most recently active first and capped by ``limit`` for the
    reason ``list_sent_message_ids`` gives. A private email room's ref starts
    ``email-`` (``threads._mint`` refuses such a root) and is not a Message-ID.
    """
    rows = conn.execute(
        """
        SELECT rb.surface_ref, MAX(pe.processed_at) AS last_seen
        FROM processed_emails pe
        JOIN room_bindings rb
          ON rb.room_token = pe.thread_id AND rb.surface = 'email'
        WHERE pe.user_id = ? AND rb.surface_ref NOT LIKE 'email-%'
          AND COALESCE(pe.routing_method, '') NOT IN ('room_off', 'room_veto')
        GROUP BY rb.surface_ref
        ORDER BY last_seen DESC, rb.surface_ref DESC
        LIMIT ?
        """,
        (user_id, int(limit)),
    )
    return [row["surface_ref"] for row in rows]


def find_sent_email_by_references(
    conn: sqlite3.Connection,
    references: list[str],
) -> SentEmail | None:
    """Find a sent email matching any of the given Message-IDs.

    Used to match inbound emails whose References header contains one of our
    sent Message-IDs. Returns the most recent match.
    """
    if not references:
        return None
    placeholders = ", ".join("?" for _ in references)
    cursor = conn.execute(
        f"""
        SELECT id, user_id, task_id, message_id, to_addr, subject, thread_id,
               in_reply_to, "references", conversation_token, sent_at,
               talk_delivery_token, origin_target
        FROM sent_emails
        WHERE message_id IN ({placeholders})
        ORDER BY sent_at DESC
        LIMIT 1
        """,
        references,
    )
    row = cursor.fetchone()
    if not row:
        return None
    return SentEmail(
        id=row["id"],
        user_id=row["user_id"],
        task_id=row["task_id"],
        message_id=row["message_id"],
        to_addr=row["to_addr"],
        subject=row["subject"],
        thread_id=row["thread_id"],
        in_reply_to=row["in_reply_to"],
        references=row["references"],
        conversation_token=row["conversation_token"],
        sent_at=row["sent_at"],
        talk_delivery_token=row["talk_delivery_token"] if "talk_delivery_token" in row.keys() else None,
        origin_target=row["origin_target"] if "origin_target" in row.keys() else None,
    )


# ============================================================================
# Google OAuth token functions
# ============================================================================


def get_google_token(conn: sqlite3.Connection, user_id: str) -> dict | None:
    """Get Google OAuth tokens for a user.

    access_token and refresh_token are Fernet-decrypted via $ISTOTA_SECRET_KEY.
    Returns None if the row is missing, the secret key is unavailable, or the
    stored ciphertext fails to decrypt (treated as a corrupt/rotated-key row;
    the user has to re-connect Google).
    """
    cursor = conn.execute(
        "SELECT access_token, refresh_token, token_expiry, scopes, access_scopes, refused_at "
        "FROM google_oauth_tokens WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None

    from istota.credentials import store as secrets_store

    if not secrets_store.secret_key_available():
        logger.warning(
            "google_oauth: cannot decrypt tokens for user=%s (ISTOTA_SECRET_KEY missing)",
            user_id,
        )
        return None

    try:
        fernet = secrets_store._get_fernet()
        access_token = fernet.decrypt(_as_bytes(row["access_token"])).decode("utf-8")
        refresh_token = fernet.decrypt(_as_bytes(row["refresh_token"])).decode("utf-8")
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "google_oauth: decrypt failed user=%s (stale ISTOTA_SECRET_KEY?): %s",
            user_id, exc,
        )
        return None

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_expiry": row["token_expiry"],
        "scopes": row["scopes"],
        # What the stored access token was minted for, when not `scopes`.
        "access_scopes": row["access_scopes"],
        "refused_at": row["refused_at"],
        # The stored cell as read, for `mark_google_token_refused`: every upsert
        # encrypts afresh, so it names this grant and no later one.
        "sealed_refresh_token": row["refresh_token"],
    }


def upsert_google_token(
    conn: sqlite3.Connection,
    user_id: str,
    access_token: str,
    refresh_token: str,
    token_expiry: str,
    scopes: str = "[]",
    access_scopes: str | None = None,
) -> None:
    """Insert or update Google OAuth tokens for a user.

    access_token and refresh_token are Fernet-encrypted at rest via
    $ISTOTA_SECRET_KEY. Raises if the key is unavailable -- writing plaintext
    is exactly what this table no longer tolerates. ``access_scopes`` is what
    the access token carries when that differs from ``scopes`` (ISSUE-1207: a
    consent clamped to the ceiling); None means it carries ``scopes``.
    """
    from istota.credentials import store as secrets_store

    fernet = secrets_store._get_fernet()
    access_ct = fernet.encrypt(access_token.encode("utf-8"))
    refresh_ct = fernet.encrypt(refresh_token.encode("utf-8"))

    conn.execute(
        """INSERT INTO google_oauth_tokens
            (user_id, access_token, refresh_token, token_expiry, scopes, access_scopes)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            access_token = excluded.access_token,
            refresh_token = excluded.refresh_token,
            token_expiry = excluded.token_expiry,
            scopes = excluded.scopes,
            access_scopes = excluded.access_scopes,
            refused_at = NULL,
            refused_reason = NULL,
            updated_at = datetime('now')""",
        (user_id, access_ct, refresh_ct, token_expiry, scopes, access_scopes),
    )
    conn.commit()


def store_refreshed_google_token(
    conn: sqlite3.Connection,
    user_id: str,
    access_token: str,
    token_expiry: str,
    *,
    sealed_refresh_token,
    rotated_refresh_token: str | None = None,
    access_scopes: str | None = None,
) -> bool:
    """Write a refresh's result back onto the grant it refreshed (ISSUE-1205).

    ``access_scopes`` is the JSON list the new access token was minted for
    (ISSUE-1207), or None for the whole stored grant.

    ``sealed_refresh_token`` is the cell the refresh read, as for
    ``mark_google_token_refused``: a Disconnect or reconnect that landed while
    Google was answering matches nothing and is left alone. The refresh token
    cell is rewritten only when Google rotated it, so two refreshes of one
    grant both land unless the first was handed a rotated token, in which
    case the second matches nothing. True when the row was written.
    """
    from istota.credentials import store as secrets_store

    fernet = secrets_store._get_fernet()
    access_ct = fernet.encrypt(access_token.encode("utf-8"))
    refresh_ct = sealed_refresh_token
    if rotated_refresh_token is not None:
        refresh_ct = fernet.encrypt(rotated_refresh_token.encode("utf-8"))
    cursor = conn.execute(
        "UPDATE google_oauth_tokens SET access_token = ?, refresh_token = ?, "
        "token_expiry = ?, access_scopes = ?, updated_at = datetime('now') "
        "WHERE user_id = ? AND refresh_token = ?",
        (access_ct, refresh_ct, token_expiry, access_scopes, user_id, sealed_refresh_token),
    )
    conn.commit()
    return cursor.rowcount > 0


def mark_google_token_refused(
    conn: sqlite3.Connection, user_id: str, reason: str, *, sealed_refresh_token,
) -> bool:
    """Record that Google refused this user's refresh token (ISSUE-1125).

    The row is kept, so the card still shows the grant and a reconnect is one
    click; ``upsert_google_token`` clears the mark. ``sealed_refresh_token`` is
    the cell the refused refresh read (``get_google_token``), so a reconnect
    that landed while Google was answering is not marked. True only for the
    call that set it, which is the one that tells the user.
    """
    cursor = conn.execute(
        "UPDATE google_oauth_tokens SET refused_at = datetime('now'), refused_reason = ?, "
        "updated_at = datetime('now') "
        "WHERE user_id = ? AND refused_at IS NULL AND refresh_token = ?",
        (reason, user_id, sealed_refresh_token),
    )
    conn.commit()
    return cursor.rowcount > 0


def google_token_state(conn: sqlite3.Connection, user_id: str) -> str | None:
    """``None`` with no row, ``"refused"`` when Google refused its refresh token,
    else ``"connected"``. Decryption-free, like ``has_google_token``."""
    row = conn.execute(
        "SELECT refused_at FROM google_oauth_tokens WHERE user_id = ?", (user_id,),
    ).fetchone()
    if row is None:
        return None
    return "refused" if row["refused_at"] else "connected"


def _as_bytes(value) -> bytes:
    """Coerce an SQLite cell to bytes for Fernet decrypt.

    Cells may come back as bytes (BLOB) or str (TEXT, on legacy schemas where
    plaintext UTF-8 was stored as text). Fernet.decrypt accepts both forms
    when given bytes, so we normalise here.
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode("utf-8")
    raise TypeError(f"unexpected token cell type: {type(value).__name__}")


def _migrate_google_oauth_encryption(conn: sqlite3.Connection) -> int:
    """Encrypt any plaintext rows in google_oauth_tokens.

    Detection is decrypt-or-fail: a Fernet token validates an HMAC, so a real
    plaintext value reliably raises and gets re-encrypted. Idempotent --
    rows that already decrypt are left alone. No-ops without
    $ISTOTA_SECRET_KEY (logged once, leaves rows as-is for a later boot).

    Returns the number of rows re-encrypted.
    """
    try:
        rows = conn.execute(
            "SELECT user_id, access_token, refresh_token FROM google_oauth_tokens"
        ).fetchall()
    except sqlite3.OperationalError:
        return 0
    if not rows:
        return 0

    from istota.credentials import store as secrets_store

    if not secrets_store.secret_key_available():
        logger.info(
            "google_oauth: %d row(s) present but ISTOTA_SECRET_KEY unset -- "
            "skipping plaintext-to-Fernet migration", len(rows),
        )
        return 0

    fernet = secrets_store._get_fernet()
    migrated = 0
    for user_id, at, rt in rows:
        at_b, rt_b = _as_bytes(at), _as_bytes(rt)
        try:
            fernet.decrypt(at_b)
            fernet.decrypt(rt_b)
            continue  # already encrypted
        except Exception:
            pass

        try:
            at_ct = fernet.encrypt(at_b)
            rt_ct = fernet.encrypt(rt_b)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "google_oauth: re-encrypt failed user=%s: %s", user_id, exc,
            )
            continue
        conn.execute(
            "UPDATE google_oauth_tokens SET access_token = ?, refresh_token = ?, "
            "updated_at = datetime('now') WHERE user_id = ?",
            (at_ct, rt_ct, user_id),
        )
        migrated += 1

    if migrated:
        conn.commit()
        logger.info("google_oauth: encrypted %d plaintext row(s) at rest", migrated)
    return migrated


def delete_google_token(conn: sqlite3.Connection, user_id: str) -> bool:
    """Delete Google OAuth tokens for a user. Returns True if a row was deleted."""
    cursor = conn.execute(
        "DELETE FROM google_oauth_tokens WHERE user_id = ?", (user_id,),
    )
    conn.commit()
    return cursor.rowcount > 0


def has_google_token(conn: sqlite3.Connection, user_id: str) -> bool:
    """Decryption-free existence check for the UI's "connected" badge.

    Distinct from ``get_google_token`` returning a non-None value -- that's
    "row present AND decryptable AND key available". This one is just "row
    present", which is what the UI cares about (a stale-key row still wants
    a Disconnect button).
    """
    row = conn.execute(
        "SELECT 1 FROM google_oauth_tokens WHERE user_id = ? LIMIT 1", (user_id,),
    ).fetchone()
    return row is not None


def get_google_scopes(conn: sqlite3.Connection, user_id: str) -> list[str] | None:
    """The scopes Google actually granted, without decrypting the tokens.

    Sibling of ``has_google_token``: the settings card needs to say *what*
    was granted, and ``get_google_token`` is the wrong read for that — it
    decrypts two tokens the display never uses, and returns None on a rotated
    ``ISTOTA_SECRET_KEY``, which would blank the scope list on a row that is
    still very much present.

    Returns None when there is no row (never connected), and ``[]`` when the
    row's column is empty or unparseable — a row is a row, so the caller
    still renders Connected rather than a failure.
    """
    row = conn.execute(
        "SELECT scopes FROM google_oauth_tokens WHERE user_id = ?", (user_id,),
    ).fetchone()
    if row is None:
        return None
    raw = row["scopes"]
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("google_oauth: unparseable scopes column for user=%s", user_id)
        return []
    if not isinstance(parsed, list):
        logger.warning(
            "google_oauth: scopes column for user=%s is %s, not a list",
            user_id, type(parsed).__name__,
        )
        return []
    return [str(s) for s in parsed]


def list_google_grants(conn: sqlite3.Connection) -> list[tuple[str, list[str]]]:
    """Every user's stored Google grant, ``(user_id, scopes)``, by user id.

    Decryption-free, like ``get_google_scopes``, whose parse rules it shares:
    the admin card asks which grants the ceiling no longer covers (ISSUE-1207).
    """
    rows = conn.execute(
        "SELECT user_id FROM google_oauth_tokens ORDER BY user_id"
    ).fetchall()
    return [(row["user_id"], get_google_scopes(conn, row["user_id"]) or []) for row in rows]


# ============================================================================
# Talk message tracking functions
# ============================================================================


def update_task_pid(conn: sqlite3.Connection, task_id: int, pid: int | None) -> None:
    """Store the subprocess PID for a running task; a falsy pid clears it.

    The brains report 0 once they have reaped the child (ISSUE-823), and the
    column holds NULL rather than 0 for "no process", as every other clear does.
    """
    conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid or None, task_id))
    conn.commit()


def reset_attempt_tool_calls(conn: sqlite3.Connection, task_id: int) -> None:
    """Start an attempt's tool-call count from zero (ISSUE-565)."""
    conn.execute(
        "UPDATE tasks SET attempt_tool_calls = 0, attempt_first_tool_relay = 0, "
        "attempt_first_tool_link = 0 WHERE id = ?",
        (task_id,),
    )


def record_attempt_tool_call(
    conn: sqlite3.Connection, task_id: int, *, calls_seen: int, first_is_relay: bool,
    first_is_link: bool = False,
) -> None:
    """Count one tool call of the running attempt.

    The clean-turn relay rule reads these columns, so every way this can go
    wrong has to go wrong towards a higher count. It increments rather than
    assigning, so a second writer on the same row (a reclaimed task's old
    worker) only adds; and it takes the caller's own running total as a floor,
    so a write that failed earlier in the attempt is not lost. The first-call
    flags are taken only while the row still reads zero calls.
    """
    conn.execute(
        """UPDATE tasks SET
               attempt_first_tool_relay = CASE WHEN attempt_tool_calls = 0 THEN ?
                                               ELSE attempt_first_tool_relay END,
               attempt_first_tool_link = CASE WHEN attempt_tool_calls = 0 THEN ?
                                              ELSE attempt_first_tool_link END,
               attempt_tool_calls = MAX(attempt_tool_calls + 1, ?)
           WHERE id = ?""",
        (1 if first_is_relay else 0, 1 if first_is_link else 0, calls_seen, task_id),
    )


def get_attempt_tool_calls(conn: sqlite3.Connection, task_id: int) -> tuple[int, bool]:
    row = conn.execute(
        "SELECT attempt_tool_calls, attempt_first_tool_relay FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return 0, False
    return int(row[0]), bool(row[1])


def get_attempt_first_tool_link(conn: sqlite3.Connection, task_id: int) -> tuple[int, bool]:
    """``(calls, first_is_link)`` for the running attempt, read by the secret-link caution (#1001)."""
    row = conn.execute(
        "SELECT attempt_tool_calls, attempt_first_tool_link FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return 0, False
    return int(row[0]), bool(row[1])


def get_running_task_pids(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """``(task_id, worker_pid)`` for every running task with a pid recorded.

    Read by the host-pressure snapshot, which uses the pids to reach into each
    task's bwrap mount namespace and attribute the tmpfs the daemon's own mount
    table cannot see (ISSUE-286).

    ``worker_pid`` is cleared on every transition out of ``running``, so a pid
    on a ``running`` row is a live attempt rather than a stale one from a
    finished task. It can still exit between this read and the ``/proc`` read a
    moment later; the caller renders that as an unavailable row.

    **Every running task is returned, including one with no pid**, which is
    reported as ``0``. Filtering those out would have printed ``sandbox
    none-running`` on a host that was running work: the column is NULL until
    the brain reports a pid, so a running task can legitimately have none.
    The caller renders a ``0`` as "no worker pid recorded" — which
    is the true answer, and unlike an omission it does not read as an
    idle host.
    """
    cursor = conn.execute(
        "SELECT id, worker_pid FROM tasks WHERE status = 'running'"
    )
    return [(int(row["id"]), int(row["worker_pid"] or 0)) for row in cursor.fetchall()]


def get_users_with_live_tasks(conn: sqlite3.Connection) -> set[str]:
    """User ids whose work is in the hands of a worker right now.

    ``locked`` as well as ``running``: a locked row has been claimed and its
    worker is setting the task up, which is exactly when a package cache is
    about to be written and before anything has been.

    ``pending_confirmation`` is deliberately outside the set. A parked task has
    no live process — it resumes as a new one later — so its cache is not in
    use, and counting it would hold a user's cache back for the two hours a
    confirmation can sit unanswered.

    The caller is the package-cache sweep (ISSUE-317), which uses this as the
    guard that stops it wiping a cache a ``uv sync`` is reading. That is why it
    returns a set rather than rows: the question is membership, and a user with
    no id (there is none today) would be a hole in a guard rather than a blank
    row.
    """
    cursor = conn.execute(
        "SELECT DISTINCT user_id FROM tasks WHERE status IN ('locked', 'running')"
    )
    return {row["user_id"] for row in cursor.fetchall() if row["user_id"]}


def set_task_model_used(conn: sqlite3.Connection, task_id: int, model: str) -> None:
    """Record the model that actually ran a task (resolved canonical ID).

    Writes the dedicated ``model_used`` column, leaving ``model`` (the per-task
    override; empty = config default) untouched so a retry of a default-model
    task still re-resolves the current default rather than pinning attempt 1's
    model. Surfaces (web-chat meta) read ``model_used``.
    """
    conn.execute("UPDATE tasks SET model_used = ? WHERE id = ?", (model, task_id))
    conn.commit()


CONFIG_WRITES_NAMESPACE = "_config_writes"
#: Milliseconds, so a write just before a task starts is not read as during it.
CLOCK_MS_SQL = "strftime('%Y-%m-%d %H:%M:%f', 'now')"


def now_ms(conn: sqlite3.Connection) -> str:
    """The database's UTC clock to the millisecond, the `note_config_write` format."""
    return conn.execute(f"SELECT {CLOCK_MS_SQL}").fetchone()[0]


def note_config_write(conn: sqlite3.Connection, user_id: str, filename: str) -> None:
    """Stamp that Istota itself wrote one of a user's config files, now (#1336).

    The two writers inside Istota (`storage.write_user_config_file` and the Files
    page's editor) stamp CRON.md, so a task that changed the file can tell whether
    anybody else wrote it while it ran. The value is the time to the millisecond.
    The namespace is reserved, so no task can write or clear it.
    """
    conn.execute(
        "INSERT INTO shared_kv (namespace, key, value, written_by, updated_at) "
        f"VALUES (?, ?, {CLOCK_MS_SQL}, 'istota', datetime('now')) "
        "ON CONFLICT(namespace, key) DO UPDATE SET value = excluded.value, "
        "written_by = excluded.written_by, updated_at = excluded.updated_at",
        (CONFIG_WRITES_NAMESPACE, f"{user_id}/{filename}"),
    )


def config_written_since(
    conn: sqlite3.Connection, user_id: str, filename: str, since: str,
) -> bool:
    """Whether Istota wrote this config file at or after ``since`` (`now_ms` text)."""
    row = shared_kv_get(conn, CONFIG_WRITES_NAMESPACE, f"{user_id}/{filename}")
    return row is not None and row["value"] >= since


def other_task_overlapped(
    conn: sqlite3.Connection, user_id: str, task_id: int, since: str,
) -> bool:
    """Whether another task of this user ran at any time from ``since`` (`now_ms`
    text) until now.

    Running or locked now, or finished since: a task parked for a confirmation or a
    retry has a start and no end, and runs nothing meanwhile. Inclusive, to the
    second the task columns hold, so a task that ended in the same second
    counts: the question is whether anything else could have written the user's
    files, and a false yes only costs a card.
    """
    row = conn.execute(
        "SELECT 1 FROM tasks WHERE user_id = ? AND id != ? AND started_at IS NOT NULL "
        "AND (status IN ('running', 'locked') "
        "     OR (completed_at IS NOT NULL AND completed_at >= substr(?, 1, 19))) LIMIT 1",
        (user_id, task_id, since),
    ).fetchone()
    return row is not None


def record_task_cron_md_digest(conn: sqlite3.Connection, task_id: int, digest: str) -> None:
    """Record the digest of CRON.md as the task left it (`cron_loader.content_digest`).

    The executor calls it only for a web task in its owner's private room that changed
    the file; the chat card joins it to `egress_refused.file_digest` on read (#1336).
    """
    conn.execute("UPDATE tasks SET cron_md_digest = ? WHERE id = ?", (digest, task_id))
    conn.commit()


def touch_task_heartbeat(conn: sqlite3.Connection, task_id: int) -> None:
    """Record a liveness ping from the worker executing ``task_id``.

    A running worker calls this periodically. Stuck-task reclaim uses the
    heartbeat to tell a slow-but-alive worker from a dead one — see claim_task()
    (ISSUE-112). Scoped to status='running' so a ping that races task completion
    can't resurrect the heartbeat on a finished task.
    """
    conn.execute(
        "UPDATE tasks SET last_heartbeat = datetime('now') "
        "WHERE id = ? AND status = 'running'",
        (task_id,),
    )
    conn.commit()


def is_task_cancelled(conn: sqlite3.Connection, task_id: int) -> bool:
    """Check if a task has been flagged for cancellation."""
    row = conn.execute(
        "SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    return bool(row and row[0])


def get_running_worker_pid(
    conn: sqlite3.Connection, task_id: int,
) -> tuple[int | None, bool]:
    """``(worker_pid, cancel_requested)`` while the task is running, else ``(None, False)``."""
    row = conn.execute(
        "SELECT worker_pid, cancel_requested FROM tasks "
        "WHERE id = ? AND status = 'running'",
        (task_id,),
    ).fetchone()
    if row is None:
        return None, False
    return (int(row[0]) if row[0] else None), bool(row[1])


def update_talk_response_id(
    conn: sqlite3.Connection,
    task_id: int,
    talk_response_id: int,
) -> None:
    """Store the Talk message ID of bot's response for a task."""
    conn.execute(
        "UPDATE tasks SET talk_response_id = ?, updated_at = datetime('now') WHERE id = ?",
        (talk_response_id, task_id),
    )


def record_failure_notice_talk_id(
    conn: sqlite3.Connection, task_id: int, talk_message_id: int,
) -> None:
    """Store the Talk message id of a failed task's notice.

    Not `talk_response_id`, which may hold an approval question's post, in
    another conversation when the task was a private park."""
    conn.execute(
        "UPDATE tasks SET failure_notice_talk_id = ? WHERE id = ?",
        (talk_message_id, task_id),
    )


def get_reply_parent_task(
    conn: sqlite3.Connection,
    conversation_token: str,
    reply_to_talk_id: int,
    retention_days: int | None = None,
) -> Task | None:
    """
    Find the task whose Talk message matches the replied-to ID.

    Checks both talk_message_id (user's message) and talk_response_id (bot's response)
    to find the conversation exchange being replied to. One past ``retention_days``
    counts as gone (`within_retention_sql`).
    """
    cursor = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE conversation_token = ?
        AND (talk_message_id = ? OR talk_response_id = ?)
        AND ((status = 'completed' AND result IS NOT NULL)
             OR {_unapproved_sql(conn, conversation_token, "tasks")})
        AND {TURN_KEPT_SQL}
        AND {within_retention_sql()}
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (conversation_token, reply_to_talk_id, reply_to_talk_id, retention_days),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return _row_to_task(row)


def get_reply_parent_task_by_message_id(
    conn: sqlite3.Connection,
    conversation_token: str,
    reply_to_message_id: int,
    retention_days: int | None = None,
) -> Task | None:
    """The task behind a cited canonical message, or None: a completed one, or
    one that ended on an answer asking for approval.

    The canonical-namespace sibling of `get_reply_parent_task`, resolving
    `messages.id` → `messages.task_id` → `tasks`. Deliberately a separate
    lookup: the Talk-native one matches on `talk_message_id`/`talk_response_id`,
    and in a Talk-bound room those ids collide numerically with canonical ones,
    so routing a canonical citation through it would silently surface an
    unrelated turn.

    Returns None for the three cases that correctly fall through to the stored
    snapshot alone: a `role='system'` row (no task), a turn whose task retention
    deleted, or would have if no traffic finding kept it (``retention_days``), and
    any other turn that failed, was cancelled, or is still running.
    """
    row = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE id = (
            SELECT task_id FROM messages
            WHERE id = ? AND room_token = ?
        )
        AND conversation_token = ?
        AND ((status = 'completed' AND result IS NOT NULL)
             OR {_unapproved_sql(conn, conversation_token, "tasks")})
        AND {TURN_KEPT_SQL}
        AND {within_retention_sql()}
        """,
        (reply_to_message_id, conversation_token, conversation_token, retention_days),
    ).fetchone()
    return _row_to_task(row) if row else None


def save_task_selected_skills(
    conn: sqlite3.Connection,
    task_id: int,
    selected_skills: list[str],
) -> None:
    """Store the skills selected for a task (called right after skill selection)."""
    conn.execute(
        "UPDATE tasks SET selected_skills = ? WHERE id = ?",
        (json.dumps(selected_skills), task_id),
    )


def get_recent_conversation_skills(
    conn: sqlite3.Connection,
    conversation_token: str,
    exclude_task_id: int | None = None,
    max_age_minutes: int = 30,
    limit: int = 2,
) -> set[str]:
    """Get skill names from recent completed tasks in the same conversation.

    Returns a union of skills from the last N tasks within the time window.
    Used for skill stickiness in follow-up messages.

    Excludes ``withheld_from_room`` (ISSUE-255) — the weakest of that column's
    readers and swept for consistency rather than for cost: it carries skill
    names, not content, so leaving it would leak nothing of the exchange. It is
    still the same class as the rest, and an unswept reader keyed on this column
    invites the next person to assume the sweep was exhaustive.
    """
    query = """
        SELECT selected_skills
        FROM tasks
        WHERE conversation_token = ?
        AND status = 'completed'
        AND selected_skills IS NOT NULL
        AND created_at > datetime('now', ?)
        AND COALESCE(withheld_from_room, 0) = 0
    """
    params: list = [conversation_token, f"-{max_age_minutes} minutes"]

    if exclude_task_id is not None:
        query += " AND id != ?"
        params.append(exclude_task_id)

    query += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(limit)

    cursor = conn.execute(query, params)
    rows = cursor.fetchall()

    skills: set[str] = set()
    for row in rows:
        try:
            skills.update(json.loads(row["selected_skills"]))
        except (json.JSONDecodeError, TypeError):
            pass
    return skills


# ============================================================================
# Cleanup functions for scheduler robustness
# ============================================================================


# When a `pending` task last became runnable. Every write that puts a row back
# to `pending` stamps `updated_at`, and nothing else may stamp it on a pending
# row, or a stuck task never ages out. `scheduled_for` is the end of a backoff
# or a hold. `created_at` is only when the task was made (ISSUE-1408).
_PENDING_SINCE_SQL = (
    "MAX(COALESCE(updated_at, created_at), COALESCE(scheduled_for, ''))"
)

# When the user last asked for a task, which is what `max_retry_age_minutes`
# counts from: a yes asks again, a retry of the daemon's own does not.
_REQUESTED_AT_SQL = "COALESCE(confirmed_at, created_at)"


# The error an expired question leaves on its task.
CONFIRMATION_EXPIRED_ERROR = "Confirmation request timed out"


def expire_stale_confirmations(conn: sqlite3.Connection, timeout_minutes: int) -> list[dict]:
    """
    Cancel tasks that have been pending_confirmation longer than timeout.
    Returns list of cancelled task info for notification.
    """
    cursor = conn.execute(
        """
        UPDATE tasks
        SET status = 'cancelled',
            error = ?,
            completed_at = datetime('now'),
            updated_at = datetime('now')
        WHERE status = 'pending_confirmation'
        AND updated_at < datetime('now', '-' || ? || ' minutes')
        RETURNING id, user_id, conversation_token, prompt, source_type
        """,
        (CONFIRMATION_EXPIRED_ERROR, timeout_minutes),
    )
    rows = cursor.fetchall()
    from istota.confirmations import stamp_outcome
    from istota.relay.relays import close_task_questions
    for row in rows:
        close_task_questions(conn, row["id"], reason="confirmation_expired")
        stamp_outcome(conn, row["id"], "expired")
    return [
        {
            "id": row["id"],
            "user_id": row["user_id"],
            "conversation_token": row["conversation_token"],
            "prompt": row["prompt"][:100] if row["prompt"] else None,
            "source_type": row["source_type"],
        }
        for row in rows
    ]


def get_stale_pending_tasks(conn: sqlite3.Connection, warn_minutes: int) -> list[Task]:
    """
    Get tasks that have been pending longer than threshold for logging,
    counted from when they last became runnable (`_PENDING_SINCE_SQL`).
    Excludes tasks that are scheduled for the future.
    """
    cursor = conn.execute(
        f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE status = 'pending'
        AND {_PENDING_SINCE_SQL} < datetime('now', '-' || ? || ' minutes')
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        """,
        (warn_minutes,),
    )
    return [_row_to_task(row) for row in cursor.fetchall()]


def fail_ancient_pending_tasks(conn: sqlite3.Connection, fail_hours: int) -> list[dict]:
    """
    Auto-fail tasks that have been pending too long, counted from when they
    last became runnable (`_PENDING_SINCE_SQL`).
    Returns list of failed task info for notification.
    Excludes tasks that are scheduled for the future.
    """
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'failed',
            error = 'Task timed out - pending too long without being processed',
            completed_at = datetime('now'),
            updated_at = datetime('now')
        WHERE status = 'pending'
        AND {_PENDING_SINCE_SQL} < datetime('now', '-' || ? || ' hours')
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        RETURNING id, user_id, conversation_token, source_type, prompt
        """,
        (fail_hours,),
    )
    return [
        {
            "id": row["id"],
            "user_id": row["user_id"],
            "conversation_token": row["conversation_token"],
            "source_type": row["source_type"],
            "prompt": row["prompt"][:100] if row["prompt"] else None,
        }
        for row in cursor.fetchall()
    ]


def fail_stuck_locked_running_tasks(
    conn: sqlite3.Connection, max_retry_age_minutes: int = 60,
    stuck_running_minutes: int = 15,
    heartbeat_stuck_minutes: int = 5,
) -> list[dict]:
    """Fail or release tasks stuck in 'locked' or 'running' state.

    claim_task() runs this before every claim, and the scheduler runs it on
    its own so stuck tasks are cleaned up even when nothing is being claimed.
    See claim_task() for ``stuck_running_minutes`` / ``heartbeat_stuck_minutes``
    (ISSUE-112).

    Returns list of failed task info for logging.
    """
    failed = []

    # Fail old stale locks (asked for too long ago to be worth retrying)
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'failed', error = 'Task too old to retry (stale lock)',
            locked_at = NULL, locked_by = NULL,
            completed_at = datetime('now'), updated_at = datetime('now')
        WHERE status = 'locked'
        AND locked_at < datetime('now', '-30 minutes')
        AND {_REQUESTED_AT_SQL} < datetime('now', ? || ' minutes')
        RETURNING id, user_id, conversation_token, source_type
        """,
        (f"-{max_retry_age_minutes}",),
    )
    for row in cursor.fetchall():
        failed.append(dict(row))

    # Release recent stale locks (younger tasks get retried)
    conn.execute(
        f"""
        UPDATE tasks
        SET status = 'pending', locked_at = NULL, locked_by = NULL,
            updated_at = datetime('now')
        WHERE status = 'locked'
        AND locked_at < datetime('now', '-30 minutes')
        AND {_REQUESTED_AT_SQL} >= datetime('now', ? || ' minutes')
        """,
        (f"-{max_retry_age_minutes}",),
    )

    # Fail old stuck 'running' tasks
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'failed', error = 'Task too old to retry (stuck running)',
            worker_pid = NULL,
            completed_at = datetime('now'), updated_at = datetime('now')
        WHERE status = 'running'
        AND {_STUCK_RUNNING_PREDICATE}
        AND {_REQUESTED_AT_SQL} < datetime('now', ? || ' minutes')
        RETURNING id, user_id, conversation_token, source_type
        """,
        (*_stuck_running_params(heartbeat_stuck_minutes, stuck_running_minutes),
         f"-{max_retry_age_minutes}"),
    )
    for row in cursor.fetchall():
        failed.append(dict(row))

    # Release recent stuck 'running' tasks for retry. Clear last_heartbeat too:
    # leaving the dead worker's stale heartbeat on the row would keep the
    # _STUCK_RUNNING_PREDICATE firing after the next worker re-claims and re-runs
    # it, letting a second concurrent claimer re-steal it (duplicate execution).
    conn.execute(
        f"""
        UPDATE tasks
        SET status = 'pending', started_at = NULL, locked_at = NULL, locked_by = NULL,
            last_heartbeat = NULL, worker_pid = NULL, attempt_count = attempt_count + 1,
            updated_at = datetime('now')
        WHERE status = 'running'
        AND {_STUCK_RUNNING_PREDICATE}
        AND {_REQUESTED_AT_SQL} >= datetime('now', ? || ' minutes')
        AND attempt_count < max_attempts
        """,
        (*_stuck_running_params(heartbeat_stuck_minutes, stuck_running_minutes),
         f"-{max_retry_age_minutes}"),
    )

    # Fail stuck 'running' tasks that have exhausted retries
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'failed',
            error = 'Task stuck in running state - worker may have crashed',
            worker_pid = NULL,
            completed_at = datetime('now'), updated_at = datetime('now')
        WHERE status = 'running'
        AND {_STUCK_RUNNING_PREDICATE}
        AND attempt_count >= max_attempts
        RETURNING id, user_id, conversation_token, source_type
        """,
        _stuck_running_params(heartbeat_stuck_minutes, stuck_running_minutes),
    )
    for row in cursor.fetchall():
        failed.append(dict(row))

    return failed


def recover_orphaned_tasks(
    conn: sqlite3.Connection, max_retry_age_minutes: int = 60,
) -> list[dict]:
    """Reclaim tasks left mid-execution by a dead prior daemon instance.

    Called once at daemon startup, under the singleton flock and before any
    worker spawns, so every ``running``/``locked`` row is definitionally an
    orphan — no live worker owns it. Unlike ``fail_stuck_locked_running_tasks``
    there is no time-based liveness guess: a fresh daemon knows the previous
    one is gone, so recovery is immediate instead of waiting out
    ``worker_stuck_minutes``. ``pending_confirmation`` is left alone (it's
    legitimately awaiting the user).

    Each orphan is resolved one of three ways, in priority order:

    - **cancelled** — ``cancel_requested`` was set (the user asked to cancel
      during the orphan window). Resolve straight to ``cancelled`` rather than
      re-running the whole task just to cancel on its first event.
    - **failed** — retries exhausted, too old to retry, or an inline-only
      source type (REPL runs in a separate process the daemon never claims, so
      releasing it would strand it ``pending`` forever).
    - **released** — otherwise: back to ``pending`` with ``attempt_count``
      bumped and every liveness column cleared, for a fresh attempt by the next
      worker.

    Returns one dict per recovered task — ``id``, ``user_id``,
    ``conversation_token``, ``source_type``, ``action`` (cancelled/failed/
    released) — so the caller can emit terminal event frames for the non-rerun
    cases. Ordering matches the branch priority above; each UPDATE filters on
    ``status IN ('running','locked')`` so a row resolved by an earlier branch
    is excluded from the later ones.
    """
    recovered: list[dict] = []

    # 1. User asked to cancel — honor it without a re-run.
    cursor = conn.execute(
        """
        UPDATE tasks
        SET status = 'cancelled', error = 'Cancelled by user',
            worker_pid = NULL, completed_at = datetime('now'),
            updated_at = datetime('now')
        WHERE status IN ('running', 'locked') AND cancel_requested = 1
        RETURNING id, user_id, conversation_token, source_type
        """
    )
    for row in cursor.fetchall():
        recovered.append({**dict(row), "action": "cancelled"})

    # 2. Not worth retrying: out of attempts, too old, or inline-only source.
    cursor = conn.execute(
        f"""
        UPDATE tasks
        SET status = 'failed', completed_at = datetime('now'),
            error = 'Worker died mid-task (scheduler restart); not retried',
            worker_pid = NULL, updated_at = datetime('now')
        WHERE status IN ('running', 'locked')
        AND (
            attempt_count >= max_attempts
            OR {_REQUESTED_AT_SQL} < datetime('now', ? || ' minutes')
            OR source_type IN ({_INLINE_ONLY_IN})
        )
        RETURNING id, user_id, conversation_token, source_type
        """,
        (f"-{max_retry_age_minutes}",),
    )
    for row in cursor.fetchall():
        recovered.append({**dict(row), "action": "failed"})

    # 3. Retry-eligible: requeue with liveness cleared so the stuck predicate
    # can't re-fire and a second claimer can't re-steal it.
    cursor = conn.execute(
        """
        UPDATE tasks
        SET status = 'pending', attempt_count = attempt_count + 1,
            last_heartbeat = NULL, started_at = NULL,
            locked_at = NULL, locked_by = NULL, worker_pid = NULL,
            updated_at = datetime('now')
        WHERE status IN ('running', 'locked')
        RETURNING id, user_id, conversation_token, source_type
        """
    )
    for row in cursor.fetchall():
        recovered.append({**dict(row), "action": "released"})

    return recovered


def cleanup_old_processed_emails(
    conn: sqlite3.Connection, retention_days: int,
) -> int:
    """Prune the ``processed_emails`` dedup ledger (ISSUE-231).

    One row is written per *polled message*, not per task — bot self-mail,
    unroutable mail and quiet-sender mail all get one and produce nothing else
    — so an internet-facing address grows the table forever. Nothing else
    deletes from it: ``cleanup_old_tasks`` touches only tasks and their logs.

    Keyed on ``processed_at``, not on whether the row's ``task`` still exists.
    The FK is unenforced (``PRAGMA foreign_keys`` is never set) and tasks are
    pruned at a far shorter window, so after a week most rows hold a dangling
    ``task_id``. Dedup is not the only job left, though — see below.

    **A row still referenced by the canonical transcript is never pruned.**
    ``EMAIL_SENDER_SUBQUERY`` (`:1855`) recovers an email turn's envelope
    sender from here, by ``task_id``, and ``messages`` is *not* age-pruned —
    the transcript deliberately outlives the ``tasks`` row it came from. Delete
    the ledger row and ``external_sender`` goes NULL, so ``_speaker_label``
    falls back to the task's ``user_id`` and an external contact's mail is
    rendered into the prompt as the principal's own words. That is exactly the
    misattribution ISSUE-226 exists to prevent, and the sleep cycle writes it
    durably to ``USER.md`` and the knowledge graph. The exclusion costs almost
    nothing against the growth this prune is for: the rows that actually pile
    up are the ones that produced no task at all (bot self-mail, ``discarded``,
    quiet senders), and those have no transcript row to protect them.

    A row filed under an email thread the bot is switched off in is what ties a
    later reply naming only that mail to the switch, so it stays, stripped to
    its Message-ID (#1381). Once the thread is on again it is pruned as usual.

    ``retention_days <= 0`` disables the prune.
    """
    if retention_days <= 0:
        return 0

    switched_off = (
        # `thread_id IS NOT NULL` keeps this two-valued: NULL IN (...) is NULL,
        # and the DELETE's NOT of that would keep every mail with no thread.
        "message_id IS NOT NULL AND thread_id IS NOT NULL AND thread_id IN "
        "(SELECT p.room_token FROM room_policy p JOIN room_bindings b "
        " ON b.room_token = p.room_token AND b.surface = 'email' "
        " WHERE p.vetoed_at IS NOT NULL)"
    )
    conn.execute(
        f"""
        UPDATE processed_emails SET sender_email = '', subject = NULL,
            "references" = NULL, in_reply_to = NULL, recipients = NULL, mail_meta = NULL
        WHERE processed_at < datetime('now', '-' || ? || ' days')
        AND sender_email != '' AND {switched_off}
        AND (
            task_id IS NULL
            OR NOT EXISTS (SELECT 1 FROM messages WHERE messages.task_id = processed_emails.task_id)
        )
        """,
        (retention_days,),
    )
    cursor = conn.execute(
        f"""
        DELETE FROM processed_emails
        WHERE NOT ({switched_off})
        AND processed_at < datetime('now', '-' || ? || ' days')
        AND (
            task_id IS NULL
            OR NOT EXISTS (SELECT 1 FROM messages WHERE messages.task_id = processed_emails.task_id)
        )
        """,
        (retention_days,),
    )
    return cursor.rowcount


def cleanup_old_tasks(
    conn: sqlite3.Connection, retention_days: int, *, traffic_retention_days: int = 90,
) -> int:
    """
    Delete old completed/failed/cancelled tasks and their logs.
    Returns number of tasks deleted.

    What one asked its user to approve, and the answer, moves to the transcript
    first (`rooms.approval_records`).

    A task that a traffic finding lists stays whole, for ``traffic_retention_days``
    (`outbound.store.kept_tasks`). When those cannot be read, nothing is deleted.
    """
    from istota.outbound import store as outbound_store
    from istota.rooms import approval_records

    # The ids are read once, so nobody may change a task or a finding in between.
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        kept = outbound_store.kept_tasks(conn, traffic_retention_days)
    except sqlite3.Error as e:
        logger.warning("task_cleanup_skipped kept_tasks_unreadable error=%s", type(e).__name__)
        return 0
    expired, asked = [], []
    for task_id, has_question in conn.execute(
        "SELECT id, confirmation_prompt IS NOT NULL FROM tasks "
        "WHERE status IN ('completed', 'failed', 'cancelled') "
        "AND completed_at < datetime('now', '-' || ? || ' days')", (retention_days,),
    ):
        if task_id not in kept:
            expired.append(task_id)
            if has_question:
                asked.append(task_id)
    if not expired:
        return 0

    approval_records.keep(conn, asked)
    # One JSON parameter, since there can be more ids than SQLite takes variables.
    ids = (json.dumps(expired),)
    # ON DELETE CASCADE is a no-op without PRAGMA foreign_keys, hence each by hand.
    for table in ("task_logs", "task_events", "credential_task_grants"):
        conn.execute(
            f"DELETE FROM {table} WHERE task_id IN (SELECT value FROM json_each(?))", ids)
    return conn.execute(
        "DELETE FROM tasks WHERE id IN (SELECT value FROM json_each(?))", ids).rowcount


# ============================================================================
# Trusted Email Senders
# ============================================================================


def add_trusted_sender(
    conn: sqlite3.Connection, user_id: str, sender_email: str,
) -> bool:
    """Add a trusted email sender. Returns True if newly added, False if already exists."""
    try:
        conn.execute(
            "INSERT INTO trusted_email_senders (user_id, sender_email) VALUES (?, ?)",
            (user_id, sender_email.lower()),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def remove_trusted_sender(
    conn: sqlite3.Connection, user_id: str, sender_email: str,
) -> bool:
    """Remove a trusted email sender. Returns True if removed, False if not found."""
    cursor = conn.execute(
        "DELETE FROM trusted_email_senders WHERE user_id = ? AND sender_email = ?",
        (user_id, sender_email.lower()),
    )
    return cursor.rowcount > 0


def list_trusted_senders(
    conn: sqlite3.Connection, user_id: str,
) -> list[dict]:
    """List all trusted email senders for a user. Returns list of {sender_email, added_at}."""
    cursor = conn.execute(
        "SELECT sender_email, added_at FROM trusted_email_senders WHERE user_id = ? ORDER BY sender_email",
        (user_id,),
    )
    return [{"sender_email": row["sender_email"], "added_at": row["added_at"]} for row in cursor]


def is_sender_trusted_in_db(
    conn: sqlite3.Connection, user_id: str, sender_email: str,
) -> bool:
    """Check if an email sender is in the runtime trusted senders table."""
    cursor = conn.execute(
        "SELECT 1 FROM trusted_email_senders WHERE user_id = ? AND sender_email = ?",
        (user_id, sender_email.lower()),
    )
    return cursor.fetchone() is not None


# ============================================================================
# Key-Value Store
# ============================================================================


def kv_get(
    conn: sqlite3.Connection, user_id: str, namespace: str, key: str
) -> dict | None:
    """Get a value from the KV store. Returns dict with value and updated_at, or None."""
    cursor = conn.execute(
        "SELECT value, updated_at FROM istota_kv WHERE user_id = ? AND namespace = ? AND key = ?",
        (user_id, namespace, key),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return {"value": row["value"], "updated_at": row["updated_at"]}


def kv_set(
    conn: sqlite3.Connection, user_id: str, namespace: str, key: str, value: str
) -> None:
    """Set a value in the KV store. Upserts if key already exists."""
    conn.execute(
        """
        INSERT INTO istota_kv (user_id, namespace, key, value, updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(user_id, namespace, key) DO UPDATE SET
            value = excluded.value,
            updated_at = excluded.updated_at
        """,
        (user_id, namespace, key, value),
    )


def kv_insert(
    conn: sqlite3.Connection, user_id: str, namespace: str, key: str, value: str
) -> None:
    """Add a new key to the KV store. Raises ``IntegrityError`` if it exists,
    for an append-only trail where a replaced entry would be a lost one."""
    conn.execute(
        "INSERT INTO istota_kv (user_id, namespace, key, value, updated_at) "
        "VALUES (?, ?, ?, ?, datetime('now'))",
        (user_id, namespace, key, value),
    )


def kv_delete(
    conn: sqlite3.Connection, user_id: str, namespace: str, key: str
) -> bool:
    """Delete a key from the KV store. Returns True if key existed."""
    cursor = conn.execute(
        "DELETE FROM istota_kv WHERE user_id = ? AND namespace = ? AND key = ?",
        (user_id, namespace, key),
    )
    return cursor.rowcount > 0


def kv_list(
    conn: sqlite3.Connection, user_id: str, namespace: str
) -> list[dict]:
    """List all entries in a namespace. Returns list of dicts with key, value, updated_at."""
    cursor = conn.execute(
        "SELECT key, value, updated_at FROM istota_kv WHERE user_id = ? AND namespace = ? ORDER BY key",
        (user_id, namespace),
    )
    return [
        {"key": row["key"], "value": row["value"], "updated_at": row["updated_at"]}
        for row in cursor.fetchall()
    ]


def kv_namespaces(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """List distinct namespaces for a user."""
    cursor = conn.execute(
        "SELECT DISTINCT namespace FROM istota_kv WHERE user_id = ? ORDER BY namespace",
        (user_id,),
    )
    return [row["namespace"] for row in cursor.fetchall()]


# ============================================================================
# Shared (cross-user) Key-Value Store
# ============================================================================
#
# The shared_kv table is the shared scope: no user_id in the key. These are
# pure DB operations — they do NO authorization. The gate lives at the caller
# (Config.is_shared_kv_writer for user-task writes; trusted-daemon paths write
# directly). Reads are open to any user by design.


def shared_kv_get(conn: sqlite3.Connection, namespace: str, key: str) -> dict | None:
    """Get a value from the shared KV store.

    Returns dict with value, updated_at, written_by, or None if absent.
    """
    cursor = conn.execute(
        "SELECT value, updated_at, written_by FROM shared_kv "
        "WHERE namespace = ? AND key = ?",
        (namespace, key),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return {
        "value": row["value"],
        "updated_at": row["updated_at"],
        "written_by": row["written_by"],
    }


def shared_kv_set(
    conn: sqlite3.Connection, namespace: str, key: str, value: str, written_by: str,
) -> None:
    """Set a value in the shared KV store. Upserts if the key already exists.

    ``written_by`` records the writer for audit only — it is never an
    authorization input.
    """
    conn.execute(
        """
        INSERT INTO shared_kv (namespace, key, value, written_by, updated_at)
        VALUES (?, ?, ?, ?, datetime('now'))
        ON CONFLICT(namespace, key) DO UPDATE SET
            value = excluded.value,
            written_by = excluded.written_by,
            updated_at = excluded.updated_at
        """,
        (namespace, key, value, written_by),
    )


def shared_kv_delete(conn: sqlite3.Connection, namespace: str, key: str) -> bool:
    """Delete a key from the shared KV store. Returns True if the key existed."""
    cursor = conn.execute(
        "DELETE FROM shared_kv WHERE namespace = ? AND key = ?",
        (namespace, key),
    )
    return cursor.rowcount > 0


def shared_kv_list(conn: sqlite3.Connection, namespace: str) -> list[dict]:
    """List all entries in a shared namespace, ordered by key."""
    cursor = conn.execute(
        "SELECT key, value, updated_at, written_by FROM shared_kv "
        "WHERE namespace = ? ORDER BY key",
        (namespace,),
    )
    return [
        {
            "key": row["key"],
            "value": row["value"],
            "updated_at": row["updated_at"],
            "written_by": row["written_by"],
        }
        for row in cursor.fetchall()
    ]


def shared_kv_namespaces(conn: sqlite3.Connection) -> list[str]:
    """List distinct namespaces in the shared KV store."""
    cursor = conn.execute(
        "SELECT DISTINCT namespace FROM shared_kv ORDER BY namespace",
    )
    return [row["namespace"] for row in cursor.fetchall()]


# ============================================================================
# Groups (groups-and-shared-scope)
# ============================================================================
#
# A group is a named set of istota users with a store of its own. Pure DB
# operations: `is_group_member` is the one authorization gate and, like
# `is_room_member`, does no policy of its own; every caller pairs it with the
# trusted identity (the task's `user_id`, the proxy's `ISTOTA_USER_ID`), never
# with anything the model wrote. Membership is a history: nothing here deletes
# a `group_members` row. An archived group is out of every membership answer
# (`is_group_member`, `list_user_groups`, `get_group` by default) while its
# rows, members and `group_kv` stay readable to the operator.

GROUP_ROLES = ("owner", "member")

_GROUP_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,63}")


def is_valid_group_id(group_id: object) -> bool:
    """Whether ``group_id`` may name a group.

    Two checks. ``is_scopable_user_id`` is the ISSUE-402 lexical rule, reused
    because a group id names a directory under ``{mount}/Groups`` exactly as a
    user id names one under ``Users/``. The charset is narrower than any user
    id's, because a group id is chosen by a person and appears in CLI arguments
    and in a deferred op's ``scope`` string. ``none`` is reserved: it is how
    `!room group none` says "unlink".
    """
    if not is_scopable_user_id(group_id):
        return False
    return group_id != "none" and _GROUP_ID_RE.fullmatch(group_id) is not None


def _group_dict(row: sqlite3.Row) -> dict:
    return {
        "group_id": row["group_id"],
        "kind": row["kind"],
        "display_name": row["display_name"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "archived_at": row["archived_at"],
        "revision": row["revision"],
        "system_key": row["system_key"],
    }


def create_group(
    conn: sqlite3.Connection, group_id: str, *,
    kind: str, display_name: str, created_by: str,
) -> None:
    """Create a group. Raises ``ValueError`` on an unusable id or one already
    taken, archived groups included: an id names a directory and a history,
    and reusing it would hand a new audience an old store."""
    if not is_valid_group_id(group_id):
        raise ValueError(f"invalid group id: {group_id!r}")
    try:
        conn.execute(
            "INSERT INTO groups (group_id, kind, display_name, created_by) "
            "VALUES (?, ?, ?, ?)",
            (group_id, kind or "group", display_name or "", created_by),
        )
    except sqlite3.IntegrityError:
        raise ValueError(f"group already exists: {group_id!r}") from None


def archive_group(
    conn: sqlite3.Connection, group_id: str, *, at: str | None = None,
) -> bool:
    """Retire a group. True if a live group was archived."""
    cursor = conn.execute(
        "UPDATE groups SET archived_at = COALESCE(?, datetime('now')) "
        "WHERE group_id = ? AND archived_at IS NULL AND system_key IS NULL",
        (at, group_id),
    )
    return cursor.rowcount > 0


def get_group(
    conn: sqlite3.Connection, group_id: str, *, include_archived: bool = False,
) -> dict | None:
    """The group, or None when absent (or archived, unless asked for)."""
    row = conn.execute(
        "SELECT * FROM groups WHERE group_id = ?", (group_id,),
    ).fetchone()
    if row is None or (row["archived_at"] is not None and not include_archived):
        return None
    return _group_dict(row)


def list_groups(
    conn: sqlite3.Connection, *, include_archived: bool = False,
) -> list[dict]:
    sql = "SELECT * FROM groups"
    if not include_archived:
        sql += " WHERE archived_at IS NULL"
    return [_group_dict(r) for r in conn.execute(sql + " ORDER BY group_id")]


def add_group_member(
    conn: sqlite3.Connection, group_id: str, user_id: str, *,
    role: str = "member", added_by: str,
) -> None:
    """Record ``user_id`` as a current member of a live group.

    A no-op when a current membership exists (its role is left alone); a fresh
    row otherwise, so a re-join is a second row and the history reads. Raises
    ``ValueError`` for an unknown or archived group, an unknown role, or a user
    id that could not name a directory of its own.
    """
    if role not in GROUP_ROLES:
        raise ValueError(f"invalid group role: {role!r}")
    if not is_scopable_user_id(user_id):
        raise ValueError(f"invalid user id: {user_id!r}")
    if get_group(conn, group_id) is None:
        raise ValueError(f"no such group: {group_id!r}")
    # `idx_group_members_current` allows one open row per (group, user), so
    # the no-op is the constraint's rather than a check-then-insert's.
    conn.execute(
        "INSERT OR IGNORE INTO group_members (group_id, user_id, role, added_by) "
        "VALUES (?, ?, ?, ?)",
        (group_id, user_id, role, added_by),
    )


def end_group_membership(
    conn: sqlite3.Connection, group_id: str, user_id: str, *,
    ended_by: str, at: str | None = None,
) -> bool:
    """End ``user_id``'s current membership. Deletes nothing. True if a
    current membership was ended."""
    cursor = conn.execute(
        "UPDATE group_members SET ended_at = COALESCE(?, datetime('now')), "
        "ended_by = ? WHERE group_id = ? AND user_id = ? AND ended_at IS NULL",
        (at, ended_by, group_id, user_id),
    )
    if cursor.rowcount:
        from istota.briefings.source_grants import revoke_owner_grants
        revoke_owner_grants(conn, user_id, group_id=group_id)
        from istota.notifications.resolvers.group_briefing import close_for_member
        close_for_member(conn, group_id, user_id)
    return cursor.rowcount > 0


def is_group_member(conn: sqlite3.Connection, group_id: str, user_id: str) -> bool:
    """The gate: a current membership of a live group. False for an unknown,
    archived or ended one and for an empty or non-string argument. A database
    error raises; a caller treats that as a refusal."""
    if not isinstance(group_id, str) or not isinstance(user_id, str):
        return False
    if not group_id or not user_id:
        return False
    row = conn.execute(
        f"SELECT {_live_group_member_sql('?', '?')}", (group_id, user_id),
    ).fetchone()
    return bool(row[0])


def is_group_owner(conn: sqlite3.Connection, group_id: str, user_id: str) -> bool:
    """`is_group_member`, holding the ``owner`` role."""
    if not is_group_member(conn, group_id, user_id):
        return False
    row = conn.execute(
        "SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ? "
        "AND ended_at IS NULL AND role = 'owner' LIMIT 1",
        (group_id, user_id),
    ).fetchone()
    return row is not None


def live_group_owners(conn: sqlite3.Connection, group_id: str) -> list[str]:
    """The owners `is_group_owner` answers True for, sorted: current owner
    rows of a live group whose identity is not disabled."""
    rows = conn.execute(
        "SELECT DISTINCT gm.user_id FROM group_members gm "
        "WHERE gm.group_id = ? AND gm.ended_at IS NULL AND gm.role = 'owner' "
        f"AND {_live_group_member_sql('gm.group_id', 'gm.user_id')} ORDER BY gm.user_id",
        (group_id,),
    ).fetchall()
    return [r["user_id"] for r in rows]


def list_group_members(conn: sqlite3.Connection, group_id: str) -> list[str]:
    """Current members, sorted. Answers for an archived group too: it is the
    operator's listing, and the gates above are what exclude archived groups."""
    rows = conn.execute(
        "SELECT DISTINCT user_id FROM group_members "
        "WHERE group_id = ? AND ended_at IS NULL ORDER BY user_id",
        (group_id,),
    ).fetchall()
    return [r["user_id"] for r in rows]


def list_user_groups(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """The live groups ``user_id`` currently belongs to, sorted."""
    rows = conn.execute(
        "SELECT DISTINCT m.group_id FROM group_members m "
        "JOIN groups g ON g.group_id = m.group_id "
        "WHERE m.user_id = ? AND m.ended_at IS NULL AND g.archived_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM web_auth_identities i WHERE i.user_id = m.user_id AND i.disabled = 1) "
        "ORDER BY m.group_id",
        (user_id,),
    ).fetchall()
    return [r["group_id"] for r in rows]


def group_membership_history(conn: sqlite3.Connection, group_id: str) -> list[dict]:
    """Every membership row the group has had, oldest first."""
    rows = conn.execute(
        "SELECT user_id, role, added_at, added_by, ended_at, ended_by "
        "FROM group_members WHERE group_id = ? ORDER BY id",
        (group_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def group_kv_get(
    conn: sqlite3.Connection, group_id: str, namespace: str, key: str,
) -> dict | None:
    """A value from a group's store: value, updated_at, written_by, or None."""
    row = conn.execute(
        "SELECT value, updated_at, written_by FROM group_kv "
        "WHERE group_id = ? AND namespace = ? AND key = ?",
        (group_id, namespace, key),
    ).fetchone()
    if row is None:
        return None
    return {
        "value": row["value"],
        "updated_at": row["updated_at"],
        "written_by": row["written_by"],
    }


def group_kv_set(
    conn: sqlite3.Connection, group_id: str, namespace: str, key: str,
    value: str, written_by: str,
) -> None:
    """Upsert a value in a group's store. ``written_by`` is provenance only."""
    conn.execute(
        """
        INSERT INTO group_kv (group_id, namespace, key, value, written_by, updated_at)
        VALUES (?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(group_id, namespace, key) DO UPDATE SET
            value = excluded.value,
            written_by = excluded.written_by,
            updated_at = excluded.updated_at
        """,
        (group_id, namespace, key, value, written_by),
    )


def group_kv_insert(
    conn: sqlite3.Connection, group_id: str, namespace: str, key: str,
    value: str, written_by: str,
) -> None:
    """`kv_insert` for a group's store: raises ``IntegrityError`` if the key exists."""
    conn.execute(
        "INSERT INTO group_kv (group_id, namespace, key, value, written_by, updated_at) "
        "VALUES (?, ?, ?, ?, ?, datetime('now'))",
        (group_id, namespace, key, value, written_by),
    )


def group_kv_delete(
    conn: sqlite3.Connection, group_id: str, namespace: str, key: str,
) -> bool:
    """Delete a key from a group's store. True if it existed."""
    cursor = conn.execute(
        "DELETE FROM group_kv WHERE group_id = ? AND namespace = ? AND key = ?",
        (group_id, namespace, key),
    )
    return cursor.rowcount > 0


def group_kv_list(
    conn: sqlite3.Connection, group_id: str, namespace: str,
) -> list[dict]:
    """Every entry in one of a group's namespaces, ordered by key."""
    rows = conn.execute(
        "SELECT key, value, updated_at, written_by FROM group_kv "
        "WHERE group_id = ? AND namespace = ? ORDER BY key",
        (group_id, namespace),
    ).fetchall()
    return [
        {
            "key": r["key"],
            "value": r["value"],
            "updated_at": r["updated_at"],
            "written_by": r["written_by"],
        }
        for r in rows
    ]


def group_kv_namespaces(conn: sqlite3.Connection, group_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT namespace FROM group_kv WHERE group_id = ? ORDER BY namespace",
        (group_id,),
    ).fetchall()
    return [r["namespace"] for r in rows]


# ============================================================================
# Shared briefing-block cron state
# ============================================================================


def get_briefing_shared_block_last_run(
    conn: sqlite3.Connection, name: str,
) -> str | None:
    """Return the last successful generation time for a shared block, or None."""
    cursor = conn.execute(
        "SELECT last_run_at FROM briefing_shared_block_state WHERE name = ?",
        (name,),
    )
    row = cursor.fetchone()
    return row["last_run_at"] if row else None


def set_briefing_shared_block_last_run(
    conn: sqlite3.Connection, name: str, last_run_at: str,
) -> None:
    """Stamp the last generation time for a shared block. Upsert."""
    conn.execute(
        """
        INSERT INTO briefing_shared_block_state (name, last_run_at)
        VALUES (?, ?)
        ON CONFLICT(name) DO UPDATE SET last_run_at = excluded.last_run_at
        """,
        (name, last_run_at),
    )


# ============================================================================
# Shared briefing-block definitions (admin-editable; admin-shared-briefing-blocks)
# ============================================================================


def _row_to_shared_block_config(row: sqlite3.Row, *, strict: bool = False) -> SharedBlockConfigRow:
    try:
        sources = json.loads(row["sources"]) if strict or row["sources"] else []
    except (json.JSONDecodeError, TypeError):
        if strict:
            raise ValueError("invalid shared block sources") from None
        sources = []
    if not isinstance(sources, list):
        if strict:
            raise ValueError("invalid shared block sources")
        sources = []
    if strict and (row["enabled"] not in (0, 1) or row["trusted"] not in (0, 1)):
        raise ValueError("invalid shared block flag")
    return SharedBlockConfigRow(
        id=int(row["id"]),
        name=row["name"],
        cron=row["cron"],
        title=row["title"] or "",
        directive=row["directive"],
        render_mode=row["render_mode"] or "synthesis",
        enabled=bool(row["enabled"]),
        trusted=bool(row["trusted"]),
        sources=sources,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def list_shared_block_configs(conn: sqlite3.Connection, *, strict: bool = False) -> list[SharedBlockConfigRow]:
    """Return all shared-block definitions, ordered by name."""
    cursor = conn.execute(
        "SELECT * FROM shared_block_configs ORDER BY name"
    )
    return [_row_to_shared_block_config(r, strict=strict) for r in cursor.fetchall()]


def get_shared_block_config(
    conn: sqlite3.Connection, name: str,
) -> SharedBlockConfigRow | None:
    """Return a single shared-block definition by name, or None."""
    row = conn.execute(
        "SELECT * FROM shared_block_configs WHERE name = ?", (name,),
    ).fetchone()
    return _row_to_shared_block_config(row) if row else None


def upsert_shared_block_config(
    conn: sqlite3.Connection,
    *,
    name: str,
    cron: str,
    title: str = "",
    directive: str | None = None,
    render_mode: str = "synthesis",
    enabled: bool = True,
    trusted: bool = False,
    sources: list | None = None,
) -> SharedBlockConfigRow:
    """Create or update a shared-block definition (keyed on ``name``)."""
    sources_json = json.dumps(list(sources or []))
    conn.execute(
        """
        INSERT INTO shared_block_configs
            (name, cron, title, directive, render_mode, enabled, trusted,
             sources, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
        ON CONFLICT(name) DO UPDATE SET
            cron = excluded.cron,
            title = excluded.title,
            directive = excluded.directive,
            render_mode = excluded.render_mode,
            enabled = excluded.enabled,
            trusted = excluded.trusted,
            sources = excluded.sources,
            updated_at = datetime('now')
        """,
        (
            name, cron, title, directive, render_mode,
            1 if enabled else 0, 1 if trusted else 0, sources_json,
        ),
    )
    fresh = get_shared_block_config(conn, name)
    assert fresh is not None
    return fresh


def delete_shared_block_config(conn: sqlite3.Connection, name: str) -> bool:
    """Delete a shared-block definition by name. Returns True if it existed."""
    cursor = conn.execute(
        "DELETE FROM shared_block_configs WHERE name = ?", (name,),
    )
    return cursor.rowcount > 0


# ============================================================================
# Talk polling state functions
# ============================================================================


def get_talk_poll_state(conn: sqlite3.Connection, conversation_token: str) -> int | None:
    """Get the last known message ID for a conversation."""
    cursor = conn.execute(
        "SELECT last_known_message_id FROM talk_poll_state WHERE conversation_token = ?",
        (conversation_token,),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def set_talk_poll_state(
    conn: sqlite3.Connection,
    conversation_token: str,
    message_id: int,
) -> None:
    """Advance the last known message ID for a conversation. Never rewinds it.

    **The cursor only ever moves forward**, and that is enforced here rather
    than at the call sites. It used to be an unconditional upsert, so any
    writer could move a room's cursor backwards — and the reassuring reading,
    that redelivery is idempotent because the cursor guards it, is false: the
    poll advances the cursor at the top of the results loop *before* every
    filter, and below it sit `!command` dispatch, confirmation replies with
    their ack post, and `cancel_for_conversation`. None of those is idempotent
    and only `ingest_message` is deduped, so a rewind re-runs that window —
    a command dispatched twice, an ack posted twice, a confirmation cancelled
    twice.

    There is no legitimate rewind to preserve. Talk comment ids are global and
    monotonic; neither `clear-history` nor deleting a message resets them, so a
    lower id reaching here is a stale writer rather than a correction. With a
    second inbound driver on the way (the signaling event stream), "stale
    writer" stops being hypothetical.

    An INSERT is unguarded, because a room's first cursor has nothing to be
    compared against: `_apply_room_pass` seeds it from `latest_id - 1`, which is
    lower than everything the room will hold afterwards. `updated_at` moves on
    every call, refused id or not — it records when a writer last reported on
    the room, which is how an operator tells a quiet room from a stalled poller.

    The guard does **not** make a forward jump safe, which is the other half of
    the same problem: `_apply_room_pass` still writes its seed only when the
    cursor is still absent, because `MAX` would otherwise carry a room's cursor
    *past* messages nobody has read.

    **A non-integer id is refused here rather than stored**, because with `MAX`
    in place it would not merely look wrong — it would be permanent. SQLite's
    `INTEGER` affinity converts a numeric string (`"501"` stores as `501`), but
    a non-numeric one is stored as TEXT, TEXT sorts above every integer, and no
    later integer can ever win the comparison again: the room goes deaf with
    nothing in the log to say so. Refusing is a warning and a skipped advance,
    which the next poll re-reads; raising would roll back the whole results
    batch and replay the non-idempotent window this function exists to protect.
    A `bool` is an `int` in Python and would compare as 0 or 1 against a real
    id, so it is refused with the rest — the same rule `_has_news` applies to
    the same field coming off the same payload.

    **There is deliberately no way to lower a cursor from here**, which leaves
    one legitimate case unserved: a Nextcloud restored from backup or
    re-provisioned restarts its comment id space, and the room's stored cursor
    is then permanently ahead of every message it will ever be sent. That is an
    operator event with an operator remedy (delete the room's `talk_poll_state`
    row), not something a poller should infer.
    """
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        logger.warning(
            "Refusing a non-integer Talk poll cursor for %s: %r",
            conversation_token, message_id,
        )
        return
    conn.execute(
        """
        INSERT INTO talk_poll_state (conversation_token, last_known_message_id, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(conversation_token) DO UPDATE SET
            last_known_message_id = MAX(
                excluded.last_known_message_id, last_known_message_id
            ),
            updated_at = excluded.updated_at
        """,
        (conversation_token, message_id),
    )


# ============================================================================
# TASKS.md file task functions
# ============================================================================


def is_istota_task_tracked(conn: sqlite3.Connection, user_id: str, content_hash: str) -> bool:
    """Check if a TASKS.md task has already been tracked."""
    cursor = conn.execute(
        "SELECT 1 FROM istota_file_tasks WHERE user_id = ? AND content_hash = ?",
        (user_id, content_hash),
    )
    return cursor.fetchone() is not None


def get_istota_file_task_by_hash(
    conn: sqlite3.Connection, user_id: str, content_hash: str,
) -> IstotaFileTask | None:
    """Get a user's TASKS.md file task by its content hash."""
    row = conn.execute(
        "SELECT id FROM istota_file_tasks WHERE user_id = ? AND content_hash = ?",
        (user_id, content_hash),
    ).fetchone()
    if not row:
        return None
    return get_istota_file_task(conn, row["id"])


def track_istota_file_task(
    conn: sqlite3.Connection,
    user_id: str,
    content_hash: str,
    original_line: str,
    normalized_content: str,
    file_path: str,
    task_id: int,
) -> int:
    """Track a new task from a TASKS.md file."""
    cursor = conn.execute(
        """
        INSERT INTO istota_file_tasks (
            user_id, content_hash, original_line, normalized_content,
            file_path, task_id, status
        ) VALUES (?, ?, ?, ?, ?, ?, 'pending')
        RETURNING id
        """,
        (user_id, content_hash, original_line, normalized_content, file_path, task_id),
    )
    return cursor.fetchone()[0]


def delete_istota_file_task(conn: sqlite3.Connection, istota_task_id: int) -> None:
    """Drop a finished run's row, so the same text can be tracked again (#1174)."""
    conn.execute("DELETE FROM istota_file_tasks WHERE id = ?", (istota_task_id,))


def get_istota_file_task(conn: sqlite3.Connection, istota_task_id: int) -> IstotaFileTask | None:
    """Get a TASKS.md file task by its ID."""
    cursor = conn.execute(
        """
        SELECT id, user_id, content_hash, original_line, normalized_content,
               status, task_id, result_summary, error_message, attempt_count,
               max_attempts, file_path, created_at, started_at, completed_at
        FROM istota_file_tasks WHERE id = ?
        """,
        (istota_task_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return IstotaFileTask(
        id=row["id"],
        user_id=row["user_id"],
        content_hash=row["content_hash"],
        original_line=row["original_line"],
        normalized_content=row["normalized_content"],
        status=row["status"],
        task_id=row["task_id"],
        result_summary=row["result_summary"],
        error_message=row["error_message"],
        attempt_count=row["attempt_count"],
        max_attempts=row["max_attempts"],
        file_path=row["file_path"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
    )


def get_istota_file_task_by_task_id(conn: sqlite3.Connection, task_id: int) -> IstotaFileTask | None:
    """Get a TASKS.md file task by its associated task ID."""
    cursor = conn.execute(
        """
        SELECT id, user_id, content_hash, original_line, normalized_content,
               status, task_id, result_summary, error_message, attempt_count,
               max_attempts, file_path, created_at, started_at, completed_at
        FROM istota_file_tasks WHERE task_id = ?
        """,
        (task_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return IstotaFileTask(
        id=row["id"],
        user_id=row["user_id"],
        content_hash=row["content_hash"],
        original_line=row["original_line"],
        normalized_content=row["normalized_content"],
        status=row["status"],
        task_id=row["task_id"],
        result_summary=row["result_summary"],
        error_message=row["error_message"],
        attempt_count=row["attempt_count"],
        max_attempts=row["max_attempts"],
        file_path=row["file_path"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
    )


def update_istota_file_task_status(
    conn: sqlite3.Connection,
    istota_task_id: int,
    status: str,
    result_summary: str | None = None,
    error_message: str | None = None,
) -> None:
    """Update the status of a TASKS.md file task."""
    if status == "in_progress":
        conn.execute(
            "UPDATE istota_file_tasks SET status = ?, started_at = datetime('now') WHERE id = ?",
            (status, istota_task_id),
        )
    elif status == "completed":
        conn.execute(
            """
            UPDATE istota_file_tasks
            SET status = ?, completed_at = datetime('now'), result_summary = ?
            WHERE id = ?
            """,
            (status, result_summary, istota_task_id),
        )
    elif status == "failed":
        conn.execute(
            """
            UPDATE istota_file_tasks
            SET status = ?, completed_at = datetime('now'), error_message = ?,
                attempt_count = attempt_count + 1
            WHERE id = ?
            """,
            (status, error_message, istota_task_id),
        )
    else:
        conn.execute(
            "UPDATE istota_file_tasks SET status = ? WHERE id = ?",
            (status, istota_task_id),
        )


# ============================================================================
# Scheduled job functions
# ============================================================================


def get_enabled_scheduled_jobs(conn: sqlite3.Connection) -> list[ScheduledJob]:
    """Fetch every scheduled job that may fire.

    The conjunction of the two authors' columns: the user has not switched it
    off in CRON.md, and the scheduler has not suspended it after N consecutive
    failures. A job whose entry in the file does not load does not fire either.
    Nothing arbitrates between them because nothing is stored twice.
    """
    cursor = conn.execute(
        """
        SELECT id, user_id, name, cron_expression, prompt, command,
               conversation_token, output_target, enabled, last_run_at, created_at,
               silent_unless_action, skip_log_channel,
               consecutive_failures, last_error, last_success_at,
               auto_disabled_at, disabled_at, file_error,
               once, model, effort, brain, provider, skill, skill_args,
               publish_shared_kv, publish_shared_kv_trusted, reach, egress_request,
               send_mail, precheck, mail_posture, timezone
        FROM scheduled_jobs
        WHERE enabled = 1 AND auto_disabled_at IS NULL AND file_error IS NULL
        """
    )
    return [_row_to_scheduled_job(row) for row in cursor.fetchall()]


def get_user_scheduled_jobs(conn: sqlite3.Connection, user_id: str) -> list[ScheduledJob]:
    """Fetch all scheduled jobs for a user (enabled and disabled)."""
    cursor = conn.execute(
        """
        SELECT id, user_id, name, cron_expression, prompt, command,
               conversation_token, output_target, enabled, last_run_at, created_at,
               silent_unless_action, skip_log_channel,
               consecutive_failures, last_error, last_success_at,
               auto_disabled_at, disabled_at, file_error,
               once, model, effort, brain, provider, skill, skill_args,
               publish_shared_kv, publish_shared_kv_trusted, reach, egress_request,
               send_mail, precheck, mail_posture, timezone
        FROM scheduled_jobs
        WHERE user_id = ?
        ORDER BY name
        """,
        (user_id,),
    )
    return [_row_to_scheduled_job(row) for row in cursor.fetchall()]


def _row_to_scheduled_job(row: sqlite3.Row) -> ScheduledJob:
    """Convert a database row to a ScheduledJob object."""
    return ScheduledJob(
        id=row["id"],
        user_id=row["user_id"],
        name=row["name"],
        cron_expression=row["cron_expression"],
        prompt=row["prompt"],
        conversation_token=row["conversation_token"],
        output_target=row["output_target"],
        enabled=bool(row["enabled"]),
        last_run_at=row["last_run_at"],
        created_at=row["created_at"],
        command=row["command"] if "command" in row.keys() else None,
        silent_unless_action=bool(row["silent_unless_action"]) if "silent_unless_action" in row.keys() else False,
        skip_log_channel=bool(row["skip_log_channel"]) if "skip_log_channel" in row.keys() else False,
        consecutive_failures=row["consecutive_failures"] if "consecutive_failures" in row.keys() else 0,
        last_error=row["last_error"] if "last_error" in row.keys() else None,
        last_success_at=row["last_success_at"] if "last_success_at" in row.keys() else None,
        auto_disabled_at=row["auto_disabled_at"] if "auto_disabled_at" in row.keys() else None,
        disabled_at=row["disabled_at"] if "disabled_at" in row.keys() else None,
        file_error=row["file_error"] if "file_error" in row.keys() else None,
        once=bool(row["once"]) if "once" in row.keys() else False,
        model=row["model"] if "model" in row.keys() else None,
        effort=row["effort"] if "effort" in row.keys() else None,
        brain=row["brain"] if "brain" in row.keys() else None,
        provider=row["provider"] if "provider" in row.keys() else None,
        skill=row["skill"] if "skill" in row.keys() else None,
        skill_args=row["skill_args"] if "skill_args" in row.keys() else None,
        publish_shared_kv=(
            row["publish_shared_kv"] if "publish_shared_kv" in row.keys() else None
        ),
        publish_shared_kv_trusted=(
            bool(row["publish_shared_kv_trusted"])
            if "publish_shared_kv_trusted" in row.keys()
            else False
        ),
        reach=row["reach"] if "reach" in row.keys() else "private",
        egress_request=row["egress_request"] if "egress_request" in row.keys() else None,
        send_mail=row["send_mail"] if "send_mail" in row.keys() else "held",
        precheck=(row["precheck"] or "") if "precheck" in row.keys() else "",
        mail_posture=(row["mail_posture"] or "") if "mail_posture" in row.keys() else "",
        timezone=row["timezone"] if "timezone" in row.keys() else None,
    )


def set_scheduled_job_last_run(conn: sqlite3.Connection, job_id: int) -> None:
    """Update last_run_at to now for a scheduled job.

    Truncates seconds to :00 so croniter (minute resolution) never computes
    a next-fire time within the same minute, preventing double-fires.
    """
    conn.execute(
        "UPDATE scheduled_jobs SET last_run_at = strftime('%Y-%m-%d %H:%M:00', 'now') WHERE id = ?",
        (job_id,),
    )


def rewind_scheduled_job_last_run(conn: sqlite3.Connection, job_id: int, before: datetime) -> None:
    """Set last_run_at to the minute before ``before`` (an aware instant), so the
    slot at ``before`` comes due again: a precheck that left mail behind."""
    stamp = (before - timedelta(minutes=1)).astimezone(timezone.utc)
    conn.execute(
        "UPDATE scheduled_jobs SET last_run_at = ? WHERE id = ?",
        (stamp.strftime("%Y-%m-%d %H:%M:00"), job_id),
    )


def increment_scheduled_job_failures(
    conn: sqlite3.Connection, job_id: int, error: str,
) -> int:
    """Increment consecutive failure count and store error. Returns new count."""
    conn.execute(
        """
        UPDATE scheduled_jobs
        SET consecutive_failures = consecutive_failures + 1,
            last_error = ?
        WHERE id = ?
        """,
        (error[:500], job_id),
    )
    row = conn.execute(
        "SELECT consecutive_failures FROM scheduled_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    return row[0] if row else 0


def reset_scheduled_job_failures(conn: sqlite3.Connection, job_id: int) -> None:
    """Reset failure tracking on success.

    Lifts a suspension too. Unreachable for a suspended job by definition — a
    suspended job does not fire, so it cannot succeed — but it is the right
    place for the module rescue and for a job re-enabled by hand that then
    works.
    """
    conn.execute(
        """
        UPDATE scheduled_jobs
        SET consecutive_failures = 0, last_error = NULL,
            last_success_at = datetime('now'),
            auto_disabled_at = NULL
        WHERE id = ?
        """,
        (job_id,),
    )


def disable_scheduled_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Switch a job off on the *user's* behalf — the `!cron disable` verb.

    Its counterpart is :func:`suspend_scheduled_job`, and the two must not be
    collapsed back into one. This writes `enabled`, which CRON.md authors and
    the sync overwrites from the file on every tick; that is correct here,
    because `!cron disable` writes the file in the same breath and the sync
    then reads back what the user asked for. The daemon's failure path must
    never come through here: its write would be reverted within the tick,
    which is the defect the column split exists to end.

    It also stamps `disabled_at`, which is not bookkeeping: `enabled = 0` says
    a job is off and does not say who said so, and on a `_module.*` row that
    is load-bearing. Those rows are in nobody's CRON.md, so the module sync's
    legacy rescue arm had nothing to read but the failure count and inferred
    the author from it — reading a user's disable of a job that had already
    failed as the daemon's, and re-enabling it on the next tick past the
    cooldown, indefinitely (ISSUE-392). The stamp is the fact that inference
    was standing in for.
    """
    conn.execute(
        "UPDATE scheduled_jobs "
        "SET enabled = 0, disabled_at = datetime('now') WHERE id = ?",
        (job_id,),
    )


def suspend_scheduled_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Stop a job firing on the *scheduler's* behalf, after N failures.

    Leaves `enabled` alone: the user has not said to switch this job off, and
    saying it for them is what let the next sync tick undo the suspension. Only
    three things clear it — a successful run, `!cron enable`, and an edit to
    what the job dispatches in CRON.md.
    """
    conn.execute(
        "UPDATE scheduled_jobs SET auto_disabled_at = datetime('now') WHERE id = ?",
        (job_id,),
    )


def get_scheduled_job(conn: sqlite3.Connection, job_id: int) -> ScheduledJob | None:
    """Look up a scheduled job by ID."""
    cursor = conn.execute(
        """
        SELECT id, user_id, name, cron_expression, prompt, command,
               conversation_token, output_target, enabled, last_run_at, created_at,
               silent_unless_action, skip_log_channel,
               consecutive_failures, last_error, last_success_at,
               auto_disabled_at, disabled_at, file_error,
               once, model, effort, brain, provider, skill, skill_args,
               publish_shared_kv, publish_shared_kv_trusted, reach, egress_request,
               send_mail, precheck, mail_posture, timezone
        FROM scheduled_jobs
        WHERE id = ?
        """,
        (job_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return _row_to_scheduled_job(row)


def delete_scheduled_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Delete a scheduled job from the database, with what its owner approved for it
    and its `email watch` cursors."""
    from istota.mail import watch
    from istota.rooms import egress

    row = conn.execute(
        "SELECT user_id, name FROM scheduled_jobs WHERE id = ?", (job_id,),
    ).fetchone()
    conn.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
    if row is not None:
        egress.forget_subject(conn, row[0], egress.cron_subject(row[1]))
        watch.forget_job_cursors(conn, row[0], job_id)


def enable_scheduled_job(conn: sqlite3.Connection, job_id: int) -> None:
    """Enable a scheduled job, reset failure count, and reset last_run_at to now.

    The one verb that writes both authors' columns, and the only one that
    should: a person re-enabling a job means "I want this on" and "stop holding
    it back" at once, so it clears the suspension as well.

    Resetting last_run_at prevents the scheduler from treating the re-enable as
    a catch-up opportunity and firing immediately. The next run will occur at the
    next scheduled window after the enable time.

    `disabled_at` goes with them: it records that the user's disable verb was
    used, and a running job carrying that stamp would be a lie to whoever reads
    the column next.

    A job that was off or suspended also loses its `email watch` cursors, so it
    starts from now rather than answering what arrived while it was stopped.
    """
    from istota.briefings.group_migrate import publisher_retired
    from istota.mail import watch
    job = get_scheduled_job(conn, job_id)
    if job and publisher_retired(conn, job.user_id, job.name):
        raise ValueError("publisher_retired")
    if job and (not job.enabled or job.auto_disabled_at is not None):
        watch.forget_job_cursors(conn, job.user_id, job.id)
    conn.execute(
        """
        UPDATE scheduled_jobs
        SET enabled = 1, consecutive_failures = 0, last_error = NULL,
            last_run_at = datetime('now'), auto_disabled_at = NULL,
            disabled_at = NULL
        WHERE id = ?
        """,
        (job_id,),
    )


def get_scheduled_job_by_name(
    conn: sqlite3.Connection, user_id: str, name: str,
) -> ScheduledJob | None:
    """Look up a scheduled job by user_id and name."""
    cursor = conn.execute(
        """
        SELECT id, user_id, name, cron_expression, prompt, command,
               conversation_token, output_target, enabled, last_run_at, created_at,
               silent_unless_action, skip_log_channel,
               consecutive_failures, last_error, last_success_at,
               auto_disabled_at, disabled_at, file_error,
               once, model, effort, brain, provider, skill, skill_args,
               publish_shared_kv, publish_shared_kv_trusted, reach, egress_request,
               send_mail, precheck, mail_posture, timezone
        FROM scheduled_jobs
        WHERE user_id = ? AND name = ?
        """,
        (user_id, name),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return _row_to_scheduled_job(row)


# ============================================================================
# Worker pool isolation queries
# ============================================================================


def get_users_with_pending_interactive_tasks(conn: sqlite3.Connection) -> list[str]:
    """Get users with pending interactive (talk/email) tasks."""
    cursor = conn.execute(
        """
        SELECT DISTINCT user_id FROM tasks
        WHERE status = 'pending'
        AND source_type IN ('talk', 'email')
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        """
    )
    return [row[0] for row in cursor.fetchall()]


def get_users_with_pending_background_tasks(conn: sqlite3.Connection) -> list[str]:
    """Get users with pending background (non-interactive) tasks only."""
    cursor = conn.execute(
        f"""
        SELECT DISTINCT user_id FROM tasks
        WHERE status = 'pending'
        AND source_type NOT IN ('talk', 'email', {_INLINE_ONLY_IN})
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        """
    )
    return [row[0] for row in cursor.fetchall()]


#: The lane `_module.*` jobs run in, one at a time per user (#1542).
MODULE_QUEUE = "module"

# Longest-waiting user first, for both queue scans. `dispatch` walks this list
# and breaks at the instance cap, so the order decides who gets a worker when
# there are more users with pending work than slots. It used to be a bare
# `SELECT DISTINCT` with no `ORDER BY` — arbitrary — which meant a user late in
# whatever order SQLite returned could get zero workers tick after tick while a
# user flooding the instance reliably held theirs (ISSUE-250). With the default
# caps, three users with pending work saturate the five foreground slots, so
# this is reachable at very ordinary volumes and is not an attack-only concern.
#
# Oldest-pending-first rather than round-robin: it needs no remembered offset
# (dispatch is called every ~0.5s and holds no scan state), and it ages
# naturally — a user passed over on one tick has an older oldest-task on the
# next, so they move up rather than depending on where a rotation happens to
# be. It is not strict fairness; it is the property the per-user caps were
# always meant to imply, which is that waiting eventually wins.
_PENDING_USERS_SQL = """
        SELECT user_id FROM tasks
        WHERE status = 'pending'
        AND queue = ?
        AND source_type NOT IN ({inline_only})
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        GROUP BY user_id
        ORDER BY MIN(created_at) ASC, user_id ASC
        """


def get_users_with_pending_fg_queue_tasks(conn: sqlite3.Connection) -> list[str]:
    """Users with pending foreground tasks, longest-waiting first."""
    cursor = conn.execute(
        _PENDING_USERS_SQL.format(inline_only=_INLINE_ONLY_IN), ("foreground",),
    )
    return [row[0] for row in cursor.fetchall()]


def get_users_with_pending_bg_queue_tasks(conn: sqlite3.Connection) -> list[str]:
    """Users with pending background tasks, longest-waiting first."""
    cursor = conn.execute(
        _PENDING_USERS_SQL.format(inline_only=_INLINE_ONLY_IN), ("background",),
    )
    return [row[0] for row in cursor.fetchall()]


def get_users_with_pending_assignment_queue_tasks(conn: sqlite3.Connection) -> list[str]:
    """Users with pending assignment wakes, longest-waiting first."""
    cursor = conn.execute(
        _PENDING_USERS_SQL.format(inline_only=_INLINE_ONLY_IN), ("assignment",),
    )
    return [row[0] for row in cursor.fetchall()]


def get_users_with_pending_module_queue_tasks(conn: sqlite3.Connection) -> list[str]:
    """Users with pending module jobs (`_module.*`), longest-waiting first."""
    cursor = conn.execute(
        _PENDING_USERS_SQL.format(inline_only=_INLINE_ONLY_IN), (MODULE_QUEUE,),
    )
    return [row[0] for row in cursor.fetchall()]


def count_running_tasks(conn: sqlite3.Connection) -> int:
    """Count all tasks currently in the ``running`` state.

    Process-wide denominator for the scheduler_stats health line — a thread
    or fd spike with zero running tasks is a leak, the same spike during
    heavy task processing is expected.
    """
    cursor = conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'running'")
    return cursor.fetchone()[0]


def count_pending_tasks_for_user_queue(
    conn: sqlite3.Connection, user_id: str, queue: str,
) -> int:
    """Count pending tasks for a specific user and queue type.

    Raw backlog: counts every ready pending row, ignoring the per-channel
    single-active gate. Use for status / observability. For spawn-or-poll
    decisions use count_claimable_tasks_for_user_queue, which excludes tasks
    claim_task would currently refuse.
    """
    cursor = conn.execute(
        """
        SELECT COUNT(*) FROM tasks
        WHERE user_id = ? AND queue = ? AND status = 'pending'
        AND (scheduled_for IS NULL OR scheduled_for <= datetime('now'))
        """,
        (user_id, queue),
    )
    return cursor.fetchone()[0]


def count_claimable_tasks_for_user_queue(
    conn: sqlite3.Connection, user_id: str, queue: str,
) -> int:
    """Count pending tasks for (user, queue) that claim_task could claim *now*.

    Shares claim_task's WHERE clause (`_claimable_where`), so dispatch's
    spawn count and the idle worker's pre-check never count a task claim_task
    would refuse. Without this, a follow-up queued behind an active task in the
    same room reads as "1 pending" to dispatch (spawns a doomed worker) and to
    the idle pre-check (busy-polls claim_task every tick) for the whole lifetime
    of the blocking task.

    It does NOT replay the stale-lock / stuck-running maintenance UPDATEs
    claim_task runs first; a soon-to-be-released stuck task is simply not counted
    until released (a safe undercount, picked up on the next tick).
    """
    where_clause, params = _claimable_where(user_id, queue)
    cursor = conn.execute(
        f"SELECT COUNT(*) FROM tasks WHERE {where_clause}",
        params,
    )
    return cursor.fetchone()[0]


def count_long_running_tasks_by_user(
    conn: sqlite3.Connection, queue: str, threshold_minutes: int,
) -> dict[str, int]:
    """Per-user count of running tasks on ``queue`` older than the threshold.

    Feeds the scheduler's elapsed-time slot reclassification: a task that has
    demonstrated it is not interactive stops counting against the user's
    interactive worker cap. See `plan_foreground_slots` in scheduler.py.

    A dict rather than a per-user call because dispatch already builds its
    pending counts in one pre-lock scan, and a per-user variant would put N
    queries inside a tick that runs every ~0.5s.

    Only `running` counts. A pending task holds no worker to discount however
    long it has waited, and `started_at` is NULL until the row goes running —
    so the age predicate excludes both, which is also the specified reading of
    a NULL `started_at`: unknown age counts as short, keeping the interactive
    cap tight rather than loose.

    A non-positive `threshold_minutes` is the off switch and returns empty
    without querying; zero would otherwise make every task long the instant it
    started.
    """
    if threshold_minutes <= 0:
        return {}
    cursor = conn.execute(
        """
        SELECT user_id, COUNT(*) FROM tasks
        WHERE status = 'running'
        AND queue = ?
        AND started_at < datetime('now', ?)
        GROUP BY user_id
        """,
        (queue, f"-{int(threshold_minutes)} minutes"),
    )
    return {row[0]: row[1] for row in cursor.fetchall()}


def has_active_foreground_task_for_channel(
    conn: sqlite3.Connection, conversation_token: str,
) -> bool:
    """Check if there's an active foreground task for the given channel.

    Active means pending, locked, or running — but not if cancellation
    has been requested (the task is winding down).
    """
    cursor = conn.execute(
        """
        SELECT 1 FROM tasks
        WHERE conversation_token = ?
        AND queue = 'foreground'
        AND status IN ('pending', 'locked', 'running')
        AND cancel_requested = 0
        LIMIT 1
        """,
        (conversation_token,),
    )
    return cursor.fetchone() is not None


# ============================================================================
# Sleep cycle state functions
# ============================================================================


def get_sleep_cycle_last_run(
    conn: sqlite3.Connection,
    user_id: str,
) -> tuple[str | None, int | None]:
    """
    Get the last sleep cycle run state for a user.

    Returns (last_run_at, last_processed_task_id).
    """
    cursor = conn.execute(
        "SELECT last_run_at, last_processed_task_id FROM sleep_cycle_state WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None, None
    return row["last_run_at"], row["last_processed_task_id"]


def get_sleep_cycle_cursor(
    conn: sqlite3.Connection, user_id: str,
) -> tuple[str | None, int | None]:
    """The last task the user's sleep cycle read: ``(completed_at, task_id)``.

    ``completed_at`` is None on a row an older release wrote, whose id alone
    is the watermark until the next run that reads something (ISSUE-1077).
    """
    row = conn.execute(
        "SELECT last_processed_completed_at, last_processed_task_id "
        "FROM sleep_cycle_state WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    if not row:
        return None, None
    return row["last_processed_completed_at"], row["last_processed_task_id"]


def set_sleep_cycle_last_run(
    conn: sqlite3.Connection,
    user_id: str,
    last_task_id: int | None,
    last_completed_at: str | None = None,
) -> None:
    """Stamp the run and move the watermark to the last task it read."""
    conn.execute(
        """
        INSERT INTO sleep_cycle_state
            (user_id, last_run_at, last_processed_task_id, last_processed_completed_at)
        VALUES (?, datetime('now'), ?, ?)
        ON CONFLICT (user_id) DO UPDATE SET
            last_run_at = datetime('now'),
            last_processed_task_id = excluded.last_processed_task_id,
            last_processed_completed_at = excluded.last_processed_completed_at
        """,
        (user_id, last_task_id, last_completed_at),
    )


def record_sleep_cycle_run(conn: sqlite3.Connection, user_id: str) -> None:
    """Stamp `last_run_at` and leave the task watermark where it is.

    For a run that made its brain call but wrote nothing (ISSUE-1078): the
    stamp is what makes the cycle wait for its next scheduled run, and the
    watermark stays because nothing was read into memory.
    """
    conn.execute(
        """
        INSERT INTO sleep_cycle_state (user_id, last_run_at)
        VALUES (?, datetime('now'))
        ON CONFLICT (user_id) DO UPDATE SET last_run_at = datetime('now')
        """,
        (user_id,),
    )


def get_facts_reviewed_at(conn: sqlite3.Connection, user_id: str) -> str | None:
    """When the review of old facts last ran for a user, in UTC."""
    row = conn.execute(
        "SELECT facts_reviewed_at FROM sleep_cycle_state WHERE user_id = ?", (user_id,),
    ).fetchone()
    return row["facts_reviewed_at"] if row else None


def set_facts_reviewed_at(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute(
        """
        INSERT INTO sleep_cycle_state (user_id, facts_reviewed_at)
        VALUES (?, datetime('now'))
        ON CONFLICT (user_id) DO UPDATE SET facts_reviewed_at = datetime('now')
        """,
        (user_id,),
    )


# ============================================================================
# Channel sleep cycle state functions
# ============================================================================


def get_channel_sleep_cycle_last_run(
    conn: sqlite3.Connection,
    conversation_token: str,
) -> tuple[str | None, int | None]:
    """
    Get the last channel sleep cycle run state.

    Returns (last_run_at, last_processed_task_id).
    """
    cursor = conn.execute(
        "SELECT last_run_at, last_processed_task_id FROM channel_sleep_cycle_state WHERE conversation_token = ?",
        (conversation_token,),
    )
    row = cursor.fetchone()
    if not row:
        return None, None
    return row["last_run_at"], row["last_processed_task_id"]


def get_channel_sleep_cycle_cursor(
    conn: sqlite3.Connection, conversation_token: str,
) -> tuple[str | None, int | None]:
    """`get_sleep_cycle_cursor` for a room."""
    row = conn.execute(
        "SELECT last_processed_completed_at, last_processed_task_id "
        "FROM channel_sleep_cycle_state WHERE conversation_token = ?",
        (conversation_token,),
    ).fetchone()
    if not row:
        return None, None
    return row["last_processed_completed_at"], row["last_processed_task_id"]


def set_channel_sleep_cycle_last_run(
    conn: sqlite3.Connection,
    conversation_token: str,
    last_task_id: int | None,
    last_completed_at: str | None = None,
) -> None:
    """`set_sleep_cycle_last_run` for a room."""
    conn.execute(
        """
        INSERT INTO channel_sleep_cycle_state
            (conversation_token, last_run_at, last_processed_task_id,
             last_processed_completed_at)
        VALUES (?, datetime('now'), ?, ?)
        ON CONFLICT (conversation_token) DO UPDATE SET
            last_run_at = datetime('now'),
            last_processed_task_id = excluded.last_processed_task_id,
            last_processed_completed_at = excluded.last_processed_completed_at
        """,
        (conversation_token, last_task_id, last_completed_at),
    )


def _after_sleep_cursor(
    after_task_id: int | None, after_completed_at: str | None,
) -> tuple[str, list]:
    """The SQL that keeps tasks after a sleep cycle's watermark, and its params.

    With a completion time it is the ``(completed_at, id)`` order (ISSUE-1077):
    ids are assigned at creation, so a lower id that completes later — a task
    parked for confirmation, a long one, a retry — is still after the mark. A
    row from before the column has only the id, and keeps the id rule until its
    next run that reads something.
    """
    if after_completed_at is not None:
        return (
            " AND (completed_at > ? OR (completed_at = ? AND id > ?))",
            [after_completed_at, after_completed_at, after_task_id or 0],
        )
    if after_task_id is not None:
        return " AND id > ?", [after_task_id]
    return "", []


def record_channel_sleep_cycle_run(
    conn: sqlite3.Connection, conversation_token: str,
) -> None:
    """`record_sleep_cycle_run` for a room."""
    conn.execute(
        """
        INSERT INTO channel_sleep_cycle_state (conversation_token, last_run_at)
        VALUES (?, datetime('now'))
        ON CONFLICT (conversation_token) DO UPDATE SET last_run_at = datetime('now')
        """,
        (conversation_token,),
    )


def get_completed_channel_tasks_since(
    conn: sqlite3.Connection,
    conversation_token: str,
    since_datetime: str,
    after_task_id: int | None = None,
    after_completed_at: str | None = None,
) -> list[Task]:
    """
    Fetch completed tasks for a conversation token since a given datetime.

    ``since_datetime`` is compared as text with ``completed_at``, so it must be
    in the same ``YYYY-MM-DD HH:MM:SS`` form (an ISO ``T`` sorts above every
    time on its own day). ``after_task_id`` / ``after_completed_at`` are the
    sleep cycle's watermark (`_after_sleep_cursor`).

    Returns list of Task objects ordered by id ascending.

    A turn from when one person alone read the room, and every job and briefing,
    is cut to what the transcript shows (`turns_as_the_room_shows`), since
    whoever is in the room reads the notes this feeds. Only its own user, alone
    in the room again or still, keeps it whole; where nobody can be named it is
    cut (#1428).

    Excludes a guest's turn (multiplayer D2): a guest's words are extracted into
    nobody's memory, and `CHANNEL.md` is read by every later task in the room.
    Excludes an incognito room's turns (ISSUE-892): its `CHANNEL.md` is the
    user's to write, by hand or by asking, and nothing extracts into it.
    Excludes a skill or command task (ISSUE-987): its result is a program's
    output, not an exchange.
    Excludes ``withheld_from_room`` (ISSUE-255): the channel sleep cycle distils
    what it collects into ``CHANNEL.md``, which is durable and reaches every
    later prompt in the room — so an exchange deliberately kept out of the room
    must not arrive there by the back door.
    """
    refs = _room_ref_tokens(conn, conversation_token, include_surface_refs=False)
    marks = ", ".join("?" for _ in refs)
    query = f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE conversation_token IN ({marks})
        AND status = 'completed'
        AND result IS NOT NULL
        AND completed_at >= ?
        AND COALESCE(withheld_from_room, 0) = 0
        AND guest_participant_id IS NULL
        AND incognito = 0
        AND {TURN_KEPT_SQL}
        AND {answered_by_model_sql()}
    """
    params: list = [*refs, since_datetime]

    after_sql, after_params = _after_sleep_cursor(after_task_id, after_completed_at)
    query += after_sql
    params.extend(after_params)

    query += " ORDER BY id ASC"

    tasks = [_row_to_task(row) for row in conn.execute(query, params).fetchall()]
    return turns_as_the_room_shows(
        conn, conversation_token, tasks, viewer=_only_reader(conn, conversation_token),
    )


def get_active_channel_tokens(
    conn: sqlite3.Connection,
    since_datetime: str,
) -> list[str]:
    """
    Get distinct conversation tokens from recent completed tasks.

    Used to auto-discover active channels for sleep cycle processing.

    Excludes ``withheld_from_room`` (ISSUE-255) to match the collector this feeds.
    A room whose only recent traffic was withheld is not an active channel, and
    discovering it anyway would run a distillation pass over the empty string
    ``gather_channel_data`` returns — once per cycle, for as long as the mail
    keeps arriving.
    """
    cursor = conn.execute(
        f"""
        SELECT DISTINCT conversation_token
        FROM tasks
        WHERE status = 'completed'
        AND conversation_token IS NOT NULL
        AND conversation_token != ''
        AND completed_at >= ?
        AND COALESCE(withheld_from_room, 0) = 0
        AND guest_participant_id IS NULL
        AND incognito = 0
        AND {answered_by_model_sql()}
        ORDER BY conversation_token
        """,
        (since_datetime,),
    )
    return sorted({
        _canonical_room_token(conn, row[0], cross_surface=False)
        for row in cursor.fetchall()
    })


def get_completed_tasks_since(
    conn: sqlite3.Connection,
    user_id: str,
    since_datetime: str,
    after_task_id: int | None = None,
    after_completed_at: str | None = None,
) -> list[Task]:
    """
    Fetch completed tasks for a user since a given datetime.

    A guest's turn run as this user (multiplayer D2) is not theirs to learn
    from: it is extracted into nobody's memory, so it is excluded here. So is a
    turn in an incognito room (ISSUE-892), which the playbook distiller reads
    through the same gather, and a skill or command task (ISSUE-987), whose
    result is a program's output rather than anything the user said or was told.

    Args:
        since_datetime: UTC, in `completed_at`'s ``YYYY-MM-DD HH:MM:SS`` form;
            it is compared as text, and an ISO ``T`` sorts above every time on
            its own day.
        after_task_id, after_completed_at: the sleep cycle's watermark
            (`_after_sleep_cursor`).

    Returns list of Task objects ordered by id ascending.
    """
    query = f"""
        SELECT {_TASK_COLUMNS}
        FROM tasks
        WHERE user_id = ?
        AND status = 'completed'
        AND result IS NOT NULL
        AND completed_at >= ?
        AND guest_participant_id IS NULL
        AND incognito = 0
        AND {TURN_KEPT_SQL}
        AND {answered_by_model_sql()}
    """
    params: list = [user_id, since_datetime]

    after_sql, after_params = _after_sleep_cursor(after_task_id, after_completed_at)
    query += after_sql
    params.extend(after_params)

    query += " ORDER BY id ASC"

    cursor = conn.execute(query, params)
    return [_row_to_task(row) for row in cursor.fetchall()]


def list_istota_file_tasks(
    conn: sqlite3.Connection,
    user_id: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[IstotaFileTask]:
    """List TASKS.md file tasks with optional filters."""
    query = "SELECT * FROM istota_file_tasks WHERE 1=1"
    params: list = []

    if user_id:
        query += " AND user_id = ?"
        params.append(user_id)
    if status:
        query += " AND status = ?"
        params.append(status)

    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    cursor = conn.execute(query, params)
    return [
        IstotaFileTask(
            id=row["id"],
            user_id=row["user_id"],
            content_hash=row["content_hash"],
            original_line=row["original_line"],
            normalized_content=row["normalized_content"],
            status=row["status"],
            task_id=row["task_id"],
            result_summary=row["result_summary"],
            error_message=row["error_message"],
            attempt_count=row["attempt_count"],
            max_attempts=row["max_attempts"],
            file_path=row["file_path"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
        )
        for row in cursor.fetchall()
    ]


# ============================================================================
# Heartbeat state functions
# ============================================================================


@dataclass
class HeartbeatState:
    """State for a heartbeat check."""
    user_id: str
    check_name: str
    last_check_at: str | None
    last_alert_at: str | None
    last_healthy_at: str | None
    last_error_at: str | None
    consecutive_errors: int
    #: The failing set the last alert was about, for a check type that names
    #: one. None for every other type, and on a row written before the column
    #: existed.
    last_alert_signature: str | None = None


def get_heartbeat_state(
    conn: sqlite3.Connection,
    user_id: str,
    check_name: str,
) -> HeartbeatState | None:
    """Get the state for a heartbeat check."""
    cursor = conn.execute(
        """
        SELECT user_id, check_name, last_check_at, last_alert_at,
               last_healthy_at, last_error_at, consecutive_errors,
               last_alert_signature
        FROM heartbeat_state
        WHERE user_id = ? AND check_name = ?
        """,
        (user_id, check_name),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return HeartbeatState(
        user_id=row["user_id"],
        check_name=row["check_name"],
        last_check_at=row["last_check_at"],
        last_alert_at=row["last_alert_at"],
        last_healthy_at=row["last_healthy_at"],
        last_error_at=row["last_error_at"],
        consecutive_errors=row["consecutive_errors"],
        last_alert_signature=row["last_alert_signature"],
    )


def update_heartbeat_state(
    conn: sqlite3.Connection,
    user_id: str,
    check_name: str,
    *,
    last_check_at: bool = False,
    last_alert_at: bool = False,
    last_healthy_at: bool = False,
    last_error_at: bool = False,
    reset_errors: bool = False,
    increment_errors: bool = False,
    last_alert_signature: str | None = None,
    clear_alert_signature: bool = False,
) -> None:
    """
    Update heartbeat state fields.

    Pass True for timestamp fields to set them to now.
    Pass reset_errors=True to reset consecutive_errors to 0.
    Pass increment_errors=True to increment consecutive_errors.

    ``last_alert_signature`` records what the alert just sent was *about*;
    ``clear_alert_signature`` forgets it. They are two parameters rather than
    one nullable value because ``None`` already means "leave it alone" for
    every other field here, and a recovery has to be able to say "forget it"
    without that reading as "don't touch it" — otherwise a deployment that
    broke, was fixed, and broke the same way again would never page a second
    time. Passing both is a caller error and the clear wins, since it is the
    safer of the two: it can only cause an extra alert, never a missing one.
    """
    # Ensure row exists first
    conn.execute(
        """
        INSERT INTO heartbeat_state (user_id, check_name)
        VALUES (?, ?)
        ON CONFLICT (user_id, check_name) DO NOTHING
        """,
        (user_id, check_name),
    )

    updates = []
    params: list = []
    if last_check_at:
        updates.append("last_check_at = datetime('now')")
    if last_alert_at:
        updates.append("last_alert_at = datetime('now')")
    if last_healthy_at:
        updates.append("last_healthy_at = datetime('now')")
    if last_error_at:
        updates.append("last_error_at = datetime('now')")
    if reset_errors:
        updates.append("consecutive_errors = 0")
    if increment_errors:
        updates.append("consecutive_errors = consecutive_errors + 1")
    if clear_alert_signature:
        updates.append("last_alert_signature = NULL")
    elif last_alert_signature is not None:
        updates.append("last_alert_signature = ?")
        params.append(last_alert_signature)

    if updates:
        params.extend([user_id, check_name])
        conn.execute(
            f"""
            UPDATE heartbeat_state
            SET {", ".join(updates)}
            WHERE user_id = ? AND check_name = ?
            """,
            params,
        )


# ============================================================================
# Reminder state functions (for shuffle-queue rotation)
# ============================================================================


@dataclass
class ReminderState:
    """State for reminder rotation queue."""
    user_id: str
    queue: list[int]  # Remaining reminder indices
    content_hash: str  # Hash of reminders content


def get_reminder_state(conn: sqlite3.Connection, user_id: str) -> ReminderState | None:
    """Get the reminder rotation state for a user."""
    cursor = conn.execute(
        "SELECT user_id, queue, content_hash FROM reminder_state WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return ReminderState(
        user_id=row["user_id"],
        queue=json.loads(row["queue"]),
        content_hash=row["content_hash"],
    )


def set_reminder_state(
    conn: sqlite3.Connection,
    user_id: str,
    queue: list[int],
    content_hash: str,
) -> None:
    """Set the reminder rotation state for a user."""
    conn.execute(
        """
        INSERT INTO reminder_state (user_id, queue, content_hash, updated_at)
        VALUES (?, ?, ?, datetime('now'))
        ON CONFLICT (user_id) DO UPDATE SET
            queue = excluded.queue,
            content_hash = excluded.content_hash,
            updated_at = datetime('now')
        """,
        (user_id, json.dumps(queue), content_hash),
    )


# ============================================================================
# Skills fingerprint functions
# ============================================================================


def get_user_skills_fingerprint(conn: sqlite3.Connection, user_id: str) -> str | None:
    """Get the stored skills fingerprint for a user."""
    cursor = conn.execute(
        "SELECT fingerprint FROM user_skills_fingerprint WHERE user_id = ?",
        (user_id,),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def set_user_skills_fingerprint(conn: sqlite3.Connection, user_id: str, fingerprint: str) -> None:
    """Store or update the skills fingerprint for a user."""
    conn.execute(
        """
        INSERT INTO user_skills_fingerprint (user_id, fingerprint, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT (user_id) DO UPDATE SET
            fingerprint = excluded.fingerprint,
            updated_at = datetime('now')
        """,
        (user_id, fingerprint),
    )


# ============================================================================


# ============================================================================
# Talk message cache functions
# ============================================================================


def upsert_talk_messages(
    conn: sqlite3.Connection,
    conversation_token: str,
    messages: list[dict],
) -> int:
    """Bulk insert/replace Talk API messages into the cache.

    Maps raw API field names to DB columns. Returns count of rows affected.
    """
    if not messages:
        return 0

    count = 0
    for msg in messages:
        parent = msg.get("parent")
        parent_id = None
        if isinstance(parent, dict) and parent.get("id"):
            parent_id = parent["id"]

        message_params = msg.get("messageParameters")
        if message_params is not None:
            params_json = json.dumps(message_params)
        else:
            params_json = None

        conn.execute(
            """
            INSERT INTO talk_messages (
                message_id, conversation_token, actor_id, actor_display_name,
                actor_type, message_text, message_type, message_parameters,
                timestamp, reference_id, deleted, parent_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(conversation_token, message_id) DO UPDATE SET
                actor_id = excluded.actor_id,
                actor_display_name = excluded.actor_display_name,
                actor_type = excluded.actor_type,
                message_text = excluded.message_text,
                message_type = excluded.message_type,
                message_parameters = excluded.message_parameters,
                timestamp = excluded.timestamp,
                deleted = excluded.deleted,
                parent_id = excluded.parent_id,
                reference_id = CASE
                    WHEN talk_messages.reference_id LIKE '%:result'
                    THEN talk_messages.reference_id
                    ELSE excluded.reference_id
                END
            """,
            (
                msg.get("id"),
                conversation_token,
                msg.get("actorId", ""),
                msg.get("actorDisplayName", ""),
                msg.get("actorType", "users"),
                msg.get("message", ""),
                msg.get("messageType", "comment"),
                params_json,
                msg.get("timestamp", 0),
                msg.get("referenceId"),
                1 if msg.get("deleted") else 0,
                parent_id,
            ),
        )
        count += 1
    return count


def get_cached_talk_messages(
    conn: sqlite3.Connection,
    conversation_token: str,
    limit: int = 100,
) -> list[dict]:
    """Retrieve cached messages in oldest-first order (same format as Talk API).

    Returns dicts matching the structure that build_talk_context() expects.
    """
    cursor = conn.execute(
        """
        SELECT message_id, actor_id, actor_display_name, actor_type,
               message_text, message_type, message_parameters,
               timestamp, reference_id, deleted, parent_id
        FROM talk_messages
        WHERE conversation_token = ?
        ORDER BY message_id DESC
        LIMIT ?
        """,
        (conversation_token, limit),
    )
    rows = cursor.fetchall()

    # Reverse to oldest-first (query fetches newest-first for LIMIT)
    messages = []
    for row in reversed(rows):
        params = row["message_parameters"]
        if params is not None:
            try:
                params = json.loads(params)
            except (json.JSONDecodeError, TypeError):
                params = {}
        else:
            params = {}

        msg = {
            "id": row["message_id"],
            "actorId": row["actor_id"],
            "actorDisplayName": row["actor_display_name"],
            "actorType": row["actor_type"],
            "message": row["message_text"],
            "messageType": row["message_type"],
            "messageParameters": params,
            "timestamp": row["timestamp"],
            "referenceId": row["reference_id"],
            "deleted": bool(row["deleted"]),
        }
        if row["parent_id"] is not None:
            msg["parent"] = {"id": row["parent_id"]}
        messages.append(msg)

    return messages


def has_cached_talk_messages(
    conn: sqlite3.Connection,
    conversation_token: str,
) -> bool:
    """Check if any cached messages exist for a conversation."""
    cursor = conn.execute(
        "SELECT 1 FROM talk_messages WHERE conversation_token = ? LIMIT 1",
        (conversation_token,),
    )
    return cursor.fetchone() is not None


def cleanup_old_talk_messages(
    conn: sqlite3.Connection,
    max_per_conversation: int = 200,
) -> int:
    """Trim cached talk messages to keep only the latest N per conversation.

    Uses a per-conversation cap instead of time-based retention to avoid
    deleting old-but-still-useful context messages (which would trigger
    repeated backfills).

    Returns count of rows deleted.
    """
    cursor = conn.execute(
        """
        DELETE FROM talk_messages
        WHERE rowid IN (
            SELECT rowid FROM talk_messages AS t
            WHERE (
                SELECT COUNT(*) FROM talk_messages AS t2
                WHERE t2.conversation_token = t.conversation_token
                  AND t2.message_id >= t.message_id
            ) > ?
        )
        """,
        (max_per_conversation,),
    )
    return cursor.rowcount


# ============================================================================
# Geocode cache functions
# ============================================================================


def get_cached_geocode(
    conn: sqlite3.Connection,
    location_text: str,
) -> tuple[float, float] | None:
    """Look up a cached geocode result. Returns (lat, lon) or None."""
    cursor = conn.execute(
        "SELECT lat, lon FROM geocode_cache WHERE location_text = ?",
        (location_text,),
    )
    row = cursor.fetchone()
    if row:
        return (row["lat"], row["lon"])
    return None


def cache_geocode(
    conn: sqlite3.Connection,
    location_text: str,
    lat: float,
    lon: float,
) -> None:
    """Cache a geocode result."""
    conn.execute(
        """
        INSERT OR REPLACE INTO geocode_cache (location_text, lat, lon)
        VALUES (?, ?, ?)
        """,
        (location_text, lat, lon),
    )


def get_reverse_geocode(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
) -> dict | None:
    """Look up a cached reverse geocode result. Returns dict or None."""
    lat_rounded = round(lat, 4)
    lon_rounded = round(lon, 4)
    cursor = conn.execute(
        """SELECT display_name, neighborhood, suburb, road, city
           FROM reverse_geocode_cache
           WHERE lat_rounded = ? AND lon_rounded = ?""",
        (lat_rounded, lon_rounded),
    )
    row = cursor.fetchone()
    if row:
        return dict(row)
    return None


def cache_reverse_geocode(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    result: dict,
) -> None:
    """Cache a reverse geocode result. Rounds to 4 decimal places (~11m)."""
    lat_rounded = round(lat, 4)
    lon_rounded = round(lon, 4)
    conn.execute(
        """INSERT OR REPLACE INTO reverse_geocode_cache
           (lat_rounded, lon_rounded, display_name, neighborhood, suburb, road, city, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            lat_rounded,
            lon_rounded,
            result.get("display_name"),
            result.get("neighborhood"),
            result.get("suburb"),
            result.get("road"),
            result.get("city"),
            json.dumps(result.get("raw", {})),
        ),
    )


def cleanup_old_geocodes(conn: sqlite3.Connection, retention_days: int) -> int:
    """Delete looked-up addresses older than ``retention_days`` from both caches.

    A row whose ``created_at`` SQLite cannot read, or that lies ahead of the
    clock, would stay for good, so it goes too; nothing refers to a row, and a
    miss looks it up again.
    """
    deleted = 0
    for table in ("geocode_cache", "reverse_geocode_cache"):
        deleted += conn.execute(
            f"DELETE FROM {table} WHERE julianday(created_at) IS NULL "
            "OR julianday(created_at) > julianday('now', '+1 day') "
            "OR julianday(created_at) < julianday('now', ? || ' days')",
            (f"-{retention_days}",),
        ).rowcount
    return deleted


def has_cached_geocodes(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM geocode_cache) "
        "OR EXISTS (SELECT 1 FROM reverse_geocode_cache)"
    ).fetchone()
    return bool(row[0])


# ---------------------------------------------------------------------------
# code_review call budget
# ---------------------------------------------------------------------------


def code_review_calls_get(conn: sqlite3.Connection, task_id: int) -> int:
    """Review rounds this task has already spent.

    Zero for a task that has never run one. The table's `ON DELETE CASCADE` is
    decorative like every other FK in this module — `PRAGMA foreign_keys` is
    never enabled on these connections — so a counter does outlive its task and
    is pruned by whatever sweeps `tasks`, not by the constraint.
    """
    row = conn.execute(
        "SELECT calls FROM code_review_calls WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return int(row["calls"]) if row else 0


def code_review_calls_increment(
    conn: sqlite3.Connection, task_id: int, count: int = 1
) -> int:
    """Count `count` review rounds against a task. Returns the new total.

    `count` is not always 1: a review whose reviewers took the `need_files`
    round trip spent two model rounds and charges both in one call. Doing it in
    one statement rather than looping is what keeps the upsert's guarantee —
    two reviews for one task cannot interleave into a single increment.

    Commits in its own transaction, like the other control-signal writes: the
    caller is a short-lived CLI process and the count must survive it.
    """
    row = conn.execute(
        """
        INSERT INTO code_review_calls (task_id, calls, updated_at)
        VALUES (?, ?, datetime('now'))
        ON CONFLICT(task_id) DO UPDATE
            SET calls = calls + excluded.calls, updated_at = datetime('now')
        RETURNING calls
        """,
        (task_id, count),
    ).fetchone()
    conn.commit()
    return int(row["calls"])


# ---------------------------------------------------------------------------
# Token/cost usage (`task_usage`, `task_usage_models`)
#
# Every date comparison in this section builds its bounds in the ISO-Z format
# `task_usage.created_at` stores. Do NOT reach for the `datetime('now', '-N
# days')` idiom `cleanup_old_tasks` uses: against ISO-Z values ' ' sorts below
# 'T' and same-day comparisons invert, which loses rows without raising.
# `unmeasured_task_count` is the one function here that reads `tasks`, and it
# therefore takes the *other* format — see its docstring.
# ---------------------------------------------------------------------------

USAGE_GROUP_BY = {
    "day": "substr(u.created_at, 1, 10)",
    "user": "u.user_id",
    "source": "u.source_type",
    "brain": "u.brain_kind",
    "origin": "u.origin",
    # "model" is handled separately: it reads the child table, because a
    # multi-model run has no single model on its parent row.
}


def iso_utc_now() -> str:
    """`task_usage.created_at`'s format, for building query bounds in Python."""
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def iso_utc_days_ago(days: float) -> str:
    """An ISO-Z bound `days` before now."""
    then = datetime.now(timezone.utc) - timedelta(days=days)
    return then.strftime("%Y-%m-%dT%H:%M:%S.") + f"{then.microsecond // 1000:03d}Z"


def sql_datetime_now() -> str:
    """The `datetime('now')` format, for a timestamp built in Python.

    Its sibling below explains why the two formats are named functions rather
    than one reused bound. This one exists for a write whose value is decided
    in Python — a column set to a timestamp on one branch and to NULL on
    another cannot be `datetime('now')` in the SQL and stay readable.
    """
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def sql_datetime_days_ago(days: int) -> str:
    """The `datetime('now')` format `tasks.created_at` stores.

    Kept beside its ISO-Z sibling on purpose: a caller that needs both (the
    admin Users section does) should be picking between two named functions
    rather than reusing one bound in the wrong place.
    """
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def insert_task_usage(
    conn: sqlite3.Connection,
    *,
    usage: Any,
    task_id: int | None = None,
    origin: str = "task",
    user_id: str = "",
    source_type: str = "",
    brain_kind: str = "",
    is_fallback: bool = False,
    model: str = "",
    effort: str = "",
    stop_reason: str = "",
    success: bool = False,
    assignment_id: int | None = None,
) -> int:
    """Write one usage row plus its per-model children. Returns the parent id.

    ``model`` is the model the caller knows the attempt actually ran, and it
    wins over ``usage.model`` when set. The two can differ: ``usage.model`` is
    the CLI's cost-weighted dominant model, which is not the same answer on a
    run whose out-of-band calls outweigh a cheap main turn, and it is empty
    outright for a native row, which reports one total with no per-model split.

    Two things here are load-bearing and neither is obvious.

    **`attempt_seq` is assigned in a single statement.** A `SELECT MAX(...)+1`
    followed by an `INSERT` is not safe even "inside the same transaction":
    `get_db` uses the default isolation level, so a bare SELECT opens no
    transaction and takes no write lock, and nothing in this codebase issues
    `BEGIN IMMEDIATE`. Two workers really can run one task — the
    duplicate-execution guard in the scheduler is post-hoc, running after
    `execute_task` returns. The `INSERT ... SELECT` below closes that window,
    and the whole insert is retried once on a write conflict: the losing worker
    re-reads `MAX(attempt_seq)` and takes the next one. The retry catches
    `sqlite3.Error` rather than `IntegrityError` alone because the observed
    concurrent failure is an `OperationalError` ("database is locked", or
    SQLITE_BUSY_SNAPSHOT against a pinned stale read snapshot, which the busy
    handler does not retry). A second failure is raised rather than swallowed —
    real spend disappearing deserves more than a debug line, and the caller
    logs it as a warning.

    **Parent and children land together, or not at all.** A failure at child 3
    of 5 would otherwise commit a parent whose totals do not equal the sum of
    its children, which is the exact invariant `--by model` depends on. The
    SAVEPOINT means the bare `except` in the best-effort caller swallows a
    complete failure, never a partial split.

    **On committing.** A `SAVEPOINT` statement is not DML, so pysqlite issues no
    implicit `BEGIN` for it and the savepoint itself opens the transaction. When
    this is the first write on a connection the savepoint is therefore the
    outermost one, and SQLite commits on its `RELEASE`. Called inside a
    caller's open transaction it nests properly and commits nothing. Both are
    fine for best-effort telemetry, but a caller that means to roll its own work
    back must not assume this row goes with it.
    """
    try:
        return _insert_task_usage_once(
            conn, usage=usage, task_id=task_id, origin=origin, user_id=user_id,
            source_type=source_type, brain_kind=brain_kind,
            is_fallback=is_fallback, model=model, effort=effort,
            stop_reason=stop_reason, success=success, assignment_id=assignment_id,
        )
    except sqlite3.Error:
        return _insert_task_usage_once(
            conn, usage=usage, task_id=task_id, origin=origin, user_id=user_id,
            source_type=source_type, brain_kind=brain_kind,
            is_fallback=is_fallback, model=model, effort=effort,
            stop_reason=stop_reason, success=success, assignment_id=assignment_id,
        )


def _insert_task_usage_once(
    conn: sqlite3.Connection,
    *,
    usage: Any,
    task_id: int | None,
    origin: str,
    user_id: str,
    source_type: str,
    brain_kind: str,
    is_fallback: bool,
    model: str,
    effort: str,
    stop_reason: str,
    success: bool,
    assignment_id: int | None,
) -> int:
    """One attempt at the write. See `insert_task_usage` for the reasoning."""
    savepoint = f"usage_{uuid.uuid4().hex[:12]}"
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        cursor = conn.execute(
            """
            INSERT INTO task_usage (
                task_id, attempt_seq, origin, user_id, source_type, brain_kind,
                is_fallback, model, effort, stop_reason, success,
                has_totals, totals_source, billed_input_tokens, output_tokens,
                cache_read_tokens, cache_write_tokens, cost_usd, cost_basis,
                turns, model_requests, subagent_requests, compacted_requests,
                initial_context_tokens, peak_context_tokens, context_window,
                duration_ms, duration_api_ms, service_tier, session_id,
                rate_limit_type, rate_limit_status, rate_limit_resets_at,
                assignment_id
            )
            SELECT
                ?, COALESCE(MAX(attempt_seq), 0) + 1, ?, ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?,
                ?
            FROM task_usage WHERE task_id IS NOT NULL AND task_id = ?
            """,
            (
                task_id, origin, user_id, source_type, brain_kind,
                1 if is_fallback else 0, model or usage.model, effort, stop_reason,
                1 if success else 0,
                1 if usage.has_totals else 0, usage.totals_source,
                usage.billed_input_tokens, usage.output_tokens,
                usage.cache_read_tokens, usage.cache_write_tokens,
                usage.cost_usd, usage.cost_basis,
                usage.turns, usage.model_requests, usage.subagent_requests,
                usage.compacted_requests,
                usage.initial_context_tokens, usage.peak_context_tokens,
                usage.context_window,
                usage.duration_ms, usage.duration_api_ms, usage.service_tier,
                usage.session_id,
                _rate_limit_field(usage, "rateLimitType"),
                _rate_limit_field(usage, "status"),
                _rate_limit_field(usage, "resetsAt", numeric=True),
                assignment_id,
                task_id,
            ),
        )
        row_id = int(cursor.lastrowid)

        for model in usage.models:
            conn.execute(
                """
                INSERT INTO task_usage_models (
                    task_usage_id, model, billed_input_tokens, output_tokens,
                    cache_read_tokens, cache_write_tokens, cost_usd, context_window
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row_id, model.model, model.billed_input_tokens,
                    model.output_tokens, model.cache_read_tokens,
                    model.cache_write_tokens, model.cost_usd, model.context_window,
                ),
            )
    except Exception:
        # The recovery is itself best-effort. SQLite cancels every savepoint
        # when a statement error forces an automatic rollback (disk full, I/O
        # error) — exactly the class this guard exists for — and `ROLLBACK TO`
        # then raises "no such savepoint", replacing the real cause. The caller
        # would log a disk-full incident as a savepoint-naming problem.
        try:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        except Exception:
            pass
        raise
    conn.execute(f"RELEASE {savepoint}")
    return row_id


def _rate_limit_field(usage: Any, key: str, *, numeric: bool = False):
    """Pull one field out of the captured rate-limit posture, or None."""
    info = getattr(usage, "rate_limit", None)
    if not isinstance(info, dict):
        return None
    value = info.get(key)
    if value is None:
        return None
    if numeric:
        # `bool` is an `int` subclass, so an unguarded isinstance would store a
        # `resetsAt: true` frame as the timestamp 1. Same rule as `usage._int`.
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)
    return str(value)


def _usage_filters(
    *,
    since: str | None,
    until: str | None,
    user_id: str | None,
    brain_kind: str | None,
    source_type: str | None,
    origin: str | None,
) -> tuple[str, list]:
    """Shared WHERE clause. Date bounds are half-open `[since, until)`."""
    clauses = []
    params: list = []
    if since:
        clauses.append("u.created_at >= ?")
        params.append(since)
    if until:
        clauses.append("u.created_at < ?")
        params.append(until)
    if user_id:
        clauses.append("u.user_id = ?")
        params.append(user_id)
    if brain_kind:
        clauses.append("u.brain_kind = ?")
        params.append(brain_kind)
    if source_type:
        clauses.append("u.source_type = ?")
        params.append(source_type)
    if origin:
        clauses.append("u.origin = ?")
        params.append(origin)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def query_usage(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    until: str | None = None,
    user_id: str | None = None,
    brain_kind: str | None = None,
    source_type: str | None = None,
    origin: str | None = None,
    model: str | None = None,
    limit: int | None = None,
) -> list[sqlite3.Row]:
    """Raw usage rows in a window. Bounds are ISO-Z and half-open.

    `model` filters through the child table, because a multi-model run's parent
    row names only its largest cost share.
    """
    where, params = _usage_filters(
        since=since, until=until, user_id=user_id, brain_kind=brain_kind,
        source_type=source_type, origin=origin,
    )
    if model:
        clause = (
            "u.id IN (SELECT task_usage_id FROM task_usage_models WHERE model = ?)"
        )
        where = f"{where} AND {clause}" if where else f" WHERE {clause}"
        params.append(model)
    sql = f"SELECT u.* FROM task_usage u{where} ORDER BY u.created_at DESC"
    if limit is not None and limit > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return list(conn.execute(sql, params).fetchall())


# Token aggregates filter `has_totals = 1`; context aggregates filter
# `initial_context_tokens IS NOT NULL` (which `COUNT` and `AVG` do for free).
# The two filters are independent because the two measures are: a run killed
# before its result frame has real context and meaningless zero tokens.
_USAGE_TOKEN_AGGREGATES = """
    COUNT(*) AS row_count,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN 1 ELSE 0 END), 0) AS measured_rows,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.billed_input_tokens ELSE 0 END), 0)
        AS billed_input_tokens,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.output_tokens ELSE 0 END), 0)
        AS output_tokens,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.cache_read_tokens ELSE 0 END), 0)
        AS cache_read_tokens,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.cache_write_tokens ELSE 0 END), 0)
        AS cache_write_tokens,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.turns ELSE 0 END), 0) AS turns,
    COALESCE(SUM(CASE WHEN u.has_totals = 1 THEN u.model_requests ELSE 0 END), 0)
        AS model_requests,
    COUNT(u.initial_context_tokens) AS context_rows,
    AVG(u.initial_context_tokens) AS avg_initial_context_tokens,
    AVG(u.peak_context_tokens) AS avg_peak_context_tokens,
    AVG(u.context_window) AS avg_context_window
"""


def _usage_row_to_dict(row: sqlite3.Row) -> dict:
    out = {k: row[k] for k in row.keys()}
    out["rows"] = out.pop("row_count")
    total_prompt = (
        out["billed_input_tokens"] + out["cache_read_tokens"] + out["cache_write_tokens"]
    )
    out["total_prompt_tokens"] = total_prompt
    out["total_tokens"] = total_prompt + out["output_tokens"]
    out["cache_hit_rate"] = (
        out["cache_read_tokens"] / total_prompt if total_prompt > 0 else 0.0
    )
    return out


def usage_summary(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    until: str | None = None,
    user_id: str | None = None,
    brain_kind: str | None = None,
    source_type: str | None = None,
    origin: str | None = None,
    model: str | None = None,
    group_by: str | None = None,
) -> Any:
    """Aggregate usage. Returns one dict, or a list of dicts when grouped.

    Cost is always a **map keyed by `cost_basis`**, never a scalar. A window's
    rows can span bases — an operator switching the CLI from a subscription to
    an API key mid-window is exactly the case — and summing a plan-equivalent
    into real spend is the misread this whole design refuses. Nothing here sums
    across bases, at any grouping.
    """
    where, params = _usage_filters(
        since=since, until=until, user_id=user_id, brain_kind=brain_kind,
        source_type=source_type, origin=origin,
    )
    model_clause = ""
    model_params: list = []
    if model:
        model_clause = (
            " AND u.id IN (SELECT task_usage_id FROM task_usage_models WHERE model = ?)"
        )
        model_params = [model]
        if not where:
            where = " WHERE 1=1"

    if group_by == "model":
        return _usage_summary_by_model(
            conn, where, params, model_clause, model_params
        )

    if group_by:
        expr = USAGE_GROUP_BY.get(group_by)
        if expr is None:
            raise ValueError(f"unknown grouping: {group_by}")
        rows = conn.execute(
            f"SELECT {expr} AS key, {_USAGE_TOKEN_AGGREGATES}"
            f" FROM task_usage u{where}{model_clause}"
            f" GROUP BY {expr}",
            params + model_params,
        ).fetchall()
        groups = [_usage_row_to_dict(r) for r in rows]
        for group in groups:
            group["cost_by_basis"] = _cost_by_basis(
                conn, where, params, model_clause, model_params,
                extra=f"{expr} IS ?", extra_params=[group["key"]],
            )
        if group_by == "day":
            groups.sort(key=lambda g: g["key"] or "")
        else:
            groups.sort(key=lambda g: -g["total_tokens"])
        return groups

    row = conn.execute(
        f"SELECT {_USAGE_TOKEN_AGGREGATES} FROM task_usage u{where}{model_clause}",
        params + model_params,
    ).fetchone()
    summary = _usage_row_to_dict(row)
    summary["cost_by_basis"] = _cost_by_basis(
        conn, where, params, model_clause, model_params
    )
    return summary


def _cost_by_basis(
    conn: sqlite3.Connection,
    where: str,
    where_params: list,
    model_clause: str = "",
    model_params: list | None = None,
    *,
    extra: str = "",
    extra_params: list | None = None,
) -> dict:
    """Cost totalled per `cost_basis`. Never collapsed into one figure.

    The three clause fragments are taken with their own parameter lists rather
    than pre-concatenated. Assembling the text in one order and the parameters
    in another binds the group key to the model predicate and vice versa, and
    because both are strings SQLite raises nothing — the query simply matches
    no rows and every group reports zero cost beside correct token counts.
    Keeping each fragment next to its own parameters is what makes the two
    orders impossible to get out of step.
    """
    clause = where
    all_params = list(where_params)
    if extra:
        clause = f"{clause} AND {extra}" if clause else f" WHERE {extra}"
        all_params += list(extra_params or [])
    # Appended last because `model_clause` is interpolated last.
    all_params += list(model_params or [])
    rows = conn.execute(
        f"SELECT u.cost_basis, COALESCE(SUM(u.cost_usd), 0.0) AS cost"
        f" FROM task_usage u{clause}{model_clause}"
        f" GROUP BY u.cost_basis",
        all_params,
    ).fetchall()
    return {r["cost_basis"]: float(r["cost"]) for r in rows}


UNATTRIBUTED_MODEL = "(unattributed)"


def _usage_summary_by_model(
    conn: sqlite3.Connection,
    where: str,
    params: list,
    model_clause: str,
    model_params: list | None = None,
) -> list[dict]:
    """Per-model grouping, over the child table plus the rows that have none.

    The parent row carries only the run's largest cost share, so grouping on it
    would attribute a whole multi-model run to one model. But reading the child
    table *alone* loses every measured row that produced no per-model split,
    and that is not a hypothetical: the native brain reports one total with no
    breakdown, so its whole spend would vanish from this grouping while still
    appearing in the ungrouped totals. Those rows are attributed to the parent's
    own `model`, or to `(unattributed)` when even that is empty, so the token
    columns partition the same population at every grouping.

    Context measures belong to the run rather than to a model and are NULL
    here — averaging a run's peak once per model it used would count one
    measurement several times. `has_totals` is filtered for the same reason
    every other aggregate filters it: a run killed before its result frame has
    meaningless zero tokens.
    """
    mparams = list(model_params or [])
    child_where = f"{where} AND u.has_totals = 1" if where else " WHERE u.has_totals = 1"
    rows = conn.execute(
        f"""
        SELECT key, COUNT(*) AS row_count, COUNT(*) AS measured_rows,
               COALESCE(SUM(billed_input_tokens), 0) AS billed_input_tokens,
               COALESCE(SUM(output_tokens), 0) AS output_tokens,
               COALESCE(SUM(cache_read_tokens), 0) AS cache_read_tokens,
               COALESCE(SUM(cache_write_tokens), 0) AS cache_write_tokens,
               0 AS turns, 0 AS model_requests, 0 AS context_rows,
               NULL AS avg_initial_context_tokens,
               NULL AS avg_peak_context_tokens,
               NULL AS avg_context_window
        FROM (
            SELECT m.model AS key, m.billed_input_tokens, m.output_tokens,
                   m.cache_read_tokens, m.cache_write_tokens
            FROM task_usage_models m
            JOIN task_usage u ON u.id = m.task_usage_id
            {child_where}{model_clause}

            UNION ALL

            SELECT CASE WHEN u.model = '' THEN ? ELSE u.model END AS key,
                   u.billed_input_tokens, u.output_tokens,
                   u.cache_read_tokens, u.cache_write_tokens
            FROM task_usage u
            {child_where}{model_clause}
              AND NOT EXISTS (
                  SELECT 1 FROM task_usage_models m WHERE m.task_usage_id = u.id
              )
        )
        GROUP BY key
        """,
        params + mparams + [UNATTRIBUTED_MODEL] + params + mparams,
    ).fetchall()
    groups = [_usage_row_to_dict(r) for r in rows]
    for group in groups:
        basis_rows = conn.execute(
            f"""
            SELECT cost_basis, COALESCE(SUM(cost_usd), 0.0) AS cost FROM (
                SELECT u.cost_basis, m.cost_usd
                FROM task_usage_models m
                JOIN task_usage u ON u.id = m.task_usage_id
                {child_where}{model_clause} AND m.model = ?

                UNION ALL

                SELECT u.cost_basis, u.cost_usd
                FROM task_usage u
                {child_where}{model_clause}
                  AND (CASE WHEN u.model = '' THEN ? ELSE u.model END) = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM task_usage_models m
                      WHERE m.task_usage_id = u.id
                  )
            )
            GROUP BY cost_basis
            """,
            params + mparams + [group["key"]]
            + params + mparams + [UNATTRIBUTED_MODEL, group["key"]],
        ).fetchall()
        group["cost_by_basis"] = {
            r["cost_basis"]: float(r["cost"]) for r in basis_rows
        }
    groups.sort(key=lambda g: -g["total_tokens"])
    return groups


# Only a prompt task runs a brain. A `command` task is a shell command and a
# `skill` task (every `_module.*` job, the feed poller among them) a skill CLI;
# neither can have a usage row, and counting them buried the gap (ISSUE-680).
# A task that has not reached a brain yet has spent nothing either: a first
# attempt still queued or in flight (its row is written when the attempt ends),
# or one cancelled or failed before it started (ISSUE-682). `attempt_count > 0`
# keeps a requeued task whose earlier attempt did run, since a retry clears
# `started_at`, and `confirmed_at` keeps an approved one, whose parked run did.
# Not covered: `release_task_for_restart` clears `started_at` without bumping
# `attempt_count`, so a restart-killed attempt that never re-runs is dropped.
NO_MODEL_TASK_SQL = "(t.command IS NOT NULL OR t.skill IS NOT NULL)"
"""A task that runs no model: a command job or a skill task. Alias `tasks` as `t`."""

_UNMEASURED_TASK_WHERE = f"""
    NOT {NO_MODEL_TASK_SQL}
    AND NOT (t.attempt_count = 0 AND t.confirmed_at IS NULL AND (
        t.status IN ('pending', 'locked', 'running')
        OR (t.status IN ('cancelled', 'failed') AND t.started_at IS NULL)
    ))
    AND NOT EXISTS (SELECT 1 FROM task_usage u WHERE u.task_id = t.id)
"""


def unmeasured_task_count(
    conn: sqlite3.Connection,
    *,
    since: str,
    until: str | None = None,
    user_id: str | None = None,
    source_type: str | None = None,
    brain_kind: str | None = None,
    brain_config=None,
) -> int:
    """Prompt tasks in the window with no `task_usage` row at all.

    An honesty counter: a prompt task that wrote no row is counted rather than
    given a synthetic zero, which would drag every average down while making
    the dashboard look complete. Command and skill tasks call no model
    and are not counted.

    It reads `tasks`, so it sees only `task_retention_days` back whatever
    `since` says; `usage.window.unmeasured_window` clamps a caller's bound.

    **`since` and `until` are in `tasks.created_at`'s format**
    (`2026-08-20 09:00:00`), not the ISO-Z format every other function in this
    section takes. Passing an ISO-Z bound here compares `'…T…'` against
    `'… …'` and silently excludes every task on the boundary day — no error,
    just a smaller number. Build them with `sql_datetime_days_ago`.

    `brain_kind` matches the kind `brain.resolve_brain_kind` gives the task's
    `source_type` and pin under `brain_config` (ISSUE-681). An unmeasured task
    has no usage row to say which brain ran, so this is today's config's
    answer and can differ from what ran if the config changed since.
    """
    if brain_kind and brain_config is None:
        raise ValueError("brain_kind needs the brain_config it resolves against")
    clauses = ["t.created_at >= ?"]
    params: list = [since]
    if until:
        clauses.append("t.created_at < ?")
        params.append(until)
    if user_id:
        clauses.append("t.user_id = ?")
        params.append(user_id)
    if source_type:
        clauses.append("t.source_type = ?")
        params.append(source_type)
    rows = conn.execute(
        f"""
        SELECT t.source_type, t.brain, COUNT(*) FROM tasks t
        WHERE {" AND ".join(clauses)} AND {_UNMEASURED_TASK_WHERE}
        GROUP BY t.source_type, t.brain
        """,
        params,
    ).fetchall()
    if not brain_kind:
        return sum(int(r[2]) for r in rows)

    from istota.brain import resolve_brain_kind

    return sum(
        int(r[2]) for r in rows
        if resolve_brain_kind(r[0], brain_config, override=r[1]).kind
        == brain_kind
    )


def unmeasured_task_counts_by_user(
    conn: sqlite3.Connection, *, since: str,
) -> dict[str, int]:
    """`unmeasured_task_count` per user, same rule and same bound format."""
    rows = conn.execute(
        f"""
        SELECT t.user_id, COUNT(*) AS n FROM tasks t
        WHERE t.created_at >= ? AND {_UNMEASURED_TASK_WHERE}
        GROUP BY t.user_id
        """,
        (since,),
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def prune_old_usage(conn: sqlite3.Connection, retention_days: int) -> int:
    """Delete usage rows older than `retention_days`. Returns rows deleted.

    `0` disables pruning. Children are deleted explicitly and first: the FK is
    decorative because `PRAGMA foreign_keys` is never enabled on these
    connections, so ON DELETE CASCADE would leave orphans behind.

    Bounds are built in Python as ISO-Z rather than with `datetime('now', '-N
    days')`. That idiom is what `cleanup_old_tasks` uses against
    `tasks.created_at`, and copying it here would compare a space-separated
    bound against ISO-Z values and invert same-day comparisons.
    """
    if retention_days <= 0:
        return 0
    cutoff = iso_utc_days_ago(retention_days)
    conn.execute(
        """
        DELETE FROM task_usage_models
        WHERE task_usage_id IN (SELECT id FROM task_usage WHERE created_at < ?)
        """,
        (cutoff,),
    )
    cursor = conn.execute("DELETE FROM task_usage WHERE created_at < ?", (cutoff,))
    # Sweep any child whose parent is already gone. The delete above is scoped
    # through `task_usage`, so an orphan from an earlier partial delete would be
    # invisible to it forever — the row would never age out because nothing
    # reads its date.
    conn.execute(
        """
        DELETE FROM task_usage_models
        WHERE NOT EXISTS (
            SELECT 1 FROM task_usage p WHERE p.id = task_usage_models.task_usage_id
        )
        """
    )
    return cursor.rowcount


# ---------------------------------------------------------------------------
# WhatsApp bindings and the billing circuit
# ---------------------------------------------------------------------------


WHATSAPP_LEGACY_PROVIDER = "whatsapp_cloud"
"""What a binding with no `provider` recorded belongs to.

Every row written before the column existed was written by the one adapter
there was, so the migration adds the column and backfills nothing and this is
the value a NULL means. The same rule the config loader applies to a flat
`[whatsapp]` block with no `provider` key, restated here because the two are
read at different times by different processes and neither can import the
other's answer — `config` must not import `db`, and `db` must not import
`transport`. `tests/test_whatsapp_identity.py` holds this equal to
`config.WHATSAPP_PROVIDER_NAMES`' Cloud entry, which is what stops the two
spellings drifting.

It is deliberately *not* a `Literal`: this module is below the transport and
does not police which adapter names exist, only what an unrecorded one means.
"""

WHATSAPP_BAILEYS_PROVIDER = "baileys"
"""The other one, for the latch that stamps it. Same drift guard."""


@dataclass(frozen=True)
class WhatsAppBinding:
    """One Istota user's WhatsApp identity.

    **There are two durable identities, one per adapter, and `provider` says
    which one this row's is.** `bsuid` is Cloud's — PyWa 4.x documents that
    `wa_id` may be absent for a user with a username, and a recycled phone
    number must never take over an existing principal. `jid` is Baileys',
    `<number>@s.whatsapp.net`. `bootstrap_phone_number` is the operator's way
    in and an outbound fallback under Cloud, never the authentication field
    once either identity is latched.

    `provider` is never empty when read through `_whatsapp_binding_from_row`:
    a NULL column reads as `whatsapp_cloud`, because every row written before
    the column existed was written by the one adapter there was. Nothing else
    applies that default — see `WHATSAPP_LEGACY_PROVIDER`.

    **Read it as "which adapter latched an identity here", and on a row with
    no identity at all it asserts nothing.** Only a latch writes a name;
    `set_whatsapp_binding` carries the stored value and the discard returns it
    to NULL, so a row after `reset_whatsapp_identity` — or one an operator has
    only ever given a bootstrap number — reports `whatsapp_cloud` while
    belonging to neither adapter. That is the legacy default doing its job on
    a row it has nothing to say about, and it is visible in `istota user
    show`. It is inert: the only consumer is the latch's provider comparison,
    which is a no-op on a row carrying nothing to discard.
    """
    user_id: str
    bootstrap_phone_number: str = ""
    bsuid: str = ""
    send_id: str = ""
    username: str = ""
    opted_out_at: str | None = None
    last_user_message_at: str | None = None
    enrolled_at: str | None = None
    last_seen_at: str | None = None
    updated_at: str = ""
    # Appended rather than placed beside `bsuid`, so no positional
    # construction anywhere moves. Both carry the *reader's* default rather
    # than the column's, which is why `provider` defaults to the legacy name
    # rather than to `""`: the per-adapter resolution compares this field
    # against an adapter name, and a `""` from a hand-built binding would
    # compare unequal to both and read as some third adapter's row.
    jid: str = ""
    provider: str = WHATSAPP_LEGACY_PROVIDER
    # The account and the main phone's identity key fingerprint trusted behind
    # `jid` (#1384), which is only a number. Learned once; a different one
    # opens a hold, and only a release moves them.
    lid: str = ""
    identity_key: str = ""
    # The hold, while there is one: what `transport/whatsapp/holds.py` reads
    # and writes. `hold_id` names the contested identity a code is bound to.
    held_at: str | None = None
    hold_reason: str = ""
    hold_id: str = ""
    hold_lid: str = ""
    hold_key: str = ""
    hold_bsuid: str = ""
    hold_replied_at: str | None = None
    number_confirmed_at: str | None = None


@dataclass(frozen=True)
class WhatsAppBillingBlock:
    """The open billable circuit, or nothing when it has never tripped."""
    billing_blocked_at: str
    billing_message_id: str | None
    updated_at: str


# The four columns whose partial unique index decides which Istota user an
# authenticated inbound event may act as. The message names the column in
# operator words, because a raw "UNIQUE constraint failed" tells the operator
# nothing about which of the four collided.
_WHATSAPP_IDENTITY_CONFLICTS = (
    ("bootstrap_phone_number", "WhatsApp phone number is already assigned to another user"),
    ("bsuid", "WhatsApp BSUID is already assigned to another user"),
    ("jid", "WhatsApp JID is already assigned to another user"),
    ("send_id", "WhatsApp send id is already assigned to another user"),
)


def _raise_whatsapp_conflict(exc: sqlite3.IntegrityError) -> None:
    text = str(exc)
    for column, message in _WHATSAPP_IDENTITY_CONFLICTS:
        if column in text:
            raise ValueError(message) from None
    raise exc


def _whatsapp_binding_from_row(row: Any) -> WhatsAppBinding:
    """The row as every caller sees it, with the legacy default applied once.

    `provider` is the only field whose stored NULL means something other than
    "empty": it means the row predates the adapter split, which is
    `WHATSAPP_LEGACY_PROVIDER`. Applied here rather than at each reader so a
    caller cannot forget the rule — after this, `binding.provider` always
    names an adapter and a comparison against one is safe.
    """
    return WhatsAppBinding(
        user_id=row["user_id"],
        bootstrap_phone_number=row["bootstrap_phone_number"] or "",
        bsuid=row["bsuid"] or "",
        jid=row["jid"] or "",
        lid=row["lid"] or "",
        identity_key=row["identity_key"] or "",
        held_at=row["held_at"],
        hold_reason=row["hold_reason"] or "",
        hold_id=row["hold_id"] or "",
        hold_lid=row["hold_lid"] or "",
        hold_key=row["hold_key"] or "",
        hold_bsuid=row["hold_bsuid"] or "",
        hold_replied_at=row["hold_replied_at"],
        number_confirmed_at=row["number_confirmed_at"],
        provider=row["provider"] or WHATSAPP_LEGACY_PROVIDER,
        send_id=row["send_id"] or "",
        username=row["username"] or "",
        opted_out_at=row["opted_out_at"],
        last_user_message_at=row["last_user_message_at"],
        enrolled_at=row["enrolled_at"],
        last_seen_at=row["last_seen_at"],
        updated_at=row["updated_at"] or "",
    )


def get_whatsapp_binding(
    conn: sqlite3.Connection, user_id: str
) -> WhatsAppBinding | None:
    row = conn.execute(
        "SELECT * FROM whatsapp_user_bindings WHERE user_id = ?", (user_id,),
    ).fetchone()
    return None if row is None else _whatsapp_binding_from_row(row)


def list_whatsapp_bindings(conn: sqlite3.Connection) -> list[WhatsAppBinding]:
    return [
        _whatsapp_binding_from_row(row)
        for row in conn.execute(
            "SELECT * FROM whatsapp_user_bindings ORDER BY user_id"
        )
    ]


def prospective_whatsapp_identity(
    existing: WhatsAppBinding | None,
    *,
    bootstrap_phone_number: str | None = None,
    bsuid: str | None = None,
) -> tuple[str, str]:
    """Validate an enrollment and return its number and BSUID without writing."""
    from .user_profiles import normalize_whatsapp_phone_number

    old_number = existing.bootstrap_phone_number if existing else ""
    old_bsuid = existing.bsuid if existing else ""

    number = old_number
    if bootstrap_phone_number is not None:
        number = normalize_whatsapp_phone_number(
            bootstrap_phone_number, allow_empty=True,
        )

    new_bsuid = old_bsuid
    if bsuid is not None:
        new_bsuid = str(bsuid or "").strip()
    if bootstrap_phone_number is not None and number != old_number and bsuid is None:
        new_bsuid = ""

    if bootstrap_phone_number is not None and not number and not new_bsuid:
        # The end state would be a row naming a user and no way to reach or
        # recognise them, which is `clear_whatsapp_binding` said less clearly
        # — and `reset_whatsapp_identity` already refuses to produce it.
        raise ValueError(
            "unsetting the WhatsApp bootstrap number leaves no identity; "
            "use --clear-whatsapp to remove the binding instead"
        )

    return number, new_bsuid


def set_whatsapp_binding(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    bootstrap_phone_number: str | None = None,
    bsuid: str | None = None,
    send_id: str | None = None,
    username: str | None = None,
) -> WhatsAppBinding:
    """Create or update one user's binding, writing only what was supplied.

    **Any change to the identity discards everything learned about the
    previous holder.** The identity is the bootstrap number and the BSUID
    together; a change to either means the operator has pointed this Istota
    user at a different person or a recycled line, and every other column on
    the row is a fact about whoever held it before — the send id (one of the
    four that decides which user an authenticated event may act as), the
    username, `last_seen_at`, the opt-out, and above all
    `last_user_message_at`, which is the sole input to the 24-hour service
    window and therefore the thing that authorises a free-form send. Carrying
    any of them across is the takeover this table exists to prevent, and
    carrying the window across would let istota message a stranger who never
    wrote in. `reset_whatsapp_identity` clears exactly the same set.

    **The JID goes with them, and the `provider` stamp with it.** This
    function has no `jid` parameter — no operator types one, it is latched by
    an authenticated message — so a discard here can only ever clear it, which
    is the safe direction: a stale Baileys identity left on a row whose
    operator-facing identity has just been repointed would keep resolving the
    previous holder's messages to this user. Only the discard clears it, so an
    operator re-asserting the same number on every Ansible converge does not
    unlatch a working Baileys binding — the change-detect tuple in
    `cli._whatsapp_binding_state` is what holds that honest.

    Both are carried in the SQL from the stored row rather than round-tripped
    through Python, so this function never *writes* a provider name: only a
    latch knows which adapter established an identity, and stamping one here
    would rewrite every pre-split NULL on the first converge. The comment on
    the statement has the rest.

    Changing the number therefore also clears the BSUID unless the same call
    supplies one — that is the operator saying which identity the new number
    belongs to — and clearing the opt-out is deliberate rather than an
    oversight: it belonged to the previous holder, nothing can be sent to the
    new one until they open a window of their own, and leaving it would strand
    them opted out with no verb to undo it.

    A field the caller supplies explicitly always wins over the discard, so
    the inbound path can latch a fresh BSUID, send id and username in one
    call.
    """
    existing = get_whatsapp_binding(conn, user_id)
    old_number = existing.bootstrap_phone_number if existing else ""
    old_bsuid = existing.bsuid if existing else ""
    number, new_bsuid = prospective_whatsapp_identity(
        existing, bootstrap_phone_number=bootstrap_phone_number, bsuid=bsuid,
    )

    new_send_id = existing.send_id if existing else ""
    if send_id is not None:
        new_send_id = str(send_id or "").strip()
    new_username = existing.username if existing else ""
    if username is not None:
        new_username = str(username or "").strip()

    identity_changed = existing is not None and (
        number != old_number or new_bsuid != old_bsuid
    )
    if identity_changed:
        if send_id is None:
            new_send_id = ""
        if username is None:
            new_username = ""

    # `enrolled_at` is stamped whenever the BSUID becomes a *different*
    # non-empty value, so a re-enrollment reads as the new enrollment it is
    # rather than as the original.
    #
    # **It is cleared when the row carries no identity at all, not when it
    # carries no BSUID**, and the difference only appeared with a second
    # adapter: a Baileys row has an empty BSUID and a latched JID, so the
    # narrower test read it as unenrolled and blanked the stamp on every
    # write. The Ansible role re-runs `user ensure` with the same number on
    # every converge, so that was a column cleared daily on the estate — and
    # `cli._whatsapp_binding_state` compares it, so each converge also
    # reported `updated` and fired the scheduler and web restart handlers for
    # a change nobody made.
    # What the row's JID will be after this write, which the SQL below
    # carries forward rather than reading back: `''` when the identity
    # changed (the discard) or when there is no row yet.
    retained_jid = "" if (existing is None or identity_changed) else existing.jid

    enrolled_at = existing.enrolled_at if existing else None
    if not new_bsuid and not retained_jid:
        enrolled_at = None
    elif new_bsuid and (new_bsuid != old_bsuid or not enrolled_at):
        enrolled_at = sql_datetime_now()

    keep_state = existing is not None and not identity_changed
    last_user_message_at = existing.last_user_message_at if keep_state else None
    last_seen_at = existing.last_seen_at if keep_state else None
    opted_out_at = existing.opted_out_at if keep_state else None

    try:
        conn.execute(
            """
            INSERT INTO whatsapp_user_bindings (
                user_id, bootstrap_phone_number, bsuid, jid, provider,
                send_id, username,
                opted_out_at, last_user_message_at, enrolled_at, last_seen_at,
                updated_at
            ) VALUES (?1, ?2, ?3, '', NULL, ?4, ?5, ?6, ?7, ?8, ?9, ?10)
            ON CONFLICT(user_id) DO UPDATE SET
                bootstrap_phone_number = excluded.bootstrap_phone_number,
                bsuid = excluded.bsuid,
                -- Carried from the stored row rather than from a value read
                -- into Python, and cleared only by the identity discard.
                -- Two reasons, and the second is the one that is easy to
                -- miss. `provider` records which adapter *latched*, so only
                -- a latch may write a name into it: a value round-tripped
                -- through `_whatsapp_binding_from_row`'s legacy default
                -- would have this function stamp `whatsapp_cloud` onto every
                -- row it touches, and since the Ansible role re-runs `user
                -- ensure` on every converge, the first one would rewrite
                -- every pre-split NULL on the estate — retiring the "NULL
                -- means this row predates the split" rule the migration
                -- rests on, on day one, and claiming Cloud provenance for
                -- every operator-made row on a Baileys deployment. And it
                -- keeps a re-assert from churning NULL to '' on `jid`.
                jid = CASE WHEN ?11 THEN '' ELSE whatsapp_user_bindings.jid END,
                lid = CASE WHEN ?11 THEN NULL ELSE whatsapp_user_bindings.lid END,
                provider = CASE
                    WHEN ?11 THEN NULL ELSE whatsapp_user_bindings.provider
                END,
                send_id = excluded.send_id,
                username = excluded.username,
                opted_out_at = excluded.opted_out_at,
                last_user_message_at = excluded.last_user_message_at,
                enrolled_at = excluded.enrolled_at,
                last_seen_at = excluded.last_seen_at,
                updated_at = excluded.updated_at
            """,
            (
                user_id, number, new_bsuid,
                new_send_id, new_username,
                opted_out_at, last_user_message_at, enrolled_at, last_seen_at,
                sql_datetime_now(), 1 if identity_changed else 0,
            ),
        )
    except sqlite3.IntegrityError as exc:
        _raise_whatsapp_conflict(exc)

    if identity_changed:
        _discard_whatsapp_hold(conn, user_id)
    binding = get_whatsapp_binding(conn, user_id)
    assert binding is not None  # the row was just written
    return binding


def validate_whatsapp_identity_reset(
    existing: WhatsAppBinding | None, user_id: str,
) -> None:
    """Refuse a reset that would leave no operator-supplied identity."""
    if existing is None:
        raise ValueError(f"no WhatsApp binding for {user_id!r}")
    if not existing.bootstrap_phone_number:
        raise ValueError(
            "a WhatsApp identity reset needs a bootstrap phone number to keep; "
            "use --clear-whatsapp to remove the binding instead"
        )


def reset_whatsapp_identity(
    conn: sqlite3.Connection, user_id: str
) -> WhatsAppBinding:
    """Clear the learned identity, keeping the operator's bootstrap number.

    Refuses a binding with no bootstrap number left, because the result would
    be a row naming a user and no way to reach or recognise them — which is
    `clear_whatsapp_binding`, said less clearly.

    **Both adapters' identities go, not the active adapter's alone.** The
    operator reaches this through `istota user ensure
    --reset-whatsapp-identity`, which takes no adapter argument and is a
    statement that the learned identity on this row is wrong — and a
    half-reset leaves the other adapter's identity to resolve the previous
    holder silently the moment the deployment switches back. Refusing to
    guess which half they meant would cost them the one verb every identity
    alert tells them to run.
    """
    existing = get_whatsapp_binding(conn, user_id)
    validate_whatsapp_identity_reset(existing, user_id)
    # The same set `set_whatsapp_binding` discards on an identity change, and
    # for the same reason. `last_user_message_at` in particular: it is the only
    # input to the 24-hour service window, so leaving it would let the next
    # holder of this binding be messaged without having written in.
    conn.execute(
        """
        UPDATE whatsapp_user_bindings
           SET bsuid = '', jid = '', lid = NULL, provider = NULL,
               send_id = '', username = '',
               enrolled_at = NULL, last_user_message_at = NULL,
               last_seen_at = NULL, opted_out_at = NULL,
               updated_at = ?
         WHERE user_id = ?
        """,
        (sql_datetime_now(), user_id),
    )
    _discard_whatsapp_hold(conn, user_id)
    binding = get_whatsapp_binding(conn, user_id)
    assert binding is not None
    return binding


def _discard_whatsapp_hold(conn: sqlite3.Connection, user_id: str) -> None:
    """The other half of an identity discard: the trusted key and any hold.

    An operator repointing or resetting the row has answered the question a
    hold asks, and the next message is trusted afresh.
    """
    conn.execute(
        "UPDATE whatsapp_user_bindings SET identity_key = NULL, "
        "number_confirmed_at = NULL, held_at = NULL, hold_reason = NULL, "
        "hold_id = NULL, hold_lid = NULL, hold_key = NULL, hold_bsuid = NULL, "
        "hold_replied_at = NULL WHERE user_id = ?",
        (user_id,),
    )


def clear_whatsapp_binding(conn: sqlite3.Connection, user_id: str) -> bool:
    """Remove the whole binding. True when a row went."""
    cur = conn.execute(
        "DELETE FROM whatsapp_user_bindings WHERE user_id = ?", (user_id,),
    )
    return cur.rowcount > 0


def get_whatsapp_binding_by_bsuid(
    conn: sqlite3.Connection, bsuid: str
) -> WhatsAppBinding | None:
    """The binding this durable identity belongs to.

    The only lookup an authenticated inbound event may resolve a principal
    with. `''` matches nothing rather than matching every unbound row — the
    partial index leaves the column empty for each user with no WhatsApp
    identity yet, so a truthiness slip here would resolve an unknown sender to
    whichever of them sorted first.
    """
    if not bsuid:
        return None
    row = conn.execute(
        "SELECT * FROM whatsapp_user_bindings WHERE bsuid = ?", (bsuid,),
    ).fetchone()
    return None if row is None else _whatsapp_binding_from_row(row)


def get_whatsapp_binding_by_jid(
    conn: sqlite3.Connection, jid: str
) -> WhatsAppBinding | None:
    """The binding this Baileys identity belongs to.

    `get_whatsapp_binding_by_bsuid`'s twin, one adapter over, and it carries
    the same rule for the same reason: `''` matches nothing rather than
    matching every unbound row. The column is NULL on a row from before the
    adapter split and `''` on one this adapter has never latched, and a
    truthiness slip here would resolve an unknown sender to whichever of them
    sorted first. The caller is expected to have normalized the JID through
    `identity.normalize_jid` first — comparing a device-suffixed form against
    the bare stored one is how a legitimate user trips the mismatch
    refusal. The JID is the number, so a match says who holds the number and
    not that it is still the same person (`whatsapp.holds.note_account`).
    """
    if not jid:
        return None
    row = conn.execute(
        "SELECT * FROM whatsapp_user_bindings WHERE jid = ?", (jid,),
    ).fetchone()
    return None if row is None else _whatsapp_binding_from_row(row)


def get_whatsapp_binding_by_phone(
    conn: sqlite3.Connection, phone_number: str
) -> WhatsAppBinding | None:
    """The binding an operator assigned this bootstrap number to.

    Enrollment only. A number is never sufficient identity on its own — see
    `latch_whatsapp_bsuid` and the caller's recycled-number branch — and `''`
    matches nothing, for the reason above.
    """
    if not phone_number:
        return None
    row = conn.execute(
        "SELECT * FROM whatsapp_user_bindings WHERE bootstrap_phone_number = ?",
        (phone_number,),
    ).fetchone()
    return None if row is None else _whatsapp_binding_from_row(row)


def latch_whatsapp_bsuid(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    bsuid: str,
    send_id: str,
    username: str = "",
) -> bool:
    """Bind a durable identity to a row that has none yet. True when this did.

    Deliberately **not** `set_whatsapp_binding(bsuid=...)`, on two counts.
    The write is conditional on `bsuid = ''` in the SQL rather than on a value
    read a moment earlier, so two workers latching the same row concurrently
    produce one winner and one `False` — the loser fails closed rather than
    overwriting an identity that was latched between its read and its write.
    And a `False` is the *only* safe answer for a row that already carries a
    BSUID: reaching that state means the number was recycled or the identity
    changed under us, which is a decision for the caller and an operator, never
    a rebind.

    A `sqlite3.IntegrityError` still escapes, and must: it means another user
    already holds this BSUID or send id, and the partial unique indexes are
    what the whole enrollment story rests on.

    **It also stamps the provider and discards Meta's service window when the
    row belonged to the other adapter.** The invariant this used to rest on —
    a row with no BSUID has never carried an authenticated message, so its
    window is NULL already — stopped holding when a second adapter could
    latch a row of its own: a Baileys row has `bsuid = ''` and a
    `last_user_message_at` Meta never issued a conversation for. So the
    window survives only when the row already belonged to this adapter, which
    is a **no-op on every existing row** (a NULL `provider` reads as this
    adapter) and therefore changes nothing about the Cloud path in any
    shipped deployment.

    **`opted_out_at` is deliberately *not* in that discard**, and the first
    version of this had it there. The spec's Design C and its adapter-switch
    edge case both say opt-outs survive a provider switch — the SMS property
    restated — and they are right against the argument that the column names
    a previous holder: on a migration the holder has not changed, only the
    adapter has. It is also the only field in the set where discarding is the
    *unsafe* direction. Clearing it silently revokes a STOP and starts
    messaging somebody who asked not to be, where keeping it merely withholds
    until they send START. Where the holder genuinely did change — an
    operator repointing the number, or a recycled line — the discard lives in
    `set_whatsapp_binding` and the refusal in the resolver's bootstrap arm,
    which are the paths that know.

    `last_seen_at` is not in the discard either: it is a fact about the row
    rather than about a holder, and this call is writing it. `enrolled_at`
    means "when this adapter's identity was latched" and is restamped, so on
    a row carrying both identities it names the latest latch rather than the
    principal's first enrollment.
    """
    if not bsuid:
        return False
    cur = conn.execute(
        """
        UPDATE whatsapp_user_bindings
           SET bsuid = ?1, send_id = ?2, username = ?3,
               provider = ?7,
               last_user_message_at = CASE
                   WHEN COALESCE(NULLIF(provider, ''), ?7) = ?7
                   THEN last_user_message_at ELSE NULL
               END,
               enrolled_at = ?4, last_seen_at = ?5, updated_at = ?6
         WHERE user_id = ?8 AND bsuid = ''
        """,
        (
            bsuid, send_id, username,
            sql_datetime_now(), sql_datetime_now(), sql_datetime_now(),
            WHATSAPP_LEGACY_PROVIDER, user_id,
        ),
    )
    return cur.rowcount > 0


def latch_whatsapp_jid(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    jid: str,
    username: str = "",
    lid: str = "",
) -> bool:
    """`latch_whatsapp_bsuid` one adapter over. True when this call latched.

    Every rule that one carries applies here for the same reasons, and the
    docstring there is the long form: the write is conditional in the SQL
    rather than on a value read a moment earlier, so two workers latching one
    row produce a winner and a `False`; a `False` for a row that already
    carries a JID is the *only* safe answer, because reaching that state means
    another number was latched here first — a decision for
    the caller and an operator, never a rebind; and an `IntegrityError` still
    escapes, because it means another user already holds this JID and the
    partial unique index is what the enrollment rests on.

    The discard rule is that one's too, including the reason `opted_out_at`
    is outside it: the spec says an opt-out survives an adapter switch, and
    discarding is the unsafe direction on that column alone.

    Three things differ, and all three follow from what a JID is. There is no
    send id to latch: a Baileys destination *is* the JID, where Meta hands out
    an opaque one of its own. `send_id` is therefore in the discard here and
    not there — a row switched from Cloud still holds Meta's learned
    destination, `outbound._destination` *prefers* it over the bootstrap
    number, and handing a Meta identifier to a socket that cannot address one
    is a send to nobody. Clearing costs a switch back nothing, since the Cloud
    resolver writes it again from the first message it authenticates. And the
    condition is `jid IS NULL OR jid = ''` rather than `bsuid = ''` alone,
    because the column is nullable — a row that predates the adapter split has
    NULL there, and `jid = ''` is NULL rather than true for it, so testing
    only the empty string would refuse to latch every row on an upgraded
    deployment and no Baileys user would ever enroll.
    """
    if not jid:
        return False
    cur = conn.execute(
        """
        UPDATE whatsapp_user_bindings
           SET jid = ?1, lid = NULLIF(?9, ''), username = ?2,
               provider = ?6,
               last_user_message_at = CASE
                   WHEN COALESCE(NULLIF(provider, ''), ?7) = ?6
                   THEN last_user_message_at ELSE NULL
               END,
               send_id = CASE
                   WHEN COALESCE(NULLIF(provider, ''), ?7) = ?6
                   THEN send_id ELSE ''
               END,
               number_confirmed_at = ?3,
               enrolled_at = ?3, last_seen_at = ?4, updated_at = ?5
         WHERE user_id = ?8 AND (jid IS NULL OR jid = '')
        """,
        (
            jid, username,
            sql_datetime_now(), sql_datetime_now(), sql_datetime_now(),
            WHATSAPP_BAILEYS_PROVIDER, WHATSAPP_LEGACY_PROVIDER, user_id, lid,
        ),
    )
    return cur.rowcount > 0


def get_whatsapp_binding_by_lid(
    conn: sqlite3.Connection, lid: str,
) -> WhatsAppBinding | None:
    """The binding whose number this account was last seen behind.

    For a notice about the account only, never to say who a message is from:
    a LID is not an identity here.
    """
    if not lid:
        return None
    row = conn.execute(
        "SELECT * FROM whatsapp_user_bindings WHERE lid = ? ORDER BY user_id LIMIT 1", (lid,),
    ).fetchone()
    return _whatsapp_binding_from_row(row) if row is not None else None


def learn_whatsapp_lid(
    conn: sqlite3.Connection, user_id: str, *, jid: str, lid: str,
) -> bool:
    """Record the account behind a latched JID, once. True when this did.

    Conditional in the SQL like the latches: a row that already names an
    account is never moved to another one here (#1384).
    """
    if not jid or not lid:
        return False
    cur = conn.execute(
        "UPDATE whatsapp_user_bindings SET lid = ?, updated_at = ? "
        "WHERE user_id = ? AND jid = ? AND (lid IS NULL OR lid = '')",
        (lid, sql_datetime_now(), user_id, jid),
    )
    return cur.rowcount > 0


def learn_whatsapp_key(
    conn: sqlite3.Connection, user_id: str, *, jid: str, key: str,
) -> bool:
    """`learn_whatsapp_lid` for the main phone's identity key fingerprint."""
    if not jid or not key:
        return False
    cur = conn.execute(
        "UPDATE whatsapp_user_bindings SET identity_key = ?, updated_at = ? "
        "WHERE user_id = ? AND jid = ? AND held_at IS NULL "
        "AND (identity_key IS NULL OR identity_key = '')",
        (key, sql_datetime_now(), user_id, jid),
    )
    return cur.rowcount > 0


def set_whatsapp_hold(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    hold_id: str,
    reason: str,
    lid: str = "",
    key: str = "",
    bsuid: str = "",
) -> None:
    """Hold a number, or point an existing hold at another contested identity.

    `held_at` stays the first moment the number was in doubt. The reply stamp
    goes, since the identity it was sent to is not this one.
    """
    now = sql_datetime_now()
    conn.execute(
        "UPDATE whatsapp_user_bindings SET held_at = COALESCE(held_at, ?), "
        "hold_reason = ?, hold_id = ?, hold_lid = NULLIF(?, ''), "
        "hold_key = NULLIF(?, ''), hold_bsuid = NULLIF(?, ''), "
        "hold_replied_at = NULL, updated_at = ? WHERE user_id = ?",
        (now, reason, hold_id, lid, key, bsuid, now, user_id),
    )


def fill_whatsapp_hold(
    conn: sqlite3.Connection, user_id: str, *, lid: str = "", key: str = "",
) -> None:
    """Record what a held number's messages add about the contested identity."""
    conn.execute(
        "UPDATE whatsapp_user_bindings SET "
        "hold_lid = COALESCE(NULLIF(hold_lid, ''), NULLIF(?, '')), "
        "hold_key = COALESCE(NULLIF(hold_key, ''), NULLIF(?, '')), "
        "updated_at = ? WHERE user_id = ? AND held_at IS NOT NULL",
        (lid, key, sql_datetime_now(), user_id),
    )


def stamp_whatsapp_hold_reply(conn: sqlite3.Connection, user_id: str) -> None:
    conn.execute(
        "UPDATE whatsapp_user_bindings SET hold_replied_at = ? "
        "WHERE user_id = ? AND held_at IS NOT NULL",
        (sql_datetime_now(), user_id),
    )


def release_whatsapp_hold(
    conn: sqlite3.Connection, user_id: str, *, bsuid: str = "",
) -> bool:
    """Trust the contested identity and end the hold. True when there was one.

    What the hold never learned goes to NULL rather than back to the old
    value, so the next message teaches it instead of opening another hold.
    With `bsuid` the Cloud identity moves too, its destination with it; the
    service window goes, since Meta opened it for the previous identity. The
    opt-out stays: the same person asked for it. Raises `ValueError` when
    another user holds that BSUID.
    """
    now = sql_datetime_now()
    try:
        cur = conn.execute(
            "UPDATE whatsapp_user_bindings SET "
            "lid = CASE WHEN ?1 = '' THEN hold_lid ELSE lid END, "
            "identity_key = CASE WHEN ?1 = '' THEN hold_key ELSE identity_key END, "
            "bsuid = CASE WHEN ?1 = '' THEN bsuid ELSE ?1 END, "
            "send_id = CASE WHEN ?1 = '' THEN send_id ELSE ?1 END, "
            "username = CASE WHEN ?1 = '' THEN username ELSE '' END, "
            "last_user_message_at = CASE WHEN ?1 = '' "
            "THEN last_user_message_at ELSE NULL END, "
            "held_at = NULL, hold_reason = NULL, hold_id = NULL, hold_lid = NULL, "
            "hold_key = NULL, hold_bsuid = NULL, hold_replied_at = NULL, "
            "number_confirmed_at = ?2, updated_at = ?2 "
            "WHERE user_id = ?3 AND held_at IS NOT NULL",
            (bsuid, now, user_id),
        )
    except sqlite3.IntegrityError as exc:
        _raise_whatsapp_conflict(exc)
    return cur.rowcount > 0


def touch_whatsapp_binding(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    send_id: str | None = None,
    username: str | None = None,
    last_seen_at: str,
    last_user_message_at: str | None = None,
) -> bool:
    """Record what an authenticated inbound event taught us about a binding.

    Returns whether the `send_id` ended up as the caller asked. Read it: a
    `False` means another user's row already holds that destination, which is
    an operator's problem rather than this message's.

    Not `set_whatsapp_binding`: that one treats any change to the number or the
    BSUID as an identity change and discards the window, the opt-out and the
    send id, which is right for an operator command and wrong for every
    ordinary message. This writes only the non-authoritative columns, and
    touches neither of the two the identity is made of.

    **`send_id` carries a partial unique index, so this write cannot be
    unconditional.** It is set on every authenticated message, and the ordinary
    inbound path's only answer to an exception is the route's retryable 503 —
    so a plain `COALESCE(?, send_id)` colliding with another user's stale
    destination would raise, 503, and be redelivered by Meta against the same
    deterministic failure for ever, with no disposition row, no alert and
    nothing in the inbox. `latch_whatsapp_bsuid`'s caller catches that
    `IntegrityError` and fails the event closed; this path must not fail the
    event at all, because the sender is a legitimate authenticated user whose
    messages would otherwise stop working over a row that is not theirs. So the
    conflict is resolved in the SQL — the column keeps its old value, the rest
    of the touch lands, and the caller alerts. The outbound side then falls
    back to the bootstrap number, which is what that column is for.

    The check is a correlated `EXISTS` rather than a `SELECT` above the
    `UPDATE` so it holds for a caller outside a transaction too. The webhook
    holds `BEGIN IMMEDIATE` and would be safe either way; a later caller that
    does not would reintroduce exactly the raise this exists to prevent.

    `last_user_message_at` is advanced by a **SQL** comparison rather than a
    read-modify-write, because it is the sole input to the 24-hour service
    window and the value the caller holds may be stale by the time it writes.
    `MAX` over the stored value is what makes a replayed or delayed event
    unable to move the window backwards; the caller has already clamped the
    other direction. It is the scalar `MAX`, not the aggregate: two arguments.
    """
    conn.execute(
        """
        UPDATE whatsapp_user_bindings
           SET send_id = CASE
                   WHEN ?1 IS NULL OR ?1 = '' THEN send_id
                   WHEN EXISTS (
                       SELECT 1 FROM whatsapp_user_bindings other
                        WHERE other.send_id = ?1 AND other.user_id <> ?7
                   ) THEN send_id
                   ELSE ?1
               END,
               username = COALESCE(?2, username),
               last_seen_at = ?3,
               last_user_message_at = CASE
                   WHEN ?4 IS NULL THEN last_user_message_at
                   ELSE MAX(COALESCE(last_user_message_at, ''), ?4)
               END,
               updated_at = ?6
         WHERE user_id = ?7
        """,
        (
            send_id, username, last_seen_at,
            last_user_message_at, last_user_message_at,
            sql_datetime_now(), user_id,
        ),
    )
    if send_id is None or send_id == "":
        return True
    row = conn.execute(
        "SELECT send_id FROM whatsapp_user_bindings WHERE user_id = ?", (user_id,),
    ).fetchone()
    return row is not None and row["send_id"] == send_id


def set_whatsapp_opt_out(
    conn: sqlite3.Connection, user_id: str, opted_out: bool
) -> None:
    """STOP and START, stored on the binding rather than by phone number.

    SMS keys its opt-out table on the number, because a number is all a carrier
    gives it. Here the durable identity is the BSUID and the number is a
    bootstrap hint that may be absent altogether, so the state belongs on the
    row it applies to — and `set_whatsapp_binding` already clears it on an
    identity change, so a recycled line does not inherit the previous holder's
    opt-out.
    """
    conn.execute(
        "UPDATE whatsapp_user_bindings SET opted_out_at = ?, updated_at = ? "
        "WHERE user_id = ?",
        (sql_datetime_now() if opted_out else None, sql_datetime_now(), user_id),
    )


def whatsapp_billing_block(
    conn: sqlite3.Connection,
) -> WhatsAppBillingBlock | None:
    """The open billable circuit, or `None` while it has never tripped."""
    row = conn.execute(
        "SELECT billing_blocked_at, billing_message_id, updated_at "
        "FROM whatsapp_runtime WHERE singleton = 1"
    ).fetchone()
    if row is None or not row["billing_blocked_at"]:
        return None
    return WhatsAppBillingBlock(
        billing_blocked_at=row["billing_blocked_at"],
        billing_message_id=row["billing_message_id"],
        updated_at=row["updated_at"] or "",
    )


def block_whatsapp_billing(
    conn: sqlite3.Connection, message_id: str | None
) -> bool:
    """Trip the circuit on the first billable status. True when this call did.

    The first message id is kept, not the latest: it is the evidence an
    operator takes to Meta billing, and a later status overwriting it would
    replace the observation that opened the circuit with one made after every
    send was already blocked.
    """
    now = sql_datetime_now()
    cur = conn.execute(
        """
        INSERT INTO whatsapp_runtime (
            singleton, billing_blocked_at, billing_message_id, updated_at
        ) VALUES (1, ?, ?, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            billing_blocked_at = COALESCE(whatsapp_runtime.billing_blocked_at, excluded.billing_blocked_at),
            billing_message_id = COALESCE(whatsapp_runtime.billing_message_id, excluded.billing_message_id),
            updated_at = excluded.updated_at
         WHERE whatsapp_runtime.billing_blocked_at IS NULL
        """,
        (now, message_id, now),
    )
    return cur.rowcount > 0


def clear_whatsapp_billing_block(conn: sqlite3.Connection) -> bool:
    """Close the circuit after the operator has checked Meta billing.

    True when a block was open. The evidence goes with it: keeping a stale
    message id beside a closed circuit reads as a block that is still in force.
    """
    cur = conn.execute(
        """
        UPDATE whatsapp_runtime
           SET billing_blocked_at = NULL, billing_message_id = NULL, updated_at = ?
         WHERE singleton = 1 AND billing_blocked_at IS NOT NULL
        """,
        (sql_datetime_now(),),
    )
    return cur.rowcount > 0


# --- WhatsApp pairing: the durable request channel -------------------------
#
# The web process (or the CLI's attach mode) writes a request row; the process
# holding the Baileys bridge polls it, claims it, runs the re-pair and writes
# the outcome back. The row is the trigger and the durable state; the pairing
# code itself never comes near this table — see the `schema.sql` comment.
#
# It goes in `whatsapp_runtime` rather than a table of its own because it is
# deployment-wide state with exactly one row, which is what that table is.


def sql_datetime_from_epoch(when: float) -> str:
    """An epoch instant in the `datetime('now')` format this file stores.

    The pairing deadline crosses two clocks: the bridge's window is measured on
    the event loop's monotonic clock and published to the relay file as epoch
    seconds, while the row stores `sql_datetime_now`'s text so the deadline arm
    can compare it in SQL. Without one converter the two are compared by
    whichever caller got there first.
    """
    return datetime.fromtimestamp(float(when), timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S"
    )


def sql_epoch_from_datetime(value: object) -> float | None:
    """The inverse of :func:`sql_datetime_from_epoch`, or `None`.

    Beside it deliberately. That function's docstring is the record of why one
    converter exists at all — the pairing deadline crosses two clocks, and
    without a single spelling the two are compared by whichever caller got
    there first — and the reverse direction is the same argument read
    backwards: the column stores text so the poll's deadline arm can compare it
    in SQL, and a browser drawing a countdown needs the absolute instant.

    **This is the authoritative epoch-direction parser for this format**, and
    it is worth naming because there are already three partial copies in the
    tree, each answering a slightly different question:
    `transport/whatsapp/outbound._parse_sql_datetime` returns a `datetime` and
    is the stricter of them, `_normalise_first_seen` in this module returns
    ISO-Z text and falls back to now, and `briefings/sources/kv` has its own.
    A caller wanting epoch seconds uses this one; a caller wanting a
    `datetime` in the WhatsApp transport uses `outbound`'s.

    Never raises, for any input: the columns it reads are nullable and a legacy
    row can hold anything. `None` means "no usable instant", which every
    caller renders rather than acting on.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc).timestamp()


def request_whatsapp_pairing(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    window_seconds: float = WHATSAPP_PAIRING_WINDOW_SECONDS,
    force: bool = False,
) -> str | None:
    """Write a pending pairing request. The request id, or `None` if one is open.

    `None` means a request is already pending or in progress, which is what the
    route answers 409 on. The guard is in SQL rather than a read followed by a
    write: two admins pressing the button at once must not both get an id, and
    the caller's own transaction is not something this function can assume.
    `block_whatsapp_billing` is the shape — one upsert whose `WHERE` carries
    the precondition, `rowcount` as the answer — for the same reason.

    The returned id is the row's own, minted here so a `requested` row has an
    identity the route can return and `record_whatsapp_pairing_state` can guard
    on. It is **not** the bridge's window id: the bridge mints that when it
    actually opens a window, up to a sidecar-return plus a stop timeout later,
    and the row adopts it then (`adopt_window_id`) because the relay file
    carries that one and the reader validates the two against each other.

    `pairing_expires_at` is stamped here, at request time, which is what lets
    the poll's deadline arm close a row nobody ever picked up — a scheduler
    that was down, or a bridge that failed to start. It is refreshed to the
    window's own deadline once one is open, or the sequence's own wait would
    eat into the time somebody has to scan.

    `force` records that the caller collected an operator's confirmation to
    disconnect a *working* session, and it is written verbatim rather than
    inferred: the poll passes `repair_session(force=True)` only where this
    column reads 1, so it is the whole carrier of that confirmation across the
    two processes. Its caller is the one that must never default it — see the
    web route, which requires `force` and `confirm_disconnect` together.

    The billing columns are preserved on the conflict branch. This table
    carries the live circuit breaker and a pairing request must not clear it.
    """
    now = sql_datetime_now()
    expires_at = sql_datetime_from_epoch(
        datetime.now(timezone.utc).timestamp() + float(window_seconds)
    )
    request_id = uuid.uuid4().hex
    terminal = sorted(WHATSAPP_PAIRING_TERMINAL_STATES)
    placeholders = ", ".join("?" * len(terminal))
    cur = conn.execute(
        """
        INSERT INTO whatsapp_runtime (
            singleton, pairing_state, pairing_window_id, pairing_requested_by,
            pairing_requested_at, pairing_expires_at, pairing_message,
            pairing_force, updated_at
        ) VALUES (1, ?, ?, ?, ?, ?, NULL, ?, ?)
        ON CONFLICT(singleton) DO UPDATE SET
            pairing_state = excluded.pairing_state,
            pairing_window_id = excluded.pairing_window_id,
            pairing_requested_by = excluded.pairing_requested_by,
            pairing_requested_at = excluded.pairing_requested_at,
            pairing_expires_at = excluded.pairing_expires_at,
            pairing_message = NULL,
            pairing_force = excluded.pairing_force,
            updated_at = excluded.updated_at
         WHERE whatsapp_runtime.pairing_state IS NULL
            OR whatsapp_runtime.pairing_state IN (PLACEHOLDERS)
        """.replace("PLACEHOLDERS", placeholders),
        (
            WHATSAPP_PAIRING_REQUESTED,
            request_id,
            str(user_id),
            now,
            expires_at,
            1 if force else 0,
            now,
            *terminal,
        ),
    )
    return request_id if cur.rowcount > 0 else None


def read_whatsapp_pairing(conn: sqlite3.Connection) -> dict | None:
    """The pairing request row, or `None` where none has ever been written.

    A plain dict rather than a dataclass: its one producer is this table and
    its consumers are a poll, a route and a test, none of which needs the
    column set pinned by a type. `None` covers both a missing singleton row and
    a row whose pairing columns were never written — an existing deployment
    whose only use of this table was the billing circuit — because neither is
    a pairing and no caller can act on the difference.
    """
    row = conn.execute(
        "SELECT pairing_state, pairing_window_id, pairing_requested_by, "
        "pairing_requested_at, pairing_expires_at, pairing_message, "
        "pairing_force, updated_at "
        "FROM whatsapp_runtime WHERE singleton = 1"
    ).fetchone()
    if row is None or not row["pairing_state"]:
        return None
    return {
        "state": row["pairing_state"],
        "window_id": row["pairing_window_id"] or "",
        "requested_by": row["pairing_requested_by"] or "",
        "requested_at": row["pairing_requested_at"] or "",
        "expires_at": row["pairing_expires_at"] or "",
        "message": row["pairing_message"] or "",
        # `bool`, because a legacy row written before the column existed reads
        # NULL and an unforced request writes 0 — three spellings of the same
        # answer, and the poll's gate must read them alike.
        "force": bool(row["pairing_force"]),
        "updated_at": row["updated_at"] or "",
    }


def record_whatsapp_pairing_state(
    conn: sqlite3.Connection,
    window_id: str,
    state: str,
    message: str | None = None,
    *,
    adopt_window_id: str | None = None,
    expires_at: float | None = None,
) -> bool:
    """Move the request row to `state`. `False` where the write did not apply.

    **Two guards, and neither covers the other's case.** `window_id` is what
    stops a late writer overwriting a newer window: a coroutine servicing a
    request the poll has since closed and replaced holds a stale id and must
    not land. And the terminal set is what stops it resurrecting the *same*
    row: the deadline arm can expire a row while its coroutine is still
    running, and that coroutine's id matches — so without the state guard it
    would reopen a window nothing owns. `sent_whatsapp`'s `_set_outcome`
    carries the same clause for the same reason.

    `adopt_window_id` rotates the row onto the bridge's window id, and
    `expires_at` (epoch seconds) onto that window's own deadline. Both are for
    the one transition that opens a real window; every other caller leaves the
    request's id and request-time deadline alone.

    An empty `window_id` is refused rather than compared, because SQL equality
    against `''` never matches a NULL column — so a row whose id was somehow
    NULL would be unwritable by every caller here, which is the stuck-row class
    this whole channel exists to avoid. `request_whatsapp_pairing` is the only
    writer today and always sets one; Stage 4 adds routes that call this
    directly. `clear_whatsapp_pairing` carries no id guard and is the escape.
    """
    if not str(window_id):
        return False
    sets = [
        "pairing_state = ?",
        "pairing_message = ?",
        "updated_at = ?",
    ]
    params: list[Any] = [str(state), message or None, sql_datetime_now()]
    if adopt_window_id:
        sets.append("pairing_window_id = ?")
        params.append(str(adopt_window_id))
    if expires_at is not None:
        sets.append("pairing_expires_at = ?")
        params.append(sql_datetime_from_epoch(expires_at))
    terminal = sorted(WHATSAPP_PAIRING_TERMINAL_STATES)
    placeholders = ", ".join("?" * len(terminal))
    params.extend([str(window_id), *terminal])
    cur = conn.execute(
        """
        UPDATE whatsapp_runtime
           SET ASSIGNMENTS
         WHERE singleton = 1
           AND pairing_window_id = ?
           AND pairing_state IS NOT NULL
           AND pairing_state NOT IN (PLACEHOLDERS)
        """.replace("ASSIGNMENTS", ", ".join(sets)).replace(
            "PLACEHOLDERS", placeholders
        ),
        tuple(params),
    )
    return cur.rowcount > 0


def clear_whatsapp_pairing(conn: sqlite3.Connection) -> bool:
    """Drop the pairing request entirely. `False` where there was none.

    The billing columns are untouched — this table's other tenant is the live
    circuit breaker, and a cleared pairing must not re-open sending.
    """
    cur = conn.execute(
        """
        UPDATE whatsapp_runtime
           SET pairing_state = NULL, pairing_window_id = NULL,
               pairing_requested_by = NULL, pairing_requested_at = NULL,
               pairing_expires_at = NULL, pairing_message = NULL,
               pairing_force = NULL,
               updated_at = ?
         WHERE singleton = 1 AND pairing_state IS NOT NULL
        """,
        (sql_datetime_now(),),
    )
    return cur.rowcount > 0


def list_pins(conn: sqlite3.Connection, user_id: str) -> list[dict]:
    return [dict(row) for row in conn.execute(
        "SELECT * FROM workspace_pins WHERE user_id = ? ORDER BY id", (user_id,),
    )]


def add_pin(
    conn: sqlite3.Connection, user_id: str, provider: str, ref: str, name: str,
    mime_type: str | None = None, web_url: str | None = None,
) -> dict | None:
    """Upsert a pin, or return None at the user's limit.

    The count and write share one SQLite statement, so concurrent writers
    cannot both claim the last slot. An existing pin can still be updated.
    """
    row = conn.execute(
        """INSERT INTO workspace_pins (user_id, provider, ref, name, mime_type, web_url)
        SELECT ?, ?, ?, ?, ?, ?
        WHERE (SELECT COUNT(*) FROM workspace_pins WHERE user_id = ?) < 50
           OR EXISTS (SELECT 1 FROM workspace_pins WHERE user_id = ? AND provider = ? AND ref = ?)
        ON CONFLICT(user_id, provider, ref) DO UPDATE SET
            name = excluded.name, mime_type = excluded.mime_type, web_url = excluded.web_url
        RETURNING *""",
        (user_id, provider, ref, name, mime_type, web_url, user_id, user_id, provider, ref),
    ).fetchone()
    return dict(row) if row else None


def delete_pin(conn: sqlite3.Connection, user_id: str, pin_id: int) -> bool:
    return conn.execute(
        "DELETE FROM workspace_pins WHERE user_id = ? AND id = ?", (user_id, pin_id),
    ).rowcount > 0
