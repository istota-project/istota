"""What an admin decided about a site the user asked for, allowed them without being asked,
or took off again.

Written by `rooms.network_decisions` in the web process, on the decision's
transaction, with the push handed to the daemon.

**The stored text says who decided and never the site or the note**, since a push may
be routed into a shared room (#638). The bell reads both off the request, for the
signed-in user, and falls back to the stored text once the request is gone.

Fire-and-forget: it closes on being seen. A decision that undoes an earlier one closes
that one's row (`close`), and the resolver drops an answer the request has moved past.
"""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from istota.notifications.resolvers._common import (
    coerce_object_id, md_literal, md_quote, resolve_for, row_kwargs,
)

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView

logger = logging.getLogger(__name__)

SOURCE = "network_request_answer"
OBJECT_TYPE = "network_request"

TITLES = {
    "approved": "Network access approved",
    "denied": "Network access denied",
    "revoked": "Network access removed",
}
_SEVERITIES = {"approved": "success", "denied": "info", "revoked": "info"}

STATUS_NOTE = "This notice has no in-app action. It clears itself once you have seen it."


def dedup_key(status: str, request_id: int | None) -> str:
    """A grant with no request behind it can be taken off once, so its key is its own."""
    if request_id is None:
        return f"grant:{uuid.uuid4().hex}:{status}"
    return f"request:{int(request_id)}:{status}"


def was_asked(request: dict) -> bool:
    """Whether the user asked, and not an admin who allowed them a site by themselves."""
    return request["created_via"] != "admin"


def body_for(
    config: "Config", status: str, decided_by: str, host: str | None = None, *, asked: bool = True,
) -> str:
    """One sentence or two in markdown. Without `host` it is what may be stored and pushed."""
    from istota.notifications.keepers import account_label

    who = account_label(config, decided_by)
    if status == "approved" and not asked:
        site = f"`{host}`" if host else "a site"
        return f"{who} allowed {site} for your chats."
    if status == "approved":
        site = f"`{host}`" if host else "a site you asked for"
        return f"{who} approved {site}. Programs in your chats can reach it from your next message."
    if status == "denied":
        site = f"`{host}`" if host else "a site you asked for"
        return f"{who} did not approve {site}."
    site = f"`{host}`" if host else "a site"
    return f"{who} removed {site}. Programs in your chats cannot reach it from your next message on."


def write(
    conn: "sqlite3.Connection", config: "Config", user_id: str, *,
    status: str, decided_by: str, request_id: int | None, asked: bool = True,
) -> None:
    """Tell the user, on the caller's transaction, and leave the push to the daemon."""
    from istota.notifications.store import hand_to_daemon, write_notification

    if status not in TITLES:
        raise ValueError(f"unknown network request answer {status}")
    hand_to_daemon(conn, [write_notification(
        conn, user_id, **row_kwargs(
            source=SOURCE, dedup_key=dedup_key(status, request_id), title=TITLES[status],
            body=body_for(config, status, decided_by, asked=asked), severity=_SEVERITIES[status],
            object_type=OBJECT_TYPE,
            object_id=str(request_id) if request_id is not None else None,
            params={"status": status},
        ),
    )])


def close(conn: "sqlite3.Connection", user_id: str, request_id: int, *, by: str) -> int:
    """Close what the user was told about a request, on the caller's transaction."""
    return resolve_for(conn, user_id, SOURCE, OBJECT_TYPE, request_id, by=by)


class NetworkRequestAnswerResolver:
    source = SOURCE
    auto_resolve_on_seen = True

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.notifications.sources import NotificationView
        from istota.rooms import network_requests

        request = None
        if row.object_id is not None:
            request_id = coerce_object_id(row, noun="network request", logger=logger)
            request = network_requests.get(conn, request_id) if request_id is not None else None
        body = row.body
        if request is not None and request["user_id"] == row.user_id:
            status = request["status"]
            if status != row.params.get("status"):
                return None
            body = body_for(
                config, status, request["decided_by"] or "", request["host"], asked=was_asked(request))
            # A removal leaves the note of the approval on the request.
            if request["note"] and status != "revoked":
                body += "\n\n" + md_quote(md_literal(request["note"]))
        return NotificationView(
            title=row.title, body=body, severity=row.severity, actions=(), link=None,
            status_note=STATUS_NOTE,
        )


RESOLVER = NetworkRequestAnswerResolver()
