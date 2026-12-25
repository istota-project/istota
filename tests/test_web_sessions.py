"""When a web session ends: sign-out, sign-out everywhere and its maximum age."""

import base64
import hashlib
import json
import secrets
import time

from httpx import ASGITransport, AsyncClient
import pytest

from istota import db, user_profiles
from istota.webui import auth as web_auth
from tests.test_web_auth_routes import (  # noqa: F401
    _cheap_password_hash, client, configured, session_value, set_session, sign_in, signed_in,
)

ORIGIN = {"Origin": "https://example.com"}
ME = "/istota/api/me"
LOGOUT = "/istota/logout"
EVERYWHERE = "/istota/api/account/sign-out-everywhere"
DAY = 86400


def browser(mod):
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com")


def copy_session(source, target):
    target.cookies.set("istota_session", source.cookies.get("istota_session"),
                       domain="example.com", path="/istota/")


async def status(browser_client):
    return (await browser_client.get(ME)).status_code


def older_session(**fields):
    """A cookie as a release with no `started_at` signed it."""
    return {"user": {"username": "alice", "display_name": "Alice"}, **fields}


@pytest.mark.parametrize("method", ["email", "nextcloud"])
async def test_logout_ends_every_copy_of_the_session(client, configured, method):  # noqa: F811
    response = await sign_in(client) if method == "email" else await client.get("/istota/callback")
    assert signed_in(response)
    async with browser(configured) as copy, browser(configured) as other:
        copy_session(client, copy)
        assert signed_in(await sign_in(other))
        assert await status(copy) == 200
        answer = await client.post(LOGOUT, headers=ORIGIN)
        assert (answer.status_code, answer.json()) == (200, {"signed_out": True})
        assert await status(client) == 401
        assert await status(copy) == 401
        # A public page renews the cookie it was sent, and that one is ended too.
        await copy.get("/istota/public/api/context")
        assert await status(copy) == 401
        assert await status(other) == 200
    # The same browser signs in again as a session of its own.
    assert signed_in(await sign_in(client))
    assert await status(client) == 200


async def test_logout_answers_with_no_session(client):  # noqa: F811
    answer = await client.post(LOGOUT, headers=ORIGIN)
    assert (answer.status_code, answer.json()) == (200, {"signed_out": True})


@pytest.mark.parametrize("headers", [{}, {"Origin": "https://other.example.com"}, {"Origin": "null"}])
async def test_logout_needs_this_sites_origin(client, headers):  # noqa: F811
    assert signed_in(await sign_in(client))
    assert (await client.post(LOGOUT, headers=headers)).status_code == 403
    assert await status(client) == 200


async def test_a_plain_get_signs_nobody_out(client):  # noqa: F811
    assert signed_in(await sign_in(client))
    for headers in ({}, {"Referer": "https://example.com/istota/chat"}):
        answer = await client.get(LOGOUT, headers=headers)
        assert (answer.status_code, answer.headers["location"]) == (302, "/istota/")
        assert await status(client) == 200
    assert (await client.get(LOGOUT, headers={"Origin": "https://other.example.com"})).status_code == 403
    assert await status(client) == 200


async def test_the_page_a_browser_loads_after_logging_out_is_the_sign_in_page(client):  # noqa: F811
    """`LogoutButton` leaves by this address, which the Mac app watches for."""
    assert signed_in(await sign_in(client))
    await client.post(LOGOUT, headers=ORIGIN)
    answer = await client.get(LOGOUT)
    assert (answer.status_code, answer.headers["location"]) == (302, "/istota/login")


async def test_the_apps_get_with_its_origin_signs_out(client, configured):  # noqa: F811
    """The released iOS app sends its cookies, `Origin` and a GET, and refuses the redirect."""
    assert signed_in(await sign_in(client))
    async with browser(configured) as copy:
        copy_session(client, copy)
        answer = await client.get(LOGOUT, headers={**ORIGIN, "Accept": "application/json"})
        assert (answer.status_code, answer.headers["location"]) == (302, "/istota/login")
        assert await status(copy) == 401


async def test_a_failed_sign_out_is_not_reported_as_done(configured, monkeypatch):  # noqa: F811
    transport = ASGITransport(app=configured.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="https://example.com") as page:
        assert signed_in(await sign_in(page))

        def fail(*_args):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(web_auth, "end_session", fail)
        assert (await page.post(LOGOUT, headers=ORIGIN)).status_code == 500
        assert await status(page) == 200


async def test_a_session_ends_at_its_maximum_age_however_it_is_used(client, configured):  # noqa: F811
    assert signed_in(await sign_in(client))
    session = session_value(client)
    assert abs(session["started_at"] - time.time()) < 60
    await client.get(ME)
    assert session_value(client)["started_at"] == session["started_at"]

    limit = configured._config.web.auth_session_max_days * DAY
    set_session(client, configured, {**session, "started_at": int(time.time()) - limit + 60})
    assert await status(client) == 200
    set_session(client, configured, {**session, "started_at": int(time.time()) - limit, "kept": 1})
    # A page that asks for no session does not renew it either.
    await client.get("/istota/public/api/context")
    left = session_value(client)
    assert left["kept"] == 1 and not {"user", "auth", "session_id", "started_at"} & left.keys()
    assert await status(client) == 401


async def test_the_maximum_age_is_a_setting(client, configured):  # noqa: F811
    assert signed_in(await sign_in(client))
    set_session(client, configured, {**session_value(client), "started_at": int(time.time()) - 2 * DAY})
    assert await status(client) == 200
    configured._config.web.auth_session_max_days = 1
    assert await status(client) == 401


@pytest.mark.parametrize("ending", ["logout", "age"])
async def test_an_open_stream_ends_with_its_session(client, configured, ending):  # noqa: F811
    from starlette.requests import Request

    assert signed_in(await sign_in(client))
    session = session_value(client)
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "session": session})
    assert await configured._stream_authorized(request)
    if ending == "logout":
        await client.post(LOGOUT, headers=ORIGIN)
    else:
        session["started_at"] -= configured._config.web.auth_session_max_days * DAY
    assert not await configured._stream_authorized(request)


async def test_a_session_from_an_older_release_ages_from_its_first_use(client, configured):  # noqa: F811
    epoch = web_auth.get_identity(configured._config.db_path, "alice").credential_epoch
    set_session(client, configured, older_session(
        auth={"method": "email", "epoch": epoch}, session_id="ab" * 16))
    # Any answer settles it, so a cookie with no start is never signed again.
    await client.get("/istota/public/api/context")
    session = session_value(client)
    assert session["session_id"] == "ab" * 16
    assert abs(session["started_at"] - time.time()) < 60
    assert await status(client) == 200


async def test_signing_out_ends_the_copies_of_a_session_with_no_id(client, configured):  # noqa: F811
    epoch = web_auth.get_identity(configured._config.db_path, "alice").credential_epoch
    async with browser(configured) as copy:
        for each in (client, copy):
            set_session(each, configured, older_session(auth={"method": "email", "epoch": epoch}))
        assert await status(client) == 200
        await client.post(LOGOUT, headers=ORIGIN)
        assert await status(copy) == 401


@pytest.mark.parametrize("identity", [True, False])
async def test_sign_out_everywhere(client, configured, identity):  # noqa: F811
    """Also for a user who signs in by Nextcloud and has no login email."""
    if not identity:
        web_auth.delete_identity(configured._config.db_path, "alice")
    async with browser(configured) as other:
        assert signed_in(await client.get("/istota/callback"))
        assert signed_in(await other.get("/istota/callback"))
        assert (await client.post(EVERYWHERE)).status_code == 403
        assert await status(other) == 200
        answer = await client.post(EVERYWHERE, headers=ORIGIN)
        assert (answer.status_code, answer.json()) == (200, {"signed_out": True})
        assert await status(client) == 401
        assert await status(other) == 401
    assert signed_in(await client.get("/istota/callback"))
    assert await status(client) == 200


async def test_an_ended_session_cannot_sign_out_everywhere(client, configured):  # noqa: F811
    assert signed_in(await sign_in(client))
    async with browser(configured) as copy, browser(configured) as other:
        copy_session(client, copy)
        assert signed_in(await sign_in(other))
        await client.post(LOGOUT, headers=ORIGIN)
        assert (await copy.post(EVERYWHERE, headers=ORIGIN)).status_code == 401
        assert await status(other) == 200


async def test_a_paired_phone_keeps_the_age_of_the_browsers_sign_in(client, configured):  # noqa: F811
    assert signed_in(await sign_in(client))
    started = int(time.time()) - 20 * DAY
    set_session(client, configured, {**session_value(client), "started_at": started})
    minted = await client.post("/istota/api/mobile/pairings", headers=ORIGIN)
    assert minted.status_code == 201
    verifier, state = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    async with browser(configured) as phone:
        paired = await phone.post("/istota/auth/mobile/pair", json={
            "pairing": json.loads(minted.json()["payload"])["code"], "challenge": challenge, "state": state,
        })
        assert paired.status_code == 200, paired.text
        done = await phone.post("/istota/auth/mobile/exchange", data={
            "request_id": paired.json()["request_id"], "code": paired.json()["code"], "verifier": verifier,
        })
        assert done.status_code == 303
        assert session_value(phone)["started_at"] == started
        assert await status(phone) == 200


def test_a_push_registration_that_lost_to_the_sign_out_leaves_no_row(configured):  # noqa: F811
    path = configured._config.db_path
    web_auth.end_session(path, "alice", "over")
    body = {"token": "ab" * 32, "environment": "sandbox"}
    auth = {"method": "nextcloud", "epoch": 0}
    assert configured._push_device_register("alice", body, auth, "over", {}) is None
    assert configured._push_device_register("alice", body, auth, "live", {})["id"]


def test_bump_epoch_needs_a_known_user(db_path):
    with pytest.raises(ValueError, match="No such user"):
        web_auth.bump_epoch(db_path, "nobody")
    assert web_auth.get_retired_epoch(db_path, "nobody") == 0
    user_profiles.ensure_profile(db_path, "carol")
    assert web_auth.bump_epoch(db_path, "carol") == 1
    assert web_auth.bump_epoch(db_path, "carol") == web_auth.get_retired_epoch(db_path, "carol") == 2


def test_a_sign_out_is_kept_while_its_cookie_could_be_good(db_path):
    for name in ("old", "recent"):
        web_auth.end_session(db_path, "alice", name)
    web_auth.end_session(db_path, "alice", "recent")
    with db.get_db(db_path) as conn:
        for name, days in (("old", 37.5), ("recent", 36.5)):
            conn.execute("UPDATE web_auth_ended_sessions SET ended_at = ? WHERE session_id = ?",
                         (web_auth._timestamp(int(-days * DAY)), name))
    assert web_auth.prune_ended_sessions(db_path, 30 * DAY) == 1
    with db.get_db(db_path) as conn:
        assert [row[0] for row in conn.execute("SELECT session_id FROM web_auth_ended_sessions")] == ["recent"]
