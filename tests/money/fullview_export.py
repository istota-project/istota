"""Synthetic Fidelity Full View "Spending" exports, for tests.

The real export is a title row, the header, the rows and a glossary and legal
footer of single-cell rows. Every merchant, account and figure here is
invented; a real export never goes into the repository.
"""

from __future__ import annotations

import csv
import io
from dataclasses import astuple, dataclass
from pathlib import Path

TITLE = "Spending Transactions"

HEADER = (
    "Description",
    "Date",
    "Category",
    "Subcategory",
    "Type",
    "Account",
    "Amount",
    "Modifications",
)

FOOTER = (
    "DATA GLOSSARY:",
    "Expense: money that left an account for a purchase or a bill.",
    "Income: money that arrived in an account, such as pay or a refund.",
    "Transfer: money moved between two of your own accounts.",
    "Saving: money moved into a savings or investment account.",
    "Unknown: a transaction that could not be given a type.",
    "Hidden: a transaction you chose to leave out of spending totals.",
    "Rule: the description was changed by one of your rules.",
    "This summary is for information only, and figures may be delayed, "
    "incomplete or rounded.",
    "Example Brokerage, Example City. All rights reserved.",
)


@dataclass
class Row:
    description: str = "Corner Bakery Example"
    date: str = "Dec-10-2026"
    category: str = "Food & Dining"
    subcategory: str = "Groceries"
    type: str = "EXPENSE"
    account: str = "Everyday Card (Example Bank)"
    amount: str = "-12.34"
    modifications: str = ""


def sample_rows() -> list[Row]:
    """A small batch touching every column's usual shapes."""
    return [
        Row("Corner Bakery Example", "Dec-10-2026", "Food & Dining", "Groceries",
            "EXPENSE", "Everyday Card (Example Bank)", "-12.34"),
        Row("Hilltop Hardware", "Dec-09-2026", "Home", "Home Improvement",
            "EXPENSE", "Everyday Card (Example Bank)", "-48.10", "Rule"),
        Row("Sample Software Co", "Dec-03-2026", "Business", "Software",
            "EXPENSE", "Studio Card (Other Bank)", "-21.00"),
        Row("Riverside Coffee", "Dec-02-2026", "Food & Dining", "Coffee Shops",
            "EXPENSE", "Everyday Card (Example Bank)", "-4.50"),
        Row("Riverside Coffee", "Dec-02-2026", "Food & Dining", "Coffee Shops",
            "EXPENSE", "Everyday Card (Example Bank)", "-4.50"),
        Row("Payroll Example Inc", "Nov-28-2026", "Income", "Paycheck",
            "INCOME", "Joint Checking (Example Bank)", "2,450.00", "Rule"),
    ]


def fullview_csv(
    rows: list[Row],
    *,
    title: str | None = TITLE,
    header: tuple[str, ...] = HEADER,
    footer: tuple[str, ...] = FOOTER,
    line_terminator: str = "\r\n",
) -> str:
    """The export's text. ``header`` may drop or reorder columns; each row's
    cells follow it by name."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, quoting=csv.QUOTE_ALL, lineterminator=line_terminator)
    if title is not None:
        writer.writerow([title])
    writer.writerow(header)
    columns = [name.lower() for name in HEADER]
    for row in rows:
        cells = dict(zip(columns, astuple(row)))
        writer.writerow([cells[name.lower()] for name in header])
    for line in footer:
        writer.writerow([line])
    return buffer.getvalue()


def write_fullview_csv(path: Path, rows: list[Row], *, bom: bool = False, **kwargs) -> Path:
    text = fullview_csv(rows, **kwargs)
    data = text.encode("utf-8")
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path
