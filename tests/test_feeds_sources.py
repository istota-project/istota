"""The store behind ``gmail:<label>`` sources: ``feeds/sources.py``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.models import POLL_CLAIM_SECONDS, EntryRecord
from istota.feeds.search import search_entries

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


def _mail_feeds(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM mail_feeds ORDER BY id")]


def _nid(conn, feed_id):
    """The mail feed that made this feed."""
    return int(_feed(conn, feed_id).url.partition(":")[2])


def _listed(conn, mail_feed_id):
    return next(n for n in sources.list_mail_feeds(conn) if n.id == mail_feed_id)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.fixture
def two(conn):
    """The source, and the feeds of two mail feeds under it."""
    source = _add(conn)
    ledger = _route(conn, source.id)
    harbour = _route(conn, source.id, identity=HARBOUR, title="Harbour Notes")
    return source, ledger, harbour


def _store_entry(conn, feed_id, guid="gmail:m1", title="Issue 12"):
    feeds_db.insert_entries(conn, feed_id, [EntryRecord(
        id=0, feed_id=feed_id, guid=guid, title=title, url=None, author=None,
        content_html="<p>x</p>", content_text="x",
        image_urls=["https://img.example.com/a.jpg"],
        published_at="2026-02-28T08:00:00+00:00", fetched_at="2026-03-01T12:00:00+00:00",
    )])


def _split_row(conn, source_id, match_text, title):
    """A second row for LEDGER, told apart by ``match_text``."""
    feed_id = _route(conn, source_id, identity=f"list:{title}", title=title)
    conn.execute(
        "UPDATE mail_feeds SET identity = ?, match_text = ? WHERE feed_id = ?",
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
        assert source.skip_transactional is True and source.skip_auth is True
        assert source.group_by == "sender"
        assert source.label_id is None and source.history_id is None
        assert [s.id for s in sources.sources_due_for_poll(conn, NOW)] == [source.id]
        assert sources.get_source(conn, source.id) == source

    def test_a_renamed_label_gives_up_its_old_name(self, conn):
        first = _add(conn, label_id="Label_1")
        with pytest.raises(sources.SourceError, match="already added"):
            _add(conn, label_id="Label_9")
        sources.set_label(conn, first.id, label_id="Label_1", label_name="Old")
        second = _add(conn, label_id="Label_9")
        assert second.url == "gmail:Newsletters"
        assert sources.get_source(conn, first.id).url == "gmail:Old"

    def test_the_settings_given_are_stored(self, conn):
        source = _add(
            conn, label_id="Label_7", poll_interval_minutes=60, group_by="label",
            skip_auth=False, skip_transactional=False,
        )
        assert source.label_id == "Label_7"
        assert source.poll_interval_minutes == 60 and source.group_by == "label"
        assert source.skip_auth is False and source.skip_transactional is False

    def test_an_unknown_grouping_is_refused(self, conn):
        with pytest.raises(sources.SourceError, match="grouped by"):
            _add(conn, group_by="day")
        source = _add(conn)
        with pytest.raises(sources.SourceError, match="grouped by"):
            sources.update_source(conn, source.id, group_by="day")
        assert sources.list_sources(conn) == [source]

    def test_the_same_label_twice_is_refused_naming_the_first(self, conn):
        _add(conn, "News/Weekly")
        with pytest.raises(sources.SourceError, match='"News/Weekly"'):
            _add(conn, "News/Weekly")
        assert len(sources.list_sources(conn)) == 1

    def test_the_same_label_id_under_another_name_is_refused(self, conn):
        _add(conn, "Old name", label_id="Label_7")
        with pytest.raises(sources.SourceError, match='"Old name"'):
            _add(conn, "New name", label_id="Label_7")

    def test_a_label_known_by_its_new_name_is_refused(self, conn):
        source = _add(conn, "Old name", label_id="Label_7")
        sources.set_label(conn, source.id, label_id="Label_7", label_name="New name")
        with pytest.raises(sources.SourceError, match='"New name"'):
            _add(conn, "New name")
        assert sources.find_source(conn, "gmail:New name").id == source.id
        assert sources.find_source(conn, "gmail:Old name").id == source.id
        assert sources.find_source(conn, "gmail:Other") is None

    def test_two_unresolved_labels_do_not_clash(self, conn):
        _add(conn, "One")
        _add(conn, "Two")
        assert [s.label_name for s in sources.list_sources(conn)] == ["One", "Two"]

    @pytest.mark.parametrize("url", [
        "gmail:", "gmail:harbour@example.com", "gmail-feed:3",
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

    def test_an_interval_over_a_week_is_refused(self, conn):
        with pytest.raises(sources.SourceError, match="7 days"):
            _add(conn, poll_interval_minutes=7 * 24 * 60 + 1)
        assert _add(conn, poll_interval_minutes=7 * 24 * 60).poll_interval_minutes == 10080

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


class TestMailFeedsAreNotPolled:
    def test_only_the_ordinary_feed_is_due(self, conn):
        source = _add(conn)
        mail_feed = _route(conn, source.id)
        assert sources.claim_source_for_poll(conn, source.id, now=NOW)
        assert not feeds_db.has_due_feeds(conn, NOW)
        assert feeds_db.feeds_due_for_poll(conn, NOW) == []

        rss = feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title=None, site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30,
        )
        assert [f.id for f in feeds_db.feeds_due_for_poll(conn, NOW)] == [rss]
        assert not feeds_db.claim_feed_for_poll(conn, mail_feed, now=NOW)
        assert feeds_db.claim_feed_for_poll(conn, rss, now=NOW)

    def test_a_due_source_counts_as_work(self, conn):
        """What is queued does not count by itself: a poll that left some made
        its source due, and one that failed is waiting on purpose."""
        source = _add(conn)
        assert feeds_db.has_due_feeds(conn, NOW)
        later = (NOW + timedelta(minutes=5)).isoformat()
        conn.execute("UPDATE feed_sources SET next_poll_at = ?", (later,))
        sources.queue_messages(conn, source.id, ["18c0"], now=NOW)
        assert not feeds_db.has_due_feeds(conn, NOW)
        assert feeds_db.has_due_feeds(conn, NOW + timedelta(minutes=5))



class TestRoute:
    def test_a_first_issue_makes_a_feed_in_the_sources_category(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)

        feed_id = _route(conn, source.id)

        feed = _feed(conn, feed_id)
        row = _mail_feeds(conn)[0]
        assert feed.url == f"gmail-feed:{row['id']}"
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
        assert len(_mail_feeds(conn)) == 1

    def test_two_mail_feeds_get_two_feeds(self, conn):
        source = _add(conn)
        assert _route(conn, source.id) != _route(
            conn, source.id, identity=HARBOUR, title="Harbour Notes",
        )

    def test_one_mail_feed_under_two_sources_gets_two_feeds(self, conn):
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

    def test_a_removed_mail_feed_is_dropped(self, conn):
        source = _add(conn)
        feed_id = _route(conn, source.id)
        conn.execute("UPDATE mail_feeds SET removed_at = ?, feed_id = NULL", ("then",))
        feeds_db.delete_feed(conn, _feed(conn, feed_id).url)

        assert _route(conn, source.id) is None
        assert feeds_db.list_feeds(conn) == []
        assert _mail_feeds(conn)[0]["removed_at"] == "then"

    def test_a_removed_split_does_not_fall_through_to_the_other_feed(self, conn):
        source = _add(conn)
        _route(conn, source.id)
        _split_row(conn, source.id, "Cinema", "Cinema")
        conn.execute("UPDATE mail_feeds SET removed_at = 'then' WHERE match_text = 'Cinema'")
        assert _route(conn, source.id, text="Cinema by day") is None

    def test_a_feed_deleted_elsewhere_stays_deleted(self, conn):
        source = _add(conn)
        feed_id = _route(conn, source.id)
        feeds_db.delete_feed(conn, _feed(conn, feed_id).url)
        assert _mail_feeds(conn)[0]["removed_at"] is None

        assert _route(conn, source.id) is None

        row = _mail_feeds(conn)[0]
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
        assert [n["source_id"] for n in _mail_feeds(conn)] == [kept.id]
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


class TestList:
    def test_a_mail_feed_is_listed_with_its_category_and_last_issue(self, conn, two):
        source, ledger, harbour = two
        category = feeds_db.ensure_category(conn, "money")
        _store_entry(conn, ledger)
        sources.update_mail_feed(conn, _nid(conn, ledger), category_id=category)

        harbour_row, ledger_row = sources.list_mail_feeds(conn, source.id)

        assert (ledger_row.title, ledger_row.identity) == ("The Weekly Ledger", LEDGER)
        assert (ledger_row.feed_id, ledger_row.category_id) == (ledger, category)
        assert ledger_row.last_post_at == "2026-02-28T08:00:00+00:00"
        assert ledger_row.removed is False
        assert (harbour_row.title, harbour_row.last_post_at) == ("Harbour Notes", None)
        assert sources.get_mail_feed(conn, ledger_row.id) == ledger_row

    def test_only_the_source_asked_for(self, conn, two):
        other = _add(conn, "Other")
        _route(conn, other.id)
        assert [n.source_id for n in sources.list_mail_feeds(conn, other.id)] == [other.id]
        assert len(sources.list_mail_feeds(conn)) == 3

    def test_a_feed_deleted_elsewhere_reads_as_removed(self, conn, two):
        _, ledger, _ = two
        mail_feed = _nid(conn, ledger)
        feeds_db.delete_feed(conn, _feed(conn, ledger).url)
        assert _listed(conn, mail_feed).removed is True

    def test_an_unknown_mail_feed(self, conn):
        assert sources.get_mail_feed(conn, 9) is None


class TestUpdateSource:
    def test_the_category_moves_the_mail_feeds_still_in_the_old_one(self, conn):
        old, new, own = (feeds_db.ensure_category(conn, c) for c in ("old", "new", "own"))
        source = _add(conn, category_id=old)
        stays = _route(conn, source.id)
        moved = _route(conn, source.id, identity=HARBOUR, title="Harbour Notes")
        sources.update_mail_feed(conn, _nid(conn, stays), category_id=own)
        other = _route(conn, _add(conn, "Other", category_id=old).id)

        assert sources.update_source(conn, source.id, category_id=new).category_id == new

        assert _feed(conn, moved).category_id == new
        assert _feed(conn, stays).category_id == own
        assert _feed(conn, other).category_id == old

    def test_out_of_and_into_no_category(self, conn, two):
        source, ledger, _ = two
        category = feeds_db.ensure_category(conn, "newsletters")
        sources.update_source(conn, source.id, category_id=category)
        assert _feed(conn, ledger).category_id == category
        sources.update_source(conn, source.id, category_id=None)
        assert _feed(conn, ledger).category_id is None

    def test_what_is_not_named_is_kept(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)
        updated = sources.update_source(
            conn, source.id, poll_interval_minutes=60, skip_transactional=False,
        )
        assert (updated.poll_interval_minutes, updated.skip_transactional) == (60, False)
        assert (updated.group_by, updated.skip_auth) == ("sender", True)
        updated = sources.update_source(conn, source.id, group_by="label", skip_auth=False)
        assert (updated.group_by, updated.skip_auth) == ("label", False)
        assert (updated.poll_interval_minutes, updated.skip_transactional) == (60, False)
        assert updated.category_id == category
        assert sources.get_source(conn, source.id) == updated

    def test_a_short_interval_is_refused_and_changes_nothing(self, conn, two):
        source, ledger, _ = two
        category = feeds_db.ensure_category(conn, "newsletters")
        with pytest.raises(sources.SourceError, match="5 minutes"):
            sources.update_source(
                conn, source.id, category_id=category, poll_interval_minutes=4,
            )
        assert sources.get_source(conn, source.id) == source
        assert _feed(conn, ledger).category_id is None

    def test_an_unknown_source(self, conn):
        with pytest.raises(LookupError):
            sources.update_source(conn, 9, poll_interval_minutes=60)


class TestUpdateMailFeed:
    def test_a_new_title_is_kept_by_the_next_issue_and_by_a_restore(self, conn, two):
        source, ledger, _ = two
        mail_feed = _nid(conn, ledger)

        assert sources.update_mail_feed(conn, mail_feed, title=" Ledger ").title == "Ledger"

        assert _feed(conn, ledger).title == "Ledger"
        assert _route(conn, source.id) == ledger
        assert _feed(conn, ledger).title == "Ledger"
        sources.remove_mail_feed(conn, mail_feed, now=NOW)
        assert _feed(conn, sources.restore_mail_feed(conn, mail_feed)).title == "Ledger"

    def test_every_mail_feed_of_a_merged_feed_follows(self, conn, two):
        _, ledger, harbour = two
        first, second = _nid(conn, ledger), _nid(conn, harbour)
        category = feeds_db.ensure_category(conn, "money")
        sources.merge_mail_feed(conn, first, into=second)

        sources.update_mail_feed(conn, first, title="Both", category_id=category)

        for mail_feed in (first, second):
            row = _listed(conn, mail_feed)
            assert (row.title, row.category_id) == ("Both", category)
        assert _feed(conn, harbour).title == "Both"

    def test_a_blank_title_is_refused(self, conn, two):
        _, ledger, _ = two
        with pytest.raises(sources.SourceError, match="title"):
            sources.update_mail_feed(conn, _nid(conn, ledger), title="  ")
        assert _feed(conn, ledger).title == "The Weekly Ledger"

    def test_a_removed_one_is_refused(self, conn, two):
        _, ledger, _ = two
        mail_feed = _nid(conn, ledger)
        sources.remove_mail_feed(conn, mail_feed, now=NOW)
        with pytest.raises(sources.SourceError, match="Restore"):
            sources.update_mail_feed(conn, mail_feed, title="Ledger")


class TestRemoveAndRestore:
    def test_a_removal_deletes_the_feed_and_outlasts_the_next_issue(self, conn, two):
        source, ledger, harbour = two
        mail_feed = _nid(conn, ledger)
        _store_entry(conn, ledger)
        _store_entry(conn, harbour, "gmail:m2")

        sources.remove_mail_feed(conn, mail_feed, now=NOW)

        assert [f.id for f in feeds_db.list_feeds(conn)] == [harbour]
        assert [e.feed_id for e in feeds_db.list_entries(conn)] == [harbour]
        assert _count(conn, "entry_images") == 1
        assert len(search_entries(conn, "issue", 10, 0)) == 1
        row = _listed(conn, mail_feed)
        assert (row.removed, row.removed_at, row.feed_id) == (True, NOW.isoformat(), None)
        assert _route(conn, source.id) is None

    def test_removing_it_again_keeps_the_first_time(self, conn, two):
        _, ledger, harbour = two
        mail_feed = _nid(conn, ledger)
        sources.remove_mail_feed(conn, mail_feed, now=NOW)
        sources.remove_mail_feed(conn, mail_feed, now=NOW + timedelta(days=1))
        assert _listed(conn, mail_feed).removed_at == NOW.isoformat()
        assert [f.id for f in feeds_db.list_feeds(conn)] == [harbour]

    def test_removing_a_merged_feed_marks_every_mail_feed_of_it(self, conn, two):
        source, ledger, harbour = two
        first, second = _nid(conn, ledger), _nid(conn, harbour)
        sources.merge_mail_feed(conn, first, into=second)

        sources.remove_mail_feed(conn, first, now=NOW)

        assert feeds_db.list_feeds(conn) == []
        assert {_listed(conn, n).removed_at for n in (first, second)} == {NOW.isoformat()}
        assert _route(conn, source.id) is None
        assert _route(conn, source.id, identity=HARBOUR) is None

    def test_a_restore_makes_an_empty_feed_the_next_issue_fills(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)
        ledger = _route(conn, source.id)
        mail_feed = _nid(conn, ledger)
        _store_entry(conn, ledger)
        sources.remove_mail_feed(conn, mail_feed, now=NOW)

        restored = sources.restore_mail_feed(conn, mail_feed)

        feed = _feed(conn, restored)
        assert (feed.title, feed.category_id) == ("The Weekly Ledger", category)
        assert feed.source_id == source.id
        assert feeds_db.list_entries(conn) == []
        assert _listed(conn, mail_feed).removed is False
        assert _route(conn, source.id) == restored

    def test_both_mail_feeds_of_a_removed_merge_can_be_restored(self, conn, two):
        _, ledger, harbour = two
        first, second = _nid(conn, ledger), _nid(conn, harbour)
        sources.merge_mail_feed(conn, first, into=second)
        sources.remove_mail_feed(conn, second, now=NOW)
        assert sources.restore_mail_feed(conn, first) != sources.restore_mail_feed(conn, second)

    def test_a_feed_deleted_elsewhere_can_be_restored(self, conn, two):
        source, ledger, _ = two
        mail_feed = _nid(conn, ledger)
        feeds_db.delete_feed(conn, _feed(conn, ledger).url)
        assert sources.restore_mail_feed(conn, mail_feed) == _route(conn, source.id)

    def test_restoring_one_that_is_there_changes_nothing(self, conn, two):
        _, ledger, _ = two
        _store_entry(conn, ledger)
        assert sources.restore_mail_feed(conn, _nid(conn, ledger)) == ledger
        assert len(feeds_db.list_entries(conn)) == 1


class TestMerge:
    def test_entries_move_whole(self, conn, two):
        source, ledger, harbour = two
        _store_entry(conn, ledger, "gmail:m1", title="Ledger issue")
        _store_entry(conn, harbour, "gmail:m2", title="Harbour issue")
        moved = next(e for e in feeds_db.list_entries(conn) if e.guid == "gmail:m1")
        feeds_db.update_entry_starred(conn, [moved.id], True)
        feeds_db.update_entry_status(conn, [moved.id], "read")
        before = feeds_db.get_entry(conn, moved.id)
        images = [tuple(r) for r in conn.execute("SELECT * FROM entry_images ORDER BY entry_id")]

        sources.merge_mail_feed(conn, _nid(conn, ledger), into=_nid(conn, harbour))

        after = feeds_db.get_entry(conn, moved.id)
        assert before.starred and before.status == "read"
        before.feed_id = harbour
        assert after == before
        assert len(images) == 2
        assert images == [
            tuple(r) for r in conn.execute("SELECT * FROM entry_images ORDER BY entry_id")
        ]
        hits = search_entries(conn, "ledger", 10, 0)
        assert [(h["id"], h["feed_title"]) for h in hits] == [(moved.id, "Harbour Notes")]
        assert [f.id for f in feeds_db.list_feeds(conn)] == [harbour]
        assert _route(conn, source.id) == _route(conn, source.id, identity=HARBOUR) == harbour

    def test_what_was_merged_before_moves_along(self, conn, two):
        source, ledger, harbour = two
        cinema = _route(conn, source.id, identity="from:cinema@example.com", title="Cinema")
        ids = [_nid(conn, f) for f in (ledger, harbour, cinema)]
        _store_entry(conn, ledger)
        sources.merge_mail_feed(conn, ids[0], into=ids[1])
        sources.merge_mail_feed(conn, ids[1], into=ids[2])

        assert {_listed(conn, n).feed_id for n in ids} == {cinema}
        assert {_listed(conn, n).title for n in ids} == {"Cinema"}
        assert [e.feed_id for e in feeds_db.list_entries(conn)] == [cinema]

    def test_into_itself_is_refused(self, conn, two):
        _, ledger, harbour = two
        first, second = _nid(conn, ledger), _nid(conn, harbour)
        with pytest.raises(sources.SourceError, match="itself"):
            sources.merge_mail_feed(conn, first, into=first)
        sources.merge_mail_feed(conn, first, into=second)
        with pytest.raises(sources.SourceError, match="already"):
            sources.merge_mail_feed(conn, second, into=first)
        assert [f.id for f in feeds_db.list_feeds(conn)] == [harbour]

    @pytest.mark.parametrize("removed", ["from", "into"])
    def test_a_removed_mail_feed_is_refused(self, conn, two, removed):
        _, ledger, harbour = two
        first, second = _nid(conn, ledger), _nid(conn, harbour)
        sources.remove_mail_feed(conn, first if removed == "from" else second, now=NOW)
        with pytest.raises(sources.SourceError, match="Restore"):
            sources.merge_mail_feed(conn, first, into=second)
        assert len(feeds_db.list_feeds(conn)) == 1

    def test_another_source_is_refused(self, conn, two):
        _, ledger, _ = two
        other = _route(conn, _add(conn, "Other").id)
        with pytest.raises(sources.SourceError, match="same label"):
            sources.merge_mail_feed(conn, _nid(conn, ledger), into=_nid(conn, other))
        assert len(feeds_db.list_feeds(conn)) == 3

    def test_an_unknown_mail_feed(self, conn, two):
        _, ledger, _ = two
        with pytest.raises(LookupError):
            sources.merge_mail_feed(conn, _nid(conn, ledger), into=99)


class TestSplit:
    def test_later_issues_with_the_phrase_get_their_own_feed(self, conn):
        category = feeds_db.ensure_category(conn, "newsletters")
        source = _add(conn, category_id=category)
        ledger = _route(conn, source.id)
        _store_entry(conn, ledger)

        cinema = sources.split_mail_feed(
            conn, _nid(conn, ledger),
            match_text=" Slow Cinema Letter ", title=" Slow Cinema ",
        )

        feed = _feed(conn, cinema)
        assert (feed.title, feed.category_id) == ("Slow Cinema", category)
        row = _listed(conn, _nid(conn, cinema))
        assert (row.identity, row.match_text) == (LEDGER, "Slow Cinema Letter")
        assert _route(conn, source.id, text="You get the slow cinema letter.") == cinema
        assert _route(conn, source.id) == ledger
        assert [e.feed_id for e in feeds_db.list_entries(conn)] == [ledger]

    @pytest.mark.parametrize("phrase", ["", "   ", " abc "])
    def test_a_phrase_under_four_characters_is_refused(self, conn, two, phrase):
        _, ledger, _ = two
        with pytest.raises(sources.SourceError, match="4 characters"):
            sources.split_mail_feed(
                conn, _nid(conn, ledger), match_text=phrase, title="Cinema",
            )
        assert len(_mail_feeds(conn)) == 2

    def test_a_blank_title_is_refused(self, conn, two):
        _, ledger, _ = two
        with pytest.raises(sources.SourceError, match="title"):
            sources.split_mail_feed(
                conn, _nid(conn, ledger), match_text="Slow Cinema", title=" ",
            )
        assert len(_mail_feeds(conn)) == 2

    def test_the_same_phrase_twice_is_refused_naming_the_first(self, conn, two):
        _, ledger, harbour = two
        mail_feed = _nid(conn, ledger)
        sources.split_mail_feed(conn, mail_feed, match_text="Slow Cinema", title="Cinema")
        with pytest.raises(sources.SourceError, match='"Cinema"'):
            sources.split_mail_feed(conn, mail_feed, match_text="slow cinema", title="Two")
        sources.split_mail_feed(
            conn, _nid(conn, harbour), match_text="Slow Cinema", title="Harbour cinema",
        )

    def test_a_split_merged_back_goes_to_the_first_feed(self, conn, two):
        source, ledger, _ = two
        cinema = sources.split_mail_feed(
            conn, _nid(conn, ledger), match_text="Slow Cinema", title="Cinema",
        )
        sources.merge_mail_feed(conn, _nid(conn, cinema), into=_nid(conn, ledger))
        assert _route(conn, source.id, text="Slow Cinema, no. 3") == ledger

    def test_the_text_is_compared_with_its_spaces_as_one(self, conn, two):
        source, ledger, _ = two
        cinema = sources.split_mail_feed(
            conn, _nid(conn, ledger), match_text=" Slow \xa0Cinema\tLetter", title="Cinema",
        )
        assert _route(conn, source.id, text="The Slow Cinema Letter, no. 3") == cinema

    def test_a_removed_mail_feed_is_refused(self, conn, two):
        _, ledger, _ = two
        mail_feed = _nid(conn, ledger)
        sources.remove_mail_feed(conn, mail_feed, now=NOW)
        with pytest.raises(sources.SourceError, match="Restore"):
            sources.split_mail_feed(conn, mail_feed, match_text="Slow Cinema", title="C")


def test_no_mail_feed_operation_commits(conn, path, two):
    _, ledger, harbour = two
    first, second = _nid(conn, ledger), _nid(conn, harbour)
    conn.commit()
    cinema = sources.split_mail_feed(conn, first, match_text="Slow Cinema", title="Cinema")
    sources.update_mail_feed(conn, first, title="Ledger")
    sources.merge_mail_feed(conn, first, into=second)
    sources.remove_mail_feed(conn, _nid(conn, cinema), now=NOW)
    sources.restore_mail_feed(conn, sources.list_mail_feeds(conn)[0].id)
    with feeds_db.connect(path) as other:
        listed = sources.list_mail_feeds(other)
        assert [n.title for n in listed] == ["Harbour Notes", "The Weekly Ledger"]
        assert [n.feed_id for n in listed] == [harbour, ledger]
