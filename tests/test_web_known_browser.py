"""A browser that signed in before has sign-in budgets of its own (`webui.known_browser`)."""

import re

from httpx import ASGITransport, AsyncClient
import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import user_profiles
from istota.webui import auth as web_auth, known_browser
from tests.support import web_sign_in as page
from tests.test_web_auth_routes import (  # noqa: F401 -- fixtures
    PASSWORD, _cheap_password_hash, client, configured, session_value, sign_in, signed_in,
)

# ruff: noqa: F811

ORIGIN = {"Origin": "https://example.com"}
ME = "/istota/api/me"


def browser(mod):
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com")


def known(client):
    return client.cookies.get(known_browser.COOKIE)


def copy_known(source, target):
    target.cookies.set(known_browser.COOKIE, known(source), domain="example.com", path="/istota/")


def forget_session(client):
    client.cookies.delete("istota_session")


async def spend_passwords(client, mod):
    for _ in range(mod._config.web.auth_throttle_max_email):
        assert not signed_in(await sign_in(client, password="wrong"))


@pytest.fixture
def mail(configured, monkeypatch):
    configured._config.email.enabled = True
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args) or True)
    return sent


async def test_a_known_browser_signs_in_after_a_stranger_spent_the_password_budget(client, configured):
    assert signed_in(await sign_in(client))
    forget_session(client)
    async with browser(configured) as stranger, browser(configured) as fresh:
        await spend_passwords(stranger, configured)
        # The eleventh try from a browser with no cookie, with the right password.
        assert not signed_in(await sign_in(fresh))
    assert signed_in(await sign_in(client))


async def test_a_known_browser_is_not_counted_against_a_shared_network_address(client, configured):
    configured._config.web.trusted_proxy_hops = 1
    configured._config.web.auth_throttle_max_ip = 3
    client.headers["X-Forwarded-For"] = "192.0.2.7"
    assert signed_in(await sign_in(client))
    forget_session(client)
    async with browser(configured) as stranger:
        stranger.headers["X-Forwarded-For"] = "192.0.2.7"
        for n in range(3):
            await sign_in(stranger, email=f"nobody{n}@example.com", password="wrong")
        assert not signed_in(await sign_in(stranger))
    assert signed_in(await sign_in(client))


async def test_its_own_budget_is_bounded_and_copies_of_the_cookie_share_it(client, configured):
    assert signed_in(await sign_in(client))
    async with browser(configured) as copy, browser(configured) as second:
        assert signed_in(await sign_in(second))
        copy_known(client, copy)
        maximum = configured._config.web.auth_throttle_max_email
        for n in range(maximum):
            await sign_in([client, copy, second][n % 3], password="wrong")
        for each in (client, copy, second):
            assert not signed_in(await sign_in(each))
    with web_auth.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_attempts WHERE kind = 'email:known_browser'"
                            ).fetchone()[0] == maximum


async def test_the_cookie_signs_nobody_in(client, configured):
    assert signed_in(await sign_in(client))
    async with browser(configured) as copy:
        copy_known(client, copy)
        assert (await copy.get(ME)).status_code == 401
        copy.cookies.set("istota_session", known(client), domain="example.com", path="/istota/")
        assert (await copy.get(ME)).status_code == 401
        assert not signed_in(await sign_in(copy, password="wrong"))


async def test_a_session_cookie_is_no_known_browser(client, configured):
    assert signed_in(await sign_in(client))
    assert known_browser.entries({known_browser.COOKIE: client.cookies.get("istota_session")},
                                 configured._session_secret) == {}


async def test_the_cookie_is_out_of_a_scripts_reach_and_survives_logout(client, configured):
    response = await sign_in(client)
    [header] = [v for v in response.headers.get_list("set-cookie") if v.startswith(known_browser.COOKIE)]
    for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/istota/", "Max-Age=34560000"):
        assert attribute in header
    await client.post("/istota/logout", headers=ORIGIN)
    assert known(client)


@pytest.mark.parametrize("revoke", [
    lambda path: web_auth.sign_out_everywhere(path, "alice"),
    lambda path: web_auth.set_password(path, "alice", PASSWORD),
])
async def test_a_new_credential_epoch_ends_it(client, configured, revoke):
    assert signed_in(await sign_in(client))
    revoke(configured._config.db_path)
    async with browser(configured) as stranger:
        await spend_passwords(stranger, configured)
    assert not signed_in(await sign_in(client))


async def test_changing_the_password_keeps_that_browser_known_and_no_other(client, configured):
    assert signed_in(await sign_in(client))
    async with browser(configured) as other:
        assert signed_in(await sign_in(other))
        answer = await client.post("/istota/api/account/password", headers=ORIGIN,
                                   json={"current_password": PASSWORD, "new_password": "another long passphrase"})
        assert answer.status_code == 200, answer.text
        async with browser(configured) as stranger:
            await spend_passwords(stranger, configured)
        assert not signed_in(await sign_in(other, password="another long passphrase"))
    assert signed_in(await sign_in(client, password="another long passphrase"))


async def test_the_cookie_of_one_user_opens_no_budget_for_another(client, configured):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "bob", display_name="Bob")
    web_auth.upsert_identity(path, "bob", "bob@example.com")
    web_auth.set_password(path, "bob", PASSWORD)
    assert signed_in(await sign_in(client))
    async with browser(configured) as stranger:
        for _ in range(10):
            await sign_in(stranger, email="bob@example.com", password="wrong")
    assert not signed_in(await sign_in(client, email="bob@example.com"))


async def test_people_who_share_a_browser_both_stay_known(client, configured):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "bob", display_name="Bob")
    web_auth.upsert_identity(path, "bob", "bob@example.com")
    web_auth.set_password(path, "bob", PASSWORD)
    assert signed_in(await sign_in(client))
    assert signed_in(await sign_in(client, email="bob@example.com"))
    assert set(known_browser.entries(client.cookies, configured._session_secret)) == {"alice", "bob"}


async def test_a_code_reaches_and_works_in_a_known_browser_past_the_strangers_limits(client, configured, mail):
    assert signed_in(await sign_in(client))
    forget_session(client)
    path = configured._config.db_path
    async with browser(configured) as stranger:
        for _ in range(configured._config.web.auth_mail_link_max_email + 1):
            await page.request_code(stranger, "alice@example.com")
        assert len(mail) == configured._config.web.auth_mail_link_max_email
    with web_auth.get_db(path) as conn:
        conn.executemany("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('sign_in_code', ?, ?)",
                         [("alice@example.com", web_auth._timestamp())] * web_auth.SIGN_IN_CODE_DAILY_FAILURES)
    await page.request_code(client, "alice@example.com")
    code = re.search(r"\d{6}", mail[-1][2])[0]
    assert len(mail) == configured._config.web.auth_mail_link_max_email + 1
    assert signed_in(await page.enter_code(client, code))


async def test_a_known_browsers_wrong_codes_are_capped_too(configured, client, mail):
    assert signed_in(await sign_in(client))
    path = configured._config.db_path
    with web_auth.get_db(path) as conn:
        conn.executemany("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('sign_in_code:known_browser', ?, ?)",
                         [("alice", web_auth._timestamp())] * web_auth.SIGN_IN_CODE_DAILY_FAILURES)
    await page.request_code(client, "alice@example.com")
    code = re.search(r"\d{6}", mail[-1][2])[0]
    assert (await page.enter_code(client, code)).json()["state"] == "dead"
    # The operator's code clears that count with the shared one.
    await page.request_code(client, "alice@example.com")
    assert signed_in(await page.enter_code(client, web_auth.mint_sign_in_code(path, "alice").code))


async def test_a_reset_link_reaches_a_known_browser_past_the_strangers_limit(client, configured, mail):
    assert signed_in(await sign_in(client))
    async with browser(configured) as stranger:
        for _ in range(5):
            await page.request_reset(stranger, "alice@example.com")
    spent = len(mail)
    assert spent == configured._config.web.auth_mail_link_max_email
    await page.request_reset(client, "alice@example.com")
    assert len(mail) == spent + 1


@pytest.mark.parametrize("value", ["", "x", "a.b.c", "x" * 5000])
def test_a_cookie_that_is_not_ours_names_nobody(value):
    assert known_browser.entries({known_browser.COOKIE: value}, "secret") == {}
