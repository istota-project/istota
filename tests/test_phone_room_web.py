"""The web half of a phone room (room-surface-model Stage 24).

A private SMS or WhatsApp conversation is a room web can read and cannot write
into (decided 2026-10-01). What this file holds the server to:

- the listing badges a phone-bound room and says which ones are read-only;
- a web send into a phone room is refused by the server, since a hidden
  composer is not a gate. That includes a WhatsApp group room (ISSUE-585): a
  web turn there reaches nobody in the group, so it has no composer either;
- a phone task's parked question is answered by text, not from web, when
  `confirmations.answered_by_text` says so: a WhatsApp park, and an SMS
  task's own question. A relay-held SMS park and every park in the private
  email room are answered from the bell and the web routes (#1127);
- a texted turn carries its surface on the history payload;
- the implicit default web room is never a phone room.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from istota import db
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.transport.ingest import record_phone_turn
from istota.transport.routing import phone_room, phone_transcript_surface
from istota.transport.sms import sms_conversation_token
from istota.transport.whatsapp import whatsapp_conversation_token

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient

ORIGIN = {"origin": "https://example.com"}
web_only = pytest.mark.skipif(not _has_web_deps, reason="web dependencies not installed")


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


def _config(db_path, tmp_path):
    return Config(
        db_path=db_path,
        temp_dir=tmp_path / "tmp",
        workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig()},
        web=WebConfig(
            enabled=True, port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="s",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )


def _mint(conn, config, surface="sms", user="alice", text="first text"):
    ref = (sms_conversation_token if surface == "sms" else whatsapp_conversation_token)(user)
    return record_phone_turn(
        conn, config, surface=surface, surface_ref=ref, user_id=user,
        text=text, channel_name="SMS" if surface == "sms" else "WhatsApp",
    )


def _group_room(conn, host="alice", jid="120363000000000001@g.us"):
    token = db.register_room(conn, None, host, origin="whatsapp", name="Family").token
    db.add_room_binding(conn, token, "whatsapp", jid)
    return token


@pytest.fixture
async def client(db_path, tmp_path):
    import istota.webui.app as mod
    config = _config(db_path, tmp_path)
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    transport = ASGITransport(app=mod.app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


async def _login(client, username="alice"):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(
        return_value={"user_id": username},
    )
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


async def _rooms(client, cookies):
    resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
    assert resp.status_code == 200
    return {r["token"]: r for r in resp.json()["rooms"]}


class TestThePredicate:
    def test_private_threads_are_read_only_and_a_group_is_not(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            wa = _mint(conn, config, "whatsapp").room_token
            group = _group_room(conn)
            web = db.create_web_chat_room(conn, "alice", "general").token
            assert phone_transcript_surface(conn, sms) == "sms"
            assert phone_transcript_surface(conn, wa) == "whatsapp"
            assert phone_transcript_surface(conn, group) is None
            assert phone_transcript_surface(conn, web) is None
            assert phone_transcript_surface(conn, "rm_nothing") is None

    def test_phone_room_names_every_phone_binding_and_which_are_groups(
        self, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            wa = _mint(conn, config, "whatsapp").room_token
            group = _group_room(conn)
            web = db.create_web_chat_room(conn, "alice", "general").token
            assert phone_room(conn, sms) == ("sms", False)
            assert phone_room(conn, wa) == ("whatsapp", False)
            assert phone_room(conn, group) == ("whatsapp", True)
            assert phone_room(conn, web) is None
            assert phone_room(conn, "rm_nothing") is None

    def test_another_member_does_not_make_the_thread_writable(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            db.add_room_member(conn, sms, "bob")
            assert phone_transcript_surface(conn, sms) == "sms"


class TestTheImplicitDefaultRoom:
    def test_a_phone_room_is_never_the_default(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            db.ensure_web_chat_handle(conn, "alice", sms, "SMS")
            assert db.default_web_room(conn, "alice") is None
            # The writer mints a private room rather than delivering into the
            # read-only transcript.
            made = db.ensure_default_web_chat_room(conn, "alice")
            assert made.token != sms
            assert made.name == "general"

    def test_an_older_phone_room_does_not_outrank_a_web_room(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            wa = _mint(conn, config, "whatsapp").room_token
            db.ensure_web_chat_handle(conn, "alice", wa, "WhatsApp")
            web = db.create_web_chat_room(conn, "alice", "general")
            assert db.default_web_room(conn, "alice").token == web.token
            assert [r.token for r in db._default_room_candidates(conn, "alice")] == [
                web.token,
            ]


@web_only
class TestTheListing:
    async def test_badges_names_and_read_only(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            wa = _mint(conn, config, "whatsapp").room_token
            group = _group_room(conn)
            web = db.create_web_chat_room(conn, "alice", "general").token
        rooms = await _rooms(client, await _login(client))
        assert (rooms[sms]["phone_surface"], rooms[sms]["read_only"]) == ("sms", True)
        assert rooms[sms]["name"] == "SMS"
        assert (rooms[wa]["phone_surface"], rooms[wa]["read_only"]) == ("whatsapp", True)
        assert rooms[wa]["name"] == "WhatsApp"
        assert (rooms[group]["phone_surface"], rooms[group]["read_only"]) == (
            "whatsapp", True,
        )
        assert (rooms[web]["phone_surface"], rooms[web]["read_only"]) == (None, False)
        assert [rooms[t]["phone_group"] for t in (sms, wa, group, web)] == [
            False, False, True, False,
        ]


@web_only
class TestTheSendRefusal:
    async def test_a_web_send_into_a_phone_room_is_refused(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[sms]["id"]
        with db.get_db(db_path) as conn:
            before = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        for text in ("hello from web", "!help", "yes"):
            resp = await client.post(
                f"/istota/api/chat/rooms/{room_id}/messages",
                json={"text": text}, cookies=cookies, headers=ORIGIN,
            )
            assert resp.status_code == 409
            assert resp.json()["read_only"] is True
        with db.get_db(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before
            assert [r["body"] for r in conn.execute(
                "SELECT body FROM messages WHERE room_token = ?", (sms,),
            )] == ["first text"]

    async def test_a_web_send_into_a_group_room_is_refused(
        self, client, db_path, tmp_path,
    ):
        """ISSUE-585: a web turn in a group room reaches nobody in the group,
        neither the words nor an answer, so the server refuses it."""
        with db.get_db(db_path) as conn:
            group = _group_room(conn)
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[group]["id"]
        resp = await client.post(
            f"/istota/api/chat/rooms/{room_id}/messages",
            json={"text": "hello"}, cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["read_only"] is True
        assert "WhatsApp group" in body["error"]
        with db.get_db(db_path) as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE conversation_token = ?", (group,),
            ).fetchone()[0] == 0

    async def test_a_web_room_still_takes_a_send(self, client, db_path, tmp_path):
        with db.get_db(db_path) as conn:
            web = db.create_web_chat_room(conn, "alice", "general").token
        cookies = await _login(client)
        rooms = await _rooms(client, cookies)
        resp = await client.post(
            f"/istota/api/chat/rooms/{rooms[web]['id']}/messages",
            json={"text": "hello"}, cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text


@web_only
class TestTheParkedQuestion:
    def _park(self, db_path, tmp_path, status="pending_confirmation"):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            result = _mint(conn, config, "sms", text="delete my calendar")
            conn.execute(
                "UPDATE tasks SET status = ?, confirmation_prompt = 'Sure?' "
                "WHERE id = ?", (status, result.task_id),
            )
        return result.task_id

    async def test_confirm_and_decline_are_refused(self, client, db_path, tmp_path):
        task_id = self._park(db_path, tmp_path)
        cookies = await _login(client)
        confirm = await client.post(
            f"/istota/api/chat/tasks/{task_id}/confirm", cookies=cookies, headers=ORIGIN,
        )
        assert confirm.status_code == 409
        decline = await client.post(
            f"/istota/api/chat/tasks/{task_id}/cancel", cookies=cookies, headers=ORIGIN,
        )
        assert decline.status_code == 409
        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_id).status == "pending_confirmation"

    async def test_a_group_task_is_still_confirmed_from_web(
        self, client, db_path, tmp_path,
    ):
        """The control: a group room is read-only for sends (ISSUE-585), but its
        parked question is not a private thread's, so the confirm gate is the
        narrower private-thread test and web still answers it."""
        with db.get_db(db_path) as conn:
            group = _group_room(conn)
            task_id = db.create_task(
                conn, prompt="post the plan", user_id="alice",
                source_type="whatsapp", conversation_token=group,
            )
            db.set_task_confirmation(conn, task_id, "Sure?")
        cookies = await _login(client)
        resp = await client.post(
            f"/istota/api/chat/tasks/{task_id}/confirm", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text

    async def test_a_group_task_is_still_declined_from_web(
        self, client, db_path, tmp_path,
    ):
        with db.get_db(db_path) as conn:
            group = _group_room(conn)
            task_id = db.create_task(
                conn, prompt="post the plan", user_id="alice",
                source_type="whatsapp", conversation_token=group,
            )
            db.set_task_confirmation(conn, task_id, "Sure?")
        cookies = await _login(client)
        resp = await client.post(
            f"/istota/api/chat/tasks/{task_id}/cancel", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text
        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_id).status != "pending_confirmation"

    async def test_stopping_a_running_phone_task_is_still_allowed(
        self, client, db_path, tmp_path,
    ):
        task_id = self._park(db_path, tmp_path, status="running")
        cookies = await _login(client)
        resp = await client.post(
            f"/istota/api/chat/tasks/{task_id}/cancel", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        with db.get_db(db_path) as conn:
            assert conn.execute(
                "SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()[0] == 1


@web_only
class TestTheTextedTurn:
    async def test_history_marks_the_surface(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms", text="texted in").room_token
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[sms]["id"]
        resp = await client.get(
            f"/istota/api/chat/rooms/{room_id}/messages", cookies=cookies,
        )
        assert resp.status_code == 200
        rows = [m for m in resp.json()["messages"] if m["role"] == "user"]
        assert [(m["text"], m.get("via"), m.get("origin")) for m in rows] == [
            ("texted in", "sms", None),
        ]

    async def test_a_transcribed_voice_note_shows_its_words_and_no_chip(
        self, client, db_path, tmp_path,
    ):
        # ISSUE-613: the scheduler's rewrite, read back through the history
        # endpoint the web view of the WhatsApp room uses.
        config = _config(db_path, tmp_path)
        note = "/Users/alice/inbox/whatsapp_abc.ogg"
        stand_in = "Voice message (see attached audio)."
        with db.get_db(db_path) as conn:
            turn = record_phone_turn(
                conn, config, surface="whatsapp",
                surface_ref=whatsapp_conversation_token("alice"), user_id="alice",
                text=stand_in, channel_name="WhatsApp", attachments=[note],
            )
            db.replace_voice_notes_in_turn(
                conn, turn.task_id, stand_in=stand_in,
                transcript="Transcribed voice message: call the plumber",
                drop_indexes={0}, attachment_count=1,
            )
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[turn.room_token]["id"]
        resp = await client.get(
            f"/istota/api/chat/rooms/{room_id}/messages", cookies=cookies,
        )
        rows = [m for m in resp.json()["messages"] if m["role"] == "user"]
        assert [(m["text"], m.get("via"), m.get("attachments")) for m in rows] == [
            ("Transcribed voice message: call the plumber", "whatsapp", None),
        ]


class TestThePinnedDefaultAndRelays:
    def test_a_relay_never_lands_in_a_pinned_phone_room(self, db_path, tmp_path):
        from istota import user_profiles
        from istota.relay import destinations as relay_destinations
        from istota.relay.requests import RequestError

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            db.ensure_web_chat_handle(conn, "alice", sms, "SMS")
        user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
        user_profiles.update_profile(db_path, "alice", default_room=sms)
        with db.get_db(db_path) as conn:
            # The pin is the user's choice and still answers the lookup...
            assert db.default_web_room(conn, "alice").token == sms
            # ...but a question delivered there could never be answered.
            with pytest.raises(RequestError) as e:
                relay_destinations._room(conn, config, "alice")
            assert str(e.value) == "recipient_has_no_private_room"


class TestTheBellItem:
    def test_a_phone_question_is_not_answered_here(self, db_path, tmp_path):
        from istota.notifications.resolvers import confirmation
        from istota.notifications.sources import NotificationRow

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = _mint(conn, config, "sms", text="delete it").task_id
            db.set_task_confirmation(conn, task_id, "Delete the archive?")
            row = NotificationRow(
                id=1, user_id="alice", source=confirmation.SOURCE,
                dedup_key=confirmation.dedup_key(task_id), object_type="task",
                object_id=str(task_id), severity="action_needed", actionable=True,
                title="Sure?", body="",
            )
            view = confirmation.RESOLVER.resolve(config, conn, row)
        assert view is not None
        assert [a.method for a in view.actions] == ["LINK"]
        assert view.actions[0].href.endswith(f"/t/{task_id}")
        # A link answers nothing, so the row keeps its Dismiss.
        assert view.dismissible is True
        assert "Reply by SMS" in view.status_note
        # Where the text did not arrive, the owed push sends the user here (#638).
        assert "Delete the archive?" in view.body

    @staticmethod
    def _view(config, conn, task_id):
        from istota.notifications.resolvers import confirmation
        from istota.notifications.sources import NotificationRow

        row = NotificationRow(
            id=1, user_id="alice", source=confirmation.SOURCE,
            dedup_key=confirmation.dedup_key(task_id), object_type="task",
            object_id=str(task_id), severity="action_needed", actionable=True,
            title="Sure?", body="",
        )
        return confirmation.RESOLVER.resolve(config, conn, row)

    @pytest.mark.parametrize("surface", ["sms", "web"])
    def test_a_declared_action_leads_the_entry(self, db_path, tmp_path, surface):
        """#1345, on the by-text view and the buttons view alike."""
        from istota.confirmations import trace_with_gate

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            if surface == "sms":
                task_id = _mint(conn, config, "sms", text="delete it").task_id
            else:
                task_id = db.create_task(conn, prompt="tidy", user_id="alice",
                                         source_type="web")
            db.set_task_confirmation(
                conn, task_id, "Delete five, or all six?",
                execution_trace=trace_with_gate(
                    None, None, prompt="Delete five, or all six?",
                    action="Delete the five <b>finished</b> files",
                ),
            )
            view = self._view(config, conn, task_id)
        assert view.body.startswith(
            "Delete five, or all six?\n\n"
            "Approval asked for: Delete the five <b>finished</b> files"
        )
        assert ("confirm" in {a.id for a in view.actions}) == (surface == "web")

    def test_a_park_without_one_reads_as_before(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = db.create_task(conn, prompt="tidy", user_id="alice", source_type="web")
            db.set_task_confirmation(conn, task_id, "Delete the archive?")
            view = self._view(config, conn, task_id)
        assert view.body == "Delete the archive?"


@web_only
class TestAPreMintTask:
    async def test_a_task_on_the_hash_token_is_refused_too(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = db.create_task(
                conn, prompt="old question", user_id="alice", source_type="sms",
                conversation_token=sms_conversation_token("alice"),
            )
            db.set_task_confirmation(conn, task_id, "Sure?")
            _mint(conn, config, "sms")
        cookies = await _login(client)
        resp = await client.post(
            f"/istota/api/chat/tasks/{task_id}/confirm", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        decline = await client.post(
            f"/istota/api/chat/tasks/{task_id}/cancel", cookies=cookies, headers=ORIGIN,
        )
        assert decline.status_code == 409
        assert decline.json()["read_only"] is True


def _finish(conn, task_id):
    db.update_task_status(conn, task_id, "completed", result="done")


@web_only
class TestNoMemberIsAddedToAPhoneRoom:
    """A private phone thread has one reader. A second member would make it
    shared, and a shared phone room is answered, recorded into and backfilled
    by nothing (`routing.private_phone_room` refuses it), so the add is refused
    at the endpoint rather than left to break those three quietly."""

    async def test_an_add_to_a_private_phone_room_is_refused(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms").room_token
            wa = _mint(conn, config, "whatsapp").room_token
        cookies = await _login(client)
        rooms = await _rooms(client, cookies)
        for token in (sms, wa):
            resp = await client.post(
                f"/istota/api/chat/rooms/{rooms[token]['id']}/members",
                json={"user_id": "bob", "acknowledge_history": True},
                cookies=cookies, headers=ORIGIN,
            )
            assert resp.status_code == 409
            assert resp.json()["read_only"] is True
        with db.get_db(db_path) as conn:
            assert db.list_room_members(conn, sms) == ["alice"]
            assert db.list_room_members(conn, wa) == ["alice"]

    async def test_a_web_room_still_takes_a_member(self, client, db_path, tmp_path):
        """The control: the refusal is about phone rooms, not every room."""
        with db.get_db(db_path) as conn:
            web = db.create_web_chat_room(conn, "alice", "general").token
        cookies = await _login(client)
        rooms = await _rooms(client, cookies)
        resp = await client.post(
            f"/istota/api/chat/rooms/{rooms[web]['id']}/members",
            json={"user_id": "bob", "acknowledge_history": True},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 201, resp.json()


@web_only
class TestAWhatsAppGroupsMembersAreTheGroups:
    """#1367: a member added from web read the group unseen by it. Who is in a
    group's room is decided in WhatsApp, as a Talk room's is in Talk."""

    def _room(self, conn, *, in_group=("alice", "bob"), web_only=()):
        token = _group_room(conn)
        for user in in_group:
            db.add_room_member(conn, token, user, acknowledged=True)
            db.upsert_room_participant(
                conn, room_token=token, surface="whatsapp",
                surface_ref=f"{user}@s.whatsapp.net", kind="principal", user_id=user,
            )
        for user in web_only:
            db.add_web_room_member(conn, token, user)
        return token

    async def _url(self, client, cookies, token):
        return f"/istota/api/chat/rooms/{(await _rooms(client, cookies))[token]['id']}/members"

    async def test_an_add_is_refused(self, client, db_path, tmp_path):
        with db.get_db(db_path) as conn:
            token = self._room(conn, in_group=("alice",))
        cookies = await _login(client)
        url = await self._url(client, cookies, token)
        resp = await client.post(
            url, json={"user_id": "bob", "acknowledge_history": True},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        assert "managed in WhatsApp" in resp.json()["error"]
        with db.get_db(db_path) as conn:
            assert db.list_room_members(conn, token) == ["alice"]

    async def test_the_listing_offers_nobody_the_groups_members(
        self, client, db_path, tmp_path,
    ):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
        cookies = await _login(client)
        body = (await client.get(await self._url(client, cookies, token), cookies=cookies)).json()
        assert body["whatsapp_group"] is True and body["can_manage"] is False
        assert [m["removable"] for m in body["members"]] == [False, False]

    async def test_someone_in_the_group_is_not_removed_from_web(
        self, client, db_path, tmp_path,
    ):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
        cookies = await _login(client)
        url = await self._url(client, cookies, token)
        resp = await client.delete(f"{url}/bob", cookies=cookies, headers=ORIGIN)
        assert resp.status_code == 409
        with db.get_db(db_path) as conn:
            assert db.is_room_member(conn, token, "bob")

    async def test_the_creator_can_remove_someone_the_group_does_not_list(
        self, client, db_path, tmp_path,
    ):
        """The way out while a roster cannot say who is who (a LID-only entry)."""
        with db.get_db(db_path) as conn:
            token = self._room(conn, in_group=("alice",), web_only=("bob",))
        cookies = await _login(client)
        url = await self._url(client, cookies, token)
        body = (await client.get(url, cookies=cookies)).json()
        assert {m["user_id"]: m["removable"] for m in body["members"]} == {
            "alice": False, "bob": True}
        resp = await client.delete(f"{url}/bob", cookies=cookies, headers=ORIGIN)
        assert resp.status_code == 204

    async def test_a_member_from_the_group_still_reads_the_room(
        self, client, db_path, tmp_path,
    ):
        with db.get_db(db_path) as conn:
            token = self._room(conn)
        cookies = await _login(client, "bob")
        room = (await _rooms(client, cookies))[token]
        assert room["read_only"] is True
        resp = await client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies)
        assert resp.status_code == 200


@web_only
class TestDeletingAPhoneRoom:
    """Deleting a phone room deletes its history, the pre-room tasks on its
    alias included. What it may not do is delete an unfinished one."""

    async def _delete(self, client, cookies, token):
        rooms = await _rooms(client, cookies)
        return await client.delete(
            f"/istota/api/chat/rooms/{rooms[token]['id']}",
            cookies=cookies, headers=ORIGIN,
        )

    async def test_an_unfinished_task_on_the_alias_refuses_the_delete(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            old = db.create_task(
                conn, prompt="still going", user_id="alice", source_type="sms",
                conversation_token=sms_conversation_token("alice"),
            )
            minted = _mint(conn, config, "sms")
            _finish(conn, minted.task_id)
            sms = minted.room_token
        cookies = await _login(client)
        resp = await self._delete(client, cookies, sms)
        assert resp.status_code == 409
        with db.get_db(db_path) as conn:
            assert db.get_task(conn, old) is not None
            assert db.get_room(conn, sms) is not None

    def test_both_busy_counts_see_the_alias(self, db_path, tmp_path):
        """The delete runs two guards, the caller's own tasks and every
        member's; each has to see a task on the alias on its own."""
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            db.create_task(
                conn, prompt="still going", user_id="alice", source_type="sms",
                conversation_token=sms_conversation_token("alice"),
            )
            minted = _mint(conn, config, "sms")
            _finish(conn, minted.task_id)
            assert db.count_active_room_tasks(conn, minted.room_token) == 1
            assert db.count_active_web_tasks(conn, minted.room_token, "alice") == 1
            assert db.count_active_web_tasks(conn, minted.room_token, "bob") == 0

    async def test_a_finished_history_is_deleted_and_its_alias_stays_dead(
        self, client, db_path, tmp_path,
    ):
        """The existing behaviour, kept: a completed alias history goes with
        the room. And the alias is a tombstone afterwards, so the room the
        next text mints cannot reach anything left under the old token."""
        config = _config(db_path, tmp_path)
        hash_token = sms_conversation_token("alice")
        with db.get_db(db_path) as conn:
            old = db.create_task(
                conn, prompt="long ago", user_id="alice", source_type="sms",
                conversation_token=hash_token,
            )
            _finish(conn, old)
            minted = _mint(conn, config, "sms")
            _finish(conn, minted.task_id)
            sms = minted.room_token
        cookies = await _login(client)
        resp = await self._delete(client, cookies, sms)
        assert resp.status_code == 200
        with db.get_db(db_path) as conn:
            assert db.get_task(conn, old) is None
            assert db.get_room(conn, sms) is None
            again = _mint(conn, config, "sms", text="hello again").room_token
            assert again != sms
            assert db.room_ref_tokens(conn, again, include_surface_refs=False) == [again]
            # The hash names the deleted room still, and so names no room.
            assert db._canonical_room_token(conn, hash_token, cross_surface=False) == hash_token


def _mint_email(conn, config, user="alice"):
    """The user's private email room (email on rooms, stage 3), as the poller
    records its first mail."""
    from istota.transport.email import email_conversation_token

    return record_phone_turn(
        conn, config, surface="email", surface_ref=email_conversation_token(user),
        user_id=user, text="first mail", channel_name="Email",
    )


def _email_thread_room(conn, host="alice", root="<root@example.com>"):
    room = db.register_bound_room(conn, host, origin="email", name="Dinner",
                                  surface="email", surface_ref=root)
    return room.token


class TestThePrivateEmailRoom:
    """Read-only in web like a phone thread: a web send would not go by mail.
    An email thread room is not this and is not badged, though it is read-only
    for its own reason (`tests/test_email_thread_read_only.py`)."""

    def test_the_predicates(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            private = _mint_email(conn, config).room_token
            thread = _email_thread_room(conn)
            assert phone_room(conn, private) == ("email", False)
            assert phone_transcript_surface(conn, private) == "email"
            assert phone_room(conn, thread) is None
            assert phone_transcript_surface(conn, thread) is None

    def test_it_is_never_the_default_room(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            private = _mint_email(conn, config).room_token
            db.ensure_web_chat_handle(conn, "alice", private, "Email")
            assert db.default_web_room(conn, "alice") is None
            assert not db.is_private_room_of(conn, private, "alice")

    @web_only
    async def test_the_listing_marks_it_read_only(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            private = _mint_email(conn, config).room_token
            thread = _email_thread_room(conn)
        rooms = await _rooms(client, await _login(client))
        assert (rooms[private]["phone_surface"], rooms[private]["read_only"],
                rooms[private]["phone_group"]) == ("email", True, False)
        # A thread room is read-only too (hidden-email-threads, stage 1), but
        # is not badged as a phone transcript: `email_thread` says which it is.
        assert (rooms[thread]["phone_surface"], rooms[thread]["read_only"],
                rooms[thread]["email_thread"]) == (None, True, True)

    @web_only
    async def test_a_web_send_is_refused(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            private = _mint_email(conn, config).room_token
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[private]["id"]
        resp = await client.post(
            f"/istota/api/chat/rooms/{room_id}/messages",
            json={"text": "hello from web"}, cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        body = resp.json()
        assert body["read_only"] is True
        assert "Reply by email" in body["error"]
        with db.get_db(db_path) as conn:
            assert [r["body"] for r in conn.execute(
                "SELECT body FROM messages WHERE room_token = ?", (private,),
            )] == ["first mail"]


# ---------------------------------------------------------------------------
# Who answers a park (#1127, Design 5)
# ---------------------------------------------------------------------------


def _bell(config, conn, task_id):
    from istota.notifications.resolvers import confirmation
    from istota.notifications.sources import NotificationRow

    row = NotificationRow(
        id=1, user_id="alice", source=confirmation.SOURCE,
        dedup_key=confirmation.dedup_key(task_id), object_type="task",
        object_id=str(task_id), severity="warning", actionable=True,
        title="Waiting", body="",
    )
    return confirmation.RESOLVER.resolve(config, conn, row)


def _park_email(conn, config, prompt="Send the summary to the team?"):
    """An own-address mail's task, parked on a model-asked question in the
    private email room."""
    task_id = _mint_email(conn, config).task_id
    db.set_task_confirmation(conn, task_id, prompt)
    return task_id


class TestTheBugInThePrivateEmailRoom:
    """The private email room is not WhatsApp, and is not answered by text.

    Before the fix the bell told the user to reply by WhatsApp, showed no
    action, and the plain confirm route refused the task as read-only.
    """

    def test_the_bell_offers_confirm_and_discard(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = _park_email(conn, config)
            view = _bell(config, conn, task_id)
        assert view is not None
        assert "WhatsApp" not in view.body
        assert "Reply by" not in (view.status_note or "")
        actions = {a.id: a for a in view.actions}
        assert set(actions) == {"confirm", "discard", "open"}
        assert actions["confirm"].endpoint == f"/chat/tasks/{task_id}/confirm"
        assert actions["discard"].endpoint == f"/chat/tasks/{task_id}/cancel"
        assert actions["open"].href.endswith(f"/t/{task_id}")

    @web_only
    async def test_the_plain_route_confirms_it(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = _park_email(conn, config)
        cookies = await _login(client)
        resp = await client.post(
            f"/istota/api/chat/tasks/{task_id}/confirm", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text
        with db.get_db(db_path) as conn:
            assert db.get_task(conn, task_id).status == "pending"


def _relay_held(conn, config, *, token, source_type, name):
    """A room post parked on its owner's approval, then moved into ``token``.

    Held through the real web path, which a phone or email origin cannot take
    without a provider, and moved after: approval reads the request row and
    the task's preview, never the origin again.
    """
    from istota.relay import requests
    from istota.rooms import private_replies

    shared = db.create_web_chat_room(conn, "alice", f"{name} shared").token
    db.add_web_room_member(conn, shared, "bob")
    private = db.create_web_chat_room(conn, "alice", f"{name} private").token
    task_id = db.create_task(conn, user_id="alice", source_type="web", prompt="post it",
                             conversation_token=private, about_room_token=shared)
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
    private_replies.hold_room_post(conn, config, actor_user_id="alice", task_id=task_id,
                                   request_key=f"{name}-post", text="Thursday after 7")
    requests.park_question(conn, config, task=db.get_task(conn, task_id))
    conn.execute("UPDATE tasks SET source_type = ?, conversation_token = ? WHERE id = ?",
                 (source_type, token, task_id))
    assert db.get_task(conn, task_id).whatsapp_confirmation_request_id
    return task_id


def _parked_on(conn, token, source_type, prompt="Sure?"):
    task_id = db.create_task(conn, user_id="alice", source_type=source_type,
                             prompt="go", conversation_token=token)
    db.set_task_confirmation(conn, task_id, prompt)
    return task_id


def _digest(conn, task_id):
    from istota.relay.requests import text_hash

    return text_hash(db.get_task(conn, task_id).confirmation_prompt or "")


class TestAnsweredByText:
    def test_every_case(self, db_path, tmp_path):
        from istota import confirmations

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            whatsapp = _mint(conn, config, "whatsapp")
            db.set_task_confirmation(conn, whatsapp.task_id, "Sure?")
            sms = _mint(conn, config, "sms", text="delete it")
            db.set_task_confirmation(conn, sms.task_id, "Sure?")
            email = _park_email(conn, config)
            email_room = db.get_task(conn, email).conversation_token
            web = db.create_web_chat_room(conn, "alice", "web").token
            tasks = {
                "whatsapp": whatsapp.task_id,
                "sms": sms.task_id,
                "sms relay-held": _relay_held(conn, config, token=sms.room_token,
                                              source_type="sms", name="a"),
                "email": email,
                "email relay-held": _relay_held(conn, config, token=email_room,
                                                source_type="email", name="b"),
                "web": _parked_on(conn, web, "web"),
                "scheduled in the sms room": _parked_on(conn, sms.room_token, "scheduled"),
            }
            got = {name: confirmations.answered_by_text(conn, db.get_task(conn, ident))
                   for name, ident in tasks.items()}
        assert got == {
            "whatsapp": "whatsapp",
            "sms": "sms",
            "sms relay-held": None,
            "email": None,
            "email relay-held": None,
            "web": None,
            "scheduled in the sms room": None,
        }

    def test_weak_surface_may_approve_only_its_own_question(self, db_path, tmp_path):
        from istota import confirmations
        from istota.transport.sms import sms_conversation_token

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms", text="delete it")
            db.set_task_confirmation(conn, sms.task_id, "Sure?")
            held = _relay_held(conn, config, token=sms.room_token, source_type="sms", name="a")
            scheduled = _parked_on(conn, sms.room_token, "scheduled")
            # A task from before the mint still carries the hash token.
            pre_mint = _parked_on(conn, sms_conversation_token("alice"), "sms")

            def may(ident, surface="sms"):
                return confirmations.weak_surface_may_approve(
                    conn, db.get_task(conn, ident), surface)

            assert may(sms.task_id) is True
            assert may(pre_mint) is True
            assert may(held) is False
            assert may(scheduled) is False
            assert may(sms.task_id, "whatsapp") is False

    def test_neither_private_room_is_a_preview_room(self, db_path, tmp_path):
        """Design 5: the bell is where a relay-held park in the private email
        room or the SMS chat is approved, so neither may count as a room that
        shows its preview, or the bell would offer no Confirm."""
        from istota.rooms.private_replies import preview_rooms

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            sms = _mint(conn, config, "sms", text="delete it").room_token
            email_room = _mint_email(conn, config).room_token
            for ident in (
                _relay_held(conn, config, token=sms, source_type="sms", name="a"),
                _relay_held(conn, config, token=email_room, source_type="email", name="b"),
            ):
                assert preview_rooms(conn, db.get_task(conn, ident)) == []


class TestTheBellForAParkTheWebAnswers:
    def _confirm_action(self, config, conn, ident):
        view = _bell(config, conn, ident)
        assert view is not None
        assert "Reply by" not in (view.status_note or "")
        actions = {a.id: a for a in view.actions}
        assert "open" not in actions
        assert actions["confirm"].endpoint == f"/chat/tasks/{ident}/confirm/{_digest(conn, ident)}"
        assert actions["confirm"].detail_only is True
        assert actions["discard"].endpoint == f"/chat/tasks/{ident}/cancel"
        assert "\n\n> " in view.body and "UNTRUSTED" not in view.body
        assert "Thursday after 7" in view.body

    def test_a_relay_held_park_in_the_private_email_room(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            room = _mint_email(conn, config).room_token
            ident = _relay_held(conn, config, token=room, source_type="email", name="a")
            self._confirm_action(config, conn, ident)

    def test_a_relay_held_park_in_the_sms_chat(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            room = _mint(conn, config, "sms", text="hi").room_token
            ident = _relay_held(conn, config, token=room, source_type="sms", name="a")
            self._confirm_action(config, conn, ident)

    def test_a_whatsapp_park_is_unchanged(self, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            minted = _mint(conn, config, "whatsapp")
            db.set_task_confirmation(conn, minted.task_id, "Sure?")
            held = _relay_held(conn, config, token=minted.room_token,
                               source_type="whatsapp", name="a")
            for ident in (minted.task_id, held):
                view = _bell(config, conn, ident)
                assert {a.id for a in view.actions} <= {"open"}
                assert "Reply by WhatsApp" in view.status_note


@web_only
class TestTheRoutesForAParkTheWebAnswers:
    async def _post(self, client, cookies, path):
        return await client.post(f"/istota/api/chat/tasks/{path}", cookies=cookies,
                                 headers=ORIGIN)

    def _status(self, db_path, ident):
        with db.get_db(db_path) as conn:
            return db.get_task(conn, ident).status

    async def test_the_private_email_room(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            generic = _park_email(conn, config)
            room = db.get_task(conn, generic).conversation_token
            held = _relay_held(conn, config, token=room, source_type="email", name="a")
            declined_generic = _parked_on(conn, room, "email")
            declined_held = _relay_held(conn, config, token=room, source_type="email", name="b")
            digest = _digest(conn, held)
        cookies = await _login(client)
        resp = await self._post(client, cookies, f"{held}/confirm/{digest}")
        assert resp.status_code == 200, resp.text
        assert self._status(db_path, held) != "pending_confirmation"
        resp = await self._post(client, cookies, f"{generic}/confirm")
        assert resp.status_code == 200, resp.text
        for ident in (declined_generic, declined_held):
            resp = await self._post(client, cookies, f"{ident}/cancel")
            assert resp.status_code == 200, resp.text
            assert self._status(db_path, ident) == "cancelled"

    async def test_an_sms_relay_held_park(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            room = _mint(conn, config, "sms", text="hi").room_token
            held = _relay_held(conn, config, token=room, source_type="sms", name="a")
            declined = _relay_held(conn, config, token=room, source_type="sms", name="b")
            digest = _digest(conn, held)
        cookies = await _login(client)
        resp = await self._post(client, cookies, f"{held}/confirm/{'0' * 64}")
        assert resp.status_code == 409
        assert self._status(db_path, held) == "pending_confirmation"
        resp = await self._post(client, cookies, f"{held}/confirm/{digest}")
        assert resp.status_code == 200, resp.text
        assert self._status(db_path, held) != "pending_confirmation"
        resp = await self._post(client, cookies, f"{declined}/cancel")
        assert resp.status_code == 200, resp.text
        assert self._status(db_path, declined) == "cancelled"

    async def test_an_sms_tasks_own_question_stays_answered_by_text(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            minted = _mint(conn, config, "sms", text="delete it")
            db.set_task_confirmation(conn, minted.task_id, "Sure?")
            digest = _digest(conn, minted.task_id)
        cookies = await _login(client)
        for path in (f"{minted.task_id}/confirm", f"{minted.task_id}/confirm/{digest}",
                     f"{minted.task_id}/cancel"):
            resp = await self._post(client, cookies, path)
            assert resp.status_code == 409, path
            assert resp.json()["read_only"] is True
            assert "Reply by SMS" in resp.json()["error"]
        assert self._status(db_path, minted.task_id) == "pending_confirmation"

    async def test_a_whatsapp_park_is_unchanged(self, client, db_path, tmp_path):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            minted = _mint(conn, config, "whatsapp")
            db.set_task_confirmation(conn, minted.task_id, "Sure?")
            held = _relay_held(conn, config, token=minted.room_token,
                               source_type="whatsapp", name="a")
            digests = {ident: _digest(conn, ident) for ident in (minted.task_id, held)}
        cookies = await _login(client)
        for ident, digest in digests.items():
            for path in (f"{ident}/confirm", f"{ident}/confirm/{digest}", f"{ident}/cancel"):
                resp = await self._post(client, cookies, path)
                assert resp.status_code == 409, path
                assert "Reply by WhatsApp" in resp.json()["error"]
            assert self._status(db_path, ident) == "pending_confirmation"


@web_only
class TestTheChatCardFollowsAnsweredByText:
    """The chat page's card asks the question the bell and the routes ask
    (`confirmations.answered_by_text`), per task, from the payloads it already
    reads: the history's parked turn and the task stream's `confirmation`
    frame. A relay hold no private room previews carries the bell's digest,
    since the card's plain Confirm is refused outside a preview room."""

    def _confirmation_frame(self, conn, task_id):
        db.append_task_event(conn, task_id, "confirmation", {"prompt": "Sure?"})

    async def _frame(self, client, cookies, task_id):
        resp = await client.get(f"/istota/api/chat/tasks/{task_id}/events", cookies=cookies)
        assert resp.status_code == 200, resp.text
        frames = [e for e in resp.json()["events"] if e["kind"] == "confirmation"]
        assert len(frames) == 1
        return frames[0]["payload"]

    async def test_a_park_in_the_private_email_room_has_buttons(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = _park_email(conn, config)
            room = db.get_task(conn, task_id).conversation_token
        cookies = await _login(client)
        room_id = (await _rooms(client, cookies))[room]["id"]
        resp = await client.get(f"/istota/api/chat/rooms/{room_id}/messages", cookies=cookies)
        assert resp.status_code == 200, resp.text
        parked = [m for m in resp.json()["messages"]
                  if m.get("task_id") == task_id and m.get("confirmation")]
        assert len(parked) == 1
        assert "answered_by_text" in parked[0]
        assert parked[0]["answered_by_text"] is None
        assert "confirm_digest" not in parked[0]

    async def test_an_sms_tasks_own_question_is_answered_by_sms(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            minted = _mint(conn, config, "sms", text="delete it")
            db.set_task_confirmation(conn, minted.task_id, "Sure?")
            self._confirmation_frame(conn, minted.task_id)
        payload = await self._frame(client, await _login(client), minted.task_id)
        assert payload["answered_by_text"] == "sms"
        assert "confirm_digest" not in payload
        assert payload["prompt"] == "Sure?"
        assert "approval_action" not in payload

    async def test_a_declared_action_reaches_the_card_live_and_reloaded(
        self, client, db_path, tmp_path,
    ):
        """#1345: the task stream's frame and the history's parked turn both
        carry it, read off the live task when served."""
        from istota.confirmations import trace_with_gate

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            task_id = _park_email(conn, config)
            room = db.get_task(conn, task_id).conversation_token
            db.set_task_confirmation(
                conn, task_id, "Five, or all six?",
                execution_trace=trace_with_gate(None, None, prompt="Five, or all six?",
                                                action="Delete the five files"),
            )
            self._confirmation_frame(conn, task_id)
        cookies = await _login(client)
        payload = await self._frame(client, cookies, task_id)
        assert payload["approval_action"] == "Delete the five files"
        room_id = (await _rooms(client, cookies))[room]["id"]
        resp = await client.get(f"/istota/api/chat/rooms/{room_id}/messages", cookies=cookies)
        parked = [m for m in resp.json()["messages"]
                  if m.get("task_id") == task_id and m.get("confirmation")]
        assert [m.get("approval_action") for m in parked] == ["Delete the five files"]

    async def test_an_sms_relay_held_park_is_confirmed_with_the_bells_digest(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            room = _mint(conn, config, "sms", text="hi").room_token
            held = _relay_held(conn, config, token=room, source_type="sms", name="a")
            self._confirmation_frame(conn, held)
            digest = _digest(conn, held)
        cookies = await _login(client)
        payload = await self._frame(client, cookies, held)
        assert payload["answered_by_text"] is None
        assert payload["confirm_digest"] == digest
        # The digest the card carries is one the route takes.
        resp = await client.post(
            f"/istota/api/chat/tasks/{held}/confirm/{payload['confirm_digest']}",
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200, resp.text

    async def test_a_relay_held_park_in_the_private_email_room(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            room = _mint_email(conn, config).room_token
            held = _relay_held(conn, config, token=room, source_type="email", name="a")
            self._confirmation_frame(conn, held)
            digest = _digest(conn, held)
        payload = await self._frame(client, await _login(client), held)
        assert payload["answered_by_text"] is None
        assert payload["confirm_digest"] == digest

    async def test_a_whatsapp_park_is_answered_by_whatsapp(
        self, client, db_path, tmp_path,
    ):
        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            minted = _mint(conn, config, "whatsapp")
            db.set_task_confirmation(conn, minted.task_id, "Sure?")
            held = _relay_held(conn, config, token=minted.room_token,
                               source_type="whatsapp", name="a")
            for ident in (minted.task_id, held):
                self._confirmation_frame(conn, ident)
        cookies = await _login(client)
        for ident in (minted.task_id, held):
            payload = await self._frame(client, cookies, ident)
            assert payload["answered_by_text"] == "whatsapp"
            assert "confirm_digest" not in payload

    async def test_a_hold_its_private_room_previews_takes_the_plain_route(
        self, client, db_path, tmp_path,
    ):
        """A web task's hold has a preview room, so the card under that room's
        preview sends the room to the plain route, as before: no digest."""
        from istota.relay import requests
        from istota.rooms import private_replies

        config = _config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shared = db.create_web_chat_room(conn, "alice", "shared").token
            db.add_web_room_member(conn, shared, "bob")
            private = db.create_web_chat_room(conn, "alice", "private").token
            task_id = db.create_task(conn, user_id="alice", source_type="web",
                                     prompt="post it", conversation_token=private,
                                     about_room_token=shared)
            conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
            private_replies.hold_room_post(conn, config, actor_user_id="alice",
                                           task_id=task_id, request_key="post",
                                           text="Thursday after 7")
            requests.park_question(conn, config, task=db.get_task(conn, task_id))
            assert private_replies.preview_rooms(conn, db.get_task(conn, task_id))
            self._confirmation_frame(conn, task_id)
        payload = await self._frame(client, await _login(client), task_id)
        assert payload["answered_by_text"] is None
        assert "confirm_digest" not in payload
