"""The OpenStreetMap POI source behind place suggestions: cells, query, fetch,
parse and the shared cell cache in the framework database.

Coordinates are made up (around 0.5°N, 0.5°E) and every POI name is invented.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from istota import __version__, db
from istota.config import PlaceSuggestionsConfig
from istota.location import osm_pois
from istota.location.osm_pois import FetchError, PassBudget, Poi

D = osm_pois.CELL_DEG
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def _poi(osm_id: int, name: str = "Lantern Cafe", category: str = "amenity=cafe") -> Poi:
    return Poi(
        osm_type="node", osm_id=osm_id, lat=0.50101, lon=0.50102, name=name,
        category=category, brand=None, cuisine=None, address=None,
    )


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as connection:
        yield connection


class TestCells:
    def test_key_and_bbox_round_trip(self):
        key = osm_pois.cell_key(0.5012, 0.5037)
        assert key == f"{int(0.5012 // D)}:{int(0.5037 // D)}"
        south, west, north, east = osm_pois.cell_bbox(key)
        assert south <= 0.5012 < north and west <= 0.5037 < east
        assert north - south == pytest.approx(D) and east - west == pytest.approx(D)
        assert osm_pois.cell_key((south + north) / 2, (west + east) / 2) == key

    def test_negative_coordinates_floor_rather_than_truncate(self):
        assert osm_pois.cell_key(-0.0001, -0.0001) == "-1:-1"

    def test_a_malformed_key_is_refused(self):
        for key in ("", "1", "a:b", "1:2:3"):
            with pytest.raises(ValueError):
                osm_pois.cell_bbox(key)

    def test_a_small_circle_in_a_cells_middle_is_one_cell(self):
        south, west, north, east = osm_pois.cell_bbox(osm_pois.cell_key(0.501, 0.501))
        lat, lon = (south + north) / 2, (west + east) / 2
        assert osm_pois.cells_for_circle(lat, lon, 30) == [osm_pois.cell_key(lat, lon)]

    def test_a_circle_near_a_corner_touches_four(self):
        lat, lon = 200 * D + 0.00001, 200 * D + 0.00001
        cells = osm_pois.cells_for_circle(lat, lon, 50)
        assert sorted(cells) == sorted(["199:199", "199:200", "200:199", "200:200"])

    def test_a_high_latitude_circle_is_bounded(self):
        # A cell is ~48 m wide at 80 degrees, so the circle spans six of them
        # east-west: bounded by the box, not by the 2x2 of mid latitudes.
        cells = osm_pois.cells_for_circle(80.0001, 10.0001, 250)
        assert 4 < len(cells) <= 4 * 7
        assert len(set(cells)) == len(cells)
        assert len(osm_pois.cells_for_circle(45.0001, 10.0001, 250)) <= 3 * 4

    @pytest.mark.parametrize("lat", [85.01, -85.01, 89.9])
    def test_beyond_85_degrees_is_empty(self, lat):
        assert osm_pois.cells_for_circle(lat, 0.5, 120) == []

    def test_a_circle_across_the_antimeridian_takes_cells_on_both_sides(self):
        east_side = osm_pois.cells_for_circle(0.501, 179.9999, 120)
        lon_indices = {int(key.split(":")[1]) for key in east_side}
        assert int(179.9999 // D) in lon_indices
        assert int(-180 // D) in lon_indices
        for key in east_side:
            _, west, _, east = osm_pois.cell_bbox(key)
            assert -180 <= west < 180 and east <= 180

    def test_a_longitude_at_180_is_the_cell_at_minus_180(self):
        assert osm_pois.cell_key(0.5, 180.0) == osm_pois.cell_key(0.5, -180.0)


class TestQuery:
    def test_bbox_is_south_west_north_east_with_seven_decimals(self):
        query = osm_pois.overpass_query((0.5, 0.0025, 0.5025, 0.005))
        assert '(0.5000000,0.0025000,0.5025000,0.0050000)' in query
        assert query.startswith("[out:json][timeout:25][maxsize:16777216];")
        assert query.rstrip().endswith("out center tags;")
        for key in osm_pois.CATEGORY_KEYS:
            assert f'nwr["name"]["{key}"](0.5000000,' in query


def _element(kind="node", osm_id=1, tags=None, **coords):
    element = {"type": kind, "id": osm_id, "tags": tags if tags is not None else {"name": "Lantern Cafe", "amenity": "cafe"}}
    if kind == "node":
        element.update({"lat": coords.get("lat", 0.501), "lon": coords.get("lon", 0.502)})
    elif "center" not in coords or coords["center"] is not None:
        element["center"] = coords.get("center", {"lat": 0.503, "lon": 0.504})
    return element


class TestParse:
    def test_node_way_and_relation(self):
        pois = osm_pois.parse_elements([
            _element("node", 1),
            _element("way", 2, {"name": "Quill & Ink Books", "shop": "books",
                                "addr:street": "Ember Lane", "addr:housenumber": "12"}),
            _element("relation", 3, {"name": "Fernhill Museum", "tourism": "museum", "brand": "Fernhill",
                                     "cuisine": "none"}),
        ])
        assert pois == [
            Poi("node", 1, 0.501, 0.502, "Lantern Cafe", "amenity=cafe", None, None, None),
            Poi("way", 2, 0.503, 0.504, "Quill & Ink Books", "shop=books", None, None, "Ember Lane 12"),
            Poi("relation", 3, 0.503, 0.504, "Fernhill Museum", "tourism=museum", "Fernhill", "none", None),
        ]

    def test_address_with_only_one_part(self):
        [poi] = osm_pois.parse_elements([_element(tags={"name": "Lantern Cafe", "amenity": "cafe",
                                                        "addr:housenumber": "7"})])
        assert poi.address == "7"

    def test_elements_without_a_name_or_coordinate_are_skipped(self):
        pois = osm_pois.parse_elements([
            _element(tags={"amenity": "cafe"}),
            _element(tags={"name": "   ", "amenity": "cafe"}),
            _element(tags={"name": "​\u0007", "amenity": "cafe"}),
            _element("way", 4, center=None),
            {"type": "node", "id": 5, "tags": {"name": "Lantern Cafe", "amenity": "cafe"}},
            {"type": "node", "id": 6, "lat": float("nan"), "lon": 0.5, "tags": {"name": "X", "amenity": "cafe"}},
            {"type": "node", "id": 7, "lat": 91, "lon": 0.5, "tags": {"name": "X", "amenity": "cafe"}},
            {"type": "area", "id": 8, "lat": 0.5, "lon": 0.5, "tags": {"name": "X", "amenity": "cafe"}},
            {"type": "node", "id": True, "lat": 0.5, "lon": 0.5, "tags": {"name": "X", "amenity": "cafe"}},
            "not an element",
            _element("node", 9, tags={"name": "Lantern Cafe"}),
        ])
        assert pois == []

    def test_an_excluded_category_is_skipped_and_does_not_fall_through(self):
        pois = osm_pois.parse_elements([
            _element("node", 1, {"name": "Old Bench", "amenity": "bench"}),
            _element("node", 2, {"name": "Stone Cross", "amenity": "bench", "historic": "wayside_cross"}),
            _element("node", 3, {"name": "Lantern Cafe", "amenity": "cafe"}),
        ])
        assert [p.osm_id for p in pois] == [3]

    def test_category_precedence_amenity_over_shop(self):
        [poi] = osm_pois.parse_elements([_element(tags={"name": "Lantern Cafe", "shop": "coffee", "amenity": "cafe"})])
        assert poi.category == "amenity=cafe"

    def test_control_and_format_characters_are_stripped(self):
        [poi] = osm_pois.parse_elements([_element(tags={
            "name": "Lan‮tern\tCafe\n\u0000", "amenity": "ca​fe", "brand": "\u0007Glow",
        })])
        assert poi.name == "Lantern Cafe"
        assert poi.category == "amenity=cafe"
        assert poi.brand == "Glow"

    def test_long_text_is_truncated(self):
        [poi] = osm_pois.parse_elements([_element(tags={"name": "N" * 500, "amenity": "cafe",
                                                        "cuisine": "c" * 300})])
        assert len(poi.name) == osm_pois.MAX_TEXT_CHARS == 200
        assert len(poi.cuisine) == 200


CFG = PlaceSuggestionsConfig(overpass_url="https://overpass.test/api/interpreter")
KEY = "200:200"


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _ok(elements, **extra):
    return httpx.Response(200, json={"elements": elements, **extra})


class TestFetch:
    def test_a_non_ascii_contact_is_a_fetch_error_not_a_crash(self):
        cfg = PlaceSuggestionsConfig(
            overpass_url=CFG.overpass_url, user_agent_contact="j\u00f6rg@example.org",
        )
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(cfg, KEY, client=_client(lambda r: _ok([])))
        assert caught.value.reason == "bad_config"

    def test_a_url_httpx_refuses_is_a_fetch_error(self):
        cfg = PlaceSuggestionsConfig(overpass_url="http://a/\n")
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(cfg, KEY, client=_client(lambda r: _ok([])))
        assert caught.value.reason == "bad_config"

    def test_a_server_dripping_bytes_is_cut_off_at_the_deadline(self, monkeypatch):
        clock = iter(range(0, 1000, 10))
        monkeypatch.setattr(osm_pois.time, "monotonic", lambda: next(clock))

        def drip():
            for _ in range(20):
                yield b" "

        def handler(request):
            return httpx.Response(200, content=drip())

        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(handler))
        assert caught.value.reason == "unreachable"

    def test_200_parses_and_posts_the_query_for_the_cell(self):
        seen = []

        def handler(request: httpx.Request):
            seen.append(request)
            return _ok([_element("node", 1)])

        pois = osm_pois.fetch_cell(CFG, KEY, client=_client(handler))
        assert [p.name for p in pois] == ["Lantern Cafe"]
        [request] = seen
        assert request.method == "POST"
        assert str(request.url) == CFG.overpass_url
        form = httpx.QueryParams(request.content.decode())
        assert form["data"] == osm_pois.overpass_query(osm_pois.cell_bbox(KEY))

    @pytest.mark.parametrize("status", [429, 503, 504])
    def test_provider_busy_is_rate_limited(self, status):
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: httpx.Response(status)))
        assert caught.value.reason == "rate_limited"

    def test_other_status_is_named(self):
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: httpx.Response(500)))
        assert caught.value.reason == "http_500"

    @pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.ConnectError("refused")])
    def test_timeout_and_connection_errors_are_unreachable(self, exc):
        def handler(request):
            raise exc

        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(handler))
        assert caught.value.reason == "unreachable"

    def test_a_body_over_the_cap_is_too_large(self, monkeypatch):
        monkeypatch.setattr(osm_pois, "MAX_RESPONSE_BYTES", 64)

        def handler(request):
            return httpx.Response(200, stream=httpx.ByteStream(b'{"elements": [' + b" " * 200 + b"]}"))

        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(handler))
        assert caught.value.reason == "too_large"

    def test_a_declared_length_over_the_cap_is_too_large(self, monkeypatch):
        monkeypatch.setattr(osm_pois, "MAX_RESPONSE_BYTES", 64)
        body = b'{"elements": [' + b" " * 200 + b"]}"
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: httpx.Response(200, content=body)))
        assert caught.value.reason == "too_large"

    @pytest.mark.parametrize("response", [
        httpx.Response(200, content=b"<html>not json</html>"),
        httpx.Response(200, json=["elements"]),
        httpx.Response(200, json={"elements": "none"}),
        httpx.Response(200, json={"elements": [], "remark": "runtime error: Query timed out"}),
    ])
    def test_unusable_bodies_are_bad_response(self, response):
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: response))
        assert caught.value.reason == "bad_response"

    def test_user_agent_without_contact(self):
        seen = []
        osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: seen.append(r) or _ok([])))
        assert seen[0].headers["user-agent"] == f"istota/{__version__} place-suggestions"

    def test_user_agent_with_contact(self):
        seen = []
        cfg = PlaceSuggestionsConfig(overpass_url=CFG.overpass_url, user_agent_contact="ops@example.test")
        osm_pois.fetch_cell(cfg, KEY, client=_client(lambda r: seen.append(r) or _ok([])))
        assert seen[0].headers["user-agent"] == f"istota/{__version__} place-suggestions (+ops@example.test)"

    def test_no_redirect_is_followed(self):
        seen = []

        def handler(request):
            seen.append(str(request.url))
            if len(seen) == 1:
                return httpx.Response(302, headers={"location": "https://elsewhere.test/api"})
            return _ok([_element("node", 1)])

        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        with pytest.raises(FetchError) as caught:
            osm_pois.fetch_cell(CFG, KEY, client=client)
        assert caught.value.reason == "http_302"
        assert seen == [CFG.overpass_url]


def _cell_row(conn, key=KEY):
    row = conn.execute("SELECT * FROM osm_poi_cells WHERE cell_key = ?", (key,)).fetchone()
    return dict(row) if row else None


class TestCacheStore:
    def test_replace_cell_replaces_only_that_cell(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1), _poi(2, "Quill & Ink Books", "shop=books")], NOW)
        osm_pois.replace_cell(conn, "200:201", [_poi(3, "Fernhill Museum", "tourism=museum")], NOW)
        osm_pois.replace_cell(conn, KEY, [_poi(4, "Ember Bakery", "shop=bakery")], NOW)
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, [KEY])] == [4]
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, ["200:201"])] == [3]
        row = _cell_row(conn)
        assert row["poi_count"] == 1 and row["fetched_at"] == "2026-06-01T12:00:00Z"
        assert row["failures"] == 0 and row["retry_after"] is None and row["last_error"] is None

    def test_pois_round_trip_and_dedupe_across_cells(self, conn):
        full = Poi("way", 9, 0.5012, 0.5013, "Quill & Ink Books", "shop=books", "Quill", None, "Ember Lane 12")
        osm_pois.replace_cell(conn, KEY, [full], NOW)
        osm_pois.replace_cell(conn, "200:201", [full, _poi(1)], NOW)
        assert osm_pois.pois_for_cells(conn, [KEY, "200:201", "1:1"]) == [_poi(1), full]
        assert osm_pois.pois_for_cells(conn, []) == []

    def test_an_empty_fetch_is_cached_as_fetched(self, conn):
        osm_pois.replace_cell(conn, KEY, [], NOW)
        assert _cell_row(conn)["poi_count"] == 0
        assert osm_pois.cell_status(conn, KEY, NOW) == "fresh"

    def test_a_failure_keeps_previous_rows(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        osm_pois.record_cell_failure(conn, KEY, "http_500", NOW + timedelta(days=100))
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, [KEY])] == [1]
        row = _cell_row(conn)
        assert row["fetched_at"] == "2026-06-01T12:00:00Z" and row["last_error"] == "http_500"

    def test_backoff_doubles_from_an_hour_and_caps_at_a_day(self, conn):
        delays = []
        for _ in range(7):
            osm_pois.record_cell_failure(conn, KEY, "unreachable", NOW)
            retry = datetime.fromisoformat(_cell_row(conn)["retry_after"])
            delays.append((retry - NOW) / timedelta(hours=1))
        assert delays == [1, 2, 4, 8, 16, 24, 24]
        assert _cell_row(conn)["failures"] == 7

    def test_rate_limited_does_not_count_against_the_cell(self, conn):
        osm_pois.record_cell_failure(conn, KEY, "unreachable", NOW)
        before = _cell_row(conn)
        osm_pois.record_cell_failure(conn, KEY, "rate_limited", NOW + timedelta(hours=5))
        after = _cell_row(conn)
        assert after["failures"] == before["failures"] == 1
        assert after["retry_after"] == before["retry_after"]

    def test_a_success_clears_the_failure_state(self, conn):
        osm_pois.record_cell_failure(conn, KEY, "unreachable", NOW)
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW + timedelta(hours=2))
        row = _cell_row(conn)
        assert row["failures"] == 0 and row["retry_after"] is None and row["last_error"] is None

    def test_cell_status(self, conn):
        assert osm_pois.cell_status(conn, KEY, NOW) == "missing"
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        assert osm_pois.cell_status(conn, KEY, NOW + timedelta(days=89)) == "fresh"
        assert osm_pois.cell_status(conn, KEY, NOW + timedelta(days=91)) == "stale"
        assert osm_pois.cell_status(conn, KEY, NOW + timedelta(days=8), ttl_days=7) == "stale"
        osm_pois.record_cell_failure(conn, KEY, "http_500", NOW + timedelta(days=91))
        assert osm_pois.cell_status(conn, KEY, NOW + timedelta(days=91, minutes=30)) == "backoff"
        assert osm_pois.cell_status(conn, KEY, NOW + timedelta(days=91, hours=2)) == "stale"

        osm_pois.record_cell_failure(conn, "1:1", "unreachable", NOW)
        assert osm_pois.cell_status(conn, "1:1", NOW + timedelta(minutes=10)) == "backoff"
        assert osm_pois.cell_status(conn, "1:1", NOW + timedelta(hours=2)) == "missing"
        osm_pois.record_cell_failure(conn, "2:2", "rate_limited", NOW)
        assert osm_pois.cell_status(conn, "2:2", NOW) == "missing"


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _budget(max_requests=30, interval=2.0):
    clock = FakeClock()
    return PassBudget(max_requests, interval, sleep=clock.sleep, clock=clock.clock), clock


class FakeFetch:
    def __init__(self, results=None):
        self.calls: list[str] = []
        self.results = results or {}

    def __call__(self, cfg, key):
        self.calls.append(key)
        result = self.results.get(key, [])
        if isinstance(result, Exception):
            raise result
        return result


class TestEnsureCells:
    def test_fresh_cells_need_no_request(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        budget, _ = _budget()
        fetch = FakeFetch()
        assert osm_pois.ensure_cells(conn, CFG, [KEY], budget, now=NOW, fetch=fetch) is True
        assert fetch.calls == [] and budget.remaining == 30

    def test_missing_cells_are_fetched_and_spaced(self, conn):
        budget, clock = _budget()
        fetch = FakeFetch({"1:1": [_poi(1)], "1:2": [_poi(2)]})
        assert osm_pois.ensure_cells(conn, CFG, ["1:1", "1:2"], budget, now=NOW, fetch=fetch) is True
        assert fetch.calls == ["1:1", "1:2"]
        assert clock.sleeps == [2.0]
        assert budget.remaining == 28 and budget.fetched == 2
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, ["1:1", "1:2"])] == [1, 2]

    def test_the_budget_is_respected_and_shared_across_calls(self, conn):
        budget, _ = _budget(max_requests=2)
        fetch = FakeFetch()
        assert osm_pois.ensure_cells(conn, CFG, ["1:1", "1:2", "1:3"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1", "1:2"]
        assert osm_pois.cell_status(conn, "1:3", NOW) == "missing"
        assert osm_pois.ensure_cells(conn, CFG, ["1:4"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1", "1:2"]

    def test_rate_limited_stops_all_fetching_without_a_cell_failure(self, conn):
        budget, _ = _budget()
        fetch = FakeFetch({"1:1": FetchError("rate_limited")})
        assert osm_pois.ensure_cells(conn, CFG, ["1:1", "1:2"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1"]
        assert budget.rate_limited is True
        assert budget.reasons == {"rate_limited": 1}
        assert osm_pois.cell_status(conn, "1:1", NOW) == "missing"
        assert osm_pois.ensure_cells(conn, CFG, ["1:3"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1"]

    def test_a_failed_fetch_backs_the_cell_off(self, conn):
        budget, _ = _budget()
        fetch = FakeFetch({"1:1": FetchError("http_500")})
        assert osm_pois.ensure_cells(conn, CFG, ["1:1", "1:2"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1", "1:2"]
        assert budget.failed == 1 and budget.reasons == {"http_500": 1}
        assert osm_pois.cell_status(conn, "1:1", NOW) == "backoff"
        assert osm_pois.ensure_cells(conn, CFG, ["1:1"], budget, now=NOW, fetch=fetch) is False
        assert fetch.calls == ["1:1", "1:2"]

    def test_a_stale_cell_whose_refresh_fails_keeps_its_rows(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        later = NOW + timedelta(days=100)
        budget, _ = _budget()
        fetch = FakeFetch({KEY: FetchError("unreachable")})
        assert osm_pois.ensure_cells(conn, CFG, [KEY], budget, now=later, fetch=fetch) is True
        assert fetch.calls == [KEY]
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, [KEY])] == [1]
        assert osm_pois.cell_status(conn, KEY, later) == "backoff"
        assert osm_pois.ensure_cells(conn, CFG, [KEY], budget, now=later, fetch=fetch) is True
        assert fetch.calls == [KEY]

    def test_a_stale_cell_is_refreshed(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        later = NOW + timedelta(days=100)
        budget, _ = _budget()
        fetch = FakeFetch({KEY: [_poi(5, "Ember Bakery", "shop=bakery")]})
        assert osm_pois.ensure_cells(conn, CFG, [KEY], budget, now=later, fetch=fetch) is True
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, [KEY])] == [5]

    def test_the_cell_ttl_comes_from_the_config(self, conn):
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
        cfg = PlaceSuggestionsConfig(overpass_url=CFG.overpass_url, cell_ttl_days=7)
        budget, _ = _budget()
        fetch = FakeFetch()
        osm_pois.ensure_cells(conn, cfg, [KEY], budget, now=NOW + timedelta(days=8), fetch=fetch)
        assert fetch.calls == [KEY]

    def test_the_default_fetch_is_fetch_cell(self, conn, monkeypatch):
        seen = []
        monkeypatch.setattr(osm_pois, "fetch_cell", lambda cfg, key: seen.append(key) or [])
        budget, _ = _budget()
        assert osm_pois.ensure_cells(conn, CFG, [KEY], budget, now=NOW) is True
        assert seen == [KEY]


def test_cache_tables_exist_on_a_fresh_database(conn):
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"osm_poi_cells", "osm_pois"} <= names


def test_migration_creates_the_tables_on_an_existing_database_and_is_idempotent(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute("DROP TABLE osm_pois")
        conn.execute("DROP TABLE osm_poi_cells")
        db._migrate_osm_poi_cache(conn)
        db._migrate_osm_poi_cache(conn)
        osm_pois.replace_cell(conn, KEY, [_poi(1)], NOW)
    db.init_db(path)
    with db.get_db(path) as conn:
        assert [p.osm_id for p in osm_pois.pois_for_cells(conn, [KEY])] == [1]


def test_migration_does_not_commit_the_callers_transaction(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as conn:
        conn.execute("INSERT INTO push_state(user_id) VALUES ('alice')")
        db._migrate_osm_poi_cache(conn)
        conn.rollback()
        assert conn.execute("SELECT COUNT(*) FROM push_state").fetchone()[0] == 0


def test_the_migration_matches_schema_sql(tmp_path):
    fresh = tmp_path / "fresh.db"
    db.init_db(fresh)
    migrated = sqlite3.connect(tmp_path / "migrated.db")
    db._migrate_osm_poi_cache(migrated)

    def columns(connection, table):
        return [tuple(row)[1:6] for row in connection.execute(f"PRAGMA table_info({table})")]

    with db.get_db(fresh) as conn:
        for table in ("osm_poi_cells", "osm_pois"):
            assert columns(conn, table) == columns(migrated, table)
    migrated.close()


def test_markup_in_a_name_is_kept_as_text():
    body = json.dumps({"elements": [_element("node", 1, {"name": "<b>Lantern</b> Cafe", "amenity": "cafe"})]})
    pois = osm_pois.fetch_cell(CFG, KEY, client=_client(lambda r: httpx.Response(200, content=body.encode())))
    assert pois[0].name == "<b>Lantern</b> Cafe"
