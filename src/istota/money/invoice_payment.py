"""The income entry ``invoice paid`` books: remembering it, finding it, undoing it.

``invoice paid`` stores the entry it wrote on the invoice's row
(``invoices.payment_booking``: its ``id:``, ledger, text and the day it was
booked). ``invoice unpaid``, the web's Mark pending and ``invoice void`` then
remove exactly that entry, and ``invoice paid`` links to it rather than book
the income twice while it stands (ISSUE-1396).

Only an entry known to be ours is ever removed: the remembered one while it
still reads as it was booked, or, for an invoice paid before bookings were
remembered, the one entry whose text is what ``invoice paid`` writes for this
invoice. Anything else is left in place and named in the answer. The way of
undoing is the store's own: the entry is removed through
``edit.remove_entry``, one checked write that restores the file on failure.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from istota.money import db, work
from istota.money.core.edit import entry_text, remove_entry, same_words
from istota.money.core.invoicing import create_income_posting, format_money, invoice_issue_lock
from istota.money.core.models import InvoiceRecord


class EarlierBooking(ValueError):
    """Posting a payment was refused: the ledger may already hold its income."""

    def __init__(self, message: str, bookings: list[dict]):
        super().__init__(message)
        self.bookings = bookings


@dataclass
class Booked:
    """A ledger entry that moves an income account and names the invoice."""

    id: str
    ledger: str
    path: Path
    date: date
    amount: float
    currency: str
    narration: str
    text: str
    income: bool  # False for an entry that takes income back, a reversal
    ours: bool    # reads exactly as `invoice paid` writes this invoice's entry

    def summary(self) -> dict:
        return {
            "id": self.id, "ledger": self.ledger, "date": self.date.isoformat(),
            "amount": self.amount, "currency": self.currency, "narration": self.narration,
        }

    def __str__(self) -> str:
        ident = f", id {self.id}" if self.id else ""
        return (f"{self.narration!r} of {format_money(self.amount, self.currency)} on "
                f"{self.date} in the {self.ledger} ledger{ident}")


# =============================================================================
# What an invoice remembers
# =============================================================================


def remembered(conn, number: str) -> dict | None:
    row = conn.execute(
        "SELECT payment_booking FROM invoices WHERE number = ?", (number,),
    ).fetchone()
    return (json.loads(row[0] or "{}") if row is not None else {}) or None


def remember(conn, number: str, booking: dict | None) -> None:
    conn.execute(
        "UPDATE invoices SET payment_booking = ? WHERE number = ?",
        (json.dumps(booking or {}, ensure_ascii=False), number),
    )


def remembered_bookings(conn) -> dict[str, str]:
    """``{entry id: invoice number}`` for every booking an invoice remembers."""
    return {
        json.loads(text)["id"]: number
        for number, text in conn.execute(
            "SELECT number, payment_booking FROM invoices WHERE payment_booking != '{}'",
        )
    }


def new_booking(txn_id: str, ledger: str, text: str, *, booked_on: date | None = None) -> dict:
    return {"id": txn_id, "ledger": ledger, "text": text,
            "booked_on": booked_on.isoformat() if booked_on else ""}


# =============================================================================
# What the ledgers hold
# =============================================================================


def _names_invoice(entry, record: InvoiceRecord) -> bool:
    number = record.number
    if entry.narration == f"Payment for {number}":
        return True
    # A short or bare number ("7") is in too many narrations to mean the invoice.
    if len(number) < 5:
        return False
    token = re.compile(rf"(?<![\w/-]){re.escape(number)}(?![\w/-])", re.IGNORECASE)
    if not token.search(f"{entry.payee or ''}\n{entry.narration or ''}"):
        return False
    # "1/2026" is also how a month is written, so there the amount has to fit too.
    return any(c.isalpha() for c in number) or _moved(entry) == round(abs(record.total), 2)


def _moved(entry) -> float:
    """What an entry moves: the sum of its positive legs."""
    return round(float(sum(
        max(leg.units.number, 0) for leg in entry.postings
        if leg.units is not None and leg.units.number is not None
    )), 2)


def _reads_as_ours(entry, text: str, record: InvoiceRecord) -> bool:
    """Whether an entry is, word for word, what ``invoice paid`` books for ``record``."""
    ident = entry.meta.get("id")
    legs = entry.postings
    if not isinstance(ident, str) or len(legs) < 2 or not entry.payee:
        return False
    if any(leg.units is None or leg.units.number is None for leg in legs):
        return False
    bank = legs[0]
    lines = {leg.account: float(-leg.units.number) for leg in legs[1:]}
    if round(float(bank.units.number), 2) != round(record.total, 2):
        return False
    if record.currency and bank.units.currency != record.currency:
        return False
    if record.income_lines and lines != {
        account: round(amount, 2) for account, amount in record.income_lines.items()
    }:
        return False
    return same_words(text, create_income_posting(
        invoice_number=record.number, client_name=entry.payee, income_lines=lines,
        payment_date=entry.date, bank_account=bank.account,
        currency=bank.units.currency, txn_id=ident,
    ))


def find_bookings(
    ledgers, record: InvoiceRecord, booking: dict | None,
) -> tuple[list[Booked], list[str]]:
    """The entries that book, or take back, this invoice's income, and the
    ledgers that could not be read.

    An entry counts when it carries the remembered id, or names the invoice
    and posts to an income account or one the invoice books to. A remembered
    entry that is not found makes its ledger unread when that ledger is not
    there, or has an error that costs the parser entries.
    """
    from beancount.core.data import Transaction

    from istota.money.core.bean_guard import is_refusal, load_ledger

    wanted = (booking or {}).get("id")
    found: list[Booked] = []
    unread: list[str] = []
    remembered_in = (booking or {}).get("ledger")
    searched = False  # the ledger the booking went to was read in full
    # A correction's own entry is negative income; its reversal is positive.
    sign = -1 if record.total < 0 else 1
    seen: set[tuple] = set()  # a file two ledgers include holds one entry, not two
    for ledger in ledgers:
        path = Path(ledger["path"])
        if not path.is_file():
            continue
        entries, errors, _options = load_ledger(path)
        if any(is_refusal(error) for error in errors):
            unread.append(ledger["name"])
            continue
        if ledger["name"] == remembered_in:
            searched = not any(_drops_entries(error) for error in errors)
        for entry in entries:
            if not isinstance(entry, Transaction):
                continue
            ident = entry.meta.get("id")
            remembered_entry = bool(wanted) and ident == wanted
            if not remembered_entry and not _names_invoice(entry, record):
                continue
            legs = [leg for leg in entry.postings
                    if leg.units is not None and leg.units.number is not None]
            income = [leg for leg in legs if leg.account.startswith("Income:")
                      or leg.account in record.income_lines]
            place = (entry.meta.get("filename"), entry.meta.get("lineno"))
            if (not income and not remembered_entry) or place in seen:
                continue
            seen.add(place)
            total = -sum(leg.units.number for leg in income)
            text = entry_text(entry) or ""
            found.append(Booked(
                id=ident if isinstance(ident, str) else "", ledger=ledger["name"], path=path,
                date=entry.date,
                amount=_moved(entry),
                currency=legs[0].units.currency if legs else "",
                narration=entry.narration or "", text=text,
                income=remembered_entry or total * sign >= 0, ours=_reads_as_ours(entry, text, record),
            ))
    if (wanted and not searched and remembered_in not in unread
            and not any(entry.id == wanted for entry in found)):
        unread.append(remembered_in)
    return found, unread


def _drops_entries(error) -> bool:
    """Whether a load error left entries out: a parse, booking or include error,
    where a failed check (``beancount.ops``) leaves them all in."""
    return type(error).__module__.startswith(("beancount.parser", "beancount.loader"))


def _named(entries: list[Booked]) -> str:
    return "; ".join(str(entry) for entry in entries)


# =============================================================================
# Paying
# =============================================================================


def standing_booking(conn, record: InvoiceRecord, ledgers) -> tuple[Booked, dict] | None:
    """The entry that already books this invoice's payment, with what to remember of it.

    None when the ledgers hold nothing for the invoice, so its income can be
    posted. Raises :class:`EarlierBooking` when something there may be that
    income and it cannot be told for certain.
    """
    booking = remembered(conn, record.number)
    found, unread = find_bookings(ledgers, record, booking)
    if unread:
        raise EarlierBooking(
            f"The {', '.join(unread)} ledger could not be read, so an earlier booking of "
            f"{record.number} cannot be ruled out; nothing was recorded. Fix the ledger, or "
            "use --no-post to mark the invoice paid without booking it",
            [],
        )
    if not found:
        return None
    if booking is not None:
        ours = [entry for entry in found if entry.id == booking["id"]]
    else:
        ours = [entry for entry in found if entry.ours] if len(found) == 1 else []
    if len(ours) == 1 and (
        ours[0].amount != round(abs(record.total), 2)
        or (record.currency and ours[0].currency != record.currency)
    ):
        total = format_money(record.total, record.currency or ours[0].currency)
        raise EarlierBooking(
            f"An earlier booking of {record.number} still stands, but the invoice's total is "
            f"{total}, so nothing was recorded: {ours[0]}. Correct or remove that entry first",
            [ours[0].summary()],
        )
    if len(ours) == 1 and all(entry.income for entry in found):
        return ours[0], booking or new_booking(ours[0].id, ours[0].ledger, ours[0].text)
    raise EarlierBooking(
        f"An earlier booking of {record.number} may exist, so nothing was recorded: "
        f"{_named(found)}. If it is this payment, mark the invoice paid with --no-post, or "
        "link the bank credit with 'invoice match'. If it is another payment, use --no-post and "
        "add this one's entry with add-transaction",
        [entry.summary() for entry in found],
    )


def record_booked_payment(
    data_dir: Path, record: InvoiceRecord, paid_date: date, *,
    posting: tuple[Path, dict] | None, ledgers,
) -> tuple[int, dict, tuple[bool, list[str]]]:
    """Mark an invoice paid and book its income once.

    ``posting`` is the ledger's path and the :func:`new_booking` to write, or
    None to post nothing. Returns the entries marked (0: the invoice was not
    open, and nothing was written), what happened to the booking, and the
    ledger check's ``(ok, errors)``; a failed check leaves the invoice open.

    The invoice is marked paid, with the entry's id, before anything is
    booked, and reopened when the booking fails: a posting left behind an open
    invoice let a retry book the payment twice (ISSUE-1025).
    """
    from istota.money.core.transactions import append_to_ledger_checked

    number = record.number
    with invoice_issue_lock(data_dir):
        with work._reading(data_dir) as conn:
            before = remembered(conn, number)
            standing = None
            if posting is not None:
                standing = standing_booking(conn, record, ledgers)
            kept = []
            if posting is None and before is not None:
                kept = [entry for entry in find_bookings(ledgers, record, before)[0]
                        if entry.id == before["id"]]

        if standing is not None:
            entry, booking = standing
            answer = {"status": "linked", **entry.summary(), "message": (
                f"Nothing was posted: this payment is already booked, {entry}"
            )}
            if entry.date != paid_date:
                answer["message"] += (
                    ". Its date is not the payment date given; correct it with "
                    f"edit-transaction --id {entry.id} --date {paid_date}"
                )
        elif posting is not None:
            path, booking = posting
            answer = {
                "status": "posted", "id": booking["id"], "ledger": booking["ledger"],
                "message": "Booked the income in the ledger",
            }
        else:
            booking = before
            answer = {"status": "not_posted", "message": "Nothing was posted to the ledger"}
            if kept:
                answer.update(kept[0].summary())
                answer["message"] += f". An earlier booking stands: {kept[0]}"

        with work.write_transaction(data_dir) as conn:
            count = work.mark_paid(data_dir, number, paid_date.isoformat(), conn=conn)
            if count:
                remember(conn, number, booking)
        if not count or answer["status"] != "posted":
            return count, answer, (True, [])

        def reopen():
            with work.write_transaction(data_dir) as conn:
                work.mark_unpaid(data_dir, number, conn=conn)
                remember(conn, number, None)

        try:
            ok, errors = append_to_ledger_checked(path, [booking["text"]])
        except BaseException:
            reopen()
            raise
        if not ok:
            reopen()
        return count, answer, (ok, errors)


# =============================================================================
# Undoing
# =============================================================================


def undo_payment_booking(conn, record: InvoiceRecord, ledgers) -> dict:
    """Remove the income entry ``invoice paid`` booked for ``record``, if it is certain.

    ``record`` is the invoice as it was before the caller reopened or voided
    it, and the caller reverts a match row only afterwards. Runs in the caller's
    write transaction, which forgets a removed booking and keeps one that was
    left standing. ``status`` is ``removed``,
    ``kept`` (an entry is still there), ``none``, or ``unknown`` when a ledger
    could not be read. A busy ledger raises, so the caller undoes nothing.
    """
    number = record.number
    booking = remembered(conn, number)
    found, unread = find_bookings(ledgers, record, booking)
    if booking is not None:
        ours = [entry for entry in found if entry.id == booking["id"]]
    else:
        # The bank credit that settled the invoice is the sync's own entry.
        settled = {row["ledger_txn_id"] for row in _settled(conn)
                   if row["invoice_number"] == number}
        found = [entry for entry in found if entry.id not in settled]
        # Paid before bookings were remembered: the entry carries the paid date.
        ours = [entry for entry in found if entry.ours and entry.date == record.paid_date]
    if not ours:
        if unread:
            return {"status": "unknown", "message": (
                f"The {', '.join(unread)} ledger could not be read. If this payment was "
                "booked, the entry is still there"
            )}
        if booking is not None:
            remember(conn, number, None)
        if found:
            return _left(found, "it cannot be told for certain that recording this payment "
                                "wrote it")
        return {"status": "none", "message": "The ledger holds no booking for this payment"}

    entry = ours[0]
    reason = _why_kept(conn, record, booking, entry, ours, found)
    if reason:
        return _left([entry, *(other for other in found if other is not entry)], reason)
    result = remove_entry(
        entry.path, entry.id, expect=booking["text"] if booking else entry.text,
    )
    if result["status"] == "diverged":
        return _left(found, "it was changed after it was booked")
    if result["status"] == "error":
        detail = "; ".join(result.get("validation_errors", [])[:2]) or result["error"]
        return _left(found, f"the ledger does not check without it ({detail})")
    remember(conn, number, None)
    if result["status"] == "missing":
        return {"status": "none", "message": "The ledger no longer holds the booking"}
    answer = {"status": "removed", **entry.summary(),
              "message": f"Removed the booking {entry}"}
    others = [other for other in found if other is not entry]
    if others:
        answer["others"] = [other.summary() for other in others]
        answer["message"] += f". Left in place, as it also names {number}: {_named(others)}"
    return answer


def _why_kept(conn, record, booking, entry: Booked, ours, found) -> str:
    if len(ours) > 1:
        return "more than one entry could be the booking"
    if any(not other.income for other in found):
        return "an entry that takes the income back is already in the ledger"
    today = date.today()
    booked_today = (booking or {}).get("booked_on") == today.isoformat()
    if entry.date.year < today.year and not booked_today:
        return f"{entry.date.year} may already be filed"
    settled = [row["invoice_number"] for row in _settled(conn)
               if row["ledger_txn_id"] == entry.id and row["invoice_number"] != record.number]
    if settled:
        return f"it is also recorded as the payment of {', '.join(settled)}"
    return ""


def _settled(conn) -> list[dict]:
    return db.list_payment_matches(conn, status="settled")


def _left(entries: list[Booked], reason: str) -> dict:
    return {
        "status": "kept", **entries[0].summary(),
        "bookings": [entry.summary() for entry in entries],
        "message": (
            f"Left in the ledger, because {reason}: {_named(entries)}. "
            "Correct the ledger file by hand if this income should not be there"
        ),
    }


def reopen_invoice(conn, data_dir: Path, number: str, ledgers) -> tuple[int, dict]:
    """Reopen a paid invoice, free the credit matched to it and undo its booking.

    One transaction. On an invoice already open it undoes only a booking an
    earlier call left standing. Returns the entries reopened and
    :func:`undo_payment_booking`'s answer.
    """
    with invoice_issue_lock(data_dir), conn:
        conn.execute("BEGIN IMMEDIATE")
        record = work.get_invoice(data_dir, number, conn=conn)
        if record is None or record.status == "voided" or (
            record.status != "paid" and remembered(conn, number) is None
        ):
            return 0, {"status": "none", "message": f"{number} is not marked paid"}
        count = work.mark_unpaid(data_dir, number, conn=conn)
        booking = undo_payment_booking(conn, record, ledgers)
        db.revert_settled(conn, number)
        return count, booking
