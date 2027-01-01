"""Access decides who may read a credential, as it decides who may send it (#1487).

Driven through the real `SkillProxy` socket. What matters: a read is refused in a room,
or on a schedule, that the credential's access leaves out; a readable credential needs
no site for access; and one stored before that rule keeps the reach it had, once.
"""

import json
import os
import shutil
import socket
import tempfile
from pathlib import Path

import pytest

from istota import db
from istota.assignments import store as assignments_store
from istota.config import Config, UserConfig
from istota.credentials import store as secrets_store
from istota.credentials.broker import grants
from istota.credentials.broker.bindings import parse_binding
from istota.rooms import egress
from istota.rooms.site_rules import SiteRules
from istota.sandbox import task_env
from istota.sandbox.skill_proxy import SkillProxy

USER = "alice"
VALUE = "fixture-readable-value"
READS = ("vault_credential", "vault_entry")


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    config = Config(db_path=tmp_path / "istota.db", temp_dir=tmp_path / "temp",
                    users={USER: UserConfig()})
    config.security.credential_broker.enabled = True
    config.security.credential_broker.enforce_reveal = True
    db.init_db(config.db_path)
    return config


def _store(config, name="signing_key", *, site="", readable=True):
    secrets_store.set_secret(
        config.db_path, USER, "vault_entries", name, VALUE,
        binding=parse_binding(site, {}, ["istota:reveal"] if readable else [], source="local"),
    )


def _grant(config, name="signing_key", **policy):
    with db.get_db(config.db_path) as conn:
        return grants.put_grant(conn, USER, name, **policy)


def _task(config, *, room="room-a", scheduled=False, source="talk", **fields):
    with db.get_db(config.db_path) as conn:
        task_id = db.create_task(
            conn, user_id=USER, prompt="x", source_type=source, conversation_token=room,
            scheduled_job_id=7 if scheduled else None, **fields)
        conn.commit()
        grants.ensure_credential_grants(conn, task_id, USER)
    return task_id


class _Session:
    def __init__(self, config, task_id):
        self.dir = Path(tempfile.mkdtemp(prefix="ra_", dir="/tmp"))
        self.sock = self.dir / "s.sock"
        self.proxy = SkillProxy(
            self.sock, {}, {}, task_id=task_id, config=config, user_id=USER,
            vault_credentials={"signing_key": VALUE, "portal": VALUE},
        )

    def __enter__(self):
        self.proxy.__enter__()
        self.proxy.authorize_pid(os.getpid())
        return self

    def __exit__(self, *exc):
        self.proxy.__exit__(*exc)
        shutil.rmtree(self.dir, ignore_errors=True)

    def ask(self, **payload):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(str(self.sock))
            sock.sendall((json.dumps(payload) + "\n").encode())
            return json.loads(sock.makefile().readline())

    def read(self, kind, name="signing_key"):
        """The value served, or the reason for refusing it."""
        reply = self.ask(type=kind, name=name)
        if "reason" in reply:
            assert VALUE not in json.dumps(reply)
            return reply["reason"]
        return reply["value"] if kind == "vault_credential" else reply["fields"]["password"]


@pytest.mark.parametrize("kind", READS)
@pytest.mark.parametrize("site", ["https://portal.example", ""])
class TestAReadFollowsAccess:
    def test_only_in_the_rooms_allowed(self, config, kind, site):
        _store(config, site=site)
        _grant(config, scope_mode="rooms", rooms=["room-a"])
        with _Session(config, _task(config, room="room-a")) as s:
            assert s.read(kind) == VALUE
        with _Session(config, _task(config, room="room-b")) as s:
            assert s.read(kind) == "credential_not_granted"

    def test_on_a_schedule_only_where_that_is_allowed(self, config, kind, site):
        _store(config, site=site)
        _grant(config, allow_scheduled=False)
        with _Session(config, _task(config, scheduled=True, source="scheduled")) as s:
            assert s.read(kind) == "credential_not_granted"
        _grant(config, allow_scheduled=True)
        with _Session(config, _task(config, scheduled=True, source="scheduled")) as s:
            assert s.read(kind) == VALUE

    def test_taking_or_changing_access_stops_a_running_task(self, config, kind, site):
        _store(config, site=site)
        _grant(config)
        with _Session(config, _task(config)) as s:
            assert s.read(kind) == VALUE
            _grant(config, allow_scheduled=True)
            assert s.read(kind) == "credential_changed"
            with db.get_db(config.db_path) as conn:
                grants.revoke_grant(conn, USER, "signing_key")
            assert s.read(kind) == "credential_not_granted"

    def test_the_broker_off_reads_as_before(self, config, kind, site):
        config.security.credential_broker.enabled = False
        _store(config, site=site)
        with _Session(config, _task(config)) as s:
            assert s.read(kind) == VALUE

    def test_reveal_not_enforced_still_asks_for_access(self, config, kind, site):
        config.security.credential_broker.enforce_reveal = False
        _store(config, site=site)
        with _Session(config, _task(config)) as s:
            assert s.read(kind) == "credential_not_granted"


@pytest.mark.parametrize("kind", READS)
def test_a_credential_nobody_may_read_says_so_with_and_without_access(config, kind):
    _store(config, "portal", site="https://portal.example", readable=False)
    for grant in (False, True):
        if grant:
            _grant(config, "portal")
        with _Session(config, _task(config)) as s:
            assert s.read(kind, "portal") == "credential_brokered"


@pytest.mark.parametrize("kind", READS)
def test_a_credential_made_in_this_attempt_needs_no_snapshot(config, kind):
    _store(config)
    with _Session(config, _task(config)) as s:
        s.proxy._created_names.add("signing_key")
        assert s.read(kind) == VALUE


def test_the_list_says_what_this_task_may_use(config):
    _store(config)
    _grant(config, scope_mode="rooms", rooms=["room-a"])
    for room, answer in (("room-a", "granted"), ("room-b", "ungranted")):
        with _Session(config, _task(config, room=room)) as s:
            reply = s.ask(type="vault_list")
        assert {c["name"]: c["grant"] for c in reply["credentials"]}["signing_key"] == answer


def test_the_list_counts_a_credential_this_attempt_made(config):
    _store(config)
    with _Session(config, _task(config)) as s:
        s.proxy._created_names.add("signing_key")
        rows = {row["name"]: row["grant"] for row in s.ask(type="vault_list")["credentials"]}
    assert rows["signing_key"] == "granted"


@pytest.mark.parametrize("source", ["istota_file", "cli"])
def test_a_task_in_no_room_reads_nothing(config, source):
    _store(config)
    _grant(config, allow_scheduled=True)
    with _Session(config, _task(config, room=None, source=source)) as s:
        assert s.read("vault_credential") == "credential_not_granted"


def test_a_readable_credential_without_a_site_is_never_sent(config):
    _store(config)
    _grant(config)
    task_id = _task(config)
    with db.get_db(config.db_path) as conn:
        assert grants.check_credential_use(conn, task_id, USER, "signing_key") is None
        assert grants.check_credential_grant(
            conn, task_id, USER, "signing_key", "portal.example", "authorization",
        ) == "credential_not_bound"


def test_a_credential_neither_sent_nor_read_takes_no_access(config):
    _store(config, readable=False)
    with pytest.raises(ValueError, match="needs a site"):
        _grant(config)


def test_an_assignment_reads_one_without_a_site_once_approved(config):
    _store(config)
    _grant(config, allow_scheduled=True)
    with db.get_db(config.db_path) as conn:
        assignment = assignments_store.insert_assignment(
            conn, user_id=USER, slug="q", title="Q", goal="g", budget={}, dir_relpath="q")
        assignments_store.set_state(conn, assignment, "active")

    def wake():
        return _task(config, room=None, source="assignment", assignment_id=assignment)

    with _Session(config, wake()) as s:
        assert s.read("vault_credential") == "credential_not_granted"
    with db.get_db(config.db_path) as conn:
        egress.approve_credential(
            conn, USER, f"assignment:{assignment}", "signing_key", "", decided_via="web")
    with _Session(config, wake()) as s:
        assert s.read("vault_credential") == VALUE


class TestTheOneTimeGrant:
    """A readable credential without a site was read in every room, with no access to show."""

    @pytest.fixture(autouse=True)
    def upgraded(self, config):
        with db.get_db(config.db_path) as conn:
            db.kv_set(conn, USER, grants.NAMESPACE, "granted_existing", "1")

    def _runtime(self, config):
        """Task setup as the executor runs it, then the credential's grant."""
        with db.get_db(config.db_path) as conn:
            task_id = db.create_task(conn, user_id=USER, prompt="x", source_type="talk",
                                     conversation_token="room-a")
        with db.get_db(config.db_path) as conn:
            task = db.get_task(conn, task_id)
        work, control = config.temp_dir / USER, config.temp_dir / "control"
        for path in (work, control):
            path.mkdir(parents=True, exist_ok=True)
        task_env.build_task_runtime(
            config, task, user_temp_dir=work, control_dir=control, selected_skills=[],
            skill_index={}, is_admin=False, user_resources=[], user_config=None, site_rules=SiteRules(),
            discovered_calendars=[], task_attempt=1,
        )
        return self._current(config), task_id

    def _current(self, config, name="signing_key"):
        with db.get_db(config.db_path) as conn:
            return grants.get_grant(conn, USER, name)

    def test_it_keeps_its_reach_from_the_first_task(self, config):
        _store(config)
        _store(config, "portal", site="https://portal.example")
        grant, task_id = self._runtime(config)
        assert (grant["scope_mode"], grant["allow_scheduled"], grant["allow_http"]) == ("all", True, False)
        # One with a site had access to show, and having none was a choice.
        assert self._current(config, "portal") is None
        with _Session(config, task_id) as s:
            assert s.read("vault_credential") == VALUE

    def test_it_runs_once(self, config):
        _store(config)
        self._runtime(config)
        with db.get_db(config.db_path) as conn:
            grants.revoke_grant(conn, USER, "signing_key")
        assert self._runtime(config)[0] is None
        _store(config, "portal")
        self._runtime(config)
        assert self._current(config, "portal") is None

    def test_a_declined_one_stays_without(self, config):
        _store(config)
        with db.get_db(config.db_path) as conn:
            db.kv_set(conn, USER, grants.NAMESPACE, "auto:signing_key", grants.AUTO_GRANT_DECLINED)
        assert self._runtime(config)[0] is None

    def test_granting_everything_counts_as_it(self, config):
        _store(config)
        with db.get_db(config.db_path) as conn:
            db.kv_delete(conn, USER, grants.NAMESPACE, "granted_existing")
        with db.get_db(config.db_path) as conn:
            assert grants.grant_what_exists(conn, USER) == 1
            grants.revoke_grant(conn, USER, "signing_key")
        assert self._runtime(config)[0] is None

    @pytest.mark.parametrize("site", ["", "https://portal.example"])
    def test_a_revoke_before_the_first_task_holds(self, config, site):
        _store(config, site=site)
        _store(config, "untouched", site="https://other.example")
        with db.get_db(config.db_path) as conn:
            db.kv_delete(conn, USER, grants.NAMESPACE, "granted_existing")
            grants.grant_readable_existing(conn, USER)
            if site:
                grants.put_grant(conn, USER, "signing_key")
            grants.revoke_grant(conn, USER, "signing_key")
        assert self._runtime(config)[0] is None
        assert self._current(config, "untouched") is not None

    def test_a_field_that_cannot_be_granted_alone_stops_no_task(self, config):
        _store(config, readable=False)
        secrets_store.set_secret(
            config.db_path, USER, "vault_entries", "signing_key_username", "alice",
            binding=parse_binding("", {}, ["istota:reveal"]) | {"credential": "signing_key"},
        )
        assert self._runtime(config)[0] is None

    def test_the_settings_page_shows_it_before_any_task(self, config, monkeypatch):
        from istota.webui import app as web

        _store(config)
        monkeypatch.setattr(web, "_config", config)
        rows = {row["name"]: row for row in web._credential_settings(USER)["credentials"]}
        assert rows["signing_key"]["grant"]["scope_mode"] == "all"
        web._credential_settings(USER, "delete", "signing_key")
        assert self._runtime(config)[0] is None
