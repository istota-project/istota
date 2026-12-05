"""The reader pages by sort value and id, not by whole second (ISSUE-1108).

The `before` cursor was a whole second, so 50 or more entries sharing one
second, which every poll that stores 50 entries produces under the "added"
sort, stopped the scroll there and hid everything older.
"""

from datetime import datetime

from istota.feeds import db as feeds_db
from istota.feeds.models import EntryRecord

FETCHED = "2026-12-04T12:00:00.123456+00:00"
BLANK = {"url": None, "author": None, "content_html": None, "content_text": None}


def _db(tmp_path, path=None):
    path = path or tmp_path / "feeds.db"
    feeds_db.init_db(path)
    with feeds_db.connect(path) as conn:
        feed_id = feeds_db.upsert_feed(
            conn, url="https://example.com/feed.xml", title=None, site_url=None,
            source_type="rss", category_id=None, poll_interval_minutes=30)
        older = [EntryRecord(id=0, feed_id=feed_id, guid=f"old{i}", title=f"old{i}", **BLANK,
                             published_at=f"2026-11-0{i + 1}T12:00:00+00:00",
                             fetched_at=f"2026-11-0{i + 1}T12:00:00+00:00", status="unread")
                 for i in range(5)]
        batch = [EntryRecord(id=0, feed_id=feed_id, guid=f"new{i}", title=f"new{i}", **BLANK,
                             published_at=FETCHED, fetched_at=FETCHED, status="unread")
                 for i in range(60)]
        feeds_db.insert_entries(conn, feed_id, older + batch)
        conn.commit()
    return path


def _page_through(conn, order, *, cursor):
    seen: list[str] = []
    page = feeds_db.list_entries(conn, status="unread", limit=50, order=order)
    for _ in range(10):
        fresh = [e.guid for e in page if e.guid not in seen]
        if not fresh:
            break
        seen += fresh
        page = feeds_db.list_entries(conn, status="unread", limit=50, order=order,
                                     **cursor(page[-1], order))
    return seen


def _exact(last, order):
    value = last.fetched_at if order == "created_at" else last.published_at
    return {"after_value": value, "after_id": last.id}


def _whole_second(last, order):
    value = last.fetched_at if order == "created_at" else last.published_at
    return {"before_published_ts": int(datetime.fromisoformat(value).timestamp()) + 1}


def test_the_exact_cursor_pages_past_a_poll_sharing_one_second(tmp_path):
    path = _db(tmp_path)
    with feeds_db.connect(path) as conn:
        for order in ("created_at", "published_at"):
            assert len(_page_through(conn, order, cursor=_exact)) == 65, order


def test_the_whole_second_cursor_stalls_there(tmp_path):
    """The defect, kept as the control the exact cursor is measured against."""
    path = _db(tmp_path)
    with feeds_db.connect(path) as conn:
        assert len(_page_through(conn, "created_at", cursor=_whole_second)) == 50


def test_the_exact_cursor_pages_ascending_too(tmp_path):
    path = _db(tmp_path)
    with feeds_db.connect(path) as conn:
        seen: list[str] = []
        page = feeds_db.list_entries(conn, limit=50, order="created_at", direction="asc")
        while page:
            seen += [e.guid for e in page]
            last = page[-1]
            page = feeds_db.list_entries(conn, limit=50, order="created_at", direction="asc",
                                         after_value=last.fetched_at, after_id=last.id)
    assert len(seen) == 65 and len(set(seen)) == 65


def test_the_cli_pages_by_the_exact_cursor_too(tmp_path):
    """Review of ISSUE-1108: the skill doc paged the model by `--before`, a
    whole second, which stalls the same way at more than `--limit` entries
    sharing one second."""
    import json

    from click.testing import CliRunner

    from istota.feeds.cli import cli
    from istota.feeds.workspace import synthesize_feeds_context

    ctx = synthesize_feeds_context("alice", tmp_path)
    ctx.ensure_dirs()
    _db(tmp_path, ctx.db_path)

    def entries(*args):
        result = CliRunner().invoke(
            cli, ["entries", "--status", "unread", "--order", "created_at", *args],
            obj=ctx, standalone_mode=False, catch_exceptions=False)
        return json.loads(result.output)["entries"]

    seen: list[str] = []
    page = entries()
    while page:
        seen += [e["guid"] for e in page]
        last = page[-1]
        page = entries("--after-value", last["fetched_at"], "--after-id", str(last["id"]))
    assert len(seen) == 65 and len(set(seen)) == 65


def test_the_cli_cursor_comes_as_a_pair(tmp_path):
    import click
    import pytest
    from click.testing import CliRunner

    from istota.feeds.cli import cli
    from istota.feeds.workspace import synthesize_feeds_context

    ctx = synthesize_feeds_context("alice", tmp_path)
    ctx.ensure_dirs()
    _db(tmp_path, ctx.db_path)
    with pytest.raises(click.UsageError):
        CliRunner().invoke(cli, ["entries", "--after-id", "3"], obj=ctx,
                           standalone_mode=False, catch_exceptions=False)
