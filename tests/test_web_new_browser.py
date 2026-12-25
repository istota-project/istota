"""Sign-in results in the log, the notice for a new browser, and the code it can be asked for."""

import logging
import re

from httpx import ASGITransport, AsyncClient
import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db
from istota.webui import auth as web_auth, known_browser
from tests.support import web_sign_in as page
from tests.test_web_auth_routes import (  # noqa: F401 -- fixtures
    PASSWORD, _cheap_password_hash, client, configured, session_value, set_session, sign_in, signed_in,
)

# ruff: noqa: F811

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Version/18.0 Mobile/15E148 Safari/604.1"


def browser(mod, **headers):
    return AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com", headers=headers)


@pytest.fixture
def mail(configured, monkeypatch):
    configured._config.email.enabled = True
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args) or True)
    return sent


@pytest.fixture
def lines(caplog):
    caplog.set_level(logging.INFO, logger="istota.webui.app")

    def read():
        found = [r.getMessage() for r in caplog.records if r.getMessage().startswith("sign_in ")]
        caplog.clear()
        return found
    return read


def notices(mod):
    with db.get_db(mod._config.db_path) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT user_id, title, body FROM notifications WHERE dedup_key LIKE 'new-browser:%' ORDER BY id")]


async def test_each_password_result_leaves_one_line_that_quotes_nothing_typed(client, configured, lines):
    configured._config.web.trusted_proxy_hops = 1
    client.headers["X-Forwarded-For"] = "192.0.2.7"
    await sign_in(client, password="a wrong passphrase")
    assert lines() == ["sign_in method=password outcome=failed client=192.0.2.7 user=alice"]
    await sign_in(client, email="nobody@example.com")
    assert lines() == ["sign_in method=password outcome=failed client=192.0.2.7 user=-"]
    await sign_in(client)
    assert lines() == ["sign_in method=password outcome=ok client=192.0.2.7 user=alice"]
    configured._config.web.auth_throttle_max_email = 1
    async with browser(configured) as stranger:
        await sign_in(stranger, password="a wrong passphrase")
    assert lines() == ["sign_in method=password outcome=throttled client=- user=alice"]


async def test_each_code_link_and_nextcloud_result_leaves_one_line(client, configured, mail, lines):
    await page.request_code(client, "alice@example.com")
    code = re.search(r"\d{6}", mail[-1][2])[0]
    await page.enter_code(client, "000000" if code != "000000" else "111111")
    assert lines() == ["sign_in method=code outcome=failed client=- user=alice"]
    await page.enter_code(client, code)
    assert lines() == ["sign_in method=code outcome=ok client=- user=alice"]
    token = web_auth.issue_token(configured._config.db_path, "alice", "reset", 3600)
    await page.set_password(client, token, PASSWORD)
    assert lines() == ["sign_in method=link outcome=ok client=- user=alice"]
    await client.get("/istota/callback")
    assert lines() == ["sign_in method=nextcloud outcome=ok client=- user=alice"]
    web_auth.set_disabled(configured._config.db_path, "alice", True)
    await client.get("/istota/callback")
    assert lines() == ["sign_in method=nextcloud outcome=sign_in_failed client=- user=alice"]
    configured._oauth.nextcloud.authorize_access_token.return_value = {"user_id": "mallory-typed"}
    await client.get("/istota/callback")
    assert lines() == ["sign_in method=nextcloud outcome=user_not_configured client=- user=-"]


async def test_a_link_that_is_not_leaves_a_line_too(client, configured, lines):
    await page.set_password(client, "no-such-link", PASSWORD)
    assert lines() == ["sign_in method=link outcome=failed client=- user=-"]


async def test_a_new_browser_raises_one_notice_and_one_mail_and_a_known_one_none(client, configured, mail):
    assert signed_in(await sign_in(client))
    assert notices(configured) == [] and mail == []   # the first sign-in is no news
    async with browser(configured, **{"User-Agent": IPHONE}) as phone:
        assert signed_in(await sign_in(phone))
        [(user, title, body)] = notices(configured)
        assert user == "alice" and title == "New sign-in to your account"
        assert "Safari on iPhone" in body
        assert [m[1] for m in mail] == ["alice@example.com"]
        assert signed_in(await sign_in(phone))
    assert signed_in(await sign_in(client))
    assert len(notices(configured)) == 1 and len(mail) == 1


async def test_the_notice_never_quotes_the_user_agent(client, configured, mail):
    assert signed_in(await sign_in(client))
    async with browser(configured, **{"User-Agent": "Call 555-0100 to keep your account"}) as other:
        assert signed_in(await sign_in(other))
    assert "555-0100" not in notices(configured)[0][2] + "".join(mail[0][3:])


async def test_without_mail_the_notice_still_comes(client, configured):
    assert signed_in(await sign_in(client))
    async with browser(configured) as other:
        assert signed_in(await sign_in(other))
    assert len(notices(configured)) == 1


async def test_a_session_from_before_the_cookie_makes_its_browser_known(client, configured, mail):
    path = configured._config.db_path
    epoch = web_auth.get_identity(path, "alice").credential_epoch
    set_session(client, configured, {"user": {"username": "alice", "display_name": "Alice"},
                                     "auth": {"method": "email", "epoch": epoch}})
    first = await client.get("/istota/api/me")
    assert first.status_code == 200 and client.cookies.get(known_browser.COOKIE)
    again = await client.get("/istota/api/me")
    assert not any(known_browser.COOKIE in value for value in again.headers.get_list("set-cookie"))
    client.cookies.delete("istota_session")
    assert signed_in(await sign_in(client))
    assert notices(configured) == []
    async with browser(configured) as other:
        assert signed_in(await sign_in(other))
    assert len(notices(configured)) == 1


async def test_a_session_that_set_the_cookie_does_not_make_another_browser_known(client, configured):
    assert signed_in(await sign_in(client))
    async with browser(configured) as copy:
        copy.cookies.set("istota_session", client.cookies.get("istota_session"), domain="example.com", path="/istota/")
        assert (await copy.get("/istota/api/me")).status_code == 200
        assert not copy.cookies.get(known_browser.COOKIE)


async def test_a_password_link_in_a_known_browser_is_no_news_and_elsewhere_it_is(client, configured):
    path = configured._config.db_path
    assert signed_in(await sign_in(client))
    assert signed_in(await page.set_password(client, web_auth.issue_token(path, "alice", "reset", 3600), PASSWORD))
    assert notices(configured) == []
    async with browser(configured) as other:
        assert signed_in(await page.set_password(other, web_auth.issue_token(path, "alice", "reset", 3600), PASSWORD))
    assert len(notices(configured)) == 1


async def test_a_local_login_code_is_no_news(client, configured):
    path = configured._config.db_path
    assert signed_in(await sign_in(client))
    configured._config.web.auth = ["email", "local_code"]
    configured._config.site.hostname = "localhost:8080"
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://localhost:8080") as app:
        token = web_auth.issue_token(path, "alice", "local_login", 60)
        assert signed_in(await page.local_sign_in(app, token, page_origin="http://localhost:8080"))
    assert notices(configured) == []


# -- a code after the password in a new browser


@pytest.fixture
def asks_for_code(configured, mail):
    configured._config.web.auth_new_browser_code = True
    return mail


def last_code(mail):
    return re.search(r"\d{6}", mail[-1][2])[0]


async def test_a_new_browser_finishes_with_the_mailed_code(client, configured, asks_for_code, lines):
    answer = await sign_in(client)
    assert (answer.status_code, answer.json()["state"]) == (200, "code_required")
    assert (await client.get("/istota/api/me")).status_code == 401
    assert client.cookies.get(known_browser.COOKIE) is None
    assert web_auth.get_identity(configured._config.db_path, "alice").last_login_at is None
    assert lines() == ["sign_in method=password outcome=code_required client=- user=alice"]
    assert signed_in(await page.enter_code(client, last_code(asks_for_code)))
    # Known now: the password alone.
    client.cookies.delete("istota_session")
    assert signed_in(await sign_in(client))


async def test_a_wrong_password_asks_for_no_code(client, configured, asks_for_code):
    assert (await sign_in(client, password="wrong")).json()["state"] == "failed"
    assert asks_for_code == []


async def test_the_code_is_out_of_a_strangers_reach(client, configured, asks_for_code):
    """Spent shared mail and code budgets do not stop who gave the right password."""
    with db.get_db(configured._config.db_path) as conn:
        for kind, count in (("mail_link", 3), ("sign_in_code", web_auth.SIGN_IN_CODE_DAILY_FAILURES)):
            conn.executemany("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, 'alice@example.com', ?)",
                             [(kind, web_auth._timestamp())] * count)
    await sign_in(client)
    assert signed_in(await page.enter_code(client, last_code(asks_for_code)))


async def test_asking_again_keeps_the_budget_the_password_opened(client, configured, asks_for_code):
    await sign_in(client)
    code = last_code(asks_for_code)
    with db.get_db(configured._config.db_path) as conn:
        for kind, count in (("mail_link", 3), ("sign_in_code", web_auth.SIGN_IN_CODE_DAILY_FAILURES)):
            conn.executemany("INSERT INTO web_auth_attempts (kind, key, at) VALUES (?, 'alice@example.com', ?)",
                             [(kind, web_auth._timestamp())] * count)
    await page.request_code(client, "alice@example.com")
    assert len(asks_for_code) == 2 and last_code(asks_for_code) != code
    assert signed_in(await page.enter_code(client, last_code(asks_for_code)))


async def test_without_mail_the_password_is_enough(client, configured):
    configured._config.web.auth_new_browser_code = True
    assert signed_in(await sign_in(client))


async def test_the_operator_prints_the_code_when_mail_does_not_deliver(client, configured, monkeypatch):
    configured._config.web.auth_new_browser_code = True
    configured._config.email.enabled = True
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: False)
    assert (await sign_in(client)).json()["state"] == "code_required"
    code = web_auth.mint_sign_in_code(configured._config.db_path, "alice").code
    assert signed_in(await page.enter_code(client, code))


async def test_it_is_off_by_default(client, configured, mail):
    assert configured._config.web.auth_new_browser_code is False
    assert signed_in(await sign_in(client))


# -- common passwords


@pytest.mark.parametrize("password", ["password1234", "Password1234", "QWERTYUIOP123", "123456789012"])
async def test_a_common_password_is_refused_by_the_link_and_in_settings(client, configured, password):
    path = configured._config.db_path
    token = web_auth.issue_token(path, "alice", "reset", 3600)
    answer = await page.set_password(client, token, password)
    assert answer.json()["state"] == "weak" and "common" in answer.json()["message"]
    assert signed_in(await sign_in(client))
    refused = await client.post("/istota/api/account/password", headers={"Origin": "https://example.com"},
                                json={"current_password": PASSWORD, "new_password": password})
    assert refused.status_code == 400 and "common" in refused.json()["detail"]


def test_the_list_holds_only_what_the_length_rule_lets_through():
    from istota.webui.common_passwords import COMMON_PASSWORDS

    assert all(len(p) >= 8 and p == p.casefold() for p in COMMON_PASSWORDS)
    assert len(COMMON_PASSWORDS) > 300
