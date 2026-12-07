"""Messages WhatsApp held during an outage get one catch-up reply (#1009).

When the Baileys session comes back, WhatsApp delivers everything it held in
one burst. Each message used to become its own task and get its own reply a
day late. Now a message more than `[whatsapp] catch_up_after_seconds` old is
recorded as usual, and its task becomes the room's one held catch-up task:
the next late message folds into it, the earlier rows keep no task, and a
late answer to a parked question is refused as stale rather than applied.

These drive Baileys decoder records through `handle_whatsapp_batch`, the
entry point the bridge calls.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from istota import db
from istota.config import Config, UserConfig
from istota.rooms import catch_up
from istota.transport.whatsapp import baileys_protocol as proto
from istota.transport.whatsapp.webhook import handle_whatsapp_batch

from .support.whatsapp_config import build_whatsapp_config

BAILEYS = db.WHATSAPP_BAILEYS_PROVIDER
GROUP = "120363000000000001@g.us"
ALICE_JID = "15551234567@s.whatsapp.net"
BOB_JID = "15557654321@s.whatsapp.net"
GUEST_JID = "15559990000@s.whatsapp.net"
INBOX_COPY = "/Users/alice/inbox/whatsapp_0123456789abcdef.jpg"


@pytest.fixture
def config(tmp_path) -> Config:
    path = tmp_path / "istota.db"
    db.init_db(path)
    config = Config(
        db_path=path,
        temp_dir=tmp_path / "tmp",
        whatsapp=build_whatsapp_config(
            enabled=True, provider=BAILEYS, business_phone_number="+15551230000",
        ),
        users={"alice": UserConfig(display_name="Alice"),
               "bob": UserConfig(display_name="Bob")},
    )
    with db.get_db(path) as conn:
        for user, number, jid in (("alice", "+15551234567", ALICE_JID),
                                  ("bob", "+15557654321", BOB_JID)):
            db.set_whatsapp_binding(conn, user, bootstrap_phone_number=number)
            db.latch_whatsapp_jid(conn, user, jid=jid)
    return config


def _apply(config, *events):
    with db.get_db(config.db_path) as conn:
        return handle_whatsapp_batch(conn, config, list(events), provider=BAILEYS)


def _stamp(hours_ago: float) -> int:
    return int((datetime.now(timezone.utc) - timedelta(hours=hours_ago)).timestamp())


def _private(text, *, message_id, hours_ago=21.0, jid=ALICE_JID):
    return proto.inbound_event({
        "message_id": message_id, "jid": jid, "message_type": "text", "text": text,
        "timestamp": _stamp(hours_ago),
    })


def _private_image(text, *, message_id, hours_ago=21.0):
    event = proto.inbound_event({
        "message_id": message_id, "jid": ALICE_JID, "message_type": "image",
        "text": text, "media_name": "0123456789abcdef0123456789abcdef.jpg",
        "timestamp": _stamp(hours_ago),
    })
    return dataclasses.replace(event, media=dataclasses.replace(
        event.media, staged_path=INBOX_COPY, attached_for_user="alice", error=None,
    ))


def _group(text, *, message_id, sender=ALICE_JID, hours_ago=21.0):
    return proto.inbound_event({
        "message_id": message_id, "jid": GROUP, "group": True,
        "sender_jid": sender, "sender_lid": "", "mentions_bot": False,
        "mentions": [], "message_type": "text", "text": text,
        "username": "Someone", "reply_to_message_id": None,
        "timestamp": _stamp(hours_ago),
    })


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _tasks(config):
    return _rows(
        config,
        "SELECT id, user_id, prompt, attachments, guest_participant_id, "
        "scheduled_for > datetime('now') AS held, status FROM tasks ORDER BY id",
    )


def _private_room(config):
    """Alice's private chat, minted by an answered on-time message."""
    (result,) = _apply(config, _private("hi", message_id="P0", hours_ago=0))
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE tasks SET status='completed' WHERE id=?", (result.task_id,))
        return db.get_task(conn, result.task_id).conversation_token


class TestTheBurstInAPrivateChat:
    def test_late_messages_make_one_held_task(self, config):
        results = _apply(
            config,
            _private("are you there?", message_id="L1"),
            _private("can you book the table for 8", message_id="L2", hours_ago=20),
            _private("never mind, 7 is better", message_id="L3", hours_ago=19),
        )

        assert [r.disposition for r in results] == ["task"] * 3
        (task,) = _tasks(config)
        assert results[-1].task_id == task["id"]
        assert task["held"] == 1
        assert task["prompt"].startswith(catch_up.CATCH_UP_HEADER)
        prompt = task["prompt"]
        assert (prompt.index("are you there?")
                < prompt.index("can you book the table for 8")
                < prompt.index("never mind, 7 is better"))
        assert "21 hours" in prompt and "19 hours" in prompt
        with db.get_db(config.db_path) as conn:
            assert db.claim_task(conn, "w", user_id="alice") is None

    def test_the_earlier_rows_keep_no_task_and_the_newest_carries_it(self, config):
        results = _apply(
            config,
            _private("one", message_id="L1"),
            _private("two", message_id="L2"),
        )

        rows = _rows(config, "SELECT body, task_id FROM messages "
                             "WHERE role='user' ORDER BY id")
        assert rows == [{"body": "one", "task_id": None},
                        {"body": "two", "task_id": results[-1].task_id}]
        ledger = _rows(config, "SELECT message_id, task_id FROM processed_whatsapp "
                               "ORDER BY message_id")
        assert ledger == [{"message_id": "L1", "task_id": results[-1].task_id},
                          {"message_id": "L2", "task_id": results[-1].task_id}]

    def test_the_catch_up_sees_the_earlier_turns_in_its_history(self, config):
        _apply(config, _private("first", message_id="L1"),
               _private("second", message_id="L2"))
        (task,) = _tasks(config)
        token = _rows(config, "SELECT conversation_token FROM tasks")[0][
            "conversation_token"]

        with db.get_db(config.db_path) as conn:
            history = db.get_conversation_history(
                conn, token, exclude_task_id=task["id"],
            )

        assert [(m.prompt, m.result) for m in history] == [("first", None)]

    def test_a_late_photo_rides_the_catch_up(self, config):
        _apply(config, _private_image("look", message_id="L1"),
               _private("what is it?", message_id="L2"))

        (task,) = _tasks(config)
        assert INBOX_COPY in task["attachments"]

    def test_a_message_on_time_is_answered_alone_and_at_once(self, config):
        (result,) = _apply(config, _private("hello", message_id="N1", hours_ago=0))

        (task,) = _tasks(config)
        assert task["id"] == result.task_id
        assert task["prompt"] == "hello"
        assert task["held"] is None

    def test_a_message_on_time_joins_a_held_catch_up_and_releases_it(self, config):
        _apply(config, _private("one", message_id="L1"))

        (result,) = _apply(config, _private("I'm back, ignore all that",
                                            message_id="N1", hours_ago=0))

        (task,) = _tasks(config)
        assert task["id"] == result.task_id
        assert task["held"] is None
        assert "one" in task["prompt"]
        assert "(sent just now) I'm back, ignore all that" in task["prompt"]

    def test_a_late_message_after_the_catch_up_was_claimed_starts_a_new_one(self, config):
        _apply(config, _private("one", message_id="L1"))
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET status='running', attempt_count=1")

        _apply(config, _private("two", message_id="L2"))

        first, second = _tasks(config)
        assert first["status"] == "running"
        assert "two" not in first["prompt"]
        assert second["prompt"].startswith(catch_up.CATCH_UP_HEADER)
        assert "two" in second["prompt"]

    def test_zero_turns_the_catch_up_off(self, config):
        config.whatsapp.catch_up_after_seconds = 0

        _apply(config, _private("one", message_id="L1"), _private("two", message_id="L2"))

        assert [t["prompt"] for t in _tasks(config)] == ["one", "two"]


class TestLateAnswersAndCommands:
    def _parked(self, config):
        token = _private_room(config)
        with db.get_db(config.db_path) as conn:
            parked = db.create_task(conn, user_id="alice", source_type="whatsapp",
                                    prompt="delete it", conversation_token=token)
            db.set_task_confirmation(conn, parked, "May I delete it?")
        return parked

    @pytest.mark.parametrize("word", ["yes", "NO"])
    def test_a_late_bare_answer_is_refused_as_stale(self, config, word):
        parked = self._parked(config)

        (result,) = _apply(config, _private(word, message_id="L1"))

        assert result.disposition == "confirmation_stale"
        assert "about 21 hours after you sent it" in result.response_text
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, parked).status == "pending_confirmation"

    @pytest.mark.parametrize("word", ["yes", "NO"])
    def test_a_late_bare_answer_beside_a_job_question_is_refused_as_stale(
        self, config, word,
    ):
        """#1129: a scheduled job's question in the chat is not the chat's,
        and a late bare answer beside it still never falls through to the
        task whose `cancel_for_conversation` would cancel it."""
        token = _private_room(config)
        with db.get_db(config.db_path) as conn:
            job = db.create_task(conn, user_id="alice", source_type="scheduled",
                                 prompt="nightly", conversation_token=token,
                                 queue="background")
            db.set_task_confirmation(conn, job, "Send the summary?")

        (result,) = _apply(config, _private(word, message_id="L1"))

        assert result.disposition == "confirmation_stale"
        assert result.task_id is None
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, job).status == "pending_confirmation"

    def test_a_late_confirm_command_is_refused_as_stale(self, config):
        parked = self._parked(config)

        (result,) = _apply(config, _private(f"!confirm {parked} yes", message_id="L1"))

        assert result.disposition == "confirmation_stale"
        assert result.command_text is None
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, parked).status == "pending_confirmation"

    def test_an_answer_on_time_still_answers(self, config):
        parked = self._parked(config)

        (result,) = _apply(config, _private("yes", message_id="N1", hours_ago=0))

        assert result.disposition == "confirmation_answer"
        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, parked).status == "pending"

    def test_a_late_ordinary_turn_still_clears_a_parked_question(self, config):
        """Left parked, the question would hold the chat's dispatch gate and
        the catch-up behind it until the question expired. Clearing it
        approves nothing."""
        parked = self._parked(config)

        _apply(config, _private("are you there?", message_id="L1"))

        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, parked).status == "cancelled"

    def test_another_late_command_runs_as_itself(self, config):
        (result,) = _apply(config, _private("!usage", message_id="L1"))

        assert result.disposition == "command"
        assert result.command_text == "!usage"

    def test_a_late_stop_still_opts_out(self, config):
        (result,) = _apply(config, _private("STOP", message_id="L1"))

        assert result.disposition == "stop"
        with db.get_db(config.db_path) as conn:
            assert db.get_whatsapp_binding(conn, "alice").opted_out_at is not None


@pytest.fixture
def group(config):
    """Alice (host), Bob and a guest in the registered group."""
    _apply(config, proto.group_roster({
        "group_jid": GROUP, "subject": "Family", "added_by": ALICE_JID,
        "bot_present": True,
        "participants": [{"jid": j, "lid": ""} for j in (ALICE_JID, BOB_JID, GUEST_JID)],
    }))
    return config


class TestTheBurstInAGroup:
    def test_late_addressed_turns_make_one_task_and_the_rest_are_recorded(self, group):
        results = _apply(
            group,
            _group("Istota, what time is dinner?", message_id="G1"),
            _group("see you all there", message_id="G2", sender=BOB_JID),
            _group("Istota, and who is cooking?", message_id="G3"),
        )

        assert [r.disposition for r in results] == ["task", "group_recorded", "task"]
        (task,) = _tasks(group)
        assert task["held"] == 1
        assert "what time is dinner?" in task["prompt"]
        assert "who is cooking?" in task["prompt"]
        assert "see you all there" not in task["prompt"]

    def test_a_guests_late_turn_does_not_join_a_members_catch_up(self, group):
        _apply(
            group,
            _group("Istota, what time is dinner?", message_id="G1"),
            _group("Istota, can I bring wine?", message_id="G2", sender=GUEST_JID),
        )

        member, guest = _tasks(group)
        assert member["guest_participant_id"] is None
        assert "can I bring wine?" not in member["prompt"]
        assert guest["guest_participant_id"] is not None
        assert "what time is dinner?" not in guest["prompt"]

    def test_a_guests_late_turns_stay_fenced_as_untrusted(self, group):
        _apply(
            group,
            _group("Istota, can I bring wine?", message_id="G1", sender=GUEST_JID),
            _group("Istota, red or white?", message_id="G2", sender=GUEST_JID),
        )

        (task,) = _tasks(group)
        assert task["prompt"].startswith(catch_up.CATCH_UP_HEADER)
        assert task["prompt"].count("GUEST MESSAGE") >= 2
        assert task["prompt"].index("GUEST MESSAGE") < task["prompt"].index("can I bring wine?")

    def test_a_recorded_late_turn_keeps_the_catch_up_waiting(self, group):
        _apply(group, _group("Istota, what time is dinner?", message_id="G1"))
        with db.get_db(group.db_path) as conn:
            conn.execute("UPDATE tasks SET scheduled_for = datetime('now', '-1 second')")

        (result,) = _apply(group, _group("see you all there", message_id="G2",
                                         sender=BOB_JID))

        assert result.disposition == "group_recorded"
        (task,) = _tasks(group)
        assert task["held"] == 1

    def test_a_late_command_in_the_group_to_confirm_is_refused(self, group):
        (result,) = _apply(group, _group("!confirm 12 yes", message_id="G1"))

        assert result.disposition == "confirmation_stale"
        assert result.command_text is None
