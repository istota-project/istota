"""The Relics page's own routes on the real app: the list, removing a relic or a device, and the link for a new one."""

import json
import logging
import sqlite3
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import db, user_profiles
from istota.config import UserConfig
from istota.relics import audience, store
from istota.webui import auth, secret_links
from tests import test_relics_routes as routes
from tests.test_relics_devices import allow
from tests.test_relics_routes import UNKNOWN, _get, _login, _seen, _viewer

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle
members = routes.members

API = "/istota/api/relics"
ORIGIN = {"origin": "https://example.com"}


@pytest.fixture(autouse=True)
def profiles(config):
    for user, held in config.users.items():
        user_profiles.ensure_profile(config.db_path, user, display_name=held.display_name)


def _choices(digest, version="this", days=30, *, link=True, users=(), groups=(), entries="apart"):
    return {"digest": digest, "version": version, "days": days, "link": link, "users": list(users),
            "groups": list(groups), "entries": entries}


async def _send(client, method, path, cookies=None, headers=ORIGIN, json=None):
    client.cookies.clear()
    if json is None and method == "POST" and path.endswith("/share"):
        json = _choices("0" * 64)
    return await client.request(method, f"{API}{path}", cookies=cookies, headers=headers, follow_redirects=False,
                                json=json)


def _save(config, user, slug):
    return store.save(config.db_path, user, slug=slug, title=slug.title(), source_path=f"{slug}.html",
                      content=b"<!doctype html>", max_per_user=50)


def _links(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM secret_links ORDER BY id")]


def _writes(relic_id, device_id):
    return [("DELETE", f"/{relic_id}"), ("DELETE", f"/{relic_id}/devices/{device_id}"),
            ("POST", f"/{relic_id}/device-link"), ("POST", f"/{relic_id}/share"), ("DELETE", f"/{relic_id}/share")]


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
        "share": None,
    }], "shared_with_you": []}


async def test_the_list_has_what_others_shared_as_they_are_served_it(client, config, relic, members):
    """The version that was shared: nothing says that there is a newer one, or what its owner's agent calls it."""
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        made, _token = store.share(conn, config.db_path, "alice", relic.id, digest=relic.digest, follows=False,
                                   days=None, via="web", readers=[store.Reader("user", "bob")], by_link=True,
                                   together=False)
    store.save(config.db_path, "alice", slug="words", title="Surprise", source_path="words.html",
               content=b"<!doctype html>new", max_per_user=50)
    answer = await _get(client, API, await _login(client, "bob"))
    assert answer.json() == {"max_devices": 10, "relics": [], "shared_with_you": [{
        "id": relic.id, "title": "Words", "address": f"/istota/relics/{relic.id}/",
        "owner": {"user_id": "alice", "display_name": config.users["alice"].display_name or "alice"},
        "expires_at": None,
    }]}
    assert (await _get(client, API, await _login(client))).json()["shared_with_you"] == []
    store.unshare(config.db_path, "alice", relic.id)
    assert (await _get(client, API, await _login(client, "bob"))).json()["shared_with_you"] == []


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


# --- sharing -------------------------------------------------------------------


@pytest.fixture
def key(monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)


async def _state(client, relic_id, cookies):
    return await _get(client, f"{API}/{relic_id}/share", cookies)


async def _share(client, relic_id, cookies, *choices, **audience):
    return await _send(client, "POST", f"/{relic_id}/share", cookies, json=_choices(*choices, **audience))


async def test_sharing_gives_an_address_that_opens(client, config, relic, key):
    alice = await _login(client)
    before = await _state(client, relic.id, alice)
    assert before.headers["cache-control"] == "no-store"
    assert before.json() == {
        "digest": relic.digest, "share": None, "this_computer_only": False,
        "page_address": f"https://example.com/istota/relics/{relic.id}/",
        "options": {"users": [{"id": "bob", "label": "Bob"}], "groups": []},
    }
    made = await _share(client, relic.id, alice, relic.digest)
    assert made.status_code == 200 and made.json() == (await _state(client, relic.id, alice)).json()
    share = made.json()["share"]
    address = share.pop("address")
    assert address.startswith("https://example.com/r/")
    assert share.pop("expires_at") > share.pop("shared_at")
    assert share == {"follows": False, "older": False, "missing": False, "digest": relic.digest,
                     "by_link": True, "together": False, "readers": []}
    assert (await _get(client, address.removeprefix("https://example.com"), None, routes.OPENED)).status_code == 200


async def test_the_list_says_it_is_shared_and_not_where(client, config, relic, key):
    alice = await _login(client)
    address = (await _share(client, relic.id, alice, relic.digest, "later", None)).json()["share"]["address"]
    answer = await _get(client, API, alice)
    share = answer.json()["relics"][0]["share"]
    assert (share["follows"], share["older"], share["expires_at"]) == (True, False, None)
    assert address.rsplit("/", 1)[1] not in answer.text and "/r/" not in answer.text


async def test_the_shared_version_is_older_after_a_save_and_sharing_again_keeps_the_link(client, config, relic, key):
    alice = await _login(client)
    address = (await _share(client, relic.id, alice, relic.digest)).json()["share"]["address"]
    saved = store.save(config.db_path, "alice", slug="words", title="Words", source_path="words.html",
                       content=b"<!doctype html><h1>New</h1>", max_per_user=50)
    assert (await _get(client, API, alice)).json()["relics"][0]["share"]["older"] is True
    state = (await _state(client, relic.id, alice)).json()
    assert state["share"]["older"] is True and state["digest"] == saved.digest
    again = (await _share(client, relic.id, alice, saved.digest)).json()["share"]
    assert (again["address"], again["older"]) == (address, False)


async def test_a_page_saved_since_is_not_shared_unseen(client, config, relic, key):
    alice = await _login(client)
    # The row can be behind the file after a crash, so the file is what counts.
    (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(b"<p>new</p>")
    answer = await _share(client, relic.id, alice, relic.digest)
    assert (answer.status_code, answer.json()["error"]) == (409, "changed")
    state = (await _state(client, relic.id, alice)).json()
    assert state["share"] is None and state["digest"] != relic.digest
    assert (await _share(client, relic.id, alice, state["digest"])).status_code == 200


async def test_stopping_ends_the_link(client, config, relic, key):
    alice = await _login(client)
    address = (await _share(client, relic.id, alice, relic.digest)).json()["share"]["address"]
    assert (await _send(client, "DELETE", f"/{relic.id}/share", alice)).status_code == 204
    assert (await _get(client, address.removeprefix("https://example.com"), None, routes.OPENED)).status_code == 404
    assert (await _state(client, relic.id, alice)).json()["share"] is None
    assert (await _send(client, "DELETE", f"/{relic.id}/share", alice)).status_code == 404


GOOD = _choices("x")


@pytest.mark.parametrize("body", [
    {}, [], {"digest": "x"}, GOOD | {"user": "bob"},
    # What a page from before the upgrade sends, and each field left out by itself.
    {"digest": "x", "version": "this", "days": 30}, *({k: v for k, v in GOOD.items() if k != name} for name in GOOD),
    GOOD | {"version": "all"}, GOOD | {"version": ["this"]}, GOOD | {"digest": 5},
    GOOD | {"days": 31}, GOOD | {"days": True}, GOOD | {"days": "30"},
    GOOD | {"link": 1}, GOOD | {"link": None}, GOOD | {"entries": "shared"}, GOOD | {"entries": ["apart"]},
    GOOD | {"users": "bob"}, GOOD | {"users": [5]}, GOOD | {"groups": {"family": True}}, GOOD | {"groups": [None]},
    GOOD | {"digest": "x" * 20_000},
])
async def test_only_the_offered_choices_are_taken(client, config, relic, key, body):
    answer = await _send(client, "POST", f"/{relic.id}/share", await _login(client), json=body)
    assert (answer.status_code, answer.json()["error"]) == (400, "bad_request")
    assert store.share_of(config.db_path, "alice", relic.id) is None


async def test_the_share_and_the_source_are_the_owner_s_alone(client, config, relic, key):
    alice, bob = await _login(client), await _login(client, "bob")
    await _share(client, relic.id, alice, relic.digest)
    device = {f"istota_relic_{relic.id}": allow(config.db_path, relic)}
    for what in ("share", "source"):
        assert (await _get(client, f"{API}/{relic.id}/{what}", alice)).status_code == 200
        for cookies in (None, device):
            assert (await _get(client, f"{API}/{relic.id}/{what}", cookies)).status_code == 401
        theirs = await _get(client, f"{API}/{relic.id}/{what}", bob)
        assert theirs.status_code == 404
        assert _seen(theirs) == _seen(await _get(client, f"{API}/{UNKNOWN}/{what}", bob))
    config.relics.enabled = False
    for what in ("share", "source"):
        assert (await _get(client, f"{API}/{relic.id}/{what}", alice)).status_code == 404


async def test_the_source_is_text(client, config, relic):
    answer = await _get(client, f"{API}/{relic.id}/source", await _login(client))
    assert answer.text == routes.PAGE
    assert answer.headers["content-type"] == "text/plain; charset=utf-8"
    assert "default-src 'none'" in answer.headers["content-security-policy"]
    assert answer.headers["x-content-type-options"] == "nosniff"


async def test_a_server_that_cannot_keep_or_show_a_link_shares_nothing(client, config, relic, monkeypatch):
    alice = await _login(client)
    monkeypatch.delenv("ISTOTA_SECRET_KEY", raising=False)
    answer = await _share(client, relic.id, alice, relic.digest)
    assert (answer.status_code, answer.json()["error"]) == (409, "no_key")
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    monkeypatch.setattr(secret_links, "link_origin", lambda _config: None)
    answer = await _share(client, relic.id, alice, relic.digest)
    assert (answer.status_code, answer.json()["error"]) == (409, "no_address")
    assert store.share_of(config.db_path, "alice", relic.id) is None


async def test_no_line_of_the_log_holds_the_address(client, config, relic, key, caplog):
    caplog.set_level(logging.DEBUG)
    answer = await _share(client, relic.id, await _login(client), relic.digest)
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("istota"))
    assert relic.id in ours and answer.json()["share"]["address"].rsplit("/", 1)[1] not in ours


# --- sharing with people and groups ---------------------------------------------


def _group(config, group_id, *who, name="", created_by="alice"):
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, group_id, kind="group", display_name=name, created_by=created_by)
        for user in who:
            db.add_group_member(conn, group_id, user, added_by=created_by)


def _leave(config, group_id, user):
    with db.get_db(config.db_path) as conn:
        assert db.end_group_membership(conn, group_id, user, ended_by="alice")


def _disable(config, user):
    if user not in config.users:
        config.users[user] = UserConfig(display_name=user.title())
        user_profiles.ensure_profile(config.db_path, user, display_name=user.title())
    auth.upsert_identity(config.db_path, user, f"{user}@example.com")
    auth.set_disabled(config.db_path, user, True)


def _readers(config, relic):
    share = store.share_of(config.db_path, "alice", relic.id)
    return share and {(reader.kind, reader.name) for reader in share.readers}


async def test_the_picker_offers_enabled_members_and_the_owner_s_live_groups(client, config, relic, members):
    _disable(config, "dave")
    config.users["erin"] = UserConfig()
    _group(config, "old", "alice", "bob")
    _group(config, "theirs", "bob", created_by="bob", name="Theirs")
    _group(config, "left", "alice", "bob")
    _leave(config, "left", "alice")
    _group(config, "unnamed", "alice")
    with db.get_db(config.db_path) as conn:
        assert db.archive_group(conn, "old")
    options = (await _state(client, relic.id, await _login(client))).json()["options"]
    assert options == {
        "users": [{"id": "bob", "label": "Bob"}, {"id": "carol", "label": "Carol"}, {"id": "erin", "label": "erin"}],
        "groups": [{"id": "family", "label": "Family"}, {"id": "unnamed", "label": "unnamed"}],
    }


async def test_an_install_with_one_member_offers_nobody(client, config, relic, members):
    """All users is a group there too, and sharing with it would reach nobody."""
    for user in ("bob", "carol"):
        _disable(config, user)
    assert (await _state(client, relic.id, await _login(client))).json()["options"] == {"users": [], "groups": []}


async def test_sharing_with_people_and_a_group_makes_no_link(client, config, relic, members, monkeypatch):
    # Neither is needed without a link.
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    alice = await _login(client)
    made = await _share(client, relic.id, alice, relic.digest, link=False, users=["carol"], groups=["family"])
    assert made.status_code == 200
    share = made.json()["share"]
    assert (share["by_link"], share["address"], share["together"]) == (False, None, False)
    assert share["readers"] == [
        {"kind": "user", "id": "carol", "label": "Carol", "state": "ok"},
        {"kind": "group", "id": "family", "label": "Family", "state": "ok"},
    ]
    [listed] = (await _get(client, API, alice)).json()["relics"]
    assert listed["share"]["readers"] == share["readers"] and listed["share"]["by_link"] is False
    for reader in ("bob", "carol"):
        page = made.json()["page_address"].removeprefix("https://example.com")
        assert (await _get(client, page, await _login(client, reader), routes.OPENED)).status_code == 200


async def test_people_need_no_address_of_the_server_and_a_link_does(client, config, relic, members, monkeypatch):
    monkeypatch.setattr(secret_links, "link_origin", lambda _config: None)
    alice = await _login(client)
    refused = await _share(client, relic.id, alice, relic.digest, users=["bob"])
    assert (refused.status_code, refused.json()["error"]) == (409, "no_address")
    made = await _share(client, relic.id, alice, relic.digest, link=False, users=["bob"])
    assert made.status_code == 200 and made.json()["page_address"] is None


async def test_each_share_sends_the_whole_audience(client, config, relic, members):
    alice = await _login(client)
    await _share(client, relic.id, alice, relic.digest, users=["bob"], groups=["family"])
    share = (await _share(client, relic.id, alice, relic.digest, link=False, users=["carol"])).json()["share"]
    assert (share["by_link"], [reader["id"] for reader in share["readers"]]) == (False, ["carol"])


@pytest.mark.parametrize("audience", [
    {"users": ["nobody"]}, {"users": ["alice"]}, {"users": ["family"]}, {"users": ["dave"]}, {"users": ["Bob"]},
    {"groups": ["theirs"]}, {"groups": ["bob"]}, {"groups": ["old"]}, {"groups": [""]},
])
async def test_somebody_who_was_not_offered_is_refused(client, config, relic, members, audience):
    _disable(config, "dave")
    _group(config, "theirs", "bob", created_by="bob")
    _group(config, "old", "alice", "bob")
    with db.get_db(config.db_path) as conn:
        assert db.archive_group(conn, "old")
    alice = await _login(client)
    # A good entry beside it does not carry it in.
    asked = {"users": ["bob", *audience.get("users", ())], "groups": audience.get("groups", ())}
    answer = await _share(client, relic.id, alice, relic.digest, **asked)
    assert (answer.status_code, answer.json()["error"]) == (409, "unknown_reader")
    assert store.share_of(config.db_path, "alice", relic.id) is None


async def test_an_entry_that_lets_nobody_in_is_marked_and_may_stay_or_go(client, config, relic, members):
    for group in ("old", "left"):
        _group(config, group, "alice", "bob", name=group.title())
    alice = await _login(client)
    everybody = {"users": ["bob", "carol"], "groups": ["family", "left", "old"], "link": False}
    assert (await _share(client, relic.id, alice, relic.digest, **everybody)).status_code == 200
    _disable(config, "bob")
    _leave(config, "left", "alice")
    with db.get_db(config.db_path) as conn:
        assert db.archive_group(conn, "old")
    state = (await _state(client, relic.id, alice)).json()
    assert {(r["id"], r["label"], r["state"]) for r in state["share"]["readers"]} == {
        ("bob", "Bob", "disabled"), ("carol", "Carol", "ok"), ("family", "Family", "ok"), ("left", "Left", "left"),
        ("old", "Old", "archived"),
    }
    assert [user["id"] for user in state["options"]["users"]] == ["carol"]
    assert [group["id"] for group in state["options"]["groups"]] == ["family"]
    fewer = {"users": ["bob"], "groups": ["left", "old"], "link": False}
    assert (await _share(client, relic.id, alice, relic.digest, **fewer)).status_code == 200
    assert _readers(config, relic) == {("user", "bob"), ("group", "left"), ("group", "old")}
    # Taken out, it is somebody who is not offered, like any other.
    assert (await _share(client, relic.id, alice, relic.digest, link=False, users=["carol"])).status_code == 200
    again = await _share(client, relic.id, alice, relic.digest, link=False, users=["bob", "carol"])
    assert again.json()["error"] == "unknown_reader"


async def test_nobody_at_all_and_too_many_are_refused(client, config, relic, members):
    alice = await _login(client)
    nobody = await _share(client, relic.id, alice, relic.digest, link=False)
    assert (nobody.status_code, nobody.json()["error"]) == (409, "no_audience")
    many = [f"m{i}" for i in range(store.MAX_READERS + 1)]
    config.users.update({user: UserConfig() for user in many})
    crowd = await _share(client, relic.id, alice, relic.digest, link=False, users=many)
    assert (crowd.status_code, crowd.json()["error"]) == (409, "too_many_readers")
    assert store.share_of(config.db_path, "alice", relic.id) is None
    assert (await _share(client, relic.id, alice, relic.digest, link=False, users=many[1:])).status_code == 200


async def test_a_change_of_audience_keeps_the_version_that_was_shared(client, config, relic, members):
    alice = await _login(client)
    await _share(client, relic.id, alice, relic.digest, link=False, users=["bob"])
    saved = routes._save_later(config)
    served = (await _state(client, relic.id, alice)).json()["share"]["digest"]
    assert served == relic.digest != saved.digest
    kept = (await _share(client, relic.id, alice, served, link=False, users=["bob", "carol"])).json()["share"]
    assert (kept["digest"], kept["older"], len(kept["readers"])) == (relic.digest, True, 2)
    moved = (await _share(client, relic.id, alice, saved.digest, link=False, users=["bob"])).json()["share"]
    assert (moved["digest"], moved["older"]) == (saved.digest, False)


async def test_whether_the_entries_are_shared_is_kept_as_it_was_asked(client, config, relic, members):
    alice = await _login(client)
    for entries, together in (("together", True), ("apart", False)):
        made = await _share(client, relic.id, alice, relic.digest, link=False, users=["bob"], entries=entries)
        assert made.json()["share"]["together"] is together


async def test_a_member_named_in_a_share_has_no_say_over_it(client, config, relic, members):
    await _share(client, relic.id, await _login(client), relic.digest, link=False, users=["carol"])
    carol = await _login(client, "carol")
    assert (await _state(client, relic.id, carol)).status_code == 404
    # Asked before the audience, which would say another thing of the same relic.
    for named in ("bob", "nobody"):
        assert (await _share(client, relic.id, carol, relic.digest, users=[named])).status_code == 404
    assert (await _send(client, "DELETE", f"/{relic.id}/share", carol)).status_code == 404
    assert _readers(config, relic) == {("user", "carol")}


async def test_a_membership_that_cannot_be_read_shares_nothing(client, config, relic, members, monkeypatch):
    alice = await _login(client)
    monkeypatch.setattr(audience, "list_user_groups", _raise)
    with pytest.raises(sqlite3.OperationalError):
        await _share(client, relic.id, alice, relic.digest, link=False, groups=["family"])
    assert store.share_of(config.db_path, "alice", relic.id) is None


def _raise(*_args):
    raise sqlite3.OperationalError("disk I/O error")


async def test_the_log_counts_the_audience_and_names_nobody(client, config, relic, members, caplog):
    caplog.set_level(logging.DEBUG)
    await _share(client, relic.id, await _login(client), relic.digest, link=False, users=["carol"], groups=["family"])
    [line] = [r.getMessage() for r in caplog.records if r.name == "istota.relics.owner_routes"]
    assert line == f"relic {relic.id}: shared in Files with 1 people, 1 groups and no link"
