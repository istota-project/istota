"""Transfers on the Transactions page (ISSUE-1348).

With no account selected the list held only Income and Expenses postings, so a
transfer a sync had booked was missing under its date and looked like a failed
booking. A ledger can now be set to list each such entry, as one row.
"""

from __future__ import annotations

import argparse
import io
import json
import time
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.lib.text_match import parse_query
from istota.money import config_store as cs
from istota.money.cli import UserContext
from istota.money.core.ledger import run_bean_check, search_transactions
from istota.money.routes import get_user_config, require_auth, router

API = "/istota/api/money"
KNOWN = ["household", "studio"]

HOUSEHOLD = '''2025-01-01 open Assets:Bank:Checking USD
2025-01-01 open Assets:Bank:Savings USD
2025-01-01 open Assets:Bank:Joint USD
2025-01-01 open Liabilities:Card USD
2025-01-01 open Equity:Transfers USD
2025-01-01 open Equity:Opening USD
2025-01-01 open Income:Salary USD
2025-01-01 open Expenses:Groceries USD
2025-12-30 * "Example Bank" "Old transfer"
  id: "old"
  Assets:Bank:Savings 10.00 USD
  Assets:Bank:Checking -10.00 USD
2026-01-05 * "Payroll" "January"
  id: "salary"
  Assets:Bank:Checking 5000.00 USD
  Income:Salary -5000.00 USD
2026-01-06 * "Market" "Food"
  id: "food"
  Assets:Bank:Checking -40.00 USD
  Expenses:Groceries 40.00 USD
2026-01-07 * "Example Bank" "To savings" #saving
  id: "savings"
  Assets:Bank:Savings 300.00 USD
  Assets:Bank:Checking -300.00 USD
2026-01-08 * "Card payment"
  id: "card"
  Liabilities:Card 120.00 USD
  Assets:Bank:Checking -120.00 USD
2026-01-09 * "Example Bank" "Split move"
  id: "three"
  Equity:Transfers -5.00 USD
  Assets:Bank:Savings 60.00 USD
  Assets:Bank:Joint -55.00 USD
2026-01-10 * "Example Bank" "Received"
  id: "received"
  Equity:Transfers -2500.00 USD
  Assets:Bank:Checking 2500.00 USD
2026-01-11 * "Equity only"
  Equity:Opening 1.00 USD
  Equity:Transfers -1.00 USD
2026-01-12 * "Twin"
  Assets:Bank:Savings 7.00 USD
  Assets:Bank:Checking -7.00 USD
2026-01-12 * "Twin"
  Assets:Bank:Savings 7.00 USD
  Assets:Bank:Checking -7.00 USD
'''

STUDIO = '''2026-01-01 open Assets:Bank USD
2026-01-01 open Equity:Draws USD
2026-02-01 * "Owner draw"
  id: "draw"
  Equity:Draws 100.00 USD
  Assets:Bank -100.00 USD
'''


@pytest.fixture
def ctx(tmp_path: Path) -> UserContext:
    db_path = tmp_path / "money" / "data" / "money.db"
    db_path.parent.mkdir(parents=True)
    cs.init_db(db_path)
    ledgers = []
    for name, text in (("household", HOUSEHOLD), ("studio", STUDIO)):
        path = tmp_path / f"{name}.beancount"
        path.write_text(text)
        assert run_bean_check(path) == (True, [])
        ledgers.append({"name": name, "path": path})
    return UserContext(data_dir=tmp_path / "money", ledgers=ledgers, db_path=db_path)


@pytest.fixture
def client(ctx: UserContext) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=API)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    return TestClient(app)


def _show(ctx: UserContext, ledger: str = "household", enabled: bool = True) -> None:
    cs.set_show_transfers(ctx.db_path, ledger, enabled, known_ledgers=KNOWN)


def _get(client: TestClient, **params) -> dict:
    resp = client.get(f"{API}/transactions", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _brief(rows: list[dict]) -> list[tuple]:
    return [(r["payee"] or r["narration"], r["account"], r["position"].strip()) for r in rows]


class TestList:
    def test_off_lists_income_and_expenses_and_says_transfers_are_hidden(self, client):
        body = _get(client)
        assert [r["id"] for r in body["transactions"]] == ["food", "salary"]
        assert not any("transfer" in r for r in body["transactions"])
        assert body["transfers_hidden"] is True

    def test_on_lists_each_transfer_once_by_the_posting_the_money_leaves(self, ctx, client):
        _show(ctx)
        body = _get(client, year=2026)
        assert _brief(body["transactions"]) == [
            ("Twin", "Assets:Bank:Checking", "-7.00 USD"),
            ("Twin", "Assets:Bank:Checking", "-7.00 USD"),
            ("Equity only", "Equity:Transfers", "-1.00 USD"),
            # The one Assets posting, though the money arrives there.
            ("Example Bank", "Assets:Bank:Checking", "2500.00 USD"),
            ("Example Bank", "Assets:Bank:Joint", "-55.00 USD"),
            ("Card payment", "Assets:Bank:Checking", "-120.00 USD"),
            ("Example Bank", "Assets:Bank:Checking", "-300.00 USD"),
            ("Market", "Expenses:Groceries", "40.00 USD"),
            ("Payroll", "Income:Salary", "-5000.00 USD"),
        ]
        assert [r.get("transfer", False) for r in body["transactions"]] == [True] * 7 + [False] * 2
        assert body["total"] == 9
        assert body["transfers_hidden"] is False
        assert not {"entry", "number"} & set(body["transactions"][0])

    def test_filters_and_paging_cover_the_added_rows(self, ctx, client):
        _show(ctx)
        ids = lambda **p: [r["id"] for r in _get(client, **p)["transactions"]]  # noqa: E731
        assert ids(filter="Example Bank", year=2026) == ["received", "three", "savings"]
        assert ids(filter="#saving") == ["savings"]
        assert ids(year=2025) == ["old"]
        page = _get(client, year=2026, page=3, per_page=4)
        assert (page["total"], [r["id"] for r in page["transactions"]]) == (9, ["salary"])

    @pytest.mark.parametrize("params", [
        {"account": "^Assets:Bank:Checking"}, {"exact_account": "Assets:Bank:Checking"},
    ])
    def test_an_account_selection_is_the_same_either_way(self, ctx, client, params):
        before = _get(client, **params)
        assert before["transfers_hidden"] is False
        _show(ctx)
        assert _get(client, **params) == before

    def test_it_is_per_ledger(self, ctx, client):
        _show(ctx, "studio")
        assert [r["id"] for r in _get(client, ledger="Studio")["transactions"]] == ["draw"]
        assert _get(client, ledger="household")["total"] == 2
        assert _get(client)["total"] == 2

    def test_an_added_row_expands_and_edits(self, ctx, client):
        _show(ctx)
        row = next(r for r in _get(client)["transactions"] if r["id"] == "card")
        postings = client.get(f"{API}/postings", params={
            k: row[k] for k in ("date", "payee", "narration", "account", "position")
        }).json()["postings"]
        assert {p["account"] for p in postings} == {"Liabilities:Card", "Assets:Bank:Checking"}
        resp = client.post(f"{API}/transactions/update", json={
            "id": "card", "old_account": row["account"], "old_position": row["position"],
            "new_account": "Assets:Bank:Joint",
        })
        assert resp.status_code == 200, resp.text
        row = next(r for r in _get(client)["transactions"] if r["id"] == "card")
        assert row["account"] == "Assets:Bank:Joint"

    def test_a_ledger_that_opens_nothing_else_lists_nothing(self, tmp_path):
        ledger = tmp_path / "empty.beancount"
        ledger.write_text("2026-01-01 open Assets:Bank\n")
        assert search_transactions(ledger, show_transfers=True) == []


class TestSetting:
    def test_a_new_file_reusing_a_settings_row_starts_with_it_off(self, ctx):
        _show(ctx, "studio")
        assert cs.shows_transfers(ctx.db_path, "Studio")
        cs.place_new_ledger(ctx.db_path, "studio", known_ledgers=["household"])
        assert not cs.shows_transfers(ctx.db_path, "studio")

    def test_it_keeps_the_order_and_survives_archiving(self, ctx):
        _show(ctx, "studio")
        assert [e["name"] for e in cs.order_ledgers(ctx.db_path, ctx.ledgers)] == KNOWN
        cs.archive_ledger(ctx.db_path, "studio", known_ledgers=KNOWN)
        assert cs.unarchive_ledger(ctx.db_path, "studio", known_ledgers=KNOWN)["show_transfers"]

    def test_saving_the_routes_keeps_it(self, ctx):
        _show(ctx)
        cs.replace_ledger_routes(
            ctx.db_path, [{"ledger": "household", "takes": "all"}], known_ledgers=KNOWN,
        )
        assert cs.shows_transfers(ctx.db_path, "household")

    def test_the_route_sets_it_and_answers_the_ledgers(self, ctx, client):
        url = f"{API}/config/ledgers/Studio/transfers"
        resp = client.put(url, json={"enabled": True})
        assert resp.status_code == 200
        assert {r["name"]: r["show_transfers"] for r in resp.json()["ledgers"]} == {
            "household": False, "studio": True,
        }
        client.put(url, json={"enabled": False})
        assert not cs.shows_transfers(ctx.db_path, "studio")
        assert client.put(url, json={"enabled": 1}).status_code == 400
        assert client.put(url, json={"enabled": True, "x": 1}).status_code == 400
        assert client.put(
            f"{API}/config/ledgers/nope/transfers", json={"enabled": True},
        ).status_code == 404

    def test_the_cli_sets_it_and_the_list_shows_it(self, ctx):
        from istota import cli_money

        def run(*argv: str) -> tuple[int, str, str]:
            parser = argparse.ArgumentParser()
            cli_money.add_subparser(parser.add_subparsers(dest="command", required=True))
            args = parser.parse_args(["money", "ledgers", *argv, "-u", "alice"])
            out, err = io.StringIO(), io.StringIO()
            with patch.object(cli_money, "_load_user_ctx", return_value=ctx), \
                    redirect_stdout(out), redirect_stderr(err):
                rc = cli_money.dispatch(args, None) or 0
            return rc, out.getvalue(), err.getvalue()

        rc, out, _err = run("transfers", "--name", "Studio", "--show")
        assert rc == 0 and "ledger name=studio show_transfers=on" in out
        rows = [json.loads(c) for c in run("list")[1].replace("}\n{", "}\x00{").split("\x00")]
        assert {r["name"]: r["show_transfers"] for r in rows} == {
            "household": False, "studio": True,
        }
        rc, out, _err = run("transfers", "--name", "studio", "--hide")
        assert rc == 0 and "show_transfers=off" in out
        assert not cs.shows_transfers(ctx.db_path, "studio")
        rc, _out, err = run("transfers", "--name", "nope", "--show")
        assert rc == 2 and "nope" in err

    def test_the_assistant_list_shows_it(self, ctx):
        from click.testing import CliRunner

        from istota.money.cli import Context, cli

        _show(ctx, "studio")
        obj = Context()
        obj.users["alice"] = ctx
        obj.activate_user("alice")
        result = CliRunner().invoke(cli, ["list"], obj=obj)
        shown = {r["name"]: r["show_transfers"] for r in json.loads(result.output)["ledgers"]}
        assert shown == {"household": False, "studio": True}


def test_global_search_reads_the_setting(ctx, monkeypatch):
    from istota.money import search

    monkeypatch.setattr(search, "resolve_module_user", lambda *_: ctx)

    class Search:
        deadline = time.monotonic() + 60

    def titles():
        result = search.search(Search, parse_query("savings"), "strict", 5, 0)
        return [(hit.title, hit.subtitle) for hit in result.hits]

    assert titles() == []
    _show(ctx)
    assert titles() == [("Example Bank", "Assets:Bank:Checking")]
