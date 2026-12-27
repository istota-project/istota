"""Somebody shared a relic with the user: one row for each share that newly opens for them.

`relics.sharing.make` decides who is told, writes the row in the share's own
transaction and hands the push to the daemon. **The title and body are fixed
text.** A relic's title is text its owner's agent wrote, and an alert push may
land in a room, so neither it nor the owner's name reaches the row or a push
(#638). The bell reads both live, as the user is served them, each flattened.

Fire-and-forget: seeing it closes it. The resolver also answers None once the
share no longer opens for the user, so a row never names a relic they cannot
open. A share that ends closes its rows itself (`close`), since the number on
the bell asks no resolver.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

SOURCE = "relic_share"
OBJECT_TYPE = "relic_share"
TITLE = "A relic was shared with you"
BODY = "Open Files to see it."
# The Relics view of Files; a server redirect adds its query.
LINK = "/files/relics"
_MAX_FIELD_CHARS = 120


def _dedup_key(share_id: str) -> str:
    return f"share:{share_id}"


def write(conn: "sqlite3.Connection", user_id: str, share_id: str) -> "RaiseResult | None":
    """Open the user's row for a share, on the caller's connection and transaction."""
    from istota.notifications.store import write_notification

    return write_notification(
        conn, user_id, source=SOURCE, dedup_key=_dedup_key(share_id), title=TITLE, body=BODY,
        severity="info", object_type=OBJECT_TYPE, object_id=share_id, link=LINK,
    )


def close(conn: "sqlite3.Connection", share_id: str, users: Collection[str] | None = None) -> None:
    """Close the open rows of a share, for everybody or for ``users`` alone. Never raises."""
    from istota.notifications import store

    try:
        rows = conn.execute(
            "SELECT user_id FROM notifications WHERE source = ? AND dedup_key = ? AND state = 'open'",
            (SOURCE, _dedup_key(share_id)),
        ).fetchall()
        for (user_id,) in rows:
            if users is None or user_id in users:
                store.resolve_notification(conn, user_id, SOURCE, _dedup_key(share_id), by="share_ended")
    except Exception as exc:
        logger.warning("the rows of a relic's share were not closed: %s", type(exc).__name__)


class RelicShareResolver:
    source = SOURCE
    auto_resolve_on_seen = True

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.groups.policy import user_label
        from istota.notifications.resolvers.task_alert import flatten
        from istota.notifications.sources import NotificationAction, NotificationView
        from istota.relics import store

        if not config.relics.enabled:
            return None
        share = next((held for held in store.shared_with(conn, config, row.user_id) if held.id == row.object_id), None)
        if share is None:
            return None
        title = flatten(share.title)[:_MAX_FIELD_CHARS] or "A relic"
        owner = flatten(user_label(config, share.user_id)["display_name"])[:_MAX_FIELD_CHARS] or share.user_id
        return NotificationView(
            title=TITLE,
            body=f"{title}\nShared by {owner}",
            severity="info",
            actions=(NotificationAction(id="open", label="Open relics", kind="primary", method="LINK", href=LINK),),
            dismissible=True,
        )


RESOLVER = RelicShareResolver()
