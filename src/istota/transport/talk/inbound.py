"""Talk conversation polling and task creation — the TalkTransport inbound body.

Owns every Talk-protocol-specific inbound step and the module-global
conversation/participant/DM caches. ``poll_talk_conversations`` self-creates its
tasks (see its atomicity note); ``TalkTransport.poll`` delegates here.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from istota import confirmations, db
from istota.rooms import veto as room_veto
from istota.rooms import speech_gate
from istota.rooms.offers import talk_answer_refusal
from ...async_runtime import get_talk_client
from ...config import Config
from istota.nextcloud import posted_files
from istota.nextcloud.talk import TalkClient, clean_message_content
from .._types import WEBMIRROR_REF_PREFIX, IncomingMessage, ParticipantRef
from ..ingest import classifier_refs, classify_ahead, ingest
from ..participants import classify as classify_participant
from ..participants import guest_label
from ._db_lock import DB_BUSY_TIMEOUT_MS, loop_db_lock, talk_db

logger = logging.getLogger("istota.transport.talk.inbound")

# Dedicated logger so a multi-day series can be pulled out of the journal whole
# (`journalctl … | grep talk_poll_txn`), the same reasoning as the scheduler's
# health line and the host-pressure breadcrumb.
_POLL_TXN_LOGGER = logging.getLogger("istota.transport.talk.txn")

# A transaction open this long is an operator's problem rather than a data
# point. Well under `db.get_db`'s 30s lock wait, which is what another writer
# would spend behind it, and far under the 180s main-loop stall threshold —
# this is meant to fire before either of those does.
_TXN_HOLD_WARN_SECONDS = 1.0

# Below this, an "await" was a cache hit rather than a round trip.
# `_get_participants` is awaited whether or not it reaches the network, so
# counting entries would put a line on every cycle of every busy room.
_TXN_AWAIT_FLOOR_SECONDS = 0.005


# Participant cache: token -> (participants list, timestamp)
_participant_cache: dict[str, tuple[list[dict], float]] = {}
_PARTICIPANT_CACHE_TTL = 300  # 5 minutes
# When a room's people last turned out to differ from the roster held: Talk
# announced a change, or somebody the roster lacks wrote (`_add_unlisted_author`).
# A roster requested before that is never cached.
_roster_changed_at: dict[str, float] = {}

# The request time of the last roster whose absences a batch recorded, by room.
_roster_applied: dict[str, float] = {}


def _roster_is_new(conversation_token: str, roster: list[dict]) -> bool:
    """Whether `roster` is the cached one and has yet to say who left.

    Its age does not matter: whoever wrote since it was requested has been
    added to it, and an announced change drops it. Once is enough, and a room
    whose refresh failed keeps the old entry, which has been applied.
    """
    cached = _participant_cache.get(conversation_token)
    return (
        cached is not None and cached[0] is roster
        and cached[1] != _roster_applied.get(conversation_token)
    )


# The reconciliation pass reads the roster of a room somebody's deliveries go to
# unless it is younger than this, which only matters where every poll cycle is
# a full sweep.
_DELIVERY_ROSTER_SECONDS = 60.0

# How long a pass waits for the settings and HEARTBEAT.md files that
# name delivery rooms: the workspace can be a network mount.
_DELIVERY_ROOMS_TIMEOUT_SECONDS = 10.0

# The system messages Talk posts when who can read a conversation changes
# (nextcloud/spreed, `lib/Chat/SystemMessage/Listener.php`). Opening a
# conversation to guests adds nobody by itself, and closing it removes them.
# A guest who joins through the link, somebody invited by mail and a user who
# joined through the link and leaves are announced by nothing, which is what
# the reconciliation pass is for.
_MEMBERSHIP_MESSAGES = frozenset({
    "user_added", "user_removed",
    "group_added", "group_removed",
    "circle_added", "circle_removed",
    "federated_user_added", "federated_user_removed",
    "phone_added", "phone_removed",
    "guests_allowed", "guests_disallowed",
})

# Per page of the signaling drain's fetch: what `poll_messages(timeout=0)`
# allowed the one request it used to make.
_DRAIN_FETCH_TIMEOUT_SECONDS = 10

# Conversation list cache: avoids calling list_conversations() every poll cycle.
# Rooms change rarely; refreshing every 60s is sufficient.
_conversation_cache: tuple[list[dict], float] | None = None
_CONVERSATION_CACHE_TTL = 60  # seconds

# 1:1 DM token cache: user_id -> conversation_token (populated from list_conversations)
_dm_token_cache: dict[str, str] = {}

# When every room was last polled regardless of the `lastMessage` gate below.
# `None` means "not this process yet", so the first cycle after a restart is a
# full sweep — the safe direction, since the gate has no history to reason from.
#
# Mutated without a lock, like the caches above it. Nothing overlaps today:
# `run_coro` blocks its submitting thread, `_talk_poll_loop` is the only daemon
# caller and is single-threaded, and `TalkTransport.poll` has no live caller. A
# registry-driven inbound driver — the shape `.claude/rules/transport.md`
# describes as intended — would be the first thing to break that, and would
# race `_conversation_cache` in the same breath.
_last_full_sweep: float | None = None


def _gate_enabled(config: Config) -> bool:
    """Whether this deployment gates the per-room fetch at all.

    One knob rather than a boolean beside it: `talk_poll_full_sweep_interval`
    at `0` means every cycle is a full sweep, which is exactly the ungated
    behaviour, so an operator can switch the gate off without the codebase
    carrying two polling paths for ever.
    """
    return config.scheduler.talk_poll_full_sweep_interval > 0


def _has_news(conv: dict, last_known_id: int) -> bool:
    """Whether the room list says this room holds a message we have not seen.

    Reads `lastMessage` out of the `/api/v4/room` payload the poll cycle has
    already fetched, so answering it costs no extra request.

    **Fails toward fetching.** A missing `lastMessage`, a shape that is not a
    dict, or an id that is not an integer all read as "poll it". The two wrong
    answers are not symmetric: a needless poll costs one request that the gate
    exists to save, while a wrongly skipped room loses its message until the
    next full sweep — and the behaviour this replaces re-fetched a cycle later
    rather than dropping anything.

    **The accepted trade is latency, and it is a floor rather than a spike.** A
    quiet room used to have a long-poll open for most of every cycle, so the
    server pushed a message the moment it arrived. A gated room has no
    connection open at all, so a new message waits for the next room listing —
    up to `talk_poll_interval` plus a round trip, every time. `talk_poll_interval`
    is therefore the responsiveness knob now, where it used to be a backoff.

    **What is not established anywhere is that a real `lastMessage.id` tracks a
    real cursor.** Every test here builds both sides by hand. Talk is reported
    to skip `Room::setLastMessage` for some message classes and to return an
    empty `lastMessage` for oversized ones; the first would gate a room whose
    chat endpoint does have something to return. The sweep is what bounds that,
    and its interval is the recovery time nobody has measured against a live
    Nextcloud.
    """
    last_message = conv.get("lastMessage")
    if not isinstance(last_message, dict):
        return True
    newest = last_message.get("id")
    # A bool is an int in Python and would compare as 0 or 1 against a real
    # cursor, so it is refused here rather than read as an id.
    if not isinstance(newest, int) or isinstance(newest, bool):
        return True
    return newest > last_known_id


def get_dm_token(user_id: str) -> str | None:
    """Get the 1:1 DM conversation token for a user, if known.

    Populated automatically during Talk polling. Returns None if the
    poller hasn't run yet or the user has no 1:1 conversation with the bot.
    """
    return _dm_token_cache.get(user_id)


def extract_attachments(message: dict) -> list[str]:
    """
    Extract file attachment paths from a Talk message.

    Returns one reference per file, ``Talk/id:<file id>/<name>``
    (`nextcloud.posted_files`). The id says which file was posted; the name is
    for people, since files of other conversations can carry the same one.
    """
    attachments = []

    # Check for file parameters in message
    # Note: messageParameters is a dict when present, but can be an empty list when empty
    message_params = message.get("messageParameters", {})
    if not isinstance(message_params, dict):
        return attachments
    for key, value in message_params.items():
        if key.startswith("file") and isinstance(value, dict):
            # File shared in conversation
            filename = value.get("name", "")
            if filename:
                # Strip directory components to prevent path traversal
                safe_name = Path(filename).name
                if safe_name and safe_name != ".." and safe_name != ".":
                    attachments.append(posted_files.ref(value.get("id"), safe_name))

    return attachments


def is_bot_mentioned(message: dict, bot_username: str) -> bool:
    """Check if the bot is directly @mentioned in a Talk message.

    Checks messageParameters for mention-user or mention-federated-user entries
    matching the bot username. Excludes mention-call (@all) to avoid responding
    to every broadcast.
    """
    message_params = message.get("messageParameters", {})
    if not isinstance(message_params, dict):
        return False

    for key, value in message_params.items():
        if not isinstance(value, dict):
            continue
        if key.startswith("mention-user") or key.startswith("mention-federated-user"):
            if value.get("id") == bot_username:
                return True
    return False


def replies_to_bot(message: dict, bot_username: str) -> bool:
    """Whether a Talk message is a reply to one of the bot's own posts.

    The bot posts as the Nextcloud user ``bot_username``, so its own message
    is a ``users`` actor with that id. A deleted parent no longer says whom it
    was from, and counts as no reply. A post carrying somebody else's words
    (the attributed repost of a web turn, an approved room post) is not the
    bot's, by its ``referenceId``.
    """
    if not bot_username:
        return False
    parent = message.get("parent")
    if not isinstance(parent, dict) or not parent.get("id") or parent.get("deleted"):
        return False
    return (
        parent.get("actorType", "users") == "users"
        and parent.get("actorId") == bot_username
        and speech_gate.is_bots_own_words(parent.get("referenceId"))
    )


def is_addressed(message: dict, bot_username: str) -> bool:
    """A structural address (speech gate rung 2): a mention, or a reply to the bot.

    WhatsApp groups count a quote of the bot's message the same way; a reply
    reacting to the bot's answer ("Thanks!") is aimed at it as plainly as a
    mention is (ISSUE-653).
    """
    return is_bot_mentioned(message, bot_username) or replies_to_bot(
        message, bot_username,
    )


async def _fetch_roster(client: TalkClient, conversation_token: str) -> list[dict]:
    """One conversation's participants from Talk, cached. Raises on a failure.

    Stamped with when it was asked for, and cached only over an older answer:
    the reconciliation pass and the event stream can have a request for one
    room out at once, and the slower one must not bring back a roster from
    before a join. An empty answer is not cached: the bot is on every roster,
    so it says the read failed.
    """
    asked = time.monotonic()
    participants = await client.get_participants(conversation_token)
    cached = _participant_cache.get(conversation_token)
    superseded = asked < _roster_changed_at.get(conversation_token, asked)
    if participants and not superseded and (cached is None or cached[1] <= asked):
        _participant_cache[conversation_token] = (participants, asked)
    return participants


async def _get_participants(
    client: TalkClient,
    conversation_token: str,
    conv_type: int | None,
) -> list[dict]:
    """Get participants for a conversation, with TTL cache.

    Type 1 (DM) returns empty list (no lookup needed).
    Returns cached or fresh participant list from API.

    On an API error it answers the last roster it fetched, however old, and
    leaves that entry's timestamp alone so ``_roster_is_new`` stays False.
    With none it answers ``[]``, which ``_reads_as_group`` reads as a group for
    any non-DM (ISSUE-1234). A user's own default rooms are type 2 with two
    people, so dropping a known roster on a failed refresh would turn them
    shared for as long as Nextcloud is slow.
    """
    if conv_type == 1:
        return []

    now = time.monotonic()
    cached = _participant_cache.get(conversation_token)
    if cached is not None:
        participants, ts = cached
        if now - ts < _PARTICIPANT_CACHE_TTL:
            return participants

    try:
        participants = await _fetch_roster(client, conversation_token)
        logger.debug(
            "Room %s (type=%s) has %d participants → %s",
            conversation_token, conv_type, len(participants),
            "multi-user" if len(participants) >= 3 else "DM-like",
        )
        return participants
    except Exception as e:
        logger.warning(
            "Error getting participants for %s (type=%s): %s: %s — %s",
            conversation_token, conv_type, type(e).__name__, e,
            "keeping the last roster" if cached is not None
            else "a non-DM reads as a group",
        )
        return cached[0] if cached is not None else []


@dataclass
class _TxnHold:
    """One poll transaction: how long it was held, and how much of that it spent
    waiting on Nextcloud (ISSUE-406).

    `held` runs from just before `db.get_db` opens the connection to just after
    it commits, so it includes `sqlite3.connect`, the `PRAGMA synchronous` write
    and any wait for the lock itself. That is deliberate — the wait for the lock
    is the cost another writer pays, and it is the number an investigator wants.
    It covers **two** locks: the transport's `asyncio.Lock` (entered inside
    `_timed_poll_txn`, so a wait for another coroutine on the loop is counted
    here rather than being invisible) and then SQLite's own. A hold dominated by
    the first is a queue on the loop, not a long write transaction, which is
    worth knowing before reading a large `held_ms` as a slow write.

    `awaits` counts only the awaits that took at least `_TXN_AWAIT_FLOOR_SECONDS`
    and `await_seconds` sums only those. The floor is applied per await rather
    than to the total because `_get_participants` is awaited once per message
    whether or not it reaches the network: a few hundred cache hits sum past any
    floor worth setting, and would then be reported as a round trip.
    """

    label: str
    opened: float
    awaits: int = 0
    await_seconds: float = 0.0


@contextlib.contextmanager
def _timed_poll_txn(label: str):
    """Measure one ``db.get_db`` block in ``poll_talk_conversations``.

    The poller awaits the network with a synchronous `sqlite3` connection open.
    `db.get_db` commits at the end of the `with`, and SQLite's deferred
    transaction begins at the first write — so a write anywhere in the block
    takes a WAL write lock that is then held across every later await, and every
    other writer in the daemon queues behind it for the length of a round trip.

    Whether that costs anything in production was inference when ISSUE-406 was
    filed. This is the measurement that decides it, and it is deliberately the
    whole of what that issue got: restructuring the daemon's busiest poll path
    on a hypothesis is the trade the issue itself declined.

    **Both blocks await on a recurring basis, not only on first sight**, which
    is worth stating because the opposite reading is the natural one and it is
    wrong. `get_latest_message_id` persists a cursor only when the room has a
    message, and `fetch_chat_history` caches only when it returns something —
    so an *empty* group room fails both guards on every cycle for ever, and does
    two round trips inside the write transaction each time. The comment at the
    cursor write records the same fact from the gate's point of view. The room
    loop's participant fetch recurs too, for any room where
    `_istota_members_for_conversation` comes back empty, since nothing is then
    registered and the next cycle takes the same branch.

    The line is emitted at **close**, so the window it describes is the
    `held_ms` before its own timestamp — which is what makes it possible to line
    a hold up against the `ReadTimeout` records the issue is trying to explain.
    """
    hold = _TxnHold(label=label, opened=time.monotonic())
    try:
        yield hold
    finally:
        _report_poll_txn(hold, time.monotonic() - hold.opened)


async def _await_in_txn(hold: "_TxnHold", coro):
    """Await ``coro`` and charge its wall time to an open transaction.

    Charged only if it took at least ``_TXN_AWAIT_FLOOR_SECONDS`` — see
    ``_TxnHold`` for why the floor is per await and not on the total.
    """
    start = time.monotonic()
    try:
        return await coro
    finally:
        elapsed = time.monotonic() - start
        if elapsed >= _TXN_AWAIT_FLOOR_SECONDS:
            hold.awaits += 1
            hold.await_seconds += elapsed


def _report_poll_txn(hold: "_TxnHold", held_seconds: float) -> None:
    """Emit the `talk_poll_txn` line, or nothing.

    **A data format, not chatter.** Fixed field order, `key=value`,
    space-separated, matching `scheduler_stats` and the host-pressure
    breadcrumb; a rename is a breaking change for whoever is grepping a journal.

    Nothing is said about a transaction that neither waited on the network nor
    ran long, which is most of them on a settled deployment.

    **INFO, not DEBUG**, matching `scheduler_stats` and the host-pressure
    breadcrumb. The distribution this exists to collect is the sub-second
    population, and `setup_logging` puts the `istota` logger and both its
    handlers at the configured level, which defaults to INFO — so at DEBUG the
    only lines that survive are the ones already past the warn threshold, and
    the instrument ships unable to measure the thing it was built for. The
    alternative is asking an operator to run the whole tree at DEBUG for days.
    The floor and the caches are what keep the volume down instead of the level.

    Never raises. The caller is a `finally`, where an exception here would
    replace whatever the block was already propagating, and it runs on the
    daemon's busiest loop.
    """
    try:
        slow = held_seconds >= _TXN_HOLD_WARN_SECONDS
        if not hold.awaits and not slow:
            return
        line = (
            f"talk_poll_txn phase={hold.label} "
            f"held_ms={held_seconds * 1000:.0f} "
            f"awaits={hold.awaits} "
            f"await_ms={hold.await_seconds * 1000:.0f}"
        )
        if slow:
            _POLL_TXN_LOGGER.warning(line)
        else:
            _POLL_TXN_LOGGER.info(line)
    except Exception:  # noqa: BLE001 — instrumentation must not fail the poll
        pass


#: Actor types on a Talk list that are nobody: an added Nextcloud group or team.
#: Talk lists each person in it as a ``users`` entry of their own beside it, and
#: keeps those current as people join and leave (seen on Talk 20.1 and 25.0).
_NOT_PEOPLE = frozenset({"groups", "circles"})


def _people(roster: list[dict]) -> list[dict]:
    return [p for p in roster if p.get("actorType") not in _NOT_PEOPLE]


def _is_multi_user(participants: list[dict]) -> bool:
    """Return True if 3+ people (an unmentioned turn is only recorded)."""
    return len(_people(participants)) >= 3


def _reads_as_group(participants: list[dict], conv_type: int | None) -> bool:
    """Whether the poller treats a room as a group: 3+ participants, or a
    non-DM whose roster could not be fetched (``_get_participants`` answers
    ``[]`` on failure), which may hold other people (ISSUE-1234)."""
    return _is_multi_user(participants) or (conv_type != 1 and not participants)


def _istota_members_for_conversation(
    conv: dict, participants: list[dict], config: Config,
) -> list[str]:
    """The istota user_ids who are human participants of a Talk conversation,
    for seeding `room_members` when the room is first registered from a poll.

    Uses the same actor→user gate as message processing (`actor_id in
    config.users`, bot excluded), so membership matches who could actually
    drive a task in the room. For a DM (type 1) the participant list is empty,
    so the other party comes from `conv['name']`. Returned sorted for a
    deterministic room owner. Empty when no istota human participates (a
    bot-only or all-guest room) — the caller then skips registration."""
    bot = config.talk.bot_username.casefold()
    members: set[str] = set()
    if conv.get("type") == 1:
        other = conv.get("name", "")
        user_id = config.resolve_user_id(other)
        if user_id and other.casefold() != bot:
            members.add(user_id)
    else:
        for p in participants:
            # Mirror the message-processing gate: only real users (not guests /
            # federated / bots), and only those mapped to an istota user.
            if p.get("actorType", "users") != "users":
                continue
            actor_id = p.get("actorId", "")
            user_id = config.resolve_user_id(actor_id)
            if user_id and actor_id.casefold() != bot:
                members.add(user_id)
    return sorted(members)


async def _poll_single_conversation(
    client: TalkClient,
    conversation_token: str,
    last_message_id: int | None,
    timeout: int,
) -> tuple[str, list[dict]]:
    """
    Poll a single conversation for new messages.

    Returns (conversation_token, messages) tuple.
    """
    try:
        messages = await client.poll_messages(
            conversation_token,
            last_known_message_id=last_message_id,
            timeout=timeout,
        )
        return (conversation_token, messages)
    except Exception as e:
        # The type is part of the message because several of the shapes seen in
        # production stringify to nothing at all (httpx.ReadError and friends),
        # which logged as "Error polling conversation X: " with no cause.
        logger.error(
            "Error polling conversation %s: %s: %s",
            conversation_token, type(e).__name__, e,
        )
        return (conversation_token, [])


def _reconcile_webmirror_stamp(
    conn, config: Config, conversation_token: str, reference_id: str,
    msg: dict,
) -> None:
    """Repair a post-as-user mirror whose send-time stamp never landed, from
    the Talk echo of the message itself (ISSUE-287). Best-effort, never raises.

    Nothing here may raise, and that is the whole shape of this function. The
    caller's `conn` is the poll batch's single transaction — it spans every
    conversation in the batch, the poll-cursor advance and every
    `ingest_message` — and `db.get_db` commits only on the non-exception path.
    An exception escaping here therefore discards the whole batch, and since
    the cursor never advances the same message is re-polled and re-raises on
    every tick: one message would stop all Talk inbound, permanently. That
    matters because every input is attacker-chosen. `referenceId` is free text
    on Talk's chat API, and this block deliberately runs *ahead* of the bot,
    actor-type and known-user filters (a genuine echo is authored by a user and
    must be skipped before any of them), so the sender need not even be a
    configured user.

    Hence a strict parse rather than a permissive one: `str.isdigit()` is true
    for characters `int()` refuses outright (`'²'`), and true for non-ASCII
    decimal digits that `int()` silently folds onto an ASCII value (`'١٢٣'` →
    123) — a row id the producer could never have written. The producer emits
    ASCII decimal digits, so that is the whole accepted alphabet, and the
    `int()` still runs under `except` because a long-enough run of them
    overflows SQLite's INTEGER on binding rather than on conversion.
    """
    try:
        mirrored = reference_id[len(WEBMIRROR_REF_PREFIX):]
        talk_id = msg.get("id")
        actor_id = msg.get("actorId") or ""
        if not talk_id or not mirrored.isascii() or not mirrored.isdecimal():
            return
        # A deleted mirror keeps its referenceId, so reconciling from it would
        # stamp an id that no longer resolves — and the stamp suppresses the
        # repost, leaving the question absent from Talk entirely. Cheap to
        # refuse, and correct whichever way Talk reports a deletion.
        if msg.get("messageType") == "comment_deleted" or msg.get("deleted"):
            return
        # The echo's author is the evidence, so the actor has to be a real,
        # known user before it is worth comparing (`stamp_webmirror_echo`
        # makes the comparison itself). A guest or a foreign actor carrying a
        # forged reference stops here.
        actor_id = config.resolve_user_id(actor_id)
        if msg.get("actorType") != "users" or actor_id is None:
            return
        canonical_token = (
            db.resolve_room_token(conn, "talk", conversation_token)
            or db._canonical_room_token(conn, conversation_token, cross_surface=False)
        )
        if db.stamp_webmirror_echo(
            conn, canonical_token, int(mirrored), str(talk_id), actor_id,
        ):
            logger.info(
                "Reconciled unstamped web-mirror turn %s in room %s from its "
                "Talk echo (talk id %s)",
                mirrored, canonical_token, talk_id,
            )
    except Exception as e:  # noqa: BLE001 — must never abort the poll batch
        logger.warning(
            "web-mirror stamp reconciliation failed in %s (ref=%s): %s: %s",
            conversation_token, reference_id, type(e).__name__, e,
        )


@dataclass
class _RoomPlan:
    """One room's work for a poll cycle, carried across the three phases of the
    room pass (ISSUE-406).

    The read phase fills everything down to `needs_backfill` from the registry,
    the fetch phase fills the three network fields with no connection open, and
    the write phase applies the result. Nothing here is authoritative by the
    time the write phase reads it — see `_apply_room_pass`, which re-reads every
    condition it acts on.
    """

    conv: dict
    token: str
    conv_type: int | None
    display_name: str | None
    canonical: str
    # The cursor as the read phase found it. `None` means the gate has nothing
    # to compare against and must not hold the room back.
    known_cursor: int | None
    last_message_id: int | None
    needs_participants: bool
    needs_cursor_init: bool
    needs_backfill: bool
    # A membership change here was announced and its roster not read since.
    roster_unknown: bool = False
    # Filled by the fetch phase.
    participants: list[dict] | None = None
    latest_id: int | None = None
    backfill_msgs: list[dict] | None = None
    cursor_init_failed: bool = False


def _plan_room_pass(
    conn,
    config: Config,
    conversations: list[dict],
    conv_types: dict[str, int],
    conv_names: dict[str, str],
) -> list[_RoomPlan]:
    """Read what the registry says about each conversation. Reads only.

    Not one write, which is the property that matters rather than a style
    preference: under WAL a transaction that never writes never becomes a
    writer, so this block blocks nobody however long it takes. `db.get_db`'s
    `PRAGMA synchronous` is per-connection and takes no lock either.
    """
    plans: list[_RoomPlan] = []
    for conv in conversations:
        conversation_token = conv.get("token")
        if not conversation_token:
            continue

        # Conversation types: 1=one-to-one (DM), 2=group, 3=public, 4=changelog
        conv_type = conv.get("type")
        conv_types[conversation_token] = conv_type
        display_name = conv.get("displayName") or conv.get("name")
        if display_name:
            conv_names[conversation_token] = display_name

        # Resolve the canonical token FIRST: a *promoted* web room's canonical
        # token is its web token (the Talk token lives only in a binding), so
        # keying by the raw Talk token would create a phantom duplicate
        # origin='talk' row.
        canonical = (
            db.resolve_room_token(conn, "talk", conversation_token)
            or db._canonical_room_token(conn, conversation_token, cross_surface=False)
        )
        # Only a genuinely new room needs the participant fetch. Type 4 is the
        # "Talk updates" changelog room, which shouldn't surface in web chat.
        needs_participants = (
            db.get_room(conn, canonical) is None and conv_type != 4
        )

        # Cache 1:1 DM tokens by user ID (for notification fallback)
        if conv_type == 1:
            other_user = config.resolve_user_id(conv.get("name", ""))
            if other_user:
                _dm_token_cache[other_user] = conversation_token

        last_message_id = db.get_talk_poll_state(conn, conversation_token)

        # The gate needs a cursor we have actually seen. A room being polled for
        # the first time has none, and the write phase invents one from the
        # server's own latest id — comparing the room list against that would
        # skip the very message the initialisation is there to catch.
        known_cursor = last_message_id

        needs_cursor_init = False
        if last_message_id is None:
            if conv_type == 1:
                # DM: fetch recent messages — the DM is initiated by messaging
                # the bot, so there's no historical spam risk. 0 triggers a
                # history fetch.
                last_message_id = 0
                logger.debug(
                    "First poll for DM %s - fetching message history",
                    conversation_token,
                )
            else:
                needs_cursor_init = True

        plans.append(_RoomPlan(
            conv=conv,
            token=conversation_token,
            conv_type=conv_type,
            display_name=display_name,
            canonical=canonical,
            known_cursor=known_cursor,
            last_message_id=last_message_id,
            needs_participants=needs_participants,
            needs_cursor_init=needs_cursor_init,
            # A room switched off caches nothing (multiplayer D12), so an
            # empty cache there is the veto at work, not a room to backfill.
            needs_backfill=not db.has_cached_talk_messages(
                conn, conversation_token,
            ) and not room_veto.is_vetoed_ref(conn, "talk", conversation_token),
            roster_unknown=db.roster_unknown(conn, canonical),
        ))
    return plans


async def _refresh_delivery_rosters(
    config: Config, client: TalkClient, plans: list[_RoomPlan], *, due: bool,
) -> dict[str, float]:
    """Read again who is in the rooms a personal delivery depends on.

    A join that no message announced, or whose message was missed, is found
    here and nowhere else. ``due`` is the pass that also archives, every five
    minutes: it covers each room some user's deliveries go to. A room whose
    last announced change could not be read (`db.mark_roster_unknown`) is asked
    about on every pass, so its deliveries resume soon after Talk answers. No
    other room costs a request.

    Returns when each roster was asked for, by conversation. A room whose read
    failed is left as it was.
    Once Talk does not answer at all the rest wait for the next pass, rather
    than each running into its own timeout.
    """
    candidates = [
        plan for plan in plans
        if plan.conv_type not in (1, 4) and not plan.needs_participants
        and (due or plan.roster_unknown)
    ]
    if not candidates:
        return {}
    rooms = await _delivery_rooms(config)
    if rooms is None:
        return {}
    asked: dict[str, float] = {}
    for plan in candidates:
        now = time.monotonic()
        if not plan.roster_unknown:
            cached = _participant_cache.get(plan.token)
            if plan.token not in rooms or (
                cached and cached[0] and now - cached[1] < _DELIVERY_ROSTER_SECONDS
            ):
                continue
        try:
            await _fetch_roster(client, plan.token)
        except Exception as e:  # noqa: BLE001 — the pass goes on without it
            logger.warning(
                "Could not re-read the participants of %s: %s",
                plan.token, type(e).__name__,
            )
            if isinstance(e, httpx.TransportError):
                break
            continue
        asked[plan.token] = now
    return asked


def _apply_delivery_rosters(
    conn, config: Config, asked: dict[str, float],
) -> None:
    """Record what `_refresh_delivery_rosters` read, inside the write phase.

    Taken from the cache, not from the answer: a join applied while the request
    was out has either put a newer roster there or left none.
    """
    for conversation_token, since in asked.items():
        cached = _participant_cache.get(conversation_token)
        if cached is None or not cached[0] or cached[1] < since:
            continue
        _sync_talk_roster(conn, config, conversation_token, cached[0], current=True)


async def _delivery_rooms(config: Config) -> set[str] | None:
    """`routing.talk_delivery_rooms` off the loop, or None when it failed."""
    from ..routing import talk_delivery_rooms

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                talk_delivery_rooms, config, busy_timeout_ms=DB_BUSY_TIMEOUT_MS,
            ),
            timeout=_DELIVERY_ROOMS_TIMEOUT_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 — must never abort the poll batch
        logger.warning("Could not read which Talk rooms deliveries go to: %s: %s",
                       type(e).__name__, e)
        return None


def _membership_changed(messages: list[dict]) -> bool:
    return any(
        msg.get("messageType") == "system"
        and str(msg.get("systemMessage") or "") in _MEMBERSHIP_MESSAGES
        for msg in messages
    )


async def _read_changed_rosters(
    client: TalkClient, results: list[tuple[str, list[dict]]], conv_types: dict,
) -> dict[str, list[dict] | None]:
    """A fresh roster for each conversation of the batch whose people changed.

    None is a roster that could not be read. The cached one is dropped first,
    so nothing in the batch can use it either way. A roster always holds the
    bot, so an empty answer is a failed read. Talk posts no such message in a
    one-to-one conversation.
    """
    changed: dict[str, list[dict] | None] = {}
    for conversation_token, messages in results:
        if conv_types.get(conversation_token, 1) == 1 or not _membership_changed(messages):
            continue
        _roster_changed_at[conversation_token] = time.monotonic()
        _participant_cache.pop(conversation_token, None)
        roster: list[dict] = []
        try:
            roster = await _fetch_roster(client, conversation_token)
        except Exception as e:  # noqa: BLE001 — recorded as unknown instead
            logger.warning(
                "The people in %s changed and could not be read (%s); the room "
                "counts as shared until they are",
                conversation_token, type(e).__name__,
            )
        changed[conversation_token] = roster or None
    return changed


def _apply_changed_roster(
    conn, config: Config, conversation_token: str, roster: list[dict] | None,
) -> None:
    """Record one of `_read_changed_rosters`' answers, before any message of the
    batch is handled. A room switched off is no exception: deliveries still
    reach it."""
    if roster is None:
        room_token = (
            db.resolve_room_token(conn, "talk", conversation_token)
            or db._canonical_room_token(conn, conversation_token, cross_surface=False)
        )
        if db.get_room(conn, room_token) is not None:
            db.mark_roster_unknown(conn, room_token, "talk")
        return
    # The reconciliation pass may have asked again since. With none cached, the
    # answer was overtaken by a later change and cannot say who left.
    cached = _participant_cache.get(conversation_token)
    _sync_talk_roster(
        conn, config, conversation_token,
        cached[0] if cached and cached[0] else roster,
        current=bool(cached and cached[0]),
    )


async def _fetch_room_pass(
    client: TalkClient, config: Config, plans: list[_RoomPlan],
) -> None:
    """Ask Nextcloud for what the write phase needs, with nothing open.

    Deliberately **sequential**, one room after another, which is what the
    single-transaction version did. Running these concurrently is a real
    latency win and a separate change with its own risk: ISSUE-399 was about
    the cost of the number of connections this poller opens at once, and
    widening that is not something to do in passing while fixing a lock.
    """
    for plan in plans:
        if plan.needs_participants:
            # Never raises — `_get_participants` answers `[]` on a failure.
            plan.participants = await _get_participants(
                client, plan.token, plan.conv_type,
            )

        if plan.needs_cursor_init:
            try:
                plan.latest_id = await client.get_latest_message_id(plan.token)
            except Exception as e:
                logger.error(
                    "Error initializing poll state for %s: %s", plan.token, e,
                )
                # Pass over this room for the cycle, exactly as the
                # single-transaction version's `continue` did — including
                # skipping the backfill below it.
                plan.cursor_init_failed = True
                continue

        if plan.needs_backfill:
            try:
                plan.backfill_msgs = await client.fetch_chat_history(
                    plan.token, limit=config.conversation.talk_context_limit,
                )
            except Exception as e:
                logger.warning(
                    "Backfill failed for %s: %s — context will build from polling",
                    plan.token, e,
                )


def _apply_room_pass(
    conn,
    config: Config,
    client: TalkClient,
    plans: list[_RoomPlan],
    *,
    full_sweep: bool,
    open_poll=None,
) -> tuple[list, int]:
    """Apply the room pass and return the polls to open plus the gated count.

    ``open_poll`` is what a room that passed the gate becomes, and it is a seam
    rather than a generalisation: the signaling reconciler applies these same
    writes and wants the *decision* — which rooms are behind their cursor —
    without issuing the request, because on that driver the fetch is the
    drain's job and happens one room at a time behind the transport lock.
    Calling ``_poll_single_conversation`` for it would build a coroutine
    nobody awaits. It defaults to ``None`` and is resolved at call time rather
    than in the signature, so a test that monkeypatches
    ``inbound._poll_single_conversation`` still reaches the real default.

    Writes only, and no await — this is the block that takes the write lock, and
    the whole point of the split is that nothing in it waits on a socket.

    **Every condition is re-read here rather than trusted from the plan.** The
    lock was free while Nextcloud answered, which is the fix, and that is
    exactly the window in which another writer can register the room or advance
    its cursor. `register_room` / `add_room_binding` / `add_room_member` are all
    `INSERT OR IGNORE` and need no help, and `set_talk_poll_state` no longer
    rewinds a cursor — but the re-read below is still required, and now for the
    opposite reason. The cursor seed is `latest_id - 1`, computed from the
    server's newest message, so it is *ahead* of a cursor another writer
    initialised from anywhere further back, and with the `MAX` guard in place
    it would carry the room past every message between the two. So the re-read
    decides **both** halves: the seed is written only when the cursor is still
    absent, and the room is polled from whatever the re-read found. Guarding
    the write alone leaves the poll starting at the seed, which skips that same
    range and then advances the stored cursor over it.
    """
    poll_tasks = []
    gated = 0
    open_one = open_poll if open_poll is not None else _poll_single_conversation

    for plan in plans:
        if plan.cursor_init_failed:
            continue

        # A binding may have appeared while the network fetch was in flight.
        plan.canonical = (
            db.resolve_room_token(conn, "talk", plan.token)
            or db._canonical_room_token(conn, plan.token, cross_surface=False)
        )
        existing_room = db.get_room(conn, plan.canonical)
        if existing_room is not None:
            # Backfill the registry title from Talk's displayName (migrated
            # rooms were folded in with NULL names; without this they'd show the
            # generic "Talk room" until their next message). Talk-origin only —
            # a web-origin (incl. promoted) room's user-set name wins.
            if existing_room.origin == "talk":
                if db.get_room_binding(conn, plan.canonical, "talk") is None:
                    # A room migrated with no binding row has nowhere to keep
                    # the last-seen name; ingest binds the same pair on every
                    # inbound. Seeded as the migration seeds Talk bindings.
                    db.add_room_binding(conn, plan.canonical, "talk", plan.token)
                    if existing_room.name:
                        db.record_external_room_name(
                            conn, plan.canonical, "talk", existing_room.name,
                        )
                db.observe_external_room_name(
                    conn, plan.canonical, "talk", plan.display_name,
                )
        elif plan.conv_type != 4 and plan.participants is not None:
            # Register the Talk room in the unified registry on first sight so
            # it surfaces in web chat even when no one has messaged the bot in
            # it yet — the task-keyed unified-rooms migration and the live
            # record_inbound path both miss a room the bot merely lurks in
            # (polled + history-cached, but never addressed): the #sysadmin
            # case. Seed membership from the human participants mapped to istota
            # users (bot excluded). A user who later hides the room is kept out
            # by their dismissal tombstone.
            #
            # `participants is not None` covers the room the read phase found
            # present and this one finds gone: nothing fetched a participant
            # list for it, and `_istota_members_for_conversation` iterates that
            # list for anything but a DM, so the alternative is a `TypeError`
            # out of the poll. It registers on the next cycle instead. Slightly
            # conservative for a DM, which reads its member off `conv['name']`
            # and would have registered — one cycle, against a second branch.
            member_ids = _istota_members_for_conversation(
                plan.conv, plan.participants, config,
            )
            room = db.register_bound_room(
                conn, member_ids[0], origin="talk", name=plan.display_name,
                surface="talk", surface_ref=plan.token,
            ) if member_ids else None
            if room is not None:
                plan.canonical = room.token
                db.observe_external_room_name(
                    conn, plan.canonical, "talk", plan.display_name,
                )
                # Founders, not joiners: the room is registered the first
                # time it is seen, so everyone on its roster now — guests
                # included — is who it was already written for.
                for uid in member_ids[1:]:
                    db.add_room_member(conn, plan.canonical, uid, acknowledged=True)
                if plan.participants:
                    _sync_talk_roster(
                        conn, config, plan.token, plan.participants, baseline=True,
                    )

        last_message_id = plan.last_message_id
        if plan.needs_cursor_init:
            if plan.latest_id:
                # Re-read, and use what it says — see this function's
                # docstring. The seed is `latest_id - 1`, which is behind the
                # newest message by construction so the next poll still returns
                # it (ISSUE-399 review), and which the message loop would never
                # write itself: it fires only for a message a poll returned, so
                # a room whose polls keep coming back empty never acquired a
                # cursor at all and bypassed the gate on every cycle for ever.
                #
                # Guarding only the *write* is not enough, and the difference is
                # lost messages rather than a tidier branch: `last_message_id`
                # is also where this room is polled from, so taking the seed
                # while another writer's cursor sits further back skips every
                # message between the two — and the results loop then advances
                # the stored cursor past them, since it writes the ids the poll
                # did return.
                existing = db.get_talk_poll_state(conn, plan.token)
                if existing is None:
                    last_message_id = plan.latest_id - 1
                    db.set_talk_poll_state(conn, plan.token, last_message_id)
                else:
                    last_message_id = existing
                logger.debug(
                    "First poll for room %s - starting from message %d",
                    plan.token, last_message_id,
                )
            else:
                last_message_id = 0
                logger.debug(
                    "First poll for room %s - no messages yet", plan.token,
                )

        if plan.needs_backfill and plan.backfill_msgs:
            db.upsert_talk_messages(conn, plan.token, plan.backfill_msgs)
            logger.info(
                "Backfilled %d messages for conversation %s",
                len(plan.backfill_msgs), plan.token,
            )

        # The gate: on an ordinary cycle, skip a room the room list says holds
        # nothing we have not already read. This is what stops the cycle opening
        # one long-poll per room around the clock — 97% of which were being
        # abandoned client-side having carried nothing (ISSUE-399). A full sweep
        # ignores it.
        if (
            not full_sweep
            and plan.known_cursor is not None
            and not _has_news(plan.conv, plan.known_cursor)
        ):
            gated += 1
            continue

        poll_tasks.append(
            open_one(
                client,
                plan.token,
                last_message_id,
                config.scheduler.talk_poll_timeout,
            )
        )

    return poll_tasks, gated


@dataclass(frozen=True)
class RoomContext:
    """What the results block needs about a room and the message does not carry.

    Two fields, both read out of the ``/api/v4/room`` listing, and both passed
    explicitly wherever they are needed rather than looked up with a default —
    see :func:`poll_one_conversation` for what a default costs.

    ``conv_type`` is ``None`` when the listing named no type. That reads
    through to ``_get_participants`` exactly as the poll path's
    ``conv_types.get(token)`` does: the participant list is fetched and the
    @mention gate applies. It is the safe direction. The unsafe value is
    ``1``, which is a DM and skips the gate entirely.
    """

    conv_type: int | None
    display_name: str | None


@dataclass
class RoomPass:
    """One reconciliation pass over the bot's Talk conversations.

    The room-registration half of a poll cycle, plus everything the signaling
    supervisor needs to decide its watcher set. Both drivers call
    :func:`reconcile_talk_rooms` and read this, which is what keeps
    ``resolve_room_token`` / ``register_room`` / ``rename_room`` /
    ``archive_orphaned_talk_rooms`` and the cursor-initialisation rule in one
    implementation rather than two.

    ``behind`` is the safety net, and it is a comparison rather than a sweep:
    the rooms whose ``lastMessage.id`` the listing put ahead of their stored
    cursor. On the poll path each entry is a live ``_poll_single_conversation``
    coroutine; on the signaling path ``open_poll`` makes it a
    ``(token, cursor)`` pair, because there the fetch is the drain's job.

    ``watchable`` is deliberately narrower than ``live_tokens``: a room whose
    cursor could not be initialised gets no watcher, because catch-up reads
    *forward from the cursor* and a NULL one means reading from zero, which
    ingests a room's recent history as new tasks.

    ``behind_cursor`` is narrower than ``behind``, and the two must not be
    confused — one is a work list and the other is a diagnostic. The gate
    un-gates a room for **two** reasons: because its `lastMessage.id` is ahead
    of its cursor, and because there is no cursor to compare against at all. A
    room in the second state stays there indefinitely — an empty group room
    acquires no cursor until somebody speaks — so counting it as "behind" would
    have `doctor` WARN for ever that "messages are arriving over the fallback
    fetch rather than over the event stream" on a deployment whose event stream
    is working perfectly. That number is the one thing that distinguishes a
    stream that is delivering from one the safety net is carrying, so a
    permanent false positive in it is worse than not having it. Both rooms
    still need fetching, so both are in ``behind``.
    """

    conversations: list[dict]
    conv_types: dict
    conv_names: dict
    context: dict[str, RoomContext]
    live_tokens: set[str]
    cursors: dict[str, int | None]
    watchable: set[str]
    behind: list
    behind_cursor: set[str]
    gated: int
    full_sweep: bool
    stale_listing: bool
    listing_failed: bool


def _empty_room_pass(*, listing_failed: bool) -> RoomPass:
    return RoomPass(
        conversations=[], conv_types={}, conv_names={}, context={},
        live_tokens=set(), cursors={}, watchable=set(), behind=[],
        behind_cursor=set(), gated=0,
        full_sweep=False, stale_listing=False, listing_failed=listing_failed,
    )


async def reconcile_talk_rooms(
    config: Config,
    *,
    client: TalkClient | None = None,
    full_sweep: bool | None = None,
    archive: bool | None = None,
    open_poll=None,
) -> RoomPass:
    """List the bot's conversations, register them, and say which are behind.

    The room half of a poll cycle, lifted out so the signaling supervisor and
    the poller run the same one. It is the whole of what used to sit between
    ``poll_talk_conversations``' guards and its ``asyncio.wait``: the listing
    with its cache and ISSUE-399's stale-list rule, the three phases of the
    room pass (ISSUE-406), the orphan archival, and the sweep stamp.

    **It takes no ``conn``, and that is the point rather than an omission.** A
    connection parameter puts the caller's SQLite transaction across the
    network phase, which is precisely what the ``_plan`` / ``_fetch`` /
    ``_apply`` split removed: under WAL the first write turns the transaction
    into a writer, and every await after it holds the write lock across a
    round trip. This opens its own scopes around the read and the write phase,
    both behind the transport lock, with nothing open while Nextcloud answers.

    ``full_sweep`` defaults to the module's own ``_last_full_sweep`` clock and
    stamps it, which is the poller's behaviour. A caller passing the flag
    explicitly — the supervisor, which runs on its own interval and must not
    move a clock the poller reads — neither consults nor stamps it. A stale
    listing still forces a sweep either way: a list the server did not just
    hand us says which rooms exist and nothing about what is new in them.

    ``archive`` defaults to ``full_sweep``, so the poller keeps archiving on
    the sweep alone; the supervisor passes ``True`` because its own interval
    *is* the sweep cadence. The non-empty-token-set guard is inside
    ``archive_orphaned_talk_rooms``' caller either way.
    """
    if not config.talk.enabled or not config.nextcloud.url:
        return _empty_room_pass(listing_failed=True)

    global _conversation_cache, _last_full_sweep

    if client is None:
        client = get_talk_client(config)

    now = time.monotonic()

    # A cycle is either gated or a full sweep. Gated, only a room whose
    # `lastMessage` is newer than our cursor is fetched; on a sweep every room
    # is, which is what bounds the cost of a gate that reads wrongly.
    stamp_sweep = full_sweep is None
    if stamp_sweep:
        sweep_interval = config.scheduler.talk_poll_full_sweep_interval
        full_sweep = (
            sweep_interval <= 0
            or _last_full_sweep is None
            or now - _last_full_sweep >= sweep_interval
        )

    # Get all conversations, using cache to avoid blocking every cycle.
    #
    # The gate reads `lastMessage` out of this payload, so on a gated cycle the
    # cache would be a stale gate: at a 60s TTL and a 10s poll interval six
    # consecutive cycles read one snapshot, and a message arriving just after a
    # refresh would be held for the rest of the minute — worse inbound latency
    # than the long-poll the gate replaces. So a gated cycle always refetches,
    # and the cache degrades to what it is still needed for: the last known
    # room list for a cycle where Nextcloud did not answer. One short request
    # per cycle against N held ones is the trade (ISSUE-399).
    cache_valid = (
        not _gate_enabled(config)
        and _conversation_cache is not None
        and now - _conversation_cache[1] < _CONVERSATION_CACHE_TTL
    )

    stale_listing = False
    if cache_valid:
        conversations = _conversation_cache[0]
    else:
        try:
            conversations = await client.list_conversations()
            _conversation_cache = (conversations, now)
        except Exception as e:
            if _conversation_cache is not None:
                logger.debug(
                    "list_conversations failed (%s: %s), using cached list (%d rooms)",
                    type(e).__name__, e, len(_conversation_cache[0]),
                )
                conversations = _conversation_cache[0]
                # A list the server did not just hand us says which rooms exist
                # and nothing about what is new in them. Its `lastMessage` is
                # frozen at the last successful fetch while the cursors keep
                # advancing from whatever the polls return, so once a cursor
                # reaches that frozen id the room gates shut on every cycle for
                # as long as the listing keeps failing — an outage that used to
                # cost nothing would instead cut inbound to one sweep per
                # `talk_poll_full_sweep_interval`. So a stale list ungates the
                # cycle rather than gating it (ISSUE-399 review).
                full_sweep = True
                stale_listing = True
            else:
                logger.warning("Error listing Talk conversations: %s: %s", type(e).__name__, e)
                return _empty_room_pass(listing_failed=True)

    # Build list of conversations to poll and initialize new ones.
    #
    # Three phases, and the split is the fix rather than a tidy-up (ISSUE-406).
    # This used to be one `db.get_db` block that read the registry, wrote to it,
    # awaited Nextcloud and wrote again. `db.get_db` commits at the end of the
    # `with` and SQLite's deferred transaction becomes a *writer* at the first
    # write, so every await after that first write was a WAL write lock held
    # across a round trip — and every other writer in the daemon queued behind
    # it, each for up to `db.get_db`'s 30s wait. Readers were unaffected, which
    # is why it went unseen.
    #
    # It also recurred rather than being first-encounter work: a group room
    # nobody has written in fails both the cursor guard and the history-cache
    # guard on every cycle for ever, and paid two round trips each time.
    #
    # So: read what the registry says, close, ask Nextcloud, reopen to write.
    # The results block cannot be split this way — see the atomicity note in
    # `poll_talk_conversations` — and keeps its instrumented awaits.
    conv_types: dict[str, int] = {}  # token -> conversation type
    conv_names: dict[str, str] = {}  # token -> display name (lazy room registration)

    async with talk_db(config.db_path) as conn:
        plans = _plan_room_pass(conn, config, conversations, conv_types, conv_names)

    await _fetch_room_pass(client, config, plans)
    archive_pass = full_sweep if archive is None else archive
    rosters_asked = {} if stale_listing else (
        await _refresh_delivery_rosters(config, client, plans, due=bool(archive_pass))
    )

    async with contextlib.AsyncExitStack() as stack:
        # Instrumentation outermost, then the transport lock, then the
        # connection. `_TxnHold` counts the wait for the lock as part of what
        # it reports, deliberately — the wait is the cost another writer pays —
        # and the connection is opened last so the write lock is held for no
        # longer than the transaction itself.
        stack.enter_context(_timed_poll_txn("rooms"))
        await stack.enter_async_context(loop_db_lock())
        conn = stack.enter_context(
            db.get_db(config.db_path, busy_timeout_ms=DB_BUSY_TIMEOUT_MS),
        )
        behind, gated = _apply_room_pass(
            conn, config, client, plans,
            full_sweep=full_sweep, open_poll=open_poll,
        )
        _apply_delivery_rosters(conn, config, rosters_asked)

        # Read back rather than reconstructed from the plans: `_apply_room_pass`
        # re-reads a cursor another writer may have initialised since the plan
        # and polls from *that*, so the plan's own idea of the cursor is not
        # what the room is now filed under. This is the value the watcher set
        # is decided from, so it has to be the stored one.
        cursors = {
            plan.token: db.get_talk_poll_state(conn, plan.token)
            for plan in plans if not plan.cursor_init_failed
        }

        # Reconcile the unified registry against Nextcloud: a Talk room the bot
        # is no longer in (deleted in NC, or bot removed) drops out of the
        # conversation list, so archive its registry row — otherwise it keeps
        # surfacing in the web room list forever. `conversations` is the bot's
        # *complete* room list; only reconcile when it's non-empty so a transient
        # empty/failed fetch can't mass-archive every room.
        #
        # Only on a full sweep for the poller. Gating made a quiet cycle return
        # without awaiting anything, so cycles now come round roughly every
        # `talk_poll_interval` instead of every `talk_poll_timeout +
        # talk_poll_interval` — and this is a mass-archive whose only guard is
        # that the token set is non-empty, so a listing that came back
        # truncated for any reason archives every room missing from it. Room
        # membership changes on a human timescale and does not need re-deciding
        # every ten seconds; running it on the sweep keeps the number of draws
        # against that guard where it was (ISSUE-399 review). The supervisor's
        # own interval is that cadence, so it asks for it directly.
        live_talk_tokens = {
            c.get("token") for c in conversations if c.get("token")
        }
        if archive_pass and live_talk_tokens:
            n = db.archive_orphaned_talk_rooms(conn, live_talk_tokens)
            if n:
                logger.info("Archived %d Talk room(s) no longer in Nextcloud", n)

    # Stamped here rather than beside the decision above, so the timestamp
    # records a sweep that happened. Stamped early, a cycle that died on the
    # listing fetch or anywhere in the room loop still spent the credit, and
    # the next sweep was deferred a full interval — which matters because the
    # sweep is the gate's only safety net (ISSUE-399 review).
    if stamp_sweep and full_sweep:
        _last_full_sweep = now

    if gated or full_sweep:
        logger.debug(
            "Talk poll: %d room(s) polled, %d held by the lastMessage gate%s",
            len(behind), gated, " (full sweep)" if full_sweep else "",
        )

    context = {
        plan.token: RoomContext(
            conv_type=plan.conv_type, display_name=plan.display_name,
        )
        for plan in plans
    }
    # The gate's own question, asked again and only where it can be answered.
    # `_has_news` is cheap and pure — it reads the listing entry the pass
    # already holds — so this costs nothing and is not a second source of
    # truth: a room with no `known_cursor` has nothing to be behind, whatever
    # the gate did with it.
    behind_cursor = {
        plan.token for plan in plans
        if not plan.cursor_init_failed
        and plan.known_cursor is not None
        and _has_news(plan.conv, plan.known_cursor)
    }
    return RoomPass(
        conversations=conversations,
        conv_types=conv_types,
        conv_names=conv_names,
        context=context,
        live_tokens=live_talk_tokens,
        cursors=cursors,
        watchable={t for t, c in cursors.items() if c is not None},
        behind=behind,
        behind_cursor=behind_cursor,
        gated=gated,
        full_sweep=bool(full_sweep),
        stale_listing=stale_listing,
        listing_failed=False,
    )


async def poll_one_conversation(
    config: Config,
    conversation_token: str,
    *,
    conv_type: int | None,
    display_name: str | None,
    client: TalkClient | None = None,
) -> list[int]:
    """Fetch one room and run the results transaction for it alone.

    The signaling trigger path: a watcher decoded a chat event, the drain hands
    the token here, and everything below is the poller's own code — the same
    ``_poll_single_conversation`` and the same results block, so the cursor
    contract, the filter chain, the confirmation handling and the atomicity
    guarantee are untouched.

    **The room context is required and has no default anywhere on this path.**
    The results block reads ``conv_types.get(token, 1)``, and 1 is a DM:
    ``_get_participants`` returns ``[]`` for type 1, ``_reads_as_group`` is then
    False, and every message is treated as addressed. A
    ``poll_one_conversation(config, token)`` with no listing would take that
    default and answer **every** message in every group room the bot sits in,
    from any configured user, with no @mention required — and would also record
    the task as a direct conversation and pass a null channel name. So the supervisor holds a token → context map built
    from the same ``list_conversations`` payload it builds the watcher set
    from, which gives the invariant that makes this safe: a watcher exists only
    because that listing named its room, so a watcher always has context. A
    drain that cannot find context does not guess — it counts and returns, and
    the reconciliation pass fetches the room with context in hand.

    ``None`` for either field is not a default: it is what the listing said,
    and it reads through exactly as the poll path's ``.get(token)`` does.

    **A room with no stored cursor is fetched from zero, and that is the
    poller's behaviour rather than a hazard here.** The two rooms that reach
    this with a NULL cursor are a DM on first sight — where the history fetch
    is the point, since a DM is initiated by messaging the bot — and a room
    with no messages at all. A group room with history and no cursor cannot:
    ``_apply_room_pass`` either seeds its cursor or marks it
    ``cursor_init_failed`` and drops it from the pass entirely.

    ``client`` defaults to the pooled one, and exists for the same reason
    :func:`reconcile_talk_rooms` takes it: the supervisor resolves the client
    once for its whole lifetime rather than per fetch, and a caller on a loop
    that is not the runtime's must be able to hand in its own — ``
    get_talk_client`` refuses that caller outright, since the pool binds to
    whichever loop issued the first request.

    **Two things it deliberately does not borrow from the poll path**, both
    found in review, and both of which would have made the design's headline
    claim false while every test stayed green.

    ``timeout=0``, not ``scheduler.talk_poll_timeout``. The trigger path fetches
    because a message already exists, so nothing needs to be waited for — but
    the coalescing rule makes the *second* fetch of a burst the normal case,
    and that one reads from a cursor the first fetch just advanced past every
    message. With the poller's 30-second timeout Nextcloud holds it for the
    full 30, on the one drain task every other dirty room queues behind, so the
    push path would degrade to worse-than-poll latency under exactly the
    traffic it exists for — and would reintroduce a held request per burst,
    against "no held request remains anywhere in the steady state".

    And a client read directly rather than through
    ``_poll_single_conversation``, which catches every exception and returns
    ``(token, [])``. That is right for the poll path, where the cycle carries
    on and the room is re-polled ten seconds later. Here it is the failure the
    drain's whole error contract is written against: a read timeout would
    arrive as a clean empty result, the drain would count a success, clear the
    dirty bit and strand the room until the next reconciliation — with nothing
    anywhere saying so, because the socket is fine. The fetch raises, the drain
    preserves the dirty bit, and the failure is counted.

    **Paged from a stored cursor with ``fetch_messages_since``, not one
    ``poll_messages`` call** (ISSUE-1066). ``poll_messages`` stops at 50, and
    under ``payload_direct`` the forced fetch after a failed catch-up or a
    failed drain is what reads a gap: a truncated read leaves the rest above
    the cursor, the next relayed payload moves the cursor past it, and the
    reconciliation then reads the room as caught up. Every page asks the
    server for ``timeout=0``. A NULL cursor keeps the history read above.
    """
    if client is None:
        client = get_talk_client(config)

    async with talk_db(config.db_path) as conn:
        cursor = db.get_talk_poll_state(conn, conversation_token)

    if cursor is None:
        messages = await client.poll_messages(
            conversation_token, last_known_message_id=0, timeout=0,
        )
    else:
        messages = await client.fetch_messages_since(
            conversation_token, since_id=cursor,
            timeout=_DRAIN_FETCH_TIMEOUT_SECONDS,
        )
    if not messages:
        return []

    return await _process_poll_results(
        config, client, [(conversation_token, messages)],
        {conversation_token: conv_type},
        {conversation_token: display_name} if display_name else {},
    )


async def ingest_relayed_comments(
    config: Config,
    conversation_token: str,
    comments: list[dict],
    *,
    conv_type: int | None,
    display_name: str | None,
    client: TalkClient | None = None,
) -> list[int]:
    """The relayed payload, into the same transaction the fetch path uses.

    ``payload_direct``. The signaling server forwards the comment Talk
    serialised, so a room whose every event carried one needs no ``GET /chat``
    at all — this is the last request the design removes. It is deliberately
    the last thing built, because it is the only part that can be wrong about
    message *content* rather than about timing: everything above it refetches,
    so a bug there is a latency bug.

    **A relayed comment is the same dict the fetch path reads.** Both sides
    call ``$message->toArray()``; measured field-for-field identical on
    Nextcloud 34 / Talk 24.0.4 across four shapes (plain, @mention with
    ``messageParameters``, a reply with a ``parent``, and one the bot posted),
    each against the OCS message read both as the bot and as the human. The
    relay carries exactly one key OCS does not put in the body,
    ``lastCommonRead``, which the chat endpoint returns as a response header;
    nothing here reads it. So this hands the comments to
    ``_process_poll_results`` unchanged rather than translating them, and the
    filter chain, the confirmation handling, the cursor advance and the
    atomicity guarantee are the fetch path's own.

    **Two things it does that the fetch path gets for free**, and both are
    corrections rather than polish:

    ``id > cursor``, applied here. On the fetch path the cursor is an argument
    to the *server*, so a message already processed is never returned. Here the
    payload arrived unasked, and a comment the watcher queued moments before a
    reconnect has already been ingested by ``catch_up_conversation`` reading
    forward from the same cursor. ``ingest_message`` dedups on the Talk message
    id, but ``dispatch_command``, ``handle_confirmation_reply`` with its ack
    post, and ``confirmations.cancel_for_conversation`` do not — so without
    this filter a reconnect landing mid-burst re-runs a command, re-posts an
    acknowledgement and re-cancels a confirmation. The read is safe against the
    obvious race because the caller holds the room's in-flight flag, which is
    what ``catch_up`` defers to and what the drain takes: inside that window
    nothing else advances this room's cursor, and the poll loop is not running
    at all when signaling is enabled.

    Sorted by id. ``_process_poll_results`` walks messages in order and
    advances the cursor as it goes, and a batch here is accumulated across
    several events rather than returned by one call, so arrival order is the
    only thing that would otherwise carry it.

    A comment with no usable id is dropped rather than guessed at: the id is
    what the cursor, the dedup and the ordering are all keyed on.
    """
    if not comments:
        return []
    if client is None:
        client = get_talk_client(config)

    async with talk_db(config.db_path) as conn:
        cursor = db.get_talk_poll_state(conn, conversation_token)

    floor = cursor if isinstance(cursor, int) else 0
    fresh = []
    for comment in comments:
        message_id = comment.get("id")
        if not isinstance(message_id, int) or isinstance(message_id, bool):
            continue
        if message_id > floor:
            fresh.append((message_id, comment))
    if not fresh:
        return []
    fresh.sort(key=lambda pair: pair[0])

    return await _process_poll_results(
        config, client, [(conversation_token, [c for _id, c in fresh])],
        {conversation_token: conv_type},
        {conversation_token: display_name} if display_name else {},
    )


async def catch_up_conversation(
    config: Config,
    conversation_token: str,
    *,
    conv_type: int | None,
    display_name: str | None,
    client: TalkClient | None = None,
) -> list[int]:
    """Read one room forward from its cursor. Runs on every join and reconnect.

    **``fetch_messages_since``, never ``poll_messages``**, and the difference
    is not cosmetic. ``poll_messages`` sends ``timeout=talk_poll_timeout``,
    which Nextcloud holds for 30 seconds on a quiet room — and the ingress in
    front of the signaling server drops every connection hourly regardless of
    traffic, so N watchers reconnect at once, 24 times a day. With
    ``poll_messages`` this path would reissue exactly the synchronised burst of
    held requests the design exists to remove. It also caps at 50 messages
    silently, so a gap longer than that would be truncated with the cursor
    advanced past what was never read, and it is not documented oldest-first,
    which the results loop requires.

    **A room with no cursor gets no catch-up**, because reading forward from a
    NULL cursor means reading from zero, which ingests a room's recent history
    as new tasks. It is not reachable — the supervisor starts no watcher for
    such a room — so this logs rather than fetching, and the room is left to
    the reconciliation pass.

    ``client`` defaults to the pooled one; see :func:`poll_one_conversation`.
    """
    if client is None:
        client = get_talk_client(config)

    async with talk_db(config.db_path) as conn:
        cursor = db.get_talk_poll_state(conn, conversation_token)

    if cursor is None:
        logger.error(
            "Talk catch-up for %s has no cursor to read forward from; "
            "skipping rather than reading from zero",
            conversation_token,
        )
        return []

    messages = await client.fetch_messages_since(
        conversation_token, since_id=cursor,
    )
    if not messages:
        return []

    return await _process_poll_results(
        config, client, [(conversation_token, messages)],
        {conversation_token: conv_type},
        {conversation_token: display_name} if display_name else {},
    )


async def poll_talk_conversations(config: Config) -> list[int]:
    """
    Poll all Talk conversations concurrently for new messages and create tasks.

    This is the Talk transport's inbound body (``TalkTransport.poll`` delegates
    here). It owns every Talk-protocol-specific step — conversation listing +
    cache, per-room long-poll, system/own/unknown-user filtering, the @mention
    test that keeps an unmentioned group turn to a recorded row,
    ``!model`` prefix parsing, ``!command`` dispatch, confirmation-reply
    handling, the per-channel active-task gate, attachment extraction, and
    cancelling superseded confirmations.

    Task creation (via ``ingest_message``) happens in the **same** ``db.get_db``
    transaction as ``set_talk_poll_state`` / ``cancel_pending_confirmations`` /
    ``!command`` dispatch, so a ``create_task`` failure rolls the whole batch
    back and the messages are re-polled next cycle rather than silently lost
    (the poll-cursor advance is never committed without the task). This is why
    Talk — like email — self-creates inside ``poll`` rather than handing
    un-ingested ``IncomingMessage``s back to a driver across a transaction
    boundary.

    Uses asyncio.wait() with a timeout so fast rooms are processed immediately
    without waiting for slow (quiet) rooms to finish their long-poll.

    Returns the list of created task IDs.
    """
    if not config.talk.enabled:
        return []

    if not config.nextcloud.url:
        return []

    client = get_talk_client(config)

    room_pass = await reconcile_talk_rooms(config, client=client)
    if room_pass.listing_failed:
        return []

    poll_tasks = room_pass.behind
    if not poll_tasks:
        return []

    # Poll all conversations concurrently using long-poll for responsiveness.
    # FIRST_COMPLETED preserves instant detection (server responds immediately
    # when a message arrives) while not blocking on quiet rooms.  Once any room
    # responds, give remaining rooms a brief grace period then move on.
    #
    # The gate has to outlast the server's own long-poll rather than equal it.
    # `talk_poll_timeout` is sent to Nextcloud as the `timeout` parameter, so it
    # is how long the *server* holds the request; the answer to a request held
    # for N seconds cannot arrive before N seconds have passed. A gate of
    # exactly N therefore expires just as every room is about to reply, and
    # since only `done` is read below, their messages are dropped and refetched
    # a poll interval later. `talk_poll_wait` is the slack, the same allowance
    # already used for stragglers (ISSUE-399: a deployment set the timeout to 1
    # to stop holding a PHP worker per room, at which point the skew was the
    # whole window and every cycle opened a full round of connections and
    # abandoned them).
    gate = config.scheduler.talk_poll_timeout + config.scheduler.talk_poll_wait
    tasks = [asyncio.create_task(t) for t in poll_tasks]
    done, pending = await asyncio.wait(
        tasks,
        timeout=gate,
        return_when=asyncio.FIRST_COMPLETED,
    )

    # If a room responded and others are still long-polling, give them a
    # short window to return before cancelling (covers near-simultaneous msgs)
    if done and pending:
        more_done, pending = await asyncio.wait(
            pending, timeout=config.scheduler.talk_poll_wait,
        )
        done |= more_done

    for t in pending:
        t.cancel()
    # Suppress CancelledError from cancelled tasks
    await asyncio.gather(*pending, return_exceptions=True)
    results = [t.result() for t in done]

    return await _process_poll_results(
        config, client, results, room_pass.conv_types, room_pass.conv_names,
    )


def _is_own_post(msg: dict, config: Config) -> bool:
    """The bot's own message, or one with no author at all.

    Never recorded: every post of ours is already in the transcript as the
    assistant row it was delivered from, so recording its echo would store the
    answer a second time as a user turn.
    """
    actor_id = msg.get("actorId", "")
    return not actor_id or actor_id.casefold() == config.talk.bot_username.casefold()


def _veto_verb(msg: dict, config: Config) -> str | None:
    """``off``/``on`` for a person's ``!<bot> off|on`` (multiplayer D8), else None.

    Never for a system message, the bot's own post or a web-mirror echo: those
    are nobody's veto, and the room's handling of them must not change.
    """
    if msg.get("messageType", "") == "system" or _is_own_post(msg, config):
        return None
    reference_id = msg.get("referenceId") or ""
    if isinstance(reference_id, str) and reference_id.startswith(WEBMIRROR_REF_PREFIX):
        return None
    content = clean_message_content(msg, bot_username=config.talk.bot_username)
    return room_veto.parse_command(content, config.bot_name)


def _talk_ref(actor_type: str, actor_id: str) -> str:
    """A Talk actor as a participant ref: the bare id for a Nextcloud user,
    ``<actorType>/<id>`` for anything else, since ids are unique per type only.
    A missing type reads as a user, as `_istota_members_for_conversation` has it.
    """
    actor_type = actor_type or "users"
    return actor_id if actor_type == "users" else f"{actor_type}/{actor_id}"


def _talk_author(
    actor_type: str, actor_id: str, display_name: str | None, config: Config,
) -> ParticipantRef:
    """A Talk actor as a participant. Only a ``users`` actor in ``config.users``
    resolves to an istota user; a guest, a federated or bridged sender, a
    Nextcloud user istota does not serve, and a bot all carry no user id."""
    actor_type = actor_type or "users"
    user_id = config.resolve_user_id(actor_id) if actor_type == "users" else None
    return ParticipantRef(
        surface="talk", surface_ref=_talk_ref(actor_type, actor_id),
        user_id=user_id, display_name=display_name or None,
        is_bot=actor_type == "bots",
    )


def _message_author(msg: dict, config: Config) -> ParticipantRef:
    """`_talk_author` for a chat message, whose type field is never defaulted:
    a message with no ``actorType`` is not a configured user's."""
    return _talk_author(
        msg.get("actorType") or "unknown", msg.get("actorId", ""),
        msg.get("actorDisplayName"), config,
    )


def _add_unlisted_author(
    conversation_token: str, roster: list[dict], msg: dict, author: ParticipantRef,
) -> list[dict]:
    """`roster` with the author of `msg` on it, in the cache too.

    Somebody who entered by the link is announced by nothing, so a cached
    roster lacks them until it is read again. A request already out may lack
    them as well, and is not to be cached. A bot is on no roster, and an empty
    one stays empty: it is a failed read.
    """
    if author.is_bot:
        return roster
    for entry in roster:
        if _talk_ref(entry.get("actorType") or "users",
                     entry.get("actorId") or "") == author.surface_ref:
            return roster
    _roster_changed_at[conversation_token] = time.monotonic()
    if not roster:
        return roster
    roster = [*roster, {
        "actorType": msg.get("actorType") or "unknown",
        "actorId": msg.get("actorId", ""),
        "displayName": msg.get("actorDisplayName"),
    }]
    cached = _participant_cache.get(conversation_token)
    if cached is not None:
        _participant_cache[conversation_token] = (roster, cached[1])
    return roster


def _drop_departed_talk_members(
    conn, room_token: str, present: list[str], present_users: set[str],
) -> None:
    """Take out of the room anyone the Talk roster had and no longer has (#1058).

    A user with Talk history here who is on this roster by no ref and as no
    user loses membership and handle, as a member who leaves a WhatsApp group
    does, whether they left now, before this was fixed, or after hiding the
    room. A web member never on the roster has no Talk row and stays, and a
    group-owned room's membership follows its group.
    """
    if db.is_group_owned_room(db.get_room(conn, room_token)):
        return
    refs_by_user: dict[str, set[str]] = {}
    for row in conn.execute(
        "SELECT user_id, surface_ref FROM room_participants WHERE room_token = ? "
        "AND surface = 'talk' AND user_id IS NOT NULL",
        (room_token,),
    ):
        refs_by_user.setdefault(row["user_id"], set()).add(row["surface_ref"])
    still_here = set(present)
    for user_id, refs in refs_by_user.items():
        if user_id in present_users or refs & still_here:
            continue
        held = conn.execute(
            "SELECT 1 FROM room_members WHERE room_token = ? AND user_id = ? "
            "UNION ALL SELECT 1 FROM web_chat_rooms WHERE user_id = ? AND token = ? LIMIT 1",
            (room_token, user_id, user_id, room_token),
        ).fetchone()
        if held:
            db.drop_web_room_member(conn, room_token, user_id)


def _sync_talk_roster(
    conn, config: Config, conversation_token: str, roster: list[dict],
    *, baseline: bool = False, current: bool = False,
) -> None:
    """Record a group room's live roster as its Talk participants.

    Everyone on the roster is upserted as present, classified as any author
    would be. Called only with a roster that was actually fetched: an empty
    list means the fetch failed or the room is a DM, never that everyone left.
    The bot itself is not recorded, nor is a Nextcloud group or team (`_people`);
    a row from when one was ends like that of anybody else the roster lacks.

    Anybody new on a roster is recorded as a join (`db.note_audience_join`).
    `current` says the roster holds everybody known to have come since it was
    requested. Only then is every Talk participant it lacks marked as having
    left, which is what keeps `db.room_is_shared` about who is here now rather
    than who ever spoke. Talk announces nobody who enters by the link, so a
    cached roster without them must not end their presence (#1547).

    `baseline` records the roster as the room's founders instead, which is what
    registering a Talk room on first sight passes. A room that already existed
    when epochs shipped has its first roster taken as its baseline too
    (`audience_baseline_pending`): nothing recorded anybody joining it before
    then.
    """
    room_token = (
        db.resolve_room_token(conn, "talk", conversation_token)
        or db._canonical_room_token(conn, conversation_token, cross_surface=False)
    )
    if db.get_room(conn, room_token) is None:
        return
    baseline = baseline or db.audience_baseline_pending(conn, room_token, "talk")
    present: list[str] = []
    present_users: set[str] = set()
    for entry in _people(roster):
        actor_id = entry.get("actorId") or ""
        if not actor_id or actor_id.casefold() == config.talk.bot_username.casefold():
            continue
        ref = _talk_author(
            entry.get("actorType") or "users", actor_id, entry.get("displayName"),
            config,
        )
        db.upsert_room_participant(
            conn, room_token=room_token, surface="talk",
            surface_ref=ref.surface_ref,
            kind=classify_participant(conn, config, room_token, ref),
            user_id=ref.user_id, display_name=ref.display_name,
            acknowledged=baseline,
        )
        present.append(ref.surface_ref)
        if ref.user_id:
            present_users.add(ref.user_id)
    if current:
        db.clear_roster_unknown(conn, room_token, "talk")
    if baseline:
        db.mark_audience_baseline(conn, room_token, "talk")
    if current:
        db.sync_room_roster(
            conn, room_token=room_token, surface="talk", present=present,
        )
        _drop_departed_talk_members(conn, room_token, present, present_users)


#: How many classifier calls one batch runs at once.
_CLASSIFY_AHEAD_CONCURRENCY = 4
#: Slack on the pass's deadline beyond the per-call timeouts; the CLI path's
#: retry budget and process start can run a little past its own timeout.
_CLASSIFY_AHEAD_GRACE_SECONDS = 5.0


async def _classify_batch_ahead(
    config: Config,
    client: TalkClient,
    results: list[tuple[str, list[dict]]],
    conv_types: dict,
    unread: frozenset[str] = frozenset(),
) -> dict[tuple[str, int], "speech_gate.GateDecision"]:
    """The speech gate's classifier answers for a batch, keyed ``(token, id)``.

    Runs before ``_process_poll_results`` opens its transaction, so no model
    call holds the write lock. Empty for a conversation whose room is not on
    the classifier, by its own ``speech_mode`` or the deployment's. Only an unmentioned istota user's turn can reach the
    classifier rung, so only those are submitted, and `classify_ahead` drops
    the ones in a room holding one human; each sees the turns ahead of it in
    the batch, guests' included, which are not stored yet. A turn this pass did not answer is
    decided in the transaction without one, which fails closed. ``unread`` names
    the conversations whose roster was just asked for and not answered.

    The calls run concurrently, a few at a time, under one deadline for the
    whole pass: each window depends on the text of earlier turns and not on
    their decisions, and the batch — every room in it, mentioned turns
    included — waits on this pass. A call still running at the deadline is
    abandoned and its turn fails closed.

    This pass reads the same filters the results loop applies but acts on
    none of them; the loop still decides what happens to every message.
    """
    # Per conversation, not the deployment's mode alone: a room can opt in on
    # its own (ISSUE-640), and one opted out needs no roster fetch.
    on = await asyncio.to_thread(
        classifier_refs, config, "talk", [token for token, _m in results],
        busy_timeout_ms=DB_BUSY_TIMEOUT_MS,
    )
    if not on:
        return {}
    jobs: list[tuple[tuple[str, int], dict]] = []
    for conversation_token, messages in results:
        if conversation_token not in on:
            continue
        earlier: list[tuple[str, str]] = []
        participants: list[dict] | None = [] if conversation_token in unread else None
        for msg in messages:
            if msg.get("messageType", "") == "system":
                continue
            reference_id = msg.get("referenceId") or ""
            if isinstance(reference_id, str) and reference_id.startswith(
                WEBMIRROR_REF_PREFIX
            ):
                continue
            if _is_own_post(msg, config):
                continue
            if _veto_verb(msg, config) == room_veto.OFF:
                # Nothing after a `!<bot> off` reaches a classifier (D12);
                # the results loop applies the veto and drops what follows.
                break
            content = clean_message_content(
                msg, bot_username=config.talk.bot_username,
            ).strip()
            if not content and not extract_attachments(msg):
                continue
            text = content or "Process the attached file(s)"
            author = _message_author(msg, config)
            if author.user_id is None:
                # A guest's or a bot's turn is never classified (it cannot
                # speak), but it is part of the conversation the window shows.
                earlier.append((guest_label(author), text))
                continue
            actor_id = author.user_id
            message_id = msg.get("id")
            if message_id and not is_bot_mentioned(msg, config.talk.bot_username):
                if participants is None:
                    participants = await _get_participants(
                        client, conversation_token,
                        conv_types.get(conversation_token, 1),
                    )
                # Asked whatever the roster says: `classify_ahead` reads the
                # same multi-human predicate the gate does and answers None for
                # a room holding one human.
                jobs.append(((conversation_token, message_id), dict(
                    surface="talk", surface_ref=conversation_token,
                    user_id=actor_id, text=text,
                    is_group_chat=_reads_as_group(
                        participants, conv_types.get(conversation_token, 1),
                    ),
                    addressed_to_bot=False, source_type="talk",
                    earlier=tuple(earlier),
                    replied_to_bot=replies_to_bot(msg, config.talk.bot_username),
                )))
            earlier.append((actor_id, text))
    return await _run_ahead(
        jobs, lambda kwargs: classify_ahead(config, **kwargs),
        per_call_seconds=float(config.speech_gate.timeout_seconds),
        what="speech gate",
    )


async def _run_ahead(jobs: list, call, *, per_call_seconds: float, what: str) -> dict:
    """``call(kwargs)`` for each ``(key, kwargs)`` job, in threads, keyed by
    ``key``; a None answer, a raise or a call past the deadline is left out.

    A few at a time, under one deadline for the whole pass: every room in
    the batch waits on it. A call still running at the deadline is abandoned.
    """
    if not jobs:
        return {}
    limit = asyncio.Semaphore(_CLASSIFY_AHEAD_CONCURRENCY)

    async def _one(kwargs: dict):
        async with limit:
            return await asyncio.to_thread(call, kwargs)

    tasks = {key: asyncio.ensure_future(_one(kwargs)) for key, kwargs in jobs}
    rounds = -(-len(jobs) // _CLASSIFY_AHEAD_CONCURRENCY)
    deadline = per_call_seconds * rounds + _CLASSIFY_AHEAD_GRACE_SECONDS
    _done, pending = await asyncio.wait(tasks.values(), timeout=deadline)
    for task in pending:
        task.cancel()
    if pending:
        logger.warning(
            "%s: %d of %d classifications missed the batch deadline",
            what, len(pending), len(jobs),
        )
    answers: dict = {}
    for key, task in tasks.items():
        if task.done() and not task.cancelled() and task.exception() is None:
            answer = task.result()
            if answer is not None:
                answers[key] = answer
    return answers


async def _classify_replies_ahead(
    config: Config,
    results: list[tuple[str, list[dict]]],
) -> dict[tuple[str, int], tuple]:
    """The reply classifier's ``(offers, verdict)`` for a batch, keyed ``(token, id)``.

    Runs before ``_process_poll_results`` opens its transaction, beside
    ``_classify_batch_ahead`` and for the same reason. Only a conversation's
    first human message in the batch is asked about: the ones after it are
    not stored yet, so neither a draft's notice nor a parked question can be
    seen to be no longer the last thing before them. That message is
    submitted only when an istota user wrote it, it has text, it is no
    ``!command`` and carries no file (an answer would drop the file).
    `rooms.offers.classify_ahead` decides the rest: the setting, an open offer
    this message's Talk id comes after, or a reply to a question's own post.
    ``handle_offer_reply`` re-checks the offer in the transaction.
    """
    from istota.rooms import offers as reply_offers

    if not config.email.draft_reply_answers:
        return {}
    jobs: list[tuple[tuple[str, int], dict]] = []
    for conversation_token, messages in results:
        for msg in messages:
            if msg.get("messageType", "") == "system":
                continue
            reference_id = msg.get("referenceId") or ""
            if isinstance(reference_id, str) and reference_id.startswith(
                WEBMIRROR_REF_PREFIX
            ):
                # Stored from web already, where `open_offer` sees it.
                continue
            if _is_own_post(msg, config):
                continue
            author = _message_author(msg, config)
            message_id = msg.get("id")
            content = clean_message_content(
                msg, bot_username=config.talk.bot_username,
            ).strip()
            parent = msg.get("parent")
            reply_to = (parent["id"] if isinstance(parent, dict) and parent.get("id")
                        and not parent.get("deleted") else None)
            if (author.user_id is not None and message_id and content
                    and not content.startswith("!") and not extract_attachments(msg)):
                jobs.append(((conversation_token, message_id), dict(
                    user_id=author.user_id, room_ref=conversation_token, text=content,
                    reply_ref=message_id, reply_to_ref=reply_to,
                )))
            break
    try:
        return await _run_ahead(
            jobs,
            lambda kwargs: reply_offers.classify_ahead(
                config, surface="talk", busy_timeout_ms=DB_BUSY_TIMEOUT_MS, **kwargs,
            ),
            per_call_seconds=float(config.email.draft_reply_timeout_seconds),
            what="replies to held answers",
        )
    except Exception as e:  # noqa: BLE001 — an unclassified reply is a task
        logger.warning("replies to held answers: the pre-pass failed (%s)",
                       type(e).__name__)
        return {}


async def _process_poll_results(
    config: Config,
    client: TalkClient,
    results: list[tuple[str, list[dict]]],
    conv_types: dict,
    conv_names: dict,
) -> list[int]:
    """The filter chain, the cursor advance and task creation, in one transaction.

    Extracted so the poller and the signaling drain run the same one, byte for
    byte. Both callers hand it ``(token, messages)`` pairs and the room context
    the listing gave them; nothing here knows which driver produced the fetch.

    The atomicity contract is ``poll_talk_conversations``' and is unchanged:
    ``ingest_message`` runs in the same ``db.get_db`` transaction as
    ``set_talk_poll_state``, so a ``create_task`` failure rolls the whole batch
    back and **propagates** — unlike ``_poll_single_conversation``, which
    swallows fetch errors. A drain calling this owes the raise a ``finally``.
    """
    created: list[int] = []
    # Acks whose task was created held, `(token, talk id, task id, message
    # id, ack type)`; reacted to once the transaction below has committed
    # (ISSUE-655).
    held_acks: list[tuple[str, int, int, int | None, str | None]] = []
    # Before the transaction opens: a classifier call under it would hold the
    # WAL write lock for the whole model call.
    #
    # The rosters first, so the classifier and every turn below read the same
    # people, a turn sent before the join in this batch included: its answer
    # is posted after it.
    changed = await _read_changed_rosters(client, results, conv_types)
    unread = frozenset(token for token, roster in changed.items() if roster is None)
    ahead = await _classify_batch_ahead(config, client, results, conv_types, unread)
    offer_replies = await _classify_replies_ahead(config, results)

    async with contextlib.AsyncExitStack() as stack:
        # Same order as the room pass above, and the same reason. This is the
        # block the transport lock exists for: it writes before it awaits, so
        # the WAL write lock is held across every one of the five Nextcloud
        # round trips below, and a second writing coroutine scheduled into one
        # of those awaits would block the loop thread this one has to resume on.
        hold = stack.enter_context(_timed_poll_txn("results"))
        await stack.enter_async_context(loop_db_lock())
        conn = stack.enter_context(
            db.get_db(config.db_path, busy_timeout_ms=DB_BUSY_TIMEOUT_MS),
        )
        # One roster sync per room per batch; the roster is cached anyway.
        synced_rosters: set[str] = set()
        applied: dict[str, float] = {}
        for conversation_token, messages in results:
            if not messages:
                continue

            if conversation_token in changed:
                _apply_changed_roster(
                    conn, config, conversation_token, changed[conversation_token],
                )
                if conversation_token not in unread:
                    synced_rosters.add(conversation_token)

            # Process messages in order (oldest first)
            for msg in messages:
                message_id = msg.get("id")
                actor_id = msg.get("actorId", "")  # Nextcloud username
                message_type = msg.get("messageType", "")

                # Update poll state to this message
                if message_id:
                    db.set_talk_poll_state(conn, conversation_token, message_id)

                # `!<bot> off|on` (multiplayer D8), handled below once the
                # author is known. A room switched off records nothing (D12):
                # not the cache the context builder reads, not a turn, not a
                # command, until the veto is lifted.
                veto_verb = _veto_verb(msg, config)
                if veto_verb is None and room_veto.is_vetoed_ref(
                    conn, "talk", conversation_token,
                ):
                    continue
                if veto_verb is None:
                    # Every message is cached (system, bot, user — the
                    # context builder filters), one at a time so a veto in
                    # the middle of a batch stops what follows it.
                    db.upsert_talk_messages(conn, conversation_token, [msg])

                # Skip system messages
                if message_type == "system":
                    continue

                # Skip the Talk echo of a web-origin user turn the web process
                # posted *as the user* (post-as-user mirroring). The marker
                # travels inside the message payload, so this works even when
                # the long-poll delivers the echo before the external-id stamp
                # lands in the DB. The message is user-authored (the bot-own
                # filter below can't catch it); the poll cursor has already
                # advanced and the talk_messages cache upsert above kept it —
                # the turn is legitimately part of the conversation context.
                #
                # The echo is also Nextcloud's own confirmation that the
                # message exists, so it is where a stamp that never arrived at
                # all gets repaired: `_post_as_user` gives up at 5 s on a post
                # the server went on to store, and the unstamped turn then drew
                # the scheduler's legacy attributed repost on top of it
                # (ISSUE-287). Handling a stamp that lands *late* was never
                # enough — one that never lands needs reconciling from here.
                reference_id = msg.get("referenceId") or ""
                if isinstance(reference_id, str) and reference_id.startswith(
                    WEBMIRROR_REF_PREFIX
                ):
                    _reconcile_webmirror_stamp(
                        conn, config, conversation_token, reference_id, msg,
                    )
                    logger.debug(
                        "Skipping web-mirror echo in %s (ref=%s)",
                        conversation_token, reference_id,
                    )
                    continue

                # The bot's own post is already the assistant row it came from.
                if _is_own_post(msg, config):
                    continue

                # Everyone else is recorded; `config.users` decides authority,
                # not recording. A guest, a bot, or a Nextcloud user istota does
                # not serve reaches the ingest as a participant with no user id,
                # is stored, and acts on nothing.
                author = _message_author(msg, config)
                is_user = author.user_id is not None
                if is_user:
                    actor_id = author.user_id

                conv_type = conv_types.get(conversation_token, 1)
                # Not asked again in this batch once it did not answer: each
                # try can run to the timeout with the write lock held.
                participants = [] if conversation_token in unread else await _await_in_txn(
                    hold, _get_participants(client, conversation_token, conv_type),
                )
                if participants and conversation_token not in synced_rosters:
                    synced_rosters.add(conversation_token)
                    is_new = _roster_is_new(conversation_token, participants)
                    _sync_talk_roster(
                        conn, config, conversation_token, participants, current=is_new,
                    )
                    if is_new:
                        applied[conversation_token] = _participant_cache[conversation_token][1]
                if conv_type != 1:
                    participants = _add_unlisted_author(
                        conversation_token, participants, msg, author,
                    )
                is_multi_user = _reads_as_group(participants, conv_type)
                addressed = is_addressed(msg, config.talk.bot_username)
                # An unmentioned turn in a group room is recorded and nothing
                # else: `record_inbound` stores it and the speech gate decides
                # whether it gets a task. Everything between here and the ingest
                # that can act on the room — `!model` usage, `!command`, a relay
                # or confirmation answer, the channel-gate notice, cancelling a
                # parked confirmation — stays behind the mention, as it was when
                # these turns were dropped here, and behind an istota user.
                engaged = is_user and (addressed or not is_multi_user)

                # An istota user speaking joins the room if they are not in it,
                # here rather than only in `record_inbound`, because a
                # `!command`, a confirmation answer and a `!model` usage reply
                # are consumed below without reaching it.
                room_token = (
                    db.resolve_room_token(conn, "talk", conversation_token)
                    or db._canonical_room_token(conn, conversation_token, cross_surface=False)
                )
                if is_user and db.get_room(conn, room_token) is not None:
                    db.note_member_turn(conn, room_token, actor_id)

                # The veto is the one command a guest is heard on (D2, D8),
                # so it is answered ahead of every engagement gate.
                if veto_verb is not None:
                    outcome = room_veto.apply(
                        conn, config,
                        room_token=room_token,
                        author=author, verb=veto_verb,
                    )
                    if outcome is not None:
                        try:
                            await _await_in_txn(
                                hold, client.send_message(conversation_token, outcome.text),
                            )
                        except Exception as e:
                            logger.debug("Failed to post the veto reply: %s", e)
                        continue
                    # Not a veto here (a private room): an ordinary message.
                    db.upsert_talk_messages(conn, conversation_token, [msg])

                content = clean_message_content(
                    msg, bot_username=config.talk.bot_username,
                )
                attachments = extract_attachments(msg)

                # !model prefix — strip and capture per-task overrides before
                # dispatching commands or creating the task. Unknown alias →
                # post usage and stop; valid alias → carry overrides forward.
                # The active brain owns the alias namespace.
                model_override: str | None = None
                effort_override: str | None = None
                provider_override: str | None = None
                from ...brain import make_brain
                from ...commands import (
                    ModelPrefixOutcome,
                    brain_for_room,
                    dispatch as dispatch_command,
                    is_model_prefix,
                    resolve_model_prefix,
                    room_provider,
                )

                # !model prefix — strip and capture per-task overrides via the
                # shared cross-surface helper. Empty remainder is only an error
                # when there's nothing to do at all; with attachments present
                # "!model opus" is a valid "process this attachment" intent.
                #
                # The alias namespace belongs to the brain this *room* runs, not
                # to the deployment default, so a room pinned to another
                # namespace can never be handed an id it cannot resolve — nor
                # offered one in the unknown-alias usage line, which
                # `resolve_model_prefix` builds from the same instance.
                # `conversation_token` here is the Talk-native ref (canonical
                # resolution happens later, inside `record_inbound`), so it is
                # mapped first; `conn` is the poll batch's transaction and spans
                # this point.
                # Gated on the prefix actually being there. The brain is now the
                # *room's*, and building one constructs a provider client that
                # nothing closes — per message, for every message, on a room
                # pinned to native. `is_model_prefix` is the same test
                # `parse_model_prefix` makes first, so nothing that used to
                # match stops matching.
                if engaged and is_model_prefix(content):
                    prefix = resolve_model_prefix(
                        content,
                        make_brain(brain_for_room(
                            config,
                            conn,
                            room_token,
                            "talk",
                        )),
                        has_attachments=bool(attachments),
                        config=config,
                        user_id=actor_id,
                        room_provider=room_provider(conn, room_token),
                    )
                else:
                    prefix = ModelPrefixOutcome(matched=False, content=content)
                if prefix.usage is not None:
                    # Best-effort, like the channel-gate post below it. The
                    # usage reply is a courtesy; a failure posting it must not
                    # abandon the rest of the batch, and `send_message` unwraps
                    # its answer (ISSUE-463), so a 2xx whose body is not an
                    # envelope raises here where it used to return.
                    try:
                        await _await_in_txn(
                            hold,
                            client.send_message(conversation_token, prefix.usage),
                        )
                    except Exception as e:
                        logger.debug("Failed to send the usage reply: %s", e)
                    continue
                if prefix.matched:
                    model_override = prefix.model
                    effort_override = prefix.effort
                    provider_override = prefix.provider
                    content = prefix.content

                # !command dispatch — intercept before task creation
                if engaged and content.strip().startswith("!"):
                    result = await _await_in_txn(
                        hold,
                        dispatch_command(
                            config, actor_id, conversation_token, content,
                            surface="talk", conn=conn,
                            is_group_chat=is_multi_user,
                        ),
                    )
                    if result.handled:
                        continue

                # Extract reply metadata (before confirmation check so we can
                # match reply-to-specific confirmation prompts)
                reply_to_talk_id = None
                reply_to_content = None
                parent = msg.get("parent")
                if isinstance(parent, dict) and parent.get("id") and not parent.get("deleted"):
                    from istota.rooms.private_replies import reply_snapshot

                    reply_to_talk_id = parent["id"]
                    # A secret link is posted under its delivery reference, which
                    # Talk hands back on the parent (ISSUE-996).
                    reply_to_content = reply_snapshot(
                        parent.get("message", ""), parent.get("referenceId"),
                    ) or None

                # A reply to a relay question is its answer, checked before the
                # confirmation intercept: a quoted "yes" to one must never
                # approve a parked task. The task is created here, in this
                # transaction, rather than by the ingest below.
                if engaged and reply_to_talk_id is not None:
                    from istota.relay import relays as message_relays

                    relay = message_relays.relay_for_room_reply(
                        conn, actor_user_id=actor_id, room_token=room_token,
                        talk_id=reply_to_talk_id,
                    )
                    if relay is not None:
                        confirmations.cancel_for_conversation(
                            conn, room_token, actor_id, by="talk",
                        )
                        _outcome, task_id = message_relays.accept_room_reply(
                            conn, config, actor_user_id=actor_id, relay_id=relay["id"],
                            surface="talk", inbound_id=f"talk:{message_id}", text=content,
                            task_text=content.strip() or "Process the attached file(s)",
                            attachments=attachments or None, channel=conversation_token,
                            channel_name=conv_names.get(conversation_token),
                            platform_message_id=message_id, reply_to_id=reply_to_talk_id,
                            model=model_override, effort=effort_override,
                            model_prefix_used=prefix.matched,
                        )
                        if task_id is not None:
                            created.append(task_id)
                        continue

                # A reply to a held draft's notice or a parked question,
                # classified ahead. Before the exact-match confirmation
                # intercept, which takes what the classifier was not asked.
                if engaged and await _await_in_txn(
                    hold,
                    handle_offer_reply(
                        conn, config, actor_id, content, conversation_token,
                        room_token=room_token,
                        ahead=offer_replies.get((conversation_token, message_id)),
                        message_id=message_id, sent_at=_sent_at(msg),
                        reply_to_talk_id=reply_to_talk_id,
                    ),
                ):
                    continue

                # Check if this is a confirmation reply before creating a new task
                if engaged and await _await_in_txn(
                    hold,
                    handle_confirmation_reply(
                        conn, config, actor_id, content, conversation_token,
                        reply_to_talk_id=reply_to_talk_id, message_id=message_id,
                        sent_at=_sent_at(msg),
                    ),
                ):
                    continue

                # Per-channel gate: notify user if there's already an active fg task
                # but still queue the message (fall through to task creation)
                if engaged and db.has_active_foreground_task_for_channel(
                    conn, room_token,
                ):
                    logger.debug(
                        "Channel gate: active fg task in %s, queuing message from %s",
                        conversation_token, actor_id,
                    )
                    try:
                        await _await_in_txn(
                            hold,
                            client.send_message(
                                conversation_token,
                                "Still working on a previous request — I'll be with you shortly.",
                            ),
                        )
                    except Exception as e:
                        logger.debug("Failed to send channel gate message: %s", e)

                # Skip empty messages (file-only shares have empty content)
                if not content.strip() and not attachments:
                    continue

                # The author's own text, which is also what the transcript
                # stores. Who else is in the room reaches the task through the
                # room card, built from `room_participants` (multiplayer D7).
                prompt = content.strip() if content.strip() else "Process the attached file(s)"

                # Cancel any pending confirmations in this conversation —
                # the user has moved on by sending a new message
                cancelled = engaged and confirmations.cancel_for_conversation(
                    conn, room_token, actor_id, by="talk",
                )
                if cancelled:
                    logger.info(
                        "Cancelled %d pending confirmation(s) in %s for %s (new message)",
                        cancelled, conversation_token, actor_id,
                    )

                # Normalize into an IncomingMessage and record the turn (and,
                # when the speech gate speaks, create its task) in the SAME
                # transaction as the poll-state advance above — see the
                # docstring's atomicity note.
                result = ingest(conn, config, IncomingMessage(
                    user_id=actor_id if is_user else "",
                    author=author,
                    # A user's command was dispatched above; a guest's is
                    # ignored, which the ingest needs to know (multiplayer D2).
                    is_command=not is_user and content.strip().startswith("!"),
                    text=prompt,
                    source_type="talk",
                    surface="talk",
                    channel_token=conversation_token,
                    channel_name=conv_names.get(conversation_token),
                    is_group_chat=is_multi_user,
                    addressed_to_bot=addressed,
                    classified=ahead.get((conversation_token, message_id)),
                    attachments=attachments if attachments else [],
                    platform_message_id=message_id,
                    reply_to_message_id=reply_to_talk_id,
                    reply_to_content=reply_to_content,
                    model=model_override,
                    effort=effort_override,
                    provider=provider_override,
                    model_prefix_used=prefix.matched,
                    can_react=True,
                ))
                if result.held_for_reaction and message_id:
                    held_acks.append(
                        (conversation_token, message_id, result.task_id,
                         result.message_id, result.ack_type),
                    )
                elif result.task_id is not None:
                    created.append(result.task_id)

    # Only now: a batch that was rolled back recorded nobody's absence.
    _roster_applied.update(applied)
    created.extend(await _react_to_held_acks(config, client, held_acks))
    return created


#: One Talk reaction's bound, well inside `ack_reaction.HOLD_SECONDS`.
REACT_DEADLINE_SECONDS = 20.0


async def _react_to_held_acks(
    config: Config, client: TalkClient,
    held: list[tuple[str, int, int, int | None, str | None]],
) -> list[int]:
    """React to each held ack, after the batch committed; the task ids that
    now run as a reply because their reaction could not be sent.

    The reactions go out together, each bounded by `REACT_DEADLINE_SECONDS`
    so a slow server cannot run a batch past the hold, then each ack is
    settled in a short transaction of its own: the task is deleted when the
    reaction landed, released otherwise. A failure of the settle write leaves
    the hold to expire, which answers the turn with the reply. Never raises.
    """
    from istota.rooms import ack_reaction

    released: list[int] = []
    if not held:
        return released
    reactions = [
        ack_reaction.pick(config, ack_type, talk_id)
        for _t, talk_id, _task, _m, ack_type in held
    ]

    async def react(conversation_token: str, talk_id: int, reaction: str | None) -> bool:
        if reaction is None:
            return False
        try:
            await asyncio.wait_for(
                client.add_reaction(conversation_token, talk_id, reaction),
                timeout=REACT_DEADLINE_SECONDS,
            )
            return True
        except Exception as e:  # noqa: BLE001 — a failed reaction is a reply
            logger.warning(
                "Could not react to message %s in %s, replying instead: %s",
                talk_id, conversation_token, type(e).__name__,
            )
            return False

    outcomes = await asyncio.gather(*(
        react(token, talk_id, reaction)
        for (token, talk_id, _t, _m, _a), reaction in zip(held, reactions)
    ))
    for (_token, _talk_id, task_id, message_id, _a), reaction, reacted in zip(
        held, reactions, outcomes,
    ):
        try:
            async with talk_db(config.db_path) as conn:
                removed = ack_reaction.settle(
                    conn, task_id=task_id, message_id=message_id, reacted=reacted,
                    reaction=reaction,
                )
        except Exception:  # noqa: BLE001 — the hold expiring is the fallback
            logger.warning("Could not settle held ack task %s", task_id, exc_info=True)
            continue
        if not removed:
            released.append(task_id)
    return released


def _sent_at(msg: dict) -> datetime | None:
    """When Talk says a message was written, or None where it does not say."""
    try:
        seconds = int(msg.get("timestamp") or 0)
        return datetime.fromtimestamp(seconds, timezone.utc) if seconds else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


async def handle_confirmation_reply(
    conn,
    config: Config,
    actor_id: str,
    content: str,
    conversation_token: str,
    reply_to_talk_id: int | None = None,
    message_id: int | None = None,
    sent_at: datetime | None = None,
) -> bool:
    """
    Check if a message is a confirmation reply to a pending task.

    Talk-specific half only. The word lists, the three-path lookup and the ack
    text live in ``confirmations`` (ISSUE-243) so the web composer answers
    identically; what stays here is reading the reply's Talk parent id, posting
    the ack to the room, and recording the exchange in that room's canonical
    transcript so the web view of the same room shows it too (ISSUE-242).

    Returns True if the message was handled as a confirmation. False means it
    was not an answer — a bare "yes" with nothing parked is an ordinary message
    and must fall through to task creation.
    """
    answer = confirmations.parse_answer(content)
    if answer is None:
        return False

    # A per-surface ref maps to the canonical room — a promoted web room's Talk
    # token is not its own token — and a task parks under the *canonical* one.
    # Resolving before the lookup rather than only before the transcript write
    # is what keeps Path B working there: unresolved, a same-room answer misses
    # and falls to Path C, which with a second question open answers neither.
    room_token = (
        db.resolve_room_token(conn, "talk", conversation_token)
        or db._canonical_room_token(conn, conversation_token, cross_surface=False)
    )

    res = confirmations.resolve(
        conn, actor_id,
        conversation_token=room_token,
        talk_response_id=reply_to_talk_id,
    )
    if res.ambiguous:
        # Nothing decided, so nothing recorded — see the web sibling.
        await _post_ack(
            config, conversation_token,
            confirmations.ambiguity_listing(conn, res.ambiguous),
        )
        return True
    if res.task is None:
        return False
    refusal = talk_answer_refusal(
        conn, task=res.task, message_id=message_id, sent_at=sent_at,
        reply_to_ref=reply_to_talk_id)
    if refusal is not None:
        await _post_ack(config, conversation_token, refusal)
        return True
    await _apply_confirmation(
        conn, config, actor_id, content, conversation_token,
        room_token=room_token, task=res.task, answer=answer,
    )
    return True


async def _apply_confirmation(
    conn, config: Config, actor_id: str, content: str, conversation_token: str,
    *, room_token: str, task, answer,
) -> None:
    """Act on an answer to ``task`` from Talk: a relay hold's private-origin
    and live audience checks first, then `confirmations.apply_answer`, the ack
    and the exchange in the room. A typed word and a classifier verdict
    (`handle_offer_reply`) both end here."""
    if task.whatsapp_confirmation_request_id:
        from istota.relay import relays as message_relays
        from istota.relay.requests import RequestError
        try:
            origin = message_relays.private_origin(conn, config, actor_user_id=actor_id,
                                                   surface="talk", conversation_token=room_token)
            await message_relays.verify_private_audience(config, actor_user_id=actor_id, origin=origin)
        except RequestError:
            await _post_ack(config, conversation_token, "Confirm relay questions from a verified private conversation.")
            return
    ack = confirmations.apply_answer(conn, task, answer, config, by="talk", conversation_token=room_token)
    await _post_ack(config, conversation_token, ack)
    confirmations.record_exchange(
        conn, room_token, answer_text=content, ack=ack, origin_surface="talk",
        answered_by=actor_id,
    )


async def handle_offer_reply(
    conn,
    config: Config,
    actor_id: str,
    content: str,
    conversation_token: str,
    *,
    room_token: str,
    ahead,
    message_id: int | None,
    sent_at: datetime | None = None,
    reply_to_talk_id: int | None = None,
) -> bool:
    """Act on the verdict ``_classify_replies_ahead`` reached for this
    message, inside the poll's transaction.

    True when the message was consumed: a held draft sent or discarded, a
    parked question answered, or, with more than one thing waiting, all of
    them listed and none acted on. False, and the message goes on to the
    exact-match intercept and task creation, when it was not classified, the
    verdict is ``other``, or what is open is no longer what was classified
    (released from the bell meanwhile, expired, or no longer the last thing).

    An answer creates no task, so the room's parked questions are not
    cancelled. A discard runs in this transaction. A send commits it first,
    as ``!drafts send`` does: ``drafts.release`` commits a claim on a
    connection of its own before SMTP, which a second writer cannot do while
    this one holds the lock, and the user's decision is durable before the
    mail. The release then runs in a thread, off the loop that carries Talk.
    """
    import functools

    from istota.commands import _visible_recipients, release_draft_reply
    from istota.i18n import render
    from istota.i18n.languages import language_for
    from istota.mail import draft_answers, drafts
    from istota.rooms import offers as reply_offers

    if ahead is None:
        return False
    _offered, verdict = ahead
    current = reply_offers.recheck(
        conn, ahead, user_id=actor_id, surface="talk", room_ref=conversation_token,
        reply_ref=message_id, reply_to_ref=reply_to_talk_id,
    )

    def record(rung: str | None = None) -> None:
        # A verdict whose offer closed meanwhile is recorded with neither.
        reply_offers.record_decision(
            conn, user_id=actor_id, room_token=room_token, surface="talk",
            message_ref=message_id, verdict=verdict, offers=current, rung=rung,
        )

    if current is None or not verdict.acts:
        record()
        return False
    if current.ambiguous:
        # Nothing decided, so nothing recorded, as for an ambiguous answer.
        record(reply_offers.RUNG_AMBIGUOUS)
        await _post_ack(
            config, conversation_token, reply_offers.ambiguity_listing(conn, current),
        )
        return True

    task = db.get_task(conn, current.task_ids[0]) if current.draft is None else None
    refusal = (talk_answer_refusal(
        conn, task=task, message_id=message_id, sent_at=sent_at,
        reply_to_ref=reply_to_talk_id)
        if task is not None else None)
    if refusal is not None:
        record(reply_offers.RUNG_STALE)
        await _post_ack(config, conversation_token, refusal)
        return True
    record()
    if task is not None:
        await _apply_confirmation(
            conn, config, actor_id, content, conversation_token,
            room_token=room_token, task=task,
            answer=reply_offers.answer_for(verdict),
        )
        return True
    draft = drafts.get(conn, current.draft.draft_id)
    language = language_for(conn, config, actor_id)
    if verdict.answer == reply_offers.DECLINE:
        try:
            drafts.discard(conn, draft.id, by="talk")
            ack = draft_answers.discard_ack(draft, conn=conn, language=language)
        except drafts.DraftError:
            ack = draft_answers.not_waiting_ack(draft, conn=conn, language=language)
    else:
        recipients = _visible_recipients(
            draft, t=functools.partial(render.render, conn, language))
        conn.commit()
        ack = await asyncio.to_thread(
            release_draft_reply, config, draft.id, recipients, by="talk", language=language,
        )
    await _post_ack(config, conversation_token, ack)
    confirmations.record_exchange(
        conn, room_token, answer_text=content, ack=ack, origin_surface="talk",
        answered_by=actor_id,
    )
    return True


async def _post_ack(config: Config, conversation_token: str, ack: str) -> None:
    """Post a confirmation ack to Talk. Best-effort.

    The answer has already been recorded and is what the user asked for, so a
    failed post must not report the reply as unhandled — that would fall
    through to task creation and turn "yes" into a prompt.
    """
    try:
        client = get_talk_client(config)
        await client.send_message(conversation_token, ack)
    except Exception:
        logger.warning(
            "Could not post the confirmation ack to %s", conversation_token,
            exc_info=True,
        )
