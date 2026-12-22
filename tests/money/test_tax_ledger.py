"""The tax ledger and the SE accounts it counts (ISSUE-1296).

The estimate used to read SE income from whichever ledger the header had
selected, with one global pair of patterns, so the household ledger's salary,
interest and groceries became self-employment income without a word. One
ledger now carries "use for tax calculations", and the settings page shows
which of its accounts the patterns count and which they leave out.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import config_store as cs
from istota.money.cli import UserContext
from istota.money.core import tax
from istota.money.core.models import TaxConfig
from istota.money.routes import get_user_config, require_auth, router

API = "/istota/api/money"

BUSINESS = '''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Consulting USD
2026-01-01 open Income:Consulting:Retainer USD
2026-01-01 open Income:Interest-Income USD
2026-01-01 open Income:Speaking USD
2026-01-01 open Expenses:Software USD
2026-01-01 open Expenses:Travel USD
2026-01-01 open Expenses:Unused USD
2026-02-01 * "Client"
  Income:Consulting -900 USD
  Assets:Bank 900 USD
2026-02-02 * "Retainer"
  Income:Consulting:Retainer -100 USD
  Assets:Bank 100 USD
2026-02-03 * "Interest"
  Income:Interest-Income -42 USD
  Assets:Bank 42 USD
2026-02-04 * "Talk"
  Income:Speaking -300 USD
  Assets:Bank 300 USD
2026-02-05 * "Editor"
  Expenses:Software 50 USD
  Assets:Bank -50 USD
2026-02-06 * "Train"
  Expenses:Travel 20 USD
  Assets:Bank -20 USD
'''

HOUSEHOLD = '''2026-01-01 open Assets:Bank USD
2026-01-01 open Income:Salary USD
2026-01-01 open Expenses:Groceries USD
2026-02-01 * "Payroll"
  Income:Salary -5000 USD
  Assets:Bank 5000 USD
2026-02-02 * "Market"
  Expenses:Groceries 400 USD
  Assets:Bank -400 USD
'''


def _db(tmp_path: Path) -> Path:
    db_path = tmp_path / "money.db"
    cs.init_db(db_path)
    return db_path


def _ledger(name: str) -> dict:
    return {"name": name, "path": Path(f"/x/{name}.beancount")}


class TestTaxLedgerFlag:
    KNOWN = ["household", "studio", "old"]

    def test_none_is_set_on_a_new_database(self, tmp_path):
        assert cs.get_tax_ledger(_db(tmp_path)) is None

    def test_setting_it_on_a_second_ledger_moves_it(self, tmp_path):
        db_path = _db(tmp_path)
        assert cs.set_tax_ledger(db_path, "Studio", known_ledgers=self.KNOWN) == "studio"
        assert cs.set_tax_ledger(db_path, "household", known_ledgers=self.KNOWN) == "household"
        assert cs.get_tax_ledger(db_path) == "household"
        with sqlite3.connect(db_path) as conn:
            flagged = conn.execute(
                "SELECT ledger FROM ledger_routes WHERE tax_ledger = 1",
            ).fetchall()
        assert flagged == [("household",)]

    def test_the_store_refuses_a_second_flag_written_directly(self, tmp_path):
        db_path = _db(tmp_path)
        cs.set_tax_ledger(db_path, "studio", known_ledgers=self.KNOWN)
        with sqlite3.connect(db_path) as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO ledger_routes(ledger, takes, tax_ledger) "
                "VALUES ('household', 'none', 1)",
            )

    def test_clearing_leaves_no_tax_ledger(self, tmp_path):
        db_path = _db(tmp_path)
        cs.set_tax_ledger(db_path, "studio", known_ledgers=self.KNOWN)
        assert cs.set_tax_ledger(db_path, None, known_ledgers=self.KNOWN) is None
        assert cs.get_tax_ledger(db_path) is None

    def test_an_unknown_ledger_is_refused(self, tmp_path):
        with pytest.raises(cs.UnknownLedgerError):
            cs.set_tax_ledger(_db(tmp_path), "nope", known_ledgers=self.KNOWN)

    def test_an_archived_ledger_is_refused(self, tmp_path):
        db_path = _db(tmp_path)
        cs.archive_ledger(db_path, "old", known_ledgers=self.KNOWN)
        with pytest.raises(ValueError, match="archived"):
            cs.set_tax_ledger(db_path, "old", known_ledgers=self.KNOWN)

    def test_archiving_the_tax_ledger_clears_the_flag(self, tmp_path):
        db_path = _db(tmp_path)
        cs.set_tax_ledger(db_path, "old", known_ledgers=self.KNOWN)
        cs.archive_ledger(db_path, "old", known_ledgers=self.KNOWN)
        assert cs.get_tax_ledger(db_path) is None
        cs.unarchive_ledger(db_path, "old", known_ledgers=self.KNOWN)
        assert cs.get_tax_ledger(db_path) is None

    def test_setting_it_keeps_the_ledger_order(self, tmp_path):
        db_path = _db(tmp_path)
        ledgers = [_ledger("alpha"), _ledger("beta"), _ledger("gamma")]
        cs.set_tax_ledger(db_path, "gamma", known_ledgers=["alpha", "beta", "gamma"])
        assert [e["name"] for e in cs.order_ledgers(db_path, ledgers)] == [
            "alpha", "beta", "gamma",
        ]

    def test_the_ledgers_view_marks_it(self, tmp_path):
        db_path = _db(tmp_path)
        ledgers = [_ledger("household"), _ledger("studio")]
        cs.set_tax_ledger(db_path, "studio", known_ledgers=["household", "studio"])
        view = {row["name"]: row["tax_ledger"] for row in cs.ledgers_view(db_path, ledgers)}
        assert view == {"household": False, "studio": True}

    def test_the_ledgers_view_shows_a_cutover_kept_while_it_takes_nothing(self, tmp_path):
        db_path = _db(tmp_path)
        known = ["household", "studio"]
        ledgers = [_ledger("household"), _ledger("studio")]
        cs.replace_ledger_routes(
            db_path, [{"ledger": "studio", "takes": "all", "books_from": "2026-12-01"}],
            known_ledgers=known,
        )
        cs.replace_ledger_routes(
            db_path, [{"ledger": "household", "takes": "all"}], known_ledgers=known,
        )
        view = {row["name"]: row for row in cs.ledgers_view(db_path, ledgers)}
        assert view["studio"]["takes"] == "none"
        assert view["studio"]["books_from"] == "2026-12-01"
        assert view["household"]["books_from"] is None


class TestSeedTaxLedger:
    def test_an_existing_user_gets_the_first_ledger_so_the_estimate_is_unchanged(self, tmp_path):
        db_path = _db(tmp_path)
        cs.set_ledger_order(db_path, ["studio", "household"],
                            known_ledgers=["studio", "household"])
        ordered = cs.order_ledgers(db_path, [_ledger("household"), _ledger("studio")])
        assert cs.seed_tax_ledger(db_path, ordered) == "studio"
        assert cs.get_tax_ledger(db_path) == "studio"

    def test_an_archived_first_entry_is_skipped(self, tmp_path):
        db_path = _db(tmp_path)
        known = ["alpha", "beta"]
        cs.archive_ledger(db_path, "alpha", known_ledgers=known)
        ordered = cs.order_ledgers(db_path, [_ledger("alpha"), _ledger("beta")])
        assert cs.seed_tax_ledger(db_path, ordered) == "beta"

    def test_it_runs_once_so_a_cleared_flag_stays_cleared(self, tmp_path):
        db_path = _db(tmp_path)
        ordered = [_ledger("alpha"), _ledger("beta")]
        cs.seed_tax_ledger(db_path, ordered)
        cs.set_tax_ledger(db_path, None, known_ledgers=["alpha", "beta"])
        assert cs.seed_tax_ledger(db_path, ordered) is None
        assert cs.get_tax_ledger(db_path) is None

    def test_with_no_ledger_it_waits_for_one(self, tmp_path):
        db_path = _db(tmp_path)
        assert cs.seed_tax_ledger(db_path, []) is None
        assert cs.seed_tax_ledger(db_path, [_ledger("main")]) == "main"

    def test_it_keeps_a_flag_already_set(self, tmp_path):
        db_path = _db(tmp_path)
        cs.set_tax_ledger(db_path, "beta", known_ledgers=["alpha", "beta"])
        assert cs.seed_tax_ledger(db_path, [_ledger("alpha"), _ledger("beta")]) == "beta"


class TestAccountPatterns:
    @pytest.mark.parametrize("account", [
        "Income:Consulting", "Income:Interest-Income", "Expenses:Meals-50.Percent",
    ])
    def test_a_picked_account_round_trips(self, account):
        for subtree in (False, True):
            pattern = tax.se_account_pattern(account, subtree=subtree)
            cs.validate_tax_patterns("se_income", [pattern])
            assert tax.parse_se_account_pattern(pattern) == (account, subtree)

    def test_a_hand_written_pattern_is_not_a_picked_account(self):
        assert tax.parse_se_account_pattern("Income") is None
        assert tax.parse_se_account_pattern("Income:Consulting|Interest") is None

    def test_exact_and_subtree_match_as_the_ledger_query_does(self):
        exact = tax.se_account_pattern("Income:Consulting", subtree=False)
        subtree = tax.se_account_pattern("Income:Consulting", subtree=True)
        assert tax.pattern_matches(exact, "Income:Consulting")
        assert not tax.pattern_matches(exact, "Income:Consulting:Retainer")
        assert not tax.pattern_matches(exact, "Income:ConsultingX")
        assert tax.pattern_matches(subtree, "Income:Consulting:Retainer")
        assert not tax.pattern_matches(subtree, "Income:ConsultingX")
        # BQL's ~ ignores case; a hand-written pattern keeps that reading.
        assert tax.pattern_matches("income", "Income:Interest-Income")


def _config(se_income: list[str], se_expense: list[str]) -> TaxConfig:
    return TaxConfig(
        tax_year=2026, se_income_accounts=se_income, se_expense_accounts=se_expense,
    )


PICKED = _config(
    [tax.se_account_pattern("Income:Consulting", subtree=True),
     tax.se_account_pattern("Income:Speaking", subtree=False)],
    [tax.se_account_pattern("Expenses:Software", subtree=False)],
)


class TestSeAccountsView:
    def test_patterns_list_what_they_match_and_the_rest_is_not_counted(self, tmp_path):
        ledger = tmp_path / "studio.beancount"
        ledger.write_text(BUSINESS)
        view = tax.se_accounts_view(ledger, PICKED, 2026)

        by_pattern = {p["pattern"]: p for p in view["patterns"]["se_income"]}
        consulting = by_pattern[PICKED.se_income_accounts[0]]
        assert consulting["account"] == "Income:Consulting"
        assert consulting["subtree"] is True
        assert [a["account"] for a in consulting["accounts"]] == [
            "Income:Consulting", "Income:Consulting:Retainer",
        ]
        assert consulting["amount"] == 1000
        assert by_pattern[PICKED.se_income_accounts[1]]["amount"] == 300

        assert [(a["account"], a["amount"]) for a in view["uncounted"]] == [
            ("Expenses:Travel", 20), ("Income:Interest-Income", 42),
        ]
        accounts = {a["account"]: a for a in view["accounts"]}
        assert accounts["Expenses:Unused"]["amount"] == 0
        assert accounts["Expenses:Unused"]["counted_as"] == []
        assert accounts["Income:Consulting:Retainer"]["counted_as"] == ["se_income"]
        assert accounts["Expenses:Software"]["counted_as"] == ["se_expense"]

    def test_the_picked_patterns_count_exactly_the_picked_accounts(self, tmp_path):
        ledger = tmp_path / "studio.beancount"
        ledger.write_text(BUSINESS)
        assert tax.query_se_income(ledger, PICKED, 12) == 1000 + 300 - 50

    def test_a_catch_all_pattern_shows_interest_among_its_matches(self, tmp_path):
        ledger = tmp_path / "studio.beancount"
        ledger.write_text(BUSINESS)
        view = tax.se_accounts_view(ledger, _config(["Income"], ["Expenses"]), 2026)
        matched = [a["account"] for a in view["patterns"]["se_income"][0]["accounts"]]
        assert "Income:Interest-Income" in matched
        assert view["uncounted"] == []


@pytest.fixture
def ctx(tmp_path: Path) -> UserContext:
    data_dir = tmp_path / "money"
    db_path = data_dir / "data" / "money.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    cs.init_db(db_path)
    household = tmp_path / "household.beancount"
    household.write_text(HOUSEHOLD)
    business = tmp_path / "studio.beancount"
    business.write_text(BUSINESS)
    # Household first: the header's default, and what the estimate used to read.
    ledgers = [
        {"name": "household", "path": household},
        {"name": "studio", "path": business},
    ]
    cs.set_ledger_order(db_path, ["household", "studio"], known_ledgers=["household", "studio"])
    cs.save_tax(db_path, PICKED)
    return UserContext(data_dir=data_dir, ledgers=ledgers, db_path=db_path)


@pytest.fixture
def client(ctx: UserContext, monkeypatch) -> TestClient:
    from istota.money import routes

    monkeypatch.setattr(routes, "_resolve_today", lambda *_: date(2026, 10, 30))
    app = FastAPI()
    app.include_router(router, prefix=API)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    return TestClient(app)


ESTIMATE = f"{API}/tax/estimate?year=2026&quarter=4"


class TestEstimateReadsTheTaxLedger:
    def test_se_income_comes_from_the_tax_ledger_not_the_first(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        body = client.get(ESTIMATE).json()
        assert body["se_income_ytd"] == 1250
        assert body["se_income_ledger"] == "studio"
        assert body["se_income_available"] is True

    def test_a_ledger_parameter_naming_another_ledger_is_refused(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        refused = client.get(ESTIMATE + "&ledger=household")
        assert refused.status_code == 400
        assert "studio" in refused.json()["error"]
        assert client.get(ESTIMATE + "&ledger=Studio").status_code == 200

    def test_the_recalculate_post_reads_it_too(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        body = client.post(f"{API}/tax/estimate", json={"year": 2026, "quarter": 4}).json()
        assert body["se_income_ytd"] == 1250

    def test_with_no_tax_ledger_se_income_is_unavailable_and_nothing_is_queried(
        self, ctx, client, monkeypatch,
    ):
        def refuse(*_a, **_k):
            raise AssertionError("no ledger should be queried")

        monkeypatch.setattr(tax, "query_se_income", refuse)
        monkeypatch.setattr(tax, "se_accounts_view", refuse)
        body = client.get(ESTIMATE).json()
        assert body["status"] == "ok"
        assert body["se_income_available"] is False
        assert body["se_income_unavailable_reason"] == "no_tax_ledger"
        assert body["se_income_ledger"] is None
        assert body["se_income_ytd"] == 0

    def test_a_tax_ledger_whose_file_is_gone_is_unavailable(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        ctx.ledgers = ctx.ledgers[:1]
        body = client.get(ESTIMATE).json()
        assert body["se_income_available"] is False
        assert body["se_income_unavailable_reason"] == "tax_ledger_missing"
        assert body["se_income_ledger"] == "studio"

    def test_a_failed_query_is_an_error_not_zero_income(self, ctx, client, monkeypatch):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])

        def broken(*_a, **_k):
            raise RuntimeError("bean-query exited 1")

        monkeypatch.setattr(tax, "query_se_income", broken)
        response = client.get(ESTIMATE)
        assert response.status_code == 502
        assert response.json()["status"] == "error"
        assert "studio" in response.json()["error"]

    def test_the_estimate_lists_the_uncounted_accounts(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        body = client.get(ESTIMATE).json()
        assert [a["account"] for a in body["se_accounts_uncounted"]] == [
            "Expenses:Travel", "Income:Interest-Income",
        ]


class TestCli:
    @pytest.fixture
    def run(self, ctx):
        import argparse
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch

        from istota import cli_money

        def run(argv: list[str]) -> tuple[int, str, str]:
            parser = argparse.ArgumentParser()
            sub = parser.add_subparsers(dest="command", required=True)
            cli_money.add_subparser(sub)
            args = parser.parse_args(argv)
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cli_money, "_load_user_ctx", return_value=ctx), \
                    redirect_stdout(out), redirect_stderr(err):
                rc = cli_money.dispatch(args, None) or 0
            return rc, out.getvalue(), err.getvalue()

        return run

    def test_ledgers_tax_sets_and_clears_it_and_list_shows_it(self, ctx, run):
        import json

        assert run(["money", "ledgers", "tax", "-u", "alice", "--name", "studio"])[0] == 0
        assert cs.get_tax_ledger(ctx.db_path) == "studio"
        _rc, out, _err = run(["money", "ledgers", "list", "-u", "alice"])
        rows = [json.loads(chunk) for chunk in out.replace("}\n{", "}\x00{").split("\x00")]
        assert {r["name"]: r["tax_ledger"] for r in rows} == {"household": False, "studio": True}
        assert run(["money", "ledgers", "tax", "-u", "alice", "--clear"])[0] == 0
        assert cs.get_tax_ledger(ctx.db_path) is None
        rc, _out, err = run(["money", "ledgers", "tax", "-u", "alice", "--name", "nope"])
        assert rc == 2 and "nope" in err

    def test_tax_accounts_prints_patterns_matches_and_the_uncounted(self, ctx, run):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        rc, out, _err = run(["money", "tax", "accounts", "-u", "alice", "--year", "2026"])
        assert rc == 0
        assert "Tax ledger: studio, 2026" in out
        assert "    Income:Consulting:Retainer  100.00" in out
        uncounted = out.split("Not counted")[1]
        assert "Income:Interest-Income  42.00" in uncounted
        assert "Expenses:Travel  20.00" in uncounted
        assert "Income:Salary" not in out

    def test_tax_accounts_without_a_tax_ledger_says_how_to_set_one(self, run):
        rc, _out, err = run(["money", "tax", "accounts", "-u", "alice"])
        assert rc == 2
        assert "ledgers tax --name" in err


class TestTaxRoutes:
    def test_the_ledger_detail_toggle_moves_the_flag(self, ctx, client):
        on = client.put(f"{API}/config/ledgers/household/tax", json={"enabled": True})
        assert on.status_code == 200
        assert cs.get_tax_ledger(ctx.db_path) == "household"
        client.put(f"{API}/config/ledgers/studio/tax", json={"enabled": True})
        view = {row["name"]: row["tax_ledger"] for row in on.json()["ledgers"]}
        assert view == {"household": True, "studio": False}
        assert cs.get_tax_ledger(ctx.db_path) == "studio"
        # Turning it off on a ledger that does not hold it changes nothing.
        client.put(f"{API}/config/ledgers/household/tax", json={"enabled": False})
        assert cs.get_tax_ledger(ctx.db_path) == "studio"
        client.put(f"{API}/config/ledgers/studio/tax", json={"enabled": False})
        assert cs.get_tax_ledger(ctx.db_path) is None

    def test_the_toggle_refuses_a_bad_body_and_an_unknown_ledger(self, client):
        assert client.put(f"{API}/config/ledgers/studio/tax", json={"enabled": "yes"}).status_code == 400
        assert client.put(f"{API}/config/ledgers/nope/tax", json={"enabled": True}).status_code == 404

    def test_the_accounts_view_reads_the_tax_ledger(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        body = client.get(f"{API}/config/tax/accounts?year=2026").json()
        assert body["ledger"] == "studio"
        assert [a["account"] for a in body["uncounted"]] == [
            "Expenses:Travel", "Income:Interest-Income",
        ]
        assert "Income:Salary" not in {a["account"] for a in body["accounts"]}

    def test_the_accounts_view_without_a_tax_ledger(self, client):
        body = client.get(f"{API}/config/tax/accounts?year=2026").json()
        assert body["status"] == "ok"
        assert body["ledger"] is None
        assert body["reason"] == "no_tax_ledger"


class TestReviewFollowUps:
    def test_a_seeded_database_takes_no_write_lock(self, tmp_path):
        db_path = _db(tmp_path)
        cs.seed_tax_ledger(db_path, [_ledger("alpha")])
        blocker = sqlite3.connect(db_path, timeout=0)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            assert cs.seed_tax_ledger(db_path, [_ledger("alpha")]) == "alpha"
        finally:
            blocker.rollback()
            blocker.close()

    def test_the_accounts_view_without_tax_config_counts_nothing(self, tmp_path, monkeypatch):
        from istota.money import routes

        data_dir = tmp_path / "money"
        db_path = data_dir / "data" / "money.db"
        db_path.parent.mkdir(parents=True)
        cs.init_db(db_path)
        ledger = tmp_path / "studio.beancount"
        ledger.write_text(BUSINESS)
        ctx = UserContext(
            data_dir=data_dir, ledgers=[{"name": "studio", "path": ledger}], db_path=db_path,
        )
        cs.set_tax_ledger(db_path, "studio", known_ledgers=["studio"])
        monkeypatch.setattr(routes, "_load_tax_config", lambda *_: None)
        app = FastAPI()
        app.include_router(router, prefix=API)
        app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
        app.dependency_overrides[get_user_config] = lambda: ctx
        body = TestClient(app).get(f"{API}/config/tax/accounts?year=2026").json()
        assert body["patterns"] == {"se_income": [], "se_expense": []}
        assert all(a["counted_as"] == [] for a in body["accounts"])

    def test_the_accounts_view_defaults_to_the_configured_tax_year(self, ctx, client):
        cs.set_tax_ledger(ctx.db_path, "studio", known_ledgers=["household", "studio"])
        assert client.get(f"{API}/config/tax/accounts").json()["year"] == PICKED.tax_year

    @pytest.mark.parametrize("tax_ledger, reported", [("studio", True), ("household", False)])
    def test_a_rename_reports_tax_patterns_only_in_the_tax_ledger(self, ctx, tax_ledger, reported):
        from istota.money import account_rename

        cs.set_tax_ledger(ctx.db_path, tax_ledger, known_ledgers=["household", "studio"])
        result = account_rename.rename_account(
            ctx.db_path, ctx.ledgers, "studio", "Income:Speaking", "Income:Talks", dry_run=True,
        )
        assert bool(result["tax_patterns"]) is reported
