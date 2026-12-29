"""The Git account routes of Settings > Connections, over the real store.

The `http` fixture reads every answer the app gives in this file, and every log line,
and fails the test that let any eight characters of a submitted token through.
"""

import json
import logging
import sqlite3
import threading
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from istota import db, permissions
from istota.credentials import forge_accounts, names, store
from istota.credentials.broker.grants import get_grant, put_grant
from istota.sandbox import service_http
from istota.sandbox.developer_scope import Owner
from tests.test_web_app import app, config  # noqa: F401 -- shared fixtures

BASE = "/istota/api/settings/forge-accounts"
CREDENTIALS = "/istota/api/settings/credentials"
ORIGIN = {"Origin": "https://example.com"}
TOKEN = "walrus-walrus-harpsichord"
SECOND_TOKEN = "pelican-pelican-marzipan"
OPERATOR_TOKEN = "gondola-gondola-teapot"
SECRETS = (TOKEN, SECOND_TOKEN, OPERATOR_TOKEN)
PARTS = {secret[at:at + 8] for secret in SECRETS for at in range(len(secret) - 7)}

ADDRESSES = {
    "gitlab.com": ["93.184.216.34"],
    "git.example.org": ["93.184.216.36"],
    "git.lan": ["192.168.1.20"],
    "forge.internal": ["10.0.0.7"],
}
WRITES = (("PUT", "/gitlab"), ("DELETE", "/gitlab"), ("PUT", "/identity"), ("DELETE", "/identity"))
ROUTES = (("GET", ""), *WRITES)


def account(**changes):
    return {"url": "https://git.example.org", "token": TOKEN, "username": "alice-git",
            "default_owner": "team/tools", "reviewer": "carla", **changes}


def body_for(path):
    return {"name": "Alice Vale", "email": "alice@example.com"} if path == "/identity" else account()


@pytest.fixture
def forges(config, tmp_path, monkeypatch):  # noqa: F811
    """alice is an admin and bob has no permission."""
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    monkeypatch.setattr(service_http, "_resolver", lambda: lambda host, port: ADDRESSES.get(host, []))
    config.security.allow_unsandboxed_multi_user_vaults = True
    config.security.credential_broker.enabled = True
    config.admin_users = {"alice"}
    config.developer.enabled = True
    config.developer.repos_dir = str(tmp_path / "repos")
    config.developer.gitlab_url = "https://forge.internal/"
    config.developer.gitlab_token = OPERATOR_TOKEN
    return config


@pytest.fixture
async def http(app, forges, caplog):  # noqa: F811
    seen = []

    async def keep(response):
        await response.aread()
        seen.append(response)

    caplog.set_level(logging.DEBUG)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://example.com",
                           event_hooks={"response": [keep]}) as client:
        await login(client, "alice")
        yield client
    assert seen
    for response in seen:
        raw = response.content.decode() + str(response.headers.raw)
        assert not [part for part in PARTS if part in raw], (response.request.method, response.url)
        if response.url.path.startswith(BASE):
            assert "no-store" in response.headers["cache-control"], (response.request.method, response.url)
    # `caplog.text` is empty again by the time a fixture is torn down.
    logged = "\n".join(map(logging.Formatter().format, caplog.get_records("call")))
    assert not [part for part in PARTS if part in logged]


async def login(client, user):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user})
    response = await client.get("/istota/callback", follow_redirects=False)
    assert response.status_code in (302, 303, 307), response.text


async def connect(client, forge="gitlab", **changes):
    response = await client.put(f"{BASE}/{forge}", json=account(**changes), headers=ORIGIN)
    assert response.status_code == 200, response.text
    return response.json()["account"]


async def entry(client, forge="gitlab"):
    response = await client.get(BASE)
    assert response.status_code == 200, response.text
    return next(row for row in response.json()["forges"] if row["forge"] == forge)


def stored(config, user="alice"):  # noqa: F811
    return forge_accounts.load_accounts(config, Owner("user", user))


def rows(config):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM forge_accounts ORDER BY owner_id, name")]


def allow(config, user, *, may):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        (permissions.grant(conn, "user", user, "develop", by="alice") if may
         else permissions.revoke(conn, "user", user, "develop"))


# --- who the routes are there for -----------------------------------------------


@pytest.mark.parametrize("kind,used_in", [
    ("admin", {"tasks": True, "devbox": False}),
    ("permitted", {"tasks": True, "devbox": False}),
    ("devbox", {"tasks": False, "devbox": True}),
    ("both", {"tasks": True, "devbox": True}),
])
async def test_who_has_the_page_and_where_the_account_is_used(http, forges, kind, used_in):
    if kind != "admin":
        await login(http, "bob")
    if kind in ("permitted", "both"):
        allow(forges, "bob", may=True)
    if kind in ("devbox", "both"):
        forges.devbox.forge_users = ["bob"]
    if kind == "devbox":
        forges.developer.enabled = False
    assert (await http.get(BASE)).json()["used_in"] == used_in
    for method, path in WRITES:
        response = await http.request(method, BASE + path, json=body_for(path), headers=ORIGIN)
        assert response.status_code == 200, (method, path, response.text)


@pytest.mark.parametrize("kind", ["no permission", "development off", "no repos_dir"])
async def test_for_anybody_else_the_routes_are_not_there(http, forges, kind):
    await connect(http)
    if kind == "no permission":
        await login(http, "bob")
    elif kind == "development off":
        forges.developer.enabled = False
    else:
        forges.developer.repos_dir = ""
    before = rows(forges)
    for method, path in ROUTES:
        # A body the route would refuse: whoever has no page learns nothing of the rules.
        response = await http.request(method, BASE + path, content=b"{", headers=ORIGIN)
        assert response.status_code == 404, (method, path)
    assert rows(forges) == before


async def test_the_gate_is_asked_on_every_request(http, forges):
    allow(forges, "bob", may=True)
    await login(http, "bob")
    await connect(http)
    allow(forges, "bob", may=False)
    assert (await http.get(BASE)).status_code == 404
    assert (await http.put(f"{BASE}/gitlab", json=account(username="new"), headers=ORIGIN)).status_code == 404
    assert stored(forges, "bob")["gitlab"].username == "alice-git"


async def test_no_session_no_answer(http):
    http.cookies.clear()
    for method, path in ROUTES:
        response = await http.request(method, BASE + path, json=body_for(path), headers=ORIGIN)
        assert response.status_code == 401, (method, path)


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://elsewhere.example"}])
async def test_a_write_from_another_site_is_refused(http, forges, headers):
    await connect(http)
    await http.put(f"{BASE}/identity", json=body_for("/identity"), headers=ORIGIN)
    before = rows(forges)
    for method, path in WRITES:
        response = await http.request(method, BASE + path, json=body_for(path), headers=headers)
        assert response.status_code == 403, (method, path)
    assert rows(forges) == before


async def test_one_user_neither_reads_nor_changes_anothers_account(http, forges):
    await connect(http)
    await http.put(f"{BASE}/identity", json=body_for("/identity"), headers=ORIGIN)
    alices = [row for row in rows(forges) if row[1] == "alice"]
    allow(forges, "bob", may=True)
    await login(http, "bob")

    page = await http.get(BASE, params={"user": "alice", "user_id": "alice"})
    assert [row["state"] for row in page.json()["forges"]] == ["none"] * 3
    assert page.json()["identity"] is None
    assert "alice-git" not in page.text and "alice@example.com" not in page.text

    # With no token of his own, there is no stored one to keep.
    response = await http.put(f"{BASE}/gitlab", json=account(token=None), headers=ORIGIN)
    assert response.json()["reason"] == "token_required"
    assert (await http.delete(f"{BASE}/gitlab", headers=ORIGIN)).json() == {"deleted": False}
    assert (await http.delete(f"{BASE}/identity", headers=ORIGIN)).json() == {"deleted": False}
    response = await http.put(f"{BASE}/gitlab", json=account(user_id="alice"), headers=ORIGIN)
    assert (response.status_code, response.json()["reason"]) == (400, "unknown_field")
    await connect(http, token=SECOND_TOKEN, username="bob-git")
    assert [row for row in rows(forges) if row[1] == "alice"] == alices
    assert stored(forges, "bob")["gitlab"].token == SECOND_TOKEN


# --- the page -------------------------------------------------------------------


async def test_the_page_before_and_after_connecting(http, forges):
    page = (await http.get(BASE)).json()
    assert page == {
        "forges": [
            {"forge": "gitlab", "label": "GitLab", "state": "none", "url": "", "username": "",
             "default_owner": "", "reviewer": "", "has_grant": None, "default_url": "https://forge.internal"},
            {"forge": "github", "label": "GitHub", "state": "none", "url": "", "username": "",
             "default_owner": "", "reviewer": "", "has_grant": None, "default_url": "https://github.com"},
            # No public server to start with, so the form's address is empty.
            {"forge": "gitea", "label": "Gitea/Forgejo", "state": "none", "url": "", "username": "",
             "default_owner": "", "reviewer": "", "has_grant": None, "default_url": ""},
        ],
        "identity": None, "used_in": {"tasks": True, "devbox": False},
        "broker_enabled": True, "refusal": "",
    }
    connected = {**page["forges"][0], "state": "connected", "url": "https://git.example.org",
                 "username": "alice-git", "default_owner": "team/tools", "reviewer": "carla", "has_grant": True}
    assert await connect(http, url="https://Git.Example.org/") == connected
    assert await entry(http) == connected
    assert stored(forges)["gitlab"].token == TOKEN


async def test_an_account_can_be_edited_without_its_token_but_not_moved(http, forges):
    await connect(http)
    for token in ({}, {"token": None}):
        fields = {**account(username="renamed"), **token}
        if not token:
            del fields["token"]
        response = await http.put(f"{BASE}/gitlab", json=fields, headers=ORIGIN)
        assert response.status_code == 200, response.text
    assert (stored(forges)["gitlab"].username, stored(forges)["gitlab"].token) == ("renamed", TOKEN)

    before = rows(forges)
    response = await http.put(
        f"{BASE}/gitlab", json=account(url="https://gitlab.com", token=None), headers=ORIGIN)
    assert response.status_code == 400
    assert response.json() == {"detail": "Enter the access token for this server address",
                               "field": "token", "reason": "token_required"}
    assert rows(forges) == before


@pytest.mark.parametrize("changes,field,reason", [
    ({"url": "http://git.example.org"}, "url", "invalid"),
    ({"url": "https://git.lan"}, "url", "private_address"),
    ({"url": "https://example.com"}, "url", "own_host"),
    ({"url": f"https://{TOKEN}@git.example.org"}, "url", "invalid"),
    ({"token": f"{TOKEN} {TOKEN}"}, "token", "invalid"),
    ({"token": 7}, "token", "invalid"),
    ({"username": [TOKEN]}, "username", "invalid"),
    ({TOKEN: "x"}, None, "unknown_field"),
])
async def test_a_refused_field_is_named(http, forges, changes, field, reason):
    response = await http.put(f"{BASE}/gitlab", json=account(**changes), headers=ORIGIN)
    assert response.status_code == 400
    assert (response.json()["field"], response.json()["reason"]) == (field, reason)
    assert response.json()["detail"]
    assert rows(forges) == []


async def test_two_forges_cannot_share_a_server(http):
    await connect(http)
    response = await http.put(f"{BASE}/github", json=account(), headers=ORIGIN)
    assert (response.status_code, response.json()["reason"]) == (400, "host_taken")


@pytest.mark.parametrize("forge,url,offered", [
    ("gitlab", "https://forge.internal/", "https://forge.internal"),
    ("gitlab", f"https://robot:{OPERATOR_TOKEN}@forge.internal", "https://gitlab.com"),
    ("gitlab", "http://forge.internal", "https://gitlab.com"),
    ("gitlab", "", "https://gitlab.com"),
    ("gitea", "https://forge.internal/", "https://forge.internal"),
    ("gitea", "http://forge.internal", ""),
])
async def test_the_address_a_form_starts_with(http, forges, forge, url, offered):
    setattr(forges.developer, f"{forge}_url", url)
    assert (await entry(http, forge))["default_url"] == offered


async def test_an_unreadable_account_asks_to_be_connected_again(http, forges, monkeypatch):
    await connect(http)
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "b" * 64)
    row = await entry(http)
    assert (row["state"], row["url"], row["username"]) == ("unreadable", "", "")
    response = await http.put(f"{BASE}/gitlab", json=account(token=None), headers=ORIGIN)
    assert response.json()["reason"] == "token_required"
    assert (await http.delete(f"{BASE}/gitlab", headers=ORIGIN)).json() == {"deleted": True}
    assert (await entry(http))["state"] == "none"


@pytest.mark.parametrize("forge", ["sourcehut", "commit_identity", "GitLab", "nothing"])
async def test_a_forge_nobody_can_connect_is_not_found(http, forges, forge):
    for method in ("PUT", "DELETE"):
        response = await http.request(method, f"{BASE}/{forge}", json=account(), headers=ORIGIN)
        assert (response.status_code, response.json()["reason"]) == (404, "unknown_forge")
    assert rows(forges) == []


async def test_the_commit_identity(http, forges):
    response = await http.put(f"{BASE}/identity", json=body_for("/identity"), headers=ORIGIN)
    assert response.json() == {"identity": body_for("/identity")}
    assert (await http.get(BASE)).json()["identity"] == body_for("/identity")
    response = await http.put(f"{BASE}/identity", json={"name": "Alice Vale", "email": "x"}, headers=ORIGIN)
    assert (response.status_code, response.json()["field"]) == (400, "email")
    response = await http.put(f"{BASE}/identity", json={**body_for("/identity"), "token": TOKEN}, headers=ORIGIN)
    assert (response.status_code, response.json()["reason"]) == (400, "unknown_field")
    assert forge_accounts.commit_identity(forges, Owner("user", "alice")).name == "Alice Vale"
    assert (await http.delete(f"{BASE}/identity", headers=ORIGIN)).json() == {"deleted": True}
    assert (await http.get(BASE)).json()["identity"] is None


# --- whether tasks may use it ---------------------------------------------------


async def test_a_revoked_grant_stays_revoked(http, forges):
    await connect(http)
    response = await http.delete(f"{CREDENTIALS}/forge.gitlab", headers=ORIGIN)
    assert response.status_code == 200
    assert (await entry(http))["has_grant"] is False

    assert (await connect(http, token=SECOND_TOKEN))["has_grant"] is False
    await http.delete(f"{BASE}/gitlab", headers=ORIGIN)
    assert (await connect(http))["has_grant"] is False
    with db.get_db(forges.db_path) as conn:
        assert get_grant(conn, "alice", "forge.gitlab") is None
        put_grant(conn, "alice", "forge.gitlab")
    assert (await entry(http))["has_grant"] is True


async def test_no_grant_is_missing_where_none_is_asked_for(http, forges):
    await connect(http)
    await http.delete(f"{CREDENTIALS}/forge.gitlab", headers=ORIGIN)
    forges.security.credential_broker.enabled = False
    page = (await http.get(BASE)).json()
    assert page["broker_enabled"] is False
    assert page["forges"][0]["has_grant"] is None

    # In a devbox alone, no task has the account whatever the grant says.
    forges.security.credential_broker.enabled = True
    forges.devbox.forge_users = ["bob"]
    await login(http, "bob")
    assert (await connect(http))["has_grant"] is None


# --- what a request may be ------------------------------------------------------


@pytest.mark.parametrize("path", ["/gitlab", "/identity"])
@pytest.mark.parametrize("raw,status,reason", [
    (json.dumps(account(username="x" * 17_000)).encode(), 413, "too_large"),
    (f'{{"token": "{TOKEN}"'.encode(), 400, "invalid_body"),
    (f'["{TOKEN}"]'.encode(), 400, "invalid_body"),
    (b"\xff" + TOKEN.encode(), 400, "invalid_body"),
    (b"[" * 9000 + TOKEN.encode(), 400, "invalid_body"),
    (b"", 400, "invalid_body"),
])
async def test_a_body_that_cannot_be_read_is_not_repeated(http, forges, path, raw, status, reason):
    response = await http.put(BASE + path, content=raw, headers={**ORIGIN, "Content-Type": "application/json"})
    assert (response.status_code, response.json()["reason"]) == (status, reason)
    assert rows(forges) == []


async def test_no_master_key_is_a_503(http, forges, monkeypatch):
    monkeypatch.delenv("ISTOTA_SECRET_KEY")
    for path in ("/gitlab", "/identity"):
        response = await http.put(BASE + path, json=body_for(path), headers=ORIGIN)
        assert response.status_code == 503
        assert response.json() == {
            "detail": "The credential store is not configured", "field": None, "reason": "no_master_key"}
    assert (await http.get(BASE)).status_code == 200


async def test_a_store_that_is_withheld_can_be_read_and_not_written(http, forges, monkeypatch):
    await connect(http)
    before = rows(forges)
    monkeypatch.setattr(names, "vault_isolation_refusal", lambda *a, **k: "isolation refused")
    page = (await http.get(BASE)).json()
    assert page["refusal"] == "isolation refused"
    assert page["forges"][0]["state"] == "connected"
    for method, path in WRITES:
        response = await http.request(method, BASE + path, json=body_for(path), headers=ORIGIN)
        assert (response.status_code, response.json()["reason"]) == (403, "isolation")
        assert response.json()["detail"] == "isolation refused"
    assert rows(forges) == before


async def test_the_gate_gets_the_daemons_sandbox_verdict(http, monkeypatch):
    """The web container cannot sandbox anything, so its own answer would be wrong."""
    asked = []
    monkeypatch.setattr(names, "tasks_sandboxed", lambda _config: True)
    monkeypatch.setattr(names, "vault_isolation_refusal",
                        lambda _config, user, *, sandboxed=None: asked.append((user, sandboxed)))
    await http.get(BASE)
    await connect(http)
    assert asked == [("alice", True), ("alice", True)]


async def test_a_database_error_says_nothing(http, forges, monkeypatch):
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError(TOKEN)

    monkeypatch.setattr(forge_accounts, "sync_forge_binding", fail)
    response = await http.put(f"{BASE}/gitlab", json=account(), headers=ORIGIN)
    assert (response.status_code, response.json()["reason"]) == (500, "error")
    assert rows(forges) == []


async def test_nothing_slow_runs_on_the_event_loop(http, monkeypatch):
    loop, threads = threading.get_ident(), []

    def noting(real):
        def wrapped(*args, **kwargs):
            threads.append(threading.get_ident())
            return real(*args, **kwargs)
        return wrapped

    for module, name in (
        (permissions, "may"), (names, "vault_isolation_refusal"), (store, "seal"), (store, "unseal"),
    ):
        monkeypatch.setattr(module, name, noting(getattr(module, name)))
    monkeypatch.setattr(service_http, "_resolver", lambda: noting(lambda host, port: ADDRESSES.get(host, [])))
    await connect(http)
    await http.put(f"{BASE}/identity", json=body_for("/identity"), headers=ORIGIN)
    await http.get(BASE)
    for path in ("/gitlab", "/identity"):
        await http.delete(BASE + path, headers=ORIGIN)
    assert len(threads) > 10
    assert loop not in threads


async def test_the_credentials_page_sends_a_git_account_to_connections(http, forges):
    await connect(http)
    response = await http.delete(f"{CREDENTIALS}/forge.gitlab/value", headers=ORIGIN)
    assert response.status_code == 400
    assert response.json()["detail"] == "This Git account is managed in Settings, Connections"
    assert stored(forges)["gitlab"].token == TOKEN
