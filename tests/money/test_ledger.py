"""Tests for money.core.ledger module."""

import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from istota.money.core.ledger import (
    run_bean_check,
    run_bean_query,
    check,
    balances,
    account_rows_for_year,
    account_statement,
    ensure_accounts_open,
    list_open_accounts,
    currency_rules,
    undeclared_commodity,
    query,
    report,
    lots,
    detect_wash_sales,
    wash_sales,
)
from istota.money.core.ledger_reader import LedgerReader, read_ledger
from istota.money.core.models import PurchaseTransaction, SaleTransaction


def _rows_for_year(ledger, year, *, today):
    with read_ledger(ledger) as reader:
        return account_rows_for_year(reader, year, today=today)


class TestBeanCheck:
    @patch("istota.money.core.ledger.subprocess.run")
    def test_success(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        success, errors = run_bean_check(Path("/test/ledger.beancount"))
        assert success is True
        assert errors == []
        argv = mock_run.call_args[0][0]
        assert argv[2].endswith("bean_guard.py") and argv[3] == "check"

    @patch("istota.money.core.ledger.subprocess.run")
    def test_errors(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stderr="ledger.beancount:10: Invalid account 'Foo'\nledger.beancount:20: Missing narration"
        )
        success, errors = run_bean_check(Path("/test/ledger.beancount"))
        assert success is False
        assert len(errors) == 2
        assert "Invalid account" in errors[0]

    @patch("istota.money.core.ledger.subprocess.run")
    def test_not_found(self, mock_run):
        mock_run.side_effect = FileNotFoundError()
        with pytest.raises(ValueError, match="bean-check not found"):
            run_bean_check(Path("/test/ledger.beancount"))

    @patch("istota.money.core.ledger.subprocess.run")
    def test_timeout(self, mock_run):
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="bean-check", timeout=60)
        with pytest.raises(ValueError, match="timed out"):
            run_bean_check(Path("/test/ledger.beancount"))


class TestBeanQuery:
    @patch("istota.money.core.ledger.subprocess.run")
    def test_success(self, mock_run):
        csv_output = "account,sum(position)\nAssets:Bank,1000 USD\nExpenses:Food,500 USD\n"
        mock_run.return_value = MagicMock(returncode=0, stdout=csv_output, stderr="")
        result = run_bean_query(Path("/test/ledger.beancount"), "SELECT account, sum(position)")
        assert len(result) == 2
        assert result[0]["account"] == "Assets:Bank"

    @patch("istota.money.core.ledger.subprocess.run")
    def test_empty_result(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        result = run_bean_query(Path("/test/ledger.beancount"), "SELECT * WHERE 1=0")
        assert result == []

    @patch("istota.money.core.ledger.subprocess.run")
    def test_error(self, mock_run):
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="Invalid query syntax")
        with pytest.raises(ValueError, match="Invalid query syntax"):
            run_bean_query(Path("/test/ledger.beancount"), "INVALID QUERY")


class TestCheck:
    @patch("istota.money.core.ledger.run_bean_check")
    def test_success(self, mock_check, tmp_path):
        ledger = tmp_path / "ledger.beancount"
        ledger.write_text("")
        mock_check.return_value = (True, [])
        result = check(ledger)
        assert result["status"] == "ok"
        assert result["error_count"] == 0

    @patch("istota.money.core.ledger.run_bean_check")
    def test_with_errors(self, mock_check, tmp_path):
        ledger = tmp_path / "ledger.beancount"
        ledger.write_text("")
        mock_check.return_value = (False, ["Error 1", "Error 2"])
        result = check(ledger)
        assert result["status"] == "error"
        assert result["error_count"] == 2

    def test_file_not_found(self, tmp_path):
        result = check(tmp_path / "nonexistent.beancount")
        assert result["status"] == "error"
        assert "not found" in result["error"]


class TestBalances:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_all_accounts(self, mock_query):
        mock_query.return_value = [
            {"account": "Assets:Bank", "sum(position)": "1000 USD"},
            {"account": "Expenses:Food", "sum(position)": "500 USD"},
        ]
        result = balances(Path("/test/ledger.beancount"))
        assert result["status"] == "ok"
        assert result["account_count"] == 2

    @patch("istota.money.core.ledger.run_bean_query")
    def test_with_filter(self, mock_query):
        mock_query.return_value = [{"account": "Assets:Bank", "sum(position)": "1000 USD"}]
        result = balances(Path("/test/ledger.beancount"), account="Assets:Bank")
        assert result["status"] == "ok"
        assert "Assets:Bank" in mock_query.call_args[0][1]


class TestListOpenAccounts:
    def test_returns_opened_accounts_without_postings(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2020-01-01 open Assets:Bank:Checking USD\n'
            '2020-01-01 open Expenses:Food USD\n'
            '2020-01-01 open Income:Salary USD\n'
        )
        accounts = list_open_accounts(ledger)
        assert accounts == [
            "Assets:Bank:Checking",
            "Expenses:Food",
            "Income:Salary",
        ]

    def test_includes_accounts_with_postings(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2020-01-01 open Assets:Bank:Checking USD\n'
            '2020-01-01 open Expenses:Food USD\n'
            '2020-01-01 open Equity:Opening-Balances USD\n'
            '\n'
            '2024-06-01 * "Lunch"\n'
            '  Expenses:Food         12.50 USD\n'
            '  Assets:Bank:Checking\n'
        )
        accounts = list_open_accounts(ledger)
        assert "Assets:Bank:Checking" in accounts
        assert "Expenses:Food" in accounts
        assert "Equity:Opening-Balances" in accounts

    def test_empty_ledger(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        assert list_open_accounts(ledger) == []


class TestCurrencyRules:
    def test_each_open_with_its_currencies_and_unconstrained_as_empty(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2020-01-01 open Assets:Bank:Zloty PLN\n'
            '2020-01-01 open Assets:Bank:Multi EUR,USD\n'
            '2020-01-01 open Expenses:Food\n'
        )
        rules = currency_rules(ledger)
        assert rules.opens == {
            "Assets:Bank:Zloty": frozenset({"PLN"}),
            "Assets:Bank:Multi": frozenset({"EUR", "USD"}),
            "Expenses:Food": frozenset(),
        }
        assert rules.commodity_checks == ()
        assert not undeclared_commodity(rules, "PLN", ["Expenses:Food"])

    def test_an_unreadable_ledger_constrains_nothing(self, tmp_path):
        rules = currency_rules(tmp_path / "missing.beancount")
        assert (rules.opens, rules.commodity_checks) == ({}, ())

    def test_check_commodity_with_the_declared_commodities(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            'plugin "beancount.plugins.check_commodity"\n'
            '2020-01-01 commodity USD\n'
            '2020-01-01 open Expenses:Food\n'
        )
        rules = currency_rules(ledger)
        assert rules.commodities == frozenset({"USD"})
        assert len(rules.commodity_checks) == 1
        assert undeclared_commodity(rules, "PLN", ["Expenses:Food"])
        assert not undeclared_commodity(rules, "USD", ["Expenses:Food"])

    def test_check_commodity_ignores_by_account_and_currency(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            'plugin "beancount.plugins.check_commodity" "{\'Assets:.*\': \'PLN\'}"\n'
            '2020-01-01 commodity USD\n'
        )
        rules = currency_rules(ledger)
        assert not undeclared_commodity(rules, "PLN", ["Assets:Bank"])
        assert undeclared_commodity(rules, "PLN", ["Assets:Bank", "Expenses:Food"])
        assert undeclared_commodity(rules, "EUR", ["Assets:Bank"])


class TestEnsureAccountsOpen:
    LEDGER = (
        '2000-01-01 open Assets:Bank:Checking USD\n'
        '2000-01-01 open Expenses:Food USD\n'
    )

    def test_one_open_directive_per_missing_account_in_first_seen_order(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.LEDGER)
        assert ensure_accounts_open(ledger, [
            "Expenses:Software", "Expenses:Food", "Assets:Bank:Checking",
            "Expenses:Software", "Expenses:Business:Hosting",
        ]) == [
            "2000-01-01 open Expenses:Software",
            "2000-01-01 open Expenses:Business:Hosting",
        ]

    def test_nothing_missing_is_nothing_to_add(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.LEDGER)
        assert ensure_accounts_open(ledger, ["Expenses:Food"]) == []
        assert ensure_accounts_open(ledger, []) == []

    def test_an_account_opened_in_an_include_counts_as_open(self, tmp_path):
        (tmp_path / "accounts.beancount").write_text('2000-01-01 open Expenses:Software\n')
        ledger = tmp_path / "main.beancount"
        ledger.write_text('include "accounts.beancount"\n' + self.LEDGER)
        assert ensure_accounts_open(ledger, ["Expenses:Software"]) == []

    def test_an_invalid_ledger_still_reports_what_it_opens(self, tmp_path):
        """A balance failure is the user's to fix; it must not double an open."""
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.LEDGER + '2001-01-01 balance Expenses:Food 5 USD\n')
        assert ensure_accounts_open(ledger, ["Expenses:Food", "Expenses:New"]) == [
            "2000-01-01 open Expenses:New",
        ]

    @pytest.mark.parametrize("include", ['nothing/*.beancount', 'missing.beancount'])
    def test_an_include_that_reads_nothing_is_not_an_unreadable_ledger(self, tmp_path, include):
        """beancount reports these as `LoadError`s too, but the ledger was read."""
        (tmp_path / "nothing").mkdir()
        ledger = tmp_path / "main.beancount"
        ledger.write_text(f'include "{include}"\n' + self.LEDGER)
        assert ensure_accounts_open(ledger, ["Expenses:Food", "Expenses:New"]) == [
            "2000-01-01 open Expenses:New",
        ]

    def test_an_unreadable_ledger_raises(self, tmp_path):
        with pytest.raises(ValueError):
            ensure_accounts_open(tmp_path / "missing.beancount", ["Expenses:X"])
        refused = tmp_path / "refused.beancount"
        refused.write_text('plugin "not_beancount"\n' + self.LEDGER)
        with pytest.raises(ValueError):
            ensure_accounts_open(refused, ["Expenses:Food"])

    def test_the_directives_make_a_posting_to_a_new_account_check_clean(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(self.LEDGER)
        entry = (
            '2026-12-03 * "GitHub" "Software"\n'
            '  Expenses:Business:Software   4.00 USD\n'
            '  Assets:Bank:Checking\n'
        )
        ledger.write_text(self.LEDGER + "\n" + entry)
        ok, _errors = run_bean_check(ledger)
        assert not ok
        directives = ensure_accounts_open(ledger, ["Expenses:Business:Software"])
        ledger.write_text(self.LEDGER + "\n".join(directives) + "\n\n" + entry)
        ok, errors = run_bean_check(ledger)
        assert ok, errors


class TestQuery:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_success(self, mock_query):
        mock_query.return_value = [{"date": "2026-01-15", "payee": "Store"}]
        result = query(Path("/test/ledger.beancount"), "SELECT date, payee LIMIT 1")
        assert result["status"] == "ok"
        assert result["row_count"] == 1


class TestReport:
    def test_income_statement(self, tmp_path):
        ledger = _write(tmp_path, (
            "2026-01-01 open Assets:Bank USD\n2026-01-01 open Income:Salary USD\n"
            '2026-02-01 * "Pay"\n  Assets:Bank  60000 USD\n  Income:Salary\n'
        ))
        result = report(ledger, "income-statement", 2026)
        assert [r["account"] for r in result["results"]] == ["Income:Salary"]
        assert result["status"] == "ok"
        assert result["report_type"] == "income-statement"
        assert result["year"] == 2026

    def test_unknown_type(self):
        result = report(Path("/test/ledger.beancount"), "unknown-type")
        assert result["status"] == "error"


_BALANCE_SHEET_LEDGER = """
option "operating_currency" "USD"

2020-01-01 open Assets:Bank USD
2020-01-01 open Liabilities:Card USD
2020-01-01 open Equity:Opening USD
2020-01-01 open Income:Salary USD
2020-01-01 open Expenses:Food USD

2023-03-01 * "Pay"
  Assets:Bank      100.00 USD
  Income:Salary   -100.00 USD

2023-12-31 * "Dinner on the last day of the year"
  Expenses:Food     40.00 USD
  Liabilities:Card -40.00 USD

2024-01-01 * "Dinner on the first day of the next year"
  Expenses:Food     15.00 USD
  Liabilities:Card -15.00 USD

2025-06-01 * "Pay"
  Assets:Bank      900.00 USD
  Income:Salary   -900.00 USD
"""


def _balance_sheet_ledger(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(_BALANCE_SHEET_LEDGER)
    ok, errors = run_bean_check(ledger)
    assert ok, errors
    return ledger


def _amounts(result):
    return {row["account"]: row["sum(position)"].strip() for row in result["results"]}


class TestAccountRowsForYear:
    """The Accounts page for a year: balances at its end, income and expenses for it (ISSUE-1233)."""

    def _ledger(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(
            '2020-01-01 open Assets:Bank USD\n'
            '2020-01-01 open Expenses:Food USD\n'
            '2020-01-01 open Equity:Opening USD\n\n'
            '2025-01-02 * "Opening"\n'
            '  Assets:Bank  100.00 USD\n'
            '  Equity:Opening\n\n'
            '2026-03-01 * "Lunch"\n'
            '  Expenses:Food  10.00 USD\n'
            '  Assets:Bank\n\n'
            '2026-12-20 * "Scheduled"\n'
            '  Expenses:Food  5.00 USD\n'
            '  Assets:Bank\n'
        )
        return ledger

    def test_current_year_balances_stop_at_today(self, tmp_path):
        rows = _rows_for_year(self._ledger(tmp_path), 2026, today=date(2026, 12, 11))
        amounts = {r["account"]: r["sum(position)"].strip() for r in rows}
        assert amounts["Assets:Bank"] == "90.00 USD"
        assert amounts["Expenses:Food"] == "15.00 USD"

    def test_past_year_balances_run_to_its_end(self, tmp_path):
        rows = _rows_for_year(self._ledger(tmp_path), 2026, today=date(2027, 2, 1))
        amounts = {r["account"]: r["sum(position)"].strip() for r in rows}
        assert amounts["Assets:Bank"] == "85.00 USD"

    def test_sorted_by_account(self, tmp_path):
        rows = _rows_for_year(self._ledger(tmp_path), 2025, today=date(2026, 1, 5))
        names = [r["account"] for r in rows]
        assert names == sorted(names)
        assert "Expenses:Food" in names


class TestBalanceSheetThroughBeanQuery:
    """A balance sheet for a year is the balance at its end (ISSUE-1040)."""

    def test_year_reports_the_balance_at_the_end_of_that_year(self, tmp_path):
        result = report(_balance_sheet_ledger(tmp_path), "balance-sheet", 2023)
        assert result["status"] == "ok", result
        assert result["year"] == 2023
        assert _amounts(result) == {
            "Assets:Bank": "100.00 USD",
            "Liabilities:Card": "-40.00 USD",
        }

    def test_no_year_reports_the_balance_today(self, tmp_path):
        result = report(_balance_sheet_ledger(tmp_path), "balance-sheet")
        assert result["status"] == "ok", result
        assert result["year"] is None
        assert _amounts(result) == {
            "Assets:Bank": "1000.00 USD",
            "Liabilities:Card": "-55.00 USD",
        }

    @pytest.mark.parametrize("year", [9999, 2**31])
    def test_year_out_of_range_is_an_error(self, tmp_path, year):
        result = report(_balance_sheet_ledger(tmp_path), "balance-sheet", year)
        assert result["status"] == "error"
        assert str(year) in result["error"]


class TestLots:
    @patch("istota.money.core.ledger.run_bean_query")
    def test_success(self, mock_query):
        mock_query.return_value = [
            {"account": "Assets:Investment", "units(position)": "10 AAPL"}
        ]
        result = lots(Path("/test/ledger.beancount"), "aapl")
        assert result["status"] == "ok"
        assert result["symbol"] == "AAPL"
        assert result["lot_count"] == 1


class TestWashSales:
    def test_detect_within_30_days(self):
        sales = [SaleTransaction(
            date=date(2026, 6, 15), account="Assets:Investment",
            symbol="AAPL", units=10, proceeds=1400.0, cost_basis=1500.0, gain_loss=-100.0,
        )]
        purchases = [PurchaseTransaction(
            date=date(2026, 6, 20), account="Assets:Investment",
            symbol="AAPL", units=5, cost=700.0,
        )]
        violations = detect_wash_sales(sales, purchases, 2026)
        assert len(violations) == 1
        assert violations[0]["symbol"] == "AAPL"
        assert violations[0]["loss_amount"] == -100.0
        assert violations[0]["triggering_purchases"][0]["days_from_sale"] == 5

    def test_no_wash_sale_outside_30_days(self):
        sales = [SaleTransaction(
            date=date(2026, 6, 15), account="Assets:Investment",
            symbol="AAPL", units=10, proceeds=1400.0, cost_basis=1500.0, gain_loss=-100.0,
        )]
        purchases = [PurchaseTransaction(
            date=date(2026, 7, 20), account="Assets:Investment",
            symbol="AAPL", units=5, cost=700.0,
        )]
        violations = detect_wash_sales(sales, purchases, 2026)
        assert len(violations) == 0

    def test_no_wash_sale_different_symbol(self):
        sales = [SaleTransaction(
            date=date(2026, 6, 15), account="Assets:Investment",
            symbol="AAPL", units=10, proceeds=1400.0, cost_basis=1500.0, gain_loss=-100.0,
        )]
        purchases = [PurchaseTransaction(
            date=date(2026, 6, 20), account="Assets:Investment",
            symbol="GOOGL", units=5, cost=700.0,
        )]
        violations = detect_wash_sales(sales, purchases, 2026)
        assert len(violations) == 0

    def test_wash_sale_before_sale(self):
        sales = [SaleTransaction(
            date=date(2026, 6, 15), account="Assets:Investment",
            symbol="AAPL", units=10, proceeds=1400.0, cost_basis=1500.0, gain_loss=-100.0,
        )]
        purchases = [PurchaseTransaction(
            date=date(2026, 6, 1), account="Assets:Investment",
            symbol="AAPL", units=5, cost=700.0,
        )]
        violations = detect_wash_sales(sales, purchases, 2026)
        assert len(violations) == 1
        assert violations[0]["triggering_purchases"][0]["days_from_sale"] == -14

    def test_wrong_year_ignored(self):
        sales = [SaleTransaction(
            date=date(2026, 6, 15), account="Assets:Investment",
            symbol="AAPL", units=10, proceeds=1600.0, cost_basis=1500.0, gain_loss=100.0,
        )]
        purchases = [PurchaseTransaction(
            date=date(2026, 6, 20), account="Assets:Investment",
            symbol="AAPL", units=5, cost=700.0,
        )]
        violations = detect_wash_sales(sales, purchases, 2025)
        assert len(violations) == 0


_WASH_SALE_LEDGER = """\
option "operating_currency" "USD"
2024-01-01 open Assets:Brokerage:Cash USD
2024-01-01 open Assets:Brokerage:Stock
2024-01-01 open Assets:Other:Stock
2024-01-01 open Income:CapitalGains USD

2024-01-10 * "Buy ACME"
  Assets:Brokerage:Stock   10 ACME {100.00 USD}
  Assets:Brokerage:Cash  -1000.00 USD

2024-01-10 * "Buy WIDG"
  Assets:Brokerage:Stock   5 WIDG {2,000.00 USD}
  Assets:Brokerage:Cash  -10000.00 USD

2024-03-01 * "Sell ACME at a loss"
  Assets:Brokerage:Stock  -10 ACME {100.00 USD} @ 70.00 USD
  Assets:Brokerage:Cash    700.00 USD
  Income:CapitalGains      300.00 USD

2024-03-11 * "Buy ACME back"
  Assets:Brokerage:Stock   10 ACME {72.00 USD}
  Assets:Brokerage:Cash   -720.00 USD

2024-04-01 * "Sell WIDG at a gain"
  Assets:Brokerage:Stock  -2 WIDG {2,000.00 USD} @ 2,500.00 USD
  Assets:Brokerage:Cash    5000.00 USD
  Income:CapitalGains     -1000.00 USD

2024-04-05 * "Move WIDG to another account"
  Assets:Brokerage:Stock  -3 WIDG {2,000.00 USD}
  Assets:Other:Stock       3 WIDG {2,000.00 USD}

2025-01-15 * "Sell ACME at a loss, early the next year"
  Assets:Brokerage:Stock  -10 ACME {72.00 USD} @ 60.00 USD
  Assets:Brokerage:Cash    600.00 USD
  Income:CapitalGains      120.00 USD

2025-01-20 * "Move WIDG back"
  Assets:Other:Stock      -3 WIDG {2,000.00 USD}
  Assets:Brokerage:Stock   3 WIDG {2,000.00 USD}
"""


class TestWashSalesThroughBeanQuery:
    """The report end to end, through the pinned bean-query (ISSUE-1037)."""

    def _ledger(self, tmp_path):
        ledger = tmp_path / "main.beancount"
        ledger.write_text(_WASH_SALE_LEDGER)
        ok, errors = run_bean_check(ledger)
        assert ok, errors
        return ledger

    def test_reports_a_real_wash_sale(self, tmp_path):
        result = wash_sales(self._ledger(tmp_path), 2024)
        assert result["status"] == "ok", result
        assert result["sales_with_losses"] == 1
        assert result["violation_count"] == 1
        violation = result["violations"][0]
        assert violation["symbol"] == "ACME"
        assert violation["sale_date"] == "2024-03-01"
        assert violation["units_sold"] == 10
        assert violation["loss_amount"] == -300.0
        assert [p["days_from_sale"] for p in violation["triggering_purchases"]] == [10]

    def test_counts_a_reduction_with_no_price(self, tmp_path):
        result = wash_sales(self._ledger(tmp_path), 2024)
        assert result["unpriced_reductions"] == 1

    def test_counts_only_the_requested_year(self, tmp_path):
        # The 2025 sale's replacement shares were bought 2024-03-11, outside
        # its window; neither 2025 row may leak into 2024's counts.
        ledger = self._ledger(tmp_path)
        assert wash_sales(ledger, 2025) == {
            "status": "ok", "year": 2025, "sales_with_losses": 1,
            "unpriced_reductions": 1, "acquisitions_not_purchases": 0,
            "violation_count": 0, "violations": [],
        }

    def test_query_failure_is_an_error_not_an_empty_report(self, tmp_path):
        with patch(
            "istota.money.core.ledger.run_bean_query",
            side_effect=ValueError('operator "less(amount, int)" not supported'),
        ):
            result = wash_sales(self._ledger(tmp_path), 2024)
        assert result["status"] == "error"
        assert "not supported" in result["error"]


_PLN_LEDGER_HEAD = """option "operating_currency" "PLN"

2026-01-01 open Assets:USD
2026-01-01 open Assets:EUR
2026-01-01 open Assets:Broker
2026-01-01 open Income:Consulting
2026-01-01 open Equity:Opening
"""

_PAID_IN_USD = """
2026-03-02 * "Client" "Invoice paid"
  Assets:USD          1000.00 USD
  Income:Consulting  -1000.00 USD
"""


def _write(tmp_path, text):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(text)
    ok, errors = run_bean_check(ledger)
    assert ok, errors
    return ledger


def _converted(answer):
    return {
        row["account"]: Decimal(row["converted"]) if row["converted"] is not None else None
        for row in answer["accounts"]
    }


class TestStatementsInTheLedgersCurrency:
    """Statements carry a total in the operating currency (spec section 8)."""

    def test_balances_convert_at_the_balance_date_and_earnings_at_their_own(self, tmp_path):
        # 1,000 USD received at 4.00 and held while the rate moves to 4.20.
        ledger = _write(tmp_path, _PLN_LEDGER_HEAD + _PAID_IN_USD + (
            "\n2026-03-01 price USD 4.00 PLN\n2026-06-01 price USD 4.20 PLN\n"
        ))
        answer = account_statement(ledger, 2026, today=date(2026, 7, 1))
        assert answer["operating_currency"] == "PLN"
        assert answer["rate_date"] == "2026-07-01"
        converted = _converted(answer)
        assert converted["Assets:USD"] == Decimal("4200")
        assert converted["Income:Consulting"] == Decimal("-4000")
        # A credit to equity: a gain of 200 PLN.
        assert Decimal(answer["translation"]) == Decimal("-200")
        assert answer["translation_unavailable"] == []
        native = {r["account"]: r["sum(position)"].strip() for r in answer["accounts"]}
        assert native["Assets:USD"] == "1000.00 USD"

    def test_a_past_year_converts_at_its_last_day(self, tmp_path):
        ledger = _write(tmp_path, _PLN_LEDGER_HEAD + _PAID_IN_USD + (
            "\n2026-03-01 price USD 4.00 PLN\n2026-12-31 price USD 4.10 PLN\n"
            "2027-01-05 price USD 4.50 PLN\n"
        ))
        answer = account_statement(ledger, 2026, today=date(2027, 2, 1))
        assert answer["rate_date"] == "2026-12-31"
        assert _converted(answer)["Assets:USD"] == Decimal("4100")
        assert Decimal(answer["translation"]) == Decimal("-100")

    def test_a_lot_converts_through_its_cost_and_not_its_price(self, tmp_path):
        text = _PLN_LEDGER_HEAD + _PAID_IN_USD.replace("1000.00", "2000.00") + (
            '\n2026-03-03 * "Buy"\n'
            "  Assets:Broker   10 VTI {200.00 USD}\n"
            "  Assets:USD     -2000.00 USD\n"
            "\n2026-03-01 price USD 4.00 PLN\n2026-06-01 price USD 4.20 PLN\n"
        )
        ledger = _write(tmp_path, text)
        before = account_statement(ledger, 2026, today=date(2026, 7, 1))
        assert _converted(before)["Assets:Broker"] == Decimal("8400")
        assert Decimal(before["translation"]) == Decimal("-400")

        ledger.write_text(text + "2026-06-15 price VTI 300.00 USD\n")
        after = account_statement(ledger, 2026, today=date(2026, 7, 1))
        assert _converted(after)["Assets:Broker"] == Decimal("8400")
        assert after["translation"] == before["translation"]

    def test_an_exchange_at_its_own_price_lands_in_the_translation(self, tmp_path):
        ledger = _write(tmp_path, _PLN_LEDGER_HEAD + _PAID_IN_USD + (
            '\n2026-03-03 * "Exchange"\n'
            "  Assets:EUR   900.00 EUR @ 1.10 USD\n"
            "  Assets:USD  -990.00 USD\n"
            "\n2026-03-01 price USD 4.00 PLN\n2026-03-01 price EUR 4.50 PLN\n"
        ))
        answer = account_statement(ledger, 2026, today=date(2026, 7, 1))
        # Rates never moved: 900 EUR is 4,050 PLN at them, the 990 USD paid 3,960.
        assert Decimal(answer["translation"]) == Decimal("-90")

    def test_no_rate_yet_leaves_the_currency_unconverted(self, tmp_path):
        ledger = _write(tmp_path, (
            'option "operating_currency" "USD"\n\n'
            "2026-01-01 open Assets:Wise\n2026-01-01 open Equity:Opening\n\n"
            '2026-12-01 * "Opening"\n'
            "  Assets:Wise       1000.00 CHF\n"
            "  Equity:Opening   -1000.00 CHF\n"
        ))
        answer = account_statement(ledger, 2026, today=date(2026, 12, 21))
        wise = next(r for r in answer["accounts"] if r["account"] == "Assets:Wise")
        assert wise["converted"] is None
        assert wise["unconverted"] == ["1000.00 CHF"]
        assert answer["translation"] is None
        assert answer["translation_unavailable"] == ["CHF"]

        ledger.write_text(ledger.read_text() + "\n2026-12-18 price CHF 1.120460 USD\n")
        answer = account_statement(ledger, 2026, today=date(2026, 12, 21))
        assert _converted(answer)["Assets:Wise"] == Decimal("1120.46")
        assert Decimal(answer["translation"]) == 0

    def test_a_commodity_with_no_cost_and_no_rate_makes_the_translation_unavailable(self, tmp_path):
        ledger = _write(tmp_path, (
            'option "operating_currency" "USD"\n\n'
            "2026-01-01 open Assets:EUR\n2026-01-01 open Assets:Stuff\n"
            "2026-01-01 open Income:Work\n2026-01-01 open Equity:Opening\n\n"
            "2026-01-01 price EUR 1.10 USD\n"
            '2026-03-01 * "Pay"\n  Assets:EUR  100.00 EUR\n  Income:Work\n\n'
            '2026-03-02 * "Gift"\n  Assets:Stuff  5 FOO\n  Equity:Opening\n'
        ))
        answer = account_statement(ledger, None, today=date(2026, 7, 1))
        stuff = next(r for r in answer["accounts"] if r["account"] == "Assets:Stuff")
        assert stuff["converted"] is None and stuff["unconverted"] == ["5 FOO"]
        assert _converted(answer)["Assets:EUR"] == Decimal("110")
        assert answer["translation"] is None
        assert answer["translation_unavailable"] == ["FOO"]

    def test_a_single_currency_ledger_runs_no_conversion_query(self, tmp_path):
        ledger = _write(tmp_path, _BALANCE_SHEET_LEDGER)
        with patch.object(LedgerReader, "query", autospec=True, side_effect=LedgerReader.query) as spy:
            answer = account_statement(ledger, 2025, today=date(2026, 1, 5))
        assert spy.call_count == 1
        assert set(answer) == {"status", "accounts", "operating_currency"}
        assert answer["operating_currency"] == "USD"
        assert answer["accounts"] == _rows_for_year(ledger, 2025, today=date(2026, 1, 5))

    def test_the_report_carries_the_converted_column(self, tmp_path):
        ledger = _write(tmp_path, _PLN_LEDGER_HEAD + _PAID_IN_USD + (
            "\n2026-03-01 price USD 4.00 PLN\n2026-12-31 price USD 4.20 PLN\n"
        ))
        sheet = report(ledger, "balance-sheet", 2026)
        assert sheet["operating_currency"] == "PLN" and sheet["rate_date"] == "2026-12-31"
        rows = {r["account"]: r for r in sheet["results"]}
        assert Decimal(rows["Assets:USD"]["converted"]) == Decimal("4200")
        assert Decimal(sheet["translation"]) == Decimal("-200")
        income = report(ledger, "income-statement", 2026)
        assert Decimal(income["results"][0]["converted"]) == Decimal("-4000")
        assert "translation" not in income


_EUR_HEAD = """option "operating_currency" "USD"

2026-01-01 open Assets:Bank
2026-01-01 open Assets:Wise
2026-01-01 open Income:Consulting
2026-01-01 open Expenses:Food
2026-01-01 open Expenses:Travel
2026-01-01 open Expenses:Fees

2026-01-01 price EUR 1.10 USD
2026-03-01 price EUR 1.20 USD
"""

_EUR_MONTHS = """
2026-02-02 * "Lunch"
  Expenses:Food      40.98 USD
  Assets:Bank
2026-02-03 * "Paid"
  Income:Consulting  -1350.00 EUR
  Assets:Wise
2026-02-04 * "Train"
  Expenses:Travel    97.00 EUR
  Assets:Wise
2026-02-05 * "Taxi"
  Expenses:Travel    12.00 USD
  Assets:Bank
2026-02-06 * "Fee"
  Expenses:Fees      5.00 CHF
  Assets:Wise
2026-02-07 * "Fee"
  Expenses:Fees      3.00 USD
  Assets:Bank
2026-03-02 * "Train"
  Expenses:Travel    100.00 EUR
  Assets:Wise
"""


class TestAmountsInSeveralCurrencies:
    """bean-query lines currencies up in columns; an empty slot is not an amount (ISSUE-1540)."""

    @pytest.mark.parametrize("read", [
        run_bean_query,
        lambda ledger, bql: _read_query(ledger, bql),
    ], ids=["bean-query", "reader"])
    def test_a_sum_names_only_what_it_holds(self, tmp_path, read):
        ledger = _write(tmp_path, _EUR_HEAD + _EUR_MONTHS)
        rows = read(ledger, "SELECT account, sum(position) WHERE month = 2 GROUP BY account")
        assert {r["account"]: r["sum(position)"] for r in rows} == {
            "Assets:Bank": "-55.98 USD",
            "Assets:Wise": "-5.00 CHF, 1253.00 EUR",
            "Expenses:Food": "40.98 USD",
            "Expenses:Fees": "5.00 CHF, 3.00 USD",
            "Expenses:Travel": "97.00 EUR, 12.00 USD",
            "Income:Consulting": "-1350.00 EUR",
        }

    def test_lots_keep_their_cost_and_a_settled_account_is_empty(self, tmp_path):
        ledger = _write(tmp_path, _EUR_HEAD + (
            "2026-01-01 open Assets:Broker\n"
            '2026-02-01 * "Buy"\n  Assets:Broker  3 VTI {100.00 USD}\n  Assets:Bank\n'
            '2026-02-02 * "Buy"\n  Assets:Broker  4 VTI {90.00 USD}\n  Assets:Bank\n'
            "2026-01-01 open Assets:Coins\n"
            '2026-02-02 * "Buy"\n  Assets:Coins  2 AAA {10.00 USDT}\n  Assets:Wise  -20.00 USDT\n'
            '2026-02-02 * "Buy"\n  Assets:Coins  1 AAA {10.00 USD}\n  Assets:Bank\n'
            '2026-02-02 * "Settle"\n  Assets:Wise  20.00 USDT\n  Income:Consulting\n'
            '2026-02-03 * "In"\n  Assets:Wise  9.00 EUR\n  Income:Consulting\n'
            '2026-02-04 * "Out"\n  Assets:Wise  -9.00 EUR\n  Expenses:Food\n'
        ))
        rows = run_bean_query(ledger, "SELECT account, sum(position) GROUP BY account")
        sums = {r["account"]: r["sum(position)"] for r in rows}
        assert sums["Assets:Broker"] == "4 VTI {90.00 USD}, 3 VTI {100.00 USD}"
        assert sums["Assets:Coins"] == "2 AAA {10.00 USDT}, 1 AAA {10.00 USD}"
        assert sums["Assets:Wise"] == ""

    def test_text_that_looks_like_an_empty_slot_is_kept(self, tmp_path):
        ledger = _write(tmp_path, _EUR_HEAD + (
            '\n2026-02-02 * "A,   , B" "x,  "\n  Expenses:Food  1.00 USD\n  Assets:Bank\n'
        ))
        row = run_bean_query(ledger, "SELECT payee, narration, sum(position) GROUP BY payee, narration")[0]
        assert (row["payee"], row["narration"]) == ("A,   , B", "x,  ")


def _read_query(ledger, bql):
    with read_ledger(ledger) as reader:
        return reader.query(bql)


class TestCashFlowInTheLedgersCurrency:
    """Each month and account in the operating currency (ISSUE-1540)."""

    def _flow(self, ledger, year=2026):
        answer = report(ledger, "cash-flow", year)
        assert answer["status"] == "ok", answer
        return answer, {(r["month"], r["account"]): r for r in answer["results"]}

    @pytest.mark.parametrize("year", [2026, None])
    def test_each_row_converts_at_its_postings_own_dates(self, tmp_path, year):
        answer, rows = self._flow(_write(tmp_path, _EUR_HEAD + _EUR_MONTHS), year)
        assert answer["operating_currency"] == "USD"
        converted = {
            key: Decimal(row["converted"]) for key, row in rows.items() if key[1] != "Expenses:Fees"
        }
        assert converted == {
            ("2", "Expenses:Food"): Decimal("40.98"),
            ("2", "Income:Consulting"): Decimal("-1485"),
            ("2", "Expenses:Travel"): Decimal("118.70"),
            ("3", "Expenses:Travel"): Decimal("120"),
        }
        assert all(row["unconverted"] == [] for key, row in rows.items() if key[1] != "Expenses:Fees")

    def test_an_amount_with_no_rate_is_named_beside_what_converted(self, tmp_path):
        _answer, rows = self._flow(_write(tmp_path, _EUR_HEAD + _EUR_MONTHS))
        fees = rows["2", "Expenses:Fees"]
        assert Decimal(fees["converted"]) == Decimal("3")
        assert fees["unconverted"] == ["5.00 CHF"]

    def test_only_the_asked_year_counts(self, tmp_path):
        ledger = _write(tmp_path, _EUR_HEAD + _EUR_MONTHS + (
            '2027-02-04 * "Train"\n  Expenses:Travel  10.00 EUR\n  Assets:Wise\n'
        ))
        _answer, rows = self._flow(ledger, 2027)
        assert [(key, Decimal(r["converted"])) for key, r in rows.items()] == [
            (("2", "Expenses:Travel"), Decimal("12")),
        ]

    def test_one_currency_runs_no_conversion_query(self, tmp_path):
        ledger = _write(tmp_path, _BALANCE_SHEET_LEDGER)
        with patch.object(LedgerReader, "query", autospec=True, side_effect=LedgerReader.query) as spy:
            answer = report(ledger, "cash-flow", 2025)
        assert spy.call_count == 1
        assert answer["operating_currency"] == "USD"
        assert all("converted" not in row for row in answer["results"])


@pytest.mark.parametrize("read, accounts", [
    (lambda ledger: account_statement(ledger, 2026, today=date(2026, 7, 1)), "accounts"),
    (lambda ledger: report(ledger, "balance-sheet", 2026), "results"),
], ids=["statement", "report"])
def test_shares_alone_have_no_currency_translation(tmp_path, read, accounts):
    # The purchase balances within beancount's tolerance, not exactly, and the
    # points have no cost: neither is an effect of exchange rates.
    ledger = _write(tmp_path, (
        'option "operating_currency" "USD"\n\n'
        "2026-01-01 open Assets:Bank\n2026-01-01 open Assets:Broker\n2026-01-01 open Assets:Points\n"
        "2026-01-01 open Equity:Opening\n\n"
        '2026-02-02 * "Buy"\n  Assets:Broker  1.234 VTI {101.37 USD}\n  Assets:Bank  -125.09 USD\n'
        '2026-02-03 * "Gift"\n  Assets:Points  10 PTS\n  Equity:Opening\n'
    ))
    answer = read(ledger)
    assert "translation" not in answer and "translation_unavailable" not in answer
    assert answer["rate_date"]
    points = next(r for r in answer[accounts] if r["account"] == "Assets:Points")
    assert points["unconverted"] == ["10 PTS"]


def test_a_ledger_holding_shares_carries_figures_at_cost(tmp_path):
    # A share count cannot be added to dollars, so a ticker needs the figures
    # as a second currency does (ISSUE-1540).
    ledger = _write(tmp_path, (
        'option "operating_currency" "USD"\n\n'
        "2026-01-01 open Assets:Bank\n2026-01-01 open Assets:Broker\n2026-01-01 open Income:Pay\n\n"
        '2026-02-01 * "Pay"\n  Assets:Bank  1000.00 USD\n  Income:Pay\n'
        '2026-02-02 * "Buy"\n  Assets:Broker  3 VTI {100.00 USD}\n  Assets:Bank\n'
        "2026-03-01 price VTI 150.00 USD\n"
    ))
    answer = account_statement(ledger, 2026, today=date(2026, 7, 1))
    assert _converted(answer) == {
        "Assets:Bank": Decimal("700"), "Assets:Broker": Decimal("300"), "Income:Pay": Decimal("-1000"),
    }
