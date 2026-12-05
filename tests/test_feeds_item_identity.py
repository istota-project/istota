"""An RSS item with no guid or link still has an identity (ISSUE-1087).

RSS 2.0 requires only a title or a description. An item with neither guid nor
link was keyed by its title, or by nothing: a description-only item was never
stored, and items sharing a title collapsed into one row, a later one
rewriting an earlier one in place and keeping its read state.
"""

from datetime import datetime, timedelta, timezone

from istota.feeds import db as feeds_db
from istota.feeds.poller import poll_due_feeds

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
URL = "https://example.com/status.xml"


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
        conn.execute("UPDATE feeds SET next_poll_at = NULL, etag = NULL, last_modified = NULL")
        poll_due_feeds(conn, http_get=lambda url, *, headers: _Resp(body), now=now)
        return feeds_db.list_entries(conn)


def _rss(items: str) -> bytes:
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{items}'
            "</channel></rss>").encode()


NO_IDS = _rss(
    "<item><description>First note</description></item>"
    "<item><description>Second note</description></item>"
    "<item><title>Status update</title><description>Disk replaced</description></item>"
    "<item><title>Status update</title><description>Network restored</description></item>"
)


def test_items_without_an_identifier_are_each_stored(tmp_path):
    path = _db(tmp_path)

    entries = _poll(path, NO_IDS)

    assert sorted(e.content_text or "" for e in entries) == sorted(
        ["First note", "Second note", "Disk replaced", "Network restored"])


def test_a_new_item_with_a_known_title_is_new_and_unread(tmp_path):
    path = _db(tmp_path)
    _poll(path, NO_IDS)
    with feeds_db.connect(path) as conn:
        conn.execute("UPDATE feed_entries SET status = 'read'")
        conn.commit()

    later = _rss("<item><title>Status update</title><description>Power restored</description></item>")
    entries = _poll(path, later, now=NOW + timedelta(hours=1))

    power = [e for e in entries if e.content_text == "Power restored"]
    assert len(power) == 1 and power[0].status == "unread"
    assert len(entries) == 5


def test_a_repoll_of_the_same_items_stores_nothing_twice(tmp_path):
    path = _db(tmp_path)
    _poll(path, NO_IDS)

    entries = _poll(path, NO_IDS, now=NOW + timedelta(hours=1))

    assert len(entries) == 4


def test_an_entry_stored_under_its_bare_title_is_not_stored_again(tmp_path):
    """Before the fix a title-only item was keyed by its title. The same item
    seen again keeps that row rather than arriving as a duplicate."""
    path = _db(tmp_path)
    one = _rss("<item><title>Status update</title><description>Disk replaced</description></item>")
    _poll(path, one)
    with feeds_db.connect(path) as conn:
        conn.execute("UPDATE feed_entries SET guid = 'Status update', status = 'read'")
        conn.commit()

    entries = _poll(path, one, now=NOW + timedelta(hours=1))

    assert len(entries) == 1 and entries[0].status == "read"


def test_a_feed_stamping_every_item_with_the_request_time_stores_it_once(tmp_path):
    """Review of ISSUE-1087: with the date in the hash, such a feed added a
    new unread row on every poll."""
    path = _db(tmp_path)
    for hour in range(3):
        item = ("<item><title>Status</title><description>All good</description>"
                f"<pubDate>Thu, 04 Dec 2026 1{hour}:00:00 GMT</pubDate></item>")
        entries = _poll(path, _rss(item), now=NOW + timedelta(hours=hour))

    assert len(entries) == 1


def test_a_change_of_markup_alone_is_the_same_item(tmp_path):
    path = _db(tmp_path)
    _poll(path, _rss("<item><description>Hello world</description></item>"))

    entries = _poll(path, _rss("<item><description><![CDATA[<p>Hello  world</p>\n]]></description></item>"),
                    now=NOW + timedelta(hours=1))

    assert len(entries) == 1


def test_an_item_whose_text_is_edited_is_a_new_entry(tmp_path):
    """Chosen, not an accident: with no identifier, the text is the identity."""
    path = _db(tmp_path)
    _poll(path, _rss("<item><description>Hello world</description></item>"))

    entries = _poll(path, _rss("<item><description>Hello world, edited</description></item>"),
                    now=NOW + timedelta(hours=1))

    assert sorted(e.content_text for e in entries) == ["Hello world", "Hello world, edited"]


def test_a_title_keyed_row_is_rekeyed_once_and_then_left_alone(tmp_path):
    """Review of ISSUE-1087: pointed at the title row on every poll, any later
    item with that title and text kept taking it over."""
    path = _db(tmp_path)
    one = _rss("<item><title>Backup</title><description>Completed OK</description></item>")
    _poll(path, one)
    with feeds_db.connect(path) as conn:
        conn.execute("UPDATE feed_entries SET guid = 'Backup', status = 'read'")
        conn.commit()

    entries = _poll(path, one, now=NOW + timedelta(hours=1))

    assert len(entries) == 1
    assert entries[0].guid.startswith("sha256:") and entries[0].status == "read"
