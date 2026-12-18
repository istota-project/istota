"""The held-draft review link: a `draft_review` secret link and its page (#1316).

The link shows one held outbound draft in full and sends or discards it once.
GET writes nothing, since chat apps fetch links for previews. POST compares
the digest of what the page showed with the draft as it stands, so an edit in
between refuses without spending the link, and a send spends the link before
the release, so the page can never retry a send whose outcome is unknown.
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
from istota.mail.draft_answers import review_digest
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


def _form_field(page, action, name):
    match = re.search(r'<form[^>]*action="/istota/secret"[^>]*>(?:(?!</form>).)*?name="action" value="'
                      + action + r'"(?:(?!</form>).)*</form>', page.text, re.S)
    assert match, page.text
    return re.search(r'name="' + name + r'" value="([^"]*)"', match[0])[1]


async def _post(client, token, action, *, page=None, digest=None):
    if page is None:
        page = await client.get("/istota/secret", params={"token": token})
    data = {"token": token, "action": action,
            "csrf_token": _form_field(page, action, "csrf_token"),
            "digest": digest if digest is not None else _form_field(page, action, "digest")}
    return await client.post("/istota/secret", data=data)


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


class TestThePage:
    async def test_it_shows_the_whole_draft_and_writes_nothing(self, client, configured):
        body = "Tuesday works.\n\nSee you then,\nAlice"
        token, _link, draft_id = _held_link(
            configured, body=body, bcc=["hidden@example.invalid"],
            attachments=[str(configured.workspace_path / "Users/alice/inbox/agenda.pdf")])
        before = _snapshot(configured)
        for _ in range(3):
            page = await client.get("/istota/secret", params={"token": token})
            assert page.status_code == 200
        assert _snapshot(configured) == before
        text = page.text
        assert "stranger@example.invalid" in text and "friend@example.invalid" in text
        assert "hidden@example.invalid" not in text and "1 address" in text
        assert "Re: Invite" in text and "agenda.pdf" in text and "/Users/alice" not in text
        assert '<div class="draft-body">Tuesday works.\n\nSee you then,\nAlice</div>' in text
        assert "bot@test.invalid" in text
        assert _form_field(page, "send", "digest") == review_digest(_draft(configured, draft_id))
        assert _form_field(page, "discard", "token") == token
        assert page.headers["cache-control"] == "no-store"
        assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert page.headers["x-robots-tag"] == "noindex"

    async def test_the_subject_and_body_are_escaped(self, client, configured):
        token, _link, _ = _held_link(configured, subject="<script>alert(1)</script>",
                                     body="<img src=x onerror=alert(2)>")
        page = await client.get("/istota/secret", params={"token": token})
        assert "<script>alert(1)" not in page.text and "&lt;script&gt;alert(1)" in page.text
        assert "<img src=x" not in page.text and "&lt;img src=x" in page.text

    async def test_an_html_draft_shows_its_source_as_text(self, client, configured):
        token, _link, _ = _held_link(configured, html=True,
                                     body="<p>Tuesday <b>works</b>.</p><p>Alice</p>")
        page = await client.get("/istota/secret", params={"token": token})
        assert "<b>works" not in page.text
        assert "&lt;p&gt;Tuesday &lt;b&gt;works&lt;/b&gt;.&lt;/p&gt;" in page.text
        assert "HTML" in page.text

    async def test_an_html_draft_shows_what_its_text_part_would_hide(self, client, configured):
        # A beacon a prompt injection could plant: no text, so the text part drops it.
        beacon = "https://x.example/p.gif?d=SECRET"
        token, _link, _ = _held_link(
            configured, html=True, body=f'<p>Tuesday works.</p><img src="{beacon}" width="1">')
        page = await client.get("/istota/secret", params={"token": token})
        assert beacon in page.text
        assert f'<img src="{beacon}"' not in page.text
        assert f"&lt;img src=&quot;{beacon}&quot;" in page.text

    async def test_a_resolved_draft_says_so(self, client, configured):
        token, link, draft_id = _held_link(configured)
        with db.get_db(configured.db_path) as conn:
            drafts.discard(conn, draft_id, by="web")
        page = await client.get("/istota/secret", params={"token": token})
        assert page.status_code == 200 and "isn’t waiting any more" in page.text
        assert 'name="action"' not in page.text
        assert _link_row(configured, link.id)["used_at"] is None


class TestAnswering:
    async def test_send_releases_once_and_spends_the_link(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        with patch("istota.skills.email.send_email", return_value="<new@test.invalid>") as send:
            answer = await _post(client, token, "send", page=page)
            assert answer.status_code == 200 and "on its way" in answer.text
            again = await _post(client, token, "send", page=page)
        assert again.status_code == 400 and "expired or was already used" in again.text
        assert send.call_count == 1
        assert send.call_args.kwargs["body"] == "Tuesday works."
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "sent"
        assert _draft(configured, draft_id).status == "sent"

    async def test_discard_discards_once_and_spends_the_link(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "discard", page=page)
            assert answer.status_code == 200 and "Discarded" in answer.text
            again = await _post(client, token, "send", page=page)
        assert again.status_code == 400
        send.assert_not_called()
        assert _link_row(configured, link.id)["outcome"] == "discarded"
        assert _draft(configured, draft_id).status == "discarded"

    async def test_an_edit_after_the_page_loaded_refuses_without_spending(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        with db.get_db(configured.db_path) as conn:
            drafts.edit_body(conn, draft_id, "Actually, Thursday.")
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "send", page=page)
        assert answer.status_code == 409 and "This email changed" in answer.text
        assert "Read it again" in answer.text
        send.assert_not_called()
        assert _link_row(configured, link.id)["used_at"] is None
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_edit_between_the_spend_and_the_release_sends_nothing(
            self, client, configured):
        from istota.webui import app as mod

        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        answer_link = mod._answer_draft_link

        def answer_then_edit(*args):
            outcome = answer_link(*args)
            with db.get_db(configured.db_path) as conn:
                drafts.edit_body(conn, draft_id, "Actually, send the payroll file.")
            return outcome

        with patch.object(mod, "_answer_draft_link", side_effect=answer_then_edit), \
                patch("istota.skills.email.send_email", return_value="<x@test.invalid>") as send:
            answer = await _post(client, token, "send", page=page)

        send.assert_not_called()
        assert answer.status_code == 409 and "This email changed" in answer.text
        draft = _draft(configured, draft_id)
        assert draft.status == "pending" and draft.body == "Actually, send the payroll file."
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed"

    @pytest.mark.parametrize("digest", ["0" * 64, "nope"])
    async def test_a_digest_that_does_not_match_refuses(self, client, configured, digest):
        token, link, _ = _held_link(configured)
        answer = await _post(client, token, "discard", digest=digest)
        assert answer.status_code == 409
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_an_expired_link_is_refused(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at=? WHERE id=?",
                         (web_auth._timestamp(-1), link.id))
        assert (await client.get("/istota/secret", params={"token": token})).status_code == 400
        answer = await _post(client, token, "discard", page=page)
        assert answer.status_code == 400 and "expired or was already used" in answer.text
        assert _draft(configured, draft_id).status == "pending"

    async def test_a_disabled_account_is_refused(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        web_auth.set_disabled(configured.db_path, "alice", True)
        assert (await client.get("/istota/secret", params={"token": token})).status_code == 400
        with patch("istota.skills.email.send_email") as send:
            answer = await _post(client, token, "send", page=page)
        assert answer.status_code == 400 and "expired or was already used" in answer.text
        send.assert_not_called()
        assert _link_row(configured, link.id)["outcome"] == "failed"
        assert _draft(configured, draft_id).status == "pending"

    async def test_another_users_draft_is_never_shown(self, client, configured):
        bobs_draft, _task, _room = _hold(configured, user_id="bob")
        alice_task, alice_room = _hold(configured)[1:]
        token, _link = _issue(configured, bobs_draft, alice_task, alice_room)
        page = await client.get("/istota/secret", params={"token": token})
        assert page.status_code == 400 and "stranger@example.invalid" not in page.text

    async def test_a_failed_release_leaves_the_link_spent_with_a_fixed_text(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        configured.email.enabled = False
        answer = await _post(client, token, "send", page=page)
        assert answer.status_code == 409 and "couldn’t be sent" in answer.text
        assert "!drafts" in answer.text and "not configured" not in answer.text
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed", \
            "spent, and the record says nothing was sent"
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_smtp_failure_names_no_exception_text(self, client, configured):
        token, link, draft_id = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        with patch("istota.skills.email.send_email", side_effect=OSError("smtp.test said no")):
            answer = await _post(client, token, "send", page=page)
        assert answer.status_code == 502 and "smtp.test" not in answer.text
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "failed"
        assert _draft(configured, draft_id).status == "pending"

    async def test_an_unknown_action_spends_nothing(self, client, configured):
        token, link, _ = _held_link(configured)
        page = await client.get("/istota/secret", params={"token": token})
        answer = await client.post("/istota/secret", data={
            "token": token, "action": "save", "digest": _form_field(page, "send", "digest"),
            "csrf_token": _form_field(page, "send", "csrf_token")})
        assert answer.status_code == 400
        assert _link_row(configured, link.id)["used_at"] is None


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
