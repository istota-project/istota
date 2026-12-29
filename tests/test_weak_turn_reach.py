"""A weak-surface turn (SMS) runs at a narrow reach (#1127, Stage 1).

`rooms.scopes.is_weak_turn` reads the surface table through the task's
`parent_task_id` chain; `reach_for_task` gives such a turn everything but
`WEAK_TURN_DEFAULT_SCOPES`, with author ``own``, no vault and no recalled
memory, and `USER.md` and overlays still loaded. The end of the file drives an
SMS task through `execute_task`, with the harness `test_email_thread_reach.py`
uses, so each seam is read off what the brain and the skill proxy were handed;
a WhatsApp task in the same harness is the control.
"""

from __future__ import annotations

import dataclasses
import sqlite3
from unittest.mock import patch

import pytest

from istota import db
from istota.executor import _weak_turn_line
from istota.rooms import scopes as room_scopes
from istota.rooms.scopes import (
    WEAK_TURN_DEFAULT_SCOPES,
    CorrespondentAllowance,
    Reach,
)
from istota.skills._types import SkillMeta
from istota.transport.sms import sms_conversation_token
from istota.transport.whatsapp import whatsapp_conversation_token

from . import test_email_thread_reach as _thread
from .test_shared_room_restriction import _binds, _user_dir

config = _thread.config
_bwrap_flag_cache = _thread._bwrap_flag_cache


def _index(*private: str, safe: tuple[str, ...] = ()) -> dict[str, SkillMeta]:
    out = {
        name: SkillMeta(name=name, description="x", shared_room="private", egress="local")
        for name in private
    }
    for name in safe:
        out[name] = SkillMeta(name=name, description="x", shared_room="safe", egress="local")
    return out


INDEX = _index(
    "assignment", "calendar", "markets", "skills", "transcribe", "whisper", "webui",
    "email", "wallet", "location", "memory_search", "reminders", "browse",
    safe=("untrusted_input",),
)


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _task(conn, source_type, *, token=None, parent=None, **kw) -> db.Task:
    task_id = db.create_task(
        conn, prompt="what is on tomorrow?", user_id="alice", source_type=source_type,
        conversation_token=token, parent_task_id=parent, **kw,
    )
    return db.get_task(conn, task_id)


def _sms(conn) -> db.Task:
    return _task(conn, "sms", token=sms_conversation_token("alice"))


class TestIsWeakTurn:
    def test_an_sms_task_is_weak(self, conn):
        assert room_scopes.is_weak_turn(conn, _sms(conn)) is True

    def test_a_subtask_of_one_is_weak(self, conn):
        root = _sms(conn)
        child = _task(conn, "subtask", token=root.conversation_token, parent=root.id)
        assert room_scopes.is_weak_turn(conn, child) is True

    def test_a_retry_copy_of_one_is_weak(self, conn):
        # A copy keeps the original's source type and links to it.
        root = _sms(conn)
        copy = _task(conn, "sms", token=root.conversation_token, parent=root.id)
        assert room_scopes.is_weak_turn(conn, copy) is True

    def test_a_subtask_two_links_down_is_weak(self, conn):
        root = _sms(conn)
        mid = _task(conn, "subtask", parent=root.id)
        leaf = _task(conn, "subtask", parent=mid.id)
        assert room_scopes.is_weak_turn(conn, leaf) is True

    @pytest.mark.parametrize("source_type", ["web", "talk", "whatsapp", "email", "istota_file", "cli"])
    def test_a_strong_surface_task_is_not(self, conn, source_type):
        assert room_scopes.is_weak_turn(conn, _task(conn, source_type)) is False

    def test_a_scheduled_job_delivering_to_the_sms_room_is_not(self, conn):
        task = _task(conn, "scheduled", token=sms_conversation_token("alice"))
        assert room_scopes.is_weak_turn(conn, task) is False

    def test_a_subtask_of_a_web_task_is_not(self, conn):
        root = _task(conn, "web")
        assert room_scopes.is_weak_turn(conn, _task(conn, "subtask", parent=root.id)) is False

    def test_a_broken_chain_is_not_weak_here(self, conn, make_task):
        # `turn_author` answers `correspondent` for it, which withholds more.
        task = make_task(id=9001, user_id="alice", source_type="subtask", parent_task_id=424242)
        assert room_scopes.is_weak_turn(conn, task) is False

    def test_with_no_database_the_tasks_own_row_decides(self, make_task):
        assert room_scopes.is_weak_turn(None, make_task(source_type="sms")) is True
        assert room_scopes.is_weak_turn(None, make_task(source_type="web")) is False
        assert room_scopes.is_weak_turn(None, make_task(source_type="subtask")) is False

    def test_the_answer_follows_the_surface_table(self, conn, monkeypatch):
        from istota.rooms import surfaces

        monkeypatch.setitem(surfaces.SURFACES, "sms", dataclasses.replace(
            surfaces.SURFACES["sms"], assurance="strong",
        ))
        assert room_scopes.is_weak_turn(conn, _sms(conn)) is False


class TestTheReachOfAWeakTurn:
    def test_it_withholds_all_but_the_default_allowlist(self, conn):
        reach = room_scopes.reach_for_task(conn, _sms(conn), skill_index=INDEX)
        kept = WEAK_TURN_DEFAULT_SCOPES & room_scopes.all_scopes(INDEX)
        assert reach.withheld == room_scopes.all_scopes(INDEX) - kept
        assert {"email", "files", "memory", "wallet", "location", "reminders",
                "memory_search", "browse"} <= reach.withheld
        assert not (reach.withheld & {"calendar", "assignment", "markets", "webui"})

    def test_its_posture(self, conn):
        reach = room_scopes.reach_for_task(conn, _sms(conn), skill_index=INDEX)
        assert reach.author == "own"
        assert reach.weak is True
        assert reach.restricted is True
        assert reach.isolated_browser is True
        assert reach.egress_hosts is None
        assert reach.standing_memory_loads is True
        assert reach.web_tools_load is True

    def test_a_subtask_of_an_sms_turn_takes_the_same_reach(self, conn):
        root = _sms(conn)
        child = _task(conn, "subtask", parent=root.id)
        assert room_scopes.reach_for_task(conn, child, skill_index=INDEX).weak is True

    def test_with_no_database_an_sms_task_is_still_narrowed(self, make_task):
        reach = room_scopes.reach_for_task(None, make_task(source_type="sms"), skill_index=INDEX)
        assert reach.weak is True
        assert "files" in reach.withheld

    @pytest.mark.parametrize("source_type", ["whatsapp", "web", "talk"])
    def test_control_a_strong_private_turn_withholds_nothing(self, conn, source_type):
        reach = room_scopes.reach_for_task(conn, _task(conn, source_type), skill_index=INDEX)
        assert reach.withheld == frozenset()
        assert reach.weak is False

    def test_a_read_error_withholds_everything(self, conn, monkeypatch):
        def _boom(*a, **k):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(room_scopes, "is_weak_turn", _boom)
        reach = room_scopes.reach_for_task(conn, _task(conn, "web"), skill_index=INDEX)
        assert reach.withheld == room_scopes.all_scopes(INDEX)
        assert reach.author == "guest"
        assert reach.standing_memory_loads is False

    def test_an_empty_index_still_withholds(self, conn):
        # `wallet.policy.unavailable_reason` reads reach with an empty index and
        # refuses on anything withheld; the synthetic scopes keep that answer.
        assert room_scopes.withheld_for_task(conn, _sms(conn), skill_index={}) == {
            "files", "memory",
        }

    def test_the_allowance_is_carried_on_the_reach(self, conn):
        reach = room_scopes.reach_for_task(conn, _sms(conn), skill_index=INDEX)
        assert reach.allowance.scopes == WEAK_TURN_DEFAULT_SCOPES & room_scopes.all_scopes(INDEX)
        assert reach.allowance.web is False


class TestWeakTurnScopes:
    def test_the_default_of_the_scopes_the_index_has(self, conn):
        index = _index("calendar", "email", "skills")
        assert room_scopes.weak_turn_scopes(conn, "alice", skill_index=index) == {
            "calendar", "skills",
        }

    def test_the_default_set(self):
        assert WEAK_TURN_DEFAULT_SCOPES == {
            "assignment", "calendar", "markets", "skills", "transcribe", "whisper", "webui",
        }

    def test_no_database(self):
        assert room_scopes.weak_turn_scopes(None, "alice", skill_index=INDEX) == (
            WEAK_TURN_DEFAULT_SCOPES
        )


class TestStandingMemory:
    def test_a_weak_turn_loads_user_md_with_memory_withheld(self):
        assert Reach(frozenset({"memory"}), "own", weak=True).standing_memory_loads is True

    def test_control_an_own_turn_with_memory_withheld_does_not(self):
        assert Reach(frozenset({"memory"}), "own").standing_memory_loads is False


class TestTheLine:
    def test_empty_for_a_strong_turn(self, make_task):
        task = make_task(source_type="web")
        assert _weak_turn_line(task, Reach(frozenset(), "own")) == ""
        assert _weak_turn_line(task, None) == ""

    def test_says_what_and_why(self, make_task):
        line = _weak_turn_line(make_task(source_type="sms"),
                               Reach(frozenset({"memory"}), "own", weak=True))
        assert "SMS" in line
        assert "cannot prove who sent it" in line
        assert "web, Talk or WhatsApp" in line
        assert "a yes by SMS would not make it available" in line
        assert "You can also use" not in line
        assert "\n" not in line

    def test_names_a_widened_scope_through_the_header_rule(self, make_task):
        allowance = CorrespondentAllowance(
            scopes=WEAK_TURN_DEFAULT_SCOPES | {"relay", "bad\nname"},
        )
        line = _weak_turn_line(make_task(source_type="sms"),
                               Reach(frozenset(), "own", allowance=allowance, weak=True))
        assert "You can also use: bad name, relay." in line
        assert "\n" not in line


# ------------------------------------------------- through execute_task


SENTINEL = _thread.SENTINEL


def _sms_turn(conn) -> int:
    return db.create_task(conn, prompt="what is on Thursday?", user_id="alice",
                          source_type="sms", conversation_token=sms_conversation_token("alice"))


def _whatsapp_turn(conn) -> int:
    return db.create_task(conn, prompt="what is on Thursday?", user_id="alice",
                          source_type="whatsapp",
                          conversation_token=whatsapp_conversation_token("alice"))


class TestAnSmsTurnThroughTheRuntime:
    def test_no_vault(self, config):
        assert _thread._run(config, _sms_turn)["vault"] == {}

    def test_the_temp_dir_is_its_own(self, config):
        argv = _thread._run(config, _sms_turn)["argv"]
        host_dir = str((config.temp_dir / "alice").resolve())
        own_root = str((config.temp_dir / ".restricted" / "alice").resolve())
        rw = [argv[i + 1] for i, tok in enumerate(argv) if tok == "--bind"]
        assert host_dir not in rw
        assert len([p for p in rw if p.startswith(own_root + "/room-task-")]) == 1

    def test_the_proxy_is_told_what_is_withheld(self, config):
        seen = _thread._run(config, _sms_turn)
        withheld = set(seen["proxy_base_env"]["ISTOTA_WITHHELD_SCOPES"].split(","))
        assert {"email", "files", "memory"} <= withheld
        assert "calendar" not in withheld
        assert "ISTOTA_WITHHELD_SCOPES" not in seen["model_env"]

    def test_the_skills_follow(self, config):
        seen = _thread._run(config, _sms_turn)
        assert {"email", "health", "nextcloud", "kv"} <= seen["disabled"]
        assert not {"email", "health", "nextcloud", "kv"} & seen["allowed_skills"]
        assert "calendar" in seen["allowed_skills"]

    def test_the_workspace_is_not_in_the_mount_plan(self, config):
        assert _user_dir(config) not in _binds(_thread._run(config, _sms_turn)["argv"])

    def test_user_md_loads_and_the_rest_of_the_memory_does_not(self, config):
        _thread._user_md(config)
        _thread._ambient(config)
        with patch("istota.memory.search.search") as search:
            seen = _thread._run(config, _sms_turn)
        text = seen["prompt"] + seen["system"]
        assert SENTINEL in text
        for sentinel in (_thread.DATED_SENTINEL, _thread.FACT_SENTINEL, _thread.PIN_SENTINEL):
            assert sentinel not in text
        search.assert_not_called()

    def test_the_line_is_in_the_system_half(self, config):
        seen = _thread._run(config, _sms_turn)
        assert "cannot prove who sent it" in seen["system"]
        assert "cannot prove who sent it" not in seen["prompt"]
        assert "You are responding to a request from user 'alice'." in seen["system"]

    def test_control_a_whatsapp_turn_keeps_everything(self, config):
        _thread._user_md(config)
        seen = _thread._run(config, _whatsapp_turn)
        assert seen["vault"] == {"bank": "s3cret"}
        assert _user_dir(config) in _binds(seen["argv"])
        assert "email" not in seen["disabled"]
        assert "cannot prove who sent it" not in seen["system"]

    def test_it_is_not_told_about_files_or_mail(self, config):
        # #1130: `files` and `email` are withheld, so no standing line says
        # where the files live or how to send mail.
        system = _thread._run(config, _sms_turn)["system"]
        assert _thread.FILE_TOOLS_LINE not in system
        assert _thread.WORKSPACE_LINE not in system
        assert _thread.NO_WORKSPACE_LINE in system
        assert _thread.EMAIL_TOOL_LINE not in system
        assert _thread.EMAIL_RULE_LINE not in system
        assert "Emails to external addresses" not in system
        assert "Modifying calendars, deleting files, sharing externally" in system

    def test_the_per_user_address_goes_with_mail(self, config):
        config.email.enabled = True
        config.email.bot_email = "bot@example.com"
        assert "Per-user email" not in _thread._run(config, _sms_turn)["system"]
        assert "Per-user email: bot+alice@example.com" in _thread._run(
            config, _whatsapp_turn)["system"]
        config.email.catchall_domain = True
        assert "Per-user email: alice@example.com" in _thread._run(
            config, _whatsapp_turn)["system"]

    def test_control_a_whatsapp_turn_is(self, config):
        system = _thread._run(config, _whatsapp_turn)["system"]
        assert _thread.FILE_TOOLS_LINE in system
        assert _thread.WORKSPACE_LINE in system
        assert _thread.NO_WORKSPACE_LINE not in system
        assert _thread.EMAIL_TOOL_LINE in system
        assert _thread.EMAIL_RULE_LINE in system


GROUP_SENTINEL = "alice-group-notebook-sentinel"


def _in_a_group(config):
    """Alice in group ``g1``, whose folder and notebook exist on the mount."""
    with db.get_db(config.db_path) as conn:
        db.create_group(conn, "g1", kind="family", display_name="G1", created_by="op")
        db.add_group_member(conn, "g1", "alice", added_by="op")
        conn.commit()
    group_dir = config.workspace_path / "Groups" / "g1"
    group_dir.mkdir(parents=True, exist_ok=True)
    (group_dir / "GROUP.md").write_text(f"# Group\n\n{GROUP_SENTINEL}\n", encoding="utf-8")
    return str(group_dir.resolve())


class TestAnSmsTurnHasNoGroups:
    """A weak turn keeps author ``own``, so the own-turn group rule would give
    the user's SMS 1:1 every group they are in; it gets none (#1127)."""

    def test_task_group_ids_is_empty(self, conn):
        db.create_group(conn, "g1", kind="family", display_name="G1", created_by="op")
        db.add_group_member(conn, "g1", "alice", added_by="op")
        assert room_scopes.task_group_ids(conn, _sms(conn)) == []
        whatsapp = _task(conn, "whatsapp", token=whatsapp_conversation_token("alice"))
        assert room_scopes.task_group_ids(conn, whatsapp) == ["g1"]

    def test_a_subtask_of_one_has_none_either(self, conn):
        db.create_group(conn, "g1", kind="family", display_name="G1", created_by="op")
        db.add_group_member(conn, "g1", "alice", added_by="op")
        child = _task(conn, "subtask", token=sms_conversation_token("alice"),
                      parent=_sms(conn).id)
        assert room_scopes.task_group_ids(conn, child) == []

    def test_a_read_error_gives_none(self, conn, monkeypatch):
        db.create_group(conn, "g1", kind="family", display_name="G1", created_by="op")
        db.add_group_member(conn, "g1", "alice", added_by="op")
        whatsapp = _task(conn, "whatsapp", token=whatsapp_conversation_token("alice"))

        def _boom(*args, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(room_scopes, "is_weak_turn", _boom)
        assert room_scopes.task_group_ids(conn, whatsapp) == []

    def test_no_group_bind_and_no_notebook_in_the_runtime(self, config):
        group_dir = _in_a_group(config)
        seen = _thread._run(config, _sms_turn)
        assert group_dir not in _binds(seen["argv"])
        assert GROUP_SENTINEL not in seen["prompt"] + seen["system"]

    def test_control_a_whatsapp_turn_gets_the_group(self, config):
        group_dir = _in_a_group(config)
        seen = _thread._run(config, _whatsapp_turn)
        assert group_dir in _binds(seen["argv"])
        assert GROUP_SENTINEL in seen["prompt"] + seen["system"]
