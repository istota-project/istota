"""Shared types for the import system."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

# English month abbreviations by hand: strptime's %b follows LC_TIME. Shared
# by Full View and the conversion layouts (`conversion/layouts.py`).
MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}


@dataclass(frozen=True)
class ParseError:
    """One row that was not imported. ``line`` is 1-based in the file.

    The message never holds the cell's value: the value is financial data
    and the errors reach a page.
    """
    line: int
    column: str
    message: str


@dataclass
class NormalizedTransaction:
    """A transaction normalized from any import source.

    All import sources produce these, which then feed into the shared
    import pipeline for dedup, beancount formatting, and ledger writes.
    """
    date: date
    # A `Decimal` with two places from a source that parses exact cents
    # (Fidelity Full View); a float from the older ones.
    amount: float | Decimal
    payee: str
    category: str = ""
    account_name: str = ""
    notes: str = ""
    tags: list[str] = field(default_factory=list)
    source_id: str = ""
    raw: dict = field(default_factory=dict)
    # Appended after `raw` so every positional constructor call stays valid.
    # `description` is the original statement text, where `payee` is the
    # source's cleaned merchant name; `txn_type` is the source's type, lowercased.
    description: str = ""
    subcategory: str = ""
    txn_type: str = ""
    # The account this row books against in the household ledger: its import
    # account's mapping there, else the route's default contra. Set by the
    # store's classify paths for a `ledger_account` rule condition; '' elsewhere.
    ledger_account: str = ""
