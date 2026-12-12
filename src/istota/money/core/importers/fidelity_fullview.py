"""Parser for the Fidelity Full View transactions export.

Full View's Spending page exports every aggregated account, Fidelity's and
other institutions', as one CSV: a title row (``"Spending Transactions"``),
the header ``Description,Date,Category,Subcategory,Type,Account,Amount,
Modifications``, the rows, then a glossary and legal footer of single-cell
rows. The file carries no transaction id, so ``source_id`` stays empty and
dedup is the store's job.

A row Fidelity's own rules rewrote has ``Modifications`` set to ``Rule``: its
original statement text is not in the file, and an edit to that rule changes
the description later exports carry. ``renamed_by_fidelity`` counts them so
the preview can say so.

Parse errors name a line and a column and never the cell's value: the value
is financial data and the errors reach a page.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from .base import NormalizedTransaction

SOURCE_NAME = "fidelity-fullview-csv"

_REQUIRED = ("description", "date", "category", "subcategory", "type", "account", "amount")
_HEADER_SEARCH_LINES = 5
_DETECT_LINE_CAP = 64 * 1024

# English month abbreviations by hand: strptime's %b follows LC_TIME.
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_NAMED_DATE_RE = re.compile(r"([A-Za-z]{3})-(\d{1,2})-(\d{4})")
_NUMERIC_DATE_RE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}")
_AMOUNT_RE = re.compile(r"[+-]?\d+(?:\.\d{1,2})?")
_CENTS = Decimal("0.01")


class FullViewParseError(ValueError):
    """The file is not a Full View transactions export, or cannot be read."""


@dataclass(frozen=True)
class ParseError:
    """One row that was not imported. ``line`` is 1-based in the file."""
    line: int
    column: str
    message: str


@dataclass
class FullViewParse:
    rows: list[NormalizedTransaction] = field(default_factory=list)
    errors: list[ParseError] = field(default_factory=list)
    renamed_by_fidelity: int = 0
    title: str = ""


def _is_header(cells: list[str]) -> bool:
    names = {cell.strip().lower() for cell in cells}
    return all(name in names for name in _REQUIRED)


def detect_fidelity_fullview_csv(file_path: Path) -> bool:
    """True when one of the first five lines is the Full View header."""
    try:
        with open(file_path, encoding="utf-8-sig", newline="") as fh:
            for _ in range(_HEADER_SEARCH_LINES):
                line = fh.readline(_DETECT_LINE_CAP)
                if not line:
                    return False
                try:
                    cells = next(csv.reader([line]), [])
                except csv.Error:
                    continue
                if _is_header(cells):
                    return True
    except (OSError, UnicodeDecodeError):
        return False
    return False


def _parse_date(text: str) -> date | None:
    text = text.strip()
    match = _NAMED_DATE_RE.fullmatch(text)
    try:
        if match:
            month = _MONTHS.get(match.group(1).lower())
            if month is None:
                return None
            return date(int(match.group(3)), month, int(match.group(2)))
        if _NUMERIC_DATE_RE.fullmatch(text):
            return datetime.strptime(text, "%m/%d/%Y").date()
    except ValueError:
        return None
    return None


def _parse_amount(text: str) -> Decimal | None:
    """Signed decimal with at most two places; ``(12.34)`` is negative."""
    value = text.replace("$", "").replace(",", "").strip()
    negative = False
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
        if value.startswith(("+", "-")):
            return None
        negative = True
    if not _AMOUNT_RE.fullmatch(value):
        return None
    amount = Decimal(value)
    if negative:
        amount = -amount
    if amount == 0:
        return Decimal("0.00")
    return amount.quantize(_CENTS)


def parse_fidelity_fullview_csv(file_path: Path) -> FullViewParse:
    """Parse one export.

    Rows start after the header, which is searched for in the first five
    records. The first short row holding at most one non-empty cell (the
    ``DATA GLOSSARY:`` footer) ends them. A short row with more is padded when
    only optional cells (``Modifications``) are missing, and otherwise
    reported in ``errors``, as is a row whose date or amount does not parse.
    Amounts are ``Decimal`` with two places.
    """
    result = FullViewParse()
    try:
        with open(file_path, encoding="utf-8-sig", newline="") as fh:
            reader = csv.reader(fh)
            columns = _read_header(reader, result)
            _read_rows(reader, columns, result)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise FullViewParseError(
            f"Cannot read the file as a Fidelity Full View export ({type(exc).__name__})"
        ) from exc
    return result


def _read_header(reader, result: FullViewParse) -> dict[str, int]:
    for _ in range(_HEADER_SEARCH_LINES):
        cells = next(reader, None)
        if cells is None:
            break
        if _is_header(cells):
            columns: dict[str, int] = {}
            for index, cell in enumerate(cells):
                columns.setdefault(cell.strip().lower(), index)
            columns["_width"] = len(cells)
            return columns
        text = " ".join(cell.strip() for cell in cells if cell.strip())
        if text and not result.title:
            result.title = text
    raise FullViewParseError(
        "Not a Fidelity Full View transactions export (no Description, Date, "
        "Category, Subcategory, Type, Account, Amount header in the first lines)"
    )


def _read_rows(reader, columns: dict[str, int], result: FullViewParse) -> None:
    width = columns["_width"]
    modifications_at = columns.get("modifications")
    required_at = {columns[name]: name for name in _REQUIRED}
    for cells in reader:
        line = reader.line_num
        if len(cells) < width:
            if sum(1 for cell in cells if cell.strip()) <= 1:
                break
            missing = sorted(index for index in required_at if index >= len(cells))
            if missing:
                result.errors.append(ParseError(
                    line, required_at[missing[0]].capitalize(),
                    "The row has fewer cells than the header",
                ))
                continue
            # Only optional cells (Modifications) are missing, at the end.
            cells = cells + [""] * (width - len(cells))
        if len(cells) > width:
            if any(cell.strip() for cell in cells[width:]):
                result.errors.append(
                    ParseError(line, "", "The row has more cells than the header")
                )
                continue
            cells = cells[:width]

        def cell(name: str) -> str:
            return cells[columns[name]]

        txn_date = _parse_date(cell("date"))
        amount = _parse_amount(cell("amount"))
        if txn_date is None:
            result.errors.append(ParseError(line, "Date", "Not a date this export uses"))
        if amount is None:
            result.errors.append(ParseError(line, "Amount", "Not an amount"))
        if txn_date is None or amount is None:
            continue

        modifications = cells[modifications_at].strip() if modifications_at is not None else ""
        if modifications.lower() == "rule":
            result.renamed_by_fidelity += 1
        description = " ".join(cell("description").split())
        result.rows.append(NormalizedTransaction(
            date=txn_date,
            amount=amount,
            payee=description,
            category=cell("category").strip(),
            account_name=cell("account"),
            raw={"modifications": modifications},
            description=description,
            subcategory=cell("subcategory").strip(),
            txn_type=cell("type").strip().lower(),
        ))
