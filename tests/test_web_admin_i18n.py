"""Admin › Languages: the list, a language's rows, edit, review, reject and translate again.

Through the FastAPI app with a real database, so each write is read back from
`i18n_strings` and through `render`, the path a user's message takes.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from httpx import ASGITransport, AsyncClient

from istota import db, user_profiles
from istota.config import Config, I18nConfig, SiteConfig, UserConfig, WebConfig
from istota.i18n import registry, render, store, validate
from tests.support import i18n_polish

ORIGIN = {"Origin": "https://example.com"}
BASE = "/istota/api/admin/i18n"
DISCARDED = "draft.ack.discarded"
GOOD = "Odrzucono #{id}. Do {recipients} nic nie wysłano."


@pytest.fixture
def setup(db_path, monkeypatch):
    import istota.webui.app as mod

    monkeypatch.setenv("ISTOTA_SECRET_KEY", "a" * 64)
    config = Config(
        db_path=db_path,
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob")},
        web=WebConfig(
            enabled=True, port=8766, oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="test-secret",
            session_secret_key="test-session-key",
        ),
        i18n=I18nConfig(languages=["en", "de", "pl"]),
    )
    config.admin_users = {"alice"}
    for user_id in ("alice", "bob"):
        user_profiles.ensure_profile(db_path, user_id, display_name=user_id.title())
    with db.get_db(db_path) as conn:
        i18n_polish.reads_polish(conn, "bob")
        i18n_polish.seed(conn, {DISCARDED: i18n_polish.DRAFT[DISCARDED]})
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(mod, "_oauth", MagicMock())
    return config


async def _client(user_id):
    import istota.webui.app as mod

    client = AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com")
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user_id})
    await client.get("/istota/callback", follow_redirects=False)
    return client


@pytest.fixture
async def alice(setup):
    client = await _client("alice")
    yield client
    await client.aclose()


@pytest.fixture
async def bob(setup):
    client = await _client("bob")
    yield client
    await client.aclose()


def _row(setup, template_id):
    with db.get_db(setup.db_path) as conn:
        return next((r for r in store.rows(conn, "pl") if r["template_id"] == template_id), None)


def _rendered(setup):
    with db.get_db(setup.db_path) as conn:
        return render.render(conn, "pl", DISCARDED, id=7, recipients="a@example.com")


class TestTheGate:
    async def test_a_non_admin_is_refused_every_route(self, bob, setup):
        assert (await bob.get(BASE)).status_code == 403
        assert (await bob.get(f"{BASE}/pl")).status_code == 403
        put = await bob.put(f"{BASE}/pl/{DISCARDED}", json={"text": GOOD}, headers=ORIGIN)
        assert put.status_code == 403
        for action in ("review", "reject", "retranslate"):
            response = await bob.post(f"{BASE}/pl/{DISCARDED}/{action}", headers=ORIGIN)
            assert response.status_code == 403
        assert _row(setup, DISCARDED)["text"] == i18n_polish.DRAFT[DISCARDED]

    async def test_a_write_needs_the_origin(self, alice, setup):
        response = await alice.put(f"{BASE}/pl/{DISCARDED}", json={"text": GOOD})
        assert response.status_code == 403
        assert _row(setup, DISCARDED)["origin"] == "model"


class TestTheList:
    async def test_lists_the_languages_in_use_with_counts(self, alice):
        response = await alice.get(BASE)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        body = response.json()
        assert body["enabled"] is True
        assert [entry["code"] for entry in body["languages"]] == ["pl"]
        polish = body["languages"][0]
        assert polish["name"] == "Polish"
        assert polish["native_name"] == "polski"
        assert polish["users"] == 1
        assert polish["ok"] == 1
        assert polish["pending"] == len(registry.TEMPLATES) - 1

    async def test_off_lists_nothing(self, alice, setup):
        setup.i18n.enabled = False
        body = (await alice.get(BASE)).json()
        assert body == {"enabled": False, "languages": []}
        assert (await alice.get(f"{BASE}/pl")).status_code == 404

    async def test_rows_cover_every_template(self, alice):
        response = await alice.get(f"{BASE}/pl")
        assert response.status_code == 200
        body = response.json()
        assert body["language"]["code"] == "pl"
        rows = {row["id"]: row for row in body["rows"]}
        assert set(rows) == set(registry.TEMPLATES)
        stored = rows[DISCARDED]
        assert stored["status"] == "ok"
        assert stored["text"] == i18n_polish.DRAFT[DISCARDED]
        assert stored["english"] == registry.get(DISCARDED).english
        assert stored["origin"] == "model"
        assert stored["stale"] is False
        untried = rows["draft.ack.sent"]
        assert untried["status"] == "pending"
        assert untried["text"] is None

    async def test_a_listed_language_nobody_chose_still_opens(self, alice):
        response = await alice.get(f"{BASE}/de")
        assert response.status_code == 200
        assert all(row["status"] == "pending" for row in response.json()["rows"])

    @pytest.mark.parametrize("language", ["en", "fr", "not a tag", "xx-yy-zz-qq"])
    async def test_an_unlisted_language_is_not_found(self, alice, language):
        assert (await alice.get(f"{BASE}/{language}")).status_code == 404


class TestEdit:
    async def test_an_edit_is_stored_as_the_admins_and_rendered(self, alice, setup):
        response = await alice.put(f"{BASE}/pl/{DISCARDED}", json={"text": GOOD}, headers=ORIGIN)
        assert response.status_code == 200, response.text
        row = response.json()["row"]
        assert row["text"] == GOOD
        assert row["origin"] == "admin"
        assert row["reviewed_by"] == "alice"
        assert _rendered(setup) == "Odrzucono #7. Do a@example.com nic nie wysłano."

    async def test_a_refused_edit_names_the_code_and_stores_nothing(self, alice, setup, caplog):
        caplog.set_level(logging.INFO)
        bad = "Odrzucono #{id}. Zobacz https://example.org"
        response = await alice.put(f"{BASE}/pl/{DISCARDED}", json={"text": bad}, headers=ORIGIN)
        assert response.status_code == 400
        assert response.json() == {"code": "placeholders", "error": validate.MESSAGES["placeholders"]}
        assert _row(setup, DISCARDED)["text"] == i18n_polish.DRAFT[DISCARDED]
        assert "example.org" not in caplog.text
        assert "Odrzucono" not in caplog.text

    async def test_an_added_address_is_refused_as_addresses(self, alice):
        bad = "Odrzucono #{id}. Nic nie wysłano do {recipients}, zobacz https://example.org"
        response = await alice.put(f"{BASE}/pl/{DISCARDED}", json={"text": bad}, headers=ORIGIN)
        assert response.status_code == 400
        assert response.json()["code"] == "addresses"

    @pytest.mark.parametrize("body", [{}, {"text": 5}, {"text": GOOD, "extra": "x"}, ["x"]])
    async def test_a_malformed_body_is_refused(self, alice, body):
        response = await alice.put(f"{BASE}/pl/{DISCARDED}", json=body, headers=ORIGIN)
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_body"

    async def test_an_unknown_template_or_language_is_not_found(self, alice):
        unknown = await alice.put(f"{BASE}/pl/draft.nope", json={"text": GOOD}, headers=ORIGIN)
        assert unknown.status_code == 404
        english = await alice.put(f"{BASE}/en/{DISCARDED}", json={"text": GOOD}, headers=ORIGIN)
        assert english.status_code == 404

    async def test_the_translator_does_not_overwrite_an_edit(self, alice, setup):
        await alice.put(f"{BASE}/pl/{DISCARDED}", json={"text": GOOD}, headers=ORIGIN)
        with db.get_db(setup.db_path) as conn:
            written = store.store_ok(conn, "pl", registry.get(DISCARDED),
                                     i18n_polish.DRAFT[DISCARDED], origin="model", model="general")
        assert written is False
        assert _row(setup, DISCARDED)["text"] == GOOD


class TestReviewRejectRetranslate:
    async def test_review_marks_the_ok_row(self, alice, setup):
        response = await alice.post(f"{BASE}/pl/{DISCARDED}/review", headers=ORIGIN)
        assert response.status_code == 200
        assert response.json()["row"]["reviewed_by"] == "alice"
        row = _row(setup, DISCARDED)
        assert row["reviewed_by"] == "alice"
        assert row["origin"] == "model"

    async def test_review_of_a_string_with_no_translation_is_not_found(self, alice):
        response = await alice.post(f"{BASE}/pl/draft.ack.sent/review", headers=ORIGIN)
        assert response.status_code == 404

    async def test_reject_falls_back_to_english_until_translated_again(self, alice, setup):
        response = await alice.post(f"{BASE}/pl/{DISCARDED}/reject", headers=ORIGIN)
        assert response.status_code == 200
        row = response.json()["row"]
        assert row["status"] == "rejected"
        assert row["failure"] == "admin_rejected"
        assert row["failure_message"] == validate.MESSAGES["admin_rejected"]
        assert _rendered(setup) == "Discarded #7. Nothing was sent to a@example.com."
        with db.get_db(setup.db_path) as conn:
            from datetime import datetime, timezone
            assert registry.get(DISCARDED) not in store.due(conn, "pl", datetime.now(timezone.utc))

    async def test_retranslate_deletes_the_row_so_it_is_due(self, alice, setup):
        response = await alice.post(f"{BASE}/pl/{DISCARDED}/retranslate", headers=ORIGIN)
        assert response.status_code == 200
        assert response.json()["row"]["status"] == "pending"
        assert _row(setup, DISCARDED) is None
        again = await alice.post(f"{BASE}/pl/{DISCARDED}/retranslate", headers=ORIGIN)
        assert again.status_code == 404

    @pytest.mark.parametrize("action", ["review", "reject", "retranslate"])
    async def test_an_unknown_id_or_language_is_not_found(self, alice, action):
        assert (await alice.post(f"{BASE}/pl/draft.nope/{action}", headers=ORIGIN)).status_code == 404
        assert (await alice.post(f"{BASE}/fr/{DISCARDED}/{action}", headers=ORIGIN)).status_code == 404
