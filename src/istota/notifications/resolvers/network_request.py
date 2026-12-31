"""A user asked the admins to let programs in their chats reach a site.

One row for each admin and request, written in the transaction that files it
(`rooms.network_requests.create`), in the web process or a skill CLI, so the pushes
are handed to the daemon. **The title and body name the user and nothing else.** The
host and the reason of a request from a chat are a model's words, and an alert push
may be routed into a shared room (#638). They are read on the admin page.

There is no Approve here for the same reason: an admin has to read the host and the
reason first. Review is a link and answers nothing, so an admin who leaves the request
to another may dismiss the row.

Object-backed: open while the request is pending. The badge counts rows without
running a resolver, so whatever settles a request calls `close_all`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from istota.notifications.resolvers._common import (
    coerce_object_id, object_dedup_key, resolve_for, row_kwargs,
)

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView

logger = logging.getLogger(__name__)

SOURCE = "network_request"
OBJECT_TYPE = "network_request"
SEVERITY = "warning"
TITLE = "A user asks for network access"
PAGE = "/admin/network"


def dedup_key(request_id: int) -> str:
    return object_dedup_key("request", int(request_id))


def body_for(config: "Config", user_id: str) -> str:
    from istota.notifications.keepers import account_label

    return f"{account_label(config, user_id)} asks for access to a site. Review it in Istota."


def tell(
    conn: "sqlite3.Connection", config: "Config", request: dict, admin_ids: list[str],
) -> None:
    """Write a row for each admin and leave the pushes to the daemon, on the caller's
    transaction."""
    from istota.notifications.store import hand_to_daemon, write_notification

    body = body_for(config, request["user_id"])
    hand_to_daemon(conn, [
        write_notification(
            conn, admin_id, link=PAGE,
            **row_kwargs(
                source=SOURCE, dedup_key=dedup_key(request["id"]), title=TITLE, body=body,
                severity=SEVERITY, actionable=True, object_type=OBJECT_TYPE,
                object_id=str(request["id"]),
            ),
        )
        for admin_id in admin_ids
    ])


def close_all(conn: "sqlite3.Connection", request_id: int, *, by: str) -> None:
    """Close the request's row for everybody who holds one, on the caller's transaction.

    By row and not by who is an admin now, since one may have lost that since."""
    holders = conn.execute(
        "SELECT user_id FROM notifications "
        "WHERE source = ? AND object_type = ? AND object_id = ? AND state = 'open'",
        (SOURCE, OBJECT_TYPE, str(request_id)),
    ).fetchall()
    for (user_id,) in holders:
        resolve_for(conn, user_id, SOURCE, OBJECT_TYPE, request_id, by=by)


class NetworkRequestResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.notifications.sources import NotificationAction, NotificationView
        from istota.rooms import network_requests

        request_id = coerce_object_id(row, noun="network request", logger=logger)
        request = network_requests.get(conn, request_id) if request_id is not None else None
        if request is None or request["status"] != "pending":
            return None
        if row.user_id not in network_requests.admin_ids(conn, config):
            return None
        return NotificationView(
            title=TITLE,
            body=body_for(config, request["user_id"]),
            severity=SEVERITY,
            link=PAGE,
            actions=(NotificationAction(
                id="review", label="Review", kind="primary", method="LINK", href=PAGE,
            ),),
            dismissible=True,
        )


RESOLVER = NetworkRequestResolver()
