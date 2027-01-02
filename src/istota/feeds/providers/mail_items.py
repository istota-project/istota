"""Mail as feed entries: what every source of mail does with a message it has read.

A provider finds its messages, fetches them and asks ``is_auth_mail``.
:func:`read_mail` then filters, cleans and names one message, writing nothing,
and :func:`settle` stores what came of it. Neither knows where it came from.
Around them is what the polls have in common: the clock, the claims, the
transaction and the limits of a run.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from istota.feeds import sources
from istota.feeds.mail.clean import MAX_INPUT_CHARS, Cleaned, clean_mail
from istota.feeds.mail.identity import (
    Headers, Identity, label_identity, mail_identity, skip_reason,
)
from istota.feeds.models import GROUP_BY_LABEL, FetchedItem, SourceRecord
from istota.feeds.poller import BodyFields, body_fields
from istota.feeds.sanitize import extract_images, image_identity

# How many earlier posts, and how many pictures at the top of each, tell a logo.
LOGO_POSTS = 10
LOGO_PICTURES = 3

MAX_MESSAGES_PER_RUN = 50
MAX_MESSAGE_ATTEMPTS = 3

# What the cleaning reads of a body. HTML over it is not read at all.
MAX_BODY_CHARS = MAX_INPUT_CHARS


def message_key(message_id: str, date: str, subject: str) -> str:
    """What tells a message from every other, from its headers, for a source
    whose server has no lasting id for it.

    Not by ``Message-ID`` alone, which some senders repeat.
    """
    parts = [" ".join(value.split()) for value in (message_id, date, subject)]
    # As JSON the three cannot run into each other, and any character will do.
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


def run_clock(now: datetime) -> Callable[[], datetime]:
    """The time as a run goes on, in UTC, counted from ``now``."""
    if now.tzinfo is None:
        raise ValueError("a poll of sources requires a timezone-aware `now`")
    now, started = now.astimezone(timezone.utc), time.monotonic()
    return lambda: now + timedelta(seconds=time.monotonic() - started)


def past(deadline: float | None) -> bool:
    """Whether a ``time.monotonic()`` value has gone by."""
    return deadline is not None and time.monotonic() >= deadline


def claimed_sources(
    conn: sqlite3.Connection,
    provider: str,
    *,
    clock: Callable[[], datetime],
    stop: Callable[[], bool],
) -> Iterator[int]:
    """Claim a provider's due sources one by one, until ``stop`` says so."""
    for due in sources.sources_due_for_poll(conn, clock(), provider=provider):
        if stop():
            return
        with transaction(conn):
            claimed = sources.claim_source_for_poll(conn, due.id, now=clock())
        if claimed:
            yield due.id


class SourceGone(Exception):
    """The user removed the source while it was being polled."""


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, holding the lock from its first read on."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def current_source(conn: sqlite3.Connection, source_id: int) -> SourceRecord:
    source = sources.get_source(conn, source_id)
    if source is None:
        raise SourceGone
    return source


@dataclass(frozen=True)
class Issue:
    identity: Identity
    item: FetchedItem
    # The message before any cleaning, for a split's phrase.
    text: str


@dataclass(frozen=True)
class NoIssue:
    # Which count it goes to; None for a message that is simply not there.
    skipped: str | None = None


def read_mail(
    source: SourceRecord,
    *,
    guid: str,
    headers: Headers,
    subject: str,
    sender: str,
    sender_name: str,
    html: str,
    text: str,
    received_at: str | None,
    own_address: str,
    fallback_url: str | None = None,
) -> Issue | NoIssue:
    """Filter and clean one message. Writes nothing.

    The caller has asked ``is_auth_mail`` already: that is the one filter no
    setting turns off, and it needs the message's marks. ``own_address`` is the
    address the mail was sent to, which the cleaning takes out of its links.
    ``fallback_url`` is the post's link when the mail names no page of its own.
    """
    skipped = skip_reason(
        headers, skip_auth=source.skip_auth, skip_transactional=source.skip_transactional,
    )
    if skipped:
        return NoIssue(skipped)
    cleaned, body = _clean(
        html, text, own_address=own_address, subject=subject,
        list_post=(headers.get("list-post") or [None])[0],
    )
    by_label = source.group_by == GROUP_BY_LABEL
    author = " ".join(sender_name.split())
    return Issue(
        identity=label_identity(source.label_name) if by_label else mail_identity(headers, cleaned.text),
        item=FetchedItem(
            guid=guid,
            title=" ".join(subject.split()),
            url=cleaned.web_url or fallback_url,
            # The one place the sender shows when the feed is not theirs alone.
            author=author or (sender if by_label else None) or None,
            content_html=body.content_html,
            content_text=body.content_text,
            image_urls=body.image_urls,
            published_at=received_at,
        ),
        text=cleaned.text,
    )


def _clean(
    html: str, text: str, *, own_address: str, subject: str, list_post: str | None,
) -> tuple[Cleaned, BodyFields]:
    """The one place a mail's body is cleaned, and what of it is stored."""
    cleaned = clean_mail(
        html, text, own_address=own_address, subject=subject, list_post=list_post,
    )
    return cleaned, body_fields(cleaned.html)


def settle(
    conn: sqlite3.Connection,
    source_id: int,
    message_id: str,
    read: Issue | NoIssue,
    *,
    now: datetime,
) -> int:
    """Take the message off the queue and store it, in the caller's transaction."""
    if not sources.take_queued(conn, source_id, message_id):
        return 0
    if isinstance(read, NoIssue):
        if read.skipped:
            sources.count_skipped(conn, source_id, read.skipped)
        return 0
    feed_id = sources.route_identity(
        conn, source_id, identity=read.identity.value, title=read.identity.title,
        subject=read.item.title or "", text=read.text, now=now,
    )
    if feed_id is None:
        return 0
    return sources.store_message(conn, feed_id, _without_logo(conn, feed_id, read.item), now=now)


def _without_logo(conn: sqlite3.Connection, feed_id: int, item: FetchedItem) -> FetchedItem:
    """Take out a picture on top that the feed's other posts have on top too.

    That is a logo or a sponsor, and the next picture is the one to show. The
    first post of a feed keeps its logo, having nothing to be compared with.
    """
    shown: set[str] = set()
    for row in conn.execute(
        "SELECT image_urls, content_html FROM feed_entries "
        "WHERE feed_id = ? AND guid != ? ORDER BY id DESC LIMIT ?",
        (feed_id, item.guid, LOGO_POSTS),
    ):
        # Only from the top: a list of earlier posts further down has their pictures.
        on_top = json.loads(row["image_urls"] or "[]") + extract_images(row["content_html"])
        shown.update(image_identity(url) for url in on_top[:LOGO_PICTURES])
    for _ in range(LOGO_PICTURES):
        if not item.image_urls or image_identity(item.image_urls[0]) not in shown:
            break
        body = body_fields(item.content_html)
        item = replace(
            item, content_html=body.content_html, content_text=body.content_text,
            image_urls=body.image_urls,
        )
    return item
