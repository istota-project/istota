"""What a question asked and how it was answered, after its task is gone.

The web transcript reads a turn's approval card from the task, and
`cleanup_old_tasks` deletes finished tasks. The clean-up leaves the record in
`messages.approval` first: on the answer, on the user's own message where the
question closed without one, and on the row a privately asked question was
previewed on.
"""
import json
import sqlite3

import pytest

from istota import confirmations, db
from istota.config import Config, UserConfig
from istota.rooms import approval_records

from .test_confirmation_outcome import ACTION, _ask, _park
from .test_private_park_card import (  # noqa: F401 - `client` is a fixture
    ORIGIN,
    _mod,
    _park_row,
    _private,
    _running,
    _shared,
    _system_rows,
    client,
)
from .test_web_chat import _login, _needs_web_deps


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(db_path=path, bot_name="Istota", users={"alice": UserConfig()})


def _say(conn, token, ident, text="send the invoice", author="alice"):
    return db.add_message(conn, token, role="user", body=text, origin_surface="web",
                          task_id=ident, author_user_id=author)


def _answer(conn, token, ident, text="Sent."):
    """The confirmed re-run finishing, as the scheduler stores it."""
    task = db.get_task(conn, ident)
    db.update_task_status(
        conn, ident, "completed", result=text,
        execution_trace=confirmations.trace_with_gate(
            task.execution_trace, json.dumps([{"type": "tool", "text": "sent"},
                                              {"type": "text", "text": text}])))
    return db.add_message(conn, token, role="assistant", body=text, origin_surface="web",
                          task_id=ident)


def _expire(conn, ident):
    """Put the finished task past retention and run the clean-up."""
    conn.execute("UPDATE tasks SET completed_at = datetime('now', '-9 days') WHERE id = ?",
                 (ident,))
    assert db.cleanup_old_tasks(conn, 7) >= 1
    assert db.get_task(conn, ident) is None


def _column(conn, msg_id):
    raw = conn.execute("SELECT approval FROM messages WHERE id = ?", (msg_id,)).fetchone()[0]
    return json.loads(raw) if raw else None


class TestTheMigration:
    def test_an_old_database_gains_the_column(self, tmp_path):
        path = tmp_path / "old.db"
        db.init_db(path)
        with sqlite3.connect(path) as conn:
            conn.execute("ALTER TABLE messages DROP COLUMN approval")
        db.init_db(path)
        db.init_db(path)
        with sqlite3.connect(path) as conn:
            assert "approval" in {r[1] for r in conn.execute("PRAGMA table_info(messages)")}


class TestWhatTheCleanUpKeeps:
    def test_an_answered_question_goes_on_the_answer(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _park(conn, token)
            question = _say(conn, token, ident)
            confirmations.approve(conn, db.get_task(conn, ident), config=config, by="web")
            answer = _answer(conn, token, ident)
            _expire(conn, ident)
            record = _column(conn, answer)
            assert _column(conn, question) is None
        assert record["user_id"] == "alice"
        # The question alone: the steps go with the task, as every turn's do.
        assert [e["type"] for e in record["trace"]] == ["gate"]
        assert record["trace"][0]["outcome"] == "approved"
        assert record["trace"][0]["text"] == "May I send it?"

    def test_an_unanswered_question_goes_on_the_users_message(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _park(conn, token)
            question = _say(conn, token, ident)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            _expire(conn, ident)
            record = _column(conn, question)
        assert record["status"] == "cancelled"
        assert record["trace"][0]["outcome"] == "declined"

    def test_a_turn_that_asked_nothing_keeps_nothing(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _running(conn, "alice", token)
            question = _say(conn, token, ident)
            answer = _answer(conn, token, ident)
            _expire(conn, ident)
            assert _column(conn, question) is None and _column(conn, answer) is None

    def test_a_deleted_half_does_not_come_back(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _park(conn, token)
            question = _say(conn, token, ident)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            assert db.delete_unstored_half(conn, ident, "alice", "assistant")
            _expire(conn, ident)
            assert _column(conn, question) is None

    def test_a_question_with_no_recorded_outcome_gets_one(self, config):
        """A task parked before outcomes were stored has bare gate entries."""
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _running(conn, "alice", token)
            question = _say(conn, token, ident)
            db.set_task_confirmation(conn, ident, "Two?", execution_trace=json.dumps([
                {"type": "gate", "text": "One?"}, {"type": "tool", "text": "x"},
                {"type": "gate", "text": "Two?"}]))
            db.cancel_task(conn, ident)
            _expire(conn, ident)
            gates = _column(conn, question)["trace"]
        assert [g["outcome"] for g in gates] == ["approved", "closed"]

    def test_a_removed_account_loses_the_question(self, config):
        """An account made later under the same id must not read it."""
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _park(conn, token)
            question = _say(conn, token, ident)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            _expire(conn, ident)
            approval_records.disown(conn, "alice")
            assert _column(conn, question)["user_id"] == db.REMOVED_USER


async def _messages(client, cookies, room):  # noqa: F811
    resp = await client.get(f"/istota/api/chat/rooms/{room.id}/messages", cookies=cookies)
    assert resp.status_code == 200
    return resp.json()["messages"]


async def _handle(client, cookies, token):  # noqa: F811
    """The caller's own handle for a room, which the listing makes."""
    from types import SimpleNamespace

    rooms = (await client.get("/istota/api/chat/rooms", cookies=cookies)).json()["rooms"]
    return SimpleNamespace(id=next(r["id"] for r in rooms if r["token"] == token))


@_needs_web_deps
class TestTheTranscript:
    async def test_a_refused_turn_keeps_its_card(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
            _say(conn, room.token, ident)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
        before = (await _messages(client, cookies, room))[-1]
        with db.get_db(_mod()._config.db_path) as conn:
            _expire(conn, ident)
        messages = await _messages(client, cookies, room)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        after = messages[-1]
        assert after["segments"] == [s for s in before["segments"] if s["kind"] == "gate"]
        assert after["segments"][0]["action"] == ACTION
        assert after["segments"][0]["answered_at"].endswith("Z")
        assert after["status"] == "cancelled" and after["created_at"] == before["created_at"]
        # Deletable by its task, and with no task left there is nothing to re-run.
        assert after["unstored"] is True and after["task_gone"] is True
        assert "task_gone" not in before

    async def test_an_approved_turn_keeps_its_card_in_every_view(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
            _say(conn, room.token, ident)
            confirmations.approve(conn, db.get_task(conn, ident), config=_mod()._config, by="web")
            _answer(conn, room.token, ident)
            _expire(conn, ident)
        answer = (await _messages(client, cookies, room))[-1]
        assert [s["kind"] for s in answer["segments"]] == ["gate", "text"]
        assert answer["segments"][0]["outcome"] == "approved"
        assert answer["segments"][1]["text"] == answer["text"] == "Sent."
        streamed = _mod()._room_events_batch("alice", 0)["events"][-1]
        assert streamed["segments"] == answer["segments"]

    async def test_a_kept_card_can_be_deleted(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
            _say(conn, room.token, ident)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            _expire(conn, ident)
        bob = await _login(client, "bob")
        for who, status in ((bob, 404), (cookies, 200), (cookies, 404)):
            resp = await client.delete(f"/istota/api/chat/tasks/{ident}/answer",
                                       cookies=who, headers=ORIGIN)
            assert resp.status_code == status
        assert [m["role"] for m in await _messages(client, cookies, room)] == ["user"]

    async def test_another_member_never_reads_the_question(self, client):  # noqa: F811
        with db.get_db(_mod()._config.db_path) as conn:
            token = _shared(conn)
            approved, declined = _park(conn, token), _park(conn, token)
            for ident in (approved, declined):
                _say(conn, token, ident)
            confirmations.approve(conn, db.get_task(conn, approved), config=_mod()._config, by="web")
            _answer(conn, token, approved)
            confirmations.decline(conn, db.get_task(conn, declined), by="web")
            for table, column in (("room_members", "created_at"), ("room_participants", "joined_at")):
                conn.execute(f"UPDATE {table} SET {column} = datetime('now', '-10 days')")
            conn.execute("UPDATE tasks SET completed_at = datetime('now', '-9 days')")
            assert db.cleanup_old_tasks(conn, 7) == 2
        cookies = await _login(client, "bob")
        room = await _handle(client, cookies, token)
        messages = await _messages(client, cookies, room)
        assert "May I send it?" not in json.dumps(messages) and ACTION not in json.dumps(messages)
        # The refused turn was never shown to a co-member, and still is not.
        (answer,) = [m for m in messages if m["role"] == "assistant"]
        assert answer["segments"][0] == {
            "kind": "gate", "text": confirmations.PRIVATE_GATE_TEXT, "outcome": "approved"}
        assert "May I send it?" not in json.dumps(_mod()._room_events_batch("bob", 0))

    async def test_a_member_who_joined_later_gets_the_answer_alone(self, client):  # noqa: F811
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
            question = _say(conn, room.token, ident)
            confirmations.approve(conn, db.get_task(conn, ident), config=_mod()._config, by="web")
            answer = _answer(conn, room.token, ident)
            conn.execute("UPDATE messages SET created_at = datetime('now', '-9 days') "
                         "WHERE id IN (?, ?)", (question, answer))
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-9 days')")
            db.add_web_room_member(conn, room.token, "bob")
            _expire(conn, ident)
        cookies = await _login(client, "bob")
        handle = await _handle(client, cookies, room.token)
        late = (await _messages(client, cookies, handle))[-1]
        assert [s["kind"] for s in late["segments"]] == ["text"]
        cookies = await _login(client, "alice")
        own = (await _messages(client, cookies, room))[-1]
        assert own["segments"][0]["text"] == "May I send it?"

    async def test_the_private_preview_keeps_each_decision(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            parent, private = _shared(conn), _private(conn)
            ident = _park(conn, parent, text="First?", action="one")
            _park_row(conn, private.token, ident, parent)
            confirmations.approve(conn, db.get_task(conn, ident), by="web")
            _ask(conn, ident, text="Second?", action="two",
                 prior=db.get_task(conn, ident).execution_trace)
            db.add_message(conn, private.token, role="system", body="Second?",
                           origin_surface="web", about_room_token=parent,
                           delivery_reference=f"private-confirmation:{ident}:def")
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
        async def approvals():
            rows = [m for m in await _messages(client, cookies, private) if m["role"] == "system"]
            return [r["approval"] for r in sorted(rows, key=lambda r: r["msg_id"])]

        before = await approvals()
        assert [a["outcome"] for a in before] == ["approved", "declined"]
        with db.get_db(_mod()._config.db_path) as conn:
            _expire(conn, ident)
        assert await approvals() == before


@_needs_web_deps
class TestAnAnswerThatCameTooLate:
    """A card can outlive its question, and must not claim a decision nobody took."""

    async def test_the_routes_say_how_the_question_closed(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            token = _private(conn).token
            expired, approved, declined = (_park(conn, token) for _ in range(3))
            conn.execute("UPDATE tasks SET updated_at = datetime('now', '-9 hours') WHERE id = ?",
                         (expired,))
            db.expire_stale_confirmations(conn, 120)
            confirmations.approve(conn, db.get_task(conn, approved), by="web")
            _answer(conn, token, approved)

        async def press(ident, verb):
            resp = await client.post(f"/istota/api/chat/tasks/{ident}/{verb}",
                                     cookies=cookies, headers=ORIGIN)
            assert resp.status_code == 200
            return resp.json()

        assert (await press(expired, "confirm"))["outcome"] == "expired"
        assert (await press(approved, "cancel"))["outcome"] == "approved"
        taken = await press(declined, "cancel")
        assert taken["outcome"] == "declined" and taken["answered_at"].endswith("Z")

    async def test_stopping_a_task_that_never_asked_names_no_outcome(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            ident = _running(conn, "alice", _private(conn).token)
        resp = await client.post(f"/istota/api/chat/tasks/{ident}/cancel",
                                 cookies=cookies, headers=ORIGIN)
        assert "outcome" not in resp.json()


@_needs_web_deps
class TestAQuestionAskedAgain:
    async def test_the_card_sits_under_the_question_that_is_open(self, client):  # noqa: F811
        """The same words reuse the first row, so the order of the rows is not
        the order of the questions."""
        from istota.rooms.private_replies import question_key

        cookies = await _login(client, "alice")
        trace = None
        with db.get_db(_mod()._config.db_path) as conn:
            parent, private = _shared(conn), _private(conn)
            ident = _running(conn, "alice", parent)
            for text in ("First?", "Second?", "First?"):
                if trace is not None:
                    confirmations.approve(conn, db.get_task(conn, ident), by="web")
                    trace = db.get_task(conn, ident).execution_trace
                trace = confirmations.trace_with_gate(
                    trace, "[]", prompt=text, private=True, asked=question_key(text))
                db.set_task_confirmation(conn, ident, text, execution_trace=trace)
                db.add_message(
                    conn, private.token, role="system", body=text, origin_surface="web",
                    about_room_token=parent,
                    delivery_reference=f"private-confirmation:{ident}:{question_key(text)}")
        rows = {r["text"]: r for r in _system_rows(
            {"messages": await _messages(client, cookies, private)})}
        assert rows["First?"]["confirmation"] is True and "approval" not in rows["First?"]
        assert "confirmation" not in rows["Second?"]
        assert rows["Second?"]["approval"]["outcome"] == "approved"


def test_an_approved_guest_proposal_keeps_its_question(config, monkeypatch):
    """Approving one completes the task on the spot, with nothing left to run."""
    from istota.relay import requests

    with db.get_db(config.db_path) as conn:
        ident = _park(conn, _private(conn).token)
        conn.execute("UPDATE tasks SET guest_participant_id = 1, "
                     "whatsapp_confirmation_request_id = 'r1' WHERE id = ?", (ident,))
        monkeypatch.setattr(requests, "approve_request", lambda *a, **k: None)
        columns = [r[1] for r in conn.execute("PRAGMA table_info(whatsapp_skill_requests)")]
        assert {"id", "request_key", "text"} <= set(columns)
        real = conn.execute
        real("DROP TABLE whatsapp_skill_requests")
        real("CREATE TABLE whatsapp_skill_requests (id, request_key, text, state, kind, task_id)")
        real("INSERT INTO whatsapp_skill_requests (id, request_key, text) VALUES (?, ?, ?)",
             ("r1", f"guest-reply-{ident}", "Thursday works"))
        confirmations.approve(conn, db.get_task(conn, ident), by="web")
        task = db.get_task(conn, ident)
    assert (task.status, task.result) == ("completed", "Thursday works")
    (gate,) = confirmations.gates_of(task.execution_trace)
    assert gate["outcome"] == "approved" and gate["answered_at"].endswith("Z")


def test_an_idle_poll_does_not_read_the_whole_log(config, monkeypatch):
    """The stream asks several times a second, from its cursor."""
    pytest.importorskip("fastapi")
    app = _mod()
    monkeypatch.setattr(app, "_config", config)
    with db.get_db(config.db_path) as conn:
        ident = _running(conn, "alice", _private(conn).token)
        last = [db.append_task_event(conn, ident, "text_delta", {"text": "x"})
                for _ in range(3)][-1]
    seen = []
    real = db.get_task_events
    monkeypatch.setattr(db, "get_task_events",
                        lambda conn, task_id, since=0, *a, **k: (
                            seen.append((since, k)), real(conn, task_id, since, *a, **k))[1])
    app._load_task_events(ident, last if isinstance(last, int) else 3, "alice")
    assert [since for since, _ in seen] == [last if isinstance(last, int) else 3]
