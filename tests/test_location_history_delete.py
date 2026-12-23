"""Deleting stored location history from Location settings (#1399, point 3).

Everything goes through the real routes, with the receiver, the reconciler, the
day summary and the Garmin import run afterwards, since each of them could put
back what the delete took: the reconciler and the day summary bridge a silence
at one place, and the importer fetches the last week again every night.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from istota.location import db as location_db
from tests.test_web_app import _make_config, _needs_web_deps, _patch_app

pytestmark = _needs_web_deps

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - covered by _needs_web_deps
    pass

URL = "/istota/api/location/history"
ORIGIN = {"origin": "https://example.com"}
HOME = (10.0, 20.0)
AWAY = (11.0, 21.0)


@pytest.fixture
def config(tmp_path, monkeypatch):
    from istota.config import LocationReceiverConfig, UserConfig

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
    cfg = _make_config(
        tmp_path,
        users={
            "alice": UserConfig(display_name="Alice", timezone="Europe/Warsaw"),
            "bob": UserConfig(
                display_name="Bob", timezone="UTC", disabled_modules=["location"],
            ),
        },
    )
    cfg.location = LocationReceiverConfig(enabled=True)
    return cfg


@pytest.fixture
async def client(config):
    transport = ASGITransport(app=_patch_app(config))
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


async def _login(client, user_id="alice"):
    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
    return (await client.get("/istota/callback", follow_redirects=False)).cookies


async def _preview(client, cookies, body):
    return await client.post(URL + "/preview", cookies=cookies, headers=ORIGIN, json=body)


async def _delete(client, cookies, body):
    """Preview, then delete with what the preview answered, as the page does."""
    shown = await _preview(client, cookies, body)
    assert shown.status_code == 200, shown.text
    resp = await client.post(
        URL + "/delete", cookies=cookies, headers=ORIGIN,
        json={**body, "as_of": shown.json()["as_of"], "timezone": shown.json()["timezone"]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def _path(config, user="alice"):
    path = config.module_db_path(user, "location")
    location_db.init_db(path)
    return path


def _iso(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ping(conn, when, where=HOME, place=None, visit=None, **kw):
    ts = when if isinstance(when, str) else _iso(when)
    return location_db.insert_ping(
        conn, ts, *where, accuracy=5.0, place_id=place, visit_id=visit, **kw,
    )


def _timestamps(path):
    with location_db.connect(path) as conn:
        return [r[0] for r in conn.execute("SELECT timestamp FROM location_pings ORDER BY id")]


def _visits(path):
    with location_db.connect(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM visits ORDER BY entered_at")]


def _count(path, table):
    with location_db.connect(path) as conn:
        return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def _home(conn):
    return location_db.add_place(conn, "Library", *HOME, radius_meters=100)


# --- who may ---------------------------------------------------------------


@pytest.mark.parametrize("method,path", [
    ("get", URL), ("post", URL + "/preview"), ("post", URL + "/delete"),
])
async def test_routes_require_a_session(client, method, path):
    assert (await getattr(client, method)(path, headers=ORIGIN)).status_code == 401


@pytest.mark.parametrize("origin", [None, "https://evil.example.com"])
async def test_a_delete_needs_the_origin(client, config, origin):
    path = _path(config)
    with location_db.connect(path) as conn:
        _ping(conn, _now())
        conn.commit()
    cookies = await _login(client)
    headers = {"origin": origin} if origin else {}
    resp = await client.post(
        URL + "/delete", cookies=cookies, headers=headers, json={"range": "all"},
    )
    assert resp.status_code == 403
    assert len(_timestamps(path)) == 1


async def test_only_the_signed_in_users_points_go_and_the_module_may_be_off(client, config):
    for user in ("alice", "bob"):
        with location_db.connect(_path(config, user)) as conn:
            _ping(conn, _now() - timedelta(days=3))
            conn.commit()
    cookies = await _login(client, "bob")

    summary = (await client.get(URL, cookies=cookies)).json()
    assert summary["points"] == 1

    assert (await _delete(client, cookies, {"range": "all"}))["points"] == 1
    assert _timestamps(_path(config, "bob")) == []
    assert len(_timestamps(_path(config, "alice"))) == 1


async def test_nothing_stored_is_an_answer_and_creates_no_file(client, config):
    cookies = await _login(client)
    assert (await client.get(URL, cookies=cookies)).json() == {
        "points": 0, "first": None, "last": None, "visits": 0, "timezone": "Europe/Warsaw",
    }
    assert (await _delete(client, cookies, {"range": "all"}))["points"] == 0
    assert not config.module_db_path("alice", "location").exists()


# --- bounds ----------------------------------------------------------------


async def test_the_summary_compares_instants(client, config):
    path = _path(config)
    with location_db.connect(path) as conn:
        _ping(conn, "2025-05-01T12:00:00Z")
        _ping(conn, "2025-05-01T13:00:00+05:00")  # 08:00Z
        _ping(conn, "2025-05-01T09:00:00-05:00")  # 14:00Z
        conn.commit()
    summary = (await client.get(URL, cookies=await _login(client))).json()
    assert summary["points"] == 3
    assert summary["first"] == "2025-05-01T08:00:00Z"
    assert summary["last"] == "2025-05-01T14:00:00Z"


@pytest.mark.parametrize("name,span", [
    ("hour", timedelta(hours=1)), ("day", timedelta(hours=24)), ("week", timedelta(days=7)),
])
async def test_a_preset_goes_by_when_a_point_was_recorded(client, config, name, span):
    path = _path(config)
    zone = timezone(timedelta(hours=-9))
    inside = (_now() - span + timedelta(minutes=2)).astimezone(zone).isoformat(timespec="seconds")
    outside = (
        (_now() - span - timedelta(minutes=2)).astimezone(timezone(timedelta(hours=9)))
        .isoformat(timespec="seconds")
    )
    ahead = (_now() + timedelta(minutes=5)).isoformat(timespec="seconds")
    with location_db.connect(path) as conn:
        _ping(conn, inside, received_at="2020-01-01 00:00:00")
        _ping(conn, outside, received_at=_iso(_now()))
        # A fast phone clock: left behind, it would be the current position.
        _ping(conn, ahead)
        conn.commit()

    result = await _delete(client, await _login(client), {"range": name})

    assert result["points"] == 2
    assert _timestamps(path) == [outside]


@pytest.mark.parametrize("day,first,last", [
    ("2025-03-30", "2025-03-29T23:00:00Z", "2025-03-30T21:59:59Z"),  # 23 hours
    ("2025-10-26", "2025-10-25T22:00:00Z", "2025-10-26T22:59:59Z"),  # 25 hours
])
async def test_custom_days_are_whole_local_days_with_both_ends(client, config, day, first, last):
    path = _path(config)

    def shifted(ts, seconds):
        return _iso(datetime.fromisoformat(ts) + timedelta(seconds=seconds))

    with location_db.connect(path) as conn:
        for ts in (shifted(first, -1), first, last, shifted(last, 1)):
            _ping(conn, ts)
        conn.commit()

    result = await _delete(
        client, await _login(client), {"range": "days", "from": day, "to": day},
    )

    assert result["points"] == 2
    assert _timestamps(path) == [shifted(first, -1), shifted(last, 1)]


async def test_a_point_whose_time_cannot_be_read_goes_by_its_arrival(client, config):
    path = _path(config)
    with location_db.connect(path) as conn:
        _ping(conn, "nonsense", received_at=(_now() - timedelta(minutes=5)).strftime(
            "%Y-%m-%d %H:%M:%S"))
        _ping(conn, "nonsense", received_at="2020-01-01 00:00:00")
        conn.commit()
    assert (await _delete(client, await _login(client), {"range": "hour"}))["points"] == 1


@pytest.mark.parametrize("body", [
    {}, {"range": "year"}, {"range": ["all"]}, {"range": "all", "user": "bob"},
    {"range": "days"}, {"range": "days", "from": "2025-01-02", "to": "2025-01-01"},
    {"range": "days", "from": "2025-01-01", "to": "2999-01-01"},
    {"range": "days", "from": "0001-01-01", "to": "2025-01-01"},
    {"range": "days", "from": "2025-02-30", "to": "2025-03-01"},
    {"range": "days", "from": "20250101", "to": "20250102"},
    {"range": "hour", "from": "2025-01-01"},
    {"range": "hour", "as_of": "2025-01-01T00:00:00+00:00"},
    {"range": "hour", "as_of": "2999-01-01T00:00:00+00:00"},
    {"range": "hour", "as_of": "2025-01-01T00:00:00"},
    {"range": "hour", "as_of": 5},
])
async def test_a_range_the_server_cannot_vouch_for_deletes_nothing(client, config, body):
    path = _path(config)
    with location_db.connect(path) as conn:
        _ping(conn, _now())
        _ping(conn, "2025-01-01T12:00:00Z")
        conn.commit()
    resp = await client.post(
        URL + "/delete", cookies=await _login(client), headers=ORIGIN, json=body,
    )
    assert resp.status_code == 400
    assert len(_timestamps(path)) == 2


async def test_a_time_zone_changed_since_the_dialog_is_refused(client, config):
    path = _path(config)
    with location_db.connect(path) as conn:
        _ping(conn, "2025-01-01T12:00:00Z")
        conn.commit()
    resp = await client.post(
        URL + "/delete", cookies=await _login(client), headers=ORIGIN,
        json={"range": "days", "from": "2025-01-01", "to": "2025-01-01", "timezone": "Asia/Tokyo"},
    )
    assert resp.status_code == 409
    assert len(_timestamps(path)) == 1


# --- what is derived -------------------------------------------------------


def _long_stay(path, hours=range(6, 19), day="2025-06-10"):
    """One visit at the library, a point every four minutes, UTC."""
    with location_db.connect(path) as conn:
        place = _home(conn)
        first, last = f"{day}T{hours[0]:02}:00:00Z", f"{day}T{hours[-1]:02}:56:00Z"
        visit = location_db.open_visit(conn, place, "Library", first)
        pings = 0
        for hour in hours:
            for minute in range(0, 60, 4):
                _ping(conn, f"{day}T{hour:02}:{minute:02}:00Z", place=place, visit=visit)
                pings += 1
        location_db.close_visit(conn, visit, last, ping_count=pings)
        conn.commit()
    return place


async def test_a_visit_across_the_range_keeps_only_what_is_outside_it(client, config):
    """The 11th in Warsaw starts at 22:00Z on the 10th."""
    path = _path(config)
    with location_db.connect(path) as conn:
        place = _home(conn)
        visit = location_db.open_visit(conn, place, "Library", "2025-06-10T20:00:00Z")
        ids = {}
        for ts in ("2025-06-10T20:00:00Z", "2025-06-10T21:00:00Z", "2025-06-10T21:45:00Z",
                   "2025-06-11T08:00:00Z", "2025-06-11T22:15:00Z", "2025-06-11T23:00:00Z",
                   "2025-06-12T00:00:00Z"):
            ids[ts] = _ping(conn, ts, place=place, visit=visit)
        location_db.close_visit(conn, visit, "2025-06-12T00:00:00Z", ping_count=7)
        inside = location_db.open_visit(conn, place, "Library", "2025-06-11T03:00:00Z")
        location_db.close_visit(conn, inside, "2025-06-11T04:00:00Z")
        conn.commit()

    await _delete(
        client, await _login(client), {"range": "days", "from": "2025-06-11", "to": "2025-06-11"},
    )

    expected = [
        ("2025-06-10T20:00:00Z", "2025-06-10T21:45:00Z", 105, 3),
        ("2025-06-11T22:15:00Z", "2025-06-12T00:00:00Z", 105, 3),
    ]

    def seen():
        return [
            (v["entered_at"], v["exited_at"], round(v["duration_sec"] / 60), v["ping_count"])
            for v in _visits(path)
        ]

    assert seen() == expected
    with location_db.connect(path) as conn:
        linked = {r["id"]: r["visit_id"] for r in conn.execute(
            "SELECT id, visit_id FROM location_pings")}
        after = _visits(path)[1]["id"]
        assert linked[ids["2025-06-10T21:00:00Z"]] == visit
        assert linked[ids["2025-06-12T00:00:00Z"]] == after
        # The reconciler reads the points on both sides and would bridge them.
        location_db.reconcile_visits(conn, "2025-06-10T00:00:00Z", "2025-06-13T00:00:00Z")
        conn.commit()
    assert seen() == expected


async def test_a_visit_whose_points_are_gone_by_retention_is_cut_at_the_range(client, config):
    path = _path(config)
    with location_db.connect(path) as conn:
        place = _home(conn)
        visit = location_db.open_visit(conn, place, "Library", "2025-06-10T18:00:00Z")
        location_db.close_visit(conn, visit, "2025-06-12T06:00:00Z")
        conn.commit()
    await _delete(
        client, await _login(client), {"range": "days", "from": "2025-06-11", "to": "2025-06-11"},
    )
    assert [(v["entered_at"], v["exited_at"]) for v in _visits(path)] == [
        ("2025-06-10T18:00:00Z", "2025-06-10T22:00:00Z"),
        ("2025-06-11T22:00:00Z", "2025-06-12T06:00:00Z"),
    ]


async def test_the_day_and_the_place_statistics_do_not_bridge_what_was_deleted(client, config):
    from istota.location import history
    from istota.location.logic import _location_place_stats, location_day_summary

    path = _path(config)
    place = _long_stay(path)
    assert len(location_day_summary(path, day="2025-06-10", tz="UTC")["stops"]) == 1

    since, until = (datetime(2025, 6, 10, h, tzinfo=timezone.utc) for h in (10, 14))
    history.delete_history(path, history.HistoryRange(since, until), now=_now())

    # Two stops at one place are otherwise merged into one across the gap.
    stops = location_day_summary(path, day="2025-06-10", tz="UTC")["stops"]
    assert [(s["arrived"], s["departed"]) for s in stops] == [("06:00", "09:56"), ("14:00", "18:56")]
    stats = _location_place_stats(path, place)
    assert stats["total_visits"] == 2
    assert stats["total_duration_min"] == 236 + 296


async def test_a_stop_is_not_stretched_into_the_deleted_time(config):
    from istota.location import history
    from istota.location.logic import location_day_summary

    path = _path(config)
    with location_db.connect(path) as conn:
        place = _home(conn)
        for minute in range(0, 30, 4):
            _ping(conn, f"2025-06-10T08:{minute:02}:00Z", place=place)
        _ping(conn, "2025-06-10T09:00:00Z", place=place)
        _ping(conn, "2025-06-10T13:00:00Z", where=AWAY)
        conn.commit()
    since, until = (datetime(2025, 6, 10, h, tzinfo=timezone.utc) for h in (9, 12))
    history.delete_history(path, history.HistoryRange(since, until), now=_now())
    [stop] = location_day_summary(path, day="2025-06-10", tz="UTC")["stops"]
    assert stop["departed"] == "08:28"


async def test_a_dismissed_area_goes_with_the_last_points_in_it(client, config):
    path = _path(config)
    old = _now() - timedelta(days=30)
    with location_db.connect(path) as conn:
        _ping(conn, _now() - timedelta(minutes=10), where=HOME)
        _ping(conn, _now() - timedelta(minutes=5), where=AWAY)
        _ping(conn, old, where=AWAY)
        for lat, lon in (HOME, AWAY, (50.0, 50.0)):
            location_db.dismiss_cluster(conn, lat, lon, 100)
        conn.commit()
    cookies = await _login(client)
    await _delete(client, cookies, {"range": "hour"})
    with location_db.connect(path) as conn:
        assert {(c.lat, c.lon) for c in location_db.list_dismissed_clusters(conn)} == {
            AWAY, (50.0, 50.0),
        }
    await _delete(client, cookies, {"range": "all"})
    assert _count(path, "dismissed_clusters") == 0


async def test_all_leaves_the_places_and_nothing_else(client, config):
    from istota.maintenance.db_relocate import _data_row_count

    path = _path(config)
    _long_stay(path)
    with location_db.connect(path) as conn:
        _ping(conn, "nonsense", wifi="MARKERNETWORK")
        conn.execute("DELETE FROM places WHERE 0")
        location_db.open_visit(conn, 1, "Library", _iso(_now()))
        location_db.set_location_state(
            conn, current_place_id=1, current_visit_id=2, consecutive_count=1,
            last_ping_place_id=1,
        )
        conn.commit()
    await _delete(client, await _login(client), {"range": "all"})
    assert {t: _count(path, t) for t in (
        "location_pings", "visits", "location_state", "dismissed_clusters", "places",
    )} == {"location_pings": 0, "visits": 0, "location_state": 0, "dismissed_clusters": 0,
           "places": 1}
    # Freed pages travel with a backup, which copies the file and not the rows.
    for file in path.parent.glob("location.db*"):
        assert b"MARKERNETWORK" not in file.read_bytes()
    # An empty database is quarantined by the backup, which then keeps the
    # last full copy for good.
    with location_db.connect(path) as conn:
        conn.execute("DELETE FROM places")
        conn.commit()
    assert _data_row_count(path) > 0


# --- what comes afterwards -------------------------------------------------


@pytest.fixture
def receiver(config, monkeypatch):
    from fastapi.testclient import TestClient

    from istota.location.ingest_tokens import hash_token
    from istota.location.models import LocationContext
    from istota.webui import webhook_receiver as wr

    path = _path(config)
    monkeypatch.setattr(wr, "_config", None)
    monkeypatch.setattr(wr, "_token_map", {hash_token("tok"): ("alice", None)})
    monkeypatch.setattr(wr, "_user_contexts", {
        "alice": LocationContext(user_id="alice", workspace=path.parent, db_path=path),
    })
    monkeypatch.setattr(wr, "_places_cache", {})
    monkeypatch.setattr(wr, "_maybe_reload_for_signal", lambda: None)
    http = TestClient(wr.app)

    def send(*points):
        """Each point is (when, where) or (when, where, client_id)."""
        resp = http.post("/webhooks/location?token=tok", json={"locations": [
            {"type": "Feature",
             "geometry": {"type": "Point", "coordinates": [where[1], where[0]]},
             "properties": {"timestamp": when if isinstance(when, str) else _iso(when),
                            "horizontal_accuracy": 5,
                            **({"client_id": cid[0]} if cid else {})}}
            for when, where, *cid in points
        ]})
        assert resp.status_code == 200

    return send


async def test_the_newest_points_gone_leave_no_current_place(client, config, receiver):
    from istota.location.logic import location_current, location_snapshot

    path = _path(config)
    with location_db.connect(path) as conn:
        _home(conn)
        conn.commit()
    now = _now()
    before = [now - timedelta(minutes=m) for m in (100, 90, 80)]
    recent = [now - timedelta(minutes=m) for m in (50, 20, 1)]
    receiver(*((t, HOME, f"p{i}") for i, t in enumerate([*before, *recent])))
    assert location_current(path)["current_visit"]["ping_count"] == 6

    cookies = await _login(client)
    assert (await _delete(client, cookies, {"range": "hour"}))["points"] == 3

    current = (await client.get("/istota/api/location/current", cookies=cookies)).json()
    assert current["current_visit"] is None
    assert current["last_ping"]["timestamp"] == _iso(before[-1])
    assert [(v["entered_at"], v["exited_at"], v["ping_count"]) for v in _visits(path)] == [
        (_iso(before[0]), _iso(before[-1]), 3),
    ]
    assert "error" in location_snapshot(
        path, now=_now(), precision="exact", accuracy_threshold_m=100)

    # The phone sends the last batch again: its ids went with the rows.
    receiver(*((t, HOME, f"p{i + 3}") for i, t in enumerate(recent)))
    assert _timestamps(path) == [_iso(t) for t in before]
    assert _count(path, "location_state") == 0

    # And tracking goes on from there.
    later = _now() + timedelta(minutes=2)
    receiver((later, HOME), (later + timedelta(minutes=1), HOME))
    visits = _visits(path)
    assert len(visits) == 2
    assert visits[1]["entered_at"] == _iso(later)
    assert visits[1]["exited_at"] is None
    assert visits[1]["ping_count"] == 2


async def test_an_open_visit_keeps_running_past_an_earlier_day(client, config, receiver):
    path = _path(config)
    now = _now()
    with location_db.connect(path) as conn:
        place = _home(conn)
        conn.execute("UPDATE places SET created_at = '2020-01-01'")
        conn.commit()
    start = now - timedelta(days=6)
    points = [start + timedelta(hours=12 * i) for i in range(12)]
    receiver(*((t, HOME) for t in points))
    from zoneinfo import ZoneInfo

    day = (now - timedelta(days=3)).astimezone(ZoneInfo("Europe/Warsaw")).date()
    midnight = datetime(day.year, day.month, day.day, tzinfo=ZoneInfo("Europe/Warsaw"))
    end = midnight + timedelta(days=1)

    await _delete(
        client, await _login(client), {"range": "days", "from": str(day), "to": str(day)},
    )

    left, right = _visits(path)
    assert left["exited_at"] == _iso([p for p in points if p < midnight][-1])
    assert right["entered_at"] == _iso([p for p in points if p >= end][0])
    assert right["exited_at"] is None
    with location_db.connect(path) as conn:
        state = location_db.get_location_state(conn)
    assert (state.current_place_id, state.current_visit_id) == (place, right["id"])
    receiver((now, HOME))
    assert _visits(path)[1]["ping_count"] == right["ping_count"] + 1


async def test_points_held_on_the_phone_make_no_visit_across_the_deleted_time(
    client, config, receiver,
):
    from istota.location.logic import location_current

    path = _path(config)
    with location_db.connect(path) as conn:
        _home(conn)
        conn.commit()
    now = _now()
    await _delete(client, await _login(client), {"range": "hour"})
    early = [now - timedelta(minutes=m) for m in (90, 75)]
    later = [_now() + timedelta(minutes=m) for m in (2, 3)]
    receiver(*((t, HOME) for t in (
        *early, now - timedelta(minutes=40), now - timedelta(minutes=20), *later)))
    # The two from before are stored and left to the reconciler.
    assert _timestamps(path) == [_iso(t) for t in (*early, *later)]
    expected = [(_iso(later[0]), None, 2)]

    def seen():
        return [(v["entered_at"], v["exited_at"], v["ping_count"]) for v in _visits(path)]

    assert seen() == expected
    # One more from before, sent last, moves nothing.
    receiver((now - timedelta(minutes=80), HOME))
    assert seen() == expected
    assert location_current(path)["current_visit"]["ping_count"] == 2


def _late(now, minutes=80):
    """A point from before the deleted hour, whose stored text sorts after
    every live one."""
    return (now - timedelta(minutes=minutes)).astimezone(
        timezone(timedelta(hours=9))).isoformat(timespec="seconds")


@pytest.mark.parametrize("older", [(), (100, 90)])
async def test_a_late_point_opens_no_visit_through_the_deleted_time(
    client, config, receiver, older,
):
    """#1426: the delete left no state, and the late point started one."""
    from istota.location.logic import location_current

    path = _path(config)
    with location_db.connect(path) as conn:
        _home(conn)
        conn.commit()
    now = _now()
    receiver(*((now - timedelta(minutes=m), HOME) for m in (*older, 50, 30, 10)))
    await _delete(client, await _login(client), {"range": "hour"})
    before = _visits(path)
    assert len(before) == (1 if older else 0)

    receiver((_late(now), HOME))

    assert _late(now) in _timestamps(path)
    assert location_current(path)["current_visit"] is None
    assert _visits(path) == before

    live = [_now() + timedelta(minutes=m) for m in (2, 3)]
    receiver(*((t, HOME) for t in live))
    assert [(v["entered_at"], v["exited_at"], v["ping_count"]) for v in _visits(path)] == [
        *((v["entered_at"], v["exited_at"], v["ping_count"]) for v in before),
        (_iso(live[0]), None, 2),
    ]


@pytest.mark.parametrize("older", [(), (100, 90)])
async def test_a_late_point_does_not_split_the_running_visit(client, config, receiver, older):
    """#1426: the next live point was taken to follow the late one."""
    path = _path(config)
    with location_db.connect(path) as conn:
        _home(conn)
        conn.commit()
    now = _now()
    receiver(*((now - timedelta(minutes=m), HOME) for m in (*older, 50, 30, 10)))
    await _delete(client, await _login(client), {"range": "hour"})
    before = len(_visits(path))
    live = [_now() + timedelta(minutes=m) for m in (2, 3, 4)]
    receiver(*((t, HOME) for t in live[:2]))
    receiver((_late(now), HOME))
    receiver((live[2], HOME))

    [running] = _visits(path)[before:]
    assert (running["entered_at"], running["exited_at"], running["ping_count"]) == (
        _iso(live[0]), None, 3)


async def test_late_points_get_their_visit_from_the_reconciler(client, config, receiver):
    path = _path(config)
    with location_db.connect(path) as conn:
        _home(conn)
        conn.commit()
    now = _now()
    await _delete(client, await _login(client), {"range": "hour"})
    late = [now - timedelta(minutes=m) for m in (90, 80, 70)]
    live = [_now() + timedelta(minutes=m) for m in (2, 3)]
    receiver(*((t, HOME) for t in (*live, *late)))
    with location_db.connect(path) as conn:
        location_db.reconcile_visits(
            conn, _iso(now - timedelta(days=1)), _iso(now + timedelta(days=1)))
        conn.commit()
    assert [(v["entered_at"], v["exited_at"], v["ping_count"]) for v in _visits(path)] == [
        (_iso(late[0]), _iso(late[-1]), 3), (_iso(live[0]), None, 2),
    ]


@pytest.mark.parametrize("phone_elsewhere", [False, True])
async def test_an_open_visit_known_after_the_day_only_from_an_import_is_closed(
    client, config, receiver, phone_elsewhere,
):
    """A place drawn around an imported track takes its points. The tracker
    never saw them, so it would leave the visit open for good, or end it
    before it began."""
    path = _path(config)
    with location_db.connect(path) as conn:
        place = _home(conn)
        visit = location_db.open_visit(conn, place, "Library", "2025-06-10T20:00:00Z")
        for ts in ("2025-06-10T20:00:00Z", "2025-06-11T08:00:00Z"):
            _ping(conn, ts, place=place, visit=visit)
        for ts in ("2025-06-12T09:00:00Z", "2025-06-12T09:10:00Z"):
            _ping(conn, ts, place=place, source="garmin")
        if phone_elsewhere:
            _ping(conn, "2025-06-12T08:00:00Z", where=AWAY)
        location_db.set_location_state(
            conn, current_place_id=place, current_visit_id=visit, consecutive_count=0,
            last_ping_place_id=place,
            exit_started_at="2025-06-12T08:00:00Z" if phone_elsewhere else None,
        )
        conn.commit()
    await _delete(
        client, await _login(client), {"range": "days", "from": "2025-06-11", "to": "2025-06-11"},
    )
    now = _now()
    receiver((now, AWAY), (now, HOME), (now + timedelta(minutes=1), HOME))
    assert [(v["entered_at"], v["exited_at"]) for v in _visits(path)] == [
        ("2025-06-10T20:00:00Z", "2025-06-10T20:00:00Z"),
        ("2025-06-12T09:00:00Z", "2025-06-12T09:10:00Z"),
        (_iso(now + timedelta(minutes=1)), None),
    ]


async def test_a_replayed_point_from_a_fast_clock_stays_deleted(client, config, receiver):
    path = _path(config)
    batch = [(_now() + timedelta(minutes=m), HOME) for m in (-5, 5)]
    receiver(*batch)
    assert (await _delete(client, await _login(client), {"range": "hour"}))["points"] == 2
    receiver(*batch)
    assert _timestamps(path) == []


async def test_a_visit_known_only_from_deleted_points_keeps_no_part_after_them(client, config):
    """The tracker was quiet overnight, and a point elsewhere ended the visit."""
    path = _path(config)
    with location_db.connect(path) as conn:
        place = _home(conn)
        visit = location_db.open_visit(conn, place, "Library", "2025-06-10T16:00:00Z")
        for minute in range(0, 60, 10):
            _ping(conn, f"2025-06-10T16:{minute:02}:00Z", place=place, visit=visit)
        location_db.close_visit(conn, visit, "2025-06-11T08:00:00Z", ping_count=6)
        _ping(conn, "2025-06-11T08:00:00Z", where=AWAY)
        conn.commit()
    await _delete(
        client, await _login(client), {"range": "days", "from": "2025-06-10", "to": "2025-06-10"},
    )
    assert _visits(path) == []


async def test_a_garmin_sync_does_not_bring_the_track_back(client, config):
    from istota.location import garmin_import as gi

    path = _path(config)
    start = _now() - timedelta(minutes=30)
    track = [start + timedelta(minutes=i) for i in range(0, 20, 2)]

    class Adapter:
        def get_activity_details(self, *_a, **_k):
            return {"geoPolylineDTO": {"polyline": [
                {"time": int(t.timestamp() * 1000), "lat": 10.0 + i / 100, "lon": 20.0}
                for i, t in enumerate(track)
            ]}}

    activity = {
        "activityId": 1, "hasPolyline": True, "distance": 5000,
        "activityType": {"typeKey": "running"},
        "startTimeGMT": start.strftime("%Y-%m-%d %H:%M:%S"), "duration": 1200,
    }

    def run():
        with location_db.connect(path) as conn:
            row = gi._process_activity(
                Adapter(), activity, conn, gi.ImportOptions(), [], write=True)
            conn.commit()
        return row["inserted"]

    assert run() == 10
    cookies = await _login(client)
    assert (await _delete(client, cookies, {"range": "hour"}))["points"] == 10
    assert run() == 0
    assert _timestamps(path) == []


async def test_a_share_that_is_not_posted_yet_is_withdrawn(client, config):
    from istota import db

    _path(config)
    recent, old = _now() - timedelta(minutes=10), _now() - timedelta(hours=5)

    def observation(when, owner="alice"):
        return {"owner_user_id": owner, "observed_at": when.isoformat(), "map_url": "u"}

    with db.get_db(config.db_path) as conn:
        for owner, when, message in (
            ("alice", recent, None), ("alice", old, None), ("bob", recent, None),
            ("alice", recent, 7),
        ):
            conn.execute(
                "INSERT INTO location_share_cards (owner_user_id, actor_user_id, room_token, "
                "observation, map_url, message_id) VALUES (?, ?, 'room', ?, 'u', ?)",
                (owner, owner, json.dumps(observation(when, owner)), message),
            )
        for ident, user, when, with_map in (
            ("recent", "alice", recent, True), ("old", "alice", old, True),
            ("bobs", "bob", recent, True), ("mapless", "alice", None, False),
        ):
            destination = {"room_token": "room", "request_context": {"kind": "location_snapshot"}}
            if with_map:
                destination["location_share"] = observation(when, user)
            columns = {
                "id": ident, "requester_user_id": user, "origin_task_id": len(ident),
                "request_key": ident, "kind": "room_post", "state": "held",
                "destination": json.dumps(destination),
            }
            required = {
                r["name"]: "" for r in conn.execute("PRAGMA table_info(whatsapp_skill_requests)")
                if r["notnull"] and r["dflt_value"] is None and r["name"] not in columns
            }
            columns.update(required)
            conn.execute(
                f"INSERT INTO whatsapp_skill_requests ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' * len(columns))})", tuple(columns.values()),
            )
        conn.commit()

    await _delete(client, await _login(client), {"range": "hour"})

    with db.get_db(config.db_path) as conn:
        states = dict(conn.execute("SELECT id, state FROM whatsapp_skill_requests").fetchall())
        cards = conn.execute(
            "SELECT owner_user_id, message_id FROM location_share_cards ORDER BY id").fetchall()
    assert states == {"recent": "cancelled", "old": "held", "bobs": "held", "mapless": "cancelled"}
    # What is in a room stays with its message.
    assert [tuple(c) for c in cards] == [("alice", None), ("bob", None), ("alice", 7)]
