"""Folders of connected mail accounts as sources: one poll finds a folder's new
mail and stores each message in the feed it belongs to.

As in ``providers/gmail.py``, :func:`discover` writes the ids of new messages to
the queue and moves the cursor in the same transaction, and the queue is then
read one message at a time (``mail_items.drain``). The finding differs: a folder
has no history, only numbers that grow, so the cursor is the number to go on
from, and holds as long as the server says it has not numbered its mail anew.

Rules that hold throughout:

* **Only reads.** The folder is opened with EXAMINE and a message fetched with
  BODY.PEEK, so nothing is marked as seen.
* **One sign-in for an account**, whatever number of its folders is due, and its
  failure is every one of theirs.
* **The server is somebody else's.** How much it may answer and for how long is
  bounded (:func:`_bound_answers`), and a message over ``MAX_MESSAGE_BYTES`` is
  not asked for.
* **Nothing is locked while the network or the cleaning runs.**
* **A message is stored only once it is known not to be Istota's own sign-in
  mail.** When that cannot be asked, nothing is stored.
* **No server's words, host, user name, subject, sender or link in a log line or
  an error.** An exception's own text can hold one, so only its type is logged.
"""

from __future__ import annotations

import imaplib
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import quote
from time import monotonic
from typing import Any

from imap_tools import AND, U
from imap_tools.errors import MailboxFolderSelectError, UnexpectedCommandStatusError

from istota.feeds import db as feeds_db
from istota.feeds import sources
from istota.feeds.account_access import ACCESS_REASONS, ERROR_TEXTS
from istota.feeds.models import (
    FeedsContext, MailAccountAccess, SourcePollResult, SourceRecord, parse_imap_label_id,
)
from istota.feeds.providers.mail_items import (
    MAX_MESSAGES_PER_RUN, Failure, Issue, NoIssue, PollFailed, SourceGone, claimed_sources,
    current_source, drain, finish, message_key, read_mail, run_clock, transaction,
)
from istota.feeds.providers.mail_items import past as _past
from istota.mail.accounts import MailAccount, get_account_by_id
from istota.mail.connect import ConnectRefused, classify_error
from istota.mail.gmail_api import MAX_MESSAGE_BYTES
from istota.mail.marks import is_auth_mail
from istota.skills.email import (
    _folder_uidnext, _folder_uidvalidity, _select, account_email_config, imap_session,
    read_from_open_folder,
)

logger = logging.getLogger("istota.feeds.imap")

FIRST_FILL_DAYS = 30
FIRST_FILL_MESSAGES = 100
RELIST_MESSAGES = 500
MAX_LISTED_PER_RUN = 500

# What one command may be answered with, a message's own size apart.
MAX_ANSWER_BYTES = 1024 * 1024
# How long past the run's deadline a server may go on answering.
GRACE_SECONDS = 30.0

# RFC 3501: both a UID and a UIDVALIDITY are 32 bits, and neither is 0.
_MAX_UID = 2**32 - 1


# -- the poll -----------------------------------------------------------------


def poll_due_imap_sources(
    ctx: FeedsContext,
    *,
    framework_conn: sqlite3.Connection | None,
    now: datetime,
    deadline: float | None = None,
) -> list[SourcePollResult]:
    """Poll every folder that is due, and store how each went.

    ``ctx.mail_accounts`` is what the daemon gave this run. A folder whose account
    is not in it came due since, and stays due. ``framework_conn`` is where the
    account and :func:`is_auth_mail` are looked up; without one no account is
    signed in to. ``deadline`` is a ``time.monotonic()`` value past which no
    account, source or message is started; what is left stays due.
    """
    clock = run_clock(now)
    results: list[SourcePollResult] = []
    with feeds_db.connect(ctx.db_path) as conn:
        by_account: dict[int | None, list[int]] = {}
        for due in sources.sources_due_for_poll(conn, clock(), provider="imap"):
            named = parse_imap_label_id(due.label_id)
            by_account.setdefault(named[0] if named else None, []).append(due.id)
        for account_id, source_ids in by_account.items():
            if _past(deadline):
                break
            if account_id is None:
                access = MailAccountAccess(refused="account_not_found")
            elif account_id in (ctx.mail_accounts or {}):
                access = ctx.mail_accounts[account_id]
            else:
                continue
            results += _poll_account(
                ctx, conn, account_id, access, source_ids,
                framework_conn=framework_conn, clock=clock, deadline=deadline,
            )
    return results


def _poll_account(
    ctx: FeedsContext,
    conn: sqlite3.Connection,
    account_id: int | None,
    access: MailAccountAccess,
    source_ids: list[int],
    *,
    framework_conn: sqlite3.Connection | None,
    clock: Callable[[], datetime],
    deadline: float | None,
) -> list[SourcePollResult]:
    """Sign in once and poll the account's folders."""
    account, refused = None, access.refused
    if refused is None:
        account, refused = _own_account(framework_conn, ctx.user_id, account_id)
    results: list[SourcePollResult] = []
    signed_in = False
    if account is not None:
        try:
            config = account_email_config(
                account, {"imap": access.imap, "smtp": None},
                private_hosts=ctx.mail_private_hosts, readonly=True,
            )
            with imap_session(config, open_inbox=False) as mailbox:
                signed_in = True
                limits = _bound_answers(
                    mailbox.client, None if deadline is None else deadline + GRACE_SECONDS)
                for source_id in claimed_sources(
                    conn, "imap", clock=clock, stop=lambda: _past(deadline), only=source_ids,
                ):
                    session = _Session(
                        mailbox, config, limits, account, framework_conn, clock, deadline)
                    try:
                        result, connected = _poll_source(conn, source_id, session)
                    except SourceGone:
                        logger.info("feeds: source_id=%s removed during its poll", source_id)
                        continue
                    results.append(result)
                    if not connected:
                        break
        except sqlite3.Error:
            raise
        except Exception as e:  # noqa: BLE001 — one account, not the run
            logger.info(
                "feeds: account_id=%s %s failed: %s", account_id,
                "signing out" if signed_in else "signing in", type(e).__name__,
            )
            refused = _reason(e)
    if signed_in:
        return results

    # Whatever the time: an account left due would be signed in to at every tick.
    for source_id in claimed_sources(
        conn, "imap", clock=clock, stop=lambda: False, only=source_ids,
    ):
        result = SourcePollResult(source_id=source_id, reason=refused)
        try:
            _finish(conn, result, now=clock())
        except SourceGone:
            continue
        results.append(result)
    return results


def _own_account(
    framework_conn: sqlite3.Connection | None, user_id: str, account_id: int | None,
) -> tuple[MailAccount | None, str | None]:
    """The user's account, or why it is not read."""
    if framework_conn is None or account_id is None:
        return None, "mail_check_unavailable"
    try:
        account = get_account_by_id(framework_conn, user_id, account_id)
    except sqlite3.Error as e:
        logger.warning("feeds: account_id=%s not looked up: %s", account_id, type(e).__name__)
        return None, "mail_check_unavailable"
    return account, None if account else "account_not_found"


@dataclass(frozen=True)
class _Session:
    """One signed-in account, and what every step of its run needs."""
    mailbox: Any
    config: Any
    limits: _Limits
    account: MailAccount
    framework_conn: sqlite3.Connection
    clock: Callable[[], datetime]
    deadline: float | None


def _poll_source(
    conn: sqlite3.Connection, source_id: int, session: _Session,
) -> tuple[SourcePollResult, bool]:
    """Poll one claimed folder. Returns also whether the connection still holds.

    Everything but a feeds.db error ends in the source's row.
    """
    result = SourcePollResult(source_id=source_id)
    connected = True
    try:
        source, uidvalidity, more = discover(
            conn, current_source(conn, source_id), session, now=session.clock())
        result.more = more
        drain(
            conn, source, result,
            read=lambda message_id: _read_message(source, message_id, uidvalidity, session),
            judge=_judge, clock=session.clock, stop=lambda: _past(session.deadline),
            limit=MAX_MESSAGES_PER_RUN,
        )
    except PollFailed as e:
        result.reason = e.reason
    except (SourceGone, sqlite3.Error):
        raise
    except Exception as e:  # noqa: BLE001 — an answer of a shape nobody expected
        logger.warning("feeds: source_id=%s failed: %s", source_id, type(e).__name__)
        result.reason = _reason(e)
        connected = _judge(e)[0] != "lost"
    _finish(conn, result, now=session.clock())
    return result, connected


def _finish(conn: sqlite3.Connection, result: SourcePollResult, *, now: datetime) -> None:
    finish(conn, result, now=now, texts=ERROR_TEXTS, access_reasons=ACCESS_REASONS)


_SERVER_FAILURES = (
    OSError, ConnectRefused, imaplib.IMAP4.error, UnexpectedCommandStatusError,
)


def _reason(error: Exception) -> str:
    return classify_error(error) if isinstance(error, _SERVER_FAILURES) else "account_error"


def _judge(error: Exception) -> tuple[Failure, str]:
    named = type(error).__name__
    if isinstance(error, (OSError, imaplib.IMAP4.abort)):
        return "lost", named
    return ("unclear" if isinstance(error, _SERVER_FAILURES) else "message"), named


# -- what the server may answer -----------------------------------------------


@dataclass
class _Limits:
    left: int
    until: float | None
    exceeded: bool = False


def _bound_answers(client: imaplib.IMAP4, until: float | None) -> _Limits:
    """Have the client stop reading past ``left`` bytes, and past ``until``.

    ``left`` is set again before each command. A socket timeout alone is no
    limit, since a server that sends a byte now and then never reaches it. So
    each read here waits for the socket once, and looks at the time in between.
    """
    limits = _Limits(left=MAX_ANSWER_BYTES, until=until)
    answers = client.file

    def check(wanted: int) -> None:
        if limits.until is not None and monotonic() >= limits.until:
            raise TimeoutError("the server answers too slowly")
        if wanted > limits.left:
            # What comes next on this connection is the rest of that answer.
            limits.exceeded = True
            client.shutdown()
            raise imaplib.IMAP4.abort("the server answers with too much")

    def read(size: int) -> bytes:
        parts = []
        while size > 0:
            check(size)
            part = answers.read1(size)
            if not part:
                break
            limits.left -= len(part)
            size -= len(part)
            parts.append(part)
        return b"".join(parts)

    def readline() -> bytes:
        line = b""
        while not line.endswith(b"\n"):
            check(1)
            ahead = answers.peek(1)
            if not ahead:
                break
            part = answers.read1(ahead.find(b"\n") + 1 or len(ahead))
            limits.left -= len(part)
            line += part
        return line

    client.read, client.readline = read, readline
    return limits


# -- discovery ----------------------------------------------------------------


def discover(
    conn: sqlite3.Connection, source: SourceRecord, session: _Session, *, now: datetime,
) -> tuple[SourceRecord, int, bool]:
    """Open the folder and queue the messages that came into it since the cursor.

    Returns the source as it now stands, the folder's UIDVALIDITY and whether
    there is more than one run lists. ``now`` is when the run started.
    """
    imap_user, imap_host = session.config.imap_user, session.config.imap_host
    with transaction(conn):
        current_source(conn, source.id)
        sources.set_mailbox(conn, source.id, f"{imap_user}@{imap_host}".lower())
        source = current_source(conn, source.id)

    mailbox, folder = session.mailbox, source.label_name
    session.limits.left = MAX_ANSWER_BYTES
    try:
        _select(mailbox, folder, session.config)
    except imaplib.IMAP4.abort:
        raise
    except (MailboxFolderSelectError, imaplib.IMAP4.error):
        raise PollFailed("folder_not_found") from None
    uidvalidity = _folder_uidvalidity(mailbox, folder)
    # Read before any listing, so that a message arriving in between is for the
    # next run rather than for none.
    uidnext = _folder_uidnext(mailbox, folder)
    if not (0 < uidvalidity <= _MAX_UID and 0 < uidnext <= _MAX_UID):
        raise PollFailed("no_position")

    position = _position(source.history_id)
    if position is not None and position[0] == uidvalidity:
        more = _list_since(conn, source, session, uidvalidity, position[1], now=now)
    else:
        _list_recent(conn, source, session, uidvalidity, uidnext, now=now)
        more = False
    return current_source(conn, source.id), uidvalidity, more


def _position(cursor: str | None) -> tuple[int, int] | None:
    uidvalidity, _, uid = (cursor or "").partition(":")
    return (int(uidvalidity), int(uid)) if uidvalidity.isdecimal() and uid.isdecimal() else None


def _message_ids(uidvalidity: int, uids: list[int]) -> list[str]:
    # As wide as a UID gets: the queue is read in the order of this text.
    return [f"{uidvalidity}:{uid:010d}" for uid in uids]


def _uids(session: _Session, criteria: Any) -> list[int]:
    session.limits.left = MAX_ANSWER_BYTES
    found = {
        int(uid) for uid in session.mailbox.uids(criteria)
        if uid.isascii() and uid.isdigit() and len(uid) <= 10
    }
    return sorted(uid for uid in found if 0 < uid <= _MAX_UID)


def _list_since(
    conn: sqlite3.Connection,
    source: SourceRecord,
    session: _Session,
    uidvalidity: int,
    start: int,
    *,
    now: datetime,
) -> bool:
    """Queue what has a UID from ``start`` on. Returns whether there is more of it."""
    # "n:*" always names the last message, also when its UID is below n.
    found = [uid for uid in _uids(session, AND(uid=U(str(start), "*"))) if uid >= start]
    with transaction(conn):
        current_source(conn, source.id)
        room = max(0, MAX_LISTED_PER_RUN - sources.count_queued(conn, source.id))
        taken = found[:room]
        more = len(taken) < len(found)
        sources.queue_messages(conn, source.id, _message_ids(uidvalidity, taken), now=now)
        sources.save_cursor(
            conn, source.id, f"{uidvalidity}:{taken[-1] + 1 if taken else start}",
            finished_at=None if more else now,
        )
    return more


def _list_recent(
    conn: sqlite3.Connection,
    source: SourceRecord,
    session: _Session,
    uidvalidity: int,
    uidnext: int,
    *,
    now: datetime,
) -> None:
    """Queue what came lately: the first fill, or all since the last full read
    when the server has numbered the folder's mail anew.

    That goes back no further than the day of that read. Without the bound it
    would bring back, as unread, posts retention has deleted.
    """
    if source.last_read_at is None:
        since, wanted = now - timedelta(days=FIRST_FILL_DAYS), FIRST_FILL_MESSAGES
    else:
        # SINCE has no time, and its day is that of the server's own clock.
        since = datetime.fromisoformat(source.last_read_at) - timedelta(days=1)
        wanted = RELIST_MESSAGES
    found = [uid for uid in _uids(session, AND(date_gte=since.date())) if uid < uidnext]
    with transaction(conn):
        current_source(conn, source.id)
        # Whatever was queued is numbered as it was before.
        sources.clear_queue(conn, source.id)
        sources.queue_messages(
            conn, source.id, _message_ids(uidvalidity, found[-wanted:]), now=now)
        sources.save_cursor(conn, source.id, f"{uidvalidity}:{uidnext}", finished_at=now)


# -- reading ------------------------------------------------------------------


_UID_RE = re.compile(rb"\bUID (\d{1,10})\b")
_SIZE_RE = re.compile(rb"\bRFC822\.SIZE (\d{1,18})\b")


def _read_message(
    source: SourceRecord, message_id: str, uidvalidity: int, session: _Session,
) -> Issue | NoIssue:
    """Fetch and clean one message. Writes nothing."""
    position = _position(message_id)
    if position is None or position[0] != uidvalidity:
        return NoIssue()
    uid = position[1]
    session.limits.left = MAX_ANSWER_BYTES
    described = _described(session.mailbox, uid)
    if described is None:
        return NoIssue()
    size = int(_SIZE_RE.search(described)[1])
    if size > MAX_MESSAGE_BYTES:
        return NoIssue("unreadable")
    session.limits.left = size + MAX_ANSWER_BYTES
    try:
        mail = read_from_open_folder(session.mailbox, str(uid))
    except imaplib.IMAP4.abort:
        if session.limits.exceeded:
            return NoIssue("unreadable")
        raise
    if mail is None:
        return NoIssue()

    try:
        withheld = is_auth_mail(session.framework_conn, mail)
    except sqlite3.Error as e:
        logger.warning("feeds: sign-in mail check unavailable: %s", type(e).__name__)
        raise PollFailed("mail_check_unavailable") from None
    if withheld:
        return NoIssue("auth")

    name = mail.display_names.get(mail.sender.lower(), "")
    account = session.account
    return read_mail(
        source,
        guid=sources.message_guid(
            source.provider, message_key(mail.message_id or "", mail.date, mail.subject)),
        headers={
            "from": [f'"{quote(name)}" <{mail.sender}>'],
            "subject": [mail.subject],
            "list-id": [mail.list_id or ""],
            "list-post": [mail.list_post or ""],
        },
        subject=mail.subject,
        sender=mail.sender,
        sender_name=name,
        html=mail.body_html,
        text=mail.body_text,
        received_at=_received_at(described, now=session.clock()),
        own_address=account.from_address or (
            account.imap_username if "@" in account.imap_username else ""),
    )


def _described(mailbox: Any, uid: int) -> bytes | None:
    """What the server says of a message's size and time, or ``None`` when it is gone."""
    status, answers = mailbox.client.uid("FETCH", str(uid), "(UID RFC822.SIZE INTERNALDATE)")
    if status != "OK":
        raise imaplib.IMAP4.error("the message was refused")
    for answer in answers:
        # A server may tell of other messages in between.
        if isinstance(answer, bytes) and (named := _UID_RE.search(answer)):
            if int(named[1]) == uid:
                if _SIZE_RE.search(answer) is None:
                    raise ValueError("no size was given for the message")
                return answer
    return None


def _received_at(described: bytes, *, now: datetime) -> str:
    """When the server received it, which unlike ``Date`` the sender does not write.

    One in the future is stored as ``now``, as for every entry (``entry_record``).
    """
    try:
        local = imaplib.Internaldate2tuple(described)
        received = datetime.fromtimestamp(time.mktime(local), tz=timezone.utc) if local else now
    except (KeyError, ValueError, OverflowError, OSError):
        received = now
    return received.isoformat()
