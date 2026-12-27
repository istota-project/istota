"""The store behind ``gmail:<label>`` sources: ``feeds/sources.py``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.models import POLL_CLAIM_SECONDS, EntryRecord

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
LEDGER = "list:weekly-ledger.example.com"
HARBOUR = "from:harbour@example.com"


@pytest.fixture
def path(tmp_path):
    db_path = tmp_path / "feeds.db"
    feeds_db.init_db(db_path)
    return db_path


@pytest.fixture
def conn(path):
    with feeds_db.connect(path) as c:
        yield c


def _add(conn, label="Newsletters", **over):
    return sources.add_source(conn, f"gmail:{label}", **over)


def _route(conn, source_id, identity=LEDGER, title="The Weekly Ledger",
           subject="Issue 12", text="Good morning.", now=NOW):
    return sources.route_identity(
        conn, source_id, identity=identity, title=title,
        subject=subject, text=text, now=now,
    )


def _feed(conn, feed_id):
    return next((f for f in feeds_db.list_feeds(conn) if f.id == feed_id), None)


def _newsletters(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM feed_newsletters ORDER BY id")]


def _store_entry(conn, feed_id, guid="gmail:m1"):
    feeds_db.insert_entries(conn, feed_id, [EntryRecord(
        id=0, feed_id=feed_id, guid=guid, title="Issue 12", url=None, author=None,
        content_html="<p>x</p>", content_text="x",
        image_urls=["https://img.example.com/a.jpg"],
        published_at="2026-02-28T08:00:00+00:00", fetched_at="2026-03-01T12:00:00+00:00",
    )])


def _split_row(conn, source_id, match_text, title):
    """A second row for LEDGER, told apart by ``match_text``."""
    feed_id = _route(conn, source_id, identity=f"list:{title}", title=title)
    conn.execute(
        "UPDATE feed_newsletters SET identity = ?, match_text = ? WHERE feed_id = ?",
        (LEDGER, match_text, feed_id),
    )
    return feed_id


class TestAdd:
    def test_a_new_source_is_due_and_unresolved(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)

        assert source.url == "gmail:Newsletters"
        assert (source.provider, source.label_name) == ("gmail", "Newsletters")
        assert source.category_id == category
        assert source.poll_interval_minutes == 15
        assert source.skip_transactional is True
        assert source.label_id is None and source.history_id is None
        assert [s.id for s in sources.sources_due_for_poll(conn, NOW)] == [source.id]
        assert sources.get_source(conn, source.id) == source

    def test_the_settings_given_are_stored(self, conn):
        source = _add(
            conn, label_id="Label_7", poll_interval_minutes=60, skip_transactional=False,
        )
        assert source.label_id == "Label_7"
        assert source.poll_interval_minutes == 60
        assert source.skip_transactional is False

    def test_the_same_label_twice_is_refused_naming_the_first(self, conn):
        _add(conn, "News/Weekly")
        with pytest.raises(sources.SourceError, match='"News/Weekly"'):
            _add(conn, "News/Weekly")
        assert len(sources.list_sources(conn)) == 1

    def test_the_same_label_id_under_another_name_is_refused(self, conn):
        _add(conn, "Old name", label_id="Label_7")
        with pytest.raises(sources.SourceError, match='"Old name"'):
            _add(conn, "New name", label_id="Label_7")

    def test_two_unresolved_labels_do_not_clash(self, conn):
        _add(conn, "One")
        _add(conn, "Two")
        assert [s.label_name for s in sources.list_sources(conn)] == ["One", "Two"]

    @pytest.mark.parametrize("url", [
        "gmail:", "gmail:harbour@example.com", "gmail-newsletter:3",
        "https://example.com/feed.xml", "Newsletters",
    ])
    def test_a_url_that_names_no_label_is_refused(self, conn, url):
        with pytest.raises(ValueError):
            sources.add_source(conn, url)
        assert sources.list_sources(conn) == []

    def test_an_interval_under_five_minutes_is_refused(self, conn):
        with pytest.raises(sources.SourceError, match="5 minutes"):
            _add(conn, poll_interval_minutes=4)
        assert _add(conn, poll_interval_minutes=5).poll_interval_minutes == 5

    def test_nothing_is_committed(self, conn, path):
        _add(conn)
        with feeds_db.connect(path) as other:
            assert sources.list_sources(other) == []


class TestDueAndClaim:
    def test_a_later_poll_is_not_due(self, conn):
        source = _add(conn)
        conn.execute(
            "UPDATE feed_sources SET next_poll_at = ?",
            ((NOW + timedelta(minutes=1)).isoformat(),),
        )
        assert sources.sources_due_for_poll(conn, NOW) == []
        assert not sources.claim_source_for_poll(conn, source.id, now=NOW)
        later = NOW + timedelta(minutes=1)
        assert [s.id for s in sources.sources_due_for_poll(conn, later)] == [source.id]

    def test_never_polled_comes_first_then_the_oldest(self, conn):
        first, second, third = (_add(conn, name) for name in ("One", "Two", "Three"))
        for source, minutes in ((first, 1), (second, 9)):
            conn.execute(
                "UPDATE feed_sources SET next_poll_at = ? WHERE id = ?",
                ((NOW - timedelta(minutes=minutes)).isoformat(), source.id),
            )
        due = [s.id for s in sources.sources_due_for_poll(conn, NOW)]
        assert due == [third.id, second.id, first.id]

    def test_a_committed_claim_refuses_a_second_poll_until_it_expires(self, conn, path):
        source = _add(conn)
        assert sources.claim_source_for_poll(conn, source.id, now=NOW)
        conn.commit()
        with feeds_db.connect(path) as other:
            assert sources.sources_due_for_poll(other, NOW) == []
            assert not sources.claim_source_for_poll(other, source.id, now=NOW)
            expired = NOW + timedelta(seconds=POLL_CLAIM_SECONDS)
            assert sources.claim_source_for_poll(other, source.id, now=expired)

    def test_a_clock_in_another_zone_reads_the_same_claim(self, conn):
        source = _add(conn)
        eastward = NOW.astimezone(timezone(timedelta(hours=9)))
        assert sources.claim_source_for_poll(conn, source.id, now=eastward)
        assert sources.sources_due_for_poll(conn, NOW) == []

    def test_a_naive_clock_is_refused(self, conn):
        source = _add(conn)
        with pytest.raises(ValueError, match="timezone"):
            sources.claim_source_for_poll(conn, source.id, now=NOW.replace(tzinfo=None))


class TestNewsletterFeedsAreNotPolled:
    def test_only_the_ordinary_feed_is_due(self, conn):
        newsletter = _route(conn, _add(conn).id)
        assert not feeds_db.has_due_feeds(conn, NOW)
        assert feeds_db.feeds_due_for_poll(conn, NOW) == []

        rss = feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title=None, site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30,
        )
        assert [f.id for f in feeds_db.feeds_due_for_poll(conn, NOW)] == [rss]
        assert not feeds_db.claim_feed_for_poll(conn, newsletter, now=NOW)
        assert feeds_db.claim_feed_for_poll(conn, rss, now=NOW)

    def test_a_due_source_queues_no_poll_yet(self, conn):
        """Nothing polls a source until the scheduled run does."""
        _add(conn)
        assert not feeds_db.has_due_feeds(conn, NOW)


class TestRoute:
    def test_a_first_issue_makes_a_feed_in_the_sources_category(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)

        feed_id = _route(conn, source.id)

        feed = _feed(conn, feed_id)
        row = _newsletters(conn)[0]
        assert feed.url == f"gmail-newsletter:{row['id']}"
        assert feed.title == "The Weekly Ledger"
        assert (feed.source_type, feed.source_id) == ("gmail", source.id)
        assert feed.category_id == category
        assert (row["identity"], row["match_text"]) == (LEDGER, "")
        assert (row["title"], row["feed_id"]) == ("The Weekly Ledger", feed_id)

    def test_the_next_issue_goes_to_the_same_feed_and_keeps_its_title(self, conn):
        source = _add(conn)
        feed_id = _route(conn, source.id)
        assert _route(conn, source.id, title="Ledger, renamed") == feed_id
        assert _feed(conn, feed_id).title == "The Weekly Ledger"
        assert len(_newsletters(conn)) == 1

    def test_two_newsletters_get_two_feeds(self, conn):
        source = _add(conn)
        assert _route(conn, source.id) != _route(
            conn, source.id, identity=HARBOUR, title="Harbour Notes",
        )

    def test_one_newsletter_under_two_sources_gets_two_feeds(self, conn):
        first, second = _add(conn, "One"), _add(conn, "Two")
        assert _route(conn, first.id) != _route(conn, second.id)

    def test_a_blank_title_falls_back_to_the_identity(self, conn):
        feed_id = _route(conn, _add(conn).id, identity=HARBOUR, title="  ")
        assert _feed(conn, feed_id).title == "harbour@example.com"

    def test_match_text_is_looked_for_in_the_subject_and_the_text(self, conn):
        source = _add(conn)
        main = _route(conn, source.id)
        cinema = _split_row(conn, source.id, "Slow Cinema Letter", "Cinema")

        assert _route(conn, source.id, text="You get SLOW CINEMA letter weekly.") == cinema
        assert _route(conn, source.id, subject="slow cinema letter 4") == cinema
        assert _route(conn, source.id) == main

    def test_the_longest_match_text_wins(self, conn):
        source = _add(conn)
        _route(conn, source.id)
        short = _split_row(conn, source.id, "Cinema", "Short")
        long = _split_row(conn, source.id, "Cinema at night", "Long")
        assert _route(conn, source.id, text="Cinema at night, no. 3") == long
        assert _route(conn, source.id, text="Cinema by day") == short

    def test_a_removed_newsletter_is_dropped(self, conn):
        source = _add(conn)
        feed_id = _route(conn, source.id)
        conn.execute("UPDATE feed_newsletters SET removed_at = ?, feed_id = NULL", ("then",))
        feeds_db.delete_feed(conn, _feed(conn, feed_id).url)

        assert _route(conn, source.id) is None
        assert feeds_db.list_feeds(conn) == []
        assert _newsletters(conn)[0]["removed_at"] == "then"

    def test_a_removed_split_does_not_fall_through_to_the_other_feed(self, conn):
        source = _add(conn)
        _route(conn, source.id)
        _split_row(conn, source.id, "Cinema", "Cinema")
        conn.execute("UPDATE feed_newsletters SET removed_at = 'then' WHERE match_text = 'Cinema'")
        assert _route(conn, source.id, text="Cinema by day") is None

    def test_a_feed_deleted_elsewhere_stays_deleted(self, conn):
        source = _add(conn)
        feed_id = _route(conn, source.id)
        feeds_db.delete_feed(conn, _feed(conn, feed_id).url)
        assert _newsletters(conn)[0]["removed_at"] is None

        assert _route(conn, source.id) is None

        row = _newsletters(conn)[0]
        assert row["feed_id"] is None
        assert row["removed_at"] == NOW.isoformat()
        assert feeds_db.list_feeds(conn) == []

    def test_a_source_removed_meanwhile_is_an_error_and_makes_nothing(self, conn):
        source = _add(conn)
        sources.delete_source(conn, source.id)
        with pytest.raises(LookupError):
            _route(conn, source.id)
        assert feeds_db.list_feeds(conn) == []


class TestDelete:
    def test_everything_of_the_source_goes_and_nothing_else(self, conn):
        gone, kept = _add(conn, "One"), _add(conn, "Two")
        gone_feed, kept_feed = _route(conn, gone.id), _route(conn, kept.id)
        for feed_id in (gone_feed, kept_feed):
            _store_entry(conn, feed_id)
        for source in (gone, kept):
            conn.execute(
                "INSERT INTO feed_source_queue(source_id, message_id, queued_at) "
                "VALUES (?, 'm2', ?)", (source.id, NOW.isoformat()),
            )

        assert sources.delete_source(conn, gone.id)

        assert [s.id for s in sources.list_sources(conn)] == [kept.id]
        assert [f.id for f in feeds_db.list_feeds(conn)] == [kept_feed]
        assert [e.feed_id for e in feeds_db.list_entries(conn)] == [kept_feed]
        assert [n["source_id"] for n in _newsletters(conn)] == [kept.id]
        for table in ("entry_images", "feed_source_queue"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1
        assert not sources.delete_source(conn, gone.id)

    def test_deleting_its_category_leaves_the_source_uncategorised(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)
        feed_id = _route(conn, source.id)
        feeds_db.delete_category(conn, "newsletters")
        assert sources.get_source(conn, source.id).category_id is None
        assert _feed(conn, feed_id).category_id is None
