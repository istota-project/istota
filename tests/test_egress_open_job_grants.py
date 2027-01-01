"""A job on Full access keeps its own host grants on the shell's list (#1335).

Open egress widens WebFetch to any public host. The CONNECT proxy's list stays the
skill-keyed default, so before this a job on Full access lost the hosts its owner had
granted it, while the same job running limited would have reached them. A public job
and a job's correspondent posture get none: they run on strangers' input.
"""

from __future__ import annotations

import pytest

from istota import db
from istota.config import Config, NetworkConfig, NextcloudConfig, SecurityConfig
from istota.rooms import egress
from istota.rooms import scopes as room_scopes
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.skills._types import SkillMeta

USER = "alice"
HOST = "logs.example.com"
SUBJECT = "cron:digest"
ENDPOINT = "192.168.1.10:8080"
INDEX = {"browse": SkillMeta(name="browse", description="x", egress="external")}


@pytest.fixture
def conn(tmp_path):
    path = tmp_path / "istota.db"
    db.init_db(path)
    with db.get_db(path) as c:
        yield c


def _job(conn, *, reach="private") -> int:
    return conn.execute(
        "INSERT INTO scheduled_jobs (user_id, name, cron_expression, prompt, reach) "
        "VALUES (?, 'digest', '0 9 * * *', 'read the logs', ?)",
        (USER, reach),
    ).lastrowid


def _occurrence(conn, job_id, *, unapproved=None):
    task_id = db.create_task(
        conn, prompt="read the logs", user_id=USER, source_type="scheduled",
        scheduled_job_id=job_id,
    )
    if unapproved is not None:
        egress.record_unapproved(conn, task_id, unapproved)
    return db.get_task(conn, task_id)


def _digest(conn, job_id) -> str:
    return egress.job_digest(
        conn.execute("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,)).fetchone(),
    )


def _reach(conn, task):
    return room_scopes.reach_for_task(conn, task, skill_index=INDEX, own_addresses=[])


class TestTheReach:
    def test_a_job_the_ceiling_ran_full_keeps_its_host_grant(self, conn):
        """The reported shape: `scheduled_job_max_unapproved = "full"`, `reach = "full"`,
        `egress = [host]` granted, no `open:` row."""
        job_id = _job(conn, reach="full")
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        reach = _reach(conn, _occurrence(conn, job_id, unapproved="full"))
        assert reach.egress_hosts is None
        assert reach.granted_hosts == {HOST}

    def test_an_approved_open_job_keeps_its_host_grant(self, conn):
        job_id = _job(conn, reach="full")
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        egress.add_grant(conn, USER, SUBJECT, f"open:{_digest(conn, job_id)}", decided_via="web")
        reach = _reach(conn, _occurrence(conn, job_id))
        assert reach.egress_hosts is None
        assert reach.granted_hosts == {HOST}

    def test_a_subtask_of_an_open_job_takes_its_roots_grants(self, conn):
        job_id = _job(conn, reach="full")
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        root = _occurrence(conn, job_id, unapproved="full")
        child = db.get_task(conn, db.create_task(
            conn, prompt="p", user_id=USER, source_type="subtask", parent_task_id=root.id,
        ))
        assert _reach(conn, child).granted_hosts == {HOST}

    def test_a_public_job_gets_none(self, conn):
        """It reads strangers' pages with open WebFetch; an endpoint grant would hand
        those pages the LAN, and the default ceiling runs it public unasked."""
        job_id = _job(conn, reach="public")
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        reach = _reach(conn, _occurrence(conn, job_id, unapproved="public"))
        assert reach.public
        assert reach.granted_hosts == frozenset()

    def test_a_limited_job_carries_its_hosts_on_the_limit_alone(self, conn):
        job_id = _job(conn)
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        reach = _reach(conn, _occurrence(conn, job_id))
        assert reach.egress_hosts == {HOST}
        assert reach.granted_hosts == frozenset()

    def test_an_attended_turn_reads_no_jobs_grant(self, conn):
        egress.add_grant(conn, USER, SUBJECT, HOST, decided_via="web")
        task = db.get_task(conn, db.create_task(
            conn, prompt="p", user_id=USER, source_type="talk", conversation_token="room1",
        ))
        assert _reach(conn, task).granted_hosts == frozenset()

    def test_another_jobs_grant_is_not_read(self, conn):
        job_id = _job(conn, reach="full")
        egress.add_grant(conn, USER, "cron:other", HOST, decided_via="web")
        assert _reach(conn, _occurrence(conn, job_id, unapproved="full")).granted_hosts == frozenset()


def _config(tmp_path, *, private=()):
    config = Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "mount",
        temp_dir=tmp_path / "temp",
        nextcloud=NextcloudConfig(url="https://nc.example.com"),
        security=SecurityConfig(
            sandbox_enabled=True, skill_proxy_enabled=True,
            network=NetworkConfig(enabled=True, extra_hosts=["operator.example.com:443"]),
        ),
        admin_users={USER},
    )
    config.egress.private_hosts = list(private)
    db.init_db(config.db_path)
    return config


class TestTheRuntime:
    """Through the seam the task runs on, to the proxy object it gets."""

    def _proxy(self, config, tmp_path, granted):
        control = tmp_path / "control"
        control.mkdir()
        (tmp_path / "t").mkdir()
        task = db.Task(id=5, status="running", source_type="scheduled", user_id=USER,
                       prompt="p", conversation_token="")
        runtime = task_env.build_task_runtime(
            config, task, user_temp_dir=tmp_path / "t", control_dir=control, task_attempt=1,
            selected_skills=[], skill_index={}, is_admin=True, user_resources=[],
            user_config=None, site_rules=SiteRules(), egress_log=control / "egress-refused.jsonl",
            egress_hosts=None, granted_hosts=frozenset(granted),
        )
        return runtime.net_proxy_ctx

    def test_an_open_task_reaches_its_granted_host(self, tmp_path):
        proxy = self._proxy(_config(tmp_path), tmp_path, {HOST})
        assert f"{HOST}:443" in proxy.allowed_hosts
        assert "operator.example.com:443" in proxy.allowed_hosts
        assert HOST not in proxy.private_hosts
        assert proxy.refusal_log is None

    def test_an_endpoint_still_needs_the_operators_side(self, tmp_path):
        proxy = self._proxy(_config(tmp_path), tmp_path, {ENDPOINT})
        assert ENDPOINT not in proxy.allowed_hosts

    def test_an_endpoint_the_operator_allows_is_listed_and_private(self, tmp_path):
        proxy = self._proxy(_config(tmp_path, private=["192.168.1.10"]), tmp_path, {ENDPOINT})
        assert ENDPOINT in proxy.allowed_hosts
        assert "192.168.1.10" in proxy.private_hosts

    def test_control_without_grants_the_list_is_the_default(self, tmp_path):
        proxy = self._proxy(_config(tmp_path), tmp_path, set())
        assert f"{HOST}:443" not in proxy.allowed_hosts

