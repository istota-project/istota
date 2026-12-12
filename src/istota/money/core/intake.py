"""The transaction store's intake: stage a file, preview it, commit it, book it.

One uploaded file is one batch. ``stage_file`` parses it into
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
- ``already_imported``: its ``(fingerprint, occurrence)`` is stored. Dropped.
- ``possible_duplicate``: near a stored row or a Monarch booking (see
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
    "unmapped", "not_imported", "before_start", "already_imported",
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
_SOURCE_LABELS = {"fidelity-fullview-csv": "Fidelity Full View"}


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
    waiting_duplicates: int = 0
    archived: dict[str, int] = field(default_factory=dict)
    missing: dict[str, int] = field(default_factory=dict)
    failed: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class CommitResult:
    batch_id: int
    inserted: int = 0
    already_imported: int = 0
    before_start: int = 0
    not_imported: int = 0
    possible_duplicates: int = 0
    uncategorized: int = 0
    by_method: dict[str, int] = field(default_factory=dict)
    parse_errors: int = 0
    booking: BookingResult = field(default_factory=BookingResult)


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


def _household_contra(account: dict | None, route: dict | None) -> str | None:
    if account is None or route is None:
        return None
    ledger = str(route["ledger"]).lower()
    contra = (account.get("ledgers") or {}).get(ledger) or route.get("default_contra")
    return contra or None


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
    contra: str | None,
) -> dict | None:
    """What a row may duplicate: ``{"kind": "import" | "monarch", "id": n}`` or None.

    Against the store: a row from the same source account with the same
    amount, dated within three days, under a different fingerprint (a
    description the source changed). Against Monarch: an active synced row
    booked to ``contra`` (the row's household contra account) for the same
    absolute amount within three days, the overlap while an account cuts over.
    The nearest date wins, then the lowest id.
    """
    window = (f"-{DUPLICATE_WINDOW_DAYS} days", f"+{DUPLICATE_WINDOW_DAYS} days")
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
    if not contra:
        return None
    absolute = float(abs(Decimal(str(amount))))
    row = conn.execute(
        "SELECT id FROM monarch_synced_transactions "
        "WHERE recategorized_at IS NULL AND contra_account = ? "
        "AND amount IS NOT NULL AND abs(abs(amount) - ?) < 0.005 "
        "AND txn_date IS NOT NULL "
        "AND date(txn_date) BETWEEN date(?, ?) AND date(?, ?) "
        "ORDER BY abs(julianday(date(txn_date)) - julianday(?)), id LIMIT 1",
        (contra, absolute, txn_date, window[0], txn_date, window[1], txn_date),
    ).fetchone()
    if row is not None:
        return {"kind": "monarch", "id": row[0]}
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


def _plan(
    conn: sqlite3.Connection,
    batch: dict,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
) -> list[_PlannedRow]:
    source = batch["source"]
    staged = _staged_rows(conn, batch["id"])
    fingerprints = [fingerprint(txn, source) for _, txn in staged]
    occurrences = number_occurrences(fingerprints)
    by_account = {a["source_account"]: a for a in accounts if a.get("source") == source}
    household = _household_route(routes, list(ledgers))
    scoped = rule_engine.rules_v2_in_scope(rules, source)
    origins = {compiled.id: compiled.rule.origin for compiled in scoped}

    plan: list[_PlannedRow] = []
    for (n, txn), fp, occurrence in zip(staged, fingerprints, occurrences):
        account = by_account.get(txn.account_name)
        row = _PlannedRow(n, txn, fp, occurrence, "new", account=account)
        txn_date = txn.date.isoformat()
        if account is None:
            row.state = "unmapped"
        elif not account.get("enabled", True):
            row.state = "not_imported"
        elif account.get("starts_on") and txn_date < account["starts_on"]:
            row.state = "before_start"
        elif conn.execute(
            "SELECT 1 FROM money_transactions WHERE fingerprint = ? AND occurrence = ?",
            (fp, occurrence),
        ).fetchone() is not None:
            row.state = "already_imported"
        else:
            row.duplicate_of = find_near_duplicate(
                conn, source=source, source_account=txn.account_name,
                txn_date=txn_date, amount=txn.amount, fingerprint=fp,
                contra=_household_contra(account, household),
            )
            if row.duplicate_of is not None:
                row.state = "possible_duplicate"
        if row.state in _STORED_STATES:
            row.cls = rule_engine.classify(txn, scoped)
            row.class_method = _class_method(row.cls, origins)
        plan.append(row)
    return plan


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


def _preview_ledgers(row: _PlannedRow, routes: Sequence[dict], ledgers: list) -> list[dict]:
    """The ledgers a planned row would book into once stored, each marked if held.

    A possible duplicate books nowhere until it is decided; its row's `state`
    says so, and this names where it would go.
    """
    cls = row.cls or rule_engine.Classification()
    # Before the model pass every tag is a rule's.
    rule_tags = {str(tag).lower() for tag in cls.tags}
    unconfirmed = {"confirmed_at": None, "class_method": row.class_method}
    return [
        {"ledger": route["ledger"], "held": _is_held(unconfirmed, route, rule_tags)}
        for route in target_ledgers(cls, routes, ledgers).routes
    ]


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
            "ledgers": _preview_ledgers(row, routes, ledgers),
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
        " src_category, src_subcategory, src_type, raw_json, fingerprint, occurrence,"
        " payee, category_id, notes, tags_json, rule_tags_json, skip, skip_ledgers_json,"
        " book_json, class_method, rule_ids_json, model_state, review_flags_json,"
        " created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            batch["id"], batch["source"], txn.account_name, txn.date.isoformat(),
            _amount_text(txn.amount), txn.description or txn.payee,
            txn.category, txn.subcategory, txn.txn_type,
            json.dumps(txn.raw or {}, ensure_ascii=False),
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
        )
        methods: Counter[str] = Counter()
        now = _now()
        for row in plan:
            if row.state == "before_start":
                result.before_start += 1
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

        counts = dict(batch["counts"])
        counts.update({
            "inserted": result.inserted,
            "already_imported": result.already_imported,
            "before_start": result.before_start,
            "not_imported": result.not_imported,
            "possible_duplicates": result.possible_duplicates,
            "uncategorized": result.uncategorized,
            "by_method": result.by_method,
        })
        pending = model_pass and any(
            methods.get(method) for method in MODEL_PASS_METHODS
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


# -----------------------------------------------------------------------------
# Booking: making the ledgers match a stored row's classification
# -----------------------------------------------------------------------------

BOOKING_STATES = ("booked", "held", "removed", "diverged")
# Review flags `sync_bookings` derives from the row's booking states.
_BOOKING_FLAGS = ("held", "diverged")
_ROWS_PER_QUERY = 500


class TransactionNotFound(LookupError):
    pass


class RuleNotFound(LookupError):
    pass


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
    return NormalizedTransaction(
        date=date.fromisoformat(row["txn_date"]),
        amount=Decimal(row["amount"]),
        payee=row["description"],
        category=row["src_category"],
        account_name=row["source_account"],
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
        or (category_label(category) if category is not None else "")
        or row["src_category"]
        or "Imported transaction"
    )
    text = format_beancount_transaction(
        txn_date=txn.date,
        payee=cls.payee or row["description"],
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
) -> None:
    conn.execute(
        "INSERT INTO money_bookings(transaction_id, ledger, entry_id, posting_account,"
        " contra_account, state, booked_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(transaction_id, ledger) DO UPDATE SET"
        " entry_id = excluded.entry_id, posting_account = excluded.posting_account,"
        " contra_account = excluded.contra_account, state = excluded.state,"
        " booked_at = excluded.booked_at, updated_at = excluded.updated_at",
        (txn_id, ledger, entry_id, posting, contra, state, booked_at, now),
    )


def _set_booking_state(
    conn: sqlite3.Connection, txn_id: int, ledger: str, state: str, now: str,
) -> None:
    conn.execute(
        "UPDATE money_bookings SET state = ?, updated_at = ? "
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
) -> None:
    statuses = outcome["entries"]
    adopted = outcome["adopted"]
    appended = set(outcome["appended"])
    for entry in plan.append:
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
        if statuses.get(entry_id) == "removed":
            result.removed += 1
            _set_booking_state(conn, txn_id, ledger, "removed", now)
        else:
            result.diverged += 1
            _set_booking_state(conn, txn_id, ledger, "diverged", now)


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
    existing = _fetch_bookings(conn, [r["id"] for r in rows])
    now = _now()
    plans: dict[str, _LedgerPlan] = {}
    # Booking changes no ledger write stands behind: held, and held let go.
    unwritten: list[tuple[int, str, str, dict | None]] = []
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
            if state == "diverged":
                continue
            if state != "booked" and _is_held(row, route, rule_tags):
                if state != "held":
                    unwritten.append((row["id"], ledger, "held", booking))
                    result.held += 1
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
            if booking["state"] == "held":
                unwritten.append((row["id"], ledger, "removed", booking))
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
            for txn_id, ledger, state, booking in unwritten:
                _upsert_booking(
                    conn, txn_id, ledger, state=state, entry_id=None,
                    posting=(booking or {}).get("posting_account"),
                    contra=(booking or {}).get("contra_account"),
                    booked_at=None, now=now,
                )

    # The ledger is written first and the booking rows after, so a crash in
    # between leaves an entry with no row, which the next pass adopts.
    for ledger, plan in plans.items():
        outcome = _write_ledger(ledger, plan, result)
        if outcome is None:
            continue
        with _write_txn(conn):
            _record_outcome(conn, ledger, plan, outcome, result, now)

    for ledger, count_ in result.missing.items():
        result.warnings.append(
            f"no ledger named {ledger}; {count_} booking(s) into it skipped"
        )
    if touched:
        with _write_txn(conn):
            _refresh_booking_flags(conn, touched, now)
    logger.info(
        "money_intake_synced rows=%d appended=%d replaced=%d removed=%d held=%d "
        "diverged=%d failed_ledgers=%d",
        len(rows), result.appended, result.replaced, result.removed, result.held,
        result.diverged, len(result.failed),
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
    has: append an entry where there is none (or it was removed), or hold it
    when only the model supplied the routing tag; rewrite a booked entry under
    its own id when its text changed; remove a booked entry from a ledger it
    no longer routes to, and let a held one go. An entry stamped `edited:` or
    gone from the ledger is left alone and its booking goes `diverged`, which
    no later pass undoes. A possible duplicate is not booked until decided.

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
    """Confirm rows as classified, which releases their held bookings, and book.

    The review flags are cleared, except a possible duplicate's, which has its
    own decision. The classification itself is not changed.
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
    sql = "SELECT * FROM money_transactions WHERE class_method != 'user'"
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


def undo_batch(conn: sqlite3.Connection, batch_id: int, *, ledgers: Iterable[Any]) -> UndoResult:
    """Take a batch back out of the ledgers and the store.

    A staged batch is deleted. For a committed one, every row whose entries
    can all be removed has them removed (`remove_entry`) and is deleted with
    its bookings. A row the user classified, or with an entry edited or
    deleted by hand, is kept and listed, so undo never discards a decision.
    The batch becomes `undone` unless a ledger refused its removals, in which
    case it stays `committed` for a retry.
    """
    batch = _load_batch(conn, batch_id, staged=False)
    if batch["state"] == "staged":
        with _write_txn(conn):
            conn.execute("DELETE FROM money_import_staged_rows WHERE batch_id = ?", (batch_id,))
            conn.execute("DELETE FROM money_import_batches WHERE id = ?", (batch_id,))
        logger.info("money_intake_discarded batch=%s", batch_id)
        return UndoResult(batch_id=batch_id, state="deleted")
    if batch["state"] != "committed":
        raise BatchStateError(f"import batch {batch_id} is {batch['state']}, not committed")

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
                if outcome["entries"].get(entry_id) == "removed":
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
        if not result.failed:
            conn.execute(
                "UPDATE money_import_batches SET state = 'undone' WHERE id = ?", (batch_id,),
            )
            result.state = "undone"
        _refresh_booking_flags(conn, kept, now)
    result.deleted = len(deletable)
    result.kept = [{"id": txn_id, "reason": kept[txn_id]} for txn_id in sorted(kept)]
    logger.info(
        "money_intake_undone batch=%s deleted=%d kept=%d failed_ledgers=%d",
        batch_id, result.deleted, len(result.kept), len(result.failed),
    )
    return result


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
