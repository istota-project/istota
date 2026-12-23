"""Shared geographic utility functions."""

import math
import sqlite3
from datetime import timedelta

_EARTH_RADIUS_M = 6_371_000  # meters

# A closing ping can arrive long after a tracker stopped reporting at a place.
# Six hours covers an ordinary long stop without assigning an overnight outage
# to it. When the closing ping has no usable speed, 30 mph gives a conservative
# road-travel estimate instead of treating a distant observation as departure.
MAX_STOP_EXTENSION_SECONDS = 6 * 60 * 60
DEFAULT_TRAVEL_SPEED_MPS = 13.4


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Haversine distance in meters between two lat/lon points."""
    lat1_r, lon1_r = math.radians(lat1), math.radians(lon1)
    lat2_r, lon2_r = math.radians(lat2), math.radians(lon2)

    dlat = lat2_r - lat1_r
    dlon = lon2_r - lon1_r

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1_r) * math.cos(lat2_r) * math.sin(dlon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return _EARTH_RADIUS_M * c


def resolve_place(lat: float, lon: float, places: list) -> object | None:
    """The nearest place whose own radius holds the point, or None.

    This is the rule ingest tags a ping's ``place_id`` with, so anything
    comparing a place it resolves against a stored ``place_id`` has to use
    it too. Places are read by attribute (``lat``, ``lon``, ``radius_meters``).
    """
    best = None
    best_dist = float("inf")

    for place in places:
        dist = haversine(lat, lon, place.lat, place.lon)
        if dist <= place.radius_meters and dist < best_dist:
            best = place
            best_dist = dist

    return best


def reverse_geocode(lat: float, lon: float, conn: sqlite3.Connection) -> dict:
    """Reverse geocode coordinates, using DB cache when available."""
    from istota.db import get_reverse_geocode, cache_reverse_geocode

    cached = get_reverse_geocode(conn, lat, lon)
    if cached:
        cached["source"] = "cache"
        return cached

    try:
        from geopy.geocoders import Nominatim

        geolocator = Nominatim(user_agent="istota")
        result = geolocator.reverse(
            f"{lat}, {lon}", exactly_one=True, language="en", timeout=10,
        )
        if result:
            addr = result.raw.get("address", {})
            out = {
                "display_name": result.address,
                "neighborhood": addr.get("quarter") or addr.get("neighbourhood"),
                "suburb": addr.get("suburb"),
                "road": addr.get("road"),
                "city": addr.get("city"),
                "raw": addr,
                "source": "nominatim",
            }
            cache_reverse_geocode(conn, lat, lon, out)
            conn.commit()
            return out
    except Exception as e:
        return {"error": str(e), "source": "error"}

    return {"error": "no result", "source": "error"}


def _parse_ts(ts: str):
    """Parse an ISO-8601 timestamp to a tz-aware datetime (assumes UTC if naive)."""
    from datetime import datetime, timezone

    if ts.endswith("Z"):
        ts = ts[:-1] + "+00:00"
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def cluster_dwell_seconds(cluster: dict) -> float:
    """Duration of a cluster in seconds (first_ts to last_ts)."""
    return (_parse_ts(cluster["last_ts"]) - _parse_ts(cluster["first_ts"])).total_seconds()


def _timestamp_gap_seconds(ts_a: str, ts_b: str) -> float:
    """Seconds between two ISO-8601 timestamps."""
    return abs((_parse_ts(ts_b) - _parse_ts(ts_a)).total_seconds())


def dedupe_near_duplicate_pings(
    pings: list[dict],
    window_seconds: float = 5.0,
) -> list[dict]:
    """Drop dual-source artifacts where the phone reports two fixes within seconds.

    Overland on iOS occasionally emits one high-accuracy GPS fix plus one
    low-accuracy cell/Wi-Fi fix within a few seconds. The cell/Wi-Fi fix is
    typically anchored away from the real position (e.g., near home/cell tower)
    and can carry ``activity_type=None``. Left in, these create zigzag patterns
    that fragment clusters and break trip detection.

    For each pair of consecutive pings within ``window_seconds``:
      1. If exactly one has ``activity_type`` set → keep it.
      2. Else if one has smaller ``accuracy`` → keep it.
      3. Else (ambiguous) → keep both. We'd rather preserve a real fix than
         drop one based on a guess.

    Pings must be sorted by timestamp ascending. Input is not mutated.
    See ISSUE-059 for the data analysis behind these rules.
    """
    if not pings:
        return []

    kept: list[dict] = [pings[0]]
    for current in pings[1:]:
        prev = kept[-1]
        try:
            dt = _timestamp_gap_seconds(prev["timestamp"], current["timestamp"])
        except Exception:
            kept.append(current)
            continue

        if dt > window_seconds:
            kept.append(current)
            continue

        prev_act = prev.get("activity_type")
        curr_act = current.get("activity_type")
        if prev_act and not curr_act:
            continue  # drop current
        if curr_act and not prev_act:
            kept[-1] = current
            continue

        prev_acc = prev.get("accuracy")
        curr_acc = current.get("accuracy")
        if prev_acc is not None and curr_acc is not None:
            if prev_acc < curr_acc:
                continue  # prev is better, drop current
            if curr_acc < prev_acc:
                kept[-1] = current
                continue

        kept.append(current)

    return kept


def cluster_pings(
    pings: list[dict],
    radius_m: float = 200,
    max_gap_seconds: float = 300,
    closing_ping: dict | None = None,
) -> list[dict]:
    """Cluster pings into stops based on spatial proximity.

    Pings must be sorted by timestamp ascending.
    Returns list of clusters with centroid, time range, and ping count.

    Split conditions (any triggers a new cluster):
    - Ping is farther than ``radius_m`` from the running centroid.
    - Ping is farther than ``radius_m * 1.5`` from the cluster's first ping
      (origin anchor — prevents centroid drift along a route).
    - Time gap between consecutive pings exceeds ``max_gap_seconds``.
    """
    if not pings:
        return []

    clusters: list[dict] = []
    current = {
        "pings": [pings[0]],
        "lat_sum": pings[0]["lat"],
        "lon_sum": pings[0]["lon"],
    }
    origin_lat = pings[0]["lat"]
    origin_lon = pings[0]["lon"]
    origin_limit = radius_m * 1.5

    for ping in pings[1:]:
        centroid_lat = current["lat_sum"] / len(current["pings"])
        centroid_lon = current["lon_sum"] / len(current["pings"])
        dist_centroid = haversine(centroid_lat, centroid_lon, ping["lat"], ping["lon"])
        dist_origin = haversine(origin_lat, origin_lon, ping["lat"], ping["lon"])

        # Time gap between this ping and the previous one
        prev_ts = current["pings"][-1]["timestamp"]
        gap = _timestamp_gap_seconds(prev_ts, ping["timestamp"])

        if dist_centroid <= radius_m and dist_origin <= origin_limit and gap <= max_gap_seconds:
            current["pings"].append(ping)
            current["lat_sum"] += ping["lat"]
            current["lon_sum"] += ping["lon"]
        else:
            clusters.append(_finalize_cluster(current, next_ping=ping))
            current = {
                "pings": [ping],
                "lat_sum": ping["lat"],
                "lon_sum": ping["lon"],
            }
            origin_lat = ping["lat"]
            origin_lon = ping["lon"]

    clusters.append(_finalize_cluster(current, next_ping=closing_ping))
    return clusters


# Min pings tagged with the same place_id required to attribute a cluster to
# that place. The webhook tags a ping with place_id only when the ping falls
# inside the geofence; at the typical 10s ping cadence, 3 tagged pings means
# the user spent ≥20s inside the geofence — enough to rule out drive-bys
# (a 30 mph car traverses a 150m-diameter geofence in ~12s, producing 1-2
# tagged pings) while still capturing brief legitimate stops. See ISSUE-062.
MIN_PLACE_PINGS = 3


def _format_timestamp_like(dt, source: str) -> str:
    rendered = dt.isoformat()
    if source.endswith("Z") and rendered.endswith("+00:00"):
        return rendered[:-6] + "Z"
    return rendered


def _estimated_departure_timestamp(last_inside: dict, closing_ping: dict) -> str:
    last_inside_dt = _parse_ts(last_inside["timestamp"])
    closing_dt = _parse_ts(closing_ping["timestamp"])
    gap_seconds = (closing_dt - last_inside_dt).total_seconds()
    if gap_seconds <= 0:
        return last_inside["timestamp"]

    distance_m = haversine(
        last_inside["lat"], last_inside["lon"],
        closing_ping["lat"], closing_ping["lon"],
    )
    speed = closing_ping.get("speed")
    if not isinstance(speed, (int, float)) or not math.isfinite(speed) or speed <= 0:
        speed = DEFAULT_TRAVEL_SPEED_MPS

    travel_seconds = distance_m / speed
    extension_seconds = max(0.0, gap_seconds - travel_seconds)
    extension_seconds = min(extension_seconds, MAX_STOP_EXTENSION_SECONDS)
    departure_dt = last_inside_dt + timedelta(seconds=extension_seconds)

    if departure_dt == closing_dt:
        return closing_ping["timestamp"]
    return _format_timestamp_like(departure_dt, closing_ping["timestamp"])


def _finalize_cluster(cluster: dict, next_ping: dict | None = None) -> dict:
    n = len(cluster["pings"])
    lat = cluster["lat_sum"] / n
    lon = cluster["lon_sum"] / n

    # Place attribution by majority vote: tally place_id occurrences across
    # member pings and require at least MIN_PLACE_PINGS to attribute the
    # cluster to a place. Using per-ping geofence matches as ground truth
    # sidesteps centroid contamination — walking legs and crosswalk waits
    # can drag the centroid outside a place's radius (ISSUE-062), but the
    # pings inside the geofence still carry the correct place_id.
    counts: dict[int, int] = {}
    names: dict[int, str] = {}
    for p in cluster["pings"]:
        pid = p.get("place_id")
        if pid is None:
            continue
        counts[pid] = counts.get(pid, 0) + 1
        if pid not in names and p.get("place_name"):
            names[pid] = p["place_name"]

    place_id = None
    place_name = None
    if counts:
        best_pid, best_count = max(counts.items(), key=lambda kv: kv[1])
        if best_count >= MIN_PLACE_PINGS:
            place_id = best_pid
            place_name = names.get(best_pid)

    last_ts = cluster["pings"][-1]["timestamp"]
    if place_id is not None:
        last_inside_index = max(
            i for i, ping in enumerate(cluster["pings"])
            if ping.get("place_id") == place_id
        )
        closing_ping = next(
            (
                ping for ping in cluster["pings"][last_inside_index + 1:]
                if ping.get("place_id") != place_id
            ),
            None,
        )
        if closing_ping is None and next_ping is not None:
            if next_ping.get("place_id") != place_id:
                closing_ping = next_ping
        if closing_ping is not None:
            last_inside = cluster["pings"][last_inside_index]
            last_ts = _estimated_departure_timestamp(last_inside, closing_ping)

    return {
        "lat": lat,
        "lon": lon,
        "ping_count": n,
        "first_ts": cluster["pings"][0]["timestamp"],
        "last_ts": last_ts,
        "place_id": place_id,
        "place_name": place_name,
    }


# Sources whose pings are a recorded activity rather than ambient tracking.
# A watch track is imported only where the phone has no coverage, and only
# for the activity types the importer asks for, so its pings are exact.
ACTIVITY_SOURCES = frozenset({"garmin"})

# A longer silence inside one source's pings starts a new activity. The
# importer drops points the phone already covered, which can leave holes in
# a track; ten minutes keeps those holes inside one activity.
ACTIVITY_SEGMENT_GAP_SECONDS = 600

# Below this a run of watch pings is a stray fix, not an activity, and is
# left to the stop clustering like any other ping rather than splitting a stop.
ACTIVITY_MIN_PINGS = 3
ACTIVITY_MIN_SECONDS = 120


def is_activity(segment: dict) -> bool:
    """Whether a segment from ``activity_segments`` is long enough to report."""
    if segment["ping_count"] < ACTIVITY_MIN_PINGS:
        return False
    return _timestamp_gap_seconds(segment["first_ts"], segment["last_ts"]) >= ACTIVITY_MIN_SECONDS


def activity_segments(pings: list[dict]) -> list[dict]:
    """Group activity-source pings into contiguous activity segments.

    ``pings`` must be sorted by timestamp and hold only pings whose
    ``source`` is in ``ACTIVITY_SOURCES``. A segment breaks on a change of
    source or ``activity_type``, or on a gap over
    ``ACTIVITY_SEGMENT_GAP_SECONDS``. Distance is the length of the
    polyline through the segment's pings.
    """
    segments: list[dict] = []
    current: list[dict] = []

    def flush():
        if not current:
            return
        distance = 0.0
        for a, b in zip(current, current[1:]):
            distance += haversine(a["lat"], a["lon"], b["lat"], b["lon"])
        segments.append({
            "activity": current[0].get("activity_type"),
            "source": current[0].get("source"),
            "pings": list(current),
            "first": current[0],
            "last": current[-1],
            "first_ts": current[0]["timestamp"],
            "last_ts": current[-1]["timestamp"],
            "ping_count": len(current),
            "distance_m": distance,
        })

    for ping in pings:
        if current:
            prev = current[-1]
            same_kind = (
                ping.get("source") == prev.get("source")
                and ping.get("activity_type") == prev.get("activity_type")
            )
            gap = _timestamp_gap_seconds(prev["timestamp"], ping["timestamp"])
            if not same_kind or gap > ACTIVITY_SEGMENT_GAP_SECONDS:
                flush()
                current = []
        current.append(ping)
    flush()
    return segments


# Max transit pings between same-location stops before they're treated as
# separate visits.  1-3 stray pings are GPS glitches; 4+ indicates a real trip.
MERGE_TRANSIT_THRESHOLD = 3


def filter_transit_clusters(
    clusters: list[dict],
    min_pings: int = 3,
    min_dwell_seconds: float = 300,
    merge_radius_m: float = 100,
) -> tuple[list[dict], int]:
    """Separate stop clusters from transit clusters.

    Returns (stops, total_transit_pings).  Each stop dict gets a
    ``_transit_pings_before`` key recording how many transit pings were
    filtered since the previous stop.

    Small clusters within *merge_radius_m* of the previous surviving stop
    are absorbed into it rather than discarded.  This handles indoor GPS
    gaps where the phone is stationary but pings are sparse.
    """
    stops: list[dict] = []
    transit_pings = 0
    transit_pings_since_last_stop = 0
    for c in clusters:
        has_place = bool(c["place_name"])
        few_pings = c["ping_count"] < min_pings
        short_dwell = cluster_dwell_seconds(c) < min_dwell_seconds
        if not has_place and (few_pings or short_dwell):
            # Before discarding, check if this fragment is at the same
            # location as the previous stop (indoor GPS gap scenario)
            if stops and haversine(
                stops[-1]["lat"], stops[-1]["lon"], c["lat"], c["lon"]
            ) <= merge_radius_m:
                stops[-1]["last_ts"] = c["last_ts"]
                stops[-1]["ping_count"] += c["ping_count"]
                continue
            transit_pings += c["ping_count"]
            transit_pings_since_last_stop += c["ping_count"]
            continue
        c["_transit_pings_before"] = transit_pings_since_last_stop
        transit_pings_since_last_stop = 0
        stops.append(c)
    return stops, transit_pings


# Default radius (meters) for proximity-based merge of unnamed stops.
MERGE_PROXIMITY_RADIUS_M = 150


def _stop_dwell_seconds(stop: dict) -> float:
    """Dwell time of a stop in seconds (first_ts to last_ts)."""
    return (_parse_ts(stop["last_ts"]) - _parse_ts(stop["first_ts"])).total_seconds()


def merge_consecutive_stops(stops: list[dict], proximity_radius_m: float = MERGE_PROXIMITY_RADIUS_M) -> list[dict]:
    """Merge consecutive stops at the same location.

    Stops separated by significant transit (> ``MERGE_TRANSIT_THRESHOLD``
    filtered pings) are kept separate even if they share a location name.

    For non-saved-place stops, also merges by spatial proximity when
    coordinates are within ``proximity_radius_m`` — handles GPS drift
    causing different reverse-geocoded names for the same physical location.
    When merging by proximity, keeps the name from the longer stop.
    """
    merged: list[dict] = []
    for stop in stops:
        # Two stops at one place either side of a recorded activity are two
        # visits, however few transit pings separate them (ISSUE-558), and so
        # are two either side of time the user deleted (#1399).
        if (
            not merged
            or stop.get("_transit_pings_before", 0) > MERGE_TRANSIT_THRESHOLD
            or stop.get("_starts_apart")
        ):
            merged.append(stop)
            continue

        prev = merged[-1]
        same_name = prev["location"] == stop["location"]
        # Proximity merge: both stops must be non-saved-place (reverse-geocoded)
        both_unnamed = (
            prev.get("location_source") not in ("saved_place", "saved_place_proximity")
            and stop.get("location_source") not in ("saved_place", "saved_place_proximity")
        )
        nearby = False
        if both_unnamed and not same_name:
            nearby = haversine(prev["lat"], prev["lon"], stop["lat"], stop["lon"]) <= proximity_radius_m

        if same_name or nearby:
            # When merging by proximity, keep the longer stop's name
            if nearby and not same_name:
                if _stop_dwell_seconds(stop) > _stop_dwell_seconds(prev):
                    prev["location"] = stop["location"]
                    prev["location_source"] = stop.get("location_source")
                    prev["road"] = stop.get("road")
                    prev["neighborhood"] = stop.get("neighborhood")
                    prev["suburb"] = stop.get("suburb")
            prev["last_ts"] = stop["last_ts"]
            prev["last_ts_local"] = stop.get("last_ts_local")
            prev["ping_count"] += stop["ping_count"]
        else:
            merged.append(stop)
    return merged
