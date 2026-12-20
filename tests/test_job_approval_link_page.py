"""A `job_approval` secret link's signed-out view and its one decision (#1336).

The link opens the `/secret` page, which reads one scheduled job's open declared
requests from `GET /istota/public/api/job-approval` and approves or denies all of
them once through the POST. The GET writes nothing, since chat apps fetch links for
previews. The POST re-checks, under the write lock, that the set and the job's text
are what the page showed (`set_digest`) and what the link was issued for, and decides
through `egress.decide_declared`, the write Settings and the chat card make. A runtime
refusal is never in the set.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db
from istota.cron_loader import CronJob, content_digest, sync_cron_jobs_to_db
from istota.notifications.resolvers import egress_refused
from istota.rooms import egress
from istota.webui import secret_links
from tests import test_draft_review_links as draft_links
from tests.support.rooms import plain_talk_room
from tests.test_draft_review_links import ORIGIN, _assert_public_headers, _headers

# The draft review link's app and config, shared rather than copied.
_cheap_password_hash = draft_links._cheap_password_hash
configured = draft_links.configured
client = draft_links.client

USER = "alice"
NAME = "release-watch"
SUBJECT = f"cron:{NAME}"
HOST = "github.com"
OTHER = "pypi.org"
PAGE_HOST = "page-chose.example.net"
VIEW = "/istota/public/api/job-approval"
LOOKUP = "/istota/public/api/secret-link"
DAY = 86400
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def skills(monkeypatch):
    """The browse skill as an `external` one this user may use, at the loader's seam.

    The loader, not `settings_http`: `egress_routes` binds that name at import, so a
    patch there taken in by a first import would outlive this test."""
    monkeypatch.setattr(
        "istota.skills._loader.usable_external_skills",
        lambda config, user_id: {"browse": SimpleNamespace(egress="external")},
    )


def _job(**fields) -> CronJob:
    fields.setdefault("name", NAME)
    fields.setdefault("cron", "0 9 * * 1")
    fields.setdefault("prompt", "check releases")
    fields.setdefault("reach", "full")
    fields.setdefault("egress", (HOST, OTHER, "skill:browse"))
    return CronJob(**fields)


def _file(config, *, user_id=USER, **fields):
    """The sync filing the job's declared requests, and the bell row it raises."""
    with db.get_db(config.db_path) as conn:
        sync_cron_jobs_to_db(
            conn, user_id, [_job(**fields)],
            ceiling=config.security.scheduled_job_max_unapproved,
            file_digest=content_digest(repr(fields)),
        )
        egress_refused.write(conn, user_id, SUBJECT)


def _runtime_refusal(config, host=PAGE_HOST):
    with db.get_db(config.db_path) as conn:
        egress.record_log(conn, USER, SUBJECT, [("connect", host)])


def _issue(config, *, user_id=USER, set_digest=None, ttl=DAY):
    with db.get_db(config.db_path) as conn:
        if set_digest is None:
            set_digest = egress.job_approval_digest(conn, user_id, SUBJECT)
        room = plain_talk_room(conn, user_id).canonical
        task_id = db.create_task(conn, user_id=user_id, source_type="talk",
                                 prompt="add a weekly job", conversation_token=room)
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        return secret_links.issue(
            conn, user_id=user_id, intent="job_approval",
            params={"subject": SUBJECT, "set_digest": set_digest},
            task_id=task_id, room_token=room, ttl_seconds=ttl,
        )


def _filed_link(config, **fields):
    _file(config, **fields)
    return _issue(config)


def _link_row(config, link_id):
    with db.get_db(config.db_path) as conn:
        return dict(conn.execute("SELECT * FROM secret_links WHERE id=?", (link_id,)).fetchone())


def _grants(config, user_id=USER):
    with db.get_db(config.db_path) as conn:
        return {
            (row["entry"].split(":")[0] if row["entry"].startswith(("open:", "public:"))
             else row["entry"]): row["decided_via"]
            for row in conn.execute(
                "SELECT entry, decided_via FROM egress_grants WHERE user_id=? AND subject=?",
                (user_id, SUBJECT),
            )
        }


def _refused(config):
    with db.get_db(config.db_path) as conn:
        return {row["entry"]: bool(row["dismissed"])
                for row in egress.list_refused(conn, USER, SUBJECT)}


def _bell_open(config):
    with db.get_db(config.db_path) as conn:
        row = conn.execute(
            "SELECT resolved_at FROM notifications WHERE user_id=? AND source=?",
            (USER, egress_refused.SOURCE),
        ).fetchone()
    return row is not None and row["resolved_at"] is None


def _digest(config):
    with db.get_db(config.db_path) as conn:
        return egress.job_approval_digest(conn, USER, SUBJECT)


def _snapshot(config):
    with db.get_db(config.db_path) as conn:
        return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                for table in ("secret_links", "egress_refused", "egress_grants", "notifications",
                              "scheduled_jobs")}


async def _view(client, token):
    return await client.get(VIEW, params={"token": token})


async def _post(client, token, action, *, view=None, set_digest=None):
    view = view if view is not None else await _view(client, token)
    if set_digest is None:
        set_digest = view.json()["job_approval"]["set_digest"]
    return await client.post(VIEW, json={"token": token, "action": action, "set_digest": set_digest},
                             headers=_headers(view))


def _dead_shape(response):
    answer = response.json()
    answer.pop("csrf", None)
    return response.status_code, answer


class TestTheView:
    async def test_it_shows_the_job_and_its_set_and_writes_nothing(self, client, configured):
        token, _link = _filed_link(configured)
        _runtime_refusal(configured)
        before = _snapshot(configured)
        for _ in range(3):
            view = await _view(client, token)
            assert view.status_code == 200, view.text
        assert _snapshot(configured) == before
        answer = view.json()
        assert answer["state"] == "pending" and answer["bot_name"] == "Ada" and answer["csrf"]
        shown = answer["job_approval"]
        assert shown["name"] == NAME and shown["cron"] == "0 9 * * 1"
        assert shown["next_run_at"]
        assert shown["entries"] == sorted([HOST, OTHER, "open", "skill:browse"])
        assert PAGE_HOST not in view.text, "a runtime refusal is never in the set"
        assert shown["job"]["prompt"] == "check releases"
        assert shown["job"]["hidden_characters"] is False
        assert shown["job"]["publish_shared_kv_trusted"] is False
        assert shown["job"]["mail_posture_effective"] == "owner"
        assert shown["job"]["mail_posture_default"] == "owner"
        assert shown["unbounded"] == ["browse"]
        assert shown["reach"] == "open"
        assert shown["set_digest"] == _digest(configured)
        assert re.fullmatch(r"[A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2}, \d{2}:\d{2} UTC", answer["expires"])
        assert token not in view.text
        _assert_public_headers(view)

    async def test_hidden_characters_in_the_job_text_are_spelled_out(self, client, configured):
        token, _link = _filed_link(configured, prompt="check​releases")
        shown = (await _view(client, token)).json()["job_approval"]
        assert shown["job"]["prompt"] == "check\\u{200b}releases"
        assert shown["job"]["hidden_characters"] is True

    async def test_a_set_with_no_raised_reach_has_none(self, client, configured):
        token, _link = _filed_link(configured, reach=None, egress=(HOST,))
        shown = (await _view(client, token)).json()["job_approval"]
        assert shown["entries"] == [HOST]
        assert shown["reach"] is None and shown["unbounded"] == []

    async def test_a_set_decided_elsewhere_says_so_without_spending(self, client, configured):
        token, link = _filed_link(configured)
        with db.get_db(configured.db_path) as conn:
            for entry in egress.open_declared(conn, USER, SUBJECT):
                egress.dismiss_refused(conn, USER, SUBJECT, entry)
        view = await _view(client, token)
        assert view.status_code == 200 and view.json()["state"] == "decided"
        assert "job_approval" not in view.json()
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_another_accounts_session_is_refused(self, client, configured, monkeypatch):
        from istota.webui import app as mod

        async def signed_in_as(_request):
            return "bob"

        monkeypatch.setattr(mod, "_secret_link_signed_in_as", signed_in_as)
        token, link = _filed_link(configured)
        view = await _view(client, token)
        assert view.status_code == 403 and view.json()["state"] == "other_account"
        assert HOST not in view.text
        answer = await client.post(VIEW, headers=_headers(view), json={
            "token": token, "action": "approve", "set_digest": _digest(configured)})
        assert answer.status_code == 403 and _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_the_secret_link_lookup_names_the_intent(self, client, configured):
        token, _link = _filed_link(configured)
        lookup = await client.get(LOOKUP, params={"token": token})
        assert lookup.status_code == 200
        assert lookup.json()["state"] == "live" and lookup.json()["intent"] == "job_approval"


class TestEveryDeadLinkIsOneAnswer:
    async def _dead(self, client, token):
        view = await _view(client, token)
        assert view.status_code == 404 and view.json()["state"] == "dead"
        assert HOST not in view.text and NAME not in view.text
        _assert_public_headers(view)
        return _dead_shape(view)

    async def test_each_dead_case_answers_alike(self, client, configured):
        guessed = await self._dead(client, "A" * 43)
        shapes = []

        token, link = _filed_link(configured)
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE secret_links SET expires_at='2000-01-01T00:00:00Z' WHERE id=?",
                         (link.id,))
        shapes.append(await self._dead(client, token))

        token, link = _issue(configured)
        with db.get_db(configured.db_path) as conn:
            secret_links.spend(conn, link.id, "approved")
        shapes.append(await self._dead(client, token))

        superseded, _old = _issue(configured)
        _issue(configured)
        shapes.append(await self._dead(client, superseded))

        assert shapes == [guessed] * len(shapes)

    async def test_an_account_changed_since_issue_is_dead(self, client, configured):
        token, _link = _filed_link(configured)
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE web_auth_identities SET disabled=1 WHERE user_id=?", (USER,))
        assert await self._dead(client, token) == await self._dead(client, "A" * 43)

    async def test_a_room_that_gained_a_member_is_dead(self, client, configured):
        token, link = _filed_link(configured)
        with db.get_db(configured.db_path) as conn:
            db.add_room_member(conn, link.room_token, "bob", acknowledged=True)
        assert await self._dead(client, token) == await self._dead(client, "A" * 43)
        assert _link_row(configured, link.id)["used_at"] is None, "a view writes nothing"

    async def test_a_deleted_job_is_dead(self, client, configured):
        token, _link = _filed_link(configured)
        with db.get_db(configured.db_path) as conn:
            conn.execute("DELETE FROM scheduled_jobs WHERE user_id=?", (USER,))
        await self._dead(client, token)

    async def test_a_set_the_link_was_not_issued_for_is_dead(self, client, configured):
        """A later edit the next notice has not superseded yet: the link decides only
        the set it was issued for."""
        token, link = _filed_link(configured)
        _file(configured, egress=(HOST, OTHER, "skill:browse", "example.org"))
        await self._dead(client, token)
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_another_intent_is_dead(self, client, configured):
        _file(configured)
        with db.get_db(configured.db_path) as conn:
            room = db.create_web_chat_room(conn, USER, "general").token
            task_id = db.create_task(conn, user_id=USER, source_type="web", prompt="p",
                                     conversation_token=room)
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            token, _link = secret_links.issue(
                conn, user_id=USER, intent="credential", params={"name": "probe"},
                task_id=task_id, room_token=room, ttl_seconds=DAY)
        await self._dead(client, token)


class TestApprove:
    async def test_it_grants_exactly_the_set_and_spends_the_link(self, client, configured):
        token, link = _filed_link(configured)
        _runtime_refusal(configured)
        response = await _post(client, token, "approve")
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "approved"
        assert _grants(configured) == {HOST: "link", OTHER: "link", "skill:browse": "link",
                                       "open": "link"}
        row = _link_row(configured, link.id)
        assert row["used_at"] is not None and row["outcome"] == "approved"
        assert _refused(configured) == {PAGE_HOST: False}, "the runtime refusal still asks"
        assert _bell_open(configured), "the bell stays while the runtime refusal asks"
        again = await _view(client, token)
        assert again.status_code == 404 and again.json()["state"] == "dead"

    async def test_a_settled_job_closes_its_bell_row(self, client, configured):
        token, _link = _filed_link(configured)
        assert _bell_open(configured)
        response = await _post(client, token, "approve")
        assert response.status_code == 200, response.text
        assert not _bell_open(configured)

    async def test_a_second_post_finds_the_link_spent(self, client, configured):
        token, _link = _filed_link(configured)
        view = await _view(client, token)
        assert (await _post(client, token, "approve", view=view)).status_code == 200
        second = await _post(client, token, "deny", view=view)
        assert second.status_code == 404 and second.json()["state"] == "dead"
        assert set(_grants(configured)) == {HOST, OTHER, "skill:browse", "open"}


class TestDeny:
    async def test_it_dismisses_the_set_and_spends_the_link(self, client, configured):
        token, link = _filed_link(configured)
        _runtime_refusal(configured)
        response = await _post(client, token, "deny")
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "denied"
        assert _grants(configured) == {}
        assert _refused(configured) == {HOST: True, OTHER: True, "skill:browse": True,
                                        "open": True, PAGE_HOST: False}
        row = _link_row(configured, link.id)
        assert row["outcome"] == "denied"


class TestRefusalsSpendNothing:
    async def test_a_digest_that_does_not_match_is_changed(self, client, configured):
        token, link = _filed_link(configured)
        response = await _post(client, token, "approve", set_digest="0" * 64)
        assert response.status_code == 409 and response.json()["state"] == "changed"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_a_set_changed_between_view_and_post_is_changed(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        _file(configured, egress=(HOST, OTHER, "skill:browse", "example.org"))
        response = await _post(client, token, "approve", view=view)
        assert response.status_code == 409 and response.json()["state"] == "changed"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_a_job_text_changed_between_view_and_post_is_changed(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        _file(configured, prompt="check releases and post them somewhere")
        response = await _post(client, token, "approve", view=view)
        assert response.status_code == 409 and response.json()["state"] == "changed"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_a_set_decided_elsewhere_is_decided(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        with db.get_db(configured.db_path) as conn:
            for entry in egress.open_declared(conn, USER, SUBJECT):
                egress.dismiss_refused(conn, USER, SUBJECT, entry)
        response = await _post(client, token, "approve", view=view)
        assert response.status_code == 409 and response.json()["state"] == "decided"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_an_endpoint_the_deployment_does_not_allow_is_refused(self, client, configured):
        """The host before it in the set is not granted either: one transaction."""
        token, link = _filed_link(configured, reach=None, egress=(HOST, "zz.example.com:8443"))
        response = await _post(client, token, "approve")
        assert response.status_code == 400 and response.json()["state"] == "refused"
        assert response.json()["message"].startswith("That address is not one this deployment allows")
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}
        assert _refused(configured) == {HOST: False, "zz.example.com:8443": False}

    async def test_a_post_for_a_set_the_link_was_not_issued_for_is_dead(self, client, configured):
        """The page's digest can match the rows and still not be the link's: the link
        decides only the set it was issued for."""
        _file(configured)
        token, link = _issue(configured, set_digest="f" * 64)
        view = await _view(client, token)
        assert view.status_code == 404
        response = await client.post(VIEW, headers=_headers(view), json={
            "token": token, "action": "approve", "set_digest": _digest(configured)})
        assert response.status_code == 404 and response.json()["state"] == "dead"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    async def test_a_room_no_longer_private_spends_the_link_failed(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        with db.get_db(configured.db_path) as conn:
            db.add_room_member(conn, link.room_token, "bob", acknowledged=True)
        response = await _post(client, token, "approve", view=view)
        assert response.status_code == 404 and response.json()["state"] == "dead"
        assert _link_row(configured, link.id)["outcome"] == "failed"
        assert _grants(configured) == {}

    async def test_an_account_changed_since_issue_spends_the_link_failed(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        with db.get_db(configured.db_path) as conn:
            conn.execute("UPDATE web_auth_identities SET disabled=1 WHERE user_id=?", (USER,))
        response = await _post(client, token, "approve", view=view)
        assert response.status_code == 404 and response.json()["state"] == "dead"
        assert _link_row(configured, link.id)["outcome"] == "failed"
        assert _grants(configured) == {}


class TestTheRequestGuards:
    async def test_the_csrf_token_is_required(self, client, configured):
        token, link = _filed_link(configured)
        await _view(client, token)
        response = await client.post(VIEW, headers=ORIGIN, json={
            "token": token, "action": "approve", "set_digest": _digest(configured)})
        assert response.status_code == 403 and response.json()["state"] == "expired"
        assert _link_row(configured, link.id)["used_at"] is None

    async def test_the_origin_is_required(self, client, configured):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        headers = {**_headers(view), "Origin": "https://elsewhere.example.net"}
        response = await client.post(VIEW, headers=headers, json={
            "token": token, "action": "approve", "set_digest": _digest(configured)})
        assert response.status_code == 403 and response.json()["state"] == "forbidden"
        assert _link_row(configured, link.id)["used_at"] is None
        assert _grants(configured) == {}

    @pytest.mark.parametrize("body", [
        {"token": "T", "action": "<b>marker-7731</b>", "set_digest": "0" * 64},
        {"token": "T", "action": "approve", "set_digest": "0" * 64, "extra": "marker-7731"},
        {"token": "T", "action": "approve"},
    ])
    async def test_a_refused_body_is_one_fixed_state(self, client, configured, body):
        token, link = _filed_link(configured)
        view = await _view(client, token)
        body = {key: (token if value == "T" else value) for key, value in body.items()}
        response = await client.post(VIEW, headers=_headers(view), json=body)
        assert response.status_code == 400
        assert response.json()["state"] in ("invalid_request",)
        assert "marker-7731" not in response.text and token not in response.text
        assert _link_row(configured, link.id)["used_at"] is None


class TestTheUnboundedSkillsAgree:
    def test_the_server_and_the_page_name_the_same_skills(self):
        text = (REPO / "web/src/lib/settings/jobState.ts").read_text()
        found = re.search(r"UNBOUNDED_SKILLS[^=]*=\s*new Set\(\[([^\]]*)\]\)", text)
        assert found, "jobState.ts no longer declares UNBOUNDED_SKILLS"
        page = {name.strip().strip("'\"") for name in found.group(1).split(",") if name.strip()}
        assert page == set(egress.UNBOUNDED_SKILLS)
