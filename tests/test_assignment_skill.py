"""The `assignment` skill: who may call it, and each user-turn and read verb.

Driven through `main` with `run_skill_main`, against a real framework DB and
real task rows, so the caller classification is the one the proxy would see.
"""

from __future__ import annotations

import json
import os
import pytest

from istota import db, user_profiles
from istota.assignments import budget, caller, lifecycle, store
from istota.config import UserConfig
from istota.skills._loader import build_disclosure_index, load_skill_index
from istota.usage.telemetry import BrainUsage
from tests.support.skill_cli import run_skill_main



@pytest.fixture
def config(make_config, tmp_path, monkeypatch):
    config = make_config(
        db_path=tmp_path / "istota.db",
        admin_users={"alice", "bob"},
        users={
            "alice": UserConfig(timezone="America/New_York"),
            "bob": UserConfig(),
            "carol": UserConfig(),
        },
    )
    db.init_db(config.db_path)
    monkeypatch.setattr("istota.config.load_config", lambda: config)
    monkeypatch.setenv("ISTOTA_DB_PATH", str(config.db_path))
    monkeypatch.delenv("ISTOTA_EXPERIMENTAL_FEATURES", raising=False)
    monkeypatch.setenv("ISTOTA_USER_ID", "alice")
    monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)
    monkeypatch.delenv("ISTOTA_WITHHELD_SCOPES", raising=False)
    return config


def _running(conn, **kwargs) -> int:
    task_id = db.create_task(conn, prompt="hi", **kwargs)
    conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task_id,))
    return task_id


def _web_turn(config, user_id="alice") -> int:
    with db.get_db(config.db_path) as conn:
        room = db.register_room(conn, None, user_id, origin="web").token
        return _running(conn, user_id=user_id, source_type="web", conversation_token=room)


@pytest.fixture
def turn(config, monkeypatch) -> int:
    task_id = _web_turn(config)
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
    return task_id


def _phone_turn(config, surface: str, user_id="alice") -> tuple[int, str]:
    """A turn in the user's own SMS or WhatsApp chat, recorded the webhook's way."""
    from istota.transport.sms.webhook import record_sms_turn
    from istota.transport.whatsapp.webhook import record_whatsapp_turn

    record = record_sms_turn if surface == "sms" else record_whatsapp_turn
    with db.get_db(config.db_path) as conn:
        result = record(conn, config, user_id, "hi")
        assert result.task_id is not None and result.room_token
        conn.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (result.task_id,))
        return result.task_id, result.room_token


def _run(*argv) -> tuple[int, dict]:
    from istota.skills.assignment import main

    result = run_skill_main(main, list(argv))
    return result.exit_code, result.envelope


CREATE = (
    "create", "--title", "Heat pump quotes", "--goal", "Three written quotes.",
    "--autonomy", "May email installers on the approved list.",
    "--budget-usd", "20", "--max-wakes", "40",
)


def _create(*extra) -> dict:
    code, out = _run(*CREATE, *extra)
    assert code == 0, out
    return out


def _state(config, assignment_id, state, **fields):
    with db.get_db(config.db_path) as conn:
        store.set_state(conn, assignment_id, state, **fields)


def _get(config, assignment_id) -> store.Assignment:
    with db.get_db(config.db_path) as conn:
        return store.get_assignment(conn, assignment_id)


def _inbox(config, assignment_id) -> list[store.InboxEvent]:
    with db.get_db(config.db_path) as conn:
        return store.list_inbox(conn, assignment_id)


# ---------------------------------------------------------------------------
# Who is calling
# ---------------------------------------------------------------------------


class TestCallerFromTaskRows:
    def test_a_private_web_turn_is_the_users(self, config):
        task_id = _web_turn(config)
        with db.get_db(config.db_path) as conn:
            found = caller.classify(conn, task_id=task_id, user_id="alice")
            assert found == caller.UserTurn(task_id, assurance="strong")

    def test_a_private_whatsapp_turn_is_a_strong_user_turn(self, config):
        task_id, _ = _phone_turn(config, "whatsapp")
        with db.get_db(config.db_path) as conn:
            found = caller.classify(conn, task_id=task_id, user_id="alice")
            assert found == caller.UserTurn(task_id, assurance="strong")

    def test_a_private_sms_turn_is_a_weak_user_turn(self, config):
        task_id, _ = _phone_turn(config, "sms")
        with db.get_db(config.db_path) as conn:
            found = caller.classify(conn, task_id=task_id, user_id="alice")
            assert found == caller.UserTurn(task_id, assurance="weak")

    def test_a_whatsapp_group_room_is_not(self, config):
        # Alice is the room's only istota member, so the private-room predicate
        # alone would pass it; the binding is the group's JID, not her chat.
        with db.get_db(config.db_path) as conn:
            room = db.register_bound_room(
                conn, "alice", origin="whatsapp", name=None, surface="whatsapp",
                surface_ref="120363000000000001@g.us",
            )
            assert room is not None
            assert db.is_private_room_of(conn, room.token, "alice", allow_phone=True)
            task_id = _running(conn, user_id="alice", source_type="whatsapp",
                               conversation_token=room.token)
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_a_phone_room_another_member_reads_is_not(self, config):
        task_id, room = _phone_turn(config, "whatsapp")
        with db.get_db(config.db_path) as conn:
            db.add_room_member(conn, room, "bob")
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_the_other_phone_surfaces_room_is_not(self, config):
        _, whatsapp_room = _phone_turn(config, "whatsapp")
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="sms",
                               conversation_token=whatsapp_room)
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_a_private_talk_turn_through_its_binding(self, config):
        with db.get_db(config.db_path) as conn:
            room = db.register_bound_room(
                conn, "alice", origin="talk", name=None, surface="talk", surface_ref="talktok1",
            )
            assert room is not None
            task_id = _running(conn, user_id="alice", source_type="talk", conversation_token="talktok1")
            assert caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_a_local_cli_task_with_no_room(self, config):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="cli")
            found = caller.classify(conn, task_id=task_id, user_id="alice")
            assert found == caller.UserTurn(task_id, assurance="strong")

    def test_a_guest_turn_is_not(self, config):
        task_id = _web_turn(config)
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET guest_participant_id = 1 WHERE id = ?", (task_id,))
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_a_shared_room_is_not(self, config):
        with db.get_db(config.db_path) as conn:
            room = db.register_room(conn, None, "alice", origin="web").token
            db.add_room_member(conn, room, "bob")
            task_id = _running(conn, user_id="alice", source_type="web", conversation_token=room)
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_a_turn_someone_else_wrote_is_not(self, config):
        task_id = _web_turn(config)
        with db.get_db(config.db_path) as conn:
            room = db.get_task(conn, task_id).conversation_token
            conn.execute(
                "INSERT INTO messages (room_token, role, body, task_id, author_user_id, origin_surface)"
                " VALUES (?, 'user', 'x', ?, 'bob', 'web')",
                (room, task_id),
            )
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    @pytest.mark.parametrize("source_type", ["email", "sms", "whatsapp", "scheduled", "briefing", "subtask"])
    def test_other_sources_are_not(self, config, source_type):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type=source_type)
            assert not caller.user_turn(conn, task_id=task_id, user_id="alice")

    def test_someone_elses_task_or_a_finished_one_is_not(self, config):
        task_id = _web_turn(config, user_id="bob")
        with db.get_db(config.db_path) as conn:
            assert isinstance(caller.classify(conn, task_id=task_id, user_id="alice"), caller.Other)
            conn.execute("UPDATE tasks SET status = 'completed' WHERE id = ?", (task_id,))
            assert isinstance(caller.classify(conn, task_id=task_id, user_id="bob"), caller.Other)
            assert isinstance(caller.classify(conn, task_id=None, user_id="bob"), caller.Other)
            assert isinstance(caller.classify(conn, task_id="x", user_id="bob"), caller.Other)

    def test_a_wake_names_its_assignment(self, config, turn):
        a = _create()["assignment"]["id"]
        b = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            for assignment_id in (a, b):
                task_id = _running(
                    conn, user_id="alice", source_type="assignment", queue="background",
                    assignment_id=assignment_id, max_attempts=1,
                )
                wake_id = store.insert_wake(conn, assignment_id, fired_by="time", task_id=task_id)
                found = caller.classify(conn, task_id=task_id, user_id="alice")
                assert found == caller.Wake(task_id=task_id, assignment_id=assignment_id, wake_id=wake_id)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


class TestRefusals:
    def test_a_disabled_skill(self, config, turn, monkeypatch):
        config.disabled_skills = ["assignment"]
        code, out = _run("list")
        assert (code, out["error"]) == (1, "feature_disabled")

    def test_not_an_admin(self, config, monkeypatch):
        monkeypatch.setenv("ISTOTA_USER_ID", "carol")
        code, out = _run("list")
        assert (code, out["error"]) == (1, "not_admin")

    def test_withheld_scopes(self, config, turn, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "files,memory")
        code, out = _run("list")
        assert (code, out["error"]) == (1, "not_a_user_turn")

    def _wake(self, config, turn, monkeypatch) -> int:
        assignment_id = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="assignment",
                               assignment_id=assignment_id, max_attempts=1)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        return assignment_id

    def _reach(self, config):
        from istota.rooms import scopes as room_scopes
        from istota.skills.skills import _load_context

        index = _load_context()["skill_index"]
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, int(os.environ["ISTOTA_TASK_ID"]))
            return room_scopes.reach_for_task(conn, task, skill_index=index), index

    def test_a_limited_wake_is_not_refused_for_the_skills_it_lost(self, config, turn, monkeypatch):
        assignment_id = self._wake(config, turn, monkeypatch)
        reach, _ = self._reach(config)
        assert reach.egress_withheld, "the wake must be a limited one for this to mean anything"
        assert not reach.restricted
        # What the proxy puts in the CLI's environment.
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", ",".join(sorted(reach.withheld)))
        assert _run("show", str(assignment_id))[0] == 0

    def test_a_skill_granted_during_the_wake_does_not_refuse_it(self, config, turn, monkeypatch):
        from istota.rooms import egress

        assignment_id = self._wake(config, turn, monkeypatch)
        reach, index = self._reach(config)
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", ",".join(sorted(reach.withheld)))
        granted = sorted(reach.egress_withheld)[0]
        with db.get_db(config.db_path) as conn:
            egress.add_grant(conn, "alice", f"assignment:{assignment_id}", f"skill:{granted}",
                             decided_via="web", skill_index=index)
        assert _run("show", str(assignment_id))[0] == 0

    def test_a_guests_turn(self, config, turn, monkeypatch):
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET guest_participant_id = 1 WHERE id = ?", (turn,))
        code, out = _run("list")
        assert code == 1
        assert out["error"] == "feature_disabled"

    def test_a_correspondents_turn(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="email")
            db.mark_email_processed(conn, "uid-them", "stranger@example.com", user_id="alice",
                                    task_id=task_id, routing_method="plus_address")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assert self._reach(config)[0].author == "correspondent"
        code, out = _run("list")
        assert code == 1
        assert out["error"] == "feature_disabled"

    def test_a_task_nobody_asked_in_a_shared_room(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            room = db.create_web_chat_room(conn, "alice", "Family")
            db.add_room_member(conn, room.token, "bob")
            task_id = _running(conn, user_id="alice", source_type="subtask",
                               conversation_token=room.token)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assert self._reach(config)[0].restricted
        code, out = _run("list")
        assert code == 1
        assert out["error"] == "feature_disabled"

    def test_a_correspondents_turn_allowed_the_skill(self, config, monkeypatch):
        # The one posture that passes `_guard_skill`, so only the restricted read refuses it.
        user_profiles.ensure_profile(config.db_path, "alice")
        user_profiles.update_profile(config.db_path, "alice", correspondent_scopes=["assignment"])
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="email")
            db.mark_email_processed(conn, "uid-them", "stranger@example.com", user_id="alice",
                                    task_id=task_id, routing_method="plus_address")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        code, out = _run("list")
        assert (code, out["error"]) == (1, "not_a_user_turn")

    def test_an_sms_turn_is_restricted_and_passes_the_restricted_read(self, config, monkeypatch):
        # #1127: a weak turn withholds all but its allowlist, `assignment`
        # included in it, and stays the user's own; `_require_user_turn` then
        # holds it to the weak verbs (`TestWeakSurface`).
        task_id, _ = _phone_turn(config, "sms")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        reach = self._reach(config)[0]
        assert (reach.restricted, reach.weak, reach.author) == (True, True, "own")
        assert _run("list")[0] == 0

    def test_the_environment_alone_with_no_task_still_refuses(self, config, monkeypatch):
        monkeypatch.setenv("ISTOTA_WITHHELD_SCOPES", "browse")
        code, out = _run("list")
        assert (code, out["error"]) == (1, "not_a_user_turn")

    def test_a_user_turn_verb_from_no_task(self, config):
        code, out = _run(*CREATE)
        assert (code, out["error"]) == (1, "not_a_user_turn")
        assert "message" in out

    def test_a_user_turn_verb_from_an_email_task(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="email")
            # The user's own mail: a correspondent's has no such skill at all.
            db.mark_email_processed(conn, "uid-own", "alice@example.com", user_id="alice",
                                    task_id=task_id, routing_method="sender_match")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        code, out = _run(*CREATE)
        assert (code, out["error"]) == (1, "not_a_user_turn")

    def test_a_wake_cannot_use_a_user_turn_verb(self, config, turn, monkeypatch):
        assignment_id = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="assignment",
                               assignment_id=assignment_id, max_attempts=1)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        for argv in (("set", str(assignment_id), "--cadence", "1d"),
                     ("topup", str(assignment_id), "--usd", "5"),
                     ("note", str(assignment_id), "hi"),
                     ("close", str(assignment_id), "--completed")):
            code, out = _run(*argv)
            assert (code, out["error"]) == (1, "not_a_user_turn"), argv
        # The read verbs answer a wake.
        assert _run("show", str(assignment_id))[0] == 0

    def test_the_not_a_user_turn_message_names_whatsapp(self, config):
        code, out = _run(*CREATE)
        assert (code, out["error"]) == (1, "not_a_user_turn")
        assert "web, Talk or WhatsApp" in out["message"]

    def test_another_users_assignment_is_not_found(self, config, turn, monkeypatch):
        bobs_turn = _web_turn(config, user_id="bob")
        monkeypatch.setenv("ISTOTA_USER_ID", "bob")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(bobs_turn))
        bobs = _create()["assignment"]
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(turn))
        for ident in (str(bobs["id"]), bobs["slug"]):
            for argv in (("show", ident), ("pause", ident), ("note", ident, "x")):
                code, out = _run(*argv)
                assert (code, out["error"]) == (1, "not_found"), argv
        assert _run("list")[1]["assignments"] == []


# ---------------------------------------------------------------------------
# A weak surface: SMS may read and pause, nothing else
# ---------------------------------------------------------------------------


class TestWeakSurface:
    @pytest.fixture
    def sleeping(self, config, turn, monkeypatch) -> int:
        """An activated assignment, then an SMS turn as the calling task."""
        assignment_id = _create()["assignment"]["id"]
        _state(config, assignment_id, "sleeping")
        task_id, _ = _phone_turn(config, "sms")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        return assignment_id

    def test_pause_list_and_show_work_by_sms(self, config, sleeping):
        assert _run("list")[0] == 0
        assert _run("show", str(sleeping))[0] == 0
        code, out = _run("pause", str(sleeping))
        assert code == 0, out
        assert _get(config, sleeping).state == "paused"

    def test_every_other_user_turn_verb_is_refused_by_sms(self, config, sleeping):
        ident = str(sleeping)
        verbs = (
            CREATE,
            ("set", ident, "--cadence", "1d"),
            ("item", "add", ident, "--text", "Picked one", "--kind", "confirmed"),
            ("item", "remove", ident, "1"),
            ("item", "confirm", ident, "1"),
            ("frozen", "add", ident, "--name", "ceiling", "--value", "12000 USD"),
            ("frozen", "remove", ident, "1"),
            ("activate", ident),
            ("resume", ident),
            ("abandon", ident),
            ("wake", ident),
            ("topup", ident, "--usd", "5"),
            ("note", ident, "Acme called"),
            ("handoff", "done", ident, "1", "--report", "sent the form"),
            ("close", ident, "--completed"),
            ("home", ident, "here"),
        )
        before = _get(config, sleeping)
        for argv in verbs:
            code, out = _run(*argv)
            assert (code, out["error"]) == (1, "weak_surface"), argv
            assert "web, Talk or WhatsApp" in out["message"], argv
        assert _get(config, sleeping) == before
        assert _inbox(config, sleeping) == []

    def test_whatsapp_is_not_held_to_the_sms_limit(self, config, sleeping, monkeypatch):
        task_id, _ = _phone_turn(config, "whatsapp")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        code, out = _run("note", str(sleeping), "Acme called")
        assert code == 0, out
        assert [event.kind for event in _inbox(config, sleeping)] == ["user_note"]


class TestHome:
    """`home <id> here|whatsapp|sms|none`: where the assignment's notices go."""

    def _changes(self, config, assignment_id) -> list:
        with db.get_db(config.db_path) as conn:
            return [e.payload for e in store.list_events(conn, assignment_id)
                    if e.kind == "home_room_changed"]

    def test_here_from_web_sets_it_on_a_draft(self, config, turn):
        assignment_id = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            room = db.get_task(conn, turn).conversation_token
        code, out = _run("home", str(assignment_id), "here")
        assert code == 0, out
        assert out["home_room"] == {"token": room, "surface": "web"}
        assert _get(config, assignment_id).home_room == room
        assert self._changes(config, assignment_id) == [{"from": None, "to": room}]

    def test_none_clears_it(self, config, turn):
        assignment_id = _create()["assignment"]["id"]
        assert _run("home", str(assignment_id), "here")[0] == 0
        room = _get(config, assignment_id).home_room
        code, out = _run("home", str(assignment_id), "none")
        assert code == 0, out
        assert out["home_room"] is None
        assert _get(config, assignment_id).home_room is None
        assert self._changes(config, assignment_id)[-1] == {"from": room, "to": None}

    def test_whatsapp_names_the_users_own_chat(self, config, turn, monkeypatch):
        assignment_id = _create()["assignment"]["id"]
        _, chat = _phone_turn(config, "whatsapp")
        code, out = _run("home", str(assignment_id), "whatsapp")
        assert code == 0, out
        assert out["home_room"] == {"token": chat, "surface": "whatsapp"}
        assert _get(config, assignment_id).home_room == chat

    def test_the_pages_choices_include_the_users_own_phone_chats(self, config, turn):
        from istota.assignments import view

        _, chat = _phone_turn(config, "whatsapp")
        _, sms = _phone_turn(config, "sms")
        with db.get_db(config.db_path) as conn:
            web = db.get_task(conn, turn).conversation_token
            choices = {c["token"]: c["surface"] for c in view.home_room_choices(conn, "alice")}
        assert choices == {web: "web", chat: "whatsapp", sms: "sms"}

    def test_sms_with_no_sms_chat_is_refused(self, config, turn):
        assignment_id = _create()["assignment"]["id"]
        code, out = _run("home", str(assignment_id), "sms")
        assert (code, out["error"]) == (1, "no_home_room")
        assert _get(config, assignment_id).home_room is None

    def test_here_with_no_room_is_refused(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="cli")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assignment_id = _create()["assignment"]["id"]
        code, out = _run("home", str(assignment_id), "here")
        assert (code, out["error"]) == (1, "no_home_room")

    def test_a_chat_another_member_reads_is_refused(self, config, turn):
        assignment_id = _create()["assignment"]["id"]
        _, chat = _phone_turn(config, "whatsapp")
        with db.get_db(config.db_path) as conn:
            db.add_room_member(conn, chat, "bob")
        code, out = _run("home", str(assignment_id), "whatsapp")
        assert (code, out["error"]) == (1, "no_home_room")
        assert _get(config, assignment_id).home_room is None

    def test_a_completed_assignment_is_bad_state(self, config, turn):
        assignment_id = _create()["assignment"]["id"]
        _state(config, assignment_id, "completed")
        code, out = _run("home", str(assignment_id), "here")
        assert (code, out["error"]) == (1, "bad_state")
        assert _get(config, assignment_id).home_room is None


# ---------------------------------------------------------------------------
# Drafting
# ---------------------------------------------------------------------------


class TestCreateAndSet:
    def test_create_writes_a_draft_and_its_directory(self, config, turn):
        out = _create("--deadline", "2099-12-01", "--cadence", "12h")
        a = out["assignment"]
        assert a["state"] == "draft"
        assert a["slug"] == "heat-pump-quotes"
        assert a["deadline"] == "2099-12-01T23:59:59.999Z"
        assert a["cadence_minutes"] == 720
        assert a["budget"] == {"max_cost_usd": 20.0, "max_wakes": 40, "per_wake_minutes": 20, "per_wake_turns": 60}
        assert "Default check-in every 12h." in out["charter"]
        assert out["directory_written"] is True
        folder = config.workspace_root("alice") / config.bot_dir_name / "assignments" / "heat-pump-quotes"
        assert (folder / "SCRATCHPAD.md").is_file()
        assert "# Heat pump quotes" in (folder / "CHARTER.md").read_text()
        with db.get_db(config.db_path) as conn:
            assert [e.kind for e in store.list_events(conn, a["id"])] == ["created"]
        # A second one with the same title takes the next slug.
        assert _create()["assignment"]["slug"] == "heat-pump-quotes-2"

    def test_a_deadline_time_with_no_offset_is_in_the_users_timezone(self, config, turn):
        out = _create("--deadline", "2099-06-01T09:00")
        assert out["assignment"]["deadline"] == "2099-06-01T13:00:00.000Z"

    @pytest.mark.parametrize("extra, code", [
        (("--budget-usd", "500"), "over_ceiling"),
        (("--max-wakes", "100000"), "over_ceiling"),
        (("--deadline", "2001-01-01"), "deadline_passed"),
        (("--cadence", "soon"), "invalid_duration"),
        (("--cadence", "5m"), "invalid_charter"),
        (("--effort", "extreme"), "invalid_charter"),
    ])
    def test_create_refusals(self, config, turn, extra, code):
        status, out = _run(*CREATE, *extra)
        assert (status, out["error"]) == (1, code)
        assert _run("list")[1]["assignments"] == []

    def test_set_on_a_draft_changes_the_charter_and_writes_no_inbox_event(self, config, turn):
        a = _create()["assignment"]
        code, out = _run("set", a["slug"], "--budget-usd", "30", "--goal", "Four quotes.", "--no-auto-complete")
        assert code == 0, out
        assert out["changed"] == ["auto_complete", "budget", "goal"]
        assert out["assignment"]["budget"]["max_cost_usd"] == 30.0
        assert out["assignment"]["budget"]["max_wakes"] == 40
        assert "Four quotes." in out["charter"]
        assert _inbox(config, a["id"]) == []

    def test_set_after_activation_tells_the_next_wake(self, config, turn):
        a = _create()["assignment"]
        _state(config, a["id"], "sleeping")
        code, out = _run("set", str(a["id"]), "--cadence", "1d")
        assert code == 0, out
        [event] = _inbox(config, a["id"])
        assert event.kind == "charter_change" and event.trusted
        assert "every 6h" in event.payload["before"] and "every 1d" in event.payload["after"]

    def test_set_with_nothing_and_on_a_closed_assignment(self, config, turn):
        a = _create()["assignment"]
        assert _run("set", str(a["id"]))[1]["error"] == "invalid_input"
        _state(config, a["id"], "abandoned")
        code, out = _run("set", str(a["id"]), "--title", "New")
        assert (code, out["error"], out["state"]) == (1, "bad_state", "abandoned")
        assert _get(config, a["id"]).title == "Heat pump quotes"


class TestItemsAndFrozen:
    def test_item_add_remove_and_the_checks(self, config, turn):
        a = _create()["assignment"]["id"]
        code, out = _run(
            "item", "add", str(a), "--text", "Three quotes", "--kind", "mechanical",
            "--check", "csv_columns", "--file", "quotes.csv", "--columns", "source, date", "--min-rows", "3",
        )
        assert code == 0, out
        assert "(check: csv_columns quotes.csv source,date; min 3 rows)" in out["charter"]
        mechanical = out["item_id"]
        code, out = _run("item", "add", str(a), "--text", "Picked one", "--kind", "confirmed")
        assert code == 0
        assert "2. [confirmed] Picked one" in out["charter"]
        assert _run("item", "remove", str(a), str(mechanical))[0] == 0
        with db.get_db(config.db_path) as conn:
            assert [i.text for i in store.list_items(conn, a)] == ["Picked one"]
        assert _run("item", "remove", str(a), str(mechanical))[1]["error"] == "not_found"

    @pytest.mark.parametrize("argv", [
        ("--kind", "mechanical"),
        ("--kind", "confirmed", "--check", "contains", "--file", "a.md", "--text-match", "x"),
        ("--kind", "mechanical", "--check", "file_parses", "--file", "../x.csv", "--format", "csv"),
        ("--kind", "mechanical", "--check", "csv_columns", "--file", "a.csv", "--columns", "a", "--format", "csv"),
        ("--kind", "confirmed", "--file", "a.csv"),
    ])
    def test_bad_validator_specs(self, config, turn, argv):
        a = _create()["assignment"]["id"]
        code, out = _run("item", "add", str(a), "--text", "x", *argv)
        assert (code, out["error"]) == (1, "invalid_validator")

    def test_item_confirm(self, config, turn):
        a = _create()["assignment"]["id"]
        mechanical = _run("item", "add", str(a), "--text", "m", "--kind", "mechanical",
                          "--check", "contains", "--file", "a.md", "--text-match", "done")[1]["item_id"]
        confirmed = _run("item", "add", str(a), "--text", "c", "--kind", "confirmed")[1]["item_id"]
        assert _run("item", "confirm", str(a), str(mechanical))[1]["error"] == "bad_state"
        _state(config, a, "sleeping")
        code, out = _run("item", "confirm", str(a), str(confirmed))
        assert code == 0
        assert out["item"] == {"id": confirmed, "status": "confirmed"}
        assert [(e.kind, e.trusted) for e in _inbox(config, a)] == [("item_confirmed", True)]

    def test_frozen_add_and_remove(self, config, turn):
        a = _create()["assignment"]["id"]
        code, out = _run("frozen", "add", str(a), "--name", "price_ceiling", "--value", "1200 USD")
        assert code == 0
        assert "- price_ceiling: 1200 USD" in out["charter"]
        dup = _run("frozen", "add", str(a), "--name", "price_ceiling", "--value", "1300 USD")[1]
        assert dup["error"] == "invalid_charter"
        assert _run("frozen", "remove", str(a), str(out["frozen_id"]))[0] == 0
        assert "None." in _run("show", str(a))[1]["charter"]


# ---------------------------------------------------------------------------
# State verbs
# ---------------------------------------------------------------------------


class TestStateVerbs:
    def test_pause_resume_abandon(self, config, turn):
        a = _create()["assignment"]["id"]
        assert _run("pause", str(a))[1]["state"] == "draft"  # bad_state carries the state
        _state(config, a, "sleeping")
        code, out = _run("pause", str(a))
        assert (code, out["assignment"]["state"], out["assignment"]["state_reason"]) == (0, "paused", "user")
        code, out = _run("resume", str(a))
        assert code == 0
        assert out["assignment"]["state"] == "sleeping"
        assert out["assignment"]["next_wake_at"] is not None
        code, out = _run("abandon", str(a), "--reason", "bought one")
        assert (out["assignment"]["state"], out["assignment"]["state_reason"]) == ("abandoned", "bought one")
        assert out["assignment"]["closed_at"] is not None
        assert _run("abandon", str(a))[1]["error"] == "bad_state"
        with db.get_db(config.db_path) as conn:
            kinds = [e.kind for e in store.list_events(conn, a)]
        assert kinds == ["created", "paused", "resumed", "abandoned"]

    def test_reopen_a_completed_assignment(self, config, turn):
        a = _create()["assignment"]["id"]
        assert _run("reopen", str(a))[1]["error"] == "bad_state"
        _state(config, a, "completed")
        code, out = _run("reopen", str(a))
        assert (code, out["assignment"]["state"], out["assignment"]["state_reason"]) == (0, "paused", "user")

    def test_a_draft_can_be_abandoned(self, config, turn):
        a = _create()["assignment"]["id"]
        assert _run("abandon", str(a))[1]["assignment"]["state"] == "abandoned"

    def test_resume_past_the_active_limit(self, config, turn):
        config.assignments.max_active_per_user = 1
        a = _create()["assignment"]["id"]
        b = _create()["assignment"]["id"]
        _state(config, a, "sleeping")
        _state(config, b, "paused", reason="user")
        code, out = _run("resume", str(b))
        assert (code, out["error"]) == (1, "too_many_active")

    def test_resume_refused_while_the_budget_is_spent(self, config, turn):
        a = _create("--max-wakes", "1")["assignment"]["id"]
        _state(config, a, "paused", reason="budget")
        with db.get_db(config.db_path) as conn:
            store.insert_wake(conn, a, fired_by="time")
        assert _run("resume", str(a))[1]["error"] == "bad_state"

    def test_wake_requests_a_wake_without_creating_one(self, config, turn):
        a = _create()["assignment"]["id"]
        assert _run("wake", str(a))[1]["error"] == "bad_state"
        _state(config, a, "sleeping")
        code, out = _run("wake", str(a))
        assert code == 0
        assert out["assignment"]["next_wake_at"] is not None
        [event] = _inbox(config, a)
        assert (event.kind, event.trusted, event.payload["text"]) == ("user_note", True, "wake requested by the user")
        with db.get_db(config.db_path) as conn:
            assert store.count_wakes(conn, a) == 0

    def test_wake_on_a_proposed_completion_is_refused(self, config, turn):
        a = _create()["assignment"]["id"]
        _state(config, a, "waiting", waiting_on=["completion"])
        assert _run("wake", str(a))[1]["error"] == "bad_state"

    def test_topup_raises_the_cap_and_lifts_a_budget_pause(self, config, turn):
        a = _create("--max-wakes", "1")["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            store.insert_wake(conn, a, fired_by="time")
            store.update_assignment(conn, a, budget_low_sent=True)
            store.set_state(conn, a, "paused", reason="budget")
        assert _run("topup", str(a), "--usd", "100")[1]["error"] == "over_ceiling"
        code, out = _run("topup", str(a), "--wakes", "5")
        assert code == 0, out
        assert out["assignment"]["budget"]["max_wakes"] == 6
        assert out["assignment"]["state"] == "sleeping"
        assert "6 wakes" in out["charter"]
        assigned = _get(config, a)
        assert assigned.budget_low_sent is False and assigned.next_wake_at is not None
        assert [e.kind for e in _inbox(config, a)] == ["charter_change"]

    def test_note_and_handoff_done(self, config, turn):
        a = _create()["assignment"]["id"]
        _state(config, a, "waiting", waiting_on=["user"])
        with db.get_db(config.db_path) as conn:
            action = store.insert_action(conn, a, text="Photograph the label", report_spec="the photo")
        code, out = _run("note", str(a), "Acme called, visit Tuesday")
        assert code == 0
        code, out = _run("handoff", "done", str(a), str(action), "--report", "photo is in the inbox")
        assert code == 0
        assert out["handoff"] == {"id": action, "status": "done"}
        assert _run("handoff", "done", str(a), str(action), "--report", "again")[1]["error"] == "bad_state"
        assert _run("handoff", "done", str(a), "999", "--report", "x")[1]["error"] == "not_found"
        events = _inbox(config, a)
        assert [(e.kind, e.trusted) for e in events] == [("user_note", True), ("handoff_done", True)]
        assert events[1].payload == {"action_id": action, "step": "Photograph the label",
                                     "report": "photo is in the inbox"}
        assert _run("note", str(a), "  ")[1]["error"] == "invalid_input"

    def test_close_confirms_or_rejects_a_proposed_completion(self, config, turn):
        a = _create()["assignment"]["id"]
        _run("item", "add", str(a), "--text", "picked", "--kind", "confirmed")
        assert _run("close", str(a), "--completed")[1]["error"] == "bad_state"
        _state(config, a, "waiting", waiting_on=["completion"])
        code, out = _run("close", str(a), "--reject", "the third quote has no capacity")
        assert code == 0
        assert out["assignment"]["state"] == "sleeping"
        assert [e.kind for e in _inbox(config, a)] == ["completion_rejected"]
        _state(config, a, "waiting", waiting_on=["completion"])
        code, out = _run("close", str(a), "--completed")
        assert out["assignment"]["state"] == "completed"
        with db.get_db(config.db_path) as conn:
            assert [i.status for i in store.list_items(conn, a)] == ["confirmed"]


class TestTheUsersDoneNeedsNoWake:
    """ISSUE-853, through the CLI."""

    def test_a_handoff_report_says_a_wake_is_due(self, config, turn):
        a = _create()["assignment"]["id"]
        _state(config, a, "waiting", waiting_on=["user"])
        with db.get_db(config.db_path) as conn:
            action = store.insert_action(conn, a, text="Read the table", report_spec="usable?")
        assert _run("show", str(a))[1]["wake_due"] is None
        code, out = _run("handoff", "done", str(a), str(action), "--report", "usable as is")
        assert code == 0
        assert out["wake_due"] == "inbox"
        assert _run("show", str(a))[1]["wake_due"] == "inbox"

    def test_confirming_the_last_item_completes_it(self, config, turn):
        a = _create()["assignment"]["id"]
        confirmed = _run("item", "add", str(a), "--text", "usable", "--kind", "confirmed")[1]["item_id"]
        _state(config, a, "waiting", waiting_on=["user"])
        code, out = _run("item", "confirm", str(a), str(confirmed))
        assert code == 0
        assert out["assignment"]["state"] == "completed"
        assert out["wake_due"] is None
        assert _inbox(config, a) == []

    def test_a_topup_under_the_floor_says_it_is_still_paused(self, config, turn):
        a = _create("--budget-usd", "1")["assignment"]["id"]
        _state(config, a, "paused", reason="budget")
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, prompt="[assignment wake]", user_id="alice", assignment_id=a)
            wake = store.insert_wake(conn, a, fired_by="time", task_id=task_id)
            store.update_wake(conn, wake, ended_at="2026-10-26T00:00:00Z", outcome="no_next_step")
            _usage(conn, task_id=task_id, assignment_id=a, cost=0.94)
        code, out = _run("topup", str(a), "--usd", "0.5")
        assert code == 0
        assert out["assignment"]["state"] == "paused"
        assert out["still_paused"]["cheapest_wake_usd"] == pytest.approx(0.94)
        assert out["still_paused"]["remaining"]["cost_usd"] == pytest.approx(0.56)

    def test_close_completed_with_no_proposal_names_what_fails(self, config, turn):
        a = _create()["assignment"]["id"]
        mechanical = _run("item", "add", str(a), "--text", "m", "--kind", "mechanical",
                          "--check", "contains", "--file", "a.md", "--text-match", "done")[1]["item_id"]
        _state(config, a, "sleeping")
        code, out = _run("close", str(a), "--completed")
        assert code == 1
        assert out["error"] == "not_met"
        assert str(mechanical) in out["message"]
        assert _get(config, a).state == "sleeping"


# ---------------------------------------------------------------------------
# Read verbs and the ledger
# ---------------------------------------------------------------------------


def _usage(conn, *, task_id, assignment_id, cost, has_totals=True):
    db.insert_task_usage(
        conn,
        usage=BrainUsage(billed_input_tokens=100, output_tokens=10, cost_usd=cost,
                         cost_basis="subscription" if has_totals else "unknown", has_totals=has_totals),
        user_id="alice", brain_kind="native", origin="task", success=True, model="m",
        source_type="assignment", task_id=task_id, assignment_id=assignment_id,
    )


class TestReadVerbs:
    def test_list_by_state(self, config, turn):
        a = _create()["assignment"]["id"]
        _create()
        _state(config, a, "sleeping")
        code, out = _run("list", "--state", "sleeping")
        assert code == 0
        assert [x["id"] for x in out["assignments"]] == [a]
        assert len(_run("list")[1]["assignments"]) == 2

    def test_show_reports_the_ledger_board_handoffs_and_wakes(self, config, turn):
        a = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            for n, (cost, measured) in enumerate(((1.25, True), (0.0, False), (0.5, True)), start=1):
                task_id = db.create_task(conn, prompt="[assignment wake]", user_id="alice",
                                         source_type="assignment", assignment_id=a, max_attempts=1)
                wake = store.insert_wake(conn, a, fired_by="time", task_id=task_id)
                _usage(conn, task_id=task_id, assignment_id=a, cost=cost, has_totals=measured)
                store.update_wake(conn, wake, ended_at=db.iso_utc_now(), outcome="next",
                                  summary=f"wake {n} summary")
            # A wake the brain never wrote a row for, and one that never reached a brain.
            store.update_wake(conn, store.insert_wake(conn, a, fired_by="time", task_id=9999),
                              ended_at=db.iso_utc_now(), outcome="failed")
            store.update_wake(conn, store.insert_wake(conn, a, fired_by="time", task_id=9998),
                              ended_at=db.iso_utc_now(), outcome="not_active")
            store.insert_action(conn, a, text="Call Acme", report_spec="the date")
        code, out = _run("show", "heat-pump-quotes", "--wakes", "2")
        assert code == 0, out
        ledger = out["ledger"]
        assert ledger["cost_usd"] == 1.75
        # The not_active wake is in the timeline but spends no wake (ISSUE-1146).
        assert ledger["wakes"] == 4
        assert ledger["unmeasured_wakes"] == 2
        assert ledger["billed_input_tokens"] == 200
        assert ledger["remaining"] == {"cost_usd": 18.25, "wakes": 36}
        assert [w["seq"] for w in out["wakes"]] == [5, 4]
        assert out["open_handoffs"][0]["text"] == "Call Acme"
        assert out["charter"].startswith("# Heat pump quotes")
        assert "data" in out["notice"]

    def test_totals_count_only_this_assignment(self, config, turn):
        a = _create()["assignment"]["id"]
        b = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            _usage(conn, task_id=None, assignment_id=b, cost=3.0)
            assert budget.totals(conn, a).cost_usd == 0.0
            assert budget.totals(conn, b).cost_usd == 3.0


class TestTheJsonIsUnchanged:
    """The shape the CLI answered before the board moved to `assignments.view`, keys in
    order, so a model reading it sees the same bytes."""

    SUMMARY = [
        "id", "slug", "title", "state", "state_reason", "waiting_on", "deadline", "next_wake_at",
        "cadence_minutes", "budget", "auto_complete", "model", "effort", "directory",
        "created_at", "activated_at", "closed_at",
    ]

    def test_show(self, config, turn):
        a = _create()["assignment"]["id"]
        _run("item", "add", str(a), "--text", "Signed", "--kind", "confirmed")
        _run("frozen", "add", str(a), "--name", "area", "--value", "the house")
        _state(config, a, "sleeping")
        with db.get_db(config.db_path) as conn:
            wake = store.insert_wake(conn, a, fired_by="time")
            store.update_wake(
                conn, wake, ended_at="2026-10-26T00:00:00Z", outcome="next", summary="s" * 2500,
            )
            store.insert_action(conn, a, text="Call Acme", report_spec="the date")
        code, out = _run("show", str(a))
        assert code == 0, out
        assert list(out) == [
            "status", "assignment", "wake_due", "wake_running", "completion_after_wake",
            "charter", "ledger", "items", "frozen",
            "open_handoffs", "wakes", "home_room", "notice",
        ]
        assert out["home_room"] is None
        assert out["status"] == "ok"
        assert list(out["assignment"]) == self.SUMMARY
        assert list(out["ledger"]) == [
            "cost_usd", "wakes", "unmeasured_wakes", "billed_input_tokens", "output_tokens",
            "remaining", "cheapest_wake_usd",
        ]
        assert list(out["items"][0]) == [
            "id", "position", "kind", "text", "status", "detail", "checked_at", "completes",
        ]
        # The one confirmed item of a live assignment: confirming it may complete it.
        assert out["items"][0]["completes"] is True
        assert list(out["frozen"][0]) == ["id", "name", "value"]
        assert list(out["open_handoffs"][0]) == ["id", "text", "report", "due_at", "created_at"]
        assert list(out["wakes"][0]) == [
            "seq", "fired_by", "started_at", "ended_at", "outcome", "cost_usd", "progress_signals",
            "summary", "summary_truncated",
        ]
        assert out["wakes"][0]["summary"] == "s" * 2000
        assert out["wakes"][0]["summary_truncated"] is True

    def test_the_wake_count_is_bounded(self, config, turn):
        a = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            for _ in range(25):
                store.update_wake(
                    conn, store.insert_wake(conn, a, fired_by="time"), ended_at="2026-10-26T00:00:00Z",
                )
        assert len(_run("show", str(a))[1]["wakes"]) == 3
        assert len(_run("show", str(a), "--wakes", "99")[1]["wakes"]) == 20
        assert _run("show", str(a), "--wakes", "0")[1]["wakes"] == []

    def test_list(self, config, turn):
        _create()
        code, out = _run("list")
        assert code == 0, out
        assert list(out) == ["status", "state", "assignments"]
        assert list(out["assignments"][0]) == self.SUMMARY

    def test_topup(self, config, turn):
        a = _create()["assignment"]["id"]
        code, out = _run("topup", str(a), "--usd", "5")
        assert code == 0, out
        assert list(out) == ["status", "assignment", "wake_due", "charter"]
        assert list(out["assignment"]) == self.SUMMARY

    def test_a_state_verb(self, config, turn):
        a = _create()["assignment"]["id"]
        _state(config, a, "sleeping")
        code, out = _run("pause", str(a))
        assert code == 0, out
        assert list(out) == ["status", "assignment", "wake_due"]


class TestLifecycleConcurrency:
    def test_a_stale_writer_sees_the_first_writers_state(self, config, turn):
        a = _create()["assignment"]["id"]
        _state(config, a, "sleeping")
        with db.get_db(config.db_path) as conn:
            lifecycle.pause(conn, a, user_id="alice")
            with pytest.raises(lifecycle.TransitionError) as exc:
                lifecycle.pause(conn, a, user_id="alice")
        assert exc.value.code == "bad_state" and exc.value.state == "paused"


# ---------------------------------------------------------------------------
# The skill itself
# ---------------------------------------------------------------------------


class TestTheSkill:
    def test_the_menu_line_carries_quest(self, config):
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        meta = index["assignment"]
        assert meta.admin_only and meta.cli and not meta.experimental
        assert meta.source_types == ["assignment"]
        menu = build_disclosure_index(["assignment"], index)
        line = next(line for line in menu.splitlines() if "- assignment:" in line)
        assert "quest" in line

    def test_selection_needs_admin_and_no_flag(self, config):
        from istota.skills._loader import eligible_skill_names

        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        assert "assignment" in eligible_skill_names(index, set(), is_admin=True)
        assert "assignment" not in eligible_skill_names(index, set(), is_admin=False)

    def test_the_cli_answers_json_through_the_facade(self, config, turn):
        out = _run("list")
        assert out[0] == 0 and json.dumps(out[1])


def test_durations_parse_both_ways():
    from istota.assignments import charter

    assert [charter.parse_duration_minutes(v) for v in ("30m", "6h", "2D", " 1d ")] == [30, 360, 2880, 1440]
    for bad in ("", "6", "h", "-1h", "0m", "1w", "9999999d"):
        with pytest.raises(charter.CharterError) as exc:
            charter.parse_duration_minutes(bad)
        assert exc.value.code == "invalid_duration"


# ---------------------------------------------------------------------------
# The wake's verbs
# ---------------------------------------------------------------------------


def _open_wake(config, assignment_id, user_id="alice") -> tuple[int, int]:
    """A running wake task of the assignment and its open wake row."""
    _state(config, assignment_id, "active")
    with db.get_db(config.db_path) as conn:
        task_id = _running(conn, user_id=user_id, source_type="assignment", queue="assignment",
                           assignment_id=assignment_id, max_attempts=1)
        wake_id = store.insert_wake(conn, assignment_id, fired_by="time", task_id=task_id)
    return task_id, wake_id


@pytest.fixture
def wake(config, turn, monkeypatch):
    """Alice's assignment A, mid-wake, with the wake's environment set."""
    a = _create("--deadline", "2099-12-01")["assignment"]["id"]
    task_id, wake_id = _open_wake(config, a)
    monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
    monkeypatch.setenv(caller.ASSIGNMENT_ID_VAR, str(a))
    return {"assignment_id": a, "task_id": task_id, "wake_id": wake_id}


def _wake_row(config, wake_id) -> store.Wake:
    with db.get_db(config.db_path) as conn:
        return store.get_wake(conn, wake_id)


def _events(config, assignment_id, kind) -> list[store.Event]:
    with db.get_db(config.db_path) as conn:
        return [e for e in store.list_events(conn, assignment_id) if e.kind == kind]


def _minutes_from_now(iso: str) -> float:
    from datetime import datetime, timezone

    moment = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return (moment - datetime.now(timezone.utc)).total_seconds() / 60


WAKE_VERBS = (
    ("next", "--in", "6h"),
    ("handoff", "photograph the furnace label", "--report", "the photo"),
    ("report", "first quote in"),
    ("attempt", "--target", "acme.example/quote", "--tried", "the web form", "--outcome", "failed"),
    ("complete", "--evidence", "quotes.csv has three rows"),
)


class TestWakeScoping:
    @pytest.mark.parametrize("argv", WAKE_VERBS, ids=[v[0] for v in WAKE_VERBS])
    def test_a_user_turn_is_not_a_wake(self, config, turn, argv):
        a = _create()["assignment"]["id"]
        code, out = _run(*argv, "--assignment", str(a))
        assert (code, out["error"]) == (1, "not_a_wake")

    def test_another_task_of_the_user_is_not_a_wake(self, config, monkeypatch):
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="scheduled")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assert _run("report", "x", "--assignment", "1")[1]["error"] == "not_a_wake"

    @pytest.mark.parametrize("argv", WAKE_VERBS, ids=[v[0] for v in WAKE_VERBS])
    def test_a_wake_of_a_cannot_write_to_b(self, config, turn, wake, monkeypatch, argv):
        monkeypatch.setenv("ISTOTA_TASK_ID", str(turn))
        b = _create()["assignment"]["id"]
        monkeypatch.setenv("ISTOTA_TASK_ID", str(wake["task_id"]))
        code, out = _run(*argv, "--assignment", str(b))
        assert (code, out["error"]) == (1, "wrong_assignment")
        # The environment variable is a default, not authority.
        monkeypatch.setenv(caller.ASSIGNMENT_ID_VAR, str(b))
        code, out = _run(*argv)
        assert (code, out["error"]) == (1, "wrong_assignment")
        with db.get_db(config.db_path) as conn:
            assert store.list_actions(conn, b) == []
            assert store.list_attempts(conn, b) == []
        assert _events(config, b, "report") == []

    def test_the_assignment_defaults_to_the_env_then_the_task_row(self, config, wake, monkeypatch):
        assert _run("report", "one")[0] == 0
        monkeypatch.delenv(caller.ASSIGNMENT_ID_VAR)
        assert _run("report", "two")[0] == 0
        slug = _get(config, wake["assignment_id"]).slug
        assert _run("report", "three", "--assignment", slug)[0] == 0
        texts = [e.payload["text"] for e in _events(config, wake["assignment_id"], "report")]
        assert texts == ["one", "two", "three"]

    def test_another_users_assignment_is_not_found(self, config, wake, monkeypatch):
        bobs_turn = _web_turn(config, user_id="bob")
        monkeypatch.setenv("ISTOTA_USER_ID", "bob")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(bobs_turn))
        bobs = _create()["assignment"]["id"]
        monkeypatch.setenv("ISTOTA_USER_ID", "alice")
        monkeypatch.setenv("ISTOTA_TASK_ID", str(wake["task_id"]))
        assert _run("report", "x", "--assignment", str(bobs))[1]["error"] == "not_found"

    def test_an_ended_wake_writes_nothing(self, config, wake):
        with db.get_db(config.db_path) as conn:
            store.update_wake(conn, wake["wake_id"], ended_at=db.iso_utc_now(), outcome="failed")
        for argv in WAKE_VERBS:
            code, out = _run(*argv)
            assert (code, out["error"]) == (1, "not_a_wake"), argv
        assert _wake_row(config, wake["wake_id"]).next_request is None

    def test_a_wake_task_with_no_wake_row_is_not_a_wake(self, config, turn, monkeypatch):
        a = _create()["assignment"]["id"]
        with db.get_db(config.db_path) as conn:
            task_id = _running(conn, user_id="alice", source_type="assignment",
                               assignment_id=a, max_attempts=1)
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        assert _run("report", "x")[1]["error"] == "not_a_wake"


class TestNext:
    def test_in_records_the_request_on_the_wake_row(self, config, wake):
        code, out = _run("next", "--in", "6h", "--progress", "two quotes in")
        assert code == 0, out
        row = _wake_row(config, wake["wake_id"])
        request = row.next_request
        assert (request["mode"], request["requested"], request["clamped"]) == ("in", "6h", None)
        assert 355 < _minutes_from_now(request["wake_at"]) <= 360
        assert row.progress_note == "two quotes in"
        assert out["next"] == request
        # A request, not a decision: the state and the wake's end are finish_wake's.
        assert _get(config, wake["assignment_id"]).state == "active"
        assert row.ended_at is None and row.outcome is None

    def test_in_below_the_floor_is_clamped(self, config, wake):
        _run("next", "--in", "1m")
        request = _wake_row(config, wake["wake_id"]).next_request
        floor = config.assignments.min_wake_interval_minutes
        assert request["clamped"] == "floor"
        assert floor - 1 < _minutes_from_now(request["wake_at"]) <= floor

    def test_at_past_the_deadline_is_clamped_to_it(self, config, wake):
        _run("next", "--at", "2100-06-01T09:00:00Z")
        request = _wake_row(config, wake["wake_id"]).next_request
        assert request["clamped"] == "deadline"
        assert request["wake_at"] == _get(config, wake["assignment_id"]).deadline

    def test_at_with_no_offset_is_the_users_timezone(self, config, wake):
        _run("next", "--at", "2099-01-15T09:00")
        request = _wake_row(config, wake["wake_id"]).next_request
        assert (request["mode"], request["wake_at"]) == ("at", "2099-01-15T14:00:00.000Z")

    def test_wait_user_and_the_last_call_wins(self, config, wake):
        _run("next", "--in", "2h", "--progress", "first")
        _run("next", "--wait", "user")
        row = _wake_row(config, wake["wake_id"])
        assert row.next_request["mode"] == "wait" and row.next_request["wait"] == "user"
        assert row.next_request["wake_at"] is None
        assert row.progress_note is None

    @pytest.mark.parametrize("argv,code", [
        (("next", "--in", "soon"), "invalid_duration"),
        (("next", "--at", "tomorrow"), "invalid_input"),
        (("next", "--at", "2099-01-15"), "invalid_input"),
    ])
    def test_bad_times(self, config, wake, argv, code):
        assert _run(*argv)[1]["error"] == code
        assert _wake_row(config, wake["wake_id"]).next_request is None

    def test_one_of_in_at_or_wait_is_required(self, config, wake):
        assert _run("next")[0] != 0
        assert _run("next", "--in", "1h", "--wait", "user")[0] != 0


class TestHandoffReportAttemptComplete:
    def test_handoff_writes_an_open_action_and_an_event(self, config, wake):
        code, out = _run("handoff", "photograph the furnace label", "--report", "the photo",
                         "--due", "2099-02-01")
        assert code == 0, out
        with db.get_db(config.db_path) as conn:
            (action,) = store.list_actions(conn, wake["assignment_id"])
        assert (action.kind, action.status, action.wake_id) == ("handoff", "open", wake["wake_id"])
        assert (action.text, action.report_spec) == ("photograph the furnace label", "the photo")
        assert action.due_at == "2099-02-01T23:59:59.999Z"
        assert out["handoff"]["id"] == action.id
        (event,) = _events(config, wake["assignment_id"], "handoff_created")
        assert (event.actor, event.wake_id, event.payload["action_id"]) == (
            "assignment", wake["wake_id"], action.id,
        )

    def test_the_user_reports_a_wakes_handoff_done(self, config, turn, wake, monkeypatch):
        action_id = _run("handoff", "call the insurer", "--report", "the reference")[1]["handoff"]["id"]
        monkeypatch.setenv("ISTOTA_TASK_ID", str(turn))
        code, out = _run("handoff", "done", str(wake["assignment_id"]), str(action_id),
                         "--report", "ref 88412")
        assert code == 0, out
        assert out["handoff"] == {"id": action_id, "status": "done"}
        # The user's spelling from a wake is still a user-turn verb.
        monkeypatch.setenv("ISTOTA_TASK_ID", str(wake["task_id"]))
        code, out = _run("handoff", "done", str(wake["assignment_id"]), str(action_id), "--report", "x")
        assert out["error"] == "not_a_user_turn"

    def _folder(self, config, assignment_id):
        with db.get_db(config.db_path) as conn:
            assignment = store.get_assignment(conn, assignment_id)
        folder = config.workspace_root("alice") / config.bot_dir_name / assignment.dir_relpath
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def test_handoff_records_the_files_it_names(self, config, wake):
        folder = self._folder(config, wake["assignment_id"])
        (folder / "options.csv").write_text("a,b\n")
        (folder / "data").mkdir()
        (folder / "data" / "notes.md").write_text("x")
        code, out = _run("handoff", "pick one", "--report", "the row",
                         "--file", "options.csv", "--file", "data/notes.md", "--file", "options.csv")
        assert code == 0, out
        (event,) = _events(config, wake["assignment_id"], "handoff_created")
        assert event.payload["files"] == ["options.csv", "data/notes.md"]

    def test_report_records_the_files_it_names(self, config, wake):
        (self._folder(config, wake["assignment_id"]) / "plan.md").write_text("# Plan\n")
        code, out = _run("report", "plan drafted", "--file", "plan.md")
        assert code == 0, out
        (event,) = _events(config, wake["assignment_id"], "report")
        assert event.payload == {"text": "plan drafted", "files": ["plan.md"]}

    def test_a_file_outside_the_folder_is_refused_at_handoff(self, config, wake, tmp_path):
        folder = self._folder(config, wake["assignment_id"])
        outside = config.workspace_root("alice") / "elsewhere.csv"
        outside.write_text("secret")
        (folder / "linked.csv").symlink_to(outside)
        (folder / "dir").mkdir()
        for name in ("missing.csv", "../elsewhere.csv", str(outside), "linked.csv", "dir", "a//b"):
            code, out = _run("handoff", "pick one", "--report", "x", "--file", name)
            assert out["error"] == "invalid_input", (name, out)
        with db.get_db(config.db_path) as conn:
            assert store.list_actions(conn, wake["assignment_id"]) == []

    def test_a_file_outside_the_folder_is_refused_at_report(self, config, wake):
        self._folder(config, wake["assignment_id"])
        code, out = _run("report", "done", "--file", "../x.md")
        assert out["error"] == "invalid_input"
        assert _events(config, wake["assignment_id"], "report") == []

    def test_a_quoted_step_starting_with_done_is_a_handoff(self, config, wake):
        code, out = _run("handoff", "done 4 7", "--report", "x")
        assert code == 0, out
        with db.get_db(config.db_path) as conn:
            assert [a.text for a in store.list_actions(conn, wake["assignment_id"])] == ["done 4 7"]

    @pytest.mark.parametrize("argv,code", [
        (("handoff", "  ", "--report", "x"), "invalid_input"),
        (("handoff", "step", "--report", " "), "invalid_input"),
        (("handoff", "step", "--report", "x", "--due", "2000-01-01"), "invalid_input"),
        (("handoff", "step", "--report", "x", "--due", "soon"), "invalid_input"),
        (("report", ""), "invalid_input"),
        (("report", "x" * 5000), "invalid_input"),
        (("attempt", "--target", "", "--tried", "x", "--outcome", "ok"), "invalid_input"),
        (("complete", "--evidence", " "), "invalid_input"),
    ])
    def test_bad_input(self, config, wake, argv, code):
        assert _run(*argv)[1]["error"] == code

    def test_handoff_and_report_refused_once_the_assignment_is_closed(self, config, wake):
        _state(config, wake["assignment_id"], "abandoned")
        assert _run("handoff", "x", "--report", "y")[1]["error"] == "bad_state"
        assert _run("report", "x")[1]["error"] == "bad_state"
        # The wake's own record still lands, for finish_wake to read.
        assert _run("next", "--in", "6h")[0] == 0
        assert _run("attempt", "--target", "t", "--tried", "x", "--outcome", "ok")[0] == 0

    def test_report_is_an_event_for_the_user(self, config, wake):
        code, out = _run("report", "first written quote received")
        assert code == 0, out
        (event,) = _events(config, wake["assignment_id"], "report")
        assert (event.actor, event.wake_id, event.payload) == (
            "assignment", wake["wake_id"], {"text": "first written quote received"},
        )
        assert out["event_id"] == event.id

    def test_attempt_rows_carry_the_wake(self, config, wake):
        for outcome in ("failed", "partial"):
            code, out = _run("attempt", "--target", "acme.example/quote", "--tried", "web form",
                             "--outcome", outcome)
            assert code == 0, out
        with db.get_db(config.db_path) as conn:
            rows = store.list_attempts(conn, wake["assignment_id"])
        assert [(r.outcome, r.wake_id, r.target) for r in rows] == [
            ("partial", wake["wake_id"], "acme.example/quote"),
            ("failed", wake["wake_id"], "acme.example/quote"),
        ]
        assert _run("attempt", "--target", "t", "--tried", "x", "--outcome", "maybe")[0] == 2

    def test_complete_records_the_evidence_and_the_last_call_wins(self, config, wake):
        _run("complete", "--evidence", "first")
        code, out = _run("complete", "--evidence", "quotes.csv has three rows")
        assert code == 0, out
        row = _wake_row(config, wake["wake_id"])
        assert row.complete_request == "quotes.csv has three rows"
        assert row.outcome is None
        assert _get(config, wake["assignment_id"]).state == "active"
        assert len(_events(config, wake["assignment_id"], "complete_requested")) == 2

    def test_a_failing_wakes_writes_are_already_in_the_db(self, config, wake):
        """Written directly, not deferred: nothing waits for the task to succeed."""
        _run("next", "--wait", "user")
        _run("handoff", "sign the form", "--report", "a photo of the signed page")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (wake["task_id"],))
            assert store.get_wake(conn, wake["wake_id"]).next_request["mode"] == "wait"
            assert len(store.list_actions(conn, wake["assignment_id"], status="open")) == 1

