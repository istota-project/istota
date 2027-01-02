"""Gmail labels as sources: one poll finds a label's new mail and stores each
message in the feed it belongs to.

A poll has two halves. :func:`discover` writes the ids of new messages to a
queue and moves the source's cursor in the same transaction, so the cursor only
ever says "these are written down". :func:`drain` reads the queued messages one
at a time. A run that stops halfway loses nothing.

Rules that hold throughout:

* **Only reads.** The token may be one that can also send, because Google does
  not narrow a full grant. ``tests/test_feeds_gmail.py`` holds which functions
  of ``gmail_api`` this module may name.
* **Nothing is locked while the network or the cleaning runs.** Each write is
  its own short transaction, :func:`_transaction`.
* **A message is stored only once it is known not to be Istota's own sign-in
  mail.** When that cannot be asked, nothing is stored.
* **No subject, sender, address or link in a log line or an error.** An
  exception's own text can hold one, so only its type is logged.
"""

from __future__ import annotations

import json
import logging
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import httpx

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.gmail_access import (
    ACCESS_REASONS, ERROR_TEXTS, failure_reason, own_labels,
)
from istota.feeds.image_urls import extract_images, image_identity, stored_fields
from istota.feeds.models import (
    DEFAULT_BACKOFF_MAX_MINUTES,
    DEFAULT_JITTER_FRACTION,
    GROUP_BY_LABEL,
    FeedsContext,
    FetchedItem,
    SourcePollResult,
    SourceRecord,
)
from istota.feeds.mail.identity import (
    Identity, label_identity, mail_identity, skip_reason,
)
from istota.feeds.poller import _backoff_interval, _rate_limit_interval, _schedule
from istota.mail import gmail_api
from istota.mail.gmail_message import gmail_full_email, gmail_headers, label_named
from istota.mail.marks import is_auth_mail
from istota.reading.profiles import NEWSLETTER
from istota.reading.render import Body, Options, render
from istota.reading.sanitize import sanitize_html

logger = logging.getLogger("istota.feeds.gmail")

FIRST_FILL_DAYS = 30
FIRST_FILL_MESSAGES = 100
RELIST_MESSAGES = 500
RELIST_OVERLAP_SECONDS = 600
MAX_HISTORY_PAGES = 10
MAX_MESSAGES_PER_RUN = 50
MAX_MESSAGE_ATTEMPTS = 3
# How many earlier posts, and how many pictures at the top of each, tell a logo.
LOGO_POSTS = 10
LOGO_PICTURES = 3


class _PollFailed(Exception):
    """The poll of this source ends here. ``reason`` is a key of `ERROR_TEXTS`."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _SourceGone(Exception):
    """The user removed the source while it was being polled."""


class _OtherMailbox(Exception):
    """The token is for another account than the one the cursor belongs to."""


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, holding the lock from its first read on."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _past(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _current(conn: sqlite3.Connection, source_id: int) -> SourceRecord:
    source = sources.get_source(conn, source_id)
    if source is None:
        raise _SourceGone
    return source


# -- the poll -----------------------------------------------------------------


def poll_due_sources(
    ctx: FeedsContext,
    *,
    token: str | None,
    refused: str | None,
    framework_conn: sqlite3.Connection | None,
    now: datetime,
    deadline: float | None = None,
) -> list[SourcePollResult]:
    """Poll every source that is due, and store how each went.

    ``refused`` is why there is no ``token``: ``not_connected``,
    ``access_not_granted``, ``reconnect_needed`` or ``token_error``. Each due
    source then shows it, and Gmail is not asked. ``framework_conn`` is where
    :func:`is_auth_mail` looks; without one no message is read. ``deadline`` is
    a ``time.monotonic()`` value past which no source, page of history or
    message is started; what is left stays due.
    """
    if now.tzinfo is None:
        raise ValueError("poll_due_sources requires a timezone-aware `now`")
    now = now.astimezone(timezone.utc)
    started = time.monotonic()

    def clock() -> datetime:
        return now + timedelta(seconds=time.monotonic() - started)

    results: list[SourcePollResult] = []
    with feeds_db.connect(ctx.db_path) as conn, gmail_api.new_client() as client:
        for due in sources.sources_due_for_poll(conn, now):
            if _past(deadline):
                break
            with _transaction(conn):
                claimed = sources.claim_source_for_poll(conn, due.id, now=clock())
            if not claimed:
                continue
            try:
                results.append(_poll_source(
                    conn, due.id, token=token, refused=refused, client=client,
                    framework_conn=framework_conn, clock=clock, deadline=deadline,
                ))
            except _SourceGone:
                logger.info("feeds: source_id=%s removed during its poll", due.id)
    return results


def _poll_source(
    conn: sqlite3.Connection,
    source_id: int,
    *,
    token: str | None,
    refused: str | None,
    client: httpx.Client,
    framework_conn: sqlite3.Connection | None,
    clock: Callable[[], datetime],
    deadline: float | None,
) -> SourcePollResult:
    """Poll one claimed source. Everything but a feeds.db error ends in its row."""
    result = SourcePollResult(source_id=source_id)
    try:
        if not token:
            raise _PollFailed(refused if refused in ACCESS_REASONS else "token_error")
        source, more_history = discover(
            conn, _current(conn, source_id), token=token, client=client,
            now=clock(), deadline=deadline,
        )
        result.more = more_history
        drain(
            conn, source, result, token=token, client=client,
            framework_conn=framework_conn, clock=clock, deadline=deadline,
        )
    except _PollFailed as e:
        result.reason = e.reason
    except gmail_api.GmailError as e:
        if e.status == 429:
            result.rate_limited = True
        else:
            result.reason = failure_reason(e)
    except (_SourceGone, sqlite3.Error):
        raise
    except Exception as e:  # noqa: BLE001 — an answer of a shape nobody expected
        logger.warning("feeds: source_id=%s failed: %s", source_id, type(e).__name__)
        result.reason = "gmail_unavailable"
    if result.reason or result.rate_limited:
        logger.info(
            "feeds: source_id=%s not read: %s", source_id, result.reason or "rate limited",
        )
    _finish(conn, result, now=clock())
    return result


def _finish(conn: sqlite3.Connection, result: SourcePollResult, *, now: datetime) -> None:
    """Store the outcome and the next poll time, and release the claim."""
    rng = random.Random()

    def after(minutes: float) -> str:
        return _schedule(now, minutes, DEFAULT_JITTER_FRACTION, rng)

    with _transaction(conn):
        # Read again: the user may have changed the interval in the meantime.
        source = _current(conn, result.source_id)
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
            error = ERROR_TEXTS[reason].format(label=source.label_name)
            if reason in ACCESS_REASONS:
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


# -- discovery ----------------------------------------------------------------


def discover(
    conn: sqlite3.Connection,
    source: SourceRecord,
    *,
    token: str,
    client: httpx.Client,
    now: datetime,
    deadline: float | None = None,
) -> tuple[SourceRecord, bool]:
    """Queue the messages that came under the label since the cursor.

    Returns the source as it now stands and whether there is more history than
    one run reads. ``now`` is when the run started.
    """
    history_id = None
    if source.label_id is None or source.mailbox is None:
        source, history_id = _identify(conn, source, token=token, client=client)
    if source.history_id is not None:
        try:
            more = _read_history(
                conn, source, token=token, client=client, now=now, deadline=deadline,
            )
            return _current(conn, source.id), more
        except _OtherMailbox:
            pass
        except gmail_api.GmailError as e:
            # A cursor too old is a 404. A label that is gone may be either.
            if e.status not in (400, 404):
                raise
            asked = source.label_id
            source, history_id = _identify(conn, source, token=token, client=client)
            if e.status == 400 and source.label_id == asked:
                raise
    if history_id is None:
        source, history_id = _identify(conn, source, token=token, client=client)
    _list_label(conn, source, history_id, token=token, client=client, now=now)
    return _current(conn, source.id), False


def _identify(
    conn: sqlite3.Connection, source: SourceRecord, *, token: str, client: httpx.Client,
) -> tuple[SourceRecord, str]:
    """Settle whose mailbox this is and which label the source means.

    Also returns the mailbox's current history id, read before any listing, so
    that a message arriving in between is seen twice rather than never.
    """
    address, history_id = _profile(token, client)
    # A name is all a system label shares with the user's own; none is read.
    labels = own_labels(token, client=client)
    with _transaction(conn):
        _current(conn, source.id)
        sources.set_mailbox(conn, source.id, address)
        source = _current(conn, source.id)
        found = next((label for label in labels if label["id"] == source.label_id), None)
        found = found or label_named(labels, source.label_name)
        refusal = None
        try:
            sources.set_label(
                conn, source.id, label_id=found["id"] if found else None,
                label_name=found["name"] if found else source.label_name,
            )
        except sources.SourceError:
            refusal = "label_already_added"
    if refusal or found is None:
        raise _PollFailed(refusal or "label_not_found")
    return _current(conn, source.id), history_id


def _profile(token: str, client: httpx.Client) -> tuple[str, str]:
    answer = gmail_api.profile(token, client=client)
    address, history_id = answer.get("emailAddress"), str(answer.get("historyId") or "")
    if not isinstance(address, str) or not address or not gmail_api.HISTORY_ID.fullmatch(history_id):
        raise gmail_api.GmailError(None, "gmail_unavailable")
    return address, history_id


def _list_label(
    conn: sqlite3.Connection,
    source: SourceRecord,
    history_id: str,
    *,
    token: str,
    client: httpx.Client,
    now: datetime,
) -> None:
    """Queue what is under the label now: the first fill, or what a lost cursor missed.

    A relist goes back only to the last run that saw everything. Without that
    bound it would bring back, as unread, posts retention has deleted.
    """
    if source.last_read_at is None:
        query, wanted = f"newer_than:{FIRST_FILL_DAYS}d", FIRST_FILL_MESSAGES
    else:
        last_read = datetime.fromisoformat(source.last_read_at).timestamp()
        query, wanted = f"after:{int(last_read) - RELIST_OVERLAP_SECONDS}", RELIST_MESSAGES
    found: list[str] = []
    page_token = None
    while len(found) < wanted:
        page = gmail_api.list_messages(
            token, q=query, label_ids=[source.label_id or ""],
            max_results=wanted - len(found), page_token=page_token, client=client,
        )
        found.extend(_message_ids(page.get("messages") or []))
        page_token = page.get("nextPageToken")
        if not page_token:
            break
    with _transaction(conn):
        _current(conn, source.id)
        sources.queue_messages(conn, source.id, found[:wanted], now=now)
        sources.save_cursor(conn, source.id, history_id, finished_at=now)


def _read_history(
    conn: sqlite3.Connection,
    source: SourceRecord,
    *,
    token: str,
    client: httpx.Client,
    now: datetime,
    deadline: float | None,
) -> bool:
    """Queue what the mailbox's history names since the cursor. Returns whether
    there is more of it."""
    start = cursor = source.history_id or ""
    page_token = None
    checked = False
    first_today = (source.last_read_at or "")[:10] < now.date().isoformat()
    for _ in range(MAX_HISTORY_PAGES):
        if _past(deadline):
            return True
        page = gmail_api.history_list(
            token, start, history_types=("messageAdded", "labelAdded"),
            label_id=source.label_id, page_token=page_token, client=client,
        )
        records = page.get("history") or []
        found = _labelled_messages(records, source.label_id or "")
        current = _history_id(page) or start
        # Another account may have a label with this id, and a history this
        # cursor fits. Asked before anything is read and when the history went
        # back, so that a poll with no news stays one request. Once a day all
        # the same: the other account's label may never have news.
        if not checked and (found or first_today or int(current) < int(start)):
            address, _ = _profile(token, client)
            if address.casefold() != (source.mailbox or "").casefold():
                raise _OtherMailbox
            checked = True
        page_token = page.get("nextPageToken")
        if page_token:
            cursor = (_history_id(records[-1], "id") if records else None) or cursor
        else:
            cursor = current
        with _transaction(conn):
            _current(conn, source.id)
            sources.queue_messages(conn, source.id, found, now=now)
            sources.save_cursor(
                conn, source.id, cursor, finished_at=None if page_token else now,
            )
        if not page_token:
            return False
    return True


def _history_id(answer: dict, name: str = "historyId") -> str | None:
    value = str(answer.get(name) or "")
    return value if gmail_api.HISTORY_ID.fullmatch(value) else None


def _message_ids(messages: list) -> list[str]:
    ids = [message.get("id") for message in messages]
    return [i for i in ids if isinstance(i, str) and gmail_api.GMAIL_ID.fullmatch(i)]


def _labelled_messages(records: list, label_id: str) -> list[str]:
    """The messages that arrived with the label or were given it, each once."""
    found = []
    for record in records:
        for change in record.get("messagesAdded") or []:
            if label_id in (change["message"].get("labelIds") or []):
                found.append(change["message"])
        for change in record.get("labelsAdded") or []:
            if label_id in (change.get("labelIds") or []):
                found.append(change["message"])
    return list(dict.fromkeys(_message_ids(found)))


# -- draining the queue -------------------------------------------------------


@dataclass(frozen=True)
class _Issue:
    identity: Identity
    item: FetchedItem
    # The message before any cleaning, for a split's phrase.
    text: str


@dataclass(frozen=True)
class _NoIssue:
    # Which count it goes to; None for a message that is simply not there.
    skipped: str | None = None


def drain(
    conn: sqlite3.Connection,
    source: SourceRecord,
    result: SourcePollResult,
    *,
    token: str,
    client: httpx.Client,
    framework_conn: sqlite3.Connection | None,
    clock: Callable[[], datetime],
    deadline: float | None = None,
) -> None:
    """Read this run's share of the queue, adding what is new to ``result``.

    A message that cannot be read goes behind the others and is tried again in
    a later run. Raises when it is Gmail, or the sign-in check, that failed.

    A 5xx or no answer can be either. The next message tells: when Gmail
    answers for any message of the run, the failure was the message's own, and
    two failures in a row are an outage. A run in which Gmail answered for none
    counts against no message, but sends the two behind the others, or a pair
    that always fails would be the start of every run.
    """
    answered = False
    unclear: list[str] = []

    def count_failed(message_ids: list[str]) -> None:
        with _transaction(conn):
            _current(conn, source.id)
            for failed in message_ids:
                sources.count_failed_attempt(
                    conn, source.id, failed, max_attempts=MAX_MESSAGE_ATTEMPTS,
                )

    def settle_unclear() -> None:
        if answered and unclear:
            logger.warning(
                "feeds: source_id=%s Gmail did not give %d message(s)", source.id, len(unclear),
            )
            count_failed(unclear)
        elif unclear:
            with _transaction(conn):
                _current(conn, source.id)
                sources.requeue_last(conn, source.id, unclear, now=clock())
        unclear.clear()

    unavailable: gmail_api.GmailError | None = None
    for message_id in sources.next_queued(conn, source.id, limit=MAX_MESSAGES_PER_RUN):
        if _past(deadline):
            break
        if framework_conn is None:
            raise _PollFailed("mail_check_unavailable")
        try:
            read = _read_message(
                source, message_id, token=token, client=client, framework_conn=framework_conn,
            )
            with _transaction(conn):
                _current(conn, source.id)
                result.new_entries += _settle(conn, source.id, message_id, read, now=clock())
        except (_PollFailed, _SourceGone, sqlite3.Error):
            raise
        except Exception as e:  # noqa: BLE001 — one message, not the source
            is_gmail = isinstance(e, gmail_api.GmailError)
            if is_gmail and _is_unclear(e):
                unavailable = e
                unclear.append(message_id)
                if len(unclear) == 2:
                    settle_unclear()
                    raise
                continue
            if is_gmail and not _is_about_one_message(e):
                raise
            logger.warning(
                "feeds: source_id=%s a message could not be read: %s", source.id,
                e.reason if is_gmail else type(e).__name__,
            )
            count_failed([message_id])
        answered = True
        settle_unclear()
    settle_unclear()
    if unavailable is not None and not answered:
        raise unavailable


def _is_unclear(error: gmail_api.GmailError) -> bool:
    """Whether this may be Gmail failing, or Gmail failing on one message."""
    return error.reason == "gmail_unavailable" and (error.status is None or error.status >= 500)


def _is_about_one_message(error: gmail_api.GmailError) -> bool:
    """Whether the next message may still be read after this failure."""
    if error.reason in ("not_found", "message_too_large"):
        return True
    return (
        error.reason == "gmail_unavailable" and error.status is not None
        and error.status < 500 and error.status != 429
    )


def _read_message(
    source: SourceRecord,
    message_id: str,
    *,
    token: str,
    client: httpx.Client,
    framework_conn: sqlite3.Connection,
) -> _Issue | _NoIssue:
    """Fetch and clean one message. Writes nothing."""
    try:
        message = gmail_api.get_message(token, message_id, client=client)
    except gmail_api.GmailError as e:
        if e.reason == "not_found":
            return _NoIssue()
        raise
    labels = message.get("labelIds") or []
    # Gmail's listing leaves out the trash and spam; its history does not.
    if source.label_id not in labels or "TRASH" in labels or "SPAM" in labels:
        return _NoIssue()
    if (message.get("sizeEstimate") or 0) > gmail_api.MAX_MESSAGE_BYTES:
        raise gmail_api.GmailError(None, "message_too_large")

    mail = gmail_full_email(message, token=token, client=client)
    try:
        withheld = is_auth_mail(framework_conn, mail)
    except sqlite3.Error as e:
        logger.warning("feeds: sign-in mail check unavailable: %s", type(e).__name__)
        raise _PollFailed("mail_check_unavailable") from None
    if withheld:
        return _NoIssue("auth")

    headers = gmail_headers(message)
    skipped = skip_reason(
        headers, skip_auth=source.skip_auth, skip_transactional=source.skip_transactional,
    )
    if skipped:
        return _NoIssue(skipped)
    reading = render(Body(mail.body_html, mail.body_text), Options(
        NEWSLETTER,
        subject=mail.subject,
        own_address=source.mailbox or "",
        list_post=(headers.get("list-post") or [None])[0],
    ))
    body = stored_fields(reading.html)
    by_label = source.group_by == GROUP_BY_LABEL
    author = " ".join(mail.display_names.get(mail.sender.lower(), "").split())
    return _Issue(
        identity=label_identity(source.label_name) if by_label else mail_identity(headers, reading.text),
        item=FetchedItem(
            guid=sources.message_guid(message_id),
            title=" ".join(mail.subject.split()),
            url=reading.web_url or f"https://mail.google.com/mail/#all/{message_id}",
            # The one place the sender shows when the feed is not theirs alone.
            author=author or (mail.sender if by_label else None) or None,
            content_html=body.content_html,
            content_text=body.content_text,
            image_urls=body.image_urls,
            published_at=_received_at(message),
        ),
        text=reading.text,
    )


def _received_at(message: dict) -> str | None:
    """When Gmail received it, which unlike ``Date`` the sender does not write."""
    try:
        received = int(message["internalDate"]) / 1000
        return datetime.fromtimestamp(received, tz=timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _settle(
    conn: sqlite3.Connection,
    source_id: int,
    message_id: str,
    read: _Issue | _NoIssue,
    *,
    now: datetime,
) -> int:
    """Take the message off the queue and store it, in the caller's transaction."""
    if not sources.take_queued(conn, source_id, message_id):
        return 0
    if isinstance(read, _NoIssue):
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
        # Sanitized again for the blank lines the last one left on top.
        body = stored_fields(sanitize_html(item.content_html))
        item = replace(
            item, content_html=body.content_html, content_text=body.content_text,
            image_urls=body.image_urls,
        )
    return item
