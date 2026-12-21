"""OFX and QFX statements, read deterministically into converted rows.

OFX 1.x is SGML whose leaf tags are never closed; 2.x is XML. Both are read
by one tolerant tokenizer over `<TAG>value` pairs, never an XML parser, so
there is no entity expansion or DTD to defend against; text is unescaped with
`html.unescape`. A QFX file is OFX with a few Intuit tags, which are ignored.

Each `<STMTTRN>` inside a `<BANKTRANLIST>` of a bank (`STMTRS`) or card
(`CCSTMTRS`) statement is one row: `DTPOSTED`'s first eight digits are the
date, `TRNAMT` is already signed money-in positive, `NAME` and `MEMO` make the
description, `TRNTYPE` the type, `FITID` the reference. A file holding one
account names none in its rows and offers `"<ORG> …<last 4>"` as the hint the
user confirms; a file holding several accounts names each row's account with
its statement's hint. `LEDGERBAL` is recorded as the closing balance, but OFX
carries no opening balance, so nothing is reconciled.

This is a converter input, not an intake source: it is not registered with
`register_source`, and its rows reach the store as a standard CSV.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from istota.money.core.conversion.layouts import MAX_CONVERTED_ROWS
from istota.money.core.conversion.result import ConversionError, ConvertResult, summary_checks

from .base import NOT_ISO_CURRENCY, NormalizedTransaction, ParseError, read_currency, to_cents

METHOD = "ofx"

_DETECT_BYTES = 4 * 1024
_TOKEN = re.compile(r"<(/?)([A-Za-z0-9._]+)>([^<]*)")
_AMOUNT = re.compile(r"[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)")
_DATE = re.compile(r"\d{8}")
_CENTS = Decimal("0.01")
_STATEMENTS = ("STMTRS", "CCSTMTRS")
# Real OFX nests under ten deep; the caps keep a hostile file's closing-tag
# scans and node count bounded.
MAX_DEPTH = 32
MAX_AGGREGATES = 100_000
# Leaves read here are leaves even when empty: an SGML `<MEMO>` with no value
# would otherwise open an aggregate and swallow the tags after it.
_LEAVES = frozenset({
    "TRNTYPE", "DTPOSTED", "DTUSER", "TRNAMT", "FITID", "CHECKNUM", "NAME", "MEMO",
    "CURDEF", "CURSYM", "ACCTID", "ACCTTYPE", "BANKID", "ORG", "FID", "BALAMT", "DTASOF",
})
_ACCOUNT_TYPES = {
    "CHECKING": "Checking",
    "SAVINGS": "Savings",
    "MONEYMRKT": "Money market",
    "CREDITLINE": "Credit line",
    "CD": "CD",
}


@dataclass
class _Aggregate:
    tag: str
    line: int
    leaves: dict[str, str] = field(default_factory=dict)
    children: list[_Aggregate] = field(default_factory=list)

    def child(self, *tags: str) -> _Aggregate | None:
        for node in self.children:
            if node.tag in tags:
                return node
        return None

    def walk(self):
        pending = list(reversed(self.children))
        while pending:
            node = pending.pop()
            yield node
            pending.extend(reversed(node.children))


def detect_ofx(path: Path) -> bool:
    """True when the first 4 KiB hold an OFX header or root tag, in any case."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(_DETECT_BYTES).lower()
    except OSError:
        return False
    return b"ofxheader:" in head or b"<ofx>" in head


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _tree(text: str) -> _Aggregate:
    """The file's aggregates. A closing tag nobody opened is ignored; one that
    closes an outer aggregate closes everything left open inside it."""
    root = _Aggregate("", 1)
    stack = [root]
    last_leaf = None
    line = 1
    position = 0
    aggregates = 0
    for match in _TOKEN.finditer(text):
        line += text.count("\n", position, match.start())
        position = match.start()
        closing, tag, value = match.group(1), match.group(2).upper(), match.group(3).strip()
        if closing:
            if tag == last_leaf:
                last_leaf = None
                continue
            last_leaf = None
            for depth in range(len(stack) - 1, 0, -1):
                if stack[depth].tag == tag:
                    del stack[depth:]
                    break
            continue
        if value or tag in _LEAVES:
            stack[-1].leaves.setdefault(tag, html.unescape(value))
            last_leaf = tag
            continue
        if len(stack) > MAX_DEPTH:
            raise ConversionError("This OFX file nests deeper than a statement can")
        aggregates += 1
        if aggregates > MAX_AGGREGATES:
            raise ConversionError("This OFX file is too large to read")
        node = _Aggregate(tag, line)
        stack[-1].children.append(node)
        stack.append(node)
        last_leaf = None
    return root


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _amount(text: str) -> tuple[Decimal | None, str]:
    """The amount, or None and the message for the error."""
    text = text.strip()
    if not _AMOUNT.fullmatch(text):
        return None, "Not an amount"
    try:
        amount = Decimal(text.replace(",", "."))
    except InvalidOperation:
        return None, "Not an amount"
    cents = to_cents(amount)
    if cents is None:
        return None, "Not an amount"
    if cents != amount:
        return None, "More than two decimal places"
    return cents, ""


def _date(text: str) -> date | None:
    match = _DATE.match(text.strip())
    if match is None:
        return None
    digits = match.group(0)
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return None


def _description(txn: _Aggregate) -> str:
    """`NAME`, plus `MEMO` unless it repeats the name; a memo that starts with
    the whole name is the name before the 32-character cut, and replaces it."""
    name = txn.leaves.get("NAME", "")
    if not name:
        payee = txn.child("PAYEE")
        name = payee.leaves.get("NAME", "") if payee is not None else ""
    name = _one_line(name)
    memo = _one_line(txn.leaves.get("MEMO", ""))
    if not name:
        description = memo
    elif memo.lower().startswith(name.lower()) and len(memo) > len(name):
        description = memo
    elif memo and not name.lower().startswith(memo.lower()):
        description = f"{name} {memo}"
    else:
        description = name
    checknum = _one_line(txn.leaves.get("CHECKNUM", ""))
    if checknum and checknum not in description.split():
        description = f"{description} {checknum}" if description else f"Check {checknum}"
    return description


def _read_txn(
    txn: _Aggregate, account: str, currency: str,
) -> tuple[NormalizedTransaction | None, list[ParseError]]:
    errors = []
    posted = _date(txn.leaves.get("DTPOSTED", ""))
    if posted is None:
        errors.append(ParseError(txn.line, "DTPOSTED", "Not a date"))
    amount, message = _amount(txn.leaves.get("TRNAMT", ""))
    if amount is None:
        errors.append(ParseError(txn.line, "TRNAMT", message))
    description = _description(txn)
    if not description:
        errors.append(ParseError(txn.line, "NAME", "The description is empty"))
    if errors:
        return None, errors
    reference = txn.leaves.get("FITID", "").strip()
    return NormalizedTransaction(
        date=posted,
        amount=amount,
        payee=description,
        account_name=account,
        raw={"reference": reference} if reference else {},
        description=description,
        txn_type=txn.leaves.get("TRNTYPE", "").strip().lower(),
        currency=currency,
    ), []


@dataclass
class _Statement:
    node: _Aggregate
    card: bool
    hint: str
    # `CURDEF`: '' when absent (staging gives the rows the account's
    # currency, else USD), None when it is not an ISO code.
    currency: str | None
    txns: list[_Aggregate]
    closing: Decimal | None


def _hint(org: str, statement: _Aggregate, card: bool) -> str:
    account = statement.child("CCACCTFROM", "BANKACCTFROM")
    leaves = account.leaves if account is not None else {}
    if org:
        name = org
    elif card:
        name = "Credit card"
    else:
        accttype = leaves.get("ACCTTYPE", "").strip().upper()
        name = _ACCOUNT_TYPES.get(accttype, accttype.capitalize() or "Account")
    last4 = "".join(leaves.get("ACCTID", "").split())[-4:]
    return f"{name} …{last4}" if last4 else name


def _statements(root: _Aggregate) -> tuple[str, list[_Statement]]:
    fi = next((node for node in root.walk() if node.tag == "FI"), None)
    org = _one_line(fi.leaves.get("ORG", "")) if fi is not None else ""
    statements = []
    for node in root.walk():
        if node.tag not in _STATEMENTS:
            continue
        card = node.tag == "CCSTMTRS"
        tranlist = node.child("BANKTRANLIST")
        txns = [t for t in tranlist.children if t.tag == "STMTTRN"] if tranlist else []
        ledger = node.child("LEDGERBAL")
        closing, _message = _amount(ledger.leaves.get("BALAMT", "")) if ledger else (None, "")
        statements.append(_Statement(
            node=node,
            card=card,
            hint=_hint(org, node, card),
            currency=read_currency(node.leaves.get("CURDEF", "")),
            txns=txns,
            closing=closing,
        ))
    return org, statements


def parse_ofx(path: Path) -> ConvertResult:
    """Read an OFX or QFX file's bank and card statements.

    Raises `ConversionError` for a file that cannot be read, holds no bank or
    card statement, or has more than `MAX_CONVERTED_ROWS` transactions.
    """
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise ConversionError(f"Cannot read the file ({type(exc).__name__})") from exc
    org, statements = _statements(_tree(_decode(data)))
    if not statements:
        raise ConversionError("This OFX file holds no bank or card statement")
    if sum(len(s.txns) for s in statements) > MAX_CONVERTED_ROWS:
        raise ConversionError(
            f"This file has more than {MAX_CONVERTED_ROWS:,} rows; split it into smaller files"
        )

    hints = list(dict.fromkeys(s.hint for s in statements))
    accounts_in_file = len(hints) > 1
    rows: list[NormalizedTransaction] = []
    errors: list[ParseError] = []
    for statement in statements:
        if statement.currency is None:
            errors.extend(
                ParseError(txn.line, "CURDEF", NOT_ISO_CURRENCY) for txn in statement.txns
            )
            continue
        account = statement.hint if accounts_in_file else ""
        for txn in statement.txns:
            row, row_errors = _read_txn(txn, account, statement.currency)
            errors.extend(row_errors)
            if row is not None:
                rows.append(row)

    single = statements[0] if len(statements) == 1 else None
    kinds = {s.card for s in statements}
    checks = summary_checks(rows, errors)
    checks["balance_check"] = "unavailable"
    checks["reconciliation"] = {
        "state": "unavailable",
        "opening": None,
        "closing": format(single.closing, "f") if single and single.closing is not None else None,
        "difference": None,
        "kind": ("card" if kinds == {True} else "bank") if len(kinds) == 1 else None,
    }
    checks["accounts_in_file"] = accounts_in_file
    checks["warnings"] = []
    return ConvertResult(
        rows=rows,
        errors=errors,
        checks=checks,
        label=f"{org} OFX statement" if org else "OFX statement",
        account_hint="" if accounts_in_file else hints[0],
        accounts_in_file=accounts_in_file,
        method=METHOD,
    )
