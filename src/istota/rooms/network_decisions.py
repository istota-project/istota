"""An admin's decision on a host a user's chats asked to reach, and on a site nobody
asked about: allowed or blocked, for everyone or for one user.

The one caller of `egress.approve_chat_host` and the one writer of `site_rules`, and
called from the web routes alone: an import from a skill, a deferred handler or
`rooms/network_requests.py` fails `tests/test_egress_grants.py`. The routes decide who
may call what. `revoke` is an admin's or the user's own, and the rest are an admin's.

**One user's allow is a grant with a request row, never a site rule**, so that the user
sees it and can remove it, and there is one list of them. A block takes nothing away: the
allows and grants it covers count again once it is removed.

The grant, the request row, the rule and the notifications change in the caller's one
transaction. What can refuse goes first, so a refusal leaves nothing behind even for a
caller that commits after it.

A log line names the users and the request, never the host, the reason or the note.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from istota import db
from istota.notifications.resolvers import network_request, network_request_answer
from istota.rooms import egress, network_requests, site_rules
from istota.rooms.network_requests import RequestRefused
from istota.sandbox.net_guard import is_own_host, resolved_name

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

MAX_NOTE_CHARS = 300
_NEEDED = "Istota needs that site itself."
_INSERT_RULE = (
    "INSERT INTO site_rules (host, user_id, rule, note, set_by, set_at) VALUES (?, ?, ?, ?, ?, ?)")


class AlreadyDecided(Exception):
    """The request was settled first, by another admin or by the user."""


def approve(
    conn: sqlite3.Connection, config: "Config", request_id: int, *, admin_id: str, note: str = "",
) -> dict:
    """Let the user's own chats reach the host. The settled request.

    Raises `LookupError` for no such request and `AlreadyDecided` for one that is not
    waiting, as `deny` does, and `RequestRefused` for a host that is blocked.
    """
    request = _waiting(conn, request_id)
    _refuse_blocked(conn, request["host"], request["user_id"])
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


def allow_site(
    conn: sqlite3.Connection, config: "Config", host: str,
    *, admin_id: str, user_id: str = "", note: str = "",
) -> None:
    """Open one public name to everyone, or to one user's chats.

    Whoever waits for that exact host is approved. For everyone that is a grant of their
    own, which stays when the rule is removed. Raises `RequestRefused` and writes nothing
    where it cannot be allowed.
    """
    from istota.webui.origin import own_hosts

    wanted = _allowable_host(host)
    if is_own_host(wanted, own_hosts(config)):
        raise RequestRefused("own_host", _NEEDED)
    network_requests.begin(conn)
    _refuse_blocked(conn, wanted, user_id)
    if wanted in site_rules.read(conn, user_id).allowed:
        raise RequestRefused("already_allowed", "That site is already allowed for everyone.")
    if wanted in egress.approved_hosts(conn, user_id, egress.CHAT_SUBJECT):
        raise RequestRefused("already_allowed", "That site is already allowed for this user's chats.")
    if user_id:
        # The user's own request stays where there is one, and is approved below.
        conn.execute(
            "INSERT INTO network_requests (user_id, host, created_via, created_at) "
            "VALUES (?, ?, 'admin', ?) ON CONFLICT DO NOTHING", (user_id, wanted, db.iso_utc_now()),
        )
    else:
        conn.execute(_INSERT_RULE, (wanted, "", "allow", _one_line(note), admin_id, db.iso_utc_now()))
    for request in network_requests.list_pending(conn):
        if request["host"] == wanted and user_id in ("", request["user_id"]):
            # A rule's note is for other admins, and a user reads their request's.
            approve(conn, config, request["id"], admin_id=admin_id, note=note if user_id else "")
    _log_rule("allow", user_id, admin_id)


def block_site(
    conn: sqlite3.Connection, config: "Config", host: str,
    *, admin_id: str, user_id: str = "", note: str = "",
) -> None:
    """Refuse a name and what is below it, or an address, to everyone or to one user.

    A request it covers is denied with the note, which that user reads. Raises
    `RequestRefused` and writes nothing where it cannot be blocked.
    """
    from istota.webui.origin import own_hosts

    target = site_rules.block_target(host)
    needed = [*own_hosts(config), urlsplit(config.nextcloud.url.strip()).hostname]
    if any(name and site_rules.blocking([target], name) for name in needed):
        raise RequestRefused("own_host", _NEEDED)
    network_requests.begin(conn)
    covering = site_rules.blocking(site_rules.read(conn, "").blocked, target)
    if covering is not None:
        raise RequestRefused("already_blocked", f"{covering} is already blocked for everyone.")
    if user_id and target in site_rules.read(conn, user_id).blocked:
        raise RequestRefused("already_blocked", f"{target} is already blocked for this user.")
    conn.execute(_INSERT_RULE, (target, user_id, "block", _one_line(note), admin_id, db.iso_utc_now()))
    for request in network_requests.list_pending(conn):
        if user_id in ("", request["user_id"]) and site_rules.blocking([target], request["host"]):
            deny(conn, config, request["id"], admin_id=admin_id, note=note)
    _log_rule("block", user_id, admin_id)


def remove_site_rule(
    conn: sqlite3.Connection, host: str, rule: str, *, user_id: str = "", by: str,
) -> bool:
    """Take one rule off, by the host as `site_rules.list_rules` has it. Whether there was
    one. `revoke` takes off one user's allow."""
    network_requests.begin(conn)
    removed = conn.execute(
        "DELETE FROM site_rules WHERE host = ? AND user_id = ? AND rule = ?", (host, user_id, rule),
    ).rowcount > 0
    if removed:
        logger.info("site_rule_removed rule=%s user=%s by=%s", rule, user_id or "*", by)
    return removed


def list_grants(conn: sqlite3.Connection, user_id: str | None = None) -> list[dict]:
    """Every host approved for a user's chats, or for this one's, who approved it and
    with what note.

    A grant with no request behind it lists with those fields None, so that each one
    can be taken off.
    """
    return [dict(row) for row in conn.execute(
        "SELECT g.user_id, g.entry AS host, r.decided_by, r.decided_at, r.reason, r.note "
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


def _refuse_blocked(conn: sqlite3.Connection, host: str, user_id: str) -> None:
    """Raise where a block for everyone covers the host, or one for this user."""
    entry = site_rules.blocking(site_rules.read(conn, user_id).blocked, host)
    if entry is not None:
        raise RequestRefused("blocked_site", f"Blocked by {entry}. Remove that block first.")


def _allowable_host(host: object) -> str:
    """The one public name ``host`` is. An address has a refusal of its own, since the
    parser's asks for a port, which an allow does not take either."""
    if isinstance(host, str):
        host = resolved_name(host.strip())
        if egress.names_address(host):
            raise RequestRefused("invalid_host", "Only a name can be allowed. An address can be blocked.")
    return network_requests.public_host(host)


def _log_rule(rule: str, user_id: str, admin_id: str) -> None:
    logger.info("site_rule_set rule=%s user=%s admin=%s", rule, user_id or "*", admin_id)


def _one_line(note: str) -> str:
    return " ".join(note.split())[:MAX_NOTE_CHARS].strip()


def _settle(
    conn: sqlite3.Connection, config: "Config", request: dict, status: str, admin_id: str, note: str,
) -> dict:
    request_id, user_id = request["id"], request["user_id"]
    decision = {
        "status": status, "decided_by": admin_id, "decided_at": db.iso_utc_now(),
        "note": _one_line(note),
    }
    conn.execute(
        "UPDATE network_requests SET status = :status, decided_by = :decided_by, "
        "decided_at = :decided_at, note = :note WHERE id = :id",
        {**decision, "id": request_id},
    )
    network_request.close_all(conn, request_id, by="web")
    network_request_answer.write(
        conn, config, user_id, status=status, decided_by=admin_id, request_id=request_id,
        asked=network_request_answer.was_asked(request))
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
