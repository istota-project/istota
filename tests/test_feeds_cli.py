"""Tests for the native feeds Click CLI."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from click.testing import CliRunner

from istota import db
from istota.config import EmailConfig, UserConfig
from istota.feeds import alias_mail, poller, sources
from istota.feeds import db as feeds_db
from istota.feeds._loader import resolve_for_user
from istota.feeds.cli import cli
from istota.feeds.workspace import synthesize_feeds_context
from istota.mail import accounts, aliases


@pytest.fixture
def ctx(tmp_path):
    fctx = synthesize_feeds_context("alice", tmp_path)
    fctx.ensure_dirs()
    feeds_db.init_db(fctx.db_path)
    return fctx


def _invoke(ctx, args):
    runner = CliRunner()
    return runner.invoke(cli, args, obj=ctx, standalone_mode=False, catch_exceptions=False)


def _seed_db(ctx, *, feeds=None, categories=None, default_interval=None):
    """Seed the per-user feeds DB directly. Replaces the pre-cut feeds.toml seed."""
    feeds_db.init_db(ctx.db_path)
    with feeds_db.connect(ctx.db_path) as conn:
        slug_to_id: dict[str, int] = {}
        for c in categories or []:
            cat_id = feeds_db.upsert_category(conn, c["slug"], c.get("title", c["slug"]))
            slug_to_id[c["slug"]] = cat_id
        for f in feeds or []:
            url = f["url"]
            from istota.feeds.models import detect_source_type, default_poll_interval_for
            source_type = detect_source_type(url)
            cat_id = slug_to_id.get(f.get("category"))
            if f.get("category") and cat_id is None:
                cat_id = feeds_db.ensure_category(conn, f["category"])
                slug_to_id[f["category"]] = cat_id
            feeds_db.upsert_feed(
                conn,
                url=url,
                title=f.get("title"),
                site_url=f.get("site_url"),
                source_type=source_type,
                category_id=cat_id,
                poll_interval_minutes=f.get(
                    "poll_interval_minutes",
                    default_poll_interval_for(source_type),
                ),
            )
        if default_interval is not None:
            feeds_db.set_default_poll_interval(conn, default_interval)
        conn.commit()


# ---------------------------------------------------------------------------
# list / categories / entries
# ---------------------------------------------------------------------------


class TestList:
    def test_empty(self, ctx):
        r = _invoke(ctx, ["list"])
        assert r.exit_code == 0
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["count"] == 0
        assert out["feeds"] == []

    def test_lists_seeded_feed(self, ctx):
        _seed_db(
            ctx,
            categories=[{"slug": "blogs", "title": "Blogs"}],
            feeds=[{
                "url": "https://example.com/feed.xml",
                "title": "Example",
                "category": "blogs",
            }],
        )
        r = _invoke(ctx, ["list"])
        out = json.loads(r.output)
        assert out["count"] == 1
        assert out["feeds"][0]["url"] == "https://example.com/feed.xml"
        assert out["feeds"][0]["category"] == "Blogs"
        assert out["feeds"][0]["category_slug"] == "blogs"
        assert out["feeds"][0]["source_type"] == "rss"

    def test_provider_url_classified(self, ctx):
        _seed_db(ctx, feeds=[{"url": "tumblr:nemfrog"}, {"url": "arena:cats"}])
        r = _invoke(ctx, ["list"])
        out = json.loads(r.output)
        types = {f["url"]: f["source_type"] for f in out["feeds"]}
        assert types["tumblr:nemfrog"] == "tumblr"
        assert types["arena:cats"] == "arena"


class TestCategories:
    def test_lists_categories(self, ctx):
        _seed_db(ctx, categories=[
            {"slug": "blogs", "title": "Blogs"},
            {"slug": "art", "title": "Art"},
        ])
        r = _invoke(ctx, ["categories"])
        out = json.loads(r.output)
        slugs = {c["slug"] for c in out["categories"]}
        assert slugs == {"blogs", "art"}


class TestEntries:
    def test_filters_by_status(self, ctx):
        _seed_db(ctx, feeds=[{"url": "https://x.test/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            feed = feeds_db.get_feed_by_url(conn, "https://x.test/feed")
            from istota.feeds.models import EntryRecord
            feeds_db.insert_entries(conn, feed.id, [
                EntryRecord(id=0, feed_id=feed.id, guid="a", title="A",
                            url=None, author=None, content_html=None,
                            content_text=None, image_urls=[],
                            published_at="2026-01-01T00:00:00+00:00",
                            fetched_at="2026-01-01T00:00:00+00:00",
                            status="unread"),
                EntryRecord(id=0, feed_id=feed.id, guid="b", title="B",
                            url=None, author=None, content_html=None,
                            content_text=None, image_urls=[],
                            published_at="2026-01-02T00:00:00+00:00",
                            fetched_at="2026-01-02T00:00:00+00:00",
                            status="read"),
            ])
            conn.commit()

        r = _invoke(ctx, ["entries", "--status", "unread"])
        out = json.loads(r.output)
        assert out["count"] == 1
        assert out["entries"][0]["title"] == "A"

        r = _invoke(ctx, ["entries", "--status", "read"])
        out = json.loads(r.output)
        assert out["count"] == 1
        assert out["entries"][0]["title"] == "B"


# ---------------------------------------------------------------------------
# add / remove
# ---------------------------------------------------------------------------


class TestAdd:
    def test_adds_feed(self, ctx):
        r = _invoke(ctx, [
            "add", "--url", "https://example.com/feed.xml",
            "--title", "Example", "--category", "blogs",
        ])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT title, category_id FROM feeds WHERE url = ?",
                ("https://example.com/feed.xml",),
            ).fetchone()
            assert row["title"] == "Example"
            cat = conn.execute(
                "SELECT slug FROM feed_categories WHERE id = ?",
                (row["category_id"],),
            ).fetchone()
            assert cat["slug"] == "blogs"

    def test_duplicate_returns_error(self, ctx):
        _seed_db(ctx, feeds=[{"url": "https://x/feed"}])
        r = _invoke(ctx, ["add", "--url", "https://x/feed"])
        out = json.loads(r.output)
        assert out["status"] == "error"
        assert "already exists" in out["error"]

    def test_add_uses_user_default_interval(self, ctx):
        _seed_db(ctx, default_interval=77)
        r = _invoke(ctx, ["add", "--url", "https://example.com/feed.xml"])
        assert json.loads(r.output)["status"] == "ok"
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT poll_interval_minutes FROM feeds WHERE url = ?",
                ("https://example.com/feed.xml",),
            ).fetchone()
            assert row["poll_interval_minutes"] == 77

    def test_add_does_not_stomp_existing_category_title(self, ctx):
        _seed_db(ctx, categories=[{"slug": "blogs", "title": "Blogs"}])
        # Adding a feed with --category blogs (slug-only) must preserve
        # the title set elsewhere.
        r = _invoke(ctx, [
            "add", "--url", "https://x.test/feed", "--category", "blogs",
        ])
        assert json.loads(r.output)["status"] == "ok"
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT title FROM feed_categories WHERE slug = ?", ("blogs",),
            ).fetchone()
            assert row["title"] == "Blogs"  # not stomped to "blogs"


class TestRemove:
    def test_removes_by_url(self, ctx):
        _seed_db(ctx, feeds=[
            {"url": "https://a/feed"}, {"url": "https://b/feed"},
        ])
        r = _invoke(ctx, ["remove", "--url", "https://a/feed"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["removed_url"] == "https://a/feed"

        with feeds_db.connect(ctx.db_path) as conn:
            urls = {row["url"] for row in conn.execute("SELECT url FROM feeds")}
            assert urls == {"https://b/feed"}

    def test_removes_by_id(self, ctx):
        _seed_db(ctx, feeds=[{"url": "https://x/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            feed = feeds_db.get_feed_by_url(conn, "https://x/feed")
        r = _invoke(ctx, ["remove", "--id", str(feed.id)])
        out = json.loads(r.output)
        assert out["removed_url"] == "https://x/feed"

    def test_no_args_errors(self, ctx):
        r = _invoke(ctx, ["remove"])
        out = json.loads(r.output)
        assert out["status"] == "error"

    def test_unknown_url_errors(self, ctx):
        r = _invoke(ctx, ["remove", "--url", "https://nope.test/feed"])
        out = json.loads(r.output)
        assert out["status"] == "error"


# ---------------------------------------------------------------------------
# refresh / poll
# ---------------------------------------------------------------------------


class TestRefresh:
    def test_clears_next_poll_at(self, ctx):
        _seed_db(ctx, feeds=[{"url": "https://x/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("UPDATE feeds SET next_poll_at = '9999-01-01T00:00:00+00:00'")
            conn.commit()
        r = _invoke(ctx, ["refresh"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["reset_count"] >= 1
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute("SELECT next_poll_at FROM feeds").fetchone()
            assert row["next_poll_at"] is None


class TestPoll:
    def test_poll_uses_stub_http(self, ctx, monkeypatch):
        _seed_db(ctx, feeds=[{"url": "https://x.test/feed"}])

        sample_rss = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>X</title>
<link>https://x.test</link>
<item><guid>g1</guid><title>A</title><link>https://x.test/a</link></item>
</channel></rss>"""

        class StubResp:
            status_code = 200
            content = sample_rss
            text = sample_rss.decode()
            headers = {"ETag": "abc"}

        def stub_get(*a, **kw):
            return StubResp()

        monkeypatch.setattr(poller, "_guarded_get", stub_get)

        r = _invoke(ctx, ["poll"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["polled"] == 1
        assert out["new_entries"] == 1

    def test_run_scheduled_polls_due_feeds(self, ctx, monkeypatch):
        _seed_db(ctx, feeds=[{"url": "https://y.test/feed"}])

        sample_rss = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>Y</title>
<link>https://y.test</link>
<item><guid>g1</guid><title>A</title><link>https://y.test/a</link></item>
</channel></rss>"""

        class StubResp:
            status_code = 200
            content = sample_rss
            text = sample_rss.decode()
            headers = {"ETag": "abc"}

        monkeypatch.setattr(poller, "_guarded_get", lambda *a, **kw: StubResp())

        r = _invoke(ctx, ["run-scheduled"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["polled"] == 1
        assert out["new_entries"] == 1

    def test_partial_error_when_some_feeds_fail(self, ctx, monkeypatch):
        _seed_db(ctx, feeds=[
            {"url": "https://ok.test/feed"},
            {"url": "https://bad.test/feed"},
        ])

        sample_rss = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>OK</title><link>https://ok.test</link>
<item><guid>g1</guid><title>A</title><link>https://ok.test/a</link></item>
</channel></rss>"""

        class OkResp:
            status_code = 200
            content = sample_rss
            text = sample_rss.decode()
            headers = {"ETag": "abc"}

        import httpx

        def stub_get(url, *a, **kw):
            if "bad.test" in url:
                raise httpx.ConnectError("boom")
            return OkResp()

        monkeypatch.setattr(poller, "_guarded_get", stub_get)

        r = _invoke(ctx, ["poll"])
        out = json.loads(r.output)
        assert out["status"] == "partial_error"
        assert out["polled"] == 2
        assert out["errors"] == 1
        assert r.exit_code == 0

    def test_run_scheduled_caps_its_burst_by_default(self, ctx, monkeypatch):
        """The default cap lives in the command, so it has to be tested there.

        Calling `poll_due_feeds(limit=...)` directly asserts nothing about
        `cmd_run_scheduled` — reverting the command to `_poll_due(ctx, limit)`
        leaves such a test green.
        """
        from istota.feeds.models import DEFAULT_SCHEDULED_POLL_LIMIT

        over = DEFAULT_SCHEDULED_POLL_LIMIT + 5
        _seed_db(ctx, feeds=[
            {"url": f"https://h{i}.test/feed"} for i in range(over)
        ])
        monkeypatch.setattr(
            "istota.feeds.poller._poll_rss",
            lambda feed, **kw: __import__(
                "istota.feeds.models", fromlist=["FetchResult"],
            ).FetchResult(feed_url=feed.url),
        )
        r = _invoke(ctx, ["run-scheduled"])
        assert json.loads(r.output)["polled"] == DEFAULT_SCHEDULED_POLL_LIMIT

    def test_run_scheduled_limit_overrides_the_default_in_both_directions(
        self, ctx, monkeypatch,
    ):
        _seed_db(ctx, feeds=[{"url": f"https://h{i}.test/feed"} for i in range(60)])
        monkeypatch.setattr(
            "istota.feeds.poller._poll_rss",
            lambda feed, **kw: __import__(
                "istota.feeds.models", fromlist=["FetchResult"],
            ).FetchResult(feed_url=feed.url),
        )
        assert json.loads(_invoke(ctx, ["run-scheduled", "--limit", "3"]).output)["polled"] == 3
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("UPDATE feeds SET next_poll_at = NULL")
            conn.commit()
        assert json.loads(_invoke(ctx, ["run-scheduled", "--limit", "60"]).output)["polled"] == 60

    def test_a_wholly_throttled_run_is_not_a_task_failure(self, ctx, monkeypatch):
        """ISSUE-621: one due feed answering 429 failed the scheduled task, and
        the retry a minute later found nothing due.

        It must still not read as a clean run (ISSUE-347): `partial_error`, the
        throttled count and the per-feed fields are what tell it apart.
        """
        _seed_db(ctx, feeds=[{"url": "https://throttled.test/feed"}])

        class _Resp:
            status_code = 429
            headers = {"Retry-After": "120"}

        monkeypatch.setattr(poller, "_guarded_get", lambda *a, **kw: _Resp())

        runner = CliRunner()
        r = runner.invoke(cli, ["run-scheduled"], obj=ctx, standalone_mode=False)
        out = json.loads(r.output)
        assert r.exit_code == 0
        assert out["status"] == "partial_error"
        assert out["polled"] == 1
        assert out["throttled"] == 1
        assert out["errors"] == 0
        assert out["feeds"][0]["rate_limited"] is True
        assert out["feeds"][0]["retry_after_seconds"] == 120

    def test_a_partly_throttled_run_stays_ok(self, ctx, monkeypatch):
        _seed_db(ctx, feeds=[
            {"url": "https://throttled.test/feed"},
            {"url": "https://fine.test/feed"},
        ])

        class _Throttled:
            status_code = 429
            headers = {"Retry-After": "120"}

        class _Empty:
            status_code = 200
            headers = {}
            text = "<rss version='2.0'><channel><title>t</title></channel></rss>"
            content = text.encode()

        monkeypatch.setattr(
            poller, "_guarded_get",
            lambda url, *a, **kw: _Throttled() if "throttled" in url else _Empty(),
        )

        r = _invoke(ctx, ["poll"])
        out = json.loads(r.output)
        assert r.exit_code == 0
        assert out["status"] == "ok"
        assert out["polled"] == 2
        assert out["throttled"] == 1
        assert out["errors"] == 0

    def test_a_run_whose_only_due_feed_fails_is_not_a_task_failure(
        self, ctx, monkeypatch,
    ):
        """ISSUE-604: one dead feed among one due feed failed the whole
        scheduled task, which was retried a minute later to an empty run."""
        _seed_db(ctx, feeds=[{"url": "https://bad.test/feed"}])

        import httpx

        def stub_get(*a, **kw):
            raise httpx.ConnectError("network down")

        monkeypatch.setattr(poller, "_guarded_get", stub_get)

        runner = CliRunner()
        r = runner.invoke(cli, ["run-scheduled"], obj=ctx, standalone_mode=False)
        assert r.exit_code == 0
        out = json.loads(r.output)
        assert out["status"] == "partial_error"
        assert out["polled"] == 1
        assert out["errors"] == 1
        assert out["feeds"][0]["error"]
        with feeds_db.connect(ctx.db_path) as conn:
            feed = feeds_db.get_feed_by_url(conn, "https://bad.test/feed")
        assert feed.last_error

    def test_a_new_installs_first_poll_with_no_network_ends_after_two_hosts(
        self, ctx, monkeypatch,
    ):
        """#971: a user with no feeds of their own still has the bundled
        defaults, seeded by this same run, and with nothing answering the run
        used to wait out every one of their timeouts in turn."""
        import httpx
        import requests

        from istota.feeds.providers import arena as arena_provider
        from istota.feeds.providers import tumblr as tumblr_provider
        from istota.sandbox import guarded_http

        monkeypatch.delenv("ISTOTA_FEEDS_SKIP_DEFAULT_SEED", raising=False)
        attempts: list[str] = []

        def rss(url, **kw):
            attempts.append(url)
            raise guarded_http.GuardRefused("timeout")

        def arena(ident, **kw):
            attempts.append(ident)
            raise httpx.ConnectTimeout("timed out")

        def tumblr(ident, **kw):
            attempts.append(ident)
            raise requests.ConnectionError("unreachable")

        monkeypatch.setattr(poller, "_guarded_get", rss)
        monkeypatch.setattr(arena_provider, "fetch", arena)
        monkeypatch.setattr(tumblr_provider, "fetch", tumblr)

        r = _invoke(ctx, ["run-scheduled"])

        assert r.exit_code == 0
        out = json.loads(r.output)
        assert out["status"] == "partial_error"
        assert len(attempts) == 2
        assert out["polled"] == 2
        with feeds_db.connect(ctx.db_path) as conn:
            seeded = feeds_db.list_feeds(conn)
            due = feeds_db.feeds_due_for_poll(conn, now=datetime.now(timezone.utc))
        assert len(seeded) == 5
        assert len(due) == 3
        assert all(f.error_count == 0 for f in due)


class TestStar:
    def _seed_one(self, ctx):
        _seed_db(ctx, feeds=[{"url": "https://x.test/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            from istota.feeds.models import EntryRecord
            feed = feeds_db.get_feed_by_url(conn, "https://x.test/feed")
            feeds_db.insert_entries(conn, feed.id, [
                EntryRecord(
                    id=0, feed_id=feed.id, guid="a", title="A",
                    url=None, author=None, content_html=None,
                    content_text=None, image_urls=[],
                    published_at="2026-01-01T00:00:00+00:00",
                    fetched_at="2026-01-01T00:00:00+00:00",
                ),
                EntryRecord(
                    id=0, feed_id=feed.id, guid="b", title="B",
                    url=None, author=None, content_html=None,
                    content_text=None, image_urls=[],
                    published_at="2026-01-02T00:00:00+00:00",
                    fetched_at="2026-01-02T00:00:00+00:00",
                ),
            ])
            conn.commit()
            ids = [e.id for e in feeds_db.list_entries(conn)]
        return ids

    def test_star_single(self, ctx):
        ids = self._seed_one(ctx)
        r = _invoke(ctx, ["star", "--id", str(ids[0])])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["updated"] == 1
        assert out["starred"] is True
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT starred FROM feed_entries WHERE id = ?", (ids[0],),
            ).fetchone()
            assert row["starred"] == 1

    def test_star_batch(self, ctx):
        ids = self._seed_one(ctx)
        r = _invoke(ctx, ["star", "--ids", ",".join(str(i) for i in ids)])
        out = json.loads(r.output)
        assert out["updated"] == 2

    def test_unstar(self, ctx):
        ids = self._seed_one(ctx)
        _invoke(ctx, ["star", "--id", str(ids[0])])
        r = _invoke(ctx, ["star", "--id", str(ids[0]), "--unstar"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["starred"] is False
        with feeds_db.connect(ctx.db_path) as conn:
            row = conn.execute(
                "SELECT starred, starred_at FROM feed_entries WHERE id = ?",
                (ids[0],),
            ).fetchone()
            assert row["starred"] == 0
            assert row["starred_at"] is None

    def test_starred_lists_only_starred(self, ctx):
        ids = self._seed_one(ctx)
        _invoke(ctx, ["star", "--id", str(ids[0])])
        r = _invoke(ctx, ["starred"])
        out = json.loads(r.output)
        assert out["count"] == 1
        assert out["entries"][0]["id"] == ids[0]

    def test_star_no_args_errors(self, ctx):
        r = _invoke(ctx, ["star"])
        out = json.loads(r.output)
        assert out["status"] == "error"


class TestMarkRead:
    def _seed_two_feeds(self, ctx):
        _seed_db(ctx, feeds=[
            {"url": "https://x.test/feed", "category": "blogs"},
            {"url": "https://y.test/feed"},
        ], categories=[{"slug": "blogs", "title": "Blogs"}])
        with feeds_db.connect(ctx.db_path) as conn:
            from istota.feeds.models import EntryRecord
            feed_x = feeds_db.get_feed_by_url(conn, "https://x.test/feed")
            feed_y = feeds_db.get_feed_by_url(conn, "https://y.test/feed")
            for fid, guid in [
                (feed_x.id, "x1"), (feed_x.id, "x2"),
                (feed_y.id, "y1"),
            ]:
                feeds_db.insert_entries(conn, fid, [
                    EntryRecord(
                        id=0, feed_id=fid, guid=guid, title=guid,
                        url=None, author=None, content_html=None,
                        content_text=None, image_urls=[],
                        published_at="2026-05-01T00:00:00+00:00",
                        fetched_at="2026-05-01T00:00:00+00:00",
                    ),
                ])
            conn.commit()
        return feed_x.id, feed_y.id

    def test_mark_all(self, ctx):
        self._seed_two_feeds(ctx)
        r = _invoke(ctx, ["mark-read", "--all"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["updated"] == 3
        assert out["scope"] == "all"

    def test_mark_feed(self, ctx):
        feed_x, _ = self._seed_two_feeds(ctx)
        r = _invoke(ctx, ["mark-read", "--feed", str(feed_x)])
        out = json.loads(r.output)
        assert out["updated"] == 2
        assert out["scope"] == "feed"

    def test_mark_category_by_slug(self, ctx):
        self._seed_two_feeds(ctx)
        r = _invoke(ctx, ["mark-read", "--category", "blogs"])
        out = json.loads(r.output)
        assert out["updated"] == 2
        assert out["scope"] == "category"

    def test_mark_unknown_category_errors(self, ctx):
        self._seed_two_feeds(ctx)
        r = _invoke(ctx, ["mark-read", "--category", "nope"])
        out = json.loads(r.output)
        assert out["status"] == "error"

    def test_no_scope_errors(self, ctx):
        r = _invoke(ctx, ["mark-read"])
        out = json.loads(r.output)
        assert out["status"] == "error"

    def test_mutually_exclusive(self, ctx):
        feed_x, _ = self._seed_two_feeds(ctx)
        r = _invoke(ctx, ["mark-read", "--all", "--feed", str(feed_x)])
        out = json.loads(r.output)
        assert out["status"] == "error"


class TestOpml:
    def test_import_and_round_trip(self, ctx, tmp_path):
        opml = """<?xml version="1.0"?>
<opml version="2.0">
  <head><title>x</title></head>
  <body>
    <outline title="Tumblr">
      <outline type="rss" text="nemfrog" xmlUrl="http://127.0.0.1:8900/tumblr/nemfrog/feed.xml"/>
    </outline>
    <outline title="Blogs">
      <outline type="rss" text="Example" title="Example" xmlUrl="https://example.com/feed.xml"/>
    </outline>
  </body>
</opml>
"""
        p = tmp_path / "in.opml"
        p.write_text(opml)
        r = _invoke(ctx, ["import-opml", str(p)])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["feeds_added"] == 2
        assert out["rewritten_bridger_urls"] == 1

        with feeds_db.connect(ctx.db_path) as conn:
            urls = sorted(row["url"] for row in conn.execute("SELECT url FROM feeds"))
        assert urls == ["https://example.com/feed.xml", "tumblr:nemfrog"]

        out_path = tmp_path / "out.opml"
        r = _invoke(ctx, ["export-opml", "--output", str(out_path)])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        text = out_path.read_text()
        assert "tumblr:nemfrog" in text


# ---------------------------------------------------------------------------
# feeds prune (ISSUE-388)
# ---------------------------------------------------------------------------


_PRUNE_NOW = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)


def _prune_iso(days_ago):
    return (_PRUNE_NOW - timedelta(days=days_ago)).isoformat()


def _seed_prune_candidates(ctx, *, cap=4, grace=None):
    """One feed holding four age candidates and six count candidates."""
    _seed_db(ctx, feeds=[{"url": "https://p.test/feed"}])
    with feeds_db.connect(ctx.db_path) as conn:
        feed_id = feeds_db.list_feeds(conn)[0].id
        for i in range(4):
            conn.execute(
                "INSERT INTO feed_entries(feed_id, guid, title, fetched_at, "
                "last_seen_at, status) VALUES (?, ?, ?, ?, ?, 'read')",
                (feed_id, f"age{i}", f"age{i}", _prune_iso(300 + i),
                 _prune_iso(200)),
            )
        for i in range(6):
            conn.execute(
                "INSERT INTO feed_entries(feed_id, guid, title, fetched_at, "
                "last_seen_at, status) VALUES (?, ?, ?, ?, ?, 'read')",
                (feed_id, f"cap{i}", f"cap{i}", _prune_iso(1 + i),
                 _prune_iso(1)),
            )
        conn.execute(
            "UPDATE feeds SET last_items_seen_at = ? WHERE id = ?",
            (_prune_iso(1), feed_id),
        )
        feeds_db.set_max_entries_per_feed(conn, cap)
        if grace is not None:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (feeds_db.ENTRY_PRUNE_NOT_BEFORE_KEY, grace),
            )
        conn.commit()


def _freeze_now(monkeypatch):
    """Pin the clock the Click command passes to ``prune_feeds``."""
    from istota.feeds import retention

    real = retention.prune_feeds
    monkeypatch.setattr(
        retention, "prune_feeds",
        lambda ctx, **kw: real(ctx, **{**kw, "now": _PRUNE_NOW}),
    )


class TestPrune:
    def test_a_real_run_reports_every_field_and_commits_the_deletion(
        self, ctx, monkeypatch,
    ):
        _seed_prune_candidates(ctx)
        _freeze_now(monkeypatch)

        r = _invoke(ctx, ["prune"])
        out = json.loads(r.output)

        assert out["status"] == "ok"
        assert out["dry_run"] is False
        assert out["retention_days"] == 90
        assert out["max_entries_per_feed"] == 4
        assert out["entries_deleted_by_age"] == 4
        assert out["entries_deleted_by_cap"] == 2
        assert out["entries_held_by_floor"] == 0
        assert out["entry_pruning_deferred_until"] is None
        assert out["images_deleted_by_cascade"] == 0
        assert out["feeds_over_cap_after"] == 0
        assert out["protected_excess_entries"] == 0
        assert "reusable_pages" in out and "page_size" in out
        with feeds_db.connect(ctx.db_path) as conn:
            remaining = [
                row["guid"]
                for row in conn.execute("SELECT guid FROM feed_entries ORDER BY guid")
            ]
        assert remaining == ["cap0", "cap1", "cap2", "cap3"]

    def test_a_dry_run_plans_the_same_counts_and_changes_nothing(
        self, ctx, monkeypatch,
    ):
        _seed_prune_candidates(ctx)
        _freeze_now(monkeypatch)

        r = _invoke(ctx, ["prune", "--dry-run"])
        out = json.loads(r.output)

        assert out["status"] == "ok"
        assert out["dry_run"] is True
        assert out["entries_deleted_by_age"] == 4
        assert out["entries_deleted_by_cap"] == 2
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) c FROM feed_entries"
            ).fetchone()["c"]
        assert count == 10

    def test_a_deferred_run_is_ok_and_names_the_boundary(self, ctx, monkeypatch):
        boundary = (_PRUNE_NOW + timedelta(days=30)).isoformat()
        _seed_prune_candidates(ctx, grace=boundary)
        _freeze_now(monkeypatch)

        r = _invoke(ctx, ["prune"])
        out = json.loads(r.output)

        assert out["status"] == "ok"
        assert out["entry_pruning_deferred_until"] == boundary
        assert out["entries_deleted_by_age"] == 0
        assert out["entries_deleted_by_cap"] == 0
        with feeds_db.connect(ctx.db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) c FROM feed_entries"
            ).fetchone()["c"]
        assert count == 10

    def test_a_no_op_run_on_an_empty_database_is_ok(self, ctx, monkeypatch):
        _freeze_now(monkeypatch)
        r = _invoke(ctx, ["prune"])
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out["entries_deleted_by_age"] == 0
        assert out["entries_deleted_by_cap"] == 0

    def test_protected_overage_is_reported_rather_than_deleted(
        self, ctx, monkeypatch,
    ):
        _seed_db(ctx, feeds=[{"url": "https://p.test/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            feed_id = feeds_db.list_feeds(conn)[0].id
            for i in range(5):
                conn.execute(
                    "INSERT INTO feed_entries(feed_id, guid, title, fetched_at, "
                    "last_seen_at, status, starred) "
                    "VALUES (?, ?, ?, ?, ?, 'read', 1)",
                    (feed_id, f"star{i}", f"star{i}", _prune_iso(10 + i),
                     _prune_iso(1)),
                )
            feeds_db.set_max_entries_per_feed(conn, 3)
            conn.execute(
                "UPDATE feeds SET last_items_seen_at = ? WHERE id = ?",
                (_prune_iso(1), feed_id),
            )
            conn.commit()
        _freeze_now(monkeypatch)

        out = json.loads(_invoke(ctx, ["prune"]).output)

        assert out["status"] == "ok"
        assert out["entries_deleted_by_cap"] == 0
        assert out["feeds_over_cap_after"] == 1
        assert out["protected_excess_entries"] == 2

    def test_a_prune_failure_is_a_json_error_envelope(self, ctx, monkeypatch):
        """A raised exception must still reach the caller as JSON.

        The skill facade and a standalone caller both read stdout and the exit
        code; a traceback gives them neither.
        """
        from istota.feeds import retention

        def _boom(context, **kwargs):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(retention, "prune_feeds", _boom)

        runner = CliRunner()
        result = runner.invoke(cli, ["prune"], obj=ctx)

        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "database is locked" in out["error"]
        assert result.exit_code == 1


# ---------------------------------------------------------------------------
# Stored unsafe links (ISSUE-774)
# ---------------------------------------------------------------------------


class TestStoredUnsafeLinksAreNotPassedOn:
    """Rows stored before ingestion checked a scheme can still hold a
    ``javascript:`` link. The CLI hands entries to the model and the OPML
    export to another reader, so neither may pass one on."""

    def _seed(self, ctx):
        from istota.feeds.models import EntryRecord

        _seed_db(ctx, feeds=[{"url": "https://x.test/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            feed = feeds_db.get_feed_by_url(conn, "https://x.test/feed")
            # Written directly, as a row predating the ingestion check would be.
            conn.execute(
                "UPDATE feeds SET site_url = ? WHERE id = ?",
                ("JaVaScRiPt:alert(1)", feed.id),
            )
            feeds_db.insert_entries(conn, feed.id, [
                EntryRecord(id=0, feed_id=feed.id, guid="a", title="A",
                            url=" javascript:alert(1)", author=None,
                            content_html=None, content_text=None,
                            image_urls=["javascript:alert(2)",
                                        "https://img.example.com/a.jpg"],
                            media_url="vbscript:msgbox(1)",
                            media_type="video/mp4",
                            published_at="2026-01-01T00:00:00+00:00",
                            fetched_at="2026-01-01T00:00:00+00:00",
                            status="unread"),
            ])
            entry_id = feeds_db.list_entries(conn)[0].id
            feeds_db.update_entry_starred(conn, [entry_id], True)
            conn.commit()

    @pytest.mark.parametrize("args", [["entries"], ["starred"], ["list"]])
    def test_the_cli_drops_them(self, ctx, args):
        self._seed(ctx)
        r = _invoke(ctx, args)
        out = json.loads(r.output)
        assert out["status"] == "ok"
        assert out.get("count", len(out.get("feeds", []))) == 1
        assert "script" not in r.output.lower()

    def test_entries_keeps_the_safe_image(self, ctx):
        self._seed(ctx)
        out = json.loads(_invoke(ctx, ["entries"]).output)
        entry = out["entries"][0]
        assert entry["image_urls"] == ["https://img.example.com/a.jpg"]
        assert entry["url"] is None
        assert entry["media_url"] is None
        assert entry["media_type"] is None

    def test_the_opml_export_drops_them(self, ctx):
        from istota.feeds.opml import export_opml

        self._seed(ctx)
        text = export_opml(ctx)
        assert "https://x.test/feed" in text
        assert "script" not in text.lower()

    def test_entries_reads_a_protocol_relative_image_as_https(self, ctx):
        from istota.feeds.models import EntryRecord

        _seed_db(ctx, feeds=[{"url": "https://x.test/feed"}])
        with feeds_db.connect(ctx.db_path) as conn:
            feed = feeds_db.get_feed_by_url(conn, "https://x.test/feed")
            feeds_db.insert_entries(conn, feed.id, [
                EntryRecord(id=0, feed_id=feed.id, guid="r", title="R",
                            url=None, author=None, content_html=None,
                            content_text=None,
                            image_urls=["//cdn.example.com/a.jpg"],
                            published_at="2026-01-01T00:00:00+00:00",
                            fetched_at="2026-01-01T00:00:00+00:00",
                            status="unread"),
            ])
            conn.commit()
        out = json.loads(_invoke(ctx, ["entries"]).output)
        assert out["entries"][0]["image_urls"] == ["https://cdn.example.com/a.jpg"]


# ---------------------------------------------------------------------------
# Gmail labels and the mail feeds under them
# ---------------------------------------------------------------------------


NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
LATER = "9999-01-01T00:00:00+00:00"


def _run_ok(ctx, *args):
    r = _invoke(ctx, list(args))
    assert r.exit_code == 0, r.output
    return json.loads(r.output)


def _run_refused(ctx, *args):
    """The error text of a command that has to answer with the error envelope."""
    r = _invoke(ctx, list(args))
    assert r.exit_code == 1, r.output
    out = json.loads(r.output)
    assert out["status"] == "error"
    return out["error"]


def _mail_feed(ctx, source_url, title, *, sender=None, issues=0):
    """A mail feed with stored issues, as a poll leaves it. Returns its row."""
    sender = sender or title.split()[0].lower()
    with feeds_db.connect(ctx.db_path) as conn:
        source = sources.find_source(conn, source_url)
        feed_id = sources.route_identity(
            conn, source.id, identity=f"from:{sender}@example.com", title=title,
            subject="Issue 1", text="Good morning.", now=NOW,
        )
        for n in range(issues):
            conn.execute(
                "INSERT INTO feed_entries(feed_id, guid, title, fetched_at, last_seen_at) "
                "VALUES (?, ?, 'Issue', '2026-03-01T12:00:00+00:00', '2026-03-01T12:00:00+00:00')",
                (feed_id, f"gmail:{sender}{n}"),
            )
        conn.commit()
        return next(n for n in sources.list_mail_feeds(conn) if n.feed_id == feed_id)


def _stored(ctx, sql):
    with feeds_db.connect(ctx.db_path) as conn:
        return [tuple(r) for r in conn.execute(sql)]


@pytest.fixture
def label(ctx):
    """A label with two mail feeds, beside one ordinary feed."""
    _run_ok(ctx, "add", "--url", "https://example.com/feed.xml")
    _run_ok(ctx, "add", "--url", "gmail:Newsletters", "--category", "post")
    ledger = _mail_feed(ctx, "gmail:Newsletters", "Weekly Ledger", issues=2)
    harbour = _mail_feed(ctx, "gmail:Newsletters", "Harbour Notes", issues=1)
    return ledger, harbour


class TestAddGmailLabel:
    def test_a_source_is_stored_and_no_feed(self, ctx):
        out = _run_ok(ctx, "add", "--url", "gmail:News/Weekly reads?", "--category", "post")

        assert out["source"]["url"] == "gmail:News/Weekly reads?"
        assert out["source"]["category"] == "post"
        assert "five minutes" in out["message"]
        assert _stored(ctx, "SELECT COUNT(*) FROM feeds") == [(0,)]
        assert _stored(
            ctx,
            "SELECT s.url, c.slug, s.poll_interval_minutes, s.next_poll_at, s.label_id "
            "FROM feed_sources s JOIN feed_categories c ON c.id = s.category_id",
        ) == [("gmail:News/Weekly reads?", "post", 15, None, None)]

    def test_the_default_for_feeds_is_not_a_labels(self, ctx):
        _seed_db(ctx, default_interval=240)
        out = _run_ok(ctx, "add", "--url", "gmail:Newsletters")
        assert out["source"]["poll_interval_minutes"] == 15

    def test_an_interval_given_is_kept(self, ctx):
        out = _run_ok(
            ctx, "add", "--url", "gmail:Newsletters", "--poll-interval-minutes", "60",
        )
        assert out["source"]["poll_interval_minutes"] == 60

    def test_one_feed_for_the_whole_label(self, ctx):
        assert _run_ok(ctx, "add", "--url", "gmail:News")["source"]["group_by"] == "sender"
        out = _run_ok(ctx, "add", "--url", "gmail:Bugs", "--group-by", "label")
        assert out["source"]["group_by"] == "label"
        assert _stored(ctx, "SELECT group_by, skip_auth FROM feed_sources") == [
            ("sender", 1), ("label", 1)]
        assert "for a Gmail label" in _run_refused(
            ctx, "add", "--url", "https://example.com/feed.xml", "--group-by", "label")

    def test_only_the_settings_page_lets_sign_in_mail_through(self):
        """A model runs these commands, and mail it reads can tell it to."""
        from istota.skills.feeds import build_parser

        assert not [o for o in cli.commands["add"].params if "auth" in o.name]
        with pytest.raises(SystemExit):
            build_parser().parse_args(["add", "--url", "gmail:News", "--keep-auth"])

    @pytest.mark.parametrize("args, said", [
        (["--url", "gmail:"], "name of a Gmail label"),
        (["--url", "gmail:harbour@example.com"], "add a Gmail filter"),
        (["--url", "gmail:News", "--poll-interval-minutes", "1"], "5 minutes"),
        (["--url", "gmail:News", "--title", "Mine"], "takes no title"),
        (["--url", "gmail-feed:3"], "gmail:<label>"),
        (["--url", "GMAIL-Feed:3"], "gmail:<label>"),
    ])
    def test_what_is_refused_stores_nothing(self, ctx, args, said):
        assert said in _run_refused(ctx, "add", "--category", "post", *args)
        for table in ("feeds", "feed_sources", "feed_categories"):
            assert _stored(ctx, f"SELECT COUNT(*) FROM {table}") == [(0,)]

    def test_the_same_label_twice_is_refused(self, ctx):
        _run_ok(ctx, "add", "--url", "gmail:Newsletters")
        assert "already added" in _run_refused(ctx, "add", "--url", "GMAIL: Newsletters")


class TestListGmailLabel:
    def test_the_source_and_whose_a_feed_is(self, ctx, label):
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute(
                "UPDATE feed_sources SET last_error = 'Google needs to be connected again.', "
                "last_error_reason = 'reconnect_needed', skipped_transactional = 3",
            )
            conn.commit()

        out = _run_ok(ctx, "list")

        [source] = out["sources"]
        assert source["url"] == "gmail:Newsletters"
        assert source["label"] == "Newsletters"
        assert source["category_slug"] == "post"
        assert source["last_error"] == "Google needs to be connected again."
        assert source["last_error_reason"] == "reconnect_needed"
        assert source["skipped_transactional"] == 3
        assert "mailbox" not in source
        assert out["count"] == 3
        assert {f["title"]: f.get("source") for f in out["feeds"]} == {
            None: None,
            "Weekly Ledger": "gmail:Newsletters",
            "Harbour Notes": "gmail:Newsletters",
        }

    def test_no_label(self, ctx):
        assert _run_ok(ctx, "list")["sources"] == []


class TestRemoveGmail:
    def test_a_label_goes_with_its_feeds_and_nothing_else(self, ctx, label):
        out = _run_ok(ctx, "remove", "--url", "gmail:Newsletters")

        assert out["removed_url"] == "gmail:Newsletters"
        assert out["feeds_removed"] == 2
        assert _stored(ctx, "SELECT url FROM feeds") == [("https://example.com/feed.xml",)]
        for table in ("feed_sources", "mail_feeds", "feed_entries"):
            assert _stored(ctx, f"SELECT COUNT(*) FROM {table}") == [(0,)]

    def test_a_label_renamed_in_gmail_goes_by_either_name(self, ctx, label):
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("UPDATE feed_sources SET label_name = 'Reading'")
            conn.commit()
        assert _run_ok(ctx, "remove", "--url", "gmail:Reading")["removed_url"] == "gmail:Newsletters"
        assert _stored(ctx, "SELECT COUNT(*) FROM feed_sources") == [(0,)]

    @pytest.mark.parametrize("url", ["gmail:Other", "gmail:", "gmail-feed:99"])
    def test_an_unknown_one_errors(self, ctx, label, url):
        assert url in _run_refused(ctx, "remove", "--url", url)
        assert _stored(ctx, "SELECT COUNT(*) FROM feed_sources") == [(1,)]

    @pytest.mark.parametrize("how", ["id", "url"])
    def test_a_removed_mail_feed_stays_removed(self, ctx, label, how):
        ledger, _ = label
        args = (
            ("--id", str(ledger.feed_id)) if how == "id"
            else ("--url", f"gmail-feed:{ledger.id}")
        )
        out = _run_ok(ctx, "remove", *args)

        assert out["removed_mail_feeds"] == [{"id": ledger.id, "title": "Weekly Ledger"}]
        [(removed_at,)] = _stored(
            ctx, f"SELECT removed_at FROM mail_feeds WHERE id = {ledger.id}",
        )
        assert removed_at
        with feeds_db.connect(ctx.db_path) as conn:
            assert sources.route_identity(
                conn, ledger.source_id, identity=ledger.identity, title="Weekly Ledger",
                subject="Issue 2", text="", now=NOW,
            ) is None

    def test_a_merged_feed_names_every_mail_feed_it_took(self, ctx, label):
        ledger, harbour = label
        _run_ok(ctx, "mail-feeds", "merge", "--id", str(ledger.id), "--into", str(harbour.id))
        out = _run_ok(ctx, "remove", "--id", str(harbour.feed_id))
        assert {n["id"] for n in out["removed_mail_feeds"]} == {ledger.id, harbour.id}


class TestRefreshGmail:
    @pytest.fixture(autouse=True)
    def _nothing_due(self, ctx, label):
        with feeds_db.connect(ctx.db_path) as conn:
            for table in ("feeds", "feed_sources"):
                conn.execute(f"UPDATE {table} SET next_poll_at = ?, poll_claimed_until = ?",
                             (LATER, LATER))
            conn.commit()

    def _due(self, ctx, table):
        return [url for (url,) in _stored(
            ctx, f"SELECT url FROM {table} WHERE next_poll_at IS NULL AND poll_claimed_until IS NULL",
        )]

    def test_all(self, ctx):
        out = _run_ok(ctx, "refresh")
        assert out["reset_count"] == 2
        assert out["sources"] == ["gmail:Newsletters"]
        assert self._due(ctx, "feeds") == ["https://example.com/feed.xml"]
        assert self._due(ctx, "feed_sources") == ["gmail:Newsletters"]

    def test_a_mail_feeds_feed_makes_its_label_due(self, ctx, label):
        out = _run_ok(ctx, "refresh", "--id", str(label[0].feed_id))
        assert out["reset_count"] == 1
        assert out["sources"] == ["gmail:Newsletters"]
        assert self._due(ctx, "feeds") == []
        assert self._due(ctx, "feed_sources") == ["gmail:Newsletters"]

    def test_an_ordinary_feed_leaves_the_label_alone(self, ctx):
        [(feed_id,)] = _stored(ctx, "SELECT id FROM feeds WHERE source_id IS NULL")
        out = _run_ok(ctx, "refresh", "--id", str(feed_id))
        assert out["reset_count"] == 1
        assert out["sources"] == []
        assert self._due(ctx, "feed_sources") == []


def test_poll_leaves_a_label_to_the_scheduled_run(ctx):
    _run_ok(ctx, "add", "--url", "gmail:Newsletters")
    out = _run_ok(ctx, "poll")
    assert out["status"] == "ok"
    assert out["sources"] == [{"url": "gmail:Newsletters", "status": "scheduled"}]
    assert _stored(ctx, "SELECT next_poll_at, last_error FROM feed_sources") == [(None, None)]


class TestMailFeeds:
    def _rows(self, ctx):
        return {n["id"]: n for n in _run_ok(ctx, "mail-feeds", "list")["mail_feeds"]}

    def test_list(self, ctx, label):
        ledger, harbour = label
        _run_ok(ctx, "remove", "--id", str(harbour.feed_id))

        out = _run_ok(ctx, "mail-feeds", "list")

        assert out["count"] == 2
        rows = {n["id"]: n for n in out["mail_feeds"]}
        assert rows[ledger.id] == {
            "id": ledger.id, "source": "gmail:Newsletters", "title": "Weekly Ledger",
            "identity": "from:weekly@example.com", "match_text": "",
            "feed_id": ledger.feed_id, "category": "post", "category_slug": "post",
            "last_post_at": "2026-03-01T12:00:00+00:00", "removed": False,
        }
        assert rows[harbour.id]["removed"] is True
        assert rows[harbour.id]["feed_id"] is None

    def test_a_feed_deleted_some_other_way_reads_as_removed(self, ctx, label):
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("DELETE FROM feeds WHERE id = ?", (label[0].feed_id,))
            conn.commit()
        assert self._rows(ctx)[label[0].id]["removed"] is True

    def test_restore(self, ctx, label):
        ledger, _ = label
        _run_ok(ctx, "remove", "--id", str(ledger.feed_id))
        out = _run_ok(ctx, "mail-feeds", "restore", "--id", str(ledger.id))
        row = self._rows(ctx)[ledger.id]
        assert (row["removed"], row["feed_id"]) == (False, out["feed_id"])

    def test_merge(self, ctx, label):
        ledger, harbour = label
        out = _run_ok(
            ctx, "mail-feeds", "merge", "--id", str(ledger.id), "--into", str(harbour.id),
        )
        assert out["feed_id"] == harbour.feed_id
        assert {n["feed_id"] for n in self._rows(ctx).values()} == {harbour.feed_id}
        assert _stored(
            ctx, f"SELECT COUNT(*) FROM feed_entries WHERE feed_id = {harbour.feed_id}",
        ) == [(3,)]

    def test_split(self, ctx, label):
        out = _run_ok(
            ctx, "mail-feeds", "split", "--id", str(label[0].id),
            "--match-text", "Ledger at the weekend", "--title", "Weekend Ledger",
        )
        [row] = [n for n in self._rows(ctx).values() if n["feed_id"] == out["feed_id"]]
        assert (row["title"], row["match_text"]) == ("Weekend Ledger", "Ledger at the weekend")

    @pytest.mark.parametrize("args, said", [
        (["restore", "--id", "99"], "mail feed 99 does not exist"),
        (["merge", "--id", "1", "--into", "99"], "mail feed 99 does not exist"),
        (["merge", "--id", "1", "--into", "1"], "cannot be merged into itself"),
        (["split", "--id", "1", "--match-text", "abc", "--title", "T"], "at least 4 characters"),
        (["split", "--id", "1", "--match-text", "abcd", "--title", " "], "needs a title"),
    ])
    def test_a_refusal_is_the_error_envelope_and_changes_nothing(self, ctx, label, args, said):
        before = self._rows(ctx)
        assert said in _run_refused(ctx, "mail-feeds", *args)
        assert self._rows(ctx) == before


# ---------------------------------------------------------------------------
# Addresses and folders of mail accounts, whose other half is in Istota's own
# database. What an address costs a task is in test_cli_alias.py.
# ---------------------------------------------------------------------------


class Installed:
    """Alice's Feeds on an install that makes addresses, and two users' accounts."""

    def __init__(self, config):
        self.config = config
        self.ctx = resolve_for_user("alice", config)
        self.ctx.config = config

    def framework(self, sql, *args):
        with db.get_db(self.config.db_path) as conn:
            return [tuple(r) for r in conn.execute(sql, args)]

    def account(self, slug, user="alice", password="pw", **fields):
        with db.get_db(self.config.db_path) as conn:
            account, _ = accounts.ensure_account(
                conn, user, slug=slug, imap_host="imap.example.com",
                imap_username=f"{slug}@example.com", **fields)
            if password:
                accounts.set_password(conn, user, account.id, "imap", password)
        return account.id

    def statuses(self):
        return [s for (s,) in self.framework("SELECT status FROM email_aliases ORDER BY id")]


@pytest.fixture
def installed(make_config, monkeypatch):
    monkeypatch.setenv(aliases.MINT_COUNTED_VAR, "1")
    monkeypatch.setenv("ISTOTA_SECRET_KEY", "k" * 64)
    config = make_config(
        users={"alice": UserConfig(), "bob": UserConfig()},
        email=EmailConfig(enabled=True, bot_email="istota@bot.example.com", catchall_domain=True),
    )
    db.init_db(config.db_path)
    return Installed(config)


class TestAddresses:
    def test_add_prints_the_address_and_list_shows_it(self, installed):
        out = _run_ok(installed.ctx, "add", "--url", "alias: Projects ", "--category", "work",
                      "--group-by", "label")
        [(address,)] = installed.framework(
            "SELECT alias FROM email_aliases WHERE user_id = 'alice' AND purpose = 'feed'")
        assert out["source"]["addresses"] == [{"address": address}]
        assert (out["source"]["url"], out["source"]["category"]) == ("alias:Projects", "work")
        assert "confirm a subscription" in out["message"]
        assert _stored(
            installed.ctx,
            "SELECT s.url, c.slug, s.group_by, s.skip_auth, s.skip_transactional "
            "FROM feed_sources s JOIN feed_categories c ON c.id = s.category_id",
        ) == [("alias:Projects", "work", "label", 1, 1)]

        [source_id] = [s["id"] for s in _run_ok(installed.ctx, "list")["sources"]]
        second = alias_mail.add_address(installed.config, "alice", source_id)
        with db.get_db(installed.config.db_path) as conn:
            aliases.file_message(conn, installed.config, second, sender="a@example.com",
                                 subject="Confirm your subscription", body="x")
        alias_mail.revoke_address(
            installed.config, "alice", source_id,
            installed.framework("SELECT id FROM email_aliases WHERE alias = ?", address)[0][0])
        [source] = _run_ok(installed.ctx, "list")["sources"]
        assert (source["kind"], source["label"], source["category_slug"]) == (
            "alias", "Projects", "work")
        assert source["poll_interval_minutes"] is None
        [listed] = source["addresses"]
        assert (listed["address"], listed["held"]) == (second.alias, 1)
        assert datetime.fromisoformat(listed["last_received_at"]).utcoffset() == timedelta(0)
        # What joins the two databases stays in them.
        [(token,)] = _stored(installed.ctx, "SELECT label_id FROM feed_sources")
        assert token not in _invoke(installed.ctx, ["list"]).output

    @pytest.mark.parametrize("args, said", [
        (["--url", "alias:"], "Give the address a name"),
        (["--url", "alias:notes@example.com"], "not an email address"),
        (["--url", "alias:LISTS"], 'already an address named "Lists"'),
        (["--url", "alias:News", "--title", "Mine"], "takes no title"),
        (["--url", "alias:News", "--poll-interval-minutes", "60"], "takes no interval"),
    ])
    def test_what_is_refused_makes_nothing(self, installed, args, said):
        _run_ok(installed.ctx, "add", "--url", "alias:Lists")
        assert said in _run_refused(installed.ctx, "add", "--category", "post", *args)
        assert installed.statuses() == ["live"]
        assert _stored(installed.ctx, "SELECT url FROM feed_sources") == [("alias:Lists",)]
        assert _stored(installed.ctx, "SELECT COUNT(*) FROM feed_categories") == [(0,)]

    def test_a_server_that_makes_no_addresses_says_so(self, installed):
        installed.config.email.catchall_domain = False
        r = _invoke(installed.ctx, ["add", "--url", "alias:News", "--category", "post"])
        out = json.loads(r.output)
        assert (r.exit_code, out["reason"]) == (1, "catchall_off")
        assert "turned off on this server" in out["error"]
        for table in ("feed_sources", "feed_categories"):
            assert _stored(installed.ctx, f"SELECT COUNT(*) FROM {table}") == [(0,)]

    def test_remove_turns_every_address_off(self, installed):
        _run_ok(installed.ctx, "add", "--url", "alias:Lists")
        _run_ok(installed.ctx, "add", "--url", "alias:News")
        by_name = {s["label"]: s for s in _run_ok(installed.ctx, "list")["sources"]}
        second = alias_mail.add_address(installed.config, "alice", by_name["Lists"]["id"])
        _mail_feed(installed.ctx, "alias:Lists", "Harbour Notes", issues=1)

        out = _run_ok(installed.ctx, "remove", "--url", "alias:lists")

        assert (out["removed_url"], out["feeds_removed"]) == ("alias:Lists", 1)
        assert set(out["addresses_turned_off"]) == {
            by_name["Lists"]["addresses"][0]["address"], second.alias}
        assert installed.statuses() == ["revoked", "live", "revoked"]
        assert _stored(installed.ctx, "SELECT url FROM feed_sources") == [("alias:News",)]
        assert "alias:lists" in _run_refused(installed.ctx, "remove", "--url", "alias:lists")

    def test_the_standalone_cli_touches_none(self, installed):
        _run_ok(installed.ctx, "add", "--url", "alias:Lists")
        installed.ctx.config = None
        for verb in ("add", "remove"):
            assert "not available" in _run_refused(
                installed.ctx, verb, "--url", f"alias:{'New' if verb == 'add' else 'Lists'}")
        assert installed.statuses() == ["live"]
        assert _stored(installed.ctx, "SELECT url FROM feed_sources") == [("alias:Lists",)]


class TestFolders:
    def test_add_takes_the_slug_and_stores_the_id(self, installed):
        account = installed.account("work")
        out = _run_ok(installed.ctx, "add", "--url", "IMAP:Work/Lists/Weekly reads",
                      "--category", "post", "--poll-interval-minutes", "60")
        assert out["source"]["url"] == "imap:work/Lists/Weekly reads"
        assert "The folder is read" in out["message"]
        assert _stored(
            installed.ctx,
            "SELECT url, label_id, label_name, poll_interval_minutes FROM feed_sources",
        ) == [(f"imap:{account}/Lists/Weekly reads", f"{account}:Lists/Weekly reads",
               "Lists/Weekly reads", 60)]

    def test_every_answer_names_it_by_the_slug(self, installed):
        account = installed.account("work")
        _run_ok(installed.ctx, "add", "--url", "imap:work/inbox")
        mail_feed = _mail_feed(installed.ctx, f"imap:{account}/INBOX", "Harbour Notes")
        for args, rows in (
            (["list"], "sources"), (["poll"], "sources"), (["mail-feeds", "list"], "mail_feeds"),
        ):
            [row] = _run_ok(installed.ctx, *args)[rows]
            assert row.get("source", row.get("url")) == "imap:work/INBOX", args
        assert _run_ok(installed.ctx, "list")["feeds"][0]["source"] == "imap:work/INBOX"
        assert _run_ok(installed.ctx, "refresh", "--id", str(mail_feed.feed_id))["sources"] == [
            "imap:work/INBOX"]
        [source] = _run_ok(installed.ctx, "list")["sources"]
        assert source["kind"] == "imap" and "addresses" not in source

    @pytest.mark.parametrize("url, said", [
        ("imap:", "imap:<account>/<folder>"),
        ("imap:work", "imap:<account>/<folder>"),
        ("imap:work/", "imap:<account>/<folder>"),
        ("imap:nobody/INBOX", 'no connected mail account "nobody"'),
        ("imap:bobs/INBOX", 'no connected mail account "bobs"'),
        ("imap:{bobs}/INBOX", "no connected mail account"),
        ("imap:{work}/INBOX", "no connected mail account"),
        ("imap:paused/INBOX", "turned off or was removed"),
        ("imap:empty/INBOX", "password of this mail account is missing"),
        ("imap:work/a\tb", "no control characters"),
    ])
    def test_what_is_refused_stores_nothing(self, installed, url, said):
        ids = {"work": installed.account("work"), "bobs": installed.account("bobs", "bob")}
        installed.account("paused", enabled=False)
        installed.account("empty", password=None)
        assert said in _run_refused(
            installed.ctx, "add", "--url", url.format(**ids), "--category", "post")
        for table in ("feeds", "feed_sources", "feed_categories"):
            assert _stored(installed.ctx, f"SELECT COUNT(*) FROM {table}") == [(0,)]

    def test_no_account_is_read_where_they_are_turned_off(self, installed):
        installed.account("work")
        installed.config.mail_accounts.enabled = False
        assert "turned off on this server" in _run_refused(
            installed.ctx, "add", "--url", "imap:work/INBOX")

    def test_remove_by_slug_and_by_id_once_the_account_is_gone(self, installed):
        account = installed.account("work")
        _run_ok(installed.ctx, "add", "--url", "imap:work/INBOX")
        _run_ok(installed.ctx, "add", "--url", "imap:work/Lists")
        assert _run_ok(installed.ctx, "remove", "--url", "imap:work/inbox")["removed_url"] == (
            "imap:work/INBOX")
        with db.get_db(installed.config.db_path) as conn:
            accounts.delete_account(conn, "alice", account)
        [source] = _run_ok(installed.ctx, "list")["sources"]
        assert source["url"] == f"imap:{account}/Lists"
        # Another account may have that number for its slug.
        other = installed.account(str(account))
        _run_ok(installed.ctx, "add", "--url", f"imap:{account}/Lists")
        assert "Two mail accounts" in _run_refused(
            installed.ctx, "remove", "--url", f"imap:{account}/Lists")
        _run_ok(installed.ctx, "remove", "--url", f"imap:{other}/Lists")
        _run_ok(installed.ctx, "remove", "--url", f"imap:{account}/Lists")
        assert _stored(installed.ctx, "SELECT COUNT(*) FROM feed_sources") == [(0,)]


def test_an_export_names_the_sources_it_leaves_out(installed, tmp_path):
    installed.account("work")
    for url in ("gmail:News", "alias:Lists", "imap:work/INBOX"):
        _run_ok(installed.ctx, "add", "--url", url)
    for args in (["--json"], ["--output", str(tmp_path / "out.opml")]):
        out = _run_ok(installed.ctx, "export-opml", *args)
        assert sorted(out["sources_left_out"]) == ["alias:Lists", "imap:work/INBOX"]
        text = out.get("raw") or (tmp_path / "out.opml").read_text()
        assert "gmail:News" in text
        assert "Lists" not in text and "INBOX" not in text and "bot.example.com" not in text
    for url in ("alias:Lists", "imap:work/INBOX"):
        _run_ok(installed.ctx, "remove", "--url", url)
    assert "sources_left_out" not in _run_ok(installed.ctx, "export-opml", "--json")
