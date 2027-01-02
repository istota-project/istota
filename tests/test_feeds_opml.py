"""Tests for OPML import/export including bridger-URL rewriting."""

from datetime import datetime, timezone

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.opml import (
    export_opml,
    import_opml,
    rewrite_bridger_url,
)
from istota.feeds.workspace import synthesize_feeds_context


class TestRewriteBridgerUrl:
    def test_tumblr(self):
        url = "http://127.0.0.1:8900/tumblr/nemfrog/feed.xml"
        assert rewrite_bridger_url(url) == "tumblr:nemfrog"

    def test_arena(self):
        url = "http://127.0.0.1:8900/arena/cats-in-a-channel/feed.xml"
        assert rewrite_bridger_url(url) == "arena:cats-in-a-channel"

    def test_localhost_alias(self):
        url = "http://localhost:8900/tumblr/x/feed.xml"
        assert rewrite_bridger_url(url) == "tumblr:x"

    def test_https_form(self):
        url = "https://localhost:8900/tumblr/x/feed.xml"
        assert rewrite_bridger_url(url) == "tumblr:x"

    def test_default_port_omitted(self):
        url = "http://127.0.0.1/tumblr/x/feed.xml"
        assert rewrite_bridger_url(url) == "tumblr:x"

    def test_passes_real_urls_through(self):
        url = "https://example.com/feed.xml"
        assert rewrite_bridger_url(url) == url

    def test_passes_unknown_local_paths_through(self):
        url = "http://127.0.0.1:8900/something-else/x"
        assert rewrite_bridger_url(url) == url


SAMPLE_OPML = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>Alice's feeds</title></head>
  <body>
    <outline text="Blogs" title="Blogs">
      <outline type="rss" text="Example" title="Example"
               xmlUrl="https://example.com/feed.xml"
               htmlUrl="https://example.com" />
    </outline>
    <outline text="Tumblr" title="Tumblr">
      <outline type="rss" text="nemfrog"
               xmlUrl="http://127.0.0.1:8900/tumblr/nemfrog/feed.xml" />
    </outline>
    <outline type="rss" text="Uncategorized"
             xmlUrl="https://other.example/atom.xml" />
  </body>
</opml>
"""


class TestImportOpml:
    def test_import_creates_categories_and_feeds(self, tmp_path):
        ctx = synthesize_feeds_context("alice", tmp_path)
        result = import_opml(ctx, SAMPLE_OPML)
        assert result.feeds_added == 3
        assert result.categories_added == 2
        assert result.rewritten_bridger_urls == 1

        with feeds_db.connect(ctx.db_path) as conn:
            cats = {c.slug: c for c in feeds_db.list_categories(conn)}
            feeds = {f.url: f for f in feeds_db.list_feeds(conn)}
        assert "blogs" in cats
        assert "tumblr" in cats
        assert "tumblr:nemfrog" in feeds
        assert feeds["tumblr:nemfrog"].source_type == "tumblr"
        assert feeds["tumblr:nemfrog"].category_id == cats["tumblr"].id
        assert feeds["https://example.com/feed.xml"].source_type == "rss"
        assert feeds["https://other.example/atom.xml"].category_id is None

    def test_re_import_updates_in_place(self, tmp_path):
        ctx = synthesize_feeds_context("alice", tmp_path)
        first = import_opml(ctx, SAMPLE_OPML)
        second = import_opml(ctx, SAMPLE_OPML)
        assert first.feeds_added == 3
        assert second.feeds_added == 0
        assert second.feeds_updated == 3


    def test_a_url_in_place_of_a_title_is_not_stored(self, tmp_path):
        """ISSUE-1415: our own export writes the URL as `text` for a feed with
        no title. Stored, it would keep the feed's own title out for good."""
        ctx = synthesize_feeds_context("alice", tmp_path)
        bridger = "http://127.0.0.1:8900/tumblr/x/feed.xml"
        import_opml(ctx, f"""<opml version="2.0"><body>
          <outline type="rss" text="https://example.com/a" xmlUrl="https://example.com/a"/>
          <outline type="rss" text="{bridger}" xmlUrl="{bridger}"/>
          <outline type="rss" text="Arena:/chan" xmlUrl="Arena:/chan"/>
          <outline type="rss" text="Mine" xmlUrl="https://example.com/b"/>
        </body></opml>""")
        exported = export_opml(ctx)
        import_opml(ctx, exported)
        with feeds_db.connect(ctx.db_path) as conn:
            titles = {f.url: f.title for f in feeds_db.list_feeds(conn)}
        assert titles == {
            "https://example.com/a": None,
            "tumblr:x": None,
            "arena:chan": None,
            "https://example.com/b": "Mine",
        }


class TestExportOpml:
    def test_round_trips_categories_and_feeds(self, tmp_path):
        ctx = synthesize_feeds_context("alice", tmp_path)
        import_opml(ctx, SAMPLE_OPML)
        xml = export_opml(ctx)
        assert "<opml" in xml
        assert "https://example.com/feed.xml" in xml
        # Re-importing the exported XML should be a no-op (every feed updates)
        ctx2 = synthesize_feeds_context(
            "other", tmp_path / "other_workspace",
        )
        result = import_opml(ctx2, xml)
        assert result.feeds_added == 3
        assert result.categories_added == 2


class TestGmailLabels:
    def _ctx(self, tmp_path, user="alice"):
        return synthesize_feeds_context(user, tmp_path / user)

    def _with_a_label(self, tmp_path):
        """A label in a category with one mail feed in it, beside a feed."""
        ctx = self._ctx(tmp_path)
        import_opml(ctx, """<opml version="2.0"><body>
          <outline text="Post"><outline type="rss" text="x" xmlUrl="gmail:News/Weekly?"/></outline>
          <outline type="rss" text="Example" xmlUrl="https://example.com/feed.xml"/>
        </body></opml>""")
        with feeds_db.connect(ctx.db_path) as conn:
            [source] = sources.list_sources(conn)
            sources.route_identity(
                conn, source.id, identity="from:harbour@example.com", title="Harbour Notes",
                subject="Issue 1", text="", now=datetime(2026, 3, 1, tzinfo=timezone.utc),
            )
            conn.commit()
        return ctx

    def _state(self, ctx):
        with feeds_db.connect(ctx.db_path) as conn:
            cats = {c.id: c.title for c in feeds_db.list_categories(conn)}
            return (
                [(s.url, cats.get(s.category_id)) for s in sources.list_sources(conn)],
                [(f.url, f.title, cats.get(f.category_id)) for f in feeds_db.list_subscriptions(conn)],
            )

    def test_export_has_the_label_and_not_its_mail_feeds(self, tmp_path):
        xml = export_opml(self._with_a_label(tmp_path))
        assert xml.count("gmail:") == 1
        assert 'xmlUrl="gmail:News/Weekly?"' in xml
        assert "gmail-feed:" not in xml
        assert "Harbour Notes" not in xml

    def test_it_round_trips_to_another_install(self, tmp_path):
        ctx = self._with_a_label(tmp_path)
        other = self._ctx(tmp_path, "bob")
        result = import_opml(other, export_opml(ctx))
        assert result.feeds_added == 2
        assert self._state(other) == self._state(ctx) == (
            [("gmail:News/Weekly?", "Post")],
            [("https://example.com/feed.xml", "Example", None)],
        )

    def test_a_label_already_added_is_left_as_it_is(self, tmp_path):
        ctx = self._with_a_label(tmp_path)
        with feeds_db.connect(ctx.db_path) as conn:
            [source] = sources.list_sources(conn)
            sources.update_source(conn, source.id, category_id=None, poll_interval_minutes=60)
            conn.commit()
        result = import_opml(ctx, """<opml version="2.0"><body><outline text="Post">
          <outline type="rss" text="x" xmlUrl="GMAIL:News/Weekly?"/></outline></body></opml>""")
        assert (result.feeds_added, result.feeds_skipped) == (0, 1)
        with feeds_db.connect(ctx.db_path) as conn:
            [source] = sources.list_sources(conn)
        assert (source.category_id, source.poll_interval_minutes) == (None, 60)

    def test_a_label_renamed_in_gmail_is_exported_by_its_name_now(self, tmp_path):
        """The name it was added under finds no label on another install. The
        export still imports into the same one as nothing new."""
        ctx = self._with_a_label(tmp_path)
        with feeds_db.connect(ctx.db_path) as conn:
            conn.execute("UPDATE feed_sources SET label_id = 'Label_7', label_name = 'Reading'")
            conn.commit()
        xml = export_opml(ctx)
        assert 'xmlUrl="gmail:Reading"' in xml
        assert import_opml(ctx, xml).feeds_skipped == 1
        with feeds_db.connect(ctx.db_path) as conn:
            assert len(sources.list_sources(conn)) == 1

    def test_what_cannot_be_imported_is_skipped_and_the_rest_imported(self, tmp_path):
        ctx = self._ctx(tmp_path)
        result = import_opml(ctx, """<opml version="2.0"><body>
          <outline type="rss" text="a" xmlUrl="gmail-feed:3"/>
          <outline type="rss" text="b" xmlUrl="gmail:"/>
          <outline type="rss" text="c" xmlUrl="gmail:harbour@example.com"/>
          <outline type="rss" text="d" xmlUrl="alias:Projects"/>
          <outline type="rss" text="e" xmlUrl="imap:1/Newsletters"/>
          <outline type="rss" text="f" xmlUrl="imap:work/Newsletters"/>
          <outline type="rss" text="g" xmlUrl="mail-feed:4"/>
          <outline type="rss" text="Example" xmlUrl="https://example.com/feed.xml"/>
        </body></opml>""")
        assert (result.feeds_added, result.feeds_skipped) == (1, 7)
        assert self._state(ctx) == ([], [("https://example.com/feed.xml", "Example", None)])
