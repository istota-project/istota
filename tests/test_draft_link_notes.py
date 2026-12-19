"""Review links from the stale-draft nag and the email task's hold alert (#1316, stage 3).

Each queues a fresh `draft_review` link as a note of its own, never inside the
notification body, which is copied into the bell, its mirrors and ntfy. The
note goes to the draft's own room when that is a private Talk room or the
user's WhatsApp chat (a new single offer, the nag only), else to the alert
route when it is exactly one such room (a link-only note), else nowhere.
"""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from istota import db, scheduler
from istota.mail import draft_answers, drafts
from istota.transport.email import outbound

from .support import i18n_polish
from .support.rooms import plain_talk_room
from .test_draft_notices import (
    TOKEN_RE, _get_task, _hold, _links, _notices, _talk_config, _task,
    talk_participants as _talk_participants_fixture, wa_config as _wa_config_fixture,
)
from .test_private_replies import _phone_room, sent as _sent_fixture
from istota.mail.send import Held, OutboundMail

# Fixtures from the neighbouring modules, bound under the names tests request.
sent = _sent_fixture
talk_participants = _talk_participants_fixture
wa_config = _wa_config_fixture
STRANGER = "stranger@example.invalid"


def _route_alerts(config, spec, user="alice"):
    config.users[user].routing = {"alert": spec}


def _age(config, draft_id, hours=25):
    with db.get_db(config.db_path) as conn:
        conn.execute("UPDATE outbound_drafts SET created_at = datetime('now', ?) WHERE id = ?",
                     (f"-{hours} hours", draft_id))


def _held(config, room, *, source_type="whatsapp"):
    task_id = _task(config, room, source_type=source_type)
    with db.get_db(config.db_path) as conn:
        draft_id = _hold(conn, task_id, room)
    _age(config, draft_id)
    return task_id, draft_id


def _roomless(config, *, task=True):
    task_id = _task(config, None, source_type="scheduled") if task else None
    with db.get_db(config.db_path) as conn:
        draft_id = drafts.hold(
            conn, user_id="alice", task_id=task_id, room_token=None,
            to_addrs=[STRANGER], cc_addrs=[], bcc_addrs=[], subject="Weekly report",
            body="Numbers.", html=False, in_reply_to=None, references=None,
            attachments=[], origin_target=None, hold_reason="untrusted_recipient",
        )
    _age(config, draft_id)
    return task_id, draft_id


def _nag(config, *, delivered=True):
    with patch.object(scheduler, "send_notification", return_value=delivered) as notify, \
            patch("istota.async_runtime.run_coro", side_effect=asyncio.run):
        count = scheduler.nag_stale_outbound_drafts(config)
    return count, [call.args[2] for call in notify.call_args_list]


# ---------------------------------------------------------------------------
# The nag
# ---------------------------------------------------------------------------


class TestTheNag:
    def test_a_draft_held_in_the_whatsapp_chat_gets_a_new_offer_there(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        task_id, draft_id = _held(wa_config, room)

        count, messages = _nag(wa_config)

        assert count == 1
        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == f"private-draft_review:{task_id}-nag:{draft_id}"
        assert row["room_token"] == room
        assert row["body"].startswith(
            'Held for your approval: email to stranger@example.invalid (+1 bcc), "Re: Invite". '
            "Reply here to send or discard it, or review it first: https://")
        assert [request.text for request in sent] == [row["body"]]
        (link,) = _links(wa_config)
        assert link["room_token"] == room and link["task_id"] == task_id
        (message,) = messages
        assert message.endswith("A review link was sent to your WhatsApp chat.")
        assert "/istota/secret" not in message and "token=" not in message

    def test_a_roomless_draft_gets_a_link_only_note_on_a_whatsapp_alert_route(
            self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _route_alerts(wa_config, "whatsapp")
        task_id, draft_id = _roomless(wa_config)

        _, (message,) = _nag(wa_config)

        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == f"private-draft_review:{task_id}-nag-{draft_id}:link"
        assert row["room_token"] == room
        assert row["body"].startswith(
            'Held for your approval: email to stranger@example.invalid, "Weekly report". '
            "Review it to send or discard it: https://")
        assert "Reply here" not in row["body"]
        assert len(TOKEN_RE.findall(row["body"])) == 1
        (token,) = TOKEN_RE.findall(row["body"])
        assert f"?token={token} (works once" in row["body"], "an English link carries no hint"
        assert message.endswith("A review link was sent to your WhatsApp chat.")
        assert "token=" not in message

    def test_a_polish_readers_link_only_note_is_polish(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            _phone_room(conn)
            i18n_polish.reads_polish(conn)
            i18n_polish.seed(conn)
        _route_alerts(wa_config, "whatsapp")
        _roomless(wa_config)

        _nag(wa_config)

        (row,) = _notices(wa_config)
        assert row["body"].startswith(
            'Czeka na Twoją zgodę: e-mail do stranger@example.invalid, "Weekly report". '
            "Przejrzyj go, aby wysłać lub odrzucić: https://istota.example.test/istota/secret?token=")
        assert len(TOKEN_RE.findall(row["body"])) == 1
        (token,) = TOKEN_RE.findall(row["body"])
        assert f"?token={token}&lang=pl (działa raz" in row["body"]
        assert [request.text for request in sent] == [row["body"]]

    def test_a_private_talk_alert_route_gets_the_link(
            self, db_path, tmp_path, fake_talk, talk_participants):
        config = _talk_config(db_path, tmp_path)
        with db.get_db(db_path) as conn:
            shape = plain_talk_room(conn, "alice")
        _route_alerts(config, f"talk:{shape.talk_ref}")
        task_id, draft_id = _roomless(config)

        _, (message,) = _nag(config)

        reference = f"private-draft_review:{task_id}-nag-{draft_id}:link"
        assert fake_talk.sent_id_for(reference) is not None
        (row,) = _notices(config)
        assert row["room_token"] == shape.canonical
        assert message.endswith("A review link was sent to your Talk chat.")

    @pytest.mark.parametrize("route", ["ntfy", "sms", "email", "whatsapp,ntfy"])
    def test_no_link_for_any_other_alert_route(self, wa_config, sent, route):
        with db.get_db(wa_config.db_path) as conn:
            _phone_room(conn)
            _phone_room(conn, surface="sms")
        _route_alerts(wa_config, route)
        _roomless(wa_config)

        count, (message,) = _nag(wa_config)

        assert count == 1
        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []
        assert "review link" not in message

    def test_a_draft_with_no_task_gets_no_link(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            _phone_room(conn)
        _route_alerts(wa_config, "whatsapp")
        _roomless(wa_config, task=False)

        _, (message,) = _nag(wa_config)

        assert _notices(wa_config) == [] and _links(wa_config) == []
        assert "review link" not in message

    def test_draft_links_off_queues_nothing(self, wa_config, sent):
        wa_config.email.draft_links = False
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _held(wa_config, room)

        _, (message,) = _nag(wa_config)

        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []
        assert "review link" not in message

    def test_a_retried_nag_keeps_the_posted_link(self, wa_config, sent):
        """An undelivered nag is retried next sweep; the note it already
        posted keeps its link rather than being superseded by a second."""
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _held(wa_config, room)

        assert _nag(wa_config, delivered=False)[0] == 0
        count, (message,) = _nag(wa_config)

        assert count == 1
        assert len(_notices(wa_config)) == 1 and len(sent) == 1
        (link,) = _links(wa_config)
        assert link["used_at"] is None
        assert message.endswith("A review link was sent to your WhatsApp chat.")

    def test_a_note_that_reached_nobody_is_not_claimed(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _held(wa_config, room)

        with patch("istota.rooms.private_replies._send", return_value=False):
            _, (message,) = _nag(wa_config)

        assert "review link" not in message

    def test_a_failure_leaves_the_nag_as_it_was(self, wa_config, sent, caplog):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _, draft_id = _held(wa_config, room)

        with patch.object(draft_answers, "record_link_note", side_effect=RuntimeError("boom")):
            count, (message,) = _nag(wa_config)

        assert count == 1
        assert "review link" not in message
        assert f"Draft {draft_id}: could not write the review link note (RuntimeError)" in caplog.text
        with db.get_db(wa_config.db_path) as conn:
            assert drafts.get(conn, draft_id).nagged_at is not None


# ---------------------------------------------------------------------------
# The email task's hold alert
# ---------------------------------------------------------------------------


def _email_task(config):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, prompt="reply", user_id="alice", source_type="email")
        return db.get_task(conn, task_id)


class TestTheHoldAlert:
    def _hold_reply(self, config, task, delivered):
        def deliver(cfg, results):
            delivered.extend(results)

        with patch.object(outbound, "deliver_pending", side_effect=deliver), \
                patch("istota.async_runtime.run_coro", side_effect=asyncio.run):
            held = outbound._send_task_mail(
                config, task, OutboundMail(to=(STRANGER,), subject="Re: hello", body="the reply"),
            )
        assert isinstance(held, Held)
        return held.draft_id

    def test_a_roomless_hold_sends_a_link_only_note_and_no_link_in_the_alert(
            self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _route_alerts(wa_config, "whatsapp")
        task = _email_task(wa_config)
        delivered = []

        draft_id = self._hold_reply(wa_config, task, delivered)

        (row,) = _notices(wa_config)
        assert row["delivery_reference"] == (
            f"private-draft_review:{task.id}-alert-{draft_id}:link")
        assert row["room_token"] == room
        assert [request.text for request in sent] == [row["body"]]
        (link,) = _links(wa_config)
        assert link["params"] == f'{{"draft_id": {draft_id}}}'
        # The alert itself, and the bell row behind it, carry no link.
        (result,) = delivered
        assert "token=" not in repr(result) and "/istota/secret" not in repr(result)
        with db.get_db(wa_config.db_path) as conn:
            rows = conn.execute("SELECT title, body FROM notifications").fetchall()
        assert rows and not any("token=" in f"{r['title']} {r['body']}" for r in rows)

    def test_an_ntfy_alert_route_gets_no_link(self, wa_config, sent):
        with db.get_db(wa_config.db_path) as conn:
            _phone_room(conn)
        _route_alerts(wa_config, "ntfy")
        delivered = []

        self._hold_reply(wa_config, _email_task(wa_config), delivered)

        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []
        assert len(delivered) == 1

    def test_a_hold_in_its_tasks_private_room_is_left_to_the_tasks_notice(self, wa_config, sent):
        """The task's own notice posts the offer there after the answer; the
        alert queues nothing, so that notice's link is the only one."""
        with db.get_db(wa_config.db_path) as conn:
            room = _phone_room(conn)
        _route_alerts(wa_config, "whatsapp")
        task = _get_task(wa_config, _task(wa_config, room, source_type="scheduled"))

        draft_id = self._hold_reply(wa_config, task, [])

        with db.get_db(wa_config.db_path) as conn:
            assert drafts.get(conn, draft_id).room_token == room
        assert _notices(wa_config) == [] and _links(wa_config) == [] and sent == []
