"""The routes behind Settings and Admin, Network access: a user asks for a site their
own chats may reach, and an admin decides.

What matters: a user reaches only their own requests and approvals, every decision
needs the admin gate and an origin, a settled request answers 409, and neither a
refusal nor a log line repeats what was asked. The existing `/settings/network` routes
refuse the chat subject in `tests/test_egress_routes.py`.
"""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from istota import db, doctor, user_profiles
from istota.config import UserConfig
from istota.credentials.broker import bindings
from istota.rooms import egress, network_decisions, network_requests
from istota.webui import network_request_routes
from tests.test_web_app import app, config  # noqa: F401 -- shared fixtures

API = "/istota/api"
MINE = f"{API}/settings/chat-network"
ADMIN = f"{API}/admin/network"
ORIGIN = {"Origin": "https://example.com"}
HOST = "api.example.com"
OTHER = "files.example.com"
REASON = "canary-reason read the tasks"
NOTE = "canary-note read only"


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
            for table in ("network_requests", "egress_grants")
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


class TestWhoMayCallWhat:
    ADMIN_CALLS = [
        ("GET", "", None),
        ("POST", "/requests/{id}/approve", {"note": ""}),
        ("POST", "/requests/{id}/deny", {"note": ""}),
        ("POST", "/revoke", {"user_id": "alice", "host": OTHER}),
    ]
    USER_CALLS = [
        ("GET", "", None),
        ("POST", "/requests", {"host": "new.example.com", "reason": ""}),
        ("POST", "/requests/{id}/withdraw", None),
        ("POST", "/remove", {"host": OTHER}),
    ]

    @pytest.fixture
    def seeded(self, config):  # noqa: F811
        """One request waiting and one site approved, both `alice`'s own."""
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
        assert _state(config) == [[], []]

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
            "approved": [{"host": OTHER, "approved_at": _row(config, approved)["decided_at"]}],
            "pending": [],
            "denied": [{
                "id": denied, "host": "no.example.com", "note": NOTE,
                "decided_at": _row(config, denied)["decided_at"],
            }],
        }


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


class TestBodiesAndLogs:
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
        assert _state(config) == [[], []]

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

            def broken(*_args, **_kwargs):
                raise sqlite3.OperationalError(f"near {HOST}")

            second = _file(config)
            monkeypatch.setattr(network_decisions, "deny", broken)
            monkeypatch.setattr(network_requests, "list_pending", broken)
            denied = await _post(carol, f"{ADMIN}/requests/{second}/deny", {"note": NOTE})
            listed = await carol.get(ADMIN)
        for response in (denied, listed):
            assert (response.status_code, response.json()["error"]) == (500, "error")
            assert HOST not in response.text
        assert "network_request_approved user=alice admin=carol" in caplog.text
        assert "OperationalError" in caplog.text
        for word in (HOST, OTHER, "canary"):
            assert word not in caplog.text
