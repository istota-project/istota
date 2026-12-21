"""What scheduled invoicing tells the user: reminders before a monthly
generation, and overdue notices for unpaid invoices (ISSUE-1310).

Both are computed here and written to the bell by
``notifications.resolvers.invoice_schedule``; ``run-scheduled`` is the one
caller. Each fires once: a reminder is recorded in
``invoice_schedule_state.last_reminder_at``, an overdue notice in
``invoice_overdue_notified``, whose record goes once the invoice is no longer
open, so an invoice marked unpaid again can go overdue again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from istota.money import db, work
from istota.money.core.invoicing import (
    build_line_items,
    client_config_key,
    due_date_for,
    generated_this_month,
    resolve_currency,
    resolve_entity,
    scheduled_generation_day,
)
from istota.money.core.models import ClientConfig, InvoicingConfig

NOTICES_OFF = frozenset({"none", "off"})


@dataclass(frozen=True)
class Reminder:
    client_key: str
    client_name: str
    generates_on: date
    entry_count: int
    total: float
    # What the next invoice bills in: a new invoice's, not a stored one's.
    currency: str = "USD"


@dataclass(frozen=True)
class Overdue:
    number: str
    client_key: str
    client_name: str
    due_on: date
    overdue_since: date
    total: float
    currency: str = "USD"


def next_generation(client: ClientConfig, generated: bool, today: date) -> date:
    """The day the scheduler will next generate this monthly client's invoice.

    ``generated`` is whether the scheduler counts this month as invoiced
    (``generated_this_month``), so a month invoiced by hand moves it on too.
    """
    this_month = scheduled_generation_day(today.year, today.month, client.schedule_day)
    if today < this_month and not generated:
        return this_month
    year, month = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    return scheduled_generation_day(year, month, client.schedule_day)


def reminders_due(config: InvoicingConfig, conn, data_dir: Path, today: date) -> list[Reminder]:
    """Monthly clients whose reminder window has opened and who have not had one.

    The window is ``reminder_days`` before the next generation, up to the day
    before it; ``reminder_days = 0`` turns reminders off. A reminder recorded
    on or after the window opened counts, so it fires once per generation.
    """
    due = []
    for key, client in config.clients.items():
        if client.schedule != "monthly" or client.reminder_days <= 0:
            continue
        state = db.get_invoice_schedule_state(conn, key)
        generates_on = next_generation(
            client, generated_this_month(conn, key, today, data_dir), today,
        )
        opens = generates_on - timedelta(days=client.reminder_days)
        if not opens <= today < generates_on:
            continue
        if state and state.last_reminder_at and state.last_reminder_at[:10] >= opens.isoformat():
            continue
        # Generation skips an entry whose service is not configured.
        entries = [e for e in work.get_uninvoiced_entries(data_dir, client=key)
                   if e.service in config.services]
        total = round(sum(i.amount for i in build_line_items(entries, config.services)), 2)
        currency = resolve_currency(resolve_entity(config, client_config=client), config, client)
        due.append(Reminder(key, client.name, generates_on, len(entries), total, currency))
    return due


def overdue_notices_on(config: InvoicingConfig, client: ClientConfig | None) -> bool:
    """The client's ``notifications`` setting, else the default; ``none`` or ``off`` turns them off."""
    setting = (client.notifications if client and client.notifications else config.notifications)
    return setting.strip().lower() not in NOTICES_OFF


def overdue_due(config: InvoicingConfig, conn, data_dir: Path,
                today: date) -> tuple[list[Overdue], list[str]]:
    """Unpaid invoices past their terms plus ``days_until_overdue``, not yet
    notified, and the numbers of notified invoices no longer open.

    Forgets the notice record of each invoice no longer open, on ``conn``; the
    caller commits it and closes those invoices' rows.

    An invoice whose client has label terms ("NET 15" as text) has no due date
    and is never overdue here, as on the invoice itself.
    """
    from istota.money.invoice_review import open_invoices

    invoices = open_invoices(config, data_dir)
    notified = db.get_notified_overdue_invoices(conn)
    closed = sorted(notified - {invoice.number for invoice in invoices})
    for number in closed:
        db.clear_overdue_notification(conn, number)
    found = []
    for invoice in invoices:
        if invoice.number in notified or invoice.date is None:
            continue
        key = client_config_key(config, invoice.client)
        client = config.clients[key] if key is not None else None
        if client is None or not overdue_notices_on(config, client):
            continue
        due_on = due_date_for(invoice.date, client.terms)
        if due_on is None:
            continue
        grace = client.days_until_overdue or config.days_until_overdue
        overdue_since = due_on + timedelta(days=grace + 1)
        if today < overdue_since:
            continue
        found.append(Overdue(invoice.number, key, client.name,
                             due_on, overdue_since, invoice.total, invoice.currency))
    return found, closed
