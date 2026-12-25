"""Step-up through the web routes: an emailed code where the install can mail,
the account password where it cannot."""

import re

# Shared pytest fixtures are intentionally rebound as test parameters.
# ruff: noqa: F811

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db
from istota.webui import auth as web_auth
from tests.test_web_auth_routes import (  # noqa: F401 -- fixtures
    PASSWORD, _cheap_password_hash, client, configured, session_value, sign_in, signed_in,
)

ORIGIN = {"Origin": "https://example.com"}
STEP_UP = "/istota/api/settings/step-up"
RECOVERY = "/istota/api/settings/credentials/generated_acme/recovery"


@pytest.fixture
def mail(configured, monkeypatch):
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args))
    return sent


@pytest.fixture
def recovery(configured, monkeypatch):
    from istota.credentials import generated

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    with db.get_db(configured._config.db_path) as conn:
        generated.create(conn, "alice", name="generated_acme", username="alice@example.com",
                         password="fixture-password", url="https://acme.example")
        generated.set_recovery(conn, "alice", "generated_acme", "fixture-rc-1111-aaaa")


async def _start(client, method=None, action="recovery_reveal"):
    payload = {"action": action}
    if method:
        payload["method"] = method
    response = await client.post(STEP_UP, json=payload, headers=ORIGIN)
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_method_is_email_where_the_install_can_mail(client, configured, mail):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client, "email")
    assert body["method"] == "email"
    assert body["email_hint"] == "a•••@example.com"
    assert len(mail) == 1


async def test_the_method_is_password_without_mail_and_no_mail_is_attempted(client, configured, mail, monkeypatch):
    calls = []
    monkeypatch.setattr(configured, "_send_step_up", lambda *args: calls.append(args))
    assert signed_in(await sign_in(client))
    body = await _start(client)
    assert body["method"] == "password"
    assert body["methods"] == ["password"]
    assert set(body) == {"method", "methods", "request_id", "expires_at"}
    assert mail == [] and calls == []


async def test_an_admin_action_offers_the_password_first_and_mails_nothing(client, configured, mail):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client, action="admin_cron_delete")
    assert body["method"] == "password"
    assert body["methods"] == ["password", "email"]
    assert body["email_hint"] == "a•••@example.com"
    assert mail == []
    body = await _start(client, "email", action="admin_cron_delete")
    assert body["method"] == "email" and len(mail) == 1


@pytest.mark.parametrize("action", sorted(web_auth.MAILED_CODE_ADMIN_ACTIONS))
async def test_the_actions_that_hand_over_the_installation_take_only_the_code(client, configured, mail, action):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client, action=action)
    assert body["method"] == "email" and body["methods"] == ["email"]
    assert body["server_command"] == "istota auth step-up-code alice"
    assert len(mail) == 1
    refused = await client.post(STEP_UP, json={"action": action, "method": "password"}, headers=ORIGIN)
    assert refused.status_code == 400
    configured._config.email.enabled = False
    assert (await _start(client, action=action))["methods"] == ["password"]


async def test_the_operator_prints_the_code_of_a_waiting_admin_action(client, configured, monkeypatch):
    configured._config.email.enabled = True
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: False)
    path = configured._config.db_path
    assert signed_in(await sign_in(client))
    with pytest.raises(ValueError, match="start it in the web app"):
        web_auth.mint_step_up_code(path, "alice")
    # A vault action's code is only ever mailed.
    await _start(client, action="export")
    with pytest.raises(ValueError, match="start it in the web app"):
        web_auth.mint_step_up_code(path, "alice")
    body = await _start(client, action="admin_config_backup")
    with db.get_db(path) as conn:
        conn.executemany("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('step_up_code', ?, ?)",
                         [("alice@example.com", web_auth._timestamp())] * web_auth.SIGN_IN_CODE_DAILY_FAILURES)
        session = conn.execute("SELECT session_hash FROM web_auth_step_ups WHERE request_id=?",
                               (body["request_id"],)).fetchone()[0]
    action, minted = web_auth.mint_step_up_code(path, "alice")
    assert action == "admin_config_backup"
    key = session_value(client)["session_id"]
    assert web_auth._digest(key) == session
    assert web_auth.redeem_step_up(path, body["request_id"], "alice", action, "another-session", minted.code) == "dead"
    assert web_auth.redeem_step_up(path, body["request_id"], "alice", action, key, minted.code) == "ok"


@pytest.mark.parametrize("action", ["export", "recovery_reveal", "backup_recipient",
                                    "history_restore", "history_purge"])
async def test_a_credential_action_needs_the_mailed_code_wherever_mail_can_send(
    client, configured, mail, action,
):
    """The mailbox is the second factor for the vault: a phished password must
    not be enough to export or reveal (credentials-single-store's decision)."""
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client, action=action)
    assert body["method"] == "email" and body["methods"] == ["email"]
    assert len(mail) == 1
    refused = await client.post(STEP_UP, json={"action": action, "method": "password"}, headers=ORIGIN)
    assert refused.status_code == 400


async def test_a_password_does_not_reveal_recovery_codes_where_mail_can_send(client, configured, mail, recovery):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client)
    refused = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                headers=ORIGIN)
    assert refused.status_code == 403
    assert refused.json()["field"] == "code"
    assert "fixture-rc" not in refused.text
    code = re.search(r"[0-9]{6}", mail[-1][2])[0]
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "code": code}},
                                 headers=ORIGIN)
    assert response.status_code == 200, response.text


async def test_an_email_only_account_is_mailed_a_code_at_once(client, configured, mail):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET password_hash='' WHERE user_id='alice'")
    body = await _start(client)
    assert body["method"] == "email" and body["methods"] == ["email"]
    assert len(mail) == 1


async def test_a_method_the_account_lacks_is_refused(client, configured, mail):
    assert signed_in(await sign_in(client))
    response = await client.post(STEP_UP, json={"action": "recovery_reveal", "method": "email"}, headers=ORIGIN)
    assert response.status_code == 400
    assert mail == []


async def test_a_spent_public_mail_budget_does_not_block_a_confirmation_code(client, configured, mail):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    with db.get_db(configured._config.db_path) as conn:
        for _ in range(configured._config.web.auth_mail_link_max_email):
            conn.execute("INSERT INTO web_auth_attempts (kind, key, at) VALUES ('mail_link', ?, ?)",
                         ("alice@example.com", web_auth._timestamp()))
    await _start(client, "email")
    assert len(mail) == 1


async def test_a_spent_code_budget_is_said_and_mails_nothing(client, configured, mail):
    configured._config.email.enabled = True
    configured._config.web.auth_step_up_mail_max = 1
    assert signed_in(await sign_in(client))
    await _start(client, "email")
    response = await client.post(STEP_UP, json={"action": "recovery_reveal", "method": "email"}, headers=ORIGIN)
    assert response.status_code == 429
    assert response.json()["reason"] == "mail_budget"
    assert "Try again" in response.json()["detail"]
    assert response.json()["retry_after"] > 0
    assert len(mail) == 1


async def test_a_right_password_reveals_and_a_wrong_one_is_refused(client, configured, mail, recovery, caplog):
    assert signed_in(await sign_in(client))
    body = await _start(client)
    wrong = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": "not it"}},
                              headers=ORIGIN)
    assert wrong.status_code == 403
    assert wrong.json()["field"] == "password"
    assert wrong.json()["reason"] == "bad"
    assert "not it" not in wrong.text + caplog.text
    right = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                              headers=ORIGIN)
    assert right.status_code == 200, right.text
    assert right.json()["codes"] == ["fixture-rc-1111-aaaa"]
    assert PASSWORD not in caplog.text


async def test_a_code_is_not_accepted_on_a_password_request(client, configured, recovery):
    assert signed_in(await sign_in(client))
    body = await _start(client)
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_auth_step_ups SET code_hash=?",
                     (web_auth._code_digest(body["request_id"], "123456"),))
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "code": "123456"}},
                                 headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["field"] == "password"
    assert "fixture-rc" not in response.text


async def test_a_password_is_not_accepted_on_an_email_request(client, configured, mail, recovery):
    configured._config.email.enabled = True
    assert signed_in(await sign_in(client))
    body = await _start(client, "email")
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                 headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["reason"] == "dead"
    code = re.search(r"[0-9]{6}", mail[-1][2])[0]
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "code": code}},
                                 headers=ORIGIN)
    assert response.status_code == 200, response.text


async def test_wrong_passwords_are_throttled_with_the_login_form(client, configured, recovery):
    configured._config.web.auth_throttle_max_email = 2
    assert signed_in(await sign_in(client))
    body = await _start(client)
    reasons = []
    for _ in range(3):
        response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": "not it"}},
                                     headers=ORIGIN)
        reasons.append(response.json()["reason"])
    assert reasons == ["bad", "bad", "throttled"]
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                 headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["reason"] == "throttled"


async def test_another_sessions_request_is_refused(client, configured, recovery):
    from httpx import ASGITransport, AsyncClient

    assert signed_in(await sign_in(client))
    body = await _start(client)
    async with AsyncClient(transport=ASGITransport(app=configured.app), base_url="https://example.com") as other:
        assert signed_in(await sign_in(other))
        response = await other.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                    headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["reason"] == "dead"
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                 headers=ORIGIN)
    assert response.status_code == 200, response.text


async def test_an_expired_request_is_refused(client, configured, recovery):
    assert signed_in(await sign_in(client))
    body = await _start(client)
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_auth_step_ups SET expires_at=datetime('now', '-1 second')")
    response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                 headers=ORIGIN)
    assert response.status_code == 403
    assert response.json()["reason"] == "dead"


async def test_no_password_and_no_mail_is_unavailable_with_a_way_out(client, configured, mail, recovery):
    assert signed_in(await sign_in(client))
    # As after signing in with an emailed code: no password, same session.
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET password_hash='' WHERE user_id='alice'")
    response = await client.post(STEP_UP, json={"action": "recovery_reveal"}, headers=ORIGIN)
    assert response.status_code == 403
    assert "password" in response.json()["detail"] and "mail" in response.json()["detail"]
    refused = await client.post(RECOVERY, json={"step_up": {"request_id": "x", "password": "x"}}, headers=ORIGIN)
    assert refused.status_code == 403
    assert refused.json()["reason"] == "unavailable"
    assert "mail" in refused.json()["detail"]
    assert mail == []


async def test_correct_passwords_leave_the_sign_in_budget_alone(client, configured, recovery):
    configured._config.web.auth_throttle_max_email = 3
    assert signed_in(await sign_in(client))
    for _ in range(12):
        body = await _start(client)
        response = await client.post(RECOVERY, json={"step_up": {"request_id": body["request_id"], "password": PASSWORD}},
                                     headers=ORIGIN)
        assert response.status_code == 200, response.text
    assert signed_in(await sign_in(client))


async def test_a_live_password_request_is_handed_back(client, configured):
    assert signed_in(await sign_in(client))
    first, second = await _start(client), await _start(client)
    assert first == second
    with db.get_db(configured._config.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM web_auth_step_ups").fetchone()[0] == 1


@pytest.mark.parametrize("email_sign_in", [True, False])
async def test_the_unavailable_advice_matches_the_sign_in_methods(client, configured, email_sign_in):
    if email_sign_in:
        assert signed_in(await sign_in(client))
    else:
        configured._config.web.auth = ["nextcloud"]
        assert (await client.get("/istota/callback", follow_redirects=False)).status_code == 302
    with db.get_db(configured._config.db_path) as conn:
        conn.execute("UPDATE web_auth_identities SET password_hash='' WHERE user_id='alice'")
    detail = (await client.post(STEP_UP, json={"action": "recovery_reveal"}, headers=ORIGIN)).json()["detail"]
    refused = (await client.post(RECOVERY, json={"step_up": {"request_id": "x", "password": "x"}},
                                 headers=ORIGIN)).json()["detail"]
    assert detail == refused
    if email_sign_in:
        assert "istota auth reset alice --print-link" in detail
    else:
        assert "auth reset" not in detail
        assert "email sign-in" in detail and "mail" in detail


class TestTheBrowserConsoleAction:
    """`admin_browser_console` must be in every registry that names an action:
    a missing one is a 400 at the start, or a mailed code silently never sent."""

    ACTION = "admin_browser_console"

    def test_it_is_registered_as_an_admin_action(self, configured):
        assert self.ACTION in web_auth.STEP_UP_ACTIONS
        assert self.ACTION in configured._ADMIN_STEP_UP_ACTIONS
        assert configured._STEP_UP_LABELS[self.ACTION] == "open a user's browser console"

    async def test_a_password_request_opens_and_its_password_redeems(self, client, configured, mail):
        """Without mail, the password is what confirms it."""
        assert signed_in(await sign_in(client))
        body = await _start(client, action=self.ACTION)
        assert body["method"] == "password"
        assert body["methods"] == ["password"]
        assert mail == []
        reason = web_auth.redeem_password_step_up(
            configured._config.db_path, web_auth.policy_from_config(configured._config), body["request_id"],
            "alice", self.ACTION, session_value(client)["session_id"], PASSWORD, ip=None)
        assert reason == "ok"

    async def test_a_mailed_code_names_the_action_and_redeems(self, client, configured, mail):
        configured._config.email.enabled = True
        assert signed_in(await sign_in(client))
        body = await _start(client, "email", action=self.ACTION)
        assert body["method"] == "email"
        assert len(mail) == 1
        _config, address, subject, text, _html = mail[-1]
        assert address == "alice@example.com"
        assert "open a user's browser console" in text
        code = re.search(r"[0-9]{6}", subject)[0]
        reason = web_auth.redeem_step_up(configured._config.db_path, body["request_id"], "alice", self.ACTION,
                                         session_value(client)["session_id"], code)
        assert reason == "ok"
