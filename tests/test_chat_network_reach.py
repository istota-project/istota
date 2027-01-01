"""A host an admin approved for a user's chats reaches that user's own turns alone.

The grant is a row in `egress_grants` under the subject `chat`. `reach_for_task` reads
it for an attended turn of that user, and for nothing that runs on somebody else's
input or on a job's or an assignment's own terms.
"""

from __future__ import annotations

import logging

import pytest

from istota import db
from istota.assignments.wakes import SOURCE_TYPE as ASSIGNMENT_SOURCE_TYPE
from istota.config import Config, NetworkConfig, NextcloudConfig, SecurityConfig
from istota.rooms import egress
from istota.rooms import scopes as room_scopes
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.skills._types import SkillMeta
from istota.transport.sms import sms_conversation_token
from istota.transport.whatsapp import whatsapp_conversation_token

USER = "alice"
HOST = "api.example.com"
OWN_HOST = "istota.example.com"
INDEX = {
    "browse": SkillMeta(name="browse", description="x", egress="external"),
    "calendar": SkillMeta(name="calendar", description="x", egress="local"),
}


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _task(conn, source_type, *, user=USER, parent=None, **fields):
    return db.get_task(conn, db.create_task(
        conn, prompt="p", user_id=user, source_type=source_type,
        parent_task_id=parent.id if parent is not None else None, **fields,
    ))


def _private_room(conn, user=USER):
    return db.create_web_chat_room(conn, user, "Notes").token


def _shared_room(conn):
    token = db.create_web_chat_room(conn, USER, "Family").token
    db.add_room_member(conn, token, "bob")
    return token


def _mail(conn, sender, routing_method):
    task = _task(conn, "email")
    db.mark_email_processed(
        conn, f"uid-{task.id}", sender, user_id=USER, task_id=task.id,
        routing_method=routing_method,
    )
    return task


def _web(conn):
    return _task(conn, "web", conversation_token=_private_room(conn))


def _shared_web(conn):
    return _task(conn, "web", conversation_token=_shared_room(conn), audience="principals")


def _sms(conn):
    return _task(conn, "sms", conversation_token=sms_conversation_token(USER))


def _guest(conn):
    task = _task(conn, "talk", conversation_token=_shared_room(conn), is_group_chat=True)
    conn.execute("UPDATE tasks SET guest_participant_id = 3 WHERE id = ?", (task.id,))
    return db.get_task(conn, task.id)


def _job(conn, *, reach="private", unapproved=None):
    job_id = conn.execute(
        "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, reach) "
        "VALUES (?, 'digest', '0 9 * * *', 'p', ?)", (USER, reach),
    ).lastrowid
    task = _task(conn, "scheduled", scheduled_job_id=job_id)
    if unapproved is not None:
        egress.record_unapproved(conn, task.id, unapproved)
    return db.get_task(conn, task.id)


def _child(conn, root):
    return _task(conn, "subtask", parent=root, conversation_token=root.conversation_token)


OWN_TURNS = {
    "web": _web,
    "web in a shared room": _shared_web,
    "talk": lambda c: _task(c, "talk", conversation_token=_private_room(c)),
    "talk in a group": lambda c: _task(
        c, "talk", conversation_token=_shared_room(c), is_group_chat=True),
    "whatsapp": lambda c: _task(
        c, "whatsapp", conversation_token=whatsapp_conversation_token(USER)),
    "their own mail": lambda c: _mail(c, "alice@example.com", "sender_match"),
    "terminal": lambda c: _task(c, "cli"),
    "a subtask": lambda c: _child(c, _web(c)),
    "a subtask of a subtask": lambda c: _child(c, _child(c, _web(c))),
    "a retry copy": lambda c: _task(c, "web", parent=_web(c)),
}

OTHER_TASKS = {
    "a subtask in a shared room": lambda c: _child(c, _shared_web(c)),
    "a guest's turn": _guest,
    "a subtask of a guest's turn": lambda c: _child(c, _guest(c)),
    "a correspondent's mail": lambda c: _mail(c, "stranger@example.net", "plus_address"),
    "an sms turn": _sms,
    "a subtask of an sms turn": lambda c: _child(c, _sms(c)),
    "a limited job": _job,
    "a full-access job": lambda c: _job(c, reach="full", unapproved="full"),
    "a subtask of a full-access job": lambda c: _child(
        c, _job(c, reach="full", unapproved="full")),
    "a public job": lambda c: _job(c, reach="public", unapproved="public"),
    "an assignment wake": lambda c: _task(c, ASSIGNMENT_SOURCE_TYPE, assignment_id=12),
    "a TASKS.md line": lambda c: _task(c, "istota_file"),
    "a briefing": lambda c: _task(c, "briefing"),
    "a heartbeat": lambda c: _task(c, "heartbeat"),
    "research": lambda c: _task(c, "group_briefing_research", user="__briefings__"),
    "another user's turn": lambda c: _task(
        c, "web", user="bob", conversation_token=_private_room(c, "bob")),
}


def _reach(conn, task):
    return room_scopes.reach_for_task(
        conn, task, skill_index=INDEX, own_addresses=["alice@example.com"],
    )


class TestWhoGetsTheHost:
    @pytest.mark.parametrize("make", OWN_TURNS.values(), ids=OWN_TURNS)
    def test_the_users_own_turns_do(self, conn, make):
        egress.approve_chat_host(conn, USER, HOST)
        reach = _reach(conn, make(conn))
        assert reach.granted_hosts == {HOST}
        # Still open egress, so nothing it is refused is recorded or asked about.
        assert reach.egress_hosts is None
        assert reach.egress_subject is None

    @pytest.mark.parametrize("make", OTHER_TASKS.values(), ids=OTHER_TASKS)
    def test_nothing_else_does(self, conn, make):
        egress.approve_chat_host(conn, USER, HOST)
        reach = _reach(conn, make(conn))
        assert reach.granted_hosts == frozenset()
        assert not reach.egress_hosts

    def test_taking_it_off_ends_it_at_the_next_task(self, conn):
        egress.approve_chat_host(conn, USER, HOST)
        egress.remove_chat_host(conn, USER, HOST)
        assert _reach(conn, _web(conn)).granted_hosts == frozenset()

    def test_a_jobs_grant_is_not_the_chats(self, conn):
        egress.add_grant(conn, USER, "cron:digest", HOST, decided_via="web")
        assert _reach(conn, _web(conn)).granted_hosts == frozenset()

    def test_an_unreadable_grant_leaves_the_turn_its_default_list(self, conn, monkeypatch, caplog):
        egress.approve_chat_host(conn, USER, HOST)
        task = _web(conn)

        def fails(*_args):
            raise db.sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(egress, "approved_hosts", fails)
        with caplog.at_level(logging.WARNING, logger="istota.rooms.scopes"):
            reach = _reach(conn, task)
        assert (reach.egress_hosts, reach.granted_hosts, reach.withheld) == (
            None, frozenset(), frozenset(),
        )
        assert "egress_decide_failed" in caplog.text


class TestTheProxysList:
    """From the row to the proxy the task runs behind."""

    def _proxy(self, tmp_path, make, *approved):
        config = Config(
            db_path=tmp_path / "istota.db",
            workspace_path=tmp_path / "mount",
            temp_dir=tmp_path / "temp",
            nextcloud=NextcloudConfig(url="https://nc.example.com"),
            security=SecurityConfig(
                sandbox_enabled=True, skill_proxy_enabled=True,
                network=NetworkConfig(enabled=True),
            ),
        )
        config.site.hostname = OWN_HOST
        db.init_db(config.db_path)
        control = tmp_path / "control"
        work = tmp_path / "work"
        control.mkdir()
        work.mkdir()
        with db.get_db(config.db_path) as conn:
            for host in approved:
                egress.approve_chat_host(conn, USER, host)
            task = make(conn)
            reach = _reach(conn, task)
        return task_env.build_task_runtime(
            config, task, user_temp_dir=work, control_dir=control, task_attempt=1,
            selected_skills=[], skill_index={}, is_admin=False, user_resources=[],
            user_config=None, site_rules=SiteRules(), egress_log=control / "egress-refused.jsonl",
            egress_hosts=reach.egress_hosts, granted_hosts=reach.granted_hosts,
        ).net_proxy_ctx

    def test_the_host_is_listed_at_443_and_must_resolve_public(self, tmp_path):
        proxy = self._proxy(tmp_path, _web, HOST)
        assert {entry for entry in proxy.allowed_hosts if HOST in entry} == {f"{HOST}:443"}
        assert HOST not in proxy.private_hosts
        assert proxy.refusal_log is None

    @pytest.mark.parametrize("name", ["a limited job", "a full-access job", "another user's turn"])
    def test_it_is_on_nobody_elses_list(self, tmp_path, name):
        proxy = self._proxy(tmp_path, OTHER_TASKS[name], HOST)
        assert f"{HOST}:443" not in proxy.allowed_hosts

    def test_a_grant_naming_the_install_is_dropped(self, tmp_path):
        proxy = self._proxy(tmp_path, _web, HOST, OWN_HOST)
        assert f"{HOST}:443" in proxy.allowed_hosts
        assert f"{OWN_HOST}:443" not in proxy.allowed_hosts
