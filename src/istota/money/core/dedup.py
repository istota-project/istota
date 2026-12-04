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

    # Match posting line with amount: e.g. "  Expenses:Food  50.00 USD"
    amount_pattern = re.compile(
        r'^\s+\S+\s+(-?[\d,]+\.?\d*)\s+[A-Z]{3}',
        re.MULTILINE,
    )

    for content in texts:
        for match in LEDGER_HEADER_RE.finditer(content):
            txn_date = match.group(1)
            payee = match.group(2)

            rest = content[match.end():]
            amount_match = amount_pattern.match(rest) or amount_pattern.search(
                rest.split("\n\n")[0]
            )
            if not amount_match:
                continue

            amount = abs(float(amount_match.group(1).replace(",", "")))
            for spelling in payee_spellings(payee):
                hashes.add(compute_transaction_hash(txn_date, amount, spelling))

    return hashes
