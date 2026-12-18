"""Per-thread outbound grants: who Istota may mail on a thread without asking.

One row in ``email_thread_grants`` per ``(user, thread, folded address)``. A
grant is written only by a human act on that thread: the user dictating the
mail (``own_send``), approving a held draft to it (``draft_release``) or
answering yes to admit a newcomer (``inbound_admit``). Nothing here reads
``room_participants``, ``sent_emails`` or received mail, and nothing may
derive a grant from them: that would be the "Layer A" mistake
``outbound_policy`` warns about, where one stranger's mail authorized mailing
them for good.

A grant lapses after ``[email] thread_grant_idle_days`` with no mail from
Istota to that address on that thread (0 never lapses). Only the bot's sends
move the clock (``touch``), and a touch never revives a lapsed or revoked
grant; a fresh human act does, through ``grant``.

Every function works on the caller's connection and commits nothing.
Timestamps are second-precision ISO with a ``Z`` suffix, the
``lib.timestamps.iso_now_seconds`` format, so they compare as text.
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr

from istota.config import Config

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
