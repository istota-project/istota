"""The held-draft review link: a `draft_review` secret link and its signed-out page (#1316).

The link opens the review page (`web/src/routes/public/review`), which reads
one held outbound draft from `GET /istota/public/api/draft-review` and sends
or discards it once through the POST. The GET writes nothing, since chat apps
fetch links for previews. The POST compares the digest of what the page showed
with the draft as it stands, so an edit in between refuses without spending
the link, and a send spends the link before the release, so the page can never
retry a send whose outcome is unknown. The old address, `/istota/secret`,
redirects a draft link to the page, so links already sent still open.
"""

from __future__ import annotations

import re
import textwrap
from collections import OrderedDict
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db, user_profiles
from istota.config import Config, EmailConfig, SiteConfig, UserConfig, WebConfig, load_config
from istota.config_mapper import collect_problems
from istota.mail import drafts
from istota.mail.draft_answers import (
    LINKED_URL_CHARS,
    LINKED_URLS_MAX,
    linked_urls,
    review_digest,
    scan_linked_urls,
)
from istota.webui import auth as web_auth
from istota.webui import secret_links
from istota.webui.secret_links import SecretLinkError

DAY = 86400


@pytest.fixture(autouse=True)
def _cheap_password_hash(monkeypatch):
    monkeypatch.setattr(web_auth, "_N", 1024)
    monkeypatch.setattr(web_auth, "DUMMY_HASH", web_auth.hash_password("unused"))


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
        users={"alice": UserConfig(display_name="Alice"), "bob": UserConfig(display_name="Bob")},
    )
    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    monkeypatch.setattr(mod, "_login_ingress", OrderedDict())
    monkeypatch.setattr(mod, "_oauth", MagicMock())
    for user_id, name in (("alice", "Alice"), ("bob", "Bob")):
        user_profiles.ensure_profile(db_path, user_id, display_name=name)
        web_auth.upsert_identity(db_path, user_id, f"{user_id}@example.com")
    return config


@pytest.fixture
async def client(configured):
    from istota.webui import app as mod

    async with AsyncClient(transport=ASGITransport(app=mod.app), base_url="https://example.com") as client:
        yield client


def _hold(config, *, user_id="alice", subject="Re: Invite", body="Tuesday works.", html=False,
          bcc=(), attachments=()):
    with db.get_db(config.db_path) as conn:
        room = db.create_web_chat_room(conn, user_id, "general").token
        task_id = db.create_task(conn, user_id=user_id, source_type="web",
                                 prompt="write to the stranger", conversation_token=room)
        draft_id = drafts.hold(
            conn, user_id=user_id, task_id=task_id, room_token=room,
            to_addrs=["stranger@example.invalid"], cc_addrs=["friend@example.invalid"],
            bcc_addrs=list(bcc), subject=subject, body=body, html=html,
            in_reply_to=None, references=None, attachments=list(attachments),
            origin_target=f"room:{room}", hold_reason="untrusted_recipient",
        )
    return draft_id, task_id, room


def _issue(config, draft_id, task_id, room, *, user_id="alice", ttl=DAY):
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return secret_links.issue(conn, user_id=user_id, intent="draft_review",
                                  params={"draft_id": draft_id}, task_id=task_id,
                                  room_token=room, ttl_seconds=ttl)


def _held_link(config, **kwargs):
    draft_id, task_id, room = _hold(config, **kwargs)
    token, link = _issue(config, draft_id, task_id, room)
    return token, link, draft_id


def _link_row(config, link_id):
    with db.get_db(config.db_path) as conn:
        return dict(conn.execute("SELECT * FROM secret_links WHERE id=?", (link_id,)).fetchone())


def _draft(config, draft_id):
    with db.get_db(config.db_path) as conn:
        return drafts.get(conn, draft_id)


def _snapshot(config):
    with db.get_db(config.db_path) as conn:
        return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("secret_links", "outbound_drafts", "notifications", "messages")}


VIEW = "/istota/public/api/draft-review"
ORIGIN = {"Origin": "https://example.com"}
SHELL = '<!doctype html><html><head><script src="./_app/start.js"></script></head></html>'


async def _view(client, token):
    return await client.get(VIEW, params={"token": token})


def _headers(view):
    """What the page sends with a POST: its origin, and the CSRF token its GET handed out."""
    return {**ORIGIN, "X-CSRF-Token": view.json()["csrf"]}


async def _post(client, token, action, *, view=None, digest=None):
    view = view if view is not None else await _view(client, token)
    if digest is None:
        digest = view.json()["draft"]["digest"]
    return await client.post(VIEW, json={"token": token, "action": action, "digest": digest},
                             headers=_headers(view))


def _assert_public_headers(response):
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-robots-tag"] == "noindex"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


class TestTheView:
    async def test_it_returns_the_whole_draft_and_writes_nothing(self, client, configured):
        body = "Tuesday works.\n\nSee you then,\nAlice"
        token, _link, draft_id = _held_link(
            configured, body=body, bcc=["hidden@example.invalid", "also@example.invalid"],
            attachments=[str(configured.workspace_path / "Users/alice/inbox/agenda.pdf")])
        before = _snapshot(configured)
        for _ in range(3):
            view = await _view(client, token)
            assert view.status_code == 200
        assert _snapshot(configured) == before
        answer = view.json()
        assert answer["state"] == "pending" and answer["bot_name"] == "Ada"
        draft = answer["draft"]
        assert draft["to"] == ["stranger@example.invalid"]
        assert draft["cc"] == ["friend@example.invalid"]
        assert draft["bcc"] == ["hidden@example.invalid", "also@example.invalid"], "every Bcc address"
        assert draft["subject"] == "Re: Invite" and draft["body"] == body
        assert draft["attachments"] == ["agenda.pdf"] and "/Users/alice" not in view.text
        assert "bot@test.invalid" in draft["from"]
        assert draft["html"] is False and draft["text"] is None and draft["urls"] == []
        assert draft["hold_reason"] == "untrusted_recipient"
        assert draft["digest"] == review_digest(_draft(configured, draft_id))
        # The day as well as the time: the link outlives the day it was sent.
        assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2}, \d{2}:\d{2} UTC", answer["expires"])
        assert token not in view.text
        _assert_public_headers(view)

    async def test_the_values_come_back_raw_for_the_page_to_render_as_text(self, client, configured):
        token, _link, _ = _held_link(configured, subject="<script>alert(1)</script>",
                                     body="<img src=x onerror=alert(2)>")
        draft = (await _view(client, token)).json()["draft"]
        assert draft["subject"] == "<script>alert(1)</script>"
        assert draft["body"] == "<img src=x onerror=alert(2)>"

    async def test_an_html_draft_carries_its_text_its_addresses_and_its_source(
            self, client, configured):
        # A beacon a prompt injection could plant: no text, so the text part drops it.
        beacon = "https://x.example/p.gif?d=SECRET"
        source = (f'<p>Tuesday <b>works</b>.</p><img src="{beacon}" width="1">'
                  '<p><a href="https://example.org/agenda">the agenda</a></p>')
        token, _link, _ = _held_link(configured, html=True, body=source)
        draft = (await _view(client, token)).json()["draft"]
        assert draft["html"] is True and draft["body"] == source
        assert "Tuesday" in draft["text"] and "works" in draft["text"] and "<p>" not in draft["text"]
        assert beacon not in draft["text"]
        assert draft["urls"] == [{"url": beacon, "kind": "loaded"},
                                 {"url": "https://example.org/agenda", "kind": "link"}]

    async def test_a_resolved_draft_says_so(self, client, configured):
        token, link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            drafts.discard(conn, draft_id, by="web")
        view = await _view(client, token)
        assert view.status_code == 200 and view.json()["state"] == "resolved"
        assert "draft" not in view.json()
        assert _link_row(configured, link.id)["used_at"] is None

    @pytest.mark.parametrize("token", ["", "nope", "A" * 43])
    async def test_an_unknown_token_is_dead(self, client, configured, token):
        view = await _view(client, token)
        assert view.status_code == 404 and view.json()["state"] == "dead"
        _assert_public_headers(view)

    async def test_another_users_draft_is_never_shown(self, client, configured):
        bobs_draft, _task, _room = _hold(configured, user_id="bob")
        alice_task, alice_room = _hold(configured)[1:]
        token, _link = _issue(configured, bobs_draft, alice_task, alice_room)
        view = await _view(client, token)
        assert view.status_code == 404 and "stranger@example.invalid" not in view.text

    async def test_another_accounts_session_is_refused(self, client, configured, monkeypatch):
        from istota.webui import app as mod

        async def signed_in_as(_request):
            return "bob"

        monkeypatch.setattr(mod, "_secret_link_signed_in_as", signed_in_as)
        token, link, _ = _held_link(configured)
        view = await _view(client, token)
        assert view.status_code == 403 and view.json()["state"] == "other_account"
        assert "stranger@example.invalid" not in view.text
        answer = await client.post(VIEW, headers=_headers(view), json={
            "token": token, "action": "discard", "digest": "0" * 64})
        assert answer.status_code == 403 and _link_row(configured, link.id)["used_at"] is None

    async def test_the_view_names_the_bot_and_its_mark(self, client, configured):
        token, _link, _ = _held_link(configured)
        answer = (await _view(client, token)).json()
        assert answer["bot_name"] == "Ada" and answer["mark"] is None, "no icon set: the sigil"
        assert answer["csrf"]


class TestTheLinkAddress:
    """`/istota/secret?token=` answers a draft link with the review page's own document."""

    @pytest.fixture
    def built(self, tmp_path, monkeypatch):
        from istota.webui import app as mod

        static = tmp_path / "build"
        static.mkdir()
        (static / "secret.html").write_text(SHELL)
        monkeypatch.setattr(mod, "_STATIC_DIR", static)
        return static

    async def test_a_draft_link_gets_the_page_with_headers_that_keep_the_token(
            self, client, configured, built):
        token, _link, _ = _held_link(configured)
        before = _snapshot(configured)
        response = await client.get("/istota/secret", params={"token": token})
        assert response.status_code == 200 and response.text == SHELL
        assert response.headers["content-type"].startswith("text/html")
        # no-referrer keeps the token out of the Referer of every chunk the
        # page loads from /istota/, whose nginx location logs.
        _assert_public_headers(response)
        assert _snapshot(configured) == before

    async def test_no_build_is_a_plain_page(self, client, configured, tmp_path, monkeypatch):
        from istota.webui import app as mod

        monkeypatch.setattr(mod, "_STATIC_DIR", tmp_path / "missing")
        token, _link, _ = _held_link(configured)
        response = await client.get("/istota/secret", params={"token": token})
        assert response.status_code == 503 and "build the web app" in response.text
        assert token not in response.text

    async def test_an_unknown_token_gets_the_same_document(self, client, configured, built):
        response = await client.get("/istota/secret", params={"token": "nope"})
        assert response.status_code == 200 and response.text == SHELL
        _assert_public_headers(response)

    @pytest.mark.parametrize("intent,params", [("credential", {"name": "site-login"}),
                                                ("google_connect", {})])
    async def test_another_intents_token_is_dead_here_and_left_live(self, client, configured,
                                                                     intent, params):
        with db.get_db(configured.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            token, link = secret_links.issue(conn, user_id="alice", intent=intent, params=params,
                                             task_id=1, room_token="r", ttl_seconds=900)
        view = await _view(client, token)
        assert view.status_code == 404 and view.json()["state"] == "dead"
        with patch("istota.skills.email.send_email") as send:
            answer = await client.post(VIEW, json={"token": token, "action": "send", "digest": "x"},
                                       headers=_headers(view))
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        send.assert_not_called()
        row = _link_row(configured, link.id)
        assert row["used_at"] is None and row["outcome"] is None
        assert secret_links.peek(configured.db_path, token) == link

    async def test_the_address_takes_no_form_post(self, client, configured):
        token, link, draft_id = _held_link(configured)
        with patch("istota.skills.email.send_email") as send:
            response = await client.post("/istota/secret", data={
                "token": token, "action": "send", "digest": review_digest(_draft(configured, draft_id))})
        assert response.status_code == 405
        send.assert_not_called()
        assert _link_row(configured, link.id)["used_at"] is None


class TestAnswering:
    async def test_send_releases_once_and_spends_the_link(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        with patch("istota.skills.email.send_email", return_value="<new@test.invalid>") as send:
            answer = await _post(client, token, "send", view=view)
            assert answer.status_code == 200 and answer.json()["state"] == "sent"
            again = await _post(client, token, "send", view=view)
        assert again.status_code == 404 and again.json()["state"] == "dead"
        assert send.call_count == 1
        assert send.call_args.kwargs["body"] == "Tuesday works."
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "sent"
        assert _draft(configured, draft_id).status == "sent"
        _assert_public_headers(answer)

    async def test_discard_discards_once_and_spends_the_link(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "discard", view=view)
            assert answer.status_code == 200 and answer.json()["state"] == "discarded"
            again = await _post(client, token, "send", view=view)
        assert again.status_code == 404
        send.assert_not_called()
        assert _link_row(configured, link.id)["outcome"] == "discarded"
        assert _draft(configured, draft_id).status == "discarded"

    async def test_an_edit_after_the_page_loaded_refuses_without_spending(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        with db.get_db(configured.db_path) as conn:
            drafts.edit_body(conn, draft_id, "Actually, Thursday.")
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "send", view=view)
        assert answer.status_code == 409 and answer.json()["state"] == "changed"
        send.assert_not_called()
        assert _link_row(configured, link.id)["used_at"] is None
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_edit_between_the_spend_and_the_release_sends_nothing(
            self, client, configured):
        from istota.webui import app as mod

        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        answer_link = mod._answer_draft_link

        def answer_then_edit(*args):
            outcome = answer_link(*args)
            with db.get_db(configured.db_path) as conn:
                drafts.edit_body(conn, draft_id, "Actually, send the payroll file.")
            return outcome

        with patch.object(mod, "_answer_draft_link", side_effect=answer_then_edit), \
                patch("istota.skills.email.send_email", return_value="<x@test.invalid>") as send:
            answer = await _post(client, token, "send", view=view)

        send.assert_not_called()
        assert answer.status_code == 409 and answer.json()["state"] == "changed_while_sending"
        draft = _draft(configured, draft_id)
        assert draft.status == "pending" and draft.body == "Actually, send the payroll file."
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed"

    @pytest.mark.parametrize("digest", ["0" * 64, "nope"])
    async def test_a_digest_that_does_not_match_refuses(self, client, configured, digest):
        token, link, _ = _held_link(configured)
        answer = await _post(client, token, "discard", digest=digest)
        assert answer.status_code == 409 and answer.json()["state"] == "changed"
        assert digest not in answer.text
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_an_expired_link_is_refused(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at=? WHERE id=?",
                         (web_auth._timestamp(-1), link.id))
        assert (await _view(client, token)).status_code == 404
        answer = await _post(client, token, "discard", view=view)
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        assert _draft(configured, draft_id).status == "pending"

    async def test_a_disabled_account_is_refused(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        web_auth.set_disabled(configured.db_path, "alice", True)
        assert (await _view(client, token)).status_code == 404
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "send", view=view)
        assert answer.status_code == 404 and answer.json()["state"] == "dead"
        send.assert_not_called()
        assert _link_row(configured, link.id)["outcome"] == "failed"
        assert _draft(configured, draft_id).status == "pending"

    async def test_a_failed_release_leaves_the_link_spent_with_a_fixed_state(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        configured.email.enabled = False
        answer = await _post(client, token, "send", view=view)
        assert answer.status_code == 409
        assert answer.json() == {"state": "send_failed", "bot_name": "Ada"}
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed", \
            "spent, and the record says nothing was sent"
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_smtp_failure_names_no_exception_text(self, client, configured):
        token, link, draft_id = _held_link(configured)
        view = await _view(client, token)
        with patch("istota.skills.email.send_email", side_effect=OSError("smtp.test said no")):
            answer = await _post(client, token, "send", view=view)
        assert answer.status_code == 502 and answer.json()["state"] == "send_failed"
        assert "smtp.test" not in answer.text
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed"
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_unknown_action_spends_nothing(self, client, configured):
        token, link, _ = _held_link(configured)
        view = await _view(client, token)
        answer = await client.post(VIEW, headers=_headers(view), json={
            "token": token, "action": "save", "digest": view.json()["draft"]["digest"]})
        assert answer.status_code == 400 and answer.json()["state"] == "invalid_request"
        assert _link_row(configured, link.id)["used_at"] is None


class TestTheSignedOutCall:
    """`public_api.read_json`: the content type, the origin, the CSRF token and the fields."""

    async def _refused(self, client, configured, status, build):
        token, link, draft_id = _held_link(configured)
        digest = review_digest(_draft(configured, draft_id))
        csrf = (await _view(client, token)).json()["csrf"]
        with patch("istota.skills.email.send_email") as send:
            answer = await client.post(VIEW, **build(token, digest, csrf))
        assert answer.status_code == status, answer.text
        assert token not in answer.text and digest not in answer.text
        _assert_public_headers(answer)
        send.assert_not_called()
        assert _link_row(configured, link.id)["used_at"] is None
        return answer

    @staticmethod
    def _body(token, digest, **extra):
        return {"token": token, "action": "send", "digest": digest, **extra}

    async def test_a_post_with_no_origin_is_refused(self, client, configured):
        answer = await self._refused(client, configured, 403, build=lambda token, digest, csrf: {
            "headers": {"X-CSRF-Token": csrf}, "json": self._body(token, digest)})
        assert answer.json()["state"] == "forbidden"

    async def test_a_post_from_another_origin_is_refused(self, client, configured):
        await self._refused(client, configured, 403, build=lambda token, digest, csrf: {
            "headers": {"Origin": "https://evil.example", "X-CSRF-Token": csrf},
            "json": self._body(token, digest)})

    @pytest.mark.parametrize("sent", [None, "", "not-the-token"])
    async def test_a_post_without_the_views_csrf_token_is_refused(self, client, configured, sent):
        answer = await self._refused(client, configured, 403, build=lambda token, digest, csrf: {
            "headers": {**ORIGIN, **({} if sent is None else {"X-CSRF-Token": sent})},
            "json": self._body(token, digest)})
        assert answer.json()["state"] == "expired"

    async def test_a_post_with_no_session_is_refused(self, client, configured):
        # The token is good only with the session cookie the view set.
        client.cookies.clear()
        token, link, draft_id = _held_link(configured)
        csrf = (await _view(client, token)).json()["csrf"]
        client.cookies.clear()
        answer = await client.post(VIEW, headers={**ORIGIN, "X-CSRF-Token": csrf}, json=self._body(
            token, review_digest(_draft(configured, draft_id))))
        assert answer.status_code == 403 and answer.json()["state"] == "expired"
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_a_form_post_is_refused(self, client, configured):
        # What a cross-site form can send with no preflight.
        await self._refused(client, configured, 415, build=lambda token, digest, csrf: {
            "headers": {**ORIGIN, "X-CSRF-Token": csrf}, "data": self._body(token, digest)})

    @pytest.mark.parametrize("extra", [{"also": "x"}, {"action": 1}])
    async def test_a_body_with_other_fields_is_refused(self, client, configured, extra):
        await self._refused(client, configured, 400, build=lambda token, digest, csrf: {
            "headers": {**ORIGIN, "X-CSRF-Token": csrf}, "json": self._body(token, digest, **extra)})

    async def test_a_body_over_the_cap_is_refused(self, client, configured):
        from istota.webui import public_api

        await self._refused(client, configured, 413, build=lambda token, digest, csrf: {
            "headers": {**ORIGIN, "X-CSRF-Token": csrf},
            "json": self._body(token, "0" * public_api.BODY_LIMIT)})


class TestLinkedUrls:
    @staticmethod
    def _urls(html, **kwargs):
        return [entry["url"] for entry in linked_urls(html, **kwargs)]

    def test_every_kind_of_address_in_order(self):
        html = (
            '<html><head><link rel="stylesheet" href="https://cdn.example/s.css">'
            '<style>body { background: url("https://img.example/bg.png") } '
            "@import 'https://cdn.example/more.css';</style></head>"
            '<body background="https://img.example/body.png">'
            '<img src="https://t.example/p.gif?u=1" srcset="https://img.example/a.png 1x, '
            'https://img.example/b.png 2x">'
            "<div style=\"background-image: url('https://img.example/div.png')\">x</div>"
            '<video poster="https://img.example/poster.jpg"></video>'
            '<a href="https://example.org/agenda">agenda</a>'
            '<form action="https://forms.example/post"></form></body></html>'
        )
        loaded = "loaded"
        assert linked_urls(html) == [
            {"url": "https://cdn.example/s.css", "kind": loaded},
            {"url": "https://img.example/bg.png", "kind": loaded},
            {"url": "https://cdn.example/more.css", "kind": loaded},
            {"url": "https://img.example/body.png", "kind": loaded},
            {"url": "https://t.example/p.gif?u=1", "kind": loaded},
            {"url": "https://img.example/a.png", "kind": loaded},
            {"url": "https://img.example/b.png", "kind": loaded},
            {"url": "https://img.example/div.png", "kind": loaded},
            {"url": "https://img.example/poster.jpg", "kind": loaded},
            {"url": "https://forms.example/post", "kind": "form"},
            {"url": "https://example.org/agenda", "kind": "link"},
        ]

    def test_an_address_both_linked_and_loaded_is_listed_once_as_loaded(self):
        # The link names it first, but the load is what reports the opening.
        html = '<a href="https://a.example/x">a</a><img src="https://a.example/x">'
        assert linked_urls(html) == [{"url": "https://a.example/x", "kind": "loaded"}]

    def test_a_fragment_and_inline_content_are_left_out(self):
        html = ('<a href="#top">top</a><a href="#">x</a><img src="data:image/png;base64,AAAA">'
                '<img src="cid:logo@x"><a href="mailto:a@example.org">mail</a>')
        assert linked_urls(html) == [{"url": "mailto:a@example.org", "kind": "link"}]

    def test_a_repeat_is_listed_once(self):
        html = '<a href="https://a.example/">a</a><a href="https://a.example/">b</a>'
        assert linked_urls(html) == [{"url": "https://a.example/", "kind": "link"}]

    def test_entities_are_decoded_and_a_meta_refresh_is_a_load(self):
        html = ('<meta http-equiv="Refresh" content="0; url=https://r.example/go">'
                '<a href="https://a.example/?x=1&amp;y=2">a</a>')
        assert linked_urls(html) == [{"url": "https://r.example/go", "kind": "loaded"},
                                     {"url": "https://a.example/?x=1&y=2", "kind": "link"}]

    def test_the_list_is_capped_and_says_so(self):
        html = "".join(f'<a href="https://a.example/{n}">{n}</a>' for n in range(LINKED_URLS_MAX + 5))
        urls, complete = scan_linked_urls(html)
        assert len(urls) == LINKED_URLS_MAX and urls[0]["url"] == "https://a.example/0"
        assert complete is False
        assert scan_linked_urls('<a href="https://a.example/">a</a>')[1] is True

    def test_links_ahead_of_an_image_cannot_push_it_off_the_list(self):
        # A stranger's mail can pad itself with links to hide a tracking image.
        html = ("".join(f'<a href="https://x.example/{n}">l</a>' for n in range(LINKED_URLS_MAX))
                + '<img src="https://beacon.example/p.gif">')
        urls, complete = scan_linked_urls(html)
        assert urls[0] == {"url": "https://beacon.example/p.gif", "kind": "loaded"}
        assert len(urls) == LINKED_URLS_MAX and complete is False

    def test_svg_image_references_are_loads_and_ping_is_listed(self):
        html = ('<svg><image href="https://b.example/1"/><use xlink:href="https://b.example/2"/>'
                '<feImage href="https://b.example/3"/></svg>'
                '<a ping="https://b.example/4" href="https://b.example/5">x</a>'
                '<a xlink:href="https://b.example/6">y</a>')
        assert linked_urls(html) == [
            {"url": "https://b.example/1", "kind": "loaded"},
            {"url": "https://b.example/2", "kind": "loaded"},
            {"url": "https://b.example/3", "kind": "loaded"},
            {"url": "https://b.example/4", "kind": "link"},
            {"url": "https://b.example/5", "kind": "link"},
            {"url": "https://b.example/6", "kind": "link"},
        ]

    @pytest.mark.parametrize("html", [
        '<div style="background:\\75 rl(https://b.example/4)">x</div>',
        "<style>p { background: u\\72l(https://b.example/5) }</style>",
    ])
    def test_escaped_css_marks_the_list_incomplete(self, html):
        assert scan_linked_urls(html)[1] is False

    def test_a_long_address_is_cut(self):
        url = "https://a.example/" + "x" * 5000
        assert self._urls(f'<img src="{url}">') == [url[:LINKED_URL_CHARS]]


class TestIssue:
    def test_a_new_link_for_the_same_draft_supersedes_the_live_one(self, configured):
        draft_id, task_id, room = _hold(configured)
        other_id, other_task, other_room = _hold(configured)
        old_token, old = _issue(configured, draft_id, task_id, room)
        kept_token, _ = _issue(configured, other_id, other_task, other_room)
        new_token, new = _issue(configured, draft_id, task_id, room)
        assert secret_links.peek(configured.db_path, old_token) is None
        assert _link_row(configured, old.id)["outcome"] == "superseded"
        assert secret_links.peek(configured.db_path, new_token) == new
        assert secret_links.peek(configured.db_path, kept_token) is not None

    def test_the_live_cap_neither_counts_nor_limits_draft_links(self, configured):
        held = [_hold(configured) for _ in range(secret_links.MAX_LIVE_PER_USER + 2)]
        for draft_id, task_id, room in held:
            _issue(configured, draft_id, task_id, room)
        with db.get_db(configured.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for n in range(secret_links.MAX_LIVE_PER_USER):
                secret_links.issue(conn, user_id="alice", intent="credential",
                                   params={"name": f"name-{n}"}, task_id=1, room_token="r",
                                   ttl_seconds=900)
            with pytest.raises(SecretLinkError) as raised:
                secret_links.issue(conn, user_id="alice", intent="credential",
                                   params={"name": "one-too-many"}, task_id=1, room_token="r",
                                   ttl_seconds=900)
            assert raised.value.reason == "too_many_links"
            # At the cap for asked-for links, a draft link still issues.
            secret_links.issue(conn, user_id="alice", intent="draft_review",
                               params={"draft_id": held[0][0]}, task_id=held[0][1],
                               room_token=held[0][2], ttl_seconds=DAY)

    @pytest.mark.parametrize("params", [{}, {"draft_id": "7"}, {"draft_id": 0}, {"draft_id": True}])
    def test_a_draft_link_needs_a_draft_id(self, configured, params):
        with db.get_db(configured.db_path) as conn, pytest.raises(SecretLinkError) as raised:
            secret_links.issue(conn, user_id="alice", intent="draft_review", params=params,
                               task_id=1, room_token="r", ttl_seconds=DAY)
        assert raised.value.reason == "invalid"

    def test_a_draft_link_carries_no_caution(self, configured):
        _token, link, _draft_id = _held_link(configured)
        assert secret_links.caution(link) is None


class TestTheTtlSetting:
    def _load(self, tmp_path, body):
        path = tmp_path / "config.toml"
        path.write_text(textwrap.dedent(body))
        with collect_problems() as problems:
            config = load_config(path)
        return config, problems

    def test_the_default_is_a_day(self):
        assert Config().email.draft_link_ttl_seconds == DAY

    def test_a_value_in_range_loads(self, tmp_path):
        config, problems = self._load(tmp_path, "[email]\ndraft_link_ttl_seconds = 3600\n")
        assert config.email.draft_link_ttl_seconds == 3600
        assert not [p for p in problems if p["path"] == ("email", "draft_link_ttl_seconds")]

    @pytest.mark.parametrize("raw, expected", [(30, 300), (10 * DAY, 2 * DAY)])
    def test_a_value_out_of_range_is_clamped_with_a_problem(self, tmp_path, raw, expected):
        config, problems = self._load(tmp_path, f"[email]\ndraft_link_ttl_seconds = {raw}\n")
        assert config.email.draft_link_ttl_seconds == expected
        assert [p["kind"] for p in problems
                if p["path"] == ("email", "draft_link_ttl_seconds")] == ["discarded"]
