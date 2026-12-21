"""One private channel and the push rule (email on rooms, stage 5; #625, #628).

A private note about an email thread is never mailed; a parked question's bell
push goes to ntfy and email only, never into a room; and an answer is parked
only when its final paragraph asks.
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from tests.support.mail_sends import capture_sends

from istota import db
from istota.config import (
    Config, EmailConfig, NextcloudConfig, SchedulerConfig, TalkConfig, UserConfig,
)
from istota.notifications.resolvers import confirmation as confirmation_source
from istota.notifications.store import deliver_pending
from istota.rooms import private_replies

from .support.rooms import plain_talk_room

PARTICIPANTS_ALICE = [{"actorType": "users", "actorId": "alice"},
                      {"actorType": "users", "actorId": "bot"}]
QUESTION = "I need your confirmation before sending the invite. Reply yes or no."


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "state.db"
    db.init_db(path)
    workspace = tmp_path / "mount"
    workspace.mkdir()
    return Config(
        db_path=path,
        temp_dir=tmp_path / "temp",
        workspace_path=workspace,
        nextcloud=NextcloudConfig(url="https://cloud.example.com", username="bot",
                                  app_password="secret"),
        talk=TalkConfig(enabled=True, bot_username="bot"),
        email=EmailConfig(enabled=True, bot_email="bot@example.com"),
        scheduler=SchedulerConfig(),
        users={"alice": UserConfig(display_name="Alice",
                                   email_addresses=["alice@example.com"]),
               "bob": UserConfig(display_name="Bob")},
    )


@pytest.fixture
def ntfy(monkeypatch):
    """Every ntfy push, as (user_id, message)."""
    seen = []

    def send(config, user_id, message, **kwargs):
        seen.append((user_id, message))
        return True

    monkeypatch.setattr("istota.notifications.delivery._send_ntfy", send)
    return seen


@pytest.fixture
def smtp():
    """Every mail the bot sends, at the send seam's backend."""
    with capture_sends() as sends:
        yield sends


def _email_thread(conn, name="Thread"):
    token = db.register_room(conn, None, "alice", origin="email", name=name).token
    db.add_room_binding(conn, token, "email", "<root@example.com>")
    db.add_room_member(conn, token, "bob")
    return token


def _shared_talk(conn, name="Family"):
    shape = plain_talk_room(conn, "alice", token="groupref", name=name)
    db.add_room_member(conn, shape.canonical, "bob")
    return shape


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _run(config, task_id, result):
    from istota.scheduler import process_one_task

    with patch("istota.scheduler.execute_task", return_value=(True, result, None, None)):
        process_one_task(config)
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id)


# ---------------------------------------------------------------------------
# The heads-up mail is gone
# ---------------------------------------------------------------------------


class TestNoHeadsUpMail:
    def test_a_private_note_about_an_email_thread_sends_no_mail(self, config, smtp):
        with db.get_db(config.db_path) as conn:
            parent = _email_thread(conn)
            web = db.create_web_chat_room(conn, "alice", "general").token
            delivery = private_replies.deliver_private(
                conn, config, user_id="alice", about_token=parent,
                kind="confirmation", reference="7:abc", body="Shall I?")
        assert delivery.dest.room_token == web
        delivered = asyncio.run(private_replies.send_private(config, delivery, body="Shall I?"))
        # A web room is read from the transcript: nothing was pushed, so the
        # park's own bell row is still owed.
        assert delivered is False
        assert len(smtp) == 0
        (row,) = _rows(config, "SELECT body FROM messages WHERE room_token=?", (web,))
        assert row["body"] == "Shall I?"

    def test_a_whisper_about_an_email_thread_with_no_private_room_goes_to_the_bell(
        self, config, smtp,
    ):
        with db.get_db(config.db_path) as conn:
            parent = _email_thread(conn)
            delivery = private_replies.deliver_private(
                conn, config, user_id="alice", about_token=parent,
                kind="whisper", reference="room-whisper:w1", body="Only for you.")
        assert delivery.dest is None and delivery.notice is not None
        with patch("istota.notifications.store.deliver_pending"):
            assert asyncio.run(private_replies.send_private(
                config, delivery, body="Only for you.")) is False
        assert len(smtp) == 0
        assert _rows(config, "SELECT title FROM notifications WHERE source='task_alert'") == [
            {"title": "Private note about Thread"}]


# ---------------------------------------------------------------------------
# A room-free push
# ---------------------------------------------------------------------------


class TestTheRoomFreePush:
    def test_a_confirmation_row_is_room_free(self, config):
        with db.get_db(config.db_path) as conn:
            result = confirmation_source.write(conn, "alice", task_id=1, title="t", body="b")
        assert result is not None and result.room_free is True

    def test_it_reaches_ntfy_and_never_the_alerts_room(self, config, ntfy, fake_talk):
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            alerts = plain_talk_room(conn, "alice", name="alerts")
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref},ntfy"}
        with db.get_db(config.db_path) as conn:
            result = confirmation_source.write(conn, "alice", task_id=1,
                                               title="Approve?", body="b")
        deliver_pending(config, [result])
        assert [user for user, _ in ntfy] == ["alice"]
        assert fake_talk.calls == []
        assert _rows(config, "SELECT id FROM messages WHERE room_token=?",
                     (alerts.canonical,)) == []
        (row,) = _rows(config, "SELECT last_delivered_at FROM notifications")
        assert row["last_delivered_at"] is not None

    def test_the_control_an_ordinary_alert_still_reaches_talk(self, config, ntfy, fake_talk):
        from istota.notifications.resolvers import task_alert

        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            alerts = plain_talk_room(conn, "alice", name="alerts")
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref},ntfy"}
        with db.get_db(config.db_path) as conn:
            result = task_alert.write(conn, "alice", dedup_key="x", title="Heads up",
                                      body="b", severity="info", actionable=False)
        assert result.room_free is False
        deliver_pending(config, [result])
        assert fake_talk.calls_to(alerts.talk_ref, method="send_message")
        assert len(ntfy) == 1

    def test_with_neither_ntfy_nor_email_nothing_is_pushed_and_the_row_stands(
        self, config, ntfy, fake_talk,
    ):
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            alerts = plain_talk_room(conn, "alice", name="alerts")
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref}"}
        with db.get_db(config.db_path) as conn:
            result = confirmation_source.write(conn, "alice", task_id=1, title="t", body="b")
        deliver_pending(config, [result])
        assert ntfy == [] and fake_talk.calls == []
        (row,) = _rows(config, "SELECT state, last_delivered_at FROM notifications")
        assert row == {"state": "open", "last_delivered_at": None}


# ---------------------------------------------------------------------------
# The email gate's fallback
# ---------------------------------------------------------------------------


class TestTheEmailGateFallback:
    def test_a_prompt_that_reached_nobody_pushes_to_talk(self, config, ntfy, fake_talk):
        """The gate's row is pushed only when its own prompt failed, so the
        question is in no room and the push is not confined to ntfy and email."""
        from istota.skills.email import Email, EmailEnvelope
        from istota.transport.email.inbound import poll_emails

        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            alerts = plain_talk_room(conn, "alice", name="alerts")
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref}"}
        sender = "stranger@elsewhere.example"
        envelope = EmailEnvelope(id="1", subject="Hello", sender=sender,
                                 date="Mon, 01 Jan 2026 12:00:00 +0000", is_read=False)
        email = Email(id="1", subject="Hello", sender=sender,
                      date="Mon, 01 Jan 2026 12:00:00 +0000", body="hi", attachments=[],
                      message_id="<s1@elsewhere.example>", references=None,
                      to=("bot+alice@example.com",), cc=(), authentication_results=None)
        with (
            patch("istota.transport.email.inbound.list_emails", return_value=[envelope]),
            patch("istota.transport.email.inbound.read_email", return_value=email),
            patch("istota.transport.email.inbound.download_attachments", return_value=[]),
            patch("istota.transport.email.inbound._deliver_dmarc_alerts"),
            patch("istota.notifications.delivery.send_confirmation_prompt",
                  return_value=(False, None)),
        ):
            (held,) = poll_emails(config)

        with db.get_db(config.db_path) as conn:
            assert db.get_task(conn, held).status == "pending_confirmation"
        assert fake_talk.calls_to(alerts.talk_ref, method="send_message")
        (row,) = _rows(config, "SELECT last_delivered_at FROM notifications "
                       "WHERE source='confirmation'")
        assert row["last_delivered_at"] is not None


# ---------------------------------------------------------------------------
# Through the scheduler's park
# ---------------------------------------------------------------------------


class TestThePark:
    def test_a_web_origin_park_reaches_ntfy_and_not_talk(self, config, ntfy, fake_talk):
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            alerts = plain_talk_room(conn, "alice", name="alerts")
            web = db.create_web_chat_room(conn, "alice", "general").token
            ident = db.create_task(conn, prompt="send the invite", user_id="alice",
                                   source_type="web", conversation_token=web,
                                   output_target="room")
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref},ntfy"}
        task = _run(config, ident, QUESTION)
        assert task.status == "pending_confirmation"
        assert len(ntfy) == 1
        assert fake_talk.calls_to(alerts.talk_ref) == []

    def test_a_web_only_private_room_pushes_the_bell(self, config, monkeypatch, fake_talk):
        fake_talk.db_path = config.db_path
        delivered = []
        monkeypatch.setattr("istota.scheduler.deliver_pending",
                            lambda config, results: delivered.extend(r for r in results if r))
        with db.get_db(config.db_path) as conn:
            group = _shared_talk(conn)
            db.create_web_chat_room(conn, "alice", "general")
            ident = db.create_task(conn, prompt="invite them", user_id="alice",
                                   source_type="talk", conversation_token=group.canonical,
                                   is_group_chat=True)
        task = _run(config, ident, QUESTION)
        assert task.status == "pending_confirmation"
        (pushed,) = [r for r in delivered if r.notification_id]
        assert pushed.room_free is True

    def test_a_web_only_private_rooms_push_says_the_question_is_there(
        self, config, ntfy, fake_talk,
    ):
        """#661: a web room has no push of its own, so `send_private` reports
        False for it. That is not a failed delivery: the row is in the room,
        and the push says so rather than sending the user to the bell."""
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            thread = _email_thread(conn)
            web = db.create_web_chat_room(conn, "alice", "general").token
            ident = db.create_task(conn, prompt="cancel it", user_id="alice",
                                   source_type="email", conversation_token=thread)
        config.users["alice"].routing = {"alert": "ntfy"}
        task = _run(config, ident, QUESTION)
        assert task.status == "pending_confirmation"
        parked = _rows(config, "SELECT id FROM messages WHERE room_token = ? AND "
                               "delivery_reference LIKE 'private-confirmation:%'", (web,))
        assert len(parked) == 1
        ((_user, message),) = ntfy
        assert message == confirmation_source.PARK_BODY

    def test_an_email_thread_parks_bell_title_is_its_push_title(
        self, config, ntfy, fake_talk,
    ):
        """#663: the row and the push carry `park_title`; the bell rendered the
        held-mail label (`describe_email`) because the task's source is email.
        One item, one title, whichever surface shows it."""
        from istota.notifications.store import list_open

        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            thread = _email_thread(conn)
            ident = db.create_task(conn, prompt="cancel it", user_id="alice",
                                   source_type="email", conversation_token=thread)
            db.mark_email_processed(conn, "1", "carol@example.com",
                                    subject="Standing order", user_id="alice",
                                    task_id=ident, thread_id=thread)
        config.users["alice"].routing = {"alert": "ntfy"}
        with patch("istota.rooms.private_replies.private_room_for", return_value=None):
            assert _run(config, ident, QUESTION).status == "pending_confirmation"
        (stored,) = _rows(config, "SELECT title FROM notifications "
                                  "WHERE source = 'confirmation'")
        assert stored["title"] == confirmation_source.park_title(ident)
        with db.get_db(config.db_path) as conn:
            (item,), _total = list_open(config, conn, "alice")
        assert item.title == stored["title"]
        assert "invite" in item.body

    def test_a_private_park_with_no_private_room_pushes_to_talk(
        self, config, ntfy, fake_talk,
    ):
        """The question is in no room, so its push takes the user's whole
        alert routing rather than ntfy and email alone, which would reach
        nobody who routes alerts to Talk."""
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            group = _shared_talk(conn)
            alerts = plain_talk_room(conn, "alice", name="alerts")
            ident = db.create_task(conn, prompt="invite them", user_id="alice",
                                   source_type="talk", conversation_token=group.canonical,
                                   is_group_chat=True)
        config.users["alice"].routing = {"alert": f"talk:{alerts.talk_ref}"}
        with patch("istota.rooms.private_replies.private_room_for", return_value=None):
            task = _run(config, ident, QUESTION)
        assert task.status == "pending_confirmation"
        (posted,) = fake_talk.calls_to(alerts.talk_ref, method="send_message")
        assert ntfy == []
        # #638: the alerts room gets a notice about the question, never the
        # question itself; the bell shows the question.
        assert "invite" not in posted.args["message"]
        assert f"#{ident}" in posted.args["message"]
        assert "notification" in posted.args["message"]

    def test_the_bell_still_shows_the_question(self, config, fake_talk):
        """The stored row carries fixed text for the push; the bell renders the
        question from the live task, so nothing is lost by the change."""
        from istota.notifications.store import list_open

        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            web = db.create_web_chat_room(conn, "alice", "general").token
            ident = db.create_task(conn, prompt="send the invite", user_id="alice",
                                   source_type="web", conversation_token=web,
                                   output_target="room")
        with patch("istota.scheduler.deliver_pending"):
            _run(config, ident, QUESTION)
        stored = _rows(config, "SELECT title, body FROM notifications "
                               "WHERE source = 'confirmation'")
        assert stored == [{"title": confirmation_source.park_title(ident),
                           "body": confirmation_source.PARK_BODY}]
        with db.get_db(config.db_path) as conn:
            (item,), _total = list_open(config, conn, "alice")
        assert "invite" in item.title + item.body

    def test_a_web_origin_parks_push_carries_no_question(self, config, ntfy, fake_talk):
        fake_talk.db_path = config.db_path
        with db.get_db(config.db_path) as conn:
            web = db.create_web_chat_room(conn, "alice", "general").token
            ident = db.create_task(conn, prompt="send the invite", user_id="alice",
                                   source_type="web", conversation_token=web,
                                   output_target="room")
        config.users["alice"].routing = {"alert": "ntfy"}
        _run(config, ident, QUESTION)
        ((_user, message),) = ntfy
        # ntfy carries the title in a header, so the message is the body alone.
        assert message == confirmation_source.PARK_BODY

    def test_a_talk_private_room_that_delivers_pushes_nothing_more(
        self, config, monkeypatch, fake_talk,
    ):
        fake_talk.db_path = config.db_path
        monkeypatch.setattr("istota.nextcloud.talk.TalkClient.get_participants",
                            AsyncMock(return_value=PARTICIPANTS_ALICE))
        delivered = []
        monkeypatch.setattr("istota.scheduler.deliver_pending",
                            lambda config, results: delivered.extend(r for r in results if r))
        with db.get_db(config.db_path) as conn:
            group = _shared_talk(conn)
            private = plain_talk_room(conn, "alice", name="talk")
            ident = db.create_task(conn, prompt="invite them", user_id="alice",
                                   source_type="talk", conversation_token=group.canonical,
                                   is_group_chat=True)
        task = _run(config, ident, QUESTION)
        assert task.status == "pending_confirmation"
        assert fake_talk.calls_to(private.talk_ref, method="send_message")
        assert [r for r in delivered if r.notification_id] == []

    def test_an_answer_explaining_the_confirmation_card_completes(self, config, fake_talk):
        """#625: an answer about confirmations is not one."""
        fake_talk.db_path = config.db_path
        explanation = (
            "The card under that message is a confirmation. When a task needs "
            "your approval it asks \"Should I proceed?\" and shows Confirm and "
            "Discard buttons.\n\n"
            "> Please confirm the invite to Ana\n\n"
            "Clicking Confirm runs the action; Discard drops it. Nothing is "
            "waiting on you right now."
        )
        with db.get_db(config.db_path) as conn:
            web = db.create_web_chat_room(conn, "alice", "general").token
            ident = db.create_task(conn, prompt="what is this card?", user_id="alice",
                                   source_type="web", conversation_token=web,
                                   output_target="room")
        # The quoted "Should I proceed?" makes it a classifier candidate; the
        # rule alone must not park it, and the classifier here says no.
        with patch("istota.executor.build_narrow_completer",
                   return_value=lambda _prompt: "no"):
            assert _run(config, ident, explanation).status == "completed"
