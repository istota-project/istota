"""ISSUE-1543: the memory index holds the answer that asked for approval.

A turn that parked was indexed with its last result alone, and one that was
declined, expired or passed over was not indexed at all, so a search could not
find what the model had said there.
"""

from __future__ import annotations

import json
import sys

import pytest

from istota import confirmations, db
from istota.config import MemorySearchConfig
from istota.memory import search as memory_search
from istota.memory.search import index_closed_questions, reindex_all, search
from istota.scheduler import check_closed_question_index
from istota.skills.memory_search import main as memory_search_main
from tests import test_private_question_trace as harness
from tests.test_private_question_trace import ANSWER, MARKER, QUESTION

config = harness.config
rooms = harness.rooms


@pytest.fixture(autouse=True)
def indexing(config, monkeypatch):
    config.memory_search = MemorySearchConfig(enabled=True, auto_index_conversations=True)
    monkeypatch.setattr(memory_search, "ensure_vec_table", lambda conn: False)
    monkeypatch.setattr(memory_search, "enable_vec_extension", lambda conn: False)


def _close(config, ident, how):
    with db.get_db(config.db_path) as conn:
        if how == "expired":
            conn.execute("UPDATE tasks SET updated_at = datetime('now', '-3 days') WHERE id = ?",
                         (ident,))
            assert db.expire_stale_confirmations(conn, 60)
        else:
            db.cancel_task(conn, ident)
            confirmations.stamp_outcome(conn, ident, how)
        assert db.get_task(conn, ident).status == "cancelled"


def _found(config, phrase, namespace="alice"):
    with db.get_db(config.db_path) as conn:
        return [r.content for r in search(conn, namespace, phrase)]


def _catch_up(config):
    with db.get_db(config.db_path) as conn:
        return index_closed_questions(conn, config, since_days=2)


def test_an_approved_turn_is_found_by_the_answer_that_asked(config, rooms):
    task = harness._park(config, rooms.private, "prose")
    harness._answer(config, task.id)
    (chunk,) = _found(config, MARKER)
    assert QUESTION in chunk and ANSWER in chunk
    assert "approved by the user" in chunk
    assert _found(config, MARKER, f"channel:{rooms.private}") == [chunk]


@pytest.mark.parametrize("how", ["declined", "superseded", "expired"])
def test_a_turn_that_was_not_approved_is_found_and_says_so(config, rooms, how):
    task = harness._park(config, rooms.private, "prose")
    assert _catch_up(config) == 0, "the question is still open"
    _close(config, task.id, how)
    assert _catch_up(config) == 1
    (chunk,) = _found(config, MARKER)
    assert QUESTION in chunk and "sort it out" in chunk
    assert "not approved" in chunk
    assert _found(config, MARKER, f"channel:{rooms.private}") == [chunk]
    assert _catch_up(config) == 0


def test_every_chunk_of_a_long_declined_answer_says_so(config, rooms, monkeypatch):
    long = "\n\n".join(f"I will delete folder {i}, which nobody has opened since the "
                       "move to the new share last spring." for i in range(90))
    monkeypatch.setattr(harness, "QUESTION", f"{long}\n\n{QUESTION}")
    task = harness._park(config, rooms.private, "prose")
    _close(config, task.id, "declined")
    assert _catch_up(config) == 1
    with db.get_db(config.db_path) as conn:
        chunks = [r[0] for r in conn.execute("SELECT content FROM memory_chunks")]
    assert len(chunks) > 3
    assert all("not approved" in chunk for chunk in chunks)


def test_a_failed_attempt_is_tried_again_and_stops_nothing(config, rooms, monkeypatch):
    first = harness._park(config, rooms.private, "prose")
    _close(config, first.id, "declined")
    second = harness._park(config, rooms.private, "prose")
    _close(config, second.id, "superseded")
    real, broken = memory_search.turn_answer, {first.id}

    def answer(conn, task_id, result):
        if task_id in broken:
            raise OSError("no model")
        return real(conn, task_id, result)

    monkeypatch.setattr(memory_search, "turn_answer", answer)
    check_closed_question_index(config)
    assert len(_found(config, MARKER)) == 1
    broken.clear()
    check_closed_question_index(config)
    assert len(_found(config, MARKER)) == 2


@pytest.mark.parametrize("kind", ["purchase", "recovery_fill", "location_share"])
def test_a_preview_stored_without_its_flag_is_no_answer(config, rooms, kind):
    task = harness._park(config, rooms.private, kind)
    with db.get_db(config.db_path) as conn:
        trace = json.loads(task.execution_trace)
        trace[-1].pop("preview")
        conn.execute("UPDATE tasks SET execution_trace = ? WHERE id = ?",
                     (json.dumps(trace), task.id))
        confirmations.decline(conn, db.get_task(conn, task.id))
        assert db.parked_answers(conn, [task.id]) == {}
        assert db.get_conversation_history(conn, rooms.private) == []
    assert _catch_up(config) == 0


@pytest.mark.parametrize("how", ["approved", "declined"])
def test_a_question_asked_in_private_enters_no_namespace(config, rooms, how):
    task = harness._park(config, rooms.shared, "prose")
    if how == "approved":
        harness._answer(config, task.id)
    else:
        _close(config, task.id, how)
    assert _catch_up(config) == 0
    for namespace in ("alice", "bob", f"channel:{rooms.shared}"):
        assert _found(config, MARKER, namespace) == []


def test_a_trace_an_older_release_stored_whole_stays_out_of_a_shared_room(config, rooms):
    harness._stored_before(config, rooms.shared)
    with db.get_db(config.db_path) as conn:
        reindex_all(conn, config, "alice", lookback_days=1)
    assert _found(config, MARKER) == []


@pytest.mark.parametrize("hide", ["incognito", "question_deleted", "answer_deleted",
                                  "heartbeat_silent"])
def test_what_no_index_may_hold_is_left_out(config, rooms, hide):
    task = harness._park(config, rooms.private, "prose")
    _close(config, task.id, "declined")
    with db.get_db(config.db_path) as conn:
        conn.execute(f"UPDATE tasks SET {hide} = 1 WHERE id = ?", (task.id,))
    assert _catch_up(config) == 0


def test_a_correspondents_question_is_not_the_users_memory(config, rooms, monkeypatch):
    task = harness._park(config, rooms.private, "prose")
    _close(config, task.id, "declined")
    monkeypatch.setattr("istota.rooms.scopes.turn_author", lambda *a, **kw: "guest")
    assert _catch_up(config) == 0


def test_indexing_that_is_off_stays_off(config, rooms):
    task = harness._park(config, rooms.private, "prose")
    _close(config, task.id, "declined")
    config.memory_search.auto_index_conversations = False
    check_closed_question_index(config)
    assert _found(config, MARKER) == []


def test_the_daemons_pass_runs_once_per_turn(config, rooms):
    task = harness._park(config, rooms.private, "prose")
    _close(config, task.id, "superseded")
    check_closed_question_index(config)
    assert len(_found(config, MARKER)) == 1
    with db.get_db(config.db_path) as conn:
        conn.execute("DELETE FROM memory_chunks")
    check_closed_question_index(config)
    assert _found(config, MARKER) == [], "a turn it has tried is not embedded again"


@pytest.mark.parametrize("how", ["approved", "declined"])
def test_a_reindex_reads_a_question_stored_by_an_older_release(config, rooms, how):
    if how == "approved":
        harness._stored_before(config, rooms.private)
    else:
        _close(config, harness._park(config, rooms.private, "prose").id, how)
    with db.get_db(config.db_path) as conn:
        stats = reindex_all(conn, config, "alice", lookback_days=1)
        assert stats["conversations"] == 1
    (chunk,) = _found(config, MARKER)
    assert QUESTION in chunk


def test_the_index_verb_reads_it_too(config, rooms, monkeypatch, capsys):
    ident = harness._stored_before(config, rooms.private)
    monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.setattr(sys, "argv", ["memory_search", "index", "conversation", str(ident)])
    memory_search_main()
    capsys.readouterr()
    assert len(_found(config, MARKER)) == 1
