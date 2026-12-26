"""Asking for a credential, and reading one, from a wake or a job without a room (#1391).

Driven through the real `SkillProxy` over its socket and the shim's own process. What
matters: a request leaves a name for the owner and grants nothing, its answer says
nothing about whether the name exists, and a credential marked readable is still not
read by a wake whose owner has not approved it.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from istota import db, executor
from istota.assignments import store as assignments_store
from istota.config import Config, UserConfig
from istota.credentials import store as secrets_store
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import parse_binding
from istota.lib.egress_log import EGRESS_LOG_VAR, consume_refusals
from istota.rooms import egress
from istota.sandbox import credential_shim, skill_proxy
from istota.sandbox.skill_proxy import SkillProxy

USER = "alice"
VALUE = "fixture-readable-value"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp",
                    users={USER: UserConfig()})
    config.security.credential_broker.enabled = True
    db.init_db(config.db_path)
    secrets_store.set_secret(
        config.db_path, USER, "vault_entries", "portal", VALUE,
        binding=parse_binding("https://portal.example", {}, ["istota:reveal"]),
    )
    return config


@pytest.fixture
def subject(config):
    with db.get_db(config.db_path) as conn:
        assignment_id = assignments_store.insert_assignment(
            conn, user_id=USER, slug="q", title="Q", goal="g", budget={}, dir_relpath="q",
        )
        assignments_store.set_state(conn, assignment_id, "active")
    return f"assignment:{assignment_id}"


def _field(config, name, credential="portal"):
    """Another value of one credential, stored under its own name."""
    secrets_store.set_secret(
        config.db_path, USER, "vault_entries", name, "field-value",
        binding=parse_binding("https://portal.example", {}, []) | {"credential": credential},
    )


def _task(config, source="assignment", **fields):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(conn, user_id=USER, prompt="x", source_type=source, **fields)
        conn.commit()
        grants.ensure_credential_grants(conn, task_id, USER)
    return task_id


def _wake(config, subject, **fields):
    return _task(config, assignment_id=int(subject.partition(":")[2]), **fields)


def _approve(config, subject):
    with db.get_db(config.db_path) as conn:
        egress.approve_credential(conn, USER, subject, "portal", "", decided_via="web")


class _Session:
    """One attempt's proxy, spoken to through the shim as the model does."""

    def __init__(self, config, task_id, tmp_path):
        self.log = tmp_path / f"refused-{task_id}.jsonl"
        self.dir = Path(tempfile.mkdtemp(prefix="ca_", dir="/tmp"))
        sock = self.dir / "s.sock"
        self.proxy = SkillProxy(
            sock, {}, {EGRESS_LOG_VAR: str(self.log)}, task_id=task_id,
            vault_credentials={"portal": VALUE}, config=config, user_id=USER,
        )
        self.env = {**os.environ, "ISTOTA_SKILL_PROXY_SOCK": str(sock)}

    def __enter__(self):
        self.proxy.__enter__()
        self.proxy.authorize_pid(os.getpid())
        return self

    def __exit__(self, *exc):
        self.proxy.__exit__(*exc)
        shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, *args):
        return subprocess.run(
            [sys.executable, credential_shim.__file__, *args],
            env=self.env, capture_output=True, text=True, timeout=30,
        )

    def asked(self):
        return consume_refusals(self.log)


@pytest.fixture
def session(config, tmp_path):
    def open_session(task_id):
        return _Session(config, task_id, tmp_path)
    return open_session


class TestAsking:
    def test_a_known_and_an_unknown_name_answer_alike_and_carry_no_value(
        self, config, subject, session,
    ):
        with session(_wake(config, subject)) as s:
            known, unknown = s.run("request-access", "portal"), s.run("request-access", "nothing")
            assert known.returncode == unknown.returncode == 0
            assert known.stdout.replace("portal", "nothing") == unknown.stdout
            assert VALUE not in known.stdout + known.stderr
            assert s.asked() == [("credential", "credential:portal"), ("credential", "credential:nothing")]

    def test_it_reaches_the_owner_when_the_run_ends_and_grants_nothing(self, config, subject, session):
        task_id = _wake(config, subject)
        with session(task_id) as s:
            s.run("request-access", "portal")
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        executor.record_egress_refusals(config, task, s.log)
        with db.get_db(config.db_path) as conn:
            view = egress.describe_subject(conn, USER, subject)
            bell = conn.execute("SELECT * FROM notifications WHERE user_id = ?", (USER,)).fetchall()
        assert [row["entry"] for row in view["refused"]] == ["credential:portal"]
        assert view["credentials"] == []
        assert len(bell) == 1
        assert "portal" not in json.dumps([row["title"] + (row["body"] or "") for row in bell])

    def test_a_fields_name_asks_for_its_credential(self, config, subject, session):
        """Approval is per credential, so `portal_username` could never be given (#1428)."""
        _field(config, "portal_username")
        task_id = _wake(config, subject)
        with session(task_id) as s:
            field = s.run("request-access", "portal_username")
            unknown = s.run("request-access", "nothing_username")
        assert (field.returncode, field.stderr) == (unknown.returncode, unknown.stderr) == (0, "")
        assert field.stdout.replace("portal_username", "nothing_username") == unknown.stdout
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        executor.record_egress_refusals(config, task, s.log)
        with db.get_db(config.db_path) as conn:
            asked = {row["entry"] for row in egress.describe_subject(conn, USER, subject)["refused"]}
            assert asked == {"credential:portal", "credential:nothing_username"}
            egress.approve_credential(conn, USER, subject, "portal", "", decided_via="web")
            left = {row["entry"] for row in egress.describe_subject(conn, USER, subject)["refused"]}
        assert left == {"credential:nothing_username"}

    def test_the_limit_does_not_tell_which_names_are_one_credential(self, config, subject, session):
        names = [f"portal_field_{n}" for n in range(skill_proxy.MAX_ACCESS_REQUESTS)]
        for name in names:
            _field(config, name)
        with session(_wake(config, subject)) as s:
            for name in names:
                assert s.run("request-access", name).returncode == 0
            assert "access_request_limit" in s.run("request-access", "one_more").stderr
            assert set(s.asked()) == {("credential", "credential:portal")}

    def test_a_subtask_a_room_turn_and_a_job_with_a_room_may_not(self, config, subject, session):
        wake = _wake(config, subject)
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, conversation_token) "
                "VALUES (?, 'probe', '0 9 * * *', 'x', 'room-a')", (USER,),
            )
            job_id = conn.execute("SELECT id FROM scheduled_jobs").fetchone()[0]
        for task_id in (
            _task(config, "subtask", parent_task_id=wake),
            _task(config, "talk", conversation_token="room-a"),
            _task(config, "scheduled", scheduled_job_id=job_id, conversation_token="room-a"),
        ):
            with session(task_id) as s:
                answer = s.run("request-access", "portal")
                assert answer.returncode == 1 and "not_requestable" in answer.stderr
                assert s.asked() == []

    def test_a_run_may_not_ask_without_end(self, config, subject, session):
        with session(_wake(config, subject)) as s:
            for n in range(skill_proxy.MAX_ACCESS_REQUESTS):
                assert s.run("request-access", f"name_{n}").returncode == 0
            assert s.run("request-access", "name_0").returncode == 0
            assert "access_request_limit" in s.run("request-access", "one_more").stderr
            assert len(s.asked()) == skill_proxy.MAX_ACCESS_REQUESTS

    @pytest.mark.parametrize("name", ["open", "Bad Name", "a:b", "x" * 80])
    def test_a_name_is_only_ever_a_name(self, config, subject, session, name):
        with session(_wake(config, subject)) as s:
            s.run("request-access", name)
            assert egress.entries_from_log(s.asked()) <= {"credential:open"}


class TestReading:
    def test_a_readable_credential_waits_for_the_approval_too(self, config, subject, session):
        with session(_wake(config, subject)) as s:
            refused = s.run("get", "portal")
            assert refused.returncode == 1 and "credential_not_granted" in refused.stderr
            assert VALUE not in refused.stdout + refused.stderr
            assert "\tungranted\t" in s.run("list").stdout
            assert "request-access" in s.run("placeholder", "portal").stderr
            assert s.asked() == [("credential", "credential:portal")]
        _approve(config, subject)
        with session(_wake(config, subject)) as s:
            assert s.run("get", "portal").stdout == VALUE
            assert "\tgranted\t" in s.run("list").stdout

    def test_a_grant_to_all_rooms_is_no_answer(self, config, subject, session):
        with db.get_db(config.db_path) as conn:
            grants.put_grant(conn, USER, "portal", allow_scheduled=True)
        with session(_wake(config, subject)) as s:
            assert s.run("get", "portal").returncode == 1

    def test_a_room_job_and_a_room_turn_read_it_by_the_rooms_access(self, config, session):
        kinds = (("talk", {}), ("scheduled", {"scheduled_job_id": 7}))
        for source, fields in kinds:
            with session(_task(config, source, conversation_token="room-a", **fields)) as s:
                assert "credential_not_granted" in s.run("get", "portal").stderr
                assert s.asked() == []
        with db.get_db(config.db_path) as conn:
            grants.put_grant(conn, USER, "portal", allow_scheduled=True)
        for source, fields in kinds:
            with session(_task(config, source, conversation_token="room-a", **fields)) as s:
                assert s.run("get", "portal").stdout == VALUE
                assert s.asked() == []

    def test_a_job_without_a_room_does_not(self, config, session):
        with session(_task(config, "scheduled", scheduled_job_id=7)) as s:
            assert s.run("get", "portal").returncode == 1

    def test_a_whole_entry_read_waits_as_well(self, config, subject, session):
        with session(_wake(config, subject)) as s:
            answer = credential_request(s, {"type": "vault_entry", "name": "portal"})
        assert answer["reason"] == "credential_not_granted"


def credential_request(session, payload):
    import socket

    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(10)
        sock.connect(session.env["ISTOTA_SKILL_PROXY_SOCK"])
        sock.sendall((json.dumps(payload) + "\n").encode())
        return json.loads(sock.makefile().readline())


class TestThePrompt:
    @pytest.mark.parametrize("wake", [True, False])
    def test_only_a_run_that_needs_the_approval_is_told_to_ask(self, config, subject, wake):
        task_id = _wake(config, subject) if wake else _task(config, "talk", conversation_token="room-a")
        with db.get_db(config.db_path) as conn:
            prompt = executor.build_prompt(
                db.get_task(conn, task_id), [], config, conn=conn, shared_credentials=True,
            )
        assert ("istota-credential request-access NAME" in prompt.system) is wake

    def test_a_subtask_of_a_wake_is_not(self, config, subject):
        task_id = _task(config, "subtask", parent_task_id=_wake(config, subject))
        with db.get_db(config.db_path) as conn:
            prompt = executor.build_prompt(
                db.get_task(conn, task_id), [], config, conn=conn, shared_credentials=True,
            )
        assert "request-access" not in prompt.system
