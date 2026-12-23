"""The money tutorial is exact: its statement, its rule and its figures.

The statement is read out of `docs/tutorials/track-spending.md` and taken
through the page's steps over HTTP, on a money workspace seeded the way a new
user's is. The figures asserted here are looked up in the page too, so a
changed row, a changed figure and a changed importer each fail.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money import config_store
from istota.money._migrate import seed_default_ledger
from istota.money.cli import UserContext
from istota.money.core.importers.standard_csv import parse_standard_csv_text
from istota.money.db import init_db
from istota.money.routes import get_user_config, require_auth, router
from istota.money.workspace import synthesize_user_context

PAGE = Path(__file__).resolve().parent.parent / "docs" / "tutorials" / "track-spending.md"
API = "/api/money"
SOURCE = "standard-csv"
ACCOUNT = "Everyday account"
BOOKS_TO = "Assets:Checking"


def page_text() -> str:
    return PAGE.read_text(encoding="utf-8")


def statement() -> str:
    blocks = re.findall(r"^```csv\n(.*?)^```", page_text(), re.M | re.S)
    assert len(blocks) == 1, "the lesson has one statement to copy"
    return blocks[0]


@pytest.fixture
def ctx(tmp_path, monkeypatch) -> UserContext:
    monkeypatch.delenv("ISTOTA_MONEY_SKIP_DEFAULT_SEED", raising=False)
    made = synthesize_user_context(tmp_path / "workspace")
    config_store.init_db(made.db_path)
    init_db(made.db_path)
    assert seed_default_ledger(made) is not None
    return made


@pytest.fixture
def client(ctx) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=API)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: ctx
    app.state.istota_config = None
    return TestClient(app)


def on_page(pattern: str) -> str:
    """The one value the page gives where `pattern` has its group."""
    found = re.findall(pattern, page_text())
    assert len(found) == 1, (pattern, found)
    return found[0]


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def upload(client):
    return ok(client.post(
        f"{API}/transactions/import",
        files={"file": ("march.csv", statement().encode(), "text/csv")},
    ))


def test_the_statement_reads_without_a_rejected_row():
    parsed = parse_standard_csv_text(statement())
    assert parsed.errors == []
    assert parsed.ignored_columns == []
    assert len(parsed.rows) == 10
    assert {row.account_name for row in parsed.rows} == {ACCOUNT}


def shown(amount: str) -> str:
    """A line of the page's table of figures, as the page writes it."""
    return f"| {amount} USD |"


def report(client) -> dict[str, Decimal]:
    """The four figures of the income statement for 2026."""
    rows = ok(client.get(f"{API}/accounts", params={"year": 2026}))["accounts"]
    figures = {
        row["account"]: Decimal(row["sum(position)"].split()[0].replace(",", ""))
        for row in rows if row["sum(position)"].strip()
    }
    income = -sum(v for k, v in figures.items() if k.startswith("Income:"))
    expenses = sum(v for k, v in figures.items() if k.startswith("Expenses:"))
    return {
        "income": income, "expenses": expenses, "net": income - expenses,
        "groceries": figures.get("Expenses:Food:Groceries", Decimal(0)),
    }


def test_the_lesson_ends_at_the_figures_on_the_page(ctx, client):
    page = page_text()

    label = on_page(r"type `\w+` and choose \*\*([^*]+)\*\*")
    shop = on_page(r"leave \*\*Contains\*\* and write `([^`]+)`")
    groceries = next(
        c for c in config_store.list_categories(ctx.db_path) if c["label"] == label
    )
    ok(client.post(f"{API}/config/transaction-rules", json={
        "source": "",
        "conditions": [{"field": "description", "op": "contains", "value": shop}],
        "actions": [{"type": "category", "category_id": groceries["id"]}],
    }))

    staged = upload(client)
    assert [(a["source_account"], a["rows"]) for a in staged["preview"]["unmapped_accounts"]] == [
        (ACCOUNT, 10),
    ]
    open_accounts = {r["account"] for r in ok(client.get(f"{API}/accounts"))["accounts"]}
    assert BOOKS_TO in open_accounts
    assert f"`{BOOKS_TO}`" in page and "**Account in main**" in page
    ok(client.post(f"{API}/config/import-accounts", json={
        "source": SOURCE, "source_account": ACCOUNT, "enabled": True,
        "ledgers": {"main": BOOKS_TO},
    }))

    batch = staged["batch_id"]
    preview = ok(client.get(f"{API}/transactions/import/{batch}"))["preview"]
    assert (preview["counts"]["new"], preview["counts"]["parse_errors"]) == (10, 0)
    assert int(on_page(r"- \*\*New\*\* is (\d+)\.")) == 10
    methods = [
        (row["description"], row["classification"]["class_method"]) for row in preview["rows"]
    ]
    assert methods.count(("PUDDLEWICK GROCER", "rule")) == 4
    assert [m for _, m in methods].count("none") == 6

    result = ok(client.post(f"{API}/transactions/import/{batch}/commit", json={}))["result"]
    assert (result["inserted"], result["uncategorized"]) == (10, 6)
    assert result["booking"]["failed"] == {}

    figures = {
        "income": Decimal("2400"), "expenses": Decimal("1250"),
        "net": Decimal("1150"), "groceries": Decimal("200"),
    }
    assert report(client) == figures
    for name, line in (("income", "| Income "), ("expenses", "| Expenses "),
                       ("net", "| Net income "), ("groceries", "| Groceries, ")):
        assert line in page
        row = next(r for r in page.splitlines() if r.startswith(line))
        assert row.endswith(shown(f"{figures[name]:,.2f}")), row

    again = upload(client)["preview"]
    assert again["previously_imported_at"]
    assert (again["counts"]["new"], again["counts"]["already_imported"]) == (0, 10)
    assert on_page(r"\*\*New\*\* at (\d+) and") == "0"
    assert on_page(r"\*\*Already imported\*\* at (\d+)") == "10"
    assert again["rows"] == []
    assert report(client) == figures

    ok(client.delete(f"{API}/transactions/import/{batch}"))
    assert set(report(client).values()) == {Decimal(0)}
