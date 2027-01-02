"""Mail as feed entries: what every source of mail does with a message it has read.

A provider finds its messages, fetches them and asks ``is_auth_mail``.
:func:`read_mail` then filters, cleans and names one message, writing nothing,
and :func:`settle` stores what came of it. Neither knows where it came from.
Around them is what the polls have in common: the clock, the claims, the
transaction and the limits of a run, and for the two that ask a server,
:func:`drain` and :func:`finish`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import sqlite3
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Literal

from istota.feeds import sources
from istota.feeds.image_urls import extract_images, image_identity, stored_fields
from istota.feeds.mail.identity import (
    Headers, Identity, label_identity, mail_identity, skip_reason,
)
from istota.feeds.models import (
    DEFAULT_BACKOFF_MAX_MINUTES, DEFAULT_JITTER_FRACTION, GROUP_BY_LABEL, FetchedItem,
    SourcePollResult, SourceRecord,
)
from istota.feeds.poller import _backoff_interval, _rate_limit_interval, _schedule
from istota.reading.clean import MAX_INPUT_CHARS
from istota.reading.profiles import NEWSLETTER
from istota.reading.render import Body, Options, render
from istota.reading.sanitize import sanitize_html

logger = logging.getLogger("istota.feeds.mail")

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
    only: Collection[int] | None = None,
) -> Iterator[int]:
    """Claim a provider's due sources one by one, until ``stop`` says so.

    ``only`` is the ids to take, when not all.
    """
    for due in sources.sources_due_for_poll(conn, clock(), provider=provider):
        if only is not None and due.id not in only:
            continue
        if stop():
            return
        with transaction(conn):
            claimed = sources.claim_source_for_poll(conn, due.id, now=clock())
        if claimed:
            yield due.id


class SourceGone(Exception):
    """The user removed the source while it was being polled."""


class PollFailed(Exception):
    """The poll of this source ends here. ``reason`` is a key of its provider's texts."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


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
    reading = render(Body(html, text), Options(
        NEWSLETTER,
        subject=subject,
        own_address=own_address,
        list_post=(headers.get("list-post") or [None])[0],
    ))
    body = stored_fields(reading.html)
    by_label = source.group_by == GROUP_BY_LABEL
    author = " ".join(sender_name.split())
    return Issue(
        identity=label_identity(source.label_name) if by_label else mail_identity(headers, reading.text),
        item=FetchedItem(
            guid=guid,
            title=" ".join(subject.split()),
            url=reading.web_url or fallback_url,
            # The one place the sender shows when the feed is not theirs alone.
            author=author or (sender if by_label else None) or None,
            content_html=body.content_html,
            content_text=body.content_text,
            image_urls=body.image_urls,
            published_at=received_at,
        ),
        text=reading.text,
    )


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
    # A server that numbered its mail anew names it all again, and the source may
    # have been regrouped since, where the unique guid of one feed does not hold.
    # Asked before the mail is routed, which can make a feed.
    if sources.is_stored(conn, source_id, read.item.guid):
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
        # Sanitized again for the blank lines the last one left on top.
        body = stored_fields(sanitize_html(item.content_html))
        item = replace(
            item, content_html=body.content_html, content_text=body.content_text,
            image_urls=body.image_urls,
        )
    return item


# -- a source whose server is asked for each message --------------------------


# What a message that was not read says about the rest of the run: nothing; maybe
# that the server fails; that the run is over; that the connection is gone, and
# perhaps because of this message.
Failure = Literal["message", "unclear", "over", "lost"]


def drain(
    conn: sqlite3.Connection,
    source: SourceRecord,
    result: SourcePollResult,
    *,
    read: Callable[[str], Issue | NoIssue],
    judge: Callable[[Exception], tuple[Failure, str]],
    clock: Callable[[], datetime],
    stop: Callable[[], bool],
    limit: int,
) -> None:
    """Read this run's share of the queue, adding what is new to ``result``.

    ``read`` fetches and cleans one message and writes nothing. ``judge`` says
    what its exception means, and names it for the log.

    A message that cannot be read goes behind the others and is tried again in
    a later run. Raises when it is the server, or the sign-in check, that failed.

    An "unclear" failure can be either. The next message tells: when the server
    answers for any message of the run, the failure was the message's own, and
    two failures in a row are an outage. A run in which it answered for none
    counts against no message, but sends the two behind the others, or a pair
    that always fails would be the start of every run.

    A "lost" connection ends the run and counts against the message it was lost
    on. The server had answered in this run, and a message it always hangs up on
    would otherwise never be given up.
    """
    answered = False
    unclear: list[str] = []

    def count_failed(message_ids: list[str]) -> None:
        with transaction(conn):
            current_source(conn, source.id)
            for failed in message_ids:
                sources.count_failed_attempt(
                    conn, source.id, failed, max_attempts=MAX_MESSAGE_ATTEMPTS,
                )

    def put_last(message_ids: list[str]) -> None:
        with transaction(conn):
            current_source(conn, source.id)
            sources.requeue_last(conn, source.id, message_ids, now=clock())

    def settle_unclear() -> None:
        if answered and unclear:
            logger.warning(
                "feeds: source_id=%s the server did not give %d message(s)",
                source.id, len(unclear),
            )
            count_failed(unclear)
        elif unclear:
            put_last(unclear)
        unclear.clear()

    unavailable: Exception | None = None
    for message_id in sources.next_queued(conn, source.id, limit=limit):
        if stop():
            break
        try:
            found = read(message_id)
            with transaction(conn):
                current_source(conn, source.id)
                result.new_entries += settle(conn, source.id, message_id, found, now=clock())
        except (PollFailed, SourceGone, sqlite3.Error):
            raise
        except Exception as e:  # noqa: BLE001 — one message, not the source
            failure, named = judge(e)
            if failure == "unclear":
                unavailable = e
                unclear.append(message_id)
                if len(unclear) == 2:
                    settle_unclear()
                    raise
                continue
            if failure == "lost":
                settle_unclear()
                count_failed([message_id])
                raise
            if failure == "over":
                raise
            logger.warning(
                "feeds: source_id=%s a message could not be read: %s", source.id, named,
            )
            count_failed([message_id])
        answered = True
        settle_unclear()
    settle_unclear()
    if unavailable is not None and not answered:
        raise unavailable


def finish(
    conn: sqlite3.Connection,
    result: SourcePollResult,
    *,
    now: datetime,
    texts: Mapping[str, str],
    access_reasons: Collection[str],
) -> None:
    """Store the outcome and the next poll time, and release the claim.

    ``texts`` is what the user reads for each reason. One of ``access_reasons``
    is the user's to put right, and not an error.
    """
    if result.reason or result.rate_limited:
        logger.info(
            "feeds: source_id=%s not read: %s", result.source_id, result.reason or "rate limited",
        )
    rng = random.Random()

    def after(minutes: float) -> str:
        return _schedule(now, minutes, DEFAULT_JITTER_FRACTION, rng)

    with transaction(conn):
        # Read again: the user may have changed the interval in the meantime.
        source = current_source(conn, result.source_id)
        # One that failed waits for the usual interval: its next try is worth
        # more once some time has passed.
        if sources.has_untried(conn, source.id):
            result.more = True
        interval = source.poll_interval_minutes
        error, reason, errors = source.last_error, source.last_error_reason, source.error_count
        fetched_at, throttled_at = source.last_fetched_at, source.last_throttled_at
        if result.rate_limited:
            # As for a feed: a 429 says nothing about an earlier error.
            throttled_at = now.isoformat()
            next_poll_at = after(_rate_limit_interval(interval, None))
        elif result.reason:
            reason = result.reason
            error = texts[reason].format(label=source.label_name)
            if reason in access_reasons:
                next_poll_at = after(interval)
            else:
                errors += 1
                next_poll_at = after(
                    _backoff_interval(interval, errors, DEFAULT_BACKOFF_MAX_MINUTES)
                )
        else:
            error, reason, errors, throttled_at = None, None, 0, None
            fetched_at = now.isoformat()
            next_poll_at = fetched_at if result.more else after(interval)
        sources.finish_poll(
            conn, source.id, next_poll_at=next_poll_at, last_fetched_at=fetched_at,
            last_throttled_at=throttled_at, last_error=error, last_error_reason=reason,
            error_count=errors,
        )
