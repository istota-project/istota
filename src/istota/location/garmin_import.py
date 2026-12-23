"""Garmin GPS track import into the per-user location.db.

Pulls GPS tracks for watch-recorded running / hiking / walking activities
and inserts them into ``location_pings`` as ``source='garmin'`` pings,
**only where the phone-based Overland tracker has no native coverage** —
native always wins. See the spec ``garmin-track-import-to-location.md``.

This module is the shared core: the scheduler's nightly
``_module.location.garmin_track_import`` job, the operator script
(``scripts/import_garmin_tracks.py``) and the web "Import GPS tracks"
button (``POST /api/garmin/import-tracks``) all call :func:`import_tracks`.
It must run where ``location.db`` is writable (scheduler/web), never
inside a task sandbox (read-only DB). Dry-run is read-only.

The pure logic (``parse_ts`` / ``filter_shadowed`` / ``downsample`` /
``parse_polyline`` / ``parse_elevation_series`` / ``nearest_elevation``) is
unit-tested without Garmin or a DB.
"""

from __future__ import annotations

import bisect
import dataclasses
import datetime as _dt
import json
import logging
import math
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Options / result
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class ImportOptions:
    days_back: int = 7
    guard_band: float = 300.0            # temporal shadow band, seconds
    guard_radius: float = 150.0          # spatial shadow band, metres
    downsample_sec: float = 10.0         # min seconds between kept points
    maxpoly: int = 4000
    activity_types: str = "running,trail_running,hiking,walking"
    dry_run: bool = False
    workspace: str | None = None         # override config-based resolution


@dataclasses.dataclass
class ImportResult:
    dry_run: bool
    inserted_total: int
    activities: int                      # activities with a GPS track in window
    details: list[dict]                  # per-activity report rows

    def to_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "inserted": self.inserted_total,
            "activities": self.activities,
            "details": self.details,
        }


# ---------------------------------------------------------------------------
# Pure logic (importable + unit-tested without Garmin or a DB)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class TrackPoint:
    timestamp: str          # UTC ISO '%Y-%m-%dT%H:%M:%SZ'
    lat: float
    lon: float
    altitude: float | None
    speed: float | None
    activity_type: str      # canonical parent: running / hiking / walking


# Garmin fine-grained typeKey -> canonical parent stored on the ping.
_SUBTYPE_TO_PARENT = {
    "running": "running",
    "trail_running": "running",
    "track_running": "running",
    "treadmill_running": "running",   # no GPS; filtered earlier, mapped anyway
    "hiking": "hiking",
    "walking": "walking",
    "casual_walking": "walking",
    "speed_walking": "walking",
    "cycling": "cycling",
    "road_biking": "cycling",
    "mountain_biking": "cycling",
    "gravel_cycling": "cycling",
}


def collapse_subtype(type_key: str) -> str:
    """Map a Garmin ``activityType.typeKey`` to the canonical parent stored
    on the ping (``trail_running`` -> ``running``). Unknown keys pass
    through unchanged so nothing is silently mislabelled."""
    return _SUBTYPE_TO_PARENT.get(type_key, type_key)


def parse_ts(value: Any) -> float:
    """Permissively parse a timestamp to a float epoch (seconds, UTC).

    Native (Overland) timestamps are heterogeneous: the webhook stores the
    raw string, which may carry a trailing ``Z``, an explicit offset, or —
    on the fallback path — microseconds and no ``Z`` at all. Garmin points
    are converted to ``...Z`` on parse. Never string-compare timestamps;
    always go through here so the shadow filter compares real instants.

    Accepts an ISO-8601 string or an epoch (int/float seconds). Raises
    ValueError on an unparseable value so a caller can skip that point.
    """
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"unparseable timestamp: {value!r}")
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = _dt.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    return dt.timestamp()


def epoch_ms_to_iso_z(ms: Any) -> str:
    """Garmin polyline epoch-ms (GMT) → UTC ISO ``%Y-%m-%dT%H:%M:%SZ`` —
    the format native pings use. Raises ValueError on a bad value.

    Every bad value, which is what the one ``except ValueError`` around the
    call site assumes: ``fromtimestamp`` answers an out-of-range epoch with
    OverflowError and an ``inf`` with OverflowError or OSError depending on
    the platform, so without the re-raise one malformed point aborts the
    whole activity rather than being skipped.
    """
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        raise ValueError(f"bad epoch-ms: {ms!r}")
    if not math.isfinite(ms):
        raise ValueError(f"non-finite epoch-ms: {ms!r}")
    try:
        dt = _dt.datetime.fromtimestamp(ms / 1000.0, tz=_dt.timezone.utc)
    except (OverflowError, OSError) as exc:
        raise ValueError(f"epoch-ms out of range: {ms!r}") from exc
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# Elevation lives in the *other* half of a get_activity_details response.
# ``geoPolylineDTO.polyline`` carries lat/lon/time/speed and an ``altitude``
# Garmin leaves null on a watch-recorded activity, so every imported point
# landed with altitude NULL (ISSUE-488). The per-point elevation is in
# ``activityDetailMetrics``, rows of bare numbers whose columns are named by
# ``metricDescriptors``.
#
# Descriptor keys in priority order: ``directElevation`` is the fused /
# barometric series, ``directGpsElevation`` the GPS-derived one, noisier but
# present when the first is not.
_ELEVATION_METRIC_KEYS = ("directElevation", "directGpsElevation")
_TIMESTAMP_METRIC_KEY = "directTimestamp"

# Metres per unit, by the descriptor's declared unit. Anything not in here
# drops the series rather than storing a number in unknown units: altitude
# stays NULL, exactly as it is without this code at all, and the operator
# gets a warning naming what arrived. The column is metres everywhere else —
# native pings fill it in metres and `location-elevation.ts` plots it as
# metres — so a unit we guessed wrong at is a silent 3.28x error in a number
# that looks entirely plausible.
_ELEVATION_UNIT_METRES = {
    "meter": 1.0, "metre": 1.0, "meters": 1.0, "metres": 1.0, "m": 1.0,
    "foot": 0.3048, "feet": 0.3048, "ft": 0.3048,
}

# Which field of the descriptor's ``unit`` object names the unit. The shape
# is the unverified half of ISSUE-488, so more than one spelling is read —
# each candidate still has to name a unit in the table above, so an extra
# spelling cannot admit a wrong conversion, only a right one we would
# otherwise have refused.
_ELEVATION_UNIT_FIELDS = ("key", "unitKey", "displayUnit")

# A declared conversion factor other than 1.0 drops the series too, and is
# not applied. Whether it multiplies or divides is exactly what this module
# cannot verify, and a factor of 100 on a "meter" column is the same silent
# wrongness an unknown unit is refused for.
_ELEVATION_FACTOR_TOLERANCE = 1e-6

# Altitudes outside this range are not Earth. The guard is against a
# descriptor whose ``metricsIndex`` does not mean what we think: reading the
# timestamp column as elevation yields ~1.7e12, which this catches. It does
# not catch a plausible-looking mix-up — a heart rate of 140 reads as 140 m —
# which is what the per-activity join report exists for.
ELEVATION_MIN_M = -500.0
ELEVATION_MAX_M = 9000.0

# How far a metric sample may sit from a polyline point and still be used.
# The two arrays are sampled independently, so a point rarely lands on a
# sample exactly. The importer now asks for both at the same cap (``maxpoly``
# for ``maxPolylineSize`` and ``maxChartSize`` alike), so in the ordinary
# case the grids are comparable; 15s also covers the case where the metrics
# come back sparser than asked for — 2000 rows over a six-hour activity sit
# ~11s apart, worst case ~5s from any given point — and elevation moves by a
# few metres at most over 15s of running or hiking. Inferred from the SDK's
# defaults rather than observed on a live response.
ELEVATION_JOIN_TOLERANCE_SEC = 15.0


def parse_elevation_series(details: dict | None) -> list[tuple[float, float]]:
    """Sorted ``(epoch_seconds, metres)`` samples from the metrics half of a
    ``get_activity_details`` response, for joining onto polyline points.

    Returns ``[]`` for any payload this does not recognise — no metrics half,
    no elevation column, no timestamp column, an elevation unit that is not a
    known length, or an elevation column sharing the timestamp's own index.
    The caller then leaves altitude unset, which is the behaviour without
    this function at all. Samples outside :data:`ELEVATION_MIN_M` ..
    :data:`ELEVATION_MAX_M` are dropped individually.
    """
    d = details or {}
    descriptors = d.get("metricDescriptors")
    rows = d.get("activityDetailMetrics")
    if not isinstance(descriptors, list) or not isinstance(rows, list):
        return []

    ts_index: int | None = None
    elev_index: int | None = None
    elev_rank = len(_ELEVATION_METRIC_KEYS)
    elev_factor = 1.0
    for desc in descriptors:
        if not isinstance(desc, dict):
            continue
        key = desc.get("key")
        index = desc.get("metricsIndex")
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            continue
        if key == _TIMESTAMP_METRIC_KEY:
            ts_index = index
            continue
        if key not in _ELEVATION_METRIC_KEYS:
            continue
        rank = _ELEVATION_METRIC_KEYS.index(key)
        if rank >= elev_rank:
            continue
        factor = _elevation_unit_factor(desc.get("unit"))
        if factor is None:
            # Not "leaving altitude unset": a lower-ranked column may still be
            # usable, and saying otherwise sent an operator looking in the
            # wrong place for the one shape this module cannot verify.
            logger.warning(
                "garmin elevation metric %s declares an unusable unit %r; "
                "ignoring that column", key, desc.get("unit"),
            )
            continue
        elev_index, elev_rank, elev_factor = index, rank, factor
    if ts_index is None or elev_index is None:
        return []
    if elev_index == ts_index:
        # Two columns cannot be one. Reading the timestamp as elevation is the
        # failure this catches before the range guard has to.
        logger.warning(
            "garmin elevation and timestamp metrics share index %d; "
            "ignoring the elevation series", ts_index,
        )
        return []

    series: list[tuple[float, float]] = []
    dropped = 0
    for row in rows:
        values = row.get("metrics") if isinstance(row, dict) else row
        if not isinstance(values, list):
            continue
        if len(values) <= ts_index or len(values) <= elev_index:
            continue
        ms = _opt_float(values[ts_index])
        elev = _opt_float(values[elev_index])
        if ms is None or elev is None:
            continue
        metres = elev * elev_factor
        if not ELEVATION_MIN_M <= metres <= ELEVATION_MAX_M:
            dropped += 1
            continue
        series.append((ms / 1000.0, metres))
    if dropped:
        logger.warning(
            "garmin elevation: dropped %d of %d samples outside %g..%g m",
            dropped, len(rows), ELEVATION_MIN_M, ELEVATION_MAX_M,
        )
    series.sort(key=lambda sample: sample[0])
    return series


def _elevation_unit_factor(unit: Any) -> float | None:
    """Metres per declared unit, or None when the unit is not a known length.

    A wholly absent unit reads as metres, which is what the API documents for
    this column. A unit object that is *present* but names nothing we
    recognise does not: it is the case where Garmin told us something and we
    could not read it, so it fails closed. Those two used to be one branch,
    which made the fail-closed claim depend on the field being spelled
    exactly ``key`` — the same guess the fixtures were written from.
    """
    if unit is None:
        return 1.0
    if not isinstance(unit, dict):
        return None
    factor = unit.get("factor")
    if factor is not None:
        f = _opt_float(factor)
        if f is None or abs(f - 1.0) > _ELEVATION_FACTOR_TOLERANCE:
            return None
    for field in _ELEVATION_UNIT_FIELDS:
        name = unit.get(field)
        if isinstance(name, str):
            metres = _ELEVATION_UNIT_METRES.get(name.strip().lower())
            if metres is not None:
                return metres
    return None


def nearest_elevation(
    series: list[tuple[float, float]],
    epoch: float,
    tolerance: float = ELEVATION_JOIN_TOLERANCE_SEC,
) -> float | None:
    """Elevation of the sample closest to ``epoch``, or None when the
    nearest one is further off than ``tolerance`` seconds. ``series`` must be
    sorted, as :func:`parse_elevation_series` returns it. An exact tie goes
    to the later sample, which is arbitrary but fixed — pinned by a test so a
    future ``<=`` edit is visible rather than silent."""
    if not series:
        return None
    i = bisect.bisect_left(series, (epoch,))
    best: float | None = None
    best_gap = tolerance
    for j in (i - 1, i):
        if 0 <= j < len(series):
            gap = abs(series[j][0] - epoch)
            if gap <= best_gap:
                best_gap = gap
                best = series[j][1]
    return best


def parse_polyline(details: dict, activity_type: str) -> list[TrackPoint]:
    """Extract normalized trackpoints from a ``get_activity_details``
    response. Empty / missing polyline → ``[]``. A point with a malformed
    timestamp or missing lat/lon is skipped, not fatal, and a point repeating
    an earlier point's timestamp is dropped.

    Per-point keys (confirmed against the live API): ``lat``, ``lon``,
    ``altitude``, ``speed``, ``time`` (epoch ms, GMT). ``altitude`` is null
    on a watch-recorded activity, so where it is missing the elevation is
    joined on by timestamp from the response's metrics half — see
    :func:`parse_elevation_series`.
    """
    parent = collapse_subtype(activity_type)
    dto = (details or {}).get("geoPolylineDTO") or {}
    raw = dto.get("polyline") or []
    elevations = parse_elevation_series(details)
    out: list[TrackPoint] = []
    seen: set[str] = set()
    joined = 0
    for pt in raw:
        if not isinstance(pt, dict):
            continue
        lat = pt.get("lat")
        lon = pt.get("lon")
        if lat is None or lon is None:
            continue
        try:
            ts = epoch_ms_to_iso_z(pt.get("time"))
        except ValueError:
            logger.debug("skipping polyline point with bad time: %r", pt.get("time"))
            continue
        # A track can carry its final point twice (a last record and a lap
        # end), and nothing downstream compares points within one track.
        if ts in seen:
            continue
        seen.add(ts)
        altitude = _opt_float(pt.get("altitude"))
        if altitude is None and elevations:
            altitude = nearest_elevation(elevations, float(pt["time"]) / 1000.0)
            if altitude is not None:
                joined += 1
        out.append(TrackPoint(
            timestamp=ts,
            lat=float(lat),
            lon=float(lon),
            altitude=altitude,
            speed=_opt_float(pt.get("speed")),
            activity_type=parent,
        ))
    if out:
        logger.debug(
            "polyline: %d points, %d elevations joined from %d metric samples",
            len(out), joined, len(elevations),
        )
    return out


def _opt_float(v: Any) -> float | None:
    """A usable float, or None. Non-finite is None rather than passed on:
    ``json.loads`` accepts the bare ``Infinity`` / ``NaN`` literals, so a
    provider can hand us one, and SQLite stores ``inf`` in a REAL column
    happily — after which `json.dumps` emits a token no strict client
    accepts. A NaN also breaks any sort it reaches."""
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def downsample(points: list[TrackPoint], seconds: float) -> list[TrackPoint]:
    """Reduce to at most one point per ``seconds``, always keeping the first
    and last point of the activity. Input assumed time-sorted; a
    non-positive interval is a no-op (returns the input)."""
    if seconds <= 0 or len(points) <= 2:
        return list(points)
    kept: list[TrackPoint] = [points[0]]
    last_epoch = parse_ts(points[0].timestamp)
    for pt in points[1:-1]:
        e = parse_ts(pt.timestamp)
        if e - last_epoch >= seconds:
            kept.append(pt)
            last_epoch = e
    kept.append(points[-1])
    return kept


def filter_shadowed(
    points: list[TrackPoint],
    native: Iterable[tuple[float, float, float]],
    band_sec: float,
    radius_m: float,
) -> list[TrackPoint]:
    """Spatiotemporal native-coverage filter — the heart of the importer.

    A Garmin point is **shadowed** (dropped) iff some native point exists
    within ``band_sec`` seconds AND ``radius_m`` metres of it. Both
    conditions are required: a phone left at home keeps emitting *stationary*
    native pings for the whole activity window, so a temporal-only rule
    would wrongly shadow an entire watch-only run. The spatial gate means a
    native ping only shadows the position it actually recorded.

    ``native`` is an iterable of ``(epoch_seconds, lat, lon)``. The caller
    supplies native DB pings (source != 'garmin') PLUS this-run's
    already-inserted imports, so two overlapping activities can't
    double-insert. Two-pointer walk over time-sorted inputs; the haversine
    check runs only for native points inside the ``band_sec`` window.
    """
    from istota.geo import haversine

    nat = sorted(native, key=lambda n: n[0])
    if not nat:
        return list(points)

    decorated = []
    for pt in points:
        try:
            decorated.append((parse_ts(pt.timestamp), pt))
        except ValueError:
            logger.debug("skipping point with bad ts in filter: %r", pt.timestamp)
            continue
    decorated.sort(key=lambda d: d[0])

    kept: list[TrackPoint] = []
    lo = 0
    n = len(nat)
    for epoch, pt in decorated:
        while lo < n and nat[lo][0] < epoch - band_sec:
            lo += 1
        shadowed = False
        j = lo
        while j < n and nat[j][0] <= epoch + band_sec:
            _, nlat, nlon = nat[j]
            if haversine(pt.lat, pt.lon, nlat, nlon) <= radius_m:
                shadowed = True
                break
            j += 1
        if not shadowed:
            kept.append(pt)
    return kept


# ---------------------------------------------------------------------------
# DB glue (needs a real location.db; tested against a temp file)
# ---------------------------------------------------------------------------


def load_native_points(
    conn, t0: str, t1: str, band_sec: float,
) -> list[tuple[float, float, float]]:
    """Native (source != 'garmin') pings in [t0 - band, t1 + band] as
    (epoch, lat, lon). Over-select and filter by parsed epoch — timestamps
    are string-heterogeneous, so a plain BETWEEN on strings is unsafe.

    ``wifi_zone`` rows are excluded, and that exclusion is the difference
    between shadowing a watch track with coverage and shadowing it with an
    assertion. A wifi-zone row is a coordinate the phone *declares* while it
    is on the configured home SSID, not a fix it took (ISSUE-229, which added
    the column so a declared point stays identifiable). It records where the
    phone claims to be, which says nothing about whether that position was
    observed — so it cannot stand in for a watch fix there.

    Left in, it does not merely fail to help, it deletes: a run that starts
    and ends at the door passes within ``guard_radius`` of the parked phone
    twice, so the phone shadows the first and last stretch of every activity
    while covering neither (ISSUE-348). Measured on a 22-minute run, all 32
    shadowing pings were declared points and the track lost its first 151 m
    and its last 171 m.

    A phone that is genuinely stationary and taking *real* fixes is a
    narrower version of the same trap and is deliberately not handled here;
    those rows are at least measurements, and nothing has been observed
    hitting it.
    """
    lo_epoch = parse_ts(t0) - band_sec
    hi_epoch = parse_ts(t1) + band_sec
    rows = conn.execute(
        "SELECT timestamp, lat, lon FROM location_pings "
        "WHERE source != 'garmin' AND wifi_zone = 0"
    ).fetchall()
    out: list[tuple[float, float, float]] = []
    for r in rows:
        try:
            e = parse_ts(r["timestamp"])
        except (ValueError, TypeError):
            continue
        if lo_epoch <= e <= hi_epoch:
            out.append((e, float(r["lat"]), float(r["lon"])))
    return out


def evict_activity_imports(conn, t0: str, t1: str) -> int:
    """Delete this window's prior Garmin imports so the run starts from a
    clean slate (discards imports a later native upload has since covered).
    Keyed on source='garmin' within the activity's time span."""
    lo_epoch = parse_ts(t0)
    hi_epoch = parse_ts(t1)
    rows = conn.execute(
        "SELECT id, timestamp FROM location_pings WHERE source = 'garmin'"
    ).fetchall()
    to_delete = []
    for r in rows:
        try:
            e = parse_ts(r["timestamp"])
        except (ValueError, TypeError):
            continue
        if lo_epoch <= e <= hi_epoch:
            to_delete.append(r["id"])
    for pid in to_delete:
        conn.execute("DELETE FROM location_pings WHERE id = ?", (pid,))
    return len(to_delete)


def insert_points(conn, points: list[TrackPoint]) -> int:
    """Insert surviving Garmin points as placeless (place_id=NULL) route
    breadcrumbs tagged source='garmin', with received_at set to the point's
    own historical timestamp (retention correctness)."""
    from istota.location import db as location_db

    for pt in points:
        location_db.insert_ping(
            conn, pt.timestamp, pt.lat, pt.lon,
            altitude=pt.altitude,
            speed=pt.speed,
            activity_type=pt.activity_type,
            place_id=None,
            source="garmin",
            received_at=pt.timestamp,
        )
    return len(points)


# ---------------------------------------------------------------------------
# Garmin activity-summary helpers
# ---------------------------------------------------------------------------


def activity_span(activity: dict) -> tuple[str, str] | None:
    """(startISO, endISO) in UTC 'Z' form for an activity summary, or None
    if it lacks the fields. Uses startTimeGMT + duration."""
    start = activity.get("startTimeGMT")
    dur = activity.get("duration")
    if not start:
        return None
    try:
        dt0 = _dt.datetime.strptime(start, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=_dt.timezone.utc,
        )
    except (ValueError, TypeError):
        return None
    dt1 = dt0 + _dt.timedelta(seconds=float(dur or 0))
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    return dt0.strftime(fmt), dt1.strftime(fmt)


def activity_type_key(activity: dict) -> str:
    return ((activity.get("activityType") or {}).get("typeKey")) or ""


def has_gps(activity: dict) -> bool:
    if activity.get("hasPolyline") is True:
        return True
    return bool(
        activity.get("startLatitude") is not None
        and activity.get("distance")
    )


def parent_types_for(type_keys: Iterable[str]) -> list[str]:
    """The parent activity types to actually query (get_activities_by_date
    accepts parent types only, not subtypes)."""
    return sorted({collapse_subtype(k) for k in type_keys})


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _daterange_local(days_back: int, today: _dt.date) -> tuple[str, str]:
    """Requested [start, end] local dates, widened one day each side so an
    activity whose local date differs from its UTC date isn't missed."""
    start = today - _dt.timedelta(days=days_back + 1)
    end = today + _dt.timedelta(days=1)
    return start.isoformat(), end.isoformat()


def _resolve_db_path(user_id: str, options: ImportOptions, config):
    """Return an initialised per-user location.db path.

    ``config.db_path`` is pinned to the framework DB by the caller so
    config-based resolution is CWD-independent; ``options.workspace``
    overrides it entirely (used by tests / ad-hoc runs)."""
    from istota.location import db as location_db
    if options.workspace:
        from istota.location.workspace import synthesize_location_context
        ctx = synthesize_location_context(user_id, Path(options.workspace))
    else:
        from istota.location._loader import resolve_for_user
        ctx = resolve_for_user(user_id, config)
    location_db.init_db(ctx.db_path)
    return ctx.db_path


def import_tracks(
    user_id: str,
    *,
    framework_db_path: Path,
    config=None,
    options: ImportOptions | None = None,
) -> ImportResult:
    """Import (or, when ``options.dry_run``, plan) Garmin GPS tracks for
    ``user_id`` into their location.db. Returns a structured
    :class:`ImportResult` — no printing.

    ``config`` is the loaded :class:`istota.config.Config`; when ``None`` it
    is loaded and its ``db_path`` pinned to ``framework_db_path`` (the CLI
    path). The web endpoint passes the app-state config. Raises
    ``GarminAuthError`` / ``GarminRateLimited`` / ``GarminUnavailable`` from the health.garmin layer
    for the caller to map to a response.
    """
    from istota.health import garmin as gm
    from istota.location import db as location_db

    options = options or ImportOptions()
    framework_db_path = Path(framework_db_path)

    if config is None:
        from istota.config import load_config
        config = load_config()
        config.db_path = framework_db_path

    adapter = gm.acquire_client(
        framework_db_path, user_id, persist_rotation=not options.dry_run,
    )

    type_keys = [t.strip() for t in options.activity_types.split(",") if t.strip()]
    allow = set(type_keys)
    today = _dt.date.today()
    start_d, end_d = _daterange_local(options.days_back, today)

    activities: list[dict] = []
    seen_ids: set = set()
    for parent in parent_types_for(type_keys):
        listed = adapter.get_activities_by_date(start_d, end_d, parent) or []
        for act in listed:
            aid = act.get("activityId")
            if aid in seen_ids:
                continue
            if activity_type_key(act) not in allow:
                continue
            seen_ids.add(aid)
            activities.append(act)
    activities.sort(key=lambda a: a.get("startTimeGMT") or "")

    db_path = _resolve_db_path(user_id, options, config)
    report: list[dict] = []
    total_inserted = 0

    if options.dry_run:
        with location_db.connect(db_path) as conn:
            occupancy: list[tuple[float, float, float]] = []
            for act in activities:
                row = _process_activity(
                    adapter, act, conn, options, occupancy, write=False,
                )
                if row:
                    report.append(row)
        return ImportResult(True, 0, len(report), report)

    with _user_lock(user_id):
        occupancy = []
        for act in activities:
            with location_db.connect(db_path) as conn:
                row = _process_activity(
                    adapter, act, conn, options, occupancy, write=True,
                )
                conn.commit()
                if row:
                    report.append(row)
                    total_inserted += row["inserted"]
    _record_telemetry(framework_db_path, user_id, total_inserted, len(report))
    return ImportResult(False, total_inserted, len(report), report)


def _fetch_points(adapter, act, options: ImportOptions):
    if not has_gps(act):
        return None, None
    span = activity_span(act)
    if span is None:
        return None, None
    # maxchart bounds activityDetailMetrics the way maxpoly bounds the
    # polyline. They are asked for at the same cap so the elevation series is
    # sampled no more coarsely than the track it has to join onto; left at the
    # SDK's default 2000 it was half the polyline's resolution, and a long
    # activity's points fell outside the join tolerance near the end.
    details = adapter.get_activity_details(
        str(act.get("activityId")),
        maxpoly=options.maxpoly,
        maxchart=options.maxpoly,
    )
    if not details:
        return None, span
    pts = parse_polyline(details, activity_type_key(act))
    if not pts:
        return None, span  # hasPolyline true but empty → no-GPS
    _report_elevation_join(act, details, pts)
    return downsample(pts, options.downsample_sec), span


def _report_elevation_join(act, details, pts: list[TrackPoint]) -> None:
    """Say, above DEBUG, when a track came back without elevation.

    ISSUE-488's own caveat is that the metrics half of the response was never
    captured from this deployment, and every way of getting its shape wrong
    fails closed — which is indistinguishable from the bug it fixes. Without
    this the first real run could not tell "Garmin has no elevation for this
    activity" from "we are reading the wrong key", which is the whole
    question. One line per activity, so it is bounded by the window.
    """
    missing = sum(1 for p in pts if p.altitude is None)
    if not missing:
        return
    samples = len(parse_elevation_series(details))
    logger.warning(
        "garmin activity %s: %d of %d track points have no altitude "
        "(%d usable elevation samples in the response)",
        act.get("activityId"), missing, len(pts), samples,
    )


def _process_activity(adapter, act, conn, options, occupancy, *, write: bool):
    """Shared plan/import path. ``write`` gates eviction + insertion."""
    from istota.location import db as location_db

    pts, span = _fetch_points(adapter, act, options)
    if not pts or span is None:
        return None
    t0, t1 = span
    fetched = len(pts)
    if write:
        # Before the ranges are read, so a history delete cannot land between
        # that read and the insert. The fetch above holds no lock.
        conn.execute("BEGIN IMMEDIATE")
    deleted = location_db.get_deleted_ranges(conn)
    pts = [p for p in pts if not location_db.in_deleted_range(deleted, parse_ts(p.timestamp))]
    if write:
        evict_activity_imports(conn, t0, t1)
    native = load_native_points(conn, t0, t1, options.guard_band)
    kept = filter_shadowed(
        pts, list(native) + occupancy, options.guard_band, options.guard_radius,
    )
    if write:
        insert_points(conn, kept)
    occupancy.extend((parse_ts(p.timestamp), p.lat, p.lon) for p in kept)
    return {
        "activity_id": act.get("activityId"),
        "type": activity_type_key(act),
        "start": span[0],
        "distance_m": act.get("distance"),
        "fetched": fetched,
        "inserted": len(kept),
        "shadowed": len(pts) - len(kept),
        "in_deleted_time": fetched - len(pts),
        # Surfaced rather than logged so the import endpoint and the cron
        # script both answer "did elevation land" without debug logging.
        "no_altitude": sum(1 for p in kept if p.altitude is None),
    }


def _record_telemetry(framework_db, user_id, inserted, activities):
    try:
        import sqlite3

        from istota import db as framework
        conn = sqlite3.connect(framework_db)
        conn.row_factory = sqlite3.Row
        try:
            framework.kv_set(
                conn, user_id, "garmin_import", "last_run",
                json.dumps({
                    "at": _dt.datetime.now(_dt.timezone.utc).strftime(
                        "%Y-%m-%dT%H:%M:%SZ",
                    ),
                    "inserted": inserted,
                    "activities": activities,
                }),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — telemetry must never fail a run
        logger.debug("garmin_import telemetry write failed: %s", exc)


@contextmanager
def _user_lock(user_id: str):
    """Host-local exclusive lock so a manual/web backfill and the nightly
    cron can't interleave evict/insert on the same activity."""
    import fcntl
    import re
    import tempfile

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", user_id) or "_"
    lock_path = Path(tempfile.gettempdir()) / f"istota-garmin-import-{safe}.lock"
    with open(lock_path, "w") as fp:
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
