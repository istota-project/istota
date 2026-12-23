"""`GET /istota/api/location/places` over HTTP: the anchor, radius and search parameters.

With no parameters the route returns `{"places": [...]}` as it always has.
`near=last` or a `lat`/`lon` pair adds distances and the `anchor` it measured
from; `within_km` narrows to a radius and needs one of them; `q` filters by the
folded matching rule in `location.logic`. A bad combination is a 400 naming the
parameter; a value outside a `Query` bound is FastAPI's 422.
"""

from unittest.mock import AsyncMock

import pytest

from tests.test_web_app import _make_config, _needs_web_deps, _patch_app

pytestmark = _needs_web_deps

try:
    from httpx import ASGITransport, AsyncClient
except ImportError:  # pragma: no cover - covered by _needs_web_deps
    pass

URL = "/istota/api/location/places"


@pytest.fixture
def config(tmp_path, monkeypatch):
    from istota.config import LocationReceiverConfig, UserConfig

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "test-key" * 8)
    cfg = _make_config(
        tmp_path,
        users={
            "alice": UserConfig(display_name="Alice"),
            "bob": UserConfig(display_name="Bob", disabled_modules=["location"]),
        },
    )
    cfg.location = LocationReceiverConfig(enabled=True)
    return cfg


@pytest.fixture
def app(config):
    return _patch_app(config)


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


@pytest.fixture
def loc_db(config):
    from istota import location

    ctx = location.resolve_for_user("alice", config)
    location.init_db(ctx.db_path)
    return ctx.db_path


async def _login(client, user_id="alice"):
    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


def _seed(db_path):
    """A fix at (0, 0), two places near it, one about 111 km away, one in Łódź."""
    from istota.location import db as location_db

    with location_db.connect(db_path) as conn:
        location_db.insert_ping(conn, "2026-03-16T10:00:00Z", 0.0, 0.0)
        near_id = location_db.add_place(conn, "Corner Cafe", 0.0, 0.001, category="cafe")
        location_db.add_place(conn, "Bakery", 0.0, -0.002, category="food")
        location_db.add_place(conn, "Far Hill", 1.0, 0.0)
        location_db.add_place(conn, "Łódź Station", 51.77, 19.46, notes="ul. Kilińskiego")
        location_db.open_visit(conn, near_id, "Corner Cafe", "2026-03-15T09:00:00Z")
        conn.commit()


def _names(body):
    return [p["name"] for p in body["places"]]


async def test_requires_auth(client):
    assert (await client.get(URL)).status_code == 401


async def test_location_off_is_404(client, config):
    cookies = await _login(client, "bob")
    resp = await client.get(URL, cookies=cookies, params={"near": "last"})
    assert resp.status_code == 404


async def test_no_params_keeps_the_bare_shape(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies)
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"places"}
    assert _names(body) == sorted(_names(body))
    assert all("distance_m" not in p for p in body["places"])
    counts = {p["name"]: p["visit_count"] for p in body["places"]}
    assert counts["Corner Cafe"] == 1 and counts["Bakery"] == 0


async def test_near_last_within_km_filters_and_returns_the_anchor(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params={"near": "last", "within_km": 50})
    assert resp.status_code == 200
    body = resp.json()
    assert _names(body) == ["Corner Cafe", "Bakery"]
    assert body["anchor"]["source"] == "last_fix"
    assert (body["anchor"]["lat"], body["anchor"]["lon"]) == (0.0, 0.0)
    assert body["places"][0]["distance_m"] < body["places"][1]["distance_m"] < 50_000


async def test_near_last_without_radius_lists_every_place_nearest_first(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params={"near": "last"})
    body = resp.json()
    assert _names(body) == ["Corner Cafe", "Bakery", "Far Hill", "Łódź Station"]


async def test_lat_lon_anchor_overrides_near(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    resp = await client.get(
        URL, cookies=cookies,
        params={"near": "last", "lat": 1.0, "lon": 0.0, "within_km": 10},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert _names(body) == ["Far Hill"]
    assert body["anchor"] == {"lat": 1.0, "lon": 0.0, "timestamp": None, "source": "point"}


async def test_near_last_with_no_fix_returns_a_null_anchor(client, loc_db):
    from istota.location import db as location_db

    with location_db.connect(loc_db) as conn:
        location_db.add_place(conn, "Only Place", 0.0, 0.0)
        conn.commit()
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params={"near": "last", "within_km": 1})
    body = resp.json()
    assert body["anchor"] is None
    assert _names(body) == ["Only Place"]


@pytest.mark.parametrize("params,error", [
    ({"near": "foo"}, "near must be 'last'"),
    ({"lat": 10}, "lat and lon must be given together"),
    ({"lon": 10}, "lat and lon must be given together"),
    ({"lat": 91, "lon": 0}, "lat must be between -90 and 90"),
    ({"lat": "nan", "lon": 0}, "lat must be between -90 and 90"),
    ({"lat": 0, "lon": -181}, "lon must be between -180 and 180"),
    ({"within_km": 50}, "within_km needs near or lat/lon"),
])
async def test_bad_combinations_are_400_naming_the_parameter(client, loc_db, params, error):
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params=params)
    assert resp.status_code == 400
    assert resp.json() == {"error": error}


@pytest.mark.parametrize("params", [
    {"near": "last", "within_km": 0},
    {"near": "last", "within_km": -1},
    {"near": "last", "within_km": 20001},
    {"near": "last", "within_km": "nan"},
    {"q": "x" * 201},
])
async def test_out_of_bound_values_are_422(client, loc_db, params):
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params=params)
    assert resp.status_code == 422


async def test_q_matches_folded_text_and_keeps_the_bare_shape(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    resp = await client.get(URL, cookies=cookies, params={"q": "LODZ"})
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"places"}
    assert _names(body) == ["Łódź Station"]

    by_notes = await client.get(URL, cookies=cookies, params={"q": "kilinskiego"})
    assert _names(by_notes.json()) == ["Łódź Station"]


async def test_q_composes_with_near_and_radius(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    within = await client.get(
        URL, cookies=cookies, params={"q": "cafe", "near": "last", "within_km": 50},
    )
    assert _names(within.json()) == ["Corner Cafe"]
    assert within.json()["anchor"]["source"] == "last_fix"

    outside = await client.get(
        URL, cookies=cookies, params={"q": "lodz", "near": "last", "within_km": 50},
    )
    assert outside.json()["places"] == []


async def test_q_with_no_terms_is_no_filter(client, loc_db):
    _seed(loc_db)
    cookies = await _login(client)
    plain = (await client.get(URL, cookies=cookies)).json()
    for q in ("", "   ", "-"):
        resp = await client.get(URL, cookies=cookies, params={"q": q})
        assert resp.json() == plain


async def test_delete_a_visited_place_keeps_its_visit(client, loc_db):
    """ISSUE-1177: a place with a visit was undeletable, a 500 on a foreign key."""
    from istota.location import db as location_db

    _seed(loc_db)
    with location_db.connect(loc_db) as conn:
        cafe = location_db.get_place_by_name(conn, "Corner Cafe")
    cookies = await _login(client)

    resp = await client.delete(
        f"{URL}/{cafe.id}", cookies=cookies,
        headers={"origin": "https://example.com"},
    )

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert "Corner Cafe" not in _names((await client.get(URL, cookies=cookies)).json())
    with location_db.connect(loc_db) as conn:
        visits = location_db.get_visits(conn)
    assert [(v.place_id, v.place_name) for v in visits] == [(None, "Corner Cafe")]


@pytest.mark.parametrize("limit,status", [(-1, 422), (0, 422), (1, 200), (50000, 200), (50001, 422)])
async def test_the_pings_limit_has_both_bounds(client, loc_db, limit, status):
    """SQLite reads a negative LIMIT as none, and `location_pings` reads 0 so (#1432)."""
    from istota.location import db as location_db

    with location_db.connect(loc_db) as conn:
        for minute in range(3):
            location_db.insert_ping(conn, f"2026-03-16T10:0{minute}:00Z", 0.0, 0.0)
        conn.commit()
    cookies = await _login(client)
    resp = await client.get(
        "/istota/api/location/pings", cookies=cookies,
        params={"date": "2026-03-16", "tz": "UTC", "limit": limit})
    assert resp.status_code == status
    if limit == 1:
        assert len(resp.json()["pings"]) == 1
