"""Beancount ledger operations: validation, queries, reports, lots, wash sales."""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from .models import PurchaseTransaction, SaleTransaction


_BEAN_GUARD = Path(__file__).with_name("bean_guard.py")
# The child reads a ledger a task can write; it inherits none of the caller's
# secrets, and -I keeps the ledger's folder and PYTHON* variables off its path.
_CHILD_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")


def _bean_argv(tool: str) -> list[str]:
    """bean-check or bean-query, run through the ledger guard (ISSUE-1022)."""
    return [sys.executable, "-I", str(_BEAN_GUARD), tool]


def _bean_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _CHILD_ENV_KEYS if k in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    env["BEANCOUNT_DISABLE_LOAD_CACHE"] = "1"
    return env


def run_bean_check(ledger_path: Path) -> tuple[bool, list[str]]:
    """Run bean-check on the ledger file.

    Returns:
        Tuple of (success, list of error messages)
    """
    try:
        result = subprocess.run(
            [*_bean_argv("check"), str(ledger_path)],
            capture_output=True,
            env=_bean_env(),
            text=True,
            # stderr echoes the offending ledger line, so it carries whatever
            # the payee holds; `replace` keeps a diagnostic from raising.
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if result.returncode == 0:
            return True, []

        errors = [line.strip() for line in result.stderr.strip().split("\n") if line.strip()]
        return False, errors
    except FileNotFoundError:
        raise ValueError("bean-check not found. Is beancount installed?")
    except subprocess.TimeoutExpired:
        raise ValueError("bean-check timed out")


def run_bean_query(ledger_path: Path, query: str, *, timeout: float | None = None) -> list[dict]:
    """Run bean-query and return results as list of dicts."""
    try:
        result = subprocess.run(
            [*_bean_argv("query"), str(ledger_path), query, "-f", "csv"],
            capture_output=True,
            env=_bean_env(),
            text=True,
            encoding="utf-8",
            timeout=120 if timeout is None else timeout,
        )
        if result.returncode != 0:
            error_msg = result.stderr.strip() or "Query failed"
            raise ValueError(error_msg)

        output = result.stdout.strip()
        if not output:
            return []

        rows = []
        reader = csv.DictReader(output.split("\n"))
        for row in reader:
            rows.append(dict(row))

        return rows
    except FileNotFoundError:
        raise ValueError("bean-query not found. Is beancount installed?")
    except subprocess.TimeoutExpired as exc:
        if timeout is not None:
            raise TimeoutError("bean-query timed out") from exc
        raise ValueError("bean-query timed out") from exc


def check(ledger_path: Path) -> dict:
    """Validate the ledger file."""
    if not ledger_path.exists():
        return {"status": "error", "error": "Ledger file not found"}

    success, errors = run_bean_check(ledger_path)

    if success:
        return {"status": "ok", "message": "Ledger is valid", "error_count": 0}
    else:
        return {
            "status": "error",
            "message": "Ledger has errors",
            "error_count": len(errors),
            "errors": errors[:20],
        }


def list_open_accounts(
    ledger_path: Path,
    *,
    strict: bool = False,
    opened_before: date | None = None,
    require_readable: bool = False,
) -> list[str]:
    """Return all accounts opened in the ledger via ``open`` directives.

    Useful when bean-query's posting-based aggregations miss accounts that
    have been opened but not yet posted to — a freshly seeded ledger has
    open directives and zero transactions, so
    ``SELECT account, sum(position) GROUP BY account`` returns no rows.
    ``opened_before`` leaves out accounts opened on or after that date.
    ``require_readable`` raises when the file could not be loaded at all
    (missing, or refused by the guard), which otherwise reads as no accounts.
    beancount's other load errors (an include matching nothing, a missing
    included file) leave the ledger read, so they do not raise.
    """
    from beancount.core.data import Open

    from .bean_guard import is_refusal, load_ledger

    if require_readable and not Path(ledger_path).is_file():
        raise ValueError("the ledger could not be read")
    entries, errors, _options = load_ledger(ledger_path)
    if strict and errors:
        raise ValueError("Payment detection ledger has errors; fix the ledger before selecting an account")
    if require_readable and any(is_refusal(error) for error in errors):
        raise ValueError("the ledger could not be read")
    return sorted({
        e.account for e in entries
        if isinstance(e, Open) and (opened_before is None or e.date < opened_before)
    })


def open_account_currencies(ledger_path: Path) -> dict[str, frozenset[str]]:
    """Each opened account with the currencies its ``open`` allows.

    An empty frozenset means the ``open`` names none, so any currency posts.
    An account the ledger does not open is absent. A ledger that cannot be
    read constrains nothing here; the checked write that follows refuses it.
    """
    from beancount.core.data import Open

    from .bean_guard import load_ledger

    entries, _errors, _options = load_ledger(ledger_path)
    return {
        entry.account: frozenset(entry.currencies or ())
        for entry in entries
        if isinstance(entry, Open)
    }


def ledger_currencies(ledger_path: Path) -> tuple[str | None, frozenset[str]]:
    """The ledger's operating currency and every ISO currency a posting holds.

    The operating currency is the first ``operating_currency`` option, None
    when the ledger sets none. Held currencies are each posting's units
    currency, the set ``SELECT DISTINCT currency(units(position))`` gives,
    kept only when it is an ISO 4217 code, so a stock or fund ticker is never
    one. A ledger that cannot be read holds nothing.
    """
    from beancount.core.data import Transaction

    from .bean_guard import load_ledger
    from .importers.base import is_iso_currency

    entries, _errors, options = load_ledger(ledger_path)
    operating = list(options.get("operating_currency") or [])
    held = {
        posting.units.currency
        for entry in entries
        if isinstance(entry, Transaction)
        for posting in entry.postings
        if posting.units is not None and isinstance(posting.units.currency, str)
    }
    return (
        operating[0] if operating else None,
        frozenset(code for code in held if is_iso_currency(code)),
    )


def foreign_currencies(ledger_path: Path) -> frozenset[str]:
    """The ISO currencies the ledger holds other than its operating currency."""
    operating, held = ledger_currencies(ledger_path)
    return held - {operating}


# The date the shipped template opens its accounts at (data/main.beancount.tmpl).
OPEN_DATE = "2000-01-01"
OPENED_BY_KEY = "opened-by"


def ensure_accounts_open(ledger_path: Path, accounts, *, marker: str | None = None) -> list[str]:
    """An ``open`` directive for each of ``accounts`` the ledger has not opened.

    The caller prepends these to the batch it appends, inside the same
    `append_to_ledger` call, so they land under the same lock as the entries
    that post to them. It only ever adds: nothing is closed or renamed. With
    ``marker``, each directive carries ``opened-by: "<marker>"``, which is how
    `edit.apply_entry_changes` later knows the ``open`` was its own to remove.

    A ledger that cannot be read at all (missing, or refused by the guard)
    raises rather than answering "nothing is open", which would add a second
    ``open`` for every account it already has. A ledger that reads with
    ordinary errors, such as a failed balance assertion, still reports the
    accounts it opens.
    """
    opened = set(list_open_accounts(ledger_path, require_readable=True))
    directives: list[str] = []
    for account in accounts:
        if account in opened:
            continue
        opened.add(account)
        directive = f"{OPEN_DATE} open {account}"
        if marker:
            directive += f'\n  {OPENED_BY_KEY}: "{marker}"'
        directives.append(directive)
    return directives


class YearOutOfRange(ValueError):
    """A year whose end no date can represent."""


def account_rows_for_year(ledger_path: Path, year: int, *, today: date) -> list[dict]:
    """Every account for one year, as the income statement and balance sheet pages show it.

    Income and expenses are the year's total. Every other account is its
    balance at the end of the year, or at the end of ``today`` in the current
    year. An account open by then with nothing to show is listed with an empty
    sum. A year with no representable end is :class:`YearOutOfRange`.
    """
    try:
        year_end = date(int(year) + 1, 1, 1)
    except (ValueError, OverflowError):
        raise YearOutOfRange(f"Year out of range: {year}") from None
    bound = year_end
    if int(year) == today.year:
        bound = today + timedelta(days=1)
    rows = run_bean_query(
        ledger_path,
        "SELECT account, sum(position) WHERE"
        f" (account ~ '^(Income|Expenses):' AND year = {int(year)})"
        f" OR (account !~ '^(Income|Expenses):' AND date < {bound.isoformat()})"
        " GROUP BY account",
    )
    seen = {r["account"] for r in rows}
    for account in list_open_accounts(ledger_path, opened_before=bound):
        if account not in seen:
            rows.append({"account": account, "sum(position)": ""})
    rows.sort(key=lambda r: r["account"])
    return rows


def bql_string(value: str) -> str:
    """A BQL string literal holding ``value`` exactly.

    beanquery reads ``'...'`` and ``"..."`` with no escape in either: a doubled
    quote stays two characters. So the value goes in the quote it does not
    contain, and a value holding both has no literal (``ValueError``).
    """
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    raise ValueError("BQL has no string literal for a value holding both quote characters")


def bql_regex(pattern: str) -> str:
    """A BQL string literal for a regular expression, any quotes kept.

    A pattern holding both quote characters is double-quoted with each ``"``,
    escaped or not, written as the regex escape ``\\x22``.
    """
    if "'" not in pattern or '"' not in pattern:
        return bql_string(pattern)
    out = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "\\" and i + 1 < len(pattern):
            pair = pattern[i:i + 2]
            out.append(r"\x22" if pair == '\\"' else pair)
            i += 2
            continue
        out.append(r"\x22" if char == '"' else char)
        i += 1
    return '"' + "".join(out) + '"'


def bql_equals(column: str, value: str) -> str:
    """A BQL condition that ``column`` equals ``value``, whatever quotes it holds."""
    try:
        return f"{column} = {bql_string(value)}"
    except ValueError:
        # BQL's ~ ignores case, so the value is held case-sensitive.
        pattern = "^(?-i:" + re.escape(value) + r")\Z"
        return f"{column} ~ {bql_regex(pattern)}"


def exact_account_pattern(account: str) -> str:
    """A regex for one account and its sub-accounts, the name read literally.

    BQL's ``~`` searches without case, so the name is held case-sensitive
    inside ``(?-i:...)``.
    """
    return f"^(?-i:{re.escape(account)})(:|$)"


def search_transactions(
    ledger_path: Path, text: str | None = None, *, account: str | None = None,
    exact_account: str | None = None,
    year: int | None = None, limit: int | None = None, offset: int = 0,
    timeout: float | None = None,
) -> list[dict]:
    """Read the same posting rows for the transactions page and global search.

    ``account`` is a regular expression; ``exact_account`` is an account name
    and matches that account and its subtree only. ``tags`` is a list of tag
    names, empty for an untagged entry.
    """
    conditions = []
    if account:
        conditions.append(f"account ~ {bql_regex(account)}")
    if exact_account:
        conditions.append(f"account ~ {bql_regex(exact_account_pattern(exact_account))}")
    if not account and not exact_account:
        conditions.append("account ~ '^(Income|Expenses):'")
    if year:
        conditions.append(f"year = {int(year)}")
    if text:
        if text.startswith("#"):
            try:
                conditions.append(f"{bql_string(text[1:])} IN tags")
            except ValueError:
                # No tag can hold a quote.
                conditions.append("FALSE")
        else:
            pattern = bql_regex(text)
            conditions.append(f"(payee ~ {pattern} OR narration ~ {pattern})")
    where = " WHERE " + " AND ".join(conditions)
    bql = (
        "SELECT date, flag, payee, narration, account, position, tags,"
        " entry_meta('id') as id"
        f"{where} ORDER BY date DESC"
    )
    if timeout is None:
        rows = run_bean_query(ledger_path, bql)
    else:
        rows = run_bean_query(ledger_path, bql, timeout=timeout)
    for row in rows:
        # The CSV joins the set with commas, which no tag name can contain.
        row["tags"] = [tag for tag in (row.get("tags") or "").split(",") if tag]
    return rows[offset:offset + limit] if limit is not None else rows[offset:]


def balances(ledger_path: Path, account: str | None = None) -> dict:
    """Show account balances."""
    if account:
        query = f"SELECT account, sum(position) WHERE account ~ {bql_regex(account)} GROUP BY account ORDER BY account"
    else:
        query = "SELECT account, sum(position) GROUP BY account ORDER BY account"

    try:
        rows = run_bean_query(ledger_path, query)
        return {
            "status": "ok",
            "account_count": len(rows),
            "balances": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def query(ledger_path: Path, bql: str) -> dict:
    """Run a BQL query."""
    try:
        rows = run_bean_query(ledger_path, bql)
        return {
            "status": "ok",
            "row_count": len(rows),
            "results": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def report(ledger_path: Path, report_type: str, year: int | None = None) -> dict:
    """Generate a financial report."""
    if report_type == "income-statement":
        year_filter = f"\n            AND year = {year}" if year else ""
        bql = f"""
            SELECT account, sum(position)
            WHERE account ~ '^(Income|Expenses):'{year_filter}
            GROUP BY account
            ORDER BY account
        """
    elif report_type == "cash-flow":
        year_filter = f"\n            AND year = {year}" if year else ""
        bql = f"""
            SELECT year, month, account, sum(position)
            WHERE account ~ '^(Income|Expenses):'{year_filter}
            GROUP BY year, month, account
            ORDER BY year, month, account
        """
    elif report_type == "balance-sheet":
        # A balance sheet for a year is the balance at its end.
        date_filter = ""
        if year:
            try:
                year_end = date(year + 1, 1, 1)
            except (ValueError, OverflowError):
                return {"status": "error", "error": f"Year out of range: {year}"}
            date_filter = f"\n            AND date < {year_end.isoformat()}"
        bql = f"""
            SELECT account, sum(position)
            WHERE account ~ '^(Assets|Liabilities|Equity):'{date_filter}
            GROUP BY account
            ORDER BY account
        """
    else:
        return {"status": "error", "error": f"Unknown report type: {report_type}"}

    try:
        rows = run_bean_query(ledger_path, bql)
        return {
            "status": "ok",
            "report_type": report_type,
            "year": year,
            "row_count": len(rows),
            "results": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


def lots(ledger_path: Path, symbol: str) -> dict:
    """Show open lots for a security symbol."""
    symbol = symbol.upper()
    bql = f"""
        SELECT account, units(position), cost(position), cost_date
        WHERE {bql_equals("currency", symbol)}
        ORDER BY account, cost_date
    """

    try:
        rows = run_bean_query(ledger_path, bql)
        return {
            "status": "ok",
            "symbol": symbol,
            "lot_count": len(rows),
            "lots": rows,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}


# Float units: what is left of a purchase below this is nothing.
_UNIT_EPSILON = 1e-9

# Totals within this are one cost, for telling a split from a purchase.
_COST_EPSILON = Decimal("0.01")


def _lot_date(lot: tuple) -> date:
    return date.fromisoformat(lot[3])


class _LotBook:
    """Where each lot's shares came from: purchase lots, oldest first.

    A bought lot comes from itself. A lot made by a transfer, a merge or a
    split comes from the lots it was made of, and a reduction takes from the
    front, so a sale from a merged lot disposes of the oldest shares first.
    """

    def __init__(self) -> None:
        self._origins: dict[tuple, list[list]] = {}

    def add(self, lot: tuple, entries: list[tuple[tuple, Decimal]]) -> None:
        held = self._origins.setdefault(lot, [])
        held.extend([origin, units] for origin, units in entries if units > 0)
        held.sort(key=lambda entry: _lot_date(entry[0]))

    def take(self, lot: tuple, units: Decimal) -> list[tuple[tuple, Decimal]]:
        taken = []
        held = self._origins.get(lot, [])
        while units > 0 and held:
            origin, available = held[0]
            used = min(units, available)
            taken.append((origin, used))
            units -= used
            if used == available:
                held.pop(0)
            else:
                held[0][1] = available - used
        if units > 0:
            taken.append((lot, units))
        return taken


def _split_entries(entries, units):
    """``entries`` as the first ``units`` of them and the rest."""
    head, tail = [], []
    for origin, available in entries:
        used = min(units, available)
        if used > 0:
            head.append((origin, used))
        if available > used:
            tail.append((origin, available - used))
        units -= used
    return head, tail


def parse_transactions_for_wash_sales(
    ledger_path: Path, year: int
) -> tuple[list[SaleTransaction], list[PurchaseTransaction], int, int]:
    """Read loss sales and purchases, from the ledger's start, for wash sale detection.

    Only postings held at cost on an ``Assets:`` account count, so cash legs
    are neither sales nor purchases. Proceeds come from the sale's price
    annotation; a reduction with no price (a transfer, or a sale booked
    without ``@``) has no proceeds to compare, and is counted in the third
    value rather than dropped unseen.

    Not every addition of shares is an acquisition (26 CFR 1.1091-1(f)):
    shares moved between the user's own accounts (an unpriced reduction, or
    one priced only for its value, and an addition of the same symbol at the
    same cost in one transaction), a split (the same symbol in and out at the
    same total cost) and an opening balance against ``Equity:`` are not
    purchases; opening balances are counted in the fourth value, for the year.
    A purchase is dated by its lot's date, so shares brought in with their
    original cost date count when they were acquired. A reinvested dividend
    is a purchase.

    Every sale and purchase up to 30 days past the year is returned, so that
    ``detect_wash_sales`` can match earlier sales first (1.1091-1(b), (e)).
    A query failure raises ``ValueError``.
    """
    end = date(year, 12, 31) + timedelta(days=30)
    # Numeric columns, not rendered amounts: beanquery 0.2 refuses to compare
    # an amount with a number, and a rendered amount has to be scraped back.
    query = (
        "SELECT id, date, account, currency, number, cost_number, cost_currency,"
        " cost_date, number(price) AS price_number, currency(price) AS price_currency,"
        " other_accounts"
        " WHERE cost_number IS NOT NULL"
        f" AND date <= {end.isoformat()}"
        " AND account ~ '^Assets:'"
        " ORDER BY date"
    )

    transactions: dict[str, list[dict]] = {}
    for row in run_bean_query(ledger_path, query):
        transactions.setdefault(row["id"], []).append(row)

    book = _LotBook()
    sales: list[SaleTransaction] = []
    purchases: list[PurchaseTransaction] = []
    disposed: dict[tuple[date, str], set] = {}
    unpriced_reductions = 0
    acquisitions_not_purchases = 0

    for postings in transactions.values():
        day = date.fromisoformat(postings[0]["date"])
        rows = [_posting(row) for row in postings]
        additions = [r for r in rows if r["units"] > 0]
        reductions = [r for r in rows if r["units"] < 0]

        # Units added per (symbol, cost): what a reduction priced only for its
        # value may pair with as a transfer.
        added: dict[tuple, Decimal] = {}
        for r in additions:
            added[r["key"]] = added.get(r["key"], Decimal(0)) + r["units"]

        # Origins of the shares moved out of each (symbol, cost) here.
        moved: dict[tuple, list[tuple[tuple, Decimal]]] = {}
        for r in reductions:
            units = -r["units"]
            taken = book.take(r["lot"], units)
            priced = r["price"] is not None
            paired = min(units, added.get(r["key"], Decimal(0))) if priced else units
            if priced:
                added[r["key"]] = added.get(r["key"], Decimal(0)) - paired
            moved_part, sold_part = _split_entries(taken, paired)
            moved.setdefault(r["key"], []).extend(moved_part)
            if not priced and day.year == year:
                unpriced_reductions += 1
            if not sold_part:
                continue
            sold_units = units - paired
            lots = frozenset(origin for origin, _ in sold_part) | {r["lot"]}
            disposed.setdefault((day, r["symbol"]), set()).update(lots)
            sale = _loss_sale(r, day, sold_units, lots)
            if sale is not None:
                sales.append(sale)

        # Transfers: the same symbol at the same cost, moved out and in.
        origins_by_addition: list[list[tuple[tuple, Decimal]]] = []
        leftover: list[Decimal] = []
        for r in additions:
            pool = moved.get(r["key"], [])
            transferred = min(r["units"], sum((u for _, u in pool), Decimal(0)))
            entries, moved[r["key"]] = _split_entries(pool, transferred)
            origins_by_addition.append(list(entries))
            leftover.append(r["units"] - transferred)

        # Splits: what is left of a symbol in and out at the same total cost.
        for symbol in {r["symbol"] for r in additions}:
            pool = [
                (origin, units, key[1])
                for key, entries in moved.items() if key[0] == symbol
                for origin, units in entries
            ]
            pool_cost = sum((units * cost for _, units, cost in pool), Decimal(0))
            indexes = [i for i, r in enumerate(additions) if r["symbol"] == symbol and leftover[i] > 0]
            added_cost = sum((leftover[i] * additions[i]["cost"] for i in indexes), Decimal(0))
            if not pool or not indexes or abs(pool_cost - added_cost) > _COST_EPSILON:
                continue
            # Each new lot comes from every old one, in proportion to cost.
            for i in indexes:
                origins_by_addition[i].extend(
                    (origin, leftover[i] * units * cost / pool_cost)
                    for origin, units, cost in pool
                )
                leftover[i] = Decimal(0)

        for r, entries, bought in zip(additions, origins_by_addition, leftover):
            book.add(r["lot"], entries + [(r["lot"], bought)])
            if bought <= 0:
                continue
            opening = any(
                account.strip().startswith("Equity:")
                for account in (r["other_accounts"] or "").split(",")
            )
            if opening:
                if day.year == year:
                    acquisitions_not_purchases += 1
                continue
            # The lot's date is when the shares were acquired: a lot brought in
            # with its original date counts then, not on the day it was entered.
            purchases.append(PurchaseTransaction(
                date=_lot_date(r["lot"]), account=r["account"], symbol=r["symbol"],
                units=float(bought), cost=float(bought * r["cost"]), lot=r["lot"],
            ))

    for sale in sales:
        sale.excluded_lots = frozenset(disposed[(sale.date, sale.symbol)])
    return sales, purchases, unpriced_reductions, acquisitions_not_purchases


def _posting(row: dict) -> dict:
    """One at-cost posting, with its lot and a price only when it is a sale price."""
    cost = Decimal(row["cost_number"].strip())
    price = (row.get("price_number") or "").strip()
    if not price or row.get("price_currency") != row.get("cost_currency"):
        price = None
    return {
        "account": row["account"],
        "symbol": row["currency"],
        "units": Decimal(row["number"].strip()),
        "cost": cost,
        "price": Decimal(price) if price else None,
        "key": (row["currency"], cost),
        "lot": (row["account"], row["currency"], cost, row["cost_date"]),
        "other_accounts": row.get("other_accounts"),
    }


def _loss_sale(
    posting: dict, day: date, units: Decimal, lots: frozenset,
) -> SaleTransaction | None:
    """Sold units of a priced reduction as a ``SaleTransaction``, or None when no loss."""
    proceeds = float(units * posting["price"])
    cost_basis = float(units * posting["cost"])
    gain_loss = proceeds - cost_basis
    if gain_loss >= 0:
        return None
    return SaleTransaction(
        date=day, account=posting["account"], symbol=posting["symbol"],
        units=float(units), proceeds=proceeds, cost_basis=cost_basis,
        gain_loss=gain_loss, acquired=min(_lot_date(lot) for lot in lots),
    )


def detect_wash_sales(
    sales: list[SaleTransaction],
    purchases: list[PurchaseTransaction],
    year: int,
) -> list[dict]:
    """Detect wash sale violations, and how much of each loss they disallow.

    A loss is disallowed when substantially identical stock is acquired within
    30 days before or after the day of the sale, that day included (26 U.S.C.
    §1091(a)). Losses are taken in the order of disposition, same-day ones in
    the order the sold shares were acquired (26 CFR 1.1091-1(b)). Each loss is
    matched with the purchases in its window in the order they were made, one
    bought share per sold share, and a bought share used for one loss is not
    used for another (1.1091-1(c)-(e)). Only the loss on the matched shares is
    disallowed. Shares the sale's own transaction disposes of are never the
    replacement, nor are any shares of that symbol sold the same day (#1051).

    Every sale given is matched, so an earlier sale can use up a purchase, but
    only ``year``'s sales are reported. Substantially identical means the same
    symbol here: options, warrants and short sales are not covered.
    """
    remaining = [p.units for p in purchases]
    in_purchase_order = sorted(range(len(purchases)), key=lambda i: purchases[i].date)
    violations = []

    for sale in sorted(sales, key=lambda s: (s.date, s.acquired or s.date)):
        window_start = sale.date - timedelta(days=30)
        window_end = sale.date + timedelta(days=30)
        unmatched = sale.units
        matched: list[tuple[PurchaseTransaction, float]] = []
        for i in in_purchase_order:
            if unmatched <= _UNIT_EPSILON:
                break
            purchase = purchases[i]
            if purchase.symbol != sale.symbol:
                continue
            if not window_start <= purchase.date <= window_end:
                continue
            if purchase.lot is not None and purchase.lot in sale.excluded_lots:
                continue
            take = min(remaining[i], unmatched)
            if take <= _UNIT_EPSILON:
                continue
            remaining[i] -= take
            unmatched -= take
            matched.append((purchase, take))

        if not matched or sale.date.year != year:
            continue
        units_disallowed = sale.units - max(unmatched, 0.0)
        disallowed = sale.gain_loss * units_disallowed / sale.units
        violations.append({
            "sale_date": sale.date.isoformat(),
            "symbol": sale.symbol,
            "units_sold": sale.units,
            "loss_amount": round(sale.gain_loss, 2),
            "units_disallowed": round(units_disallowed, 8),
            "disallowed_loss": round(disallowed, 2),
            "deductible_loss": round(sale.gain_loss - disallowed, 2),
            "triggering_purchases": [
                {
                    "date": purchase.date.isoformat(),
                    "units": purchase.units,
                    "units_matched": round(take, 8),
                    "days_from_sale": (purchase.date - sale.date).days,
                }
                for purchase, take in matched
            ],
        })

    return violations


def wash_sales(ledger_path: Path, year: int | None = None) -> dict:
    """Detect potential wash sale violations."""
    year = year or date.today().year

    try:
        sales, purchases, unpriced_reductions, acquisitions_not_purchases = (
            parse_transactions_for_wash_sales(ledger_path, year)
        )
        violations = detect_wash_sales(sales, purchases, year)

        return {
            "status": "ok",
            "year": year,
            "sales_with_losses": sum(1 for sale in sales if sale.date.year == year),
            "unpriced_reductions": unpriced_reductions,
            "acquisitions_not_purchases": acquisitions_not_purchases,
            "violation_count": len(violations),
            "violations": violations,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}
