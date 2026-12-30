"""Exchange rates the money job could not fetch: one row per source per day.

Written by ``money run-scheduled`` after its FX step, then delivered. The push
carries the title and fixed text; the currencies and the errors stay in the
row body. Rows close on being seen: the next day's run fetches the missed
range again, so a row is a report, not a task.
"""

from __future__ import annotations

import logging

from . import _common

logger = logging.getLogger(__name__)
SOURCE = "money_fx"
LEDGERS_HREF = "/money/settings/ledgers"
PUSH = "Exchange rates were not fetched. Open the notification bell for the details."


def _spec(source: str, errors: list[dict], day: str):
    lines = [
        f"- {e.get('currency', '?')} {e.get('start', '')}..{e.get('end', '')}: {e.get('error', '')}"
        for e in errors
    ]
    body = "\n".join(lines) + (
        "\n\nStored rates are kept, and the next run fetches the missed days again."
    )
    return f"fetch:{source}:{day}", f"Exchange rates from {source} were not fetched", body


def publish(config, db_path, user_id, *, errors: list[dict], day: str) -> bool:
    """Write one row per source with errors, then deliver. False when nothing was written."""
    if not errors:
        return True
    if db_path is None or not user_id:
        logger.warning("money fx: no framework database or user; bell write skipped")
        return False
    by_source: dict[str, list[dict]] = {}
    for error in errors:
        by_source.setdefault(str(error.get("source", "")), []).append(error)
    try:
        from istota import db
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.store import deliver_pending, write_notification

        pending = []
        with db.get_db(db_path) as conn:
            for source, items in sorted(by_source.items()):
                key, title, body = _spec(source, items, day)
                result = write_notification(conn, user_id, **_common.row_kwargs(
                    source=SOURCE, dedup_key=key, title=flatten(title),
                    body=flatten_body(body), severity="warning",
                ))
                pending.append(_common.pushing_only(result, PUSH))
    except Exception:
        logger.warning("could not write money fx notifications", exc_info=True)
        return False
    if config is None:
        logger.warning("money fx: no framework config; delivery skipped")
    else:
        deliver_pending(config, pending)
    return True


class MoneyFxResolver:
    source = SOURCE
    auto_resolve_on_seen = True

    def resolve(self, config, conn, row):
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.sources import NotificationAction, NotificationView

        return NotificationView(
            title=flatten(row.title), body=flatten_body(row.body), severity=row.severity,
            actions=(NotificationAction(id="open", label="Open ledgers", kind="default",
                                        method="LINK", href=LEDGERS_HREF),),
        )


RESOLVER = MoneyFxResolver()
