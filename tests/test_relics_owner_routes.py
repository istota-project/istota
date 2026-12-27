"""The Relics page's own routes on the real app: the list, removing a relic or a device, and the link for a new one."""

import json
import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import db, user_profiles
from istota.relics import store
from istota.webui import secret_links
from tests import test_relics_routes as routes
from tests.test_relics_devices import allow
from tests.test_relics_routes import UNKNOWN, _get, _login, _seen, _viewer

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle

API = "/istota/api/relics"
ORIGIN = {"origin": "https://example.com"}


@pytest.fixture(autouse=True)
def profiles(config):
    for user in config.users:
        user_profiles.ensure_profile(config.db_path, user)


async def _send(client, method, path, cookies=None, headers=ORIGIN):
    client.cookies.clear()
    return await client.request(method, f"{API}{path}", cookies=cookies, headers=headers, follow_redirects=False)


def _save(config, user, slug):
    return store.save(config.db_path, user, slug=slug, title=slug.title(), source_path=f"{slug}.html",
                      content=b"<!doctype html>", max_per_user=50)


def _links(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM secret_links ORDER BY id")]


def _writes(relic_id, device_id):
    return [("DELETE", f"/{relic_id}"), ("DELETE", f"/{relic_id}/devices/{device_id}"),
            ("POST", f"/{relic_id}/device-link")]


# --- the list ------------------------------------------------------------------


async def test_the_list_holds_the_owner_s_relics_and_their_devices(client, config, relic):
    _save(config, "bob", "bobs-page")
    allow(config.db_path, relic, "Safari on iPhone")
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    answer = await _get(client, API, await _login(client))
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    saved = store.get_for_owner(config.db_path, "alice", relic.id).updated_at.replace(" ", "T") + "Z"
    assert answer.json() == {"max_devices": 10, "relics": [{
        "id": relic.id, "name": "words", "title": "Words", "address": f"/istota/relics/{relic.id}/",
        "source_path": "words.html", "saved_at": saved, "missing": False,
        "devices": [{"id": device.id, "label": "Safari on iPhone",
                     "added_at": device.created_at.replace(" ", "T") + "Z", "last_used_at": None}],
    }]}


async def test_a_relic_whose_file_is_gone_is_listed_as_missing(client, config, relic):
    store.delete_files(config.db_path, relic.id)
    [listed] = (await _get(client, API, await _login(client))).json()["relics"]
    assert (listed["missing"], listed["source_path"]) == (True, "words.html")


async def test_the_list_holds_no_value_a_device_opens_with(client, config, relic):
    cookie = allow(config.db_path, relic)
    text = (await _get(client, API, await _login(client))).text
    assert cookie not in text and store.launch_key(cookie) not in text
    assert "hash" not in text and "launch" not in text


# --- who may ask ---------------------------------------------------------------


async def test_nothing_answers_a_browser_that_is_not_signed_in(client, config, relic):
    cookie = {f"istota_relic_{relic.id}": allow(config.db_path, relic)}
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    # An allowed device opens the relic and has no say over it.
    for cookies in (None, cookie):
        assert (await _get(client, API, cookies)).status_code == 401
        for method, path in _writes(relic.id, device.id):
            assert (await _send(client, method, path, cookies)).status_code == 401, path
    assert store.list_devices(config.db_path, "alice", relic.id)
    assert _links(config) == []


async def test_somebody_else_s_relic_reads_as_one_that_does_not_exist(client, config, relic):
    allow(config.db_path, relic)
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    # Bob is an administrator, which gives no more than anybody else has.
    bob = await _login(client, "bob")
    alice = await _login(client)
    assert (await _get(client, API, bob)).json()["relics"] == []
    for (method, path), (_method, unknown) in zip(
        _writes(relic.id, device.id), _writes(UNKNOWN, device.id), strict=True,
    ):
        answers = [
            await _send(client, method, path, bob), await _send(client, method, unknown, bob),
            await _send(client, method, unknown, alice),
        ]
        assert answers[0].status_code == 404
        assert len({json.dumps(_seen(a), default=repr) for a in answers}) == 1, path
    assert store.list_devices(config.db_path, "alice", relic.id) == [device]
    assert _links(config) == []


@pytest.mark.parametrize("bad", ["a.b", "0", "0123456789ABCDEF", "9" * 40])
async def test_an_id_of_another_shape_is_an_unknown_one(client, config, relic, bad):
    alice = await _login(client)
    for method, path in _writes(bad, 1):
        answer = await _send(client, method, path, alice)
        assert answer.status_code == 404 and bad not in answer.text
    answer = await _send(client, "DELETE", f"/{relic.id}/devices/{bad}", alice)
    assert answer.status_code == 404 and bad not in answer.text


@pytest.mark.parametrize("headers", [{}, {"origin": "null"}, {"origin": "https://evil.example"}])
async def test_every_write_needs_the_page_s_own_origin(client, config, relic, headers):
    allow(config.db_path, relic)
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    alice = await _login(client)
    for method, path in _writes(relic.id, device.id):
        assert (await _send(client, method, path, alice, headers)).status_code == 403, path
    assert store.list_devices(config.db_path, "alice", relic.id) == [device]
    assert _links(config) == []


async def test_switched_off_there_is_nothing_here_and_no_way_in(client, config, relic):
    allow(config.db_path, relic)
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    alice = await _login(client)
    assert (await _get(client, "/istota/api/me", alice)).json()["features"]["relics"] is True
    config.relics.enabled = False
    assert (await _get(client, "/istota/api/me", alice)).json()["features"]["relics"] is False
    assert (await _get(client, API, alice)).status_code == 404
    for method, path in _writes(relic.id, device.id):
        assert (await _send(client, method, path, alice)).status_code == 404, path
    assert store.list_devices(config.db_path, "alice", relic.id) == [device]


def test_no_server_route_takes_the_page_s_own_address(config):
    """`/istota/relics/` is the web app's page, one step above every relic's address."""
    from starlette.routing import Match, Mount

    app = routes._patch_app(config)
    scope = {"type": "http", "method": "GET", "path": "/istota/relics/", "headers": [], "query_string": b""}
    assert not [route.path for route in app.routes
                if not isinstance(route, Mount) and route.matches(scope)[0] is Match.FULL]


# --- removing ------------------------------------------------------------------


async def test_removing_a_relic_takes_its_data_and_devices_with_it(client, config, relic):
    device = {f"istota_relic_{relic.id}": allow(config.db_path, relic)}
    alice = await _login(client)
    other = _save(config, "alice", "other")
    assert (await _send(client, "DELETE", f"/{relic.id}", alice)).status_code == 204
    assert [r["id"] for r in (await _get(client, API, alice)).json()["relics"]] == [other.id]
    for cookies in (alice, device):
        assert (await _viewer(client, relic.id, cookies)).status_code == 404
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM relic_devices").fetchone()[0] == 0
    assert store.read_document(config.db_path, relic.id) is None
    assert (await _send(client, "DELETE", f"/{relic.id}", alice)).status_code == 404


async def test_a_removed_device_is_out_at_once(client, config, relic):
    gone = {f"istota_relic_{relic.id}": allow(config.db_path, relic, "Safari on iPad")}
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    kept = {f"istota_relic_{relic.id}": allow(config.db_path, relic, "Chrome on Android")}
    alice = await _login(client)
    assert (await _viewer(client, relic.id, gone)).status_code == 200
    assert (await _send(client, "DELETE", f"/{relic.id}/devices/{device.id}", alice)).status_code == 204
    assert (await _viewer(client, relic.id, gone)).status_code == 404
    assert (await _viewer(client, relic.id, kept)).status_code == 200
    assert (await _send(client, "DELETE", f"/{relic.id}/devices/{device.id}", alice)).status_code == 404


async def test_a_device_is_removed_only_through_its_own_relic(client, config, relic):
    allow(config.db_path, relic)
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    other = _save(config, "alice", "other")
    answer = await _send(client, "DELETE", f"/{other.id}/devices/{device.id}", await _login(client))
    assert answer.status_code == 404
    assert store.list_devices(config.db_path, "alice", relic.id) == [device]


# --- the link for a new device --------------------------------------------------


async def _link(client, relic_id, cookies):
    return await _send(client, "POST", f"/{relic_id}/device-link", cookies)


def _token(answer):
    return parse_qs(urlsplit(answer.json()["address"]).query)["token"][0]


async def _allow_by_link(client, token):
    """Another browser opening the link and pressing its button."""
    client.cookies.clear()
    csrf = (await client.get("/istota/public/api/relic-device", params={"token": token})).json()["csrf"]
    return await client.post("/istota/public/api/relic-device", json={"token": token, "action": "allow"},
                             headers={**ORIGIN, "x-csrf-token": csrf})


async def test_the_link_lets_one_browser_open_this_relic(client, config, relic):
    allow(config.db_path, relic, "Chrome on Mac")
    alice = await _login(client)
    answer = await _link(client, relic.id, alice)
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert body["address"].startswith("https://example.com/istota/secret?token=")
    assert body["this_computer_only"] is False
    assert 890 <= body["expires_in"] <= 900
    assert [d["label"] for d in body["devices"]] == ["Chrome on Mac"]

    token = _token(answer)
    assert (await _allow_by_link(client, token)).json()["state"] == "redirect"
    [new, old] = (await _get(client, API, alice)).json()["relics"][0]["devices"]
    assert old["id"] == body["devices"][0]["id"] and new["id"] != old["id"]
    assert (await _allow_by_link(client, token)).json()["state"] == "used"


async def test_the_link_is_the_owner_s_own_click_and_names_no_task(client, config, relic):
    answer = await _link(client, relic.id, await _login(client))
    [row] = _links(config)
    assert (row["user_id"], row["intent"], row["task_id"], row["room_token"]) == (
        "alice", "relic_device", secret_links.NO_TASK, "")
    assert json.loads(row["params"]) == {"relic_id": relic.id, "clean": True}
    # The page behind it therefore says nothing about other work.
    client.cookies.clear()
    view = await client.get("/istota/public/api/relic-device", params={"token": _token(answer)})
    assert (view.json()["state"], view.json()["caution"]) == ("pending", None)


async def test_a_new_link_ends_the_last_one_for_the_same_relic(client, config, relic):
    alice = await _login(client)
    first, second = await _link(client, relic.id, alice), await _link(client, relic.id, alice)
    assert secret_links.peek(config.db_path, _token(first)) is None
    assert secret_links.peek(config.db_path, _token(second)) is not None


async def test_the_cap_on_unused_links_holds_here_too(client, config, relic):
    alice = await _login(client)
    for i in range(secret_links.MAX_LIVE_PER_USER):
        assert (await _link(client, _save(config, "alice", f"r{i}").id, alice)).status_code == 200
    answer = await _link(client, relic.id, alice)
    assert (answer.status_code, answer.json()["error"]) == (409, "too_many_links")
    assert len(_links(config)) == secret_links.MAX_LIVE_PER_USER


async def test_a_relic_with_ten_devices_gets_no_link(client, config, relic):
    for _ in range(store.MAX_DEVICES):
        allow(config.db_path, relic)
    answer = await _link(client, relic.id, await _login(client))
    assert (answer.status_code, answer.json()["error"]) == (409, "too_many_devices")
    assert _links(config) == []


async def test_a_link_that_would_be_dead_is_not_made(client, config, relic):
    alice = await _login(client)
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM user_profiles WHERE user_id = 'alice'")
    answer = await _link(client, relic.id, alice)
    assert (answer.status_code, answer.json()["error"]) == (409, "account_not_ready")
    assert _links(config) == []


async def test_an_install_at_localhost_says_the_link_stays_on_this_computer(client, config, relic):
    config.site.hostname = "localhost:8181"
    alice = await _login(client)
    client.base_url = "http://localhost:8181"
    # By hand, since the test client keeps a `Secure` cookie to https.
    sent = {"origin": "http://localhost:8181", "cookie": "; ".join(f"{k}={v}" for k, v in alice.items())}
    here = (await _send(client, "POST", f"/{relic.id}/device-link", headers=sent)).json()
    assert here["this_computer_only"] is True
    config.site.public_hostname = "istota.example.com"
    public = (await _send(client, "POST", f"/{relic.id}/device-link", headers=sent)).json()
    assert public["this_computer_only"] is False
    assert public["address"].startswith("https://istota.example.com/istota/secret?token=")


async def test_an_install_with_no_web_address_makes_no_link(client, config, relic, monkeypatch):
    monkeypatch.setattr(secret_links, "link_origin", lambda _config: None)
    answer = await _link(client, relic.id, await _login(client))
    assert (answer.status_code, answer.json()["error"]) == (409, "no_address")
    assert _links(config) == []


async def test_no_line_of_the_log_holds_the_link(client, config, relic, caplog):
    caplog.set_level(logging.DEBUG)
    answer = await _link(client, relic.id, await _login(client))
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("istota"))
    assert relic.id in ours
    for secret in (_token(answer), "Words", "words.html"):
        assert secret not in ours
