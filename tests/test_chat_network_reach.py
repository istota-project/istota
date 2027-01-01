"""A host an admin approved for a user's chats reaches that user's own turns alone, and a
site an admin allowed for everyone those and a full-access job.

The grant is a row in `egress_grants` under the subject `chat`. `reach_for_task` reads
it for an attended turn of that user, and for nothing that runs on somebody else's
input or on a job's or an assignment's own terms. An allow for everyone is a row in
`site_rules`, which the same function adds to the grants it reads.
"""

from __future__ import annotations

import logging
import os
import socket
from unittest.mock import patch

import pytest

from istota import db
from istota.assignments.wakes import SOURCE_TYPE as ASSIGNMENT_SOURCE_TYPE
from istota.config import Config, NetworkConfig, NextcloudConfig, SecurityConfig
from istota.rooms import egress
from istota.rooms import scopes as room_scopes
from istota.rooms import site_rules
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


#: Of those, what runs at full reach on its owner's word, or is somebody else's own turn.
ALSO_ALLOWED = ("a full-access job", "a subtask of a full-access job", "another user's turn")


def _full_job_nobody_asked(conn):
    """A full-access job aimed at a shared room that its owner is not in."""
    token = db.create_web_chat_room(conn, "bob", "Club").token
    db.add_room_member(conn, token, "carol")
    job = _job(conn, reach="full", unapproved="full")
    conn.execute("UPDATE tasks SET conversation_token = ? WHERE id = ?", (token, job.id))
    return db.get_task(conn, job.id)


def _full_job_that_is_gone(conn):
    job = _job(conn, reach="full", unapproved="full")
    conn.execute("DELETE FROM scheduled_jobs")
    return job


def _rule(conn, host=HOST, rule="allow", *, user=""):
    conn.execute(
        "INSERT INTO site_rules (host, user_id, rule, set_by, set_at) "
        "VALUES (?, ?, ?, 'carol', '2027-01-01T00:00:00.000Z')", (host, user, rule))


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


class TestASiteAllowedForEveryone:
    @pytest.mark.parametrize(
        "make", [*OWN_TURNS.values(), *(OTHER_TASKS[name] for name in ALSO_ALLOWED)],
        ids=[*OWN_TURNS, *ALSO_ALLOWED])
    def test_who_gets_it(self, conn, make):
        _rule(conn)
        reach = _reach(conn, make(conn))
        assert (reach.egress_hosts, reach.granted_hosts) == (None, {HOST})

    @pytest.mark.parametrize(
        "make", [
            *(make for name, make in OTHER_TASKS.items() if name not in ALSO_ALLOWED),
            lambda c: _task(c, "subtask", parent=OTHER_TASKS["research"](c), user="__briefings__"),
            _full_job_that_is_gone, _full_job_nobody_asked, lambda c: _child(c, _full_job_nobody_asked(c)),
        ],
        ids=[
            *(name for name in OTHER_TASKS if name not in ALSO_ALLOWED), "a subtask of research",
            "a full-access job whose row is gone", "a full-access job in a room its owner is not in", "a subtask of that",
        ])
    def test_who_does_not(self, conn, make):
        _rule(conn)
        reach = _reach(conn, make(conn))
        assert reach.granted_hosts == frozenset()
        assert not reach.egress_hosts

    def test_a_job_nobody_asked_keeps_what_its_owner_approved(self, conn):
        _rule(conn, "everyone.example.com")
        egress.add_grant(conn, USER, "cron:digest", HOST, decided_via="web")
        assert _reach(conn, _full_job_nobody_asked(conn)).granted_hosts == {HOST}

    def test_it_stands_beside_the_users_own(self, conn):
        egress.approve_chat_host(conn, USER, HOST)
        _rule(conn, "everyone.example.com")
        assert _reach(conn, _web(conn)).granted_hosts == {HOST, "everyone.example.com"}

    def test_a_block_is_no_allow(self, conn):
        _rule(conn, rule="block")
        _rule(conn, "other.example.com", "block", user=USER)
        assert _reach(conn, _web(conn)).granted_hosts == frozenset()

    def test_rules_that_cannot_be_read_allow_nothing(self, conn, caplog):
        conn.execute("DROP TABLE site_rules")
        with caplog.at_level(logging.WARNING, logger="istota.rooms.scopes"):
            reach = _reach(conn, _web(conn))
        assert (reach.egress_hosts, reach.granted_hosts) == (None, frozenset())
        assert "egress_decide_failed" in caplog.text


class TestTheProxysList:
    """From the row to the proxy the task runs behind."""

    def _proxy(self, tmp_path, make, *approved, rules=()):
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
            for host, rule in rules:
                _rule(conn, host, rule)
            task = make(conn)
            reach = _reach(conn, task)
            read = site_rules.read(conn, task.user_id)
        return task_env.build_task_runtime(
            config, task, user_temp_dir=work, control_dir=control, task_attempt=1,
            selected_skills=[], skill_index={}, is_admin=False, user_resources=[],
            user_config=None, site_rules=read, egress_log=control / "egress-refused.jsonl",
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

    @pytest.mark.parametrize("make,allowed", [
        (_web, True), (OTHER_TASKS["a full-access job"], True), (_job, False),
        (OTHER_TASKS["a public job"], False), (_guest, False), (_full_job_nobody_asked, False),
    ])
    def test_an_allow_for_everyone_is_the_exact_name_at_443(self, tmp_path, make, allowed):
        """Not Istota's own name, a name below it, another port, or a private address."""
        proxy = self._proxy(tmp_path, make, rules=[(HOST, "allow"), (OWN_HOST, "allow")])
        listed = {entry for entry in proxy.allowed_hosts if HOST in entry or OWN_HOST in entry}
        assert listed == ({f"{HOST}:443"} if allowed else set())
        assert not {HOST, OWN_HOST} & set(proxy.private_hosts)

    def _answers(self, proxy, *targets, resolves_to):
        """What the proxy says to each CONNECT, where every name has that one address."""
        found = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolves_to, 443))]
        answers = []
        proxy.authorize_pid(os.getpid())
        with patch("socket.getaddrinfo", return_value=found), patch(
            "socket.create_connection", side_effect=OSError("no network in a test"),
        ), proxy:
            for target in targets:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(5)
                    client.connect(str(proxy.socket_path))
                    client.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
                    head = client.recv(4096).decode()
                refused = [line for line in head.split("\r\n") if line.startswith("X-Istota-Refused")]
                answers.append(refused[0].partition(": ")[2] if refused else head.split("\r\n")[0])
        return answers

    def test_what_an_allow_opens_through_the_proxy(self, tmp_path):
        proxy = self._proxy(tmp_path, _web, rules=[(HOST, "allow")])
        assert self._answers(
            proxy, f"{HOST}:443", f"a.{HOST}:443", f"{HOST}:8443", f"{HOST}:80", resolves_to="10.0.0.7",
        ) == ["address_not_public", *["host_not_allowed"] * 3]

    @pytest.mark.parametrize("block", [HOST, "example.com"])
    def test_a_block_wins_over_an_allow_and_over_the_users_own_grant(self, tmp_path, block):
        own = "img.example.com"
        proxy = self._proxy(
            tmp_path, _web, own, HOST, rules=[(HOST, "allow"), (block, "block"), (own, "block")])
        assert f"{HOST}:443" in proxy.allowed_hosts, "the block alone keeps it shut"
        assert self._answers(
            proxy, f"{HOST}:443", f"{own}:443", resolves_to="198.51.100.9",
        ) == ["blocked_by_admin"] * 2
