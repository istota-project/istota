"""The transaction store's intake: staging, preview, dedup and commit.

Every file here is a synthetic Fidelity Full View export built by
`tests/money/fullview_export.py`; merchants, accounts and figures are
invented. The database is a real `money.db` with the shipped seeds, so the
rules a row meets are the ones an import would meet.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from istota.money import config_store
from istota.money.core import intake
from istota.money.core.importers.base import NormalizedTransaction
from istota.money.core.transactions import load_import_rules
from istota.money.db import get_db, init_db, track_monarch_transactions_batch

from .fullview_export import Row, write_fullview_csv

SOURCE = "fidelity-fullview-csv"
EVERYDAY = "Everyday Card (Example Bank)"
STUDIO_CARD = "Studio Card (Other Bank)"
CHECKING = "Joint Checking (Example Bank)"
LEDGERS = ["household", "studio"]


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


def business_tag(db_path):
    """The seeded `business` tag; a fresh database has it."""
    assert "business" in {t["name"] for t in config_store.list_tags(db_path)}


def map_account(db_path, source_account, *, contra="Liabilities:Example:Everyday", **fields):
    return config_store.create_import_account(
        db_path, source=SOURCE, source_account=source_account,
        ledgers={"household": contra}, **fields,
    )


def setup(db_path, routes=None):
    """What a caller loads from the config store before calling intake."""
    loaded, dropped = load_import_rules(db_path, "household", SOURCE)
    assert dropped == []
    return {
        "ledgers": LEDGERS,
        "routes": config_store.list_ledger_routes(db_path) if routes is None else routes,
        "accounts": config_store.list_import_accounts(db_path),
        "rules": loaded.rules,
        "categories": loaded.categories,
    }


def stage(db_path, path, **kwargs):
    with get_db(db_path) as conn:
        return intake.stage_file(conn, path, **kwargs)


def preview(db_path, batch_id, **overrides):
    with get_db(db_path) as conn:
        return intake.preview(conn, batch_id, **{**setup(db_path), **overrides})


def commit(db_path, batch_id, **overrides):
    with get_db(db_path) as conn:
        return intake.commit_batch(conn, batch_id, **{**setup(db_path), **overrides})


def stored(db_path):
    with get_db(db_path) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM money_transactions ORDER BY id"
        ).fetchall()]


def count(db_path, table):
    with get_db(db_path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def export(tmp_path, rows, name="Transactions.csv", **kwargs):
    return write_fullview_csv(tmp_path / name, rows, **kwargs)


def coffee(date="Dec-02-2026", description="Riverside Coffee", amount="-4.50",
           account=EVERYDAY):
    return Row(description, date, "Food & Dining", "Coffee Shops", "EXPENSE",
               account, amount)


def txn(**fields):
    base = {
        "date": datetime(2026, 12, 2).date(), "amount": Decimal("-4.50"),
        "payee": "Riverside Coffee", "description": "Riverside Coffee",
        "account_name": EVERYDAY,
    }
    base.update(fields)
    return NormalizedTransaction(**base)


class TestFingerprint:
    def test_description_case_and_spacing_do_not_change_it(self):
        a = intake.fingerprint(txn(description="Riverside  Coffee "), SOURCE)
        b = intake.fingerprint(txn(description="RIVERSIDE coffee"), SOURCE)
        assert a == b
        assert len(a) == 64

    @pytest.mark.parametrize("change", [
        {"account_name": STUDIO_CARD},
        {"date": datetime(2026, 12, 3).date()},
        {"amount": Decimal("-4.51")},
        {"amount": Decimal("4.50")},
        {"description": "Riverside Coffee Two"},
    ])
    def test_each_keyed_field_changes_it(self, change):
        assert intake.fingerprint(txn(**change), SOURCE) != intake.fingerprint(txn(), SOURCE)

    def test_the_source_is_part_of_it(self):
        assert intake.fingerprint(txn(), SOURCE) != intake.fingerprint(txn(), "monarch-csv")

    def test_an_amount_written_with_fewer_places_is_the_same_amount(self):
        assert intake.fingerprint(txn(amount=Decimal("-4.5")), SOURCE) == (
            intake.fingerprint(txn(), SOURCE)
        )

    def test_field_boundaries_cannot_be_shifted(self):
        # A separator inside one field must not let two different rows meet.
        a = intake.fingerprint(txn(account_name="A|B", description="C"), SOURCE)
        b = intake.fingerprint(txn(account_name="A", description="B|C"), SOURCE)
        assert a != b

    def test_occurrences_are_numbered_in_file_order(self):
        assert intake.number_occurrences(["a", "b", "a", "a", "c", "b"]) == [1, 1, 2, 3, 1, 2]


class TestStaging:
    def test_stages_rows_without_storing_transactions(self, db_path, tmp_path):
        path = export(tmp_path, [coffee(), coffee(date="Dec-03-2026")])
        batch = stage(db_path, path, filename="Transactions.csv")
        assert batch.source == SOURCE
        assert batch.row_count == 2
        assert batch.filename == "Transactions.csv"
        assert len(batch.sha256) == 64
        assert count(db_path, "money_import_staged_rows") == 2
        assert count(db_path, "money_transactions") == 0
        with get_db(db_path) as conn:
            row = conn.execute(
                "SELECT state, source FROM money_import_batches WHERE id = ?",
                (batch.batch_id,),
            ).fetchone()
        assert (row["state"], row["source"]) == ("staged", SOURCE)

    def test_the_filename_defaults_to_the_path_name(self, db_path, tmp_path):
        batch = stage(db_path, export(tmp_path, [coffee()], name="Spending.csv"))
        assert batch.filename == "Spending.csv"

    def test_parse_errors_carry_line_and_column_but_no_value(self, db_path, tmp_path):
        bad = coffee(amount="12.3.4")
        path = export(tmp_path, [coffee(), bad])
        batch = stage(db_path, path)
        assert batch.row_count == 1
        assert len(batch.errors) == 1
        error = batch.errors[0]
        assert error["column"] == "Amount"
        assert error["line"] == 4
        assert "12.3.4" not in json.dumps(batch.errors)
        result = preview(db_path, batch.batch_id)
        assert result.parse_errors == batch.errors
        assert result.counts["parse_errors"] == 1

    def test_counts_rows_fidelity_renamed(self, db_path, tmp_path):
        rows = [coffee(), Row(modifications="Rule"), Row("Other", modifications="Rule")]
        batch = stage(db_path, export(tmp_path, rows))
        assert batch.renamed_by_fidelity == 2
        result = preview(db_path, batch.batch_id)
        assert result.counts["renamed_by_fidelity"] == 2
        assert "2 descriptions were rewritten by your Fidelity rules" in result.notices[0]

    def test_no_renamed_notice_without_renamed_rows(self, db_path, tmp_path):
        batch = stage(db_path, export(tmp_path, [coffee()]))
        assert preview(db_path, batch.batch_id).notices == []

    def test_an_undetectable_file_is_refused_naming_what_was_tried(self, db_path, tmp_path):
        path = tmp_path / "notes.csv"
        path.write_text("hello,world\n1,2\n")
        with pytest.raises(intake.StagingError) as exc:
            stage(db_path, path)
        assert SOURCE in str(exc.value)
        assert count(db_path, "money_import_batches") == 0

    def test_a_source_intake_cannot_parse_is_refused(self, db_path, tmp_path):
        path = export(tmp_path, [coffee()])
        with pytest.raises(intake.StagingError):
            stage(db_path, path, source="monarch-csv")
        assert count(db_path, "money_import_batches") == 0

    def test_a_file_with_no_header_is_refused(self, db_path, tmp_path):
        path = tmp_path / "t.csv"
        path.write_text("x\n")
        with pytest.raises(intake.StagingError):
            stage(db_path, path, source=SOURCE)

    def test_staging_a_committed_file_again_says_when_it_was_imported(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        path = export(tmp_path, [coffee()])
        first = stage(db_path, path)
        assert preview(db_path, first.batch_id).previously_imported_at is None
        commit(db_path, first.batch_id)
        second = stage(db_path, path)
        result = preview(db_path, second.batch_id)
        assert result.previously_imported_at is not None
        assert result.counts["already_imported"] == 1


class TestPreview:
    def test_unmapped_accounts_are_listed_with_rows_and_dates(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        rows = [
            coffee(),
            Row("Sample Software Co", "Dec-03-2026", "Business", "Software",
                "EXPENSE", STUDIO_CARD, "-21.00"),
            Row("Sample Hosting Co", "Nov-20-2026", "Business", "Software",
                "EXPENSE", STUDIO_CARD, "-9.00"),
        ]
        batch = stage(db_path, export(tmp_path, rows))
        result = preview(db_path, batch.batch_id)
        assert result.unmapped_accounts == [{
            "source_account": STUDIO_CARD, "rows": 2,
            "first_date": "2026-11-20", "last_date": "2026-12-03",
        }]
        assert result.counts["unmapped"] == 2
        assert result.counts["new"] == 1

    def test_rows_before_the_start_date_are_dropped(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY, starts_on="2026-12-01")
        rows = [coffee(date="Nov-30-2026"), coffee(date="Dec-01-2026")]
        result = preview(db_path, stage(db_path, export(tmp_path, rows)).batch_id)
        assert result.counts["before_start"] == 1
        assert result.counts["new"] == 1
        assert [r["date"] for r in result.rows] == ["2026-12-01"]

    def test_a_disabled_account_is_counted_per_account(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        map_account(db_path, CHECKING, enabled=False, label="Joint")
        rows = [
            coffee(),
            Row("Payroll Example Inc", "Nov-28-2026", "Income", "Paycheck",
                "INCOME", CHECKING, "2,450.00"),
            Row("Transfer Example", "Nov-29-2026", "Transfer", "Credit Card Payment",
                "TRANSFER", CHECKING, "-100.00"),
        ]
        result = preview(db_path, stage(db_path, export(tmp_path, rows)).batch_id)
        assert result.not_imported == [{"source_account": CHECKING, "label": "Joint", "rows": 2}]
        assert result.counts["not_imported"] == 2
        assert result.counts["unmapped"] == 0

    def test_rows_show_their_rule_classification(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        map_account(db_path, STUDIO_CARD)
        business_tag(db_path)
        user_rule = config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "SOFTWARE CO"}],
            actions=[{"type": "rename", "payee": "Sample Software"},
                     {"type": "tags", "add": ["business"]}],
        )
        rows = [
            coffee(),
            Row("Sample Software Co", "Dec-03-2026", "Business", "Software",
                "EXPENSE", STUDIO_CARD, "-21.00"),
            Row("Mystery Shop", "Dec-04-2026", "Uncharted", "Nothing Known",
                "EXPENSE", EVERYDAY, "-3.00"),
        ]
        result = preview(db_path, stage(db_path, export(tmp_path, rows)).batch_id)
        by_desc = {r["description"]: r for r in result.rows}

        seeded = by_desc["Riverside Coffee"]["classification"]
        assert seeded["class_method"] == "seed"
        assert seeded["category_label"]
        assert seeded["category_id"] is not None

        ruled = by_desc["Sample Software Co"]["classification"]
        assert ruled["class_method"] == "rule"
        assert ruled["payee"] == "Sample Software"
        assert ruled["tags"] == ["business"]
        assert ruled["rule_ids"] == [user_rule["id"]]

        unknown = by_desc["Mystery Shop"]["classification"]
        assert unknown["class_method"] == "none"
        assert unknown["category_id"] is None

    def test_preview_writes_nothing(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        batch = stage(db_path, export(tmp_path, [coffee(), coffee()]))
        preview(db_path, batch.batch_id)
        preview(db_path, batch.batch_id)
        assert count(db_path, "money_transactions") == 0
        assert count(db_path, "money_bookings") == 0
        assert count(db_path, "money_import_staged_rows") == 2
        with get_db(db_path) as conn:
            state = conn.execute(
                "SELECT state FROM money_import_batches WHERE id = ?", (batch.batch_id,),
            ).fetchone()[0]
        assert state == "staged"

    def test_an_unknown_batch_is_an_error(self, db_path):
        with pytest.raises(intake.BatchNotFound):
            preview(db_path, 999)


class TestDedup:
    def test_the_same_file_twice_stores_nothing_the_second_time(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        path = export(tmp_path, [coffee(), coffee(date="Dec-03-2026")])
        first = commit(db_path, stage(db_path, path).batch_id)
        assert first.inserted == 2
        again = stage(db_path, path)
        assert preview(db_path, again.batch_id).counts["new"] == 0
        second = commit(db_path, again.batch_id)
        assert second.inserted == 0
        assert second.already_imported == 2
        assert count(db_path, "money_transactions") == 2

    def test_two_identical_coffees_are_both_stored_and_never_again(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        two = export(tmp_path, [coffee(), coffee()], name="a.csv")
        assert commit(db_path, stage(db_path, two).batch_id).inserted == 2
        assert sorted(r["occurrence"] for r in stored(db_path)) == [1, 2]

        same_two = export(tmp_path, [coffee(), coffee()], name="b.csv")
        assert commit(db_path, stage(db_path, same_two).batch_id).inserted == 0

        three = export(tmp_path, [coffee(), coffee(), coffee()], name="c.csv")
        result = commit(db_path, stage(db_path, three).batch_id)
        assert result.inserted == 1
        assert sorted(r["occurrence"] for r in stored(db_path)) == [1, 2, 3]

    def test_overlapping_exports_store_only_the_new_rows(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        november = [coffee(date="Nov-15-2026"), coffee(date="Dec-01-2026"),
                    coffee(date="Dec-12-2026")]
        december = [coffee(date="Dec-01-2026"), coffee(date="Dec-12-2026"),
                    coffee(date="Jan-05-2027")]
        commit(db_path, stage(db_path, export(tmp_path, november, name="n.csv")).batch_id)
        batch = stage(db_path, export(tmp_path, december, name="d.csv"))
        result = preview(db_path, batch.batch_id)
        assert result.counts["already_imported"] == 2
        assert result.counts["new"] == 1
        # Dedup caught these; the near-duplicate check never sees them.
        assert result.counts["possible_duplicate"] == 0
        assert commit(db_path, batch.batch_id).inserted == 1
        assert sorted(r["txn_date"] for r in stored(db_path)) == [
            "2026-11-15", "2026-12-01", "2026-12-12", "2027-01-05",
        ]


class TestDuplicateCheck:
    def test_a_renamed_row_near_a_stored_one_is_a_possible_duplicate(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        commit(db_path, stage(db_path, export(tmp_path, [coffee()], name="a.csv")).batch_id)
        original = stored(db_path)[0]
        renamed = [coffee(date="Dec-04-2026", description="RIVERSIDE COFFEE #12")]
        batch = stage(db_path, export(tmp_path, renamed, name="b.csv"))
        result = preview(db_path, batch.batch_id)
        assert result.counts["possible_duplicate"] == 1
        row = result.rows[0]
        assert row["state"] == "possible_duplicate"
        assert row["duplicate_of"] == {"kind": "import", "id": original["id"]}

    @pytest.mark.parametrize("row", [
        coffee(date="Dec-06-2026", description="Riverside Coffee 2"),
        coffee(description="Riverside Coffee 2", amount="-4.60"),
        coffee(description="Riverside Coffee 2", account=STUDIO_CARD),
    ])
    def test_rows_outside_the_window_or_elsewhere_are_new(self, db_path, tmp_path, row):
        map_account(db_path, EVERYDAY)
        map_account(db_path, STUDIO_CARD)
        commit(db_path, stage(db_path, export(tmp_path, [coffee()], name="a.csv")).batch_id)
        result = preview(db_path, stage(db_path, export(tmp_path, [row], name="b.csv")).batch_id)
        assert result.counts["possible_duplicate"] == 0
        assert result.counts["new"] == 1

    def test_a_monarch_booking_on_the_household_contra_is_a_possible_duplicate(
        self, db_path, tmp_path,
    ):
        map_account(db_path, EVERYDAY, contra="Liabilities:Example:Everyday")
        with get_db(db_path) as conn:
            track_monarch_transactions_batch(conn, [{
                "id": "m-1", "amount": -4.5, "merchant": "Riverside",
                "posted_account": "Expenses:Food:Coffee",
                "contra_account": "Liabilities:Example:Everyday",
                "txn_date": "2026-12-01",
            }], profile="household")
            monarch_row_id = conn.execute(
                "SELECT id FROM monarch_synced_transactions"
            ).fetchone()[0]
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 1
        assert result.rows[0]["duplicate_of"] == {"kind": "monarch", "id": monarch_row_id}

    def test_the_household_contra_follows_the_route_that_takes_everything(
        self, db_path, tmp_path,
    ):
        business_tag(db_path)
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": "Equity:Owner-Contributions"},
            {"ledger": "household", "takes": "all",
             "default_contra": "Liabilities:Example:Fallback"},
        ], known_ledgers=LEDGERS)
        # No household account on the import account: the route's default contra.
        config_store.create_import_account(
            db_path, source=SOURCE, source_account=EVERYDAY,
            ledgers={"studio": "Liabilities:Example:Studio"},
        )
        with get_db(db_path) as conn:
            track_monarch_transactions_batch(conn, [{
                "id": "m-1", "amount": 4.5, "merchant": "Riverside",
                "contra_account": "Liabilities:Example:Fallback",
                "txn_date": "2026-12-04",
            }, {
                "id": "m-2", "amount": 4.5, "merchant": "Riverside",
                "contra_account": "Liabilities:Example:Studio",
                "txn_date": "2026-12-02",
            }], profile="p")
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 1
        with get_db(db_path) as conn:
            fallback_id = conn.execute(
                "SELECT id FROM monarch_synced_transactions WHERE monarch_transaction_id = 'm-1'"
            ).fetchone()[0]
        assert result.rows[0]["duplicate_of"] == {"kind": "monarch", "id": fallback_id}

    @pytest.mark.parametrize("change", [
        {"contra_account": "Liabilities:Example:Other"},
        {"amount": -4.6},
        {"txn_date": "2026-11-28"},
        {"recategorized": True},
    ])
    def test_monarch_rows_that_do_not_match_are_ignored(self, db_path, tmp_path, change):
        map_account(db_path, EVERYDAY, contra="Liabilities:Example:Everyday")
        monarch = {
            "id": "m-1", "amount": -4.5, "merchant": "Riverside",
            "contra_account": "Liabilities:Example:Everyday", "txn_date": "2026-12-01",
        }
        recategorized = change.pop("recategorized", False)
        monarch.update(change)
        with get_db(db_path) as conn:
            track_monarch_transactions_batch(conn, [monarch], profile="household")
            if recategorized:
                conn.execute(
                    "UPDATE monarch_synced_transactions SET recategorized_at = datetime('now')"
                )
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 0

    def test_rows_in_one_file_are_checked_against_the_store_before_the_commit(
        self, db_path, tmp_path,
    ):
        map_account(db_path, EVERYDAY)
        rows = [coffee(), coffee(date="Dec-03-2026", description="Hilltop Coffee")]
        batch = stage(db_path, export(tmp_path, rows))
        result = commit(db_path, batch.batch_id)
        assert result.inserted == 2
        assert result.possible_duplicates == 0
        assert all(json.loads(r["review_flags_json"]) != ["possible_duplicate"]
                   for r in stored(db_path))

    def test_a_possible_duplicate_is_stored_with_its_flag(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        commit(db_path, stage(db_path, export(tmp_path, [coffee()], name="a.csv")).batch_id)
        renamed = [coffee(date="Dec-03-2026", description="RIVERSIDE COFFEE POS")]
        result = commit(db_path, stage(db_path, export(tmp_path, renamed, name="b.csv")).batch_id)
        assert result.inserted == 1
        assert result.possible_duplicates == 1
        row = stored(db_path)[1]
        assert "possible_duplicate" in json.loads(row["review_flags_json"])

    def test_find_near_duplicates_answers_for_a_stored_row(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        commit(db_path, stage(db_path, export(tmp_path, [coffee()], name="a.csv")).batch_id)
        renamed = [coffee(date="Dec-03-2026", description="RIVERSIDE COFFEE POS")]
        commit(db_path, stage(db_path, export(tmp_path, renamed, name="b.csv")).batch_id)
        first, second = stored(db_path)
        with get_db(db_path) as conn:
            hit = intake.find_near_duplicate(
                conn, source=SOURCE, source_account=EVERYDAY,
                txn_date=second["txn_date"], amount=second["amount"],
                fingerprint=second["fingerprint"], contra=None,
            )
        assert hit == {"kind": "import", "id": first["id"]}


class TestCommit:
    def test_refuses_while_an_account_is_unmapped(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        rows = [coffee(), coffee(account=STUDIO_CARD)]
        batch = stage(db_path, export(tmp_path, rows))
        with pytest.raises(intake.UnmappedAccountsError) as exc:
            commit(db_path, batch.batch_id)
        assert exc.value.accounts == [STUDIO_CARD]
        assert count(db_path, "money_transactions") == 0
        assert count(db_path, "money_import_staged_rows") == 2

    def test_stores_and_classifies_rows_without_booking_them(self, db_path, tmp_path):
        ledger = tmp_path / "household.beancount"
        ledger.write_text('option "operating_currency" "USD"\n')
        before = ledger.read_bytes()
        map_account(db_path, EVERYDAY)
        map_account(db_path, STUDIO_CARD)
        business_tag(db_path)
        rule = config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "account", "op": "exact", "value": STUDIO_CARD}],
            actions=[{"type": "tags", "add": ["business"]},
                     {"type": "book", "ledger": "studio", "slot": "contra",
                      "account": "Liabilities:Example:Studio"}],
        )
        rows = [
            coffee(),
            Row("Sample Software Co", "Dec-03-2026", "Business", "Software",
                "EXPENSE", STUDIO_CARD, "-21.00"),
            Row("Mystery Shop", "Dec-04-2026", "Uncharted", "Nothing Known",
                "EXPENSE", EVERYDAY, "-3.00", "Rule"),
        ]
        batch = stage(db_path, export(tmp_path, rows), filename="t.csv")
        result = commit(db_path, batch.batch_id)

        assert result.inserted == 3
        assert result.by_method == {"seed": 1, "rule": 1, "none": 1}
        # Tags alone leave the software row without a category.
        assert result.uncategorized == 2
        assert count(db_path, "money_bookings") == 0
        assert count(db_path, "money_import_staged_rows") == 0
        assert ledger.read_bytes() == before

        rows_by_desc = {r["description"]: r for r in stored(db_path)}
        seeded = rows_by_desc["Riverside Coffee"]
        assert seeded["batch_id"] == batch.batch_id
        assert seeded["source"] == SOURCE
        assert seeded["source_account"] == EVERYDAY
        assert seeded["txn_date"] == "2026-12-02"
        assert seeded["amount"] == "-4.50"
        assert seeded["src_category"] == "Food & Dining"
        assert seeded["src_subcategory"] == "Coffee Shops"
        assert seeded["src_type"] == "expense"
        assert seeded["class_method"] == "seed"
        assert seeded["category_id"] is not None
        assert json.loads(seeded["review_flags_json"]) == []
        assert seeded["occurrence"] == 1
        assert seeded["created_at"] and seeded["updated_at"]

        ruled = rows_by_desc["Sample Software Co"]
        assert ruled["class_method"] == "rule"
        assert json.loads(ruled["tags_json"]) == ["business"]
        assert json.loads(ruled["rule_ids_json"]) == [rule["id"]]
        assert json.loads(ruled["review_flags_json"]) == ["uncategorized"]
        assert json.loads(ruled["book_json"]) == {
            "studio": {"contra": "Liabilities:Example:Studio"},
        }

        unknown = rows_by_desc["Mystery Shop"]
        assert unknown["class_method"] == "none"
        assert unknown["category_id"] is None
        assert json.loads(unknown["review_flags_json"]) == ["uncategorized"]
        assert json.loads(unknown["raw_json"]) == {"modifications": "Rule"}

        with get_db(db_path) as conn:
            b = dict(conn.execute(
                "SELECT * FROM money_import_batches WHERE id = ?", (batch.batch_id,),
            ).fetchone())
        assert b["state"] == "committed"
        assert b["committed_at"]
        counts = json.loads(b["counts_json"])
        assert counts["inserted"] == 3
        assert counts["rows"] == 3

    def test_a_rule_skip_is_stored_as_the_global_skip(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "coffee"}],
            actions=[{"type": "skip"}],
        )
        commit(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        row = stored(db_path)[0]
        assert row["skip"] == 1
        assert row["class_method"] == "rule"
        assert json.loads(row["review_flags_json"]) == []

    def test_a_ledger_skip_is_stored_per_ledger(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "coffee"}],
            actions=[{"type": "skip", "ledger": "Studio"}],
        )
        commit(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        row = stored(db_path)[0]
        assert row["skip"] == 0
        assert json.loads(row["skip_ledgers_json"]) == ["studio"]

    def test_before_start_and_disabled_rows_are_not_stored(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY, starts_on="2026-12-01")
        map_account(db_path, CHECKING, enabled=False)
        rows = [coffee(date="Nov-30-2026"), coffee(),
                Row("Payroll Example Inc", "Dec-01-2026", "Income", "Paycheck",
                    "INCOME", CHECKING, "2,450.00")]
        result = commit(db_path, stage(db_path, export(tmp_path, rows)).batch_id)
        assert result.inserted == 1
        assert result.before_start == 1
        assert result.not_imported == 1
        assert [r["txn_date"] for r in stored(db_path)] == ["2026-12-02"]

    def test_a_committed_batch_cannot_be_committed_again(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        batch = stage(db_path, export(tmp_path, [coffee()]))
        commit(db_path, batch.batch_id)
        with pytest.raises(intake.BatchStateError):
            commit(db_path, batch.batch_id)
        with pytest.raises(intake.BatchStateError):
            preview(db_path, batch.batch_id)

    def test_a_failed_commit_leaves_the_batch_staged(self, db_path, tmp_path, monkeypatch):
        map_account(db_path, EVERYDAY)
        batch = stage(db_path, export(tmp_path, [coffee(), coffee(date="Dec-03-2026")]))

        def boom(*args, **kwargs):
            raise RuntimeError("disk gone")

        monkeypatch.setattr(intake, "_insert_transaction", boom)
        with pytest.raises(RuntimeError):
            commit(db_path, batch.batch_id)
        assert count(db_path, "money_transactions") == 0
        assert count(db_path, "money_import_staged_rows") == 2
        monkeypatch.undo()
        assert commit(db_path, batch.batch_id).inserted == 2


class TestRoutesForHousehold:
    def test_no_routes_means_the_first_ledger_takes_everything(self):
        assert intake.effective_routes([], ["household", "studio"]) == [{
            "ledger": "household", "takes": "all", "tag": "",
            "default_contra": "", "hold_model_routing": True,
        }]
        assert intake.household_ledger([], ["Household", "studio"]) == "household"

    def test_the_route_taking_everything_is_the_household(self):
        routes = [
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": "Equity:X", "hold_model_routing": True},
            {"ledger": "household", "takes": "all", "tag": "",
             "default_contra": "", "hold_model_routing": True},
        ]
        assert intake.effective_routes(routes, LEDGERS) == routes
        assert intake.household_ledger(routes, LEDGERS) == "household"

    def test_only_tagged_routes_leave_no_household(self):
        routes = [{"ledger": "studio", "takes": "tagged", "tag": "business",
                   "default_contra": "Equity:X", "hold_model_routing": True}]
        assert intake.household_ledger(routes, LEDGERS) is None

    def test_no_ledgers_and_no_routes(self):
        assert intake.effective_routes([], []) == []
        assert intake.household_ledger([], []) is None

    def test_rows_taking_nothing_and_archived_routes_do_not_route(self):
        routes = [
            {"ledger": "studio", "takes": "tagged", "tag": "business",
             "default_contra": "Equity:X", "hold_model_routing": True,
             "archived_at": "2026-12-12T00:00:00Z"},
            {"ledger": "household", "takes": "none", "tag": "",
             "default_contra": "", "hold_model_routing": True,
             "archived_at": "2026-12-12T00:00:00Z"},
        ]
        # Both are archived: nothing routes, and the fallback passes them over.
        assert intake.effective_routes(routes, LEDGERS) == []
        assert intake.household_ledger(routes, ["household", "studio", "aside"]) == "aside"
        live = [{**routes[0], "archived_at": None}, routes[1]]
        assert [r["ledger"] for r in intake.effective_routes(live, LEDGERS)] == ["studio"]


class TestSweep:
    def _age(self, db_path, batch_id, hours):
        when = datetime.now(timezone.utc) - timedelta(hours=hours)
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_import_batches SET created_at = ? WHERE id = ?",
                (when.strftime("%Y-%m-%dT%H:%M:%SZ"), batch_id),
            )

    def test_removes_only_staged_batches_older_than_a_day(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        old = stage(db_path, export(tmp_path, [coffee()], name="a.csv"))
        fresh = stage(db_path, export(tmp_path, [coffee()], name="b.csv"))
        done = stage(db_path, export(tmp_path, [coffee(date="Dec-05-2026")], name="c.csv"))
        commit(db_path, done.batch_id)
        self._age(db_path, old.batch_id, 25)
        self._age(db_path, done.batch_id, 48)

        with get_db(db_path) as conn:
            assert intake.sweep_stale_batches(conn) == 1
        with get_db(db_path) as conn:
            ids = {r[0] for r in conn.execute("SELECT id FROM money_import_batches")}
            staged = {r[0] for r in conn.execute(
                "SELECT DISTINCT batch_id FROM money_import_staged_rows"
            )}
        assert ids == {fresh.batch_id, done.batch_id}
        assert staged == {fresh.batch_id}
        assert count(db_path, "money_transactions") == 1

    def test_run_scheduled_sweeps_stale_batches(self, db_path, tmp_path):
        from click.testing import CliRunner

        from istota.money.cli import Context, UserContext, cli

        old = stage(db_path, export(tmp_path, [coffee()], name="a.csv"))
        self._age(db_path, old.batch_id, 30)
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = Context()
        obj.users["default"] = UserContext(
            data_dir=tmp_path, ledgers=[{"name": "main", "path": ledger}], db_path=db_path,
        )
        obj.activate_user("default")
        result = CliRunner().invoke(cli, ["-u", "default", "run-scheduled"], obj=obj)
        assert result.exit_code == 0, result.output
        out = json.loads(result.output)
        assert out["import_staging_swept"] == 1
        assert count(db_path, "money_import_batches") == 0
