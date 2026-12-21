"""`istota money rename-account`: the ledger and every store, together (ISSUE-1287)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from istota.money import config_store, db
from istota.money.account_rename import rename_in_text
from istota.money.cli import Context, UserContext, cli


OLD = "Assets:JointChecking"
NEW = "Assets:Joint-Checking"


class TestRenameInText:
    def test_renames_every_directive_and_subaccounts(self):
        text = (
            "2024-01-01 open Assets:JointChecking USD\n"
            "2024-01-01 open Assets:JointChecking:Savings\n"
            "2024-01-01 open Assets:JointCheckingOld\n"
            "2024-02-01 * \"Pay\" \"Salary\"\n"
            "  source: Assets:JointChecking\n"
            "  Assets:JointChecking   10.00 USD\n"
            "  Assets:JointChecking-Other\n"
            "2024-02-02 pad Assets:JointChecking:Savings Equity:Opening\n"
            "2024-03-01 balance Assets:JointChecking  10.00 USD\n"
            "2024-12-31 close Assets:JointChecking\n"
        )
        renamed, count = rename_in_text(text, OLD, NEW)
        assert renamed == (
            "2024-01-01 open Assets:Joint-Checking USD\n"
            "2024-01-01 open Assets:Joint-Checking:Savings\n"
            "2024-01-01 open Assets:JointCheckingOld\n"
            "2024-02-01 * \"Pay\" \"Salary\"\n"
            "  source: Assets:Joint-Checking\n"
            "  Assets:Joint-Checking   10.00 USD\n"
            "  Assets:JointChecking-Other\n"
            "2024-02-02 pad Assets:Joint-Checking:Savings Equity:Opening\n"
            "2024-03-01 balance Assets:Joint-Checking  10.00 USD\n"
            "2024-12-31 close Assets:Joint-Checking\n"
        )
        assert count == 7

    def test_leaves_strings_and_comments(self):
        text = (
            "; moved from Assets:JointChecking last year\n"
            "2024-02-01 * \"Assets:JointChecking\" \"a note\n"
            "Assets:JointChecking on a second line \\\" still in it\"\n"
            "  Assets:JointChecking   1.00 USD ; Assets:JointChecking\n"
            "  Equity:Opening\n"
            "* Assets:JointChecking org heading\n"
        )
        renamed, count = rename_in_text(text, OLD, NEW)
        assert count == 1
        assert renamed == text.replace(
            "  Assets:JointChecking   1.00", "  Assets:Joint-Checking   1.00",
        )


# ---------------------------------------------------------------------------
# Through the CLI, against a ledger with an include and a seeded database
# ---------------------------------------------------------------------------


def _ledger(tmp_path: Path, name: str, body: str, include: str = "") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    root = folder / f"{name}.beancount"
    text = 'option "operating_currency" "USD"\n'
    if include:
        (folder / "transactions.beancount").write_text(include)
        text += 'include "transactions.beancount"\n'
    root.write_text(text + body)
    return root


HOUSEHOLD = (
    "2024-01-01 open Assets:JointChecking USD\n"
    "2024-01-01 open Assets:JointChecking:Savings USD\n"
    "2024-01-01 open Expenses:Food USD\n"
    "2024-01-01 open Equity:Opening USD\n"
    "2023-01-01 open Assets:Spare USD\n"
)
HOUSEHOLD_TXNS = (
    "2024-02-01 * \"Shop\" \"Groceries\"\n"
    "  id: \"e1\"\n"
    "  Expenses:Food   10.00 USD\n"
    "  Assets:JointChecking\n"
    "\n"
    "2024-02-02 * \"Move\" \"Save\"\n"
    "  Assets:JointChecking:Savings   5.00 USD\n"
    "  Assets:JointChecking\n"
    "\n"
    "2024-03-01 balance Assets:JointChecking  -10.00 USD\n"
    "2024-03-01 balance Assets:Spare  0.00 USD\n"
)
# The business ledger does not use OLD unless a test says so; its rows below
# still name OLD, to show that a rename of household leaves them alone.
BUSINESS = "2024-01-01 open Assets:Other USD\n2024-01-01 open Equity:Opening USD\n"
BUSINESS_USING_OLD = "2024-01-01 open Assets:JointChecking USD\n2024-01-01 open Equity:Opening USD\n"


@pytest.fixture
def workspace(tmp_path):
    household = _ledger(tmp_path, "household", HOUSEHOLD, HOUSEHOLD_TXNS)
    business = _ledger(tmp_path, "business", BUSINESS)
    dbp = tmp_path / "data" / "money.db"
    dbp.parent.mkdir()
    config_store.init_db(dbp)
    db.init_db(dbp)
    _seed(dbp)
    uctx = UserContext(
        data_dir=tmp_path,
        ledgers=[
            {"name": "household", "path": household},
            {"name": "business", "path": business},
        ],
        db_path=dbp,
    )
    obj = Context()
    obj.users["default"] = uctx
    obj.activate_user("default")
    return obj, household, business, dbp


def _seed(dbp: Path) -> None:
    now = "2024-02-01T00:00:00"
    with db.get_db(dbp) as conn:
        conn.execute(
            "INSERT INTO import_accounts(id, source, source_account) VALUES (1, 'monarch-api', 'acct-1')"
        )
        conn.executemany(
            "INSERT INTO import_account_ledgers(import_account_id, ledger, account) VALUES (1, ?, ?)",
            [("household", OLD), ("business", OLD)],
        )
        conn.executemany(
            "INSERT INTO ledger_routes(ledger, takes, default_contra) VALUES (?, 'all', ?)",
            [("household", f"{OLD}:Savings"), ("business", OLD)],
        )
        conn.execute(
            "INSERT INTO monarch_profiles(id, name, ledger, default_account, recategorize_account)"
            " VALUES (1, 'home', 'household', ?, 'Expenses:Food')", (OLD,),
        )
        conn.execute(
            "INSERT INTO monarch_profiles(id, name, ledger, default_account) VALUES (2, 'work', 'business', ?)",
            (OLD,),
        )
        conn.executemany(
            "INSERT INTO monarch_synced_transactions(monarch_transaction_id, profile, posted_account,"
            " contra_account) VALUES (?, ?, 'Expenses:Food', ?)",
            [("m1", "home", OLD), ("m1", "work", OLD)],
        )
        conn.execute(
            "INSERT INTO money_categories(id, name, kind, account, created_at, updated_at)"
            " VALUES (900, 'Pay', 'income', ?, ?, ?)", (OLD, now, now),
        )
        conn.execute(
            "INSERT INTO category_ledger_accounts(category_id, ledger, account) VALUES (900, 'business', ?)",
            (OLD,),
        )
        conn.execute(
            "INSERT INTO transaction_rules_v2(id, conditions_json, conditions_key, actions_json,"
            " created_at, updated_at) VALUES (900, '[]', 'k', ?, ?, ?)",
            (json.dumps([
                {"type": "book", "ledger": "", "slot": "contra", "account": OLD},
                {"type": "book", "ledger": "business", "slot": "posting", "account": OLD},
            ]), now, now),
        )
        conn.execute(
            "INSERT INTO money_import_batches(id, source, sha256, state, created_at)"
            " VALUES (1, 'monarch-api', 'x', 'committed', ?)", (now,),
        )
        conn.execute(
            "INSERT INTO money_transactions(id, batch_id, source, source_account, txn_date, amount,"
            " description, fingerprint, occurrence, book_json, created_at, updated_at)"
            " VALUES (1, 1, 'monarch-api', 'acct-1', '2024-02-01', '-10.00', 'Shop', 'f', 0, ?, ?, ?)",
            (json.dumps({"household": {"contra": OLD}, "business": {"contra": OLD}}), now, now),
        )
        conn.executemany(
            "INSERT INTO money_bookings(transaction_id, ledger, entry_id, posting_account,"
            " contra_account, state, updated_at) VALUES (1, ?, ?, 'Expenses:Food', ?, 'booked', ?)",
            [("household", "e1", OLD, now), ("business", "e2", OLD, now)],
        )
        conn.execute(
            "INSERT INTO invoicing_companies(key, name, bank_account, vat_account)"
            " VALUES ('co', 'Co', ?, ?)", (OLD, OLD),
        )
        config_store._kv_set(conn, "invoicing_settings", "default_bank_account", OLD)
        config_store._kv_set(conn, "monarch_settings", "sync.default_account", OLD)
        conn.execute(
            "INSERT INTO invoices(number, client, entity, issue_date, total, status, created_at,"
            " income_lines) VALUES ('INV-1', 'c', 'co', '2024-01-01', 10, 'open', ?, ?)",
            (now, json.dumps({OLD: 10.0})),
        )


def _run(obj, *args):
    result = CliRunner().invoke(cli, ["-u", "default", "rename-account", *args], obj=obj)
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result, json.loads(result.output)


def _rows(dbp: Path, sql: str) -> list[tuple]:
    with db.get_db(dbp) as conn:
        return [tuple(row) for row in conn.execute(sql).fetchall()]


def test_refuses_while_the_rules_are_in_the_v1_table(workspace, monkeypatch):
    """ISSUE-1280: `_COLUMNS` names no v1 table, so a rename then would leave
    the only copy of the rules on the old name for the v2 migration to carry."""
    obj, household, _business, _dbp = workspace
    before = household.read_text()
    monkeypatch.setattr(config_store, "rules_v2_migrated", lambda db_path: False)

    result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert out == {"status": "error", "error": "transaction rules are not migrated yet"}
    assert household.read_text() == before


def test_renames_the_ledger_and_every_store_scoped_to_the_ledger(workspace):
    obj, household, business, dbp = workspace

    result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert result.exit_code == 0, result.output
    assert out["status"] == "ok"
    root = household.read_text()
    include = (household.parent / "transactions.beancount").read_text()
    assert "JointChecking" not in root.replace("Joint-Checking", "")
    assert "JointChecking" not in include.replace("Joint-Checking", "")
    assert "2024-01-01 open Assets:Joint-Checking:Savings USD" in root
    assert "2024-03-01 balance Assets:Joint-Checking  -10.00 USD" in include
    assert out["also_in_ledgers"] == []
    assert business.read_text().endswith(BUSINESS)

    # Per-ledger stores: household renamed, business untouched.
    assert _rows(dbp, "SELECT ledger, account FROM import_account_ledgers ORDER BY ledger") == [
        ("business", OLD), ("household", NEW),
    ]
    assert _rows(dbp, "SELECT ledger, default_contra FROM ledger_routes ORDER BY ledger") == [
        ("business", OLD), ("household", f"{NEW}:Savings"),
    ]
    assert _rows(dbp, "SELECT name, default_account FROM monarch_profiles WHERE id > 0 ORDER BY id") == [
        ("home", NEW), ("work", OLD),
    ]
    assert _rows(dbp, "SELECT value FROM monarch_settings WHERE key = 'sync.default_account'") == [
        (json.dumps(NEW),),
    ]
    assert _rows(
        dbp, "SELECT profile, contra_account FROM monarch_synced_transactions ORDER BY profile",
    ) == [("home", NEW), ("work", OLD)]
    assert _rows(dbp, "SELECT ledger, contra_account FROM money_bookings ORDER BY ledger") == [
        ("business", OLD), ("household", NEW),
    ]
    assert _rows(dbp, "SELECT ledger, account FROM category_ledger_accounts") == [("business", OLD)]
    (book_json, updated_at), = _rows(dbp, "SELECT book_json, updated_at FROM money_transactions")
    assert json.loads(book_json) == {"household": {"contra": NEW}, "business": {"contra": OLD}}
    assert updated_at != "2024-02-01T00:00:00"

    # Ledger-neutral stores: renamed wherever they would book into this ledger.
    assert _rows(dbp, "SELECT account FROM money_categories WHERE id = 900") == [(NEW,)]
    (actions,), = _rows(dbp, "SELECT actions_json FROM transaction_rules_v2 WHERE id = 900")
    assert [a["account"] for a in json.loads(actions)] == [NEW, OLD]
    assert _rows(dbp, "SELECT bank_account, vat_account FROM invoicing_companies") == [(NEW, NEW)]
    assert _rows(dbp, "SELECT value FROM invoicing_settings WHERE key = 'default_bank_account'") == [
        (json.dumps(NEW),),
    ]
    (lines,), = _rows(dbp, "SELECT income_lines FROM invoices")
    assert json.loads(lines) == {NEW: 10.0}

    assert out["rows"]["money_bookings"] == 1
    assert out["rows"]["monarch_synced_transactions"] == 1


def test_a_split_bookings_postings_are_renamed_in_the_renamed_ledger_only(workspace):
    obj, _household, _business, dbp = workspace
    postings = json.dumps([
        {"account": "Expenses:Food", "amount": "6.00"},
        {"account": f"{OLD}:Savings", "amount": "4.00"},
    ])
    with db.get_db(dbp) as conn:
        conn.execute("UPDATE money_bookings SET postings_json = ?", (postings,))

    result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert result.exit_code == 0, result.output
    stored = dict(_rows(dbp, "SELECT ledger, postings_json FROM money_bookings"))
    assert json.loads(stored["household"]) == [
        {"account": "Expenses:Food", "amount": "6.00"},
        {"account": f"{NEW}:Savings", "amount": "4.00"},
    ]
    assert stored["business"] == postings
    # The household booking's contra and postings are one row changed, not two.
    assert out["rows"]["money_bookings"] == 1


def test_dry_run_changes_nothing(workspace):
    obj, household, _business, dbp = workspace
    before_ledger = household.read_text()
    before_rows = _rows(dbp, "SELECT ledger, contra_account FROM money_bookings ORDER BY ledger")

    result, out = _run(obj, OLD, NEW, "--ledger", "household", "--dry-run")

    assert result.exit_code == 0, result.output
    assert out["dry_run"] is True
    assert out["ledger_occurrences"] == 6
    assert out["rows"]["import_account_ledgers"] == 1
    assert household.read_text() == before_ledger
    assert _rows(dbp, "SELECT ledger, contra_account FROM money_bookings ORDER BY ledger") == before_rows
    assert not (household.parent / "backups").exists()


def test_refuses_an_account_already_open_without_merge(workspace):
    obj, household, _business, _dbp = workspace

    result, out = _run(obj, f"{OLD}:Savings", OLD, "--ledger", "household")

    assert result.exit_code == 1
    assert "--merge" in out["error"]


def test_refuses_a_change_of_root(workspace):
    obj, *_ = workspace
    result, out = _run(obj, OLD, "Liabilities:Joint-Checking", "--ledger", "household")
    assert result.exit_code == 1
    assert "root" in out["error"]


def test_merge_keeps_the_earlier_open(tmp_path):
    ledger = _ledger(
        tmp_path, "solo",
        "2024-01-01 open Assets:Old USD\n"
        "2023-06-01 open Assets:New USD\n"
        "2024-01-01 open Equity:Opening USD\n"
        "2024-02-01 * \"a\"\n  Assets:Old  1.00 USD\n  Equity:Opening\n"
        "2024-02-01 * \"b\"\n  Assets:New  2.00 USD\n  Equity:Opening\n",
    )
    dbp = tmp_path / "money.db"
    obj = Context()
    obj.users["default"] = UserContext(
        data_dir=tmp_path, ledgers=[{"name": "solo", "path": ledger}], db_path=dbp,
    )
    obj.activate_user("default")

    result, out = _run(obj, "Assets:Old", "Assets:New", "--merge")

    assert result.exit_code == 0, result.output
    text = ledger.read_text()
    assert "Assets:Old" not in text
    assert text.count("open Assets:New") == 1
    assert "2023-06-01 open Assets:New USD" in text


def test_a_failed_check_restores_the_ledger_and_the_database(workspace):
    obj, household, _business, dbp = workspace
    # Merged into Assets:Spare, two balance assertions on one day disagree.
    before = household.parent.joinpath("transactions.beancount").read_text()
    before_rows = _rows(dbp, "SELECT ledger, default_contra FROM ledger_routes ORDER BY ledger")

    result, out = _run(obj, OLD, "Assets:Spare", "--ledger", "household", "--merge")

    assert result.exit_code == 1
    assert out["validation_errors"]
    assert household.read_text().count("open Assets:JointChecking USD") == 1
    assert household.parent.joinpath("transactions.beancount").read_text() == before
    assert _rows(dbp, "SELECT ledger, default_contra FROM ledger_routes ORDER BY ledger") == before_rows


def test_a_shared_setting_is_not_renamed_under_another_ledger_using_old(workspace):
    obj, household, business, dbp = workspace
    business.write_text(business.read_text().replace(BUSINESS, BUSINESS_USING_OLD))
    before = household.read_text()

    result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert result.exit_code == 1
    assert "--all-ledgers" in out["error"]
    assert out["also_in_ledgers"] == ["business"]
    assert household.read_text() == before
    assert _rows(dbp, "SELECT account FROM money_categories WHERE id = 900") == [(OLD,)]


def test_all_ledgers_renames_every_ledger_using_old(workspace):
    obj, household, business, dbp = workspace
    business.write_text(business.read_text().replace(BUSINESS, BUSINESS_USING_OLD))

    result, out = _run(obj, OLD, NEW, "--ledger", "household", "--all-ledgers")

    assert result.exit_code == 0, result.output
    assert out["ledgers"] == ["household", "business"]
    assert "open Assets:Joint-Checking USD" in business.read_text()
    assert "Assets:JointChecking " not in household.read_text()
    assert _rows(dbp, "SELECT ledger, contra_account FROM money_bookings ORDER BY ledger") == [
        ("business", NEW), ("household", NEW),
    ]
    assert _rows(dbp, "SELECT ledger, account FROM category_ledger_accounts") == [("business", NEW)]
    (actions,), = _rows(dbp, "SELECT actions_json FROM transaction_rules_v2 WHERE id = 900")
    assert [a["account"] for a in json.loads(actions)] == [NEW, NEW]


def test_a_failed_write_restores_every_file_and_the_database(workspace, monkeypatch):
    from istota.money import account_rename

    obj, household, _business, dbp = workspace
    include = household.parent / "transactions.beancount"
    before = (household.read_bytes(), include.read_bytes())
    real_write = account_rename._atomic_write
    calls = []

    def write_then_fail(path, text):
        calls.append(path)
        if len(calls) == 2:
            raise OSError("disk full")
        real_write(path, text)

    monkeypatch.setattr(account_rename, "_atomic_write", write_then_fail)

    with pytest.raises(OSError):
        _run(obj, OLD, NEW, "--ledger", "household")

    assert (household.read_bytes(), include.read_bytes()) == before
    assert _rows(dbp, "SELECT ledger, account FROM import_account_ledgers ORDER BY ledger") == [
        ("business", OLD), ("household", OLD),
    ]


def _solo(tmp_path, body):
    ledger = _ledger(tmp_path, "solo", body)
    obj = Context()
    obj.users["default"] = UserContext(
        data_dir=tmp_path, ledgers=[{"name": "solo", "path": ledger}], db_path=tmp_path / "money.db",
    )
    obj.activate_user("default")
    return obj, ledger


def test_merging_a_closed_account_into_an_open_one_keeps_it_open(tmp_path):
    obj, ledger = _solo(
        tmp_path,
        "2020-01-01 open Assets:Old USD\n"
        "2020-01-01 open Assets:New USD\n"
        "2020-01-01 open Equity:Opening USD\n"
        "2021-01-01 close Assets:Old\n"
        "2022-02-01 * \"b\"\n  Assets:New  2.00 USD\n  Equity:Opening\n",
    )

    result, out = _run(obj, "Assets:Old", "Assets:New", "--merge")

    assert result.exit_code == 0, result.output
    text = ledger.read_text()
    assert "close" not in text
    assert text.count("open Assets:New") == 1


def test_merging_two_closed_accounts_keeps_the_later_close(tmp_path):
    obj, ledger = _solo(
        tmp_path,
        "2020-01-01 open Assets:Old USD\n"
        "2020-01-01 open Assets:New USD\n"
        "2020-01-01 open Equity:Opening USD\n"
        "2021-01-01 close Assets:Old\n"
        "2022-01-01 close Assets:New\n",
    )

    result, out = _run(obj, "Assets:Old", "Assets:New", "--merge")

    assert result.exit_code == 0, result.output
    text = ledger.read_text()
    assert text.count("close Assets:New") == 1
    assert "2022-01-01 close Assets:New" in text


class TestThroughTheSkill:
    """`istota-skill money rename-account` reaches the same function, so a
    rename asked for in chat moves the ledger and the stores together."""

    @pytest.fixture
    def run(self, workspace, capsys):
        import os
        from unittest.mock import MagicMock, patch

        from istota.skills.money import main

        uctx = workspace[0].users["default"]

        def _skill(*argv):
            code = 0
            with patch.dict(os.environ, {"MONEY_USER": "alice"}, clear=True), \
                 patch("istota.config.load_config", return_value=MagicMock()), \
                 patch("istota.money.resolve_for_user", return_value=uctx), \
                 patch("istota.money.load_user_secrets", return_value={}):
                try:
                    main(["rename-account", *argv])
                except SystemExit as exc:
                    code = exc.code
            return json.loads(capsys.readouterr().out), code

        return _skill

    def test_a_dry_run_counts_and_writes_nothing(self, workspace, run):
        _obj, household, _business, dbp = workspace
        before = household.read_text()

        out, code = run(OLD, NEW, "--ledger", "household", "--dry-run")

        assert code == 0, out
        assert out["dry_run"] is True
        assert out["ledger_occurrences"] == 6
        assert household.read_text() == before
        assert ("household", OLD) in _rows(dbp, "SELECT ledger, account FROM import_account_ledgers")

    def test_renames_the_ledger_and_the_store(self, workspace, run):
        _obj, household, business, dbp = workspace

        out, code = run(OLD, NEW, "--ledger", "household")

        assert code == 0, out
        assert out["status"] == "ok"
        assert "2024-01-01 open Assets:Joint-Checking USD" in household.read_text()
        assert business.read_text().endswith(BUSINESS)
        assert _rows(dbp, "SELECT ledger, contra_account FROM money_bookings ORDER BY ledger") == [
            ("business", OLD), ("household", NEW),
        ]

    def test_merge_and_all_ledgers_reach_the_function(self, workspace, run):
        _obj, household, business, _dbp = workspace
        business.write_text('option "operating_currency" "USD"\n' + BUSINESS_USING_OLD)

        out, code = run(OLD, NEW, "--ledger", "household", "--all-ledgers")

        assert code == 0, out
        assert "Assets:Joint-Checking" in business.read_text()

        out, code = run(f"{NEW}:Savings", NEW, "--ledger", "household", "--merge")
        assert code == 0, out
        assert "Joint-Checking:Savings" not in household.read_text()

    def test_a_refusal_exits_one_with_the_reason(self, run):
        out, code = run(f"{OLD}:Savings", OLD, "--ledger", "household")

        assert code == 1
        assert out["status"] == "error"
        assert "--merge" in out["error"]


def _ledger_account_rule(dbp):
    return config_store.create_transaction_rule(
        dbp, source="",
        conditions=[
            {"field": "ledger_account", "op": "starts_with", "value": f"{OLD}:"},
            {"field": "ledger_account", "op": "contains", "value": OLD},
        ],
        actions=[{"type": "tags", "add": ["business"]}],
    )


def _takes(dbp, **takes):
    with db.get_db(dbp) as conn:
        for ledger, value in takes.items():
            conn.execute("UPDATE ledger_routes SET takes = ? WHERE ledger = ?", (value, ledger))


def test_a_ledger_account_condition_follows_a_rename_of_the_household_ledger(workspace):
    from istota.money.core.rules import conditions_key

    obj, _household, _business, dbp = workspace
    _takes(dbp, business="none")
    rule = _ledger_account_rule(dbp)

    _result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert out["status"] == "ok", out
    stored = config_store.get_transaction_rule(dbp, rule["id"])["conditions"]
    # `contains` matches a fragment, not an account, and is left.
    assert [c["value"] for c in stored] == [f"{NEW}:", OLD]
    assert _rows(dbp, f"SELECT conditions_key FROM transaction_rules_v2 WHERE id = {rule['id']}") == [
        (conditions_key(stored),),
    ]


def test_a_ledger_account_condition_stays_when_another_ledger_is_renamed(workspace):
    obj, _household, _business, dbp = workspace
    _takes(dbp, household="none")
    rule = _ledger_account_rule(dbp)

    _result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert out["status"] == "ok", out
    stored = config_store.get_transaction_rule(dbp, rule["id"])["conditions"]
    assert [c["value"] for c in stored] == [f"{OLD}:", OLD]


def test_an_iexact_ledger_account_condition_is_renamed_whatever_its_case(workspace):
    obj, _household, _business, dbp = workspace
    _takes(dbp, business="none")
    rule = config_store.create_transaction_rule(
        dbp, source="",
        conditions=[{"field": "ledger_account", "op": "iexact", "value": OLD.lower()}],
        actions=[{"type": "tags", "add": ["business"]}],
    )

    _result, out = _run(obj, OLD, NEW, "--ledger", "household")

    assert out["status"] == "ok", out
    assert config_store.get_transaction_rule(dbp, rule["id"])["conditions"][0]["value"] == NEW
