"""Layouts: how to read one delimited statement export.

A layout is a small, closed description of a CSV or TSV file: which line is
the header, which column is the date and how dates are written, how the
amount is signed, where the rows end. The model writes one for a file it has
not seen; the code here applies it to every row, so no amount or date ever
comes from the model. A layout is saved under the file's header signature,
so the next export from the same bank converts with no model call.

`validate_layout` accepts exactly the fields below and nothing else.
`LayoutError` messages name a field, never a header cell or a value, and a
`ParseError` names a line and a header cell, never the cell's value.

`header_line` counts records as the `csv` module reads them, which is the
file's line number unless a quoted cell above the header holds a line break.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from istota.money.core.importers.base import (
    MONTHS,
    NOT_ISO_CURRENCY,
    NormalizedTransaction,
    ParseError,
    read_currency,
    to_cents,
)

from .result import ConversionError, ConvertResult, summary_checks

ENCODINGS = ("utf-8-sig", "utf-16", "cp1252")
DELIMITERS = (",", ";", "\t", "|")
DATA_ENDS = ("eof", "first_blank_row", "first_short_row")
DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d",
    "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y",
    "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%d.%m.%Y", "%d.%m.%y",
    "%b %d, %Y", "%d %b %Y", "%b-%d-%Y", "%d-%b-%Y",
)
# (decimal point, thousands separator); "" is no separator.
NUMBER_STYLES = ((".", ","), (",", "."), (".", ""), (",", " "))
AMOUNT_MODES = ("signed", "split", "type_signed")

MAX_HEADER_LINE = 20
MAX_CONVERTED_ROWS = 20_000
MAX_DESCRIPTION_COLUMNS = 3
MAX_DEBIT_VALUES = 20
SNIFF_BYTES = 8 * 1024
# Records read to find the header: the first 20 lines and ten after them.
HEAD_RECORDS = MAX_HEADER_LINE + 10
_HEADER_LOOKAHEAD = 10

_REQUIRED_FIELDS = (
    "version", "encoding", "delimiter", "header_line", "data_ends",
    "date", "description", "amount", "decimal", "thousands",
)
_COLUMN_FIELDS = ("payee", "category", "type", "account", "reference", "balance", "currency")
_OPTIONAL_FIELDS = ("posted_date",) + _COLUMN_FIELDS
_AMOUNT_KEYS = {
    "signed": ({"mode", "column"}, {"negate"}),
    "split": ({"mode", "debit", "credit"}, set()),
    "type_signed": ({"mode", "column", "type_column", "debit_values"}, {"negate"}),
}

# A day-month or month-day format, and the same format the other way round:
# a date that fails one and reads under the other means the layout has the
# order wrong.
_SWAPPED = {
    "%m/%d/%Y": "%d/%m/%Y", "%m/%d/%y": "%d/%m/%y", "%m-%d-%Y": "%d-%m-%Y",
    "%d/%m/%Y": "%m/%d/%Y", "%d/%m/%y": "%m/%d/%y", "%d-%m-%Y": "%m-%d-%Y",
    "%d.%m.%Y": "%m.%d.%Y", "%d.%m.%y": "%m.%d.%y",
}
# Formats with a month name, read by hand: (pattern, group order).
_NAMED_FORMATS = {
    "%b %d, %Y": (re.compile(r"([A-Za-z]{3}) (\d{1,2}), (\d{4})"), "mdy"),
    "%d %b %Y": (re.compile(r"(\d{1,2}) ([A-Za-z]{3}) (\d{4})"), "dmy"),
    "%b-%d-%Y": (re.compile(r"([A-Za-z]{3})-(\d{1,2})-(\d{4})"), "mdy"),
    "%d-%b-%Y": (re.compile(r"(\d{1,2})-([A-Za-z]{3})-(\d{4})"), "dmy"),
}
_NUMERIC_DATE_RE = re.compile(r"[\d/.\-]+")
_CURRENCY_RE = re.compile(r"[$€\xa3]|usd", re.IGNORECASE)
# No two adjacent parts may take the same space, or a run of spaces backtracks
# quadratically.
_NUMBERISH_RE = re.compile(
    r"[(+\-]?\s*(?:(?:[$€\xa3]|usd)\s*)?[+\-]?\d[\d.,]*(?:\s[\d.,]+)*\)?-?(?:\s*usd)?", re.I
)
_MAX_VALUE_CHARS = 64
_BINARY_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
_SPACES = "   "
_CENTS = Decimal("0.01")


def _number_pattern(decimal_point: str, thousands: str) -> re.Pattern:
    point = re.escape(decimal_point)
    plain = rf"\d+(?:{point}\d+)?"
    if not thousands:
        return re.compile(plain)
    separator = f"[{_SPACES}]" if thousands == " " else re.escape(thousands)
    grouped = rf"\d{{1,3}}(?:{separator}\d{{3}})+(?:{point}\d+)?"
    return re.compile(rf"(?:{grouped}|{plain})")


_NUMBER_PATTERNS = {style: _number_pattern(*style) for style in NUMBER_STYLES}


class LayoutError(ValueError):
    """A layout that does not describe the file. The message names the field."""


@dataclass(frozen=True)
class TextFile:
    """A decoded delimited file: the encoding it was read with, the delimiter
    detected, and the text. `sheet` is a spreadsheet's rows written out as
    CSV (`xlsx.read_xlsx`): its delimiter is fixed, not the file's."""
    encoding: str
    delimiter: str
    text: str
    sheet: bool = False


@dataclass(frozen=True)
class DateColumn:
    column: str
    format: str


@dataclass(frozen=True)
class Amount:
    mode: str
    column: str = ""
    negate: bool = False
    debit: str = ""
    credit: str = ""
    type_column: str = ""
    debit_values: tuple[str, ...] = ()


@dataclass(frozen=True)
class Layout:
    encoding: str
    delimiter: str
    header_line: int
    data_ends: str
    date: DateColumn
    description: tuple[str, ...]
    amount: Amount
    decimal: str
    thousands: str
    posted_date: DateColumn | None = None
    payee: str | None = None
    category: str | None = None
    txn_type: str | None = None
    account: str | None = None
    reference: str | None = None
    balance: str | None = None
    currency: str | None = None
    version: int = 1


# -----------------------------------------------------------------------------
# Reading the text
# -----------------------------------------------------------------------------


def _decode(data: bytes) -> tuple[str, str] | None:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif data.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    else:
        try:
            data.decode("utf-8")
            encoding = "utf-8-sig"
        except UnicodeDecodeError:
            encoding = "cp1252"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError:
        return None
    if _BINARY_RE.search(text):
        return None
    return encoding, text


def read_records(text: str, delimiter: str, limit: int | None = None) -> list[tuple[int, list[str]]]:
    """`(line, cells)` per record, `line` being the last physical line the record took."""
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    records: list[tuple[int, list[str]]] = []
    try:
        for cells in reader:
            records.append((reader.line_num, cells))
            if limit is not None and len(records) >= limit:
                break
    except csv.Error as exc:
        raise ConversionError(
            f"Cannot read the file as delimited text ({type(exc).__name__})"
        ) from exc
    return records


def _modal_width(records: list[list[str]]) -> int:
    widths = [len(cells) for cells in records if any(cell.strip() for cell in cells)]
    if not widths:
        return 0
    return Counter(widths).most_common(1)[0][0]


def _sample(text: str) -> str:
    sample = text[:SNIFF_BYTES]
    if len(text) > SNIFF_BYTES and "\n" in sample:
        sample = sample[:sample.rindex("\n") + 1]
    return sample


def _sniffed_delimiter(sample: str) -> str | None:
    try:
        found = csv.Sniffer().sniff(sample, delimiters="".join(DELIMITERS)).delimiter
    except csv.Error:
        return None
    return found if found in DELIMITERS else None


def _counted_delimiter(sample: str) -> str | None:
    """The delimiter that splits the most sampled lines into the same number
    of cells, two or more: the fallback when `csv.Sniffer` gives up."""
    best, best_lines = None, 0
    for delimiter in DELIMITERS:
        try:
            records = [cells for _line, cells in read_records(sample, delimiter, HEAD_RECORDS)]
        except ConversionError:
            continue
        width = _modal_width(records)
        lines = sum(1 for cells in records if len(cells) == width)
        if width >= 2 and lines > best_lines:
            best, best_lines = delimiter, lines
    return best


def sniff_text(data: bytes) -> TextFile | None:
    """The file as delimited text, or None when it is not: it does not
    decode, holds control characters, or splits into fewer than two columns.

    The encoding is decided here and nowhere else: a BOM names UTF-16 or
    UTF-8, valid UTF-8 is UTF-8, anything else is cp1252.
    """
    decoded = _decode(data)
    if decoded is None:
        return None
    encoding, text = decoded
    sample = _sample(text)
    for delimiter in (_sniffed_delimiter(sample), _counted_delimiter(sample)):
        if delimiter is None:
            continue
        try:
            records = [cells for _line, cells in read_records(sample, delimiter, HEAD_RECORDS)]
        except ConversionError:
            continue
        if _modal_width(records) >= 2:
            return TextFile(encoding=encoding, delimiter=delimiter, text=text)
    return None


def _looks_like_value(cell: str) -> bool:
    text = cell.strip()
    if not text or len(text) > _MAX_VALUE_CHARS:
        return False
    if _NUMBERISH_RE.fullmatch(text):
        return True
    return any(parse_date(text, fmt) is not None for fmt in DATE_FORMATS)


def guess_header_line(records: list[list[str]]) -> int | None:
    """The 1-based header record, found without a model, or None.

    The first record among the first 20 whose cell count is the most common
    count of the ten non-blank records after it, with at least two filled
    cells and none that reads as a number or a date.
    """
    filled = [
        (index, cells) for index, cells in enumerate(records[:HEAD_RECORDS])
        if any(cell.strip() for cell in cells)
    ]
    for position, (index, cells) in enumerate(filled):
        if index >= MAX_HEADER_LINE:
            break
        following = [len(c) for _i, c in filled[position + 1:position + 1 + _HEADER_LOOKAHEAD]]
        if not following:
            break
        width = Counter(following).most_common(1)[0][0]
        if len(cells) != width or sum(1 for cell in cells if cell.strip()) < 2:
            continue
        if any(_looks_like_value(cell) for cell in cells):
            continue
        return index + 1
    return None


def signature(delimiter: str, header: list[str]) -> str:
    """What a saved layout is found by: the delimiter and the header's cells."""
    cells = [cell.strip().lower() for cell in header]
    return hashlib.sha256(json.dumps([delimiter, cells]).encode("utf-8")).hexdigest()


def file_signature(text_file: TextFile, delimiter: str, header: list[str]) -> str:
    """The signature a file's layout is saved under. A spreadsheet's stands in
    `xlsx` for the delimiter, so a CSV export with the same header, whose
    dates and amounts are written differently, keeps a layout of its own."""
    return signature("xlsx" if text_file.sheet else delimiter, header)


def resolve_column(header: list[str], name: str) -> int | None:
    """A column's index: the trimmed name exactly, else ignoring case."""
    wanted = name.strip()
    cells = [cell.strip() for cell in header]
    if wanted in cells:
        return cells.index(wanted)
    folded = [cell.casefold() for cell in cells]
    if wanted.casefold() in folded:
        return folded.index(wanted.casefold())
    return None


# -----------------------------------------------------------------------------
# Cells
# -----------------------------------------------------------------------------


def parse_date(text: str, fmt: str) -> date | None:
    """One cell read with one declared format, never guessed per value."""
    text = text.strip()
    named = _NAMED_FORMATS.get(fmt)
    if named is not None:
        pattern, order = named
        match = pattern.fullmatch(text)
        if match is None:
            return None
        if order == "mdy":
            month_name, day, year = match.groups()
        else:
            day, month_name, year = match.groups()
        month = MONTHS.get(month_name.lower())
        if month is None:
            return None
        try:
            return date(int(year), month, int(day))
        except ValueError:
            return None
    if not _NUMERIC_DATE_RE.fullmatch(text):
        return None
    try:
        return datetime.strptime(text, fmt).date()
    except ValueError:
        return None


def parse_amount(text: str, decimal_point: str = ".", thousands: str = ",") -> Decimal | None:
    """A signed amount in whole cents, or None.

    Parentheses, a leading minus or a trailing minus make it negative (one of
    them, not two); `$`, `€`, `£` and `USD` are dropped.
    """
    value = text.strip()
    signs = 0
    negative = False
    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()
        signs += 1
        negative = True
    value = _CURRENCY_RE.sub("", value).strip()
    if value.endswith("-"):
        value = value[:-1].strip()
        signs += 1
        negative = True
    if value[:1] in ("-", "+"):
        signs += 1
        negative = negative or value[0] == "-"
        value = _CURRENCY_RE.sub("", value[1:]).strip()
    if signs > 1 or not value:
        return None
    pattern = _NUMBER_PATTERNS.get((decimal_point, thousands))
    if pattern is None or not pattern.fullmatch(value):
        return None
    if thousands:
        for space in (_SPACES if thousands == " " else thousands):
            value = value.replace(space, "")
    value = value.replace(decimal_point, ".")
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    cents = to_cents(-amount if negative else amount)
    if cents is None or abs(cents) != amount:
        return None
    return cents


# -----------------------------------------------------------------------------
# Validation
# -----------------------------------------------------------------------------


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _closed(value, field: str, required: set[str], optional: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise LayoutError(f"The {field} field is not an object")
    unknown = set(value) - required - optional
    if unknown:
        raise LayoutError(f"The {field} field has a key it does not take")
    missing = required - set(value)
    if missing:
        raise LayoutError(f"The {field} field is missing a key it needs")
    return value


def _column_name(value, field: str, header: list[str] | None) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise LayoutError(f"The {field} column is not a column name")
    if header is not None and resolve_column(header, value) is None:
        raise LayoutError(f"The {field} column is not in the header")
    return value.strip()


def _column_ref(value, field: str, header: list[str] | None) -> str | None:
    if value is None:
        return None
    return _column_name(_closed(value, field, {"column"})["column"], field, header)


def _date_column(value, field: str, header: list[str] | None) -> DateColumn:
    value = _closed(value, field, {"column", "format"})
    if value["format"] not in DATE_FORMATS:
        raise LayoutError(f"The {field} format is not a date format Istota reads")
    return DateColumn(_column_name(value["column"], field, header), value["format"])


def _amount(value, header: list[str] | None) -> Amount:
    if not isinstance(value, dict) or value.get("mode") not in AMOUNT_MODES:
        raise LayoutError("The amount field needs a mode: signed, split or type_signed")
    mode = value["mode"]
    required, optional = _AMOUNT_KEYS[mode]
    _closed(value, "amount", required, optional)
    negate = value.get("negate", False)
    if not isinstance(negate, bool):
        raise LayoutError("The amount field's negate is not true or false")
    if mode == "signed":
        return Amount(mode, column=_column_name(value["column"], "amount", header), negate=negate)
    if mode == "split":
        debit = _column_name(value["debit"], "amount debit", header)
        credit = _column_name(value["credit"], "amount credit", header)
        if debit.casefold() == credit.casefold():
            raise LayoutError("The amount field's debit and credit are the same column")
        return Amount(mode, debit=debit, credit=credit)
    values = value["debit_values"]
    if (
        not isinstance(values, list) or not 1 <= len(values) <= MAX_DEBIT_VALUES
        or not all(isinstance(v, str) and v.strip() and len(v) <= 80 for v in values)
    ):
        raise LayoutError("The amount field's debit_values is not a list of type names")
    return Amount(
        mode,
        column=_column_name(value["column"], "amount", header),
        type_column=_column_name(value["type_column"], "amount type", header),
        debit_values=tuple(v.strip() for v in values),
        negate=negate,
    )


def validate_layout(data, header: list[str] | None) -> Layout:
    """A layout from its JSON form, checked field by field.

    With a header, every column must be in it. With None only the structure
    is checked: a saved layout read back to flip it, with no file in hand.
    """
    if not isinstance(data, dict):
        raise LayoutError("The layout is not an object")
    if set(data) - set(_REQUIRED_FIELDS) - set(_OPTIONAL_FIELDS):
        raise LayoutError("Unknown layout field")
    for name in _REQUIRED_FIELDS:
        if name not in data:
            raise LayoutError(f"The layout has no {name} field")
    if data["version"] != 1 or not _is_int(data["version"]):
        raise LayoutError("The version field is not 1")
    if data["encoding"] not in ENCODINGS:
        raise LayoutError("The encoding field is not one Istota reads")
    if data["delimiter"] not in DELIMITERS:
        raise LayoutError("The delimiter field is not a comma, semicolon, tab or bar")
    if not _is_int(data["header_line"]) or not 1 <= data["header_line"] <= MAX_HEADER_LINE:
        raise LayoutError(f"The header_line field is not a line from 1 to {MAX_HEADER_LINE}")
    if data["data_ends"] not in DATA_ENDS:
        raise LayoutError("The data_ends field is not eof, first_blank_row or first_short_row")
    style = (data["decimal"], data["thousands"])
    if style not in NUMBER_STYLES:
        raise LayoutError("The decimal and thousands fields are not a number style Istota reads")
    description = _closed(data["description"], "description", {"columns"})["columns"]
    if not isinstance(description, list) or not 1 <= len(description) <= MAX_DESCRIPTION_COLUMNS:
        raise LayoutError(
            f"The description field needs 1 to {MAX_DESCRIPTION_COLUMNS} columns"
        )
    posted = data.get("posted_date")
    columns = {name: _column_ref(data.get(name), name, header) for name in _COLUMN_FIELDS}
    return Layout(
        version=1,
        encoding=data["encoding"],
        delimiter=data["delimiter"],
        header_line=data["header_line"],
        data_ends=data["data_ends"],
        date=_date_column(data["date"], "date", header),
        posted_date=_date_column(posted, "posted_date", header) if posted is not None else None,
        description=tuple(_column_name(c, "description", header) for c in description),
        amount=_amount(data["amount"], header),
        decimal=data["decimal"],
        thousands=data["thousands"],
        payee=columns["payee"],
        category=columns["category"],
        txn_type=columns["type"],
        account=columns["account"],
        reference=columns["reference"],
        balance=columns["balance"],
        currency=columns["currency"],
    )


def _amount_dict(amount: Amount) -> dict:
    if amount.mode == "signed":
        return {"mode": "signed", "column": amount.column, "negate": amount.negate}
    if amount.mode == "split":
        return {"mode": "split", "debit": amount.debit, "credit": amount.credit}
    return {
        "mode": "type_signed", "column": amount.column, "type_column": amount.type_column,
        "debit_values": list(amount.debit_values), "negate": amount.negate,
    }


def layout_to_dict(layout: Layout) -> dict:
    def ref(name: str | None) -> dict | None:
        return {"column": name} if name is not None else None

    posted = layout.posted_date
    return {
        "version": layout.version,
        "encoding": layout.encoding,
        "delimiter": layout.delimiter,
        "header_line": layout.header_line,
        "data_ends": layout.data_ends,
        "date": {"column": layout.date.column, "format": layout.date.format},
        "posted_date": {"column": posted.column, "format": posted.format} if posted else None,
        "description": {"columns": list(layout.description)},
        "payee": ref(layout.payee),
        "amount": _amount_dict(layout.amount),
        "category": ref(layout.category),
        "type": ref(layout.txn_type),
        "account": ref(layout.account),
        "reference": ref(layout.reference),
        "balance": ref(layout.balance),
        "currency": ref(layout.currency),
        "decimal": layout.decimal,
        "thousands": layout.thousands,
    }


def layout_to_json(layout: Layout) -> str:
    return json.dumps(layout_to_dict(layout), ensure_ascii=False)


def flip(layout: Layout) -> Layout:
    """The same layout reading every amount the other way round."""
    amount = layout.amount
    if amount.mode == "split":
        return replace(layout, amount=replace(amount, debit=amount.credit, credit=amount.debit))
    return replace(layout, amount=replace(amount, negate=not amount.negate))


# -----------------------------------------------------------------------------
# Applying a layout
# -----------------------------------------------------------------------------


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _indexes(layout: Layout, header: list[str]) -> dict[str, int]:
    names = {
        "date": layout.date.column,
        "posted_date": layout.posted_date.column if layout.posted_date else None,
        "payee": layout.payee,
        "category": layout.category,
        "type": layout.txn_type,
        "account": layout.account,
        "reference": layout.reference,
        "balance": layout.balance,
        "currency": layout.currency,
        "amount": layout.amount.column or None,
        "debit": layout.amount.debit or None,
        "credit": layout.amount.credit or None,
        "type_column": layout.amount.type_column or None,
    }
    for number, name in enumerate(layout.description):
        names[f"description{number}"] = name
    indexes: dict[str, int] = {}
    for key, name in names.items():
        if name is None:
            continue
        index = resolve_column(header, name)
        if index is None:
            raise LayoutError(f"The {key.rstrip('0123456789')} column is not in the header")
        indexes[key] = index
    return indexes


def _row_amount(cells, at, layout, header) -> tuple[Decimal | None, str]:
    """The row's amount, or None and the header cell to blame."""
    amount = layout.amount
    style = (layout.decimal, layout.thousands)
    if amount.mode == "split":
        debit_text = cells[at["debit"]].strip()
        credit_text = cells[at["credit"]].strip()
        debit = parse_amount(debit_text, *style) if debit_text else Decimal("0.00")
        credit = parse_amount(credit_text, *style) if credit_text else Decimal("0.00")
        if debit is None:
            return None, header[at["debit"]].strip()
        if credit is None:
            return None, header[at["credit"]].strip()
        # A bank that writes 0.00 in the unused column fills both cells.
        if (debit and credit) or not (debit_text or credit_text):
            return None, header[at["debit"]].strip()
        return abs(credit) - abs(debit), ""
    value = parse_amount(cells[at["amount"]], *style)
    if value is None:
        return None, header[at["amount"]].strip()
    if amount.mode == "type_signed":
        kind = cells[at["type_column"]].strip().casefold()
        value = abs(value)
        if kind in {name.casefold() for name in amount.debit_values}:
            value = -value
    if amount.negate:
        value = -value
    return (value if value else Decimal("0.00")), ""


def _contradicts(text: str, fmt: str) -> bool:
    swapped = _SWAPPED.get(fmt)
    return swapped is not None and parse_date(text, swapped) is not None


def _read_row(cells, at, layout, header, line):
    """One data row as a transaction, its errors and its balance cell."""
    errors: list[ParseError] = []

    def name(key: str) -> str:
        return header[at[key]].strip()

    date_text = cells[at["date"]]
    txn_date = parse_date(date_text, layout.date.format)
    if txn_date is None:
        if _contradicts(date_text, layout.date.format):
            raise LayoutError(
                "The date format does not fit this file: some dates have a month over 12"
            )
        errors.append(ParseError(line, name("date"), "Not a date in the layout's format"))
    amount, blame = _row_amount(cells, at, layout, header)
    if amount is None:
        errors.append(ParseError(line, blame, "Not an amount"))
    parts = [_one_line(cells[at[f"description{n}"]]) for n in range(len(layout.description))]
    description = " ".join(part for part in parts if part)
    if not description:
        errors.append(ParseError(line, name("description0"), "The description is empty"))
    account = ""
    if "account" in at:
        account = _one_line(cells[at["account"]])
        if not account:
            errors.append(ParseError(line, name("account"), "The account is empty"))
    # '' when the file names none: staging gives the row its import account's.
    currency = ""
    if "currency" in at:
        currency = read_currency(cells[at["currency"]])
        if currency is None:
            errors.append(ParseError(line, name("currency"), NOT_ISO_CURRENCY))
    posted = None
    if "posted_date" in at and cells[at["posted_date"]].strip():
        posted = parse_date(cells[at["posted_date"]], layout.posted_date.format)
        if posted is None:
            errors.append(
                ParseError(line, name("posted_date"), "Not a date in the layout's format")
            )
    balance = None
    if "balance" in at:
        balance = parse_amount(cells[at["balance"]], layout.decimal, layout.thousands)
    if errors:
        return None, errors, None

    def cell(key: str) -> str:
        return cells[at[key]].strip() if key in at else ""

    raw = {}
    if cell("reference"):
        raw["reference"] = cell("reference")
    if posted is not None:
        raw["posted_date"] = posted.isoformat()
    payee = _one_line(cell("payee"))
    txn = NormalizedTransaction(
        date=txn_date,
        amount=amount,
        payee=payee or description,
        category=cell("category"),
        account_name=account,
        raw=raw,
        description=description,
        txn_type=cell("type").lower(),
        currency=currency,
    )
    return txn, [], balance


def balance_check(rows: list[NormalizedTransaction], balances: list[Decimal | None]) -> str:
    """Do the running balances agree with the amounts, and which way round?

    `consistent` when every step between consecutive balances is the row's
    amount, with the file oldest first or newest first; `reversed` when every
    step is the amount's negation (the layout's sign is wrong); `inconsistent`
    otherwise; `unavailable` under three rows or with a balance missing.
    """
    if len(rows) < 3 or len(balances) != len(rows) or any(b is None for b in balances):
        return "unavailable"
    amounts = [Decimal(str(row.amount)) for row in rows]
    oldest_first = (
        [balances[i] - balances[i - 1] for i in range(1, len(rows))], amounts[1:],
    )
    newest_first = (
        [balances[i - 1] - balances[i] for i in range(1, len(rows))], amounts[:-1],
    )
    for steps, expected in (oldest_first, newest_first):
        if all(step == amount for step, amount in zip(steps, expected)):
            return "consistent"
    for steps, expected in (oldest_first, newest_first):
        if all(step == -amount for step, amount in zip(steps, expected)):
            return "reversed"
    return "inconsistent"


def _date_order_warning(layout: Layout, rows: list[NormalizedTransaction]) -> str | None:
    fmt = layout.date.format
    if fmt not in _SWAPPED or not rows or any(row.date.day > 12 for row in rows):
        return None
    reading = "month-first" if fmt.startswith("%m") else "day-first"
    return f"Dates could be read day-first or month-first; read as {reading}"


def apply_layout(text_file: TextFile, layout: Layout) -> ConvertResult:
    """Every data row of the file, read with the layout.

    Raises `LayoutError` when the layout does not fit the file at all (a
    column missing from its header, dates in the other day-month order) and
    `ConversionError` past `MAX_CONVERTED_ROWS` data rows. A row that does
    not read goes into `errors` by line and column and the rest are kept.
    """
    reader = csv.reader(io.StringIO(text_file.text, newline=""), delimiter=layout.delimiter)
    rows: list[NormalizedTransaction] = []
    errors: list[ParseError] = []
    balances: list[Decimal | None] = []
    try:
        header = None
        for number, cells in enumerate(reader, 1):
            if number == layout.header_line:
                header = cells
                break
        if header is None:
            raise LayoutError("The header_line field is past the end of the file")
        at = _indexes(layout, header)
        width = len(header)
        data_rows = 0
        for cells in reader:
            line = reader.line_num
            filled = sum(1 for cell in cells if cell.strip())
            if filled <= 1:
                if layout.data_ends == "first_short_row":
                    break
                if filled == 0 and layout.data_ends == "first_blank_row":
                    break
                continue
            data_rows += 1
            if data_rows > MAX_CONVERTED_ROWS:
                raise ConversionError(
                    f"This file has more than {MAX_CONVERTED_ROWS:,} rows; "
                    "split it into smaller files"
                )
            if len(cells) > width:
                if any(cell.strip() for cell in cells[width:]):
                    errors.append(ParseError(line, "", "The row has more cells than the header"))
                    continue
                cells = cells[:width]
            cells = cells + [""] * (width - len(cells))
            txn, row_errors, balance = _read_row(cells, at, layout, header, line)
            errors.extend(row_errors)
            if txn is not None:
                rows.append(txn)
                balances.append(balance)
    except csv.Error as exc:
        raise ConversionError(
            f"Cannot read the file as delimited text ({type(exc).__name__})"
        ) from exc

    checks = summary_checks(rows, errors)
    checks["balance_check"] = (
        balance_check(rows, balances) if layout.balance is not None else "unavailable"
    )
    checks["accounts_in_file"] = layout.account is not None
    warning = _date_order_warning(layout, rows)
    checks["warnings"] = [warning] if warning else []
    return ConvertResult(
        rows=rows, errors=errors, checks=checks, accounts_in_file=layout.account is not None,
    )
