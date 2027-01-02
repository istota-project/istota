"""Addresses as sources: one poll reads the mail queued for an address and
stores each message in the feed it belongs to.

The mail poller put it there. So there is no cursor, no token and no request
here, only the cleaning, which reads what strangers wrote and is kept out of the
daemon for that. What was held rather than queued, Istota's own sign-in mail
first of all, was decided on arrival too.

The rules are those of ``providers/gmail.py``: nothing is locked while a message
is cleaned, each message is stored or dropped in a transaction of its own, and
no subject, sender, address or link is logged.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from email.utils import quote

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.alias_mail import unpack
from istota.feeds.models import FeedsContext, SourcePollResult, SourceRecord
from istota.feeds.providers.mail_items import (
    MAX_MESSAGE_ATTEMPTS, MAX_MESSAGES_PER_RUN, Issue, NoIssue, SourceGone, claimed_sources,
    current_source, read_mail, run_clock, settle, transaction,
)
from istota.feeds.providers.mail_items import past as _past

logger = logging.getLogger("istota.feeds.alias")


def poll_due_alias_sources(
    ctx: FeedsContext, *, now: datetime, deadline: float | None = None,
) -> list[SourcePollResult]:
    """Read the queue of every address that has mail and is due.

    ``deadline`` is a ``time.monotonic()`` value past which no source or message
    is started; what is left stays due.
    """
    clock = run_clock(now)
    results: list[SourcePollResult] = []
    with feeds_db.connect(ctx.db_path) as conn:
        for source_id in claimed_sources(
            conn, "alias", clock=clock, stop=lambda: _past(deadline),
        ):
            result = SourcePollResult(source_id=source_id)
            try:
                _drain(conn, result, clock=clock, deadline=deadline)
                _finish(conn, result, now=clock())
            except SourceGone:
                logger.info("feeds: source_id=%s removed during its poll", source_id)
            else:
                results.append(result)
    return results


def _drain(
    conn: sqlite3.Connection,
    result: SourcePollResult,
    *,
    clock: Callable[[], datetime],
    deadline: float | None,
) -> None:
    source = current_source(conn, result.source_id)
    for message_id in sources.next_queued(conn, source.id, limit=MAX_MESSAGES_PER_RUN):
        if _past(deadline):
            break
        payload = sources.queued_payload(conn, source.id, message_id)
        try:
            read = _read_message(source, message_id, payload)
            with transaction(conn):
                current_source(conn, source.id)
                result.new_entries += settle(conn, source.id, message_id, read, now=clock())
        except (SourceGone, sqlite3.Error):
            raise
        except Exception as e:  # noqa: BLE001 — one message, not the source
            logger.warning(
                "feeds: source_id=%s a message could not be read: %s",
                source.id, type(e).__name__,
            )
            with transaction(conn):
                current_source(conn, source.id)
                sources.count_failed_attempt(
                    conn, source.id, message_id, max_attempts=MAX_MESSAGE_ATTEMPTS,
                )


def _read_message(source: SourceRecord, message_id: str, payload: bytes | None) -> Issue | NoIssue:
    """Unpack and clean one message. Writes nothing."""
    try:
        mail = unpack(payload)
    except ValueError:
        # Another try would find the same.
        return NoIssue("unreadable")
    headers = {
        "from": [f'"{quote(mail.from_name)}" <{mail.from_address}>'],
        "subject": [mail.subject],
        "list-id": [mail.list_id],
        "list-post": [mail.list_post],
    }
    return read_mail(
        # The source's filters were asked on arrival, where what they take out
        # is held for the user to read. Here it would be lost, and a filter
        # turned on since would do that.
        replace(source, skip_auth=False, skip_transactional=False),
        guid=sources.message_guid(source.provider, message_id),
        headers=headers,
        subject=mail.subject,
        sender=mail.from_address,
        # A feed past the limit is not its sender's alone, so the address stands
        # in for a name.
        sender_name=mail.from_name or mail.from_address,
        html=mail.html,
        text=mail.text,
        received_at=mail.received_at,
        own_address=mail.address,
    )


def _finish(conn: sqlite3.Connection, result: SourcePollResult, *, now: datetime) -> None:
    """Store the time of the next run, and release the claim.

    That is now, since mail is what makes an address due. Where only messages
    that failed are left, their next try is worth more once some time has passed.
    """
    with transaction(conn):
        source = current_source(conn, result.source_id)
        result.more = sources.has_untried(conn, source.id)
        next_poll_at = now
        if not result.more and sources.next_queued(conn, source.id, limit=1):
            next_poll_at = now + timedelta(minutes=source.poll_interval_minutes)
        sources.finish_poll(
            conn, source.id, next_poll_at=next_poll_at.isoformat(),
            last_fetched_at=now.isoformat(), last_throttled_at=None, last_error=None,
            last_error_reason=None, error_count=0,
        )
