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

from istota.feeds import db as feeds_db
from istota.feeds.models import (
    DEFAULT_SOURCE_POLL_INTERVAL_MINUTES,
    GMAIL_SOURCE_SCHEME,
    MIN_SOURCE_POLL_INTERVAL_MINUTES,
    NEWSLETTER_FEED_SCHEME,
    POLL_CLAIM_SECONDS,
    SourceRecord,
    default_poll_interval_for,
    parse_gmail_source,
)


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
    if poll_interval_minutes < MIN_SOURCE_POLL_INTERVAL_MINUTES:
        raise SourceError(
            "The shortest time between two checks is "
            f"{MIN_SOURCE_POLL_INTERVAL_MINUTES} minutes."
        )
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


def delete_source(conn: sqlite3.Connection, source_id: int) -> bool:
    """Remove a source with its feeds, their entries and its queue, by cascade."""
    cur = conn.execute("DELETE FROM feed_sources WHERE id = ?", (source_id,))
    return bool(cur.rowcount)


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
    conn: sqlite3.Connection, source_id: int, *, identity: str, title: str,
) -> int:
    """Store a newsletter and make its feed. Returns the feed's id."""
    source = get_source(conn, source_id)
    if source is None:
        raise LookupError(f"feed source {source_id} does not exist")
    title = title.strip() or identity.partition(":")[2]
    newsletter_id = conn.execute(
        "INSERT INTO feed_newsletters(source_id, identity, title) VALUES (?, ?, ?)",
        (source_id, identity, title),
    ).lastrowid
    feed_id = feeds_db.upsert_feed(
        conn,
        url=f"{NEWSLETTER_FEED_SCHEME}{newsletter_id}",
        title=title,
        site_url=None,
        source_type=source.provider,
        category_id=source.category_id,
        poll_interval_minutes=default_poll_interval_for(source.provider),
        source_id=source_id,
    )
    conn.execute(
        "UPDATE feed_newsletters SET feed_id = ? WHERE id = ?", (feed_id, newsletter_id),
    )
    return feed_id


def _row_to_source(row: sqlite3.Row) -> SourceRecord:
    values = {f.name: row[f.name] for f in fields(SourceRecord)}
    values["skip_transactional"] = bool(values["skip_transactional"])
    return SourceRecord(**values)
