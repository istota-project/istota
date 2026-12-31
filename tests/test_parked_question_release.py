"""A chat whose turns keep asking for approval (#1633).

Messages sent while a turn ran used to wait behind the question it parked on,
until the question was answered or timed out. They run now, a turn that asks
its own question replaces the one before it, and an answer sent before the
question it reaches was shown decides nothing.

The WhatsApp half goes in through the Baileys decoder and the batch both
adapters use, and out through a recording adapter, with `process_one_task` in
between and only the model replaced.
"""

# ruff: noqa: F811 - the fixtures are imported from the group suite
from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from istota import confirmations, db
from istota.notifications.resolvers import confirmation as confirmation_source
from istota.scheduler import process_one_task

from .test_talk_draft_replies import _Classifier
from .test_whatsapp_groups import (  # noqa: F401 - pytest fixtures used by name
    ALICE_JID, _apply, _direct, _message, _roster, _rows, _task, config, sent,
)

DRAFT = "Here is the draft:\n\n{}\n\nShall I send this to Rocco Parondi?"


def _say(config, text, message_id, *, ago=0):
    event = dataclasses.replace(
        _direct(text, message_id=message_id),
        sent_at=datetime.now(timezone.utc) - timedelta(seconds=ago),
    )
    (result,) = _apply(config, event)
    return result


@pytest.fixture
def model(monkeypatch):
    """The model's answers, by the words of the turn they answer."""
    answers: dict[str, str] = {}

    def run(task, *_args, **_kwargs):
        (words,) = [w for w in answers if w in task.prompt]
        return (True, answers[words], None, None)

    monkeypatch.setattr("istota.scheduler.execute_task", run)
    return answers


@pytest.fixture
def classifier(monkeypatch, config):
    def install(*answers):
        stub = _Classifier(config.db_path, *answers)
        monkeypatch.setattr("istota.executor.build_narrow_completer", stub)
        return stub
    return install


def _run(config):
    done = process_one_task(config, user_id="alice")
    assert done is not None, "nothing in the chat could be claimed"
    return done[0]


def _status(config, task_id):
    return _task(config, task_id).status


def _outcome(config, task_id):
    return confirmations.settled_gates(
        _task(config, task_id).execution_trace, _status(config, task_id))[-1]["outcome"]


def _open_bell_rows(config):
    return {row["object_id"] for row in _rows(
        config, "SELECT object_id FROM notifications WHERE state = 'open' AND source = ?",
        (confirmation_source.SOURCE,))}


def _age_chat(config, seconds):
    """Everything in the chat so far happened ``seconds`` ago."""
    with db.get_db(config.db_path) as conn:
        for table in ("messages", "sent_whatsapp"):
            conn.execute(f"UPDATE {table} SET created_at = datetime('now', ?)",
                         (f"-{seconds} seconds",))


class TestFollowUpsBehindAQuestion:
    def test_each_runs_and_one_question_is_left(self, config, sent, model):
        """Four messages sent in a row, each turn but one redrafting the same
        mail and asking to send it."""
        model.update({
            "write to Rocco": DRAFT.format("Dear Rocco, Tuesday at ten."),
            "make it Wednesday": DRAFT.format("Dear Rocco, Wednesday at ten."),
            "add the address": DRAFT.format("Dear Rocco, Wednesday at ten, Via Lamone 3."),
            "is the shop open": "Yes, until seven.",
        })
        first, second, third, aside = [
            _say(config, text, f"M{n}", ago=20 - n).task_id
            for n, text in enumerate(model, 1)
        ]

        assert _run(config) == first
        assert _status(config, first) == "pending_confirmation"
        assert _run(config) == second
        assert (_status(config, first), _outcome(config, first)) == ("cancelled", "superseded")
        assert _run(config) == third
        assert _run(config) == aside

        assert [_status(config, t) for t in (first, second, third, aside)] == [
            "cancelled", "cancelled", "pending_confirmation", "completed"]
        assert _open_bell_rows(config) == {str(third)}
        # Every one had something posted after the message it answers.
        assert [r.reply_to_message_id for r in sent] == ["M1", "M2", "M3", "M4"]
        assert "Via Lamone 3" in sent[2].text and sent[2].text.endswith("Reply YES or NO.")

        approved = _say(config, "YES", "M5")
        assert approved.disposition == "confirmation_answer"
        assert [_status(config, t) for t in (first, second, third)] == [
            "cancelled", "cancelled", "pending"]
        model["add the address"] = "Sent to Rocco."
        assert _run(config) == third
        assert (_status(config, third), sent[-1].text) == ("completed", "Sent to Rocco.")

    def test_a_follow_up_reads_the_question_still_open(self, config, sent, model):
        model["write to Rocco"] = DRAFT.format("Dear Rocco, Tuesday.")
        first = _say(config, "write to Rocco", "M1").task_id
        second = _say(config, "make it Wednesday", "M2").task_id
        _run(config)

        with db.get_db(config.db_path) as conn:
            (turn,) = db.get_conversation_history(
                conn, _task(config, second).conversation_token, exclude_task_id=second)
        ((text, note),) = confirmations.closed_answers(turn)
        assert (turn.id, turn.result) == (first, None)
        assert "Dear Rocco, Tuesday." in text and "still waiting" in note

    def test_an_approved_task_still_waits_for_the_running_one(self, config, sent, model):
        model["write to Rocco"] = DRAFT.format("Dear Rocco.")
        first = _say(config, "write to Rocco", "M1").task_id
        second = _say(config, "is the shop open", "M2").task_id
        _run(config)
        with db.get_db(config.db_path) as conn:
            db.update_task_status(conn, second, "running")
        assert _say(config, "YES", "M3").disposition == "confirmation_answer"

        assert process_one_task(config, user_id="alice") is None
        assert _status(config, first) == "pending"

    def test_the_only_message_is_not_quoted_by_its_question(self, config, sent, model):
        model["write to Rocco"] = DRAFT.format("Dear Rocco.")
        _say(config, "write to Rocco", "M1")
        _run(config)
        assert [r.reply_to_message_id for r in sent] == [None]

    def test_an_answer_quotes_when_another_turns_question_came_first(
        self, config, sent, model,
    ):
        """The chat stores no row for a question, so its send is what says
        something was posted after the message being answered."""
        model.update({"write to Rocco": DRAFT.format("Dear Rocco."),
                      "is the shop open": "Yes, until seven."})
        _say(config, "write to Rocco", "M1")
        _say(config, "is the shop open", "M2")
        _run(config)
        _run(config)
        assert (sent[-1].text, sent[-1].reply_to_message_id) == ("Yes, until seven.", "M2")

    def test_a_question_from_before_the_message_does_not_count(self, config, sent, model):
        model.update({"write to Rocco": DRAFT.format("Dear Rocco."),
                      "is the shop open": "Yes, until seven."})
        _say(config, "write to Rocco", "M1")
        _run(config)
        _age_chat(config, 60)
        _say(config, "is the shop open", "M2")
        _run(config)
        assert (sent[-1].text, sent[-1].reply_to_message_id) == ("Yes, until seven.", None)


class TestAnAnswerSentBeforeTheQuestion:
    @pytest.fixture
    def asked(self, config, sent, model):
        """Two drafts, the second question shown now in place of the first."""
        model.update({"write to Rocco": DRAFT.format("Dear Rocco, Tuesday."),
                      "make it Wednesday": DRAFT.format("Dear Rocco, Wednesday.")})
        _say(config, "write to Rocco", "M1", ago=60)
        task_id = _say(config, "make it Wednesday", "M2", ago=50).task_id
        _run(config)
        _run(config)
        return task_id

    @pytest.mark.parametrize("word", ["YES", "no", "yes trust"])
    def test_a_word_decides_nothing(self, config, asked, word):
        result = _say(config, word, "M3", ago=20)

        assert (result.disposition, result.response_text) == (
            "confirmation_stale", confirmations.EARLY_ANSWER_REPLY)
        assert result.task_id is None
        assert _status(config, asked) == "pending_confirmation"
        assert _rows(config, "SELECT role, body FROM messages ORDER BY id DESC LIMIT 2") == [
            {"role": "system", "body": confirmations.EARLY_ANSWER_REPLY},
            {"role": "user", "body": word}]
        assert _say(config, "YES", "M4").disposition == "confirmation_answer"
        assert _status(config, asked) == "pending"

    @pytest.mark.parametrize("verdict", ["approve", "decline"])
    def test_nor_does_an_answer_the_classifier_read(self, config, asked, classifier, verdict):
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE messages SET created_at = datetime('now', '-10 seconds')")
        classifier(f'{{"answer": "{verdict}"}}')

        result = _say(config, "tak, prosze", "M3", ago=20)

        assert result.disposition == "confirmation_stale"
        assert _status(config, asked) == "pending_confirmation"
        assert _rows(config, "SELECT rung, answer FROM draft_answer_decisions") == [
            {"rung": "stale", "answer": verdict}]

    def test_a_word_quoting_the_question_before_it(self, config, asked, sent):
        (first,) = _rows(config, "SELECT meta_message_id AS id FROM sent_whatsapp "
                         "WHERE task_id != ? AND logical_key LIKE 'confirmation%'", (asked,))
        event = dataclasses.replace(
            _direct("YES", message_id="M3"), reply_to_message_id=first["id"])

        (result,) = _apply(config, event)

        assert result.response_text == confirmations.OTHER_QUESTION_REPLY
        assert _status(config, asked) == "pending_confirmation"

    def test_other_words_are_still_a_turn(self, config, asked):
        result = _say(config, "leave it for now", "M3", ago=20)
        assert result.disposition == "task"
        assert _status(config, asked) == "cancelled"

    def test_a_question_whose_send_failed_goes_by_when_it_was_asked(self, config, asked):
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE sent_whatsapp SET status = 'failed'")
        assert _say(config, "YES", "M3", ago=20).disposition == "confirmation_stale"
        assert _say(config, "YES", "M4").disposition == "confirmation_answer"

    @pytest.fixture
    def asked_again(self, config, asked):
        """`asked`, approved half a minute ago and now asking a second thing
        that no send is recorded for yet."""
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE sent_whatsapp SET created_at = "
                         "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-60 seconds')")
            db.confirm_task(conn, asked)
            conn.execute("UPDATE tasks SET confirmed_at = datetime('now', '-30 seconds') "
                         "WHERE id = ?", (asked,))
            db.set_task_confirmation(conn, asked, "It bounced. Send it to the other address?")
        return asked

    def test_a_task_that_asks_again_is_not_answered_by_its_first_send(self, config, asked_again):
        assert _say(config, "YES", "M3", ago=10).disposition == "confirmation_stale"
        assert _say(config, "YES", "M4").disposition == "confirmation_answer"

    def test_nor_by_a_quote_of_its_first_question(self, config, asked_again):
        (first,) = _rows(config, "SELECT meta_message_id AS id FROM sent_whatsapp "
                         "WHERE task_id = ? AND logical_key LIKE 'confirmation%'", (asked_again,))
        event = dataclasses.replace(
            _direct("YES", message_id="M3"), reply_to_message_id=first["id"])

        (result,) = _apply(config, event)

        assert result.response_text == confirmations.OTHER_QUESTION_REPLY
        assert _status(config, asked_again) == "pending_confirmation"

    def test_a_word_quoting_a_groups_closed_question(self, config, asked, sent):
        """One a shared room asked here in private, whose key names its task."""
        with db.get_db(config.db_path) as conn:
            closed = db.create_task(conn, prompt="p", user_id="alice",
                                    source_type="whatsapp", conversation_token="group")
            conn.execute(
                "UPDATE sent_whatsapp SET logical_key = ?, task_id = NULL WHERE task_id != ? "
                "AND logical_key LIKE 'confirmation%'",
                (f"private-reply:7:private-confirmation:{closed}:abc", asked))
        (first,) = _rows(config, "SELECT meta_message_id AS id FROM sent_whatsapp "
                         "WHERE logical_key LIKE 'private-reply:%'")
        event = dataclasses.replace(
            _direct("YES", message_id="M3"), reply_to_message_id=first["id"])

        (result,) = _apply(config, event)

        assert result.response_text == confirmations.OTHER_QUESTION_REPLY

    def test_in_a_group_with_one_person(self, config, sent, model):
        _apply(config, _roster([ALICE_JID], added_by=ALICE_JID))
        model["write to Rocco"] = DRAFT.format("Dear Rocco.")
        (turn,) = _apply(config, _message("Istota, write to Rocco", message_id="G1"))
        _run(config)
        assert _status(config, turn.task_id) == "pending_confirmation"
        early = dataclasses.replace(
            _message("yes", message_id="G2"),
            sent_at=datetime.now(timezone.utc) - timedelta(seconds=20))

        (result,) = _apply(config, early)

        assert result.disposition == "confirmation_stale"
        assert _status(config, turn.task_id) == "pending_confirmation"


class TestWhatAQuestionReplaces:
    def _park(self, conn, *, source_type="whatsapp", token="chat", user="alice", private=False):
        task_id = db.create_task(conn, prompt="p", user_id=user, source_type=source_type,
                                 conversation_token=token)
        db.set_task_confirmation(conn, task_id, "Shall I send it?")
        if private:
            db.set_task_private_park(conn, task_id)
        return task_id

    def _asking(self, conn, source_type="whatsapp"):
        return db.get_task(conn, db.create_task(
            conn, prompt="p", user_id="alice", source_type=source_type,
            conversation_token="chat"))

    @pytest.mark.parametrize("source_type", ["talk", "web", "sms", "whatsapp"])
    def test_the_chats_own_question(self, config, source_type):
        with db.get_db(config.db_path) as conn:
            older = self._park(conn, source_type=source_type)
            assert confirmations.supersede_earlier_questions(
                conn, self._asking(conn, source_type)) == [older]
            assert db.get_task(conn, older).status == "cancelled"

    @pytest.mark.parametrize("other", [
        {"source_type": "scheduled"}, {"source_type": "email"}, {"token": "elsewhere"},
        {"user": "bob"}, {"private": True},
    ])
    def test_nothing_else(self, config, other):
        with db.get_db(config.db_path) as conn:
            kept = self._park(conn, **other)
            assert confirmations.supersede_earlier_questions(conn, self._asking(conn)) == []
            assert db.get_task(conn, kept).status == "pending_confirmation"

    def test_a_jobs_question_replaces_none(self, config):
        with db.get_db(config.db_path) as conn:
            kept = self._park(conn)
            asking = self._asking(conn, "scheduled")
            assert confirmations.supersede_earlier_questions(conn, asking) == []
            assert db.get_task(conn, kept).status == "pending_confirmation"

    def test_a_web_client_is_told_which(self, config, model):
        """The open card has no stream of its own to hear it on."""
        import json

        model.update({"write to Rocco": DRAFT.format("Dear Rocco."),
                      "make it Wednesday": DRAFT.format("Dear Rocco, Wednesday.")})
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "general").token
            first, second = [db.create_task(
                conn, prompt=words, user_id="alice", source_type="web",
                conversation_token=room, output_target="web") for words in model]
        _run(config)
        _run(config)

        events = {row["task_id"]: json.loads(row["payload"]) for row in _rows(
            config, "SELECT task_id, payload FROM task_events WHERE kind = 'confirmation'")}
        assert "superseded_tasks" not in events[first]
        assert events[second]["superseded_tasks"] == [first]
