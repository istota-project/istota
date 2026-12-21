"""Durable invoice decisions through the CLI and the real sync seam."""

import json
from datetime import date
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from tests.money.test_cli import (
    TestSyncMonarchInvoiceMatching as SyncFixtures, _invoke, _seed_monarch, _set_entry,
    _set_invoice,
)
from istota.money import db, work


@pytest.fixture
def scenario(tmp_path):
    helper = SyncFixtures()
    ctx = helper._ctx(tmp_path)
    runner = CliRunner()

    def call(*args, ok=True):
        result = _invoke(runner, list(args), tmp_path=tmp_path, obj=ctx)
        assert result.exit_code == (0 if ok else 1), result.output
        return json.loads(result.output)

    with patch("istota.money.core.invoicing.generate_invoice_pdf"):
        for _ in range(2):
            call("invoice", "create", "acme", "-s", "dev", "-q", "8")
    credit = helper._credit(1200)

    def sync():
        return helper._sync(runner, tmp_path, ctx, [credit])

    return ctx, call, sync


def test_review_settle_history_and_unpaid(scenario):
    ctx, call, sync = scenario
    sync()
    reviews = call("invoice", "review", "list")["matches"]
    assert len(reviews) == 1
    row = reviews[0]
    assert row["account"] == "Assets:Bank:Checking"
    assert row["profile"] == "default"
    assert row["candidate_details"] == [
        {"invoice_number": n, "client": "acme", "total": 1200.0, "currency": "USD"}
        for n in ("INV-000001", "INV-000002")
    ]
    assert row["currency"] == "USD"
    ident = row["ledger_txn_id"]
    sync()
    assert len(call("invoice", "review", "list")["matches"]) == 1
    ledger = (ctx.data_dir / "main.beancount").read_text()
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001")
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date == date.today()
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000002")[0].paid_date is None
    assert (ctx.data_dir / "main.beancount").read_text() == ledger
    assert call("invoice", "review", "list")["matches"] == []
    history = call("invoice", "matches", "--invoice", "INV-000001")["matches"]
    assert history[0]["status"] == "settled"
    assert history[0]["decided_by"] == "user"
    call("invoice", "unpaid", "INV-000001")
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date is None
    assert call("invoice", "matches")["matches"][0]["status"] == "reverted"
    sync()
    assert len(call("invoice", "review", "list", "--all")["matches"]) == 1


def test_dismiss_and_invalid_candidate(scenario):
    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    call("invoice", "review", "settle", ident, "--invoice", "INV-999999", ok=False)
    call("invoice", "review", "dismiss", ident)
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001", ok=False)
    assert call("invoice", "review", "list")["matches"] == []
    assert call("invoice", "review", "list", "--all")["matches"][0]["status"] == "dismissed"
    assert all(e.paid_date is None for e in work.load_work_entries(ctx.data_dir))


@pytest.mark.parametrize("change", ["paid", "void"])
def test_review_refuses_invoice_no_longer_open(scenario, change):
    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    if change == "void":
        call("invoice", "void", "INV-000001")
    else:
        call("invoice", "paid", "INV-000001", "--date", date.today().isoformat(), "--no-post")
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001", ok=False)
    with db.get_db(ctx.db_path) as conn:
        assert db.list_payment_matches(conn)[0]["status"] == "review"


def test_auto_match_is_recorded(scenario):
    ctx, call, sync = scenario
    call("invoice", "void", "INV-000002")
    sync()
    row = call("invoice", "matches")["matches"][0]
    assert row["status"] == "settled"
    assert row["decided_by"] == "auto"
    assert row["invoice_number"] == "INV-000001"
    assert row["monarch_id"] and row["ledger_txn_id"]
    sync()
    assert len(call("invoice", "matches")["matches"]) == 1


def test_contested_credits_in_two_profiles_have_separate_reviews(scenario):
    ctx, call, _ = scenario
    other = ctx.data_dir / "other.beancount"
    other.write_text("")
    ctx.users["default"].ledgers.append({"name": "other", "path": other})
    _seed_monarch(ctx.db_path, SyncFixtures._MONARCH_TOML +
                  '\n[monarch.profiles.default.tags]\ninclude = ["default"]\n'
                  '[monarch.profiles.other]\nledger = "default"\n'
                  '[monarch.profiles.other.tags]\ninclude = ["other"]\n')
    call("invoice", "void", "INV-000002")
    helper = SyncFixtures()
    credits = [helper._credit(1200, payee=name, tags=[name]) for name in ("default", "other")]
    helper._sync(CliRunner(), ctx.data_dir, ctx, credits)
    rows = call("invoice", "review", "list")["matches"]
    assert len(rows) == 2
    assert len({r["ledger_txn_id"] for r in rows}) == 2
    assert {r["profile"] for r in rows} == {"default", "other"}
    assert all(r["candidates"] == ["INV-000001"] for r in rows)
    call("invoice", "review", "settle", rows[0]["ledger_txn_id"], "--invoice", "INV-000001")
    call("invoice", "review", "settle", rows[1]["ledger_txn_id"], "--invoice", "INV-000001", ok=False)


def test_match_identity_is_ledger_id_not_monarch_id(tmp_path):
    path = tmp_path / "money.db"
    db.init_db(path)
    db.init_db(path)
    with db.get_db(path) as conn:
        for profile in ("default", "other"):
            assert db.record_payment_match(
                conn, ledger_txn_id=profile, monarch_id="same-credit", profile=profile,
                txn_date="2026-01-01", amount=1200, status="review",
            )
        assert not db.record_payment_match(
            conn, ledger_txn_id="default", monarch_id="same-credit",
            txn_date="2026-01-01", amount=1200, status="review",
        )
        assert len(db.list_payment_matches(conn)) == 2


def test_review_validates_the_invoice_as_it_stands(scenario):
    """The review was listed against a live invoice; settling re-reads it."""
    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    _set_entry(ctx.data_dir, 0, service="retired-service")

    call("invoice", "review", "settle", ident, "--invoice", "INV-000001", ok=False)
    assert all(e.paid_date is None for e in work.load_work_entries(ctx.data_dir))
    assert call("invoice", "review", "list")["matches"][0]["status"] == "review"


def test_failed_decision_write_rolls_back_the_payment_and_keeps_the_choice(scenario):
    """Marking paid and closing the review are one transaction now."""
    from istota.money import config_store
    from istota.money.invoice_review import settle_payment_review

    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    with patch.object(db, "settle_review", side_effect=RuntimeError("write failed")):
        with pytest.raises(RuntimeError, match="write failed"):
            settle_payment_review(ctx.db_path, ctx.data_dir,
                                  config_store.load_invoicing(ctx.db_path), ident, "INV-000001")
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date is None
    review = call("invoice", "review", "list")["matches"][0]
    assert review["status"] == "review"
    assert review["invoice_number"] == "INV-000001"
    assert [c["invoice_number"] for c in review["candidate_details"]] == ["INV-000001"]
    call("invoice", "review", "settle", ident, "--invoice", "INV-000002", ok=False)
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000002")[0].paid_date is None
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001")
    history = call("invoice", "matches")["matches"][0]
    assert history["status"] == "settled"
    assert history["invoice_number"] == "INV-000001"


def test_refused_review_releases_choice_for_other_unpaid_candidate(scenario):
    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    call("invoice", "paid", "INV-000001", "--date", date.today().isoformat(), "--no-post")
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001", ok=False)
    assert call("invoice", "review", "list")["matches"][0]["invoice_number"] is None
    call("invoice", "review", "settle", ident, "--invoice", "INV-000002")


def test_uncertain_work_write_keeps_review_choice(scenario):
    from istota.money import config_store
    from istota.money.invoice_review import settle_payment_review

    ctx, call, sync = scenario
    sync()
    ident = call("invoice", "review", "list")["matches"][0]["ledger_txn_id"]
    with patch.object(work, "mark_paid", side_effect=OSError("write interrupted")):
        with pytest.raises(OSError, match="write interrupted"):
            settle_payment_review(ctx.db_path, ctx.data_dir,
                                  config_store.load_invoicing(ctx.db_path), ident, "INV-000001")
    call("invoice", "review", "settle", ident, "--invoice", "INV-000002", ok=False)
    call("invoice", "review", "settle", ident, "--invoice", "INV-000001")
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000002")[0].paid_date is None


@pytest.mark.parametrize("field,value", [
    ("payment_detection_enabled", False),
    ("payment_detection_income_account", "Income:Other"),
    ("payment_detection_ledger", "removed"),
])
def test_existing_review_survives_detection_changes(scenario, field, value):
    ctx, call, sync = scenario
    sync()
    row = call("invoice", "review", "list")["matches"][0]
    assert row["ledger"] == "default"
    assert row["income_account"] == "Income:Consulting"
    with db.get_db(ctx.db_path) as conn:
        conn.execute(f"UPDATE invoicing_companies SET {field} = ?", (value,))
    current = call("invoice", "review", "list")["matches"][0]
    assert len(current["candidate_details"]) == 2
    call("invoice", "review", "settle", row["ledger_txn_id"], "--invoice", "INV-000001")
    history = call("invoice", "matches")["matches"][0]
    assert history["ledger"] == "default"
    assert history["income_account"] == "Income:Consulting"
    assert history["status"] == "settled"


@pytest.mark.parametrize("setting", ["disabled", "wrong-income", "invalid-ledger"])
def test_entity_gate_leaves_synced_credits_unmatched(scenario, setting, caplog):
    ctx, call, sync = scenario
    with db.get_db(ctx.db_path) as conn:
        if setting == "disabled":
            conn.execute("UPDATE invoicing_companies SET payment_detection_enabled = 0")
        elif setting == "wrong-income":
            ledger = ctx.data_dir / "main.beancount"
            with ledger.open("a") as stream:
                stream.write("2024-01-01 open Income:Other\n")
            conn.execute("UPDATE invoicing_companies SET payment_detection_income_account = 'Income:Other'")
        else:
            conn.execute("UPDATE invoicing_companies SET payment_detection_ledger = 'missing'")
    result = sync()
    assert result["profiles"][0]["transaction_count"] == 1
    assert call("invoice", "review", "list", "--all")["matches"] == []
    assert all(e.paid_date is None for e in work.load_work_entries(ctx.data_dir))
    if setting == "invalid-ledger":
        assert caplog.text.count("Payment detection ledger not found") == 1
        assert result["profiles"][0]["invoice_matching"]["skipped"] == [
            {"entity": "default", "reason": "Payment detection ledger not found: missing"},
        ]
    else:
        assert "invoice_matching" not in result["profiles"][0]


def test_matching_reads_a_ledger_the_settings_form_would_refuse(scenario):
    """ISSUE-1284: the settings form refuses any load error; matching needs only
    a readable ledger that opens the income account."""
    from istota.money import config_store
    from istota.money.invoice_review import validate_payment_detection

    ctx, _, _ = scenario
    ledger = ctx.data_dir / "main.beancount"
    with ledger.open("a") as stream:
        stream.write('\n2024-02-01 * "Fee"\n  Expenses:NeverOpened  25.00 USD\n'
                     '  Assets:Bank:Checking\n')
    company = config_store.load_invoicing(ctx.db_path).company
    ledgers = ctx.users["default"].ledgers
    with pytest.raises(ValueError, match="has errors"):
        validate_payment_detection(company, ledgers)
    assert validate_payment_detection(company, ledgers, strict=False) == "default"
    # Saving the entity with its pair unchanged is not a new selection.
    assert validate_payment_detection(company, ledgers, previous=company) == "default"
    from dataclasses import replace
    moved = replace(company, payment_detection_income_account="Income:Dev")
    with pytest.raises(ValueError, match="has errors"):
        validate_payment_detection(moved, ledgers, previous=company)

    ledger.unlink()
    with pytest.raises(ValueError, match="Could not read payment detection ledger"):
        validate_payment_detection(company, ledgers, strict=False)


def test_legacy_match_columns_upgrade_without_backfill(tmp_path):
    import sqlite3

    path = tmp_path / "legacy.db"
    schema = db.SCHEMA.replace("    ledger TEXT NOT NULL DEFAULT '',\n", "").replace(
        "    income_account TEXT NOT NULL DEFAULT '',\n", "")
    with sqlite3.connect(path) as conn:
        conn.executescript(schema)
        conn.execute("INSERT INTO invoice_payment_matches "
                     "(ledger_txn_id, txn_date, amount, status) VALUES ('old', '2026-01-01', 10, 'settled')")
    db.init_db(path)
    db.init_db(path)
    with db.get_db(path) as conn:
        row = db.list_payment_matches(conn)[0]
    assert row["ledger"] == row["income_account"] == ""
    assert row["status"] == "settled"


@pytest.mark.parametrize("second_enabled,invalid", [(False, False), (True, False), (True, True)])
def test_two_ledgers_keep_equal_invoice_payments_separate(scenario, second_enabled, invalid):
    from istota.money import config_store
    from dataclasses import replace

    ctx, call, _ = scenario
    other = ctx.data_dir / "other.beancount"
    other.write_text("2024-01-01 open Assets:Bank:Checking\n"
                     "2024-01-01 open Income:Consulting\n")
    ctx.users["default"].ledgers.append({"name": "Other", "path": other})
    config = config_store.load_invoicing(ctx.db_path)
    config.companies["other"] = replace(
        config.company, name="Other Co", payment_detection_enabled=second_enabled,
        payment_detection_ledger="missing" if invalid else "oThEr",
    )
    config_store.save_invoicing(ctx.db_path, config)
    # INV-000002 as if issued under "other": the stored entity decides (ISSUE-1056).
    _set_entry(ctx.data_dir, 1, entity="other")
    _set_invoice(ctx.data_dir, "INV-000002", entity="other")
    _seed_monarch(ctx.db_path, SyncFixtures._MONARCH_TOML +
                  '\n[monarch.profiles.default.tags]\ninclude = ["default"]\n'
                  '[monarch.profiles.feed]\nledger = "OTHER"\n'
                  '[monarch.profiles.feed.tags]\ninclude = ["other"]\n')
    helper = SyncFixtures()
    result = helper._sync(CliRunner(), ctx.data_dir, ctx, [
        helper._credit(1200, payee=name, tags=[name]) for name in ("default", "other")
    ])
    assert [r["ledger"] for r in result["profiles"]] == ["default", "Other"]
    rows = call("invoice", "matches")["matches"]
    assert [(r["invoice_number"], r["ledger"], r["income_account"]) for r in rows] == (
        [("INV-000001", "default", "Income:Consulting")]
        + ([("INV-000002", "Other", "Income:Consulting")] if second_enabled and not invalid else [])
    )
    assert call("invoice", "review", "list")["matches"] == []
    assert bool(work.get_entries_for_invoice(ctx.data_dir, "INV-000002")[0].paid_date) == (second_enabled and not invalid)


def test_selected_profile_reports_canonical_ledger(scenario):
    ctx, call, _ = scenario
    call("invoice", "void", "INV-000002")
    helper = SyncFixtures()
    result = helper._sync(CliRunner(), ctx.data_dir, ctx, [helper._credit(1200)],
                          extra_args=["--ledger", "DEFAULT"])
    actual = result["profiles"][0]
    assert actual["ledger"] == "default"
    assert actual["invoice_matching"]["matched"][0]["invoice_number"] == "INV-000001"


def test_explicit_match_flag_cannot_enable_disabled_entity(scenario):
    ctx, call, _ = scenario
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoicing_companies SET payment_detection_enabled = 0")
    helper = SyncFixtures()
    helper._sync(CliRunner(), ctx.data_dir, ctx, [helper._credit(1200)],
                 extra_args=["--match-invoices"])
    assert call("invoice", "review", "list", "--all")["matches"] == []


@pytest.mark.parametrize("legacy", [False, True])
def test_manual_review_retains_receiving_bank_guard(scenario, legacy):
    ctx, call, sync = scenario
    sync()
    row = call("invoice", "review", "list")["matches"][0]
    with db.get_db(ctx.db_path) as conn:
        if legacy:
            conn.execute("UPDATE invoice_payment_matches SET ledger = '', income_account = ''")
        conn.execute("UPDATE invoicing_companies SET bank_account = 'Assets:Bank:Other'")
    call("invoice", "review", "settle", row["ledger_txn_id"], "--invoice", "INV-000001", ok=False)
    assert len(call("invoice", "review", "list")["matches"]) == 1
    assert all(e.paid_date is None for e in work.load_work_entries(ctx.data_dir))


def test_valid_entity_is_validated_once_across_invoices_and_settlement(scenario):
    from istota.money.invoice_review import validate_payment_detection

    ctx, call, _ = scenario
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET total = 600 WHERE number = 'INV-000002'")
    helper = SyncFixtures()
    with patch("istota.money.invoice_review.validate_payment_detection",
               wraps=validate_payment_detection) as validate:
        helper._sync(CliRunner(), ctx.data_dir, ctx, [helper._credit(1200), helper._credit(600)])
    assert validate.call_count == 1
    assert len(call("invoice", "matches")["matches"]) == 2


def test_matching_uses_the_stored_total_after_a_rate_change(scenario):
    """An issued invoice's amount is its stored snapshot, not today's rates."""
    from istota.money import config_store
    from istota.money.invoice_review import open_invoices

    ctx, call, sync = scenario
    config = config_store.load_invoicing(ctx.db_path)
    config.services["dev"].rate = 200.0
    config_store.save_invoicing(ctx.db_path, config)

    totals = {i.number: i.total for i in open_invoices(config, ctx.data_dir)}
    assert totals == {"INV-000001": 1200.0, "INV-000002": 1200.0}

    sync()
    row = call("invoice", "review", "list")["matches"][0]
    assert [c["total"] for c in row["candidate_details"]] == [1200.0, 1200.0]
    call("invoice", "review", "settle", row["ledger_txn_id"], "--invoice", "INV-000001")
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date is not None


@pytest.mark.parametrize("migrated", [False, True])
def test_auto_match_looks_in_the_issued_entitys_ledger(scenario, migrated):
    """ISSUE-1056: a client moved to another entity after issue does not move
    where its old invoice's payment is detected. A migrated row with no stored
    entity still resolves from today's config, as before."""
    from dataclasses import replace

    from istota.money import config_store

    ctx, call, sync = scenario
    call("invoice", "void", "INV-000002")
    config = config_store.load_invoicing(ctx.db_path)
    issued_under = work.get_invoice(ctx.data_dir, "INV-000001").entity
    assert issued_under == config.company.key
    config.companies["eu"] = replace(
        config.company, key="eu", name="EU Co", payment_detection_enabled=False,
    )
    config.clients["acme"].entity = "eu"
    config_store.save_invoicing(ctx.db_path, config)
    if migrated:
        with db.get_db(work.db_path_for(ctx.data_dir)) as conn:
            conn.execute("UPDATE invoices SET entity = '' WHERE number = 'INV-000001'")

    sync()

    paid = work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date
    assert (paid is None) == migrated


def test_an_invoice_whose_entity_is_gone_is_not_matched(scenario, caplog):
    """Its payment is not detected in whichever entity is the fallback."""
    ctx, call, sync = scenario
    call("invoice", "void", "INV-000002")
    with db.get_db(work.db_path_for(ctx.data_dir)) as conn:
        conn.execute("UPDATE invoices SET entity = 'gone' WHERE number = 'INV-000001'")
    result = sync()
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date is None
    assert "issued under entity 'gone'" in caplog.text
    assert result["profiles"][0]["invoice_matching"]["skipped"] == [
        {"entity": "gone", "reason": "entity is no longer configured"},
    ]


def test_a_vat_invoice_is_held_for_review_rather_than_settled(scenario):
    """ISSUE-1341: the import booked the credit's gross as income, so the VAT
    would land in income. The match goes to review with the reason."""
    ctx, call, sync = scenario
    call("invoice", "void", "INV-000002")
    snapshot = {"jurisdiction": "PL", "net_total": "975.61", "vat_total": "224.39",
                "gross_total": "1200.00"}
    with db.get_db(ctx.db_path) as conn:
        conn.execute("UPDATE invoices SET tax_json = ? WHERE number = 'INV-000001'",
                     (json.dumps(snapshot),))
    sync()
    (row,) = call("invoice", "review", "list")["matches"]
    assert row["status"] == "review"
    assert row["candidates"] == ["INV-000001"]
    assert "VAT" in row["reason"]
    assert work.get_entries_for_invoice(ctx.data_dir, "INV-000001")[0].paid_date is None
