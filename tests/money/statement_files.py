"""Synthetic bank and card statement files, for the conversion tests.

Delimited exports in the dialects banks write: title lines above the header,
semicolons and decimal commas, split debit and credit columns, a type column
carrying the sign, footer rows, a running balance. Each dialect comes with the
layout that reads it, as the model would write it. OFX statements come as one
tree rendered either as 1.x SGML or as 2.x XML, and the checking export also
comes as an XLSX workbook built with `openpyxl`. Every bank, merchant,
account and figure here is invented; a real statement never goes into the
repository.
"""

from __future__ import annotations

import csv
import io
import json
from dataclasses import dataclass
from datetime import date, datetime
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


# -- OFX and QFX: one tree, rendered as 1.x SGML or 2.x XML -----------------

OFX_ORG = "Example Bank"
OFX_ACCTID = "000123454821"


@dataclass
class OfxTxn:
    posted: date
    amount: Decimal
    name: str
    memo: str = ""
    trntype: str = ""
    fitid: str = ""
    checknum: str = ""


@dataclass
class OfxStatement:
    """One statement aggregate. `card` makes it a `CCSTMTRS`."""
    acctid: str = OFX_ACCTID
    card: bool = False
    accttype: str = "CHECKING"
    txns: list[OfxTxn] | None = None
    ledger_balance: Decimal | None = None
    curdef: str = "USD"


def ofx_txns(lines: list[Line] | None = None, *, fitid_prefix: str = "FIT") -> list[OfxTxn]:
    lines = sample_lines() if lines is None else lines
    return [
        OfxTxn(line.date, line.amount, line.description, fitid=f"{fitid_prefix}{index:04d}")
        for index, line in enumerate(lines, start=1)
    ]


def ofx_statement(**overrides) -> OfxStatement:
    """The sample lines as a checking statement closing on their last balance."""
    lines = sample_lines()
    fields = {"txns": ofx_txns(lines), "ledger_balance": lines[-1].balance}
    fields.update(overrides)
    return OfxStatement(**fields)


def _ofx_time(day: date) -> str:
    return day.strftime("%Y%m%d") + "120000[-5:EST]"


def _ofx_amount(value: Decimal) -> str:
    return f"{value:.2f}"


def _stmttrn(txn: OfxTxn) -> tuple:
    leaves = [
        ("TRNTYPE", txn.trntype or ("DEBIT" if txn.amount < 0 else "CREDIT")),
        ("DTPOSTED", _ofx_time(txn.posted)),
        ("TRNAMT", _ofx_amount(txn.amount)),
        ("FITID", txn.fitid),
    ]
    if txn.checknum:
        leaves.append(("CHECKNUM", txn.checknum))
    leaves.append(("NAME", txn.name))
    if txn.memo:
        leaves.append(("MEMO", txn.memo))
    return ("STMTTRN", leaves)


def _stmtrs(statement: OfxStatement) -> tuple:
    txns = statement.txns if statement.txns is not None else ofx_txns()
    days = [txn.posted for txn in txns] or [date(2026, 11, 1)]
    if statement.card:
        account = ("CCACCTFROM", [("ACCTID", statement.acctid)])
    else:
        account = ("BANKACCTFROM", [
            ("BANKID", "123456789"), ("ACCTID", statement.acctid),
            ("ACCTTYPE", statement.accttype),
        ])
    body = [
        ("CURDEF", statement.curdef),
        account,
        ("BANKTRANLIST", [
            ("DTSTART", _ofx_time(min(days))), ("DTEND", _ofx_time(max(days))),
            *(_stmttrn(txn) for txn in txns),
        ]),
    ]
    if statement.ledger_balance is not None:
        body.append(("LEDGERBAL", [
            ("BALAMT", _ofx_amount(statement.ledger_balance)),
            ("DTASOF", _ofx_time(max(days))),
        ]))
    wrapper = "CCSTMTTRNRS" if statement.card else "STMTTRNRS"
    return (wrapper, [
        ("TRNUID", "1"),
        ("STATUS", [("CODE", "0"), ("SEVERITY", "INFO")]),
        ("CCSTMTRS" if statement.card else "STMTRS", body),
    ])


def ofx_tree(
    statements: list[OfxStatement] | None = None,
    *,
    org: str | None = OFX_ORG,
    qfx: bool = False,
) -> tuple:
    statements = [ofx_statement()] if statements is None else statements
    sonrs = [
        ("STATUS", [("CODE", "0"), ("SEVERITY", "INFO")]),
        ("DTSERVER", "20261201120000"),
        ("LANGUAGE", "ENG"),
    ]
    if org is not None:
        sonrs.append(("FI", [("ORG", org), ("FID", "10898")]))
    if qfx:
        sonrs.append(("INTU.BID", "10898"))
    messages = [("SIGNONMSGSRSV1", [("SONRS", sonrs)])]
    bank = [_stmtrs(s) for s in statements if not s.card]
    card = [_stmtrs(s) for s in statements if s.card]
    if bank:
        messages.append(("BANKMSGSRSV1", bank))
    if card:
        messages.append(("CREDITCARDMSGSRSV1", card))
    return ("OFX", messages)


def _ofx_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _render(node: tuple, *, close_leaves: bool, out: list[str]) -> None:
    tag, content = node
    if isinstance(content, str):
        closing = f"</{tag}>" if close_leaves else ""
        out.append(f"<{tag}>{_ofx_escape(content)}{closing}")
        return
    out.append(f"<{tag}>")
    for child in content:
        _render(child, close_leaves=close_leaves, out=out)
    out.append(f"</{tag}>")


OFX_SGML_HEADER = (
    "OFXHEADER:100\r\nDATA:OFXSGML\r\nVERSION:102\r\nSECURITY:NONE\r\n"
    "ENCODING:USASCII\r\nCHARSET:1252\r\nCOMPRESSION:NONE\r\n"
    "OLDFILEUID:NONE\r\nNEWFILEUID:NONE\r\n\r\n"
)
OFX_XML_HEADER = (
    '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
    '<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" '
    'OLDFILEUID="NONE" NEWFILEUID="NONE"?>\n'
)


def ofx_sgml(statements: list[OfxStatement] | None = None, **tree_options) -> str:
    """An OFX 1.x file: a colon header, leaf tags never closed."""
    out: list[str] = []
    _render(ofx_tree(statements, **tree_options), close_leaves=False, out=out)
    return OFX_SGML_HEADER + "\r\n".join(out) + "\r\n"


def ofx_xml(statements: list[OfxStatement] | None = None, **tree_options) -> str:
    """An OFX 2.x file: an XML prolog, every tag closed."""
    out: list[str] = []
    _render(ofx_tree(statements, **tree_options), close_leaves=True, out=out)
    return OFX_XML_HEADER + "\n".join(out) + "\n"


# PDF statements, as the page texts `pdftotext -layout` would print, and the
# rows a model reading them should answer.

PDF_INSTITUTION = "Example Bank"
PDF_LAST4 = "4821"
_PDF_BOILERPLATE = [
    "Example Bank Card Services  PO Box 0000  Example City  EX 00000",
    "Questions about this statement? Call the number on the back of your card.",
    "Late payment warning: if we do not receive your minimum payment by the due",
    "date, you may have to pay a late fee of up to the amount shown above.",
]


@dataclass
class PdfRow:
    """One transaction line as a statement prints it and as the account sees
    it: `amount` is money in positive, `printed` the figure on the page."""
    date: date
    description: str
    amount: Decimal
    printed: str
    page: int


def card_statement_rows() -> list[PdfRow]:
    """A card statement's rows: purchases negative, the payment positive."""
    return [
        PdfRow(date(2026, 11, 3), "RIVERSIDE COFFEE 123", Decimal("-4.50"), "4.50", 1),
        PdfRow(date(2026, 11, 5), "EXAMPLE GROCER MAIN ST", Decimal("-1021.07"), "1,021.07", 1),
        PdfRow(date(2026, 11, 12), "PAYMENT THANK YOU", Decimal("1500.00"), "-1,500.00", 1),
        PdfRow(date(2026, 11, 20), "HILLTOP HARDWARE", Decimal("-48.10"), "48.10", 2),
        PdfRow(date(2026, 11, 28), "CORNER BAKERY EXAMPLE", Decimal("-12.34"), "12.34", 2),
    ]


CARD_OPENING = Decimal("1200.00")
# Balance owed: opening - closing == sum(amounts).
CARD_CLOSING = CARD_OPENING - sum((r.amount for r in card_statement_rows()), Decimal("0"))


def bank_statement_rows() -> list[PdfRow]:
    """A checking statement's rows, from `sample_lines`."""
    return [
        PdfRow(
            line.date, line.description.upper(), line.amount,
            _us_amount(abs(line.amount)), 1 if index < 3 else 2,
        )
        for index, line in enumerate(sample_lines())
    ]


BANK_OPENING = Decimal("1200.00")
BANK_CLOSING = BANK_OPENING + sum((r.amount for r in bank_statement_rows()), Decimal("0"))


def _row_line(row: PdfRow) -> str:
    return f"  {row.date:%m/%d}   {row.description:<40}{row.printed:>14}"


def _pdf_pages(rows: list[PdfRow], heading: list[str], pages: int = 2) -> list[str]:
    out = []
    for page in range(1, pages + 1):
        lines = heading if page == 1 else [f"{PDF_INSTITUTION}  Page {page} of {pages}"]
        lines = lines + ["", "  Date    Description" + " " * 32 + "Amount"]
        lines += [_row_line(row) for row in rows if row.page == page]
        lines += [""] + _PDF_BOILERPLATE + [f"Page {page} of {pages}"]
        out.append("\n".join(lines) + "\n")
    return out


def card_statement_pages() -> list[str]:
    """Two pages of an invented card statement: the balances, the period and
    the account's last four digits on page 1."""
    heading = [
        f"{PDF_INSTITUTION}  Example Rewards Card",
        f"Account ending in {PDF_LAST4}",
        "Statement period 11/01/2026 - 11/30/2026",
        f"Previous balance   ${_us_amount(CARD_OPENING)}",
        f"New balance        ${_us_amount(CARD_CLOSING)}",
    ]
    return _pdf_pages(card_statement_rows(), heading)


def bank_statement_pages() -> list[str]:
    heading = [
        f"{PDF_INSTITUTION}  Everyday Checking",
        "Account number ending 0042",
        "Statement period 11/01/2026 - 11/30/2026",
        f"Beginning balance  ${_us_amount(BANK_OPENING)}",
        f"Ending balance     ${_us_amount(BANK_CLOSING)}",
    ]
    return _pdf_pages(bank_statement_rows(), heading)


def rows_reply(
    rows: list[PdfRow], *, summary: dict | None = None,
    label: str | None = "Example Bank card statement",
) -> str:
    """A model's answer for one chunk: its rows and the statement summary."""
    return json.dumps({
        "rows": [
            {
                "date": row.date.isoformat(), "description": row.description,
                "amount": format(row.amount, "f"), "amount_text": row.printed,
                "page": row.page,
            }
            for row in rows
        ],
        "summary": summary,
        "label": label,
    })


def card_summary(**overrides) -> dict:
    summary = {
        "kind": "card", "opening_balance": format(CARD_OPENING, "f"),
        "closing_balance": format(CARD_CLOSING, "f"),
        "period_start": "2026-11-01", "period_end": "2026-11-30",
        "institution": PDF_INSTITUTION, "account_last4": PDF_LAST4,
    }
    summary.update(overrides)
    return summary


def bank_summary(**overrides) -> dict:
    summary = {
        "kind": "bank", "opening_balance": format(BANK_OPENING, "f"),
        "closing_balance": format(BANK_CLOSING, "f"),
        "period_start": "2026-11-01", "period_end": "2026-11-30",
        "institution": PDF_INSTITUTION, "account_last4": "0042",
    }
    summary.update(overrides)
    return summary


# -- XLSX: the checking account as a workbook, real date and number cells ----


def checking_xlsx(
    lines: list[Line] | None = None,
    *,
    title: tuple[str, ...] = CHECKING_TITLE,
    before: list[list] | None = None,
) -> bytes:
    """The checking export as a workbook's first sheet: dates as date cells,
    amounts and balances as numbers. `before` puts a sheet ahead of it, to
    show that the first sheet is the one read."""
    from openpyxl import Workbook

    lines = sample_lines() if lines is None else lines
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Transactions"
    for text in title:
        sheet.append([text] if text else [])
    sheet.append(CHECKING_HEADER)
    for line in lines:
        sheet.append([
            datetime(line.date.year, line.date.month, line.date.day),
            line.description,
            float(line.amount),
            float(line.balance) if line.balance is not None else None,
        ])
    if before is not None:
        first = workbook.create_sheet("Notes", 0)
        for row in before:
            first.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def xlsx_layout(header_line: int = 4, **overrides) -> dict:
    """The layout for `checking_xlsx`: ISO dates and plain numbers, as the
    sheet's cells are written out."""
    overrides.setdefault("date", {"column": "Date", "format": "%Y-%m-%d"})
    return checking_layout(header_line, **overrides)
