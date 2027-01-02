"""Tests for the native feeds FastAPI router.

Uses ``fastapi.testclient.TestClient`` against a minimal app that mounts
``istota.feeds.routes.router`` and overrides the auth + context
dependencies to inject a tmp-path-backed FeedsContext. This mirrors how
``webui/app.py`` mounts the router under the native backend.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from istota.config import EmailConfig
from istota.feeds import db as feeds_db
from istota.feeds import routes, sources
from istota.feeds._loader import resolve_for_user
from istota.feeds.models import EntryRecord, FeedsContext, FetchedItem, imap_label_id
from istota.feeds.routes import (
    get_user_context,
    require_auth,
    router,
    verify_origin,
)
from istota.feeds.workspace import synthesize_feeds_context
from istota.mail import accounts, aliases, gmail_api
from tests.support.fake_gmail import FakeGmail
from tests.test_feeds_gmail_token import (
    DEAD, DRIVE, FULL, PASSWORD, READ, TOKEN, WIDE, install,  # noqa: F401 — `install` is a fixture
)


def _save_config(client, body: dict):
    """PUT ``body`` as the settings page does, with the revision it last read."""
    revision = client.get("/istota/api/feeds/config").json()["revision"]
    return client.put("/istota/api/feeds/config", json={"revision": revision, **body})


def _seed(ctx: FeedsContext) -> dict:
    """Seed a minimal feeds DB; return ids for assertions."""
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        cat_id = feeds_db.upsert_category(conn, "tumblr", "Tumblr")
        feed_id = feeds_db.upsert_feed(
            conn,
            url="tumblr:nemfrog",
            title="Nemfrog",
            site_url="https://nemfrog.tumblr.com",
            source_type="tumblr",
            category_id=cat_id,
            poll_interval_minutes=30,
        )
        rss_feed_id = feeds_db.upsert_feed(
            conn,
            url="https://example.com/feed.xml",
            title="Example Blog",
            site_url="https://example.com",
            source_type="rss",
            category_id=None,
            poll_interval_minutes=30,
        )
        feeds_db.insert_entries(conn, feed_id, [
            EntryRecord(
                id=0, feed_id=feed_id, guid="post-1", title="Post One",
                url="https://nemfrog.tumblr.com/post/1", author=None,
                content_html="<p>hello world</p>", content_text="hello world",
                image_urls=["https://img.example.com/a.jpg"],
                published_at="2026-05-01T10:00:00+00:00",
                fetched_at="2026-05-02T00:00:00+00:00",
                status="unread",
            ),
            EntryRecord(
                id=0, feed_id=feed_id, guid="post-2", title="Post Two",
                url="https://nemfrog.tumblr.com/post/2", author=None,
                content_html="<p>second</p>", content_text="second",
                image_urls=[], published_at="2026-04-30T10:00:00+00:00",
                fetched_at="2026-05-02T00:00:00+00:00",
                status="read",
            ),
        ])
        feeds_db.insert_entries(conn, rss_feed_id, [
            EntryRecord(
                id=0, feed_id=rss_feed_id, guid="rss-1", title="RSS One",
                url="https://example.com/post/1", author="Alice",
                content_html="<p>rss</p>", content_text="rss", image_urls=[],
                published_at="2026-05-02T08:00:00+00:00",
                fetched_at="2026-05-02T09:00:00+00:00",
                status="unread",
            ),
        ])
        conn.commit()
    return {"cat_id": cat_id, "tumblr_feed_id": feed_id, "rss_feed_id": rss_feed_id}


@pytest.fixture
def ctx(tmp_path: Path) -> FeedsContext:
    c = synthesize_feeds_context("bob", tmp_path)
    c.ensure_dirs()
    feeds_db.init_db(c.db_path)
    return c


@pytest.fixture
def client(ctx: FeedsContext) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/istota/api/feeds")
    app.dependency_overrides[require_auth] = lambda: {"username": "bob"}
    app.dependency_overrides[get_user_context] = lambda: ctx
    return TestClient(app)


# ---------------------------------------------------------------------------
# GET /feeds — response shape consumed by the SvelteKit reader
# ---------------------------------------------------------------------------


class TestGetFeeds:
    def test_returns_feeds_entries_total(self, ctx, client):
        _seed(ctx)
        resp = client.get("/istota/api/feeds")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body.keys()) == {"feeds", "entries", "total"}
        assert isinstance(body["feeds"], list)
        assert isinstance(body["entries"], list)

    def test_feed_shape(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        # Pick the tumblr feed deterministically.
        feed = next(f for f in body["feeds"] if f["title"] == "Nemfrog")
        assert set(feed.keys()) == {"id", "title", "site_url", "category"}
        assert set(feed["category"].keys()) == {"id", "title"}
        assert feed["category"]["title"] == "Tumblr"

    def test_entry_shape(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        entry = body["entries"][0]
        expected = {
            "id", "title", "sender", "url", "content", "images", "duplicate_image_count",
            "embed_url", "file_url", "media_url", "media_type", "feed",
            "status", "starred", "starred_at", "published_at", "created_at",
        }
        assert set(entry.keys()) == expected
        assert set(entry["feed"].keys()) == {"id", "title", "site_url", "category"}

    def test_a_video_attachment_is_served_as_media_not_as_an_image(
        self, ctx, client,
    ):
        """ISSUE-356. The reader decides between ``<img>`` and ``<video>`` on
        these two fields, so a video that arrives in ``images`` is a broken
        hero no amount of frontend work can fix."""
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.get_feed_by_url(
                conn, "https://example.com/feed.xml",
            ).id
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="rss-vid", title="Clip",
                    url="https://example.com/post/2", author=None,
                    content_html="<p>a clip</p>", content_text="a clip",
                    image_urls=[],
                    media_url="https://assets.example.com/clip.mp4",
                    media_type="video/mp4",
                    published_at="2026-05-03T08:00:00+00:00",
                    fetched_at="2026-05-03T09:00:00+00:00",
                    status="unread",
                ),
            ])
            conn.commit()

        body = client.get("/istota/api/feeds").json()
        entry = next(e for e in body["entries"] if e["title"] == "Clip")
        assert entry["media_url"] == "https://assets.example.com/clip.mp4"
        assert entry["media_type"] == "video/mp4"
        assert entry["images"] == []

    def test_an_entry_without_media_serves_empty_strings(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        entry = next(e for e in body["entries"] if e["title"] == "Post One")
        assert entry["media_url"] == ""
        assert entry["media_type"] == ""

    def test_a_stored_protocol_relative_image_is_served_as_https(self, ctx, client):
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.get_feed_by_url(
                conn, "https://example.com/feed.xml",
            ).id
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="rss-pr", title="Relative",
                    url="https://example.com/post/3", author=None,
                    content_html="<p>x</p>", content_text="x",
                    image_urls=["//cdn.example.com/a.jpg"],
                    published_at="2026-05-03T08:00:00+00:00",
                    fetched_at="2026-05-03T09:00:00+00:00",
                    status="unread",
                ),
            ])
            conn.commit()

        body = client.get("/istota/api/feeds").json()
        entry = next(e for e in body["entries"] if e["title"] == "Relative")
        assert entry["images"] == ["https://cdn.example.com/a.jpg"]
        assert entry["duplicate_image_count"] == 0

    def test_a_stored_unsafe_link_is_served_blank(self, ctx, client):
        """ISSUE-774. Rows stored before ingestion checked a scheme still hold
        ``javascript:`` URLs; the serializer must not hand them to an href."""
        feeds_db.init_db(ctx.db_path)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="https://example.com/hostile.xml", title="Hostile",
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            # Written directly, as a row predating the ingestion check would be.
            conn.execute(
                "UPDATE feeds SET site_url = ? WHERE id = ?",
                ("JaVaScRiPt:alert(1)", feed_id),
            )
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="evil", title="Click me",
                    url=" javascript:alert(document.cookie)", author=None,
                    content_html="<p>x</p>", content_text="x",
                    image_urls=["javascript:alert(2)", "https://img.example.com/a.jpg"],
                    embed_url="vbscript:msgbox(1)",
                    file_url="data:text/html,<script>alert(1)</script>",
                    media_url="java\tscript:alert(1)", media_type="video/mp4",
                    published_at="2026-05-03T08:00:00+00:00",
                    fetched_at="2026-05-03T09:00:00+00:00",
                    status="unread",
                ),
            ])
            conn.commit()

        body = client.get("/istota/api/feeds").json()
        entry = next(e for e in body["entries"] if e["title"] == "Click me")
        assert entry["url"] == ""
        assert entry["embed_url"] == ""
        assert entry["file_url"] == ""
        assert entry["media_url"] == ""
        assert entry["media_type"] == ""
        assert entry["images"] == ["https://img.example.com/a.jpg"]
        assert entry["duplicate_image_count"] == 0
        assert entry["feed"]["site_url"] == ""
        feed = next(f for f in body["feeds"] if f["title"] == "Hostile")
        assert feed["site_url"] == ""

        config = client.get("/istota/api/feeds/config").json()["config"]
        hostile = next(f for f in config["feeds"] if f["title"] == "Hostile")
        assert "site_url" not in hostile

    def test_stored_body_is_sanitised_on_the_way_out(self, ctx, client):
        """ISSUE-780. ``content_html`` was sanitised when stored, under the
        old rules: a ``data:`` link passed bleach, and an install without
        bleach stored the regex fallback's output. Served bodies get the
        current rules whatever the row holds."""
        feeds_db.init_db(ctx.db_path)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="https://example.com/body.xml", title="Body",
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="body", title="Body links",
                    url="https://example.com/a", author=None,
                    content_html=(
                        '<p><a href="data:text/html,<h1>x</h1>">phish</a> '
                        "<a href=javascript:alert(1)>bare</a> "
                        '<a href="https://example.com/ok">ok</a>'
                        '<img src="data:image/png;base64,AAAA"></p>'
                    ),
                    content_text="x",
                    image_urls=[], embed_url=None, file_url=None,
                    media_url=None, media_type=None,
                    published_at="2026-05-03T08:00:00+00:00",
                    fetched_at="2026-05-03T09:00:00+00:00",
                    status="unread",
                ),
            ])
            conn.commit()
            entry_id = conn.execute(
                "SELECT id FROM feed_entries WHERE guid = 'body'"
            ).fetchone()[0]

        listed = client.get("/istota/api/feeds").json()
        single = client.get(f"/istota/api/feeds/entries/{entry_id}").json()
        for content in (
            next(e for e in listed["entries"] if e["title"] == "Body links")["content"],
            single["content"],
        ):
            assert "data:text/html" not in content
            assert "javascript" not in content
            assert 'href="https://example.com/ok"' in content
            assert 'src="data:image/png;base64,AAAA"' in content

    def test_status_filter(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds?status=unread").json()
        assert {e["status"] for e in body["entries"]} == {"unread"}
        assert body["total"] == 2  # post-1 + rss-1

    def test_feed_id_filter(self, ctx, client):
        ids = _seed(ctx)
        body = client.get(f"/istota/api/feeds?feed_id={ids['tumblr_feed_id']}").json()
        assert all(e["feed"]["id"] == ids["tumblr_feed_id"] for e in body["entries"])
        assert body["total"] == 2  # both tumblr posts

    def test_category_id_filter(self, ctx, client):
        ids = _seed(ctx)
        body = client.get(f"/istota/api/feeds?category_id={ids['cat_id']}").json()
        # Only the tumblr feed sits under the tumblr category.
        for e in body["entries"]:
            assert e["feed"]["category"]["id"] == ids["cat_id"]

    def test_before_filter(self, ctx, client):
        _seed(ctx)
        cutoff_ts = int(
            datetime(2026, 5, 1, tzinfo=timezone.utc).timestamp()
        )
        body = client.get(f"/istota/api/feeds?before={cutoff_ts}").json()
        # Only post-2 (2026-04-30) is strictly before the 2026-05-01 cutoff.
        titles = [e["title"] for e in body["entries"]]
        assert "Post Two" in titles
        assert "Post One" not in titles
        assert "RSS One" not in titles

    @pytest.mark.parametrize("limit,status", [(-1, 422), (0, 422), (1, 200), (1000, 200), (1001, 422)])
    def test_the_page_limit_has_both_bounds(self, ctx, client, limit, status):
        """SQLite reads a negative LIMIT as none (#1432)."""
        _seed(ctx)
        assert client.get("/istota/api/feeds", params={"limit": limit}).status_code == status

    def test_after_cursor_pages_from_the_last_row_shown(self, ctx, client):
        """ISSUE-1108: the exact sort value and id, not a whole second."""
        _seed(ctx)
        first = client.get("/istota/api/feeds?limit=1").json()["entries"][0]
        rest = client.get(
            "/istota/api/feeds",
            params={"after_value": first["published_at"], "after_id": first["id"]},
        ).json()["entries"]
        everything = client.get("/istota/api/feeds").json()["entries"]
        assert [e["id"] for e in rest] == [e["id"] for e in everything[1:]]

    def test_after_cursor_comes_as_a_pair(self, ctx, client):
        _seed(ctx)
        assert client.get("/istota/api/feeds?after_id=3").status_code == 400
        assert client.get("/istota/api/feeds?after_value=2026-01-01").status_code == 400
        # Past SQLite's integer range: refused, not a 500 out of the bind.
        too_big = client.get("/istota/api/feeds", params={"after_value": "x", "after_id": 2**64})
        assert too_big.status_code == 422


# ---------------------------------------------------------------------------
# PUT /feeds/entries/{id} + batch — writes hit SQLite
# ---------------------------------------------------------------------------


class TestUpdateEntries:
    def test_single_entry_marks_read(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds?status=unread").json()
        entry = next(e for e in body["entries"] if e["title"] == "Post One")

        resp = client.put(
            f"/istota/api/feeds/entries/{entry['id']}",
            json={"status": "read"},
        )
        assert resp.status_code == 200
        assert resp.json()["updated"] == 1

        # Verify SQLite was actually mutated.
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT status FROM feed_entries WHERE id = ?", (entry["id"],),
            ).fetchone()
            assert row["status"] == "read"

    def test_batch_marks_read(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds?status=unread").json()
        ids = [e["id"] for e in body["entries"]]
        assert len(ids) == 2

        resp = client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": ids, "status": "read"},
        )
        assert resp.status_code == 200
        assert resp.json()["updated"] == 2

        # All previously-unread entries are now read.
        body2 = client.get("/istota/api/feeds?status=unread").json()
        assert body2["total"] == 0

    def test_batch_rejects_empty_list(self, client):
        resp = client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": [], "status": "read"},
        )
        assert resp.status_code == 400

    def test_rejects_invalid_status(self, ctx, client):
        _seed(ctx)
        resp = client.put(
            "/istota/api/feeds/entries/1",
            json={"status": "archived"},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Starring + GET ?starred=
# ---------------------------------------------------------------------------


class TestStarring:
    def test_entry_response_includes_starred_fields(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        for e in body["entries"]:
            assert "starred" in e
            assert "starred_at" in e
            assert e["starred"] is False

    def test_put_single_toggles_starred(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        entry_id = body["entries"][0]["id"]

        resp = client.put(
            f"/istota/api/feeds/entries/{entry_id}",
            json={"starred": True},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT starred, starred_at FROM feed_entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
            assert row["starred"] == 1
            assert row["starred_at"] is not None

    def test_put_combined_status_and_starred(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds?status=unread").json()
        entry_id = body["entries"][0]["id"]

        resp = client.put(
            f"/istota/api/feeds/entries/{entry_id}",
            json={"status": "read", "starred": True},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT status, starred FROM feed_entries WHERE id = ?",
                (entry_id,),
            ).fetchone()
            assert row["status"] == "read"
            assert row["starred"] == 1

    def test_batch_combined_status_and_starred(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds").json()
        ids = [e["id"] for e in body["entries"]]

        resp = client.put(
            "/istota/api/feeds/entries/batch",
            json={"entry_ids": ids, "starred": True},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM feed_entries WHERE starred = 1"
            ).fetchone()["c"]
            assert count == len(ids)

    def test_put_rejects_non_bool_starred(self, ctx, client):
        _seed(ctx)
        resp = client.put(
            "/istota/api/feeds/entries/1", json={"starred": "yes"},
        )
        assert resp.status_code == 400

    def test_get_with_starred_filter(self, ctx, client):
        ids = _seed(ctx)
        # Star one tumblr entry.
        with feeds_db.connect(ctx.db_path) as conn:
            target = conn.execute(
                "SELECT id FROM feed_entries WHERE feed_id = ? LIMIT 1",
                (ids["tumblr_feed_id"],),
            ).fetchone()["id"]
            feeds_db.update_entry_starred(conn, [target], True)
            conn.commit()

        body = client.get("/istota/api/feeds?starred=1").json()
        assert body["total"] == 1
        assert body["entries"][0]["id"] == target
        assert body["entries"][0]["starred"] is True

        # starred=0 returns the unstarred remainder.
        body0 = client.get("/istota/api/feeds?starred=0").json()
        assert body0["total"] == 2

        # Default (no starred param) returns everything.
        body_all = client.get("/istota/api/feeds").json()
        assert body_all["total"] == 3

    def test_counts_are_unread_and_starred_totals(self, ctx, client):
        ids = _seed(ctx)
        assert client.get("/istota/api/feeds/counts").json() == {
            "unread": 2, "starred": 0,
            "unread_by_feed": {
                str(ids["tumblr_feed_id"]): 1, str(ids["rss_feed_id"]): 1,
            },
        }

        with feeds_db.connect(ctx.db_path) as conn:
            read_id = conn.execute(
                "SELECT id FROM feed_entries WHERE status = 'read'"
            ).fetchone()["id"]
            feeds_db.update_entry_starred(conn, [read_id], True)
            conn.commit()
        client.post(
            "/istota/api/feeds/mark-as-read",
            json={"scope": "feed", "id": ids["rss_feed_id"]},
        )

        # Starred counts a read entry; neither total follows the reader's filter.
        assert client.get("/istota/api/feeds/counts").json() == {
            "unread": 1, "starred": 1,
            "unread_by_feed": {str(ids["tumblr_feed_id"]): 1},
        }


# ---------------------------------------------------------------------------
# POST /feeds/mark-as-read
# ---------------------------------------------------------------------------


class TestMarkAsReadRoute:
    def test_scope_all(self, ctx, client):
        _seed(ctx)
        resp = client.post("/istota/api/feeds/mark-as-read", json={"scope": "all"})
        assert resp.status_code == 200
        # Two unread entries pre-existed.
        assert resp.json()["updated"] == 2
        body = client.get("/istota/api/feeds?status=unread").json()
        assert body["total"] == 0

    def test_scope_feed(self, ctx, client):
        ids = _seed(ctx)
        resp = client.post(
            "/istota/api/feeds/mark-as-read",
            json={"scope": "feed", "id": ids["tumblr_feed_id"]},
        )
        assert resp.status_code == 200
        # Only the unread tumblr entry (post-1) flipped; rss-1 still unread.
        assert resp.json()["updated"] == 1
        body = client.get("/istota/api/feeds?status=unread").json()
        assert body["total"] == 1

    def test_scope_category(self, ctx, client):
        ids = _seed(ctx)
        resp = client.post(
            "/istota/api/feeds/mark-as-read",
            json={"scope": "category", "id": ids["cat_id"]},
        )
        assert resp.status_code == 200
        assert resp.json()["updated"] == 1  # post-1 only

    def test_before_id_caps(self, ctx, client):
        _seed(ctx)
        # Find current unread max id.
        body = client.get("/istota/api/feeds?status=unread").json()
        sorted_ids = sorted(e["id"] for e in body["entries"])
        cap = sorted_ids[0]  # only the first
        resp = client.post(
            "/istota/api/feeds/mark-as-read",
            json={"scope": "all", "before_id": cap},
        )
        assert resp.status_code == 200
        assert resp.json()["updated"] == 1

    def test_rejects_unknown_scope(self, client):
        resp = client.post(
            "/istota/api/feeds/mark-as-read", json={"scope": "global"},
        )
        assert resp.status_code == 400

    def test_feed_scope_requires_id(self, client):
        resp = client.post(
            "/istota/api/feeds/mark-as-read", json={"scope": "feed"},
        )
        assert resp.status_code == 400

    def test_negative_before_id_rejected(self, client):
        resp = client.post(
            "/istota/api/feeds/mark-as-read",
            json={"scope": "all", "before_id": -1},
        )
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# GET/PUT /feeds/config — round-trip
# ---------------------------------------------------------------------------


class TestStaleConfigSave:
    """ISSUE-1401. The save replaces the whole list, so a page opened before a
    feed was added deleted that feed, its entries and its stars on a 200."""

    def _add_behind_the_page(self, ctx):
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="https://example.com/later.xml", title="Later",
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="kept", title="Kept",
                    url="https://example.com/kept", author=None,
                    content_html="<p>x</p>", content_text="x", image_urls=[],
                    published_at="2026-05-01T10:00:00+00:00",
                    fetched_at="2026-05-02T00:00:00+00:00", status="unread",
                ),
            ])
            conn.execute(
                "UPDATE feed_entries SET starred = 1 WHERE feed_id = ?", (feed_id,),
            )
            conn.commit()

    def _starred(self, ctx) -> int:
        with feeds_db.connect(ctx.db_path) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM feed_entries WHERE starred = 1 AND guid = 'kept'"
            ).fetchone()[0]

    def test_a_save_from_an_older_page_is_refused_whole(self, ctx, client):
        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        self._add_behind_the_page(ctx)
        page["config"]["settings"] = {"default_poll_interval_minutes": 99}

        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page.get("revision")},
        )

        assert self._starred(ctx) == 1
        assert resp.status_code == 409
        assert resp.json()["code"] == "conflict"
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_default_poll_interval(conn) is None

    @pytest.mark.parametrize("extra", [{}, {"revision": None}, {"revision": 3}])
    def test_a_save_with_no_revision_is_refused(self, ctx, client, extra):
        """A page loaded before the revision existed sends none."""
        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        self._add_behind_the_page(ctx)
        resp = client.put(
            "/istota/api/feeds/config", json={"config": page["config"], **extra},
        )
        assert self._starred(ctx) == 1
        assert resp.status_code == 400
        assert "Reload" in resp.json()["error"]

    def test_the_answer_carries_the_revision_for_the_next_save(self, ctx, client):
        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        config = page["config"]
        config["feeds"] = [f for f in config["feeds"] if f["url"] != "tumblr:nemfrog"]
        first = client.put(
            "/istota/api/feeds/config",
            json={"config": config, "revision": page["revision"]},
        )
        assert first.status_code == 200
        revision = first.json()["revision"]
        assert revision == client.get("/istota/api/feeds/config").json()["revision"]

        self._add_behind_the_page(ctx)
        second = client.put(
            "/istota/api/feeds/config", json={"config": config, "revision": revision},
        )
        assert second.status_code == 409
        assert self._starred(ctx) == 1

    def test_a_poll_does_not_make_the_page_stale(self, ctx, client):
        """The poller fills an empty RSS title and follows the feed's site, so
        neither may refuse a save."""
        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE feeds SET title = 'Zed', site_url = 'https://example.com/new', "
                "last_fetched_at = '2026-05-02T00:00:00+00:00' WHERE source_type = 'rss'"
            )
            conn.commit()
        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )
        assert resp.status_code == 200

    @pytest.mark.parametrize("change", [
        "INSERT INTO feed_categories(slug, title) VALUES ('new', 'New')",
        "UPDATE feed_categories SET title = 'Renamed'",
        "UPDATE feeds SET title = 'Renamed' WHERE source_type = 'tumblr'",
        "UPDATE feeds SET category_id = NULL",
        "UPDATE feeds SET poll_interval_minutes = 77",
        "INSERT INTO schema_meta(key, value) "
        "VALUES ('feeds_settings.entry_retention_days', '0')",
    ])
    def test_every_part_the_save_replaces_counts(self, ctx, client, change):
        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute(change)
            conn.commit()
        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )
        assert resp.status_code == 409

    def test_the_check_holds_the_write_lock(self, ctx, client, monkeypatch):
        """A feed added between the check and the delete sweep would be lost as
        before, so the check runs with other writers already shut out."""
        import sqlite3

        _seed(ctx)
        page = client.get("/istota/api/feeds/config").json()
        real = routes._config_revision
        blocked = []

        def _checking(conn):
            with sqlite3.connect(ctx.db_path, timeout=0) as other:
                try:
                    other.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    blocked.append(True)
            return real(conn)

        monkeypatch.setattr(routes, "_config_revision", _checking)
        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )
        assert resp.status_code == 200
        assert blocked and all(blocked)


class TestMailFeedsInTheSettingsSave:
    """A mail feed appears by itself, so the page neither shows it nor
    decides about it."""

    def _add_source(self, ctx):
        with feeds_db.connect(ctx.db_path) as conn:
            source = sources.add_source(
                conn, "gmail:Newsletters",
                category_id=feeds_db.get_category_by_slug(conn, "tumblr").id,
            )
            conn.commit()
        return source.id

    def _issue_arrives(self, ctx, source_id, identity="from:harbour@example.com"):
        now = datetime(2026, 5, 3, tzinfo=timezone.utc)
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = sources.route_identity(
                conn, source_id, identity=identity, title="Harbour Notes",
                subject="Issue 1", text="Tides.", now=now,
            )
            feeds_db.insert_entries(conn, feed_id, [EntryRecord(
                id=0, feed_id=feed_id, guid="gmail:m1", title="Issue 1", url=None,
                author=None, content_html="<p>Tides.</p>", content_text="Tides.",
                published_at=now.isoformat(), fetched_at=now.isoformat(),
            )])
            conn.commit()
        return feed_id

    def _mail_feed_entries(self, ctx) -> int:
        with feeds_db.connect(ctx.db_path) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM feed_entries WHERE guid = 'gmail:m1'"
            ).fetchone()[0]

    def test_one_that_appears_behind_the_page_neither_refuses_nor_is_deleted(
        self, ctx, client,
    ):
        _seed(ctx)
        source_id = self._add_source(ctx)
        page = client.get("/istota/api/feeds/config").json()
        feed_id = self._issue_arrives(ctx, source_id)

        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )

        assert resp.status_code == 200
        assert resp.json()["sync"]["feeds_removed"] == 0
        assert self._mail_feed_entries(ctx) == 1
        reader = client.get("/istota/api/feeds").json()
        assert feed_id in {f["id"] for f in reader["feeds"]}

    def test_the_page_is_not_shown_them(self, ctx, client):
        _seed(ctx)
        self._issue_arrives(ctx, self._add_source(ctx))
        page = client.get("/istota/api/feeds/config").json()
        expected = {"tumblr:nemfrog", "https://example.com/feed.xml"}
        assert {f["url"] for f in page["config"]["feeds"]} == expected
        assert {s["url"] for s in page["feed_state"]} == expected

    def test_deleting_the_category_keeps_the_source_and_its_feed(self, ctx, client):
        _seed(ctx)
        source_id = self._add_source(ctx)
        self._issue_arrives(ctx, source_id)
        page = client.get("/istota/api/feeds/config").json()
        page["config"]["categories"] = []
        for feed in page["config"]["feeds"]:
            feed.pop("category", None)

        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )

        assert resp.status_code == 200
        assert self._mail_feed_entries(ctx) == 1
        with feeds_db.connect(ctx.db_path) as conn:
            assert sources.get_source(conn, source_id).category_id is None

    @pytest.mark.parametrize("url", [
        "gmail:Newsletters", " GMAIL:Newsletters", "gmail:harbour@example.com",
        "gmail-feed:1", "alias:Projects", "imap:1/Newsletters", "mail-feed:1",
    ])
    def test_a_payload_naming_one_is_refused(self, ctx, client, url):
        _seed(ctx)
        self._issue_arrives(ctx, self._add_source(ctx))
        page = client.get("/istota/api/feeds/config").json()
        page["config"]["feeds"].append({"url": url})

        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )

        assert resp.status_code == 400
        assert resp.json()["error"] == (
            "A label, an address or a folder is added on the Mail card, not as a subscription.")
        assert client.get("/istota/api/feeds/config").json()["revision"] == page["revision"]


class TestATitleInTheSettingsSave:
    """ISSUE-1415."""

    URL = "https://example.com/feed.xml"

    def _row(self, ctx):
        with feeds_db.connect(ctx.db_path) as conn:
            return conn.execute(
                "SELECT title, etag, last_modified FROM feeds WHERE url = ?", (self.URL,),
            ).fetchone()

    def _set(self, ctx, title):
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE feeds SET title = ?, etag = 'v1', last_modified = 'then' "
                "WHERE url = ?", (title, self.URL),
            )
            conn.commit()

    @pytest.mark.parametrize("title", ["", "  ", URL])
    def test_an_emptied_title_is_filled_by_the_next_poll(self, ctx, client, title):
        """The validators go too: a 304 carries no title, so a feed that
        published nothing new would otherwise stay without one."""
        from istota.feeds.poller import poll_due_feeds

        _seed(ctx)
        self._set(ctx, "Example Blog")
        config = client.get("/istota/api/feeds/config").json()["config"]
        for feed in config["feeds"]:
            if feed["url"] == self.URL:
                feed["title"] = title
        assert _save_config(client, {"config": config}).status_code == 200
        assert tuple(self._row(ctx)) == (None, None, None)

        def http_get(url, headers, **_kwargs):
            conditional = "If-None-Match" in headers

            class Response:
                status_code = 304 if conditional else 200
                content = (
                    b"<rss version='2.0'><channel><title>The feed's own</title>"
                    b"</channel></rss>"
                )
                headers: dict = {}
            return Response()

        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("DELETE FROM feeds WHERE source_type = 'tumblr'")
            poll_due_feeds(conn, http_get=http_get)
        assert self._row(ctx)["title"] == "The feed's own"

    def test_a_page_that_read_no_title_keeps_the_one_a_poll_filled(self, ctx, client):
        _seed(ctx)
        self._set(ctx, None)
        page = client.get("/istota/api/feeds/config").json()
        self._set(ctx, "The feed's own")
        resp = client.put(
            "/istota/api/feeds/config",
            json={"config": page["config"], "revision": page["revision"]},
        )
        assert resp.status_code == 200
        assert tuple(self._row(ctx)) == ("The feed's own", "v1", "then")

    def test_an_unchanged_save_changes_nothing(self, ctx, client):
        _seed(ctx)
        self._set(ctx, "Example Blog")
        config = client.get("/istota/api/feeds/config").json()["config"]
        assert _save_config(client, {"config": config}).status_code == 200
        assert tuple(self._row(ctx)) == ("Example Blog", "v1", "then")


class TestConfigEndpoint:
    def test_get_returns_empty_for_fresh_workspace(self, ctx, client):
        resp = client.get("/istota/api/feeds/config")
        assert resp.status_code == 200
        body = resp.json()
        assert body["config"] == {"settings": {}, "categories": [], "feeds": []}
        assert body["diagnostics"]["total_feeds"] == 0

    def test_put_persists_to_db(self, ctx, client):
        payload = {
            "config": {
                "settings": {"default_poll_interval_minutes": 45},
                "categories": [{"slug": "blogs", "title": "Blogs"}],
                "feeds": [
                    {
                        "url": "https://example.com/feed.xml",
                        "title": "Example",
                        "category": "blogs",
                    },
                ],
            }
        }
        resp = _save_config(client, payload)
        assert resp.status_code == 200
        assert resp.json()["sync"]["feeds_added"] == 1

        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT title FROM feeds WHERE url = ?",
                ("https://example.com/feed.xml",),
            ).fetchone()
            assert row["title"] == "Example"
            cat = conn.execute(
                "SELECT title FROM feed_categories WHERE slug = ?",
                ("blogs",),
            ).fetchone()
            assert cat["title"] == "Blogs"
            assert feeds_db.get_default_poll_interval(conn) == 45

        # GET round-trip: the wire shape coming back matches what was sent.
        body = client.get("/istota/api/feeds/config").json()
        assert body["config"]["settings"] == {"default_poll_interval_minutes": 45}
        assert body["config"]["categories"] == [
            {"slug": "blogs", "title": "Blogs"},
        ]
        urls = [f["url"] for f in body["config"]["feeds"]]
        assert urls == ["https://example.com/feed.xml"]

    def test_put_clearing_a_category_title_resets_it_to_the_slug(self, ctx, client):
        """A cleared title used to be silently discarded (found reviewing ISSUE-346).

        The settings payload is the page's whole document, so it is
        authoritative about a title where it carries the key — a blank one
        included. The blank branch took ``ensure_category``, which exists for
        callers that only know a slug and deliberately does not stomp a title
        set elsewhere, so the save came back 200 with the old title still in
        place. It resets to the slug rather than storing empty because the
        column is NOT NULL and the reader files a falsy title under
        "uncategorized".
        """
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.upsert_category(conn, "blogs", "Blogs")
            conn.commit()

        resp = _save_config(client, {"config": {"categories": [{"slug": "blogs", "title": ""}], "feeds": []}},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT title FROM feed_categories WHERE slug = ?", ("blogs",),
            ).fetchone()
        assert row["title"] == "blogs"

    def test_put_without_a_title_key_leaves_an_existing_title_alone(self, ctx, client):
        """The other half of the same branch, and why it is keyed on the key.

        A payload that never mentions a title is not asserting one — that is
        the CLI / OPML shape ``ensure_category`` was written for — so it must
        keep what is on file rather than resetting it to the slug.
        """
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.upsert_category(conn, "blogs", "Blogs")
            conn.commit()

        resp = _save_config(client, {"config": {"categories": [{"slug": "blogs"}], "feeds": []}},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT title FROM feed_categories WHERE slug = ?", ("blogs",),
            ).fetchone()
        assert row["title"] == "Blogs"

    def test_put_rejects_malformed_body(self, client):
        resp = _save_config(client, {"oops": "no"})
        assert resp.status_code == 400

    def test_put_rejects_feed_without_url(self, client):
        resp = _save_config(client, {"config": {"feeds": [{"title": "no url"}]}},
        )
        assert resp.status_code == 400

    def test_put_removes_feeds_and_categories_dropped_from_payload(self, ctx, client):
        """Wholesale-replace: feeds removed in the UI must not linger in the DB.

        Regression: previously the sidebar still showed the old RSS row after
        re-subscribing as ``tumblr:`` because ``_sync_config_to_db`` was
        upsert-only.
        """
        _save_config(client, {
                "config": {
                    "categories": [
                        {"slug": "rss", "title": "RSS"},
                        {"slug": "tumblr", "title": "Tumblr"},
                    ],
                    "feeds": [
                        {
                            "url": "https://nemfrog.tumblr.com/rss",
                            "title": "Nemfrog RSS",
                            "category": "rss",
                        },
                    ],
                }
            },
        )
        resp = _save_config(client, {
                "config": {
                    "categories": [{"slug": "tumblr", "title": "Tumblr"}],
                    "feeds": [
                        {
                            "url": "tumblr:nemfrog",
                            "title": "Nemfrog",
                            "category": "tumblr",
                        },
                    ],
                }
            },
        )
        assert resp.status_code == 200
        sync = resp.json()["sync"]
        assert sync["feeds_removed"] == 1
        assert sync["categories_removed"] == 1

        with feeds_db.connect(ctx.db_path) as conn:
            urls = {row["url"] for row in conn.execute("SELECT url FROM feeds")}
            slugs = {
                row["slug"] for row in conn.execute("SELECT slug FROM feed_categories")
            }
        assert urls == {"tumblr:nemfrog"}
        assert slugs == {"tumblr"}

    def test_diagnostics_reflect_seeded_state(self, ctx, client):
        _seed(ctx)
        body = client.get("/istota/api/feeds/config").json()
        diag = body["diagnostics"]
        assert diag["total_feeds"] == 2
        assert diag["total_entries"] == 3
        assert diag["unread_entries"] == 2  # post-1, rss-1


# ---------------------------------------------------------------------------
# OPML import/export
# ---------------------------------------------------------------------------


_SAMPLE_OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>Test export</title></head>
  <body>
    <outline text="Tumblr" title="Tumblr">
      <outline type="rss" text="Nemfrog"
               xmlUrl="http://127.0.0.1:8900/tumblr/nemfrog/feed.xml"
               htmlUrl="https://nemfrog.tumblr.com" />
    </outline>
    <outline type="rss" text="Example"
             xmlUrl="https://example.com/feed.xml"
             htmlUrl="https://example.com" />
  </body>
</opml>
"""


class TestOpml:
    def test_import_rewrites_bridger_urls(self, ctx, client):
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"file": ("export.opml", _SAMPLE_OPML, "text/x-opml")},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["feeds_added"] == 2
        assert body["rewritten_bridger_urls"] == 1

        with feeds_db.connect(ctx.db_path) as conn:
            urls = {row["url"] for row in conn.execute("SELECT url FROM feeds")}
        assert "tumblr:nemfrog" in urls
        assert "https://example.com/feed.xml" in urls

    def test_import_rejects_empty(self, client):
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"file": ("empty.opml", b"", "text/x-opml")},
        )
        assert resp.status_code == 400

    def test_import_rejects_too_large(self, client):
        big = b"<opml>" + b"x" * (5 * 1024 * 1024 + 1) + b"</opml>"
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"file": ("big.opml", big, "text/x-opml")},
        )
        assert resp.status_code == 413

    def test_import_declared_over_the_cap_is_refused_unread(self, client):
        # The cap is the read's bound (ISSUE-1259): a body declaring more than
        # it is refused on the header, before any of it is parsed.
        resp = client.post(
            "/istota/api/feeds/import-opml",
            content=b"--b\r\n" + b"x" * 16,
            headers={
                "content-type": "multipart/form-data; boundary=b",
                "content-length": str(routes.OPML_IMPORT_MAX_BYTES * 2),
            },
        )
        assert resp.status_code == 413, resp.text
        assert "OPML too large" in resp.json()["error"]

    def test_import_over_a_lowered_cap_is_refused_before_import(
        self, ctx, client, monkeypatch,
    ):
        monkeypatch.setattr(routes, "OPML_IMPORT_MAX_BYTES", 64)
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"file": ("export.opml", _SAMPLE_OPML, "text/x-opml")},
        )
        assert resp.status_code == 413, resp.text
        with feeds_db.connect(ctx.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0] == 0

    def test_import_with_a_part_not_named_file_is_400(self, client):
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"attachment": ("export.opml", _SAMPLE_OPML, "text/x-opml")},
        )
        assert resp.status_code == 400, resp.text
        assert "attachment" in resp.json()["error"]

    def test_import_rejects_malformed_xml(self, client):
        resp = client.post(
            "/istota/api/feeds/import-opml",
            files={"file": ("bad.opml", b"<not-xml", "text/x-opml")},
        )
        assert resp.status_code == 400

    def test_export_returns_opml(self, ctx, client):
        # Seed via PUT config, then export.
        _save_config(client, {
                "config": {
                    "feeds": [{"url": "tumblr:nemfrog", "title": "Nemfrog"}],
                }
            },
        )
        resp = client.get("/istota/api/feeds/export-opml")
        assert resp.status_code == 200
        assert "opml" in resp.text.lower()
        assert "tumblr:nemfrog" in resp.text
        assert "attachment" in resp.headers.get("content-disposition", "")


# ---------------------------------------------------------------------------
# GET /feeds — cross-entry image suppression (ISSUE-162)
# ---------------------------------------------------------------------------


IMG = "https://64.media.tumblr.com/aaa/bbb-01/s500x750/hash.jpg"
IMG_BIG = "https://72.media.tumblr.com/aaa/bbb-01/s1280x1920/hash.jpg"
OTHER_IMG = "https://64.media.tumblr.com/ccc/ddd-01/s500x750/other.jpg"


def _seed_reblog_pair(ctx, *, older_published: str, newer_published: str,
                      same_feed: bool = True, window_days: int | None = None):
    """Two entries carrying the same picture, newest first by publication."""
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        cat_id = feeds_db.upsert_category(conn, "art", "Art")
        feed_a = feeds_db.upsert_feed(
            conn, url="tumblr:a", title="A", site_url=None,
            source_type="tumblr", category_id=cat_id, poll_interval_minutes=60,
        )
        feed_b = feed_a if same_feed else feeds_db.upsert_feed(
            conn, url="tumblr:b", title="B", site_url=None,
            source_type="tumblr", category_id=None, poll_interval_minutes=60,
        )
        feeds_db.insert_entries(conn, feed_a, [
            EntryRecord(
                id=0, feed_id=feed_a, guid="newer", title="Newer", url=None,
                author=None, content_html=None, content_text=None,
                image_urls=[IMG_BIG], published_at=newer_published,
                fetched_at=newer_published, status="unread",
            ),
        ])
        feeds_db.insert_entries(conn, feed_b, [
            EntryRecord(
                id=0, feed_id=feed_b, guid="older", title="Older", url=None,
                author=None, content_html=None, content_text=None,
                image_urls=[IMG, OTHER_IMG], published_at=older_published,
                fetched_at=older_published, status="unread",
            ),
        ])
        if window_days is not None:
            feeds_db.set_image_dedupe_window_days(conn, window_days)
        conn.commit()
    return {"feed_a": feed_a, "feed_b": feed_b, "cat_id": cat_id}


def _by_title(body) -> dict:
    return {e["title"]: e for e in body["entries"]}


class TestImageSuppression:
    def test_repeat_inside_window_is_hidden_on_the_older_entry(self, ctx, client):
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
        )
        entries = _by_title(client.get("/istota/api/feeds").json())

        # Both entries still render — only the repeated tile goes.
        assert set(entries) == {"Newer", "Older"}
        assert entries["Newer"]["images"] == [IMG_BIG]
        assert entries["Newer"]["duplicate_image_count"] == 0
        assert entries["Older"]["images"] == [OTHER_IMG]
        assert entries["Older"]["duplicate_image_count"] == 1

    def test_repeat_outside_window_renders(self, ctx, client):
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-05-01T10:00:00+00:00",
        )
        entries = _by_title(client.get("/istota/api/feeds").json())

        assert entries["Older"]["images"] == [IMG, OTHER_IMG]
        assert entries["Older"]["duplicate_image_count"] == 0

    def test_window_zero_disables_suppression(self, ctx, client):
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
            window_days=0,
        )
        entries = _by_title(client.get("/istota/api/feeds").json())

        assert entries["Older"]["images"] == [IMG, OTHER_IMG]
        assert entries["Older"]["duplicate_image_count"] == 0

    def test_configured_window_is_honoured(self, ctx, client):
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-06-20T10:00:00+00:00",  # 26 days
            window_days=30,
        )
        entries = _by_title(client.get("/istota/api/feeds").json())

        assert entries["Older"]["images"] == [OTHER_IMG]

    def test_feed_filter_scopes_the_lookup(self, ctx, client):
        """Viewing one blog must not hide tiles because of another blog."""
        ids = _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
            same_feed=False,
        )
        entries = _by_title(
            client.get(f"/istota/api/feeds?feed_id={ids['feed_b']}").json()
        )

        assert set(entries) == {"Older"}
        assert entries["Older"]["images"] == [IMG, OTHER_IMG]
        assert entries["Older"]["duplicate_image_count"] == 0

    def test_category_filter_scopes_the_lookup(self, ctx, client):
        ids = _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
            same_feed=False,
        )
        # Only feed A is in the category, so within that view nothing repeats.
        entries = _by_title(
            client.get(f"/istota/api/feeds?category_id={ids['cat_id']}").json()
        )

        assert set(entries) == {"Newer"}
        assert entries["Newer"]["images"] == [IMG_BIG]

    def test_owner_outside_the_page_still_suppresses(self, ctx, client):
        """Paging must not resurrect a tile the previous page already showed."""
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
        )
        body = client.get("/istota/api/feeds?limit=1&offset=1").json()

        assert [e["title"] for e in body["entries"]] == ["Older"]
        assert body["entries"][0]["images"] == [OTHER_IMG]

    def test_read_state_does_not_change_suppression(self, ctx, client):
        """Marking the newer entry read (as the reader does while scrolling)
        must not make the hidden tile pop back into view."""
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
        )
        with feeds_db.connect(ctx.db_path) as conn:
            newer = next(
                e for e in feeds_db.list_entries(conn) if e.guid == "newer"
            )
            feeds_db.update_entry_status(conn, [newer.id], "read")
            conn.commit()

        entries = _by_title(client.get("/istota/api/feeds?status=unread").json())

        assert set(entries) == {"Older"}
        assert entries["Older"]["images"] == [OTHER_IMG]

    def test_starred_view_keeps_the_image_you_starred(self, ctx, client):
        """A starred post must not lose its picture to an unstarred repeat."""
        _seed_reblog_pair(
            ctx,
            newer_published="2026-07-16T10:00:00+00:00",
            older_published="2026-07-14T10:00:00+00:00",
        )
        with feeds_db.connect(ctx.db_path) as conn:
            older = next(
                e for e in feeds_db.list_entries(conn) if e.guid == "older"
            )
            feeds_db.update_entry_starred(conn, [older.id], True)
            conn.commit()

        entries = _by_title(client.get("/istota/api/feeds?starred=1").json())

        assert set(entries) == {"Older"}
        assert entries["Older"]["images"] == [IMG, OTHER_IMG]
        assert entries["Older"]["duplicate_image_count"] == 0


class TestImageDedupeWindowConfig:
    def test_get_config_reports_the_window(self, ctx, client):
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_image_dedupe_window_days(conn, 21)
            conn.commit()

        settings = client.get("/istota/api/feeds/config").json()["config"]["settings"]
        assert settings["image_dedupe_window_days"] == 21

    def test_put_config_round_trips_the_window(self, ctx, client):
        _seed(ctx)
        resp = _save_config(client, {"config": {
                "settings": {"image_dedupe_window_days": 7},
                "categories": [],
                "feeds": [],
            }},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_image_dedupe_window_days(conn) == 7

    def test_put_config_accepts_zero_as_off(self, ctx, client):
        _seed(ctx)
        _save_config(client, {"config": {
                "settings": {"image_dedupe_window_days": 0},
                "categories": [], "feeds": [],
            }},
        )
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_image_dedupe_window_days(conn) == 0

    def test_put_config_rejects_a_non_int_window(self, ctx, client):
        _seed(ctx)
        resp = _save_config(client, {"config": {
                "settings": {"image_dedupe_window_days": "soon"},
                "categories": [], "feeds": [],
            }},
        )
        assert resp.status_code == 400

    def test_put_config_rejects_a_negative_window(self, ctx, client):
        _seed(ctx)
        resp = _save_config(client, {"config": {
                "settings": {"image_dedupe_window_days": -1},
                "categories": [], "feeds": [],
            }},
        )
        assert resp.status_code == 400


class TestRetentionSettingsConfig:
    """The ``entry_retention_days`` / ``max_entries_per_feed`` wire shape.

    Both are per-user settings stored in ``schema_meta``. ``0`` is a real
    value on each ("no age pruning", "no maximum") and is distinct from unset,
    which resolves to the constant — so every assertion here has to tell those
    two apart rather than treating a falsy read as absent.
    """

    def _put(self, client, settings: dict, feeds: list[dict] | None = None):
        return _save_config(client, {"config": {
                "settings": settings,
                "categories": [],
                "feeds": feeds if feeds is not None else [],
            }},
        )

    # -- GET ----------------------------------------------------------------

    def test_get_omits_both_settings_when_unset(self, ctx, client):
        # A fresh database stores neither row, and the page's placeholder is
        # what shows the default. Sending a number the user never chose would
        # make the next save store it.
        _seed(ctx)
        settings = client.get("/istota/api/feeds/config").json()["config"]["settings"]
        assert "entry_retention_days" not in settings
        assert "max_entries_per_feed" not in settings

    def test_get_reports_stored_values(self, ctx, client):
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 30)
            feeds_db.set_max_entries_per_feed(conn, 250)
            conn.commit()

        settings = client.get("/istota/api/feeds/config").json()["config"]["settings"]
        assert settings["entry_retention_days"] == 30
        assert settings["max_entries_per_feed"] == 250

    def test_get_reports_zero_rather_than_omitting_it(self, ctx, client):
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 0)
            feeds_db.set_max_entries_per_feed(conn, 0)
            conn.commit()

        settings = client.get("/istota/api/feeds/config").json()["config"]["settings"]
        assert settings["entry_retention_days"] == 0
        assert settings["max_entries_per_feed"] == 0

    # -- PUT ----------------------------------------------------------------

    def test_put_round_trips_both_settings(self, ctx, client):
        _seed(ctx)
        resp = self._put(
            client, {"entry_retention_days": 45, "max_entries_per_feed": 1200},
        )
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) == 45
            assert feeds_db.get_max_entries_per_feed(conn) == 1200

    def test_put_stores_zero_as_a_value(self, ctx, client):
        _seed(ctx)
        assert self._put(
            client, {"entry_retention_days": 0, "max_entries_per_feed": 0},
        ).status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) == 0
            assert feeds_db.get_max_entries_per_feed(conn) == 0

    def test_put_without_the_keys_clears_both_stored_rows(self, ctx, client):
        # How the page clears a field: blanking the input deletes the key from
        # the payload, and the setting then falls back to the constant. The
        # wire has no separate "reset" verb.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 45)
            feeds_db.set_max_entries_per_feed(conn, 1200)
            conn.commit()

        assert self._put(client, {}).status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) is None
            assert feeds_db.get_max_entries_per_feed(conn) is None

    def test_put_preserves_the_other_settings(self, ctx, client):
        # The four settings share one object, and the save is wholesale — so a
        # retention edit must not drop the poll interval or the image window.
        _seed(ctx)
        resp = self._put(client, {
            "default_poll_interval_minutes": 45,
            "image_dedupe_window_days": 21,
            "entry_retention_days": 30,
            "max_entries_per_feed": 900,
        })
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_default_poll_interval(conn) == 45
            assert feeds_db.get_image_dedupe_window_days(conn) == 21
            assert feeds_db.get_entry_retention_days(conn) == 30
            assert feeds_db.get_max_entries_per_feed(conn) == 900

        settings = client.get("/istota/api/feeds/config").json()["config"]["settings"]
        assert settings == {
            "default_poll_interval_minutes": 45,
            "image_dedupe_window_days": 21,
            "entry_retention_days": 30,
            "max_entries_per_feed": 900,
        }

    # -- Validation ---------------------------------------------------------

    @pytest.mark.parametrize("key", [
        "entry_retention_days", "max_entries_per_feed",
    ])
    @pytest.mark.parametrize("bad", [-1, True, False, "90", "", 1.5, []])
    def test_put_rejects_a_malformed_value_without_storing_anything(
        self, ctx, client, key, bad,
    ):
        # Re-reading afterwards is the load-bearing half: a rejected payload
        # must not have written the feeds or categories half of the document
        # either, and a 400 alone cannot show that.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 90)
            feeds_db.set_max_entries_per_feed(conn, 5000)
            conn.commit()

        resp = self._put(client, {key: bad})
        assert resp.status_code == 400
        assert key in resp.json()["error"]
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) == 90
            assert feeds_db.get_max_entries_per_feed(conn) == 5000

    @pytest.mark.parametrize("key", [
        "entry_retention_days", "max_entries_per_feed",
    ])
    def test_put_treats_an_explicit_null_as_absent(self, ctx, client, key):
        # JSON `null` is the one non-integer that is not a 400: it means the
        # same thing an absent key does, so it clears rather than failing.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 90)
            feeds_db.set_max_entries_per_feed(conn, 5000)
            conn.commit()

        assert self._put(client, {key: None}).status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            reader = (
                feeds_db.get_entry_retention_days
                if key == "entry_retention_days"
                else feeds_db.get_max_entries_per_feed
            )
            assert reader(conn) is None

    def test_put_rejects_a_boolean_even_though_python_calls_it_an_int(
        self, ctx, client,
    ):
        # The control for the `isinstance(value, bool)` guard: without it
        # `True` stores as `1`, which is a one-entry-per-feed maximum.
        _seed(ctx)
        resp = self._put(client, {"max_entries_per_feed": True})
        assert resp.status_code == 400
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_max_entries_per_feed(conn) is None

    # -- The count-change refetch -------------------------------------------

    STALE = ('"abc"', "Wed, 01 Apr 2026 00:00:00 GMT", "2099-01-01T00:00:00+00:00")

    def _stale_validators(self, ctx) -> None:
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE feeds SET etag = ?, last_modified = ?, next_poll_at = ?",
                self.STALE,
            )
            conn.commit()

    def _feed_payload(self, ctx) -> list[dict]:
        # The PUT is wholesale-replace, so a payload that omits a feed deletes
        # it — and a deleted feed would satisfy "no stale validator" for the
        # wrong reason.
        with feeds_db.connect(ctx.db_path) as conn:
            return [{"url": f.url} for f in feeds_db.list_feeds(conn)]

    def _validator_state(self, ctx) -> list[tuple]:
        with feeds_db.connect(ctx.db_path) as conn:
            return [
                (f.etag, f.last_modified, f.next_poll_at)
                for f in feeds_db.list_feeds(conn)
            ]

    def test_a_changed_maximum_clears_validators_and_makes_feeds_due(
        self, ctx, client,
    ):
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)
        assert len(feeds) == 2

        resp = self._put(client, {"max_entries_per_feed": 100}, feeds=feeds)
        assert resp.status_code == 200
        assert self._validator_state(ctx) == [(None, None, None)] * 2

    def test_a_throttled_feed_keeps_its_standoff_through_a_maximum_change(
        self, ctx, client,
    ):
        # ISSUE-347's invariant is that a 429 never schedules sooner than a
        # success would. A settings save is user-triggered and repeatable, so
        # clearing `next_poll_at` here would hand the user a way to stampede a
        # host that has just turned us away, one save at a time. The validators
        # still go, because they only decide what the next request asks for.
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            first = feeds_db.list_feeds(conn)[0]
            conn.execute(
                "UPDATE feeds SET last_throttled_at = ? WHERE id = ?",
                ("2026-09-01T00:00:00+00:00", first.id),
            )
            conn.commit()

        resp = self._put(client, {"max_entries_per_feed": 100}, feeds=feeds)
        assert resp.status_code == 200

        with feeds_db.connect(ctx.db_path) as conn:
            by_url = {f.url: f for f in feeds_db.list_feeds(conn)}
        throttled = by_url[first.url]
        healthy = [f for u, f in by_url.items() if u != first.url][0]
        # The standoff survives; the validators do not.
        assert throttled.next_poll_at == self.STALE[2]
        assert (throttled.etag, throttled.last_modified) == (None, None)
        # Its neighbour is still made due, so the narrowing is targeted rather
        # than a blanket refusal to reset.
        assert healthy.next_poll_at is None

    def test_an_erroring_feed_keeps_its_backoff_through_a_maximum_change(
        self, ctx, client,
    ):
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            first = feeds_db.list_feeds(conn)[0]
            conn.execute(
                "UPDATE feeds SET error_count = 3 WHERE id = ?", (first.id,),
            )
            conn.commit()

        resp = self._put(client, {"max_entries_per_feed": 100}, feeds=feeds)
        assert resp.status_code == 200

        with feeds_db.connect(ctx.db_path) as conn:
            by_url = {f.url: f for f in feeds_db.list_feeds(conn)}
        assert by_url[first.url].next_poll_at == self.STALE[2]

    def test_an_unchanged_effective_maximum_leaves_the_validators_alone(
        self, ctx, client,
    ):
        # Sending the default explicitly resolves to the same effective
        # maximum, so nothing has to be refetched. Without the comparison
        # every save would force a full body from every feed.
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        resp = self._put(client, {"max_entries_per_feed": 5000}, feeds=feeds)
        assert resp.status_code == 200
        assert self._validator_state(ctx) == [self.STALE] * 2

    def test_an_age_only_change_leaves_the_validators_alone(self, ctx, client):
        # The age window deletes on a stored clock and admits nothing, so a
        # refetch would buy it nothing.
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        resp = self._put(client, {"entry_retention_days": 30}, feeds=feeds)
        assert resp.status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) == 30
        assert self._validator_state(ctx) == [self.STALE] * 2

    def test_clearing_a_non_default_maximum_back_to_the_default_refetches(
        self, ctx, client,
    ):
        # Clearing a lowered maximum raises the effective one, so the next
        # poll has to fetch a full body to fill the restored budget. The
        # comparison is between *resolved* values for this reason: a raw
        # stored-value comparison would also fire on a save that merely wrote
        # the default down explicitly.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 100)
            conn.commit()
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        assert self._put(client, {}, feeds=feeds).status_code == 200
        assert self._validator_state(ctx) == [(None, None, None)] * 2

    def test_writing_the_default_down_explicitly_does_not_refetch(
        self, ctx, client,
    ):
        # The control for the test above: the stored row changes from absent
        # to `5000` while the effective maximum does not, so nothing is due.
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        assert self._put(
            client, {"max_entries_per_feed": 5000}, feeds=feeds,
        ).status_code == 200
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_max_entries_per_feed(conn) == 5000
        assert self._validator_state(ctx) == [self.STALE] * 2

    def test_turning_the_maximum_off_refetches(self, ctx, client):
        _seed(ctx)
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        assert self._put(
            client, {"max_entries_per_feed": 0}, feeds=feeds,
        ).status_code == 200
        assert self._validator_state(ctx) == [(None, None, None)] * 2

    @pytest.mark.parametrize("key", [
        "entry_retention_days", "max_entries_per_feed",
    ])
    def test_put_rejects_a_value_the_prune_could_not_express(
        self, ctx, client, key,
    ):
        # The ceiling is not taste. `now - timedelta(days=1_000_000)` raises
        # OverflowError, and a maximum at or above 2**63 cannot be bound as a
        # SQLite integer — either raises out of `prune_feeds` on every run, so
        # the daily prune job fails until it auto-disables and retention stops
        # for that user with nothing saying why. Stored once, it is unreachable
        # from the API that stored it.
        _seed(ctx)
        for bad in (routes.MAX_RETENTION_SETTING + 1, 10**6, 2**63, 10**9):
            resp = self._put(client, {key: bad})
            assert resp.status_code == 400, bad
            assert key in resp.json()["error"]

        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) is None
            assert feeds_db.get_max_entries_per_feed(conn) is None

    @pytest.mark.parametrize("key", [
        "entry_retention_days", "max_entries_per_feed",
    ])
    def test_put_accepts_the_ceiling_itself(self, ctx, client, key):
        # The control for the test above: the bound is inclusive, so it rejects
        # what the prune cannot express and nothing else.
        _seed(ctx)
        resp = self._put(client, {key: routes.MAX_RETENTION_SETTING})
        assert resp.status_code == 200

    def test_the_ceiling_is_a_value_the_prune_can_actually_run_on(self, ctx):
        # Ties the number to the failure it exists to prevent rather than to a
        # comment: at the ceiling both passes complete, one above the age
        # cutoff is still expressible but the point is that nothing between
        # here and the overflow is reachable through the API.
        from datetime import datetime, timedelta, timezone

        cutoff = datetime.now(timezone.utc) - timedelta(
            days=routes.MAX_RETENTION_SETTING,
        )
        assert cutoff.isoformat()

        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.prune_entries_to_feed_cap(
                conn, max_entries_per_feed=routes.MAX_RETENTION_SETTING,
            )

    @pytest.mark.parametrize("bad", [[], 0, "", False, "nope", 5])
    def test_put_rejects_a_non_object_settings_rather_than_wiping_them(
        self, ctx, client, bad,
    ):
        # A *falsy* non-dict used to collapse to `{}` before the isinstance
        # check could see it, skip validation whole, and then clear every
        # stored setting on a 200 — which turns an `entry_retention_days` of 0
        # ("never prune") into the 90-day default, i.e. deletion switched on by
        # a malformed request.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_entry_retention_days(conn, 0)
            feeds_db.set_max_entries_per_feed(conn, 0)
            conn.commit()

        resp = _save_config(client, {"config": {"settings": bad, "categories": [], "feeds": []}},
        )
        assert resp.status_code == 400
        assert "settings must be an object" in resp.json()["error"]
        with feeds_db.connect(ctx.db_path) as conn:
            assert feeds_db.get_entry_retention_days(conn) == 0
            assert feeds_db.get_max_entries_per_feed(conn) == 0

    def test_put_still_treats_a_null_settings_as_absent(self, ctx, client):
        # `null` meant "no settings" before the check above went in and still
        # does — the check narrows falsy non-dicts, not the absent case.
        _seed(ctx)
        resp = _save_config(client, {"config": {"settings": None, "categories": [], "feeds": []}},
        )
        assert resp.status_code == 200

    def test_a_raised_maximum_refetches_too(self, ctx, client):
        # The rule is "changed", not "raised" — but raising is the direction
        # the reset exists for, and it was the one with no test of its own.
        _seed(ctx)
        with feeds_db.connect(ctx.db_path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 100)
            conn.commit()
        self._stale_validators(ctx)
        feeds = self._feed_payload(ctx)

        assert self._put(
            client, {"max_entries_per_feed": 400}, feeds=feeds,
        ).status_code == 200
        assert self._validator_state(ctx) == [(None, None, None)] * 2


# ---------------------------------------------------------------------------
# The web add seam normalizes too (ISSUE-432)
# ---------------------------------------------------------------------------


class TestTheConfigEndpointNormalizesFeedUrls:
    """The settings save is one of the four places a feed URL is stored.

    Normalizing here only ever rewrites a provider identifier that could not
    have fetched, so no working feed's URL moves under the wholesale-replace
    delete sweep at the end of the same handler.
    """

    def _put(self, client, feeds):
        return _save_config(client, {"config": {"settings": {}, "categories": [], "feeds": feeds}},
        )

    def test_a_stray_leading_slash_is_stored_canonically(self, ctx, client):
        resp = self._put(client, [{"url": "arena:/example-channel"}])
        assert resp.status_code == 200

        with feeds_db.connect(ctx.db_path) as conn:
            assert [f.url for f in feeds_db.list_feeds(conn)] == [
                "arena:example-channel",
            ]

    def test_an_identifier_with_nothing_left_is_a_400(self, ctx, client):
        """Not a skip: the save deletes anything the payload omits, so a
        dropped feed is a deleted feed."""
        _seed(ctx)
        resp = self._put(client, [{"url": "arena:/"}])
        assert resp.status_code == 400
        assert "unusable feed url" in resp.json()["error"]

        with feeds_db.connect(ctx.db_path) as conn:
            assert len(feeds_db.list_feeds(conn)) == 2

    def test_an_rss_url_survives_the_round_trip_unchanged(self, ctx, client):
        url = "https://example.com/deep/path/feed.xml?x=1"
        assert self._put(client, [{"url": url}]).status_code == 200

        with feeds_db.connect(ctx.db_path) as conn:
            assert [f.url for f in feeds_db.list_feeds(conn)] == [url]

    def test_saving_the_page_does_not_delete_a_row_stored_before_the_fix(
        self, ctx, client,
    ):
        """The one that costs data if it is wrong.

        The page renders each feed's *stored* URL and PUTs it back, so a
        pre-ISSUE-432 row arrives spelled the old way. Canonicalizing it here
        would upsert a second row and then sweep the original — entries, stars
        and read state with it, by cascade — on a 200, and change the feed id
        every bookmark and `--id` refers to.
        """
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="arena:/legacy-channel", title="Legacy", site_url=None,
                source_type="arena", category_id=None, poll_interval_minutes=60,
            )
            feeds_db.insert_entries(conn, feed_id, [
                EntryRecord(
                    id=0, feed_id=feed_id, guid="block-1", title="Block One",
                    url=None, author=None, content_html="<p>x</p>",
                    content_text="x", image_urls=[],
                    published_at="2026-09-01T00:00:00+00:00",
                    fetched_at="2026-09-01T00:00:00+00:00", status="read",
                ),
            ])
            conn.commit()

        # Exactly what the page sends back: the stored spelling.
        payload = client.get("/istota/api/feeds/config").json()["config"]["feeds"]
        assert [f["url"] for f in payload] == ["arena:/legacy-channel"]

        resp = self._put(client, [{"url": f["url"]} for f in payload])
        assert resp.status_code == 200
        assert resp.json()["sync"]["feeds_removed"] == 0

        with feeds_db.connect(ctx.db_path) as conn:
            feeds = feeds_db.list_feeds(conn)
            entries = feeds_db.list_entries(conn)
        assert [(f.id, f.url) for f in feeds] == [(feed_id, "arena:/legacy-channel")]
        assert [e.guid for e in entries] == ["block-1"]

    def test_a_non_string_url_is_not_a_500(self, ctx, client):
        """`_validate_feeds_config` coerces with `str()`, so a numeric url
        reaches the apply loop; it used to be coerced there too."""
        resp = self._put(client, [{"url": 12345}])
        assert resp.status_code == 200

        with feeds_db.connect(ctx.db_path) as conn:
            assert [f.url for f in feeds_db.list_feeds(conn)] == ["12345"]

    def test_a_feed_whose_url_normalizes_is_not_deleted_and_recreated_twice(
        self, ctx, client,
    ):
        """Saving the same page twice is idempotent once the row is canonical."""
        assert self._put(client, [{"url": "arena:/example-channel"}]).status_code == 200
        resp = self._put(client, [{"url": "arena:example-channel"}])
        assert resp.status_code == 200
        assert resp.json()["sync"]["feeds_removed"] == 0

        with feeds_db.connect(ctx.db_path) as conn:
            assert [f.url for f in feeds_db.list_feeds(conn)] == [
                "arena:example-channel",
            ]


# ---------------------------------------------------------------------------
# Sources: Gmail labels, addresses and folders of a mail account
# ---------------------------------------------------------------------------

SOURCES = "/istota/api/feeds/sources"
READ_LATER = "Gmail could not be read. Istota will try again."


class Web:
    """The router over a real config: two users, Google and a Gmail mailbox."""

    def __init__(self, base, mailbox):
        self.install, self.google, self.mailbox = base, base.google, mailbox
        self.user = "alice"
        for user in ("alice", "bob"):
            with base.feeds(user) as conn:
                feeds_db.ensure_category(conn, "newsletters")
                feeds_db.upsert_category(conn, "work", "Work mail")
                conn.commit()
        app = FastAPI()
        app.include_router(router, prefix="/istota/api/feeds")
        app.dependency_overrides[require_auth] = lambda: {"username": self.user}
        app.state.istota_config = base.config
        self.app, self.client = app, TestClient(app)

    def __call__(self, method, path="", **kwargs):
        return self.client.request(method, SOURCES + path, **kwargs)

    def ok(self, method, path="", **kwargs):
        response = self(method, path, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    def refused(self, status, method, path="", **kwargs):
        response = self(method, path, **kwargs)
        assert response.status_code == status, response.text
        return response.json()

    def page(self):
        return self.ok("GET")

    def add(self, label_id="Label_1", **body):
        return self.ok("POST", json={"label_id": label_id, **body})["source"]

    def rows(self, sql, *args, user="alice"):
        with self.install.feeds(user) as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    def issue(self, source_id, identity="list:ledger.example.com", title="The Weekly Ledger",
              text="Good morning.", mid="m1", user="alice"):
        """An issue as a poll stores it. Returns the feed's id."""
        now = datetime(2026, 5, 3, tzinfo=timezone.utc)
        with self.install.feeds(user) as conn:
            feed_id = sources.route_identity(
                conn, source_id, identity=identity, title=title,
                subject="Issue 1", text=text, now=now)
            if feed_id is not None:
                sources.store_message(conn, feed_id, FetchedItem(
                    guid=f"gmail:{mid}", title="Issue 1", published_at=now.isoformat(),
                ), now=now)
            conn.commit()
        return feed_id


@pytest.fixture
def web(install, monkeypatch):  # noqa: F811 — the imported fixture
    mailbox = FakeGmail()
    monkeypatch.setattr(gmail_api, "new_client", lambda: mailbox.client())
    install.grant(READ, DRIVE)
    return Web(install, mailbox)


@pytest.fixture
def two(web):
    """A label with two mail feeds: its id, and theirs."""
    source = web.add(category="newsletters")
    web.issue(source["id"])
    web.issue(source["id"], "from:notes@harbour.example.com", "Harbour Notes", mid="m2")
    harbour, ledger = web.page()["sources"][0]["feeds"]
    return source["id"], ledger, harbour


class TestSourcesPage:
    def test_an_empty_page(self, web):
        assert web.page() == {
            "access": "ok", "aliases": "catchall_off", "folders": "ok", "mail_accounts": [],
            "categories": [
                {"slug": "newsletters", "title": "newsletters"},
                {"slug": "work", "title": "Work mail"},
            ],
            "sources": [],
        }

    def test_mail_accounts_turned_off_are_told_from_none_connected(self, web):
        web.install.config.mail_accounts.enabled = False
        page = web.page()
        assert (page["folders"], page["mail_accounts"]) == ("mail_accounts_disabled", [])

    def test_a_source_with_its_mail_feeds(self, web, two):
        source_id, ledger, harbour = two
        with web.install.feeds() as conn:
            conn.execute(
                "UPDATE feed_sources SET mailbox = 'alice@mailbox.example', skipped_auth = 1, "
                "skipped_transactional = 2, skipped_unreadable = 3, last_error = 'Later.', "
                "last_error_reason = 'gmail_unavailable', error_count = 1, "
                "last_fetched_at = '2026-05-03T00:00:00+00:00'")
            conn.commit()
        page = web("GET")
        assert page.json()["sources"] == [{
            "id": source_id, "kind": "gmail", "label": "Newsletters", "label_id": "Label_1",
            "account": None, "folder": None, "addresses": [], "held": 0,
            "category": "newsletters", "poll_interval_minutes": 15,
            "group_by": "sender", "skip_auth": True, "skip_transactional": True,
            "last_fetched_at": "2026-05-03T00:00:00+00:00", "last_throttled_at": None,
            "last_error": "Later.", "last_error_reason": "gmail_unavailable", "error_count": 1,
            "skipped": {"transactional": 2, "auth": 1, "unreadable": 3},
            "feeds": [harbour, ledger],
        }]
        assert ledger == {
            "id": ledger["id"], "feed_id": ledger["feed_id"], "title": "The Weekly Ledger",
            "category": "newsletters", "match_text": "", "removed": False,
            "last_post_at": "2026-05-03T00:00:00+00:00",
        }
        # Neither the mailbox nor the address an identity is made of.
        assert "@" not in page.text

    @pytest.mark.parametrize("state,expected", [
        ("gone", "not_connected"), ("off", "not_connected"), ("drive", "access_not_granted"),
        ("ceiling", "access_not_granted"), ("refused", "reconnect_needed"), ("full", "ok"),
    ])
    def test_access_is_told_without_asking_google(self, web, state, expected):
        with web.install.framework() as conn:
            if state == "gone":
                conn.execute("DELETE FROM google_oauth_tokens")
            if state == "refused":
                conn.execute("UPDATE google_oauth_tokens SET refused_at = '2026-05-01T00:00:00Z'")
        if state == "off":
            web.install.config.google_workspace.enabled = False
        if state == "ceiling":
            web.install.config.google_workspace.scopes = [DRIVE]
        if state in ("drive", "full"):
            web.install.grant(DRIVE, *([FULL] if state == "full" else []))
        assert web.page()["access"] == expected
        assert web.google.asked == [] and web.mailbox.calls == []


class TestGmailLabels:
    def test_the_users_own_labels_by_name(self, web):
        web.mailbox.labels.insert(0, {"id": "Label_9", "name": "weekly", "type": "user"})
        assert web.ok("GET", "/gmail/labels") == {"labels": [
            {"id": "Label_1", "name": "Newsletters"},
            {"id": "Label_2", "name": "Private"},
            {"id": "Label_9", "name": "weekly"},
        ]}
        assert web.google.asked == [[READ]]
        assert [c.url.path.rsplit("/", 1)[-1] for c in web.mailbox.calls] == ["labels"]

    @pytest.mark.parametrize("answer", [
        httpx.Response(400, json={"error": "invalid_scope", "error_description": "upstream"}),
        httpx.Response(200, json={"access_token": TOKEN, "scope": f"{READ} {DRIVE}"}),
        httpx.Response(503, text="upstream"),
    ])
    @pytest.mark.parametrize("request_", [
        ("GET", "/gmail/labels", None), ("POST", "", {"label_id": "Label_1"}),
    ])
    def test_without_a_narrow_token_gmail_is_not_asked(self, web, answer, request_, caplog):
        caplog.set_level("DEBUG")
        web.google.answer = lambda scopes: answer
        method, path, body = request_
        assert web.refused(502, method, path, json=body) == {
            "error": READ_LATER, "code": "token_error"}
        assert web.mailbox.calls == [] and web.page()["sources"] == []
        assert TOKEN not in caplog.text and WIDE not in caplog.text

    @pytest.mark.parametrize("request_", [
        ("GET", "/gmail/labels", None), ("POST", "", {"label_id": "Label_1"}),
    ])
    def test_missing_access_is_named(self, web, request_):
        method, path, body = request_
        web.google.answer = lambda scopes: httpx.Response(400, json=DEAD)
        assert web.refused(409, method, path, json=body) == {
            "error": "Google needs to be connected again.", "code": "reconnect_needed"}
        assert web.page()["access"] == "reconnect_needed"
        web.install.grant(DRIVE)
        assert web.refused(409, method, path, json=body) == {
            "error": "Gmail access is not granted. Allow it in Settings.",
            "code": "access_not_granted"}
        with web.install.framework() as conn:
            conn.execute("DELETE FROM google_oauth_tokens")
        assert web.refused(409, method, path, json=body) == {
            "error": "Google is not connected. Connect it in Settings.", "code": "not_connected"}
        assert web.page()["sources"] == [] and web.mailbox.calls == []

    @pytest.mark.parametrize("upstream,status,code", [
        (401, 409, "reconnect_needed"), (403, 502, "gmail_refused"),
        (429, 502, "gmail_unavailable"), (500, 502, "gmail_unavailable"),
    ])
    def test_gmail_failing_is_told_in_our_own_words(self, web, upstream, status, code, caplog):
        caplog.set_level("DEBUG")
        web.mailbox.failures["labels"] = upstream
        answer = web.refused(status, "GET", "/gmail/labels")
        assert answer["code"] == code
        assert answer["error"] in (READ_LATER, "Google needs to be connected again.")
        assert "@" not in answer["error"] and "backend error" not in caplog.text
        assert TOKEN not in caplog.text


def test_a_post_names_its_sender_where_the_feeds_name_does_not(web):
    now = datetime(2026, 5, 3, tzinfo=timezone.utc)
    source = web.add(group_by="label")
    with web.install.feeds() as conn:
        feed_id = sources.route_identity(
            conn, source["id"], identity="label:all", title="Harbour Notes",
            subject="", text="", now=now)
        for n, author in enumerate(["Max Renn", "harbour notes", None]):
            sources.store_message(conn, feed_id, FetchedItem(
                guid=f"gmail:{n}", title=f"Post {n}", author=author), now=now)
        rss = feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title="Example", site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30)
        feeds_db.insert_entries(conn, rss, [feeds_db.entry_record(
            rss, FetchedItem(guid="r", title="Post 3", author="Max Renn"),
            fetched_at=now.isoformat())])
        conn.commit()
    entries = web.client.get("/istota/api/feeds").json()["entries"]
    assert {e["title"]: e["sender"] for e in entries} == {
        "Post 0": "Max Renn", "Post 1": "", "Post 2": "", "Post 3": ""}


class TestAddingALabel:
    def test_it_is_checked_with_gmail_stored_and_due(self, web):
        source = web.add(
            category="work", poll_interval_minutes=30, group_by="label",
            skip_auth=False, skip_transactional=False)
        assert (source["label"], source["category"]) == ("Newsletters", "work")
        assert source["poll_interval_minutes"] == 30 and source["skip_transactional"] is False
        assert (source["group_by"], source["skip_auth"]) == ("label", False)
        assert web.page()["sources"] == [source]
        [row] = web.rows("SELECT * FROM feed_sources")
        assert (row["url"], row["label_id"]) == ("gmail:Newsletters", "Label_1")
        with web.install.feeds() as conn:
            assert len(sources.sources_due_for_poll(conn)) == 1
        assert web.google.asked == [[READ]]

    def test_the_settings_have_defaults(self, web):
        source = web.add()
        assert (source["category"], source["poll_interval_minutes"]) == (None, 15)
        assert source["skip_transactional"] is True and source["skip_auth"] is True
        assert source["group_by"] == "sender"

    @pytest.mark.parametrize("label_id", ["INBOX", "Label_404"])
    def test_a_system_label_and_one_that_is_gone_are_refused(self, web, label_id):
        answer = web.refused(400, "POST", json={"label_id": label_id})
        assert answer["code"] == "label_not_found"
        assert web.page()["sources"] == []

    def test_a_label_already_added_is_refused(self, web):
        web.add()
        web.mailbox.labels[1]["name"] = "Renamed"
        answer = web.refused(400, "POST", json={"label_id": "Label_1"})
        assert answer == {"error": 'This label is already added, as "Newsletters".'}
        assert len(web.page()["sources"]) == 1

    @pytest.mark.parametrize("body", [
        {}, {"label_id": 1}, {"label_id": ""}, [], "Label_1",
        {"label_id": "Label_1", "category": "nowhere"},
        {"label_id": "Label_1", "category": 1},
        {"label_id": "Label_1", "poll_interval_minutes": 4},
        {"label_id": "Label_1", "poll_interval_minutes": 10**30},
        {"label_id": "Label_1", "poll_interval_minutes": True},
        {"label_id": "Label_1", "poll_interval_minutes": "15"},
        {"label_id": "Label_1", "skip_transactional": "no"},
        {"label_id": "Label_1", "skip_auth": 0},
        {"label_id": "Label_1", "group_by": "day"},
        {"label_id": "Label_1", "group_by": None},
    ])
    def test_a_malformed_request_is_refused(self, web, body):
        assert web.refused(400, "POST", json=body)["error"]
        assert web.page()["sources"] == []

    def test_a_body_that_is_not_json(self, web):
        assert web.refused(400, "POST", content=b"{")["error"]

    def test_the_databases_are_free_while_google_is_asked(self, web):
        paths = [web.install.config.db_path, web.install.config.module_db_path("alice", "feeds")]
        free = []

        def check():
            for path in paths:
                with sqlite3.connect(path, timeout=0) as other:
                    other.execute("CREATE TABLE IF NOT EXISTS written_meanwhile (x)")
                    other.commit()
                    free.append(other.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0])

        given = web.google.answer
        web.google.answer = lambda scopes: check() or given(scopes)
        web.mailbox.failures["labels"] = lambda request: check()
        web.add()
        assert free == [0, 0, 0, 0]


class TestChangingASource:
    def test_only_what_is_named_changes(self, web, two):
        source_id, _, harbour = two
        web.ok("PATCH", f"/{source_id}/feeds/{harbour['id']}", json={"category": None})
        source = web.ok("PATCH", f"/{source_id}", json={"category": "work"})["source"]
        assert (source["category"], source["poll_interval_minutes"]) == ("work", 15)
        # The one the user moved elsewhere stays there.
        assert {n["title"]: n["category"] for n in source["feeds"]} == {
            "The Weekly Ledger": "work", "Harbour Notes": None}
        source = web.ok("PATCH", f"/{source_id}", json={
            "poll_interval_minutes": 60, "skip_transactional": False,
            "group_by": "label", "skip_auth": False})["source"]
        assert (source["group_by"], source["skip_auth"]) == ("label", False)
        assert (source["category"], source["poll_interval_minutes"]) == ("work", 60)
        assert source["skip_transactional"] is False
        assert web.ok("PATCH", f"/{source_id}", json={"category": None})["source"]["category"] is None

    @pytest.mark.parametrize("body", [
        {"poll_interval_minutes": 1}, {"poll_interval_minutes": None},
        {"skip_transactional": None}, {"category": "nowhere"}, [],
        {"category": "work", "group_by": "day"}, {"skip_auth": "no"},
    ])
    def test_a_refused_change_changes_nothing(self, web, two, body):
        before = web.page()
        web.refused(400, "PATCH", f"/{two[0]}", json=body)
        assert web.page() == before

    def test_removing_it_takes_its_feeds_and_their_entries(self, web, two):
        assert web.ok("DELETE", f"/{two[0]}") == {"status": "ok"}
        assert web.page()["sources"] == []
        assert web.rows("SELECT id FROM feeds") == web.rows("SELECT id FROM feed_entries") == []
        web.refused(404, "DELETE", f"/{two[0]}")

    def test_refresh_makes_it_due_and_leaves_a_poll_its_claim(self, web, two):
        web.add("Label_2")
        with web.install.feeds() as conn:
            conn.execute("UPDATE feed_sources SET next_poll_at = '2099-01-01T00:00:00+00:00', "
                         "poll_claimed_until = '2099-01-01T00:00:00+00:00'")
            conn.commit()
        answer = web.ok("POST", f"/{two[0]}/refresh")
        assert answer["status"] == "queued" and answer["source"]["id"] == two[0]
        assert web.rows("SELECT next_poll_at, poll_claimed_until FROM feed_sources ORDER BY id") == [
            {"next_poll_at": None, "poll_claimed_until": "2099-01-01T00:00:00+00:00"},
            {"next_poll_at": "2099-01-01T00:00:00+00:00",
             "poll_claimed_until": "2099-01-01T00:00:00+00:00"},
        ]


class TestChangingAMailFeed:
    def test_title_and_category(self, web, two):
        source_id, ledger, _ = two
        source = web.ok("PATCH", f"/{source_id}/feeds/{ledger['id']}", json={
            "title": "Ledger", "category": "work"})["source"]
        assert {**ledger, "title": "Ledger", "category": "work"} in source["feeds"]
        reader = web.client.get("/istota/api/feeds").json()
        assert ("Ledger", "work") in {
            (f["title"], f["category"]["title"].split()[0].lower()) for f in reader["feeds"]}

    def test_remove_and_restore(self, web, two):
        source_id, ledger, harbour = two
        path = f"/{source_id}/feeds/{ledger['id']}"
        source = web.ok("POST", f"{path}/remove")["source"]
        removed = {**ledger, "feed_id": None, "category": None, "last_post_at": None,
                   "removed": True}
        assert source["feeds"] == [harbour, removed]
        assert web.issue(source_id, mid="m3") is None
        web.refused(400, "PATCH", path, json={"title": "Ledger"})
        source = web.ok("POST", f"{path}/restore")["source"]
        [restored] = [n for n in source["feeds"] if n["id"] == ledger["id"]]
        assert restored["removed"] is False and restored["feed_id"] is not None
        assert web.issue(source_id, mid="m3") == restored["feed_id"]

    def test_no_issue_is_stored_between_the_check_and_the_change(self, web, two, monkeypatch):
        """A poll routes and stores in one transaction, so holding the lock from
        the first read puts it wholly before the removal or after it."""
        seen, read = [], sources.get_mail_feed
        monkeypatch.setattr(sources, "get_mail_feed", lambda conn, nid: (
            seen.append(conn.in_transaction), read(conn, nid))[1])
        web.ok("POST", f"/{two[0]}/feeds/{two[1]['id']}/remove")
        assert seen[0] is True

    def test_a_feed_deleted_some_other_way_shows_as_removed(self, web, two):
        with web.install.feeds() as conn:
            conn.execute("DELETE FROM feeds WHERE id = ?", (two[1]["feed_id"],))
            conn.commit()
        assert web.rows("SELECT removed_at FROM mail_feeds WHERE id = ?", two[1]["id"]) == [
            {"removed_at": None}]
        [source] = web.page()["sources"]
        assert [n["removed"] for n in source["feeds"]] == [False, True]

    def test_merge(self, web, two):
        source_id, ledger, harbour = two
        source = web.ok("POST", f"/{source_id}/feeds/{harbour['id']}/merge",
                        json={"into": ledger["id"]})["source"]
        assert {n["feed_id"] for n in source["feeds"]} == {ledger["feed_id"]}
        assert {n["title"] for n in source["feeds"]} == {"The Weekly Ledger"}
        assert len(web.rows("SELECT id FROM feed_entries")) == 2

    def test_split(self, web, two):
        source_id, ledger, _ = two
        source = web.ok("POST", f"/{source_id}/feeds/{ledger['id']}/split",
                        json={"match_text": "Weekend edition", "title": "Weekend"})["source"]
        [weekend] = [n for n in source["feeds"] if n["title"] == "Weekend"]
        assert weekend["match_text"] == "Weekend edition"
        assert web.issue(source_id, text="The weekend edition.", mid="m3") == weekend["feed_id"]

    @pytest.mark.parametrize("path,body", [
        ("", {"title": " "}), ("", {"title": None}), ("", {"category": "nowhere"}), ("", []),
        ("/split", {"match_text": "abc", "title": "Weekend"}), ("/split", {"title": "Weekend"}),
        ("/split", {"match_text": "Weekend edition"}),
        ("/merge", {}), ("/merge", {"into": "1"}), ("/merge", {"into": True}),
    ])
    def test_a_refused_change_changes_nothing(self, web, two, path, body):
        before = web.page()
        method = "POST" if path else "PATCH"
        answer = web.refused(400, method, f"/{two[0]}/feeds/{two[1]['id']}{path}", json=body)
        assert answer["error"] and web.page() == before

    def test_merging_into_what_is_not_there(self, web, two):
        path = f"/{two[0]}/feeds/{two[1]['id']}/merge"
        web.refused(400, "POST", path, json={"into": two[1]["id"]})
        web.refused(404, "POST", path, json={"into": 999})
        web.refused(404, "POST", path, json={"into": 10**30})


DOMAIN = "bot.example.com"


@pytest.fixture
def mail(web):
    """The same, with addresses of Istota's own switched on."""
    web.install.config.email = EmailConfig(
        enabled=True, bot_email=f"istota@{DOMAIN}", catchall_domain=True)
    return web


def _address(web, name="Projects", **body):
    """A source made with its first address."""
    return web.ok("POST", "/alias", json={"name": name, **body})["source"]


def _aliases(web, user="alice"):
    """The address rows of a user, oldest first."""
    with web.install.framework() as conn:
        return list(reversed(aliases.list_aliases(conn, user)))


def _file(web, address_id, subject="Confirm your subscription", user="alice"):
    with web.install.framework() as conn:
        alias = aliases.get_own_alias_by_id(conn, user, address_id)
        assert aliases.file_message(
            conn, web.install.config, alias, sender="list@example.org", subject=subject, body="Hi")


class TestAnAddress:
    def test_it_is_made_with_its_source(self, mail):
        source = _address(
            mail, " Projects ", category="work", group_by="label", skip_auth=False,
            skip_transactional=False)
        [alias] = _aliases(mail)
        assert source == {
            "id": source["id"], "kind": "alias", "label": "Projects", "label_id": None,
            "account": None, "folder": None, "held": 0,
            "addresses": [{"id": alias.id, "address": alias.alias, "status": "live",
                           "last_received_at": None, "held": 0}],
            "category": "work", "poll_interval_minutes": 15,
            "group_by": "label", "skip_auth": False, "skip_transactional": False,
            "last_fetched_at": None, "last_throttled_at": None, "last_error": None,
            "last_error_reason": None, "error_count": 0,
            "skipped": {"transactional": 0, "auth": 0, "unreadable": 0}, "feeds": [],
        }
        assert alias.alias.endswith(f"@{DOMAIN}") and alias.label == "Projects"
        page = mail.page()
        assert page["aliases"] == "ok" and page["sources"] == [source]
        assert mail.google.asked == [] and mail.mailbox.calls == []

    def test_the_settings_have_defaults(self, mail):
        source = _address(mail)
        assert (source["category"], source["group_by"]) == (None, "sender")
        assert source["skip_auth"] is True and source["skip_transactional"] is True

    def test_no_answer_holds_the_token(self, mail):
        """Who knows it knows nothing an address tells, but it is on no surface."""
        source = _address(mail)
        mail.issue(source["id"])
        [token] = [r["label_id"] for r in mail.rows("SELECT label_id FROM feed_sources")]
        [alias] = _aliases(mail)
        answers = [
            mail("GET"), mail("PATCH", f"/{source['id']}", json={"name": "Work"}),
            mail("POST", f"/{source['id']}/refresh"), mail("POST", f"/{source['id']}/addresses"),
            mail("POST", f"/{source['id']}/addresses/{alias.id}/revoke"),
            mail("POST", "/alias", json={"name": "Work"}),
        ]
        assert token and not any(token in a.text or "feed_ref" in a.text for a in answers)
        assert not any("alias:" in a.text or "mail-feed:" in a.text for a in answers)

    def test_with_catch_all_off_none_is_made(self, mail):
        kept = _address(mail)
        mail.install.config.email.catchall_domain = False
        for path, body in (("/alias", {"name": "Work"}), (f"/{kept['id']}/addresses", None)):
            answer = mail.refused(409, "POST", path, json=body)
            assert answer == {
                "error": "Addresses for mail are turned off on this server.",
                "code": "catchall_off"}
        page = mail.page()
        assert page["aliases"] == "catchall_off" and page["sources"] == [kept]

    def test_over_the_limit_no_source_is_left(self, mail):
        kept = _address(mail)
        mail.install.config.email.alias.max_aliases_per_user = 1
        for path, body in (("/alias", {"name": "Work"}), (f"/{kept['id']}/addresses", None)):
            answer = mail.refused(409, "POST", path, json=body)
            assert answer["code"] == "limit" and "alice" not in answer["error"]
        assert mail.page()["sources"] == [kept]

    @pytest.mark.parametrize("name", [
        "", "  ", "projects", "notes@example.com", "x" * 61, "one\ntwo", "\ud800", 7, None])
    def test_a_refused_name_is_told_beside_the_field(self, mail, name):
        kept = _address(mail)
        other = _address(mail, "Work")
        for method, path in (("POST", "/alias"), ("PATCH", f"/{other['id']}")):
            answer = mail.refused(
                400, method, path, content=json.dumps({"name": name}).encode())
            assert answer["error"] and answer["field"] == "name"
            assert "alias:" not in answer["error"]
        assert mail.page()["sources"] == [kept, other] and len(_aliases(mail)) == 2

    @pytest.mark.parametrize("body", [
        {}, [], {"name": "Work", "category": "nowhere"}, {"name": "Work", "category": 1},
        {"name": "Work", "group_by": "day"}, {"name": "Work", "skip_auth": "no"},
    ])
    def test_a_malformed_request_makes_nothing(self, mail, body):
        assert mail.refused(400, "POST", "/alias", json=body)["error"]
        assert mail.page()["sources"] == [] and _aliases(mail) == []

    def test_it_is_replaced_and_the_feeds_stay(self, mail):
        source = _address(mail)
        mail.issue(source["id"])
        path = f"/{source['id']}/addresses"
        both = mail.ok("POST", path)["source"]
        # The newest first, which is the one to give out.
        new, old = both["addresses"]
        assert old == source["addresses"][0] and new["status"] == "live"
        # Turning one off needs no catch-all mode.
        mail.install.config.email.catchall_domain = False
        after = mail.ok("POST", f"{path}/{old['id']}/revoke")["source"]
        assert after["addresses"] == [new, {**old, "status": "revoked"}]
        assert len(after["feeds"]) == 1 and mail.page()["sources"] == [after]
        assert mail.ok("POST", f"{path}/{old['id']}/revoke")["source"] == after

    def test_when_mail_last_came_is_a_utc_instant(self, mail):
        source = _address(mail)
        with mail.install.framework() as conn:
            conn.execute("UPDATE email_aliases SET last_received_at = '2026-05-03 07:02:11'")
        [address] = mail.page()["sources"][0]["addresses"]
        assert address["last_received_at"] == "2026-05-03T07:02:11Z", source

    def test_held_counts_what_was_filed(self, mail):
        """Not the two counts of the source, which a confirmation is in neither of
        and Istota's own sign-in mail is in, though it is filed nowhere."""
        source = _address(mail)
        mail.ok("POST", f"/{source['id']}/addresses")
        other = _address(mail, "Work")
        first, second = [a.id for a in _aliases(mail)][:2]
        for address_id in (first, first, second):
            _file(mail, address_id)
        with mail.install.feeds() as conn:
            conn.execute("UPDATE feed_sources SET skipped_auth = 5 WHERE id = ?", (source["id"],))
            conn.commit()
        shown, empty = mail.page()["sources"]
        assert shown["held"] == 3 and shown["skipped"]["auth"] == 5
        assert [(a["id"], a["held"]) for a in shown["addresses"]] == [(second, 1), (first, 2)]
        assert empty["id"] == other["id"] and empty["held"] == 0

    def test_a_new_name_is_its_addresses_too(self, mail):
        source, other = _address(mail), _address(mail, "Work")
        mail.ok("POST", f"/{source['id']}/addresses")
        with mail.install.framework() as conn:
            aliases.mint_alias(conn, mail.install.config, "alice", "shop", label="Projects")
        renamed = mail.ok("PATCH", f"/{source['id']}", json={"name": "Side projects"})["source"]
        assert renamed["label"] == "Side projects" and renamed["category"] is None
        assert [a.label for a in _aliases(mail)] == [
            "Side projects", "Work", "Side projects", "Projects"]
        # Its own name in other letters is free, another source's is not.
        mail.ok("PATCH", f"/{source['id']}", json={"name": "side projects"})
        mail.refused(400, "PATCH", f"/{other['id']}", json={"name": "SIDE PROJECTS"})
        assert [a.label for a in _aliases(mail)][:2] == ["side projects", "Work"]

    def test_removing_it_turns_its_addresses_off(self, mail):
        source, other = _address(mail), _address(mail, "Work")
        mail.ok("POST", f"/{source['id']}/addresses")
        mail.issue(source["id"])
        assert mail.ok("DELETE", f"/{source['id']}") == {"status": "ok"}
        assert mail.page()["sources"] == [other]
        assert [a.status for a in _aliases(mail)] == ["revoked", "live", "revoked"]
        assert mail.rows("SELECT id FROM feeds") == mail.rows("SELECT id FROM feed_entries") == []
        mail.refused(404, "DELETE", f"/{source['id']}")

    def test_another_users_address_does_not_resolve(self, mail):
        """Both have a source of the same id, each in a database of their own."""
        alices = _address(mail)
        mail.user = "bob"
        bobs, second = _address(mail), _address(mail, "Work")
        assert bobs["id"] == alices["id"]
        with mail.install.framework() as conn:
            shop = aliases.mint_alias(conn, mail.install.config, "bob", "shop")
        before = mail.page()
        assert alices["addresses"][0]["address"] not in str(before)
        for address_id in (
            alices["addresses"][0]["id"], second["addresses"][0]["id"], shop.id, 999, 2**62,
        ):
            mail.refused(404, "POST", f"/{bobs['id']}/addresses/{address_id}/revoke")
        for path in ("/999/addresses", f"/999/addresses/{bobs['addresses'][0]['id']}/revoke"):
            mail.refused(404, "POST", path)
        assert mail.page() == before
        assert [a.status for a in _aliases(mail)] == ["live"]

    def test_a_label_has_no_addresses(self, mail):
        label, source = mail.add(), _address(mail)
        mail.refused(404, "POST", f"/{label['id']}/addresses")
        mail.refused(
            404, "POST", f"/{label['id']}/addresses/{source['addresses'][0]['id']}/revoke")
        answer = mail.refused(400, "PATCH", f"/{label['id']}", json={"name": "Mine"})
        assert answer == {"error": "A Gmail label is renamed in Gmail.", "field": "name"}
        mail.ok("DELETE", f"/{label['id']}")
        assert mail.page()["sources"] == [source]

    def test_with_feeds_switched_off_meanwhile_nothing_is_there(self, mail):
        """The user's database was found, and the module goes off before the work."""
        source = _address(mail)
        context = resolve_for_user("alice", mail.install.config)
        mail.app.dependency_overrides[get_user_context] = lambda: context
        mail.install.config.users["alice"].disabled_modules = ["feeds"]
        mail.refused(404, "POST", "/alias", json={"name": "Work"})
        mail.refused(404, "POST", f"/{source['id']}/addresses")
        mail.refused(404, "DELETE", f"/{source['id']}")
        assert [a.status for a in _aliases(mail)] == ["live"]


class TestAFolderOfAMailAccount:
    def test_the_users_enabled_accounts_are_offered(self, web):
        ready = web.install.add_account()
        bare = web.install.add_account(slug="old", password=None)
        off = web.install.add_account(slug="off")
        web.install.add_account("bob", "bobs")
        with web.install.framework() as conn:
            accounts.ensure_account(conn, "alice", slug="off", enabled=False)
            accounts.ensure_account(
                conn, "alice", slug="work", label="Work mail", default_folder="Lists")
        answer = web("GET")
        assert answer.json()["mail_accounts"] == [
            {"id": bare, "label": "old", "address": "old@example.com",
             "default_folder": "INBOX", "available": False,
             "reason": "The password of this mail account is missing. Enter it in Settings."},
            {"id": ready, "label": "Work mail", "address": "work@example.com",
             "default_folder": "Lists", "available": True, "reason": ""},
        ], off
        assert not any(w in answer.text for w in (PASSWORD, "imap.example.com", "bob"))
        web.install.config.mail_accounts.enabled = False
        assert {(a["available"], a["reason"]) for a in web.page()["mail_accounts"]} == {
            (False, "Connected mail accounts are turned off on this server.")}

    def test_it_is_stored_and_due(self, web):
        account = web.install.add_account()
        source = web.ok("POST", "/imap", json={
            "account_id": account, "folder": " INBOX/Newsletters ", "category": "work",
            "poll_interval_minutes": 60, "group_by": "label", "skip_auth": False,
            "skip_transactional": False})["source"]
        assert source == {
            "id": source["id"], "kind": "imap", "label": "INBOX/Newsletters", "label_id": None,
            "account": {"id": account, "label": "work", "address": "work@example.com"},
            "folder": "INBOX/Newsletters", "addresses": [], "held": 0,
            "category": "work", "poll_interval_minutes": 60,
            "group_by": "label", "skip_auth": False, "skip_transactional": False,
            "last_fetched_at": None, "last_throttled_at": None, "last_error": None,
            "last_error_reason": None, "error_count": 0,
            "skipped": {"transactional": 0, "auth": 0, "unreadable": 0}, "feeds": [],
        }
        assert web.page()["sources"] == [source]
        assert web.rows("SELECT url, label_id FROM feed_sources") == [{
            "url": f"imap:{account}/INBOX/Newsletters",
            "label_id": imap_label_id(account, "INBOX/Newsletters")}]
        with web.install.feeds() as conn:
            assert len(sources.sources_due_for_poll(conn, provider="imap")) == 1

    def test_the_settings_have_defaults(self, web):
        source = web.ok("POST", "/imap", json={
            "account_id": web.install.add_account(), "folder": "inbox"})["source"]
        assert (source["folder"], source["category"]) == ("INBOX", None)
        assert (source["poll_interval_minutes"], source["group_by"]) == (15, "sender")
        assert source["skip_auth"] is True and source["skip_transactional"] is True

    def test_only_an_account_of_the_users_will_do(self, web):
        web.install.add_account()
        bobs = web.install.add_account("bob", "bobs")
        off = web.install.add_account(slug="off")
        with web.install.framework() as conn:
            accounts.ensure_account(conn, "alice", slug="off", enabled=False)
        for account in (bobs, off, 999, 0, -1, 10**30):
            answer = web.refused(
                404, "POST", "/imap", json={"account_id": account, "folder": "Newsletters"})
            assert answer == {
                "error": "This mail account is turned off or was removed. See Settings.",
                "code": "account_not_found"}
        assert web.page()["sources"] == []

    @pytest.mark.parametrize("code", ["mail_accounts_disabled", "password_missing"])
    def test_an_account_that_cannot_be_read_is_refused(self, web, code):
        account = web.install.add_account(password=None)
        web.install.config.mail_accounts.enabled = code == "password_missing"
        answer = web.refused(
            409, "POST", "/imap", json={"account_id": account, "folder": "Newsletters"})
        assert answer["code"] == code and answer["error"]
        assert web.page()["sources"] == []

    @pytest.mark.parametrize("folder", ["", "  ", "a\r\nb", "x" * 255, "\ud800", 7, None])
    def test_a_refused_folder_is_told_beside_the_field(self, web, folder):
        account = web.install.add_account()
        answer = web.refused(400, "POST", "/imap", content=json.dumps(
            {"account_id": account, "folder": folder}).encode())
        assert answer["error"] and answer["field"] == "folder"
        assert web.page()["sources"] == []

    @pytest.mark.parametrize("body", [
        [], {"folder": "Newsletters"}, {"account_id": "1"}, {"account_id": True},
        {"account_id": None}, {"category": "nowhere"}, {"poll_interval_minutes": 4},
        {"group_by": "day"}, {"skip_auth": 0},
    ])
    def test_a_malformed_request_is_refused(self, web, body):
        account = web.install.add_account()
        if body and "folder" not in body:
            body = {"account_id": account, "folder": "Newsletters", **body}
        assert web.refused(400, "POST", "/imap", json=body)["error"]
        assert web.page()["sources"] == []

    def test_a_folder_is_added_once(self, web):
        web.install.add_account()
        account = web.install.add_account(slug="other")
        web.install.add_folder(account)
        answer = web.refused(
            400, "POST", "/imap", json={"account_id": account, "folder": "Newsletters"})
        assert answer == {"error": "This folder is already added.", "field": "folder"}

    def test_it_is_changed_and_removed_like_a_label(self, web):
        source_id = web.install.add_folder(web.install.add_account())
        web.issue(source_id)
        source = web.ok("PATCH", f"/{source_id}", json={
            "category": "work", "poll_interval_minutes": 60})["source"]
        assert (source["category"], source["poll_interval_minutes"]) == ("work", 60)
        answer = web.refused(400, "PATCH", f"/{source_id}", json={"name": "Mine"})
        assert answer["field"] == "name" and "folder" in answer["error"].lower()
        web.refused(404, "POST", f"/{source_id}/addresses")
        assert web.ok("DELETE", f"/{source_id}") == {"status": "ok"}
        assert web.page()["sources"] == web.rows("SELECT id FROM feeds") == []

    def test_its_account_is_named_while_there_is_one(self, web):
        account = web.install.add_account()
        source_id = web.install.add_folder(account)
        bobs = web.install.add_folder(web.install.add_account("bob", "bobs"))
        with web.install.feeds() as conn:
            conn.execute("UPDATE feed_sources SET mailbox = 'login@imap.example.com'")
            conn.commit()
        with web.install.framework() as conn:
            accounts.ensure_account(conn, "alice", slug="work", enabled=False)
        answer = web("GET")
        by_id = {s["id"]: s for s in answer.json()["sources"]}
        assert by_id[source_id]["account"]["label"] == "work"
        # A row that names somebody else's account tells nothing of it.
        assert by_id[bobs]["account"] is None
        assert "bobs" not in answer.text and "login@" not in answer.text
        with web.install.framework() as conn:
            accounts.delete_account(conn, "alice", account)
        [gone, _] = web.page()["sources"]
        assert (gone["account"], gone["folder"]) == (None, "Newsletters")


_NEWSLETTER_CHANGES = [
    ("PATCH", "", {"title": "Taken"}), ("POST", "/remove", None), ("POST", "/restore", None),
    ("POST", "/merge", {"into": 1}), ("POST", "/split", {"match_text": "Weekend", "title": "Taken"}),
]


class TestWhoseSourceItIs:
    @pytest.mark.parametrize("method,path,body", [
        ("PATCH", "", {"category": None}), ("DELETE", "", None), ("POST", "/refresh", None),
        *[(m, f"/feeds/{{nid}}{p}", b) for m, p, b in _NEWSLETTER_CHANGES],
    ])
    def test_another_users_id_does_not_resolve(self, web, two, method, path, body):
        before = web.page()
        web.user = "bob"
        assert web.page()["sources"] == []
        path = f"/{two[0]}" + path.format(nid=two[1]["id"])
        web.refused(404, method, path, json=body)
        web.user = "alice"
        assert web.page() == before

    @pytest.mark.parametrize("method,path,body", _NEWSLETTER_CHANGES)
    def test_a_mail_feed_of_another_label_does_not_resolve(self, web, two, method, path, body):
        other = web.add("Label_2")["id"]
        before = web.page()
        web.refused(404, method, f"/{other}/feeds/{two[1]['id']}{path}", json=body)
        assert web.page() == before

    def test_the_hosts_checks_hold_on_every_route(self, web):
        def refuse():
            raise HTTPException(403, "refused")

        [one, many] = ["/istota/api/feeds/sources", "/istota/api/feeds/sources/"]
        listed = [
            (method, route.path) for route in web.app.routes
            for method in getattr(route, "methods", ())
            if route.path == one or route.path.startswith(many)
        ]
        assert len(listed) == 15
        web.app.dependency_overrides[verify_origin] = refuse
        for method, path in listed:
            path = re.sub(r"{\w+}", "1", path)
            answer = web.client.request(method, path, json={})
            assert (answer.status_code == 403) is (method != "GET"), (method, path)
        web.app.dependency_overrides[require_auth] = refuse
        for method, path in listed:
            path = re.sub(r"{\w+}", "1", path)
            assert web.client.request(method, path, json={}).status_code == 403


class TestSourcesOnTheRestOfThePage:
    def test_refresh_takes_sources_and_leaves_their_feeds(self, web, two):
        later = "2099-01-01T00:00:00+00:00"
        with web.install.feeds() as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.com/feed.xml", title=None, site_url=None,
                source_type="rss", category_id=None, poll_interval_minutes=30)
            for table in ("feeds", "feed_sources"):
                conn.execute(f"UPDATE {table} SET next_poll_at = ?, poll_claimed_until = ?",
                             (later, later))
            conn.commit()
        answer = web.client.post("/istota/api/feeds/refresh").json()
        assert answer == {"status": "queued", "feeds_queued": 1, "sources_queued": 1}
        assert web.rows("SELECT DISTINCT source_id IS NULL AS own, next_poll_at, "
                        "poll_claimed_until FROM feeds ORDER BY own") == [
            {"own": 0, "next_poll_at": later, "poll_claimed_until": later},
            {"own": 1, "next_poll_at": None, "poll_claimed_until": later},
        ]
        assert web.rows("SELECT next_poll_at, poll_claimed_until FROM feed_sources") == [
            {"next_poll_at": None, "poll_claimed_until": later}]

    def test_the_last_poll_of_a_source_counts(self, web):
        web.add()
        with web.install.feeds() as conn:
            conn.execute("UPDATE feed_sources SET last_fetched_at = '2026-05-03T00:00:00+00:00'")
            conn.commit()
        diagnostics = web.client.get("/istota/api/feeds/config").json()["diagnostics"]
        assert diagnostics["last_poll_at"] == "2026-05-03T00:00:00+00:00"

    def test_an_opml_import_names_what_it_skipped(self, web):
        web.add()
        opml = b'<opml version="2.0"><body><outline xmlUrl="gmail:Newsletters"/></body></opml>'
        answer = web.client.post(
            "/istota/api/feeds/import-opml", files={"file": ("f.opml", opml, "text/x-opml")})
        assert answer.json()["feeds_added"] == 0 and answer.json()["feeds_skipped"] == 1
