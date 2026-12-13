"""Synthetic bank and card statement files, for the conversion tests.

Delimited exports in the dialects banks write: title lines above the header,
semicolons and decimal commas, split debit and credit columns, a type column
carrying the sign, footer rows, a running balance. Each dialect comes with the
layout that reads it, as the model would write it. Every bank, merchant,
account and figure here is invented; a real statement never goes into the
repository.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path


@dataclass
class Line:
    """One transaction as the account saw it: money in is positive."""
    date: date
    description: str
    amount: Decimal
    balance: Decimal | None = None


def sample_lines(opening: Decimal = Decimal("1200.00")) -> list[Line]:
    """Five lines, oldest first, with the running balance after each.

    Every day is 12 or under, so day-first and month-first readings both parse.
    """
    entries = [
        (date(2026, 11, 2), "Riverside Coffee 123", Decimal("-4.50")),
        (date(2026, 11, 3), "Example Grocer, Main St", Decimal("-1021.07")),
        (date(2026, 11, 5), "Payroll Example Inc", Decimal("2450.00")),
        (date(2026, 11, 9), 'Hilltop "Hardware"', Decimal("-48.10")),
        (date(2026, 11, 11), "Corner Bakery Example", Decimal("-12.34")),
    ]
    lines = []
    balance = opening
    for day, description, amount in entries:
        balance += amount
        lines.append(Line(day, description, amount, balance))
    return lines


def delimited(
    header: list[str],
    rows: list[list[str]],
    *,
    title: tuple[str, ...] = (),
    footer: tuple[str, ...] = (),
    delimiter: str = ",",
    line_terminator: str = "\r\n",
) -> str:
    """A delimited export's text: title lines (one cell each, an empty string
    a blank line), the header, the rows and footer lines."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=delimiter, lineterminator=line_terminator)
    for text in title:
        writer.writerow([text] if text else [])
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    for text in footer:
        writer.writerow([text] if text else [])
    return buffer.getvalue()


def write(path: Path, text: str, *, encoding: str = "utf-8", bom: bool = False) -> Path:
    data = text.encode(encoding)
    if bom:
        data = b"\xef\xbb\xbf" + data
    path.write_bytes(data)
    return path


def _us_amount(value: Decimal) -> str:
    return f"{value:,.2f}"


def _euro_amount(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".")


# -- A checking account: title lines, US dates, a signed amount, a balance ----

CHECKING_TITLE = ("Example Bank", "Everyday Checking ...0042", "")
CHECKING_HEADER = ["Date", "Description", "Amount", "Balance"]


def checking_csv(
    lines: list[Line] | None = None,
    *,
    title: tuple[str, ...] = CHECKING_TITLE,
    newest_first: bool = False,
    footer: tuple[str, ...] = (),
) -> str:
    lines = sample_lines() if lines is None else lines
    ordered = list(reversed(lines)) if newest_first else lines
    rows = [
        [line.date.strftime("%m/%d/%Y"), line.description, _us_amount(line.amount),
         _us_amount(line.balance) if line.balance is not None else ""]
        for line in ordered
    ]
    return delimited(CHECKING_HEADER, rows, title=title, footer=footer)


def checking_layout(header_line: int = 4, **overrides) -> dict:
    layout = {
        "version": 1,
        "encoding": "utf-8-sig",
        "delimiter": ",",
        "header_line": header_line,
        "data_ends": "first_short_row",
        "date": {"column": "Date", "format": "%m/%d/%Y"},
        "description": {"columns": ["Description"]},
        "amount": {"mode": "signed", "column": "Amount", "negate": False},
        "balance": {"column": "Balance"},
        "decimal": ".",
        "thousands": ",",
    }
    layout.update(overrides)
    return layout


# -- A card: charges positive, a post date, a category, a footer -------------

CARD_HEADER = ["Transaction Date", "Post Date", "Description", "Category", "Type", "Amount"]
CARD_FOOTER = ("Total charges this period", "Example Card Services")


def card_csv(lines: list[Line] | None = None, *, footer: tuple[str, ...] = CARD_FOOTER) -> str:
    lines = sample_lines() if lines is None else lines
    rows = [
        [line.date.strftime("%m/%d/%Y"), line.date.strftime("%m/%d/%Y"), line.description,
         "Shopping", "Sale" if line.amount < 0 else "Payment", f"{-line.amount:.2f}"]
        for line in lines
    ]
    return delimited(CARD_HEADER, rows, footer=footer)


def card_layout(**overrides) -> dict:
    layout = {
        "version": 1,
        "encoding": "utf-8-sig",
        "delimiter": ",",
        "header_line": 1,
        "data_ends": "first_short_row",
        "date": {"column": "Transaction Date", "format": "%m/%d/%Y"},
        "posted_date": {"column": "Post Date", "format": "%m/%d/%Y"},
        "description": {"columns": ["Description"]},
        "amount": {"mode": "signed", "column": "Amount", "negate": True},
        "category": {"column": "Category"},
        "type": {"column": "Type"},
        "decimal": ".",
        "thousands": ",",
    }
    layout.update(overrides)
    return layout


# -- Semicolons, decimal commas, day-first dates -----------------------------

EURO_HEADER = ["Booking date", "Text", "Amount", "Currency"]


def euro_csv(lines: list[Line] | None = None, *, currency: str = "USD") -> str:
    lines = sample_lines() if lines is None else lines
    rows = [
        [line.date.strftime("%d.%m.%Y"), line.description, _euro_amount(line.amount), currency]
        for line in lines
    ]
    return delimited(EURO_HEADER, rows, delimiter=";")


def euro_layout(**overrides) -> dict:
    layout = {
        "version": 1,
        "encoding": "utf-8-sig",
        "delimiter": ";",
        "header_line": 1,
        "data_ends": "eof",
        "date": {"column": "Booking date", "format": "%d.%m.%Y"},
        "description": {"columns": ["Text"]},
        "amount": {"mode": "signed", "column": "Amount"},
        "currency": {"column": "Currency"},
        "decimal": ",",
        "thousands": ".",
    }
    layout.update(overrides)
    return layout


# -- Withdrawals and deposits in two columns ---------------------------------

SPLIT_HEADER = ["Date", "Description", "Memo", "Withdrawals", "Deposits", "Balance"]


def split_csv(lines: list[Line] | None = None) -> str:
    lines = sample_lines() if lines is None else lines
    rows = [
        [line.date.isoformat(), line.description, "ref 0042",
         _us_amount(-line.amount) if line.amount < 0 else "",
         _us_amount(line.amount) if line.amount > 0 else "",
         _us_amount(line.balance) if line.balance is not None else ""]
        for line in lines
    ]
    return delimited(SPLIT_HEADER, rows)


def split_layout(**overrides) -> dict:
    layout = {
        "version": 1,
        "encoding": "utf-8-sig",
        "delimiter": ",",
        "header_line": 1,
        "data_ends": "first_blank_row",
        "date": {"column": "Date", "format": "%Y-%m-%d"},
        "description": {"columns": ["Description", "Memo"]},
        "amount": {"mode": "split", "debit": "Withdrawals", "credit": "Deposits"},
        "balance": {"column": "Balance"},
        "decimal": ".",
        "thousands": ",",
    }
    layout.update(overrides)
    return layout


# -- An absolute amount signed by a type column, tab-separated ---------------

TYPED_HEADER = ["Posted", "Payee", "Type", "Amount", "Account"]
TYPED_ACCOUNTS = ("Example Savings 7710", "Example Checking 0042")


def typed_tsv(lines: list[Line] | None = None) -> str:
    lines = sample_lines() if lines is None else lines
    rows = [
        [line.date.strftime("%b %d, %Y"), line.description,
         "DEBIT" if line.amount < 0 else "CREDIT", f"{abs(line.amount):.2f}",
         TYPED_ACCOUNTS[index % 2]]
        for index, line in enumerate(lines)
    ]
    return delimited(TYPED_HEADER, rows, delimiter="\t")


def typed_layout(**overrides) -> dict:
    layout = {
        "version": 1,
        "encoding": "utf-8-sig",
        "delimiter": "\t",
        "header_line": 1,
        "data_ends": "eof",
        "date": {"column": "Posted", "format": "%b %d, %Y"},
        "description": {"columns": ["Payee"]},
        "amount": {
            "mode": "type_signed", "column": "Amount", "type_column": "Type",
            "debit_values": ["debit"],
        },
        "account": {"column": "Account"},
        "decimal": ".",
        "thousands": "",
    }
    layout.update(overrides)
    return layout
