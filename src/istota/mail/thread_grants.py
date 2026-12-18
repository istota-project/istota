"""Per-thread outbound grants: who Istota may mail on a thread without asking.

One row in ``email_thread_grants`` per ``(user, thread, folded address)``. A
grant is written only by a human act on that thread: the user dictating the
mail (``own_send``), approving a held draft to it (``draft_release``) or
answering yes to admit a newcomer (``inbound_admit``). Nothing here reads
``room_participants``, ``sent_emails`` or received mail, and nothing may
derive a grant from them: that would be the "Layer A" mistake
``outbound_policy`` warns about, where one stranger's mail authorized mailing
them for good.

A thread is a bot-box thread room's token, or on the Gmail account
``gmail:gmail:<threadId>`` (:func:`gmail_thread_key`), Gmail's own thread id.

A grant lapses after ``[email] thread_grant_idle_days`` with no mail from
Istota to that address on that thread (0 never lapses). Only the bot's sends
move the clock (``touch``), and a touch never revives a lapsed or revoked
grant; a fresh human act does, through ``grant``.

Every function works on the caller's connection and commits nothing.
Timestamps are second-precision ISO with a ``Z`` suffix, the
``lib.timestamps.iso_now_seconds`` format, so they compare as text.
"""

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from istota.config import Config

logger = logging.getLogger(__name__)

SOURCES = ("own_send", "draft_release", "inbound_admit")

_STAMP = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class GrantView:
    address: str
    source: str
    task_id: int | None
    granted_at: str
    last_used_at: str | None
    revoked_at: str | None
    live: bool


#: The Gmail account's slug, the one connected account with server-assigned
#: thread ids (`mail.accounts.RESERVED_SLUGS`).
_GMAIL_ACCOUNT = "gmail"
_GMAIL_KEY_PREFIX = f"gmail:{_GMAIL_ACCOUNT}:"


def gmail_thread_key(thread_id: object) -> str | None:
    """The grant key of a Gmail thread, or None when ``thread_id`` is not one."""
    from istota.mail.gmail_api import GMAIL_ID

    if not isinstance(thread_id, str) or not GMAIL_ID.fullmatch(thread_id):
        return None
    return _GMAIL_KEY_PREFIX + thread_id


def is_gmail_thread_key(key: object) -> bool:
    return (
        isinstance(key, str) and key.startswith(_GMAIL_KEY_PREFIX)
        and gmail_thread_key(key[len(_GMAIL_KEY_PREFIX):]) == key
    )


def address_key(address: str | None) -> str | None:
    """The folded addr-spec a grant is keyed on, or None.

    The fold is the thread room's own (`threads.fold`), so a grant matches the
    addresses the room records.
    """
    # Local: `transport.email` imports the inbound poll, whose admission path
    # writes grants through this module.
    from istota.transport.email.threads import fold  # noqa: PLC0415

    key = fold(parseaddr(address or "")[1])
    return key if "@" in key else None


def grantable(config: Config, user_id: str, addresses) -> list[str]:
    """The folded addresses a writer grants out of ``addresses``.

    The bot's own addresses and the user's are left out: the gate clears the
    user's anyway and never mails the bot's, so a grant on either is only a
    line on the thread's page. Deduplicated, in the order given.
    """
    from istota.mail.ownership import is_bot_address  # noqa: PLC0415
    from istota.mail.support import own_addresses  # noqa: PLC0415

    own = own_addresses(config, user_id)
    keys: list[str] = []
    for address in addresses:
        key = address_key(address)
        if key is None or key in keys or key in own or is_bot_address(config, key):
            continue
        keys.append(key)
    return keys


def own_send_address(conn: sqlite3.Connection, config: Config, task) -> str | None:
    """The one untrusted address the user named for a fresh send, or None.

    Read from the user's own words in ``task`` and nothing else: the prompt of
    their own strong, attended, private turn (`assignments.caller`), or the
    body of their own mail in their private email room. Attachment names are
    cut first, then whatever the user pasted rather than wrote
    (:func:`_users_words`). Of the addresses found, the bot's and the trusted
    ones are dropped; the user's own still count, so "email bob, my address
    is me" names two people. Exactly one left, and not the user's own, is the
    answer; none or several is None, so a pasted mail or a list of people is
    held (#1325 decision 2).

    The send seam asks it while the task runs, and the sent-mail replay asks
    it again from the finished row before it grants. Raises what the reads
    raise.
    """
    from istota.lib.addresses import addresses_in_text
    from istota.mail.ownership import is_bot_address
    from istota.mail.support import own_addresses

    text = _users_own_text(conn, config, task)
    if not text:
        return None
    own = own_addresses(config, task.user_id)
    named: list[str] = []
    for found in addresses_in_text(_users_words(text)):
        key = address_key(found)
        if key is None or key in named or is_bot_address(config, key):
            continue
        if key not in own and config.is_trusted_email_sender(task.user_id, key, conn):
            continue
        named.append(key)
    if len(named) != 1 or named[0] in own:
        return None
    return named[0]


# A header line of a pasted or forwarded mail: its addresses are the mail's
# people, not anyone the user named.
_HEADER_LINE = re.compile(r"^\s*(?:from|to|cc|bcc|reply-to|sender)\s*:", re.IGNORECASE)


def _users_words(text: str) -> str:
    """``text`` without what the user did not write.

    The quoted history is cut where a mail reader cuts it (`threads.new_text`:
    an attribution line and what follows, a forward marker, ``>`` lines), and
    each header-shaped line left is dropped.
    """
    from istota.transport.email.threads import new_text

    kept = [line for line in new_text(text).splitlines() if not _HEADER_LINE.match(line)]
    return "\n".join(kept)


def verified_own_send(
    conn: sqlite3.Connection, config: Config, task, *, claimed: object, recipients,
    message_id: str, in_reply_to: str | None, references: str | None, room,
) -> str | None:
    """The address a sent-mail record's ``own_send_address`` may be granted, or None.

    Every argument but ``task`` comes off a file the task wrote, or from what
    that file named, so none is believed. The address must be the one the
    send seam recorded host-side for this task and ``message_id``
    (:func:`record_own_send`), which it does only for a fresh send it cleared
    under ``outside_threads``; worked out again from the task row, it must
    still equal the claim and be among the recipients. ``room`` must be the
    one minted for ``message_id`` itself, with no threading headers: a fresh
    send starts its own thread, and an entry naming another thread's ids would
    land the grant there. A disagreement is a WARNING naming the task, never
    the addresses.
    """
    from istota.mail.ownership import parse_message_ids

    claimed_key = address_key(claimed) if isinstance(claimed, str) else None
    recorded = _recorded_own_send(
        conn, user_id=task.user_id, task_id=task.id, message_id=message_id,
    )
    fresh = (
        not in_reply_to and not references and room is not None
        and parse_message_ids(message_id) == [room.ref]
    )
    expected = own_send_address(conn, config, task)
    sent_to = {address_key(r) for r in recipients if isinstance(r, str)}
    if (
        claimed_key is None or not fresh or recorded is None
        or expected != claimed_key or recorded != claimed_key or expected not in sent_to
    ):
        logger.warning(
            "Task %s: the sent mail's own_send address is not one this task's "
            "send recorded on a thread of its own; no grant written", task.id,
        )
        return None
    return expected


def verified_gmail_own_send(
    conn: sqlite3.Connection, config: Config, task, *, claimed: object,
    thread_key: object, message_id: object,
) -> str | None:
    """The address a Gmail ``mail_grants`` entry may be granted, or None.

    The Gmail counterpart of :func:`verified_own_send`, with the same
    distrust of every argument but ``task``. The send seam must have recorded
    this task's send of ``message_id`` with ``address`` and the Gmail thread
    Gmail started for it, which it does only for a fresh send with no
    threading headers and no thread of its own; worked out again from the
    task row, the address must still be the claim; and the user must still
    have Gmail connected. A disagreement is a WARNING naming the task.
    """
    from istota.mail.gmail_api import gmail_access

    claimed_key = address_key(claimed) if isinstance(claimed, str) else None
    recorded = _recorded_own_send_row(
        conn, user_id=task.user_id, task_id=task.id, message_id=message_id,
    )
    if (
        claimed_key is None or not is_gmail_thread_key(thread_key) or recorded is None
        or recorded["address"] != claimed_key or recorded["thread_key"] != thread_key
        or own_send_address(conn, config, task) != claimed_key
        or gmail_access(conn, config, task.user_id) is None
    ):
        logger.warning(
            "Task %s: the Gmail own_send entry is not one this task's send "
            "recorded on a thread of its own; no grant written", task.id,
        )
        return None
    return claimed_key


def record_own_send(
    conn: sqlite3.Connection, *, user_id: str, task_id: int, message_id: str,
    address: str, thread_key: str | None = None, now: datetime | None = None,
) -> None:
    """Record that a fresh send for ``task_id`` went out as ``message_id`` and
    cleared ``address`` as the one the user named.

    Written by the send seam, host-side, once the mail has gone: the proof
    :func:`verified_own_send` and :func:`verified_gmail_own_send` ask for,
    since the files the replay reads are the task's own. ``thread_key`` is the
    Gmail thread Gmail started for the send, None on the bot box.
    """
    key = address_key(address)
    if key is None or not message_id:
        raise ValueError("an own_send record needs an address and a Message-ID")
    if thread_key is not None and not is_gmail_thread_key(thread_key):
        raise ValueError("an own_send record's thread is a Gmail thread key")
    conn.execute(
        "INSERT OR IGNORE INTO email_own_sends "
        "(user_id, task_id, message_id, address, thread_key, sent_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, task_id, message_id, key, thread_key, _stamp(now)),
    )


def _recorded_own_send(
    conn: sqlite3.Connection, *, user_id: str, task_id: int, message_id: object,
) -> str | None:
    row = _recorded_own_send_row(conn, user_id=user_id, task_id=task_id, message_id=message_id)
    if row is None or row["thread_key"] is not None:
        return None
    return row["address"]


def _recorded_own_send_row(
    conn: sqlite3.Connection, *, user_id: str, task_id: int, message_id: object,
):
    if not isinstance(message_id, str) or not message_id:
        return None
    return conn.execute(
        "SELECT address, thread_key FROM email_own_sends "
        "WHERE user_id = ? AND task_id = ? AND message_id = ?",
        (user_id, task_id, message_id),
    ).fetchone()


#: A record is read by the replay minutes after the send, a confirmed re-run
#: included; past this it can only be a task that never replayed.
OWN_SEND_RETENTION_DAYS = 7


def prune_own_sends(conn: sqlite3.Connection, *, now: datetime | None = None) -> int:
    """Delete own_send records older than :data:`OWN_SEND_RETENTION_DAYS`."""
    cutoff = _stamp((now or datetime.now(timezone.utc)) - timedelta(days=OWN_SEND_RETENTION_DAYS))
    cursor = conn.execute("DELETE FROM email_own_sends WHERE sent_at < ?", (cutoff,))
    return cursor.rowcount


def _users_own_text(conn: sqlite3.Connection, config: Config, task) -> str | None:
    """What the user typed for ``task``, attachment names cut, or None."""
    from istota.assignments.caller import turn_assurance
    from istota.lib.attachment_names import cut_attachment_names

    if task.source_type == "email":
        text = _private_email_turn_text(conn, config, task)
    elif turn_assurance(conn, task) == "strong":
        text = task.prompt
    else:
        return None
    if text is None:
        return None
    return cut_attachment_names(text, task.attachments)


def _private_email_turn_text(conn: sqlite3.Connection, config: Config, task) -> str | None:
    """The body of the user's own mail in their private email room, or None.

    A correspondent's mail is not the user's text, which is why the user-turn
    predicate refuses email; the private email room holds only the user's own
    mail, which the inbound self-claim check admitted or held.
    """
    from istota import db
    from istota.mail.support import own_addresses, parse_email_prompt
    from istota.rooms.scopes import turn_author
    from istota.transport.email.threads import private_room_for_task

    token = private_room_for_task(conn, task)
    if token is None:
        return None
    room = db.get_room(conn, token)
    if room is None or room.user_id != task.user_id:
        return None
    if turn_author(conn, task, own_addresses=own_addresses(config, task.user_id)) != "own":
        return None
    parsed = parse_email_prompt(task.prompt or "")
    return parsed[1] if parsed is not None else None


def _stamp(now: datetime | None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime(_STAMP)


def _is_live(config: Config, row, now: datetime | None) -> bool:
    if row["revoked_at"] is not None:
        return False
    idle_days = config.email.thread_grant_idle_days
    if idle_days == 0:
        return True
    cutoff = _stamp((now or datetime.now(timezone.utc)) - timedelta(days=idle_days))
    last = max(row["granted_at"], row["last_used_at"] or "")
    return last >= cutoff


def _rows(conn: sqlite3.Connection, user_id: str, thread_key: str, addresses: list[str]):
    marks = ", ".join("?" for _ in addresses)
    return conn.execute(
        "SELECT id, granted_at, last_used_at, revoked_at FROM email_thread_grants "
        f"WHERE user_id = ? AND thread_key = ? AND address IN ({marks})",
        (user_id, thread_key, *addresses),
    ).fetchall()


def grant(
    conn: sqlite3.Connection, *, user_id: str, thread_key: str, address: str,
    source: str, task_id: int | None, now: datetime | None = None,
) -> None:
    """Grant ``address`` on ``thread_key``, or renew an existing grant.

    A revoked or lapsed grant is reset as if new: a fresh human act is a new
    decision, and revocation stops automatic replies rather than blacklisting.
    Raises ValueError for an unknown source, an empty thread or something
    that is not an address.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown grant source: {source!r}")
    if not thread_key:
        raise ValueError("a grant needs a thread")
    key = address_key(address)
    if key is None:
        raise ValueError("a grant needs an address")
    conn.execute(
        "INSERT INTO email_thread_grants "
        "(user_id, thread_key, address, source, task_id, granted_at) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (user_id, thread_key, address) DO UPDATE SET "
        "source = excluded.source, task_id = excluded.task_id, "
        "granted_at = excluded.granted_at, last_used_at = NULL, revoked_at = NULL",
        (user_id, thread_key, key, source, task_id, _stamp(now)),
    )


def is_live(
    conn: sqlite3.Connection, config: Config, *, user_id: str, thread_key: str,
    address: str, now: datetime | None = None,
) -> bool:
    """Whether a live grant lets Istota mail ``address`` on ``thread_key``.

    Raises what the read raises, so a gate reading it fails closed.
    """
    key = address_key(address)
    if key is None or not thread_key:
        return False
    rows = _rows(conn, user_id, thread_key, [key])
    return bool(rows) and _is_live(config, rows[0], now)


def touch(
    conn: sqlite3.Connection, config: Config, *, user_id: str, thread_key: str,
    addresses, now: datetime | None = None,
) -> None:
    """Record a send to ``addresses`` on ``thread_key``: live grants only.

    A lapsed or revoked grant is left as it is, so a send that went out for
    another reason never revives one.
    """
    keys = sorted({k for k in (address_key(a) for a in addresses) if k is not None})
    if not keys or not thread_key:
        return
    stamp = _stamp(now)
    for row in _rows(conn, user_id, thread_key, keys):
        if _is_live(config, row, now):
            conn.execute(
                "UPDATE email_thread_grants SET last_used_at = ? WHERE id = ?",
                (stamp, row["id"]),
            )


def revoke(conn: sqlite3.Connection, *, user_id: str, thread_key: str, address: str) -> bool:
    """Revoke the grant; False when there was no unrevoked one."""
    key = address_key(address)
    if key is None or not thread_key:
        return False
    cursor = conn.execute(
        "UPDATE email_thread_grants SET revoked_at = ? "
        "WHERE user_id = ? AND thread_key = ? AND address = ? AND revoked_at IS NULL",
        (_stamp(None), user_id, thread_key, key),
    )
    return cursor.rowcount > 0


def for_thread(
    conn: sqlite3.Connection, config: Config, *, user_id: str, thread_key: str,
    now: datetime | None = None,
) -> list[GrantView]:
    """Every grant on the thread, revoked ones included, oldest grant first."""
    rows = conn.execute(
        "SELECT address, source, task_id, granted_at, last_used_at, revoked_at "
        "FROM email_thread_grants WHERE user_id = ? AND thread_key = ? "
        "ORDER BY granted_at, id",
        (user_id, thread_key),
    ).fetchall()
    views = []
    for row in rows:
        views.append(GrantView(
            address=row["address"],
            source=row["source"],
            task_id=row["task_id"],
            granted_at=row["granted_at"],
            last_used_at=row["last_used_at"],
            revoked_at=row["revoked_at"],
            live=_is_live(config, row, now),
        ))
    return views
