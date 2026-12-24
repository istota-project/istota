"""A room that was one person's own and then got a second reader (#1395).

Its earlier turns are used in front of whoever joined, as every room's are, but
only as far as the room's transcript shows them. A turn that ran for one person
alone could use their own memory and mail, and keeps more beside the transcript
than it posted: its actions, its execution trace, a result nobody saw, a job's
prompt. These hold each reader of a room's own history to the transcript for
such a turn, with a turn from after the join as the control.
"""
import json

import pytest

from istota import db
from istota.commands import dispatch
from istota.executor import (
    _build_talk_api_context,
    _detect_notification_reply,
)
from istota.memory.sleep_cycle import gather_channel_data
from istota.rooms import policy as room_policy

from .support.rooms import plain_talk_room
from .test_audience_epochs import (
    ALICE,
    BOB,
    BOT,
    _cli_search,
    _config,
    _db_context,
    _front_stage_task,
    _index_channel_turns,
)
from istota.transport.talk.inbound import _sync_talk_roster

UNSHOWN = "UNSHOWN-SECRET"
ACTIONS = json.dumps([f"Read /Users/alice/{UNSHOWN}.md"])
TRACE = json.dumps([
    {"type": "tool", "text": f"Read /Users/alice/{UNSHOWN}.md"},
    {"type": "text", "text": f"trace {UNSHOWN}"},
])


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


def _turn(conn, token, prompt, result, *, shown_prompt=None, shown_result=None,
          user="alice", source="web", post=True, audience=True):
    """A completed turn, and what the transcript holds of it."""
    ident = db.create_task(
        conn, user_id=user, source_type=source, prompt=prompt,
        conversation_token=token,
        audience=room_policy.audience_class(conn, token) if audience else None,
    )
    conn.execute(
        "UPDATE tasks SET status='completed', result=?, actions_taken=?, "
        "execution_trace=?, completed_at=datetime('now') WHERE id=?",
        (result, ACTIONS, TRACE, ident),
    )
    if source not in ("scheduled", "briefing"):
        db.store_turn_message(conn, token, role="user", body=shown_prompt or prompt,
                              task_id=ident, origin_surface=source)
    if post:
        db.store_turn_message(conn, token, role="assistant",
                              body=shown_result or result, task_id=ident,
                              origin_surface=source)
    return ident


def _own_room(conn, name="Plans"):
    return db.create_web_chat_room(conn, "alice", name).token


def _backdate(conn, *task_ids):
    conn.execute(
        "UPDATE tasks SET created_at = datetime('now', '-1 day') "
        f"WHERE id IN ({', '.join(str(int(i)) for i in task_ids)})"
    )


class TestTheConversationContext:
    def test_an_earlier_turn_is_used_and_its_actions_are_not(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _turn(conn, token, "when does the sale close?", "It closes friday.")
            assert UNSHOWN in _db_context(config, conn, _front_stage_task(conn, token))

            db.add_web_room_member(conn, token, "bob")
            context = _db_context(config, conn, _front_stage_task(conn, token, user="bob"))
        assert "when does the sale close?" in context
        assert "It closes friday." in context
        assert UNSHOWN not in context

    def test_the_transcripts_words_replace_the_stored_ones(self, config):
        """A task row keeps the raw prompt and result, which the transcript
        can show less of (an email's wrapper, a trimmed answer)."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _turn(conn, token, f"{UNSHOWN} wrapped question", f"answer {UNSHOWN}",
                  shown_prompt="the question", shown_result="the answer")
            db.add_web_room_member(conn, token, "bob")
            context = _db_context(config, conn, _front_stage_task(conn, token))
        assert "the question" in context and "the answer" in context
        assert UNSHOWN not in context

    def test_a_silent_job_from_before_stays_out(self, config):
        """A job that answered NO_ACTION posted nothing, and its result says
        why in words nobody in the room was given."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            silent = _turn(conn, token, "check the inbox", f"NO_ACTION: {UNSHOWN}",
                           source="scheduled", post=False, audience=False)
            posted = _turn(conn, token, f"cron prompt {UNSHOWN}", "Two parcels arrived.",
                           source="scheduled", audience=False)
            _backdate(conn, silent, posted)
            db.add_web_room_member(conn, token, "bob")
            context = _db_context(config, conn, _front_stage_task(conn, token))
        assert "Two parcels arrived." in context
        assert UNSHOWN not in context

    def test_a_turn_after_the_join_keeps_its_actions(self, config):
        """The control: shared from the start is what every room had."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            db.add_web_room_member(conn, token, "bob")
            _turn(conn, token, "when does the sale close?", "It closes friday.")
            context = _db_context(config, conn, _front_stage_task(conn, token))
        assert "[Actions:" in context

    def test_a_reply_to_an_earlier_turn_brings_only_what_was_shown(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            parent = _turn(conn, token, "when does the sale close?", "It closes friday.")
            message = conn.execute(
                "SELECT id FROM messages WHERE task_id = ? AND role = 'assistant'",
                (parent,),
            ).fetchone()[0]
            db.add_web_room_member(conn, token, "bob")
            for i in range(30):
                _turn(conn, token, f"filler {i}", f"ok {i}")
            conn.execute("UPDATE tasks SET actions_taken = NULL WHERE id != ?", (parent,))
            task = _front_stage_task(conn, token, reply_to_message_id=message)
            context = _db_context(config, conn, task)
        assert "It closes friday." in context
        assert UNSHOWN not in context

    def test_a_reply_to_an_earlier_job_post_quotes_the_post(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            job = _turn(conn, token, "the digest prompt", f"digest {UNSHOWN}",
                        shown_result="the digest", source="scheduled", audience=False)
            _backdate(conn, job)
            message = conn.execute(
                "SELECT id FROM messages WHERE task_id = ?", (job,),
            ).fetchone()[0]
            db.add_web_room_member(conn, token, "bob")
            parent = _detect_notification_reply(
                _front_stage_task(conn, token, reply_to_message_id=message), config, conn,
            )
        assert parent is not None and parent.id == job
        assert parent.result == "the digest"

    def test_the_talk_cache_names_no_actions_of_an_earlier_turn(self, config):
        with db.get_db(config.db_path) as conn:
            token = plain_talk_room(conn, "alice", token="grp", name="Plans").canonical
            _sync_talk_roster(conn, config, token, [ALICE, BOT], baseline=True)
            before = _turn(conn, token, "when does the sale close?", "It closes friday.",
                           source="talk")
            _sync_talk_roster(conn, config, token, [ALICE, BOB, BOT])
            db.upsert_talk_messages(conn, token, [
                {"id": 10, "actorId": "alice", "actorDisplayName": "Alice",
                 "actorType": "users", "message": "when does the sale close?",
                 "messageType": "comment", "timestamp": 10},
                {"id": 11, "actorId": "bot", "actorDisplayName": "Bot",
                 "actorType": "users", "message": "It closes friday.",
                 "messageType": "comment", "timestamp": 11,
                 "referenceId": f"istota:task:{before}:result"},
            ])
            task = _front_stage_task(conn, token)
            context, ids = _build_talk_api_context(task, config, conn)
            assert before in ids
            assert UNSHOWN not in context
            conn.execute("UPDATE tasks SET audience = 'principals' WHERE id = ?", (before,))
            control, _ = _build_talk_api_context(task, config, conn)
        assert "It closes friday." in context
        assert UNSHOWN in control


class TestTheOtherReaders:
    def test_the_channel_sleep_cycle_extracts_what_was_shown(self, config):
        """What it extracts goes into `CHANNEL.md`, which everyone reads."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _turn(conn, token, f"wrapped {UNSHOWN}", f"answer {UNSHOWN}",
                  shown_prompt="the question", shown_result="the answer")
            _turn(conn, token, "quiet", f"NO_ACTION: {UNSHOWN}", post=False)
            alone = gather_channel_data(config, conn, token, 24, None)
            db.add_web_room_member(conn, token, "bob")
            data = gather_channel_data(config, conn, token, 24, None)
        assert UNSHOWN in alone
        assert "the question" in data and "the answer" in data
        assert UNSHOWN not in data

    @pytest.mark.parametrize("retained", [True, False])
    def test_memory_search_finds_only_what_was_shown(self, config, monkeypatch, retained):
        """An indexed turn outlives its task row, and is then dated by its
        messages."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            shown = _turn(conn, token, "the cottonwood permit is filed", "Noted.")
            hidden = _turn(conn, token, f"cottonwood permit {UNSHOWN}", "Noted.",
                           shown_prompt="the permit again")
            _index_channel_turns(conn, token, (
                (shown, "the cottonwood permit is filed"),
                (hidden, f"cottonwood permit {UNSHOWN}"),
            ))
            db.add_web_room_member(conn, token, "bob")
            asking = _front_stage_task(conn, token, user="bob")
            if not retained:
                conn.execute("DELETE FROM tasks WHERE id IN (?, ?)", (shown, hidden))
            conn.execute("UPDATE messages SET created_at = datetime('now', '-1 day')")
        contents = _cli_search(monkeypatch, config, "bob", token, asking.id,
                               "cottonwood permit")
        assert any("is filed" in c for c in contents)
        assert not any(UNSHOWN in c for c in contents)

    @pytest.mark.parametrize("retained", [True, False])
    def test_memory_search_finds_a_jobs_post_without_its_prompt(
        self, config, monkeypatch, retained,
    ):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            job = _turn(conn, token, f"cottonwood {UNSHOWN}", "Noted.",
                        source="scheduled", audience=False)
            _backdate(conn, job)
            conn.execute("UPDATE messages SET created_at = datetime('now', '-1 day')")
            _index_channel_turns(conn, token, ((job, f"cottonwood {UNSHOWN}"),))
            db.add_web_room_member(conn, token, "bob")
            asking = _front_stage_task(conn, token, user="bob")
            if not retained:
                conn.execute("DELETE FROM tasks WHERE id = ?", (job,))
        assert _cli_search(monkeypatch, config, "bob", token, asking.id,
                           "cottonwood") == ["Bot: Noted."]

    def test_a_deleted_task_from_a_shared_time_is_searched_whole(
        self, config, monkeypatch,
    ):
        """Retention deletes task rows after a week, which must not turn a
        shared room's own turns into earlier ones."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            db.add_web_room_member(conn, token, "bob")
            job = _turn(conn, token, "cottonwood report", "Noted.",
                        source="scheduled", audience=False)
            _index_channel_turns(conn, token, ((job, "cottonwood report"),))
            asking = _front_stage_task(conn, token, user="bob")
            conn.execute("UPDATE messages SET created_at = datetime('now', '+1 day')")
            conn.execute("DELETE FROM tasks WHERE id = ?", (job,))
        contents = _cli_search(monkeypatch, config, "bob", token, asking.id, "cottonwood")
        assert len(contents) == 1 and "cottonwood report" in contents[0]

    async def test_more_shows_no_trace_of_an_earlier_turn(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "when does the sale close?", "It closes friday.")
            db.add_web_room_member(conn, token, "bob")
            after = _turn(conn, token, "and the keys?", "On monday.")
        refused = await dispatch(config, "alice", token, f"!more {before}", surface="web")
        shown = await dispatch(config, "alice", token, f"!more {after}", surface="web")
        assert "private chat with me" in refused.text
        assert UNSHOWN not in refused.text
        assert UNSHOWN in shown.text


class TestWhatAnotherRoomHolds:
    def test_a_private_reply_never_enters_the_shared_room(self, config):
        """A linked turn, a whisper and a held reply are the member's own
        room's. The room they are about is not where they were said."""
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            private = _own_room(conn, "Mine")
            db.add_web_room_member(conn, token, "bob")
            linked = _turn(conn, private, f"about the sale {UNSHOWN}", "Privately.")
            conn.execute("UPDATE tasks SET about_room_token = ? WHERE id = ?",
                         (token, linked))
            conn.execute("UPDATE messages SET about_room_token = ? WHERE room_token = ?",
                         (token, private))
            context = _db_context(config, conn, _front_stage_task(conn, token))
            data = gather_channel_data(config, conn, token, 24, None)
        assert UNSHOWN not in context and "Privately." not in context
        assert UNSHOWN not in data

    def test_a_turn_withheld_from_the_room_stays_withheld(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            withheld = db.create_task(conn, user_id="alice", source_type="email",
                                      prompt=f"mail {UNSHOWN}", conversation_token=token)
            conn.execute(
                "UPDATE tasks SET status='completed', result=?, withheld_from_room=1, "
                "completed_at=datetime('now') WHERE id=?", (UNSHOWN, withheld),
            )
            db.add_web_room_member(conn, token, "bob")
            context = _db_context(config, conn, _front_stage_task(conn, token))
            data = gather_channel_data(config, conn, token, 24, None)
        assert UNSHOWN not in context
        assert UNSHOWN not in data


class TestWhichTurnsAreFromBefore:
    def test_the_recorded_audience_decides(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            alone = _turn(conn, token, "a", "b")
            db.add_web_room_member(conn, token, "bob")
            both = _turn(conn, token, "c", "d")
            assert db.turns_before_sharing(conn, token, [alone, both, 99999]) == {
                alone, 99999,
            }

    def test_a_turn_with_no_recorded_audience_goes_by_who_was_there(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            before = _turn(conn, token, "a", "b", source="scheduled", audience=False)
            after = _turn(conn, token, "c", "d", source="scheduled", audience=False)
            db.add_web_room_member(conn, token, "bob")
            _backdate(conn, before)
            conn.execute("UPDATE tasks SET created_at = datetime('now', '+1 day') "
                         "WHERE id = ?", (after,))
            assert db.turns_before_sharing(conn, token, [before, after]) == {before}

    def test_a_group_owned_room_has_none(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            alone = _turn(conn, token, "a", "b")
            conn.execute("UPDATE rooms SET membership_source = 'group' WHERE token = ?",
                         (token,))
            assert db.turns_before_sharing(conn, token, [alone]) == set()

    def test_a_room_only_its_owner_reads_is_cut_nowhere(self, config):
        with db.get_db(config.db_path) as conn:
            token = _own_room(conn)
            _turn(conn, token, "a question", "an answer")
            context = _db_context(config, conn, _front_stage_task(conn, token))
        assert UNSHOWN in context
