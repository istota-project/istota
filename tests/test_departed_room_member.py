"""A member who leaves a group conversation leaves its room for good (#1058).

`remove_room_member` alone is the per-user hide: it keeps the web handle so the
user can un-hide the room. The WhatsApp roster used it for a member who left
the group, so their handle survived and the routes that act through a handle
(the transcript, the room settings) kept answering them. Talk's roster sync did
not touch membership at all.
"""

from unittest.mock import AsyncMock, MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

from istota import db, user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.transport.talk.inbound import _sync_talk_roster
from istota.transport.whatsapp import baileys_protocol as proto
from istota.transport.whatsapp.webhook import handle_whatsapp_batch
from tests.support.whatsapp_config import build_whatsapp_config
from tests.test_audience_epochs import ALICE, BOB, BOT, MAX, _talk_group
from tests.test_audience_epochs import config as talk_config  # noqa: F401

BAILEYS = db.WHATSAPP_BAILEYS_PROVIDER
GROUP = "120363000000000001@g.us"
ALICE_JID = "15551234567@s.whatsapp.net"
BOB_JID = "15557654321@s.whatsapp.net"
GUEST_JID = "15559990000@s.whatsapp.net"
ORIGIN = {"origin": "https://example.com"}


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    cfg = Config(
        db_path=path, temp_dir=tmp_path / "tmp", workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        whatsapp=build_whatsapp_config(
            enabled=True, provider=BAILEYS, business_phone_number="+15551230000",
        ),
        users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob")},
        web=WebConfig(auth=["nextcloud"]),
        bot_name="Istota",
    )
    with db.get_db(path) as conn:
        for user, number, jid in (
            ("alice", "+15551234567", ALICE_JID), ("bob", "+15557654321", BOB_JID),
        ):
            db.set_whatsapp_binding(conn, user, bootstrap_phone_number=number)
            db.latch_whatsapp_jid(conn, user, jid=jid)
    user_profiles.import_from_user_configs(path, cfg.users)
    return cfg


@pytest.fixture
async def client(config, monkeypatch):
    import istota.webui.app as mod

    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    oauth = MagicMock()
    monkeypatch.setattr(mod, "_oauth", oauth)
    async with AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com") as c:
        yield c


async def _sign_in(client, username):
    import istota.webui.app as mod

    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": username})
    resp = await client.get("/istota/callback", follow_redirects=False)
    assert resp.status_code == 302
    return resp.cookies


def _roster(members, *, added_by=""):
    return proto.group_roster({
        "group_jid": GROUP, "subject": "Family", "added_by": added_by, "bot_present": True,
        "participants": [{"jid": m, "lid": ""} for m in members],
    })


def _apply(config, *events):
    with db.get_db(config.db_path) as conn:
        return handle_whatsapp_batch(conn, config, list(events), provider=BAILEYS)


def _token(config):
    with db.get_db(config.db_path) as conn:
        return db.resolve_room_token(conn, "whatsapp", GROUP)


async def _bobs_handle(client, config, cookies):
    rooms = (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"]
    return {r["token"]: r["id"] for r in rooms}[_token(config)]


class TestAMemberWhoLeftAWhatsAppGroup:
    async def test_cannot_read_the_transcript(self, client, config):
        _apply(config, _roster([ALICE_JID, BOB_JID, GUEST_JID], added_by=ALICE_JID))
        bob = await _sign_in(client, "bob")
        handle = await _bobs_handle(client, config, bob)

        _apply(config, _roster([ALICE_JID, GUEST_JID]))
        with db.get_db(config.db_path) as conn:
            db.add_message(conn, _token(config), role="user", body="after bob left",
                           origin_surface="whatsapp", author_user_id="alice")

        read = await client.get(f"/istota/api/chat/rooms/{handle}/messages", cookies=bob)
        assert read.status_code == 404
        assert "after bob left" not in read.text

    async def test_cannot_change_the_rooms_settings(self, client, config):
        _apply(config, _roster([ALICE_JID, BOB_JID], added_by=ALICE_JID))
        bob = await _sign_in(client, "bob")
        handle = await _bobs_handle(client, config, bob)

        _apply(config, _roster([ALICE_JID]))
        resp = await client.patch(
            f"/istota/api/chat/rooms/{handle}",
            json={"name": "renamed by bob", "effort": "low"}, cookies=bob, headers=ORIGIN,
        )
        assert resp.status_code == 404
        with db.get_db(config.db_path) as conn:
            assert db.get_room(conn, _token(config)).name != "renamed by bob"

    async def test_the_member_who_stays_keeps_reading(self, client, config):
        _apply(config, _roster([ALICE_JID, BOB_JID, GUEST_JID], added_by=ALICE_JID))
        alice = await _sign_in(client, "alice")
        rooms = (await client.get("/istota/api/chat/rooms", cookies=alice)).json()["rooms"]
        handle = {r["token"]: r["id"] for r in rooms}[_token(config)]

        _apply(config, _roster([ALICE_JID, GUEST_JID]))
        read = await client.get(f"/istota/api/chat/rooms/{handle}/messages", cookies=alice)
        assert read.status_code == 200


class TestAUserRemovedFromATalkConversation:
    def test_leaves_the_room_and_loses_the_handle(self, talk_config):  # noqa: F811
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT], current=True)
            assert not db.is_room_member(conn, token, "bob")
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (token,),
            ).fetchone() is None
            assert db.is_room_member(conn, token, "alice")

    def test_a_web_member_never_on_the_talk_roster_stays(self, talk_config):  # noqa: F811
        talk_config.users["carol"] = UserConfig(display_name="Carol")
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            db.add_room_member(conn, token, "carol", acknowledged=True)
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT], current=True)
            assert db.is_room_member(conn, token, "carol")

    def test_a_guest_leaving_moves_no_membership(self, talk_config):  # noqa: F811
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOB, MAX, BOT], current=True)
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOB, BOT], current=True)
            assert db.is_room_member(conn, token, "alice")
            assert db.is_room_member(conn, token, "bob")


class TestTheCleanupOfEarlierDepartures:
    """The state a deployment holds from before the fix, built by hand."""

    def _rerun(self, path):
        with db.get_db(path) as conn:
            conn.execute("DELETE FROM _migration_state WHERE name = 'departed_room_members_v1'")
            db._migrate_departed_room_members(conn)

    def test_a_stale_whatsapp_handle_goes(self, config):
        _apply(config, _roster([ALICE_JID, BOB_JID, GUEST_JID], added_by=ALICE_JID))
        token = _token(config)
        with db.get_db(config.db_path) as conn:
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
            db.remove_room_member(conn, token, "bob")  # what the old roster did
        self._rerun(config.db_path)
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (token,),
            ).fetchone() is None

    def test_a_whatsapp_member_who_hid_then_left_goes(self, config):
        _apply(config, _roster([ALICE_JID, BOB_JID, GUEST_JID], added_by=ALICE_JID))
        token = _token(config)
        with db.get_db(config.db_path) as conn:
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
            db.dismiss_room(conn, token, "bob")
            # The old roster: rows left, membership removed, handle kept.
            conn.execute(
                "UPDATE room_participants SET left_at = datetime('now') "
                "WHERE room_token = ? AND user_id = 'bob'", (token,),
            )
            db.remove_room_member(conn, token, "bob")
        self._rerun(config.db_path)
        with db.get_db(config.db_path) as conn:
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (token,),
            ).fetchone() is None

    def test_a_hidden_talk_room_keeps_its_handle(self, talk_config):  # noqa: F811
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            db.ensure_web_chat_handle(conn, "alice", token, "Family")
            db.remove_room_member(conn, token, "alice")
            db.dismiss_room(conn, token, "alice")
        self._rerun(talk_config.db_path)
        with db.get_db(talk_config.db_path) as conn:
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'alice' AND token = ?", (token,),
            ).fetchone() is not None

    def test_it_runs_once(self, config):
        _apply(config, _roster([ALICE_JID, BOB_JID], added_by=ALICE_JID))
        token = _token(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE room_participants SET left_at = datetime('now') "
                "WHERE room_token = ? AND user_id = 'bob'", (token,),
            )
            db._migrate_departed_room_members(conn)  # the marker is already set
            assert db.is_room_member(conn, token, "bob")


class TestReviewFindings:
    def test_a_cached_roster_does_not_drop_someone_who_joined_since(self, talk_config):  # noqa: F811
        from tests.support.rooms import plain_talk_room

        with db.get_db(talk_config.db_path) as conn:
            token = plain_talk_room(conn, "alice", token="grp").canonical
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT], baseline=True, current=True)
            # bob is added in Talk and posts, after the roster was fetched.
            db.note_member_turn(conn, token, "bob")
            db.upsert_room_participant(conn, room_token=token, surface="talk",
                                       surface_ref="bob", kind="principal", user_id="bob")
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT])  # the cached roster
            assert db.is_room_member(conn, token, "bob")
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (token,),
            ).fetchone() is not None

    def test_a_talk_member_who_left_before_the_fix_goes_on_the_next_fresh_roster(
        self, talk_config,  # noqa: F811
    ):
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            conn.execute(
                "UPDATE room_participants SET left_at = datetime('now') "
                "WHERE room_token = ? AND user_id = 'bob'", (token,),
            )
            assert db.is_room_member(conn, token, "bob")
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT], current=True)
            assert not db.is_room_member(conn, token, "bob")

    def test_a_talk_user_who_hid_then_left_loses_the_handle(self, talk_config):  # noqa: F811
        with db.get_db(talk_config.db_path) as conn:
            token = _talk_group(conn, talk_config)
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
            db.remove_room_member(conn, token, "bob")
            db.dismiss_room(conn, token, "bob")
            _sync_talk_roster(conn, talk_config, "grp", [ALICE, BOT], current=True)
            assert conn.execute(
                "SELECT 1 FROM web_chat_rooms WHERE user_id = 'bob' AND token = ?", (token,),
            ).fetchone() is None

    def test_someone_who_left_with_the_whatsapp_host_leaves_the_room(self, client, config):
        alice_jid_only = [GUEST_JID]
        _apply(config, _roster([ALICE_JID, BOB_JID, GUEST_JID], added_by=ALICE_JID))
        token = _token(config)
        with db.get_db(config.db_path) as conn:
            db.ensure_web_chat_handle(conn, "bob", token, "Family")
        _apply(config, _roster(alice_jid_only))
        with db.get_db(config.db_path) as conn:
            assert not db.is_room_member(conn, token, "bob")
            assert db.is_room_member(conn, token, "alice")
