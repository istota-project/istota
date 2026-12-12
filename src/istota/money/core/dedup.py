"""Content hashing and cross-source deduplication."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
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
# The header's second string, its body still escaped.
_NARRATION_RE = re.compile(r'[ \t]+"((?:[^"\\]|\\.)*)"')

# The narrations of the correction entries the Monarch sync writes itself,
# for `format_category_change_entry` and `format_recategorization_entry`.
CATEGORY_CHANGE_NARRATION = "Recategorized in Monarch"
BUSINESS_TAG_REMOVED_NARRATION = "Recategorized: business tag removed in Monarch"
BUSINESS_INCOME_REVERSAL_NARRATION = "Reversal: business tag removed in Monarch"
SYNC_CORRECTION_NARRATIONS = frozenset({
    CATEGORY_CHANGE_NARRATION,
    BUSINESS_TAG_REMOVED_NARRATION,
    BUSINESS_INCOME_REVERSAL_NARRATION,
})


def is_sync_correction(content: str, header_end: int) -> bool:
    """Whether the `LEDGER_HEADER_RE` match ending at ``header_end`` heads a sync correction.

    A correction is dated the day it was written and carries the original
    merchant and amount, so as a match it hides a real charge alike in all
    three, and read by the charge's date it is missed as the record of a
    move (ISSUE-1065). The narration is all that marks one, in ledgers
    written before and after.
    """
    narration = _NARRATION_RE.match(content, header_end)
    if narration is None:
        return False
    return unescape_string(narration.group(1)) in SYNC_CORRECTION_NARRATIONS


def narration_end(content: str, header_end: int) -> int:
    """Where the narration of the `LEDGER_HEADER_RE` match ending at ``header_end`` ends.

    A Monarch note can hold a line break, even a blank line, so a reader
    looking for the postings starts past it (ISSUE-1225). A header with no
    second string ends where the match does.
    """
    narration = _NARRATION_RE.match(content, header_end)
    return narration.end() if narration else header_end


def _first_posting_amount(content: str, header_end: int) -> float | None:
    """The absolute amount of an entry's first posting that names one.

    Read from the indented lines below the header only: the rest of the
    header line is the narration, and "Order 12 ABC widgets" there read as
    an account, an amount and a currency (ISSUE-1033).
    """
    header_end = narration_end(content, header_end)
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


def _content_hash_counts(content: str) -> Counter[str]:
    """How many entries in one file's text carry each content hash.

    The sync's own correction entries are left out: they move a booked
    amount between accounts and are never a transaction from a bank.
    """
    counts: Counter[str] = Counter()
    for match in LEDGER_HEADER_RE.finditer(content):
        if is_sync_correction(content, match.end()):
            continue
        amount = _first_posting_amount(content, match.end())
        if amount is None:
            continue
        txn_date = match.group(1)
        # A set, so an entry whose two spellings hash alike counts once.
        counts.update({
            compute_transaction_hash(txn_date, amount, spelling)
            for spelling in payee_spellings(match.group(2))
        })
    return counts


def ledger_transaction_counts(ledger_path: Path) -> Counter[str]:
    """How many ledger entries carry each (date, amount, payee) content hash.

    The ledger's own staging files in ``imports/<stem>/`` are read too. They
    are audit copies of what was appended, so a booked entry is usually in
    both places: each hash counts the larger of the ledger's and the staging
    files' totals, not the sum. A count rather than a set is what lets the
    Monarch sync tell a second real charge from the same charge seen again
    (ISSUE-1034).

    Another ledger's folder is not read: a transaction booked into both a
    household and a business ledger would otherwise read as already booked
    in the second (ISSUE-1282). Copies written before that, loose in
    ``imports/``, name no ledger and are still read by every ledger.
    """
    if not ledger_path.exists():
        return Counter()

    counts = _content_hash_counts(ledger_path.read_text(encoding="utf-8"))

    staged: Counter[str] = Counter()
    imports_dir = ledger_path.parent / "imports"
    for folder in (imports_dir, imports_dir / ledger_path.stem):
        if not folder.is_dir():
            continue
        for f in folder.glob("*.beancount"):
            staged.update(_content_hash_counts(f.read_text(encoding="utf-8")))

    return counts | staged


def parse_ledger_transactions(ledger_path: Path) -> set[str]:
    """The content hashes of the ledger's entries and its staging files'."""
    return set(ledger_transaction_counts(ledger_path))
