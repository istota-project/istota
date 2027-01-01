"""`istota-skill network_access`: a chat asks an admin for a host, after its user said yes.

The verb is driven through `main`, and the yes through the scheduler: a declared ask that
parks a task, the user's answer, and the run that follows it.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from istota import confirmations, db, scheduler, user_profiles
from istota.config import load_config
from istota.executor import build_rules_section, task_deferred_dir
from istota.lib import toml_write
from istota.rooms import egress, network_decisions, network_requests
from istota.rooms import scopes as room_scopes
from istota.skills import network_access, sensitive_actions
from istota.skills._loader import load_skill_index
from istota.skills.skills import _guard_skill, skill_context

from . import test_chat_network_reach as reach_tasks

USER = "alice"
HOST = "api.example.com"
ASK = f"Ask an administrator to allow {HOST} for your chats"
QUESTION = f"Programs in your chats cannot reach {HOST}. May I ask an administrator to allow it?"
SKILL_MD = Path(network_access.__file__).with_name("skill.md")


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(toml_write.dumps({
        "db_path": str(tmp_path / "istota.db"),
        "workspace_path": str(tmp_path / "mount"),
        "temp_dir": str(tmp_path / "temp"),
        "site": {"hostname": "istota.example.org"},
        "security": {"network": {"extra_hosts": ["open.example.com:443"]}},
    }))
    (tmp_path / "mount").mkdir()
    (tmp_path / "admins").write_text("carol\n")
    monkeypatch.setenv("ISTOTA_ADMINS_FILE", str(tmp_path / "admins"))
    monkeypatch.setenv("ISTOTA_CONFIG_PATH", str(path))
    monkeypatch.setenv("ISTOTA_DB_PATH", str(tmp_path / "istota.db"))
    monkeypatch.setenv("ISTOTA_USER_ID", USER)
    db.init_db(tmp_path / "istota.db")
    for user in (USER, "bob", "carol"):
        user_profiles.ensure_profile(tmp_path / "istota.db", user)
    return load_config()


@pytest.fixture
def conn(config):
    with db.get_db(config.db_path) as c:
        yield c


@pytest.fixture
def run(config, monkeypatch, capsys):
    """The verb for one task, as `(exit code, envelope)`."""
    def invoke(task_id, *argv):
        if task_id is None:
            monkeypatch.delenv("ISTOTA_TASK_ID", raising=False)
        else:
            monkeypatch.setenv("ISTOTA_TASK_ID", str(task_id))
        capsys.readouterr()
        code = 0
        try:
            network_access.main(list(argv))
        except SystemExit as exc:
            code = exc.code or 0
        return code, json.loads(capsys.readouterr().out)
    return invoke


def _confirm(conn, task, action=ASK):
    trace = confirmations.trace_with_gate(None, "[]", prompt=QUESTION, action=action)
    conn.execute(
        "UPDATE tasks SET execution_trace = ?, confirmed_at = datetime('now') WHERE id = ?",
        (trace, task.id),
    )
    confirmations.stamp_outcome(conn, task.id, "approved")
    conn.commit()
    return task.id


def _confirmed(config, make=reach_tasks._web, action=ASK) -> int:
    with db.get_db(config.db_path) as conn:
        return _confirm(conn, make(conn), action)


def _requests(config):
    with db.get_db(config.db_path) as conn:
        return network_requests.list_for_user(conn, USER)


def _ask(run, task_id, host=HOST):
    return run(task_id, "request", host, "--reason", "Read your tasks")


def test_from_the_refused_call_to_the_admins(config, run, monkeypatch):
    """The whole of it: ask, park, yes, re-run, request."""
    seen = []

    def attempt(task, config, user_resources, **kwargs):
        monkeypatch.setenv("ISTOTA_TASK_ID", str(task.id))
        monkeypatch.setenv("ISTOTA_DEFERRED_DIR", str(task_deferred_dir(config, task)))
        seen.append(_ask(run, task.id))
        if not task.confirmed_at:
            sensitive_actions.main(["ask", ASK])
            return True, QUESTION, None, None
        return True, "An administrator decides.", None, None

    with db.get_db(config.db_path) as conn:
        token = db.create_web_chat_room(conn, USER, "Notes").token
        task_id = db.create_task(
            conn, prompt="list my tasks", user_id=USER, source_type="web",
            conversation_token=token, output_target="web",
        )
    with patch("istota.scheduler.execute_task", side_effect=attempt), \
            patch("istota.scheduler.run_coro", return_value=None):
        scheduler.process_one_task(config)
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
            assert task.status == "pending_confirmation"
            assert network_requests.list_pending(conn) == []
            answer = confirmations.parse_answer("yes")
            confirmations.apply_answer(conn, task, answer, config, by="web")
        scheduler.process_one_task(config)

    (first_code, first), (code, second) = seen
    assert (first_code, first["reason"]) == (1, "not_confirmed")
    assert (code, second["status"], second["host"]) == (0, "requested", HOST)
    [row] = _requests(config)
    assert (row["host"], row["reason"], row["created_via"], row["task_id"], row["status"]) == (
        HOST, "Read your tasks", "chat", task_id, "pending")
    with db.get_db(config.db_path) as conn:
        told = conn.execute(
            "SELECT user_id FROM notifications WHERE object_type = 'network_request'").fetchall()
        assert [r["user_id"] for r in told] == ["carol"]
        assert network_requests.approved_hosts(conn, USER) == []


class TestRequest:
    def test_a_second_request_for_the_host_is_the_first_one(self, config, run):
        assert _ask(run, _confirmed(config))[1]["status"] == "requested"
        code, again = _ask(run, _confirmed(config), f"{HOST.upper()}:443")
        assert (code, again["status"]) == (0, "already_requested")
        assert len(_requests(config)) == 1

    @pytest.mark.parametrize("action", [
        None, "Send the mail", f"Allow {HOST}.example.net", "Allow other.example.com",
    ])
    def test_a_yes_to_something_else_files_nothing(self, config, run, action):
        code, answer = _ask(run, _confirmed(config, action=action))
        assert (code, answer["reason"]) == (1, "not_confirmed")
        assert "sensitive_actions ask" in answer["error"]
        assert _requests(config) == []

    @pytest.mark.parametrize("host,reason", [
        ("https://api.example.com/v1", "invalid_host"),
        ("api.example.com:8443", "not_a_public_host"),
        ("skill:browse", "not_a_public_host"),
        ("istota.example.org", "own_host"),
        ("open.example.com", "already_allowed"),
    ])
    def test_a_host_nobody_can_ask_for(self, config, run, host, reason):
        code, answer = _ask(run, _confirmed(config, action=f"Allow {host} now"), host)
        assert (code, answer["status"], answer["reason"]) == (1, "error", reason)
        assert _requests(config) == []

    def test_without_an_admin_the_operators_way_is_named(self, config, run, tmp_path):
        (tmp_path / "admins").write_text("nobody-here\n")
        code, answer = _ask(run, _confirmed(config))
        assert (code, answer["reason"]) == (1, "no_admin")
        assert "extra_hosts" in answer["error"]

    @pytest.mark.parametrize("settle", ["withdraw", "deny", "revoke"])
    def test_one_yes_files_a_host_once(self, config, run, settle):
        """A retry keeps the yes, and would undo the user's Withdraw or ask the admins again."""
        task_id = _confirmed(config)
        _ask(run, task_id)
        with db.get_db(config.db_path) as conn:
            request_id = _requests(config)[0]["id"]
            if settle == "withdraw":
                network_requests.withdraw(conn, USER, request_id)
            elif settle == "deny":
                network_decisions.deny(conn, config, request_id, admin_id="carol")
            else:
                network_decisions.approve(conn, config, request_id, admin_id="carol")
                network_decisions.revoke(conn, config, USER, HOST, by=USER)

        code, answer = _ask(run, task_id)
        assert (code, answer["reason"]) == (1, "not_confirmed")
        assert len(_requests(config)) == 1

        # A new question and a new yes, in the same task, may ask again.
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "UPDATE tasks SET confirmed_at = datetime('now', '+1 minute') WHERE id = ?", (task_id,))
        assert _ask(run, task_id)[1]["status"] == "requested"

    def test_the_cap(self, config, run):
        with db.get_db(config.db_path) as conn:
            for n in range(network_requests.MAX_PENDING_PER_USER):
                network_requests.create(conn, config, USER, f"h{n}.example.com", "", via="web")
        assert _ask(run, _confirmed(config))[1]["reason"] == "too_many"

    def test_a_failed_write_shows_no_exception_text(self, config, run, monkeypatch):
        def fails(*_args, **_kwargs):
            raise sqlite3.OperationalError(f"locked at {config.db_path}")

        monkeypatch.setattr(network_requests, "create", fails)
        code, answer = _ask(run, _confirmed(config))
        assert (code, answer["reason"]) == (1, "store_failed")
        assert str(config.db_path) not in json.dumps(answer)


def _incognito(conn):
    task = reach_tasks._web(conn)
    conn.execute("UPDATE tasks SET incognito = 1 WHERE id = ?", (task.id,))
    return db.get_task(conn, task.id)


class TestWhoseTurnItIs:
    """Behind the menu and the proxy, which offer the skill to none of the first four."""

    @pytest.mark.parametrize("make,reason", [
        (reach_tasks._guest, "not_owner_turn"),
        (reach_tasks.OTHER_TASKS["a correspondent's mail"], "not_owner_turn"),
        (reach_tasks._sms, "not_owner_turn"),
        (_incognito, "incognito"),
        (reach_tasks._job, "scheduled_turn"),
        (reach_tasks.OTHER_TASKS["a briefing"], "scheduled_turn"),
        (lambda c: reach_tasks._child(c, reach_tasks._job(c)), "scheduled_turn"),
        (reach_tasks.OTHER_TASKS["an assignment wake"], "scheduled_turn"),
        (reach_tasks.OTHER_TASKS["a TASKS.md line"], "scheduled_turn"),
        (reach_tasks.OTHER_TASKS["another user's turn"], "not_owner_turn"),
    ], ids=["guest", "correspondent", "sms", "incognito", "job", "briefing", "job's subtask",
            "assignment wake", "TASKS.md line", "other user"])
    @pytest.mark.parametrize("argv", [("request", HOST, "--reason", "x"), ("list",)])
    def test_a_yes_does_not_make_it_the_users(self, config, run, make, reason, argv):
        code, answer = run(_confirmed(config, make), *argv)
        assert (code, answer["reason"]) == (1, reason)
        assert "link" not in answer["error"]
        assert _requests(config) == []

    @pytest.mark.parametrize("task_id", [None, 9999])
    def test_outside_a_task_nothing_is_filed(self, config, run, task_id):
        assert _ask(run, task_id)[1]["reason"] == "not_owner_turn"

    @pytest.mark.parametrize("make", [
        reach_tasks._guest, reach_tasks.OTHER_TASKS["a correspondent's mail"], reach_tasks._sms,
        reach_tasks.OTHER_TASKS["a public job"], reach_tasks.OTHER_TASKS["a subtask in a shared room"],
    ], ids=["guest", "correspondent", "sms", "public job", "shared room's subtask"])
    def test_the_skill_is_withheld(self, conn, config, make):
        # A text cannot prove who sent it, so no setting of the user's widens it to one.
        user_profiles.ensure_profile(config.db_path, USER)
        conn.execute(
            "UPDATE user_profiles SET weak_turn_scopes = ? WHERE user_id = ?",
            (json.dumps(["network_access", "relics"]), USER))
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        reach = room_scopes.reach_for_task(conn, make(conn), skill_index=index)
        assert "network_access" in reach.withheld
        assert _guard_skill("network_access", skill_context(config, USER, index, reach.withheld))

    def test_the_users_own_turn_has_it(self, conn, config):
        index = load_skill_index(config.skills_dir, bundled_dir=config.bundled_skills_dir)
        reach = room_scopes.reach_for_task(conn, reach_tasks._web(conn), skill_index=index)
        assert _guard_skill("network_access", skill_context(config, USER, index, reach.withheld)) is None

    def test_an_incognito_room_is_not_offered_it(self):
        assert "network_access" in room_scopes.INCOGNITO_DISABLED_SKILLS


def test_list_has_the_hosts_and_the_requests_of_this_user_alone(config, run):
    with db.get_db(config.db_path) as conn:
        task = reach_tasks._web(conn)
        yes, _ = network_requests.create(conn, config, USER, HOST, "first", via="web")
        no, _ = network_requests.create(conn, config, USER, "cdn.example.com", "second", via="web")
        network_decisions.approve(conn, config, yes["id"], admin_id="carol")
        network_decisions.deny(conn, config, no["id"], admin_id="carol", note="Use the API")
        network_requests.create(conn, config, "bob", "bob.example.com", "", via="web")
        egress.approve_chat_host(conn, "bob", "bobs.example.com")

    code, answer = run(task.id, "list")

    assert (code, answer["status"], answer["approved"]) == (0, "ok", [HOST])
    assert [(r["host"], r["status"], r["note"]) for r in answer["requests"]] == [
        ("cdn.example.com", "denied", "Use the API"), (HOST, "approved", ""),
    ]


def test_list_has_what_an_admin_decided_by_themselves(config, run):
    """Without it reading as something the user asked for, or a blocked host as one that works."""
    with db.get_db(config.db_path) as conn:
        task = reach_tasks._web(conn)
        asked, _ = network_requests.create(conn, config, USER, HOST, "first", via="web")
        network_decisions.approve(conn, config, asked["id"], admin_id="carol")
        network_decisions.allow_site(
            conn, config, "img.example.net", admin_id="carol", user_id=USER, note="For the news")
        network_decisions.allow_site(conn, config, "maps.example.net", admin_id="carol")
        network_decisions.allow_site(conn, config, "old.closed.example", admin_id="carol")
        network_decisions.block_site(conn, config, HOST, admin_id="carol", user_id=USER)
        network_decisions.block_site(conn, config, "closed.example", admin_id="carol", user_id=USER)
        network_decisions.block_site(conn, config, "bobs.example", admin_id="carol", user_id="bob")

    code, answer = run(task.id, "list")

    assert code == 0
    assert answer["approved"] == ["img.example.net"]
    assert answer["approved_for_everyone"] == ["maps.example.net"]
    assert answer["blocked_by_admin"] == [HOST, "closed.example"]
    assert [r["host"] for r in answer["requests"]] == [HOST]


class TestTheRule:
    def _rule(self, **kwargs):
        text = build_rules_section(
            user_id=USER, scoped_path="/w/Users/alice", user_email_addresses=None,
            db_masked=True, **kwargs)
        return next(line for line in text.splitlines() if line.startswith("3a."))

    @pytest.mark.parametrize("is_admin", [True, False])
    def test_it_names_the_skill_only_where_the_task_has_it(self, is_admin):
        without = self._rule(is_admin=is_admin)
        assert "network_access" not in without
        with_it = self._rule(is_admin=is_admin, network_access_available=True)
        assert with_it.startswith(without) and "`network_access`" in with_it


def test_the_example_ask_in_the_body_is_one_the_verb_accepts(config, run):
    """The model copies the wording, so it has to name the host as `confirmed_host` reads it."""
    body = SKILL_MD.read_text()
    ask = next(line for line in body.splitlines() if "sensitive_actions ask" in line)
    action = ask.split('"')[1]
    assert HOST in action
    assert _ask(run, _confirmed(config, action=action))[1]["status"] == "requested"
