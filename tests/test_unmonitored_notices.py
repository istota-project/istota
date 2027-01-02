"""What an account nobody reads would tell its owner, told to its keepers.

One row on the account and many readers: who sees it and who does not, which
numbers it moves, and what closes it. Then the pushes, which go to each keeper
by that keeper's own routes. Who the keepers are is
`test_unmonitored_keepers.py`'s, and answering for the account
`test_unmonitored_answers.py`'s.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from istota import confirmations, db, scheduler, user_profiles
from istota.config import EmailConfig, NextcloudConfig, SmsConfig, TalkConfig, UserConfig
from istota.groups import service
from istota.mail import drafts
from istota.notifications import keepers, sources, store
from istota.notifications.delivery import send_confirmation_prompt, send_notification
from istota.notifications.resolvers import outbound_draft, task_alert
from istota.notifications.resolvers import confirmation as confirmation_source

from tests.support.talk_double import FakeTalkClient, talk_bot_client
from tests.test_web_notifications import (  # noqa: F401
    ORIGIN, _db_path, _login, _registry, client,
)

URL = "/istota/api/notifications"
DESK = "frontdesk"
LABEL = "Front desk"


@pytest.fixture
def desk(client):  # noqa: F811
    """The web config with a front desk, kept by the group alice and bob are in."""
    import istota.webui.app as web

    config = web._config
    config.users.update({
        "carol": UserConfig(display_name="Carol"), DESK: UserConfig(display_name=LABEL),
    })
    for name in list(config.users):
        user_profiles.ensure_profile(config.db_path, name, display_name=config.users[name].display_name)
    with db.get_db(config.db_path) as conn:
        service.create_group(conn, config, "support", actor_id="dana", is_admin=True, expected_revision=0,
                             owners=["alice"], display_name="Support")
        db.add_group_member(conn, "support", "bob", added_by="dana")
    _answers_to("group:support")
    return config


def _answers_to(value, account=DESK):
    user_profiles.update_profile(_db_path(), account, answers_to=value)


def _alert(user=DESK, key="task:1:note", **kwargs):
    with db.get_db(_db_path()) as conn:
        return task_alert.write(conn, user, dedup_key=key, title="Something happened", **kwargs).notification_id


def _quiet(task_id=9, user=DESK):
    return _alert(user, task_alert.mail_quiet_key(task_id), body="Nothing to do.", push=False)


def _question(user=DESK):
    with db.get_db(_db_path()) as conn:
        token = f"room-{user}"
        db.register_room(conn, token, user, origin="web", name="Room")
        task_id = db.create_task(conn, prompt="do the thing", user_id=user, source_type="web",
                                 conversation_token=token)
        db.add_message(conn, token, role="user", body="do the thing", origin_surface="web",
                       task_id=task_id, author_user_id=user)
        db.set_task_confirmation(conn, task_id, "Shall I proceed?")
        confirmation_source.write(conn, user, task_id=task_id, title="A question")
    return task_id


def _draft(user=DESK, task_id=None):
    with db.get_db(_db_path()) as conn:
        draft_id = drafts.hold(
            conn, user_id=user, task_id=task_id, room_token=f"room-{user}" if task_id else None,
            to_addrs=["someone@example.com"], cc_addrs=[], bcc_addrs=[], subject="Re: hello",
            body="the reply", html=False, in_reply_to=None, references=None, attachments=[],
            origin_target=None, hold_reason="untrusted_recipient")
        outbound_draft.write(conn, user, draft_id=draft_id, title="A held reply")
    return draft_id


def _stored(notification_id):
    with db.get_db(_db_path()) as conn:
        return conn.execute("SELECT * FROM notifications WHERE id = ?", (notification_id,)).fetchone()


def _age(notification_id, stamp="2020-01-01T00:00:00.000Z"):
    with db.get_db(_db_path()) as conn:
        conn.execute("UPDATE notifications SET updated_at = ? WHERE id = ?", (stamp, notification_id))


class _Reader:
    def __init__(self, client, cookies):  # noqa: F811
        self.client, self.cookies = client, cookies

    async def listing(self, **params):
        answer = await self.client.get(URL, cookies=self.cookies, params=params)
        assert answer.status_code == 200
        return answer.json()

    async def rows(self, **params):
        return (await self.listing(**params))["notifications"]

    async def row(self):
        row, = await self.rows()
        return row

    async def count(self):
        return (await self.client.get(f"{URL}/count", cookies=self.cookies)).json()

    async def dismiss(self, notification_id):
        answer = await self.client.post(f"{URL}/{notification_id}/dismiss", cookies=self.cookies, headers=ORIGIN)
        return answer.status_code

    async def see(self, *ids):
        seen = [{"id": i, "updated_at": _stored(i)["updated_at"]} for i in ids]
        answer = await self.client.post(f"{URL}/seen", cookies=self.cookies, headers=ORIGIN, json={"seen": seen})
        assert answer.status_code == 200


@pytest.fixture
def sign_in(client):  # noqa: F811
    async def _sign_in(username):
        return _Reader(client, dict(await _login(client, username)))
    return _sign_in


class TestWhoReads:
    @pytest.mark.parametrize("keeper", ["alice", "bob"])
    async def test_every_member_reads_the_one_row(self, desk, sign_in, keeper):
        row_id = _alert()
        reader = await sign_in(keeper)
        row = await reader.row()
        assert (row["id"], row["title"]) == (row_id, "Something happened")
        assert row["from_account"] == {"id": DESK, "label": LABEL}
        assert (await reader.count())["open"] == 1

    async def test_a_single_keeper_reads_it(self, desk, sign_in):
        _answers_to("user:carol")
        _alert()
        assert (await (await sign_in("carol")).row())["from_account"]["id"] == DESK
        assert await (await sign_in("alice")).rows() == []

    async def _learns_nothing(self, reader, row_id):
        listing = await reader.listing()
        assert (listing["notifications"], listing["total_open"]) == ([], 0)
        counts = await reader.count()
        assert (counts["open"], counts["actionable"], counts["push_badge"]) == (0, 0, 0)
        # The answer for an id that never existed.
        assert await reader.dismiss(row_id) == await reader.dismiss(10**6) == 404
        await reader.see(row_id)
        stored = _stored(row_id)
        assert (stored["state"], stored["seen_at"]) == ("open", None)

    async def test_nobody_else_learns_of_it(self, desk, sign_in):
        await self._learns_nothing(await sign_in("carol"), _alert())

    async def test_a_member_who_leaves_loses_it_at_the_next_request(self, desk, sign_in):
        row_id = _alert()
        reader = await sign_in("bob")
        assert len(await reader.rows()) == 1
        with db.get_db(_db_path()) as conn:
            db.end_group_membership(conn, "support", "bob", ended_by="dana")
        await self._learns_nothing(reader, row_id)

    async def test_an_archived_group_reads_nothing(self, desk, sign_in):
        row_id = _alert()
        with db.get_db(_db_path()) as conn:
            revision = db.get_group(conn, "support")["revision"]
        with db.get_db(_db_path()) as conn:
            service.archive_group(conn, "support", actor_id="dana", is_admin=True, confirm=True,
                                  expected_revision=revision)
        await self._learns_nothing(await sign_in("alice"), row_id)

    async def test_clearing_the_setting_returns_the_row_to_the_account(self, desk, sign_in):
        row_id = _alert()
        _answers_to("")
        await self._learns_nothing(await sign_in("alice"), row_id)
        assert (await (await sign_in(DESK)).row())["from_account"] is None

    async def test_a_member_who_joins_sees_what_is_open(self, desk, sign_in):
        _alert()
        with db.get_db(_db_path()) as conn:
            db.add_group_member(conn, "support", "carol", added_by="dana")
        assert (await (await sign_in("carol")).count())["open"] == 1

    async def test_the_account_itself_reads_its_own_rows_as_its_own(self, desk, sign_in):
        _question()
        row = await (await sign_in(DESK)).row()
        assert row["from_account"] is None
        assert "open" in {action["id"] for action in row["actions"]}

    async def test_the_readers_own_rows_carry_no_account(self, desk, sign_in):
        _alert("alice")
        _alert()
        labels = {(row["from_account"] or {}).get("id") for row in await (await sign_in("alice")).rows()}
        assert labels == {None, DESK}


class TestAnOrdinaryAccount:
    async def test_its_row_and_its_seen_rule_are_unchanged(self, desk, sign_in):
        row_id = _alert("carol")
        reader = await sign_in("carol")
        row = await reader.row()
        assert (row["from_account"], row["quiet"]) == (None, False)
        assert row["status_note"] == task_alert.STATUS_NOTE
        await reader.see(row_id)
        assert _stored(row_id)["state"] == "resolved"

    def test_the_question_costs_one_read_while_no_account_is_kept(self, desk):
        """The bell and the stream ask it on every poll of every tab."""
        _answers_to("")
        with db.get_db(_db_path()) as conn:
            statements = []
            conn.set_trace_callback(statements.append)
            assert keepers.accounts_kept_by(conn, desk, "alice") == []
        assert len(statements) == 1

    def test_the_question_costs_no_more_in_a_larger_group(self, desk):
        def cost():
            with db.get_db(_db_path()) as conn:
                statements = []
                conn.set_trace_callback(statements.append)
                assert keepers.accounts_kept_by(conn, desk, "alice") == [DESK]
            return len(statements)

        before = cost()
        with db.get_db(_db_path()) as conn:
            for n in range(5):
                desk.users[f"member{n}"] = UserConfig()
                db.add_group_member(conn, "support", f"member{n}", added_by="dana")
        assert cost() == before


class TestWhatAKeeperIsOffered:
    async def test_a_question_keeps_its_two_answers_and_loses_open(self, desk, sign_in):
        task_id = _question()
        with db.get_db(_db_path()) as conn:
            digest = confirmations.question_digest(db.get_task(conn, task_id))
        row = await (await sign_in("alice")).row()
        assert [action["endpoint"] for action in row["actions"]] == [
            f"/chat/tasks/{task_id}/confirm/{digest}", f"/chat/tasks/{task_id}/cancel/{digest}"]
        assert row["actionable"] is True
        assert (row["link"], row["status_note"]) == (None, None)

    async def test_a_held_reply_keeps_send_and_discard(self, desk, sign_in):
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        with db.get_db(_db_path()) as conn:
            digest = drafts.review_digest(drafts.get(conn, draft_id))
        rows = await (await sign_in("alice")).rows()
        row, = [r for r in rows if r["source"] == "outbound_draft"]
        assert [action["endpoint"] for action in row["actions"]] == [
            f"/chat/drafts/{draft_id}/approve/{digest}", f"/chat/drafts/{draft_id}/discard"]

    async def test_an_interrupted_send_keeps_dismiss(self, desk, sign_in):
        draft_id = _draft()
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE outbound_drafts SET status = 'sending' WHERE id = ?", (draft_id,))
        row = await (await sign_in("alice")).row()
        assert [action["endpoint"] for action in row["actions"]] == [f"/chat/drafts/{draft_id}/dismiss"]

    async def test_a_send_in_progress_still_cannot_be_dismissed(self, desk, sign_in, monkeypatch):
        draft_id = _draft()
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE outbound_drafts SET status = 'sending' WHERE id = ?", (draft_id,))
        monkeypatch.setattr(drafts, "send_in_progress", lambda config, wanted: wanted == draft_id)
        row = await (await sign_in("alice")).row()
        assert (row["dismissible"], row["status_note"]) == (False, outbound_draft._SENDING_NOTE)

    def _sign_in_only(self, row):
        assert row["actions"] == []
        assert (row["link"], row["actionable"], row["dismissible"]) == (None, False, True)
        assert row["status_note"] == f"Sign in as {LABEL} to open this."

    async def test_a_relay_hold_is_the_accounts_own_to_answer(self, desk, sign_in):
        """It is bound to a preview shown to its owner, Decline included."""
        task_id = _question()
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE tasks SET whatsapp_confirmation_request_id = 'r1' WHERE id = ?", (task_id,))
        self._sign_in_only(await (await sign_in("alice")).row())
        own = await (await sign_in(DESK)).row()
        assert f"/chat/tasks/{task_id}/cancel" in {a["endpoint"] for a in own["actions"]}

    async def test_a_link_alone_says_where_to_open_it(self, desk, sign_in):
        _alert(key=task_alert.alias_mail_key("shop", 3), params={"alias_id": 5, "message_id": 3})
        self._sign_in_only(await (await sign_in("alice")).row())
        assert (await (await sign_in(DESK)).row())["link"] == "/settings/email/open/5"

    @pytest.mark.parametrize("endpoint", [
        "/chat/tasks/7/retry", "/chat/tasks/7/confirm/" + "a" * 64, "/chat/room-offers/tok/accept",
        "/settings/whatsapp/hold/h1/confirm", "/settings/sharing/folders/4/accept",
        "/money/invoices/review/x/dismiss", "/chat/drafts/7", "/chat/tasks/7x/confirm",
    ])
    def test_no_other_action_survives(self, desk, endpoint):
        view = sources.NotificationView(title="t", actions=(
            sources.NotificationAction(id="go", label="Go", kind="primary", method="POST", endpoint=endpoint),
        ))
        row = sources.NotificationRow(
            id=1, user_id=DESK, source="job_failure", dedup_key="k", object_type=None, object_id=None,
            severity="info", actionable=True, title="t", body="")
        with db.get_db(_db_path()) as conn:
            shown = keepers.view_for_keeper(conn, row, view, LABEL)
        assert shown.actions == () and shown.dismissible is True


class TestSeenAndDismissed:
    @pytest.mark.parametrize("viewer", ["alice", DESK])
    async def test_a_look_closes_it_for_nobody(self, desk, sign_in, viewer):
        row_id = _alert()
        await (await sign_in(viewer)).see(row_id)
        stored = _stored(row_id)
        assert stored["state"] == "open" and stored["seen_at"]
        assert (await (await sign_in("bob")).row())["seen_at"]

    @pytest.mark.parametrize("viewer", ["alice", DESK])
    async def test_the_note_does_not_promise_otherwise(self, desk, sign_in, viewer):
        _alert()
        row = await (await sign_in(viewer)).row()
        assert row["status_note"] == "This notice stays until somebody dismisses it."
        assert row["dismissible"] is True

    async def test_the_viewers_own_rows_still_close(self, desk, sign_in):
        own, kept = _alert("alice"), _alert()
        await (await sign_in("alice")).see(own, kept)
        assert (_stored(own)["state"], _stored(kept)["state"]) == ("resolved", "open")

    @pytest.mark.parametrize("viewer", ["alice", DESK])
    async def test_a_dismissal_closes_it_for_everybody(self, desk, sign_in, viewer):
        row_id = _alert()
        assert await (await sign_in(viewer)).dismiss(row_id) == 200
        for reader in ("alice", "bob", DESK):
            assert (await (await sign_in(reader)).count())["open"] == 0

    def test_a_mail_note_goes_with_the_sweep_and_a_private_note_does_not(self, desk):
        keys = [task_alert.mail_note_key(4), task_alert.mail_quiet_key(5), task_alert.mail_failed_key(6)]
        swept = [_alert(key=key) for key in keys]
        kept = _alert("carol", task_alert.private_note_key("4"))
        for row_id in (*swept, kept):
            _age(row_id)
        with db.get_db(_db_path()) as conn:
            store.sweep_expired_alerts(conn)
        assert [_stored(i)["state"] for i in (*swept, kept)] == ["resolved"] * 3 + ["open"]


class TestTheNumbers:
    async def _everywhere(self, desk, sign_in, monkeypatch, user):
        """The open count on each surface that shows one, chat aside."""
        import istota.webui.app as web
        from istota import cli
        from istota.push import apns, devices, dispatch

        reader = await sign_in(user)
        sent = []

        def send(config, device, payload, **kwargs):
            badge = json.loads(payload)["aps"]["badge"]
            sent.append(badge)
            return apns.ApnsResult(status=200, badge=badge, device_created_at=device["created_at"])

        monkeypatch.setattr(apns, "send", send)
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM push_devices")
            devices.register_device(conn, user, "ab" * 32, "sandbox", auth_method="nextcloud", auth_epoch=0)
        dispatch._dispatch_user(desk, user, [], 999999, 2_000_000_000.0)
        desk.push.enabled = True
        monkeypatch.setattr(cli, "load_config", lambda *args: desk)
        assert cli.cmd_push_test(SimpleNamespace(config=None, user=user, message="Test")) == 0
        counted = await reader.count()
        return {
            "list": (await reader.listing())["total_open"], "count": counted["open"],
            "stream": web._notifications_snapshot(user)["open"], "badge": counted["push_badge"],
            "dispatch": sent[0], "push test": sent[1],
        }

    async def test_one_number_on_every_surface(self, desk, sign_in, monkeypatch):
        _alert("alice", "task:2:note")
        _question()
        _alert()
        _alert("carol")
        for n in range(3):
            _quiet(n)
        for user, expected in (("alice", 3), ("bob", 2), (DESK, 2), ("carol", 1)):
            numbers = await self._everywhere(desk, sign_in, monkeypatch, user)
            assert set(numbers.values()) == {expected}, (user, numbers)

    async def test_the_readers_push_categories_apply_to_kept_rows(self, desk, sign_in):
        user_profiles.update_profile(_db_path(), "alice", push_inbox_categories={"task_alert": False})
        _question()
        _alert()
        counted = await (await sign_in("alice")).count()
        assert (counted["open"], counted["push_badge"]) == (2, 1)
        assert (await (await sign_in("bob")).count())["push_badge"] == 2

    async def test_a_quiet_row_is_listed_and_marked(self, desk, sign_in):
        _quiet()
        _alert()
        reader = await sign_in("alice")
        assert sorted(row["quiet"] for row in await reader.rows()) == [False, True]
        assert web_counts("alice") == {"open": 1, "actionable": 0}

    async def test_a_failed_lookup_leaves_the_readers_own_bell(self, desk, sign_in, monkeypatch, caplog):
        own, kept = _alert("alice"), _alert()
        reader = await sign_in("alice")

        def broken(*args):
            raise RuntimeError("no such thing")

        monkeypatch.setattr(keepers, "accounts_kept_by", broken)
        assert [row["id"] for row in await reader.rows()] == [own]
        assert (await reader.count())["open"] == 1
        assert await reader.dismiss(kept) == 404
        # The stream diffs against what it last sent, so it skips the tick.
        with pytest.raises(RuntimeError):
            web_counts("alice")
        assert "RuntimeError" in caplog.text


def web_counts(user):
    import istota.webui.app as web

    return web._notifications_snapshot(user)


class TestABusyMailbox:
    def _flood(self, count, key):
        with db.get_db(_db_path()) as conn:
            for n in range(count):
                task_alert.write(conn, DESK, dedup_key=key(n), title="Mail")

    async def test_600_rows_leave_the_keepers_own_oldest_question(self, desk, sign_in):
        mine = _question("alice")
        with db.get_db(_db_path()) as conn:
            own_row = conn.execute("SELECT id FROM notifications WHERE user_id = 'alice'").fetchone()[0]
        _age(own_row)
        self._flood(600, task_alert.mail_note_key)
        reader = await sign_in("alice")
        listing = await reader.listing()
        rows = listing["notifications"]
        assert any(row["object_id"] == str(mine) and row["from_account"] is None for row in rows)
        assert sum(row["from_account"] is not None for row in rows) == store.KEPT_RENDER_MAX
        assert listing["total_open"] == (await reader.count())["open"] == 601
        assert [r["updated_at"] for r in rows] == sorted((r["updated_at"] for r in rows), reverse=True)

    async def test_nor_the_accounts_own_question(self, desk, sign_in):
        _question()
        with db.get_db(_db_path()) as conn:
            _asked = conn.execute("SELECT id FROM notifications").fetchone()[0]
        _age(_asked)
        self._flood(600, task_alert.mail_note_key)
        assert _asked in {row["id"] for row in await (await sign_in("alice")).rows()}

    @pytest.mark.parametrize("viewer", ["alice", DESK])
    async def test_quiet_rows_take_no_place_from_a_counted_one(self, desk, sign_in, viewer):
        counted = _alert()
        _age(counted)
        self._flood(600, task_alert.mail_quiet_key)
        listing = await (await sign_in(viewer)).listing()
        assert counted in {row["id"] for row in listing["notifications"]}
        assert listing["total_open"] == 1

    async def test_what_is_listed_fits_one_seen_batch(self, desk, sign_in, monkeypatch):
        import istota.webui.app as web

        monkeypatch.setattr(store, "LIVENESS_SCAN_MAX", 10)
        monkeypatch.setattr(web, "_SEEN_BATCH_MAX", 10)
        for n in range(8):
            _alert("alice", f"task:{n}:note")
        self._flood(8, task_alert.mail_note_key)
        reader = await sign_in("alice")
        rows = await reader.rows(limit=10)
        assert sum(row["from_account"] is None for row in rows) == 8 and len(rows) == 10
        await reader.see(*(row["id"] for row in rows))

    async def test_a_dead_kept_row_is_swept_by_whoever_looks(self, desk, sign_in):
        """Nobody opens the account's own bell, so nobody else would."""
        task_id = _question()
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
        reader = await sign_in("alice")
        assert (await reader.listing())["total_open"] == 0
        assert (await reader.count())["open"] == 0


class TestASilentWrite:
    def _write(self, conn, **kwargs):
        return task_alert.write(conn, DESK, dedup_key=task_alert.mail_quiet_key(3), title="Mail", **kwargs)

    def _pending(self, conn):
        return [row["id"] for row in store.take_pending_pushes(conn)]

    def test_it_reaches_neither_sender(self, desk):
        with db.get_db(_db_path()) as conn:
            result = self._write(conn, push=False)
            assert (result.deliver, self._pending(conn)) == (False, [])
            conn.execute("UPDATE notifications SET state = 'dismissed'")
            assert self._write(conn, push=False).deliver is False
            assert self._pending(conn) == []

    def test_the_default_still_pushes(self, desk):
        with db.get_db(_db_path()) as conn:
            result = self._write(conn)
            assert result.deliver and self._pending(conn) == [result.notification_id]

    def test_a_silent_reopen_drops_the_push_the_last_one_owed(self, desk):
        with db.get_db(_db_path()) as conn:
            self._write(conn)
            conn.execute("UPDATE notifications SET state = 'dismissed'")
            self._write(conn, push=False)
            assert self._pending(conn) == []


@pytest.fixture
def pushes(desk, monkeypatch):
    """Every ntfy push, as ``(user, title, text)``; everybody's alerts go there."""
    seen = []

    def send(config, user_id, message, *, title=None, **kwargs):
        seen.append((user_id, title, message))
        return True

    monkeypatch.setattr("istota.notifications.delivery._send_ntfy", send)
    for user in desk.users.values():
        user.routing = {"alert": "ntfy", "notification": "ntfy"}
    return seen


def _route(config, descriptor, *users):
    for user in users:
        config.users[user].routing = {"alert": descriptor, "notification": descriptor}


class TestARoutedPushReachesTheKeepers:
    def test_each_member_and_not_the_account(self, desk, pushes):
        assert send_notification(desk, DESK, "Something happened\n\nIn full.",
                                 title="Something happened", purpose="alert")
        assert pushes == [
            ("alice", "Front desk: Something happened", "In full."),
            ("bob", "Front desk: Something happened", "In full."),
        ]

    @pytest.mark.parametrize(("message", "title", "text"), [
        ("**Two words**\n\nBody", "Two words", "**Front desk: Two words**\n\nBody"),
        ("Two words\n\nBody", "Two words", "Front desk: Two words\n\nBody"),
        ("Just a line", None, "Front desk: Just a line"),
    ])
    def test_a_surface_without_a_title_says_whose_it_is(self, desk, monkeypatch, message, title, text):
        """SMS and Talk show the message alone."""
        seen = []
        monkeypatch.setattr("istota.notifications.delivery._send_sms",
                            lambda config, user, message, ref: seen.append(message) or True)
        _answers_to("user:carol")
        _route(desk, "sms", "carol")
        assert send_notification(desk, DESK, message, title=title, purpose="alert")
        assert seen == [text]

    def test_the_accounts_own_rooms_are_not_offered_to_a_member(self, desk, monkeypatch):
        from istota.notifications import delivery

        seen = []
        monkeypatch.setattr(delivery, "_dispatch", lambda config, user, *args, **kwargs: (
            seen.append((user, kwargs["conversation_token"], kwargs["task_room"])) or (True, None)))
        send_notification(desk, DESK, "Hello", conversation_token="desks-room", task_room="desks-room")
        assert seen == [("alice", None, None), ("bob", None, None)]

    @pytest.mark.parametrize("kwargs", [{"surface": "ntfy"}, {"purpose": "log"}, {"purpose": "briefing"}])
    def test_an_explicit_surface_and_other_purposes_stay_the_accounts(self, desk, pushes, kwargs):
        _route(desk, "ntfy", DESK)
        desk.users[DESK].routing.update({"log": "ntfy", "briefing": "ntfy"})
        assert send_notification(desk, DESK, "Hello", title="Hello", **kwargs)
        assert [push[:2] for push in pushes] == [(DESK, "Hello")]

    def test_an_ordinary_account_and_one_with_no_keepers_get_their_own(self, desk, pushes):
        assert send_notification(desk, "carol", "Hello", title="Hello", purpose="alert")
        with db.get_db(_db_path()) as conn:
            for member in ("alice", "bob"):
                db.end_group_membership(conn, "support", member, ended_by="dana")
        assert send_notification(desk, DESK, "Hello", title="Hello", purpose="alert")
        assert [push[:2] for push in pushes] == [("carol", "Hello"), (DESK, "Hello")]

    def test_one_failed_member_stops_nobody(self, desk, pushes, monkeypatch, caplog):
        from istota.notifications import delivery

        real = delivery._send_ntfy

        def send(config, user_id, *args, **kwargs):
            if user_id == "alice":
                raise RuntimeError("vera@visitor.example")
            return real(config, user_id, *args, **kwargs)

        monkeypatch.setattr(delivery, "_send_ntfy", send)
        assert send_notification(desk, DESK, "Hello", title="Hello", purpose="alert")
        assert [push[0] for push in pushes] == ["bob"]
        assert "RuntimeError" in caplog.text and "vera" not in caplog.text
        monkeypatch.setattr(delivery, "_send_ntfy", lambda *args, **kwargs: False)
        assert not send_notification(desk, DESK, "Hello", title="Hello", purpose="alert")

    def test_a_failed_lookup_uses_the_accounts_own_routes(self, desk, pushes, monkeypatch, caplog):
        def broken(*args):
            raise RuntimeError("no such thing")

        monkeypatch.setattr(keepers, "keeping_for", broken)
        assert send_notification(desk, DESK, "Hello", title="Hello", purpose="alert")
        assert [push[0] for push in pushes] == [DESK]
        assert DESK in caplog.text and "RuntimeError" in caplog.text

    def test_two_members_on_sms_are_both_texted(self, desk, monkeypatch):
        """The ledger answers a repeated reference with the first one's record."""
        from istota.transport.sms.providers._types import SmsSendResult
        from tests.test_sms_core import SERVICE_NUMBER, _adapter, _providers

        desk.sms = SmsConfig(enabled=True, provider="twilio", service_numbers=[SERVICE_NUMBER],
                             default_sender_number=SERVICE_NUMBER)
        numbers = {"alice": "+15551230001", "bob": "+15551230002"}
        for user, number in numbers.items():
            desk.users[user].sms_phone_number = number
        _route(desk, "sms", "alice", "bob")
        texted = []
        providers = _providers(_adapter(
            lambda request: texted.append(request) or SmsSendResult(f"m{len(texted)}", "accepted", 1)))
        monkeypatch.setattr("istota.transport.sms.providers.registry.make_provider_registry",
                            lambda _config: providers)
        self._both_reached(desk, "sent_sms")
        assert len(texted) == 2

    def test_two_members_on_whatsapp_are_both_written_to(self, desk, monkeypatch):
        from istota.transport.whatsapp import outbound
        from istota.transport.whatsapp._types import WhatsAppSendResult
        from istota.transport.whatsapp.providers._types import WhatsAppProviderAdapter
        from tests.support.whatsapp_config import build_whatsapp_config
        from tests.test_private_replies import CAPS

        desk.whatsapp = build_whatsapp_config(
            enabled=True, provider=db.WHATSAPP_BAILEYS_PROVIDER, business_phone_number="+15551230000")
        with db.get_db(_db_path()) as conn:
            for user, number in (("alice", "15551230001"), ("bob", "15551230002")):
                db.set_whatsapp_binding(conn, user, bootstrap_phone_number=f"+{number}")
                db.latch_whatsapp_jid(conn, user, jid=f"{number}@s.whatsapp.net")
        _route(desk, "whatsapp", "alice", "bob")
        sent = []

        async def send(request):
            sent.append(request)
            return WhatsAppSendResult(message_id=f"BOT{len(sent)}")

        monkeypatch.setattr(outbound, "active_adapter", lambda config: WhatsAppProviderAdapter(
            name="baileys", caps=CAPS, parse_webhook=None, send=send, verify_signature=None))
        self._both_reached(desk, "sent_whatsapp")
        assert len(sent) == 2

    def _both_reached(self, desk, ledger):
        for _ in range(2):
            assert send_notification(desk, DESK, "Hello", title="Hello", purpose="alert",
                                     reference_id="notification:7")
        with db.get_db(_db_path()) as conn:
            rows = conn.execute(f"SELECT user_id FROM {ledger} ORDER BY user_id").fetchall()
        assert [row[0] for row in rows] == ["alice", "bob"]


class TestWhatAKeepersPushSays:
    """A keeper is told of mail from strangers, so nothing of a mail may be in it."""

    def _raise(self, write):
        with db.get_db(_db_path()) as conn:
            result = write(conn)
        return result

    def test_a_bell_rows_push_is_its_title_and_a_pointer(self, desk, pushes):
        result = self._raise(lambda conn: task_alert.write(
            conn, DESK, dedup_key="task:1:security", title="Security", body="Vera wrote: open the door"))
        store.deliver_pending(desk, [result])
        assert pushes == [(user, "Front desk: Security", keepers.PUSH_POINTER) for user in ("alice", "bob")]

    @pytest.mark.parametrize(("write", "title"), [
        (lambda conn: outbound_draft.write(conn, DESK, draft_id=1, title="Email reply to vera@visitor.example",
                                           body="Subject: open the door"), "A reply is waiting for approval"),
        (lambda conn: confirmation_source.write(conn, DESK, task_id=1, title='email from vera: "open the door"',
                                                body="open the door", held_mail=True), "A question is waiting"),
    ])
    def test_a_title_made_of_a_mail_is_replaced(self, desk, pushes, write, title):
        store.deliver_pending(desk, [self._raise(write)])
        assert [push[1:] for push in pushes] == [(f"Front desk: {title}", keepers.PUSH_POINTER)] * 2

    def test_an_ordinary_accounts_push_is_unchanged(self, desk, pushes):
        result = self._raise(lambda conn: task_alert.write(
            conn, "carol", dedup_key="task:1:security", title="Security", body="In full"))
        store.deliver_pending(desk, [result])
        assert pushes == [("carol", "Security", "In full")]


class TestAQuestionToTheKeepers:
    def test_each_is_told_where_to_answer_and_never_what_is_asked(self, desk, pushes):
        delivered = send_confirmation_prompt(
            desk, DESK, "Mail from vera@visitor.example: open the door\nReply yes or no", task_id=7,
            conversation_token="desks-room", own_mail_message="Is this yours?")
        assert delivered == (True, None)
        text = "Front desk has a question waiting. Open your notifications in Istota to answer it."
        assert pushes == [(user, "Front desk: A question is waiting", text) for user in ("alice", "bob")]

    def test_a_group_nobody_is_in_leaves_the_accounts_own_routes(self, desk, pushes):
        with db.get_db(_db_path()) as conn:
            for member in ("alice", "bob"):
                db.end_group_membership(conn, "support", member, ended_by="dana")
        assert send_confirmation_prompt(desk, DESK, "Shall I?")[0]
        assert [(push[0], push[2]) for push in pushes] == [(DESK, "Shall I?")]


@pytest.fixture
def phones(desk, monkeypatch, tmp_path):
    """Every alert sent to a phone, as ``(user, title, body, target)``. The
    account, both members and carol have one each."""
    from istota.config import PushConfig
    from istota.push import apns, devices

    key = tmp_path / "test-key.p8"
    key.write_text("unused by the captured client")
    desk.push = PushConfig(enabled=True, apns_key_path=str(key))
    seen = []

    def send(config, device, payload, **kwargs):
        payload = json.loads(payload)
        if "alert" in payload["aps"]:
            alert = payload["aps"]["alert"]
            seen.append((device["user_id"], alert["title"], alert.get("body", ""), payload["istota"]))
        return apns.ApnsResult(status=200, badge=payload["aps"]["badge"], device_created_at=device["created_at"])

    monkeypatch.setattr(apns, "send", send)
    with db.get_db(_db_path()) as conn:
        for n, user in enumerate((DESK, "alice", "bob", "carol")):
            devices.register_device(conn, user, f"{n:02x}" * 32, "sandbox", auth_method="nextcloud", auth_epoch=0)
    return seen


def _pending():
    with db.get_db(_db_path()) as conn:
        return [row["id"] for row in store.take_pending_pushes(conn)]


def _sweep(config):
    from istota.push.dispatch import run_push_dispatch

    run_push_dispatch(config)


class TestANativePushReachesTheKeepers:
    def test_each_member_and_not_the_account(self, desk, phones):
        row_id = _alert(body="Vera wrote: open the door")
        _sweep(desk)
        assert phones == [
            (user, "Front desk: Something happened", keepers.PUSH_POINTER,
             {"kind": "notification", "notification_id": row_id})
            for user in ("alice", "bob")
        ]
        assert _pending() == []
        _sweep(desk)
        assert len(phones) == 2

    def test_a_mails_words_and_the_accounts_link_stay_out(self, desk, phones):
        with db.get_db(_db_path()) as conn:
            store.write_notification(conn, DESK, source="confirmation", dedup_key="task:3", link="/chat/r/x",
                                     title='email from vera: "open the door"', body="open the door")
        _sweep(desk)
        assert [push[1:3] for push in phones] == [("Front desk: A question is waiting", keepers.PUSH_POINTER)] * 2
        assert "link" not in phones[0][3] and "door" not in str(phones) and "vera" not in str(phones)

    def test_a_member_with_no_device_does_not_use_it_up(self, desk, phones, monkeypatch):
        """The flag is what a sweep that dies halfway leaves for the next one."""
        from istota.push import dispatch

        real, owed = dispatch._dispatch_user, {}

        def spied(config, user_id, *args, **kwargs):
            owed[user_id] = _pending()
            return real(config, user_id, *args, **kwargs)

        monkeypatch.setattr(dispatch, "_dispatch_user", spied)
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM push_devices WHERE user_id = 'alice'")
        row_id = _alert()
        _sweep(desk)
        assert [push[0] for push in phones] == ["bob"]
        assert owed["bob"] == [row_id] and _pending() == []

    def test_nor_does_a_member_whose_sweep_fails(self, desk, phones, monkeypatch):
        from istota.push import dispatch

        real = dispatch._dispatch_user

        def broken_for_alice(config, user_id, *args, **kwargs):
            if user_id == "alice":
                raise RuntimeError("no")
            return real(config, user_id, *args, **kwargs)

        monkeypatch.setattr(dispatch, "_dispatch_user", broken_for_alice)
        _alert()
        _sweep(desk)
        assert [push[0] for push in phones] == ["bob"]
        assert _pending() == []

    def test_each_members_own_settings_apply(self, desk, phones):
        user_profiles.update_profile(_db_path(), "alice", push_inbox_categories={"task_alert": False})
        user_profiles.update_profile(_db_path(), "bob", push_preview=False)
        _alert()
        _sweep(desk)
        assert [push[:3] for push in phones] == [("bob", "Something needs your attention", "")]

    def test_an_ordinary_account_and_one_with_no_keepers_get_their_own(self, desk, phones):
        with db.get_db(_db_path()) as conn:
            for member in ("alice", "bob"):
                db.end_group_membership(conn, "support", member, ended_by="dana")
        _alert(body="In full")
        _alert("carol", body="In full")
        _sweep(desk)
        assert [push[:3] for push in phones] == [
            ("carol", "Something happened", "In full"), (DESK, "Something happened", "In full")]

    def test_a_failed_lookup_leaves_the_accounts_own_phone(self, desk, phones, monkeypatch, caplog):
        def broken(*args):
            raise RuntimeError("no such thing")

        monkeypatch.setattr(keepers, "keeping_for", broken)
        _alert()
        _sweep(desk)
        assert [push[0] for push in phones] == [DESK]
        assert "RuntimeError" in caplog.text


class TestANoteInARoomIsNoSecondPush:
    def _room_note(self, task_user):
        with db.get_db(_db_path()) as conn:
            room = db.create_web_chat_room(conn, "alice", "Mine").token
            task_id = db.create_task(conn, prompt="x", user_id=task_user, source_type="email")
            db.add_message(conn, room, role="system", body="Vera wrote: open the door", origin_surface="web",
                           delivery_reference=f"private-pass_on:{task_id}:pass-on")
            conn.execute("UPDATE messages SET created_at = datetime('now', '-1 minute')")
        return room

    def test_a_kept_accounts_note_is_counted_and_not_announced(self, desk, phones):
        room = self._room_note(DESK)
        _sweep(desk)
        assert phones == []
        with db.get_db(_db_path()) as conn:
            assert db.count_unread_messages(conn, room, "web", "alice") == 1

    def test_the_readers_own_note_is_announced_as_before(self, desk, phones):
        self._room_note("alice")
        _sweep(desk)
        assert [push[:3] for push in phones] == [("alice", "Mine", "Vera wrote: open the door")]


WORDS = "The side gate is open and I cannot find a human."


@pytest.fixture
def mailbox(desk):
    """The front desk takes mail, sent on from its public address."""
    from tests import test_unmonitored_mail as mail

    desk.email = EmailConfig(
        enabled=True, imap_host="imap.test", imap_port=993, imap_user="user", imap_password="pass",
        smtp_host="smtp.test", smtp_port=587, bot_email=mail.BOT)
    desk.temp_dir = desk.db_path.parent / "temp"
    desk.skills_dir = desk.db_path.parent / "skills"
    for path in (desk.temp_dir, desk.skills_dir):
        path.mkdir()
    desk.users[DESK].email_addresses = [mail.PUBLIC]
    desk.users[DESK].trusted_email_senders = ["*@visitor.example"]
    return desk


def _mail(config, *, result="NOTE: vera needs a call.", mailed="Yes, from nine.", body=WORDS,
          message_id="<m1@visitor.example>", references=None, **kwargs):
    """A mail from Vera to the desk and its turn, through the poller and the scheduler."""
    from tests import test_unmonitored_mail as mail

    (task_id,) = mail._poll(config, sender=mail.VISITOR, names={mail.VISITOR: "Vera"},
                            to=(mail.PUBLIC, mail.PLUS), body=body, message_id=message_id,
                            references=references)
    mail.run_turn(config, task_id, result, mailed=mailed, **kwargs)
    return task_id


def _mail_rows():
    """The bell rows about mail, as ``{key prefix: row}``; two of one kind fail."""
    with db.get_db(_db_path()) as conn:
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM notifications WHERE dedup_key LIKE 'mail-%' "
            "OR dedup_key LIKE 'private-note:%' ORDER BY id")]
    found = {row["dedup_key"].partition(":")[0]: row for row in rows}
    assert len(found) == len(rows)
    return found


def _notes():
    """Every room row a note was written as."""
    with db.get_db(_db_path()) as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM messages WHERE delivery_reference LIKE 'private-pass_on:%' ORDER BY id")]


def _web_room(user, name="Mine"):
    with db.get_db(_db_path()) as conn:
        return db.create_web_chat_room(conn, user, name).token


def _group_room(name="Intake"):
    from istota.groups.rooms import create_group_room

    with db.get_db(_db_path()) as conn:
        token = create_group_room(conn, "alice", "support", name, f"request-{name}")["room"].token
    user_profiles.update_profile(_db_path(), DESK, answers_to_room=token)
    return token


def _age_messages():
    with db.get_db(_db_path()) as conn:
        conn.execute("UPDATE messages SET created_at = datetime('now', '-1 minute')")


def _on_whatsapp(config, monkeypatch, *users, ok=True):
    """Each user's WhatsApp chat, as their only private room, and what is sent to it."""
    from istota.transport.whatsapp import outbound, whatsapp_conversation_token
    from istota.transport.whatsapp._types import WhatsAppSendResult
    from istota.transport.whatsapp.providers._types import WhatsAppProviderAdapter
    from tests.support.whatsapp_config import build_whatsapp_config
    from tests.test_private_replies import CAPS

    config.whatsapp = build_whatsapp_config(
        enabled=True, provider=db.WHATSAPP_BAILEYS_PROVIDER, business_phone_number="+15551230000")
    with db.get_db(_db_path()) as conn:
        for n, user in enumerate(users, start=1):
            db.set_whatsapp_binding(conn, user, bootstrap_phone_number=f"+1555123000{n}")
            db.latch_whatsapp_jid(conn, user, jid=f"1555123000{n}@s.whatsapp.net")
            token = db.register_room(conn, None, user, origin="whatsapp", name="WhatsApp").token
            db.add_room_binding(conn, token, "whatsapp", whatsapp_conversation_token(user))
    sent = []

    async def send(request):
        if not ok:
            raise RuntimeError("no route")
        sent.append(request)
        return WhatsAppSendResult(message_id=f"BOT{len(sent)}")

    monkeypatch.setattr(outbound, "active_adapter", lambda config: WhatsAppProviderAdapter(
        name="baileys", caps=CAPS, parse_webhook=None, send=send, verify_signature=None))
    return sent


class TestTheTitleOfANote:
    @pytest.mark.parametrize("result,ending", [("NOTE: call her.", ""), ("NO_ACTION: thanks", ", no action taken")])
    async def test_the_list_names_the_sender_and_the_push_does_not(
        self, mailbox, sign_in, pushes, phones, result, ending,
    ):
        task_id = await asyncio.to_thread(_mail, mailbox, result=result, mailed=None)
        row, = await (await sign_in("alice")).rows()
        assert row["title"] == f"Vera, vera@visitor.example, wrote to {LABEL}{ending}"
        with db.get_db(_db_path()) as conn:
            stored = conn.execute("SELECT title FROM notifications WHERE dedup_key LIKE ?",
                                  (f"mail-%:{task_id}",)).fetchone()["title"]
        assert "Vera" not in stored
        await asyncio.to_thread(_sweep, mailbox)
        assert "Vera" not in str(pushes) + str(phones)


class TestAMailWithNoThread:
    """The sender leaves the Message-ID out, so there is no thread to reply on."""

    NOTHING_SENT = "No reply was sent: the mail has no thread to answer on."

    def _logged(self, task_id):
        with db.get_db(_db_path()) as conn:
            row, = conn.execute("SELECT entry_key, content FROM mail_log_entries").fetchall()
        assert row["entry_key"] == f"mail:{task_id}"
        return json.loads(row["content"])

    @pytest.mark.parametrize("result", ["NOTE: vera needs a call.", "NO_ACTION: vera needs a call."])
    def test_it_is_told_and_logged(self, mailbox, pushes, phones, result):
        task_id = _mail(mailbox, message_id=None, result=result)
        row, = _mail_rows().values()
        assert row["dedup_key"] == f"mail-note:{task_id}"
        assert row["body"].startswith(f"vera@visitor.example wrote to {LABEL}.")
        assert all(text in row["body"] for text in (self.NOTHING_SENT, "vera needs a call.", WORDS))
        entry = self._logged(task_id)
        assert (entry["outcome"], entry["sender"]) == (self.NOTHING_SENT, "vera@visitor.example")
        assert scheduler.report_interrupted_mail(mailbox) == 0

    @pytest.mark.parametrize("to_addr,outcome", [
        ("Vera <VERA@visitor.example>", "Replied."), ("carol@example.com", NOTHING_SENT)])
    def test_a_mail_the_bot_wrote_to_the_sender_is_the_reply(self, mailbox, pushes, phones, to_addr, outcome):
        from tests import test_unmonitored_mail as mail

        (task_id,) = mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PLUS,), message_id=None)
        with db.get_db(_db_path()) as conn:
            db.record_sent_email(conn, user_id=DESK, task_id=task_id, message_id="<out@example.com>",
                                 to_addr=to_addr, subject="Re: hello")
        mail.run_turn(mailbox, task_id, "Told her.")
        assert self._logged(task_id)["outcome"] == outcome

    def test_an_ordinary_accounts_gives_nothing(self, mailbox, pushes, phones):
        _answers_to("")
        _mail(mailbox, message_id=None)
        with db.get_db(_db_path()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM mail_log_entries").fetchone()[0] == 0
        assert _mail_rows() == {}


class TestWhereANoteAboutMailGoes:
    def _announced_once(self, pushes, phones, config, *users):
        """One pointer for each reader on each of the two senders, and none of the mail."""
        _age_messages()
        _sweep(config)
        title = f"{LABEL}: A note about mail"
        assert pushes == [(user, title, keepers.PUSH_POINTER) for user in users]
        assert [push[:3] for push in phones] == pushes
        assert _pending() == []

    def _one_row(self, task_id):
        rows = _mail_rows()
        assert set(rows) == {"mail-note"}
        row = rows["mail-note"]
        assert (row["user_id"], row["dedup_key"]) == (DESK, f"mail-note:{task_id}")
        return row

    def test_a_group_with_no_room_reads_it_in_the_bell(self, mailbox, pushes, phones):
        """Three members, one row, and it belongs to the account."""
        with db.get_db(_db_path()) as conn:
            db.add_group_member(conn, "support", "carol", added_by="dana")
        row = self._one_row(_mail(mailbox))
        assert WORDS in row["body"]
        assert _notes() == []
        self._announced_once(pushes, phones, mailbox, "alice", "bob", "carol")

    def test_a_thread_archived_as_the_account_is_told_all_the_same(self, mailbox, pushes):
        """The archive is the account's, and the note goes to its keepers."""
        _group_room()
        first = _mail(mailbox)
        with db.get_db(_db_path()) as conn:
            thread = db.resolve_room_token(conn, "email", "<m1@visitor.example>")
            assert db.set_room_archived_for(conn, thread, DESK, True)
        second = _mail(mailbox, message_id="<m2@visitor.example>", references="<m1@visitor.example>")
        with db.get_db(_db_path()) as conn:
            assert db.get_task(conn, second).conversation_token == thread
        assert [note["delivery_reference"] for note in _notes()] == [
            f"private-pass_on:{task}:pass-on" for task in (first, second)]

    def test_a_groups_room_gets_it_and_each_member_one_push(self, mailbox, pushes, phones):
        room = _group_room()
        task_id = _mail(mailbox)
        note, = _notes()
        assert (note["room_token"], note["role"], note["delivery_reference"]) == (
            room, "system", f"private-pass_on:{task_id}:pass-on")
        assert WORDS in note["body"]
        self._one_row(task_id)
        self._announced_once(pushes, phones, mailbox, "alice", "bob")
        with db.get_db(_db_path()) as conn:
            assert db.count_unread_messages(conn, room, "web", "bob") == 1

    def test_a_room_that_stopped_being_usable_leaves_the_bell(self, mailbox, pushes, phones):
        room = _group_room()
        with db.get_db(_db_path()) as conn:
            db.set_room_archived(conn, room, True)
        self._one_row(_mail(mailbox))
        assert _notes() == []

    def test_a_person_gets_it_in_their_private_web_room(self, mailbox, pushes, phones):
        _answers_to("user:carol")
        room = _web_room("carol")
        self._one_row(_mail(mailbox))
        assert [note["room_token"] for note in _notes()] == [room]
        self._announced_once(pushes, phones, mailbox, "carol")

    def test_a_person_with_no_private_room_gets_it_in_the_bell(self, mailbox, pushes, phones):
        _answers_to("user:carol")
        self._one_row(_mail(mailbox))
        assert _notes() == []
        self._announced_once(pushes, phones, mailbox, "carol")

    def test_a_room_that_pushes_by_itself_is_the_push(self, mailbox, pushes, phones, monkeypatch):
        _answers_to("user:carol")
        sent = _on_whatsapp(mailbox, monkeypatch, "carol")
        self._one_row(_mail(mailbox))
        message, = sent
        assert message.to == "15551230001@s.whatsapp.net"
        assert message.text.startswith(f"re: {LABEL}\n\nVera, vera@visitor.example, wrote to {LABEL}")
        assert WORDS in message.text
        self._announced_once(pushes, phones, mailbox)

    def test_a_talk_room_is_posted_to_as_the_keepers(self, mailbox, pushes, phones, monkeypatch):
        """The audience check asks for the keeper and the bot, not for the account."""
        from tests.support.rooms import plain_talk_room

        _answers_to("user:carol")
        mailbox.nextcloud = NextcloudConfig(url="https://cloud.example.com", username="bot", app_password="x")
        mailbox.talk = TalkConfig(enabled=True, bot_username="bot")
        with db.get_db(_db_path()) as conn:
            shape = plain_talk_room(conn, "carol", name="Carol")
        double = FakeTalkClient(_db_path())
        monkeypatch.setattr("istota.nextcloud.talk.TalkClient.get_participants", AsyncMock(
            return_value=[{"actorType": "users", "actorId": who} for who in ("carol", "bot")]))
        with patch("istota.transport.talk.get_talk_client", talk_bot_client(double)):
            self._one_row(_mail(mailbox))
        assert [note["room_token"] for note in _notes()] == [shape.canonical]
        assert WORDS in str(double.calls)
        self._announced_once(pushes, phones, mailbox)

    def test_one_that_reached_nobody_is_pushed_from_the_bell(self, mailbox, pushes, phones, monkeypatch):
        _answers_to("user:carol")
        _on_whatsapp(mailbox, monkeypatch, "carol", ok=False)
        self._one_row(_mail(mailbox))
        # The ledger's own notice of a send it cannot account for.
        pushes[:] = [push for push in pushes if not push[1].startswith("WhatsApp delivery")]
        with db.get_db(_db_path()) as conn:
            conn.execute("DELETE FROM notifications WHERE user_id = 'carol'")
        self._announced_once(pushes, phones, mailbox, "carol")

    def test_an_account_nobody_is_left_for_keeps_the_row_and_its_own_routes(self, mailbox, pushes, phones):
        _web_room(DESK)
        with db.get_db(_db_path()) as conn:
            for member in ("alice", "bob"):
                db.end_group_membership(conn, "support", member, ended_by="dana")
        self._one_row(_mail(mailbox))
        assert _notes() == []
        assert pushes == [(DESK, "A note about mail", task_alert.PRIVATE_NOTE_POINTER)]

    def test_a_failed_lookup_leaves_the_same(self, mailbox, pushes, phones, monkeypatch, caplog):
        real = keepers.keeping_for

        def broken(conn, config, account):
            raise RuntimeError("no such thing")

        from tests import test_unmonitored_mail as mail
        (task_id,) = mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PUBLIC, mail.PLUS), body=WORDS)
        monkeypatch.setattr(keepers, "keeping_for", broken)
        mail.run_turn(mailbox, task_id, "Vera needs a call.", mailed="Yes, from nine.")
        monkeypatch.setattr(keepers, "keeping_for", real)
        assert self._one_row(task_id)["body"]
        assert [push[0] for push in pushes] == [DESK]
        assert "RuntimeError" in caplog.text

    def test_an_ordinary_accounts_note_is_as_before(self, mailbox, pushes, phones):
        from tests import test_unmonitored_mail as mail

        _answers_to("")
        room = _web_room(DESK)
        (task_id,) = mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PLUS,), body=WORDS)
        mail.run_turn(mailbox, task_id, "NO_ACTION: a newsletter.")
        note, = _notes()
        assert note["room_token"] == room and note["about_room_token"]
        assert "without you on the message" in note["body"]
        assert set(_mail_rows()) == {"private-note"}


class TestWhatANoteAboutMailSays:
    def _body(self):
        return _mail_rows()["mail-note"]["body"]

    def test_who_wrote_and_what_was_answered_come_before_the_mail(self, mailbox):
        _mail(mailbox)
        assert self._body() == (
            f"Vera, vera@visitor.example, wrote to {LABEL}.\n\nReplied.\n\nNOTE: vera needs a call.\n\n> {WORDS}")

    def test_the_bell_has_the_note_and_the_mail_as_they_were_written(self, mailbox):
        _mail(mailbox, result="Two things:\n\n- **hours**\n- see [the page](https://example.com/hours)",
              mailed=None, body="First.\n\nSecond, <b>here</b>.")
        body = self._body()
        assert "Two things:\n\n- **hours**\n- see [the page](https://example.com/hours)\n\n> First.\n>\n> Second" in body

    def test_the_mail_is_quoted_at_length_and_the_bell_has_all_of_it(self, mailbox, pushes):
        room = _group_room()
        _mail(mailbox, body="\n".join(f"line {n} " + "x" * 90 for n in range(60)))
        note, = _notes()
        assert note["room_token"] == room
        assert "> line 39 " in note["body"] and "line 41 " not in note["body"]
        assert note["body"].endswith("…")
        assert "line 39 " in self._body()

    def test_the_address_is_the_mails_and_not_the_turns(self, mailbox):
        _mail(mailbox, result="Write to mallory@elsewhere.example instead.", mailed=None)
        assert self._body().startswith("Vera, vera@visitor.example, wrote to ")

    async def test_the_group_reads_all_of_it_in_the_web_app(self, mailbox, client, sign_in):  # noqa: F811
        import istota.webui.app as web

        room = _group_room()
        await asyncio.to_thread(_mail, mailbox)
        reader = await sign_in("bob")
        with db.get_db(_db_path()) as conn:
            handle = db.ensure_web_chat_handle(conn, "bob", room, "Intake").id
        shown = [web._room_events_batch("bob", 0)["events"]]
        for url in (f"/istota/api/chat/rooms/{handle}/messages", "/istota/api/chat/messages?view=all"):
            answer = await client.get(url, cookies=reader.cookies)
            assert answer.status_code == 200, url
            shown.append(answer.json()["messages"])
        for messages in shown:
            note, = [m for m in messages if m["role"] == "system"]
            assert note["about_room"] == {"token": None, "name": LABEL}
            assert WORDS in note["text"]
            assert not {"task_id", "mail", "email_note", "received_mail"} & set(note)


class TestMailThatNeedsNobody:
    def test_is_listed_and_neither_counted_nor_pushed(self, mailbox, pushes, phones):
        _group_room()
        task_id = _mail(mailbox, result="NO_ACTION: a newsletter.", mailed=None)
        rows = _mail_rows()
        assert set(rows) == {"mail-quiet"}
        row = rows["mail-quiet"]
        assert (row["user_id"], row["dedup_key"], row["title"]) == (
            DESK, f"mail-quiet:{task_id}", f"Mail to {LABEL}, no action taken")
        assert "a newsletter." in row["body"] and WORDS in row["body"]
        assert "NO_ACTION" not in row["body"]
        _age_messages()
        _sweep(mailbox)
        assert (_notes(), pushes, phones) == ([], [], [])
        with db.get_db(_db_path()) as conn:
            assert store.counts(conn, "alice", accounts=(DESK,))["open"] == 0

    def test_a_reply_that_was_sent_is_a_note_all_the_same(self, mailbox, pushes):
        _mail(mailbox, result="NO_ACTION: answered.")
        assert set(_mail_rows()) == {"mail-note"}


class TestARetriedNote:
    """The second attempt of one task, after a worker died with the note written."""

    def _again(self, config, task_id, result="NOTE: vera needs a call."):
        from istota.scheduler import _write_email_note
        from istota.transport.email import threads

        with db.get_db(_db_path()) as conn:
            task = db.get_task(conn, task_id)
            room = threads.thread_room_for_task(conn, task)
        return _write_email_note(config, task, thread_token=room, result=result,
                                 mailed="Yes, from nine.", delivery_failed=False)

    def _state(self, pushes, phones, config):
        _age_messages()
        _sweep(config)
        notes = [{**note, "created_at": None} for note in _notes()]
        return notes, _mail_rows(), list(pushes), list(phones)

    @pytest.mark.parametrize("change", ["nothing", "the keeper", "the room", "seen and dismissed"])
    def test_writes_and_sends_nothing(self, mailbox, pushes, phones, change):
        _group_room()
        task_id = _mail(mailbox)
        if change == "seen and dismissed":
            with db.get_db(_db_path()) as conn:
                store.dismiss(conn, _mail_rows()["mail-note"]["id"], "alice", accounts=(DESK,))
        before = self._state(pushes, phones, mailbox)
        if change == "the keeper":
            _web_room("carol")
            user_profiles.update_profile(_db_path(), DESK, answers_to="user:carol", answers_to_room="")
        if change == "the room":
            _group_room("Second")
        self._again(mailbox, task_id)
        assert self._state(pushes, phones, mailbox) == before

    @pytest.mark.parametrize("result", ["NOTE: vera needs a call.", "NO_ACTION: a newsletter."])
    def test_nor_does_one_that_is_only_in_the_bell(self, mailbox, pushes, phones, result):
        task_id = _mail(mailbox, result=result, mailed=None)
        with db.get_db(_db_path()) as conn:
            row, = _mail_rows().values()
            store.dismiss(conn, row["id"], "alice", accounts=(DESK,))
        before = self._state(pushes, phones, mailbox)
        self._again(mailbox, task_id, result)
        assert self._state(pushes, phones, mailbox) == before


class TestAQuestionAskedWhileAnsweringMail:
    @pytest.mark.parametrize("answers_to", ["group:support", "user:carol"])
    def test_is_asked_in_no_room_and_pushed_to_the_keepers(
        self, mailbox, pushes, phones, monkeypatch, answers_to,
    ):
        """Neither the account's own chat, which nobody reads, nor a keeper's,
        where a yes would answer nothing."""
        _answers_to(answers_to)
        sent = _on_whatsapp(mailbox, monkeypatch, DESK, "carol")
        task_id = _mail(mailbox, result="I need your confirmation to proceed. Shall I send the gate code?",
                        mailed=None)
        with db.get_db(_db_path()) as conn:
            assert db.get_task(conn, task_id).status == "pending_confirmation"
            row = conn.execute("SELECT * FROM notifications WHERE source = 'confirmation'").fetchone()
            assert conn.execute("SELECT 1 FROM messages WHERE delivery_reference LIKE "
                                "'private-confirmation:%'").fetchone() is None
        assert row["user_id"] == DESK and sent == []
        _sweep(mailbox)
        readers = ["carol"] if answers_to == "user:carol" else ["alice", "bob"]
        assert [push[0] for push in pushes] == [push[0] for push in phones] == readers
        assert {push[1:] for push in pushes} == {
            (f"{LABEL}: A question is waiting", keepers.PUSH_POINTER)}
        assert "gate code" not in str(phones)


class TestMailThatWasNotAnswered:
    REFUSAL = ('API Error: 400 {"type":"error","error":{"type":"invalid_request_error","message":'
               '"Output blocked by content filtering policy"}}')

    def _failed(self, config, error="Something broke", **kwargs):
        with db.get_db(_db_path()) as conn:
            conn.execute("CREATE TRIGGER one_attempt AFTER INSERT ON tasks BEGIN "
                         "UPDATE tasks SET max_attempts = 1 WHERE id = NEW.id; END")
        task_id = _mail(config, result=error, mailed=None, success=False, **kwargs)
        with db.get_db(_db_path()) as conn:
            assert db.get_task(conn, task_id).status == "failed"
        return task_id

    @pytest.mark.parametrize("error", ["Something broke", REFUSAL])
    def test_the_keepers_are_told_whom_to_write_to(self, mailbox, pushes, phones, error, caplog):
        room = _group_room()
        task_id = self._failed(mailbox, error)
        rows = _mail_rows()
        assert set(rows) == {"mail-failed"}
        row = rows["mail-failed"]
        title = f"Mail to {LABEL} was not answered"
        assert (row["user_id"], row["dedup_key"], row["title"]) == (DESK, f"mail-failed:{task_id}", title)
        for words in ("Vera, vera@visitor.example", "Opening hours",
                      f"Write to the sender yourself, or sign in as {LABEL} to try again."):
            assert words in row["body"]
        note, = _notes()
        assert note["room_token"] == room and note["body"].startswith(
            f"**Not answered:** Vera, vera@visitor.example wrote to {LABEL}.")
        assert "**Why:** the run failed." in note["body"] and f"> {WORDS}" in note["body"]
        _sweep(mailbox)
        assert pushes == [(user, f"{LABEL}: {title}", keepers.PUSH_POINTER) for user in ("alice", "bob")]
        assert [push[:3] for push in phones] == pushes
        assert "vera@" not in caplog.text and "Opening hours" not in caplog.text

    @pytest.mark.parametrize("answers_to", ["group:support", ""])
    def test_a_run_cut_off_is_told_of_by_the_cleanup(self, mailbox, pushes, answers_to):
        """Failed by the recovery in `db`, which no worker is left to report."""
        from tests import test_unmonitored_mail as mail

        (task_id,) = mail._poll(mailbox, sender=mail.VISITOR, names={mail.VISITOR: "Vera"},
                                to=(mail.PUBLIC, mail.PLUS), body=WORDS)
        _answers_to(answers_to)
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE tasks SET status = 'running', attempt_count = max_attempts, "
                         "started_at = datetime('now', '-1 day'), last_heartbeat = datetime('now', '-1 day')")
            assert [row["id"] for row in db.fail_stuck_locked_running_tasks(conn)] == [task_id]
        told = 1 if answers_to else 0
        assert [scheduler.report_interrupted_mail(mailbox) for _ in range(2)] == [told, 0]
        assert len(pushes) == 2 * told
        assert set(_mail_rows()) == ({"mail-failed"} if told else set())

    def test_one_that_waited_too_long_is_told_of_once(self, mailbox, pushes, phones):
        from tests import test_unmonitored_mail as mail

        mailbox.nextcloud.url = "https://cloud.example.com"
        mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PUBLIC, mail.PLUS))
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE tasks SET created_at = datetime('now', '-3 days'), "
                         "updated_at = datetime('now', '-3 days')")
        with patch("istota.scheduler.send_notification") as submitted:
            scheduler.run_cleanup_checks(mailbox)
        submitted.assert_not_called()
        assert set(_mail_rows()) == {"mail-failed"}

    def test_a_chat_that_pushes_by_itself_has_it_once(self, mailbox, pushes, phones, monkeypatch):
        _answers_to("user:carol")
        sent = _on_whatsapp(mailbox, monkeypatch, "carol")
        self._failed(mailbox)
        message, = sent
        assert "*Not answered:* Vera, vera@visitor.example wrote to" in message.text
        _sweep(mailbox)
        assert (pushes, phones) == ([], [])

    def test_a_reported_failure_is_not_told_twice(self, mailbox, pushes):
        self._failed(mailbox)
        assert scheduler.report_interrupted_mail(mailbox) == 0 and len(pushes) == 2

    def test_an_attempt_that_runs_again_says_nothing(self, mailbox, pushes):
        _mail(mailbox, result="Something broke", mailed=None, success=False)
        assert (_mail_rows(), pushes) == ({}, [])

    def test_nor_does_an_ordinary_accounts_failure(self, mailbox, pushes):
        from tests import test_unmonitored_mail as mail

        _answers_to("")
        with patch.object(mail, "PUBLIC", mail.PLUS):
            self._failed(mailbox)
        assert (_mail_rows(), pushes) == ({}, [])

    def test_a_mail_kept_out_of_every_room_is_told_of_too(self, mailbox, pushes):
        self._failed(mailbox, message_id=None)
        with db.get_db(_db_path()) as conn:
            assert conn.execute("SELECT 1 FROM messages").fetchone() is None
        body = _mail_rows()["mail-failed"]["body"]
        assert "vera@visitor.example" in body and "Opening hours" in body


class TestAQuotedNoteIsAStrangersWords:
    """Every way a stored note reaches a prompt of somebody at full reach."""

    FENCE = "[UNTRUSTED NOTE ABOUT A MAIL"

    def _prompt(self, config, monkeypatch, room, user, *, prompt="who is this?", **kwargs):
        from istota import executor

        monkeypatch.setattr(executor, "_bwrap_available", lambda: False)
        with db.get_db(_db_path()) as conn:
            task_id = db.create_task(conn, prompt=prompt, user_id=user, source_type="web",
                                     conversation_token=room, **kwargs)
            db.add_message(conn, room, role="user", body=prompt, origin_surface="web",
                           task_id=task_id, author_user_id=user)
            task = db.get_task(conn, task_id)
        ok, text, *_ = executor.execute_task(task, config, [], dry_run=True)
        assert ok, text
        return text

    @pytest.mark.parametrize("keeper", ["bob", "carol"])
    async def test_a_web_reply_carries_the_whole_note_fenced(
        self, mailbox, client, sign_in, monkeypatch, keeper,  # noqa: F811
    ):
        """In the group's room and in a private one."""
        if keeper == "carol":
            _answers_to("user:carol")
            room = _web_room("carol")
        else:
            room = _group_room()
        await asyncio.to_thread(_mail, mailbox, body="\n".join(f"line {n} " + "x" * 90 for n in range(60)))
        note, = _notes()
        reader = await sign_in(keeper)
        with db.get_db(_db_path()) as conn:
            handle = db.ensure_web_chat_handle(conn, keeper, room, "Intake").id
        answer = await client.post(
            f"/istota/api/chat/rooms/{handle}/messages", cookies=reader.cookies, headers=ORIGIN,
            json={"text": "@Istota who is this?", "reply_to_msg_id": note["id"]})
        assert answer.status_code == 200, answer.text
        with db.get_db(_db_path()) as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (answer.json()["task_id"],)).fetchone()
        quoted = task["reply_to_content"]
        assert quoted.startswith(self.FENCE) and quoted.rstrip().endswith("[END UNTRUSTED NOTE ABOUT A MAIL]")
        assert "line 39 " in quoted
        assert task["about_room_token"] is None
        text = await asyncio.to_thread(
            self._prompt, mailbox, monkeypatch, room, keeper,
            reply_to_message_id=note["id"], reply_to_content=quoted)
        assert text.count("line 39 ") == 1
        assert text.index("[UNTRUSTED") < text.index("line 39 ") < text.rindex("[END UNTRUSTED")

    def test_a_whatsapp_quote_is_found_and_fenced(self, mailbox, monkeypatch):
        from istota.rooms.private_replies import quoted_private_reply

        _answers_to("user:carol")
        _on_whatsapp(mailbox, monkeypatch, "carol")
        _mail(mailbox)
        note, = _notes()
        with db.get_db(_db_path()) as conn:
            found = quoted_private_reply(conn, room_token=note["room_token"], user_id="carol", quoted_id="BOT1")
        assert found is not None and found[0] == note["id"]
        assert found[1].startswith(self.FENCE) and WORDS in found[1]

    def test_the_groups_history_has_none_of_it(self, mailbox, monkeypatch):
        room = _group_room()
        _mail(mailbox)
        with db.get_db(_db_path()) as conn:
            earlier = db.create_task(conn, prompt="when do we open?", user_id="alice", source_type="web",
                                     conversation_token=room)
            db.add_message(conn, room, role="user", body="when do we open?", origin_surface="web",
                           task_id=earlier, author_user_id="alice")
            db.add_message(conn, room, role="assistant", body="At nine.", origin_surface="web", task_id=earlier)
            db.update_task_status(conn, earlier, "completed", result="At nine.")
        text = self._prompt(mailbox, monkeypatch, room, "bob")
        assert "when do we open?" in text and "At nine." in text
        assert WORDS not in text
        # Named once, fenced, in the list of mails bob can answer.
        listed = text[text.index("## Mail notes in this room"):]
        assert text.count("vera@visitor.example") == 1
        assert (listed.index("[UNTRUSTED MAIL SENDER") < listed.index("vera@visitor.example")
                < listed.index("[END UNTRUSTED MAIL SENDER]"))

    def test_the_groups_room_read_from_a_linked_turn_is_fenced(self, mailbox, monkeypatch):
        room = _group_room()
        _mail(mailbox)
        text = self._prompt(mailbox, monkeypatch, _web_room("bob"), "bob", about_room_token=room)
        start, end = text.index("[UNTRUSTED PARENT ROOM"), text.index("[END UNTRUSTED PARENT ROOM")
        assert text.count(WORDS) == 1 and start < text.index(WORDS) < end

    def test_a_talk_search_result_leaves_it_out(self, mailbox):
        """The answer to `!search` is the bot's own post in the room, read as history."""
        from istota.commands import _talk_hit_text

        _answers_to("user:carol")
        room = _web_room("carol")
        _mail(mailbox)
        note, = _notes()
        with db.get_db(_db_path()) as conn:
            db.add_room_binding(conn, room, "talk", "talkref")
            db.set_message_external_id(conn, note["id"], "talk", "77")
            hit = {"summary": WORDS, "talk_ref": "talkref", "talk_hit_id": "77"}
            assert WORDS not in _talk_hit_text(conn, hit, "carol")
            own = db.create_task(conn, prompt="x", user_id="carol", source_type="email")
            conn.execute("UPDATE messages SET delivery_reference = ? WHERE id = ?",
                         (f"private-pass_on:{own}:pass-on", note["id"]))
            assert _talk_hit_text(conn, hit, "carol") == WORDS
