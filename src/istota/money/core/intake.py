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
  while any row is unmapped.
- ``not_imported``: its import account is disabled. Dropped.
- ``before_start``: dated before its import account's ``starts_on``. Dropped.
- ``after_end``: dated on or after its import account's ``ends_on``. Dropped.
- ``already_imported``: its ``(fingerprint, occurrence)`` is stored, or for a
  row carrying the source's own id (``source_id``), that id is. Dropped.
- ``possible_duplicate``: near a stored row of its own account or of another
  source's account on the same household account (see
  ``find_near_duplicate``). Stored with the ``possible_duplicate`` flag.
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
from dataclasses import asdict, dataclass, field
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
from .transactions import format_beancount_transaction, posting_accounts

logger = logging.getLogger(__name__)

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

_CENTS = Decimal("0.01")
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _parse_fidelity_fullview(path: Path):
    from .importers.fidelity_fullview import parse_fidelity_fullview_csv

    return parse_fidelity_fullview_csv(path)


# The sources this intake reads, and the name a message gives each. A parser
# returns an object with `rows`, `errors`, `renamed_by_fidelity` and `title`,
# and raises `ValueError` for a file it cannot read at all.
_PARSERS = {"fidelity-fullview-csv": _parse_fidelity_fullview}
_SOURCE_LABELS = {"fidelity-fullview-csv": "Fidelity Full View", "monarch-api": "Monarch"}
# The sources a stored row can come from, for callers loading their rules:
# the files above, and the API source `ingest_rows` takes.
INTAKE_SOURCES = ("fidelity-fullview-csv", "monarch-api")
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
    waiting_duplicates: int = 0
    archived: dict[str, int] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)
    failed: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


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
    # API rows on an account with no import account; a file commit refuses those.
    unmapped: int = 0
    by_method: dict[str, int] = field(default_factory=dict)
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
    """sha256 over source, source account, date, cents and the normalized description.

    The fields are hashed as a JSON list, so a separator inside one field
    cannot make two different rows collide.
    """
    description = txn.description or txn.payee
    key = [
        source,
        txn.account_name,
        txn.date.isoformat(),
        amount_cents(txn.amount),
        normalize_description(description),
    ]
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
    )


def _readable_sources() -> str:
    return ", ".join(sorted(_PARSERS))


def stage_file(
    conn: sqlite3.Connection,
    path: Path | str,
    *,
    source: str | None = None,
    filename: str | None = None,
) -> StagedBatch:
    """Parse a file into a staged batch. Writes nothing to the store.

    `source` is detected from the header when not given. A file no reader
    takes raises `StagingError` naming the sources tried; a parse error on
    some rows does not, and those rows are reported by line and column.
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
        parsed = _PARSERS[source](path)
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


def _class_method(cls: rule_engine.Classification, origins: Mapping[int, str]) -> str:
    """`rule` when any hit is from a rule not seeded, `seed` when all are, `none` when none."""
    rule_ids = {hit.rule_id for hit in cls.hits}
    if not rule_ids:
        return "none"
    if any(origins.get(rule_id) != "seed" for rule_id in rule_ids):
        return "rule"
    return "seed"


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


def _is_uncategorized(cls: rule_engine.Classification) -> bool:
    return not cls.skip and cls.category_id is None and ("", "posting") not in cls.book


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


def plan_rows(
    conn: sqlite3.Connection,
    source: str,
    rows: Sequence[NormalizedTransaction],
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
) -> list[_PlannedRow]:
    """What storing `rows` from `source` would do with each, against the store now.

    The one planner for a staged file and a fetch; `n` is the row's place
    from 1, the staged numbering. A file row's occurrence is its repeat count
    in the file. A row carrying the source's own id is matched on that id
    alone, and a new one takes the next occurrence free for its fingerprint,
    so two identical purchases under two ids both store, in one fetch or
    across two. Called inside the commit's write transaction, the plan is
    what the commit stores.
    """
    rows = list(rows)
    fingerprints = [fingerprint(txn, source) for txn in rows]
    file_occurrences = number_occurrences(fingerprints)
    by_account = {a["source_account"]: a for a in accounts if a.get("source") == source}
    household = household_ledger(routes, list(ledgers))
    scoped = rule_engine.rules_v2_in_scope(rules, source)
    origins = {compiled.id: compiled.rule.origin for compiled in scoped}
    seen_ids: set[str] = set()
    taken: dict[str, int] = {}

    plan: list[_PlannedRow] = []
    for n, (txn, fp, file_occurrence) in enumerate(zip(rows, fingerprints, file_occurrences), 1):
        source_id = txn.source_id or ""
        account = by_account.get(txn.account_name)
        row = _PlannedRow(n, txn, fp, 0 if source_id else file_occurrence, "new", account=account)
        txn_date = txn.date.isoformat()
        if account is None:
            row.state = "unmapped"
        elif not account.get("enabled", True):
            row.state = "not_imported"
        elif account.get("starts_on") and txn_date < account["starts_on"]:
            row.state = "before_start"
        elif account.get("ends_on") and txn_date >= account["ends_on"]:
            row.state = "after_end"
        elif source_id and (source_id in seen_ids or conn.execute(
            "SELECT 1 FROM money_transactions WHERE source = ? AND source_id = ?",
            (source, source_id),
        ).fetchone() is not None):
            row.state = "already_imported"
        elif not source_id and conn.execute(
            "SELECT 1 FROM money_transactions WHERE fingerprint = ? AND occurrence = ?",
            (fp, file_occurrence),
        ).fetchone() is not None:
            row.state = "already_imported"
        else:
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
            row.cls = rule_engine.classify(txn, scoped)
            row.class_method = _class_method(row.cls, origins)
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
) -> list[dict]:
    """The ledgers a planned row would book into once stored, each with the
    state it would take there (`book`, `held`, `excluded` or `legacy`) and why.

    A possible duplicate books nowhere until it is decided; its row's `state`
    says so, and this names where it would go.
    """
    cls = row.cls or rule_engine.Classification()
    # Before the model pass every tag is a rule's.
    rule_tags = {str(tag).lower() for tag in cls.tags}
    unstored = {
        "source": source, "source_id": row.txn.source_id or "",
        "txn_date": row.txn.date.isoformat(), "amount": _amount_text(row.txn.amount),
        "book_into_json": "[]", "confirmed_at": None, "class_method": row.class_method,
    }
    account = accounts.get((source, row.txn.account_name))
    out: list[dict] = []
    for route in target_ledgers(cls, routes, ledgers).routes:
        gate = _booking_gate(
            conn, unstored, cls, row.txn, route, account, categories, rule_tags,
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
            "source_account": row.txn.account_name,
            "src_category": row.txn.category,
            "src_subcategory": row.txn.subcategory,
            "src_type": row.txn.txn_type,
            "state": row.state,
            "duplicate_of": row.duplicate_of,
            "classification": _classification_view(row, categories),
            "ledgers": _preview_ledgers(
                conn, batch["source"], row, routes=routes, ledgers=ledgers,
                accounts=by_account, categories=categories or {},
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
    )


# -----------------------------------------------------------------------------
# Commit
# -----------------------------------------------------------------------------


# Rows the model pass may improve: no user rule classified them.
MODEL_PASS_METHODS = ("seed", "none")


def _insert_transaction(
    conn: sqlite3.Connection, batch: dict, row: _PlannedRow, now: str, *, model_pass: bool = False,
) -> int | None:
    """Store one planned row; its id, or None when its (fingerprint, occurrence) is taken."""
    cls = row.cls or rule_engine.Classification()
    model_state = "pending" if model_pass and row.class_method in MODEL_PASS_METHODS else ""
    txn = row.txn
    flags: list[str] = []
    if row.state == "possible_duplicate":
        flags.append("possible_duplicate")
    if _is_uncategorized(cls):
        flags.append("uncategorized")
    cur = conn.execute(
        "INSERT OR IGNORE INTO money_transactions("
        " batch_id, source, source_account, txn_date, amount, description,"
        " src_category, src_subcategory, src_type, raw_json,"
        " source_id, src_payee, src_notes, src_tags_json, fingerprint, occurrence,"
        " payee, category_id, notes, tags_json, rule_tags_json, skip, skip_ledgers_json,"
        " book_json, class_method, rule_ids_json, model_state, review_flags_json,"
        " created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,"
        " ?, ?, ?, ?, ?)",
        (
            batch["id"], batch["source"], txn.account_name, txn.date.isoformat(),
            _amount_text(txn.amount), txn.description or txn.payee,
            txn.category, txn.subcategory, txn.txn_type,
            json.dumps(txn.raw or {}, ensure_ascii=False),
            txn.source_id or "", txn.payee or "", txn.notes or "",
            json.dumps([str(tag) for tag in txn.tags or []], ensure_ascii=False),
            row.fingerprint, row.occurrence,
            cls.payee, cls.category_id, cls.notes,
            # At commit every tag came from a rule.
            json.dumps(list(cls.tags)), json.dumps(list(cls.tags)), int(cls.skip),
            json.dumps(sorted(cls.skip_ledgers)), json.dumps(_book_dict(cls)),
            row.class_method, json.dumps(_rule_ids(cls)), model_state, json.dumps(flags),
            now, now,
        ),
    )
    return cur.lastrowid if cur.rowcount > 0 else None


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
            inserted_ids.append(txn_id)
            result.inserted += 1
            methods[row.class_method] += 1
            if row.state == "possible_duplicate":
                result.possible_duplicates += 1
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
        pending = model_pass and any(
            result.by_method.get(method) for method in MODEL_PASS_METHODS
        )
        conn.execute(
            "UPDATE money_import_batches SET state = 'committed', committed_at = ?, "
            "counts_json = ?, model_state = ? WHERE id = ?",
            (now, json.dumps(counts), "pending" if pending else "", batch_id),
        )
        conn.execute("DELETE FROM money_import_staged_rows WHERE batch_id = ?", (batch_id,))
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
) -> CommitResult:
    """Store and classify rows an API source fetched, then book them.

    `commit_batch` without the staged file, for an unattended sync: it plans
    and stores in one write transaction and refuses nothing for a person to
    fix. A row on an account with no import account is counted in
    `unmapped` and not stored. The rows stored go into one committed batch
    of `kind` (`sync` or `backfill`), with no filename and a sha256 over
    their sorted source ids; a call that stores nothing makes no batch and
    answers with `batch_id` None. `model_pass` is as for `commit_batch`.
    """
    if source not in INTAKE_SOURCES or source in _PARSERS:
        raise ValueError(f"{source} is not a source the store fetches")
    if kind not in INGEST_KINDS:
        raise ValueError("kind must be one of: " + ", ".join(INGEST_KINDS))
    ledgers = list(ledgers)
    rows = list(rows)
    result = CommitResult(batch_id=None)
    inserted_ids: list[int] = []
    counts: dict = {}
    with _write_txn(conn):
        plan = plan_rows(
            conn, source, rows, ledgers=ledgers, routes=routes, accounts=accounts, rules=rules,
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
        if batch is not None and not inserted_ids:
            conn.execute("DELETE FROM money_import_batches WHERE id = ?", (batch["id"],))
            batch = None
        if batch is not None:
            result.batch_id = batch["id"]
            stored_ids = sorted(r[0] for r in conn.execute(
                "SELECT source_id FROM money_transactions WHERE batch_id = ?", (batch["id"],),
            ))
            counts = {"rows": len(plan), "unmapped": result.unmapped, **_result_counts(result)}
            pending = model_pass and any(
                result.by_method.get(method) for method in MODEL_PASS_METHODS
            )
            conn.execute(
                "UPDATE money_import_batches SET sha256 = ?, counts_json = ?, model_state = ?"
                " WHERE id = ?",
                (hashlib.sha256(json.dumps(stored_ids).encode("utf-8")).hexdigest(),
                 json.dumps(counts), "pending" if pending else "", batch["id"]),
            )
    logger.info(
        "money_intake_ingested source=%s kind=%s batch=%s rows=%d inserted=%d already=%d "
        "unmapped=%d duplicates=%d",
        source, kind, result.batch_id, len(rows), result.inserted, result.already_imported,
        result.unmapped, result.possible_duplicates,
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


# -----------------------------------------------------------------------------
# Booking: making the ledgers match a stored row's classification
# -----------------------------------------------------------------------------

# `legacy`: the entry is the legacy Monarch sync's, which nothing here writes,
# rewrites or removes. `excluded`: dated too long before the ledger's
# `books_from` to hold for review; booked only when released. Mirrored in
# `config_store._BOOKING_STATES`.
BOOKING_STATES = ("booked", "held", "removed", "diverged", "legacy", "excluded")
# Why a booking is held (the first three) or excluded (`before_books_from`).
HELD_REASONS = ("model_tag", "before_books_from", "possible_legacy_duplicate")
# The states no ledger write stands behind, which a pass may let go.
_UNWRITTEN_STATES = ("held", "excluded")
# Review flags `sync_bookings` derives from the row's booking states.
_BOOKING_FLAGS = ("held", "diverged")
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

    `routes` are the routes it books by, each ledger lowercased. `archived`
    and `missing` name the ledgers a route would have taken it into, left out
    because the ledger is archived or has no file.
    """

    routes: list[dict] = field(default_factory=list)
    archived: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def ledgers(self) -> list[str]:
        return [route["ledger"] for route in self.routes]


def _route_takes(route: Mapping, tags: set[str]) -> bool:
    takes = route.get("takes")
    if takes == "all":
        return True
    return takes == "tagged" and str(route.get("tag") or "").lower() in tags


def target_ledgers(
    cls: rule_engine.Classification, routes: Sequence[dict], ledgers: Iterable[Any],
) -> RouteTargets:
    """The ledgers a classification books into: none when skipped, else each
    route that takes everything or takes one of its tags, less its ledger skips.

    `routes` is `config_store.list_ledger_settings` (or `list_ledger_routes`);
    `effective_routes` decides which rows route and the first-ledger fallback.
    """
    out = RouteTargets()
    if cls.skip:
        return out
    ledgers = list(ledgers)
    tags = {str(tag).lower() for tag in cls.tags}
    skipped = {str(name).lower() for name in cls.skip_ledgers}
    names = set(_ledger_names(ledgers))
    for route in routes:
        ledger = str(route.get("ledger", "")).lower()
        if route.get("archived_at") and ledger not in skipped and _route_takes(route, tags):
            out.archived.append(ledger)
    for route in effective_routes(routes, ledgers):
        ledger = str(route.get("ledger", "")).lower()
        if ledger in skipped or not _route_takes(route, tags):
            continue
        if ledger not in names:
            out.missing.append(ledger)
            continue
        out.routes.append({**route, "ledger": ledger})
    return out


def _json_list(text: str | None) -> list:
    value = json.loads(text or "[]")
    return value if isinstance(value, list) else []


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
    )


def _row_txn(row: Mapping) -> NormalizedTransaction:
    """A stored row as the transaction its first classification saw, so a
    rule matching payee, notes or a tag matches it again on every rerun."""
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
    )


def _import_ref(row: Mapping) -> str:
    return f"{row['source']}:{row['id']}"


def _ledger_paths(ledgers: Iterable[Any]) -> dict[str, Path]:
    paths: dict[str, Path] = {}
    for entry in ledgers:
        if isinstance(entry, Mapping) and entry.get("name") and entry.get("path"):
            paths[str(entry["name"]).lower()] = Path(entry["path"])
    return paths


def _is_held(row: Mapping, route: Mapping, rule_tags: set[str]) -> bool:
    """A tagged booking whose routing tag no rule supplied and nobody confirmed.

    Only the model supplies a tag otherwise, and a model's tag must not reach
    the ledger behind the tax estimate on its own.
    """
    if route.get("takes") != "tagged" or not route.get("hold_model_routing", True):
        return False
    if row["confirmed_at"] or row["class_method"] == "user":
        return False
    return str(route.get("tag") or "").lower() not in rule_tags


@dataclass
class _Gate:
    """A booking a ledger does not take as an entry now, and why."""

    state: str
    reason: str = ""
    posting: str | None = None
    contra: str | None = None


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
    three days: the same purchase, already in the ledger by the old path."""
    window = (f"-{DUPLICATE_WINDOW_DAYS} days", f"+{DUPLICATE_WINDOW_DAYS} days")
    found = conn.execute(
        "SELECT 1 FROM monarch_synced_transactions "
        "WHERE profile = ? AND recategorized_at IS NULL AND contra_account = ? "
        "AND amount IS NOT NULL AND abs(abs(amount) - ?) < 0.005 "
        "AND txn_date IS NOT NULL "
        "AND date(txn_date) BETWEEN date(?, ?) AND date(?, ?) LIMIT 1",
        (profile, contra, float(abs(Decimal(str(row["amount"])))),
         row["txn_date"], window[0], row["txn_date"], window[1]),
    ).fetchone()
    return found is not None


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
) -> _Gate | None:
    """Why a row routed into this ledger is not booked there, or None to book it.

    In order: the legacy sync's own entry for this Monarch id (any date);
    released by the user (`book_into_json`), which books; dated before the
    ledger's `books_from`, held within the grace (the adopted profile's
    lookback plus the duplicate window) and excluded before it; a row with no
    Monarch id near a legacy entry; the model's routing tag. The first four
    do not read `class_method` or `confirmed_at`, so a reclassify or an
    accept releases none of them.
    """
    ledger = route["ledger"]
    profile = str(route.get("adopts_profile") or "")
    legacy = _legacy_booking(conn, row, profile)
    if legacy is not None:
        return _Gate("legacy", "", legacy[0], legacy[1])
    if ledger in {str(name).lower() for name in _json_list(row["book_into_json"])}:
        return None
    books_from = route.get("books_from")
    if books_from and row["txn_date"] < books_from:
        grace_start = date.fromisoformat(books_from) - timedelta(days=_grace_days(route))
        state = "held" if row["txn_date"] >= grace_start.isoformat() else "excluded"
        return _Gate(state, "before_books_from")
    if profile and not row["source_id"]:
        fallback = (
            ((account or {}).get("ledgers") or {}).get(ledger) or route.get("default_contra") or ""
        )
        _posting, contra = rule_engine.book_accounts(
            cls, txn, ledger=ledger, categories=categories, fallback_contra=fallback,
        )
        if contra and _near_legacy_entry(conn, row, profile, contra):
            return _Gate("held", "possible_legacy_duplicate")
    if _is_held(row, route, rule_tags):
        return _Gate("held", "model_tag")
    return None


@dataclass
class _Entry:
    txn_id: int
    ref: str
    entry_id: str
    text: str
    posting: str
    contra: str
    booked_at: str | None = None


@dataclass
class _LedgerPlan:
    path: Path
    append: list[_Entry] = field(default_factory=list)
    replace: dict[str, _Entry] = field(default_factory=dict)
    # entry id -> transaction id
    remove: dict[str, int] = field(default_factory=dict)


def _build_entry(
    row: Mapping,
    cls: rule_engine.Classification,
    txn: NormalizedTransaction,
    route: Mapping,
    account: Mapping | None,
    categories: Mapping[int, Category],
    entry_id: str,
) -> _Entry | None:
    """The entry text for one ledger, or None when it has no contra account."""
    ledger = route["ledger"]
    fallback = ((account or {}).get("ledgers") or {}).get(ledger) or route.get("default_contra") or ""
    posting, contra = rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=categories, fallback_contra=fallback,
    )
    if not contra:
        return None
    category = categories.get(cls.category_id) if cls.category_id is not None else None
    narration = (
        cls.notes
        or row["src_notes"]
        or (category_label(category) if category is not None else "")
        or row["src_category"]
        or "Imported transaction"
    )
    text = format_beancount_transaction(
        txn_date=txn.date,
        payee=cls.payee or row["src_payee"] or row["description"],
        narration=narration,
        posting_account=posting,
        contra_account=contra,
        amount=txn.amount,
        metadata={"id": entry_id, "import-ref": _import_ref(row)},
        tags=cls.tags,
    )
    return _Entry(row["id"], _import_ref(row), entry_id, text, posting, contra)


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
    reason: str = "",
) -> None:
    conn.execute(
        "INSERT INTO money_bookings(transaction_id, ledger, entry_id, posting_account,"
        " contra_account, state, booked_at, updated_at, reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(transaction_id, ledger) DO UPDATE SET"
        " entry_id = excluded.entry_id, posting_account = excluded.posting_account,"
        " contra_account = excluded.contra_account, state = excluded.state,"
        " booked_at = excluded.booked_at, updated_at = excluded.updated_at,"
        " reason = excluded.reason",
        (txn_id, ledger, entry_id, posting, contra, state, booked_at, now, reason),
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
    """Set the `held` and `diverged` review flags from each row's booking states."""
    for txn_id in txn_ids:
        found = conn.execute(
            "SELECT review_flags_json FROM money_transactions WHERE id = ?", (txn_id,),
        ).fetchone()
        if found is None:
            continue
        current = _json_list(found[0])
        states = {r[0] for r in conn.execute(
            "SELECT state FROM money_bookings WHERE transaction_id = ?", (txn_id,),
        )}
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
        )
    for entry_id, entry in plan.replace.items():
        if entry.txn_id in frozen:
            continue
        status = statuses.get(entry_id)
        if status in ("replaced", "unchanged"):
            if status == "replaced":
                result.replaced += 1
            else:
                result.unchanged += 1
            _upsert_booking(
                conn, entry.txn_id, ledger, state="booked", entry_id=entry_id,
                posting=entry.posting, contra=entry.contra,
                booked_at=entry.booked_at or now, now=now,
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
            _set_booking_state(conn, txn_id, ledger, "removed", now)
        else:
            result.diverged += 1
            _set_booking_state(conn, txn_id, ledger, "diverged", now)
    return strays


def _remove_strays(ledger: str, path: Path, strays: list[str], result: BookingResult) -> None:
    try:
        outcome = ledger_edit.apply_entry_changes(path, remove=strays)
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
    # (txn id, ledger, state, reason, posting, contra): held, legacy,
    # excluded, and held or excluded let go.
    unwritten: list[tuple[int, str, str, str, str | None, str | None]] = []
    touched: list[int] = []

    for row in rows:
        if "possible_duplicate" in _json_list(row["review_flags_json"]):
            result.waiting_duplicates += 1
            continue
        touched.append(row["id"])
        cls = _row_classification(row)
        txn = _row_txn(row)
        targets = target_ledgers(cls, routes, ledgers)
        for ledger in targets.archived:
            _count(result.archived, ledger)
        for ledger in targets.missing:
            _count(result.missing, ledger)
        rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
        account = by_account.get((row["source"], row["source_account"]))
        current = existing.get(row["id"], {})
        desired = {route["ledger"]: route for route in targets.routes}

        for ledger, route in desired.items():
            booking = current.get(ledger)
            state = booking["state"] if booking else None
            if state in ("diverged", "legacy"):
                continue
            # A booked entry stays booked: only a classification change or
            # the user's Leave out takes it out of a ledger.
            gate = None if state == "booked" else _booking_gate(
                conn, row, cls, txn, route, account, categories, rule_tags,
            )
            if gate is not None:
                if (state, booking["reason"] if booking else None) != (gate.state, gate.reason):
                    legacy = gate.state == "legacy"
                    unwritten.append((
                        row["id"], ledger, gate.state, gate.reason,
                        gate.posting if legacy else (booking or {}).get("posting_account"),
                        gate.contra if legacy else (booking or {}).get("contra_account"),
                    ))
                    if state != gate.state:
                        setattr(result, gate.state, getattr(result, gate.state) + 1)
                continue
            path = paths.get(ledger)
            if path is None:
                result.failed.setdefault(ledger, ["no ledger file for this ledger"])
                continue
            entry_id = booking["entry_id"] if state == "booked" else new_txn_id()
            entry = _build_entry(row, cls, txn, route, account, categories, entry_id)
            if entry is None:
                result.warnings.append(
                    f"{ledger}: transaction {row['id']} has no contra account; not booked"
                )
                continue
            plan = plans.setdefault(ledger, _LedgerPlan(path))
            if state == "booked":
                entry.booked_at = booking["booked_at"]
                plan.replace[entry_id] = entry
            else:
                plan.append.append(entry)

        passed_over = set(targets.archived) | set(targets.missing)
        for ledger, booking in current.items():
            if ledger in desired or ledger in passed_over:
                continue
            if booking["state"] in _UNWRITTEN_STATES:
                unwritten.append((
                    row["id"], ledger, "removed", "",
                    booking["posting_account"], booking["contra_account"],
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

    if unwritten:
        with _write_txn(conn):
            frozen = _frozen_rows(conn, [txn_id for txn_id, *_ in unwritten])
            for txn_id, ledger, state, reason, posting, contra in unwritten:
                if txn_id in frozen:
                    continue
                _upsert_booking(
                    conn, txn_id, ledger, state=state, entry_id=None,
                    posting=posting, contra=contra, booked_at=None, now=now, reason=reason,
                )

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
        "diverged=%d legacy=%d excluded=%d failed_ledgers=%d",
        len(rows), result.appended, result.replaced, result.removed, result.held,
        result.diverged, result.legacy, result.excluded, len(result.failed),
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
    """`sync_bookings` for several stored rows, with one checked write per ledger."""
    return _sync(
        conn, list(txn_ids), ledgers=ledgers, routes=routes, accounts=accounts,
        categories=categories,
    )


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
    own decision. The classification itself is not changed. A hold before a
    ledger's `books_from` or near a legacy entry stays; only `book_into`
    releases it.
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
            kept = [flag for flag in _json_list(found[0]) if flag == "possible_duplicate"]
            conn.execute(
                "UPDATE money_transactions SET confirmed_at = COALESCE(confirmed_at, ?),"
                " review_flags_json = ?, updated_at = ? WHERE id = ?",
                (now, json.dumps(kept), now, txn_id),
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
            _row_classification(rows[txn_id]), routes, ledgers,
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
                flag for flag in _json_list(row["review_flags_json"])
                if flag == "possible_duplicate"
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

RECLASSIFY_FIELDS = ("payee", "category_id", "tags", "notes", "skip", "skip_ledgers")
MAX_PAYEE_CHARS = 200
MAX_NOTES_CHARS = 500


def validate_changes(
    changes: Any,
    *,
    categories: Mapping[int, Category],
    known_tags: Container[str] | None = None,
) -> dict:
    """A reclassify request, normalized. Raises `ValueError` carrying `field`."""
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
    return clean


_RECLASSIFY_COLUMNS = {
    "payee": ("payee", lambda v: v),
    "category_id": ("category_id", lambda v: v),
    "notes": ("notes", lambda v: v),
    "tags": ("tags_json", json.dumps),
    "skip": ("skip", int),
    "skip_ledgers": ("skip_ledgers_json", json.dumps),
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
    """
    categories = categories or {}
    clean = validate_changes(changes, categories=categories, known_tags=known_tags)
    now = _now()
    with _write_txn(conn):
        found = conn.execute(
            "SELECT review_flags_json FROM money_transactions WHERE id = ?", (txn_id,),
        ).fetchone()
        if found is None:
            raise TransactionNotFound(f"no imported transaction {txn_id}")
        kept = [flag for flag in _json_list(found[0]) if flag == "possible_duplicate"]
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

APPLY_PREVIEW_LIMIT = 20
# Columns whose change alters an entry; the others are provenance.
_BOOKED_COLUMNS = (
    "payee", "category_id", "notes", "tags_json", "skip", "skip_ledgers_json", "book_json",
)


@dataclass
class ApplyRuleResult:
    rule_id: int
    dry_run: bool
    in_scope: int = 0
    changed: int = 0
    # The first APPLY_PREVIEW_LIMIT changes: before and after category, tags, payee.
    changes: list[dict] = field(default_factory=list)
    booking: BookingResult | None = None


def _rules_columns(row: Mapping, scoped: Sequence[rule_engine.CompiledRuleV2]) -> dict:
    """A stored row classified again by the rules, keeping what the model filled.

    A slot the model filled stays unless a rule other than a seed now fills
    it, as when the model first answered; a tag only the model supplied stays.
    """
    origins = {compiled.id: compiled.rule.origin for compiled in scoped}
    cls = rule_engine.classify(_row_txn(row), scoped)
    method = _class_method(cls, origins)
    rule_tags = sorted(cls.tags)
    tags = set(cls.tags)
    if row["class_method"] == "model" and not cls.skip:
        model = json.loads(row["model_json"] or "{}")
        filled = {hit.slot for hit in cls.hits if origins.get(hit.rule_id) != "seed"}
        kept = False
        if "payee" not in filled and row["payee"] is not None and row["payee"] == model.get("payee"):
            cls.payee = row["payee"]
            kept = True
        if (
            "category" not in filled
            and row["category_id"] is not None
            and row["category_id"] == model.get("category_id")
        ):
            cls.category_id = row["category_id"]
            # A posting a seed booked would win over the model's category.
            for hit in cls.hits:
                seeded = origins.get(hit.rule_id) == "seed"
                if seeded and hit.slot.startswith("book:") and hit.slot.endswith(":posting"):
                    ledger = hit.slot[len("book:"):-len(":posting")]
                    cls.book.pop((ledger, "posting"), None)
            kept = True
        model_tags = set(_json_list(row["tags_json"])) - set(_json_list(row["rule_tags_json"]))
        if model_tags:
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
        "class_method": method,
        "rule_ids_json": json.dumps(_rule_ids(cls)),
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
) -> ApplyRuleResult:
    """Run the rules again over the stored rows a rule covers, and rebook those that change.

    The scope is every stored row not classified by the user whose source the
    rule covers. Each is classified again by all of `rules`; a dry run reports
    the count and the first changes and writes nothing.
    """
    target = next((compiled for compiled in rules if compiled.id == rule_id), None)
    if target is None:
        raise RuleNotFound(f"no transaction rule {rule_id} among the rules given")
    categories = categories or {}
    sql = (
        "SELECT * FROM money_transactions WHERE class_method != 'user' AND batch_id NOT IN"
        " (SELECT id FROM money_import_batches WHERE state = 'undoing')"
    )
    params: tuple = ()
    if target.source:
        sql += " AND source = ?"
        params = (target.source,)
    rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    result = ApplyRuleResult(rule_id=rule_id, dry_run=dry_run, in_scope=len(rows))

    scoped_by_source: dict[str, list] = {}
    updates: list[tuple[int, dict]] = []
    changed_ids: list[int] = []
    for row in rows:
        scoped = scoped_by_source.get(row["source"])
        if scoped is None:
            scoped = rule_engine.rules_v2_in_scope(rules, row["source"])
            scoped_by_source[row["source"]] = scoped
        new = _rules_columns(row, scoped)
        if all(row[column] == value for column, value in new.items()):
            continue
        updates.append((row["id"], new))
        if any(row[column] != new[column] for column in _BOOKED_COLUMNS):
            changed_ids.append(row["id"])
            if len(result.changes) < APPLY_PREVIEW_LIMIT:
                result.changes.append({
                    "id": row["id"],
                    "date": row["txn_date"],
                    "description": row["description"],
                    "amount": row["amount"],
                    "before": _slots_view(row["category_id"], row["tags_json"], row["payee"], categories),
                    "after": _slots_view(new["category_id"], new["tags_json"], new["payee"], categories),
                })
    result.changed = len(changed_ids)
    if dry_run:
        return result

    now = _now()
    with _write_txn(conn):
        for txn_id, new in updates:
            sets = ", ".join(f"{column} = ?" for column in new)
            conn.execute(
                f"UPDATE money_transactions SET {sets}, updated_at = ? WHERE id = ?",
                (*new.values(), now, txn_id),
            )
    result.booking = _sync(
        conn, changed_ids, ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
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
            outcome = ledger_edit.apply_entry_changes(paths[ledger], remove=list(plan))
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
    "possible_duplicate", "held", "model_unsure", "uncategorized", "model", "diverged",
)
DUPLICATE_DECISIONS = ("book", "discard")
MAX_LIST_LIMIT = 500


class NotADuplicate(ValueError):
    """A duplicate decision for a row that is not held as a possible duplicate."""


def _booking_views(bookings: Mapping[str, dict]) -> list[dict]:
    return [
        {
            "ledger": ledger,
            "state": booking["state"],
            "entry_id": booking["entry_id"],
            "posting_account": booking["posting_account"],
            "contra_account": booking["contra_account"],
            "booked_at": booking["booked_at"],
            "reason": booking["reason"],
        }
        for ledger, booking in sorted(bookings.items())
    ]


def _duplicate_view(
    conn: sqlite3.Connection,
    row: Mapping,
    *,
    ledgers: Sequence[Any],
    routes: Sequence[dict],
    accounts: Mapping[tuple, dict],
) -> dict | None:
    """What a stored possible duplicate may duplicate, worked out as staging did."""
    account = accounts.get((row["source"], row["source_account"]))
    found = find_near_duplicate(
        conn, source=row["source"], source_account=row["source_account"],
        txn_date=row["txn_date"], amount=row["amount"], fingerprint=row["fingerprint"],
        source_id=row["source_id"],
        peers=_cross_source_peers(
            account, row["source"], list(accounts.values()), household_ledger(routes, ledgers),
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


def _row_view(
    conn: sqlite3.Connection,
    row: Mapping,
    bookings: Mapping[str, dict],
    *,
    categories: Mapping[int, Category],
    accounts: Mapping[tuple, dict],
    ledgers: Sequence[Any],
    routes: Sequence[dict],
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
        "account_label": (account or {}).get("label") or "",
        "date": row["txn_date"],
        "amount": row["amount"],
        "description": row["description"],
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
        "book_into": _json_list(row["book_into_json"]),
        "class_method": row["class_method"],
        "rule_ids": _json_list(row["rule_ids_json"]),
        "model_state": row["model_state"],
        "model": model or None,
        "review_flags": flags,
        "confirmed_at": row["confirmed_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "bookings": _booking_views(bookings),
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
    limit: int = 100,
    offset: int = 0,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    categories: Mapping[int, Category] | None,
) -> dict:
    """Stored rows, newest first: `{"total", "transactions"}`.

    `flag` is one of `REVIEW_FLAGS`, or `any` for rows carrying at least one.
    """
    if flag is not None and flag != "any" and flag not in REVIEW_FLAGS:
        raise with_field(ValueError(
            "flag must be one of: any, " + ", ".join(REVIEW_FLAGS)
        ), "flag")
    limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    offset = max(0, int(offset))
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
    return {
        "total": total,
        "transactions": [
            _row_view(
                conn, row, bookings.get(row["id"], {}), categories=categories or {},
                accounts=by_account, ledgers=ledgers, routes=routes,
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
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    bookings = _fetch_bookings(conn, [txn_id]).get(txn_id, {})
    return _row_view(
        conn, rows[0], bookings, categories=categories or {},
        accounts=_accounts_by_key(accounts), ledgers=list(ledgers), routes=routes,
    )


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
    """Book a possible duplicate as it stands, or discard it.

    Discard is the user's global skip: the row is kept, so the same row in a
    later export dedups against it rather than turning up again.
    """
    if decision not in DUPLICATE_DECISIONS:
        raise with_field(ValueError("decision must be book or discard"), "decision")
    now = _now()
    with _write_txn(conn):
        found = conn.execute(
            "SELECT review_flags_json FROM money_transactions WHERE id = ?", (txn_id,),
        ).fetchone()
        if found is None:
            raise TransactionNotFound(f"no imported transaction {txn_id}")
        flags = _json_list(found[0])
        if "possible_duplicate" not in flags:
            raise NotADuplicate(f"imported transaction {txn_id} is not a possible duplicate")
        flags = [flag for flag in flags if flag != "possible_duplicate"]
        if decision == "book":
            conn.execute(
                "UPDATE money_transactions SET review_flags_json = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps(flags), now, txn_id),
            )
        else:
            conn.execute(
                "UPDATE money_transactions SET skip = 1, class_method = 'user',"
                " confirmed_at = COALESCE(confirmed_at, ?), review_flags_json = '[]',"
                " model_state = CASE WHEN model_state = 'pending' THEN '' ELSE model_state END,"
                " updated_at = ? WHERE id = ?",
                (now, now, txn_id),
            )
    return _sync(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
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
    ledgers whose entry would be taken out.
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
    targets = target_ledgers(cls, routes, ledgers)
    current = _fetch_bookings(conn, [txn_id]).get(txn_id, {})
    account = _accounts_by_key(accounts).get((row["source"], row["source_account"]))
    category = categories.get(cls.category_id) if cls.category_id is not None else None
    rule_tags = {str(tag).lower() for tag in _json_list(row["rule_tags_json"])}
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


def _merge_booking(into: BookingResult, other: BookingResult) -> BookingResult:
    for name in ("appended", "replaced", "unchanged", "removed", "held", "adopted",
                 "diverged", "legacy", "excluded", "waiting_duplicates"):
        setattr(into, name, getattr(into, name) + getattr(other, name))
    for name in ("archived", "missing"):
        merged = getattr(into, name)
        for ledger, n in getattr(other, name).items():
            merged[ledger] = merged.get(ledger, 0) + n
    for ledger, errors in other.failed.items():
        into.failed.setdefault(ledger, []).extend(errors)
    into.warnings.extend(other.warnings)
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
                open_accounts=posting_accounts([entry.text]),
            )
        else:
            outcome = ledger_edit.apply_entry_changes(path, remove=[entry_id], force=[entry_id])
    except Exception as exc:  # noqa: BLE001 - reported per ledger
        result.failed[ledger] = [f"{type(exc).__name__}: {exc}"]
        return None
    if outcome["status"] != "ok":
        result.failed[ledger] = list(
            outcome.get("validation_errors") or [outcome.get("error", "")]
        )
        return None
    return outcome["entries"].get(entry_id, "missing")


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
    if (
        diverged
        and "possible_duplicate" not in _json_list(row["review_flags_json"])
        and not _frozen_rows(conn, [txn_id])
    ):
        cls = _row_classification(row)
        txn = _row_txn(row)
        desired = {r["ledger"]: r for r in target_ledgers(cls, routes, ledgers).routes}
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
                    booking["entry_id"] or new_txn_id(),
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
                        booked_at=None, now=now,
                    )
                else:
                    result.warnings.append(
                        f"{ledger}: more than one entry carries the id of transaction "
                        f"{txn_id}; left as it is"
                    )
    logger.info("money_intake_reset txn=%s diverged=%d", txn_id, len(diverged))
    return _merge_booking(result, _sync(
        conn, [txn_id], ledgers=ledgers, routes=routes, accounts=accounts, categories=categories,
    ))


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
    from istota.money.classifier import CONFIDENCE_FLOOR, ModelAnswer, _applied

    categories = categories or {}
    rows = _fetch_rows(conn, [txn_id])
    if not rows:
        raise TransactionNotFound(f"no imported transaction {txn_id}")
    row = dict(rows[0])
    scoped = rule_engine.rules_v2_in_scope(rules, row["source"])
    new = _rules_columns({**row, "class_method": "none"}, scoped)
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
            "book_json": new["book_json"],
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


def requeue_failed(conn: sqlite3.Connection) -> tuple[int, list[int]]:
    """Put the rows the classifier failed on back to `pending`, and their batches.

    Returns the row count and the batch ids, for the caller to queue.
    """
    with _write_txn(conn):
        failed = conn.execute(
            "SELECT id, batch_id FROM money_transactions WHERE model_state = 'failed'"
        ).fetchall()
        if not failed:
            return 0, []
        batches = sorted({r["batch_id"] for r in failed})
        conn.execute(
            "UPDATE money_transactions SET model_state = 'pending', updated_at = ? "
            "WHERE model_state = 'failed'",
            (_now(),),
        )
        marks = ",".join("?" * len(batches))
        conn.execute(
            f"UPDATE money_import_batches SET model_state = 'pending' WHERE id IN ({marks})",
            batches,
        )
    return len(failed), batches


def batch_status(conn: sqlite3.Connection, batch_id: int) -> dict:
    """A batch row as the Import page reads it. Raises `BatchNotFound`."""
    batch = _load_batch(conn, batch_id, staged=False)
    counts = batch["counts"]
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
        "counts": counts,
        "model": counts.get("model"),
    }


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
