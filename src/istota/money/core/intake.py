"""The transaction store's intake: stage a file, preview it, commit it.

One uploaded file is one batch. ``stage_file`` parses it into
``money_import_staged_rows`` and writes nothing to the store. ``preview``
works out, against the store as it is now, what a commit would do with each
row. ``commit_batch`` does it: it works the same plan out again, under the
write lock, and stores the rows it would insert, each classified by the rules.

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
transaction. Nothing here writes a ledger; booking is ``sync_bookings``.

Nothing here logs a description, payee, amount or account string. Counts only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import rules as rule_engine
from .categories import Category, category_label
from .importers import IMPORT_SOURCES, detect_source
from .importers.base import NormalizedTransaction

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


def _insert_transaction(
    conn: sqlite3.Connection, batch: dict, row: _PlannedRow, now: str,
) -> bool:
    """Store one planned row. False when its (fingerprint, occurrence) is taken."""
    cls = row.cls or rule_engine.Classification()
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
        " payee, category_id, notes, tags_json, skip, skip_ledgers_json, book_json,"
        " class_method, rule_ids_json, review_flags_json, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            batch["id"], batch["source"], txn.account_name, txn.date.isoformat(),
            _amount_text(txn.amount), txn.description or txn.payee,
            txn.category, txn.subcategory, txn.txn_type,
            json.dumps(txn.raw or {}, ensure_ascii=False),
            row.fingerprint, row.occurrence,
            cls.payee, cls.category_id, cls.notes,
            json.dumps(list(cls.tags)), int(cls.skip),
            json.dumps(sorted(cls.skip_ledgers)), json.dumps(_book_dict(cls)),
            row.class_method, json.dumps(_rule_ids(cls)), json.dumps(flags),
            now, now,
        ),
    )
    return cur.rowcount > 0


def commit_batch(
    conn: sqlite3.Connection,
    batch_id: int,
    *,
    ledgers: Iterable[Any],
    routes: Sequence[dict],
    accounts: Sequence[dict],
    rules: Sequence[rule_engine.CompiledRuleV2],
    categories: Mapping[int, Category] | None = None,
) -> CommitResult:
    """Store and classify a staged batch's rows, in one transaction.

    Raises `UnmappedAccountsError` while any row's account is unmapped, and
    `BatchStateError` for a batch that is not staged. The staged rows are
    deleted once stored. Nothing is booked here.
    """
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
                if not _insert_transaction(conn, batch, row, now):
                    result.already_imported += 1
                    continue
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
        conn.execute(
            "UPDATE money_import_batches SET state = 'committed', committed_at = ?, "
            "counts_json = ? WHERE id = ?",
            (now, json.dumps(counts), batch_id),
        )
        conn.execute("DELETE FROM money_import_staged_rows WHERE batch_id = ?", (batch_id,))
    logger.info(
        "money_intake_committed batch=%s inserted=%d already=%d duplicates=%d",
        batch_id, result.inserted, result.already_imported, result.possible_duplicates,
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
