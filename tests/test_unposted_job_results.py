"""A job or a briefing in a room others read is used as far as the room shows it.

A scheduled job's `room` decides which conversation it runs in, and its `target`
where the answer goes, so the two can differ, a quiet job can post nothing, and
a briefing's post can be refused once its room is shared. In such a room each
reader of the room's past uses the answer the transcript holds, without the
prompt and the actions, or nothing. In a room only the owner reads nothing is
cut. Turns from before a room was shared are `tests/test_room_shared_later.py`.
"""
import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.commands import dispatch
from istota.config import MemorySearchConfig
from istota.executor import _build_talk_api_context
from istota.groups import service
from istota.groups.rooms import create_group_room
from istota.memory.search import forget_unposted_jobs, index_conversation
from istota.memory.sleep_cycle import gather_channel_data, run_channel_memory_maintenance
from istota.scheduler import process_one_task

from .support.memory_index import readers
from .support.rooms import plain_talk_room
from .test_audience_epochs import _cli_search, _config, _db_context, _front_stage_task

ANSWER = "the lanternmoss parcel is ready"
PROMPT = "summarise the heronstone folder"
ACTIONS = json.dumps(["Read /Users/alice/quillwort.md"])
WORDS = ("lanternmoss", "heronstone", "quillwort")


@pytest.fixture
def config(tmp_path):
    (tmp_path / "mount").mkdir()
    return _config(
        tmp_path, workspace_path=tmp_path / "mount",
        memory_search=MemorySearchConfig(enabled=True, auto_index_conversations=True),
    )


@pytest.fixture(autouse=True)
def _no_vectors():
    with patch("istota.memory.search.ensure_vec_table", return_value=False), \
         patch("istota.memory.search.enable_vec_extension", return_value=False):
        yield


def _since_yesterday(conn, token):
    """Everybody in the room was there before the jobs below ran."""
    conn.execute("UPDATE room_members SET created_at = datetime('now', '-1 day') "
                 "WHERE room_token = ?", (token,))
    conn.execute("UPDATE room_participants SET joined_at = datetime('now', '-1 day') "
                 "WHERE room_token = ?", (token,))


def _room(config, *members):
    with db.get_db(config.db_path) as conn:
        token = db.create_web_chat_room(conn, "alice", "Family").token
        for member in members:
            db.add_web_room_member(conn, token, member)
        _since_yesterday(conn, token)
    return token


def _talk_room(config, token, *members):
    with db.get_db(config.db_path) as conn:
        canonical = plain_talk_room(conn, "alice", token=token, name=token).canonical
        for member in members:
            db.add_room_member(conn, canonical, member, acknowledged=True)
        _since_yesterday(conn, canonical)
    return canonical


def _run_job(config, room, target, *, source="scheduled", silent=False, answer=ANSWER):
    with db.get_db(config.db_path) as conn:
        ident = db.create_task(
            conn, prompt=PROMPT, user_id="alice", source_type=source,
            conversation_token=room, output_target=target, heartbeat_silent=silent,
        )
    with patch("istota.scheduler.execute_task", return_value=(True, answer, ACTIONS, None)), \
         patch("istota.scheduler.post_result_to_email", return_value=True), \
         patch("istota.scheduler.run_coro",
               side_effect=lambda coro, *a, **k: (coro.close(), 42)[1]):
        process_one_task(config)
    with db.get_db(config.db_path) as conn:
        assert db.get_task(conn, ident).status == "completed"
    return ident


def _transcript(config, room):
    with db.get_db(config.db_path) as conn:
        return [r[0] for r in conn.execute(
            "SELECT body FROM messages WHERE room_token = ?", (room,))]


def _namespaces(config, task_id):
    with db.get_db(config.db_path) as conn:
        return readers(conn, task_id)


def _context(config, room, user):
    with db.get_db(config.db_path) as conn:
        return _db_context(config, conn, _front_stage_task(conn, room, user=user))


def _notes_input(config, room):
    with db.get_db(config.db_path) as conn:
        return gather_channel_data(config, conn, room, 24, None)


def _hits(monkeypatch, config, user, room):
    return _cli_search(monkeypatch, config, user, room, 1, "lanternmoss")


def _command(config, user, room, text):
    # Not `asyncio.run`: a job's delivery calls it, so these tests are not async,
    # and it would leave the thread without a loop for the async tests after them.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(dispatch(config, user, room, text, surface="web"))
    finally:
        loop.close()


def _export(config, user, room):
    config.workspace_root(user).mkdir(parents=True, exist_ok=True)
    reply = _command(config, user, room, "!export")
    files = config.workspace_root(user).rglob("exports/conversations/*.md")
    return reply.text + "\n".join(f.read_text() for f in files)


def _holds(text, *words):
    return any(word in text for word in words or WORDS)


ELSEWHERE = [
    pytest.param("email", False, ANSWER, id="email"),
    pytest.param("ntfy", False, ANSWER, id="ntfy"),
    pytest.param("none", False, ANSWER, id="nowhere"),
    pytest.param("web", True, f"NO_ACTION: {ANSWER}", id="quiet"),
]


class TestAnAnswerTheRoomWasNotGiven:
    @pytest.mark.parametrize("target,silent,answer", ELSEWHERE)
    def test_no_reader_of_the_room_uses_it(
        self, config, monkeypatch, target, silent, answer,
    ):
        room = _room(config, "bob")
        job = _run_job(config, room, target, silent=silent, answer=answer)
        assert _transcript(config, room) == []
        for user in ("alice", "bob"):
            assert not _holds(_context(config, room, user)), user
            assert _hits(monkeypatch, config, user, room) == [], user
        assert _notes_input(config, room) == ""
        assert not _holds(_export(config, "bob", room))
        assert f"channel:{room}" not in _namespaces(config, job)

    def test_a_subtask_whose_answer_went_elsewhere(self, config, monkeypatch):
        """Nobody in the room wrote its prompt either: the task that made it did."""
        room = _room(config, "bob")
        job = _run_job(config, room, "email", source="subtask")
        assert _hits(monkeypatch, config, "bob", room) == []
        assert _notes_input(config, room) == ""
        assert not _holds(_export(config, "bob", room))
        assert _namespaces(config, job) == {"alice"}

    def test_the_owners_own_index_entry_is_kept(self, config):
        room = _room(config, "bob")
        assert _namespaces(config, _run_job(config, room, "email")) == {"alice"}

    def test_a_briefing_whose_post_the_shared_room_refuses(self, config):
        room = _talk_room(config, "grp", "bob")
        _run_job(config, room, "talk", source="briefing")
        assert _transcript(config, room) == []
        assert not _holds(_context(config, room, "bob"))
        assert _notes_input(config, room) == ""

    @pytest.mark.parametrize("silent,answer", [(False, ANSWER), (True, f"ACTION: {ANSWER}")])
    def test_a_post_to_another_talk_room_stays_out_of_the_transcript(
        self, config, silent, answer,
    ):
        room = _room(config, "bob")
        _talk_room(config, "mine")
        _run_job(config, room, "talk:mine", silent=silent, answer=answer)
        assert _transcript(config, room) == []
        assert not _holds(_context(config, room, "bob"))

    def test_the_owners_export_has_it_and_a_members_does_not(self, config):
        room = _room(config, "bob")
        _run_job(config, room, "email")
        assert _holds(_export(config, "alice", room))
        assert not _holds(_export(config, "bob", room))

    @pytest.mark.parametrize("command", ["more", "retry"])
    def test_a_command_in_the_room_does_not_take_it(self, config, command):
        room = _room(config, "bob")
        job = _run_job(config, room, "email")
        reply = _command(config, "alice", room, f"!{command} {job}")
        assert "private chat with me" in reply.text
        assert not _holds(reply.text)

    def test_a_group_room_with_one_member_is_read_by_later_ones(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            service.create_group(conn, config, "team", actor_id="alice", is_admin=True,
                                 expected_revision=0, owners=["alice"],
                                 display_name="Team", kind="team")
            room = create_group_room(conn, "alice", "team", "Planning",
                                     "req-00000001")["room"].token
            _since_yesterday(conn, room)
            assert not db.room_is_shared(conn, room)
        job = _run_job(config, room, "email")
        assert _notes_input(config, room) == ""
        assert not _holds(_context(config, room, "alice"))
        assert f"channel:{room}" not in _namespaces(config, job)

    def test_the_one_reader_left_does_not_get_it(self, config, monkeypatch):
        room = _room(config, "bob")
        _run_job(config, room, "email")
        with db.get_db(config.db_path) as conn:
            conn.execute("DELETE FROM room_members WHERE user_id = 'alice'")
            conn.execute("UPDATE room_participants SET left_at = datetime('now') "
                         "WHERE user_id = 'alice'")
            assert not db.room_is_shared(conn, room)
        assert not _holds(_context(config, room, "bob"))
        assert _hits(monkeypatch, config, "bob", room) == []
        assert _notes_input(config, room) == ""


class TestAnAnswerTheRoomWasGiven:
    def test_it_is_used_without_its_prompt_and_actions(self, config, monkeypatch):
        room = _room(config, "bob")
        job = _run_job(config, room, f"web:{room}")
        assert _transcript(config, room) == [ANSWER]
        assert f"channel:{room}" in _namespaces(config, job)
        for text in (
            _context(config, room, "bob"),
            _notes_input(config, room),
            "\n".join(_hits(monkeypatch, config, "bob", room)),
            _export(config, "bob", room),
        ):
            assert _holds(text, "lanternmoss")
            assert not _holds(text, "heronstone", "quillwort")

    def test_its_prompt_stays_out_once_retention_deleted_the_task(self, config, monkeypatch):
        room = _room(config, "bob")
        job = _run_job(config, room, f"web:{room}")
        with db.get_db(config.db_path) as conn:
            conn.execute("DELETE FROM tasks WHERE id = ?", (job,))
        hits = _hits(monkeypatch, config, "bob", room)
        assert hits and not _holds(" ".join(hits), "heronstone")

    def test_the_talk_context_names_no_actions_of_it(self, config):
        room = _talk_room(config, "grp", "bob")
        with db.get_db(config.db_path) as conn:
            turns = {}
            for number, source in enumerate(("scheduled", "talk"), 1):
                ident = turns[source] = db.create_task(
                    conn, prompt="p", user_id="alice", source_type=source,
                    conversation_token=room, audience="principals")
                conn.execute("UPDATE tasks SET status='completed', result='r', actions_taken=? "
                             "WHERE id=?", (json.dumps([f"Read {source}.md"]), ident))
                db.upsert_talk_messages(conn, room, [
                    {"id": number, "actorId": "bot", "actorDisplayName": "Bot",
                     "actorType": "users", "message": f"{source} answer",
                     "messageType": "comment", "timestamp": number,
                     "referenceId": f"istota:task:{ident}:result"}])
            context, _ = _build_talk_api_context(
                _front_stage_task(conn, room, user="bob"), config, conn)
        assert "scheduled answer" in context and "talk answer" in context
        assert "Read talk.md" in context
        assert "Read scheduled.md" not in context


class TestARoomOnlyTheOwnerReads:
    @pytest.mark.parametrize("target,silent,answer", ELSEWHERE)
    def test_nothing_is_cut(self, config, monkeypatch, target, silent, answer):
        room = _room(config)
        job = _run_job(config, room, target, silent=silent, answer=answer)
        context = _context(config, room, "alice")
        assert all(word in context for word in WORDS)
        notes = _notes_input(config, room)
        assert "lanternmoss" in notes and "heronstone" in notes
        assert _namespaces(config, job) == (set() if silent else {"alice", f"channel:{room}"})
        assert bool(_hits(monkeypatch, config, "alice", room)) is not silent
        assert _holds(_export(config, "alice", room))
        reply = _command(config, "alice", room, f"!more {job}")
        assert "private chat with me" not in reply.text

    @pytest.mark.parametrize("silent,answer", [(False, ANSWER), (True, f"ACTION: {ANSWER}")])
    def test_a_post_to_another_talk_room_keeps_its_transcript(self, config, silent, answer):
        room = _room(config)
        _talk_room(config, "mine")
        _run_job(config, room, "talk:mine", silent=silent, answer=answer)
        assert _transcript(config, room) == [ANSWER]

    def test_once_somebody_joins_the_state_then_decides(self, config, monkeypatch):
        room = _room(config)
        _run_job(config, room, "email")
        with db.get_db(config.db_path) as conn:
            db.add_web_room_member(conn, room, "bob")
        assert not _holds(_context(config, room, "bob"))
        assert _hits(monkeypatch, config, "bob", room) == []
        assert _notes_input(config, room) == ""


class TestIndexEntriesFromBefore:
    """`forget_unposted_jobs` deletes, so what it leaves alone is the point."""

    @pytest.fixture(autouse=True, params=["one row", "a row each"])
    def _shape(self, request):
        """A turn its user and its room read as one row, and as the two an
        older release wrote."""
        self.one_row = request.param == "one row"

    def _entry(self, conn, room, source, *, posted, user="alice"):
        ident = db.create_task(conn, prompt=PROMPT, user_id=user, source_type=source,
                               conversation_token=room)
        db.update_task_status(conn, ident, "completed", result=f"{source} {ident}")
        if posted:
            db.store_turn_message(conn, room, role="assistant", body=f"{source} {ident}",
                                  task_id=ident, origin_surface=source)
        namespace = f"channel:{room}"
        for user_id, room_too in (
            [(user, namespace)] if self.one_row else [(user, None), (namespace, None)]
        ):
            index_conversation(conn, user_id, ident, PROMPT, f"{source} {ident}",
                               room_namespace=room_too)
        return ident

    def _left(self, conn):
        """Who reads which source."""
        return {(r[0], int(r[1])) for r in conn.execute(
            "SELECT user_id, source_id FROM memory_chunks "
            "UNION SELECT room_namespace, source_id FROM memory_chunks "
            "WHERE room_namespace IS NOT NULL")}

    def test_only_a_shared_rooms_unposted_jobs_go(self, config):
        shared, own = _room(config, "bob"), _room(config)
        with db.get_db(config.db_path) as conn:
            gone = {(f"channel:{shared}", self._entry(conn, shared, source, posted=False))
                    for source in ("scheduled", "briefing")}
            self._entry(conn, shared, "scheduled", posted=True)
            self._entry(conn, shared, "web", posted=True)
            self._entry(conn, shared, "web", posted=False)
            self._entry(conn, shared, "subtask", posted=False)
            self._entry(conn, own, "scheduled", posted=False)
            deleted = self._entry(conn, shared, "scheduled", posted=False)
            conn.execute("DELETE FROM tasks WHERE id = ?", (deleted,))
            before = self._left(conn)
            tasks = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()

            assert forget_unposted_jobs(conn) == 2
            assert before - self._left(conn) == gone
            assert self._left(conn) < before
            assert conn.execute("SELECT * FROM tasks ORDER BY id").fetchall() == tasks
            assert forget_unposted_jobs(conn) == 0

    def test_notes_and_other_namespaces_with_the_same_id_stay(self, config):
        from istota.memory.search import _insert_chunks

        room = _room(config, "bob")
        with db.get_db(config.db_path) as conn:
            ident = self._entry(conn, room, "scheduled", posted=False)
            _insert_chunks(conn, f"channel:{room}", "channel_memory", str(ident), ["a note"])
            assert forget_unposted_jobs(conn) == 1
            assert self._left(conn) == {("alice", ident), (f"channel:{room}", ident)}

    def test_a_room_whose_people_are_not_known_loses_nothing(self, config):
        """It counts as shared until its roster is read, and can turn out private."""
        room = _room(config)
        with db.get_db(config.db_path) as conn:
            ident = self._entry(conn, room, "scheduled", posted=False)
            db.mark_roster_unknown(conn, room, "talk")
            assert db.others_read_room(conn, room)
            assert forget_unposted_jobs(conn) == 0
            assert self._left(conn) == {("alice", ident), (f"channel:{room}", ident)}

    def test_the_daily_maintenance_runs_it(self, config):
        room = _room(config, "bob")
        with db.get_db(config.db_path) as conn:
            ident = self._entry(conn, room, "scheduled", posted=False)
            run_channel_memory_maintenance(conn, config)
            assert self._left(conn) == {("alice", ident)}
