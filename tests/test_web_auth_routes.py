"""Native login and live session revocation through the web routes."""

import base64
import json
from collections import OrderedDict
import re
import sqlite3
import time
from unittest.mock import AsyncMock, MagicMock

from httpx import ASGITransport, AsyncClient
from itsdangerous import TimestampSigner
import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")
from starlette.requests import Request

from istota import db, user_profiles
from istota.webui import auth as web_auth
from istota.config import Config, GoogleWorkspaceConfig, SiteConfig, UserConfig, WebConfig
from tests.support import web_sign_in as page
from tests.support.mail_sends import capture_sends

PASSWORD = "a long example passphrase"
# Where the Nextcloud callback sends a refused sign-in (`_public_error_redirect`).
ERROR_PAGE = "/istota/auth/error?reason="
SHELL = '<!doctype html><html><head><script src="./_app/start.js"></script></head></html>'


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    # The shipped scrypt cost is ~0.1s a hash; nothing here is about the cost.
    monkeypatch.setattr(web_auth, "_N", 1024)
    monkeypatch.setattr(web_auth, "DUMMY_HASH", web_auth.hash_password("unused"))


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as mod

    config = Config(db_path=db_path, site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["email", "nextcloud"]),
                    users={"alice": UserConfig(display_name="Alice")},
                    admin_users={"alice"})
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    # Both are process state keyed on the db path, and a tmp_path name is
    # reused once the previous test's directory is removed (ISSUE-707).
    monkeypatch.setattr(mod, "_login_ingress", OrderedDict())
    monkeypatch.setattr(mod, "_mail_link_pending", set())
    oauth = MagicMock()
    oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
    monkeypatch.setattr(mod, "_oauth", oauth)
    user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
    web_auth.upsert_identity(db_path, "alice", "alice@example.com")
    web_auth.set_password(db_path, "alice", PASSWORD)
    return mod


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app),
                           base_url="https://example.com") as client:
        yield client


@pytest.fixture
def built(configured, tmp_path, monkeypatch):
    """A web build holding the sign-in pages' prerendered documents."""
    static = tmp_path / "build"
    (static / "auth").mkdir(parents=True)
    for name in ("login", "auth/reset", "auth/sign-in-code", "auth/set-password", "auth/local"):
        (static / f"{name}.html").write_text(SHELL)
    monkeypatch.setattr(configured, "_STATIC_DIR", static)
    return static


def auth_rows(path):
    """Every identity and link row, to show a read wrote nothing."""
    with db.get_db(path) as conn:
        return [tuple(row) for table in ("web_auth_identities", "web_auth_tokens")
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]


async def sign_in(client, email="alice@example.com", password=PASSWORD):
    return await page.sign_in(client, email, password)


def signed_in(response) -> bool:
    """A password sign-in's JSON redirect, or the Nextcloud callback's 302 anywhere but the error page."""
    if response.status_code == 302:
        return not response.headers["location"].startswith(ERROR_PAGE)
    return response.status_code == 200 and response.json().get("state") == "redirect"


def assert_public_headers(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert response.headers["x-robots-tag"] == "noindex"


def set_session(client, mod, session):
    secret = mod._session_secret
    value = TimestampSigner(str(secret)).sign(base64.b64encode(json.dumps(session).encode())).decode()
    client.cookies.set("istota_session", value, domain="example.com", path="/istota/")


def session_value(client):
    value = client.cookies.get("istota_session")
    return json.loads(base64.b64decode(value.split(".")[0]))


@pytest.mark.parametrize("methods", [["email"], ["nextcloud"], ["email", "nextcloud"]])
async def test_login_choices(client, configured, built, methods):
    """The page is one document; the context names the methods it offers."""
    configured._config.web.auth = methods
    if methods == ["email"]:
        configured._oauth = None
    shell = await client.get("/istota/login")
    assert shell.status_code == 200 and shell.text == SHELL
    assert_public_headers(shell)
    answer = await page.context(client)
    assert answer.status_code == 200
    assert answer.json()["methods"] == methods
    assert answer.json()["sheet"] is False
    assert_public_headers(answer)


@pytest.mark.parametrize("path", ["/istota/login", "/istota/auth/reset",
                                  "/istota/auth/set-password?token=anything"])
async def test_a_sign_in_page_is_its_document_at_its_old_address(client, built, path):
    shell = await client.get(path)
    assert shell.status_code == 200 and shell.text == SHELL
    assert_public_headers(shell)


async def test_the_code_page_is_its_document_once_a_code_was_asked_for(client, built):
    assert (await page.request_code(client, "alice@example.com")).json()["state"] == "sent"
    shell = await client.get("/istota/auth/sign-in-code")
    assert shell.status_code == 200 and shell.text == SHELL
    assert_public_headers(shell)


async def test_the_code_page_with_no_code_asked_for_goes_back_to_sign_in(client, built):
    response = await client.get("/istota/auth/sign-in-code")
    assert response.status_code == 302 and response.headers["location"] == "/istota/login"


async def test_email_login_hands_the_password_and_code_forms_their_own_tokens(client):
    answer = (await page.context(client)).json()
    assert answer["csrf"] and answer["code_csrf"] and answer["csrf"] != answer["code_csrf"]
    # The code request's token does not sign in with a password.
    refused = await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD},
                              answer["code_csrf"])
    assert refused.status_code == 403 and refused.json()["state"] == "expired"
    assert "user" not in session_value(client)


@pytest.mark.parametrize("params", [{}, {"page": "google-link"}, {"page": "mobile-complete"}])
async def test_a_context_for_no_sign_in_page_hands_out_no_token(client, params):
    answer = await client.get(page.CONTEXT, params=params)
    assert answer.status_code == 200
    assert "csrf" not in answer.json() and "code_csrf" not in answer.json()
    assert "istota_session" not in client.cookies


@pytest.mark.parametrize("which,purpose", [("sign-in-code", "sign-in-code"), ("reset", "reset"),
                                           ("set-password", "set-password"), ("local", "local-login"),
                                           ("mobile-approve", "mobile-approve")])
async def test_each_sign_in_page_gets_its_own_purpose(client, which, purpose):
    answer = (await page.context(client, which)).json()
    assert session_value(client)[f"csrf.{purpose}"] == answer["csrf"]
    assert "code_csrf" not in answer and answer["next"] is None


async def test_the_shell_never_carries_the_email_first_run_setup_hands_it(client, built):
    # The page reads `?email=` from its own address; the server echoes it nowhere.
    hostile = 'ada@example.com"><script>alert(1)</script>'
    shell = await client.get("/istota/login", params={"email": hostile})
    assert shell.text == SHELL
    assert "ada@example.com" not in (await page.context(client)).text


async def test_the_page_and_its_context_write_nothing_but_the_tokens(client, built):
    await client.get("/istota/login")
    await page.context(client)
    assert set(session_value(client)) == {"csrf.login", "csrf.sign-in-code-request"}


async def test_setup_state_says_configured_without_a_session(client):
    # The setup page is in the same bundle; served by the normal app, it asks
    # here and shows "already set up" with a Sign in button.
    response = await client.get("/istota/api/setup/state")
    assert response.status_code == 200
    assert response.json() == {"phase": "configured", "public_name": False}


@pytest.mark.parametrize(("method", "path"), [
    ("post", "/istota/api/setup/unlock"),
    ("get", "/istota/api/setup/draft"),
    ("post", "/istota/api/setup/finish"),
])
async def test_no_other_setup_route_is_served(client, method, path):
    # Signed in, so the API's body guard lets a POST reach routing.
    await sign_in(client)
    response = await getattr(client, method)(path)
    assert response.status_code in (404, 405)


async def test_email_login_uses_live_profile_and_rotates_session(client, configured):
    configured._config.users = {"bob": UserConfig()}
    set_session(client, configured, {"planted": "old"})
    response = await sign_in(client)
    assert signed_in(response)
    assert "planted" not in session_value(client)
    me = await client.get("/istota/api/me")
    assert me.status_code == 200
    assert me.json()["username"] == "alice"
    assert me.json()["auth"] == {"method": "email", "email": "alice@example.com",
                                     "can_change_password": True, "can_set_password": False}


@pytest.mark.parametrize("method,mutation", [
    (method, mutation) for method in ("email", "nextcloud")
    for mutation in ("epoch", "delete", "disable", "method", "orphan")
    if (method, mutation) != ("nextcloud", "orphan")
])
async def test_session_revocation(client, configured, mutation, method):
    response = await sign_in(client) if method == "email" else await client.get("/istota/callback")
    assert signed_in(response)
    path = configured._config.db_path
    if mutation == "epoch":
        web_auth.bump_epoch(path, "alice")
    elif mutation == "delete":
        web_auth.delete_identity(path, "alice")
    elif mutation == "disable":
        web_auth.set_disabled(path, "alice", True)
    elif mutation == "method":
        configured._config.web.auth = ["nextcloud" if method == "email" else "email"]
    elif mutation == "orphan":
        with db.get_db(path) as conn:
            conn.execute("DELETE FROM user_profiles WHERE user_id = 'alice'")
    assert (await client.get("/istota/api/me")).status_code == 401


async def test_failures_have_identical_bodies_and_orphans_stay_orphaned(client, configured):
    wrong = await sign_in(client, password="wrong")
    unknown = await sign_in(client, email="unknown@example.com")
    web_auth.set_disabled(configured._config.db_path, "alice", True)
    disabled = await sign_in(client)
    assert wrong.status_code == unknown.status_code == disabled.status_code == 400
    assert wrong.content == unknown.content == disabled.content
    web_auth.set_disabled(configured._config.db_path, "alice", False)
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("DELETE FROM user_profiles WHERE user_id = 'alice'")
    orphan = await sign_in(client)
    assert orphan.content == wrong.content
    assert user_profiles.get_profile(configured._config.db_path, "alice") is None


@pytest.mark.parametrize("submitted", ["", "wrong"])
async def test_csrf_failure_is_distinct(client, submitted):
    await page.context(client)
    response = await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD},
                               submitted)
    assert response.status_code == 403
    assert response.json()["state"] == "expired"
    assert "user" not in session_value(client)


async def test_a_sign_in_from_another_origin_is_refused(client):
    token = await page.csrf(client)
    response = await client.post(page.SIGN_IN, json={"email": "alice@example.com", "password": PASSWORD},
                                 headers={"Origin": "https://evil.example", "X-CSRF-Token": token})
    assert response.status_code == 403 and response.json()["state"] == "forbidden"
    assert "user" not in session_value(client)


async def test_a_form_encoded_sign_in_is_refused(client):
    token = await page.csrf(client)
    response = await client.post(page.SIGN_IN, data={"email": "alice@example.com", "password": PASSWORD},
                                 headers={**page.origin(client), "X-CSRF-Token": token})
    assert response.status_code == 415
    assert "user" not in session_value(client)


async def test_the_old_form_address_takes_no_post(client):
    assert (await client.post("/istota/login/email", data={"email": "x"})).status_code in (404, 405)


@pytest.mark.parametrize("attached,enabled", [(False, True), (True, True), (False, False)])
async def test_legacy_cookie_rule(client, configured, attached, enabled):
    username = "alice" if attached else "bob"
    if not attached:
        user_profiles.ensure_profile(configured._config.db_path, username)
    if not enabled:
        configured._config.web.auth = ["email"]
    set_session(client, configured, {"user": {"username": username}})
    response = await client.get("/istota/api/me")
    assert response.status_code == (200 if not attached and enabled else 401)
    if response.status_code == 200:
        assert session_value(client)["auth"] == {"method": "nextcloud", "epoch": 0}
        web_auth.upsert_identity(configured._config.db_path, username, "bob@example.com")
        assert (await client.get("/istota/api/me")).status_code == 401


async def test_nextcloud_disabled_and_reconnect_revoked(client, configured):
    assert (await client.get("/istota/callback")).status_code == 302
    web_auth.set_disabled(configured._config.db_path, "alice", True)
    refused = await client.get("/istota/callback")
    assert refused.status_code == 302
    assert refused.headers["location"] == ERROR_PAGE + "sign_in_failed"
    response = await client.get("/istota/reconnect")
    assert response.status_code in (302, 401)
    if response.status_code == 302:
        assert response.headers["location"] == "/istota/login?next=nextcloud-connect"
    configured._oauth.nextcloud.authorize_redirect.assert_not_called()


async def test_session_database_failure_denies_access(client, configured):
    assert signed_in(await sign_in(client))
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("DROP TABLE web_auth_identities")
    assert (await client.get("/istota/api/me")).status_code == 401


def test_csrf_purposes_are_independent(configured):
    request = Request({"type": "http", "session": {}})
    original = configured._csrf_token(request, "login")
    reset = configured._csrf_token(request, "reset")
    assert original != reset
    assert configured._check_csrf(request, "login", original)
    assert not configured._check_csrf(request, "reset", original)


@pytest.mark.parametrize("hops,forwarded,expected", [
    (0, "192.0.2.1", None), (0, "", None),
    (1, "192.0.2.1, 192.0.2.2", "192.0.2.2"),
    (2, "192.0.2.1, 192.0.2.2", "192.0.2.1"),
    (3, "192.0.2.1", None), (1, "invalid", None),
    (1, "2001:db8:1:1::7", "2001:db8:1:1::/64"), (1, "2001:db8:1:1:ffff::1", "2001:db8:1:1::/64"),
    (1, "2001:db8:1:2::7", "2001:db8:1:2::/64"), (1, "::ffff:192.0.2.1", "192.0.2.1"),
])
def test_client_ip_uses_only_configured_proxy_hop(configured, hops, forwarded, expected):
    configured._config.web.trusted_proxy_hops = hops
    request = Request({"type": "http", "headers": [(b"x-forwarded-for", forwarded.encode())],
                       "client": ("192.0.2.9", 1234)})
    assert configured._client_ip(request) == expected


async def test_email_route_disabled(client, configured):
    configured._config.web.auth = ["nextcloud"]
    response = await client.post(page.SIGN_IN, json={})
    assert response.status_code == 404 and response.json()["state"] == "method_off"


@pytest.mark.parametrize("stream", ["task", "room", "logs", "pairing"])
@pytest.mark.parametrize("mutation", ["epoch", "disable", "admin"])
async def test_open_stream_revocation(client, configured, monkeypatch, stream, mutation):
    import asyncio

    if mutation == "admin" and stream in ("task", "room"):
        pytest.skip("User streams do not require admin")
    assert signed_in(await sign_in(client))
    request = Request({"type": "http", "headers": [], "session": session_value(client)})
    request.is_disconnected = AsyncMock(return_value=False)
    user = configured._require_api_auth(request)
    monkeypatch.setattr(configured.web_shutdown, "sleep_unless_shutdown", AsyncMock(return_value=True))
    path = configured._config.db_path
    with db.get_db(path) as conn:
        room = db.create_web_chat_room(conn, "alice", "general")
        task = db.create_task(conn, "hello", "alice", source_type="web", conversation_token=room.token)
        db.add_message(conn, room.token, role="assistant", body="first", origin_surface="web")
        db.add_message(conn, room.token, role="assistant", body="second", origin_surface="web")
        conn.execute("INSERT INTO task_events(task_id, seq, kind, payload) VALUES (?, 1, 'text', '{}')", (task,))
        conn.execute("INSERT INTO task_events(task_id, seq, kind, payload) VALUES (?, 2, 'text', '{}')", (task,))
        db.log_task(conn, task, "info", "first")
    if stream == "task":
        response = await configured.chat_task_stream(task, request, user=user)
    elif stream == "room":
        response = await configured.chat_room_stream(request, user=user)
    elif stream == "logs":
        response = await configured.admin_log_stream("tasks", request, "0", logger_name=None, _=user)
    else:
        # The sidecar is the external boundary; the generator and its auth are real.
        monkeypatch.setattr(configured, "_require_whatsapp_pairing", lambda: None)
        monkeypatch.setattr(configured, "_pairing_state_payload", lambda: None)
        response = await configured.admin_whatsapp_pairing_stream(request, _=user)
    iterator = response.body_iterator
    first = await asyncio.wait_for(anext(iterator), 2)
    assert "data:" in first
    if mutation == "epoch":
        web_auth.bump_epoch(path, "alice")
    elif mutation == "disable":
        web_auth.set_disabled(path, "alice", True)
    else:
        configured._config.admin_users = set()
    # In task/room streams the second frame was already loaded in the batch.
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(anext(iterator), 2)


async def test_password_gate_refuses_without_database_work_and_delays(client, configured, monkeypatch):
    import time

    configured._config.web.auth_throttle_max_email = 1
    first = await sign_in(client, password="wrong")
    with db.get_db(configured._config.db_path) as conn:
        before = conn.execute("SELECT count(*) FROM web_auth_attempts").fetchone()[0]
    verify = MagicMock(side_effect=AssertionError("throttle reached KDF"))
    monkeypatch.setattr(web_auth, "verify_password", verify)
    started = time.monotonic()
    refused = await sign_in(client, password="wrong")
    assert time.monotonic() - started >= configured._LOGIN_FAILURE_SECONDS
    assert refused.status_code == first.status_code
    assert refused.content == first.content
    verify.assert_not_called()
    with db.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_attempts").fetchone()[0] == before


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("operation", ["login", "set-password"])
async def test_password_work_is_bounded_off_event_loop(client, configured, monkeypatch, cancel, operation):
    import asyncio
    import threading

    if operation == "login":
        login_csrf = await page.csrf(client)

        def send():
            return page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": "wrong"}, login_csrf)
    else:
        token = web_auth.issue_token(configured._config.db_path, "alice", "enrol", 3600)
        link_csrf = await page.csrf(client, "set-password")
        data = {"token": token, "password": PASSWORD, "confirm_password": PASSWORD}

        def send():
            return page.post(client, page.SET_PASSWORD, data, link_csrf)
    loop_thread = threading.get_ident()
    active = 0
    peak = 0
    entered = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    monkeypatch.setattr(configured, "_password_slots", asyncio.Semaphore(4))

    def authenticate(*args, **kwargs):
        nonlocal active, peak
        assert threading.get_ident() != loop_thread
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 4:
                entered.set()
        assert release.wait(5)
        with lock:
            active -= 1
        return ("bad", None) if operation == "login" else None

    target = "authenticate" if operation == "login" else "consume_and_set_password"
    monkeypatch.setattr(web_auth, target, authenticate)
    requests = [asyncio.create_task(send()) for _ in range(8)]
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        if cancel:
            for request in requests[:4]:
                request.cancel()
        await asyncio.sleep(0.05)  # The loop stays responsive, even during cancellation.
        assert peak == 4
    finally:
        release.set()
        responses = await asyncio.gather(*requests, return_exceptions=True)
    assert all(isinstance(response, asyncio.CancelledError) or response.status_code == 400
               for response in responses)
    assert peak == 4


@pytest.mark.parametrize("method", ["email", "nextcloud"])
@pytest.mark.parametrize("password_set", [True, False])
async def test_me_reports_password_capability(client, configured, method, password_set):
    if not password_set:
        web_auth.clear_password(configured._config.db_path, "alice")
    identity = web_auth.get_identity(configured._config.db_path, "alice")
    set_session(client, configured, {"user": {"username": "alice"},
                                    "auth": {"method": method, "epoch": identity.credential_epoch}})
    response = await client.get("/istota/api/me")
    assert response.status_code == 200
    # A Nextcloud session holds the same identity, so it gets the card too.
    assert response.json()["auth"] == {"method": method, "email": "alice@example.com",
                                       "can_change_password": password_set,
                                       "can_set_password": not password_set}


@pytest.mark.parametrize("case", ["no-identity", "email-login-off"])
async def test_me_offers_no_password_without_email_login(client, configured, case):
    if case == "no-identity":
        web_auth.delete_identity(configured._config.db_path, "alice")
    else:
        configured._config.web.auth = ["nextcloud"]
    assert (await client.get("/istota/callback")).status_code == 302
    response = await client.get("/istota/api/me")
    assert response.status_code == 200
    auth = response.json()["auth"]
    assert auth["can_change_password"] is False and auth["can_set_password"] is False


async def test_callback_database_failure_does_not_mint_session(client, configured, monkeypatch):
    def unavailable(*args):
        raise sqlite3.OperationalError("unavailable")
    monkeypatch.setattr(web_auth, "get_identity", unavailable)
    response = await client.get("/istota/callback")
    assert response.status_code == 302
    assert response.headers["location"] == ERROR_PAGE + "sign_in_failed"
    assert (await client.get("/istota/api/me")).status_code == 401


@pytest.mark.parametrize("purpose", ["enrol", "reset"])
async def test_link_get_is_read_only_and_post_rotates_session(client, configured, built, purpose):
    path = configured._config.db_path
    before = web_auth.get_identity(path, "alice")
    token = web_auth.issue_token(path, "alice", purpose, 3600)
    set_session(client, configured, {"planted": "old"})
    rows = auth_rows(path)
    # A link preview fetches the address and may run the page: neither writes.
    shell = await client.get("/istota/auth/set-password", params={"token": token})
    assert shell.status_code == 200 and shell.text == SHELL
    assert_public_headers(shell)
    view = await page.peek_link(client, token)
    assert view.status_code == 200
    assert view.json()["state"] == "pending" and view.json()["purpose"] == purpose
    assert token not in view.text and "alice" not in view.text
    assert_public_headers(view)
    assert auth_rows(path) == rows
    assert session_value(client) == {"planted": "old"}
    assert (await client.get("/istota/api/me")).status_code == 401
    response = await page.set_password(client, token, "a different example passphrase")
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "redirect" and response.json()["redirect"] == "/istota/"
    assert_public_headers(response)
    session = session_value(client)
    assert "planted" not in session
    assert session["user"] == {"username": "alice", "display_name": "Alice"}
    assert session["auth"] == {"method": "email", "epoch": before.credential_epoch + 1}
    assert (await client.get("/istota/api/me")).status_code == 200
    assert web_auth.peek_token(path, token) is None
    replay = await page.set_password(client, token, "a different example passphrase")
    assert replay.status_code == 400 and replay.json()["state"] == "dead"
    assert (await page.peek_link(client, token)).json()["state"] == "dead"


async def test_a_set_password_link_starts_no_session_until_the_form_asks(client, configured, built):
    token = web_auth.issue_token(configured._config.db_path, "alice", "enrol", 3600)
    await client.get("/istota/auth/set-password", params={"token": token})
    await page.peek_link(client, token)
    assert "istota_session" not in client.cookies
    await page.csrf(client, "set-password")
    assert set(session_value(client)) == {"csrf.set-password"}


async def test_a_set_password_link_lands_where_next_said(client, configured):
    await client.get("/istota/login", params={"next": "notes-new"})
    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    response = await page.set_password(client, token, "a different example passphrase")
    assert response.json() == {"state": "redirect", "bot_name": "Istota", "redirect": NOTES_NEW}


async def test_the_set_password_address_takes_no_form_post(client, configured):
    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    response = await client.post("/istota/auth/set-password", data={
        "token": token, "password": PASSWORD, "confirm_password": PASSWORD, "csrf_token": "x"})
    assert response.status_code == 405
    assert web_auth.peek_token(configured._config.db_path, token) is not None


async def test_a_set_password_from_another_origin_is_refused(client, configured):
    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    link_csrf = await page.csrf(client, "set-password")
    response = await client.post(page.SET_PASSWORD, json={
        "token": token, "password": PASSWORD, "confirm_password": PASSWORD,
    }, headers={"Origin": "https://evil.example", "X-CSRF-Token": link_csrf})
    assert response.status_code == 403 and response.json()["state"] == "forbidden"
    assert web_auth.peek_token(configured._config.db_path, token) is not None


async def test_login_csrf_survives_reset_page(client):
    login = await page.csrf(client)
    await page.csrf(client, "reset")
    response = await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD}, login)
    assert response.status_code == 200 and response.json()["state"] == "redirect"


@pytest.mark.parametrize("method,route", [
    ("GET", "/auth/set-password"), ("GET", "/public/api/set-password"), ("POST", "/public/api/set-password"),
    ("GET", "/auth/reset"), ("POST", "/public/api/reset"),
    ("POST", "/public/api/sign-in-code/request"), ("GET", "/auth/sign-in-code"),
    ("POST", "/public/api/sign-in-code"),
])
async def test_all_link_routes_disabled(client, configured, method, route):
    configured._config.web.auth = ["nextcloud"]
    assert (await client.request(method, "/istota" + route)).status_code == 404


@pytest.mark.parametrize("purpose", ["enrol", "reset"])
@pytest.mark.parametrize("mutation", ["expired", "disabled", "email", "readded", "orphan"])
async def test_invalid_links_have_one_card(client, configured, purpose, mutation):
    path = configured._config.db_path
    token = web_auth.issue_token(path, "alice", purpose, 3600)
    if mutation == "expired":
        with db.get_db(path) as conn:
            conn.execute("UPDATE web_auth_tokens SET expires_at=datetime('now', '-1 second')")
    elif mutation == "disabled":
        web_auth.set_disabled(path, "alice", True)
    elif mutation == "email":
        web_auth.upsert_identity(path, "alice", "other@example.com")
    elif mutation == "readded":
        web_auth.delete_identity(path, "alice")
        web_auth.upsert_identity(path, "alice", "alice@example.com")
    elif mutation == "orphan":
        user_profiles.delete_profile(path, "alice")
    invalid = await page.peek_link(client, "invalid")
    response = await page.peek_link(client, token)
    post = await page.set_password(client, token, PASSWORD)
    assert response.status_code == post.status_code == invalid.status_code == 400
    assert response.content == post.content == invalid.content
    assert response.json()["state"] == "dead"
    assert_public_headers(response)
    assert_public_headers(post)


@pytest.mark.parametrize("purpose", ["enrol", "reset"])
@pytest.mark.parametrize("submitted", [None, "wrong", "login"])
async def test_token_post_requires_csrf(client, configured, purpose, submitted):
    token = web_auth.issue_token(configured._config.db_path, "alice", purpose, 3600)
    # Another page's token, even from this session, is not this form's.
    link_csrf = "" if submitted is None else (await page.csrf(client) if submitted == "login" else submitted)
    response = await page.post(client, page.SET_PASSWORD,
                               {"token": token, "password": PASSWORD, "confirm_password": PASSWORD}, link_csrf)
    assert response.status_code == 403 and response.json()["state"] == "expired"
    assert web_auth.peek_token(configured._config.db_path, token) is not None
    assert (await client.get("/istota/api/me")).status_code == 401


async def test_password_policy_and_confirmation_leave_token_usable(client, configured):
    token = web_auth.issue_token(configured._config.db_path, "alice", "enrol", 3600)
    cases = [("short", "short", "weak", "at least"), (PASSWORD, "different", "mismatch", None),
             ("alice@example.com", "alice@example.com", "weak", "differ")]
    for password, confirm, state, message in cases:
        response = await page.set_password(client, token, password, confirm)
        assert response.status_code == 400 and response.json()["state"] == state
        if message:
            assert message in response.json()["message"]
        else:
            assert "message" not in response.json()
        assert web_auth.peek_token(configured._config.db_path, token) is not None
        assert PASSWORD not in response.text and "user" not in session_value(client)


@pytest.mark.parametrize("body", [
    {"token": "t", "password": PASSWORD},
    {"token": "t", "password": PASSWORD, "confirm_password": PASSWORD, "extra": "x"},
    {"token": "t", "password": PASSWORD, "confirm_password": 1},
])
async def test_a_set_password_body_of_another_shape_is_refused(client, body):
    response = await page.post(client, page.SET_PASSWORD, body, await page.csrf(client, "set-password"))
    assert response.status_code == 400 and response.json()["state"] == "invalid_request"


async def mail_request(client, purpose, email="alice@example.com"):
    if purpose == "reset":
        return await page.request_reset(client, email)
    return await page.request_code(client, email)


async def test_mail_requests_share_budget_and_delivered_codes_work(client, configured):
    configured._config.email.enabled = True
    with capture_sends() as sent:
        responses = [await mail_request(client, purpose) for purpose in ("reset", "reset", "login", "login")]
    assert len(sent) == 3
    assert responses[2].content == responses[3].content
    assert all(response.status_code == 200 for response in responses)
    for response in responses:
        assert response.json()["state"] == "sent"
        assert_public_headers(response)
    # The third mail is the code for the first code request. The fourth request
    # was over budget and sent nothing, and must not have retired that code.
    code = re.search(r"^(\d{6})$", sent.calls[-1].mail.body, re.M)[1]
    response = await page.enter_code(client, code)
    assert response.status_code == 200 and response.json()["state"] == "redirect"
    assert (await client.get("/istota/api/me")).status_code == 200


@pytest.mark.parametrize("purpose", ["reset", "login"])
async def test_mail_request_responses_do_not_disclose_identity(client, configured, monkeypatch, purpose):
    from istota.webui import auth_mail as web_auth_mail

    send = MagicMock(return_value=True)
    monkeypatch.setattr(web_auth_mail, "send_auth_email", send)
    known = await mail_request(client, purpose)
    unknown = await mail_request(client, purpose, "unknown@example.com")
    web_auth.set_disabled(configured._config.db_path, "alice", True)
    disabled = await mail_request(client, purpose)
    assert known.content == unknown.content == disabled.content
    assert known.status_code == unknown.status_code == disabled.status_code == 200
    assert send.call_count == 1


@pytest.mark.parametrize("purpose", ["reset", "login"])
async def test_mail_csrf_refusal_does_no_work(client, configured, monkeypatch, purpose):
    issue, start = MagicMock(), MagicMock()
    monkeypatch.setattr(web_auth, "issue_mail_link_if_allowed", issue)
    monkeypatch.setattr(web_auth, "start_sign_in", start)
    route = page.RESET if purpose == "reset" else page.CODE_REQUEST
    response = await page.post(client, route, {"email": "alice@example.com"}, "")
    assert response.status_code == 403 and response.json()["state"] == "expired"
    issue.assert_not_called()
    start.assert_not_called()


@pytest.mark.parametrize("state", ["known", "unknown", "disabled"])
async def test_mail_lookup_runs_after_response_and_pending_addresses_coalesce(client, configured, monkeypatch, state):
    import asyncio
    import threading
    from istota.webui import auth_mail as web_auth_mail

    if state == "unknown":
        web_auth.delete_identity(configured._config.db_path, "alice")
    elif state == "disabled":
        web_auth.set_disabled(configured._config.db_path, "alice", True)
    reset = await page.csrf(client, "reset")
    response_sent = asyncio.Event()
    entered = threading.Event()
    release = threading.Event()
    original = web_auth.issue_mail_link_if_allowed
    calls = []
    event_loop_thread = threading.get_ident()

    def issue(*args, **kwargs):
        assert threading.get_ident() != event_loop_thread
        assert response_sent.is_set(), "Identity lookup happened before the response body"
        calls.append(args[2])
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    async def observed_app(scope, receive, send):
        async def observed_send(message):
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_sent.set()
        await configured.app(scope, receive, observed_send)

    send = MagicMock(return_value=True)
    monkeypatch.setattr(web_auth, "issue_mail_link_if_allowed", issue)
    monkeypatch.setattr(web_auth_mail, "send_auth_email", send)
    async with AsyncClient(transport=ASGITransport(app=observed_app), base_url="https://example.com",
                           cookies=client.cookies) as observer:
        first = asyncio.create_task(page.post(observer, page.RESET, {"email": " ALICE@example.com "}, reset))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            second = await asyncio.wait_for(page.post(observer, page.RESET, {"email": "alice@example.com"}, reset), 2)
            assert second.status_code == 200
            assert calls == ["alice@example.com"]
        finally:
            release.set()
            first_response = await first
    assert first_response.content == second.content
    assert send.call_count == (state == "known")
    assert not configured._mail_link_pending


async def test_unknown_address_flood_does_not_spend_other_addresses_budget(client, configured, monkeypatch):
    from istota.webui import auth_mail as web_auth_mail

    send = MagicMock(return_value=True)
    monkeypatch.setattr(web_auth_mail, "send_auth_email", send)
    for index in range(12):
        assert (await mail_request(client, "login", f"unknown{index}@example.com")).status_code == 200
        assert (await mail_request(client, "reset", f"unknown{index}@example.com")).status_code == 200
    assert (await mail_request(client, "login")).status_code == 200
    assert send.call_count == 1
    with db.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_attempts WHERE kind='mail_link'").fetchone()[0] == 1


async def test_background_failure_is_generic_and_releases_pending_address(client, configured, monkeypatch, caplog):
    original = web_auth.issue_mail_link_if_allowed
    issue = MagicMock(side_effect=RuntimeError("private-token alice@example.com"))
    monkeypatch.setattr(web_auth, "issue_mail_link_if_allowed", issue)
    failed = await mail_request(client, "reset")
    assert failed.status_code == 200
    assert not configured._mail_link_pending
    assert "private-token" not in caplog.text and "alice@example.com" not in caplog.text
    monkeypatch.setattr(web_auth, "issue_mail_link_if_allowed", original)
    configured._config.email.enabled = False
    disabled_mail = await mail_request(client, "reset")
    assert disabled_mail.content == failed.content
    assert not configured._mail_link_pending


async def test_token_password_write_failure_rolls_back_and_can_retry(client, configured):
    path = configured._config.db_path
    token = web_auth.issue_token(path, "alice", "reset", 3600)
    with db.get_db(path) as conn:
        conn.execute("CREATE TRIGGER reject_password BEFORE UPDATE OF password_hash ON web_auth_identities BEGIN SELECT RAISE(ABORT, 'test failure'); END")
    response = await page.set_password(client, token, PASSWORD)
    assert response.status_code == 400 and response.json()["state"] == "dead"
    assert "test failure" not in response.text
    assert web_auth.peek_token(path, token) is not None
    with db.get_db(path) as conn:
        conn.execute("DROP TRIGGER reject_password")
    assert page.redirected(await page.set_password(client, token, PASSWORD))


@pytest.mark.parametrize("purpose", ["enrol", "reset"])
async def test_token_database_failure_is_a_generic_card(client, configured, monkeypatch, purpose):
    token = web_auth.issue_token(configured._config.db_path, "alice", purpose, 3600)
    def unavailable(*args):
        raise sqlite3.OperationalError("private-token alice@example.com")
    monkeypatch.setattr(web_auth, "peek_token", unavailable)
    for response in (await page.peek_link(client, token), await page.set_password(client, token, PASSWORD)):
        assert response.status_code == 400 and response.json()["state"] == "dead"
        assert "private-token" not in response.text


async def test_account_password_revokes_both_clients(client, configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app),
                           base_url="https://example.com") as other:
        assert signed_in(await sign_in(client))
        assert signed_in(await sign_in(other))
        path = configured._config.db_path
        before = web_auth.get_identity(path, "alice")
        payload = {"current_password": "wrong", "new_password": PASSWORD + " changed"}
        response = await client.post("/istota/api/account/password", json=payload,
                                     headers={"Origin": "https://example.com"})
        assert response.status_code == 400
        assert web_auth.get_identity(path, "alice") == before
        payload["current_password"] = PASSWORD
        response = await client.post("/istota/api/account/password", json=payload,
                                     headers={"Origin": "https://example.com"})
        assert response.status_code == 200
        assert response.json() == {"signed_out": True}
        after = web_auth.get_identity(path, "alice")
        assert after.credential_epoch > before.credential_epoch
        assert web_auth.verify_password(payload["new_password"], after.password_hash)[0]
        assert (await client.get("/istota/api/me")).status_code == 401
        assert (await other.get("/istota/api/me")).status_code == 401


async def test_account_password_from_a_nextcloud_session(client, configured):
    assert (await client.get("/istota/callback")).status_code == 302
    path = configured._config.db_path
    before = web_auth.get_identity(path, "alice")
    payload = {"current_password": PASSWORD, "new_password": PASSWORD + " changed"}
    response = await client.post("/istota/api/account/password", json=payload,
                                 headers={"Origin": "https://example.com"})
    assert response.status_code == 200
    after = web_auth.get_identity(path, "alice")
    assert after.credential_epoch > before.credential_epoch
    assert web_auth.verify_password(payload["new_password"], after.password_hash)[0]
    assert (await client.get("/istota/api/me")).status_code == 401


@pytest.mark.parametrize("case", ["anonymous", "nextcloud-no-identity", "origin", "passwordless",
                                  "nextcloud-passwordless", "disabled-method", "policy", "malformed"])
async def test_account_password_guards(client, configured, case):
    if case == "nextcloud-no-identity":
        web_auth.delete_identity(configured._config.db_path, "alice")
        await client.get("/istota/callback")
    elif case == "nextcloud-passwordless":
        web_auth.clear_password(configured._config.db_path, "alice")
        await client.get("/istota/callback")
    elif case == "passwordless":
        web_auth.clear_password(configured._config.db_path, "alice")
        identity = web_auth.get_identity(configured._config.db_path, "alice")
        set_session(client, configured, {"user": {"username": "alice"},
                    "auth": {"method": "email", "epoch": identity.credential_epoch}})
    elif case != "anonymous":
        await sign_in(client)
    if case == "disabled-method":
        configured._config.web.auth = ["nextcloud"]
    before = web_auth.get_identity(configured._config.db_path, "alice")
    payload = {"current_password": PASSWORD, "new_password": "short" if case == "policy" else PASSWORD + " changed"}
    response = await client.post("/istota/api/account/password",
        json=[] if case == "malformed" else payload,
        headers={} if case == "origin" else {"Origin": "https://example.com"})
    # A session whose method was switched off is no session: the API's body
    # guard answers 401 before the route's own 404 for a disabled method.
    expected = {"anonymous": 401, "nextcloud-no-identity": 403, "origin": 403,
                "passwordless": 400, "nextcloud-passwordless": 400, "disabled-method": 401,
                "policy": 400, "malformed": 400}
    assert response.status_code == expected[case]
    assert web_auth.get_identity(configured._config.db_path, "alice") == before


@pytest.mark.parametrize("ingress", [True, False])
async def test_account_password_throttle_skips_kdf(client, configured, monkeypatch, ingress):
    await sign_in(client)
    configured._config.web.auth_throttle_max_email = 1
    # This browser's own budget, apart from the one the sign-in was counted under.
    wrong = await client.post("/istota/api/account/password",
        json={"current_password": "wrong", "new_password": PASSWORD + " changed"},
        headers={"Origin": "https://example.com"})
    assert wrong.status_code == 400
    if not ingress:
        configured._login_ingress.clear()
    from unittest.mock import Mock
    verify = Mock(side_effect=AssertionError("Throttled request ran scrypt"))
    monkeypatch.setattr(web_auth, "verify_password", verify)
    response = await client.post("/istota/api/account/password",
        json={"current_password": PASSWORD, "new_password": PASSWORD + " changed"},
        headers={"Origin": "https://example.com"})
    assert response.status_code == 400
    verify.assert_not_called()


async def test_account_password_database_failure_is_closed(client, configured, monkeypatch):
    await sign_in(client)
    before = web_auth.get_identity(configured._config.db_path, "alice")

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(web_auth, "check_and_record", unavailable)
    response = await client.post("/istota/api/account/password",
        json={"current_password": PASSWORD, "new_password": PASSWORD + " changed"},
        headers={"Origin": "https://example.com"})
    assert response.status_code == 503
    assert web_auth.get_identity(configured._config.db_path, "alice") == before


@pytest.mark.parametrize("legacy", [False, True])
async def test_removed_identity_never_revives_older_nextcloud_cookie(client, configured, legacy):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "bob")
    configured._config.users["bob"] = UserConfig()
    original = {"user": {"username": "bob"}}
    if not legacy:
        original["auth"] = {"method": "nextcloud", "epoch": 0}
    set_session(client, configured, original)
    assert (await client.get("/istota/api/me")).status_code == 200
    web_auth.upsert_identity(path, "bob", "bob@example.com")
    for mutation in (lambda: None, lambda: web_auth.bump_epoch(path, "bob"),
                     lambda: web_auth.delete_identity(path, "bob")):
        mutation()
        set_session(client, configured, original)
        assert (await client.get("/istota/api/me")).status_code == 401
    db.init_db(path)
    set_session(client, configured, original)
    assert (await client.get("/istota/api/me")).status_code == 401
    configured._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "bob"})
    assert (await client.get("/istota/callback")).status_code == 302
    assert (await client.get("/istota/api/me")).status_code == 200
    assert session_value(client)["auth"]["epoch"] != 0
    assert not web_auth.delete_identity(path, "bob")
    assert (await client.get("/istota/api/me")).status_code == 200
    web_auth.upsert_identity(path, "bob", "bob@example.com")
    web_auth.delete_identity(path, "bob")
    assert (await client.get("/istota/api/me")).status_code == 401


@pytest.mark.parametrize("route", ["connect", "callback"])
@pytest.mark.parametrize("revocation", ["disabled", "epoch", "method"])
async def test_google_routes_refuse_revoked_session(client, configured, monkeypatch, route, revocation):
    from starlette.responses import RedirectResponse
    from unittest.mock import Mock

    assert signed_in(await sign_in(client))
    google = configured._oauth.google
    google.authorize_redirect = AsyncMock(return_value=RedirectResponse("https://accounts.example.com"))
    google.authorize_access_token = AsyncMock(return_value={"access_token": "test-access", "refresh_token": "test-refresh"})
    monkeypatch.setattr(configured, "_google_requested_scopes", lambda user: ["test-scope"])
    write = Mock()
    monkeypatch.setattr(db, "upsert_google_token", write)
    if revocation == "disabled":
        web_auth.set_disabled(configured._config.db_path, "alice", True)
    elif revocation == "epoch":
        web_auth.bump_epoch(configured._config.db_path, "alice")
    else:
        configured._config.web.auth = ["nextcloud"]
    response = await client.get("/istota/google/" + route)
    # The callback is not replayed after a sign-in, so it names no way back.
    query = "?next=google-connect" if route == "connect" else ""
    assert response.status_code == 302 and response.headers["location"] == "/istota/login" + query
    google.authorize_redirect.assert_not_awaited()
    google.authorize_access_token.assert_not_awaited()
    write.assert_not_called()


async def test_google_callback_rechecks_after_token_exchange(client, configured, monkeypatch):
    from unittest.mock import Mock

    assert signed_in(await sign_in(client))
    async def exchange(request):
        web_auth.bump_epoch(configured._config.db_path, "alice")
        return {"access_token": "test-access", "refresh_token": "test-refresh"}
    configured._oauth.google.authorize_access_token = AsyncMock(side_effect=exchange)
    write = Mock()
    monkeypatch.setattr(db, "upsert_google_token", write)
    response = await client.get("/istota/google/callback")
    assert response.status_code == 302 and response.headers["location"] == "/istota/login"
    write.assert_not_called()


async def test_recovery_codes_need_step_up_on_an_email_session(client, configured, monkeypatch):
    """Account passwords no longer authorize recovery reveal."""
    from istota.credentials import generated

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    path = configured._config.db_path
    with db.get_db(path) as conn:
        generated.create(conn, "alice", name="generated_acme", username="alice@example.com",
                         password="fixture-password", url="https://acme.example")
        generated.set_recovery(conn, "alice", "generated_acme", "fixture-rc-1111-aaaa")
    assert signed_in(await sign_in(client))
    url = "/istota/api/settings/credentials/generated_acme/recovery"
    origin = {"Origin": "https://example.com"}
    configured._config.email.enabled = True
    for body in ({"confirm": True}, {"confirm": True, "password": "wrong password"}):
        refused = await client.post(url, json=body, headers=origin)
        assert refused.status_code == 403
        assert refused.json()["field"] == "code"
        assert "fixture-rc" not in refused.text
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args))
    request = await client.post("/istota/api/settings/step-up",
                                json={"action": "recovery_reveal", "method": "email"}, headers=origin)
    code = re.search(r"[0-9]{6}", sent[-1][2])[0]
    response = await client.post(url, json={"step_up": {"request_id": request.json()["request_id"], "code": code}}, headers=origin)
    assert response.status_code == 200, response.text
    assert response.json() == {"codes": ["fixture-rc-1111-aaaa"], "spent": [], "format": "block"}


# ISSUE-777: the unauthenticated sign-in posts read a bounded body. The form was
# parsed before the CSRF check and the throttle, and the proxy's general limit
# is 512 MiB, so a cookie-less client could make the app take in megabytes.
# Every sign-in posts JSON now, read through `public_api.read_json` at its
# 16 KiB limit once the CSRF token checks.
SIGN_IN_JSON_ROUTES = (
    "/istota/public/api/sign-in",
    "/istota/public/api/sign-in-code/request",
    "/istota/public/api/sign-in-code",
    "/istota/public/api/reset",
    "/istota/public/api/set-password",
    "/istota/public/api/local-sign-in",
)
SIGN_IN_JSON_PURPOSES = {
    "/istota/public/api/sign-in": ("login", "csrf"),
    "/istota/public/api/sign-in-code/request": ("login", "code_csrf"),
    "/istota/public/api/sign-in-code": ("sign-in-code", "csrf"),
    "/istota/public/api/reset": ("reset", "csrf"),
    "/istota/public/api/set-password": ("set-password", "csrf"),
    "/istota/public/api/local-sign-in": ("local", "csrf"),
}
LOCAL_HOST = "localhost:8123"
OVERSIZED = 2 * 1024 * 1024
CHUNK = 16 * 1024
# The most any reader of these forms may take in before refusing.
READ_CEILING = 64 * 1024 + CHUNK


def every_auth_method(configured):
    configured._config.web.auth = ["email", "nextcloud", "local_code"]
    configured._config.site.hostname = LOCAL_HOST


async def post_counted(app, path, body, *, content_length, method="POST",
                       content_type="application/x-www-form-urlencoded", cookie=None, headers=()):
    """Send ``body`` in chunks through raw ASGI; return (status, bytes the app took)."""
    chunks = [body[i:i + CHUNK] for i in range(0, len(body), CHUNK)] or [b""]
    taken = 0
    sent = []

    async def receive():
        nonlocal taken
        if chunks:
            chunk = chunks.pop(0)
            taken += len(chunk)
            return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    headers = [(b"host", LOCAL_HOST.encode()), (b"content-type", content_type.encode()),
               *((name.lower().encode(), value.encode()) for name, value in headers)]
    if cookie is not None:
        headers.append((b"cookie", cookie.encode()))
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "https", "path": path, "raw_path": path.encode(),
        "root_path": "", "query_string": b"", "headers": headers,
        "client": ("127.0.0.1", 40000), "server": ("localhost", 8123),
    }
    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], taken


JSON_ORIGIN = (("origin", f"http://{LOCAL_HOST}"),)


@pytest.mark.parametrize("path", SIGN_IN_JSON_ROUTES)
async def test_an_oversized_sign_in_without_its_token_is_refused_unread(configured, path):
    every_auth_method(configured)
    body = b'{"email": "' + b"a" * OVERSIZED + b'"}'
    status, taken = await post_counted(configured.app, path, body, content_length=len(body),
                                       content_type="application/json", headers=JSON_ORIGIN)
    assert status == 403
    assert taken == 0


@pytest.mark.parametrize("declared", ["length", "short", "none"])
@pytest.mark.parametrize("path", SIGN_IN_JSON_ROUTES)
async def test_an_oversized_sign_in_with_its_token_is_not_read_past_the_limit(configured, path, declared):
    every_auth_method(configured)
    which, key = SIGN_IN_JSON_PURPOSES[path]
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url=f"https://{LOCAL_HOST}") as client:
        token = (await page.context(client, which)).json()[key]
        cookie = f"istota_session={client.cookies.get('istota_session')}"
    body = b'{"email": "' + b"a" * OVERSIZED + b'"}'
    length = {"length": len(body), "short": 100, "none": None}[declared]
    status, taken = await post_counted(configured.app, path, body, content_length=length,
                                       content_type="application/json", cookie=cookie,
                                       headers=(*JSON_ORIGIN, ("x-csrf-token", token)))
    assert status == 413
    assert taken <= (0 if declared == "length" else READ_CEILING)


async def test_the_sign_in_body_is_read_field_by_field(client):
    """A right token and a wrong password reach the password check, not the CSRF one."""
    response = await sign_in(client, password="not the password")
    assert response.status_code == 400
    assert response.json()["state"] == "failed"


@pytest.mark.parametrize("body", [
    {"email": "alice@example.com"},
    {"email": "alice@example.com", "password": PASSWORD, "extra": "x"},
    {"email": "alice@example.com", "password": 1},
])
async def test_a_sign_in_body_of_another_shape_is_refused(client, body):
    response = await page.post(client, page.SIGN_IN, body, await page.csrf(client))
    assert response.status_code == 400 and response.json()["state"] == "invalid_request"
    assert "user" not in session_value(client)


async def test_the_largest_set_password_form_fits_under_the_limit(client, configured):
    """Two passwords at the 1024-byte cap, every character escaped to six in JSON, still sign in."""
    from istota.webui import public_api

    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    password = "\x01" * 1024
    assert len(password.encode()) == 1024
    response = await page.set_password(client, token, password)
    assert len(response.request.content) > 12 * 1024
    assert len(response.request.content) < public_api.BODY_LIMIT
    assert page.redirected(response), response.text


# The GET routes under /istota/api/ that answer with no session: whether an
# install is set up, and what the phone app reads before anyone signs in.
ANONYMOUS_API_GETS = {"/istota/api/setup/state", "/istota/api/mobile/config"}


async def test_only_the_listed_api_reads_answer_without_a_session(client, configured):
    paths = {
        route.path for route in configured.app.routes
        if "GET" in (getattr(route, "methods", None) or ()) and route.path.startswith("/istota/api/")
    }
    assert len(paths) > 100, "the app's routes were not found"
    answered = set()
    for path in sorted(paths):
        response = await client.get(re.sub(r"\{[^}]+\}", "1", path))
        if response.status_code != 401:
            answered.add(path)
    assert answered == ANONYMOUS_API_GETS


# ISSUE-783: FastAPI reads a declared body parameter before any dependency
# runs, so `require_auth` used to refuse an anonymous upload only after every
# byte of it had arrived. A guard in front of the API refuses it unread.
BODY_ROUTES = (
    ("POST", "/istota/api/feeds/import-opml", "multipart/form-data; boundary=x"),
    ("POST", "/istota/api/health/panels/upload", "multipart/form-data; boundary=x"),
    ("PUT", "/istota/api/briefings/blocks", "application/json"),
)
API_BODY = b"x" * (4 * 1024 * 1024)


def session_cookie(client):
    return f"istota_session={client.cookies.get('istota_session')}"


@pytest.mark.parametrize("method,path,content_type", BODY_ROUTES)
async def test_an_anonymous_api_body_is_refused_unread(configured, method, path, content_type):
    status, taken = await post_counted(configured.app, path, API_BODY, content_length=len(API_BODY),
                                       method=method, content_type=content_type)
    assert status == 401
    assert taken == 0


async def test_an_anonymous_api_body_without_a_declared_length_is_refused_unread(configured):
    status, taken = await post_counted(configured.app, "/istota/api/briefings/blocks", API_BODY,
                                       content_length=None, method="PUT",
                                       content_type="application/json")
    assert status == 401
    assert taken == 0


async def test_an_api_body_under_a_revoked_session_is_refused_unread(client, configured):
    set_session(client, configured, {"user": {"username": "alice"},
                                     "auth": {"method": "email", "epoch": 999}})
    status, taken = await post_counted(configured.app, "/istota/api/briefings/blocks", API_BODY,
                                       content_length=len(API_BODY), method="PUT",
                                       content_type="application/json",
                                       cookie=session_cookie(client))
    assert status == 401
    assert taken == 0


async def test_an_api_body_under_a_live_session_reaches_the_route(client, configured):
    assert signed_in(await sign_in(client))
    body = b'{"reorder": {"briefing_name": "none", "ordered_ids": []}}'
    status, taken = await post_counted(configured.app, "/istota/api/briefings/blocks", body,
                                       content_length=len(body), method="PUT",
                                       content_type="application/json",
                                       cookie=session_cookie(client))
    assert status != 401
    assert taken == len(body)


def _dependency_calls(app, dependant, seen):
    from fastapi.dependencies.utils import get_dependant

    for dep in dependant.dependencies:
        call = app.dependency_overrides.get(dep.call, dep.call)
        if call in seen:
            continue
        seen.add(call)
        sub = dep if call is dep.call else get_dependant(path="", call=call)
        _dependency_calls(app, sub, seen)
    return seen


def _api_routes(app):
    from fastapi.routing import APIRoute

    return [r for r in app.routes if isinstance(r, APIRoute)]


def test_every_route_with_a_body_parameter_is_behind_the_guard(configured):
    """A declared body is read before auth runs; only the guard's prefix stops that."""
    # `body_field` also covers a body declared inside a dependency.
    routes = [r for r in _api_routes(configured.app) if r.body_field is not None]
    assert routes
    outside = [r.path for r in routes if not r.path.startswith(configured.API_BODY_GUARD_PREFIX)]
    assert outside == []


# Under the guard's prefix a request with a body needs a session, so a route
# there that takes one with no session (a webhook, a sign-in form) would be
# refused by the guard. This one authenticates itself before reading.
SESSIONLESS_API_WRITES = {"/istota/api/account/password"}


def test_no_api_route_takes_a_body_without_a_session(configured):
    app = configured.app
    unauthenticated = set()
    for route in _api_routes(app):
        if not route.path.startswith(configured.API_BODY_GUARD_PREFIX):
            continue
        if not route.methods - {"GET", "HEAD"}:
            continue
        if configured._require_api_auth not in _dependency_calls(app, route.dependant, set()):
            unauthenticated.add(route.path)
    # A device token route checks the session or the bearer itself, and the
    # guard checks the bearer before the body (`DEVICE_TOKEN_ROUTES`).
    device_routes = {path for _, path in configured.DEVICE_TOKEN_ROUTES}
    assert unauthenticated == SESSIONLESS_API_WRITES | device_routes


# `/login?next=<key>` is how a page that lost its session asks to be brought
# back (`expireSession` on /notes/new). The key is looked up in the fixed
# `_POST_LOGIN_TARGETS` table and only a known key is stored, so the parameter
# can never name a URL. Every way of signing in honours it.
NOTES_NEW = "/istota/notes/new/"


async def test_a_password_login_from_next_lands_on_its_page(client):
    response = await page.sign_in(client, "alice@example.com", PASSWORD, params={"next": "notes-new"})
    assert response.status_code == 200
    assert response.json() == {"state": "redirect", "bot_name": "Istota", "redirect": NOTES_NEW}


async def test_a_code_login_from_next_lands_on_its_page(client, configured):
    configured._config.email.enabled = True
    with capture_sends() as sent:
        await page.request_code(client, "alice@example.com", params={"next": "notes-new"})
    code = re.search(r"^(\d{6})$", sent.calls[-1].mail.body, re.M)[1]
    response = await page.enter_code(client, code)
    assert response.status_code == 200
    assert response.json()["redirect"] == NOTES_NEW


async def test_a_nextcloud_login_from_next_carries_it_across_the_provider(client, configured):
    from fastapi.responses import RedirectResponse

    configured._oauth.nextcloud.authorize_redirect = AsyncMock(
        return_value=RedirectResponse("https://cloud.example.com/authorize", status_code=302),
    )
    await client.get("/istota/login", params={"next": "notes-new"})
    # The page builds its Nextcloud link from the key the server recorded.
    assert (await page.context(client)).json()["next"] == "notes-new"
    hop = await client.get("/istota/login", params={"go": "1", "next": "notes-new"})
    assert hop.status_code == 302
    response = await client.get("/istota/callback")
    assert response.status_code == 302
    assert response.headers["location"] == NOTES_NEW


@pytest.mark.parametrize("hostile", [
    "https://evil.example/", "//evil.example/", "/istota/../../evil",
    "notes-new/../x", "NOTES-NEW", "",
])
async def test_an_unknown_next_lands_on_the_default(client, hostile):
    await client.get("/istota/login", params={"next": hostile})
    assert (await page.context(client)).json()["next"] is None
    response = await sign_in(client)
    assert response.status_code == 200
    assert response.json()["redirect"] == "/istota/"


async def test_next_is_consumed_by_the_login_it_was_given_to(client):
    await page.sign_in(client, "alice@example.com", PASSWORD, params={"next": "notes-new"})
    assert "post_login_redirect" not in session_value(client)
    assert (await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD},
                            await page.csrf(client))).json()["redirect"] == "/istota/"


async def test_a_plain_login_page_forgets_an_earlier_next(client):
    await client.get("/istota/login", params={"next": "notes-new"})
    assert (await sign_in(client)).json()["redirect"] == "/istota/"


# A connection asked for in a browser with no session goes on after the sign-in
# (ISSUE-1537). Both routes are a plain GET, so landing on one starts it anew.
GOOGLE_CONNECT = "/istota/google/connect"
RECONNECT = "/istota/reconnect"
CONNECTIONS = "/istota/settings/connections"


@pytest.fixture
def providers(configured):
    """Both providers' authorize hops, and a Google ceiling with one service on by default."""
    from fastapi.responses import RedirectResponse

    configured._config.google_workspace = GoogleWorkspaceConfig(
        enabled=True, client_id="id", client_secret="secret",
        scopes=["https://www.googleapis.com/auth/drive.readonly"])
    configured._oauth.google.authorize_redirect = AsyncMock(
        return_value=RedirectResponse("https://accounts.google.com/authorize", status_code=302))
    configured._oauth.nextcloud.authorize_redirect = AsyncMock(
        return_value=RedirectResponse("https://cloud.example.com/authorize", status_code=302))
    return configured._oauth


async def _sent_to_sign_in(client, path):
    """Open a connect route with no session and follow it to the sign-in page."""
    sent = await client.get(path)
    assert sent.status_code == 302
    await client.get(sent.headers["location"])
    return sent.headers["location"]


async def _code_sign_in(client, configured):
    configured._config.email.enabled = True
    with capture_sends() as sent:
        await page.post(client, page.CODE_REQUEST, {"email": "alice@example.com"},
                        await page.csrf(client, "login", "code_csrf"))
    code = re.search(r"^(\d{6})$", sent.calls[-1].mail.body, re.M)[1]
    return await page.enter_code(client, code)


async def _password_sign_in(client, configured):
    return await page.post(client, page.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD},
                           await page.csrf(client))


@pytest.mark.parametrize("sign_in_with", [_password_sign_in, _code_sign_in])
@pytest.mark.parametrize("path,key,provider", [
    (GOOGLE_CONNECT, "google-connect", "google"), (RECONNECT, "nextcloud-connect", "nextcloud")])
async def test_a_connection_goes_on_after_an_email_sign_in(
        client, configured, providers, path, key, provider, sign_in_with):
    assert await _sent_to_sign_in(client, path) == f"/istota/login?next={key}"
    hop = getattr(providers, provider).authorize_redirect
    hop.assert_not_called()
    response = await sign_in_with(client, configured)
    assert response.json()["redirect"] == path
    assert "post_login_redirect" not in session_value(client)
    assert (await client.get(path)).headers["location"].endswith("/authorize")
    hop.assert_awaited_once()


async def test_a_google_connection_goes_on_after_a_nextcloud_sign_in(client, providers):
    await _sent_to_sign_in(client, GOOGLE_CONNECT)
    assert (await page.context(client)).json()["next"] == "google-connect"
    await client.get("/istota/login", params={"go": "1", "next": "google-connect"})
    assert (await client.get("/istota/callback")).headers["location"] == GOOGLE_CONNECT
    # Used once: the next sign-in of this browser lands on the start page.
    assert (await client.get("/istota/callback")).headers["location"] == "/istota/"


async def test_a_nextcloud_sign_in_is_the_connection_and_is_not_repeated(client, providers):
    await _sent_to_sign_in(client, RECONNECT)
    await client.get("/istota/login", params={"go": "1", "next": "nextcloud-connect"})
    assert (await client.get("/istota/callback")).headers["location"] == CONNECTIONS
    providers.nextcloud.authorize_redirect.assert_awaited_once()


async def test_a_nextcloud_connection_after_a_password_ends_in_settings(client, configured, providers):
    await _sent_to_sign_in(client, RECONNECT)
    assert (await _password_sign_in(client, configured)).json()["redirect"] == RECONNECT
    await client.get(RECONNECT)
    assert (await client.get("/istota/callback")).headers["location"] == CONNECTIONS
    providers.nextcloud.authorize_redirect.assert_awaited_once()


async def test_google_with_no_service_chosen_says_so_after_the_sign_in(client, configured, providers):
    configured._config.google_workspace.scopes = []
    await _sent_to_sign_in(client, GOOGLE_CONNECT)
    landing = (await _password_sign_in(client, configured)).json()["redirect"]
    assert (await client.get(landing)).headers["location"] == f"{CONNECTIONS}?google=no_scopes"
    providers.google.authorize_redirect.assert_not_called()


async def test_google_not_set_up_is_said_before_anybody_signs_in(client, providers):
    del providers.google
    answer = await client.get(GOOGLE_CONNECT)
    assert answer.status_code == 500 and answer.text == "Google Workspace not configured"


async def test_a_signed_in_browser_at_the_connect_login_keeps_its_session(client, configured, providers):
    await sign_in(client)
    assert (await client.get("/istota/login", params={"next": "google-connect"})).status_code in (200, 503)
    assert (await client.get("/istota/api/me")).status_code == 200
    assert (await _password_sign_in(client, configured)).json()["redirect"] == GOOGLE_CONNECT


async def test_the_way_back_to_sign_in_keeps_the_connection(client, providers):
    """The code, reset and error pages link back with the key their context carries."""
    await _sent_to_sign_in(client, GOOGLE_CONNECT)
    for name in ("sign-in-code", "reset", ""):
        assert (await page.context(client, name)).json()["next"] == "google-connect"
    # Opened with no code request in hand, the code page goes back itself.
    sent = await client.get("/istota/auth/sign-in-code")
    assert sent.headers["location"] == "/istota/login?next=google-connect"


DEVICE_ID = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"


async def _mint_device_token(client, configured, tmp_path, method):
    config = configured._config
    config.workspace_path = tmp_path / "mount"
    config.workspace_root("alice").mkdir(parents=True)
    user_profiles.update_profile(config.db_path, "alice", quick_notes_folder="Notes")
    response = await sign_in(client) if method == "email" else await client.get("/istota/callback")
    assert signed_in(response)
    minted = await client.post("/istota/api/devices", headers={"Origin": "https://example.com"},
                               json={"device_id": DEVICE_ID, "label": "iPhone", "scopes": ["notes"]})
    assert minted.status_code == 201
    return minted.json()["token"]


@pytest.mark.parametrize("method,mutation", [
    ("email", "epoch"), ("email", "password"), ("email", "reset"), ("email", "delete"),
    ("nextcloud", "epoch"), ("nextcloud", "delete"),
])
async def test_a_device_token_dies_with_its_credential(client, configured, tmp_path, method, mutation):
    token = await _mint_device_token(client, configured, tmp_path, method)
    path = configured._config.db_path
    if mutation == "epoch":
        web_auth.bump_epoch(path, "alice")
    elif mutation == "password":
        assert (await client.post("/istota/api/account/password", headers={"Origin": "https://example.com"},
                                  json={"current_password": PASSWORD,
                                        "new_password": PASSWORD + " changed"})).status_code == 200
    elif mutation == "reset":
        link = web_auth.issue_token(path, "alice", "reset", 600)
        policy = web_auth.policy_from_config(configured._config)
        assert web_auth.consume_and_set_password(path, link, "reset", PASSWORD + " reset", policy)
    elif mutation == "delete":
        web_auth.delete_identity(path, "alice")
    client.cookies.clear()
    response = await client.post("/istota/api/workspace/notes", json={"content": "Buy milk"},
                                 headers={"authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert not (configured._config.workspace_root("alice") / "Notes").exists()


@pytest.mark.parametrize("method", ["email", "nextcloud"])
async def test_a_device_token_outlives_its_web_session(client, configured, tmp_path, method):
    token = await _mint_device_token(client, configured, tmp_path, method)
    client.cookies.clear()
    assert (await client.get("/istota/api/me")).status_code == 401
    response = await client.post("/istota/api/workspace/notes", json={"content": "Buy milk"},
                                 headers={"authorization": f"Bearer {token}"})
    assert response.status_code == 201


# --- how long a sign-in lasts: seven days from the last use ---------------

def cookie_signed_ago(client, mod, monkeypatch, seconds):
    """Alice's session cookie, as signed `seconds` ago."""
    now = int(time.time())
    epoch = web_auth.get_identity(mod._config.db_path, "alice").credential_epoch
    with monkeypatch.context() as patched:
        patched.setattr(TimestampSigner, "get_timestamp", lambda self: now - seconds)
        set_session(client, mod, {"user": {"username": "alice", "display_name": "Alice"},
                                  "auth": {"method": "email", "epoch": epoch},
                                  "session_id": "a" * 32, "started_at": now - seconds, "known_browser": True})
    return client.cookies.get("istota_session")


async def test_use_renews_the_session_cookie(client, configured, built, monkeypatch):
    old = cookie_signed_ago(client, configured, monkeypatch, 6 * 24 * 60 * 60)
    answer = await client.get("/istota/api/me")
    assert answer.status_code == 200
    assert "Max-Age=604800" in answer.headers["set-cookie"]
    new = client.cookies.get("istota_session")
    assert new != old and new.split(".")[0] == old.split(".")[0]


async def test_a_cookie_signed_within_the_hour_is_left_alone(client, configured, built, monkeypatch):
    """The answer varies by cookie, so a new one each time would empty the browser's cache."""
    cookie_signed_ago(client, configured, monkeypatch, 30 * 60)
    answer = await client.get("/istota/api/me")
    assert answer.status_code == 200 and "set-cookie" not in answer.headers


async def test_a_cookie_unused_for_seven_days_is_not_renewed(client, configured, built, monkeypatch):
    cookie_signed_ago(client, configured, monkeypatch, 7 * 24 * 60 * 60 + 60)
    answer = await client.get("/istota/api/me")
    assert answer.status_code == 401 and "set-cookie" not in answer.headers


async def test_signing_out_with_an_old_cookie_clears_it(client, configured, built, monkeypatch):
    cookie_signed_ago(client, configured, monkeypatch, 2 * 60 * 60)
    await client.post("/istota/logout", headers={"Origin": "https://example.com"})
    assert "istota_session" not in client.cookies
