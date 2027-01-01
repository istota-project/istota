"""A rule found something odd in where a task sent, and the admins are to look at it.

One row for each admin and finding, written by `Checkpoint._find` in the finding's own
transaction. `for_finished_task` runs in the web process too, so the pushes always go
through the daemon. **The title and body name the user and nothing else**: an alert push
may be routed into a shared room (#638), and a destination can carry data by itself.

The link is the page and not the finding, since `sources.SAFE_PATH_RE` takes no query.
It answers nothing, so an admin who leaves the finding to another may dismiss the row.

Object-backed: open while the finding is. The badge counts rows without running a
resolver, so whatever closes or deletes a finding calls `close`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from istota.notifications.resolvers._common import (
    coerce_object_id, object_dedup_key, resolve_for_everyone, row_kwargs,
)

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView

logger = logging.getLogger(__name__)

SOURCE = "traffic_finding"
OBJECT_TYPE = "traffic_finding"
SEVERITY = "warning"
TITLE = "Check what a task sent"
PAGE = "/admin/network"
#: Findings of one attempt that get a row. One task can raise 200.
MAX_TOLD = 5


def dedup_key(finding_id: int) -> str:
    return object_dedup_key("finding", int(finding_id))


def body_for(config: "Config", user_id: str, *, more: bool = False) -> str:
    from istota.notifications.keepers import account_label

    body = (
        f"A task of {account_label(config, user_id)} sent something that looks odd. "
        "Review it in Istota.")
    return f"{body} There are more on the page." if more else body


def tell(
    conn: "sqlite3.Connection", config: "Config", user_id: str, finding_ids: list[int],
) -> None:
    """Write the rows about one attempt of ``user_id``'s and leave the pushes to the
    daemon, on the caller's transaction."""
    from istota.notifications.store import hand_to_daemon, write_notification
    from istota.rooms.network_requests import admin_ids

    if not finding_ids or not config.traffic.notify:
        return
    told = finding_ids[:MAX_TOLD]
    admins = admin_ids(conn, config)
    for finding_id in told:
        more = finding_id == told[-1] and len(finding_ids) > len(told)
        body = body_for(config, user_id, more=more)
        hand_to_daemon(conn, [
            write_notification(
                conn, admin_id, link=PAGE,
                **row_kwargs(
                    source=SOURCE, dedup_key=dedup_key(finding_id), title=TITLE, body=body,
                    severity=SEVERITY, actionable=True, object_type=OBJECT_TYPE,
                    object_id=str(finding_id), params={"more": more},
                ),
            )
            for admin_id in admins
        ])


def close(conn: "sqlite3.Connection", finding_id: int, *, by: str) -> None:
    """Close the finding's row for everybody who holds one, on the caller's transaction."""
    resolve_for_everyone(conn, SOURCE, OBJECT_TYPE, finding_id, by=by)


class TrafficFindingResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.notifications.sources import NotificationAction, NotificationView
        from istota.outbound import store
        from istota.rooms.network_requests import admin_ids

        finding_id = coerce_object_id(row, noun="traffic finding", logger=logger)
        finding = store.finding(conn, finding_id) if finding_id is not None else None
        if finding is None or finding.state != store.OPEN:
            return None
        if row.user_id not in admin_ids(conn, config):
            return None
        return NotificationView(
            title=TITLE,
            body=body_for(config, finding.user_id, more=row.params.get("more") is True),
            severity=SEVERITY,
            link=PAGE,
            actions=(NotificationAction(
                id="review", label="Review", kind="primary", method="LINK", href=PAGE,
            ),),
            dismissible=True,
        )


RESOLVER = TrafficFindingResolver()
