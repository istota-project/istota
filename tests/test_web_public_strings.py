"""The secret link pages' language: `lang`, `strings`, the localized expiry, caution and levels.

Every answer that knows the link's user carries ``lang`` (`language_for`) and
``strings`` (the page's templates, translated where a current row exists and
English otherwise, unformatted). An answer with no known user, an unknown or
dead token or a malformed request, carries ``lang: "en"`` and no strings, so
a guessed token learns nothing about anyone's language.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import replace
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db, user_profiles
from istota.config import Config, EmailConfig, I18nConfig, SiteConfig, UserConfig, WebConfig
from istota.i18n import registry
from istota.mail import drafts
from istota.mail.draft_answers import review_digest
from istota.webui import auth as web_auth
from istota.webui import secret_links
from tests.support import i18n_polish
from tests.support.mail_sends import capture_sends

VIEW = "/istota/public/api/draft-review"
LOOKUP = "/istota/public/api/secret-link"
ORIGIN = {"Origin": "https://example.com"}
PAGE_IDS = registry.page_ids("draft_review")


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    monkeypatch.setattr(web_auth, "_N", 1024)
    monkeypatch.setattr(web_auth, "DUMMY_HASH", web_auth.hash_password("unused"))


def _install(mod, monkeypatch, config):
    monkeypatch.setattr(mod, "_config", config)
    # Not `setattr`: a test may install twice, and pytest 9.2 undoes each patch
    # of a Starlette `State` attribute by deleting it.
    monkeypatch.setitem(mod.app.state._state, "istota_config", config)


@pytest.fixture
def configured(db_path, tmp_path, monkeypatch):
    from istota.webui import app as mod

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "deadbeef" * 8)
    config = Config(
        db_path=db_path, bot_name="Ada", site=SiteConfig(hostname="example.com"),
        web=WebConfig(auth=["email"]),
        email=EmailConfig(enabled=True, imap_host="imap.test", imap_user="u", imap_password="p",
                          smtp_host="smtp.test", smtp_port=587, bot_email="bot@test.invalid"),
        workspace_path=tmp_path / "mount",
        users={"alice": UserConfig(display_name="Alice", timezone="Europe/Warsaw"),
               "bob": UserConfig(display_name="Bob")},
    )
    _install(mod, monkeypatch, config)
    monkeypatch.setattr(mod, "_login_ingress", OrderedDict())
    monkeypatch.setattr(mod, "_oauth", MagicMock())
    for user_id, name in (("alice", "Alice"), ("bob", "Bob")):
        user_profiles.ensure_profile(db_path, user_id, display_name=name)
        web_auth.upsert_identity(db_path, user_id, f"{user_id}@example.com")
    with db.get_db(db_path) as conn:
        i18n_polish.reads_polish(conn, "alice")
        i18n_polish.seed(conn, i18n_polish.PAGE)
    return config


@pytest.fixture
async def client(configured):
    from istota.webui import app as mod

    async with AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com") as client:
        yield client


def _held_link(config, *, user_id="alice", intent="draft_review"):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, user_id, "general").token
        task_id = db.create_task(conn, user_id=user_id, source_type="web",
                                 prompt="write to the stranger", conversation_token=room)
        draft_id = drafts.hold(
            conn, user_id=user_id, task_id=task_id, room_token=room,
            to_addrs=["stranger@example.invalid"], cc_addrs=[], bcc_addrs=[],
            subject="Re: {link}", body="Tuesday works.", html=False,
            in_reply_to=None, references=None, attachments=[],
            origin_target=f"room:{room}", hold_reason="untrusted_recipient",
        )
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        params = {"draft_id": draft_id} if intent == "draft_review" else {"name": "site-login"}
        token, link = secret_links.issue(conn, user_id=user_id, intent=intent, params=params,
                                         task_id=task_id, room_token=room, ttl_seconds=86400)
    return token, link, draft_id


def _polish_strings():
    expected = {template_id: registry.get(template_id).english for template_id in PAGE_IDS}
    expected.update(i18n_polish.PAGE)
    return expected


def _assert_no_language(answer):
    body = answer.json()
    assert body["lang"] == "en"
    assert "strings" not in body


class TestTheView:
    async def test_a_polish_user_gets_polish_strings_and_a_polish_expiry(self, client, configured):
        token, link, _ = _held_link(configured)
        answer = await client.get(VIEW, params={"token": token})
        body = answer.json()
        assert body["state"] == "pending"
        assert body["lang"] == "pl"
        assert body["strings"] == _polish_strings(), "translated where a row exists, English elsewhere"
        polish = secret_links.local_clock(configured, "alice", secret_links.expiry(link.expires_at),
                                          with_date=True, language="pl")
        english = secret_links.local_clock(configured, "alice", secret_links.expiry(link.expires_at),
                                           with_date=True)
        assert body["expires"] == polish and polish != english
        assert body["draft"]["subject"] == "Re: {link}", "the draft's own fields are never translated"

    async def test_a_polish_user_with_no_rows_yet_reads_english_unlabelled(self, client, configured):
        with db.get_db(configured.db_path) as conn:
            conn.execute("DELETE FROM i18n_strings")
            conn.commit()
        token, _link, _ = _held_link(configured)
        answer = await client.get(VIEW, params={"token": token})
        assert answer.json()["state"] == "pending"
        _assert_no_language(answer)

    async def test_strings_are_templates_left_unformatted(self, client, configured):
        token, _link, _ = _held_link(configured)
        strings = (await client.get(VIEW, params={"token": token})).json()["strings"]
        assert strings["page.draft_review.held_because"] == "Wstrzymany, ponieważ {reason}."
        assert strings["page.draft_review.unreachable_heading"] == "Couldn’t reach {bot_name}"

    async def test_an_english_user_gets_the_english_templates(self, client, configured):
        token, _link, _ = _held_link(configured, user_id="bob")
        body = (await client.get(VIEW, params={"token": token})).json()
        assert body["lang"] == "en"
        assert body["strings"] == {i: registry.get(i).english for i in PAGE_IDS}

    async def test_a_resolved_draft_is_in_the_users_language(self, client, configured):
        token, _link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            drafts.discard(conn, draft_id, by="web")
        body = (await client.get(VIEW, params={"token": token})).json()
        assert body["state"] == "resolved" and body["lang"] == "pl"
        assert body["strings"]["page.draft_card.send"] == "Wyślij"

    async def test_another_account_is_told_in_the_link_users_language(
            self, client, configured, monkeypatch):
        from istota.webui import app as mod

        async def signed_in_as(_request):
            return "bob"

        monkeypatch.setattr(mod, "_secret_link_signed_in_as", signed_in_as)
        token, _link, _ = _held_link(configured)
        body = (await client.get(VIEW, params={"token": token})).json()
        assert body["state"] == "other_account" and body["lang"] == "pl" and body["strings"]

    @pytest.mark.parametrize("token", ["", "nope", "A" * 43])
    async def test_a_dead_token_learns_no_language(self, client, configured, token):
        answer = await client.get(VIEW, params={"token": token})
        assert answer.status_code == 404
        _assert_no_language(answer)

    async def test_a_disabled_account_learns_no_language(self, client, configured):
        token, _link, _ = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE web_auth_identities SET disabled = 1 WHERE user_id = 'alice'")
        answer = await client.get(VIEW, params={"token": token})
        assert answer.json()["state"] == "dead"
        _assert_no_language(answer)

    async def test_i18n_off_reads_english(self, client, configured, monkeypatch):
        from istota.webui import app as mod

        _install(mod, monkeypatch, replace(configured, i18n=I18nConfig(enabled=False)))
        token, link, _ = _held_link(configured)
        body = (await client.get(VIEW, params={"token": token})).json()
        assert body["lang"] == "en"
        assert body["strings"]["page.draft_card.send"] == "Send"
        assert body["expires"] == secret_links.local_clock(
            configured, "alice", secret_links.expiry(link.expires_at), with_date=True)


class TestTheAnswer:
    async def _post(self, client, token, action, digest):
        view = await client.get(VIEW, params={"token": token})
        headers = {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}
        return await client.post(VIEW, headers=headers,
                                 json={"token": token, "action": action, "digest": digest})

    async def test_a_discard_answers_in_the_users_language(self, client, configured):
        token, _link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            digest = review_digest(drafts.get(conn, draft_id))
        answer = await self._post(client, token, "discard", digest)
        body = answer.json()
        assert body["state"] == "discarded" and body["lang"] == "pl"
        assert body["strings"] == _polish_strings()

    async def test_a_send_answers_in_the_users_language(self, client, configured):
        token, _link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            digest = review_digest(drafts.get(conn, draft_id))
        with capture_sends(message_id="<new@test.invalid>"):
            answer = await self._post(client, token, "send", digest)
        assert answer.json()["state"] == "sent" and answer.json()["lang"] == "pl"

    async def test_a_changed_draft_answers_in_the_users_language(self, client, configured):
        token, _link, _ = _held_link(configured)
        answer = await self._post(client, token, "send", "0" * 64)
        assert answer.json()["state"] == "changed" and answer.json()["lang"] == "pl"

    async def test_a_dead_link_learns_no_language(self, client, configured):
        token, _link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            digest = review_digest(drafts.get(conn, draft_id))
        await self._post(client, token, "discard", digest)
        again = await self._post(client, token, "discard", digest)
        assert again.json()["state"] == "dead"
        _assert_no_language(again)

    async def test_a_refused_request_learns_no_language(self, client, configured):
        token, _link, _ = _held_link(configured)
        answer = await client.post(VIEW, headers={**ORIGIN, "X-CSRF-Token": "forged"},
                                   json={"token": token, "action": "send", "digest": "x"})
        assert answer.status_code == 403
        _assert_no_language(answer)


class TestTheLookup:
    async def test_a_draft_link_names_the_users_language(self, client, configured):
        token, _link, _ = _held_link(configured)
        body = (await client.get(LOOKUP, params={"token": token})).json()
        assert body["state"] == "live" and body["intent"] == "draft_review"
        assert body["lang"] == "pl" and body["strings"] == _polish_strings()

    async def test_a_dead_token_learns_no_language(self, client, configured):
        answer = await client.get(LOOKUP, params={"token": "nope"})
        assert answer.json()["state"] == "dead"
        _assert_no_language(answer)

    @pytest.mark.parametrize("intent", ["credential", "google_connect"])
    async def test_a_credential_or_google_link_names_the_users_language(
            self, client, configured, intent):
        token, _link, _ = _held_link(configured, intent=intent)
        body = (await client.get(LOOKUP, params={"token": token})).json()
        assert body["intent"] == intent and body["lang"] == "pl"
        assert set(body["strings"]) == set(registry.page_ids(intent))


CREDENTIAL = "/istota/public/api/credential-link"
GOOGLE = "/istota/public/api/google-link"
DRIVE_RO = "https://www.googleapis.com/auth/drive.readonly"
GMAIL_FULL = "https://www.googleapis.com/auth/gmail.modify"


def _link_strings(intent):
    expected = {template_id: registry.get(template_id).english for template_id in registry.page_ids(intent)}
    expected.update({k: v for k, v in i18n_polish.LINK_PAGES.items() if k in expected})
    return expected


@pytest.fixture
def link_pages(configured, monkeypatch):
    """The credential and Google pages' Polish rows, and a Google client that is set up."""
    from istota.webui import app as mod

    configured.security.allow_unsandboxed_multi_user_vaults = True
    monkeypatch.setattr(mod, "_google_oauth_ready", lambda: True)
    monkeypatch.setattr(mod, "_google_requested_scopes", lambda user: [DRIVE_RO, GMAIL_FULL])
    with db.get_db(configured.db_path) as conn:
        i18n_polish.seed(conn, i18n_polish.LINK)
        i18n_polish.seed(conn, i18n_polish.LINK_PAGES)
    return configured


class TestTheCredentialPage:
    async def test_a_polish_user_gets_polish_strings_and_a_polish_caution(
            self, client, link_pages):
        token, _link, _ = _held_link(link_pages, intent="credential")
        body = (await client.get(CREDENTIAL, params={"token": token})).json()
        assert body["state"] == "pending" and body["lang"] == "pl"
        assert body["strings"] == _link_strings("credential")
        assert body["caution"] == ("Ten link został wysłany w trakcie innej pracy. "
                                   "Kontynuuj tylko wtedy, gdy prosiłeś o podanie mi hasła.")
        assert body["credential"]["name"] == "site-login", "the credential's name is never translated"

    async def test_an_english_user_gets_the_english_caution(self, client, link_pages):
        token, _link, _ = _held_link(link_pages, user_id="bob", intent="credential")
        body = (await client.get(CREDENTIAL, params={"token": token})).json()
        assert body["lang"] == "en"
        assert body["strings"] == {i: registry.get(i).english for i in registry.page_ids("credential")}
        assert body["caution"] == ("This link was requested partway through other work. "
                                   "Only continue if you asked to give me a password.")

    async def test_a_dead_token_learns_no_language(self, client, link_pages):
        answer = await client.get(CREDENTIAL, params={"token": "nope"})
        assert answer.json()["state"] == "dead"
        _assert_no_language(answer)

    async def test_a_cancel_answers_in_the_users_language_and_a_second_learns_none(
            self, client, link_pages):
        token, _link, _ = _held_link(link_pages, intent="credential")
        view = await client.get(CREDENTIAL, params={"token": token})
        headers = {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}
        body = {"token": token, "action": "cancel", "value": "", "username": ""}
        first = (await client.post(CREDENTIAL, headers=headers, json=body)).json()
        assert first["state"] == "cancelled" and first["lang"] == "pl"
        assert first["strings"]["page.secret.save"] == "Zapisz"
        again = await client.post(CREDENTIAL, headers=headers, json=body)
        assert again.json()["state"] == "dead"
        _assert_no_language(again)

    async def test_a_refused_request_learns_no_language(self, client, link_pages):
        token, _link, _ = _held_link(link_pages, intent="credential")
        answer = await client.post(CREDENTIAL, headers={**ORIGIN, "X-CSRF-Token": "forged"},
                                   json={"token": token, "action": "cancel", "value": "", "username": ""})
        assert answer.status_code == 403
        _assert_no_language(answer)


class TestTheGooglePage:
    async def test_a_polish_user_gets_polish_levels_strings_and_caution(self, client, link_pages):
        token, _link, _ = _held_link(link_pages, intent="google_connect")
        body = (await client.get(GOOGLE, params={"token": token})).json()
        assert body["state"] == "pending" and body["lang"] == "pl"
        assert body["strings"] == _link_strings("google_connect")
        assert body["google"]["services"] == [
            {"label": "Drive", "level": "Tylko do odczytu"},
            {"label": "Gmail", "level": "Odczyt i zapis"},
        ]
        assert body["caution"] == ("Ten link został wysłany w trakcie innej pracy. "
                                   "Kontynuuj tylko wtedy, gdy chcesz połączyć własne konto Google.")

    async def test_an_english_user_gets_the_english_levels(self, client, link_pages):
        token, _link, _ = _held_link(link_pages, user_id="bob", intent="google_connect")
        body = (await client.get(GOOGLE, params={"token": token})).json()
        assert body["lang"] == "en"
        assert body["google"]["services"] == [
            {"label": "Drive", "level": "Read-only"}, {"label": "Gmail", "level": "Read and write"},
        ]
        assert body["caution"].startswith("This link was requested partway through other work.")

    async def test_unavailable_is_said_in_the_users_language(self, client, link_pages, monkeypatch):
        from istota.webui import app as mod

        monkeypatch.setattr(mod, "_google_oauth_ready", lambda: False)
        token, _link, _ = _held_link(link_pages, intent="google_connect")
        body = (await client.get(GOOGLE, params={"token": token})).json()
        assert body["state"] == "unavailable" and body["lang"] == "pl"

    async def test_a_dead_token_learns_no_language(self, client, link_pages):
        answer = await client.get(GOOGLE, params={"token": "nope"})
        assert answer.json()["state"] == "dead"
        _assert_no_language(answer)

    async def test_a_cancel_answers_in_the_users_language_and_a_second_learns_none(
            self, client, link_pages):
        token, _link, _ = _held_link(link_pages, intent="google_connect")
        view = await client.get(GOOGLE, params={"token": token})
        headers = {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}
        first = (await client.post(GOOGLE, headers=headers,
                                   json={"token": token, "action": "cancel"})).json()
        assert first["state"] == "cancelled" and first["lang"] == "pl"
        assert first["strings"]["page.google.heading"] == "Połącz z Google"
        again = await client.post(GOOGLE, headers=headers, json={"token": token, "action": "cancel"})
        assert again.json()["state"] == "dead"
        _assert_no_language(again)


ROUTE_IDS = registry.page_ids("secret_route")


def _route_strings():
    expected = {template_id: registry.get(template_id).english for template_id in ROUTE_IDS}
    polish = {**i18n_polish.ROUTE, **i18n_polish.PAGE}
    expected.update({k: v for k, v in polish.items() if k in expected})
    return expected


class TestTheHint:
    """The link's ``lang``: used only where no user is known, and only for a listed language."""

    @pytest.fixture(autouse=True)
    def _route_rows(self, configured):
        with db.get_db(configured.db_path) as conn:
            i18n_polish.seed(conn, i18n_polish.ROUTE)

    def test_the_route_strings_are_the_routes_and_the_frames(self):
        assert ROUTE_IDS
        assert all(i.startswith(("page.secret_route.", "page.public.")) for i in ROUTE_IDS)
        assert any(i.startswith("page.public.") for i in ROUTE_IDS)

    async def test_a_dead_token_with_a_polish_hint_gets_the_routes_polish_strings(self, client):
        answer = await client.get(LOOKUP, params={"token": "nope", "lang": "pl"})
        body = answer.json()
        assert answer.status_code == 404 and body["state"] == "dead"
        assert body["lang"] == "pl"
        assert body["strings"] == _route_strings()
        assert body["strings"]["page.secret_route.dead_body"] == "Poproś {bot_name} o nowy."

    async def test_a_listed_hint_with_no_translated_rows_reads_english(self, client, configured):
        with db.get_db(configured.db_path) as conn:
            conn.execute("DELETE FROM i18n_strings")
            conn.commit()
        answer = await client.get(LOOKUP, params={"token": "nope", "lang": "pl"})
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        _assert_no_language(answer)

    async def test_the_hint_is_normalized(self, client):
        body = (await client.get(LOOKUP, params={"token": "nope", "lang": "PL"})).json()
        assert body["lang"] == "pl" and body["strings"] == _route_strings()

    @pytest.mark.parametrize("hint", [None, "", "en", "EN", "ja", "not a tag!", "p" * 200, "pl-x-private"])
    async def test_no_unlisted_or_malformed_hint_reads_english(self, client, hint):
        params = {"token": "nope"} if hint is None else {"token": "nope", "lang": hint}
        answer = await client.get(LOOKUP, params=params)
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        _assert_no_language(answer)

    async def test_the_hint_does_not_change_the_tokens_answer(self, client):
        plain = await client.get(LOOKUP, params={"token": "nope"})
        hinted = await client.get(LOOKUP, params={"token": "nope", "lang": "pl"})
        assert hinted.status_code == plain.status_code
        drop = {"lang", "strings", "csrf"}
        assert ({k: v for k, v in hinted.json().items() if k not in drop}
                == {k: v for k, v in plain.json().items() if k not in drop})

    async def test_i18n_off_ignores_the_hint(self, client, configured, monkeypatch):
        from istota.webui import app as mod

        _install(mod, monkeypatch, replace(configured, i18n=I18nConfig(enabled=False)))
        _assert_no_language(await client.get(LOOKUP, params={"token": "nope", "lang": "pl"}))

    async def test_a_known_users_setting_beats_a_conflicting_hint(self, client, configured):
        token, _link, _ = _held_link(configured)
        body = (await client.get(LOOKUP, params={"token": token, "lang": "de"})).json()
        assert body["state"] == "live" and body["lang"] == "pl"
        assert body["strings"] == _polish_strings(), "the intent page's strings, not the route's"

    async def test_an_english_users_link_stays_english_whatever_the_hint(self, client, configured):
        token, _link, _ = _held_link(configured, user_id="bob")
        body = (await client.get(LOOKUP, params={"token": token, "lang": "pl"})).json()
        assert body["state"] == "live" and body["lang"] == "en"
        assert set(body["strings"]) == set(PAGE_IDS)

    @pytest.mark.parametrize("path, status", [(VIEW, 404), (CREDENTIAL, 400), (GOOGLE, 400)])
    async def test_each_views_dead_answer_takes_the_hint(self, client, path, status):
        answer = await client.get(path, params={"token": "nope", "lang": "pl"})
        body = answer.json()
        assert answer.status_code == status and body["state"] == "dead"
        assert body["lang"] == "pl" and body["strings"] == _route_strings()
        _assert_no_language(await client.get(path, params={"token": "nope"}))

    async def test_a_dead_answer_to_a_post_takes_the_hint(self, client, configured):
        token, _link, draft_id = _held_link(configured)
        view = await client.get(VIEW, params={"token": token})
        headers = {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}
        with db.get_db(configured.db_path) as conn:
            digest = review_digest(drafts.get(conn, draft_id))
        body = {"token": token, "action": "discard", "digest": digest}
        await client.post(VIEW, headers=headers, json=body)
        again = (await client.post(VIEW, params={"lang": "pl"}, headers=headers, json=body)).json()
        assert again["state"] == "dead"
        assert again["lang"] == "pl" and again["strings"] == _route_strings()

    async def test_a_live_links_post_answer_ignores_the_hint(self, client, configured):
        token, _link, _ = _held_link(configured, user_id="bob")
        view = await client.get(VIEW, params={"token": token})
        headers = {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}
        answer = await client.post(VIEW, params={"lang": "pl"}, headers=headers,
                                   json={"token": token, "action": "send", "digest": "0" * 64})
        assert answer.json()["state"] == "changed" and answer.json()["lang"] == "en"
