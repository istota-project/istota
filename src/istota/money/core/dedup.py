"""Content hashing and cross-source deduplication."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path


def compute_transaction_hash(
    txn_date: str,
    amount: float,
    merchant: str,
    account: str = "",
) -> str:
    """Compute SHA-256 hash for transaction deduplication.

    Args:
        txn_date: Transaction date in YYYY-MM-DD format
        amount: Transaction amount
        merchant: Merchant/payee name
        account: Account name (optional, omit for cross-source matching)

    Returns:
        Hex-encoded SHA-256 hash
    """
    content = f"{txn_date}|{amount:.2f}|{merchant.strip().lower()}"
    if account:
        content += f"|{account.strip().lower()}"
    return hashlib.sha256(content.encode()).hexdigest()


_ESCAPE_RE = re.compile(r"\\(.)", re.DOTALL)

# A beancount string literal, escaped quotes and backslashes included.
QUOTED_STRING = r'"(?:[^"\\]|\\.)*"'

# A transaction header, `YYYY-MM-DD * "payee" "narration"`: the date, then
# the first string's body still escaped. The one header reader for the ledger
# scans here and in `transactions._ledger_has_posting` (ISSUE-1032).
LEDGER_HEADER_RE = re.compile(
    r'^(\d{4}-\d{2}-\d{2})\s+[*!]\s+"((?:[^"\\]|\\.)*)"',
    re.MULTILINE,
)


def unescape_string(raw: str) -> str:
    """A beancount string literal's body as beancount reads it."""
    return _ESCAPE_RE.sub(lambda m: "\n" if m.group(1) == "n" else m.group(1), raw)


def payee_spellings(raw: str) -> set[str]:
    """The payees a header's escaped payee text can stand for.

    The unescaped payee is what a writer was given; the raw text still
    matches entries written before backslashes were escaped (ISSUE-1031),
    when `AC\\DC` went into the file as it came.
    """
    return {unescape_string(raw), raw}


# A posting with an amount, `  Expenses:Food  50.00 USD`, flagged or not.
# An account has a colon inside it, where a metadata key ends in one and a
# comment starts with `;`.
_POSTING_AMOUNT_RE = re.compile(
    r'[ \t]+(?:[!*][ \t]+)?[^\s;:]+(?::[^\s:]+)+[ \t]+(-?[\d,]+\.?\d*)[ \t]+[A-Z]{3}'
)
_NARRATION_RE = re.compile(r'[ \t]+' + QUOTED_STRING)


def _first_posting_amount(content: str, header_end: int) -> float | None:
    """The absolute amount of an entry's first posting that names one.

    Read from the indented lines below the header only: the rest of the
    header line is the narration, and "Order 12 ABC widgets" there read as
    an account, an amount and a currency (ISSUE-1033).
    """
    # Past the narration first: a note can hold a newline, and its next line
    # is neither the end of the header nor a posting.
    narration = _NARRATION_RE.match(content, header_end)
    if narration:
        header_end = narration.end()
    line_end = content.find("\n", header_end)
    if line_end == -1:
        return None
    for line in content[line_end + 1:].split("\n"):
        # A blank line or the next directive ends the entry.
        if not line[:1].isspace():
            return None
        posting = _POSTING_AMOUNT_RE.match(line)
        if posting:
            return abs(float(posting.group(1).replace(",", "")))
    return None


def parse_ledger_transactions(ledger_path: Path) -> set[str]:
    """Parse beancount ledger and return content hashes of existing transactions.

    Extracts (date, amount, payee) from each transaction for cross-source dedup.
    Returns a set of SHA-256 hashes.
    """
    if not ledger_path.exists():
        return set()

    text = ledger_path.read_text(encoding="utf-8")
    hashes: set[str] = set()

    # Also scan import staging files in the imports/ directory
    imports_dir = ledger_path.parent / "imports"
    texts = [text]
    if imports_dir.is_dir():
        for f in imports_dir.glob("*.beancount"):
            texts.append(f.read_text(encoding="utf-8"))

    for content in texts:
        for match in LEDGER_HEADER_RE.finditer(content):
            txn_date = match.group(1)
            payee = match.group(2)

            amount = _first_posting_amount(content, match.end())
            if amount is None:
                continue

            for spelling in payee_spellings(payee):
                hashes.add(compute_transaction_hash(txn_date, amount, spelling))

    return hashes
