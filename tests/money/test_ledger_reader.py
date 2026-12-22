"""One parse per page, and a cache no writer has to clear."""

import os
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

import pytest

from istota.money.core import ledger_reader
from istota.money.core.ledger import account_statement, run_bean_query, search_transactions
from istota.money.core.ledger_reader import read_ledger

ALL = "SELECT account, sum(position) GROUP BY account ORDER BY account"
TODAY = date(2026, 12, 22)

LEDGER = (
    'option "operating_currency" "USD"\n'
    "2020-01-01 open Assets:Bank\n2020-01-01 open Expenses:Food\n"
    "2020-01-01 open Expenses:Empty\n2026-01-01 price EUR 1.10 USD\n"
    '2026-02-01 * "Café, \\"Zażółć\\"" "two\nlines" #trip\n  id: "a1"\n'
    "  Expenses:Food  3.00 EUR\n  Assets:Bank\n"
)


@pytest.fixture(autouse=True)
def children(monkeypatch):
    """The children started, with an empty cache."""
    ledger_reader.clear_cache()
    started = []
    popen = subprocess.Popen

    def track(*args, **kwargs):
        child = popen(*args, **kwargs)
        started.append(child)
        return child

    monkeypatch.setattr(ledger_reader.subprocess, "Popen", track)
    yield started
    assert all(child.returncode is not None for child in started)
    ledger_reader.clear_cache()


def _settled(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def no_settling(monkeypatch, tmp_path):
    """The guard without its wait for a just-written file to settle."""
    guard = tmp_path / "guard" / "bean_guard.py"
    source = ledger_reader._BEAN_GUARD.read_text(encoding="utf-8")
    assert "SETTLED_NS = 2_000_000_000" in source
    _settled(guard, source.replace("SETTLED_NS = 2_000_000_000", "SETTLED_NS = 0"))
    monkeypatch.setattr(ledger_reader, "_BEAN_GUARD", guard)


def _query(path, bql=ALL):
    with read_ledger(path) as reader:
        return reader.query(bql)


def test_the_reader_answers_as_bean_query_does(tmp_path):
    ledger = _settled(tmp_path / "main.beancount", LEDGER)
    for bql in (ALL, "SELECT date, payee, narration, position, tags, entry_meta('id') AS id",
                "SELECT account WHERE account = 'None'", "BALANCES"):
        assert _query(ledger, bql) == run_bean_query(ledger, bql)


def test_a_statement_with_another_currency_parses_once(tmp_path, children):
    ledger = _settled(tmp_path / "main.beancount", LEDGER)
    answer = account_statement(ledger, 2026, today=TODAY)
    assert len(children) == 1
    rows = {r["account"]: r for r in answer["accounts"]}
    assert float(rows["Expenses:Food"]["converted"]) == pytest.approx(3.3)
    assert rows["Expenses:Empty"]["sum(position)"] == ""


def test_an_unchanged_ledger_is_answered_from_memory(tmp_path, children, no_settling):
    ledger = _settled(tmp_path / "main.beancount", LEDGER)
    first = account_statement(ledger, 2026, today=TODAY)
    assert account_statement(ledger, 2026, today=TODAY) == first
    # A caller's own changes to its rows stay its own.
    rows = search_transactions(ledger, year=2026)
    rows[0]["tags"].append("mine")
    assert search_transactions(ledger, year=2026)[0]["tags"] == ["trip"]
    assert len(children) == 2


def test_an_edit_by_anyone_is_seen_at_once(tmp_path, children, no_settling):
    ledger = _settled(tmp_path / "main.beancount", 'include "sub/food.beancount"\n')
    included = _settled(tmp_path / "sub" / "food.beancount", LEDGER)
    _query(ledger)
    before = included.stat()
    # The same size and mtime: ctime still gives it away.
    included.write_text(LEDGER.replace("3.00 EUR", "4.00 EUR"), encoding="utf-8")
    os.utime(included, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert included.stat().st_size == before.st_size
    assert "4.00 EUR" in str(_query(ledger))
    included.unlink()
    assert _query(ledger) == []
    assert len(children) == 3


def test_a_file_still_settling_is_not_kept(tmp_path, children):
    ledger = _settled(tmp_path / "main.beancount", LEDGER)
    _query(ledger)
    _query(ledger)
    assert len(children) == 2


@pytest.mark.parametrize("line", ['include "parts/*.beancount"', 'include "later.beancount"'])
def test_a_ledger_whose_files_can_grow_is_not_kept(tmp_path, children, no_settling, line):
    _settled(tmp_path / "parts" / "a.beancount", "2020-01-01 open Assets:A\n")
    ledger = _settled(tmp_path / "main.beancount", f"{line}\n{LEDGER}")
    _query(ledger)
    _query(ledger)
    assert len(children) == 2


def test_the_cache_is_bounded(tmp_path, monkeypatch, no_settling):
    monkeypatch.setattr(ledger_reader, "MAX_CACHE_CHARS", 600)
    ledger = _settled(tmp_path / "main.beancount", LEDGER)
    for n in range(20):
        _query(ledger, f"SELECT account, {n} AS n")
        assert ledger_reader._cache_chars <= 600
    assert ledger_reader._cache_chars == sum(len(t) for _, t in ledger_reader._cache.values()) > 0


def test_refusals_and_bad_queries_are_errors(tmp_path):
    ledger = _settled(tmp_path / "main.beancount", 'plugin "evil"\n')
    with pytest.raises(ValueError, match="only beancount's own plugins"):
        _query(ledger)
    good = _settled(tmp_path / "good.beancount", LEDGER)
    with read_ledger(good) as reader:
        with pytest.raises(ValueError, match="are allowed"):
            reader.query(f".output {tmp_path / 'x'}")
        with pytest.raises(ValueError):
            reader.query("SELECT nonsense_column")
        assert reader.query(ALL)
    assert not (tmp_path / "x").exists()


def test_the_child_gets_a_minimal_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("ISTOTA_FAKE_SECRET", "daemon-only-value")
    seen = {}
    popen = ledger_reader.subprocess.Popen

    def track(argv, **kwargs):
        seen.update(argv=argv, env=kwargs["env"])
        return popen(argv, **kwargs)

    monkeypatch.setattr(ledger_reader.subprocess, "Popen", track)
    _query(_settled(tmp_path / "main.beancount", LEDGER))
    assert seen["argv"][1] == "-I"
    assert set(seen["env"]) <= {"PATH", "LANG", "LC_ALL", "TZ", "BEANCOUNT_DISABLE_LOAD_CACHE"}


def test_a_timeout_stops_the_child(tmp_path, monkeypatch, children):
    monkeypatch.setattr(
        ledger_reader, "bean_argv", lambda _: [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    start = time.monotonic()
    with pytest.raises(TimeoutError), read_ledger(tmp_path / "x", timeout=0.3) as reader:
        reader.query(ALL)
    assert time.monotonic() - start < 5

