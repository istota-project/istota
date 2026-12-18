"""`email watch`: the next new message in a connected account since a job's cursor.

A scheduled job's precheck runs `istota-skill email watch --account <slug>`.
This module is its logic: whose cursor it reads, where that cursor points in
Gmail's history or an IMAP folder, which messages count, and where the cursor
goes next. The email skill opens the account and hands the reads in as
callables, so the mailbox client stays in one place.

**It never writes the cursor.** The cursor lives in the reserved KV namespace
`NAMESPACE` (the `_` prefix keeps it from the model and the `kv` skill,
`sandbox/kv_namespaces.py`) under `cursor_key(job, account)`. `watch` reads
it and prints the next one; the scheduler writes it once the work the message
stands for is done, so a failed run reports the same message again rather
than losing it.

**One trigger per run.** The walk stops at the first message the filters
match. The next cursor is the position just past it, and `more` says the
history or UID range went further, so the scheduler runs the precheck again on
the next tick. `more` is only ever set beside a match.

**A first run, an expired history and a changed UIDVALIDITY report nothing**
and move the cursor to now: a job does not answer the backlog it was pointed
at, and mail in a gap it cannot read is not guessed at.

A Gmail cursor is a history id, or ``<history id>+<id>,<id>...`` when a run
stopped inside a record that adds more messages after the match: the history
id is the position before that record, and the ids are the messages in it
already reported, which the next run skips. A record can add several
messages, and moving past it whole would lose the rest. An IMAP cursor is
``<UIDVALIDITY>:<next UID>``.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from email.utils import getaddresses
from fnmatch import fnmatchcase
from typing import Callable, Iterable

logger = logging.getLogger(__name__)

NAMESPACE = "_email_watch"

# Bounds on one run, so a mailbox with a long backlog of mail the filters do
# not want cannot hold the precheck. A run that reaches one stops at a record
# or UID boundary and reports nothing; the cursor moves past what it read.
MAX_GMAIL_PAGES = 10
MAX_CHECKED = 200

_IMAP_CURSOR = re.compile(r"([0-9]{1,10}):([0-9]{1,10})")
# A plain history id, or one resuming inside a record (`gmail_next`).
_GMAIL_CURSOR = re.compile(r"([0-9]{1,20})(?:\+([A-Za-z0-9]{1,64}(?:,[A-Za-z0-9]{1,64})*))?")
_GMAIL_METADATA_HEADERS = ("From", "To", "Cc", "Subject", "Date")


def cursor_key(job_id: int, account_slug: str) -> str:
    return f"job:{job_id}:{account_slug}"


def forget_job_cursors(conn: sqlite3.Connection, user_id: str, job_id: int) -> int:
    """Delete every account's cursor for ``job_id``, so its next run is a first run.

    Called when a job is switched back on, let out of a suspension or deleted: a
    cursor kept from before would have it answer the whole backlog. Returns the
    number of rows deleted.
    """
    prefix = cursor_key(job_id, "")
    cursor = conn.execute(
        "DELETE FROM istota_kv WHERE user_id = ? AND namespace = ? "
        "AND substr(key, 1, ?) = ?",
        (user_id, NAMESPACE, len(prefix), prefix),
    )
    return cursor.rowcount


def precheck_job_id(conn: sqlite3.Connection, task_id: int, user_id: str) -> int | None:
    """The scheduled job whose running precheck ``task_id`` is, or None.

    The task must be ``user_id``'s, running, in the precheck phase, and name a
    job that is also ``user_id``'s. So the cursor a run reads is always its own
    job's, and a chat turn cannot reach one. A database without the
    ``tasks.job_phase`` column has no precheck task at all.
    """
    try:
        row = conn.execute(
            "SELECT user_id, status, scheduled_job_id, job_phase FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None or row["user_id"] != user_id:
        return None
    if row["status"] != "running" or row["job_phase"] != "precheck":
        return None
    job_id = row["scheduled_job_id"]
    if not isinstance(job_id, int) or job_id <= 0:
        return None
    job = conn.execute(
        "SELECT user_id FROM scheduled_jobs WHERE id = ?", (job_id,),
    ).fetchone()
    if job is None or job["user_id"] != user_id:
        return None
    return job_id


def _fold(address: str) -> str:
    return (address or "").strip().casefold()


@dataclass(frozen=True)
class Filters:
    """Any-of within a flag, all-of across flags; no filter matches anything.

    ``from_patterns`` and ``to_patterns`` are fnmatch patterns over folded
    addr-specs; ``to_patterns`` is matched against To and Cc. ``subject`` is a
    case-insensitive substring.
    """

    from_patterns: tuple[str, ...] = ()
    to_patterns: tuple[str, ...] = ()
    subject: str = ""

    def matches(self, sender: str, recipients: Iterable[str], subject: str) -> bool:
        if self.from_patterns and not _any_match(self.from_patterns, [sender]):
            return False
        if self.to_patterns and not _any_match(self.to_patterns, list(recipients)):
            return False
        if self.subject and self.subject.casefold() not in (subject or "").casefold():
            return False
        return True


def _any_match(patterns: tuple[str, ...], addresses: list[str]) -> bool:
    folded = [_fold(a) for a in addresses if a]
    return any(fnmatchcase(address, _fold(pattern)) for pattern in patterns for address in folded)


@dataclass(frozen=True)
class Seen:
    """What the walk reads of a message before deciding on it."""

    ref: str                       # Gmail message id, or the IMAP UID as text
    sender: str                    # one addr-spec
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    subject: str = ""
    unreadable: bool = False       # a header could not be read, so no filter can rule it out


@dataclass
class Outcome:
    status: str                    # "new" | "none"
    cursor: str
    more: bool = False
    trigger: dict | None = None
    email: object | None = None    # the matched message, as the skill's `Email`
    reset: str = ""                # "", "first_run", "expired", "uidvalidity", "unreadable_cursor"


def _decide(seen: Seen, *, filters: Filters, is_own: Callable[[str], bool]) -> bool:
    if seen.sender and is_own(seen.sender):
        return False
    if seen.unreadable:
        return True
    if not seen.sender:
        return False
    return filters.matches(seen.sender, seen.to + seen.cc, seen.subject)


# --- Gmail ------------------------------------------------------------------


def _gmail_now(token: str, client) -> str:
    from . import gmail_api
    current = gmail_api.profile(token, client=client).get("historyId")
    current = str(current) if isinstance(current, (str, int)) else ""
    if not gmail_api.HISTORY_ID.fullmatch(current):
        logger.warning("email watch: the Gmail profile named no history id")
        raise gmail_api.GmailError(None, "gmail_unavailable")
    return current


def _gmail_seen(token: str, message_id: str, client) -> tuple[Seen, str, list] | None:
    """``(seen, thread id, labels)`` for one added message; None when it is gone."""
    from . import gmail_api
    try:
        answer = gmail_api.get_message(
            token, message_id, format="metadata",
            metadata_headers=_GMAIL_METADATA_HEADERS, client=client,
        )
    except gmail_api.GmailError as e:
        if e.status == 404:
            return None
        raise
    headers: dict[str, list[str]] = {}
    for header in (answer.get("payload") or {}).get("headers") or []:
        if isinstance(header, dict) and isinstance(header.get("name"), str) \
                and isinstance(header.get("value"), str):
            headers.setdefault(header["name"].lower(), []).append(header["value"])
    senders = [a for _, a in getaddresses(headers.get("from", [])[:1]) if a]
    thread_id = answer.get("threadId")
    labels = answer.get("labelIds") if isinstance(answer.get("labelIds"), list) else []
    seen = Seen(
        ref=message_id,
        sender=senders[0] if senders else "",
        to=tuple(a for _, a in getaddresses(headers.get("to", [])) if a),
        cc=tuple(a for _, a in getaddresses(headers.get("cc", [])) if a),
        subject=(headers.get("subject") or [""])[0],
    )
    return seen, thread_id if isinstance(thread_id, str) else "", labels


def _added_message_ids(record: dict) -> list[str]:
    """The Gmail-shaped ids of the messages ``record`` adds, in its order."""
    from .gmail_api import GMAIL_ID
    found = []
    for added in record.get("messagesAdded") or []:
        message = added.get("message") if isinstance(added, dict) else None
        message_id = message.get("id") if isinstance(message, dict) else None
        if isinstance(message_id, str) and GMAIL_ID.fullmatch(message_id) and message_id not in found:
            found.append(message_id)
    return found


def gmail_next(
    token: str,
    cursor: str | None,
    *,
    client,
    label_id: str,
    account: str,
    filters: Filters,
    is_own: Callable[[str], bool],
    read_full: Callable[[str], object | None],
) -> Outcome:
    """The first new message after ``cursor`` in Gmail's history on ``label_id``.

    ``read_full(message_id)`` returns the whole message as the skill's
    `Email`, or None when it is gone.
    """
    from . import gmail_api

    if cursor is None:
        return Outcome("none", _gmail_now(token, client), reset="first_run")
    parsed = _GMAIL_CURSOR.fullmatch(cursor)
    if parsed is None:
        logger.warning("email watch: %s cursor is unreadable; starting from now", account)
        return Outcome("none", _gmail_now(token, client), reset="unreadable_cursor")
    start = parsed.group(1)
    # Messages of the record the cursor resumes inside that a run already
    # decided. A message is added once, so the set needs no record of its own.
    decided = set(parsed.group(2).split(",")) if parsed.group(2) else set()

    position = start
    page_token = None
    checked = 0
    for _ in range(MAX_GMAIL_PAGES):
        try:
            answer = gmail_api.history_list(
                token, start, label_id=label_id, page_token=page_token, client=client,
            )
        except gmail_api.GmailError as e:
            if e.status != 404:
                raise
            logger.info("email watch: %s history expired; cursor reset to now", account)
            return Outcome("none", _gmail_now(token, client), reset="expired")
        records = [r for r in answer.get("history") or [] if isinstance(r, dict)]
        next_page = answer.get("nextPageToken")
        for index, record in enumerate(records):
            record_id = str(record.get("id") or "")
            if not gmail_api.HISTORY_ID.fullmatch(record_id):
                continue
            added_ids = _added_message_ids(record)
            for offset, message_id in enumerate(added_ids):
                if message_id in decided:
                    continue
                checked += 1
                found = _gmail_seen(token, message_id, client)
                if found is None:
                    continue
                seen, thread_id, labels = found
                if "SENT" in labels or not gmail_api.GMAIL_ID.fullmatch(thread_id):
                    continue
                if not _decide(seen, filters=filters, is_own=is_own):
                    continue
                email = read_full(message_id)
                if email is None:
                    continue
                if offset + 1 < len(added_ids):
                    # The record adds more after the match: resume before the
                    # record and skip its messages up to and including this one.
                    next_cursor = f"{position}+" + ",".join(added_ids[:offset + 1])
                    more = True
                else:
                    next_cursor = record_id
                    more = index + 1 < len(records) or bool(next_page)
                return Outcome(
                    "new", next_cursor, more=more, email=email,
                    trigger={"kind": "gmail", "account": account,
                             "thread_id": thread_id, "message_id": message_id},
                )
            position = record_id
            if checked >= MAX_CHECKED:
                return Outcome("none", position)
        if not next_page:
            current = str(answer.get("historyId") or "")
            if gmail_api.HISTORY_ID.fullmatch(current) and int(current) > int(position):
                position = current
            return Outcome("none", position)
        page_token = next_page
    return Outcome("none", position)


# --- IMAP -------------------------------------------------------------------


def imap_next(
    cursor: str | None,
    *,
    uidvalidity: int,
    uidnext: int,
    account: str,
    folder: str,
    filters: Filters,
    is_own: Callable[[str], bool],
    list_uids: Callable[[int], list[int]],
    fetch_seen: Callable[[list[int]], list[Seen]],
    read_full: Callable[[int], object | None],
) -> Outcome:
    """The first new message at or after ``cursor``'s UID in ``folder``.

    ``uidvalidity`` and ``uidnext`` are the selected folder's own, read by the
    caller; ``list_uids(n)`` is the UIDs from ``n`` up, ``fetch_seen(uids)``
    their headers and ``read_full(uid)`` one whole message (None when gone).
    A message that cannot be parsed is ``Seen.unreadable`` and reported, with a
    stand-in from ``read_full``, so it is neither skipped for good nor left to
    hold the job at its UID.
    """
    now = f"{uidvalidity}:{uidnext}"
    if cursor is None:
        return Outcome("none", now, reset="first_run")
    parsed = _IMAP_CURSOR.fullmatch(cursor)
    if parsed is None:
        logger.warning("email watch: %s cursor is unreadable; starting from now", account)
        return Outcome("none", now, reset="unreadable_cursor")
    validity, start = int(parsed.group(1)), int(parsed.group(2))
    if validity != uidvalidity:
        logger.info("email watch: %s %s UIDVALIDITY changed; cursor reset to now", account, folder)
        return Outcome("none", now, reset="uidvalidity")

    # `n:*` answers the highest UID even below n (RFC 3501), so filter here.
    uids = sorted(uid for uid in list_uids(start) if uid >= start)
    if not uids:
        return Outcome("none", f"{validity}:{start}")
    window = uids[:MAX_CHECKED]
    by_uid = {int(seen.ref): seen for seen in fetch_seen(window)}
    for position, uid in enumerate(window):
        seen = by_uid.get(uid)
        if seen is None or not _decide(seen, filters=filters, is_own=is_own):
            continue
        email = read_full(uid)
        if email is None:
            continue
        return Outcome(
            "new", f"{validity}:{uid + 1}", more=position + 1 < len(uids), email=email,
            trigger={"kind": "imap", "account": account, "folder": folder,
                     "uidvalidity": validity, "uid": uid},
        )
    return Outcome("none", f"{validity}:{window[-1] + 1}")
