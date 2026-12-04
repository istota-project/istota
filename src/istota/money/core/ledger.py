"""Beancount ledger operations: validation, queries, reports, lots, wash sales."""

from __future__ import annotations

import csv
import os
import subprocess
import sys
from datetime import date, timedelta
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


def list_open_accounts(ledger_path: Path, *, strict: bool = False) -> list[str]:
    """Return all accounts opened in the ledger via ``open`` directives.

    Useful when bean-query's posting-based aggregations miss accounts that
    have been opened but not yet posted to — a freshly seeded ledger has
    open directives and zero transactions, so
    ``SELECT account, sum(position) GROUP BY account`` returns no rows.
    """
    from beancount.core.data import Open

    from .bean_guard import load_ledger

    entries, errors, _options = load_ledger(ledger_path)
    if strict and errors:
        raise ValueError("Payment detection ledger has errors; fix the ledger before selecting an account")
    return sorted({e.account for e in entries if isinstance(e, Open)})


def _sanitize_bql_string(value: str) -> str:
    """Escape single quotes in a value interpolated into a BQL query string."""
    return value.replace("'", "''")


def search_transactions(
    ledger_path: Path, text: str | None = None, *, account: str | None = None,
    year: int | None = None, limit: int | None = None, offset: int = 0,
    timeout: float | None = None,
) -> list[dict]:
    """Read the same posting rows for the transactions page and global search."""
    conditions = []
    if account:
        safe = _sanitize_bql_string(account)
        conditions.append(f"account ~ '{safe}'")
    else:
        conditions.append("account ~ '^(Income|Expenses):'")
    if year:
        conditions.append(f"year = {int(year)}")
    if text:
        safe = _sanitize_bql_string(text)
        if safe.startswith("#"):
            conditions.append(f"'{safe[1:]}' IN tags")
        else:
            conditions.append(f"(payee ~ '{safe}' OR narration ~ '{safe}')")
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
    return rows[offset:offset + limit] if limit is not None else rows[offset:]


def balances(ledger_path: Path, account: str | None = None) -> dict:
    """Show account balances."""
    if account:
        safe_account = _sanitize_bql_string(account)
        query = f"SELECT account, sum(position) WHERE account ~ '{safe_account}' GROUP BY account ORDER BY account"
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
    safe_symbol = _sanitize_bql_string(symbol)

    bql = f"""
        SELECT account, units(position), cost(position), cost_date
        WHERE currency = '{safe_symbol}'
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


def parse_transactions_for_wash_sales(
    ledger_path: Path, year: int
) -> tuple[list[SaleTransaction], list[PurchaseTransaction], int]:
    """Read lot reductions at a loss and lot augmentations for wash sale detection.

    Only postings held at cost count, so cash legs are neither sales nor
    purchases. Proceeds come from the sale's price annotation; a reduction
    with no price (a transfer, or a sale booked without ``@``) has no proceeds
    to compare, and is counted in the third value rather than dropped unseen.
    Sales are read for ``year`` alone; purchases for 30 days either side of
    it, so a sale near the year's edge still meets its replacement purchase.
    A query failure raises ``ValueError``.
    """
    def held_at_cost(start: date, end: date) -> str:
        return (
            "cost_number IS NOT NULL"
            f" AND date >= {start.isoformat()}"
            f" AND date <= {end.isoformat()}"
            " AND account ~ '^Assets:'"
        )

    # Numeric columns, not rendered amounts: beanquery 0.2 refuses to compare
    # an amount with a number, and a rendered amount has to be scraped back.
    sales_query = (
        "SELECT date, account, currency, number, cost_number, cost_currency,"
        " number(price) AS price_number, currency(price) AS price_currency"
        f" WHERE number < 0 AND {held_at_cost(date(year, 1, 1), date(year, 12, 31))}"
        " ORDER BY date"
    )
    purchase_start = date(year, 1, 1) - timedelta(days=30)
    purchase_end = date(year, 12, 31) + timedelta(days=30)
    purchases_query = (
        "SELECT date, account, currency, number, cost_number"
        f" WHERE number > 0 AND {held_at_cost(purchase_start, purchase_end)}"
        " ORDER BY date"
    )

    sales = []
    unpriced_reductions = 0
    for row in run_bean_query(ledger_path, sales_query):
        price = (row.get("price_number") or "").strip()
        if not price or row.get("price_currency") != row.get("cost_currency"):
            unpriced_reductions += 1
            continue
        units = abs(float(row["number"]))
        proceeds = units * float(price)
        cost_basis = units * float(row["cost_number"])
        gain_loss = proceeds - cost_basis
        if gain_loss < 0:
            sales.append(SaleTransaction(
                date=date.fromisoformat(row["date"]), account=row["account"],
                symbol=row["currency"], units=units,
                proceeds=proceeds, cost_basis=cost_basis, gain_loss=gain_loss,
            ))

    purchases = []
    for row in run_bean_query(ledger_path, purchases_query):
        units = float(row["number"])
        purchases.append(PurchaseTransaction(
            date=date.fromisoformat(row["date"]), account=row["account"],
            symbol=row["currency"], units=units,
            cost=units * float(row["cost_number"]),
        ))

    return sales, purchases, unpriced_reductions


def detect_wash_sales(
    sales: list[SaleTransaction],
    purchases: list[PurchaseTransaction],
    year: int,
) -> list[dict]:
    """Detect wash sale violations.

    A wash sale occurs when you sell a security at a loss and purchase
    substantially identical securities within 30 days before or after the sale.
    """
    violations = []

    for sale in sales:
        if sale.date.year != year:
            continue

        wash_window_start = sale.date - timedelta(days=30)
        wash_window_end = sale.date + timedelta(days=30)

        matching_purchases = [
            p for p in purchases
            if p.symbol == sale.symbol
            and wash_window_start <= p.date <= wash_window_end
            and p.date != sale.date
        ]

        if matching_purchases:
            violations.append({
                "sale_date": sale.date.isoformat(),
                "symbol": sale.symbol,
                "units_sold": sale.units,
                "loss_amount": round(sale.gain_loss, 2),
                "triggering_purchases": [
                    {
                        "date": p.date.isoformat(),
                        "units": p.units,
                        "days_from_sale": (p.date - sale.date).days,
                    }
                    for p in matching_purchases
                ],
            })

    return violations


def wash_sales(ledger_path: Path, year: int | None = None) -> dict:
    """Detect potential wash sale violations."""
    year = year or date.today().year

    try:
        sales, purchases, unpriced_reductions = parse_transactions_for_wash_sales(ledger_path, year)
        violations = detect_wash_sales(sales, purchases, year)

        return {
            "status": "ok",
            "year": year,
            "sales_with_losses": len(sales),
            "unpriced_reductions": unpriced_reductions,
            "violation_count": len(violations),
            "violations": violations,
        }
    except ValueError as e:
        return {"status": "error", "error": str(e)}
