"""The notification-inbox routes.

    GET  /istota/api/notifications/count
    GET  /istota/api/notifications?filter=all|action&limit=50
    POST /istota/api/notifications/{id}/dismiss
    POST /istota/api/notifications/dismiss
    POST /istota/api/notifications/seen

Three properties carry the weight here, and each is a defect this suite exists
to catch rather than a restatement of the handler:

**Auth.** All are `Depends(_require_api_auth)`. A notification body carries
a stranger's subject line and a bot-composed question; an unauthenticated read
of the count alone would still leak how much is waiting on a named user.

**Scoping.** Every query is bound to the *session's* `user_id` and never to a
value from the request. An id belonging to another user gets a 404, not a 403 —
the row's existence is not the other user's business to confirm.

**Derived tab counts.** The panel's two tab labels come from the list response,
not from `/count`: `list_open` returns the post-sweep total, so a label reading
"Needs action (3)" can never sit above a visibly shorter list.
"""

import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from istota import db
from istota.notifications import sources
from istota.config import Config, SiteConfig, UserConfig, WebConfig
from istota.notifications.resolvers import confirmation as confirmation_source

try:
    import authlib  # noqa: F401
    import fastapi  # noqa: F401
    _has_web_deps = True
except ImportError:
    _has_web_deps = False

pytestmark = pytest.mark.skipif(
    not _has_web_deps, reason="web dependencies not installed",
)

if _has_web_deps:
    from httpx import ASGITransport, AsyncClient

ORIGIN = {"origin": "https://example.com"}


@pytest.fixture(autouse=True)
def _registry():
    sources.reset_registry()
    yield
    sources.reset_registry()


def _make_config(tmp_path):
    db_path = tmp_path / "istota.db"
    db.init_db(db_path)
    return Config(
        db_path=db_path,
        workspace_path=tmp_path / "mount",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(display_name="Alice"),
               "bob": UserConfig(display_name="Bob")},
        web=WebConfig(
            enabled=True, port=8766,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="istota-web", oauth2_client_secret="s",
            session_secret_key="test-session-key",
        ),
        bot_name="Istota",
    )


def _patch_app(config):
    import istota.webui.app as mod
    mod._config = config
    mod.app.state.istota_config = config
    mod._oauth = MagicMock()
    mod._oauth.nextcloud = MagicMock()
    return mod.app


async def _login(client, username):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(
        return_value={"user_id": username},
    )
    resp = await client.get("/istota/callback", follow_redirects=False)
    return resp.cookies


@pytest.fixture
async def client(tmp_path):
    config = _make_config(tmp_path)
    app = _patch_app(config)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="https://example.com") as c:
        yield c


def _db_path():
    import istota.webui.app as mod
    return mod._config.db_path


def _held_task(user_id="alice", title="Question", prompt="Shall I proceed?") -> int:
    """A task parked in `pending_confirmation`, with its notification row."""
    with db.get_db(_db_path()) as conn:
        task_id = db.create_task(
            conn, prompt="do the thing", user_id=user_id, source_type="web",
            conversation_token=f"room-{user_id}",
        )
        db.set_task_confirmation(conn, task_id, prompt)
        confirmation_source.write(conn, user_id, task_id=task_id, title=title)
    return task_id


def _bare_row(user_id="alice", *, source="test_source", key="k1",
              title="A thing happened", actionable=False) -> int:
    """A row whose source has no registered resolver.

    Renders from stored text with a `status_note` and a working Dismiss — a row
    nobody can explain is still one the user should be able to clear.
    """
    from istota.notifications.store import write_notification
    with db.get_db(_db_path()) as conn:
        result = write_notification(
            conn, user_id, source=source, dedup_key=key,
            title=title, actionable=actionable,
        )
    return result.notification_id


def _row(notification_id: int):
    with db.get_db(_db_path()) as conn:
        return conn.execute(
            "SELECT * FROM notifications WHERE id = ?", (notification_id,),
        ).fetchone()


# ---------------------------------------------------------------------------
# auth — all four routes
# ---------------------------------------------------------------------------


class TestAuth:
    @pytest.mark.parametrize(("method", "path"), [
        ("GET", "/istota/api/notifications/count"),
        ("GET", "/istota/api/notifications"),
        ("POST", "/istota/api/notifications/1/dismiss"),
        ("POST", "/istota/api/notifications/dismiss"),
        ("POST", "/istota/api/notifications/seen"),
    ])
    async def test_requires_a_session(self, client, method, path):
        resp = await client.request(method, path, headers=ORIGIN, json={"seen": []})
        assert resp.status_code == 401

    async def test_mutations_check_the_origin(self, client):
        """CSRF: the POSTs carry `_verify_origin` like every other mutation.

        A cross-site form POST to `/seen` would silently resolve a user's
        fire-and-forget rows; one to `/dismiss` would clear a held question.
        """
        cookies = await _login(client, "alice")
        nid = _bare_row()
        for path, body in (
            (f"/istota/api/notifications/{nid}/dismiss", None),
            ("/istota/api/notifications/dismiss", {"dismiss": []}),
            ("/istota/api/notifications/seen", {"seen": []}),
        ):
            resp = await client.post(
                path, cookies=cookies, json=body,
                headers={"origin": "https://evil.example"},
            )
            assert resp.status_code == 403, path


# ---------------------------------------------------------------------------
# GET /notifications/count
# ---------------------------------------------------------------------------


class TestCount:
    async def test_empty(self, client):
        cookies = await _login(client, "alice")
        resp = await client.get("/istota/api/notifications/count", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json() == {"open": 0, "actionable": 0, "chat_unread": 0, "push_badge": 0}

    async def test_counts_open_and_actionable(self, client):
        cookies = await _login(client, "alice")
        _held_task()                       # actionable
        _bare_row(key="a", actionable=False)
        resp = await client.get("/istota/api/notifications/count", cookies=cookies)
        assert resp.json() == {"open": 2, "actionable": 1, "chat_unread": 0, "push_badge": 2}

    async def test_scoped_to_the_session_user(self, client):
        cookies = await _login(client, "bob")
        _held_task(user_id="alice")
        _bare_row(user_id="alice", key="a")
        resp = await client.get("/istota/api/notifications/count", cookies=cookies)
        assert resp.json() == {"open": 0, "actionable": 0, "chat_unread": 0, "push_badge": 0}

    async def test_a_dismissed_row_leaves_the_count(self, client):
        cookies = await _login(client, "alice")
        nid = _bare_row()
        await client.post(
            f"/istota/api/notifications/{nid}/dismiss",
            cookies=cookies, headers=ORIGIN,
        )
        resp = await client.get("/istota/api/notifications/count", cookies=cookies)
        assert resp.json()["open"] == 0


# ---------------------------------------------------------------------------
# GET /notifications
# ---------------------------------------------------------------------------


class TestList:
    async def test_empty_payload_shape(self, client):
        cookies = await _login(client, "alice")
        resp = await client.get("/istota/api/notifications", cookies=cookies)
        assert resp.status_code == 200
        assert resp.json() == {"notifications": [], "total_open": 0}

    async def test_renders_a_held_task_with_its_actions(self, client):
        cookies = await _login(client, "alice")
        task_id = _held_task()
        resp = await client.get("/istota/api/notifications", cookies=cookies)
        body = resp.json()
        assert body["total_open"] == 1
        (item,) = body["notifications"]
        assert item["source"] == "confirmation"
        assert item["actionable"] is True
        assert item["object_type"] == "task"
        assert item["object_id"] == str(task_id)
        # The endpoints are the *existing* producer routes, apiFetch-relative.
        # There is deliberately no generic dispatcher: those handlers already own
        # their authorization, and a second gate would be the weaker one.
        assert [(a["id"], a["endpoint"]) for a in item["actions"]] == [
            ("confirm", f"/chat/tasks/{task_id}/confirm"),
            ("discard", f"/chat/tasks/{task_id}/cancel"),
        ]

    async def test_scoped_to_the_session_user(self, client):
        cookies = await _login(client, "bob")
        _held_task(user_id="alice")
        resp = await client.get("/istota/api/notifications", cookies=cookies)
        assert resp.json() == {"notifications": [], "total_open": 0}

    async def test_defaults_to_all_and_filters_to_action(self, client):
        cookies = await _login(client, "alice")
        _held_task()
        _bare_row(key="a")

        default = await client.get("/istota/api/notifications", cookies=cookies)
        assert len(default.json()["notifications"]) == 2

        action = await client.get(
            "/istota/api/notifications?filter=action", cookies=cookies,
        )
        items = action.json()["notifications"]
        assert [i["source"] for i in items] == ["confirmation"]

    async def test_total_open_is_the_unfiltered_post_sweep_count(self, client):
        """`total_open` counts the open set, not the filtered page.

        The client derives both tab labels from this and the returned rows, which
        is what keeps "Needs action (3)" from sitting above a shorter list.
        """
        cookies = await _login(client, "alice")
        _held_task()
        _bare_row(key="a")
        _bare_row(key="b")
        resp = await client.get(
            "/istota/api/notifications?filter=action", cookies=cookies,
        )
        body = resp.json()
        assert len(body["notifications"]) == 1
        assert body["total_open"] == 3

    async def test_limit_bounds_the_page_but_not_the_total(self, client):
        cookies = await _login(client, "alice")
        for n in range(5):
            _bare_row(key=f"k{n}")
        resp = await client.get(
            "/istota/api/notifications?limit=2", cookies=cookies,
        )
        body = resp.json()
        assert len(body["notifications"]) == 2
        assert body["total_open"] == 5

    async def test_a_junk_limit_does_not_blank_the_panel(self, client):
        """A bad `?limit=` must not read to the user as "nothing is waiting".

        The store coerces before it clamps for exactly this reason; the route
        must not undo that by 422-ing on a typed parameter and returning nothing.
        """
        cookies = await _login(client, "alice")
        _bare_row()
        resp = await client.get(
            "/istota/api/notifications?limit=banana", cookies=cookies,
        )
        assert resp.status_code == 200
        assert len(resp.json()["notifications"]) == 1

    async def test_an_unknown_filter_falls_back_to_all(self, client):
        cookies = await _login(client, "alice")
        _bare_row()
        resp = await client.get(
            "/istota/api/notifications?filter=nonsense", cookies=cookies,
        )
        assert resp.status_code == 200
        assert len(resp.json()["notifications"]) == 1

    async def test_a_row_with_no_resolver_still_renders_with_a_note(self, client):
        cookies = await _login(client, "alice")
        _bare_row(title="Something from an older version")
        (item,) = (await client.get(
            "/istota/api/notifications", cookies=cookies,
        )).json()["notifications"]
        assert item["title"] == "Something from an older version"
        assert item["actions"] == []
        assert item["status_note"]

    async def test_the_payload_carries_no_markup_of_its_own(self, client):
        """Attacker-supplied text ships as data and is rendered as a text node.

        A gated email's subject reaches this payload. The panel never uses
        `{@html}`, and the server never pre-renders markup — so what arrives is
        the string, escaped by nothing and injected as nothing.
        """
        cookies = await _login(client, "alice")
        _bare_row(title="<img src=x onerror=alert(1)> [click](http://evil)")
        (item,) = (await client.get(
            "/istota/api/notifications", cookies=cookies,
        )).json()["notifications"]
        assert item["title"] == "<img src=x onerror=alert(1)> [click](http://evil)"
        assert item["link"] is None


# ---------------------------------------------------------------------------
# POST /notifications/{id}/dismiss
# ---------------------------------------------------------------------------


class TestDismiss:
    async def test_dismisses_the_row(self, client):
        cookies = await _login(client, "alice")
        nid = _bare_row()
        resp = await client.post(
            f"/istota/api/notifications/{nid}/dismiss",
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        row = _row(nid)
        assert row["state"] == "dismissed"
        assert row["resolved_by"] == "web"

    async def test_a_second_dismiss_is_a_200(self, client):
        cookies = await _login(client, "alice")
        nid = _bare_row()
        for _ in range(2):
            resp = await client.post(
                f"/istota/api/notifications/{nid}/dismiss",
                cookies=cookies, headers=ORIGIN,
            )
            assert resp.status_code == 200

    async def test_another_users_row_is_a_404_not_a_403(self, client):
        """404, deliberately. A 403 confirms the row exists.

        The whole cross-user story is that the session's `user_id` scopes every
        query — never a value off the request — and the reply must not leak what
        the scoping refused.
        """
        cookies = await _login(client, "bob")
        nid = _bare_row(user_id="alice")
        resp = await client.post(
            f"/istota/api/notifications/{nid}/dismiss",
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 404
        assert _row(nid)["state"] == "open"

    async def test_an_unknown_id_is_a_404(self, client):
        cookies = await _login(client, "alice")
        resp = await client.post(
            "/istota/api/notifications/999999/dismiss",
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# POST /notifications/dismiss
# ---------------------------------------------------------------------------


def _pairs(*ids):
    return {"dismiss": [{"id": n, "updated_at": _row(n)["updated_at"]} for n in ids]}


class TestDismissMany:
    async def _post(self, client, body, username="alice"):
        cookies = await _login(client, username)
        return await client.post("/istota/api/notifications/dismiss", json=body,
                                 cookies=cookies, headers=ORIGIN)

    async def test_closes_what_it_names_and_drops_the_count(self, client):
        a, b, kept = (_bare_row(key=k) for k in "abc")
        resp = await self._post(client, _pairs(a, b))
        assert (resp.status_code, resp.json()) == (200, {"dismissed": 2})
        assert [_row(n)["state"] for n in (a, b, kept)] == ["dismissed", "dismissed", "open"]
        assert _row(a)["resolved_by"] == "web"
        count = await client.get("/istota/api/notifications/count",
                                 cookies=await _login(client, "alice"))
        assert count.json()["open"] == 1

    async def test_a_row_that_fired_again_stays_open(self, client):
        nid = _bare_row()
        body = _pairs(nid)
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE notifications SET updated_at = '2099-01-01T00:00:00.000Z', "
                         "occurrences = 2 WHERE id = ?", (nid,))
        assert (await self._post(client, body)).json() == {"dismissed": 0}
        assert _row(nid)["state"] == "open"

    async def test_another_users_row_is_skipped(self, client):
        mine, theirs = _bare_row(user_id="bob"), _bare_row(user_id="alice")
        resp = await self._post(client, _pairs(mine, theirs), username="bob")
        assert resp.json() == {"dismissed": 1}
        assert _row(theirs)["state"] == "open"

    async def test_a_kept_accounts_row_goes_and_a_closed_one_is_not_rewritten(
        self, client, monkeypatch,
    ):
        from istota.notifications import keepers
        monkeypatch.setattr(keepers, "accounts_kept_by", lambda *a, **k: ["bob"])
        kept, closed = _bare_row(user_id="bob"), _bare_row(key="closed")
        with db.get_db(_db_path()) as conn:
            conn.execute("UPDATE notifications SET state = 'resolved', resolved_by = 'system' "
                         "WHERE id = ?", (closed,))
        assert (await self._post(client, _pairs(kept, closed))).json() == {"dismissed": 1}
        assert _row(kept)["state"] == "dismissed"
        assert _row(closed)["resolved_by"] == "system"

    def test_a_failed_write_raises_and_closes_nothing(self, client):
        """`dismiss` swallows its own. Here that would read as "0 dismissed"."""
        from istota.notifications.store import dismiss_many
        rows = [_bare_row(key=k) for k in "ab"]
        pairs = [(n, _row(n)["updated_at"]) for n in rows]
        with pytest.raises(sqlite3.Error, match="refused"), db.get_db(_db_path()) as conn:
            conn.execute(
                "CREATE TEMP TRIGGER refuse BEFORE UPDATE ON notifications "
                f"WHEN old.id = {rows[1]} BEGIN SELECT RAISE(FAIL, 'refused'); END")
            dismiss_many(conn, "alice", pairs)
        assert [_row(n)["state"] for n in rows] == ["open", "open"]


# ---------------------------------------------------------------------------
# POST /notifications/seen
# ---------------------------------------------------------------------------


class TestSeen:
    async def test_stamps_seen_at(self, client):
        cookies = await _login(client, "alice")
        nid = _bare_row()
        updated_at = _row(nid)["updated_at"]
        resp = await client.post(
            "/istota/api/notifications/seen",
            json={"seen": [{"id": nid, "updated_at": updated_at}]},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        row = _row(nid)
        assert row["seen_at"]
        # Object-backed, so seeing it does not close it — an item you have seen
        # and not acted on still needs you.
        assert row["state"] == "open"

    async def test_another_users_id_is_skipped_without_erroring(self, client):
        """A partial batch is not worth failing a panel open over."""
        cookies = await _login(client, "bob")
        mine = _bare_row(user_id="bob", key="mine")
        theirs = _bare_row(user_id="alice", key="theirs")
        resp = await client.post(
            "/istota/api/notifications/seen",
            json={"seen": [
                {"id": mine, "updated_at": _row(mine)["updated_at"]},
                {"id": theirs, "updated_at": _row(theirs)["updated_at"]},
            ]},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        assert _row(mine)["seen_at"]
        assert _row(theirs)["seen_at"] is None

    async def test_an_empty_batch_is_accepted(self, client):
        cookies = await _login(client, "alice")
        resp = await client.post(
            "/istota/api/notifications/seen", json={"seen": []},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200

    @pytest.mark.parametrize("route", ["seen", "dismiss"])
    async def test_a_malformed_body_is_a_422(self, client, route):
        """Both routes that take rows as the panel drew them read one body."""
        cookies = await _login(client, "alice")
        for body in (
            {"seen": "everything"},
            {"seen": [1, 2, 3]},
            ["nope"],
            # `bool` is an `int` subclass, so an unguarded isinstance check
            # would take `True` as the id 1 and stamp somebody's first row.
            {"seen": [{"id": True, "updated_at": "x"}]},
            {"seen": [{"id": False, "updated_at": "x"}]},
            # The version is compared as a string against the stored column; a
            # number would never match and would silently never resolve.
            {"seen": [{"id": 1, "updated_at": 5}]},
            {"seen": [{"id": 1, "updated_at": None}]},
            {"seen": [{"id": "1", "updated_at": "x"}]},
            {"seen": [{"updated_at": "x"}]},
            {"seen": [None]},
            {"seen": [{"id": 2**63, "updated_at": "x"}]},
            {"seen": [{"id": n, "updated_at": "x"} for n in range(1, 502)]},
        ):
            if isinstance(body, dict):
                body = {route: body["seen"]}
            resp = await client.post(
                f"/istota/api/notifications/{route}", json=body,
                cookies=cookies, headers=ORIGIN,
            )
            assert resp.status_code == 422, body

    async def test_a_non_json_body_is_a_400(self, client):
        cookies = await _login(client, "alice")
        resp = await client.post(
            "/istota/api/notifications/seen", content=b"not json",
            cookies=cookies, headers={**ORIGIN, "content-type": "application/json"},
        )
        assert resp.status_code == 400

    def test_the_batch_cap_covers_everything_the_panel_can_render(self):
        """The route's cap is restated, not imported — so pin the tie.

        `list_open` clamps its render limit to `LIVENESS_SCAN_MAX`, so a cap
        below that number would refuse a batch an honest client did render.
        """
        from istota.notifications.store import LIVENESS_SCAN_MAX
        from istota.webui.app import _SEEN_BATCH_MAX
        assert _SEEN_BATCH_MAX >= LIVENESS_SCAN_MAX

    async def test_an_oversized_version_string_is_a_422(self, client):
        """The one field on this write path with no shape of its own.

        `updated_at` is only ever compared against `db.iso_utc_now()`, which is
        24 characters, so a longer value cannot match any stored row — it is not
        a timestamp, it is an unbounded string arriving at a write path.
        """
        cookies = await _login(client, "alice")
        resp = await client.post(
            "/istota/api/notifications/seen",
            json={"seen": [{"id": 1, "updated_at": "x" * 5000}]},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 422

    async def test_a_real_timestamp_fits_the_version_cap(self, client):
        """The cap must not refuse the value the store actually writes."""
        from istota import db as _db
        from istota.webui.app import _SEEN_VERSION_MAX_CHARS
        assert len(_db.iso_utc_now()) <= _SEEN_VERSION_MAX_CHARS

        cookies = await _login(client, "alice")
        nid = _bare_row()
        resp = await client.post(
            "/istota/api/notifications/seen",
            json={"seen": [{"id": nid, "updated_at": _row(nid)["updated_at"]}]},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 200
        assert _row(nid)["seen_at"]

    async def test_the_batch_is_bounded(self, client):
        """A client cannot post an unbounded id list at the write path."""
        cookies = await _login(client, "alice")
        resp = await client.post(
            "/istota/api/notifications/seen",
            json={"seen": [{"id": n, "updated_at": "x"} for n in range(5000)]},
            cookies=cookies, headers=ORIGIN,
        )
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# A WhatsApp number on hold (#1384)
# ---------------------------------------------------------------------------


class TestAWhatsAppNumberOnHold:
    def _hold(self, user_id="alice"):
        from istota.transport.whatsapp import holds
        from istota.transport.whatsapp._types import WhatsAppUserIdentity

        def wrote(key):
            return WhatsAppUserIdentity(
                bsuid="", wa_id=None, username=None, jid="15551234567@s.whatsapp.net",
                lid="100000000000042@lid", key=key,
            )

        with db.get_db(_db_path()) as conn:
            db.set_whatsapp_binding(conn, user_id, bootstrap_phone_number="+15551234567")
            db.latch_whatsapp_jid(conn, user_id, jid="15551234567@s.whatsapp.net")
            holds.note_account(conn, user_id, wrote("a" * 64))
            holds.note_account(conn, user_id, wrote("b" * 64))
            return db.get_whatsapp_binding(conn, user_id).hold_id

    def _binding(self, user_id="alice"):
        with db.get_db(_db_path()) as conn:
            return db.get_whatsapp_binding(conn, user_id)

    async def test_the_bell_offers_it_and_the_button_ends_it(self, client):
        hold_id = self._hold()
        cookies = await _login(client, "alice")
        (row,) = (await client.get("/istota/api/notifications", cookies=cookies)).json()[
            "notifications"]
        (action,) = [a for a in row["actions"] if a["method"] == "POST"]
        assert action["endpoint"] == f"/settings/whatsapp/hold/{hold_id}/confirm"
        assert "15551234567" not in str(row)

        resp = await client.post(
            f"/istota/api{action['endpoint']}", cookies=cookies, headers=ORIGIN,
        )

        assert resp.status_code == 200
        assert (self._binding().held_at, self._binding().identity_key) == (None, "b" * 64)
        listed = await client.get("/istota/api/notifications", cookies=cookies)
        assert listed.json()["notifications"] == []

    async def test_only_its_own_user_and_only_the_account_shown(self, client):
        hold_id = self._hold()
        path = f"/istota/api/settings/whatsapp/hold/{hold_id}/confirm"
        assert (await client.post(path, headers=ORIGIN)).status_code == 401
        bob = await _login(client, "bob")
        assert (await client.post(path, cookies=bob, headers=ORIGIN)).status_code == 404

        client.cookies.clear()
        alice = await _login(client, "alice")
        evil = {"origin": "https://evil.example"}
        assert (await client.post(path, cookies=alice, headers=evil)).status_code == 403
        old = await client.post(
            "/istota/api/settings/whatsapp/hold/an-older-one/confirm",
            cookies=alice, headers=ORIGIN,
        )
        assert old.status_code == 409
        assert self._binding().held_at
