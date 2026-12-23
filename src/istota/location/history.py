"""What location history a user has stored, and deleting a range of it (#1399).

A range is half open, compared as instants and by when a point was recorded,
since a stored timestamp may carry any offset. ``delete_history`` removes the
points and everything derived from them that says where the user was in the
range: visits are cut at its ends, the state machine's current place goes when
nothing newer is left, and a dismissed area goes with the last points in it.
Saved places are the user's own and stay.

The range itself is kept in ``deleted_ranges``, without a position. A phone
that sends a batch again, the nightly Garmin import, the visit reconciler, the
day summary and the place statistics all read it, because each would otherwise
bring the points back or bridge the gap. It also keeps a database with nothing
else left from looking lost to the backup, which would then hold the last full
copy for good.
"""

from __future__ import annotations

import math
import re
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path

from istota.geo import haversine
from istota.location import db as location_db
from istota.location.garmin_import import parse_ts
from istota.location.logic import utc_day_bounds

PRESETS = {
    "hour": timedelta(hours=1),
    "day": timedelta(hours=24),
    "week": timedelta(days=7),
}

# How long after its preview a delete may still use the preview's time.
CONFIRM_WITHIN = timedelta(hours=1)

_EARLIEST_DAY = date(1970, 1, 1)
# How far past now a range is recorded, for points a fast clock stamped ahead.
_MAX_AHEAD = timedelta(minutes=10)
# Slack for the SQL preselection, which `covers` decides after: SQLite keeps
# milliseconds, and a day number has less precision than an epoch.
_SLACK_DAYS = 0.001


class RangeError(ValueError):
    """A range that cannot be used. The message is for the reader."""


@dataclass(frozen=True)
class HistoryRange:
    """``[since, until)``. ``None`` is open: a preset has no end, or a point
    stamped by a fast clock would stay behind as the current position."""

    since: datetime | None
    until: datetime | None

    @property
    def low(self) -> float:
        return self.since.timestamp() if self.since else -math.inf

    @property
    def high(self) -> float:
        return self.until.timestamp() if self.until else math.inf

    @property
    def everything(self) -> bool:
        return self.since is None and self.until is None

    def covers(self, epoch: float) -> bool:
        return self.low <= epoch < self.high

    def overlaps(self, start: float, end: float) -> bool:
        return start < self.high and end >= self.low


def resolve_range(body: dict, *, zone: tzinfo, now: datetime) -> HistoryRange:
    """The range a request names, or ``RangeError``. The bounds are computed here."""
    name = body.get("range")
    if not isinstance(name, str) or name not in (*PRESETS, "all", "days"):
        raise RangeError("range must be hour, day, week, all or days")
    unknown = sorted(set(body) - {"range", "as_of", *(("from", "to") if name == "days" else ())})
    if unknown:
        raise RangeError(f"unknown field: {unknown[0]}")
    as_of = _as_of(body.get("as_of"), now)

    if name == "all":
        return HistoryRange(None, None)
    if name in PRESETS:
        return HistoryRange(as_of - PRESETS[name], None)

    first, last = _day(body.get("from"), "from"), _day(body.get("to"), "to")
    today = now.astimezone(zone).date()
    if first > last:
        raise RangeError("The first day must not be after the last one.")
    if first < _EARLIEST_DAY:
        raise RangeError("The first day must be in 1970 or later.")
    if last > today:
        raise RangeError("The last day must not be in the future.")
    since = datetime.fromisoformat(utc_day_bounds(first.isoformat(), zone)[0])
    until = datetime.fromisoformat(utc_day_bounds(last.isoformat(), zone)[1])
    return HistoryRange(since, None if last == today else until)


def _as_of(value: object, now: datetime) -> datetime:
    if value is None:
        return now
    try:
        as_of = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        as_of = None
    if as_of is None or as_of.tzinfo is None:
        raise RangeError("as_of must be the time the preview gave")
    if not now - CONFIRM_WITHIN <= as_of <= now:
        raise RangeError("This confirmation is out of date. Choose the range again.")
    return as_of


def _day(value: object, field: str) -> date:
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value, re.ASCII):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise RangeError(f"{field} must be a date, YYYY-MM-DD")


def summary(db_path: Path | None) -> dict:
    """Points stored, the first and last of them as UTC times, and visits."""
    if db_path is None:
        return {"points": 0, "first": None, "last": None, "visits": 0}
    with location_db.connect(db_path) as conn:
        points = conn.execute("SELECT count(*) FROM location_pings").fetchone()[0]
        visits = conn.execute("SELECT count(*) FROM visits").fetchone()[0]
        first, last = (
            conn.execute(
                "SELECT timestamp FROM location_pings WHERE julianday(timestamp) IS NOT NULL "
                f"ORDER BY julianday(timestamp) {order} LIMIT 1"
            ).fetchone()
            for order in ("ASC", "DESC")
        )
    return {
        "points": points,
        "first": _iso(parse_ts(first[0])) if first else None,
        "last": _iso(parse_ts(last[0])) if last else None,
        "visits": visits,
    }


def count(db_path: Path | None, chosen: HistoryRange) -> dict:
    """How many points and visits a delete of the range would touch."""
    if db_path is None:
        return {"points": 0, "visits": 0}
    with location_db.connect(db_path) as conn:
        return {
            "points": sum(1 for _ in _points_in(conn, chosen)),
            "visits": len(_visits_in(conn, chosen)),
        }


def delete_history(db_path: Path, chosen: HistoryRange, *, now: datetime) -> dict:
    """Delete the range in one transaction. Returns the points and visits it touched."""
    with location_db.connect(db_path) as conn:
        # A backup copies the file, freed pages included.
        conn.execute("PRAGMA secure_delete = ON")
        conn.execute("BEGIN IMMEDIATE")
        rows = list(_points_in(conn, chosen))
        points = [(row["id"], row["lat"], row["lon"]) for row in rows]
        newest = max((at for at in map(_recorded, rows) if not math.isnan(at)), default=-math.inf)
        visits = _visits_in(conn, chosen)
        if chosen.everything:
            for table in ("location_state", "location_pings", "visits", "dismissed_clusters"):
                conn.execute(f"DELETE FROM {table}")
        else:
            conn.executemany(
                "DELETE FROM location_pings WHERE id = ?", [(row[0],) for row in points],
            )
            seen_at: dict[int, list[float]] = defaultdict(list)
            for row in rows:
                if row["place_id"] is not None:
                    seen_at[row["place_id"]].append(_recorded(row))
            for times in seen_at.values():
                times.sort()
            for visit in visits:
                times = seen_at.get(visit["place_id"], [])
                deleted_some = (
                    bisect_left(times, visit["entered"]) < bisect_right(times, visit["exited"])
                )
                _cut_visit(conn, visit, chosen, deleted_some=deleted_some)
            _settle_state(conn, chosen)
            _drop_dismissed_areas(conn, points)
        _record_range(conn, chosen, now, newest)
        conn.commit()
    return {"points": len(points), "visits": len(visits)}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _between(low: float, high: float) -> tuple[str, list[float]]:
    """A SQL preselection by recorded time that never leaves out a match."""
    clauses, params = [], []
    for bound, op, slack in ((low, ">=", -_SLACK_DAYS), (high, "<=", _SLACK_DAYS)):
        if math.isfinite(bound):
            clauses.append(f"julianday(timestamp) {op} julianday(?, 'unixepoch') + ?")
            params += [bound, slack]
    if not clauses:
        return "1", []
    return f"(julianday(timestamp) IS NULL OR ({' AND '.join(clauses)}))", params


def _points_in(conn: sqlite3.Connection, chosen: HistoryRange) -> Iterator[sqlite3.Row]:
    where, params = _between(chosen.low, chosen.high)
    for row in conn.execute(
        f"SELECT id, timestamp, received_at, lat, lon, place_id FROM location_pings WHERE {where}", params,
    ).fetchall():
        if chosen.everything or chosen.covers(_recorded(row)):
            yield row


def _recorded(row: sqlite3.Row) -> float:
    """When a point was recorded, or for a time nobody can read, when it arrived."""
    for column in ("timestamp", "received_at"):
        try:
            return parse_ts(row[column])
        except (ValueError, TypeError, OverflowError):
            continue
    return math.nan


def _visits_in(conn: sqlite3.Connection, chosen: HistoryRange) -> list[dict]:
    """The visits that hold any of the range, with their ends as epochs."""
    found = []
    for row in conn.execute("SELECT * FROM visits ORDER BY id").fetchall():
        try:
            entered = parse_ts(row["entered_at"])
            exited = parse_ts(row["exited_at"]) if row["exited_at"] is not None else math.inf
        except (ValueError, TypeError, OverflowError):
            # Only "all" takes one whose time says nothing.
            if chosen.everything:
                found.append({**dict(row)})
            continue
        inside = chosen.covers(entered) or (entered < chosen.low < exited)
        if inside or chosen.everything:
            found.append({**dict(row), "entered": entered, "exited": exited})
    return found


def _cut_visit(
    conn: sqlite3.Connection, visit: dict, chosen: HistoryRange, *, deleted_some: bool,
) -> None:
    """Leave the parts of a visit before and after the range, or nothing.

    Each part ends at the last remaining point at the place, or starts at the
    first. Where retention has already taken the points, a closed visit is cut
    at the range's own bound. Where the delete took some of them, or the visit
    is open, a part after the range needs a point there: that somebody was
    still at the place would be known from the deleted points alone.
    """
    is_open = visit["exited_at"] is None
    before = after = None
    if visit["entered"] < chosen.low:
        seen = _points_at(conn, visit["place_id"], visit["entered"], chosen.low)
        before = (visit["entered_at"], seen[-1][1] if seen else _iso(chosen.low), len(seen))
    if visit["exited"] > chosen.high:
        seen = _points_at(conn, visit["place_id"], chosen.high, visit["exited"], end_too=True)
        if seen or not (is_open or deleted_some):
            until = visit["exited_at"]
            if is_open and not _tracked_since(conn, chosen.high, visit["place_id"]):
                # Known from imported points alone, which the live state never
                # saw, so nothing would close the visit, or close it rightly.
                until = seen[-1][1]
            after = (seen[0][1] if seen else _iso(chosen.high), until, len(seen))

    kept = [part for part in (before, after) if part is not None]
    if not kept:
        conn.execute("UPDATE location_pings SET visit_id = NULL WHERE visit_id = ?", (visit["id"],))
        conn.execute(
            "UPDATE location_state SET current_visit_id = NULL WHERE current_visit_id = ?",
            (visit["id"],),
        )
        conn.execute("DELETE FROM visits WHERE id = ?", (visit["id"],))
        return

    _write_visit(conn, visit["id"], *kept[0])
    if len(kept) == 1:
        return
    new_id = location_db.open_visit(conn, visit["place_id"], visit["place_name"], after[0])
    _write_visit(conn, new_id, *after)
    linked = conn.execute(
        "SELECT id, timestamp, received_at FROM location_pings WHERE visit_id = ?", (visit["id"],),
    ).fetchall()
    conn.executemany(
        "UPDATE location_pings SET visit_id = ? WHERE id = ?",
        [(new_id, row["id"]) for row in linked if _recorded(row) >= chosen.high],
    )
    if is_open:
        conn.execute(
            "UPDATE location_state SET current_visit_id = ? WHERE current_visit_id = ?",
            (new_id, visit["id"]),
        )


def _write_visit(
    conn: sqlite3.Connection, visit_id: int, entered_at: str, exited_at: str | None, pings: int,
) -> None:
    conn.execute(
        "UPDATE visits SET entered_at = ?, exited_at = NULL, duration_sec = NULL, ping_count = ? "
        "WHERE id = ?", (entered_at, pings, visit_id),
    )
    if exited_at is not None:
        location_db.close_visit(conn, visit_id, exited_at)


def _points_at(
    conn: sqlite3.Connection, place_id: int | None, low: float, high: float,
    *, end_too: bool = False,
) -> list[tuple[float, str]]:
    """Remaining points at a place in ``[low, high)``, in order; ``end_too``
    takes one at ``high`` as well."""
    if place_id is None:
        return []
    where, params = _between(low, high)
    found = []
    for row in conn.execute(
        f"SELECT timestamp FROM location_pings WHERE place_id = ? AND {where}",
        [place_id, *params],
    ):
        try:
            at = parse_ts(row["timestamp"])
        except (ValueError, TypeError, OverflowError):
            continue
        if low <= at < high or (end_too and at == high):
            found.append((at, row["timestamp"]))
    return sorted(found)


def _settle_state(conn: sqlite3.Connection, chosen: HistoryRange) -> None:
    """Make the state machine's memory agree with the points that are left."""
    if not _tracked_since(conn, chosen.high):
        # Nothing newer is left, so what it remembers is from the range. The
        # receiver starts over on the next point, as on a new database.
        conn.execute("DELETE FROM location_state")
        return
    conn.execute(
        "UPDATE location_state SET current_place_id = NULL, current_visit_id = NULL, "
        "exit_started_at = NULL WHERE current_place_id IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM visits WHERE id = location_state.current_visit_id AND exited_at IS NULL)"
    )
    state = location_db.get_location_state(conn)
    if state is not None and state.exit_started_at is not None:
        try:
            stale = chosen.covers(parse_ts(state.exit_started_at))
        except ValueError:
            stale = True
        if stale:
            conn.execute("UPDATE location_state SET exit_started_at = NULL")


def _tracked_since(conn: sqlite3.Connection, low: float, place_id: int | None = None) -> bool:
    """Whether a tracker point from ``low`` or later is left, at a place or anywhere."""
    if not math.isfinite(low):
        return False
    where, params = _between(low, math.inf)
    if place_id is not None:
        where, params = f"place_id = ? AND {where}", [place_id, *params]
    for row in conn.execute(
        f"SELECT timestamp FROM location_pings WHERE source = 'overland' AND {where}", params,
    ):
        try:
            if parse_ts(row["timestamp"]) >= low:
                return True
        except (ValueError, TypeError, OverflowError):
            continue
    return False


def _drop_dismissed_areas(conn: sqlite3.Connection, deleted: list[tuple]) -> None:
    """Drop a dismissed area the deleted points were in and no other point is.

    One that held none of them, because retention took its points long ago,
    is not about this range and stays.
    """
    for area in location_db.list_dismissed_clusters(conn):
        height = area.radius_meters / 111_000 + 1e-6

        def within(lat: float, lon: float) -> bool:
            return (
                abs(lat - area.lat) <= height
                and haversine(area.lat, area.lon, lat, lon) <= area.radius_meters
            )

        if not any(within(lat, lon) for _id, lat, lon in deleted):
            continue
        near = conn.execute(
            "SELECT lat, lon FROM location_pings WHERE lat BETWEEN ? AND ?",
            (area.lat - height, area.lat + height),
        )
        if not any(within(row["lat"], row["lon"]) for row in near):
            location_db.delete_dismissed_cluster(conn, area.id)


def _record_range(
    conn: sqlite3.Connection, chosen: HistoryRange, now: datetime, newest: float,
) -> None:
    """Remember the range up to now, joined with the ones it touches.

    The rest of today is still to be recorded, so it goes past now only to
    cover a deleted point stamped ahead, which a phone may send again.
    """
    since = max(chosen.low, datetime(1, 1, 1, tzinfo=timezone.utc).timestamp())
    ahead = min(newest + 0.001, (now + _MAX_AHEAD).timestamp())
    until = min(chosen.high, max(now.timestamp(), ahead))
    if until <= since:
        return
    for start, end in location_db.get_deleted_ranges(conn):
        if start <= until and end >= since:
            since, until = min(since, start), max(until, end)
    conn.execute("DELETE FROM deleted_ranges WHERE since >= ? AND until <= ?", (since, until))
    conn.execute("INSERT INTO deleted_ranges (since, until) VALUES (?, ?)", (since, until))
