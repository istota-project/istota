"""An allowed device on the real app: what its cookie opens, the manifest and the launch key, and the page that lets it in."""

import json
import logging
from http.cookies import SimpleCookie

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import db, user_profiles
from istota.config import WebConfig
from istota.i18n import registry
from istota.relics import policy, store
from istota.webui import secret_links
from tests import test_relics_routes as routes
from tests.test_relics_devices import allow
from tests.test_relics_routes import (
    FRAMED, OPENED, UNKNOWN, _document, _get, _login, _put, _seen, _url, _view, _viewer,
)

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle

API = "/istota/public/api/relic-device"
LOOKUP = "/istota/public/api/secret-link"
ORIGIN = {"origin": "https://example.com"}
IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605 Version/18.5 Mobile Safari/604.1"


@pytest.fixture(autouse=True)
def profiles(config):
    for user in config.users:
        user_profiles.ensure_profile(config.db_path, user)


def _name(relic_id):
    return f"istota_relic_{relic_id}"


def _allowed(config, relic):
    """The cookie of a browser that was let in, as the browser sends it."""
    return {_name(relic.id): allow(config.db_path, relic)}


def _set(answer, name):
    """The attributes of the cookie ``name`` the answer sets, or None."""
    for line in answer.headers.get_list("set-cookie"):
        jar = SimpleCookie(line)
        if name in jar:
            return jar[name]
    return None


def _key(config, relic, cookies):
    return store.device_for_cookie(config.db_path, relic.id, cookies[_name(relic.id)]).launch_key


async def _manifest(client, relic_id, cookies=None):
    return await _get(client, _url(relic_id, "manifest.webmanifest"), cookies)


# --- what the cookie opens -----------------------------------------------------


async def test_an_allowed_device_opens_the_relic_without_signing_in(client, config, relic):
    device = _allowed(config, relic)
    answer = await _viewer(client, relic.id, device)
    view = _view(answer)
    assert (answer.status_code, view["state"], view["device"]) == (200, "open", True)
    for name, value in policy.viewer_headers("https://example.com", _url(relic.id, "document")).items():
        assert answer.headers.get_list(name) == [value], name
    page = await _document(client, relic.id, device)
    assert page.status_code == 200 and "Słowa" in page.text
    version = await _get(client, _url(relic.id, "version"), device)
    assert version.json() == {"version": relic.digest, "data_version": 0, "device": True}
    assert (await _put(client, relic.id, {"set": {"a": "1"}}, device)).status_code == 200
    assert store.read_data(config.db_path, "alice", relic.id) == {"a": "1"}


async def test_the_cookie_is_the_relic_s_alone(client, config, relic):
    device = _allowed(config, relic)
    held = _set(await _viewer(client, relic.id, device), _name(relic.id))
    assert held.value == device[_name(relic.id)]
    assert held["path"] == f"/istota/relics/{relic.id}/"
    assert held["httponly"] and held["secure"]
    assert held["samesite"].lower() == "lax"
    assert int(held["max-age"]) == 400 * 86400
    assert not held["domain"]
    # Renewed by opening the page, and by nothing the page itself asks for.
    for what in ("document", "version", "manifest.webmanifest"):
        answer = await _get(client, _url(relic.id, what), device, FRAMED)
        assert answer.status_code == 200
        assert _set(answer, _name(relic.id)) is None


async def test_a_plain_http_install_gets_a_cookie_its_browser_keeps(client, config, relic, monkeypatch):
    from istota.webui import app as web

    # What a start on an http address leaves behind.
    monkeypatch.setattr(web, "_https_only", False)
    config.site.hostname = "localhost"
    client.base_url = "http://localhost:8080"
    answer = await _viewer(client, relic.id, _allowed(config, relic))
    assert not _set(answer, _name(relic.id))["secure"]


async def test_it_opens_nothing_else(client, config, relic):
    device = _allowed(config, relic)
    other = store.save(config.db_path, "alice", slug="other", title="Other", source_path="x", content=b"x",
                       max_per_user=50)
    # Under the other relic's name too, and as anything that could pass for a session.
    value = device[_name(relic.id)]
    sent = {**device, _name(other.id): value, "session": value, "istota_session": value}
    refused = await _viewer(client, other.id)
    assert _seen(await _viewer(client, other.id, sent)) == _seen(refused)
    assert (await _document(client, other.id, sent)).status_code == 404
    assert (await _get(client, _url(other.id, "version"), sent)).status_code == 401
    assert (await _put(client, other.id, {"set": {"a": "1"}}, sent)).status_code == 401
    assert (await _manifest(client, other.id, sent)).status_code == 404
    for path in ("/istota/api/me", "/istota/api/chat/rooms", "/istota/api/chat/config", "/istota/api/admin/stats"):
        assert (await _get(client, path, sent)).status_code == 401, path


async def test_a_session_of_another_user_does_not_shut_the_device_out(client, config, relic):
    bob = await _login(client, "bob")
    cookies = {**dict(bob), **_allowed(config, relic)}
    assert _view(await _viewer(client, relic.id, cookies))["device"] is True
    assert (await _document(client, relic.id, cookies)).status_code == 200


@pytest.mark.parametrize("headers", [{}, {"origin": "null"}, {"origin": "https://evil.example"}])
async def test_a_device_s_write_keeps_the_origin_check(client, config, relic, headers):
    device = _allowed(config, relic)
    assert (await _put(client, relic.id, {"set": {"a": "1"}}, device, headers)).status_code == 403
    assert store.read_data(config.db_path, "alice", relic.id) == {}


async def _asked(client, relic_id, cookies=None, key=""):
    """Every way in, as one comparable value; what names the id that was asked for is made equal."""
    answers = [
        await _get(client, f"/istota/relics/{relic_id}/{key}", cookies, OPENED),
        await _document(client, relic_id, cookies),
        await _get(client, _url(relic_id, "version"), cookies),
        await _put(client, relic_id, {"set": {"a": "1"}}, cookies),
        await _manifest(client, relic_id, cookies),
    ]
    assert [a.status_code for a in answers] == [404, 404, 401, 401, 404]
    return json.dumps([_seen(a) for a in answers], default=repr).replace(relic_id, "ID"), answers


@pytest.mark.parametrize("ended", ["removed", "signed out everywhere", "relic removed", "too old", "user gone", "off"])
async def test_a_device_that_ended_is_refused_everywhere_at_once(client, config, relic, ended):
    device = _allowed(config, relic)
    key = _key(config, relic, device)
    assert (await _viewer(client, relic.id, device)).status_code == 200
    nobody, _answers = await _asked(client, UNKNOWN)
    if ended == "removed":
        [held] = store.list_devices(config.db_path, "alice", relic.id)
        store.remove_device(config.db_path, "alice", relic.id, held.id)
    elif ended == "signed out everywhere":
        from istota.webui import auth

        with db.get_db(config.db_path) as conn:
            auth.retire_sessions_in(conn, "alice")
    elif ended == "relic removed":
        store.remove(config.db_path, "alice", relic.id)
    elif ended == "too old":
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE relic_devices SET last_used_at = datetime('now', '-401 days')")
    elif ended == "user gone":
        config.users.pop("alice")
    else:
        config.relics.enabled = False
    for cookies, query in ((device, ""), (None, f"?k={key}"), (device, f"?k={key}")):
        refused, answers = await _asked(client, relic.id, cookies, query)
        assert refused == nobody
        assert not any(_set(a, _name(relic.id)) for a in answers)


# --- the manifest and the launch key --------------------------------------------


async def test_the_manifest_names_the_key_to_the_device_alone(client, config, relic):
    device = _allowed(config, relic)
    page = (await _viewer(client, relic.id, device)).text
    # Without `use-credentials` the browser asks for it with no cookie and is refused.
    assert (f'<link rel="manifest" href="{_url(relic.id, "manifest.webmanifest")}" crossorigin="use-credentials">'
            in page)
    answer = await _manifest(client, relic.id, device)
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("application/manifest+json")
    assert answer.headers["cache-control"] == "private, no-store"
    home, key = _url(relic.id, ""), _key(config, relic, device)
    manifest = answer.json()
    assert manifest.pop("icons")
    assert manifest == {
        "name": "Words", "short_name": "Words", "display": "standalone", "id": home, "scope": home,
        "start_url": f"{home}?k={key}",
    }
    # The key is in the manifest and in no page.
    assert key not in page
    owner = await _manifest(client, relic.id, await _login(client))
    assert owner.json()["start_url"] == home
    for cookies in (None, await _login(client, "bob")):
        assert _seen(await _manifest(client, relic.id, cookies)) == _seen(await _manifest(client, UNKNOWN))


def test_every_icon_the_manifest_names_is_in_the_build():
    from pathlib import Path

    from istota.relics.routes import _ICONS

    static = Path(__file__).resolve().parents[1] / "web" / "static"
    assert all((static / icon["src"].removeprefix("/istota/")).is_file() for icon in _ICONS)


async def test_an_icon_with_no_cookie_trades_the_key_for_one(client, config, relic):
    """iOS may give an icon a storage of its own: only the address is carried over."""
    key = _key(config, relic, _allowed(config, relic))
    assert (await _viewer(client, relic.id)).status_code == 404
    launched = await _get(client, f"/istota/relics/{relic.id}/?k={key}", None, OPENED)
    assert launched.status_code == 200 and _view(launched)["device"] is True
    assert key not in launched.text
    held = _set(launched, _name(relic.id))
    assert held["path"] == f"/istota/relics/{relic.id}/" and held["httponly"] and held["secure"]
    own = {_name(relic.id): held.value}
    # From then on by the cookie, with the same key for the icon made from here.
    assert _view(await _viewer(client, relic.id, own))["state"] == "open"
    assert (await _document(client, relic.id, own)).status_code == 200
    assert (await _manifest(client, relic.id, own)).json()["start_url"].endswith(f"?k={key}")
    # One row for both of them, so one Remove shuts both out.
    assert len(store.list_devices(config.db_path, "alice", relic.id)) == 1


async def test_a_launch_with_a_cookie_that_works_keeps_it(client, config, relic):
    device = _allowed(config, relic)
    other = _key(config, relic, _allowed(config, relic))
    answer = await _get(client, f"/istota/relics/{relic.id}/?k={other}", device, OPENED)
    assert _set(answer, _name(relic.id)).value == device[_name(relic.id)]
    stale = {_name(relic.id): "not a device"}
    answer = await _get(client, f"/istota/relics/{relic.id}/?k={other}", stale, OPENED)
    assert _view(answer)["state"] == "open" and _set(answer, _name(relic.id)).value == other


async def test_a_signed_in_owner_s_icon_keeps_its_own_way_in(client, config, relic):
    """The session ends one day, and the icon must still open."""
    key = _key(config, relic, _allowed(config, relic))
    answer = await _get(client, f"/istota/relics/{relic.id}/?k={key}", await _login(client), OPENED)
    assert _set(answer, _name(relic.id)).value == key


async def test_the_key_works_on_the_page_and_nowhere_else(client, config, relic):
    key = _key(config, relic, _allowed(config, relic))
    assert (await _get(client, _url(relic.id, f"document?k={key}"), None, FRAMED)).status_code == 404
    assert (await _get(client, _url(relic.id, f"version?k={key}"))).status_code == 401
    assert (await _get(client, _url(relic.id, f"manifest.webmanifest?k={key}"))).status_code == 404
    other = store.save(config.db_path, "alice", slug="other", title="Other", source_path="x", content=b"x",
                       max_per_user=50)
    refused = await _get(client, f"/istota/relics/{other.id}/?k={key}", None, OPENED)
    assert _seen(refused) == _seen(await _viewer(client, other.id))
    assert key not in refused.text


async def test_no_log_line_has_a_key_or_a_cookie(client, config, relic, caplog):
    caplog.set_level(logging.DEBUG)
    device = _allowed(config, relic)
    key, value = _key(config, relic, device), device[_name(relic.id)]
    await _get(client, f"/istota/relics/{relic.id}/?k={key}", None, OPENED)
    store.delete_files(config.db_path, relic.id)
    await _viewer(client, relic.id, device)
    await _document(client, relic.id, device)
    text = "\n".join(record.getMessage() for record in caplog.records if record.name.startswith("istota"))
    assert "file_missing" in text
    assert key not in text and value not in text


# --- the page that lets a browser in ----------------------------------------------


def _link(config, relic, *, user="alice", ttl=900, **params):
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return secret_links.issue(conn, user_id=user, intent="relic_device",
                                  params={"relic_id": relic.id, "clean": True, **params}, task_id=7,
                                  room_token="room-abc", ttl_seconds=ttl)


async def _open(client, token, cookies=None):
    """The page's own two reads: what the link is, and its view."""
    client.cookies.clear()
    lookup = await client.get(LOOKUP, params={"token": token}, cookies=cookies)
    view = await client.get(API, params={"token": token}, cookies=cookies)
    return lookup, view


async def _tap(client, token, cookies=None, *, action="allow", origin=ORIGIN, csrf=None, agent=IPHONE):
    client.cookies.clear()
    view = await client.get(API, params={"token": token}, cookies=cookies)
    session = {**dict(cookies or {}), **dict(view.cookies)}
    client.cookies.clear()
    return await client.post(
        API, json={"token": token, "action": action}, cookies=session,
        headers={**origin, "X-CSRF-Token": view.json()["csrf"] if csrf is None else csrf, "user-agent": agent})


def _state(config, link):
    with db.get_db(config.db_path) as conn:
        return tuple(conn.execute("SELECT used_at, outcome FROM secret_links WHERE id = ?", (link.id,)).fetchone())


async def test_opening_the_link_shows_the_page_and_spends_nothing(client, config, relic):
    token, link = _link(config, relic)
    for _ in range(3):
        lookup, view = await _open(client, token)
        assert (lookup.status_code, lookup.json()["state"], lookup.json()["intent"]) == (200, "live", "relic_device")
        shown = view.json()
        assert (view.status_code, shown["state"]) == (200, "pending")
        assert shown["relic"] == {"title": "Words", "address": _url(relic.id, "")}
        assert shown["expires"] and shown["caution"] is None
        assert shown["csrf"] and shown["bot_name"] == config.bot_name
    assert _state(config, link) == (None, None)
    assert store.list_devices(config.db_path, "alice", relic.id) == []
    # The bare address a chat app fetches is the app's own document, whatever the token.
    client.cookies.clear()
    await client.get("/istota/secret", params={"token": token})
    assert _state(config, link) == (None, None)


async def test_a_link_asked_for_among_other_work_says_so(client, config, relic):
    token, _link_ = _link(config, relic, clean=False)
    assert "partway through" in (await _open(client, token))[1].json()["caution"]


async def test_the_tap_lets_this_browser_in(client, config, relic):
    token, link = _link(config, relic)
    answer = await _tap(client, token)
    assert (answer.status_code, answer.json()["state"]) == (200, "redirect")
    assert answer.json()["redirect"] == _url(relic.id, "")
    held = _set(answer, _name(relic.id))
    assert held["path"] == _url(relic.id, "") and held["httponly"] and held["secure"]
    assert held["samesite"].lower() == "lax" and int(held["max-age"]) == 400 * 86400
    assert held.value not in answer.text
    [device] = store.list_devices(config.db_path, "alice", relic.id)
    assert device.label == "Safari on iPhone"
    assert _state(config, link)[1] == "allowed"
    assert _view(await _viewer(client, relic.id, {_name(relic.id): held.value}))["device"] is True


async def test_a_second_tap_lets_nobody_in(client, config, relic):
    token, _ = _link(config, relic)
    await _tap(client, token)
    again = await _tap(client, token)
    assert (again.status_code, again.json()["state"]) == (400, "used")
    assert _set(again, _name(relic.id)) is None
    assert len(store.list_devices(config.db_path, "alice", relic.id)) == 1


async def test_a_used_link_says_so_and_where_the_page_is(client, config, relic):
    """In the browser that was let in the page goes on to the relic, and only that browser can tell."""
    token, link = _link(config, relic)
    await _tap(client, token)
    lookup, view = await _open(client, token)
    assert (lookup.json()["state"], lookup.json()["intent"]) == ("live", "relic_device")
    shown = view.json()
    assert shown["state"] == "used"
    assert shown["relic"] == {"address": _url(relic.id, "")}
    # Past its expiry, or with the relic gone, it is a link like any other.
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE secret_links SET expires_at = '2020-01-01 00:00:00.000000' WHERE id = ?", (link.id,))
    dead = [a.json()["state"] for a in await _open(client, token)]
    assert dead == ["dead", "dead"]


@pytest.mark.parametrize("why", ["unknown", "expired", "cancelled", "superseded", "relic gone", "user gone", "other intent"])
async def test_a_dead_link_reads_the_same_whatever_was_behind_it(client, config, relic, why):
    unknown = [_words(a) for a in await _open(client, "x" * 43)]
    token, link = _link(config, relic)
    if why == "unknown":
        token = "y" * 43
    elif why in ("cancelled", "superseded"):
        with db.get_db(config.db_path) as conn:
            secret_links.spend(conn, link.id, why)
    elif why == "expired":
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at = '2020-01-01 00:00:00.000000'")
    elif why == "relic gone":
        store.remove(config.db_path, "alice", relic.id)
    elif why == "user gone":
        config.users.pop("alice")
    elif why == "other intent":
        with db.get_db(config.db_path) as conn:
            token, link = secret_links.issue(conn, user_id="alice", intent="credential", params={"name": "x"},
                                             task_id=7, room_token="r", ttl_seconds=900)
    assert _words((await _open(client, token))[1]) == unknown[1]
    answer = await _tap(client, token)
    assert (answer.status_code, answer.json()["state"]) == (400, "dead")
    assert store.list_devices(config.db_path, "alice", relic.id) == []


def _words(answer):
    return answer.status_code, {k: v for k, v in answer.json().items() if k != "csrf"}


async def test_the_owner_can_put_the_link_away(client, config, relic):
    token, link = _link(config, relic)
    answer = await _tap(client, token, action="cancel")
    assert (answer.status_code, answer.json()["state"]) == (200, "cancelled")
    assert _state(config, link)[1] == "cancelled"
    assert store.list_devices(config.db_path, "alice", relic.id) == []


async def test_only_the_page_itself_can_answer(client, config, relic):
    token, link = _link(config, relic)
    for refused in (
        await _tap(client, token, origin={"origin": "https://evil.example"}),
        await _tap(client, token, origin={}),
        await _tap(client, token, csrf="wrong"),
        await _tap(client, token, action="open"),
    ):
        assert refused.status_code in (400, 403)
        assert _set(refused, _name(relic.id)) is None
    client.cookies.clear()
    form = await client.post(API, data={"token": token, "action": "allow"}, headers=ORIGIN)
    assert form.status_code in (400, 403, 415)
    assert _state(config, link) == (None, None)


async def test_a_browser_signed_in_as_somebody_else_is_told(client, config, relic):
    bob = dict(await _login(client, "bob"))
    token, link = _link(config, relic)
    view = (await _open(client, token, bob))[1]
    assert (view.status_code, view.json()["state"]) == (403, "other_account")
    assert "Words" not in view.text
    assert (await _tap(client, token, bob)).json()["state"] == "other_account"
    assert _state(config, link) == (None, None)


async def test_the_eleventh_device_is_refused_and_the_link_kept(client, config, relic):
    for _ in range(store.MAX_DEVICES):
        allow(config.db_path, relic)
    token, link = _link(config, relic)
    answer = await _tap(client, token)
    assert (answer.status_code, answer.json()["state"]) == (409, "too_many")
    assert _state(config, link) == (None, None)
    assert len(store.list_devices(config.db_path, "alice", relic.id)) == store.MAX_DEVICES


async def test_switched_off_no_link_opens(client, config, relic):
    token, _ = _link(config, relic)
    config.relics.enabled = False
    assert (await _open(client, token))[1].json()["state"] == "dead"
    assert (await _tap(client, token)).json()["state"] == "dead"


async def test_the_page_comes_in_the_user_s_language(client, config, relic):
    token, _ = _link(config, relic)
    shown = (await _open(client, token))[1].json()
    assert shown["lang"] == "en"
    assert set(shown["strings"]) == set(registry.page_ids("relic_device"))
    assert "page.relic_device.heading" in shown["strings"]


async def test_without_sign_in_the_link_still_lets_a_browser_in(client, config, relic):
    config.users.pop("bob")
    config.web = WebConfig(enabled=True, auth=["none"], port=8766)
    client.base_url = "http://127.0.0.1:8766"
    token, _ = _link(config, relic)
    answer = await _tap(client, token, origin={"origin": "http://127.0.0.1:8766"})
    assert answer.json()["state"] == "redirect"
