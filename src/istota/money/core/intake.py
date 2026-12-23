"""The transaction store's intake: stage a file, preview it, commit it, book it.

One uploaded file is one batch. An API source (Monarch) skips the staging:
``ingest_rows`` plans and stores fetched rows in one call, one batch per call
that stores anything, and both paths plan with ``plan_rows``. ``stage_file`` parses it into
``money_import_staged_rows`` and writes nothing to the store. ``preview``
works out, against the store as it is now, what a commit would do with each
row. ``commit_batch`` does it: it works the same plan out again, under the
write lock, and stores the rows it would insert, each classified by the rules,
then books them with ``sync_bookings``, the one function that makes the
ledgers match a stored row (reclassify, ``apply_rule``, ``accept`` and
``undo_batch`` go through it or its writer too).

A row's state, decided in this order:

- ``unmapped``: its source account has no import account. Commit is refused
  while any row is unmapped; an API ingest stores the row instead, flagged
  ``unmapped_account`` and booked nowhere until the account is mapped.
- ``not_imported``: its import account is disabled. Dropped.
- ``before_start``: dated before its import account's ``starts_on``. Dropped.
- ``after_end``: dated on or after its import account's ``ends_on``. Dropped.
- ``already_imported``: its ``(fingerprint, occurrence)`` is stored, or for a
  row carrying the source's own id (``source_id``), that id is. Dropped.
- ``possible_duplicate``: near a stored row of its own account or of another
  source's account on the same household account (see
  ``find_near_duplicate``), or, for an API row, a new id carrying the
  fingerprint of a stored row the fetch no longer returned (Monarch
  re-created it). Stored with the ``possible_duplicate`` flag.
- ``new``: stored.

The near-duplicate check runs over the whole plan before any row is inserted,
so two rows of one file never flag each other.

Every function takes the caller's ``money.db`` connection and the user's
config as plain data (ledger names, routes, import accounts, compiled rules,
categories), loaded by the caller beforehand: the config store opens its own
connection to the same file, which must not happen inside this module's write
transaction. Ledger text is written only through ``edit.apply_entry_changes``,
under the ledger lock, and always before the booking rows that record it.

Nothing here logs a description, payee, amount or account string. Counts only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Container, Iterable, Mapping, Sequence

from . import edit as ledger_edit
from . import rules as rule_engine
from .categories import (
    Category, _single_line, category_label, validate_ledger_name, validate_tag_name, with_field,
)
from .ids import new_txn_id
from .importers import IMPORT_SOURCES, detect_source
from .importers.base import NormalizedTransaction
from .ledger import CurrencyRules, currency_rules, undeclared_commodity
from .splits import (
    ResolvedPart,
    SplitPart,
    SplitUnfit,
    parts_from_json,
    parts_to_json,
    validate_parts,
)
from .splits import resolve as resolve_parts
from .transactions import format_split_entry, posting_accounts

logger = logging.getLogger(__name__)

# The `opened-by:` value on an `open` the store writes, so a removal or an undo
# can take back an account it opened once nothing posts to it.
OPEN_MARKER = "import"

STAGED_BATCH_MAX_AGE = timedelta(hours=24)
DUPLICATE_WINDOW_DAYS = 3

ROW_STATES = (
    "unmapped", "not_imported", "before_start", "after_end", "already_imported",
    "possible_duplicate", "new",
)
_STORED_STATES = ("possible_duplicate", "new")

RENAMED_NOTICE = (
    "{n} descriptions were rewritten by your Fidelity rules. If you edit those "
    "rules in Fidelity, later exports will describe these transactions "
    "differently; Istota's duplicate check catches that, but rules now belong "
    "in Istota."
)
IGNORED_COLUMNS_NOTICE = (
    "Ignored columns: {names}. A standard CSV reads only its own columns."
)

_CENTS = Decimal("0.01")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _parse_fidelity_fullview(path: Path, account_currencies: Mapping[str, str]):
    from .importers.fidelity_fullview import parse_fidelity_fullview_csv

    return parse_fidelity_fullview_csv(path)


def _parse_standard_csv(path: Path, account_currencies: Mapping[str, str]):
    from .importers.standard_csv import parse_standard_csv

    return parse_standard_csv(path, account_currencies=account_currencies)


# The sources this intake reads, and the name a message gives each. A parser
# takes the path and the source's import account currencies (only a format
# with a currency column reads them), returns an object with `rows`,
# `errors`, `renamed_by_fidelity` and `title`, and optionally
# `ignored_columns`, and raises `ValueError` for a file it cannot read at all.
_PARSERS = {
    "fidelity-fullview-csv": _parse_fidelity_fullview,
    "standard-csv": _parse_standard_csv,
}
_SOURCE_LABELS = {
    "fidelity-fullview-csv": "Fidelity Full View",
    "standard-csv": "Standard CSV",
    "monarch-api": "Monarch",
}
# The sources a stored row can come from, for callers loading their rules:
# the files above, and the API source `ingest_rows` takes.
INTAKE_SOURCES = ("fidelity-fullview-csv", "standard-csv", "monarch-api")
# What an API batch is: a scheduled sync, or one month of a backfill.
INGEST_KINDS = ("sync", "backfill")


class StagingError(ValueError):
    """A file that cannot be staged. The message is safe to show."""


class BatchNotFound(LookupError):
    pass


class BatchStateError(ValueError):
    """The batch is not in the state the call needs (staged, for most)."""


class UnmappedAccountsError(ValueError):
    """Commit refused: these source accounts have no import account."""

    def __init__(self, accounts: list[str]):
        self.accounts = list(accounts)
        super().__init__(
            f"{len(self.accounts)} account(s) in this file are not mapped yet"
        )


@dataclass
class StagedBatch:
    batch_id: int
    source: str
    filename: str
    sha256: str
    row_count: int
    errors: list[dict] = field(default_factory=list)
    renamed_by_fidelity: int = 0
    title: str = ""


@dataclass
class Preview:
    batch_id: int
    source: str
    filename: str
    title: str
    sha256: str
    created_at: str
    # When a committed batch had the same file; dedup makes a commit a no-op.
    previously_imported_at: str | None
    counts: dict[str, int]
    # The rows a commit would store (`new` and `possible_duplicate`), in file order.
    rows: list[dict]
    unmapped_accounts: list[dict]
    not_imported: list[dict]
    parse_errors: list[dict]
    notices: list[str]
    # Per import account, the rows its date range dropped.
    out_of_range: list[dict] = field(default_factory=list)
    # The `source_overlaps` notices naming an account this file's rows are on.
    overlaps: list[dict] = field(default_factory=list)
    # The statement this batch was converted from (`stage_file`'s `conversion`).
    conversion: dict | None = None


@dataclass
class BookingResult:
    """What one `sync_bookings` pass did to the ledgers, summed over its rows.

    `archived` and `missing` count, per ledger, the bookings a route would
    have made into an archived ledger or one with no file. `failed` holds a
    ledger's errors when its write was refused (a failed bean-check, a file
    that is gone): none of that ledger's changes were made.
    """

    appended: int = 0
    replaced: int = 0
    unchanged: int = 0
    removed: int = 0
    held: int = 0
    adopted: int = 0
    diverged: int = 0
    # Bookings newly recorded as the legacy sync's entry, or as left out
    # before a ledger's `books_from`.
    legacy: int = 0
    excluded: int = 0
    # Booked entries newly flagged with a reason the ledger would not take
    # them now (`before_books_from`, a possible legacy duplicate, the model's
    # tag): they stay booked, and Review offers Book into or Leave out.
    flagged: int = 0
    waiting_duplicates: int = 0
    # Rows on an account with no import account, booked once it is mapped.
    waiting_unmapped: int = 0
    # Rows whose split's fixed amounts exceed the amount (`split_unfit`),
    # booked once the split or the amount changes so that it fits.
    waiting_split: int = 0
    archived: dict[str, int] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)
    failed: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # One record per entry appended, the invoice matcher's input: `ledger`,
    # `date`, `amount` (float, ledger sign), `payee`, `account` (contra),
    # `income_account` (posting), `ledger_txn_id` and `source_id`.
    appended_entries: list[dict] = field(default_factory=list)
    # The rows whose entry this pass appended, rewrote or removed in a ledger,
    # for a sync's `booked` list.
    written_rows: list[int] = field(default_factory=list)

    def as_dict(self) -> dict:
        """The counts, without `appended_entries` or `written_rows`: this is
        what a batch's `counts_json` and every surface's answer carry, and a
        record per row has no place in either."""
        out = asdict(self)
        out.pop("appended_entries")
        out.pop("written_rows")
        return out


@dataclass
class CommitResult:
    # None when an API ingest stored nothing, and so made no batch.
    batch_id: int | None
    inserted: int = 0
    already_imported: int = 0
    before_start: int = 0
    after_end: int = 0
    not_imported: int = 0
    possible_duplicates: int = 0
    uncategorized: int = 0
    # API rows on an account with no import account, stored flagged
    # `unmapped_account`; a file commit refuses those.
    unmapped: int = 0
    # API rows held as a possible duplicate of a row Monarch re-created under
    # a new id; that row is flagged `source_missing`.
    replaced: int = 0
    by_method: dict[str, int] = field(default_factory=dict)
    # Rows stored `model_state='pending'`; not recorded in `counts_json`.
    model_pending: int = 0
    parse_errors: int = 0
    booking: BookingResult = field(default_factory=BookingResult)
    out_of_range: list[dict] = field(default_factory=list)
    overlaps: list[dict] = field(default_factory=list)


# -----------------------------------------------------------------------------
# Fingerprint and occurrence
# -----------------------------------------------------------------------------


def normalize_description(text: str) -> str:
    return " ".join(str(text or "").upper().split())


def amount_cents(amount: Any) -> int:
    return int((Decimal(str(amount)) * 100).to_integral_value())


def _amount_text(amount: Any) -> str:
    return str(Decimal(str(amount)).quantize(_CENTS))


def fingerprint(txn: NormalizedTransaction, source: str) -> str:
    """sha256 over source, source account, date, cents and the normalized
    description, plus the currency when it is not USD.

    The fields are hashed as a JSON list, so a separator inside one field
    cannot make two different rows collide. USD adds nothing, so every
    fingerprint stored before rows had a currency still matches.
    """
    description = txn.description or txn.payee
    key = [
        source,
        txn.account_name,
        txn.date.isoformat(),
        amount_cents(txn.amount),
        normalize_description(description),
    ]
    if txn.currency != "USD":
        key.append(txn.currency)
    encoded = json.dumps(key, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def number_occurrences(fingerprints: Iterable[str]) -> list[int]:
    """1, 2, 3 for each repeat of a fingerprint, in the order given."""
    seen: Counter[str] = Counter()
    out: list[int] = []
    for value in fingerprints:
        seen[value] += 1
        out.append(seen[value])
    return out


# -----------------------------------------------------------------------------
# Routes, as far as intake needs them
# -----------------------------------------------------------------------------


def _ledger_names(ledgers: Iterable[Any]) -> list[str]:
    names: list[str] = []
    for entry in ledgers:
        name = entry.get("name") if isinstance(entry, Mapping) else entry
        if isinstance(name, str) and name:
            names.append(name.lower())
    return names


def effective_routes(routes: Sequence[dict], ledgers: Iterable[Any]) -> list[dict]:
    """The stored routes, or the first ledger taking everything when none route.

    Only `all` and `tagged` rows route, and not when their ledger is archived
    (`archived_at` set on any of its rows: pass `list_ledger_settings` to see
    the `none` rows too). With no route left, the first ledger not archived
    takes everything, which is the state a user with one ledger is always in.
    """
    archived = {
        str(route.get("ledger", "")).lower()
        for route in routes if route.get("archived_at")
    }
    live = [
        route for route in routes
        if route.get("takes") in ("all", "tagged")
        and str(route.get("ledger", "")).lower() not in archived
    ]
    if live:
        return live
    names = [name for name in _ledger_names(ledgers) if name not in archived]
    if not names:
        return []
    return [{
        "ledger": names[0], "takes": "all", "tag": "",
        "default_contra": "", "hold_model_routing": True,
        "books_from": None, "adopts_profile": "",
    }]


def _household_route(routes: Sequence[dict], ledgers: Iterable[Any]) -> dict | None:
    names = set(_ledger_names(ledgers))
    for route in effective_routes(routes, ledgers):
        if route.get("takes") == "all" and str(route.get("ledger", "")).lower() in names:
            return route
    return None


def household_ledger(routes: Sequence[dict], ledgers: Iterable[Any]) -> str | None:
    """The ledger that takes everything, lowercased, or None when none does."""
    route = _household_route(routes, ledgers)
    return str(route["ledger"]).lower() if route is not None else None


def ledger_accounts_by_key(
    routes: Sequence[dict], ledgers: Iterable[Any], accounts: Sequence[dict],
) -> dict[tuple[str, str], str]:
    """`(source, source_account)` to the account its rows book against in the
    household ledger: the import account's mapping there, else the route's
    `default_contra`. What a `ledger_account` rule condition reads.

    Resolved from the import accounts as they are now and never stored on a
    row, so remapping an import account and applying a rule follows the new
    mapping. Empty when no ledger takes everything; an account with no import
    account has no entry, and its rows match no `ledger_account` condition.
    """
    route = _household_route(routes, list(ledgers))
    if route is None:
        return {}
    household = str(route["ledger"]).lower()
    default = route.get("default_contra") or ""
    out: dict[tuple[str, str], str] = {}
    for account in accounts:
        mapped = (account.get("ledgers") or {}).get(household) or default
        if mapped:
            out[(account.get("source"), account.get("source_account"))] = mapped
    return out


def _explicit_household_account(account: Mapping | None, household: str | None) -> str | None:
    """The account an import account names for the household ledger, or None.

    Only an explicit mapping: two accounts falling back to the route's
    `default_contra` are not on one account for the overlap notice or the
    cross-source duplicate check.
    """
    if account is None or household is None:
        return None
    return (account.get("ledgers") or {}).get(household) or None


def _cross_source_peers(
    account: Mapping | None, source: str, accounts: Sequence[dict], household: str | None,
) -> list[tuple[str, str]]:
    """`(source, source_account)` of every other source's import account
    mapped to the same explicit household account as `account`."""
    target = _explicit_household_account(account, household)
    if target is None:
        return []
    return [
        (other["source"], other["source_account"])
        for other in accounts
        if other.get("source") != source
        and _explicit_household_account(other, household) == target
    ]


def _overlap_side(account: Mapping) -> dict:
    return {
        key: account.get(key)
        for key in ("id", "source", "source_account", "label", "starts_on", "ends_on")
    }


def source_overlaps(
    accounts: Sequence[dict], routes: Sequence[dict], ledgers: Iterable[Any],
) -> list[dict]:
    """Pairs of enabled import accounts of two sources whose date ranges
    overlap on one explicit household account.

    Each is `{"ledger", "account", "from", "until", "import_accounts"}`, the
    overlap's bounds None where it is open, and the pair in id order. A
    notice, not a refusal: two cards may post to one liability account, and
    rows in an overlap are caught by the cross-source duplicate check.
    """
    household = household_ledger(routes, ledgers)
    if household is None:
        return []
    mapped = [
        (account, _explicit_household_account(account, household))
        for account in sorted(accounts, key=lambda a: a.get("id") or 0)
        if account.get("enabled", True)
    ]
    mapped = [(account, target) for account, target in mapped if target]
    out: list[dict] = []
    for i, (first, target) in enumerate(mapped):
        for second, other in mapped[i + 1:]:
            if other != target or first.get("source") == second.get("source"):
                continue
            starts = [a["starts_on"] for a in (first, second) if a.get("starts_on")]
            ends = [a["ends_on"] for a in (first, second) if a.get("ends_on")]
            start = max(starts) if starts else None
            end = min(ends) if ends else None
            if start is not None and end is not None and start >= end:
                continue
            out.append({
                "ledger": household, "account": target, "from": start, "until": end,
                "import_accounts": [_overlap_side(first), _overlap_side(second)],
            })
    out.sort(key=lambda notice: (
        notice["account"], [side["id"] or 0 for side in notice["import_accounts"]],
    ))
    return out


# -----------------------------------------------------------------------------
# The duplicate check
# -----------------------------------------------------------------------------


def find_near_duplicate(
    conn: sqlite3.Connection,
    *,
    source: str,
    source_account: str,
    txn_date: str,
    amount: str,
    fingerprint: str,
    source_id: str = "",
    peers: Sequence[tuple[str, str]] = (),
) -> dict | None:
    """What a row may duplicate: ``{"kind": "import", "id": n}`` or None.

    Same source: a stored row from the same source account with the same
    amount, dated within three days, under a different fingerprint (a
    description the source changed). Not for a row carrying the source's own
    id, which is authoritative: on a card that half would hold every pair of
    same-amount charges a few days apart. Other sources: a stored row on one
    of ``peers`` (another source's import accounts mapped to the same explicit
    household account) for the same absolute amount within three days, which
    is one purchase seen by two sources. The nearest date wins, then the
    lowest id.
    """
    window = (f"-{DUPLICATE_WINDOW_DAYS} days", f"+{DUPLICATE_WINDOW_DAYS} days")
    if not source_id:
        row = conn.execute(
            "SELECT id FROM money_transactions "
            "WHERE source = ? AND source_account = ? AND amount = ? AND fingerprint != ? "
            "AND txn_date BETWEEN date(?, ?) AND date(?, ?) "
            "ORDER BY abs(julianday(txn_date) - julianday(?)), id LIMIT 1",
            (source, source_account, _amount_text(amount), fingerprint,
             txn_date, window[0], txn_date, window[1], txn_date),
        ).fetchone()
        if row is not None:
            return {"kind": "import", "id": row[0]}
    if not peers:
        return None
    clauses = " OR ".join("(source = ? AND source_account = ?)" for _ in peers)
    pairs = [value for pair in peers for value in pair]
    absolute = float(abs(Decimal(str(amount))))
    row = conn.execute(
        f"SELECT id FROM money_transactions WHERE ({clauses}) "
        "AND abs(abs(CAST(amount AS REAL)) - ?) < 0.005 "
        "AND txn_date BETWEEN date(?, ?) AND date(?, ?) "
        "ORDER BY abs(julianday(txn_date) - julianday(?)), id LIMIT 1",
        (*pairs, absolute, txn_date, window[0], txn_date, window[1], txn_date),
    ).fetchone()
    if row is not None:
        return {"kind": "import", "id": row[0]}
    return None


# -----------------------------------------------------------------------------
# Staging
# -----------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).strftime(_TIME_FORMAT)


@contextmanager
def _write_txn(conn: sqlite3.Connection):
    """One write transaction, or the caller's when one is already open."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _txn_to_json(txn: NormalizedTransaction) -> str:
    return json.dumps({
        "date": txn.date.isoformat(),
        "amount": _amount_text(txn.amount),
        "payee": txn.payee,
        "description": txn.description,
        "category": txn.category,
        "subcategory": txn.subcategory,
        "txn_type": txn.txn_type,
        "account_name": txn.account_name,
        "notes": txn.notes,
        "raw": txn.raw,
        "currency": txn.currency,
    }, ensure_ascii=False)


def _txn_from_json(text: str) -> NormalizedTransaction:
    data = json.loads(text)
    return NormalizedTransaction(
        date=date.fromisoformat(data["date"]),
        amount=Decimal(data["amount"]),
        payee=data.get("payee", ""),
        category=data.get("category", ""),
        account_name=data.get("account_name", ""),
        notes=data.get("notes", ""),
        raw=data.get("raw") or {},
        description=data.get("description", ""),
        subcategory=data.get("subcategory", ""),
        txn_type=data.get("txn_type", ""),
        currency=data.get("currency", "USD"),
    )


def _readable_sources() -> str:
    return ", ".join(sorted(_PARSERS))


def _account_currencies(conn: sqlite3.Connection, source: str) -> dict[str, str]:
    """`source`'s import accounts that fix a currency, by source account.

    Read at staging, so an account's currency set after a file is staged
    reaches only the next upload of it. Empty when the config store's table
    is not there yet (a database no config call has opened).
    """
    try:
        rows = conn.execute(
            "SELECT source_account, currency FROM import_accounts"
            " WHERE source = ? AND currency != ''",
            (source,),
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {row[0]: row[1] for row in rows}


def stage_file(
    conn: sqlite3.Connection,
    path: Path | str,
    *,
    source: str | None = None,
    filename: str | None = None,
    conversion: Mapping[str, Any] | None = None,
) -> StagedBatch:
    """Parse a file into a staged batch. Writes nothing to the store.

    `source` is detected from the header when not given. A file no reader
    takes raises `StagingError` naming the sources tried; a parse error on
    some rows does not, and those rows are reported by line and column.
    `conversion` (`id`, `method`, `filename`, `sha256`, `layout_id`) is kept
    in the batch's counts when the file is a converted statement.
    """
    path = Path(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise StagingError(f"Cannot read the file ({type(exc).__name__})") from exc
    if source is None:
        source = detect_source(path)
        if source is None or source not in _PARSERS:
            labels = " or ".join(_SOURCE_LABELS[name] for name in sorted(_PARSERS))
            raise StagingError(
                f"This doesn't look like a {labels} export "
                f"(tried: {_readable_sources()})"
            )
    elif source not in _PARSERS:
        known = "a known" if source in IMPORT_SOURCES else "an unknown"
        raise StagingError(
            f"{source} is {known} source this import does not read "
            f"(it reads: {_readable_sources()})"
        )
    try:
        parsed = _PARSERS[source](path, _account_currencies(conn, source))
    except ValueError as exc:
        raise StagingError(str(exc)) from exc

    errors = [
        {"line": e.line, "column": e.column, "message": e.message}
        for e in parsed.errors
    ]
    sha = hashlib.sha256(data).hexdigest()
    name = filename if filename is not None else path.name
    stage_counts = {
        "rows": len(parsed.rows),
        "renamed_by_fidelity": parsed.renamed_by_fidelity,
        "title": parsed.title,
        "parse_errors": errors,
    }
    ignored = list(getattr(parsed, "ignored_columns", None) or [])
    if ignored:
        stage_counts["ignored_columns"] = ignored
    if conversion is not None:
        stage_counts["conversion"] = dict(conversion)
    with _write_txn(conn):
        cur = conn.execute(
            "INSERT INTO money_import_batches(source, filename, sha256, state, "
            "counts_json, created_at) VALUES (?, ?, ?, 'staged', ?, ?)",
            (source, name, sha, json.dumps(stage_counts), _now()),
        )
        batch_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO money_import_staged_rows(batch_id, n, raw_json) VALUES (?, ?, ?)",
            [(batch_id, n, _txn_to_json(txn)) for n, txn in enumerate(parsed.rows, 1)],
        )
    logger.info(
        "money_intake_staged batch=%s rows=%d errors=%d",
        batch_id, len(parsed.rows), len(errors),
    )
    return StagedBatch(
        batch_id=batch_id, source=source, filename=name, sha256=sha,
        row_count=len(parsed.rows), errors=errors,
        renamed_by_fidelity=parsed.renamed_by_fidelity, title=parsed.title,
    )


# -----------------------------------------------------------------------------
# The plan: what a commit would do with each row
# -----------------------------------------------------------------------------


@dataclass
class _PlannedRow:
    n: int
    txn: NormalizedTransaction
    fingerprint: str
    occurrence: int
    state: str
    account: dict | None = None
    duplicate_of: dict | None = None
    cls: rule_engine.Classification | None = None
    class_method: str = "none"
    firm_slots: list[str] = field(default_factory=list)
    # Stored although its account has no import account (an API ingest).
    unmapped: bool = False
    txn_id: int | None = None


def _load_batch(conn: sqlite3.Connection, batch_id: int, *, staged: bool = True) -> dict:
    row = conn.execute(
        "SELECT * FROM money_import_batches WHERE id = ?", (batch_id,),
    ).fetchone()
    if row is None:
        raise BatchNotFound(f"no import batch {batch_id}")
    batch = dict(row)
    if staged and batch["state"] != "staged":
        raise BatchStateError(f"import batch {batch_id} is {batch['state']}, not staged")
    batch["counts"] = json.loads(batch["counts_json"] or "{}")
    return batch


def _staged_rows(conn: sqlite3.Connection, batch_id: int) -> list[tuple[int, NormalizedTransaction]]:
    return [
        (row[0], _txn_from_json(row[1]))
        for row in conn.execute(
            "SELECT n, raw_json FROM money_import_staged_rows WHERE batch_id = ? ORDER BY n",
            (batch_id,),
        ).fetchall()
    ]


def _class_method(cls: rule_engine.Classification, hints: Container[int]) -> str:
    """`rule` when any hit is from a rule that is not a hint, `seed` when every
    hit is a hint's (a shipped rule's or one the user marked), `none` when none."""
    rule_ids = {hit.rule_id for hit in cls.hits}
    if not rule_ids:
        return "none"
    if any(rule_id not in hints for rule_id in rule_ids):
        return "rule"
    return "seed"


def _firm_slots(cls: rule_engine.Classification, hints: Container[int]) -> list[str]:
    """The slots a rule that is not a hint filled, which the model leaves alone.

    A skip everywhere closes everything, whoever set it: a skipped row books
    nowhere and the model does not un-skip one.
    """
    if cls.skip:
        return ["skip"]
    return sorted({hit.slot for hit in cls.hits if hit.rule_id not in hints})


def _legacy_firm_slots(row: Mapping) -> set[str]:
    """What a row stored before `firm_slots_json` had firm, from its own columns.

    Then every rule but a seed was firm, so a `rule` row's rule-filled columns
    are firm and a `seed`, `none` or `model` row has nothing firm. A seed's
    category beside a firm rule's tags reads as firm too: the safe side.
    """
    if row["skip"]:
        return {"skip"}
    if row["class_method"] != "rule":
        return set()
    firm: set[str] = set()
    if row["category_id"] is not None:
        firm.add("category")
    if row["payee"] is not None:
        firm.add("payee")
    if row["notes"] is not None:
        firm.add("notes")
    if _json_list(row["rule_tags_json"]):
        firm.add("tags")
    for ledger, slots in _json_object(row["book_json"]).items():
        for slot in slots:
            firm.add(f"book:{ledger}:{slot}")
    return firm


def firm_slots_of(row: Mapping) -> set[str]:
    """A stored row's firm slots: `firm_slots_json`, or derived for an older row."""
    raw = row["firm_slots_json"] if "firm_slots_json" in row.keys() else None
    if raw is None:
        return _legacy_firm_slots(row)
    return {str(slot) for slot in _json_list(raw)}


# What closes a row's category to the model: a firm category, a firm posting
# in every ledger (`rules.book_accounts` takes it before the category), a skip.
_CATEGORY_CLOSERS = frozenset({"category", "book::posting", "skip"})


def category_open(firm: Iterable[str], splits: Sequence[SplitPart] = ()) -> bool:
    """Whether the model may set or replace a row's category.

    Closed too when the row's split names a category on every part: the
    row's own category then reaches no posting.
    """
    if _every_part_categorized(splits):
        return False
    return not (_CATEGORY_CLOSERS & set(firm))


def wants_model(class_method: str, firm: Iterable[str], splits: Sequence[SplitPart] = ()) -> bool:
    """Whether a row goes to the model pass: no person classified it, and no
    firm rule decided its category."""
    return class_method in MODEL_PASS_METHODS and category_open(firm, splits)


def row_splits(row: Mapping) -> tuple[SplitPart, ...]:
    """A stored row's split, or a planned column set's (no `id` yet)."""
    keys = row.keys()
    return parts_from_json(row["splits_json"], txn_id=row["id"] if "id" in keys else None)


def _rule_ids(cls: rule_engine.Classification) -> list[int]:
    out: list[int] = []
    for hit in cls.hits:
        if hit.rule_id not in out:
            out.append(hit.rule_id)
    return out


def _book_dict(cls: rule_engine.Classification) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for (ledger, slot), account in sorted(cls.book.items()):
        out.setdefault(ledger, {})[slot] = account
    return out


def _every_part_categorized(splits: Sequence[SplitPart]) -> bool:
    return bool(splits) and all(part.category_id is not None for part in splits)


def _is_uncategorized(cls: rule_engine.Classification) -> bool:
    return (
        not cls.skip and cls.category_id is None and ("", "posting") not in cls.book
        and not _every_part_categorized(cls.splits)
    )


def _next_occurrence(conn: sqlite3.Connection, fp: str, taken: dict[str, int]) -> int:
    """The next free occurrence for a fingerprint: past every stored one and
    every one this plan has already given out."""
    if fp not in taken:
        stored = conn.execute(
            "SELECT COALESCE(MAX(occurrence), 0) FROM money_transactions WHERE fingerprint = ?",
            (fp,),
        ).fetchone()[0]
        taken[fp] = stored + 1
    occurrence = taken[fp]
    taken[fp] += 1
    return occurrence


def _range_state(account: Mapping, txn_date: str) -> str | None:
    """Why an import account does not take a row dated `txn_date`, or None when it does."""
    if not account.get("enabled", True):
        return "not_imported"
    if account.get("starts_on") and txn_date < account["starts_on"]:
        return "before_start"
    if account.get("ends_on") and txn_date >= account["ends_on"]:
        return "after_end"
    return None


def _replaced_row(
    conn: sqlite3.Connection,
    source: str,
    fp: str,
    fetched_ids: Container[str],
    claimed: set[int],
) -> dict | None:
    """A stored row of `source` with this fingerprint whose id the fetch did not
    return: the transaction Monarch re-created under a new id. A row the user
    removed, or one already claimed as replaced, is not offered again.

    The old row is not flagged missing here: it may only have dropped out of
    this fetch at a page edge (`_fetch_all_pages`). `apply_source_changes`
    flags it on its second absence, and releases the new row if it returns.
    """
    for txn_id, old_id, skip, detail in conn.execute(
        "SELECT id, source_id, skip, review_detail_json FROM money_transactions"
        " WHERE source = ? AND fingerprint = ? AND source_id != '' ORDER BY occurrence, id",
        (source, fp),
    ):
        if old_id in fetched_ids or skip or txn_id in claimed:
            continue
        notes = _json_object(detail)
        if any((notes.get(key) or {}).get("replaced_by") for key in _ABSENCE_NOTES):
            continue
        claimed.add(txn_id)
        return {"kind": "replaced", "id": txn_id}
    return None


def plan_rows(
    conn: sqlite3.Connection,
    source: str,
    rows: Sequence[NormalizedTransaction],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    fetched_ids: Container[str] | None = None,
    keep_unmapped: bool = False,
) -> list[_PlannedRow]:
    """What storing `rows` from `source` would do with each, against the store now.

    The one planner for a staged file and a fetch; `n` is the row's place
    from 1, the staged numbering. A file row's occurrence is its repeat count
    in the file. A row carrying the source's own id is matched on that id
    alone (before anything else, so a stored id is `already_imported` whatever
    its account says now), and a new one takes the next occurrence free for
    its fingerprint, so two identical purchases under two ids both store, in
    one fetch or across two. With `fetched_ids` (every id the fetch
    returned), a new id whose fingerprint a stored row carries that the
    fetch did not return is a possible duplicate of that row. With
    `keep_unmapped` a row with no import account is planned as any other and
    marked `unmapped`, for an ingest to store flagged. Called inside the
    commit's write transaction, the plan is what the commit stores.
    """
    rows = list(rows)
    fingerprints = [fingerprint(txn, source) for txn in rows]
    file_occurrences = number_occurrences(fingerprints)
    by_account = {a["source_account"]: a for a in accounts if a.get("source") == source}
    ledgers = list(ledgers)
    household = household_ledger(routes, ledgers)
    ledger_accounts = ledger_accounts_by_key(routes, ledgers, accounts)
    scoped = rule_engine.rules_v2_in_scope(rules, source)
    hints = rule_engine.hint_ids(scoped)
    seen_ids: set[str] = set()
    taken: dict[str, int] = {}
    claimed: set[int] = set()

    plan: list[_PlannedRow] = []
    for n, (txn, fp, file_occurrence) in enumerate(zip(rows, fingerprints, file_occurrences), 1):
        source_id = txn.source_id or ""
        account = by_account.get(txn.account_name)
        row = _PlannedRow(n, txn, fp, 0 if source_id else file_occurrence, "new", account=account)
        txn_date = txn.date.isoformat()
        out_of_range = _range_state(account, txn_date) if account is not None else None
        if source_id and (source_id in seen_ids or conn.execute(
            "SELECT 1 FROM money_transactions WHERE source = ? AND source_id = ?",
            (source, source_id),
        ).fetchone() is not None):
            row.state = "already_imported"
        elif account is None and not keep_unmapped:
            row.state = "unmapped"
        elif out_of_range is not None:
            row.state = out_of_range
        elif not source_id and conn.execute(
            "SELECT 1 FROM money_transactions WHERE fingerprint = ? AND occurrence = ?",
            (fp, file_occurrence),
        ).fetchone() is not None:
            row.state = "already_imported"
        else:
            row.unmapped = account is None
            if source_id and fetched_ids is not None:
                row.duplicate_of = _replaced_row(conn, source, fp, fetched_ids, claimed)
            if row.duplicate_of is None:
                row.duplicate_of = find_near_duplicate(
                    conn, source=source, source_account=txn.account_name,
                    txn_date=txn_date, amount=txn.amount, fingerprint=fp, source_id=source_id,
                    peers=_cross_source_peers(account, source, accounts, household),
                )
            if row.duplicate_of is not None:
                row.state = "possible_duplicate"
        if row.state in _STORED_STATES:
            if source_id:
                seen_ids.add(source_id)
                row.occurrence = _next_occurrence(conn, fp, taken)
            subject = replace(
                txn, ledger_account=ledger_accounts.get((source, txn.account_name), ""),
            )
            row.cls = rule_engine.classify(subject, scoped)
            row.class_method = _class_method(row.cls, hints)
            row.firm_slots = _firm_slots(row.cls, hints)
        plan.append(row)
    return plan


def _plan(
    conn: sqlite3.Connection,
    batch: dict,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
) -> list[_PlannedRow]:
    staged = [txn for _, txn in _staged_rows(conn, batch["id"])]
    return plan_rows(
        conn, batch["source"], staged,
        ledgers=ledgers, routes=routes, accounts=accounts, rules=rules,
    )


def _unmapped_accounts(plan: Sequence[_PlannedRow]) -> list[dict]:
    grouped: dict[str, list[str]] = {}
    for row in plan:
        if row.state == "unmapped":
            grouped.setdefault(row.txn.account_name, []).append(row.txn.date.isoformat())
    return [
        {"source_account": name, "rows": len(dates),
         "first_date": min(dates), "last_date": max(dates)}
        for name, dates in sorted(grouped.items())
    ]


def _not_imported(plan: Sequence[_PlannedRow]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for row in plan:
        if row.state == "not_imported":
            entry = grouped.setdefault(row.txn.account_name, {
                "source_account": row.txn.account_name,
                "label": (row.account or {}).get("label", ""),
                "rows": 0,
            })
            entry["rows"] += 1
    return [grouped[name] for name in sorted(grouped)]


def _out_of_range(plan: Sequence[_PlannedRow]) -> list[dict]:
    grouped: dict[str, dict] = {}
    for row in plan:
        if row.state in ("before_start", "after_end"):
            entry = grouped.setdefault(row.txn.account_name, {
                "source_account": row.txn.account_name,
                "label": (row.account or {}).get("label", ""),
                "before_start": 0,
                "after_end": 0,
            })
            entry[row.state] += 1
    return [grouped[name] for name in sorted(grouped)]


def _plan_overlaps(
    plan: Sequence[_PlannedRow],
    accounts: Sequence[dict],
    routes: Sequence[dict],
    ledgers: Iterable[Any],
) -> list[dict]:
    """The overlap notices naming an import account one of the plan's rows is on."""
    ids = {row.account.get("id") for row in plan if row.account is not None}
    return [
        notice for notice in source_overlaps(accounts, routes, ledgers)
        if any(side["id"] in ids for side in notice["import_accounts"])
    ]


def _classification_view(
    row: _PlannedRow, categories: Mapping[int, Category] | None,
) -> dict:
    cls = row.cls or rule_engine.Classification()
    category = (categories or {}).get(cls.category_id) if cls.category_id is not None else None
    return {
        "class_method": row.class_method,
        "payee": cls.payee,
        "category_id": cls.category_id,
        "category_label": category_label(category) if category is not None else None,
        "tags": list(cls.tags),
        "notes": cls.notes,
        "skip": cls.skip,
        "skip_ledgers": sorted(cls.skip_ledgers),
        "splits": json.loads(parts_to_json(cls.splits)),
        "rule_ids": _rule_ids(cls),
    }


def _preview_ledgers(
    conn: sqlite3.Connection,
    source: str,
    row: _PlannedRow,
    *,
    routes: Sequence[dict],
    ledgers: list,
    accounts: Mapping[tuple, dict],
    categories: Mapping[int, Category],
    currencies: dict[str, CurrencyRules],
) -> list[dict]:
    """The ledgers a planned row would book into once stored, each with the
    state it would take there (`book`, `held`, `excluded` or `legacy`) and why.
    `currencies` is the preview's `_ledger_currencies` cache.

    A possible duplicate books nowhere until it is decided; its row's `state`
    says so, and this names where it would go. A split that does not fit the
    amount books nowhere either: the commit flags it `split_unfit`, so each
    ledger is `held` with that reason.
    """
    cls = row.cls or rule_engine.Classification()
    try:
        targets = ledger_parts(cls, row.txn, routes, ledgers)
    except SplitUnfit:
        return [
            {"ledger": route["ledger"], "held": True, "state": "held", "reason": "split_unfit"}
            for route in target_ledgers(cls, routes, ledgers).routes
        ]
    # Before the model pass every tag is a rule's.
    rule_tags = {str(tag).lower() for tag in cls.tags}
    unstored = {
        "source": source, "source_id": row.txn.source_id or "",
        "txn_date": row.txn.date.isoformat(), "amount": _amount_text(row.txn.amount),
        "book_into_json": "[]", "confirmed_at": None, "class_method": row.class_method,
    }
    account = accounts.get((source, row.txn.account_name))
    paths = _ledger_paths(ledgers)
    out: list[dict] = []
    for route in targets.routes:
        gate = _booking_gate(
            conn, unstored, cls, row.txn, route, account, categories, rule_tags,
            parts=targets.parts[route["ledger"]],
            currencies=_ledger_currencies(currencies, paths, route["ledger"]),
        )
        out.append({
            "ledger": route["ledger"],
            "held": gate is not None and gate.state == "held",
            "state": gate.state if gate is not None else "book",
            "reason": gate.reason if gate is not None else "",
        })
    return out


def preview(
    conn: sqlite3.Connection,
    batch_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
) -> Preview:
    """What committing a staged batch would do now. Reads only."""
    ledgers = list(ledgers)
    batch = _load_batch(conn, batch_id)
    plan = _plan(conn, batch, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules)
    by_account = _accounts_by_key(accounts)
    currencies: dict[str, CurrencyRules] = {}
    stage_counts = batch["counts"]
    parse_errors = list(stage_counts.get("parse_errors") or [])
    renamed = int(stage_counts.get("renamed_by_fidelity") or 0)
    states = Counter(row.state for row in plan)
    counts = {state: states.get(state, 0) for state in ROW_STATES}
    counts.update({
        "rows": len(plan),
        "parse_errors": len(parse_errors),
        "renamed_by_fidelity": renamed,
    })
    rows = [
        {
            "n": row.n,
            "date": row.txn.date.isoformat(),
            "description": row.txn.description,
            "amount": _amount_text(row.txn.amount),
            "currency": row.txn.currency,
            "source_account": row.txn.account_name,
            "src_category": row.txn.category,
            "src_subcategory": row.txn.subcategory,
            "src_type": row.txn.txn_type,
            "state": row.state,
            "duplicate_of": row.duplicate_of,
            "classification": _classification_view(row, categories),
            "ledgers": _preview_ledgers(
                conn, batch["source"], row, routes=routes, ledgers=ledgers,
                accounts=by_account, categories=categories or {}, currencies=currencies,
            ),
        }
        for row in plan if row.state in _STORED_STATES
    ]
    earlier = conn.execute(
        "SELECT committed_at FROM money_import_batches "
        "WHERE sha256 = ? AND state = 'committed' AND id != ? "
        "ORDER BY committed_at DESC LIMIT 1",
        (batch["sha256"], batch_id),
    ).fetchone()
    notices = [RENAMED_NOTICE.format(n=renamed)] if renamed else []
    ignored = stage_counts.get("ignored_columns") or []
    if ignored:
        notices.append(IGNORED_COLUMNS_NOTICE.format(names=", ".join(ignored)))
    return Preview(
        batch_id=batch_id,
        source=batch["source"],
        filename=batch["filename"],
        title=stage_counts.get("title") or "",
        sha256=batch["sha256"],
        created_at=batch["created_at"],
        previously_imported_at=earlier[0] if earlier is not None else None,
        counts=counts,
        rows=rows,
        unmapped_accounts=_unmapped_accounts(plan),
        not_imported=_not_imported(plan),
        parse_errors=parse_errors,
        notices=notices,
        out_of_range=_out_of_range(plan),
        overlaps=_plan_overlaps(plan, accounts, routes, ledgers),
        conversion=_conversion_of(stage_counts),
    )


# -----------------------------------------------------------------------------
# Commit
# -----------------------------------------------------------------------------


# The provenances a model pass may act on, for a row whose category no firm
# rule decided (`wants_model`). `user` and `model` rows are never sent.
MODEL_PASS_METHODS = ("seed", "none", "rule")


def _insert_transaction(
    conn: sqlite3.Connection, batch: dict, row: _PlannedRow, now: str, *, model_pass: bool = False,
) -> int | None:
    """Store one planned row; its id, or None when its (fingerprint, occurrence) is taken."""
    cls = row.cls or rule_engine.Classification()
    model_state = (
        "pending" if model_pass and wants_model(row.class_method, row.firm_slots, cls.splits)
        else ""
    )
    txn = row.txn
    src = _source_columns(txn)
    flags: list[str] = []
    detail: dict[str, Any] = {}
    if row.state == "possible_duplicate":
        flags.append("possible_duplicate")
        # The re-created row is not found again by the near-duplicate check,
        # which an id-bearing row skips; review reads it from here.
        if (row.duplicate_of or {}).get("kind") == "replaced":
            detail["possible_duplicate"] = dict(row.duplicate_of)
    if row.unmapped:
        flags.append("unmapped_account")
    if _is_uncategorized(cls):
        flags.append("uncategorized")
    cur = conn.execute(
        "INSERT OR IGNORE INTO money_transactions("
        " batch_id, source, source_account, txn_date, amount, description,"
        " src_category, src_subcategory, src_type, raw_json,"
        " source_id, src_payee, src_notes, src_tags_json, fingerprint, occurrence,"
        " payee, category_id, notes, tags_json, rule_tags_json, skip, skip_ledgers_json,"
        " book_json, splits_json, class_method, rule_ids_json, firm_slots_json, model_state,"
        " review_flags_json, review_detail_json, created_at, updated_at, currency"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        " ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            batch["id"], batch["source"], src["source_account"], src["txn_date"],
            src["amount"], src["description"],
            src["src_category"], txn.subcategory, txn.txn_type, src["raw_json"],
            txn.source_id or "", src["src_payee"], src["src_notes"], src["src_tags_json"],
            row.fingerprint, row.occurrence,
            cls.payee, cls.category_id, cls.notes,
            # At commit every tag came from a rule.
            json.dumps(list(cls.tags)), json.dumps(list(cls.tags)), int(cls.skip),
            json.dumps(sorted(cls.skip_ledgers)), json.dumps(_book_dict(cls)),
            parts_to_json(cls.splits),
            row.class_method, json.dumps(_rule_ids(cls)), json.dumps(row.firm_slots),
            model_state, json.dumps(flags), json.dumps(detail), now, now, txn.currency,
        ),
    )
    return cur.lastrowid if cur.rowcount > 0 else None


def _source_columns(txn: NormalizedTransaction) -> dict[str, str]:
    """The stored columns a source supplies, as `_insert_transaction` writes
    them and `apply_source_changes` compares them."""
    return {
        "txn_date": txn.date.isoformat(),
        "amount": _amount_text(txn.amount),
        "description": txn.description or txn.payee,
        "src_payee": txn.payee or "",
        "src_category": txn.category,
        "src_notes": txn.notes or "",
        "src_tags_json": json.dumps([str(tag) for tag in txn.tags or []], ensure_ascii=False),
        "source_account": txn.account_name,
        "raw_json": json.dumps(txn.raw or {}, ensure_ascii=False),
    }


def _store_plan(
    conn: sqlite3.Connection,
    batch: dict | None,
    plan: Sequence[_PlannedRow],
    result: CommitResult,
    now: str,
    *,
    model_pass: bool,
) -> list[int]:
    """Insert a plan's stored rows into `batch` and count every row in `result`.

    Returns the ids stored. `batch` may be None only for a plan storing nothing.
    """
    methods: Counter[str] = Counter()
    inserted_ids: list[int] = []
    for row in plan:
        if row.state == "unmapped":
            result.unmapped += 1
        elif row.state == "before_start":
            result.before_start += 1
        elif row.state == "after_end":
            result.after_end += 1
        elif row.state == "not_imported":
            result.not_imported += 1
        elif row.state == "already_imported":
            result.already_imported += 1
        elif row.state in _STORED_STATES:
            txn_id = _insert_transaction(conn, batch, row, now, model_pass=model_pass)
            if txn_id is None:
                result.already_imported += 1
                continue
            row.txn_id = txn_id
            inserted_ids.append(txn_id)
            result.inserted += 1
            methods[row.class_method] += 1
            if model_pass and wants_model(row.class_method, row.firm_slots, row.cls.splits):
                result.model_pending += 1
            if row.unmapped:
                result.unmapped += 1
            if row.state == "possible_duplicate":
                result.possible_duplicates += 1
                if (row.duplicate_of or {}).get("kind") == "replaced":
                    result.replaced += 1
            if _is_uncategorized(row.cls):
                result.uncategorized += 1
    result.by_method = dict(methods)
    result.out_of_range = _out_of_range(plan)
    return inserted_ids


def _result_counts(result: CommitResult) -> dict:
    """What a batch's `counts_json` records of its commit."""
    return {
        "inserted": result.inserted,
        "already_imported": result.already_imported,
        "before_start": result.before_start,
        "after_end": result.after_end,
        "not_imported": result.not_imported,
        "possible_duplicates": result.possible_duplicates,
        "uncategorized": result.uncategorized,
        "by_method": result.by_method,
    }


def commit_batch(
    conn: sqlite3.Connection,
    batch_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
    model_pass: bool = False,
) -> CommitResult:
    """Store and classify a staged batch's rows, in one transaction, then book them.

    With `model_pass` (`[money] classifier` on), a row no user rule classified
    is booked as it stands and also marked `model_state='pending'`, as is the
    batch when it has any; the caller then queues the request
    (`classify_requests.queue_classification`).

    Raises `UnmappedAccountsError` while any row's account is unmapped, and
    `BatchStateError` for a batch that is not staged. The staged rows are
    deleted once stored. The stored rows are then booked by `sync_bookings`,
    after the store's transaction has committed, so a ledger that refuses its
    entries leaves the rows stored for a retry (`sync_batch`). `ledgers` are
    `{name, path}` entries; a ledger with no path books nothing.
    """
    ledgers = list(ledgers)
    inserted_ids: list[int] = []
    with _write_txn(conn):
        batch = _load_batch(conn, batch_id)
        plan = _plan(conn, batch, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules)
        unmapped = sorted({row.txn.account_name for row in plan if row.state == "unmapped"})
        if unmapped:
            raise UnmappedAccountsError(unmapped)

        result = CommitResult(
            batch_id=batch_id,
            parse_errors=len(batch["counts"].get("parse_errors") or []),
            overlaps=_plan_overlaps(plan, accounts, routes, ledgers),
        )
        now = _now()
        inserted_ids = _store_plan(conn, batch, plan, result, now, model_pass=model_pass)
        counts = {**batch["counts"], **_result_counts(result)}
        pending = result.model_pending > 0
        conn.execute(
            "UPDATE money_import_batches SET state = 'committed', committed_at = ?, "
            "counts_json = ?, model_state = ? WHERE id = ?",
            (now, json.dumps(counts), "pending" if pending else "", batch_id),
        )
        conn.execute("DELETE FROM money_import_staged_rows WHERE batch_id = ?", (batch_id,))
        # The store holds the rows now; the conversion keeps its sha256 only.
        conn.execute(
            "UPDATE money_import_conversions SET csv_text = NULL WHERE batch_id = ?", (batch_id,),
        )
    logger.info(
        "money_intake_committed batch=%s inserted=%d already=%d duplicates=%d",
        batch_id, result.inserted, result.already_imported, result.possible_duplicates,
    )

    if inserted_ids:
        result.booking = _sync(
            conn, inserted_ids, ledgers=ledgers, routes=routes,
            accounts=accounts, categories=categories,
        )
    counts["booking"] = result.booking.as_dict()
    with _write_txn(conn):
        conn.execute(
            "UPDATE money_import_batches SET counts_json = ? WHERE id = ?",
            (json.dumps(counts), batch_id),
        )
    return result


def ingest_rows(
    conn: sqlite3.Connection,
    source: str,
    rows: Iterable[NormalizedTransaction],
    *,
    kind: str,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
    model_pass: bool = False,
    fetched_ids: Iterable[str] | None = None,
) -> CommitResult:
    """Store and classify rows an API source fetched, then book them.

    `commit_batch` without the staged file, for an unattended sync: it plans
    and stores in one write transaction and refuses nothing for a person to
    fix. A row on an account with no import account is stored flagged
    `unmapped_account` and counted in `unmapped`; nothing books it until the
    account is mapped (`rebook_unmapped`). `fetched_ids` are the ids the
    fetch returned, the ids of `rows` when not given: a new id carrying the
    fingerprint of a stored row outside them is held as that row's possible
    duplicate, and that row records the pairing (`_note_replacement`); it is
    flagged `source_missing` only once a second fetch also lacks it. The rows stored go
    into one committed batch of `kind` (`sync` or `backfill`), with no
    filename and a sha256 over their sorted source ids; a call that stores
    nothing makes no batch and answers with `batch_id` None. `model_pass` is
    as for `commit_batch`.
    """
    if source not in INTAKE_SOURCES or source in _PARSERS:
        raise ValueError(f"{source} is not a source the store fetches")
    if kind not in INGEST_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(INGEST_KINDS))
    ledgers = list(ledgers)
    rows = list(rows)
    if fetched_ids is None:
        fetched = {txn.source_id for txn in rows if txn.source_id}
    else:
        fetched = {str(value) for value in fetched_ids}
    result = CommitResult(batch_id=None)
    inserted_ids: list[int] = []
    counts: dict = {}
    with _write_txn(conn):
        plan = plan_rows(
            conn, source, rows, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules,
            fetched_ids=fetched, keep_unmapped=True,
        )
        result.overlaps = _plan_overlaps(plan, accounts, routes, ledgers)
        now = _now()
        batch = None
        if any(row.state in _STORED_STATES for row in plan):
            cur = conn.execute(
                "INSERT INTO money_import_batches(source, filename, sha256, state, kind,"
                " counts_json, created_at, committed_at)"
                " VALUES (?, '', '', 'committed', ?, '{}', ?, ?)",
                (source, kind, now, now),
            )
            batch = {"id": cur.lastrowid, "source": source}
        inserted_ids = _store_plan(conn, batch, plan, result, now, model_pass=model_pass)
        for row in plan:
            if row.txn_id is not None and (row.duplicate_of or {}).get("kind") == "replaced":
                _note_replacement(conn, row.duplicate_of["id"], row.txn_id, now)
        if batch is not None and not inserted_ids:
            conn.execute("DELETE FROM money_import_batches WHERE id = ?", (batch["id"],))
            batch = None
        if batch is not None:
            result.batch_id = batch["id"]
            stored_ids = sorted(r[0] for r in conn.execute(
                "SELECT source_id FROM money_transactions WHERE batch_id = ?", (batch["id"],),
            ))
            counts = {
                "rows": len(plan), "unmapped": result.unmapped, "replaced": result.replaced,
                **_result_counts(result),
            }
            pending = result.model_pending > 0
            conn.execute(
                "UPDATE money_import_batches SET sha256 = ?, counts_json = ?, model_state = ?"
                " WHERE id = ?",
                (hashlib.sha256(json.dumps(stored_ids).encode("utf-8")).hexdigest(),
                 json.dumps(counts), "pending" if pending else "", batch["id"]),
            )
    logger.info(
        "money_intake_ingested source=%s kind=%s batch=%s rows=%d inserted=%d already=%d "
        "unmapped=%d duplicates=%d replaced=%d",
        source, kind, result.batch_id, len(rows), result.inserted, result.already_imported,
        result.unmapped, result.possible_duplicates, result.replaced,
    )
    if not inserted_ids:
        return result

    result.booking = _sync(
        conn, inserted_ids, ledgers=ledgers, routes=routes, accounts=accounts,
        categories=categories,
    )
    counts["booking"] = result.booking.as_dict()
    with _write_txn(conn):
        conn.execute(
            "UPDATE money_import_batches SET counts_json = ? WHERE id = ?",
            (json.dumps(counts), result.batch_id),
        )
    return result


def ingest_preview(
    conn: sqlite3.Connection,
    source: str,
    rows: Iterable[NormalizedTransaction],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    fetched_ids: Iterable[str] | None = None,
) -> dict:
    """What `ingest_rows` would store of `rows`, written nowhere.

    `{"counts", "unmapped", "out_of_range", "overlaps"}`: rows per planned
    state, the new rows on an account with no import account, and the
    notices `ingest_rows` would return. Changes to rows already stored are
    `apply_source_changes`'s and are not counted.
    """
    ledgers = list(ledgers)
    rows = list(rows)
    if fetched_ids is None:
        fetched = {txn.source_id for txn in rows if txn.source_id}
    else:
        fetched = {str(value) for value in fetched_ids}
    plan = plan_rows(
        conn, source, rows, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules,
        fetched_ids=fetched, keep_unmapped=True,
    )
    counts: dict[str, int] = {}
    for row in plan:
        _count(counts, row.state)
    return {
        "counts": counts,
        "unmapped": sum(1 for row in plan if row.unmapped),
        "out_of_range": _out_of_range(plan),
        "overlaps": _plan_overlaps(plan, accounts, routes, ledgers),
    }


# -----------------------------------------------------------------------------
# Booking: making the ledgers match a stored row's classification
# -----------------------------------------------------------------------------

# `legacy`: the entry is the legacy Monarch sync's, which nothing here writes,
# rewrites or removes. `excluded`: dated too long before the ledger's
# `books_from` to hold for review; booked only when released. Mirrored in
# `config_store._BOOKING_STATES`.
BOOKING_STATES = ("booked", "held", "removed", "diverged", "legacy", "excluded")
# Why a booking is held or excluded (`before_books_from`). `currency_not_allowed`:
# an account's `open` excludes the row's currency, which beancount would refuse.
HELD_REASONS = (
    "model_tag", "before_books_from", "possible_legacy_duplicate", "currency_not_allowed",
)
# A diverged booking's reason once the user accepted the hand edit: the
# booking stays diverged, and stops raising the `diverged` review flag.
ACCEPTED_EDIT = "accepted"
# The states no ledger write stands behind, which a pass may let go.
_UNWRITTEN_STATES = ("held", "excluded")
# Review flags `sync_bookings` derives from the row's booking states.
_BOOKING_FLAGS = ("held", "diverged")
# Review flags an accept or a reclassify leaves: each has its own way out
# (a duplicate decision; mapping the account), and `_sync` books neither.
_STICKY_FLAGS = ("possible_duplicate", "unmapped_account")
_ROWS_PER_QUERY = 500
MONARCH_SOURCE = "monarch-api"
# The Monarch lookback a route's grace is reckoned from when it names none.
_DEFAULT_LOOKBACK_DAYS = 30


class TransactionNotFound(LookupError):
    pass


class RuleNotFound(LookupError):
    pass


class ReleaseRefused(ValueError):
    """A per-ledger decision (Book into, Leave out) the row cannot take."""


@dataclass
class RouteTargets:
    """Where one classification books, and the routes it was kept out of.

    `routes` are the routes it books by, each ledger lowercased, and `parts`
    the parts each of those ledgers takes, a zero-cent part included: it
    posts nothing but still counts for the tags every part shares
    (`_entry_tags`). A ledger whose parts are all zero has no route here.
    `archived` and `missing` name the
    ledgers a route would have taken it into, left out because the ledger is
    archived or has no file.
    """

    routes: list[dict] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    parts: dict[str, list[ResolvedPart]] = field(default_factory=dict)

    @property
    def ledgers(self) -> list[str]:
        return [route["ledger"] for route in self.routes]


def _route_takes(route: Mapping, tags: set[str]) -> bool:
    takes = route.get("takes")
    if takes == "all":
        return True
    return takes == "tagged" and str(route.get("tag") or "").lower() in tags


def _posts(parts: Sequence[ResolvedPart]) -> bool:
    return any(part.cents for part in parts)


def _route_parts(
    cls: rule_engine.Classification,
    parts: Sequence[ResolvedPart],
    routes: Sequence[dict],
    ledgers: Iterable[Any],
) -> RouteTargets:
    """Each route's parts: a route takes a part when it would take a row with
    the row's tags plus the part's, unless the part keeps out of its ledger.
    A skip books nowhere and a row-level ledger skip keeps the whole row out."""
    out = RouteTargets()
    if cls.skip:
        return out
    ledgers = list(ledgers)
    row_tags = {str(tag).lower() for tag in cls.tags}
    skipped = {str(name).lower() for name in cls.skip_ledgers}
    names = set(_ledger_names(ledgers))
    tagged = [
        (part, row_tags | {str(tag).lower() for tag in part.tags},
         {str(name).lower() for name in part.skip_ledgers})
        for part in parts
    ]

    def taken(route: Mapping, ledger: str) -> list[ResolvedPart]:
        return [
            part for part, tags, part_skips in tagged
            if ledger not in part_skips and _route_takes(route, tags)
        ]

    for route in routes:
        ledger = str(route.get("ledger", "")).lower()
        if route.get("archived_at") and ledger not in skipped and _posts(taken(route, ledger)):
            out.archived.append(ledger)
    for route in effective_routes(routes, ledgers):
        ledger = str(route.get("ledger", "")).lower()
        if ledger in skipped:
            continue
        mine = taken(route, ledger)
        if not _posts(mine):
            continue
        if ledger not in names:
            out.missing.append(ledger)
            continue
        out.routes.append({**route, "ledger": ledger})
        out.parts[ledger] = mine
    return out


def ledger_parts(
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    routes: Sequence[dict],
    ledgers: Iterable[Any],
) -> RouteTargets:
    """The ledgers a classification books into, each with the parts it takes.

    An unsplit classification is one part, the whole amount, in every ledger
    `target_ledgers` names. A split's parts are resolved against the amount
    first (`splits.resolve`), keeping a zero-cent part for the shared tags
    only, so a ledger left with no part above zero gets no entry. Raises
    `SplitUnfit` when the split's fixed
    parts take more than the amount.

    `routes` is `config_store.list_ledger_settings` (or `list_ledger_routes`);
    `effective_routes` decides which rows route and the first-ledger fallback.
    """
    if cls.skip:
        return RouteTargets()
    return _route_parts(
        cls, resolve_parts(cls.splits, txn.amount, keep_zero=True), routes, ledgers,
    )


def _split_fits(row: Mapping) -> bool:
    """Whether a stored row's split fits its amount; a skipped row books
    nowhere, so its split is never resolved."""
    cls = _row_classification(row)
    if cls.skip:
        return True
    try:
        resolve_parts(cls.splits, Decimal(row["amount"]))
    except SplitUnfit:
        return False
    return True


def target_ledgers(
    cls: rule_engine.Classification,
    routes: Sequence[dict],
    ledgers: Iterable[Any],
    txn: NormalizedTransaction | None = None,
) -> RouteTargets:
    """The ledgers a classification books into: none when skipped, else each
    route that takes everything or takes one of its tags, less its ledger skips.

    `ledger_parts` with `txn`. Without one, or with an amount the split does
    not fit, every part counts as taking a share, so a caller that only needs
    ledger names never raises.
    """
    if txn is not None:
        try:
            return ledger_parts(cls, txn, routes, ledgers)
        except SplitUnfit:
            pass
    nominal = [
        ResolvedPart(1, part.category_id, part.tags, part.skip_ledgers) for part in cls.splits
    ] or [ResolvedPart(1, None, (), ())]
    return _route_parts(cls, nominal, routes, ledgers)


def _json_list(text: str | None) -> list:
    value = json.loads(text or "[]")
    return value if isinstance(value, list) else []


def _json_object(text: str | None) -> dict:
    value = json.loads(text or "{}")
    return value if isinstance(value, dict) else {}


def _row_classification(row: Mapping) -> rule_engine.Classification:
    book: dict[tuple[str, str], str] = {}
    for ledger, slots in json.loads(row["book_json"] or "{}").items():
        for slot, account in slots.items():
            book[(ledger, slot)] = account
    return rule_engine.Classification(
        skip=bool(row["skip"]),
        skip_ledgers=frozenset(str(name).lower() for name in _json_list(row["skip_ledgers_json"])),
        payee=row["payee"],
        category_id=row["category_id"],
        notes=row["notes"],
        tags=tuple(_json_list(row["tags_json"])),
        book=book,
        splits=parts_from_json(row["splits_json"], txn_id=row["id"]),
    )


def _row_txn(row: Mapping, ledger_account: str = "") -> NormalizedTransaction:
    """A stored row as the transaction its first classification saw, so a
    rule matching payee, notes or a tag matches it again on every rerun.

    `ledger_account` is not stored: a rerun passes it from
    `ledger_accounts_by_key`, so a remapped import account counts.
    """
    return NormalizedTransaction(
        date=date.fromisoformat(row["txn_date"]),
        amount=Decimal(row["amount"]),
        payee=row["src_payee"] or row["description"],
        category=row["src_category"],
        account_name=row["source_account"],
        notes=row["src_notes"],
        tags=[str(tag) for tag in _json_list(row["src_tags_json"])],
        source_id=row["source_id"],
        raw=json.loads(row["raw_json"] or "{}"),
        description=row["description"],
        subcategory=row["src_subcategory"],
        txn_type=row["src_type"],
        ledger_account=ledger_account,
        currency=row["currency"],
    )


def _row_ledger_account(row: Mapping, ledger_accounts: Mapping[tuple, str]) -> str:
    return ledger_accounts.get((row["source"], row["source_account"]), "")


def _import_ref(row: Mapping) -> str:
    return f"{row['source']}:{row['id']}"


def _ledger_paths(ledgers: Iterable[Any]) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for entry in ledgers:
        if isinstance(entry, Mapping) and entry.get("name") and entry.get("path"):
            paths[str(entry["name"]).lower()] = Path(entry["path"])
    return paths


def _is_held(row: Mapping, route: Mapping, rule_tags: set[str], row_tags: set[str]) -> bool:
    """A tagged booking whose routing tag no rule supplied and nobody confirmed.

    Only the model supplies a tag otherwise, and a model's tag must not reach
    the ledger behind the tax estimate on its own. A split part's own tags
    come only from a firm rule or the user, so a ledger whose routing tag is
    not among the row's tags (`row_tags`, lowercased) was reached through a
    part's and is not held.
    """
    if route.get("takes") != "tagged" or not route.get("hold_model_routing", True):
        return False
    if row["confirmed_at"] or row["class_method"] == "user":
        return False
    tag = str(route.get("tag") or "").lower()
    return tag in row_tags and tag not in rule_tags


@dataclass
class _Gate:
    """A booking a ledger does not take as an entry now, and why."""

    state: str
    reason: str = ""
    posting: str | None = None
    contra: str | None = None
    # `currency_not_allowed`: the account, the row's currency and what its `open` allows.
    detail: dict | None = None


def _legacy_booking(conn: sqlite3.Connection, row: Mapping, profile: str):
    """The adopted profile's own record of booking this Monarch row, if any."""
    if not profile or row["source"] != MONARCH_SOURCE or not row["source_id"]:
        return None
    return conn.execute(
        "SELECT posted_account, contra_account FROM monarch_synced_transactions "
        "WHERE monarch_transaction_id = ? AND profile = ? AND recategorized_at IS NULL",
        (row["source_id"], profile),
    ).fetchone()


def _near_legacy_entry(
    conn: sqlite3.Connection, row: Mapping, profile: str, contra: str,
) -> bool:
    """A legacy booking of `profile` on `contra`, same absolute amount, within
    three days: the same purchase, already in the ledger by the old path.

    For a Monarch row, a legacy booking whose own id is stored is left out:
    that stored row accounts for it (adopted, or a re-creation the user
    decided on), so it says nothing about this one.
    """
    window = (f"-{DUPLICATE_WINDOW_DAYS} days", f"+{DUPLICATE_WINDOW_DAYS} days")
    sql = (
        "SELECT 1 FROM monarch_synced_transactions m "
        "WHERE m.profile = ? AND m.recategorized_at IS NULL AND m.contra_account = ? "
        "AND m.amount IS NOT NULL AND abs(abs(m.amount) - ?) < 0.005 "
        "AND m.txn_date IS NOT NULL "
        "AND date(m.txn_date) BETWEEN date(?, ?) AND date(?, ?)"
    )
    params: list[Any] = [
        profile, contra, float(abs(Decimal(str(row["amount"])))),
        row["txn_date"], window[0], row["txn_date"], window[1],
    ]
    if row["source_id"]:
        sql += (
            " AND NOT EXISTS (SELECT 1 FROM money_transactions t"
            " WHERE t.source = ? AND t.source_id = m.monarch_transaction_id)"
        )
        params.append(MONARCH_SOURCE)
    return conn.execute(sql + " LIMIT 1", params).fetchone() is not None


def _grace_days(route: Mapping) -> int:
    lookback = route.get("lookback_days")
    if not isinstance(lookback, int) or isinstance(lookback, bool) or lookback < 0:
        lookback = _DEFAULT_LOOKBACK_DAYS
    return lookback + DUPLICATE_WINDOW_DAYS


def _booking_gate(
    conn: sqlite3.Connection,
    row: Mapping,
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    route: Mapping,
    account: Mapping | None,
    categories: Mapping[int, Category],
    rule_tags: set[str],
    *,
    parts: Sequence[ResolvedPart],
    currencies: CurrencyRules,
) -> _Gate | None:
    """Why a row routed into this ledger is not booked there, or None to book it.

    In order: the legacy sync's own entry for this Monarch id (any date);
    dated before the ledger's `books_from`, held within the grace (the
    adopted profile's lookback plus the duplicate window) and excluded
    before it, unless the user released the row (`book_into_json`); a
    currency this ledger refuses (`currencies`, from `_ledger_currencies`:
    an account's `open` excludes it, or check_commodity finds no
    `commodity` directive for it), which no release passes, since beancount
    would refuse the entry; released, which books; a row near a legacy
    entry (a Fidelity row, or a Monarch id the legacy sync never booked,
    which is how a transaction Monarch re-created looks); the model's
    routing tag. Only the last reads `class_method` or `confirmed_at`, so a
    reclassify or an accept releases none of the others. `parts` are the
    ledger's (`ledger_parts`), for the accounts a split posts to.
    """
    ledger = route["ledger"]
    profile = str(route.get("adopts_profile") or "")
    legacy = _legacy_booking(conn, row, profile)
    if legacy is not None:
        return _Gate("legacy", "", legacy[0], legacy[1])
    released = ledger in {str(name).lower() for name in _json_list(row["book_into_json"])}
    books_from = route.get("books_from")
    if not released and books_from and row["txn_date"] < books_from:
        grace_start = date.fromisoformat(books_from) - timedelta(days=_grace_days(route))
        state = "held" if row["txn_date"] >= grace_start.isoformat() else "excluded"
        return _Gate(state, "before_books_from")
    refusal = _currency_refusal(cls, txn, route, account, categories, parts, currencies)
    if refusal is not None:
        return _Gate("held", "currency_not_allowed", detail=refusal)
    if released:
        return None
    if profile:
        fallback = (
            ((account or {}).get("ledgers") or {}).get(ledger) or route.get("default_contra") or ""
        )
        _posting, contra = rule_engine.book_accounts(
            cls, txn, ledger=ledger, categories=categories, fallback_contra=fallback,
        )
        if contra and _near_legacy_entry(conn, row, profile, contra):
            return _Gate("held", "possible_legacy_duplicate")
    if _is_held(row, route, rule_tags, {str(tag).lower() for tag in cls.tags}):
        return _Gate("held", "model_tag")
    return None


def _currency_refusal(
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    route: Mapping,
    account: Mapping | None,
    categories: Mapping[int, Category],
    parts: Sequence[ResolvedPart],
    currencies: CurrencyRules,
) -> dict | None:
    """Why the ledger would refuse the entry's currency, or None when it takes it.

    The first account of the entry whose `open` names currencies and not the
    row's is `{account, currency, allowed}`. Otherwise, a currency
    check_commodity would find no `commodity` directive for is
    `{directive: "commodity", currency}`. An account the ledger does not open
    yet is opened unconstrained when the entry is written, so it takes any
    currency.
    """
    if not currencies.opens and not currencies.commodity_checks:
        return None
    postings, contra = _entry_postings(cls, txn, route, account, categories, parts)
    # No contra books nothing (`no_contra`), so an empty name refuses nothing.
    names = [name for name in [*(posting for posting, _amount in postings), contra] if name]
    for name in names:
        allowed = currencies.opens.get(name)
        if allowed and txn.currency not in allowed:
            return {"account": name, "currency": txn.currency, "allowed": sorted(allowed)}
    if undeclared_commodity(currencies, txn.currency, names):
        return {"directive": "commodity", "currency": txn.currency}
    return None


def _ledger_currencies(
    cache: dict[str, CurrencyRules], paths: Mapping[str, Path], ledger: str,
) -> CurrencyRules:
    """A ledger's `ledger.currency_rules`, read once per pass into `cache`;
    nothing for a ledger with no file."""
    if ledger not in cache:
        path = paths.get(ledger)
        cache[ledger] = (
            currency_rules(path) if path is not None and path.is_file() else CurrencyRules()
        )
    return cache[ledger]


def _booked_reason(gate: _Gate) -> str:
    """The review reason for a booked entry the gate would not book now: the
    gate's own, `currency_not_allowed` included (an `open` narrowed after the
    entry was written). A legacy entry for its Monarch id means the ledger
    may hold it twice."""
    return gate.reason or "possible_legacy_duplicate"


@dataclass
class _Entry:
    txn_id: int
    ref: str
    entry_id: str
    text: str
    posting: str
    contra: str
    booked_at: str | None = None
    txn_date: str = ""
    # The entry's sum in the transaction's sign: the whole amount, or a
    # split's share of it.
    amount: Decimal = Decimal(0)
    payee: str = ""
    source_id: str = ""
    # Why a booked entry is flagged for review (a `HELD_REASONS` value), or ''.
    reason: str = ""
    # (account, amount as the posting line carries it), merged by account.
    postings: list[tuple[str, Decimal]] = field(default_factory=list)
    # Whether the row is split, which is what records `postings_json`.
    split: bool = False
    currency: str = "USD"


@dataclass
class _LedgerPlan:
    path: Path
    append: list[_Entry] = field(default_factory=list)
    replace: dict[str, _Entry] = field(default_factory=dict)
    # entry id -> transaction id
    remove: dict[str, int] = field(default_factory=dict)


def _entry_category(
    cls: rule_engine.Classification, parts: Sequence[ResolvedPart] | None,
) -> int | None:
    """The category an entry's narration names: the one every part in it books
    under (a part naming none inherits the row's), else None."""
    parts = [part for part in parts or () if part.cents]
    if not parts:
        return cls.category_id
    ids = {cls.category_id if part.category_id is None else part.category_id for part in parts}
    return ids.pop() if len(ids) == 1 else None


def _entry_tags(
    cls: rule_engine.Classification, parts: Sequence[ResolvedPart] | None,
) -> tuple[str, ...]:
    """The row's tags plus the tags every part in the entry carries, so a
    ledger taking only the tagged part says so and one taking both does not.
    A part that resolved to zero still counts: a 100% part tagged `x` beside
    an empty rest does not tag the household entry `#x`."""
    tags = tuple(cls.tags)
    if not parts:
        return tags
    shared = set(parts[0].tags).intersection(*(part.tags for part in parts[1:]))
    return tags + tuple(tag for tag in parts[0].tags if tag in shared and tag not in tags)


def _entry_header(
    row: Mapping,
    cls: rule_engine.Classification,
    categories: Mapping[int, Category],
    parts: Sequence[ResolvedPart] | None = None,
) -> tuple[str, str]:
    """The payee and narration an entry for this row is written with. The
    category label is used only when every one of the entry's `parts` books
    under one category."""
    category_id = _entry_category(cls, parts)
    category = categories.get(category_id) if category_id is not None else None
    narration = (
        cls.notes
        or row["src_notes"]
        or (category_label(category) if category is not None else "")
        or row["src_category"]
        or "Imported transaction"
    )
    return _entry_payee(cls.payee, row["src_payee"], row["description"]), narration


def _entry_payee(payee: str | None, src_payee: str | None, description: str) -> str:
    """The payee an entry is written with: the classified one, else the source's."""
    return payee or src_payee or description


def _entry_postings(
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    route: Mapping,
    account: Mapping | None,
    categories: Mapping[int, Category],
    parts: Sequence[ResolvedPart],
) -> tuple[list[tuple[str, Decimal]], str]:
    """One ledger's postings and its contra ('' when it has none).

    Each part posts where `rules.book_accounts` sends the row with the part's
    category, so a `book` posting beats every part's category as it beats the
    row's. Parts on one account merge into one posting, in order of first
    appearance. Amounts are signed as the posting line carries them. An
    unsplit row posts its amount as stored, which keeps its entry's text what
    it was before splits.
    """
    ledger = route["ledger"]
    fallback = ((account or {}).get("ledgers") or {}).get(ledger) or route.get("default_contra") or ""
    posting, contra = rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=categories, fallback_contra=fallback,
    )
    if not cls.splits:
        return [(posting, -txn.amount)], contra
    cents: dict[str, int] = {}
    for part in parts:
        if not part.cents:
            continue
        category_id = cls.category_id if part.category_id is None else part.category_id
        part_posting, _contra = rule_engine.book_accounts(
            replace(cls, category_id=category_id), txn,
            ledger=ledger, categories=categories, fallback_contra=fallback,
        )
        cents[part_posting] = cents.get(part_posting, 0) + part.cents
    return [(name, Decimal(-value).scaleb(-2)) for name, value in cents.items()], contra


def _main_posting(postings: Sequence[tuple[str, Decimal]]) -> str:
    """The posting `money_bookings.posting_account` holds: the largest, the first on a tie."""
    return max(postings, key=lambda posting: abs(posting[1]))[0]


def _postings_view(postings: Sequence[tuple[str, Decimal]]) -> list[dict]:
    return [{"account": name, "amount": f"{value:.2f}"} for name, value in postings]


def _build_entry(
    row: Mapping,
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    route: Mapping,
    account: Mapping | None,
    categories: Mapping[int, Category],
    entry_id: str,
    parts: Sequence[ResolvedPart],
) -> _Entry | None:
    """The entry text for one ledger from the `parts` it takes (`ledger_parts`),
    or None when it has no contra account.

    One contra for the sum. An entry for less than the whole amount carries
    `full-amount`, so a reader sees why it is smaller than the statement line.
    """
    postings, contra = _entry_postings(cls, txn, route, account, categories, parts)
    if not contra:
        return None
    payee, narration = _entry_header(row, cls, categories, parts)
    amount = -sum((value for _name, value in postings), Decimal(0))
    metadata = {"id": entry_id, "import-ref": _import_ref(row)}
    if amount != txn.amount:
        metadata["full-amount"] = f"{-txn.amount:.2f} {txn.currency}"
    text = format_split_entry(
        txn_date=txn.date,
        payee=payee,
        narration=narration,
        postings=postings,
        contra_account=contra,
        currency=txn.currency,
        metadata=metadata,
        tags=_entry_tags(cls, parts),
    )
    return _Entry(
        row["id"], _import_ref(row), entry_id, text, _main_posting(postings), contra,
        txn_date=txn.date.isoformat(), amount=amount, payee=payee,
        source_id=row["source_id"] or "", postings=postings, split=bool(cls.splits),
        currency=txn.currency,
    )


def _postings_json(entry: _Entry) -> str | None:
    """`money_bookings.postings_json` for an entry: NULL for an unsplit row."""
    return json.dumps(_postings_view(entry.postings)) if entry.split else None


def _fetch_rows(conn: sqlite3.Connection, txn_ids: Sequence[int]) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    for start in range(0, len(txn_ids), _ROWS_PER_QUERY):
        chunk = list(txn_ids[start:start + _ROWS_PER_QUERY])
        marks = ",".join("?" * len(chunk))
        rows.extend(conn.execute(
            f"SELECT * FROM money_transactions WHERE id IN ({marks}) ORDER BY id", chunk,
        ).fetchall())
    return rows


def _fetch_bookings(
    conn: sqlite3.Connection, txn_ids: Sequence[int],
) -> dict[int, dict[str, dict]]:
    out: dict[int, dict[str, dict]] = {}
    for start in range(0, len(txn_ids), _ROWS_PER_QUERY):
        chunk = list(txn_ids[start:start + _ROWS_PER_QUERY])
        marks = ",".join("?" * len(chunk))
        for booking in conn.execute(
            f"SELECT * FROM money_bookings WHERE transaction_id IN ({marks})", chunk,
        ).fetchall():
            out.setdefault(booking["transaction_id"], {})[booking["ledger"]] = dict(booking)
    return out


def _frozen_rows(conn: sqlite3.Connection, txn_ids: Iterable[int]) -> set[int]:
    """The rows an undo is taking out (their batch is `undoing`) or has deleted.

    Nothing books such a row: an entry written for it after undo read its
    bookings would outlive the row, with an `import-ref` nothing can claim.
    """
    ids = list(dict.fromkeys(txn_ids))
    live: set[int] = set()
    for start in range(0, len(ids), _ROWS_PER_QUERY):
        chunk = ids[start:start + _ROWS_PER_QUERY]
        marks = ",".join("?" * len(chunk))
        live.update(r[0] for r in conn.execute(
            "SELECT t.id FROM money_transactions t JOIN money_import_batches b"
            f" ON b.id = t.batch_id WHERE t.id IN ({marks}) AND b.state != 'undoing'",
            chunk,
        ))
    return set(ids) - live


def _upsert_booking(
    conn: sqlite3.Connection,
    txn_id: int,
    ledger: str,
    *,
    state: str,
    entry_id: str | None,
    posting: str | None,
    contra: str | None,
    booked_at: str | None,
    now: str,
    postings_json: str | None,
    reason: str = "",
) -> None:
    conn.execute(
        "INSERT INTO money_bookings(transaction_id, ledger, entry_id, posting_account,"
        " contra_account, state, booked_at, updated_at, reason, postings_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(transaction_id, ledger) DO UPDATE SET"
        " entry_id = excluded.entry_id, posting_account = excluded.posting_account,"
        " contra_account = excluded.contra_account, state = excluded.state,"
        " booked_at = excluded.booked_at, updated_at = excluded.updated_at,"
        " reason = excluded.reason, postings_json = excluded.postings_json",
        (txn_id, ledger, entry_id, posting, contra, state, booked_at, now, reason,
         postings_json),
    )


def _set_booking_state(
    conn: sqlite3.Connection, txn_id: int, ledger: str, state: str, now: str,
) -> None:
    conn.execute(
        "UPDATE money_bookings SET state = ?, reason = '', updated_at = ? "
        "WHERE transaction_id = ? AND ledger = ?",
        (state, now, txn_id, ledger),
    )


def _refresh_booking_flags(conn: sqlite3.Connection, txn_ids: Iterable[int], now: str) -> None:
    """Set the `held` and `diverged` review flags from each row's bookings.

    `held` covers a booked entry carrying a reason too: it is in the ledger,
    and the ledger would not take it now, so the user decides.
    """
    for txn_id in txn_ids:
        found = conn.execute(
            "SELECT review_flags_json FROM money_transactions WHERE id = ?", (txn_id,),
        ).fetchone()
        if found is None:
            continue
        current = _json_list(found[0])
        states = {
            "held" if state == "booked" and reason else state
            for state, reason in conn.execute(
                "SELECT state, reason FROM money_bookings WHERE transaction_id = ?", (txn_id,),
            )
            if not (state == "diverged" and reason == ACCEPTED_EDIT)
        }
        wanted = [flag for flag in current if flag not in _BOOKING_FLAGS]
        wanted += [flag for flag in _BOOKING_FLAGS if flag in states]
        if wanted != current:
            conn.execute(
                "UPDATE money_transactions SET review_flags_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(wanted), now, txn_id),
            )


def _count(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _write_ledger(ledger: str, plan: _LedgerPlan, result: BookingResult) -> dict | None:
    """One checked write of a ledger's planned changes; None when it was refused."""
    texts = [entry.text for entry in plan.append] + [e.text for e in plan.replace.values()]
    try:
        outcome = ledger_edit.apply_entry_changes(
            plan.path,
            replace={entry_id: entry.text for entry_id, entry in plan.replace.items()},
            remove=list(plan.remove),
            append=[(entry.ref, entry.text) for entry in plan.append],
            open_accounts=posting_accounts(texts),
            open_marker=OPEN_MARKER,
        )
    except Exception as exc:  # noqa: BLE001 - a per-ledger failure is reported, never raised
        logger.warning(
            "money_intake_ledger_write_failed ledger=%s error=%s", ledger, type(exc).__name__,
        )
        result.failed[ledger] = [f"{type(exc).__name__}: {exc}"]
        return None
    if outcome["status"] != "ok":
        result.failed[ledger] = list(outcome.get("validation_errors") or [outcome.get("error", "")])
        logger.warning("money_intake_ledger_write_refused ledger=%s", ledger)
        return None
    return outcome


def _cents_text(cents: int) -> str:
    return f"{Decimal(cents).scaleb(-2):.2f}"


def _note_detail(
    conn: sqlite3.Connection, txn_id: int, key: str, note: dict | None, now: str, *, flag: bool,
) -> None:
    """Write `note` under `key` in a row's review detail, or drop it with None.

    With `flag`, the review flag named `key` follows the note: `split_unfit`
    (`{total, fixed}`). Without, another flag covers the row:
    `currency_not_allowed` (by ledger) is a booking reason, so `held` says so.
    """
    found = conn.execute(
        "SELECT review_flags_json, review_detail_json FROM money_transactions WHERE id = ?",
        (txn_id,),
    ).fetchone()
    if found is None:
        return
    flags = _json_list(found[0])
    if flag:
        flags = [name for name in flags if name != key]
    detail = _json_object(found[1])
    detail.pop(key, None)
    if note is not None:
        if flag:
            flags.append(key)
        detail[key] = note
    if flags == _json_list(found[0]) and detail == _json_object(found[1]):
        return
    conn.execute(
        "UPDATE money_transactions SET review_flags_json = ?, review_detail_json = ?,"
        " updated_at = ? WHERE id = ?",
        (json.dumps(flags), json.dumps(detail), now, txn_id),
    )


def _record_outcome(
    conn: sqlite3.Connection,
    ledger: str,
    plan: _LedgerPlan,
    outcome: dict,
    result: BookingResult,
    now: str,
) -> list[str]:
    """Record a ledger write in the booking rows. Returns the entry ids written
    for rows an undo took out meanwhile, which the caller removes again."""
    statuses = outcome["entries"]
    adopted = outcome["adopted"]
    appended = set(outcome["appended"])
    involved = [e.txn_id for e in plan.append] + [e.txn_id for e in plan.replace.values()]
    frozen = _frozen_rows(conn, [*involved, *plan.remove.values()])
    strays: list[str] = []
    for entry in plan.append:
        if entry.txn_id in frozen:
            if entry.ref in appended:
                strays.append(entry.entry_id)
            elif entry.ref in adopted:
                strays.append(adopted[entry.ref])
            continue
        if entry.ref in appended:
            entry_id = entry.entry_id
            result.appended += 1
            result.written_rows.append(entry.txn_id)
            result.appended_entries.append({
                "ledger": ledger, "date": entry.txn_date, "amount": float(entry.amount),
                "payee": entry.payee, "account": entry.contra,
                "income_account": entry.posting, "ledger_txn_id": entry_id,
                "source_id": entry.source_id, "currency": entry.currency,
            })
        elif entry.ref in adopted:
            entry_id = adopted[entry.ref]
            result.adopted += 1
        else:
            result.warnings.append(
                f"{ledger}: more than one entry carries import-ref {entry.ref}; not booked"
            )
            continue
        _upsert_booking(
            conn, entry.txn_id, ledger, state="booked", entry_id=entry_id,
            posting=entry.posting, contra=entry.contra, booked_at=now, now=now,
            postings_json=_postings_json(entry), reason=entry.reason,
        )
    for entry_id, entry in plan.replace.items():
        if entry.txn_id in frozen:
            continue
        status = statuses.get(entry_id)
        if status in ("replaced", "unchanged"):
            if status == "replaced":
                result.replaced += 1
                result.written_rows.append(entry.txn_id)
            else:
                result.unchanged += 1
            _upsert_booking(
                conn, entry.txn_id, ledger, state="booked", entry_id=entry_id,
                posting=entry.posting, contra=entry.contra,
                booked_at=entry.booked_at or now, now=now,
                postings_json=_postings_json(entry), reason=entry.reason,
            )
        else:
            # Edited by hand, deleted by hand, or an id carried twice: the
            # ledger is the user's now, and nothing rewrites it.
            result.diverged += 1
            _set_booking_state(conn, entry.txn_id, ledger, "diverged", now)
    for entry_id, txn_id in plan.remove.items():
        if txn_id in frozen:
            continue
        # Already gone is what a removal wants: a removal written once whose
        # booking row was never recorded comes back `missing`, untouched by anyone.
        if statuses.get(entry_id) in ("removed", "missing"):
            result.removed += 1
            result.written_rows.append(txn_id)
            _set_booking_state(conn, txn_id, ledger, "removed", now)
        else:
            result.diverged += 1
            _set_booking_state(conn, txn_id, ledger, "diverged", now)
    return strays


def _remove_strays(ledger: str, path: Path, strays: list[str], result: BookingResult) -> None:
    try:
        outcome = ledger_edit.apply_entry_changes(path, remove=strays, open_marker=OPEN_MARKER)
    except Exception as exc:  # noqa: BLE001 - reported per ledger
        outcome = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    if outcome["status"] != "ok":
        logger.warning("money_intake_stray_removal_failed ledger=%s count=%d", ledger, len(strays))
        result.warnings.append(
            f"{ledger}: {len(strays)} entries written for an import being undone "
            "could not be removed"
        )


def _sync(
    conn: sqlite3.Connection,
    txn_ids: Sequence[int],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """`sync_bookings` for several rows, with one checked write per ledger."""
    result = BookingResult()
    ledgers = list(ledgers)
    paths = _ledger_paths(ledgers)
    categories = categories or {}
    by_account = {(a.get("source"), a.get("source_account")): a for a in accounts}
    rows = _fetch_rows(conn, list(txn_ids))
    undoing = _frozen_rows(conn, [r["id"] for r in rows])
    rows = [r for r in rows if r["id"] not in undoing]
    for txn_id in sorted(undoing):
        result.warnings.append(f"transaction {txn_id}: its import is being undone; not booked")
    existing = _fetch_bookings(conn, [r["id"] for r in rows])
    now = _now()
    plans: dict[str, _LedgerPlan] = {}
    # Booking changes no ledger write stands behind, as
    # (txn id, ledger, state, reason, posting, contra, postings_json): held,
    # legacy, excluded, and held or excluded let go.
    unwritten: list[tuple[int, str, str, str, str | None, str | None, str | None]] = []
    # `split_unfit` notes to raise (a detail) or clear (None), by row.
    split_notes: dict[int, dict | None] = {}
    # `currency_not_allowed` details by ledger to write, or None to clear, by row.
    currency_notes: dict[int, dict | None] = {}
    currencies: dict[str, CurrencyRules] = {}
    touched: list[int] = []

    for row in rows:
        row_flags = _json_list(row["review_flags_json"])
        if "possible_duplicate" in row_flags:
            result.waiting_duplicates += 1
            continue
        # No import account: a route's `default_contra` must not book it.
        if "unmapped_account" in row_flags:
            result.waiting_unmapped += 1
            continue
        cls = _row_classification(row)
        txn = _row_txn(row)
        # Booked unsplit instead, a tax share would move without asking, so
        # the row waits as a possible duplicate does, its bookings untouched.
        try:
            targets = ledger_parts(cls, txn, routes, ledgers)
        except SplitUnfit as exc:
            result.waiting_split += 1
            split_notes[row["id"]] = {
                "total": _cents_text(exc.total_cents), "fixed": _cents_text(exc.fixed_cents),
            }
            continue
        if "split_unfit" in row_flags or "split_unfit" in _json_object(row["review_detail_json"]):
            split_notes[row["id"]] = None
        touched.append(row["id"])
        for ledger in targets.archived:
            _count(result.archived, ledger)
        for ledger in targets.missing:
            _count(result.missing, ledger)
        rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
        account = by_account.get((row["source"], row["source_account"]))
        current = existing.get(row["id"], {})
        desired = {route["ledger"]: route for route in targets.routes}
        refused: dict[str, dict] = {}

        for ledger, route in desired.items():
            booking = current.get(ledger)
            state = booking["state"] if booking else None
            if state in ("diverged", "legacy"):
                continue
            gate = _booking_gate(
                conn, row, cls, txn, route, account, categories, rule_tags,
                parts=targets.parts[ledger],
                currencies=_ledger_currencies(currencies, paths, ledger),
            )
            if gate is not None and gate.detail is not None:
                refused[ledger] = gate.detail
            # A booked entry stays booked: only the routes no longer taking it
            # or the user's Leave out takes it out of a ledger. One the gate
            # would not book now keeps its entry and carries the reason, for
            # Review (`_refresh_booking_flags`).
            review_reason = ""
            if gate is not None and state == "booked":
                review_reason = _booked_reason(gate)
                if review_reason != (booking["reason"] or ""):
                    result.flagged += 1
                gate = None
            if gate is not None:
                if (state, booking["reason"] if booking else None) != (gate.state, gate.reason):
                    legacy = gate.state == "legacy"
                    unwritten.append((
                        row["id"], ledger, gate.state, gate.reason,
                        gate.posting if legacy else (booking or {}).get("posting_account"),
                        gate.contra if legacy else (booking or {}).get("contra_account"),
                        None if legacy else (booking or {}).get("postings_json"),
                    ))
                    if state != gate.state:
                        setattr(result, gate.state, getattr(result, gate.state) + 1)
                continue
            path = paths.get(ledger)
            if path is None:
                result.failed.setdefault(ledger, ["no ledger file for this ledger"])
                continue
            entry_id = booking["entry_id"] if state == "booked" else new_txn_id()
            entry = _build_entry(
                row, cls, txn, route, account, categories, entry_id, targets.parts[ledger],
            )
            if entry is None:
                result.warnings.append(
                    f"{ledger}: transaction {row['id']} has no contra account; not booked"
                )
                continue
            plan = plans.setdefault(ledger, _LedgerPlan(path))
            entry.reason = review_reason
            if state == "booked":
                entry.booked_at = booking["booked_at"]
                plan.replace[entry_id] = entry
            else:
                plan.append.append(entry)

        stored_note = _json_object(row["review_detail_json"]).get("currency_not_allowed")
        if (refused or None) != stored_note:
            currency_notes[row["id"]] = refused or None

        passed_over = set(targets.archived) | set(targets.missing)
        for ledger, booking in current.items():
            if ledger in desired or ledger in passed_over:
                continue
            if booking["state"] in _UNWRITTEN_STATES:
                unwritten.append((
                    row["id"], ledger, "removed", "",
                    booking["posting_account"], booking["contra_account"],
                    booking["postings_json"],
                ))
                result.removed += 1
            elif booking["state"] == "booked":
                path = paths.get(ledger)
                if path is None:
                    result.warnings.append(
                        f"{ledger}: no ledger file to remove transaction {row['id']} from"
                    )
                    continue
                plans.setdefault(ledger, _LedgerPlan(path)).remove[booking["entry_id"]] = row["id"]

    if unwritten or split_notes or currency_notes:
        with _write_txn(conn):
            frozen = _frozen_rows(
                conn, [*(txn_id for txn_id, *_ in unwritten), *split_notes, *currency_notes],
            )
            for txn_id, ledger, state, reason, posting, contra, postings_json in unwritten:
                if txn_id in frozen:
                    continue
                _upsert_booking(
                    conn, txn_id, ledger, state=state, entry_id=None,
                    posting=posting, contra=contra, booked_at=None, now=now,
                    postings_json=postings_json, reason=reason,
                )
            for txn_id, note in split_notes.items():
                if txn_id not in frozen:
                    _note_detail(conn, txn_id, "split_unfit", note, now, flag=True)
            for txn_id, note in currency_notes.items():
                if txn_id not in frozen:
                    _note_detail(conn, txn_id, "currency_not_allowed", note, now, flag=False)

    # The ledger is written first and the booking rows after, so a crash in
    # between leaves an entry with no row, which the next pass adopts.
    for ledger, plan in plans.items():
        outcome = _write_ledger(ledger, plan, result)
        if outcome is None:
            continue
        with _write_txn(conn):
            strays = _record_outcome(conn, ledger, plan, outcome, result, now)
        if strays:
            _remove_strays(ledger, plan.path, strays, result)

    for ledger, count_ in result.missing.items():
        result.warnings.append(
            f"no ledger named {ledger}; {count_} booking(s) into it skipped"
        )
    if touched:
        with _write_txn(conn):
            _refresh_booking_flags(conn, touched, now)
    logger.info(
        "money_intake_synced rows=%d appended=%d replaced=%d removed=%d held=%d "
        "diverged=%d legacy=%d excluded=%d waiting_split=%d failed_ledgers=%d",
        len(rows), result.appended, result.replaced, result.removed, result.held,
        result.diverged, result.legacy, result.excluded, result.waiting_split,
        len(result.failed),
    )
    return result


def sync_bookings(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """Make every ledger match one stored row's classification.

    For each ledger the row routes to (`target_ledgers`) and each booking it
    has: append an entry where there is none (or it was removed), unless
    `_booking_gate` says the ledger does not take it now (the legacy sync's
    entry, before `books_from`, near a legacy entry, or a tag only the model
    supplied); rewrite a booked entry under its own id when its text
    changed; remove a booked entry from a ledger it no longer routes to, and
    let a held or excluded one go. An entry stamped `edited:` or gone from
    the ledger is left alone and its booking goes `diverged`, which no later
    pass undoes; a `legacy` booking is never touched at all. A possible
    duplicate is not booked until decided.

    `ledgers` are `{name, path}` entries; `routes` is
    `config_store.list_ledger_settings`; `accounts` is
    `config_store.list_import_accounts`. Per-ledger failures are reported in
    the result, never raised; a database error raises.
    """
    if conn.execute("SELECT 1 FROM money_transactions WHERE id = ?", (txn_id,)).fetchone() is None:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    return _sync(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    )


def sync_rows(
    conn: sqlite3.Connection,
    txn_ids: Iterable[int],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """`sync_bookings` for several stored rows, with one checked write per ledger.

    The switch to the store calls it over every stored row: an entry the new
    routes no longer send to a ledger comes out, and one they still send
    there that the ledger would not take now stays, flagged (`flagged`).
    """
    return _sync(
        conn, list(txn_ids), ledgers=ledgers, routes=routes, accounts=accounts,
        categories=categories,
    )


def preview_resync(
    conn: sqlite3.Connection,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> dict:
    """What `sync_rows` over every stored row would do under `routes`,
    written nowhere.

    `{"rows", "current", "would"}`: the stored rows, their bookings by ledger
    and state now, and by ledger the entries it would `append` and `remove`,
    the booked entries it would keep and newly flag (`flagged`), the bookings
    it would record `held`, `excluded` or `legacy`, and the held or excluded
    ones it would let go (`dropped`). Rows
    waiting on a duplicate decision, an account or a split that does not fit,
    and rows of an undo, are left out, as `_sync` leaves them.
    """
    ledgers = list(ledgers)
    categories = categories or {}
    by_account = {(a.get("source"), a.get("source_account")): a for a in accounts}
    paths = _ledger_paths(ledgers)
    currencies: dict[str, CurrencyRules] = {}
    ids = [r[0] for r in conn.execute("SELECT id FROM money_transactions ORDER BY id")]
    rows = _fetch_rows(conn, ids)
    frozen = _frozen_rows(conn, ids)
    existing = _fetch_bookings(conn, ids)
    current: dict[str, dict[str, int]] = {}
    would: dict[str, dict[str, int]] = {}
    for bookings in existing.values():
        for ledger, booking in bookings.items():
            _count(current.setdefault(ledger, {}), booking["state"])
    for row in rows:
        flags = _json_list(row["review_flags_json"])
        if row["id"] in frozen or "possible_duplicate" in flags or "unmapped_account" in flags:
            continue
        cls = _row_classification(row)
        txn = _row_txn(row)
        try:
            targets = ledger_parts(cls, txn, routes, ledgers)
        except SplitUnfit:
            continue
        rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
        account = by_account.get((row["source"], row["source_account"]))
        mine = existing.get(row["id"], {})
        desired = {route["ledger"]: route for route in targets.routes}
        for ledger, route in desired.items():
            state = mine[ledger]["state"] if ledger in mine else None
            if state in ("diverged", "legacy"):
                continue
            gate = _booking_gate(
                conn, row, cls, txn, route, account, categories, rule_tags,
                parts=targets.parts[ledger],
                currencies=_ledger_currencies(currencies, paths, ledger),
            )
            counts = would.setdefault(ledger, {})
            if gate is None:
                if state != "booked":
                    _count(counts, "append")
                continue
            if state == "booked":
                if _booked_reason(gate) != (mine[ledger]["reason"] or ""):
                    _count(counts, "flagged")
                continue
            if state != gate.state:
                _count(counts, gate.state)
        passed_over = set(targets.archived) | set(targets.missing)
        for ledger, booking in mine.items():
            if ledger in desired or ledger in passed_over:
                continue
            if booking["state"] == "booked":
                _count(would.setdefault(ledger, {}), "remove")
            elif booking["state"] in _UNWRITTEN_STATES:
                _count(would.setdefault(ledger, {}), "dropped")
    return {"rows": len(rows), "current": current, "would": would}


def sync_batch(
    conn: sqlite3.Connection,
    batch_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """`sync_bookings` for every row of a batch: the retry after a refused ledger."""
    batch = _load_batch(conn, batch_id, staged=False)
    if batch["state"] != "committed":
        raise BatchStateError(f"import batch {batch_id} is {batch['state']}, not committed")
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM money_transactions WHERE batch_id = ? ORDER BY id", (batch_id,),
    )]
    return _sync(conn, ids, ledgers=ledgers, routes=routes, accounts=accounts, categories=categories)


def accept(
    conn: sqlite3.Connection,
    txn_ids: Iterable[int],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """Confirm rows as classified, which releases a hold for the model's tag, and book.

    The review flags are cleared, except a possible duplicate's, which has its
    own decision, and an unmapped account's, which mapping the account clears.
    The classification itself is not changed. A hold before a
    ledger's `books_from` or near a legacy entry stays; only `book_into`
    releases it. A diverged booking is marked `ACCEPTED_EDIT`, so the hand
    edit stays and no longer flags the row; Reset still rewrites it.
    """
    ids = list(txn_ids)
    now = _now()
    with _write_txn(conn):
        for txn_id in ids:
            found = conn.execute(
                "SELECT review_flags_json FROM money_transactions WHERE id = ?", (txn_id,),
            ).fetchone()
            if found is None:
                raise TransactionNotFound(f"no imported transaction {txn_id}")
            kept = [flag for flag in _json_list(found[0]) if flag in _STICKY_FLAGS]
            conn.execute(
                "UPDATE money_transactions SET confirmed_at = COALESCE(confirmed_at, ?),"
                " review_flags_json = ?, updated_at = ? WHERE id = ?",
                (now, json.dumps(kept), now, txn_id),
            )
            conn.execute(
                "UPDATE money_bookings SET reason = ?, updated_at = ?"
                " WHERE transaction_id = ? AND state = 'diverged'",
                (ACCEPTED_EDIT, now, txn_id),
            )
    return _sync(conn, ids, ledgers=ledgers, routes=routes, accounts=accounts, categories=categories)


def _release_rows(
    conn: sqlite3.Connection,
    txn_ids: Iterable[int],
    ledger: Any,
    *,
    routes: Sequence[dict],
    ledgers: list,
    must_route: bool,
) -> tuple[str, list[sqlite3.Row]]:
    """The ledger key and the rows a per-ledger decision names, checked.

    Raises `TransactionNotFound` for an unknown id, and `ReleaseRefused` for a
    row whose booking there is the legacy sync's (corrected by hand in the
    ledger) or, with `must_route`, a row that does not route into it at all.
    """
    name = validate_ledger_name(ledger, "ledger")
    ids = list(dict.fromkeys(txn_ids))
    rows = {row["id"]: row for row in _fetch_rows(conn, ids)}
    for txn_id in ids:
        if txn_id not in rows:
            raise TransactionNotFound(f"no imported transaction {txn_id}")
    existing = _fetch_bookings(conn, ids)
    for txn_id in ids:
        if existing.get(txn_id, {}).get(name, {}).get("state") == "legacy":
            raise ReleaseRefused(
                f"imported transaction {txn_id} is in the {name} ledger from the old "
                "Monarch sync; correct it there by hand"
            )
        if must_route and name not in target_ledgers(
            _row_classification(rows[txn_id]), routes, ledgers, _row_txn(rows[txn_id]),
        ).ledgers:
            raise ReleaseRefused(
                f"imported transaction {txn_id} does not route into the {name} ledger"
            )
    return name, [rows[txn_id] for txn_id in ids]


def book_into(
    conn: sqlite3.Connection,
    txn_ids: Iterable[int],
    ledger: Any,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """The user's "Book into <ledger>": release rows into a ledger, then book.

    The ledger joins each row's `book_into_json`, which books it there past
    `books_from`, a possible legacy duplicate and the model's hold, and stays
    through every reclassify. Every row is checked before any is written.
    """
    ledgers = list(ledgers)
    now = _now()
    with _write_txn(conn):
        name, rows = _release_rows(
            conn, txn_ids, ledger, routes=routes, ledgers=ledgers, must_route=True,
        )
        for row in rows:
            released = sorted({*map(str, _json_list(row["book_into_json"])), name})
            conn.execute(
                "UPDATE money_transactions SET book_into_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(released), now, row["id"]),
            )
    return _sync(
        conn, [row["id"] for row in rows], ledgers=ledgers, routes=routes,
        accounts=accounts, categories=categories,
    )


def leave_out(
    conn: sqlite3.Connection,
    txn_ids: Iterable[int],
    ledger: Any,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """The user's "Leave out of <ledger>": the ledger joins each row's ledger
    skips, as a reclassify of `skip_ledgers` would add it, then book.

    The row becomes the user's classification, so no rule or model pass puts
    the ledger back. Every row is checked before any is written.
    """
    ledgers = list(ledgers)
    now = _now()
    with _write_txn(conn):
        name, rows = _release_rows(
            conn, txn_ids, ledger, routes=routes, ledgers=ledgers, must_route=False,
        )
        for row in rows:
            skipped = sorted({*map(str, _json_list(row["skip_ledgers_json"])), name})
            kept = [
                flag for flag in _json_list(row["review_flags_json"]) if flag in _STICKY_FLAGS
            ]
            conn.execute(
                "UPDATE money_transactions SET skip_ledgers_json = ?, class_method = 'user',"
                " confirmed_at = ?, review_flags_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(skipped), now, json.dumps(kept), now, row["id"]),
            )
    return _sync(
        conn, [row["id"] for row in rows], ledgers=ledgers, routes=routes,
        accounts=accounts, categories=categories,
    )


# -----------------------------------------------------------------------------
# Reclassify
# -----------------------------------------------------------------------------

RECLASSIFY_FIELDS = (
    "payee", "category_id", "tags", "notes", "skip", "skip_ledgers", "splits",
)
MAX_PAYEE_CHARS = 200
MAX_NOTES_CHARS = 500


def validate_changes(
    changes: Any,
    *,
    categories: Mapping[int, Category],
    known_tags: Container[str] | None = None,
) -> dict:
    """A reclassify request, normalized. Raises `ValueError` carrying `field`.

    `splits` is checked statically here (`splits.validate_parts`, paths like
    `splits[1].percent`); `[]` clears the split. Whether it fits the row's
    amount is `reclassify`'s and `preview_reclassify`'s to decide.
    """
    if not isinstance(changes, Mapping):
        raise with_field(ValueError("changes must be an object"), "")
    unknown = sorted(str(key) for key in changes if key not in RECLASSIFY_FIELDS)
    if unknown:
        raise with_field(ValueError("unknown field(s): " + ", ".join(unknown)), unknown[0])
    clean: dict[str, Any] = {}
    for key, value in changes.items():
        if key in ("payee", "notes"):
            limit = MAX_PAYEE_CHARS if key == "payee" else MAX_NOTES_CHARS
            clean[key] = None if value is None else (
                _single_line(value, key, required=False, limit=limit) or None
            )
        elif key == "category_id":
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value not in categories
            ):
                raise with_field(ValueError("category_id must name an existing category"), key)
            clean[key] = value
        elif key == "tags":
            if not isinstance(value, (list, tuple)):
                raise with_field(ValueError("tags must be a list of tag names"), key)
            names = {validate_tag_name(tag, key) for tag in value}
            if known_tags is not None:
                unknown_tags = sorted(name for name in names if name not in known_tags)
                if unknown_tags:
                    raise with_field(ValueError("unknown tag(s): " + ", ".join(unknown_tags)), key)
            clean[key] = sorted(names)
        elif key == "skip":
            if not isinstance(value, bool):
                raise with_field(ValueError("skip must be true or false"), key)
            clean[key] = value
        elif key == "skip_ledgers":
            if not isinstance(value, (list, tuple)):
                raise with_field(ValueError("skip_ledgers must be a list of ledger names"), key)
            clean[key] = sorted({validate_ledger_name(name, key) for name in value})
        elif key == "splits":
            if not isinstance(value, (list, tuple)):
                raise with_field(ValueError("splits must be a list of parts, or [] to clear"), key)
            clean[key] = validate_parts(
                list(value), category_ids=categories, known_tags=known_tags,
            ) if value else []
    return clean


_RECLASSIFY_COLUMNS = {
    "payee": ("payee", lambda v: v),
    "category_id": ("category_id", lambda v: v),
    "notes": ("notes", lambda v: v),
    "tags": ("tags_json", json.dumps),
    "skip": ("skip", int),
    "skip_ledgers": ("skip_ledgers_json", json.dumps),
    "splits": ("splits_json", json.dumps),
}


def reclassify(
    conn: sqlite3.Connection,
    txn_id: int,
    changes: Any,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
    known_tags: Container[str] | None = None,
) -> BookingResult:
    """The user's classification of one row, then `sync_bookings`.

    The changed fields are written with `class_method='user'` and
    `confirmed_at`, so neither rules nor the model change the row again. The
    review flags are cleared, except a possible duplicate's, which is decided
    on its own and keeps the row unbooked until then.

    The row's split after the change, sent or stored, is resolved against
    its amount first: one that does not fit raises `SplitUnfit` and nothing
    is written, so the user's own write never leaves a row `split_unfit`.
    """
    categories = categories or {}
    clean = validate_changes(changes, categories=categories, known_tags=known_tags)
    now = _now()
    with _write_txn(conn):
        found = conn.execute(
            "SELECT review_flags_json, amount, splits_json, skip FROM money_transactions"
            " WHERE id = ?",
            (txn_id,),
        ).fetchone()
        if found is None:
            raise TransactionNotFound(f"no imported transaction {txn_id}")
        flags_json, amount, stored_splits, stored_skip = found
        splits_json = json.dumps(clean["splits"]) if "splits" in clean else stored_splits
        # A skipped row books nowhere, so its split is never resolved.
        if not clean.get("skip", bool(stored_skip)):
            resolve_parts(parts_from_json(splits_json, txn_id=txn_id), Decimal(amount))
        kept = [flag for flag in _json_list(flags_json) if flag in _STICKY_FLAGS]
        sets: list[str] = []
        params: list[Any] = []
        for key, value in clean.items():
            column, encode = _RECLASSIFY_COLUMNS[key]
            sets.append(f"{column} = ?")
            params.append(encode(value))
        sets += ["class_method = 'user'", "confirmed_at = ?", "review_flags_json = ?",
                 "updated_at = ?"]
        params += [now, json.dumps(kept), now, txn_id]
        conn.execute(f"UPDATE money_transactions SET {', '.join(sets)} WHERE id = ?", params)
    return sync_bookings(
        conn, txn_id, ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    )


# -----------------------------------------------------------------------------
# Apply a rule to stored rows
# -----------------------------------------------------------------------------

APPLY_PAGE_LIMIT = 100
# Columns whose change alters an entry; the others are provenance.
_BOOKED_COLUMNS = (
    "payee", "category_id", "notes", "tags_json", "skip", "skip_ledgers_json", "book_json",
    "splits_json",
)


class ApplyPreviewStale(ValueError):
    """The change set differs from the one the dry run's token describes."""


@dataclass
class ApplyRuleResult:
    rule_id: int
    dry_run: bool
    include_user: bool = False
    # Rows the rule's conditions match, user rows included.
    in_scope: int = 0
    changed: int = 0
    # Counts over every change, not only the page: see `apply_summary`.
    summary: dict = field(default_factory=dict)
    # One page of the changes, `offset` onward.
    changes: list[dict] = field(default_factory=list)
    limit: int = APPLY_PAGE_LIMIT
    offset: int = 0
    # What a commit must send back: a digest of every change.
    token: str = ""
    booking: BookingResult | None = None


@dataclass
class _RuleChange:
    row: Mapping
    new: dict
    user: bool


def _model_filled(row: Mapping, column: str, model: Mapping) -> bool:
    """Whether the model's answer is what fills `column` on a stored row."""
    if row["class_method"] != "model" or row[column] is None:
        return False
    return row[column] == model.get(column)


def _model_left(row: Mapping, new: Mapping, model: Mapping) -> bool:
    """Whether anything the model filled on `row` is still there after `new`."""
    for column in ("category_id", "payee"):
        if _model_filled(row, column, model) and new[column] == row[column]:
            return True
    model_tags = set(_json_list(row["tags_json"])) - set(_json_list(row["rule_tags_json"]))
    return bool(model_tags & set(_json_list(new["tags_json"])))


def _apply_target(
    row: Mapping,
    target: rule_engine.CompiledRuleV2,
    scoped: Sequence[rule_engine.CompiledRuleV2],
    ledger_account: str,
) -> dict | None:
    """What `target`'s own actions change on one row it matches, or None.

    An action applies where the rule would win its slot on an import of the
    row (`rules.classify` over every rule in scope), so a slot an earlier rule
    fills stays as stored. Tags are added. A replacing action never touches a
    user's row, and a hint never replaces a firm rule's slot or what the model
    filled (ISSUE-1289's rule, as on import). Every other column stays as
    stored, so applying one rule never reclassifies the row by the others.
    """
    user = row["class_method"] == "user"
    cls = rule_engine.classify(_row_txn(row, ledger_account), scoped)
    hits = [hit for hit in cls.hits if hit.rule_id == target.id]
    if not hits:
        return None
    hint = rule_engine.is_hint(target)
    firm = firm_slots_of(row)
    model = json.loads(row["model_json"] or "{}")
    payee, notes, category_id = row["payee"], row["notes"], row["category_id"]
    skip = bool(row["skip"])
    skip_ledgers = {str(name).lower() for name in _json_list(row["skip_ledgers_json"])}
    tags = set(_json_list(row["tags_json"]))
    rule_tags = set(_json_list(row["rule_tags_json"]))
    book = _json_object(row["book_json"])
    splits_json = row["splits_json"]
    applied: list[str] = []
    for hit in hits:
        slot = hit.slot
        if slot == "tags":
            tags.update(hit.value)
            rule_tags.update(hit.value)
            applied.append(slot)
            continue
        if user:
            continue
        model_category = _model_filled(row, "category_id", model)
        if hint and (
            slot in firm
            or (slot == "category" and model_category)
            or (slot == "payee" and _model_filled(row, "payee", model))
            # A posting beats the category in `rules.book_accounts`, so a hint's
            # would undo the model's category, which `_rules_columns` drops too.
            or (model_category and slot.startswith("book:") and slot.endswith(":posting"))
        ):
            continue
        if slot == "payee":
            payee = hit.value
        elif slot == "notes":
            notes = hit.value
        elif slot == "category":
            category_id = hit.value
        elif slot == "skip":
            skip = True
        elif slot.startswith("skip:"):
            skip_ledgers.add(slot[len("skip:"):])
        elif slot.startswith("book:"):
            _, ledger, book_slot = slot.split(":", 2)
            book.setdefault(ledger, {})[book_slot] = hit.value
        elif slot == "split":
            # Only a firm rule fills it (`rules.classify`), so no hint reaches here.
            splits_json = parts_to_json(cls.splits)
        else:
            continue
        applied.append(slot)
    if not applied:
        return None
    new = {
        "payee": payee,
        "category_id": category_id,
        "notes": notes,
        "tags_json": json.dumps(sorted(tags)),
        "skip": int(skip),
        "skip_ledgers_json": json.dumps(sorted(skip_ledgers)),
        "book_json": json.dumps({ledger: book[ledger] for ledger in sorted(book)}),
        "splits_json": splits_json,
    }
    if all(row[column] == new[column] for column in _BOOKED_COLUMNS):
        return None
    new["rule_tags_json"] = json.dumps(sorted(rule_tags))
    rule_ids = _json_list(row["rule_ids_json"])
    if target.id not in rule_ids:
        new["rule_ids_json"] = json.dumps([*rule_ids, target.id])
    method = row["class_method"]
    if method == "none":
        new["class_method"] = "seed" if hint else "rule"
    elif method == "seed" and not hint:
        new["class_method"] = "rule"
    elif method == "model" and not hint and not _model_left(row, new, model):
        new["class_method"] = "rule"
    if not hint and not user:
        new["firm_slots_json"] = json.dumps(sorted(firm | set(applied)))
    if (
        category_id is not None or skip or "book::posting" in applied
        or ("split" in applied and _every_part_categorized(cls.splits))
    ):
        flags = [flag for flag in _json_list(row["review_flags_json"]) if flag != "uncategorized"]
        new["review_flags_json"] = json.dumps(flags)
    return new


def _rule_changes(
    conn: sqlite3.Connection,
    target: rule_engine.CompiledRuleV2,
    rules: Sequence[rule_engine.CompiledRuleV2],
    ledger_accounts: Mapping[tuple, str],
    *,
    include_user: bool,
) -> tuple[int, int, list[_RuleChange]]:
    """`(matched, user rows left, changes)` for every stored row `target` matches."""
    sql = (
        "SELECT * FROM money_transactions WHERE batch_id NOT IN"
        " (SELECT id FROM money_import_batches WHERE state = 'undoing')"
    )
    params: tuple = ()
    if target.source:
        sql += " AND source = ?"
        params = (target.source,)
    matched = left_user = 0
    changes: list[_RuleChange] = []
    scoped_by_source: dict[str, list] = {}
    for row in conn.execute(sql + " ORDER BY txn_date, id", params).fetchall():
        ledger_account = _row_ledger_account(row, ledger_accounts)
        if not rule_engine.matches_v2(target, _row_txn(row, ledger_account)):
            continue
        matched += 1
        user = row["class_method"] == "user"
        if user and not include_user:
            left_user += 1
            continue
        scoped = scoped_by_source.get(row["source"])
        if scoped is None:
            scoped = rule_engine.rules_v2_in_scope(rules, row["source"])
            scoped_by_source[row["source"]] = scoped
        new = _apply_target(row, target, scoped, ledger_account)
        if new is not None:
            changes.append(_RuleChange(row, new, user))
    return matched, left_user, changes


def _apply_token(rule_id: int, include_user: bool, changes: Sequence[_RuleChange]) -> str:
    """A digest of what a commit would write, so a commit writes what was previewed."""
    payload = [rule_id, include_user, [
        [change.row["id"], {column: change.new[column] for column in _BOOKED_COLUMNS}]
        for change in changes
    ]]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:32]


def _bookings_by_ledger(
    row: Mapping,
    routes: Sequence[dict],
    ledgers: list,
    by_key: Mapping[tuple, dict],
    categories: Mapping[int, Category],
) -> dict[str, tuple[dict, tuple]]:
    """`{ledger: (view, key)}` for the ledgers a row's classification books
    into. The view is `{posting, contra}`, plus `postings` and `amount` (the
    entry's sum, as the posting lines carry it) for a split row; the key is
    the postings and contra, which is what moving a booking means, so a split
    that leaves one ledger's entry as it was is no move there.

    The classification's routing: a ledger's cutover gate (`_booking_gate`) is
    not consulted, so a row it holds or excludes is still listed there. A row
    whose split does not fit books nowhere until it does.
    """
    cls = _row_classification(row)
    txn = _row_txn(row)
    account = by_key.get((row["source"], row["source_account"]))
    try:
        targets = ledger_parts(cls, txn, routes, ledgers)
    except SplitUnfit:
        return {}
    out: dict[str, tuple[dict, tuple]] = {}
    for route in targets.routes:
        ledger = route["ledger"]
        postings, contra = _entry_postings(
            cls, txn, route, account, categories, targets.parts[ledger],
        )
        booking = {"posting": _main_posting(postings), "contra": contra or None}
        if cls.splits:
            booking["postings"] = _postings_view(postings)
            booking["amount"] = f"{sum((value for _name, value in postings), Decimal(0)):.2f}"
        key = (tuple((name, f"{value:.2f}") for name, value in postings), contra or None)
        out[ledger] = (booking, key)
    return out


# A rule test with no amount is figured on this one, so a percentage shows as cents.
RULE_TEST_AMOUNT = Decimal("-100.00")


def rule_test_shares(
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    *,
    routes: Sequence[dict],
    ledgers: Iterable[Any],
    categories: Mapping[int, Category],
) -> dict:
    """Each ledger's postings for a rule test's made-up transaction, planned
    as `_sync` plans them (`ledger_parts`, `_entry_postings`).

    No import account is known, so a ledger's contra is a rule's `book` or
    None, as the report's `booking` gives it. `ledgers` empty means every
    routed ledger has a file. An amount of 0 is figured on `RULE_TEST_AMOUNT`
    (`amount_assumed`). A split that does not fit books nowhere, as on import.
    """
    amount = Decimal(str(txn.amount))
    assumed = amount == 0
    if assumed:
        amount = RULE_TEST_AMOUNT
    txn = replace(txn, amount=amount)
    ledgers = list(ledgers) or [str(route.get("ledger", "")) for route in routes]
    out: dict[str, Any] = {
        "amount": f"{amount:.2f}", "amount_assumed": assumed, "split_unfit": False,
        "ledgers": [], "archived": [], "missing": [],
    }
    try:
        targets = ledger_parts(cls, txn, routes, ledgers)
    except SplitUnfit:
        out["split_unfit"] = True
        return out
    for route in targets.routes:
        ledger = route["ledger"]
        postings, contra = _entry_postings(
            cls, txn, {**route, "default_contra": ""}, None, categories, targets.parts[ledger],
        )
        out["ledgers"].append({
            "ledger": ledger,
            "postings": _postings_view(postings),
            "amount": f"{sum((value for _name, value in postings), Decimal(0)):.2f}",
            "contra": contra or None,
            "contra_source": "rule" if contra else "import_default",
        })
    out["archived"] = list(targets.archived)
    out["missing"] = list(targets.missing)
    return out


def _change_view(
    change: _RuleChange,
    routes: Sequence[dict],
    ledgers: list,
    by_key: Mapping[tuple, dict],
    categories: Mapping[int, Category],
    frozen: Mapping[str, str],
) -> dict:
    """One change as the preview shows it. `frozen` names the ledgers whose
    entry nothing rewrites (`diverged`, `legacy`), left out of `bookings`."""
    row, new = change.row, change.new
    after_row = {**row, **new}
    kinds: list[str] = []
    if set(_json_list(new["tags_json"])) - set(_json_list(row["tags_json"])):
        kinds.append("tag_added")
    for column, kind in (
        ("category_id", "category_changed"), ("payee", "payee_changed"),
        ("notes", "notes_changed"),
    ):
        if row[column] != new[column]:
            kinds.append(kind)
    if bool(row["skip"]) != bool(new["skip"]) or row["skip_ledgers_json"] != new["skip_ledgers_json"]:
        kinds.append("skipped")
    if row_splits(row) != row_splits(after_row):
        kinds.append("split_changed")
    # `_sync` leaves a row whose split does not fit where it is booked.
    unfit = not _split_fits(after_row)
    if unfit:
        kinds.append("split_unfit")
    before_books = _bookings_by_ledger(row, routes, ledgers, by_key, categories)
    after_books = _bookings_by_ledger(after_row, routes, ledgers, by_key, categories)
    # `_sync` books neither a possible duplicate nor a row waiting on an account.
    waiting = unfit or set(_json_list(row["review_flags_json"])) & {
        "possible_duplicate", "unmapped_account",
    }
    bookings = []
    for ledger in [] if waiting else sorted(set(before_books) | set(after_books)):
        before_view, before_key = before_books.get(ledger, (None, None))
        after_view, after_key = after_books.get(ledger, (None, None))
        if before_key != after_key and ledger not in frozen:
            bookings.append({"ledger": ledger, "before": before_view, "after": after_view})
    return {
        "id": row["id"],
        "date": row["txn_date"],
        "description": row["description"],
        "amount": row["amount"],
        "source": row["source"],
        "user": change.user,
        "kinds": kinds,
        "before": _slots_view(row["category_id"], row["tags_json"], row["payee"], categories),
        "after": _slots_view(new["category_id"], new["tags_json"], new["payee"], categories),
        "notes": {"before": row["notes"], "after": new["notes"]},
        "bookings": bookings,
    }


def apply_summary(views: Sequence[dict], *, left_user: int) -> dict:
    """Counts by kind over every change, and the booking moves per ledger."""
    counts = Counter(kind for view in views for kind in view["kinds"])
    moved = Counter(booking["ledger"] for view in views for booking in view["bookings"])
    return {
        "tag_added": counts["tag_added"],
        "category_changed": counts["category_changed"],
        "payee_changed": counts["payee_changed"],
        "notes_changed": counts["notes_changed"],
        "skipped": counts["skipped"],
        "split_changed": counts["split_changed"],
        "split_unfit": counts["split_unfit"],
        "booking_moved": dict(sorted(moved.items())),
        "user_rows": sum(1 for view in views if view["user"]),
        "user_rows_left": left_user,
    }


def _rules_columns(
    row: Mapping, scoped: Sequence[rule_engine.CompiledRuleV2], ledger_account: str = "",
) -> dict:
    """A stored row classified again by the rules, keeping what the model filled.

    A slot the model filled stays unless a rule that is not a hint now fills
    it, as when the model first answered; a tag only the model supplied stays.
    """
    hints = rule_engine.hint_ids(scoped)
    cls = rule_engine.classify(_row_txn(row, ledger_account), scoped)
    method = _class_method(cls, hints)
    firm = _firm_slots(cls, hints)
    rule_tags = sorted(cls.tags)
    tags = set(cls.tags)
    if row["class_method"] == "model" and not cls.skip:
        model = json.loads(row["model_json"] or "{}")
        filled = set(firm)
        kept = False
        if "payee" not in filled and row["payee"] is not None and row["payee"] == model.get("payee"):
            cls.payee = row["payee"]
            kept = True
        if (
            category_open(filled, cls.splits)
            and row["category_id"] is not None
            and row["category_id"] == model.get("category_id")
        ):
            cls.category_id = row["category_id"]
            # A posting a hint booked would win over the model's category.
            for hit in cls.hits:
                if hit.slot not in filled and hit.slot.startswith("book:") \
                        and hit.slot.endswith(":posting"):
                    ledger = hit.slot[len("book:"):-len(":posting")]
                    cls.book.pop((ledger, "posting"), None)
            kept = True
        model_tags = set(_json_list(row["tags_json"])) - set(_json_list(row["rule_tags_json"]))
        if model_tags and "tags" not in filled:
            tags |= model_tags
            kept = True
        if kept:
            method = "model"
    flags = [flag for flag in _json_list(row["review_flags_json"]) if flag != "uncategorized"]
    if _is_uncategorized(cls):
        flags.append("uncategorized")
    return {
        "payee": cls.payee,
        "category_id": cls.category_id,
        "notes": cls.notes,
        "tags_json": json.dumps(sorted(tags)),
        "rule_tags_json": json.dumps(rule_tags),
        "skip": int(cls.skip),
        "skip_ledgers_json": json.dumps(sorted(cls.skip_ledgers)),
        "book_json": json.dumps(_book_dict(cls)),
        # Only firm rules split a row, so nothing the model kept bears on it.
        "splits_json": parts_to_json(cls.splits),
        "class_method": method,
        "rule_ids_json": json.dumps(_rule_ids(cls)),
        "firm_slots_json": json.dumps(firm),
        "review_flags_json": json.dumps(flags),
    }


def _slots_view(category_id: Any, tags_json: str, payee: Any, categories: Mapping) -> dict:
    category = categories.get(category_id) if category_id is not None else None
    return {
        "category_id": category_id,
        "category_label": category_label(category) if category is not None else None,
        "tags": _json_list(tags_json),
        "payee": payee,
    }


def apply_rule(
    conn: sqlite3.Connection,
    rule_id: int,
    *,
    dry_run: bool,
    rules: Sequence[rule_engine.CompiledRuleV2],
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
    include_user: bool = False,
    limit: int = APPLY_PAGE_LIMIT,
    offset: int = 0,
    token: str | None = None,
) -> ApplyRuleResult:
    """Apply one rule's own actions to the stored rows it matches, and rebook those.

    The scope is every stored row whose source the rule covers and whose
    conditions match it, with `ledger_account` resolved as an import resolves
    it. Only the rule's actions are applied (`_apply_target`); a row the user
    classified gets the rule's tags with `include_user` and nothing else.
    Running every rule again is `reset_to_rules`, a different operation.

    A dry run returns every change a page at a time (`limit` from `offset`),
    the summary over all of them and a `token` digesting them; it writes
    nothing. A commit given a `token` recomputes the change set inside its
    write transaction and raises `ApplyPreviewStale` when it differs, so a
    sync landing between preview and commit cannot widen what is written.
    """
    target = next((compiled for compiled in rules if compiled.id == rule_id), None)
    if target is None:
        raise RuleNotFound(f"no transaction rule {rule_id} among the rules given")
    categories = categories or {}
    ledgers = list(ledgers)
    ledger_accounts = ledger_accounts_by_key(routes, ledgers, accounts)
    result = ApplyRuleResult(
        rule_id=rule_id, dry_run=dry_run, include_user=include_user, limit=limit, offset=offset,
    )

    if dry_run:
        matched, left_user, changes = _rule_changes(
            conn, target, rules, ledger_accounts, include_user=include_user,
        )
        by_key = _accounts_by_key(accounts)
        existing = _fetch_bookings(conn, [change.row["id"] for change in changes])
        views = [
            _change_view(change, routes, ledgers, by_key, categories, {
                ledger: booking["state"]
                for ledger, booking in existing.get(change.row["id"], {}).items()
                if booking["state"] in ("diverged", "legacy")
            })
            for change in changes
        ]
        result.in_scope = matched
        result.changed = len(changes)
        result.summary = apply_summary(views, left_user=left_user)
        result.changes = views[offset:offset + limit]
        result.token = _apply_token(rule_id, include_user, changes)
        return result

    now = _now()
    with _write_txn(conn):
        matched, _left_user, changes = _rule_changes(
            conn, target, rules, ledger_accounts, include_user=include_user,
        )
        current = _apply_token(rule_id, include_user, changes)
        if token is not None and token != current:
            raise ApplyPreviewStale(
                "the transactions changed since the preview; preview the rule again"
            )
        for change in changes:
            sets = ", ".join(f"{column} = ?" for column in change.new)
            conn.execute(
                f"UPDATE money_transactions SET {sets}, updated_at = ? WHERE id = ?",
                (*change.new.values(), now, change.row["id"]),
            )
    result.in_scope = matched
    result.changed = len(changes)
    result.token = current
    result.booking = _sync(
        conn, [change.row["id"] for change in changes],
        ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    )
    return result


# -----------------------------------------------------------------------------
# Undo an import
# -----------------------------------------------------------------------------


@dataclass
class UndoResult:
    batch_id: int
    # deleted (a staged batch), undone, or committed when a ledger refused
    state: str
    deleted: int = 0
    # Rows kept: {"id", "reason"}, reason user | diverged | ledger_missing | ledger_error
    kept: list[dict] = field(default_factory=list)
    failed: dict[str, list[str]] = field(default_factory=dict)


def discard_staged(conn: sqlite3.Connection, batch_id: int) -> UndoResult:
    """Delete a staged batch and its parsed rows. Touches no ledger and no stored row.

    Raises `BatchNotFound`, or `BatchStateError` when the batch is no longer
    staged (a commit got there first).
    """
    with _write_txn(conn):
        conn.execute(
            "DELETE FROM money_import_staged_rows WHERE batch_id IN"
            " (SELECT id FROM money_import_batches WHERE id = ? AND state = 'staged')",
            (batch_id,),
        )
        deleted = conn.execute(
            "DELETE FROM money_import_batches WHERE id = ? AND state = 'staged'", (batch_id,),
        ).rowcount
        if not deleted:
            batch = _load_batch(conn, batch_id, staged=False)
            raise BatchStateError(f"import batch {batch_id} is {batch['state']}, not staged")
    logger.info("money_intake_discarded batch=%s", batch_id)
    return UndoResult(batch_id=batch_id, state="deleted")


def undo_batch(conn: sqlite3.Connection, batch_id: int, *, ledgers: Iterable[Any]) -> UndoResult:
    """Take a batch back out of the ledgers and the store.

    A staged batch is deleted. For a committed one, every row whose entries
    can all be removed has them removed (`remove_entry`) and is deleted with
    its bookings. A row the user classified, or with an entry edited or
    deleted by hand, is kept and listed, so undo never discards a decision.

    The batch is `undoing` from before its bookings are read, so nothing
    books its rows meanwhile (`_frozen_rows`); an undo cut short leaves it
    there, and undoing it again finishes the job. It ends `undone`, or back
    at `committed` for a retry when a ledger refused its removals.
    """
    batch = _load_batch(conn, batch_id, staged=False)
    if batch["kind"] != "file":
        # The next sync would store the same ids again.
        raise BatchStateError(
            f"import batch {batch_id} is a {batch['kind']} batch, which has no undo"
        )
    if batch["state"] == "staged":
        return discard_staged(conn, batch_id)
    if batch["state"] not in ("committed", "undoing"):
        raise BatchStateError(f"import batch {batch_id} is {batch['state']}, not committed")
    with _write_txn(conn):
        conn.execute(
            "UPDATE money_import_batches SET state = 'undoing' WHERE id = ?", (batch_id,),
        )

    paths = _ledger_paths(ledgers)
    rows = conn.execute(
        "SELECT id, class_method FROM money_transactions WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()
    all_bookings = _fetch_bookings(conn, [r["id"] for r in rows])
    result = UndoResult(batch_id=batch_id, state="committed")
    kept: dict[int, str] = {}
    candidates: list[int] = []
    removals: dict[str, dict[str, int]] = {}
    for row in rows:
        txn_id = row["id"]
        booked = all_bookings.get(txn_id, {})
        if row["class_method"] == "user":
            kept[txn_id] = "user"
            continue
        if any(b["state"] == "diverged" for b in booked.values()):
            kept[txn_id] = "diverged"
            continue
        live = {ledger: b for ledger, b in booked.items() if b["state"] == "booked"}
        if any(ledger not in paths for ledger in live):
            kept[txn_id] = "ledger_missing"
            continue
        candidates.append(txn_id)
        for ledger, b in live.items():
            removals.setdefault(ledger, {})[b["entry_id"]] = txn_id

    now = _now()
    for ledger, plan in removals.items():
        try:
            outcome = ledger_edit.apply_entry_changes(
                paths[ledger], remove=list(plan), open_marker=OPEN_MARKER,
            )
        except Exception as exc:  # noqa: BLE001 - reported per ledger
            logger.warning(
                "money_intake_undo_failed ledger=%s error=%s", ledger, type(exc).__name__,
            )
            outcome = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        if outcome["status"] != "ok":
            result.failed[ledger] = list(
                outcome.get("validation_errors") or [outcome.get("error", "")]
            )
            for txn_id in plan.values():
                kept.setdefault(txn_id, "ledger_error")
            continue
        with _write_txn(conn):
            for entry_id, txn_id in plan.items():
                if outcome["entries"].get(entry_id) in ("removed", "missing"):
                    _set_booking_state(conn, txn_id, ledger, "removed", now)
                else:
                    _set_booking_state(conn, txn_id, ledger, "diverged", now)
                    kept[txn_id] = "diverged"

    deletable = [txn_id for txn_id in candidates if txn_id not in kept]
    with _write_txn(conn):
        for start in range(0, len(deletable), _ROWS_PER_QUERY):
            chunk = deletable[start:start + _ROWS_PER_QUERY]
            marks = ",".join("?" * len(chunk))
            conn.execute(f"DELETE FROM money_bookings WHERE transaction_id IN ({marks})", chunk)
            conn.execute(f"DELETE FROM money_transactions WHERE id IN ({marks})", chunk)
        result.state = "committed" if result.failed else "undone"
        conn.execute(
            "UPDATE money_import_batches SET state = ? WHERE id = ?", (result.state, batch_id),
        )
        _refresh_booking_flags(conn, kept, now)
    result.deleted = len(deletable)
    result.kept = [{"id": txn_id, "reason": kept[txn_id]} for txn_id in sorted(kept)]
    logger.info(
        "money_intake_undone batch=%s deleted=%d kept=%d failed_ledgers=%d",
        batch_id, result.deleted, len(result.kept), len(result.failed),
    )
    return result


# -----------------------------------------------------------------------------
# Review: reading stored rows, duplicate decisions, resets
# -----------------------------------------------------------------------------

# The review flags, in the order the review page groups them.
REVIEW_FLAGS = (
    "possible_duplicate", "unmapped_account", "split_unfit", "source_changed",
    "source_missing", "held", "model_unsure", "uncategorized", "model", "diverged",
)
# `replace` is "Use the new one" for a row Monarch re-created under a new id.
DUPLICATE_DECISIONS = ("book", "discard", "replace")
MAX_LIST_LIMIT = 500


def page_bounds(limit: Any, offset: Any) -> tuple[int, int]:
    """`limit` clamped to 1..MAX_LIST_LIMIT and `offset` to 0 or more, as every
    paged list and preview in the intake reads them."""
    return max(1, min(int(limit), MAX_LIST_LIMIT)), max(0, int(offset))


class NotADuplicate(ValueError):
    """A duplicate decision for a row that is not held as a possible duplicate."""


def _stored_postings(text: str | None) -> tuple[list[dict] | None, str | None]:
    """A booking's `postings_json` and their sum, or `(None, None)` for an
    unsplit row's (or a value no write of ours produced)."""
    try:
        postings = json.loads(text) if text else None
        if not isinstance(postings, list) or not postings:
            return None, None
        total = sum((Decimal(str(posting["amount"])) for posting in postings), Decimal(0))
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None, None
    return postings, f"{total:.2f}"


def _booking_views(
    bookings: Mapping[str, dict],
    in_ledger: Mapping[str, dict] | None = None,
    headers: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict]:
    """Each booking as a row view shows it. A split row's carries `postings`
    and `amount`, its entry's sum, which for a share is less than the row's."""
    in_ledger = in_ledger or {}
    headers = headers or {}
    views = []
    for ledger, booking in sorted(bookings.items()):
        postings, amount = _stored_postings(booking.get("postings_json"))
        views.append({
            "ledger": ledger,
            "state": booking["state"],
            "entry_id": booking["entry_id"],
            "posting_account": booking["posting_account"],
            "contra_account": booking["contra_account"],
            "booked_at": booking["booked_at"],
            "reason": booking["reason"],
            "postings": postings,
            "amount": amount,
            "in_ledger": _with_differences(in_ledger.get(ledger), headers.get(ledger)),
        })
    return views


def _with_differences(view: dict | None, header: Mapping[str, Any] | None) -> dict | None:
    """A present entry's view plus `differs`: each header field (`payee`,
    `narration`, `tags`) where the ledger's entry and the row's own entry
    disagree, as `{field, stored, ledger}`. The page compares accounts."""
    if view is None or header is None or view.get("status") != "present":
        return view
    differs = [
        {"field": name, "stored": header[name], "ledger": view.get(name)}
        for name in ("payee", "narration", "tags")
        if view.get(name) != header[name]
    ]
    return {**view, "differs": differs}


def _stored_headers(
    row: Mapping,
    categories: Mapping[int, Category],
    *,
    routes: Sequence[dict],
    ledgers: Sequence[Any],
    wanted: Iterable[str],
) -> dict[str, dict]:
    """The header the row's own entry in each `wanted` ledger is written with,
    in `read_entries`' shape. A split's ledgers can differ in narration and
    tags; a ledger the row no longer routes to gets the whole row's header."""
    cls = _row_classification(row)
    try:
        by_ledger = ledger_parts(cls, _row_txn(row), routes, ledgers).parts
    except SplitUnfit:
        by_ledger = {}
    out: dict[str, dict] = {}
    for ledger in wanted:
        parts = by_ledger.get(ledger)
        payee, narration = _entry_header(row, cls, categories, parts)
        out[ledger] = {
            "payee": payee, "narration": narration, "tags": sorted(_entry_tags(cls, parts)),
        }
    return out


def _diverged_entries(
    bookings: Mapping[int, Mapping[str, dict]], ledgers: Iterable[Any],
) -> dict[int, dict[str, dict]]:
    """What each diverged booking's entry holds now, `{txn_id: {ledger: view}}`.

    Only bookings still waiting on the user (not `accepted`), so a page of
    review rows reads each ledger once and a list of settled rows reads none.
    A view is `edit.read_entries`' answer, `unreadable` where the ledger
    could not be read, and `missing` for a booking with no entry id.
    """
    wanted: dict[str, dict[str, list[int]]] = {}
    out: dict[int, dict[str, dict]] = {}
    for txn_id, per_ledger in bookings.items():
        for ledger, booking in per_ledger.items():
            if booking["state"] != "diverged" or booking["reason"] == ACCEPTED_EDIT:
                continue
            if not booking["entry_id"]:
                out.setdefault(txn_id, {})[ledger] = {"status": "missing", "accounts": []}
                continue
            wanted.setdefault(ledger, {}).setdefault(booking["entry_id"], []).append(txn_id)
    paths = _ledger_paths(ledgers)
    for ledger, by_entry in sorted(wanted.items()):
        path = paths.get(ledger)
        read = ledger_edit.read_entries(path, by_entry) if path is not None else None
        for entry_id, txn_ids in by_entry.items():
            view = (read or {}).get(entry_id) or {"status": "unreadable", "accounts": []}
            for txn_id in txn_ids:
                out.setdefault(txn_id, {})[ledger] = view
    return out


def _duplicate_view(
    conn: sqlite3.Connection,
    row: Mapping,
    *,
    ledgers: Sequence[Any],
    routes: Sequence[dict],
    accounts: Mapping[tuple, dict],
) -> dict | None:
    """What a stored possible duplicate may duplicate: the row Monarch
    re-created, as stored, else worked out as staging did."""
    recorded = _json_object(row["review_detail_json"]).get("possible_duplicate")
    if isinstance(recorded, dict) and recorded.get("id") is not None:
        found = {"kind": recorded.get("kind", "import"), "id": recorded["id"]}
    else:
        account = accounts.get((row["source"], row["source_account"]))
        found = find_near_duplicate(
            conn, source=row["source"], source_account=row["source_account"],
            txn_date=row["txn_date"], amount=row["amount"], fingerprint=row["fingerprint"],
            source_id=row["source_id"],
            peers=_cross_source_peers(
                account, row["source"], list(accounts.values()),
                household_ledger(routes, ledgers),
            ),
        )
    if found is None:
        return None
    other = conn.execute(
        "SELECT source, txn_date, description, amount FROM money_transactions WHERE id = ?",
        (found["id"],),
    ).fetchone()
    if other is not None:
        found.update(source=other[0], date=other[1], description=other[2], amount=other[3])
    return found


def _source_account_name(row: Mapping) -> str:
    """The account's name as the source gave it, where `source_account` is an
    id nobody reads (a Monarch account); '' otherwise."""
    if not row["source_id"]:
        return ""
    raw = _json_object(row["raw_json"])
    account = raw.get("account")
    if not isinstance(account, dict):
        return ""
    return str(account.get("displayName") or "")


def _row_view(
    conn: sqlite3.Connection,
    row: Mapping,
    bookings: Mapping[str, dict],
    *,
    categories: Mapping[int, Category],
    accounts: Mapping[tuple, dict],
    ledgers: Sequence[Any],
    routes: Sequence[dict],
    in_ledger: Mapping[str, dict] | None = None,
) -> dict:
    account = accounts.get((row["source"], row["source_account"]))
    category = categories.get(row["category_id"]) if row["category_id"] is not None else None
    model = json.loads(row["model_json"] or "{}")
    flags = _json_list(row["review_flags_json"])
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "source": row["source"],
        "source_account": row["source_account"],
        "source_account_name": _source_account_name(row),
        "account_label": (account or {}).get("label") or "",
        "date": row["txn_date"],
        "amount": row["amount"],
        "currency": row["currency"],
        "description": row["description"],
        "src_payee": row["src_payee"],
        "src_category": row["src_category"],
        "src_subcategory": row["src_subcategory"],
        "src_type": row["src_type"],
        "payee": row["payee"],
        "category_id": row["category_id"],
        "category_label": category_label(category) if category is not None else None,
        "tags": _json_list(row["tags_json"]),
        "notes": row["notes"],
        "skip": bool(row["skip"]),
        "skip_ledgers": _json_list(row["skip_ledgers_json"]),
        "splits": json.loads(parts_to_json(parts_from_json(row["splits_json"], txn_id=row["id"]))),
        "book_into": _json_list(row["book_into_json"]),
        "class_method": row["class_method"],
        "rule_ids": _json_list(row["rule_ids_json"]),
        "model_state": row["model_state"],
        "model": model or None,
        "review_flags": flags,
        # Only what the flags it carries say; a dismissed flag's note stays behind.
        "review_detail": {
            flag: note for flag, note in _json_object(row["review_detail_json"]).items()
            if flag in flags or (flag == "currency_not_allowed" and "held" in flags)
        },
        "confirmed_at": row["confirmed_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "bookings": _booking_views(
            bookings, in_ledger,
            _stored_headers(row, categories, routes=routes, ledgers=ledgers, wanted=in_ledger)
            if in_ledger else None,
        ),
        "duplicate_of": (
            _duplicate_view(conn, row, ledgers=ledgers, routes=routes, accounts=accounts)
            if "possible_duplicate" in flags else None
        ),
    }


def _accounts_by_key(accounts: Sequence[dict]) -> dict[tuple, dict]:
    return {(a.get("source"), a.get("source_account")): a for a in accounts}


def list_imported(
    conn: sqlite3.Connection,
    *,
    flag: str | None = None,
    batch_id: int | None = None,
    ledger: str | None = None,
    limit: int = 100,
    offset: int = 0,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> dict:
    """Stored rows, newest first: `{"total", "transactions"}`.

    `flag` is one of `REVIEW_FLAGS`, or `any` for rows carrying at least one.
    `ledger` keeps the rows with a booking there in any state but `removed`,
    so a row held or excluded there counts and a row never routed there does not.
    """
    if flag is not None and flag != "any" and flag not in REVIEW_FLAGS:
        raise with_field(ValueError(
            "flag must be one of: any, " + ", ".join(REVIEW_FLAGS)
        ), "flag")
    limit, offset = page_bounds(limit, offset)
    where: list[str] = []
    params: list[Any] = []
    if flag == "any":
        where.append("review_flags_json != '[]'")
    elif flag is not None:
        where.append("EXISTS (SELECT 1 FROM json_each(review_flags_json) WHERE value = ?)")
        params.append(flag)
    if batch_id is not None:
        where.append("batch_id = ?")
        params.append(int(batch_id))
    if ledger is not None:
        where.append(
            "EXISTS (SELECT 1 FROM money_bookings b WHERE b.transaction_id = money_transactions.id"
            " AND b.ledger = ? AND b.state != 'removed')"
        )
        params.append(validate_ledger_name(ledger, "ledger"))
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM money_transactions{clause}", params,
    ).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM money_transactions{clause} "
        "ORDER BY txn_date DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    bookings = _fetch_bookings(conn, [r["id"] for r in rows])
    ledgers = list(ledgers)
    by_account = _accounts_by_key(accounts)
    in_ledger = _diverged_entries(bookings, ledgers)
    return {
        "total": total,
        "transactions": [
            _row_view(
                conn, row, bookings.get(row["id"], {}), categories=categories or {},
                accounts=by_account, ledgers=ledgers, routes=routes,
                in_ledger=in_ledger.get(row["id"]),
            )
            for row in rows
        ],
    }


def get_imported(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> dict:
    """One stored row as `list_imported` shows it. Raises `TransactionNotFound`."""
    return get_imported_rows(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts,
        categories=categories,
    )[0]


def get_imported_rows(
    conn: sqlite3.Connection,
    txn_ids: Sequence[int],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> list[dict]:
    """Stored rows as `list_imported` shows them, in the order asked, each
    ledger read once for all of them. Raises `TransactionNotFound`."""
    ids = list(dict.fromkeys(txn_ids))
    rows = {row["id"]: row for row in _fetch_rows(conn, ids)}
    missing = [txn_id for txn_id in ids if txn_id not in rows]
    if missing:
        raise TransactionNotFound(f"no imported transaction {missing[0]}")
    bookings = _fetch_bookings(conn, ids)
    ledgers = list(ledgers)
    by_account = _accounts_by_key(accounts)
    in_ledger = _diverged_entries(bookings, ledgers)
    return [
        _row_view(
            conn, rows[txn_id], bookings.get(txn_id, {}), categories=categories or {},
            accounts=by_account, ledgers=ledgers, routes=routes,
            in_ledger=in_ledger.get(txn_id),
        )
        for txn_id in txn_ids
    ]


def booked_row(view: Mapping) -> dict:
    """A `_row_view` cut to what a report of where rows landed needs: the
    shape of a sync's `booked` list and of a batch's rows."""
    return {
        "id": view["id"],
        "batch_id": view["batch_id"],
        "date": view["date"],
        "payee": _entry_payee(view["payee"], view["src_payee"], view["description"]),
        "description": view["description"],
        "amount": view["amount"],
        "currency": view["currency"],
        "account": view["account_label"] or view["source_account_name"] or view["source_account"],
        "tags": view["tags"],
        "review_flags": view["review_flags"],
        "bookings": [
            {
                "ledger": booking["ledger"],
                "state": booking["state"],
                "posting_account": booking["posting_account"],
                "reason": booking["reason"],
            }
            for booking in view["bookings"]
        ],
    }


def imported_summary(conn: sqlite3.Connection) -> dict:
    """How many stored rows carry each review flag; `total` counts rows with any."""
    counts = {flag: 0 for flag in REVIEW_FLAGS}
    for flag, n in conn.execute(
        "SELECT j.value, COUNT(DISTINCT t.id) FROM money_transactions t, "
        "json_each(t.review_flags_json) j GROUP BY j.value"
    ):
        if flag in counts:
            counts[flag] = n
    counts["total"] = conn.execute(
        "SELECT COUNT(*) FROM money_transactions WHERE review_flags_json != '[]'"
    ).fetchone()[0]
    counts["stored"] = conn.execute("SELECT COUNT(*) FROM money_transactions").fetchone()[0]
    return counts


def decide_duplicate(
    conn: sqlite3.Connection,
    txn_id: int,
    decision: str,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """Book a possible duplicate as it stands, discard it, or let it replace.

    Discard is the user's global skip: the row is kept, so the same row in a
    later export dedups against it rather than turning up again. For a row
    Monarch re-created under a new id, `book` is "Keep both" (the old row's
    `source_missing` flag goes too) and `replace` is "Use the new one": the
    new row books and the old one is skipped, which takes its entries out.
    A legacy booking the old row held moves to the new row as it is, so the
    new row does not book beside the legacy sync's entry.
    """
    if decision not in DUPLICATE_DECISIONS:
        raise with_field(
            ValueError("decision must be one of: " + ", ".join(DUPLICATE_DECISIONS)), "decision",
        )
    now = _now()
    synced = [txn_id]
    with _write_txn(conn):
        found = conn.execute(
            "SELECT review_flags_json, review_detail_json FROM money_transactions WHERE id = ?",
            (txn_id,),
        ).fetchone()
        if found is None:
            raise TransactionNotFound(f"no imported transaction {txn_id}")
        flags = _json_list(found[0])
        if "possible_duplicate" not in flags:
            raise NotADuplicate(f"imported transaction {txn_id} is not a possible duplicate")
        detail = _json_object(found[1])
        recorded = detail.pop("possible_duplicate", None)
        replaced_id = (
            recorded.get("id")
            if isinstance(recorded, dict) and recorded.get("kind") == "replaced" else None
        )
        if decision == "replace" and replaced_id is None:
            raise with_field(ValueError(
                "replace is only for a transaction the source re-created under a new id"
            ), "decision")
        flags = [flag for flag in flags if flag != "possible_duplicate"]
        if decision == "discard":
            _skip_for_user(conn, txn_id, now)
        else:
            conn.execute(
                "UPDATE money_transactions SET review_flags_json = ?, review_detail_json = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(flags), json.dumps(detail), now, txn_id),
            )
        if replaced_id is not None and decision != "discard":
            old = conn.execute(
                "SELECT review_flags_json FROM money_transactions WHERE id = ?", (replaced_id,),
            ).fetchone()
            if old is not None:
                if decision == "replace":
                    _skip_for_user(conn, replaced_id, now)
                    _carry_legacy_bookings(conn, replaced_id, txn_id, now)
                else:
                    kept = [flag for flag in _json_list(old[0]) if flag != "source_missing"]
                    conn.execute(
                        "UPDATE money_transactions SET review_flags_json = ?, updated_at = ?"
                        " WHERE id = ?",
                        (json.dumps(kept), now, replaced_id),
                    )
                _settle_absence(conn, replaced_id, now)
                synced.append(replaced_id)
    return _sync(
        conn, synced, ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    )


def _carry_legacy_bookings(
    conn: sqlite3.Connection, old_id: int, new_id: int, now: str,
) -> None:
    """Move the old row's `legacy` bookings to the row that replaces it: the
    legacy entry is the same transaction, and nothing in the store owns it."""
    for (ledger,) in conn.execute(
        "SELECT ledger FROM money_bookings WHERE transaction_id = ? AND state = 'legacy'",
        (old_id,),
    ).fetchall():
        conn.execute(
            "DELETE FROM money_bookings WHERE transaction_id = ? AND ledger = ?",
            (new_id, ledger),
        )
        conn.execute(
            "UPDATE money_bookings SET transaction_id = ?, updated_at = ?"
            " WHERE transaction_id = ? AND ledger = ?",
            (new_id, now, old_id, ledger),
        )


def _skip_for_user(conn: sqlite3.Connection, txn_id: int, now: str) -> None:
    """The user's global skip of a row, as a discarded duplicate takes it.
    Its review detail stays, so a `source_missing` it carried is not raised again."""
    conn.execute(
        "UPDATE money_transactions SET skip = 1, class_method = 'user',"
        " confirmed_at = COALESCE(confirmed_at, ?), review_flags_json = '[]',"
        " model_state = CASE WHEN model_state = 'pending' THEN '' ELSE model_state END,"
        " updated_at = ? WHERE id = ?",
        (now, now, txn_id),
    )


def preview_reclassify(
    conn: sqlite3.Connection,
    txn_id: int,
    changes: Any,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
    known_tags: Container[str] | None = None,
) -> dict:
    """What `reclassify` with these changes would write to each ledger. Writes nothing.

    `ledgers` lists `{ledger, action, reason, entry, posting_account,
    contra_account}` for each ledger the row routes into, `action` being
    `append`, `replace`, `diverged` (a hand-edited entry nothing rewrites),
    `legacy` (the old Monarch sync's entry), or `held` or `excluded` with the
    `reason` (a reclassify releases neither). `removed_from` names the
    ledgers whose entry would be taken out. Raises `SplitUnfit` when the
    row's split after the change, sent or stored, does not fit its amount,
    as `reclassify` does.
    """
    categories = categories or {}
    clean = validate_changes(changes, categories=categories, known_tags=known_tags)
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    row = dict(rows[0])
    for key, value in clean.items():
        column, encode = _RECLASSIFY_COLUMNS[key]
        row[column] = encode(value)
    row["class_method"] = "user"
    row["confirmed_at"] = _now()
    ledgers = list(ledgers)
    cls = _row_classification(row)
    txn = _row_txn(row)
    targets = ledger_parts(cls, txn, routes, ledgers)
    current = _fetch_bookings(conn, [txn_id]).get(txn_id, {})
    account = _accounts_by_key(accounts).get((row["source"], row["source_account"]))
    category = categories.get(cls.category_id) if cls.category_id is not None else None
    rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
    paths = _ledger_paths(ledgers)
    currencies: dict[str, CurrencyRules] = {}
    out_ledgers: list[dict] = []
    for route in targets.routes:
        ledger = route["ledger"]
        booking = current.get(ledger) or {}
        state = booking.get("state")
        if state in ("diverged", "legacy"):
            out_ledgers.append({
                "ledger": ledger, "action": state, "reason": "", "entry": None,
                "posting_account": booking.get("posting_account"),
                "contra_account": booking.get("contra_account"),
            })
            continue
        gate = None if state == "booked" else _booking_gate(
            conn, row, cls, txn, route, account, categories, rule_tags,
            parts=targets.parts[ledger], currencies=_ledger_currencies(currencies, paths, ledger),
        )
        if gate is not None:
            legacy = gate.state == "legacy"
            out_ledgers.append({
                "ledger": ledger, "action": gate.state, "reason": gate.reason, "entry": None,
                "posting_account": gate.posting if legacy else booking.get("posting_account"),
                "contra_account": gate.contra if legacy else booking.get("contra_account"),
            })
            continue
        entry_id = booking.get("entry_id") if state == "booked" else None
        entry = _build_entry(
            row, cls, txn, route, account, categories, entry_id or new_txn_id(),
            targets.parts[ledger],
        )
        out_ledgers.append({
            "ledger": ledger,
            "action": "replace" if state == "booked" else "append",
            "reason": "",
            "entry": entry.text if entry is not None else None,
            "posting_account": entry.posting if entry is not None else None,
            "contra_account": entry.contra if entry is not None else None,
        })
    kept = set(targets.ledgers) | set(targets.archived) | set(targets.missing)
    return {
        "classification": {
            "payee": cls.payee,
            "category_id": cls.category_id,
            "category_label": category_label(category) if category is not None else None,
            "tags": list(cls.tags),
            "notes": cls.notes,
            "skip": cls.skip,
            "skip_ledgers": sorted(cls.skip_ledgers),
            "splits": json.loads(parts_to_json(cls.splits)),
        },
        "waiting_duplicate": "possible_duplicate" in _json_list(row["review_flags_json"]),
        "ledgers": out_ledgers,
        "removed_from": sorted(
            ledger for ledger, booking in current.items()
            if booking["state"] == "booked" and ledger not in kept
        ),
        "archived": targets.archived,
        "missing": targets.missing,
    }


def merge_booking(into: BookingResult, other: BookingResult) -> BookingResult:
    for name in ("appended", "replaced", "unchanged", "removed", "held", "adopted",
                 "diverged", "legacy", "excluded", "waiting_duplicates", "waiting_unmapped",
                 "waiting_split"):
        setattr(into, name, getattr(into, name) + getattr(other, name))
    for name in ("archived", "missing"):
        merged = getattr(into, name)
        for ledger, n in getattr(other, name).items():
            merged[ledger] = merged.get(ledger, 0) + n
    for ledger, errors in other.failed.items():
        into.failed.setdefault(ledger, []).extend(errors)
    into.warnings.extend(other.warnings)
    into.appended_entries.extend(other.appended_entries)
    into.written_rows.extend(other.written_rows)
    return into


def _reset_one(
    path: Path, entry_id: str | None, entry: _Entry | None, result: BookingResult, ledger: str,
) -> str | None:
    """Rewrite (or remove, with no entry) a diverged entry over its `edited:` stamp.

    Returns the entry's status, `missing` with no id, or None when the ledger
    refused the write (recorded in `result.failed`).
    """
    if not entry_id:
        return "missing"
    try:
        if entry is not None:
            outcome = ledger_edit.apply_entry_changes(
                path, replace={entry_id: entry.text}, force=[entry_id],
                open_accounts=posting_accounts([entry.text]), open_marker=OPEN_MARKER,
            )
        else:
            outcome = ledger_edit.apply_entry_changes(
                path, remove=[entry_id], force=[entry_id], open_marker=OPEN_MARKER,
            )
    except Exception as exc:  # noqa: BLE001 - reported per ledger
        result.failed[ledger] = [f"{type(exc).__name__}: {exc}"]
        return None
    if outcome["status"] != "ok":
        result.failed[ledger] = list(
            outcome.get("validation_errors") or [outcome.get("error", "")]
        )
        return None
    return outcome["entries"].get(entry_id, "missing")


def _reset_blocked(conn: sqlite3.Connection, row: Mapping) -> str | None:
    """Why Reset leaves a row's diverged bookings alone, or None.

    A possible duplicate waits on its own decision. A row on an unmapped
    account books nowhere, and `_build_entry` would book it against the
    route's `default_contra`. A row whose split does not fit its amount
    waits for one that does. A row whose batch is being undone is frozen.
    """
    flags = _json_list(row["review_flags_json"])
    for flag in ("possible_duplicate", "unmapped_account"):
        if flag in flags:
            return flag
    if not _split_fits(row):
        return "split_unfit"
    if _frozen_rows(conn, [row["id"]]):
        return "undoing"
    return None


def reset_bookings(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """Make each diverged booking match the row again: the user's "Reset".

    A hand-edited entry is rewritten under its own id, or removed where the
    row no longer routes, and the edit is discarded. An entry deleted by
    hand is booked again under a new id where the row still routes. Then
    the row is synced as `sync_bookings` does. A possible duplicate is left
    for its own decision.
    """
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    row = rows[0]
    ledgers = list(ledgers)
    categories = categories or {}
    result = BookingResult()
    current = _fetch_bookings(conn, [txn_id]).get(txn_id, {})
    diverged = {ledger: b for ledger, b in current.items() if b["state"] == "diverged"}
    if diverged and _reset_blocked(conn, row) is None:
        cls = _row_classification(row)
        txn = _row_txn(row)
        targets = ledger_parts(cls, txn, routes, ledgers)
        desired = {r["ledger"]: r for r in targets.routes}
        paths = _ledger_paths(ledgers)
        account = _accounts_by_key(accounts).get((row["source"], row["source_account"]))
        now = _now()
        for ledger, booking in sorted(diverged.items()):
            path = paths.get(ledger)
            if path is None:
                result.failed.setdefault(ledger, ["no ledger file for this ledger"])
                continue
            route = desired.get(ledger)
            entry = None
            if route is not None:
                entry = _build_entry(
                    row, cls, txn, route, account, categories,
                    booking["entry_id"] or new_txn_id(), targets.parts[ledger],
                )
                if entry is None:
                    result.warnings.append(
                        f"{ledger}: transaction {txn_id} has no contra account; not booked"
                    )
                    continue
            status = _reset_one(path, booking["entry_id"], entry, result, ledger)
            if status is None:
                continue
            with _write_txn(conn):
                if status in ("replaced", "unchanged") and entry is not None:
                    result.replaced += 1
                    _upsert_booking(
                        conn, txn_id, ledger, state="booked", entry_id=booking["entry_id"],
                        posting=entry.posting, contra=entry.contra,
                        booked_at=booking["booked_at"] or now, now=now,
                        postings_json=_postings_json(entry),
                    )
                elif status == "removed":
                    result.removed += 1
                    _set_booking_state(conn, txn_id, ledger, "removed", now)
                elif status == "missing":
                    # Gone from the ledger: let it go, so the sync below books
                    # it afresh where the row still routes.
                    _upsert_booking(
                        conn, txn_id, ledger, state="removed", entry_id=None,
                        posting=booking["posting_account"], contra=booking["contra_account"],
                        booked_at=None, now=now, postings_json=booking["postings_json"],
                    )
                else:
                    result.warnings.append(
                        f"{ledger}: more than one entry carries the id of transaction "
                        f"{txn_id}; left as it is"
                    )
    logger.info("money_intake_reset txn=%s diverged=%d", txn_id, len(diverged))
    return merge_booking(result, _sync(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    ))


def preview_reset(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> dict:
    """What `reset_bookings` would do to each diverged booking. Writes nothing.

    `blocked` is `_reset_blocked`'s answer when Reset leaves the row alone. Each of `ledgers` is `{ledger, accepted, stored, in_ledger, action,
    reason, entry, posting_account, contra_account}`: `stored` is what the
    store booked, `in_ledger` the entry as the ledger holds it now, and
    `action` one of `replace` (rewritten under its id from the row's
    classification), `remove` (the row no longer routes there), `book` (gone
    from the ledger, booked again under a new id), `held`, `excluded` or
    `legacy` (gone, and the gate would not book it now; `reason` says why),
    or `none`, with `reason` `blocked`, `no_contra`, `ambiguous`,
    `unreadable` or `gone` (gone from a ledger the row no longer routes to).
    """
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    row = rows[0]
    ledgers = list(ledgers)
    categories = categories or {}
    current = _fetch_bookings(conn, [txn_id]).get(txn_id, {})
    diverged = {ledger: b for ledger, b in current.items() if b["state"] == "diverged"}
    blocked = _reset_blocked(conn, row)
    cls = _row_classification(row)
    txn = _row_txn(row)
    # A blocked row builds no entry, and a split that does not fit blocks it.
    targets = (
        ledger_parts(cls, txn, routes, ledgers) if blocked is None
        else target_ledgers(cls, routes, ledgers, txn)
    )
    desired = {r["ledger"]: r for r in targets.routes}
    account = _accounts_by_key(accounts).get((row["source"], row["source_account"]))
    rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
    reads = _diverged_entries(
        {txn_id: {ledger: {**b, "reason": ""} for ledger, b in diverged.items()}}, ledgers,
    ).get(txn_id, {})
    out: list[dict] = []
    for ledger, booking in sorted(diverged.items()):
        in_ledger = reads.get(ledger) or {"status": "unreadable", "accounts": []}
        view = {
            "ledger": ledger,
            "accepted": booking["reason"] == ACCEPTED_EDIT,
            "stored": {
                "posting_account": booking["posting_account"],
                "contra_account": booking["contra_account"],
            },
            "in_ledger": in_ledger,
            "action": "none", "reason": "", "entry": None,
            "posting_account": None, "contra_account": None,
        }
        out.append(view)
        route = desired.get(ledger)
        status = in_ledger["status"]
        if blocked is not None:
            view["reason"] = "blocked"
        elif status in ("ambiguous", "unreadable"):
            view["reason"] = status
        elif status == "present" and route is None:
            view["action"] = "remove"
        elif route is None:
            view["reason"] = "gone"
        else:
            # Reset's order: the contra first, then, for an entry gone from
            # the ledger, the gate the sync after it runs.
            entry = _build_entry(
                row, cls, txn, route, account, categories, booking["entry_id"] or new_txn_id(),
                targets.parts[ledger],
            )
            if entry is None:
                view["reason"] = "no_contra"
                continue
            if status == "missing":
                gate = _booking_gate(
                    conn, row, cls, txn, route, account, categories, rule_tags,
                    parts=targets.parts[ledger],
                    currencies=_ledger_currencies({}, _ledger_paths(ledgers), ledger),
                )
                if gate is not None:
                    view["action"], view["reason"] = gate.state, gate.reason
                    continue
            # A fresh booking gets an id the sync chooses, so its text would
            # show one that never lands.
            view.update(
                action="replace" if status == "present" else "book",
                entry=entry.text if status == "present" else None,
                posting_account=entry.posting, contra_account=entry.contra,
            )
    return {"blocked": blocked, "ledgers": out}


def reset_to_rules(
    conn: sqlite3.Connection,
    txn_id: int,
    *,
    rules: Sequence[rule_engine.CompiledRuleV2],
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> BookingResult:
    """Classify a row again from the rules and the model's stored answer, then sync.

    Undoes the user's own classification ("Reset to rules"): the row is no
    longer confirmed, rules fill what they fill, and the stored model answer
    fills the open slots as it did when it first came back.
    """
    categories = categories or {}
    ledgers = list(ledgers)
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    row = dict(rows[0])
    scoped = rule_engine.rules_v2_in_scope(rules, row["source"])
    ledger_account = _row_ledger_account(row, ledger_accounts_by_key(routes, ledgers, accounts))
    new = _reset_columns(row, scoped, categories, ledger_account)
    now = _now()
    with _write_txn(conn):
        sets = ", ".join(f"{column} = ?" for column in new)
        conn.execute(
            f"UPDATE money_transactions SET {sets}, confirmed_at = NULL, updated_at = ? "
            "WHERE id = ?",
            (*new.values(), now, txn_id),
        )
    return _sync(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    )


def _reset_columns(
    row: Mapping,
    scoped: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category],
    ledger_account: str = "",
) -> dict:
    """A row classified again from the rules and the model's stored answer.

    The rules fill what they fill and the stored model answer fills the open
    slots as it did when it first came back; the user's classification is not
    consulted. What `reset_to_rules` writes, and `apply_source_changes` for a
    row the source changed.
    """
    from istota.money.classifier import CONFIDENCE_FLOOR, ModelAnswer, _applied

    new = _rules_columns({**row, "class_method": "none"}, scoped, ledger_account)
    flags = [
        flag for flag in _json_list(new["review_flags_json"])
        if flag not in ("model", "model_unsure")
    ]
    stored = json.loads(row["model_json"] or "{}")
    if stored:
        category_id = stored.get("category_id")
        answer = ModelAnswer(
            category_id=category_id if category_id in categories else None,
            tags=[str(tag) for tag in stored.get("tags") or []],
            payee=stored.get("payee"),
            confidence=float(stored.get("confidence") or 0.0),
        )
        before = {
            "category_id": new["category_id"], "tags_json": new["tags_json"],
            "payee": new["payee"], "class_method": new["class_method"],
            "book_json": new["book_json"], "firm_slots_json": new["firm_slots_json"],
            "splits_json": new["splits_json"],
        }
        applied = _applied(before, answer)
        if applied != (
            new["category_id"], _json_list(new["tags_json"]), new["payee"], new["book_json"],
        ):
            new.update(
                category_id=applied[0], tags_json=json.dumps(applied[1]), payee=applied[2],
                book_json=applied[3], class_method="model",
            )
            flags.append("model")
        if answer.confidence < CONFIDENCE_FLOOR or answer.empty:
            flags.append("model_unsure")
        if applied[0] is not None:
            flags = [flag for flag in flags if flag != "uncategorized"]
    new["review_flags_json"] = json.dumps(flags)
    return new


# -----------------------------------------------------------------------------
# The source changing a stored row (Monarch), and rows waiting on an account
# -----------------------------------------------------------------------------

# The source columns a fetched row is compared on; each change is one entry
# in a `source_changed` note.
COMPARED_SOURCE_FIELDS = (
    "txn_date", "amount", "description", "src_payee", "src_category", "src_notes",
    "src_tags_json", "source_account",
)
# A change to one of these makes an entry wrong whoever classified the row.
_ENTRY_FIELDS = ("txn_date", "amount", "source_account")
# A stored row dated this close after the fetched window's start is not
# called missing: Monarch may only have moved its date out of the window.
SOURCE_MISSING_EDGE_DAYS = 3
# Consecutive fetches a row must be absent from before it is `source_missing`:
# one fetch can drop a row when rows shift across a page boundary.
SOURCE_MISSING_ABSENCES = 2
# Review-detail notes about a row the source stopped returning: `source_absent`
# counts the absences before the flag, `source_missing` is the flag's note.
_ABSENCE_NOTES = ("source_absent", "source_missing")
_FLAGGED_MISSING = (
    "(EXISTS (SELECT 1 FROM json_each(review_flags_json) WHERE value = 'source_missing')"
    " OR json_extract(review_detail_json, '$.source_missing') IS NOT NULL)"
)
_FLAGGED_UNMAPPED = (
    "EXISTS (SELECT 1 FROM json_each(review_flags_json) WHERE value = 'unmapped_account')"
)


@dataclass
class RebookResult:
    """What `rebook_unmapped` did with the rows waiting on an import account."""

    booked: int = 0
    # Per reason (`not_imported`, `before_start`, `after_end`), the rows skipped.
    skipped: dict[str, int] = field(default_factory=dict)
    # Rows sent back to the model pass, and their batches, for the caller to queue.
    pending: list[int] = field(default_factory=list)
    pending_batches: list[int] = field(default_factory=list)
    booking: BookingResult = field(default_factory=BookingResult)

    def as_dict(self) -> dict:
        return {
            "status": "ok", "booked": self.booked, "skipped": dict(self.skipped),
            "booking": self.booking.as_dict(),
        }


@dataclass
class SourceChangesResult:
    """What `apply_source_changes` did to the stored rows a fetch returned."""

    # Rows whose source fields changed, and of those the ones classified again.
    changed: int = 0
    reclassified: int = 0
    # Rows carrying `source_changed` after this pass.
    source_changed: int = 0
    # Guarded writes a concurrent edit won; each was planned again and written.
    lost_races: int = 0
    # Rows newly flagged `source_missing`, and rows back in the fetch.
    missing: int = 0
    returned: int = 0
    # Rows absent from this fetch but not yet often enough to be flagged.
    absent: int = 0
    # Rows held as a replacement of a row that came back, booked as their own.
    released: int = 0
    # Rows sent back to the model pass, and their batches, for the caller to queue.
    pending: list[int] = field(default_factory=list)
    pending_batches: list[int] = field(default_factory=list)
    # `rebook_unmapped` over every mapped account, as a dict.
    remapped: dict = field(default_factory=dict)
    booking: BookingResult = field(default_factory=BookingResult)


@dataclass
class _SourceChange:
    txn_id: int
    batch_id: int
    sets: dict[str, Any]
    # The new fingerprint when it moved; the row then takes its next free occurrence.
    fingerprint: str | None
    # Classified again from the rules: the write loses to a user's classification.
    reclassified: bool
    flagged: bool
    pending: bool


def _iso_date(value: Any, field_name: str) -> str:
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise with_field(ValueError(f"{field_name} must be a date (YYYY-MM-DD)"), field_name) from None


def _posting(cls: rule_engine.Classification, txn: NormalizedTransaction, ledger: str,
             categories: Mapping[int, Category]) -> str:
    return rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=categories, fallback_contra="",
    )[0]


def _source_field_changes(row: Mapping, new: Mapping[str, str]) -> dict[str, dict]:
    changes: dict[str, dict] = {}
    for name in COMPARED_SOURCE_FIELDS:
        old = row[name]
        if name == "src_tags_json":
            same = sorted(map(str, _json_list(old))) == sorted(map(str, _json_list(new[name])))
        else:
            same = (old or "") == (new[name] or "")
        if not same:
            changes[name] = {"old": old, "new": new[name]}
    return changes


def _plan_source_change(
    row: Mapping,
    txn: NormalizedTransaction,
    bookings: Mapping[str, dict],
    *,
    scoped: Sequence[rule_engine.CompiledRuleV2],
    routes: Sequence[dict],
    ledgers: list,
    accounts: Mapping[tuple, dict],
    ledger_accounts: Mapping[tuple, str],
    categories: Mapping[int, Category],
    model_pass: bool,
    now: str,
) -> _SourceChange | None:
    """What a fetched row changes in its stored row, or None when nothing.

    A row nobody classified by hand is classified again (`_reset_columns`);
    a user's classification is kept and the row flagged. Either way a
    diverged or legacy booking the change would leave wrong flags the row:
    the ledger is the user's to correct.
    """
    new_src = _source_columns(txn)
    changes = _source_field_changes(row, new_src)
    if not changes:
        return None
    sets: dict[str, Any] = dict(new_src)
    new_fp = fingerprint(txn, row["source"])
    updated = {**row, **sets}
    user = row["class_method"] == "user"
    pending = False
    if not user:
        columns = _reset_columns(
            updated, scoped, categories, _row_ledger_account(updated, ledger_accounts),
        )
        sets.update(columns)
        updated.update(columns)
        # A row the model never answered goes to it; a stored answer was reused.
        pending = (
            model_pass
            and wants_model(
                columns["class_method"], json.loads(columns["firm_slots_json"]),
                row_splits(columns),
            )
            and not _json_object(row["model_json"])
        )
        if pending:
            sets["model_state"] = "pending"

    # A skipped row is `user` whether the user skipped it or the system did on
    # their behalf (a removed duplicate, a mapping that starts after it); either
    # way it books nowhere, so a change to it alone is nothing to review.
    reasons: list[dict] = [{"reason": "user_classified"}] if user and not row["skip"] else []
    entry_moved = any(name in changes for name in _ENTRY_FIELDS)
    old_cls, new_cls = _row_classification(row), _row_classification(updated)
    old_txn, new_txn = _row_txn(row), _row_txn(updated)
    old_routes = set(target_ledgers(old_cls, routes, ledgers, old_txn).ledgers)
    new_routes = set(target_ledgers(new_cls, routes, ledgers, new_txn).ledgers)
    for ledger, booking in sorted(bookings.items()):
        if booking["state"] == "diverged" and entry_moved:
            reasons.append({"reason": "diverged_entry", "ledger": ledger})
        elif booking["state"] == "legacy" and (
            entry_moved
            or (ledger in old_routes and ledger not in new_routes)
            or _posting(old_cls, old_txn, ledger, categories)
            != _posting(new_cls, new_txn, ledger, categories)
            # A legacy entry is whole; a split the rules now give would book it otherwise.
            or old_cls.splits != new_cls.splits
        ):
            reasons.append({"reason": "legacy_entry", "ledger": ledger})

    flags = _json_list(updated["review_flags_json"])
    if (
        "source_account" in changes
        and (row["source"], txn.account_name) not in accounts
        and "unmapped_account" not in flags
    ):
        flags.append("unmapped_account")
    detail = _json_object(row["review_detail_json"])
    if reasons:
        earlier = detail.get("source_changed") if "source_changed" in flags else None
        if isinstance(earlier, dict):
            # Not reviewed yet: one note, from the first old value to the last new one.
            merged = dict(earlier.get("changes") or {})
            for name, change in changes.items():
                merged[name] = {"old": (merged.get(name) or change)["old"], "new": change["new"]}
            known = list(earlier.get("reasons") or [])
            reasons = known + [reason for reason in reasons if reason not in known]
            changes = merged
        detail["source_changed"] = {"changes": changes, "reasons": reasons, "at": now}
        if "source_changed" not in flags:
            flags.append("source_changed")
    sets["review_flags_json"] = json.dumps(flags)
    sets["review_detail_json"] = json.dumps(detail)
    return _SourceChange(
        txn_id=row["id"], batch_id=row["batch_id"], sets=sets,
        fingerprint=new_fp if new_fp != row["fingerprint"] else None,
        reclassified=not user, flagged="source_changed" in flags, pending=pending,
    )


def _write_source_change(
    conn: sqlite3.Connection, change: _SourceChange, now: str, *, updated_at: str | None,
) -> bool:
    """Write one planned change; False when the guard (`updated_at`, and for a
    reclassified row a user's classification since) says another edit won."""
    sql = ", ".join(f"{column} = ?" for column in change.sets) + ", updated_at = ?"
    params: list[Any] = [*change.sets.values(), now]
    if change.fingerprint is not None:
        sql += (
            ", fingerprint = ?, occurrence ="
            " (SELECT COALESCE(MAX(occurrence), 0) + 1 FROM money_transactions"
            " WHERE fingerprint = ?)"
        )
        params += [change.fingerprint, change.fingerprint]
    where = " WHERE id = ?"
    params.append(change.txn_id)
    if updated_at is not None:
        where += " AND updated_at = ?"
        params.append(updated_at)
        if change.reclassified:
            where += " AND class_method != 'user'"
    cur = conn.execute(f"UPDATE money_transactions SET {sql}{where}", params)
    return cur.rowcount == 1


def _flag_missing(
    conn: sqlite3.Connection, txn_id: int, now: str, *, replaced_by: int | None = None,
) -> None:
    """Flag a stored row `source_missing`: the source no longer returns it."""
    found = conn.execute(
        "SELECT review_flags_json, review_detail_json FROM money_transactions WHERE id = ?",
        (txn_id,),
    ).fetchone()
    if found is None:
        return
    flags = _json_list(found[0])
    if "source_missing" not in flags:
        flags.append("source_missing")
    detail = _json_object(found[1])
    detail.pop("source_absent", None)
    note: dict[str, Any] = {"since": now}
    if replaced_by is not None:
        note["replaced_by"] = replaced_by
    detail["source_missing"] = note
    conn.execute(
        "UPDATE money_transactions SET review_flags_json = ?, review_detail_json = ?,"
        " updated_at = ? WHERE id = ?",
        (json.dumps(flags), json.dumps(detail), now, txn_id),
    )


def _note_replacement(conn: sqlite3.Connection, txn_id: int, new_id: int, now: str) -> None:
    """Record on a stored row that `new_id` looks like it re-created. A row
    already flagged missing takes the pairing in its flag's note; any other
    starts (or joins) its absence count, which `apply_source_changes` keeps."""
    found = conn.execute(
        "SELECT review_flags_json, review_detail_json FROM money_transactions WHERE id = ?",
        (txn_id,),
    ).fetchone()
    if found is None:
        return
    detail = _json_object(found[1])
    if "source_missing" in _json_list(found[0]) or "source_missing" in detail:
        _flag_missing(conn, txn_id, now, replaced_by=new_id)
        return
    absent = detail.get("source_absent") if isinstance(detail.get("source_absent"), dict) else {}
    detail["source_absent"] = {"count": int(absent.get("count") or 0), "replaced_by": new_id}
    conn.execute(
        "UPDATE money_transactions SET review_detail_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(detail), now, txn_id),
    )


def _settle_absence(conn: sqlite3.Connection, txn_id: int, now: str) -> None:
    """The user decided about a re-created pair: an absence count on the old
    row becomes a `source_missing` note with no flag, so it is not raised
    later, as a dismissed flag's note is not."""
    found = conn.execute(
        "SELECT review_detail_json FROM money_transactions WHERE id = ?", (txn_id,),
    ).fetchone()
    if found is None:
        return
    detail = _json_object(found[0])
    absent = detail.pop("source_absent", None)
    if absent is None:
        return
    note: dict[str, Any] = {"since": now}
    if isinstance(absent, dict) and absent.get("replaced_by") is not None:
        note["replaced_by"] = absent["replaced_by"]
    detail.setdefault("source_missing", note)
    conn.execute(
        "UPDATE money_transactions SET review_detail_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(detail), now, txn_id),
    )


def _release_replacement(
    conn: sqlite3.Connection, old_id: int, new_id: Any, now: str,
) -> bool:
    """The old row is back in the fetch, so the row held as its replacement is
    a transaction of its own: its possible-duplicate hold goes. True when it
    was still held as that row's replacement."""
    if not isinstance(new_id, int) or isinstance(new_id, bool):
        return False
    found = conn.execute(
        "SELECT review_flags_json, review_detail_json FROM money_transactions WHERE id = ?",
        (new_id,),
    ).fetchone()
    if found is None or "possible_duplicate" not in _json_list(found[0]):
        return False
    detail = _json_object(found[1])
    recorded = detail.get("possible_duplicate")
    if not (isinstance(recorded, dict) and recorded.get("kind") == "replaced"
            and recorded.get("id") == old_id):
        return False
    detail.pop("possible_duplicate", None)
    flags = [flag for flag in _json_list(found[0]) if flag != "possible_duplicate"]
    conn.execute(
        "UPDATE money_transactions SET review_flags_json = ?, review_detail_json = ?,"
        " updated_at = ? WHERE id = ?",
        (json.dumps(flags), json.dumps(detail), now, new_id),
    )
    return True


def _rows_by_source_id(
    conn: sqlite3.Connection, source: str, source_ids: Sequence[str],
) -> dict[str, sqlite3.Row]:
    out: dict[str, sqlite3.Row] = {}
    for start in range(0, len(source_ids), _ROWS_PER_QUERY):
        chunk = list(source_ids[start:start + _ROWS_PER_QUERY])
        marks = ",".join("?" * len(chunk))
        for found in conn.execute(
            f"SELECT * FROM money_transactions WHERE source = ? AND source_id IN ({marks})",
            (source, *chunk),
        ):
            out[found["source_id"]] = found
    return out


def apply_source_changes(
    conn: sqlite3.Connection,
    fetched: Iterable[NormalizedTransaction],
    *,
    window_start: Any,
    window_end: Any,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
    model_pass: bool = False,
    source: str = MONARCH_SOURCE,
) -> SourceChangesResult:
    """Bring the stored rows a fetch returned up to date with it, then book them.

    `fetched` is every row the source returned for the window
    `[window_start, window_end]`, normalized for the store; rows not stored
    yet are `ingest_rows`'s. For each stored row whose source fields
    (`COMPARED_SOURCE_FIELDS`) changed, the fields are written, and an
    amount, date, description or account change moves the fingerprint to its
    next free occurrence. A row nobody classified by hand is classified again
    from the current rules, keeping a stored model answer in the slots no
    rule fills; with `model_pass` a row the model never answered and no user
    rule settles goes back to `pending`. That write is guarded: it loses to a
    user's classification made since the row was read, and the row is then
    planned again under the write lock. A user's classification is kept, and
    the row is flagged `source_changed` with the old and new values. A
    diverged booking (edited or deleted by hand) or a legacy one (the old
    Monarch sync's) is never rewritten: a change that would leave it wrong
    flags the row `source_changed` with reason `diverged_entry` or
    `legacy_entry` and the ledger. Every changed row is then synced. A row
    moved onto an account with no import account is flagged
    `unmapped_account` and waits for it.

    A stored row of `source` dated inside the window, at least
    `SOURCE_MISSING_EDGE_DAYS` after its start, that `SOURCE_MISSING_ABSENCES`
    consecutive fetches did not return is flagged `source_missing` (the count
    lives in its review detail as `source_absent`); nothing is removed. A row
    once flagged is not flagged again while its note stands (the user kept
    it, or removed it); a row back in a fetch loses the flag, the note and
    the count, and a row held as its replacement is released and booked. Last, rows waiting on an account that
    now has an import account are classified again and booked
    (`rebook_unmapped`), which an import-account save does too but may have
    left to the next sync; their rows sent to the model are in `pending`.
    """
    ledgers = list(ledgers)
    categories = categories or {}
    start = _iso_date(window_start, "window_start")
    end = _iso_date(window_end, "window_end")
    by_id: dict[str, NormalizedTransaction] = {}
    for txn in fetched:
        if txn.source_id:
            by_id[str(txn.source_id)] = txn
    scoped = rule_engine.rules_v2_in_scope(rules, source)
    by_key = _accounts_by_key(accounts)
    plan_config = {
        "scoped": scoped, "routes": routes, "ledgers": ledgers, "accounts": by_key,
        "ledger_accounts": ledger_accounts_by_key(routes, ledgers, accounts),
        "categories": categories, "model_pass": model_pass,
    }
    result = SourceChangesResult()

    stored = _rows_by_source_id(conn, source, list(by_id))
    current = _fetch_bookings(conn, [found["id"] for found in stored.values()])
    now = _now()
    planned: list[tuple[_SourceChange, str]] = []
    for source_id, found in stored.items():
        change = _plan_source_change(
            dict(found), by_id[source_id], current.get(found["id"], {}), now=now, **plan_config,
        )
        if change is not None:
            planned.append((change, found["updated_at"]))

    written: list[_SourceChange] = []
    with _write_txn(conn):
        for change, updated_at in planned:
            if not _write_source_change(conn, change, now, updated_at=updated_at):
                # Another edit landed since the read; under the write lock now,
                # plan again from the row as it is.
                result.lost_races += 1
                fresh = _fetch_rows(conn, [change.txn_id])
                if not fresh:
                    continue
                txn = by_id[fresh[0]["source_id"]]
                change = _plan_source_change(
                    dict(fresh[0]), txn,
                    _fetch_bookings(conn, [change.txn_id]).get(change.txn_id, {}),
                    now=now, **plan_config,
                )
                if change is None:
                    continue
                _write_source_change(conn, change, now, updated_at=None)
            written.append(change)
        pending = [change for change in written if change.pending]
        result.pending = sorted(change.txn_id for change in pending)
        result.pending_batches = sorted({change.batch_id for change in pending})
        if result.pending_batches:
            marks = ",".join("?" * len(result.pending_batches))
            conn.execute(
                f"UPDATE money_import_batches SET model_state = 'pending' WHERE id IN ({marks})",
                result.pending_batches,
            )

        edge = (date.fromisoformat(start) + timedelta(days=SOURCE_MISSING_EDGE_DAYS)).isoformat()
        for txn_id, source_id, flags_json, detail_json in conn.execute(
            "SELECT id, source_id, review_flags_json, review_detail_json"
            " FROM money_transactions WHERE source = ? AND source_id != ''"
            " AND txn_date BETWEEN ? AND ?",
            (source, edge, end),
        ).fetchall():
            if source_id in by_id:
                continue
            if "source_missing" in _json_list(flags_json) or (
                "source_missing" in _json_object(detail_json)
            ):
                continue
            detail = _json_object(detail_json)
            absent = detail.get("source_absent")
            absent = dict(absent) if isinstance(absent, dict) else {}
            absent["count"] = int(absent.get("count") or 0) + 1
            if absent["count"] >= SOURCE_MISSING_ABSENCES:
                _flag_missing(conn, txn_id, now, replaced_by=absent.get("replaced_by"))
                result.missing += 1
                continue
            detail["source_absent"] = absent
            conn.execute(
                "UPDATE money_transactions SET review_detail_json = ?, updated_at = ?"
                " WHERE id = ?",
                (json.dumps(detail), now, txn_id),
            )
            result.absent += 1
        released: list[int] = []
        for txn_id, source_id, detail_json in conn.execute(
            "SELECT id, source_id, review_detail_json FROM money_transactions"
            " WHERE source = ? AND source_id != ''"
            " AND json_extract(review_detail_json, '$.source_absent') IS NOT NULL",
            (source,),
        ).fetchall():
            if source_id not in by_id:
                continue
            detail = _json_object(detail_json)
            absent = detail.pop("source_absent", None)
            conn.execute(
                "UPDATE money_transactions SET review_detail_json = ?, updated_at = ?"
                " WHERE id = ?",
                (json.dumps(detail), now, txn_id),
            )
            new_id = absent.get("replaced_by") if isinstance(absent, dict) else None
            if _release_replacement(conn, txn_id, new_id, now):
                released.append(new_id)
        result.released = len(released)
        for txn_id, source_id, flags_json, detail_json in conn.execute(
            "SELECT id, source_id, review_flags_json, review_detail_json"
            f" FROM money_transactions WHERE source = ? AND source_id != '' AND {_FLAGGED_MISSING}",
            (source,),
        ).fetchall():
            if source_id not in by_id:
                continue
            flags = [flag for flag in _json_list(flags_json) if flag != "source_missing"]
            detail = _json_object(detail_json)
            detail.pop("source_missing", None)
            conn.execute(
                "UPDATE money_transactions SET review_flags_json = ?, review_detail_json = ?,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(flags), json.dumps(detail), now, txn_id),
            )
            result.returned += 1

    result.changed = len(written)
    result.reclassified = sum(1 for change in written if change.reclassified)
    result.source_changed = sum(1 for change in written if change.flagged)
    logger.info(
        "money_intake_source_changes source=%s fetched=%d changed=%d reclassified=%d "
        "flagged=%d lost_races=%d missing=%d absent=%d returned=%d released=%d pending=%d",
        source, len(by_id), result.changed, result.reclassified, result.source_changed,
        result.lost_races, result.missing, result.absent, result.returned, result.released,
        len(result.pending),
    )
    to_sync = list(dict.fromkeys([change.txn_id for change in written] + released))
    if to_sync:
        result.booking = _sync(
            conn, to_sync, ledgers=ledgers, routes=routes,
            accounts=accounts, categories=categories,
        )
    remapped = rebook_unmapped(
        conn, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules,
        categories=categories, model_pass=model_pass,
    )
    result.remapped = remapped.as_dict()
    result.pending = sorted(set(result.pending) | set(remapped.pending))
    result.pending_batches = sorted(set(result.pending_batches) | set(remapped.pending_batches))
    merge_booking(result.booking, remapped.booking)
    return result


def _same_classification(row: Mapping, columns: Mapping) -> bool:
    """Whether reclassified `columns` book a stored row as it is booked now."""
    return (
        row["category_id"] == columns["category_id"]
        and (row["payee"] or "") == (columns["payee"] or "")
        and (row["notes"] or "") == (columns["notes"] or "")
        and int(row["skip"]) == int(columns["skip"])
        and set(_json_list(row["tags_json"])) == set(_json_list(columns["tags_json"]))
        and set(_json_list(row["skip_ledgers_json"]))
        == set(_json_list(columns["skip_ledgers_json"]))
        and _json_object(row["book_json"]) == _json_object(columns["book_json"])
        and row_splits(row) == row_splits(columns)
    )


def rebook_unmapped(
    conn: sqlite3.Connection,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
    source_accounts: Iterable[tuple[str, str]] | None = None,
    model_pass: bool = False,
) -> RebookResult:
    """Book the stored rows that waited on an import account, now that it exists.

    Every row flagged `unmapped_account` whose `(source, source_account)` has
    an import account in `accounts` (only those in `source_accounts`, when
    given) is planned again against it. One it takes loses the flag, is
    classified again from `rules` with the ledger account the mapping now
    gives it, as `apply_source_changes` classifies a row whose source changed
    (a user's classification is kept), and is booked: the account's own tag
    rule and any `ledger_account` condition could not match it while it
    waited. With `model_pass` a row the model never answered and no firm rule
    settles goes back to `pending`. A row the user accepted while it waited
    keeps its acceptance when the classification comes out the same; when
    it changes, the acceptance is cleared so the row is reviewed again. One
    the account does not take (disabled,
    before its `starts_on`, on or after its `ends_on`) loses the flag too and
    takes the global skip as the user's decision, so no rule rerun books it,
    with the reason in its review detail. Rows on an account still unmapped
    keep waiting.

    Rows are read and written inside one write transaction, so the
    classifier, which re-reads a row before it writes its answer, cannot
    land between the two.
    """
    ledgers = list(ledgers)
    categories = categories or {}
    by_key = _accounts_by_key(accounts)
    ledger_accounts = ledger_accounts_by_key(routes, ledgers, accounts)
    scoped_by_source: dict[str, list[rule_engine.CompiledRuleV2]] = {}
    wanted = None if source_accounts is None else {tuple(key) for key in source_accounts}
    result = RebookResult()
    touched: list[int] = []
    pending: list[tuple[int, int]] = []
    now = _now()
    with _write_txn(conn):
        for found in conn.execute(
            f"SELECT * FROM money_transactions WHERE {_FLAGGED_UNMAPPED} ORDER BY id"
        ).fetchall():
            key = (found["source"], found["source_account"])
            account = by_key.get(key)
            if account is None or (wanted is not None and key not in wanted):
                continue
            detail = _json_object(found["review_detail_json"])
            detail.pop("unmapped_account", None)
            state = _range_state(account, found["txn_date"])
            if state is None:
                sets: dict[str, Any] = {}
                flags_json = found["review_flags_json"]
                if found["class_method"] != "user":
                    if found["source"] not in scoped_by_source:
                        scoped_by_source[found["source"]] = rule_engine.rules_v2_in_scope(
                            rules, found["source"],
                        )
                    sets = _reset_columns(
                        dict(found), scoped_by_source[found["source"]], categories,
                        _row_ledger_account(found, ledger_accounts),
                    )
                    if found["confirmed_at"] is not None:
                        if _same_classification(found, sets):
                            # The user accepted this classification; it stands as accepted.
                            sets = {}
                        else:
                            # Their acceptance was of something else: back to Review.
                            sets["confirmed_at"] = None
                if sets:
                    flags_json = sets["review_flags_json"]
                    if (
                        model_pass
                        and wants_model(
                            sets["class_method"], json.loads(sets["firm_slots_json"]),
                            row_splits(sets),
                        )
                        and not _json_object(found["model_json"])
                    ):
                        sets["model_state"] = "pending"
                        pending.append((found["id"], found["batch_id"]))
                sets["review_flags_json"] = json.dumps([
                    flag for flag in _json_list(flags_json) if flag != "unmapped_account"
                ])
                sets["review_detail_json"] = json.dumps(detail)
                assignments = ", ".join(f"{column} = ?" for column in sets)
                conn.execute(
                    f"UPDATE money_transactions SET {assignments}, updated_at = ? WHERE id = ?",
                    (*sets.values(), now, found["id"]),
                )
                result.booked += 1
            else:
                flags = [flag for flag in _json_list(found["review_flags_json"])
                         if flag != "unmapped_account"]
                detail["unmapped_account"] = {"skipped": state}
                conn.execute(
                    "UPDATE money_transactions SET skip = 1, class_method = 'user',"
                    " review_flags_json = ?, review_detail_json = ?,"
                    " model_state = CASE WHEN model_state = 'pending' THEN '' ELSE model_state END,"
                    " updated_at = ? WHERE id = ?",
                    (json.dumps(flags), json.dumps(detail), now, found["id"]),
                )
                _count(result.skipped, state)
            touched.append(found["id"])
        result.pending = sorted(txn_id for txn_id, _batch in pending)
        result.pending_batches = sorted({batch_id for _txn, batch_id in pending})
        if result.pending_batches:
            marks = ",".join("?" * len(result.pending_batches))
            conn.execute(
                f"UPDATE money_import_batches SET model_state = 'pending' WHERE id IN ({marks})",
                result.pending_batches,
            )
    if touched:
        result.booking = _sync(
            conn, touched, ledgers=ledgers, routes=routes, accounts=accounts,
            categories=categories,
        )
        logger.info(
            "money_intake_rebooked_unmapped booked=%d skipped=%d pending=%d",
            result.booked, sum(result.skipped.values()), len(result.pending),
        )
    return result


def requeue_for_classifier(conn: sqlite3.Connection) -> tuple[int, list[int]]:
    """Put the rows the classifier may still settle back to `pending`, and their batches.

    That is every row it failed on, and every uncategorized row whose
    category no firm rule or person settled (`wants_model`, unconfirmed, not
    skipped), whatever the classifier answered before: a category added
    since, a conversion among them, is something a second pass can use. Rows
    already pending or running, and rows of a batch being undone, are left
    alone.

    Returns the row count and the batch ids, for the caller to queue.
    """
    methods = ",".join("?" * len(MODEL_PASS_METHODS))
    with _write_txn(conn):
        candidates = conn.execute(
            "SELECT * FROM money_transactions"
            " WHERE model_state NOT IN ('pending', 'running')"
            " AND batch_id NOT IN (SELECT id FROM money_import_batches WHERE state = 'undoing')"
            " AND (model_state = 'failed' OR ("
            f"  class_method IN ({methods}) AND confirmed_at IS NULL AND skip = 0"
            "  AND EXISTS (SELECT 1 FROM json_each(review_flags_json)"
            "              WHERE value = 'uncategorized')))",
            MODEL_PASS_METHODS,
        ).fetchall()
        rows = [
            r for r in candidates
            if r["model_state"] == "failed"
            or wants_model(r["class_method"], firm_slots_of(r), row_splits(r))
        ]
        if not rows:
            return 0, []
        now = _now()
        conn.executemany(
            "UPDATE money_transactions SET model_state = 'pending', updated_at = ? WHERE id = ?",
            [(now, r["id"]) for r in rows],
        )
        batches = sorted({r["batch_id"] for r in rows})
        marks = ",".join("?" * len(batches))
        conn.execute(
            f"UPDATE money_import_batches SET model_state = 'pending' WHERE id IN ({marks})",
            batches,
        )
    return len(rows), batches


def _conversion_of(counts: Mapping[str, Any]) -> dict | None:
    """The converted statement a batch came from (`id`, `method`, `filename`,
    `sha256`, `layout_id`), or None for a file staged as it was."""
    conversion = counts.get("conversion")
    return dict(conversion) if isinstance(conversion, Mapping) else None


def batch_status(conn: sqlite3.Connection, batch_id: int) -> dict:
    """A batch row as the Import page reads it. Raises `BatchNotFound`."""
    batch = _load_batch(conn, batch_id, staged=False)
    counts = batch["counts"]
    staged = batch["state"] == "staged"
    return {
        "id": batch["id"],
        "source": batch["source"],
        "source_label": _SOURCE_LABELS.get(batch["source"], batch["source"]),
        "kind": batch["kind"],
        "filename": batch["filename"],
        "sha256": batch["sha256"],
        "state": batch["state"],
        "model_state": batch["model_state"],
        "created_at": batch["created_at"],
        "committed_at": batch["committed_at"],
        "expires_at": staged_expiry(batch["created_at"]) if staged else None,
        "counts": counts,
        "model": counts.get("model"),
        "conversion": _conversion_of(counts),
    }


def staged_expiry(created_at: str) -> str:
    """When `sweep_stale_batches` may first delete a batch staged at `created_at`.

    The sweep runs once a day, so a batch can outlive this; until it is gone
    it can still be committed.
    """
    created = datetime.strptime(created_at, _TIME_FORMAT)
    return (created + STAGED_BATCH_MAX_AGE).strftime(_TIME_FORMAT)


RECENT_BATCHES_MAX = 100


def recent_batches(conn: sqlite3.Connection, *, limit: int = 20) -> list[dict]:
    """The batches past staging, newest first, as `batch_status` gives each:
    file imports, Monarch syncs and backfill months alike."""
    limit = max(1, min(int(limit), RECENT_BATCHES_MAX))
    ids = [
        row[0] for row in conn.execute(
            "SELECT id FROM money_import_batches WHERE state != 'staged'"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    ]
    return [batch_status(conn, batch_id) for batch_id in ids]


def waiting_batches(conn: sqlite3.Connection) -> list[dict]:
    """The batches previewed and neither committed nor discarded, newest first."""
    ids = [
        row[0] for row in conn.execute(
            "SELECT id FROM money_import_batches WHERE state = 'staged'"
            " ORDER BY id DESC LIMIT ?",
            (RECENT_BATCHES_MAX,),
        )
    ]
    return [batch_status(conn, batch_id) for batch_id in ids]


# -----------------------------------------------------------------------------
# The stale-batch sweep
# -----------------------------------------------------------------------------


def sweep_stale_batches(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    max_age: timedelta = STAGED_BATCH_MAX_AGE,
) -> int:
    """Delete staged batches older than `max_age`, rows and all. Returns how many.

    An abandoned preview would otherwise keep a file's transactions in the
    database indefinitely.
    """
    cutoff = ((now or datetime.now(timezone.utc)) - max_age).strftime(_TIME_FORMAT)
    with _write_txn(conn):
        conn.execute(
            "DELETE FROM money_import_staged_rows WHERE batch_id IN ("
            " SELECT id FROM money_import_batches WHERE state = 'staged' AND created_at < ?)",
            (cutoff,),
        )
        cur = conn.execute(
            "DELETE FROM money_import_batches WHERE state = 'staged' AND created_at < ?",
            (cutoff,),
        )
        swept = cur.rowcount
    if swept:
        logger.info("money_intake_swept staged_batches=%d", swept)
    return swept
