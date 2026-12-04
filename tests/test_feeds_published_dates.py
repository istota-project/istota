"""`feed_entries.published_at` holds ISO 8601 UTC or nothing (ISSUE-1085).

The reader orders by that column as text. A raw date the parser could not read
(`Di, 01 Dez 2026 …`) sorted above every ISO value, and a date in the future
headed the reader until it came round.
"""

from datetime import datetime, timedelta, timezone

from istota.feeds import db as feeds_db
from istota.feeds.db import undated_published_at
from istota.feeds.poller import poll_due_feeds

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
URL = "https://example.com/feed.xml"


class _Resp:
    def __init__(self, content=b"", status_code=200):
        self.status_code = status_code
        self.content = content
        self.headers = {}


def _db(tmp_path):
    path = tmp_path / "feeds.db"
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        feeds_db.upsert_feed(conn, url=URL, title=None, site_url=None,
                             source_type="rss", category_id=None, poll_interval_minutes=30)
        conn.commit()
    return path


def _poll(path, body, now=NOW):
    with feeds_db.connect(path) as conn:
        conn.execute("UPDATE feeds SET next_poll_at = NULL")
        poll_due_feeds(conn, http_get=lambda url, *, headers: _Resp(body), now=now)
        return feeds_db.list_entries(conn)


def _rss(*items):
    body = "".join(
        f"<item><guid>{guid}</guid><title>{guid}</title>"
        + (f"<pubDate>{date}</pubDate>" if date else "") + "</item>"
        for guid, date in items
    )
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{body}'
            "</channel></rss>").encode()


def test_an_unparseable_date_is_stored_as_iso_never_as_written(tmp_path):
    path = _db(tmp_path)
    entries = _poll(path, _rss(
        ("new", "Thu, 03 Dec 2026 12:00:00 GMT"),
        ("old", "Di, 01 Dez 2026 10:00:00 +0100"),
    ))

    stored = {e.guid: e for e in entries}
    # Unreadable: it takes the fetch time, less its place in the response.
    assert stored["old"].published_at == undated_published_at(stored["old"].fetched_at, 1)
    assert stored["new"].published_at == "2026-12-03T12:00:00+00:00"


def test_an_unparseable_date_sorts_by_arrival_not_above_later_polls(tmp_path):
    path = _db(tmp_path)
    _poll(path, _rss(("old", "Di, 01 Dez 2026 10:00:00 +0100")))
    entries = _poll(path, _rss(
        ("old", "Di, 01 Dez 2026 10:00:00 +0100"),
        ("later", "Sat, 05 Dec 2026 09:00:00 GMT"),
    ), now=NOW + timedelta(days=1))

    assert [e.guid for e in entries] == ["later", "old"]


def test_a_future_date_is_not_stored_past_the_fetch_time(tmp_path):
    path = _db(tmp_path)
    entries = _poll(path, _rss(
        ("today", "Fri, 04 Dec 2026 11:00:00 GMT"),
        ("typo", "Thu, 03 Dec 2099 12:00:00 GMT"),
    ))

    typo = next(e for e in entries if e.guid == "typo")
    assert typo.published_at == undated_published_at(typo.fetched_at, 1)


def test_a_refresh_does_not_move_an_entry_with_no_usable_date(tmp_path):
    """The fetch time stands in once, at insert; a later poll of the same item
    must not restamp it, or it would rise to the top on every poll."""
    path = _db(tmp_path)
    first = _poll(path, _rss(("undated", None)))[0].published_at
    entries = _poll(path, _rss(("undated", None)), now=NOW + timedelta(hours=6))

    assert first.startswith("2026-12-04T12:00")
    assert entries[0].published_at == first


def test_the_migration_rewrites_stored_dates_that_are_not_iso(tmp_path):
    path = _db(tmp_path)
    _poll(path, _rss(("a", "Thu, 03 Dec 2026 12:00:00 GMT"), ("b", None),
                     ("c", None), ("d", None), ("e", None)))
    with feeds_db.connect(path) as conn:
        fetched = conn.execute("SELECT fetched_at FROM feed_entries LIMIT 1").fetchone()[0]
        for guid, value in (
            ("a", "Thu, 03 Dec 2026 12:00:00 GMT"),   # RFC 822: readable
            ("b", "Di, 01 Dez 2026 10:00:00 +0100"),  # unreadable
            ("c", "2099-12-03T12:00:00+00:00"),       # in the future
            ("d", "2026-12-02T08:00:00+00:00"),       # already right
            ("e", None),                              # undated
        ):
            conn.execute("UPDATE feed_entries SET published_at = ? WHERE guid = ?", (value, guid))
        conn.execute("UPDATE schema_meta SET value='11' WHERE key='version'")
        conn.commit()

    feeds_db.init_db(path)

    with feeds_db.connect(path) as conn:
        stored = {r["guid"]: r["published_at"] for r in conn.execute(
            "SELECT guid, published_at FROM feed_entries")}
    # The rows that take a stand-in are spaced in insertion order.
    assert stored == {
        "a": "2026-12-03T12:00:00+00:00",
        "b": undated_published_at(fetched, 0),
        "c": undated_published_at(fetched, 1),
        "d": "2026-12-02T08:00:00+00:00",
        "e": undated_published_at(fetched, 2),
    }


def test_a_date_before_year_one_neither_stops_the_poll_nor_the_migration(tmp_path):
    """`parse_seen_ts` reads it; `datetime.fromtimestamp` cannot write it back."""
    path = _db(tmp_path)
    entries = _poll(path, _rss(("ok", "Thu, 03 Dec 2026 12:00:00 GMT"),
                               ("bad", "0001-01-01T00:00:00+01:00")))

    assert {e.guid for e in entries} == {"ok", "bad"}

    with feeds_db.connect(path) as conn:
        conn.execute("UPDATE feed_entries SET published_at = '0001-01-01T00:00:00+01:00' "
                     "WHERE guid = 'bad'")
        conn.execute("UPDATE schema_meta SET value='11' WHERE key='version'")
        conn.commit()
    feeds_db.init_db(path)


def test_the_reader_can_page_past_a_poll_of_undated_entries(tmp_path):
    """Undated entries of one poll used to share one timestamp, and the
    reader's cursor is per second, so 50 of them stopped the scroll there and
    hid every older entry (review of ISSUE-1085)."""
    path = _db(tmp_path)
    _poll(path, _rss(*[(f"dated{i}", f"Mon, 0{i + 1} Nov 2026 12:00:00 GMT") for i in range(5)]))
    _poll(path, _rss(*[(f"undated{i}", None) for i in range(60)]),
          now=NOW + timedelta(hours=1))

    seen: list[str] = []
    before = None
    with feeds_db.connect(path) as conn:
        for _ in range(10):
            page = feeds_db.list_entries(conn, status="unread", limit=50,
                                         before_published_ts=before)
            fresh = [e.guid for e in page if e.guid not in seen]
            if not fresh:
                break
            seen += fresh
            # The web reader's cursor: the oldest row's second, plus one.
            oldest = min(datetime.fromisoformat(e.published_at) for e in page)
            before = int(oldest.timestamp()) + 1

    assert len(seen) == 65
    # A poll's undated entries keep the feed's own order.
    assert [g for g in seen if g.startswith("undated")][:3] == ["undated0", "undated1", "undated2"]


def test_the_migration_rekeys_the_image_index_and_judges_future_by_its_own_clock(tmp_path):
    path = _db(tmp_path)
    body = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>'
            b'<item><guid>pic</guid><title>p</title>'
            b'<pubDate>Thu, 03 Dec 2026 12:00:00 GMT</pubDate>'
            b'<description>&lt;img src="https://example.com/a.png"&gt;</description></item>'
            b'</channel></rss>')
    _poll(path, body)
    with feeds_db.connect(path) as conn:
        fetched = conn.execute("SELECT fetched_at FROM feed_entries").fetchone()[0]
        # A refresh moved the date past the first fetch: real, not a typo.
        conn.execute("UPDATE feed_entries SET published_at = '2026-12-04T18:00:00+00:00'")
        conn.execute("UPDATE schema_meta SET value='11' WHERE key='version'")
        conn.commit()
        assert conn.execute("SELECT count(*) FROM entry_images").fetchone()[0] == 1
    feeds_db.init_db(path)

    with feeds_db.connect(path) as conn:
        assert conn.execute("SELECT published_at FROM feed_entries").fetchone()[0] == (
            "2026-12-04T18:00:00+00:00")
        conn.execute("UPDATE feed_entries SET published_at = '2099-01-01T00:00:00+00:00'")
        conn.execute("UPDATE schema_meta SET value='11' WHERE key='version'")
        conn.commit()
    feeds_db.init_db(path)

    from istota.feeds.image_dedupe import parse_seen_ts
    with feeds_db.connect(path) as conn:
        stored = conn.execute("SELECT published_at FROM feed_entries").fetchone()[0]
        seen_ts = conn.execute("SELECT seen_ts FROM entry_images").fetchone()[0]
    assert stored == fetched
    assert seen_ts == parse_seen_ts(fetched)
