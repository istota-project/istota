"""Location query helpers shared between the web API and the location skill.

These functions are pure SQL + lightweight math — no FastAPI/HTTP/auth
dependencies — so they can be called from both `webui/app.py` and skill
subprocesses.

Per-user split: every helper takes a path to the per-user
``location.db`` (no ``user_id``). The file is the user scope.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from types import SimpleNamespace

from istota.geo import MAX_STOP_EXTENSION_SECONDS, _parse_ts, haversine, resolve_place
from istota.lib.text_match import Term, fold_text, parse_query, terms_to_plain
from istota.location import db as location_db
from istota.location.garmin_import import parse_ts

# The radius the day summary clusters a stop at, and so how far from a stop
# a point can sit and still be read as being there.
STOP_CLUSTER_RADIUS_M = 250


def _location_place_stats(db_path: str | Path, place_id: int) -> dict | None:
    """Visit statistics for a place, derived from ping data.

    Groups pings into visits by checking whether the user was seen
    elsewhere during gaps. A gap only splits a visit if there are pings
    at a different place (or unassigned pings far away) in between —
    GPS dropout while stationary indoors doesn't break a visit. Walk-bys
    (< 3 pings) are filtered out.
    """
    with location_db.connect(Path(db_path)) as conn:
        place = location_db.get_place_by_id(conn, place_id)
        if not place:
            return None

        rows = conn.execute(
            """
            SELECT timestamp FROM location_pings
            WHERE place_id = ?
            ORDER BY timestamp ASC
            """,
            (place_id,),
        ).fetchall()

        if not rows:
            return {
                "place_id": place_id,
                "total_visits": 0,
                "first_visit": None,
                "last_visit": None,
                "avg_duration_min": None,
                "total_duration_min": None,
                "longest_visit_min": None,
            }

        min_pings = 3  # filter out walk-bys
        segments: list[tuple[str, str, int]] = []
        visit_start = rows[0]["timestamp"]
        prev_ts = visit_start
        ping_count = 1

        for row in rows[1:]:
            ts = row["timestamp"]
            elsewhere = conn.execute(
                """
                SELECT 1 FROM location_pings
                WHERE place_id IS NOT ? AND place_id IS NOT NULL
                  AND timestamp > ? AND timestamp < ?
                LIMIT 1
                """,
                (place_id, prev_ts, ts),
            ).fetchone()
            if elsewhere:
                segments.append((visit_start, prev_ts, ping_count))
                visit_start = ts
                ping_count = 1
            else:
                ping_count += 1
            prev_ts = ts
        segments.append((visit_start, prev_ts, ping_count))

        visits = [(s, e) for s, e, c in segments if c >= min_pings]

        if not visits:
            return {
                "place_id": place_id,
                "total_visits": 0,
                "first_visit": None,
                "last_visit": None,
                "avg_duration_min": None,
                "total_duration_min": None,
                "longest_visit_min": None,
            }

        durations_sec = []
        for start, end in visits:
            try:
                dur = (
                    datetime.fromisoformat(end) - datetime.fromisoformat(start)
                ).total_seconds()
                durations_sec.append(dur)
            except (ValueError, TypeError):
                durations_sec.append(0)

        total_sec = sum(durations_sec)
        avg_sec = total_sec / len(durations_sec) if durations_sec else 0
        longest_sec = max(durations_sec) if durations_sec else 0

        return {
            "place_id": place_id,
            "total_visits": len(visits),
            "first_visit": visits[0][0],
            "last_visit": visits[-1][0],
            "avg_duration_min": round(avg_sec / 60),
            "total_duration_min": round(total_sec / 60),
            "longest_visit_min": round(longest_sec / 60),
        }


def _location_list_dismissed(db_path: str | Path) -> dict:
    with location_db.connect(Path(db_path)) as conn:
        rows = location_db.list_dismissed_clusters(conn)
        return {
            "dismissed": [
                {
                    "id": r.id,
                    "lat": r.lat,
                    "lon": r.lon,
                    "radius_meters": r.radius_meters,
                    "dismissed_at": r.dismissed_at,
                }
                for r in rows
            ]
        }


def _location_dismiss_cluster(db_path: str | Path, data: dict) -> dict:
    radius = int(data.get("radius_meters", 100))
    with location_db.connect(Path(db_path)) as conn:
        cluster_id = location_db.dismiss_cluster(
            conn, float(data["lat"]), float(data["lon"]), radius,
        )
        conn.commit()
        return {
            "id": cluster_id,
            "lat": float(data["lat"]),
            "lon": float(data["lon"]),
            "radius_meters": radius,
        }


def _location_restore_dismissed(db_path: str | Path, cluster_id: int) -> bool:
    with location_db.connect(Path(db_path)) as conn:
        deleted = location_db.restore_dismissed_cluster(conn, cluster_id)
        conn.commit()
        return deleted


# How close a discovered cluster may sit to a place that is already saved
# before `discover` stops surfacing it. Named because `learn
# --from-cluster` resolves through the same filter and has to explain
# the refusal it produces when re-siting an existing place.
CLUSTER_EXCLUSION_METERS = 200


def _location_discover_places(
    db_path: str | Path, min_pings: int = 10,
) -> dict:
    """Find clusters of stationary pings not assigned to any place."""
    with location_db.connect(Path(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT ROUND(lat, 4) as rlat, ROUND(lon, 4) as rlon,
                   AVG(lat) as avg_lat, AVG(lon) as avg_lon,
                   COUNT(*) as cnt,
                   MIN(timestamp) as first_seen, MAX(timestamp) as last_seen
            FROM location_pings
            WHERE place_id IS NULL
              AND (activity_type IS NULL OR activity_type = 'stationary')
            GROUP BY rlat, rlon
            HAVING cnt >= ?
            ORDER BY cnt DESC
            """,
            (max(3, min_pings // 3),),
        ).fetchall()

        points = [
            {"lat": r["avg_lat"], "lon": r["avg_lon"], "count": r["cnt"],
             "first_seen": r["first_seen"], "last_seen": r["last_seen"]}
            for r in rows
        ]

        clusters: list[dict] = []
        used = [False] * len(points)
        for i, p in enumerate(points):
            if used[i]:
                continue
            cluster_lat = p["lat"] * p["count"]
            cluster_lon = p["lon"] * p["count"]
            cluster_count = p["count"]
            first = p["first_seen"]
            last = p["last_seen"]
            members = [(p["lat"], p["lon"])]
            used[i] = True

            for j in range(i + 1, len(points)):
                if used[j]:
                    continue
                if haversine(p["lat"], p["lon"], points[j]["lat"], points[j]["lon"]) <= 200:
                    cluster_lat += points[j]["lat"] * points[j]["count"]
                    cluster_lon += points[j]["lon"] * points[j]["count"]
                    cluster_count += points[j]["count"]
                    members.append((points[j]["lat"], points[j]["lon"]))
                    if points[j]["first_seen"] < first:
                        first = points[j]["first_seen"]
                    if points[j]["last_seen"] > last:
                        last = points[j]["last_seen"]
                    used[j] = True

            if cluster_count >= min_pings:
                center_lat = cluster_lat / cluster_count
                center_lon = cluster_lon / cluster_count
                clusters.append({
                    "lat": center_lat,
                    "lon": center_lon,
                    "total_pings": cluster_count,
                    "first_seen": first,
                    "last_seen": last,
                    "radius_meters": fit_radius((center_lat, center_lon), members),
                })

        existing = conn.execute(
            "SELECT lat, lon, radius_meters FROM places"
        ).fetchall()
        dismissed = conn.execute(
            "SELECT lat, lon, radius_meters FROM dismissed_clusters"
        ).fetchall()
        filtered = [
            c for c in clusters
            if not excluded_by_places_or_dismissed(c["lat"], c["lon"], existing, dismissed)
        ]

        return {"clusters": filtered}


def fit_radius(
    center: tuple[float, float], members: list[tuple[float, float]],
) -> int:
    """A place radius for points around ``center``: their spread plus 25 m,
    held between 50 and 300 m."""
    spread = max(
        (haversine(center[0], center[1], mlat, mlon) for mlat, mlon in members),
        default=0.0,
    )
    return int(min(300, max(50, round(spread + 25))))


def excluded_by_places_or_dismissed(
    lat: float, lon: float, places: Iterable, dismissed: Iterable,
) -> bool:
    """Whether a point is spoken for: within ``max(radius, CLUSTER_EXCLUSION_METERS)``
    of a saved place, or inside a dismissed zone.

    ``places`` and ``dismissed`` are rows or dicts with ``lat``, ``lon`` and
    ``radius_meters``. The rule `discover` hides a cluster by, shared with
    place suggestions so both skip the same ground.
    """
    for place in places:
        distance = haversine(lat, lon, place["lat"], place["lon"])
        if distance <= max(place["radius_meters"], CLUSTER_EXCLUSION_METERS):
            return True
    for zone in dismissed:
        if haversine(lat, lon, zone["lat"], zone["lon"]) <= zone["radius_meters"]:
            return True
    return False


def resolve_cluster_for_point(
    db_path: str | Path,
    lat: float,
    lon: float,
    *,
    min_pings: int = 5,
    max_distance_m: float = 250.0,
) -> dict | None:
    """The discovered cluster nearest ``(lat, lon)``, or ``None``.

    A coordinate read off a day summary is one ping's position, which is
    a worse input than the cluster it belongs to: ``discover`` weights
    the centroid by ping count and fits the radius to the observed
    spread. Clusters carry no id — they are recomputed per run — so the
    coordinate stays the addressing mechanism and this resolves it.

    ``min_pings`` is lower than ``discover``'s own default because the
    caller has already named the stop: it is a point somebody is looking
    at, not a candidate competing for attention in a list.
    """
    clusters = _location_discover_places(db_path, min_pings=min_pings)["clusters"]
    scored = [
        (haversine(lat, lon, c["lat"], c["lon"]), c) for c in clusters
    ]
    scored = [(d, c) for d, c in scored if d <= max_distance_m]
    if not scored:
        return None
    return min(scored, key=lambda pair: pair[0])[1]


def assign_pings_to_place(
    conn,
    place_id: int,
    lat: float,
    lon: float,
    radius_meters: float,
) -> dict:
    """Bring ``location_pings.place_id`` into line with a place's geofence.

    ``place_id`` is resolved at ingest (``webhook_receiver.resolve_place``),
    so a place saved after the fact leaves every historical ping inside it
    at NULL and ``location_day_summary`` — which names a stop by joining
    ``location_pings.place_id`` to ``places.name`` — goes on reporting it
    as an unnamed coordinate. Moving or resizing a place has the mirror
    problem: its pings stay attached to a footprint that no longer
    contains them.

    Two halves, and both surfaces need both. A ping still attached to the
    place but now outside the circle is released; an *unattached* ping
    inside it is adopted. A place that has just been created only ever
    takes the second half, nothing being attached to it yet, which is why
    one helper serves create and update alike.

    Only unattached pings are adopted: the bounding box is centred on this
    place, so a neighbour's pings fall inside it wherever the two circles
    overlap, and reassigning those would silently move history from one
    place to another.

    What it deliberately does not touch is ``location_pings.visit_id``,
    nor the ``visits`` table behind it. A released ping keeps a
    ``visit_id`` naming a visit to the place it just left, and an
    adopted one may carry a visit belonging to somewhere else.
    ``location_db.update_ping_place`` is the writer that keeps the pair
    in step, and only the ingest path uses it; nothing outside
    ``webhook_receiver`` reads the column today, so this is latent
    rather than observable. ``reconcile_visits`` is what re-derives
    ``visits`` from ping ``place_id``, and it runs on a rolling window
    that a backfill of older pings falls outside — so the ping-derived
    surfaces (``location_day_summary``, ``_location_place_stats``) see
    a backfill and the ``visits`` table does not. Lifted verbatim from
    the web route, which has always behaved this way.

    Takes an open connection rather than a path — the caller writes the
    place and this in one transaction, and commits.
    """
    released = 0
    for row in conn.execute(
        "SELECT id, lat, lon FROM location_pings WHERE place_id = ?",
        (place_id,),
    ).fetchall():
        if haversine(lat, lon, row["lat"], row["lon"]) > radius_meters:
            conn.execute(
                "UPDATE location_pings SET place_id = NULL WHERE id = ?",
                (row["id"],),
            )
            released += 1

    # Rough bounding box to keep the haversine pass off the whole table
    # (1 degree of latitude is ~111 km). Two known limits, neither worth
    # carrying machinery for at the scale of one person's GPS history:
    # the box does not wrap the antimeridian, so a ping just across
    # +/-180 from the centre is missed; and the cosine floor caps dlon,
    # which *under*-covers above about 89 degrees of latitude rather
    # than merely avoiding a division by zero. The release half scans
    # the place's own rows and has neither problem.
    dlat = radius_meters / 111_000
    dlon = radius_meters / (
        111_000 * max(0.01, abs(math.cos(math.radians(lat))))
    )
    assigned = 0
    for row in conn.execute(
        """
        SELECT id, lat, lon FROM location_pings
        WHERE place_id IS NULL
          AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
        """,
        (lat - dlat, lat + dlat, lon - dlon, lon + dlon),
    ).fetchall():
        if haversine(lat, lon, row["lat"], row["lon"]) <= radius_meters:
            conn.execute(
                "UPDATE location_pings SET place_id = ? WHERE id = ?",
                (place_id, row["id"]),
            )
            assigned += 1

    return {"assigned": assigned, "released": released}


# ===========================================================================
# The query pipeline both surfaces read (F2)
# ===========================================================================
#
# ``day_summary``, ``current``, ``history`` and ``places`` used to exist
# twice — once in ``skills/location/__init__.py`` for the model and once
# in ``webui/app.py`` for the browser — and the two copies had drifted: only
# the web copy snapped a stop to its saved place's centre, only the skill
# copy carried the address parts and ``duration_minutes``, and an empty
# day came back under two different key sets. Nothing chose any of that.
#
# What stays at each surface is what is genuinely the surface's: the JSON
# envelope it has always printed, its own limit default, and — for
# ``location_history`` — the sort direction, which under a ``LIMIT``
# selects a different set of rows and is therefore a query parameter
# rather than a leftover difference. The reverse-geocode cache lives in
# the framework database, which the two surfaces reach by different
# routes, so it arrives as the ``geocode`` callable.
#
# Pinned by tests/test_location_surface_parity.py.


def resolve_timezone(tz: str | tzinfo | None) -> tuple[tzinfo, str]:
    """Return ``(zone, name)`` for a timezone given as a name or an object.

    An unresolvable name falls back to ``America/Los_Angeles`` — the
    behaviour both copies already had — while the *name* returned is the
    one that was asked for. That asymmetry is deliberate: the payload's
    ``timezone`` field reports the request, so a caller can see that what
    it asked for is not what it got.

    ``""`` is therefore reported as ``""`` rather than as the default it
    resolves to, which is not a nicety: `_get_location_config` hands the
    web route an empty string for a user with no timezone on their
    profile, and the copy this replaced reported it verbatim. Only
    ``None`` — nobody asked — reports the default as the answer.
    """
    if tz is None or isinstance(tz, str):
        name = "America/Los_Angeles" if tz is None else tz
        try:
            return ZoneInfo(name), name
        except Exception:
            return ZoneInfo("America/Los_Angeles"), name
    return tz, getattr(tz, "key", str(tz))


def utc_day_bounds(day: str, zone: tzinfo) -> tuple[str, str]:
    """The UTC half-open bounds ``[since, until)`` of one local calendar day."""
    day_start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=zone)
    day_end = day_start + timedelta(days=1)
    return (
        day_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        day_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def share_map_url(precision: str, lat: float, lon: float) -> str:
    """The OpenStreetMap link a shared observation carries, from its
    (already rounded, for area) coordinates. A held location post's approval
    checks its observation against this (`rooms.private_replies`)."""
    if precision == "area":
        return f"https://www.openstreetmap.org/#map=12/{lat}/{lon}"
    if precision == "exact":
        return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}"
    raise ValueError("precision must be exact or area")


# A fix stamped further ahead of now than this is a wrong device clock: it
# would sort above every real fix after it for as long as the row exists.
_MAX_CLOCK_SKEW_S = 120


def _newest_tracker_fix(
    conn: sqlite3.Connection, now: datetime,
) -> tuple[sqlite3.Row, datetime] | None:
    """The newest Overland row with a parseable time, finite in-range
    coordinates and a time at most ``_MAX_CLOCK_SKEW_S`` ahead of ``now``, with
    its parsed time. Shared by ``location_snapshot`` and ``places_anchor``,
    which differ only in what they require of the fix afterwards."""
    rows = conn.execute(
        """
        SELECT timestamp, lat, lon, accuracy, wifi_zone,
               julianday(timestamp) AS observed_day
        FROM location_pings
        WHERE source = 'overland' AND julianday(timestamp) IS NOT NULL
        ORDER BY julianday(timestamp) DESC, id DESC
        """
    )
    selected = None
    for row in rows:
        # SQLite rounds fractional seconds to milliseconds. Resolve the
        # leading index bucket with parse_ts so an older insertion with
        # a higher ID cannot displace a newer sub-millisecond observation.
        if selected is not None and row["observed_day"] < selected[0]["observed_day"]:
            break
        try:
            observed_at = datetime.fromtimestamp(parse_ts(row["timestamp"]), timezone.utc)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        lat, lon = row["lat"], row["lon"]
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            continue
        if not math.isfinite(lat) or not math.isfinite(lon):
            continue
        if not -90 <= lat <= 90 or not -180 <= lon <= 180:
            continue
        if (observed_at - now).total_seconds() > _MAX_CLOCK_SKEW_S:
            continue
        if selected is None or observed_at > selected[1]:
            selected = (row, observed_at)
    return selected


def location_snapshot(
    db_path: str | Path, *, now: datetime, precision: str,
    accuracy_threshold_m: float, allow_last_known: bool = False,
) -> dict:
    """Project one phone observation for sharing, without personal metadata.

    The caller checks authority and attaches the owner identity. No result
    exposes a stale timestamp unless last-known sharing was explicitly asked
    for. ``fresh_clock_skew`` marks an observation ahead by at most two minutes;
    its age is clamped to zero. Personal dashboard queries remain separate.
    """
    if precision not in {"exact", "area"}:
        raise ValueError("precision must be exact or area")
    if not math.isfinite(accuracy_threshold_m) or accuracy_threshold_m < 0:
        raise ValueError("accuracy_threshold_m must be finite and nonnegative")
    now = now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    unavailable = {"error": "no_fresh_location"}
    with location_db.connect(Path(db_path)) as conn:
        selected = _newest_tracker_fix(conn, now)

    if selected is None:
        return unavailable
    row, observed_at = selected
    age = (now - observed_at).total_seconds()
    lat, lon = row["lat"], row["lon"]
    # Accuracy is checked only after selection: a bad new fix cannot make
    # an older good point appear to be the user's current position.
    accuracy = row["accuracy"]
    if not isinstance(accuracy, (int, float)) or not math.isfinite(accuracy):
        return unavailable
    if not 0 <= accuracy <= accuracy_threshold_m:
        return unavailable
    if age > (86400 if allow_last_known else 900):
        return unavailable

    freshness = "fresh"
    if age < 0:
        freshness = "fresh_clock_skew"
    elif age > 900:
        freshness = "last_known"
    if precision == "area":
        lat, lon = round(lat, 2), round(lon, 2)
        accuracy = None
    map_url = share_map_url(precision, lat, lon)
    return {
        "precision": precision,
        "observed_at": observed_at.isoformat(),
        "age_seconds": max(0, age),
        "accuracy_m": accuracy,
        "observation_kind": "declared" if row["wifi_zone"] else "measured",
        "freshness": freshness,
        "lat": lat,
        "lon": lon,
        "map_url": map_url,
    }


def location_current(db_path: str | Path, *, tz: str | tzinfo | None = None) -> dict:
    """The most recent ping, and the visit that is still open.

    ``tz`` is accepted for symmetry with the other three entry points and
    is not read: every timestamp in this payload is the stored UTC string,
    and the one derived value — how long the open visit has been running —
    is a duration, which no timezone changes.
    """
    del tz
    with location_db.connect(Path(db_path)) as conn:
        row = conn.execute(
            """
            SELECT lp.timestamp, lp.lat, lp.lon, lp.altitude, lp.accuracy,
                   lp.activity_type, lp.battery, lp.wifi,
                   p.name as place_name
            FROM location_pings lp
            LEFT JOIN places p ON lp.place_id = p.id
            ORDER BY lp.timestamp DESC LIMIT 1
            """
        ).fetchone()
        if not row:
            return {"last_ping": None, "current_visit": None}

        last_ping = {
            "timestamp": row["timestamp"],
            "lat": row["lat"],
            "lon": row["lon"],
            # Metres as the device reported them; what they are measured
            # against varies by source and is not recorded. Null where the
            # fix was horizontal only, where the device flagged it
            # vertically invalid, and where the point is one the client
            # declared rather than measured (ISSUE-229).
            "altitude": row["altitude"],
            "accuracy": row["accuracy"],
            "activity_type": row["activity_type"],
            "battery": row["battery"],
            "wifi": row["wifi"],
            "place": row["place_name"],
        }

        visit_row = conn.execute(
            """
            SELECT place_name, entered_at, ping_count
            FROM visits
            WHERE exited_at IS NULL
            ORDER BY entered_at DESC LIMIT 1
            """
        ).fetchone()
        current_visit = None
        if visit_row:
            entered = visit_row["entered_at"]
            try:
                entered_dt = datetime.fromisoformat(entered)
                if entered_dt.tzinfo is None:
                    entered_dt = entered_dt.replace(tzinfo=timezone.utc)
                duration_min = int(
                    (datetime.now(timezone.utc) - entered_dt).total_seconds() / 60
                )
            except (ValueError, TypeError):
                duration_min = None
            # An entry stamped ahead of this clock (a fast device clock, a
            # replayed track) has no duration yet; Today printed it as "-444m".
            if duration_min is not None and duration_min < 0:
                duration_min = None
            current_visit = {
                "place_name": visit_row["place_name"],
                "entered_at": entered,
                "duration_minutes": duration_min,
                "ping_count": visit_row["ping_count"],
            }

        return {"last_ping": last_ping, "current_visit": current_visit}


_PING_COLUMNS = """
    SELECT lp.timestamp, lp.lat, lp.lon, lp.altitude, lp.accuracy,
           lp.activity_type, lp.speed, lp.battery, lp.source,
           p.name as place_name
    FROM location_pings lp
    LEFT JOIN places p ON lp.place_id = p.id
"""


def location_history(
    db_path: str | Path,
    *,
    since: str | None,
    until: str | None,
    limit: int,
    order: str = "asc",
    source: str | None = None,
) -> dict:
    """Pings across ``[since, until)``, or the most recent ``limit`` of them.

    ``order`` applies to the bounded query only. Unbounded, the question
    is "the newest ``limit`` pings", and the descending sort is what
    *selects* them rather than how they are presented — so that branch is
    always newest-first, as both copies already were.

    Bounded, the direction is a real parameter: with a ``LIMIT`` it picks
    the start of the window or its end. The map draws a polyline and reads
    the day forwards; the skill reads it newest-first, matching its own
    unbounded branch.

    ``limit`` of 0 means no limit on the bounded query and 100 on the
    unbounded one, which is what each caller relies on today.

    An ``order`` that is neither raises rather than defaulting. Under a
    ``LIMIT`` the direction selects a different set of rows, so a typo
    silently answering with the other end of the day is the one failure
    here that reads as data rather than as a bug.

    ``source`` keeps only pings from that source (``overland``, ``garmin``).
    Each ping carries its source either way: ``activity_type`` alone does not
    tell an imported watch track from the phone, which tags activities too.
    """
    if order not in ("asc", "desc"):
        raise ValueError(f"order must be 'asc' or 'desc', got {order!r}")
    direction = "ASC" if order == "asc" else "DESC"
    with location_db.connect(Path(db_path)) as conn:
        source_clause = " AND lp.source = ?" if source else ""
        source_params = [source] if source else []
        if since and until:
            query = (
                _PING_COLUMNS
                + " WHERE lp.timestamp >= ? AND lp.timestamp < ?"
                + source_clause
                + f" ORDER BY lp.timestamp {direction}"
            )
            params: list = [since, until, *source_params]
            if limit:
                query += " LIMIT ?"
                params.append(limit)
            rows = conn.execute(query, params).fetchall()
        else:
            where = " WHERE lp.source = ?" if source else ""
            rows = conn.execute(
                _PING_COLUMNS + where + " ORDER BY lp.timestamp DESC LIMIT ?",
                (*source_params, limit or 100),
            ).fetchall()

        pings = [
            {
                "timestamp": r["timestamp"],
                "lat": r["lat"],
                "lon": r["lon"],
                # See location_current for the three reasons this is null.
                "altitude": r["altitude"],
                "accuracy": r["accuracy"],
                "place": r["place_name"],
                "activity_type": r["activity_type"],
                "speed": r["speed"],
                "battery": r["battery"],
                "source": r["source"],
            }
            for r in rows
        ]
        return {"pings": pings, "count": len(pings)}


def places_anchor(conn: sqlite3.Connection, now: datetime | None = None) -> dict | None:
    """Newest usable tracker fix as {"lat", "lon", "timestamp", "source": "last_fix"}, or None.

    ``_newest_tracker_fix``, the selection ``location_snapshot`` makes,
    without its freshness and accuracy rules: a fix days old still names the
    city. A fix stamped in the future is skipped there, or it would stay the
    anchor until deleted.
    """
    selected = _newest_tracker_fix(conn, now or datetime.now(timezone.utc))
    if selected is None:
        return None
    row, observed_at = selected
    return {
        "lat": row["lat"],
        "lon": row["lon"],
        "timestamp": observed_at.isoformat(),
        "source": "last_fix",
    }


_PLACE_SEARCH_FIELDS = ("name", "category", "notes")


def place_search_tier(
    place: dict, terms: list[Term], folded_query: str, mode: str = "strict",
) -> int | None:
    """Rank of ``place`` for a query, or None when it does not match.

    ``folded_query`` is ``fold_text`` of the terms' texts joined by one
    space. Tier 0: the folded name equals it. Tier 1: every term (``relaxed``:
    some term) is in the folded name. Tier 2: every term (``relaxed``: some
    term) is in at least one of folded name, category or notes. Terms are
    substrings after folding. `web/src/lib/location-search.ts` ports this
    and `location-search.cases.json` holds the two together.
    """
    if mode not in ("strict", "relaxed"):
        raise ValueError(f"unknown match mode: {mode!r}")
    # A term of marks alone folds to "", which every field contains.
    needles = [needle for needle in (fold_text(term.text) for term in terms) if needle]
    if not needles:
        return None
    fields = [fold_text(place.get(key) or "") for key in _PLACE_SEARCH_FIELDS]
    combine = all if mode == "strict" else any
    if not combine(any(needle in field for field in fields) for needle in needles):
        return None
    name = fields[0]
    if name == folded_query:
        return 0
    if combine(needle in name for needle in needles):
        return 1
    return 2


def location_places(
    db_path: str | Path,
    *,
    near: Literal["last"] | tuple[float, float] | None = None,
    within_m: float | None = None,
    q: str | None = None,
) -> dict:
    """Every saved place with its ``visit_count``, in name order.

    ``near`` (``"last"`` for the newest tracker fix, or a ``(lat, lon)``
    point) adds ``distance_m`` to each place, sorts nearest first, keeps
    places within ``within_m`` when given, and adds ``anchor`` to the
    result. With ``near="last"`` and no usable fix, ``anchor`` is None and
    the places come back unfiltered in name order. ``q`` keeps only matching
    places, ranked by ``place_search_tier`` and then by distance or folded
    name; a ``q`` that parses to no terms filters nothing.
    """
    if within_m is not None and near is None:
        raise ValueError("within_m needs near")
    if near is not None and near != "last" and not isinstance(near, tuple):
        raise ValueError("near must be 'last' or a (lat, lon) tuple")
    terms = parse_query(q, phrases=True) if q else []
    with location_db.connect(Path(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, name, lat, lon, radius_meters, category, notes "
            "FROM places ORDER BY name"
        ).fetchall()
        visit_counts = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT place_id, COUNT(*) FROM visits "
                "WHERE place_id IS NOT NULL GROUP BY place_id"
            )
        }
        anchor = None
        if near == "last":
            anchor = places_anchor(conn)
        elif near is not None:
            lat, lon = near
            anchor = {"lat": lat, "lon": lon, "timestamp": None, "source": "point"}

    places = [
        {
            "id": r["id"],
            "name": r["name"],
            "lat": r["lat"],
            "lon": r["lon"],
            "radius_meters": r["radius_meters"],
            "category": r["category"],
            "notes": r["notes"],
            "visit_count": visit_counts.get(r["id"], 0),
        }
        for r in rows
    ]
    if anchor is not None:
        for place in places:
            place["distance_m"] = round(haversine(anchor["lat"], anchor["lon"], place["lat"], place["lon"]))
        if within_m is not None:
            places = [p for p in places if p["distance_m"] <= within_m]
        places.sort(key=lambda p: (p["distance_m"], p["name"]))

    if terms:
        folded_query = fold_text(terms_to_plain(terms))
        ranked = []
        for place in places:
            tier = place_search_tier(place, terms, folded_query)
            if tier is None:
                continue
            within_tier = place["distance_m"] if anchor is not None else fold_text(place["name"])
            ranked.append(((tier, within_tier, place["name"]), place))
        ranked.sort(key=lambda item: item[0])
        places = [place for _, place in ranked]

    if near is None:
        return {"places": places}
    return {"places": places, "anchor": anchor}


def _reading(db: str | Path | sqlite3.Connection):
    """A connection to read from: the one given, or a fresh one to the path."""
    if isinstance(db, sqlite3.Connection):
        return nullcontext(db)
    return location_db.connect(Path(db))


def _target_day(day: date | str | None, zone: tzinfo) -> str:
    if day is None:
        return datetime.now(zone).strftime("%Y-%m-%d")
    if isinstance(day, str):
        return day
    return day.isoformat()


def _read_day(
    conn: sqlite3.Connection,
    target_date: str,
    zone: tzinfo,
    saved_places: list[dict] | None,
) -> dict | None:
    """One local day's pings, split into activity segments and the phone's own.

    ``None`` when the day has no pings at all. Otherwise ``native`` (the
    deduplicated non-activity pings), ``segments``, ``saved_places`` (read
    here when not given) and ``closing_ping``, the first observation after
    the day that is somewhere other than where the day ended.
    """
    from istota.geo import (
        ACTIVITY_SOURCES,
        activity_segments,
        dedupe_near_duplicate_pings,
        is_activity,
    )

    since_utc, until_utc = utc_day_bounds(target_date, zone)
    rows = conn.execute(
        """
        SELECT lp.timestamp, lp.lat, lp.lon, lp.activity_type, lp.accuracy, lp.speed,
               lp.place_id, lp.source, p.name as place_name
        FROM location_pings lp
        LEFT JOIN places p ON lp.place_id = p.id
        WHERE lp.timestamp >= ? AND lp.timestamp < ?
        ORDER BY lp.timestamp ASC
        """,
        (since_utc, until_utc),
    ).fetchall()

    if not rows:
        return None

    if saved_places is None:
        saved_places = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, lat, lon, radius_meters FROM places"
            ).fetchall()
        ]

    # A recorded activity is reported as its own segment and kept out of
    # the stop clustering, which would otherwise absorb a loop that starts
    # and ends at one place into the stop around it (ISSUE-558).
    all_pings = [dict(r) for r in rows]
    segments = []
    others = []
    for seg in activity_segments(
        [p for p in all_pings if p["source"] in ACTIVITY_SOURCES]
    ):
        if is_activity(seg):
            segments.append(seg)
        else:
            others.extend(seg["pings"])
    others.extend(p for p in all_pings if p["source"] not in ACTIVITY_SOURCES)
    others.sort(key=lambda p: _parse_ts(p["timestamp"]))
    native = dedupe_near_duplicate_pings(others)

    # Where the day's last observation left the user. After a trailing
    # activity that is where the activity ended, not the stop before it.
    tail_place_id = native[-1]["place_id"] if native else None
    if segments and (
        not native
        or _parse_ts(segments[-1]["last_ts"]) > _parse_ts(native[-1]["timestamp"])
    ):
        end_place = _place_at(
            segments[-1]["last"]["lat"], segments[-1]["last"]["lon"], saved_places,
        )
        tail_place_id = end_place.get("id") if end_place else None

    # A stop still running at local midnight has no departure inside
    # the window; the first later ping somewhere else is what ends it.
    closing_ping = None
    if tail_place_id is not None:
        closing_row = conn.execute(
            """
            SELECT lp.timestamp, lp.lat, lp.lon, lp.activity_type, lp.accuracy, lp.speed,
                   lp.place_id, lp.source, p.name as place_name
            FROM location_pings lp
            LEFT JOIN places p ON lp.place_id = p.id
            WHERE lp.timestamp >= ? AND (lp.place_id IS NULL OR lp.place_id != ?)
            ORDER BY lp.timestamp ASC
            LIMIT 1
            """,
            (until_utc, tail_place_id),
        ).fetchone()
        if closing_row is not None:
            closing_ping = dict(closing_row)

    return {
        "native": native,
        "segments": segments,
        "saved_places": saved_places,
        "closing_ping": closing_ping,
    }


def _merged_stops(
    read: dict,
    zone: tzinfo,
    geocode: Callable[[float, float], dict] | None,
) -> tuple[list[dict], int]:
    """The day's stops, named, merged and timed, and the transit ping count.

    Each stop keeps the pipeline's own keys (raw ``first_ts`` / ``last_ts``,
    ``lat``, ``lon``, ``ping_count``, ``place_name``) beside the ones added
    here: ``location``, ``location_source``, the address parts for a
    geocoded stop, ``first_ts_local`` / ``last_ts_local`` and
    ``duration_minutes``.
    """
    from istota.geo import merge_consecutive_stops

    saved_places = read["saved_places"]
    stops, transit_pings = _stops_around_activities(
        read["native"], read["segments"], saved_places, read["closing_ping"],
    )

    for stop in stops:
        if stop["place_name"]:
            stop["location"] = stop["place_name"]
            stop["location_source"] = "saved_place"
            # Report the place's own centre rather than the centroid of
            # whichever pings landed: two visits to one place otherwise
            # plot a few metres apart.
            for sp in saved_places:
                if sp["name"] == stop["place_name"]:
                    stop["lat"] = sp["lat"]
                    stop["lon"] = sp["lon"]
                    break
        else:
            sp = _saved_place_at(stop["lat"], stop["lon"], saved_places)
            if sp is not None:
                stop["location"] = sp["name"]
                stop["location_source"] = "saved_place_proximity"
                stop["lat"] = sp["lat"]
                stop["lon"] = sp["lon"]
            else:
                geo = geocode(stop["lat"], stop["lon"]) if geocode else {}
                stop["location"] = (
                    geo.get("suburb")
                    or geo.get("neighborhood")
                    or geo.get("road")
                    or geo.get("city")
                    or "unknown"
                )
                stop["location_source"] = geo.get("source", "unknown")
                stop["road"] = geo.get("road")
                stop["neighborhood"] = geo.get("neighborhood")
                stop["suburb"] = geo.get("suburb")

        for key in ("first_ts", "last_ts"):
            stop[key + "_local"] = _local_hhmm(stop[key], zone)

    merged = merge_consecutive_stops(stops)

    for s in merged:
        s["duration_minutes"] = _duration_minutes(s["first_ts"], s["last_ts"])
    return merged, transit_pings


def day_stops(
    db: str | Path | sqlite3.Connection,
    *,
    day: date | str,
    tz: str | tzinfo | None,
    saved_places: list[dict] | None = None,
    geocode: Callable[[float, float], dict] | None = None,
) -> list[dict]:
    """One local day's merged stops, as `location_day_summary` builds them.

    The internal stop dicts, before the summary shapes its output: raw
    ``first_ts`` / ``last_ts``, ``lat``, ``lon``, ``ping_count``,
    ``duration_minutes``, ``location`` and ``location_source``. With no
    ``geocode`` a stop away from every saved place is ``unknown``, and two
    such stops in a row then share a name, so `geo.merge_consecutive_stops`
    joins them unless more than a few transit pings lie between.

    ``db`` is a path to ``location.db`` or an open connection with
    ``sqlite3.Row`` rows, so a caller holding a read-only connection (the
    place-suggestions dry run) reads through it.
    """
    zone, _tz_name = resolve_timezone(tz)
    target_date = _target_day(day, zone)
    with _reading(db) as conn:
        read = _read_day(conn, target_date, zone, saved_places)
    if read is None:
        return []
    merged, _transit = _merged_stops(read, zone, geocode)
    return merged


def location_day_summary(
    db_path: str | Path,
    *,
    day: date | str | None = None,
    tz: str | tzinfo | None = None,
    saved_places: list[dict] | None = None,
    geocode: Callable[[float, float], dict] | None = None,
) -> dict:
    """One local day's stops, named and timed.

    ``day`` defaults to today in ``tz`` and ``saved_places`` to the places
    table in ``db_path``; both are parameters so a caller that has already
    read them need not read them twice.

    ``geocode`` resolves a coordinate to an address dict. It is injected
    because the reverse-geocode cache lives in the framework database,
    which the skill reaches through ``ISTOTA_DB_PATH`` and the web app
    through the loaded config. ``None`` means no reverse geocoding is
    available and an unnamed stop is reported as ``unknown``.

    The stops come from the pipeline `day_stops` returns; this adds the
    activities and the output shape.
    """
    zone, tz_name = resolve_timezone(tz)
    target_date = _target_day(day, zone)

    with location_db.connect(Path(db_path)) as conn:
        read = _read_day(conn, target_date, zone, saved_places)

    if read is None:
        return {
            "date": target_date,
            "timezone": tz_name,
            "ping_count": 0,
            "transit_pings": 0,
            "stops": [],
            "activities": [],
        }

    native = read["native"]
    segments = read["segments"]
    saved_places = read["saved_places"]
    merged, transit_pings = _merged_stops(read, zone, geocode)

    activities = []
    for k, seg in enumerate(segments):
        # Only a stop in the stretch just before this activity can be the one
        # it left from; an earlier one is on the far side of another activity.
        stretch_start = _parse_ts(segments[k - 1]["last_ts"]) if k > 0 else None
        before = [
            s for s in merged
            if _parse_ts(s["first_ts"]) < _parse_ts(seg["first_ts"])
            and (stretch_start is None or _parse_ts(s["first_ts"]) >= stretch_start)
        ]
        start_place = _activity_start_place(
            seg["first"], before[-1] if before else None, saved_places,
        )
        # The end takes the ingest rule alone: it is the rule the stop
        # resuming after an activity is opened on, so a named end_place
        # always has that stop behind it.
        end_place = _place_at(seg["last"]["lat"], seg["last"]["lon"], saved_places)
        activities.append({
            "type": "activity",
            "activity": seg["activity"],
            "source": seg["source"],
            "start": _local_hhmm(seg["first_ts"], zone),
            "end": _local_hhmm(seg["last_ts"], zone),
            "duration_minutes": _duration_minutes(seg["first_ts"], seg["last_ts"]),
            "distance_km": round(seg["distance_m"] / 1000, 2),
            "ping_count": seg["ping_count"],
            "start_place": start_place,
            "end_place": end_place["name"] if end_place else None,
            "start_lat": round(seg["first"]["lat"], 5),
            "start_lon": round(seg["first"]["lon"], 5),
            "end_lat": round(seg["last"]["lat"], 5),
            "end_lon": round(seg["last"]["lon"], 5),
        })

    return {
        "date": target_date,
        "timezone": tz_name,
        "ping_count": len(native) + sum(seg["ping_count"] for seg in segments),
        "transit_pings": transit_pings,
        "stops": [
            {
                "type": "stop",
                "location": s["location"],
                "location_source": s.get("location_source"),
                "road": s.get("road"),
                "neighborhood": s.get("neighborhood"),
                "suburb": s.get("suburb"),
                "arrived": s.get("first_ts_local"),
                "departed": s.get("last_ts_local"),
                "duration_minutes": s.get("duration_minutes"),
                "ping_count": s["ping_count"],
                "lat": round(s["lat"], 5),
                "lon": round(s["lon"], 5),
            }
            for s in merged
        ],
        "activities": activities,
    }


def _saved_place_at(lat: float, lon: float, saved_places: list[dict]) -> dict | None:
    """The first saved place whose radius (at least 100 m) holds the point."""
    for sp in saved_places:
        if haversine(lat, lon, sp["lat"], sp["lon"]) <= max(sp["radius_meters"], 100):
            return sp
    return None


def _place_at(lat: float, lon: float, saved_places: list[dict]) -> dict | None:
    """The saved place ingest would have tagged this point with, as a dict.

    Nearest place inside its own radius: the rule that produced every stored
    ``place_id``, so an answer here can be compared against one. The 100 m
    floor in ``_saved_place_at`` is a naming convenience and is not that rule.
    """
    views = [SimpleNamespace(**sp) for sp in saved_places]
    match = resolve_place(lat, lon, views)
    return vars(match) if match is not None else None


def _activity_start_place(
    point: dict, previous_stop: dict | None, saved_places: list[dict],
) -> str | None:
    """The saved place an activity started at, by name.

    The ingest rule first. Failing that, the stop the activity left from,
    when that stop is at a saved place and the point is within the stop
    clustering radius of it: a run from the door can start a few metres
    outside a tight place radius while the stop before it says plainly where
    it was. That stop always closes on the activity's first point, so the
    name and the stop agree.
    """
    place = _place_at(point["lat"], point["lon"], saved_places)
    if place is not None:
        return place["name"]
    if previous_stop is None or previous_stop.get("location_source") not in (
        "saved_place", "saved_place_proximity",
    ):
        return None
    distance = haversine(point["lat"], point["lon"], previous_stop["lat"], previous_stop["lon"])
    if distance > STOP_CLUSTER_RADIUS_M:
        return None
    return previous_stop["location"]


def _local_hhmm(ts: str, zone: tzinfo) -> str:
    try:
        return _parse_ts(ts).astimezone(zone).strftime("%H:%M")
    except Exception:
        return ts


def _duration_minutes(first_ts: str, last_ts: str) -> int | None:
    try:
        return int((_parse_ts(last_ts) - _parse_ts(first_ts)).total_seconds() / 60)
    except (ValueError, TypeError):
        return None


def _stops_around_activities(
    native: list[dict],
    segments: list[dict],
    saved_places: list[dict],
    closing_ping: dict | None,
) -> tuple[list[dict], int]:
    """Cluster the phone's pings into stops, one stretch between activities at a time.

    Each stretch is clustered and transit-filtered on its own, so neither the
    clustering nor the transit filter's absorb-a-nearby-fragment rule can join
    a stop across an activity. A stretch ending in an activity closes on the
    activity's first ping, which is the ISSUE-332 rule: the first observation
    somewhere else is what bounds departure.

    A phone ping falling inside an activity's span is dropped. The watch was
    on the body; a phone left at home keeps declaring home (its wifi-zone
    points) through the whole run, and those would otherwise hold the stop
    open across it.
    """
    from istota.geo import cluster_pings, filter_transit_clusters

    spans = [(_parse_ts(s["first_ts"]), _parse_ts(s["last_ts"])) for s in segments]
    stretches: list[list[dict]] = [[] for _ in range(len(segments) + 1)]
    k = 0
    for ping in native:
        t = _parse_ts(ping["timestamp"])
        while k < len(spans) and t > spans[k][1]:
            k += 1
        if k < len(spans) and t >= spans[k][0]:
            continue
        stretches[k].append(ping)

    stops: list[dict] = []
    transit_pings = 0
    for k, stretch in enumerate(stretches):
        prev_seg = segments[k - 1] if k > 0 else None
        # A watch ping near the door can carry the place's id once the place
        # is backfilled, and a closing ping tagged with the stop's own place is
        # ignored. Leaving on a run is leaving, whatever the ping is tagged.
        if k < len(segments):
            stretch_closing = {**segments[k]["first"], "place_id": None}
        else:
            stretch_closing = closing_ping

        clusters: list[dict] = []
        if prev_seg is not None:
            reopened, stretch = _reopen_after_activity(
                prev_seg, stretch, stretch_closing, saved_places,
            )
            if reopened is not None:
                clusters.append(reopened)
        if stretch:
            clusters.extend(
                cluster_pings(stretch, radius_m=STOP_CLUSTER_RADIUS_M, closing_ping=stretch_closing)
            )

        stretch_stops, stretch_transit = filter_transit_clusters(clusters)
        transit_pings += stretch_transit
        if prev_seg is not None and stretch_stops:
            stretch_stops[0]["_follows_activity"] = True
        stops.extend(stretch_stops)
    return stops, transit_pings


def _reopen_after_activity(
    segment: dict,
    stretch: list[dict],
    closing: dict | None,
    saved_places: list[dict],
) -> tuple[dict | None, list[dict]]:
    """A stop at the place an activity ended, running until the user is seen leaving.

    A phone that stays home through a run is usually silent until the next
    departure, so after a run from the door there may be no ping at home for
    hours. The activity ending inside a saved place is the arrival; pings
    tagged with that place at the head of the next stretch are the stay;
    the first ping anywhere else closes it, with the same travel-time
    estimate a clustered stop gets.

    Returns the stop, or ``None`` when the activity did not end at a saved
    place or nothing after it says the user stayed, and the stretch with the
    pings the stop consumed removed.
    """
    from istota.geo import _estimated_departure_timestamp

    place = _place_at(segment["last"]["lat"], segment["last"]["lon"], saved_places)
    if place is None or place.get("id") is None:
        return None, stretch

    i = 0
    while i < len(stretch) and stretch[i].get("place_id") == place["id"]:
        i += 1
    consumed, rest = stretch[:i], stretch[i:]

    # Bridging the silence back to the activity's end is the ISSUE-332
    # extension run backwards, and it takes the same cap: a phone that next
    # reports home eleven hours later says nothing about the hours between.
    if consumed:
        silence = (
            _parse_ts(consumed[0]["timestamp"]) - _parse_ts(segment["last_ts"])
        ).total_seconds()
        if silence > MAX_STOP_EXTENSION_SECONDS:
            return None, stretch
    if rest:
        closing = rest[0]
    if not consumed and closing is None:
        return None, stretch

    anchor = consumed[-1] if consumed else segment["last"]
    if closing is not None:
        last_ts = _estimated_departure_timestamp(anchor, closing)
    else:
        last_ts = anchor["timestamp"]

    return {
        "lat": place["lat"],
        "lon": place["lon"],
        "ping_count": len(consumed),
        "first_ts": segment["last_ts"],
        "last_ts": last_ts,
        "place_id": place["id"],
        "place_name": place["name"],
    }, rest
