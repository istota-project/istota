"""The page's own credential approval, and that no other door gives one (#1391)."""

import argparse

import pytest

from istota import db
from istota.assignments import store as assignments_store
from istota.cli import cmd_egress
from istota.credentials import store as secrets_store
from istota.credentials.broker.bindings import parse_binding
from istota.rooms import egress
from tests.test_egress_routes import BASE, JOBS, ORIGIN, SUBJECT, _grants, _job, login
from tests.test_web_app import app, client, config  # noqa: F401 -- shared fixtures

ASK = "credential:portal"


@pytest.fixture
async def http(client, config, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    config.security.credential_broker.enabled = True
    for user in ("alice", "bob"):
        secrets_store.set_secret(
            config.db_path, user, "vault_entries", "portal", "fixture-value",
            binding=parse_binding("https://portal.example", {}, []),
        )
    await login(client, "alice")
    return client


def _assignment(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        assignment_id = assignments_store.insert_assignment(
            conn, user_id=user, slug="q", title="Q", goal="g", budget={}, dir_relpath="q",
        )
        assignments_store.set_state(conn, assignment_id, "active")
    return f"assignment:{assignment_id}"


async def _approve(http, subject, name="portal", digest="", headers=ORIGIN):
    return await http.post(
        f"{BASE}/credential", json={"subject": subject, "name": name, "digest": digest},
        headers=headers,
    )


async def test_the_owner_approves_sees_and_takes_back_one(http, config):  # noqa: F811
    digest = _job(config)
    listing = (await http.get(JOBS)).json()
    assert listing["credentials"] == [{"name": "portal", "hosts": ["portal.example"]}]
    assert "fixture-value" not in str(listing)
    assert (await _approve(http, SUBJECT, digest=digest)).status_code == 200
    [job] = (await http.get(JOBS)).json()["jobs"]
    assert job["network"]["credentials"] == ["portal"]
    response = await http.post(
        f"{BASE}/grants/remove", json={"subject": SUBJECT, "entry": ASK}, headers=ORIGIN,
    )
    assert response.status_code == 200
    assert _grants(config) == frozenset()


async def test_an_assignment_takes_one_with_no_digest(http, config):  # noqa: F811
    subject = _assignment(config)
    assert (await _approve(http, subject)).status_code == 200
    assert _grants(config, subject=subject) == {ASK}


async def test_text_that_moved_is_refused(http, config):  # noqa: F811
    _job(config)
    response = await _approve(http, SUBJECT, digest="0" * 64)
    assert (response.status_code, response.json()["error"]) == (409, "stale_job")
    assert _grants(config) == frozenset()


async def test_an_unknown_name_and_somebody_elses_subject_are_refused(http, config):  # noqa: F811
    subject = _assignment(config)
    assert (await _approve(http, subject, name="nothing")).status_code == 400
    assert (await _approve(http, _assignment(config, "bob"))).status_code == 404


async def test_it_needs_an_origin_and_a_session(http, config):  # noqa: F811
    subject = _assignment(config)
    assert (await _approve(http, subject, headers={})).status_code == 403
    http.cookies.clear()
    assert (await _approve(http, subject)).status_code in (401, 403)
    assert _grants(config, subject=subject) == frozenset()


async def test_no_other_route_gives_one(http, config):  # noqa: F811
    digest = _job(config)
    with db.get_db(config.db_path) as conn:
        egress.note_refused(conn, "alice", SUBJECT, ASK, origin="declared")
    for path, body in (
        ("grants", {"subject": SUBJECT, "entry": ASK}),
        ("grants", {"subject": SUBJECT, "entry": f"credential:{digest}:portal"}),
        ("access", {"subject": SUBJECT, "access": ASK, "digest": digest}),
        ("declared", {"subject": SUBJECT, "decision": "approve", "entries": [ASK], "digest": digest}),
    ):
        response = await http.post(f"{BASE}/{path}", json=body, headers=ORIGIN)
        assert response.status_code in (400, 409), path
    assert _grants(config) == frozenset()


async def test_with_the_broker_off_nothing_is_offered(http, config):  # noqa: F811
    config.security.credential_broker.enabled = False
    assert (await http.get(JOBS)).json()["credentials"] is None


def test_the_operators_cli_gives_none_and_can_take_one(config, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    monkeypatch.setattr("istota.cli.load_config", lambda *_: config)
    secrets_store.set_secret(
        config.db_path, "alice", "vault_entries", "portal", "v",
        binding=parse_binding("https://portal.example", {}, []),
    )
    subject = _assignment(config)
    fields = {"config": None, "user": "alice", "subject": subject, "digest": None, "json": False}
    for entry in (ASK, "credential"):
        with pytest.raises(SystemExit):
            cmd_egress(argparse.Namespace(egress_action="grant", entry=entry, **fields))
    assert _grants(config, subject=subject) == frozenset()
    with db.get_db(config.db_path) as conn:
        egress.approve_credential(conn, "alice", subject, "portal", "", decided_via="web")
    cmd_egress(argparse.Namespace(egress_action="list", entry=None, **fields))
    assert ASK in capsys.readouterr().out
    cmd_egress(argparse.Namespace(egress_action="revoke", entry=ASK, **fields))
    assert _grants(config, subject=subject) == frozenset()
