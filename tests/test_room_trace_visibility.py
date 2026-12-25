"""What a later member sees of the answers from when a room was private (#1418).

The bot is already held to the transcript for that time
(`tests/test_room_shared_later.py`, #1395). These hold the people to it too: the
messages and final answers are the room's, and the steps, the text between them
and the rest of the trace stay with the person who was alone in it. Each case
goes through the route that answers the browser, with that person and an answer
from after the join as the controls.
"""
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.commands import dispatch
from istota.config import MemorySearchConfig
from istota.memory.sleep_cycle import gather_channel_data
from istota.transport.talk.inbound import _sync_talk_roster

from .support.rooms import plain_talk_room
from .test_audience_epochs import (
    ALICE,
    BOB,
    BOT,
    _cli_search,
    _db_context,
    _front_stage_task,
    _index_channel_turns,
)
from .test_room_authority import (
    ORIGIN,
    _login,
    client,  # noqa: F401 - the fixture; Bob is its only admin
    web_only,
)
from .test_room_shared_later import UNSHOWN, _backdate, _own_room, _turn

pytestmark = web_only
API = "/istota/api/chat"


def _join(conn, token, *people):
    for person in people:
        db.add_web_room_member(conn, token, person)


async def _open(client, person, token):  # noqa: F811
    """`(cookies, room id)` as the person's own room list gives them."""
    cookies = await _login(client, person)
    listing = await client.get(f"{API}/rooms", cookies=cookies)
    return cookies, {r["token"]: r["id"] for r in listing.json()["rooms"]}[token]


async def _answers(client, person, token, query=""):  # noqa: F811
    cookies, room_id = await _open(client, person, token)
    resp = await client.get(f"{API}/rooms/{room_id}/messages{query}", cookies=cookies)
    assert resp.status_code == 200
    return {m["task_id"]: m for m in resp.json()["messages"] if m["role"] == "assistant"}, resp


def _assert_only_the_answer(message, text):
    assert message["text"] == text
    assert message["segments"] == [{"kind": "text", "text": text}]
    assert "tools" not in message
    assert message["duration_seconds"] is None and message["model"] is None
    assert message["status"] == "completed"


def _with_model(conn, *task_ids):
    for ident in task_ids:
        conn.execute("UPDATE tasks SET model_used = 'the-model', started_at = created_at "
                     "WHERE id = ?", (ident,))


def _event(conn, task_id, seq, kind, payload):
    conn.execute("INSERT INTO task_events (task_id, seq, kind, payload) VALUES (?, ?, ?, ?)",
                 (task_id, seq, kind, json.dumps(payload)))


class TestTheTranscript:
    @pytest.mark.parametrize("later", ["carol", "bob"])  # Bob is an admin
    async def test_a_later_member_gets_the_answer_without_its_trace(self, client, later):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "when does it close?", "It closes friday.")
            _join(conn, token, "bob", "carol")
            after = _turn(conn, token, "and the keys?", "On monday.")
            _with_model(conn, before, after)
            # A delivery that failed after the answer was stored.
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (before,))

        answers, resp = await _answers(client, later, token)
        _assert_only_the_answer(answers[before], "It closes friday.")
        assert "when does it close?" in resp.text
        assert UNSHOWN in json.dumps(answers[after]["segments"])
        assert answers[after]["model"] == "the-model"

        own, _ = await _answers(client, "alice", token)
        assert UNSHOWN in json.dumps(own[before]["segments"])
        assert own[before]["model"] == "the-model"

    async def test_an_older_page_and_a_jump_are_cut_too(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "when does it close?", "It closes friday.")
            conn.execute("UPDATE messages SET created_at = datetime('now', '-1 day')")
            _join(conn, token, "bob")
        for query in ("?before_ts=2999-01-01 00:00:00&before_id=1",
                      "?before_ts=2999-01-01 00:00:00&before_id=1"
                      "&until_ts=2000-01-01 00:00:00&until_id=1"):
            answers, resp = await _answers(client, "bob", token, query)
            _assert_only_the_answer(answers[before], "It closes friday.")
            assert UNSHOWN not in resp.text
            assert UNSHOWN in (await _answers(client, "alice", token, query))[1].text

    async def test_an_answer_that_never_finished_shows_no_partial_text(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            failed = _turn(conn, token, "when does it close?", "", post=False)
            conn.execute("UPDATE tasks SET status = 'failed', error = ? WHERE id = ?",
                         (f"error {UNSHOWN}", failed))
            _join(conn, token, "bob")
        _, resp = await _answers(client, "bob", token)
        assert "when does it close?" in resp.text
        assert UNSHOWN not in resp.text
        assert UNSHOWN in (await _answers(client, "alice", token))[1].text

    async def test_a_task_with_no_recorded_audience_goes_by_who_was_there(self, client):  # noqa: F811
        """A job, and every task from before `tasks.audience`."""
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "", "The digest.", source="scheduled", audience=False)
            after = _turn(conn, token, "", "The second.", source="scheduled", audience=False)
            _join(conn, token, "bob")
            _backdate(conn, before)
            conn.execute("UPDATE tasks SET created_at = datetime('now', '+1 day') WHERE id = ?",
                         (after,))
        answers, _ = await _answers(client, "bob", token)
        _assert_only_the_answer(answers[before], "The digest.")
        assert UNSHOWN in json.dumps(answers[after])

    async def test_a_room_that_was_private_again_hides_that_time(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _join(conn, token, "bob")
            together = _turn(conn, token, "one", "First.")
            db.remove_room_member(conn, token, "bob")
            alone = _turn(conn, token, "two", "Second.")
            _join(conn, token, "bob")
        answers, _ = await _answers(client, "bob", token)
        assert UNSHOWN in json.dumps(answers[together])
        _assert_only_the_answer(answers[alone], "Second.")


class TestTheOtherRoomShapes:
    async def test_a_talk_room_read_in_the_web_app(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = plain_talk_room(conn, "alice", token="grp", name="Plans").canonical
            _sync_talk_roster(conn, config, token, [ALICE, BOT], baseline=True)
            before = _turn(conn, token, "one", "First.", source="talk")
            _sync_talk_roster(conn, config, token, [ALICE, BOB, BOT])
            db.add_room_member(conn, token, "bob")
            after = _turn(conn, token, "two", "Second.", source="talk")
        answers, _ = await _answers(client, "bob", token)
        _assert_only_the_answer(answers[before], "First.")
        assert UNSHOWN in json.dumps(answers[after])
        assert UNSHOWN in json.dumps((await _answers(client, "alice", token))[0][before])

    async def test_a_whatsapp_group_read_in_the_web_app(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            db.add_room_binding(conn, token, "whatsapp", "120363000000000001@g.us")
            before = _turn(conn, token, "one", "First.", source="whatsapp")
            db.upsert_room_participant(
                conn, room_token=token, surface="whatsapp", surface_ref="100000000000001@lid",
                kind="principal", user_id="bob",
            )
            db.add_room_member(conn, token, "bob")
            after = _turn(conn, token, "two", "Second.", source="whatsapp")
        answers, _ = await _answers(client, "bob", token)
        _assert_only_the_answer(answers[before], "First.")
        assert UNSHOWN in json.dumps(answers[after])


class TestTheRowsAcrossRooms:
    @pytest.fixture
    def shared(self, client):  # noqa: F811
        with db.get_db(client.istota_config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "when does it close?", "It closes friday.")
            message = db.get_turn_message_id(conn, token, before, "assistant")
            _join(conn, token, "bob")
            db.set_message_starred(conn, message, "bob", True)
            db.set_message_starred(conn, message, "alice", True)
        return before

    @pytest.mark.parametrize("path", [
        f"{API}/messages?view=all", f"{API}/messages?view=starred", f"{API}/events?since_id=0",
    ])
    async def test_the_panes_and_the_event_snapshot(self, client, shared, path):  # noqa: F811
        resp = await client.get(path, cookies=await _login(client, "bob"))
        rows = resp.json().get("messages") or resp.json().get("events")
        _assert_only_the_answer(
            next(m for m in rows if m["role"] == "assistant"), "It closes friday.")
        assert UNSHOWN not in resp.text
        own = await client.get(path, cookies=await _login(client, "alice"))
        assert UNSHOWN in own.text

    async def test_the_room_stream(self, client, shared, monkeypatch):  # noqa: F811
        import istota.webui.app as mod

        async def _once(_seconds):
            return False

        monkeypatch.setattr(mod.web_shutdown, "sleep_unless_shutdown", _once)
        resp = await client.get(f"{API}/stream?since_id=0", cookies=await _login(client, "bob"))
        assert "It closes friday." in resp.text
        assert UNSHOWN not in resp.text
        own = await client.get(f"{API}/stream?since_id=0", cookies=await _login(client, "alice"))
        assert UNSHOWN in own.text

    async def test_search_finds_the_answer_and_nothing_of_the_trace(self, client, shared):  # noqa: F811
        cookies = await _login(client, "bob")
        found = await client.get("/istota/api/search?q=friday&sources=chats", cookies=cookies)
        assert "friday" in found.text and UNSHOWN not in found.text
        none = await client.get("/istota/api/search?q=UNSHOWN&sources=chats", cookies=cookies)
        assert "friday" not in none.text


class TestTheTasksOwnRoutes:
    """Only the task's user and an admin get here, and an admin who is one of
    the room's later members is a member."""

    def _room(self, conn):
        token = _own_room(conn)
        before = _turn(conn, token, "one", "First.")
        _join(conn, token, "bob", "carol")
        after = _turn(conn, token, "two", "Second.")
        for ident in (before, after):
            _event(conn, ident, 1, "tool_start", {"description": UNSHOWN})
            _event(conn, ident, 2, "done", {"stop_reason": "completed"})
        return before, after

    @pytest.mark.parametrize("path", ["events", "stream"])
    async def test_events_and_stream(self, client, path):  # noqa: F811
        with db.get_db(client.istota_config.db_path) as conn:
            before, after = self._room(conn)
        bob = await _login(client, "bob")
        refused = await client.get(f"{API}/tasks/{before}/{path}", cookies=bob)
        assert refused.status_code == 403 and UNSHOWN not in refused.text
        assert UNSHOWN in (await client.get(f"{API}/tasks/{after}/{path}", cookies=bob)).text
        carol = await _login(client, "carol")
        assert (await client.get(f"{API}/tasks/{before}/{path}", cookies=carol)).status_code == 403
        alice = await _login(client, "alice")
        assert UNSHOWN in (await client.get(f"{API}/tasks/{before}/{path}", cookies=alice)).text

    async def test_the_admin_page_keeps_its_view(self, client):  # noqa: F811
        with db.get_db(client.istota_config.db_path) as conn:
            before, _ = self._room(conn)
        resp = await client.get(f"/istota/api/admin/tasks/{before}/events",
                                cookies=await _login(client, "bob"))
        assert UNSHOWN in resp.text

    @pytest.mark.parametrize("left", ["user", "assistant", None])
    async def test_a_mail_turn_goes_by_the_room_its_mail_is_in(self, client, left):  # noqa: F811
        """An email task's token names its thread, not a room."""
        with db.get_db(client.istota_config.db_path) as conn:
            token = _own_room(conn)
            ident = db.create_task(conn, user_id="alice", source_type="email",
                                   prompt="mail", conversation_token="thread-hash")
            if left:  # the other half was deleted
                db.store_turn_message(conn, token, role=left, body="mail", task_id=ident,
                                      origin_surface="email")
            _event(conn, ident, 1, "tool_start", {"description": UNSHOWN})
            _backdate(conn, ident)
            _join(conn, token, "bob")
        resp = await client.get(f"{API}/tasks/{ident}/events", cookies=await _login(client, "bob"))
        assert resp.status_code == 403

    async def test_retry_quotes_nothing_to_an_admin(self, client):  # noqa: F811
        with db.get_db(client.istota_config.db_path) as conn:
            token = _own_room(conn)
            failed = _turn(conn, token, f"prompt {UNSHOWN}", "", shown_prompt="q", post=False)
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (failed,))
            _join(conn, token, "bob")
        url = f"{API}/tasks/{failed}/retry"
        refused = await client.post(url, json={"mode": "resume"}, headers=ORIGIN,
                                    cookies=await _login(client, "bob"))
        assert refused.status_code == 403 and UNSHOWN not in refused.text
        own = await client.post(url, json={"mode": "resume"}, headers=ORIGIN,
                                cookies=await _login(client, "alice"))
        assert own.status_code == 200


class TestWhatIsRecordedAsPrivate:
    async def test_a_retry_while_alone_is_private(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _join(conn, token, "carol")
            failed = _turn(conn, token, "q", "", post=False)
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (failed,))
            db.remove_room_member(conn, token, "carol")
        resp = await client.post(f"{API}/tasks/{failed}/retry", headers=ORIGIN,
                                 cookies=await _login(client, "alice"))
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, resp.json()["task_id"]).audience == "private"

    @pytest.mark.parametrize("shared_after", [True, False])
    def test_what_follows_a_turn(self, client, shared_after):  # noqa: F811
        """What follows a private turn stays private, whoever joined since;
        what follows a shared one goes by who is there."""
        from istota.rooms.policy import follow_on_audience
        with db.get_db(client.istota_config.db_path) as conn:
            token = _own_room(conn)
            alone = db.get_task(conn, _turn(conn, token, "a", "b"))
            _join(conn, token, "bob")
            together = db.get_task(conn, _turn(conn, token, "c", "d"))
            if not shared_after:
                db.remove_room_member(conn, token, "bob")
            assert follow_on_audience(conn, alone) == "private"
            assert follow_on_audience(conn, together) == (
                "principals" if shared_after else "private")

    def test_a_talk_turn_whose_roster_could_not_be_read(self, client):  # noqa: F811
        """The poller then says "group", which is a guess, not a reader."""
        from istota.transport import record_inbound
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = plain_talk_room(conn, "alice", token="grp", name="Plans").canonical
            sent = record_inbound(conn, config, surface="talk", surface_ref="grp",
                                  user_id="alice", text="q", is_group_chat=True,
                                  addressed_to_bot=True)
            task = db.get_task(conn, sent.task_id)
            assert task.is_group_chat and task.audience == "private"
            db.add_room_member(conn, token, "bob")
            assert db.turns_hidden_from(conn, token, "bob", [task.id]) == {task.id}


class TestTheCommandsAMemberTypes:
    async def test_an_export_without_stored_turns(self, client):  # noqa: F811
        """A room whose turns are not all stored exports from the task rows,
        which hold the raw prompt and result."""
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _turn(conn, token, f"wrapped {UNSHOWN}", f"raw {UNSHOWN}",
                  shown_prompt="the question", shown_result="the answer")
            _turn(conn, token, "check", f"NO_ACTION: {UNSHOWN}", post=False)
            _join(conn, token, "bob")
        exported = {}
        for person in ("bob", "alice"):
            await dispatch(config, person, token, "!export", surface="web")
            folder = config.workspace_path / "Users" / person
            exported[person] = "".join(p.read_text() for p in folder.rglob("*.md"))
        assert "the question" in exported["bob"] and "the answer" in exported["bob"]
        assert UNSHOWN not in exported["bob"]
        assert UNSHOWN in exported["alice"]


class TestTheOneWhoIsLeft:
    """Alice leaves, and the room is private again, but not the same person's:
    what was hers alone stays hidden from Bob."""

    def _room(self, conn):
        token = _own_room(conn)
        ident = _turn(conn, token, f"cottonwood {UNSHOWN}", "It is filed.",
                      shown_prompt="cottonwood permit")
        _index_channel_turns(conn, token, ((ident, f"cottonwood {UNSHOWN}"),))
        _join(conn, token, "bob")
        db.remove_room_member(conn, token, "alice")
        assert not db.room_is_shared(conn, token)
        return token, ident

    async def test_the_transcript_and_the_search_command(self, client):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token, ident = self._room(conn)
        answers, _ = await _answers(client, "bob", token)
        _assert_only_the_answer(answers[ident], "It is filed.")
        found = await dispatch(config, "bob", token, "!search cottonwood", surface="web")
        assert UNSHOWN not in found.text

    def test_the_bot_tells_him_nothing_more(self, client, monkeypatch):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token, _ = self._room(conn)
            asking = _front_stage_task(conn, token, user="bob")
            context = _db_context(config, conn, asking)
        assert "It is filed." in context and UNSHOWN not in context
        found = _cli_search(monkeypatch, config, "bob", token, asking.id, "cottonwood")
        assert not any(UNSHOWN in text for text in found)

    @pytest.mark.parametrize("who", ["one", "several", "nobody", "a guest"])
    def test_the_nightly_notes_hold_what_the_transcript_shows(self, client, who):  # noqa: F811
        """No task's user to ask about here, so it goes by who is left, and
        with nobody to name it is cut."""
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            token, _ = self._room(conn)
            bobs = _turn(conn, token, f"and the shed {UNSHOWN}-BOB", "Filed too.", user="bob",
                         shown_prompt="and the shed")
            if who == "several":
                _join(conn, token, "carol")
            elif who != "one":
                db.remove_room_member(conn, token, "bob")
            if who == "a guest":
                db.upsert_room_participant(conn, room_token=token, surface="talk",
                                           surface_ref="guest-1", kind="guest")
            data = gather_channel_data(config, conn, token, 24, None)
        assert "cottonwood permit" in data and "It is filed." in data
        assert "and the shed" in data and f"Task {bobs} " in data
        # Bob's own turn from when he was alone is his, while he is.
        assert data.count(UNSHOWN) == (1 if who == "one" else 0)
        assert (f"{UNSHOWN}-BOB" in data) is (who == "one")

    @pytest.mark.parametrize("shape", ["web", "talk"])
    def test_the_nightly_notes_of_a_room_never_shared_are_uncut(self, client, shape):  # noqa: F811
        config = client.istota_config
        with db.get_db(config.db_path) as conn:
            if shape == "web":
                token = _own_room(conn)
            else:
                token = plain_talk_room(conn, "alice", token="mine", name="Plans").canonical
                _sync_talk_roster(conn, config, token, [ALICE, BOT], baseline=True)
            _turn(conn, token, f"wrapped {UNSHOWN}", "Noted.", shown_prompt="the question")
            _turn(conn, token, "check", f"NO_ACTION: {UNSHOWN}", source="scheduled",
                  post=False, audience=False)
            data = gather_channel_data(config, conn, token, 24, None)
        assert data.count(UNSHOWN) == 2

    def test_recall_finds_only_what_the_transcript_shows(self, client):  # noqa: F811
        from istota.executor import _recall_memories
        config = client.istota_config
        config.memory_search = MemorySearchConfig(enabled=True, auto_recall=True)

        def recall(conn, person):
            task = _front_stage_task(conn, token, user=person, prompt="cottonwood")
            with patch("istota.memory.search._search_vec", return_value=[]):
                return _recall_memories(config, conn, task, task.prompt) or ""

        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            secret = _turn(conn, token, f"cottonwood {UNSHOWN}", "Noted.",
                           shown_prompt="the permit")
            shown = _turn(conn, token, "cottonwood permit", "Noted.")
            _index_channel_turns(conn, token, (
                (secret, f"cottonwood {UNSHOWN}"), (shown, "cottonwood permit")))
            assert UNSHOWN in recall(conn, "alice")
            _join(conn, token, "bob")
            db.remove_room_member(conn, token, "alice")
            left = recall(conn, "bob")
        assert "cottonwood permit" in left
        assert UNSHOWN not in left
