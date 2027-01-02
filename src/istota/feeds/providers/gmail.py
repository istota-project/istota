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
  its own short transaction, :func:`transaction`.
* **A message is stored only once it is known not to be Istota's own sign-in
  mail.** When that cannot be asked, nothing is stored.
* **No subject, sender, address or link in a log line or an error.** An
  exception's own text can hold one, so only its type is logged.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from datetime import datetime, timezone

import httpx

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.gmail_access import (
    ACCESS_REASONS, ERROR_TEXTS, failure_reason, own_labels,
)
from istota.feeds.models import FeedsContext, SourcePollResult, SourceRecord
from istota.feeds.providers.mail_items import (
    MAX_MESSAGES_PER_RUN, Failure, Issue, NoIssue, PollFailed, SourceGone, claimed_sources,
    current_source, finish, read_mail, run_clock, transaction,
)
from istota.feeds.providers.mail_items import drain as drain_queue
from istota.feeds.providers.mail_items import past as _past
from istota.mail import gmail_api
from istota.mail.gmail_message import gmail_full_email, gmail_headers, label_named
from istota.mail.marks import is_auth_mail

logger = logging.getLogger("istota.feeds.gmail")

FIRST_FILL_DAYS = 30
FIRST_FILL_MESSAGES = 100
RELIST_MESSAGES = 500
RELIST_OVERLAP_SECONDS = 600
MAX_HISTORY_PAGES = 10


class _OtherMailbox(Exception):
    """The token is for another account than the one the cursor belongs to."""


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
    """Poll every label that is due, and store how each went.

    ``refused`` is why there is no ``token``: ``not_connected``,
    ``access_not_granted``, ``reconnect_needed`` or ``token_error``. Each due
    source then shows it, and Gmail is not asked. ``framework_conn`` is where
    :func:`is_auth_mail` looks; without one no message is read. ``deadline`` is
    a ``time.monotonic()`` value past which no source, page of history or
    message is started; what is left stays due.
    """
    clock = run_clock(now)
    results: list[SourcePollResult] = []
    with feeds_db.connect(ctx.db_path) as conn, gmail_api.new_client() as client:
        for source_id in claimed_sources(
            conn, "gmail", clock=clock, stop=lambda: _past(deadline),
        ):
            try:
                results.append(_poll_source(
                    conn, source_id, token=token, refused=refused, client=client,
                    framework_conn=framework_conn, clock=clock, deadline=deadline,
                ))
            except SourceGone:
                logger.info("feeds: source_id=%s removed during its poll", source_id)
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
            raise PollFailed(refused if refused in ACCESS_REASONS else "token_error")
        source, more_history = discover(
            conn, current_source(conn, source_id), token=token, client=client,
            now=clock(), deadline=deadline,
        )
        result.more = more_history
        drain(
            conn, source, result, token=token, client=client,
            framework_conn=framework_conn, clock=clock, deadline=deadline,
        )
    except PollFailed as e:
        result.reason = e.reason
    except gmail_api.GmailError as e:
        if e.status == 429:
            result.rate_limited = True
        else:
            result.reason = failure_reason(e)
    except (SourceGone, sqlite3.Error):
        raise
    except Exception as e:  # noqa: BLE001 — an answer of a shape nobody expected
        logger.warning("feeds: source_id=%s failed: %s", source_id, type(e).__name__)
        result.reason = "gmail_unavailable"
    finish(conn, result, now=clock(), texts=ERROR_TEXTS, access_reasons=ACCESS_REASONS)
    return result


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
            return current_source(conn, source.id), more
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
    return current_source(conn, source.id), False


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
    with transaction(conn):
        current_source(conn, source.id)
        sources.set_mailbox(conn, source.id, address)
        source = current_source(conn, source.id)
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
        raise PollFailed(refusal or "label_not_found")
    return current_source(conn, source.id), history_id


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
    with transaction(conn):
        current_source(conn, source.id)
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
        with transaction(conn):
            current_source(conn, source.id)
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
    """Read this run's share of the queue, as :func:`mail_items.drain` does.

    A 5xx or no answer can be Gmail failing, or Gmail failing on one message.
    """
    def read(message_id: str) -> Issue | NoIssue:
        if framework_conn is None:
            raise PollFailed("mail_check_unavailable")
        return _read_message(
            source, message_id, token=token, client=client, framework_conn=framework_conn,
        )

    drain_queue(
        conn, source, result, read=read, judge=_judge, clock=clock,
        stop=lambda: _past(deadline), limit=MAX_MESSAGES_PER_RUN,
    )


def _judge(error: Exception) -> tuple[Failure, str]:
    if not isinstance(error, gmail_api.GmailError):
        return "message", type(error).__name__
    if _is_unclear(error):
        return "unclear", error.reason
    return ("message" if _is_about_one_message(error) else "over"), error.reason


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
) -> Issue | NoIssue:
    """Fetch and clean one message. Writes nothing."""
    try:
        message = gmail_api.get_message(token, message_id, client=client)
    except gmail_api.GmailError as e:
        if e.reason == "not_found":
            return NoIssue()
        raise
    labels = message.get("labelIds") or []
    # Gmail's listing leaves out the trash and spam; its history does not.
    if source.label_id not in labels or "TRASH" in labels or "SPAM" in labels:
        return NoIssue()
    if (message.get("sizeEstimate") or 0) > gmail_api.MAX_MESSAGE_BYTES:
        raise gmail_api.GmailError(None, "message_too_large")

    mail = gmail_full_email(message, token=token, client=client)
    try:
        withheld = is_auth_mail(framework_conn, mail)
    except sqlite3.Error as e:
        logger.warning("feeds: sign-in mail check unavailable: %s", type(e).__name__)
        raise PollFailed("mail_check_unavailable") from None
    if withheld:
        return NoIssue("auth")

    return read_mail(
        source,
        guid=sources.message_guid(source.provider, message_id),
        headers=gmail_headers(message),
        subject=mail.subject,
        sender=mail.sender,
        sender_name=mail.display_names.get(mail.sender.lower(), ""),
        html=mail.body_html,
        text=mail.body_text,
        received_at=_received_at(message),
        own_address=source.mailbox or "",
        fallback_url=f"https://mail.google.com/mail/#all/{message_id}",
    )


def _received_at(message: dict) -> str | None:
    """When Gmail received it, which unlike ``Date`` the sender does not write."""
    try:
        received = int(message["internalDate"]) / 1000
        return datetime.fromtimestamp(received, tz=timezone.utc).isoformat()
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None
