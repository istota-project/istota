"""A Polish exempt entity near or at its VAT exemption limit: one row per entity per year.

Written after an invoice issues (the generate and manual paths on the CLI and
the web) and by the daily ``money run-scheduled``, from
``core/vat.exempt_limit_status``. A row is written only when the used amount
or the level changed since the last one, so the daily run does not reopen a
row the user has seen; each new invoice past 80% of the limit does. The push
carries the title and fixed text.
"""

from __future__ import annotations

import json
import logging

from . import _common

logger = logging.getLogger(__name__)
SOURCE = "money_vat_limit"
REGISTER_HREF = "/money/business/revenue-register"
PUSH = "Open the notification bell for the VAT exemption figures."
_NOTIFIED_LEVELS = ("warning", "over")


def _spec(status: dict, entity_name: str):
    name = entity_name or status["entity"]
    if status["level"] == "over":
        title = f"{name}: past the {status['year']} VAT exemption limit"
    else:
        title = f"{name}: {status['percent']}% of the {status['year']} VAT exemption limit used"
    body = (
        f"Exempt sales in {status['year']}: {status['used']} PLN of {status['limit']} PLN"
        + (" (pro rata for the first year)" if status.get("prorated") else "")
        + ". An invoice that would cross the limit is refused: the exemption ends at that "
        "transaction, so switch the entity's VAT status to registered before issuing it."
    )
    return f"exempt:{status['entity']}:{status['year']}", title, body


def publish(config, db_path, user_id, statuses: list[dict], *, entity_names=None,
            web: bool = False) -> int:
    """Write a row for each status at 80% or past the limit that changed; returns the count.

    The daemon and the CLI deliver after the write; with ``web`` the delivery
    is handed to the daemon in the write's transaction, since the web process
    sends nothing itself.
    """
    due = [s for s in statuses if s and s.get("level") in _NOTIFIED_LEVELS]
    if not due:
        return 0
    if db_path is None or not user_id:
        logger.warning("money vat limit: no framework database or user; bell write skipped")
        return 0
    names = entity_names or {}
    pending = []
    try:
        from istota import db
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.store import deliver_pending, hand_to_daemon, write_notification

        with db.get_db(db_path) as conn:
            for status in due:
                key, title, body = _spec(status, names.get(status["entity"], ""))
                params = {"used": status["used"], "level": status["level"]}
                row = conn.execute(
                    "SELECT params FROM notifications WHERE user_id = ? AND source = ? "
                    "AND dedup_key = ?",
                    (user_id, SOURCE, key),
                ).fetchone()
                if row is not None and json.loads(row["params"] or "{}") == params:
                    continue
                result = write_notification(conn, user_id, **_common.row_kwargs(
                    source=SOURCE, dedup_key=key, title=flatten(title),
                    body=flatten_body(body), params=params,
                    severity="danger" if status["level"] == "over" else "warning",
                ))
                pending.append(_common.pushing_only(result, PUSH))
            if web and pending:
                hand_to_daemon(conn, pending)
    except Exception:
        logger.warning("could not write money vat limit notifications", exc_info=True)
        return 0
    if not web and pending:
        if config is None:
            logger.warning("money vat limit: no framework config; delivery skipped")
        else:
            deliver_pending(config, pending)
    return len(pending)


class MoneyVatLimitResolver:
    source = SOURCE
    auto_resolve_on_seen = True

    def resolve(self, config, conn, row):
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.sources import NotificationAction, NotificationView

        return NotificationView(
            title=flatten(row.title), body=flatten_body(row.body), severity=row.severity,
            actions=(NotificationAction(id="open", label="Open revenue register",
                                        kind="default", method="LINK", href=REGISTER_HREF),),
        )


RESOLVER = MoneyVatLimitResolver()
