"""Sources: one polled row that makes one feed per newsletter.

A source (``feed_sources``) is a Gmail label. Each newsletter found under it is
a row in ``feed_newsletters``, which maps an identity read from a message to an
ordinary ``feeds`` row, or to "removed". The reader treats such a feed as any
other; ``feeds.source_id`` is what keeps it out of polling and out of the
settings save.

Plain functions over a connection. None of them commits: the caller decides
what is one transaction.
"""

from __future__ import annotations

import sqlite3
from dataclasses import fields
from datetime import datetime, timedelta
from typing import Any

from istota.feeds import db as feeds_db
from istota.feeds.models import (
    DEFAULT_SOURCE_POLL_INTERVAL_MINUTES,
    GMAIL_SOURCE_SCHEME,
    MIN_SOURCE_POLL_INTERVAL_MINUTES,
    NEWSLETTER_FEED_SCHEME,
    POLL_CLAIM_SECONDS,
    NewsletterRecord,
    SourceRecord,
    default_poll_interval_for,
    parse_gmail_source,
)


UNCHANGED = feeds_db.UNCHANGED

MIN_MATCH_TEXT_LENGTH = 4


class SourceError(ValueError):
    """A change that was refused. Its text is for the user."""


# -- the store ----------------------------------------------------------------


def add_source(
    conn: sqlite3.Connection,
    url: str,
    *,
    category_id: int | None = None,
    poll_interval_minutes: int = DEFAULT_SOURCE_POLL_INTERVAL_MINUTES,
    skip_transactional: bool = True,
    label_id: str | None = None,
) -> SourceRecord:
    """Store ``gmail:<label>``, due now.

    ``label_id`` is for a caller that has asked Gmail. Without one the first
    poll resolves the name. Raises ``ValueError`` with text for the user:
    :func:`parse_gmail_source`'s for the label, :class:`SourceError` for a
    label already added or an interval that is too short.
    """
    label = parse_gmail_source(url)
    _check_interval(poll_interval_minutes)
    stored_url = f"{GMAIL_SOURCE_SCHEME}{label}"
    row = conn.execute(
        """
        INSERT INTO feed_sources(
            url, provider, label_id, label_name, category_id,
            skip_transactional, poll_interval_minutes
        )
        VALUES (?, 'gmail', ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        RETURNING *
        """,
        (
            stored_url, label_id, label, category_id,
            int(skip_transactional), poll_interval_minutes,
        ),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            "SELECT label_name FROM feed_sources "
            "WHERE url = ? OR (provider = 'gmail' AND label_id = ?)",
            (stored_url, label_id),
        ).fetchone()
        raise SourceError(f'This label is already added, as "{existing["label_name"]}".')
    return _row_to_source(row)


def list_sources(conn: sqlite3.Connection) -> list[SourceRecord]:
    rows = conn.execute(
        "SELECT * FROM feed_sources ORDER BY label_name COLLATE NOCASE, id"
    ).fetchall()
    return [_row_to_source(r) for r in rows]


def get_source(conn: sqlite3.Connection, source_id: int) -> SourceRecord | None:
    row = conn.execute("SELECT * FROM feed_sources WHERE id = ?", (source_id,)).fetchone()
    return _row_to_source(row) if row else None


def update_source(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    category_id: Any = UNCHANGED,
    poll_interval_minutes: Any = UNCHANGED,
    skip_transactional: Any = UNCHANGED,
) -> SourceRecord:
    """Change a source's settings; one not named is kept.

    A new category also takes the newsletters still in the old one. Those the
    user moved elsewhere stay. ``category_id=None`` is no category. Raises
    :class:`SourceError` for an interval that is too short, ``LookupError``
    for a source that does not exist.
    """
    source = _require_source(conn, source_id)
    if category_id is UNCHANGED:
        category_id = source.category_id
    if poll_interval_minutes is UNCHANGED:
        poll_interval_minutes = source.poll_interval_minutes
    if skip_transactional is UNCHANGED:
        skip_transactional = source.skip_transactional
    _check_interval(poll_interval_minutes)
    # IS, not =, since "no category" is NULL.
    conn.execute(
        "UPDATE feeds SET category_id = ? WHERE source_id = ? AND category_id IS ?",
        (category_id, source_id, source.category_id),
    )
    row = conn.execute(
        """
        UPDATE feed_sources
        SET category_id = ?, poll_interval_minutes = ?, skip_transactional = ?
        WHERE id = ?
        RETURNING *
        """,
        (category_id, poll_interval_minutes, int(skip_transactional), source_id),
    ).fetchone()
    return _row_to_source(row)


def delete_source(conn: sqlite3.Connection, source_id: int) -> bool:
    """Remove a source with its feeds, their entries and its queue, by cascade."""
    cur = conn.execute("DELETE FROM feed_sources WHERE id = ?", (source_id,))
    return bool(cur.rowcount)


def _require_source(conn: sqlite3.Connection, source_id: int) -> SourceRecord:
    source = get_source(conn, source_id)
    if source is None:
        raise LookupError(f"feed source {source_id} does not exist")
    return source


def _check_interval(minutes: int) -> None:
    if minutes < MIN_SOURCE_POLL_INTERVAL_MINUTES:
        raise SourceError(
            "The shortest time between two checks is "
            f"{MIN_SOURCE_POLL_INTERVAL_MINUTES} minutes."
        )


# -- polling ------------------------------------------------------------------


def sources_due_for_poll(
    conn: sqlite3.Connection, now: datetime | None = None,
) -> list[SourceRecord]:
    """The sources a poll may take, as :func:`feeds_db.feeds_due_for_poll`."""
    where, params = feeds_db.due_and_unclaimed_where(now)
    rows = conn.execute(
        f"""
        SELECT * FROM feed_sources
        WHERE {where}
        ORDER BY (next_poll_at IS NULL) DESC, next_poll_at ASC, id ASC
        """,
        params,
    ).fetchall()
    return [_row_to_source(r) for r in rows]


def claim_source_for_poll(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    now: datetime,
    lease_seconds: int = POLL_CLAIM_SECONDS,
) -> bool:
    """Take a short exclusive lease on one source. ``True`` when we got it.

    The rules are :func:`feeds_db.claim_feed_for_poll`'s, but this does not
    commit. The caller must, before its first request: until then another
    process cannot see the claim, and the write lock is held.
    """
    if now.tzinfo is None:
        raise ValueError("claim_source_for_poll requires a timezone-aware `now`")
    where, params = feeds_db.due_and_unclaimed_where(now)
    until = feeds_db._utc_iso(now + timedelta(seconds=lease_seconds))
    cur = conn.execute(
        f"UPDATE feed_sources SET poll_claimed_until = ? WHERE id = ? AND {where}",
        (until, source_id, *params),
    )
    return bool(cur.rowcount)


# -- newsletters --------------------------------------------------------------


def route_identity(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    identity: str,
    title: str,
    subject: str,
    text: str,
    now: datetime,
) -> int | None:
    """The feed this message belongs in, or ``None`` when it is to be dropped.

    ``text`` is the message before any cleaning, since the line that tells two
    newsletters apart is often one the cleaning removes. An identity not seen
    before gets its feed here, in the source's category and named ``title``.

    A row whose feed something else deleted is taken as removed, so a deletion
    sticks whichever way it was made. Raises ``LookupError`` when the source is
    gone.
    """
    rows = conn.execute(
        "SELECT id, match_text, feed_id, removed_at FROM feed_newsletters "
        "WHERE source_id = ? AND identity = ? ORDER BY LENGTH(match_text) DESC, id",
        (source_id, identity),
    ).fetchall()
    row = next((r for r in rows if _matches(r["match_text"], subject, text)), None)
    if row is None:
        return _add_newsletter(conn, source_id, identity=identity, title=title)
    if row["removed_at"]:
        return None
    if row["feed_id"] is None:
        conn.execute(
            "UPDATE feed_newsletters SET removed_at = ? WHERE id = ?",
            (feeds_db._utc_iso(now), row["id"]),
        )
        return None
    return int(row["feed_id"])


def _matches(match_text: str, subject: str, text: str) -> bool:
    wanted = match_text.casefold()
    return wanted in subject.casefold() or wanted in text.casefold()


def _add_newsletter(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    identity: str,
    title: str,
    match_text: str = "",
) -> int:
    """Store a newsletter and make its feed. Returns the feed's id."""
    source = _require_source(conn, source_id)
    title = title.strip() or identity.partition(":")[2]
    cur = conn.execute(
        "INSERT INTO feed_newsletters(source_id, identity, match_text, title) "
        "VALUES (?, ?, ?, ?) RETURNING id",
        (source_id, identity, match_text, title),
    )
    return _make_feed(conn, source, int(cur.fetchone()["id"]), title)


def _make_feed(
    conn: sqlite3.Connection, source: SourceRecord, newsletter_id: int, title: str,
) -> int:
    """Give a newsletter without a feed a new one, in the source's category."""
    feed_id = feeds_db.upsert_feed(
        conn,
        url=f"{NEWSLETTER_FEED_SCHEME}{newsletter_id}",
        title=title,
        site_url=None,
        source_type=source.provider,
        category_id=source.category_id,
        poll_interval_minutes=default_poll_interval_for(source.provider),
        source_id=source.id,
    )
    conn.execute(
        "UPDATE feed_newsletters SET feed_id = ?, removed_at = NULL WHERE id = ?",
        (feed_id, newsletter_id),
    )
    return feed_id


# -- newsletter operations ----------------------------------------------------
#
# Each raises LookupError for a newsletter that does not exist, and SourceError
# for a change that is refused.


_NEWSLETTER_SELECT = """
    SELECT n.*, f.category_id,
           n.feed_id IS NULL OR n.removed_at IS NOT NULL AS removed,
           (SELECT MAX(COALESCE(e.published_at, e.fetched_at))
            FROM feed_entries e WHERE e.feed_id = n.feed_id) AS last_issue_at
    FROM feed_newsletters n LEFT JOIN feeds f ON f.id = n.feed_id
"""


def list_newsletters(
    conn: sqlite3.Connection, source_id: int | None = None,
) -> list[NewsletterRecord]:
    """The newsletters of one source, or of every source, removed ones too."""
    rows = conn.execute(
        f"{_NEWSLETTER_SELECT} WHERE ? IS NULL OR n.source_id = ? "
        "ORDER BY n.title COLLATE NOCASE, n.id",
        (source_id, source_id),
    ).fetchall()
    return [_row_to_newsletter(r) for r in rows]


def get_newsletter(
    conn: sqlite3.Connection, newsletter_id: int,
) -> NewsletterRecord | None:
    row = conn.execute(f"{_NEWSLETTER_SELECT} WHERE n.id = ?", (newsletter_id,)).fetchone()
    return _row_to_newsletter(row) if row else None


def update_newsletter(
    conn: sqlite3.Connection,
    newsletter_id: int,
    *,
    title: Any = UNCHANGED,
    category_id: Any = UNCHANGED,
) -> NewsletterRecord:
    """Retitle a newsletter's feed or move it to another category.

    What is not named is kept. Newsletters merged into the same feed share the
    result, since it is the feed that has a title and a category.
    """
    newsletter = _require_present(conn, newsletter_id)
    if title is not UNCHANGED:
        title = _checked_title(title)
        conn.execute(
            "UPDATE feeds SET title = ? WHERE id = ?", (title, newsletter.feed_id),
        )
        conn.execute(
            "UPDATE feed_newsletters SET title = ? WHERE feed_id = ?",
            (title, newsletter.feed_id),
        )
    if category_id is not UNCHANGED:
        conn.execute(
            "UPDATE feeds SET category_id = ? WHERE id = ?",
            (category_id, newsletter.feed_id),
        )
    return _require_newsletter(conn, newsletter_id)


def remove_newsletter(
    conn: sqlite3.Connection, newsletter_id: int, *, now: datetime,
) -> None:
    """Delete a newsletter's feed with its entries, and drop its later issues.

    Every newsletter merged into that feed is removed with it. Removing one
    twice keeps the first time.
    """
    newsletter = _require_newsletter(conn, newsletter_id)
    conn.execute(
        "UPDATE feed_newsletters SET removed_at = COALESCE(removed_at, ?), feed_id = NULL "
        "WHERE id = ? OR feed_id = ?",
        (feeds_db._utc_iso(now), newsletter_id, newsletter.feed_id),
    )
    conn.execute("DELETE FROM feeds WHERE id = ?", (newsletter.feed_id,))


def restore_newsletter(conn: sqlite3.Connection, newsletter_id: int) -> int:
    """Give a removed newsletter an empty feed with its last title.

    Returns the feed's id, which is the present one when it was not removed.
    Newsletters that were merged come back one at a time, each with its own.
    """
    newsletter = _require_newsletter(conn, newsletter_id)
    if newsletter.feed_id is not None:
        return newsletter.feed_id
    source = _require_source(conn, newsletter.source_id)
    return _make_feed(conn, source, newsletter_id, newsletter.title)


def merge_newsletter(conn: sqlite3.Connection, newsletter_id: int, *, into: int) -> int:
    """Move a newsletter, with its entries, to the feed of ``into``.

    Returns that feed's id. Whatever was merged into the emptied feed earlier
    moves along, or its next issue would find no feed and count as removed.
    Entry ids do not change, so stars, read state, image rows and the search
    index stay as they are.
    """
    if newsletter_id == into:
        raise SourceError("A newsletter cannot be merged into itself.")
    newsletter = _require_present(conn, newsletter_id)
    target = _require_present(conn, into)
    if newsletter.source_id != target.source_id:
        raise SourceError("Only newsletters under the same label can be merged.")
    if newsletter.feed_id == target.feed_id:
        raise SourceError("These newsletters are already merged.")
    conn.execute(
        "UPDATE feed_newsletters SET feed_id = ?, title = ? WHERE feed_id = ?",
        (target.feed_id, target.title, newsletter.feed_id),
    )
    conn.execute(
        "UPDATE feed_entries SET feed_id = ? WHERE feed_id = ?",
        (target.feed_id, newsletter.feed_id),
    )
    # After the two moves: deleting it takes what still points at it.
    conn.execute("DELETE FROM feeds WHERE id = ?", (newsletter.feed_id,))
    return target.feed_id


def split_newsletter(
    conn: sqlite3.Connection, newsletter_id: int, *, match_text: str, title: str,
) -> int:
    """Send later issues that contain ``match_text`` to a feed of their own.

    Returns the new feed's id. Stored issues stay where they are.
    """
    newsletter = _require_present(conn, newsletter_id)
    match_text = match_text.strip()
    if len(match_text) < MIN_MATCH_TEXT_LENGTH:
        raise SourceError(
            f"The text to look for must have at least {MIN_MATCH_TEXT_LENGTH} characters."
        )
    title = _checked_title(title)
    # Compared here because the table's own constraint is case-sensitive, and
    # matching a message is not.
    siblings = conn.execute(
        "SELECT match_text, title FROM feed_newsletters WHERE source_id = ? AND identity = ?",
        (newsletter.source_id, newsletter.identity),
    ).fetchall()
    for sibling in siblings:
        if sibling["match_text"].casefold() == match_text.casefold():
            raise SourceError(f'This text is already used for "{sibling["title"]}".')
    return _add_newsletter(
        conn, newsletter.source_id,
        identity=newsletter.identity, title=title, match_text=match_text,
    )


def _require_newsletter(conn: sqlite3.Connection, newsletter_id: int) -> NewsletterRecord:
    newsletter = get_newsletter(conn, newsletter_id)
    if newsletter is None:
        raise LookupError(f"newsletter {newsletter_id} does not exist")
    return newsletter


def _require_present(conn: sqlite3.Connection, newsletter_id: int) -> NewsletterRecord:
    newsletter = _require_newsletter(conn, newsletter_id)
    if newsletter.removed:
        raise SourceError(f'"{newsletter.title}" is removed. Restore it first.')
    return newsletter


def _checked_title(title: str) -> str:
    title = title.strip()
    if not title:
        raise SourceError("A newsletter needs a title.")
    return title


def _row_to_newsletter(row: sqlite3.Row) -> NewsletterRecord:
    values = {f.name: row[f.name] for f in fields(NewsletterRecord)}
    values["removed"] = bool(values["removed"])
    return NewsletterRecord(**values)


def _row_to_source(row: sqlite3.Row) -> SourceRecord:
    values = {f.name: row[f.name] for f in fields(SourceRecord)}
    values["skip_transactional"] = bool(values["skip_transactional"])
    return SourceRecord(**values)
