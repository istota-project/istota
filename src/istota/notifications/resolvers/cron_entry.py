"""Something in a user's CRON.md that Istota cannot use as written (#1387).

One row per distinct sentence, written by the CRON.md sync in the daemon. It is told
once: a sync that finds the same mistake again writes nothing, also after a dismissal.
The sync closes the row, open or dismissed, once the file no longer has the mistake, so
the same one made again later is told again.

**The push is fixed text.** The sentence names a job and quotes the file, which a task
can write, and an alert may be routed into a shared room (#638). It is in the row, for
the signed-in user.
"""

from __future__ import annotations

import hashlib
import logging
from typing import TYPE_CHECKING

from . import _common

if TYPE_CHECKING:
    import sqlite3

    from istota.config import Config
    from istota.notifications.sources import NotificationRow, NotificationView
    from istota.notifications.store import RaiseResult

logger = logging.getLogger(__name__)

SOURCE = "cron_entry"
OBJECT_TYPE = "cron_entry"
SEVERITY = "warning"
TITLE = "CRON.md has a problem"
PUSH = "Open Settings, then Scheduled jobs, to see which entry it is."
PAGE = "/settings/jobs"
#: A file full of mistakes tells of this many at a time; the page lists every one.
MAX_NOTICES = 5
_MAX_CHARS = 400


def dedup_key(problem: str) -> str:
    digest = hashlib.sha256(problem.encode("utf-8", "surrogatepass")).hexdigest()
    return f"problem:{digest[:32]}"


def sync(conn: "sqlite3.Connection", user_id: str, problems: list[str]) -> list["RaiseResult"]:
    """Make the rows say what the file's problems are now, on the caller's transaction.
    Returns what to deliver after its commit."""
    from istota.confirmations import flatten
    from istota.notifications.store import write_notification

    current = {dedup_key(problem): problem for problem in problems}
    known = {
        row[0] for row in conn.execute(
            "SELECT dedup_key FROM notifications WHERE user_id = ? AND source = ? "
            "AND state IN ('open', 'dismissed')",
            (user_id, SOURCE),
        )
    }
    for key in known - current.keys():
        conn.execute(
            "UPDATE notifications SET state = 'resolved', resolved_by = 'system', "
            "resolved_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') "
            "WHERE user_id = ? AND source = ? AND dedup_key = ?",
            (user_id, SOURCE, key),
        )
    room = MAX_NOTICES - len(known & current.keys())
    results = []
    for key, problem in current.items():
        if key in known:
            continue
        if room <= 0:
            logger.info("cron_entry_notices_capped user=%s problems=%d", user_id, len(current))
            break
        room -= 1
        body = flatten(problem)
        result = write_notification(
            conn, user_id, link=PAGE,
            **_common.row_kwargs(
                source=SOURCE, dedup_key=key, title=TITLE,
                body=body if len(body) <= _MAX_CHARS else body[:_MAX_CHARS - 3] + "...",
                severity=SEVERITY, actionable=True, object_type=OBJECT_TYPE, object_id=key,
            ),
        )
        results.append(_common.pushing_only(result, PUSH))
    return results


class CronEntryResolver:
    source = SOURCE
    auto_resolve_on_seen = False

    def resolve(
        self, config: "Config", conn: "sqlite3.Connection", row: "NotificationRow",
    ) -> "NotificationView | None":
        from istota.notifications.sources import NotificationAction, NotificationView

        return NotificationView(
            title=TITLE, body=row.body, severity=SEVERITY, link=PAGE,
            actions=(NotificationAction(
                id="open", label="Open scheduled jobs", kind="primary", method="LINK", href=PAGE,
            ),),
            dismissible=True,
        )


RESOLVER = CronEntryResolver()
