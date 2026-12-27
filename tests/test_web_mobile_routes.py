"""Browser handoff across real middleware, signed cookies and SQLite."""

import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

from istota import db, user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.webui import auth
from tests import test_web_auth_routes as routes
from tests.support import web_sign_in

ROOT = "/istota/auth/mobile"
PASSWORD = "a long example passphrase"
# The approve page is one document for every request id (`[request]`, prerendered once).
APPROVE_SHELL = "auth/mobile/authorize/request"
COMPLETE_SHELL = "auth/mobile/complete"
CALLBACK = ("com.cynium.istota.auth", "complete", "")


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as web

    config = Config(db_path=db_path, site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["email", "nextcloud"]),
                    users={"alice": UserConfig(display_name="Alice")})
    monkeypatch.setattr(web, "_config", config)
    monkeypatch.setattr(web.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(auth, "_N", 1024)
    user_profiles.ensure_profile(db_path, "alice", display_name="Alice")
    auth.upsert_identity(db_path, "alice", "alice@example.com")
    auth.set_password(db_path, "alice", PASSWORD)
    oauth = MagicMock()
    oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": "alice"})
    monkeypatch.setattr(web, "_oauth", oauth)
    return web


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app),
                           base_url="https://example.com") as client:
        yield client


@pytest.fixture(autouse=True)
def built(configured, tmp_path, monkeypatch):
    """A web build holding the signed-out pages' prerendered documents, the app's two among them."""
    static = tmp_path / "build"
    for name in ("login", "auth/sign-in-code", "auth/reset", "auth/local", APPROVE_SHELL, COMPLETE_SHELL):
        (static / f"{name}.html").parent.mkdir(parents=True, exist_ok=True)
        (static / f"{name}.html").write_text(routes.SHELL)
    monkeypatch.setattr(configured, "_STATIC_DIR", static)
    return static


def session(client):
    return json.loads(base64.b64decode(client.cookies.get("istota_session").split(".")[0]))


async def create(client):
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    response = await client.post(ROOT + "/requests", json={"challenge": challenge, "state": state})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload == {"request_id": payload["request_id"],
                       "authorize_path": ROOT + "/authorize/" + payload["request_id"], "expires_in": 600}
    return payload, verifier, state


async def sign_in(client):
    return await web_sign_in.sign_in(client, "alice@example.com", PASSWORD)


def landing(response) -> str:
    """Where a JSON sign-in sends the page."""
    assert response.status_code == 200 and response.json()["state"] == "redirect", response.text
    return response.json()["redirect"]


def state(response) -> str:
    return response.json()["state"]


def callback_fields(response) -> dict[str, str]:
    """The approval's answer: the app's fixed callback, carrying exactly the three proofs."""
    assert response.status_code == 200 and state(response) == "redirect", response.text
    callback = urlsplit(response.json()["redirect"])
    assert (callback.scheme, callback.netloc, callback.path) == CALLBACK
    assert not callback.fragment
    fields = parse_qs(callback.query, strict_parsing=True)
    assert set(fields) == {"request_id", "code", "state"} and all(len(v) == 1 for v in fields.values())
    return {name: values[0] for name, values in fields.items()}


async def approve(client, attempt, *, page_origin=None, username="alice",
                  installation="https://example.com/istota/"):
    """What the approve page does: its document, its view, then the approval with the context's token."""
    page = await client.get(attempt["authorize_path"])
    assert page.status_code == 200 and page.text == routes.SHELL
    routes.assert_public_headers(page)
    view = await web_sign_in.mobile_approval(client, attempt["request_id"])
    assert view.status_code == 200 and state(view) == "pending", view.text
    assert view.json()["account"]["username"] == username
    assert view.json()["installation"] == installation
    response = await web_sign_in.approve_mobile(client, attempt["request_id"], page_origin=page_origin)
    routes.assert_public_headers(response)
    return callback_fields(response)


async def test_email_handoff_continues_login_and_creates_fresh_session(client, configured):
    attempt, verifier, state = await create(client)
    assert not client.cookies
    response = await client.get(attempt["authorize_path"])
    assert response.status_code == 302 and response.headers["location"] == "/istota/login"
    login = await sign_in(client)
    assert landing(login) == attempt["authorize_path"]
    browser_session = session(client)
    callback = await approve(client, attempt)
    assert callback["state"] == state and callback["request_id"] == attempt["request_id"]
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com") as native:
        assert (await native.get("/istota/api/mobile/session")).status_code == 401
        response = await native.post(ROOT + "/exchange", data={
            "request_id": callback["request_id"], "code": callback["code"], "verifier": verifier,
        })
        assert response.status_code == 303, response.text
        assert response.headers["location"] == ROOT + "/complete"
        cookie = response.headers["set-cookie"].lower()
        assert "secure" in cookie and "httponly" in cookie and "samesite=lax" in cookie
        fresh = session(native)
        assert set(fresh) == {"user", "auth", "session_id", "known_browser", "started_at", "public", "mobile_handoff_id"}
        assert fresh["session_id"] != browser_session["session_id"]
        assert fresh["auth"] == browser_session["auth"]
        receipt = await native.get("/istota/api/mobile/session")
        assert receipt.status_code == 200
        assert receipt.json() == {"request_id": attempt["request_id"], "user_id": "alice"}
        assert receipt.headers["cache-control"] == "no-store"
        landed = await native.get(response.headers["location"])
        assert landed.status_code == 200 and landed.text == routes.SHELL
        routes.assert_public_headers(landed)
        replay = await native.post(ROOT + "/exchange", data={
            "request_id": callback["request_id"], "code": callback["code"], "verifier": verifier,
        })
        assert replay.status_code == 409
        auth.bump_epoch(configured._config.db_path, "alice")
        assert (await native.get("/istota/api/mobile/session")).status_code == 401


async def sheet(client, which="login") -> bool:
    """Whether the sign-in pages' context says they are in the app's sheet (ISSUE-821)."""
    return (await web_sign_in.context(client, which)).json()["sheet"]


async def test_sign_in_pages_inside_the_app_sheet_drop_the_page_chrome(client, configured, monkeypatch):
    """The sheet's UA cannot say, so the server does; the page drops its chrome and locks the viewport."""
    monkeypatch.setattr(configured, "_LOGIN_FAILURE_SECONDS", 0)
    assert not await sheet(client)
    attempt, _, _ = await create(client)
    await client.get(attempt["authorize_path"])
    for which in ("login", "sign-in-code", "reset"):
        assert await sheet(client, which)
    refused = await web_sign_in.post(client, web_sign_in.SIGN_IN,
                                     {"email": "alice@example.com", "password": "not the password"},
                                     await web_sign_in.csrf(client))
    assert refused.status_code == 400 and await sheet(client)
    await sign_in(client)
    # The fresh session no longer holds the request; the app's own pages are the sheet's by definition.
    assert not await sheet(client)
    assert await sheet(client, "mobile-approve") and await sheet(client, "mobile-complete")


async def test_a_browser_sign_in_keeps_the_full_page(client, configured, monkeypatch):
    monkeypatch.setattr(configured, "_LOGIN_FAILURE_SECONDS", 0)
    refused = await web_sign_in.post(client, web_sign_in.SIGN_IN,
                                     {"email": "alice@example.com", "password": "not the password"},
                                     await web_sign_in.csrf(client))
    assert refused.status_code == 400 and not await sheet(client)


async def test_the_app_pages_context_hands_the_approve_page_alone_a_token(client):
    approve_page = (await web_sign_in.context(client, "mobile-approve")).json()
    assert approve_page["sheet"] is True
    assert session(client)["csrf.mobile-approve"] == approve_page["csrf"]
    complete_page = (await web_sign_in.context(client, "mobile-complete")).json()
    assert complete_page["sheet"] is True and "csrf" not in complete_page


@pytest.mark.parametrize("endpoint,content_type", [
    ("requests", "application/json"), ("exchange", "application/x-www-form-urlencoded"),
    ("pair", "application/json"),
])
@pytest.mark.parametrize("case,status", [("type", 415), ("origin", 403), ("port", 403),
                                          ("scheme", 403), ("null", 403), ("zero-port", 403), ("length", 413)])
async def test_rejected_headers_never_consume_body(client, endpoint, content_type, case, status):
    async def unread():
        pytest.fail("rejected handoff consumed a body")
        yield b"x"

    headers = {"Content-Type": content_type}
    if case == "type":
        headers["Content-Type"] = "text/plain"
    elif case == "length":
        headers["Content-Length"] = "4097"
    else:
        headers["Origin"] = {"origin": "https://other.example.com", "port": "https://example.com:444",
                             "scheme": "http://example.com", "null": "null",
                             "zero-port": "https://example.com:0"}[case]
    response = await client.post(ROOT + "/" + endpoint, content=unread(), headers=headers)
    assert response.status_code == status
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("declared", [None, "1"])
@pytest.mark.parametrize("endpoint,content_type", [
    ("requests", "application/json"), ("exchange", "application/x-www-form-urlencoded"),
    ("pair", "application/json"),
])
async def test_stream_limit_stops_before_the_rest(client, declared, endpoint, content_type):
    taken = 0

    async def chunks():
        nonlocal taken
        for _ in range(10):
            taken += 1024
            yield b"x" * 1024

    headers = {"Content-Type": content_type}
    if declared:
        headers["Content-Length"] = declared
    response = await client.post(ROOT + "/" + endpoint, content=chunks(), headers=headers)
    assert response.status_code == 413
    assert taken == 5120


@pytest.mark.parametrize("endpoint,body", [
    ("requests", b'{"challenge":"x","challenge":"y","state":"z"}'),
    ("requests", b'{"challenge":"x","state":"z","callback":"https://other.example.com"}'),
    ("requests", b'{"challenge":1,"state":null}'),
    ("requests", b'{"challenge":"x","state":"\xff"}'),
    ("requests", b'[' * 2000 + b']' * 2000),
    ("exchange", b'request_id=x&code=y&verifier=z&verifier=a'),
    ("exchange", b'request_id=x&code=y&verifier=%ff'),
    ("exchange", b'request_id=x&code=y&verifier=%xx'),
    ("exchange", b'request_id=x&code=y&verifier=z&next=https://other.example.com'),
])
async def test_strict_fields_fail_closed(client, endpoint, body):
    content_type = "application/json" if endpoint == "requests" else "application/x-www-form-urlencoded"
    response = await client.post(ROOT + "/" + endpoint, content=body, headers={"Content-Type": content_type})
    assert response.status_code == 400
    assert response.json() == {"error": "mobile_handoff_failed"}


async def test_chunked_native_requests_and_ordinary_api_body_guard(client, configured):
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

    async def chunked(raw):
        yield raw[:10]
        yield raw[10:]

    response = await client.post(ROOT + "/requests", content=chunked(json.dumps({
        "challenge": challenge, "state": state,
    }).encode()), headers={"Content-Type": "application/json", "Origin": "https://example.com:443"})
    assert response.status_code == 200
    attempt = response.json()
    await sign_in(client)
    callback = await approve(client, attempt)
    client.cookies.clear()
    response = await client.post(ROOT + "/exchange", content=chunked(
        f'request_id={attempt["request_id"]}&code={callback["code"]}&verifier={verifier}'.encode()),
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert response.status_code == 303
    client.cookies.clear()

    async def unread():
        pytest.fail("ordinary anonymous API body was read")
        yield b"{}"

    for path in ("/istota/api/mobile/config", "/istota/api/push/devices", "/istota/api/mobile/session"):
        assert (await client.post(path, content=unread())).status_code == 401


def approval_digest(configured):
    with db.get_db(configured._config.db_path) as conn:
        return conn.execute("SELECT code_digest FROM web_mobile_auth_requests").fetchone()[0]


async def post_approval(client, request_id, token, **headers):
    return await client.post(web_sign_in.MOBILE_APPROVE, json={"request": request_id},
                             headers={**web_sign_in.origin(client), "X-CSRF-Token": token, **headers})


async def test_approval_needs_live_session_csrf_and_explicit_action(client, configured):
    attempt, verifier, _ = await create(client)
    token = await web_sign_in.csrf(client, "mobile-approve")
    anonymous = await post_approval(client, attempt["request_id"], token)
    assert anonymous.status_code == 401 and state(anonymous) == "signed_out"
    await sign_in(client)
    # The document and the view approve nothing.
    assert (await client.get(attempt["authorize_path"])).status_code == 200
    assert state(await web_sign_in.mobile_approval(client, attempt["request_id"])) == "pending"
    assert approval_digest(configured) is None
    token = await web_sign_in.csrf(client, "mobile-approve")
    bad = await post_approval(client, attempt["request_id"], "x")
    assert bad.status_code == 403 and state(bad) == "expired"
    # A token for another page approves nothing either.
    login_token = await web_sign_in.csrf(client, "login")
    assert (await post_approval(client, attempt["request_id"], login_token)).status_code == 403
    assert approval_digest(configured) is None
    auth.bump_epoch(configured._config.db_path, "alice")
    stale = await post_approval(client, attempt["request_id"], token)
    assert stale.status_code == 401 and state(stale) == "signed_out"
    assert approval_digest(configured) is None


async def test_the_old_form_post_is_gone(client, configured):
    attempt, _, _ = await create(client)
    await sign_in(client)
    await client.get(attempt["authorize_path"])
    response = await client.post(attempt["authorize_path"], data={"csrf_token": "x"},
                                 headers=web_sign_in.origin(client))
    assert response.status_code == 405
    assert approval_digest(configured) is None


async def test_the_view_says_who_without_a_session_or_a_live_request(client, configured):
    attempt, _, _ = await create(client)
    signed_out = await web_sign_in.mobile_approval(client, attempt["request_id"])
    assert signed_out.status_code == 401 and state(signed_out) == "signed_out"
    assert "account" not in signed_out.json()
    routes.assert_public_headers(signed_out)
    # The view parks nothing: only the document does, and only then sends to sign in.
    assert "istota_session" not in client.cookies
    await sign_in(client)
    unknown = await web_sign_in.mobile_approval(client, secrets.token_urlsafe(32))
    assert unknown.status_code == 400 and state(unknown) == "dead"
    malformed = await web_sign_in.mobile_approval(client, "x")
    assert malformed.status_code == 400 and state(malformed) == "dead"


@pytest.mark.parametrize("mutation,status,code", [
    ("expired", 410, "lapsed"), ("approved", 409, "used"), ("unknown", 400, "dead"),
])
async def test_an_approval_that_cannot_go_ahead_says_why(client, configured, mutation, status, code):
    attempt, _, _ = await create(client)
    await sign_in(client)
    request_id = attempt["request_id"]
    if mutation == "expired":
        with db.get_db(configured._config.db_path) as conn:
            conn.execute("UPDATE web_mobile_auth_requests SET expires_at=datetime('now','-1 second')")
    elif mutation == "approved":
        await approve(client, attempt)
    else:
        request_id = secrets.token_urlsafe(32)
    response = await web_sign_in.approve_mobile(client, request_id)
    assert response.status_code == status and state(response) == code
    assert "redirect" not in response.json()
    if mutation != "approved":
        view = await web_sign_in.mobile_approval(client, request_id)
        assert view.status_code == status and state(view) == code


async def test_a_second_approval_mints_no_second_code(client, configured):
    attempt, _, _ = await create(client)
    await sign_in(client)
    first = await approve(client, attempt)
    digest = approval_digest(configured)
    again = await web_sign_in.approve_mobile(client, attempt["request_id"])
    assert again.status_code == 409 and state(again) == "used"
    assert approval_digest(configured) == digest and first["code"]


async def test_the_document_keeps_its_protocol_answer_for_an_exchanged_request(client, configured):
    attempt, verifier, _ = await create(client)
    await sign_in(client)
    callback = await approve(client, attempt)
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com") as native:
        exchanged = await native.post(ROOT + "/exchange", data={
            "request_id": callback["request_id"], "code": callback["code"], "verifier": verifier,
        })
        assert exchanged.status_code == 303
    page = await client.get(attempt["authorize_path"])
    assert page.status_code == 409 and page.json() == {"error": "mobile_handoff_failed"}
    view = await web_sign_in.mobile_approval(client, attempt["request_id"])
    assert view.status_code == 409 and state(view) == "used"


async def test_an_approval_with_the_database_unavailable_is_503(client, configured):
    attempt, _, _ = await create(client)
    await sign_in(client)
    token = await web_sign_in.csrf(client, "mobile-approve")
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("DROP TABLE web_mobile_auth_requests")
    response = await post_approval(client, attempt["request_id"], token)
    assert response.status_code == 503 and state(response) == "unavailable"
    view = await web_sign_in.mobile_approval(client, attempt["request_id"])
    assert view.status_code == 503 and state(view) == "unavailable"


async def test_an_approval_from_another_origin_or_as_a_form_is_refused(client, configured):
    attempt, _, _ = await create(client)
    await sign_in(client)
    token = await web_sign_in.csrf(client, "mobile-approve")
    cross = await post_approval(client, attempt["request_id"], token, Origin="https://other.example.com")
    assert cross.status_code == 403 and state(cross) == "forbidden"
    form = await client.post(web_sign_in.MOBILE_APPROVE, data={"request": attempt["request_id"]},
                             headers={**web_sign_in.origin(client), "X-CSRF-Token": token})
    assert form.status_code == 415 and state(form) == "invalid_request"
    for body in ({}, {"request": attempt["request_id"], "next": "x"}, {"request": 1}):
        shaped = await client.post(web_sign_in.MOBILE_APPROVE, json=body,
                                   headers={**web_sign_in.origin(client), "X-CSRF-Token": token})
        assert shaped.status_code == 400 and state(shaped) == "invalid_request"
    assert approval_digest(configured) is None


async def test_an_oversized_approval_is_refused_unread_without_a_session(client):
    attempt, _, _ = await create(client)

    async def unread():
        pytest.fail("an anonymous approval body was read")
        yield b"{}"

    response = await client.post(web_sign_in.MOBILE_APPROVE, content=unread(),
                                 headers={"Content-Type": "application/json", **web_sign_in.origin(client)})
    assert response.status_code == 401 and state(response) == "signed_out"


async def test_an_oversized_approval_is_not_read_past_the_limit(client, configured):
    from istota.webui import public_api

    attempt, _, _ = await create(client)
    await sign_in(client)
    token = await web_sign_in.csrf(client, "mobile-approve")
    taken = 0

    async def chunks():
        nonlocal taken
        for _ in range(64):
            taken += 1024
            yield b"x" * 1024

    response = await client.post(web_sign_in.MOBILE_APPROVE, content=chunks(), headers={
        "Content-Type": "application/json", **web_sign_in.origin(client), "X-CSRF-Token": token})
    assert response.status_code == 413 and state(response) == "invalid_request"
    assert taken <= public_api.BODY_LIMIT + 1024
    assert approval_digest(configured) is None


@pytest.mark.parametrize("mutation", ["disabled", "epoch", "method", "expired", "verifier", "code"])
async def test_exchange_rechecks_authority_and_proof(client, configured, mutation):
    attempt, verifier, _ = await create(client)
    await sign_in(client)
    callback = await approve(client, attempt)
    if mutation == "disabled":
        auth.set_disabled(configured._config.db_path, "alice", True)
    elif mutation == "epoch":
        auth.bump_epoch(configured._config.db_path, "alice")
    elif mutation == "method":
        configured._config.web.auth = ["nextcloud"]
    elif mutation == "expired":
        with db.get_db(configured._config.db_path) as conn:
            conn.execute("UPDATE web_mobile_auth_requests SET code_expires_at=datetime('now','-1 second')")
    elif mutation == "verifier":
        verifier = secrets.token_urlsafe(32)
    else:
        callback["code"] = secrets.token_urlsafe(32)
    client.cookies.clear()
    response = await client.post(ROOT + "/exchange", data={
        "request_id": attempt["request_id"], "code": callback["code"], "verifier": verifier,
    })
    assert response.status_code == (410 if mutation == "expired" else 400)
    assert not client.cookies
    assert (await client.get("/istota/api/mobile/session")).status_code == 401


async def test_creation_is_throttled_through_http(client):
    for _ in range(5):
        await create(client)
    response = await client.post(ROOT + "/requests", json={
        "challenge": secrets.token_urlsafe(32), "state": secrets.token_urlsafe(32),
    })
    assert response.status_code == 429


async def test_email_code_resumes_mobile_approval(client, configured):
    attempt, _, _ = await create(client)
    await client.get(attempt["authorize_path"])
    requested = await web_sign_in.request_code(client, "alice@example.com")
    assert requested.json()["state"] == "sent"
    code = auth.mint_sign_in_code(configured._config.db_path, "alice").code
    signed_in = await web_sign_in.enter_code(client, code)
    assert landing(signed_in) == attempt["authorize_path"]
    assert "mobile_login_request" not in session(client)
    await approve(client, attempt)


async def test_nextcloud_oauth_state_and_identity_without_email(client, configured, monkeypatch):
    from authlib.integrations.starlette_client import OAuth
    from httpx2 import MockTransport, Response

    auth.delete_identity(configured._config.db_path, "alice")
    requests = []

    async def provider(request):
        requests.append(request)
        return Response(200, json={"access_token": "example-provider-token", "token_type": "Bearer",
                                   "user_id": "alice"})

    oauth = OAuth()
    oauth.register("nextcloud", client_id="example-client", client_secret="example-secret",
                   authorize_url="https://identity.example.com/authorize",
                   access_token_url="https://identity.example.com/token",
                   client_kwargs={"transport": MockTransport(provider)})
    monkeypatch.setattr(configured, "_oauth", oauth)
    attempt, verifier, state = await create(client)
    await client.get(attempt["authorize_path"])
    response = await client.get("/istota/login?go=1")
    provider_state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
    assert provider_state != state
    assert any(name.startswith("_state_nextcloud_") for name in session(client))
    wrong = await client.get("/istota/callback", params={"code": "example-code", "state": state})
    assert wrong.status_code == 302 and not requests
    assert wrong.headers["location"] == "/istota/auth/error?reason=sign_in_expired"
    # The error page is still in the app's sheet: the attempt stays parked.
    assert (await client.get("/istota/public/api/context")).json()["sheet"] is True
    response = await client.get("/istota/callback", params={"code": "example-code", "state": provider_state})
    assert response.status_code == 302
    assert response.headers["location"] == attempt["authorize_path"]
    assert len(requests) == 1
    callback = await approve(client, attempt)
    client.cookies.clear()
    response = await client.post(ROOT + "/exchange", data={
        "request_id": attempt["request_id"], "code": callback["code"], "verifier": verifier,
    })
    assert response.status_code == 303
    assert session(client)["auth"]["method"] == "nextcloud"
    assert auth.get_identity(configured._config.db_path, "alice") is None
    assert (await client.get("/istota/api/mobile/session")).json()["user_id"] == "alice"


async def test_continuation_expiry_and_arbitrary_next_are_not_redirects(client, configured):
    attempt, _, _ = await create(client)
    await client.get(attempt["authorize_path"])
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_mobile_auth_requests SET expires_at=datetime('now','-1 second')")
    response = await web_sign_in.sign_in(client, "alice@example.com", PASSWORD,
                                         params={"next": "https://other.example.com/"})
    assert landing(response) == "/istota/"
    assert "mobile_login_request" not in session(client)
    assert (await client.get(attempt["authorize_path"])).status_code == 410
    assert (await client.get("/istota/api/mobile/session")).status_code == 401


async def test_ambient_session_is_replaced_and_lost_response_does_not_allow_replay(client, configured):
    attempt, verifier, _ = await create(client)
    await sign_in(client)
    callback = await approve(client, attempt)
    old_session = session(client)
    old_cookie = client.cookies.get("istota_session")
    fields = {"request_id": attempt["request_id"], "code": callback["code"], "verifier": verifier}
    response = await client.post(ROOT + "/exchange", data=fields)
    assert response.status_code == 303
    assert session(client)["session_id"] != old_session["session_id"]
    assert not any(name.startswith("csrf.") for name in session(client))
    # A lost navigation completion with the cookie installed is recoverable.
    assert (await client.get("/istota/api/mobile/session")).json()["request_id"] == attempt["request_id"]
    # A lost cookie as well cannot be mistaken for that completed handoff.
    client.cookies.clear()
    client.cookies.set("istota_session", old_cookie, domain="example.com", path="/istota/")
    assert (await client.get("/istota/api/mobile/session")).status_code == 401
    assert (await client.post(ROOT + "/exchange", data=fields)).status_code == 409


async def test_no_auth_requires_configured_user_approval_and_receipt_cookie(client, configured):
    configured._config.web.auth = ["none"]
    configured._config.site.hostname = "localhost:8766"
    client.base_url = "https://localhost:8766"
    attempt, verifier, _ = await create(client)
    assert (await client.get("/istota/api/mobile/session")).status_code == 401
    response = await client.post(ROOT + "/exchange", data={
        "request_id": attempt["request_id"], "code": secrets.token_urlsafe(32), "verifier": verifier,
    })
    assert response.status_code == 400
    code = (await approve(client, attempt, page_origin="http://localhost:8766",
                          installation="http://127.0.0.1:8766/istota/"))["code"]
    response = await client.post(ROOT + "/exchange", data={
        "request_id": attempt["request_id"], "code": code, "verifier": verifier,
    })
    assert response.status_code == 303
    assert (await client.get("/istota/api/mobile/session")).json() == {
        "request_id": attempt["request_id"], "user_id": "alice",
    }
    configured._config.users = {"bob": UserConfig()}
    assert (await client.get("/istota/api/mobile/session")).status_code == 401


async def test_concurrent_exchange_has_one_winner(client, configured):
    import asyncio

    attempt, verifier, _ = await create(client)
    await sign_in(client)
    callback = await approve(client, attempt)
    fields = {"request_id": attempt["request_id"], "code": callback["code"], "verifier": verifier}

    async def redeem():
        async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com") as native:
            response = await native.post(ROOT + "/exchange", data=fields)
            receipt = await native.get("/istota/api/mobile/session")
            return response.status_code, receipt.status_code

    assert sorted(await asyncio.gather(redeem(), redeem())) == [(303, 200), (409, 401)]


async def test_exchange_failure_after_consumption_stays_consumed(client, configured, monkeypatch):
    import sqlite3

    attempt, verifier, _ = await create(client)
    await sign_in(client)
    callback = await approve(client, attempt)
    fields = {"request_id": attempt["request_id"], "code": callback["code"], "verifier": verifier}
    client.cookies.clear()
    original = user_profiles.get_profile

    def unavailable(*args):
        raise sqlite3.OperationalError("unavailable")

    monkeypatch.setattr(user_profiles, "get_profile", unavailable)
    response = await client.post(ROOT + "/exchange", data=fields)
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert not client.cookies
    monkeypatch.setattr(user_profiles, "get_profile", original)
    assert (await client.post(ROOT + "/exchange", data=fields)).status_code == 409
    assert (await client.get("/istota/api/mobile/session")).status_code == 401


async def test_local_code_continuation_keeps_host_guard(client, configured):
    configured._config.web.auth = ["local_code"]
    configured._config.site.hostname = "localhost:8766"
    client.base_url = "https://localhost:8766"
    attempt, _, _ = await create(client)
    await client.get(attempt["authorize_path"])
    assert (await web_sign_in.context(client, "local")).json()["sheet"] is True
    code = auth.issue_token(configured._config.db_path, "alice", "local_login", 60)
    response = await web_sign_in.local_sign_in(client, code, page_origin="http://localhost:8766")
    assert response.status_code == 200, response.text
    assert response.json()["redirect"] == attempt["authorize_path"]
    assert session(client)["auth"]["method"] == "local_code"
    assert (await client.get(attempt["authorize_path"])).status_code == 200
    response = await client.get(attempt["authorize_path"], headers={"Host": "other.example.com"})
    assert response.status_code == 403


async def test_approval_names_the_session_and_the_configured_installation(client, configured):
    """The view hands the name over as data (the page renders it as text) and the
    installation from `[site] hostname`, never from the request's own Host."""
    attempt, _, _ = await create(client)
    hostile = '<img src=x onerror="bad()">'
    user_profiles.update_profile(configured._config.db_path, "alice", display_name=hostile)
    await sign_in(client)
    page = await client.get(attempt["authorize_path"], headers={"Host": "other.example.com",
                                                             "X-Forwarded-Host": "forwarded.example.com"})
    assert page.status_code == 200 and page.text == routes.SHELL
    view = await client.get(web_sign_in.MOBILE_APPROVE, params={"request": attempt["request_id"]},
                            headers={"Host": "other.example.com", "X-Forwarded-Host": "forwarded.example.com"})
    assert view.status_code == 200
    assert view.json()["account"] == {"display_name": hostile, "username": "alice"}
    assert view.json()["installation"] == "https://example.com/istota/"
    assert "other.example.com" not in view.text and "forwarded.example.com" not in view.text


async def test_the_app_pages_are_the_signed_out_documents(client, configured):
    attempt, _, _ = await create(client)
    await sign_in(client)
    for path in (attempt["authorize_path"], ROOT + "/complete"):
        page = await client.get(path)
        assert page.status_code == 200 and page.text == routes.SHELL
        routes.assert_public_headers(page)
    # A request id that names nothing keeps the protocol's own answer, before any session check.
    client.cookies.clear()
    gone = await client.get(ROOT + "/authorize/" + secrets.token_urlsafe(32))
    assert gone.status_code == 400 and gone.json() == {"error": "mobile_handoff_failed"}
    assert gone.headers["cache-control"] == "no-store"
    # Signed out, the document parks the request and sends to sign in, as before.
    parked = await client.get(attempt["authorize_path"])
    assert parked.status_code == 302 and parked.headers["location"] == "/istota/login"
    assert session(client)["mobile_login_request"] == attempt["request_id"]


async def test_the_approval_drops_a_parked_request(client, configured):
    """A request parked by a signed-in browser's earlier visit does not outlive its approval."""
    attempt, _, _ = await create(client)
    await sign_in(client)
    routes.set_session(client, configured, {**session(client), "mobile_login_request": attempt["request_id"]})
    await approve(client, attempt)
    assert "mobile_login_request" not in session(client)


async def test_invalid_proofs_and_unavailable_database_fail_closed(client, configured):
    for challenge, state in [("x", secrets.token_urlsafe(32)), (secrets.token_urlsafe(32), "x")]:
        response = await client.post(ROOT + "/requests", json={"challenge": challenge, "state": state})
        assert response.status_code == 400 and not client.cookies
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("DROP TABLE web_mobile_auth_requests")
    response = await client.post(ROOT + "/requests", json={
        "challenge": secrets.token_urlsafe(32), "state": secrets.token_urlsafe(32),
    })
    assert response.status_code == 503 and not client.cookies


async def test_no_auth_receipt_rejects_disabled_account(client, configured):
    configured._config.web.auth = ["none"]
    configured._config.site.hostname = "localhost:8766"
    client.base_url = "https://localhost:8766"
    attempt, verifier, _ = await create(client)
    # No-auth mode lets a post with no Origin through, as curl sends none.
    token = await web_sign_in.csrf(client, "mobile-approve")
    approved = await client.post(web_sign_in.MOBILE_APPROVE, json={"request": attempt["request_id"]},
                                 headers={"X-CSRF-Token": token})
    code = callback_fields(approved)["code"]
    exchanged = await client.post(ROOT + "/exchange", data={
        "request_id": attempt["request_id"], "code": code, "verifier": verifier,
    })
    assert exchanged.status_code == 303
    auth.set_disabled(configured._config.db_path, "alice", True)
    assert (await client.get("/istota/api/mobile/session")).status_code == 401


# Pairing: a signed-in browser mints a code, a cookie-less phone spends it.

PAIRINGS = "/istota/api/mobile/pairings"
ORIGIN = {"Origin": "https://example.com"}


async def mint(client, **headers):
    response = await client.post(PAIRINGS, headers={**ORIGIN, **headers})
    assert response.status_code == 201, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert set(body) == {"id", "payload", "server", "expires_in"}
    assert body["expires_in"] == 300 and type(body["id"]) is int
    return body


def pairing_code(minted):
    payload = json.loads(minted["payload"])
    assert list(payload) == ["istota", "v", "server", "code"]
    assert payload["istota"] == "pair" and payload["v"] == 1 and payload["server"] == minted["server"]
    return payload["code"]


async def pair(client, code, **headers):
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    response = await client.post(ROOT + "/pair", json={"pairing": code, "challenge": challenge, "state": state},
                                 headers=headers)
    assert response.headers["cache-control"] == "no-store"
    return response, verifier, state


async def status(client, pairing_id):
    response = await client.get(f"{PAIRINGS}/{pairing_id}")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    return response.json()["status"]


async def test_pairing_signs_in_a_phone_with_no_cookies(client, configured, caplog):
    import logging

    await sign_in(client)
    with caplog.at_level(logging.INFO, logger="istota"):
        minted = await mint(client)
        assert minted["server"] == "https://example.com/istota/"
        code = pairing_code(minted)
        assert await status(client, minted["id"]) == "pending"
        async with AsyncClient(transport=ASGITransport(app=configured.app),
                               base_url="https://example.com") as phone:
            response, verifier, state = await pair(phone, code)
            assert response.status_code == 200, response.text
            assert response.headers["referrer-policy"] == "no-referrer"
            approval = response.json()
            assert set(approval) == {"request_id", "code", "state"} and approval["state"] == state
            assert not phone.cookies
            assert await status(client, minted["id"]) == "signing_in"
            exchanged = await phone.post(ROOT + "/exchange", data={
                "request_id": approval["request_id"], "code": approval["code"], "verifier": verifier,
            })
            assert exchanged.status_code == 303, exchanged.text
            receipt = await phone.get("/istota/api/mobile/session")
            assert receipt.status_code == 200
            assert receipt.json() == {"request_id": approval["request_id"], "user_id": "alice"}
            assert session(phone)["auth"] == session(client)["auth"]
            assert await status(client, minted["id"]) == "connected"
            replay, _, _ = await pair(phone, code)
            assert replay.status_code == 409
            assert replay.json() == {"error": "mobile_handoff_failed"}
    logged = caplog.text
    assert f"mobile_pairing_created user='alice' id={minted['id']}" in logged
    assert f"mobile_pairing_redeemed user='alice' id={minted['id']}" in logged
    assert "mobile_pairing_refused reason=replay source=" in logged
    for secret in (code, minted["payload"], approval["code"], verifier, state):
        assert secret not in logged


async def test_minting_needs_a_session_and_the_origin(client, configured):
    assert (await client.post(PAIRINGS, headers=ORIGIN)).status_code == 401
    await sign_in(client)
    refused = await client.post(PAIRINGS)
    assert refused.status_code == 403 and refused.headers["cache-control"] == "no-store"
    cross = await client.post(PAIRINGS, headers={"Origin": "https://other.example.com"})
    assert cross.status_code == 403
    with db.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_pairings").fetchone()[0] == 0
    auth.bump_epoch(configured._config.db_path, "alice")
    # `_ApiBodyAuthGuard` answers a POST from a dead session before the route runs.
    assert (await client.post(PAIRINGS, headers=ORIGIN)).status_code == 401
    stale = await client.get(f"{PAIRINGS}/1")
    assert stale.status_code == 401 and stale.headers["cache-control"] == "no-store"


async def test_anonymous_mint_is_refused_before_its_body_is_read(client):
    async def unread():
        pytest.fail("anonymous pairing body was read")
        yield b"{}"

    assert (await client.post(PAIRINGS, content=unread(), headers=ORIGIN)).status_code == 401
    assert (await client.delete(f"{PAIRINGS}/1", headers=ORIGIN)).status_code == 401
    anonymous = await client.get(f"{PAIRINGS}/1")
    assert anonymous.status_code == 401 and anonymous.headers["cache-control"] == "no-store"


async def test_minting_ignores_a_body(client):
    await sign_in(client)
    response = await client.post(PAIRINGS, json={"server": "https://other.example.com/istota/"}, headers=ORIGIN)
    assert response.status_code == 201
    assert response.json()["server"] == "https://example.com/istota/"


async def test_payload_server_comes_from_config_not_the_request(client):
    await sign_in(client)
    minted = await mint(client, Host="other.example.com", **{"X-Forwarded-Host": "forwarded.example.com"})
    assert minted["server"] == "https://example.com/istota/"
    assert "other.example.com" not in minted["payload"] and "forwarded.example.com" not in minted["payload"]


@pytest.mark.parametrize("hostname", ["localhost:8766", "127.0.0.1:8766"])
async def test_minting_without_an_https_origin_is_unavailable(client, configured, hostname):
    configured._config.web.auth = ["none"]
    configured._config.site.hostname = hostname
    client.base_url = f"https://{hostname}"
    response = await client.post(PAIRINGS)
    assert response.status_code == 503
    assert response.json() == {"error": "pairing_unavailable"}
    assert response.headers["cache-control"] == "no-store"
    with db.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_mobile_pairings").fetchone()[0] == 0


async def test_three_live_codes_then_too_many(client):
    await sign_in(client)
    for _ in range(3):
        await mint(client)
    response = await client.post(PAIRINGS, headers=ORIGIN)
    assert response.status_code == 429
    assert response.json() == {"error": "too_many_codes"}
    assert response.headers["cache-control"] == "no-store"


async def test_cancelled_code_cannot_be_spent(client):
    await sign_in(client)
    minted = await mint(client)
    response = await client.delete(f"{PAIRINGS}/{minted['id']}", headers=ORIGIN)
    assert response.status_code == 204 and response.headers["cache-control"] == "no-store"
    assert await status(client, minted["id"]) == "cancelled"
    again = await client.delete(f"{PAIRINGS}/{minted['id']}", headers=ORIGIN)
    assert again.status_code == 204
    client.cookies.clear()
    response, _, _ = await pair(client, pairing_code(minted))
    assert response.status_code == 410
    assert response.json() == {"error": "mobile_handoff_failed"}


async def test_cancel_needs_the_origin(client):
    await sign_in(client)
    minted = await mint(client)
    assert (await client.delete(f"{PAIRINGS}/{minted['id']}")).status_code == 403
    assert await status(client, minted["id"]) == "pending"


@pytest.mark.parametrize("pairing_id", ["x", "0", "-1", "1.0", "01", "9" * 40])
async def test_malformed_pairing_ids_are_not_found(client, pairing_id):
    await sign_in(client)
    for response in (await client.get(f"{PAIRINGS}/{pairing_id}"),
                     await client.delete(f"{PAIRINGS}/{pairing_id}", headers=ORIGIN)):
        assert response.status_code == 404
        assert response.json() == {"error": "not_found"}
        assert response.headers["cache-control"] == "no-store"


async def test_another_users_pairing_is_not_found(client, configured):
    await sign_in(client)
    minted = await mint(client)
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_mobile_pairings SET user_id='bob'")
    assert (await client.get(f"{PAIRINGS}/{minted['id']}")).status_code == 404
    assert (await client.get(f"{PAIRINGS}/{minted['id'] + 1}")).status_code == 404


async def test_epoch_bump_between_mint_and_scan_refuses_the_code(client, configured):
    await sign_in(client)
    minted = await mint(client)
    auth.bump_epoch(configured._config.db_path, "alice")
    client.cookies.clear()
    response, _, _ = await pair(client, pairing_code(minted))
    assert response.status_code == 400
    assert not client.cookies


async def test_pair_guesses_are_throttled(client, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="istota"):
        for _ in range(10):
            response, _, _ = await pair(client, secrets.token_urlsafe(32))
            assert response.status_code == 400
        response, _, _ = await pair(client, secrets.token_urlsafe(32))
    assert response.status_code == 429
    assert "mobile_pairing_refused reason=invalid" in caplog.text
    assert "mobile_pairing_refused reason=throttled" in caplog.text


@pytest.mark.parametrize("body", [
    b'{"pairing":"x","pairing":"y","challenge":"z","state":"w"}',
    b'{"pairing":"x","challenge":"z","state":"w","server":"https://other.example.com/"}',
    b'{"pairing":"x","challenge":"z"}',
    b'{"pairing":1,"challenge":"z","state":"w"}',
])
async def test_pair_fields_fail_closed(client, body):
    response = await client.post(ROOT + "/pair", content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 400
    assert response.json() == {"error": "mobile_handoff_failed"}
    assert response.headers["cache-control"] == "no-store"


async def test_pair_with_the_database_unavailable_is_503(client, configured):
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("DROP TABLE web_mobile_pairings")
    response, _, _ = await pair(client, secrets.token_urlsafe(32))
    assert response.status_code == 503


@pytest.mark.parametrize("path", ["/istota/google/connect", "/istota/reconnect"])
async def test_a_connection_asked_for_later_outranks_a_sign_in_left_open(client, configured, path):
    payload, _, _ = await create(client)
    await client.get(payload["authorize_path"])
    assert session(client)["mobile_login_request"] == payload["request_id"]
    sent = await client.get(path)
    await client.get(sent.headers["location"])
    token = await web_sign_in.csrf(client)
    response = await web_sign_in.post(
        client, web_sign_in.SIGN_IN, {"email": "alice@example.com", "password": PASSWORD}, token)
    assert response.json()["redirect"] == path
