"""The store sync: Monarch into the transaction store, for a switched user.

The Monarch fetch is the one seam stubbed; everything behind it is a real
`money.db` with the shipped seeds and real ledger files checked with
bean-check. Payloads are shaped like the vendored GraphQL query's rows, with
invented ids, merchants and figures.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from istota.money import config_store, intake_ops, monarch_intake
from istota.money.db import get_db, init_db

FETCH = "istota.money.core.transactions.fetch_monarch_transactions"
QUEUE = "istota.money.classify_requests.queue_classification"
MONARCH = "monarch-api"
CARD_ID = "160000000000000101"
OTHER_CARD_ID = "160000000000000202"
HOUSEHOLD_CONTRA = "Liabilities:Example:Everyday"
BUSINESS_CONTRA = "Equity:Owner-Contributions"
LEDGER_TEXT = 'option "title" "{name}"\noption "operating_currency" "USD"\n'


def days_ago(n: int) -> str:
    return (date.today() - timedelta(days=n)).isoformat()


def payload(
    txn_id, *, when=None, amount=-4.5, merchant="Riverside Coffee",
    statement="RIVERSIDE COFFEE 0042", category="Coffee Shops", account_id=CARD_ID,
    account_name="Everyday Card", notes="", tags=(), pending=False,
):
    return {
        "id": txn_id, "date": when or days_ago(5), "amount": amount, "pending": pending,
        "merchant": {"name": merchant}, "plaidName": statement,
        "category": {"name": category},
        "account": {"id": account_id, "displayName": account_name},
        "notes": notes, "tags": [{"name": tag} for tag in tags],
    }


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


def ledgers(db_path, names=("Household", "Studio")):
    folder = db_path.parent / "ledgers"
    folder.mkdir(exist_ok=True)
    out = []
    for name in names:
        path = folder / f"{name.lower()}.beancount"
        if not path.exists():
            path.write_text(LEDGER_TEXT.format(name=name))
        out.append({"name": name, "path": path})
    return out


def make_ctx(db_path, **fields):
    base = {
        "db_path": db_path, "ledgers": ledgers(db_path), "secrets": None,
        "framework_config": None, "active_user": "alice",
    }
    base.update(fields)
    return SimpleNamespace(**base)


def store_mode(db_path):
    with get_db(db_path) as conn:
        conn.execute(
            "INSERT INTO monarch_settings(key, value) VALUES ('intake_mode', '\"store\"')"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )


def map_card(db_path, account_id=CARD_ID, contra=HOUSEHOLD_CONTRA):
    return config_store.create_import_account(
        db_path, source=MONARCH, source_account=account_id, label="Everyday Card",
        ledgers={"household": contra},
    )


def sync(ctx, payloads, **kwargs):
    with patch(FETCH) as fetch:
        fetch.return_value = payloads
        return monarch_intake.sync_to_store(ctx, **kwargs)


def stored(db_path):
    with get_db(db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_transactions ORDER BY id")]


def ledger_entries(path):
    from beancount.core.data import Transaction

    from istota.money.core.bean_guard import load_ledger

    entries, errors, _ = load_ledger(path)
    assert errors == []
    return [e for e in entries if isinstance(e, Transaction)]


class TestIntakeMode:
    def test_defaults_to_profiles(self, db_path):
        assert config_store.monarch_intake_mode(db_path) == "profiles"

    def test_reads_store(self, db_path):
        store_mode(db_path)
        assert config_store.monarch_intake_mode(db_path) == "store"


class TestSyncToStore:
    def test_stores_books_and_returns_the_matcher_input(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [
            payload("m-1"),
            payload("m-2", amount=1200.0, merchant="Example Client", statement="EXAMPLE CLIENT",
                    category="Paychecks", when=days_ago(3)),
        ])
        assert result["status"] == "ok"
        assert result["ingest"]["inserted"] == 2
        first, second = stored(db_path)
        assert (first["source"], first["source_id"], first["source_account"]) == (
            MONARCH, "m-1", CARD_ID,
        )
        entries = ledger_entries(ctx.ledgers[0]["path"])
        assert len(entries) == 2
        # One element per ledger, in the configured spelling the matcher compares.
        assert [p["ledger"] for p in result["profiles"]] == ["Household", "Studio"]
        household, studio = result["profiles"]
        assert household["status"] == studio["status"] == "ok"
        assert studio["imported"] == []
        by_id = {e.meta["id"]: e for e in entries}
        credit = next(row for row in household["imported"] if row["amount"] > 0)
        assert set(credit) == {
            "ledger", "date", "amount", "payee", "account", "income_account",
            "ledger_txn_id", "monarch_id",
        }
        assert credit["ledger"] == "Household"
        assert credit["date"] == days_ago(3)
        assert credit["amount"] == 1200.0
        assert credit["payee"] == "Example Client"
        assert credit["account"] == HOUSEHOLD_CONTRA
        assert credit["monarch_id"] == "m-2"
        entry = by_id[credit["ledger_txn_id"]]
        assert credit["income_account"] in {p.account for p in entry.postings}
        debit = next(row for row in household["imported"] if row["amount"] < 0)
        assert debit["amount"] == -4.5

    def test_pending_rows_are_skipped(self, db_path):
        map_card(db_path)
        result = sync(make_ctx(db_path), [payload("m-1"), payload("m-2", pending=True)])
        assert result["pending_skipped_count"] == 1
        assert [r["source_id"] for r in stored(db_path)] == ["m-1"]

    def test_a_second_sync_books_nothing_new_and_follows_changes(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1")])
        result = sync(ctx, [payload("m-1", amount=-6.0)])
        assert result["ingest"]["inserted"] == 0
        assert result["changes"]["changed"] == 1
        assert result["booking"]["replaced"] == 1
        assert all(p["imported"] == [] for p in result["profiles"])
        (row,) = stored(db_path)
        assert row["amount"] == "-6.00"
        assert len(ledger_entries(ctx.ledgers[0]["path"])) == 1

    def test_a_row_missing_from_the_window_is_flagged(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1"), payload("m-2", amount=-7.0)])
        result = sync(ctx, [payload("m-1")])
        assert result["changes"]["missing"] == 1
        missing = next(r for r in stored(db_path) if r["source_id"] == "m-2")
        assert "source_missing" in json.loads(missing["review_flags_json"])

    def test_an_unmapped_account_is_stored_and_booked_nowhere(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        result = sync(ctx, [payload("m-1", account_id=OTHER_CARD_ID)])
        assert result["ingest"]["unmapped"] == 1
        assert result["booking"]["appended"] == 0
        assert ledger_entries(ctx.ledgers[0]["path"]) == []

    def test_busy_lock_skips_without_fetching(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        with intake_ops.import_lock(db_path), patch(FETCH) as fetch:
            result = monarch_intake.sync_to_store(ctx)
        assert result == {"status": "skipped", "reason": "busy"}
        fetch.assert_not_called()
        assert stored(db_path) == []

    def test_a_fetch_error_is_returned_not_raised(self, db_path):
        map_card(db_path)
        with patch(FETCH, side_effect=RuntimeError("captcha required")):
            result = monarch_intake.sync_to_store(make_ctx(db_path))
        assert result["status"] == "error"
        assert "captcha required" in result["error"]
        assert stored(db_path) == []

    def test_a_refused_ledger_write_marks_that_ledger_failed(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        ctx.ledgers[0]["path"].write_text("this is not beancount {\n")
        result = sync(ctx, [payload("m-1")])
        household = result["profiles"][0]
        assert household["status"] == "error"
        assert household["error"]
        # The row is stored for a retry by the next sync.
        assert len(stored(db_path)) == 1

    def test_dry_run_writes_nothing_and_counts(self, db_path):
        map_card(db_path)
        ctx = make_ctx(db_path)
        sync(ctx, [payload("m-1")])
        before = ctx.ledgers[0]["path"].read_bytes()
        result = sync(ctx, [payload("m-1"), payload("m-2", amount=-9.0),
                            payload("m-3", account_id=OTHER_CARD_ID)], dry_run=True)
        assert result["status"] == "ok"
        assert result["dry_run"] is True
        assert result["counts"] == {"already_imported": 1, "new": 2}
        assert result["unmapped"] == 1
        assert result["profiles"] == []
        assert [r["source_id"] for r in stored(db_path)] == ["m-1"]
        assert ctx.ledgers[0]["path"].read_bytes() == before

    def test_the_classifier_is_queued_for_pending_rows(self, db_path):
        map_card(db_path)
        framework = SimpleNamespace(money=SimpleNamespace(classifier=True))
        ctx = make_ctx(db_path, framework_config=framework)
        with patch(QUEUE, return_value="request:alice:1") as queue:
            result = sync(ctx, [payload("m-1", category="Nothing Known", merchant="Mystery Shop",
                                        statement="MYSTERY SHOP")])
        assert result["classifier_queued"] is True
        batch_id = result["ingest"]["batch_id"]
        queue.assert_called_once_with(framework, "alice", batch_id)

    def test_the_classifier_is_not_queued_when_off(self, db_path):
        map_card(db_path)
        with patch(QUEUE) as queue:
            result = sync(make_ctx(db_path), [payload("m-1", category="Nothing Known")])
        assert result["classifier_queued"] is False
        queue.assert_not_called()

    def test_a_business_credit_is_matcher_input_once_per_ledger(self, db_path):
        assert "business" in {t["name"] for t in config_store.list_tags(db_path)}
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "household", "takes": "all"},
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": BUSINESS_CONTRA, "hold_model_routing": False},
        ], known_ledgers=["household", "studio"])
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "tag", "op": "iexact", "value": "Studio Work"}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        map_card(db_path)
        result = sync(make_ctx(db_path), [
            payload("m-1", amount=800.0, merchant="Example Client", category="Paychecks",
                    tags=["Studio Work"]),
        ])
        household, studio = result["profiles"]
        assert [r["account"] for r in household["imported"]] == [HOUSEHOLD_CONTRA]
        assert [r["account"] for r in studio["imported"]] == [BUSINESS_CONTRA]
        assert household["imported"][0]["ledger_txn_id"] != studio["imported"][0]["ledger_txn_id"]


# -----------------------------------------------------------------------------
# run-scheduled and sync-monarch on intake_mode, through the real CLI
# -----------------------------------------------------------------------------

_MONARCH_TOML = (
    '[monarch]\nsession_id = "sid"\ncsrftoken = "csrf"\n\n'
    '[monarch.sync]\nlookback_days = 30\n\n'
    '[monarch.categories]\nConsulting = "Income:Consulting"\n\n'
    '[monarch.profiles.default]\nledger = "Default"\n'
)


def _cli_ctx(tmp_path, *, profiles=True):
    import tomllib

    from istota.money.cli import Context, UserContext

    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Bank:Checking\n"
                      "2024-01-01 open Income:Consulting\n")
    db_path = tmp_path / "data" / "money.db"
    db_path.parent.mkdir(parents=True)
    config_store.init_db(db_path)
    obj = Context()
    obj.users["default"] = UserContext(
        data_dir=tmp_path, ledgers=[{"name": "Default", "path": ledger}], db_path=db_path,
    )
    obj.activate_user("default")
    cfg = config_store.monarch_config_from_toml_dict(tomllib.loads(_MONARCH_TOML))
    config_store.save_monarch(db_path, cfg, replace_collections=True)
    invoicing = config_store.invoicing_config_from_toml_dict(tomllib.loads(
        'accounting_path = "."\ninvoice_output = "invoices"\nnext_invoice_number = 1\n\n'
        '[company]\nname = "Test Co"\n'
        'payment_detection_enabled = true\npayment_detection_ledger = "Default"\n'
        'payment_detection_income_account = "Income:Consulting"\n\n'
        '[clients.acme]\nname = "Acme Corp"\nterms = 30\n\n'
        '[services.dev]\ndisplay_name = "Development"\nrate = 150.0\ntype = "hours"\n'
        'income_account = "Income:Dev"\n'
    ))
    config_store.save_invoicing(db_path, invoicing, replace_collections=True)
    init_db(db_path)
    config_store.create_import_account(
        db_path, source=MONARCH, source_account=CARD_ID, label="Checking",
        ledgers={"default": "Assets:Bank:Checking"},
    )
    if not profiles:
        with get_db(db_path) as conn:
            conn.execute("DELETE FROM monarch_profiles WHERE name = 'default'")
    return obj


def _credit(amount=1200.0):
    return payload("mon-credit-1", when=date.today().isoformat(), amount=amount,
                   merchant="Acme Corp", statement="ACME CORP", category="Consulting",
                   account_name="Checking")


def _invoke(obj, args):
    from click.testing import CliRunner

    from istota.money.cli import cli

    return CliRunner().invoke(cli, ["-u", "default", *args], obj=obj)


def _invoice_status(obj, number="INV-000001"):
    out = json.loads(_invoke(obj, ["invoice", "list", "--all"]).output)
    return next(i for i in out["invoices"] if i["invoice_number"] == number)["status"]


class TestScheduledRunOnIntakeMode:
    @patch("istota.money.core.invoicing.generate_invoice_pdf")
    def test_store_mode_syncs_into_the_store_and_settles_the_invoice(self, mock_pdf, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        created = _invoke(obj, ["invoice", "create", "acme", "-s", "dev", "-q", "8"])
        assert created.exit_code == 0, created.output
        with patch(FETCH) as fetch, \
             patch("istota.money.core.transactions.sync_all_profiles") as legacy:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        legacy.assert_not_called()
        out = json.loads(result.output)
        (profile,) = out["monarch"]["profiles"]
        assert profile["ledger"] == "Default"
        assert "imported" not in profile
        assert [m["invoice_number"] for m in profile["invoice_matching"]["matched"]] == [
            "INV-000001",
        ]
        assert _invoice_status(obj) == "paid"
        rows = stored(obj.db_path)
        assert [(r["source"], r["source_id"]) for r in rows] == [(MONARCH, "mon-credit-1")]
        text = (tmp_path / "main.beancount").read_text()
        assert text.count("Income:Consulting") == 2  # the open, and one posting

    def test_store_mode_runs_with_the_profiles_deleted(self, tmp_path):
        obj = _cli_ctx(tmp_path, profiles=False)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["monarch"]["status"] == "ok"
        assert len(stored(obj.db_path)) == 1

    def test_profiles_mode_still_runs_the_legacy_sync(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        with patch("istota.money.monarch_intake.sync_to_store") as store, \
             patch("istota.money.core.transactions.sync_all_profiles") as legacy:
            legacy.return_value = {"status": "ok", "profiles": []}
            result = _invoke(obj, ["run-scheduled"])
        assert result.exit_code == 0, result.output
        legacy.assert_called_once()
        store.assert_not_called()

    def test_sync_monarch_uses_the_store_in_store_mode(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            fetch.return_value = [_credit()]
            result = _invoke(obj, ["sync-monarch", "--no-match-invoices"])
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["status"] == "ok"
        assert out["ingest"]["inserted"] == 1

    def test_sync_monarch_refuses_a_ledger_in_store_mode(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH) as fetch:
            result = _invoke(obj, ["sync-monarch", "-l", "Default"])
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "--ledger" in out["error"]
        fetch.assert_not_called()
        assert stored(obj.db_path) == []

    def test_run_scheduled_rolls_up_a_store_sync_error(self, tmp_path):
        obj = _cli_ctx(tmp_path)
        store_mode(obj.db_path)
        with patch(FETCH, side_effect=RuntimeError("rate limited")):
            result = _invoke(obj, ["run-scheduled"])
        out = json.loads(result.output)
        assert out["status"] == "error"
        assert "rate limited" in out["error"]
