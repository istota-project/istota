"""Settings > Preferences, Reading: the `reading_prefs` table, its routes and `/me`.

What matters: a user reads and writes their own row only, whatever a request names; a
value outside the lists is refused with its field and never repeated; two changes that
cross both survive; and no failed read keeps a page from opening.
"""

import json
import logging
import re
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from istota import db
from istota.webui import reading_routes
from tests.test_web_app import app, client, config  # noqa: F401 -- shared fixtures

API = "/istota/api"
BASE = f"{API}/settings/reading"
WEB = Path(__file__).resolve().parents[1] / "web"
ORIGIN = {"Origin": "https://example.com"}
DEFAULTS = {"font": "system", "size_percent": 100, "spacing": "normal", "width": "normal"}


async def login(http, user):
    import istota.webui.app as mod
    mod._oauth.nextcloud.authorize_access_token = AsyncMock(return_value={"user_id": user})
    response = await http.get("/istota/callback", follow_redirects=False)
    assert response.status_code in (302, 303, 307), response.text


@pytest.fixture
async def alice(client):  # noqa: F811
    await login(client, "alice")
    return client


def _rows(config):  # noqa: F811
    with db.get_db(config.db_path) as conn:
        return [tuple(row) for row in conn.execute(
            "SELECT user_id, font, size_percent, spacing, width FROM reading_prefs ORDER BY user_id")]


class TestTable:
    def test_a_database_from_before_the_table_gets_it_and_keeps_its_rows(self, tmp_path):
        path = tmp_path / "istota.db"
        db.init_db(path)
        with sqlite3.connect(path) as conn:
            conn.execute("DROP TABLE reading_prefs")
        db.init_db(path)
        with db.get_db(path) as conn:
            conn.execute("INSERT INTO reading_prefs (user_id) VALUES ('alice')")
            row = dict(conn.execute("SELECT * FROM reading_prefs").fetchone())
        assert row.pop("updated_at")
        assert row == {"user_id": "alice", **DEFAULTS}

        db.init_db(path)
        with db.get_db(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM reading_prefs").fetchone()[0] == 1


class TestRead:
    async def test_a_user_with_no_row_has_the_defaults_and_a_read_writes_none(self, alice, config):  # noqa: F811
        answer = await alice.get(BASE)
        assert (answer.status_code, answer.json()) == (200, DEFAULTS)
        assert answer.headers["cache-control"] == "no-store"
        assert (await alice.get(f"{API}/me")).json()["reading"] == DEFAULTS
        assert _rows(config) == []

    async def test_a_stored_value_no_list_has_reads_as_the_default(self, alice, config):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO reading_prefs (user_id, font, size_percent, spacing, width) "
                         "VALUES ('alice', 'papyrus', 99, 'loose', 'wide')")
        expected = {**DEFAULTS, "spacing": "loose", "width": "wide"}
        assert (await alice.get(BASE)).json() == expected

    async def test_a_failed_read_gives_the_defaults_and_a_warning(self, alice, config, caplog):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute("DROP TABLE reading_prefs")
        with caplog.at_level(logging.WARNING, logger="istota.webui.reading_routes"):
            for path in (BASE, f"{API}/me"):
                answer = await alice.get(path)
                assert answer.status_code == 200, path
                assert (answer.json() if path == BASE else answer.json()["reading"]) == DEFAULTS
        assert [r.levelname for r in caplog.records
                if r.name == "istota.webui.reading_routes"] == ["WARNING"] * 2


class TestWrite:
    async def test_a_change_is_stored_answered_and_in_me(self, alice, config):  # noqa: F811
        wanted = {"font": "serif", "size_percent": 120, "spacing": "loose", "width": "wide"}
        answer = await alice.put(BASE, json=wanted, headers=ORIGIN)
        assert (answer.status_code, answer.json()) == (200, wanted)
        assert (await alice.get(f"{API}/me")).json()["reading"] == wanted
        assert _rows(config) == [("alice", "serif", 120, "loose", "wide")]

    async def test_a_field_left_out_keeps_its_value(self, alice):
        await alice.put(BASE, json={"font": "serif"}, headers=ORIGIN)
        answer = await alice.put(BASE, json={"size_percent": 150}, headers=ORIGIN)
        assert answer.json() == {**DEFAULTS, "font": "serif", "size_percent": 150}

    async def test_it_is_the_sessions_row_whatever_the_request_names(self, alice, config):  # noqa: F811
        with db.get_db(config.db_path) as conn:
            conn.execute("INSERT INTO reading_prefs (user_id, font) VALUES ('bob', 'monospace')")
        answer = await alice.put(f"{BASE}?user_id=bob", json={"font": "serif"}, headers=ORIGIN)
        assert answer.status_code == 200
        named = await alice.put(BASE, json={"font": "serif", "user_id": "bob"}, headers=ORIGIN)
        assert named.status_code == 400
        assert (await alice.get(f"{BASE}?user_id=bob")).json()["font"] == "serif"
        assert [row[:2] for row in _rows(config)] == [("alice", "serif"), ("bob", "monospace")]

    @pytest.mark.parametrize("field,value", [
        ("font", "papyrus-canary"), ("font", None), ("font", ["serif"]),
        ("size_percent", 105), ("size_percent", True), ("size_percent", 100.0), ("size_percent", "100"),
        ("spacing", "Loose"), ("width", "40rem"), ("width", {"narrow": 1}),
    ])
    async def test_a_value_outside_the_lists_names_its_field_and_stores_nothing(
        self, alice, config, field, value,  # noqa: F811
    ):
        answer = await alice.put(BASE, json={"font": "serif", field: value}, headers=ORIGIN)
        assert (answer.status_code, answer.json()["field"]) == (400, field)
        assert field in answer.json()["detail"] and "canary" not in answer.text
        assert _rows(config) == []

    @pytest.mark.parametrize("content", [b"{}", b"[]", b"not json", b'{"colour": "canary"}', b'"serif"'])
    async def test_a_body_that_is_no_change_is_refused(self, alice, config, content):  # noqa: F811
        answer = await alice.put(BASE, content=content, headers=ORIGIN)
        assert answer.status_code == 400
        assert "canary" not in answer.text
        assert _rows(config) == []

    async def test_a_write_that_fails_says_so(self, alice, monkeypatch):
        def broken(*_args):
            raise sqlite3.OperationalError("database is locked")
        monkeypatch.setattr(reading_routes, "save_prefs", broken)
        answer = await alice.put(BASE, json={"font": "serif"}, headers=ORIGIN)
        assert answer.status_code == 500
        assert "locked" not in answer.text


class TestGate:
    async def test_no_session_is_refused(self, client, config):  # noqa: F811
        assert (await client.get(BASE)).status_code == 401
        assert (await client.put(BASE, json={"font": "serif"}, headers=ORIGIN)).status_code == 401
        assert _rows(config) == []

    @pytest.mark.parametrize("headers", [{}, {"Origin": "https://elsewhere.example.org"}])
    async def test_a_write_needs_the_installs_origin(self, alice, config, headers):  # noqa: F811
        answer = await alice.put(BASE, json={"font": "serif"}, headers=headers)
        assert answer.status_code == 403
        assert _rows(config) == []


class TestTheWebAppHasTheSameValues:
    """A value that only the page has is a 400 on a click, and one that only the
    server has cannot be picked. A default that differs moves everyone's text."""

    def test_the_type_has_the_choices(self):
        text = (WEB / "src/lib/api.ts").read_text(encoding="utf-8")
        body = re.search(r"export interface ReadingPreferences \{(.*?)\n\}", text, re.S).group(1)
        found = {
            field: tuple(json.loads(value.strip().replace("'", '"')) for value in values.split("|"))
            for field, values in re.findall(r"(\w+): ([^;]+);", body)
        }
        assert found == reading_routes.CHOICES

    def test_the_defaults_are_equal(self):
        text = (WEB / "src/lib/reading/preferences.svelte.ts").read_text(encoding="utf-8")
        body = re.search(r"READING_DEFAULTS: ReadingPreferences = \{(.*?)\n\};", text, re.S).group(1)
        found = {
            field: json.loads(value.replace("'", '"'))
            for field, value in re.findall(r"(\w+): ([^,]+),", body)
        }
        assert found == reading_routes.DEFAULTS
