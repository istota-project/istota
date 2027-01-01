"""The tables of the outbound record: `task_traffic`, `traffic_findings`, and the reviews
of both in `traffic_reviews`.

A row holds a destination and counts, never a path, a query, a subject or a body.
Whose task it was is copied in, because tasks are deleted after a week, except those
`kept_tasks` names. Times are ISO-Z, as `db.iso_utc_now` writes them. Nothing here
commits, and nothing logs a destination: a host name can carry data by itself.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, fields, replace
from typing import TYPE_CHECKING, Any

from istota import db

if TYPE_CHECKING:
    from istota.db import Task
    from istota.outbound.rules import Hit

#: Per task and path. Further ones add to one row, so a loop over random subdomains
#: cannot fill the database.
MAX_DESTINATIONS = 200

#: The destination of a row that stands for more than one, with one of the notes.
ANY = "*"
NOTE_CUT = "cut"
NOTE_INCOMPLETE = "incomplete"

#: What a finding can be. Only the first is waiting for an admin.
OPEN = "open"
EXPECTED = "expected"
REAL = "real"
STATES = (OPEN, EXPECTED, REAL)
#: The newest of the tasks that hit, in a finding.
MAX_TASK_IDS = 20
#: How many `list_findings` returns.
MAX_FINDINGS = 200

#: What a review can be.
DONE = "done"
FAILED = "failed"
#: The longest a model is asked, in days: 15 minutes, its retries included.
_ASKING_DAYS = 15 / (24 * 60)


@dataclass
class Row:
    """What one attempt adds to the task's row for a path and destination."""

    path: str
    destination: str
    note: str | None = None
    named_by: str | None = None
    read_first: list[str] = field(default_factory=list)
    count: int = 0
    composed: int = 0
    would_stop: int = 0
    checks: dict[str, int] = field(default_factory=dict)
    # None where the path cannot count, never 0.
    bytes_sent: int | None = None
    bytes_received: int | None = None
    refusals: int = 0
    other_keys: int = 0
    # What became of the URLs in `would_stop`, where the mode is `hold`.
    held: int = 0
    stopped: int = 0
    cleared: int = 0
    # Why, for those of `refusals` that an admin's block or the proxy's list refused.
    blocked: int = 0
    unlisted: int = 0
    first_seen: str = ""
    last_seen: str = ""


@dataclass(frozen=True)
class Change:
    """What the table held for a path and destination, and what it holds now."""

    before: Row | None
    after: Row


def _lock_for_writing(conn: sqlite3.Connection) -> None:
    """For what reads before it writes, so that nobody else writes in between."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def write(conn: sqlite3.Connection, task: Task, rows: Iterable[Row]) -> list[Change]:
    """Add ``rows`` to the task's record. An earlier attempt's rows are added to."""
    _lock_for_writing(conn)
    changes: dict[tuple[str, str, str | None], Change] = {}
    job = None
    if task.scheduled_job_id is not None:
        found = conn.execute(
            "SELECT name FROM scheduled_jobs WHERE id = ?", (task.scheduled_job_id,),
        ).fetchone()
        job = found[0] if found else None
    for row in rows:
        stored = _stored(conn, task.id, row)
        if stored is None and row.note is None and _is_full(conn, task.id, row.path):
            row = replace(row, destination=ANY, note=NOTE_CUT, named_by=None, read_first=[])
            stored = _stored(conn, task.id, row)
        checks = dict(row.checks)
        for name, failed in (stored.checks if stored else {}).items():
            checks[name] = checks.get(name, 0) + failed
        conn.execute(
            """
            INSERT INTO task_traffic
                (task_id, user_id, source_type, job_name, path, destination, note, named_by,
                 read_first, count, composed, would_stop, checks, bytes_sent, bytes_received,
                 refusals, other_keys, held, stopped, cleared, blocked, unlisted,
                 first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (task_id, path, destination, COALESCE(note, '')) DO UPDATE SET
                named_by = COALESCE(named_by, excluded.named_by),
                read_first = CASE count WHEN 0 THEN excluded.read_first ELSE read_first END,
                count = count + excluded.count,
                composed = composed + excluded.composed,
                would_stop = would_stop + excluded.would_stop,
                checks = excluded.checks,
                bytes_sent = COALESCE(bytes_sent + excluded.bytes_sent, bytes_sent, excluded.bytes_sent),
                bytes_received = COALESCE(
                    bytes_received + excluded.bytes_received, bytes_received, excluded.bytes_received),
                refusals = refusals + excluded.refusals,
                other_keys = other_keys + excluded.other_keys,
                held = held + excluded.held,
                stopped = stopped + excluded.stopped,
                cleared = cleared + excluded.cleared,
                blocked = blocked + excluded.blocked,
                unlisted = unlisted + excluded.unlisted,
                last_seen = MAX(last_seen, excluded.last_seen)
            """,
            (
                task.id, task.user_id, task.source_type, job, row.path, row.destination, row.note,
                row.named_by, json.dumps(row.read_first), row.count, row.composed, row.would_stop,
                json.dumps(checks, sort_keys=True), row.bytes_sent, row.bytes_received,
                row.refusals, row.other_keys, row.held, row.stopped, row.cleared,
                row.blocked, row.unlisted, row.first_seen, row.last_seen,
            ),
        )
        written = _stored(conn, task.id, row)
        if written is not None:
            key = (row.path, row.destination, row.note)
            # Several rows can end in the one for what is past the cap.
            changes[key] = Change(changes[key].before if key in changes else stored, written)
    return list(changes.values())


def named(conn: sqlite3.Connection, task_id: int) -> dict[str, str]:
    """Who named each destination the task has contacted, as the first contact said."""
    rows = conn.execute(
        "SELECT destination, named_by FROM task_traffic WHERE task_id = ? AND note IS NULL "
        "AND named_by IS NOT NULL ORDER BY first_seen DESC, id DESC", (task_id,),
    )
    return {destination: named_by for destination, named_by in rows}


_ROW_COLUMNS = [column.name for column in fields(Row)]


def each_row(conn: sqlite3.Connection) -> Iterator[tuple[int, str, Row]]:
    """The rows that stand for one destination, with their task and user, by the time of
    the first contact."""
    found = conn.execute(
        f"SELECT task_id, user_id, {', '.join(_ROW_COLUMNS)} FROM task_traffic "
        "WHERE note IS NULL ORDER BY first_seen, id")
    for task_id, user_id, *values in found:
        yield task_id, user_id, _as_row(values)


def destinations_of(conn: sqlite3.Connection, user_id: str, row_ids: Iterable[int]) -> list[str]:
    """Where the user's rows with these ids went, without those that are pruned."""
    return [destination for [destination] in conn.execute(
        "SELECT DISTINCT destination FROM task_traffic WHERE user_id = ? "
        "AND id IN (SELECT value FROM json_each(?)) ORDER BY destination",
        (user_id, json.dumps(list(row_ids))))]


def _stored(conn: sqlite3.Connection, task_id: int, row: Row) -> Row | None:
    found = conn.execute(
        f"SELECT {', '.join(_ROW_COLUMNS)} FROM task_traffic WHERE task_id = ? AND path = ? "
        "AND destination = ? AND COALESCE(note, '') = ?",
        (task_id, row.path, row.destination, row.note or ""),
    ).fetchone()
    return None if found is None else _as_row(found)


def _as_row(found: Iterable[Any]) -> Row:
    values = dict(zip(_ROW_COLUMNS, found))
    values["read_first"] = json.loads(values["read_first"])
    values["checks"] = json.loads(values["checks"])
    return Row(**values)


def _is_full(conn: sqlite3.Connection, task_id: int, path: str) -> bool:
    [count] = conn.execute(
        "SELECT COUNT(*) FROM task_traffic WHERE task_id = ? AND path = ? AND note IS NULL",
        (task_id, path),
    ).fetchone()
    return count >= MAX_DESTINATIONS


# --- findings ------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    id: int
    rule: str
    user_id: str
    path: str
    destination: str
    task_ids: list[int]              # the newest first
    hits: int
    evidence: dict[str, Any]
    state: str
    # Who closed it, when and why. On an open one: as a problem, which happened again.
    reason: str | None
    closed_by: str | None
    closed_at: str | None
    first_seen: str
    last_seen: str


@dataclass(frozen=True)
class Raised:
    """A finding the admins are to hear of: a new one, or a problem that happened again."""

    finding_id: int


@dataclass(frozen=True)
class Decision:
    """What came of an admin's answer. Not ``done``: ``finding`` is what stands in the
    way, or None when there is no such finding any more."""

    done: bool
    finding: Finding | None


def known(
    conn: sqlite3.Connection, user_id: str, task_id: int, destinations: Iterable[str],
) -> frozenset[str]:
    """Those of ``destinations`` that the user named in another task, or that an admin
    closed a finding about as expected. Another visit alone makes none known: a hostile
    page could clear the way for its own next one."""
    return frozenset(name for [name] in conn.execute(
        """
        SELECT asked.value FROM json_each(?) AS asked
        WHERE EXISTS (
            SELECT 1 FROM task_traffic WHERE user_id = ? AND destination = asked.value
            AND named_by = 'user' AND task_id != ?
        ) OR EXISTS (
            SELECT 1 FROM traffic_findings WHERE user_id = ? AND destination = asked.value
            AND state = 'expected'
        )
        """,
        (json.dumps(list(destinations)), user_id, task_id, user_id),
    ))


def still_expected(
    conn: sqlite3.Connection, user_id: str, destinations: Iterable[str], now: str,
) -> None:
    """Something was sent there again. That keeps the findings closed as expected, which
    is all that makes the destination known once the user's own naming has been pruned."""
    conn.execute(
        "UPDATE traffic_findings SET last_seen = MAX(last_seen, ?) WHERE user_id = ? "
        "AND state = 'expected' AND destination IN (SELECT value FROM json_each(?))",
        (now, user_id, json.dumps(list(destinations))),
    )


def add_hit(
    conn: sqlite3.Connection, user_id: str, task_id: int, hit: Hit, now: str, *,
    older_tasks: Iterable[int] = (),
) -> Raised | None:
    """Add to the open or real finding with the hit's rule, user, path and destination,
    or open one. A real one is open again after that, and keeps who closed it and why.
    What it raised, which a hit on an open finding does not. ``older_tasks`` are further
    ones behind the same hit, the newest first."""
    _lock_for_writing(conn)
    tasks = list(dict.fromkeys([task_id, *older_tasks]))
    live = live_finding(conn, hit.rule, user_id, hit.path, hit.destination)
    evidence = json.dumps(hit.evidence, sort_keys=True)
    if live is None:
        opened = conn.execute(
            "INSERT INTO traffic_findings (rule, user_id, path, destination, task_ids, evidence, "
            "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (hit.rule, user_id, hit.path, hit.destination, json.dumps(tasks[:MAX_TASK_IDS]), evidence,
             now, now),
        )
        return Raised(int(opened.lastrowid or 0))
    tasks += [earlier for earlier in live.task_ids if earlier not in tasks]
    conn.execute(
        "UPDATE traffic_findings SET hits = hits + 1, task_ids = ?, evidence = ?, "
        "last_seen = MAX(last_seen, ?), state = 'open' WHERE id = ?",
        (json.dumps(tasks[:MAX_TASK_IDS]), evidence, now, live.id),
    )
    return Raised(live.id) if live.state == REAL else None


def finding(conn: sqlite3.Connection, finding_id: int) -> Finding | None:
    return _finding(conn.execute(f"{_SELECT_FINDING} WHERE id = ?", (finding_id,)))


def list_findings(conn: sqlite3.Connection, *, every: bool = False) -> list[Finding]:
    """The open ones, then the real ones, then those closed as expected, each the newest
    first. The first `MAX_FINDINGS`, or ``every`` one."""
    found = conn.execute(
        f"{_SELECT_FINDING} ORDER BY CASE state WHEN 'open' THEN 0 WHEN 'real' THEN 1 ELSE 2 END, "
        "last_seen DESC, id DESC LIMIT ?", (-1 if every else MAX_FINDINGS,),
    )
    return [_as_finding(values) for values in found]


def set_state(
    conn: sqlite3.Connection, finding_id: int, state: str, *, admin: str, reason: str = "",
) -> Decision:
    """Close a finding as expected or real, or open a closed one again, which forgets who
    closed it and why. ``reason`` is the caller's to check.

    Only an open finding can be closed. When two admins answer at once, the first answer
    stands: the same one again is done and changes nothing, another one is refused with
    the finding as it is now. An expected finding stays closed while a live one with the
    same rule, user, path and destination exists, and that one is what the caller gets.
    """
    if state not in STATES:
        raise ValueError("no such state")
    _lock_for_writing(conn)
    current = finding(conn, finding_id)
    if current is None or current.state == state:
        return Decision(current is not None, current)
    if state == OPEN:
        live = live_finding(conn, current.rule, current.user_id, current.path, current.destination)
        if live is not None and live.id != finding_id:
            return Decision(False, live)
        closing: tuple[str | None, ...] = (None, None, None)
    elif current.state != OPEN:
        return Decision(False, current)
    else:
        closing = (reason or None, admin, db.iso_utc_now())
    conn.execute(
        "UPDATE traffic_findings SET state = ?, reason = ?, closed_by = ?, closed_at = ? WHERE id = ?",
        (state, *closing, finding_id),
    )
    return Decision(True, finding(conn, finding_id))


_FINDING_COLUMNS = [column.name for column in fields(Finding)]
_SELECT_FINDING = f"SELECT {', '.join(_FINDING_COLUMNS)} FROM traffic_findings"


def live_finding(
    conn: sqlite3.Connection, rule: str, user_id: str, path: str, destination: str,
) -> Finding | None:
    """The open or real finding of the four, of which there is never a second."""
    return _finding(conn.execute(
        f"{_SELECT_FINDING} WHERE rule = ? AND user_id = ? AND path = ? AND destination = ? "
        "AND state != 'expected'", (rule, user_id, path, destination),
    ))


def _finding(cursor: sqlite3.Cursor) -> Finding | None:
    found = cursor.fetchone()
    return None if found is None else _as_finding(found)


def _as_finding(found: Iterable[Any]) -> Finding:
    values = dict(zip(_FINDING_COLUMNS, found))
    values["task_ids"] = json.loads(values["task_ids"])
    values["evidence"] = json.loads(values["evidence"])
    return Finding(**values)


def kept_tasks(conn: sqlite3.Connection, retention_days: int) -> set[int]:
    """The tasks that stay past their own retention, as evidence: those that a finding not
    closed as expected lists, until ``retention_days`` after they ended (``0`` is no limit).

    Worked out on every call, so nothing that closes, reopens or deletes a finding has to
    say so. One that has not ended counts. Raises when a list cannot be read, and the
    caller then deletes nothing.
    """
    limit = f"-{retention_days} days" if retention_days > 0 else None
    return {row[0] for row in conn.execute(
        "SELECT id FROM tasks WHERE id IN (SELECT listed.value FROM traffic_findings, "
        "json_each(traffic_findings.task_ids) listed WHERE state != 'expected') "
        "AND COALESCE(completed_at < datetime('now', ?), 0) = 0", (limit,),
    )}


# --- reviews --------------------------------------------------------------------


@dataclass(frozen=True)
class Review:
    id: int
    state: str
    failure: str | None
    period_from: str
    period_to: str
    figures: dict[str, Any]
    comments: list[dict[str, Any]]   # finding_id and text
    dropped: int
    model: str | None
    created_at: str


_REVIEW_COLUMNS = [column.name for column in fields(Review)]
_SELECT_REVIEW = f"SELECT {', '.join(_REVIEW_COLUMNS)} FROM traffic_reviews"


def start_review(
    conn: sqlite3.Connection, *, period_from: str, period_to: str, figures: dict[str, Any],
    now: str, after: int | None, done: bool = False,
) -> int | None:
    """Store a review as failed, for `finish_review` to change once the model has answered,
    or as ``done`` where it is not asked. None when ``after`` is no longer the newest one:
    somebody else has started since."""
    _lock_for_writing(conn)
    last = last_review(conn)
    if (last.id if last else None) != after:
        return None
    started = conn.execute(
        "INSERT INTO traffic_reviews (state, period_from, period_to, figures, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (DONE if done else FAILED, period_from, period_to, json.dumps(figures), now),
    )
    return int(started.lastrowid or 0)


def finish_review(
    conn: sqlite3.Connection, review_id: int, *, comments: dict[int, str], dropped: int,
    model: str,
) -> None:
    conn.execute(
        "UPDATE traffic_reviews SET state = 'done', failure = NULL, comments = ?, dropped = ?, "
        "model = ? WHERE id = ?",
        (json.dumps([{"finding_id": ident, "text": text} for ident, text in comments.items()]),
         dropped, model, review_id),
    )


def fail_review(
    conn: sqlite3.Connection, review_id: int, failure: str, *, model: str | None,
) -> None:
    conn.execute("UPDATE traffic_reviews SET failure = ?, model = ? WHERE id = ?",
                 (failure, model, review_id))


def last_review(conn: sqlite3.Connection, *, state: str = "") -> Review | None:
    found = conn.execute(
        f"{_SELECT_REVIEW} WHERE ? IN ('', state) ORDER BY id DESC LIMIT 1", (state,)).fetchone()
    return None if found is None else _as_review(found)


def list_reviews(conn: sqlite3.Connection, limit: int = 12) -> list[Review]:
    """The newest first."""
    return [_as_review(found) for found in conn.execute(
        f"{_SELECT_REVIEW} ORDER BY id DESC LIMIT ?", (limit,))]


def is_running(review: Review) -> bool:
    """A failed one with no reason yet. Past the time a model call can take, whoever asked
    has died."""
    return (
        review.state == FAILED and review.failure is None
        and review.created_at > db.iso_utc_days_ago(_ASKING_DAYS))


def latest_comments(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    """The newest comment on each finding, with the model that made it and when."""
    found: dict[int, dict[str, Any]] = {}
    for review in list_reviews(conn, -1):
        for item in review.comments:
            found.setdefault(item["finding_id"], {
                "text": item["text"], "model": review.model, "at": review.created_at})
    return found


def _as_review(found: Iterable[Any]) -> Review:
    values = dict(zip(_REVIEW_COLUMNS, found))
    values["figures"] = json.loads(values["figures"])
    values["comments"] = json.loads(values["comments"])
    return Review(**values)


def _forget_comments(conn: sqlite3.Connection) -> None:
    """Take the comments about findings that are gone out of the reviews. A comment can
    quote one, and the number of the last finding is given to the next."""
    for review_id, comments in conn.execute(
        "SELECT id, comments FROM traffic_reviews WHERE EXISTS (SELECT 1 FROM json_each(comments) "
        "item WHERE json_extract(item.value, '$.finding_id') NOT IN (SELECT id FROM traffic_findings))",
    ).fetchall():
        left = [item for item in json.loads(comments) if finding(conn, item["finding_id"])]
        conn.execute("UPDATE traffic_reviews SET comments = ? WHERE id = ?",
                     (json.dumps(left), review_id))


# --- all tables -----------------------------------------------------------------


def prune(conn: sqlite3.Connection, retention_days: int) -> int:
    """Delete rows and closed findings last seen before that, and the reviews made before
    it. Open findings stay, and ``0`` keeps everything. The number of rows deleted, of all
    three tables."""
    if retention_days <= 0:
        return 0
    cutoff = db.iso_utc_days_ago(retention_days)
    rows = conn.execute("DELETE FROM task_traffic WHERE last_seen < ?", (cutoff,)).rowcount
    rows += conn.execute(
        "DELETE FROM traffic_findings WHERE state != 'open' AND last_seen < ?", (cutoff,),
    ).rowcount
    rows += conn.execute("DELETE FROM traffic_reviews WHERE created_at < ?", (cutoff,)).rowcount
    _forget_comments(conn)
    return rows


def delete_for_user(conn: sqlite3.Connection, user_id: str) -> None:
    """A removed user's rows, the findings about them and what a review said of those, on
    the caller's transaction. The admins' notifications go first, since nothing would
    close them afterwards. The files behind `traffic_evidence` are `evidence.delete_user`'s."""
    from istota.notifications.resolvers import traffic_finding

    for [finding_id] in conn.execute(
        "SELECT id FROM traffic_findings WHERE user_id = ?", (user_id,),
    ).fetchall():
        traffic_finding.close(conn, finding_id, by="system")
    for table in ("task_traffic", "traffic_findings", "traffic_evidence"):
        conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
    _forget_comments(conn)
