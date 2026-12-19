"""The hold notice (#1316, stage 2): a daemon message after a task held mail.

After a task's answer is delivered, `scheduler._write_draft_notices` posts one
`draft_review` private reply in the same room when that room is a private Talk
room or the user's own WhatsApp chat: what was held, and a one-use review link
per draft. Its body carries live links, so the row is kept out of Talk
history, a quote of it reads as fixed text, a push previews fixed text, and
no token reaches a log line, a task log or an event.
"""

from __future__ import annotations

import asyncio
import logging
import re
from unittest.mock import AsyncMock, patch

import pytest

from istota import db
from istota.config import (
    Config, EmailConfig, NextcloudConfig, SchedulerConfig, SiteConfig, TalkConfig, UserConfig,
    WebConfig,
)
from istota.context import build_talk_context
from istota.mail import draft_answers, drafts
from istota.rooms import private_replies
from istota.scheduler import _write_draft_notices, process_one_task

from .support import i18n_polish
from .support.rooms import plain_talk_room
from .test_private_replies import (
    _config as _whatsapp_config, _phone_room, _shared_talk, _whatsapp_group, sent as _sent_fixture,
)

sent = _sent_fixture
TOKEN_RE = re.compile(r"/istota/secret\?token=([A-Za-z0-9_-]+)")
TALK_PARTICIPANTS = [{"actorType": "users", "actorId": "alice"},
                     {"actorType": "users", "actorId": "istota"}]


def _talk_config(db_path, tmp_path, **email):
    mount = tmp_path / "mount"
    mount.mkdir(exist_ok=True)
    return Config(
        db_path=db_path,
        nextcloud=NextcloudConfig(url="https://nc.example.com", username="istota", app_password="s"),
        talk=TalkConfig(enabled=True, bot_username="istota"),
        email=EmailConfig(enabled=False, **email),
        scheduler=SchedulerConfig(),
        site=SiteConfig(hostname="istota.example.test"),
        web=WebConfig(enabled=True),
        workspace_path=mount,
        temp_dir=tmp_path / "temp",
        users={"alice": UserConfig(display_name="Alice")},
    )


@pytest.fixture
def talk_participants(monkeypatch):
    participants = AsyncMock(return_value=TALK_PARTICIPANTS)
    monkeypatch.setattr("istota.nextcloud.talk.TalkClient.get_participants", participants)
    return participants


@pytest.fixture
def wa_config(tmp_path):
    config = _whatsapp_config(tmp_path)
    config.site = SiteConfig(hostname="istota.example.test")
    config.web = WebConfig(enabled=True)
    return config


def _hold(conn, task_id, room, *, subject="Re: Invite", to="stranger@example.invalid", user="alice"):
    return drafts.hold(
        conn, user_id=user, task_id=task_id, room_token=room,
        to_addrs=[to], cc_addrs=[], bcc_addrs=["hidden@example.invalid"],
        subject=subject, body="Tuesday works.", html=False, in_reply_to=None,
        references=None, attachments=[], origin_target=f"room:{room}",
        hold_reason="untrusted_recipient",
    )


def _task(config, room, *, source_type="whatsapp", user="alice"):
    with db.get_db(config.db_path) as conn:
        return db.create_task(conn, prompt="write to the stranger", user_id=user,
                              source_type=source_type, conversation_token=room)


def _get_task(config, task_id):
    with db.get_db(config.db_path) as conn:
        return db.get_task(conn, task_id)


def _rows(config, sql, params=()):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _notices(config):
    return _rows(config, "SELECT * FROM messages WHERE delivery_reference LIKE "
                         "'private-draft_review:%' ORDER BY id")


def _links(config):
    return _rows(config, "SELECT * FROM secret_links WHERE intent = 'draft_review' ORDER BY id")


def _offer(config, room):
    with db.get_db(config.db_path) as conn:
        return draft_answers.open_offer(conn, user_id="alice", room_token=room)


def _notify(config, task_id):
    with patch("istota.scheduler.run_coro", side_effect=asyncio.run):
        _write_draft_notices(config, _get_task(config, task_id))


# ---------------------------------------------------------------------------
# Through the scheduler: the notice follows the answer
# ---------------------------------------------------------------------------


class TestAfterTheAnswer:
    def test_a_private_talk_room_gets_the_notice_after_the_answer(
            self, db_path, tmp_path, fake_talk, talk_participants):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id = _task(config, shape.canonical, source_type="talk")
        held = []

        def execute(*args, **kwargs):
            with db.get_db(db_path) as conn:
                held.append(_hold(conn, task_id, shape.canonical))
            return True, "I've drafted the mail; it waits for your approval.", None, None

        with patch("istota.scheduler.execute_task", side_effect=execute), \
                patch("istota.scheduler.run_coro", side_effect=asyncio.run):
            assert process_one_task(config) == (task_id, True)

        reference = f"private-draft_review:{task_id}:{held[0]}"
        answer = fake_talk.sent_id_for(f"istota:task:{task_id}:result")
        notice = fake_talk.sent_id_for(reference)
        assert answer is not None and notice is not None
        assert notice > answer, "the notice must be the last thing the bot said"
        (row,) = _notices(config)
        assert row["delivery_reference"] == reference and row["role"] == "system"
        assert row["room_token"] == shape.canonical
        assert row["body"].startswith(
            'Held for your approval: email to stranger@example.invalid (+1 bcc), "Re: Invite". '
            "Reply here to send or discard it, or review it first: "
            "https://istota.example.test/istota/secret?token=")
        (token,) = TOKEN_RE.findall(row["body"])
        assert f"?token={token} (works once" in row["body"], "an English link carries no hint"
        (link,) = _links(config)
        assert link["room_token"] == shape.canonical and link["task_id"] == task_id
        assert _get_task(config, task_id).status == "completed"
        offer = _offer(config, shape.canonical)
        assert offer is not None and offer.draft_id == held[0], \
            "the notice's own post leaves its offer open"

    def test_the_private_whatsapp_chat_gets_the_notice_after_the_answer(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        held = []

        def execute(*args, **kwargs):
            with db.get_db(wa_config.db_path) as conn:
                held.append(_hold(conn, task_id, room))
            return True, "Drafted; it waits for your approval.", None, None

        with patch("istota.scheduler.execute_task", side_effect=execute), \
                patch("istota.scheduler.run_coro", side_effect=asyncio.run):
            assert process_one_task(wa_config) == (task_id, True)

        texts = [request.text for request in sent]
        assert texts[0] == "Drafted; it waits for your approval."
        assert texts[-1].startswith('Held for your approval: email to stranger@example.invalid')
        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == f"private-draft_review:{task_id}:{held[0]}"
        assert row["origin_surface"] == "whatsapp" and row["body"] == texts[-1]
        offer = _offer(wa_config, room)
        assert offer is not None and offer.draft_id == held[0], \
            "the notice's own send leaves its offer open"

    def test_a_notice_that_reached_nobody_opens_no_offer_and_its_link_dies(
            self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
            db.set_whatsapp_opt_out(conn, "alice", True)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room)

        _notify(wa_config, task_id)

        assert sent == [], "the opt-out refused the send"
        (row,) = _notices(wa_config)
        assert _offer(wa_config, room) is None
        (link,) = _links(wa_config)
        assert link["used_at"] is not None and link["outcome"] == "failed"

    def test_a_talk_notice_that_was_not_posted_opens_no_offer(
            self, db_path, tmp_path, fake_talk, talk_participants):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id = _task(config, shape.canonical, source_type="talk")
        with db.get_db(db_path) as conn:
            _hold(conn, task_id, shape.canonical)

        with patch("istota.transport.talk.TalkTransport.deliver", AsyncMock(return_value=None)):
            _notify(config, task_id)

        assert len(_notices(config)) == 1
        assert _offer(config, shape.canonical) is None
        (link,) = _links(config)
        assert link["outcome"] == "failed"

    def test_a_failed_step_leaves_the_task_completed(
            self, db_path, tmp_path, fake_talk, talk_participants, caplog):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        task_id = _task(config, shape.canonical, source_type="talk")

        def execute(*args, **kwargs):
            with db.get_db(db_path) as conn:
                _hold(conn, task_id, shape.canonical)
            return True, "Drafted.", None, None

        with patch("istota.scheduler.execute_task", side_effect=execute), \
                patch("istota.scheduler.run_coro", side_effect=asyncio.run), \
                patch.object(draft_answers, "record_notice", side_effect=RuntimeError("boom")), \
                caplog.at_level(logging.WARNING, logger="istota.scheduler"):
            assert process_one_task(config) == (task_id, True)

        assert _get_task(config, task_id).status == "completed"
        assert fake_talk.sent_id_for(f"istota:task:{task_id}:result") is not None
        assert _notices(config) == [] and _links(config) == []
        assert "could not write the held mail notice (RuntimeError)" in caplog.text

    def test_a_task_that_will_retry_posts_no_notice_yet(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)

        def execute(*args, **kwargs):
            with db.get_db(wa_config.db_path) as conn:
                _hold(conn, task_id, room)
            return False, "Connection reset by peer", None, None

        with patch("istota.scheduler.execute_task", side_effect=execute), \
                patch("istota.scheduler.run_coro", side_effect=asyncio.run):
            process_one_task(wa_config)

        assert _get_task(wa_config, task_id).status == "pending"
        assert _notices(wa_config) == [] and _links(wa_config) == []


# ---------------------------------------------------------------------------
# Where a notice goes, and its shape
# ---------------------------------------------------------------------------


class TestWhere:
    @pytest.mark.parametrize("build", ["web", "sms", "shared_talk", "whatsapp_group"])
    def test_no_notice_outside_a_private_talk_room_or_the_whatsapp_chat(
            self, wa_config, sent, build):
        with db.get_db(wa_config.db_path) as conn:
            room = {
                "web": lambda: db.create_web_chat_room(conn, "alice", "general").token,
                "sms": lambda: _phone_room(conn, surface="sms"),
                "shared_talk": lambda: _shared_talk(conn),
                "whatsapp_group": lambda: _whatsapp_group(conn),
            }[build]()
        task_id = _task(wa_config, room, source_type="web")
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room)
        _notify(wa_config, task_id)
        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []

    def test_draft_links_off_posts_nothing(self, wa_config, sent):
        wa_config.email.draft_links = False
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room)
        _notify(wa_config, task_id)
        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []

    def test_another_tasks_draft_is_not_in_the_notice(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        earlier = _task(wa_config, room)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, earlier, room, subject="Earlier")
            mine = _hold(conn, task_id, room, subject="Mine")
        _notify(wa_config, task_id)
        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == f"private-draft_review:{task_id}:{mine}"
        assert "Earlier" not in row["body"]


class TestShape:
    def test_several_drafts_are_a_multi_offer_with_a_link_each(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            first = _hold(conn, task_id, room, subject="One")
            second = _hold(conn, task_id, room, subject="Two", to="other@example.invalid")
        _notify(wa_config, task_id)
        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == f"private-draft_review:{task_id}:multi"
        lines = row["body"].split("\n")
        assert lines[0] == "Emails held for your approval: 2. Review each one to send or discard it:"
        assert lines[1].startswith(f'#{first} to stranger@example.invalid (+1 bcc), "One": https://')
        assert lines[2].startswith(f'#{second} to other@example.invalid (+1 bcc), "Two": https://')
        assert lines[3].startswith("Links work once, until ")
        assert len(set(TOKEN_RE.findall(row["body"]))) == 2
        links = _links(wa_config)
        assert sorted(link["params"] for link in links) == sorted(
            [f'{{"draft_id": {first}}}', f'{{"draft_id": {second}}}'])

    def test_the_subject_is_flattened_and_cut(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room, subject="Line one\nLine two " + "x" * 300)
        _notify(wa_config, task_id)
        (row,) = _notices(wa_config)
        subject = row["body"].split('"')[1]
        assert "\n" not in subject and len(subject) == draft_answers.NOTICE_SUBJECT_CHARS

    def test_a_polish_reader_gets_the_notice_in_polish(self, wa_config, sent, monkeypatch):
        from istota.webui import secret_links

        clocks = []
        real_clock = secret_links.local_clock

        def clock(*args, **kwargs):
            clocks.append(kwargs.get("language"))
            return real_clock(*args, **kwargs)

        monkeypatch.setattr(secret_links, "local_clock", clock)
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
            i18n_polish.reads_polish(conn)
            i18n_polish.seed(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room)

        _notify(wa_config, task_id)

        (row,) = _notices(wa_config)
        assert row["body"].startswith(
            'Czeka na Twoją zgodę: e-mail do stranger@example.invalid (+1 UDW), "Re: Invite". '
            "Odpowiedz tutaj, aby go wysłać lub odrzucić, albo najpierw go przejrzyj: "
            "https://istota.example.test/istota/secret?token=")
        assert re.search(r" \(działa raz, do \d\d:\d\d( UTC)?\)\.$", row["body"])
        assert len(TOKEN_RE.findall(row["body"])) == 1
        (token,) = TOKEN_RE.findall(row["body"])
        assert f"?token={token}&lang=pl (działa raz" in row["body"], "the link carries the hint"
        assert [request.text for request in sent] == [row["body"]]
        assert clocks == ["pl"], "the expiry is formatted in the reader's language"

    def test_running_the_step_again_issues_no_second_link(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            _hold(conn, task_id, room)
        _notify(wa_config, task_id)
        _notify(wa_config, task_id)
        assert len(_notices(wa_config)) == 1
        (link,) = _links(wa_config)
        assert link["used_at"] is None, "the posted link must not be superseded"
        assert len(sent) == 1

    def test_a_link_that_cannot_be_issued_writes_no_notice(self, wa_config, sent, caplog):
        from istota.webui import secret_links

        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(wa_config, room)
        with db.get_db(wa_config.db_path) as conn:
            draft_id = _hold(conn, task_id, room)
        with patch.object(secret_links, "issue", side_effect=secret_links.SecretLinkError("invalid")), \
                caplog.at_level(logging.WARNING):
            _notify(wa_config, task_id)
        assert _notices(wa_config) == [] and sent == []
        assert f"no review link for draft {draft_id} (SecretLinkError)" in caplog.text
        with db.get_db(wa_config.db_path) as conn:
            assert drafts.get(conn, draft_id).status == "pending"


# ---------------------------------------------------------------------------
# The links stay out of the model's reach
# ---------------------------------------------------------------------------


class TestTheLinkStaysOut:
    def _posted(self, config):
        with db.get_db(config.db_path) as conn:
            room = _phone_room(conn)
        task_id = _task(config, room)
        with db.get_db(config.db_path) as conn:
            _hold(conn, task_id, room)
        _notify(config, task_id)
        (row,) = _notices(config)
        (token,) = TOKEN_RE.findall(row["body"])
        return task_id, room, row, token

    def test_the_notice_is_not_talk_history(self):
        raw = [
            {"id": 1, "actorId": "alice", "actorType": "users", "message": "mail Bob",
             "messageType": "comment", "timestamp": 1000, "messageParameters": {}},
            {"id": 2, "actorId": "istota", "actorType": "users",
             "message": "Held for your approval: ... https://x/istota/secret?token=abc",
             "messageType": "comment", "timestamp": 1001, "messageParameters": {},
             "referenceId": "private-draft_review:7:3"},
        ]
        assert [m.message_id for m in build_talk_context(raw, "istota", {})] == [1]

    def test_a_quote_reads_as_fixed_text_on_every_surface(self, wa_config, sent):
        _, room, row, token = self._posted(wa_config)
        # Web: the reply target the send route snapshots.
        with db.get_db(wa_config.db_path) as conn:
            target = db.get_reply_target(conn, row["id"])
        assert private_replies.reply_snapshot(target[1], target[2]) == "the held mail notice"
        # Talk: the parent's referenceId.
        assert private_replies.reply_snapshot(row["body"], row["delivery_reference"]) \
            == private_replies.DRAFT_REVIEW_SNAPSHOT
        # WhatsApp: a quote of the message the notice was sent as.
        with db.get_db(wa_config.db_path) as conn:
            quoted = private_replies.quoted_private_reply(
                conn, user_id="alice", quoted_id="BOT1", room_token=room)
        assert quoted == (row["id"], "the held mail notice")
        assert token not in quoted[1]

    def test_a_push_preview_shows_fixed_text(self):
        from istota.push import dispatch

        row = {"room_token": "r", "room_name": "WhatsApp", "room_id": None,
               "created_at": "2026-12-18T10:00:00Z",
               "body": "Held ... https://x/istota/secret?token=abc",
               "delivery_reference": "private-draft_review:7:3"}
        (alert,) = list(dispatch._chat_pushes([row], 1, True, 0))
        assert "token=" not in repr(alert)
        assert dispatch.DRAFT_REVIEW_PUSH_BODY in repr(alert)

    def test_no_token_in_task_logs_events_or_the_log(self, wa_config, sent, caplog):
        with caplog.at_level(logging.DEBUG):
            task_id, _, _, token = self._posted(wa_config)
        assert token not in caplog.text
        task_logs = _rows(wa_config, "SELECT message FROM task_logs WHERE task_id = ?", (task_id,))
        assert "Held mail notice written" in [r["message"] for r in task_logs]
        assert not any(token in r["message"] for r in task_logs)
        events = _rows(wa_config, "SELECT * FROM task_events WHERE task_id = ?", (task_id,))
        assert not any(token in str(e) for e in events)
        assert not any(token in str(r) for r in _links(wa_config))

    def test_the_skill_cli_hold_reply_carries_no_link(self):
        from istota.skills.email import _held_message

        message = _held_message("untrusted_recipient", ["stranger@example.invalid"])
        assert "http" not in message and "token" not in message
