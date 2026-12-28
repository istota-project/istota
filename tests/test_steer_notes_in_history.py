"""A `!steer` note belongs to the turn it changed (ISSUE-1531).

The note is a transcript row with no task of its own, so the canonical history
reader returned it as an unanswered turn: a request after the answer that had
already dealt with it, for the next task to answer again.
"""

import pytest

from istota import db
from istota.commands import CommandContext, _format_history_markdown, _format_history_text, cmd_steer
from istota.config import BrainConfig, Config, NativeBrainConfig, UserConfig
from istota.context import _triage_older_messages, format_context_for_prompt
from istota.executor import _ensure_reply_parent_in_history

ROOM = "shared-room"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    return path


@pytest.fixture
def conn(db_path):
    with db.get_db(db_path) as c:
        db.register_room(c, ROOM, "alice", origin="web")
        yield c


@pytest.fixture
def config(db_path):
    config = Config()
    config.db_path = db_path
    config.users = {"alice": UserConfig(), "bob": UserConfig()}
    config.brain = BrainConfig(kind="native", native=NativeBrainConfig())
    return config


def _ask(conn, prompt, *, user_id="alice", ts="2026-09-01 15:48:00"):
    task_id = conn.execute(
        "INSERT INTO tasks (source_type, user_id, conversation_token, prompt, status, "
        "created_at, started_at) VALUES ('web', ?, ?, ?, 'running', ?, ?) RETURNING id",
        (user_id, ROOM, prompt, ts, ts),
    ).fetchone()["id"]
    uid = db.add_message(
        conn, ROOM, role="user", body=prompt, origin_surface="web",
        task_id=task_id, author_user_id=user_id,
    )
    conn.execute("UPDATE messages SET created_at = ? WHERE id = ?", (ts, uid))
    return task_id


def _answer(conn, task_id, result):
    conn.execute(
        "UPDATE tasks SET status = 'completed', result = ? WHERE id = ?", (result, task_id),
    )
    db.add_message(
        conn, ROOM, role="assistant", body=result, origin_surface="web", task_id=task_id,
    )


async def _steer(config, conn, text, *, user_id="alice", ts="2026-09-01 15:49:00", read=True):
    ctx = CommandContext(
        config=config, conn=conn, user_id=user_id, conversation_token=ROOM,
        args=text, surface="web",
    )
    out = await cmd_steer(ctx)
    assert "Steering" in out
    conn.execute(
        "UPDATE messages SET created_at = ? WHERE id = ?",
        (ts, ctx.result_data["user_msg_id"]),
    )
    task_id = conn.execute("SELECT MAX(task_id) FROM task_steers").fetchone()[0]
    if read:
        db.claim_pending_steers(conn, task_id)
    else:
        db.drop_pending_steers(conn, task_id)
    return ctx.result_data["user_msg_id"]


async def _steered_turn(config, conn, **kwargs):
    task_id = _ask(conn, "tell me about the sea", user_id=kwargs.get("user_id", "alice"))
    await _steer(config, conn, "also add a joke about a horse", **kwargs)
    _answer(conn, task_id, "The sea. And a horse.")
    return task_id


class TestTheReader:
    async def test_a_note_is_part_of_the_turn_it_steered(self, config, conn):
        task_id = await _steered_turn(config, conn)
        [turn] = db.get_conversation_history(conn, ROOM)
        assert (turn.id, turn.prompt, turn.result) == (
            task_id, "tell me about the sea", "The sea. And a horse.",
        )
        [note] = turn.steer_notes
        assert (note.text, note.user_id, note.read) == (
            "also add a joke about a horse", "alice", True,
        )

    async def test_notes_do_not_count_against_the_limit(self, config, conn):
        task_id = _ask(conn, "one", ts="2026-09-01 15:40:00")
        _answer(conn, task_id, "1")
        task_id = _ask(conn, "two")
        await _steer(config, conn, "first note")
        await _steer(config, conn, "second note")
        _answer(conn, task_id, "2")
        turns = db.get_conversation_history(conn, ROOM, limit=2)
        assert [t.prompt for t in turns] == ["one", "two"]
        assert [n.text for n in turns[1].steer_notes] == ["first note", "second note"]

    @pytest.mark.parametrize("status", ["running", "failed"])
    async def test_a_note_on_an_unanswered_task_is_absent(self, config, conn, status):
        task_id = _ask(conn, "one", ts="2026-09-01 15:40:00")
        _answer(conn, task_id, "1")
        task_id = _ask(conn, "two")
        await _steer(config, conn, "a note")
        db.update_task_status(conn, task_id, status)
        assert [t.prompt for t in db.get_conversation_history(conn, ROOM)] == ["one"]

    async def test_a_dropped_note_is_kept_and_marked(self, config, conn):
        await _steered_turn(config, conn, read=False)
        [turn] = db.get_conversation_history(conn, ROOM)
        assert [n.read for n in turn.steer_notes] == [False]

    async def test_a_note_read_only_by_a_failed_attempt_is_marked(self, config, conn):
        """The scheduler's retry runs the same row again without the notes."""
        task_id = _ask(conn, "two")
        await _steer(config, conn, "a note")
        conn.execute(
            "UPDATE task_steers SET consumed_at = '2026-09-01 15:49:00' WHERE task_id = ?",
            (task_id,),
        )
        conn.execute(
            "UPDATE tasks SET started_at = '2026-09-01 15:55:00' WHERE id = ?", (task_id,),
        )
        _answer(conn, task_id, "2")
        [turn] = db.get_conversation_history(conn, ROOM)
        assert [n.read for n in turn.steer_notes] == [False]

    @pytest.mark.parametrize("confirmed_at, read", [
        ("2026-09-01 15:50:00", True),  # the run after the approval knows of it
        ("2026-09-01 15:48:00", False),  # a restart after the approval does not
    ])
    async def test_a_note_to_a_confirmed_task(self, config, conn, confirmed_at, read):
        task_id = _ask(conn, "two")
        await _steer(config, conn, "a note")
        conn.execute(
            "UPDATE task_steers SET status = 'consumed', consumed_at = '2026-09-01 15:49:00' "
            "WHERE task_id = ?", (task_id,),
        )
        conn.execute(
            "UPDATE tasks SET started_at = '2026-09-01 15:55:00', confirmed_at = ? WHERE id = ?",
            (confirmed_at, task_id),
        )
        _answer(conn, task_id, "2")
        [turn] = db.get_conversation_history(conn, ROOM)
        assert [n.read for n in turn.steer_notes] == [read]

    async def test_the_tasks_path_and_the_recent_tasks_carry_it(self, config, conn):
        task_id = await _steered_turn(config, conn)
        # One unmirrored answer keeps the whole room on the `tasks` path.
        db.create_task(
            conn, prompt="unmirrored", user_id="alice", source_type="web",
            conversation_token=ROOM,
        )
        conn.execute(
            "UPDATE tasks SET status = 'completed', result = 'x' WHERE prompt = 'unmirrored'",
        )
        for reader in (db.get_conversation_history, db.get_previous_tasks):
            turns = {t.id: t for t in reader(conn, ROOM)}
            assert len(turns) == 2
            assert [n.text for n in turns[task_id].steer_notes] == [
                "also add a joke about a horse",
            ]

    async def test_a_forced_reply_parent_carries_it(self, config, conn):
        task_id = await _steered_turn(config, conn)
        answer_id = conn.execute(
            "SELECT id FROM messages WHERE task_id = ? AND role = 'assistant'", (task_id,),
        ).fetchone()["id"]
        reply = db.create_task(
            conn, prompt="again", user_id="alice", source_type="web",
            conversation_token=ROOM, reply_to_message_id=answer_id,
        )
        history, parent = _ensure_reply_parent_in_history(
            db.get_task(conn, reply), [], config, conn,
        )
        assert history == [parent]
        assert [n.text for n in parent.steer_notes] == ["also add a joke about a horse"]


class TestRendering:
    async def test_the_note_sits_between_the_question_and_the_answer(self, config, conn):
        await _steered_turn(config, conn)
        text = format_context_for_prompt(
            db.get_conversation_history(conn, ROOM), principal="alice",
        )
        assert text.splitlines() == [
            "[2026-09-01 15:48] alice: tell me about the sea",
            "[2026-09-01 15:49] alice (note while you worked): also add a joke about a horse",
            "[2026-09-01 15:48] Bot: The sea. And a horse.",
        ]

    async def test_an_unread_note_says_so(self, config, conn):
        await _steered_turn(config, conn, read=False)
        text = format_context_for_prompt(db.get_conversation_history(conn, ROOM))
        assert (
            "alice (note while you worked, which you never read): also add a joke" in text
        )

    async def test_another_members_note_is_fenced(self, config, conn):
        await _steered_turn(config, conn, user_id="bob")
        history = db.get_conversation_history(conn, ROOM)
        lines = format_context_for_prompt(history, principal="alice").splitlines()
        at = lines.index("also add a joke about a horse")
        assert "ROOM PARTICIPANT MESSAGE" in lines[at - 1]
        assert "bob (note while you worked)" in "\n".join(lines[:at])
        own = format_context_for_prompt(history, principal="bob")
        assert "ROOM PARTICIPANT MESSAGE" not in own

    async def test_triage_sees_it(self, config, conn):
        await _steered_turn(config, conn)
        seen: list[str] = []

        def completer(prompt: str) -> str:
            seen.append(prompt)
            return '{"relevant_ids": [0]}'

        _triage_older_messages(
            "more", db.get_conversation_history(conn, ROOM), Config(), completer,
        )
        assert (
            "alice: tell me about the sea\n"
            "alice (note while you worked): also add a joke about a horse\n"
            "Bot: The sea. And a horse."
        ) in seen[0]

    @pytest.mark.parametrize("render", [_format_history_markdown, _format_history_text])
    async def test_an_export_keeps_it(self, config, conn, render):
        await _steered_turn(config, conn)
        text = render(db.get_conversation_history(conn, ROOM), "Istota")
        question, note, answer = (
            text.index(part) for part in (
                "tell me about the sea", "also add a joke about a horse", "And a horse.",
            )
        )
        assert question < note < answer


class TestMigration:
    MARKER = "messages_steered_task_v1"

    def _old_note(self, conn, body, *, author="alice", surface="web"):
        """A note as `!steer` stored it before the column."""
        return db.add_message(
            conn, ROOM, role="user", body=body, origin_surface=surface, author_user_id=author,
        )

    def _linked(self, db_path):
        with db.get_db(db_path) as conn:
            return {
                row["id"]: row["steered_task_id"]
                for row in conn.execute("SELECT id, steered_task_id FROM messages")
            }

    def _rearm(self, conn):
        conn.execute("DELETE FROM _migration_state WHERE name = ?", (self.MARKER,))

    def test_an_older_database_gains_the_column_and_the_link(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, ROOM, "alice", origin="web")
            task_id = _ask(conn, "one")
            db.add_task_steer(conn, task_id, "a note", "alice", "web")
            note = self._old_note(conn, "a note")
            other = self._old_note(conn, "never a steer")
            conn.execute("DROP INDEX idx_messages_steered_task")
            conn.execute("ALTER TABLE messages DROP COLUMN steered_task_id")
            self._rearm(conn)
        db.init_db(db_path)
        linked = self._linked(db_path)
        assert linked[note] == task_id
        assert linked[other] is None
        db.init_db(db_path)
        assert self._linked(db_path) == linked

    def test_an_ambiguous_note_is_left_alone(self, db_path):
        with db.get_db(db_path) as conn:
            db.register_room(conn, ROOM, "alice", origin="web")
            one, two = _ask(conn, "one"), _ask(conn, "two")
            # One steer and two messages, then two steers and one message.
            db.add_task_steer(conn, one, "twice said", "alice", "web")
            self._old_note(conn, "twice said")
            self._old_note(conn, "twice said")
            db.add_task_steer(conn, one, "twice sent", "alice", "web")
            db.add_task_steer(conn, two, "twice sent", "alice", "web")
            self._old_note(conn, "twice sent")
            # The right words from somebody else.
            db.add_task_steer(conn, one, "mine", "alice", "web")
            self._old_note(conn, "mine", author="bob")
            self._rearm(conn)
        db.init_db(db_path)
        assert set(self._linked(db_path).values()) == {None}

    def test_it_runs_once(self, db_path):
        db.init_db(db_path)  # the first run on a fresh file finds no tables
        with db.get_db(db_path) as conn:
            db.register_room(conn, ROOM, "alice", origin="web")
            task_id = _ask(conn, "one")
            db.add_task_steer(conn, task_id, "a note", "alice", "web")
            note = self._old_note(conn, "a note")
            assert conn.execute(
                "SELECT 1 FROM _migration_state WHERE name = ?", (self.MARKER,),
            ).fetchone()
        db.init_db(db_path)
        assert self._linked(db_path)[note] is None


class TestTheWebTranscriptNamesTheTurn:
    """The client draws the note at its turn, so both row producers say which
    turn that is (ISSUE-1541)."""

    async def test_history_and_the_room_stream_agree(self, config, conn, monkeypatch):
        pytest.importorskip("fastapi")
        from istota.webui import app as web_app

        monkeypatch.setattr(web_app, "_config", config)
        db.add_room_member(conn, ROOM, "alice")
        task_id = await _steered_turn(config, conn)
        conn.commit()

        page = web_app._chat_room_messages("alice", ROOM, 50)["messages"]
        streamed = [
            web_app._cross_room_message_dict(r, "alice", hidden_traces=set())
            for r in db.list_room_events_since(conn, "alice", since_id=0, limit=50)
        ]
        for rows in (page, streamed):
            asked, note = [r for r in rows if r["role"] == "user"]
            assert "steered_task_id" not in asked
            assert note["steered_task_id"] == task_id
            assert "task_id" not in note or note["task_id"] is None
