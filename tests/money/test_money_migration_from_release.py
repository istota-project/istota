"""A money.db from the last release, opened by this tree's init.

The old database is `fixtures/money_db_v0.57.0.sql`, dumped from a file that
release's own `config_store.init_db` and `db.init_db` created, so the columns
the rows below are inserted into are the ones an existing install has. The
currencies work added columns to six tables, the `idx_invoices_series` index
and the `money_fx_rates` table; this holds what an upgrade does to rows that
predate all of them.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from istota.money import config_store as cs
from istota.money import db as money_db
from istota.money.core import intake
from istota.money.core.importers.base import NormalizedTransaction
from istota.money.core.invoicing import invoice_currency
from istota.money.work import get_invoice

FIXTURE = Path(__file__).parent / "fixtures" / "money_db_v0.57.0.sql"

# intake.fingerprint of the transaction below, computed by v0.57.0's code.
RELEASE_FINGERPRINT = "db81211bb1c7472f66f80723e5d7225e5dcb05b362bc995592ee00a2c2e31fff"
TXN_SOURCE = "standard-csv"
TXN_ACCOUNT = "Example Checking 0000"
TXN_DATE = "2026-03-14"
TXN_AMOUNT = "-42.17"
TXN_DESCRIPTION = "CORNER BAKERY  #12"

# Each column the upgrade adds: (declared type, NOT NULL, default as PRAGMA shows it).
NEW_COLUMNS = {
    "money_transactions": {
        "currency": ("TEXT", 1, "'USD'"),
        "splits_json": ("TEXT", 1, "'[]'"),
    },
    "money_bookings": {
        "postings_json": ("TEXT", 0, None),
    },
    "invoices": {
        "currency": ("TEXT", 1, "''"),
        "tax_json": ("TEXT", 1, "'{}'"),
        "series_key": ("TEXT", 1, "''"),
        "series_seq": ("INTEGER", 0, None),
    },
    "invoicing_companies": {
        name: ("TEXT", 1, "''")
        for name in (
            "jurisdiction", "tax_id", "vat_id", "vat_status", "exemption_basis",
            "number_pattern", "bank_iban", "bank_swift", "business_start",
        )
    },
    "invoicing_clients": {
        "country": ("TEXT", 1, "''"),
        "tax_id": ("TEXT", 1, "''"),
        "vat_id": ("TEXT", 1, "''"),
        "is_business": ("INTEGER", 1, "1"),
        "currency": ("TEXT", 1, "''"),
        "vat_treatment": ("TEXT", 1, "''"),
        "invoice_language": ("TEXT", 1, "'en'"),
    },
    "invoicing_services": {
        name: ("TEXT", 1, "''") for name in ("vat_rate", "unit", "pkwiu", "ryczalt_rate")
    },
    "import_accounts": {
        "currency": ("TEXT", 1, "''"),
    },
    "invoice_schedule_state": {
        "last_empty_on": ("TEXT", 0, None),
    },
}

# What an existing row reads in each new column after the upgrade.
STORED_DEFAULTS = {
    "money_transactions": {"currency": "USD", "splits_json": "[]"},
    "money_bookings": {"postings_json": None},
    "invoices": {"currency": "", "tax_json": "{}", "series_key": "", "series_seq": None},
    "invoicing_companies": {name: "" for name in NEW_COLUMNS["invoicing_companies"]},
    "invoicing_clients": {
        "country": "", "tax_id": "", "vat_id": "", "is_business": 1, "currency": "",
        "vat_treatment": "", "invoice_language": "en",
    },
    "invoicing_services": {name: "" for name in NEW_COLUMNS["invoicing_services"]},
    "import_accounts": {"currency": ""},
    "invoice_schedule_state": {"last_empty_on": None},
}

SEEDED_TABLES = (
    "kv_store", "money_import_batches", "money_transactions", "money_bookings", "work_entries",
    "invoices", "invoice_lines", "invoicing_settings", "invoicing_companies",
    "invoicing_clients", "invoicing_services", "import_accounts", "import_account_ledgers",
    "invoice_schedule_state",
)

_NOW = "2026-04-01T09:00:00+00:00"


def _seed(conn: sqlite3.Connection) -> None:
    """Rows a user of v0.57.0 has, written into that release's columns only.

    Each is as that release's own init leaves it: a file row's `src_payee`
    already backfilled, and the work log already imported (`work_store`).
    """
    conn.execute(
        "INSERT INTO kv_store (key, value, updated_at) VALUES ('work_store', ?, ?)",
        (f'{{"migrated_at": "{_NOW}", "source_hashes": {{}}}}', _NOW),
    )
    conn.execute(
        "INSERT INTO invoicing_settings (key, value) VALUES ('currency', '\"CHF\"'),"
        " ('next_invoice_number', '44')"
    )
    conn.execute(
        "INSERT INTO invoicing_companies (key, name, address, email, payment_instructions,"
        " ar_account, bank_account, currency, payment_detection_enabled,"
        " payment_detection_ledger, payment_detection_income_account) VALUES"
        " ('studio', 'Example Studio', '1 Sample Street', 'billing@example.com',"
        " 'Pay to the account below', 'Assets:Receivable:Studio', 'Assets:Bank:Studio',"
        " 'EUR', 1, 'business', 'Income:Studio'),"
        " ('plain', 'Plain Example', '', '', '', NULL, NULL, NULL, 0, '', '')"
    )
    conn.execute(
        "INSERT INTO invoicing_clients (key, name, address, email, terms, ar_account, entity,"
        " schedule, schedule_day, reminder_days, days_until_overdue, ledger_posting,"
        " bundles_json, separate_json) VALUES"
        " ('client-a', 'Sample Client A', '2 Test Road', 'ap@example.org', '30', NULL,"
        " 'studio', 'monthly', 5, 3, 30, 1, '[]', '[]'),"
        " ('client-b', 'Sample Client B', '', '', NULL, NULL, 'plain', 'on-demand', 1, 3,"
        " 0, 0, '[]', '[]')"
    )
    conn.execute(
        "INSERT INTO invoicing_services (key, display_name, rate, type, income_account) VALUES"
        " ('design', 'Design work', 120.0, 'hours', 'Income:Design'),"
        " ('retainer', 'Monthly retainer', 900.0, 'flat', NULL)"
    )
    conn.execute(
        "INSERT INTO import_accounts (id, source, source_account, label, starts_on,"
        " monarch_account, enabled, ends_on) VALUES"
        f" (1, '{TXN_SOURCE}', '{TXN_ACCOUNT}', 'Checking', '2026-01-01', '', 1, NULL),"
        " (2, 'fidelity-fullview-csv', 'Example Card 1111', 'Card', NULL, 'Card', 0,"
        " '2026-06-01')"
    )
    conn.execute(
        "INSERT INTO import_account_ledgers (import_account_id, ledger, account) VALUES"
        " (1, 'household', 'Assets:Bank:Checking'), (2, 'household', 'Liabilities:Card')"
    )
    conn.execute(
        "INSERT INTO money_import_batches (id, source, filename, sha256, state, counts_json,"
        " created_at, committed_at, kind) VALUES"
        f" (1, '{TXN_SOURCE}', 'march.csv', 'abc123', 'committed', '{{\"rows\": 2}}',"
        f" '{_NOW}', '{_NOW}', 'file')"
    )
    conn.execute(
        "INSERT INTO money_transactions (id, batch_id, source, source_account, txn_date,"
        " amount, description, fingerprint, occurrence, payee, notes, tags_json,"
        " class_method, created_at, updated_at, src_payee) VALUES"
        f" (1, 1, '{TXN_SOURCE}', '{TXN_ACCOUNT}', '{TXN_DATE}', '{TXN_AMOUNT}',"
        f" '{TXN_DESCRIPTION}', '{RELEASE_FINGERPRINT}', 1, 'Corner Bakery', 'lunch',"
        f" '[\"food\"]', 'rule', '{_NOW}', '{_NOW}', 'Corner Bakery'),"
        f" (2, 1, '{TXN_SOURCE}', '{TXN_ACCOUNT}', '2026-03-15', '1500.00', 'PAYROLL',"
        f" 'f2', 1, NULL, NULL, '[]', 'none', '{_NOW}', '{_NOW}', 'PAYROLL')"
    )
    conn.execute(
        "INSERT INTO money_bookings (transaction_id, ledger, entry_id, posting_account,"
        " contra_account, state, booked_at, updated_at, reason) VALUES"
        " (1, 'household', 'e-1', 'Expenses:Food', 'Assets:Bank:Checking', 'booked',"
        f" '{_NOW}', '{_NOW}', ''),"
        f" (2, 'household', NULL, NULL, NULL, 'held', NULL, '{_NOW}', 'model_tag')"
    )
    conn.execute(
        "INSERT INTO work_entries (uid, date, client, service, qty, amount, discount,"
        " description, entity, separate, extra, created_at, updated_at) VALUES"
        f" ('w1', '2026-02-03', 'client-a', 'design', 4.0, NULL, 0, 'Logo', 'studio', 0,"
        f" '{{}}', '{_NOW}', '{_NOW}'),"
        f" ('w2', '2026-02-10', 'client-a', 'design', 2.5, NULL, 0, 'Icons', 'studio', 0,"
        f" '{{}}', '{_NOW}', '{_NOW}'),"
        f" ('w3', '2026-03-02', 'client-b', 'retainer', NULL, 900.0, 0, '', 'plain', 0,"
        f" '{{}}', '{_NOW}', '{_NOW}')"
    )
    conn.execute(
        "INSERT INTO invoices (number, client, entity, issue_date, total, status, paid_date,"
        " voided_at, was_paid, void_reason, replaced_by, pdf_path, manual, created_at,"
        " income_lines) VALUES"
        " ('INV-000041', 'client-a', 'studio', '2026-02-28', 780.0, 'voided', NULL,"
        f" '{_NOW}', 0, 'wrong rate', '[\"INV-000042\"]', 'out/INV-000041.pdf', 0, '{_NOW}',"
        " '{\"Income:Design\": 780.0}'),"
        " ('INV-000042', 'client-a', 'studio', '2026-03-01', 780.0, 'paid', '2026-03-20',"
        f" NULL, 0, '', '[]', 'out/INV-000042.pdf', 0, '{_NOW}',"
        " '{\"Income:Design\": 780.0}'),"
        " ('INV-000043', 'client-b', 'plain', '2026-03-31', 900.0, 'open', NULL, NULL, 0,"
        f" '', '[]', '', 0, '{_NOW}', '{{}}')"
    )
    conn.execute(
        "INSERT INTO invoice_lines (invoice_number, entry_uid, active, line) VALUES"
        " ('INV-000041', 'w1', 0, NULL), ('INV-000041', 'w2', 0, NULL),"
        " ('INV-000042', 'w1', 1, '{\"amount\": 480.0}'),"
        " ('INV-000042', 'w2', 1, '{\"amount\": 300.0}'),"
        " ('INV-000043', 'w3', 1, NULL)"
    )
    conn.execute(
        "INSERT INTO invoice_schedule_state (client_key, last_reminder_at, last_generation_at)"
        " VALUES ('client-a', '2026-03-02 08:00:00', '2026-03-05 08:00:00')"
    )


def _init(db_path: Path) -> None:
    """What `_migrate.ensure_initialised` runs, in its order, with the memo cleared."""
    cs._INITIALISED.pop(os.path.abspath(db_path), None)
    cs.init_db(db_path)
    money_db.init_db(db_path)


def _columns(conn: sqlite3.Connection, table: str) -> dict[str, tuple]:
    return {row[1]: (row[2], row[3], row[4]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _rows(conn: sqlite3.Connection, table: str, columns: list[str]) -> list[tuple]:
    names = ", ".join(columns)
    return conn.execute(f"SELECT {names} FROM {table} ORDER BY rowid").fetchall()


def _dump(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


@pytest.fixture
def release_db(tmp_path):
    """The data dir and money.db of a v0.57.0 install, with the old columns' rows."""
    db_path = tmp_path / "data" / "money.db"
    db_path.parent.mkdir()
    conn = sqlite3.connect(db_path)
    conn.executescript(FIXTURE.read_text())
    _seed(conn)
    conn.commit()
    old_columns = {table: list(_columns(conn, table)) for table in SEEDED_TABLES}
    before = {table: _rows(conn, table, old_columns[table]) for table in SEEDED_TABLES}
    conn.close()
    return tmp_path, db_path, old_columns, before


def test_the_fixture_is_the_old_schema(release_db):
    _, db_path, old_columns, _ = release_db
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    assert "money_fx_rates" not in tables
    assert "idx_invoices_series" not in indexes
    for table, added in NEW_COLUMNS.items():
        assert not set(added) & set(old_columns[table]), table


def test_every_new_column_exists_with_its_default(release_db):
    _, db_path, _, _ = release_db
    _init(db_path)
    conn = sqlite3.connect(db_path)
    for table, added in NEW_COLUMNS.items():
        have = _columns(conn, table)
        for name, declared in added.items():
            assert have.get(name) == declared, f"{table}.{name}: {have.get(name)}"
    for table, defaults in STORED_DEFAULTS.items():
        names = list(defaults)
        for row in _rows(conn, table, names):
            assert dict(zip(names, row)) == defaults, table
    conn.close()


def test_existing_rows_keep_their_values(release_db):
    _, db_path, old_columns, before = release_db
    _init(db_path)
    conn = sqlite3.connect(db_path)
    for table in SEEDED_TABLES:
        assert _rows(conn, table, old_columns[table]) == before[table], table
    conn.close()


def test_a_stored_usd_fingerprint_is_unchanged(release_db):
    _, db_path, _, _ = release_db
    _init(db_path)
    conn = sqlite3.connect(db_path)
    stored, currency = conn.execute(
        "SELECT fingerprint, currency FROM money_transactions WHERE id = 1"
    ).fetchone()
    conn.close()
    assert (stored, currency) == (RELEASE_FINGERPRINT, "USD")
    txn = NormalizedTransaction(
        date=date.fromisoformat(TXN_DATE), amount=float(TXN_AMOUNT), payee="Corner Bakery",
        description=TXN_DESCRIPTION, account_name=TXN_ACCOUNT, currency=currency,
    )
    assert intake.fingerprint(txn, TXN_SOURCE) == RELEASE_FINGERPRINT


def test_legacy_invoices_resolve_their_currency_from_the_entity(release_db):
    data_dir, db_path, _, _ = release_db
    _init(db_path)
    config = cs.load_invoicing(db_path)

    voided = get_invoice(data_dir, "INV-000041")
    paid = get_invoice(data_dir, "INV-000042")
    open_ = get_invoice(data_dir, "INV-000043")
    for record in (voided, paid, open_):
        assert record.currency == ""
        assert record.tax == {}
        assert (record.series_key, record.series_seq) == ("", None)

    assert voided.status == "voided" and voided.void_reason == "wrong rate"
    assert voided.replaced_by == ["INV-000042"]
    assert paid.income_lines == {"Income:Design": 780.0}

    studio = config.companies["studio"]
    plain = config.companies["plain"]
    assert invoice_currency(voided.currency, studio, config) == "EUR"
    assert invoice_currency(paid.currency, studio, config) == "EUR"
    # No entity currency: the invoicing default stored in the settings.
    assert invoice_currency(open_.currency, plain, config) == "CHF"


def test_the_series_index_exists_and_holds(release_db):
    _, db_path, _, _ = release_db
    _init(db_path)
    conn = sqlite3.connect(db_path)
    indexes = {row[1]: row for row in conn.execute("PRAGMA index_list(invoices)")}
    assert "idx_invoices_series" in indexes
    _, _, unique, _, partial = indexes["idx_invoices_series"]
    assert (unique, partial) == (1, 1)
    cols = [row[2] for row in conn.execute("PRAGMA index_info(idx_invoices_series)")]
    assert cols == ["series_key", "series_seq"]

    insert = (
        "INSERT INTO invoices (number, client, entity, issue_date, total, status,"
        " created_at, series_key, series_seq) VALUES (?, 'client-a', 'studio',"
        " '2026-04-01', 1.0, 'open', ?, ?, ?)"
    )
    conn.execute(insert, ("FV/1/2026", _NOW, "studio:2026", 1))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("FV/1/2026b", _NOW, "studio:2026", 1))
    conn.rollback()
    conn.close()


def test_the_fx_rates_table_is_created(release_db):
    _, db_path, _, _ = release_db
    _init(db_path)
    conn = sqlite3.connect(db_path)
    assert list(_columns(conn, "money_fx_rates")) == [
        "source", "base", "quote", "rate_date", "rate", "ref", "fetched_at",
    ]
    assert list(_columns(conn, "money_fx_coverage")) == [
        "source", "base", "quote", "synced_from", "synced_to",
    ]
    conn.close()


def test_a_second_init_changes_nothing(release_db):
    _, db_path, _, _ = release_db
    _init(db_path)
    first = _dump(db_path)
    _init(db_path)
    assert _dump(db_path) == first
