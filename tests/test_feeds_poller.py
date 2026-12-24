"""Tests for the polling engine — RSS conditional GET + error backoff.

Doesn't hit the network. ``http_get`` is stubbed; the Tumblr/Are.na
provider modules are tested separately (Phase 1 keeps them as a vendored
copy of the rss-bridger logic, which already has its own tests).
"""

from datetime import datetime, timedelta, timezone

import pytest

from tests.support.feed_server import FeedServer
from tests.support.monotonic_spy import monotonic_spy

pytest.importorskip("feedparser", reason="feeds extra not installed")

from istota.feeds import db as feeds_db
from istota.feeds.models import (
    MIN_ENTRIES_PER_FEED,
    POLL_CLAIM_SECONDS,
    FeedRecord,
)
from istota.feeds.poller import (
    _backoff_interval,
    poll_due_feeds,
    poll_feed,
)


# ---------------------------------------------------------------------------
# stubbed http_get fixtures
# ---------------------------------------------------------------------------


class _StubResponse:
    def __init__(self, *, status_code=200, content=b"", headers=None):
        self.status_code = status_code
        self.content = content
        self.text = content.decode("utf-8", "ignore")
        self.headers = headers or {}


def _stub_get_factory(response: _StubResponse):
    def _get(url, **kwargs):
        return response
    return _get


SAMPLE_RSS = b"""<?xml version="1.0"?>
<rss version="2.0">
<channel>
<title>Example</title>
<link>https://example.com</link>
<item>
  <title>Hello</title>
  <link>https://example.com/hello</link>
  <guid>hello-1</guid>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description>&lt;p&gt;Hello world&lt;/p&gt;</description>
</item>
</channel>
</rss>
"""


# ---------------------------------------------------------------------------
# _backoff_interval — pure function
# ---------------------------------------------------------------------------


class TestBackoffInterval:
    def test_first_error_doubles_once(self):
        # error_count = 1 → 2 ** 0 = 1× base
        assert _backoff_interval(30, 1, 24 * 60) == 30

    def test_doubles_each_consecutive_error(self):
        assert _backoff_interval(30, 2, 24 * 60) == 60
        assert _backoff_interval(30, 3, 24 * 60) == 120
        assert _backoff_interval(30, 4, 24 * 60) == 240

    def test_caps_at_max(self):
        assert _backoff_interval(30, 20, 24 * 60) == 24 * 60


# ---------------------------------------------------------------------------
# poll_feed — RSS happy path + 304 + 5xx
# ---------------------------------------------------------------------------


def _rss_feed() -> FeedRecord:
    return FeedRecord(
        id=1, url="https://example.com/feed.xml",
        title=None, site_url=None, category_id=None,
        source_type="rss", etag=None, last_modified=None,
        last_fetched_at=None, last_error=None, error_count=0,
        poll_interval_minutes=30, next_poll_at=None,
    )


class TestPollFeedRss:
    def test_happy_path_parses_entries(self):
        resp = _StubResponse(
            status_code=200,
            content=SAMPLE_RSS,
            headers={"ETag": '"abc"', "Last-Modified": "Thu, 01 May 2026 12:00:00 GMT"},
        )
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.error is None
        assert result.not_modified is False
        assert result.etag == '"abc"'
        assert result.last_modified == "Thu, 01 May 2026 12:00:00 GMT"
        assert result.discovered_title == "Example"
        assert len(result.items) == 1
        assert result.items[0].guid == "hello-1"
        assert result.items[0].title == "Hello"

    def test_304_returns_not_modified(self):
        resp = _StubResponse(status_code=304, content=b"", headers={})
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.not_modified is True
        assert result.items == []
        assert result.error is None

    def test_5xx_records_error(self):
        resp = _StubResponse(status_code=503, content=b"", headers={})
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.not_modified is False
        assert result.error is not None
        assert "503" in result.error

    def test_conditional_headers_sent(self):
        captured = {}

        def _get(url, **kwargs):
            captured["headers"] = kwargs.get("headers", {})
            return _StubResponse(status_code=304)

        feed = _rss_feed()
        feed.etag = '"prev"'
        feed.last_modified = "Wed, 30 Apr 2026 12:00:00 GMT"
        poll_feed(feed, http_get=_get)
        assert captured["headers"].get("If-None-Match") == '"prev"'
        assert captured["headers"].get("If-Modified-Since") == feed.last_modified

    def test_html_tags_stripped_from_titles(self):
        # The Atlantic's Atom feed ships ``<title type="html">`` with inline
        # markup (``<em>`` around emphasised words). feedparser decodes it to
        # real tags; we store titles as plain text, so the reader shows the
        # words, not literal ``<em>…</em>``.
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example</title>
  <link href="https://example.com"/>
  <entry>
    <id>atom-1</id>
    <title type="html">The &lt;em&gt;Other&lt;/em&gt; Case for X</title>
    <link href="https://example.com/x"/>
    <summary type="html">&lt;p&gt;Body&lt;/p&gt;</summary>
  </entry>
</feed>
"""
        resp = _StubResponse(status_code=200, content=atom)
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert len(result.items) == 1
        assert result.items[0].title == "The Other Case for X"
        # Plain-text titles never render the body path's HTML.
        assert result.items[0].content_html is not None


    def test_entities_decoded_in_title_and_text(self):
        # ISSUE-957: the description is once-escaped HTML holding character
        # references, and the stored plain text showed them literally.
        rss = b"""<?xml version="1.0"?>
<rss version="2.0">
<channel>
<title>News &amp;amp; Notes</title>
<link>https://example.com</link>
<item>
  <title>The patient&amp;#x27;s &amp;quot;choice&amp;quot;</title>
  <link>https://example.com/a</link>
  <guid>a-1</guid>
  <description>&lt;p&gt;The patient&amp;#x27;s &amp;quot;supply disruption&amp;quot; &amp;amp;lt;b&amp;amp;gt;&lt;/p&gt;</description>
</item>
</channel>
</rss>
"""
        resp = _StubResponse(status_code=200, content=rss)
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        item = result.items[0]
        assert item.title == 'The patient\'s "choice"'
        assert item.content_text == 'The patient\'s "supply disruption" &lt;b&gt;'
        assert result.discovered_title == "News & Notes"

    def test_plain_text_title_is_not_decoded(self):
        # An Atom ``type="text"`` title is literal text already; decoding it
        # again would turn a written ``&amp;`` into ``&``.
        atom = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example</title>
  <entry>
    <id>atom-2</id>
    <title type="text">Escaping &amp;amp; and &lt;b&gt; in HTML</title>
    <link href="https://example.com/y"/>
    <summary type="html">&lt;p&gt;Body&lt;/p&gt;</summary>
  </entry>
</feed>
"""
        resp = _StubResponse(status_code=200, content=atom)
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.items[0].title == "Escaping &amp; and <b> in HTML"


# ---------------------------------------------------------------------------
# poll_due_feeds — persists state, applies backoff, dedupes entries
# ---------------------------------------------------------------------------


class TestPollDueFeeds:
    def test_persists_entries_and_clears_error(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn,
                url="https://example.com/feed.xml",
                title=None, site_url=None,
                source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            conn.commit()

        resp = _StubResponse(
            status_code=200,
            content=SAMPLE_RSS,
            headers={"ETag": '"v1"'},
        )
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=_stub_get_factory(resp), now=now,
            )
            entries = feeds_db.list_entries(conn)
            feed = feeds_db.list_feeds(conn)[0]

        assert len(outcomes) == 1
        feed_record, result, new_count = outcomes[0]
        assert new_count == 1
        assert result.error is None
        assert len(entries) == 1
        assert entries[0].guid == "hello-1"
        assert feed.etag == '"v1"'
        assert feed.error_count == 0
        assert feed.next_poll_at is not None

    def test_5xx_increments_error_count_and_backs_off(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.com/feed.xml",
                title=None, site_url=None,
                source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            conn.commit()
        resp = _StubResponse(status_code=503)
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp), now=now)
            feed = feeds_db.list_feeds(conn)[0]
        assert feed.error_count == 1
        assert feed.last_error and "503" in feed.last_error
        assert feed.next_poll_at is not None
        # Next poll should be ~30 min out (one backoff doubling = 1× base).
        next_dt = datetime.fromisoformat(feed.next_poll_at)
        delta = (next_dt - now).total_seconds() / 60
        assert 25 <= delta <= 35

    def test_repeat_polls_dedupe_by_guid(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.com/feed.xml",
                title=None, site_url=None,
                source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            conn.commit()
        resp = _StubResponse(status_code=200, content=SAMPLE_RSS)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp),
                           now=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc))
            # Reset next_poll_at so the second pass picks up the feed.
            conn.execute("UPDATE feeds SET next_poll_at = NULL")
            conn.commit()
            poll_due_feeds(conn, http_get=_stub_get_factory(resp),
                           now=datetime(2026, 5, 1, 13, 0, tzinfo=timezone.utc))
            entries = feeds_db.list_entries(conn)
        assert len(entries) == 1  # second poll didn't double-insert


# ---------------------------------------------------------------------------
# RSS image dedup + hero-strip (Guardian 3×, PetaPixel 2×)
# ---------------------------------------------------------------------------


class TestTheUsersTitleIsKept:
    """ISSUE-1415: a poll wrote the feed's own title over the stored one."""

    def _poll(self, conn, **upsert):
        fields = {
            "url": "https://example.com/feed.xml", "title": None, "site_url": None,
            "source_type": "rss", "category_id": None, "poll_interval_minutes": 30,
        }
        feeds_db.upsert_feed(conn, **{**fields, **upsert})
        conn.execute("UPDATE feeds SET next_poll_at = NULL")
        conn.commit()
        poll_due_feeds(
            conn,
            http_get=_stub_get_factory(_StubResponse(status_code=200, content=SAMPLE_RSS)),
        )
        return feeds_db.list_feeds(conn)[0]

    @pytest.mark.parametrize("title, expected", [
        ("Mine", "Mine"),
        (None, "Example"),
        ("  ", "Example"),
        # A stand-in for "no title", which must not become the user's own.
        ("https://example.com/feed.xml", "Example"),
    ])
    def test_after_an_add(self, tmp_path, title, expected):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            assert self._poll(conn, title=title).title == expected

    def test_after_a_rename(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            assert self._poll(conn).title == "Example"
            assert self._poll(conn, title="Mine").title == "Mine"
            assert self._poll(conn).title == "Mine"

    @pytest.mark.parametrize("status", [304, 429, 503])
    def test_a_title_cleared_during_a_poll_is_still_filled(self, tmp_path, status):
        """The run wrote back the validators it had read at its start, so the
        next request was conditional again and its 304 brought no title."""
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feed = self._poll(conn, title="Mine")
            conn.execute("UPDATE feeds SET etag = 'v1', next_poll_at = NULL")
            conn.commit()

            def _get(url, **kwargs):
                with feeds_db.connect(path) as other:
                    feeds_db.clear_feed_title(other, feed.id)
                    other.commit()
                return _StubResponse(status_code=status)

            poll_due_feeds(conn, http_get=_get)
            row = feeds_db.list_feeds(conn)[0]
        assert (row.title, row.etag) == (None, None)

    def test_a_url_stored_as_a_title_earlier_is_filled(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            self._poll(conn)
            conn.execute("UPDATE feeds SET title = url")
            assert self._poll(conn).title == "Example"


def _first_item(rss_bytes):
    """Poll a stubbed RSS body and return the single FetchedItem."""
    resp = _StubResponse(status_code=200, content=rss_bytes)
    result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
    assert result.error is None
    assert len(result.items) == 1
    return result.items[0]


GUARDIAN_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss xmlns:media="http://search.yahoo.com/mrss/" version="2.0">
<channel><title>G</title><link>https://g.com</link>
<item>
  <title>Match</title>
  <link>https://g.com/a</link>
  <guid>g-1</guid>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description>&lt;p&gt;Kick off soon.&lt;/p&gt;</description>
  <media:content width="140" url="https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=140&amp;s=aaa"/>
  <media:content width="460" url="https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=460&amp;s=bbb"/>
  <media:content width="700" url="https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=700&amp;s=ccc"/>
</item>
</channel></rss>
"""


PETAPIXEL_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
<channel><title>P</title><link>https://p.com</link>
<item>
  <title>Deals</title>
  <link>https://p.com/a</link>
  <guid>p-1</guid>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description><![CDATA[<p class="feature-image"><a href="https://p.com/a"><img width="1600" src="https://p.com/uploads/cover.jpg" class="wp-post-image" /></a></p><p>Looking to save on new photography gear this Fourth of July?</p>]]></description>
  <enclosure url="https://p.com/uploads/clip.mp4" length="1234" type="video/mp4" />
</item>
</channel></rss>
"""


MULTI_INLINE_RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
<channel><title>X</title><link>https://x.com</link>
<item>
  <title>Gallery piece</title>
  <link>https://x.com/a</link>
  <guid>x-1</guid>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description><![CDATA[<p><img src="https://x.com/lead.jpg" /></p><p>intro text</p><figure><img src="https://x.com/mid.jpg" /></figure><p>more text</p>]]></description>
</item>
</channel></rss>
"""


class TestRssImageDedup:
    def test_guardian_resolution_variants_collapse_to_one_hero(self):
        item = _first_item(GUARDIAN_RSS)
        assert item.image_urls == [
            "https://i.guim.co.uk/img/media/abc/master/3049.jpg?width=700&s=ccc"
        ]

    def test_petapixel_lead_image_becomes_hero_and_leaves_body(self):
        item = _first_item(PETAPIXEL_RSS)
        # Hero is the in-body lead image; the video enclosure is not an image.
        assert item.image_urls == ["https://p.com/uploads/cover.jpg"]
        # The lead image no longer sits in the body (no hero+body dup)...
        assert "cover.jpg" not in (item.content_html or "")
        # ...but the article text survives untouched.
        assert "Looking to save" in (item.content_html or "")

    def test_inline_images_past_the_lead_are_preserved(self):
        item = _first_item(MULTI_INLINE_RSS)
        # Only the lead is promoted to the hero.
        assert item.image_urls == ["https://x.com/lead.jpg"]
        # The lead is stripped from the body, the mid-article image stays.
        assert "lead.jpg" not in (item.content_html or "")
        assert "mid.jpg" in (item.content_html or "")


class TestArenaEmbedPassthrough:
    """The provider→storage seam for playable media.

    ``embed_url`` is the one field the reader needs to build a player, and it
    crosses three boundaries (FetchedItem → EntryRecord → row). A silent drop
    at any of them puts the blank-ish card back.
    """

    def test_embed_url_reaches_storage(self, tmp_path, monkeypatch):
        from istota.feeds import db as feeds_db
        from istota.feeds.models import FetchedItem
        from istota.feeds.providers import arena as arena_provider

        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="arena:c", title="C", site_url=None,
                source_type="arena", category_id=None, poll_interval_minutes=60,
            )
            conn.commit()

        monkeypatch.setattr(arena_provider, "fetch", lambda ident, **kw: [
            FetchedItem(
                guid="1", title="Vid", url="https://www.are.na/block/1",
                image_urls=["https://cdn/thumb.jpg"],
                embed_url="https://www.youtube.com/watch?v=abc",
            ),
        ])

        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn)
            entries = feeds_db.list_entries(conn)

        assert entries[0].embed_url == "https://www.youtube.com/watch?v=abc"


# ---------------------------------------------------------------------------
# Non-image media attachments (ISSUE-356)
# ---------------------------------------------------------------------------


MASTODON_VIDEO_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>M</title><link>https://example.town/@someone</link>
<item>
  <guid isPermaLink="true">https://example.town/@someone/1</guid>
  <link>https://example.town/@someone/1</link>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description>&lt;p&gt;a clip&lt;/p&gt;</description>
  <media:content url="https://assets.example.town/media/117/original/clip.mp4"
     type="video/mp4" fileSize="1234567" medium="video"/>
</item>
</channel></rss>
"""


MASTODON_IMAGE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>M</title><link>https://example.town/@someone</link>
<item>
  <guid isPermaLink="true">https://example.town/@someone/2</guid>
  <link>https://example.town/@someone/2</link>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description>&lt;p&gt;a pic&lt;/p&gt;</description>
  <media:content url="https://assets.example.town/media/118/original/pic.png"
     type="image/png" fileSize="999" medium="image"/>
</item>
</channel></rss>
"""


MIXED_MEDIA_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>M</title><link>https://example.town/@someone</link>
<item>
  <guid isPermaLink="true">https://example.town/@someone/3</guid>
  <link>https://example.town/@someone/3</link>
  <pubDate>Thu, 01 May 2026 12:00:00 GMT</pubDate>
  <description>&lt;p&gt;both&lt;/p&gt;</description>
  <media:content url="https://assets.example.town/media/119/original/still.jpg"
     type="image/jpeg" medium="image"/>
  <media:content url="https://assets.example.town/media/120/original/clip.mp4"
     type="video/mp4" medium="video"/>
</item>
</channel></rss>
"""


UNTYPED_VIDEO_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>M</title><link>https://example.com</link>
<item>
  <guid>u-1</guid>
  <link>https://example.com/u1</link>
  <description>&lt;p&gt;no type and no medium&lt;/p&gt;</description>
  <media:content url="https://example.com/media/clip.mp4"/>
</item>
</channel></rss>
"""


UNTYPED_IMAGE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">
<channel><title>M</title><link>https://example.com</link>
<item>
  <guid>u-2</guid>
  <link>https://example.com/u2</link>
  <description>&lt;p&gt;no type and no medium&lt;/p&gt;</description>
  <media:content url="https://example.com/media/photo.jpg"/>
</item>
</channel></rss>
"""


PODCAST_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
<channel><title>P</title><link>https://pod.example.com</link>
<item>
  <title>Episode 12</title>
  <guid>pod-12</guid>
  <link>https://pod.example.com/12</link>
  <description>&lt;p&gt;show notes&lt;/p&gt;</description>
  <enclosure url="https://pod.example.com/audio/12.mp3" length="99" type="audio/mpeg"/>
</item>
</channel></rss>
"""


class TestNonImageMediaAttachments:
    """A ``media:content`` video is not a hero image (ISSUE-356).

    The enclosure loop always gated on ``image/``; the ``media:content`` loop
    did not, so Mastodon's video attachment — which arrives only as
    ``media:content`` — landed in ``image_urls`` and the reader painted it
    into an ``<img src>`` that never decodes.
    """

    def test_a_video_attachment_is_not_stored_as_an_image(self):
        item = _first_item(MASTODON_VIDEO_RSS)
        assert item.image_urls == []

    def test_a_video_attachment_is_stored_as_playable_media(self):
        item = _first_item(MASTODON_VIDEO_RSS)
        assert item.media_url == "https://assets.example.town/media/117/original/clip.mp4"
        assert item.media_type == "video/mp4"

    def test_an_image_attachment_is_still_a_hero(self):
        item = _first_item(MASTODON_IMAGE_RSS)
        assert item.image_urls == ["https://assets.example.town/media/118/original/pic.png"]
        assert item.media_url is None

    def test_a_post_carrying_both_keeps_the_image_and_the_video(self):
        item = _first_item(MIXED_MEDIA_RSS)
        assert item.image_urls == ["https://assets.example.town/media/119/original/still.jpg"]
        assert item.media_url == "https://assets.example.town/media/120/original/clip.mp4"

    def test_an_untyped_attachment_falls_back_to_its_extension(self):
        # No type and no medium: the extension is the only evidence there is,
        # and a bare .mp4 is exactly the shape that broke.
        item = _first_item(UNTYPED_VIDEO_RSS)
        assert item.image_urls == []
        assert item.media_url == "https://example.com/media/clip.mp4"
        assert item.media_type == "video/mp4"

    def test_an_untyped_image_still_reads_as_an_image(self):
        # Unchanged for everything the extension does not name as playable, so
        # no feed loses a hero to this fix.
        item = _first_item(UNTYPED_IMAGE_RSS)
        assert item.image_urls == ["https://example.com/media/photo.jpg"]
        assert item.media_url is None

    def test_a_video_enclosure_becomes_playable_media(self):
        # PetaPixel's mp4 enclosure was already kept out of image_urls; it was
        # simply dropped on the floor. It has somewhere to go now.
        item = _first_item(PETAPIXEL_RSS)
        assert item.image_urls == ["https://p.com/uploads/cover.jpg"]
        assert item.media_url == "https://p.com/uploads/clip.mp4"
        assert item.media_type == "video/mp4"

    def test_an_audio_enclosure_becomes_playable_media(self):
        item = _first_item(PODCAST_RSS)
        assert item.media_url == "https://pod.example.com/audio/12.mp3"
        assert item.media_type == "audio/mpeg"

    @pytest.mark.parametrize("attrs", [
        # An unrecognised MIME type must not cost the entry its hero. The old
        # media:content loop took every URL whatever its type said, and
        # application/octet-stream is a common CDN default.
        'type="application/octet-stream"',
        'type="application/octet-stream" medium="image"',
        # A MIME type that is not a type at all.
        'type="image"',
        # MRSS's medium legitimately takes values outside our three.
        'medium="document"',
    ])
    def test_an_oddly_typed_image_attachment_keeps_its_hero(self, attrs):
        rss = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">'
            "<channel><title>M</title><link>https://example.com</link><item>"
            "<guid>odd-1</guid><link>https://example.com/odd</link>"
            "<description>&lt;p&gt;hi&lt;/p&gt;</description>"
            f'<media:content url="https://example.com/media/photo.jpg" {attrs}/>'
            "</item></channel></rss>"
        ).encode()
        item = _first_item(rss)
        assert item.image_urls == ["https://example.com/media/photo.jpg"]
        assert item.media_url is None

    def test_an_oddly_typed_video_attachment_still_plays(self):
        # Same fall-through, landing on the extension rather than the default.
        rss = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/">'
            "<channel><title>M</title><link>https://example.com</link><item>"
            "<guid>odd-2</guid><link>https://example.com/odd2</link>"
            "<description>&lt;p&gt;hi&lt;/p&gt;</description>"
            '<media:content url="https://example.com/media/clip.mp4"'
            ' type="application/octet-stream"/>'
            "</item></channel></rss>"
        ).encode()
        item = _first_item(rss)
        assert item.image_urls == []
        assert item.media_url == "https://example.com/media/clip.mp4"

    def test_an_untyped_enclosure_is_still_dropped(self):
        # The `untyped` kwarg's whole reason for existing: an <enclosure> with
        # no evidence was always discarded, where a media:content was kept as
        # an image. Unifying the two would change what a feed shows.
        rss = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<rss version="2.0">'
            "<channel><title>E</title><link>https://example.com</link><item>"
            "<guid>enc-1</guid><link>https://example.com/e1</link>"
            "<description>&lt;p&gt;hi&lt;/p&gt;</description>"
            '<enclosure url="https://example.com/media/thing" length="1"/>'
            "</item></channel></rss>"
        ).encode()
        item = _first_item(rss)
        assert item.image_urls == []
        assert item.media_url is None

    def test_a_media_url_is_stored_stripped(self):
        # The scheme check runs on a stripped copy, so the stripped copy is
        # what gets stored — otherwise the value checked is not the value used.
        from istota.feeds.poller import _rss_entry_to_item

        item = _rss_entry_to_item({
            "id": "s-1",
            "link": "https://example.com/s1",
            "summary": "<p>hi</p>",
            "media_content": [
                {"url": "  https://example.com/clip.mp4  ", "type": "video/mp4"},
            ],
        })
        assert item.media_url == "https://example.com/clip.mp4"

    def test_a_non_http_media_url_is_refused(self):
        # The URL is remote input and ends up in a `src`, so the sanitizer's
        # bar — http/https only — applies on the way in, not on the way out.
        from istota.feeds.poller import _rss_entry_to_item

        item = _rss_entry_to_item({
            "id": "x-1",
            "link": "https://example.com/x1",
            "summary": "<p>hi</p>",
            "media_content": [{"url": "javascript:alert(1)", "type": "video/mp4"}],
        })
        assert item.media_url is None
        assert item.image_urls == []

    def test_media_reaches_storage(self, tmp_path):
        """FetchedItem → EntryRecord → row, the seam ``embed_url`` has a test
        for. A silent drop at any of the three puts the broken hero back."""
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.town/@someone.rss", title="M",
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=60,
            )
            conn.commit()

        resp = _StubResponse(status_code=200, content=MASTODON_VIDEO_RSS)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp))
            entries = feeds_db.list_entries(conn)

        assert entries[0].media_url == "https://assets.example.town/media/117/original/clip.mp4"
        assert entries[0].media_type == "video/mp4"
        assert entries[0].image_urls == []


# ---------------------------------------------------------------------------
# observation marker + poll claims (ISSUE-388)
# ---------------------------------------------------------------------------


# A well-formed feed that legitimately holds nothing. It returns no item, so
# it does not advance the marker — the same answer the error page below gets,
# and deliberately so: the two are indistinguishable without the completeness
# reasoning this design removed, and keeping history is the safe reading.
EMPTY_RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>Example</title></channel></rss>
"""

# Served at HTTP 200 with `bozo` False, parsing cleanly into zero entries. If
# a response like this advanced the marker, one proxy error would make a
# whole feed's history age-eligible at once.
HTML_ERROR_PAGE = b"<html><body><h1>404 Not Found</h1></body></html>"

TWO_ITEM_RSS = b"""<?xml version="1.0"?>
<rss version="2.0">
<channel>
<title>Example</title>
<item><guid>one</guid><title>One</title></item>
<item><guid>two</guid><title>Two</title></item>
</channel>
</rss>
"""


def _seed_rss_feed(tmp_path, *, url="https://example.com/feed.xml"):
    path = tmp_path / "feeds.db"
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        feed_id = feeds_db.upsert_feed(
            conn, url=url, title=None, site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30,
        )
        conn.commit()
    return path, feed_id


def _make_due(path):
    with feeds_db.connect(path) as conn:
        conn.execute(
            "UPDATE feeds SET next_poll_at = NULL, poll_claimed_until = NULL"
        )
        conn.commit()


class TestTheObservationMarker:
    """``feeds.last_items_seen_at`` advances when, and only when, a response
    returned at least one identifiable item."""

    def test_a_response_carrying_items_advances_it_and_stamps_each_entry(
        self, tmp_path,
    ):
        path, _ = _seed_rss_feed(tmp_path)
        now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        resp = _StubResponse(status_code=200, content=TWO_ITEM_RSS)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp), now=now)
            feed = feeds_db.list_feeds(conn)[0]
            rows = {
                r["guid"]: r["last_seen_at"]
                for r in conn.execute("SELECT guid, last_seen_at FROM feed_entries")
            }
        assert feed.last_items_seen_at is not None
        # Every entry the response returned carries exactly the feed's marker,
        # which is what protects it from the age pass.
        assert set(rows) == {"one", "two"}
        assert set(rows.values()) == {feed.last_items_seen_at}

    def test_a_second_response_advances_it_and_stamps_only_what_it_returned(
        self, tmp_path,
    ):
        path, _ = _seed_rss_feed(tmp_path)
        first = _StubResponse(status_code=200, content=TWO_ITEM_RSS)
        second = _StubResponse(status_code=200, content=SAMPLE_RSS)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(first),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(second),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
            rows = {
                r["guid"]: r["last_seen_at"]
                for r in conn.execute("SELECT guid, last_seen_at FROM feed_entries")
            }
        assert feed.last_items_seen_at > first_marker
        assert rows["hello-1"] == feed.last_items_seen_at
        # The two the second response did not return keep the older stamp, and
        # are the only rows the age pass can reach.
        assert rows["one"] == first_marker
        assert rows["two"] == first_marker

    def test_a_valid_empty_response_does_not_advance_it(self, tmp_path):
        """A genuinely empty feed keeps its history.

        The cost is stated in the spec: such a feed is never age-pruned and is
        bounded by the maximum alone. That is the safe direction.
        """
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=EMPTY_RSS)
                ),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
            row = conn.execute(
                "SELECT last_seen_at FROM feed_entries WHERE guid='hello-1'"
            ).fetchone()
        assert feed.last_items_seen_at == first_marker
        assert row["last_seen_at"] == first_marker

    def test_an_html_error_page_does_not_advance_it(self, tmp_path):
        """The control the whole rule rests on.

        The assertion is on the marker itself, not on "no entry was inserted"
        — that is equally true of a legitimately empty feed, so it cannot tell
        the two apart, and only the marker says whether a feed's stored history
        just became age-eligible on the strength of a proxy error.
        """
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=HTML_ERROR_PAGE)
                ),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
            row = conn.execute(
                "SELECT last_seen_at FROM feed_entries WHERE guid='hello-1'"
            ).fetchone()
        # The response was a 200 that parsed without complaint, so nothing
        # upstream of the marker rule refused it.
        assert outcomes[0][1].error is None
        assert outcomes[0][1].items == []
        assert feed.last_items_seen_at == first_marker
        assert row["last_seen_at"] == first_marker

    def test_a_304_preserves_it_and_clears_the_claim(self, tmp_path):
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(_StubResponse(status_code=304)),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
        assert feed.last_items_seen_at == first_marker
        assert feed.poll_claimed_until is None

    def test_an_error_preserves_it_and_clears_the_claim(self, tmp_path):
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(_StubResponse(status_code=503)),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
        assert feed.last_items_seen_at == first_marker
        assert feed.poll_claimed_until is None

    def test_a_rate_limit_preserves_it_and_clears_the_claim(self, tmp_path):
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            first_marker = feeds_db.list_feeds(conn)[0].last_items_seen_at
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn,
                http_get=_stub_get_factory(
                    _StubResponse(status_code=429, headers={"Retry-After": "60"})
                ),
                now=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
        assert feed.last_items_seen_at == first_marker
        assert feed.poll_claimed_until is None
        assert feed.last_throttled_at is not None

    def test_a_provider_response_advances_it(self, tmp_path, monkeypatch):
        """A provider that returned normally validated its own payload, and a
        non-empty list is an ordinary response carrying items."""
        from istota.feeds.models import FetchedItem
        from istota.feeds.providers import arena as arena_provider

        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="arena:chan", title=None, site_url=None,
                source_type="arena", category_id=None, poll_interval_minutes=60,
            )
            conn.commit()
        monkeypatch.setattr(
            arena_provider, "fetch", lambda ident, **kw: [FetchedItem(guid="b1")],
        )
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
            row = conn.execute(
                "SELECT last_seen_at FROM feed_entries WHERE guid='b1'"
            ).fetchone()
        assert feed.last_items_seen_at is not None
        assert row["last_seen_at"] == feed.last_items_seen_at

    def test_a_provider_that_rejects_its_payload_does_not_advance_it(
        self, tmp_path, monkeypatch,
    ):
        from istota.feeds.providers import arena as arena_provider

        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feed_id = feeds_db.upsert_feed(
                conn, url="arena:chan", title=None, site_url=None,
                source_type="arena", category_id=None, poll_interval_minutes=60,
            )
            conn.execute(
                "UPDATE feeds SET last_items_seen_at = ? WHERE id = ?",
                ("2026-08-01T00:00:00+00:00", feed_id),
            )
            conn.commit()

        def _boom(ident, **kw):
            raise ValueError("arena data missing or not a list")

        monkeypatch.setattr(arena_provider, "fetch", _boom)
        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
        assert outcomes[0][1].error is not None
        assert feed.last_items_seen_at == "2026-08-01T00:00:00+00:00"
        assert feed.poll_claimed_until is None

    def test_a_successful_poll_clears_the_claim(self, tmp_path):
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_stub_get_factory(
                    _StubResponse(status_code=200, content=SAMPLE_RSS)
                ),
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            feed = feeds_db.list_feeds(conn)[0]
        assert feed.poll_claimed_until is None


class TestPollClaimsInTheBatch:
    def test_a_claimed_feed_is_not_fetched(self, tmp_path):
        path, feed_id = _seed_rss_feed(tmp_path)
        now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        calls: list[str] = []

        def _get(url, **kwargs):
            calls.append(url)
            return _StubResponse(status_code=200, content=SAMPLE_RSS)

        with feeds_db.connect(path) as claimer:
            feeds_db.claim_feed_for_poll(claimer, feed_id, now=now)

        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=_get, now=now + timedelta(seconds=5),
            )
            entries = feeds_db.list_entries(conn)
        assert calls == []
        assert outcomes == []
        assert entries == []

    def test_a_poll_claims_the_feed_before_fetching_it(self, tmp_path):
        """The claim is committed before the network call, not after it.

        A second process reading the table mid-fetch is exactly the race this
        exists for, so the assertion is made from inside the stub.
        """
        path, feed_id = _seed_rss_feed(tmp_path)
        observed: list[str | None] = []

        def _get(url, **kwargs):
            with feeds_db.connect(path) as other:
                row = other.execute(
                    "SELECT poll_claimed_until FROM feeds WHERE id = ?", (feed_id,),
                ).fetchone()
            observed.append(row["poll_claimed_until"])
            return _StubResponse(status_code=200, content=SAMPLE_RSS)

        with feeds_db.connect(path) as conn:
            poll_due_feeds(
                conn, http_get=_get,
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
        assert observed and observed[0] is not None

    def test_a_claim_taken_after_the_due_list_still_skips_the_feed(
        self, tmp_path, monkeypatch,
    ):
        """The interval the in-loop claim exists for, and nothing else covers.

        The test above claims the feed before the run starts, so
        ``feeds_due_for_poll``'s own filter is what stops it and the
        ``claim_feed_for_poll`` refusal in the loop could be deleted with the
        suite still green. Here a rival takes the claim *after* the due SELECT
        returned the feed — the race between that SELECT and the request, which
        is the whole reason the second check is there.
        """
        path, feed_id = _seed_rss_feed(tmp_path)
        calls: list[str] = []

        def _get(url, **kwargs):
            calls.append(url)
            return _StubResponse(status_code=200, content=SAMPLE_RSS)

        real_due = feeds_db.feeds_due_for_poll

        def _due_then_stolen(conn, now=None):
            feeds = real_due(conn, now=now)
            with feeds_db.connect(path) as rival:
                feeds_db.claim_feed_for_poll(rival, feed_id, now=now)
            return feeds

        monkeypatch.setattr(feeds_db, "feeds_due_for_poll", _due_then_stolen)

        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=_get,
                now=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            )
            entries = feeds_db.list_entries(conn)
            feed = feeds_db.list_feeds(conn)[0]
        assert calls == []
        assert outcomes == []
        assert entries == []
        # The rival's lease is intact — the skip released nothing it did not
        # take, which is what makes it safe to run two polls at once.
        assert feed.poll_claimed_until is not None
        assert feed.last_fetched_at is None

    def test_an_expired_claim_does_not_block_the_next_run(self, tmp_path):
        path, feed_id = _seed_rss_feed(tmp_path)
        now = datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc)
        with feeds_db.connect(path) as claimer:
            feeds_db.claim_feed_for_poll(claimer, feed_id, now=now)
        resp = _StubResponse(status_code=200, content=SAMPLE_RSS)
        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=_stub_get_factory(resp),
                now=now + timedelta(seconds=POLL_CLAIM_SECONDS + 1),
            )
        assert len(outcomes) == 1


class TestConditionalValidators:
    """An ETag off a document that is not a feed must not be stored.

    A liveness rule rather than a retention one, and it is scoped as narrowly
    as the marker rule beside it: nothing here judges whether a response was
    complete. A 200 that yielded no items *and* that the parser did not
    recognise as a feed at all is the case — an HTML error page — and storing
    its validator answers every later request with a 304, so the feed stops
    updating with `last_error` clear and nothing saying why.
    """

    def test_an_html_error_page_stores_no_validators(self):
        resp = _StubResponse(
            status_code=200, content=HTML_ERROR_PAGE,
            headers={"ETag": '"error-page"',
                     "Last-Modified": "Thu, 01 May 2026 12:00:00 GMT"},
        )
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.items == []
        assert result.etag is None
        assert result.last_modified is None

    def test_a_genuinely_empty_feed_keeps_its_conditional_get(self):
        """The control, and the reason the guard is not "no items".

        An empty feed is a feed. Refusing its validator would cost it a full
        body fetch on every poll, for ever, to no purpose.
        """
        resp = _StubResponse(
            status_code=200, content=EMPTY_RSS,
            headers={"ETag": '"empty-but-real"',
                     "Last-Modified": "Thu, 01 May 2026 12:00:00 GMT"},
        )
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.items == []
        assert result.etag == '"empty-but-real"'
        assert result.last_modified == "Thu, 01 May 2026 12:00:00 GMT"

    def test_an_ordinary_response_stores_its_validators(self):
        resp = _StubResponse(
            status_code=200, content=SAMPLE_RSS,
            headers={"ETag": '"good"'},
        )
        result = poll_feed(_rss_feed(), http_get=_stub_get_factory(resp))
        assert result.etag == '"good"'


class TestPollDueFeedsClock:
    def test_a_naive_clock_is_refused(self, tmp_path):
        """A naive stamp sorts below every `+00:00` one in the same column, so
        a poll would write entries whose observation reads as older than the
        marker written in the same transaction."""
        path, _ = _seed_rss_feed(tmp_path)
        with feeds_db.connect(path) as conn:
            with pytest.raises(ValueError):
                poll_due_feeds(
                    conn,
                    http_get=_stub_get_factory(
                        _StubResponse(status_code=200, content=SAMPLE_RSS)
                    ),
                    now=datetime(2026, 9, 1, 12, 0),
                )
            assert feeds_db.list_entries(conn) == []


class TestAdmission:
    """``plan_admission`` caps one response at the same budget the count pass
    enforces, so a response larger than the maximum has no tail to churn."""

    def _feed(self, tmp_path):
        path, feed_id = _seed_rss_feed(tmp_path, url="arena:chan")
        with feeds_db.connect(path) as conn:
            conn.execute(
                "UPDATE feeds SET source_type = 'arena' WHERE id = ?", (feed_id,),
            )
            conn.commit()
        return path, feed_id

    def _poll_with(self, path, guids, *, when, monkeypatch):
        from istota.feeds.models import FetchedItem
        from istota.feeds.providers import arena as arena_provider

        monkeypatch.setattr(
            arena_provider, "fetch",
            lambda ident, **kw: [FetchedItem(guid=g, title=g) for g in guids],
        )
        _make_due(path)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, now=when)

    def test_a_response_larger_than_the_maximum_admits_only_the_budget(
        self, tmp_path, monkeypatch,
    ):
        path, _ = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 5)
            conn.commit()
        self._poll_with(
            path, [f"b{i:02d}" for i in range(12)],
            when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            guids = [
                r["guid"]
                for r in conn.execute("SELECT guid FROM feed_entries ORDER BY guid")
            ]
        # Source order, so the first five blocks of the page.
        assert guids == ["b00", "b01", "b02", "b03", "b04"]

    def test_repeating_that_response_inserts_nothing_and_resurrects_nothing(
        self, tmp_path, monkeypatch,
    ):
        path, _ = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 5)
            conn.commit()
        page = [f"b{i:02d}" for i in range(12)]
        self._poll_with(
            path, page, when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            conn.execute("UPDATE feed_entries SET status = 'read'")
            conn.commit()
        self._poll_with(
            path, page, when=datetime(2026, 9, 2, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            rows = conn.execute(
                "SELECT guid, status FROM feed_entries ORDER BY guid"
            ).fetchall()
        assert [r["guid"] for r in rows] == ["b00", "b01", "b02", "b03", "b04"]
        assert {r["status"] for r in rows} == {"read"}

    def _star(self, path, feed_id, guid):
        with feeds_db.connect(path) as conn:
            conn.execute(
                "INSERT INTO feed_entries(feed_id, guid, title, fetched_at, "
                "last_seen_at, status, starred) "
                "VALUES (?, ?, ?, ?, ?, 'read', 1)",
                (feed_id, guid, guid, "2026-08-01T00:00:00+00:00",
                 "2026-08-01T00:00:00+00:00"),
            )
            conn.commit()

    def test_a_returned_star_is_always_admitted_and_the_budget_is_floored(
        self, tmp_path, monkeypatch,
    ):
        """At or below ``MIN_ENTRIES_PER_FEED`` the floor *is* the maximum.

        So a star takes nothing off the budget and the feed goes over the
        maximum by its stars instead — which is where stars already sat by
        design, and is what stops a feed whose stars fill its maximum from
        going permanently inert.
        """
        path, feed_id = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 3)
            conn.commit()
        self._star(path, feed_id, "b09")
        self._poll_with(
            path, [f"b{i:02d}" for i in range(12)],
            when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            rows = conn.execute(
                "SELECT guid, last_seen_at FROM feed_entries ORDER BY guid"
            ).fetchall()
            feed = feeds_db.list_feeds(conn)[0]
        # The star is refreshed whatever its position in the page, and the
        # unstarred budget is the floored 3 rather than 3 - 1.
        assert [r["guid"] for r in rows] == ["b00", "b01", "b02", "b09"]
        assert {r["last_seen_at"] for r in rows} == {feed.last_items_seen_at}

    def test_stars_consume_the_total_above_the_floor(
        self, tmp_path, monkeypatch,
    ):
        """Where the maximum is above the floor, stars do come off it."""
        cap = MIN_ENTRIES_PER_FEED + 5
        path, feed_id = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, cap)
            conn.commit()
        for guid in ("b57", "b58", "b59"):
            self._star(path, feed_id, guid)
        self._poll_with(
            path, [f"b{i:02d}" for i in range(60)],
            when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            guids = [
                r["guid"]
                for r in conn.execute("SELECT guid FROM feed_entries ORDER BY guid")
            ]
        # 55 - 3 stars = 52 unstarred items in source order, plus the three
        # stars the page returned.
        assert guids == [f"b{i:02d}" for i in range(52)] + ["b57", "b58", "b59"]

    def test_a_feed_whose_stars_fill_its_maximum_still_admits_the_floor(
        self, tmp_path, monkeypatch,
    ):
        """Otherwise the budget is zero for good and the feed stores nothing.

        Nothing surfaces that state, so the feed looks like a source that has
        stopped publishing rather than a setting that has stopped working.
        """
        path, feed_id = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 3)
            conn.commit()
        for i in range(4):
            self._star(path, feed_id, f"kept{i}")
        self._poll_with(
            path, [f"b{i:02d}" for i in range(12)],
            when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            guids = [
                r["guid"]
                for r in conn.execute(
                    "SELECT guid FROM feed_entries WHERE starred = 0 ORDER BY guid"
                )
            ]
        assert guids == ["b00", "b01", "b02"]

    def test_a_maximum_of_zero_admits_every_identifiable_item(
        self, tmp_path, monkeypatch,
    ):
        path, _ = self._feed(tmp_path)
        with feeds_db.connect(path) as conn:
            feeds_db.set_max_entries_per_feed(conn, 0)
            conn.commit()
        self._poll_with(
            path, [f"b{i:02d}" for i in range(12)],
            when=datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
            monkeypatch=monkeypatch,
        )
        with feeds_db.connect(path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) c FROM feed_entries"
            ).fetchone()["c"]
        assert count == 12

    def test_plan_admission_drops_unidentifiable_and_duplicate_items(
        self, tmp_path,
    ):
        from istota.feeds import retention
        from istota.feeds.models import FetchedItem

        path, feed_id = self._feed(tmp_path)
        items = [
            FetchedItem(guid=""),
            FetchedItem(guid="a"),
            FetchedItem(guid="a", title="second copy"),
            FetchedItem(guid="b"),
        ]
        with feeds_db.connect(path) as conn:
            admitted = retention.plan_admission(
                conn, feed_id, items, max_entries_per_feed=10,
            )
        assert [i.guid for i in admitted] == ["a", "b"]
        # The first occurrence wins: a later copy is the same entry, and
        # taking it would make the window depend on write order.
        assert admitted[0].title is None


# ---------------------------------------------------------------------------
# Link schemes (ISSUE-774): only http(s) reaches storage
# ---------------------------------------------------------------------------


UNSAFE_URLS = [
    "javascript:alert(document.cookie)",
    "JaVaScRiPt:alert(1)",
    "  javascript:alert(1)",
    "java\tscript:alert(1)",
    "\x01javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "vbscript:msgbox(1)",
    "https:no-host",
]


class TestSafeHttpUrl:
    @pytest.mark.parametrize("url", UNSAFE_URLS)
    def test_refuses_anything_but_http_with_a_host(self, url):
        from istota.feeds.models import safe_http_url
        assert safe_http_url(url) is None

    @pytest.mark.parametrize("url,expected", [
        ("https://example.com/post/1", "https://example.com/post/1"),
        ("HTTP://example.com/a", "HTTP://example.com/a"),
        ("  https://example.com/a  ", "https://example.com/a"),
    ])
    def test_keeps_http_and_https(self, url, expected):
        from istota.feeds.models import safe_http_url
        assert safe_http_url(url) == expected

    def test_empty_and_none_are_none(self):
        from istota.feeds.models import safe_http_url
        assert safe_http_url(None) is None
        assert safe_http_url("") is None


SCRIPT_LINK_RSS = b"""<?xml version="1.0"?>
<rss version="2.0">
<channel>
<title>Hostile</title>
<link>JaVaScRiPt:alert(1)</link>
<item>
  <title>Click me</title>
  <link> javascript:alert(document.cookie)</link>
  <guid>evil-1</guid>
  <description>&lt;p&gt;body&lt;/p&gt;</description>
</item>
</channel>
</rss>
"""


class TestUnsafeLinksAreNotStored:
    def _db(self, tmp_path, url, source_type):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url=url, title=None, site_url=None,
                source_type=source_type, category_id=None,
                poll_interval_minutes=30,
            )
            conn.commit()
        return path

    def test_an_rss_entry_link_and_the_feed_link_are_dropped(self, tmp_path):
        path = self._db(tmp_path, "https://example.com/feed.xml", "rss")
        resp = _StubResponse(status_code=200, content=SCRIPT_LINK_RSS)
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp), now=now)
            entries = feeds_db.list_entries(conn)
            feed = feeds_db.list_feeds(conn)[0]
        assert [e.guid for e in entries] == ["evil-1"]
        assert entries[0].url is None
        assert feed.site_url is None

    @pytest.mark.parametrize("field", ["url", "file_url", "embed_url", "media_url"])
    @pytest.mark.parametrize("bad", UNSAFE_URLS)
    def test_a_provider_entry_url_is_dropped(self, tmp_path, monkeypatch, field, bad):
        from istota.feeds.models import FetchedItem
        from istota.feeds.providers import arena as arena_provider

        path = self._db(tmp_path, "arena:c", "arena")
        item = FetchedItem(guid="1", title="Block", url="https://www.are.na/block/1")
        setattr(item, field, bad)
        monkeypatch.setattr(arena_provider, "fetch", lambda ident, **kw: [item])
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn)
            entry = feeds_db.list_entries(conn)[0]
        assert getattr(entry, field) is None

    def test_a_provider_image_url_is_dropped(self, tmp_path, monkeypatch):
        from istota.feeds.models import FetchedItem
        from istota.feeds.providers import arena as arena_provider

        path = self._db(tmp_path, "arena:c", "arena")
        item = FetchedItem(
            guid="1", title="Block", url="https://www.are.na/block/1",
            image_urls=["javascript:alert(1)", "https://cdn.example.com/a.jpg"],
        )
        monkeypatch.setattr(arena_provider, "fetch", lambda ident, **kw: [item])
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn)
            entry = feeds_db.list_entries(conn)[0]
        assert entry.image_urls == ["https://cdn.example.com/a.jpg"]

    def test_upsert_feed_drops_an_unsafe_site_url(self, tmp_path):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.com/feed.xml", title=None,
                site_url="javascript:alert(1)", source_type="rss",
                category_id=None, poll_interval_minutes=30,
            )
            conn.commit()
            assert feeds_db.list_feeds(conn)[0].site_url is None


def _rss_with_body(body: str) -> bytes:
    from xml.sax.saxutils import escape

    return (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>'
        "<link>https://example.com</link><item><title>Post</title>"
        "<link>https://example.com/p</link><guid>p-1</guid>"
        f"<description>{escape(body)}</description>"
        "</item></channel></rss>"
    ).encode()


class TestLeadImageSchemes:
    """ISSUE-774 follow-up. The lead body image is hoisted out of the body
    into the hero, so one the scheme check would refuse must not be hoisted,
    or it ends up in neither place."""

    def _poll(self, tmp_path, body):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url="https://example.com/feed.xml", title=None,
                site_url=None, source_type="rss", category_id=None,
                poll_interval_minutes=30,
            )
            conn.commit()
        resp = _StubResponse(status_code=200, content=_rss_with_body(body))
        now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=_stub_get_factory(resp), now=now)
            return feeds_db.list_entries(conn)[0]

    def test_a_protocol_relative_lead_image_becomes_an_https_hero(self, tmp_path):
        entry = self._poll(
            tmp_path,
            '<p>Intro</p><img src="//cdn.example.com/a.jpg"><p>Body</p>',
        )
        assert entry.image_urls == ["https://cdn.example.com/a.jpg"]
        assert "<img" not in (entry.content_html or "")

    def test_an_extensionless_protocol_relative_lead_image_leaves_the_body(self, tmp_path):
        entry = self._poll(
            tmp_path,
            '<p>Intro</p><img src="//images.example.com/photo-123?w=800">'
            '<p>Mid</p><img src="https://other.example.com/b.jpg"><p>Body</p>',
        )
        assert entry.image_urls == ["https://images.example.com/photo-123?w=800"]
        assert "photo-123" not in (entry.content_html or "")
        assert "other.example.com/b.jpg" in (entry.content_html or "")

    def test_a_data_lead_image_stays_in_the_body(self, tmp_path):
        entry = self._poll(
            tmp_path,
            '<p>Intro</p><img src="data:image/png;base64,iVBORw0KGgo="><p>Body</p>',
        )
        assert entry.image_urls == []
        assert 'src="data:image/png;base64,iVBORw0KGgo="' in (entry.content_html or "")


# ---------------------------------------------------------------------------
# The default RSS fetch goes through the guard (#838)
# ---------------------------------------------------------------------------


@pytest.fixture
def feed_server():
    s = FeedServer()
    yield s
    s.close()


def _feed_at(url: str) -> FeedRecord:
    feed = _rss_feed()
    feed.url = url
    return feed


class TestTheRssFetchIsGuarded:
    def test_a_feed_on_a_private_address_is_refused_before_any_request(self, feed_server):
        feed_server.routes["/feed.xml"] = (200, {}, SAMPLE_RSS)
        result = poll_feed(_feed_at(feed_server.url("/feed.xml")))
        assert result.items == []
        assert result.error == "The feed's address is not an http or https URL on a public host."
        assert feed_server.received == []

    def test_a_feed_on_a_listed_private_host_is_fetched(self, feed_server):
        feed_server.routes["/feed.xml"] = (200, {"ETag": '"v1"'}, SAMPLE_RSS)
        result = poll_feed(
            _feed_at(feed_server.url("/feed.xml")), private_hosts=["localhost"],
        )
        assert result.error is None
        assert [item.guid for item in result.items] == ["hello-1"]
        assert result.etag == '"v1"'

    def test_credentials_in_the_url_are_sent_as_basic_auth(self, feed_server):
        import base64

        feed_server.routes["/feed.xml"] = (200, {}, SAMPLE_RSS)
        url = feed_server.url("/feed.xml").replace("http://", "http://reader:p%40ss@")
        result = poll_feed(_feed_at(url), private_hosts=["localhost"])
        assert result.error is None
        assert feed_server.authorization == [
            "Basic " + base64.b64encode(b"reader:p@ss").decode(),
        ]

    def test_a_scheme_other_than_http_gets_the_same_plain_refusal(self):
        result = poll_feed(_feed_at("ftp://feeds.example.org/rss.xml"))
        assert result.error == "The feed's address is not an http or https URL on a public host."

    def test_a_redirect_to_another_private_host_is_refused_at_the_hop(self, feed_server):
        feed_server.routes["/feed.xml"] = (
            302, {"Location": feed_server.url("/moved.xml", host="127.0.0.1")}, b"",
        )
        feed_server.routes["/moved.xml"] = (200, {}, SAMPLE_RSS)
        result = poll_feed(
            _feed_at(feed_server.url("/feed.xml")),
            private_hosts=["localhost", "127.0.0.1"],
        )
        assert result.error == "The feed's address is not an http or https URL on a public host."
        assert feed_server.received == ["/feed.xml"]

    def test_poll_due_feeds_hands_the_listed_hosts_to_each_fetch(self, tmp_path, feed_server):
        feed_server.routes["/feed.xml"] = (200, {}, SAMPLE_RSS)
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            feeds_db.upsert_feed(
                conn, url=feed_server.url("/feed.xml"), title=None, site_url=None,
                source_type="rss", category_id=None, poll_interval_minutes=30,
            )
            conn.commit()
            outcomes = poll_due_feeds(
                conn, now=datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc),
                private_hosts=["localhost"],
            )
        assert [new for _, _, new in outcomes] == [1]


# ---------------------------------------------------------------------------
# A run that cannot reach the network ends rather than trying every feed
# (#971)
# ---------------------------------------------------------------------------


class TestUnreachableHosts:
    """On a new install the first poll fetches the bundled default feeds; with
    no network each fetch waited out its own timeout, one after another, and
    the run held the user's only background slot for minutes."""

    NOW = datetime(2026, 11, 14, 12, 0, tzinfo=timezone.utc)

    def _db(self, tmp_path, urls):
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            for url in urls:
                source_type = "arena" if url.startswith("arena:") else "rss"
                feeds_db.upsert_feed(
                    conn, url=url, title=None, site_url=None,
                    source_type=source_type, category_id=None,
                    poll_interval_minutes=30,
                )
            conn.commit()
        return path

    def _poll(self, path, *, dead, monkeypatch, **kwargs):
        """Poll with every URL in ``dead`` unreachable; return the URLs fetched."""
        import httpx

        from istota.feeds.providers import arena as arena_provider
        from istota.sandbox import guarded_http

        fetched: list[str] = []

        def http_get(url, *, headers):
            fetched.append(url)
            if url in dead:
                raise guarded_http.GuardRefused("timeout")
            return _StubResponse(content=SAMPLE_RSS)

        def arena_fetch(ident, **kw):
            fetched.append(f"arena:{ident}")
            if f"arena:{ident}" in dead:
                raise httpx.ConnectTimeout("timed out")
            return []

        monkeypatch.setattr(arena_provider, "fetch", arena_fetch)
        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, http_get=http_get, now=self.NOW, sleep=lambda s: None,
                **kwargs,
            )
        return fetched, outcomes

    def _untouched_and_due(self, path, url):
        with feeds_db.connect(path) as conn:
            feed = feeds_db.get_feed_by_url(conn, url)
            due = {f.url for f in feeds_db.feeds_due_for_poll(conn, now=self.NOW)}
        return feed.error_count == 0 and feed.last_error is None and url in due

    def test_a_run_that_reaches_nothing_stops_after_two_hosts(self, tmp_path, monkeypatch):
        urls = [f"https://h{i}.example.org/feed.xml" for i in range(5)]
        path = self._db(tmp_path, urls)

        fetched, outcomes = self._poll(path, dead=set(urls), monkeypatch=monkeypatch)

        assert fetched == urls[:2]
        assert [r.error for _, r, _ in outcomes] == [
            "The feed took too long to answer.",
        ] * 2
        for url in urls[2:]:
            assert self._untouched_and_due(path, url)

    def test_once_a_host_answers_dead_hosts_do_not_stop_the_run(
        self, tmp_path, monkeypatch,
    ):
        urls = [f"https://h{i}.example.org/feed.xml" for i in range(4)]
        path = self._db(tmp_path, urls)

        fetched, _ = self._poll(path, dead=set(urls[1:]), monkeypatch=monkeypatch)

        assert fetched == urls

    def test_the_other_feeds_on_an_unreachable_host_wait_for_the_next_run(
        self, tmp_path, monkeypatch,
    ):
        # Three Are.na channels are one host. Down, it costs the run one fetch,
        # not three, and counts as one host towards the stop.
        urls = ["arena:a", "arena:b", "arena:c", "https://up.example.org/feed.xml"]
        path = self._db(tmp_path, urls)

        fetched, _ = self._poll(
            path, dead={"arena:a", "arena:b", "arena:c"}, monkeypatch=monkeypatch,
        )

        assert fetched == ["arena:a", "https://up.example.org/feed.xml"]
        # Not failed, and moved back to just ahead of the fetched one
        # (ISSUE-1086): left due, they head the next run's list ahead of every
        # healthy feed; ahead of it, so another feed probes the host next.
        with feeds_db.connect(path) as conn:
            fetched_one = feeds_db.get_feed_by_url(conn, "arena:a")
            due = {f.url for f in feeds_db.feeds_due_for_poll(conn, now=self.NOW)}
            for url in ("arena:b", "arena:c"):
                sibling = feeds_db.get_feed_by_url(conn, url)
                assert sibling.error_count == 0 and sibling.last_error is None
                gap = (datetime.fromisoformat(fetched_one.next_poll_at)
                       - datetime.fromisoformat(sibling.next_poll_at))
                assert gap == timedelta(seconds=1)
                assert url not in due

    def test_two_dead_hosts_with_siblings_cost_a_healthy_feed_one_tick(
        self, tmp_path,
    ):
        """ISSUE-1086: each dead host led the due list once per feed it
        carried, so the healthy feed waited one tick per sibling."""
        from istota.sandbox import guarded_http

        dead = [f"https://a.example.org/{i}.xml" for i in range(4)] + [
            f"https://b.example.org/{i}.xml" for i in range(4)
        ]
        healthy = "https://up.example.com/feed.xml"
        path = self._db(tmp_path, dead + [healthy])
        fetched_by_run: list[list[str]] = []

        def http_get(url, *, headers):
            fetched_by_run[-1].append(url)
            if url in dead:
                raise guarded_http.GuardRefused("timeout")
            return _StubResponse(content=SAMPLE_RSS)

        for tick in range(4):
            fetched_by_run.append([])
            with feeds_db.connect(path) as conn:
                poll_due_feeds(
                    conn, http_get=http_get,
                    now=self.NOW + timedelta(minutes=5 * tick), sleep=lambda s: None,
                )

        first_reached = next(i for i, run in enumerate(fetched_by_run) if healthy in run)
        assert first_reached == 1, [len(r) for r in fetched_by_run]

    def test_one_feed_timing_out_on_a_live_host_does_not_hold_its_siblings(
        self, tmp_path,
    ):
        """Review of ISSUE-1086: deferred to the failing feed's own time, the
        siblings tied with it, it won the tie on id and failed again, and they
        followed it into its backoff for good, never fetched."""
        from istota.sandbox import guarded_http

        slow = "https://same.example.org/slow.xml"
        siblings = ["https://same.example.org/b.xml", "https://same.example.org/c.xml"]
        path = self._db(tmp_path, [slow, *siblings])
        fetched: list[str] = []

        def http_get(url, *, headers):
            fetched.append(url)
            if url == slow:
                raise guarded_http.GuardRefused("timeout")
            return _StubResponse(content=SAMPLE_RSS)

        for tick in range(48):  # four hours
            with feeds_db.connect(path) as conn:
                poll_due_feeds(
                    conn, http_get=http_get,
                    now=self.NOW + timedelta(minutes=5 * tick), sleep=lambda s: None,
                )

        for url in siblings:
            assert url in fetched, fetched

    def test_siblings_past_the_run_limit_are_deferred_too(self, tmp_path, monkeypatch):
        urls = [f"https://a.example.org/{i}.xml" for i in range(4)]
        path = self._db(tmp_path, urls)

        self._poll(path, dead=set(urls), monkeypatch=monkeypatch, limit=1)

        with feeds_db.connect(path) as conn:
            due = {f.url for f in feeds_db.feeds_due_for_poll(conn, now=self.NOW)}
        assert due == set()

    def test_an_answer_that_is_an_error_still_counts_as_reached(self, tmp_path):
        from istota.sandbox import guarded_http

        urls = [f"https://h{i}.example.org/feed.xml" for i in range(4)]
        path = self._db(tmp_path, urls)
        fetched: list[str] = []

        def http_get(url, *, headers):
            fetched.append(url)
            if url == urls[0]:
                return _StubResponse(status_code=503)
            raise guarded_http.GuardRefused("connection_failed")

        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=http_get, now=self.NOW)

        assert fetched == urls

    def test_an_error_raised_before_any_request_is_not_an_answer(
        self, tmp_path, monkeypatch,
    ):
        # A Tumblr feed with no API key fails before it sends anything, so it
        # says nothing about the network and must not switch the stop off.
        monkeypatch.delenv("TUMBLR_API_KEY", raising=False)
        urls = [f"https://h{i}.example.org/feed.xml" for i in range(3)]
        path = tmp_path / "feeds.db"
        feeds_db.init_db(path)
        with feeds_db.connect(path) as conn:
            for url, source_type in [("tumblr:foo", "tumblr")] + [(u, "rss") for u in urls]:
                feeds_db.upsert_feed(
                    conn, url=url, title=None, site_url=None,
                    source_type=source_type, category_id=None,
                    poll_interval_minutes=30,
                )
            conn.commit()

        fetched, outcomes = self._poll(path, dead=set(urls), monkeypatch=monkeypatch)

        assert outcomes[0][1].error == "TUMBLR_API_KEY not set"
        assert fetched == urls[:2]
        assert self._untouched_and_due(path, urls[2])

    def test_a_run_starts_no_fetch_past_its_time_budget(self, tmp_path, monkeypatch):
        from istota.feeds import poller

        urls = [f"https://h{i}.example.org/feed.xml" for i in range(4)]
        path = self._db(tmp_path, urls)
        clock = [1000.0]
        monotonic_spy(monkeypatch, poller, lambda: clock[0])
        fetched: list[str] = []

        def slow_get(url, *, headers):
            fetched.append(url)
            clock[0] += 100
            return _StubResponse(content=SAMPLE_RSS)

        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=slow_get, now=self.NOW, max_run_seconds=150)

        assert fetched == urls[:2]
        for url in urls[2:]:
            assert self._untouched_and_due(path, url)

    def test_refused_connections_through_the_real_fetch_stop_the_run(self, tmp_path):
        # The guarded fetch itself, against a port nothing listens on: two
        # hosts refuse, and the feed on a third host is not tried. A socket
        # held bound without `listen()` is not used instead: on macOS the
        # connects to it were not refused, and the test took 15 s.
        import socket

        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        urls = [
            f"http://localhost:{port}/a.xml",
            f"http://127.0.0.1:{port}/b.xml",
            "http://feeds.invalid/c.xml",
        ]
        path = self._db(tmp_path, urls)

        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(
                conn, now=self.NOW, private_hosts=["localhost", "127.0.0.1"],
            )

        assert [feed.url for feed, _, _ in outcomes] == urls[:2]
        assert all(r.error for _, r, _ in outcomes)
        assert self._untouched_and_due(path, urls[2])


class TestTheVpnIsDown:
    """A dead tunnel fails the feeds of its own hosts and stops nothing else."""

    NOW = TestUnreachableHosts.NOW
    _db = TestUnreachableHosts._db

    def _poll(self, path, *, listed, fail="vpn_unavailable"):
        from istota.sandbox import guarded_http

        fetched: list[str] = []

        def http_get(url, *, headers):
            fetched.append(url)
            if url in listed:
                raise guarded_http.GuardRefused(fail)
            return _StubResponse(content=SAMPLE_RSS)

        with feeds_db.connect(path) as conn:
            outcomes = poll_due_feeds(conn, http_get=http_get, now=self.NOW, sleep=lambda s: None)
        return fetched, outcomes

    @pytest.mark.parametrize("fail, says", [
        ("vpn_unavailable", "Could not read the feed through the VPN."),
        ("vpn_no_ipv4", "The feed's host has no IPv4 address, and the VPN carries IPv4 only."),
    ])
    def test_more_listed_hosts_than_the_stop_limit_do_not_stop_the_direct_feeds(
        self, tmp_path, fail, says,
    ):
        listed = [f"https://h{i}.listed.example/feed.xml" for i in range(4)]
        direct = [f"https://d{i}.example.org/feed.xml" for i in range(2)]
        path = self._db(tmp_path, listed + direct)
        fetched, outcomes = self._poll(path, listed=listed, fail=fail)
        assert fetched == listed + direct
        assert [r.error for _, r, _ in outcomes] == [says] * 4 + [None] * 2

    def test_a_hosts_other_feeds_wait_and_move_back(self, tmp_path):
        listed = [f"https://www.listed.example/{i}.xml" for i in range(3)]
        direct = "https://d.example.org/feed.xml"
        path = self._db(tmp_path, [*listed, direct])
        fetched, _ = self._poll(path, listed=listed)
        assert fetched == [listed[0], direct]
        with feeds_db.connect(path) as conn:
            due = {f.url for f in feeds_db.feeds_due_for_poll(conn, now=self.NOW)}
            sibling = feeds_db.get_feed_by_url(conn, listed[1])
        assert sibling.error_count == 0 and listed[1] not in due

    def test_a_dead_network_still_stops_the_run(self, tmp_path):
        """The failure of a listed host is no answer either."""
        from istota.sandbox import guarded_http

        urls = ["https://www.listed.example/f.xml"] + [f"https://d{i}.example.org/f.xml" for i in range(4)]
        path = self._db(tmp_path, urls)
        fetched = []

        def http_get(url, *, headers):
            fetched.append(url)
            raise guarded_http.GuardRefused("vpn_unavailable" if "listed" in url else "timeout")

        with feeds_db.connect(path) as conn:
            poll_due_feeds(conn, http_get=http_get, now=self.NOW, sleep=lambda s: None)
        assert fetched == urls[:3]
