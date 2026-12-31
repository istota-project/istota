"""An admin's decision on a host a user's chats asked to reach.

The one caller of `egress.approve_chat_host`, and called from the web routes alone: an
import from a skill, a deferred handler or `rooms/network_requests.py` fails
`tests/test_egress_grants.py`. The routes decide who may call what. `approve` and
`deny` are an admin's, and `revoke` is an admin's or the user's own.

The grant, the request row and the notifications change in the caller's one
transaction. The grant goes first, so a host it refuses leaves nothing behind even for
a caller that commits after the refusal.

A log line names the users and the request, never the host, the reason or the note.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING

from istota import db
from istota.notifications.resolvers import network_request, network_request_answer
from istota.rooms import egress, network_requests

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

MAX_NOTE_CHARS = 300


class AlreadyDecided(Exception):
    """The request was settled first, by another admin or by the user."""


def approve(
    conn: sqlite3.Connection, config: "Config", request_id: int, *, admin_id: str, note: str = "",
) -> dict:
    """Let the user's own chats reach the host. The settled request.

    Raises `LookupError` for no such request and `AlreadyDecided` for one that is not
    waiting, as `deny` does.
    """
    request = _waiting(conn, request_id)
    egress.approve_chat_host(conn, request["user_id"], request["host"])
    return _settle(conn, config, request, "approved", admin_id, note)


def deny(
    conn: sqlite3.Connection, config: "Config", request_id: int, *, admin_id: str, note: str = "",
) -> dict:
    """Refuse a request, which the user may make again."""
    return _settle(conn, config, _waiting(conn, request_id), "denied", admin_id, note)


def revoke(
    conn: sqlite3.Connection, config: "Config", user_id: str, host: str, *, by: str,
) -> bool:
    """Take an approved host off a user's chats. Whether there was one.

    The user hears of it unless `by` is them. A task already running keeps its list.
    """
    network_requests.begin(conn)
    if not egress.remove_chat_host(conn, user_id, host):
        return False
    request_id = _approved_request(conn, user_id, host)
    if request_id is not None:
        conn.execute(
            "UPDATE network_requests SET status = 'revoked', decided_by = ?, decided_at = ? "
            "WHERE id = ?", (by, db.iso_utc_now(), request_id),
        )
        network_request_answer.close(conn, user_id, request_id, by="web")
    if by != user_id:
        network_request_answer.write(
            conn, config, user_id, status="revoked", decided_by=by, request_id=request_id)
    logger.info("network_grant_revoked user=%s by=%s request=%s", user_id, by, request_id)
    return True


def list_grants(conn: sqlite3.Connection, user_id: str | None = None) -> list[dict]:
    """Every host approved for a user's chats, or for this one's, and who approved it.

    A grant with no request behind it lists with those fields None, so that each one
    can be taken off.
    """
    return [dict(row) for row in conn.execute(
        "SELECT g.user_id, g.entry AS host, r.decided_by, r.decided_at, r.reason "
        "FROM egress_grants g LEFT JOIN network_requests r ON r.id = ("
        "  SELECT max(id) FROM network_requests WHERE user_id = g.user_id "
        "  AND host = g.entry AND status = 'approved') "
        "WHERE g.subject = ? AND (? IS NULL OR g.user_id = ?) ORDER BY g.user_id, g.entry",
        (egress.CHAT_SUBJECT, user_id, user_id),
    )]


def _waiting(conn: sqlite3.Connection, request_id: int) -> dict:
    network_requests.begin(conn)
    request = network_requests.get(conn, request_id)
    if request is None:
        raise LookupError("no such network request")
    if request["status"] != "pending":
        raise AlreadyDecided
    return request


def _settle(
    conn: sqlite3.Connection, config: "Config", request: dict, status: str, admin_id: str, note: str,
) -> dict:
    request_id, user_id = request["id"], request["user_id"]
    decision = {
        "status": status, "decided_by": admin_id, "decided_at": db.iso_utc_now(),
        "note": " ".join(note.split())[:MAX_NOTE_CHARS].strip(),
    }
    conn.execute(
        "UPDATE network_requests SET status = :status, decided_by = :decided_by, "
        "decided_at = :decided_at, note = :note WHERE id = :id",
        {**decision, "id": request_id},
    )
    network_request.close_all(conn, request_id, by="web")
    network_request_answer.write(
        conn, config, user_id, status=status, decided_by=admin_id, request_id=request_id)
    logger.info(
        "network_request_%s user=%s admin=%s request=%d", status, user_id, admin_id, request_id)
    return {**request, **decision}


def _approved_request(conn: sqlite3.Connection, user_id: str, host: str) -> int | None:
    """The newest approved request for a host, which is the one its grant came from."""
    try:
        host = network_requests.public_host(host)
    except network_requests.RequestRefused:
        return None
    row = conn.execute(
        "SELECT max(id) FROM network_requests "
        "WHERE user_id = ? AND host = ? AND status = 'approved'", (user_id, host),
    ).fetchone()
    return row[0]
