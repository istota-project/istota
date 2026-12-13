"""A rule condition on the household ledger account, and applying one rule (ISSUE-1291).

Synthetic rows only: the Full View exports come from `fullview_export.py`
and the Monarch payloads from `test_intake.monarch_payload`.
"""

from __future__ import annotations

import json

import pytest

from istota.money import config_store, intake_ops
from istota.money.core import intake
from istota.money.core import rules as rule_engine
from istota.money.core.transactions import rule_preview, run_rule_test
from istota.money.db import get_db, init_db

from .test_intake import (
    EVERYDAY,
    MONARCH,
    SOURCE,
    STUDIO_CARD,
    a_category,
    coffee,
    import_rows,
    ingest,
    ledger_files,
    map_account,
    map_monarch,
    monarch_payload,
    monarch_rows,
    ops_ctx,
    row,
    stored,
)

@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


BANK_CHECKING = "Assets:Example-Bank:Checking"
BANK_SAVINGS = "Assets:Example-Bank:Savings"
OTHER_CARD = "Liabilities:Other:Card"
BANK_PREFIX = {"field": "ledger_account", "op": "starts_with", "value": "Assets:Example-Bank:"}


def tag_rule(db_path, *, tag="business", **fields):
    return config_store.create_transaction_rule(
        db_path, source=fields.pop("source", ""), conditions=[BANK_PREFIX],
        actions=[{"type": "tags", "add": [tag]}], **fields,
    )


def three_accounts(db_path):
    """A Fidelity card and a Monarch account at one bank, and a Fidelity card elsewhere."""
    map_account(db_path, EVERYDAY, contra=BANK_CHECKING)
    map_account(db_path, STUDIO_CARD, contra=OTHER_CARD)
    map_monarch(db_path, contra=BANK_SAVINGS)


def import_three(db_path, tmp_path):
    import_rows(db_path, tmp_path, [
        coffee(),
        coffee(description="Studio Supplies", account=STUDIO_CARD),
    ])
    ingest(db_path, monarch_rows(monarch_payload("m-1")))
    return {r["description"]: r for r in stored(db_path)}


def by_desc(db_path):
    return {r["description"]: r for r in stored(db_path)}


def tags_of(stored_row):
    return json.loads(stored_row["tags_json"])


def config(db_path):
    return {**intake_ops.load_config(ops_ctx(db_path))}


def apply(db_path, rule_id, *, dry_run, **kwargs):
    loaded = config(db_path)
    with get_db(db_path) as conn:
        return intake.apply_rule(
            conn, rule_id, dry_run=dry_run, rules=loaded["rules"],
            ledgers=loaded["ledgers"], routes=loaded["routes"],
            accounts=loaded["accounts"], categories=loaded["categories"], **kwargs,
        )


class TestTheCondition:
    def test_an_import_matches_both_sources_on_that_banks_accounts_and_nothing_else(
        self, db_path, tmp_path,
    ):
        three_accounts(db_path)
        tag_rule(db_path)
        rows = import_three(db_path, tmp_path)
        assert tags_of(rows["Riverside Coffee"]) == ["business"]
        assert tags_of(rows["RIVERSIDE COFFEE 0042"]) == ["business"]
        assert tags_of(rows["Studio Supplies"]) == []

    def test_the_route_default_contra_counts_for_an_account_with_no_mapping(
        self, db_path, tmp_path,
    ):
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "household", "takes": "all", "default_contra": BANK_CHECKING},
        ], known_ledgers=["household", "studio"])
        config_store.create_import_account(
            db_path, source=SOURCE, source_account=EVERYDAY, ledgers={"studio": "Assets:X"},
        )
        tag_rule(db_path)
        import_rows(db_path, tmp_path, [coffee()])
        assert tags_of(stored(db_path)[0]) == ["business"]

    def test_the_vocabulary_offers_it_with_the_string_ops(self):
        assert "ledger_account" in rule_engine.FIELDS_V2
        assert rule_engine.OPS_BY_FIELD["ledger_account"] == rule_engine.STRING_OPS

    def test_the_rule_test_evaluates_it_as_an_import_does(self, db_path):
        rule = tag_rule(db_path)
        txn = rule_engine.rule_test_transaction({"ledger_account": BANK_CHECKING})
        report = run_rule_test(db_path, txn, ledger="household", source=SOURCE)
        assert [h["rule_id"] for h in report["classification"]["hits"]] == [rule["id"]]
        txn = rule_engine.rule_test_transaction({"ledger_account": OTHER_CARD})
        report = run_rule_test(db_path, txn, ledger="household", source=SOURCE)
        assert report["classification"]["hits"] == []

    def test_the_preview_resolves_it_on_stored_rows(self, db_path, tmp_path):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        answer = rule_preview(
            db_path, source="", conditions=[BANK_PREFIX], ledgers=ledger_files(db_path),
        )
        assert answer["matched"] == 2


class TestApplyTheRuleAlone:
    def test_a_tag_rule_changes_only_the_tags_of_the_rows_it_matches(self, db_path, tmp_path):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        before = by_desc(db_path)
        # A category rule added after the import: the old apply ran every rule
        # again and would have set this category too.
        category = a_category(db_path)
        config_store.create_transaction_rule(
            db_path, source="", priority=5,
            conditions=[{"field": "description", "op": "contains", "value": "RIVERSIDE"}],
            actions=[{"type": "category", "category_id": category["id"]}],
        )
        rule = tag_rule(db_path)
        preview = apply(db_path, rule["id"], dry_run=True)
        assert (preview.in_scope, preview.changed) == (2, 2)
        assert preview.summary["tag_added"] == 2
        assert preview.summary["category_changed"] == 0
        assert {c["description"] for c in preview.changes} == {
            "Riverside Coffee", "RIVERSIDE COFFEE 0042",
        }
        assert all(c["kinds"] == ["tag_added"] for c in preview.changes)

        apply(db_path, rule["id"], dry_run=False, token=preview.token)
        after = by_desc(db_path)
        for description in ("Riverside Coffee", "RIVERSIDE COFFEE 0042"):
            assert tags_of(after[description]) == ["business"]
            for column in ("category_id", "payee", "notes", "book_json", "skip"):
                assert after[description][column] == before[description][column]
        assert after["Studio Supplies"] == before["Studio Supplies"]

    def test_the_dry_run_pages_through_every_change(self, db_path, tmp_path):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        rule = tag_rule(db_path)
        first = apply(db_path, rule["id"], dry_run=True, limit=1)
        second = apply(db_path, rule["id"], dry_run=True, limit=1, offset=1)
        assert first.changed == second.changed == 2
        assert len(first.changes) == len(second.changes) == 1
        assert first.changes[0]["id"] != second.changes[0]["id"]
        assert first.token == second.token

    def test_remapping_an_import_account_then_applying_follows_the_new_mapping(
        self, db_path, tmp_path,
    ):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        rule = tag_rule(db_path)
        studio = next(
            a for a in config_store.list_import_accounts(db_path)
            if a["source_account"] == STUDIO_CARD
        )
        config_store.update_import_account(
            db_path, studio["id"], ledgers={"household": "Assets:Example-Bank:Business"},
        )
        preview = apply(db_path, rule["id"], dry_run=True)
        assert "Studio Supplies" in {c["description"] for c in preview.changes}

    def test_a_stale_token_is_refused_and_writes_nothing(self, db_path, tmp_path):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        rule = tag_rule(db_path)
        preview = apply(db_path, rule["id"], dry_run=True)
        # A sync lands between the preview and the commit: what the commit
        # would write to that row is no longer what was shown.
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET tags_json = '[\"travel\"]' WHERE id = ?",
                (rows["Riverside Coffee"]["id"],),
            )
        before = stored(db_path)
        with pytest.raises(intake.ApplyPreviewStale):
            apply(db_path, rule["id"], dry_run=False, token=preview.token)
        assert stored(db_path) == before

    def test_user_rows_are_left_alone_unless_included_and_then_only_get_the_tag(
        self, db_path, tmp_path,
    ):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        category = a_category(db_path)
        mine = rows["Riverside Coffee"]["id"]
        with get_db(db_path) as conn:
            intake.reclassify(
                conn, mine, {"payee": "Mine", "category_id": category["id"]},
                **{k: v for k, v in config(db_path).items() if k != "rules"},
            )
        rule = tag_rule(db_path)

        left = apply(db_path, rule["id"], dry_run=True)
        assert left.summary["user_rows_left"] == 1
        assert mine not in {c["id"] for c in left.changes}
        apply(db_path, rule["id"], dry_run=False, token=left.token)
        assert tags_of(row(db_path, mine)) == []

        included = apply(db_path, rule["id"], dry_run=True, include_user=True)
        (change,) = [c for c in included.changes if c["id"] == mine]
        assert change["user"] is True
        assert included.summary["user_rows"] == 1
        apply(db_path, rule["id"], dry_run=False, include_user=True, token=included.token)
        after = row(db_path, mine)
        assert tags_of(after) == ["business"]
        assert (after["payee"], after["category_id"], after["class_method"]) == (
            "Mine", category["id"], "user",
        )

    def test_a_replacing_action_never_reaches_a_user_row(self, db_path, tmp_path):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        mine = rows["Riverside Coffee"]["id"]
        with get_db(db_path) as conn:
            intake.reclassify(
                conn, mine, {"payee": "Mine"},
                **{k: v for k, v in config(db_path).items() if k != "rules"},
            )
        rule = config_store.create_transaction_rule(
            db_path, source="", conditions=[BANK_PREFIX],
            actions=[{"type": "rename", "payee": "Example-Bank"}],
        )
        preview = apply(db_path, rule["id"], dry_run=True, include_user=True)
        assert mine not in {c["id"] for c in preview.changes}

    def test_a_hint_does_not_replace_a_firm_rules_category(self, db_path, tmp_path):
        three_accounts(db_path)
        firm_category = a_category(db_path, name="Firm", account="Expenses:Studio:Firm")
        config_store.create_transaction_rule(
            db_path, source=SOURCE, priority=50,
            conditions=[{"field": "account", "op": "exact", "value": EVERYDAY}],
            actions=[{"type": "category", "category_id": firm_category["id"]}],
        )
        rows = import_three(db_path, tmp_path)
        assert rows["Riverside Coffee"]["category_id"] == firm_category["id"]
        hint_category = a_category(db_path, name="Hinted", account="Expenses:Studio:Hinted")
        hint = config_store.create_transaction_rule(
            db_path, source="", priority=10, hint=True, conditions=[BANK_PREFIX],
            actions=[{"type": "category", "category_id": hint_category["id"]}],
        )
        preview = apply(db_path, hint["id"], dry_run=True)
        assert rows["Riverside Coffee"]["id"] not in {c["id"] for c in preview.changes}
        # The Monarch row had no category: the hint fills it.
        (monarch,) = [c for c in preview.changes if c["source"] == MONARCH]
        assert monarch["after"]["category_id"] == hint_category["id"]
        apply(db_path, hint["id"], dry_run=False, token=preview.token)
        assert row(db_path, monarch["id"])["class_method"] == "seed"

    def test_each_change_names_the_ledger_whose_booking_moves(self, db_path, tmp_path):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        rule = config_store.create_transaction_rule(
            db_path, source="", conditions=[BANK_PREFIX],
            actions=[{"type": "book", "ledger": "household", "slot": "posting",
                      "account": "Expenses:Example-Bank:Fees"}],
        )
        preview = apply(db_path, rule["id"], dry_run=True)
        assert preview.summary["booking_moved"] == {"household": 2}
        (booking,) = preview.changes[0]["bookings"]
        assert booking["ledger"] == "household"
        assert booking["after"]["posting"] == "Expenses:Example-Bank:Fees"
        assert booking["before"]["posting"] != "Expenses:Example-Bank:Fees"

    def test_a_hint_posting_does_not_undo_the_models_category(self, db_path, tmp_path):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        monarch = rows["RIVERSIDE COFFEE 0042"]["id"]
        picked = a_category(db_path, name="Picked", account="Expenses:Model:Pick")
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET class_method = 'model', category_id = ?,"
                " model_json = ?, firm_slots_json = '[]', book_json = '{}' WHERE id = ?",
                (picked["id"], json.dumps({"category_id": picked["id"]}), monarch),
            )
        hint = config_store.create_transaction_rule(
            db_path, source="", hint=True, conditions=[BANK_PREFIX],
            actions=[{"type": "book", "slot": "posting", "account": "Expenses:Hint"}],
        )
        preview = apply(db_path, hint["id"], dry_run=True)
        assert monarch not in {c["id"] for c in preview.changes}

    def test_a_skip_takes_the_row_out_of_the_uncategorized_card(self, db_path, tmp_path):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        target = rows["Riverside Coffee"]["id"]
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET category_id = NULL, book_json = '{}',"
                " review_flags_json = '[\"uncategorized\"]' WHERE id = ?", (target,),
            )
        rule = config_store.create_transaction_rule(
            db_path, source="", conditions=[BANK_PREFIX], actions=[{"type": "skip"}],
        )
        preview = apply(db_path, rule["id"], dry_run=True)
        apply(db_path, rule["id"], dry_run=False, token=preview.token)
        after = row(db_path, target)
        assert after["skip"] == 1
        assert "uncategorized" not in json.loads(after["review_flags_json"])

    def test_a_ledger_whose_entry_nothing_rewrites_is_not_listed_as_moving(
        self, db_path, tmp_path,
    ):
        three_accounts(db_path)
        rows = import_three(db_path, tmp_path)
        edited = rows["Riverside Coffee"]["id"]
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_bookings SET state = 'diverged' WHERE transaction_id = ?", (edited,),
            )
        rule = config_store.create_transaction_rule(
            db_path, source="", conditions=[BANK_PREFIX],
            actions=[{"type": "book", "slot": "posting", "account": "Expenses:Example-Bank:Fees"}],
        )
        preview = apply(db_path, rule["id"], dry_run=True)
        (change,) = [c for c in preview.changes if c["id"] == edited]
        assert change["bookings"] == []
        assert preview.summary["booking_moved"] == {"household": 1}


class TestThroughIntakeOps:
    def test_applying_needs_the_dry_runs_token(self, db_path, tmp_path):
        three_accounts(db_path)
        import_three(db_path, tmp_path)
        rule = tag_rule(db_path)
        ctx = ops_ctx(db_path)
        with pytest.raises(ValueError) as exc:
            intake_ops.apply_rule(ctx, rule["id"], dry_run=False)
        assert getattr(exc.value, "field", None) == "token"
        preview = intake_ops.apply_rule(ctx, rule["id"], dry_run=True)
        answer = intake_ops.apply_rule(ctx, rule["id"], dry_run=False, token=preview["token"])
        assert answer["changed"] == 2
        assert answer["booking"]["replaced"] == 2

    @pytest.mark.parametrize("field,kwargs", [
        ("limit", {"limit": 0}), ("limit", {"limit": 501}), ("offset", {"offset": -1}),
        ("limit", {"limit": True}),
    ])
    def test_a_bad_page_is_refused(self, db_path, field, kwargs):
        rule = tag_rule(db_path)
        with pytest.raises(ValueError) as exc:
            intake_ops.apply_rule(ops_ctx(db_path), rule["id"], dry_run=True, **kwargs)
        assert getattr(exc.value, "field", None) == field
