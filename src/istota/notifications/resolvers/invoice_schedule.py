"""Scheduled invoicing: what a generation run made or failed to make, the
reminder before a monthly generation, and an invoice gone overdue (ISSUE-1310).

Written by ``money run-scheduled`` in the daemon's skill task, then delivered.
The push carries the title and fixed text; client names, amounts and errors
stay in the bell row. An overdue row closes when its invoice is no longer
open (paid or voided); every other row closes on being seen.
"""

from __future__ import annotations

import logging

from . import _common

logger = logging.getLogger(__name__)
SOURCE = "invoice_schedule"
OBJECT_TYPE = "invoice"
INVOICES_HREF = "/money/business/invoices"
GENERATED_PUSH = "Scheduled invoicing ran. Open the notification bell for the invoices."
FAILED_PUSH = "Scheduled invoicing failed for a client. Open the notification bell for the error."
REMINDER_PUSH = "A scheduled invoice is coming up. Open the notification bell for what it will bill."
OVERDUE_PUSH = "An invoice is overdue. Open the notification bell for the details."


def _money(amount: float) -> str:
    return f"${amount:,.2f}"


def _generated(invoices):
    lines = [f"{i['invoice_number']}: {i['client']}"
             + (f" ({i['group']})" if i.get("group") else "")
             + f", {_money(i['total'])}" for i in invoices]
    total = sum(i["total"] for i in invoices)
    noun = "invoice" if len(invoices) == 1 else "invoices"
    return (
        f"generated:{invoices[0]['invoice_number']}",
        f"{len(invoices)} scheduled {noun} generated, {_money(total)}",
        "\n".join(lines), "success", None, GENERATED_PUSH,
    )


def _failed(client, error, month):
    from istota.notifications.resolvers.task_alert import _slug

    return (
        f"failed:{_slug(client, limit=64)}:{month}",
        f"Scheduled invoice for {client} was not generated",
        f"{error}\nThe scheduler tries again on its next run.", "warning", None, FAILED_PUSH,
    )


def _reminder(reminder):
    from istota.notifications.resolvers.task_alert import _slug

    on = reminder.generates_on.isoformat()
    if reminder.entry_count:
        body = (f"{reminder.entry_count} uninvoiced work entries will be billed, "
                f"{_money(reminder.total)}.")
    else:
        body = "There is no uninvoiced work for this client yet, so nothing will be billed."
    return (
        f"reminder:{_slug(reminder.client_key, limit=64)}:{on}",
        f"Invoice for {reminder.client_name} generates on {on}",
        body, "info", None, REMINDER_PUSH,
    )


def _overdue(item):
    return (
        f"overdue:{item.number}",
        f"{item.number} is overdue ({item.client_name}, {_money(item.total)})",
        f"Due {item.due_on.isoformat()} and still unpaid.", "warning", item.number, OVERDUE_PUSH,
    )


def publish(config, db_path, user_id, *, generated=(), failed=(), reminders=(),
            overdue=(), month=""):
    """Write the rows on one connection, then deliver them, outside any money write.

    ``failed`` is ``[(client, error)]``. Answers the reminders' client keys
    and the overdue invoice numbers whose rows were written, so the caller
    records only those as sent, or None when nothing could be written.
    """
    if db_path is None or not user_id:
        logger.warning("invoice schedule: no framework database or user; bell write skipped")
        return None
    specs = []
    if generated:
        specs.append(_generated(list(generated)) + (None,))
    specs += [_failed(client, error, month) + (None,) for client, error in failed]
    specs += [_reminder(r) + (("reminder", r.client_key),) for r in reminders]
    specs += [_overdue(o) + (("overdue", o.number),) for o in overdue]
    if not specs:
        return {"reminder": [], "overdue": []}
    try:
        from istota import db
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.store import deliver_pending, write_notification

        pending, written = [], {"reminder": [], "overdue": []}
        with db.get_db(db_path) as conn:
            for key, title, body, severity, number, push, record in specs:
                result = write_notification(conn, user_id, **_common.row_kwargs(
                    source=SOURCE, dedup_key=key, title=flatten(title),
                    body=flatten_body(body), severity=severity,
                    object_type=OBJECT_TYPE if number else None, object_id=number,
                ))
                pending.append(_common.pushing_only(result, push))
                # A refused or failed write answers None; only a row that
                # exists may be recorded as sent.
                if result is not None and record is not None:
                    written[record[0]].append(record[1])
    except Exception:
        logger.warning("could not write invoice schedule notifications", exc_info=True)
        return None
    # The rows stand whatever the send does; delivery never raises.
    if config is None:
        logger.warning("invoice schedule: no framework config; delivery skipped")
    else:
        deliver_pending(config, pending)
    return written


class InvoiceScheduleResolver:
    source = SOURCE
    auto_resolve_on_seen = True
    kept_until_dismissed = ("overdue:",)

    def resolve(self, config, conn, row):
        from istota.confirmations import flatten
        from istota.notifications.resolvers.task_alert import flatten_body
        from istota.notifications.sources import NotificationAction, NotificationView

        view = NotificationView(
            title=flatten(row.title), body=flatten_body(row.body), severity=row.severity,
            actions=(NotificationAction(id="open", label="Open invoices", kind="default",
                                        method="LINK", href=INVOICES_HREF),),
        )
        if not row.dedup_key.startswith("overdue:"):
            return view
        if row.dedup_key != f"overdue:{row.object_id}":
            return None
        from istota.money import config_store, resolve_for_user, UserNotFoundError
        from istota.money.invoice_review import open_invoices

        # The loader initialises missing databases; a read must not close a
        # live notice merely because the module's disk is unavailable.
        path = config.module_db_path(row.user_id, "money")
        if not path.exists():
            raise FileNotFoundError(path)
        try:
            ctx = resolve_for_user(row.user_id, config, conn=conn)
        except UserNotFoundError:
            return None
        invoicing = config_store.load_invoicing(ctx.db_path)
        if not any(i.number == row.object_id for i in open_invoices(invoicing, ctx.data_dir)):
            return None
        return NotificationView(
            title=view.title, body=view.body, severity=view.severity, actions=view.actions,
            status_note="This stays open until the invoice is paid or voided, or you dismiss it.",
        )


RESOLVER = InvoiceScheduleResolver()
