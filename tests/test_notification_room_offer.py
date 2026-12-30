"""The bell of a group's owners when a host offers a room to their group.

Alice hosts the room, Bob owns the group "Family", Carol is a member of it and
Dana is in the room without being in it.
"""

# The fixtures come from the tests of the succession, so every argument of their
# name reads as a redefinition.
# ruff: noqa: F811

import pytest

from istota import db, scheduler
from istota.groups import rooms as group_rooms
from istota.notifications import delivery, store
from istota.notifications.resolvers import room_offer
from tests.test_group_room_handover_routes import (  # noqa: F401 — fixtures among them
    API, ORIGIN, _who_runs, linked, web,
)
from tests.test_group_room_succession import (  # noqa: F401 — fixtures among them
    TOKEN, _clean_caches, _leave_the_group, _role, _roster_now, _say, _talk_room, config, conn,
)


@pytest.fixture
def sent(monkeypatch):
    pushes = []

    def send(config, user_id, message, *args, **kwargs):
        pushes.append((user_id, message))
        return True

    monkeypatch.setattr(delivery, "send_notification", send)
    return pushes


@pytest.fixture
def tick(config, sent):
    """One pass of the daemon; the pushes it sent."""
    def run():
        del sent[:]
        scheduler.check_room_offers(config)
        return list(sent)

    return run


def _offer(config, token, user="alice"):
    with db.get_db(config.db_path) as conn:
        return group_rooms.offer_room(conn, token, user)


def _bell(config, user):
    with db.get_db(config.db_path) as conn:
        return store.list_open(config, conn, user)[0]


def _open_rows(config):
    """Who has an open row, without the pass over it that opening the bell makes."""
    with db.get_db(config.db_path) as conn:
        return [row[0] for row in conn.execute(
            "SELECT user_id FROM notifications WHERE source = 'room_offer' AND state = 'open' "
            "ORDER BY user_id")]


class TestWhoIsTold:
    def test_the_owner_in_the_room_and_nobody_else(self, config, linked, tick):
        assert tick() == []
        _offer(config, linked)
        assert [user for user, _ in tick()] == ["bob"]
        assert _open_rows(config) == ["bob"]
        assert tick() == [], "told once"

        (item,) = _bell(config, "bob")
        assert item.title == "Alice offered “Family” to the group Family"
        accept, look = item.actions
        assert (accept.id, accept.method, accept.detail_only) == ("accept", "POST", True)
        assert accept.body == {"group_id": "fam"}
        assert look.href == f"/chat/r/{linked}"

    def test_every_owner_in_the_room(self, config, linked, tick):
        with db.get_db(config.db_path) as conn:
            _role(conn, "carol", "owner")
        _offer(config, linked)
        assert sorted(user for user, _ in tick()) == ["bob", "carol"]

    def test_an_owner_who_joins_while_the_offer_is_open(self, config, conn, tick):
        token = _talk_room(config, conn, "carol", handed_over=False)
        conn.commit()
        _offer(config, token)
        assert tick() == []
        _roster_now(config, conn, "alice", "bob", "carol")
        conn.commit()
        assert [user for user, _ in tick()] == ["bob"]
        # Bob is on Talk's list and has no such room in the web app yet.
        (item,) = _bell(config, "bob")
        assert [action.id for action in item.actions] == ["accept"]

    def test_the_push_carries_no_name(self, config, linked, tick):
        """An alert can be routed into a room others read (#638)."""
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE rooms SET name = 'Divorce plans' WHERE token = ?", (linked,))
        _offer(config, linked)
        ((_, message),) = tick()
        for word in ("Divorce", "Alice", "alice", "Family", linked):
            assert word not in message
        assert "Divorce plans" in _bell(config, "bob")[0].title


class TestWhenItCloses:
    @pytest.mark.parametrize("ends", [
        lambda conn, token: group_rooms.accept_room(conn, token, "bob"),
        lambda conn, token: group_rooms.release_room(conn, token, "alice"),
        lambda conn, token: db.set_room_group(conn, token, None),
        lambda conn, token: _leave_the_group(conn, "bob"),
        lambda conn, token: _role(conn, "bob", "member"),
        lambda conn, token: conn.execute("UPDATE rooms SET archived = 1"),
    ], ids=["accepted", "withdrawn", "unlinked", "owner_left", "no_longer_owner", "archived"])
    def test_the_offer_is_over(self, config, linked, tick, ends):
        _offer(config, linked)
        tick()
        with db.get_db(config.db_path) as conn:
            ends(conn, linked)
        # The badge runs no resolver, so the pass itself has to close the row.
        assert tick() == []
        assert _open_rows(config) == []

    def test_the_owner_leaves_the_conversation(self, config, conn, linked, tick):
        _offer(config, linked)
        tick()
        _roster_now(config, conn, "alice", "carol")
        conn.commit()
        assert tick() == []
        assert _open_rows(config) == []

    def test_an_open_bell_does_not_show_an_offer_that_is_over(self, config, linked, tick):
        _offer(config, linked)
        tick()
        with db.get_db(config.db_path) as conn:
            group_rooms.release_room(conn, linked, "alice")
        assert _bell(config, "bob") == []

    def test_dismissed_is_told_again_only_for_a_new_offer(self, config, linked, tick):
        _offer(config, linked)
        tick()
        with db.get_db(config.db_path) as conn:
            store.dismiss(conn, _bell(config, "bob")[0].id, "bob")
        assert tick() == []
        with db.get_db(config.db_path) as conn:
            group_rooms.release_room(conn, linked, "alice")
        assert tick() == []
        _offer(config, linked)
        assert [user for user, _ in tick()] == ["bob"]


class TestAccepting:
    async def _accept(self, web, user, token, body=None, headers=ORIGIN):
        return await web.client.post(
            f"{API}/chat/room-offers/{token}/accept", cookies=await web._as(user),
            json={"group_id": "fam"} if body is None else body, headers=headers)

    async def test_from_the_bell(self, web, config, linked, tick):
        _offer(config, linked)
        tick()
        (action, *_) = _bell(config, "bob")[0].actions
        resp = await web.client.post(API + action.endpoint, cookies=await web._as("bob"),
                                     json=action.body, headers=ORIGIN)
        assert resp.status_code == 200, resp.text
        assert _who_runs(config, linked) == ("fam", None)

    async def test_an_owner_who_has_written_nothing_yet(self, web, config, conn):
        token = _talk_room(config, conn, "bob", "carol", wrote=("carol",), handed_over=False)
        conn.commit()
        _offer(config, token)
        assert (await self._accept(web, "bob", token)).status_code == 200
        assert _who_runs(config, token) == ("fam", None)

    async def test_a_member_may_not(self, web, config, linked):
        _offer(config, linked)
        assert (await self._accept(web, "carol", linked)).status_code == 403
        assert _who_runs(config, linked) == (None, "alice")

    async def test_somebody_outside_the_room_learns_nothing(self, web, config, linked):
        _offer(config, linked)
        outside = await self._accept(web, "dana", linked)
        unknown = await self._accept(web, "dana", "no-such-room")
        assert outside.status_code == unknown.status_code == 404
        assert outside.json() == unknown.json()

    async def test_a_page_left_open_does_not_accept_another_groups_offer(
            self, web, config, linked):
        _offer(config, linked)
        resp = await self._accept(web, "bob", linked, {"group_id": "club"})
        assert resp.status_code == 409
        assert _who_runs(config, linked) == (None, "alice")

    async def test_a_withdrawn_offer(self, web, config, linked):
        assert (await self._accept(web, "bob", linked)).status_code == 409
        assert _who_runs(config, linked) == (None, None)

    @pytest.mark.parametrize("body", [{}, [], {"group_id": 1}])
    async def test_a_malformed_body(self, web, config, linked, body):
        _offer(config, linked)
        assert (await self._accept(web, "bob", linked, body)).status_code == 400

    async def test_only_from_this_site(self, web, config, linked):
        _offer(config, linked)
        other = {"origin": "https://other.example.com"}
        assert (await self._accept(web, "bob", linked, headers=other)).status_code == 403
        assert _who_runs(config, linked) == (None, "alice")


class TestWithNoOwnerInTheRoom:
    def test_the_host_is_told_in_the_room(self, config, conn):
        _talk_room(config, conn, "carol", handed_over=False)
        for user, command in (("alice", "!room managed on"), ("carol", "!room managed")):
            assert "None of its owners is in this room" in _say(config, conn, user, command)

    async def test_the_host_is_told_in_the_settings(self, web, config, conn):
        token = _talk_room(config, conn, "carol", handed_over=False)
        conn.commit()
        _offer(config, token)
        assert (await web.group("alice"))["handover"]["owner_here"] is False


def test_the_category_has_a_name():
    from istota.push.preferences import notification_categories

    assert {"id": room_offer.SOURCE, "label": "Rooms offered to your group"} in notification_categories()
