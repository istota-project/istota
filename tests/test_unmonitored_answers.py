"""Answering for an account nobody reads (`notifications.keepers`).

A keeper has five verbs: confirm and decline a parked question, and approve,
discard and dismiss a held reply. Everything else on the same routes, and every
other route that takes one of the account's ids, still refuses them. The account
without the setting, and an admin who is no keeper, are the controls.

What the bell offers a keeper is `test_unmonitored_notices.py`'s.
"""

from __future__ import annotations

import sqlite3

import pytest

from istota import confirmations, db, user_profiles
from istota.config import EmailConfig, UserConfig
from istota.groups import service
from istota.notifications import keepers
from istota.notifications.resolvers import confirmation as confirmation_source

from tests.support.mail_sends import capture_sends
from tests.test_unmonitored_notices import (  # noqa: F401
    DESK, LABEL, _answers_to, _draft, desk, mailbox, sign_in,
)
from tests.test_unmonitored_notices import _question as _parked
from tests.test_web_notifications import ORIGIN, _db_path, _registry, client  # noqa: F401

API = "/istota/api"
NOT_YOURS = {"detail": "not your task"}
SIGN_IN = {"detail": f"Sign in as {LABEL} to answer this."}


def _question(user=DESK):
    """A parked question with the trace entry its answer is stamped on."""
    task_id = _parked(user)
    _set("tasks", task_id, execution_trace=confirmations.trace_with_gate(None, "[]", prompt="Shall I proceed?"))
    return task_id


def _admin(config, name):
    config.admin_users = {name}
    if name not in config.users:
        config.users[name] = UserConfig(display_name=name.title())
        user_profiles.ensure_profile(config.db_path, name)


@pytest.fixture
def smtp(desk):  # noqa: F811
    _admin(desk, "dana")
    desk.email = EmailConfig(enabled=True, imap_host="imap.test", smtp_host="smtp.test", bot_email="bot@test.com")
    with capture_sends(message_id="<out@test.com>") as sends:
        yield sends


async def _send(reader, method, path, **kwargs):
    answer = await reader.client.request(method, API + path, cookies=reader.cookies, headers=ORIGIN, **kwargs)
    return answer.status_code, (answer.json() if answer.content else None)


async def _post(reader, path, **kwargs):
    return await _send(reader, "POST", path, **kwargs)


def _one(sql, *params):
    with db.get_db(_db_path()) as conn:
        return dict(conn.execute(sql, params).fetchone())


def _task(task_id):
    return _one("SELECT * FROM tasks WHERE id = ?", task_id)


def _status(draft_id):
    return _one("SELECT status FROM outbound_drafts WHERE id = ?", draft_id)["status"]


def _set(table, row_id, **values):
    with db.get_db(_db_path()) as conn:
        for name, value in values.items():
            conn.execute(f"UPDATE {table} SET {name} = ? WHERE id = ?", (value, row_id))


def _answered_by(task_id):
    with db.get_db(_db_path()) as conn:
        return [row[0] for row in conn.execute(
            "SELECT message FROM task_logs WHERE task_id = ? AND message LIKE 'Answered by %' ORDER BY id",
            (task_id,))]


def _open_rows():
    with db.get_db(_db_path()) as conn:
        return conn.execute("SELECT count(*) FROM notifications WHERE state = 'open'").fetchone()[0]


def _leave(user="bob"):
    with db.get_db(_db_path()) as conn:
        db.end_group_membership(conn, "support", user, ended_by="dana")


def _archive():
    with db.get_db(_db_path()) as conn:
        revision = db.get_group(conn, "support")["revision"]
    with db.get_db(_db_path()) as conn:
        service.archive_group(conn, "support", actor_id="dana", is_admin=True, confirm=True,
                              expected_revision=revision)


class TestTheFiveVerbs:
    async def test_a_yes_runs_the_task_as_the_accounts_own_does(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        reader = await sign_in("bob")
        status, body = await _post(reader, f"/chat/tasks/{task_id}/confirm")
        assert status == 200
        # The whole answer: how the question closed, and nothing of the task.
        assert set(body) == {"status", "task_id", "outcome", "answered_at"}
        assert (body["status"], body["outcome"]) == ("ok", "approved")
        task = _task(task_id)
        assert (task["status"], task["user_id"]) == ("pending", DESK)
        assert _answered_by(task_id) == [f"Answered by bob for {DESK}"]
        assert _open_rows() == 0

    async def test_a_no_discards_it(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        status, body = await _post(await sign_in("alice"), f"/chat/tasks/{task_id}/cancel")
        assert (status, body["status"], body["outcome"]) == (200, "cancelled", "declined")
        assert set(body) == {"status", "task_id", "outcome", "answered_at"}
        assert _task(task_id)["status"] == "cancelled"
        assert _answered_by(task_id) == [f"Answered by alice for {DESK}"]
        assert _open_rows() == 0

    async def test_a_held_reply_goes_out_as_it_stands(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        status, body = await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/approve")
        assert (status, body) == (200, {"status": "sent", "draft_id": draft_id, "message_id": "<out@test.com>"})
        assert (smtp.mail.to, smtp.mail.body) == (("someone@example.com",), "the reply")
        assert _status(draft_id) == "sent"
        assert _answered_by(task_id) == [f"Answered by bob for {DESK}"]

    async def test_a_held_reply_is_discarded(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        assert await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/discard") == (
            200, {"status": "discarded", "draft_id": draft_id})
        assert (_status(draft_id), len(smtp)) == ("discarded", 0)
        assert _answered_by(task_id) == [f"Answered by bob for {DESK}"]

    async def test_an_interrupted_send_is_dismissed(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        _set("outbound_drafts", draft_id, status="sending")
        assert await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/dismiss") == (
            200, {"status": "dismissed", "draft_id": draft_id})
        assert (_status(draft_id), len(smtp)) == ("dismissed", 0)
        assert _answered_by(task_id) == [f"Answered by bob for {DESK}"]

    async def test_a_draft_with_no_task_left_is_answered_with_no_line(self, desk, sign_in, smtp):  # noqa: F811
        for draft_id in (_draft(), _draft(task_id=4040)):
            assert (await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/discard"))[0] == 200
        assert _one("SELECT count(*) AS n FROM task_logs WHERE message LIKE 'Answered by %'")["n"] == 0

    async def test_the_account_itself_answers_with_no_line(self, desk, sign_in, smtp):  # noqa: F811
        """Signed in as the account, and any account without the setting."""
        _answers_to("")
        own = await sign_in(DESK)
        yes, no = _question(), _question("carol")
        draft_id = _draft(task_id=yes)
        assert (await _post(own, f"/chat/tasks/{yes}/confirm"))[0] == 200
        assert (await _post(own, f"/chat/drafts/{draft_id}/approve"))[0] == 200
        assert (await _post(await sign_in("carol"), f"/chat/tasks/{no}/cancel"))[0] == 200
        _answers_to("group:support")
        kept = _question()
        assert (await _post(await sign_in(DESK), f"/chat/tasks/{kept}/confirm"))[0] == 200
        assert [_answered_by(task_id) for task_id in (yes, no, kept)] == [[], [], []]

    async def test_a_question_from_a_group_room_the_keeper_is_not_in(self, desk, sign_in):  # noqa: F811
        """It is asked away from the room, so answering it needs no seat there."""
        from istota.groups.rooms import create_group_room

        with db.get_db(_db_path()) as conn:
            service.create_group(conn, desk, "front", actor_id="dana", is_admin=True, expected_revision=0,
                                 owners=[DESK], display_name="Front")
            token = create_group_room(conn, DESK, "front", "Hall", "request-hall")["room"].token
        task_id = _question()
        _set("tasks", task_id, conversation_token=token)
        assert (await _post(await sign_in("carol"), f"/chat/tasks/{task_id}/confirm"))[0] == 404
        assert (await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/confirm"))[0] == 200


class TestWhoIsRefused:
    async def _nothing_happens(self, reader, smtp):
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        before = _task(task_id)
        for verb in ("confirm", "cancel"):
            assert await _post(reader, f"/chat/tasks/{task_id}/{verb}") == (403, NOT_YOURS)
        for verb in ("approve", "discard", "dismiss"):
            refused = await _post(reader, f"/chat/drafts/{draft_id}/{verb}")
            # The answer for an id that never existed.
            assert refused == await _post(reader, f"/chat/drafts/{10**6}/{verb}") == (404, {"error": "not found"})
        assert _task(task_id) == before
        assert (_status(draft_id), len(smtp), _answered_by(task_id)) == ("pending", 0, [])

    async def test_somebody_who_is_no_member(self, desk, sign_in, smtp):  # noqa: F811
        await self._nothing_happens(await sign_in("carol"), smtp)

    async def test_an_admin_who_is_no_keeper(self, desk, sign_in, smtp):  # noqa: F811
        await self._nothing_happens(await sign_in("dana"), smtp)

    async def test_a_member_who_left(self, desk, sign_in, smtp):  # noqa: F811
        reader = await sign_in("bob")
        _leave()
        await self._nothing_happens(reader, smtp)

    async def test_a_member_of_an_archived_group(self, desk, sign_in, smtp):  # noqa: F811
        _archive()
        await self._nothing_happens(await sign_in("alice"), smtp)

    async def test_everybody_once_the_setting_is_cleared(self, desk, sign_in, smtp):  # noqa: F811
        _answers_to("")
        await self._nothing_happens(await sign_in("alice"), smtp)

    async def test_everybody_when_the_question_cannot_be_read(
        self, desk, sign_in, smtp, monkeypatch, caplog,  # noqa: F811
    ):
        reader = await sign_in("bob")
        monkeypatch.setattr(keepers, "may_answer_for", _raises)
        await self._nothing_happens(reader, smtp)
        assert "OperationalError" in caplog.text


def _raises(*args, **kwargs):
    raise sqlite3.OperationalError("no such column")


class TestTheRightIsReadWhereTheAnswerIsWritten:
    """A membership can end between a route's first check and its write."""

    @pytest.fixture
    def leaves_after_the_first_check(self, desk, monkeypatch):  # noqa: F811
        real, asked = keepers.may_answer_for, []

        def once(conn, config, actor_id, account_id):
            asked.append(conn.in_transaction)
            return len(asked) == 1 and real(conn, config, actor_id, account_id)

        monkeypatch.setattr(keepers, "may_answer_for", once)
        return asked

    @pytest.mark.parametrize("verb", ["confirm", "cancel"])
    async def test_a_question(self, desk, sign_in, leaves_after_the_first_check, verb):  # noqa: F811
        reader, task_id = await sign_in("bob"), _question()
        assert (await _post(reader, f"/chat/tasks/{task_id}/{verb}"))[0] == 403
        assert _task(task_id)["status"] == "pending_confirmation"
        assert leaves_after_the_first_check == [False, True]

    @pytest.mark.parametrize("verb,status", [
        ("approve", "pending"), ("discard", "pending"), ("dismiss", "sending")])
    async def test_a_held_reply(self, desk, sign_in, smtp, leaves_after_the_first_check, verb, status):  # noqa: F811
        reader, draft_id = await sign_in("bob"), _draft()
        _set("outbound_drafts", draft_id, status=status)
        assert await _post(reader, f"/chat/drafts/{draft_id}/{verb}") == (404, {"error": "not found"})
        assert (_status(draft_id), len(smtp)) == (status, 0)
        assert leaves_after_the_first_check == [False, True]


class TestWhatStaysTheAccountsOwn:
    async def test_no_other_route_takes_a_keeper(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        with db.get_db(_db_path()) as conn:
            db.append_task_event(conn, task_id, "progress", {"text": "SECRET STEP"})
        for state in ("pending_confirmation", "failed"):
            _set("tasks", task_id, status=state)
            reader = await sign_in("bob")
            for method, path in [
                ("GET", f"/chat/tasks/{task_id}/events"),
                ("GET", f"/chat/tasks/{task_id}/stream"),
                ("POST", f"/chat/tasks/{task_id}/retry"),
            ]:
                assert await _send(reader, method, path) == (403, NOT_YOURS), path
            for half in ("question", "answer"):
                assert (await _send(reader, "DELETE", f"/chat/tasks/{task_id}/{half}"))[0] == 404
        assert await _send(reader, "PATCH", f"/chat/drafts/{draft_id}", json={"body": "mine"}) == (
            404, {"error": "not found"})
        assert _one("SELECT body FROM outbound_drafts WHERE id = ?", draft_id)["body"] == "the reply"
        assert await _send(reader, "GET", "/chat/drafts") == (200, {"drafts": []})
        assert await _send(reader, "GET", "/chat/network-requests") == (200, {"network_requests": []})

    @pytest.mark.parametrize("status", ["pending", "locked", "running", "completed", "failed"])
    async def test_a_task_that_asks_nothing_is_not_theirs_to_stop(
        self, desk, sign_in, monkeypatch, status,  # noqa: F811
    ):
        """And stays an admin's: `dana` keeps nothing here."""
        _admin(desk, "dana")
        with db.get_db(_db_path()) as conn:
            task_id = db.create_task(conn, prompt="SECRET", user_id=DESK, source_type="web",
                                     conversation_token=f"room-{DESK}")
        _set("tasks", task_id, status=status)
        before = _task(task_id)
        assert await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/cancel") == (403, NOT_YOURS)
        assert _task(task_id) == before
        assert (await _post(await sign_in("dana"), f"/chat/tasks/{task_id}/cancel"))[0] == 200

    async def test_an_admin_who_is_a_keeper_has_both(self, desk, sign_in):  # noqa: F811
        _admin(desk, "alice")
        reader = await sign_in("alice")
        asked, running = _question(), _question()
        _set("tasks", running, status="running")
        assert (await _post(reader, f"/chat/tasks/{asked}/cancel"))[1]["outcome"] == "declined"
        assert (await _post(reader, f"/chat/tasks/{running}/cancel"))[1]["status"] == "cancelling"

    @pytest.mark.parametrize("path,answer", [
        ("confirm", SIGN_IN), ("cancel", SIGN_IN), ("confirm/" + "a" * 64, SIGN_IN)])
    async def test_a_relay_hold(self, desk, sign_in, path, answer):  # noqa: F811
        """Bound to a preview shown to its owner."""
        task_id = _question()
        _set("tasks", task_id, whatsapp_confirmation_request_id="r1")
        before = _task(task_id)
        room = {"json": {"room": f"room-{DESK}"}} if path == "confirm" else {}
        assert await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/{path}", **room) == (403, answer)
        assert _task(task_id) == before

    async def test_a_jobs_network_request(self, desk, sign_in):  # noqa: F811
        """A grant of access. Its routes act on the signed-in user's own rows."""
        reader = await sign_in("bob")
        for path, body in [
            ("/settings/network/grants", {"subject": "job:news", "entry": "news.example.com"}),
            ("/settings/network/declared", {"subject": "job:news", "decision": "approve",
                                            "entries": ["news.example.com"], "digest": "a" * 64}),
        ]:
            assert (await _post(reader, path, json=body))[0] in (400, 404, 409)
        assert _one("SELECT count(*) AS n FROM egress_grants WHERE user_id = ?", DESK)["n"] == 0

    async def test_a_yes_trusts_no_sender(self, mailbox, sign_in):  # noqa: F811
        """Whatever the body asks for: the option is a typed answer's, not the route's."""
        from tests import test_unmonitored_mail as mail

        mailbox.users[DESK].trusted_email_senders = []
        task_id, = mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PUBLIC, mail.PLUS))
        assert (await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/confirm",
                            json={"trust_sender": True, "trust": True, "room": None}))[0] == 200
        assert _task(task_id)["status"] == "pending"
        assert _one("SELECT count(*) AS n FROM trusted_email_senders")["n"] == 0


class TestTwoAnswers:
    async def test_the_second_yes_reports_the_first_answer(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        await _post(await sign_in("alice"), f"/chat/tasks/{task_id}/cancel")
        status, body = await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/confirm")
        assert (status, body["outcome"]) == (200, "declined")
        assert _task(task_id)["status"] == "cancelled"
        assert _answered_by(task_id) == [f"Answered by alice for {DESK}"]

    @pytest.mark.parametrize("asked", ["Shall I tell Vera too?", "Shall I proceed?"])
    async def test_an_approve_drawn_for_an_earlier_question(self, desk, sign_in, asked):  # noqa: F811
        """Alice's yes ran the task and it asked again, once in the same words."""
        def approve(rows):
            row, = rows
            return next(a["endpoint"] for a in row["actions"] if a["id"] == "confirm")

        task_id = _question()
        alice, bob = await sign_in("alice"), await sign_in("bob")
        stale = approve(await bob.rows())
        assert (await _post(alice, approve(await alice.rows())))[0] == 200
        with db.get_db(_db_path()) as conn:
            db.set_task_confirmation(
                conn, task_id, asked, execution_trace=confirmations.trace_with_gate(None, "[]", prompt=asked))
            confirmation_source.write(conn, DESK, task_id=task_id, title="A question")
        status, body = await _post(bob, stale)
        assert status == 409 and body["detail"].startswith("This changed since it was shown.")
        assert _task(task_id)["status"] == "pending_confirmation"
        assert (await _post(bob, approve(await bob.rows())))[1]["outcome"] == "approved"
        assert _answered_by(task_id) == [f"Answered by {who} for {DESK}" for who in ("alice", "bob")]

    async def test_a_decline_drawn_for_an_earlier_question(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        bob = await sign_in("bob")
        row, = await bob.rows()
        stale = next(a["endpoint"] for a in row["actions"] if a["id"] == "discard")
        await _post(await sign_in("alice"), f"/chat/tasks/{task_id}/confirm")
        with db.get_db(_db_path()) as conn:
            db.set_task_confirmation(conn, task_id, "And Vera?", execution_trace=confirmations.trace_with_gate(
                None, "[]", prompt="And Vera?"))
            confirmation_source.write(conn, DESK, task_id=task_id, title="A question")
        status, body = await _post(bob, stale)
        assert status == 409 and body["detail"].startswith("This changed since it was shown.")
        assert _task(task_id)["status"] == "pending_confirmation"
        row, = await bob.rows()
        current = next(a["endpoint"] for a in row["actions"] if a["id"] == "discard")
        assert (await _post(bob, current))[1]["outcome"] == "declined"

    async def test_a_send_drawn_for_an_earlier_text(self, desk, sign_in, smtp):  # noqa: F811
        draft_id = _draft(task_id=_question())
        bob = await sign_in("bob")

        async def send():
            row, = [r for r in await bob.rows() if r["source"] == "outbound_draft"]
            return next(a["endpoint"] for a in row["actions"] if a["id"] == "approve")

        stale = await send()
        _set("outbound_drafts", draft_id, body="Not on Friday after all.")
        status, body = await _post(bob, stale)
        assert status == 409 and body["detail"].startswith("This changed since it was shown.")
        assert (_status(draft_id), len(smtp)) == ("pending", 0)
        assert (await _post(bob, await send()))[0] == 200
        assert (_status(draft_id), len(smtp)) == ("sent", 1)

    async def test_a_no_after_a_yes_stops_nothing_and_says_so(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        await _post(await sign_in("alice"), f"/chat/tasks/{task_id}/confirm")
        before = _task(task_id)
        status, body = await _post(await sign_in("bob"), f"/chat/tasks/{task_id}/cancel")
        assert (status, body["detail"], body["outcome"]) == (403, "not your task", "approved")
        assert _task(task_id) == before

    async def test_a_reply_is_sent_once(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        first = await _post(await sign_in("alice"), f"/chat/drafts/{draft_id}/approve")
        assert await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/approve") == first
        assert len(smtp) == 1
        status, body = await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/discard")
        assert (status, body["state"]) == (409, "sent")
        assert _answered_by(task_id) == [f"Answered by alice for {DESK}"]


class TestASendThatFails:
    async def test_a_keeper_is_not_told_the_accounts_own_details(self, desk, sign_in, smtp):  # noqa: F811
        task_id = _question()
        draft_id = _draft(task_id=task_id)
        path = str(desk.workspace_root(DESK) / "private" / "plan.pdf")
        _set("outbound_drafts", draft_id, attachments=f'["{path}"]')
        status, body = await _post(await sign_in("bob"), f"/chat/drafts/{draft_id}/approve")
        assert (status, body["sent"], body["retryable"]) == (500, False, False)
        assert body["error"] == f"The reply could not be sent. Sign in as {LABEL} to see why."
        assert (_status(draft_id), len(smtp)) == ("pending", 0)
        # Its answer did not take, and the log does not leave it at that.
        with db.get_db(_db_path()) as conn:
            said = [row[0] for row in conn.execute(
                "SELECT message FROM task_logs WHERE task_id = ? ORDER BY id", (task_id,))]
        assert said == [f"Answered by bob for {DESK}", "The reply was not sent and waits for an answer again"]
        assert path in (await _post(await sign_in(DESK), f"/chat/drafts/{draft_id}/approve"))[1]["error"]


class TestWhatAKeeperIsShownToAnswer:
    """A keeper cannot open the room, so the row holds what is being approved."""

    async def _row(self, reader, source):
        row, = [r for r in await reader.rows() if r["source"] == source]
        return row

    async def test_the_text_of_a_held_reply(self, desk, sign_in):  # noqa: F811
        draft_id = _draft(task_id=_question())
        _set("outbound_drafts", draft_id, body="Friday works.\nSee you at nine.\n\n    # *Bring* https://example.com",
             attachments='["/srv/private/plan.pdf"]')
        row = await self._row(await sign_in("bob"), "outbound_draft")
        assert "To: someone@example.com\n" in row["body"]
        # Character for character: nothing in it is markup to the bell.
        assert ("> Friday works.\n> See you at nine.\n>\n> \u00a0\u00a0\u00a0\u00a0\\# \\*Bring\\* "
                "https\\:/\\/example.com") in row["body"]
        assert "Attached: plan.pdf" in row["body"] and "/srv" not in row["body"]
        own = await self._row(await sign_in(DESK), "outbound_draft")
        assert "Friday works." not in own["body"]

    async def test_an_html_reply_is_shown_as_text(self, desk, sign_in):  # noqa: F811
        draft_id = _draft()
        _set("outbound_drafts", draft_id, body="<p>Friday <b>works</b></p>", html=1)
        body = (await self._row(await sign_in("bob"), "outbound_draft"))["body"]
        assert "> Friday" in body and "<p>" not in body

    async def test_a_very_long_reply_says_it_was_cut(self, desk, sign_in):  # noqa: F811
        draft_id = _draft()
        _set("outbound_drafts", draft_id, body="word " * 20_000)
        body = (await self._row(await sign_in("bob"), "outbound_draft"))["body"]
        assert len(body) < 13_000
        assert body.endswith(f"The reply is longer than this. Sign in as {LABEL} to read all of it.")

    async def test_the_whole_of_a_question(self, desk, sign_in):  # noqa: F811
        task_id = _question()
        asked = "Otto wants the hall on Friday.\n\nIt is free from nine.\n\nShall I book it?"
        _set("tasks", task_id, confirmation_prompt=asked)
        row = await self._row(await sign_in("bob"), "confirmation")
        assert (row["body"], row["approval"]["question"]) == (asked, asked)
        own = await self._row(await sign_in(DESK), "confirmation")
        assert own["approval"]["question"] == "Shall I book it?"


class TestTheAccountsMail:
    async def test_a_keeper_admits_a_held_mail_as_a_correspondents(self, mailbox, sign_in):  # noqa: F811
        """The yes of the account itself, and its reach: no files, no memory."""
        from tests import test_unmonitored_mail as mail

        mailbox.users[DESK].trusted_email_senders = []
        tasks = {}
        for answerer in (DESK, "bob"):
            task_id, = mail._poll(mailbox, sender=mail.VISITOR, to=(mail.PUBLIC, mail.PLUS),
                                  message_id=f"<{answerer}@visitor.example>")
            assert (await _post(await sign_in(answerer), f"/chat/tasks/{task_id}/confirm"))[0] == 200
            task = mail._task(mailbox, task_id)
            tasks[answerer] = (task.status, task.host_absent, task.audience, task.output_target,
                               mail._author(mailbox, task), mail._withheld(mailbox, task))
        assert tasks[DESK] == tasks["bob"]
        assert tasks["bob"][4] == "correspondent" and "files" in tasks["bob"][5]


def test_a_line_is_for_somebody_elses_answer(desk):  # noqa: F811
    task_id = _question()
    with db.get_db(_db_path()) as conn:
        for actor in (DESK, None, "bob"):
            keepers.record_answer(conn, task_id, actor, DESK)
        keepers.record_answer(conn, None, "bob", DESK)
    assert _answered_by(task_id) == [f"Answered by bob for {DESK}"]
