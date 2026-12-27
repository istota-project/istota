"""DB-backed config store for the money module.

Single home for per-user money configuration: invoicing, tax, monarch.
Lives in the per-user ``money.db`` alongside the existing transaction-tracking
schema. Mirrors the role :mod:`istota.feeds.db` plays for feeds.

The TOML files (``invoicing.toml`` / ``tax.toml`` / ``monarch.toml``) remain
the human-editable seed and the import/export wire format, but they are no
longer the runtime source of truth. The ``parse_*_config`` helpers in
``core/`` stay as thin wrappers over the dict-based ``*_from_toml_dict``
functions here so any escape-hatch caller (the standalone ``money`` CLI
invoked outside istota) keeps working.

Round-trip identity guarantee:

    toml_dict → from_dict() → save → load → to_dict() == toml_dict

modulo defaults the dataclass fills in for missing keys; export does not
write keys that match the dataclass default unless they were present in the
input.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

from istota.lib import sqlite_util
from istota.lib.timestamps import iso_now
from istota.money.core import categories as category_model
from istota.money.core import rules as rule_engine
from istota.money.core import number_series, vat
from istota.money.core.importers.base import read_currency
from istota.money.core.models import (
    ClientConfig,
    CompanyConfig,
    EarnerInputs,
    InvoicingConfig,
    MonarchConfig,
    MonarchCredentials,
    MonarchProfile,
    MonarchSyncSettings,
    MonarchTagFilters,
    ServiceConfig,
    TaxConfig,
)

logger = logging.getLogger(__name__)


# =============================================================================
# Schema
# =============================================================================


SCHEMA = """\
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS invoicing_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS invoicing_companies (
    key                  TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    address              TEXT,
    email                TEXT,
    payment_instructions TEXT,
    logo                 TEXT,
    ar_account           TEXT,
    bank_account         TEXT,
    currency             TEXT,
    payment_detection_enabled INTEGER NOT NULL DEFAULT 0,
    payment_detection_ledger TEXT NOT NULL DEFAULT '',
    payment_detection_income_account TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS invoicing_clients (
    key                 TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    address             TEXT,
    email               TEXT,
    terms               TEXT,
    ar_account          TEXT,
    entity              TEXT,
    schedule            TEXT NOT NULL DEFAULT 'on-demand',
    schedule_day        INTEGER NOT NULL DEFAULT 1,
    reminder_days       INTEGER NOT NULL DEFAULT 3,
    notifications       TEXT,
    days_until_overdue  INTEGER NOT NULL DEFAULT 0,
    ledger_posting      INTEGER NOT NULL DEFAULT 1,
    bundles_json        TEXT NOT NULL DEFAULT '[]',
    separate_json       TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS invoicing_services (
    key            TEXT PRIMARY KEY,
    display_name   TEXT NOT NULL,
    rate           REAL NOT NULL,
    type           TEXT NOT NULL DEFAULT 'hours',
    income_account TEXT
);

CREATE TABLE IF NOT EXISTS tax_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS tax_account_patterns (
    kind    TEXT NOT NULL,
    pattern TEXT NOT NULL,
    PRIMARY KEY(kind, pattern)
);

-- Payroll scalars are genuinely federal, year-keyed and status-agnostic, so
-- they stay here. The four bracket/deduction columns are legacy: they are read
-- once by `migrate_tax_schedules` and never again. Dropping them would be a
-- data migration for no gain.
CREATE TABLE IF NOT EXISTS tax_year_rates (
    tax_year                       INTEGER PRIMARY KEY,
    ss_wage_base                   REAL,
    ss_rate                        REAL,
    medicare_rate                  REAL,
    se_taxable_fraction            REAL,
    federal_standard_deduction     REAL,
    ca_standard_deduction          REAL,
    federal_brackets_json          TEXT,
    ca_brackets_json               TEXT
);

-- Brackets and deductions with the dimensions they actually have. The legacy
-- columns above are keyed on the year alone, so a stored bracket override was
-- filing-status-agnostic while the shipped values it overrode are keyed
-- (year, filing_status) — an override entered while filing jointly silently
-- continued to apply after switching to single.
CREATE TABLE IF NOT EXISTS tax_schedules (
    tax_year           INTEGER NOT NULL,
    jurisdiction       TEXT NOT NULL,   -- 'federal' or a two-letter state code
    filing_status      TEXT NOT NULL,   -- 'single' | 'mfj' | 'mfs' | 'hoh'
    brackets_json      TEXT,
    standard_deduction REAL,
    PRIMARY KEY (tax_year, jurisdiction, filing_status)
);

CREATE TABLE IF NOT EXISTS monarch_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS monarch_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name                  TEXT NOT NULL UNIQUE,
    ledger                TEXT NOT NULL,
    lookback_days         INTEGER,
    default_account       TEXT,
    recategorize_account  TEXT
);

-- Include tags only, once the v1 rule tables are dropped (ISSUE-1280): an
-- exclude tag is a `skip` rule, and an include list is a gate over the whole
-- set that no single rule can express. `kind` stays for the rows a database
-- still waiting on its v2 migration holds.
CREATE TABLE IF NOT EXISTS monarch_tag_filters (
    profile_id INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    tag        TEXT NOT NULL,
    PRIMARY KEY(profile_id, kind, tag),
    FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
);

-- Ledger-neutral classifications. `account` is where a category books in any
-- ledger without a row in category_ledger_accounts. See core/categories.py.
CREATE TABLE IF NOT EXISTS money_categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL,
    group_name  TEXT NOT NULL DEFAULT '',
    kind        TEXT NOT NULL,
    account     TEXT NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    origin      TEXT NOT NULL DEFAULT 'user',
    sort        INTEGER NOT NULL DEFAULT 0,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_money_categories_name
    ON money_categories(lower(group_name), lower(name));

CREATE TABLE IF NOT EXISTS category_ledger_accounts (
    category_id INTEGER NOT NULL REFERENCES money_categories(id) ON DELETE CASCADE,
    ledger      TEXT NOT NULL,          -- stored lowercased
    account     TEXT NOT NULL,
    PRIMARY KEY (category_id, ledger)
);

CREATE TABLE IF NOT EXISTS money_tags (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,   -- lowercased
    color       TEXT NOT NULL DEFAULT 'neutral',
    description TEXT NOT NULL DEFAULT '',
    archived    INTEGER NOT NULL DEFAULT 0,
    origin      TEXT NOT NULL DEFAULT 'user',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

-- Rules v2: conditions and actions as JSON, no ledger scope. AUTOINCREMENT
-- because migrated rows keep their v1 ids and the sequence is carried over:
-- `monarch_synced_transactions.rule_ids` names rules by id, so an id must
-- never be handed out twice.
CREATE TABLE IF NOT EXISTS transaction_rules_v2 (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL DEFAULT '',
    source          TEXT NOT NULL DEFAULT '',
    priority        INTEGER NOT NULL DEFAULT 100,
    enabled         INTEGER NOT NULL DEFAULT 1,
    origin          TEXT NOT NULL DEFAULT 'user',
    note            TEXT NOT NULL DEFAULT '',
    -- 1: what this rule sets is a suggestion the model may overrule (#1289).
    hint            INTEGER NOT NULL DEFAULT 0,
    conditions_json TEXT NOT NULL,
    conditions_key  TEXT NOT NULL,
    actions_json    TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transaction_rules_v2_order
    ON transaction_rules_v2(source, priority, id);
-- Not unique: v1's key carried the ledger and the action, so a migrated
-- database holds rules that share (source, conditions_key). The store refuses
-- a write that moves a rule onto another rule's key.
CREATE INDEX IF NOT EXISTS idx_transaction_rules_v2_dedup
    ON transaction_rules_v2(source, conditions_key);

-- A ledger's settings row: what it takes from an import (everything, what
-- carries a tag, or nothing), its place in the ledger order, and whether it is
-- archived (`archived_at`, added by `init_db`). `books_from` and
-- `adopts_profile` (also added by `init_db`) are the date its own imports
-- start from and the legacy Monarch profile whose bookings it already holds.
-- Read by name, so a row naming a ledger the user no longer has stays and is
-- shown as missing.
CREATE TABLE IF NOT EXISTS ledger_routes (
    ledger              TEXT PRIMARY KEY,     -- lowercased
    takes               TEXT NOT NULL,        -- all | tagged | none
    tag                 TEXT NOT NULL DEFAULT '',
    default_contra      TEXT NOT NULL DEFAULT '',
    hold_model_routing  INTEGER NOT NULL DEFAULT 1,
    sort                INTEGER NOT NULL DEFAULT 0
);

-- One source account (an `Account` string from a file, matched exactly) and
-- its contra account per ledger. `starts_on` and `ends_on` (exclusive, added
-- by `init_db`) are the range of dates it imports. `monarch_account` is the
-- legacy sync's cutover: Monarch stops booking the named account from
-- `starts_on`. `currency` (added by `init_db`), on a standard CSV account,
-- is the one ISO 4217 code its rows may be in; '' takes each row's own.
CREATE TABLE IF NOT EXISTS import_accounts (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    source           TEXT NOT NULL,
    source_account   TEXT NOT NULL,
    label            TEXT NOT NULL DEFAULT '',
    starts_on        TEXT,
    monarch_account  TEXT NOT NULL DEFAULT '',
    enabled          INTEGER NOT NULL DEFAULT 1,
    UNIQUE (source, source_account)
);

CREATE TABLE IF NOT EXISTS import_account_ledgers (
    import_account_id INTEGER NOT NULL REFERENCES import_accounts(id) ON DELETE CASCADE,
    ledger            TEXT NOT NULL,          -- lowercased
    account           TEXT NOT NULL,
    PRIMARY KEY (import_account_id, ledger)
);
"""


SCHEMA_VERSION = "1"
GLOBAL_PROFILE_ID = 0


# Files this process has fully initialised, keyed by absolute path, holding
# the (st_dev, st_ino) the init saw. Every accessor calls `init_db`, and the
# schema script, migration and seed cost about 15ms a call (ISSUE-616).
_INITIALISED: dict[str, tuple[int, int]] = {}


def _file_identity(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _ensure_wal(conn: sqlite3.Connection) -> None:
    """Switch a file to WAL unless it already is, tolerating a rival doing it.

    The switch needs an exclusive lock and can answer "database is locked"
    straight away, past the busy handler, while another process is switching
    the same fresh file. That rival leaves the file in WAL, so re-read the mode
    and retry until it says WAL or the connection's own timeout runs out.
    """
    deadline = time.monotonic() + 5.0
    while True:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(mode).lower() == "wal":
            return
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def init_db(db_path: Path | str) -> None:
    """Create config tables if missing. Idempotent; does the work once per file.

    The memo is per process, so the web unit and the scheduler each run their
    own first init and either may reach a fresh file first: the work takes the
    write lock before it reads a sentinel, so a second init waits and then
    finds everything done. An init whose migration or seed was swallowed is
    not recorded, and the next call retries it. The memo is keyed on the file's
    identity as well as its path, so a deleted or replaced file is initialised
    again.
    """
    db_path = Path(db_path)
    key = os.path.abspath(db_path)
    identity = _file_identity(key)
    if identity is not None and _INITIALISED.get(key) == identity:
        return
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect(db_path) as conn:
        # config_store owns first-touch of money.db (ensure_initialised calls it
        # before money.db.init_db), so set WAL here so the DB is born WAL like
        # the other module DBs. It lives on local disk (Config.module_db_path),
        # so WAL's mmap'd -shm is safe — the SIGBUS that forced DELETE (ISSUE-157)
        # was a FUSE-mount artifact. Read before set: setting takes a write lock
        # that races sibling readers (the dispatch-stall cause), and the mode
        # persists in the file header, so only a file not yet WAL needs it.
        _ensure_wal(conn)
        conn.executescript(SCHEMA)
        # Held to the commit, so two processes initialising one file at once
        # serialise and the second reads the first one's sentinels. The old
        # implicit BEGIN gave the same order only because its first statement
        # happened to be a write; this keeps it if a read ever goes first.
        conn.execute("BEGIN IMMEDIATE")
        sqlite_util.add_columns(conn, "invoicing_companies", {
            "payment_detection_enabled": "INTEGER NOT NULL DEFAULT 0",
            "payment_detection_ledger": "TEXT NOT NULL DEFAULT ''",
            "payment_detection_income_account": "TEXT NOT NULL DEFAULT ''",
        })
        sqlite_util.add_columns(conn, "invoicing_companies", {
            name: "TEXT NOT NULL DEFAULT ''" for name in vat.ENTITY_TAX_FIELDS
        })
        sqlite_util.add_columns(conn, "invoicing_clients", {
            "country": "TEXT NOT NULL DEFAULT ''",
            "tax_id": "TEXT NOT NULL DEFAULT ''",
            "vat_id": "TEXT NOT NULL DEFAULT ''",
            "is_business": "INTEGER NOT NULL DEFAULT 1",
            "currency": "TEXT NOT NULL DEFAULT ''",
            "vat_treatment": "TEXT NOT NULL DEFAULT ''",
            "invoice_language": "TEXT NOT NULL DEFAULT 'en'",
        })
        sqlite_util.add_columns(conn, "invoicing_services", {
            name: "TEXT NOT NULL DEFAULT ''" for name in vat.SERVICE_TAX_FIELDS
        })
        sqlite_util.add_columns(conn, "ledger_routes", {
            "archived_at": "TEXT",
            "books_from": "TEXT",
            "adopts_profile": "TEXT NOT NULL DEFAULT ''",
            "tax_ledger": "INTEGER NOT NULL DEFAULT 0",
            "show_transfers": "INTEGER NOT NULL DEFAULT 0",
        })
        # At most one ledger is the tax ledger (ISSUE-1296).
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_routes_tax_ledger "
            "ON ledger_routes(tax_ledger) WHERE tax_ledger = 1",
        )
        sqlite_util.add_columns(conn, "import_accounts", {"ends_on": "TEXT"})
        sqlite_util.add_columns(
            conn, "import_accounts", {"currency": "TEXT NOT NULL DEFAULT ''"},
        )
        sqlite_util.add_columns(
            conn, "transaction_rules_v2", {"hint": "INTEGER NOT NULL DEFAULT 0"},
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_meta(key, value) VALUES (?, ?)",
            ("schema_version", SCHEMA_VERSION),
        )
        conn.execute(
            "INSERT OR IGNORE INTO monarch_profiles(id, name, ledger) "
            "VALUES (?, ?, ?)",
            (GLOBAL_PROFILE_ID, "__global__", ""),
        )
        # A sequence. The v2 migration reads the v1 table, so v1's migration
        # off the old maps goes first and v2 waits for its sentinel; both
        # tables exist only until v2 has run, and the drop follows it. The v2
        # seed follows a successful v2 migration, so its new ids come after
        # every migrated id and the carried-over sequence.
        if not _rules_v2_migrated(conn):
            _create_legacy_rule_tables(conn)
        _migrate_transaction_rules(conn)
        _migrate_transaction_rules_v2(conn)
        _drop_v1_rule_tables(conn)
        seed_transaction_rules_v2(conn)
        # After the Monarch seed, so the Fidelity pairs find its categories
        # by Monarch name rather than making a second set.
        seed_fidelity_category_rules(conn)
        _mark_source_category_hints(conn)
        _settle_store_account_rules_once(conn)
        done = (
            _has_meta(conn, _RULES_MIGRATION_SENTINEL)
            and _has_meta(conn, _RULES_V2_MIGRATION_SENTINEL)
            and (
                _has_meta(conn, _RULES_SEED_SENTINEL)
                or _has_meta(conn, _RULES_V2_SEED_SENTINEL)
            )
            and _has_meta(conn, _FIDELITY_SEED_SENTINEL)
            and _has_meta(conn, _RULES_V2_HINTS_SENTINEL)
            and _account_rules_settled(conn)
            and not _has_table(conn, "transaction_rules")
        )
    if done:
        identity = _file_identity(key)
        if identity is not None:
            _INITIALISED[key] = identity


@contextmanager
def _connect(db_path: Path | str):
    """A short-lived read/write connection. WAL is NOT re-issued here.

    ``init`` above sets ``journal_mode`` once and says why; there are twenty-odd
    ``with _connect(...)`` sites behind this helper, so re-issuing it per open
    would take a write lock that races sibling readers at every one of them.
    ``sqlite_util.open_db`` has no ``journal_mode`` parameter for that reason.

    ``timeout=5.0`` is sqlite3's own default, stated rather than inherited
    because ``open_db`` defaults to 30. Every other store in the tree waits 30s
    for a lock and this one waits 5; raising it is a real change to what
    succeeds under contention and is not this refactor's to make.
    """
    with sqlite_util.open_db(
        db_path,
        timeout=5.0,
        busy_timeout_ms=None,
        commit=True,
        rollback_on_error=True,
    ) as conn:
        yield conn


# =============================================================================
# JSON-encoded scalar helpers
# =============================================================================


def _kv_get(conn: sqlite3.Connection, table: str, key: str) -> Any:
    row = conn.execute(
        f"SELECT value FROM {table} WHERE key = ?", (key,),
    ).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row["value"])
    except (TypeError, json.JSONDecodeError):
        return row["value"]


def _kv_set(conn: sqlite3.Connection, table: str, key: str, value: Any) -> None:
    encoded = json.dumps(value)
    conn.execute(
        f"INSERT INTO {table}(key, value) VALUES (?, ?) "
        f"ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, encoded),
    )


def _kv_delete(conn: sqlite3.Connection, table: str, key: str) -> None:
    conn.execute(f"DELETE FROM {table} WHERE key = ?", (key,))


def _kv_all(conn: sqlite3.Connection, table: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for row in conn.execute(f"SELECT key, value FROM {table}").fetchall():
        try:
            out[row["key"]] = json.loads(row["value"])
        except (TypeError, json.JSONDecodeError):
            out[row["key"]] = row["value"]
    return out


# =============================================================================
# Invoicing
# =============================================================================


_INVOICING_SCALAR_KEYS = (
    "accounting_path",
    "invoice_output",
    "next_invoice_number",
    "default_entity",
    "currency",
    "default_ar_account",
    "default_bank_account",
    "notifications",
    "days_until_overdue",
)


def invoicing_config_from_toml_dict(data: dict) -> InvoicingConfig:
    """Hydrate :class:`InvoicingConfig` from a parsed TOML dict.

    Accepts both the modern ``[companies.X]`` form and the legacy singular
    ``[company]`` block (which becomes ``companies["default"]``).
    """
    companies: dict[str, CompanyConfig] = {}
    for key, comp in (data.get("companies") or {}).items():
        companies[key] = _company_from_dict(key, comp)
    if not companies:
        legacy = data.get("company")
        if legacy:
            companies["default"] = _company_from_dict("default", legacy)

    default_entity = data.get("default_entity") or ""
    if not default_entity and companies:
        default_entity = next(iter(companies))
    company = companies.get(default_entity) if companies else None
    if company is None and companies:
        company = next(iter(companies.values()))
    if company is None:
        company = CompanyConfig(name="", key="default")

    clients: dict[str, ClientConfig] = {}
    for key, raw in (data.get("clients") or {}).items():
        invoicing_block = raw.get("invoicing", {}) or {}
        clients[key] = ClientConfig(
            key=key,
            name=raw.get("name", key),
            address=raw.get("address", ""),
            email=raw.get("email", ""),
            terms=raw.get("terms", 30),
            ar_account=raw.get("ar_account", ""),
            entity=raw.get("entity", ""),
            schedule=invoicing_block.get("schedule", "on-demand"),
            schedule_day=invoicing_block.get("day", 1),
            reminder_days=invoicing_block.get("reminder_days", 3),
            notifications=invoicing_block.get("notifications", ""),
            days_until_overdue=invoicing_block.get("days_until_overdue", 0),
            ledger_posting=invoicing_block.get("ledger_posting", True),
            bundles=list(invoicing_block.get("bundles", []) or []),
            separate=list(invoicing_block.get("separate", []) or []),
            **vat.fields_from_dict(vat.CLIENT_TAX_FIELDS, raw),
        )

    services: dict[str, ServiceConfig] = {}
    for key, svc in (data.get("services") or {}).items():
        services[key] = ServiceConfig(
            key=key,
            display_name=svc.get("display_name", key),
            rate=float(svc.get("rate", 0)),
            type=svc.get("type", "hours"),
            income_account=svc.get("income_account", ""),
            **vat.fields_from_dict(vat.SERVICE_TAX_FIELDS, svc),
        )

    return InvoicingConfig(
        accounting_path=data.get("accounting_path", ""),
        invoice_output=data.get("invoice_output", "invoices/generated"),
        next_invoice_number=data.get("next_invoice_number", 1),
        company=company,
        clients=clients,
        services=services,
        default_ar_account=data.get(
            "default_ar_account", "Assets:Accounts-Receivable",
        ),
        default_bank_account=data.get(
            "default_bank_account", "Assets:Bank:Checking",
        ),
        currency=data.get("currency", "USD"),
        companies=companies,
        default_entity=default_entity or "default",
        notifications=data.get("notifications", ""),
        days_until_overdue=data.get("days_until_overdue", 0),
    )


def _company_from_dict(key: str, raw: dict) -> CompanyConfig:
    return CompanyConfig(
        name=raw.get("name", ""),
        address=raw.get("address", ""),
        email=raw.get("email", ""),
        payment_instructions=raw.get("payment_instructions", ""),
        logo=raw.get("logo", ""),
        key=key,
        ar_account=raw.get("ar_account", ""),
        bank_account=raw.get("bank_account", ""),
        currency=raw.get("currency", ""),
        payment_detection_enabled=raw.get("payment_detection_enabled", False),
        payment_detection_ledger=raw.get("payment_detection_ledger", ""),
        payment_detection_income_account=raw.get("payment_detection_income_account", ""),
        **vat.fields_from_dict(vat.ENTITY_TAX_FIELDS, raw),
    )


def _tax_fields_to_dict(obj, defaults: dict) -> dict:
    return {
        name: getattr(obj, name) for name, default in defaults.items()
        if getattr(obj, name) != default
    }


def invoicing_to_toml_dict(cfg: InvoicingConfig) -> dict:
    """Render :class:`InvoicingConfig` back to a TOML-shaped dict.

    Determinism: alphabetical key ordering, companies/clients/services
    emitted in lexical key order. Values matching the dataclass default
    are still emitted when they differ from the empty defaults the user
    is likely to have set.
    """
    out: dict[str, Any] = {}
    if cfg.accounting_path:
        out["accounting_path"] = cfg.accounting_path
    if cfg.invoice_output and cfg.invoice_output != "invoices/generated":
        out["invoice_output"] = cfg.invoice_output
    if cfg.next_invoice_number and cfg.next_invoice_number != 1:
        out["next_invoice_number"] = cfg.next_invoice_number
    if cfg.default_entity and cfg.default_entity != "default":
        out["default_entity"] = cfg.default_entity
    if cfg.default_ar_account and cfg.default_ar_account != "Assets:Accounts-Receivable":
        out["default_ar_account"] = cfg.default_ar_account
    if cfg.default_bank_account and cfg.default_bank_account != "Assets:Bank:Checking":
        out["default_bank_account"] = cfg.default_bank_account
    if cfg.currency and cfg.currency != "USD":
        out["currency"] = cfg.currency
    if cfg.notifications:
        out["notifications"] = cfg.notifications
    if cfg.days_until_overdue:
        out["days_until_overdue"] = cfg.days_until_overdue

    if cfg.companies:
        out["companies"] = {
            k: _company_to_dict(c)
            for k, c in sorted(cfg.companies.items())
        }
    if cfg.clients:
        out["clients"] = {
            k: _client_to_dict(c)
            for k, c in sorted(cfg.clients.items())
        }
    if cfg.services:
        out["services"] = {
            k: _service_to_dict(s)
            for k, s in sorted(cfg.services.items())
        }
    return out


def _company_to_dict(c: CompanyConfig) -> dict:
    out: dict[str, Any] = {"name": c.name, "payment_detection_enabled": c.payment_detection_enabled}
    for attr in ("address", "email", "payment_instructions", "logo",
                 "ar_account", "bank_account", "currency",
                 "payment_detection_ledger", "payment_detection_income_account"):
        v = getattr(c, attr)
        if v:
            out[attr] = v
    out.update(_tax_fields_to_dict(c, vat.ENTITY_TAX_FIELDS))
    return out


def _client_to_dict(c: ClientConfig) -> dict:
    out: dict[str, Any] = {"name": c.name}
    for attr in ("address", "email", "ar_account", "entity"):
        v = getattr(c, attr)
        if v:
            out[attr] = v
    if c.terms not in ("", 30, None):
        out["terms"] = c.terms
    out.update(_tax_fields_to_dict(c, vat.CLIENT_TAX_FIELDS))

    inv: dict[str, Any] = {}
    if c.schedule and c.schedule != "on-demand":
        inv["schedule"] = c.schedule
    if c.schedule_day and c.schedule_day != 1:
        inv["day"] = c.schedule_day
    if c.reminder_days and c.reminder_days != 3:
        inv["reminder_days"] = c.reminder_days
    if c.notifications:
        inv["notifications"] = c.notifications
    if c.days_until_overdue:
        inv["days_until_overdue"] = c.days_until_overdue
    if not c.ledger_posting:
        inv["ledger_posting"] = False
    if c.bundles:
        inv["bundles"] = list(c.bundles)
    if c.separate:
        inv["separate"] = list(c.separate)
    if inv:
        out["invoicing"] = inv
    return out


def _service_to_dict(s: ServiceConfig) -> dict:
    out: dict[str, Any] = {
        "display_name": s.display_name,
        "rate": s.rate,
    }
    if s.type and s.type != "hours":
        out["type"] = s.type
    if s.income_account:
        out["income_account"] = s.income_account
    out.update(_tax_fields_to_dict(s, vat.SERVICE_TAX_FIELDS))
    return out


def load_invoicing(db_path: Path | str) -> InvoicingConfig:
    """Load :class:`InvoicingConfig` from the DB."""
    init_db(db_path)
    with _connect(db_path) as conn:
        scalars = _kv_all(conn, "invoicing_settings")

        companies: dict[str, CompanyConfig] = {}
        for row in conn.execute(
            "SELECT * FROM invoicing_companies ORDER BY key"
        ).fetchall():
            companies[row["key"]] = CompanyConfig(
                name=row["name"] or "",
                address=row["address"] or "",
                email=row["email"] or "",
                payment_instructions=row["payment_instructions"] or "",
                logo=row["logo"] or "",
                key=row["key"],
                ar_account=row["ar_account"] or "",
                bank_account=row["bank_account"] or "",
                currency=row["currency"] or "",
                payment_detection_enabled=bool(row["payment_detection_enabled"]),
                payment_detection_ledger=row["payment_detection_ledger"],
                payment_detection_income_account=row["payment_detection_income_account"],
                **_tax_fields_from_row(row, vat.ENTITY_TAX_FIELDS),
            )

        clients: dict[str, ClientConfig] = {}
        for row in conn.execute(
            "SELECT * FROM invoicing_clients ORDER BY key"
        ).fetchall():
            terms_raw = row["terms"]
            terms: int | str
            if terms_raw is None:
                terms = 30
            else:
                try:
                    terms = int(terms_raw)
                except (TypeError, ValueError):
                    terms = terms_raw
            clients[row["key"]] = ClientConfig(
                key=row["key"],
                name=row["name"] or row["key"],
                address=row["address"] or "",
                email=row["email"] or "",
                terms=terms,
                ar_account=row["ar_account"] or "",
                entity=row["entity"] or "",
                schedule=row["schedule"] or "on-demand",
                schedule_day=row["schedule_day"] if row["schedule_day"] is not None else 1,
                reminder_days=row["reminder_days"] if row["reminder_days"] is not None else 3,
                notifications=row["notifications"] or "",
                days_until_overdue=row["days_until_overdue"] or 0,
                ledger_posting=bool(row["ledger_posting"]),
                bundles=json.loads(row["bundles_json"] or "[]"),
                separate=json.loads(row["separate_json"] or "[]"),
                **_tax_fields_from_row(row, vat.CLIENT_TAX_FIELDS),
            )

        services: dict[str, ServiceConfig] = {}
        for row in conn.execute(
            "SELECT * FROM invoicing_services ORDER BY key"
        ).fetchall():
            services[row["key"]] = ServiceConfig(
                key=row["key"],
                display_name=row["display_name"] or row["key"],
                rate=float(row["rate"] or 0),
                type=row["type"] or "hours",
                income_account=row["income_account"] or "",
                **_tax_fields_from_row(row, vat.SERVICE_TAX_FIELDS),
            )

    default_entity = scalars.get("default_entity") or ""
    if not default_entity and companies:
        default_entity = next(iter(companies))
    company = companies.get(default_entity) if default_entity else None
    if company is None and companies:
        company = next(iter(companies.values()))
    if company is None:
        company = CompanyConfig(name="", key="default")

    return InvoicingConfig(
        accounting_path=scalars.get("accounting_path", ""),
        invoice_output=scalars.get("invoice_output", "invoices/generated"),
        next_invoice_number=scalars.get("next_invoice_number", 1),
        company=company,
        clients=clients,
        services=services,
        default_ar_account=scalars.get(
            "default_ar_account", "Assets:Accounts-Receivable",
        ),
        default_bank_account=scalars.get(
            "default_bank_account", "Assets:Bank:Checking",
        ),
        currency=scalars.get("currency", "USD"),
        companies=companies,
        default_entity=default_entity or "default",
        notifications=scalars.get("notifications", ""),
        days_until_overdue=scalars.get("days_until_overdue", 0),
    )


def _tax_fields_from_row(row, defaults: dict) -> dict:
    out = {}
    for name, default in defaults.items():
        value = row[name]
        out[name] = bool(value) if isinstance(default, bool) else (value or default)
    return out


def save_invoicing(
    db_path: Path | str,
    cfg: InvoicingConfig,
    *,
    replace_collections: bool = True,
) -> None:
    """Save :class:`InvoicingConfig` to the DB.

    With ``replace_collections=True`` (default), the companies/clients/
    services tables are truncated before insert — matching ``--replace``
    semantics. With ``False``, rows are upserted by key (merge semantics).
    Scalar settings are always upserted.
    """
    _sanitize_collections(cfg)
    _check_tax_collections(cfg)
    init_db(db_path)
    with _connect(db_path) as conn:
        stored = {
            row["key"]: row["number_pattern"] or ""
            for row in conn.execute("SELECT key, number_pattern FROM invoicing_companies")
        }
        patterns = {key: comp.number_pattern for key, comp in cfg.companies.items()}
        if not replace_collections:
            patterns = {**stored, **patterns}
        for key, comp in cfg.companies.items():
            if comp.number_pattern != stored.get(key, ""):
                _check_number_pattern_in_store(
                    conn, key, comp.number_pattern, stored.get(key, ""), patterns,
                )
        for key in _INVOICING_SCALAR_KEYS:
            value = _invoicing_scalar(cfg, key)
            if value is None:
                _kv_delete(conn, "invoicing_settings", key)
            else:
                _kv_set(conn, "invoicing_settings", key, value)

        if replace_collections:
            conn.execute("DELETE FROM invoicing_companies")
            conn.execute("DELETE FROM invoicing_clients")
            conn.execute("DELETE FROM invoicing_services")
        for key, comp in cfg.companies.items():
            _upsert_company_row(conn, key, comp)
        for key, client in cfg.clients.items():
            _upsert_client_row(conn, key, client)
        for key, svc in cfg.services.items():
            _upsert_service_row(conn, key, svc)


def _sanitize_collections(cfg: InvoicingConfig) -> None:
    """Bring a whole-config write in line with the closed-set invariants.

    ``save_invoicing`` is the bulk path — the legacy-TOML migration and
    ``money config import`` — and it bypassed the per-field validation the
    granular ``upsert_*`` ops enforce, so exactly the values those ops exist to
    keep out (a service typed ``hourly``, a client scheduled ``weekly``) could
    still land in the store and bill wrong.

    Coerce rather than raise: refusing would strand a user mid-migration on
    data that has been in their TOML for a year, and each coercion lands on the
    behaviour the code *already* had for that value — ``entry_line_item`` has
    no branch for ``hourly`` so it billed as hours, ``check_scheduled_invoices``
    only ever acted on ``monthly``. The WARNING is what turns a silent
    mis-billing into something an operator can see and fix.
    """
    for key, svc in cfg.services.items():
        if svc.type and svc.type not in SERVICE_TYPES:
            logger.warning(
                "money_config_sanitized kind=service key=%s field=type value=%r -> %r "
                "(expected one of %s)",
                key, svc.type, "hours", ", ".join(SERVICE_TYPES),
            )
            svc.type = "hours"
        if not isinstance(svc.rate, (int, float)) or isinstance(svc.rate, bool) \
                or not math.isfinite(svc.rate) or svc.rate < 0:
            logger.warning(
                "money_config_sanitized kind=service key=%s field=rate value=%r -> 0",
                key, svc.rate,
            )
            svc.rate = 0.0
    for key, client in cfg.clients.items():
        if client.schedule and client.schedule not in CLIENT_SCHEDULES:
            logger.warning(
                "money_config_sanitized kind=client key=%s field=schedule value=%r -> %r "
                "(expected one of %s)",
                key, client.schedule, "on-demand", ", ".join(CLIENT_SCHEDULES),
            )
            client.schedule = "on-demand"


def set_next_invoice_number(db_path: Path | str, new_number: int) -> None:
    """Persist just the ``next_invoice_number`` scalar to the DB.

    A targeted update so the invoice generator can advance the counter without
    rewriting the whole invoicing config (which would also truncate/replace the
    companies/clients/services tables).
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        _kv_set(conn, "invoicing_settings", "next_invoice_number", new_number)


def _invoicing_scalar(cfg: InvoicingConfig, key: str) -> Any:
    if key == "accounting_path":
        return cfg.accounting_path or None
    if key == "invoice_output":
        return cfg.invoice_output or None
    if key == "next_invoice_number":
        return cfg.next_invoice_number
    if key == "default_entity":
        return cfg.default_entity or None
    if key == "currency":
        return cfg.currency or None
    if key == "default_ar_account":
        return cfg.default_ar_account or None
    if key == "default_bank_account":
        return cfg.default_bank_account or None
    if key == "notifications":
        return cfg.notifications or None
    if key == "days_until_overdue":
        return cfg.days_until_overdue or None
    return None


def _upsert_row(conn: sqlite3.Connection, table: str, values: dict) -> None:
    """Insert a collection row, or update every column of the one with its key."""
    columns = list(values)
    updates = ", ".join(f"{name} = excluded.{name}" for name in columns if name != "key")
    conn.execute(
        f"INSERT INTO {table}({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)}) "
        f"ON CONFLICT(key) DO UPDATE SET {updates}",
        tuple(values.values()),
    )


def _tax_columns(obj, defaults: dict) -> dict:
    return {
        name: (1 if getattr(obj, name) else 0) if isinstance(default, bool) else getattr(obj, name)
        for name, default in defaults.items()
    }


def _upsert_company_row(conn: sqlite3.Connection, key: str, c: CompanyConfig) -> None:
    _validate_company_fields({
        "payment_detection_enabled": c.payment_detection_enabled,
        "payment_detection_ledger": c.payment_detection_ledger,
        "payment_detection_income_account": c.payment_detection_income_account,
    })
    _upsert_row(conn, "invoicing_companies", {
        "key": key, "name": c.name, "address": c.address, "email": c.email,
        "payment_instructions": c.payment_instructions, "logo": c.logo,
        "ar_account": c.ar_account, "bank_account": c.bank_account, "currency": c.currency,
        "payment_detection_enabled": c.payment_detection_enabled,
        "payment_detection_ledger": c.payment_detection_ledger,
        "payment_detection_income_account": c.payment_detection_income_account,
        **_tax_columns(c, vat.ENTITY_TAX_FIELDS),
    })


def _upsert_client_row(conn: sqlite3.Connection, key: str, c: ClientConfig) -> None:
    _upsert_row(conn, "invoicing_clients", {
        "key": key, "name": c.name, "address": c.address, "email": c.email,
        "terms": str(c.terms), "ar_account": c.ar_account, "entity": c.entity,
        "schedule": c.schedule, "schedule_day": c.schedule_day,
        "reminder_days": c.reminder_days, "notifications": c.notifications,
        "days_until_overdue": c.days_until_overdue,
        "ledger_posting": 1 if c.ledger_posting else 0,
        "bundles_json": json.dumps(c.bundles), "separate_json": json.dumps(c.separate),
        **_tax_columns(c, vat.CLIENT_TAX_FIELDS),
    })


def _upsert_service_row(conn: sqlite3.Connection, key: str, s: ServiceConfig) -> None:
    _upsert_row(conn, "invoicing_services", {
        "key": key, "display_name": s.display_name, "rate": s.rate, "type": s.type,
        "income_account": s.income_account,
        **_tax_columns(s, vat.SERVICE_TAX_FIELDS),
    })


def _check_tax_collections(cfg: InvoicingConfig) -> None:
    """Hold a whole-config write's tax fields to the per-record rules, normalized.

    Unlike ``_sanitize_collections`` this raises: these fields arrived with
    the rules, so no stored value predates them, and a wrong NIP or VAT
    number coerced to something else would print on a legal invoice.
    """
    groups = (
        (cfg.companies, vat.ENTITY_TAX_FIELDS, _check_entity_tax),
        (cfg.clients, vat.CLIENT_TAX_FIELDS, _check_client_tax),
        (cfg.services, vat.SERVICE_TAX_FIELDS, _check_service_tax),
    )
    for records, defaults, check in groups:
        for key, record in records.items():
            fields = {name: getattr(record, name) for name in defaults}
            try:
                checked = check(fields)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from None
            for name, value in checked.items():
                setattr(record, name, value)


# Validation -------------------------------------------------------------------
#
# These live in the store rather than the web route because they are the
# invariants whose violation changes behaviour *silently* — a service typed
# "hourly" has no branch in ``entry_line_item`` and quietly bills as hours, a
# client scheduled "weekly" is never picked up by ``check_scheduled_invoices``.
# Putting them here holds the CLI and the agent to the same rules the web forms
# enforce. Route-level *shape* checks (JSON types, unknown keys named in the
# error) stay in ``money/routes.py``.
#
# Only the fields a caller actually passes are checked: validating the merged
# record would make an existing non-conforming row uneditable, which is a
# worse failure than the one being prevented.

# Usable as a bare TOML table name in `money client list --format toml` and as
# a `--key` argument without quoting.
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
# One component of a beancount account: letters or digits (any script) and
# hyphens, no underscore. Mirrors beancount's `[\p{L}\p{Nd}\-]`, which Python's
# `re` can't spell — the uppercase-initial rule is checked separately below.
_ACCOUNT_COMPONENT_RE = re.compile(r"^[^\W_](?:[^\W_]|-)*$", re.UNICODE)
# Beancount commodity shape: `[A-Z][A-Z0-9'._-]*[A-Z0-9]?`, so a single-letter
# commodity is legal.
_COMMODITY_RE = re.compile(r"^[A-Z](?:[A-Z0-9'._-]*[A-Z0-9])?$")

_ACCOUNT_FIELDS = ("ar_account", "bank_account", "income_account")


def _is_account(value: str) -> bool:
    """Whether ``value`` is a beancount account name.

    Beancount's own `ACCOUNT_RE` is Unicode-aware
    (`(?:[\\p{Lu}][\\p{L}\\p{Nd}\\-]*)(?::[\\p{Lu}\\p{Nd}][\\p{L}\\p{Nd}\\-]*)+`),
    so `Assets:Forderungen:Müller` is a valid account and an ASCII-only check
    here would lock a non-English ledger out of the account it has been posting
    to all along. Structure is checked by regex; the uppercase-initial rule per
    component is checked in Python, since `re` has no Unicode uppercase class.
    Deliberately not pinned to the five default roots — a ledger can rename them.
    """
    parts = value.split(":")
    if len(parts) < 2:
        return False
    for index, part in enumerate(parts):
        if not _ACCOUNT_COMPONENT_RE.match(part):
            return False
        first = part[0]
        if index == 0:
            if not (first.isalpha() and first.isupper()):
                return False
        elif not (first.isdigit() or (first.isalpha() and first.isupper())):
            return False
    return True

_COMPANY_FIELDS = frozenset({
    "name", "address", "email", "payment_instructions", "logo",
    "ar_account", "bank_account", "currency", "payment_detection_enabled",
    "payment_detection_ledger", "payment_detection_income_account",
    *vat.ENTITY_TAX_FIELDS,
})
_CLIENT_FIELDS = frozenset({
    "name", "address", "email", "terms", "ar_account", "entity",
    "schedule", "schedule_day", "reminder_days", "notifications",
    "days_until_overdue", "ledger_posting", "bundles", "separate",
    *vat.CLIENT_TAX_FIELDS,
})
_SERVICE_FIELDS = frozenset({
    "display_name", "rate", "type", "income_account", *vat.SERVICE_TAX_FIELDS,
})

SERVICE_TYPES = ("hours", "days", "flat", "other")
CLIENT_SCHEDULES = ("on-demand", "monthly")


def _reject_unknown(kind: str, fields: dict, allowed: frozenset[str]) -> None:
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown {kind} fields: {sorted(bad)}")


def unchanged_fields(fields: dict, current: dict | None) -> frozenset[str]:
    """Fields whose submitted value already equals what's stored.

    These are exempted from validation. An existing non-conforming row has to
    stay editable, and a form seeds every input from the stored value and sends
    the lot back — so validating a field the caller didn't actually change
    makes a legacy row with one bad value (a service typed ``hourly``, an
    account predating the shape check) permanently unsaveable, and the error
    names a field the user never touched. Changing such a field still has to
    produce a valid value, so the rule only ever grandfathers what is already
    on disk.
    """
    if not current:
        return frozenset()
    return frozenset(
        name for name, value in fields.items()
        if name in current and value == current[name]
    )


def _check_key(kind: str, key: str, *, lowercase: bool = False) -> None:
    if not _KEY_RE.match(key or ""):
        raise ValueError(
            f"invalid {kind} key: {key!r} — use letters, digits, '-' or '_' "
            "(max 64 characters, starting with a letter or digit)",
        )
    if lowercase and key != key.lower():
        raise ValueError(
            f"invalid {kind} key: {key!r} — use lowercase. Work entries are "
            "stored with a lowercased client, so a mixed-case key would never "
            "match one and the client's work would never be billed.",
        )


def _check_accounts(fields: dict, skip: frozenset[str] = frozenset()) -> None:
    for name in _ACCOUNT_FIELDS:
        if name in skip:
            continue
        value = fields.get(name)
        if value in (None, ""):
            continue  # empty clears the field; the default applies instead
        if not isinstance(value, str) or not _is_account(value):
            raise ValueError(
                f"invalid {name}: {value!r} — expected a beancount account "
                "like Assets:Accounts-Receivable",
            )


def _check_currency(fields: dict, skip: frozenset[str] = frozenset()) -> None:
    if "currency" in skip:
        return
    value = fields.get("currency")
    if value in (None, ""):
        return
    if not isinstance(value, str) or not _COMMODITY_RE.match(value):
        raise ValueError(
            f"invalid currency: {value!r} — expected a commodity like USD",
        )


def _check_logo(fields: dict, skip: frozenset[str] = frozenset()) -> None:
    """Keep an entity logo inside the accounting workspace.

    ``core/invoicing`` resolves it as ``accounting_path / entity.logo`` and
    base64-embeds the result into the rendered invoice, and pathlib's ``/``
    lets an absolute operand replace the left-hand side outright — so an
    absolute path (or a ``..`` climb) reads a file from anywhere the daemon
    can and ships it. Harmless while only an operator could set it; the web
    form is the first path putting browser input here.
    """
    if "logo" in skip:
        return
    value = fields.get("logo")
    if value in (None, ""):
        return
    if not isinstance(value, str):
        raise ValueError(f"invalid logo: {value!r} — expected a path")
    candidate = PurePosixPath(value.replace("\\", "/"))
    if candidate.is_absolute() or value.startswith("~") or ".." in candidate.parts:
        raise ValueError(
            f"invalid logo: {value!r} — expected a path inside the accounting "
            "folder, like invoices/logo.png",
        )


def _check_int(
    fields: dict, name: str, *, minimum: int, maximum: int | None = None,
    skip: frozenset[str] = frozenset(),
) -> None:
    if name in skip or name not in fields or fields[name] is None:
        return
    value = fields[name]
    # JSON `true` is an int to Python and would otherwise sail into a day field.
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid {name}: {value!r} — expected a whole number")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"{minimum}–{maximum}" if maximum is not None else f"at least {minimum}"
        raise ValueError(f"invalid {name}: {value} — expected {bound}")


def check_invoicing_scalars(fields: dict) -> None:
    """Validate the account/commodity-shaped invoicing scalars, and ``invoice_output``.

    The instance-wide defaults every entity and client falls back to, so the
    same shape rules apply as to the per-record ones. ``invoice_output`` must
    stay inside the money folder (ISSUE-775); a value stored before this rule
    is refused by the readers instead.
    """
    accounts = {
        "ar_account": fields.get("default_ar_account"),
        "bank_account": fields.get("default_bank_account"),
    }
    for name, value in accounts.items():
        if value in (None, ""):
            continue
        if not isinstance(value, str) or not _is_account(value):
            printed = "default_ar_account" if name == "ar_account" else "default_bank_account"
            raise ValueError(
                f"invalid {printed}: {value!r} — expected a beancount account "
                "like Assets:Accounts-Receivable",
            )
    _check_currency(fields)
    output = fields.get("invoice_output")
    if output not in (None, ""):
        from istota.money.invoice_files import invoice_output_parts  # noqa: PLC0415

        if not isinstance(output, str) or invoice_output_parts(output) is None:
            raise InvalidInvoiceOutputError(
                f"invalid invoice_output: {output!r} — expected a folder inside "
                "the money folder, such as invoices/generated",
            )


# Tax fields (spec money-currencies-and-eu-invoice-content, section 4). Each
# checker returns the fields normalized (upper-case codes, a NIP without its
# dashes). A NIP is checked against the record's effective jurisdiction or
# country, so ``current`` carries the stored values a partial update keeps.


def _tax_value(fields: dict, name: str, skip: frozenset[str]) -> str | None:
    """The submitted text of ``name``, stripped, or None when absent or unchanged."""
    if name not in fields or name in skip or fields[name] is None:
        return None
    value = fields[name]
    if not isinstance(value, str):
        raise ValueError(f"invalid {name}: {value!r} — expected text")
    return value.strip()


def _check_choice(name: str, value: str, allowed: tuple[str, ...], expected: str) -> None:
    if value not in allowed:
        raise ValueError(f"invalid {name}: {value!r} — expected {expected}")


def _check_vat_id(out: dict, skip: frozenset[str]) -> None:
    value = _tax_value(out, "vat_id", skip)
    if value is None:
        return
    value = value.replace(" ", "").upper()
    if value and not vat.valid_vat_id(value):
        raise ValueError(
            f"invalid vat_id: {out['vat_id']!r} — expected a VAT number like "
            "PL5260000005 or DE123456789",
        )
    out["vat_id"] = value


def _check_nip(
    out: dict, skip: frozenset[str], current: dict | None, gate: str, polish: bool,
) -> None:
    """A Polish record's ``tax_id`` is a NIP, checked when it or ``gate`` changes."""
    changed = ("tax_id" in out and "tax_id" not in skip) or (gate in out and gate not in skip)
    if not changed or not polish:
        return
    raw = {**(current or {}), **out}.get("tax_id") or ""
    if not isinstance(raw, str):
        raise ValueError(f"invalid tax_id: {raw!r} — expected text")
    if not raw.strip():
        return
    nip = vat.normalize_nip(raw.strip())
    if not vat.valid_nip(nip):
        raise ValueError(
            f"invalid tax_id: {raw!r} — expected a 10-digit NIP with a valid check digit",
        )
    if "tax_id" in out or nip != raw:
        out["tax_id"] = nip


def _check_entity_tax(
    fields: dict, skip: frozenset[str] = frozenset(), current: dict | None = None,
) -> dict:
    out = dict(fields)
    for name in ("tax_id", "exemption_basis", "number_pattern", "bank_iban", "bank_swift",
                 "vat_account"):
        value = _tax_value(out, name, skip)
        if value is not None:
            out[name] = value
    vat_account = _tax_value(out, "vat_account", skip)
    if vat_account and not _is_account(vat_account):
        raise ValueError(
            f"invalid vat_account: {vat_account!r} — expected a beancount account "
            f"like {vat.DEFAULT_VAT_ACCOUNT}",
        )
    pattern = _tax_value(out, "number_pattern", skip)
    if pattern:
        problem = number_series.pattern_error(pattern)
        if problem:
            raise ValueError(f"invalid number_pattern: {pattern!r} — {problem}")
    jurisdiction = _tax_value(out, "jurisdiction", skip)
    if jurisdiction is not None:
        jurisdiction = jurisdiction.upper()
        _check_choice("jurisdiction", jurisdiction, vat.JURISDICTIONS,
                      "US, PL or nothing")
        out["jurisdiction"] = jurisdiction
    status = _tax_value(out, "vat_status", skip)
    if status is not None:
        _check_choice("vat_status", status, vat.VAT_STATUSES, "registered or exempt_subjective")
        out["vat_status"] = status
    _check_vat_id(out, skip)
    start = _tax_value(out, "business_start", skip)
    if start is not None:
        if start and not _is_iso_date(start):
            raise ValueError(f"invalid business_start: {start!r} — expected YYYY-MM-DD")
        out["business_start"] = start
    polish = {**(current or {}), **out}.get("jurisdiction") == "PL"
    _check_nip(out, skip, current, "jurisdiction", polish)
    return out


def _check_number_pattern_in_store(
    conn: sqlite3.Connection, key: str, pattern: str, previous: str, others: dict[str, str],
) -> None:
    """Refuse a pattern that clashes with another entity's, or could repeat an issued number.

    Two patterns clash when they are the same but for ``/`` against ``_``,
    which a PDF's name writes alike, or for the padding of ``{seq}``.

    ``others`` maps every other entity's key to its pattern. Only a changed
    pattern is held to the issued numbers, so re-saving the pattern they came
    from passes (spec section 6, "Switching patterns"). Numbers in this
    entity's own series are not held against it: its series continues past
    them and ``allocate_number`` passes over a number already taken, so a
    pattern changed and changed back is accepted. Other entities' numbers,
    legacy numbers and its own numbers outside a series still refuse.
    """
    if not pattern:
        return
    for other_key, other in sorted(others.items()):
        if other_key != key and other == pattern:
            raise ValueError(
                f"invalid number_pattern: {pattern!r} — entity '{other_key}' already numbers "
                "its invoices with it; add text that tells the two apart",
            )
    if pattern == previous:
        return
    rows = conn.execute(
        "SELECT number FROM invoices "
        "WHERE series_key != ? AND substr(series_key, 1, ?) != ? "
        "ORDER BY number",
        (key, len(key) + 1, f"{key}:"),
    ) if _has_table(conn, "invoices") else ()
    for (number,) in rows:
        if number_series.could_render(pattern, number):
            raise ValueError(
                f"invalid number_pattern: {pattern!r} — it could give {number}, which is "
                "already an invoice number",
            )
        if number_series.could_share_file_name(pattern, number):
            raise ValueError(
                f"invalid number_pattern: {pattern!r} — it could give the PDF file name of "
                f"{number}, which is already an invoice number",
            )
    for other_key, other in sorted(others.items()):
        if other_key != key and number_series.same_file_names(pattern, other):
            raise ValueError(
                f"invalid number_pattern: {pattern!r} — entity '{other_key}' uses {other!r}, "
                "and the two could give one PDF file name; add text that tells the two apart",
            )


def _is_iso_date(value: str) -> bool:
    if len(value) != 10:
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _check_client_tax(
    fields: dict, skip: frozenset[str] = frozenset(), current: dict | None = None,
) -> dict:
    out = dict(fields)
    value = _tax_value(out, "tax_id", skip)
    if value is not None:
        out["tax_id"] = value
    country = _tax_value(out, "country", skip)
    if country is not None:
        country = country.upper()
        if country and not vat.valid_country(country):
            raise ValueError(
                f"invalid country: {out['country']!r} — expected a two-letter country "
                "code like PL",
            )
        out["country"] = country
    _check_vat_id(out, skip)
    business = out.get("is_business")
    if business is not None and "is_business" not in skip and not isinstance(business, bool):
        raise ValueError(f"invalid is_business: {business!r} — expected true or false")
    currency = _tax_value(out, "currency", skip)
    if currency is not None:
        code = read_currency(currency)
        if code is None:
            raise ValueError(f"invalid currency: {currency!r} — Not an ISO 4217 currency code")
        out["currency"] = code
    treatment = _tax_value(out, "vat_treatment", skip)
    if treatment is not None:
        _check_choice("vat_treatment", treatment, ("", *vat.RATE_CODES),
                      f"nothing (automatic) or one of {', '.join(vat.RATE_CODES)}")
        out["vat_treatment"] = treatment
    language = _tax_value(out, "invoice_language", skip)
    if language is not None:
        _check_choice("invoice_language", language, vat.INVOICE_LANGUAGES,
                      f"one of {', '.join(vat.INVOICE_LANGUAGES)}")
        out["invoice_language"] = language
    polish = {**(current or {}), **out}.get("country") == "PL"
    _check_nip(out, skip, current, "country", polish)
    return out


def _check_service_tax(fields: dict, skip: frozenset[str] = frozenset()) -> dict:
    out = dict(fields)
    rate = _tax_value(out, "vat_rate", skip)
    if rate is not None:
        _check_choice("vat_rate", rate, ("", *vat.SERVICE_VAT_RATES),
                      f"one of {', '.join(vat.SERVICE_VAT_RATES)}")
        out["vat_rate"] = rate
    unit = _tax_value(out, "unit", skip)
    if unit is not None:
        if len(unit) > vat.UNIT_MAX_CHARS:
            raise ValueError(
                f"invalid unit: {unit!r} — expected at most {vat.UNIT_MAX_CHARS} characters",
            )
        out["unit"] = unit
    pkwiu = _tax_value(out, "pkwiu", skip)
    if pkwiu is not None:
        if pkwiu and not vat.valid_pkwiu(pkwiu):
            raise ValueError(f"invalid pkwiu: {pkwiu!r} — expected a PKWiU code like 62.02.30.0")
        out["pkwiu"] = pkwiu
    ryczalt = _tax_value(out, "ryczalt_rate", skip)
    if ryczalt is not None:
        _check_choice("ryczalt_rate", ryczalt, ("", *vat.RYCZALT_RATES),
                      f"one of {', '.join(vat.RYCZALT_RATES)}")
        out["ryczalt_rate"] = ryczalt
    return out


def _validate_company_fields(
    fields: dict, skip: frozenset[str] = frozenset(), current: dict | None = None,
) -> dict:
    """Validate an entity's fields; returns them with the tax fields normalized."""
    _reject_unknown("company", fields, _COMPANY_FIELDS)
    if "payment_detection_enabled" in fields and not isinstance(fields["payment_detection_enabled"], bool):
        raise ValueError("invalid payment_detection_enabled — expected a boolean")
    for name in ("payment_detection_ledger", "payment_detection_income_account"):
        if name in fields and not isinstance(fields[name], str):
            raise ValueError(f"invalid {name} — expected text")
    _check_accounts(fields, skip)
    _check_currency(fields, skip)
    _check_logo(fields, skip)
    return _check_entity_tax(fields, skip, current)


def _validate_client_fields(
    fields: dict, skip: frozenset[str] = frozenset(), current: dict | None = None,
) -> dict:
    """Validate a client's fields; returns them with the tax fields normalized."""
    _reject_unknown("client", fields, _CLIENT_FIELDS)
    _check_accounts(fields, skip)

    schedule = fields.get("schedule")
    if "schedule" not in skip and schedule is not None and schedule not in CLIENT_SCHEDULES:
        raise ValueError(
            f"invalid schedule: {schedule!r} — expected one of "
            f"{', '.join(CLIENT_SCHEDULES)}",
        )
    _check_int(fields, "schedule_day", minimum=1, maximum=31, skip=skip)
    _check_int(fields, "reminder_days", minimum=0, skip=skip)
    _check_int(fields, "days_until_overdue", minimum=0, skip=skip)

    terms = fields.get("terms")
    if "terms" not in skip and terms is not None:
        # The model is `int | str`: 30 and "NET 15" are both meaningful.
        if isinstance(terms, bool):
            raise ValueError(f"invalid terms: {terms!r}")
        if isinstance(terms, int):
            if terms < 0:
                raise ValueError(f"invalid terms: {terms} — expected at least 0")
        elif isinstance(terms, str):
            if not terms.strip():
                raise ValueError("invalid terms: expected a number of days or a label")
            # The column is TEXT and `load_invoicing` coerces a numeric string
            # back to int, so "-5" is the same stored value as -5 and has to
            # meet the same rule — otherwise the due date lands before the
            # invoice date.
            try:
                as_int = int(terms.strip())
            except ValueError:
                pass
            else:
                if as_int < 0:
                    raise ValueError(f"invalid terms: {terms!r} — expected at least 0")
        else:
            raise ValueError(f"invalid terms: {terms!r}")
    return _check_client_tax(fields, skip, current)


def _validate_service_fields(fields: dict, skip: frozenset[str] = frozenset()) -> dict:
    """Validate a service's fields; returns them with ``rate`` coerced to float."""
    _reject_unknown("service", fields, _SERVICE_FIELDS)
    _check_accounts(fields, skip)

    svc_type = fields.get("type")
    if "type" not in skip and svc_type is not None and svc_type not in SERVICE_TYPES:
        raise ValueError(
            f"invalid type: {svc_type!r} — expected one of {', '.join(SERVICE_TYPES)}",
        )

    if "rate" not in skip and fields.get("rate") is not None:
        raw = fields["rate"]
        if isinstance(raw, bool):
            raise ValueError(f"invalid rate: {raw!r}")
        try:
            rate = float(raw)
        except (TypeError, ValueError):
            raise ValueError(f"invalid rate: {raw!r} — expected a number") from None
        # A NaN propagates into every total it touches; float("1e400") is inf.
        if not math.isfinite(rate) or rate < 0:
            raise ValueError(f"invalid rate: {raw!r} — expected a finite amount >= 0")
        fields = {**fields, "rate": rate}
    return _check_service_tax(fields, skip)


# Granular ops -----------------------------------------------------------------


def list_companies(db_path: Path | str) -> list[CompanyConfig]:
    return list(load_invoicing(db_path).companies.values())


def get_invoicing_setting(db_path: Path | str, key: str) -> Any:
    """Read one raw invoicing scalar, with no derivation applied.

    ``load_invoicing`` *derives* a ``default_entity`` when none is stored
    (falling back to the first company), which is right for rendering an
    invoice and wrong for asking "did the user actually pin this entity as the
    default?" — the delete guard needs the second question.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        return _kv_get(conn, "invoicing_settings", key)


class KeyExistsError(ValueError):
    """Raised by a ``create_only`` upsert when the key is already taken.

    Distinct from a validation ``ValueError`` so a route can answer 409 rather
    than 400. Detected inside the write transaction, so two concurrent creates
    can't both pass a pre-check and have the second silently overwrite the first.
    """


def upsert_company(
    db_path: Path | str, key: str, *, create_only: bool = False, **fields: Any,
) -> tuple[CompanyConfig, str]:
    _reject_unknown("company", fields, _COMPANY_FIELDS)
    init_db(db_path)
    with _connect(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM invoicing_companies WHERE key = ?", (key,),
        ).fetchone()
        if existing is not None and create_only:
            raise KeyExistsError(f"entity '{key}' already exists")
        if existing is None:
            _check_key("company", key)
        merged = {
            "name": "", "address": "", "email": "", "payment_instructions": "",
            "logo": "", "ar_account": "", "bank_account": "", "currency": "",
            "payment_detection_enabled": False, "payment_detection_ledger": "",
            "payment_detection_income_account": "",
            **vat.ENTITY_TAX_FIELDS,
        }
        if existing is not None:
            for col in merged:
                merged[col] = existing[col] or ""
            merged["payment_detection_enabled"] = bool(existing["payment_detection_enabled"])
        fields = _validate_company_fields(
            fields, unchanged_fields(fields, merged if existing else None), merged,
        )
        previous_pattern = merged["number_pattern"] if existing is not None else ""
        merged.update({k: v for k, v in fields.items() if v is not None})
        if merged["number_pattern"] != previous_pattern:
            _check_number_pattern_in_store(
                conn, key, merged["number_pattern"], previous_pattern,
                {
                    row["key"]: row["number_pattern"] or ""
                    for row in conn.execute("SELECT key, number_pattern FROM invoicing_companies")
                },
            )
        comp = CompanyConfig(
            key=key,
            name=merged["name"] or "",
            address=merged["address"] or "",
            email=merged["email"] or "",
            payment_instructions=merged["payment_instructions"] or "",
            logo=merged["logo"] or "",
            ar_account=merged["ar_account"] or "",
            bank_account=merged["bank_account"] or "",
            currency=merged["currency"] or "",
            payment_detection_enabled=merged["payment_detection_enabled"],
            payment_detection_ledger=merged["payment_detection_ledger"],
            payment_detection_income_account=merged["payment_detection_income_account"],
            **{name: merged[name] for name in vat.ENTITY_TAX_FIELDS},
        )
        _upsert_company_row(conn, key, comp)
        if existing is None:
            return comp, "created"
        unchanged = all(
            (existing[col] or "") == (merged[col] or "") for col in merged
        )
        return comp, ("noop" if unchanged else "updated")


def delete_company(db_path: Path | str, key: str) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM invoicing_companies WHERE key = ?", (key,),
        )
        return cur.rowcount > 0


def upsert_client(
    db_path: Path | str, key: str, *, create_only: bool = False, **fields: Any,
) -> tuple[ClientConfig, str]:
    _reject_unknown("client", fields, _CLIENT_FIELDS)
    init_db(db_path)
    defaults: dict[str, Any] = {
        "name": key, "address": "", "email": "", "terms": 30,
        "ar_account": "", "entity": "",
        "schedule": "on-demand", "schedule_day": 1, "reminder_days": 3,
        "notifications": "", "days_until_overdue": 0,
        "ledger_posting": True,
        "bundles": [], "separate": [],
        **vat.CLIENT_TAX_FIELDS,
    }
    with _connect(db_path) as conn:
        existing_row = conn.execute(
            "SELECT * FROM invoicing_clients WHERE key = ?", (key,),
        ).fetchone()
        if existing_row is not None and create_only:
            raise KeyExistsError(f"client '{key}' already exists")
        if existing_row is None:
            # Lowercase-only, unlike the other two collections: `add_work_entry`
            # stores `client.lower()`, so a mixed-case key matches no entry and
            # `build_line_items` skips every one of that client's rows — the
            # client's work is silently never billed.
            _check_key("client", key, lowercase=True)
        if existing_row is not None:
            terms_raw = existing_row["terms"]
            try:
                terms = int(terms_raw) if terms_raw is not None else 30
            except (TypeError, ValueError):
                terms = terms_raw
            defaults.update({
                "name": existing_row["name"] or key,
                "address": existing_row["address"] or "",
                "email": existing_row["email"] or "",
                "terms": terms,
                "ar_account": existing_row["ar_account"] or "",
                "entity": existing_row["entity"] or "",
                "schedule": existing_row["schedule"] or "on-demand",
                "schedule_day": existing_row["schedule_day"] or 1,
                "reminder_days": existing_row["reminder_days"] or 3,
                "notifications": existing_row["notifications"] or "",
                "days_until_overdue": existing_row["days_until_overdue"] or 0,
                "ledger_posting": bool(existing_row["ledger_posting"]),
                "bundles": json.loads(existing_row["bundles_json"] or "[]"),
                "separate": json.loads(existing_row["separate_json"] or "[]"),
                **_tax_fields_from_row(existing_row, vat.CLIENT_TAX_FIELDS),
            })
        fields = _validate_client_fields(
            fields, unchanged_fields(fields, defaults if existing_row else None), defaults,
        )
        merged = dict(defaults)
        for k, v in fields.items():
            if v is None:
                continue
            merged[k] = v
        client = ClientConfig(
            key=key,
            name=merged["name"],
            address=merged["address"],
            email=merged["email"],
            terms=merged["terms"],
            ar_account=merged["ar_account"],
            entity=merged["entity"],
            schedule=merged["schedule"],
            schedule_day=merged["schedule_day"],
            reminder_days=merged["reminder_days"],
            notifications=merged["notifications"],
            days_until_overdue=merged["days_until_overdue"],
            ledger_posting=bool(merged["ledger_posting"]),
            bundles=list(merged["bundles"]),
            separate=list(merged["separate"]),
            **{name: merged[name] for name in vat.CLIENT_TAX_FIELDS},
        )
        _upsert_client_row(conn, key, client)
        if existing_row is None:
            return client, "created"
        return client, ("noop" if merged == defaults else "updated")


def delete_client(db_path: Path | str, key: str) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM invoicing_clients WHERE key = ?", (key,),
        )
        return cur.rowcount > 0


def upsert_service(
    db_path: Path | str, key: str, *, create_only: bool = False, **fields: Any,
) -> tuple[ServiceConfig, str]:
    _reject_unknown("service", fields, _SERVICE_FIELDS)
    init_db(db_path)
    defaults: dict[str, Any] = {
        "display_name": key, "rate": 0.0, "type": "hours", "income_account": "",
        **vat.SERVICE_TAX_FIELDS,
    }
    with _connect(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM invoicing_services WHERE key = ?", (key,),
        ).fetchone()
        if existing is not None and create_only:
            raise KeyExistsError(f"service '{key}' already exists")
        if existing is None:
            _check_key("service", key)
        if existing is not None:
            defaults.update({
                "display_name": existing["display_name"] or key,
                "rate": float(existing["rate"] or 0),
                "type": existing["type"] or "hours",
                "income_account": existing["income_account"] or "",
                **_tax_fields_from_row(existing, vat.SERVICE_TAX_FIELDS),
            })
        fields = _validate_service_fields(
            fields, unchanged_fields(fields, defaults if existing else None),
        )
        merged = dict(defaults)
        for k, v in fields.items():
            if v is None:
                continue
            merged[k] = v
        svc = ServiceConfig(
            key=key,
            display_name=merged["display_name"],
            rate=float(merged["rate"]),
            type=merged["type"],
            income_account=merged["income_account"],
            **{name: merged[name] for name in vat.SERVICE_TAX_FIELDS},
        )
        _upsert_service_row(conn, key, svc)
        if existing is None:
            return svc, "created"
        return svc, ("noop" if merged == defaults else "updated")


def delete_service(db_path: Path | str, key: str) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM invoicing_services WHERE key = ?", (key,),
        )
        return cur.rowcount > 0


# =============================================================================
# Tax
# =============================================================================


# IRS table order. The CLI's `choices` and the settings page's options read it;
# the page takes it, with the labels, from `GET /config/tax/jurisdictions`.
FILING_STATUSES = ("single", "mfj", "mfs", "hoh")
FILING_STATUS_LABELS = {
    "single": "Single",
    "mfj": "Married filing jointly",
    "mfs": "Married filing separately",
    "hoh": "Head of household",
}

# The reserved jurisdiction key for federal rates, alongside the two-letter
# state codes. Kept distinct from a state code so one table carries both.
FEDERAL_JURISDICTION = "federal"


class _Unset:
    """Sentinel distinguishing "leave this field alone" from "clear it".

    The two fields of a schedule are edited independently, so a caller passing
    only one must not blank the other — but an explicit ``None`` has to mean
    revert-to-bundled, which is the per-field revert the settings editor needs.
    ``None`` cannot carry both meanings.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSET"


UNSET = _Unset()

EARNERS = ("you", "spouse")

# The `tax_settings` key for each EarnerInputs field. Yours has no SE key:
# your SE income is always the ledger's, never stored or entered.
_EARNER_W2_KEYS = (
    ("wages", "income"),
    ("ss_wages", "ss_wages"),
    ("federal_withholding", "federal_withholding"),
    ("state_withholding", "state_withholding"),
    ("w2_months", "months"),
)
_EARNER_KEY_PREFIX = {"you": "w2.", "spouse": "spouse.w2."}
_SPOUSE_SE_KEY = "spouse.se.income_ytd"


def _earner_keys(who: str) -> dict[str, str]:
    """EarnerInputs field name -> `tax_settings` key, for one spouse."""
    keys = {field: _EARNER_KEY_PREFIX[who] + suffix for field, suffix in _EARNER_W2_KEYS}
    if who == "spouse":
        keys["se_income_ytd"] = _SPOUSE_SE_KEY
    return keys


# `tax_settings` key -> (earner, field), for `_tax_scalar`.
_EARNER_KEY_FIELDS = {
    key: (who, field) for who in EARNERS for field, key in _earner_keys(who).items()
}

_TAX_SCALAR_KEYS = (
    "filing_status",
    "tax_year",
    "state",
    *_EARNER_KEY_FIELDS,
    "estimated_payments.federal",
    "estimated_payments.state",
    "options.enable_qbi_deduction",
    "safe_harbor.prior_year_federal_tax",
    "safe_harbor.prior_year_state_tax",
    "safe_harbor.prior_year_agi",
    "safe_harbor.prior_year_state_agi",
)

# Scalars whose 0 is a value rather than "unset": stored unless None.
# Social Security wages of 0 are a W-2 exempt from it; None is "same as wages".
_TAX_ZERO_IS_A_VALUE = frozenset({
    "safe_harbor.prior_year_agi",
    "safe_harbor.prior_year_state_agi",
    "w2.ss_wages",
    "spouse.w2.ss_wages",
})

# Scalars whose default is not zero, deleted when they hold it.
_TAX_NONZERO_DEFAULTS = {"w2.months": 12, "spouse.w2.months": 12}

# The money amounts on a TaxConfig, by field name (the name the web PUT and
# the CLI use). None is allowed for each: it unsets the field. Each spouse's
# W-2 and SE amounts are under `you` / `spouse`, checked by
# `validate_earner_inputs`.
# The bound keeps the estimate's arithmetic (a 1.1 multiplier, sums) finite.
_TAX_AMOUNT_LIMIT = 1e15
TAX_AMOUNT_FIELDS = (
    "federal_estimated_paid",
    "state_estimated_paid",
    "prior_year_federal_tax",
    "prior_year_state_tax",
    "prior_year_agi",
    "prior_year_state_agi",
)


def validate_tax_amounts(values: dict[str, Any]) -> None:
    """Refuse a tax amount that is not a finite number.

    A non-finite float or a string stores fine and then breaks the estimate
    on the way out: arithmetic on a string raises, and Starlette will not
    render NaN or Infinity. Keys that are not amounts are ignored.

    ``you`` and ``spouse``, when present, are checked by
    :func:`validate_earner_inputs`: a partial dict, or a config's own
    :class:`EarnerInputs`.
    """
    for key in TAX_AMOUNT_FIELDS:
        if key not in values:
            continue
        value = values[key]
        if value is None:
            continue
        if not _usable_tax_amount(value):
            raise ValueError(f"{key} must be a number under 1e15: {value!r}")
    for who in EARNERS:
        if who not in values:
            continue
        earner = values[who]
        if isinstance(earner, EarnerInputs):
            earner = earner_inputs_dict(earner, who)
        validate_earner_inputs(who, earner)


def _usable_tax_amount(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return abs(float(value)) < _TAX_AMOUNT_LIMIT
    except OverflowError:  # an int too large for a float
        return False


def _usable_w2_months(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and 1 <= value <= 12


def _legacy_w2_months(value: Any) -> Any:
    """A months figure the old page stored unchecked, brought into 1 to 12.

    The projection never falls below the amount already earned, so 0 or a
    negative projected as 1 does, and anything over 12 as 12 does. A fraction
    is rounded. Anything else is returned as it is, for the caller to refuse.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return value
    if not math.isfinite(value):
        return value
    return min(12, max(1, int(round(value))))


def earner_inputs_dict(earner: EarnerInputs, who: str) -> dict:
    """One spouse's stored inputs as plain data; yours without the ledger's SE income."""
    return {field: getattr(earner, field) for field in _earner_keys(who)}


def validate_earner_inputs(who: str, values: Any) -> None:
    """Refuse one spouse's inputs before any is stored.

    ``values`` is a partial dict of :class:`EarnerInputs` field names. An
    unknown field is refused, and ``se_income_ytd`` is one on ``you``: your
    SE income has one source, the ledger. Amounts are finite numbers, as in
    :func:`validate_tax_amounts`, and None unsets one; ``ss_wages`` of None
    means "same as wages" and otherwise must be at least 0; ``w2_months`` is
    a whole number from 1 to 12. The spouse's SE income may be negative.
    """
    if not isinstance(values, dict):
        raise ValueError(f"{who} must be an object of income fields")
    unknown = sorted(set(values) - set(_earner_keys(who)))
    if unknown:
        raise ValueError(f"{who}: unknown keys: {unknown}")
    for field, value in values.items():
        name = f"{who}.{field}"
        if field == "w2_months":
            if not _usable_w2_months(value):
                raise ValueError(f"{name} must be a whole number from 1 to 12: {value!r}")
            continue
        if value is None:
            continue
        if not _usable_tax_amount(value):
            raise ValueError(f"{name} must be a number under 1e15: {value!r}")
        if field == "ss_wages" and value < 0:
            raise ValueError(f"{name} must be 0 or more: {value!r}")


def earner_inputs_from_toml(tax: dict, who: str) -> dict:
    """One spouse's inputs present in a parsed ``[tax]`` table, by field name.

    The TOML path of each is its `tax_settings` key: ``[tax.w2]`` is yours,
    ``[tax.spouse.w2]`` and ``[tax.spouse.se]`` the spouse's. A field the
    file leaves out is absent from the result, so a merge can leave it alone.
    Raises ``ValueError`` on a section that is not a table.
    """
    found: dict[str, Any] = {}
    for field, key in _earner_keys(who).items():
        *sections, name = key.split(".")
        node: Any = tax
        for depth, section in enumerate(sections):
            node = node.get(section)
            if node is None:
                break
            if not isinstance(node, dict):
                path = ".".join(["tax", *sections[:depth + 1]])
                raise ValueError(f"{path} must be a table")
        if isinstance(node, dict) and name in node:
            found[field] = node[name]
    return found


def tax_config_from_toml_dict(data: dict) -> TaxConfig:
    """Hydrate :class:`TaxConfig` from a parsed TOML dict.

    Accepts both the wrapped ``[tax]`` form and a flat top-level dict.
    """
    tax = data.get("tax", data)
    options = tax.get("options", {}) or {}
    accounts = tax.get("accounts", {}) or {}
    safe_harbor = tax.get("safe_harbor", {}) or {}
    estimated = tax.get("estimated_payments", {}) or {}
    rates = tax.get("rates", {}) or {}

    return TaxConfig(
        filing_status=tax.get("filing_status", "mfj"),
        tax_year=tax.get("tax_year", 2026),
        state=(tax.get("state") or "").upper(),
        you=EarnerInputs(**earner_inputs_from_toml(tax, "you")),
        spouse=EarnerInputs(**earner_inputs_from_toml(tax, "spouse")),
        federal_estimated_paid=estimated.get("federal", 0),
        state_estimated_paid=estimated.get("state", 0),
        enable_qbi_deduction=options.get("enable_qbi_deduction", False),
        se_income_accounts=list(accounts.get("se_income", ["Income:ScheduleC"])),
        se_expense_accounts=list(accounts.get("se_expenses", ["Expenses:Business"])),
        prior_year_federal_tax=safe_harbor.get("prior_year_federal_tax", 0),
        prior_year_state_tax=safe_harbor.get("prior_year_state_tax", 0),
        prior_year_agi=safe_harbor.get("prior_year_agi"),
        prior_year_state_agi=safe_harbor.get("prior_year_state_agi"),
        federal_brackets=rates.get("federal_brackets"),
        state_brackets=rates.get("state_brackets"),
        federal_standard_deduction=rates.get("federal_standard_deduction"),
        state_standard_deduction=rates.get("state_standard_deduction"),
        ss_wage_base=rates.get("ss_wage_base"),
        ss_rate=rates.get("ss_rate"),
        medicare_rate=rates.get("medicare_rate"),
        se_taxable_fraction=rates.get("se_taxable_fraction"),
    )


def checked_tax_config_from_toml(data: dict) -> TaxConfig:
    """:func:`tax_config_from_toml_dict` for a file somebody else wrote, refused if unusable.

    For `istota money config import` and the legacy-file migration, whose
    file can be planted by a task. Raises ``ValueError`` on a filing status,
    year or state :func:`validate_tax_scalars` refuses, a bad SE pattern or an
    amount :func:`validate_tax_amounts` refuses, before anything is stored;
    the stored state is the validator's normalized code, not the parser's
    (ISSUE-1055).
    """
    tax = data.get("tax", data) or {}
    if not isinstance(tax, dict):
        raise ValueError("the tax section must be a table")
    state = validate_tax_scalars(
        **{k: tax[k] for k in ("filing_status", "tax_year", "state") if k in tax},
    )
    cfg = tax_config_from_toml_dict(data)
    if state is not UNSET:
        cfg.state = state
    for kind, patterns in (
        ("se_income", cfg.se_income_accounts), ("se_expense", cfg.se_expense_accounts),
    ):
        if patterns:
            validate_tax_patterns(kind, patterns)
    validate_tax_amounts(vars(cfg))
    return cfg


def tax_to_toml_dict(cfg: TaxConfig) -> dict:
    """Render :class:`TaxConfig` back to a TOML-shaped dict (with ``[tax]``)."""
    tax: dict[str, Any] = {
        "filing_status": cfg.filing_status,
        "tax_year": cfg.tax_year,
    }
    if cfg.state:
        tax["state"] = cfg.state
    for who in EARNERS:
        earner = getattr(cfg, who)
        for field, key in _earner_keys(who).items():
            value = getattr(earner, field)
            if _is_tax_default(key, value):
                continue
            *sections, name = key.split(".")
            node = tax
            for section in sections:
                node = node.setdefault(section, {})
            node[name] = value

    estimated: dict[str, Any] = {}
    if cfg.federal_estimated_paid:
        estimated["federal"] = cfg.federal_estimated_paid
    if cfg.state_estimated_paid:
        estimated["state"] = cfg.state_estimated_paid
    if estimated:
        tax["estimated_payments"] = estimated

    if cfg.enable_qbi_deduction:
        tax["options"] = {"enable_qbi_deduction": True}

    accounts: dict[str, Any] = {}
    if cfg.se_income_accounts and cfg.se_income_accounts != ["Income:ScheduleC"]:
        accounts["se_income"] = list(cfg.se_income_accounts)
    if cfg.se_expense_accounts and cfg.se_expense_accounts != ["Expenses:Business"]:
        accounts["se_expenses"] = list(cfg.se_expense_accounts)
    if accounts:
        tax["accounts"] = accounts

    safe_harbor: dict[str, Any] = {}
    if cfg.prior_year_federal_tax:
        safe_harbor["prior_year_federal_tax"] = cfg.prior_year_federal_tax
    if cfg.prior_year_state_tax:
        safe_harbor["prior_year_state_tax"] = cfg.prior_year_state_tax
    if cfg.prior_year_agi is not None:
        safe_harbor["prior_year_agi"] = cfg.prior_year_agi
    if cfg.prior_year_state_agi is not None:
        safe_harbor["prior_year_state_agi"] = cfg.prior_year_state_agi
    if safe_harbor:
        tax["safe_harbor"] = safe_harbor

    rates: dict[str, Any] = {}
    if cfg.ss_wage_base is not None:
        rates["ss_wage_base"] = cfg.ss_wage_base
    if cfg.ss_rate is not None:
        rates["ss_rate"] = cfg.ss_rate
    if cfg.medicare_rate is not None:
        rates["medicare_rate"] = cfg.medicare_rate
    if cfg.se_taxable_fraction is not None:
        rates["se_taxable_fraction"] = cfg.se_taxable_fraction
    if cfg.federal_standard_deduction is not None:
        rates["federal_standard_deduction"] = cfg.federal_standard_deduction
    if cfg.state_standard_deduction is not None:
        rates["state_standard_deduction"] = cfg.state_standard_deduction
    if cfg.federal_brackets is not None:
        rates["federal_brackets"] = [list(b) for b in cfg.federal_brackets]
    if cfg.state_brackets is not None:
        rates["state_brackets"] = [list(b) for b in cfg.state_brackets]
    if rates:
        tax["rates"] = rates

    return {"tax": tax}


def load_tax(db_path: Path | str) -> TaxConfig:
    """Load :class:`TaxConfig` from the DB."""
    init_db(db_path)
    with _connect(db_path) as conn:
        scalars = _kv_all(conn, "tax_settings")
        patterns = {"se_income": [], "se_expense": []}
        for row in conn.execute(
            "SELECT kind, pattern FROM tax_account_patterns ORDER BY kind, pattern"
        ).fetchall():
            patterns.setdefault(row["kind"], []).append(row["pattern"])

        tax_year = int(scalars.get("tax_year", 2026))
        filing_status = scalars.get("filing_status", "mfj")
        state = (scalars.get("state") or "").upper()
        rate_row = conn.execute(
            "SELECT * FROM tax_year_rates WHERE tax_year = ?", (tax_year,),
        ).fetchone()
        # Overrides are scoped to (year, jurisdiction, filing_status), so
        # switching filing status stops carrying the other status's numbers.
        fed_schedule = _fetch_schedule(
            conn, tax_year, FEDERAL_JURISDICTION, filing_status,
        )
        state_schedule = (
            _fetch_schedule(conn, tax_year, state, filing_status) if state else None
        )

    # When the DB has no patterns, return empty lists rather than baking in
    # the heuristic defaults (`["Income:ScheduleC"]` etc). Otherwise a
    # round-trip ``load_tax → save_tax`` of an empty DB would inject those
    # defaults into the patterns table and falsely flag the section as
    # "DB-populated", blocking the legacy migration.
    se_income = patterns.get("se_income") or []
    se_expense = patterns.get("se_expense") or []

    ss_wage_base = None
    ss_rate = None
    medicare_rate = None
    se_taxable_fraction = None
    if rate_row is not None:
        ss_wage_base = rate_row["ss_wage_base"]
        ss_rate = rate_row["ss_rate"]
        medicare_rate = rate_row["medicare_rate"]
        se_taxable_fraction = rate_row["se_taxable_fraction"]

    fed_brackets = fed_schedule["brackets"] if fed_schedule else None
    fed_std_ded = fed_schedule["standard_deduction"] if fed_schedule else None
    state_brackets = state_schedule["brackets"] if state_schedule else None
    state_std_ded = state_schedule["standard_deduction"] if state_schedule else None

    return TaxConfig(
        filing_status=filing_status,
        tax_year=tax_year,
        state=state,
        you=_load_earner(scalars, "you"),
        spouse=_load_earner(scalars, "spouse"),
        federal_estimated_paid=scalars.get("estimated_payments.federal", 0),
        state_estimated_paid=scalars.get("estimated_payments.state", 0),
        enable_qbi_deduction=scalars.get("options.enable_qbi_deduction", False),
        se_income_accounts=list(se_income),
        se_expense_accounts=list(se_expense),
        prior_year_federal_tax=scalars.get("safe_harbor.prior_year_federal_tax", 0),
        prior_year_state_tax=scalars.get("safe_harbor.prior_year_state_tax", 0),
        prior_year_agi=scalars.get("safe_harbor.prior_year_agi"),
        prior_year_state_agi=scalars.get("safe_harbor.prior_year_state_agi"),
        federal_brackets=fed_brackets,
        state_brackets=state_brackets,
        federal_standard_deduction=fed_std_ded,
        state_standard_deduction=state_std_ded,
        ss_wage_base=ss_wage_base,
        ss_rate=ss_rate,
        medicare_rate=medicare_rate,
        se_taxable_fraction=se_taxable_fraction,
    )


def save_tax(
    db_path: Path | str,
    cfg: TaxConfig,
    *,
    replace_collections: bool = True,
    write_overrides: bool = False,
) -> None:
    """Save :class:`TaxConfig` to the DB.

    ``write_overrides`` is off by default, and that default is load-bearing.
    Bracket and standard-deduction overrides are keyed on
    ``(tax_year, jurisdiction, filing_status)`` and the payroll scalars on
    ``tax_year``, but a ``TaxConfig`` carries only one set of them with no
    record of which coordinates they were read under — so a load-modify-save
    that changes the year, the state or the filing status would file the *old*
    coordinates' values under the new ones. That is the very defect the status
    dimension was added to fix: an override entered while filing jointly
    reappearing after switching to single, or last year's Social Security wage
    base becoming this year's (ISSUE-1153).

    Every load-modify-save caller (``PUT /config/tax``, ``istota money tax
    set``) therefore leaves it off and edits overrides through
    :func:`upsert_tax_schedule` / :func:`delete_tax_schedule` and
    :func:`upsert_tax_year_rates`, which name their coordinates explicitly.
    Only the importers pass True, where the values genuinely are the user's
    own rates for the config's own year and status. Even then a None leaves
    the stored override alone rather than clearing it.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        for key in _TAX_SCALAR_KEYS:
            _store_tax_scalar(conn, key, _tax_scalar(cfg, key))
        # Always write filing_status + tax_year (load needs them).
        _kv_set(conn, "tax_settings", "filing_status", cfg.filing_status)
        _kv_set(conn, "tax_settings", "tax_year", cfg.tax_year)

        if replace_collections:
            conn.execute("DELETE FROM tax_account_patterns")
        for p in cfg.se_income_accounts or []:
            conn.execute(
                "INSERT OR IGNORE INTO tax_account_patterns(kind, pattern) "
                "VALUES (?, ?)",
                ("se_income", p),
            )
        for p in cfg.se_expense_accounts or []:
            conn.execute(
                "INSERT OR IGNORE INTO tax_account_patterns(kind, pattern) "
                "VALUES (?, ?)",
                ("se_expense", p),
            )

        if write_overrides:
            # Payroll scalars stay year-keyed; brackets and deductions go to
            # the (year, jurisdiction, filing_status) table.
            _merge_year_rates(conn, cfg.tax_year, cfg)
            _merge_schedule(
                conn, cfg.tax_year, FEDERAL_JURISDICTION, cfg.filing_status,
                cfg.federal_brackets, cfg.federal_standard_deduction,
            )
            if cfg.state:
                _merge_schedule(
                    conn, cfg.tax_year, cfg.state.upper(), cfg.filing_status,
                    cfg.state_brackets, cfg.state_standard_deduction,
                )


def _load_earner(scalars: dict[str, Any], who: str) -> EarnerInputs:
    stored = {
        field: scalars[key] for field, key in _earner_keys(who).items() if key in scalars
    }
    return EarnerInputs(**stored)


def _is_tax_default(key: str, value: Any) -> bool:
    """Whether a `tax_settings` scalar holds its default, so is neither stored nor exported.

    None, and 0 or False unless the key's 0 is a value, and 12 for a W-2's months.
    """
    return (
        value is None
        or (key in _TAX_NONZERO_DEFAULTS and value == _TAX_NONZERO_DEFAULTS[key])
        or (key not in _TAX_ZERO_IS_A_VALUE and (value == 0 or value is False))
    )


def _store_tax_scalar(conn: sqlite3.Connection, key: str, value: Any) -> None:
    """Write one `tax_settings` scalar, or delete it when it holds its default.

    Defaults are not stored, to keep the table lean.
    """
    if _is_tax_default(key, value):
        _kv_delete(conn, "tax_settings", key)
    else:
        _kv_set(conn, "tax_settings", key, value)


def update_tax_inputs(
    db_path: Path | str,
    *,
    you: dict | _Unset = UNSET,
    spouse: dict | _Unset = UNSET,
    federal_estimated_paid: float | None | _Unset = UNSET,
    state_estimated_paid: float | None | _Unset = UNSET,
) -> None:
    """Write the taxes page's inputs, and only those keys, in one transaction.

    ``you`` and ``spouse`` are partial dicts of :class:`EarnerInputs` field
    names; a field absent from the dict is left alone, and ``ss_wages`` of
    None stores "same as wages". ``se_income_ytd`` is accepted for the spouse
    only. Not :func:`save_tax`, which rewrites the SE patterns and every
    scalar: the page writes on each debounced edit, and would race the
    patterns and settings pages. Raises ``ValueError`` before writing anything
    if :func:`validate_tax_amounts` refuses a value.
    """
    given: dict[str, Any] = {
        name: value
        for name, value in (
            ("you", you),
            ("spouse", spouse),
            ("federal_estimated_paid", federal_estimated_paid),
            ("state_estimated_paid", state_estimated_paid),
        )
        if value is not UNSET
    }
    validate_tax_amounts(given)
    init_db(db_path)
    with _connect(db_path) as conn:
        for who in EARNERS:
            keys = _earner_keys(who)
            for field, value in given.get(who, {}).items():
                _store_tax_scalar(conn, keys[field], value)
        if "federal_estimated_paid" in given:
            _store_tax_scalar(
                conn, "estimated_payments.federal", given["federal_estimated_paid"],
            )
        if "state_estimated_paid" in given:
            _store_tax_scalar(
                conn, "estimated_payments.state", given["state_estimated_paid"],
            )


# =============================================================================
# Tax schedules — brackets and deductions per (year, jurisdiction, status)
# =============================================================================


def _validate_jurisdiction(jurisdiction: str) -> str:
    """Normalize and check a jurisdiction key: 'federal' or a real state code."""
    from istota.money.core.tax_data import load_tax_rates

    if not jurisdiction:
        raise ValueError("jurisdiction is required")
    if jurisdiction.lower() == FEDERAL_JURISDICTION:
        return FEDERAL_JURISDICTION
    code = jurisdiction.upper()
    if load_tax_rates().jurisdiction(code) is None:
        raise ValueError(f"unknown jurisdiction: {jurisdiction}")
    return code


def _validate_filing_status(filing_status: str) -> str:
    if filing_status not in FILING_STATUSES:
        raise ValueError(
            f"unknown filing status: {filing_status} "
            f"(expected one of {', '.join(FILING_STATUSES)})"
        )
    return filing_status


TAX_YEAR_MIN, TAX_YEAR_MAX = 1900, 2200


def validate_tax_scalars(
    *, filing_status: Any = UNSET, tax_year: Any = UNSET, state: Any = UNSET,
) -> str | _Unset:
    """Refuse a filing status, year or state the estimate cannot use (ISSUE-1055).

    The one check for the web PUT, `istota money tax set` and the config
    import. Each would otherwise store a value that breaks on the way out: an
    unknown status finds no brackets, a year outside the range fails
    ``date(tax_year, 1, 1)`` in the staleness test, and a typo'd state resolves
    to nothing. ``UNSET`` skips a field; ``None`` is a value, refused for the
    status and the year. Returns ``state`` normalized, ``""`` (or ``None``)
    meaning no state tax, or ``UNSET`` when it was skipped.
    """
    if filing_status is not UNSET:
        _validate_filing_status(filing_status)
    if tax_year is not UNSET and (
        isinstance(tax_year, bool) or not isinstance(tax_year, int)
        or not TAX_YEAR_MIN <= tax_year <= TAX_YEAR_MAX
    ):
        raise ValueError(
            f"tax_year must be a year between {TAX_YEAR_MIN} and {TAX_YEAR_MAX}: {tax_year!r}"
        )
    if state is UNSET:
        return UNSET
    if state is None:
        state = ""
    if not isinstance(state, str):
        raise ValueError("state must be a string")
    code = state.strip().upper()
    if code:
        from istota.money.core.tax_data import load_tax_rates

        if load_tax_rates().jurisdiction(code) is None:
            raise ValueError(f"unknown state: {code}")
    return code


def _fetch_schedule(
    conn: sqlite3.Connection, year: int, jurisdiction: str, filing_status: str,
) -> dict | None:
    row = conn.execute(
        "SELECT brackets_json, standard_deduction FROM tax_schedules "
        "WHERE tax_year = ? AND jurisdiction = ? AND filing_status = ?",
        (year, jurisdiction, filing_status),
    ).fetchone()
    if row is None:
        return None
    return {
        "brackets": json.loads(row["brackets_json"]) if row["brackets_json"] else None,
        "standard_deduction": row["standard_deduction"],
    }


def _write_schedule(
    conn: sqlite3.Connection,
    year: int,
    jurisdiction: str,
    filing_status: str,
    brackets: list | None,
    standard_deduction: float | None,
) -> None:
    """Upsert one schedule row, or delete it when both fields are cleared.

    Deleting rather than storing a row of NULLs is what makes "revert to
    bundled" work: resolution order is override, then bundled, and a NULL row
    is still an override row.
    """
    if brackets is None and standard_deduction is None:
        conn.execute(
            "DELETE FROM tax_schedules "
            "WHERE tax_year = ? AND jurisdiction = ? AND filing_status = ?",
            (year, jurisdiction, filing_status),
        )
        return
    conn.execute(
        """
        INSERT INTO tax_schedules(
            tax_year, jurisdiction, filing_status, brackets_json, standard_deduction
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(tax_year, jurisdiction, filing_status) DO UPDATE SET
            brackets_json = excluded.brackets_json,
            standard_deduction = excluded.standard_deduction
        """,
        (
            year, jurisdiction, filing_status,
            json.dumps([list(b) for b in brackets]) if brackets is not None else None,
            standard_deduction,
        ),
    )


def _merge_schedule(
    conn: sqlite3.Connection,
    year: int,
    jurisdiction: str,
    filing_status: str,
    brackets: list | None,
    standard_deduction: float | None,
) -> None:
    """Set whichever schedule fields are present; never clear one that is None.

    :func:`save_tax` is how a dozen callers across the CLI and the API persist
    an unrelated *scalar* edit, and the ``TaxConfig`` it is handed may have been
    loaded under a different year, state or filing status — in which case the
    schedule fields are None because they were never **read**, not because the
    user cleared them.

    Treating that None as "clear" was destructive: loading a config with no
    state selected, setting ``state = "CA"`` and saving deleted whatever
    California override the user (or the legacy migration) had already put
    there. Clearing an override is :func:`delete_tax_schedule`'s job, which is
    what the settings page's per-field revert calls.
    """
    if brackets is None and standard_deduction is None:
        return
    existing = _fetch_schedule(conn, year, jurisdiction, filing_status) or {}
    _write_schedule(
        conn, year, jurisdiction, filing_status,
        brackets if brackets is not None else existing.get("brackets"),
        standard_deduction if standard_deduction is not None
        else existing.get("standard_deduction"),
    )


def list_tax_schedules(db_path: Path | str) -> list[dict]:
    """Every stored bracket/deduction override, newest year first."""
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM tax_schedules "
            "ORDER BY tax_year DESC, jurisdiction, filing_status"
        ).fetchall()
    return [
        {
            "tax_year": row["tax_year"],
            "jurisdiction": row["jurisdiction"],
            "filing_status": row["filing_status"],
            "standard_deduction": row["standard_deduction"],
            "brackets": (
                json.loads(row["brackets_json"]) if row["brackets_json"] else None
            ),
        }
        for row in rows
    ]


def get_tax_schedule(
    db_path: Path | str, year: int, jurisdiction: str, filing_status: str,
) -> dict | None:
    init_db(db_path)
    jurisdiction = _validate_jurisdiction(jurisdiction)
    filing_status = _validate_filing_status(filing_status)
    with _connect(db_path) as conn:
        return _fetch_schedule(conn, year, jurisdiction, filing_status)


def upsert_tax_schedule(
    db_path: Path | str,
    year: int,
    jurisdiction: str,
    filing_status: str,
    *,
    brackets: list | None | _Unset = UNSET,
    standard_deduction: float | None | _Unset = UNSET,
) -> str:
    """Merge fields into one schedule row. Returns 'created'/'updated'/'noop'.

    Merge rather than replace: the two fields are edited independently in the
    UI, so passing only one must not blank the other. Passing an explicit
    ``None`` *does* blank it — that is the per-field revert to the bundled
    value, which is why the default is :data:`UNSET` rather than ``None``.
    """
    init_db(db_path)
    jurisdiction = _validate_jurisdiction(jurisdiction)
    filing_status = _validate_filing_status(filing_status)
    with _connect(db_path) as conn:
        existing = _fetch_schedule(conn, year, jurisdiction, filing_status)
        merged_brackets = (
            existing["brackets"] if existing else None
        ) if isinstance(brackets, _Unset) else brackets
        merged_std = (
            existing["standard_deduction"] if existing else None
        ) if isinstance(standard_deduction, _Unset) else standard_deduction
        _write_schedule(
            conn, year, jurisdiction, filing_status, merged_brackets, merged_std,
        )
        if existing is None:
            return "created" if (merged_brackets is not None
                                 or merged_std is not None) else "noop"
        changed = (
            merged_brackets != existing["brackets"]
            or merged_std != existing["standard_deduction"]
        )
        return "updated" if changed else "noop"


def delete_tax_schedule(
    db_path: Path | str, year: int, jurisdiction: str, filing_status: str,
) -> bool:
    """Drop an override, reverting that field set to the bundled values."""
    init_db(db_path)
    jurisdiction = _validate_jurisdiction(jurisdiction)
    filing_status = _validate_filing_status(filing_status)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM tax_schedules "
            "WHERE tax_year = ? AND jurisdiction = ? AND filing_status = ?",
            (year, jurisdiction, filing_status),
        )
        return cur.rowcount > 0


_TAX_SCHEDULES_MIGRATION_MARKER = "tax_schedules_migrated_v1"


def migrate_tax_schedules(db_path: Path | str) -> int:
    """Fold the legacy year-keyed bracket columns into ``tax_schedules``.

    One-time and markered. The legacy rows never recorded a filing status, so
    they are filed under the *configured* one — the honest reading of data that
    never had the dimension. ``INSERT OR IGNORE`` on top of the marker means a
    re-run cannot clobber an edit the user made after the first pass.

    Returns the number of rows written.
    """
    init_db(db_path)
    if get_meta(db_path, _TAX_SCHEDULES_MIGRATION_MARKER):
        return 0

    with _connect(db_path) as conn:
        status = _kv_all(conn, "tax_settings").get("filing_status", "mfj")
        if status not in FILING_STATUSES:
            status = "mfj"
        written = 0
        for row in conn.execute("SELECT * FROM tax_year_rates").fetchall():
            year = row["tax_year"]
            legacy = (
                (FEDERAL_JURISDICTION,
                 row["federal_brackets_json"], row["federal_standard_deduction"]),
                ("CA", row["ca_brackets_json"], row["ca_standard_deduction"]),
            )
            for jurisdiction, brackets_json, std_ded in legacy:
                if not brackets_json and std_ded is None:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO tax_schedules("
                    "  tax_year, jurisdiction, filing_status,"
                    "  brackets_json, standard_deduction"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (year, jurisdiction, status, brackets_json, std_ded),
                )
                written += cur.rowcount
    set_meta(db_path, _TAX_SCHEDULES_MIGRATION_MARKER, "1")
    return written


_TAX_EARNERS_MIGRATION_MARKER = "tax_earners_migrated_v1"
# The taxes page's old copy of the W-2 and payment inputs, in `kv_store`.
_LEGACY_TAX_INPUTS_KEY = "tax_inputs"


def _has_kv_store(conn: sqlite3.Connection) -> bool:
    # `kv_store` is money.db's tracking schema, not this module's.
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kv_store'",
    ).fetchone() is not None


def _legacy_tax_inputs(conn: sqlite3.Connection) -> dict | None:
    """The page's saved inputs, {} when there are none, None when unreadable."""
    if not _has_kv_store(conn):
        return {}
    row = conn.execute(
        "SELECT value FROM kv_store WHERE key = ?", (_LEGACY_TAX_INPUTS_KEY,),
    ).fetchone()
    if row is None:
        return {}
    try:
        saved = json.loads(row["value"])
    except (TypeError, ValueError):
        return None
    return saved if isinstance(saved, dict) else None


def migrate_tax_earners(db_path: Path | str) -> bool:
    """Move the one stored W-2 and the page's saved inputs into per-spouse keys.

    One-time and markered. Before this, the W-2 and the estimated payments
    lived twice, as `tax_settings` keys and as the taxes page's `tax_inputs`
    row in `kv_store`, the page's copy winning per field, and the estimate
    took the W-2 to be the spouse's on a joint return. Each figure is resolved
    that way, then filed under the spouse on `mfj` and under you otherwise, so
    no estimate moves. The `tax_inputs` row is deleted.

    A saved input that is unreadable, or a value in it the validators would
    refuse, is passed over for the `tax_settings` value, with one WARNING
    naming the database and never the contents. Returns True when it ran.
    """
    init_db(db_path)
    if get_meta(db_path, _TAX_EARNERS_MIGRATION_MARKER):
        return False

    with _connect(db_path) as conn:
        # Held to the commit, so a second process running this at once waits
        # and then sees the marker rather than moving already-moved figures.
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM schema_meta WHERE key = ?", (_TAX_EARNERS_MIGRATION_MARKER,),
        ).fetchone():
            return False

        settings = _kv_all(conn, "tax_settings")
        status = settings.get("filing_status", "mfj")
        if status not in FILING_STATUSES:
            status = "mfj"
        saved = _legacy_tax_inputs(conn)
        passed_over = saved is None
        saved = saved or {}

        def legacy(saved_key: str, settings_key: str | None, default: Any) -> Any:
            nonlocal passed_over
            value = saved.get(saved_key)
            if saved_key == "w2_months":
                value = _legacy_w2_months(value)
            if value is not None:
                usable = (
                    _usable_w2_months(value) if saved_key == "w2_months"
                    else _usable_tax_amount(value)
                )
                if usable:
                    return value
                passed_over = True
            if settings_key is not None and settings.get(settings_key) is not None:
                return settings[settings_key]
            return default

        w2 = {
            "wages": legacy("w2_income", "w2.income", 0),
            "federal_withholding": legacy(
                "w2_federal_withholding", "w2.federal_withholding", 0,
            ),
            "state_withholding": legacy("w2_state_withholding", "w2.state_withholding", 0),
            "w2_months": legacy("w2_months", None, 12),
        }
        federal_paid = legacy("federal_estimated_paid", "estimated_payments.federal", 0)
        state_paid = legacy("state_estimated_paid", "estimated_payments.state", 0)

        who = "spouse" if status == "mfj" else "you"
        if who == "spouse":
            for key in _earner_keys("you").values():
                _kv_delete(conn, "tax_settings", key)
        keys = _earner_keys(who)
        for field, value in w2.items():
            _store_tax_scalar(conn, keys[field], value)
        _store_tax_scalar(conn, "estimated_payments.federal", federal_paid)
        _store_tax_scalar(conn, "estimated_payments.state", state_paid)

        if _has_kv_store(conn):
            conn.execute("DELETE FROM kv_store WHERE key = ?", (_LEGACY_TAX_INPUTS_KEY,))
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES (?, '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (_TAX_EARNERS_MIGRATION_MARKER,),
        )
    if passed_over:
        logger.warning(
            "money_tax_inputs_passed_over db=%s: the taxes page's saved inputs "
            "were unreadable or held an unusable value; the settings were used",
            db_path,
        )
    return True


def _tax_scalar(cfg: TaxConfig, key: str) -> Any:
    if key == "filing_status":
        return cfg.filing_status
    if key == "tax_year":
        return cfg.tax_year
    if key == "state":
        return cfg.state
    if key in _EARNER_KEY_FIELDS:
        who, field = _EARNER_KEY_FIELDS[key]
        return getattr(getattr(cfg, who), field)
    if key == "estimated_payments.federal":
        return cfg.federal_estimated_paid
    if key == "estimated_payments.state":
        return cfg.state_estimated_paid
    if key == "options.enable_qbi_deduction":
        return cfg.enable_qbi_deduction
    if key == "safe_harbor.prior_year_federal_tax":
        return cfg.prior_year_federal_tax
    if key == "safe_harbor.prior_year_state_tax":
        return cfg.prior_year_state_tax
    if key == "safe_harbor.prior_year_agi":
        return cfg.prior_year_agi
    if key == "safe_harbor.prior_year_state_agi":
        return cfg.prior_year_state_agi
    return None


def _merge_year_rates(
    conn: sqlite3.Connection, year: int, cfg: TaxConfig,
) -> None:
    """Set whichever payroll scalars are present; never clear one that is None.

    The year-keyed counterpart of :func:`_merge_schedule`, for the importers:
    a TOML naming one payroll figure leaves the year's other overrides alone.
    Clearing one is :func:`upsert_tax_year_rates`' job. Deliberately does not
    touch the legacy bracket/deduction columns — those are read once by
    `migrate_tax_schedules` and never written again, since they lack the
    filing-status dimension the values actually have.
    """
    if all(v is None for v in (
        cfg.ss_wage_base, cfg.ss_rate, cfg.medicare_rate, cfg.se_taxable_fraction,
    )):
        return
    conn.execute(
        """
        INSERT INTO tax_year_rates(
            tax_year, ss_wage_base, ss_rate, medicare_rate, se_taxable_fraction
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(tax_year) DO UPDATE SET
            ss_wage_base = COALESCE(excluded.ss_wage_base, ss_wage_base),
            ss_rate = COALESCE(excluded.ss_rate, ss_rate),
            medicare_rate = COALESCE(excluded.medicare_rate, medicare_rate),
            se_taxable_fraction = COALESCE(
                excluded.se_taxable_fraction, se_taxable_fraction
            )
        """,
        (year, cfg.ss_wage_base, cfg.ss_rate, cfg.medicare_rate,
         cfg.se_taxable_fraction),
    )


def _check_tax_pattern_kind(kind: str) -> None:
    if kind not in ("se_income", "se_expense"):
        raise ValueError(f"unknown pattern kind: {kind}")


def validate_tax_patterns(kind: str, patterns: list[str]) -> None:
    """Refuse a pattern that would match nothing or misstate SE income.

    A failed ledger query reads as zero income on the estimate rather than as
    an error, so a bad pattern has to stop here. A pattern is compiled alone as
    well as wrapped, since ``a)|(b`` only compiles wrapped, where it would close
    the group the query anchors it with.
    """
    _check_tax_pattern_kind(kind)
    if not isinstance(patterns, list) or not patterns:
        raise ValueError(f"{kind} must contain at least one non-empty pattern")
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError(f"{kind} must contain only non-empty strings")
        if pattern != pattern.strip() or "\x00" in pattern:
            raise ValueError(f"{kind} patterns must not have surrounding whitespace or a null byte")
        try:
            re.compile(pattern)
            anchored = re.compile(f"^(?:{pattern})")
        except re.error as exc:
            raise ValueError(f"{kind} contains an invalid regular expression") from exc
        # One that matches nothing at all matches every account too.
        if anchored.match(""):
            raise ValueError(f"{kind} contains a pattern that matches every account")


def add_tax_pattern(db_path: Path | str, kind: str, pattern: str) -> str:
    """Add an SE account pattern. Returns 'created' or 'noop'."""
    validate_tax_patterns(kind, [pattern])
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO tax_account_patterns(kind, pattern) "
            "VALUES (?, ?)",
            (kind, pattern),
        )
        return "created" if cur.rowcount > 0 else "noop"


def remove_tax_pattern(db_path: Path | str, kind: str, pattern: str) -> bool:
    # Only the kind: a bad pattern already stored has to stay removable.
    _check_tax_pattern_kind(kind)
    init_db(db_path)
    with _connect(db_path) as conn:
        # Hold the writer lock across the count and deletion.
        conn.execute("BEGIN IMMEDIATE")
        patterns = [row["pattern"] for row in conn.execute(
            "SELECT pattern FROM tax_account_patterns WHERE kind = ?", (kind,),
        ).fetchall()]
        if pattern not in patterns:
            return False
        if len(patterns) == 1:
            raise ValueError(f"cannot remove the last {kind} pattern; add its replacement first")
        conn.execute(
            "DELETE FROM tax_account_patterns WHERE kind = ? AND pattern = ?",
            (kind, pattern),
        )
        return True


def replace_tax_patterns(
    db_path: Path | str, kind_to_patterns: dict[str, list[str]],
) -> None:
    """Replace-all per kind. Keys not present are left untouched."""
    for kind, patterns in kind_to_patterns.items():
        validate_tax_patterns(kind, patterns)
    init_db(db_path)
    with _connect(db_path) as conn:
        for kind, patterns in kind_to_patterns.items():
            conn.execute(
                "DELETE FROM tax_account_patterns WHERE kind = ?", (kind,),
            )
            for p in patterns:
                conn.execute(
                    "INSERT OR IGNORE INTO tax_account_patterns(kind, pattern) "
                    "VALUES (?, ?)", (kind, p),
                )


def list_tax_patterns(db_path: Path | str) -> dict[str, list[str]]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT kind, pattern FROM tax_account_patterns ORDER BY kind, pattern"
        ).fetchall()
    out: dict[str, list[str]] = {"se_income": [], "se_expense": []}
    for row in rows:
        out.setdefault(row["kind"], []).append(row["pattern"])
    return out


def list_tax_year_rates(db_path: Path | str) -> list[dict]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM tax_year_rates ORDER BY tax_year"
        ).fetchall()
    out = []
    for row in rows:
        out.append({
            "tax_year": row["tax_year"],
            "ss_wage_base": row["ss_wage_base"],
            "ss_rate": row["ss_rate"],
            "medicare_rate": row["medicare_rate"],
            "se_taxable_fraction": row["se_taxable_fraction"],
            "federal_standard_deduction": row["federal_standard_deduction"],
            "ca_standard_deduction": row["ca_standard_deduction"],
            "federal_brackets": (
                json.loads(row["federal_brackets_json"])
                if row["federal_brackets_json"] else None
            ),
            "ca_brackets": (
                json.loads(row["ca_brackets_json"])
                if row["ca_brackets_json"] else None
            ),
        })
    return out


def upsert_tax_year_rates(db_path: Path | str, year: int, **fields: Any) -> str:
    """Upsert a single ``tax_year_rates`` row. Returns 'created'/'updated'/'noop'.

    An omitted field is left alone; an explicit ``None`` clears it, matching
    :func:`upsert_tax_schedule`. The four legacy bracket/deduction fields are
    still accepted and still written, but nothing reads them any more — see
    :func:`migrate_tax_schedules`.
    """
    init_db(db_path)
    allowed = {
        "ss_wage_base", "ss_rate", "medicare_rate", "se_taxable_fraction",
        "federal_standard_deduction", "ca_standard_deduction",
        "federal_brackets", "ca_brackets",
    }
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"unknown tax_year_rates fields: {sorted(bad)}")
    with _connect(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM tax_year_rates WHERE tax_year = ?", (year,),
        ).fetchone()
        merged: dict[str, Any] = {k: None for k in allowed}
        if existing is not None:
            for k in allowed:
                if k in ("federal_brackets", "ca_brackets"):
                    merged[k] = (
                        json.loads(existing[f"{k}_json"])
                        if existing[f"{k}_json"] else None
                    )
                else:
                    merged[k] = existing[k]
        before = dict(merged)
        for k, v in fields.items():
            # An explicit None clears the override, the way it does for a
            # schedule. Skipping it made a payroll override unclearable — the
            # settings page has no Revert for these fields, so an entered wage
            # base could never be returned to the shipped one.
            if isinstance(v, _Unset):
                continue
            merged[k] = v
        fed_brackets_json = (
            json.dumps([list(b) for b in merged["federal_brackets"]])
            if merged["federal_brackets"] is not None else None
        )
        ca_brackets_json = (
            json.dumps([list(b) for b in merged["ca_brackets"]])
            if merged["ca_brackets"] is not None else None
        )
        conn.execute(
            """
            INSERT INTO tax_year_rates(
                tax_year, ss_wage_base, ss_rate, medicare_rate, se_taxable_fraction,
                federal_standard_deduction, ca_standard_deduction,
                federal_brackets_json, ca_brackets_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(tax_year) DO UPDATE SET
                ss_wage_base = excluded.ss_wage_base,
                ss_rate = excluded.ss_rate,
                medicare_rate = excluded.medicare_rate,
                se_taxable_fraction = excluded.se_taxable_fraction,
                federal_standard_deduction = excluded.federal_standard_deduction,
                ca_standard_deduction = excluded.ca_standard_deduction,
                federal_brackets_json = excluded.federal_brackets_json,
                ca_brackets_json = excluded.ca_brackets_json
            """,
            (year, merged["ss_wage_base"], merged["ss_rate"],
             merged["medicare_rate"], merged["se_taxable_fraction"],
             merged["federal_standard_deduction"], merged["ca_standard_deduction"],
             fed_brackets_json, ca_brackets_json),
        )
    if existing is None:
        return "created"
    return "noop" if before == merged else "updated"


def delete_tax_year_rates(db_path: Path | str, year: int) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM tax_year_rates WHERE tax_year = ?", (year,),
        )
        return cur.rowcount > 0


# =============================================================================
# Monarch
# =============================================================================


def monarch_config_from_toml_dict(
    data: dict, secrets: dict | None = None,
) -> MonarchConfig:
    """Hydrate :class:`MonarchConfig` from a parsed TOML dict.

    ``secrets`` is the optional credentials overlay (typically pulled from
    the encrypted ``secrets`` table).
    """
    monarch = data.get("monarch", {}) or {}
    secret_creds = (secrets or {}).get("monarch", {}) or {}
    credentials = MonarchCredentials(
        session_id=(
            secret_creds.get("session_id") or monarch.get("session_id")
        ),
        csrftoken=(
            secret_creds.get("csrftoken") or monarch.get("csrftoken")
        ),
    )

    sync_data = monarch.get("sync", {}) or {}
    sync = MonarchSyncSettings(
        lookback_days=sync_data.get("lookback_days", 30),
        default_account=sync_data.get(
            "default_account", "Assets:Bank:Checking",
        ),
        recategorize_account=sync_data.get(
            "recategorize_account", "Expenses:Personal-Expense",
        ),
    )

    accounts = dict(monarch.get("accounts") or {})
    categories = dict(monarch.get("categories") or {})
    tags_data = monarch.get("tags", {}) or {}
    tags = MonarchTagFilters(
        include=list(tags_data.get("include", []) or []),
        exclude=list(tags_data.get("exclude", []) or []),
    )

    profiles: list[MonarchProfile] = []
    for name, raw in (monarch.get("profiles") or {}).items():
        profile_sync_data = raw.get("sync", {}) or {}
        profile_sync = MonarchSyncSettings(
            lookback_days=profile_sync_data.get(
                "lookback_days", raw.get("lookback_days", sync.lookback_days),
            ),
            default_account=raw.get(
                "default_account",
                profile_sync_data.get("default_account", sync.default_account),
            ),
            recategorize_account=raw.get(
                "recategorize_account",
                profile_sync_data.get(
                    "recategorize_account", sync.recategorize_account,
                ),
            ),
        )
        profile_tags_data = raw.get("tags", {}) or {}
        profile_tags = MonarchTagFilters(
            include=list(profile_tags_data.get("include", []) or []),
            exclude=list(profile_tags_data.get("exclude", []) or []),
        )
        profile_accounts = raw.get("accounts")
        profile_accounts = dict(profile_accounts) if profile_accounts else dict(accounts)
        profile_categories = raw.get("categories")
        profile_categories = (
            dict(profile_categories) if profile_categories else dict(categories)
        )
        profiles.append(MonarchProfile(
            name=name,
            ledger=raw.get("ledger", name),
            sync=profile_sync,
            accounts=profile_accounts,
            categories=profile_categories,
            tags=profile_tags,
        ))

    return MonarchConfig(
        credentials=credentials,
        sync=sync,
        accounts=accounts,
        categories=categories,
        tags=tags,
        profiles=profiles,
    )


def monarch_to_toml_dict(cfg: MonarchConfig) -> dict:
    """Render :class:`MonarchConfig` back to a TOML-shaped dict.

    Credentials are intentionally omitted — they live in the encrypted
    ``secrets`` table.
    """
    monarch: dict[str, Any] = {}
    sync = {
        "lookback_days": cfg.sync.lookback_days,
        "default_account": cfg.sync.default_account,
        "recategorize_account": cfg.sync.recategorize_account,
    }
    monarch["sync"] = sync

    if cfg.accounts:
        monarch["accounts"] = dict(sorted(cfg.accounts.items()))
    if cfg.categories:
        monarch["categories"] = dict(sorted(cfg.categories.items()))
    if cfg.tags.include or cfg.tags.exclude:
        tags: dict[str, Any] = {}
        if cfg.tags.include:
            tags["include"] = list(cfg.tags.include)
        if cfg.tags.exclude:
            tags["exclude"] = list(cfg.tags.exclude)
        monarch["tags"] = tags

    if cfg.profiles:
        profiles: dict[str, Any] = {}
        for p in sorted(cfg.profiles, key=lambda x: x.name):
            entry: dict[str, Any] = {"ledger": p.ledger}
            if p.sync.lookback_days != cfg.sync.lookback_days:
                entry["lookback_days"] = p.sync.lookback_days
            if p.sync.default_account != cfg.sync.default_account:
                entry["default_account"] = p.sync.default_account
            if p.sync.recategorize_account != cfg.sync.recategorize_account:
                entry["recategorize_account"] = p.sync.recategorize_account
            if p.accounts and p.accounts != cfg.accounts:
                entry["accounts"] = dict(sorted(p.accounts.items()))
            if p.categories and p.categories != cfg.categories:
                entry["categories"] = dict(sorted(p.categories.items()))
            if p.tags.include or p.tags.exclude:
                ptags: dict[str, Any] = {}
                if p.tags.include:
                    ptags["include"] = list(p.tags.include)
                if p.tags.exclude:
                    ptags["exclude"] = list(p.tags.exclude)
                entry["tags"] = ptags
            profiles[p.name] = entry
        monarch["profiles"] = profiles

    return {"monarch": monarch}


def load_monarch(
    db_path: Path | str, secrets: dict | None = None,
) -> MonarchConfig:
    """Load :class:`MonarchConfig` from the DB.

    ``secrets`` overlays credentials onto the loaded config.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        scalars = _kv_all(conn, "monarch_settings")
        sync = MonarchSyncSettings(
            lookback_days=scalars.get("sync.lookback_days", 30),
            default_account=scalars.get(
                "sync.default_account", "Assets:Bank:Checking",
            ),
            recategorize_account=scalars.get(
                "sync.recategorize_account", "Expenses:Personal-Expense",
            ),
        )

        global_accounts = _load_account_map(conn, GLOBAL_PROFILE_ID)
        global_categories = _load_category_map(conn, GLOBAL_PROFILE_ID)
        global_tags = _load_tag_filters(conn, GLOBAL_PROFILE_ID)

        profiles: list[MonarchProfile] = []
        rows = conn.execute(
            "SELECT * FROM monarch_profiles WHERE id != ? ORDER BY name",
            (GLOBAL_PROFILE_ID,),
        ).fetchall()
        for row in rows:
            pid = row["id"]
            psync = MonarchSyncSettings(
                lookback_days=row["lookback_days"] if row["lookback_days"] is not None
                else sync.lookback_days,
                default_account=row["default_account"] or sync.default_account,
                recategorize_account=row["recategorize_account"] or sync.recategorize_account,
            )
            paccounts = _load_account_map(conn, pid) or dict(global_accounts)
            pcategories = _load_category_map(conn, pid) or dict(global_categories)
            ptags = _load_tag_filters(conn, pid)
            profiles.append(MonarchProfile(
                name=row["name"],
                ledger=row["ledger"],
                sync=psync,
                accounts=paccounts,
                categories=pcategories,
                tags=ptags,
            ))

    secret_creds = (secrets or {}).get("monarch", {}) or {}
    credentials = MonarchCredentials(
        session_id=secret_creds.get("session_id"),
        csrftoken=secret_creds.get("csrftoken"),
    )

    return MonarchConfig(
        credentials=credentials,
        sync=sync,
        accounts=global_accounts,
        categories=global_categories,
        tags=global_tags,
        profiles=profiles,
    )


def _load_account_map(conn: sqlite3.Connection, profile_id: int) -> dict[str, str]:
    """The account map for one profile, as a view over the rules; empty with no scope."""
    scope = _rule_scope(conn, profile_id)
    if scope is None:
        return {}
    return _map_view(conn, scope, "account", "contra_account")


def _load_category_map(conn: sqlite3.Connection, profile_id: int) -> dict[str, str]:
    """The category map for one profile, as a view over the rules; empty with no scope."""
    scope = _rule_scope(conn, profile_id)
    if scope is None:
        return {}
    return _map_view(conn, scope, "category", "posting_account")


def _include_tags(conn: sqlite3.Connection, profile_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT tag FROM monarch_tag_filters WHERE profile_id = ? AND kind = ? "
        "ORDER BY tag",
        (profile_id, "include"),
    ).fetchall()
    return [r["tag"] for r in rows]


def _load_tag_filters(conn: sqlite3.Connection, profile_id: int) -> MonarchTagFilters:
    """Include from `monarch_tag_filters`, exclude from the rules.

    The two halves live apart on purpose. An exclude tag translates exactly to
    a `skip` rule, which is the general form and covers more; an include list
    is a gate over the whole set — *if any are configured, the row must carry
    one* — so a rule expressing it would mean something different depending on
    whether its siblings existed, and deleting the last one would silently
    change every other rule's behaviour.
    """
    scope = _rule_scope(conn, profile_id)
    return MonarchTagFilters(
        include=_include_tags(conn, profile_id),
        exclude=_tag_skip_view(conn, scope) if scope is not None else [],
    )


def save_monarch(
    db_path: Path | str,
    cfg: MonarchConfig,
    *,
    replace_collections: bool = True,
) -> None:
    """Save :class:`MonarchConfig` to the DB.

    Credentials are NOT persisted here — they belong to the encrypted
    ``secrets`` table managed by :mod:`istota.credentials.store`.

    **Two profiles bound to one ledger share one rule scope**, and that is the
    one shape this cannot round-trip. Their maps used to be `profile_id`-keyed
    and independent; a rule carries a ledger, so the two are written into the
    same scope and a key they disagree about has one answer. Writing them in
    turn would be worse than lossy — each `clear=True` pass deletes what the
    previous profile just wrote, so the *whole* of the first profile's map
    disappears — so they are merged first and the earlier profile wins a
    contested key, which is the rule `_migrate_insert_rule` already applies to
    the same contradiction.
    """
    _check_profile_accounts({
        "default_account": cfg.sync.default_account,
        "recategorize_account": cfg.sync.recategorize_account,
    }, allow_empty=False)
    init_db(db_path)
    with _connect(db_path) as conn:
        # After the conversion a map entry for a converted name would be a
        # `book` rule beating its category; other names still import.
        _refuse_converted_category_map(
            conn, [cfg.categories, *(p.categories for p in cfg.profiles)],
        )
        _refuse_name_keyed_account_map(conn, [
            key for mapping in [cfg.accounts, *(p.accounts for p in cfg.profiles)]
            for key in (mapping or {})
        ])
        _kv_set(conn, "monarch_settings",
                "sync.lookback_days", cfg.sync.lookback_days)
        _kv_set(conn, "monarch_settings",
                "sync.default_account", cfg.sync.default_account)
        _kv_set(conn, "monarch_settings",
                "sync.recategorize_account", cfg.sync.recategorize_account)

        if replace_collections:
            # Cascade clears the profiles' include tags.
            conn.execute(
                "DELETE FROM monarch_tag_filters WHERE profile_id = ?",
                (GLOBAL_PROFILE_ID,),
            )
            conn.execute(
                "DELETE FROM monarch_profiles WHERE id != ?",
                (GLOBAL_PROFILE_ID,),
            )
            # Rules carry a ledger, not a profile id, so the FK cascade above
            # does not reach them: a profile this config drops would otherwise
            # leave its map behind in a scope nothing owns.
            _clear_all_map_views(conn)

        _replace_account_map(conn, GLOBAL_PROFILE_ID, cfg.accounts, clear=False)
        _replace_category_map(conn, GLOBAL_PROFILE_ID, cfg.categories, clear=False)
        _replace_tag_filters(conn, GLOBAL_PROFILE_ID, cfg.tags, clear=False)

        # One pass to create the rows, so every profile has an id and a scope
        # before anything is written against it.
        pids = [(p, _upsert_profile_row(conn, p, cfg.sync)) for p in cfg.profiles]

        merged: dict[str, tuple[dict[str, str], dict[str, str], list[str]]] = {}
        for p, pid in pids:
            # The include list is per-profile whatever the scope, so it is
            # written here rather than folded into the merge.
            _replace_tag_filters(
                conn, pid, MonarchTagFilters(include=p.tags.include, exclude=[]),
                clear=True,
            )
            scope = _rule_scope(conn, pid)
            if scope is None:
                if p.accounts or p.categories or p.tags.exclude:
                    _require_rule_scope(conn, pid)
                continue
            accounts, categories, excludes = merged.setdefault(scope, ({}, {}, []))
            for key, value in (p.accounts or {}).items():
                accounts.setdefault(key, value)
            for key, value in (p.categories or {}).items():
                categories.setdefault(key, value)
            for tag in (p.tags.exclude or []):
                if tag not in excludes:
                    excludes.append(tag)

        for scope, (accounts, categories, excludes) in merged.items():
            for key, value in accounts.items():
                _check_map_key("account-map", key)
                _check_map_account("account-map", key, value)
            for key, value in categories.items():
                _check_map_key("category-map", key)
                _check_map_account("category-map", key, value)
            for tag in excludes:
                _check_map_key("tag-filter", tag)
            _sync_map_rules(
                conn, ledger=scope, view="account", mapping=accounts,
                origin="user",
            )
            _sync_map_rules(
                conn, ledger=scope, view="category", mapping=categories,
                origin="user",
            )
            _sync_tag_skip_rules(conn, scope, excludes, clear=True)


_SYNC_SCALARS = ("lookback_days", "default_account", "recategorize_account")


def set_monarch_sync(db_path: Path | str, **fields: Any) -> dict:
    """Write only the global sync settings the caller named.

    `save_monarch` takes a whole `MonarchConfig` and so validates the whole
    record, which is right for an import and wrong for an edit: this module's
    rule is that only the fields a caller actually passes are checked, or an
    existing non-conforming row makes everything around it uneditable.
    """
    unknown = set(fields) - set(_SYNC_SCALARS)
    if unknown:
        raise ValueError(f"unknown sync settings: {sorted(unknown)}")
    _check_profile_accounts(fields, allow_empty=False)
    init_db(db_path)
    with _connect(db_path) as conn:
        for name in _SYNC_SCALARS:
            if name in fields:
                _kv_set(conn, "monarch_settings", f"sync.{name}", fields[name])
    return dict(fields)


# `profiles`: the legacy sync books each profile's ledger straight from Monarch.
# `store`: Monarch feeds the transaction store (`money/monarch_intake.py`).
# The switch and a store sync write `store`, and nothing writes `profiles` back.
INTAKE_MODES = ("profiles", "store")


def _intake_mode(conn: sqlite3.Connection) -> str:
    """The stored mode, else the one this database starts in.

    A database with no Monarch profile and nothing the legacy sync booked
    starts in `store`, so a new user never meets the profiles; one with either
    stays on `profiles` until the switch. This decides which sync runs. The
    write guards read `_store_mode`, which is true only once the first store
    sync writes `store` down (`record_store_intake`); until then a profile
    still takes the user back to the legacy sync.
    """
    mode = _kv_get(conn, "monarch_settings", "intake_mode")
    if mode in INTAKE_MODES:
        return mode
    profile = conn.execute(
        "SELECT 1 FROM monarch_profiles WHERE id != ? LIMIT 1", (GLOBAL_PROFILE_ID,),
    ).fetchone()
    if profile is not None:
        return "profiles"
    if _has_table(conn, "monarch_synced_transactions") and conn.execute(
        "SELECT 1 FROM monarch_synced_transactions LIMIT 1",
    ).fetchone() is not None:
        return "profiles"
    return "store"


def monarch_intake_mode(db_path: Path | str) -> str:
    """Which path a Monarch sync takes for this user (`_intake_mode`)."""
    init_db(db_path)
    with _connect(db_path) as conn:
        return _intake_mode(conn)


def record_store_intake(
    db_path: Path | str, accounts: Iterable[tuple[str, str]] = (),
) -> str:
    """Write `store` down for a database that starts in it, before a store sync
    stores anything.

    Answers `written` (this call wrote it), `stored` (it was already) or
    `refused` (the database does not start in `store`: a profile or a legacy
    booking arrived since the caller looked, and the store must not book).
    A write settles the account rules in the same transaction, as the switch
    does, with `accounts` (the fetch's `(id, name)` pairs) among the known
    ids, so a display name saved before the first sync resolves in time for
    that sync's own rows.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        stored = _kv_get(conn, "monarch_settings", "intake_mode")
        if stored == "store":
            return "stored"
        if stored in INTAKE_MODES or _intake_mode(conn) != "store":
            return "refused"
        _kv_set(conn, "monarch_settings", "intake_mode", "store")
        if _rules_v2_migrated(conn):
            _settle_store_account_rules(conn, accounts)
        return "written"


def _upsert_profile_row(
    conn: sqlite3.Connection,
    p: MonarchProfile,
    global_sync: MonarchSyncSettings,
) -> int:
    _check_profile_accounts({
        "default_account": p.sync.default_account,
        "recategorize_account": p.sync.recategorize_account,
    })
    lookback = (
        p.sync.lookback_days
        if p.sync.lookback_days != global_sync.lookback_days
        else None
    )
    default_acc = (
        p.sync.default_account
        if p.sync.default_account != global_sync.default_account
        else None
    )
    recat_acc = (
        p.sync.recategorize_account
        if p.sync.recategorize_account != global_sync.recategorize_account
        else None
    )
    conn.execute(
        """
        INSERT INTO monarch_profiles(
            name, ledger, lookback_days, default_account, recategorize_account
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            ledger = excluded.ledger,
            lookback_days = excluded.lookback_days,
            default_account = excluded.default_account,
            recategorize_account = excluded.recategorize_account
        """,
        (p.name, p.ledger, lookback, default_acc, recat_acc),
    )
    row = conn.execute(
        "SELECT id FROM monarch_profiles WHERE name = ?", (p.name,),
    ).fetchone()
    return row["id"]


# view name -> the label a refused key or account is reported under
_MAP_KINDS = {"account": "account-map", "category": "category-map"}


def _replace_map(
    conn: sqlite3.Connection, profile_id: int, view: str,
    mapping: dict[str, str], *, clear: bool,
) -> None:
    """Write one dict view. `clear=False` merges, as the old upsert did.

    With no rule scope there is nothing to write into: an empty map is a
    no-op, anything else is refused (`_require_rule_scope`).
    """
    kind = _MAP_KINDS[view]
    for key, value in (mapping or {}).items():
        _check_map_account(kind, key, value)
    scope = _rule_scope(conn, profile_id)
    if scope is None:
        if mapping:
            _require_rule_scope(conn, profile_id)
        return
    for key in (mapping or {}):
        _check_map_key(kind, key)
    field, action = _MAP_VIEWS[view]
    effective = dict(mapping or {})
    if not clear:
        effective = {**_map_view(conn, scope, field, action), **effective}
    _sync_map_rules(
        conn, ledger=scope, view=view, mapping=effective, origin="user",
    )


def _replace_account_map(
    conn: sqlite3.Connection, profile_id: int, mapping: dict[str, str], *, clear: bool,
) -> None:
    _replace_map(conn, profile_id, "account", mapping, clear=clear)


def _replace_category_map(
    conn: sqlite3.Connection, profile_id: int, mapping: dict[str, str], *, clear: bool,
) -> None:
    _replace_map(conn, profile_id, "category", mapping, clear=clear)


def _replace_tag_filters(
    conn: sqlite3.Connection, profile_id: int, tags: MonarchTagFilters, *, clear: bool,
) -> None:
    if clear:
        conn.execute(
            "DELETE FROM monarch_tag_filters WHERE profile_id = ? AND kind = ?",
            (profile_id, "include"),
        )
    for tag in (tags.include or []):
        conn.execute(
            "INSERT OR IGNORE INTO monarch_tag_filters("
            "profile_id, kind, tag) VALUES (?, ?, ?)",
            (profile_id, "include", tag),
        )
    scope = _rule_scope(conn, profile_id)
    if scope is None:
        if tags.exclude:
            _require_rule_scope(conn, profile_id)
        return
    for tag in (tags.exclude or []):
        _check_map_key("tag-filter", tag)
    _sync_tag_skip_rules(conn, scope, list(tags.exclude or []), clear=clear)


# Granular monarch ops ---------------------------------------------------------


def _resolve_profile_id(conn: sqlite3.Connection, name: str | None) -> int:
    if name is None:
        return GLOBAL_PROFILE_ID
    row = conn.execute(
        "SELECT id FROM monarch_profiles WHERE name = ?", (name,),
    ).fetchone()
    if row is None:
        raise ValueError(f"unknown monarch profile: {name}")
    return row["id"]


def list_monarch_profiles(db_path: Path | str) -> list[dict]:
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, name, ledger, lookback_days, default_account, "
            "recategorize_account FROM monarch_profiles "
            "WHERE id != ? ORDER BY name", (GLOBAL_PROFILE_ID,),
        ).fetchall()
    return [dict(r) for r in rows]


def check_monarch_profile_name(name: str) -> None:
    """Refuse a name the profile routes and views cannot address.

    `__global__` is the hidden global row, and `global` is how the map and
    tag-filter routes spell the global scope, so a profile by either name
    would write the global settings or have maps nothing can read back.
    """
    _refuse_reserved_profile_name(name)
    _check_key("monarch profile", name)


def _refuse_reserved_profile_name(name: str) -> None:
    if (name or "").lower() in ("global", "__global__"):
        raise ValueError(f"profile name {name!r} is reserved for the global settings")


def upsert_monarch_profile(
    db_path: Path | str, name: str, *, create_only: bool = False, **fields: Any,
) -> tuple[dict, str]:
    """Upsert a monarch profile. ``ledger`` required for create.

    The key rule applies only on create, so a profile made before it keeps
    working; a reserved name is refused on update as well.
    """
    _refuse_reserved_profile_name(name)
    _check_profile_accounts(fields)
    init_db(db_path)
    with _connect(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM monarch_profiles WHERE name = ?", (name,),
        ).fetchone()
        if existing is not None and create_only:
            raise KeyExistsError(f"profile '{name}' already exists")
        if existing is None:
            check_monarch_profile_name(name)
            ledger = fields.get("ledger")
            if not ledger:
                raise ValueError(f"creating profile '{name}' requires --ledger")
            conn.execute(
                "INSERT INTO monarch_profiles(name, ledger, lookback_days, "
                "default_account, recategorize_account) VALUES (?, ?, ?, ?, ?)",
                (name, ledger,
                 fields.get("lookback_days"),
                 fields.get("default_account"),
                 fields.get("recategorize_account")),
            )
            new_row = conn.execute(
                "SELECT * FROM monarch_profiles WHERE name = ?", (name,),
            ).fetchone()
            return dict(new_row), "created"
        before = dict(existing)
        merged = dict(before)
        for k in ("ledger", "lookback_days", "default_account", "recategorize_account"):
            if k in fields and fields[k] is not None:
                merged[k] = fields[k]
        # `ledger` is required on create and was blankable on update, which is
        # a plain gap in a NOT NULL column and became load-bearing when the
        # maps moved into a ledger-scoped table: an empty ledger has no rule
        # scope of its own, so the profile falls back to the old tables and its
        # map stops being visible to anything reading rules.
        if not merged["ledger"]:
            raise ValueError(f"profile '{name}' requires a non-empty ledger")
        conn.execute(
            "UPDATE monarch_profiles SET ledger = ?, lookback_days = ?, "
            "default_account = ?, recategorize_account = ? WHERE name = ?",
            (merged["ledger"], merged["lookback_days"],
             merged["default_account"], merged["recategorize_account"], name),
        )
        return merged, ("noop" if merged == before else "updated")


def delete_monarch_profile(db_path: Path | str, name: str) -> bool:
    """Delete a profile, and with it the maps only that profile expressed.

    The old maps were `profile_id`-keyed and went with the row on the FK
    cascade, so deleting and recreating a profile left it inheriting the global
    map again. Rules are keyed on a *ledger*, which the cascade cannot reach,
    so the same scope is cleared here — but only when no surviving profile
    still names that ledger, since two profiles on one ledger share one scope
    and deleting one must not take the other's map with it. Only the
    representable subset goes: a `contains` rule or a rule on another source
    was never part of this profile's map.

    Once Monarch feeds the store (`intake_mode = 'store'`) those rules are
    the store's: its contras, its category rules and the exclude-tag skips
    the switch scoped to the ledger. Deleting a profile then deletes the
    profile row alone. A route adopting it keeps adopting by Monarch id from
    `monarch_synced_transactions`, which stay, and its grace falls back to
    the global lookback (`list_ledger_settings`).
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, ledger FROM monarch_profiles WHERE name = ? AND id != ?",
            (name, GLOBAL_PROFILE_ID),
        ).fetchone()
        if row is None:
            return False
        cur = conn.execute(
            "DELETE FROM monarch_profiles WHERE name = ? AND id != ?",
            (name, GLOBAL_PROFILE_ID),
        )
        if _store_mode(conn):
            return cur.rowcount > 0
        ledger = row["ledger"] or ""
        still_used = conn.execute(
            "SELECT 1 FROM monarch_profiles WHERE ledger = ? AND id != ? LIMIT 1",
            (ledger, GLOBAL_PROFILE_ID),
        ).fetchone()
        if ledger and still_used is None and _rules_migrated(conn):
            _sync_map_rules(
                conn, ledger=ledger, view="account", mapping={}, origin="user",
            )
            _sync_map_rules(
                conn, ledger=ledger, view="category", mapping={}, origin="user",
            )
            _sync_tag_skip_rules(conn, ledger, [], clear=True)
        return cur.rowcount > 0


class InvalidInvoiceOutputError(ValueError):
    """An ``invoice_output`` that leaves the money folder (ISSUE-775).

    A ``ValueError`` for every existing handler, and its own type so the
    legacy importer refuses the file as it refuses an ``InvalidAccountError``.
    """


class InvalidAccountError(ValueError):
    """A configured value that is not a beancount account.

    A subclass so every existing ``except ValueError`` keeps working, and a
    distinct type so the legacy importer can tell content it should refuse from
    a coercion failure it should not swallow.
    """


def _check_map_account(kind: str, key: str, value: str) -> None:
    """Reject a mapping target that beancount could not parse.

    A Monarch map is the only config that names an account the sync writes
    straight into the ledger, so an unparseable one here is not caught until a
    later `check` fails on a transaction already appended.
    """
    if not isinstance(value, str) or not _is_account(value):
        raise InvalidAccountError(
            f"invalid {kind} account for {key!r}: {value!r} — expected a "
            "beancount account like Expenses:Internet-Services",
        )


_PROFILE_ACCOUNT_FIELDS = ("default_account", "recategorize_account")


def _check_profile_accounts(fields: dict, *, allow_empty: bool = True) -> None:
    """Reject a profile account beancount could not parse.

    `map_monarch_account` returns `default_account` verbatim for a Monarch
    account with no mapping, so it reaches the ledger the same way a map target
    does.

    ``allow_empty`` is the difference between the two stores. On a profile row
    an empty value clears the column and `load_monarch` falls back to the
    global setting, so it is a way of saying "inherit". The global settings have
    nothing beneath them and `_kv_set` writes the empty string through, so there
    ``""`` is a posting with no account rather than a default.
    """
    for name in _PROFILE_ACCOUNT_FIELDS:
        value = fields.get(name)
        if value is None or (allow_empty and value == ""):
            continue
        if not isinstance(value, str) or not _is_account(value):
            raise InvalidAccountError(
                f"invalid {name}: {value!r} — expected a beancount account "
                "like Assets:Bank:Checking",
            )


def _set_map_entry(
    conn: sqlite3.Connection, profile_id: int, view: str, key: str, account: str,
) -> str:
    """Set one key of a dict view, re-deriving the scope's whole emission.

    Re-deriving rather than touching one row is what the case-collision
    encoding requires: adding a key that collides with an existing one has to
    introduce an `exact` tier that was not there before, and only the whole map
    knows that. `_sync_rules` then writes just the difference.
    """
    scope = _require_rule_scope(conn, profile_id)
    _check_map_key(_MAP_KINDS[view], key)
    field, action = _MAP_VIEWS[view]
    current = _map_view(conn, scope, field, action)
    if current.get(key) == account:
        return "noop"
    state = "updated" if key in current else "created"
    current[key] = account
    _sync_map_rules(conn, ledger=scope, view=view, mapping=current, origin="user")
    return state


def _unset_map_entry(
    conn: sqlite3.Connection, profile_id: int, view: str, key: str,
) -> bool:
    scope = _require_rule_scope(conn, profile_id)
    field, action = _MAP_VIEWS[view]
    current = _map_view(conn, scope, field, action)
    if key not in current:
        return False
    del current[key]
    _sync_map_rules(conn, ledger=scope, view=view, mapping=current, origin="user")
    return True


def set_account_map_entry(
    db_path: Path | str, profile: str | None,
    monarch_name: str, beancount_account: str,
) -> str:
    _check_map_account("account-map", monarch_name, beancount_account)
    init_db(db_path)
    with _connect(db_path) as conn:
        _refuse_name_keyed_account_map(conn, [monarch_name])
        pid = _resolve_profile_id(conn, profile)
        return _set_map_entry(conn, pid, "account", monarch_name, beancount_account)


def unset_account_map_entry(
    db_path: Path | str, profile: str | None, monarch_name: str,
) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        return _unset_map_entry(conn, pid, "account", monarch_name)


def get_account_map(
    db_path: Path | str, profile: str | None,
) -> dict[str, str]:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        return _load_account_map(conn, pid)


def replace_account_map(
    db_path: Path | str, profile: str | None, mapping: dict[str, str],
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        _refuse_name_keyed_account_map(conn, mapping or {})
        pid = _resolve_profile_id(conn, profile)
        _replace_account_map(conn, pid, mapping, clear=True)


def set_category_map_entry(
    db_path: Path | str, profile: str | None,
    category: str, beancount_account: str,
) -> str:
    _check_map_account("category-map", category, beancount_account)
    init_db(db_path)
    with _connect(db_path) as conn:
        _refuse_category_map_write(conn)
        pid = _resolve_profile_id(conn, profile)
        return _set_map_entry(conn, pid, "category", category, beancount_account)


def unset_category_map_entry(
    db_path: Path | str, profile: str | None, category: str,
) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        _refuse_category_map_write(conn)
        pid = _resolve_profile_id(conn, profile)
        return _unset_map_entry(conn, pid, "category", category)


def get_category_map(
    db_path: Path | str, profile: str | None,
) -> dict[str, str]:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        return _load_category_map(conn, pid)


def replace_category_map(
    db_path: Path | str, profile: str | None, mapping: dict[str, str],
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        _refuse_category_map_write(conn)
        pid = _resolve_profile_id(conn, profile)
        _replace_category_map(conn, pid, mapping, clear=True)


def add_tag_filter(
    db_path: Path | str, profile: str | None, kind: str, tag: str,
) -> str:
    init_db(db_path)
    if kind not in ("include", "exclude"):
        raise ValueError(f"unknown tag filter kind: {kind}")
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        if kind == "include":
            cur = conn.execute(
                "INSERT OR IGNORE INTO monarch_tag_filters("
                "profile_id, kind, tag) VALUES (?, ?, ?)",
                (pid, kind, tag),
            )
            return "created" if cur.rowcount > 0 else "noop"
        scope = _require_rule_scope(conn, pid)
        _check_map_key("tag-filter", tag)
        if tag in _tag_skip_view(conn, scope):
            return "noop"
        _sync_tag_skip_rules(conn, scope, [tag], clear=False)
        return "created"


def remove_tag_filter(
    db_path: Path | str, profile: str | None, kind: str, tag: str,
) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        if kind == "include":
            cur = conn.execute(
                "DELETE FROM monarch_tag_filters WHERE profile_id = ? "
                "AND kind = ? AND tag = ?", (pid, kind, tag),
            )
            return cur.rowcount > 0
        scope = _require_rule_scope(conn, pid)
        current = _tag_skip_view(conn, scope)
        if tag not in current:
            return False
        _sync_tag_skip_rules(
            conn, scope, [t for t in current if t != tag], clear=True,
        )
        return True


def get_tag_filters(
    db_path: Path | str, profile: str | None,
) -> dict[str, list[str]]:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        tf = _load_tag_filters(conn, pid)
        return {"include": list(tf.include), "exclude": list(tf.exclude)}


def replace_tag_filters(
    db_path: Path | str, profile: str | None,
    include: list[str], exclude: list[str],
) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        pid = _resolve_profile_id(conn, profile)
        _replace_tag_filters(
            conn, pid, MonarchTagFilters(include=list(include), exclude=list(exclude)),
            clear=True,
        )


# =============================================================================
# Transaction rules
# =============================================================================
#
# One ordered rule set, source-agnostic, replacing three per-scope Monarch map
# tables. This half owns the one-time migration off the old tables into the
# v1 `transaction_rules` table, which the v2 migration below then reads, and
# the dict-shaped **compatibility views** the three old endpoints, the two CLI
# surfaces and `load_monarch` keep working against, over the v2 rules.
#
# **The v1 table and the two map tables exist only until the v2 migration has
# run** (ISSUE-1280). `init_db` creates them for a database still waiting on
# it, so a database from before either migration still reaches v2 through
# both, and drops them once v2's sentinel is set. Nothing reads them at run
# time any more.
#
# Three things here are decisions rather than consequences.
#
# **The migration materializes the effective map per profile, and the global
# tier layers beneath it.** Old inheritance is replacement, not layering —
# `_load_account_map(conn, pid) or dict(global_accounts)` means a profile with
# one own rule ignored the entire global map — so a profile that inherited the
# global map gets its own copy of it at its own ledger, and a later edit to a
# global rule no longer propagates into that copy.
#
# Materialization alone does not reproduce replacement, which is the part that
# is easy to get wrong: a `ledger=''` rule is in scope for *every* run, so the
# global map is layered underneath whether or not anybody chose it. What the
# tier priorities above settle is the order of that layering. See them for the
# measurement and for the two accepted consequences.
#
# **A case-colliding group's representative is its first key in the order the
# map is read back in.** The lookup being reproduced
# (`map_monarch_category_with_config`) scans exact over the whole map, then
# case-insensitive over the whole map in iteration order, and `PRIMARY KEY
# (profile_id, monarch_category)` permits two keys that differ only in case.
# `_emit_map_entries` reproduces that with an `exact` tier ahead of the `iexact`
# tier and one `iexact` rule per group, taking the group's first key in the
# mapping's own iteration order.
#
# Which order that has to be is the part worth stating, because the obvious
# answer is wrong in one direction. It is not the order a caller built a dict
# in — it is the order the *view* produces, since the view is what every reader
# of these maps sees. Both the old `_legacy_category_map` and the new
# `_map_view` sort (`ORDER BY monarch_category`, `ORDER BY match_value`), so
# the migration's maps arrive already in it and a caller's dict does not.
# `_sync_map_rules` therefore sorts before emitting; without that a
# `{"food": X, "Food": Y}` PUT stored `food` as the representative while the
# view read `Food` first, and the engine and the view would then answer
# different accounts for `FOOD`.
#
# **Every write of a dict view re-derives the whole scope's emission** rather
# than touching one row. The collision encoding is a property of the map, not
# of a key: setting a second key that collides with an existing one has to add
# an `exact` tier that was not there before, and unsetting a group's
# representative has to promote the next member. `_sync_map_rules` computes the
# desired emission, then deletes, updates and inserts only what differs, so an
# unrelated rule keeps its id, its priority and its note.

_RULES_MIGRATION_SENTINEL = "transaction_rules_migrated_at"
# Written by the v1 seed, which no longer exists; still read, because a
# database that ran it had its seed rows converted by the v2 migration.
_RULES_SEED_SENTINEL = "transaction_rules_seeded_at"
# The rows the drop found under a profile with no ledger, which no rule scope
# could hold; kept here rather than lost (`_drop_v1_rule_tables`).
_RULES_V1_DROP_NOTES = "transaction_rules_v1_drop_notes"

# The tables the two migrations read and the drop removes, in the shape the
# release before ISSUE-1280 created them. Statements rather than a script:
# `executescript` commits first, and `init_db` runs them inside its write
# transaction.
_LEGACY_RULE_TABLES = (
    """CREATE TABLE IF NOT EXISTS monarch_account_map (
        profile_id        INTEGER NOT NULL,
        monarch_name      TEXT NOT NULL,
        beancount_account TEXT NOT NULL,
        PRIMARY KEY(profile_id, monarch_name),
        FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS monarch_category_map (
        profile_id        INTEGER NOT NULL,
        monarch_category  TEXT NOT NULL,
        beancount_account TEXT NOT NULL,
        PRIMARY KEY(profile_id, monarch_category),
        FOREIGN KEY(profile_id) REFERENCES monarch_profiles(id) ON DELETE CASCADE
    )""",
    """CREATE TABLE IF NOT EXISTS transaction_rules (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ledger      TEXT NOT NULL DEFAULT '',
        source      TEXT NOT NULL DEFAULT '',
        field       TEXT NOT NULL,
        match_kind  TEXT NOT NULL DEFAULT 'iexact',
        match_value TEXT NOT NULL,
        action      TEXT NOT NULL,
        target      TEXT NOT NULL DEFAULT '',
        priority    INTEGER NOT NULL DEFAULT 100,
        enabled     INTEGER NOT NULL DEFAULT 1,
        origin      TEXT NOT NULL DEFAULT '',
        note        TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS idx_transaction_rules_dedup
        ON transaction_rules(ledger, source, field, match_kind, match_value, action)""",
)


def _create_legacy_rule_tables(conn: sqlite3.Connection) -> None:
    for statement in _LEGACY_RULE_TABLES:
        conn.execute(statement)
# Everything the migration could not carry, in one place: the duplicate rows it
# dropped and the two map-key shapes no rule can represent.
_RULES_MIGRATION_NOTES = "transaction_rules_migration_conflicts"

# Four tiers in one ordered list, lowest first. Skip rules run ahead of every
# mapping rule; a ledger's own map runs ahead of the global map; the shipped
# map runs behind everything, which is where the fallthrough tier already sat
# as a module constant.
#
# **The global tier is 200 and that is a decision, not a spacing convention.**
# A `ledger=''` rule is in scope for *every* run, so the global map is layered
# beneath a profile's whether or not anybody wanted it to be — writing both
# tiers at 100 does not prevent layering, it just leaves the order to the ids,
# and since the migration writes the global scope first those ids are lower.
# Measured before the fix: a profile owning `Software` lost to the global
# `Software` rule and posted to the global account, on the one deployment
# shape whose whole point is that the profile overrides. Two consequences,
# both accepted: a profile's own rule wins for a key it carries, which is the
# old answer restored; and a key only the global map carries now resolves from
# the global rule where old replacement semantics dropped through to the seed
# tier. The alternative — excluding wildcard-ledger rules when the run's
# ledger has migrated rules of its own — is a scope test branching on
# `origin`, which is the implicit specificity this design rejects, arriving
# through the back door.
_TAG_SKIP_PRIORITY = 50
_MAP_PRIORITY = 100
_GLOBAL_MAP_PRIORITY = 200
_SEED_PRIORITY = 900

# A collision group's `exact` tier sits just ahead of the `iexact` tier it
# belongs to, so it is derived rather than named: pinning it to one constant
# put a *global* exact rule at 90, ahead of a profile's `iexact` at 100, which
# is the same inversion the tiers above exist to remove — restricted to
# case-colliding keys, where it would have been that much harder to see.
_EXACT_TIER_OFFSET = 10

# A map rule is Monarch-shaped: an account *display name* genuinely is
# source-specific. A skip on a tag is a statement about the transaction rather
# than about where it came from, so it carries no source.
_MAP_SOURCE = "monarch-api"
_TAG_SOURCE = ""

# What a dict view can represent. `origin = 'seed'` is excluded because the
# shipped map was a module constant before this table existed and was never in
# any of these dicts; `map_monarch_category` still carries it as the fallback
# tier, so including it here would double it into `MonarchConfig.categories`
# and change every export.
_VIEW_SOURCES = ("", "monarch-api")
_VIEW_KINDS = ("exact", "iexact")

# view name -> (field, action)
_MAP_VIEWS = {
    "account": ("account", "contra_account"),
    "category": ("category", "posting_account"),
}
# Every (field, action) some view owns: the two maps and the exclude tags.
_VIEW_PAIRS = frozenset(_MAP_VIEWS.values()) | {("tag", "skip")}

def _iso_now() -> str:
    return iso_now()


def _rules_migrated(conn: sqlite3.Connection) -> bool:
    """Whether the one-time migration off the old map tables into v1 has completed.

    The v2 migration waits for it. A migration that failed leaves the sentinel
    unwritten and its own writes rolled back, so it is retried on the next
    `init_db` with the old tables untouched.
    """
    row = conn.execute(
        "SELECT 1 FROM schema_meta WHERE key = ?", (_RULES_MIGRATION_SENTINEL,),
    ).fetchone()
    return row is not None


def _rule_scope(conn: sqlite3.Connection, profile_id: int) -> str | None:
    """The rule scope one Monarch profile's maps live in, or `None` for none.

    The global profile is `''`, which the engine reads as "any ledger" — the
    same reach the global map had as the fallback beneath every profile.

    `None` says this profile has no scope in the rules table: its maps read
    as empty and a write that would put anything in them is refused
    (`_require_rule_scope`). Two states produce it, and they are the same
    statement: the rules table cannot express this profile's map, so nothing
    pretends it can.

    The first is the v2 migration not having completed. The second is a
    non-global profile whose `ledger` column is empty, which would otherwise
    resolve to `''` and put that profile's map in the **global** scope — where
    a write clears and rewrites the global map, destroying it.
    `upsert_monarch_profile` refuses to create or to blank a ledger, but
    `save_monarch` writes `MonarchProfile.ledger` through `_upsert_profile_row`
    with no check, a stored row predating that guard is not revisited, and
    neither is a hand edit — so the collapse is refused here rather than
    assumed away. Such a profile is never synced either: `sync_all_profiles`
    finds no ledger named `''`.
    """
    if not _rules_v2_migrated(conn):
        return None
    if profile_id == GLOBAL_PROFILE_ID:
        return ""
    row = conn.execute(
        "SELECT ledger FROM monarch_profiles WHERE id = ?", (profile_id,),
    ).fetchone()
    if row is None:
        return None
    return (row["ledger"] or "") or None


def _require_rule_scope(conn: sqlite3.Connection, profile_id: int) -> str:
    """`_rule_scope`, refusing a write when there is none, with the reason."""
    scope = _rule_scope(conn, profile_id)
    if scope is not None:
        return scope
    if not _rules_v2_migrated(conn):
        raise RulesNotMigratedError()
    row = conn.execute(
        "SELECT name FROM monarch_profiles WHERE id = ?", (profile_id,),
    ).fetchone()
    name = row["name"] if row is not None else str(profile_id)
    raise ProfileWithoutLedgerError(
        f"monarch profile {name} has no ledger; set one before giving it maps "
        "or exclude tags",
    )


# --- The dict views -----------------------------------------------------------


def _map_tier_priority(ledger: str) -> int:
    """Which mapping tier a scope's rules belong to.

    The global scope is `''`, which the engine reads as "any ledger", so its
    rules apply to every run alongside that run's own. They therefore sit a
    tier behind, and this is the one place that says so — the migration and
    every compatibility write take it from here, or a map written through the
    old endpoints after the migration would land at the profile tier and put
    the inversion back.
    """
    return _MAP_PRIORITY if ledger else _GLOBAL_MAP_PRIORITY


def _emit_map_entries(
    mapping: dict[str, str], priority: int,
) -> list[tuple[str, str, str, int]]:
    """One flat map as `(match_kind, match_value, target, priority)` rules.

    Groups of one emit a single `iexact` rule at `priority`. A group whose keys
    collide case-insensitively emits every member as an `exact` rule one tier
    ahead of that, plus one `iexact` rule for the group's **first key in map
    order** — the key the old case-insensitive scan would have returned.
    """
    groups: dict[str, list[str]] = {}
    for key in mapping:
        groups.setdefault(key.lower(), []).append(key)

    exact_priority = priority - _EXACT_TIER_OFFSET
    out: list[tuple[str, str, str, int]] = []
    for keys in groups.values():
        if len(keys) > 1:
            for key in keys:
                out.append(("exact", key, mapping[key], exact_priority))
    for keys in groups.values():
        out.append(("iexact", keys[0], mapping[keys[0]], priority))
    return out


def _check_map_key(kind: str, key: Any) -> None:
    """Refuse a map key no rule can carry.

    Both shapes are storable in the old tables today, because
    `_check_map_account` validates the value and never the key. An empty key
    cannot become a rule at all: `match_value` is required non-empty, and an
    empty needle would match every transaction.

    The length bound is `MAX_MATCH_VALUE_CHARS` and **not** the subject cap,
    which is the wider of the two and the tempting one — a key past the subject
    cap makes a rule that can never fire, so it looks like the limit that
    matters. It is not the binding one. `validate_rule_fields` caps
    `match_value` at 200, and `update_transaction_rule` revalidates the whole
    record, so a key between the two caps stores a rule that works and that the
    rules API then refuses every edit to, including switching it off. A write
    is refused rather than silently dropped; the migration, which cannot refuse
    anything, records both bands instead.
    """
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"{kind} key must be a non-empty string")
    if len(key) > rule_engine.MAX_MATCH_VALUE_CHARS:
        raise ValueError(
            f"{kind} key is longer than "
            f"{rule_engine.MAX_MATCH_VALUE_CHARS} characters",
        )


def _v2_map_rules(conn: sqlite3.Connection) -> list[dict]:
    """Every v2 rule a dict view can represent, as its v1 row.

    One condition and one `book` or `skip` (`rules.rule_v2_as_v1_dict`), on a
    view source and kind, on a field and action pair some view owns, and not
    seeded. Everything else is left out of every GET and kept by every PUT.
    """
    out = []
    rows = conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE origin != 'seed' "
        "AND source IN (?, ?)",
        _VIEW_SOURCES,
    ).fetchall()
    for row in rows:
        view = rule_engine.rule_v2_as_v1_dict(_rule_v2_dict(row))
        if (
            view is not None
            and view["match_kind"] in _VIEW_KINDS
            and (view["field"], view["action"]) in _VIEW_PAIRS
        ):
            out.append(view)
    return out


def _view_rows(
    conn: sqlite3.Connection, ledger: str, field: str, action: str,
    *, enabled_only: bool,
) -> list[dict]:
    """One scope's view rules, as v1 rows. Action ledgers are stored
    lowercased, so the scope folds case, as every run's ledger comparison does.

    `match_value` first so the dict comes back in the order the old
    `ORDER BY monarch_category` produced. That order is what the legacy
    case-insensitive scan walks, so it is part of the answer rather than
    presentation. `priority, id` breaks a tie between the `exact` and
    `iexact` rules a collision group emits for the same key.
    """
    key = ledger.lower()
    rows = [
        view for view in _v2_map_rules(conn)
        if view["ledger"] == key and view["field"] == field
        and view["action"] == action and (view["enabled"] or not enabled_only)
    ]
    rows.sort(key=lambda r: (r["match_value"], r["priority"], r["id"]))
    return rows


def _v2_map_action(ledger: str, action: str, target: str) -> dict:
    if action == "skip":
        return {"type": "skip", "ledger": ledger.lower()}
    slot = "posting" if action == "posting_account" else "contra"
    return {"type": "book", "ledger": ledger.lower(), "slot": slot, "account": target}


def _map_view(
    conn: sqlite3.Connection, ledger: str, field: str, action: str,
) -> dict[str, str]:
    out: dict[str, str] = {}
    for row in _view_rows(conn, ledger, field, action, enabled_only=True):
        out.setdefault(row["match_value"], row["target"])
    return out


def _sync_rules(
    conn: sqlite3.Connection,
    *,
    ledger: str,
    source: str,
    field: str,
    action: str,
    desired: dict[tuple[str, str], tuple[str, int]],
    origin: str,
) -> None:
    """Make the rules in one scope say exactly what `desired` says.

    `desired` is keyed `(match_kind, match_value)` and carries
    `(target, priority)`. Deletes, updates and inserts only what differs, so a
    rule the write did not touch keeps its id, its priority and its note — the
    priority of an existing row is never rewritten, since a user who set one
    meant it. A rule the dict view cannot represent — a `contains` kind, a
    seeded row, a rule on a source outside `_VIEW_SOURCES` — is outside the
    query and survives untouched, which is the contract a full `PUT` of the
    dict view is tested against.

    A **disabled** row is matched but never deleted. It is invisible to the
    view for the same reason a `contains` rule is, so a write that does not
    mention its key must leave it alone; a write that does mention the key
    switches it back on rather than inserting a second row.

    A view write names a ledger in its action (`book{ledger}`), never as a
    scope, and goes past the store's same-conditions refusal: the views
    write one rule per ledger as v1 did, so a global map entry and a
    profile's copy of it share their conditions by design.
    """
    existing = {
        (row["source"], row["match_kind"], row["match_value"]): row
        for row in _view_rows(conn, ledger, field, action, enabled_only=False)
    }
    now = _iso_now()
    for key, row in existing.items():
        if key not in desired and row["enabled"]:
            conn.execute("DELETE FROM transaction_rules_v2 WHERE id = ?", (row["id"],))
    for (row_source, kind, value), (target, priority) in desired.items():
        row = existing.get((row_source, kind, value))
        if row is None:
            _insert_rule_v2(conn, {
                "name": "", "source": row_source, "priority": priority,
                "enabled": True, "origin": origin, "note": "",
                "conditions": [{"field": field, "op": kind, "value": value}],
                "actions": [_v2_map_action(ledger, action, target)],
            }, created_at=now)
        elif row["target"] != target or not row["enabled"]:
            conn.execute(
                "UPDATE transaction_rules_v2 SET actions_json = ?, enabled = 1, "
                "updated_at = ? WHERE id = ?",
                (json.dumps([_v2_map_action(ledger, action, target)], ensure_ascii=False),
                 now, row["id"]),
            )


def _sync_map_rules(
    conn: sqlite3.Connection,
    *,
    ledger: str,
    view: str,
    mapping: dict[str, str],
    origin: str,
) -> None:
    """Write one map into its scope, in the order the view will read it back.

    The sort is not cosmetic. `_emit_map_entries` picks a case-colliding
    group's representative by the mapping's own iteration order, and the order
    that decides the answer is the one `_map_view` produces — `ORDER BY
    match_value` — not the order a caller happened to build a dict in. The
    migration's maps arrive sorted already, because `_legacy_category_map`
    reads `ORDER BY monarch_category`; a caller-supplied dict does not, and
    without this a `{"food": …, "Food": …}` PUT stored `food` as the
    representative while the view read `Food` first.
    """
    field, action = _MAP_VIEWS[view]
    ordered = dict(sorted((mapping or {}).items()))
    _sync_rules(
        conn, ledger=ledger, source=_MAP_SOURCE, field=field, action=action,
        desired={
            (_MAP_SOURCE, kind, value): (target, priority)
            for kind, value, target, priority in _emit_map_entries(
                ordered, _map_tier_priority(ledger),
            )
        },
        origin=origin,
    )


def _tag_skip_view(conn: sqlite3.Connection, ledger: str) -> list[str]:
    seen: list[str] = []
    for row in _view_rows(conn, ledger, "tag", "skip", enabled_only=True):
        if row["match_value"] not in seen:
            seen.append(row["match_value"])
    return seen


def _sync_tag_skip_rules(
    conn: sqlite3.Connection, ledger: str, tags: list[str], *, clear: bool,
) -> None:
    """One `iexact` skip rule per excluded tag.

    No collision tier, unlike a map: a skip takes no target, so two tags
    differing only in case say the same thing and one rule covers both.
    """
    wanted = list(tags)
    if not clear:
        current = _tag_skip_view(conn, ledger)
        wanted = current + [tag for tag in tags if tag not in current]
    _sync_rules(
        conn, ledger=ledger, source=_TAG_SOURCE, field="tag", action="skip",
        desired={
            (_TAG_SOURCE, "iexact", tag): ("", _TAG_SKIP_PRIORITY)
            for tag in wanted
        },
        origin="user",
    )


def _clear_all_map_views(conn: sqlite3.Connection) -> None:
    """Drop every rule a dict view can represent, in every scope.

    What `save_monarch(replace_collections=True)` used to get from deleting the
    global map rows and cascading the profile rows away. Only the representable
    subset goes: a `contains` rule, a seeded row and a rule on another source
    are not part of any map a `MonarchConfig` can express, so a wholesale
    rewrite of that config must not take them.
    """
    for view in _v2_map_rules(conn):
        conn.execute("DELETE FROM transaction_rules_v2 WHERE id = ?", (view["id"],))


# --- Migration ----------------------------------------------------------------


def _legacy_account_map(
    conn: sqlite3.Connection, profile_id: int,
) -> dict[str, str]:
    rows = conn.execute(
        "SELECT monarch_name, beancount_account FROM monarch_account_map "
        "WHERE profile_id = ? ORDER BY monarch_name",
        (profile_id,),
    ).fetchall()
    return {r["monarch_name"]: r["beancount_account"] for r in rows}


def _legacy_category_map(
    conn: sqlite3.Connection, profile_id: int,
) -> dict[str, str]:
    rows = conn.execute(
        "SELECT monarch_category, beancount_account FROM monarch_category_map "
        "WHERE profile_id = ? ORDER BY monarch_category",
        (profile_id,),
    ).fetchall()
    return {r["monarch_category"]: r["beancount_account"] for r in rows}


def _legacy_tag_filters(
    conn: sqlite3.Connection, profile_id: int,
) -> MonarchTagFilters:
    rows = conn.execute(
        "SELECT kind, tag FROM monarch_tag_filters WHERE profile_id = ? "
        "ORDER BY kind, tag",
        (profile_id,),
    ).fetchall()
    include = [r["tag"] for r in rows if r["kind"] == "include"]
    exclude = [r["tag"] for r in rows if r["kind"] == "exclude"]
    return MonarchTagFilters(include=include, exclude=exclude)


def _migration_map(
    mapping: dict[str, str], notes: list[dict], *, scope: str, view: str,
) -> dict[str, str]:
    """Drop the keys the migration cannot carry, recording each one.

    `_check_map_key` refuses these at a write boundary. The migration has no
    such option — the rows already exist — so it reports instead. The empty-key
    case is a genuine behaviour change on a deployment that has one:
    `map_monarch_category_with_config('', {'': 'Expenses:X'})` answers
    `Expenses:X` today and falls through to the uncategorized account after.

    Three bands, and only the first two are dropped. A key past
    `MAX_SUBJECT_CHARS` makes a rule that can never fire, since every subject
    is truncated to that length before matching, so carrying it would be a
    silently dead row. A key between `MAX_MATCH_VALUE_CHARS` and that cap
    *works* — the rule fires and the map keeps answering — but is past what
    `validate_rule_fields` admits, so the rules API refuses every edit to it.
    That one is carried and reported rather than dropped, because dropping it
    would change what the deployment posts to fix an editing problem.
    """
    out: dict[str, str] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            notes.append({
                "reason": "empty-key", "scope": scope, "view": view,
                "target": value,
            })
            continue
        if len(key) > rule_engine.MAX_SUBJECT_CHARS:
            notes.append({
                "reason": "over-long-key", "scope": scope, "view": view,
                "key_prefix": key[:40], "key_length": len(key),
                "limit": rule_engine.MAX_SUBJECT_CHARS,
            })
            continue
        if len(key) > rule_engine.MAX_MATCH_VALUE_CHARS:
            notes.append({
                "reason": "uneditable-key", "scope": scope, "view": view,
                "key_prefix": key[:40], "key_length": len(key),
                "limit": rule_engine.MAX_MATCH_VALUE_CHARS,
            })
        out[key] = value
    return out


def _migrate_insert_rule(
    conn: sqlite3.Connection,
    notes: list[dict],
    *,
    ledger: str,
    source: str,
    field: str,
    match_kind: str,
    match_value: str,
    action: str,
    target: str,
    priority: int,
    now: str,
) -> None:
    """Insert one migrated rule, recording a genuine conflict rather than raising.

    Two profiles on one ledger land in the same scope, and a category they map
    to two different accounts is a contradiction the old per-profile tables
    permitted. The first one written survives, the second is recorded, and the
    migration carries on: a config that already contained a contradiction must
    not stop a deployment booting. The pre-check also makes a re-run a no-op,
    which is what makes a partially-applied migration safe to retry.
    """
    existing = conn.execute(
        "SELECT id, target FROM transaction_rules WHERE ledger = ? AND source = ? "
        "AND field = ? AND match_kind = ? AND match_value = ? AND action = ?",
        (ledger, source, field, match_kind, match_value, action),
    ).fetchone()
    if existing is not None:
        if existing["target"] != target:
            notes.append({
                "reason": "duplicate",
                "ledger": ledger, "field": field, "match_kind": match_kind,
                "match_value": match_value, "action": action,
                "kept_rule_id": existing["id"], "kept_target": existing["target"],
                "dropped_target": target,
            })
        return
    conn.execute(
        "INSERT INTO transaction_rules("
        "ledger, source, field, match_kind, match_value, action, target, "
        "priority, enabled, origin, note, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'migrated', '', ?, ?)",
        (ledger, source, field, match_kind, match_value, action, target,
         priority, now, now),
    )


def _migrate_one_map(
    conn: sqlite3.Connection,
    notes: list[dict],
    *,
    ledger: str,
    view: str,
    mapping: dict[str, str],
    scope: str,
    now: str,
) -> None:
    field, action = _MAP_VIEWS[view]
    carried = _migration_map(mapping, notes, scope=scope, view=view)
    for match_kind, match_value, target, priority in _emit_map_entries(
        carried, _map_tier_priority(ledger),
    ):
        _migrate_insert_rule(
            conn, notes, ledger=ledger, source=_MAP_SOURCE, field=field,
            match_kind=match_kind, match_value=match_value, action=action,
            target=target, priority=priority, now=now,
        )


def _run_guarded(
    conn: sqlite3.Connection, savepoint: str, work, failure_message: str,
) -> int:
    """Run one boot-path step in its own savepoint, swallowing any failure.

    Both steps below run inside `init_db`, which every money accessor calls, so
    neither may raise: a failure there reaches `load_monarch`, every money web
    request and every skill invocation. The savepoint is what makes swallowing
    safe — `init_db`'s connection commits whatever reached it, so a half-
    applied step with no sentinel would double its rows on the next boot.

    The recovery statements are guarded too, and that is not belt and braces:
    a SQLite error that aborts the whole transaction makes `ROLLBACK TO
    SAVEPOINT` itself raise, from inside the `except` clause, which is exactly
    the path that must not throw. A `RELEASE` that fails after that is the same
    story. All three are logged and none of them escapes.
    """
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
    except Exception:
        logger.exception(failure_message)
        return 0
    result = 0
    try:
        result = work()
    except Exception:
        logger.exception(failure_message)
        try:
            conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        except Exception:
            logger.exception("%s (and the rollback failed)", failure_message)
    try:
        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        logger.exception("%s (and the savepoint release failed)", failure_message)
    return result


def _migrate_transaction_rules(conn: sqlite3.Connection) -> int:
    """Carry the three Monarch map tables into `transaction_rules`. Runs once.

    Sentinel-gated, idempotent, and wrapped in a savepoint of its own so a
    failure leaves nothing behind: `init_db`'s connection commits whatever
    reached it, and a half-migrated table with no sentinel would double its
    rows on the next boot. Never raises — the caller is the boot path, and
    the v2 migration, which reads what this writes, waits for its sentinel.

    The include half of `monarch_tag_filters` is deliberately not carried. An
    include list is a gate over the whole rule set — *if any include tags are
    configured, the row must carry one* — so a rule expressing it would mean
    something different depending on whether its siblings existed.
    """
    if _rules_migrated(conn):
        return 0
    notes: list[dict] = []
    now = _iso_now()

    def work() -> int:
        global_accounts = _legacy_account_map(conn, GLOBAL_PROFILE_ID)
        global_categories = _legacy_category_map(conn, GLOBAL_PROFILE_ID)
        _migrate_one_map(
            conn, notes, ledger="", view="account", mapping=global_accounts,
            scope="__global__", now=now,
        )
        _migrate_one_map(
            conn, notes, ledger="", view="category", mapping=global_categories,
            scope="__global__", now=now,
        )

        profiles = conn.execute(
            "SELECT id, name, ledger FROM monarch_profiles WHERE id != ? "
            "ORDER BY name",
            (GLOBAL_PROFILE_ID,),
        ).fetchall()
        for row in profiles:
            pid, name, ledger = row["id"], row["name"], row["ledger"] or ""
            # The effective map, exactly as `load_monarch` computes it: a
            # profile's own rows if it has any, otherwise a copy of the global
            # ones. Old inheritance is replacement, so a profile with one own
            # account rule ignored the whole global account map.
            accounts = _legacy_account_map(conn, pid) or dict(global_accounts)
            categories = _legacy_category_map(conn, pid) or dict(global_categories)
            _migrate_one_map(
                conn, notes, ledger=ledger, view="account", mapping=accounts,
                scope=name, now=now,
            )
            _migrate_one_map(
                conn, notes, ledger=ledger, view="category", mapping=categories,
                scope=name, now=now,
            )

        for pid, ledger in [(GLOBAL_PROFILE_ID, "")] + [
            (r["id"], r["ledger"] or "") for r in profiles
        ]:
            for tag in _legacy_tag_filters(conn, pid).exclude:
                if not isinstance(tag, str) or not tag.strip():
                    continue
                _migrate_insert_rule(
                    conn, notes, ledger=ledger, source=_TAG_SOURCE, field="tag",
                    match_kind="iexact", match_value=tag, action="skip",
                    target="", priority=_TAG_SKIP_PRIORITY, now=now,
                )

        if notes:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (_RULES_MIGRATION_NOTES, json.dumps(notes)),
            )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_RULES_MIGRATION_SENTINEL, now),
        )
        return len(notes)

    return _run_guarded(
        conn, "transaction_rules_migration", work,
        "transaction_rules migration failed; it is retried at the next start",
    )


def _orphaned_legacy_rows(conn: sqlite3.Connection) -> list[dict]:
    """The legacy map and exclude rows of profiles with no ledger.

    No rule scope can hold them (`_rule_scope`), so until the drop they were
    the only copy; the drop keeps them in `schema_meta` instead.
    """
    notes: list[dict] = []
    profiles = conn.execute(
        "SELECT id, name FROM monarch_profiles WHERE id != ? AND "
        "coalesce(ledger, '') = ''",
        (GLOBAL_PROFILE_ID,),
    ).fetchall()
    for row in profiles:
        accounts = (
            _legacy_account_map(conn, row["id"])
            if _has_table(conn, "monarch_account_map") else {}
        )
        categories = (
            _legacy_category_map(conn, row["id"])
            if _has_table(conn, "monarch_category_map") else {}
        )
        exclude = _legacy_tag_filters(conn, row["id"]).exclude
        if accounts or categories or exclude:
            notes.append({
                "reason": "profile-without-ledger", "profile": row["name"],
                "accounts": accounts, "categories": categories, "exclude": exclude,
            })
    return notes


def _drop_v1_rule_tables(conn: sqlite3.Connection) -> None:
    """Drop the v1 rule table and the two map tables once v2 is in force.

    Gated on the v2 sentinel: without it the v1 table holds a database's only
    rules, so the tables stay, the rules surfaces refuse with
    `RulesNotMigratedError`, and the next `init_db` retries the migration.
    The exclude rows of `monarch_tag_filters` go with them, since exclude tags
    are `skip` rules; its include rows are the include tags' only home and
    stay. `monarch_synced_transactions.rule_ids` keeps naming v1 ids, which
    the v2 migration kept. Guarded like the migrations, so a failure leaves
    the tables as they were, and nothing reads them either way.
    """
    legacy = [
        name for name in ("transaction_rules", "monarch_account_map", "monarch_category_map")
        if _has_table(conn, name)
    ]
    if not _rules_v2_migrated(conn):
        if legacy:
            logger.warning(
                "transaction rules v2 migration has not completed; the v1 rule "
                "tables are kept and rule reads, writes and imports are refused "
                "until it does",
            )
        return
    stale_excludes = conn.execute(
        "SELECT 1 FROM monarch_tag_filters WHERE kind = 'exclude' LIMIT 1",
    ).fetchone()
    if not legacy and stale_excludes is None:
        return

    def work() -> int:
        notes = _orphaned_legacy_rows(conn)
        if notes:
            logger.warning(
                "dropping the v1 rule tables: %d monarch profile(s) with no "
                "ledger had maps or exclude tags, kept in schema_meta %s",
                len(notes), _RULES_V1_DROP_NOTES,
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (_RULES_V1_DROP_NOTES, json.dumps(notes, ensure_ascii=False)),
            )
        for name in legacy:
            conn.execute(f"DROP TABLE {name}")
        conn.execute("DELETE FROM monarch_tag_filters WHERE kind = 'exclude'")
        return len(notes)

    _run_guarded(
        conn, "transaction_rules_v1_drop", work,
        "dropping the v1 rule tables failed; they stay, unread",
    )


def get_transaction_rules_migration_notes(db_path: Path | str) -> list[dict]:
    """What the v1 migration could not carry: dropped duplicates and dead keys."""
    return _meta_json_list(db_path, _RULES_MIGRATION_NOTES)


def get_transaction_rules_v2_migration_notes(db_path: Path | str) -> list[dict]:
    """What the v2 migration reported: seed shadows and rows it could not convert."""
    return _meta_json_list(db_path, _RULES_V2_MIGRATION_NOTES)


def _meta_json_list(db_path: Path | str, key: str) -> list[dict]:
    raw = get_meta(db_path, key)
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


# =============================================================================
# Transaction rules v2
# =============================================================================
#
# One row per rule, conditions and actions as JSON, no ledger scope: every
# ledger effect is an action naming its ledger. The engine is the bottom half
# of `core/rules.py`.
#
# **Nothing answers from rules until the v2 sentinel is set.** A failed v2
# migration leaves the sentinel unwritten, its rows rolled back and the v1
# table in place, and every rule read, write and import raises
# `RulesNotMigratedError` rather than run without the user's rules or land in
# a table a retried migration would then collide with.
#
# **Same conditions, one rule.** A create or update that would give a rule
# the `(source, conditions_key)` of another is refused naming that rule.
# The index is not unique, because v1's key carried the ledger and the action
# and every migrated database holds rules that share a key; those stay as
# they are and stay editable.

_RULES_V2_MIGRATION_SENTINEL = "transaction_rules_v2_migrated_at"
_RULES_V2_SEED_SENTINEL = "transaction_rules_v2_seeded_at"
_RULES_V2_MIGRATION_NOTES = "transaction_rules_v2_migration_notes"
_RULES_V2_HINTS_SENTINEL = "transaction_rules_v2_hints_marked_at"
# The ids that migration marked, kept so the change can be read back or undone.
_RULES_V2_HINTS_MARKED = "transaction_rules_v2_hints_marked"
_SEED_TAG = "business"

SEED_ORIGIN = "seed"

_RULE_V2_COLUMNS = (
    "id", "name", "source", "priority", "enabled", "origin", "note", "hint",
)


class RulesNotMigratedError(ValueError):
    """Rules asked for before the v2 migration has run. The routes answer 409."""

    def __init__(self) -> None:
        super().__init__("transaction rules are not migrated yet")


class ProfileWithoutLedgerError(ValueError):
    """Maps or exclude tags written for a Monarch profile with no ledger,
    which has no rule scope to hold them (`_rule_scope`)."""


def _has_meta(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM schema_meta WHERE key = ?", (key,),
    ).fetchone() is not None


def _rules_v2_migrated(conn: sqlite3.Connection) -> bool:
    return _has_meta(conn, _RULES_V2_MIGRATION_SENTINEL)


def rules_v2_migrated(db_path: Path | str) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        return _rules_v2_migrated(conn)


def _json_list(raw: Any) -> list:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _rule_v2_dict(row: sqlite3.Row) -> dict:
    """A stored row as the API's rule. Unparseable JSON reads as an empty list,
    which the engine then drops at load as uncompilable."""
    out = {key: row[key] for key in _RULE_V2_COLUMNS}
    out["enabled"] = bool(out["enabled"])
    # A shipped rule is a hint whatever its column says (`rules.is_hint`).
    out["hint"] = bool(out["hint"]) or out["origin"] == SEED_ORIGIN
    out["conditions"] = _json_list(row["conditions_json"])
    out["actions"] = _json_list(row["actions_json"])
    out["created_at"] = row["created_at"]
    out["updated_at"] = row["updated_at"]
    return out


def _fetch_rule_v2(conn: sqlite3.Connection, rule_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE id = ?", (rule_id,),
    ).fetchone()
    return _rule_v2_dict(row) if row is not None else None


def _insert_rule_v2(
    conn: sqlite3.Connection,
    rule: dict,
    *,
    rule_id: int | None = None,
    created_at: str | None = None,
    updated_at: str | None = None,
) -> int:
    now = _iso_now()
    cur = conn.execute(
        "INSERT INTO transaction_rules_v2(id, name, source, priority, enabled, "
        "origin, note, hint, conditions_json, conditions_key, actions_json, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (rule_id, rule["name"], rule["source"], rule["priority"],
         int(bool(rule["enabled"])), rule["origin"], rule["note"],
         int(bool(rule.get("hint", False))),
         json.dumps(rule["conditions"], ensure_ascii=False),
         rule_engine.conditions_key(rule["conditions"]),
         json.dumps(rule["actions"], ensure_ascii=False),
         created_at or now, updated_at or created_at or now),
    )
    return cur.lastrowid


def _rule_with_key(
    conn: sqlite3.Connection, source: str, key: str, exclude_id: int | None,
) -> int | None:
    row = conn.execute(
        "SELECT id FROM transaction_rules_v2 WHERE source = ? AND "
        "conditions_key = ? AND id IS NOT ? ORDER BY id LIMIT 1",
        (source, key, exclude_id),
    ).fetchone()
    return row["id"] if row is not None else None


def _duplicate_rule_error(rule_id: int) -> ValueError:
    # The id and never a value: this message reaches an HTTP response and a
    # Talk-delivered error, and a condition value is the user's own data.
    return category_model.with_field(
        ValueError(
            f"a rule with these conditions already exists (id {rule_id}): "
            "add the action there",
        ),
        "conditions",
    )


def _reject_seed_origin(fields: dict) -> None:
    """`origin='seed'` is the store's to write, never a caller's.

    The seeders write those rows directly, and the dict views leave seeded
    rows out, so a caller-labelled one would vanish from the map it edits.
    """
    if fields.get("origin") == SEED_ORIGIN:
        raise ValueError(
            f"origin '{SEED_ORIGIN}' is reserved for the shipped rule set",
        )


def _category_ids(conn: sqlite3.Connection) -> set[int]:
    return {row["id"] for row in conn.execute("SELECT id FROM money_categories")}


def _rule_tags(actions: list[dict]) -> list[str]:
    """The tags a validated rule's actions add: its `tags` actions' and its split parts'."""
    names: list[str] = []
    for action in actions:
        if action.get("type") == "tags":
            names.extend(name for name in action["add"] if name not in names)
        for part in _split_parts(action):
            names.extend(name for name in part.get("tags", []) if name not in names)
    return names


def _split_parts(action: Any) -> list[dict]:
    """A `split` action's parts, read leniently: `[]` for any other action or shape."""
    if not isinstance(action, dict) or action.get("type") != "split":
        return []
    parts = action.get("parts")
    if not isinstance(parts, list):
        return []
    return [part for part in parts if isinstance(part, dict)]


# --- Migration and seed -------------------------------------------------------


def _seed_category_id(
    conn: sqlite3.Connection, account: str, cache: dict[str, int | None],
    notes: list[dict],
) -> int | None:
    """The category a seeded account books to: an existing one, or a new seed row.

    `None` when the derived group and name belong to a category booking
    somewhere else, or the account cannot be derived from; the caller keeps
    the account as a `book` action and the note says so.
    """
    if account in cache:
        return cache[account]
    row = conn.execute(
        "SELECT id FROM money_categories WHERE account = ? ORDER BY id LIMIT 1",
        (account,),
    ).fetchone()
    if row is not None:
        cache[account] = row["id"]
        return row["id"]
    try:
        group, name, kind = category_model.derive_from_account(account)
        clean = category_model.validate_category_fields({
            "name": name, "group_name": group, "kind": kind, "account": account,
        })
    except ValueError:
        notes.append({"reason": "seed-account-not-derivable", "account": account})
        cache[account] = None
        return None
    taken = _find_duplicate_category(conn, clean["group_name"], clean["name"], None)
    if taken is not None:
        notes.append({
            "reason": "seed-category-taken", "account": account, "category_id": taken,
        })
        cache[account] = None
        return None
    cache[account] = _insert_category(conn, clean, origin=SEED_ORIGIN)
    return cache[account]


def _seed_rule(rule: rule_engine.Rule, category_id: int | None) -> dict:
    if category_id is not None:
        return rule_engine.v1_to_v2(rule, category_id=category_id)
    converted = rule_engine.v1_to_v2(dataclasses.replace(rule, origin=""))
    converted["origin"] = SEED_ORIGIN
    return converted


def _is_shipped_seed_shape(rule: rule_engine.Rule) -> bool:
    """Whether a v1 seed row still has the shape the seeder wrote.

    v1's update merged any field onto a seed row and kept its origin, so a
    seed may have been moved to one ledger or to the contra slot. Only the
    shipped shape becomes a category rule; an edited one keeps its booking.
    """
    return (
        rule.action == "posting_account" and rule.ledger == ""
        and rule.field == "category" and rule.match_kind == "iexact"
    )


def _v1_overlaps_seed(rule: rule_engine.Rule, seed: rule_engine.Rule) -> bool:
    """Whether a v1 `category` condition matches a category the seed matches."""
    value, seeded = rule.match_value.lower(), seed.match_value.lower()
    if rule.match_kind in ("exact", "iexact"):
        return value == seeded
    return rule.match_kind == "contains" and value in seeded


def _seed_shadow_notes(rules: list[rule_engine.Rule]) -> list[dict]:
    """The v1 posting rules a seed filled the slot ahead of.

    In v1 the first posting rule in `(priority, id)` order won, so a seed at
    900 beat a later user rule for the same category; in v2 a `book` beats a
    category whatever the priority. A `category` rule overlapping a seed is a
    `seed-shadow` naming it. A posting rule on another field ordered after
    the seed tier is `after-seed-tier`: it diverges wherever the transaction
    also carries a seeded category, which the migration cannot know.
    """
    seeds = [
        r for r in rules
        if r.origin == SEED_ORIGIN and r.action == "posting_account"
        and r.field == "category" and r.match_kind == "iexact"
    ]
    notes: list[dict] = []
    for rule in rules:
        if rule.origin == SEED_ORIGIN or rule.action != "posting_account":
            continue
        earlier = [s for s in seeds if rule_engine.sort_key(s) < rule_engine.sort_key(rule)]
        if not earlier:
            continue
        if rule.field != "category":
            notes.append({"rule_id": rule.id, "seed_rule_id": None, "reason": "after-seed-tier"})
            continue
        for seed in earlier:
            if _v1_overlaps_seed(rule, seed):
                notes.append({
                    "rule_id": rule.id, "seed_rule_id": seed.id, "reason": "seed-shadow",
                })
                break
    return notes


def _carry_rule_sequence(conn: sqlite3.Connection) -> None:
    """Set the v2 sequence to at least v1's, which counts ids v1 handed out
    and later deleted. Those ids may still be named in `rule_ids`."""
    v1 = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'transaction_rules'",
    ).fetchone()
    v2 = conn.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = 'transaction_rules_v2'",
    ).fetchone()
    target = max(v1[0] if v1 else 0, v2[0] if v2 else 0)
    if v2 is None:
        if target:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('transaction_rules_v2', ?)",
                (target,),
            )
    elif target > v2[0]:
        conn.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = 'transaction_rules_v2'",
            (target,),
        )


def _migrate_transaction_rules_v2(conn: sqlite3.Connection) -> int:
    """Carry every v1 rule into `transaction_rules_v2`, keeping its id. Runs once.

    Waits for the v1 migration, whose rules it reads: a database whose v1
    migration failed still keeps its maps in the old tables. Seed rows in the
    shipped shape become seed categories plus category rules; an edited seed
    row and every other row becomes one
    condition and one `book` or `skip` action (`rules.v1_to_v2`). Guarded
    like the v1 migration, so a failure leaves nothing behind and v1 stays in
    force.
    """
    if _rules_v2_migrated(conn) or not _rules_migrated(conn):
        return 0
    notes: list[dict] = []
    now = _iso_now()

    def work() -> int:
        rows = conn.execute("SELECT * FROM transaction_rules ORDER BY id").fetchall()
        rules = [
            rule_engine.Rule(
                id=r["id"], ledger=r["ledger"], source=r["source"], field=r["field"],
                match_kind=r["match_kind"], match_value=r["match_value"],
                action=r["action"], target=r["target"], priority=r["priority"],
                enabled=bool(r["enabled"]), origin=r["origin"], note=r["note"],
            )
            for r in rows
        ]
        cache: dict[str, int | None] = {}
        for row, rule in zip(rows, rules):
            try:
                if rule.origin == SEED_ORIGIN and _is_shipped_seed_shape(rule):
                    converted = _seed_rule(
                        rule, _seed_category_id(conn, rule.target, cache, notes),
                    )
                elif rule.origin == SEED_ORIGIN:
                    converted = _seed_rule(rule, None)
                    notes.append({"rule_id": rule.id, "reason": "seed-edited"})
                else:
                    converted = rule_engine.v1_to_v2(rule)
            except ValueError:
                # v1 compiles this row to nothing at load, so dropping it
                # changes no booking; the note keeps it findable.
                notes.append({"rule_id": rule.id, "reason": "not-convertible"})
                continue
            _insert_rule_v2(
                conn, converted, rule_id=rule.id,
                created_at=row["created_at"], updated_at=row["updated_at"],
            )
        notes.extend(_seed_shadow_notes(rules))
        _carry_rule_sequence(conn)
        if notes:
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (_RULES_V2_MIGRATION_NOTES, json.dumps(notes)),
            )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_RULES_V2_MIGRATION_SENTINEL, now),
        )
        return len(notes)

    return _run_guarded(
        conn, "transaction_rules_v2_migration", work,
        "transaction_rules_v2 migration failed; rules are refused until it runs",
    )


def seed_transaction_rules_v2(conn: sqlite3.Connection) -> int:
    """Write the shipped `MONARCH_CATEGORY_MAP` as categories and rules. Runs once.

    Only on a database that never ran the v1 seed, whose seed rows the v2
    migration converts instead, and only after the v2 migration succeeded.
    Also seeds the `business` tag. Seeded rows are deletable and a deleted one
    does not come back.
    """
    if (
        not _rules_v2_migrated(conn)
        or _has_meta(conn, _RULES_SEED_SENTINEL)
        or _has_meta(conn, _RULES_V2_SEED_SENTINEL)
    ):
        return 0
    from istota.money.core.transactions import MONARCH_CATEGORY_MAP

    now = _iso_now()

    def work() -> int:
        cache: dict[str, int | None] = {}
        notes: list[dict] = []
        count = 0
        for category, account in MONARCH_CATEGORY_MAP.items():
            rule = rule_engine.Rule(
                id=0, ledger="", source="", field="category", match_kind="iexact",
                match_value=category, action="posting_account", target=account,
                priority=_SEED_PRIORITY, enabled=True, origin=SEED_ORIGIN, note="",
            )
            converted = _seed_rule(rule, _seed_category_id(conn, account, cache, notes))
            del converted["id"]
            _insert_rule_v2(conn, converted, created_at=now)
            count += 1
        for note in notes:
            logger.warning("transaction rule seed: %s", note["reason"])
        conn.execute(
            "INSERT OR IGNORE INTO money_tags(name, origin, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (_SEED_TAG, SEED_ORIGIN, now, now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_RULES_V2_SEED_SENTINEL, now),
        )
        return count

    return _run_guarded(
        conn, "transaction_rules_v2_seed", work,
        "transaction_rules_v2 seed failed; no shipped categories",
    )


# A rule keyed on nothing but these says what the source called the row, which
# is a suggestion rather than an answer once nobody maintains it there (#1289).
_SOURCE_CATEGORY_FIELDS = frozenset({"category", "subcategory", "type"})


def _mark_source_category_hints(conn: sqlite3.Connection) -> int:
    """Mark every rule whose conditions are only source category, subcategory
    or type a hint. Runs once, after the v2 migration and seeds.

    Rules with any other condition stay firm, and nothing is deleted or
    reclassified, so every stored row and booking stays as it is; the model
    replaces a category only on a row classified again. The ids marked are
    kept in `schema_meta`.
    """
    if not _rules_v2_migrated(conn) or _has_meta(conn, _RULES_V2_HINTS_SENTINEL):
        return 0

    def work() -> int:
        marked = []
        for row in conn.execute(
            "SELECT id, conditions_json FROM transaction_rules_v2"
            " WHERE hint = 0 AND origin != ? ORDER BY id",
            (SEED_ORIGIN,),
        ).fetchall():
            conditions = _json_list(row["conditions_json"])
            if conditions and all(
                isinstance(c, dict) and c.get("field") in _SOURCE_CATEGORY_FIELDS
                for c in conditions
            ):
                marked.append(row["id"])
        conn.executemany(
            "UPDATE transaction_rules_v2 SET hint = 1 WHERE id = ?",
            [(rule_id,) for rule_id in marked],
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_RULES_V2_HINTS_MARKED, json.dumps(marked)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_RULES_V2_HINTS_SENTINEL, _iso_now()),
        )
        if marked:
            logger.info("transaction rules: %d source-category rules marked hints", len(marked))
        return len(marked)

    return _run_guarded(
        conn, "transaction_rules_v2_hints", work,
        "marking source-category rules as hints failed; they stay firm",
    )


def hint_rule_ids(db_path: Path | str) -> frozenset[int]:
    """The ids of every rule the model may overrule: hints and shipped rules."""
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            return frozenset()
        return frozenset(
            row["id"] for row in conn.execute(
                "SELECT id FROM transaction_rules_v2 WHERE hint = 1 OR origin = ?",
                (SEED_ORIGIN,),
            )
        )


FIDELITY_SOURCE = "fidelity-fullview-csv"
_FIDELITY_V1_SEED_SENTINEL = "fidelity_category_rules_seeded_at"
_FIDELITY_SEED_SENTINEL = "fidelity_category_rules_v2_seeded_at"


def _fidelity_seed_file() -> dict:
    from importlib.resources import files

    resource = files("istota.money").joinpath("data/fidelity_categories.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def fidelity_category_pairs() -> list[dict]:
    """The shipped Full View pairs: `category`, `subcategory`, the Monarch
    category name it means (`monarch`) and its fallback `account`."""
    return _fidelity_seed_file()["pairs"]


def fidelity_v1_pairs() -> list[tuple[str, str]]:
    """The `(category, subcategory)` pairs the first, guessed seed wrote."""
    return [(c, s) for c, s in _fidelity_seed_file()["v1_pairs"]]


def _monarch_name_categories(
    conn: sqlite3.Connection, *, sources: tuple[str, ...], seed_only: bool,
) -> dict[str, int]:
    """Lowercased Monarch category name -> the category a rule points it at.

    A rule counts when its one condition is `category iexact <name>` and an
    action is `category` naming an existing category. The first rule in
    `(priority, id)` order wins, as it would at classification. `seed_only`
    reads the shipped seed rules, enabled or not, since a seed category is a
    fact of the seed; otherwise the enabled rules that are not seed rules, the
    user's live mapping.
    """
    placeholders = ", ".join("?" for _ in sources)
    sql = (
        "SELECT conditions_json, actions_json FROM transaction_rules_v2 "
        f"WHERE source IN ({placeholders})"
    )
    params: list = [*sources, SEED_ORIGIN]
    if seed_only:
        sql += " AND origin = ?"
    else:
        sql += " AND enabled = 1 AND origin != ?"
    existing = _category_ids(conn)
    found: dict[str, int] = {}
    for row in conn.execute(sql + " ORDER BY priority, id", params):
        conditions = _json_list(row["conditions_json"])
        if len(conditions) != 1 or not isinstance(conditions[0], dict):
            continue
        condition = conditions[0]
        value = condition.get("value")
        if (
            condition.get("field") != "category"
            or condition.get("op") != "iexact"
            or not isinstance(value, str)
        ):
            continue
        name = value.lower()
        if name in found:
            continue
        for action in _json_list(row["actions_json"]):
            if (
                isinstance(action, dict)
                and action.get("type") == "category"
                and action.get("category_id") in existing
            ):
                found[name] = action["category_id"]
                break
    return found


def _folded_conditions_key(conditions: list) -> str:
    """`conditions_key` with `iexact` values lowercased, so two rules matching
    the same rows (`Electronics & Software`, `Electronics & software`) agree."""
    folded = []
    for condition in conditions:
        if not isinstance(condition, dict):
            continue
        value = condition.get("value")
        if condition.get("op") == "iexact" and isinstance(value, str):
            value = value.lower()
        folded.append({
            "field": condition.get("field"), "op": condition.get("op"), "value": value,
        })
    return rule_engine.conditions_key(folded)


def _fidelity_folded_keys(conn: sqlite3.Connection) -> set[str]:
    return {
        _folded_conditions_key(_json_list(row["conditions_json"]))
        for row in conn.execute(
            "SELECT conditions_json FROM transaction_rules_v2 WHERE source = ?",
            (FIDELITY_SOURCE,),
        )
    }


def _retire_fidelity_v1_seed(conn: sqlite3.Connection) -> set[tuple[str, str]]:
    """Delete the v1 seed rules nobody touched; return the v1 pairs a user deleted.

    A rule still in its seeded shape (origin `seed`, never updated) goes, and
    v2 writes its own pairs in its place. An edited rule stays and keeps its
    conditions, so v2 leaves that pair to it. A v1 pair with no rule at all
    was deleted by the user, and v2 does not bring the same pair back.
    """
    stored = _fidelity_folded_keys(conn)
    deleted: set[tuple[str, str]] = set()
    for category, subcategory in fidelity_v1_pairs():
        key = _folded_conditions_key([
            {"field": "category", "op": "iexact", "value": category},
            {"field": "subcategory", "op": "iexact", "value": subcategory},
        ])
        if key not in stored:
            deleted.add((category.lower(), subcategory.lower()))
    conn.execute(
        "DELETE FROM transaction_rules_v2 WHERE source = ? AND origin = ? "
        "AND updated_at = created_at",
        (FIDELITY_SOURCE, SEED_ORIGIN),
    )
    return deleted


def seed_fidelity_category_rules(conn: sqlite3.Connection) -> int:
    """Write the shipped Fidelity Full View pairs as category rules. Runs once.

    One rule per pair, scoped to `fidelity-fullview-csv`, matching the
    category and subcategory case-insensitively at the seed priority. Each
    pair's category is, in order: the one an enabled `monarch-api` rule
    `category iexact <monarch>` points at (the user's own, after the
    conversion); the seed category for that Monarch name; the category booking
    to the pair's `account`, or a new seed category. So a Fidelity row and a
    Monarch row meaning the same thing land in one category. A pair whose
    conditions another rule already has is left to that rule.

    This is seed v2. On a database the first seed ran on, its untouched rules
    are replaced and a pair the user deleted stays deleted
    (`_retire_fidelity_v1_seed`). Waits for the v2 migration, like the Monarch
    seed; seeded rows are deletable and a deleted one does not come back.
    """
    if not _rules_v2_migrated(conn) or _has_meta(conn, _FIDELITY_SEED_SENTINEL):
        return 0
    now = _iso_now()

    def work() -> int:
        pairs = fidelity_category_pairs()
        deleted_v1: set[tuple[str, str]] = set()
        if _has_meta(conn, _FIDELITY_V1_SEED_SENTINEL):
            deleted_v1 = _retire_fidelity_v1_seed(conn)
        users = _monarch_name_categories(conn, sources=("monarch-api",), seed_only=False)
        seeds = _monarch_name_categories(conn, sources=("", "monarch-api"), seed_only=True)
        taken = _fidelity_folded_keys(conn)
        cache: dict[str, int | None] = {}
        notes: list[dict] = []
        category_ids = _category_ids(conn)
        count = 0
        for pair in pairs:
            if (pair["category"].lower(), pair["subcategory"].lower()) in deleted_v1:
                continue
            conditions = [
                {"field": "category", "op": "iexact", "value": pair["category"]},
                {"field": "subcategory", "op": "iexact", "value": pair["subcategory"]},
            ]
            folded = _folded_conditions_key(conditions)
            if folded in taken:
                continue
            taken.add(folded)
            name = pair["monarch"].lower()
            category_id = users.get(name) or seeds.get(name)
            if category_id is None:
                category_id = _seed_category_id(conn, pair["account"], cache, notes)
            if category_id is None:
                action: dict = {"type": "book", "slot": "posting", "account": pair["account"]}
            else:
                category_ids.add(category_id)
                action = {"type": "category", "category_id": category_id}
            rule = rule_engine.validate_rule_v2({
                "source": FIDELITY_SOURCE,
                "priority": _SEED_PRIORITY,
                "origin": SEED_ORIGIN,
                "conditions": conditions,
                "actions": [action],
            }, category_ids=category_ids)
            _insert_rule_v2(conn, rule, created_at=now)
            count += 1
        for note in notes:
            logger.warning("fidelity category seed: %s", note["reason"])
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (_FIDELITY_SEED_SENTINEL, now),
        )
        return count

    return _run_guarded(
        conn, "fidelity_category_rules_seed", work,
        "fidelity category seed failed; no shipped Fidelity rules",
    )


# --- CRUD ---------------------------------------------------------------------


def _rule_search_text(rule: dict, labels: dict[int, str]) -> str:
    parts = [rule["name"], rule["note"]]
    for condition in rule["conditions"]:
        value = condition.get("value") if isinstance(condition, dict) else None
        if isinstance(value, dict):
            parts.extend(str(v) for v in value.values())
        elif value is not None:
            parts.append(str(value))
    for action in rule["actions"]:
        if not isinstance(action, dict):
            continue
        for key in ("payee", "notes", "account"):
            if isinstance(action.get(key), str):
                parts.append(action[key])
        if isinstance(action.get("add"), list):
            parts.extend(str(name) for name in action["add"])
        if action.get("type") == "category":
            parts.append(labels.get(action.get("category_id"), ""))
        if action.get("type") == "split" and isinstance(action.get("parts"), list):
            for part in action["parts"]:
                if not isinstance(part, dict):
                    continue
                if isinstance(part.get("tags"), list):
                    parts.extend(str(name) for name in part["tags"])
                if part.get("category_id") is not None:
                    parts.append(labels.get(part["category_id"], ""))
    return "\n".join(parts).lower()


def list_transaction_rules(
    db_path: Path | str,
    *,
    source: str | None = None,
    q: str | None = None,
    origin: str | None = None,
    include_disabled: bool = True,
) -> list[dict]:
    """Every rule, in evaluation order, narrowed by the editor's filters.

    `source` is exact: `''` lists the any-source rules, not every rule. `q`
    matches the rule name, condition values and action targets, category
    labels included, case-insensitively. Raises `RulesNotMigratedError`
    before the v2 migration.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        sql = "SELECT * FROM transaction_rules_v2"
        where: list[str] = []
        params: list[Any] = []
        if source is not None:
            where.append("source = ?")
            params.append(source)
        if origin is not None:
            where.append("origin = ?")
            params.append(origin)
        if not include_disabled:
            where.append("enabled = 1")
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY priority, id"
        rules = [_rule_v2_dict(r) for r in conn.execute(sql, params).fetchall()]
        if q:
            labels = {
                row["id"]: category_model.category_label(_category_from_dict(
                    {**dict(row), "ledger_accounts": {}},
                ))
                for row in conn.execute("SELECT * FROM money_categories").fetchall()
            }
            needle = q.lower()
            rules = [r for r in rules if needle in _rule_search_text(r, labels)]
        return rules


def get_transaction_rule(db_path: Path | str, rule_id: int) -> dict | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        return _fetch_rule_v2(conn, rule_id)


def create_transaction_rule(db_path: Path | str, **fields: Any) -> dict:
    """Validate and store one rule. Raises on a bad field or a duplicate key.

    `origin` defaults to `user`. Tags the rule adds get a row each.
    """
    _reject_seed_origin(fields)
    init_db(db_path)
    with _connect(db_path) as conn:
        # The key index is not unique, so the duplicate check below is the
        # only guard; holding the write lock keeps two writers from both passing it.
        conn.execute("BEGIN IMMEDIATE")
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        clean = rule_engine.validate_rule_v2(
            {"origin": _USER_ORIGIN, **fields}, category_ids=_category_ids(conn),
        )
        clean["conditions"] = _resolve_account_conditions(
            conn, clean["source"], clean["conditions"], strict=True,
        )
        duplicate = _rule_with_key(
            conn, clean["source"], rule_engine.conditions_key(clean["conditions"]), None,
        )
        if duplicate is not None:
            raise _duplicate_rule_error(duplicate)
        _ensure_tag_rows(conn, _rule_tags(clean["actions"]))
        return _fetch_rule_v2(conn, _insert_rule_v2(conn, clean))


def update_transaction_rule(
    db_path: Path | str, rule_id: int, **fields: Any,
) -> dict | None:
    """Replace a stored rule with `fields`, validated whole.

    A PUT, not a patch: a field left out takes its default. `origin` is kept
    from the stored row unless given, except that an edited seed rule becomes
    the user's. The key refusal applies only when the
    update changes the rule's own `(source, conditions)`, so a migrated rule
    sharing its key with another stays editable. `None` back means no such
    rule.
    """
    unknown = sorted(set(fields) - set(rule_engine.RULE_V2_FIELDS))
    if unknown:
        raise ValueError("unknown rule field(s): " + ", ".join(unknown))
    _reject_seed_origin(fields)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")  # as in create_transaction_rule
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        row = conn.execute(
            "SELECT * FROM transaction_rules_v2 WHERE id = ?", (rule_id,),
        ).fetchone()
        if row is None:
            return None
        # An edited seed rule is the user's. Whether the model may still
        # overrule it is the `hint` the caller sends, which the editor and
        # `rule_clauses.write_rule` carry from the stored rule, a seed's as true.
        stored_origin = _USER_ORIGIN if row["origin"] == SEED_ORIGIN else row["origin"]
        clean = rule_engine.validate_rule_v2(
            {"origin": stored_origin, **fields}, category_ids=_category_ids(conn),
        )
        clean["conditions"] = _resolve_account_conditions(
            conn, clean["source"], clean["conditions"], strict=True,
        )
        key = rule_engine.conditions_key(clean["conditions"])
        if (clean["source"], key) != (row["source"], row["conditions_key"]):
            duplicate = _rule_with_key(conn, clean["source"], key, rule_id)
            if duplicate is not None:
                raise _duplicate_rule_error(duplicate)
        _ensure_tag_rows(conn, _rule_tags(clean["actions"]))
        conn.execute(
            "UPDATE transaction_rules_v2 SET name = ?, source = ?, priority = ?, "
            "enabled = ?, origin = ?, note = ?, hint = ?, conditions_json = ?, "
            "conditions_key = ?, actions_json = ?, updated_at = ? WHERE id = ?",
            (clean["name"], clean["source"], clean["priority"],
             int(clean["enabled"]), clean["origin"], clean["note"], int(clean["hint"]),
             json.dumps(clean["conditions"], ensure_ascii=False), key,
             json.dumps(clean["actions"], ensure_ascii=False), _iso_now(), rule_id),
        )
        return _fetch_rule_v2(conn, rule_id)


def delete_transaction_rule(db_path: Path | str, rule_id: int) -> bool:
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        cur = conn.execute(
            "DELETE FROM transaction_rules_v2 WHERE id = ?", (rule_id,),
        )
        return cur.rowcount > 0


def load_rules_for_run(db_path: Path | str, source: str) -> list[rule_engine.RuleV2]:
    """The enabled rules for `source` (and the any-source ones), in evaluation order.

    A v2 rule has no ledger scope, so one run's ledger does not narrow them.
    Raises `RulesNotMigratedError` before the v2 migration, rather than let an
    import book without the user's rules.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        rows = conn.execute(
            "SELECT * FROM transaction_rules_v2 WHERE enabled = 1 "
            "AND (source = '' OR source = ?) ORDER BY priority, id",
            (source,),
        ).fetchall()
        return [rule_engine.to_rule_v2(_rule_v2_dict(r)) for r in rows]


# =============================================================================
# Categories and tags
# =============================================================================
#
# The rows a v2 rule classifies into. Validation is `core/categories.py`'s;
# this half owns uniqueness, the per-ledger accounts and the delete refusal.
#
# **A row a rule names cannot be deleted, only archived.** Rules name a
# category by id and a tag by name, inside `transaction_rules_v2.actions_json`.
# `_rule_v2_actions` is the one reader of that column here, and answers no
# rules while the table does not exist yet, so the refusal is in place before
# the v2 store is and needs nothing more once it lands.


class InUseError(ValueError):
    """A delete refused because rules or ledger routes still name the row.

    The route answers 409.
    """

    def __init__(self, rule_ids: list[int], ledgers: list[str] = ()):
        self.rule_ids = list(rule_ids)
        self.ledgers = list(ledgers)
        parts: list[str] = []
        count = len(self.rule_ids)
        if count or not self.ledgers:
            parts.append(f"{count} rule{'' if count == 1 else 's'}")
        if self.ledgers:
            plural = "" if len(self.ledgers) == 1 else "s"
            parts.append(f"the {', '.join(self.ledgers)} ledger route{plural}")
        super().__init__("used by " + " and ".join(parts))


_CATEGORY_COLUMNS = (
    "id", "name", "group_name", "kind", "account", "archived", "origin",
    "sort", "note", "created_at", "updated_at",
)
_TAG_COLUMNS = (
    "id", "name", "color", "description", "archived", "origin",
    "created_at", "updated_at",
)
_USER_ORIGIN = "user"


def _rule_v2_actions(conn: sqlite3.Connection) -> list[tuple[int, list[dict]]]:
    """Every v2 rule's parsed actions, in id order; none before the table exists.

    A row whose actions do not parse names nothing: it is a hand-edited row the
    engine drops at load, so it must not pin a category either.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        ("transaction_rules_v2",),
    ).fetchone()
    if exists is None:
        return []
    out: list[tuple[int, list[dict]]] = []
    for row in conn.execute(
        "SELECT id, actions_json FROM transaction_rules_v2 ORDER BY id",
    ).fetchall():
        try:
            actions = json.loads(row["actions_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(actions, list):
            out.append((row["id"], [a for a in actions if isinstance(a, dict)]))
    return out


def _add_reference(refs: dict, key: Any, rule_id: int) -> None:
    ids = refs.setdefault(key, [])
    if not ids or ids[-1] != rule_id:
        ids.append(rule_id)


def _category_references(conn: sqlite3.Connection) -> dict[int, list[int]]:
    """Rule ids per category a `category` action or a split part names."""
    refs: dict[int, list[int]] = {}
    for rule_id, actions in _rule_v2_actions(conn):
        for action in actions:
            named = [part.get("category_id") for part in _split_parts(action)]
            if action.get("type") == "category":
                named.append(action.get("category_id"))
            for category_id in named:
                if isinstance(category_id, int) and not isinstance(category_id, bool):
                    _add_reference(refs, category_id, rule_id)
    return refs


def _tag_references(conn: sqlite3.Connection) -> dict[str, list[int]]:
    """Rule ids per tag a `tags` action or a split part adds."""
    refs: dict[str, list[int]] = {}
    for rule_id, actions in _rule_v2_actions(conn):
        for action in actions:
            lists = [part.get("tags") for part in _split_parts(action)]
            if action.get("type") == "tags":
                lists.append(action.get("add"))
            for names in lists:
                if not isinstance(names, list):
                    continue
                for name in names:
                    if isinstance(name, str):
                        _add_reference(refs, name.lower(), rule_id)
    return refs


def _ledger_accounts(
    conn: sqlite3.Connection, category_id: int | None = None,
) -> dict[int, dict[str, str]]:
    sql = "SELECT category_id, ledger, account FROM category_ledger_accounts"
    params: tuple = ()
    if category_id is not None:
        sql += " WHERE category_id = ?"
        params = (category_id,)
    out: dict[int, dict[str, str]] = {}
    for row in conn.execute(sql + " ORDER BY ledger", params).fetchall():
        out.setdefault(row["category_id"], {})[row["ledger"]] = row["account"]
    return out


def _category_dict(
    row: sqlite3.Row,
    ledgers: dict[int, dict[str, str]],
    refs: dict[int, list[int]],
) -> dict:
    out = {key: row[key] for key in _CATEGORY_COLUMNS}
    out["archived"] = bool(out["archived"])
    out["ledger_accounts"] = dict(ledgers.get(row["id"], {}))
    out["label"] = category_model.category_label(_category_from_dict(out))
    out["rule_count"] = len(refs.get(row["id"], []))
    return out


def _category_from_dict(d: dict) -> category_model.Category:
    return category_model.Category(
        id=d["id"], name=d["name"], group_name=d["group_name"], kind=d["kind"],
        account=d["account"], archived=bool(d["archived"]), origin=d["origin"],
        ledger_accounts=dict(d.get("ledger_accounts") or {}),
    )


def _fetch_category(conn: sqlite3.Connection, category_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM money_categories WHERE id = ?", (category_id,),
    ).fetchone()
    if row is None:
        return None
    return _category_dict(
        row, _ledger_accounts(conn, category_id), _category_references(conn),
    )


def _find_duplicate_category(
    conn: sqlite3.Connection, group_name: str, name: str, exclude_id: int | None,
) -> int | None:
    row = conn.execute(
        "SELECT id FROM money_categories "
        "WHERE lower(group_name) = lower(?) AND lower(name) = lower(?) AND id IS NOT ?",
        (group_name, name, exclude_id),
    ).fetchone()
    return row["id"] if row is not None else None


def _duplicate_category_error(category_id: int) -> ValueError:
    # The id and never the name, as for a duplicate rule.
    return category_model.with_field(
        ValueError(
            f"a category with this group and name already exists (id {category_id})",
        ),
        "name",
    )


def _write_ledger_accounts(
    conn: sqlite3.Connection, category_id: int, ledgers: dict[str, str],
) -> None:
    conn.execute(
        "DELETE FROM category_ledger_accounts WHERE category_id = ?", (category_id,),
    )
    for ledger, account in ledgers.items():
        conn.execute(
            "INSERT INTO category_ledger_accounts(category_id, ledger, account) "
            "VALUES (?, ?, ?)",
            (category_id, ledger, account),
        )


def _insert_category(
    conn: sqlite3.Connection, clean: dict, *, origin: str = _USER_ORIGIN,
) -> int:
    now = _iso_now()
    cur = conn.execute(
        "INSERT INTO money_categories(name, group_name, kind, account, archived, "
        "origin, sort, note, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (clean["name"], clean["group_name"], clean["kind"], clean["account"],
         int(clean["archived"]), origin, clean["sort"], clean["note"], now, now),
    )
    _write_ledger_accounts(conn, cur.lastrowid, clean["ledger_accounts"])
    return cur.lastrowid


def list_categories(
    db_path: Path | str, *, include_archived: bool = True,
) -> list[dict]:
    """Every category, grouped by `group_name` (ungrouped first), then by `sort`."""
    init_db(db_path)
    sql = "SELECT * FROM money_categories"
    if not include_archived:
        sql += " WHERE archived = 0"
    sql += " ORDER BY lower(group_name), sort, lower(name), id"
    with _connect(db_path) as conn:
        ledgers = _ledger_accounts(conn)
        refs = _category_references(conn)
        return [
            _category_dict(row, ledgers, refs)
            for row in conn.execute(sql).fetchall()
        ]


def get_category(db_path: Path | str, category_id: int) -> dict | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        return _fetch_category(conn, category_id)


def load_categories(db_path: Path | str) -> dict[int, category_model.Category]:
    """Every category by id, archived included: a rule naming one still resolves."""
    return {
        c["id"]: _category_from_dict(c) for c in list_categories(db_path)
    }


def create_category(db_path: Path | str, **fields: Any) -> dict:
    """Validate and store one user category. Raises on a bad field or a duplicate."""
    clean = category_model.validate_category_fields(fields)
    init_db(db_path)
    with _connect(db_path) as conn:
        duplicate = _find_duplicate_category(
            conn, clean["group_name"], clean["name"], None,
        )
        if duplicate is not None:
            raise _duplicate_category_error(duplicate)
        category_id = _insert_category(conn, clean)
        return _fetch_category(conn, category_id)


def update_category(
    db_path: Path | str, category_id: int, **fields: Any,
) -> dict | None:
    """Merge a change onto a stored category, validate the whole, store it.

    ``ledger_accounts``, when given, replaces the category's whole map; absent,
    the map is left alone. `None` back means no such category.
    """
    unknown = sorted(set(fields) - set(category_model.CATEGORY_FIELDS))
    if unknown:
        raise ValueError("unknown category field(s): " + ", ".join(unknown))
    init_db(db_path)
    with _connect(db_path) as conn:
        current = _fetch_category(conn, category_id)
        if current is None:
            return None
        merged = {key: current[key] for key in category_model.CATEGORY_FIELDS}
        merged.update(fields)
        clean = category_model.validate_category_fields(merged)
        duplicate = _find_duplicate_category(
            conn, clean["group_name"], clean["name"], category_id,
        )
        if duplicate is not None:
            raise _duplicate_category_error(duplicate)
        conn.execute(
            "UPDATE money_categories SET name = ?, group_name = ?, kind = ?, "
            "account = ?, archived = ?, sort = ?, note = ?, updated_at = ? "
            "WHERE id = ?",
            (clean["name"], clean["group_name"], clean["kind"], clean["account"],
             int(clean["archived"]), clean["sort"], clean["note"], _iso_now(),
             category_id),
        )
        if "ledger_accounts" in fields:
            _write_ledger_accounts(conn, category_id, clean["ledger_accounts"])
        return _fetch_category(conn, category_id)


def archive_category(
    db_path: Path | str, category_id: int, archived: bool = True,
) -> dict | None:
    return update_category(db_path, category_id, archived=archived)


def set_category_ledger_account(
    db_path: Path | str, category_id: int, ledger: str, account: str | None,
) -> dict | None:
    """Set or clear one ledger's account for a category. `None` or `''` clears."""
    key = category_model.validate_ledger_name(ledger)
    if account not in (None, ""):
        account = category_model.validate_ledger_account(account, "account")
    init_db(db_path)
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM money_categories WHERE id = ?", (category_id,),
        ).fetchone()
        if exists is None:
            return None
        if account in (None, ""):
            conn.execute(
                "DELETE FROM category_ledger_accounts "
                "WHERE category_id = ? AND ledger = ?",
                (category_id, key),
            )
        else:
            conn.execute(
                "INSERT INTO category_ledger_accounts(category_id, ledger, account) "
                "VALUES (?, ?, ?) ON CONFLICT(category_id, ledger) "
                "DO UPDATE SET account = excluded.account",
                (category_id, key, account),
            )
        conn.execute(
            "UPDATE money_categories SET updated_at = ? WHERE id = ?",
            (_iso_now(), category_id),
        )
        return _fetch_category(conn, category_id)


def delete_category(db_path: Path | str, category_id: int) -> bool:
    """Delete one category. Raises `InUseError` while a rule names it."""
    init_db(db_path)
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT 1 FROM money_categories WHERE id = ?", (category_id,),
        ).fetchone()
        if exists is None:
            return False
        rule_ids = _category_references(conn).get(category_id)
        if rule_ids:
            raise InUseError(rule_ids)
        conn.execute(
            "DELETE FROM category_ledger_accounts WHERE category_id = ?",
            (category_id,),
        )
        conn.execute("DELETE FROM money_categories WHERE id = ?", (category_id,))
        return True


def import_categories_from_accounts(
    db_path: Path | str, accounts: list[str],
) -> tuple[list[dict], list[dict]]:
    """One derived user category per account, in one transaction.

    An account a category already books to is skipped (``used``), as is one
    whose derived group and name another category holds (``exists``). Whether
    the accounts are open in a ledger is the caller's check. Returns
    ``(created, skipped)``.
    """
    cleaned: list[tuple[str, dict]] = []
    for index, account in enumerate(accounts):
        try:
            group, name, kind = category_model.derive_from_account(account)
        except ValueError as exc:
            raise category_model.with_field(exc, f"accounts[{index}]") from None
        cleaned.append((account, category_model.validate_category_fields({
            "name": name, "group_name": group, "kind": kind, "account": account,
        })))
    init_db(db_path)
    created_ids: list[int] = []
    skipped: list[dict] = []
    with _connect(db_path) as conn:
        for account, clean in cleaned:
            used = conn.execute(
                "SELECT id FROM money_categories WHERE account = ? ORDER BY id",
                (account,),
            ).fetchone()
            if used is not None:
                skipped.append({
                    "account": account, "reason": "used", "category_id": used["id"],
                })
                continue
            duplicate = _find_duplicate_category(
                conn, clean["group_name"], clean["name"], None,
            )
            if duplicate is not None:
                skipped.append({
                    "account": account, "reason": "exists", "category_id": duplicate,
                })
                continue
            created_ids.append(_insert_category(conn, clean))
        created = [_fetch_category(conn, cid) for cid in created_ids]
    return created, skipped


class LedgerNotFoundError(LookupError):
    """No configured ledger has the name asked for."""


class LedgerUnreadableError(Exception):
    """The ledger's open accounts could not be read."""


def import_categories_from_ledger(
    db_path: Path | str, ledgers: list[dict], ledger: str, accounts: list[str],
) -> tuple[list[dict], list[dict]]:
    """`import_categories_from_accounts`, for accounts open in one named ledger.

    ``ledgers`` is the user's ``[{"name", "path"}]``, matched case-blind. Every
    account must be open in it, or nothing is written and the `ValueError`
    names the first that is not by ``accounts[i]``. The one implementation
    behind the HTTP import, `istota money categories import-accounts` and the
    skill's.
    """
    from istota.money.core.ledger import list_open_accounts

    path = next(
        (entry["path"] for entry in ledgers if entry["name"].lower() == ledger.lower()),
        None,
    )
    if path is None:
        raise LedgerNotFoundError("ledger not found")
    try:
        opened = set(list_open_accounts(path, require_readable=True))
    except ValueError as exc:
        raise LedgerUnreadableError(str(exc)) from exc
    for index, account in enumerate(accounts):
        if account not in opened:
            raise category_model.with_field(
                ValueError("account is not open in this ledger"), f"accounts[{index}]",
            )
    return import_categories_from_accounts(db_path, accounts)


def _tag_dict(row: sqlite3.Row, refs: dict[str, list[int]]) -> dict:
    out = {key: row[key] for key in _TAG_COLUMNS}
    out["archived"] = bool(out["archived"])
    out["rule_count"] = len(refs.get(row["name"], []))
    return out


def _fetch_tag(conn: sqlite3.Connection, tag_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM money_tags WHERE id = ?", (tag_id,)).fetchone()
    return _tag_dict(row, _tag_references(conn)) if row is not None else None


def _duplicate_tag(conn: sqlite3.Connection, name: str, exclude_id: int | None) -> None:
    row = conn.execute(
        "SELECT id FROM money_tags WHERE name = ? AND id IS NOT ?", (name, exclude_id),
    ).fetchone()
    if row is not None:
        raise category_model.with_field(
            ValueError(f"a tag with this name already exists (id {row['id']})"),
            "name",
        )


def list_tags(db_path: Path | str, *, include_archived: bool = True) -> list[dict]:
    init_db(db_path)
    sql = "SELECT * FROM money_tags"
    if not include_archived:
        sql += " WHERE archived = 0"
    with _connect(db_path) as conn:
        refs = _tag_references(conn)
        return [
            _tag_dict(row, refs)
            for row in conn.execute(sql + " ORDER BY name").fetchall()
        ]


def get_tag(db_path: Path | str, tag_id: int) -> dict | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        return _fetch_tag(conn, tag_id)


def get_tag_by_name(db_path: Path | str, name: str) -> dict | None:
    """The tag a command line names, matched as stored (lowercased). Raises
    `ValueError` for a name no tag could have."""
    clean = category_model.validate_tag_name(name)
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute("SELECT id FROM money_tags WHERE name = ?", (clean,)).fetchone()
        return _fetch_tag(conn, row["id"]) if row is not None else None


def create_tag(db_path: Path | str, **fields: Any) -> dict:
    clean = category_model.validate_tag_fields(fields)
    init_db(db_path)
    now = _iso_now()
    with _connect(db_path) as conn:
        _duplicate_tag(conn, clean["name"], None)
        cur = conn.execute(
            "INSERT INTO money_tags(name, color, description, archived, origin, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (clean["name"], clean["color"], clean["description"],
             int(clean["archived"]), _USER_ORIGIN, now, now),
        )
        return _fetch_tag(conn, cur.lastrowid)


def update_tag(db_path: Path | str, tag_id: int, **fields: Any) -> dict | None:
    """Merge a change onto a stored tag. `None` back means no such tag.

    Rules, routes and stored transactions name a tag by its name, so a rename
    rewrites every one of them in the same transaction (`_rename_tag_refs`).
    The ledger entries are the caller's: `intake_ops.update_tag` re-books the
    renamed rows, and is the way every surface renames a tag.
    """
    unknown = sorted(set(fields) - set(category_model.TAG_FIELDS))
    if unknown:
        raise ValueError("unknown tag field(s): " + ", ".join(unknown))
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM money_tags WHERE id = ?", (tag_id,),
        ).fetchone()
        if row is None:
            return None
        merged = {key: row[key] for key in category_model.TAG_FIELDS}
        merged["archived"] = bool(merged["archived"])
        merged.update(fields)
        clean = category_model.validate_tag_fields(merged)
        if clean["name"] != row["name"]:
            _duplicate_tag(conn, clean["name"], tag_id)
            _rename_tag_refs(conn, row["name"], clean["name"])
        conn.execute(
            "UPDATE money_tags SET name = ?, color = ?, description = ?, "
            "archived = ?, updated_at = ? WHERE id = ?",
            (clean["name"], clean["color"], clean["description"],
             int(clean["archived"]), _iso_now(), tag_id),
        )
        return _fetch_tag(conn, tag_id)


def _renamed_tag_list(names: Any, old: str, new: str) -> list | None:
    """`names` with `old` replaced by `new`, or None when it does not name `old`."""
    if not isinstance(names, list):
        return None
    if not any(isinstance(name, str) and name.lower() == old for name in names):
        return None
    out: list = []
    for name in names:
        if isinstance(name, str) and name.lower() == old:
            name = new
        if name not in out:
            out.append(name)
    return out


def _rename_tag_refs(conn: sqlite3.Connection, old: str, new: str) -> None:
    """Every stored mention of tag `old` renamed to `new`, in the caller's transaction.

    A rule's `tags` action and split parts, a `tagged` route, and a stored
    transaction's `tags_json`, `rule_tags_json` and split parts in
    `splits_json` (`updated_at` bumped, so a reclassify or source-change
    pass that read the row first fails its guarded update).
    A rule condition on `tag` reads the source's own tags, not these, and is
    left alone, as is the legacy sync's `tags_out` record of what it booked.
    """
    now = _iso_now()
    if _has_table(conn, "transaction_rules_v2"):
        for row in conn.execute(
            "SELECT id, actions_json FROM transaction_rules_v2 ORDER BY id",
        ).fetchall():
            try:
                actions = json.loads(row["actions_json"])
            except (TypeError, ValueError):
                continue
            if not isinstance(actions, list):
                continue
            changed = False
            for action in actions:
                if isinstance(action, dict) and action.get("type") == "tags":
                    renamed = _renamed_tag_list(action.get("add"), old, new)
                    if renamed is not None:
                        action["add"] = renamed
                        changed = True
                changed = _rename_part_tags(_split_parts(action), old, new) or changed
            if changed:
                conn.execute(
                    "UPDATE transaction_rules_v2 SET actions_json = ?, updated_at = ? "
                    "WHERE id = ?",
                    (json.dumps(actions), now, row["id"]),
                )
    conn.execute("UPDATE ledger_routes SET tag = ? WHERE tag = ?", (new, old))
    if not _has_table(conn, "money_transactions"):
        return
    from istota.money.core.intake import _now as store_now

    stamp = store_now()
    # A split row is read in Python: `splits_json` may hold a hand-edited
    # value `json_each` would raise on, and split rows are few.
    for row in conn.execute(
        "SELECT id, tags_json, rule_tags_json, splits_json FROM money_transactions t WHERE "
        "EXISTS (SELECT 1 FROM json_each(t.tags_json) WHERE lower(value) = ?) OR "
        "EXISTS (SELECT 1 FROM json_each(t.rule_tags_json) WHERE lower(value) = ?) OR "
        "t.splits_json != '[]'",
        (old, old),
    ).fetchall():
        tags = json.loads(row["tags_json"])
        rule_tags = json.loads(row["rule_tags_json"])
        renamed_tags = _renamed_tag_list(tags, old, new)
        renamed_rule_tags = _renamed_tag_list(rule_tags, old, new)
        try:
            parts = json.loads(row["splits_json"])
        except (TypeError, ValueError):
            parts = None
        part_dicts = [p for p in parts if isinstance(p, dict)] if isinstance(parts, list) else []
        parts_renamed = _rename_part_tags(part_dicts, old, new)
        if renamed_tags is None and renamed_rule_tags is None and not parts_renamed:
            continue
        conn.execute(
            "UPDATE money_transactions SET tags_json = ?, rule_tags_json = ?, "
            "splits_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(renamed_tags or tags),
             json.dumps(renamed_rule_tags or rule_tags),
             json.dumps(parts) if parts_renamed else row["splits_json"],
             stamp, row["id"]),
        )


def _rename_part_tags(parts: list[dict], old: str, new: str) -> bool:
    """Rename `old` in each part's `tags`, in place; whether any part named it."""
    changed = False
    for part in parts:
        renamed = _renamed_tag_list(part.get("tags"), old, new)
        if renamed is not None:
            part["tags"] = renamed
            changed = True
    return changed


def delete_tag(db_path: Path | str, tag_id: int) -> bool:
    """Delete one tag. Raises `InUseError` while a rule adds it or a route names it."""
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT name FROM money_tags WHERE id = ?", (tag_id,),
        ).fetchone()
        if row is None:
            return False
        rule_ids = _tag_references(conn).get(row["name"], [])
        ledgers = _routes_naming_tag(conn, row["name"])
        if rule_ids or ledgers:
            raise InUseError(rule_ids, ledgers)
        conn.execute("DELETE FROM money_tags WHERE id = ?", (tag_id,))
        return True


def ensure_tags(db_path: Path | str, names: list[str]) -> list[str]:
    """Create a user tag for each name that has no row; return the names normalized.

    Every name is validated before anything is written. An existing tag is left
    as it is, archived or not.
    """
    normalized: list[str] = []
    for index, name in enumerate(names):
        clean = category_model.validate_tag_name(name, f"tags[{index}]")
        if clean not in normalized:
            normalized.append(clean)
    init_db(db_path)
    with _connect(db_path) as conn:
        _ensure_tag_rows(conn, normalized)
    return normalized


def _ensure_tag_rows(conn: sqlite3.Connection, names: list[str]) -> None:
    """A user tag row for each already-normalized name that has none."""
    now = _iso_now()
    for name in names:
        conn.execute(
            "INSERT OR IGNORE INTO money_tags(name, origin, created_at, updated_at) "
            "VALUES (?, ?, ?, ?)",
            (name, _USER_ORIGIN, now, now),
        )


# =============================================================================
# Ledger routes and import accounts
# =============================================================================
#
# A route says which transactions a ledger takes from an import; an import
# account maps one source account string to a contra account per ledger and
# carries the cutover from Monarch. Both are read by ledger name, so a ledger
# the user no longer has stays in the store and the settings card shows it as
# missing. `known_ledgers`, when a caller passes it, refuses a *new* entry for
# a ledger outside that list and lets an unchanged stored one through, so a
# missing ledger never blocks editing the rest.

ROUTE_TAKES = ("all", "tagged", "none")
# Only these route; a `none` row is a ledger's settings row and nothing more.
ROUTING_TAKES = ("all", "tagged")
# `books_from` may be left out of a route list, which keeps the stored one;
# `adopts_profile` is written by `set_ledger_cutover` alone.
LEDGER_ROUTE_FIELDS = (
    "ledger", "takes", "tag", "default_contra", "hold_model_routing", "books_from",
)
IMPORT_ACCOUNT_FIELDS = (
    "source", "source_account", "label", "starts_on", "ends_on", "monarch_account",
    "enabled", "ledgers", "currency",
)
# The one source whose rows state a currency; the others are USD.
_CURRENCY_SOURCE = "standard-csv"
# What a write may carry beside the fields, never stored as such: `replaces`
# (another import account's id, ended on this one's `starts_on`) and `tags`
# (the tags the account's rule adds to every row of it).
IMPORT_ACCOUNT_WRITE_OPTIONS = ("replaces", "tags")
# The tag the Monarch switch gives a profile ledger with no tagged route, when
# no other route takes it (`monarch_switch_routes`).
BUSINESS_TAG = "business"
MAX_LEDGER_ROUTES = 50
_MAX_SOURCE_ACCOUNT_CHARS = 200
_ISO_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# The copy of `core/intake.py`'s BOOKING_STATES; `core/intake` imports this module.
_BOOKING_STATES = ("booked", "held", "removed", "diverged", "legacy", "excluded")


def _routes_naming_tag(conn: sqlite3.Connection, name: str) -> list[str]:
    return [
        row["ledger"] for row in conn.execute(
            "SELECT ledger FROM ledger_routes WHERE takes = 'tagged' AND tag = ? "
            "ORDER BY sort, ledger",
            (name,),
        ).fetchall()
    ]


def _known_ledger_keys(known_ledgers) -> set[str] | None:
    if known_ledgers is None:
        return None
    return {str(name).lower() for name in known_ledgers}


def _route_dict(row: sqlite3.Row) -> dict:
    return {
        "ledger": row["ledger"],
        "takes": row["takes"],
        "tag": row["tag"],
        "default_contra": row["default_contra"],
        "hold_model_routing": bool(row["hold_model_routing"]),
        "archived_at": row["archived_at"],
        "books_from": row["books_from"],
        "adopts_profile": row["adopts_profile"],
    }


def _settings_dict(row: sqlite3.Row) -> dict:
    return {
        **_route_dict(row), "sort": row["sort"], "tax_ledger": bool(row["tax_ledger"]),
        "show_transfers": bool(row["show_transfers"]),
    }


def _lookback_days(conn: sqlite3.Connection) -> tuple[int, dict[str, int]]:
    """The global Monarch lookback, and each profile's own where it sets one."""
    configured = _kv_all(conn, "monarch_settings").get("sync.lookback_days", 30)
    default = configured if isinstance(configured, int) and not isinstance(configured, bool) else 30
    per_profile = {
        row["name"]: int(row["lookback_days"]) for row in conn.execute(
            "SELECT name, lookback_days FROM monarch_profiles "
            "WHERE id != ? AND lookback_days IS NOT NULL",
            (GLOBAL_PROFILE_ID,),
        )
    }
    return default, per_profile


def _settings_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM ledger_routes ORDER BY sort, ledger").fetchall()


def _list_routes(conn: sqlite3.Connection) -> list[dict]:
    return [
        _route_dict(row) for row in _settings_rows(conn)
        if row["takes"] in ROUTING_TAKES
    ]


def _route_fields(route: dict) -> dict:
    return {key: route[key] for key in LEDGER_ROUTE_FIELDS}


def _validate_route(
    raw: Any, index: int, tag_names: set[str], seen: set[str],
) -> dict:
    path = f"routes[{index}]"
    if not isinstance(raw, dict):
        raise category_model.with_field(
            ValueError("a route must be an object with ledger and takes"), path,
        )
    unknown = sorted(str(key) for key in set(raw) - set(LEDGER_ROUTE_FIELDS))
    if unknown:
        raise category_model.with_field(
            ValueError("unknown route field(s): " + ", ".join(unknown)), path,
        )
    ledger = category_model.validate_ledger_name(raw.get("ledger"), f"{path}.ledger")
    if ledger in seen:
        raise category_model.with_field(
            ValueError("a ledger has one route"), f"{path}.ledger",
        )
    takes = raw.get("takes")
    if takes not in ROUTE_TAKES:
        raise category_model.with_field(
            ValueError("takes is all, tagged or none"), f"{path}.takes",
        )
    tag = raw.get("tag", "")
    if takes == "tagged":
        if tag in (None, ""):
            raise category_model.with_field(
                ValueError("a tagged route names the tag it takes"), f"{path}.tag",
            )
        tag = category_model.validate_tag_name(tag, f"{path}.tag")
        if tag not in tag_names:
            raise category_model.with_field(
                ValueError("no tag has this name; create it first"), f"{path}.tag",
            )
    elif tag not in (None, ""):
        raise category_model.with_field(
            ValueError("only a tagged route names a tag"), f"{path}.tag",
        )
    else:
        tag = ""
    books_from: dict = {}
    if "books_from" in raw:
        try:
            books_from["books_from"] = _account_date(raw["books_from"], "books_from")
        except ValueError as exc:
            raise category_model.with_field(exc, f"{path}.books_from") from None
    contra = raw.get("default_contra", "")
    if contra in (None, ""):
        if takes == "tagged":
            # No guess is sensible for the business side of a personal card.
            raise category_model.with_field(
                ValueError("a tagged route needs a default contra account"),
                f"{path}.default_contra",
            )
        contra = ""
    else:
        contra = category_model.validate_ledger_account(contra, f"{path}.default_contra")
    hold = category_model._strict_bool(
        raw.get("hold_model_routing", True), f"{path}.hold_model_routing",
    )
    return {
        "ledger": ledger, "takes": takes, "tag": tag,
        "default_contra": contra, "hold_model_routing": hold, **books_from,
    }


def validate_ledger_routes(
    routes: Any, *, tag_names: set[str], known_ledgers=None,
    stored: list[dict] | None = None,
) -> list[dict]:
    """A whole route list, normalized, or `ValueError` with a `field` path."""
    if not isinstance(routes, list):
        raise category_model.with_field(ValueError("routes must be a list"), "routes")
    if len(routes) > MAX_LEDGER_ROUTES:
        raise category_model.with_field(
            ValueError(f"at most {MAX_LEDGER_ROUTES} routes"), "routes",
        )
    known = _known_ledger_keys(known_ledgers)
    unchanged = {r["ledger"]: _route_fields(r) for r in stored or []}
    seen: set[str] = set()
    clean: list[dict] = []
    for index, raw in enumerate(routes):
        route = _validate_route(raw, index, tag_names, seen)
        before = unchanged.get(route["ledger"])
        if known is not None and route["ledger"] not in known and (
            before is None or {key: before[key] for key in route} != route
        ):
            raise category_model.with_field(
                ValueError("no ledger has this name"), f"routes[{index}].ledger",
            )
        seen.add(route["ledger"])
        clean.append(route)
    return clean


def list_ledger_routes(db_path: Path | str) -> list[dict]:
    """The rows that route (`all` or `tagged`), in the ledger order.

    Each carries `archived_at`; an archived ledger's route is kept but does not
    route. Empty means the first ledger takes all.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        return _list_routes(conn)


def list_ledger_settings(db_path: Path | str) -> list[dict]:
    """Every ledger settings row, `none` included, by `(sort, ledger)`.

    Each carries `lookback_days`, the Monarch lookback of the profile it
    adopts (the global one when it adopts none), which the intake's grace
    before `books_from` is reckoned from.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        default, per_profile = _lookback_days(conn)
        return [
            {**_settings_dict(row),
             "lookback_days": per_profile.get(row["adopts_profile"], default)}
            for row in _settings_rows(conn)
        ]


def _next_sort(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(sort) AS top FROM ledger_routes").fetchone()
    return 0 if row["top"] is None else int(row["top"]) + 1


def _insert_settings_row(conn: sqlite3.Connection, ledger: str, sort: int) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO ledger_routes(ledger, takes, sort) VALUES (?, 'none', ?)",
        (ledger, sort),
    )


def _pin_order(conn: sqlite3.Connection, known_ledgers) -> None:
    """Give every known ledger with no row a `none` row, after the rest.

    `order_ledgers` puts ledgers with a row before those without, so a row
    created for one ledger alone would move it ahead of the others and could
    change the default. Writing a row for each rowless ledger first, in the
    caller's order (the current one), keeps the order as it was.
    """
    if not known_ledgers:
        return
    have = {row["ledger"] for row in conn.execute("SELECT ledger FROM ledger_routes")}
    sort = _next_sort(conn)
    for name in known_ledgers:
        key = str(name).lower()
        if key in have:
            continue
        _insert_settings_row(conn, key, sort)
        have.add(key)
        sort += 1


def replace_ledger_routes(
    db_path: Path | str, routes: Any, *, known_ledgers=None,
) -> list[dict]:
    """Validate the whole list, then make it the stored routes, in one transaction.

    A ledger left out of the list takes nothing; its row stays, with its place
    in the order and its archive state. The list's own order is not the ledger
    order (`set_ledger_order` writes that), and a new row is placed after the
    ledgers already ordered. Pass `known_ledgers` in the current order so a
    ledger's first row does not move it.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _replace_routes(conn, routes, known_ledgers)


def _replace_routes(conn: sqlite3.Connection, routes: Any, known_ledgers) -> list[dict]:
    """`replace_ledger_routes` inside the caller's write transaction."""
    tag_names = {
        row["name"] for row in conn.execute("SELECT name FROM money_tags").fetchall()
    }
    clean = validate_ledger_routes(
        routes, tag_names=tag_names, known_ledgers=known_ledgers,
        stored=_list_routes(conn),
    )
    listed = {route["ledger"] for route in clean}
    have = {row["ledger"] for row in conn.execute("SELECT ledger FROM ledger_routes")}
    if listed - have:
        _pin_order(conn, known_ledgers)
    conn.execute(
        "UPDATE ledger_routes SET takes = 'none', tag = '', default_contra = '', "
        "hold_model_routing = 1",
    )
    for route in clean:
        _insert_settings_row(conn, route["ledger"], _next_sort(conn))
        conn.execute(
            "UPDATE ledger_routes SET takes = ?, tag = ?, default_contra = ?, "
            "hold_model_routing = ? WHERE ledger = ?",
            (route["takes"], route["tag"], route["default_contra"],
             int(route["hold_model_routing"]), route["ledger"]),
        )
        if "books_from" in route:
            conn.execute(
                "UPDATE ledger_routes SET books_from = ? WHERE ledger = ?",
                (route["books_from"], route["ledger"]),
            )
    return _list_routes(conn)


def set_ledger_cutover(
    db_path: Path | str, ledger: Any, *, books_from: Any, adopts_profile: Any = "",
) -> dict:
    """Set a routing ledger's `books_from` and the profile it adopts, together.

    `books_from` is a date or None; `adopts_profile` is a Monarch profile's
    name or ''. Raises `UnknownLedgerError` when the ledger has no route
    (`all` or `tagged`), and `ValueError` with `field` for a bad value.
    Returns the route.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _set_ledger_cutover(
            conn, ledger, books_from=books_from, adopts_profile=adopts_profile,
        )


def _set_ledger_cutover(
    conn: sqlite3.Connection, ledger: Any, *, books_from: Any, adopts_profile: Any,
) -> dict:
    """`set_ledger_cutover` inside the caller's write transaction."""
    key = str(ledger or "").strip().lower()
    cutover = _account_date(books_from, "books_from")
    if not isinstance(adopts_profile, str):
        raise category_model.with_field(
            ValueError("adopts_profile is a Monarch profile's name"), "adopts_profile",
        )
    found = conn.execute(
        "SELECT 1 FROM ledger_routes WHERE ledger = ? AND takes IN ('all', 'tagged')",
        (key,),
    ).fetchone()
    if found is None:
        raise UnknownLedgerError(f"no route for a ledger named {key or '(empty)'}")
    if adopts_profile and conn.execute(
        "SELECT 1 FROM monarch_profiles WHERE id != ? AND name = ?",
        (GLOBAL_PROFILE_ID, adopts_profile),
    ).fetchone() is None:
        raise category_model.with_field(
            ValueError("no Monarch profile has this name"), "adopts_profile",
        )
    conn.execute(
        "UPDATE ledger_routes SET books_from = ?, adopts_profile = ? WHERE ledger = ?",
        (cutover, adopts_profile, key),
    )
    return _settings_row(conn, key)


# -----------------------------------------------------------------------------
# Ledger order and archive
# -----------------------------------------------------------------------------
#
# A ledger is a file; the row above holds only what a file cannot: its order
# and whether it is archived. An archived ledger keeps its file and its row,
# still resolves by explicit name, and is left out of the header's list, the
# default and import routing.


class UnknownLedgerError(LookupError):
    """A name that is not one of the user's ledgers. The route answers 404."""


class LedgerInUseError(ValueError):
    """An archive refused while something still points at the ledger (409).

    `references` is a list of `{"kind": ...}` dicts: `monarch_profile` (with
    `name`), `payment_detection` (with `company`), `bookings` (with `count`,
    booked or held) and `only_ledger`.
    """

    def __init__(self, ledger: str, references: list[dict]):
        self.ledger = ledger
        self.references = references
        parts: list[str] = []
        for ref in references:
            kind = ref["kind"]
            if kind == "monarch_profile":
                parts.append(f"the Monarch profile {ref['name']} books into it")
            elif kind == "payment_detection":
                parts.append(f"the company {ref['company']} detects payments in it")
            elif kind == "bookings":
                parts.append(f"{ref['count']} imported transaction(s) are booked or held in it")
            elif kind == "only_ledger":
                parts.append("it is the only ledger not archived")
        super().__init__(f"the {ledger} ledger cannot be archived: " + "; ".join(parts))


def order_ledgers(db_path: Path | str | None, ledgers: list[dict]) -> list[dict]:
    """The discovered ledgers in the user's order, archived ones last.

    Ledgers with a settings row by `(sort, name)`, then those without by file
    name; archived ledgers after all of them, in the same order, so the first
    entry is the default. Returns the caller's own entries, reordered.
    """
    if db_path is None or not ledgers:
        return list(ledgers)
    init_db(db_path)
    with _connect(db_path) as conn:
        rows = {row["ledger"]: row for row in _settings_rows(conn)}

    def key(entry: dict):
        name = str(entry.get("name", "")).lower()
        row = rows.get(name)
        if row is None:
            return (1, 0, Path(str(entry.get("path", ""))).name, name)
        return (0, int(row["sort"]), name, "")

    ordered = sorted(ledgers, key=key)
    live = [e for e in ordered if not _archived(rows, e)]
    archived = [e for e in ordered if _archived(rows, e)]
    return live + archived


def _archived(rows: dict, entry: dict) -> bool:
    row = rows.get(str(entry.get("name", "")).lower())
    return row is not None and row["archived_at"] is not None


def archived_ledgers(db_path: Path | str) -> set[str]:
    """Lowercased names of the archived ledgers."""
    init_db(db_path)
    with _connect(db_path) as conn:
        return {
            row["ledger"] for row in conn.execute(
                "SELECT ledger FROM ledger_routes WHERE archived_at IS NOT NULL",
            )
        }


def set_ledger_order(
    db_path: Path | str, ledgers: Any, *, known_ledgers,
) -> list[str]:
    """Store the order of the unarchived ledgers, each named exactly once.

    A ledger with no row gets one taking nothing, which changes no routing.
    Archived ledgers keep their rows and stay last. Returns the stored order.
    """
    known = [str(name).lower() for name in known_ledgers]
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        archived = {
            row["ledger"] for row in conn.execute(
                "SELECT ledger FROM ledger_routes WHERE archived_at IS NOT NULL",
            )
        }
        order = _validate_order(ledgers, known, archived)
        for sort, name in enumerate(order):
            _insert_settings_row(conn, name, sort)
            conn.execute("UPDATE ledger_routes SET sort = ? WHERE ledger = ?", (sort, name))
        return order


def _validate_order(ledgers: Any, known: list[str], archived: set[str]) -> list[str]:
    if not isinstance(ledgers, list):
        raise category_model.with_field(
            ValueError("ledgers must be a list of ledger names"), "ledgers",
        )
    seen: list[str] = []
    for index, raw in enumerate(ledgers):
        field = f"ledgers[{index}]"
        if not isinstance(raw, str):
            raise category_model.with_field(ValueError("a ledger name is text"), field)
        name = raw.strip().lower()
        if name not in known:
            raise category_model.with_field(ValueError("no ledger has this name"), field)
        if name in archived:
            raise category_model.with_field(
                ValueError("an archived ledger has no place in the order"), field,
            )
        if name in seen:
            raise category_model.with_field(ValueError("each ledger is listed once"), field)
        seen.append(name)
    missing = [name for name in known if name not in archived and name not in seen]
    if missing:
        raise category_model.with_field(
            ValueError("every ledger is listed once; missing: " + ", ".join(missing)),
            "ledgers",
        )
    return seen


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
    ).fetchone() is not None


def _ledger_references(
    conn: sqlite3.Connection, ledger: str, known: list[str], archived: set[str],
) -> list[dict]:
    refs: list[dict] = []
    for row in conn.execute(
        "SELECT name FROM monarch_profiles WHERE id != ? AND lower(ledger) = ? ORDER BY name",
        (GLOBAL_PROFILE_ID, ledger),
    ):
        refs.append({"kind": "monarch_profile", "name": row["name"]})
    for row in conn.execute(
        "SELECT key FROM invoicing_companies WHERE lower(payment_detection_ledger) = ? "
        "ORDER BY key",
        (ledger,),
    ):
        refs.append({"kind": "payment_detection", "company": row["key"]})
    # money.db's own table, in this same file once `db.init_db` has run.
    if _has_table(conn, "money_bookings"):
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM money_bookings "
            "WHERE ledger = ? AND state IN ('booked', 'held')",
            (ledger,),
        ).fetchone()["n"]
        if count:
            refs.append({"kind": "bookings", "count": int(count)})
    if not [name for name in known if name != ledger and name not in archived]:
        refs.append({"kind": "only_ledger"})
    return refs


def _archived_set(conn: sqlite3.Connection) -> set[str]:
    return {
        row["ledger"] for row in conn.execute(
            "SELECT ledger FROM ledger_routes WHERE archived_at IS NOT NULL",
        )
    }


def _known_or_refuse(name: Any, known_ledgers) -> tuple[str, list[str]]:
    known = [str(n).lower() for n in known_ledgers]
    key = str(name or "").strip().lower()
    if key not in known:
        raise UnknownLedgerError(f"no ledger named {key or '(empty)'}")
    return key, known


def _settings_row(conn: sqlite3.Connection, ledger: str) -> dict:
    row = conn.execute("SELECT * FROM ledger_routes WHERE ledger = ?", (ledger,)).fetchone()
    return _settings_dict(row)


def ledger_references(db_path: Path | str, ledger: str, *, known_ledgers) -> list[dict]:
    """What would refuse archiving `ledger` now; empty when nothing would."""
    key = str(ledger).lower()
    known = [str(n).lower() for n in known_ledgers]
    init_db(db_path)
    with _connect(db_path) as conn:
        return _ledger_references(conn, key, known, _archived_set(conn))


def archive_ledger(db_path: Path | str, ledger: Any, *, known_ledgers) -> dict:
    """Archive a ledger, or raise `LedgerInUseError` listing what points at it.

    The check and the write are one transaction. Archiving an archived ledger
    keeps its first date. Returns the ledger's settings row.
    """
    key, known = _known_or_refuse(ledger, known_ledgers)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        archived = _archived_set(conn)
        if key in archived:
            return _settings_row(conn, key)
        refs = _ledger_references(conn, key, known, archived)
        if refs:
            raise LedgerInUseError(key, refs)
        _pin_order(conn, known)
        _insert_settings_row(conn, key, _next_sort(conn))
        conn.execute(
            "UPDATE ledger_routes SET archived_at = ?, tax_ledger = 0 WHERE ledger = ?",
            (_iso_now(), key),
        )
        return _settings_row(conn, key)


def unarchive_ledger(db_path: Path | str, ledger: Any, *, known_ledgers) -> dict:
    """Unarchive a ledger; its row, route and place in the order come back."""
    key, _known = _known_or_refuse(ledger, known_ledgers)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE ledger_routes SET archived_at = NULL WHERE ledger = ?", (key,))
        row = conn.execute("SELECT * FROM ledger_routes WHERE ledger = ?", (key,)).fetchone()
        if row is None:
            # Never archived and never ordered: writing a row would move it.
            return {
                "ledger": key, "takes": "none", "tag": "", "default_contra": "",
                "hold_model_routing": True, "archived_at": None, "sort": None,
                "books_from": None, "adopts_profile": "", "tax_ledger": False,
                "show_transfers": False,
            }
        return _settings_dict(row)


def place_new_ledger(db_path: Path | str, ledger: str, *, known_ledgers) -> dict:
    """Put a ledger just created after every other, so the default stays.

    `known_ledgers` are the ledgers before it, in their current order. A row
    left by an earlier ledger of the same name loses its archive date: a new
    file is not born archived.
    """
    key = str(ledger).lower()
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _pin_order(conn, [n for n in known_ledgers if str(n).lower() != key])
        _insert_settings_row(conn, key, 0)
        # Nor does it take the settings an earlier file of the same name had.
        conn.execute(
            "UPDATE ledger_routes SET sort = ?, archived_at = NULL, tax_ledger = 0, "
            "show_transfers = 0 WHERE ledger = ?",
            (_next_sort(conn), key),
        )
        return _settings_row(conn, key)


# -----------------------------------------------------------------------------
# The tax ledger
# -----------------------------------------------------------------------------
#
# The one ledger the tax estimate reads SE income from (ISSUE-1296). The SE
# patterns are global because exactly one ledger is counted; reading them
# against whichever ledger the page had selected counted a household ledger's
# salary and groceries as self-employment.

TAX_LEDGER_SEEDED_KEY = "tax_ledger_seeded_at"


def get_tax_ledger(db_path: Path | str) -> str | None:
    """The lowercased name of the tax ledger, or None when no ledger is."""
    init_db(db_path)
    with _connect(db_path) as conn:
        return _current_tax_ledger(conn)


def resolve_tax_ledger(
    db_path: Path | str, ledgers: list[dict] | None,
) -> tuple[str | None, Path | None, str | None]:
    """`(name, path, reason)` for the ledger the estimate reads SE income from.

    `ledgers` are the user's discovered ledgers. The name is the flagged
    ledger's as its entry spells it, or the stored key when its file is gone;
    `reason` is `no_tax_ledger` or `tax_ledger_missing` when there is no path
    to read. Never falls back to another ledger.
    """
    key = get_tax_ledger(db_path)
    if key is None:
        return None, None, "no_tax_ledger"
    for entry in ledgers or []:
        if str(entry["name"]).lower() == key:
            return str(entry["name"]), Path(entry["path"]), None
    return key, None, "tax_ledger_missing"


def set_tax_ledger(db_path: Path | str, ledger: Any, *, known_ledgers) -> str | None:
    """Make `ledger` the tax ledger, clearing it on any other; None clears it.

    Raises `UnknownLedgerError` for a name that is not one of `known_ledgers`
    and `ValueError` (field `ledger`) for an archived ledger. Pass
    `known_ledgers` in the current order so a ledger's first row does not move
    it. Returns the tax ledger after the write.
    """
    key = None
    known: list[str] = []
    if ledger is not None:
        key, known = _known_or_refuse(ledger, known_ledgers)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if key is not None and key in _archived_set(conn):
            raise category_model.with_field(
                ValueError("an archived ledger cannot be the tax ledger"), "ledger",
            )
        conn.execute("UPDATE ledger_routes SET tax_ledger = 0 WHERE tax_ledger = 1")
        if key is None:
            return None
        _pin_order(conn, known)
        _insert_settings_row(conn, key, _next_sort(conn))
        conn.execute("UPDATE ledger_routes SET tax_ledger = 1 WHERE ledger = ?", (key,))
        return key


def seed_tax_ledger(db_path: Path | str, ledgers: list[dict]) -> str | None:
    """Once per database, make the first unarchived ledger the tax ledger.

    `ledgers` is `order_ledgers`' answer. Before ISSUE-1296 the estimate read
    the first ledger, so marking it keeps an existing estimate unchanged. It
    runs once, so a tax ledger the user cleared stays cleared, and waits while
    there is no ledger to mark. A flag already set is kept. Returns the tax
    ledger, or None.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        # Read before the write lock: this runs on every money request, and a
        # lock taken each time races every writer (the `init_db` rule).
        if _tax_ledger_seeded(conn):
            return _current_tax_ledger(conn)
        conn.execute("BEGIN IMMEDIATE")
        current = _current_tax_ledger(conn)
        if _tax_ledger_seeded(conn):
            return current
        archived = _archived_set(conn)
        known = [str(entry["name"]).lower() for entry in ledgers]
        live = [name for name in known if name not in archived]
        if current is None and not live:
            return None
        if current is None:
            _pin_order(conn, known)
            _insert_settings_row(conn, live[0], _next_sort(conn))
            conn.execute(
                "UPDATE ledger_routes SET tax_ledger = 1 WHERE ledger = ?", (live[0],),
            )
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES (?, ?)",
            (TAX_LEDGER_SEEDED_KEY, _iso_now()),
        )
        return live[0] if current is None else current


def _tax_ledger_seeded(conn: sqlite3.Connection) -> bool:
    return conn.execute(
        "SELECT 1 FROM schema_meta WHERE key = ?", (TAX_LEDGER_SEEDED_KEY,),
    ).fetchone() is not None


def _current_tax_ledger(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT ledger FROM ledger_routes WHERE tax_ledger = 1 AND archived_at IS NULL",
    ).fetchone()
    return None if row is None else row["ledger"]


# -----------------------------------------------------------------------------
# Transfers on the Transactions page
# -----------------------------------------------------------------------------


def shows_transfers(db_path: Path | str | None, ledger: Any) -> bool:
    """Whether `ledger`'s transaction list includes entries with no Income or
    Expenses posting (ISSUE-1348). Off with no store or no row."""
    if db_path is None:
        return False
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT show_transfers FROM ledger_routes WHERE ledger = ?", (str(ledger).lower(),),
        ).fetchone()
    return row is not None and bool(row["show_transfers"])


def set_show_transfers(
    db_path: Path | str, ledger: Any, enabled: bool, *, known_ledgers,
) -> bool:
    """Set whether `ledger`'s transaction list includes transfers.

    Any number of ledgers can have it on. Raises `UnknownLedgerError` for a
    name that is not one of `known_ledgers`; pass them in the current order,
    so a ledger's first row does not move it. Returns the stored value.
    """
    key, known = _known_or_refuse(ledger, known_ledgers)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _pin_order(conn, known)
        conn.execute(
            "UPDATE ledger_routes SET show_transfers = ? WHERE ledger = ?", (int(enabled), key),
        )
    return bool(enabled)


def ledger_counts(db_path: Path | str) -> dict[str, dict]:
    """Per lowercased ledger: what names it, for the Ledgers page.

    Monarch profiles booking into it, import accounts with a contra for it,
    categories with an override for it, and import bookings by state. A
    ledger nothing names is absent.
    """
    out: dict[str, dict] = {}

    def entry(ledger: str) -> dict:
        return out.setdefault(ledger, {
            "monarch_profiles": 0, "import_accounts": 0, "category_overrides": 0,
            "bookings": dict.fromkeys(_BOOKING_STATES, 0),
        })

    init_db(db_path)
    with _connect(db_path) as conn:
        for row in conn.execute(
            "SELECT lower(ledger) AS ledger, COUNT(*) AS n FROM monarch_profiles "
            "WHERE id != ? AND ledger != '' GROUP BY lower(ledger)",
            (GLOBAL_PROFILE_ID,),
        ):
            entry(row["ledger"])["monarch_profiles"] = int(row["n"])
        for row in conn.execute(
            "SELECT ledger, COUNT(*) AS n FROM import_account_ledgers GROUP BY ledger",
        ):
            entry(row["ledger"])["import_accounts"] = int(row["n"])
        for row in conn.execute(
            "SELECT ledger, COUNT(*) AS n FROM category_ledger_accounts GROUP BY ledger",
        ):
            entry(row["ledger"])["category_overrides"] = int(row["n"])
        if _has_table(conn, "money_bookings"):
            for row in conn.execute(
                "SELECT ledger, state, COUNT(*) AS n FROM money_bookings GROUP BY ledger, state",
            ):
                if row["state"] in _BOOKING_STATES:
                    entry(row["ledger"])["bookings"][row["state"]] = int(row["n"])
    return out


def ledgers_view(db_path: Path | str, ledgers: list[dict]) -> list[dict]:
    """Every ledger in order, archived ones included, for the page and the CLI.

    `takes` is what the ledger takes from imports now, so the first ledger
    reads `all` when nothing routes. An archived ledger takes nothing, so for
    one `takes` is the stored value, what unarchiving would bring back. The
    other route fields are the stored ones. Nothing here loads a ledger.
    """
    from istota.money.core.intake import effective_routes  # noqa: PLC0415 - import cycle

    ordered = order_ledgers(db_path, ledgers)
    settings = {row["ledger"]: row for row in list_ledger_settings(db_path)}
    names = [str(entry["name"]).lower() for entry in ordered]
    taking = {route["ledger"]: route for route in effective_routes(
        list(settings.values()), names,
    )}
    counts = ledger_counts(db_path)
    empty = {
        "monarch_profiles": 0, "import_accounts": 0, "category_overrides": 0,
        "bookings": dict.fromkeys(_BOOKING_STATES, 0),
    }
    out: list[dict] = []
    default_taken = False
    for entry, key in zip(ordered, names):
        row = settings.get(key) or {}
        archived_at = row.get("archived_at")
        is_default = not default_taken and archived_at is None
        default_taken = default_taken or is_default
        route = taking.get(key)
        if archived_at is not None:
            takes = row.get("takes", "none")
        else:
            takes = route["takes"] if route else "none"
        out.append({
            "name": entry["name"],
            "file": Path(str(entry["path"])).name,
            "default": is_default,
            "archived_at": archived_at,
            "takes": takes,
            "tag": row.get("tag", ""),
            "default_contra": row.get("default_contra", ""),
            "hold_model_routing": bool(row.get("hold_model_routing", True)),
            "books_from": row.get("books_from") or None,
            "tax_ledger": bool(row.get("tax_ledger")) and archived_at is None,
            "show_transfers": bool(row.get("show_transfers")),
            "counts": counts.get(key, empty),
        })
    return out


def _import_sources() -> tuple[str, ...]:
    """The sources an import account can belong to: the transaction files, and
    the Monarch API, whose import accounts key on Monarch's account id."""
    from istota.money.core.importers import IMPORT_SOURCES

    return tuple(
        name for name, source in IMPORT_SOURCES.items()
        if source.kind == "transactions"
        and (source.source_type == "csv" or name == "monarch-api")
    )


def _source_account(value: Any) -> str:
    # Kept as written, spaces included: matching against the file is exact.
    if not isinstance(value, str) or not value.strip():
        raise category_model.with_field(
            ValueError("source_account must be non-empty text"), "source_account",
        )
    if "\n" in value or "\r" in value:
        raise category_model.with_field(
            ValueError("source_account must be one line"), "source_account",
        )
    if len(value) > _MAX_SOURCE_ACCOUNT_CHARS:
        raise category_model.with_field(
            ValueError(
                f"source_account is longer than {_MAX_SOURCE_ACCOUNT_CHARS} characters",
            ),
            "source_account",
        )
    return value


def _account_date(value: Any, field: str) -> str | None:
    if value in (None, ""):
        return None
    message = f"{field} is a date like 2026-12-01"
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        raise category_model.with_field(ValueError(message), field)
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        raise category_model.with_field(ValueError(message), field) from None
    return value


def _import_account_ledgers(
    value: Any, known: set[str] | None, stored: dict[str, str],
) -> dict[str, str]:
    if not isinstance(value, dict):
        raise category_model.with_field(
            ValueError("ledgers maps a ledger name to its contra account"), "ledgers",
        )
    out: dict[str, str] = {}
    for name, account in value.items():
        ledger = category_model.validate_ledger_name(name, "ledgers")
        path = f"ledgers.{ledger}"
        if ledger in out:
            raise category_model.with_field(
                ValueError("a ledger is named twice"), path,
            )
        account = category_model.validate_ledger_account(account, path)
        if known is not None and ledger not in known and stored.get(ledger) != account:
            raise category_model.with_field(ValueError("no ledger has this name"), path)
        out[ledger] = account
    return dict(sorted(out.items()))


def _import_account_currency(value: Any, source: str) -> str:
    """The currency every row of the account must be in, '' for each row's own."""
    if value is None or value == "":
        return ""
    code = read_currency(value) if isinstance(value, str) else None
    if not code:
        raise category_model.with_field(
            ValueError("currency is an ISO 4217 code like PLN"), "currency",
        )
    if source != _CURRENCY_SOURCE:
        raise category_model.with_field(
            ValueError(
                "only a standard CSV account takes a currency; this source's rows are USD"
            ),
            "currency",
        )
    return code


def validate_import_account(
    fields: dict, *, known_ledgers=None, stored_ledgers: dict[str, str] | None = None,
) -> dict:
    """A complete import account, normalized, or `ValueError` with a `field` path.

    Complete, as for a category: an update merges the stored row with the
    change first. A Monarch account to replace needs a start date, since the
    cutover is "from that date on".
    """
    unknown = sorted(str(key) for key in set(fields) - set(IMPORT_ACCOUNT_FIELDS))
    if unknown:
        raise ValueError("unknown import account field(s): " + ", ".join(unknown))
    source = fields.get("source")
    sources = _import_sources()
    if source not in sources:
        raise category_model.with_field(
            ValueError("source must be one of " + ", ".join(sources)), "source",
        )
    clean: dict[str, Any] = {
        "source": source,
        "source_account": _source_account(fields.get("source_account")),
        "label": category_model._single_line(
            fields.get("label", ""), "label", required=False,
            limit=category_model.MAX_NAME_CHARS,
        ),
        "starts_on": _account_date(fields.get("starts_on"), "starts_on"),
        "ends_on": _account_date(fields.get("ends_on"), "ends_on"),
        "monarch_account": category_model._single_line(
            fields.get("monarch_account", ""), "monarch_account", required=False,
            limit=_MAX_SOURCE_ACCOUNT_CHARS,
        ),
        "enabled": category_model._strict_bool(fields.get("enabled", True), "enabled"),
        "ledgers": _import_account_ledgers(
            fields.get("ledgers", {}), _known_ledger_keys(known_ledgers),
            stored_ledgers or {},
        ),
        "currency": _import_account_currency(fields.get("currency", ""), source),
    }
    if clean["monarch_account"] and clean["starts_on"] is None:
        raise category_model.with_field(
            ValueError("replacing a Monarch account needs a start date"),
            "monarch_account",
        )
    if (clean["starts_on"] is not None and clean["ends_on"] is not None
            and clean["ends_on"] <= clean["starts_on"]):
        raise category_model.with_field(
            ValueError("ends_on must be after starts_on"), "ends_on",
        )
    return clean


def _import_account_ledger_map(
    conn: sqlite3.Connection, account_id: int | None = None,
) -> dict[int, dict[str, str]]:
    sql = "SELECT import_account_id, ledger, account FROM import_account_ledgers"
    params: tuple = ()
    if account_id is not None:
        sql += " WHERE import_account_id = ?"
        params = (account_id,)
    out: dict[int, dict[str, str]] = {}
    for row in conn.execute(sql + " ORDER BY ledger", params).fetchall():
        out.setdefault(row["import_account_id"], {})[row["ledger"]] = row["account"]
    return out


def _import_account_dict(
    row: sqlite3.Row, ledgers: dict[int, dict[str, str]], tags: list[str],
) -> dict:
    return {
        "id": row["id"],
        "source": row["source"],
        "source_account": row["source_account"],
        "label": row["label"],
        "starts_on": row["starts_on"],
        "ends_on": row["ends_on"],
        "monarch_account": row["monarch_account"],
        "enabled": bool(row["enabled"]),
        "currency": row["currency"],
        "tags": tags,
        "ledgers": dict(ledgers.get(row["id"], {})),
    }


def _fetch_import_account(conn: sqlite3.Connection, account_id: int) -> dict | None:
    row = conn.execute(
        "SELECT * FROM import_accounts WHERE id = ?", (account_id,),
    ).fetchone()
    if row is None:
        return None
    return _import_account_dict(
        row, _import_account_ledger_map(conn, account_id),
        _account_tags(conn, row["source"], row["source_account"]),
    )


# --- The account's tags --------------------------------------------------------
#
# An import account's tags are the tags added by the enabled rules in its
# source whose one condition is `account exact <source_account>`. Setting them
# writes, edits or removes that rule; it stays an ordinary rule, shown and
# editable in the Rules card. A rule already holding that condition takes the
# tags as part of its actions rather than getting a second rule beside it,
# which the store's key refusal would not allow anyway. What the business
# switch stored before is such a rule adding `business`, so it reads back as
# that tag with no migration.


def _account_conditions(source_account: str) -> list[dict]:
    return [{"field": "account", "op": "exact", "value": source_account}]


def _added_tags(actions: list) -> list[str]:
    names: list[str] = []
    for action in actions:
        if isinstance(action, dict) and action.get("type") == "tags":
            names.extend(action.get("add") or [])
    return list(dict.fromkeys(names))


def _with_tags(actions: list[dict], tags: list[str]) -> list[dict]:
    """`actions` adding every one of `tags`, the missing ones in its first tags action."""
    out = [dict(action) for action in actions]
    missing = [name for name in tags if name not in _added_tags(out)]
    if not missing:
        return out
    for action in out:
        if action.get("type") == "tags":
            action["add"] = [*action.get("add", []), *missing]
            return out
    return [*out, {"type": "tags", "add": missing}]


def _without_tags(actions: list[dict], tags: list[str]) -> list[dict]:
    out: list[dict] = []
    for action in actions:
        if action.get("type") == "tags":
            add = [name for name in action.get("add", []) if name not in tags]
            if not add:
                continue
            action = {**action, "add": add}
        out.append(action)
    return out


def _rules_on(
    conn: sqlite3.Connection, source: str, conditions: list[dict],
) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE source = ? AND conditions_key = ? "
        "ORDER BY id",
        (source, rule_engine.conditions_key(conditions)),
    ).fetchall()


def _account_tags(conn: sqlite3.Connection, source: str, source_account: str) -> list[str]:
    if not _rules_v2_migrated(conn):
        return []
    names: list[str] = []
    for row in _rules_on(conn, source, _account_conditions(source_account)):
        if row["enabled"]:
            names.extend(_added_tags(_json_list(row["actions_json"])))
    return list(dict.fromkeys(names))


def _rewrite_rule_actions(
    conn: sqlite3.Connection, row: sqlite3.Row, actions: list[dict], *, enable: bool = False,
) -> None:
    rule = _rule_v2_dict(row)
    fields = {key: rule[key] for key in rule_engine.RULE_V2_FIELDS}
    fields["actions"] = actions
    if enable:
        fields["enabled"] = True
    clean = rule_engine.validate_rule_v2(fields, category_ids=_category_ids(conn))
    conn.execute(
        "UPDATE transaction_rules_v2 SET enabled = ?, actions_json = ?, updated_at = ? "
        "WHERE id = ?",
        (int(clean["enabled"]), json.dumps(clean["actions"], ensure_ascii=False),
         _iso_now(), row["id"]),
    )


def _set_account_tags(conn: sqlite3.Connection, account: dict, tags: list[str]) -> None:
    """Make the account's enabled rules add exactly `tags`, inside the caller's transaction.

    The first enabled rule is rewritten in place, so a rule edited in Rules
    keeps its name, priority and note when its tags change. A tag no longer
    wanted comes off every other enabled rule, and a rule left with no action
    goes only when `tags` is empty. A disabled rule is not the account's, so
    it is left alone unless `_add_tags_rule` needs it.
    """
    if not _rules_v2_migrated(conn):
        raise RulesNotMigratedError()
    conditions = _account_conditions(account["source_account"])
    enabled = [row for row in _rules_on(conn, account["source"], conditions) if row["enabled"]]
    target = enabled[0] if tags and enabled else None
    for row in enabled:
        actions = _json_list(row["actions_json"])
        dropped = [name for name in _added_tags(actions) if name not in tags]
        if row is target:
            _ensure_tag_rows(conn, tags)
            wanted = _with_tags(_without_tags(actions, dropped), tags)
            if wanted != actions:
                _rewrite_rule_actions(conn, row, wanted)
            continue
        if not dropped:
            continue
        remaining = _without_tags(actions, dropped)
        if remaining:
            _rewrite_rule_actions(conn, row, remaining)
        else:
            conn.execute("DELETE FROM transaction_rules_v2 WHERE id = ?", (row["id"],))
    if tags and target is None:
        _add_tags_rule(
            conn, source=account["source"], conditions=conditions, tags=tags,
            name=account["label"] or account["source_account"], origin=_USER_ORIGIN,
            field="tags", what="this account",
        )


def _add_tags_rule(
    conn: sqlite3.Connection, *, source: str, conditions: list[dict], tags: list[str],
    name: str, origin: str, field: str, what: str,
) -> int:
    """An enabled rule on `(source, conditions)` that adds every one of `tags`.

    A rule already holding those conditions takes the tags as part of its
    actions rather than getting a second rule beside it: the first enabled
    one, else the first disabled one, which is enabled. A disabled one with
    other actions is refused (`field`), since enabling it would switch those
    on too. Returns the rule's id. Inside the caller's write transaction.
    """
    _ensure_tag_rows(conn, tags)
    rows = _rules_on(conn, source, conditions)
    enabled = [row for row in rows if row["enabled"]]
    held = {tag for row in enabled for tag in _added_tags(_json_list(row["actions_json"]))}
    if enabled and set(tags) <= held:
        return next(
            row["id"] for row in enabled
            if set(tags) & set(_added_tags(_json_list(row["actions_json"])))
        )
    if not rows:
        clean = rule_engine.validate_rule_v2({
            "name": name[:rule_engine.MAX_RULE_NAME_CHARS].strip(),
            "source": source,
            "origin": origin,
            "conditions": conditions,
            "actions": [{"type": "tags", "add": list(tags)}],
        }, category_ids=_category_ids(conn))
        return _insert_rule_v2(conn, clean)
    target = enabled[0] if enabled else rows[0]
    actions = _with_tags(_json_list(target["actions_json"]), tags)
    if not target["enabled"] and _without_tags(actions, tags):
        raise category_model.with_field(
            ValueError(
                f"a disabled rule already matches {what} (id {target['id']}): "
                "enable or edit it in Rules",
            ),
            field,
        )
    _rewrite_rule_actions(conn, target, actions, enable=True)
    return target["id"]


# --- Replacing an import account -----------------------------------------------


def _replaced_account(
    conn: sqlite3.Connection, replaces: Any, account_id: int | None, starts_on: str | None,
) -> int | None:
    """The id an account write replaces, checked; the caller ends it on `starts_on`."""
    if replaces is None:
        return None
    if isinstance(replaces, bool) or not isinstance(replaces, int):
        raise category_model.with_field(
            ValueError("replaces is the id of an import account"), "replaces",
        )
    if starts_on is None:
        raise category_model.with_field(
            ValueError("replacing an import account needs a start date"), "replaces",
        )
    if replaces == account_id:
        raise category_model.with_field(
            ValueError("an import account cannot replace itself"), "replaces",
        )
    old = conn.execute(
        "SELECT starts_on FROM import_accounts WHERE id = ?", (replaces,),
    ).fetchone()
    if old is None:
        raise category_model.with_field(
            ValueError(f"no import account has id {replaces}"), "replaces",
        )
    if old["starts_on"] is not None and old["starts_on"] >= starts_on:
        raise category_model.with_field(
            ValueError("the replaced import account starts on or after this date"),
            "replaces",
        )
    return replaces


def _end_replaced(conn: sqlite3.Connection, replaced: int | None, starts_on: str | None) -> None:
    if replaced is not None:
        conn.execute(
            "UPDATE import_accounts SET ends_on = ? WHERE id = ?", (starts_on, replaced),
        )


def _tags_option(tags: Any) -> list[str] | None:
    """The `tags` write option checked and normalized; `[]` clears, None leaves alone."""
    if tags is None:
        return None
    if not isinstance(tags, list):
        raise category_model.with_field(ValueError("tags is a list of tag names"), "tags")
    if len(tags) > rule_engine.MAX_TAGS_PER_ACTION:
        raise category_model.with_field(
            ValueError(f"an account adds at most {rule_engine.MAX_TAGS_PER_ACTION} tags"),
            "tags",
        )
    names = [
        category_model.validate_tag_name(name, f"tags[{i}]") for i, name in enumerate(tags)
    ]
    return list(dict.fromkeys(names))


def _check_import_account_unique(
    conn: sqlite3.Connection, clean: dict, exclude_id: int | None,
) -> None:
    # Ids and never values: these messages reach an HTTP response.
    row = conn.execute(
        "SELECT id FROM import_accounts WHERE source = ? AND source_account = ? "
        "AND id IS NOT ?",
        (clean["source"], clean["source_account"], exclude_id),
    ).fetchone()
    if row is not None:
        raise category_model.with_field(
            ValueError(f"this source account is already mapped (id {row['id']})"),
            "source_account",
        )
    if clean["monarch_account"]:
        row = conn.execute(
            "SELECT id FROM import_accounts WHERE monarch_account = ? AND id IS NOT ?",
            (clean["monarch_account"], exclude_id),
        ).fetchone()
        if row is not None:
            raise category_model.with_field(
                ValueError(
                    f"another import account replaces this Monarch account (id {row['id']})",
                ),
                "monarch_account",
            )


def _write_import_account_ledgers(
    conn: sqlite3.Connection, account_id: int, ledgers: dict[str, str],
) -> None:
    conn.execute(
        "DELETE FROM import_account_ledgers WHERE import_account_id = ?", (account_id,),
    )
    for ledger, account in ledgers.items():
        conn.execute(
            "INSERT INTO import_account_ledgers(import_account_id, ledger, account) "
            "VALUES (?, ?, ?)",
            (account_id, ledger, account),
        )


def list_import_accounts(
    db_path: Path | str, *, source: str | None = None,
) -> list[dict]:
    init_db(db_path)
    sql = "SELECT * FROM import_accounts"
    params: tuple = ()
    if source is not None:
        sql += " WHERE source = ?"
        params = (source,)
    with _connect(db_path) as conn:
        ledgers = _import_account_ledger_map(conn)
        return [
            _import_account_dict(
                row, ledgers, _account_tags(conn, row["source"], row["source_account"]),
            )
            for row in conn.execute(
                sql + " ORDER BY source, lower(label), source_account, id", params,
            ).fetchall()
        ]


def get_import_account(db_path: Path | str, account_id: int) -> dict | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        return _fetch_import_account(conn, account_id)


def create_import_account(
    db_path: Path | str, *, known_ledgers=None, replaces: Any = None, tags: Any = None,
    **fields: Any,
) -> dict:
    """Store an import account, all in one write.

    `replaces` names an import account this one takes over from: it is ended
    on this one's `starts_on`. `tags` are the tags the account's rule adds to
    every row of it; `[]` removes them, None leaves the rules alone.
    """
    clean = validate_import_account(fields, known_ledgers=known_ledgers)
    tags = _tags_option(tags)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_import_account_unique(conn, clean, None)
        replaced = _replaced_account(conn, replaces, None, clean["starts_on"])
        cur = conn.execute(
            "INSERT INTO import_accounts(source, source_account, label, starts_on, "
            "ends_on, monarch_account, enabled, currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (clean["source"], clean["source_account"], clean["label"],
             clean["starts_on"], clean["ends_on"], clean["monarch_account"],
             int(clean["enabled"]), clean["currency"]),
        )
        _write_import_account_ledgers(conn, cur.lastrowid, clean["ledgers"])
        _end_replaced(conn, replaced, clean["starts_on"])
        if tags is not None:
            _set_account_tags(conn, clean, tags)
        return _fetch_import_account(conn, cur.lastrowid)


def update_import_account(
    db_path: Path | str, account_id: int, *, known_ledgers=None, replaces: Any = None,
    tags: Any = None, **fields: Any,
) -> dict | None:
    """Merge a change onto a stored import account and validate the whole.

    ``ledgers``, when given, replaces the account's whole map. `replaces` and
    `tags` are as for `create_import_account`. An account whose source
    account is renamed keeps its tags: they move to the new account's rule.
    `None` back means no such account.
    """
    unknown = sorted(str(key) for key in set(fields) - set(IMPORT_ACCOUNT_FIELDS))
    if unknown:
        raise ValueError("unknown import account field(s): " + ", ".join(unknown))
    tags = _tags_option(tags)
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = _fetch_import_account(conn, account_id)
        if current is None:
            return None
        merged = {key: current[key] for key in IMPORT_ACCOUNT_FIELDS}
        merged.update(fields)
        clean = validate_import_account(
            merged,
            known_ledgers=known_ledgers if "ledgers" in fields else None,
            stored_ledgers=current["ledgers"],
        )
        _check_import_account_unique(conn, clean, account_id)
        replaced = _replaced_account(conn, replaces, account_id, clean["starts_on"])
        conn.execute(
            "UPDATE import_accounts SET source = ?, source_account = ?, label = ?, "
            "starts_on = ?, ends_on = ?, monarch_account = ?, enabled = ?, currency = ? "
            "WHERE id = ?",
            (clean["source"], clean["source_account"], clean["label"],
             clean["starts_on"], clean["ends_on"], clean["monarch_account"],
             int(clean["enabled"]), clean["currency"], account_id),
        )
        if "ledgers" in fields:
            _write_import_account_ledgers(conn, account_id, clean["ledgers"])
        _end_replaced(conn, replaced, clean["starts_on"])
        moved = (clean["source"], clean["source_account"]) != (
            current["source"], current["source_account"],
        )
        if moved and current["tags"]:
            _set_account_tags(conn, current, [])
            if tags is None:
                tags = current["tags"]
        if tags is not None:
            _set_account_tags(conn, clean, tags)
        return _fetch_import_account(conn, account_id)


def delete_import_account(db_path: Path | str, account_id: int) -> bool:
    """Delete an import account. The rule adding its tags, an ordinary rule, stays."""
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "DELETE FROM import_account_ledgers WHERE import_account_id = ?",
            (account_id,),
        )
        cur = conn.execute("DELETE FROM import_accounts WHERE id = ?", (account_id,))
        return cur.rowcount > 0


def monarch_cutovers(db_path: Path | str) -> dict[str, str]:
    """Monarch account display name -> the ISO date Monarch stops booking it.

    Only enabled accounts count: a disabled one is not imported from the
    file, so stopping Monarch as well would leave the account booked by
    nobody.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        return {
            row["monarch_account"]: row["starts_on"]
            for row in conn.execute(
                "SELECT monarch_account, starts_on FROM import_accounts "
                "WHERE enabled = 1 AND monarch_account != '' AND starts_on IS NOT NULL",
            ).fetchall()
        }


# =============================================================================
# Schema-meta helpers
# =============================================================================


def get_meta(db_path: Path | str, key: str) -> str | None:
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (key,),
        ).fetchone()
        return row["value"] if row else None


def delete_meta(db_path: Path | str, key: str) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("DELETE FROM schema_meta WHERE key = ?", (key,))


def set_meta(db_path: Path | str, key: str, value: str) -> None:
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


MONARCH_SESSION_REFUSED_AT = "monarch_session_refused_at"


@contextmanager
def monarch_session_watch(db_path: Path | str | None):
    """Around a sync's fetch: record that Monarch refused the stored session,
    and forget it once a fetch works. The settings page reads it back. Any
    other failure says nothing about the session and leaves the record as it
    is, and a record that cannot be written never fails the sync."""
    from istota.money._vendor.monarch_client import MonarchAuthError

    def record(refused: bool) -> None:
        if db_path is None:
            return
        try:
            if refused:
                now = datetime.datetime.now(datetime.timezone.utc)
                set_meta(db_path, MONARCH_SESSION_REFUSED_AT, f"{now:%Y-%m-%d %H:%M:%S}")
            else:
                delete_meta(db_path, MONARCH_SESSION_REFUSED_AT)
        except sqlite3.Error as exc:
            logger.warning("monarch_session_record_failed error=%s", type(exc).__name__)

    try:
        yield
    except MonarchAuthError:
        record(True)
        raise
    record(False)


def monarch_session_refused_since(db_path: Path | str, stored_at: str) -> bool:
    """Whether Monarch refused the session stored at ``stored_at``, the
    ``secrets`` table's UTC ``YYYY-MM-DD HH:MM:SS``. A session stored after
    the refusal has not been tried yet."""
    refused_at = get_meta(db_path, MONARCH_SESSION_REFUSED_AT)
    return bool(refused_at) and refused_at > stored_at


def has_invoicing_data(db_path: Path | str) -> bool:
    """True if invoicing collection tables have any rows."""
    init_db(db_path)
    with _connect(db_path) as conn:
        for table in ("invoicing_clients", "invoicing_services",
                      "invoicing_companies"):
            row = conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            if row:
                return True
    return False


def has_foreign_import_account(db_path: Path | str) -> bool:
    """True if an enabled import account is set to a currency other than USD.

    Such an account books rows its ledger converts through exchange rates,
    which the daily money job fetches.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM import_accounts WHERE enabled = 1 "
            "AND currency NOT IN ('', 'USD') LIMIT 1"
        ).fetchone()
    return row is not None


def has_tax_data(db_path: Path | str) -> bool:
    """True if tax *collection* tables have any rows.

    Deliberately excludes ``tax_settings`` because ``save_tax`` always
    writes ``filing_status`` / ``tax_year`` even when the rest of the
    config is just dataclass defaults — using it as a populated-check
    would falsely lock out legacy migration after any save round-trip.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        for query in (
            "SELECT 1 FROM tax_account_patterns LIMIT 1",
            "SELECT 1 FROM tax_year_rates LIMIT 1",
        ):
            row = conn.execute(query).fetchone()
            if row:
                return True
    return False


def has_monarch_config_rows(db_path: Path | str) -> bool:
    """True if any monarch profile *or* map row exists, global included.

    What the legacy importer must ask before it replaces the global maps
    wholesale. Distinct from :func:`has_monarch_data`, which answers
    sync-monarch's "is there anything to sync" and so stays profile-only.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        profile = conn.execute(
            "SELECT 1 FROM monarch_profiles WHERE id != ? LIMIT 1",
            (GLOBAL_PROFILE_ID,),
        ).fetchone()
        if profile is not None:
            return True
        # The maps live in the rules, so the question is asked of the subset
        # that *is* a map (`_v2_map_rules`: not seeded, a view's field and
        # action). `_migrate._section_already_populated` reads this to decide
        # whether the legacy ACCOUNTING.md import may overwrite stored config,
        # and a rule that is not part of any map is not the config it is
        # asking about. Before the v2 migration the legacy tables are the
        # only copy, so they are asked instead.
        if _rules_v2_migrated(conn):
            return bool(_v2_map_rules(conn))
        return _legacy_map_rows_exist(conn)


def _legacy_map_rows_exist(conn: sqlite3.Connection) -> bool:
    queries = (
        ("monarch_account_map", "SELECT 1 FROM monarch_account_map LIMIT 1"),
        ("monarch_category_map", "SELECT 1 FROM monarch_category_map LIMIT 1"),
        ("transaction_rules",
         "SELECT 1 FROM transaction_rules WHERE origin != 'seed' AND ("
         "  (field = 'account' AND action = 'contra_account')"
         "  OR (field = 'category' AND action = 'posting_account')"
         "  OR (field = 'tag' AND action = 'skip')) LIMIT 1"),
    )
    for table, sql in queries:
        if _has_table(conn, table) and conn.execute(sql).fetchone() is not None:
            return True
    return False


def has_monarch_data(db_path: Path | str) -> bool:
    """True if any non-global ``monarch_profiles`` row exists.

    Excludes ``monarch_settings`` for the same reason as :func:`has_tax_data`.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM monarch_profiles WHERE id != ? LIMIT 1",
            (GLOBAL_PROFILE_ID,),
        ).fetchone()
        return row is not None


# =============================================================================
# The Monarch category conversion
# =============================================================================
#
# The user's Monarch map rules (`category iexact <name>` -> `book` a ledger's
# posting) become categories with an account per ledger, the rule keeping its
# id, condition, priority and source and pointing at the category instead. A
# proposal comes first; the apply checks the edited proposal books every case
# as before (structurally, by name, and over every synced row), keeps a backup
# of every rewritten rule's actions, and is revertible. Once applied, the
# category-map writers refuse: a fresh `book` rule beats a category in
# `book_accounts` whatever its priority.

_CONVERSION_SENTINEL = "monarch_category_conversion_at"
_CONVERSION_BACKUP = "monarch_category_conversion_backup"
# The existing categories the conversion changed, as they were before it:
# category id -> {"account", "ledger_accounts" (ledger -> account, or None for
# no row), "updated_at" (the conversion's write, to tell a later edit)}.
_CONVERSION_CATEGORY_BACKUP = "monarch_category_conversion_category_backup"
_MIGRATED_ORIGIN = "migrated"
# A new transfer category has no account `suggest_account` can propose. The
# seed's own `Transfer` account is the household default until the user picks
# one in the proposal; the business ledger's account is never copied in.
_TRANSFER_DEFAULT_ACCOUNT = "Equity:Transfers"
_CONVERSION_SCOPE = "monarch-api"
_CONVERSION_CONTRA = "Equity:Conversion-Check"
_REFUSAL_CASES_SHOWN = 20


class ConversionConflict(ValueError):
    """A rule changed since the proposal, or since the conversion for a revert.

    The routes answer 409. The message names the rule by id only.
    """

    def __init__(self, rule_id: int, message: str | None = None):
        self.rule_id = rule_id
        super().__init__(
            message or f"rule {rule_id} changed since the proposal; ask for a new one",
        )


def _case_line(case: dict) -> str:
    reason = case["reason"]
    if reason == "category_shadowed":
        return (
            f"'{case['monarch_category']}': rule {case['by_rule']} sets the "
            "category before the converted rule"
        )
    if reason == "category_shared":
        rules = ", ".join(str(r) for r in case["rule_ids"])
        return (
            f"category {case['category_id']} in {case['ledger']}: rules {rules} "
            f"book {case['was']} there and would book {case['would_be']}"
        )
    line = (
        f"'{case['monarch_category']}' in {case['ledger']}: "
        f"{case['was']} would become {case['would_be']}"
    )
    if reason == "rows":
        line += f" ({case['rows']} synced row{'' if case['rows'] == 1 else 's'})"
    return line


class ConversionRefused(ValueError):
    """The converted rules would book a case differently. The routes answer 400.

    `cases` names each case by Monarch category, ledger and the two accounts,
    never by merchant or amount.
    """

    def __init__(self, cases: list[dict]):
        self.cases = list(cases)
        shown = "; ".join(_case_line(c) for c in self.cases[:_REFUSAL_CASES_SHOWN])
        more = len(self.cases) - _REFUSAL_CASES_SHOWN
        tail = f"; and {more} more" if more > 0 else ""
        super().__init__(
            "the conversion would change how Monarch rows book: " + shown + tail,
        )


class CategoryMapConvertedError(ValueError):
    """A category-map write after the conversion. The routes answer 409."""

    def __init__(self) -> None:
        super().__init__(
            "the Monarch category map was converted into categories; set a "
            "category's account per ledger in Settings → Categories",
        )


def _monarch_name_key(name: str) -> str:
    """The name with case, `&`/`and`, punctuation and whitespace folded away."""
    return re.sub(r"[\W_]+", "", name.lower().replace("&", " and "))


def _kind_for_account(account: str) -> str:
    root = account.split(":", 1)[0]
    return {"Expenses": "expense", "Income": "income"}.get(root, "transfer")


def _conversion_applied(conn: sqlite3.Connection) -> bool:
    return _has_meta(conn, _CONVERSION_SENTINEL)


def _refuse_category_map_write(conn: sqlite3.Connection) -> None:
    if _conversion_applied(conn):
        raise CategoryMapConvertedError()


def _meta_value(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM schema_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else None


def _conversion_backup(conn: sqlite3.Connection) -> dict[str, dict]:
    raw = _meta_value(conn, _CONVERSION_BACKUP)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _converted_names(conn: sqlite3.Connection) -> set[str]:
    """Lowercased Monarch names of every rule the conversion rewrote."""
    names: set[str] = set()
    for rule_id in _conversion_backup(conn):
        try:
            rule = _fetch_rule_v2(conn, int(rule_id))
        except ValueError:
            continue
        if rule is None:
            continue
        for condition in rule["conditions"]:
            value = condition.get("value") if isinstance(condition, dict) else None
            if condition.get("field") == "category" and isinstance(value, str):
                names.add(value.lower())
    return names


def _refuse_converted_category_map(
    conn: sqlite3.Connection, maps: list[dict[str, str]],
) -> None:
    """`save_monarch`'s half: refuse a map that would book a converted name."""
    if not _conversion_applied(conn):
        return
    names = _converted_names(conn)
    for mapping in maps:
        if any(key.lower() in names for key in (mapping or {})):
            raise CategoryMapConvertedError()


def _conversion_candidate(rule: dict) -> tuple[str | None, dict | None]:
    """Whether one rule is a Monarch map rule the conversion can rewrite.

    `(None, None)` for a rule that books no posting, which is not a
    candidate at all; `(reason, None)` for a candidate left as it is;
    `(None, {"name", "books"})` for a convertible one, `books` being
    lowercased ledger -> account, the first action per ledger winning as it
    does at classification.
    """
    actions = rule["actions"]
    if not any(
        isinstance(a, dict) and a.get("type") == "book" and a.get("slot") == "posting"
        for a in actions
    ):
        return None, None
    if not rule["enabled"]:
        return "disabled", None
    conditions = rule["conditions"]
    condition = conditions[0] if len(conditions) == 1 else None
    if (
        not isinstance(condition, dict)
        or condition.get("field") != "category"
        or condition.get("op") != "iexact"
        or not isinstance(condition.get("value"), str)
        or not condition["value"].strip()
    ):
        return "conditions", None
    books: dict[str, str] = {}
    for action in actions:
        if not (
            isinstance(action, dict)
            and action.get("type") == "book"
            and action.get("slot") == "posting"
        ):
            return "actions", None
        ledger = action.get("ledger") or ""
        if not ledger:
            return "no_ledger", None
        books.setdefault(ledger.lower(), action["account"])
    return None, {"name": condition["value"], "books": books}


def _categories_in(conn: sqlite3.Connection) -> dict[int, category_model.Category]:
    ledgers = _ledger_accounts(conn)
    return {
        row["id"]: _category_from_dict(
            {**dict(row), "ledger_accounts": ledgers.get(row["id"], {})},
        )
        for row in conn.execute("SELECT * FROM money_categories").fetchall()
    }


def _profile_ledgers(conn: sqlite3.Connection) -> dict[str, str]:
    """Monarch profile name -> lowercased ledger, for profiles with a ledger."""
    return {
        row["name"]: row["ledger"].lower()
        for row in conn.execute(
            "SELECT name, ledger FROM monarch_profiles WHERE id != ? AND ledger != ''",
            (GLOBAL_PROFILE_ID,),
        ).fetchall()
    }


def _synced_category_counts(conn: sqlite3.Connection) -> dict[str, int]:
    if not _has_table(conn, "monarch_synced_transactions"):
        return {}
    return {
        row["src_category"]: row["n"]
        for row in conn.execute(
            "SELECT src_category, COUNT(*) AS n FROM monarch_synced_transactions "
            "WHERE src_category IS NOT NULL GROUP BY src_category",
        ).fetchall()
    }


def _fidelity_repoint_targets(
    conn: sqlite3.Connection, name_targets: dict[str, int],
) -> dict[int, int]:
    """Fidelity seed rules still in their seeded shape -> the converted category.

    `name_targets` is converted Monarch name (as the rule spells it) ->
    category. A pair's `monarch` name matches case-insensitively, then by the
    folded key when that names one category only.
    """
    by_lower = {name.lower(): cid for name, cid in name_targets.items()}
    by_key: dict[str, set[int]] = {}
    for name, cid in name_targets.items():
        by_key.setdefault(_monarch_name_key(name), set()).add(cid)
    pairs = {
        (p["category"].lower(), p["subcategory"].lower()): p
        for p in fidelity_category_pairs()
    }
    out: dict[int, int] = {}
    for row in conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE source = ? AND origin = ? "
        "AND updated_at = created_at ORDER BY id",
        (FIDELITY_SOURCE, SEED_ORIGIN),
    ).fetchall():
        conditions = _json_list(row["conditions_json"])
        if len(conditions) != 2 or not all(isinstance(c, dict) for c in conditions):
            continue
        fields = {c.get("field"): c.get("value") for c in conditions}
        category, subcategory = fields.get("category"), fields.get("subcategory")
        if not isinstance(category, str) or not isinstance(subcategory, str):
            continue
        pair = pairs.get((category.lower(), subcategory.lower()))
        if pair is None:
            continue
        cid = by_lower.get(pair["monarch"].lower())
        if cid is None:
            candidates = by_key.get(_monarch_name_key(pair["monarch"]), set())
            if len(candidates) == 1:
                cid = next(iter(candidates))
        if cid is not None:
            out[row["id"]] = cid
    return out


def _rules_naming(
    rules: list[dict], converted_names: set[str], repointed: set[int],
) -> dict[int, list[int]]:
    """Category id -> the enabled rules that book through it and keep doing so.

    Left out: a seed-shaped `category iexact <name>` rule for a converted
    name, which the converted rule shadows, a Fidelity rule the conversion
    re-points, and every shipped seed rule: its category's per-ledger account
    is the default the conversion exists to set, and a real Monarch row a seed
    rule classifies is still held by the row check.
    """
    out: dict[int, list[int]] = {}
    for rule in rules:
        if not rule["enabled"] or rule["id"] in repointed or rule["origin"] == SEED_ORIGIN:
            continue
        conditions = rule["conditions"]
        if (
            rule["source"] in _VIEW_SOURCES
            and len(conditions) == 1
            and isinstance(conditions[0], dict)
            and conditions[0].get("field") == "category"
            and conditions[0].get("op") == "iexact"
            and isinstance(conditions[0].get("value"), str)
            and conditions[0]["value"].lower() in converted_names
        ):
            continue
        for action in rule["actions"]:
            if isinstance(action, dict) and action.get("type") == "category":
                cid = action.get("category_id")
                if isinstance(cid, int) and not isinstance(cid, bool):
                    _add_reference(out, cid, rule["id"])
    return out


def _effective_changes(
    old: category_model.Category,
    new: category_model.Category,
    ledgers: set[str],
) -> list[tuple[str, str, str]]:
    return [
        (ledger, category_model.account_for(old, ledger),
         category_model.account_for(new, ledger))
        for ledger in sorted(ledgers)
        if category_model.account_for(old, ledger) != category_model.account_for(new, ledger)
    ]


def _conversion_proposal(conn: sqlite3.Connection) -> dict:
    rules = [
        _rule_v2_dict(r) for r in conn.execute(
            "SELECT * FROM transaction_rules_v2 ORDER BY priority, id",
        ).fetchall()
    ]
    categories = _categories_in(conn)
    profiles = _profile_ledgers(conn)
    seeds = _monarch_name_categories(conn, sources=_VIEW_SOURCES, seed_only=True)
    counts = _synced_category_counts(conn)

    candidates: list[tuple[dict, dict]] = []
    not_converted: list[dict] = []
    for rule in rules:
        if rule["source"] != _CONVERSION_SCOPE:
            continue
        reason, info = _conversion_candidate(rule)
        if reason is not None:
            not_converted.append({"id": rule["id"], "reason": reason})
        elif info is not None:
            candidates.append((rule, info))

    converted_names = {info["name"].lower() for _, info in candidates}
    name_targets = {info["name"]: 0 for _, info in candidates}
    repointed = set(_fidelity_repoint_targets(conn, name_targets))
    naming = _rules_naming(rules, converted_names, repointed)
    ledgers = set(profiles.values())
    for _, info in candidates:
        ledgers.update(info["books"])

    groups: dict[tuple, list[tuple[dict, dict]]] = {}
    for rule, info in candidates:
        key = (
            _monarch_name_key(info["name"]),
            seeds.get(info["name"].lower()),
            tuple(sorted(info["books"].items())),
        )
        groups.setdefault(key, []).append((rule, info))

    claimed: dict[int, dict[str, str]] = {}
    taken_names = {
        (c.group_name.lower(), c.name.lower()) for c in categories.values()
    }

    def can_take(category_id: int, books: dict[str, str]) -> bool:
        if category_id in claimed:
            return claimed[category_id] == books
        old = categories[category_id]
        new = dataclasses.replace(
            old, ledger_accounts={**old.ledger_accounts, **books},
        )
        return not (_effective_changes(old, new, ledgers) and naming.get(category_id))

    entries: list[dict] = []
    for (_, seed_id, books_items), members in groups.items():
        books = dict(books_items)
        names = list(dict.fromkeys(info["name"] for _, info in members))
        spelling = max(names, key=lambda n: (counts.get(n, 0), -names.index(n)))
        target = seed_id if seed_id in categories and can_take(seed_id, books) else None
        if target is None:
            same_name = next(
                (c.id for c in sorted(categories.values(), key=lambda c: c.id)
                 if (c.group_name.lower(), c.name.lower()) == ("", spelling.lower())),
                None,
            )
            if same_name is not None and can_take(same_name, books):
                target = same_name
        if target is not None:
            claimed[target] = books
            category = categories[target]
            proposal_category = {
                "id": target, "name": category.name, "group_name": category.group_name,
                "kind": category.kind, "label": category_model.category_label(category),
            }
            account = category.account
        else:
            name = spelling
            suffix = 2
            while ("", name.lower()) in taken_names:
                name = f"{spelling} ({suffix})"
                suffix += 1
            taken_names.add(("", name.lower()))
            kind = _kind_for_account(books[sorted(books)[0]])
            account = (
                category_model.suggest_account(kind, "", name) or _TRANSFER_DEFAULT_ACCOUNT
            )
            proposal_category = {
                "id": None, "name": name, "group_name": "", "kind": kind, "label": name,
            }
        entries.append({
            "monarch_names": names,
            "category": proposal_category,
            "account": account,
            "ledger_accounts": books,
            "rule_ids": [
                {"id": rule["id"], "updated_at": rule["updated_at"]} for rule, _ in members
            ],
        })

    return {
        "converted_at": _meta_value(conn, _CONVERSION_SENTINEL),
        "ledgers": sorted(set(profiles.values())),
        "entries": entries,
        "not_converted": not_converted,
    }


def _plan_error(message: str, field: str) -> ValueError:
    return category_model.with_field(ValueError(message), field)


def _prefixed(exc: ValueError, index: int) -> ValueError:
    field = getattr(exc, "field", "") or ""
    if field == "account" or field.startswith("ledger_accounts"):
        path = f"entries[{index}].{field}"
    else:
        path = f"entries[{index}].category.{field}" if field else f"entries[{index}]"
    return category_model.with_field(ValueError(str(exc)), path)


def _validate_conversion_plan(
    plan: Any, categories: dict[int, category_model.Category],
) -> list[dict]:
    """The plan's entries, checked for shape, as plain dicts. Raises with a `field`."""
    if not isinstance(plan, dict) or not isinstance(plan.get("entries"), list):
        raise _plan_error("the plan must be an object with an entries list", "entries")
    seen_rules: set[int] = set()
    by_category: dict[int, int] = {}
    new_names: dict[tuple[str, str], int] = {}
    out: list[dict] = []
    for i, raw in enumerate(plan["entries"]):
        base = f"entries[{i}]"
        if not isinstance(raw, dict):
            raise _plan_error("an entry must be an object", base)
        rule_ids = raw.get("rule_ids")
        if not isinstance(rule_ids, list) or not rule_ids:
            raise _plan_error("an entry needs the rules it replaces", f"{base}.rule_ids")
        rules: list[tuple[int, str]] = []
        for j, item in enumerate(rule_ids):
            path = f"{base}.rule_ids[{j}]"
            rule_id = item.get("id") if isinstance(item, dict) else None
            updated_at = item.get("updated_at") if isinstance(item, dict) else None
            if isinstance(rule_id, bool) or not isinstance(rule_id, int) or not isinstance(
                updated_at, str,
            ):
                raise _plan_error("a rule is an id with its updated_at", path)
            if rule_id in seen_rules:
                raise _plan_error(f"rule {rule_id} is in the plan twice", path)
            seen_rules.add(rule_id)
            rules.append((rule_id, updated_at))
        try:
            account = category_model.validate_ledger_account(raw.get("account"), "account")
        except ValueError as exc:
            raise _prefixed(exc, i) from None
        ledger_accounts = raw.get("ledger_accounts")
        if not isinstance(ledger_accounts, dict):
            raise _plan_error("ledger_accounts must be an object", f"{base}.ledger_accounts")
        try:
            clean_ledgers = {
                category_model.validate_ledger_name(ledger, "ledger_accounts"):
                    category_model.validate_ledger_account(
                        value, f"ledger_accounts.{str(ledger).lower()}",
                    )
                for ledger, value in ledger_accounts.items()
            }
        except ValueError as exc:
            raise _prefixed(exc, i) from None
        category = raw.get("category")
        if not isinstance(category, dict):
            raise _plan_error("category must be an object", f"{base}.category")
        category_id = category.get("id")
        entry = {
            "index": i, "rules": rules, "account": account,
            "ledger_accounts": clean_ledgers, "category_id": None, "new": None,
            "monarch_names": [n for n in raw.get("monarch_names") or [] if isinstance(n, str)],
        }
        if category_id is not None:
            if isinstance(category_id, bool) or not isinstance(category_id, int) or (
                category_id not in categories
            ):
                raise _plan_error("there is no category with that id", f"{base}.category.id")
            earlier = by_category.get(category_id)
            if earlier is not None and (
                out[earlier]["account"] != account
                or out[earlier]["ledger_accounts"] != clean_ledgers
            ):
                raise _plan_error(
                    f"entries {earlier} and {i} name one category with different accounts",
                    f"{base}.category.id",
                )
            by_category.setdefault(category_id, i)
            entry["category_id"] = category_id
        else:
            try:
                clean = category_model.validate_category_fields({
                    "name": category.get("name"),
                    "group_name": category.get("group_name", ""),
                    "kind": category.get("kind"),
                    "account": account,
                    "ledger_accounts": clean_ledgers,
                })
            except ValueError as exc:
                raise _prefixed(exc, i) from None
            name_key = (clean["group_name"].lower(), clean["name"].lower())
            existing = next(
                (c.id for c in categories.values()
                 if (c.group_name.lower(), c.name.lower()) == name_key),
                None,
            )
            if existing is not None:
                raise _plan_error(
                    f"a category with this group and name already exists (id {existing})",
                    f"{base}.category.name",
                )
            if name_key in new_names:
                raise _plan_error(
                    f"entries {new_names[name_key]} and {i} make the same category",
                    f"{base}.category.name",
                )
            new_names[name_key] = i
            entry["new"] = clean
        out.append(entry)
    return out


def _booking(cls, txn, ledger: str, categories) -> tuple[bool, str | None]:
    if rule_engine.skipped_in(cls, ledger):
        return True, None
    posting, _ = rule_engine.book_accounts(
        cls, txn, ledger=ledger, categories=categories,
        fallback_contra=_CONVERSION_CONTRA,
    )
    return False, posting


def _shown(booking: tuple[bool, str | None]) -> str:
    return "skipped" if booking[0] else str(booking[1])


_UNCATEGORIZED_ROOTS = (
    "Expenses:Uncategorized", "Income:Uncategorized", "Equity:Transfers:Uncategorized",
)


def _gains_an_account(
    old: tuple[bool, str | None], new: tuple[bool, str | None], ledger: str, booked: set[str],
) -> bool:
    """A ledger the converted rule never booked, which fell back to an
    uncategorized account and now gets the category's. That is the change
    the conversion exists to make (a household profile beside a business
    one), so neither check refuses it."""
    if ledger in booked or old[0] or new[0] or not old[1]:
        return False
    return any(
        old[1] == root or old[1].startswith(root + ":") for root in _UNCATEGORIZED_ROOTS
    )


def _compile_scope(rules: list[dict], source: str) -> list[rule_engine.CompiledRuleV2]:
    compiled, _ = rule_engine.compile_rules_v2_reporting(
        rule_engine.to_rule_v2(r) for r in rules if r["enabled"]
    )
    return rule_engine.rules_v2_in_scope(compiled, source)


def _prepare_conversion(conn: sqlite3.Connection, plan: Any) -> dict:
    """Validate the plan and run the three checks. Writes nothing; raises on a refusal."""
    from datetime import date as date_type

    from istota.money import db as money_db
    from istota.money.core.importers.base import NormalizedTransaction

    old_categories = _categories_in(conn)
    entries = _validate_conversion_plan(plan, old_categories)
    rules = [
        _rule_v2_dict(r) for r in conn.execute(
            "SELECT * FROM transaction_rules_v2 ORDER BY priority, id",
        ).fetchall()
    ]
    by_id = {rule["id"]: rule for rule in rules}

    # 1. Nothing listed changed since the proposal.
    for entry in entries:
        for rule_id, updated_at in entry["rules"]:
            rule = by_id.get(rule_id)
            if rule is None or rule["updated_at"] != updated_at:
                raise ConversionConflict(rule_id)

    infos: dict[int, dict] = {}
    for entry in entries:
        for j, (rule_id, _) in enumerate(entry["rules"]):
            rule = by_id[rule_id]
            reason, info = _conversion_candidate(rule)
            if info is None or rule["source"] != _CONVERSION_SCOPE:
                raise _plan_error(
                    f"rule {rule_id} is not a Monarch map rule the conversion can rewrite"
                    + (f" ({reason})" if reason else ""),
                    f"entries[{entry['index']}].rule_ids[{j}]",
                )
            infos[rule_id] = info

    new_categories = dict(old_categories)
    targets: dict[int, int] = {}
    for entry in entries:
        if entry["category_id"] is not None:
            cid = entry["category_id"]
            old = old_categories[cid]
            new_categories[cid] = dataclasses.replace(
                old, account=entry["account"],
                ledger_accounts={**old.ledger_accounts, **entry["ledger_accounts"]},
            )
        else:
            # Not stored yet: a negative id stands in for the checks.
            cid = -(entry["index"] + 1)
            clean = entry["new"]
            new_categories[cid] = category_model.Category(
                id=cid, name=clean["name"], group_name=clean["group_name"],
                kind=clean["kind"], account=clean["account"], archived=False,
                origin=_USER_ORIGIN, ledger_accounts=dict(clean["ledger_accounts"]),
            )
        entry["target"] = cid
        for rule_id, _ in entry["rules"]:
            targets[rule_id] = cid

    new_rules = [
        {**rule, "actions": [{"type": "category", "category_id": targets[rule["id"]]}]}
        if rule["id"] in targets else rule
        for rule in rules
    ]
    profiles = _profile_ledgers(conn)
    ledgers = set(profiles.values())
    for entry in entries:
        ledgers.update(entry["ledger_accounts"])
    for info in infos.values():
        ledgers.update(info["books"])

    old_scope = _compile_scope(rules, _CONVERSION_SCOPE)
    new_scope = _compile_scope(new_rules, _CONVERSION_SCOPE)
    cases: list[dict] = []

    # 2. Structural: the name alone, which covers names with no synced row.
    for entry in entries:
        for rule_id, _ in entry["rules"]:
            info = infos[rule_id]
            txn = NormalizedTransaction(
                date=date_type.today(), amount=float("nan"), payee="",
                category=info["name"],
            )
            old_cls = rule_engine.classify(txn, old_scope)
            new_cls = rule_engine.classify(txn, new_scope)
            if new_cls.category_id != entry["target"]:
                by_rule = next(
                    (hit.rule_id for hit in new_cls.hits if hit.slot == "category"), None,
                )
                cases.append({
                    "reason": "category_shadowed", "monarch_category": info["name"],
                    "rule_id": rule_id, "by_rule": by_rule,
                })
            for ledger in sorted(ledgers):
                old = _booking(old_cls, txn, ledger, old_categories)
                new = _booking(new_cls, txn, ledger, new_categories)
                expected = info["books"].get(ledger)
                if not old[0] and expected is not None:
                    old = (False, expected)
                if new != old and not _gains_an_account(old, new, ledger, set(info["books"])):
                    cases.append({
                        "reason": "account", "monarch_category": info["name"],
                        "rule_id": rule_id, "ledger": ledger,
                        "was": _shown(old), "would_be": _shown(new),
                    })

    converted_names = {info["name"].lower() for info in infos.values()}
    name_targets = {infos[rid]["name"]: cid for rid, cid in targets.items()}
    repoint = _fidelity_repoint_targets(conn, name_targets)
    naming = _rules_naming(rules, converted_names, set(repoint))
    for cid in sorted({e["category_id"] for e in entries if e["category_id"] is not None}):
        users = naming.get(cid)
        if not users:
            continue
        for ledger, was, would_be in _effective_changes(
            old_categories[cid], new_categories[cid], ledgers,
        ):
            cases.append({
                "reason": "category_shared", "category_id": cid, "ledger": ledger,
                "rule_ids": users, "was": was, "would_be": would_be,
            })
    if cases:
        raise ConversionRefused(cases)

    # 3. Every synced row, old rules against new. Comparing every row rather
    # than only those a converted rule hit is a superset: an untouched row
    # books the same unless a category it lands in changed.
    rows = (
        money_db.get_recent_source_rows(conn, limit=None)
        if _has_table(conn, "monarch_synced_transactions") else []
    )
    scopes: dict[str, tuple[list, list]] = {_CONVERSION_SCOPE: (old_scope, new_scope)}
    differing: dict[tuple[str, str, str, str], int] = {}
    for txn in rows:
        source = txn.raw.get("source") or _CONVERSION_SCOPE
        if source not in scopes:
            scopes[source] = (_compile_scope(rules, source), _compile_scope(new_rules, source))
        old_rules, new_rules_scoped = scopes[source]
        profile_ledger = profiles.get(txn.raw.get("profile") or "")
        row_ledgers = [profile_ledger] if profile_ledger else sorted(ledgers)
        old_cls = rule_engine.classify(txn, old_rules)
        new_cls = rule_engine.classify(txn, new_rules_scoped)
        converted_hits = [hit.rule_id for hit in old_cls.hits if hit.rule_id in infos]
        booked = {ledger for rid in converted_hits for ledger in infos[rid]["books"]}
        for ledger in row_ledgers:
            old = _booking(old_cls, txn, ledger, old_categories)
            new = _booking(new_cls, txn, ledger, new_categories)
            if old != new and not (
                converted_hits and _gains_an_account(old, new, ledger, booked)
            ):
                key = (ledger, txn.category, _shown(old), _shown(new))
                differing[key] = differing.get(key, 0) + 1
    if differing:
        raise ConversionRefused([
            {"reason": "rows", "ledger": ledger, "monarch_category": category,
             "was": was, "would_be": would_be, "rows": count}
            for (ledger, category, was, would_be), count in sorted(differing.items())
        ])

    return {
        "entries": entries, "infos": infos, "rules": by_id,
        "repoint_names": name_targets, "rows_checked": len(rows),
    }


def _conversion_category_backup(conn: sqlite3.Connection) -> dict[str, dict]:
    raw = _meta_value(conn, _CONVERSION_CATEGORY_BACKUP)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _record_category_before(
    conn: sqlite3.Connection, backup: dict[str, dict], cid: int, ledgers, now: str,
) -> None:
    """Keep what the conversion is about to change on an existing category.
    A category an earlier conversion recorded keeps its first prior state."""
    record = backup.setdefault(str(cid), {})
    if "account" not in record:
        found = conn.execute(
            "SELECT account FROM money_categories WHERE id = ?", (cid,),
        ).fetchone()
        record["account"] = found["account"] if found is not None else None
    prior = record.setdefault("ledger_accounts", {})
    for ledger in ledgers:
        if ledger in prior:
            continue
        found = conn.execute(
            "SELECT account FROM category_ledger_accounts WHERE category_id = ? AND ledger = ?",
            (cid, ledger),
        ).fetchone()
        prior[ledger] = found["account"] if found is not None else None
    record["updated_at"] = now


def _apply_conversion(conn: sqlite3.Connection, prepared: dict) -> dict:
    now = _iso_now()
    backup = _conversion_backup(conn)
    category_backup = _conversion_category_backup(conn)
    real: dict[int, int] = {}
    created: list[int] = []
    updated: list[int] = []
    for entry in prepared["entries"]:
        if entry["new"] is not None:
            cid = _insert_category(conn, entry["new"], origin=_USER_ORIGIN)
            created.append(cid)
        else:
            cid = entry["category_id"]
            _record_category_before(conn, category_backup, cid, entry["ledger_accounts"], now)
            conn.execute(
                "UPDATE money_categories SET account = ?, updated_at = ? WHERE id = ?",
                (entry["account"], now, cid),
            )
            for ledger, account in entry["ledger_accounts"].items():
                conn.execute(
                    "INSERT INTO category_ledger_accounts(category_id, ledger, account) "
                    "VALUES (?, ?, ?) ON CONFLICT(category_id, ledger) "
                    "DO UPDATE SET account = excluded.account",
                    (cid, ledger, account),
                )
            if cid not in updated:
                updated.append(cid)
        real[entry["target"]] = cid
        for rule_id, _ in entry["rules"]:
            backup[str(rule_id)] = {
                "actions": prepared["rules"][rule_id]["actions"], "updated_at": now,
            }
            conn.execute(
                "UPDATE transaction_rules_v2 SET actions_json = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps([{"type": "category", "category_id": cid}]), now, rule_id),
            )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (_CONVERSION_BACKUP, json.dumps(backup, ensure_ascii=False)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (_CONVERSION_CATEGORY_BACKUP, json.dumps(category_backup, ensure_ascii=False)),
    )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (_CONVERSION_SENTINEL, now),
    )
    name_targets = {
        name: real[cid] for name, cid in prepared["repoint_names"].items()
    }
    repoint = _fidelity_repoint_targets(conn, name_targets)
    for rule_id, cid in repoint.items():
        conn.execute(
            "UPDATE transaction_rules_v2 SET actions_json = ?, origin = ?, updated_at = ? "
            "WHERE id = ?",
            (json.dumps([{"type": "category", "category_id": cid}]),
             _MIGRATED_ORIGIN, now, rule_id),
        )
    converted = sum(len(entry["rules"]) for entry in prepared["entries"])
    logger.info(
        "monarch category conversion: %d rules, %d categories created, "
        "%d Fidelity rules re-pointed", converted, len(created), len(repoint),
    )
    return {
        "converted": converted,
        "categories_created": created,
        "categories_updated": updated,
        "fidelity_repointed": len(repoint),
        "converted_at": now,
    }


def convert_monarch_category_rules(
    db_path: Path | str, *, plan: Any = None, apply: bool = False,
) -> dict:
    """Turn the Monarch map rules into categories with an account per ledger.

    With no plan: the proposal (`entries`, `not_converted`, `ledgers`,
    `converted_at`). With a plan and `apply=False`: the three checks alone,
    nothing written. With a plan and `apply=True`: the checks, then in the
    same `BEGIN IMMEDIATE` transaction the backup, the categories, the
    rewritten rules, the sentinel and the Fidelity re-point.

    Raises `ConversionConflict` (a listed rule changed), `ConversionRefused`
    (a case would book differently), `RulesNotMigratedError`, or a
    `ValueError` with a `field` path for a malformed plan.
    """
    from istota.money import db as money_db

    init_db(db_path)
    # The row check reads `monarch_synced_transactions` from the same file.
    money_db.init_db(db_path)
    with _connect(db_path) as conn:
        if apply:
            conn.execute("BEGIN IMMEDIATE")
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        if plan is None:
            if apply:
                raise _plan_error("send the plan to apply", "plan")
            return _conversion_proposal(conn)
        prepared = _prepare_conversion(conn, plan)
        if not apply:
            return {
                "checked": True,
                "rules": len(prepared["infos"]),
                "rows_checked": prepared["rows_checked"],
            }
        return _apply_conversion(conn, prepared)


def revert_monarch_category_conversion(db_path: Path | str) -> dict:
    """Put back every rule the conversion rewrote, in one transaction.

    The categories it created stay. An existing category it changed gets its
    default account and ledger accounts back, unless it was edited since,
    when it is left as the user made it and listed in `categories_kept`.
    Refuses (`ConversionConflict`) for a rule edited or deleted since the
    conversion, naming it, and raises `ValueError` when there is nothing to
    revert.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        backup = _conversion_backup(conn)
        if not backup:
            raise ValueError("there is no Monarch category conversion to revert")
        for key in sorted(backup, key=int):
            row = conn.execute(
                "SELECT updated_at FROM transaction_rules_v2 WHERE id = ?", (int(key),),
            ).fetchone()
            if row is None or row["updated_at"] != backup[key].get("updated_at"):
                raise ConversionConflict(
                    int(key),
                    f"rule {key} changed since the conversion; put it back by hand "
                    "before reverting",
                )
        now = _iso_now()
        for key, record in backup.items():
            conn.execute(
                "UPDATE transaction_rules_v2 SET actions_json = ?, updated_at = ? "
                "WHERE id = ?",
                (json.dumps(record["actions"], ensure_ascii=False), now, int(key)),
            )
        kept = _restore_categories(conn, _conversion_category_backup(conn), now)
        conn.execute(
            "DELETE FROM schema_meta WHERE key IN (?, ?, ?)",
            (_CONVERSION_BACKUP, _CONVERSION_SENTINEL, _CONVERSION_CATEGORY_BACKUP),
        )
        logger.info(
            "monarch category conversion reverted: %d rules, %d categories kept",
            len(backup), len(kept),
        )
        return {"restored": len(backup), "categories_kept": kept}


def _restore_categories(
    conn: sqlite3.Connection, backup: dict[str, dict], now: str,
) -> list[int]:
    """Put back each category the conversion changed; the ids of those edited
    since (or deleted), which are left alone."""
    kept: list[int] = []
    for key in sorted(backup, key=int):
        record = backup[key]
        cid = int(key)
        found = conn.execute(
            "SELECT updated_at FROM money_categories WHERE id = ?", (cid,),
        ).fetchone()
        if found is None:
            continue
        if found["updated_at"] != record.get("updated_at"):
            kept.append(cid)
            continue
        if record.get("account") is not None:
            conn.execute(
                "UPDATE money_categories SET account = ?, updated_at = ? WHERE id = ?",
                (record["account"], now, cid),
            )
        for ledger, account in (record.get("ledger_accounts") or {}).items():
            if account is None:
                conn.execute(
                    "DELETE FROM category_ledger_accounts WHERE category_id = ? AND ledger = ?",
                    (cid, ledger),
                )
            else:
                conn.execute(
                    "INSERT INTO category_ledger_accounts(category_id, ledger, account) "
                    "VALUES (?, ?, ?) ON CONFLICT(category_id, ledger) "
                    "DO UPDATE SET account = excluded.account",
                    (cid, ledger, account),
                )
    return kept


# =============================================================================
# The switch to the store (`monarch_intake.switch_to_store`)
# =============================================================================
#
# `monarch_intake` decides what the switch writes, with the live fetch it
# needs; this half writes it, in one transaction, after checking again what
# could have moved since the plan was made.


# --- Monarch accounts in store mode (ISSUE-1288) ------------------------------
#
# A store row's `account` subject is Monarch's account id
# (`normalize_monarch_for_store`); the legacy sync's is the display name. Import
# accounts take over what the account map did, so in store mode the map's rules,
# all keyed on display names, could never match and are retired; a map key must
# be an id; and an account condition saved or tested with a display name is
# resolved to the id. Resolution covers `monarch-api` rules only: an any-source
# rule's account may be a file's account string, which a Monarch name could
# shadow.

_ACCOUNT_RULES_RETIRED = "monarch_account_rules_retired"
_ACCOUNT_RULES_RETIRED_AT = "monarch_account_rules_retired_at"
_ACCOUNT_RULES_RESOLVED = "monarch_account_rules_resolved"
_RESOLVED_ACCOUNT_OPS = ("exact", "iexact")


class AccountMapRetiredError(ValueError):
    """An account-map key that is not a Monarch account id, in store mode (409)."""

    def __init__(self) -> None:
        super().__init__(
            "Monarch feeds the transaction store, which knows an account by its Monarch id; "
            "set its contra account in Money → Settings → Import accounts",
        )


def _store_mode(conn: sqlite3.Connection) -> bool:
    """Whether `store` is written down. The write guards read this rather than
    `_intake_mode`, which a profile written mid-save would change under them."""
    return _kv_get(conn, "monarch_settings", "intake_mode") == "store"


def _monarch_account_ids(
    conn: sqlite3.Connection, accounts: Iterable[tuple[str, str]] = (),
) -> tuple[set[str], dict[str, set[str]]]:
    """Every Monarch account id this store knows, and the ids each name has had.

    From the import accounts (a label is the name when it was mapped), the
    stored rows' payloads and `accounts`, `(id, name)` pairs a fetch not yet
    stored returned, so the name Monarch shows now resolves as well as an
    older one. Names are keyed casefolded.
    """
    ids: set[str] = set()
    by_name: dict[str, set[str]] = {}
    pairs = list(accounts) + [
        (row["source_account"], row["label"])
        for row in conn.execute(
            "SELECT source_account, label FROM import_accounts WHERE source = ?",
            (_MAP_SOURCE,),
        )
    ]
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'money_transactions'",
    ).fetchone() is not None:
        pairs += [
            (row[0], row[1])
            for row in conn.execute(
                "SELECT DISTINCT source_account, "
                "CASE WHEN json_valid(raw_json) "
                "THEN json_extract(raw_json, '$.account.displayName') END "
                "FROM money_transactions WHERE source = ?",
                (_MAP_SOURCE,),
            )
        ]
    for account_id, name in pairs:
        if not account_id:
            continue
        ids.add(account_id)
        if isinstance(name, str) and name:
            by_name.setdefault(name.casefold(), set()).add(account_id)
    return ids, by_name


def _resolve_monarch_account(
    value: str, known: tuple[set[str], dict[str, set[str]]], field: str, *, strict: bool,
) -> str:
    """`value` as a Monarch account id, when it is a name one account has had.

    `strict` refuses a name no account has had rather than keep it, which can
    never match. All digits passes as an id the store has not seen yet.
    """
    ids, by_name = known
    if value in ids:
        return value
    found = by_name.get(value.casefold(), set())
    if len(found) > 1:
        raise category_model.with_field(ValueError(
            f"{len(found)} Monarch accounts have been named {value!r}; name one by its id: "
            + ", ".join(sorted(found)),
        ), field)
    if found:
        return next(iter(found))
    if strict and not value.isdigit():
        raise category_model.with_field(ValueError(
            f"no Monarch account has been named {value!r}; name the account by its "
            "Monarch id, as the transaction store does",
        ), field)
    return value


def _account_conditions_as_ids(
    conn: sqlite3.Connection, conditions: list, *, strict: bool, field: str | None = None,
    accounts: Iterable[tuple[str, str]] = (),
) -> list:
    """`conditions` with each `exact`/`iexact` account display name as its id.

    `field` names the value in an error; by default the condition's own path.
    """
    known = None
    out = []
    for index, condition in enumerate(conditions):
        value = condition.get("value") if isinstance(condition, dict) else None
        if (
            isinstance(value, str) and condition.get("field") == "account"
            and condition.get("op") in _RESOLVED_ACCOUNT_OPS
        ):
            if known is None:
                known = _monarch_account_ids(conn, accounts)
            resolved = _resolve_monarch_account(
                value, known, field or f"conditions[{index}].value", strict=strict,
            )
            if resolved != value:
                condition = {**condition, "op": "exact", "value": resolved}
        out.append(condition)
    return out


def _resolve_account_conditions(
    conn: sqlite3.Connection, source: str, conditions: list,
    *, strict: bool = False, field: str | None = None,
) -> list:
    """`_account_conditions_as_ids` for a `monarch-api` rule in store mode."""
    if source != _MAP_SOURCE or not _store_mode(conn):
        return conditions
    return _account_conditions_as_ids(conn, conditions, strict=strict, field=field)


def resolve_rule_account(db_path: Path | str, source: str, value: str) -> str:
    """The `account` subject a run of `source` would see for `value`.

    In store mode a `monarch-api` row carries the account id, so a display name
    is resolved to it; otherwise `value` unchanged. Raises `ValueError` with
    field `account` for a name more than one account has had.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conditions = _resolve_account_conditions(
            conn, source, [{"field": "account", "op": "exact", "value": value}],
            field="account",
        )
    return conditions[0]["value"]


def resolve_rule_conditions(db_path: Path | str, source: str, conditions: list) -> list:
    """`_resolve_account_conditions` for a caller holding no connection."""
    init_db(db_path)
    with _connect(db_path) as conn:
        return _resolve_account_conditions(conn, source, conditions)


def _refuse_name_keyed_account_map(conn: sqlite3.Connection, keys) -> None:
    """Refuse a new account-map key that is not an id. A key the map already
    has passes, so the map read back and saved unchanged is not refused: an
    any-source rule's key may be a file's account string."""
    keys = list(keys)
    if not keys or not _store_mode(conn):
        return
    ids, _ = _monarch_account_ids(conn)
    present = {
        view["match_value"] for view in _v2_map_rules(conn)
        if (view["field"], view["action"]) == _MAP_VIEWS["account"]
    }
    if any(key not in ids and key not in present for key in keys):
        raise AccountMapRetiredError()


def _name_keyed_account_rules(
    conn: sqlite3.Connection, accounts: Iterable[tuple[str, str]] = (),
) -> list[dict]:
    """The account-map rules no store row can match: keyed on anything but an id."""
    ids, _ = _monarch_account_ids(conn, accounts)
    return [
        view for view in _v2_map_rules(conn)
        if view["source"] == _MAP_SOURCE
        and (view["field"], view["action"]) == _MAP_VIEWS["account"]
        and view["match_value"] not in ids
    ]


def _account_rules_to_resolve(
    conn: sqlite3.Connection, accounts: Iterable[tuple[str, str]] = (),
) -> list[tuple[dict, list]]:
    """Each stored `monarch-api` rule naming an account by display name that
    resolves, with its conditions as ids, leaving out what the switch retires.

    A rule that books a contra account is left as it is: resolved, it would
    start to beat the import account's contra for that account's rows.
    """
    retired = {view["id"] for view in _name_keyed_account_rules(conn, accounts)}
    out = []
    for row in conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE source = ? ORDER BY id", (_MAP_SOURCE,),
    ).fetchall():
        rule = _rule_v2_dict(row)
        if rule["id"] in retired or any(
            isinstance(a, dict) and a.get("type") == "book" and a.get("slot") == "contra"
            for a in rule["actions"]
        ):
            continue
        conditions = _account_conditions_as_ids(
            conn, rule["conditions"], strict=False, accounts=accounts,
        )
        if conditions != rule["conditions"]:
            out.append((rule, conditions))
    return out


def store_account_rule_changes(db_path: Path | str) -> dict:
    """What the switch does to account rules, for its dry run: `retire` and
    `resolve`, each a list of `{id, name}`."""
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            return {"retire": [], "resolve": []}
        retired = sorted({view["id"] for view in _name_keyed_account_rules(conn)})
        return {
            "retire": [
                {"id": rule["id"], "name": rule["name"]}
                for rule_id in retired
                if (rule := _fetch_rule_v2(conn, rule_id)) is not None
            ],
            "resolve": [
                {"id": rule["id"], "name": rule["name"]}
                for rule, _ in _account_rules_to_resolve(conn)
            ],
        }


def _append_meta_list(conn: sqlite3.Connection, key: str, items: list) -> None:
    stored = json.loads(_meta_value(conn, key) or "[]")
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (key, json.dumps(stored + items, ensure_ascii=False)),
    )


def _settle_store_account_rules(
    conn: sqlite3.Connection, accounts: Iterable[tuple[str, str]] = (),
) -> dict:
    """Retire the account-map rules store mode cannot match, and put every
    other `monarch-api` rule's account display names as ids. Runs once.

    `accounts` are `(id, name)` pairs a fetch returned that nothing stores
    yet, for the first store sync, which settles before its rows land.
    Each rule is kept whole in `schema_meta` as it was, so one can be put back
    by hand. Once only, because the known ids move: an id-keyed rule live
    today would look name-keyed to a later pass after its import account went.
    """
    accounts = list(accounts)
    dead = sorted({view["id"] for view in _name_keyed_account_rules(conn, accounts)})
    if dead:
        _append_meta_list(conn, _ACCOUNT_RULES_RETIRED, [
            rule for rule_id in dead if (rule := _fetch_rule_v2(conn, rule_id))
        ])
        conn.executemany(
            "DELETE FROM transaction_rules_v2 WHERE id = ?", [(rule_id,) for rule_id in dead],
        )
    resolve = _account_rules_to_resolve(conn, accounts)
    if resolve:
        _append_meta_list(conn, _ACCOUNT_RULES_RESOLVED, [rule for rule, _ in resolve])
        now = _iso_now()
        for rule, conditions in resolve:
            conn.execute(
                "UPDATE transaction_rules_v2 SET conditions_json = ?, conditions_key = ?, "
                "updated_at = ? WHERE id = ?",
                (json.dumps(conditions, ensure_ascii=False),
                 rule_engine.conditions_key(conditions), now, rule["id"]),
            )
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
        (_ACCOUNT_RULES_RETIRED_AT, _iso_now()),
    )
    logger.info(
        "money_monarch_account_rules_settled retired=%d resolved=%d", len(dead), len(resolve),
    )
    return {"retired": dead, "resolved": [rule["id"] for rule, _ in resolve]}


def _account_rules_settled(conn: sqlite3.Connection) -> bool:
    return (
        not _rules_v2_migrated(conn) or not _store_mode(conn)
        or _has_meta(conn, _ACCOUNT_RULES_RETIRED_AT)
    )


def _settle_store_account_rules_once(conn: sqlite3.Connection) -> int:
    """`init_db`'s half, for a database switched before the switch did it."""
    if _account_rules_settled(conn):
        return 0
    return _run_guarded(
        conn, "monarch_account_rules_settle",
        lambda: len(_settle_store_account_rules(conn)["retired"]),
        "settling the Monarch account rules failed; name-keyed ones stay and match nothing",
    )


class SwitchRefused(ValueError):
    """The switch refused, with every precondition that failed (409).

    `problems` are `{"precondition", "message", ...}`. Nothing was written.
    """

    def __init__(self, problems: list[dict]):
        self.problems = problems
        super().__init__("; ".join(p["message"] for p in problems) or "the switch was refused")


def _conversion_state(conn: sqlite3.Connection) -> dict:
    return {
        "applied": _conversion_applied(conn),
        "convertible": len(_conversion_proposal(conn)["entries"]),
    }


def monarch_conversion_state(db_path: Path | str) -> dict:
    """`{"applied", "convertible"}`: whether the category conversion ran, and
    how many proposal entries a conversion would make now."""
    from istota.money import db as money_db

    init_db(db_path)
    money_db.init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            return {"applied": False, "convertible": 0}
        return _conversion_state(conn)


def _ledgerless_actions(actions: list) -> list[dict]:
    return [
        action for action in actions
        if isinstance(action, dict) and action.get("type") in ("skip", "book")
        and not action.get("ledger")
    ]


def _ledgerless_rows(conn: sqlite3.Connection) -> list[dict]:
    """Left out: the account-map rules the switch retires rather than scopes."""
    retired = {view["id"] for view in _name_keyed_account_rules(conn)}
    out = []
    for row in conn.execute(
        "SELECT * FROM transaction_rules_v2 WHERE enabled = 1 ORDER BY priority, id",
    ).fetchall():
        if row["id"] in retired:
            continue
        rule = _rule_v2_dict(row)
        found = _ledgerless_actions(rule["actions"])
        if found:
            out.append({
                "id": rule["id"], "name": rule["name"], "source": rule["source"],
                "updated_at": rule["updated_at"], "actions": found,
            })
    return out


def ledgerless_rules(db_path: Path | str) -> list[dict]:
    """Every enabled rule with a `skip` or `book` naming no ledger.

    Before the switch such a rule acted in whichever ledger a run booked;
    after it, the household ledger takes every row, so the rule would take
    rows out of household or book a business-chart account there.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        if not _rules_v2_migrated(conn):
            return []
        return _ledgerless_rows(conn)


def rescoped_actions(actions: list[dict], ledger: str) -> list[dict]:
    """`actions` with each ledgerless `skip` and `book` scoped to `ledger`.

    A ledgerless action the rule already carries for that ledger (the same
    `skip`, or a `book` on the same slot) is dropped: the scoped one wins.
    """
    key = ledger.lower()
    scoped = {
        (action.get("type"), action.get("slot", ""))
        for action in actions
        if action.get("type") in ("skip", "book") and action.get("ledger") == key
    }
    out = []
    for action in actions:
        if _ledgerless_actions([action]):
            if (action["type"], action.get("slot", "")) in scoped:
                continue
            out.append({**action, "ledger": key})
        else:
            out.append(action)
    return out


def monarch_switch_routes(
    stored: list[dict], *, household: str, adopts: dict[str, str],
    default_contras: dict[str, str], cutover: str,
) -> list[dict]:
    """The routes after the switch, each with `books_from`, `adopts_profile`
    and `changes`.

    `household` takes everything. Each ledger in `adopts` (ledger to Monarch
    profile) takes a tag of its own from `cutover` and adopts that profile's
    legacy bookings; a ledger that is both takes everything from the cutover.
    A tagged route already there keeps its tag, contra and hold. A ledger
    without one gets `default_contras[ledger]` and a tag from
    `_switch_default_tags`. Every other stored route stays. `changes` lists
    each field of a stored routing route the switch changes
    (`_route_changes`). `stored` is `list_ledger_routes`; two routes left on
    one tag (only kept routes can be) are `switch_tag_collisions`.
    """
    by_ledger = {route["ledger"]: route for route in stored}
    order = list(dict.fromkeys([*by_ledger, household, *adopts]))
    kept = {
        ledger: by_ledger[ledger] for ledger in adopts
        if ledger != household and ledger in by_ledger
        and by_ledger[ledger]["takes"] == "tagged"
    }
    used = {route["tag"] for route in kept.values()}
    used.update(
        route["tag"] for route in stored
        if route["takes"] == "tagged" and route["ledger"] not in adopts
        and route["ledger"] != household and not route.get("archived_at")
    )
    defaults = _switch_default_tags(
        [ledger for ledger in adopts if ledger != household and ledger not in kept], used,
    )
    out = []
    for ledger in order:
        current = by_ledger.get(ledger)
        if ledger == household:
            route = {
                "ledger": ledger, "takes": "all", "tag": "",
                "default_contra": current["default_contra"] if current else "",
                "hold_model_routing": current["hold_model_routing"] if current else True,
            }
        elif ledger in kept:
            route = {key: kept[ledger][key] for key in LEDGER_ROUTE_FIELDS
                     if key != "books_from"}
        elif ledger in adopts:
            route = {
                "ledger": ledger, "takes": "tagged", "tag": defaults[ledger],
                "default_contra": default_contras[ledger], "hold_model_routing": True,
            }
        else:
            route = {key: current[key] for key in LEDGER_ROUTE_FIELDS if key != "books_from"}
        if ledger in adopts:
            route["books_from"] = cutover
            route["adopts_profile"] = adopts[ledger]
        else:
            route["books_from"] = current["books_from"] if current else None
            route["adopts_profile"] = current["adopts_profile"] if current else ""
        route["changes"] = _route_changes(current, route)
        out.append(route)
    return out


def _switch_default_tags(ledgers: list[str], used: set[str]) -> dict[str, str]:
    """A tag no route takes for each ledger, in order.

    Each ledger's own tag is its name made a valid tag; the first ledger takes
    the business tag instead, unless a route or another ledger's own tag
    already has it. A taken name gets a number.
    """
    own = {ledger: _ledger_tag(ledger) for ledger in ledgers}
    taken = set(used)
    out: dict[str, str] = {}
    if ledgers and BUSINESS_TAG not in taken and BUSINESS_TAG not in own.values():
        out[ledgers[0]] = BUSINESS_TAG
        taken.add(BUSINESS_TAG)
    for ledger in ledgers:
        if ledger in out:
            continue
        tag = own[ledger]
        number = 2
        while tag in taken:
            tag = f"{own[ledger][:60]}-{number}"
            number += 1
        out[ledger] = tag
        taken.add(tag)
    return out


def _ledger_tag(ledger: str) -> str:
    """`ledger` as a tag name: a ledger named by its file's stem may hold
    characters `TAG_NAME_RE` refuses."""
    tag = re.sub(r"[^a-z0-9\-_/.]+", "-", ledger.lower())
    tag = re.sub(r"^[^a-z0-9]+", "", tag)[:60].rstrip("-")
    return tag or "ledger"


def _route_changes(current: dict | None, route: dict) -> list[dict]:
    """What the switch changes in a route the user set: `{field, before, after}`.

    A ledger with no row, or a `none` row (settings only), routed nothing, so
    the switch changes nothing the user chose there.
    """
    if current is None or current["takes"] not in ROUTING_TAKES:
        return []
    return [
        {"field": field, "before": current[field], "after": route[field]}
        for field in ("takes", "tag", "default_contra", "hold_model_routing")
        if current[field] != route[field]
    ]


def switch_tag_collisions(
    routes: list[dict], adopts: dict[str, str], archived: set[str] = frozenset(),
) -> list[tuple[str, list[str]]]:
    """Each tag that an adopted ledger and another routing ledger both take.

    Every row the adopted profile includes would book into both. An archived
    ledger's route routes nothing, so it collides with nothing.
    """
    by_tag: dict[str, list[str]] = {}
    for route in routes:
        if route["takes"] == "tagged" and route["ledger"] not in archived:
            by_tag.setdefault(route["tag"], []).append(route["ledger"])
    return [
        (tag, ledgers) for tag, ledgers in by_tag.items()
        if len(ledgers) > 1 and any(ledger in adopts for ledger in ledgers)
    ]


def _switch_include_rule(conn: sqlite3.Connection, tag: str, adds: list[str]) -> int:
    return _add_tags_rule(
        conn, source="monarch-api",
        conditions=[{"field": "tag", "op": "iexact", "value": tag}], tags=adds,
        name=f"Monarch tag {tag}", origin="migrated", field="include_tags",
        what=f"the Monarch tag {tag}",
    )


# Set with `intake_mode = 'store'` and cleared once every stored row has been
# booked again under the new routes with no ledger refusing; while it is set,
# the store sync does that first (`monarch_intake._finish_switch`).
SWITCH_RESYNC_PENDING = "monarch_switch_resync_pending"


def apply_monarch_switch(
    db_path: Path | str,
    *,
    routes: list[dict],
    adopts: dict[str, str],
    known_ledgers,
    include_rules: list[dict],
    rescope: list[dict],
    rescope_ledger: str | None,
) -> dict:
    """Write the switch in one `BEGIN IMMEDIATE` transaction, or nothing.

    `routes` is `monarch_switch_routes`; `adopts` the ledgers whose
    `books_from` and `adopts_profile` it sets. Then one rule per Monarch
    include tag (`include_rules`, each `{tag, adds}`) adding its ledgers'
    route tags, the ledgerless rules in `rescope` (`{id,
    updated_at}` from `ledgerless_rules`) scoped to `rescope_ledger`,
    `intake_mode = 'store'`, and `SWITCH_RESYNC_PENDING` for the booking
    pass the caller runs next. Raises `SwitchRefused` when the user is already
    switched, the conversion is pending again, or the ledgerless rules are
    not the ones the plan saw.
    """
    init_db(db_path)
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not _rules_v2_migrated(conn):
            raise RulesNotMigratedError()
        if _intake_mode(conn) == "store":
            raise SwitchRefused([{
                "precondition": "intake_mode",
                "message": "Monarch already feeds the transaction store",
            }])
        problems = []
        state = _conversion_state(conn)
        if not state["applied"] and state["convertible"]:
            problems.append({
                "precondition": "conversion",
                "message": "convert the Monarch category rules first",
            })
        current = {rule["id"]: rule["updated_at"] for rule in _ledgerless_rows(conn)}
        planned = {int(rule["id"]): rule["updated_at"] for rule in rescope}
        if current != planned:
            problems.append({
                "precondition": "ledgerless_rules",
                "message": "the rules with no ledger changed since the plan; run the dry run again",
            })
        elif current and rescope_ledger is None:
            problems.append({
                "precondition": "ledgerless_rules",
                "message": "scope the rules with no ledger to a ledger first",
            })
        if problems:
            raise SwitchRefused(problems)

        _ensure_tag_rows(conn, sorted({
            route["tag"] for route in routes
            if route["ledger"] in adopts and route["takes"] == "tagged"
        }))
        written = _replace_routes(conn, [
            {key: route[key] for key in LEDGER_ROUTE_FIELDS
             if key != "books_from" or route["ledger"] in adopts}
            for route in routes
        ], known_ledgers)
        for ledger, profile in adopts.items():
            books_from = next(r["books_from"] for r in routes if r["ledger"] == ledger)
            _set_ledger_cutover(conn, ledger, books_from=books_from, adopts_profile=profile)
        include_ids = [
            _switch_include_rule(conn, rule["tag"], rule["adds"]) for rule in include_rules
        ]
        rescoped = []
        for rule_id in sorted(planned):
            row = conn.execute(
                "SELECT * FROM transaction_rules_v2 WHERE id = ?", (rule_id,),
            ).fetchone()
            _rewrite_rule_actions(
                conn, row, rescoped_actions(_json_list(row["actions_json"]), rescope_ledger),
            )
            rescoped.append(rule_id)
        _kv_set(conn, "monarch_settings", "intake_mode", "store")
        settled = _settle_store_account_rules(conn)
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
            (SWITCH_RESYNC_PENDING, _iso_now()),
        )
        logger.info(
            "money_monarch_switched routes=%d include_rules=%d rescoped=%d",
            len(written), len(include_ids), len(rescoped),
        )
        return {
            "routes": written, "include_rules": include_ids, "rescoped": rescoped,
            "retired": settled["retired"], "resolved": settled["resolved"],
        }
