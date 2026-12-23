"""Invoicing: config-driven invoice generation, PDF export, payment recording (cash-basis).

Work entries and invoices are stored in money.db (see work.py). Config
(clients, services, entities, rates) comes from the config store. No ledger
entries at invoice time — income is recognized when payment is recorded
(cash-basis).
"""

from __future__ import annotations

import base64
import errno
import html
import logging
import math
import os
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path, PurePosixPath

from istota.lib.file_lock import exclusive_lock

from . import number_series, vat
from .ids import new_txn_id
from .transactions import quote_string
from .models import (
    ClientConfig,
    CompanyConfig,
    Invoice,
    InvoiceLineItem,
    InvoicingConfig,
    ServiceConfig,
    WorkEntry,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Config parsing (plain TOML)
# =============================================================================


def parse_invoicing_config(config_path: Path) -> InvoicingConfig:
    """Parse invoicing config file (TOML or UPPERCASE.md with TOML block)."""
    from istota.money._config_io import read_toml_config
    data = read_toml_config(config_path)

    # Parse companies (multi-entity) or company (single entity)
    companies = {}
    companies_data = data.get("companies", {})
    if companies_data:
        for key, comp_data in companies_data.items():
            companies[key] = _parse_company_data(key, comp_data)
    else:
        company_data = data.get("company", {})
        companies["default"] = _parse_company_data("default", company_data)

    default_entity = data.get("default_entity", "")
    if not default_entity:
        default_entity = next(iter(companies))

    company = companies[default_entity]

    # Parse clients
    clients = {}
    for key, client_data in data.get("clients", {}).items():
        invoicing_data = client_data.get("invoicing", {})
        clients[key] = ClientConfig(
            key=key,
            name=client_data.get("name", key),
            address=client_data.get("address", ""),
            email=client_data.get("email", ""),
            terms=client_data.get("terms", 30),
            ar_account=client_data.get("ar_account", ""),
            entity=client_data.get("entity", ""),
            schedule=invoicing_data.get("schedule", "on-demand"),
            schedule_day=invoicing_data.get("day", 1),
            reminder_days=invoicing_data.get("reminder_days", 3),
            notifications=invoicing_data.get("notifications", ""),
            days_until_overdue=invoicing_data.get("days_until_overdue", 0),
            ledger_posting=invoicing_data.get("ledger_posting", True),
            bundles=invoicing_data.get("bundles", []),
            separate=invoicing_data.get("separate", []),
            **vat.fields_from_dict(vat.CLIENT_TAX_FIELDS, client_data),
        )

    # Parse services
    services = {}
    for key, svc_data in data.get("services", {}).items():
        services[key] = ServiceConfig(
            key=key,
            display_name=svc_data.get("display_name", key),
            rate=float(svc_data.get("rate", 0)),
            type=svc_data.get("type", "hours"),
            income_account=svc_data.get("income_account", ""),
            **vat.fields_from_dict(vat.SERVICE_TAX_FIELDS, svc_data),
        )

    return InvoicingConfig(
        accounting_path=data.get("accounting_path", ""),
        invoice_output=data.get("invoice_output", "invoices/generated"),
        next_invoice_number=data.get("next_invoice_number", 1),
        company=company,
        clients=clients,
        services=services,
        default_ar_account=data.get("default_ar_account", "Assets:Accounts-Receivable"),
        default_bank_account=data.get("default_bank_account", "Assets:Bank:Checking"),
        currency=data.get("currency", "USD"),
        companies=companies,
        default_entity=default_entity,
        notifications=data.get("notifications", ""),
        days_until_overdue=data.get("days_until_overdue", 0),
    )


def _parse_company_data(key: str, company_data: dict) -> CompanyConfig:
    return CompanyConfig(
        name=company_data.get("name", ""),
        address=company_data.get("address", ""),
        email=company_data.get("email", ""),
        payment_instructions=company_data.get("payment_instructions", ""),
        logo=company_data.get("logo", ""),
        key=key,
        ar_account=company_data.get("ar_account", ""),
        bank_account=company_data.get("bank_account", ""),
        currency=company_data.get("currency", ""),
        payment_detection_enabled=company_data.get("payment_detection_enabled", False),
        payment_detection_ledger=company_data.get("payment_detection_ledger", ""),
        payment_detection_income_account=company_data.get("payment_detection_income_account", ""),
        **vat.fields_from_dict(vat.ENTITY_TAX_FIELDS, company_data),
    )


# =============================================================================
# Entity / account resolution
# =============================================================================


LOGO_MAX_BYTES = 5 * 1024 * 1024


@dataclass(frozen=True)
class LogoImage:
    """A logo already read, so embedding it opens nothing."""

    data: bytes
    mime_type: str


def _raster_logo(data: bytes | None) -> LogoImage | None:
    """``data`` as a logo when its first bytes are a raster, typed from those bytes.

    Anything else is refused, SVG above all: WeasyPrint falls back to SVG when
    Pillow cannot decode an image, and an SVG's ``<image href>`` is a URL the
    renderer fetches (ISSUE-775). The name is never consulted.
    """
    from istota.lib.image_sniff import sniff_raster  # noqa: PLC0415

    mime_type = sniff_raster(data) if data else None
    return LogoImage(data, mime_type) if mime_type else None


def _resolve_logo(
    accounting_path: Path, logo: str, user_root: Path | None = None,
) -> Path | LogoImage | None:
    """Resolve an entity logo, refusing anything outside the accounting folder.

    ``accounting_path / logo`` follows pathlib semantics, so an absolute
    ``logo`` replaces the left-hand side outright and the file is then
    base64-embedded into the PDF. The store rejects such a value at write time;
    this is the read-side half, covering rows written before that check and any
    other writer.

    With ``user_root`` the logo is read here, once, through a no-follow walk
    from the user root, and its bytes are returned (ISSUE-775): a resolved
    path read later could be reached through a ``money`` folder linked to
    another user's, or a leaf swapped for a link after the check. Without it,
    the resolved path, as before.
    """
    if not logo:
        return None
    if user_root is not None:
        from istota.money.invoice_files import read_file_below  # noqa: PLC0415

        pure = PurePosixPath(logo)
        data = None
        if not pure.is_absolute() and ".." not in pure.parts and pure.parts:
            data = read_file_below(
                user_root, accounting_path.joinpath(*pure.parts), max_bytes=LOGO_MAX_BYTES,
            )
        image = _raster_logo(data)
        if image is None:
            logger.warning("invoice_logo_unreadable_or_not_raster logo=%r — ignored", logo)
        return image
    candidate = accounting_path / logo
    try:
        root = accounting_path.resolve()
        resolved = candidate.resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        logger.warning(
            "invoice_logo_outside_workspace logo=%r — ignored", logo,
        )
        return None
    return resolved if resolved.exists() else None


def resolve_entity(
    config: InvoicingConfig,
    entry: WorkEntry | None = None,
    client_config: ClientConfig | None = None,
) -> CompanyConfig:
    """Resolve entity for an entry/client using the chain: entry > client > default."""
    entity_key = ""
    if entry and entry.entity:
        entity_key = entry.entity
    elif client_config and client_config.entity:
        entity_key = client_config.entity
    else:
        entity_key = config.default_entity
    return config.companies.get(entity_key, config.company)


def due_date_for(issue_date: date, terms) -> date | None:
    """Issue date plus integer terms; label terms ("NET 15" as text) have no due date."""
    if isinstance(terms, int) and not isinstance(terms, bool):
        return issue_date + timedelta(days=terms)
    return None


def client_config_key(config: InvoicingConfig, client: str) -> str | None:
    """The `[clients.*]` key a work entry's client bills under, or None.

    Case-blind, because neither side is reliably lowercase: every current
    writer lowercases an entry's client and a new key must be lowercase, but
    the legacy TOML import kept the case of both entries and keys. One answer
    for every lookup: two spellings of this let an `Acme` entry be grouped and
    then dropped (ISSUE-1026). An exact match wins; two keys that differ only
    in case leave any other spelling unresolved rather than guessing.
    """
    if client in config.clients:
        return client
    folded = client.lower()
    matches = [key for key in config.clients if key.lower() == folded]
    if len(matches) == 1:
        return matches[0]
    if matches:
        logger.warning(
            "invoice_client_ambiguous client=%r keys=%s", client, sorted(matches),
        )
    return None


def client_config_for(config: InvoicingConfig, client: str) -> ClientConfig | None:
    """The client config a work entry's client resolves to, through :func:`client_config_key`."""
    key = client_config_key(config, client)
    return config.clients[key] if key is not None else None


def entry_entity_key(config: InvoicingConfig, entry: WorkEntry) -> str:
    """The entity key an entry bills under: entry, then client, then default."""
    if entry.entity:
        return entry.entity
    cc = client_config_for(config, entry.client)
    if cc and cc.entity:
        return cc.entity
    return config.default_entity


def invoice_entity_key(
    config: InvoicingConfig, stored_entity: str, entries: list[WorkEntry],
) -> str:
    """The entity key an issued invoice belongs to (ISSUE-1056).

    The stored ``invoices.entity`` when set, whatever the client's entity is
    now. A row stored with none (the legacy migration run with no config)
    resolves from its first entry, as every reader did before.
    """
    if stored_entity:
        return stored_entity
    if not entries:
        return config.default_entity
    return entry_entity_key(config, entries[0])


def resolve_invoice_entity(
    config: InvoicingConfig, stored_entity: str, entries: list[WorkEntry],
) -> CompanyConfig | None:
    """The company an issued invoice is paid to: :func:`invoice_entity_key`, resolved.

    None when the stored entity names a company no longer configured: paying
    the fallback company instead would book to another entity's bank account.
    """
    if stored_entity and config.companies and stored_entity not in config.companies:
        return None
    key = invoice_entity_key(config, stored_entity, entries)
    return config.companies.get(key, config.company)


def resolve_bank_account(entity: CompanyConfig, config: InvoicingConfig) -> str:
    if entity.bank_account:
        return entity.bank_account
    return config.default_bank_account


def resolve_currency(
    entity: CompanyConfig, config: InvoicingConfig, client: ClientConfig | None = None,
) -> str:
    """The currency a new invoice bills in: the client's, else the entity's, else the default."""
    if client is not None and client.currency:
        return client.currency
    if entity.currency:
        return entity.currency
    return config.currency


def invoice_currency(stored: str, entity: CompanyConfig, config: InvoicingConfig) -> str:
    """The currency an issued invoice bills in: ``invoices.currency``, or for a
    row issued before that was stored, the entity's currency as it is now."""
    return stored or resolve_currency(entity, config)


def record_currency(record, config: InvoicingConfig | None, entries=()) -> str:
    """:func:`invoice_currency` for a stored :class:`InvoiceRecord`.

    ``entries`` are its work entries, read only for a legacy row with neither a
    currency nor an entity stored. A row whose entity is no longer configured
    falls back to the default currency.
    """
    if record.currency or config is None:
        return record.currency
    entity = resolve_invoice_entity(config, record.entity, list(entries))
    if entity is None:
        return config.currency
    return invoice_currency(record.currency, entity, config)


# =============================================================================
# Line items and grouping
# =============================================================================


def line_cents(amount: float) -> float:
    """A line amount rounded to cents, half up, as the invoice prints it.

    Every line is rounded before it is summed, printed or split into income
    lines, so the stored total is the sum of the printed lines (ISSUE-1028).
    The product is first cut to six places, because ``2.01 * 62.5`` is
    125.62499999999999 in binary and would otherwise round down. A value that
    is not finite is returned as it is, for whatever check refuses it later.
    """
    if not math.isfinite(amount):
        return amount
    exact = Decimal(str(round(amount, 6)))
    return float(exact.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def entry_line_item(
    entry: WorkEntry, svc: ServiceConfig, *, cents: bool = True,
) -> InvoiceLineItem:
    """Resolve one work entry to a line item using its service's rate rules.

    The single home of the rate branch. The web work list shows the amount an
    entry *will* bill for before it's invoiced, and that number has to be the
    one the invoice actually carries — so both go through here rather than
    each implementing the branch.
    """
    if svc.type == "other":
        subtotal = entry.amount or 0
        rate = subtotal
        qty = 1
    elif svc.type == "flat":
        subtotal = svc.rate
        rate = svc.rate
        qty = 1
    else:
        # "days" and the default (hours) share the same shape: quantity times
        # the service rate, falling back to a bare amount when there's no qty.
        qty = entry.qty or 0
        rate = svc.rate
        subtotal = qty * rate
        if not subtotal and entry.amount:
            subtotal = entry.amount
            rate = subtotal
            qty = 1

    return InvoiceLineItem(
        display_name=svc.display_name,
        description=entry.description,
        quantity=qty,
        rate=rate,
        discount=entry.discount,
        amount=line_cents(subtotal - entry.discount) if cents else subtotal - entry.discount,
    )


def manual_line_item(entry: WorkEntry) -> InvoiceLineItem:
    """The line a ``_manual`` entry (``invoice create --item``) bills as."""
    return InvoiceLineItem(
        display_name=entry.description or "Manual item", description="",
        quantity=1, rate=entry.amount or 0, discount=0,
        amount=line_cents(entry.amount or 0),
    )


def build_line_items(
    entries: list[WorkEntry],
    services: dict[str, ServiceConfig],
) -> list[InvoiceLineItem]:
    """Convert work entries to invoice line items using service rates.

    An entry whose service isn't configured is silently skipped — it never
    reaches an invoice. The web API rejects unknown services on write and
    flags pre-existing ones, so this stays the last line of defence rather
    than the only one.
    """
    items = []
    for entry in entries:
        svc = services.get(entry.service)
        if not svc:
            continue
        items.append(entry_line_item(entry, svc))
    return items


def line_view(item: InvoiceLineItem) -> dict:
    """One line as the invoice details show it, and as an issued line is stored."""
    return {
        "description": item.display_name,
        "detail": item.description,
        "quantity": item.quantity,
        "rate": round(item.rate, 2),
        "discount": round(item.discount, 2),
        "amount": round(item.amount, 2),
    }


def line_snapshots(
    entries: list[WorkEntry], services: dict[str, ServiceConfig],
) -> dict[str, dict]:
    """Each entry's line as it bills now, by uid, to store on the invoice (ISSUE-1230).

    Taken with the total in the same transaction, so the lines an invoice
    lists add up to what it billed after a rate changes. An entry whose
    service is not configured bills nothing and gets no line, as in
    :func:`build_line_items`.
    """
    lines: dict[str, dict] = {}
    for entry in entries:
        if entry.service == "_manual":
            item = manual_line_item(entry)
        else:
            svc = services.get(entry.service)
            if svc is None:
                continue
            item = entry_line_item(entry, svc)
        lines[entry.uid] = line_view(item)
    return lines


def invoice_total(
    entries: list[WorkEntry],
    services: dict[str, ServiceConfig],
    *,
    cents_per_line: bool = True,
) -> float:
    """What an invoice over ``entries`` bills, at the current rates.

    ``_manual`` entries (``invoice create --item``) bill their own amount; the
    rest go through :func:`entry_line_item`. ``cents_per_line=False`` is the
    rule invoices were issued under before ISSUE-1028, a sum of unrounded lines
    rounded once, which the legacy work-log import keeps so an imported total
    is the Amount Due its PDF printed.
    """
    total = 0.0
    for entry in entries:
        if entry.service == "_manual":
            amount = entry.amount or 0
            total += line_cents(amount) if cents_per_line else amount
            continue
        svc = services.get(entry.service)
        if svc is not None:
            total += entry_line_item(entry, svc, cents=cents_per_line).amount
    return round(total, 2)


def group_entries_by_bundle(
    entries: list[WorkEntry],
    client_config: ClientConfig,
) -> list[tuple[str, list[WorkEntry]]]:
    """Group work entries according to client bundling rules.

    Returns ``(group_name, entries)`` pairs. An entry flagged ``separate`` is a
    group of its own, named as the client's ``separate`` list names a service,
    so two flagged entries of one service are two pairs with the same name.
    """
    if not entries:
        return []

    service_to_bundle = {}
    for bundle in client_config.bundles:
        bundle_name = bundle.get("name", "Services")
        for svc in bundle.get("services", []):
            service_to_bundle[svc] = bundle_name

    separate_set = set(client_config.separate)

    groups: dict[str, list[WorkEntry]] = {}
    names: dict[str, str] = {}
    for entry in entries:
        if entry.separate:
            group_key = f"{entry.service}:{entry.uid}"
            group_name = entry.service
        elif entry.service in separate_set:
            group_key = group_name = entry.service
        elif entry.service in service_to_bundle:
            group_key = group_name = service_to_bundle[entry.service]
        else:
            group_key = group_name = "Services"

        groups.setdefault(group_key, []).append(entry)
        names[group_key] = group_name

    return [(names[key], members) for key, members in groups.items()]


# =============================================================================
# Invoice generation
# =============================================================================


def format_invoice_number(number: int) -> str:
    """Format invoice number with zero-padding: INV-000001."""
    return f"INV-{number:06d}"


def parse_invoice_number(number_str: str) -> int | None:
    """Parse the integer out of an ``INV-000238`` style string (None if it doesn't match)."""
    match = re.match(r"INV-0*(\d+)", number_str.strip())
    return int(match.group(1)) if match else None


def highest_existing_invoice_number(data_dir: Path, *, conn=None) -> int:
    """Return the highest legacy ``INV-`` number ever issued (0 if none).

    Read from the ``invoices`` table, voided invoices included, so a voided
    number is never issued again. Deriving the next number from this (rather
    than trusting a separate counter) self-heals counter drift. A row in an
    entity's number series is not part of the legacy sequence.
    """
    from istota.money.work import list_invoices

    highest = 0
    for record in list_invoices(data_dir, conn=conn):
        if record.series_key:
            continue
        n = parse_invoice_number(record.number)
        if n is not None and n > highest:
            highest = n
    return highest


def allocate_number(
    conn,
    config: InvoicingConfig,
    entity: CompanyConfig,
    issue_date: date,
    *,
    data_dir: Path,
    reserved: dict[str, int] | None = None,
) -> tuple[str, str, int | None]:
    """The next invoice number for ``entity``: ``(number, series_key, series_seq)``.

    An entity with no ``number_pattern`` takes the legacy global sequence,
    ``("INV-000042", "", None)``, at the higher of the stored counter and one
    past the highest ``INV-`` number issued. With a pattern it is one past the
    highest sequence number stored for the series key of ``issue_date``,
    voided invoices included, so no number is reused; a rendered number that
    already exists (typed by hand outside the series) is passed over.
    ``reserved`` maps a series key (``""`` for the legacy sequence) to the
    highest number this run has already handed out, for a run that issues
    several or previews them. The caller holds :func:`invoice_issue_lock`.
    """
    reserved = reserved or {}
    pattern = entity.number_pattern
    if not pattern:
        legacy = max(
            config.next_invoice_number,
            highest_existing_invoice_number(data_dir, conn=conn) + 1,
            reserved.get("", 0) + 1,
        )
        return format_invoice_number(legacy), "", None
    key = number_series.series_key(entity.key, pattern, issue_date)
    row = conn.execute(
        "SELECT MAX(series_seq) FROM invoices WHERE series_key = ?", (key,),
    ).fetchone()
    seq = max(row[0] or 0, reserved.get(key, 0)) + 1
    while True:
        number = number_series.render(pattern, issue_date, seq)
        if conn.execute("SELECT 1 FROM invoices WHERE number = ?", (number,)).fetchone() is None:
            return number, key, seq
        logger.warning("invoice_series_number_taken series=%s seq=%d", key, seq)
        seq += 1


def invoice_pdf_filename(number: str, invoice_date: date) -> str:
    """``Invoice-000042-07_31_2027.pdf`` for a legacy number, ``Invoice-FV_7_2027-…`` otherwise."""
    legacy = parse_invoice_number(number)
    if legacy is not None and number == format_invoice_number(legacy):
        stem = f"{legacy:06d}"
    else:
        stem = number_series.file_stem(number)
    return f"Invoice-{stem}-{invoice_date.strftime('%m_%d_%Y')}.pdf"


def persist_next_invoice_number(
    new_number: int,
    *,
    db_path: Path | None,
    config_path: Path | None,
) -> None:
    """Persist the advanced counter to whichever backend the config came from.

    DB wins when present (the in-istota path): the config is loaded from the DB,
    so the counter must be written back there — not to a stale TOML file that
    nobody reads. Falls back to the TOML file for the standalone-CLI escape hatch.
    """
    if db_path is not None:
        from istota.money import config_store

        if config_store.has_invoicing_data(db_path):
            config_store.set_next_invoice_number(db_path, new_number)
            return
    if config_path is not None:
        update_invoice_number(config_path, new_number)


def generate_invoice(
    entries: list[WorkEntry],
    group_name: str,
    client_config: ClientConfig,
    company: CompanyConfig,
    services: dict[str, ServiceConfig],
    invoice_number: int | str,
    invoice_date: date,
    *,
    currency: str,
) -> Invoice:
    """Build an Invoice from work entries for a single group.

    ``invoice_number`` is the number as issued, or a legacy sequence integer.
    """
    items = build_line_items(entries, services)
    total = round(sum(item.amount for item in items), 2)
    due_date = due_date_for(invoice_date, client_config.terms)
    number_str = (
        format_invoice_number(invoice_number) if isinstance(invoice_number, int)
        else invoice_number
    )

    return Invoice(
        number=number_str, date=invoice_date, due_date=due_date,
        client=client_config, company=company,
        items=items, total=total, group_name=group_name, currency=currency,
    )


def generate_invoices_for_period(
    config: InvoicingConfig,
    config_path: Path,
    accounting_path: Path,
    data_dir: Path,
    period: str | None = None,
    client_filter: str | None = None,
    entity_filter: str | None = None,
    dry_run: bool = False,
    invoice_output_dir: Path | None = None,
    db_path: Path | None = None,
    record_schedule: bool = False,
    entry_uids: list[str] | None = None,
    user_root: Path | None = None,
    nbp: bool = True,
) -> list[dict]:
    """Generate invoices for uninvoiced work entries.

    Groups uninvoiced entries by client+entity and bundle rules, renders each
    invoice's PDF, then records the invoice and its lines in one transaction.

    ``period`` is an upper bound: every unbilled entry dated on or before the
    end of that month is billed, earlier months included. ``entry_uids`` bills
    exactly the entries named instead, and ``period`` is ignored; an unknown or
    already-invoiced uid is an :class:`EntrySelectionError` raised before
    anything is written.
    The named entries still group by the normal rules.
    If that transaction fails the PDF is deleted and an
    :class:`InvoiceRecordError` is raised, after the counter is advanced past
    the invoices this run did record; no PDF is left without its invoice.

    A real run holds :func:`invoice_issue_lock` from picking the first number
    to recording the last invoice, and each PDF is linked into place without
    replacing a file already at its name.

    ``record_schedule`` writes a monthly client's schedule state in the same
    transaction as each of its invoices.

    If ``invoice_output_dir`` is given it is used as the base directory for
    generated PDFs (a year subdirectory is appended).  Otherwise falls back to
    ``accounting_path / config.invoice_output`` for backward compatibility.
    With ``user_root`` every PDF is written, checked and removed through a
    no-follow walk from it (ISSUE-775).

    ``nbp`` is whether ``[money] fx_sources`` names NBP, the one source of a
    Polish invoice's rate; without it no rate is requested. A preview never
    requests one: an invoice whose rate issuing will fetch carries
    ``rate_pending``.
    """
    kwargs = dict(
        config=config,
        config_path=config_path,
        accounting_path=accounting_path,
        data_dir=data_dir,
        period=period,
        client_filter=client_filter,
        entity_filter=entity_filter,
        dry_run=dry_run,
        invoice_output_dir=invoice_output_dir,
        db_path=db_path,
        record_schedule=record_schedule,
        entry_uids=entry_uids,
        user_root=user_root,
        nbp=nbp,
    )
    if dry_run:
        return _generate_invoices(**kwargs)
    with invoice_issue_lock(data_dir):
        return _generate_invoices(**kwargs)


def _generate_invoices(
    config: InvoicingConfig,
    config_path: Path,
    accounting_path: Path,
    data_dir: Path,
    period: str | None = None,
    client_filter: str | None = None,
    entity_filter: str | None = None,
    dry_run: bool = False,
    invoice_output_dir: Path | None = None,
    db_path: Path | None = None,
    record_schedule: bool = False,
    entry_uids: list[str] | None = None,
    user_root: Path | None = None,
    nbp: bool = True,
) -> list[dict]:
    from istota.money.db import set_invoice_schedule_generation
    from istota.money.work import (
        _reading,
        create_invoice,
        get_uninvoiced_entries,
        load_work_entries,
        write_transaction,
    )

    if entry_uids:
        entries = _named_entries(load_work_entries(data_dir), entry_uids)
        if client_filter:
            entries = [e for e in entries if e.client.lower() == client_filter.lower()]
    else:
        entries = get_uninvoiced_entries(data_dir, client=client_filter, period=period)
    if not entries:
        return []

    def _entity_key(entry: WorkEntry) -> str:
        return entry_entity_key(config, entry)

    # Group entries by (client, entity_key)
    grouped: dict[tuple[str, str], list[WorkEntry]] = {}
    for entry in entries:
        client_key = client_config_key(config, entry.client)
        if client_key is None:
            continue
        ek = _entity_key(entry)
        if entity_filter and ek != entity_filter:
            continue
        grouped.setdefault((client_key, ek), []).append(entry)

    if not grouped:
        return []

    year = str(date.today().year) if not period or entry_uids else period.split("-")[0]
    base_dir = invoice_output_dir if invoice_output_dir is not None else accounting_path / config.invoice_output
    output_dir = base_dir / year

    # Numbers handed out by this run, by series key ("" the legacy sequence),
    # so a run's invoices and a preview's numbers are consecutive.
    reserved: dict[str, int] = {}
    last_legacy_recorded: int | None = None
    results = []
    refused: list[dict] = []
    # A preview's zw sales so far, by (entity, tax year): its running total.
    exempt_running: dict[tuple[str, int], Decimal] = {}

    for (client_key, entity_key), client_entity_entries in sorted(grouped.items()):
        client_config = config.clients[client_key]
        entity = config.companies.get(entity_key, config.company)
        currency = resolve_currency(entity, config, client_config)
        invoice_date = date.today()

        groups = []
        for group_name, group_entries in group_entries_by_bundle(client_entity_entries, client_config):
            # Filter to entries whose service exists in config — entries
            # with unknown services cannot produce line items and must not
            # be stamped with an invoice number.
            billable_entries = [
                e for e in group_entries if e.service in config.services
            ]
            if billable_entries:
                groups.append((group_name, billable_entries))

        # Every invoice of a client is checked before any is issued, so a
        # refusal skips the client whole and the other clients still issue.
        # A preview runs the same check on stored rates and writes nothing.
        # The exemption limit counts what the run issues before an invoice
        # and has not stored yet: this client's earlier invoices, and in a
        # preview the earlier clients' too.
        pending: dict[int, Decimal] = {
            tax_year: amount for (key, tax_year), amount in exempt_running.items()
            if key == entity_key
        }
        snapshots: list[dict] = []
        exempt_after: list[Decimal] = []
        try:
            for _, billable_entries in groups:
                snapshot = tax_snapshot_for(
                    config, entity, client_config, billable_entries, invoice_date,
                    currency=currency, data_dir=data_dir,
                    period=None if entry_uids else period, exempt_pending=pending,
                    fetch=not dry_run, nbp=nbp,
                )
                snapshots.append(snapshot)
                tax_year = vat.snapshot_tax_year(snapshot) if snapshot else 0
                if snapshot:
                    pending[tax_year] = (
                        pending.get(tax_year, Decimal("0")) + vat.exempt_net_pln(snapshot)
                    )
                exempt_after.append(pending.get(tax_year, Decimal("0")))
        except vat.InvoiceTaxError as exc:
            logger.info(
                "invoice_tax_refused client=%s entity=%s code=%s dry_run=%s",
                client_key, entity_key, exc.code, dry_run,
            )
            refused.append({
                "client_key": client_key, "client": client_config.name,
                "entity": entity_key, "error": exc.code, "detail": exc.message,
            })
            continue
        if dry_run:
            for tax_year, amount in pending.items():
                exempt_running[(entity_key, tax_year)] = amount

        logo_path = _resolve_logo(accounting_path, entity.logo, user_root) if groups else None

        for index, ((group_name, billable_entries), snapshot) in enumerate(zip(groups, snapshots)):
            with _reading(data_dir) as read_conn:
                number_str, series_key, series_seq = allocate_number(
                    read_conn, config, entity, invoice_date,
                    data_dir=data_dir, reserved=reserved,
                )
            legacy_number = parse_invoice_number(number_str) if not series_key else None
            reserved[series_key] = series_seq if series_key else legacy_number
            invoice = generate_invoice(
                entries=billable_entries,
                group_name=group_name,
                client_config=client_config,
                company=entity,
                services=config.services,
                invoice_number=number_str,
                invoice_date=invoice_date,
                currency=currency,
            )
            invoice.tax = snapshot
            issued_total, income_lines = issued_amounts(
                billable_entries, config.services, invoice.total, snapshot, entity,
            )

            summary = {
                "invoice_number": invoice.number,
                "client_key": client_key,
                "client": client_config.name,
                "group": group_name,
                "items": len(invoice.items),
                "total": issued_total,
                "currency": currency,
                "terms": invoice.due_date.isoformat() if invoice.due_date else str(invoice.client.terms),
                "entry_uids": [e.uid for e in billable_entries],
                "entry_descriptions": [e.description for e in billable_entries],
            }
            if entity_key != config.default_entity or len(config.companies) > 1:
                summary["entity"] = entity_key
            if snapshot.get("rate_pending"):
                summary["rate_pending"] = True

            if not dry_run:
                html = generate_invoice_html(invoice, logo_path=logo_path)
                pdf_path = output_dir / invoice_pdf_filename(number_str, invoice_date)
                summary["file"] = str(pdf_path)

                # By uid: the entries were resolved before the PDF render, and
                # an entry another writer invoiced since then fails the active
                # line index rather than being billed twice.
                published = False
                try:
                    _refuse_taken_pdf_name(pdf_path, user_root, number=number_str, data_dir=data_dir)
                    generate_invoice_pdf(html, pdf_path, root=accounting_path, user_root=user_root)
                    published = True
                    with write_transaction(data_dir) as conn:
                        create_invoice(
                            conn, number=number_str, client=client_key,
                            entity=entity_key, group_name=group_name,
                            issue_date=invoice_date, total=issued_total,
                            entry_uids=[e.uid for e in billable_entries],
                            pdf_path=str(pdf_path),
                            income_lines=income_lines,
                            lines=line_snapshots(billable_entries, config.services),
                            currency=invoice.currency,
                            tax=snapshot,
                            series_key=series_key,
                            series_seq=series_seq,
                        )
                        if record_schedule and client_config.schedule == "monthly":
                            set_invoice_schedule_generation(conn, client_key)
                except Exception as exc:
                    # Only a PDF this run published; a name already taken is
                    # somebody else's file.
                    if published:
                        _remove_published_pdf(pdf_path, user_root)
                    logger.error(
                        "invoice_record_failed invoice=%s client=%s error=%s published=%s",
                        number_str, client_key, exc, published,
                    )
                    if last_legacy_recorded is not None:
                        persist_next_invoice_number(
                            last_legacy_recorded + 1, db_path=db_path, config_path=config_path,
                        )
                    issued = ", ".join(r["invoice_number"] for r in results) or "none"
                    raise InvoiceRecordError(
                        f"could not record {number_str}: {exc} "
                        f"(issued earlier in this run: {issued})",
                        issued=results,
                    ) from exc

            if snapshot and vat.exempt_net_pln(snapshot):
                # An issued invoice is stored by now; a previewed one is pending.
                summary["exempt_limit"] = _exempt_limit_view(
                    entity, vat.snapshot_tax_year(snapshot), data_dir,
                    pending=exempt_after[index] if dry_run else Decimal("0"),
                )

            results.append(summary)
            if legacy_number is not None:
                last_legacy_recorded = legacy_number

    if not dry_run and last_legacy_recorded is not None:
        persist_next_invoice_number(
            last_legacy_recorded + 1, db_path=db_path, config_path=config_path,
        )
    if refused:
        raise InvoicesRefused(refused, issued=results)

    return results


def _month_end(day: date) -> date:
    import calendar

    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def sale_for_entries(
    entries: list[WorkEntry], issue_date: date, *, period: str | None = None,
) -> dict:
    """The sale an invoice states: the day of its work, or the calendar months it covers.

    ``{"date": "2027-07-30", "period": None}`` when every entry is on one
    day. Otherwise ``{"date": None, "period": [start, end]}``: with
    ``period`` (``YYYY-MM``, the generate run's), from the first day of the
    earlier of that month and the first entry's month to the end of that
    month; else the first day of the first entry's month to the last day of
    the last entry's. The end is capped at the issue date, so July's invoice
    issued on 15 July covers 1 to 15 July, but not when work is dated after
    the issue, which the snapshot then refuses as an advance invoice.
    """
    days = sorted(entry.date for entry in entries)
    if days[0] == days[-1]:
        return {"date": days[0].isoformat(), "period": None}
    if period:
        year, month = (int(part) for part in period.split("-"))
        end = _month_end(date(year, month, 1))
        # A run bills every unbilled entry up to the period's end, earlier months too.
        start = min(date(year, month, 1), days[0].replace(day=1))
    else:
        start = days[0].replace(day=1)
        end = _month_end(days[-1])
    if days[-1] <= issue_date and start <= issue_date:
        end = min(end, issue_date)
    return {"date": None, "period": [start.isoformat(), end.isoformat()]}


def tax_snapshot_for(
    config: InvoicingConfig,
    entity: CompanyConfig,
    client: ClientConfig,
    entries: list[WorkEntry],
    issue_date: date,
    *,
    currency: str,
    data_dir: Path,
    line_overrides: dict[str, dict] | None = None,
    period: str | None = None,
    exempt_pending: dict[int, Decimal] | None = None,
    fetch: bool = True,
    nbp: bool = True,
) -> dict:
    """The tax snapshot for an invoice about to be issued, ``{}`` for a non-``PL`` entity.

    ``period`` is the generate run's ``YYYY-MM``, which names the sale's month
    (:func:`sale_for_entries`). ``exempt_pending`` is what the same run issues
    first, for the exemption limit (``vat.build_tax_snapshot``).

    Opens the store only for a ``PL`` entity, for the NBP rate, which
    :func:`istota.money.core.fx.rate_before` fetches and stores when the store
    has none recent enough, unless ``fetch`` is False (the preview) or ``nbp``
    is (``[money] fx_sources`` leaves NBP out). Raises
    :class:`istota.money.core.vat.InvoiceTaxError`.
    """
    if entity.jurisdiction != "PL":
        return {}
    from istota.money import db
    from istota.money.work import ensure_store

    with db.get_db(ensure_store(data_dir)) as conn:
        return vat.build_tax_snapshot(
            config, entity, client, entries, issue_date,
            sale_for_entries(entries, issue_date, period=period),
            currency=currency, conn=conn, line_overrides=line_overrides,
            exempt_pending=exempt_pending, fetch=fetch, nbp=nbp,
        )


def _exempt_limit_view(
    entity: CompanyConfig, year: int, data_dir: Path, *, pending: Decimal = Decimal("0"),
) -> dict | None:
    from istota.money import db
    from istota.money.work import ensure_store

    with db.get_db(ensure_store(data_dir)) as conn:
        status = vat.exempt_limit_status(conn, entity, year, pending=pending)
    if status is None:
        return None
    return status.as_dict()


class InvoicesRefused(vat.InvoiceTaxError):
    """A generation run that refused one or more clients on tax grounds.

    ``refused`` holds one ``{client_key, client, entity, error, detail}`` per
    client and entity; ``issued`` the summaries of the invoices the run did issue. ``code`` is
    the first refusal's.
    """

    def __init__(self, refused: list[dict], *, issued: list[dict]):
        keys = [r["client_key"] for r in refused]
        message = "; ".join(
            f"{r['client']} ({r['entity']}): {r['detail']}" if keys.count(r["client_key"]) > 1
            else f"{r['client']}: {r['detail']}"
            for r in refused
        )
        super().__init__(refused[0]["error"], message)
        self.refused = list(refused)
        self.issued = list(issued)


class EntrySelectionError(ValueError):
    """A named entry that cannot be billed: ``code`` is ``not_found`` or ``invoiced``."""

    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def _named_entries(entries: list[WorkEntry], uids: list[str]) -> list[WorkEntry]:
    """The entries ``uids`` name, in display order; every one must exist and be unbilled."""
    by_uid = {e.uid: e for e in entries if e.uid}
    wanted = list(dict.fromkeys(uids))
    missing = [uid for uid in wanted if uid not in by_uid]
    if missing:
        raise EntrySelectionError(
            f"no work entry with uid {', '.join(missing)}", code="not_found",
        )
    invoiced = [f"{uid} ({by_uid[uid].invoice})" for uid in wanted if by_uid[uid].invoice]
    if invoiced:
        raise EntrySelectionError(
            f"work entry already invoiced: {', '.join(invoiced)}", code="invoiced",
        )
    chosen = set(wanted)
    return [e for e in entries if e.uid in chosen]


class InvoiceRecordError(RuntimeError):
    """An invoice's PDF was rendered but its row and lines could not be recorded.

    ``issued`` holds the summaries of the invoices this run recorded before it.
    """

    def __init__(self, message: str, issued: list[dict] | None = None):
        super().__init__(message)
        self.issued = list(issued or [])


class InvoiceIssueBusy(RuntimeError):
    """Another issuer held the invoice-issuing lock past the deadline."""


# A generate run renders one PDF per invoice, about a second each with WeasyPrint.
ISSUE_LOCK_TIMEOUT_SECONDS = 120.0

_ISSUING = threading.local()


def _issue_lock_path(data_dir: Path) -> Path:
    from istota.money.work import db_path_for

    return db_path_for(data_dir).parent / ".invoice-issue.lock"


def _pdf_name_owner(data_dir: Path, pdf_path: Path) -> str | None:
    """The recorded invoice whose PDF has this name, one at this very path first."""
    from istota.money.work import _reading

    with _reading(data_dir) as conn:
        row = conn.execute(
            "SELECT number FROM invoices WHERE pdf_path = ? OR substr(pdf_path, -length(?)) = ? "
            "ORDER BY pdf_path = ? DESC, number LIMIT 1",
            (str(pdf_path), f"/{pdf_path.name}", f"/{pdf_path.name}", str(pdf_path)),
        ).fetchone()
    return row[0] if row is not None else None


def _refuse_taken_pdf_name(
    pdf_path: Path, user_root: Path | None, *, number: str, data_dir: Path,
) -> None:
    """Refuse before rendering when something already holds the PDF's name.

    ``generate_invoice_pdf`` refuses the same at publish time; checking first
    skips a render that could not be kept. With ``user_root`` the question is
    asked through the no-follow walk, so it cannot probe another user's folder.
    Both callers pick an unrecorded ``number`` under the issuing lock, so the
    file is either another invoice's whose number gives the same name (``FV/7``
    and ``FV_7``), which must stay, or one an interrupted run left, which stops
    every retry until somebody moves it (ISSUE-972).
    """
    if user_root is not None:
        from istota.money.invoice_files import name_taken  # noqa: PLC0415

        taken = name_taken(user_root, pdf_path)
    else:
        taken = os.path.lexists(pdf_path)
    if taken:
        owner = _pdf_name_owner(data_dir, pdf_path)
        if owner is not None:
            raise FileExistsError(
                errno.EEXIST,
                f"invoice {owner} already has a PDF with the name {number} would get; leave "
                "that file where it is and change the entity's number pattern so the two "
                "PDF names differ",
                str(pdf_path),
            )
        raise FileExistsError(
            errno.EEXIST,
            f"an invoice PDF already has this name and no invoice record holds {number}; "
            "it was left by an interrupted run, so move it aside and issue again",
            str(pdf_path),
        )


def _remove_published_pdf(pdf_path: Path, user_root: Path | None) -> None:
    """Remove a PDF this run published, for an invoice that was not recorded."""
    if user_root is not None:
        from istota.money.invoice_files import remove_file  # noqa: PLC0415

        remove_file(user_root, pdf_path)
    else:
        pdf_path.unlink(missing_ok=True)


@contextmanager
def invoice_issue_lock(data_dir: Path, *, timeout_seconds: float = ISSUE_LOCK_TIMEOUT_SECONDS):
    """Hold the store's invoice-issuing lock: one issuer at a time, across processes.

    Generation and manual creation pick the next number, render a PDF named
    for it and record the row; two at once would pick the same number. The
    anchor sits beside ``money.db``, so the web, the CLI, the skill and the
    scheduler share it. Re-entering on the same thread is a no-op, which lets
    a caller check something under the lock and then call the issuer.
    """
    anchor = _issue_lock_path(data_dir)
    key = os.path.abspath(anchor)
    held = _ISSUING.__dict__.setdefault("paths", set())
    if key in held:
        yield
        return
    anchor.parent.mkdir(parents=True, exist_ok=True)
    with exclusive_lock(
        anchor,
        timeout_seconds=timeout_seconds,
        poll_seconds=0.1,
        on_timeout=lambda _path: InvoiceIssueBusy(
            "another invoice is being issued; try again in a moment",
        ),
        nofollow=True,
    ):
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)


def check_scheduled_invoices(
    config: InvoicingConfig,
    db_conn,
    today: date | None = None,
    data_dir: Path | None = None,
) -> list[str]:
    """Return client keys that are due for scheduled invoice generation.

    Checks each client with ``schedule = "monthly"``.  A client is due when
    ``today >= schedule_day`` (clamped to the last day of the month) and the
    month is not settled yet (:func:`month_settled`).
    """
    if today is None:
        today = date.today()

    due: list[str] = []
    for client_key, client_cfg in config.clients.items():
        if client_cfg.schedule != "monthly":
            continue
        if today < scheduled_generation_day(today.year, today.month, client_cfg.schedule_day):
            continue
        if month_settled(db_conn, client_key, client_cfg, today, data_dir):
            continue
        due.append(client_key)

    return due


def scheduled_generation_day(year: int, month: int, schedule_day: int) -> date:
    """A monthly client's generation day in that month, clamped to its last day."""
    import calendar

    return date(year, month, min(schedule_day, calendar.monthrange(year, month)[1]))


def month_settled(db_conn, client_key: str, client_config: ClientConfig, today: date,
                  data_dir: Path | None = None) -> bool:
    """Whether the scheduler is done with this client for ``today``'s month.

    A recorded generation settles it, and with ``data_dir`` so does any invoice
    issued this month, by hand or by a run whose schedule state was not
    recorded. A voided one counts too: the work it released waits for a
    replacement made by hand or next month's run (ISSUE-1405).

    So does a run that found nothing to bill (:func:`settle_empty_month`), if it
    was on or after the schedule day as it is set now: a day moved to a later
    one is still to come, since nothing was invoiced (ISSUE-1419).

    The scheduler and the reminders both ask this.
    """
    from istota.money.db import get_invoice_schedule_state

    def this_month(day: date) -> bool:
        return (day.year, day.month) == (today.year, today.month)

    state = get_invoice_schedule_state(db_conn, client_key)
    if state and state.last_generation_at:
        if this_month(date.fromisoformat(state.last_generation_at[:10])):
            return True
    if state and state.last_empty_on:
        looked = date.fromisoformat(state.last_empty_on)
        due_on = scheduled_generation_day(today.year, today.month, client_config.schedule_day)
        if this_month(looked) and looked >= due_on:
            return True
    if data_dir is None:
        return False
    from istota.money.work import list_invoices

    return any(this_month(invoice.issue_date)
               for invoice in list_invoices(data_dir, client=client_key))


def settle_empty_month(data_dir: Path, client_key: str, today: date) -> bool:
    """Close the month for a due client whose scheduled run had nothing to bill.

    False, with nothing recorded, when the client has unbilled work after all:
    logged while the run looked, or work generation cannot bill (a service that
    is not configured), which the user has to correct first. A free-amount line
    released by a void (``_manual``) does not count: no run ever bills one, and
    its replacement is made by hand.
    """
    from istota.money.db import set_invoice_schedule_empty
    from istota.money.work import get_uninvoiced_entries, write_transaction

    with write_transaction(data_dir) as conn:
        unbilled = get_uninvoiced_entries(data_dir, client=client_key, conn=conn)
        if any(entry.service != "_manual" for entry in unbilled):
            return False
        set_invoice_schedule_empty(conn, client_key, today)
    logger.info("invoice_schedule_nothing_to_bill client=%s day=%s", client_key, today)
    return True


def update_invoice_number(config_path: Path, new_number: int) -> None:
    """Update next_invoice_number in the invoicing config file."""
    text = config_path.read_text(encoding="utf-8")
    updated = re.sub(
        r"(next_invoice_number\s*=\s*)\d+",
        f"\\g<1>{new_number}",
        text,
    )
    from istota.storage import write_regular_file  # noqa: PLC0415

    # A link at the config's name is refused rather than written through
    # (ISSUE-723); the counter is not advanced silently either.
    if not write_regular_file(config_path, updated):
        raise OSError(f"could not write {config_path.name}")


# =============================================================================
# Invoice HTML / PDF
# =============================================================================


_CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£"}


def format_money(amount: float, currency: str) -> str:
    """An amount as an invoice prints it: ``€1,200.00``, or ``CHF 1,200.00``.

    A symbol only for the codes where it names one currency; ``$`` alone
    would not say which dollar a CAD or AUD invoice asks for.
    """
    symbol = _CURRENCY_SYMBOLS.get(currency.upper())
    if symbol is not None:
        return f"{symbol}{amount:,.2f}"
    return f"{currency} {amount:,.2f}"


def _logo_image(logo_path: Path | LogoImage | None) -> LogoImage | None:
    """The logo to embed: already read, or read here from a resolved path.

    A path comes only from ``_resolve_logo`` with no user root; its bytes take
    the same raster check as the walked read.
    """
    if logo_path is None or isinstance(logo_path, LogoImage):
        return logo_path
    try:
        data = logo_path.read_bytes()
    except OSError:
        return None
    return _raster_logo(data)


def _embed_logo(logo: LogoImage) -> str:
    data = base64.b64encode(logo.data).decode("ascii")
    return f"data:{logo.mime_type};base64,{data}"


def generate_invoice_html(invoice: Invoice, logo_path: Path | LogoImage | None = None) -> str:
    """Generate HTML for an invoice, suitable for PDF conversion.

    Every interpolated string is HTML-escaped. These are names, addresses and
    descriptions the user typed — into the CLI once, and into a browser form
    since — so an unescaped ``&`` in a company name is enough to garble the
    rendered PDF, and a stray tag is enough to restyle it.

    An invoice with a tax snapshot renders from the snapshot
    (:func:`_snapshot_invoice_html`); every other invoice renders as below,
    byte for byte as it did before snapshots existed.
    """
    if invoice.tax:
        return _snapshot_invoice_html(invoice, _logo_image(logo_path))
    esc = html.escape
    logo = _logo_image(logo_path)
    company_name = esc(invoice.company.name)
    company_address = esc(invoice.company.address)
    client_name = esc(invoice.client.name)
    client_address = esc(invoice.client.address)
    client_email = esc(invoice.client.email)
    group_name = esc(invoice.group_name) if invoice.group_name else ""
    number = esc(str(invoice.number))

    def money(amount: float) -> str:
        return esc(format_money(amount, invoice.currency))

    items_html = ""
    has_discounts = any(item.discount > 0 for item in invoice.items)
    for item in invoice.items:
        desc_html = (
            f"<br><span class='item-desc'>{esc(item.description)}</span>"
            if item.description else ""
        )
        discount_cell = (
            f'<td class="right">{money(item.discount)}</td>' if has_discounts else ""
        )
        items_html += f"""
        <tr>
            <td>{esc(item.display_name)}{desc_html}</td>
            <td class="right">{item.quantity:.2f}</td>
            <td class="right">{money(item.rate)}</td>
            {discount_cell}
            <td class="right">{money(item.amount)}</td>
        </tr>"""

    payment_html = ""
    if invoice.company.payment_instructions:
        payment_html = f"""
    <div class="payment">
        <div class="section-label">Payment Instructions</div>
        <div style="white-space: pre-line;">{esc(invoice.company.payment_instructions)}</div>
    </div>"""

    group_label = f" - {group_name}" if group_name else ""
    discount_header = '<th class="right">Discount</th>' if has_discounts else ""
    total_colspan = 4 if has_discounts else 3
    due_text = (
        invoice.due_date.strftime("%B %d, %Y")
        if invoice.due_date else esc(str(invoice.client.terms))
    )

    return f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <title>Invoice {number}</title>
    <style>
        @page {{ size: letter; margin: 0.75in; }}
        body {{ font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 11pt; color: #333; margin: 0; padding: 0; }}
        .header {{ display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 40px; padding-bottom: 20px; border-bottom: 2px solid #2c3e50; }}
        .company-name {{ font-size: 24pt; font-weight: bold; color: #2c3e50; }}
        .company-logo {{ max-width: 200px; height: auto; }}
        .invoice-meta {{ text-align: right; }}
        .invoice-title {{ font-size: 18pt; font-weight: bold; color: #2c3e50; margin-bottom: 8px; }}
        .meta-row {{ margin: 4px 0; }}
        .meta-label {{ font-weight: bold; color: #7f8c8d; }}
        .addresses {{ display: flex; justify-content: space-between; margin-bottom: 30px; }}
        .address-block {{ width: 45%; }}
        .section-label {{ font-weight: bold; color: #7f8c8d; text-transform: uppercase; font-size: 9pt; letter-spacing: 0.5px; margin-bottom: 8px; }}
        table {{ width: 100%; border-collapse: collapse; margin-bottom: 30px; }}
        th {{ background: #2c3e50; color: white; padding: 10px 12px; text-align: left; font-size: 10pt; text-transform: uppercase; letter-spacing: 0.5px; }}
        th.right {{ text-align: right; }}
        td {{ padding: 10px 12px; border-bottom: 1px solid #e0e0e0; }}
        td.right {{ text-align: right; }}
        .item-desc {{ font-size: 9pt; color: #666; }}
        tfoot .summary-row td {{ border-bottom: none; padding-top: 6px; padding-bottom: 6px; }}
        tfoot .amount-due {{ font-size: 14pt; font-weight: bold; color: #2c3e50; border-top: 2px solid #2c3e50; padding-top: 10px; }}
        .payment {{ margin-top: 30px; padding: 16px; background: #f8f9fa; border-radius: 6px; border-left: 4px solid #2c3e50; }}
    </style>
</head>
<body>
    <div class="header">
        <div>
            {f'<img class="company-logo" src="{_embed_logo(logo)}" alt="{company_name}">' if logo is not None else f'<div class="company-name">{company_name}</div>'}
            <div style="white-space: pre-line; color: #666; margin-top: 4px;">{company_address}</div>
        </div>
        <div class="invoice-meta">
            <div class="invoice-title">INVOICE</div>
            <div class="meta-row"><span class="meta-label">Number:</span> {number}</div>
            <div class="meta-row"><span class="meta-label">Date:</span> {invoice.date.strftime("%B %d, %Y")}</div>
            <div class="meta-row"><span class="meta-label">Terms:</span> {due_text}</div>
        </div>
    </div>

    <div class="addresses">
        <div class="address-block">
            <div class="section-label">Bill To</div>
            <div><strong>{client_name}</strong></div>
            <div style="white-space: pre-line;">{client_address}</div>
            {f'<div>{client_email}</div>' if client_email else ''}
        </div>
        <div class="address-block" style="text-align: right;">
            {f'<div class="section-label">Reference</div><div>{group_name}</div>' if group_name else ''}
        </div>
    </div>

    <table>
        <thead>
            <tr>
                <th>Description{group_label}</th>
                <th class="right">Qty</th>
                <th class="right">Unit Price</th>
                {discount_header}
                <th class="right">Total</th>
            </tr>
        </thead>
        <tbody>
            {items_html}
        </tbody>
        <tfoot>
            <tr class="summary-row">
                <td colspan="{total_colspan}" class="right"><strong>Net Price</strong></td>
                <td class="right">{money(invoice.total)}</td>
            </tr>
            <tr class="summary-row">
                <td colspan="{total_colspan}" class="right"><strong>Amount Due</strong></td>
                <td class="right amount-due">{money(invoice.total)}</td>
            </tr>
        </tfoot>
    </table>

    {payment_html}
</body>
</html>"""


def _dotted_date(value: str) -> str:
    """``2027-07-31`` as a Polish invoice prints it: ``31.07.2027``."""
    return date.fromisoformat(value).strftime("%d.%m.%Y")


_CSS_STRING_SAFE = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 .,:;/_-()"
)


def _css_string(text: str) -> str:
    """``text`` as a quoted CSS string, every other character a six-digit escape.

    It goes inside ``<style>``, where HTML escaping does not apply, so a quote,
    a backslash or ``</style>`` in a name the user typed must not survive as itself.
    """
    # CSS swallows one space after a hex escape, so each escape carries its own.
    escaped = "".join(ch if ch in _CSS_STRING_SAFE else f"\\{ord(ch):06x} " for ch in text)
    return f'"{escaped}"'


def _css_page_content(template: str) -> str:
    """A ``{page}``/``{pages}`` label as a ``content`` value of strings and page counters."""
    pieces = []
    for token in re.split(r"(\{pages?\})", template):
        if token == "{page}":
            pieces.append("counter(page)")
        elif token == "{pages}":
            pieces.append("counter(pages)")
        elif token:
            pieces.append(_css_string(token))
    return " ".join(pieces)


def _snapshot_invoice_html(invoice: Invoice, logo: LogoImage | None) -> str:
    """The layout of an invoice issued by a ``PL`` entity, rendered from its tax snapshot.

    Spec ``money-currencies-and-eu-invoice-content``, section 5: both parties'
    tax IDs, the sale date or period, the lines with their rate codes, the
    totals by rate, the legally required annotations and the NBP rate, labelled
    in the snapshot's language and formatted by babel for it. The number, the
    due date, the logo and the payment instructions come from the invoice.
    """
    from . import invoice_labels

    esc = html.escape
    tax = invoice.tax
    language = tax.get("language") or "en"
    label = invoice_labels.labels_for(language)
    currency = tax["currency"]

    def money(amount, code: str = currency) -> str:
        return esc(invoice_labels.format_amount(amount, code, language))

    def number(value) -> str:
        return esc(invoice_labels.format_number(value, language))

    sale = tax["sale"]
    if sale["date"]:
        sale_row = (label["sale_date"], _dotted_date(sale["date"]))
    else:
        start, end = sale["period"]
        sale_row = (label["sale_period"], f"{_dotted_date(start)} - {_dotted_date(end)}")
    if invoice.due_date:
        due_row = (label["due"], invoice.due_date.strftime("%d.%m.%Y"))
    else:
        due_row = (label["terms"], str(invoice.client.terms))

    def phrases(text: str) -> str:
        """A ``pl-en`` label as its Polish over its English, neither broken inside."""
        parts = text.split(" / ")
        return "<br>".join(
            f'<span class="phrase">{esc(part)}{" /" if i < len(parts) - 1 else ""}</span>'
            for i, part in enumerate(parts)
        )

    meta_rows = [
        (label["number"], str(invoice.number)),
        (label["issue_date"], _dotted_date(tax["issue_date"])),
        sale_row,
        due_row,
    ]
    meta_html = "".join(
        f'<tr><td class="meta-label">{phrases(name)}</td>'
        f'<td class="meta-value">{esc(value)}</td></tr>'
        for name, value in meta_rows
    )
    if invoice.group_name:
        meta_html += (
            f'<tr><td class="meta-label">{phrases(label["reference"])}</td>'
            f'<td class="meta-value meta-wrap">{esc(invoice.group_name)}</td></tr>'
        )

    def party(title: str, data: dict, ids: list[tuple[str, str]]) -> str:
        id_html = "".join(
            f"<div>{esc(name)}: {esc(value)}</div>" for name, value in ids if value
        )
        return (
            f'<div class="section-label">{esc(title)}</div>'
            f"<div><strong>{esc(data['name'])}</strong></div>"
            f'<div style="white-space: pre-line;">{esc(data["address"])}</div>'
            f"{id_html}"
        )

    seller, buyer = tax["seller"], tax["buyer"]
    seller_html = party(label["seller"], seller, [
        (label["nip"], seller["nip"]), (label["vat_id"], seller["vat_id"]),
        (label["country"], seller["country"]),
    ])
    buyer_polish = buyer["country"] == "PL" or (not buyer["country"] and vat.valid_nip(buyer["tax_id"]))
    buyer_html = party(label["buyer"], buyer, [
        (label["nip"] if buyer_polish else label["tax_id"], buyer["tax_id"]),
        (label["vat_id"], buyer["vat_id"]), (label["country"], buyer["country"]),
    ])

    lines = tax["lines"]
    show_pkwiu = any(line["pkwiu"] for line in lines)
    show_discount = any(Decimal(line["discount"]) for line in lines)
    headers = [label["lp"], label["description"]]
    if show_pkwiu:
        headers.append(label["pkwiu"])
    headers += [label["unit"], label["quantity"], label["unit_price"]]
    if show_discount:
        headers.append(label["discount"])
    headers += [label["net"], label["rate"]]
    head_html = "".join(
        (f'<th class="right">{phrases(name)}</th>' if i > 1 else f"<th>{phrases(name)}</th>")
        for i, name in enumerate(headers)
    )
    rows_html = ""
    for line in lines:
        detail = (
            f"<br><span class='item-desc'>{esc(line['detail'])}</span>" if line["detail"] else ""
        )
        cells = [
            f"<td>{line['n']}</td>",
            f'<td class="desc">{esc(line["description"])}{detail}</td>',
        ]
        if show_pkwiu:
            cells.append(f'<td class="right">{esc(line["pkwiu"])}</td>')
        cells += [
            f'<td class="right">{esc(line["unit"])}</td>',
            f'<td class="right">{number(line["quantity"])}</td>',
            f'<td class="right">{money(line["unit_price"])}</td>',
        ]
        if show_discount:
            cells.append(f'<td class="right">{money(line["discount"])}</td>')
        cells += [
            f'<td class="right">{money(line["net"])}</td>',
            f'<td class="right">{esc(invoice_labels.rate_label(line["rate_code"]))}</td>',
        ]
        rows_html += f"\n            <tr>{''.join(cells)}</tr>"

    totals_html = ""
    for group in tax["totals"]:
        gross = Decimal(group["net"]) + Decimal(group["vat"])
        totals_html += (
            f'\n            <tr><td>{esc(invoice_labels.rate_label(group["rate_code"]))}</td>'
            f'<td class="right">{money(group["net"])}</td>'
            f'<td class="right">{money(group["vat"])}</td>'
            f'<td class="right">{money(gross)}</td></tr>'
        )

    notes = []
    annotations = tax["annotations"]
    if annotations["reverse_charge"]:
        notes.append(esc(label["reverse_charge"]))
    if annotations["np_basis"]:
        notes.append(esc(label["np_supply"]))
    if annotations["exemption"]:
        notes.append(f"{esc(label['exemption'])}: {esc(annotations['exemption'])}")
    rate = tax.get("fx")
    if rate:
        notes.append(esc(label["fx_rate"]).format(
            ref=f'<span class="nowrap">{esc(rate["ref"])}</span>',
            date=_dotted_date(rate["rate_date"]), base=esc(rate["base"]),
            rate=esc(invoice_labels.format_number(rate["rate"], language)),
        ))
        vat_pln = [Decimal(g["vat_pln"]) for g in tax["totals"] if g["vat_pln"] is not None]
        if vat_pln:
            notes.append(f"{esc(label['vat_pln'])}: {money(sum(vat_pln), 'PLN')}")
    notes_html = "".join(f'<div class="note">{note}</div>' for note in notes)

    payment_rows = [
        (label["bank_account"], seller.get("bank_iban", "")),
        (label["swift"], seller.get("bank_swift", "")),
    ]
    payment_inner = "".join(
        f"<div>{esc(name)}: {esc(value)}</div>" for name, value in payment_rows if value
    )
    if invoice.company.payment_instructions:
        payment_inner += (
            f'<div style="white-space: pre-line;">{esc(invoice.company.payment_instructions)}</div>'
        )
    payment_html = (
        f'<div class="payment"><div class="section-label">{esc(label["payment"])}</div>'
        f"{payment_inner}</div>"
        if payment_inner else ""
    )
    seller_name = esc(seller["name"])
    heading = (
        f'<img class="company-logo" src="{_embed_logo(logo)}" alt="{seller_name}">'
        if logo is not None else f'<div class="company-name">{seller_name}</div>'
    )
    title = esc(label["invoice"])
    footer_left = _css_string(f"{label['invoice']} {invoice.number} · {seller['name']}")
    footer_right = _css_page_content(label["page"])

    return f"""<!DOCTYPE html>
<html lang="{'en' if language == 'en' else 'pl'}">
<head>
    <meta charset="utf-8">
    <title>{title} {esc(str(invoice.number))}</title>
    <style>
        @page {{
            size: A4; margin: 18mm 18mm 20mm;
            @bottom-left {{ content: {footer_left}; font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 7.5pt; color: #7f8c8d; vertical-align: top; padding-top: 5mm; }}
            @bottom-right {{ content: {footer_right}; font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 7.5pt; color: #7f8c8d; vertical-align: top; padding-top: 5mm; white-space: nowrap; }}
        }}
        body {{ font-family: "Helvetica Neue", Helvetica, Arial, sans-serif; font-size: 10pt; color: #333; margin: 0; padding: 0; }}
        .header {{ display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 28px; padding-bottom: 16px; border-bottom: 2px solid #2c3e50; }}
        .heading {{ flex: 1 1 auto; padding-right: 16px; }}
        .company-name {{ font-size: 18pt; font-weight: bold; color: #2c3e50; }}
        .company-logo {{ max-width: 200px; height: auto; }}
        .invoice-meta {{ flex: 0 0 auto; }}
        .invoice-title {{ font-size: 16pt; font-weight: bold; color: #2c3e50; margin-bottom: 8px; text-align: right; }}
        table.meta-grid {{ width: auto; margin: 0 0 0 auto; }}
        table.meta-grid td {{ padding: 2px 0; border-bottom: none; vertical-align: baseline; }}
        table.meta-grid td.meta-label {{ font-weight: bold; color: #7f8c8d; font-size: 9pt; }}
        table.meta-grid td.meta-value {{ padding-left: 12px; white-space: nowrap; }}
        table.meta-grid td.meta-wrap {{ white-space: normal; }}
        .phrase {{ white-space: nowrap; }}
        .nowrap {{ white-space: nowrap; }}
        .addresses {{ display: flex; justify-content: space-between; margin-bottom: 24px; }}
        .address-block {{ width: 47%; }}
        .section-label {{ font-weight: bold; color: #7f8c8d; text-transform: uppercase; font-size: 8pt; letter-spacing: 0.5px; margin-bottom: 6px; }}
        table {{ width: 100%; border-collapse: collapse; margin-bottom: 20px; }}
        th {{ background: #2c3e50; color: white; padding: 6px; text-align: left; font-size: 8pt; vertical-align: bottom; }}
        th.right {{ text-align: right; }}
        td {{ padding: 6px; border-bottom: 1px solid #e0e0e0; }}
        td.right {{ text-align: right; }}
        .items {{ font-size: 9pt; }}
        .items th {{ font-size: 7.5pt; padding: 5px; }}
        .items td {{ padding: 5px; white-space: nowrap; vertical-align: top; }}
        .items td.desc {{ white-space: normal; width: 100%; }}
        .items tr {{ break-inside: avoid; }}
        .item-desc {{ font-size: 8pt; color: #666; }}
        .summary {{ break-inside: avoid; }}
        .totals {{ width: auto; margin-left: auto; }}
        .totals td {{ white-space: nowrap; }}
        .totals tfoot td {{ font-weight: bold; border-bottom: none; }}
        .amount-due {{ font-size: 13pt; font-weight: bold; color: #2c3e50; text-align: right; margin-bottom: 20px; }}
        .closing {{ break-inside: avoid; }}
        .note {{ margin: 3px 0; }}
        .payment {{ margin-top: 20px; padding: 12px; background: #f8f9fa; border-radius: 6px; border-left: 4px solid #2c3e50; }}
    </style>
</head>
<body>
    <div class="header">
        <div class="heading">{heading}</div>
        <div class="invoice-meta">
            <div class="invoice-title">{title}</div>
            <table class="meta-grid">{meta_html}</table>
        </div>
    </div>

    <div class="addresses">
        <div class="address-block">{seller_html}</div>
        <div class="address-block">{buyer_html}</div>
    </div>

    <table class="items">
        <thead><tr>{head_html}</tr></thead>
        <tbody>{rows_html}
        </tbody>
    </table>

    <div class="summary">
        <div class="section-label">{esc(label["totals_by_rate"])}</div>
        <table class="totals">
            <thead><tr><th>{phrases(label["rate"])}</th><th class="right">{phrases(label["net"])}</th><th class="right">{phrases(label["vat"])}</th><th class="right">{phrases(label["gross"])}</th></tr></thead>
            <tbody>{totals_html}
            </tbody>
            <tfoot><tr><td>{esc(label["total"])}</td><td class="right">{money(tax["net_total"])}</td><td class="right">{money(tax["vat_total"])}</td><td class="right">{money(tax["gross_total"])}</td></tr></tfoot>
        </table>
        <div class="amount-due">{esc(label["amount_due"])}: {money(tax["gross_total"])}</div>
    </div>

    <div class="closing">
        {notes_html}
        {payment_html}
    </div>
</body>
</html>"""


class _DataOnlyFetcher:
    """A WeasyPrint URL fetcher that answers ``data:`` URLs and refuses the rest.

    The document is built from text the user typed and a logo from their
    workspace, and WeasyPrint's default fetcher opens any URL it is handed —
    ``file:`` and ``http:`` included, from the host-side process, outside the
    task proxy. An SVG reaches it through an ``<image href>`` (ISSUE-775).
    The scheme is checked here before the delegate sees the URL, and the
    delegate is itself a ``URLFetcher`` limited to ``data``.
    """

    _fail_on_errors = False

    def __init__(self, delegate):
        self._delegate = delegate

    def __call__(self, url: str):
        scheme = url.split(":", 1)[0].strip().lower() if ":" in url else ""
        if scheme != "data":
            raise ValueError(f"invoice rendering fetches only data: URLs, not {scheme or 'a relative'!r} ones")
        return self._delegate(url)


def _data_only_url_fetcher() -> _DataOnlyFetcher:
    from weasyprint import URLFetcher

    return _DataOnlyFetcher(URLFetcher(allowed_protocols={"data"}, allow_redirects=False))


def generate_invoice_pdf(
    html: str, output_path: Path, *, root: Path | None = None, user_root: Path | None = None,
) -> None:
    """Convert invoice HTML to PDF using WeasyPrint, at a name nothing holds yet.

    With ``user_root`` the folders are walked from the user root with no link
    followed, ``data_dir``'s own components included, and an output path not
    below it is refused (ISSUE-775). Without it, and with ``root`` (the
    accounting folder) and an ``output_path`` under it, the walk starts at
    ``root`` (ISSUE-723); an output directory configured elsewhere keeps the
    leaf guard alone.

    The bytes go to a dot-prefixed staging file, which is then linked to its
    name without replacing anything: a name already taken raises
    ``FileExistsError`` and the file there is left alone. Two issuers that
    picked one number cannot overwrite each other's PDF. Only the staging
    file is removed here.
    """
    from weasyprint import HTML

    from istota.workspace.writes import open_or_create_dir_below, publish_new  # noqa: PLC0415

    pdf = HTML(string=html, url_fetcher=_data_only_url_fetcher()).write_pdf()
    if user_root is not None:
        from istota.money.invoice_files import open_dir_for_write  # noqa: PLC0415

        dir_fd = open_dir_for_write(user_root, output_path.parent)
    elif root is not None and output_path.parent.is_relative_to(root):
        dir_fd = open_or_create_dir_below(root, output_path.parent)
    else:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        dir_fd = os.open(output_path.parent, os.O_RDONLY | os.O_DIRECTORY)
    staging = f".{output_path.stem}.{secrets.token_hex(6)}.staging"
    try:
        fd = os.open(
            staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o644, dir_fd=dir_fd,
        )
        with os.fdopen(fd, "wb") as file:
            file.write(pdf)
            file.flush()
            os.fsync(file.fileno())
            written = os.fstat(file.fileno())
        publish_new(dir_fd, staging, output_path.name, written)
    finally:
        try:
            os.unlink(staging, dir_fd=dir_fd)
        except FileNotFoundError:
            pass
        os.close(dir_fd)


# =============================================================================
# Income posting (cash-basis)
# =============================================================================


def create_income_posting(
    invoice_number: str,
    client_name: str,
    income_lines: dict[str, float],
    payment_date: date,
    bank_account: str = "Assets:Bank:Checking",
    currency: str = "USD",
    txn_id: str | None = None,
) -> str:
    """Generate a beancount income entry for cash-basis accounting."""
    total = sum(income_lines.values())
    narration = quote_string(f"Payment for {invoice_number}")
    lines = [f'{payment_date.isoformat()} * {quote_string(client_name)} {narration}']
    lines.append(f'  id: "{txn_id or new_txn_id()}"')
    lines.append(f"  {bank_account}  {total:.2f} {currency}")
    for account, amount in sorted(income_lines.items()):
        lines.append(f"  {account}  {-amount:.2f} {currency}")

    return "\n".join(lines)


DEFAULT_INCOME_ACCOUNT = "Income:Services"


def invoice_income_lines(
    entries: list[WorkEntry],
    services: dict[str, ServiceConfig],
    total: float,
) -> dict[str, float]:
    """The income account -> amount split an invoice is issued with.

    Each entry goes to its service's ``income_account`` (or
    ``Income:<Service>``); a ``_manual`` item and an entry whose service is
    not configured go to ``Income:Services``. Amounts are rounded to cents and
    the rounding remainder is put on the largest line, so the lines sum to
    ``round(total, 2)`` exactly: the snapshot is the invoice's total, split.
    Stored on the invoice row at issue and read back when payment is posted,
    so a later rate change never alters what a payment books.
    """
    raw: dict[str, float] = {}
    for entry in entries:
        svc = services.get(entry.service) if entry.service != "_manual" else None
        if svc is not None:
            account = svc.income_account or f"Income:{entry.service.title()}"
            amount = entry_line_item(entry, svc).amount
        else:
            account = DEFAULT_INCOME_ACCOUNT
            amount = line_cents(entry.amount or 0) if entry.service == "_manual" else 0
        raw[account] = raw.get(account, 0) + amount
    lines = {account: round(amount, 2) for account, amount in raw.items() if round(amount, 2)}
    target = round(total, 2)
    remainder = round(target - sum(lines.values()), 2)
    if remainder:
        if lines:
            largest = max(sorted(lines), key=lambda a: abs(lines[a]))
            lines[largest] = round(lines[largest] + remainder, 2)
        else:
            lines[DEFAULT_INCOME_ACCOUNT] = target
    return {account: amount for account, amount in lines.items() if amount}


def issued_amounts(
    entries: list[WorkEntry],
    services: dict[str, ServiceConfig],
    net_total: float,
    snapshot: dict,
    entity: CompanyConfig,
) -> tuple[float, dict[str, float]]:
    """The total an invoice is stored with, and the split a payment books.

    Without VAT charged it is the net total split by income account. With VAT
    it is the snapshot's ``gross_total``, split into the net income lines and
    one line for the VAT on the entity's ``vat_account``
    (``vat.DEFAULT_VAT_ACCOUNT`` when empty), so ``invoice paid`` books
    income net and the VAT payable without knowing about VAT.
    """
    vat_total = Decimal(snapshot.get("vat_total") or "0") if snapshot else Decimal("0")
    if not vat_total:
        return round(net_total, 2), invoice_income_lines(entries, services, net_total)
    lines = invoice_income_lines(entries, services, float(Decimal(snapshot["net_total"])))
    account = entity.vat_account or vat.DEFAULT_VAT_ACCOUNT
    lines[account] = round(lines.get(account, 0) + float(vat_total), 2)
    return float(Decimal(snapshot["gross_total"])), lines


def find_invoice_pdf(invoice_output_dir: Path, invoice_number: str) -> Path | None:
    """Locate the generated PDF for an invoice by its name. Returns the path or None.

    Parses the numeric part of the ``INV-<n>`` invoice number and globs
    ``Invoice-<n:06d>-*.pdf`` across the year subdirectories of
    ``invoice_output_dir``. An invoice row's own ``pdf_path`` is the first
    place to look; this is for a row that has none.
    """
    match = re.match(r"INV-(\d+)", invoice_number)
    if not match:
        return None
    num = int(match.group(1))
    if not invoice_output_dir.exists():
        return None
    pattern = f"Invoice-{num:06d}-*.pdf"
    for year_dir in sorted(invoice_output_dir.iterdir()):
        if year_dir.is_dir():
            for pdf in sorted(year_dir.glob(pattern)):
                return pdf
    return None


# =============================================================================
# Void and manual creation (shared by the CLI and the web routes)
# =============================================================================


def _void_pdf_path(pdf: Path) -> Path:
    """``Invoice-000251-10_15_2026.pdf`` → ``Invoice-000251-10_15_2026-VOID.pdf``."""
    return pdf.with_name(f"{pdf.stem}-VOID{pdf.suffix}")


def void_invoice_with_cleanup(
    data_dir: Path,
    invoice_number: str,
    *,
    invoice_output_dir: Path | None,
    reason: str = "",
    replaced_by: tuple[str, ...] | list[str] = (),
    force: bool = False,
    delete_pdf: bool = False,
    output_tree=None,
    ledgers=(),
) -> dict:
    """Void an invoice, clear its DB state and set its PDF aside.

    The income entry ``invoice paid`` booked for it is undone in one of
    ``ledgers`` as the transaction's last step, and ``booking`` says what was
    done (:func:`istota.money.invoice_payment.undo_payment_booking`).

    With ``output_tree`` (a pinned ``money.invoice_files.OutputTree``) the PDF
    is looked up, renamed and removed only through that tree's descriptors,
    and ``invoice_output_dir`` is not consulted: the web route's path, where
    the tree is task-writable (ISSUE-775). Without it, by path, as the CLI
    always has.

    One transaction voids the row, releases its entries and runs
    :func:`istota.money.db.clear_invoice_state`. A kept PDF is renamed to
    ``…-VOID.pdf`` inside that transaction and renamed back if the commit
    fails, so the stored ``pdf_path`` names the file on disk. With
    ``delete_pdf`` the path is emptied and the file removed after the commit,
    since a deletion cannot be undone. A refusal is a
    :class:`istota.money.work.VoidError` raised before anything changes.
    """
    from istota.money.db import clear_invoice_state
    from istota.money.invoice_files import InvoicePdf
    from istota.money.invoice_payment import undo_payment_booking
    from istota.money.work import get_invoice, void_invoice, write_transaction

    pdf: InvoicePdf | None = None
    renamed_to: InvoicePdf | None = None
    try:
        with invoice_issue_lock(data_dir), write_transaction(data_dir) as conn:
            record = get_invoice(data_dir, invoice_number, conn=conn)
            if record is not None:
                if output_tree is not None:
                    # A series number has no by-name lookup; its row names its PDF.
                    number = None if record.series_key else parse_invoice_number(invoice_number)
                    pdf = output_tree.find(number, record.pdf_path)
                else:
                    found = None
                    if record.pdf_path and Path(record.pdf_path).is_file():
                        found = Path(record.pdf_path)
                    elif invoice_output_dir is not None:
                        found = find_invoice_pdf(invoice_output_dir, invoice_number)
                    if found is not None:
                        pdf = InvoicePdf(found.parent, found.name)
            new_pdf_path: str | None = None
            if pdf is not None:
                new_pdf_path = "" if delete_pdf else str(_void_pdf_path(pdf.path))
            result = void_invoice(
                data_dir, invoice_number, reason=reason, replaced_by=replaced_by,
                force=force, pdf_path=new_pdf_path, conn=conn,
            )
            db_cleanup = clear_invoice_state(conn, invoice_number)
            if pdf is not None and not delete_pdf:
                renamed_to = pdf.rename(_void_pdf_path(pdf.path).name)
            booking = undo_payment_booking(conn, record, ledgers)
    except Exception:
        # The commit failed after the rename: put the file back where the
        # still-open invoice's row says it is.
        if renamed_to is not None and pdf is not None:
            renamed_to.rename(pdf.name)
        raise

    out = {
        "invoice_number": invoice_number,
        "entries_voided": result.released,
        "was_paid": result.was_paid,
        "voided_at": result.voided_at,
        "void_reason": result.reason,
        "replaced_by": result.replaced_by,
        "pdf_path": result.pdf_path,
        "booking": booking,
    }
    if db_cleanup:
        out["db_cleanup"] = db_cleanup
    if delete_pdf:
        deleted = False
        if pdf is not None:
            try:
                pdf.unlink()
                deleted = True
            except OSError as exc:
                logger.error("invoice_void_pdf_delete_failed invoice=%s error=%s", invoice_number, exc)
        out["pdf_deleted"] = deleted
    return out


def record_past_void(
    config: InvoicingConfig,
    data_dir: Path,
    invoice_number: str,
    *,
    invoice_output_dir: Path | None,
    client_key: str,
    issue_date: date,
    total: float,
    voided_on: date,
    entity: str = "",
    reason: str = "",
    replaced_by: tuple[str, ...] | list[str] = (),
    was_paid: bool = False,
    output_tree=None,
) -> dict:
    """Record a number voided before void records existed, as a voided invoice.

    The client and entity are checked against the config, the entity
    resolved as a manual invoice's is. A PDF still on disk under the number
    is renamed ``…-VOID.pdf``, as a live void does, and renamed back if the
    write fails. ``output_tree`` confines the lookup and the rename as it
    does for :func:`void_invoice_with_cleanup`.
    """
    from istota.money.invoice_files import InvoicePdf
    from istota.money.work import record_voided_invoice, write_transaction

    client_config = config.clients.get(client_key)
    if not client_config:
        available = ", ".join(config.clients)
        raise ValueError(f"Client '{client_key}' not found. Available: {available}")
    if entity:
        if entity not in config.companies:
            available = ", ".join(config.companies)
            raise ValueError(f"Entity '{entity}' not found. Available: {available}")
    else:
        entity = resolve_entity(config, client_config=client_config).key
    if not _finite_number(total) or total <= 0:
        raise ValueError("Total must be a positive number")
    if voided_on < issue_date:
        raise ValueError("The void date is before the issue date")

    pdf: InvoicePdf | None = None
    if output_tree is not None:
        number = parse_invoice_number(invoice_number)
        if number is not None:
            pdf = output_tree.find(number)
    elif invoice_output_dir:
        found = find_invoice_pdf(invoice_output_dir, invoice_number)
        if found is not None:
            pdf = InvoicePdf(found.parent, found.name)
    target = _void_pdf_path(pdf.path) if pdf is not None else None
    renamed: InvoicePdf | None = None
    try:
        with write_transaction(data_dir) as conn:
            record = record_voided_invoice(
                data_dir, invoice_number, client=client_key, entity=entity,
                issue_date=issue_date, total=round(total, 2), voided_on=voided_on,
                reason=reason, replaced_by=replaced_by, was_paid=was_paid,
                pdf_path=str(target or ""), conn=conn,
            )
            if pdf is not None:
                renamed = pdf.rename(target.name)
    except Exception:
        if renamed is not None:
            renamed.rename(pdf.name)
        raise
    return {
        "invoice_number": record.number,
        "client": record.client,
        "entity": record.entity,
        "date": record.issue_date.isoformat(),
        "total": record.total,
        "voided_at": record.voided_at,
        "was_paid": record.was_paid,
        "void_reason": record.void_reason,
        "replaced_by": record.replaced_by,
        "pdf_path": record.pdf_path,
    }


def _finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return value == value and value not in (float("inf"), float("-inf"))


MANUAL_LINE_TAX_FIELDS = ("unit", "pkwiu", "ryczalt_rate", "vat_rate")


def _manual_line_tax_fields(line: dict, label: str) -> dict[str, str]:
    """What a manual item states for a Polish invoice: ``unit``, ``pkwiu``, ``ryczalt_rate``
    and ``vat_rate``."""
    fields: dict[str, str] = {}
    for name in MANUAL_LINE_TAX_FIELDS:
        value = line.get(name)
        if value is None or value == "":
            continue
        if not isinstance(value, str):
            raise ValueError(f"A line item's {name} must be text: {label}")
        fields[name] = value.strip()
    unit = fields.get("unit", "")
    if len(unit) > vat.UNIT_MAX_CHARS:
        raise ValueError(f"A line item's unit is at most {vat.UNIT_MAX_CHARS} characters: {label}")
    pkwiu = fields.get("pkwiu", "")
    if pkwiu and not vat.valid_pkwiu(pkwiu):
        raise ValueError(f"Not a PKWiU code (e.g. 62.02.30.0): {pkwiu}")
    rate = fields.get("ryczalt_rate", "")
    if rate and rate not in vat.RYCZALT_RATES:
        raise ValueError(
            f"Not a ryczałt rate: {rate}. One of {', '.join(vat.RYCZALT_RATES)}"
        )
    vat_rate = fields.get("vat_rate", "")
    if vat_rate and vat_rate not in vat.SERVICE_VAT_RATES:
        raise ValueError(
            f"Not a VAT rate: {vat_rate}. One of {', '.join(vat.SERVICE_VAT_RATES)}"
        )
    return {name: value for name, value in fields.items() if value}


def _manual_line(
    line, services: dict[str, ServiceConfig],
) -> tuple[str, float | None, float | None, str, dict[str, str]]:
    """Validate one manual-invoice line: ``(service, qty, amount, description, tax_fields)``.

    ``tax_fields`` is what a manual item states for a Polish invoice's
    snapshot; a service line takes those from its service.
    """
    if not isinstance(line, dict):
        raise ValueError("Each line item must be an object")
    service = line.get("service") or ""
    description = line.get("description") or ""
    if not isinstance(service, str) or not isinstance(description, str):
        raise ValueError("A line item's service and description must be text")
    if service:
        if service not in services:
            available = ", ".join(services)
            raise ValueError(f"Service '{service}' not found. Available: {available}")
        if any(line.get(name) not in (None, "") for name in MANUAL_LINE_TAX_FIELDS):
            raise ValueError(
                f"Service '{service}' sets its own unit, PKWiU, ryczałt rate and VAT rate; "
                "a service line takes them from the service"
            )
        qty = line.get("qty")
        if qty is not None and not _finite_number(qty):
            raise ValueError(f"Invalid qty for service '{service}'")
        return service, (float(qty) if qty is not None else None), None, description, {}
    amount = line.get("amount")
    if not _finite_number(amount):
        raise ValueError(f"A manual item needs a numeric amount: {description or 'no description'}")
    tax_fields = _manual_line_tax_fields(line, description or "no description")
    return "_manual", None, float(amount), description, tax_fields


def create_manual_invoice(
    *,
    config: InvoicingConfig,
    data_dir: Path,
    accounting_path: Path,
    invoice_output_dir: Path,
    client_key: str,
    lines: list[dict],
    entity: str | None = None,
    db_path: Path | None = None,
    config_path: Path | None = None,
    user_root: Path | None = None,
    nbp: bool = True,
) -> dict:
    """Create a one-off invoice from line items, render its PDF and record it.

    Each line is ``{"service", "qty", "description"}`` for a configured service,
    or ``{"description", "amount"}`` for a manual item. Every check runs before
    the PDF is rendered, and a bad line, client or entity is a ``ValueError``.
    The entries and the invoice are written in one transaction after the PDF
    exists; if that fails the PDF is deleted and :class:`InvoiceRecordError`
    is raised. The number is picked and recorded under
    :func:`invoice_issue_lock`, the same lock generation holds.
    """
    client_config = config.clients.get(client_key)
    if not client_config:
        available = ", ".join(config.clients)
        raise ValueError(f"Client '{client_key}' not found. Available: {available}")
    if entity:
        if entity not in config.companies:
            available = ", ".join(config.companies)
            raise ValueError(f"Entity '{entity}' not found. Available: {available}")
        resolved_entity = config.companies[entity]
    else:
        resolved_entity = resolve_entity(config, client_config=client_config)

    if not lines:
        raise ValueError("No line items specified. Use --service/--qty or --item")
    parsed = [_manual_line(line, config.services) for line in lines]

    with invoice_issue_lock(data_dir):
        return _issue_manual_invoice(
            config=config, data_dir=data_dir, accounting_path=accounting_path,
            invoice_output_dir=invoice_output_dir, client_key=client_key,
            client_config=client_config, resolved_entity=resolved_entity,
            entity=entity, parsed=parsed, db_path=db_path, config_path=config_path,
            user_root=user_root, nbp=nbp,
        )


def _issue_manual_invoice(
    *,
    config: InvoicingConfig,
    data_dir: Path,
    accounting_path: Path,
    invoice_output_dir: Path,
    client_key: str,
    client_config: ClientConfig,
    resolved_entity: CompanyConfig,
    entity: str | None,
    parsed: list,
    db_path: Path | None,
    config_path: Path | None,
    user_root: Path | None = None,
    nbp: bool = True,
) -> dict:
    from istota.money.work import _reading, create_invoice, insert_entry, write_transaction

    invoice_date = date.today()
    with _reading(data_dir) as read_conn:
        number_str, series_key, series_seq = allocate_number(
            read_conn, config, resolved_entity, invoice_date, data_dir=data_dir,
        )

    inv_entries = []
    line_tax_fields: dict[str, dict[str, str]] = {}
    for service, qty, amount, description, tax_fields in parsed:
        entry = WorkEntry(
            date=invoice_date, client=client_key.lower(), service=service,
            qty=qty, amount=amount, description=description,
            entity=entity or "", uid=new_txn_id(),
        )
        inv_entries.append(entry)
        if tax_fields:
            line_tax_fields[entry.uid] = tax_fields
    items = build_line_items(
        [e for e in inv_entries if e.service != "_manual"], config.services,
    )
    for e in inv_entries:
        if e.service == "_manual":
            items.append(manual_line_item(e))
    total = round(sum(i.amount for i in items), 2)
    due_date = due_date_for(invoice_date, client_config.terms)
    currency = resolve_currency(resolved_entity, config, client_config)
    # In the order the lines print: service lines, then manual items.
    printed_order = (
        [e for e in inv_entries if e.service != "_manual"]
        + [e for e in inv_entries if e.service == "_manual"]
    )
    tax = tax_snapshot_for(
        config, resolved_entity, client_config, printed_order, invoice_date,
        currency=currency, data_dir=data_dir, line_overrides=line_tax_fields, nbp=nbp,
    )
    inv = Invoice(
        number=number_str, date=invoice_date, due_date=due_date,
        client=client_config, company=resolved_entity,
        items=items, total=total, group_name="", currency=currency, tax=tax,
    )
    total, income_lines = issued_amounts(
        inv_entries, config.services, total, tax, resolved_entity,
    )

    html_text = generate_invoice_html(
        inv, logo_path=_resolve_logo(accounting_path, resolved_entity.logo, user_root),
    )
    pdf_path = (
        invoice_output_dir / str(invoice_date.year)
        / invoice_pdf_filename(number_str, invoice_date)
    )
    published = False
    try:
        _refuse_taken_pdf_name(pdf_path, user_root, number=number_str, data_dir=data_dir)
        generate_invoice_pdf(html_text, pdf_path, root=accounting_path, user_root=user_root)
        published = True
        with write_transaction(data_dir) as conn:
            for new_entry in inv_entries:
                insert_entry(conn, new_entry)
            create_invoice(
                conn, number=number_str, client=client_key.lower(),
                entity=resolved_entity.key or entity or config.default_entity,
                group_name="", issue_date=invoice_date, total=round(total, 2),
                entry_uids=[e.uid for e in inv_entries], pdf_path=str(pdf_path),
                manual=True,
                income_lines=income_lines,
                lines=line_snapshots(inv_entries, config.services),
                currency=inv.currency,
                tax=tax,
                series_key=series_key,
                series_seq=series_seq,
            )
    except Exception as exc:
        # Never leave a PDF behind for an invoice that was not recorded, and
        # never remove one this call did not publish.
        if published:
            _remove_published_pdf(pdf_path, user_root)
        raise InvoiceRecordError(f"could not record {number_str}: {exc}") from exc

    if not series_key:
        persist_next_invoice_number(
            parse_invoice_number(number_str) + 1, db_path=db_path, config_path=config_path,
        )

    result = {
        "invoice_number": number_str,
        "client_key": client_key.lower(),
        "client": client_config.name,
        "total": round(total, 2),
        "currency": currency,
        "due_date": due_date.isoformat() if due_date else str(client_config.terms),
        "file": str(pdf_path),
        "entry_uids": [e.uid for e in inv_entries],
    }
    if tax and vat.exempt_net_pln(tax):
        result["exempt_limit"] = _exempt_limit_view(
            resolved_entity, vat.snapshot_tax_year(tax), data_dir,
        )
    return result


_LISTED_STATUS = {"open": "outstanding", "paid": "paid", "voided": "voided"}


def invoice_summary(record, config: InvoicingConfig | None, entries=()) -> dict:
    """One invoice as ``invoice list`` and ``GET /invoices`` show it.

    ``record`` is an :class:`InvoiceRecord`. The total is the stored snapshot,
    never recomputed from the entries, in ``currency`` (:func:`record_currency`,
    which reads ``entries`` for a legacy row). An open invoice shows as
    ``outstanding``.
    """
    client_config = client_config_for(config, record.client) if config is not None else None
    row = {
        "invoice_number": record.number,
        "client": client_config.name if client_config else record.client,
        "client_key": record.client,
        "date": record.issue_date.isoformat(),
        "total": round(record.total, 2),
        "currency": record_currency(record, config, entries),
        "status": _LISTED_STATUS.get(record.status, record.status),
        "voided_at": record.voided_at,
        "void_reason": record.void_reason,
        "replaced_by": list(record.replaced_by),
    }
    if record.status == "paid" and record.paid_date:
        row["paid_date"] = record.paid_date.isoformat()
    if record.status == "voided":
        row["was_paid"] = record.was_paid
    return row
