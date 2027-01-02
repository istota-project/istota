"""A keeper's answer to a mail note (`mail.note_answers`).

Mail to an account nobody reads leaves a note in the keeper's room. What the
keeper writes there is passed on, word for word, to a turn of the account that
replies on the mail's thread. Driven from the poll through the skill CLI, the
scheduler and the send seam.
"""

from __future__ import annotations

import json

import pytest

from istota import commands, db, user_profiles
from istota.config import UserConfig
from istota.mail import note_answers
from istota.rooms import veto
from istota.rooms.scopes import turn_author
from istota.transport import record_inbound
from istota.transport.email import threads
from tests.test_unmonitored_mail import (  # noqa: F401 - fixtures
    DESK, OTHER, PLUS, PUBLIC, VISITOR, _answer, _fresh_volume_state, _poll, _rows, _set, _task,
    config, kept, run_turn,
)

WORDS = "Friday is fine, tell them to ring twice"


@pytest.fixture
def room(kept):  # noqa: F811
    kept.users["bob"] = UserConfig(display_name="Bob")
    user_profiles.ensure_profile(kept.db_path, "bob")
    with db.get_db(kept.db_path) as conn:
        return db.create_web_chat_room(conn, "alice", "Mine").token


def _noted(config, *, sender=VISITOR, message_id="<m1@visitor.example>", cc=(), mailed="We pass it on."):  # noqa: F811
    """A mail, its first reply and the note about it; the task's id."""
    (task_id,) = _poll(config, sender=sender, to=(PUBLIC, PLUS), cc=cc, message_id=message_id)
    _answer(config, task_id, mailed=mailed)
    return task_id


def _say(config, room, text=WORDS, *, user="alice", surface="web"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return record_inbound(conn, config, surface="web", surface_ref=room, user_id=user, text=text,
                              source_type=surface, output_target="room",
                              addressed_to_bot=True).task_id


def _finish(config, task_id):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))


def _pass_on(config, calling, note, *, actor="alice", **kwargs):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return note_answers.pass_on(conn, config, actor_id=actor, calling_task_id=calling,
                                    note_id=note, **kwargs)


def _refused(config, calling, note, **kwargs):  # noqa: F811
    with pytest.raises(note_answers.NoteAnswerRefused) as caught:
        _pass_on(config, calling, note, **kwargs)
    assert _rows(config, "SELECT id FROM tasks WHERE keeper_answer IS NOT NULL") == []
    return caught.value.reason


def _notes(config, room):  # noqa: F811
    return [row["body"] for row in _rows(
        config, "SELECT body FROM messages WHERE room_token = ? AND role = 'system' ORDER BY id", (room,))]


class TestPassingItOn:
    def test_the_reply_goes_to_the_people_on_the_mail_and_back_to_the_room(self, kept, room):  # noqa: F811
        # Every reply would wait for approval: the keeper's words are one.
        user_profiles.update_profile(kept.db_path, DESK, outbound_approval="all")
        kept.users[DESK].outbound_approval = "all"
        note = _noted(kept, cc=(OTHER,))
        calling = _say(kept, room)
        result = _pass_on(kept, calling, note)
        assert (result["to"], result["cc"], result["passed_on"]) == (VISITOR, [OTHER], WORDS)
        task = _task(kept, result["task_id"])
        assert (task.user_id, task.parent_task_id, task.host_absent) == (DESK, note, True)
        assert WORDS not in task.prompt
        with db.get_db(kept.db_path) as conn:
            assert turn_author(conn, task, own_addresses=()) == "correspondent"

        _finish(kept, calling)
        sent = _answer(kept, task.id, "Done.", mailed="Friday is fine. Please ring twice.")
        assert (sent.mail.to, sent.mail.cc) == ((VISITOR,), (OTHER,))
        assert sent.mail.in_reply_to == "<m1@visitor.example>"
        assert _rows(kept, "SELECT id FROM outbound_drafts WHERE task_id = ?", (task.id,)) == []

        after = _notes(kept, room)[-1]
        assert after.startswith(f"Front desk wrote to {VISITOR}, as you said:")
        assert "> Friday is fine. Please ring twice." in after
        assert _rows(kept, "SELECT id FROM notifications WHERE dedup_key = ?", (f"mail-note:{task.id}",)) == []
        (entry,) = _rows(kept, "SELECT content FROM mail_log_entries WHERE entry_key = ?", (f"mail:{task.id}",))
        assert "alice said what to answer." in entry["content"] and VISITOR in entry["content"]

    def test_the_first_reply_still_waits_there(self, kept, room):  # noqa: F811
        """The control for the test above, and what a second mail would double."""
        user_profiles.update_profile(kept.db_path, DESK, outbound_approval="all")
        kept.users[DESK].outbound_approval = "all"
        note = _noted(kept)
        assert len(_rows(kept, "SELECT id FROM outbound_drafts WHERE task_id = ?", (note,))) == 1
        assert "held_reply" in _pass_on(kept, _say(kept, room), note)

    def test_a_keeper_who_stopped_being_one_approves_nothing(self, kept, room):  # noqa: F811
        user_profiles.update_profile(kept.db_path, DESK, outbound_approval="all")
        kept.users[DESK].outbound_approval = "all"
        note = _noted(kept)
        calling = _say(kept, room)
        queued = _pass_on(kept, calling, note)["task_id"]
        _finish(kept, calling)
        _set(kept, "user:bob")
        assert len(_answer(kept, queued, mailed="Friday is fine.")) == 0
        assert len(_rows(kept, "SELECT id FROM outbound_drafts WHERE task_id = ?", (queued,))) == 1

    def test_a_mail_whose_run_failed_is_answered_from_its_note(self, kept, room):  # noqa: F811
        (note,) = _poll(kept, sender=VISITOR, to=(PUBLIC, PLUS))
        with db.get_db(kept.db_path) as conn:
            conn.execute("UPDATE tasks SET max_attempts = 1")
        run_turn(kept, note, "Something broke", success=False)
        (body,) = _notes(kept, room)
        assert "Say what to tell them, or sign in as Front desk" in body
        queued = _pass_on(kept, _say(kept, room), note)["task_id"]
        assert note_answers.keeper_answer(_task(kept, queued)).words == WORDS

    def test_a_mail_run_again_is_recorded_on_its_thread(self, kept, room):  # noqa: F811
        """The same copy without a keeper's words, as the bell makes it."""
        note = _noted(kept)
        with db.get_db(kept.db_path) as conn:
            again = commands._create_retry_task(conn, db.get_task(conn, note), "Are you open?")
        assert len(_answer(kept, again, mailed="Yes.")) == 1
        (row,) = _rows(kept, "SELECT outgoing_mail FROM messages WHERE task_id = ? AND role = 'assistant'", (again,))
        assert json.loads(row["outgoing_mail"])["state"] == "sent"

    def test_one_turn_answers_a_mail_once_and_a_retry_keeps_the_words(self, kept, room):  # noqa: F811
        note = _noted(kept)
        calling = _say(kept, room)
        first = _pass_on(kept, calling, note)["task_id"]
        assert _pass_on(kept, calling, note)["task_id"] == first
        with db.get_db(kept.db_path) as conn:
            again = db.get_task(conn, commands._create_retry_task(conn, db.get_task(conn, first), "x"))
            assert note_answers.keeper_answer(again).words == WORDS
            assert note_answers.mail_task(conn, again).id == note

    def test_the_message_before_is_passed_on_only_when_asked(self, kept, room):  # noqa: F811
        _finish(kept, _say(kept, room, "Before the mail"))
        note = _noted(kept)
        only = _say(kept, room)
        assert _refused(kept, only, note, with_previous=True) == "no_previous_message"
        _finish(kept, only)
        second = _say(kept, room, "The one from Vera")
        assert _pass_on(kept, second, note, with_previous=True)["passed_on"] == f"{WORDS}\nThe one from Vera"


class TestWhoIsRefused:
    def test_somebody_who_does_not_answer_for_the_account(self, kept, room):  # noqa: F811
        note = _noted(kept)
        with db.get_db(kept.db_path) as conn:
            db.add_web_room_member(conn, room, "bob")
        assert _refused(kept, _say(kept, room, user="bob"), note, actor="bob") == "note_not_found"

    def test_a_note_from_another_room(self, kept, room):  # noqa: F811
        note = _noted(kept)
        with db.get_db(kept.db_path) as conn:
            other = db.create_web_chat_room(conn, "alice", "Other").token
        assert _refused(kept, _say(kept, other), note) == "note_not_found"

    def test_a_text_message(self, kept, room):  # noqa: F811
        note = _noted(kept)
        assert _refused(kept, _say(kept, room, surface="sms"), note) == "not_available_here"

    def test_a_turn_no_message_started(self, kept, room):  # noqa: F811
        note = _noted(kept)
        with db.get_db(kept.db_path) as conn:
            calling = db.create_task(conn, prompt="x", user_id="alice", source_type="web",
                                     conversation_token=room)
        assert _refused(kept, calling, note) == "no_message"

    def test_a_thread_the_bot_is_off_on(self, kept, room):  # noqa: F811
        note = _noted(kept)
        with db.get_db(kept.db_path) as conn:
            thread = db.get_task(conn, note).conversation_token
            visitor = threads.author_ref(conn, kept, thread, VISITOR)
            veto.apply(conn, kept, room_token=thread, author=visitor, verb=veto.OFF)
            assert veto.is_vetoed(conn, thread)
        assert _refused(kept, _say(kept, room), note) == "room_switched_off"


class TestTheCommand:
    @pytest.fixture
    def cli(self, kept, monkeypatch, capsys):  # noqa: F811
        from istota.skills import email

        monkeypatch.setattr(email, "_account_settings", lambda: kept)
        monkeypatch.setenv("ISTOTA_DB_PATH", str(kept.db_path))

        def run(user, task_id, *argv):
            monkeypatch.setenv("ISTOTA_USER_ID", user)
            monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
            capsys.readouterr()
            try:
                email.main(["answer-note", *argv])
            except SystemExit:
                pass
            return json.loads(capsys.readouterr().out)

        return run

    def test_it_queues_the_reply(self, kept, room, cli):  # noqa: F811
        note = _noted(kept)
        result = cli("alice", _say(kept, room), str(note))
        assert result["status"] == "ok"
        assert note_answers.keeper_answer(_task(kept, result["task_id"])).words == WORDS

    def test_a_refusal_is_an_envelope(self, kept, room, cli):  # noqa: F811
        result = cli("alice", _say(kept, room), "999")
        assert (result["status"], result["reason"]) == ("error", "note_not_found")

    def test_a_strangers_turn_cannot(self, kept, room, cli):  # noqa: F811
        note = _noted(kept)
        (theirs,) = _poll(kept, sender=OTHER, to=(PLUS,), message_id="<o1@visitor.example>")
        assert cli(DESK, theirs, str(note))["reason"] == "not_owner_turn"


class TestThePrompt:
    def _section(self, config, task_id):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            return note_answers.prompt_section(conn, config, db.get_task(conn, task_id))

    def test_a_note_is_named_with_its_mail_fenced(self, kept, room):  # noqa: F811
        note = _noted(kept)
        calling = _say(kept, room)
        section = self._section(kept, calling)
        assert f"#{note}, mail to Front desk" in section and "no answer from you yet" in section
        head, fenced = section.split("[UNTRUSTED", 1)
        assert VISITOR not in head and VISITOR in fenced and "Opening hours" in fenced
        # The mail's text is what a stranger wrote for the bot to read.
        assert "Are you open on Friday?" not in section
        _pass_on(kept, calling, note)
        assert "you have passed on an answer" in self._section(kept, calling)

    def test_nothing_where_there_is_no_note(self, kept, room):  # noqa: F811
        assert self._section(kept, _say(kept, room)) == ""
        _noted(kept)
        with db.get_db(kept.db_path) as conn:
            other = db.create_web_chat_room(conn, "alice", "Other").token
        assert self._section(kept, _say(kept, other)) == ""
