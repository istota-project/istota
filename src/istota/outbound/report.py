"""What Admin > Network access shows of the record, for one set of filters.

Rows are put together in SQL, by destination or by task, and read a page at a time. They
are sorted here over all of them, since the page that has some cannot. The coverage
ignores the filters: it says what is recorded at all.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any

from istota import db
from istota.outbound import store
from istota.outbound.client import URL_PATHS
from istota.outbound.origin import CONTENT, MODEL, USER
from istota.outbound.paths import NOT_COVERED, PATHS

PERIODS = (1, 7, 30, 90)
DESTINATION = "destination"
TASK = "task"
GROUPS = (DESTINATION, TASK)
#: How a filter asks for the rows whose `named_by` is NULL.
UNKNOWN = "unknown"
NAMED_BY = (USER, CONTENT, MODEL, UNKNOWN)

#: How the groups can be sorted, each the largest first. Ties are the newest first.
SORTS = {
    "last": "MAX(last_seen)",
    "flagged": "SUM(would_stop)",
    "count": "SUM(count)",
    "sent": "SUM(bytes_sent)",
    "received": "SUM(bytes_received)",
}
NEWEST = "last"

#: The groups of a page, and the most that one answer holds.
PAGE_ROWS = 50
MAX_ROWS = 500
#: The newest rows behind a group.
MAX_ENTRIES = 10
MAX_INCOMPLETE = 50
#: Parts of `refusals`. What is left of it was refused for another reason.
REASONS = ("blocked", "unlisted", "held", "stopped")

_WHERE = """
    last_seen >= :since AND (:user = '' OR user_id = :user) AND (:path = '' OR path = :path)
    AND (:named_by = '' OR COALESCE(named_by, 'unknown') = :named_by) AND id <= :upto
"""
_KEYS = {DESTINATION: "json_array(destination, note)", TASK: "json_array(task_id)"}
#: What names a group. A task's rows share its source and job, but for mail that left once
#: the task was deleted, which has `draft` and no job.
_NAMES = {
    DESTINATION: "destination, note",
    TASK: "task_id, MAX(job_name) AS job_name, "
    "COALESCE(MAX(NULLIF(source_type, 'draft')), 'draft') AS source_type",
}


@dataclass(frozen=True)
class Filters:
    """An empty one filters nothing."""

    days: int
    user: str = ""
    path: str = ""
    named_by: str = ""
    group: str = DESTINATION
    sort: str = NEWEST


@dataclass(frozen=True)
class Page:
    """Some of the groups. ``upto`` is the newest row that the first page knew of, so that
    what tasks send meanwhile does not move the groups between pages."""

    offset: int = 0
    limit: int = PAGE_ROWS
    upto: int | None = None


def read(
    conn: sqlite3.Connection, filters: Filters, *, retention_days: int, limit: int = PAGE_ROWS,
) -> dict[str, Any]:
    """The page's first rows, its counts and coverage. Users are ids, for the caller to name."""
    values = _values(conn, filters, None)
    return {
        **_rows(conn, filters, Page(limit=limit), values, retention_days),
        "url_checks": _url_checks(conn, values), "paths": _coverage(conn), "users": _users(conn),
    }


def read_rows(
    conn: sqlite3.Connection, filters: Filters, page: Page, *, retention_days: int,
) -> dict[str, Any]:
    """One more page of the rows, and nothing else."""
    return _rows(conn, filters, page, _values(conn, filters, page.upto), retention_days)


def _values(conn: sqlite3.Connection, filters: Filters, upto: int | None) -> dict[str, Any]:
    if upto is None:
        [upto] = conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_traffic").fetchone()
    return {**asdict(filters), "since": db.iso_utc_days_ago(filters.days), "upto": upto}


def _rows(
    conn: sqlite3.Connection, filters: Filters, page: Page, values: dict[str, Any],
    retention_days: int,
) -> dict[str, Any]:
    """``rows``, how many there are in ``total``, and the offset of the ``next`` page."""
    key, names = _KEYS[filters.group], _NAMES[filters.group]
    rows = _dicts(conn.execute(
        f"""
        SELECT {key} AS key, MIN(id) AS id, {names}, COUNT(*) OVER () AS total,
            COUNT(DISTINCT task_id) AS tasks,
            COUNT(DISTINCT CASE WHEN note IS NULL THEN destination END) AS destinations,
            json_group_array(DISTINCT user_id) AS users,
            json_group_array(DISTINCT path) AS paths,
            json_group_array(DISTINCT CASE WHEN note IS NULL
                THEN COALESCE(named_by, 'unknown') END) AS named_by,
            json_group_array(DISTINCT note) AS notes,
            SUM(count) AS count, SUM(composed) AS composed, SUM(would_stop) AS would_stop,
            SUM(bytes_sent) AS bytes_sent, SUM(bytes_received) AS bytes_received,
            SUM(refusals) AS refusals, {", ".join(f"SUM({name}) AS {name}" for name in REASONS)},
            SUM(other_keys) AS other_keys,
            COUNT(*) AS entries_total,
            MIN(first_seen) AS first_seen, MAX(last_seen) AS last_seen
        FROM task_traffic WHERE {_WHERE} GROUP BY key
        ORDER BY {SORTS[filters.sort]} DESC, MAX(last_seen) DESC, MIN(id) DESC
        LIMIT :limit OFFSET :offset
        """, {**values, "limit": page.limit, "offset": page.offset},
    ))
    total = rows[0]["total"] if rows else 0
    values = {**values, "keys": json.dumps([row["key"] for row in rows])}
    entries = _entries(conn, key, values)
    checks = _checks_of(conn, key, values)
    new = _new(conn, rows, values, retention_days) if filters.group == DESTINATION else set()
    for row in rows:
        group = row.pop("key")
        del row["total"]
        for name in ("users", "paths", "named_by", "notes"):
            row[name] = sorted(value for value in json.loads(row[name]) if value is not None)
        row["entries"] = entries.get(group, [])
        row["checks"] = checks.get(group, {})
        if filters.group == DESTINATION:
            row["new"] = row["note"] is None and row["destination"] in new
    end = page.offset + len(rows)
    return {
        "rows": rows, "total": total, "next": end if end < total else None, "upto": values["upto"],
    }


def _entries(
    conn: sqlite3.Connection, key: str, values: dict[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    """The newest rows of each group in ``keys``, as they are stored."""
    found = _dicts(conn.execute(
        f"""
        SELECT * FROM (
            SELECT {key} AS key, id, task_id, user_id, source_type, job_name, path, destination,
                note, named_by, read_first, count, would_stop, bytes_sent, bytes_received,
                refusals, {", ".join(REASONS)}, other_keys, last_seen,
                ROW_NUMBER() OVER (PARTITION BY {key} ORDER BY last_seen DESC, id DESC) AS place
            FROM task_traffic
            WHERE {_WHERE} AND {key} IN (SELECT value FROM json_each(:keys))
        ) WHERE place <= {MAX_ENTRIES} ORDER BY place
        """, values,
    ))
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in found:
        del entry["place"]
        entry["read_first"] = json.loads(entry["read_first"])
        groups.setdefault(entry.pop("key"), []).append(entry)
    return groups


def _checks_of(
    conn: sqlite3.Connection, key: str, values: dict[str, Any],
) -> dict[str, dict[str, int]]:
    groups: dict[str, dict[str, int]] = {}
    for group, check, failed in conn.execute(
        f"""
        SELECT found.name, failed.key, SUM(failed.value)
        FROM (
            SELECT {key} AS name, checks FROM task_traffic
            WHERE {_WHERE} AND {key} IN (SELECT value FROM json_each(:keys))
        ) AS found, json_each(found.checks) AS failed GROUP BY 1, 2
        """, values,
    ):
        groups.setdefault(group, {})[check] = failed
    return groups


def _new(
    conn: sqlite3.Connection, rows: list[dict[str, Any]], values: dict[str, Any],
    retention_days: int,
) -> set[str]:
    """The destinations with no row before the period. None where the record does not go
    back further than the period, or all of a young record would be marked."""
    if 0 < retention_days <= values["days"]:
        return set()
    earlier = "first_seen < :since AND (:user = '' OR user_id = :user)"
    if conn.execute(f"SELECT 1 FROM task_traffic WHERE {earlier} LIMIT 1", values).fetchone() is None:
        return set()
    names = {row["destination"] for row in rows}
    known = conn.execute(
        f"SELECT DISTINCT destination FROM task_traffic WHERE {earlier} "
        "AND destination IN (SELECT value FROM json_each(:names))",
        {**values, "names": json.dumps(sorted(names))},
    )
    return names - {name for [name] in known}


def _url_checks(conn: sqlite3.Connection, values: dict[str, Any]) -> dict[str, Any]:
    where = f"{_WHERE} AND path IN {URL_PATHS}"
    names = ("count", "composed", "would_stop", "held", "stopped", "cleared")
    [totals] = _dicts(conn.execute(
        f"SELECT {', '.join(f'COALESCE(SUM({name}), 0) AS {name}' for name in names)} "
        f"FROM task_traffic WHERE {where}", values,
    ))
    checks = conn.execute(
        f"SELECT failed.key, SUM(failed.value) FROM (SELECT checks FROM task_traffic WHERE {where}) "
        "AS found, json_each(found.checks) AS failed GROUP BY 1", values,
    )
    return {**totals, "checks": dict(checks.fetchall())}


def _coverage(conn: sqlite3.Connection) -> dict[str, Any]:
    last = dict(conn.execute(
        "SELECT path, MAX(last_seen) FROM task_traffic GROUP BY path").fetchall())
    return {
        "covered": [
            {"key": key, "label": path.label, "sentence": path.sentence, "last_seen": last.get(key)}
            for key, path in PATHS.items()
        ],
        "not_covered": [
            {"key": key, "label": path.label, "reason": path.reason}
            for key, path in NOT_COVERED.items()
        ],
        "incomplete": _dicts(conn.execute(
            "SELECT id, task_id, user_id, source_type, job_name, path, last_seen FROM task_traffic "
            f"WHERE note = ? ORDER BY last_seen DESC, id DESC LIMIT {MAX_INCOMPLETE}",
            (store.NOTE_INCOMPLETE,),
        )),
    }


def _users(conn: sqlite3.Connection) -> list[str]:
    return [user for [user] in conn.execute(
        "SELECT user_id FROM task_traffic UNION SELECT user_id FROM traffic_findings")]


def _dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, found)) for found in cursor]
