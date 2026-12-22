"""Tests for the /money/accounts route — particularly the
freshly-seeded-ledger case where ``open`` directives exist but no
postings, so the BQL aggregation alone returns zero rows.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money.cli import UserContext
from istota.money.routes import get_user_config, require_auth, router


def _seed_empty_ledger(path: Path) -> None:
    path.write_text(
        '2020-01-01 open Assets:Bank:Checking USD\n'
        '2020-01-01 open Expenses:Food USD\n'
        '2020-01-01 open Income:Salary USD\n'
        '2020-01-01 open Equity:Opening-Balances USD\n'
    )


def _seed_ledger_with_one_posting(path: Path) -> None:
    path.write_text(
        '2020-01-01 open Assets:Bank:Checking USD\n'
        '2020-01-01 open Expenses:Food USD\n'
        '2020-01-01 open Income:Salary USD\n'
        '2020-01-01 open Equity:Opening-Balances USD\n'
        '\n'
        '2024-06-01 * "Lunch"\n'
        '  Expenses:Food         12.50 USD\n'
        '  Assets:Bank:Checking\n'
    )


def _seed_balances(path: Path) -> None:
    path.write_text(
        '2020-01-01 open Assets:Bank:Checking USD\n'
        '2020-01-01 open Assets:Bank:Savings USD\n'
        '2020-01-01 open Expenses:Food USD\n'
        '2020-01-01 open Income:Salary USD\n'
        '2020-01-01 open Equity:Opening-Balances USD\n'
        '2027-06-01 open Assets:Bank:Later USD\n\n'
        '2025-01-02 * "Opening"\n'
        '  Assets:Bank:Checking  10000.00 USD\n'
        '  Assets:Bank:Savings     500.00 USD\n'
        '  Equity:Opening-Balances\n\n'
        '2025-05-01 * "Salary"\n'
        '  Assets:Bank:Checking   1.00 USD\n'
        '  Income:Salary\n\n'
        '2025-05-02 * "Fee"\n'
        '  Expenses:Food   1.00 USD\n'
        '  Assets:Bank:Checking\n\n'
        '2026-03-01 * "Lunch"\n'
        '  Expenses:Food  12.50 USD\n'
        '  Assets:Bank:Checking\n'
    )


@pytest.fixture
def make_client(tmp_path: Path):
    def _factory(seed_fn) -> TestClient:
        ledger_path = tmp_path / "main.beancount"
        seed_fn(ledger_path)
        ctx = UserContext(
            data_dir=tmp_path,
            ledgers=[{"name": "main", "path": ledger_path}],
            db_path=tmp_path / "money.db",
        )
        app = FastAPI()
        app.include_router(router, prefix="/api/money")
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx
        return TestClient(app)
    return _factory


class TestAccountsRoute:
    def test_freshly_seeded_ledger_returns_opened_accounts(self, make_client):
        client = make_client(_seed_empty_ledger)
        resp = client.get("/api/money/accounts")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        names = [r["account"] for r in data["accounts"]]
        assert "Assets:Bank:Checking" in names
        assert "Expenses:Food" in names
        assert "Income:Salary" in names
        assert "Equity:Opening-Balances" in names
        for row in data["accounts"]:
            assert row["sum(position)"] == ""

    def test_ledger_with_postings_keeps_balances_and_adds_unused(self, make_client):
        client = make_client(_seed_ledger_with_one_posting)
        resp = client.get("/api/money/accounts")
        assert resp.status_code == 200
        rows = {r["account"]: r["sum(position)"] for r in resp.json()["accounts"]}
        assert "Assets:Bank:Checking" in rows
        assert "Expenses:Food" in rows
        assert rows["Expenses:Food"]
        assert "Income:Salary" in rows
        assert rows["Income:Salary"] == ""

    def test_year_totals_lists_only_accounts_posted_to_that_year(self, make_client):
        # The taxes settings preview reads the year's postings alone.
        client = make_client(_seed_ledger_with_one_posting)
        resp = client.get("/api/money/accounts?year=2024&year_totals=true")
        assert resp.status_code == 200
        rows = {r["account"]: r["sum(position)"] for r in resp.json()["accounts"]}
        assert "Expenses:Food" in rows
        assert "Income:Salary" not in rows

    def test_year_lists_every_account_open_by_its_end(self, make_client):
        client = make_client(_seed_ledger_with_one_posting)
        resp = client.get("/api/money/accounts?year=2024")
        assert resp.status_code == 200
        rows = {r["account"]: r["sum(position)"] for r in resp.json()["accounts"]}
        assert rows["Income:Salary"] == ""
        assert "Equity:Opening-Balances" in rows

    def test_year_balance_sheet_accounts_show_the_balance(self, make_client):
        client = make_client(_seed_balances)
        rows = {
            r["account"]: r["sum(position)"]
            for r in client.get("/api/money/accounts?year=2026").json()["accounts"]
        }
        # A balance, not the year's -12.50 of movement.
        assert rows["Assets:Bank:Checking"].strip() == "9987.50 USD"
        # Untouched this year, still listed with its balance.
        assert rows["Assets:Bank:Savings"].strip() == "500.00 USD"
        assert rows["Equity:Opening-Balances"].strip() == "-10500.00 USD"
        # Income and expenses stay the year's total.
        assert rows["Expenses:Food"].strip() == "12.50 USD"
        assert rows["Income:Salary"] == ""
        # Opened after the year: not part of it.
        assert "Assets:Bank:Later" not in rows

    def test_current_year_balance_stops_at_the_users_today(self, make_client, monkeypatch):
        import datetime as dt

        from istota.money import routes

        seen = []

        def users_today(request, username):
            seen.append(username)
            return dt.date(2026, 3, 1)

        # The user's date, not the server's: by the server's clock the
        # posting below has already happened.
        monkeypatch.setattr(routes, "_resolve_today", users_today)

        def seed(path):
            path.write_text(
                '2026-01-01 open Assets:Bank USD\n'
                '2026-01-01 open Equity:Opening USD\n\n'
                '2026-03-02 * "Scheduled"\n'
                '  Assets:Bank  5.00 USD\n'
                '  Equity:Opening\n'
            )

        client = make_client(seed)
        rows = {
            r["account"]: r["sum(position)"]
            for r in client.get("/api/money/accounts?year=2026").json()["accounts"]
        }
        assert seen == ["alice"]
        assert rows["Assets:Bank"] == ""

    def test_year_out_of_range_is_refused(self, make_client):
        client = make_client(_seed_balances)
        assert client.get("/api/money/accounts?year=9999").status_code == 400

    def test_a_single_currency_answer_is_todays_plus_the_operating_currency(self, make_client):
        def seed(path):
            _seed_balances(path)
            path.write_text('option "operating_currency" "USD"\n' + path.read_text())

        client = make_client(seed)
        for query in ("?year=2026", ""):
            data = client.get(f"/api/money/accounts{query}").json()
            assert set(data) == {"status", "accounts", "operating_currency"}
            assert data["operating_currency"] == "USD"
            assert all(set(row) == {"account", "sum(position)"} for row in data["accounts"])

    def test_a_ledger_holding_another_currency_gets_converted_figures(self, make_client, monkeypatch):
        import datetime as dt

        from istota.money import routes

        monkeypatch.setattr(routes, "_resolve_today", lambda request, username: dt.date(2026, 7, 1))

        def seed(path):
            path.write_text(
                'option "operating_currency" "PLN"\n'
                '2026-01-01 open Assets:USD\n'
                '2026-01-01 open Income:Consulting\n'
                '2026-03-01 price USD 4.00 PLN\n'
                '2026-06-01 price USD 4.20 PLN\n'
                '2026-03-02 * "Paid"\n'
                '  Assets:USD          1000.00 USD\n'
                '  Income:Consulting  -1000.00 USD\n'
            )

        client = make_client(seed)
        for query, rate_date in (("?year=2026", "2026-07-01"), ("", "2026-07-01")):
            data = client.get(f"/api/money/accounts{query}").json()
            assert data["operating_currency"] == "PLN"
            assert data["rate_date"] == rate_date
            rows = {r["account"]: r for r in data["accounts"]}
            assert float(rows["Assets:USD"]["converted"]) == 4200
            assert rows["Assets:USD"]["unconverted"] == []
            assert float(data["translation"]) == -200
            assert data["translation_unavailable"] == []

    def test_results_sorted_by_account(self, make_client):
        client = make_client(_seed_empty_ledger)
        resp = client.get("/api/money/accounts")
        names = [r["account"] for r in resp.json()["accounts"]]
        assert names == sorted(names)


@pytest.mark.parametrize("route, module, name", [
    ("/accounts", "ledger", "account_statement"),
    ("/accounts?year=2026&year_totals=true", "ledger_reader", "read_ledger"),
    ("/transactions", "ledger", "search_transactions"),
    ("/postings?date=2026-01-01", "ledger_reader", "read_ledger"),
    ("/report/cash-flow", "ledger", "report"),
    ("/check", "ledger", "check"),
])
def test_a_ledger_read_leaves_the_event_loop_free(make_client, monkeypatch, route, module, name):
    # One parse on the loop stalls every other user's request.
    import asyncio
    import importlib

    on_loop = []

    def read(*args, **kwargs):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            on_loop.append(False)
        else:
            on_loop.append(True)
        raise ValueError("stop here")

    monkeypatch.setattr(importlib.import_module(f"istota.money.core.{module}"), name, read)
    client = make_client(_seed_empty_ledger)
    assert client.get(f"/api/money{route}").status_code == 500
    assert on_loop == [False]
