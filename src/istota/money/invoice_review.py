"""Invoice match actions shared by the CLI and web routes.

Invoices and payment matches live in the same money.db, so a review's reads
and writes run on one connection. A review commits its chosen invoice before
marking it paid, so a failed decision write cannot release the same credit to
another invoice.

Matching reads credits from the detection ledger itself, not only the rows a
sync just imported (ISSUE-1285), so a payment booked before its invoice
existed, or in a run where matching was skipped, is still found. A credit the
user has decided on (settled, dismissed, reverted, in review) is never taken
again automatically; a manual link may take any credit that paid nothing.
"""

import logging

from dataclasses import dataclass, field, replace
from datetime import date, timedelta

from istota.money import db, work
from istota.money.core.invoice_matching import OpenInvoice
from istota.money.core.invoicing import (
    format_money, invoice_currency, resolve_bank_account, resolve_invoice_entity,
)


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


def turns_detection_on(company, previous) -> bool:
    """Whether saving ``company`` over ``previous`` starts detection on a pair:
    switched on, or a new ledger or income account while on. Matching runs
    then, so credits already in the ledger are not left waiting for a sync."""
    if not company.payment_detection_enabled:
        return False
    return previous is None or not previous.payment_detection_enabled or (
        company.payment_detection_ledger != previous.payment_detection_ledger
        or company.payment_detection_income_account != previous.payment_detection_income_account
    )


def open_invoice(config, number, entries, *, total, entity, currency, automatic=False,
                 ledgers=(), detection_cache=None, skipped=None, charges_vat=False):
    """Build a matchable invoice from a live work snapshot.

    ``total``, ``entity`` and ``currency`` are the invoice's stored total,
    entity and currency, what it billed, who it was issued by and in what
    (``''`` on a row from before the currency was stored, which takes the
    entity's); the entries only decide whether it is still open and eligible. An empty stored entity resolves from the first
    entry (ISSUE-1056). A ``_manual`` line is billable (ISSUE-1221); a line
    whose service has left the config is not, and keeps the invoice out.

    ``skipped``, when given, collects ``{entity: reason}`` for every entity whose
    invoices were left out of matching for a reason the user can fix.
    ``charges_vat`` is the row's (``InvoiceRecord.charges_vat``), which keeps
    the invoice out of automatic settlement.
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
        currency=invoice_currency(currency, entity, config),
        charges_vat=charges_vat,
    )


def open_invoices(config, data_dir, *, automatic=False, ledgers=(), detection_cache=None,
                  skipped=None):
    invoices = []
    if detection_cache is None:
        detection_cache = {}
    for record in work.list_invoices(data_dir, include_voided=False):
        invoice = open_invoice(
            config, record.number, work.get_entries_for_invoice(data_dir, record.number),
            total=record.total, entity=record.entity, currency=record.currency,
            automatic=automatic, ledgers=ledgers,
            detection_cache=detection_cache, skipped=skipped,
            # A paid invoice is never matched, so its snapshot is not parsed.
            charges_vat=record.status == "open" and record.charges_vat,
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
             "total": live[number].total, "currency": live[number].currency}
            for number in row["candidates"] if number in live
            and (not row["invoice_number"] or number == row["invoice_number"])
        ]
        # The credit's currency is not stored; a candidate is only ever one in it.
        details = row["candidate_details"]
        row["currency"] = details[0]["currency"] if details else None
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
        stored_currency = record.currency

        if not row["invoice_number"]:
            live = open_invoice(config, invoice_number,
                                work.get_entries_for_invoice(data_dir, invoice_number, conn=conn),
                                total=stored_total, entity=stored_entity,
                                currency=stored_currency)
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
                                    total=stored_total, entity=stored_entity,
                                    currency=stored_currency)
                if live is not None and row["account"] and live.bank_account == row["account"]:
                    already_paid = len(entries)
                return False
            live = open_invoice(config, invoice_number, entries, total=stored_total,
                                entity=stored_entity, currency=stored_currency)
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


@dataclass
class Credit:
    """A credit into a bank account, as the ledger or a sync booked it."""
    ledger_txn_id: str
    date: date
    amount: float
    payee: str = ""
    account: str = ""
    ledger: str = ""
    income_account: str = ""
    monarch_id: str = ""
    profile: str = ""
    currency: str = "USD"

    def summary(self) -> dict:
        return {"ledger_txn_id": self.ledger_txn_id, "date": self.date.isoformat(),
                "amount": round(self.amount, 2), "currency": self.currency,
                "payee": self.payee, "account": self.account, "ledger": self.ledger}


def ledger_credits(ledger_path, ledger_name, accounts) -> list[Credit]:
    """Every entry with an ``id:`` that puts money into one of ``accounts``.

    A credit has exactly one positive posting to one of the accounts and at
    least one ``Income:*`` posting: the sync books the income with the
    deposit, which is why settling posts nothing. Partial payments and one
    credit split across several invoices are not modelled here.
    """
    from beancount.core.data import Transaction

    from istota.money.core.bean_guard import load_ledger

    entries, _errors, _options = load_ledger(ledger_path)
    credits = []
    for entry in entries:
        if not isinstance(entry, Transaction):
            continue
        ident = entry.meta.get("id") if entry.meta else None
        if not isinstance(ident, str) or not ident:
            continue
        deposits = [
            posting for posting in entry.postings
            if posting.account in accounts and posting.units is not None
            and posting.units.number is not None and posting.units.number > 0
        ]
        income = [posting.account for posting in entry.postings
                  if posting.account.startswith("Income:")]
        if len(deposits) != 1 or not income:
            continue
        monarch_id = entry.meta.get("monarch-id")
        credits.append(Credit(
            ledger_txn_id=ident, date=entry.date, amount=float(deposits[0].units.number),
            payee=entry.payee or entry.narration or "", account=deposits[0].account,
            ledger=ledger_name, income_account=income[0],
            monarch_id=monarch_id if isinstance(monarch_id, str) else "",
            currency=deposits[0].units.currency,
        ))
    return credits


@dataclass
class MatchRun:
    """One matching pass: each credit with its verdict, and what was skipped."""
    verdicts: list = field(default_factory=list)
    open_invoices: list = field(default_factory=list)
    skipped: dict = field(default_factory=dict)


# A hand-marked invoice can be stamped paid before its money arrives.
HAND_PAID_GRACE = timedelta(days=7)


def _claimed_by_hand(config, data_dir, credits, settled_numbers) -> dict[str, str]:
    """Credits taken as the payment of an invoice marked paid by hand.

    ``invoice paid`` and Mark paid record no match row, so the credit that paid
    such an invoice looks unmatched, and a fixed monthly amount would then
    settle the next month's invoice. Each hand-paid invoice, oldest paid date
    first, claims one credit to its bank account for its total in its own
    currency, dated between
    its issue date and a week after its paid date: the latest on or before the
    paid date, else the earliest after. Mark paid stamps today by default, so
    the dates rarely agree exactly. Returns ``{ledger_txn_id: invoice_number}``.
    """
    from istota.money.core.invoice_matching import _cents

    if not credits:
        return {}
    pool: dict[tuple[str, str, int], list[Credit]] = {}
    for credit in credits:
        pool.setdefault((credit.account, credit.currency, _cents(credit.amount)), []).append(credit)
    earliest = min(credit.date for credit in credits)
    hand_paid = []
    for record in work.list_invoices(data_dir, include_voided=False):
        if (record.status != "paid" or record.paid_date is None
                or record.number in settled_numbers
                or record.paid_date + HAND_PAID_GRACE < earliest):
            continue
        entries = work.get_entries_for_invoice(data_dir, record.number)
        entity = resolve_invoice_entity(config, record.entity, entries)
        if entity is None:
            continue
        hand_paid.append((record.paid_date, record.number, record.issue_date,
                          resolve_bank_account(entity, config),
                          invoice_currency(record.currency, entity, config),
                          _cents(record.total)))
    claimed: dict[str, str] = {}
    for paid_date, number, issued, bank, currency, cents in sorted(hand_paid):
        fits = [credit for credit in pool.get((bank, currency, cents), [])
                if credit.ledger_txn_id not in claimed
                and (issued is None or credit.date >= issued)
                and credit.date <= paid_date + HAND_PAID_GRACE]
        if not fits:
            continue
        before = [credit for credit in fits if credit.date <= paid_date]
        chosen = (max(before, key=lambda c: c.date) if before
                  else min(fits, key=lambda c: c.date))
        claimed[chosen.ledger_txn_id] = number
    return claimed


def match_payments(config, data_dir, db_path, ledgers, *, tolerance=0.0, imported=(),
                   publish=None) -> MatchRun:
    """Settle the open invoices that one credit each pays, from the ledger.

    ``imported`` are the credits a sync just booked. Every other credit in a
    detection ledger with no match row, into an invoicing bank account and
    dated on or after that account's earliest open invoice, is matched in the
    same pass, so contention between the two is visible. Exactly one fitting
    invoice settles with no ledger posting; anything ambiguous goes to
    review. ``publish(credit, match, client)`` is called for every settlement
    and review.
    """
    from istota.money.cli import resolve_ledger
    from istota.money.core.invoice_matching import Payment, match_payments_to_invoices

    log = logging.getLogger(__name__)
    run = MatchRun()
    detection_cache: dict = {}
    invoices = open_invoices(config, data_dir, automatic=True, ledgers=ledgers,
                             detection_cache=detection_cache, skipped=run.skipped)
    run.open_invoices = invoices
    if not invoices:
        return run
    if db_path is None:
        raise ValueError("No money database configured for invoice matching")
    db.init_db(db_path)
    with db.get_db(db_path) as conn:
        rows = db.list_payment_matches(conn)
    decided = {row["ledger_txn_id"] for row in rows}
    settled_numbers = {row["invoice_number"] for row in rows if row["status"] == "settled"}

    earliest: dict[tuple[str, str], date] = {}
    for invoice in invoices:
        if invoice.bank_account:
            key = (invoice.ledger, invoice.bank_account)
            earliest[key] = min(earliest.get(key, invoice.date), invoice.date)

    imported = list(imported)
    imported_ids = {credit.ledger_txn_id for credit in imported}
    backfill = []
    for ledger_name in sorted({ledger for ledger, _ in earliest}):
        accounts = {account for ledger, account in earliest if ledger == ledger_name}
        try:
            found = ledger_credits(resolve_ledger(ledger_name, ledgers), ledger_name, accounts)
        except Exception as exc:  # noqa: BLE001
            log.warning("auto-match: could not read credits from ledger %s: %s",
                        ledger_name, type(exc).__name__)
            continue
        backfill.extend(
            credit for credit in found
            if credit.ledger_txn_id not in imported_ids and credit.ledger_txn_id not in decided
            and credit.date >= earliest[(ledger_name, credit.account)]
        )
    backfill.sort(key=lambda credit: (credit.date, credit.ledger_txn_id))
    # Only an earlier credit is claimed: one this run imported is matched as
    # the sync always has, beside an equal invoice paid by hand that day.
    claimed = _claimed_by_hand(config, data_dir, backfill, settled_numbers)
    credits = imported + [credit for credit in backfill if credit.ledger_txn_id not in claimed]

    payments = [Payment(
        date=credit.date, amount=credit.amount, payee=credit.payee, account=credit.account,
        ledger=credit.ledger, income_account=credit.income_account,
        backfill=credit.ledger_txn_id not in imported_ids, currency=credit.currency,
    ) for credit in credits]
    matches = match_payments_to_invoices(payments, invoices, tolerance)
    original = {invoice.number: invoice for invoice in invoices}
    # An invoice row's entity and currency are written once, at issue, and
    # never change.
    issued = {record.number: record
              for record in work.list_invoices(data_dir, include_voided=False)}
    for credit, match in zip(credits, matches):
        run.verdicts.append((credit, match))
        if match.status == "no_match":
            continue
        if not credit.ledger_txn_id:
            raise ValueError("Credit has no ledger transaction id")
        with db.get_db(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(
                "SELECT 1 FROM invoice_payment_matches WHERE ledger_txn_id = ?",
                (credit.ledger_txn_id,),
            ).fetchone():
                match.status = "no_match"
                continue
            if match.status == "matched" and match.invoice_number:
                number = match.invoice_number
                try:
                    stamped = work.mark_paid(
                        data_dir, number, match.payment.date,
                        validate=lambda entries: open_invoice(
                            config, number, entries, total=original[number].total,
                            entity=issued[number].entity if number in issued else "",
                            currency=issued[number].currency if number in issued else "",
                            automatic=True,
                            ledgers=ledgers, detection_cache=detection_cache,
                            charges_vat=original[number].charges_vat,
                        ) == original[number],
                        conn=conn,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.warning("auto-match: could not mark %s paid: %s", number, exc)
                    stamped = 0
                    match.note = f"could not record payment: {exc}"
                if not stamped:
                    match.status = "review"
                    match.note = match.note or "already settled or voided by something else mid-sync"
                    match.invoice_number = None
            db.record_payment_match(
                conn, ledger_txn_id=credit.ledger_txn_id, monarch_id=credit.monarch_id,
                profile=credit.profile, txn_date=credit.date.isoformat(), amount=credit.amount,
                payee=credit.payee, account=credit.account, ledger=credit.ledger,
                income_account=credit.income_account,
                status="settled" if match.status == "matched" else "review",
                invoice_number=match.invoice_number, candidates=match.candidates,
                reason=match.note, decided_by="auto" if match.status == "matched" else "",
            )
        if publish is not None:
            client = original[match.invoice_number].client if match.invoice_number else ""
            publish(credit, match, client)
    return run


def notice_publisher(framework_config, framework_db_path, user_id, *, deliver_reviews=False):
    """A ``publish`` for :func:`match_payments` that writes the bell row."""
    def publish(credit, match, client):
        from istota.notifications.resolvers import invoice_match

        invoice_match.publish(
            framework_config, framework_db_path, user_id,
            {"ledger_txn_id": credit.ledger_txn_id, "monarch_id": credit.monarch_id,
             "status": "settled" if match.status == "matched" else "review",
             "txn_date": credit.date.isoformat(), "amount": credit.amount,
             "currency": credit.currency,
             "payee": credit.payee, "invoice_number": match.invoice_number,
             "candidates": match.candidates},
            client=client, deliver_reviews=deliver_reviews,
        )
    return publish


def match_open_invoices(config, data_dir, db_path, ledgers, *, tolerance=0.0,
                        publish=None) -> dict:
    """Run matching outside a sync: after an invoice is issued, or detection is
    switched on. Best-effort, as the sync's is, since the change that triggered
    it has already happened. Returns the summary, empty when nothing happened.
    """
    from istota.money.core.invoice_matching import summarize_matches

    try:
        run = match_payments(config, data_dir, db_path, ledgers, tolerance=tolerance,
                             publish=publish)
    except Exception as exc:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "auto-match: skipped after a change: %s", exc, exc_info=True,
        )
        return {}
    return summarize_matches([match for _, match in run.verdicts], run.open_invoices)


def _link_ledger(config, record, entries, ledgers):
    """The ledger a manual link looks in: the entity's detection ledger, or the
    first ledger when the entity has none."""
    from click import ClickException

    from istota.money.cli import _ledger_scope_name, resolve_ledger

    entity = resolve_invoice_entity(config, record.entity, entries)
    if entity is None:
        raise ValueError(
            f"Invoice {record.number} was issued under an entity that is no longer configured"
        )
    name = entity.payment_detection_ledger or (ledgers[0]["name"] if ledgers else "")
    if not name:
        raise ValueError("No ledger is configured")
    try:
        path = resolve_ledger(name, ledgers)
    except ClickException as exc:
        raise ValueError(f"Ledger not found: {name}") from exc
    return _ledger_scope_name(name, ledgers), path


def _open_for_link(config, data_dir, invoice_number):
    record = work.get_invoice(data_dir, invoice_number)
    if record is None:
        raise LookupError(f"Invoice {invoice_number} not found")
    entries = work.get_entries_for_invoice(data_dir, invoice_number)
    invoice = open_invoice(config, invoice_number, entries, total=record.total,
                           entity=record.entity, currency=record.currency)
    if record.status != "open" or invoice is None:
        raise ValueError(f"Invoice {invoice_number} is not open, so no payment can be linked to it")
    if not invoice.bank_account:
        raise ValueError(f"Invoice {invoice_number}'s entity has no bank account")
    return record, entries, invoice


def _match_rows_by_credit(db_path):
    with db.get_db(db_path) as conn:
        return {row["ledger_txn_id"]: row for row in db.list_payment_matches(conn)}


def payment_candidates(config, data_dir, db_path, ledgers, invoice_number, *, tolerance=0.0,
                       limit=50) -> dict:
    """Credits that could pay an open invoice, nearest its total first.

    Credits that paid nothing, into the entity's bank account in the
    invoice's currency, on or after the issue date. ``fits`` says whether the amount is within ``tolerance``
    of the total; a manual link refuses one that is not.
    """
    from istota.money.core.invoice_matching import _cents

    record, entries, invoice = _open_for_link(config, data_dir, invoice_number)
    ledger_name, path = _link_ledger(config, record, entries, ledgers)
    rows = _match_rows_by_credit(db_path)
    slack = _cents(tolerance)
    unpaid = [credit for credit in ledger_credits(path, ledger_name, {invoice.bank_account})
              if credit.date >= invoice.date and credit.currency == invoice.currency
              and not (rows.get(credit.ledger_txn_id) or {}).get("status") == "settled"]
    settled_numbers = {row["invoice_number"] for row in rows.values() if row["status"] == "settled"}
    claimed = _claimed_by_hand(config, data_dir, unpaid, settled_numbers)
    candidates = []
    for credit in unpaid:
        row = rows.get(credit.ledger_txn_id)
        diff = abs(_cents(credit.amount) - _cents(invoice.total))
        candidates.append((credit.ledger_txn_id in claimed, diff, credit.date, {
            **credit.summary(), "fits": diff <= slack,
            "in_review": bool(row and row["status"] == "review"),
            "may_have_paid": claimed.get(credit.ledger_txn_id),
        }))
    candidates.sort(key=lambda item: item[:3])
    return {"status": "ok", "invoice_number": invoice_number, "total": invoice.total,
            "currency": invoice.currency, "bank_account": invoice.bank_account, "ledger": ledger_name,
            "candidates": [item[3] for item in candidates[:limit]]}


def link_payment(db_path, data_dir, config, ledgers, invoice_number, ledger_txn_id, *,
                 tolerance=0.0) -> dict:
    """Mark an invoice paid by a credit the user chose, with a match row.

    The same path a review's settle takes, so nothing is posted to the
    ledger: the credit's income is already booked. Refuses a credit that
    already paid an invoice, one outside the invoice's bank account or before
    its issue date, one in another currency, and one whose amount is not the
    total.
    """
    from istota.money.core.invoice_matching import _cents

    record, entries, invoice = _open_for_link(config, data_dir, invoice_number)
    ledger_name, path = _link_ledger(config, record, entries, ledgers)
    credit = next((c for c in ledger_credits(path, ledger_name, {invoice.bank_account})
                   if c.ledger_txn_id == ledger_txn_id), None)
    if credit is None:
        raise ValueError(
            f"Transaction {ledger_txn_id} is not a credit into {invoice.bank_account} "
            f"in the {ledger_name} ledger"
        )
    if credit.date < invoice.date:
        raise ValueError(
            f"The credit on {credit.date} predates {invoice_number}, issued {invoice.date}"
        )
    if credit.currency != invoice.currency:
        raise ValueError(
            f"The credit is in {credit.currency} and {invoice_number} is in {invoice.currency}"
        )
    row = _match_rows_by_credit(db_path).get(ledger_txn_id)
    if row and row["status"] == "settled":
        raise ValueError(f"This credit already paid {row['invoice_number']}")
    if abs(_cents(credit.amount) - _cents(invoice.total)) > _cents(tolerance):
        raise ValueError(
            f"The credit is {format_money(credit.amount, credit.currency)} and {invoice_number} "
            f"is {format_money(invoice.total, invoice.currency)}. "
            "Partial payments, and one credit paying several invoices, are not supported."
        )
    with db.get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not db.claim_for_link(
            conn, ledger_txn_id=credit.ledger_txn_id, invoice_number=invoice_number,
            txn_date=credit.date.isoformat(), amount=credit.amount, payee=credit.payee,
            account=credit.account, ledger=credit.ledger, income_account=credit.income_account,
            monarch_id=credit.monarch_id,
        ):
            raise ValueError("This credit is already being settled against another invoice")
    try:
        return settle_payment_review(db_path, data_dir, config, ledger_txn_id, invoice_number)
    except ValueError:
        # Nothing stamped: put the credit back, or it would sit as a review
        # bound to an invoice no longer open, hidden from every list. A stamp
        # without its settle keeps the claim so a retry finishes it.
        current = work.get_invoice(data_dir, invoice_number)
        if current is None or current.status != "paid":
            with db.get_db(db_path) as conn:
                db.release_link_claim(conn, ledger_txn_id, invoice_number, row)
        raise


def invoice_candidates(config, data_dir, db_path, ledgers, ledger, ledger_txn_id, *,
                       tolerance=0.0) -> dict:
    """Open invoices a credit on the transactions page could pay.

    Invoices whose entity's bank account the credit landed in, in the
    credit's currency, whose link ledger is the credit's, issued on or before
    it, nearest its amount first.
    """
    from click import ClickException

    from istota.money.cli import _ledger_scope_name, resolve_ledger
    from istota.money.core.invoice_matching import _cents

    try:
        path = resolve_ledger(ledger, ledgers)
    except ClickException as exc:
        raise LookupError(f"Ledger not found: {ledger}") from exc
    ledger_name = _ledger_scope_name(ledger, ledgers)
    entities = list(config.companies.values()) or [config.company]
    accounts = {resolve_bank_account(entity, config) for entity in entities} - {""}
    credit = next((c for c in ledger_credits(path, ledger_name, accounts)
                   if c.ledger_txn_id == ledger_txn_id), None)
    if credit is None:
        raise LookupError("Not a credit into an invoicing bank account")
    row = _match_rows_by_credit(db_path).get(ledger_txn_id)
    result = {"status": "ok", "credit": credit.summary(), "paid_invoice": None, "invoices": []}
    if row and row["status"] == "settled":
        result["paid_invoice"] = row["invoice_number"]
        return result
    slack = _cents(tolerance)
    found = []
    for record in work.list_invoices(data_dir, include_voided=False):
        if record.status != "open":
            continue
        entries = work.get_entries_for_invoice(data_dir, record.number)
        invoice = open_invoice(config, record.number, entries, total=record.total,
                               entity=record.entity, currency=record.currency)
        if invoice is None or invoice.bank_account != credit.account or invoice.date > credit.date:
            continue
        if invoice.currency != credit.currency:
            continue
        try:
            if _link_ledger(config, record, entries, ledgers)[0] != ledger_name:
                continue
        except ValueError:
            continue
        diff = abs(_cents(credit.amount) - _cents(invoice.total))
        found.append((diff, invoice.date, {
            "invoice_number": invoice.number, "client": invoice.client,
            "date": invoice.date.isoformat(), "total": invoice.total,
            "currency": invoice.currency, "fits": diff <= slack,
        }))
    found.sort(key=lambda item: (item[0], item[1]))
    result["invoices"] = [item[2] for item in found]
    return result


def payments_by_invoice(rows) -> dict[str, dict]:
    """The settled match of each invoice, the credit that paid it, from rows
    already read with ``db.list_payment_matches``."""
    return {
        row["invoice_number"]: {
            "ledger_txn_id": row["ledger_txn_id"], "date": row["txn_date"],
            "payee": row["payee"], "amount": row["amount"], "account": row["account"],
            "ledger": row["ledger"], "decided_by": row["decided_by"],
        }
        for row in rows
        if row["status"] == "settled" and row["invoice_number"]
    }
