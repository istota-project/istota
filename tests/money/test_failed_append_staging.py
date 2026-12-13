"""A failed ledger append leaves no staging file behind (ISSUE-1030).

Dedup reads `imports/*.beancount` as part of the ledger, so a staging file
written before an append that then failed made every retry report the rows as
already booked, and nothing ever booked them.
"""

from __future__ import annotations

import sqlite3

import pytest

from istota.money.core.models import (
    MonarchConfig,
    MonarchCredentials,
    MonarchSyncSettings,
    MonarchTagFilters,
)
from istota.money.core import importers, transactions
from istota.money.core.edit import LedgerLocked
from istota.money.core.transactions import append_to_ledger, import_csv, sync_monarch
from istota.money.db import init_db as money_init_db

CSV = (
    "Date,Merchant,Category,Account,Original Statement,Notes,Amount,Tags,Owner\n"
    "2026-01-15,Corner Cafe,Meals,Checking,CORNER CAFE,,-12.50,,Alice\n"
)


def _ledger(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Bank:Checking\n")
    return ledger


def _locked_once(monkeypatch, module):
    real = module.append_to_ledger
    calls = []

    def append(ledger_path, entries, **kwargs):
        calls.append(entries)
        if len(calls) == 1:
            raise LedgerLocked("held by another writer")
        return real(ledger_path, entries, **kwargs)

    monkeypatch.setattr(module, "append_to_ledger", append)


def _staging_files(ledger):
    imports = ledger.parent / "imports"
    return sorted(p.name for p in imports.rglob("*.beancount")) if imports.is_dir() else []


class TestACsvImport:
    def test_a_failed_append_leaves_no_staging_file_and_the_retry_books(self, tmp_path, monkeypatch):
        ledger = _ledger(tmp_path)
        csv_file = tmp_path / "export.csv"
        csv_file.write_text(CSV)
        _locked_once(monkeypatch, importers)

        with pytest.raises(LedgerLocked):
            import_csv(ledger, csv_file, "Assets:Bank:Checking")
        assert _staging_files(ledger) == []

        result = import_csv(ledger, csv_file, "Assets:Bank:Checking")

        assert result["transaction_count"] == 1
        assert "Corner Cafe" in ledger.read_text()
        assert len(_staging_files(ledger)) == 1

    def test_a_successful_import_still_keeps_its_staging_file(self, tmp_path):
        ledger = _ledger(tmp_path)
        csv_file = tmp_path / "export.csv"
        csv_file.write_text(CSV)

        result = import_csv(ledger, csv_file, "Assets:Bank:Checking")

        assert result["transaction_count"] == 1
        staged = result["staging_file"].rsplit("/", 1)[1]
        assert (ledger.parent / "imports" / ledger.stem / staged).is_file()


class TestAMonarchSync:
    def _config(self):
        return MonarchConfig(
            credentials=MonarchCredentials(session_id="s", csrftoken="c"),
            sync=MonarchSyncSettings(default_account="Assets:Bank:Checking"),
            accounts={}, categories={}, tags=MonarchTagFilters(),
        )

    def _txn(self):
        return {
            "id": "100000000000000002", "date": "2026-07-13",
            "merchant": {"name": "Corner Cafe"},
            "category": {"name": "Meals"},
            "account": {"displayName": None},
            "amount": -12.50, "notes": "", "tags": [],
            "pending": False,
        }

    def test_a_failed_append_leaves_no_staging_file_and_the_retry_books(self, tmp_path, monkeypatch):
        ledger = _ledger(tmp_path)
        _locked_once(monkeypatch, transactions)

        with pytest.raises(LedgerLocked):
            sync_monarch(ledger, self._config(), transactions=[self._txn()])
        assert _staging_files(ledger) == []

        result = sync_monarch(ledger, self._config(), transactions=[self._txn()])

        assert result["transaction_count"] == 1
        assert "Corner Cafe" in ledger.read_text()
        assert [name.split("_")[1] for name in _staging_files(ledger)] == ["sync"]

    def test_with_a_money_db_the_retry_books_and_tracks_once(self, tmp_path, monkeypatch):
        ledger = _ledger(tmp_path)
        db_path = tmp_path / "money.db"
        money_init_db(db_path)
        conn = sqlite3.connect(str(db_path))
        _locked_once(monkeypatch, transactions)
        try:
            with pytest.raises(LedgerLocked):
                sync_monarch(ledger, self._config(), db_conn=conn, transactions=[self._txn()])
            conn.commit()
            assert conn.execute("SELECT COUNT(*) FROM monarch_synced_transactions").fetchone()[0] == 0

            result = sync_monarch(ledger, self._config(), db_conn=conn, transactions=[self._txn()])
            conn.commit()
            tracked = conn.execute("SELECT COUNT(*) FROM monarch_synced_transactions").fetchone()[0]
        finally:
            conn.close()

        assert result["transaction_count"] == 1
        assert ledger.read_text().count("Corner Cafe") == 1
        assert tracked == 1


    def test_a_failed_tracking_write_leaves_the_ledger_as_it_was(self, tmp_path, monkeypatch):
        """The rows are recorded before the append, so a refused record books nothing.

        Recording after the append left entries in the ledger that no row
        tracked when the insert failed, and the caller's commit kept the rows
        written before the failure.
        """
        from istota.money import db as money_db

        ledger = _ledger(tmp_path)
        before = ledger.read_bytes()
        db_path = tmp_path / "money.db"
        money_init_db(db_path)
        conn = sqlite3.connect(str(db_path))
        real = money_db.track_monarch_transactions_batch

        def track_then_refuse(db_conn, txns, profile=""):
            real(db_conn, txns, profile=profile)
            raise sqlite3.IntegrityError("UNIQUE constraint failed")

        monkeypatch.setattr(money_db, "track_monarch_transactions_batch", track_then_refuse)
        try:
            with pytest.raises(sqlite3.IntegrityError):
                sync_monarch(ledger, self._config(), db_conn=conn, transactions=[self._txn()])
            conn.commit()
            tracked = conn.execute("SELECT COUNT(*) FROM monarch_synced_transactions").fetchone()[0]
        finally:
            conn.close()

        assert ledger.read_bytes() == before
        assert _staging_files(ledger) == []
        assert tracked == 0


class TestTheAuditCopy:
    def test_a_failed_audit_copy_reports_and_keeps_the_booked_rows(self, tmp_path, monkeypatch):
        ledger = _ledger(tmp_path)
        csv_file = tmp_path / "export.csv"
        csv_file.write_text(CSV)

        def refuse(*args, **kwargs):
            raise OSError(5, "Input/output error")

        monkeypatch.setattr(transactions, "write_import_file", refuse)
        result = import_csv(ledger, csv_file, "Assets:Bank:Checking")

        assert result["status"] == "ok"
        assert result["transaction_count"] == 1
        assert "staging_file" not in result
        assert len(result["staging_errors"]) == 1
        assert "Corner Cafe" in ledger.read_text()


class TestAPartialAppend:
    def test_an_append_failing_partway_puts_the_ledger_back(self, tmp_path, monkeypatch):
        ledger = _ledger(tmp_path)
        before = ledger.read_bytes()
        real = transactions._append_entries_unlocked

        def half_then_fail(ledger_path, entries):
            real(ledger_path, entries[:1])
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(transactions, "_append_entries_unlocked", half_then_fail)

        with pytest.raises(OSError):
            append_to_ledger(ledger, ['2026-01-01 * "first"', '2026-01-02 * "second"'])

        assert ledger.read_bytes() == before
