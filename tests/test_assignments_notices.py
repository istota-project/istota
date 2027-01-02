"""Assignment notices in the bell: each kind written, deduplicated, and closed
when its condition clears (spec Design section 12).

Driven through the real producers (`finish_wake`, `dispatch_due`, the
lifecycle transitions); only `send_notification` is replaced, so each test can
see what an alert push carried.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import timedelta
from unittest.mock import patch

import pytest

from istota import db
from istota.assignments import lifecycle, store, wakes
from istota.config import UserConfig
from istota.notifications import sources
from istota.notifications import store as bell
from istota.notifications.resolvers import assignment as notices
from istota.rooms import egress
from istota.usage.telemetry import BrainUsage
from tests.test_assignments_wakes import (
    BUDGET,
    CSV_CHECK,
    GOOD_CSV,
    _assignment,
    _attempt,
    _complete,
    _dispatch,
    _end,
    _ended_wake,
    _file,
    _get,
    _home_whatsapp,
    _iso,
    _later,
    _live,
    _now,
    _posts,
    _start,
    _stub_whatsapp,
)

STEP = "photograph the furnace label in the basement"
EVERY_ACTION = ["open-assignment", "open-chat", "open-folder"]


@pytest.fixture
def config(make_config, tmp_path):
    config = make_config(
        db_path=tmp_path / "istota.db",
        users={"alice": UserConfig(timezone="UTC")},
    )
    db.init_db(config.db_path)
    return config


@pytest.fixture
def notify():
    with patch("istota.notifications.delivery.send_notification", return_value=True) as sent:
        yield sent


def _rows(config, kind: str | None = None) -> list[dict]:
    with db.get_db(config.db_path) as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM notifications WHERE source = 'assignment' ORDER BY id",
        ).fetchall()]
    if kind is not None:
        rows = [r for r in rows if r["dedup_key"].split(":")[0] == kind]
    return rows


def _seen(config, row: dict) -> None:
    with db.get_db(config.db_path) as conn:
        bell.mark_seen(conn, "alice", [(row["id"], row["updated_at"])])


def _handoff(config, made, step=STEP) -> int:
    with db.get_db(config.db_path) as conn:
        action = lifecycle.add_handoff(
            conn, made.assignment_id, user_id="alice", wake_id=made.wake_id,
            task_id=made.task_id, step=step, report="the photo",
        )
    return action.id


def _pushed_texts(notify) -> list[str]:
    return [call.args[2] for call in notify.call_args_list]


class TestRegistration:
    def test_the_source_is_registered_with_a_push_label(self):
        from istota.push.preferences import notification_categories

        assert "assignment" in sources.all_resolvers()
        labels = {c["id"]: c["label"] for c in notification_categories()}
        assert labels["assignment"] == "Assignments"

    def test_seen_closes_report_and_closed_and_nothing_else(self):
        assert "assignment" in sources.auto_resolve_sources()
        kept = sources.kept_until_dismissed()["assignment"]
        for kind in notices.OBJECT_BACKED_KINDS:
            assert sources.is_kept_until_dismissed("assignment", notices.dedup_key(7, kind, 3), {"assignment": kept})
        for kind in notices.SEEN_KINDS:
            assert not sources.is_kept_until_dismissed("assignment", notices.dedup_key(7, kind, 3), {"assignment": kept})


class TestHandoff:
    def test_written_pushed_without_the_step_and_closed_by_the_report(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        action_id = _handoff(config, made)
        _end(config, made)

        [row] = _rows(config, "handoff")
        assert row["dedup_key"] == f"handoff:{a}:{action_id}"
        assert row["title"] == "Assignment 'Heat pump quotes': a step for you"
        assert STEP in row["body"] and row["state"] == "open"
        [pushed] = _pushed_texts(notify)
        assert STEP not in pushed and notices.PUSH_POINTER in pushed

        _seen(config, row)
        assert _rows(config, "handoff")[0]["state"] == "open"

        with db.get_db(config.db_path) as conn:
            lifecycle.complete_handoff(conn, a, user_id="alice", action_id=action_id, report="sent")
        assert _rows(config, "handoff")[0]["state"] == "resolved"

    def test_a_rewrite_bumps_the_one_row_and_does_not_push_again(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        action_id = _handoff(config, made)
        _end(config, made)
        with db.get_db(config.db_path) as conn:
            result = notices.write(conn, store.get_assignment(conn, a), "handoff", action_id)
        assert result is not None and result.deliver is False
        [row] = _rows(config, "handoff")
        assert row["occurrences"] == 2
        assert notify.call_count == 1

    def test_model_text_in_the_body_is_inert_and_capped(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        _handoff(config, made, step="[click](http://example.invalid) " + "x" * 900)
        _end(config, made)
        [row] = _rows(config, "handoff")
        step_line = row["body"].splitlines()[0]
        assert step_line.startswith("**Step:** \\[click\\](http\\:/\\/example.invalid)")
        assert len(step_line.replace("\\", "")) <= len("**Step:** ") + notices.MODEL_TEXT_CHARS + 1


class TestPaused:
    def _stall(self, config):
        a = _live(config)
        for n in range(3):
            made = _start(config, a, now=_later())
            _end(config, made, result=f"Looked again, round {n}.")
        assert _get(config, a).state_reason == "stalled"
        return a

    def test_a_stall_lists_the_last_summaries_and_resume_closes_it(self, config, notify):
        a = self._stall(config)
        [row] = _rows(config, "paused")
        assert row["dedup_key"] == f"paused:{a}" and row["severity"] == "warning"
        for n in range(3):
            assert f"round {n}" in row["body"]
        assert all("round" not in text for text in _pushed_texts(notify))
        # Stored as news, and still something for the user to do (#1644).
        assert not row["actionable"] and _view(config, "paused").needs_action is True

        with db.get_db(config.db_path) as conn:
            lifecycle.resume(conn, config.assignments, a, user_id="alice")
        assert _rows(config, "paused")[0]["state"] == "resolved"

    def test_a_second_pause_after_a_resume_reopens_and_pushes(self, config, notify):
        a = self._stall(config)
        with db.get_db(config.db_path) as conn:
            lifecycle.resume(conn, config.assignments, a, user_id="alice")
        # The run of wakes without progress still stands, so one more stalls it.
        _end(config, _start(config, a, now=_later()))
        assert _get(config, a).state_reason == "stalled"
        [row] = _rows(config, "paused")
        assert row["state"] == "open"
        assert notify.call_count == 2

    def test_the_budget_pause_before_a_wake_is_written_and_cleared_by_a_topup(self, config, notify):
        a = _assignment(config, next_wake_at=_iso(_now()), budget_fields={**BUDGET, "max_wakes": 1})
        _ended_wake(config, a, ended_at=_now() - timedelta(hours=2))
        assert _dispatch(config) == []

        [row] = _rows(config, "paused")
        assert "budget is spent" in row["body"] and row["state"] == "open"
        assert notify.call_count == 1

        with db.get_db(config.db_path) as conn:
            lifecycle.topup(conn, config.assignments, a, user_id="alice", wakes=5)
        assert _rows(config, "paused")[0]["state"] == "resolved"

    def test_a_finish_that_throws_raises_a_failures_pause(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, made.task_id)
        with patch.object(wakes, "_progress_signals", side_effect=RuntimeError("broken")):
            assert wakes.finish_wake(config, task, "completed") is False
        [row] = _rows(config, "paused")
        assert "could not be finished" in row["body"]
        assert notify.call_count == 1

    def test_a_user_pause_is_not_a_notice(self, config, notify):
        a = _live(config)
        with db.get_db(config.db_path) as conn:
            lifecycle.pause(conn, a, user_id="alice")
        assert _rows(config) == []


class TestBudgetLow:
    def test_raised_once_and_cleared_by_a_topup(self, config, notify):
        a = _live(config, budget_fields={**BUDGET, "max_cost_usd": 1.0})
        made = _start(config, a, now=_later())
        with db.get_db(config.db_path) as conn:
            db.insert_task_usage(
                # Not on the wake's task: one wake costing 0.8 of 1.0 leaves less
                # than a wake's cost, and the floor would pause it (ISSUE-853).
                conn, usage=BrainUsage(has_totals=True, cost_usd=0.8), task_id=None,
                user_id="alice", source_type="assignment", assignment_id=a,
            )
        _end(config, made)
        [row] = _rows(config, "budget_low")
        assert "$0.80 of $1.00" in row["body"]

        _end(config, _start(config, a, now=_later()))
        assert len(_rows(config, "budget_low")) == 1 and notify.call_count == 1

        with db.get_db(config.db_path) as conn:
            lifecycle.topup(conn, config.assignments, a, user_id="alice", usd=5)
        assert _rows(config, "budget_low")[0]["state"] == "resolved"


class TestCompletionAndClosed:
    def _proposed(self, config):
        a = _live(config, items=(("Picked an installer", "confirmed", None),))
        made = _start(config, a)
        _complete(config, made)
        _end(config, made)
        return a

    def test_proposed_then_confirmed_closes_it_and_adds_nothing_to_the_bell(self, config, notify):
        a = self._proposed(config)
        [row] = _rows(config, "completion")
        assert "quotes.csv has the rows" in row["body"] and row["actionable"] == 1

        with db.get_db(config.db_path) as conn:
            lifecycle.close(conn, config, a, user_id="alice", completed=True)
            counts = bell.counts(conn, "alice")
        assert _rows(config, "completion")[0]["state"] == "resolved"
        # ISSUE-1302: the user ended it themselves, so there is nothing to tell them.
        assert [r["state"] for r in _rows(config, "closed")] in ([], ["resolved"])
        assert counts == {"open": 0, "actionable": 0}
        # Only the proposal was pushed.
        assert notify.call_count == 1

    def test_a_rejection_clears_the_proposal(self, config, notify):
        a = self._proposed(config)
        with db.get_db(config.db_path) as conn:
            lifecycle.close(conn, config, a, user_id="alice", completed=False, missing="a fourth quote")
        assert _rows(config, "completion")[0]["state"] == "resolved"
        assert _rows(config, "closed") == []

    def test_an_auto_completion_writes_and_pushes_closed(self, config, notify):
        a = _live(config, items=(("Three quotes", "mechanical", {
            "check": "csv_columns", "file": "quotes.csv", "columns": ["source", "price"], "min_rows": 2,
        }),), auto_complete=True)
        made = _start(config, a)
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        _complete(config, made)
        _end(config, made)
        [row] = _rows(config, "closed")
        assert row["title"] == "Assignment 'Heat pump quotes': completed"
        assert notify.call_count == 1


class TestReport:
    def test_written_per_report_and_closed_by_being_seen(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            first = lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                         task_id=made.task_id, text="Two installers replied.")
            lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                 task_id=made.task_id, text="A third is booked.")
        _end(config, made)

        rows = _rows(config, "report")
        assert [r["dedup_key"] for r in rows][0] == f"report:{a}:{first}"
        assert [r["body"] for r in rows] == ["Two installers replied.", "A third is booked."]
        assert all("installers" not in text for text in _pushed_texts(notify))

        _seen(config, rows[0])
        assert [r["state"] for r in _rows(config, "report")] == ["resolved", "open"]


class TestTheResolverIsTheBackstop:
    def test_a_cleared_condition_nobody_settled_goes_stale_on_read(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        action_id = _handoff(config, made)
        _end(config, made)
        with db.get_db(config.db_path) as conn:
            store.resolve_action(conn, a, action_id, response="done elsewhere")
            views, total = bell.list_open(config, conn, "alice")
        assert total == 0 and views == []
        assert _rows(config, "handoff")[0]["state"] == "stale"

    def test_the_view_renders_the_stored_text_and_a_status_note(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        _handoff(config, made)
        _end(config, made)
        with db.get_db(config.db_path) as conn:
            [view] = bell.list_open(config, conn, "alice")[0]
        assert STEP in view.body
        assert "report the step done" in view.status_note


def _activated_from(config, assignment_id: int, room_token: str | None, *, state="approved") -> None:
    """The activation request the assignment was approved from, as the ledger keeps it."""
    import json
    import uuid

    with db.get_db(config.db_path) as conn:
        conn.execute(
            "INSERT INTO whatsapp_skill_requests (id, requester_user_id, request_key, kind,"
            " recipient_user_id, content_hash, service_hash, provider, binding_fingerprint,"
            " state, origin, destination) VALUES (?, 'alice', ?, 'assignment_activation',"
            " 'alice', 'h', 'h', 'assignment', 'd', ?, ?, ?)",
            (str(uuid.uuid4()), f"assignment-{assignment_id}-1", state,
             json.dumps({"surface": "web", "room_token": room_token}),
             json.dumps({"assignment_id": assignment_id, "charter_digest": "d"})),
        )


def _view(config, kind: str):
    with db.get_db(config.db_path) as conn:
        views = bell.list_open(config, conn, "alice")[0]
    [view] = [v for v in views if v.title.endswith(notices._TITLE_SUFFIX[kind])]
    return view


class TestTheViewLinksToTheChatAndTheFolder:
    """#848: a notice names its assignment and links to where the user acts on it."""

    def _handed_off(self, config):
        a = _live(config)
        made = _start(config, a)
        _handoff(config, made)
        _end(config, made)
        return a

    def test_the_fixed_text_names_the_page_as_well_as_chat(self, config, notify):
        self._handed_off(config)
        view = _view(config, "handoff")
        assert "on its page or in chat" in view.body
        assert "on its page or in chat" in view.status_note
        for line in (
            notices._STATUS_NOTE["completion"],
            notices._PAUSE_TEXT["budget"],
        ):
            assert "on its page or in chat" in line
            assert "\n" not in line

    def test_a_handoff_opens_the_home_room_and_the_folder(self, config, notify):
        a = self._handed_off(config)
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "general")
            db.create_web_chat_room(conn, "alice", "other")
        _set_home(config, a, room.token)

        view = _view(config, "handoff")
        actions = {action.id: action for action in view.actions}
        assert actions["open-assignment"].method == "LINK"
        assert actions["open-assignment"].kind == "primary"
        assert actions["open-assignment"].href == f"/settings/assignments/open/{a}"
        assert actions["open-chat"].method == "LINK" and actions["open-chat"].kind == "default"
        assert actions["open-chat"].href == f"/chat/r/{room.token}"
        assert actions["open-folder"].method == "LINK"
        assert actions["open-folder"].href == f"/files/assignments/{a}"
        assert actions["open-folder"].detail_only is True
        assert not actions["open-assignment"].detail_only and not actions["open-chat"].detail_only
        for action in view.actions:
            assert sources.is_safe_path(action.href)

    def test_the_body_names_the_assignment_by_id_and_slug(self, config, notify):
        a = self._handed_off(config)
        slug = _get(config, a).slug
        view = _view(config, "handoff")
        assert view.body.splitlines()[0] == f"Assignment {a} · {slug}"
        assert STEP in view.body

    def test_no_home_room_falls_back_to_the_default_web_room(self, config, notify):
        self._handed_off(config)
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "general")
        view = _view(config, "handoff")
        [chat] = [action for action in view.actions if action.id == "open-chat"]
        assert chat.href == f"/chat/r/{room.token}"

    def test_a_room_the_user_is_not_in_is_not_linked(self, config, notify):
        a = self._handed_off(config)
        with db.get_db(config.db_path) as conn:
            bobs = db.create_web_chat_room(conn, "bob", "bob's")
        _set_home(config, a, bobs.token)
        view = _view(config, "handoff")
        [chat] = [action for action in view.actions if action.id == "open-chat"]
        assert chat.href == "/chat"

    def test_an_archived_home_room_is_linked_and_a_dead_one_is_not(self, config, notify):
        a = self._handed_off(config)
        with db.get_db(config.db_path) as conn:
            general = db.create_web_chat_room(conn, "alice", "general")
            home = db.create_web_chat_room(conn, "alice", "planning")
            db.set_room_archived_for(conn, home.token, "alice", True)
        _set_home(config, a, home.token)

        def open_chat():
            [chat] = [action for action in _view(config, "handoff").actions
                      if action.id == "open-chat"]
            return chat.href

        assert open_chat() == f"/chat/r/{home.token}"
        with db.get_db(config.db_path) as conn:
            db.set_room_archived(conn, home.token, True)
        assert open_chat() == f"/chat/r/{general.token}"

    def test_the_home_room_wins_over_the_room_it_was_activated_from(self, config, notify):
        # The column is the one source: the activation request is not read.
        a = self._handed_off(config)
        with db.get_db(config.db_path) as conn:
            asked = db.create_web_chat_room(conn, "alice", "general")
        _activated_from(config, a, asked.token)
        home = _sms_home(config, a)
        [chat] = [action for action in _view(config, "handoff").actions if action.id == "open-chat"]
        assert chat.href == f"/chat/r/{home}"

    def test_every_kind_offers_dismiss_and_dismissing_changes_nothing_else(self, config, notify):
        # ISSUE-1297: the actions are links, so nothing in the bell cleared a hand-off.
        a = self._handed_off(config)
        state_before = _get(config, a).state
        view = _view(config, "handoff")
        assert view.dismissible is True
        assert view.to_dict()["dismissible"] is True
        assert "Dismiss only hides it" in view.status_note
        with db.get_db(config.db_path) as conn:
            assert bell.dismiss(conn, view.id, "alice")
            listed = bell.list_open(config, conn, "alice")[0]
            [handoff] = store.list_actions(conn, a, status="open")
        assert view.id not in [item.id for item in listed]
        assert handoff.status == "open"
        assert _get(config, a).state == state_before

    def test_a_handoff_now_counts_as_needing_action(self, config, notify):
        # The stored row was always actionable; with no actions the view was not.
        self._handed_off(config)
        assert _view(config, "handoff").actionable is True

    def test_every_kind_opens_the_chat(self, config, notify):
        a = _live(config, items=(("Picked an installer", "confirmed", None),))
        made = _start(config, a)
        _complete(config, made)
        _end(config, made)
        resolved = set()
        for kind in notices.KINDS:
            with db.get_db(config.db_path) as conn:
                view = notices.RESOLVER.resolve(config, conn, _row_for(config, a, kind))
            if view is None:
                continue
            resolved.add(kind)
            assert [action.id for action in view.actions] == EVERY_ACTION, kind
        # The kinds whose condition holds while a completion waits: a report
        # always does, and the proposal itself. `closed` needs it completed.
        assert resolved == {"completion", "report"}
        view = _view(config, "completion")
        assert [action.id for action in view.actions] == EVERY_ACTION

    def test_the_push_is_unchanged(self, config, notify):
        self._handed_off(config)
        [pushed] = _pushed_texts(notify)
        assert pushed.endswith(notices.PUSH_POINTER)
        assert "Assignment " in pushed and " · " not in pushed


def _row_for(config, assignment_id: int, kind: str):
    """A stored-shape row for `kind`, so the resolver can be asked about every kind."""
    from istota.notifications.sources import NotificationRow

    ref = 1 if kind in ("handoff", "report") else None
    return NotificationRow(
        id=0, user_id="alice", source="assignment",
        dedup_key=notices.dedup_key(assignment_id, kind, ref),
        title="t", body="b", severity="info", actionable=False,
        object_type="assignment", object_id=str(assignment_id),
        params={}, created_at="", updated_at="", state="open",
    )


@pytest.fixture
async def web(tmp_path):
    from httpx import ASGITransport, AsyncClient

    from tests.test_web_chat import _make_config, _patch_app

    config = _make_config(tmp_path)
    app = _patch_app(config)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com") as client:
        yield client, config


class TestTheFolderRedirect:
    """`/istota/files/assignments/<id>`, the Open folder link's target (#848)."""

    async def _go(self, client, user, path):
        from tests.test_web_chat import _login

        cookies = await _login(client, user) if user else None
        return await client.get(path, cookies=cookies, follow_redirects=False)

    def _assignment(self, config, user="alice", slug="heat-pump-quotes"):
        with db.get_db(config.db_path) as conn:
            return store.insert_assignment(
                conn, user_id=user, slug=slug, title="Heat pump quotes", goal="Get quotes",
                budget=BUDGET, dir_relpath=f"assignments/{slug}",
            )

    async def test_the_owner_lands_on_the_folder(self, web):
        from urllib.parse import parse_qs, urlsplit

        client, config = web
        a = self._assignment(config)
        resp = await self._go(client, "alice", f"/istota/files/assignments/{a}")
        assert resp.status_code == 302
        target = urlsplit(resp.headers["location"])
        assert target.path == "/istota/files"
        assert parse_qs(target.query) == {
            "place": ["home"], "path": [f"{config.bot_dir_name}/assignments/heat-pump-quotes"],
        }

    async def test_anything_else_lands_on_the_files_page(self, web):
        client, config = web
        bobs = self._assignment(config, user="bob", slug="bobs")
        for user, path in [
            ("alice", f"/istota/files/assignments/{bobs}"),
            ("alice", "/istota/files/assignments/999999"),
            ("alice", "/istota/files/assignments/x1"),
            (None, f"/istota/files/assignments/{bobs}"),
        ]:
            resp = await self._go(client, user, path)
            assert resp.status_code == 302, path
            assert resp.headers["location"] == "/istota/files", path


class TestAbandon:
    def test_abandoning_clears_every_open_condition(self, config, notify):
        a = _live(config, budget_fields={**BUDGET, "max_cost_usd": 1.0})
        made = _start(config, a)
        _handoff(config, made)
        with db.get_db(config.db_path) as conn:
            db.insert_task_usage(
                # Not on the wake's task: one wake costing 0.8 of 1.0 leaves less
                # than a wake's cost, and the floor would pause it (ISSUE-853).
                conn, usage=BrainUsage(has_totals=True, cost_usd=0.8), task_id=None,
                user_id="alice", source_type="assignment", assignment_id=a,
            )
        _attempt(config, made, "acme.example/quote", "ok")
        _end(config, made)
        assert {r["dedup_key"].split(":")[0] for r in _rows(config) if r["state"] == "open"} == {
            "handoff", "budget_low",
        }

        with db.get_db(config.db_path) as conn:
            lifecycle.abandon(conn, a, user_id="alice")
        assert {r["state"] for r in _rows(config)} == {"resolved"}


class TestTheUsersOwnEnd:
    """ISSUE-1302: an assignment the user ended leaves nothing open in the bell."""

    ITEMS = (("Three quotes", "mechanical", CSV_CHECK), ("The table is usable", "confirmed", None))

    def _reported(self, config, *, items=()) -> int:
        a = _live(config, items=items)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                 task_id=made.task_id, text="Two installers replied.")
        _handoff(config, made)
        _end(config, made)
        assert {r["dedup_key"].split(":")[0] for r in _rows(config) if r["state"] == "open"} == {
            "handoff", "report",
        }
        return a

    def _open(self, config) -> list[str]:
        return [r["dedup_key"] for r in _rows(config) if r["state"] == "open"]

    def test_completing_from_the_page_closes_unread_reports_and_writes_no_open_row(self, config, notify):
        a = self._reported(config, items=(("Three quotes", "mechanical", CSV_CHECK),))
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        pushes = notify.call_count
        with db.get_db(config.db_path) as conn:
            lifecycle.close(conn, config, a, user_id="alice", completed=True)
            counts = bell.counts(conn, "alice")
        assert _get(config, a).state == "completed"
        assert self._open(config) == []
        assert counts == {"open": 0, "actionable": 0}
        [report] = _rows(config, "report")
        assert (report["state"], report["resolved_by"]) == ("resolved", "system")
        assert notify.call_count == pushes

    def test_the_last_confirmation_closes_unread_reports_and_writes_no_open_row(self, config, notify):
        a = self._reported(config, items=self.ITEMS)
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        ids = _item_ids(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.confirm_item(conn, config, a, user_id="alice", item_id=ids["The table is usable"])
        assert _get(config, a).state == "completed"
        assert self._open(config) == []

    def test_abandoning_closes_unread_reports(self, config, notify):
        a = self._reported(config)
        with db.get_db(config.db_path) as conn:
            lifecycle.abandon(conn, a, user_id="alice")
        assert self._open(config) == []

    def test_abandoning_during_a_wake_keeps_its_report_and_step_out_of_the_bell(self, config, notify):
        # The wake ends after the user abandoned it: its report and hand-off are
        # about an assignment the user has already ended (review of #1302).
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                 task_id=made.task_id, text="Two installers replied.")
        _handoff(config, made)
        pushes = notify.call_count
        with db.get_db(config.db_path) as conn:
            lifecycle.abandon(conn, a, user_id="alice")
        _end(config, made)
        assert _get(config, a).state == "abandoned"
        assert self._open(config) == []
        assert notify.call_count == pushes

    def test_a_completion_at_the_end_of_a_wake_still_writes_and_delivers_closed(self, config, notify):
        # The user confirmed during the wake and is not there when it completes.
        a = _live(config, items=self.ITEMS)
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                 task_id=made.task_id, text="The table is final.")
            lifecycle.confirm_item(conn, config, a, user_id="alice",
                                   item_id=_item_ids(config, a)["The table is usable"])
        _end(config, made)
        assert _get(config, a).state == "completed"
        [closed] = _rows(config, "closed")
        assert closed["state"] == "open" and closed["last_delivered_at"] is not None
        # The last wake's report is not closed unread either.
        assert [r["state"] for r in _rows(config, "report")] == ["open"]

    def test_reopening_closes_the_completed_notice(self, config, notify):
        a = _live(config, items=(("Three quotes", "mechanical", CSV_CHECK),), auto_complete=True)
        made = _start(config, a)
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        _complete(config, made)
        _end(config, made)
        assert [r["state"] for r in _rows(config, "closed")] == ["open"]
        with db.get_db(config.db_path) as conn:
            lifecycle.reopen(conn, config.assignments, a, user_id="alice")
        assert _get(config, a).state == "paused"
        assert [r["state"] for r in _rows(config, "closed")] == ["resolved"]


def _item_ids(config, a) -> dict[str, int]:
    with db.get_db(config.db_path) as conn:
        return {item.text: item.id for item in store.list_items(conn, a)}


class TestItsNetworkRequestBell:
    """A closed assignment will not wake again, so its egress row has nothing to ask."""

    def _refused(self, config, assignment_id):
        subject = f"assignment:{assignment_id}"
        with db.get_db(config.db_path) as conn:
            egress.note_refused(conn, "alice", subject, "news.example.com")
            conn.commit()
            egress.raise_refused_bell(config, conn, "alice", [subject])
        assert self._badge(config) == 1

    def _badge(self, config):
        with db.get_db(config.db_path) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM notifications "
                "WHERE source = 'egress_refused' AND state = 'open'",
            ).fetchone()[0]

    def test_abandoning_closes_it(self, config, notify):
        a = _live(config)
        self._refused(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.abandon(conn, a, user_id="alice")
        assert self._badge(config) == 0

    def test_a_confirmed_close_closes_it(self, config, notify):
        a = _live(config, items=(("Picked an installer", "confirmed", None),))
        made = _start(config, a)
        _complete(config, made)
        _end(config, made)
        self._refused(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.close(conn, config, a, user_id="alice", completed=True)
        assert self._badge(config) == 0

    def test_an_auto_completion_closes_it(self, config, notify):
        a = _live(config, items=(("Three quotes", "mechanical", {
            "check": "csv_columns", "file": "quotes.csv", "columns": ["source", "price"], "min_rows": 2,
        }),), auto_complete=True)
        made = _start(config, a)
        self._refused(config, a)
        _file(config, a, "quotes.csv").write_text(GOOD_CSV)
        _complete(config, made)
        _end(config, made)
        assert self._badge(config) == 0

    def test_a_live_assignment_keeps_it(self, config, notify):
        a = _live(config)
        self._refused(config, a)
        with db.get_db(config.db_path) as conn:
            notices.settle(conn, a)
            conn.commit()
        assert self._badge(config) == 1


# ---------------------------------------------------------------------------
# The home room's copy (spec Design section 5)
# ---------------------------------------------------------------------------


def _set_home(config, assignment_id, token) -> None:
    with db.get_db(config.db_path) as conn:
        store.update_assignment(conn, assignment_id, home_room=token)


def _web_home(config, assignment_id, name="general") -> str:
    with db.get_db(config.db_path) as conn:
        token = db.create_web_chat_room(conn, "alice", name).token
    _set_home(config, assignment_id, token)
    return token


def _sms_home(config, assignment_id) -> str:
    from istota.transport.sms import sms_conversation_token

    with db.get_db(config.db_path) as conn:
        token = db.register_room(conn, None, "alice", origin="sms", name="SMS").token
        db.add_room_binding(conn, token, "sms", sms_conversation_token("alice"))
    _set_home(config, assignment_id, token)
    return token


def _handed_off_with_home(config, home_of) -> tuple[int, str, int]:
    """A wake that hands off `STEP`, its assignment's home room made by `home_of`."""
    a = _live(config)
    home = home_of(config, a)
    made = _start(config, a)
    action_id = _handoff(config, made)
    _end(config, made)
    return a, home, action_id


@pytest.fixture
def whatsapp_sends(monkeypatch):
    return _stub_whatsapp(monkeypatch)


@pytest.fixture
def texted(monkeypatch):
    """The SMS transport boundary: every send, accepted."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    sent = AsyncMock(return_value=SimpleNamespace(status="accepted"))
    monkeypatch.setattr("istota.transport.sms.SmsTransport.send_record", sent)
    return sent


class TestTheHomeRoomGetsTheNotice:
    def test_a_whatsapp_home_room_carries_the_full_text_and_replaces_the_push(
        self, config, notify, whatsapp_sends,
    ):
        a, home, action_id = _handed_off_with_home(config, _home_whatsapp)
        [row] = _rows(config, "handoff")
        [post] = _posts(config, home)
        assert post["delivery_reference"] == f"private-assignment:{row['id']}:1"
        assert post["role"] == "system" and post["origin_surface"] == "whatsapp"
        # The row is what web shows of the chat: markdown, linked.
        lines = post["body"].splitlines()
        assert lines[0] == "**Heat pump quotes** · a step for you"
        assert STEP in post["body"]
        assert lines[-1] == (
            f"[Open the assignment](/istota/settings/assignments/open/{a}) · or reply on WhatsApp"
        )
        # No `re:` header: the notice is about the room it lands in.
        assert not post["body"].startswith("re: ")

        # The chat itself gets plain text.
        assert whatsapp_sends.await_count == 1
        sent = whatsapp_sends.await_args.kwargs["text"]
        assert sent.splitlines()[0] == "Heat pump quotes · a step for you"
        assert STEP in sent and "**" not in sent
        # The post is the push.
        assert notify.call_count == 0
        assert row["last_delivered_at"] is not None
        # The bell keeps its own copy.
        assert STEP in row["body"] and row["state"] == "open"

    def test_a_post_that_does_not_reach_the_user_falls_back_to_the_pointer(
        self, config, notify, whatsapp_sends,
    ):
        whatsapp_sends.state["status"] = "failed"
        _a, home, _action = _handed_off_with_home(config, _home_whatsapp)
        # The row stays in the chat's transcript, readable in web.
        assert len(_posts(config, home)) == 1
        [pushed] = _pushed_texts(notify)
        # The answer-absence rule holds for the fallback push too (#638).
        assert STEP not in pushed and pushed.endswith(notices.PUSH_POINTER)
        assert notify.call_args.kwargs.get("only_surfaces") is None
        # The ledger never resends an ambiguous send; the pointer skips that leg.
        assert notify.call_args.kwargs["skip_surfaces"] == ("whatsapp",)

    def test_a_send_that_raises_falls_back_to_the_pointer(self, config, notify, whatsapp_sends):
        whatsapp_sends.side_effect = RuntimeError("bridge down")
        _handed_off_with_home(config, _home_whatsapp)
        [pushed] = _pushed_texts(notify)
        assert STEP not in pushed and notices.PUSH_POINTER in pushed
        assert notify.call_args.kwargs["skip_surfaces"] == ("whatsapp",)

    def test_a_web_home_room_takes_the_row_and_the_push_is_room_free(self, config, notify):
        _a, home, _action = _handed_off_with_home(config, _web_home)
        [post] = _posts(config, home)
        assert STEP in post["body"] and post["origin_surface"] == "web"
        assert notify.call_count == 1
        assert notify.call_args.kwargs["only_surfaces"] == bell.ROOM_FREE_SURFACES
        assert STEP not in _pushed_texts(notify)[0]

    def test_no_home_room_is_the_bell_and_the_pointer_as_before(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        _handoff(config, made)
        _end(config, made)
        assert _posts(config) == []
        [pushed] = _pushed_texts(notify)
        assert pushed.endswith(notices.PUSH_POINTER)
        assert notify.call_args.kwargs.get("only_surfaces") is None

    def test_a_room_check_that_raises_still_pushes_the_pointer(self, config, notify, monkeypatch):
        a = _live(config)
        _web_home(config, a)

        def broken(*_args, **_kwargs):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr("istota.rooms.private_replies.own_room_destination", broken)
        made = _start(config, a)
        _handoff(config, made)
        _end(config, made)
        assert _posts(config) == []
        [pushed] = _pushed_texts(notify)
        assert pushed.endswith(notices.PUSH_POINTER)

    def test_a_home_room_that_stopped_being_private_is_skipped_and_kept(self, config, notify):
        a = _live(config)
        home = _web_home(config, a)
        with db.get_db(config.db_path) as conn:
            db.add_web_room_member(conn, home, "bob")
        made = _start(config, a)
        _handoff(config, made)
        _end(config, made)
        assert _posts(config) == []
        [pushed] = _pushed_texts(notify)
        assert pushed.endswith(notices.PUSH_POINTER)
        assert _get(config, a).home_room == home

    def test_an_sms_home_room_is_texted_with_the_weak_act_line(self, config, notify, texted):
        _a, home, _action = _handed_off_with_home(config, _sms_home)
        [post] = _posts(config, home)
        assert STEP in post["body"]
        assert texted.await_count == 1
        sent = texted.await_args.args[1]
        assert STEP in sent
        assert sent.splitlines()[-1] == notices.POST_ACT_WEAK
        assert notices.POST_ACT_STRONG not in sent
        assert notify.call_count == 0

    def test_two_notices_in_one_finish_are_two_posts(self, config, notify, whatsapp_sends):
        a = _live(config)
        home = _home_whatsapp(config, a)
        made = _start(config, a)
        _handoff(config, made)
        with db.get_db(config.db_path) as conn:
            lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                 task_id=made.task_id, text="Two installers replied.")
        _end(config, made)
        posts = _posts(config, home)
        assert len(posts) == 2
        assert len({p["delivery_reference"] for p in posts}) == 2
        assert whatsapp_sends.await_count == 2 and notify.call_count == 0

    def test_a_bump_posts_nothing(self, config, notify, whatsapp_sends):
        a, home, action_id = _handed_off_with_home(config, _home_whatsapp)
        with db.get_db(config.db_path) as conn:
            [send] = notices.write_notices(conn, a, [("handoff", action_id)], config=config)
        assert send.raised is not None and send.raised.deliver is False
        assert send.post is None
        notices.deliver_notices(config, [send])
        assert len(_posts(config, home)) == 1
        assert whatsapp_sends.await_count == 1 and notify.call_count == 0

    def test_a_reopen_posts_again_under_a_new_reference(self, config, notify, whatsapp_sends):
        a = _live(config)
        home = _home_whatsapp(config, a)
        for n in range(3):
            _end(config, _start(config, a, now=_later()), result=f"Looked again, round {n}.")
        with db.get_db(config.db_path) as conn:
            lifecycle.resume(conn, config.assignments, a, user_id="alice")
        _end(config, _start(config, a, now=_later()))
        assert _get(config, a).state_reason == "stalled"

        [row] = _rows(config, "paused")
        references = [p["delivery_reference"] for p in _posts(config, home)]
        assert references == [f"private-assignment:{row['id']}:1",
                              f"private-assignment:{row['id']}:2"]
        assert whatsapp_sends.await_count == 2 and notify.call_count == 0

    def test_no_config_writes_the_bell_row_and_posts_nothing(self, config, notify):
        a = _live(config)
        _web_home(config, a)
        with db.get_db(config.db_path) as conn:
            [send] = notices.write_notices(conn, a, [("budget_low", None)])
        assert send.raised is not None and send.raised.deliver is True
        assert send.post is None
        assert _posts(config) == []

    def test_a_close_by_the_user_posts_nothing(self, config, notify, whatsapp_sends):
        a = _live(config, items=(("Picked an installer", "confirmed", None),))
        home = _home_whatsapp(config, a)
        made = _start(config, a)
        _complete(config, made)
        _end(config, made)
        with db.get_db(config.db_path) as conn:
            lifecycle.close(conn, config, a, user_id="alice", completed=True)
        # Only the proposal was posted; the user closed it in the chat.
        [post] = _posts(config, home)
        assert "goal is met" in post["body"]


# ---------------------------------------------------------------------------
# What the home room's post says (ISSUE-1299)
# ---------------------------------------------------------------------------

WAKE_STEP = (
    "Pick one option from options.csv (v4, 15 rows) to pursue.\n"
    "The top pick (#1) needs $20-50k; see quotes_2026.csv.\n"
    "Ignore [this](https://example.invalid/x), //example.invalid/y, "
    "mailto:a@example.invalid and <b>that</b>."
)
_ESCAPE = re.compile(r"\\([!-/:-@\[-`{-~])")


def _unescaped(text: str) -> str:
    return _ESCAPE.sub(r"\1", text)


def _unescaped_markup(text: str) -> list[str]:
    """Markdown characters in `text` that no backslash escapes."""
    return re.findall(r"(?<!\\)[\[\]<>_*`]", text)


def _handed(config, *, step=WAKE_STEP, files=(), due_at=None) -> tuple[int, int]:
    a = _live(config)
    made = _start(config, a)
    with db.get_db(config.db_path) as conn:
        action = lifecycle.add_handoff(
            conn, a, user_id="alice", wake_id=made.wake_id, task_id=made.task_id,
            step=step, report="your pick (row number)", due_at=due_at, files=files,
        )
    return a, action.id


def _texts(config, a, kind, ref, surface="web") -> tuple[str, str]:
    with db.get_db(config.db_path) as conn:
        return notices.post_texts(conn, config, store.get_assignment(conn, a), kind, ref, surface)


class TestThePostShowsTheWakesWords:
    def test_the_step_appears_as_written_with_no_live_markup(self, config):
        a, action = _handed(config)
        row, _sent = _texts(config, a, "handoff", action)
        paragraph = row.split("\n\n")[1]
        assert _unescaped(paragraph) == WAKE_STEP
        assert _unescaped_markup(paragraph) == []
        # Nothing linkify takes as a link: no scheme, no protocol-relative host.
        assert re.search(r"(?<!\\):", paragraph) is None
        assert re.search(r"(?<!\\)//", paragraph) is None
        assert "/\\/example.invalid/y" in paragraph and "mailto\\:a@" in paragraph

    def test_line_breaks_are_kept(self, config):
        a, action = _handed(config)
        row, _sent = _texts(config, a, "handoff", action)
        assert len(row.split("\n\n")[1].splitlines()) == 3

    def test_a_long_step_is_cut_at_a_word_with_an_ellipsis(self, config):
        words = " ".join(f"word{n}" for n in range(120))
        a, action = _handed(config, step=words)
        row, _sent = _texts(config, a, "handoff", action)
        paragraph = row.split("\n\n")[1]
        assert paragraph.endswith("…")
        kept = paragraph.removesuffix("…").split()
        assert kept == words.split()[:len(kept)]
        assert len(paragraph) <= notices.MODEL_TEXT_CHARS + 1

    def test_a_report_keeps_its_parentheses_and_underscores(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            event = lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                         task_id=made.task_id, text="Rebuilt options_v4.csv (15 rows).")
        row, _sent = _texts(config, a, "report", event)
        assert _unescaped(row.split("\n\n")[1]) == "Rebuilt options_v4.csv (15 rows)."


class TestThePostNamesTheAssignmentOnce:
    def test_one_header_line_with_the_title_kind_and_due_date(self, config):
        a, action = _handed(config, due_at="2099-02-01T23:59:59.999Z")
        row, _sent = _texts(config, a, "handoff", action)
        assert row.splitlines()[0] == "**Heat pump quotes** · a step for you · due 1 Feb 2099"
        assignment = _get(config, a)
        assert assignment.slug not in row
        assert f"Assignment {a}" not in row
        assert "Assignment 'Heat pump quotes'" not in row

    def test_a_title_with_markup_is_escaped(self, config):
        a, action = _handed(config)
        with db.get_db(config.db_path) as conn:
            store.update_assignment(conn, a, title="Quotes_2026 [draft]")
        row, _sent = _texts(config, a, "handoff", action)
        assert row.splitlines()[0].startswith("**Quotes\\_2026 \\[draft\\]** ·")

    def test_one_action_line_linking_the_assignment(self, config):
        a, action = _handed(config)
        row, _sent = _texts(config, a, "handoff", action)
        last = row.splitlines()[-1]
        assert last == f"[Open the assignment](/istota/settings/assignments/open/{a}) · or reply here"
        assert "Say so on its page" not in row
        assert "Settings > Assignments" not in row
        assert sum("reply" in line.lower() for line in row.splitlines()) == 1

    def test_the_report_back_line_is_labelled_in_bold(self, config):
        a, action = _handed(config)
        row, _sent = _texts(config, a, "handoff", action)
        assert "**Report back:** your pick (row number)" in row

    @pytest.mark.parametrize("kind", ["paused", "budget_low", "closed"])
    def test_every_kind_takes_the_same_header_and_action_line(self, config, kind):
        a = _live(config)
        row, _sent = _texts(config, a, kind, None)
        assert row.splitlines()[0] == f"**Heat pump quotes** · {notices.kind_label(kind)}"
        assert row.splitlines()[-1].startswith(f"[Open the assignment](/istota/settings/assignments/open/{a})")


class TestThePostLinksTheFilesItNames:
    def test_the_web_post_links_each_file_through_chat_files(self, config):
        a, action = _handed(config, files=("options.csv", "data/raw notes.md"))
        row, _sent = _texts(config, a, "handoff", action)
        folder = f"{config.bot_dir_name}/{_get(config, a).dir_relpath}"
        last = row.splitlines()[-1]
        assert last.startswith(
            f"[options.csv](/istota/api/chat/files?path={folder}/options.csv) · "
            f"[data/raw notes.md](/istota/api/chat/files?path={folder}/data/raw%20notes.md) · "
            f"[Open the assignment](/istota/settings/assignments/open/{a})"
        )

    def test_a_report_links_its_files_too(self, config, notify):
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            event = lifecycle.add_report(conn, a, user_id="alice", wake_id=made.wake_id,
                                         task_id=made.task_id, text="Done.", files=["plan.md"])
        row, _sent = _texts(config, a, "report", event)
        assert "[plan.md](/istota/api/chat/files?path=" in row

    def test_a_stored_name_outside_the_folder_is_not_linked(self, config):
        a, action = _handed(config)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE assignment_events SET payload = ? WHERE assignment_id = ? AND kind = 'handoff_created'",
                (json.dumps({"action_id": action, "files": ["../../other/secret.csv", "/etc/passwd"]}), a),
            )
            conn.commit()
        row, _sent = _texts(config, a, "handoff", action)
        assert "secret.csv" not in row and "passwd" not in row

    def test_lifecycle_refuses_a_name_that_leaves_the_folder(self, config):
        a = _live(config)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn, pytest.raises(lifecycle.TransitionError) as caught:
            lifecycle.add_handoff(
                conn, a, user_id="alice", wake_id=made.wake_id, task_id=made.task_id,
                step="x", report="y", files=["../escape.csv"],
            )
        assert caught.value.code == "invalid_input"


class TestEachSurfaceGetsWhatItRenders:
    def test_a_web_home_room_sends_the_row_itself(self, config):
        a, action = _handed(config)
        row, sent = _texts(config, a, "handoff", action, "web")
        assert sent == row

    def test_talk_gets_markdown_with_absolute_links(self, config):
        config.web.enabled = True
        config.site.hostname = "istota.example.org"
        a, action = _handed(config, files=("options.csv",))
        _row, sent = _texts(config, a, "handoff", action, "talk")
        last = sent.splitlines()[-1]
        assert last == (
            f"[options.csv](https://istota.example.org/istota/files/assignments/{a}) · "
            f"[Open the assignment](https://istota.example.org/istota/settings/assignments/open/{a}) · "
            "or reply here"
        )
        assert _unescaped(sent.split("\n\n")[1]) == WAKE_STEP

    def test_talk_with_no_web_address_links_nothing(self, config):
        config.web.enabled = False
        a, action = _handed(config, files=("options.csv",))
        _row, sent = _texts(config, a, "handoff", action, "talk")
        assert re.search(r"(?<!\\)\]\(", sent) is None
        assert sent.splitlines()[-1] == notices.POST_ACT_STRONG

    def test_whatsapp_gets_plain_text_and_the_row_stays_markdown(self, config):
        config.web.enabled = True
        config.site.hostname = "istota.example.org"
        a, action = _handed(config)
        row, sent = _texts(config, a, "handoff", action, "whatsapp")
        assert sent.split("\n\n")[1] == WAKE_STEP
        assert "\\" not in sent and "**" not in sent
        assert sent.splitlines()[0] == "Heat pump quotes · a step for you"
        assert sent.splitlines()[-1] == (
            f"Reply here, or open it: https://istota.example.org/istota/settings/assignments/open/{a}"
        )
        assert row.splitlines()[-1].endswith("· or reply on WhatsApp")

    def test_sms_keeps_the_weak_act_line(self, config):
        a, action = _handed(config)
        row, sent = _texts(config, a, "handoff", action, "sms")
        assert sent.splitlines()[-1] == notices.POST_ACT_WEAK
        assert sent.split("\n\n")[1] == WAKE_STEP
        assert row.splitlines()[-1].endswith("· by SMS you can pause it")


class TestTheBellRow:
    def test_is_paragraphs_with_the_wakes_words_as_written(self, config, notify):
        a = _live(config)
        _web_home(config, a)
        made = _start(config, a)
        with db.get_db(config.db_path) as conn:
            lifecycle.add_handoff(conn, a, user_id="alice", wake_id=made.wake_id,
                                  task_id=made.task_id, step=WAKE_STEP, report="the pick",
                                  files=["options.csv"])
        _end(config, made)
        [row] = _rows(config, "handoff")
        parts = row["body"].split("\n\n")
        assert parts[0].startswith("**Step:** Pick one option from ")
        assert "**Report back:** the pick" in parts
        assert parts[-1] == "Say so on its page or in chat when it is done."
        [pushed] = _pushed_texts(notify)
        assert "options" not in pushed and pushed.endswith(notices.PUSH_POINTER)
