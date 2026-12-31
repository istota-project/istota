"""A user's request that programs in their own chats may reach one public host.

A row in `network_requests` is a question to the install's admins, and grants nothing:
the grant is a row in `egress_grants` under `egress.CHAT_SUBJECT`, and only an admin's
decision writes one. This module files, withdraws, reads and prunes, and it names no
writer of grants, so a skill CLI may import it (`tests/test_egress_grants.py`).

    pending -> approved | denied        an admin decided
    pending -> withdrawn                the user took it back
    approved -> revoked                 the grant was taken off again

**A refused connection files nothing.** A page can make a task try any name, so what
separates a request from an attack is a person's yes to the exact host. Settings has
that from the signed-in person who typed it, and a chat from `confirmed_host`.

The host and the reason of a chat request are a model's words. They go on a page an
admin opens, never into a log line, a push or a stored notification.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from istota import confirmations
from istota import config as istota_config
from istota.rooms import egress
from istota.sandbox.net_guard import is_own_host

if TYPE_CHECKING:
    from istota import db
    from istota.config import Config

logger = logging.getLogger(__name__)

MAX_PENDING_PER_USER = 5
MAX_REASON_CHARS = 300
RETENTION_DAYS = 180
_MAX_LISTED = 500

_MESSAGES = {
    "not_a_public_host": "Name one public host, such as api.example.com, with no other port.",
    "own_host": "That is Istota's own address.",
    "already_allowed": "Your chats can already reach that host.",
    "no_admin": "Istota has no administrator who could decide this.",
    "too_many": (
        f"You already have {MAX_PENDING_PER_USER} requests waiting. "
        "Withdraw one, or wait for a decision."
    ),
}
#: Every `RequestRefused.reason`. An `invalid_host` carries the parser's own text.
REASONS = frozenset({"invalid_host", *_MESSAGES})

#: What may stand around a host in a sentence: quotes, brackets and punctuation.
_AROUND_A_HOST = "\"'`.,:;()?!"


class RequestRefused(ValueError):
    """A request nobody can file. `reason` is one of `REASONS`, the text for the person."""

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(message or _MESSAGES[reason])
        self.reason = reason


def public_host(text: object) -> str:
    """The one public host `text` names, in the form a request holds, or `RequestRefused`."""
    try:
        entry = egress.parse_entry(text)
    except egress.EntryRefused as exc:
        raise RequestRefused("invalid_host", str(exc)) from None
    if entry.kind != "host":
        raise RequestRefused("not_a_public_host")
    return entry.value


def confirmed_host(task: "db.Task", host: str) -> bool:
    """Whether a person said yes, in this task, to an action that names this exact host.

    The daemon keeps the approved action on the task's last gate entry, where the
    sandbox cannot write it. A whole word of it has to be the host, since a longer name
    holding it is somebody else's. The word is taken from what a phone prompt shows, so
    a name past its cut, which that person never saw, does not count.
    """
    if not task.confirmed_at:
        return False
    # An earlier question's yes leaves `confirmed_at` set while a later one is open.
    asked = confirmations.gates_of(task.execution_trace)
    if not asked or asked[-1].get("outcome") != "approved":
        return False
    action = confirmations.declared_action(task)
    if action is None:
        return False
    try:
        wanted = public_host(host)
    except RequestRefused:
        return False
    for word in confirmations.phone_action(action).split():
        named = word.strip(_AROUND_A_HOST)
        # Lowercasing turns a few other letters, such as the Kelvin sign, into ASCII.
        if named.isascii() and named.lower() == wanted:
            return True
    return False


def yes_is_spent(conn: sqlite3.Connection, task: "db.Task", host: str) -> bool:
    """Whether the task's yes to this host already led to a request that has ended.

    A retry keeps the yes. Filing on it again would undo the user's own Withdraw, or
    put a denied host before the admins once more, with nobody having asked for that.
    """
    return conn.execute(
        "SELECT 1 FROM network_requests WHERE task_id = ? AND user_id = ? AND host = ? "
        "AND status IN ('withdrawn', 'denied', 'revoked') "
        "AND julianday(created_at) >= julianday(?)",
        (task.id, task.user_id, host, task.confirmed_at),
    ).fetchone() is not None


def admin_ids(conn: sqlite3.Connection, config: "Config") -> list[str]:
    """Who can decide a request: the users `webui.app._user_is_web_admin` lets in.

    An empty admins file names nobody, since the admin pages are closed then too.
    """
    if config.web.has_method("none"):
        return [config.local_user_id]
    return sorted(
        user_id for user_id in istota_config.stored_user_ids(conn)
        if config.is_named_admin(user_id)
    )


def create(
    conn: sqlite3.Connection, config: "Config", user_id: str, host: str, reason: str,
    *, via: str, task_id: int | None = None,
) -> tuple[dict, bool]:
    """File a request and tell the admins, on the caller's transaction.

    Returns the row and whether it is new: a host already waiting for this user keeps
    its first request and tells nobody again. Raises `RequestRefused` and writes
    nothing where no request can be filed.
    """
    from istota.notifications.resolvers.task_alert import flatten
    from istota.webui.origin import own_hosts

    wanted = public_host(host)
    if is_own_host(wanted, own_hosts(config)):
        raise RequestRefused("own_host")
    begin(conn)
    # Without the connection this is `extra_hosts` alone, as `host:port`.
    if f"{wanted}:443" in egress.operator_endpoints(None, config, user_id).endpoints:
        raise RequestRefused("already_allowed")
    if wanted in egress.approved_hosts(conn, user_id, egress.CHAT_SUBJECT):
        raise RequestRefused("already_allowed")
    if not admin_ids(conn, config):
        raise RequestRefused("no_admin")
    waiting = conn.execute(
        "SELECT * FROM network_requests WHERE user_id = ? AND status = 'pending'", (user_id,),
    ).fetchall()
    for row in waiting:
        if row["host"] == wanted:
            return dict(row), False
    if len(waiting) >= MAX_PENDING_PER_USER:
        raise RequestRefused("too_many")
    request_id = conn.execute(
        "INSERT INTO network_requests (user_id, host, reason, created_via, task_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user_id, wanted, flatten(reason)[:MAX_REASON_CHARS].strip(), via, task_id, _now()),
    ).lastrowid
    request = dict(conn.execute(
        "SELECT * FROM network_requests WHERE id = ?", (request_id,)).fetchone())
    _tell_admins(conn, config, request)
    logger.info("network_request_filed user=%s request=%d via=%s", user_id, request["id"], via)
    return request, True


def withdraw(conn: sqlite3.Connection, user_id: str, request_id: int) -> bool:
    """Take back the user's own waiting request. False when it is not that."""
    begin(conn)
    withdrawn = conn.execute(
        "UPDATE network_requests SET status = 'withdrawn', decided_at = ? "
        "WHERE id = ? AND user_id = ? AND status = 'pending'",
        (_now(), request_id, user_id),
    ).rowcount > 0
    if withdrawn:
        _close_for_admins(conn, request_id, by="web")
        logger.info("network_request_withdrawn user=%s request=%d", user_id, request_id)
    return withdrawn


def delete_for_user(conn: sqlite3.Connection, user_id: str) -> None:
    """Forget a removed user's requests, on the removal's transaction."""
    for row in conn.execute(
        "SELECT id FROM network_requests WHERE user_id = ? AND status = 'pending'", (user_id,),
    ).fetchall():
        _close_for_admins(conn, row["id"], by="system")
    conn.execute("DELETE FROM network_requests WHERE user_id = ?", (user_id,))


def get(conn: sqlite3.Connection, request_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM network_requests WHERE id = ?", (request_id,)).fetchone()
    return dict(row) if row is not None else None


def list_for_user(conn: sqlite3.Connection, user_id: str) -> list[dict]:
    """Everything a user asked for that is still kept, the newest first."""
    return _rows(conn, "WHERE user_id = ? ORDER BY id DESC", user_id)


def approved_hosts(conn: sqlite3.Connection, user_id: str) -> list[str]:
    """The hosts this user's chats may reach now, asked for or not."""
    return sorted(egress.approved_hosts(conn, user_id, egress.CHAT_SUBJECT))


def list_pending(conn: sqlite3.Connection) -> list[dict]:
    """What waits for an admin, from every user, the longest waiting first."""
    return _rows(conn, "WHERE status = 'pending' ORDER BY id")


def list_decided(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    """The newest decisions first. A withdrawn request was never decided."""
    return _rows(
        conn,
        "WHERE status IN ('approved', 'denied', 'revoked') "
        "ORDER BY julianday(decided_at) DESC, id DESC LIMIT ?",
        max(1, min(int(limit), _MAX_LISTED)),
    )


def prune(conn: sqlite3.Connection, *, older_than_days: int = RETENTION_DAYS) -> int:
    """Delete requests settled more than `older_than_days` ago.

    An approved one stays for as long as its grant does: it says who approved it.
    """
    if older_than_days <= 0:
        raise ValueError("retention must be positive")
    return conn.execute(
        "DELETE FROM network_requests WHERE status != 'pending' "
        "AND julianday(decided_at) < julianday('now', ?) "
        "AND NOT (status = 'approved' AND EXISTS ("
        "  SELECT 1 FROM egress_grants g WHERE g.user_id = network_requests.user_id "
        "  AND g.subject = ? AND g.entry = network_requests.host))",
        (f"-{int(older_than_days)} days", egress.CHAT_SUBJECT),
    ).rowcount


def _tell_admins(conn: sqlite3.Connection, config: "Config", request: dict) -> None:
    """Notify every one of `admin_ids` of a new request, on the caller's transaction."""
    from istota.notifications.resolvers import network_request

    network_request.tell(conn, config, request, admin_ids(conn, config))


def _close_for_admins(conn: sqlite3.Connection, request_id: int, *, by: str) -> None:
    """Close what `_tell_admins` wrote, for a request no admin can decide any more.

    `by` is a `notifications.resolved_by`.
    """
    from istota.notifications.resolvers import network_request

    network_request.close_all(conn, request_id, by=by)


def _rows(conn: sqlite3.Connection, where: str, *params: object) -> list[dict]:
    return [dict(row) for row in conn.execute(f"SELECT * FROM network_requests {where}", params)]


def begin(conn: sqlite3.Connection) -> None:
    """Take the write lock before the first read, unless the caller already has."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _now() -> str:
    from istota import db

    return db.iso_utc_now()
