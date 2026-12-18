"""A credential secret link: its signed-out page and its JSON calls.

`GET /istota/secret?token=` answers a live credential link with the page's
prerendered document (`web/src/routes/(public)/secret`), which asks
`GET /istota/public/api/secret-link` what the link is and then
`GET /istota/public/api/credential-link` what to show. Neither GET writes
anything, so a link preview cannot spend a link. The POST stores the
credential, grants it to the asking conversation and spends the link in one
transaction, then leaves a notice for the daemon to deliver. The value is
never echoed back, never logged and never put in an exception.
"""
import asyncio
import json
import logging
import re
from collections import OrderedDict
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db, user_profiles
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.credentials import local
from istota.credentials import names as secrets_vault
from istota.credentials import store as secrets_store
from istota.credentials.broker import bindings, grants
from istota.notifications import store as notification_store
from istota.webui import auth as web_auth
from istota.webui import secret_links

PASSWORD = "a long example passphrase"
VALUE = "correct-horse-battery-staple-1729"
USERNAME = "alice-at-acme"

LINK = "/istota/public/api/secret-link"
VIEW = "/istota/public/api/credential-link"
ORIGIN = {"Origin": "https://example.com"}
SHELL = '<!doctype html><html><head><script src="./_app/start.js"></script></head></html>'


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    monkeypatch.setattr(web_auth, "_N", 1024)
    monkeypatch.setattr(web_auth, "DUMMY_HASH", web_auth.hash_password("unused"))


@pytest.fixture
def configured(db_path, monkeypatch):
    from istota.webui import app as mod

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(db_path=db_path, bot_name="Ada", site=SiteConfig(hostname="example.com"),
                    web=WebConfig(auth=["email"]),
                    users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob")})
    config.security.allow_unsandboxed_multi_user_vaults = True
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(mod, "_login_ingress", OrderedDict())
    monkeypatch.setattr(mod, "_oauth", MagicMock())
    for user_id, name in (("alice", "Alice"), ("bob", "Bob")):
        user_profiles.ensure_profile(db_path, user_id, display_name=name)
        web_auth.upsert_identity(db_path, user_id, f"{user_id}@example.com")
        web_auth.set_password(db_path, user_id, PASSWORD)
    return mod


@pytest.fixture
async def client(configured):
    async with AsyncClient(transport=ASGITransport(app=configured.app),
                           base_url="https://example.com") as client:
        yield client


@pytest.fixture
def built(configured, tmp_path, monkeypatch):
    static = tmp_path / "build"
    static.mkdir()
    (static / "secret.html").write_text(SHELL)
    monkeypatch.setattr(configured, "_STATIC_DIR", static)
    return static


def _task(config, user_id="alice"):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, user_id, "general").token
        task_id = db.create_task(conn, user_id=user_id, source_type="web",
                                 prompt="here is my password", conversation_token=room)
    return task_id, room


def _issue(config, *, user_id="alice", name="acme", url="https://acme.example", username=True,
           intent="credential", clean=None):
    task_id, room = _task(config, user_id)
    params = {"name": name, "url": url, "username": username} if intent == "credential" else {}
    if clean is not None:
        params["clean"] = clean
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        token, link = secret_links.issue(conn, user_id=user_id, intent=intent, params=params,
                                         task_id=task_id, room_token=room, ttl_seconds=900)
    return token, link


def _link_row(config, link_id):
    with db.get_db(config.db_path) as conn:
        return dict(conn.execute("SELECT * FROM secret_links WHERE id=?", (link_id,)).fetchone())


def _notices(config, user_id="alice"):
    with db.get_db(config.db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM notifications WHERE user_id=? ORDER BY id", (user_id,))]


def _handoffs(config):
    with db.get_db(config.db_path) as conn:
        return conn.execute("SELECT count(*) FROM shared_kv WHERE namespace=?",
                            (notification_store.HANDOFF_NAMESPACE,)).fetchone()[0]


def _snapshot(config):
    with db.get_db(config.db_path) as conn:
        return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("secret_links", "notifications", "secrets", "shared_kv")}


def _stored(config, user_id, key):
    return secrets_store.get_secret(config.db_path, user_id, secrets_vault.VAULT_ENTRY_SERVICE, key)


def _assert_public_headers(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
    assert response.headers["x-robots-tag"] == "noindex"


async def _view(client, token):
    return await client.get(VIEW, params={"token": token})


async def _post(client, token, *, action="save", value=VALUE, username=USERNAME, csrf=None):
    """What the page sends: every field, the origin, and the CSRF token its view handed out."""
    if csrf is None:
        csrf = (await _view(client, token)).json()["csrf"]
    body = {"token": token, "action": action,
            "value": value if action == "save" else "",
            "username": username if action == "save" else ""}
    return await client.post(VIEW, json=body, headers={**ORIGIN, "X-CSRF-Token": csrf})


async def _sign_in(client, email):
    page = await client.get("/istota/login")
    form = re.search(r'<form[^>]*action="/istota/login/email"[^>]*>(.*?)</form>', page.text, re.S)
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', form[1])[1]
    answer = await client.post("/istota/login/email",
                               data={"email": email, "password": PASSWORD, "csrf_token": csrf})
    assert answer.status_code == 302


class TestTheLinkAddress:
    """`/istota/secret?token=` answers a live credential link with the page's own document."""

    async def test_a_credential_link_gets_the_page_and_nothing_is_written(self, client, configured, built):
        token, _ = _issue(configured._config)
        before = _snapshot(configured._config)
        response = await client.get("/istota/secret", params={"token": token})
        assert response.status_code == 200 and response.text == SHELL
        assert response.headers["content-type"].startswith("text/html")
        # no-referrer keeps the token out of the Referer of every chunk the
        # page loads from /istota/, whose nginx location logs.
        _assert_public_headers(response)
        assert _snapshot(configured._config) == before

    async def test_the_lookup_names_the_intent_and_writes_nothing(self, client, configured):
        token, _ = _issue(configured._config)
        before = _snapshot(configured._config)
        answer = await client.get(LINK, params={"token": token})
        assert answer.status_code == 200
        body = answer.json()
        assert body["state"] == "live" and body["intent"] == "credential"
        assert body["bot_name"] == "Ada" and "csrf" in body and "mark" in body
        assert token not in answer.text
        _assert_public_headers(answer)
        assert _snapshot(configured._config) == before

    @pytest.mark.parametrize("token", ["", "unknown-token"])
    async def test_the_lookup_answers_an_unknown_token_dead(self, client, configured, token):
        answer = await client.get(LINK, params={"token": token})
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        _assert_public_headers(answer)

    async def test_a_google_link_is_this_page_too_but_not_this_view(self, client, configured, built):
        # The Google intent's own cases are in tests/test_admin_google_connection.py.
        token, _ = _issue(configured._config, intent="google_connect")
        page = await client.get("/istota/secret", params={"token": token})
        assert page.status_code == 200 and page.text == SHELL
        lookup = (await client.get(LINK, params={"token": token})).json()
        assert lookup["state"] == "live" and lookup["intent"] == "google_connect"
        assert (await _view(client, token)).json()["state"] == "dead"

    async def test_the_address_takes_no_form_post(self, client, configured):
        token, link = _issue(configured._config)
        answer = await client.post("/istota/secret", data={
            "token": token, "csrf_token": "x", "action": "save", "value": VALUE})
        assert answer.status_code == 405 and VALUE not in answer.text
        assert _link_row(configured._config, link.id)["failures"] == 0
        assert not _is_local(configured._config)


class TestTheView:
    async def test_it_names_what_is_stored_and_writes_nothing(self, client, configured):
        token, link = _issue(configured._config)
        before = _snapshot(configured._config)
        for _ in range(3):
            view = await _view(client, token)
            assert view.status_code == 200
        assert _snapshot(configured._config) == before
        assert _notices(configured._config) == []
        body = view.json()
        assert body["state"] == "pending" and body["bot_name"] == "Ada" and body["csrf"]
        assert body["credential"] == {
            "name": "acme", "hosts": ["acme.example"], "existing": False,
            "asks_username": True, "username_set": False, "display_name": "Alice",
        }
        assert "UTC" in body["expires"]
        assert body["caution"] is not None
        assert token not in view.text
        _assert_public_headers(view)

    async def test_no_username_field_unless_asked(self, client, configured):
        token, _ = _issue(configured._config, username=False)
        assert (await _view(client, token)).json()["credential"]["asks_username"] is False

    async def test_the_expiry_is_in_the_users_zone(self, client, configured):
        user_profiles.update_profile(configured._config.db_path, "alice", timezone="Pacific/Kiritimati")
        token, link = _issue(configured._config)
        expires = (await _view(client, token)).json()["expires"]
        when = secret_links.local_clock(configured._config, "alice", secret_links.expiry(link.expires_at))
        assert "UTC" not in when and expires == when

    async def test_a_dead_view_carries_the_same_headers(self, client, configured):
        answer = await _view(client, "nope")
        assert answer.status_code == 400 and answer.json()["state"] == "dead"
        _assert_public_headers(answer)

    async def test_an_existing_name_shows_the_host_it_is_bound_to(self, client, configured):
        config = configured._config
        with db.get_db(config.db_path) as conn:
            local.create(conn, "alice", local.LocalCredential(
                name="acme", value="old", username="kept", url="https://stored.example"))
        token, _ = _issue(config, url="https://requested.example")
        credential = (await _view(client, token)).json()["credential"]
        assert credential["hosts"] == ["stored.example"]
        assert credential["existing"] is True and credential["username_set"] is True

    async def test_a_link_asked_for_cleanly_shows_no_caution(self, client, configured):
        token, _ = _issue(configured._config, clean=True)
        view = await _view(client, token)
        assert view.status_code == 200 and view.json()["caution"] is None

    @pytest.mark.parametrize("clean", [False, None], ids=["not_clean", "unrecorded"])
    async def test_a_link_not_asked_for_cleanly_says_so(self, client, configured, clean):
        token, _ = _issue(configured._config, clean=clean)
        caution = (await _view(client, token)).json()["caution"]
        assert "partway through other work" in caution
        assert "Only continue if you asked to give me a password" in caution


class TestDeadLinks:
    async def test_unknown_expired_used_and_cancelled_look_the_same(self, client, configured, built):
        config = configured._config
        expired, expired_link = _issue(config, name="one")
        with db.get_db(config.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at='2000-01-01 00:00:00.000000' WHERE id=?",
                         (expired_link.id,))
        used, used_link = _issue(config, name="two")
        cancelled, cancelled_link = _issue(config, name="three")
        with db.get_db(config.db_path) as conn:
            secret_links.spend(conn, used_link.id, "stored")
            secret_links.spend(conn, cancelled_link.id, "cancelled")
        tokens = ("unknown-token", expired, used, cancelled)
        views = set()
        for token in tokens:
            view = await _view(client, token)
            body = view.json()
            body.pop("csrf")
            views.add((view.status_code, json.dumps(body, sort_keys=True)))
        assert len(views) == 1
        ((status, body),) = views
        assert status == 400 and json.loads(body)["state"] == "dead"
        assert (await client.get(VIEW)).json()["state"] == "dead"
        # A dead token's address is the same document as a live one's, and so
        # is no token at all; the page's lookup then says dead, whatever it was.
        pages = {(p.status_code, p.text) for p in
                 [await client.get("/istota/secret", params={"token": t}) for t in tokens]}
        pages.add(((r := await client.get("/istota/secret")).status_code, r.text))
        assert pages == {(200, SHELL)}
        lookups = set()
        for token in tokens:
            lookup = await client.get(LINK, params={"token": token})
            body = lookup.json()
            body.pop("csrf")
            lookups.add((lookup.status_code, json.dumps(body, sort_keys=True)))
        assert len(lookups) == 1 and next(iter(lookups))[0] == 404


class TestAnotherAccount:
    async def test_a_session_for_someone_else_is_refused_and_the_link_kept(self, client, configured):
        token, link = _issue(configured._config)
        await _sign_in(client, "bob@example.com")
        view = await _view(client, token)
        assert view.status_code == 403 and view.json()["state"] == "other_account"
        assert "credential" not in view.json()
        forged = await _post(client, token, csrf="x")
        assert forged.status_code == 403
        answer = await _post(client, token, csrf=view.json()["csrf"])
        assert answer.status_code == 403 and answer.json()["state"] == "other_account"
        assert _link_row(configured._config, link.id)["used_at"] is None
        assert not _is_local(configured._config)

    async def test_a_session_for_the_same_user_is_fine(self, client, configured):
        token, _ = _issue(configured._config)
        await _sign_in(client, "alice@example.com")
        assert (await _view(client, token)).status_code == 200
        assert (await _post(client, token)).json()["state"] == "stored"


def _is_local(config, name="acme"):
    with db.get_db(config.db_path) as conn:
        return local.is_local(conn, "alice", name)


class TestTheRequest:
    """The convention's own refusals, each before the store is reached."""

    async def test_without_csrf_nothing_happens(self, client, configured):
        token, link = _issue(configured._config)
        await _view(client, token)
        answer = await _post(client, token, csrf="forged")
        assert answer.status_code == 403 and answer.json()["state"] == "expired"
        assert _link_row(configured._config, link.id)["used_at"] is None
        assert _link_row(configured._config, link.id)["failures"] == 0
        assert not _is_local(configured._config)

    async def test_another_origin_is_refused(self, client, configured):
        token, link = _issue(configured._config)
        csrf = (await _view(client, token)).json()["csrf"]
        answer = await client.post(VIEW, json={"token": token, "action": "save", "value": VALUE,
                                               "username": ""},
                                   headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf})
        assert answer.status_code == 403 and answer.json()["state"] == "forbidden"
        assert not _is_local(configured._config)

    async def test_a_form_body_is_refused(self, client, configured):
        token, _ = _issue(configured._config)
        csrf = (await _view(client, token)).json()["csrf"]
        answer = await client.post(VIEW, data={"token": token, "action": "save", "value": VALUE,
                                               "username": ""},
                                   headers={**ORIGIN, "X-CSRF-Token": csrf})
        assert answer.status_code == 415
        assert not _is_local(configured._config)

    @pytest.mark.parametrize("body", [
        {"token": "t", "action": "save", "value": VALUE},
        {"token": "t", "action": "save", "value": VALUE, "username": "", "extra": "x"},
        {"token": "t", "action": "save", "value": 7, "username": ""},
    ], ids=["missing", "extra", "not_text"])
    async def test_a_body_not_the_shape_is_refused(self, client, configured, body):
        token, link = _issue(configured._config)
        csrf = (await _view(client, token)).json()["csrf"]
        answer = await client.post(VIEW, json={**body, "token": token},
                                   headers={**ORIGIN, "X-CSRF-Token": csrf})
        assert answer.status_code == 400 and answer.json()["state"] == "invalid_request"
        assert _link_row(configured._config, link.id)["failures"] == 0

    async def test_an_unknown_action_is_refused(self, client, configured):
        token, link = _issue(configured._config)
        answer = await _post(client, token, action="store")
        assert answer.status_code == 400 and answer.json()["state"] == "invalid_request"
        assert _link_row(configured._config, link.id)["used_at"] is None

    async def test_a_body_past_the_limit_is_refused_before_parsing(self, client, configured):
        token, link = _issue(configured._config)
        answer = await _post(client, token, value="x" * (200 * 1024))
        assert answer.status_code == 413
        assert _link_row(configured._config, link.id)["failures"] == 0


class TestSaving:
    async def test_a_new_name_is_created_granted_spent_and_noticed(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        answer = await _post(client, token)
        assert answer.status_code == 200 and answer.json()["state"] == "stored"
        assert VALUE not in answer.text and USERNAME not in answer.text
        _assert_public_headers(answer)
        assert _is_local(config)
        assert _stored(config, "alice", "acme") == VALUE
        username_name, url_name, _ = local.derived_names("acme")
        assert _stored(config, "alice", username_name) == USERNAME
        assert _stored(config, "alice", url_name) == "https://acme.example"
        with db.get_db(config.db_path) as conn:
            grant = grants.get_grant(conn, "alice", "acme")
        assert grant is not None and grant["rooms"] == [link.room_token]
        row = _link_row(config, link.id)
        assert row["used_at"] is not None and row["outcome"] == "stored"
        (notice,) = _notices(config)
        assert notice["title"] == "Credential acme saved"
        assert "If that wasn't you" in notice["body"]
        assert VALUE not in notice["body"]
        assert _handoffs(config) == 1

    async def test_the_asking_task_is_not_granted_the_new_credential(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        with db.get_db(config.db_path) as conn:
            # The asking task froze its snapshot when it started.
            grants.ensure_credential_grants(conn, link.task_id, "alice")
            conn.commit()
        assert (await _post(client, token)).json()["state"] == "stored"
        with db.get_db(config.db_path) as conn:
            assert grants.get_grant(conn, "alice", "acme")["rooms"] == [link.room_token]
            assert conn.execute("SELECT count(*) FROM credential_task_grants WHERE task_id=?",
                                (link.task_id,)).fetchone()[0] == 0
            assert grants.check_credential_use(conn, link.task_id, "alice", "acme") == "credential_not_granted"
            conn.rollback()

    async def test_a_subtask_of_the_asking_task_is_not_granted_it(self, client, configured):
        # A subtask the asking task deferred can start after the save; it is
        # still the asking turn's work, not the user's next message.
        config = configured._config
        token, link = _issue(config)
        assert (await _post(client, token)).json()["state"] == "stored"
        with db.get_db(config.db_path) as conn:
            child = db.create_task(conn, user_id="alice", source_type="subtask", prompt="fill it",
                                   conversation_token=link.room_token, parent_task_id=link.task_id)
            grandchild = db.create_task(conn, user_id="alice", source_type="subtask", prompt="now",
                                        conversation_token=link.room_token, parent_task_id=child)
            for task_id in (child, grandchild):
                assert "acme" not in grants.ensure_credential_grants(conn, task_id, "alice")
                assert grants.check_credential_use(conn, task_id, "alice", "acme") == "credential_not_granted"
            conn.rollback()

    async def test_the_next_task_in_the_room_is_granted_it(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        assert (await _post(client, token)).json()["state"] == "stored"
        with db.get_db(config.db_path) as conn:
            later = db.create_task(conn, user_id="alice", source_type="web", prompt="sign in now",
                                   conversation_token=link.room_token)
            assert "acme" in grants.ensure_credential_grants(conn, later, "alice")
            assert grants.check_credential_use(conn, later, "alice", "acme") is None
            conn.rollback()

    async def test_the_link_works_once(self, client, configured):
        token, _ = _issue(configured._config)
        csrf = (await _view(client, token)).json()["csrf"]
        assert (await _post(client, token, csrf=csrf)).json()["state"] == "stored"
        again = await _post(client, token, value="another-value-entirely", csrf=csrf)
        assert again.status_code == 400 and again.json()["state"] == "dead"
        assert _stored(configured._config, "alice", "acme") == VALUE
        assert len(_notices(configured._config)) == 1

    async def test_an_existing_local_name_gets_a_new_value_and_keeps_the_rest(self, client, configured):
        config = configured._config
        with db.get_db(config.db_path) as conn:
            local.create(conn, "alice", local.LocalCredential(
                name="acme", value="old", username="kept-user", url="https://stored.example",
                extra_hosts="api.stored.example", revealable=True),
                access={"scope_mode": "all", "allow_scheduled": True})
            before_binding = bindings.get_entry_binding(conn, "alice", "acme")
            before_grant = grants.get_grant(conn, "alice", "acme")
        token, _ = _issue(config, url="https://requested.example", username=True)
        answer = await _post(client, token, username="")
        assert answer.json()["state"] == "stored"
        assert _stored(config, "alice", "acme") == VALUE
        username_name, url_name, _ = local.derived_names("acme")
        assert _stored(config, "alice", username_name) == "kept-user"
        assert _stored(config, "alice", url_name) == "https://stored.example"
        with db.get_db(config.db_path) as conn:
            assert bindings.get_entry_binding(conn, "alice", "acme") == before_binding
            assert grants.get_grant(conn, "alice", "acme") == before_grant

    async def test_a_username_the_link_did_not_ask_for_is_not_stored(self, client, configured):
        config = configured._config
        token, _ = _issue(config, username=False)
        assert (await _post(client, token, username="sneaked-in")).json()["state"] == "stored"
        username_name, _, _ = local.derived_names("acme")
        assert _stored(config, "alice", username_name) in (None, "")

    async def test_concurrent_saves_store_once(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        csrf = (await _view(client, token)).json()["csrf"]
        answers = await asyncio.gather(*(
            _post(client, token, value=f"{VALUE}-{n}", csrf=csrf) for n in range(4)))
        assert sorted(a.status_code for a in answers) == [200, 400, 400, 400]
        assert sorted(a.json()["state"] for a in answers) == ["dead", "dead", "dead", "stored"]
        assert _stored(config, "alice", "acme").startswith(VALUE)
        assert len(_notices(config)) == 1
        assert _link_row(config, link.id)["outcome"] == "stored"

    async def test_the_largest_storable_value_and_username_fit(self, client, configured):
        # A quote is escaped in JSON, so both fields at the store's cap make a
        # body of about four times the cap: past the convention's 16 KiB.
        cap = secrets_vault.VAULT_MAX_VALUE_BYTES
        value, username = '"' * cap, "\\" * cap
        token, _ = _issue(configured._config)
        answer = await _post(client, token, value=value, username=username)
        assert answer.json()["state"] == "stored"
        assert _stored(configured._config, "alice", "acme") == value
        username_name, _, _ = local.derived_names("acme")
        assert _stored(configured._config, "alice", username_name) == username


class TestFailures:
    async def test_a_refused_value_answers_the_field_and_keeps_the_link(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        answer = await _post(client, token, value=" padded ")
        assert answer.status_code == 400
        body = answer.json()
        assert body["state"] == "retry" and body["field"] == "value"
        assert body["message"] == "The password cannot start or end with whitespace."
        assert body["tries_left"] == secret_links.MAX_FAILURES - 1
        assert " padded " not in answer.text and USERNAME not in answer.text
        row = _link_row(config, link.id)
        assert row["failures"] == 1 and row["used_at"] is None
        assert not _is_local(config)
        assert (await _post(client, token)).json()["state"] == "stored"

    async def test_a_refused_username_names_its_own_field(self, client, configured):
        token, _ = _issue(configured._config)
        body = (await _post(client, token, username=" padded ")).json()
        assert body["state"] == "retry" and body["field"] == "username"
        assert body["message"] == "The username cannot start or end with whitespace."

    async def test_the_fifth_failure_closes_the_link_and_says_so(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        csrf = (await _view(client, token)).json()["csrf"]
        for left in range(secret_links.MAX_FAILURES - 1, 0, -1):
            answer = await _post(client, token, value="", csrf=csrf)
            assert answer.status_code == 400 and answer.json()["tries_left"] == left
        last = await _post(client, token, value="", csrf=csrf)
        assert last.status_code == 400 and last.json()["state"] == "closed"
        row = _link_row(config, link.id)
        assert row["outcome"] == "failed" and row["failures"] == secret_links.MAX_FAILURES
        (notice,) = _notices(config)
        assert "acme" in notice["title"]
        after = await _post(client, token, csrf=csrf)
        assert after.json()["state"] == "dead"
        assert not _is_local(config)

    async def test_cancel_spends_the_link_and_stores_nothing(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        answer = await _post(client, token, action="cancel")
        assert answer.status_code == 200 and answer.json()["state"] == "cancelled"
        assert _link_row(config, link.id)["outcome"] == "cancelled"
        assert not _is_local(config)
        (notice,) = _notices(config)
        assert "cancelled" in notice["title"].lower()

    @pytest.mark.parametrize("change", ["removed", "isolation", "no_profile", "disabled"])
    async def test_an_account_that_changed_since_issue_spends_the_link(self, client, configured,
                                                                      monkeypatch, change):
        config = configured._config
        token, link = _issue(config)
        csrf = (await _view(client, token)).json()["csrf"]
        if change == "removed":
            del config.users["alice"]
        elif change == "isolation":
            monkeypatch.setattr(configured, "_web_vault_refusal", lambda user_id: "not isolated")
        elif change == "no_profile":
            # Not `delete_profile`, which takes the link with it: a configured
            # user with no profile row reaches the store's own refusal.
            with db.get_db(config.db_path) as conn:
                conn.execute("DELETE FROM user_profiles WHERE user_id='alice'")
        else:
            web_auth.set_disabled(config.db_path, "alice", True)
        answer = await _post(client, token, csrf=csrf)
        assert answer.status_code == 400 and answer.json()["state"] == "dead"
        assert _link_row(config, link.id)["outcome"] == "failed"
        assert not _is_local(config)

    async def test_a_user_re_created_under_the_same_id_cannot_use_the_old_link(self, client, configured):
        config = configured._config
        token, _ = _issue(config)
        bobs_token, bobs_link = _issue(config, user_id="bob")
        csrf = (await _view(client, token)).json()["csrf"]
        user_profiles.delete_profile(config.db_path, "alice")
        user_profiles.ensure_profile(config.db_path, "alice", display_name="Alice")
        view = await _view(client, token)
        assert view.status_code == 400 and view.json()["state"] == "dead"
        answer = await _post(client, token, csrf=csrf)
        assert answer.status_code == 400 and answer.json()["state"] == "dead"
        assert not _is_local(config)
        with db.get_db(config.db_path) as conn:
            assert conn.execute("SELECT count(*) FROM secret_links WHERE user_id='alice'").fetchone()[0] == 0
        assert _link_row(config, bobs_link.id)["used_at"] is None
        assert (await _view(client, bobs_token)).status_code == 200

    async def test_a_name_taken_elsewhere_since_issue_spends_the_link(self, client, configured):
        config = configured._config
        token, link = _issue(config)
        csrf = (await _view(client, token)).json()["csrf"]
        secrets_store.set_secret(
            config.db_path, "alice", secrets_vault.VAULT_ENTRY_SERVICE, "acme", "x",
            binding=bindings.parse_binding("acme.example", {}, [], source="generated"),
        )
        answer = await _post(client, token, csrf=csrf)
        assert answer.status_code == 400 and answer.json()["state"] == "dead"
        assert _link_row(config, link.id)["outcome"] == "failed"
        assert _stored(config, "alice", "acme") == "x"

    async def test_a_store_that_raises_answers_a_fixed_state(self, client, configured, monkeypatch):
        token, link = _issue(configured._config)
        csrf = (await _view(client, token)).json()["csrf"]

        def broken(*args, **kwargs):
            raise RuntimeError(f"boom {VALUE}")

        monkeypatch.setattr(configured, "_store_secret_link", broken)
        answer = await _post(client, token, csrf=csrf)
        assert answer.status_code == 500 and answer.json()["state"] == "error"
        assert VALUE not in answer.text and "boom" not in answer.text


class TestNothingLeaks:
    async def test_the_value_and_username_reach_no_log_line(self, client, configured, caplog):
        caplog.set_level(logging.DEBUG)
        token, _ = _issue(configured._config)
        await _post(client, token, value=" bad-value-in-logs ")
        await _post(client, token)
        # The test's own client logs each request URL; the app's lines are what count.
        logged = "\n".join(record.getMessage() for record in caplog.records
                           if not record.name.startswith(("httpx", "httpcore")))
        assert "secret_link" in logged
        for leaked in (VALUE, USERNAME, "bad-value-in-logs", token):
            assert leaked not in logged
        assert json.dumps(_notices(configured._config)).find(VALUE) == -1
