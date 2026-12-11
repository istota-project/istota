"""Temporal knowledge graph — entity-relationship triples with validity windows.

Stores structured facts extracted from conversations. Each fact has a subject,
predicate, object triple with optional temporal bounds (valid_from, valid_until).

Single-valued predicates (works_at, lives_in, has_role, has_status) automatically
supersede existing facts when a new value is inserted. Multi-valued predicates
(uses_tech, knows, prefers) allow concurrent facts.

Temporary facts (e.g., "staying_in lisbon") coexist with permanent facts and
never trigger supersession.

Mutations are also written to `knowledge_facts_audit` so users can inspect
why a fact ended up in (or got out of) the graph. Audit ops:

  - insert: a new fact landed in the table.
  - fuzzy_dedup_skip: a near-duplicate of an existing fact was dropped before
    it ever made it into the table; useful for tuning the dedup threshold.
  - supersede: a single-valued predicate's previous value got `valid_until`
    set as part of inserting a new value.
  - invalidate: an existing fact got `valid_until` set explicitly via
    invalidate_fact.
  - delete: a row was hard-deleted.

`before_json` is null for `insert` and `fuzzy_dedup_skip` (no prior row);
for `supersede`/`invalidate`/`delete` it captures the row's full state
before the mutation. `after_json` is the post-mutation state, or null when
the op was a skip/delete.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

from istota.lib.date_parse import parse_loose_date

logger = logging.getLogger("istota.knowledge_graph")

SINGLE_VALUED_PREDICATES = frozenset({
    "works_at",
    "lives_in",
    "has_role",
    "has_status",
})

TEMPORARY_PREDICATES = frozenset({
    "staying_in",
    "visiting",
})

# ISSUE-109 — predicates describing time-bound decisions, interests, and
# one-off events rather than durable identity attributes.
#
# Lever 2 (load gate, select_relevant_facts): user-subject facts with these
# predicates are NOT auto-loaded as always-on "identity"; they go through the
# prompt-relevance gate like any third-party fact, so a shopping decision only
# surfaces when the current task is actually about it.
EPHEMERAL_PREDICATES = frozenset({
    "decided",
    "interested_in",
    "completed",
    "acquired",
    "disposed_of",
    "traveled_to",
})

# Lever 1 (write/aging, add_fact): a subset that names a point-in-time event.
# When the caller supplies no valid_until and the fact isn't temporary, stamp a
# default expiry so the event ages out of the current-fact view automatically.
# `decided` is deliberately excluded — durable decisions (lifestyle, direction,
# policy) legitimately persist, and the extractor prompt sets valid_until
# case-by-case for the short-lived ones.
AUTO_EXPIRE_PREDICATES = frozenset({
    "interested_in",
    "completed",
    "acquired",
    "disposed_of",
    "traveled_to",
})

# Default window before an auto-expiring ephemeral fact drops out of the
# always-current view. Generous on purpose: a genuinely relevant fact still
# surfaces through the relevance gate within the window; the point is only to
# stop these crowding every prompt forever.
DEFAULT_EPHEMERAL_TTL_DAYS = 90

# Word-level Jaccard score at or above which two same-predicate facts about the
# same subject are treated as near-duplicates and the second is dropped. Module
# level so the dedup tests can pin it: the guards in TestFuzzyDedup are built on
# object pairs that straddle this value, and a tune that moved it past them
# would leave those tests green while silently defanging them.
FUZZY_DEDUP_THRESHOLD = 0.6

# The one definition of a current fact: no end, or an end after the day bound
# to its single `?`. Every reader and writer of "current" uses it, so none can
# drift the way the counter (ISSUE-472), `invalidate_fact` (ISSUE-1080) and
# supersession (ISSUE-1081) did by asking `valid_until IS NULL` alone.
CURRENT_FACT_SQL = "(valid_until IS NULL OR valid_until > ?)"


@dataclass
class KnowledgeFact:
    id: int
    user_id: str
    subject: str
    predicate: str
    object: str
    valid_from: str | None = None
    valid_until: str | None = None
    temporary: bool = False
    confidence: float = 1.0
    source_task_id: int | None = None
    source_type: str = "extracted"
    created_at: str = ""
    updated_at: str = ""


def _normalize(text: str) -> str:
    """Normalize fact text: lowercase, runs of whitespace collapsed to one space."""
    return " ".join(text.lower().split())


def _fact_similarity(text_a: str, text_b: str) -> float:
    """Word-level Jaccard similarity between two whitespace-tokenized strings.

    Used for object-only comparison after a predicate-equality gate. The
    predicate must NOT be folded into the input — that produces false
    positives between opposing-verb facts on the same object (e.g.
    `acquired X` vs `disposed_of X` would collide on the shared object
    tokens alone if compared together with the verb).
    """
    words_a = set(text_a.split())
    words_b = set(text_b.split())
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


def _row_to_fact(row: sqlite3.Row) -> KnowledgeFact:
    return KnowledgeFact(
        id=row["id"],
        user_id=row["user_id"],
        subject=row["subject"],
        predicate=row["predicate"],
        object=row["object"],
        valid_from=row["valid_from"],
        valid_until=row["valid_until"],
        temporary=bool(row["temporary"]),
        confidence=row["confidence"],
        source_task_id=row["source_task_id"],
        source_type=row["source_type"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def ensure_table(conn: sqlite3.Connection) -> None:
    """Create the knowledge_facts table if it doesn't exist.

    Uses individual execute() calls instead of executescript() to avoid
    implicitly committing pending transactions on the shared connection.
    """
    conn.execute("""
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
            updated_at TEXT DEFAULT (datetime('now'))
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_kf_user_subject
            ON knowledge_facts(user_id, subject)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_kf_user_predicate
            ON knowledge_facts(user_id, predicate)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_kf_current
            ON knowledge_facts(user_id, valid_until)
            WHERE valid_until IS NULL
    """)
    try:
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_kf_unique_current
                ON knowledge_facts(user_id, subject, predicate, object)
                WHERE valid_until IS NULL
        """)
    except sqlite3.IntegrityError:
        logger.warning(
            "Cannot create unique index on knowledge_facts — "
            "duplicate current facts exist. Run dedup migration first."
        )

    # Audit trail. Wired into the unified retention sweep (see
    # cleanup_old_audit_rows) — the audit defaults to 4× the user retention
    # window, on the theory that "I want to know why my fact disappeared two
    # weeks ago" outweighs the table-size cost.
    conn.execute("""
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
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_kfa_user_ts
            ON knowledge_facts_audit(user_id, ts)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_kfa_fact_id
            ON knowledge_facts_audit(fact_id)
    """)


def _fact_to_json(fact: KnowledgeFact | None) -> str | None:
    """JSON-serialize a KnowledgeFact for audit storage."""
    if fact is None:
        return None
    try:
        return json.dumps(asdict(fact), default=str)
    except Exception:
        return None


def _audit_dict_json(d: dict | None) -> str | None:
    """JSON-serialize an arbitrary fact-shaped dict for audit storage."""
    if d is None:
        return None
    try:
        return json.dumps(d, default=str)
    except Exception:
        return None


def _write_audit_row(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int | None,
    op: str,
    before_json: str | None,
    after_json: str | None,
    source_task_id: int | None,
    source_type: str | None,
) -> None:
    """Append a row to knowledge_facts_audit. Best-effort — never raises."""
    try:
        conn.execute(
            "INSERT INTO knowledge_facts_audit "
            "(user_id, fact_id, op, before_json, after_json, source_task_id, source_type) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, fact_id, op, before_json, after_json, source_task_id, source_type),
        )
    except sqlite3.OperationalError as e:
        # Table may not exist on a freshly imported module before ensure_table.
        logger.debug("audit insert failed: %s", e)


FUZZY_MATCH_TYPES = frozenset({"token_subset", "jaccard"})


@dataclass
class DuplicateMatch:
    """The stored fact `add_fact` declines a new one for, and how it matched.

    `match_type` is `exact` (a current row with the same object), `history`
    (the identical ended row) or one of `FUZZY_MATCH_TYPES`. `candidate_ended`
    says the declined fact had itself already ended.
    """
    fact: KnowledgeFact
    match_type: str
    candidate_ended: bool


def _lifetime(
    predicate: str, valid_from: str | None, valid_until: str | None, temporary: bool,
) -> tuple[str | None, bool]:
    """A new fact's effective `(valid_until, temporary)`, from its normalized predicate."""
    if predicate in TEMPORARY_PREDICATES:
        temporary = True
    # ISSUE-109 lever 1: point-in-time ephemeral facts age out automatically.
    # Default an expiry only when the caller gave none and the fact isn't
    # temporary (temporary facts have their own lifecycle). An explicit
    # valid_until — from the extractor or the runtime skill — always wins.
    # Anchor the window on valid_from (the event date) when present so a fact
    # about a long-past event is born already-historical.
    # The anchor is the day `_iso_day` reads, the one the interval checks
    # use, so a start with a time of day is not anchored on today instead.
    if valid_until is None and not temporary and predicate in AUTO_EXPIRE_PREDICATES:
        anchor = _iso_day(valid_from) or date.today().isoformat()
        anchor_date = date.fromisoformat(anchor)
        valid_until = (anchor_date + timedelta(days=DEFAULT_EPHEMERAL_TTL_DAYS)).isoformat()
    return valid_until, temporary


def _ends_before_start(valid_from: str | None, valid_until: str | None) -> bool:
    start_day, end_day = _iso_day(valid_from), _iso_day(valid_until)
    return bool(start_day and end_day and end_day < start_day)


def _near_duplicate_kind(object_val: str, existing: str) -> str | None:
    """Which fuzzy rule makes two objects of one predicate the same fact, if any.

    Callers compare objects only, after a predicate-equality gate. Comparing
    across predicates conflates opposing statements about the same object
    (`acquired arc desk lamp` vs `disposed_of arc desk lamp`).

    1. Token subset: one object's tokens are a subset of the other's. Catches
       "python" ⊂ "python 3" and "acme" ⊂ "acme corp"; rejects substring-only
       collisions like "tech_1" inside "tech_10".
    2. Word-level Jaccard ≥ FUZZY_DEDUP_THRESHOLD, audited by `add_fact` as
       `fuzzy_dedup_skip` so dedup quality is observable and tunable.
    """
    if object_val and existing:
        new_tokens = set(object_val.split())
        existing_tokens = set(existing.split())
        if new_tokens and existing_tokens and (
            new_tokens <= existing_tokens or existing_tokens <= new_tokens
        ):
            return "token_subset"
    if _fact_similarity(object_val, existing) >= FUZZY_DEDUP_THRESHOLD:
        return "jaccard"
    return None


def _find_duplicate(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    valid_from: str | None,
    valid_until: str | None,
    temporary: bool,
    today: str,
) -> DuplicateMatch | None:
    """`add_fact`'s dedup rule, over normalized text and the effective lifetime.

    A permanent single-valued fact matches only its own value: any other
    value is a replacement, so the fuzzy rules would drop exactly the updates
    that add or drop a word (ISSUE-1195).
    """
    is_history = not _open_on(valid_until, today)
    current_rows = conn.execute(
        "SELECT * FROM knowledge_facts "
        "WHERE user_id = ? AND subject = ? AND predicate = ? "
        f"AND {CURRENT_FACT_SQL}",
        (user_id, subject, predicate, today),
    ).fetchall()
    if is_history:
        # A current row that began after this fact ended covers another period.
        end_day = _iso_day(valid_until) or valid_until
        current_rows = [
            r for r in current_rows if (_iso_day(r["valid_from"]) or "") <= end_day
        ]

    # Of several current rows with the same object, the longest-lived is the match.
    # Normalized again for rows stored before `_normalize` collapsed whitespace.
    exact = [r for r in current_rows if _normalize(r["object"]) == object_val]
    if exact:
        row = max(exact, key=lambda r: (r["valid_until"] is None, r["valid_until"] or ""))
        return DuplicateMatch(_row_to_fact(row), "exact", is_history)
    if is_history:
        # Not a unique index: that would be a schema change (ISSUE-1084).
        row = conn.execute(
            "SELECT * FROM knowledge_facts "
            "WHERE user_id = ? AND subject = ? AND predicate = ? AND object = ? "
            "AND valid_from IS ? AND valid_until = ?",
            (user_id, subject, predicate, object_val, valid_from, valid_until),
        ).fetchone()
        if row is not None:
            return DuplicateMatch(_row_to_fact(row), "history", True)

    if predicate in SINGLE_VALUED_PREDICATES and not temporary:
        return None
    for row in current_rows:
        kind = _near_duplicate_kind(object_val, row["object"])
        if kind is not None:
            return DuplicateMatch(_row_to_fact(row), kind, is_history)
    return None


def find_duplicate(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    valid_from: str | None = None,
    valid_until: str | None = None,
    temporary: bool = False,
) -> DuplicateMatch | None:
    """The stored fact `add_fact` would decline these arguments for. Read-only.

    None when `add_fact` would insert them, or declines them for ending
    before they start.
    """
    subject = _normalize(subject)
    predicate = _normalize(predicate)
    object_val = _normalize(object_val)
    valid_until, temporary = _lifetime(predicate, valid_from, valid_until, temporary)
    if _ends_before_start(valid_from, valid_until):
        return None
    return _find_duplicate(
        conn, user_id, subject, predicate, object_val, valid_from, valid_until,
        temporary, date.today().isoformat(),
    )


def add_fact(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    valid_from: str | None = None,
    valid_until: str | None = None,
    temporary: bool = False,
    confidence: float = 1.0,
    source_task_id: int | None = None,
    source_type: str = "extracted",
) -> int | None:
    """Add a fact with dedup and supersession logic.

    Returns the new fact's ID, or None if it was a duplicate or ends before
    it starts.

    Dedup rules:
    - Same (user_id, subject, predicate, object), or a near-duplicate
      object, still current → skip. A permanent single-valued fact takes
      the exact rule only; a differing value goes on to supersession. For a fact that has already ended, only
      a current row that began by the time it ended counts.
    - A fact that has already ended: the identical row, with the same
      valid_from and valid_until → skip
    - For single-valued predicates, when the new fact is itself current: a
      different object still current at the new fact's start, and starting
      no later than it → supersede (end the old at that start, insert new)
    - Temporary facts never trigger supersession of permanent facts
    """
    subject = _normalize(subject)
    predicate = _normalize(predicate)
    object_val = _normalize(object_val)
    valid_until, temporary = _lifetime(predicate, valid_from, valid_until, temporary)

    if _ends_before_start(valid_from, valid_until):
        logger.warning(
            "Skipping a knowledge fact that ends before it starts (%s, %s)",
            _iso_day(valid_from), _iso_day(valid_until),
        )
        return None

    today = date.today().isoformat()
    is_history = not _open_on(valid_until, today)
    match = _find_duplicate(
        conn, user_id, subject, predicate, object_val, valid_from, valid_until,
        temporary, today,
    )
    if match is not None:
        if match.match_type in FUZZY_MATCH_TYPES:
            matched = match.fact
            logger.debug(
                "Skipping near-duplicate fact: '%s %s' ≈ '%s %s'",
                predicate, object_val, matched.predicate, matched.object,
            )
            # Surface the skip so users can inspect dedup quality. `fact_id`
            # is the existing match the candidate collided with.
            _write_audit_row(
                conn, user_id, matched.id, "fuzzy_dedup_skip",
                before_json=None,
                after_json=_audit_dict_json({
                    "subject": subject,
                    "predicate": predicate,
                    "object": object_val,
                    "valid_from": valid_from,
                    "valid_until": valid_until,
                    "temporary": int(temporary),
                    "matched_predicate": matched.predicate,
                    "matched_object": matched.object,
                    "matched_fact_id": matched.id,
                    "match_type": match.match_type,
                }),
                source_task_id=source_task_id,
                source_type=source_type,
            )
        return None

    # Supersession for single-valued predicates: only a permanent fact that
    # is itself current replaces anything. One that has already ended is
    # history and leaves the current value alone (ISSUE-1082).
    if predicate in SINGLE_VALUED_PREDICATES and not temporary and not is_history:
        new_start = _iso_day(valid_from) or today
        # A different value still current at the new start is replaced,
        # whether or not it carried an end of its own (ISSUE-1081). The same
        # value is never cut short by itself: an ended row of it is history.
        candidates = conn.execute(
            "SELECT * FROM knowledge_facts "
            "WHERE user_id = ? AND subject = ? AND predicate = ? AND object != ? "
            f"AND {CURRENT_FACT_SQL} AND temporary = 0",
            (user_id, subject, predicate, object_val, new_start),
        ).fetchall()
        for prev_row in candidates:
            # Closing a value at the new start must not end it before its own
            # start (ISSUE-1082). Equal starts are a correction and close
            # empty; an unreadable start counts as earlier.
            if (_iso_day(prev_row["valid_from"]) or "") > new_start:
                continue
            cursor = conn.execute(
                "UPDATE knowledge_facts SET valid_until = ?, updated_at = datetime('now') "
                f"WHERE id = ? AND {CURRENT_FACT_SQL}",
                (new_start, prev_row["id"], new_start),
            )
            if cursor.rowcount == 0:
                continue
            prev_fact = _row_to_fact(prev_row)
            after_fact_row = conn.execute(
                "SELECT * FROM knowledge_facts WHERE id = ?", (prev_fact.id,)
            ).fetchone()
            after_fact = _row_to_fact(after_fact_row) if after_fact_row else None
            _write_audit_row(
                conn, user_id, prev_fact.id, "supersede",
                before_json=_fact_to_json(prev_fact),
                after_json=_fact_to_json(after_fact),
                source_task_id=source_task_id,
                source_type=source_type,
            )

    cursor = conn.execute(
        "INSERT OR IGNORE INTO knowledge_facts "
        "(user_id, subject, predicate, object, valid_from, valid_until, "
        "temporary, confidence, source_task_id, source_type) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, subject, predicate, object_val, valid_from, valid_until,
         int(temporary), confidence, source_task_id, source_type),
    )
    if cursor.rowcount == 0:
        return None  # Unique index caught a race-condition duplicate

    new_id = cursor.lastrowid
    new_row = conn.execute(
        "SELECT * FROM knowledge_facts WHERE id = ?", (new_id,)
    ).fetchone()
    new_fact = _row_to_fact(new_row) if new_row else None
    _write_audit_row(
        conn, user_id, new_id, "insert",
        before_json=None,
        after_json=_fact_to_json(new_fact),
        source_task_id=source_task_id,
        source_type=source_type,
    )
    return new_id


def invalidation_refusal(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int,
    ended: str | None = None,
) -> str | None:
    """Why `invalidate_fact` would refuse to end this fact, or None if it would.

    One rule for both halves of the sandboxed path: the CLI asks before it
    queues the op, so the model hears a refusal while it can still act on
    it, and the replay asks again through `invalidate_fact`, since the fact
    can change in between (ISSUE-1080).

    The fact must be current today, and the end may only shorten it: never
    past its own end, never before its start.
    """
    return _plan_invalidation(conn, user_id, fact_id, ended)[1]


def _iso_day(value: str | None) -> str | None:
    """The ISO day a stored `valid_from` or `valid_until` names, or None.

    Nothing validates either on the way in (the extractor's and the CLI's
    text is stored as given), so `April 2026` must not read as a day after
    every date, and `2026-12-05T08:00` is 2026-12-05.
    """
    if not value:
        return None
    head = str(value)[:10]
    return head if parse_loose_date(head) == head else None


def _open_on(valid_until: str | None, day: str) -> bool:
    """`CURRENT_FACT_SQL` for a fact not yet in the table."""
    return valid_until is None or valid_until > day


def _plan_invalidation(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int,
    ended: str | None,
) -> tuple[str | None, str | None]:
    """`(end to write, None)`, or `(None, why not)`.

    A fact that has not started cannot be ended before it starts, and ending
    it on its start would leave it current until then, since "current" does
    not read `valid_from`; withdrawing one is `delete-fact`.
    """
    today = date.today().isoformat()
    ended = ended or today
    if parse_loose_date(ended) != ended:
        return None, f"End date {ended!r} is not a YYYY-MM-DD date"
    row = conn.execute(
        "SELECT valid_from, valid_until FROM knowledge_facts "
        f"WHERE id = ? AND user_id = ? AND {CURRENT_FACT_SQL}",
        (fact_id, user_id, today),
    ).fetchone()
    if row is None:
        return None, f"Fact {fact_id} not found or no longer current"
    start, valid_until = _iso_day(row[0]), row[1]
    if valid_until is not None and valid_until <= ended:
        return None, f"Fact {fact_id} already ends on {valid_until}, not after {ended}"
    if start is not None and start > ended:
        return None, (
            f"Fact {fact_id} starts on {start}, after the end date {ended}; "
            "to withdraw a fact that has not started, use delete-fact"
        )
    return ended, None


def invalidate_fact(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int,
    ended: str | None = None,
    *,
    source_task_id: int | None = None,
) -> bool:
    """Mark one of `user_id`'s facts as no longer valid. Returns True if updated.

    Another user's fact answers False, the same as a missing one, so the
    call cannot test whether an id is in use (ISSUE-875). Every other
    refusal is the one `invalidation_refusal` names.
    """
    ended, refusal = _plan_invalidation(conn, user_id, fact_id, ended)
    if refusal is not None:
        return False
    before_row = conn.execute(
        "SELECT * FROM knowledge_facts WHERE id = ? AND user_id = ?",
        (fact_id, user_id),
    ).fetchone()
    # The currency and shortening checks are repeated in the write so a
    # supersession landing after the plan cannot be undone by it: the fact
    # must still be open both today and at the new end.
    cursor = conn.execute(
        "UPDATE knowledge_facts SET valid_until = ?, updated_at = datetime('now') "
        f"WHERE id = ? AND user_id = ? AND {CURRENT_FACT_SQL}",
        (ended, fact_id, user_id, max(date.today().isoformat(), ended)),
    )
    if cursor.rowcount > 0 and before_row is not None:
        before_fact = _row_to_fact(before_row)
        after_row = conn.execute(
            "SELECT * FROM knowledge_facts WHERE id = ?", (fact_id,)
        ).fetchone()
        after_fact = _row_to_fact(after_row) if after_row else None
        _write_audit_row(
            conn, user_id, fact_id, "invalidate",
            before_json=_fact_to_json(before_fact),
            after_json=_fact_to_json(after_fact),
            source_task_id=source_task_id,
            source_type=None,
        )
    return cursor.rowcount > 0


def delete_fact(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int,
    *,
    source_task_id: int | None = None,
) -> bool:
    """Hard delete one of `user_id`'s facts. Returns True if deleted.

    Scoped like `invalidate_fact`: another user's fact answers False.
    """
    before_fact = get_user_fact(conn, user_id, fact_id)
    cursor = conn.execute(
        "DELETE FROM knowledge_facts WHERE id = ? AND user_id = ?",
        (fact_id, user_id),
    )
    if cursor.rowcount > 0 and before_fact is not None:
        _write_audit_row(
            conn, user_id, fact_id, "delete",
            before_json=_fact_to_json(before_fact),
            after_json=None,
            source_task_id=source_task_id,
            source_type=None,
        )
    return cursor.rowcount > 0


@dataclass
class AuditRow:
    id: int
    user_id: str
    fact_id: int | None
    op: str
    before_json: str | None
    after_json: str | None
    source_task_id: int | None
    source_type: str | None
    ts: str


def get_fact_history(
    conn: sqlite3.Connection,
    user_id: str,
    entity: str | None = None,
    since: str | None = None,
    limit: int = 200,
) -> list[AuditRow]:
    """Return audit rows for a user, newest first.

    `entity` filters to rows whose pre/post snapshot mentions the entity as
    subject or object (substring match on the JSON column — coarse but
    cheap, matches CLI ergonomics).
    `since` is an ISO date/datetime; only rows with `ts >= since` are returned.
    """
    sql = "SELECT * FROM knowledge_facts_audit WHERE user_id = ?"
    params: list = [user_id]
    if entity:
        ent = entity.strip().lower()
        sql += " AND (before_json LIKE ? OR after_json LIKE ?)"
        # Match `"subject": "X"` or `"object": "X"` and also tolerate the
        # JSON containing the bare token.
        like = f"%{ent}%"
        params.extend([like, like])
    if since:
        sql += " AND ts >= ?"
        params.append(since)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    return [
        AuditRow(
            id=r["id"], user_id=r["user_id"], fact_id=r["fact_id"], op=r["op"],
            before_json=r["before_json"], after_json=r["after_json"],
            source_task_id=r["source_task_id"], source_type=r["source_type"],
            ts=r["ts"],
        )
        for r in rows
    ]


def cleanup_old_audit_rows(
    conn: sqlite3.Connection,
    user_id: str,
    retention_days: int,
) -> int:
    """Delete audit rows older than `retention_days` for `user_id`.

    `retention_days <= 0` is a no-op (matches the cleanup_old_chunks
    convention). Wired into the unified retention sweep at 4× the
    user-level memory retention, so users can audit longer than they
    can recall.
    """
    if retention_days <= 0:
        return 0
    cutoff = (
        (datetime.now(timezone.utc) - timedelta(days=retention_days))
        .replace(tzinfo=None)
        .strftime("%Y-%m-%d %H:%M:%S")
    )
    cursor = conn.execute(
        "DELETE FROM knowledge_facts_audit WHERE user_id = ? AND ts < ?",
        (user_id, cutoff),
    )
    return cursor.rowcount or 0


def get_current_facts(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str | None = None,
    predicate: str | None = None,
) -> list[KnowledgeFact]:
    """Get all currently valid facts, optionally filtered."""
    today = date.today().isoformat()
    sql = f"SELECT * FROM knowledge_facts WHERE user_id = ? AND {CURRENT_FACT_SQL}"
    params: list = [user_id, today]

    if subject:
        sql += " AND subject = ?"
        params.append(_normalize(subject))
    if predicate:
        sql += " AND predicate = ?"
        params.append(_normalize(predicate))
    sql += " ORDER BY subject, predicate, created_at"
    return [_row_to_fact(row) for row in conn.execute(sql, params)]


def get_facts_as_of(
    conn: sqlite3.Connection,
    user_id: str,
    as_of: str,
    subject: str | None = None,
) -> list[KnowledgeFact]:
    """Get facts valid at a specific date."""
    sql = (
        "SELECT * FROM knowledge_facts WHERE user_id = ? "
        "AND (valid_from IS NULL OR valid_from <= ?) "
        f"AND {CURRENT_FACT_SQL}"
    )
    params: list = [user_id, as_of, as_of]

    if subject:
        sql += " AND subject = ?"
        params.append(_normalize(subject))

    sql += " ORDER BY subject, predicate, created_at"
    return [_row_to_fact(row) for row in conn.execute(sql, params)]


def get_entity_timeline(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
) -> list[KnowledgeFact]:
    """Get all facts (current + historical) for an entity, chronological."""
    subject = _normalize(subject)
    rows = conn.execute(
        "SELECT * FROM knowledge_facts "
        "WHERE user_id = ? AND subject = ? "
        "ORDER BY COALESCE(valid_from, created_at), created_at",
        (user_id, subject),
    )
    return [_row_to_fact(row) for row in rows]


def get_fact(conn: sqlite3.Connection, fact_id: int) -> KnowledgeFact | None:
    """Get a single fact by ID."""
    row = conn.execute(
        "SELECT * FROM knowledge_facts WHERE id = ?", (fact_id,)
    ).fetchone()
    return _row_to_fact(row) if row else None


def get_user_fact(
    conn: sqlite3.Connection, user_id: str, fact_id: int,
) -> KnowledgeFact | None:
    """One of `user_id`'s facts by ID, matched as `delete_fact` matches it."""
    row = conn.execute(
        "SELECT * FROM knowledge_facts WHERE id = ? AND user_id = ?",
        (fact_id, user_id),
    ).fetchone()
    return _row_to_fact(row) if row else None


def get_fact_count(conn: sqlite3.Connection, user_id: str) -> dict:
    """Count a user's facts by state: current, expired, superseded.

    `current` is counted by calling `get_current_facts` rather than by a
    second query of its own. The two-query version is what let the two
    definitions drift (ISSUE-472): this one asked `valid_until IS NULL`, so
    every fact carrying an expiry set in the *future* — which the extraction
    prompt sets routinely — was reported as historical, understating the live
    graph by 30% on the deployment that found it.

    The remainder splits on whether anything replaced the fact, which
    `total - current` used to merge. Supersession only ever happens to a
    non-temporary single-valued predicate, so a lapsed fact is superseded
    when its (subject, predicate) still holds a live value and expired when
    nothing does. That is derived from this table rather than from the
    `supersede` op in `knowledge_facts_audit` deliberately: the audit is
    retention-swept, so an audit-derived count would reclassify old
    superseded facts as expired once their rows aged out, and a number that
    moves because a log was pruned is the wrong shape for a health metric.

    That rule is a health metric rather than an audit, and it is wrong in
    two directions worth naming. `add_fact` only supersedes rows still
    current at the new value's start, so a fact ended by `invalidate_fact`
    and *then* followed by a new value under the same (subject, predicate) reads as
    superseded although nothing superseded it; and a genuinely superseded
    fact whose replacement was later hard-deleted, or has since lapsed
    itself, leaves no live key and reads as expired. Both need the audit
    trail to tell apart, which is the thing this deliberately does not
    depend on.

    Every row is classified once, against one snapshot, so the three buckets
    always sum to `total`. Reading the rows before the current set is what
    makes that hold: the two queries sample the table at different moments,
    and this way a fact written in between is absent from both rather than
    counted in one. Deciding lapsed-ness by *absence from the current set*
    rather than by a `valid_until <= today` query of its own is the same
    argument as the paragraph above — a second `date.today()` here would
    disagree with the one inside `get_current_facts` across a midnight
    rollover, and a fact expiring the next day would land in two buckets.

    Requires `conn.row_factory = sqlite3.Row`, as the module's other
    row-indexing readers do.
    """
    rows = conn.execute(
        "SELECT id, subject, predicate, temporary FROM knowledge_facts "
        "WHERE user_id = ?",
        (user_id,),
    ).fetchall()

    current = get_current_facts(conn, user_id)
    current_ids = {fact.id for fact in current}
    live_keys = {
        (fact.subject, fact.predicate)
        for fact in current
        if fact.predicate in SINGLE_VALUED_PREDICATES and not fact.temporary
    }

    current_count = 0
    expired = 0
    superseded = 0
    for row in rows:
        if row["id"] in current_ids:
            current_count += 1
        elif (
            not row["temporary"]
            and row["predicate"] in SINGLE_VALUED_PREDICATES
            and (row["subject"], row["predicate"]) in live_keys
        ):
            superseded += 1
        else:
            expired += 1

    return {
        "total": len(rows),
        "current": current_count,
        "expired": expired,
        "superseded": superseded,
    }


def _tokenize(text: str) -> set[str]:
    """Extract lowercase word tokens from text, splitting on non-alphanumeric."""
    import re
    return set(re.findall(r"[a-z0-9]+(?:_[a-z0-9]+)*", text.lower()))


def select_relevant_facts(
    facts: list[KnowledgeFact],
    prompt: str,
    user_id: str,
    max_facts: int = 0,
) -> list[KnowledgeFact]:
    """Filter facts to those relevant to the prompt.

    Always includes durable facts where the subject matches user_id (identity
    facts). User-subject facts whose predicate is in EPHEMERAL_PREDICATES
    (decisions, interests, one-off events — ISSUE-109) are demoted out of the
    always-on tier: they're included only if they match the prompt, like any
    third-party fact. Remaining facts are included if their subject or object
    appears as a token in the prompt text.

    When `max_facts > 0`, identity facts are kept whole — they are anchors and
    truncating them silently is the worst outcome. Up to `max_facts // 2`
    slots are reserved for identity facts when filling alongside matched
    facts; if identity alone exceeds the cap, identity wins and matched
    facts are dropped. Within matched, sort by `updated_at` desc so the most
    recently changed facts surface first; ties broken by `created_at` desc.
    """
    if not facts:
        return []

    prompt_tokens = _tokenize(prompt)
    user_id_lower = user_id.lower()

    identity: list[KnowledgeFact] = []
    matched: list[KnowledgeFact] = []

    for fact in facts:
        if fact.subject == user_id_lower and fact.predicate not in EPHEMERAL_PREDICATES:
            identity.append(fact)
            continue

        # Ephemeral user-subject facts and all third-party facts must earn
        # their place: included only if subject or object tokens appear in the
        # prompt.
        subject_tokens = _tokenize(fact.subject)
        object_tokens = _tokenize(fact.object)

        if subject_tokens & prompt_tokens or object_tokens & prompt_tokens:
            matched.append(fact)

    if max_facts <= 0:
        return identity + matched

    # Identity is sacred — never truncate it. If identity alone exceeds the
    # cap, return identity in full and drop everything else; the user's KG
    # state is over-budget and should be audited rather than silently clipped.
    if len(identity) >= max_facts:
        if matched:
            logger.debug(
                "KG facts truncated from prompt: %d matched dropped (identity at cap)",
                len(matched),
            )
        return identity

    # Otherwise, reserve up to half the cap for identity but use what's
    # actually there, and fill the rest with matched facts sorted by recency.
    matched.sort(
        key=lambda f: (f.updated_at or "", f.created_at or ""),
        reverse=True,
    )
    remaining = max_facts - len(identity)
    if len(matched) > remaining:
        logger.debug(
            "KG facts truncated from prompt: %d matched dropped (cap=%d)",
            len(matched) - remaining, max_facts,
        )
    return identity + matched[:remaining]


def format_facts_for_prompt(facts: list[KnowledgeFact]) -> str:
    """Format facts as a prompt section."""
    if not facts:
        return ""
    lines = []
    for f in facts:
        line = f"- {f.subject} {f.predicate} {f.object}"
        if f.valid_from:
            line += f" (since {f.valid_from})"
        if f.temporary:
            line += " [temporary]"
        lines.append(line)
    return "\n".join(lines)
