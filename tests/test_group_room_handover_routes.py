"""Handing a room to its group and giving it back in the web app's room settings,
and what the web app is told about a room its group runs.

Alice hosts the room, Bob owns the group "Family", Carol is a member of it and
Dana is in the room without being in it.
"""

# The fixtures come from the tests of the succession, so every argument of their
# name reads as a redefinition.
# ruff: noqa: F811

import sqlite3
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from istota import db
from istota.config import SiteConfig, WebConfig
from istota.groups import rooms as group_rooms
from istota.rooms import policy as room_policy
from tests.test_group_room_succession import (  # noqa: F401 — fixtures among them
    _clean_caches, _leave_the_group, _talk_room, config, conn, family,
)
from tests.test_whatsapp_groups import GUEST_JID
from tests.test_whatsapp_groups import _room as _whatsapp_room
from tests.test_whatsapp_groups import config as whatsapp_config  # noqa: F401 — fixture

pytest.importorskip("authlib")
pytest.importorskip("fastapi")
from httpx import ASGITransport, AsyncClient  # noqa: E402

ORIGIN = {"origin": "https://example.com"}
API = "/istota/api"
FAMILY = {"group_id": "fam", "display_name": "Family", "manage_url": "/istota/groups/?group=fam"}


@contextmanager
def _served(config):
    import istota.webui.app as mod

    config.site = SiteConfig(hostname="example.com")
    config.web = WebConfig(
        enabled=True, port=8766, oauth2_provider="https://cloud.example.com",
        oauth2_client_id="istota-web", oauth2_client_secret="s",
        session_secret_key="test-session-key")
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    yield mod


@pytest.fixture
async def web(config):
    async for browser in _browser(config):
        yield browser


@pytest.fixture
async def whatsapp_web(family):
    with db.get_db(family.db_path) as conn:
        conn.execute("UPDATE rooms SET run_by_group = NULL")
    async for browser in _browser(family):
        yield browser


async def _browser(config):
    with _served(config) as mod:
        async with AsyncClient(transport=ASGITransport(app=mod.app),
                               base_url="https://example.com") as client:
            yield Browser(client, mod, config)


class Browser:
    """One signed-in user after another, on their own room list."""

    def __init__(self, client, mod, config):
        self.client, self.mod, self.config = client, mod, config
        self.cookies = {}

    async def _as(self, user):
        if user not in self.cookies:
            self.mod._oauth.nextcloud.authorize_access_token = AsyncMock(
                return_value={"user_id": user})
            resp = await self.client.get("/istota/callback", follow_redirects=False)
            self.cookies[user] = resp.cookies
            # The profile a first sign-in seeds is named after the id.
            with db.get_db(self.config.db_path) as conn:
                conn.execute("UPDATE user_profiles SET display_name = ?, "
                             "updated_at = datetime('now', '+1 minute') WHERE user_id = ?",
                             (user.title(), user))
        return self.cookies[user]

    async def room(self, user):
        rooms = (await self.client.get(f"{API}/chat/rooms", cookies=await self._as(user))).json()
        return next(r for r in rooms["rooms"] if r["name"] == "Family")

    async def get(self, user, what):
        room_id = (await self.room(user))["id"]
        return (await self.client.get(
            f"{API}/chat/rooms/{room_id}/{what}", cookies=await self._as(user))).json()

    async def group(self, user):
        return await self.get(user, "group")

    async def put(self, user, body, *, room_id=None, headers=ORIGIN):
        room_id = room_id or (await self.room(user))["id"]
        return await self.client.put(f"{API}/chat/rooms/{room_id}/group", json=body,
                                     cookies=await self._as(user), headers=headers)

    async def run(self, user, run=True):
        resp = await self.put(user, {"run": run})
        assert resp.status_code == 200, resp.text
        return resp.json()["handover"]


def _who_runs(config, token):
    with db.get_db(config.db_path) as conn:
        room = db.get_room(conn, token)
        return room.run_by_group, room.run_offered_by


@pytest.fixture
def linked(config, conn):
    token = _talk_room(config, conn, "bob", "carol", handed_over=False)
    conn.commit()
    return token


ALICE = {"user_id": "alice", "display_name": "Alice"}


class TestTheHandover:
    async def test_the_host_offers_an_owner_accepts_and_gives_it_back(self, web, config, linked):
        assert (await web.group("alice"))["handover"] == {
            "state": "linked", "step": "offer", "host": ALICE, "owner_here": True}
        assert (await web.group("bob"))["handover"]["step"] is None

        assert await web.run("alice") == {"state": "offered", "step": "release", "host": ALICE, "owner_here": True}
        assert (await web.group("bob"))["handover"]["step"] == "accept"
        assert (await web.group("carol"))["handover"] == {
            "state": "offered", "step": None, "host": ALICE, "owner_here": True}

        assert await web.run("bob") == {"state": "run", "step": "release", "host": ALICE, "owner_here": True}
        assert _who_runs(config, linked) == ("fam", None)
        assert (await web.group("alice"))["handover"]["step"] is None

        assert await web.run("bob", False) == {"state": "linked", "step": None, "host": ALICE, "owner_here": True}
        assert _who_runs(config, linked) == (None, None)

    async def test_the_host_withdraws(self, web, config, linked):
        await web.run("alice")
        assert (await web.run("alice", False))["state"] == "linked"
        assert _who_runs(config, linked) == (None, None)

    async def test_a_host_who_owns_the_group_needs_nobody_else(self, web, config, conn, linked):
        conn.execute("UPDATE group_members SET role = 'owner' WHERE user_id = 'alice'")
        conn.commit()
        assert (await web.run("alice"))["state"] == "run"

    @pytest.mark.parametrize("user,run,status,words", [
        ("carol", True, 409, "Only this room's host (alice) can offer it"),
        ("carol", False, 409, "not run by a group"),
    ])
    async def test_a_refusal_carries_its_status_and_changes_nothing(
            self, web, config, linked, user, run, status, words):
        resp = await web.put(user, {"run": run})
        assert resp.status_code == status
        assert words in resp.json()["error"]
        assert resp.json()["reason"] == "handover_refused"
        assert _who_runs(config, linked) == (None, None)

    async def test_a_member_may_not_accept(self, web, config, linked):
        await web.run("alice")
        resp = await web.put("carol", {"run": True})
        assert resp.status_code == 403
        assert 'Only an owner of the group "Family"' in resp.json()["error"]
        assert _who_runs(config, linked) == (None, "alice")

    async def test_a_database_that_fails_can_be_tried_again(
            self, web, config, linked, monkeypatch):
        def fails(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(db, "set_room_run_by", fails)
        resp = await web.put("alice", {"run": True})
        assert resp.status_code == 503
        assert resp.json()["retryable"] is True
        assert "try again" in resp.json()["error"]

    async def test_only_a_member_and_only_from_this_site(self, web, config, conn, linked):
        room_id = (await web.room("alice"))["id"]
        assert (await web.put("dana", {"run": True}, room_id=room_id)).status_code == 404
        other = {"origin": "https://other.example.com"}
        assert (await web.put("alice", {"run": True}, headers=other)).status_code == 403
        assert _who_runs(config, linked) == (None, None)

    @pytest.mark.parametrize("body", [
        {}, {"run": "yes"}, {"run": 1}, {"run": None}, {"run": True, "group_id": None},
    ])
    async def test_a_body_asks_for_one_thing(self, web, config, linked, body):
        assert (await web.put("alice", body)).status_code == 400
        assert _who_runs(config, linked) == (None, None)

    async def test_a_room_that_is_linked_to_nothing_has_none(self, web, config, conn, linked):
        db.set_room_group(conn, linked, None)
        conn.commit()
        view = await web.group("alice")
        assert view["handover"] is None and view["gap"] is None

    async def test_an_ordinary_web_room_is_not_offered(self, web, config, conn):
        token = db.create_web_chat_room(conn, "alice", "Family").token
        db.add_web_room_member(conn, token, "bob")
        db.set_room_group(conn, token, "fam")
        conn.commit()
        assert (await web.group("alice"))["handover"]["step"] is None

    async def test_a_groups_own_room_has_no_handover(self, web, config, conn):
        group_rooms.create_group_room(conn, "bob", "fam", "Family", "req-fixture-01")
        assert (await web.group("bob"))["handover"] is None
        resp = await web.put("bob", {"run": False})
        assert resp.status_code == 409

    async def test_giving_back_a_room_nobody_can_host_names_nobody(self, web, config, conn, linked):
        """The host left the group and the only owner cannot take the seat."""
        await web.run("alice")
        await web.run("bob")
        with db.get_db(config.db_path) as later:
            room_policy.lose_host(later, linked, "alice")
            _leave_the_group(later, "bob")
        assert (await web.group("carol"))["handover"] == {
            "state": "run", "step": None, "host": None, "owner_here": False}


class TestOnWhatsApp:
    async def test_a_switched_off_read_only_room_is_handed_over(self, whatsapp_web, family):
        """No command is read in such a room, so this is its only way."""
        web, token = whatsapp_web, _whatsapp_room(family)
        with db.get_db(family.db_path) as conn:
            conn.execute("UPDATE room_policy SET vetoed_at = datetime('now')")
        room = await web.room("alice")
        assert room["read_only"] is True
        assert room["off"] is not None
        await web.run("alice")
        await web.run("bob")
        assert _who_runs(family, token) == ("fam", None)
        assert (await web.run("bob", False))["state"] == "linked"

    async def test_a_guest_is_in_the_way_and_no_number_is_shown(self, whatsapp_web, family):
        with db.get_db(family.db_path) as conn:
            conn.execute("UPDATE room_participants SET display_name = '+15550009999' "
                         "WHERE kind = 'guest'")
        view = await whatsapp_web.group("bob")
        assert view["gap"] == {"users": {"names": [], "count": 0},
                               "guests": {"names": [], "count": 1},
                               "bots": 0, "list_unknown": False}
        assert GUEST_JID.split("@")[0] not in str(view)


class TestWhoIsInTheWay:
    async def test_names_and_counts(self, web, config, conn, linked):
        db.add_room_member(conn, linked, "dana", acknowledged=True)
        db.add_room_member(conn, linked, "erin", acknowledged=True)
        config.users["erin"].display_name = "erin@example.com"
        for number, name in enumerate(["Max Rossi", "http://bad.example"]):
            db.upsert_room_participant(
                conn, room_token=linked, surface="talk", kind="guest",
                surface_ref=f"guests/{number}", display_name=name)
        db.upsert_room_participant(conn, room_token=linked, surface="talk", kind="agent",
                                   surface_ref="bots/helper", display_name="Helper")
        conn.commit()
        for user in ("alice", "bob", "dana"):
            view = await web.group(user)
            assert view["gap"] == {
                "users": {"names": ["Dana", "erin"], "count": 2},
                "guests": {"names": ["Max Rossi"], "count": 2},
                "bots": 1, "list_unknown": False,
            }

    async def test_nobody_in_the_way(self, web, config, linked):
        assert (await web.group("carol"))["gap"] is None

    async def test_a_list_that_could_not_be_read(self, web, config, conn, linked):
        db.mark_roster_unknown(conn, linked, "talk")
        conn.commit()
        assert (await web.group("alice"))["gap"]["list_unknown"] is True


class TestWhatTheRoomSays:
    async def test_run_by_goes_wherever_managed_by_goes(self, web, config, linked):
        for user in ("alice", "bob"):
            room = await web.room(user)
            assert room["run_by"] is None and room["managed_by"] is None
        await web.run("alice")
        await web.run("bob")
        for user, is_owner in (("alice", False), ("bob", True), ("carol", False)):
            expected = {**FAMILY, "is_owner": is_owner, "owners_decide": True}
            room = await web.room(user)
            members = await web.get(user, "members")
            streamed = web.mod._room_snapshot(user)[linked]
            for shown in (room, members, streamed):
                assert shown["run_by"] == expected
                assert shown["managed_by"] is None

    async def test_run_by_says_when_no_owner_is_there(self, web, config, linked):
        """An owner who later leaves the group's app list no longer decides, and
        the text must not go on saying one does."""
        await web.run("alice")
        await web.run("bob")
        with db.get_db(config.db_path) as conn:
            db.end_group_membership(conn, "fam", "bob", ended_by="alice")
        room = await web.room("carol")
        assert room["run_by"]["owners_decide"] is False
        assert room["policy"]["can_edit"] is False

    async def test_a_groups_own_room_is_managed_not_run(self, web, config, conn):
        token = group_rooms.create_group_room(
            conn, "bob", "fam", "Family", "req-fixture-01")["room"].token
        room = await web.room("bob")
        assert room["managed_by"] == {**FAMILY, "is_owner": True}
        assert room["run_by"] is None
        assert web.mod._room_snapshot("bob")[token]["run_by"] is None

    async def test_can_edit_is_whoever_decides(self, web, config, linked):
        async def editors():
            return [user for user in ("alice", "bob", "carol")
                    if (await web.room(user))["policy"]["can_edit"]]

        assert await editors() == ["alice"]
        await web.run("alice")
        await web.run("bob")
        assert await editors() == ["bob"]


class TestTheGroupsPage:
    async def test_a_room_says_where_it_is_and_who_runs_it(
            self, web, whatsapp_web, config, family, conn, linked):
        own = group_rooms.create_group_room(
            conn, "bob", "fam", "Planning", "req-fixture-01")["room"].token
        listed = {r["token"]: (r["surface"], r["group_run"])
                  for r in group_rooms.list_group_rooms(conn, "fam", "bob")}
        assert listed == {own: ("web", False), linked: ("talk", False)}
        db.set_room_run_by(conn, linked, "fam")
        (shown,) = [r for r in group_rooms.list_group_rooms(conn, "fam", "bob")
                    if r["token"] == linked]
        assert (shown["membership_source"], shown["group_run"]) == ("room", True)
        with db.get_db(family.db_path) as phone:
            (shown,) = group_rooms.list_group_rooms(phone, "fam", "bob")
        assert shown["surface"] == "whatsapp"
