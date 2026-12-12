"""Invoice match actions shared by the CLI and web routes.

Invoices and payment matches live in the same money.db, so a review's reads
and writes run on one connection. A review commits its chosen invoice before
marking it paid, so a failed decision write cannot release the same credit to
another invoice.
"""

import logging

from dataclasses import replace
from datetime import date

from istota.money import db, work
from istota.money.core.invoice_matching import OpenInvoice
from istota.money.core.invoicing import resolve_bank_account, resolve_invoice_entity


def validate_payment_detection(company, ledgers, *, previous=None, strict=True):
    """Validate a merged entity and return its canonical detection ledger name.

    A disabled entity may retain its saved pair even after the ledger disappears.
    New selections and every enabled entity must resolve against this user's registry.

    ``strict`` refuses a ledger with any load error, and applies only when the
    pair is a new selection: an edit that keeps the saved pair, and matching
    (which passes False), ask only that the ledger reads and opens the income
    account. A sync appends before matching runs, so its own unrelated error
    would otherwise switch matching off for the run and block every save of
    the entity (ISSUE-1284).
    """
    from click import ClickException
    from istota.money.cli import _ledger_scope_name, resolve_ledger
    from istota.money.core.ledger import list_open_accounts

    enabled = company.payment_detection_enabled
    ledger = company.payment_detection_ledger
    account = company.payment_detection_income_account
    if not isinstance(enabled, bool):
        raise ValueError("invalid payment_detection_enabled — expected a boolean")
    if not isinstance(ledger, str) or not isinstance(account, str):
        raise ValueError("Payment detection ledger and income account must be text")
    if not enabled and previous is not None and (
        ledger == previous.payment_detection_ledger
        and account == previous.payment_detection_income_account
    ):
        return ledger
    if enabled and (not ledger or not account):
        raise ValueError("Payment detection requires a ledger and income account")
    if not ledger:
        if account:
            raise ValueError("Payment detection income account requires a ledger")
        return ""
    try:
        ledger_path = resolve_ledger(ledger, ledgers)
    except ClickException as exc:
        raise ValueError(f"Payment detection ledger not found: {ledger}") from exc
    if previous is not None and (
        ledger == previous.payment_detection_ledger
        and account == previous.payment_detection_income_account
    ):
        strict = False
    if account:
        if not account.startswith("Income:"):
            raise ValueError("Payment detection account must be a declared Income:* account")
        try:
            if strict:
                accounts = list_open_accounts(ledger_path, strict=True)
            else:
                accounts = list_open_accounts(ledger_path, require_readable=True)
        except OSError as exc:
            raise ValueError("Could not read payment detection ledger") from exc
        except ValueError as exc:
            if strict:
                raise
            raise ValueError("Could not read payment detection ledger") from exc
        if account not in accounts:
            raise ValueError(f"Payment detection income account not declared in ledger: {account}")
    return _ledger_scope_name(ledger, ledgers)


def open_invoice(config, number, entries, *, total, entity, automatic=False, ledgers=(),
                 detection_cache=None, skipped=None):
    """Build a matchable invoice from a live work snapshot.

    ``total`` and ``entity`` are the invoice's stored total and entity, what it
    billed and who it was issued by; the entries only decide whether it is
    still open and eligible. An empty stored entity resolves from the first
    entry (ISSUE-1056). A ``_manual`` line is billable (ISSUE-1221); a line
    whose service has left the config is not, and keeps the invoice out.

    ``skipped``, when given, collects ``{entity: reason}`` for every entity whose
    invoices were left out of matching for a reason the user can fix.
    """
    if not entries or any(e.paid_date is not None for e in entries):
        return None
    if any(e.service != "_manual" and e.service not in config.services for e in entries):
        return None
    issued_under = entity
    entity = resolve_invoice_entity(config, issued_under, entries)
    if entity is None:
        logging.getLogger(__name__).warning(
            "invoice %s was issued under entity %r, which is no longer configured; "
            "not matchable", number, issued_under,
        )
        if skipped is not None:
            skipped.setdefault(issued_under, "entity is no longer configured")
        return None
    ledger = entity.payment_detection_ledger
    if automatic:
        if not entity.payment_detection_enabled:
            return None
        if detection_cache is None:
            detection_cache = {}
        identity = id(entity)
        if identity not in detection_cache:
            try:
                detection_cache[identity] = (
                    validate_payment_detection(entity, ledgers, strict=False), "",
                )
            except ValueError as exc:
                logging.getLogger(__name__).warning(
                    "auto-match: skipping entity %s: %s", entity.name, exc,
                )
                detection_cache[identity] = (None, str(exc))
        ledger, reason = detection_cache[identity]
        if ledger is None:
            if skipped is not None:
                skipped.setdefault(entity.key or entity.name, reason)
            return None
    return OpenInvoice(
        number=number, client=entries[0].client,
        date=work.invoice_issue_date(entries),
        total=total,
        bank_account=resolve_bank_account(entity, config),
        ledger=ledger, income_account=entity.payment_detection_income_account,
    )


def open_invoices(config, data_dir, *, automatic=False, ledgers=(), detection_cache=None,
                  skipped=None):
    invoices = []
    if detection_cache is None:
        detection_cache = {}
    for record in work.list_invoices(data_dir, include_voided=False):
        invoice = open_invoice(
            config, record.number, work.get_entries_for_invoice(data_dir, record.number),
            total=record.total, entity=record.entity, automatic=automatic, ledgers=ledgers,
            detection_cache=detection_cache, skipped=skipped,
        )
        if invoice is not None:
            invoices.append(invoice)
    return invoices


def list_reviews(conn, config, data_dir, *, show_all=False):
    rows = db.list_payment_matches(conn, status=None if show_all else "review")
    live = {invoice.number: invoice for invoice in open_invoices(config, data_dir)}
    for row in rows:
        row["candidate_details"] = [
            {"invoice_number": number, "client": live[number].client,
             "total": live[number].total}
            for number in row["candidates"] if number in live
            and (not row["invoice_number"] or number == row["invoice_number"])
        ]
    return rows


def settle_payment_review(db_path, data_dir, config, ledger_txn_id, invoice_number):
    with db.get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = next((r for r in db.list_payment_matches(conn, status="review")
                    if r["ledger_txn_id"] == ledger_txn_id), None)
        if row is None:
            raise ValueError("Payment review not found or already decided")
        if invoice_number not in row["candidates"]:
            raise ValueError("Invoice is not a candidate for this credit")
        if row["invoice_number"] and row["invoice_number"] != invoice_number:
            raise ValueError("Payment review already chose another invoice; retry that invoice")

        record = work.get_invoice(data_dir, invoice_number, conn=conn)
        if record is None:
            raise ValueError("Invoice is no longer wholly unpaid and eligible; review remains open")
        stored_total = record.total
        stored_entity = record.entity

        if not row["invoice_number"]:
            live = open_invoice(config, invoice_number,
                                work.get_entries_for_invoice(data_dir, invoice_number, conn=conn),
                                total=stored_total, entity=stored_entity)
            if live is None or not row["account"] or live.bank_account != row["account"]:
                raise ValueError("Invoice is no longer wholly unpaid and eligible; review remains open")
            if not db.claim_review(conn, ledger_txn_id, invoice_number):
                raise ValueError("Could not reserve payment review")
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            current = next((r for r in db.list_payment_matches(conn, status="review")
                            if r["ledger_txn_id"] == ledger_txn_id), None)
            if current is None or current["invoice_number"] != invoice_number:
                raise ValueError("Payment review not found or already decided")

        already_paid = 0
        paid_date = date.fromisoformat(row["txn_date"])

        def validate(entries):
            nonlocal already_paid
            # Only this durably chosen invoice can reconcile a completed work write.
            if entries and all(e.paid_date == paid_date for e in entries):
                live = open_invoice(config, invoice_number,
                                    [replace(e, paid_date=None) for e in entries],
                                    total=stored_total, entity=stored_entity)
                if live is not None and row["account"] and live.bank_account == row["account"]:
                    already_paid = len(entries)
                return False
            live = open_invoice(config, invoice_number, entries, total=stored_total,
                                entity=stored_entity)
            return live is not None and bool(row["account"]) and live.bank_account == row["account"]

        count = work.mark_paid(
            data_dir, invoice_number, row["txn_date"], validate=validate, conn=conn,
        ) or already_paid
        if not count:
            raise ValueError("Invoice is no longer wholly unpaid and eligible; review remains open")
        if not db.settle_review(conn, ledger_txn_id, invoice_number):
            raise ValueError("Could not close payment review after stamping the invoice; retry this invoice")
    return {"status": "ok", "ledger_txn_id": ledger_txn_id,
            "invoice_number": invoice_number, "entries_paid": count}


def dismiss_payment_review(db_path, ledger_txn_id):
    with db.get_db(db_path) as conn:
        if not db.dismiss_review(conn, ledger_txn_id):
            raise ValueError("Payment review not found or already decided")
    return {"status": "ok", "ledger_txn_id": ledger_txn_id}


def revert_invoice_payment(conn, data_dir, invoice_number):
    """Reopen an invoice and its match history in one transaction."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        count = work.mark_unpaid(data_dir, invoice_number, conn=conn)
        db.revert_settled(conn, invoice_number)
    return count
