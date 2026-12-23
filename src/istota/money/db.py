"""SQLite persistence for money: dedup tracking, schedule state, work and invoices.

Single-user per instance — no user_id parameter in public API. Work entries,
invoices and invoice lines are read and written through ``work.py``.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from istota.lib import sqlite_util

logger = logging.getLogger(__name__)


# The table's body, shared by `SCHEMA` and the rebuild in
# `_rebuild_single_id_unique`.
_MONARCH_SYNCED_BODY = """\
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    monarch_transaction_id TEXT NOT NULL,
    synced_at TEXT DEFAULT (datetime('now')),
    tags_json TEXT,
    amount REAL,
    merchant TEXT,
    posted_account TEXT,
    contra_account TEXT,
    txn_date TEXT,
    content_hash TEXT,
    recategorized_at TEXT,
    profile TEXT NOT NULL DEFAULT '',
    -- What the mapping consumed and which rules answered. Nullable, because
    -- a row synced before rule tracing has no honest value for any of them.
    src_category TEXT,
    src_account TEXT,
    src_source TEXT,
    rule_ids TEXT,
    -- The payee and statement text as the source sent them; `merchant` is
    -- the payee as booked, after any rename rule.
    src_payee TEXT,
    src_description TEXT,
    -- A v2 classification's output: the category and the tags it booked.
    category_id INTEGER,
    tags_out TEXT,
    UNIQUE(monarch_transaction_id, profile)
"""

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS monarch_synced_transactions (\n"
    + _MONARCH_SYNCED_BODY
    + """);

CREATE INDEX IF NOT EXISTS idx_monarch_synced_active ON monarch_synced_transactions(id)
    WHERE recategorized_at IS NULL;

CREATE TABLE IF NOT EXISTS csv_imported_transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    source_file TEXT,
    imported_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS invoice_schedule_state (
    client_key TEXT PRIMARY KEY,
    last_reminder_at TEXT,
    last_generation_at TEXT,
    last_empty_on TEXT          -- the last run that was due and found nothing to bill
);

CREATE TABLE IF NOT EXISTS invoice_overdue_notified (
    invoice_number TEXT PRIMARY KEY,
    notified_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS invoice_payment_matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ledger_txn_id TEXT NOT NULL UNIQUE,
    monarch_id TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '',
    txn_date TEXT NOT NULL,
    amount REAL NOT NULL,
    payee TEXT NOT NULL DEFAULT '',
    account TEXT NOT NULL DEFAULT '',
    ledger TEXT NOT NULL DEFAULT '',
    income_account TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    invoice_number TEXT,
    candidates TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_invoice_payment_matches_open
    ON invoice_payment_matches(status) WHERE status = 'review';

CREATE TABLE IF NOT EXISTS kv_store (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS work_entries (
    uid TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    client TEXT NOT NULL,
    service TEXT NOT NULL,
    qty REAL,
    amount REAL,
    discount REAL NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT '',
    entity TEXT NOT NULL DEFAULT '',
    separate INTEGER NOT NULL DEFAULT 0,
    extra TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_entries_date ON work_entries(date);

CREATE TABLE IF NOT EXISTS invoices (
    number TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    entity TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT '',
    issue_date TEXT NOT NULL,
    total REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open','paid','voided')),
    paid_date TEXT,
    voided_at TEXT,
    was_paid INTEGER NOT NULL DEFAULT 0,
    void_reason TEXT NOT NULL DEFAULT '',
    replaced_by TEXT NOT NULL DEFAULT '[]',
    pdf_path TEXT NOT NULL DEFAULT '',
    manual INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    -- {income account: amount} at issue, summing to total; payment posts this.
    income_lines TEXT NOT NULL DEFAULT '{}',
    -- The currency at issue. Empty only on a row issued before it was
    -- stored, which falls back to the entity currency as configured now.
    currency TEXT NOT NULL DEFAULT '',
    -- The tax snapshot frozen at issue (core/vat.build_tax_snapshot); '{}'
    -- for an entity without a jurisdiction. Never recomputed.
    tax_json TEXT NOT NULL DEFAULT '{}',
    -- The entity's number series this number belongs to and its place in
    -- it (core/number_series.py); '' and NULL on a legacy INV- number.
    series_key TEXT NOT NULL DEFAULT '',
    series_seq INTEGER,
    -- The income entry `invoice paid` booked, `{id, ledger, text, booked_on}`
    -- (money/invoice_payment.py); '{}' while none is remembered.
    payment_booking TEXT NOT NULL DEFAULT '{}'
);

-- An entry is invoiced while it has an active line. The partial unique index
-- makes billing one entry twice a constraint error rather than a code path.
CREATE TABLE IF NOT EXISTS invoice_lines (
    invoice_number TEXT NOT NULL REFERENCES invoices(number),
    entry_uid TEXT NOT NULL REFERENCES work_entries(uid),
    active INTEGER NOT NULL DEFAULT 1,
    -- The line as issued, JSON; NULL on an invoice issued before snapshots.
    line TEXT,
    PRIMARY KEY (invoice_number, entry_uid)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_invoice_lines_one_active
    ON invoice_lines(entry_uid) WHERE active = 1;

-- The transaction store (`core/intake.py`). One batch per uploaded file; a
-- staged batch holds its parsed rows apart from the store until commit.
CREATE TABLE IF NOT EXISTS money_import_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    filename      TEXT NOT NULL DEFAULT '',
    sha256        TEXT NOT NULL,
    state         TEXT NOT NULL,               -- staged | committed | undoing | undone
    model_state   TEXT NOT NULL DEFAULT '',    -- '' | pending | running | done | failed
    counts_json   TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    committed_at  TEXT,
    kind          TEXT NOT NULL DEFAULT 'file'  -- file | sync | backfill
);
CREATE TABLE IF NOT EXISTS money_import_staged_rows (
    batch_id  INTEGER NOT NULL REFERENCES money_import_batches(id) ON DELETE CASCADE,
    n         INTEGER NOT NULL,
    raw_json  TEXT NOT NULL,
    PRIMARY KEY (batch_id, n)
);
CREATE TABLE IF NOT EXISTS money_transactions (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id           INTEGER NOT NULL REFERENCES money_import_batches(id),
    source             TEXT NOT NULL,
    source_account     TEXT NOT NULL,
    txn_date           TEXT NOT NULL,
    amount             TEXT NOT NULL,          -- decimal string, two places
    description        TEXT NOT NULL,
    src_category       TEXT NOT NULL DEFAULT '',
    src_subcategory    TEXT NOT NULL DEFAULT '',
    src_type           TEXT NOT NULL DEFAULT '',
    raw_json           TEXT NOT NULL DEFAULT '{}',
    fingerprint        TEXT NOT NULL,
    occurrence         INTEGER NOT NULL,
    payee              TEXT,
    category_id        INTEGER,
    notes              TEXT,
    tags_json          TEXT NOT NULL DEFAULT '[]',
    -- The tags a rule supplied; a routing tag outside it is held for review.
    rule_tags_json     TEXT NOT NULL DEFAULT '[]',
    skip               INTEGER NOT NULL DEFAULT 0,
    skip_ledgers_json  TEXT NOT NULL DEFAULT '[]',
    book_json          TEXT NOT NULL DEFAULT '{}',
    class_method       TEXT NOT NULL DEFAULT 'none',
    rule_ids_json      TEXT NOT NULL DEFAULT '[]',
    -- The slots a firm (non-hint) rule filled, which the model leaves alone.
    -- NULL on a row stored before there were hints: `intake.firm_slots_of`.
    firm_slots_json    TEXT,
    model_state        TEXT NOT NULL DEFAULT '',
    model_json         TEXT NOT NULL DEFAULT '{}',
    review_flags_json  TEXT NOT NULL DEFAULT '[]',
    confirmed_at       TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    -- The source's own id (Monarch's transaction id); '' for a file row.
    source_id          TEXT NOT NULL DEFAULT '',
    -- What a rule can match that the columns above do not keep.
    src_payee          TEXT NOT NULL DEFAULT '',
    src_notes          TEXT NOT NULL DEFAULT '',
    src_tags_json      TEXT NOT NULL DEFAULT '[]',
    -- Ledgers the user released this row into past their `books_from`.
    book_into_json     TEXT NOT NULL DEFAULT '[]',
    -- What a review flag says beyond its name, keyed by flag (`intake.py`).
    review_detail_json TEXT NOT NULL DEFAULT '{}',
    -- The split's parts as classified (`core/splits.py`); '[]' is unsplit.
    splits_json        TEXT NOT NULL DEFAULT '[]',
    -- The ISO 4217 code the amount is in; both legs of its entries post in it.
    currency           TEXT NOT NULL DEFAULT 'USD',
    UNIQUE (fingerprint, occurrence)
);
CREATE INDEX IF NOT EXISTS idx_money_transactions_account_date
    ON money_transactions(source_account, txn_date);
CREATE INDEX IF NOT EXISTS idx_money_transactions_model
    ON money_transactions(model_state) WHERE model_state IN ('pending', 'failed');
CREATE TABLE IF NOT EXISTS money_bookings (
    transaction_id  INTEGER NOT NULL REFERENCES money_transactions(id) ON DELETE CASCADE,
    ledger          TEXT NOT NULL,            -- lowercased
    entry_id        TEXT,                     -- the entry's id: metadata; NULL while held
    posting_account TEXT,
    contra_account  TEXT,
    -- booked | held | removed | diverged | legacy | excluded
    state           TEXT NOT NULL,
    booked_at       TEXT,
    updated_at      TEXT NOT NULL,
    -- Why it is held or excluded: model_tag | before_books_from |
    -- possible_legacy_duplicate | currency_not_allowed
    reason          TEXT NOT NULL DEFAULT '',
    -- A split row's merged postings as written, signed as the posting lines
    -- are; NULL for an unsplit row. `posting_account` holds the largest.
    postings_json   TEXT,
    PRIMARY KEY (transaction_id, ledger)
);
CREATE INDEX IF NOT EXISTS idx_money_bookings_entry ON money_bookings(entry_id);

-- Statement conversion (`core/conversion/store.py`): a file being turned into
-- a standard CSV, before there is a batch to stage. A staged conversion goes
-- with its batch when a discard or the sweep deletes the batch.
CREATE TABLE IF NOT EXISTS money_import_conversions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    filename       TEXT NOT NULL DEFAULT '',
    sha256         TEXT NOT NULL,             -- of the uploaded file
    kind           TEXT NOT NULL,             -- ofx | pdf | delimited | xlsx
    state          TEXT NOT NULL,             -- pending | running | done | failed | staged
    method         TEXT NOT NULL DEFAULT '',  -- layout | model_layout | ofx | pdf
    source_blob    BLOB,                      -- the upload, until a run ends
    layout_id      INTEGER,                   -- the saved layout used, if any
    layout_json    TEXT,                      -- the layout applied (model_layout and layout)
    signature      TEXT NOT NULL DEFAULT '',  -- the header signature a layout is saved under
    label          TEXT NOT NULL DEFAULT '',
    csv_text       TEXT,                      -- the converted rows, standard CSV
    checks_json    TEXT NOT NULL DEFAULT '{}',
    error          TEXT NOT NULL DEFAULT '',
    batch_id       INTEGER REFERENCES money_import_batches(id) ON DELETE CASCADE,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS money_import_conversions_state ON money_import_conversions(state);
CREATE INDEX IF NOT EXISTS money_import_conversions_sha ON money_import_conversions(sha256);
CREATE TABLE IF NOT EXISTS money_import_layouts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signature      TEXT NOT NULL UNIQUE,
    label          TEXT NOT NULL DEFAULT '',
    layout_json    TEXT NOT NULL,
    -- An import account's `source_account` string, not a ledger account.
    account        TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    last_used_at   TEXT,
    use_count      INTEGER NOT NULL DEFAULT 0
);
-- Exchange rates as their source published them (`core/fx.py`): NBP as PLN
-- per one `base`, the ECB as `quote` per one euro. Never updated or deleted.
CREATE TABLE IF NOT EXISTS money_fx_rates (
    source     TEXT NOT NULL,
    base       TEXT NOT NULL,
    quote      TEXT NOT NULL,
    rate_date  TEXT NOT NULL,
    rate       TEXT NOT NULL,
    ref        TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (source, base, quote, rate_date)
);
-- The unbroken range of days `fx.sync_rates` has asked a source for, both ends
-- included. A rate stored for one invoice (`fx.rate_before`) is not in it.
CREATE TABLE IF NOT EXISTS money_fx_coverage (
    source      TEXT NOT NULL,
    base        TEXT NOT NULL,
    quote       TEXT NOT NULL,
    synced_from TEXT NOT NULL,
    synced_to   TEXT NOT NULL,
    PRIMARY KEY (source, base, quote)
);
"""
)


@contextmanager
def get_db(db_path: Path | str):
    """Context manager for database connections with row factory.

    journal_mode (WAL) is set once by ``init_db`` and persists in the SQLite
    file header — not re-issued here. 30s busy handler absorbs any residual
    contention instead of raising SQLITE_BUSY. Foreign keys are on for the
    invoice lines' references to invoices and work entries.
    """
    with sqlite_util.open_db(
        db_path, foreign_keys=True, commit=True, rollback_on_error=True,
    ) as conn:
        yield conn


def init_db(db_path: Path | str) -> None:
    """Create tables if they don't exist."""
    with get_db(db_path) as conn:
        # WAL: this DB now lives on LOCAL disk (Config.module_db_path, off the
        # rclone FUSE mount), so WAL's mmap'd -shm is safe — the SIGBUS that
        # forced DELETE (ISSUE-157) was a FUSE artifact. WAL restores
        # reader/writer concurrency. Issued unconditionally so a relocated
        # DELETE-mode DB converts on first touch; no-op once WAL.
        conn.execute("PRAGMA journal_mode=WAL")
        _drop_empty_legacy_work_entries(conn)
        conn.executescript(SCHEMA)
        _migrate_monarch_synced_columns(conn)
        sqlite_util.add_columns(
            conn, "invoice_payment_matches",
            {"ledger": "TEXT NOT NULL DEFAULT ''",
             "income_account": "TEXT NOT NULL DEFAULT ''"},
            commit=True,
        )
        sqlite_util.add_columns(
            conn, "invoices",
            {"income_lines": "TEXT NOT NULL DEFAULT '{}'",
             "currency": "TEXT NOT NULL DEFAULT ''",
             "tax_json": "TEXT NOT NULL DEFAULT '{}'",
             "series_key": "TEXT NOT NULL DEFAULT ''",
             "series_seq": "INTEGER",
             "payment_booking": "TEXT NOT NULL DEFAULT '{}'"},
            commit=True,
        )
        # After the columns, which an older table gains only above.
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_invoices_series "
            "ON invoices(series_key, series_seq) WHERE series_key != ''"
        )
        conn.commit()
        sqlite_util.add_columns(conn, "invoice_lines", {"line": "TEXT"}, commit=True)
        sqlite_util.add_columns(
            conn, "invoice_schedule_state", {"last_empty_on": "TEXT"}, commit=True,
        )
        _migrate_store_source_columns(conn)
        # Portfolio schema family (runtime import: portfolio pulls in the
        # importers package, which must not load at db-module import time).
        from istota.money import portfolio
        portfolio.ensure_schema(conn)


def legacy_work_entries_rows(conn: sqlite3.Connection) -> int | None:
    """Rows in a `work_entries` table from the pre-TOML schema, or None.

    That schema keyed entries by an integer id with an `invoice_number` column
    and no `uid`. ``CREATE TABLE IF NOT EXISTS`` leaves it standing, and every
    insert into the current table then fails on the missing column.
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(work_entries)")}
    if not columns or "uid" in columns:
        return None
    return conn.execute("SELECT COUNT(*) FROM work_entries").fetchone()[0]


def _drop_empty_legacy_work_entries(conn: sqlite3.Connection) -> None:
    """Replace an empty pre-TOML `work_entries` so SCHEMA can create the current one.

    A table with rows is left alone; the work log import refuses over it.
    Foreign keys go off first: `invoice_lines`, created over the old table by an
    earlier run of SCHEMA, names a `uid` it lacks, and the implicit delete in
    ``DROP TABLE`` would fail on that mismatch. The shape and count are read
    again under ``BEGIN IMMEDIATE`` so a concurrent ``init_db`` that already
    replaced the table is not dropped in turn.
    """
    if legacy_work_entries_rows(conn) != 0:
        return
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        if legacy_work_entries_rows(conn) == 0:
            conn.execute("DROP INDEX IF EXISTS idx_work_uninvoiced")
            conn.execute("DROP INDEX IF EXISTS idx_work_by_invoice")
            conn.execute("DROP TABLE work_entries")
            logger.info("money_db_dropped_empty_legacy_work_entries")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys=ON")


def _legacy_monarch_index(conn: sqlite3.Connection) -> bool:
    """Is `idx_monarch_synced_unique` present and still missing `profile`?

    `PRAGMA index_info` yields (seqno, cid, name) per indexed column and no rows
    at all for an index that does not exist, so the two cases this has to tell
    apart — never created, and created before `profile` — read differently.
    """
    columns = [row[2] for row in conn.execute(
        "PRAGMA index_info(idx_monarch_synced_unique)"
    )]
    return bool(columns) and "profile" not in columns


def _migrate_monarch_synced_columns(conn: sqlite3.Connection) -> None:
    """Bring older monarch_synced_transactions schemas up to current.

    Every column here goes through ``sqlite_util.add_columns`` rather than a
    bare check-then-ALTER. ``init_db`` runs on every money web request,
    scheduler cron and skill invocation, so the first post-upgrade moment is
    routinely several connections at once, and the loser of a check-then-ALTER
    race raises ``duplicate column name`` — a schema error, so the 30s busy
    handler does not help.

    ``profile`` keeps its own branch, because it is the one column here that is
    more than a column: the ``ALTER`` is followed by a ``DROP INDEX`` and a
    ``CREATE UNIQUE INDEX``. **That pair is gated on the index's own shape, not
    on who added the column**, and the difference is a repair path. DDL
    autocommits, so the ``ALTER`` and the index swap were never one step:
    anything that ends the process in between — a crash, a lock on the
    ``DROP`` — leaves ``profile`` present beside the old single-column index,
    every later run reads the column as already there, and cross-profile
    inserts fail on a stale unique constraint for good with nothing saying so.
    Asking the index instead makes that state converge on the next run. It also
    covers the loser of the race, which previously aborted ``init_db`` loudly
    and now returns quietly: the loser sees the same half-applied index the
    winner is about to replace, and both statements are idempotent.

    A fresh database has no ``idx_monarch_synced_unique`` at all — ``SCHEMA``
    declares the constraint inline, so SQLite builds an autoindex under its own
    name — which is why the gate asks whether the *named* index exists and does
    not carry ``profile``, rather than whether it carries it. Asking the second
    way would create an index on every fresh install that no install has today.
    """
    sqlite_util.add_columns(
        conn,
        "monarch_synced_transactions",
        {"profile": "TEXT NOT NULL DEFAULT ''"},
        commit=True,
    )
    if _legacy_monarch_index(conn):
        conn.execute("DROP INDEX IF EXISTS idx_monarch_synced_unique")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_monarch_synced_unique "
            "ON monarch_synced_transactions(monarch_transaction_id, profile)"
        )
        conn.commit()

    # `contra_account`, then what the mapping consumed and which rules answered.
    # All nullable and populated going forward only: a row written before these
    # reads as "synced before rule tracing" rather than being guessed at.
    sqlite_util.add_columns(
        conn,
        "monarch_synced_transactions",
        {
            "contra_account": "TEXT",
            "src_category": "TEXT",
            "src_account": "TEXT",
            "src_source": "TEXT",
            "rule_ids": "TEXT",
            "category_id": "INTEGER",
            "tags_out": "TEXT",
            "src_payee": "TEXT",
            "src_description": "TEXT",
        },
        commit=True,
    )
    _rebuild_single_id_unique(conn)


def _single_id_unique(conn: sqlite3.Connection) -> bool:
    """Does a unique index cover `monarch_transaction_id` alone?"""
    for index in conn.execute("PRAGMA index_list(monarch_synced_transactions)").fetchall():
        if not index[2]:
            continue
        columns = [r[2] for r in conn.execute(f'PRAGMA index_info("{index[1]}")')]
        if columns == ["monarch_transaction_id"]:
            return True
    return False


def _rebuild_single_id_unique(conn: sqlite3.Connection) -> None:
    """Rebuild a table created with `UNIQUE(monarch_transaction_id)` inline.

    SQLite cannot drop the autoindex behind an inline constraint, so the index
    swap leaves it in place and a second profile's row for the same Monarch
    transaction still fails. The rebuild copies every row with its id, keeps
    the AUTOINCREMENT sequence, and runs in one write transaction that
    re-checks the shape, so concurrent `init_db` calls converge.
    """
    if not _single_id_unique(conn):
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _single_id_unique(conn):
            conn.rollback()
            return
        old_columns = [
            r[1] for r in conn.execute("PRAGMA table_info(monarch_synced_transactions)")
        ]
        seq = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'monarch_synced_transactions'"
        ).fetchone()
        conn.execute(
            "CREATE TABLE monarch_synced_transactions_rebuild (\n"
            + _MONARCH_SYNCED_BODY + ")"
        )
        new_columns = {
            r[1] for r in conn.execute("PRAGMA table_info(monarch_synced_transactions_rebuild)")
        }
        shared = ", ".join(f'"{c}"' for c in old_columns if c in new_columns)
        conn.execute(
            f"INSERT INTO monarch_synced_transactions_rebuild ({shared})"
            f" SELECT {shared} FROM monarch_synced_transactions"
        )
        conn.execute("DROP TABLE monarch_synced_transactions")
        conn.execute(
            "ALTER TABLE monarch_synced_transactions_rebuild"
            " RENAME TO monarch_synced_transactions"
        )
        if seq is not None:
            conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?)"
                " WHERE name = 'monarch_synced_transactions'",
                (seq[0],),
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_monarch_synced_active"
            " ON monarch_synced_transactions(id) WHERE recategorized_at IS NULL"
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    logger.info("money: rebuilt monarch_synced_transactions for per-profile rows")


# =============================================================================
# Monarch sync tracking
# =============================================================================


@dataclass
class MonarchSyncedTransaction:
    """A previously synced Monarch transaction for reconciliation."""
    id: int
    monarch_transaction_id: str
    tags_json: str | None
    amount: float | None
    merchant: str | None
    posted_account: str | None
    txn_date: str | None
    contra_account: str | None = None


_STORE_PAYEE_BACKFILL = (
    "FROM money_transactions WHERE src_payee = '' AND description != ''"
    " AND source != 'monarch-api'"
)


def _migrate_store_source_columns(conn: sqlite3.Connection) -> None:
    """The store's columns for API rows, on a store made before them.

    A file row's source payee is its description, so the backfill copies it
    over; a Monarch row's is the merchant, which only the sync knows. The
    backfill reads before it writes, so a store already filled takes no write
    lock on the every-request path. The unique index needs `source_id`, so it
    is created here rather than in `SCHEMA`.
    """
    sqlite_util.add_columns(
        conn, "money_transactions",
        {"source_id": "TEXT NOT NULL DEFAULT ''",
         "src_payee": "TEXT NOT NULL DEFAULT ''",
         "src_notes": "TEXT NOT NULL DEFAULT ''",
         "src_tags_json": "TEXT NOT NULL DEFAULT '[]'"},
        commit=True,
    )
    sqlite_util.add_columns(
        conn, "money_import_batches", {"kind": "TEXT NOT NULL DEFAULT 'file'"}, commit=True,
    )
    sqlite_util.add_columns(
        conn, "money_transactions",
        {"book_into_json": "TEXT NOT NULL DEFAULT '[]'",
         "review_detail_json": "TEXT NOT NULL DEFAULT '{}'"},
        commit=True,
    )
    sqlite_util.add_columns(
        conn, "money_bookings", {"reason": "TEXT NOT NULL DEFAULT ''"}, commit=True,
    )
    sqlite_util.add_columns(
        conn, "money_transactions", {"firm_slots_json": "TEXT"}, commit=True,
    )
    sqlite_util.add_columns(
        conn, "money_transactions", {"splits_json": "TEXT NOT NULL DEFAULT '[]'"}, commit=True,
    )
    sqlite_util.add_columns(conn, "money_bookings", {"postings_json": "TEXT"}, commit=True)
    sqlite_util.add_columns(
        conn, "money_transactions", {"currency": "TEXT NOT NULL DEFAULT 'USD'"}, commit=True,
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_money_transactions_source_id"
        " ON money_transactions(source, source_id) WHERE source_id != ''"
    )
    if conn.execute(f"SELECT EXISTS (SELECT 1 {_STORE_PAYEE_BACKFILL})").fetchone()[0]:
        conn.execute(f"UPDATE money_transactions SET src_payee = description WHERE id IN"
                     f" (SELECT id {_STORE_PAYEE_BACKFILL})")
    conn.commit()


def is_monarch_transaction_synced(
    conn: sqlite3.Connection,
    monarch_transaction_id: str,
    profile: str | None = None,
) -> bool:
    """Check if a Monarch transaction has already been synced.

    When profile is given, checks only that profile. When None, checks any profile.
    """
    if profile is not None:
        cursor = conn.execute(
            "SELECT 1 FROM monarch_synced_transactions "
            "WHERE monarch_transaction_id = ? AND profile = ?",
            (monarch_transaction_id, profile),
        )
    else:
        cursor = conn.execute(
            "SELECT 1 FROM monarch_synced_transactions WHERE monarch_transaction_id = ?",
            (monarch_transaction_id,),
        )
    return cursor.fetchone() is not None


def track_monarch_transactions_batch(
    conn: sqlite3.Connection,
    transactions: list[dict],
    profile: str = "",
) -> int:
    """Record multiple Monarch transactions as synced with metadata."""
    count = 0
    for txn in transactions:
        cursor = conn.execute(
            """
            INSERT INTO monarch_synced_transactions (
                monarch_transaction_id, tags_json, amount, merchant,
                posted_account, contra_account, txn_date, content_hash, profile,
                src_category, src_account, src_source, rule_ids,
                category_id, tags_out, src_payee, src_description
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (monarch_transaction_id, profile) DO UPDATE SET
                tags_json = excluded.tags_json,
                amount = excluded.amount,
                merchant = excluded.merchant,
                posted_account = excluded.posted_account,
                contra_account = excluded.contra_account,
                txn_date = excluded.txn_date,
                content_hash = excluded.content_hash,
                src_category = excluded.src_category,
                src_account = excluded.src_account,
                src_source = excluded.src_source,
                rule_ids = excluded.rule_ids,
                category_id = excluded.category_id,
                tags_out = excluded.tags_out,
                src_payee = excluded.src_payee,
                src_description = excluded.src_description
            """,
            (
                txn["id"],
                txn.get("tags_json"),
                txn.get("amount"),
                txn.get("merchant"),
                txn.get("posted_account"),
                txn.get("contra_account"),
                txn.get("txn_date"),
                txn.get("content_hash"),
                profile,
                txn.get("src_category"),
                txn.get("src_account"),
                txn.get("src_source"),
                txn.get("rule_ids"),
                txn.get("category_id"),
                txn.get("tags_out"),
                txn.get("src_payee"),
                txn.get("src_description"),
            ),
        )
        count += cursor.rowcount
    return count


# The two source values a rule can be written against that a synced row
# records. A caller names a *field*, never a column: `field` reaches this
# from an HTTP query string, and interpolating it into the SQL is the whole
# injection surface.
_COVERAGE_COLUMNS = {"category": "src_category", "account": "src_account"}
COVERAGE_FIELDS = tuple(_COVERAGE_COLUMNS)


def _profile_scope(profile: str | None) -> tuple[str, tuple[str, ...]]:
    """The optional ``profile`` predicate, as a SQL fragment and its params.

    Returns nothing for ``None`` — every profile — and an equality for any
    string, ``''`` included. Shared by the two coverage readers so the one
    that reports a count and the one that reports the values it excludes
    can never be looking at different sets of rows.

    The returned fragment is a **literal** and the caller's value travels as
    a bound parameter, never in the string. Both callers concatenate it into
    a query that already f-strings a column name, so a future edit that
    interpolated ``profile`` here would put a caller-supplied value into SQL
    text — the one thing this signature exists to keep out.
    """
    if profile is None:
        return "", ()
    return "AND profile = ?", (profile,)


def get_source_value_coverage(
    conn: sqlite3.Connection,
    *,
    field: str,
    limit: int = 500,
    profile: str | None = None,
) -> list[dict]:
    """Distinct source values seen in synced rows, and what they posted to.

    The coverage card's whole input: which categories (or accounts) an import
    actually carried, how often, when last, and the account the rules sent the
    most recent one to — so a row resolving to ``Expenses:Uncategorized:`` can
    be flagged without re-running a sync.

    ``posted_account`` is the *last* row's by ``txn_date``, not a set. A value
    mapping to two accounts across a rule edit would need a second query to
    say so, and the card's question is what happens now. That it is the last
    row's rests on a SQLite guarantee rather than on standard SQL: a bare
    column in an aggregate query with exactly one ``min()``/``max()`` takes
    its value from the row that matched the aggregate. Adding a second
    aggregate, or moving to another engine, silently makes it an arbitrary
    group member — which is why the query below carries the same note.
    ``category_id`` is that same row's v2 category, None when the row was not
    booked through one.

    Recategorized rows are excluded: they were reversed out of the ledger, so
    counting them would overstate a category the user has already dealt with.
    Rows with no value in the *queried* column are excluded too. For
    ``field='category'`` those are the ones
    :func:`get_untraced_synced_count` reports; for ``field='account'`` the
    exclusion is real but that count does not describe it, since a row can
    carry a category and no account.

    ``profile`` scopes the read to one profile's rows. A profile is bound to
    one ledger, so an unscoped read on a multi-profile deployment mixes
    ledgers: a category mapped on one and not on the other appears once,
    carrying whichever ledger's ``posted_account`` was written last, which
    reads as a coverage gap the rules for that ledger do not have. ``None``
    is every profile — the right answer for the single-profile shape, and
    the back-compatible one — while ``''`` is a scope of its own, selecting
    the rows a profile-less sync wrote. The two are not interchangeable, and
    ``routes._resolve_profile_query`` folds them together for the *config*
    accessors, where ``None`` means the global scope. That is the wrong
    translation here and must not be reused.
    """
    column = _COVERAGE_COLUMNS.get(field)
    if column is None:
        raise ValueError(
            f"unknown coverage field {field!r}: expected one of "
            f"{', '.join(sorted(_COVERAGE_COLUMNS))}",
        )
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer") from None
    limit = max(1, min(limit, 5000))

    scope, params = _profile_scope(profile)
    rows = conn.execute(
        # `posted_account` and `category_id` are bare under GROUP BY: SQLite
        # takes them from the row matching the single MAX(), which is the
        # contract the docstring states. A second aggregate here breaks that
        # silently; a second bare column does not.
        f"""
        SELECT {column} AS value,
               COUNT(*) AS count,
               MAX(txn_date) AS last_seen,
               posted_account,
               category_id
        FROM monarch_synced_transactions
        WHERE recategorized_at IS NULL
          AND {column} IS NOT NULL AND {column} != ''
          {scope}
        GROUP BY {column}
        ORDER BY count DESC, value ASC
        LIMIT ?
        """,
        (*params, limit),
    ).fetchall()
    return [
        {
            "value": r["value"],
            "count": r["count"],
            "last_seen": r["last_seen"],
            "posted_account": r["posted_account"],
            "category_id": r["category_id"],
        }
        for r in rows
    ]


def get_untraced_synced_count(
    conn: sqlite3.Connection,
    *,
    profile: str | None = None,
) -> int:
    """Active synced rows carrying no source category.

    Every row synced before rule tracing, and every row an import wrote with
    no category at all. Reported as one number rather than folded into the
    value list, because there is no value to report: the source category was
    never stored, and reading it back out of ``posted_account`` is lossy —
    ``account_component`` deletes punctuation, so "Food & Drink" and "Food
    Drink" both slug to ``FoodDrink``.

    ``profile`` scopes it exactly as :func:`get_source_value_coverage` does,
    and the two are meant to be called with the same value: this count is
    what the card renders beside that list to account for the rows missing
    from it, so a count over a wider set than the list would be a number
    naming rows the reader is not being shown.
    """
    scope, params = _profile_scope(profile)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM monarch_synced_transactions "
        "WHERE recategorized_at IS NULL "
        "AND (src_category IS NULL OR src_category = '') "
        f"{scope}",
        params,
    ).fetchone()
    return row["n"] if row else 0


def get_recent_source_rows(
    conn: sqlite3.Connection, *, limit: int | None = 500, exclude_stored: bool = False,
) -> list:
    """Recent synced rows rebuilt as `NormalizedTransaction`s, newest first.

    The rule editor's preview runs an unsaved rule over these, so only what
    a row stores can be matched: notes, subcategory and type were never kept.
    `payee` and `description` are the source's values (`src_payee`,
    `src_description`), never the booked payee in `merchant`, because rule
    conditions see source values only; a row synced before those columns
    falls back to `merchant`. `raw` carries the
    `posted_account` and `source` the preview's examples show.

    Rows with neither a source category nor a source account are left out, as
    the coverage card leaves out untraced rows, and so are recategorized rows
    and any row whose date or amount does not read back.

    `limit=None` reads every row, for the category conversion's check, which
    has to see the whole history rather than the preview's sample; `raw`
    also carries the row's `profile` for it.

    `exclude_stored` leaves out a row whose Monarch id the transaction store
    holds, so the rule preview, which reads both, counts it once.
    """
    from datetime import date

    from istota.money.core.importers.base import NormalizedTransaction

    if limit is None:
        limit = -1
    else:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ValueError("limit must be an integer") from None
        limit = max(1, min(limit, 5000))

    # SQLite reads a negative LIMIT as no limit.
    rows = conn.execute(
        """
        SELECT monarch_transaction_id, tags_json, amount, merchant,
               posted_account, txn_date, src_category, src_account, src_source,
               src_payee, src_description, profile
        FROM monarch_synced_transactions m
        WHERE recategorized_at IS NULL
          AND (src_category IS NOT NULL OR src_account IS NOT NULL)
          AND (? = 0 OR NOT EXISTS (
                SELECT 1 FROM money_transactions t
                 WHERE t.source = 'monarch-api'
                   AND t.source_id = m.monarch_transaction_id))
        ORDER BY txn_date DESC, id DESC
        LIMIT ?
        """,
        (int(exclude_stored), limit),
    ).fetchall()
    out = []
    for row in rows:
        try:
            txn_date = date.fromisoformat(row["txn_date"] or "")
        except ValueError:
            continue
        amount = row["amount"]
        if not isinstance(amount, (int, float)):
            continue
        try:
            tags = json.loads(row["tags_json"] or "[]")
        except ValueError:
            tags = []
        if not isinstance(tags, list):
            tags = []
        payee = row["src_payee"] or row["merchant"] or ""
        description = row["src_description"] or payee
        out.append(NormalizedTransaction(
            date=txn_date,
            amount=amount,
            payee=payee,
            category=row["src_category"] or "",
            account_name=row["src_account"] or "",
            tags=[tag for tag in tags if isinstance(tag, str)],
            source_id=row["monarch_transaction_id"],
            raw={
                "posted_account": row["posted_account"],
                "source": row["src_source"] or "",
                "profile": row["profile"] or "",
            },
            description=description,
        ))
    return out


def get_recent_imported_rows(conn: sqlite3.Connection, *, limit: int | None = 500) -> list:
    """Recent rows from the transaction store, as `get_recent_source_rows` gives
    Monarch's: source values only, newest first. `limit=None` reads every row.

    `raw` carries the `source` and a `posted_account`, the posting account of
    the row's booking in the first ledger it is booked into (by name), or None
    while it is booked nowhere. Payee, notes and tags are the source's
    (`src_payee`, `src_notes`, `src_tags_json`), so a tag rule previews on a
    Monarch row as it classifies one.
    """
    from datetime import date
    from decimal import Decimal

    from istota.money.core.importers.base import NormalizedTransaction

    if limit is None:
        limit = -1
    else:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ValueError("limit must be an integer") from None
        limit = max(1, min(limit, 5000))
    # SQLite reads a negative LIMIT as no limit.
    rows = conn.execute(
        """
        SELECT t.source, t.source_id, t.source_account, t.txn_date, t.amount,
               t.description, t.src_category, t.src_subcategory, t.src_type,
               t.src_payee, t.src_notes, t.src_tags_json,
               (SELECT b.posting_account FROM money_bookings b
                 WHERE b.transaction_id = t.id AND b.state = 'booked'
                 ORDER BY b.ledger LIMIT 1) AS posted_account
        FROM money_transactions t
        ORDER BY t.txn_date DESC, t.id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    out = []
    for row in rows:
        try:
            txn_date = date.fromisoformat(row["txn_date"])
            amount = float(Decimal(row["amount"]))
        except (ValueError, ArithmeticError):
            continue
        try:
            tags = json.loads(row["src_tags_json"] or "[]")
        except ValueError:
            tags = []
        if not isinstance(tags, list):
            tags = []
        out.append(NormalizedTransaction(
            date=txn_date,
            amount=amount,
            payee=row["src_payee"] or row["description"],
            category=row["src_category"],
            account_name=row["source_account"],
            notes=row["src_notes"],
            tags=[tag for tag in tags if isinstance(tag, str)],
            source_id=row["source_id"],
            raw={
                "posted_account": row["posted_account"], "source": row["source"],
                "stored": True,
            },
            description=row["description"],
            subcategory=row["src_subcategory"],
            txn_type=row["src_type"],
        ))
    return out


def get_active_monarch_synced_transactions(
    conn: sqlite3.Connection,
    profile: str | None = None,
) -> list[MonarchSyncedTransaction]:
    """Get all synced transactions that haven't been recategorized.

    When profile is given, returns only that profile's transactions.
    """
    if profile is not None:
        cursor = conn.execute(
            """
            SELECT id, monarch_transaction_id, tags_json, amount, merchant,
                   posted_account, contra_account, txn_date
            FROM monarch_synced_transactions
            WHERE recategorized_at IS NULL AND profile = ?
            """,
            (profile,),
        )
    else:
        cursor = conn.execute(
            """
            SELECT id, monarch_transaction_id, tags_json, amount, merchant,
                   posted_account, contra_account, txn_date
            FROM monarch_synced_transactions
            WHERE recategorized_at IS NULL
            """
        )
    return [
        MonarchSyncedTransaction(
            id=row["id"],
            monarch_transaction_id=row["monarch_transaction_id"],
            tags_json=row["tags_json"],
            amount=row["amount"],
            merchant=row["merchant"],
            posted_account=row["posted_account"],
            txn_date=row["txn_date"],
            contra_account=row["contra_account"],
        )
        for row in cursor.fetchall()
    ]


def mark_monarch_transaction_recategorized(
    conn: sqlite3.Connection,
    monarch_transaction_id: str,
    *,
    profile: str,
) -> bool:
    """Mark ``profile``'s row for a synced transaction as recategorized.

    One Monarch transaction can have a row per profile, booked into different
    ledgers; the business tag leaving it reverses only the profile that
    included it (ISSUE-1282).
    """
    cursor = conn.execute(
        """
        UPDATE monarch_synced_transactions
        SET recategorized_at = datetime('now')
        WHERE monarch_transaction_id = ? AND profile = ? AND recategorized_at IS NULL
        """,
        (monarch_transaction_id, profile),
    )
    return cursor.rowcount > 0


def count_recategorized_by_profile(conn: sqlite3.Connection) -> dict[str, int]:
    """How many synced rows each profile has recategorized, by profile name."""
    rows = conn.execute(
        "SELECT profile, COUNT(*) AS n FROM monarch_synced_transactions "
        "WHERE recategorized_at IS NOT NULL GROUP BY profile",
    ).fetchall()
    return {row["profile"]: row["n"] for row in rows}


def update_monarch_transaction_posted_account(
    conn: sqlite3.Connection,
    monarch_transaction_id: str,
    new_posted_account: str,
    *,
    profile: str,
) -> bool:
    """Update ``profile``'s posted_account for a synced transaction after a
    category change; each profile's row holds its own ledger's account."""
    cursor = conn.execute(
        """
        UPDATE monarch_synced_transactions
        SET posted_account = ?
        WHERE monarch_transaction_id = ? AND profile = ? AND recategorized_at IS NULL
        """,
        (new_posted_account, monarch_transaction_id, profile),
    )
    return cursor.rowcount > 0


# =============================================================================
# Content hash dedup (cross-source)
# =============================================================================


def is_content_hash_synced(
    conn: sqlite3.Connection,
    content_hash: str,
) -> bool:
    """Check if a content hash exists in any transaction tracking table."""
    cursor = conn.execute(
        """
        SELECT 1 FROM monarch_synced_transactions WHERE content_hash = ?
        UNION
        SELECT 1 FROM csv_imported_transactions WHERE content_hash = ?
        LIMIT 1
        """,
        (content_hash, content_hash),
    )
    return cursor.fetchone() is not None


def monarch_synced_ids_by_content_hash(
    conn: sqlite3.Connection,
    content_hash: str,
    profile: str,
) -> list[str]:
    """The Monarch ids of ``profile``'s synced transactions carrying ``content_hash``.

    Recategorized rows are included: their original entry is still in the ledger.
    """
    rows = conn.execute(
        "SELECT monarch_transaction_id FROM monarch_synced_transactions "
        "WHERE content_hash = ? AND profile = ?",
        (content_hash, profile),
    ).fetchall()
    return [row[0] for row in rows]


def is_csv_content_hash_imported(
    conn: sqlite3.Connection,
    content_hash: str,
) -> bool:
    """Whether a file import booked a transaction with ``content_hash``."""
    row = conn.execute(
        "SELECT 1 FROM csv_imported_transactions WHERE content_hash = ? LIMIT 1",
        (content_hash,),
    ).fetchone()
    return row is not None


# =============================================================================
# CSV import tracking
# =============================================================================


def track_csv_transactions_batch(
    conn: sqlite3.Connection,
    hashes: list[str],
    source_file: str | None = None,
) -> int:
    """Record multiple CSV transactions as imported. Returns count inserted."""
    count = 0
    for content_hash in hashes:
        cursor = conn.execute(
            """
            INSERT INTO csv_imported_transactions (content_hash, source_file)
            VALUES (?, ?)
            ON CONFLICT (content_hash) DO NOTHING
            """,
            (content_hash, source_file),
        )
        count += cursor.rowcount
    return count


# =============================================================================
# Invoice schedule state
# =============================================================================


@dataclass
class InvoiceScheduleState:
    """State for scheduled invoice generation/reminders."""
    client_key: str
    last_reminder_at: str | None
    last_generation_at: str | None
    last_empty_on: str | None = None


def get_invoice_schedule_state(
    conn: sqlite3.Connection,
    client_key: str,
) -> InvoiceScheduleState | None:
    cursor = conn.execute(
        "SELECT client_key, last_reminder_at, last_generation_at, last_empty_on "
        "FROM invoice_schedule_state WHERE client_key = ?",
        (client_key,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return InvoiceScheduleState(
        client_key=row["client_key"],
        last_reminder_at=row["last_reminder_at"],
        last_generation_at=row["last_generation_at"],
        last_empty_on=row["last_empty_on"],
    )


def set_invoice_schedule_reminder(conn: sqlite3.Connection, client_key: str) -> None:
    conn.execute(
        """
        INSERT INTO invoice_schedule_state (client_key, last_reminder_at)
        VALUES (?, datetime('now', 'localtime'))
        ON CONFLICT (client_key) DO UPDATE SET last_reminder_at = datetime('now', 'localtime')
        """,
        (client_key,),
    )


def set_invoice_schedule_generation(conn: sqlite3.Connection, client_key: str) -> None:
    conn.execute(
        """
        INSERT INTO invoice_schedule_state (client_key, last_generation_at)
        VALUES (?, datetime('now', 'localtime'))
        ON CONFLICT (client_key) DO UPDATE SET last_generation_at = datetime('now', 'localtime')
        """,
        (client_key,),
    )


def set_invoice_schedule_empty(conn: sqlite3.Connection, client_key: str, day: date) -> None:
    """Record that the scheduled run of ``day`` found nothing to bill for this client."""
    conn.execute(
        """
        INSERT INTO invoice_schedule_state (client_key, last_empty_on) VALUES (?, ?)
        ON CONFLICT (client_key) DO UPDATE SET last_empty_on = excluded.last_empty_on
        """,
        (client_key, day.isoformat()),
    )


# =============================================================================
# Invoice overdue tracking
# =============================================================================


def get_notified_overdue_invoices(conn: sqlite3.Connection) -> set[str]:
    cursor = conn.execute("SELECT invoice_number FROM invoice_overdue_notified")
    return {row["invoice_number"] for row in cursor.fetchall()}


def mark_invoice_overdue_notified(conn: sqlite3.Connection, invoice_number: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO invoice_overdue_notified (invoice_number) VALUES (?)",
        (invoice_number,),
    )


def clear_overdue_notification(conn: sqlite3.Connection, invoice_number: str) -> None:
    conn.execute(
        "DELETE FROM invoice_overdue_notified WHERE invoice_number = ?",
        (invoice_number,),
    )


# =============================================================================
# Key-value store
# =============================================================================


def kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    """Get a value from the key-value store, or None if not found."""
    cursor = conn.execute("SELECT value FROM kv_store WHERE key = ?", (key,))
    row = cursor.fetchone()
    return row["value"] if row else None


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Set a value in the key-value store (upsert)."""
    conn.execute(
        "INSERT INTO kv_store (key, value, updated_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
        (key, value),
    )


def clear_invoice_state(conn: sqlite3.Connection, invoice_number: str) -> dict:
    """Remove all DB state related to an invoice.

    Clears invoice_overdue_notified rows for the invoice. Returns a dict
    summarizing what was deleted.
    """
    cursor = conn.execute(
        "DELETE FROM invoice_overdue_notified WHERE invoice_number = ?",
        (invoice_number,),
    )
    overdue_cleared = cursor.rowcount
    return {"overdue_notifications_cleared": overdue_cleared}


def record_payment_match(
    conn, *, ledger_txn_id, txn_date, amount, status, monarch_id="", profile="",
    payee="", account="", invoice_number=None, candidates=(), reason="",
    decided_by="", ledger="", income_account="",
) -> bool:
    if not ledger_txn_id:
        raise ValueError("A payment match requires a ledger transaction id")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO invoice_payment_matches "
        "(ledger_txn_id, monarch_id, profile, txn_date, amount, payee, account, "
        "status, invoice_number, candidates, reason, decided_by, ledger, income_account, decided_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "CASE WHEN ? = 'settled' THEN datetime('now') END)",
        (ledger_txn_id, monarch_id, profile, txn_date, amount, payee, account,
         status, invoice_number, json.dumps(list(candidates)), reason, decided_by,
         ledger, income_account, status),
    )
    return cursor.rowcount == 1


def list_payment_matches(conn, *, status=None, invoice_number=None) -> list[dict]:
    filters, params = [], []
    if status is not None:
        filters.append("status = ?")
        params.append(status)
    if invoice_number is not None:
        filters.append("invoice_number = ?")
        params.append(invoice_number)
    query = "SELECT * FROM invoice_payment_matches"
    if filters:
        query += " WHERE " + " AND ".join(filters)
    rows = []
    for stored in conn.execute(query + " ORDER BY id", params):
        row = dict(stored)
        row["candidates"] = json.loads(row["candidates"])
        rows.append(row)
    return rows


def claim_review(conn, ledger_txn_id, invoice_number) -> bool:
    """Reserve a review's invoice before a work-file write can outlive rollback."""
    return conn.execute(
        "UPDATE invoice_payment_matches SET invoice_number = ? "
        "WHERE ledger_txn_id = ? AND status = 'review' AND invoice_number IS NULL",
        (invoice_number, ledger_txn_id),
    ).rowcount == 1


def claim_for_link(
    conn, *, ledger_txn_id, invoice_number, txn_date, amount, payee="", account="",
    ledger="", income_account="", monarch_id="",
) -> bool:
    """Reserve a credit for a manual link as a review choosing ``invoice_number``.

    A credit with no row gets one; a dismissed or reverted one, or a review
    not yet bound to another invoice, is reopened for this invoice. A settled
    credit, or a review already choosing another invoice, is refused. The
    settle then goes through :func:`settle_review`.
    """
    return conn.execute(
        "INSERT INTO invoice_payment_matches "
        "(ledger_txn_id, monarch_id, txn_date, amount, payee, account, ledger, "
        "income_account, status, invoice_number, candidates, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'review', ?, ?, 'linked by hand') "
        "ON CONFLICT(ledger_txn_id) DO UPDATE SET status = 'review', "
        "invoice_number = excluded.invoice_number, candidates = excluded.candidates, "
        "reason = 'linked by hand; was ' || invoice_payment_matches.status "
        "|| coalesce(' for ' || invoice_payment_matches.invoice_number, ''), "
        "txn_date = excluded.txn_date, amount = excluded.amount, "
        "account = excluded.account, ledger = excluded.ledger, "
        "income_account = excluded.income_account, decided_by = '', decided_at = NULL "
        "WHERE invoice_payment_matches.status IN ('dismissed', 'reverted') "
        "OR (invoice_payment_matches.status = 'review' AND "
        "(invoice_payment_matches.invoice_number IS NULL "
        "OR invoice_payment_matches.invoice_number = excluded.invoice_number))",
        (ledger_txn_id, monarch_id, txn_date, amount, payee, account, ledger,
         income_account, invoice_number, json.dumps([invoice_number])),
    ).rowcount == 1


def release_link_claim(conn, ledger_txn_id, invoice_number, prior) -> None:
    """Undo :func:`claim_for_link` after a link that stamped nothing.

    ``prior`` is the row as it was before the claim, or None when there was
    none. Only a claim still bound to ``invoice_number`` is touched.
    """
    if prior is None:
        conn.execute(
            "DELETE FROM invoice_payment_matches "
            "WHERE ledger_txn_id = ? AND status = 'review' AND invoice_number = ?",
            (ledger_txn_id, invoice_number),
        )
        return
    conn.execute(
        "UPDATE invoice_payment_matches SET status = ?, invoice_number = ?, candidates = ?, "
        "reason = ?, decided_by = ?, decided_at = ? "
        "WHERE ledger_txn_id = ? AND status = 'review' AND invoice_number = ?",
        (prior["status"], prior["invoice_number"], json.dumps(list(prior["candidates"])),
         prior["reason"], prior["decided_by"], prior["decided_at"],
         ledger_txn_id, invoice_number),
    )


def settle_review(conn, ledger_txn_id, invoice_number) -> bool:
    row = conn.execute(
        "SELECT candidates FROM invoice_payment_matches "
        "WHERE ledger_txn_id = ? AND status = 'review'", (ledger_txn_id,),
    ).fetchone()
    if row is None or invoice_number not in json.loads(row["candidates"]):
        return False
    return conn.execute(
        "UPDATE invoice_payment_matches SET status = 'settled', invoice_number = ?, "
        "decided_by = 'user', decided_at = datetime('now') "
        "WHERE ledger_txn_id = ? AND status = 'review' "
        "AND (invoice_number IS NULL OR invoice_number = ?)",
        (invoice_number, ledger_txn_id, invoice_number),
    ).rowcount == 1


def dismiss_review(conn, ledger_txn_id) -> bool:
    return conn.execute(
        "UPDATE invoice_payment_matches SET status = 'dismissed', "
        "decided_by = 'user', decided_at = datetime('now') "
        "WHERE ledger_txn_id = ? AND status = 'review'", (ledger_txn_id,),
    ).rowcount == 1


def revert_settled(conn, invoice_number) -> int:
    return conn.execute(
        "UPDATE invoice_payment_matches SET status = 'reverted', "
        "decided_by = 'user', decided_at = datetime('now') "
        "WHERE invoice_number = ? AND status = 'settled'", (invoice_number,),
    ).rowcount
