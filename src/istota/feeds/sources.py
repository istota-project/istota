"""Sources: one polled row that makes any number of feeds.

A source (``feed_sources``) is a Gmail label, an address of Istota's that the
user gives out (``provider = 'alias'``) or a folder of a mail account the user
connected (``'imap'``). Each mail feed under it is a row in
``mail_feeds``, which maps an identity read from a message to an ordinary
``feeds`` row, or to "removed". The identity is the message's sender or mailing
list, or the same for all mail when the source makes one feed (``group_by =
'label'``). The reader treats such a feed as any other; ``feeds.source_id`` is
what keeps it out of polling and out of the settings save.

Plain functions over a connection. None of them commits: the caller decides
what is one transaction.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import fields
from datetime import datetime, timedelta
from typing import Any

from istota.feeds import db as feeds_db
from istota.feeds.mail.identity import Identity, label_identity
from istota.feeds.models import (
    ALIAS_SOURCE_SCHEME,
    DEFAULT_SOURCE_POLL_INTERVAL_MINUTES,
    GMAIL_FEED_SCHEME,
    GMAIL_SOURCE_SCHEME,
    GROUP_BY_SENDER,
    IMAP_SOURCE_SCHEME,
    MAX_SOURCE_POLL_INTERVAL_MINUTES,
    MIN_SOURCE_POLL_INTERVAL_MINUTES,
    MAIL_FEED_SCHEME,
    POLL_CLAIM_SECONDS,
    SOURCE_GROUPINGS,
    FetchedItem,
    MailFeedRecord,
    SourceRecord,
    default_poll_interval_for,
    detect_source_type,
    imap_label_id,
    parse_alias_source,
    parse_gmail_source,
    parse_imap_source,
)
from istota.feeds.retention import plan_admission, resolve_max_entries_per_feed


UNCHANGED = feeds_db.UNCHANGED

MIN_MATCH_TEXT_LENGTH = 4

# Anybody who has an address can write to it, each time as somebody else.
MAX_FEEDS_PER_ALIAS = 200


class SourceError(ValueError):
    """A change that was refused. Its text is for the user, and ``field`` the one
    value it is about, where a form can show it beside that."""

    def __init__(self, message: str, *, field: str | None = None):
        super().__init__(message)
        self.field = field


# -- the store ----------------------------------------------------------------


def add_source(
    conn: sqlite3.Connection,
    url: str,
    *,
    category_id: int | None = None,
    poll_interval_minutes: int = DEFAULT_SOURCE_POLL_INTERVAL_MINUTES,
    group_by: str = GROUP_BY_SENDER,
    skip_auth: bool = True,
    skip_transactional: bool = True,
    label_id: str | None = None,
) -> SourceRecord:
    """Store ``gmail:<label>``, ``alias:<name>`` or ``imap:<account id>/<folder>``,
    due now.

    For a label, ``label_id`` is for a caller that has asked Gmail. Without one
    the first poll resolves the name. For an address it is the token that joins
    the two, and there is no source without one. For a folder it is
    :func:`imap_label_id`'s, from a caller that knows the account is the user's.

    Raises ``ValueError`` with text for the user: the parser's for the name,
    :class:`SourceError` for a source already there or an interval out of range.
    """
    settings = (
        category_id, group_by, int(skip_auth), int(skip_transactional), poll_interval_minutes,
    )
    if detect_source_type(url) == "alias":
        name = parse_alias_source(url)
        _check_interval(poll_interval_minutes)
        _check_group_by(group_by)
        _check_alias_name_free(conn, name)
        if not label_id:
            raise SourceError("An address for feeds cannot be added by its name alone.")
        row = _insert_source(
            conn, f"{ALIAS_SOURCE_SCHEME}{name}", "alias", label_id, name, *settings,
        )
        if row is None:
            raise SourceError("This address already has a source.")
        return _row_to_source(row)
    if detect_source_type(url) == "imap":
        account_id, folder = parse_imap_source(url)
        _check_interval(poll_interval_minutes)
        _check_group_by(group_by)
        wanted = imap_label_id(account_id, folder)
        if label_id != wanted:
            raise SourceError("A folder of a mail account cannot be added by its name alone.")
        row = _insert_source(
            conn, f"{IMAP_SOURCE_SCHEME}{account_id}/{folder}", "imap", wanted, folder, *settings,
        )
        if row is None:
            raise SourceError("This folder is already added.", field="folder")
        return _row_to_source(row)

    label = parse_gmail_source(url)
    _check_interval(poll_interval_minutes)
    _check_group_by(group_by)
    if label_id is None:
        known = find_source(conn, url)
        if known is not None:
            raise SourceError(f'This label is already added, as "{known.label_name}".')
    stored_url = f"{GMAIL_SOURCE_SCHEME}{label}"
    if label_id is not None:
        # A label renamed in Gmail gives up its old name to a new label.
        conn.execute(
            "UPDATE OR IGNORE feed_sources SET url = ? || label_name "
            "WHERE url = ? AND label_id != ? AND label_name != ?",
            (GMAIL_SOURCE_SCHEME, stored_url, label_id, label),
        )
    row = _insert_source(conn, stored_url, "gmail", label_id, label, *settings)
    if row is None:
        existing = conn.execute(
            "SELECT label_name FROM feed_sources "
            "WHERE url = ? OR (provider = 'gmail' AND label_id = ?)",
            (stored_url, label_id),
        ).fetchone()
        raise SourceError(f'This label is already added, as "{existing["label_name"]}".')
    return _row_to_source(row)


def _insert_source(conn: sqlite3.Connection, *values: Any) -> sqlite3.Row | None:
    """The new row, or ``None`` when its URL or its ``label_id`` is taken."""
    return conn.execute(
        """
        INSERT INTO feed_sources(
            url, provider, label_id, label_name, category_id,
            group_by, skip_auth, skip_transactional, poll_interval_minutes
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT DO NOTHING
        RETURNING *
        """,
        values,
    ).fetchone()


def _find_alias_source(conn: sqlite3.Connection, name: str) -> SourceRecord | None:
    """By name in any case, which the ``url`` constraint cannot do."""
    for source in list_sources(conn):
        if source.provider == "alias" and source.label_name.casefold() == name.casefold():
            return source
    return None


def _check_alias_name_free(
    conn: sqlite3.Connection, name: str, *, but_for: int | None = None,
) -> None:
    known = _find_alias_source(conn, name)
    if known is not None and known.id != but_for:
        raise SourceError(
            f'There is already an address named "{known.label_name}".', field="name")


def list_sources(conn: sqlite3.Connection) -> list[SourceRecord]:
    rows = conn.execute(
        "SELECT * FROM feed_sources ORDER BY label_name COLLATE NOCASE, id"
    ).fetchall()
    return [_row_to_source(r) for r in rows]


def get_source(conn: sqlite3.Connection, source_id: int) -> SourceRecord | None:
    row = conn.execute("SELECT * FROM feed_sources WHERE id = ?", (source_id,)).fetchone()
    return _row_to_source(row) if row else None


def find_alias_source(conn: sqlite3.Connection, token: str) -> SourceRecord | None:
    """The address source with this token (``alias_mail``)."""
    row = conn.execute(
        "SELECT * FROM feed_sources WHERE provider = 'alias' AND label_id = ?", (token,),
    ).fetchone()
    return _row_to_source(row) if row else None


def _find_folder_source(conn: sqlite3.Connection, label_id: str) -> SourceRecord | None:
    row = conn.execute(
        "SELECT * FROM feed_sources WHERE provider = 'imap' AND label_id = ?", (label_id,),
    ).fetchone()
    return _row_to_source(row) if row else None


def find_source(conn: sqlite3.Connection, url: str) -> SourceRecord | None:
    """The source a URL names. ``gmail:<label>`` is found as it was added, or as
    Gmail calls the label since. ``None`` also for a URL that names nothing."""
    try:
        if detect_source_type(url) == "alias":
            return _find_alias_source(conn, parse_alias_source(url))
        if detect_source_type(url) == "imap":
            return _find_folder_source(conn, imap_label_id(*parse_imap_source(url)))
        label = parse_gmail_source(url)
    except ValueError:
        return None
    row = conn.execute(
        "SELECT * FROM feed_sources "
        "WHERE provider = 'gmail' AND (url = ? OR label_name = ?) "
        "ORDER BY url = ? DESC, id LIMIT 1",
        (f"{GMAIL_SOURCE_SCHEME}{label}", label, f"{GMAIL_SOURCE_SCHEME}{label}"),
    ).fetchone()
    return _row_to_source(row) if row else None


def update_source(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    name: Any = UNCHANGED,
    category_id: Any = UNCHANGED,
    poll_interval_minutes: Any = UNCHANGED,
    group_by: Any = UNCHANGED,
    skip_auth: Any = UNCHANGED,
    skip_transactional: Any = UNCHANGED,
) -> SourceRecord:
    """Change a source's settings; one not named is kept.

    A new category also takes the mail feeds still in the old one. Those the
    user moved elsewhere stay. ``category_id=None`` is no category. A new
    ``group_by`` is for later mail: the feeds there are stay as they are.
    ``name`` is for an address, since a label has the name Gmail gives it, and
    leaves the titles of its feeds alone; ``alias_mail.rename_addresses`` follows. Raises :class:`SourceError` for a
    value that is refused, ``LookupError`` for a source that does not exist.
    """
    source = _require_source(conn, source_id)
    url, label_name = source.url, source.label_name
    if name is not UNCHANGED:
        url, label_name = _checked_rename(conn, source, name)
    if category_id is UNCHANGED:
        category_id = source.category_id
    if poll_interval_minutes is UNCHANGED:
        poll_interval_minutes = source.poll_interval_minutes
    if skip_transactional is UNCHANGED:
        skip_transactional = source.skip_transactional
    if skip_auth is UNCHANGED:
        skip_auth = source.skip_auth
    if group_by is UNCHANGED:
        group_by = source.group_by
    _check_interval(poll_interval_minutes)
    _check_group_by(group_by)
    # IS, not =, since "no category" is NULL.
    conn.execute(
        "UPDATE feeds SET category_id = ? WHERE source_id = ? AND category_id IS ?",
        (category_id, source_id, source.category_id),
    )
    row = conn.execute(
        """
        UPDATE feed_sources
        SET url = ?, label_name = ?, category_id = ?, poll_interval_minutes = ?,
            group_by = ?, skip_auth = ?, skip_transactional = ?
        WHERE id = ?
        RETURNING *
        """,
        (
            url, label_name, category_id, poll_interval_minutes, group_by,
            int(skip_auth), int(skip_transactional), source_id,
        ),
    ).fetchone()
    return _row_to_source(row)


def _checked_rename(
    conn: sqlite3.Connection, source: SourceRecord, name: str,
) -> tuple[str, str]:
    """The URL and the name an address takes."""
    if source.provider == "imap":
        raise SourceError("A folder has the name it has in the mail account.", field="name")
    if source.provider != "alias":
        raise SourceError("A Gmail label is renamed in Gmail.", field="name")
    try:
        name = parse_alias_source(f"{ALIAS_SOURCE_SCHEME}{name}")
    except ValueError as e:
        raise SourceError(str(e), field="name") from None
    _check_alias_name_free(conn, name, but_for=source.id)
    return f"{ALIAS_SOURCE_SCHEME}{name}", name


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
    if minutes > MAX_SOURCE_POLL_INTERVAL_MINUTES:
        raise SourceError(
            "The longest time between two checks is "
            f"{MAX_SOURCE_POLL_INTERVAL_MINUTES // (24 * 60)} days."
        )


def _check_group_by(group_by: str) -> None:
    if group_by not in SOURCE_GROUPINGS:
        raise SourceError(f"Mail is grouped by one of: {', '.join(SOURCE_GROUPINGS)}.")


# -- polling ------------------------------------------------------------------


def sources_due_for_poll(
    conn: sqlite3.Connection, now: datetime | None = None, *, provider: str | None = None,
) -> list[SourceRecord]:
    """The sources a poll may take, as :func:`feeds_db.feeds_due_for_poll`.

    Each provider's poll names itself, so that no source is read, or marked with
    an error, by a poll that is not its own.
    """
    where, params = feeds_db.due_sources_where(now)
    rows = conn.execute(
        f"""
        SELECT * FROM feed_sources
        WHERE {where} AND (? IS NULL OR provider = ?)
        ORDER BY (next_poll_at IS NULL) DESC, next_poll_at ASC, id ASC
        """,
        (*params, provider, provider),
    ).fetchall()
    return [_row_to_source(r) for r in rows]


def make_due(
    conn: sqlite3.Connection, source_id: int | None = None, *, release_claim: bool = True,
) -> list[SourceRecord]:
    """Have the next scheduled run read one source, or every source.

    ``feeds refresh`` releases a claim too: one left by a killed poll would hold
    the source back. The web's "Refresh now" does not, as for a feed, since it
    cannot tell that from a poll still running and would start a second one.
    """
    rows = conn.execute(
        "UPDATE feed_sources SET next_poll_at = NULL, "
        "poll_claimed_until = CASE WHEN ? THEN NULL ELSE poll_claimed_until END "
        "WHERE ? IS NULL OR id = ? RETURNING *",
        (release_claim, source_id, source_id),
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
    where, params = feeds_db.due_sources_where(now)
    until = feeds_db._utc_iso(now + timedelta(seconds=lease_seconds))
    cur = conn.execute(
        f"UPDATE feed_sources SET poll_claimed_until = ? WHERE id = ? AND {where}",
        (until, source_id, *params),
    )
    return bool(cur.rowcount)


def set_mailbox(conn: sqlite3.Connection, source_id: int, mailbox: str) -> None:
    """Record whose mail this is, and start over when it was somebody else's.

    A label id, a history id and the queued message ids all belong to one
    mailbox. ``last_read_at`` stays: it bounds how far back the new start looks.
    For a folder it goes, since nothing of the new account was read, and the
    ``label_id`` stays, since it names Istota's account and not the server's.
    """
    source = _require_source(conn, source_id)
    if source.mailbox and source.mailbox.casefold() != mailbox.casefold():
        emptied = "last_read_at" if source.provider == "imap" else "label_id"
        conn.execute(
            f"UPDATE feed_sources SET {emptied} = NULL, history_id = NULL WHERE id = ?",
            (source_id,),
        )
        clear_queue(conn, source_id)
    conn.execute("UPDATE feed_sources SET mailbox = ? WHERE id = ?", (mailbox, source_id))


def set_label(
    conn: sqlite3.Connection, source_id: int, *, label_id: str | None, label_name: str,
) -> None:
    """Record the label a poll found, or ``None`` when Gmail has none by the name.

    Raises :class:`SourceError` when another source already has that label.
    """
    if label_id is not None and conn.execute(
        "SELECT 1 FROM feed_sources AS s JOIN feed_sources AS other "
        "ON other.provider = s.provider AND other.id <> s.id "
        "WHERE s.id = ? AND other.label_id = ?",
        (source_id, label_id),
    ).fetchone():
        raise SourceError("This label is already added.")
    conn.execute(
        "UPDATE feed_sources SET label_id = ?, label_name = ? WHERE id = ?",
        (label_id, label_name, source_id),
    )


def save_cursor(
    conn: sqlite3.Connection,
    source_id: int,
    history_id: str,
    *,
    finished_at: datetime | None = None,
) -> None:
    """Move the cursor. In one transaction with the ids it says are queued.

    ``finished_at`` is the start of a run that has seen everything there is.
    """
    conn.execute(
        "UPDATE feed_sources SET history_id = ?, last_read_at = COALESCE(?, last_read_at) "
        "WHERE id = ?",
        (history_id, feeds_db._utc_iso(finished_at) if finished_at else None, source_id),
    )


def finish_poll(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    next_poll_at: str,
    last_fetched_at: str | None,
    last_throttled_at: str | None,
    last_error: str | None,
    last_error_reason: str | None,
    error_count: int,
) -> None:
    """Store how a poll went, and give up its claim."""
    conn.execute(
        """
        UPDATE feed_sources
        SET next_poll_at = ?, last_fetched_at = ?, last_throttled_at = ?,
            last_error = ?, last_error_reason = ?, error_count = ?,
            poll_claimed_until = NULL
        WHERE id = ?
        """,
        (
            next_poll_at, last_fetched_at, last_throttled_at,
            last_error, last_error_reason, error_count, source_id,
        ),
    )


# -- the queue ----------------------------------------------------------------


def message_guid(provider: str, message_id: str) -> str:
    return f"{provider}:{message_id}"


def queue_messages(
    conn: sqlite3.Connection, source_id: int, message_ids: Iterable[str], *, now: datetime,
) -> int:
    """Write down messages to be fetched. Returns how many were not there yet.

    One already stored in any of the source's feeds is left out, since Gmail
    may name a message again.
    """
    provider = _require_source(conn, source_id).provider
    return sum(
        _queue(conn, source_id, message_guid(provider, message_id), message_id, None, now=now)
        for message_id in message_ids
    )


def queue_mail(
    conn: sqlite3.Connection, source_id: int, message_id: str, payload: bytes, *, now: datetime,
) -> bool:
    """Write down a message whole, for a source that cannot fetch it again.

    ``message_id`` is ``mail_items.message_key``'s. ``False`` when the message is
    queued or stored already, so a delivery that is tried again makes one post.
    """
    provider = _require_source(conn, source_id).provider
    return bool(_queue(
        conn, source_id, message_guid(provider, message_id), message_id, payload, now=now,
    ))


def _queue(
    conn: sqlite3.Connection, source_id: int, guid: str, message_id: str,
    payload: bytes | None, *, now: datetime,
) -> int:
    return conn.execute(
        """
        INSERT OR IGNORE INTO feed_source_queue(source_id, message_id, queued_at, payload)
        SELECT ?, ?, ?, ?
        WHERE NOT EXISTS (
            SELECT 1 FROM feeds f JOIN feed_entries e ON e.feed_id = f.id
            WHERE f.source_id = ? AND e.guid = ?
        )
        """,
        (source_id, message_id, feeds_db._utc_iso(now), payload, source_id, guid),
    ).rowcount


def clear_queue(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute("DELETE FROM feed_source_queue WHERE source_id = ?", (source_id,))


def is_stored(conn: sqlite3.Connection, source_id: int, guid: str) -> bool:
    """Whether any of the source's feeds has the message."""
    return conn.execute(
        "SELECT 1 FROM feeds f JOIN feed_entries e ON e.feed_id = f.id "
        "WHERE f.source_id = ? AND e.guid = ?",
        (source_id, guid),
    ).fetchone() is not None


def count_queued(conn: sqlite3.Connection, source_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM feed_source_queue WHERE source_id = ?", (source_id,),
    ).fetchone()[0]


def queued_payload(conn: sqlite3.Connection, source_id: int, message_id: str) -> bytes | None:
    """What :func:`queue_mail` stored for a message still queued."""
    row = conn.execute(
        "SELECT payload FROM feed_source_queue WHERE source_id = ? AND message_id = ?",
        (source_id, message_id),
    ).fetchone()
    return row["payload"] if row else None


def next_queued(conn: sqlite3.Connection, source_id: int, *, limit: int) -> list[str]:
    """The messages to read next: those that failed before come last."""
    rows = conn.execute(
        "SELECT message_id FROM feed_source_queue WHERE source_id = ? "
        "ORDER BY attempts, queued_at, message_id LIMIT ?",
        (source_id, limit),
    ).fetchall()
    return [row["message_id"] for row in rows]


def has_untried(conn: sqlite3.Connection, source_id: int) -> bool:
    """Whether a message waits that no run has failed to read."""
    return conn.execute(
        "SELECT 1 FROM feed_source_queue WHERE source_id = ? AND attempts = 0 LIMIT 1",
        (source_id,),
    ).fetchone() is not None


def requeue_last(
    conn: sqlite3.Connection, source_id: int, message_ids: Iterable[str], *, now: datetime,
) -> None:
    """Put messages behind the others, with no attempt counted."""
    conn.executemany(
        "UPDATE feed_source_queue SET queued_at = ? WHERE source_id = ? AND message_id = ?",
        [(feeds_db._utc_iso(now), source_id, message_id) for message_id in message_ids],
    )


def take_queued(conn: sqlite3.Connection, source_id: int, message_id: str) -> bool:
    """Take a message off the queue. ``False`` when another poll already has."""
    cur = conn.execute(
        "DELETE FROM feed_source_queue WHERE source_id = ? AND message_id = ?",
        (source_id, message_id),
    )
    return bool(cur.rowcount)


_SKIP_COUNTERS = {
    "auth": "skipped_auth",
    "transactional": "skipped_transactional",
    "unreadable": "skipped_unreadable",
}


def count_skipped(conn: sqlite3.Connection, source_id: int, kind: str) -> None:
    """Add one to the count of mail that was not stored, by why."""
    column = _SKIP_COUNTERS[kind]
    conn.execute(
        f"UPDATE feed_sources SET {column} = {column} + 1 WHERE id = ?", (source_id,),
    )


def count_failed_attempt(
    conn: sqlite3.Connection, source_id: int, message_id: str, *, max_attempts: int,
) -> None:
    """Put a message that could not be read behind the others, or give it up."""
    row = conn.execute(
        "UPDATE feed_source_queue SET attempts = attempts + 1 "
        "WHERE source_id = ? AND message_id = ? RETURNING attempts",
        (source_id, message_id),
    ).fetchone()
    if row is not None and row["attempts"] >= max_attempts:
        take_queued(conn, source_id, message_id)
        count_skipped(conn, source_id, "unreadable")


def store_message(
    conn: sqlite3.Connection, feed_id: int, item: FetchedItem, *, now: datetime,
) -> int:
    """Store one message in the feed :func:`route_identity` gave. Returns how many are new.

    The feed's observation marker and the entry's get the same time, which is
    what the retention rules read (``retention.py``).
    """
    stamp = feeds_db._utc_iso(now)
    admitted = plan_admission(
        conn, feed_id, [item], max_entries_per_feed=resolve_max_entries_per_feed(conn),
    )
    new = feeds_db.insert_entries(
        conn, feed_id,
        [feeds_db.entry_record(feed_id, i, fetched_at=stamp) for i in admitted],
    )
    conn.execute("UPDATE feeds SET last_items_seen_at = ? WHERE id = ?", (stamp, feed_id))
    return new


# -- mail feeds --------------------------------------------------------------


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
    kinds of mail apart is often one the cleaning removes. An identity not seen
    before gets its feed here, in the source's category and named ``title``.
    Past :data:`MAX_FEEDS_PER_ALIAS`, one not seen before at an address goes to
    one feed for all such mail instead.

    A row whose feed something else deleted is taken as removed, so a deletion
    sticks whichever way it was made. Raises ``LookupError`` when the source is
    gone.
    """
    rows = conn.execute(
        "SELECT id, match_text, feed_id, removed_at FROM mail_feeds "
        "WHERE source_id = ? AND identity = ? ORDER BY LENGTH(match_text) DESC, id",
        (source_id, identity),
    ).fetchall()
    row = next((r for r in rows if _matches(r["match_text"], subject, text)), None)
    if row is None:
        rest = _rest_identity(conn, source_id)
        if rest is not None and rest.value != identity:
            return route_identity(
                conn, source_id, identity=rest.value, title=rest.title,
                subject=subject, text=text, now=now,
            )
        return _add_mail_feed(conn, source_id, identity=identity, title=title)
    if row["removed_at"]:
        return None
    if row["feed_id"] is None:
        conn.execute(
            "UPDATE mail_feeds SET removed_at = ? WHERE id = ?",
            (feeds_db._utc_iso(now), row["id"]),
        )
        return None
    return int(row["feed_id"])


def _rest_identity(conn: sqlite3.Connection, source_id: int) -> Identity | None:
    """Where mail of an unknown sender goes once an address has all the feeds it
    may have, removed ones included; ``None`` while it may have more."""
    source = _require_source(conn, source_id)
    if source.provider != "alias":
        return None
    feeds = conn.execute(
        "SELECT COUNT(*) FROM mail_feeds WHERE source_id = ?", (source_id,),
    ).fetchone()[0]
    return label_identity(source.label_name) if feeds >= MAX_FEEDS_PER_ALIAS else None


def _matches(match_text: str, subject: str, text: str) -> bool:
    wanted = match_text.casefold()
    return wanted in subject.casefold() or wanted in text.casefold()


def _add_mail_feed(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    identity: str,
    title: str,
    match_text: str = "",
) -> int:
    """Store a mail feed and make its feed. Returns the feed's id."""
    source = _require_source(conn, source_id)
    title = title.strip() or identity.partition(":")[2]
    cur = conn.execute(
        "INSERT INTO mail_feeds(source_id, identity, match_text, title) "
        "VALUES (?, ?, ?, ?) RETURNING id",
        (source_id, identity, match_text, title),
    )
    return _make_feed(conn, source, int(cur.fetchone()["id"]), title)


def _make_feed(
    conn: sqlite3.Connection, source: SourceRecord, mail_feed_id: int, title: str,
) -> int:
    """Give a mail feed without a feed a new one, in the source's category."""
    scheme = GMAIL_FEED_SCHEME if source.provider == "gmail" else MAIL_FEED_SCHEME
    feed_id = feeds_db.upsert_feed(
        conn,
        url=f"{scheme}{mail_feed_id}",
        title=title,
        site_url=None,
        source_type=source.provider,
        category_id=source.category_id,
        poll_interval_minutes=default_poll_interval_for(source.provider),
        source_id=source.id,
    )
    conn.execute(
        "UPDATE mail_feeds SET feed_id = ?, removed_at = NULL WHERE id = ?",
        (feed_id, mail_feed_id),
    )
    return feed_id


# -- mail feed operations ----------------------------------------------------
#
# Each raises LookupError for a mail feed that does not exist, and SourceError
# for a change that is refused.


_MAIL_FEED_SELECT = """
    SELECT n.*, f.category_id,
           n.feed_id IS NULL OR n.removed_at IS NOT NULL AS removed,
           (SELECT MAX(COALESCE(e.published_at, e.fetched_at))
            FROM feed_entries e WHERE e.feed_id = n.feed_id) AS last_post_at
    FROM mail_feeds n LEFT JOIN feeds f ON f.id = n.feed_id
"""


def list_mail_feeds(
    conn: sqlite3.Connection, source_id: int | None = None,
) -> list[MailFeedRecord]:
    """The mail feeds of one source, or of every source, removed ones too."""
    rows = conn.execute(
        f"{_MAIL_FEED_SELECT} WHERE ? IS NULL OR n.source_id = ? "
        "ORDER BY n.title COLLATE NOCASE, n.id",
        (source_id, source_id),
    ).fetchall()
    return [_row_to_mail_feed(r) for r in rows]


def get_mail_feed(
    conn: sqlite3.Connection, mail_feed_id: int,
) -> MailFeedRecord | None:
    row = conn.execute(f"{_MAIL_FEED_SELECT} WHERE n.id = ?", (mail_feed_id,)).fetchone()
    return _row_to_mail_feed(row) if row else None


def update_mail_feed(
    conn: sqlite3.Connection,
    mail_feed_id: int,
    *,
    title: Any = UNCHANGED,
    category_id: Any = UNCHANGED,
) -> MailFeedRecord:
    """Retitle a mail feed's feed or move it to another category.

    What is not named is kept. Mail feeds merged into the same feed share the
    result, since it is the feed that has a title and a category.
    """
    mail_feed = _require_present(conn, mail_feed_id)
    if title is not UNCHANGED:
        title = _checked_title(title)
        conn.execute(
            "UPDATE feeds SET title = ? WHERE id = ?", (title, mail_feed.feed_id),
        )
        conn.execute(
            "UPDATE mail_feeds SET title = ? WHERE feed_id = ?",
            (title, mail_feed.feed_id),
        )
    if category_id is not UNCHANGED:
        conn.execute(
            "UPDATE feeds SET category_id = ? WHERE id = ?",
            (category_id, mail_feed.feed_id),
        )
    return _require_mail_feed(conn, mail_feed_id)


def remove_mail_feed(
    conn: sqlite3.Connection, mail_feed_id: int, *, now: datetime,
) -> None:
    """Delete a mail feed's feed with its entries, and drop its later mail.

    Every mail feed merged into that feed is removed with it. Removing one
    twice keeps the first time.
    """
    mail_feed = _require_mail_feed(conn, mail_feed_id)
    conn.execute(
        "UPDATE mail_feeds SET removed_at = COALESCE(removed_at, ?), feed_id = NULL "
        "WHERE id = ? OR feed_id = ?",
        (feeds_db._utc_iso(now), mail_feed_id, mail_feed.feed_id),
    )
    conn.execute("DELETE FROM feeds WHERE id = ?", (mail_feed.feed_id,))


def restore_mail_feed(conn: sqlite3.Connection, mail_feed_id: int) -> int:
    """Give a removed mail feed an empty feed with its last title.

    Returns the feed's id, which is the present one when it was not removed.
    Mail feeds that were merged come back one at a time, each with its own.
    """
    mail_feed = _require_mail_feed(conn, mail_feed_id)
    if mail_feed.feed_id is not None:
        return mail_feed.feed_id
    source = _require_source(conn, mail_feed.source_id)
    return _make_feed(conn, source, mail_feed_id, mail_feed.title)


def merge_mail_feed(conn: sqlite3.Connection, mail_feed_id: int, *, into: int) -> int:
    """Move a mail feed, with its entries, to the feed of ``into``.

    Returns that feed's id. Whatever was merged into the emptied feed earlier
    moves along, or its next mail would find no feed and count as removed.
    Entry ids do not change, so stars, read state, image rows and the search
    index stay as they are.
    """
    if mail_feed_id == into:
        raise SourceError("A feed cannot be merged into itself.")
    mail_feed = _require_present(conn, mail_feed_id)
    target = _require_present(conn, into)
    if mail_feed.source_id != target.source_id:
        raise SourceError("Only feeds of the same label, address or folder can be merged.")
    if mail_feed.feed_id == target.feed_id:
        raise SourceError("These feeds are already merged.")
    conn.execute(
        "UPDATE mail_feeds SET feed_id = ?, title = ? WHERE feed_id = ?",
        (target.feed_id, target.title, mail_feed.feed_id),
    )
    conn.execute(
        "UPDATE feed_entries SET feed_id = ? WHERE feed_id = ?",
        (target.feed_id, mail_feed.feed_id),
    )
    # After the two moves: deleting it takes what still points at it.
    conn.execute("DELETE FROM feeds WHERE id = ?", (mail_feed.feed_id,))
    return target.feed_id


def split_mail_feed(
    conn: sqlite3.Connection, mail_feed_id: int, *, match_text: str, title: str,
) -> int:
    """Send later mail that contains ``match_text`` to a feed of its own.

    Returns the new feed's id. What is stored stays where it is.
    """
    mail_feed = _require_present(conn, mail_feed_id)
    # As the text of a message is, which it is looked for in.
    match_text = " ".join(match_text.split())
    if len(match_text) < MIN_MATCH_TEXT_LENGTH:
        raise SourceError(
            f"The text to look for must have at least {MIN_MATCH_TEXT_LENGTH} characters."
        )
    title = _checked_title(title)
    # Compared here because the table's own constraint is case-sensitive, and
    # matching a message is not.
    siblings = conn.execute(
        "SELECT match_text, title FROM mail_feeds WHERE source_id = ? AND identity = ?",
        (mail_feed.source_id, mail_feed.identity),
    ).fetchall()
    for sibling in siblings:
        if sibling["match_text"].casefold() == match_text.casefold():
            raise SourceError(f'This text is already used for "{sibling["title"]}".')
    return _add_mail_feed(
        conn, mail_feed.source_id,
        identity=mail_feed.identity, title=title, match_text=match_text,
    )


def _require_mail_feed(conn: sqlite3.Connection, mail_feed_id: int) -> MailFeedRecord:
    mail_feed = get_mail_feed(conn, mail_feed_id)
    if mail_feed is None:
        raise LookupError(f"mail feed {mail_feed_id} does not exist")
    return mail_feed


def _require_present(conn: sqlite3.Connection, mail_feed_id: int) -> MailFeedRecord:
    mail_feed = _require_mail_feed(conn, mail_feed_id)
    if mail_feed.removed:
        raise SourceError(f'"{mail_feed.title}" is removed. Restore it first.')
    return mail_feed


def _checked_title(title: str) -> str:
    title = title.strip()
    if not title:
        raise SourceError("A feed needs a title.")
    return title


def _row_to_mail_feed(row: sqlite3.Row) -> MailFeedRecord:
    values = {f.name: row[f.name] for f in fields(MailFeedRecord)}
    values["removed"] = bool(values["removed"])
    return MailFeedRecord(**values)


def _row_to_source(row: sqlite3.Row) -> SourceRecord:
    values = {f.name: row[f.name] for f in fields(SourceRecord)}
    values["skip_auth"] = bool(values["skip_auth"])
    values["skip_transactional"] = bool(values["skip_transactional"])
    return SourceRecord(**values)
