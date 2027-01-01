"""A quiet job (`silent_unless_action`) is delivered where its target says.

The `ACTION:` / `NO_ACTION:` markers decide whether the answer is posted, the
delivery plan where, and no destination is sent the marker (ISSUE-1632). Every
case runs `process_one_task` over a stubbed model answer.
"""

import asyncio
import json
from unittest.mock import patch

import pytest

from istota import db
from istota.config import (
    Config, EmailConfig, NextcloudConfig, SmsConfig, TalkConfig, UserConfig,
    WhatsAppConfig,
)
from istota.mail.send import Sent
from istota.scheduler import process_one_task

from .support.rooms import plain_talk_room, promoted_room

USER = "testuser"
NEWS = "river is over the bank"
OTHER_TARGETS = ["web:{room}", "talk", "email", "ntfy", "sms", "whatsapp"]


def _inline(coro, *, timeout=None):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


@pytest.fixture
def config(tmp_path, db_path):
    (tmp_path / "mount").mkdir()
    (tmp_path / "temp").mkdir()
    return Config(
        db_path=db_path,
        nextcloud=NextcloudConfig(
            url="https://nc.example.com", username="istota", app_password="s"),
        talk=TalkConfig(enabled=True, bot_username="istota"),
        email=EmailConfig(enabled=True, bot_email="bot@example.com"),
        sms=SmsConfig(enabled=True),
        whatsapp=WhatsAppConfig(enabled=True),
        workspace_path=tmp_path / "mount",
        temp_dir=tmp_path / "temp",
        users={USER: UserConfig(email_addresses=["me@example.com"])},
    )


@pytest.fixture
def sent(config, fake_talk):
    """What each surface was handed, as `(surface, text)`; Talk through the double."""
    out = []

    def mail(_config, _task, mail, **_kwargs):
        out.append(("email", mail.body))
        return Sent("<m@example.com>", None, "none")

    def record(surface):
        async def send(self, target, text, **_kwargs):
            out.append((surface, text))
        return send

    with patch("istota.scheduler.run_coro", side_effect=_inline), \
         patch("istota.scheduler.asyncio.run", side_effect=_inline), \
         patch("istota.scheduler.send_notification", return_value=True), \
         patch("istota.transport.email.outbound._send_task_mail", mail), \
         patch("istota.transport.ntfy.NtfyTransport.deliver", record("ntfy")), \
         patch("istota.transport.sms.SmsTransport.send_record", record("sms")), \
         patch("istota.transport.whatsapp.WhatsAppTransport.send_record", record("whatsapp")):
        yield out


@pytest.fixture
def web_room(config):
    with db.get_db(config.db_path) as conn:
        return db.create_web_chat_room(conn, USER, "River").token


@pytest.fixture
def talk_room(config):
    with db.get_db(config.db_path) as conn:
        return promoted_room(conn, USER)


def _run(config, room, target, answer, *, silent=True, before=None, job=None):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(
            conn, prompt="look at the river", user_id=USER, source_type="scheduled",
            conversation_token=room, output_target=target, heartbeat_silent=silent,
            scheduled_job_id=job,
        )
    if before:
        before(task_id)
    with patch("istota.scheduler.execute_task", return_value=(True, answer, None, None)):
        process_one_task(config)
    return task_id


def _deferred_file(config, task_id, suffix, data):
    from istota.executor import get_user_temp_dir
    directory = get_user_temp_dir(config, USER)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"task_{task_id}_{suffix}.json").write_text(json.dumps(data))


def _talk_posts(fake_talk):
    return [c.args["message"] for c in fake_talk.calls if c.method == "send_message"]


def _rows(config, room):
    with db.get_db(config.db_path) as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT role, body FROM messages WHERE room_token = ? ORDER BY id", (room,))]


def _status(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id).status


def _log(config, task_id):
    with db.get_db(config.db_path) as conn:
        return " | ".join(r[0] for r in conn.execute(
            "SELECT message FROM task_logs WHERE task_id = ? ORDER BY id", (task_id,)))


class TestThePlanDecidesWhere:
    def test_its_own_web_room_gets_one_answer(self, config, sent, fake_talk, web_room):
        task_id = _run(config, web_room, f"web:{web_room}", f"ACTION: {NEWS}")
        assert _rows(config, web_room) == [("assistant", NEWS)]
        assert _talk_posts(fake_talk) == [] and sent == []
        assert "action taken" in _log(config, task_id)

    def test_a_web_target_on_a_talk_room_does_not_post_in_talk(
        self, config, sent, fake_talk, talk_room,
    ):
        _run(config, talk_room.canonical, f"web:{talk_room.canonical}", f"ACTION: {NEWS}")
        assert _rows(config, talk_room.canonical) == [("assistant", NEWS)]
        assert _talk_posts(fake_talk) == []

    def test_another_web_room_gets_a_note(self, config, sent, fake_talk, web_room, talk_room):
        _run(config, talk_room.canonical, f"web:{web_room}", f"ACTION: {NEWS}")
        assert _rows(config, web_room) == [("system", NEWS)]
        assert _rows(config, talk_room.canonical) == []
        assert _talk_posts(fake_talk) == []

    @pytest.mark.parametrize("surface", ["email", "ntfy", "sms", "whatsapp"])
    @pytest.mark.parametrize("answer", [
        f"ACTION: {NEWS}", f"I read the gauge.\nACTION: {NEWS}", NEWS,
    ])
    def test_a_push_surface_gets_it_and_talk_does_not(
        self, config, sent, fake_talk, talk_room, surface, answer,
    ):
        _run(config, talk_room.canonical, surface, answer)
        assert sent == [(surface, NEWS)]
        assert _talk_posts(fake_talk) == []
        assert _rows(config, talk_room.canonical) == []

    def test_several_targets_each_get_it(self, config, sent, fake_talk, talk_room):
        target = f"web:{talk_room.canonical},talk:{talk_room.talk_ref},email,ntfy"
        _run(config, talk_room.canonical, target, f"ACTION: {NEWS}")
        assert sorted(sent) == [("email", NEWS), ("ntfy", NEWS)]
        assert _talk_posts(fake_talk) == [NEWS]
        assert _rows(config, talk_room.canonical) == [("assistant", NEWS)]

    def test_no_target_still_posts_in_the_rooms_talk(self, config, sent, fake_talk, talk_room):
        _run(config, talk_room.canonical, None, f"ACTION: {NEWS}")
        assert _talk_posts(fake_talk) == [NEWS]
        assert _rows(config, talk_room.canonical) == [("assistant", NEWS)]

    @pytest.mark.parametrize("shape,target", [
        ("talk", "none"), ("web", None), ("no room", None),
    ])
    def test_nowhere_to_post_says_so(
        self, config, sent, fake_talk, talk_room, web_room, shape, target,
    ):
        room = {"talk": talk_room.canonical, "web": web_room, "no room": None}[shape]
        task_id = _run(config, room, target, f"ACTION: {NEWS}")
        assert _talk_posts(fake_talk) == [] and sent == []
        assert _status(config, task_id) == "completed"
        log = _log(config, task_id)
        assert "nowhere to post" in log and "action taken" not in log

    def test_an_ordinary_job_with_no_target_still_posts_nowhere(
        self, config, sent, fake_talk, talk_room,
    ):
        _run(config, talk_room.canonical, None, NEWS, silent=False)
        assert _talk_posts(fake_talk) == []


class TestTheMarkersDecideWhether:
    @pytest.mark.parametrize("target", [*OTHER_TARGETS, None, "talk,email,ntfy"])
    def test_no_action_posts_nothing(self, config, sent, fake_talk, talk_room, target):
        room = talk_room.canonical
        target = target and target.format(room=room)
        task_id = _run(config, room, target, "NO_ACTION: the river is low")
        assert _talk_posts(fake_talk) == [] and sent == []
        assert _rows(config, room) == []
        assert "no action needed" in _log(config, task_id)

    def test_no_action_that_reads_like_a_question_does_not_park(
        self, config, sent, fake_talk, talk_room,
    ):
        task_id = _run(config, talk_room.canonical, "talk",
                       "NO_ACTION: nothing new. Should I proceed?")
        assert _status(config, task_id) == "completed"
        assert _talk_posts(fake_talk) == []

    @pytest.mark.parametrize("target", ["talk", None])
    @pytest.mark.parametrize("answer,declared", [
        ("ACTION: The gate is open. Should I proceed?", False),
        ("NO_ACTION: the river is low", True),
        ("NO_ACTION:", True),
    ])
    def test_a_parked_question_carries_no_marker(
        self, config, sent, fake_talk, talk_room, target, answer, declared,
    ):
        def ask(task_id):
            _deferred_file(config, task_id, "confirmation_ask", [{"action": "send it"}])
        task_id = _run(config, talk_room.canonical, target, answer,
                       before=ask if declared else None)
        assert _status(config, task_id) == "pending_confirmation"
        posts = _talk_posts(fake_talk)
        assert posts and not any("ACTION:" in p for p in posts)
        with db.get_db(config.db_path) as conn:
            prompt = db.get_task(conn, task_id).confirmation_prompt
        assert prompt and "ACTION:" not in prompt

    @pytest.mark.parametrize("target", ["web:{web}", "talk", "email", "ntfy"])
    def test_a_marker_with_nothing_after_it_posts_nothing(
        self, config, sent, fake_talk, talk_room, web_room, target,
    ):
        task_id = _run(config, talk_room.canonical, target.format(web=web_room), "ACTION:")
        assert _talk_posts(fake_talk) == [] and sent == []
        assert _rows(config, web_room) == [] and _rows(config, talk_room.canonical) == []
        assert "the answer is empty" in _log(config, task_id)


class TestTheEmailLeg:
    """An ordinary job's prose is not mailed, since the model may have sent its
    mail itself. A quiet job's answer is the message, so it is."""

    def _compose(self, config, body):
        return lambda task_id: _deferred_file(
            config, task_id, "email_output",
            {"subject": "River", "body": body, "format": "plain"})

    def test_a_composed_mail_is_the_one_sent(self, config, sent):
        _run(config, None, "email", "ACTION: mail written.",
             before=self._compose(config, f"ACTION: {NEWS}"))
        assert sent == [("email", NEWS)]

    def test_no_action_inside_a_composed_mail_sends_none(self, config, sent):
        task_id = _run(config, None, "email", "Done.",
                       before=self._compose(config, "NO_ACTION: the river is low"))
        assert sent == []
        assert _status(config, task_id) == "completed"
        assert "it was not sent" in _log(config, task_id)

    @pytest.mark.parametrize("body", [
        "The permit ends Friday.\nACTION: renew it\nBye",
        "The log says NO_ACTION: again.",
    ])
    def test_a_marker_inside_a_composed_mail_is_its_text(self, config, sent, body):
        _run(config, None, "email", "ACTION: mail written.",
             before=self._compose(config, body))
        assert sent == [("email", body)]

    @pytest.mark.parametrize("to,mailed", [
        ("me@example.com", []), ("friend@example.com, Me <ME@example.com>", []),
        ("friend@example.com", [("email", NEWS)]),
    ])
    def test_a_job_that_mailed_its_user_itself_does_not_mail_twice(
        self, config, sent, to, mailed,
    ):
        def mail_it(task_id):
            with db.get_db(config.db_path) as conn:
                db.record_sent_email(conn, user_id=USER, message_id="<own@example.com>",
                                     to_addr=to, task_id=task_id)
        _run(config, None, "email", f"ACTION: {NEWS}", before=mail_it)
        assert sent == mailed

    def test_an_ordinary_jobs_prose_is_still_not_mailed(self, config, sent):
        _run(config, None, "email", NEWS, silent=False)
        assert sent == []


class TestPublishing:
    """`publish_shared_kv` stores the answer without its marker (ISSUE-1647)."""

    def _publish(self, config, answer, *, silent=True):
        config.admin_users = {USER}
        with db.get_db(config.db_path) as conn:
            db.shared_kv_set(conn, "briefing_shared_blocks", "river",
                             json.dumps({"text": "last good", "trusted": False}), USER)
            job = conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, "
                "enabled, silent_unless_action, publish_shared_kv, consecutive_failures) "
                "VALUES (?, 'river', '0 7 * * *', 'look', 1, ?, 'river', 2)",
                (USER, int(silent))).lastrowid
        _run(config, None, None, answer, silent=silent, job=job)
        with db.get_db(config.db_path) as conn:
            stored = db.shared_kv_get(conn, "briefing_shared_blocks", "river")
            assert db.get_scheduled_job(conn, job).consecutive_failures == 0
        return json.loads(stored["value"])["text"]

    @pytest.mark.parametrize("answer", [
        f"ACTION: {NEWS}", f"I read the gauge.\nACTION: {NEWS}", NEWS,
    ])
    def test_a_quiet_job_publishes_what_it_posts(self, config, sent, answer):
        assert self._publish(config, answer) == NEWS

    @pytest.mark.parametrize("answer", ["NO_ACTION: the river is low", "ACTION:"])
    def test_a_quiet_job_with_nothing_to_post_keeps_the_last_content(
        self, config, sent, answer,
    ):
        assert self._publish(config, answer) == "last good"

    def test_an_ordinary_jobs_text_is_published_as_it_is(self, config, sent):
        assert self._publish(config, f"ACTION: {NEWS}", silent=False) == f"ACTION: {NEWS}"


def test_a_plain_talk_room_without_a_target_is_a_talk_destination(config):
    """The default belongs to the plan, so every reader of it agrees."""
    from istota.transport import make_registry
    from istota.transport.routing import resolve_delivery_plan

    with db.get_db(config.db_path) as conn:
        room = plain_talk_room(conn, USER)
    task = db.Task(id=1, status="running", source_type="scheduled", user_id=USER,
                   prompt="x", conversation_token=room.canonical, heartbeat_silent=True)
    plan = resolve_delivery_plan(config, task, make_registry(config))
    assert [(d.surface, d.channel) for d in plan] == [("talk", room.talk_ref)]
