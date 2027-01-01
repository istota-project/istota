"""The page behind the one-use link a chat gets for sharing a relic, on the real app, and the message it leads to."""

import json
import logging

import pytest

from tests.test_web_app import _needs_web_deps

pytestmark = _needs_web_deps

from istota import context, db, user_profiles
from istota.i18n import registry
from istota.relay import requests
from istota.relics import store
from istota.rooms import private_replies
from istota.webui import secret_links
from tests import test_relics_routes as routes
from tests.support.share_attempt import refuse_released, released
from tests.test_relics_routes import FRAMED, OPENED, ORIGIN, PAGE, _get, _login
from tests.test_relics_readers import disable, leave
from tests.test_relics_shares import share
from tests.test_relics_share_routes import quiet  # noqa: F401 - the key, the profiles and the limits, for every test

config, relic, client, bundle = routes.config, routes.relic, routes.client, routes.bundle
members = routes.members

BOB, CAROL, FAMILY = store.Reader("user", "bob"), store.Reader("user", "carol"), store.Reader("group", "family")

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
            "with": [], "has": [], "has_link": False, "together": False,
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


# --- a link that names people --------------------------------------------------------


def _call(config, user, name):
    config.users[user].display_name = name
    user_profiles.update_profile(config.db_path, user, display_name=name)


def _named(*readers):
    return [[reader.kind, reader.name] for reader in readers]


def _before(config, relic, *readers, by_link=False, together=False, days=7):
    return share(config.db_path, relic, content=PAGE.encode(), readers=readers, by_link=by_link, together=together,
                 days=days)


async def test_the_page_names_whom_it_would_add_and_who_has_it(client, config, relic, room, task, members):
    config.users["dora"] = type(config.users["bob"])(display_name="Dora")
    token, _made = _link(config, relic, room, task, readers=_named(CAROL, FAMILY))
    shown = (await _look(client, token)).json()["relic"]
    carol, family = {"kind": "user", "name": "Carol"}, {"kind": "group", "name": "Family"}
    assert (shown["shared"], shown["with"], shown["has"], shown["has_link"]) == (False, [carol, family], [], False)
    assert _shared(config, relic) is None
    _before(config, relic, BOB, FAMILY, by_link=True, together=True)
    answer = await _look(client, token)
    shown = answer.json()["relic"]
    # Somebody named who has it already is asked about, and not listed twice.
    assert (shown["with"], shown["has"]) == ([carol, family], [{"kind": "user", "name": "Bob"}])
    assert (shown["shared"], shown["has_link"], shown["together"]) == (True, True, True)
    # The page opens without signing in, and lists nobody the user did not name or share with.
    assert "Dora" not in answer.text


async def test_the_page_lists_nobody_who_has_no_access_now(client, config, relic, link, members):
    _before(config, relic, BOB, FAMILY)
    leave(config.db_path, "alice")
    assert (await _look(client, link[0])).json()["relic"]["has"] == [{"kind": "user", "name": "Bob"}]


@pytest.mark.parametrize("by_link, together", [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize("names", [(CAROL,), (CAROL, BOB), None], ids=["another", "one of them too", "the public link"])
async def test_the_tap_adds_to_the_audience_there_is(client, config, relic, room, task, members, names, by_link, together):
    held, old_token = _before(config, relic, BOB, FAMILY, by_link=by_link, together=together)
    token, _made = _link(config, relic, room, task, **({"readers": _named(*names)} if names else {}))
    answer = await _tap(client, token, version="later", days="none")
    assert answer.json()["state"] == "shared"
    made = _shared(config, relic)
    assert (made.id, made.together, made.follows, made.expires_at) == (held.id, together, True, None)
    assert set(made.readers) == {BOB, FAMILY, *(names or ())}
    assert made.by_link is (by_link or names is None)
    if by_link:
        assert store.share_token(config.db_path, made) == old_token


async def test_the_first_people_named_get_no_public_link(client, config, relic, room, task, members):
    token, made = _link(config, relic, room, task, readers=_named(BOB))
    answer = await _tap(client, token)
    share_made = _shared(config, relic)
    assert (share_made.readers, share_made.by_link, share_made.together) == ((BOB,), False, False)
    body = answer.json()
    assert (body["state"], body["sent"], body["with"]) == ("shared", True, [{"kind": "user", "name": "Bob"}])
    assert body["address"] == f"https://example.com/istota/relics/{relic.id}/" and "/r/" not in answer.text
    assert _spent(config, made) == "shared"


async def test_a_server_with_no_key_can_still_share_with_people(client, config, relic, room, task, members, monkeypatch):
    token, _made = _link(config, relic, room, task, readers=_named(BOB))
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    assert (await _tap(client, token)).json()["state"] == "shared"


async def test_who_can_be_given_access_is_asked_again_at_the_tap(client, config, relic, room, task, members):
    token, _made = _link(config, relic, room, task, readers=_named(BOB, CAROL, FAMILY))
    disable(config.db_path, "bob")
    leave(config.db_path, "alice")
    assert (await _look(client, token)).json()["relic"]["with"] == [{"kind": "user", "name": "Carol"}]
    answer = await _tap(client, token)
    assert answer.json()["with"] == [{"kind": "user", "name": "Carol"}]
    assert _shared(config, relic).readers == (CAROL,)


@pytest.mark.parametrize("before", [False, True], ids=["not shared", "shared already"])
async def test_a_link_whose_names_are_all_gone_shares_nothing(
    client, config, relic, room, task, members, monkeypatch, before,
):
    """And never the public link instead."""
    if before:
        _before(config, relic, CAROL)
    held = _shared(config, relic)
    token, made = _link(config, relic, room, task, readers=_named(BOB))
    view = await _look(client, token)
    session, csrf = dict(view.cookies), view.json()["csrf"]
    disable(config.db_path, "bob")
    # The press of a page read before that, which finds it out inside the transaction.
    client.cookies.clear()
    answer = await client.post(API, json={"token": token, "action": "share", "version": "later", "days": "none"},
                               cookies=session, headers={**ORIGIN, "X-CSRF-Token": csrf})
    assert (answer.status_code, answer.json()["state"]) == (409, "nobody")
    look = await _look(client, token)
    assert (look.status_code, look.json()["state"]) == (200, "nobody") and "relic" not in look.json()
    assert _shared(config, relic) == held and _spent(config, made) is None
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET disabled = 0")
    assert (await _tap(client, token)).json()["state"] == "shared"


async def test_a_saved_page_is_said_to_have_changed_before_anything_else(client, config, relic, room, task, members):
    token, _made = _link(config, relic, room, task, readers=_named(BOB))
    disable(config.db_path, "bob")
    (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(NEW)
    assert (await _look(client, token)).json()["state"] == "changed"


async def test_two_with_one_name_are_told_apart(client, config, relic, room, task, members):
    _call(config, "carol", "Bob")
    token, _made = _link(config, relic, room, task, readers=_named(BOB))
    _before(config, relic, CAROL)
    shown = (await _look(client, token)).json()["relic"]
    assert [entry["name"] for entry in (*shown["with"], *shown["has"])] == ["Bob (bob)", "Bob (carol)"]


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


def _said(config):
    with db.get_db(config.db_path) as conn:
        return [row["body"] for row in conn.execute("SELECT body FROM messages WHERE role = 'system'")]


async def test_the_message_names_whom_it_was_shared_with(client, config, relic, room, task, members):
    _call(config, "bob", "Bob\n\u202e*x*")
    _before(config, relic, CAROL, by_link=True)
    token, _made = _link(config, relic, room, task, readers=_named(BOB, FAMILY))
    assert (await _tap(client, token)).json()["sent"] is True
    await _drain(config)
    [body] = _said(config)
    assert "“Words”" in body and "Bob" in body and "Family" in body and "Carol" not in body
    assert f"https://example.com/istota/relics/{relic.id}/" in body and "/r/" not in body
    assert "\u202e" not in body and "*" not in body


async def test_a_share_with_people_stopped_before_the_message_sends_none(client, config, relic, room, task, members):
    token, _made = _link(config, relic, room, task, readers=_named(BOB))
    await _tap(client, token)
    store.unshare(config.db_path, "alice", relic.id)
    await _drain(config)
    assert _said(config) == []


@pytest.mark.parametrize("still", [False, True])
async def test_a_message_naming_people_goes_out_while_one_of_them_has_it(
    client, config, relic, room, task, members, still,
):
    _before(config, relic, FAMILY)
    token, _made = _link(config, relic, room, task, readers=_named(BOB, CAROL))
    await _tap(client, token)
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        store.remove_readers(conn, relic.id, [BOB] if still else [BOB, CAROL])
    assert FAMILY in _shared(config, relic).readers
    await _drain(config)
    assert len(_said(config)) == (1 if still else 0)


@pytest.mark.parametrize("now", ["off", "another", "the same"])
async def test_a_public_link_turned_off_before_the_message_is_not_sent(client, config, relic, link, members, now):
    """The share goes on with its people, and its old address opens nothing."""
    _before(config, relic, BOB)
    address = (await _tap(client, link[0])).json()["address"]
    if now != "the same":
        _before(config, relic, BOB)
    if now == "another":
        _before(config, relic, BOB, by_link=True)
    await _drain(config)
    assert [address in body for body in _said(config)] == ([True] if now == "the same" else [])


@pytest.mark.parametrize("by_link", [False, True])
async def test_a_message_queued_before_this_version_goes_out_while_there_is_a_link(
    client, config, relic, link, members, by_link,
):
    _before(config, relic, BOB)
    await _tap(client, link[0])
    with db.get_db(config.db_path) as conn:
        row = conn.execute("SELECT destination FROM whatsapp_skill_requests").fetchone()
        destination = {key: value for key, value in json.loads(row[0]).items()
                       if key in ("kind", "about", "user", "relic_share_id")}
        conn.execute("UPDATE whatsapp_skill_requests SET destination = ?", (json.dumps(destination),))
    _before(config, relic, BOB, by_link=by_link)
    await _drain(config)
    assert len(_said(config)) == int(by_link)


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


# --- the record of who got access ---------------------------------------------------


@pytest.mark.parametrize("names, recorded", [
    (None, ["public"]), ((BOB, FAMILY), ["user/bob", "group/family"]),
], ids=["the public link", "people"])
async def test_the_tap_is_recorded_for_the_task_that_asked(
    client, config, relic, room, task, members, names, recorded,
):
    token, _made = _link(config, relic, room, task, **({"readers": _named(*names)} if names else {}))
    await _look(client, token)
    assert released(config) == []
    await _tap(client, token)
    # Spent, so a second tap asks about nobody.
    assert (await _tap(client, token)).json()["state"] == "dead"
    assert sorted(released(config)) == sorted((task, who, 1, 0, "user") for who in recorded)


async def test_a_refused_share_makes_none_and_keeps_the_link(client, config, relic, link, task, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="istota.webui.app")
    refuse_released(monkeypatch)
    answer = await _tap(client, link[0])
    assert (answer.status_code, answer.json()["state"]) == (500, "error")
    assert _shared(config, relic) is None and _spent(config, link[1]) is None
    assert released(config) == [(task, "public", 0, 1, None)]
    assert "outbound_refused" in caplog.text
    # Putting the link away asks about nobody.
    assert (await _tap(client, link[0], action="cancel")).json()["state"] == "cancelled"
    assert len(released(config)) == 1


async def test_nothing_is_recorded_where_nothing_is_shared(client, config, relic, room, task, members):
    token, _made = _link(config, relic, room, task, readers=_named(BOB))
    disable(config.db_path, "bob")
    assert (await _tap(client, token)).json()["state"] == "nobody"
    (store.relics_dir(config.db_path) / f"{relic.id}.html").write_bytes(NEW)
    public, _made = _link(config, relic, room, task)
    assert (await _tap(client, public)).json()["state"] == "changed"
    assert released(config) == []


async def test_a_link_the_owner_made_is_no_tasks(client, config, relic, room):
    token, _made = _link(config, relic, room, secret_links.NO_TASK)
    assert (await _tap(client, token)).json()["state"] == "shared"
    assert released(config) == []
