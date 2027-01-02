"""Settings > Email > Aliases' backend, over the real store.

What matters: only a user's own aliases and mail answer, an admin's session gets no
others; every write needs an origin; every route refuses with catch-all mode off; and a
listing carries no mail, since the bodies are a stranger's words.
"""

import logging
from unittest.mock import AsyncMock

import pytest

from istota import db
from istota.mail import aliases
from istota.webui import alias_routes
from tests.test_web_app import app, client, config  # noqa: F401 -- shared fixtures

BASE = "/istota/api/settings/aliases"
ORIGIN = {"Origin": "https://example.com"}
CANARY = "canary-body-value"


async def login(http, user):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user})
    response = await http.get("/istota/callback", follow_redirects=False)
    assert response.status_code in (302, 303, 307), response.text


@pytest.fixture
def mode(config):  # noqa: F811
    config.email.bot_email = "istota@bot.example.com"
    config.email.catchall_domain = True
    config.admin_users = {"alice"}
    return config


@pytest.fixture
async def admin(client, mode):  # noqa: F811
    """Alice, who is the install's admin, so that every scoping test asks as one."""
    await login(client, "alice")
    return client


def _mint(config, user="alice", service="shop", **fields):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return aliases.mint_alias(conn, config, user, service, **fields)


def _file(config, alias, sender="news@shop.example.com", *, subject="Hello", body="Text", **fields):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return aliases.file_message(
            conn, config, alias, sender=sender, subject=subject, body=body, **fields)


def _sql(config, statement, *values):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [tuple(row) for row in conn.execute(statement, values)]


def _status(config, alias):  # noqa: F811
    return _sql(config, "SELECT status FROM email_aliases WHERE id = ?", alias.id)[0][0]


def _every_route(alias_id):
    return [
        ("GET", BASE, None),
        ("POST", BASE, {"label": "Shop", "notify": True}),
        ("GET", f"{BASE}/{alias_id}/messages", None),
        ("POST", f"{BASE}/{alias_id}/revoke", None),
        ("POST", f"{BASE}/{alias_id}/restore", None),
    ]


class TestOwnRowsOnly:
    async def test_another_users_alias_reads_as_a_missing_one_even_to_an_admin(self, admin, mode):
        live, off = _mint(mode, "bob"), _mint(mode, "bob")
        _file(mode, live, body=CANARY)
        with db.get_db(mode.db_path) as conn:
            aliases.revoke_alias(conn, "bob", off.id)
        missing = await admin.get(f"{BASE}/999999/messages")
        assert missing.status_code == 404
        for alias in (live, off):
            for method, path, body in _every_route(alias.id)[2:]:
                answer = await admin.request(method, path, json=body, headers=ORIGIN)
                assert (answer.status_code, answer.json()) == (404, missing.json()), path
        assert (_status(mode, live), _status(mode, off)) == ("live", "revoked")

    @pytest.mark.parametrize("target", ["x1", "9" * 40, "-1", "%31%20"])
    async def test_an_id_that_is_none_is_a_missing_one(self, admin, target):
        for method, path, body in _every_route(target)[2:]:
            answer = await admin.request(method, path, json=body, headers=ORIGIN)
            assert answer.status_code == 404, path

    async def test_the_listing_has_no_other_users_alias_or_sender(self, admin, mode):
        mine, theirs = _mint(mode), _mint(mode, "bob", "bank")
        _file(mode, mine)
        _file(mode, theirs, "a@elsewhere.example.org")
        answer = (await admin.get(BASE)).json()
        assert answer["send_as"] == "off"
        rows = answer["aliases"]
        assert [(row["id"], row["sender_domains"]) for row in rows] == [(mine.id, ["shop.example.com"])]

    async def test_no_parameter_names_a_user(self, admin, mode):
        theirs = _mint(mode, "bob")
        for query in ("user=bob", "user_id=bob", "all=1"):
            assert (await admin.get(f"{BASE}?{query}")).json()["aliases"] == []
        made = await admin.post(BASE, json={"label": "Shop", "notify": True, "user_id": "bob"}, headers=ORIGIN)
        assert made.status_code == 200
        assert _sql(mode, "SELECT user_id FROM email_aliases WHERE id != ?", theirs.id) == [("alice",)]

    async def test_another_users_message_id_opens_nothing_of_theirs(self, admin, mode):
        mine, theirs = _mint(mode), _mint(mode, "bob")
        _file(mode, mine, body="first")
        their_id = _file(mode, theirs, body=CANARY)
        _file(mode, mine, body="second")
        # The one place a message id is taken: older than this one, in the caller's alias.
        answer = await admin.get(f"{BASE}/{mine.id}/messages?before={their_id}")
        assert [m["body"] for m in answer.json()["messages"]] == ["first"]
        assert CANARY not in answer.text
        assert (await admin.get(f"{BASE}/{theirs.id}/messages?before={their_id + 1}")).status_code == 404


class TestTheGate:
    async def test_no_session_is_refused(self, client, mode):  # noqa: F811
        alias = _mint(mode)
        for method, path, body in _every_route(alias.id):
            answer = await client.request(method, path, json=body, headers=ORIGIN)
            assert answer.status_code == 401, path
        assert _status(mode, alias) == "live"

    async def test_every_write_needs_an_origin(self, admin, mode):
        alias = _mint(mode)
        for method, path, body in _every_route(alias.id):
            if method == "POST":
                answer = await admin.request(
                    method, path, json=body, headers={"Origin": "https://elsewhere.example.org"})
                assert answer.status_code == 403, path
        assert _sql(mode, "SELECT id, status FROM email_aliases") == [(alias.id, "live")]

    async def test_every_route_refuses_with_the_mode_off(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias, body=CANARY)
        mode.email.catchall_domain = False
        for method, path, body in _every_route(alias.id):
            answer = await admin.request(method, path, json=body, headers=ORIGIN)
            assert answer.status_code == 409, path
            assert answer.json()["error"] == "catchall_off"
            assert answer.json()["detail"] == "catch-all mode is off"
            assert answer.headers["cache-control"] == "no-store"
        assert _sql(mode, "SELECT id, status FROM email_aliases") == [(alias.id, "live")]


class TestTheListing:
    async def test_a_row_says_what_the_card_shows_and_no_mail(self, admin, mode):
        alias = _mint(mode, label="Corner shop")
        _file(mode, alias, "a@one.example.com", subject=CANARY, body=CANARY)
        _file(mode, alias, "b@two.example.com")
        answer = await admin.get(BASE)
        assert answer.headers["cache-control"] == "no-store"
        assert CANARY not in answer.text and "a@one" not in answer.text
        [row] = answer.json()["aliases"]
        assert row.pop("created_at") and row.pop("last_received_at")
        assert row == {
            "id": alias.id, "alias": alias.alias, "label": "Corner shop", "service": "shop",
            "purpose": "notify", "status": "live", "received_count": 2,
            "sender_domains": ["two.example.com", "one.example.com"], "sender_domain_count": 2,
            "credential": None,
        }

    async def test_a_signup_alias_names_its_credential(self, admin, mode):
        _mint(mode, service="corner-shop")
        _sql(mode, "UPDATE email_aliases SET purpose = 'signup'")
        [row] = (await admin.get(BASE)).json()["aliases"]
        assert (row["purpose"], row["credential"]) == ("signup", "generated_corner_shop")

    async def test_the_domains_are_capped_and_counted(self, admin, mode):
        alias = _mint(mode)
        for n in range(25):
            _file(mode, alias, f"a@d{n}.example.com")
        [row] = (await admin.get(BASE)).json()["aliases"]
        assert row["sender_domains"][0] == "d24.example.com"
        assert (len(row["sender_domains"]), row["sender_domain_count"]) == (20, 25)


class TestMaking:
    async def _make(self, http, label, **body):
        return await http.post(BASE, json={"label": label, "notify": True, **body}, headers=ORIGIN)

    async def test_the_label_is_kept_and_gives_the_service(self, admin, mode):
        answer = await self._make(admin, "  Mietek's  Corner Shop ")
        assert answer.status_code == 200
        row = answer.json()["alias"]
        assert (row["label"], row["service"], row["purpose"]) == (
            "Mietek's Corner Shop", "mietek-s-corner-shop", "notify")
        assert row["alias"].endswith("@bot.example.com")

    async def test_mail_nobody_wants_to_hear_of_is_not_kept(self, admin, mode):
        assert (await self._make(admin, "Shop", notify=False)).json()["alias"]["purpose"] == "discard"

    @pytest.mark.parametrize("label", ["", "   ", None, 7, ["Shop"], "x" * 201])
    async def test_a_label_that_will_not_do_is_said_beside_the_field(self, admin, mode, label):
        answer = await self._make(admin, label)
        assert (answer.status_code, answer.json()["field"]) == (400, "label")
        assert _sql(mode, "SELECT * FROM email_aliases") == []

    @pytest.mark.parametrize("notify", [None, "yes", 1])
    async def test_the_choice_has_to_be_one(self, admin, notify):
        assert (await self._make(admin, "Shop", notify=notify)).status_code == 400

    @pytest.mark.parametrize("raw, status", [
        (b"", 400), (b"[]", 400), (b"{", 400), (b'{"label": "' + b"x" * 20000 + b'"}', 413),
    ])
    async def test_a_body_that_cannot_be_read(self, admin, raw, status):
        answer = await admin.post(BASE, content=raw, headers=ORIGIN)
        assert answer.status_code == status

    async def test_the_users_limit(self, admin, mode):
        mode.email.alias.max_aliases_per_user = 1
        assert (await self._make(admin, "One")).status_code == 200
        answer = await self._make(admin, "Two")
        assert (answer.status_code, answer.json()["error"]) == (409, "limit")
        assert "alice" not in answer.json()["detail"]


class TestOffAndOn:
    async def _post(self, http, alias, verb):
        return await http.post(f"{BASE}/{alias.id}/{verb}", headers=ORIGIN)

    async def test_an_alias_goes_off_and_on(self, admin, mode):
        alias = _mint(mode)
        for verb, status in (("revoke", "revoked"), ("revoke", "revoked"), ("restore", "live"), ("restore", "live")):
            answer = await self._post(admin, alias, verb)
            assert (answer.status_code, answer.json()["alias"]["status"]) == (200, status)
            assert _status(mode, alias) == status

    async def test_a_credentials_alias_is_not_turned_off_here(self, admin, mode):
        alias = _mint(mode)
        _sql(mode, "UPDATE email_aliases SET purpose = 'signup'")
        for verb in ("revoke", "restore"):
            answer = await self._post(admin, alias, verb)
            assert (answer.status_code, answer.json()["error"]) == (409, "signup_alias")
        assert _status(mode, alias) == "live"

    async def test_a_feed_address_goes_off_here_and_not_on_without_its_feeds(self, admin, mode):
        alias = _mint(mode, purpose="feed", feed_ref="0123456789abcdef")
        answer = await self._post(admin, alias, "revoke")
        assert answer.status_code == 200 and alias.feed_ref not in answer.text
        answer = await self._post(admin, alias, "restore")
        assert (answer.status_code, answer.json()["error"]) == (409, "feed_gone")
        assert _status(mode, alias) == "revoked"

    async def test_turning_one_on_over_the_limit(self, admin, mode):
        alias = _mint(mode)
        await self._post(admin, alias, "revoke")
        _mint(mode)
        mode.email.alias.max_aliases_per_user = 1
        answer = await self._post(admin, alias, "restore")
        assert (answer.status_code, answer.json()["error"]) == (409, "limit")
        assert _status(mode, alias) == "revoked"


class TestTheMessages:
    async def _read(self, http, alias, before=None):
        query = "" if before is None else f"?before={before}"
        return await http.get(f"{BASE}/{alias.id}/messages{query}")

    async def test_newest_first_with_the_body(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias, subject="One", body="first")
        last = _file(mode, alias, "b@two.example.com", subject="Two", body="a <b>\r\nsecond")
        answer = await self._read(admin, alias)
        assert answer.headers["cache-control"] == "no-store"
        body = answer.json()
        assert [m["subject"] for m in body["messages"]] == ["Two", "One"]
        assert body["messages"][0].pop("received_at")
        assert body["messages"][0] == {
            "id": last, "sender": "b@two.example.com", "subject": "Two",
            "body": "a <b>\r\nsecond", "body_expired": False,
        }
        assert (body["before"], body["sign_in_mail_withheld"]) == (None, 0)

    async def test_a_revoked_aliases_mail_is_still_read(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias)
        with db.get_db(mode.db_path) as conn:
            aliases.revoke_alias(conn, "alice", alias.id)
        assert len((await self._read(admin, alias)).json()["messages"]) == 1

    async def test_a_body_that_retention_removed_says_so(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias)
        _sql(mode, "UPDATE alias_messages SET body = NULL, body_blanked_at = datetime('now')")
        [message] = (await self._read(admin, alias)).json()["messages"]
        assert (message["body"], message["body_expired"]) == (None, True)

    async def test_istotas_own_sign_in_mail_is_counted_and_not_shown(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias, body=CANARY, message_id="<code@bot.example.com>")
        _file(mode, alias, body="ordinary")
        _sql(mode, "INSERT INTO auth_mail_ids VALUES ('<code@bot.example.com>', datetime('now'))")
        answer = await self._read(admin, alias)
        assert [m["body"] for m in answer.json()["messages"]] == ["ordinary"]
        assert answer.json()["sign_in_mail_withheld"] == 1
        assert CANARY not in answer.text

    async def test_older_mail_is_a_page_away(self, admin, mode):
        alias = _mint(mode)
        ids = [_file(mode, alias, body=str(n)) for n in range(25)]
        first = (await self._read(admin, alias)).json()
        second = (await self._read(admin, alias, first["before"])).json()
        shown = [m["id"] for m in first["messages"] + second["messages"]]
        assert shown == ids[::-1]
        assert (len(first["messages"]), second["before"]) == (20, None)

    async def test_a_page_of_withheld_mail_still_leads_to_the_rest(self, admin, mode):
        alias = _mint(mode)
        _file(mode, alias, body="old")
        for _ in range(20):
            _file(mode, alias, message_id="<code@bot.example.com>")
        _sql(mode, "INSERT INTO auth_mail_ids VALUES ('<code@bot.example.com>', datetime('now'))")
        first = (await self._read(admin, alias)).json()
        assert (first["messages"], first["sign_in_mail_withheld"]) == ([], 20)
        second = (await self._read(admin, alias, first["before"])).json()
        assert [m["body"] for m in second["messages"]] == ["old"]

    @pytest.mark.parametrize("before", ["", "x", "9" * 40])
    async def test_a_cursor_that_is_none(self, admin, mode, before):
        assert (await self._read(admin, _mint(mode), before)).status_code == 404

    async def test_reading_slow_mail_ends_the_page_early(self, admin, mode, monkeypatch):
        alias = _mint(mode)
        ids = [_file(mode, alias) for _ in range(3)]
        monkeypatch.setattr(alias_routes, "_READ_SECONDS", 0)
        shown, before = [], None
        for left in (2, 1, 0):
            page = (await self._read(admin, alias, before)).json()
            shown += [m["id"] for m in page["messages"]]
            before = page["before"]
            assert (len(shown), before is None) == (3 - left, left == 0)
        assert shown == ids[::-1]


class TestTheLinkOfANotice:
    async def test_it_opens_the_page_at_the_alias(self, client):  # noqa: F811
        answer = await client.get("/istota/settings/email/open/7", follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (302, "/istota/settings/email?alias=7")

    @pytest.mark.parametrize("target", ["abc", "9" * 40, "7&x=1", "-7"])
    async def test_what_is_no_id_opens_the_bare_page(self, client, target):  # noqa: F811
        answer = await client.get(f"/istota/settings/email/open/{target}", follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (302, "/istota/settings/email")


async def test_no_log_line_says_what_was_read_or_made(admin, mode, caplog):
    alias = _mint(mode)
    _file(mode, alias, f"{CANARY}@shop.example.com", subject=CANARY, body=CANARY)
    with caplog.at_level(logging.INFO):
        made = await admin.post(BASE, json={"label": CANARY, "notify": True}, headers=ORIGIN)
        await admin.get(f"{BASE}/{alias.id}/messages")
        await admin.post(f"{BASE}/{alias.id}/revoke", headers=ORIGIN)
    lines = [r.getMessage() for r in caplog.records if r.name == "istota.webui.alias_routes"]
    assert lines
    address = made.json()["alias"]["alias"]
    assert not any(CANARY in line or address in line or alias.alias in line for line in lines)
