"""Setting a user's sign-in address asks the acting admin to confirm who they are,
and a changed address is reported to the old one."""

# Shared pytest fixtures are intentionally rebound as test parameters.
# ruff: noqa: F811

import re

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import user_profiles
from istota.config import UserConfig
from istota.webui import auth as web_auth
from tests.support import web_sign_in as page
from tests.test_web_auth_routes import (  # noqa: F401 -- fixtures
    PASSWORD, _cheap_password_hash, client, configured, set_session, sign_in, signed_in,
)

ACTION = "admin_identity_change"
ORIGIN = {"Origin": "https://example.com"}
USERS = "/istota/api/admin/users"
STEP_UP = "/istota/api/settings/step-up"


@pytest.fixture
def mail(configured, monkeypatch):
    configured._config.email.enabled = True
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args) or True)
    return sent


@pytest.fixture
async def admin(client, configured):
    user_profiles.ensure_profile(configured._config.db_path, "bob", display_name="Bob")
    web_auth.upsert_identity(configured._config.db_path, "bob", "bob@example.com")
    assert signed_in(await sign_in(client))
    return client


def _identity(configured, user_id):
    return web_auth.get_identity(configured._config.db_path, user_id)


async def _put(client, user_id, **body):
    return await client.put(f"{USERS}/{user_id}/identity", json=body, headers=ORIGIN)


async def _proof(client, mail, action=ACTION):
    """A mailed code's proof; the mail it took is dropped from ``mail``."""
    started = await client.post(STEP_UP, json={"action": action, "method": "email"}, headers=ORIGIN)
    assert started.status_code == 200
    code = re.search(r"\b[0-9]{6}\b", mail.pop()[2])[0]
    return {"request_id": started.json()["request_id"], "code": code}


async def test_the_admins_password_confirms_it_where_mail_can_send(admin, configured, mail):
    proof = await page.step_up(admin, ACTION, PASSWORD)
    assert mail == []
    wrong = {**proof, "password": "not it"}
    assert (await _put(admin, "alice", email="new@example.com", step_up=wrong)).status_code == 403
    assert _identity(configured, "alice").email == "alice@example.com"
    assert (await _put(admin, "alice", email="new@example.com", step_up=proof)).status_code == 200
    assert _identity(configured, "alice").email == "new@example.com"
    assert [args[1] for args in mail] == ["alice@example.com"]


def test_the_action_is_an_admin_one_the_password_confirms(configured):
    assert ACTION in web_auth.STEP_UP_ACTIONS
    assert ACTION in configured._ADMIN_STEP_UP_ACTIONS
    assert ACTION in configured._PASSWORD_STEP_UP_ACTIONS
    assert ACTION in configured._STEP_UP_LABELS


@pytest.mark.parametrize("user_id", ["alice", "bob"])
async def test_an_unconfirmed_change_is_refused_and_changes_nothing(admin, configured, mail, user_id):
    before = _identity(configured, user_id)
    response = await _put(admin, user_id, email="new@example.com", invite=True, add_to_addresses=True)
    assert response.status_code == 403
    assert response.json()["reason"] == "dead"
    assert _identity(configured, user_id) == before
    assert user_profiles.get_profile(configured._config.db_path, user_id).email_addresses == []
    assert mail == []


async def test_an_unconfirmed_attach_is_refused(admin, configured, mail):
    user_profiles.ensure_profile(configured._config.db_path, "carol")
    assert (await _put(admin, "carol", email="carol@example.com", invite=True)).status_code == 403
    assert _identity(configured, "carol") is None
    assert mail == []


async def test_a_proof_for_another_action_does_not_confirm_it(admin, configured, mail):
    proof = await _proof(admin, mail, "admin_config_change")
    assert (await _put(admin, "bob", email="new@example.com", step_up=proof)).status_code == 403
    assert _identity(configured, "bob").email == "bob@example.com"


@pytest.mark.parametrize("user_id", ["alice", "bob"])
async def test_a_confirmed_change_mails_the_old_address(admin, configured, mail, user_id):
    configured._config.web.trusted_proxy_hops = 1
    proof = await _proof(admin, mail)
    response = await admin.put(
        f"{USERS}/{user_id}/identity", json={"email": "new@example.com", "invite": True, "step_up": proof},
        headers={**ORIGIN, "X-Forwarded-For": "2001:db8:1:1::7"})
    assert response.status_code == 200, response.text
    assert _identity(configured, user_id).email == "new@example.com"
    assert [args[1] for args in mail] == [f"{user_id}@example.com", "new@example.com"]
    notice = mail[0]
    assert "Alice" in notice[3] and "2001:db8:1:1::7" in notice[3]
    # The old mailbox may be somebody else's by now.
    assert "new@example.com" not in " ".join(notice[2:])


async def test_the_old_address_is_told_when_the_invitation_fails(admin, configured, monkeypatch):
    configured._config.email.enabled = True
    sent = []
    monkeypatch.setattr(configured.web_auth_mail, "send_auth_email", lambda *args: sent.append(args) and False)
    proof = await _proof(admin, sent)
    response = await _put(admin, "bob", email="new@example.com", invite=True, step_up=proof)
    assert response.status_code == 502
    assert [args[1] for args in sent] == ["bob@example.com", "new@example.com"]


async def test_an_unchanged_or_first_address_mails_no_notice(admin, configured, mail):
    user_profiles.ensure_profile(configured._config.db_path, "carol")
    for user_id in ("bob", "carol"):
        proof = await _proof(admin, mail)
        assert (await _put(admin, user_id, email=f"{user_id}@example.com", step_up=proof)).status_code == 200
    assert mail == []


async def test_a_mailed_code_confirms_it_and_names_the_user(admin, configured, mail):
    started = await admin.post(STEP_UP, json={"action": ACTION, "method": "email", "name": "bob"}, headers=ORIGIN)
    assert started.status_code == 200
    assert mail[0][1] == "alice@example.com"
    assert "sign-in address for bob" in mail[0][3]
    code = re.search(r"\b[0-9]{6}\b", mail[0][2])[0]
    response = await _put(admin, "bob", email="new@example.com",
                          step_up={"request_id": started.json()["request_id"], "code": code})
    assert response.status_code == 200


async def test_a_nextcloud_style_user_id_can_be_named(admin, mail):
    started = await admin.post(STEP_UP, json={"action": ACTION, "method": "email", "name": "Ann O'Neil@Home"},
                               headers=ORIGIN)
    assert started.status_code == 200
    assert "sign-in address for Ann O'Neil@Home" in mail[0][3]


@pytest.mark.parametrize("target", ["alice", "bob"])
async def test_an_admin_with_no_address_of_their_own_is_pointed_at_the_cli(client, configured, mail, target):
    path = configured._config.db_path
    user_profiles.ensure_profile(path, "bob")
    web_auth.delete_identity(path, "alice")
    set_session(client, configured, {
        "user": {"username": "alice", "display_name": "Alice"},
        "auth": {"method": "nextcloud", "epoch": web_auth.get_retired_epoch(path, "alice")}})
    response = await _put(client, target, email="new@example.com", invite=True)
    assert response.status_code == 403
    assert "istota auth add alice" in response.json()["detail"]
    assert _identity(configured, target) is None
    started = await client.post(STEP_UP, json={"action": ACTION}, headers=ORIGIN)
    assert started.status_code == 403 and "istota auth add alice" in started.json()["detail"]
    assert mail == []


@pytest.mark.parametrize("prepare", ["identity", "profile", "orphan"])
async def test_create_refuses_a_user_who_exists(admin, configured, mail, prepare):
    path = configured._config.db_path
    if prepare == "profile":
        web_auth.delete_identity(path, "bob")
    elif prepare == "orphan":
        from istota import db
        with db.get_db(path) as conn:
            conn.execute("DELETE FROM user_profiles WHERE user_id = 'bob'")
    before = _identity(configured, "bob")
    response = await admin.post(USERS, json={"user_id": "bob", "email": "new@example.com"}, headers=ORIGIN)
    assert response.status_code == 400
    assert "already exists" in response.json()["detail"]
    assert ("Remove their email login" in response.json()["detail"]) is (prepare == "orphan")
    assert _identity(configured, "bob") == before
    assert mail == []


@pytest.mark.parametrize("known_as", ["admin", "config"])
async def test_creating_a_name_that_already_carries_access_needs_confirming(admin, configured, mail, known_as):
    if known_as == "admin":
        configured._config.admin_users = {"alice", "carol"}
    else:
        configured._config.users["carol"] = UserConfig()
    body = {"user_id": "carol", "email": "carol@example.com"}
    refused = await admin.post(USERS, json=body, headers=ORIGIN)
    assert refused.status_code == 403 and refused.json()["reason"] == "dead"
    assert user_profiles.get_profile(configured._config.db_path, "carol") is None
    assert mail == []
    body["step_up"] = await _proof(admin, mail)
    assert (await admin.post(USERS, json=body, headers=ORIGIN)).status_code == 200
    assert _identity(configured, "carol").email == "carol@example.com"


async def test_a_refusal_that_needs_no_confirming_leaves_the_proof_unspent(admin, configured, mail):
    configured._config.admin_users = {"alice", "carol"}
    proof = await _proof(admin, mail)
    taken = await _put(admin, "bob", email="alice@example.com", step_up=proof)
    assert taken.status_code == 400 and "already a login for alice" in taken.json()["detail"]
    assert (await _put(admin, "nobody", email="new@example.com", step_up=proof)).status_code == 404
    held = await admin.post(USERS, json={"user_id": "carol", "email": "bob@example.com", "step_up": proof},
                            headers=ORIGIN)
    assert held.status_code == 400 and "already a login for bob" in held.json()["detail"]
    assert (await _put(admin, "bob", email="new@example.com", step_up=proof)).status_code == 200


async def test_creating_a_new_user_needs_no_confirming(admin, configured, mail):
    response = await admin.post(USERS, json={"user_id": "carol", "email": "carol@example.com"}, headers=ORIGIN)
    assert response.status_code == 200
    assert mail[0][1] == "carol@example.com"
