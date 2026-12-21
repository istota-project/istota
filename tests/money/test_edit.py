"""Tests for money.core.edit — stable IDs, ledger lock, backfill, edit."""

from __future__ import annotations

import threading
import time
from datetime import date
from pathlib import Path

import pytest

from istota.money.core.edit import (
    _ledger_lock,
    backfill_ledger_ids,
    new_txn_id,
)
from istota.money.core.bean_guard import load_ledger
from istota.money.core.transactions import format_beancount_transaction


def _write_ledger(tmp_path: Path) -> Path:
    """A multi-file include ledger: root + transactions/2024.beancount."""
    (tmp_path / "transactions").mkdir()
    root = tmp_path / "main.beancount"
    root.write_text(
        '2024-01-01 open Assets:Bank:Checking\n'
        '2024-01-01 open Expenses:Food:Coffee\n'
        '2024-01-01 open Expenses:Food:Groceries\n'
        'include "transactions/2024.beancount"\n'
        '\n'
        '2024-02-01 * "Acme" "Coffee"\n'
        '  ; an inline comment\n'
        '  Expenses:Food:Coffee   5.00 USD\n'
        '  Assets:Bank:Checking\n'
    )
    (tmp_path / "transactions" / "2024.beancount").write_text(
        '2024-03-01 * "Market" "Groceries" #food\n'
        '  Expenses:Food:Groceries   20.00 USD\n'
        '  Assets:Bank:Checking\n'
        '\n'
        '2024-03-05 * "Already" "Has id"\n'
        '  id: "preexisting"\n'
        '  Expenses:Food:Coffee   3.00 USD\n'
        '  Assets:Bank:Checking\n'
    )
    return root


def _txn_ids(ledger_path: Path) -> dict:
    from beancount.core.data import Transaction

    entries, _errors, _ = load_ledger(ledger_path)
    out = {}
    for e in entries:
        if isinstance(e, Transaction):
            out[(e.payee, e.narration)] = e.meta.get("id")
    return out


class TestNewTxnId:
    def test_returns_hex_string(self):
        tid = new_txn_id()
        assert isinstance(tid, str)
        assert len(tid) >= 12
        int(tid, 16)  # hex-parseable

    def test_unique(self):
        ids = {new_txn_id() for _ in range(1000)}
        assert len(ids) == 1000


class TestFormatBeancountMetadata:
    def test_no_metadata_unchanged(self):
        result = format_beancount_transaction(
            txn_date=date(2024, 2, 1),
            payee="Acme",
            narration="Coffee",
            posting_account="Expenses:Food:Coffee",
            contra_account="Assets:Bank:Checking",
            amount=-5.0,
        )
        assert "id:" not in result
        lines = result.split("\n")
        assert lines[0] == '2024-02-01 * "Acme" "Coffee"'

    def test_metadata_after_header_before_postings(self):
        result = format_beancount_transaction(
            txn_date=date(2024, 2, 1),
            payee="Acme",
            narration="Coffee",
            posting_account="Expenses:Food:Coffee",
            contra_account="Assets:Bank:Checking",
            amount=-5.0,
            metadata={"id": "abc123", "monarch-id": "m-999"},
        )
        lines = result.split("\n")
        assert lines[0] == '2024-02-01 * "Acme" "Coffee"'
        assert lines[1] == '  id: "abc123"'
        assert lines[2] == '  monarch-id: "m-999"'
        # postings come after metadata
        assert any(ln.strip().startswith("Expenses:Food:Coffee") for ln in lines[3:])

    def test_metadata_parses_with_beancount(self):
        from beancount.parser import parser

        entry_text = format_beancount_transaction(
            txn_date=date(2024, 2, 1),
            payee='Quote "Inside"',
            narration="Coffee",
            posting_account="Expenses:Food:Coffee",
            contra_account="Assets:Bank:Checking",
            amount=12.5,
            metadata={"id": "abc123"},
        )
        preamble = (
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n\n"
        )
        entries, errors, _ = parser.parse_string(preamble + entry_text + "\n")
        assert not errors
        txn = [e for e in entries if hasattr(e, "postings")][0]
        assert txn.meta.get("id") == "abc123"


class TestLedgerLock:
    def test_serializes_writers(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("; ledger\n")
        order: list[str] = []

        def worker(name: str, hold: float):
            with _ledger_lock(ledger):
                order.append(f"{name}-enter")
                time.sleep(hold)
                order.append(f"{name}-exit")

        t1 = threading.Thread(target=worker, args=("a", 0.2))
        t1.start()
        time.sleep(0.05)
        t2 = threading.Thread(target=worker, args=("b", 0.0))
        t2.start()
        t1.join()
        t2.join()

        # b must not enter until a has exited (no interleaving).
        assert order == ["a-enter", "a-exit", "b-enter", "b-exit"]

    def test_lock_file_is_sibling_not_ledger(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("; ledger\n")
        with _ledger_lock(ledger):
            assert (tmp_path / ".ledger.lock").exists()
        # ledger file content untouched by locking
        assert ledger.read_text() == "; ledger\n"


class TestBackfillLedgerIds:
    def test_stamps_all_missing_ids(self, tmp_path):
        root = _write_ledger(tmp_path)
        result = backfill_ledger_ids(root)
        assert result["status"] == "ok"
        # 2 of 3 transactions lacked an id (one pre-existing).
        assert result["stamped"] == 2

        ids = _txn_ids(root)
        # Every transaction now has an id.
        assert all(v for v in ids.values()), ids
        # Pre-existing id preserved verbatim.
        assert ids[("Already", "Has id")] == "preexisting"
        # All ids unique.
        vals = list(ids.values())
        assert len(set(vals)) == len(vals)

    def test_ledger_still_valid_after_backfill(self, tmp_path):
        root = _write_ledger(tmp_path)
        backfill_ledger_ids(root)
        from istota.money.core.ledger import run_bean_check

        ok, errors = run_bean_check(root)
        assert ok, errors

    def test_preserves_comments_and_other_lines(self, tmp_path):
        root = _write_ledger(tmp_path)
        backfill_ledger_ids(root)
        text = root.read_text()
        # The inline comment survives.
        assert "; an inline comment" in text
        # The open directives survive.
        assert "2024-01-01 open Assets:Bank:Checking" in text
        assert 'include "transactions/2024.beancount"' in text

    def test_idempotent(self, tmp_path):
        root = _write_ledger(tmp_path)
        backfill_ledger_ids(root)
        first = _txn_ids(root)
        result2 = backfill_ledger_ids(root)
        assert result2["stamped"] == 0
        assert _txn_ids(root) == first

    def test_rollback_on_validation_failure(self, tmp_path, monkeypatch):
        root = _write_ledger(tmp_path)
        before = {
            p: p.read_text()
            for p in (root, tmp_path / "transactions" / "2024.beancount")
        }

        import istota.money.core.edit as edit_mod

        monkeypatch.setattr(
            edit_mod, "run_bean_check", lambda _p: (False, ["boom"])
        )
        result = backfill_ledger_ids(root)
        assert result["status"] == "error"
        assert "boom" in str(result.get("validation_errors", ""))
        # Files restored byte-for-byte.
        for p, original in before.items():
            assert p.read_text() == original


class TestWritersStampIds:
    def test_add_transaction_stamps_id(self, tmp_path):
        from istota.money.core.transactions import add_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n"
        )
        result = add_transaction(
            ledger, date(2024, 2, 1), "Acme", "Coffee",
            "Expenses:Food", "Assets:Bank:Checking", 5.0,
        )
        assert result["status"] == "ok"
        # The entry lands in the main ledger, not an orphan subdir (ISSUE-158).
        assert 'id: "' in ledger.read_text()

    def test_recategorization_expense_has_id(self):
        from istota.money.core.transactions import format_recategorization_entry

        out = format_recategorization_entry(
            txn_date=date(2024, 2, 1), merchant="Acme",
            posted_account="Expenses:Biz", contra_account="Assets:Bank",
            amount=50.0,
        )
        assert 'id: "' in out

    def test_recategorization_income_has_id(self):
        from istota.money.core.transactions import format_recategorization_entry

        out = format_recategorization_entry(
            txn_date=date(2024, 2, 1), merchant="Acme",
            posted_account="Income:Consulting", contra_account="Assets:Bank",
            amount=500.0,
        )
        assert out is not None
        assert 'id: "' in out

    def test_category_change_has_id(self):
        from istota.money.core.transactions import format_category_change_entry

        out = format_category_change_entry(
            txn_date=date(2024, 2, 1), merchant="Acme",
            old_account="Expenses:A", new_account="Expenses:B", amount=10.0,
        )
        assert 'id: "' in out

    def test_income_posting_has_id(self):
        from istota.money.core.invoicing import create_income_posting

        out = create_income_posting(
            invoice_number="000123", client_name="Foo",
            income_lines={"Income:Consulting": 100.0}, payment_date=date(2024, 2, 1),
        )
        assert 'id: "' in out

    def test_sync_stamps_id_and_monarch_id(self, tmp_path):

        from istota.money.core.models import (
            MonarchConfig, MonarchCredentials, MonarchSyncSettings,
            MonarchTagFilters,
        )
        from istota.money.core.transactions import sync_monarch

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Shopping\n"
        )
        config = MonarchConfig(
            credentials=MonarchCredentials(session_id="s", csrftoken="c"),
            sync=MonarchSyncSettings(default_account="Assets:Bank:Checking"),
            accounts={}, categories={}, tags=MonarchTagFilters(),
        )
        txns = [{
            "id": "mon-777", "date": "2024-02-01",
            "merchant": {"name": "Office Store"},
            "category": {"name": "Shopping"},
            "account": {"displayName": "Chase"},
            "amount": -50.0, "notes": "", "tags": [],
        }]
        result = sync_monarch(ledger, config, transactions=txns)
        assert result["status"] == "ok"
        text = ledger.read_text()
        assert 'id: "' in text
        assert 'monarch-id: "mon-777"' in text

    def test_csv_import_stamps_id(self, tmp_path):
        from istota.money.core.transactions import import_csv

        ledger = tmp_path / "main.beancount"
        ledger.write_text("2026-01-01 open Assets:Bank:Checking USD\n")
        csv_file = tmp_path / "export.csv"
        csv_file.write_text(
            "Date,Merchant,Category,Account,Original Statement,Notes,Amount,Tags,Owner\n"
            "2026-01-15,Whole Foods,Groceries,Chase,WHOLE FOODS,,-85.50,,Alice\n"
        )
        result = import_csv(ledger, csv_file, "Assets:Bank:Checking")
        assert result["status"] == "ok"
        assert 'id: "' in ledger.read_text()


def _editable_ledger(tmp_path: Path) -> Path:
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Assets:Bank:Checking\n"
        "2024-01-01 open Expenses:Food:Coffee\n"
        "2024-01-01 open Expenses:Food:Restaurants\n"
        "2024-01-01 open Income:Consulting\n"
        "\n"
        '2024-02-01 * "Acme" "Coffee" #personal ^ref1\n'
        '  id: "txn-coffee"\n'
        "  ; a note\n"
        "  Expenses:Food:Coffee   5.00 USD\n"
        "  Assets:Bank:Checking\n"
        "\n"
        '2024-02-02 * "Client" "Payment"\n'
        '  id: "txn-pay"\n'
        "  Assets:Bank:Checking   100.00 USD\n"
        "  Income:Consulting     -100.00 USD\n"
    )
    return ledger


def _block_for_id(ledger_path: Path, txn_id: str) -> str:
    """Return the text block of the transaction carrying ``txn_id``."""
    text = ledger_path.read_text()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if f'id: "{txn_id}"' in line:
            # walk back to header (col-0 date line)
            start = i
            while start > 0 and lines[start][:1].isspace():
                start -= 1
            end = i
            while end + 1 < len(lines) and (
                lines[end + 1][:1].isspace() or lines[end + 1].strip() == ""
            ):
                end += 1
                if lines[end].strip() == "":
                    break
            return "\n".join(lines[start:end + 1])
    return ""


class TestEditTransaction:
    def test_recategorize_account(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Restaurants",
        )
        assert result["status"] == "ok", result
        block = _block_for_id(ledger, "txn-coffee")
        assert "Expenses:Food:Restaurants" in block
        assert "Expenses:Food:Coffee" not in block
        from istota.money.core.ledger import run_bean_check
        ok, errors = run_bean_check(ledger)
        assert ok, errors

    def test_preserves_id_tags_links_comment_other_postings(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Restaurants",
        )
        block = _block_for_id(ledger, "txn-coffee")
        assert 'id: "txn-coffee"' in block
        assert "#personal" in block
        assert "^ref1" in block
        assert "; a note" in block
        assert "Assets:Bank:Checking" in block

    def test_stamps_edited_metadata(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_narration="Morning coffee",
        )
        block = _block_for_id(ledger, "txn-coffee")
        assert "edited:" in block

    def test_edit_payee_narration_date(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_payee="Blue Bottle", new_narration="Latte", new_date="2024-02-03",
        )
        assert result["status"] == "ok", result
        block = _block_for_id(ledger, "txn-coffee")
        assert '"Blue Bottle"' in block
        assert '"Latte"' in block
        assert block.startswith("2024-02-03")
        # tags/links preserved across header rewrite
        assert "#personal" in block and "^ref1" in block

    def test_edit_amount_rebalances(self, tmp_path):
        from istota.money.core.edit import edit_transaction
        from istota.money.core.ledger import run_bean_check

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_position="7.50 USD",
        )
        assert result["status"] == "ok", result
        block = _block_for_id(ledger, "txn-coffee")
        assert "7.50 USD" in block
        ok, errors = run_bean_check(ledger)
        assert ok, errors

    def test_edit_amount_unbalanced_rolls_back(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        before = ledger.read_text()
        # txn-pay has two explicit legs; changing one unbalances the entry.
        result = edit_transaction(
            ledger, "txn-pay",
            old_account="Assets:Bank:Checking", old_position="100.00 USD",
            new_position="999.00 USD",
        )
        assert result["status"] == "error"
        assert result.get("validation_errors")
        # File restored byte-for-byte.
        assert ledger.read_text() == before

    def test_id_not_found(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(
            ledger, "nonexistent",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Restaurants",
        )
        assert result["status"] == "error"
        assert "not found" in result["error"].lower()

    def test_account_without_old_account_refused(self, tmp_path):
        # ISSUE-1007: this used to change no posting, stamp `edited:` and
        # report ok with the new account, locking the entry out of sync.
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        before = ledger.read_text()
        result = edit_transaction(
            ledger, "txn-coffee", new_account="Expenses:Food:Restaurants",
        )
        assert result["status"] == "error", result
        assert "--old-account" in result["error"]
        assert "not found" not in result["error"].lower()
        assert ledger.read_text() == before

    def test_position_without_old_account_refused(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        before = ledger.read_text()
        result = edit_transaction(ledger, "txn-coffee", new_position="7.50 USD")
        assert result["status"] == "error", result
        assert "--old-account" in result["error"]
        assert ledger.read_text() == before

    def test_header_edit_needs_no_old_account(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(ledger, "txn-coffee", new_narration="Latte")
        assert result["status"] == "ok", result
        assert '"Latte"' in _block_for_id(ledger, "txn-coffee")

    def test_no_op_edit_writes_nothing(self, tmp_path):
        # A no-op that stamped `edited:` would opt the entry out of every
        # future Monarch sync for nothing.
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        before = ledger.read_text()
        result = edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Coffee", new_position="5.00 USD",
            new_payee="Acme", new_narration="Coffee", new_date="2024-02-01",
        )
        assert result["status"] == "ok", result
        assert result["changed"] is False
        assert ledger.read_text() == before

    def test_empty_payee_on_narration_only_entry_is_no_op(self, tmp_path):
        # The web form sends payee "" for an entry it showed without one.
        from istota.money.core.edit import edit_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n\n"
            '2024-02-01 * "Coffee"\n'
            '  id: "txn-np"\n'
            "  Expenses:Food:Coffee   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        before = ledger.read_text()
        result = edit_transaction(
            ledger, "txn-np",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Coffee", new_position="5.00 USD",
            new_payee="", new_narration="Coffee", new_date="2024-02-01",
        )
        assert result["status"] == "ok", result
        assert result["changed"] is False
        assert ledger.read_text() == before


    def test_account_edit_on_blank_amount_leg(self, tmp_path):
        # The web row carries the filled-in amount of a leg the ledger leaves
        # blank; matching it against the ledger text used to find nothing.
        from istota.money.core.edit import edit_transaction

        ledger = _editable_ledger(tmp_path)
        result = edit_transaction(
            ledger, "txn-coffee",
            old_account="Assets:Bank:Checking", old_position="-5.00 USD",
            new_account="Expenses:Food:Restaurants", new_position="-5.00 USD",
        )
        assert result["status"] == "ok", result
        block = _block_for_id(ledger, "txn-coffee")
        assert "  Expenses:Food:Restaurants\n" in block + "\n"
        assert "Assets:Bank:Checking" not in block

    def test_untouched_save_keeps_backslash_in_narration(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n\n"
            '2024-02-01 * "Acme" "a\\\\b \\"q\\""\n'
            '  id: "txn-bs"\n'
            "  Expenses:Food:Coffee   5.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        before = ledger.read_text()
        result = edit_transaction(
            ledger, "txn-bs", new_payee="Acme", new_narration='a\\b "q"',
        )
        assert result["status"] == "ok", result
        assert result["changed"] is False
        assert ledger.read_text() == before


class TestEditAnEntryInPln:
    def _ledger(self, tmp_path: Path) -> Path:
        from decimal import Decimal

        from istota.money.core.transactions import format_split_entry

        ledger = tmp_path / "main.beancount"
        entry = format_split_entry(
            date(2026, 12, 2), "Corner Grocer", "Groceries",
            [("Expenses:Food", Decimal("100.00"))], "Assets:Bank:Zloty",
            currency="PLN", metadata={"id": "txn-pln"},
        )
        ledger.write_text(
            "2026-01-01 open Assets:Bank:Zloty PLN\n"
            "2026-01-01 open Expenses:Food PLN\n"
            "2026-01-01 open Expenses:Home PLN\n\n"
            f"{entry}\n"
        )
        return ledger

    def test_account_and_amount_edits_keep_the_currency(self, tmp_path):
        from istota.money.core.edit import edit_transaction, read_entries
        from istota.money.core.ledger import run_bean_check

        ledger = self._ledger(tmp_path)
        result = edit_transaction(
            ledger, "txn-pln",
            old_account="Expenses:Food", old_position="100.00 PLN",
            new_account="Expenses:Home", new_position="120.50 PLN",
        )

        assert result["status"] == "ok", result
        block = _block_for_id(ledger, "txn-pln")
        assert "Expenses:Home" in block and "120.50 PLN" in block
        assert run_bean_check(ledger) == (True, [])
        assert read_entries(ledger, ["txn-pln"])["txn-pln"]["accounts"] == [
            "Expenses:Home", "Assets:Bank:Zloty",
        ]

    def test_the_old_position_must_name_the_currency_it_is_in(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = self._ledger(tmp_path)
        before = ledger.read_bytes()
        result = edit_transaction(
            ledger, "txn-pln",
            old_account="Expenses:Food", old_position="100.00 USD",
            new_position="120.50 PLN",
        )

        assert result["status"] != "ok"
        assert ledger.read_bytes() == before


class TestEditHoldsLockAcrossRead:
    def test_append_during_edit_is_not_lost(self, tmp_path, monkeypatch):
        # The edit read the file outside the lock, so an append landing
        # between its read and its write was overwritten by the stale text.
        from istota.money.core import edit as edit_mod
        from istota.money.core.transactions import append_to_ledger

        ledger = _editable_ledger(tmp_path)
        real_rewrite = edit_mod._rewrite_header
        appended = threading.Event()
        workers = []

        # _rewrite_header runs after the edit has read the file's text.
        def rewrite_then_race(*args, **kwargs):
            out = real_rewrite(*args, **kwargs)
            if not workers:
                def worker():
                    append_to_ledger(ledger, [
                        '2024-03-01 * "Shop" "Racing append"\n'
                        "  Expenses:Food:Coffee   1.00 USD\n"
                        "  Assets:Bank:Checking"
                    ])
                    appended.set()
                t = threading.Thread(target=worker)
                workers.append(t)
                t.start()
                appended.wait(timeout=0.5)
            return out

        monkeypatch.setattr(edit_mod, "_rewrite_header", rewrite_then_race)
        result = edit_mod.edit_transaction(ledger, "txn-coffee", new_narration="Latte")
        workers[0].join(timeout=12)
        assert result["status"] == "ok", result
        text = ledger.read_text()
        assert "Racing append" in text
        assert '"Latte"' in text


class TestWriterLockCoverage:
    """ISSUE-104: the contended writers (Monarch sync append, manual add)
    must take the same ledger lock the editor does, or the race the lock
    claims to close stays open."""

    def test_append_to_ledger_blocks_on_lock(self, tmp_path):
        from istota.money.core.edit import _ledger_lock
        from istota.money.core.transactions import append_to_ledger

        ledger = tmp_path / "main.beancount"
        ledger.write_text("2024-01-01 open Assets:Cash\n")
        done = threading.Event()

        def worker():
            append_to_ledger(
                ledger,
                ['2024-02-01 * "x" "y"\n  Assets:Cash 1 USD\n  Assets:Cash -1 USD'],
            )
            done.set()

        with _ledger_lock(ledger):
            t = threading.Thread(target=worker)
            t.start()
            # While the editor holds the lock the append must not complete.
            assert not done.wait(timeout=0.2)
        t.join(timeout=12)
        assert done.is_set()

    def test_add_transaction_blocks_on_lock(self, tmp_path):
        from istota.money.core.edit import _ledger_lock
        from istota.money.core.transactions import add_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Cash\n"
            "2024-01-01 open Expenses:Food\n"
        )
        done = threading.Event()

        def worker():
            add_transaction(
                ledger, date(2024, 2, 1), "Acme", "Lunch",
                "Expenses:Food", "Assets:Cash", 10.0,
            )
            done.set()

        with _ledger_lock(ledger):
            t = threading.Thread(target=worker)
            t.start()
            assert not done.wait(timeout=0.2)
        t.join(timeout=12)
        assert done.is_set()


class TestRollbackIsAtomic:
    """ISSUE-105: the rollback restore must be an atomic replace, not a bare
    write_text that can truncate on a FUSE flush. The restore is
    ``check_or_restore``'s, shared by every checked writer (ISSUE-1025)."""

    def _spy_restores(self, monkeypatch):
        import istota.money.core.edit as edit_mod

        calls: list[Path] = []
        real = edit_mod.write_bytes_atomic

        def spy(path, data, **kw):
            calls.append(Path(path))
            real(path, data, **kw)

        monkeypatch.setattr(edit_mod, "write_bytes_atomic", spy)
        monkeypatch.setattr(edit_mod, "run_bean_check", lambda p: (False, ["boom"]))
        return calls

    def test_edit_rollback_uses_atomic_write(self, tmp_path, monkeypatch):
        import istota.money.core.edit as edit_mod

        ledger = _editable_ledger(tmp_path)
        before = ledger.read_bytes()
        calls = self._spy_restores(monkeypatch)

        result = edit_mod.edit_transaction(
            ledger, "txn-coffee",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Restaurants",
        )
        assert result["status"] == "error"
        assert calls == [ledger]
        assert ledger.read_bytes() == before

    def test_backfill_rollback_uses_atomic_write(self, tmp_path, monkeypatch):
        import istota.money.core.edit as edit_mod

        ledger = _write_ledger(tmp_path)
        snapshots = {p: p.read_bytes() for p in tmp_path.rglob("*.beancount")}
        calls = self._spy_restores(monkeypatch)

        result = edit_mod.backfill_ledger_ids(ledger)
        assert result["status"] == "error"
        for p, original in snapshots.items():
            assert p.read_bytes() == original
        stamped_files = {p for p in snapshots if "transactions" in str(p)}
        assert stamped_files, "fixture should have a stamped subdir file"
        for p in stamped_files:
            assert p in calls, f"{p} not restored via write_bytes_atomic"

    def test_backfill_failing_partway_restores_the_files_it_stamped(
        self, tmp_path, monkeypatch,
    ):
        import istota.money.core.edit as edit_mod

        ledger = _write_ledger(tmp_path)
        snapshots = {p: p.read_bytes() for p in tmp_path.rglob("*.beancount")}
        backups = []

        def backup_then_fail(path):
            backups.append(path)
            if len(backups) == 2:
                raise OSError(5, "Input/output error")

        monkeypatch.setattr(edit_mod, "backup_ledger", backup_then_fail)

        with pytest.raises(OSError):
            edit_mod.backfill_ledger_ids(ledger)
        assert len(backups) == 2
        for p, original in snapshots.items():
            assert p.read_bytes() == original


class TestIdUniquenessGuard:
    """ISSUE-106: a duplicate id must be refused, not silently first-match."""

    def test_ambiguous_id_refused(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food:Coffee\n"
            "2024-01-01 open Expenses:Food:Restaurants\n\n"
            '2024-02-01 * "Acme" "One"\n'
            '  id: "dup"\n'
            "  Expenses:Food:Coffee   5.00 USD\n"
            "  Assets:Bank:Checking\n\n"
            '2024-02-02 * "Acme" "Two"\n'
            '  id: "dup"\n'
            "  Expenses:Food:Coffee   6.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        before = ledger.read_text()
        result = edit_transaction(
            ledger, "dup",
            old_account="Expenses:Food:Coffee", old_position="5.00 USD",
            new_account="Expenses:Food:Restaurants",
        )
        assert result["status"] == "error"
        assert "ambiguous" in result["error"].lower()
        assert ledger.read_text() == before


class TestCostBasisGuard:
    """ISSUE-107: amount edits on a posting with a cost/price annotation must
    be refused rather than silently dropping the annotation."""

    def _lot_ledger(self, tmp_path: Path) -> Path:
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Stocks\n"
            "2024-01-01 open Assets:Cash\n\n"
            '2024-02-01 * "Broker" "Buy AAPL"\n'
            '  id: "buy1"\n'
            "  Assets:Stocks  10 AAPL {150.00 USD}\n"
            "  Assets:Cash   -1500.00 USD\n"
        )
        return ledger

    def test_amount_edit_on_cost_posting_refused(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = self._lot_ledger(tmp_path)
        before = ledger.read_text()
        # The web form sends a plain currency amount; without a guard this
        # silently drops the {cost} lot and STILL balances (1500 USD vs
        # -1500 USD), so bean-check passes and the corruption is invisible.
        result = edit_transaction(
            ledger, "buy1",
            old_account="Assets:Stocks", old_position="10 AAPL {150.00 USD}",
            new_position="1500.00 USD",
        )
        assert result["status"] == "error"
        assert ledger.read_text() == before

    def test_account_only_edit_on_cost_posting_allowed(self, tmp_path):
        from istota.money.core.edit import edit_transaction
        from istota.money.core.ledger import run_bean_check

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Stocks\n"
            "2024-01-01 open Assets:Brokerage\n"
            "2024-01-01 open Assets:Cash\n\n"
            '2024-02-01 * "Broker" "Buy AAPL"\n'
            '  id: "buy1"\n'
            "  Assets:Stocks  10 AAPL {150.00 USD}\n"
            "  Assets:Cash   -1500.00 USD\n"
        )
        # Renaming the account (no amount change) must still work and keep the lot.
        result = edit_transaction(
            ledger, "buy1",
            old_account="Assets:Stocks", old_position="10 AAPL {150.00 USD}",
            new_account="Assets:Brokerage",
        )
        assert result["status"] == "ok", result
        text = ledger.read_text()
        assert "{150.00 USD}" in text
        ok, errors = run_bean_check(ledger)
        assert ok, errors


class TestSyncRespectsEdits:
    def _setup(self, tmp_path: Path, *, edited: bool):
        import sqlite3

        from istota.money.db import init_db, track_monarch_transactions_batch

        ledger = tmp_path / "main.beancount"
        edited_line = '  edited: "2024-03-01"\n' if edited else ""
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Shopping\n"
            "2024-01-01 open Expenses:Travel\n\n"
            '2024-02-01 * "Store" "Corrected note"\n'
            '  id: "x1"\n'
            '  monarch-id: "m1"\n'
            f"{edited_line}"
            "  Expenses:Shopping   50.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        db_path = tmp_path / "money.db"
        init_db(db_path)
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        track_monarch_transactions_batch(conn, [{
            "id": "m1", "amount": -50.0, "merchant": "Store",
            "posted_account": "Expenses:Shopping",
            "contra_account": "Assets:Bank:Checking",
            "txn_date": "2024-02-01",
        }])
        conn.commit()
        return ledger, conn

    def _config(self):
        from istota.money.core.models import (
            MonarchConfig, MonarchCredentials, MonarchSyncSettings,
            MonarchTagFilters,
        )
        return MonarchConfig(
            credentials=MonarchCredentials(session_id="s", csrftoken="c"),
            sync=MonarchSyncSettings(default_account="Assets:Bank:Checking"),
            accounts={}, categories={}, tags=MonarchTagFilters(),
        )

    def _monarch_txn_travel(self):
        # Monarch now reports a different category than the DB-tracked Shopping.
        return [{
            "id": "m1", "date": "2024-02-01", "merchant": {"name": "Store"},
            "category": {"name": "Travel"}, "account": {"displayName": "Chase"},
            "amount": -50.0, "notes": "", "tags": [],
        }]

    def test_edited_entry_not_recategorized(self, tmp_path):
        from istota.money.core.transactions import sync_monarch

        ledger, conn = self._setup(tmp_path, edited=True)
        result = sync_monarch(
            ledger, self._config(), db_conn=conn,
            transactions=self._monarch_txn_travel(),
        )
        assert result["category_changed_count"] == 0
        assert result.get("edited_respected_count") == 1
        assert "Recategorized in Monarch" not in ledger.read_text()

    def test_unedited_entry_still_recategorized(self, tmp_path):
        from istota.money.core.transactions import sync_monarch

        ledger, conn = self._setup(tmp_path, edited=False)
        result = sync_monarch(
            ledger, self._config(), db_conn=conn,
            transactions=self._monarch_txn_travel(),
        )
        # No edited marker → the normal category-change correction still fires.
        assert result["category_changed_count"] == 1
        assert result.get("edited_respected_count", 0) == 0
        assert "Recategorized in Monarch" in ledger.read_text()


class TestTagRemovalRespectsEdits:
    """ISSUE-1038: removing the business tag leaves a hand-edited entry alone.

    The tag-removal branch built its correction from the DB's posted_account,
    which a hand edit does not update, so it credited the account the entry
    had been moved away from. It now honours ``edited:`` the way the
    category-change branch does.
    """

    def _config(self):
        from istota.money.core.models import (
            MonarchConfig, MonarchCredentials, MonarchSyncSettings,
            MonarchTagFilters,
        )
        return MonarchConfig(
            credentials=MonarchCredentials(session_id="s", csrftoken="c"),
            sync=MonarchSyncSettings(default_account="Assets:Bank:Checking"),
            accounts={}, categories={"Shopping": "Expenses:Shopping"},
            tags=MonarchTagFilters(include=["business"]),
        )

    def _txn(self, tags):
        return [{
            "id": "m1", "date": "2024-02-01", "merchant": {"name": "Store"},
            "category": {"name": "Shopping"}, "account": {"displayName": "Chase"},
            "amount": -50.0, "notes": "", "tags": [{"name": t} for t in tags],
        }]

    @pytest.fixture
    def synced(self, tmp_path):
        import sqlite3

        from istota.money.core.transactions import sync_monarch
        from istota.money.db import init_db

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Shopping\n"
            "2024-01-01 open Expenses:Travel\n"
            "2024-01-01 open Expenses:Personal-Expense\n"
        )
        db_path = tmp_path / "money.db"
        init_db(db_path)
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            result = sync_monarch(
                ledger, self._config(), db_conn=conn,
                transactions=self._txn(["business"]),
            )
            conn.commit()
            assert result["transaction_count"] == 1
            yield ledger, conn
        finally:
            conn.close()

    def _balances(self, ledger):
        from beancount.core.data import Transaction

        entries, errors, _ = load_ledger(ledger)
        assert not errors, errors
        balances: dict[str, float] = {}
        for entry in entries:
            if isinstance(entry, Transaction):
                for p in entry.postings:
                    balances[p.account] = balances.get(p.account, 0.0) + float(p.units.number)
        return balances

    def _ledger_id(self, ledger):
        from beancount.core.data import Transaction

        entries, _errors, _ = load_ledger(ledger)
        return next(
            e.meta["id"] for e in entries
            if isinstance(e, Transaction) and e.meta.get("monarch-id") == "m1"
        )

    def _posted_account(self, conn):
        return conn.execute(
            "SELECT posted_account FROM monarch_synced_transactions "
            "WHERE monarch_transaction_id = 'm1'"
        ).fetchone()[0]

    def test_edited_entry_not_recategorized(self, synced):
        from istota.money.core.edit import edit_transaction
        from istota.money.core.transactions import sync_monarch

        ledger, conn = synced
        edited = edit_transaction(
            ledger, self._ledger_id(ledger),
            old_account="Expenses:Shopping", new_account="Expenses:Travel",
        )
        assert edited["status"] == "ok", edited

        result = sync_monarch(
            ledger, self._config(), db_conn=conn, transactions=self._txn([]),
        )
        conn.commit()

        assert result["recategorized_count"] == 0
        assert result["edited_respected_count"] == 1
        assert "Left 1 hand-edited transaction(s) as edited" in result["message"]
        assert "business tag removed" not in ledger.read_text()
        balances = self._balances(ledger)
        assert balances["Expenses:Travel"] == pytest.approx(50.0)
        assert balances.get("Expenses:Shopping", 0.0) == pytest.approx(0.0)
        assert balances.get("Expenses:Personal-Expense", 0.0) == pytest.approx(0.0)
        # The DB follows the hand edit, as the category-change branch does.
        assert self._posted_account(conn) == "Expenses:Travel"

    def test_unedited_entry_still_recategorized(self, synced):
        from istota.money.core.transactions import sync_monarch

        ledger, conn = synced
        result = sync_monarch(
            ledger, self._config(), db_conn=conn, transactions=self._txn([]),
        )
        conn.commit()

        assert result["recategorized_count"] == 1
        assert result["edited_respected_count"] == 0
        balances = self._balances(ledger)
        assert balances["Expenses:Shopping"] == pytest.approx(0.0)
        assert balances["Expenses:Personal-Expense"] == pytest.approx(50.0)


class TestMultilineNote:
    """A Monarch note with a line break is a narration spanning two lines of
    the file (ISSUE-1225). The header ends where its last string closes."""

    def _ledger(self, tmp_path: Path) -> Path:
        entry = format_beancount_transaction(
            txn_date=date(2026, 11, 3), payee="Cafe Uno",
            narration='Team lunch\nwith the "Acme" folks',
            posting_account="Expenses:Food", contra_account="Assets:Bank:Checking",
            amount=-42.0, metadata={"id": "t1", "monarch-id": "m1"},
        )
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n"
            "2024-01-01 open Expenses:Meals\n\n" + entry + "\n"
        )
        return ledger

    def _txn(self, ledger: Path):
        from beancount.core.data import Transaction

        entries, errors, _ = load_ledger(ledger)
        assert not errors, errors
        txns = [e for e in entries if isinstance(e, Transaction)]
        assert len(txns) == 1
        return txns[0]

    def test_narration_edit(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = self._ledger(tmp_path)
        result = edit_transaction(
            ledger, "t1", new_narration="Team lunch", new_date="2026-11-04",
        )
        assert result["status"] == "ok", result
        txn = self._txn(ledger)
        assert txn.narration == "Team lunch"
        assert str(txn.date) == "2026-11-04"
        assert txn.meta.get("edited")
        assert txn.meta["id"] == "t1"

    def test_account_edit_keeps_the_note(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = self._ledger(tmp_path)
        result = edit_transaction(
            ledger, "t1", old_account="Expenses:Food", old_position="42.00 USD",
            new_account="Expenses:Meals",
        )
        assert result["status"] == "ok", result
        txn = self._txn(ledger)
        assert txn.narration == 'Team lunch\nwith the "Acme" folks'
        assert {p.account for p in txn.postings} == {
            "Expenses:Meals", "Assets:Bank:Checking",
        }
        assert txn.meta.get("edited")

    def test_backfill(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            "2024-01-01 open Assets:Bank:Checking\n"
            "2024-01-01 open Expenses:Food\n\n"
            '2026-11-03 * "Cafe Uno" "Team lunch\nwith the Acme folks" #work\n'
            "  Expenses:Food  42.00 USD\n"
            "  Assets:Bank:Checking\n\n"
            '2026-11-04 * "Bakery" "Bread"\n'
            "  Expenses:Food  4.00 USD\n"
            "  Assets:Bank:Checking\n"
        )
        result = backfill_ledger_ids(ledger)
        assert result["status"] == "ok", result
        assert result["stamped"] == 2
        ids = _txn_ids(ledger)
        assert ids[("Cafe Uno", "Team lunch\nwith the Acme folks")]
        assert ids[("Bakery", "Bread")]

    def test_carriage_returns_in_notes_are_kept(self, tmp_path):
        from istota.money.core.edit import edit_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_bytes(
            b"2024-01-01 open Assets:Bank:Checking\n"
            b"2024-01-01 open Expenses:Food\n"
            b"2024-01-01 open Expenses:Meals\n\n"
            b'2026-11-02 * "Diner" "late\rshift"\n'
            b"  Expenses:Food  9.00 USD\n"
            b"  Assets:Bank:Checking\n\n"
            b'2026-11-03 * "Cafe Uno" "Team lunch\r\nwith the Acme folks"\n'
            b"  Expenses:Food  42.00 USD\n"
            b"  Assets:Bank:Checking\n"
        )
        assert backfill_ledger_ids(ledger)["status"] == "ok"
        ids = _txn_ids(ledger)
        txn_id = ids[("Cafe Uno", "Team lunch\r\nwith the Acme folks")]
        assert ids[("Diner", "late\rshift")]

        result = edit_transaction(
            ledger, txn_id, old_account="Expenses:Food", old_position="42.00 USD",
            new_account="Expenses:Meals",
        )
        assert result["status"] == "ok", result
        assert b'"Team lunch\r\nwith the Acme folks"\n  edited:' in ledger.read_bytes()
        assert b'"late\rshift"\n  id:' in ledger.read_bytes()


# ---------------------------------------------------------------------------
# replace_entry / remove_entry / apply_entry_changes: the import store's writers
# ---------------------------------------------------------------------------

_HEAD = (
    'option "operating_currency" "USD"\n'
    "2024-01-01 open Assets:Bank:Checking\n"
    "2024-01-01 open Expenses:Food:Coffee\n"
    "2024-01-01 open Expenses:Food:Restaurants\n"
    "; a comment the writers must keep\n"
)
_FIRST = (
    '2024-02-01 * "Acme" "Coffee" #personal\n'
    '  id: "imp-1"\n'
    '  import-ref: "fidelity-fullview-csv:1"\n'
    "  Expenses:Food:Coffee  5.00 USD\n"
    "  Assets:Bank:Checking\n"
)
_SECOND = (
    '2024-02-02 * "Bistro" "Lunch"\n'
    '  id: "imp-2"\n'
    '  import-ref: "fidelity-fullview-csv:2"\n'
    "  Expenses:Food:Restaurants  12.00 USD\n"
    "  Assets:Bank:Checking\n"
)
_TAIL = "\n; trailing remark\n"
_EDITED_FIRST = _FIRST.replace('  id: "imp-1"\n', '  id: "imp-1"\n  edited: "2024-03-01"\n')


def _store_ledger(tmp_path: Path, first: str = _FIRST, second: str = _SECOND) -> Path:
    ledger = tmp_path / "main.beancount"
    ledger.write_text(_HEAD + "\n" + first + "\n" + second + _TAIL)
    return ledger


def _entry(txn_id: str, ref: str, account: str = "Expenses:Food:Restaurants",
           payee: str = "Acme") -> str:
    from decimal import Decimal

    return format_beancount_transaction(
        txn_date=date(2024, 2, 1), payee=payee, narration="Coffee",
        posting_account=account, contra_account="Assets:Bank:Checking",
        amount=Decimal("-5.00"), metadata={"id": txn_id, "import-ref": ref},
    )


def _backups(ledger: Path) -> list:
    folder = ledger.parent / "backups"
    return sorted(folder.iterdir()) if folder.exists() else []


class TestReplaceEntry:
    def test_rewrites_in_place_and_keeps_every_other_byte(self, tmp_path):
        from istota.money.core.edit import replace_entry
        from istota.money.core.ledger import run_bean_check

        ledger = _store_ledger(tmp_path)
        new = _entry("imp-1", "fidelity-fullview-csv:1", payee="Acme Roasters")
        result = replace_entry(ledger, "imp-1", new)
        assert result == {"status": "ok", "changed": True}
        assert ledger.read_text() == _HEAD + "\n" + new + "\n" + "\n" + _SECOND + _TAIL
        ok, errors = run_bean_check(ledger)
        assert ok, errors
        assert len(_backups(ledger)) == 1

    def test_the_same_text_writes_nothing(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        result = replace_entry(ledger, "imp-1", _FIRST.rstrip("\n"))
        assert result == {"status": "ok", "changed": False}
        assert ledger.read_bytes() == before
        assert _backups(ledger) == []

    def test_refuses_an_entry_the_user_edited(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path, first=_EDITED_FIRST)
        before = ledger.read_bytes()
        result = replace_entry(ledger, "imp-1", _entry("imp-1", "fidelity-fullview-csv:1"))
        assert result["status"] == "diverged"
        assert ledger.read_bytes() == before

    def test_refuses_a_duplicate_id(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path, second=_SECOND.replace("imp-2", "imp-1"))
        before = ledger.read_bytes()
        result = replace_entry(ledger, "imp-1", _entry("imp-1", "fidelity-fullview-csv:1"))
        assert result["status"] == "error"
        assert "ambiguous" in result["error"].lower()
        assert ledger.read_bytes() == before

    def test_an_id_not_in_the_ledger_is_missing(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        result = replace_entry(ledger, "gone", _entry("gone", "fidelity-fullview-csv:9"))
        assert result["status"] == "missing"
        assert ledger.read_bytes() == before

    def test_text_carrying_another_id_is_refused(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        result = replace_entry(ledger, "imp-1", _entry("imp-other", "fidelity-fullview-csv:1"))
        assert result["status"] == "error"
        assert ledger.read_bytes() == before

    def test_a_failed_check_restores_the_file(self, tmp_path):
        from istota.money.core.edit import replace_entry

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        # An account the ledger never opened fails bean-check.
        bad = _entry("imp-1", "fidelity-fullview-csv:1", account="Expenses:Never:Opened")
        result = replace_entry(ledger, "imp-1", bad)
        assert result["status"] == "error"
        assert result["validation_errors"]
        assert ledger.read_bytes() == before

    def test_finds_an_entry_in_an_included_file(self, tmp_path):
        from istota.money.core.edit import replace_entry

        (tmp_path / "transactions").mkdir()
        included = tmp_path / "transactions" / "2024.beancount"
        included.write_text(_FIRST)
        ledger = tmp_path / "main.beancount"
        ledger.write_text(_HEAD + 'include "transactions/2024.beancount"\n')
        root_before = ledger.read_bytes()
        new = _entry("imp-1", "fidelity-fullview-csv:1")
        assert replace_entry(ledger, "imp-1", new)["status"] == "ok"
        assert included.read_text() == new + "\n"
        assert ledger.read_bytes() == root_before


class TestRemoveEntry:
    def test_removes_the_entry_and_one_separating_line(self, tmp_path):
        from istota.money.core.edit import remove_entry
        from istota.money.core.ledger import run_bean_check

        ledger = _store_ledger(tmp_path)
        result = remove_entry(ledger, "imp-2")
        assert result == {"status": "ok", "changed": True}
        assert ledger.read_text() == _HEAD + "\n" + _FIRST + _TAIL
        ok, errors = run_bean_check(ledger)
        assert ok, errors

    def test_removing_the_first_keeps_the_rest_byte_for_byte(self, tmp_path):
        from istota.money.core.edit import remove_entry

        ledger = _store_ledger(tmp_path)
        assert remove_entry(ledger, "imp-1")["status"] == "ok"
        assert ledger.read_text() == _HEAD + "\n" + _SECOND + _TAIL

    def test_an_entry_with_no_blank_line_before_takes_the_one_after(self, tmp_path):
        from istota.money.core.edit import remove_entry

        ledger = tmp_path / "main.beancount"
        ledger.write_text(_HEAD + _FIRST + "\n\n" + _SECOND)
        assert remove_entry(ledger, "imp-1")["status"] == "ok"
        assert ledger.read_text() == _HEAD + "\n" + _SECOND

    def test_refuses_an_entry_the_user_edited(self, tmp_path):
        from istota.money.core.edit import remove_entry

        ledger = _store_ledger(tmp_path, first=_EDITED_FIRST)
        before = ledger.read_bytes()
        assert remove_entry(ledger, "imp-1")["status"] == "diverged"
        assert ledger.read_bytes() == before

    def test_refuses_a_duplicate_id(self, tmp_path):
        from istota.money.core.edit import remove_entry

        ledger = _store_ledger(tmp_path, second=_SECOND.replace("imp-2", "imp-1"))
        before = ledger.read_bytes()
        result = remove_entry(ledger, "imp-1")
        assert result["status"] == "error"
        assert ledger.read_bytes() == before

    def test_an_id_not_in_the_ledger_is_missing(self, tmp_path):
        from istota.money.core.edit import remove_entry

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        assert remove_entry(ledger, "gone")["status"] == "missing"
        assert ledger.read_bytes() == before

    def test_a_failed_check_restores_the_file(self, tmp_path, monkeypatch):
        import istota.money.core.edit as edit_mod

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        monkeypatch.setattr(edit_mod, "run_bean_check", lambda p: (False, ["boom"]))
        result = edit_mod.remove_entry(ledger, "imp-1")
        assert result["status"] == "error"
        assert result["validation_errors"] == ["boom"]
        assert ledger.read_bytes() == before


class TestMarkedOpens:
    """An `open` the import writes is marked, and goes again once nothing posts
    to its account; any other `open` is the user's and stays."""

    def test_a_marked_open_goes_with_the_last_entry_on_its_account(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes
        from istota.money.core.ledger import run_bean_check

        ledger = _store_ledger(tmp_path)
        before = ledger.read_text()
        new = _entry("imp-3", "fidelity-fullview-csv:3", account="Expenses:Food:Bakery")
        added = apply_entry_changes(
            ledger, append=[("fidelity-fullview-csv:3", new)],
            open_accounts=["Expenses:Food:Bakery", "Assets:Bank:Checking"],
            open_marker="import",
        )
        assert added["opened"] == ["Expenses:Food:Bakery"]
        assert 'open Expenses:Food:Bakery\n  opened-by: "import"\n' in ledger.read_text()

        removed = apply_entry_changes(ledger, remove=["imp-3"], open_marker="import")
        assert removed["entries"] == {"imp-3": "removed"}
        assert removed["closed"] == ["Expenses:Food:Bakery"]
        assert ledger.read_text() == before
        assert run_bean_check(ledger)[0]

    def test_a_marked_open_stays_while_another_entry_posts_to_it(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path)
        for n in (3, 4):
            apply_entry_changes(
                ledger,
                append=[(f"fidelity-fullview-csv:{n}",
                         _entry(f"imp-{n}", f"fidelity-fullview-csv:{n}",
                                account="Expenses:Food:Bakery"))],
                open_accounts=["Expenses:Food:Bakery"], open_marker="import",
            )
        removed = apply_entry_changes(ledger, remove=["imp-3"], open_marker="import")
        assert removed["closed"] == []
        assert "open Expenses:Food:Bakery" in ledger.read_text()

    def test_an_unmarked_open_is_never_removed(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path)
        removed = apply_entry_changes(ledger, remove=["imp-1"], open_marker="import")
        assert removed["closed"] == []
        assert "2024-01-01 open Expenses:Food:Coffee\n" in ledger.read_text()


class TestApplyEntryChanges:
    def test_appends_opening_accounts(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes
        from istota.money.core.ledger import run_bean_check

        ledger = _store_ledger(tmp_path)
        new = _entry("imp-3", "fidelity-fullview-csv:3", account="Expenses:Food:Bakery")
        result = apply_entry_changes(
            ledger, append=[("fidelity-fullview-csv:3", new)],
            open_accounts=["Expenses:Food:Bakery", "Assets:Bank:Checking"],
        )
        assert result["status"] == "ok"
        assert result["appended"] == ["fidelity-fullview-csv:3"]
        assert result["opened"] == ["Expenses:Food:Bakery"]
        text = ledger.read_text()
        assert text.startswith(_HEAD + "\n" + _FIRST + "\n" + _SECOND + _TAIL)
        assert text.endswith("\n" + new + "\n")
        ok, errors = run_bean_check(ledger)
        assert ok, errors

    def test_an_entry_already_carrying_the_import_ref_is_adopted(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        result = apply_entry_changes(
            ledger,
            append=[("fidelity-fullview-csv:2", _entry("fresh", "fidelity-fullview-csv:2"))],
        )
        assert result["status"] == "ok"
        assert result["adopted"] == {"fidelity-fullview-csv:2": "imp-2"}
        assert result["appended"] == []
        assert ledger.read_bytes() == before

    def test_replace_remove_and_append_in_one_write(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path)
        replaced = _entry("imp-1", "fidelity-fullview-csv:1", payee="Acme Roasters")
        added = _entry("imp-3", "fidelity-fullview-csv:3")
        result = apply_entry_changes(
            ledger,
            replace={"imp-1": replaced},
            remove=["imp-2"],
            append=[("fidelity-fullview-csv:3", added)],
        )
        assert result["status"] == "ok"
        assert result["entries"] == {"imp-1": "replaced", "imp-2": "removed"}
        assert ledger.read_text() == (
            _HEAD + "\n" + replaced + "\n" + _TAIL + "\n" + added + "\n"
        )
        assert len(_backups(ledger)) == 1

    def test_force_rewrites_and_removes_entries_the_user_edited(self, tmp_path):
        """The review page's Reset: the user's own choice to drop a hand edit."""
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(
            tmp_path, second=_SECOND.replace('  id: "imp-2"\n', '  id: "imp-2"\n  edited: "x"\n'),
        )
        ledger.write_text(ledger.read_text().replace(_FIRST, _EDITED_FIRST))
        replaced = _entry("imp-1", "fidelity-fullview-csv:1", payee="Acme Roasters")
        result = apply_entry_changes(
            ledger, replace={"imp-1": replaced}, remove=["imp-2"], force=["imp-1", "imp-2"],
        )
        assert result["entries"] == {"imp-1": "replaced", "imp-2": "removed"}
        assert ledger.read_text() == _HEAD + "\n" + replaced + "\n" + _TAIL

    def test_force_covers_only_the_ids_it_names(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path, first=_EDITED_FIRST)
        before = ledger.read_bytes()
        result = apply_entry_changes(ledger, remove=["imp-1"], force=["imp-2"])
        assert result["entries"] == {"imp-1": "diverged"}
        assert ledger.read_bytes() == before

    def test_a_failed_check_restores_everything(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path)
        before = ledger.read_bytes()
        bad = _entry("imp-3", "fidelity-fullview-csv:3", account="Expenses:Never:Opened")
        result = apply_entry_changes(
            ledger, remove=["imp-1"], append=[("fidelity-fullview-csv:3", bad)],
        )
        assert result["status"] == "error"
        assert result["validation_errors"]
        assert ledger.read_bytes() == before

    def test_refused_entries_leave_the_others_to_be_written(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        ledger = _store_ledger(tmp_path, first=_EDITED_FIRST)
        result = apply_entry_changes(ledger, remove=["imp-1", "imp-2", "gone"])
        assert result["status"] == "ok"
        assert result["entries"] == {
            "imp-1": "diverged", "imp-2": "removed", "gone": "missing",
        }
        assert ledger.read_text() == _HEAD + "\n" + _EDITED_FIRST + _TAIL

    def test_a_missing_ledger_is_an_error(self, tmp_path):
        from istota.money.core.edit import apply_entry_changes

        result = apply_entry_changes(tmp_path / "nope.beancount", remove=["imp-1"])
        assert result["status"] == "error"
