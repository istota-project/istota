"""Temporal knowledge graph — entity-relationship triples with validity windows.

Stores structured facts extracted from conversations. Each fact has a subject,
predicate, object triple with optional temporal bounds (valid_from, valid_until).

Single-valued predicates (works_at, lives_in, has_role) hold one permanent
value: a new one supersedes it. Every other predicate allows concurrent facts,
and `write_fact(replaces=...)` ends the ones a new fact corrects.

Temporary facts (e.g., "staying_in lisbon") coexist with permanent facts and
never trigger supersession.

`write_fact` is the one way in. It never declines a fact for resembling a
stored one: a near match is inserted and reported, and the same fact again
confirms the stored row (`last_confirmed_at`).

Mutations are also written to `knowledge_facts_audit` so users can inspect
why a fact ended up in (or got out of) the graph. Audit ops:

  - insert: a new fact landed in the table. `dropped_dates` in its
    `after_json` names the dates that were given and could not be read.
  - similar_kept: a new fact was stored although it is close to current ones,
    which `after_json` lists.
  - supersede: a fact ended because a new one took its place, as a
    single-valued predicate's next value or by `replaces`.
  - invalidate: an existing fact got `valid_until` set explicitly via
    invalidate_fact, with the caller's `reason` in `after_json`.
  - restated: a fact from a nightly pass was stated by the user, and has their
    `source_type` from then on. A plain confirmation writes no row.
  - delete: a row was hard-deleted.
  - rejected: a nightly fact entry, or its `replaces`, was not applied.
    `after_json` has the entry and the reason, and the row names no fact.
  - fuzzy_dedup_skip: written by earlier releases, which declined a near
    match instead of storing it.

`before_json` is null for `insert`, `similar_kept`, `rejected` and
`fuzzy_dedup_skip` (no prior row); for the others it captures the row's full
state before the mutation. `after_json` is the post-mutation state, or null
for a delete.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone

from istota.lib.date_parse import parse_loose_date
from istota.lib.sqlite_util import add_columns, savepoint
from istota.lib.text_match import fold_text

logger = logging.getLogger("istota.knowledge_graph")

SINGLE_VALUED_PREDICATES = frozenset({
    "works_at",
    "lives_in",
    "has_role",
})

TEMPORARY_PREDICATES = frozenset({
    "staying_in",
    "visiting",
})

# Predicates that name a point-in-time event (ISSUE-109). When the caller
# supplies no valid_until and the fact isn't temporary, stamp a default expiry
# so the event ages out of the current-fact view automatically. `decided` is
# deliberately excluded — durable decisions (lifestyle, direction, policy)
# legitimately persist, and the extractor prompt sets valid_until case-by-case
# for the short-lived ones.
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

# How many days a fact may go unconfirmed before `review_due` says so.
REVIEW_AFTER_DAYS = {
    "visiting": 14,
    "staying_in": 30,
    "has_status": 30,
    "has_scheduled_procedure": 30,
    "works_on": 45,
    "started": 45,
    "has_medical_workup": 60,
    "relates_to": 60,
    "decided": 120,
}
DEFAULT_REVIEW_AFTER_DAYS = 180

# Lasting attributes of a person. The user's own load into every prompt with
# personal memory, until due for review, which they are only if named above.
CORE_PREDICATES = frozenset({
    "lives_in",
    "works_at",
    "has_role",
    "has_family_member",
    "allergic_to",
    "has_condition",
    "speaks",
    "born_in",
    "grew_up_in",
    "has_citizenship",
    "prefers",
    "staying_in",
    "visiting",
})

# English words of three letters or more that do not say what a text is about,
# and the parts of a web address. `will` and `may` are left out, being names
# too; a common word in another language counts for little through its frequency.
_FUNCTION_WORDS = frozenset("""
    about after again against all already also always and another any anyone
    anything are away been before being below between both but can cannot com
    could did didn does doesn doing don each either else enough even ever every
    everyone everything few first for from gets get got had has hasn have haven
    her here him his how however http https into isn its just last least less
    let like lot made make makes many more most much must need needs never new
    next nobody not nothing now off once one ones only other others our out over
    own per please put same say says see several she should since some someone
    something still such than that the their them then there these they thing
    things this those three through today too two under until upon use used
    uses using very want wants was wasn way were what when where whether which
    while who whole whose why with within without would www yet you your
""".split())

# The "No longer true" list of a prompt: how many facts, and how long after
# their end one is still listed.
MAX_ENDED_FACTS = 5
ENDED_FACT_DAYS = 180

# Word-level Jaccard score at or above which two objects of one subject and
# predicate are reported as similar. Module level so that the tests can pin it:
# some are built on object pairs that straddle this value.
SIMILAR_OBJECT_THRESHOLD = 0.6

# The one definition of a current fact: no end, or an end after the day bound
# to its single `?`. Every reader and writer of "current" uses it, so none can
# drift the way the counter (ISSUE-472), `invalidate_fact` (ISSUE-1080) and
# supersession (ISSUE-1081) did by asking `valid_until IS NULL` alone.
# A fact whose start is still ahead is current. One replaced before it began,
# and so left with no day on which it holds, is not.
CURRENT_FACT_SQL = (
    "(valid_until IS NULL OR (valid_until > ? AND NOT "
    "COALESCE(superseded_by IS NOT NULL AND date(valid_from) >= valid_until, 0)))"
)

# When a fact was last confirmed; one never confirmed counts from its creation.
CONFIRMED_SQL = "COALESCE(last_confirmed_at, created_at)"

# Added to `knowledge_facts` after its first release, so an existing table may
# lack them. `db._run_migrations` and `schema.sql` carry the same three.
_ADDED_COLUMNS = {
    "last_confirmed_at": "TEXT",
    "superseded_by": "INTEGER",
    "reviewed_at": "TEXT",
}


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
    last_confirmed_at: str | None = None
    # Not a foreign key: `delete_fact` can remove the row it names.
    superseded_by: int | None = None
    reviewed_at: str | None = None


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
        last_confirmed_at=row["last_confirmed_at"],
        superseded_by=row["superseded_by"],
        reviewed_at=row["reviewed_at"],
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
            updated_at TEXT DEFAULT (datetime('now')),
            last_confirmed_at TEXT,
            superseded_by INTEGER,
            reviewed_at TEXT
        )
    """)
    add_columns(conn, "knowledge_facts", _ADDED_COLUMNS)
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


def _audit_json(value: KnowledgeFact | dict | None, **extra) -> str | None:
    """JSON-serialize a fact or a fact-shaped dict for audit storage."""
    if value is None:
        return None
    try:
        body = value if isinstance(value, dict) else asdict(value)
        return json.dumps({**body, **extra}, default=str)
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


@dataclass
class DuplicateMatch:
    """The stored fact a new one repeats, so that `write_fact` inserts nothing.

    `match_type` is `exact` (a current row with the same object) or `history`
    (the identical ended row). `candidate_ended` says the new fact had itself
    already ended.
    """
    fact: KnowledgeFact
    match_type: str
    candidate_ended: bool


@dataclass
class FactWrite:
    """What `write_fact` did."""
    outcome: str  # inserted | confirmed | refused
    fact_id: int | None  # the new row, or the stored one it repeats
    similar: list[KnowledgeFact] = field(default_factory=list)  # current near matches
    ended: list[int] = field(default_factory=list)  # facts this write superseded
    reason: str | None = None  # set when refused


def _lifetime(
    predicate: str, valid_from: str | None, valid_until: str | None, temporary: bool,
    today: str,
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
    if valid_until is None and not temporary and predicate in AUTO_EXPIRE_PREDICATES:
        anchor = date.fromisoformat(valid_from or today)
        valid_until = (anchor + timedelta(days=DEFAULT_EPHEMERAL_TTL_DAYS)).isoformat()
    return valid_until, temporary


def _ends_before_start(valid_from: str | None, valid_until: str | None) -> bool:
    return bool(valid_from and valid_until and valid_until < valid_from)


def _near_duplicate_kind(object_val: str, existing: str) -> str | None:
    """Which rule makes two objects of one predicate similar, if any.

    Callers compare objects only, after a predicate-equality gate. Comparing
    across predicates conflates opposing statements about the same object
    (`acquired arc desk lamp` vs `disposed_of arc desk lamp`).

    1. Token subset: one object's tokens are a subset of the other's. Catches
       "python" ⊂ "python 3" and "acme" ⊂ "acme corp"; rejects substring-only
       collisions like "tech_1" inside "tech_10".
    2. Word-level Jaccard ≥ SIMILAR_OBJECT_THRESHOLD.

    Neither can tell a correction from a rewording, so a match is reported
    and never decides a write.
    """
    if object_val and existing:
        new_tokens = set(object_val.split())
        existing_tokens = set(existing.split())
        if new_tokens and existing_tokens and (
            new_tokens <= existing_tokens or existing_tokens <= new_tokens
        ):
            return "token_subset"
    if _fact_similarity(object_val, existing) >= SIMILAR_OBJECT_THRESHOLD:
        return "jaccard"
    return None


@dataclass
class _Candidate:
    """A fact on its way in: cleaned, and compared with what is stored."""
    subject: str
    predicate: str
    object: str
    valid_from: str | None
    valid_until: str | None
    temporary: bool
    # Whether the caller gave a readable end, before a default or a cut.
    gave_end: bool
    dropped_dates: list[str]
    # A permanent, current value of a single-valued predicate.
    takes_slot: bool
    match: DuplicateMatch | None
    similar: list[KnowledgeFact]
    # Values of a single-valued predicate that begin later and leave this one over.
    later: list[KnowledgeFact]


def _read_candidate(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    *,
    valid_from: object,
    valid_until: object,
    temporary: bool,
    today: str,
    replaces: Sequence[int] = (),
) -> _Candidate:
    """Clean a new fact and find what it repeats and what it resembles. Read-only.

    The facts in `replaces` are out of the comparison: the write ends them.
    """
    subject = _normalize(subject)
    predicate = _normalize(predicate)
    object_val = _normalize(object_val)
    start, end = _clean_day(valid_from), _clean_day(valid_until)
    dropped = [
        name for name, given, day in (
            ("valid_from", valid_from, start), ("valid_until", valid_until, end),
        ) if given is not None and day is None
    ]
    gave_end = end is not None
    end, temporary = _lifetime(predicate, start, end, temporary, today)
    single = predicate in SINGLE_VALUED_PREDICATES and not temporary
    takes_slot = single and _open_on(end, today)

    current = [
        row for row in conn.execute(
            "SELECT * FROM knowledge_facts "
            "WHERE user_id = ? AND subject = ? AND predicate = ? "
            f"AND {CURRENT_FACT_SQL} ORDER BY id",
            (user_id, subject, predicate, today),
        ) if row["id"] not in replaces
    ]
    # Of several current rows with the same object, the longest-lived is the match.
    # Normalized again for rows stored before `_normalize` collapsed whitespace.
    exact = [r for r in current if _normalize(r["object"]) == object_val]
    later = []
    if takes_slot and not exact:
        # The slot is taken from the next value's start on, so this one ends there.
        later = [
            (day, _row_to_fact(r)) for r in current if not r["temporary"]
            and (day := _iso_day(r["valid_from"])) and (start or today) < day
            and (end is None or day < end)
        ]
        if later:
            end = min(day for day, _fact in later)

    is_history = not _open_on(end, today)
    if is_history:
        # A current row that began after this fact ended covers another period.
        current = [r for r in current if (_iso_day(r["valid_from"]) or "") <= end]
        exact = [r for r in current if _normalize(r["object"]) == object_val]

    match = None
    if exact:
        row = max(exact, key=lambda r: (r["valid_until"] is None, r["valid_until"] or ""))
        match = DuplicateMatch(_row_to_fact(row), "exact", is_history)
    elif is_history:
        # Not a unique index: that would be a schema change (ISSUE-1084).
        row = conn.execute(
            "SELECT * FROM knowledge_facts "
            "WHERE user_id = ? AND subject = ? AND predicate = ? AND object = ? "
            "AND valid_from IS ? AND valid_until = ?",
            (user_id, subject, predicate, object_val, start, end),
        ).fetchone()
        if row is not None and row["id"] not in replaces:
            match = DuplicateMatch(_row_to_fact(row), "history", True)

    # A permanent single value resembles nothing: it replaces the stored one,
    # or is history beside it (ISSUE-1195).
    similar = [] if single else [
        _row_to_fact(r) for r in current
        if r not in exact and _near_duplicate_kind(object_val, r["object"])
    ]
    return _Candidate(
        subject, predicate, object_val, start, end, temporary, gave_end, dropped,
        takes_slot, match, similar, [fact for _day, fact in later] if is_history else [],
    )


def find_duplicate(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    valid_from: str | None = None,
    valid_until: str | None = None,
    temporary: bool = False,
    replaces: Sequence[int] = (),
) -> DuplicateMatch | None:
    """The stored fact these arguments repeat, exactly. Read-only.

    None when `write_fact` would insert them, or refuses them for ending
    before they start. `similar_facts` has the near matches.
    """
    candidate = _read_candidate(
        conn, user_id, subject, predicate, object_val, valid_from=valid_from,
        valid_until=valid_until, temporary=temporary, today=date.today().isoformat(),
        replaces=replaces,
    )
    if _ends_before_start(candidate.valid_from, candidate.valid_until):
        return None
    return candidate.match


def similar_facts(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    *,
    valid_from: str | None = None,
    valid_until: str | None = None,
    temporary: bool = False,
) -> list[KnowledgeFact]:
    """The current facts `write_fact` would report as near matches. Read-only."""
    return _read_candidate(
        conn, user_id, subject, predicate, object_val, valid_from=valid_from,
        valid_until=valid_until, temporary=temporary, today=date.today().isoformat(),
    ).similar


def later_values(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    *,
    valid_from: str | None = None,
    valid_until: str | None = None,
    replaces: Sequence[int] = (),
) -> list[KnowledgeFact]:
    """The stored values that begin after this one and leave it over by today. Read-only.

    Only for a single-valued predicate. `write_fact` stores such a fact as the
    value from before them, so they stay current: right for an earlier home,
    and wrong when the stored value was the mistake.
    """
    return _read_candidate(
        conn, user_id, subject, predicate, object_val, valid_from=valid_from,
        valid_until=valid_until, temporary=False, today=date.today().isoformat(),
        replaces=replaces,
    ).later


def gives_other_dates(
    fact: KnowledgeFact, valid_from: object, valid_until: object,
) -> bool:
    """Whether a start or end given with the same fact is not the stored one's.

    `write_fact` confirms such a fact and does not store the dates. One that
    was not given, or cannot be read, says nothing.
    """
    return any(
        (day := _clean_day(given)) is not None and day != _iso_day(stored)
        for given, stored in (
            (valid_from, fact.valid_from), (valid_until, fact.valid_until),
        )
    )


def write_fact(
    conn: sqlite3.Connection,
    user_id: str,
    subject: str,
    predicate: str,
    object_val: str,
    *,
    valid_from: str | None = None,
    valid_until: str | None = None,
    temporary: bool = False,
    confidence: float = 1.0,
    source_task_id: int | None = None,
    source_type: str = "extracted",
    replaces: Sequence[int] = (),
    refresh: bool = True,
) -> FactWrite:
    """Store a fact, or confirm the one it repeats. The commit is the caller's.

    - A date that cannot be read is dropped, and named in the audit row.
    - `replaces` ends those facts and points them at this one. Each must be a
      current fact of the user, or nothing is written.
    - The same fact, still current, is confirmed when `refresh` is true, and
      takes the caller's `source_type` if it had come from a nightly pass. The
      default end of an auto-expiring one moves later with it. No restatement
      clears or changes an end otherwise; that takes `replaces`.
    - A fact that has already ended is history. It repeats an identical ended
      row, or a current one that began by the time it ended, and never ends
      a current fact by itself.
    - A near match is stored, and both are reported.
    - A permanent single-valued fact ends the other values current at its
      start that began by then, and itself ends where a later one begins.
    """
    today = date.today().isoformat()
    with savepoint(conn, "kg_write_fact"):
        new = _read_candidate(
            conn, user_id, subject, predicate, object_val, valid_from=valid_from,
            valid_until=valid_until, temporary=temporary, today=today, replaces=replaces,
        )
        if _ends_before_start(new.valid_from, new.valid_until):
            logger.warning(
                "Skipping a knowledge fact that ends before it starts (%s, %s)",
                new.valid_from, new.valid_until,
            )
            return FactWrite("refused", None, new.similar, reason="ends_before_start")
        replaced, refusal = _plan_replacements(conn, user_id, replaces, new.valid_from, today)
        if refusal is not None:
            return FactWrite("refused", None, new.similar, reason=refusal[0])

        # Ended before the insert: `idx_kf_unique_current` allows one open row
        # per object, and a replaced fact can have the new one's.
        ended = replaced
        if new.match is None and new.takes_slot:
            ended = ended + _superseded_rows(conn, user_id, new, today, replaces)
        for row, day in ended:
            conn.execute(
                "UPDATE knowledge_facts SET valid_until = ?, updated_at = datetime('now') "
                "WHERE id = ?",
                (day, row["id"]),
            )

        if new.match is not None:
            outcome, fact_id = "confirmed", new.match.fact.id
            # Naming a past period says nothing about whether the fact still holds.
            names_the_past = new.gave_end and new.match.candidate_ended
            if refresh and new.match.match_type == "exact" and not names_the_past:
                _confirm(
                    conn, new.match.fact, None if new.gave_end else new.valid_until,
                )
                if new.match.fact.source_type == "extracted" != source_type:
                    _restate(conn, new.match.fact, source_type, source_task_id)
        else:
            outcome, fact_id = _insert_fact(
                conn, user_id, new, confidence, source_task_id, source_type,
            )

        for row, _day in ended:
            conn.execute(
                "UPDATE knowledge_facts SET superseded_by = ? WHERE id = ?",
                (fact_id, row["id"]),
            )
            _write_audit_row(
                conn, user_id, row["id"], "supersede",
                before_json=_audit_json(_row_to_fact(row)),
                after_json=_audit_json(get_fact(conn, row["id"])),
                source_task_id=source_task_id,
                source_type=source_type,
            )
    return FactWrite(outcome, fact_id, new.similar, [row["id"] for row, _day in ended])


def _plan_replacements(
    conn: sqlite3.Connection,
    user_id: str,
    replaces: Sequence[int],
    new_start: str | None,
    today: str,
) -> tuple[list[tuple[sqlite3.Row, str]], tuple[str, str] | None]:
    """`(rows with the day each ends, None)`, or `([], (reason, text))`. Read-only.

    The text is the one `invalidation_refusal` has for the same fact and day.
    """
    planned = []
    for fact_id in dict.fromkeys(replaces):
        row = conn.execute(
            f"SELECT * FROM knowledge_facts WHERE id = ? AND user_id = ? AND {CURRENT_FACT_SQL}",
            (fact_id, user_id, today),
        ).fetchone()
        if row is None:
            return [], (
                "replaces_not_current", f"Fact {fact_id} not found or no longer current",
            )
        old_start = _iso_day(row["valid_from"]) or ""
        ended = new_start if new_start and new_start >= old_start else today
        if not _open_on(row["valid_until"], ended):
            ended = row["valid_until"]  # over by then on its own
        elif (text := _plan_invalidation(conn, user_id, fact_id, ended, today)[1]) is not None:
            # Current, and open past that day: what is left is a later start.
            return [], ("replaces_not_started", text)
        planned.append((row, ended))
    return planned, None


def replacement_refusal(
    conn: sqlite3.Connection,
    user_id: str,
    replaces: Sequence[int],
    valid_from: str | None = None,
) -> str | None:
    """Why `write_fact` would refuse this `replaces`, or None if it would not.

    For a caller that asks before it queues the write, as
    `invalidation_refusal` is.
    """
    refusal = _plan_replacements(
        conn, user_id, replaces, _clean_day(valid_from), date.today().isoformat(),
    )[1]
    return refusal[1] if refusal else None


def _superseded_rows(
    conn: sqlite3.Connection, user_id: str, new: _Candidate, today: str,
    replaces: Sequence[int],
) -> list[tuple[sqlite3.Row, str]]:
    """The other values a new one takes a single-valued slot from, and when."""
    new_start = new.valid_from or today
    # A different value still current at the new start is replaced, whether or
    # not it carried an end of its own (ISSUE-1081). The same value is never
    # cut short by itself: an ended row of it is history.
    rows = conn.execute(
        "SELECT * FROM knowledge_facts "
        "WHERE user_id = ? AND subject = ? AND predicate = ? AND object != ? "
        f"AND {CURRENT_FACT_SQL} AND temporary = 0",
        (user_id, new.subject, new.predicate, new.object, new_start),
    ).fetchall()
    # Closing a value at the new start must not end it before its own start
    # (ISSUE-1082). Equal starts are a correction and close empty; an
    # unreadable start counts as earlier.
    return [
        (row, new_start) for row in rows
        if row["id"] not in replaces and (_iso_day(row["valid_from"]) or "") <= new_start
    ]


def confirm_fact(conn: sqlite3.Connection, user_id: str, fact_id: int) -> bool:
    """Record that one of `user_id`'s current facts was stated again.

    The same as writing it again without dates. False when the fact is not
    the user's or no longer current.
    """
    today = date.today().isoformat()
    stored = get_user_fact(conn, user_id, fact_id)
    if stored is None or not _open_on(stored.valid_until, today):
        return False
    default_end, _ = _lifetime(stored.predicate, None, None, stored.temporary, today)
    _confirm(conn, stored, default_end)
    return True


def _confirm(conn: sqlite3.Connection, stored: KnowledgeFact, default_end: str | None) -> None:
    """Record that a fact was stated again, and move a default end later."""
    end = stored.valid_until
    if end is not None and default_end and stored.predicate in AUTO_EXPIRE_PREDICATES:
        # An end stored before dates were checked may be no day at all.
        day = _iso_day(end)
        if day is None or day < default_end:
            end = default_end
    conn.execute(
        "UPDATE knowledge_facts SET last_confirmed_at = datetime('now'), valid_until = ?, "
        "updated_at = datetime('now') WHERE id = ?",
        (end, stored.id),
    )


def _restate(
    conn: sqlite3.Connection, stored: KnowledgeFact, source_type: str,
    source_task_id: int | None,
) -> None:
    """Record that a fact a nightly pass found is now the user's word, which an
    unattended pass may not end. Never the other way round."""
    conn.execute(
        "UPDATE knowledge_facts SET source_type = ? WHERE id = ?", (source_type, stored.id),
    )
    _write_audit_row(
        conn, stored.user_id, stored.id, "restated",
        before_json=_audit_json(stored),
        after_json=_audit_json(get_fact(conn, stored.id)),
        source_task_id=source_task_id,
        source_type=source_type,
    )


def _insert_fact(
    conn: sqlite3.Connection,
    user_id: str,
    new: _Candidate,
    confidence: float,
    source_task_id: int | None,
    source_type: str,
) -> tuple[str, int]:
    """Insert the row with its audit trail. Returns the outcome and the fact's id."""
    cursor = conn.execute(
        "INSERT OR IGNORE INTO knowledge_facts "
        "(user_id, subject, predicate, object, valid_from, valid_until, "
        "temporary, confidence, source_task_id, source_type) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, new.subject, new.predicate, new.object, new.valid_from, new.valid_until,
         int(new.temporary), confidence, source_task_id, source_type),
    )
    if cursor.rowcount == 0:
        # The unique index caught a row that landed after the comparison.
        row = conn.execute(
            "SELECT id FROM knowledge_facts WHERE user_id = ? AND subject = ? "
            "AND predicate = ? AND object = ? AND valid_until IS NULL",
            (user_id, new.subject, new.predicate, new.object),
        ).fetchone()
        return "confirmed", row["id"]

    new_id = cursor.lastrowid
    extra = {"dropped_dates": new.dropped_dates} if new.dropped_dates else {}
    _write_audit_row(
        conn, user_id, new_id, "insert",
        before_json=None,
        after_json=_audit_json(get_fact(conn, new_id), **extra),
        source_task_id=source_task_id,
        source_type=source_type,
    )
    if new.similar:
        _write_audit_row(
            conn, user_id, new_id, "similar_kept",
            before_json=None,
            after_json=_audit_json({
                "subject": new.subject,
                "predicate": new.predicate,
                "object": new.object,
                "similar": [
                    {"id": f.id, "object": f.object,
                     "match_type": _near_duplicate_kind(new.object, f.object)}
                    for f in new.similar
                ],
            }),
            source_task_id=source_task_id,
            source_type=source_type,
        )
    return "inserted", new_id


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
    """`write_fact` for a caller that only asks whether a row was added.

    Returns the new fact's ID, or None when it repeats a stored one or is
    refused.
    """
    write = write_fact(
        conn, user_id, subject, predicate, object_val, valid_from=valid_from,
        valid_until=valid_until, temporary=temporary, confidence=confidence,
        source_task_id=source_task_id, source_type=source_type,
    )
    return write.fact_id if write.outcome == "inserted" else None


def confirmed_day(fact: KnowledgeFact) -> str | None:
    """The day a fact was last confirmed, as `CONFIRMED_SQL` reads it."""
    return _iso_day(fact.last_confirmed_at or fact.created_at)


def review_due(fact: KnowledgeFact, today: str) -> bool:
    """Whether nobody has confirmed this fact for longer than its kind may go.

    Changes nothing and says nothing about whether the fact is still true. A
    fact with no readable day counts as due.
    """
    limit = REVIEW_AFTER_DAYS.get(fact.predicate)
    if limit is None:
        if fact.predicate in CORE_PREDICATES:
            return False
        limit = DEFAULT_REVIEW_AFTER_DAYS
    confirmed = confirmed_day(fact)
    if confirmed is None:
        return True
    return date.fromisoformat(today) - date.fromisoformat(confirmed) >= timedelta(days=limit)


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

    `write_fact` stores days only, but rows from earlier releases hold the
    text as it was given, so `April 2026` must not read as a day after every
    date, and `2026-12-05T08:00` is 2026-12-05.
    """
    if not value:
        return None
    head = str(value)[:10]
    return head if parse_loose_date(head) == head else None


_DAY_AND_TIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}.*", re.ASCII | re.DOTALL)


def _clean_day(value: object) -> str | None:
    """The ISO day a caller's date names, or None. Takes any type, raises nothing."""
    text = str(value).strip() if isinstance(value, (str, date)) else ""
    timed = _DAY_AND_TIME.fullmatch(text)
    return parse_loose_date(timed.group(1) if timed else text)


def is_current(fact: KnowledgeFact) -> bool:
    """Whether a fact just read has not ended."""
    return _open_on(fact.valid_until, date.today().isoformat())


def _open_on(valid_until: str | None, day: str) -> bool:
    """`CURRENT_FACT_SQL` for a fact not yet in the table."""
    return valid_until is None or valid_until > day


def _plan_invalidation(
    conn: sqlite3.Connection,
    user_id: str,
    fact_id: int,
    ended: str | None,
    today: str | None = None,
) -> tuple[str | None, str | None]:
    """`(end to write, None)`, or `(None, why not)`.

    A fact that has not started cannot be ended before it starts, and ending
    it on its start would leave it current until then, since "current" does
    not read `valid_from`; withdrawing one is `delete-fact`.
    """
    today = today or date.today().isoformat()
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
    superseded_by: int | None = None,
    reason: str | None = None,
) -> bool:
    """Mark one of `user_id`'s facts as no longer valid. Returns True if updated.

    Another user's fact answers False, the same as a missing one, so the
    call cannot test whether an id is in use (ISSUE-875). Every other
    refusal is the one `invalidation_refusal` names. `superseded_by` is the
    fact that took its place; `reason` goes into the audit row.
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
        "UPDATE knowledge_facts SET valid_until = ?, "
        "superseded_by = COALESCE(?, superseded_by), updated_at = datetime('now') "
        f"WHERE id = ? AND user_id = ? AND {CURRENT_FACT_SQL}",
        (ended, superseded_by, fact_id, user_id, max(date.today().isoformat(), ended)),
    )
    if cursor.rowcount > 0 and before_row is not None:
        extra = {"reason": reason} if reason else {}
        _write_audit_row(
            conn, user_id, fact_id, "invalidate",
            before_json=_audit_json(_row_to_fact(before_row)),
            after_json=_audit_json(get_fact(conn, fact_id), **extra),
            source_task_id=source_task_id,
            source_type=None,
        )
    return cursor.rowcount > 0


def audit_rejected(
    conn: sqlite3.Connection, user_id: str, reject: dict, source_task_id: int | None = None,
) -> None:
    """Record an entry that was not applied. No `fact_id`: it may be anybody's."""
    _write_audit_row(
        conn, user_id, None, "rejected",
        before_json=None, after_json=_audit_json(reject),
        source_task_id=source_task_id, source_type="extracted",
    )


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
            before_json=_audit_json(before_fact),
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
    two directions worth naming. A new value only supersedes rows still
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


# A day, a count or a year, which any two texts can share.
_BARE_NUMBER = re.compile(r"\d{1,2}|(?:19|20)\d\d")


def _match_tokens(text: str) -> set[str]:
    """The words of a request or a fact that one is matched to the other by."""
    return {
        word for word in re.findall(r"\w+", fold_text(text))
        if (len(word) >= 3 or any(c.isdigit() for c in word)) and word not in _FUNCTION_WORDS
        and not _BARE_NUMBER.fullmatch(word)
    }


def _best_matches(
    facts: Sequence[KnowledgeFact], request: str, pool: Sequence[KnowledgeFact],
) -> list[KnowledgeFact]:
    """The facts that share a word with the request, best first.

    Compared with the subject and the object, not the predicate. A shared word
    counts for more the fewer facts of `pool` have it. A tie goes to the more
    recently confirmed fact.
    """
    wanted = _match_tokens(request)
    if not wanted:
        return []
    shared = {}
    for fact in pool:
        # The user's own id is in every fact about them, and can be a common word.
        about = "" if fact.subject == _normalize(fact.user_id) else fact.subject
        shared[fact.id] = wanted & _match_tokens(f"{about} {fact.object}")
    counts = Counter(word for words in shared.values() for word in words)
    scored = []
    for fact in facts:
        if words := shared[fact.id]:
            score = math.fsum(math.log(1 + len(pool) / counts[word]) for word in words)
            scored.append((score, fact.last_confirmed_at or fact.created_at or "", fact.id, fact))
    scored.sort(key=lambda row: row[:3], reverse=True)
    return [row[-1] for row in scored]


def select_relevant_facts(
    facts: list[KnowledgeFact],
    prompt: str,
    user_id: str,
    max_facts: int = 0,
) -> list[KnowledgeFact]:
    """The facts a prompt loads: the user's core facts, then the best matches.

    Core facts are the user's own under `CORE_PREDICATES`, unless due for
    review. They are never cut. Every other fact has to share a word with the
    request, and gets the places the core leaves, at least half of
    `max_facts`. `max_facts <= 0` is no limit.
    """
    today = date.today().isoformat()
    owner = _normalize(user_id)
    core = [
        f for f in facts
        if f.subject == owner and f.predicate in CORE_PREDICATES and not review_due(f, today)
    ]
    core_ids = {f.id for f in core}
    matched = _best_matches([f for f in facts if f.id not in core_ids], prompt, facts)
    if max_facts > 0:
        places = max(max_facts - len(core), max_facts // 2)
        if len(matched) > places:
            logger.debug(
                "KG facts truncated from prompt: %d matched dropped (cap=%d)",
                len(matched) - places, max_facts,
            )
        matched = matched[:places]
    return core + matched


def _flat(value: object) -> str:
    """A stored value on one line. Its text can be a stranger's, and rows from
    earlier releases keep the line breaks they were given."""
    return " ".join(str(value or "").split())


def _statement(fact: KnowledgeFact) -> str:
    return f"{_flat(fact.subject)} {_flat(fact.predicate)} {_flat(fact.object)}"


def _interval_notes(fact: KnowledgeFact, today: str) -> list[str]:
    notes = []
    start, end = _iso_day(fact.valid_from), _iso_day(fact.valid_until)
    if fact.valid_from:
        notes.append(f"{'from' if start and start > today else 'since'} {start or _flat(fact.valid_from)}")
    if fact.valid_until:
        notes.append(f"until {end or _flat(fact.valid_until)}")
    return notes


def _fact_line(fact: KnowledgeFact, today: str) -> str:
    notes = _interval_notes(fact, today)
    if confirmed := confirmed_day(fact):
        due = review_due(fact, today)
        notes.append(f"{'not confirmed since' if due else 'confirmed'} {confirmed}")
    line = f"- [#{fact.id}] {_statement(fact)}"
    if notes:
        line += f" ({', '.join(notes)})"
    return line + " [temporary]" if fact.temporary else line


def format_facts_for_prompt(facts: Sequence[KnowledgeFact], today: str | None = None) -> str:
    """One line per fact, the same for every reader.

    `not confirmed since` marks a fact due for review.
    """
    today = today or date.today().isoformat()
    return "\n".join(_fact_line(f, today) for f in facts)


def ended_facts(conn: sqlite3.Connection, user_id: str, since: str) -> list[KnowledgeFact]:
    """Facts that somebody ended or replaced since that day, latest first.

    Not the ones that ran out by themselves or were stored as history, and
    not a statement that is current again. Nor what an earlier release
    superseded under a predicate that holds several values: it kept one
    `has_status` for a subject, so an unrelated note ended the last. A row
    replaced since then has `superseded_by`.
    """
    today = date.today().isoformat()
    rows = conn.execute(
        "SELECT * FROM knowledge_facts "
        "WHERE user_id = ? AND valid_until >= ? AND valid_until <= ? "
        "AND (superseded_by IS NOT NULL OR id IN ("
        "SELECT fact_id FROM knowledge_facts_audit "
        "WHERE user_id = ? AND (op = 'invalidate' OR (op = 'supersede' "
        f"AND predicate IN ({', '.join('?' * len(SINGLE_VALUED_PREDICATES))}))))) "
        "AND (subject, predicate, object) NOT IN ("
        "SELECT subject, predicate, object FROM knowledge_facts "
        f"WHERE user_id = ? AND {CURRENT_FACT_SQL}) "
        "ORDER BY valid_until DESC, id DESC",
        (user_id, since, today, user_id, *SINGLE_VALUED_PREDICATES, user_id, today),
    )
    latest: dict[tuple[str, str, str], KnowledgeFact] = {}
    for fact in map(_row_to_fact, rows):
        latest.setdefault((fact.subject, fact.predicate, fact.object), fact)
    return list(latest.values())


def _holds_instead(
    conn: sqlite3.Connection, fact: KnowledgeFact, today: str,
) -> KnowledgeFact | None:
    """The fact that holds in this one's place, through later replacements."""
    seen: set[int] = set()
    while (next_id := fact.superseded_by) is not None and next_id not in seen:
        seen.add(next_id)
        successor = get_user_fact(conn, fact.user_id, next_id)
        if successor is None:
            return None
        if _open_on(successor.valid_until, today):
            started = (_iso_day(successor.valid_from) or "") <= today
            return successor if started else None
        fact = successor
    return None


def _ended_text(conn: sqlite3.Connection, fact: KnowledgeFact, today: str) -> str:
    ended = _iso_day(fact.valid_until) or _flat(fact.valid_until)
    how = "dropped before it began" if ended > today else f"ended {ended}"
    line = f"{_statement(fact)}, {how}"
    now = _holds_instead(conn, fact, today)
    if now is None:
        return line
    subject = "" if now.subject == fact.subject else f"{_flat(now.subject)} "
    return f"{line}, now: {subject}{_flat(now.predicate)} {_flat(now.object)}"


def changed_fact_lines(
    conn: sqlite3.Connection, user_id: str, fact_ids: Sequence[int],
) -> list[str]:
    """How the user's facts with these ids stand now, one line each.

    Without ids and confirmation days, since the reader writes some of it into
    `USER.md`. A statement that is over and also current, because only its
    dates were corrected, has the current line alone.
    """
    today = date.today().isoformat()
    current = {f.id: f for f in get_current_facts(conn, user_id)}
    standing = {(f.subject, f.predicate, f.object) for f in current.values()}
    lines = []
    for fact_id in dict.fromkeys(fact_ids):
        if fact := current.get(fact_id):
            notes = _interval_notes(fact, today)
            lines.append(f"Stored: {_statement(fact)}" + (f" ({', '.join(notes)})" if notes else ""))
            continue
        fact = get_user_fact(conn, user_id, fact_id)
        if fact and (fact.subject, fact.predicate, fact.object) not in standing:
            lines.append(f"Ended: {_ended_text(conn, fact, today)}")
    return lines


def known_facts_block(
    conn: sqlite3.Connection,
    user_id: str,
    request: str,
    *,
    max_facts: int,
    recalled: str | None = None,
    can_edit: bool = True,
) -> str | None:
    """The body of a prompt's `## Known facts`, or None with nothing stored.

    The order is rules, core, matched, ended, since a prompt over its memory
    cap loses the end first. `recalled` is the text of the passages in the
    same prompt: an ended fact whose object they mention is listed after those
    the request names. `can_edit` is whether the task has the `memory_search` CLI.
    """
    today = date.today()
    current = get_current_facts(conn, user_id)
    shown = select_relevant_facts(current, request, user_id, max_facts)
    over = ended_facts(conn, user_id, (today - timedelta(days=ENDED_FACT_DAYS)).isoformat())
    ended = _best_matches(over, request, over)
    if recalled:
        told = _match_tokens(recalled)
        named = {f.id for f in ended}
        ended += [
            f for f in over
            if f.id not in named and (words := _match_tokens(f.object)) and words <= told
        ]
    ended = ended[:MAX_ENDED_FACTS]

    rules = []
    if shown or ended:
        rules.append(
            "What the user says now comes first, then the most recently confirmed fact, "
            "then recalled passages."
        )
    if shown and can_edit:
        rules.append("If the user contradicts a fact below, correct it by its id.")
    if hidden := len(current) - len(shown):
        one = hidden == 1
        rules.append(
            f"{hidden} stored {'fact is' if one else 'facts are'} not shown here"
            + (f"; `istota-skill memory_search facts` lists {'it' if one else 'them'}." if can_edit else ".")
        )
    parts = [" ".join(rules), format_facts_for_prompt(shown, today.isoformat())]
    if ended:
        parts.append("No longer true, whatever an older passage says:\n" + "\n".join(
            f"- {_ended_text(conn, f, today.isoformat())}" for f in ended
        ))
    return "\n\n".join(part for part in parts if part) or None
