"""Per-message delete on the web chat surface (ISSUE-210).

- DELETE /istota/api/chat/messages/{id}   — hard delete, 404/409 semantics
- GET    /istota/api/chat/events          — deletion tail on the polling fallback
- Talk propagation                        — best-effort, never fails the delete
"""

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from istota import db
from istota.nextcloud.ocs import OcsError
from istota.config import Config, NextcloudConfig, SiteConfig, UserConfig, WebConfig

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

pytestmark = pytest.mark.skipif(
    not _has_web_deps, reason="web dependencies not installed",
)

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient

ORIGIN = {"origin": "https://example.com"}


def _make_config(tmp_path):
    db_path = tmp_path / "istota.db"
    db.init_db(db_path)
    return Config(
        db_path=db_path,
        workspace_path=tmp_path / "mount",
        # Talk propagation is gated on a configured Nextcloud — a standalone
        # install has no Talk to mirror a delete into.
        nextcloud=NextcloudConfig(
            url="https://cloud.example.com", username="bot", app_password="p",
        ),
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice"),
               "bob": UserConfig(display_name="Bob")},
        web=WebConfig(
            enabled=True, port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="s",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )


def _patch_app(config):
    import istota.webui.app as mod
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    return mod.app


async def _login(client, username):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(
        return_value={"user_id": username},
    )
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


@pytest.fixture
async def chat_client(tmp_path):
    config = _make_config(tmp_path)
    app = _patch_app(config)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_bg_tasks():
    import istota.webui.app as mod
    mod._bg_tasks.clear()
    yield
    mod._bg_tasks.clear()


async def _drain_bg():
    """Talk propagation is fire-and-forget, so it is still pending when the
    response lands. Every assertion about it has to wait for it."""
    import istota.webui.app as mod
    while mod._bg_tasks:
        await asyncio.gather(*list(mod._bg_tasks))


def _db_path():
    import istota.webui.app as mod
    return mod._config.db_path


async def _default_room(client, cookies):
    resp = await client.get("/istota/api/chat/rooms", cookies=cookies)
    return resp.json()["rooms"][0]


def _add_msg(token, *, role="assistant", body="hello", origin="web",
             task_id=None, external_ids=None):
    with db.get_db(_db_path()) as conn:
        return db.add_message(
            conn, token, role=role, body=body, origin_surface=origin,
            task_id=task_id, external_ids=external_ids,
        )


class TestDeleteEndpoint:
    async def test_deletes_the_message(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        mid = _add_msg(room["token"])

        resp = await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "message_id": mid}
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is None

    async def test_requires_auth(self, chat_client):
        resp = await chat_client.delete(
            "/istota/api/chat/messages/1", headers=ORIGIN,
        )
        assert resp.status_code == 401

    async def test_rejects_a_foreign_origin(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        mid = _add_msg(room["token"])
        resp = await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies,
            headers={"origin": "https://evil.example"},
        )
        assert resp.status_code == 403
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is not None

    async def test_unknown_message_404(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.delete(
            "/istota/api/chat/messages/999999", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 404

    async def test_foreign_room_is_indistinguishable_from_missing(self, chat_client):
        # A 403 here would confirm the id exists; the star endpoint takes the
        # same line, and both must, or one becomes an id oracle for the other.
        alice = await _login(chat_client, "alice")
        alice_room = await _default_room(chat_client, alice)
        mid = _add_msg(alice_room["token"])

        bob = await _login(chat_client, "bob")
        resp = await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=bob, headers=ORIGIN,
        )
        assert resp.status_code == 404
        assert resp.json()["error"] == "message not found"
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is not None

    async def test_in_flight_turn_is_busy(self, chat_client):
        # The scheduler writes the assistant row at completion, so deleting a
        # running turn's row would have the delete silently undone.
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        with db.get_db(_db_path()) as conn:
            task_id = db.create_task(
                conn, "q", "alice", source_type="web",
                conversation_token=room["token"],
            )
            db.update_task_status(conn, task_id, "running")
        mid = _add_msg(room["token"], role="user", body="q", task_id=task_id)

        resp = await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is not None

    async def test_settled_turn_is_deletable(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        with db.get_db(_db_path()) as conn:
            task_id = db.create_task(
                conn, "q", "alice", source_type="web",
                conversation_token=room["token"],
            )
            db.update_task_status(conn, task_id, "completed", result="a")
        mid = _add_msg(room["token"], task_id=task_id)

        resp = await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200

    async def test_deleted_message_leaves_the_transcript(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        gone = _add_msg(room["token"], body="regrettable")
        kept = _add_msg(room["token"], body="fine")

        await chat_client.delete(
            f"/istota/api/chat/messages/{gone}", cookies=cookies, headers=ORIGIN,
        )
        resp = await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )
        bodies = [m.get("text") for m in resp.json()["messages"]]
        assert "regrettable" not in bodies
        assert "fine" in bodies
        assert kept  # the other row is untouched


def _turn(token, status, *, user_id="alice", question=True, **fields):
    """A web turn that ended in ``status``, its question in the store.

    An answer is stored only on success, so a failed or cancelled one lives on
    the task row alone. Returns ``(task_id, question's message id)``.
    """
    with db.get_db(_db_path()) as conn:
        task_id = db.create_task(
            conn, "do the thing", user_id, source_type="web",
            conversation_token=token,
        )
        db.update_task_status(conn, task_id, status, result="half an answer")
        for column, value in fields.items():
            conn.execute(
                f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, task_id),
            )
    mid = _add_msg(token, role="user", body="do the thing", task_id=task_id) if question else None
    return task_id, mid


async def _roles(client, cookies, room, task_id):
    resp = await client.get(
        f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
    )
    return [m["role"] for m in resp.json()["messages"] if m.get("task_id") == task_id]


class TestDeleteUnstoredAnswer:
    """A failed or interrupted turn's answer has no `messages` row to name."""

    @pytest.mark.parametrize("status", ["failed", "cancelled"])
    async def test_leaves_the_transcript_and_keeps_the_question(self, chat_client, status):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, _ = _turn(room["token"], status)
        assert await _roles(chat_client, cookies, room, task_id) == ["user", "assistant"]

        resp = await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        assert await _roles(chat_client, cookies, room, task_id) == ["user"]

    @pytest.mark.parametrize("status", ["running", "pending_confirmation"])
    async def test_unfinished_turn_is_busy(self, chat_client, status):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, _ = _turn(room["token"], status)

        resp = await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 409
        assert await _roles(chat_client, cookies, room, task_id) == ["user", "assistant"]

    async def test_a_stored_half_is_not_this_route_s(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, _ = _turn(room["token"], "completed")
        _add_msg(room["token"], body="done", task_id=task_id)

        for half in ("question", "answer"):
            resp = await chat_client.delete(
                f"/istota/api/chat/tasks/{task_id}/{half}", cookies=cookies, headers=ORIGIN,
            )
            assert resp.status_code == 404
        assert await _roles(chat_client, cookies, room, task_id) == ["user", "assistant"]

    async def test_a_question_whose_row_went_unrecorded_can_be_deleted(self, chat_client):
        # Deleted before the task was told, so it is drawn back with no id.
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, question = _turn(room["token"], "cancelled", answer_deleted=1)
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM messages WHERE id = ?", (question,))

        resp = await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )
        [row] = [m for m in resp.json()["messages"] if m.get("task_id") == task_id]
        assert row["role"] == "user" and row["unstored"] is True and "msg_id" not in row

        resp = await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/question", cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        assert await _roles(chat_client, cookies, room, task_id) == []

    async def test_a_running_turn_s_question_is_not_marked(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, _ = _turn(room["token"], "running", question=False)
        resp = await chat_client.get(
            f"/istota/api/chat/rooms/{room['id']}/messages", cookies=cookies,
        )
        rows = [m for m in resp.json()["messages"] if m.get("task_id") == task_id]
        assert rows and not any("unstored" in m for m in rows)

    async def test_another_users_turn_and_an_unknown_one_are_the_same_404(self, chat_client):
        cookies = await _login(chat_client, "alice")
        task_id, _ = _turn("bobs-room", "failed", user_id="bob", question=False)

        theirs = await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
        )
        unknown = await chat_client.delete(
            "/istota/api/chat/tasks/999999/answer", cookies=cookies, headers=ORIGIN,
        )
        assert theirs.status_code == unknown.status_code == 404
        assert theirs.json() == unknown.json()
        with db.get_db(_db_path()) as conn:
            row = conn.execute(
                "SELECT answer_deleted FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
        assert row["answer_deleted"] == 0

    async def test_rejects_a_foreign_origin(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, _ = _turn(room["token"], "failed")
        resp = await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies,
            headers={"origin": "https://evil.example"},
        )
        assert resp.status_code == 403

    async def test_a_deleted_question_does_not_come_back_off_the_task(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, question = _turn(room["token"], "failed")

        await chat_client.delete(
            f"/istota/api/chat/messages/{question}", cookies=cookies, headers=ORIGIN,
        )
        assert await _roles(chat_client, cookies, room, task_id) == ["assistant"]

        await chat_client.delete(
            f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
        )
        assert await _roles(chat_client, cookies, room, task_id) == []

    async def test_a_room_emptied_by_hand_stays_empty(self, chat_client):
        # With no stored turn left the page falls back to the task rows,
        # completed ones included.
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        task_id, question = _turn(room["token"], "completed")
        answer = _add_msg(room["token"], body="done", task_id=task_id)

        for mid in (question, answer):
            await chat_client.delete(
                f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
            )
        assert await _roles(chat_client, cookies, room, task_id) == []

    @pytest.mark.parametrize("status, fields, deleted", [
        ("failed", {"failure_notice_talk_id": 4242}, 4242),
        # Parked, approved, then failed: the question's post is not the notice.
        ("failed", {"talk_response_id": 77, "failure_notice_talk_id": 4242}, 4242),
        ("failed", {"talk_response_id": 77}, None),
        ("cancelled", {"talk_response_id": 77}, None),
    ])
    async def test_only_the_failure_notice_is_deleted_from_talk(
        self, chat_client, status, fields, deleted,
    ):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        with db.get_db(_db_path()) as conn:
            db.add_room_binding(conn, room["token"], "talk", "TALKROOM")
        task_id, _ = _turn(room["token"], status, **fields)

        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            resp = await chat_client.delete(
                f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        assert resp.status_code == 200
        if deleted:
            client.delete_message.assert_awaited_once_with("TALKROOM", deleted)
        else:
            client.delete_message.assert_not_awaited()

    @pytest.mark.parametrize("case", ["former member", "former member, running", "not drawn"])
    async def test_a_turn_the_caller_cannot_see_is_not_found(self, chat_client, case):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        status = "running" if case.endswith("running") else "failed"
        fields = {"source_type": "briefing"} if case == "not drawn" else {}
        task_id, _ = _turn(room["token"], status, failure_notice_talk_id=4242, **fields)
        with db.get_db(_db_path()) as conn:
            db.add_room_binding(conn, room["token"], "talk", "TALKROOM")
            if case != "not drawn":
                conn.execute(
                    "DELETE FROM room_members WHERE room_token = ? AND user_id = 'alice'",
                    (room["token"],),
                )

        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            resp = await chat_client.delete(
                f"/istota/api/chat/tasks/{task_id}/answer", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        assert resp.status_code == 404
        client.delete_message.assert_not_awaited()
        with db.get_db(_db_path()) as conn:
            assert conn.execute(
                "SELECT answer_deleted FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()[0] == 0


class TestTheBotForgetsADeletedTurn:
    """The other readers of a turn's task, which outlives its rows."""

    async def _delete(self, chat_client, cookies, *ids):
        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            for mid in ids:
                resp = await chat_client.delete(
                    f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
                )
                assert resp.status_code == 200
            await _drain_bg()

    def _readers(self, token):
        since = "2000-01-01 00:00:00"
        with db.get_db(_db_path()) as conn:
            return {
                "history": [m.id for m in db.get_conversation_history(conn, token)],
                "history from tasks": [
                    m.id for m in db._conversation_history_from_tasks(conn, token, None, 10, None)
                ],
                "previous": [m.id for m in db.get_previous_tasks(conn, token)],
                "channel memory": [
                    t.id for t in db.get_completed_channel_tasks_since(conn, token, since)
                ],
                "user memory": [t.id for t in db.get_completed_tasks_since(conn, "alice", since)],
            }

    @pytest.mark.parametrize("halves", ["both", "question", "answer"])
    async def test_no_reader_returns_it_and_the_rest_stays(self, chat_client, halves):
        cookies = await _login(chat_client, "alice")
        token = (await _default_room(chat_client, cookies))["token"]
        gone, question = _turn(token, "completed")
        answer = _add_msg(token, body="half an answer", task_id=gone)
        kept, _ = _turn(token, "completed")
        _add_msg(token, body="half an answer", task_id=kept)
        assert all(ids == [gone, kept] for ids in self._readers(token).values())

        await self._delete(chat_client, cookies, *{
            "both": (question, answer), "question": (question,), "answer": (answer,),
        }[halves])

        assert self._readers(token) == {k: [kept] for k in self._readers(token)}
        with db.get_db(_db_path()) as conn:
            # The room must not fall back to the task rows over a deleted answer.
            assert db._messages_caught_up(conn, token)

    async def test_a_turn_on_the_room_s_old_token_is_marked_and_not_backfilled(self, chat_client):
        cookies = await _login(chat_client, "alice")
        token = (await _default_room(chat_client, cookies))["token"]
        with db.get_db(_db_path()) as conn:
            conn.execute(
                "INSERT INTO room_token_migration (old_token, new_token, migrated_at) "
                "VALUES ('old', ?, datetime('now'))",
                (token,),
            )
        task_id, _ = _turn("old", "completed", question=False)
        with db.get_db(_db_path()) as conn:
            assert db.backfill_room_messages_from_tasks(conn, token, alias_owner="alice") == 2
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM messages WHERE task_id = ?", (task_id,))]

        await self._delete(chat_client, cookies, *ids)

        with db.get_db(_db_path()) as conn:
            assert db.backfill_room_messages_from_tasks(conn, token, alias_owner="alice") == 0
        assert self._readers(token)["history"] == []

    @pytest.mark.parametrize("one_row", [True, False], ids=["one-row", "a-row-each"])
    async def test_the_talk_cache_and_the_recall_index_drop_it(self, chat_client, one_row):
        from istota.memory.search import index_conversation

        cookies = await _login(chat_client, "alice")
        token = (await _default_room(chat_client, cookies))["token"]
        task_id, _ = _turn(token, "completed", question=False)
        question = _add_msg(
            token, role="user", body="do the thing", task_id=task_id, external_ids={"talk": "10"},
        )
        answer = _add_msg(token, body="done", task_id=task_id, external_ids={"talk": "12"})
        with db.get_db(_db_path()) as conn:
            db.add_room_binding(conn, token, "talk", "TALKROOM")
            # The answer went out as two posts, and only the last id is recorded.
            db.upsert_talk_messages(conn, "TALKROOM", [
                {"id": 10, "message": "do the thing"},
                {"id": 11, "message": "do", "referenceId": f"istota:task:{task_id}:result"},
                {"id": 12, "message": "ne", "referenceId": f"istota:task:{task_id}:result"},
                {"id": 13, "message": "unrelated"},
            ])
            room = f"channel:{token}"
            for namespace, room_too in (
                [("alice", room)] if one_row else [("alice", None), (room, None)]
            ):
                assert index_conversation(conn, namespace, task_id, "do the thing", "done",
                                          room_namespace=room_too) == 1

        await self._delete(chat_client, cookies, question, answer)

        with db.get_db(_db_path()) as conn:
            cached = db.get_cached_talk_messages(conn, "TALKROOM")
            assert [m["id"] for m in cached if not m["deleted"]] == [13]
            assert conn.execute("SELECT COUNT(*) FROM memory_chunks").fetchone()[0] == 0


class TestDeletionTailOnEvents:
    async def test_events_carries_the_deletion(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        mid = _add_msg(room["token"])
        await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
        )

        resp = await chat_client.get("/istota/api/chat/events", cookies=cookies)
        body = resp.json()
        assert [d["msg_id"] for d in body["deletions"]] == [mid]
        assert body["deletion_cursor"] > 0

    async def test_cursor_suppresses_a_replay(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        mid = _add_msg(room["token"])
        await chat_client.delete(
            f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
        )
        first = await chat_client.get("/istota/api/chat/events", cookies=cookies)
        cursor = first.json()["deletion_cursor"]

        again = await chat_client.get(
            f"/istota/api/chat/events?since_deletion_id={cursor}", cookies=cookies,
        )
        assert again.json()["deletions"] == []

    async def test_no_deletions_is_an_empty_tail(self, chat_client):
        cookies = await _login(chat_client, "alice")
        resp = await chat_client.get("/istota/api/chat/events", cookies=cookies)
        assert resp.json()["deletions"] == []
        assert resp.json()["deletion_cursor"] == 0


@contextlib.contextmanager
def _fake_talk_class(client):
    """Stand `client` in at `istota.nextcloud.talk.TalkClient`, the seam this path uses.

    `_delete_from_talk` builds both of its clients itself as of ISSUE-407 —
    patching `async_runtime.get_talk_client`, which is what these tests used to
    do, now stands in front of nothing. Three of the four were `assert_not_
    awaited` and so stayed green against a product reaching the real Nextcloud;
    the fourth is what caught it.
    """
    client.aclose = AsyncMock()
    with patch("istota.nextcloud.talk.TalkClient", return_value=client):
        yield client


class TestTalkPropagation:
    async def _bound_room(self, chat_client, cookies, talk_ref="TALKROOM"):
        room = await _default_room(chat_client, cookies)
        with db.get_db(_db_path()) as conn:
            db.add_room_binding(conn, room["token"], "talk", talk_ref)
        return room

    async def test_deletes_the_mirrored_talk_message(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await self._bound_room(chat_client, cookies)
        mid = _add_msg(room["token"], external_ids={"talk": "4242"})

        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            resp = await chat_client.delete(
                f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        assert resp.status_code == 200
        client.delete_message.assert_awaited_once_with("TALKROOM", 4242)

    async def test_web_only_room_never_calls_talk(self, chat_client):
        cookies = await _login(chat_client, "alice")
        room = await _default_room(chat_client, cookies)
        mid = _add_msg(room["token"])

        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            await chat_client.delete(
                f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        client.delete_message.assert_not_awaited()

    async def test_unmirrored_message_in_a_bound_room_never_calls_talk(
        self, chat_client,
    ):
        # No `talk` external id — the message never reached Talk, so there is
        # nothing there to delete and guessing an id would delete someone
        # else's message.
        cookies = await _login(chat_client, "alice")
        room = await self._bound_room(chat_client, cookies)
        mid = _add_msg(room["token"])

        client = MagicMock()
        client.delete_message = AsyncMock(return_value={})
        with _fake_talk_class(client):
            await chat_client.delete(
                f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        client.delete_message.assert_not_awaited()

    async def test_talk_failure_does_not_fail_the_delete(self, chat_client):
        # The web-side delete has already committed; reporting it as failed
        # would leave the user re-clicking a button that already worked.
        cookies = await _login(chat_client, "alice")
        room = await self._bound_room(chat_client, cookies)
        mid = _add_msg(room["token"], external_ids={"talk": "7"})

        client = MagicMock()
        client.delete_message = AsyncMock(side_effect=RuntimeError("talk down"))
        with _fake_talk_class(client):
            resp = await chat_client.delete(
                f"/istota/api/chat/messages/{mid}", cookies=cookies, headers=ORIGIN,
            )
            await _drain_bg()
        assert resp.status_code == 200
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is None

    async def test_an_unreadable_talk_answer_does_not_fail_the_delete(
        self, chat_client, caplog,
    ):
        """`delete_message` unwraps its answer since ISSUE-463, so a 2xx whose
        body is not an envelope now raises where it used to return the body.

        It lands in the same best-effort handler every other Talk fault does:
        the web-side delete stands, and the Talk leg is logged as an error
        rather than a refusal — the DELETE cleared `raise_for_status`, but a
        2xx carrying no envelope most likely came from something interposed,
        so whether Nextcloud saw it is open. That is the bucket the function's
        own comment reserves for exactly this.
        """
        cookies = await _login(chat_client, "alice")
        room = await self._bound_room(chat_client, cookies)
        mid = _add_msg(room["token"], external_ids={"talk": "7"})

        client = MagicMock()
        client.delete_message = AsyncMock(side_effect=OcsError(
            "delete message 7 in TALKROOM: JSON without an ocs envelope "
            "(HTTP 200)",
        ))
        with _fake_talk_class(client):
            with caplog.at_level("WARNING"):
                resp = await chat_client.delete(
                    f"/istota/api/chat/messages/{mid}",
                    cookies=cookies, headers=ORIGIN,
                )
                await _drain_bg()
        assert resp.status_code == 200
        with db.get_db(_db_path()) as conn:
            assert db.get_message_room(conn, mid) is None
        assert "ocs envelope" in caplog.text
