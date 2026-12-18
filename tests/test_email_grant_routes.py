"""The thread room's grant routes: who Istota may mail on a thread unasked.

`GET` and `DELETE /chat/rooms/{id}/email-grants` answer the thread's host
alone. Revoking is an authorization change, so a co-member, a signed-in user
who is not a member and a room that is not an email thread all get the same
404, and nothing in the table moves for them.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from istota import db, user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.mail import thread_grants

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.skipif(not _has_web_deps, reason="web dependencies not installed")

ORIGIN = {"origin": "https://example.com"}
VENDOR = "vendor@supplier.example"
COLLEAGUE = "colleague+ops@supplier.example"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


@pytest.fixture
def config(db_path, tmp_path):
    cfg = Config(
        db_path=db_path,
        workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users={
            "alice": UserConfig(
                display_name="Alice", email_addresses=["a@x.test"],
                outbound_approval="outside_threads",
            ),
            "bob": UserConfig(display_name="Bob", email_addresses=["b@x.test"]),
            "carol": UserConfig(),
        },
        web=WebConfig(
            enabled=True, port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="s",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )
    cfg.email.outbound_approval_floor = "outside_threads"
    return cfg


@pytest.fixture
async def client(db_path, config):
    import istota.webui.app as mod
    user_profiles.import_from_user_configs(db_path, config.users)
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    transport = ASGITransport(app=mod.app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


async def _login(client, username):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(
        return_value={"user_id": username},
    )
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


def _thread_room(db_path, owner="alice"):
    with db.get_db(db_path) as conn:
        room = db.create_web_chat_room(conn, owner, "Re: Thursday")
        db.add_room_binding(conn, room.token, "email", "<root@supplier.example>")
    return room


def _grant(db_path, token, address, *, user_id="alice", now=None):
    with db.get_db(db_path) as conn:
        thread_grants.grant(
            conn, user_id=user_id, thread_key=token, address=address,
            source="draft_release", task_id=None, now=now,
        )


def _revoked_at(db_path, token, address):
    with db.get_db(db_path) as conn:
        row = conn.execute(
            "SELECT revoked_at FROM email_thread_grants "
            "WHERE user_id = 'alice' AND thread_key = ? AND address = ?",
            (token, address),
        ).fetchone()
    return row["revoked_at"]


def _url(room_id, address=None):
    path = f"/istota/api/chat/rooms/{room_id}/email-grants"
    return path if address is None else f"{path}/{address}"


class TestTheHostSeesTheThreadsGrants:
    async def test_live_and_lapsed_listed_revoked_left_out(self, client, db_path):
        room = _thread_room(db_path)
        _grant(db_path, room.token, VENDOR)
        _grant(db_path, room.token, COLLEAGUE,
               now=datetime.now(timezone.utc) - timedelta(days=31))
        _grant(db_path, room.token, "gone@supplier.example")
        with db.get_db(db_path) as conn:
            thread_grants.revoke(conn, user_id="alice", thread_key=room.token,
                                 address="gone@supplier.example")
        alice = await _login(client, "alice")

        resp = await client.get(_url(room.id), cookies=alice)

        assert resp.status_code == 200
        body = resp.json()
        assert body["idle_days"] == 30
        assert body["policy"] == "outside_threads"
        by_address = {g["address"]: g for g in body["grants"]}
        assert set(by_address) == {VENDOR, COLLEAGUE}
        assert by_address[VENDOR]["live"] is True
        assert by_address[VENDOR]["source"] == "draft_release"
        assert by_address[COLLEAGUE]["live"] is False
        assert set(by_address[VENDOR]) == {
            "address", "source", "granted_at", "last_used_at", "live",
        }

    async def test_another_users_grants_on_the_same_token_are_not_listed(self, client, db_path):
        room = _thread_room(db_path)
        _grant(db_path, room.token, VENDOR, user_id="bob")
        alice = await _login(client, "alice")
        resp = await client.get(_url(room.id), cookies=alice)
        assert resp.json()["grants"] == []


class TestOnlyTheHostMayRevoke:
    async def test_revoke_then_gone_from_the_list(self, client, db_path):
        room = _thread_room(db_path)
        _grant(db_path, room.token, COLLEAGUE)
        alice = await _login(client, "alice")

        resp = await client.delete(_url(room.id, COLLEAGUE), cookies=alice, headers=ORIGIN)

        assert resp.status_code == 204
        assert _revoked_at(db_path, room.token, COLLEAGUE) is not None
        listing = await client.get(_url(room.id), cookies=alice)
        assert listing.json()["grants"] == []
        with db.get_db(db_path) as conn:
            assert not thread_grants.is_live(
                conn, client_config(), user_id="alice", thread_key=room.token,
                address=COLLEAGUE,
            )
        again = await client.delete(_url(room.id, COLLEAGUE), cookies=alice, headers=ORIGIN)
        assert again.status_code == 404

    async def test_a_lapsed_grant_can_be_revoked(self, client, db_path):
        """Raising `thread_grant_idle_days` would bring a lapsed grant back, so
        the host can revoke one before that."""
        room = _thread_room(db_path)
        _grant(db_path, room.token, COLLEAGUE,
               now=datetime.now(timezone.utc) - timedelta(days=31))
        alice = await _login(client, "alice")

        resp = await client.delete(_url(room.id, COLLEAGUE), cookies=alice, headers=ORIGIN)

        assert resp.status_code == 204
        assert _revoked_at(db_path, room.token, COLLEAGUE) is not None

    async def test_no_grant_is_a_404(self, client, db_path):
        room = _thread_room(db_path)
        alice = await _login(client, "alice")
        resp = await client.delete(_url(room.id, VENDOR), cookies=alice, headers=ORIGIN)
        assert resp.status_code == 404

    async def test_a_member_who_is_not_the_host_is_refused(self, client, db_path):
        room = _thread_room(db_path)
        _grant(db_path, room.token, VENDOR)
        with db.get_db(db_path) as conn:
            db.add_web_room_member(conn, room.token, "bob", display_name="Bob")
        bob = await _login(client, "bob")
        rooms = (await client.get("/istota/api/chat/rooms", cookies=bob)).json()["rooms"]
        bob_room = next(r["id"] for r in rooms if r["token"] == room.token)

        listing = await client.get(_url(bob_room), cookies=bob)
        revoke = await client.delete(_url(bob_room, VENDOR), cookies=bob, headers=ORIGIN)

        assert listing.status_code == 404
        assert revoke.status_code == 404
        assert _revoked_at(db_path, room.token, VENDOR) is None

    async def test_someone_outside_the_room_learns_nothing(self, client, db_path):
        """A signed-in user who is not a member, a correspondent or guest of the
        thread included, gets what an unknown room gets."""
        room = _thread_room(db_path)
        _grant(db_path, room.token, VENDOR)
        carol = await _login(client, "carol")

        listing = await client.get(_url(room.id), cookies=carol)
        revoke = await client.delete(_url(room.id, VENDOR), cookies=carol, headers=ORIGIN)
        unknown = await client.get(_url(room.id + 999), cookies=carol)

        assert listing.status_code == revoke.status_code == 404
        assert listing.json() == unknown.json()
        assert _revoked_at(db_path, room.token, VENDOR) is None

    async def test_a_room_that_is_not_an_email_thread_has_no_grants(self, client, db_path):
        with db.get_db(db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "plans")
        _grant(db_path, room.token, VENDOR)
        alice = await _login(client, "alice")

        assert (await client.get(_url(room.id), cookies=alice)).status_code == 404
        resp = await client.delete(_url(room.id, VENDOR), cookies=alice, headers=ORIGIN)
        assert resp.status_code == 404
        assert _revoked_at(db_path, room.token, VENDOR) is None

    async def test_the_private_email_room_has_no_grants(self, client, db_path):
        from istota.transport.email.private_room import email_conversation_token

        with db.get_db(db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Email")
            db.add_room_binding(conn, room.token, "email", email_conversation_token("alice"))
        alice = await _login(client, "alice")
        assert (await client.get(_url(room.id), cookies=alice)).status_code == 404

    async def test_revoke_needs_the_origin_check(self, client, db_path):
        room = _thread_room(db_path)
        _grant(db_path, room.token, VENDOR)
        alice = await _login(client, "alice")

        resp = await client.delete(
            _url(room.id, VENDOR), cookies=alice,
            headers={"origin": "https://evil.example"},
        )

        assert resp.status_code == 403
        assert _revoked_at(db_path, room.token, VENDOR) is None


def client_config():
    import istota.webui.app as mod
    return mod._config
