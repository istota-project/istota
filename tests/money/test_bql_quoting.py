"""Values holding quotes reach bean-query intact, and never as query text (ISSUE-1267)."""

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from istota.money.cli import UserContext
from istota.money.core.ledger import search_transactions
from istota.money.routes import get_user_config, require_auth, router


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "main.beancount"
    path.write_text(
        "2024-01-01 open Assets:Bank\n"
        "2024-01-01 open Expenses:Food\n\n"
        '2024-02-01 * "Joe\'s Diner" "Lunch"\n'
        '  id: "joes"\n'
        "  Expenses:Food   10.00 USD\n"
        "  Assets:Bank\n\n"
        '2024-02-02 * "The \\"Best\\" Cafe" "Coffee"\n'
        '  id: "best"\n'
        "  Expenses:Food   3.00 USD\n"
        "  Assets:Bank\n\n"
        '2024-02-03 * "Al\'s \\"Grill\\"" "Dinner"\n'
        '  id: "grill"\n'
        "  Expenses:Food   20.00 USD\n"
        "  Assets:Bank\n"
    )
    return path


@pytest.fixture
def client(ledger: Path):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: {"username": "alice"}
    app.dependency_overrides[get_user_config] = lambda: UserContext(
        data_dir=ledger.parent, ledgers=[{"name": "main", "path": ledger}],
    )
    with TestClient(app) as client:
        yield client


@pytest.mark.parametrize("text,ids", [
    ("Joe's", {"joes"}),
    ('"Best"', {"best"}),
    ('Al\'s "Grill"', {"grill"}),
    ('s \\"G', {"grill"}),
])
def test_transactions_filter_matches_text_holding_quotes(client, text, ids):
    rows = client.get("/transactions", params={"filter": text}).json()
    assert {r["id"] for r in rows["transactions"]} == ids


@pytest.mark.parametrize("payee,narration", [
    ("Joe's Diner", "Lunch"),
    ('The "Best" Cafe', "Coffee"),
    ('Al\'s "Grill"', "Dinner"),
])
def test_postings_find_a_payee_holding_quotes(client, payee, narration):
    date = {"Lunch": "2024-02-01", "Coffee": "2024-02-02", "Dinner": "2024-02-03"}[narration]
    body = client.get("/postings", params={"date": date, "payee": payee, "narration": narration}).json()
    assert body["status"] == "ok"
    assert {p["account"] for p in body["postings"]} == {"Expenses:Food", "Assets:Bank"}


def test_postings_payee_equality_stays_exact(client):
    body = client.get("/postings", params={"date": "2024-02-03", "payee": 'al\'s "grill"'}).json()
    assert body == {"status": "ok", "postings": []}
    body = client.get("/postings", params={"date": "2024-02-03", "payee": 'Al\'s "Grill'}).json()
    assert body == {"status": "ok", "postings": []}


def test_postings_date_is_a_date_not_query_text(client):
    response = client.get("/postings", params={"date": "2024-02-01 OR TRUE"})
    assert response.status_code == 400
    assert response.json() == {"status": "error", "error": "invalid date"}


@pytest.mark.parametrize("text", [
    "zzz' OR payee ~ '",
    'zzz" OR payee ~ "',
    "zzz' OR payee ~ '' OR \"a\" ~ \"a",
    'zzz\\" OR payee ~ "',
    "#zzz' OR payee ~ '",
    "#zzz\" OR 'a' ~ 'a",
])
def test_a_value_cannot_close_its_literal(ledger, text):
    # An injected `OR payee ~ ''` would match every row.
    assert search_transactions(ledger, text) == []


def test_tag_filter_with_both_quotes_matches_nothing(ledger):
    assert search_transactions(ledger, "#a'b\"c") == []


@pytest.mark.parametrize("pattern,subject", [
    ('Al\'s "Grill"', 'Al\'s "Grill"'),
    ('Al\'s \\"Grill\\"', 'Al\'s "Grill"'),
    ('[\'"]x', '"x'),
    ('\\\\"\'', '\\"\''),
])
def test_bql_regex_keeps_the_pattern_meaning(pattern, subject):
    from istota.money.core.ledger import bql_regex, bql_string

    literal = bql_regex(pattern)
    delimiter, body = literal[0], literal[1:-1]
    assert literal[-1] == delimiter and delimiter not in body
    assert re.search(body, subject)
    assert re.search(body, "unrelated") is None
    assert bql_string("Joe's") == '"Joe\'s"'
    with pytest.raises(ValueError):
        bql_string("a'b\"c")
