"""Every ``/location/*`` handler looks the database up off the event loop (#1430)."""

import threading

import pytest

from tests.test_location_places_route import _login, app, client, config  # noqa: F401 - fixtures
from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

BASE = "/istota/api/location"
ROUTES = [
    ("GET", "/current"),
    ("GET", "/pings"),
    ("GET", "/day-summary"),
    ("GET", "/places"),
    ("POST", "/places"),
    ("PUT", "/places/1"),
    ("DELETE", "/places/1"),
    ("GET", "/places/1/stats"),
    ("GET", "/discover-places"),
    ("GET", "/dismissed-clusters"),
    ("POST", "/dismissed-clusters"),
    ("DELETE", "/dismissed-clusters/1"),
]


@pytest.mark.parametrize("method,route", ROUTES)
async def test_the_lookup_runs_in_a_thread(client, monkeypatch, method, route):  # noqa: F811
    from istota import location

    cookies = await _login(client)
    threads = []
    real = location.init_db

    def recording(path):
        threads.append(threading.current_thread())
        return real(path)

    monkeypatch.setattr(location, "init_db", recording)
    kwargs = {"json": {}} if method in ("POST", "PUT") else {}
    resp = await client.request(
        method, BASE + route, cookies=cookies,
        headers={"origin": "https://example.com"}, **kwargs)

    assert resp.status_code < 500
    assert threads
    assert threading.current_thread() not in threads
