"""Tests for money.core.dedup module."""

from datetime import date

import pytest

from istota.money.core.dedup import compute_transaction_hash, parse_ledger_transactions


class TestComputeTransactionHash:
    def test_basic_hash(self):
        h = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        assert isinstance(h, str)
        assert len(h) == 64  # SHA-256

    def test_deterministic(self):
        h1 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        h2 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        assert h1 == h2

    def test_case_insensitive_merchant(self):
        h1 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        h2 = compute_transaction_hash("2026-01-15", 85.50, "whole foods")
        assert h1 == h2

    def test_strips_whitespace(self):
        h1 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        h2 = compute_transaction_hash("2026-01-15", 85.50, " Whole Foods ")
        assert h1 == h2

    def test_different_values_different_hash(self):
        h1 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        h2 = compute_transaction_hash("2026-01-16", 85.50, "Whole Foods")
        assert h1 != h2

    def test_with_account(self):
        h1 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        h2 = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods", "Assets:Bank")
        assert h1 != h2


class TestParseLedgerTransactions:
    def test_empty_file(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        assert parse_ledger_transactions(ledger) == set()

    def test_nonexistent_file(self, tmp_path):
        ledger = tmp_path / "missing.beancount"
        assert parse_ledger_transactions(ledger) == set()

    def test_extracts_hashes(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2026-01-15 * "Whole Foods" "Groceries"\n'
            '  Expenses:Food:Groceries  85.50 USD\n'
            '  Assets:Bank:Checking\n'
        )
        hashes = parse_ledger_transactions(ledger)
        assert len(hashes) == 1

        # Should match the hash we'd compute
        expected = compute_transaction_hash("2026-01-15", 85.50, "Whole Foods")
        assert expected in hashes

    def test_scans_imports_dir(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")

        imports_dir = tmp_path / "imports"
        imports_dir.mkdir()
        (imports_dir / "import_001.beancount").write_text(
            '2026-02-01 * "Amazon" "Shopping"\n'
            '  Expenses:Shopping  42.99 USD\n'
            '  Assets:Bank:Checking\n'
        )

        hashes = parse_ledger_transactions(ledger)
        assert len(hashes) == 1

    def test_reads_its_own_folder_and_not_another_ledgers(self, tmp_path):
        """ISSUE-1282: ledgers share `imports/`, so each reads only its own copies."""
        entry = (
            '2026-02-01 * "{payee}" "Shopping"\n'
            '  Expenses:Shopping  42.99 USD\n'
            '  Assets:Bank:Checking\n'
        )
        household = tmp_path / "household.beancount"
        household.write_text("")
        (tmp_path / "business.beancount").write_text("")
        imports = tmp_path / "imports"
        (imports / "household").mkdir(parents=True)
        (imports / "business").mkdir()
        (imports / "household" / "own.beancount").write_text(entry.format(payee="Own"))
        (imports / "business" / "other.beancount").write_text(entry.format(payee="Other"))

        hashes = parse_ledger_transactions(household)

        assert hashes == {compute_transaction_hash("2026-02-01", 42.99, "Own")}

    def test_the_audit_copy_lands_in_the_ledgers_own_folder(self, tmp_path):
        from istota.money.core.transactions import write_import_file

        ledger = tmp_path / "business.beancount"
        ledger.write_text("")

        path = write_import_file(ledger, "monarch_sync_1.beancount", "; staged\n")

        assert path == tmp_path / "imports" / "business" / "monarch_sync_1.beancount"
        assert path.read_text() == "; staged\n"


class TestEscapedPayees:
    """A payee holding a backslash or a quote dedups however it was written (ISSUE-1031)."""

    def _ledger(self, tmp_path, header_payee):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            f'2026-01-15 * "{header_payee}" "Groceries"\n'
            '  Expenses:Food:Groceries  85.50 USD\n'
            '  Assets:Bank:Checking\n'
        )
        return ledger

    def test_a_payee_written_by_the_formatter_matches_itself(self, tmp_path):
        from datetime import date

        from istota.money.core.transactions import format_beancount_transaction

        ledger = tmp_path / "main.beancount"
        payees = ["AC\\DC", "Store\\", 'Say "hi"']
        ledger.write_text("\n\n".join(
            format_beancount_transaction(
                date(2026, 1, 15), payee, "Groceries",
                "Assets:Bank:Checking", "Expenses:Food", -85.50,
            )
            for payee in payees
        ) + "\n")

        from beancount.parser.parser import parse_string

        entries, errors, _ = parse_string(ledger.read_text())
        assert not errors
        assert [e.payee for e in entries] == payees

        hashes = parse_ledger_transactions(ledger)

        for payee in payees:
            assert compute_transaction_hash("2026-01-15", 85.50, payee) in hashes

    def test_an_entry_written_before_backslashes_were_escaped_still_matches(self, tmp_path):
        ledger = self._ledger(tmp_path, "AC\\DC")

        hashes = parse_ledger_transactions(ledger)

        assert compute_transaction_hash("2026-01-15", 85.50, "AC\\DC") in hashes


class TestAnotherCurrency:
    def test_an_entry_in_pln_written_by_the_formatter_reads_back(self, tmp_path):
        from decimal import Decimal

        from istota.money.core.transactions import format_split_entry

        ledger = tmp_path / "main.beancount"
        ledger.write_text(format_split_entry(
            date(2026, 12, 2), "Corner Grocer", "Groceries",
            [("Expenses:Food", Decimal("100.00"))], "Assets:Bank:Zloty", currency="PLN",
        ) + "\n")

        hashes = parse_ledger_transactions(ledger)

        assert hashes == {compute_transaction_hash("2026-12-02", 100.00, "Corner Grocer")}


class TestAmountComesFromThePostings:
    """A number in the narration is not the amount (ISSUE-1033).

    The header's remainder starts at the narration, and `"Order 12 ABC
    widgets"` read as an account, 12 and a currency.
    """

    def _ledger(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2026-03-02 * "Amazon" "Order 12 ABC widgets"\n'
            '  id: "abc-1"\n'
            '  Expenses:Shopping  42.17 USD\n'
            '  Assets:Bank:Checking\n'
        )
        return ledger

    def test_the_posting_amount_is_hashed(self, tmp_path):
        hashes = parse_ledger_transactions(self._ledger(tmp_path))

        assert compute_transaction_hash("2026-03-02", 42.17, "Amazon") in hashes
        assert compute_transaction_hash("2026-03-02", 12.00, "Amazon") not in hashes

    def test_a_re_import_is_skipped_and_a_different_charge_books(self, tmp_path):
        from datetime import date

        from istota.money.core.importers import import_transactions
        from istota.money.core.importers.base import NormalizedTransaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text("")

        def row(amount, notes):
            return NormalizedTransaction(
                date=date(2026, 3, 2), amount=amount, payee="Amazon",
                category="Shopping", account_name="", notes=notes, tags=[],
            )

        first = import_transactions(
            ledger_path=ledger, transactions=[row(-42.17, "Order 12 ABC widgets")],
            source_name="csv", contra_account="Assets:Bank:Checking",
        )
        again = import_transactions(
            ledger_path=ledger, transactions=[row(-42.17, "Order 12 ABC widgets")],
            source_name="csv", contra_account="Assets:Bank:Checking",
        )
        other = import_transactions(
            ledger_path=ledger, transactions=[row(-12.00, "Gift card")],
            source_name="csv", contra_account="Assets:Bank:Checking",
        )

        assert first["transaction_count"] == 1
        assert again["transaction_count"] == 0
        assert other["transaction_count"] == 1

    def test_metadata_and_comments_are_not_postings(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2026-03-02 * "Amazon" "Widgets"\n'
            '  order: 12 ABC\n'
            '  ; 15 ABC refunded later\n'
            '  ! Expenses:Shopping  42.17 USD\n'
            '  Assets:Bank:Checking\n'
        )

        hashes = parse_ledger_transactions(ledger)

        assert hashes == {compute_transaction_hash("2026-03-02", 42.17, "Amazon")}

    def test_a_narration_holding_a_newline_is_read_past(self, tmp_path):
        from datetime import date

        from istota.money.core.transactions import format_beancount_transaction

        ledger = tmp_path / "main.beancount"
        ledger.write_text("\n\n".join([
            format_beancount_transaction(
                date(2026, 3, 2), "Amazon", "Gift\nreturned later",
                "Expenses:Shopping", "Assets:Bank:Checking", -42.17,
                metadata={"id": "x"},
            ),
            format_beancount_transaction(
                date(2026, 3, 3), "Amazon", "Gift\n  Expenses:Fake  99.00 USD",
                "Expenses:Shopping", "Assets:Bank:Checking", -15.00,
            ),
        ]) + "\n")

        hashes = parse_ledger_transactions(ledger)

        assert hashes == {
            compute_transaction_hash("2026-03-02", 42.17, "Amazon"),
            compute_transaction_hash("2026-03-03", 15.00, "Amazon"),
        }


class TestLedgerTransactionCounts:
    """Entries per content hash, for telling twins from repeats (ISSUE-1034)."""

    ENTRY = (
        '2026-07-13 * "Corner Coffee" "Coffee"\n'
        '  Expenses:Food:Coffee  4.50 USD\n'
        '  Assets:Bank:Checking\n'
    )

    def _hash(self):
        return compute_transaction_hash("2026-07-13", 4.50, "Corner Coffee")

    def test_two_alike_entries_count_twice(self, tmp_path):
        from istota.money.core.dedup import ledger_transaction_counts

        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.ENTRY + "\n" + self.ENTRY)

        assert ledger_transaction_counts(ledger)[self._hash()] == 2
        assert parse_ledger_transactions(ledger) == {self._hash()}

    def test_an_entry_and_its_audit_copy_count_once(self, tmp_path):
        """A booked entry is in the ledger and in `imports/`; that is one entry."""
        from istota.money.core.dedup import ledger_transaction_counts

        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.ENTRY + "\n" + self.ENTRY)
        imports = tmp_path / "imports"
        imports.mkdir()
        (imports / "monarch_sync_1.beancount").write_text(self.ENTRY)
        (imports / "monarch_sync_2.beancount").write_text(self.ENTRY)

        assert ledger_transaction_counts(ledger)[self._hash()] == 2

    def test_an_audit_copy_with_no_ledger_entry_still_counts(self, tmp_path):
        from istota.money.core.dedup import ledger_transaction_counts

        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        imports = tmp_path / "imports"
        imports.mkdir()
        (imports / "csv_import_1.beancount").write_text(self.ENTRY)

        assert ledger_transaction_counts(ledger)[self._hash()] == 1


class TestSyncCorrectionsAreNotMatches:
    """ISSUE-1065: the Monarch sync's own correction entries are not charges.

    A correction carries the original merchant and amount under the day the
    sync wrote it, so counting it hid a real charge alike in all three.
    """

    @staticmethod
    def _entry(narration):
        return (
            f'2026-12-04 * "Corner Cafe" "{narration}"\n'
            '  id: "abc"\n'
            '  Expenses:Food:Groceries  -12.50 USD\n'
            '  Expenses:Food:Restaurants  12.50 USD\n'
        )

    def _hash(self):
        return compute_transaction_hash("2026-12-04", 12.50, "Corner Cafe")

    @pytest.mark.parametrize("narration", [
        "Recategorized in Monarch",
        "Recategorized: business tag removed in Monarch",
        "Reversal: business tag removed in Monarch",
    ])
    def test_a_correction_is_not_counted(self, tmp_path, narration):
        from istota.money.core.dedup import ledger_transaction_counts

        ledger = tmp_path / "main.beancount"
        ledger.write_text(self._entry(narration))

        assert ledger_transaction_counts(ledger)[self._hash()] == 0
        assert parse_ledger_transactions(ledger) == set()

    def test_an_escaped_spelling_of_a_correction_is_not_counted(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self._entry("Recategorized in \\Monarch"))

        assert parse_ledger_transactions(ledger) == set()

    def test_a_correction_in_a_staging_file_is_not_counted(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        imports = tmp_path / "imports"
        imports.mkdir()
        (imports / "monarch_sync_1.beancount").write_text(
            self._entry("Recategorized in Monarch")
        )

        assert parse_ledger_transactions(ledger) == set()

    def test_the_real_charge_beside_a_correction_still_counts(self, tmp_path):
        from istota.money.core.dedup import ledger_transaction_counts

        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            self._entry("Recategorized in Monarch") + "\n" + self._entry("Lunch")
        )

        assert ledger_transaction_counts(ledger)[self._hash()] == 1

    def test_a_narration_that_only_starts_like_a_correction_counts(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self._entry("Recategorized in Monarch, then refunded"))

        assert parse_ledger_transactions(ledger) == {self._hash()}

    def test_the_formatters_write_the_narrations_dedup_skips(self):
        from istota.money.core.dedup import SYNC_CORRECTION_NARRATIONS
        from istota.money.core.transactions import (
            format_category_change_entry,
            format_recategorization_entry,
        )

        written = [
            format_category_change_entry(
                date(2026, 12, 4), "Corner Cafe", "Expenses:A", "Expenses:B", -12.5,
            ),
            format_recategorization_entry(
                date(2026, 12, 4), "Corner Cafe", "Expenses:A", None, -12.5,
            ),
            format_recategorization_entry(
                date(2026, 12, 4), "Corner Cafe", "Income:Consulting",
                "Assets:Bank", 12.5,
            ),
        ]
        narrations = {
            entry.split("\n", 1)[0].rsplit(' "', 1)[1].rstrip('"')
            for entry in written
        }
        assert narrations == set(SYNC_CORRECTION_NARRATIONS)
