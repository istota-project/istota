"""The standard CSV: one documented format any bank or card statement can be put into.

UTF-8 (a BOM is accepted), comma-delimited, RFC 4180 quoting, one header row
as the first line. Column names are matched case-insensitively and may come
in any order; ``date``, ``amount``, ``description`` and ``account`` are
required, the rest of ``COLUMNS`` optional, and any other column is ignored
and named in ``ignored_columns``. A negative amount is money leaving the
account, the sign ``NormalizedTransaction.amount`` carries everywhere.

A person, a spreadsheet, the chat assistant or a converter can write one, and
``write_standard_csv`` is the one writer in the tree. Parse errors name a
line and a column and never the cell's value, as Full View's do.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Mapping, TextIO

from .base import (
    NOT_ISO_CURRENCY,
    NormalizedTransaction,
    ParseError,
    account_currency_mismatch,
    read_currency,
    to_cents,
)

SOURCE_NAME = "standard-csv"

REQUIRED = ("date", "amount", "description", "account")
COLUMNS = REQUIRED + (
    "payee", "category", "subcategory", "type", "notes",
    "currency", "reference", "posted_date",
)

_DETECT_LINE_CAP = 64 * 1024
_DETECT_LINE_LIMIT = 20
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_AMOUNT_RE = re.compile(r"[+-]?\d+(?:\.\d{1,2})?")
_CENTS = Decimal("0.01")


class StandardCsvParseError(ValueError):
    """The file is not a standard CSV, or cannot be read at all."""


@dataclass
class StandardCsvParse:
    rows: list[NormalizedTransaction] = field(default_factory=list)
    errors: list[ParseError] = field(default_factory=list)
    renamed_by_fidelity: int = 0
    title: str = ""
    # Header cells outside `COLUMNS`, as the file spells them.
    ignored_columns: list[str] = field(default_factory=list)


def _parse_date(text: str) -> date | None:
    text = text.strip()
    if not _DATE_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_amount(text: str) -> Decimal | None:
    text = text.strip()
    if not _AMOUNT_RE.fullmatch(text):
        return None
    return to_cents(Decimal(text))


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _read_row(
    cells: dict[str, str],
    *,
    require_account: bool = True,
    account_currencies: Mapping[str, str] | None = None,
) -> tuple[NormalizedTransaction | None, list[tuple[str, str]]]:
    """One row's cells by column name, as a transaction or its errors.

    Shared by the parser and the writer, so the writer refuses exactly what
    the parser would report. An error is `(column, message)`; the message
    never holds the cell. With ``require_account`` false an empty account is
    not an error: a conversion keeps its rows that way until the user names
    the account.

    ``account_currencies`` (source account -> the import account's currency,
    set ones only) is given when staging: an empty currency cell takes the
    account's currency, else USD, and a cell naming another currency than a
    set one is an error. Without it an empty cell stays '' (stated nowhere),
    so a converted statement written and read back keeps that.
    """
    errors: list[tuple[str, str]] = []
    txn_date = _parse_date(cells.get("date", ""))
    if txn_date is None:
        errors.append(("date", "Not a date in YYYY-MM-DD form"))
    amount = _parse_amount(cells.get("amount", ""))
    if amount is None:
        errors.append((
            "amount",
            "Not an amount: a signed decimal with at most two places, "
            "no thousands separator and no currency sign",
        ))
    description = _one_line(cells.get("description", ""))
    if not description:
        errors.append(("description", "The description is empty"))
    account = cells.get("account", "").strip()
    if not account:
        if require_account:
            errors.append(("account", "The account is empty"))
    elif "\n" in account or "\r" in account:
        errors.append(("account", "The account must be one line"))
    currency = read_currency(cells.get("currency", ""))
    if currency is None:
        errors.append(("currency", NOT_ISO_CURRENCY))
    elif account_currencies is not None:
        fixed = account_currencies.get(account, "")
        if not currency:
            currency = fixed or "USD"
        elif fixed and currency != fixed:
            errors.append(("currency", account_currency_mismatch(fixed, currency)))
    posted_date = cells.get("posted_date", "").strip()
    if posted_date and _parse_date(posted_date) is None:
        errors.append(("posted_date", "Not a date in YYYY-MM-DD form"))
    if errors:
        return None, errors

    raw = {}
    reference = cells.get("reference", "").strip()
    if reference:
        raw["reference"] = reference
    if posted_date:
        raw["posted_date"] = posted_date
    return NormalizedTransaction(
        date=txn_date,
        amount=amount,
        payee=_one_line(cells.get("payee", "")) or description,
        category=cells.get("category", "").strip(),
        account_name=account,
        notes=_one_line(cells.get("notes", "")),
        raw=raw,
        description=description,
        subcategory=cells.get("subcategory", "").strip(),
        txn_type=cells.get("type", "").strip().lower(),
        currency=currency,
    ), []


def _header_columns(cells: list[str]) -> dict[str, int]:
    """Each known column's index; raises when a required one is missing or doubled."""
    columns: dict[str, int] = {}
    for index, cell in enumerate(cells):
        name = cell.strip().lower()
        if name not in COLUMNS:
            continue
        if name in columns:
            raise StandardCsvParseError(f"The column {name} appears twice in the header")
        columns[name] = index
    missing = [name for name in REQUIRED if name not in columns]
    if missing:
        raise StandardCsvParseError(
            "Not a standard CSV: the header has no " + ", ".join(missing) + " column"
        )
    return columns


def _cells_by_name(cells: list[str], columns: dict[str, int]) -> dict[str, str]:
    return {
        name: cells[index] if index < len(cells) else ""
        for name, index in columns.items()
    }


def _is_blank(cells: list[str]) -> bool:
    return not any(cell.strip() for cell in cells)


def detect_standard_csv(file_path: Path) -> bool:
    """True when the first line is a standard CSV header and the first data
    row's date and amount parse.

    The second half sends a bank export whose header happens to read
    ``Date,Amount,Description,Account`` with ``12/01/2026`` dates to
    conversion, rather than reading it as a standard CSV with every row failing.
    """
    try:
        with open(file_path, encoding="utf-8-sig", newline="") as fh:
            lines = []
            for _ in range(_DETECT_LINE_LIMIT):
                line = fh.readline(_DETECT_LINE_CAP)
                if not line:
                    break
                lines.append(line)
    except (OSError, UnicodeDecodeError):
        return False
    try:
        records = csv.reader(lines)
        header = next(records, None)
        if header is None:
            return False
        columns = _header_columns(header)
        for cells in records:
            if _is_blank(cells):
                continue
            row = _cells_by_name(cells, columns)
            return _parse_date(row["date"]) is not None and _parse_amount(row["amount"]) is not None
    except (csv.Error, StandardCsvParseError):
        return False
    return False


def parse_standard_csv(
    file_path: Path, *, account_currencies: Mapping[str, str] | None = None,
) -> StandardCsvParse:
    """Parse one standard CSV, as staging reads it.

    A blank line is skipped. A row with a bad date, amount, currency or
    posted date, or an empty description or account, goes into ``errors`` by
    line and column and the rest import; so does a row with more non-empty
    cells than the header. A short row reads its missing cells as empty.
    Every row comes back with a currency: its cell's, else its import
    account's from ``account_currencies``, else USD; a cell that differs from
    the import account's currency is an error.
    """
    try:
        with open(file_path, encoding="utf-8-sig", newline="") as fh:
            return _parse(
                fh, default_account="", account_currencies=account_currencies or {},
            )
    except (OSError, UnicodeDecodeError) as exc:
        raise StandardCsvParseError(
            f"Cannot read the file as a standard CSV ({type(exc).__name__})"
        ) from exc


def parse_standard_csv_text(
    text: str, *, default_account: str = "", require_account: bool = True,
) -> StandardCsvParse:
    """Parse standard CSV text, as `parse_standard_csv` parses a file.

    A row whose account cell is empty takes ``default_account``: a converted
    statement that names no account is stored that way until the user names
    one. With ``require_account`` false a row left with no account is read
    rather than reported, as `write_standard_csv` writes it.
    """
    return _parse(
        io.StringIO(text, newline=""),
        default_account=default_account, require_account=require_account,
    )


def _parse(
    fh: TextIO,
    *,
    default_account: str,
    require_account: bool = True,
    account_currencies: Mapping[str, str] | None = None,
) -> StandardCsvParse:
    result = StandardCsvParse()
    try:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header is None:
            raise StandardCsvParseError("Not a standard CSV: the file is empty")
        columns = _header_columns(header)
        result.ignored_columns = [
            cell.strip() for cell in header
            if cell.strip() and cell.strip().lower() not in COLUMNS
        ]
        width = len(header)
        for cells in reader:
            if _is_blank(cells):
                continue
            line = reader.line_num
            if len(cells) > width and any(cell.strip() for cell in cells[width:]):
                result.errors.append(
                    ParseError(line, "", "The row has more cells than the header")
                )
                continue
            by_name = _cells_by_name(cells, columns)
            if default_account and not by_name["account"].strip():
                by_name["account"] = default_account
            txn, errors = _read_row(
                by_name, require_account=require_account,
                account_currencies=account_currencies,
            )
            for column, message in errors:
                result.errors.append(ParseError(line, column, message))
            if txn is not None:
                result.rows.append(txn)
    except csv.Error as exc:
        raise StandardCsvParseError(
            f"Cannot read the file as a standard CSV ({type(exc).__name__})"
        ) from exc
    return result


def _amount_cell(amount) -> str:
    value = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    if value != value.quantize(_CENTS):
        # Left as written, so the row check refuses it rather than rounding.
        return format(value, "f")
    return format(value.quantize(_CENTS), "f")


def _row_cells(txn: NormalizedTransaction) -> dict[str, str]:
    raw = txn.raw or {}
    return {
        "date": txn.date.isoformat(),
        "amount": _amount_cell(txn.amount),
        "description": txn.description,
        "account": txn.account_name,
        # The parser reads an empty payee as the description.
        "payee": txn.payee if txn.payee != txn.description else "",
        "category": txn.category,
        "subcategory": txn.subcategory,
        "type": txn.txn_type,
        "notes": txn.notes,
        "currency": txn.currency,
        "reference": str(raw.get("reference") or ""),
        "posted_date": str(raw.get("posted_date") or ""),
    }


def write_standard_csv(
    rows: Iterable[NormalizedTransaction], out: TextIO, *, require_account: bool = True,
) -> int:
    """Write rows as a standard CSV and answer how many were written.

    Columns go in ``COLUMNS`` order; an optional column empty on every row is
    left out. A row the parser would report as an error raises ``ValueError``
    naming its position and column, and nothing is written. With
    ``require_account`` false an empty account is allowed: a conversion keeps
    its rows that way until the user names the account, and fills it on
    reading (`parse_standard_csv_text`'s ``default_account``).
    """
    table = []
    for number, txn in enumerate(rows, 1):
        cells = _row_cells(txn)
        _txn, errors = _read_row(cells, require_account=require_account)
        if errors:
            column, message = errors[0]
            raise ValueError(f"Row {number} would not read back ({column}: {message})")
        table.append(cells)
    columns = [
        name for name in COLUMNS
        if name in REQUIRED or any(cells[name] for cells in table)
    ]
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(columns)
    for cells in table:
        writer.writerow([cells[name] for name in columns])
    return len(table)
