"""The routes behind Settings and Admin, Network access: a user asks for a site their
own chats may reach, and an admin decides.

What matters: a user reaches only their own requests and approvals, every decision
needs the admin gate and an origin, a settled request answers 409, and neither a
refusal nor a log line repeats what was asked. An admin's own rules are one list with the
approvals, every row of it can be taken off through one route, and a user's card says
only what concerns them. The existing `/settings/network` routes
refuse the chat subject in `tests/test_egress_routes.py`.
"""

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from istota import db, doctor, user_profiles
from istota.config import UserConfig
from istota.credentials.broker import bindings
from istota.rooms import egress, network_decisions, network_requests, site_rules
from istota.webui import network_request_routes
from tests.test_web_app import app, config  # noqa: F401 -- shared fixtures

API = "/istota/api"
MINE = f"{API}/settings/chat-network"
ADMIN = f"{API}/admin/network"
SITES = f"{ADMIN}/sites"
ORIGIN = {"Origin": "https://example.com"}
HOST = "api.example.com"
OTHER = "files.example.com"
REASON = "canary-reason read the tasks"
NOTE = "canary-note read only"
SITE = "tracker.example"
ALICE = {"user_id": "alice", "display_name": "Alice"}
BOB = {"user_id": "bob", "display_name": "Bob"}
CAROL = {"user_id": "carol", "display_name": "Carol"}
DANA = {"user_id": "dana", "display_name": "Dana"}


@pytest.fixture(autouse=True)
def people(config):  # noqa: F811
    """`carol` and `dana` are admins, `alice` and `bob` are not."""
    config.users["carol"] = UserConfig(display_name="Carol")
    config.users["dana"] = UserConfig(display_name="Dana")
    config.admin_users = {"carol", "dana"}
    for user_id in ("alice", "bob", "carol", "dana"):
        user_profiles.ensure_profile(config.db_path, user_id, display_name=user_id.title())


@pytest.fixture
async def sign_in(app):  # noqa: F811
    import istota.webui.app as mod

    opened = []

    async def _sign_in(user_id):
        http = AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com")
        opened.append(http)
        mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
        response = await http.get("/istota/callback", follow_redirects=False)
        assert response.status_code in (302, 303, 307), response.text
        return http

    yield _sign_in
    for http in opened:
        await http.aclose()


@pytest.fixture
async def alice(sign_in):
    return await sign_in("alice")


@pytest.fixture
async def carol(sign_in):
    return await sign_in("carol")


async def _post(http, path, body=None):
    return await http.post(path, json=body, headers=ORIGIN)


async def _get(http, path):
    response = await http.get(path)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()


def _file(config, user="alice", host=HOST, *, reason=REASON, via="chat"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        row, _new = network_requests.create(conn, config, user, host, reason, via=via)
        conn.commit()
    return row["id"]


def _decide(config, verb, request_id, *, by="carol", note=NOTE):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        getattr(network_decisions, verb)(conn, config, request_id, admin_id=by, note=note)
        conn.commit()


def _row(config, request_id):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return network_requests.get(conn, request_id)


def _granted(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return egress.approved_hosts(conn, user, egress.CHAT_SUBJECT)


def _state(config):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [
            [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in ("network_requests", "egress_grants", "site_rules")
        ]


def _set(config, request_id, **columns):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        for column, value in columns.items():
            conn.execute(f"UPDATE network_requests SET {column} = ? WHERE id = ?", (value, request_id))
        conn.commit()


def _answers(config, user="alice"):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [row[0] for row in conn.execute(
            "SELECT title FROM notifications WHERE user_id = ? AND source = 'network_request_answer' "
            "ORDER BY id", (user,))]


def _rule(config, rule, host=SITE, *, user="", by="carol", note="", at=None):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        getattr(network_decisions, f"{rule}_site")(
            conn, config, host, admin_id=by, user_id=user, note=note)
        if at:
            conn.execute("UPDATE site_rules SET set_at = ? WHERE host = ? AND user_id = ? AND rule = ?",
                         (at, host, user, rule))
            conn.execute("UPDATE network_requests SET decided_at = ? WHERE host = ? AND user_id = ?",
                         (at, host, user))


def _rules(config):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [(row["rule"], row["host"], row["user_id"]) for row in site_rules.list_rules(conn)]


async def _add(http, rule, host=SITE, *, user="", note=""):
    return await _post(http, SITES, {"host": host, "rule": rule, "user_id": user, "note": note})


async def _remove(http, rule, host=SITE, *, user=""):
    return await _post(http, f"{SITES}/remove", {"host": host, "rule": rule, "user_id": user})


class TestWhoMayCallWhat:
    ADMIN_CALLS = [
        ("GET", "", None),
        ("POST", "/requests/{id}/approve", {"note": ""}),
        ("POST", "/requests/{id}/deny", {"note": ""}),
        ("POST", "/revoke", {"user_id": "alice", "host": OTHER}),
        ("POST", "/sites", {"host": "new.example", "rule": "allow", "user_id": "", "note": ""}),
        ("POST", "/sites/remove", {"host": SITE, "rule": "block", "user_id": ""}),
    ]
    USER_CALLS = [
        ("GET", "", None),
        ("POST", "/requests", {"host": "new.example.com", "reason": ""}),
        ("POST", "/requests/{id}/withdraw", None),
        ("POST", "/remove", {"host": OTHER}),
    ]

    @pytest.fixture
    def seeded(self, config):  # noqa: F811
        """One request waiting and one site approved, both `alice`'s own, and one blocked."""
        _rule(config, "block")
        _decide(config, "approve", _file(config, host=OTHER))
        return _file(config)

    def test_the_lists_above_name_every_route(self):
        mounted = {
            (method, route.path)
            for route in network_request_routes.router.routes for method in route.methods
        }
        listed = {
            (method, base + path.replace("{id}", "{request_id}"))
            for base, calls in (("/admin/network", self.ADMIN_CALLS),
                                ("/settings/chat-network", self.USER_CALLS))
            for method, path, _body in calls
        }
        assert mounted == listed

    @pytest.mark.parametrize("method,path,body", ADMIN_CALLS)
    async def test_an_admin_route_refuses_everybody_else(
        self, alice, config, seeded, method, path, body,  # noqa: F811
    ):
        """The user whose request it is included: a grant is never their own to give."""
        before = _state(config)
        response = await alice.request(
            method, ADMIN + path.format(id=seeded), json=body, headers=ORIGIN)
        assert response.status_code == 403, response.text
        assert HOST not in response.text
        assert _state(config) == before

    async def test_an_empty_admins_file_closes_them(self, carol, config, seeded):  # noqa: F811
        config.admin_users = set()
        assert (await carol.get(ADMIN)).status_code == 403
        assert (await _post(carol, f"{ADMIN}/requests/{seeded}/approve", {"note": ""})).status_code == 403
        assert _row(config, seeded)["status"] == "pending"

    @pytest.mark.parametrize("base,method,path,body", [
        *((ADMIN, *call) for call in ADMIN_CALLS), *((MINE, *call) for call in USER_CALLS),
    ])
    async def test_no_session_is_a_401(self, app, config, seeded, base, method, path, body):  # noqa: F811
        before = _state(config)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com") as http:
            response = await http.request(
                method, base + path.format(id=seeded), json=body, headers=ORIGIN)
        assert response.status_code == 401
        assert _state(config) == before

    @pytest.mark.parametrize("who,base,method,path,body", [
        *(("carol", ADMIN, *call) for call in ADMIN_CALLS[1:]),
        *(("alice", MINE, *call) for call in USER_CALLS[1:]),
    ])
    async def test_a_write_from_another_origin_is_refused(
        self, sign_in, config, seeded, who, base, method, path, body,  # noqa: F811
    ):
        http = await sign_in(who)
        before = _state(config)
        response = await http.request(
            method, base + path.format(id=seeded), json=body,
            headers={"Origin": "https://evil.example.net"},
        )
        assert response.status_code == 403
        assert _state(config) == before

    async def test_another_users_request_and_site_are_not_theirs(self, sign_in, config, seeded):  # noqa: F811
        bob = await sign_in("bob")
        before = _state(config)
        for path, body in [(f"/requests/{seeded}/withdraw", None), ("/remove", {"host": OTHER})]:
            response = await _post(bob, MINE + path, body)
            assert response.status_code == 404, path
        assert _state(config) == before
        assert await _get(bob, MINE) == {"approved": [], "pending": [], "denied": []}


class TestAsking:
    async def test_a_request_is_filed_for_the_signed_in_person(self, alice, config):  # noqa: F811
        response = await _post(alice, f"{MINE}/requests", {"host": "API.example.com:443", "reason": REASON})
        assert (response.status_code, response.json()) == (200, {"ok": True, "status": "requested"})
        item, = (await _get(alice, MINE))["pending"]
        assert item["created_at"].endswith("Z")
        row = _row(config, item["id"])
        assert item == {
            "id": row["id"], "host": HOST, "reason": REASON, "created_at": row["created_at"]}
        assert (row["user_id"], row["created_via"], row["task_id"]) == ("alice", "web", None)
        again = await _post(alice, f"{MINE}/requests", {"host": HOST, "reason": "another"})
        assert again.json() == {"ok": True, "status": "already_requested"}
        assert len((await _get(alice, MINE))["pending"]) == 1

    @pytest.mark.parametrize("host,reason", [
        ("https://canary.example.com/x", "invalid_host"),
        ("canary.example.com:8443", "not_a_public_host"),
        ("example.com", "own_host"),
    ])
    async def test_a_host_nobody_can_ask_for_is_said_beside_the_field(
        self, alice, config, host, reason,  # noqa: F811
    ):
        response = await _post(alice, f"{MINE}/requests", {"host": host, "reason": REASON})
        assert response.status_code == 400
        assert (response.json()["error"], response.json()["field"]) == (reason, "host")
        assert "canary" not in response.text
        assert _state(config) == [[], [], []]

    async def test_the_refusals_that_are_a_state_are_409(self, alice, config):  # noqa: F811
        _decide(config, "approve", _file(config, host=OTHER))
        response = await _post(alice, f"{MINE}/requests", {"host": OTHER, "reason": ""})
        assert (response.status_code, response.json()["error"]) == (409, "already_allowed")
        for n in range(network_requests.MAX_PENDING_PER_USER):
            _file(config, host=f"h{n}.example.com")
        response = await _post(alice, f"{MINE}/requests", {"host": HOST, "reason": ""})
        assert (response.status_code, response.json()["error"]) == (409, "too_many")
        config.admin_users = set()
        response = await _post(alice, f"{MINE}/requests", {"host": HOST, "reason": ""})
        assert (response.status_code, response.json()["error"]) == (409, "no_admin")

    async def test_withdrawing(self, alice, config):  # noqa: F811
        request_id = _file(config)
        assert (await _post(alice, f"{MINE}/requests/{request_id}/withdraw")).status_code == 200
        assert _row(config, request_id)["status"] == "withdrawn"
        assert (await _get(alice, MINE))["pending"] == []

        settled = _file(config)
        _decide(config, "deny", settled)
        response = await _post(alice, f"{MINE}/requests/{settled}/withdraw")
        assert (response.status_code, response.json()["error"]) == (409, "already_decided")
        for missing in ("999", "x", "9" * 40):
            assert (await _post(alice, f"{MINE}/requests/{missing}/withdraw")).status_code == 404

    async def test_removing_their_own_site_tells_them_nothing(self, alice, config):  # noqa: F811
        request_id = _file(config)
        _decide(config, "approve", request_id)
        assert (await _post(alice, f"{MINE}/remove", {"host": HOST})).status_code == 200
        assert _granted(config) == frozenset()
        assert (_row(config, request_id)["status"], _row(config, request_id)["decided_by"]) == (
            "revoked", "alice")
        assert _answers(config) == ["Network access approved"]
        assert (await _post(alice, f"{MINE}/remove", {"host": HOST})).status_code == 404

    async def test_what_the_card_reads(self, alice, config):  # noqa: F811
        approved = _file(config, host=OTHER)
        _decide(config, "approve", approved)
        _decide(config, "approve", _file(config, user="bob", host="bob.example.com"))
        denied, old = _file(config, host="no.example.com"), _file(config, host="old.example.com")
        _decide(config, "deny", denied)
        _decide(config, "deny", old)
        long_ago = datetime.now(timezone.utc) - timedelta(days=31)
        _set(config, old, decided_at=long_ago.strftime("%Y-%m-%dT%H:%M:%S.000Z"))
        data = await _get(alice, MINE)
        assert data == {
            "approved": [{
                "host": OTHER, "approved_at": _row(config, approved)["decided_at"], "blocked": False}],
            "pending": [],
            "denied": [{
                "id": denied, "host": "no.example.com", "note": NOTE,
                "decided_at": _row(config, denied)["decided_at"],
            }],
        }


    async def test_it_marks_the_sites_a_block_covers_and_says_nothing_of_anybody_elses(
        self, sign_in, config,  # noqa: F811
    ):
        """Two users with the same two approvals, one block for everyone and one each."""
        alice, bob = await sign_in("alice"), await sign_in("bob")
        for user in ("alice", "bob"):
            for host in ("a.shared.example", "one.example", "two.example", "open.example"):
                _rule(config, "allow", host, user=user)
        _rule(config, "block", "shared.example", note=NOTE)
        _rule(config, "block", "one.example", user="alice", note=NOTE)
        _rule(config, "block", "two.example", user="bob", note=NOTE)
        _rule(config, "block", "unasked.example", user="bob", note=NOTE)
        _rule(config, "allow", "everyone.example", note=NOTE)
        for http, own in ((alice, "one.example"), (bob, "two.example")):
            data = await _get(http, MINE)
            assert {item["host"]: item["blocked"] for item in data["approved"]} == {
                "a.shared.example": True, "one.example": own == "one.example",
                "two.example": own == "two.example", "open.example": False}
            assert {key for item in data["approved"] for key in item} == {
                "host", "approved_at", "blocked"}
            assert (data["pending"], data["denied"]) == ([], [])
            for word in ("canary", "unasked", "everyone.example", '"shared.example'):
                assert word not in json.dumps(data)
        with db.get_db(config.db_path) as conn:
            network_decisions.remove_site_rule(conn, "one.example", "block", user_id="alice", by="carol")
        assert not any(
            item["blocked"] for item in (await _get(alice, MINE))["approved"]
            if item["host"] == "one.example")


class TestDeciding:
    async def test_approve(self, carol, config):  # noqa: F811
        request_id = _file(config)
        response = await _post(carol, f"{ADMIN}/requests/{request_id}/approve", {"note": NOTE})
        assert (response.status_code, response.json()) == (200, {"ok": True})
        assert _granted(config) == {HOST}
        assert _granted(config, "carol") == frozenset()
        row = _row(config, request_id)
        assert (row["status"], row["decided_by"], row["note"]) == ("approved", "carol", NOTE)
        assert _answers(config) == ["Network access approved"]

    async def test_deny_grants_nothing(self, carol, config):  # noqa: F811
        request_id = _file(config)
        response = await _post(carol, f"{ADMIN}/requests/{request_id}/deny", {"note": NOTE})
        assert response.status_code == 200
        assert _granted(config) == frozenset()
        assert (_row(config, request_id)["status"], _row(config, request_id)["note"]) == ("denied", NOTE)

    async def test_the_second_decision_is_a_409(self, carol, config):  # noqa: F811
        decided, withdrawn = _file(config), _file(config, host=OTHER)
        _decide(config, "deny", decided, by="dana")
        with db.get_db(config.db_path) as conn:
            network_requests.withdraw(conn, "alice", withdrawn)
            conn.commit()
        for request_id in (decided, withdrawn):
            before = _state(config)
            for verb in ("approve", "deny"):
                response = await _post(carol, f"{ADMIN}/requests/{request_id}/{verb}", {"note": ""})
                assert (response.status_code, response.json()["error"]) == (409, "already_decided")
            assert _state(config) == before
        for missing in ("999", "x"):
            response = await _post(carol, f"{ADMIN}/requests/{missing}/approve", {"note": ""})
            assert response.status_code == 404

    async def test_a_stored_host_that_no_longer_parses_stays_waiting(self, carol, config):  # noqa: F811
        request_id = _file(config)
        _set(config, request_id, host="*.canary.example.com")
        response = await _post(carol, f"{ADMIN}/requests/{request_id}/approve", {"note": ""})
        assert (response.status_code, response.json()["error"]) == (400, "invalid_host")
        assert "canary" not in response.text
        assert _row(config, request_id)["status"] == "pending"
        assert _granted(config) == frozenset()

    async def test_revoke(self, carol, config):  # noqa: F811
        _decide(config, "approve", _file(config))
        _decide(config, "approve", _file(config, user="bob"))
        body = {"user_id": "alice", "host": HOST}
        assert (await _post(carol, f"{ADMIN}/revoke", body)).status_code == 200
        assert (_granted(config), _granted(config, "bob")) == (frozenset(), {HOST})
        assert _answers(config)[-1] == "Network access removed"
        assert (await _post(carol, f"{ADMIN}/revoke", body)).status_code == 404


class TestWhatTheAdminPageReads:
    def _credential(self, config, name, hosts, user="alice"):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO secrets (user_id, service, key, encrypted_value) VALUES (?, 'vault_entries', ?, 'sealed')",
                (user, name),
            )
            bindings.put_binding(conn, user, name, {
                "hosts": hosts, "headers": [], "revealable": False, "source": "local"})
            conn.commit()

    async def test_a_waiting_request(self, carol, config):  # noqa: F811
        self._credential(config, "portal", [HOST])
        self._credential(config, "elsewhere", [f"{OTHER}:8443"])
        denied = _file(config)
        _decide(config, "deny", denied, by="dana")
        _decide(config, "deny", _file(config, user="bob"))
        first = _file(config, reason="Read\u200b tasks")
        second = _file(config, host=OTHER, via="web")
        theirs = _file(config, user="bob")
        pending = (await _get(carol, ADMIN))["pending"]
        assert [item["id"] for item in pending] == [first, second, theirs]
        assert pending[0] == {
            "id": first,
            "user": {"user_id": "alice", "display_name": "Alice"},
            "host": HOST,
            "reason": "Read\\u{200b} tasks",
            "created_via": "chat",
            "created_at": _row(config, first)["created_at"],
            "has_credential": True,
            "earlier_denials": [{
                "decided_by": {"user_id": "dana", "display_name": "Dana"},
                "decided_at": _row(config, denied)["decided_at"],
                "note": NOTE,
            }],
        }
        assert (pending[1]["created_via"], pending[1]["has_credential"], pending[1]["earlier_denials"]) == (
            "web", False, [])
        assert pending[2]["user"]["user_id"] == "bob"
        assert pending[2]["has_credential"] is False
        assert len(pending[2]["earlier_denials"]) == 1
        # The admin learns that there is one, not what it is called.
        assert "portal" not in str(pending)

    async def test_approved_sites_and_recent_decisions(self, carol, config):  # noqa: F811
        approved, denied = _file(config), _file(config, host=OTHER, via="web")
        _decide(config, "approve", approved, by="dana")
        _decide(config, "deny", denied)
        gone = _file(config, host="gone.example.com")
        with db.get_db(config.db_path) as conn:
            egress.approve_chat_host(conn, "bob", OTHER)
            network_requests.withdraw(conn, "alice", gone)
            conn.commit()
        del config.users["dana"]
        data = await _get(carol, ADMIN)
        assert data["pending"] == []
        dana = {"user_id": "dana", "display_name": "dana"}
        assert data["approved"] == [
            {
                "user": {"user_id": "alice", "display_name": "Alice"}, "host": HOST, "reason": REASON,
                "approved_by": dana, "approved_at": _row(config, approved)["decided_at"],
            },
            {
                "user": {"user_id": "bob", "display_name": "Bob"}, "host": OTHER, "reason": "",
                "approved_by": None, "approved_at": None,
            },
        ]
        assert [item["id"] for item in data["decided"]] == [denied, approved]
        assert data["decided"][0] == {
            "id": denied, "user": {"user_id": "alice", "display_name": "Alice"}, "host": OTHER,
            "reason": REASON, "created_via": "web",
            "created_at": _row(config, denied)["created_at"], "status": "denied", "note": NOTE,
            "decided_by": {"user_id": "carol", "display_name": "Carol"},
            "decided_at": _row(config, denied)["decided_at"],
        }

    @pytest.mark.parametrize("sandbox,network,verdict,limited", [
        (True, True, True, True), (True, True, None, True), (True, True, False, False),
        (False, True, None, False), (True, False, True, False),
    ])
    async def test_whether_programs_are_limited_here(
        self, carol, config, monkeypatch, sandbox, network, verdict, limited,  # noqa: F811
    ):
        """The daemon's word where it has one: a flag says what was asked for."""
        config.security.sandbox_enabled = sandbox
        config.security.network.enabled = network
        monkeypatch.setattr(doctor, "daemon_sandbox_verdict", lambda _config: verdict)
        assert (await _get(carol, ADMIN))["programs_limited"] is limited


class TestTheListOfSites:
    async def test_a_fresh_install(self, carol):
        data = await _get(carol, ADMIN)
        assert data["sites"] == []
        assert data["users"] == [ALICE, BOB, CAROL, DANA]

    async def test_rules_and_approvals_are_one_list_the_newest_first(self, carol, config):  # noqa: F811
        approved = _file(config)
        _decide(config, "approve", approved, by="dana")
        _set(config, approved, decided_at="2027-01-02T00:00:00.000Z")
        _rule(config, "allow", "open.example", note=NOTE, at="2027-01-04T00:00:00.000Z")
        _rule(config, "allow", "asked-nothing.example", user="bob", note=NOTE,
              at="2027-01-03T00:00:00.000Z")
        _rule(config, "block", SITE, by="dana", at="2027-01-01T00:00:00.000Z")
        _rule(config, "block", "192.0.2.7", user="bob", at="2027-01-05T00:00:00.000Z")
        with db.get_db(config.db_path) as conn:
            egress.approve_chat_host(conn, "alice", OTHER)  # with no request behind it
        assert (await _get(carol, ADMIN))["sites"] == [
            {"host": "192.0.2.7", "rule": "block", "user": BOB, "note": "", "set_by": CAROL,
             "set_at": "2027-01-05T00:00:00.000Z", "blocked_by": None},
            {"host": "open.example", "rule": "allow", "user": None, "note": NOTE, "set_by": CAROL,
             "set_at": "2027-01-04T00:00:00.000Z", "blocked_by": None},
            {"host": "asked-nothing.example", "rule": "allow", "user": BOB, "note": NOTE,
             "set_by": CAROL, "set_at": "2027-01-03T00:00:00.000Z", "blocked_by": None},
            {"host": HOST, "rule": "allow", "user": ALICE, "note": NOTE, "set_by": DANA,
             "set_at": "2027-01-02T00:00:00.000Z", "blocked_by": None},
            {"host": SITE, "rule": "block", "user": None, "note": "", "set_by": DANA,
             "set_at": "2027-01-01T00:00:00.000Z", "blocked_by": None},
            {"host": OTHER, "rule": "allow", "user": ALICE, "note": "", "set_by": None,
             "set_at": None, "blocked_by": None},
        ]

    async def test_an_allow_names_the_block_that_is_over_it(self, carol, config):  # noqa: F811
        _rule(config, "allow", "a.wide.example")
        _rule(config, "allow", "narrow.example")
        for user in ("alice", "bob"):
            _rule(config, "allow", "b.wide.example", user=user)
            _rule(config, "allow", "a.narrow.example", user=user)
        _rule(config, "block", "wide.example")
        _rule(config, "block", "narrow.example", user="alice")
        listed = (await _get(carol, ADMIN))["sites"]
        found = {
            (item["host"], item["user"] and item["user"]["user_id"]): item["blocked_by"]
            for item in listed if item["rule"] == "allow"}
        assert found == {
            ("a.wide.example", None): "wide.example",
            # Blocked for one user only, so it still holds for the others.
            ("narrow.example", None): None,
            ("b.wide.example", "alice"): "wide.example", ("b.wide.example", "bob"): "wide.example",
            ("a.narrow.example", "alice"): "narrow.example", ("a.narrow.example", "bob"): None,
        }
        assert {item["blocked_by"] for item in listed if item["rule"] == "block"} == {None}

    async def test_a_disabled_sign_in_is_still_somebody_to_block(self, carol, config):  # noqa: F811
        """It stops no job of theirs. A removed account is no longer offered."""
        config._configured_user_ids = set()
        with db.get_db(config.db_path) as conn:
            conn.execute(
                "INSERT INTO web_auth_identities (user_id, email, disabled) "
                "VALUES ('bob', 'bob@example.org', 1)")
            conn.execute("DELETE FROM user_profiles WHERE user_id = 'alice'")
        assert (await _get(carol, ADMIN))["users"] == [BOB, CAROL, DANA]
        assert (await _add(carol, "block", user="bob")).status_code == 200
        assert (await _add(carol, "allow", user="alice")).status_code == 404


    async def test_the_one_local_user_needs_no_account(self, app, config):  # noqa: F811
        config.users.clear()
        config.admin_users = {"solo"}
        with db.get_db(config.db_path) as conn:
            conn.execute("DELETE FROM user_profiles")
        config.web.auth = ["none"]
        async with AsyncClient(transport=ASGITransport(app=app), base_url=f"http://localhost:{config.web.port}") as http:
            solo = {"user_id": "solo", "display_name": "solo"}
            assert (await _get(http, ADMIN))["users"] == [solo]
            body = {"host": SITE, "rule": "block", "user_id": "solo", "note": ""}
            assert (await http.post(SITES, json=body)).status_code == 200
            assert [item["user"] for item in (await _get(http, ADMIN))["sites"]] == [solo]


class TestAddingASite:
    async def test_allow_for_everyone(self, carol, config):  # noqa: F811
        waiting = _file(config, host="Open.example")
        response = await _add(carol, "allow", " OPEN.example. ", note=NOTE)
        assert (response.status_code, response.json()) == (200, {"ok": True})
        assert response.headers["cache-control"] == "no-store"
        assert _rules(config) == [("allow", "open.example", "")]
        assert (_row(config, waiting)["status"], _row(config, waiting)["decided_by"]) == (
            "approved", "carol")
        [grant, rule] = sorted((await _get(carol, ADMIN))["sites"], key=lambda item: item["user"] is None)
        assert (rule["user"], rule["note"], rule["set_by"]) == (None, NOTE, CAROL)
        assert (grant["user"], grant["host"]) == (ALICE, "open.example")

    async def test_allow_for_one_user_is_a_chat_approval(self, sign_in, carol, config):  # noqa: F811
        assert (await _add(carol, "allow", user="bob", note=NOTE)).status_code == 200
        assert (_rules(config), _granted(config, "bob"), _granted(config)) == ([], {SITE}, frozenset())
        [mine] = (await _get(await sign_in("bob"), MINE))["approved"]
        assert (mine["host"], mine["blocked"]) == (SITE, False)
        assert _answers(config, "bob") == ["Network access approved"]
        [decided] = (await _get(carol, ADMIN))["decided"]
        assert (decided["created_via"], decided["reason"], decided["decided_by"]) == ("admin", "", CAROL)

    async def test_block(self, carol, config):  # noqa: F811
        waiting = _file(config, host=f"api.{SITE}")
        assert (await _add(carol, "block", note=NOTE)).status_code == 200
        assert (await _add(carol, "block", "192.0.2.7", user="bob")).status_code == 200
        assert set(_rules(config)) == {("block", SITE, ""), ("block", "192.0.2.7", "bob")}
        assert _row(config, waiting)["status"] == "denied"

    @pytest.mark.parametrize("rule,host,reason", [
        ("allow", "https://canary.example.net/x", "invalid_host"),
        ("block", "https://canary.example.net/x", "invalid_host"),
        ("block", "canary", "invalid_host"),
        ("block", "canary.example.net:8443", "invalid_host"),
        ("allow", "canary.example.net:8443", "not_a_public_host"),
        ("allow", "example.com", "own_host"),
        ("block", "example.com", "own_host"),
    ])
    async def test_a_site_it_cannot_take_is_said_beside_the_field(
        self, carol, config, rule, host, reason,  # noqa: F811
    ):
        response = await _add(carol, rule, host, note=NOTE)
        assert response.status_code == 400
        assert (response.json()["error"], response.json()["field"]) == (reason, "host")
        assert "canary" not in response.text
        assert _state(config) == [[], [], []]

    @pytest.mark.parametrize("host", [
        "192.0.2.7", " 192.0.2.7 ", "192.0.2.7:443", "192.0.2.7:8080", "2001:db8::1", "[2001:db8::1]",
        "[2001:db8::1]:443",
    ])
    async def test_an_address_can_only_be_blocked(self, sign_in, carol, config, host):  # noqa: F811
        """A user who asks for one still hears of the port that a grant of one needs."""
        for user in ("", "bob"):
            response = await _add(carol, "allow", host, user=user)
            assert (response.status_code, response.json()) == (400, {
                "error": "invalid_host", "field": "host",
                "detail": "Only a name can be allowed. An address can be blocked."})
        asked = await _post(await sign_in("alice"), f"{MINE}/requests", {"host": host, "reason": ""})
        assert asked.status_code == 400
        assert "blocked" not in asked.text
        assert _state(config) == [[], [], []]

    async def test_the_refusals_that_are_a_state_are_409(self, carol, config):  # noqa: F811
        _rule(config, "block")
        _rule(config, "allow", "open.example")
        before = _state(config)
        for rule, host, user, reason, detail in [
            ("allow", f"api.{SITE}", "", "blocked_site", f"Blocked by {SITE}. Remove that block first."),
            ("allow", SITE, "bob", "blocked_site", f"Blocked by {SITE}. Remove that block first."),
            ("block", SITE, "", "already_blocked", f"{SITE} is already blocked for everyone."),
            ("block", f"api.{SITE}", "bob", "already_blocked", f"{SITE} is already blocked for everyone."),
            ("allow", "open.example", "", "already_allowed", "That site is already allowed for everyone."),
            ("allow", "open.example", "bob", "already_allowed", "That site is already allowed for everyone."),
        ]:
            response = await _add(carol, rule, host, user=user)
            assert (response.status_code, response.json()) == (
                409, {"error": reason, "detail": detail, "field": None}), (rule, host, user)
        assert _state(config) == before

    async def test_a_waiting_request_that_a_block_covers_cannot_be_approved(self, carol, config):  # noqa: F811
        request_id = _file(config, host=f"api.{SITE}")
        with db.get_db(config.db_path) as conn:  # as a block that came while the page was open
            conn.execute("INSERT INTO site_rules VALUES (?, '', 'block', '', 'dana', 'now')", (SITE,))
        response = await _post(carol, f"{ADMIN}/requests/{request_id}/approve", {"note": ""})
        assert (response.status_code, response.json()["error"]) == (409, "blocked_site")
        assert (_row(config, request_id)["status"], _granted(config)) == ("pending", frozenset())

    @pytest.mark.parametrize("rule", ["allow", "block"])
    async def test_a_user_there_is_not(self, carol, config, rule):  # noqa: F811
        """A rule for a name nobody has yet would wait for whoever gets it."""
        response = await _add(carol, rule, user="canary-nobody")
        assert (response.status_code, response.json()["error"]) == (404, "not_found")
        assert "canary" not in response.text
        assert _state(config) == [[], [], []]


class TestRemovingASite:
    async def test_every_row_of_the_list_goes_by_what_it_says(self, carol, config):  # noqa: F811
        """One allow of each scope, one block of each scope, rows that somebody wrote by
        hand, and rows of an account that is gone."""
        _rule(config, "allow", "open.example")
        _rule(config, "allow", "open.example.net", user="alice")
        _rule(config, "block", "open.example")
        _rule(config, "block", "my_bucket.example.net", user="bob")
        _rule(config, "block", "2001:db8::1")
        with db.get_db(config.db_path) as conn:
            for user, entry in (("alice", "*.hand.example"), ("bob", "HAND.example"),
                                ("gone", "hand.example"), ("gone", "two.hand.example:443")):
                conn.execute("INSERT INTO egress_grants (user_id, subject, entry, decided_via) "
                             "VALUES (?, 'chat', ?, 'admin')", (user, entry))
            conn.execute("INSERT INTO site_rules VALUES ('Hand.example:8443', '', 'allow', '', 'x', 't')")
            conn.execute("INSERT INTO site_rules VALUES ('hand.example', 'gone', 'block', '', 'x', 't')")
        listed = (await _get(carol, ADMIN))["sites"]
        assert len(listed) == 11
        while listed:
            row = listed.pop()
            user = row["user"]["user_id"] if row["user"] else ""
            response = await _remove(carol, row["rule"], row["host"], user=user)
            assert (response.status_code, response.json()) == (200, {"ok": True}), row
            assert (await _get(carol, ADMIN))["sites"] == listed, row
            assert (await _remove(carol, row["rule"], row["host"], user=user)).status_code == 404

    async def test_one_users_allow_is_revoked_and_they_hear_of_it(self, carol, config):  # noqa: F811
        request_id = _file(config)
        _decide(config, "approve", request_id)
        _rule(config, "allow", HOST, user="bob")
        assert (await _remove(carol, "allow", HOST, user="alice")).status_code == 200
        assert (_granted(config), _granted(config, "bob")) == (frozenset(), {HOST})
        assert (_row(config, request_id)["status"], _row(config, request_id)["decided_by"]) == (
            "revoked", "carol")
        assert _answers(config)[-1] == "Network access removed"

    async def test_the_scope_and_the_rule_are_part_of_what_is_removed(self, carol, config):  # noqa: F811
        _rule(config, "allow")
        _rule(config, "block", user="alice")
        before = _state(config)
        for rule, user in (("block", ""), ("block", "bob"), ("allow", "alice"), ("block", "nobody")):
            assert (await _remove(carol, rule, user=user)).status_code == 404, (rule, user)
        assert _state(config) == before

    async def test_without_the_block_an_allow_counts_again(self, carol, config):  # noqa: F811
        _rule(config, "allow", f"api.{SITE}")
        _rule(config, "block")
        assert [item["blocked_by"] for item in (await _get(carol, ADMIN))["sites"]
                if item["rule"] == "allow"] == [SITE]
        assert (await _remove(carol, "block")).status_code == 200
        [left] = (await _get(carol, ADMIN))["sites"]
        assert (left["host"], left["blocked_by"]) == (f"api.{SITE}", None)


class TestBodiesAndLogs:
    @pytest.mark.parametrize("path,body,error,field", [
        ("", {"rule": "canary", "note": ""}, "invalid_rule", "rule"),
        ("", {"rule": "", "note": ""}, "invalid_rule", "rule"),
        ("/remove", {"rule": "canary"}, "invalid_rule", "rule"),
        ("", {"rule": "block"}, "invalid_body", None),
        ("", {"rule": "block", "note": None}, "invalid_body", None),
        ("", {"rule": "block", "note": "", "set_by": "dana"}, "invalid_body", None),
        ("/remove", {"rule": "block", "note": ""}, "invalid_body", None),
    ])
    async def test_a_site_body_that_is_not_the_expected_one(
        self, carol, config, path, body, error, field,  # noqa: F811
    ):
        _rule(config, "block")
        before = _state(config)
        response = await _post(carol, SITES + path, {"host": SITE, "user_id": "", **body})
        assert response.status_code == 400
        assert (response.json()["error"], response.json()["field"]) == (error, field)
        assert "canary" not in response.text
        assert _state(config) == before

    @pytest.mark.parametrize("path", ["", "/remove"])
    async def test_a_site_body_that_is_too_large(self, carol, config, path):  # noqa: F811
        response = await _post(carol, SITES + path, {"host": "x" * 20_000})
        assert (response.status_code, response.json()["error"]) == (413, "invalid_body")
        assert _state(config) == [[], [], []]

    @pytest.mark.parametrize("content,status", [
        (b'{"host": "canary.example.com"}', 400),
        (b'{"host": "canary.example.com", "reason": 1}', 400),
        (b'{"host": "canary.example.com", "reason": "", "user_id": "bob"}', 400),
        (b'{"host": "canary.example.com", "reason": "\\ud800"}', 400),
        (b"canary", 400),
        (b'{"host": "canary.example.com", "reason": "' + b"x" * 20_000 + b'"}', 413),
    ])
    async def test_a_body_that_is_not_the_expected_one(self, alice, config, content, status):  # noqa: F811
        response = await alice.post(f"{MINE}/requests", content=content, headers=ORIGIN)
        assert (response.status_code, response.json()["error"]) == (status, "invalid_body")
        assert "canary" not in response.text
        assert _state(config) == [[], [], []]

    async def test_no_line_names_the_site_the_reason_or_the_note(
        self, alice, carol, config, caplog, monkeypatch,  # noqa: F811
    ):
        with caplog.at_level(logging.DEBUG):
            await _post(alice, f"{MINE}/requests", {"host": HOST, "reason": REASON})
            await _post(alice, f"{MINE}/requests", {"host": f"https://{OTHER}", "reason": REASON})
            first = (await _get(alice, MINE))["pending"][0]["id"]
            await _post(carol, f"{ADMIN}/requests/{first}/approve", {"note": NOTE})
            await _get(carol, ADMIN)
            await _post(carol, f"{ADMIN}/revoke", {"user_id": "alice", "host": HOST})

            for rule, user in (("allow", "bob"), ("allow", ""), ("block", "")):
                assert (await _add(carol, rule, HOST, user=user, note=NOTE)).status_code == 200
                assert (await _add(carol, rule, HOST, user=user, note=NOTE)).status_code == 409
            await _add(carol, "allow", f"https://{OTHER}", note=NOTE)
            await _get(carol, ADMIN)
            for rule, user in (("allow", "bob"), ("allow", ""), ("block", "")):
                assert (await _remove(carol, rule, HOST, user=user)).status_code == 200

            def broken(*_args, **_kwargs):
                raise sqlite3.OperationalError(f"near {HOST}")

            second = _file(config)
            monkeypatch.setattr(network_decisions, "deny", broken)
            monkeypatch.setattr(network_requests, "list_pending", broken)
            monkeypatch.setattr(network_decisions, "remove_site_rule", broken)
            # The second of these has written its rule by the time the read fails.
            failed = [await _remove(carol, "block", HOST), await _add(carol, "block", HOST, note=NOTE)]
            denied = await _post(carol, f"{ADMIN}/requests/{second}/deny", {"note": NOTE})
            listed = await carol.get(ADMIN)
        assert _rules(config) == []
        for response in (*failed, denied, listed):
            assert (response.status_code, response.json()["error"]) == (500, "error")
            assert HOST not in response.text
        assert "network_request_approved user=alice admin=carol" in caplog.text
        assert "OperationalError" in caplog.text
        for word in (HOST, OTHER, "canary"):
            assert word not in caplog.text
