"""The page behind the one-use link a chat gets for sharing a relic, on the real app, and the message it leads to."""

import logging

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import context, db
from istota.i18n import registry
from istota.relay import requests
from istota.relics import store
from istota.rooms import private_replies
from istota.webui import secret_links
from tests import test_relics_routes as routes
from tests.test_relics_routes import FRAMED, OPENED, ORIGIN, PAGE, _get, _login
from tests.test_relics_share_routes import quiet  # noqa: F401 - the key, the profiles and the limits, for every test

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle

API = "/istota/public/api/relic-share"
NEW = b"<!doctype html><h1>Saved later</h1>"


@pytest.fixture
def room(config):
    with db.get_db(config.db_path) as conn:
        return db.create_web_chat_room(conn, "alice", "Mine").token


@pytest.fixture
def task(config, room):
    """The turn that asked for the link, which has ended by the time anybody taps it."""
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="share it", user_id="alice", source_type="web", conversation_token=room)
        conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
    return task_id


@pytest.fixture
def link(config, relic, room, task):
    return _link(config, relic, room, task)


def _link(config, relic, room, task, *, user="alice", intent="relic_share", **params):
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return secret_links.issue(
            conn, user_id=user, intent=intent, params={"relic_id": relic.id, "digest": relic.digest, "clean": True,
                                                       **params},
            task_id=task, room_token=room, ttl_seconds=900)


async def _look(client, token, cookies=None):
    client.cookies.clear()
    return await client.get(API, params={"token": token}, cookies=cookies)


async def _tap(client, token, cookies=None, *, action="share", version="this", days="30", origin=ORIGIN, csrf=None):
    view = await _look(client, token, cookies)
    session = {**dict(cookies or {}), **dict(view.cookies)}
    client.cookies.clear()
    return await client.post(API, json={"token": token, "action": action, "version": version, "days": days},
                             cookies=session,
                             headers={**origin, "X-CSRF-Token": view.json()["csrf"] if csrf is None else csrf})


def _spent(config, link):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT outcome FROM secret_links WHERE id = ?", (link.id,)).fetchone()[0]


def _shared(config, relic):
    return store.share_of(config.db_path, "alice", relic.id)


def _messages(config):
    with db.get_db(config.db_path) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT room_token, role, body, delivery_reference FROM messages WHERE body LIKE '%/r/%'")]


# --- the page --------------------------------------------------------------------


async def test_opening_it_shows_what_would_be_shared_and_shares_nothing(client, config, relic, link):
    token, made = link
    for _ in range(3):
        view = await _look(client, token)
        assert view.status_code == 200
        shown = view.json()
        assert shown["state"] == "pending" and shown["caution"] is None and shown["expires"]
        key = secret_links.preview_key(made, token)
        assert shown["relic"] == {
            "title": "Words", "preview": f"/istota/relics/preview/{key}/",
            "source": f"/istota/relics/preview/{key}/source", "shared": False,
        }
        assert token not in view.text
    assert _spent(config, made) is None and _shared(config, relic) is None
    # What the two links open, in a browser with no account.
    assert (await _get(client, shown["relic"]["preview"], None, OPENED)).status_code == 200
    assert (await _get(client, shown["relic"]["source"], None, OPENED)).text == PAGE


async def test_the_page_comes_in_the_user_s_language(client, config, relic, link):
    shown = (await _look(client, link[0])).json()
    assert set(shown["strings"]) == set(registry.page_ids("relic_share"))
    lookup = await client.get("/istota/public/api/secret-link", params={"token": link[0]})
    assert (lookup.json()["state"], lookup.json()["intent"]) == ("live", "relic_share")


async def test_a_link_asked_for_among_other_work_says_so(client, config, relic, room, task):
    token, _made = _link(config, relic, room, task, clean=False)
    assert "partway through" in (await _look(client, token)).json()["caution"]


@pytest.mark.parametrize(("version", "days"), [("this", "7"), ("this", "30"), ("later", "none")])
async def test_the_tap_shares_it(client, config, relic, link, version, days):
    token, made = link
    answer = await _tap(client, token, version=version, days=days)
    assert (answer.status_code, answer.json()["state"], answer.json()["sent"]) == (200, "shared", True)
    share = _shared(config, relic)
    assert (share.follows, share.expires_at is None, share.digest) == (version == "later", days == "none", relic.digest)
    assert _spent(config, made) == "shared"
    address = answer.json()["address"]
    assert address == f"https://example.com/r/{store.share_token(config.db_path, share)}"
    path = address.removeprefix("https://example.com")
    assert (await _get(client, path, None, OPENED)).status_code == 200
    # Once.
    again = await _tap(client, token)
    assert (again.status_code, again.json()["state"]) == (400, "dead")
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT created_via FROM relic_shares").fetchone()[0] == "link"


async def test_only_the_version_that_was_shown_can_be_shared(client, config, relic, link):
    token, made = link
    # A crash between the file and the row leaves the row's digest behind.
    (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(NEW)
    assert store.get_for_owner(config.db_path, "alice", relic.id).digest == relic.digest
    assert (await _look(client, token)).json()["state"] == "changed"
    answer = await _tap(client, token)
    assert (answer.status_code, answer.json()["state"]) == (409, "changed")
    assert _shared(config, relic) is None and _spent(config, made) is None
    # Back to what was shown, the link works.
    (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(PAGE.encode())
    assert (await _tap(client, token)).json()["state"] == "shared"


async def test_a_save_between_the_look_and_the_tap_shares_nothing(client, config, relic, link, monkeypatch):
    token, _made = link
    real = store.share

    def saved_first(conn, *args, **kwargs):
        (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(NEW)
        return real(conn, *args, **kwargs)

    monkeypatch.setattr(store, "share", saved_first)
    assert (await _tap(client, token)).json()["state"] == "changed"
    assert _shared(config, relic) is None


async def test_a_relic_shared_already_keeps_its_link(client, config, relic, link, room, task):
    first = (await _tap(client, link[0])).json()["address"]
    token, _made = _link(config, relic, room, task)
    assert (await _look(client, token)).json()["relic"]["shared"] is True
    assert (await _tap(client, token, version="later")).json()["address"] == first
    assert _shared(config, relic).follows


async def test_the_owner_can_put_the_link_away(client, config, relic, link):
    token, made = link
    assert (await _tap(client, token, action="cancel")).json()["state"] == "cancelled"
    assert _spent(config, made) == "cancelled" and _shared(config, relic) is None


@pytest.mark.parametrize("why", ["unknown", "expired", "superseded", "relic gone", "user gone", "other intent", "off"])
async def test_a_dead_link_reads_the_same_whatever_was_behind_it(client, config, relic, link, room, task, why):
    def words(answer):
        return answer.status_code, {k: v for k, v in answer.json().items() if k != "csrf"}

    unknown = words(await _look(client, "x" * 43))
    token, made = link
    with db.get_db(config.db_path) as conn:
        if why == "expired":
            conn.execute("UPDATE secret_links SET expires_at = '2020-01-01 00:00:00.000000'")
        elif why == "superseded":
            secret_links.spend(conn, made.id, "superseded")
    if why == "unknown":
        token = "y" * 43
    elif why == "relic gone":
        store.remove(config.db_path, "alice", relic.id)
    elif why == "user gone":
        config.users.pop("alice")
    elif why == "other intent":
        token, _device = _link(config, relic, room, task, intent="relic_device")
    elif why == "off":
        config.relics.enabled = False
    assert words(await _look(client, token)) == unknown
    answer = await _tap(client, token)
    assert (answer.status_code, answer.json()["state"]) == (400, "dead")
    assert store.share_of(config.db_path, "alice", relic.id) is None


async def test_only_the_page_itself_can_answer(client, config, relic, link):
    token, made = link
    for refused in (
        await _tap(client, token, origin={"origin": "https://evil.example"}),
        await _tap(client, token, origin={"origin": "null"}),
        await _tap(client, token, origin={}),
        await _tap(client, token, csrf="wrong"),
        await _tap(client, token, action="open"),
        await _tap(client, token, version="all"),
        await _tap(client, token, days="365"),
    ):
        assert refused.status_code in (400, 403)
    assert _spent(config, made) is None and _shared(config, relic) is None


async def test_a_browser_signed_in_as_somebody_else_is_told(client, config, relic, link):
    bob = dict(await _login(client, "bob"))
    view = await _look(client, link[0], bob)
    assert (view.status_code, view.json()["state"]) == (403, "other_account")
    assert "Words" not in view.text and "/relics/preview/" not in view.text
    assert (await _tap(client, link[0], bob)).json()["state"] == "other_account"
    assert _shared(config, relic) is None


async def test_a_server_with_no_key_shares_nothing(client, config, relic, link, monkeypatch):
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    answer = await _tap(client, link[0])
    assert (answer.status_code, answer.json()["state"]) == (500, "error")
    assert _spent(config, link[1]) is None and _shared(config, relic) is None


async def test_no_log_line_has_either_link(client, config, relic, link, caplog):
    caplog.set_level(logging.DEBUG)
    address = (await _tap(client, link[0])).json()["address"]
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("istota"))
    assert "relic_share: shared" in ours
    assert link[0] not in ours and address.rsplit("/", 1)[1] not in ours


# --- the message with the address ----------------------------------------------------


async def _drain(config):
    await requests.drain_requests(config)


async def test_the_address_comes_to_the_chat_it_was_asked_in(client, config, relic, link, room):
    address = (await _tap(client, link[0])).json()["address"]
    assert _messages(config) == []
    await _drain(config)
    await _drain(config)
    [message] = _messages(config)
    assert (message["room_token"], message["role"]) == (room, "system")
    assert "“Words”" in message["body"] and address in message["body"]
    # A task reading the room is not given it, on whichever surface the room is.
    assert message["delivery_reference"].startswith(context._RELAY_REFERENCE_PREFIXES)
    # A reply to it hands the address to the agent, which may mail it.
    assert private_replies.is_relic_share_reference(message["delivery_reference"])
    assert address in private_replies.reply_snapshot(message["body"], message["delivery_reference"])
    # Read any other way, by a scheduled job too, it is not there.
    assert "/r/" not in private_replies.text_for_model(message["body"], message["delivery_reference"])


async def test_the_address_of_a_share_that_was_stopped_is_not_sent(client, config, relic, link):
    await _tap(client, link[0])
    store.unshare(config.db_path, "alice", relic.id)
    await _drain(config)
    assert _messages(config) == []
    with db.get_db(config.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 0


async def test_with_no_chat_to_send_it_to_the_page_says_so(client, config, relic, task):
    token, _made = _link(config, relic, "gone", task)
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM rooms")
    answer = await _tap(client, token)
    assert (answer.json()["state"], answer.json()["sent"]) == ("shared", False)
    assert _shared(config, relic) is not None


async def test_a_visitor_s_page_opens_from_the_address(client, config, relic, link):
    address = (await _tap(client, link[0])).json()["address"]
    token = address.rsplit("/", 1)[1]
    inside = await _get(client, f"/r/{store.frame_key(token)}/document", None, FRAMED)
    assert inside.status_code == 200 and "Słowa" in inside.text
