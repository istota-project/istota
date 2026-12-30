"""The user's WhatsApp number is on hold until they say it is still theirs (#1384).

One row per user. Object-backed: open while the binding is held, and the
resolver answers None once it is not, which closes the row. The action names
the hold it was drawn for, so a press on a page left open does not confirm an
account that wrote from the number afterwards.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

SOURCE = "whatsapp_hold"
DEDUP_KEY = "number-hold"
TITLE = "Your WhatsApp number was set up on another phone"
BODY = (
    "Istota stopped answering there until you confirm the number is still yours.\n\n"
    "If you changed phones or reinstalled WhatsApp, confirm it here, with "
    "`!whatsapp confirm` in a private Talk room, or by sending a message on "
    "WhatsApp and replying with the code from your email.\n\nIf you did not, somebody else "
    "may have the number now: do not confirm it, and tell the person who runs "
    "Istota."
)


def write(conn: "sqlite3.Connection", user_id: str) -> "RaiseResult | None":
    """Open or bump the user's row, on the caller's connection and transaction."""
    from istota.notifications.store import write_notification

    return write_notification(
        conn, user_id, source=SOURCE, dedup_key=DEDUP_KEY, title=TITLE, body=BODY,
        severity="warning", actionable=True, object_type=SOURCE, object_id=user_id,
    )


def close(conn: "sqlite3.Connection", user_id: str, *, by: str) -> None:
    from istota.notifications.store import resolve_notification

    resolve_notification(conn, user_id, SOURCE, DEDUP_KEY, by=by)


class WhatsAppHoldResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota import db
        from istota.notifications.sources import NotificationAction, NotificationView

        binding = db.get_whatsapp_binding(conn, row.user_id)
        if binding is None or binding.held_at is None:
            return None
        confirm = NotificationAction(
            id="confirm", label="It's my number", kind="primary", method="POST",
            endpoint=f"/settings/whatsapp/hold/{binding.hold_id}/confirm",
            detail_only=True,
        )
        return NotificationView(
            title=TITLE, body=BODY, severity="warning", actions=(confirm,),
        )


RESOLVER = WhatsAppHoldResolver()
