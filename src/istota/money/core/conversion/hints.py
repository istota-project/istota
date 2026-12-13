"""The account a converted statement is suggested for.

A suggestion is a `source_account` string for the `standard-csv` source: an
existing import account's when one ends in the same four digits, else
`"<institution> …<last 4>"`. The PDF path reads the institution and digits off
the statement; a file whose content names no account is read off its filename
(`Example5309_Activity_20261213.csv`), which is where most banks put them.
"""

import re
from pathlib import PurePath

_DIGIT_RUN = re.compile(r"(?<!\d)\d{4}(?!\d)")
# A four-digit run that is a date's year, or ends one: `2026-11`, `11.30.2026`.
_DATE_AROUND = re.compile(
    r"(?<!\d)(?:\d{4}[-_.]\d{1,2}(?!\d)|\d{1,2}[-_.]\d{1,2}[-_.]\d{4})(?!\d)"
)
_WORD = re.compile(r"[A-Za-z][A-Za-z&]+")
# Words a bank's export name holds that name no institution.
_GENERIC = frozenset({
    "account", "accounts", "activity", "bank", "card", "checking", "credit", "csv",
    "download", "export", "history", "statement", "statements", "savings", "stmt",
    "transactions", "transaction", "xlsx", "xls", "ofx", "qfx", "pdf", "data", "report",
})


def account_hint(institution: str, last4: str, known_accounts) -> str:
    """The suggestion for an account named by an institution and four digits.

    An existing account ending in `last4` wins, the one naming the institution
    first, so a second month lands on the account the first created.
    """
    institution = (institution or "").strip()
    last4 = (last4 or "").strip()
    if last4:
        matches = [
            account for account in known_accounts
            if re.sub(r"\D", "", account or "")[-4:] == last4
        ]
        if matches:
            named = [a for a in matches if institution and institution.lower() in a.lower()]
            return (named or matches)[0]
    if institution and last4:
        return f"{institution} …{last4}"
    if last4:
        return f"…{last4}"
    return institution


def _filename_last4(stem: str) -> str:
    dated = [m.span() for m in _DATE_AROUND.finditer(stem)]
    for match in _DIGIT_RUN.finditer(stem):
        start, end = match.span()
        if any(d_start <= start and end <= d_end for d_start, d_end in dated):
            continue
        return match.group()
    return ""


def _filename_institution(stem: str, digits_at: int) -> str:
    """The word just before the digits, else the first word, when it is not
    one every export name carries."""
    words = list(_WORD.finditer(stem))
    before = [w for w in words if w.end() <= digits_at]
    for candidate in ([before[-1]] if before else []) + words[:1]:
        word = candidate.group()
        if word.lower() not in _GENERIC:
            return word[0].upper() + word[1:] if word.islower() else word
    return ""


def from_filename(filename: str, known_accounts=()) -> str:
    """A suggestion read off an upload's filename, or "" when it holds no
    four digits outside a date."""
    stem = PurePath(filename or "").stem
    last4 = _filename_last4(stem)
    if not last4:
        return ""
    institution = _filename_institution(stem, stem.find(last4))
    return account_hint(institution, last4, known_accounts)
