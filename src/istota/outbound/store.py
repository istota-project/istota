"""The two tables of the outbound record: `task_traffic` and `traffic_findings`.

A row holds a destination and counts, never a path, a query, a subject or a body.
Whose task it was is copied in, because tasks are deleted after a week. Times are
ISO-Z, as `db.iso_utc_now` writes them. Nothing here commits, and nothing logs a
destination: a host name can carry data by itself.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from istota import db

if TYPE_CHECKING:
    from istota.db import Task

#: Per task and path. Further ones add to one row, so a loop over random subdomains
#: cannot fill the database.
MAX_DESTINATIONS = 200

#: The destination of a row that stands for more than one, with one of the notes.
ANY = "*"
NOTE_CUT = "cut"
NOTE_INCOMPLETE = "incomplete"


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
    first_seen: str = ""
    last_seen: str = ""


def write(conn: sqlite3.Connection, task: Task, rows: Iterable[Row]) -> None:
    """Add ``rows`` to the task's record. An earlier attempt's rows are added to."""
    if not conn.in_transaction:
        # The merge below reads before it writes.
        conn.execute("BEGIN IMMEDIATE")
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
        for name, failed in (json.loads(stored["checks"]) if stored else {}).items():
            checks[name] = checks.get(name, 0) + failed
        conn.execute(
            """
            INSERT INTO task_traffic
                (task_id, user_id, source_type, job_name, path, destination, note, named_by,
                 read_first, count, composed, would_stop, checks, bytes_sent, bytes_received,
                 refusals, other_keys, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                last_seen = MAX(last_seen, excluded.last_seen)
            """,
            (
                task.id, task.user_id, task.source_type, job, row.path, row.destination, row.note,
                row.named_by, json.dumps(row.read_first), row.count, row.composed, row.would_stop,
                json.dumps(checks, sort_keys=True), row.bytes_sent, row.bytes_received,
                row.refusals, row.other_keys, row.first_seen, row.last_seen,
            ),
        )


def named(conn: sqlite3.Connection, task_id: int) -> dict[str, str]:
    """Who named each destination the task has contacted, as the first contact said."""
    rows = conn.execute(
        "SELECT destination, named_by FROM task_traffic WHERE task_id = ? AND note IS NULL "
        "AND named_by IS NOT NULL ORDER BY first_seen DESC, id DESC", (task_id,),
    )
    return {destination: named_by for destination, named_by in rows}


def _stored(conn: sqlite3.Connection, task_id: int, row: Row) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT checks FROM task_traffic WHERE task_id = ? AND path = ? AND destination = ? "
        "AND COALESCE(note, '') = ?",
        (task_id, row.path, row.destination, row.note or ""),
    ).fetchone()


def _is_full(conn: sqlite3.Connection, task_id: int, path: str) -> bool:
    [count] = conn.execute(
        "SELECT COUNT(*) FROM task_traffic WHERE task_id = ? AND path = ? AND note IS NULL",
        (task_id, path),
    ).fetchone()
    return count >= MAX_DESTINATIONS


def prune(conn: sqlite3.Connection, retention_days: int) -> int:
    """Delete rows and closed findings last seen before that. Open findings stay, and
    ``0`` keeps everything. The number of rows deleted, of both tables."""
    if retention_days <= 0:
        return 0
    cutoff = db.iso_utc_days_ago(retention_days)
    rows = conn.execute("DELETE FROM task_traffic WHERE last_seen < ?", (cutoff,)).rowcount
    return rows + conn.execute(
        "DELETE FROM traffic_findings WHERE state != 'open' AND last_seen < ?", (cutoff,),
    ).rowcount


def delete_for_user(conn: sqlite3.Connection, user_id: str) -> None:
    """A removed user's rows and the findings about them, on the caller's transaction."""
    conn.execute("DELETE FROM task_traffic WHERE user_id = ?", (user_id,))
    conn.execute("DELETE FROM traffic_findings WHERE user_id = ?", (user_id,))
