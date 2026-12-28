"""How a held question was settled, as the web transcript keeps it.

The stored trace's gate entry records the decision and its time when the
decision is made, so a reload draws the same card the live turn showed. The
three ways a question can close with nobody saying no (it expired, a newer
message replaced it, something else cancelled the task) are not shown as a
refusal.
"""
import json

import pytest

from istota import confirmations, db
from istota.config import Config, UserConfig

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

ACTION = "Send the invoice to billing@example.com"


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    return Config(db_path=path, bot_name="Istota", users={"alice": UserConfig()})


def _park(conn, token, *, text="May I send it?", action=ACTION, prior=None):
    ident = _running(conn, "alice", token)
    _ask(conn, ident, text=text, action=action, prior=prior)
    return ident


def _ask(conn, ident, *, text="May I send it?", action=ACTION, prior=None):
    trace = confirmations.trace_with_gate(
        prior, json.dumps([{"type": "tool", "text": "drafted"}]), prompt=text, action=action)
    db.set_task_confirmation(conn, ident, text, execution_trace=trace)


def _gate(conn, ident):
    return [e for e in json.loads(db.get_task(conn, ident).execution_trace)
            if e["type"] == "gate"][-1]


class TestTheStamp:
    def test_an_approval_is_recorded_with_its_time(self, config):
        with db.get_db(config.db_path) as conn:
            ident = _park(conn, _private(conn).token)
            confirmations.approve(conn, db.get_task(conn, ident), config=config, by="web")
            gate = _gate(conn, ident)
        assert gate["outcome"] == "approved"
        assert gate["answered_at"].endswith("Z")
        assert gate["action"] == ACTION

    def test_the_rerun_keeps_the_time(self, config):
        with db.get_db(config.db_path) as conn:
            ident = _park(conn, _private(conn).token)
            confirmations.approve(conn, db.get_task(conn, ident), config=config, by="web")
            stored = db.get_task(conn, ident).execution_trace
            at = _gate(conn, ident)["answered_at"]
        merged = json.loads(confirmations.trace_with_gate(stored, "[]"))
        assert merged[-1]["answered_at"] == at

    def test_a_refusal(self, config):
        with db.get_db(config.db_path) as conn:
            ident = _park(conn, _private(conn).token)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            assert _gate(conn, ident)["outcome"] == "declined"

    def test_a_newer_message_is_not_a_refusal(self, config):
        with db.get_db(config.db_path) as conn:
            token = _private(conn).token
            ident = _park(conn, token)
            ids: list[int] = []
            assert confirmations.cancel_for_conversation(
                conn, token, "alice", by="web", cancelled_ids=ids) == 1
            assert ids == [ident]
            assert _gate(conn, ident)["outcome"] == "superseded"

    def test_an_expiry_is_not_a_refusal(self, config):
        with db.get_db(config.db_path) as conn:
            ident = _park(conn, _private(conn).token)
            conn.execute("UPDATE tasks SET updated_at = datetime('now', '-9 hours') WHERE id = ?",
                         (ident,))
            assert [r["id"] for r in db.expire_stale_confirmations(conn, 120)] == [ident]
            assert _gate(conn, ident)["outcome"] == "expired"

    def test_a_second_question_does_not_reopen_the_first(self, config):
        with db.get_db(config.db_path) as conn:
            ident = _park(conn, _private(conn).token, text="First?")
            confirmations.approve(conn, db.get_task(conn, ident), config=config, by="web")
            _ask(conn, ident, text="Second?", prior=db.get_task(conn, ident).execution_trace)
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            gates = [e for e in json.loads(db.get_task(conn, ident).execution_trace)
                     if e["type"] == "gate"]
        assert [(g["text"], g["outcome"]) for g in gates] == [
            ("First?", "approved"), ("Second?", "declined")]

    def test_a_park_with_no_trace_is_answered_all_the_same(self, config):
        """A mail held at the door has no trace, and its answer must not fail."""
        with db.get_db(config.db_path) as conn:
            ident = _running(conn, "alice", _private(conn).token)
            db.set_task_confirmation(conn, ident, "Proceed?")
            confirmations.decline(conn, db.get_task(conn, ident), by="web")
            assert db.get_task(conn, ident).status == "cancelled"


@_needs_web_deps
class TestTheTranscript:
    async def _turn(self, client, cookies, room, ident):  # noqa: F811
        resp = await client.get(f"/istota/api/chat/rooms/{room.id}/messages", cookies=cookies)
        assert resp.status_code == 200
        return next(m for m in resp.json()["messages"]
                    if m["role"] == "assistant" and m["task_id"] == ident)

    async def test_a_refused_turn_says_what_was_asked_and_when(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
        opened = (await self._turn(client, cookies, room, ident))["segments"][-1]
        assert opened == {"kind": "gate", "text": "May I send it?", "action": ACTION}
        resp = await client.post(f"/istota/api/chat/tasks/{ident}/cancel",
                                 cookies=cookies, headers=ORIGIN)
        assert resp.status_code == 200
        gate = (await self._turn(client, cookies, room, ident))["segments"][-1]
        assert gate.pop("answered_at").endswith("Z")
        assert gate == {"kind": "gate", "text": "May I send it?", "action": ACTION,
                        "outcome": "declined"}

    async def test_an_expired_turn_says_it_once(self, client):  # noqa: F811
        """The card says it expired, so the task's error is not a line under it."""
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
            conn.execute("UPDATE tasks SET updated_at = datetime('now', '-9 hours') WHERE id = ?",
                         (ident,))
            db.expire_stale_confirmations(conn, 120)
        segments = (await self._turn(client, cookies, room, ident))["segments"]
        assert [s["kind"] for s in segments] == ["tool", "gate"]
        assert segments[-1]["outcome"] == "expired"

    async def test_the_replayed_question_carries_its_action_and_time(self, client):  # noqa: F811
        await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            ident = _park(conn, _private(conn).token)
            db.append_task_event(conn, ident, "confirmation", {"prompt": "May I send it?"})
            confirmations.approve(conn, db.get_task(conn, ident), config=_mod()._config, by="web")
        (event,) = [e for e in _mod()._load_task_events(ident, 0, "alice")
                    if e["kind"] == "confirmed"]
        assert event["payload"]["approval_action"] == ACTION
        assert event["payload"]["answered_at"].endswith("Z")
        (other,) = [e for e in _mod()._load_task_events(ident, 0, "bob")
                    if e["kind"] == "confirmed"]
        assert other["payload"] == {"prompt": confirmations.PRIVATE_GATE_TEXT}

    async def test_a_typed_answer_names_its_task_and_outcome(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        for text, outcome in (("no", "declined"), ("yes", "approved")):
            with db.get_db(_mod()._config.db_path) as conn:
                room = _private(conn, name=text)
                ident = _park(conn, room.token)
            resp = await client.post(f"/istota/api/chat/rooms/{room.id}/messages",
                                     cookies=cookies, headers=ORIGIN, json={"text": text})
            data = resp.json()["command_data"]
            assert (data["task_id"], data["outcome"]) == (ident, outcome)

    async def test_a_new_message_names_the_questions_it_replaced(self, client):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            room = _private(conn)
            ident = _park(conn, room.token)
        resp = await client.post(f"/istota/api/chat/rooms/{room.id}/messages",
                                 cookies=cookies, headers=ORIGIN, json={"text": "never mind that"})
        assert resp.json()["superseded_tasks"] == [ident]


@_needs_web_deps
class TestThePrivateQuestion:
    async def _rows(self, client, cookies, private):  # noqa: F811
        resp = await client.get(f"/istota/api/chat/rooms/{private.id}/messages", cookies=cookies)
        streamed = _mod()._room_events_batch("alice", 0)["events"]
        rows = _system_rows(resp.json())
        for row in rows:
            twin = next(e for e in streamed if e["msg_id"] == row["msg_id"])
            assert twin.get("approval") == row.get("approval")
        return rows

    @pytest.mark.parametrize("settle,outcome", [
        (confirmations.approve, "approved"), (confirmations.decline, "declined")])
    async def test_the_row_keeps_the_decision(self, client, settle, outcome):  # noqa: F811
        cookies = await _login(client, "alice")
        with db.get_db(_mod()._config.db_path) as conn:
            parent, private = _shared(conn), _private(conn)
            ident = _park(conn, parent)
            _park_row(conn, private.token, ident, parent)
        (row,) = await self._rows(client, cookies, private)
        assert row["confirmation"] is True and "approval" not in row
        with db.get_db(_mod()._config.db_path) as conn:
            settle(conn, db.get_task(conn, ident), by="web")
        (row,) = await self._rows(client, cookies, private)
        assert "confirmation" not in row
        assert row["approval"].pop("answered_at").endswith("Z")
        assert row["approval"] == {"outcome": outcome, "action": ACTION}

    async def test_an_earlier_question_is_not_the_open_one(self, client):  # noqa: F811
        """A task that asked twice has two rows, and only the last one waits."""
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
        rows = await self._rows(client, cookies, private)
        first, second = sorted(rows, key=lambda row: row["msg_id"])
        assert "confirmation" not in first
        assert (first["approval"]["outcome"], first["approval"]["action"]) == ("approved", "one")
        assert second["confirmation"] is True and "approval" not in second
