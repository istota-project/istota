"""Location tracking skill — GPS data from Overland iOS app.

CLI:
    python -m istota.skills.location current
    python -m istota.skills.location history [--limit N] [--date YYYY-MM-DD] [--tz TZ] [--source overland|garmin]
    python -m istota.skills.location places [--near | --at LAT,LON] [--within-km KM] [--search TEXT]
    python -m istota.skills.location learn NAME [--lat N --lon N] [--from-cluster] [--backfill] [--category CAT] [--radius N] [--notes TXT]
    python -m istota.skills.location update (--name NAME | --id ID) [--rename NEW] [--category CAT] [--radius N] [--notes TXT] [--lat N] [--lon N] [--backfill]
    python -m istota.skills.location delete (--name NAME | --id ID)
    python -m istota.skills.location reverse-geocode --lat N --lon N
    python -m istota.skills.location day-summary --date YYYY-MM-DD [--tz TZ]
    python -m istota.skills.location discover [--min-pings N]
    python -m istota.skills.location dismiss-cluster --lat N --lon N [--radius M]
    python -m istota.skills.location list-dismissed
    python -m istota.skills.location restore-dismissed CLUSTER_ID
    python -m istota.skills.location place-stats (--name NAME | --id ID)

Per-user split: per-user GPS data lives in ``location.db`` resolved
via ``LOCATION_DB_PATH`` (set by the ``setup_env`` hook below). Two
subcommands also need the framework-side geocode caches and read
``ISTOTA_DB_PATH`` for those.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from istota.lib.duration_parse import parse_duration
from istota.skills._cli import fail as _fail, parse_and_resolve, run_skill_cli


def setup_env(ctx) -> dict[str, str]:
    """Inject LOCATION_DB_PATH for the per-user location.db.

    Self-gates on ``Config.is_module_enabled(user_id, "location")``.
    Returns ``{}`` (no env contribution) when the module is disabled
    for the user, when workspace_path is unset, or when any
    other resolution gate fails.
    """
    from istota import location as _location  # noqa: PLC0415

    config = ctx.config
    user_id = ctx.task.user_id
    try:
        loc_ctx = _location.resolve_for_user(user_id, config)
    except _location.UserNotFoundError:
        return {}
    # Lazy init so the CLI works even before a GPS ping has ever arrived.
    # Mirrors the webhook receiver and the /location/* web routes, both of
    # which init_db before connecting. Without this a read on a fresh box
    # raises "unable to open database file" (the dir doesn't exist yet).
    _location.init_db(loc_ctx.db_path)
    return {"LOCATION_DB_PATH": str(loc_ctx.db_path)}


def _get_location_db_path() -> str:
    db_path = os.environ.get("LOCATION_DB_PATH", "")
    if not db_path:
        _fail("LOCATION_DB_PATH not set")
    return db_path


def _get_framework_db_path() -> str:
    """Path to framework istota.db — only needed for geocode caches."""
    db_path = os.environ.get("ISTOTA_DB_PATH", "")
    if not db_path:
        _fail("ISTOTA_DB_PATH not set")
    return db_path


def _connect_location() -> sqlite3.Connection:
    """Open a raw connection to per-user location.db.

    Subcommands use raw connections (rather than the package's
    contextmanager) because they read+commit+close inline; the manager
    pattern is awkward when the conn outlives a single ``with`` block.
    """
    conn = sqlite3.connect(_get_location_db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _tz_name(args) -> str:
    return getattr(args, "tz", None) or os.environ.get("TZ", "America/Los_Angeles")


def cmd_share(args):
    from istota import db
    from istota.config import load_config
    from istota.location.sharing import request_location_share, share_location_snapshot
    from istota.relay.requests import RequestError

    actor = os.environ.get("ISTOTA_USER_ID", "")
    task = os.environ.get("ISTOTA_TASK_ID", "")
    path = os.environ.get("ISTOTA_DB_PATH", "")
    if not actor or not task.isdecimal() or not path:
        raise RequestError("task_unavailable")
    # A timed share's maps are decided by each reader's `room location` query.
    if args.duration_seconds is not None and args.map == "off":
        raise RequestError("map_not_applicable")
    try:
        with db.get_db(Path(path)) as conn:
            options = dict(actor_user_id=actor, task_id=int(task), request_key=args.request_key,
                           room=args.room, precision=args.precision, now=datetime.now(timezone.utc))
            if args.duration_seconds is not None:
                result = request_location_share(
                    conn, load_config(), duration_seconds=args.duration_seconds, **options)
            else:
                result = share_location_snapshot(
                    conn, load_config(), allow_last_known=args.last_known,
                    map_card=args.map != "off", **options)
    except sqlite3.Error:
        raise RequestError("location_temporarily_unavailable") from None
    print(json.dumps(result))


def _manage_sharing(args, *, stop):
    from istota import db
    from istota.config import load_config
    from istota.location import sharing
    from istota.relay.requests import RequestError
    from istota.rooms import private_replies
    from istota.rooms.scopes import canonical_token

    actor = os.environ.get("ISTOTA_USER_ID", "")
    task_id = os.environ.get("ISTOTA_TASK_ID", "")
    path = os.environ.get("ISTOTA_DB_PATH", "")
    if not actor or not task_id.isdecimal() or not path:
        raise RequestError("task_unavailable")
    try:
        with db.get_db(Path(path)) as conn:
            own_turn = sharing.stopping_task if stop else sharing._interactive_task
            task = own_turn(conn, load_config(), actor_user_id=actor, task_id=int(task_id))
            own = canonical_token(conn, task.conversation_token)
            shared = private_replies.is_shared_room(conn, own, is_group_chat=task.is_group_chat)
            now = datetime.now(timezone.utc)
            if not stop:
                result = sharing.list_location_shares(
                    conn, actor_user_id=actor, room_token=own if shared else None, now=now)
            else:
                target = None
                if not args.all:
                    if shared:
                        target = own
                        if args.room and private_replies._post_target(conn, task, actor, args.room) != own:
                            raise RequestError("private_turn_required")
                    else:
                        if not args.room:
                            raise RequestError("no_target_room")
                        target = private_replies._post_target(conn, task, actor, args.room)
                result = sharing.revoke_location_shares(
                    conn, actor_user_id=actor, room_token=target, all_rooms=args.all, now=now)
    except sqlite3.Error:
        raise RequestError("location_temporarily_unavailable") from None
    print(json.dumps(result))


def cmd_sharing(args):
    _manage_sharing(args, stop=False)


def cmd_unshare(args):
    _manage_sharing(args, stop=True)


# What the trackers send and the Garmin import writes. Anything else in the
# field was typed by whoever holds a device's token.
_ACTIVITIES = frozenset({
    "stationary", "walking", "running", "cycling", "driving",
    "other", "automotive_navigation", "fitness", "other_navigation", "airborne",
    "hiking", "trail_running",
})


def _fence_tracker_text(entry: dict | None) -> None:
    """Fence the free text a tracker reported, in place: the wifi's name and
    an activity outside the usual words."""
    from istota.lib.untrusted import frame_untrusted

    if not entry:
        return
    if entry.get("wifi"):
        entry["wifi"] = frame_untrusted(entry["wifi"], "tracker data")
    activity = entry.get("activity_type")
    if activity and activity not in _ACTIVITIES:
        entry["activity_type"] = frame_untrusted(activity, "tracker data")


def cmd_current(args):
    from istota.location.logic import location_current

    result = location_current(_get_location_db_path())
    _fence_tracker_text(result["last_ping"])
    print(json.dumps(result))


def cmd_history(args):
    from istota.location.logic import location_history, resolve_timezone, utc_day_bounds

    since = until = None
    if args.date:
        zone, _ = resolve_timezone(_tz_name(args))
        since, until = utc_day_bounds(args.date, zone)
        limit = args.limit or 0
    else:
        limit = args.limit or 20

    result = location_history(
        _get_location_db_path(),
        since=since,
        until=until,
        limit=limit,
        # Newest first, matching the undated branch. The map reads the same
        # window forwards; see location_history for why that is a parameter.
        order="desc",
        source=getattr(args, "source", None),
    )
    for ping in result["pings"]:
        _fence_tracker_text(ping)
    print(json.dumps(result["pings"]))


def _parse_at(value: str) -> tuple[float, float]:
    parts = value.split(",")
    try:
        if len(parts) != 2:
            raise ValueError
        lat, lon = float(parts[0]), float(parts[1])
    except ValueError:
        _fail(f"--at must be LAT,LON (got {value!r})")
    # Same wording as learn's checks; NaN fails both comparisons too.
    if not -90.0 <= lat <= 90.0:
        _fail(f"--at latitude must be between -90 and 90 (got {lat})")
    if not -180.0 <= lon <= 180.0:
        _fail(f"--at longitude must be between -180 and 180 (got {lon})")
    return lat, lon


def cmd_places(args):
    import math

    from istota.location.logic import location_places

    near = None
    if getattr(args, "near", False):
        near = "last"
    at = getattr(args, "at", None)
    if at is not None:
        near = _parse_at(at)

    within_m = None
    within_km = getattr(args, "within_km", None)
    if within_km is not None:
        if near is None:
            _fail("--within-km needs --near or --at")
        if not math.isfinite(within_km) or within_km <= 0:
            _fail(f"--within-km must be a number greater than 0 (got {within_km})")
        within_m = within_km * 1000

    result = location_places(
        _get_location_db_path(),
        near=near,
        within_m=within_m,
        q=getattr(args, "search", None),
    )
    if near is None:
        print(json.dumps(result["places"]))
    else:
        # With an anchor the model needs its age to say "near you" honestly.
        print(json.dumps({"anchor": result["anchor"], "places": result["places"]}))


class _LearnRefused(Exception):
    """A `learn` argument error, raised so the caller can close its conn."""


def _learn_coordinates(args, conn):
    """Where a new place goes, and which of the three ways said so.

    The workflow that produces a naming request is the reverse of the
    one this command used to serve: a day summary or `discover` surfaces
    a stop from hours ago, and by then the device is somewhere else. So
    explicit coordinates win, a discovered cluster refines them, and the
    newest ping is the fallback it always was.

    Raises ``_LearnRefused`` rather than calling ``_fail`` directly, so
    ``cmd_learn`` can close the connection it opened before exiting —
    the code this replaced closed it on the one failure path it had.

    Returns ``(lat, lon, source, cluster)``.
    """
    from istota.location import db as location_db
    from istota.location.logic import CLUSTER_EXCLUSION_METERS, resolve_cluster_for_point

    lat = getattr(args, "lat", None)
    lon = getattr(args, "lon", None)
    if (lat is None) != (lon is None):
        raise _LearnRefused("--lat and --lon must be given together")
    if lat is not None:
        # The model picks these values and nothing downstream refuses a
        # nonsense one: haversine does not raise, so an out-of-range
        # centre would be compared against every ping at ingest forever.
        if not -90.0 <= lat <= 90.0:
            raise _LearnRefused(f"--lat must be between -90 and 90 (got {lat})")
        if not -180.0 <= lon <= 180.0:
            raise _LearnRefused(f"--lon must be between -180 and 180 (got {lon})")

    if getattr(args, "from_cluster", False):
        if lat is None:
            raise _LearnRefused(
                "--from-cluster needs --lat and --lon to resolve against"
            )
        # Reads through its own connection. Safe only because nothing has
        # been written yet: a second connection cannot see this one's
        # uncommitted rows, so resolving after the upsert would have
        # `discover`'s own too-close-to-a-saved-place filter read stale
        # state. Keep this call ahead of the write.
        cluster = resolve_cluster_for_point(_get_location_db_path(), lat, lon)
        if cluster is None:
            raise _LearnRefused(
                f"No discovered cluster near {lat:.5f}, {lon:.5f}. "
                f"`discover` hides a cluster within {CLUSTER_EXCLUSION_METERS}m "
                "of a place that is already saved, so this also fails when "
                "re-siting an existing place or naming a stop next to one. "
                "Drop --from-cluster to use the coordinates as given."
            )
        return cluster["lat"], cluster["lon"], "cluster", cluster

    if lat is not None:
        return lat, lon, "argument", None

    ping = location_db.get_latest_ping(conn)
    if not ping:
        raise _LearnRefused("No location pings found")
    return ping.lat, ping.lon, "latest_ping", None


def cmd_learn(args):
    from istota.location import db as location_db
    from istota.location.logic import assign_pings_to_place

    conn = _connect_location()
    try:
        name = args.name
        category = args.category or "other"
        notes = (getattr(args, "notes", None) or "").strip() or None

        try:
            lat, lon, source, cluster = _learn_coordinates(args, conn)
        except _LearnRefused as exc:
            _fail(str(exc))
        # A cluster's radius is fitted to the spread of the pings it was
        # derived from, which is a better answer than the flag's default.
        asked_radius = getattr(args, "radius", None)
        radius = cluster["radius_meters"] if cluster else (asked_radius or 100)

        place_id = location_db.upsert_place(
            conn, name, lat, lon,
            radius_meters=radius, category=category, notes=notes,
        )

        # Opt-in: `place_id` is resolved at ingest, so adopting the pings
        # already inside the new geofence is what makes the stop that
        # prompted the naming read as this place in every later summary.
        # It rewrites history, and a generous radius can absorb a
        # neighbour's pings, so the caller asks for it.
        #
        # Both halves are reported, because `upsert_place` is
        # ON CONFLICT DO UPDATE: `learn` on a name that already exists
        # *moves* that place, and the release half then detaches the
        # pings the old footprint held. Reporting the adopt count alone
        # said "nothing happened to history" while rewriting rows.
        counts = None
        if getattr(args, "backfill", False):
            counts = assign_pings_to_place(conn, place_id, lat, lon, radius)

        conn.commit()
    finally:
        conn.close()

    payload = {
        "status": "ok",
        "place": name,
        "lat": round(lat, 6),
        "lon": round(lon, 6),
        "radius_meters": radius,
        "notes": notes,
        # Which of the three inputs sited the place. Without this a
        # geofence saved at the device's current position is
        # indistinguishable in the output from one saved where it was
        # asked to go.
        "source": source,
        "backfilled_pings": counts["assigned"] if counts else None,
        "released_pings": counts["released"] if counts else None,
        "message": f"Saved '{name}' at {lat:.4f}, {lon:.4f}.",
    }
    if cluster:
        payload["cluster"] = {
            "total_pings": cluster["total_pings"],
            "radius_meters": cluster["radius_meters"],
            "first_seen": cluster["first_seen"],
            "last_seen": cluster["last_seen"],
        }
        # `--radius` has no meaning here and saying so beats a number
        # the caller asked for being silently replaced.
        if asked_radius is not None:
            payload["radius_overridden"] = asked_radius
    print(json.dumps(payload))


def _resolve_place(conn, name=None, place_id=None):
    """Find a place by name or ID. Returns (place, error_msg)."""
    from istota.location import db as location_db

    if place_id is not None:
        place = location_db.get_place_by_id(conn, place_id)
        if not place:
            return None, f"No place found with ID {place_id}"
        return place, None
    if name:
        place = location_db.get_place_by_name(conn, name)
        if not place:
            return None, f"No place found with name '{name}'"
        return place, None
    return None, "Specify --name or --id"


def cmd_update(args):
    from istota.location import db as location_db

    conn = _connect_location()
    place, err = _resolve_place(conn, name=args.name, place_id=args.id)
    if err:
        conn.close()
        _fail(err)

    updates: dict = {}
    clear_notes = False
    if args.rename is not None:
        updates["name"] = args.rename
    if args.category is not None:
        updates["category"] = args.category
    if args.radius is not None:
        updates["radius_meters"] = args.radius
    if args.notes is not None:
        n = args.notes.strip()
        if n:
            updates["notes"] = n
        else:
            clear_notes = True
    if args.lat is not None:
        updates["lat"] = args.lat
    if args.lon is not None:
        updates["lon"] = args.lon

    if not updates and not clear_notes:
        conn.close()
        _fail("No changes specified")

    if updates:
        location_db.update_place(conn, place.id, **updates)
    if clear_notes:
        conn.execute("UPDATE places SET notes = NULL WHERE id = ?", (place.id,))

    updated = location_db.get_place_by_id(conn, place.id)

    # Moving or resizing a place leaves its pings on the old footprint
    # until they are reassigned — the web route has always done this and
    # the CLI did not. Opt-in here for the reason the backfill is:
    # it rewrites history.
    geo_changed = any(k in updates for k in ("lat", "lon", "radius_meters"))
    reassigned = None
    if geo_changed and getattr(args, "backfill", False):
        from istota.location.logic import assign_pings_to_place

        reassigned = assign_pings_to_place(
            conn, place.id, updated.lat, updated.lon, updated.radius_meters,
        )

    conn.commit()
    conn.close()

    print(json.dumps({
        "status": "ok",
        "place": {
            "id": updated.id,
            "name": updated.name,
            "lat": updated.lat,
            "lon": updated.lon,
            "radius_meters": updated.radius_meters,
            "category": updated.category,
            "notes": updated.notes,
        },
        "reassigned_pings": reassigned,
    }))


def cmd_delete(args):
    from istota.location import db as location_db

    conn = _connect_location()
    place, err = _resolve_place(conn, name=args.name, place_id=args.id)
    if err:
        conn.close()
        _fail(err)

    place_name = place.name
    location_db.delete_place_by_id(conn, place.id)
    conn.commit()
    conn.close()

    print(json.dumps({"status": "ok", "deleted": place_name}))


_VIRTUAL_LOCATION_PATTERNS = [
    "zoom.us", "zoom", "meet.google", "teams.microsoft",
    "teams", "webex", "skype", "hangouts", "facetime",
    "google meet", "microsoft teams",
]


def _is_virtual_location(location: str) -> bool:
    loc_lower = location.lower()
    return any(p in loc_lower for p in _VIRTUAL_LOCATION_PATTERNS)


def _match_place(location_text: str, places):
    loc_lower = location_text.lower()
    for place in places:
        if place["name"].lower() in loc_lower or loc_lower in place["name"].lower():
            return {
                "name": place["name"],
                "lat": place["lat"],
                "lon": place["lon"],
                "radius_meters": place["radius_meters"],
            }
    return None


def _geocode_location(location_text: str, framework_conn):
    """Resolve location text to lat/lon via cache or Nominatim.

    Cache reads/writes go to framework istota.db (cross-user dedup).
    """
    from istota.db import get_cached_geocode, cache_geocode

    cached = get_cached_geocode(framework_conn, location_text)
    if cached:
        return cached

    try:
        from geopy.geocoders import Nominatim
        geolocator = Nominatim(user_agent="istota")
        result = geolocator.geocode(location_text, timeout=10)
        if result:
            cache_geocode(
                framework_conn, location_text,
                result.latitude, result.longitude,
            )
            framework_conn.commit()
            return (result.latitude, result.longitude)
    except Exception:
        pass

    return None


def cmd_attendance(args):
    """Cross-reference calendar events with GPS pings.

    Triple-DB: per-user location.db for pings/places, framework
    istota.db for the geocode cache, CalDAV for events.
    """
    from istota.geo import haversine
    from istota.skills.calendar import (
        CalendarEvent,
        event_tzinfo,
        get_caldav_client,
        get_events,
        owned_calendars,
        task_user_id,
    )
    from istota.location import db as location_db
    from istota.location.logic import resolve_timezone
    from datetime import timedelta

    conn = _connect_location()
    framework_conn = sqlite3.connect(_get_framework_db_path())
    framework_conn.row_factory = sqlite3.Row

    tz, _ = resolve_timezone(os.environ.get("TZ", "America/Los_Angeles"))

    # The day bounds below are deliberately not `utc_day_bounds`: CalDAV wants
    # aware datetimes and this window starts from a `date`, where that helper
    # returns the UTC strings a ping query binds.
    if args.date:
        target_date = datetime.strptime(args.date, "%Y-%m-%d").date()
    else:
        target_date = datetime.now(tz).date()

    day_start = datetime(target_date.year, target_date.month, target_date.day, tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    caldav_url = os.environ.get("CALDAV_URL", "")
    caldav_user = os.environ.get("CALDAV_USERNAME", "")
    caldav_pass = os.environ.get("CALDAV_PASSWORD", "")

    if not all([caldav_url, caldav_user, caldav_pass]):
        conn.close()
        framework_conn.close()
        _fail("CalDAV credentials not set (CALDAV_URL, CALDAV_USERNAME, CALDAV_PASSWORD)")

    try:
        user_id = task_user_id()
    except ValueError as e:
        conn.close()
        framework_conn.close()
        _fail(str(e))

    # ISSUE-101: close DAVClient so its pooled connections are released.
    # Use try/finally because the function
    # already branches into sys.exit on errors.
    client = get_caldav_client(caldav_url, caldav_user, caldav_pass)
    try:
        try:
            calendars = owned_calendars(client, user_id)
        except Exception as e:
            conn.close()
            framework_conn.close()
            _fail(f"Failed to list calendars: {e}")

        all_events: list[CalendarEvent] = []
        for cal_name, cal_url in calendars:
            try:
                events = get_events(client, cal_url, day_start, day_end)
                all_events.extend(events)
            except Exception:
                continue
    finally:
        client.close()

    filtered = []
    for ev in all_events:
        if ev.all_day:
            continue
        if not ev.location:
            continue
        if _is_virtual_location(ev.location):
            continue
        if args.event:
            query = args.event.lower()
            if query != ev.uid.lower() and query not in ev.summary.lower():
                continue
        filtered.append(ev)

    if not filtered:
        print(json.dumps({"date": str(target_date), "events": []}))
        conn.close()
        framework_conn.close()
        return

    places_rows = conn.execute(
        "SELECT name, lat, lon, radius_meters FROM places"
    ).fetchall()
    places = [dict(r) for r in places_rows]

    default_radius = 200

    results = []
    for ev in filtered:
        event_lat, event_lon, radius = None, None, default_radius
        source = None

        place_match = _match_place(ev.location, places)
        if place_match:
            event_lat = place_match["lat"]
            event_lon = place_match["lon"]
            radius = place_match["radius_meters"]
            source = "place"
        else:
            coords = _geocode_location(ev.location, framework_conn)
            if coords:
                event_lat, event_lon = coords
                source = "geocode"

        entry = {
            "summary": ev.summary,
            "uid": ev.uid,
            "start": ev.start.isoformat(),
            "end": ev.end.isoformat(),
            "location": ev.location,
            "location_resolved": source is not None,
            "resolution_source": source,
        }

        if event_lat is None:
            entry["attended"] = None
            results.append(entry)
            continue

        entry["event_lat"] = round(event_lat, 6)
        entry["event_lon"] = round(event_lon, 6)
        entry["radius_meters"] = radius

        # The stored wall time is in the event's own zone, not the user's
        # (ISSUE-1101); floating means the user's.
        ev_zone = event_tzinfo(ev, tz) or tz
        ev_start = ev.start if ev.start.tzinfo else ev.start.replace(tzinfo=ev_zone)
        ev_end = ev.end if ev.end.tzinfo else ev.end.replace(tzinfo=ev_zone)

        window_start = (ev_start - timedelta(minutes=30)).astimezone(timezone.utc)
        window_end = (ev_end + timedelta(minutes=30)).astimezone(timezone.utc)
        ping_since = window_start.strftime("%Y-%m-%dT%H:%M:%SZ")
        ping_until = window_end.strftime("%Y-%m-%dT%H:%M:%SZ")

        pings = location_db.get_pings(
            conn, since=ping_since, until=ping_until, limit=1000,
        )

        nearby_pings = []
        for ping in pings:
            dist = haversine(event_lat, event_lon, ping.lat, ping.lon)
            if dist <= radius:
                nearby_pings.append(ping)

        if nearby_pings:
            entry["attended"] = True
            entry["first_nearby_ping"] = nearby_pings[-1].timestamp
            entry["last_nearby_ping"] = nearby_pings[0].timestamp
            entry["nearby_ping_count"] = len(nearby_pings)
        else:
            entry["attended"] = None

        results.append(entry)

    print(json.dumps({"date": str(target_date), "events": results}))
    conn.close()
    framework_conn.close()


def cmd_reverse_geocode(args):
    """Reverse-geocode a lat/lon.

    Cache lookup goes to framework istota.db; this subcommand doesn't
    touch the per-user location.db at all.
    """
    from istota.geo import reverse_geocode

    framework_conn = sqlite3.connect(_get_framework_db_path())
    framework_conn.row_factory = sqlite3.Row
    try:
        result = reverse_geocode(args.lat, args.lon, framework_conn)
        print(json.dumps(result, indent=2))
    finally:
        framework_conn.close()


def cmd_day_summary(args):
    """Day summary with reverse-geocoded place names.

    Reads pings from per-user location.db; resolves ``unknown`` stops
    via reverse_geocode against the framework istota.db cache.
    """
    from istota.geo import reverse_geocode
    from istota.location import db as location_db
    from istota.location.logic import location_day_summary

    framework_path = Path(_get_framework_db_path())
    with location_db.with_geocode_conn(framework_path) as framework_conn:
        result = location_day_summary(
            _get_location_db_path(),
            day=args.date or None,
            tz=_tz_name(args),
            geocode=lambda lat, lon: reverse_geocode(lat, lon, framework_conn),
        )
    print(json.dumps(result, indent=2))


def cmd_discover(args):
    """Find clusters of stationary pings not assigned to any place."""
    from istota.location.logic import _location_discover_places

    db_path = _get_location_db_path()
    min_pings = getattr(args, "min_pings", None) or 10
    result = _location_discover_places(db_path, min_pings=min_pings)
    print(json.dumps(result, indent=2))


def cmd_dismiss_cluster(args):
    """Mark a cluster zone as dismissed so it stops surfacing in discover."""
    from istota.location.logic import _location_dismiss_cluster

    db_path = _get_location_db_path()
    radius = getattr(args, "radius", None) or 100
    result = _location_dismiss_cluster(
        db_path,
        {"lat": args.lat, "lon": args.lon, "radius_meters": radius},
    )
    print(json.dumps({"status": "ok", **result}, indent=2))


def cmd_list_dismissed(args):
    """List all dismissed cluster zones."""
    from istota.location.logic import _location_list_dismissed

    db_path = _get_location_db_path()
    result = _location_list_dismissed(db_path)
    print(json.dumps(result, indent=2))


def cmd_restore_dismissed(args):
    """Un-dismiss a cluster zone by id."""
    from istota.location.logic import _location_restore_dismissed

    db_path = _get_location_db_path()
    deleted = _location_restore_dismissed(db_path, args.cluster_id)
    if not deleted:
        _fail("dismissed cluster not found")
    print(json.dumps({"status": "ok", "id": args.cluster_id}, indent=2))


def cmd_place_stats(args):
    """Visit statistics for a place."""
    from istota.location.logic import _location_place_stats
    from istota.location import db as location_db

    db_path = _get_location_db_path()

    place_id = getattr(args, "id", None)
    if place_id is None:
        conn = _connect_location()
        try:
            place = location_db.get_place_by_name(conn, args.name)
        finally:
            conn.close()
        if not place:
            _fail(f"place '{args.name}' not found")
        place_id = place.id

    result = _location_place_stats(db_path, place_id)
    if result is None:
        _fail("place not found")
    print(json.dumps(result, indent=2))


def cmd_import_garmin_tracks(args):
    """Import Garmin watch GPS tracks into location history.

    Two modes, mirroring the health ``garmin-sync`` split:

    * **Direct** — ``ISTOTA_SECRET_KEY`` is in env (operator shell / the
      scheduler daemon). The importer decrypts the Garmin token blob and
      runs inline; the JSON result is printed.
    * **Delegated** — the key isn't present (sandboxed LLM Bash call from
      web chat / Talk). The master key needed to decrypt the Garmin tokens
      is stripped, so the command writes a deferred op
      (``task_<id>_garmin_import.json``) that the scheduler runs post-task in
      the daemon process, where the key lives. The user gets a notification
      with the result. (This branch is now only reachable from a genuinely
      unsandboxed caller that lacks the key: a sandboxed task's
      ``istota-skill`` call runs host-side through the proxy, and location.db
      is not in the sandbox at all.)
    """
    from istota.credentials import store as secrets_store

    user_id = os.environ.get("ISTOTA_USER_ID", "")
    if not user_id:
        _fail("ISTOTA_USER_ID not set")
    days_back = args.days_back

    if secrets_store.secret_key_available():
        from istota.health import garmin as gm
        from istota.location.garmin_import import ImportOptions, import_tracks
        fw = os.environ.get("ISTOTA_DB_PATH", "")
        if not fw:
            _fail("ISTOTA_DB_PATH not set")
        try:
            result = import_tracks(
                user_id, framework_db_path=Path(fw),
                options=ImportOptions(days_back=days_back, dry_run=args.dry_run),
            )
        except gm.GarminAuthError as e:
            _fail(
                f"Garmin not connected ({e}). Connect it in "
                "Settings → Connections."
            )
        except gm.GarminRateLimited:
            _fail("Garmin rate-limited — try again later.")
        except gm.GarminUnavailable:
            _fail("Garmin could not be reached — try again later.")
        print(json.dumps({"status": "ok", **result.to_dict()}))
        return

    # Delegated path.
    if args.dry_run:
        _fail(
            "--dry-run is only available in direct mode (an operator "
            "shell). From chat, run the real import or use the web UI."
        )
    deferred = os.environ.get("ISTOTA_DEFERRED_DIR", "")
    task_id = os.environ.get("ISTOTA_TASK_ID", "")
    if not deferred or not task_id:
        _fail(
            "Garmin track import needs ISTOTA_SECRET_KEY (direct) or a "
            "task context to delegate. Use the web UI 'Import GPS "
            "tracks' button under Settings → Connections."
        )
    path = Path(deferred) / f"task_{task_id}_garmin_import.json"
    from istota.sandbox import deferred as deferred_files
    deferred_files.write_json(path, {"days_back": days_back})
    print(json.dumps({
        "status": "ok",
        "queued": True,
        "message": f"Garmin track import queued (last {days_back} days). It runs "
                   "right after this task; new watch-recorded tracks will appear "
                   "in your location history. A scheduled import notifies only "
                   "if it fails; otherwise you'll get a notification with the "
                   "result.",
    }))



def _share_duration(value):
    try:
        seconds = int(parse_duration(value, "smh").total_seconds())
    except ValueError:
        seconds = None
    if seconds is not None and 300 <= seconds <= 86400:
        return seconds
    raise argparse.ArgumentTypeError("Use a duration from 5m to 24h, with s, m or h units")


def build_parser():
    parser = argparse.ArgumentParser(description="Location tracking CLI")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("current", aliases=["last"], help="Current location and visit")

    sub.add_parser("sharing", help="List your location sharing")
    unshare = sub.add_parser("unshare", help="Stop sharing your location")
    scope = unshare.add_mutually_exclusive_group()
    scope.add_argument("--room", default=None)
    scope.add_argument("--all", action="store_true")

    share = sub.add_parser("share", help="Share an observation or request timed room access")
    share.add_argument("--request-key", required=True)
    share.add_argument("--room", default=None)
    share.add_argument("--precision", choices=["exact", "area"], default="exact")
    share.add_argument("--map", choices=["auto", "off"], default="auto",
                       help="Show a map with a one-time share (default auto)")
    mode = share.add_mutually_exclusive_group()
    mode.add_argument("--last-known", action="store_true")
    mode.add_argument("--for", dest="duration_seconds", type=_share_duration,
                      help="Request timed sharing, for example 30m or 1h")

    hist = sub.add_parser("history", help="Recent location pings")
    hist.add_argument("--limit", type=int, default=0)
    hist.add_argument("--date", help="Filter by date (YYYY-MM-DD)")
    hist.add_argument("--tz", help="Timezone (default: TZ env var or America/Los_Angeles)")
    hist.add_argument("--source", choices=["overland", "garmin"],
                      help="Only pings from this source (phone or imported watch track)")

    places = sub.add_parser("places", help="List known places")
    anchor = places.add_mutually_exclusive_group()
    anchor.add_argument("--near", action="store_true",
                        help="Measure distances from the newest tracker fix")
    anchor.add_argument("--at", metavar="LAT,LON",
                        help="Measure distances from this point")
    places.add_argument("--within-km", dest="within_km", type=float, metavar="KM",
                        help="Only places within KM of the anchor (needs --near or --at)")
    places.add_argument("--search", metavar="TEXT",
                        help="Only places whose name, category or notes match "
                             "every term, ignoring case and diacritics")

    learn = sub.add_parser("learn", help="Save a named place, here or at given coordinates")
    learn.add_argument("name", help="Place name")
    learn.add_argument("--lat", type=float,
                       help="Latitude to save (with --lon; default: newest ping)")
    learn.add_argument("--lon", type=float,
                       help="Longitude to save (with --lat; default: newest ping)")
    learn.add_argument("--from-cluster", dest="from_cluster", action="store_true",
                       help="Snap --lat/--lon to the nearest discovered cluster "
                            "and adopt its fitted radius")
    learn.add_argument("--backfill", action="store_true",
                       help="Assign existing pings inside the new geofence to "
                            "this place (rewrites history)")
    learn.add_argument("--category", default="other", help="Place category")
    # No argparse default: the code cannot otherwise tell "the caller asked
    # for 100" from "the caller said nothing", which --from-cluster needs
    # in order to report that it overrode an explicit radius.
    learn.add_argument("--radius", type=int,
                       help="Geofence radius in meters (default 100; ignored "
                            "with --from-cluster, which fits its own)")
    learn.add_argument("--notes", help="Optional free-text notes")

    update = sub.add_parser("update", help="Update an existing place")
    update_target = update.add_mutually_exclusive_group(required=True)
    update_target.add_argument("--name", help="Place name to update")
    update_target.add_argument("--id", type=int, help="Place ID to update")
    update.add_argument("--rename", help="New name")
    update.add_argument("--category", help="New category")
    update.add_argument("--radius", type=int, help="New radius in meters")
    update.add_argument("--notes", help="New notes")
    update.add_argument("--lat", type=float, help="New latitude")
    update.add_argument("--lon", type=float, help="New longitude")
    update.add_argument("--backfill", action="store_true",
                        help="Reassign pings to match the new geofence when "
                             "lat/lon/radius changed (rewrites history)")

    delete = sub.add_parser("delete", help="Delete a place")
    delete_target = delete.add_mutually_exclusive_group(required=True)
    delete_target.add_argument("--name", help="Place name to delete")
    delete_target.add_argument("--id", type=int, help="Place ID to delete")

    attend = sub.add_parser("attendance", help="Check calendar attendance via GPS")
    attend.add_argument("--date", help="Date to check (YYYY-MM-DD, default: today)")
    attend.add_argument("--event", help="Filter by event UID or title substring")

    rgeo = sub.add_parser("reverse-geocode", help="Reverse geocode a lat/lon pair")
    rgeo.add_argument("--lat", type=float, required=True)
    rgeo.add_argument("--lon", type=float, required=True)

    dsum = sub.add_parser("day-summary", help="Day summary with reverse-geocoded locations")
    dsum.add_argument("--date", help="Date (YYYY-MM-DD, default: today)")
    dsum.add_argument("--tz", help="Timezone (default: TZ env var or America/Los_Angeles)")

    disc = sub.add_parser("discover", help="Find unknown clusters of stationary pings")
    disc.add_argument("--min-pings", dest="min_pings", type=int, default=10,
                      help="Minimum pings for a cluster to surface (default 10)")

    dismiss = sub.add_parser("dismiss-cluster", help="Dismiss a cluster zone so it stops appearing in discover")
    dismiss.add_argument("--lat", type=float, required=True)
    dismiss.add_argument("--lon", type=float, required=True)
    dismiss.add_argument("--radius", type=int, default=100, help="Dismissal radius in meters (default 100)")

    sub.add_parser("list-dismissed", help="List dismissed cluster zones")

    restore = sub.add_parser("restore-dismissed", help="Un-dismiss a cluster zone by id")
    restore.add_argument("cluster_id", type=int, help="Dismissed cluster id")

    pstats = sub.add_parser("place-stats", help="Visit statistics for a place")
    pstats_target = pstats.add_mutually_exclusive_group(required=True)
    pstats_target.add_argument("--name", help="Place name")
    pstats_target.add_argument("--id", type=int, help="Place ID")

    gimport = sub.add_parser(
        "import-garmin-tracks",
        help="Import Garmin watch GPS tracks into location history "
             "(fills gaps where the phone tracker has no data)",
    )
    gimport.add_argument("--days-back", type=int, default=30,
                         help="How many days back to import (default 30)")
    gimport.add_argument("--dry-run", action="store_true",
                         help="Report what would import without writing "
                              "(direct/operator mode only)")

    return parser


def main():
    parser = build_parser()
    args = parse_and_resolve(parser)

    commands = {
        "share": cmd_share,
        "sharing": cmd_sharing,
        "unshare": cmd_unshare,
        "current": cmd_current,
        "last": cmd_current,  # alias — natural name an LLM reaches for
        "history": cmd_history,
        "places": cmd_places,
        "learn": cmd_learn,
        "update": cmd_update,
        "delete": cmd_delete,
        "attendance": cmd_attendance,
        "reverse-geocode": cmd_reverse_geocode,
        "day-summary": cmd_day_summary,
        "discover": cmd_discover,
        "dismiss-cluster": cmd_dismiss_cluster,
        "list-dismissed": cmd_list_dismissed,
        "restore-dismissed": cmd_restore_dismissed,
        "place-stats": cmd_place_stats,
        "import-garmin-tracks": cmd_import_garmin_tracks,
    }

    if args.command not in commands:
        parser.print_help()
        sys.exit(1)

    # Every handler prints its own envelope and returns nothing, so the
    # epilogue prints nothing extra; what it adds is the facade's rule that a
    # raised exception comes back as one JSON line and exit 1.
    run_skill_cli(commands, args, handlers_print=True)
