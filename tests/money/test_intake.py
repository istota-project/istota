"""The transaction store's intake: staging, preview, dedup and commit.

Every file here is a synthetic Fidelity Full View export built by
`tests/money/fullview_export.py`; merchants, accounts and figures are
invented. The database is a real `money.db` with the shipped seeds, so the
rules a row meets are the ones an import would meet.
"""

from __future__ import annotations

import json
import sqlite3
import re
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


LEDGER_TEXT = 'option "title" "{name}"\noption "operating_currency" "USD"\n'


def ledger_files(db_path):
    """Real ledger files beside the database, made once: what `ctx.ledgers` holds."""
    folder = db_path.parent / "ledgers"
    if not folder.exists():
        folder.mkdir()
        for name in LEDGERS:
            (folder / f"{name}.beancount").write_text(LEDGER_TEXT.format(name=name))
    return [{"name": name, "path": folder / f"{name}.beancount"} for name in LEDGERS]


def ledger_path(db_path, name):
    return db_path.parent / "ledgers" / f"{name}.beancount"


def setup(db_path, routes=None):
    """What a caller loads from the config store before calling intake."""
    loaded, dropped = load_import_rules(db_path, "household", SOURCE)
    assert dropped == []
    return {
        "ledgers": ledger_files(db_path),
        "routes": config_store.list_ledger_settings(db_path) if routes is None else routes,
        "accounts": config_store.list_import_accounts(db_path),
        "rules": loaded.rules,
        "categories": loaded.categories,
    }


def booking_config(db_path, **overrides):
    """The config `sync_bookings` and its callers take: `setup` without the rules."""
    config = {**setup(db_path), **overrides}
    config.pop("rules")
    return config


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
    return Row(description, date, "Food", "Restaurants, convenience & coffee",
               "EXPENSE", account, amount)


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

    def test_a_usd_fingerprint_is_what_it_was_before_currencies(self):
        # Computed before the column existed: a stored USD row must keep matching.
        before = "7bdbf1fdeacf31b7fe4805788530ce0d8d95aa3bf24741e3fc86617d9b4c1a9c"
        assert intake.fingerprint(txn(), SOURCE) == before
        assert intake.fingerprint(txn(currency="USD"), SOURCE) == before

    def test_another_currency_is_part_of_it(self):
        pln = intake.fingerprint(txn(currency="PLN"), SOURCE)
        assert pln != intake.fingerprint(txn(), SOURCE)
        assert pln != intake.fingerprint(txn(currency="EUR"), SOURCE)

    def test_a_staged_row_keeps_its_currency_and_an_older_one_reads_usd(self):
        staged = intake._txn_to_json(txn(currency="PLN"))
        assert intake._txn_from_json(staged).currency == "PLN"
        older = json.loads(staged)
        del older["currency"]
        assert intake._txn_from_json(json.dumps(older)).currency == "USD"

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


STANDARD = "standard-csv"
STANDARD_CARD = "Example Card 4821"


def standard_csv(tmp_path, rows, name="statement.csv", extra_header=""):
    """A hand-written standard CSV: `(date, amount, description)` per row."""
    header = "date,amount,description,account" + extra_header
    filler = "," * extra_header.count(",")
    lines = [header] + [
        f"{day},{amount},{description},{STANDARD_CARD}{filler}"
        for day, amount, description in rows
    ]
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestStandardCsv:
    """A standard CSV goes through the same staging, preview and commit as Full View."""

    def map_card(self, db_path):
        return config_store.create_import_account(
            db_path, source=STANDARD, source_account=STANDARD_CARD,
            ledgers={"household": "Liabilities:Example:Card"},
        )

    def test_staged_previewed_and_committed(self, db_path, tmp_path):
        path = standard_csv(tmp_path, [
            ("2026-12-02", "-4.50", "Riverside Coffee"),
            ("2026-12-03", "-21.07", "Example Grocer"),
            ("2026-12-04", "bad", "Example Books"),
        ])
        batch = stage(db_path, path)
        assert (batch.source, batch.row_count) == (STANDARD, 2)
        assert [(e["line"], e["column"]) for e in batch.errors] == [(4, "amount")]

        result = preview(db_path, batch.batch_id)
        assert result.unmapped_accounts[0]["source_account"] == STANDARD_CARD
        assert result.notices == []

        self.map_card(db_path)
        assert preview(db_path, batch.batch_id).counts["new"] == 2
        assert commit(db_path, batch.batch_id).inserted == 2
        rows = stored(db_path)
        assert {r["source"] for r in rows} == {STANDARD}
        assert {r["source_account"] for r in rows} == {STANDARD_CARD}
        text = ledger_path(db_path, "household").read_text()
        assert "Liabilities:Example:Card" in text
        assert "21.07 USD" in text

    def test_rows_book_in_their_own_currency_and_the_account_currency_fills_and_refuses(
        self, db_path, tmp_path,
    ):
        account = self.map_card(db_path)
        config_store.update_import_account(db_path, account["id"], currency="PLN")
        path = tmp_path / "pko.csv"
        path.write_text(
            "date,amount,description,account,currency\n"
            f"2026-12-02,-40.00,Example Piekarnia,{STANDARD_CARD},\n"
            f"2026-12-03,-12.50,Example Kiosk,{STANDARD_CARD},pln\n"
            f"2026-12-04,-9.00,Example Cafe,{STANDARD_CARD},EUR\n",
            encoding="utf-8",
        )
        batch = stage(db_path, path)
        assert batch.row_count == 2
        assert [(e["line"], e["column"], e["message"]) for e in batch.errors] == [
            (4, "currency", "This account is set to PLN; the row is in EUR"),
        ]
        rows = preview(db_path, batch.batch_id).rows
        assert [r["currency"] for r in rows] == ["PLN", "PLN"]

        assert commit(db_path, batch.batch_id).inserted == 2
        assert {r["currency"] for r in stored(db_path)} == {"PLN"}
        text = ledger_path(db_path, "household").read_text()
        assert "40.00 PLN" in text and "12.50 PLN" in text
        assert imported_view(db_path, stored(db_path)[0]["id"])["currency"] == "PLN"
        check_clean(db_path, "household")

    def test_an_overlapping_file_stores_nothing_twice(self, db_path, tmp_path):
        self.map_card(db_path)
        november = standard_csv(tmp_path, [
            ("2026-11-28", "-4.50", "Riverside Coffee"),
            ("2026-12-01", "-9.00", "Example Bakery"),
        ], name="november.csv")
        december = standard_csv(tmp_path, [
            ("2026-12-01", "-9.00", "Example Bakery"),
            ("2026-12-05", "-12.00", "Example Books"),
        ], name="december.csv")
        assert commit(db_path, stage(db_path, november).batch_id).inserted == 2
        batch = stage(db_path, december)
        result = preview(db_path, batch.batch_id)
        assert (result.counts["already_imported"], result.counts["new"]) == (1, 1)
        assert commit(db_path, batch.batch_id).inserted == 1
        assert count(db_path, "money_transactions") == 3

    def test_ignored_columns_are_named_in_a_notice(self, db_path, tmp_path):
        path = standard_csv(
            tmp_path, [("2026-12-02", "-4.50", "Riverside Coffee")],
            extra_header=",Balance,Memo",
        )
        batch = stage(db_path, path)
        notices = preview(db_path, batch.batch_id).notices
        assert len(notices) == 1
        assert "Balance, Memo" in notices[0]

    def test_a_refused_file_names_both_sources(self, db_path, tmp_path):
        path = tmp_path / "notes.csv"
        path.write_text("Date,Amount,Description,Account\n12/01/2026,-4.50,x,y\n")
        with pytest.raises(intake.StagingError) as exc:
            stage(db_path, path)
        assert SOURCE in str(exc.value)
        assert STANDARD in str(exc.value)


class TestConvertedFile:
    """A bank export converted to a standard CSV, then staged like any file."""

    account = "Example Checking 0042"

    def conversion_id(self, db_path, tmp_path):
        """The second month of a bank: its saved layout converts the file, no model."""
        from istota.money.core.conversion import convert, layouts
        from istota.money.core.conversion import store as conversion_store

        from . import statement_files as sf

        layout = layouts.validate_layout(sf.checking_layout(), sf.CHECKING_HEADER)
        path = sf.write(tmp_path / "Checking.csv", sf.checking_csv())
        with get_db(db_path) as conn:
            conversion_store.save_layout(
                conn, signature=layouts.signature(",", sf.CHECKING_HEADER),
                label="Example Bank checking CSV", layout=layout, account=self.account,
            )
            result = convert.convert_deterministic(conn, path, convert.classify_file(path))
            return conversion_store.create_conversion(
                conn, filename=path.name, data=path.read_bytes(), kind="delimited",
                result=result,
            )

    def test_stage_file_records_the_conversion_in_counts(self, db_path, tmp_path):
        path = standard_csv(tmp_path, [("2026-12-02", "-4.50", "Riverside Coffee")])
        conversion = {
            "id": 7, "method": "layout", "filename": "Checking.csv",
            "sha256": "0" * 64, "layout_id": 3,
        }
        batch = stage(db_path, path, source=STANDARD, filename="Checking.csv",
                      conversion=conversion)
        assert batch.filename == "Checking.csv"
        plain = stage(db_path, path)
        with get_db(db_path) as conn:
            assert intake.batch_status(conn, batch.batch_id)["counts"]["conversion"] == conversion
            assert "conversion" not in intake.batch_status(conn, plain.batch_id)["counts"]

    def test_staged_previewed_committed_and_its_csv_cleared(self, db_path, tmp_path):
        from istota.money.core.conversion import store as conversion_store

        conversion_id = self.conversion_id(db_path, tmp_path)
        with get_db(db_path) as conn:
            batch = conversion_store.stage_conversion(conn, conversion_id, account=self.account)
        assert (batch.source, batch.filename) == (STANDARD, "Checking.csv")

        result = preview(db_path, batch.batch_id)
        assert result.unmapped_accounts[0]["source_account"] == self.account
        config_store.create_import_account(
            db_path, source=STANDARD, source_account=self.account,
            ledgers={"household": "Assets:Example:Checking"},
        )
        assert preview(db_path, batch.batch_id).counts["new"] == 5
        assert commit(db_path, batch.batch_id).inserted == 5
        rows = stored(db_path)
        assert {(r["source"], r["source_account"]) for r in rows} == {(STANDARD, self.account)}
        assert sorted(r["amount"] for r in rows)[0] == "-1021.07"
        assert "Assets:Example:Checking" in ledger_path(db_path, "household").read_text()

        with get_db(db_path) as conn:
            converted = conversion_store.get_conversion(conn, conversion_id)
            assert converted["csv_text"] is None
            assert converted["state"] == "staged"
            again = self.conversion_id(db_path, tmp_path)
            view = conversion_store.conversion_view(conn, again)
        assert view["previously_imported_at"] is not None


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

    def test_a_legacy_monarch_booking_is_not_checked_here(self, db_path, tmp_path):
        # The legacy check belongs to the ledger that adopts the profile, not
        # to the store's duplicate check: a synced row on the same contra,
        # amount and date no longer holds a file row.
        map_account(db_path, EVERYDAY, contra="Liabilities:Example:Everyday")
        with get_db(db_path) as conn:
            track_monarch_transactions_batch(conn, [{
                "id": "m-1", "amount": -4.5, "merchant": "Riverside",
                "posted_account": "Expenses:Food:Coffee",
                "contra_account": "Liabilities:Example:Everyday",
                "txn_date": "2026-12-01",
            }], profile="household")
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 0
        assert result.counts["new"] == 1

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
                fingerprint=second["fingerprint"],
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

    def test_stores_and_classifies_rows(self, db_path, tmp_path):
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
        assert count(db_path, "money_import_staged_rows") == 0

        rows_by_desc = {r["description"]: r for r in stored(db_path)}
        seeded = rows_by_desc["Riverside Coffee"]
        assert seeded["batch_id"] == batch.batch_id
        assert seeded["source"] == SOURCE
        assert seeded["source_account"] == EVERYDAY
        assert seeded["txn_date"] == "2026-12-02"
        assert seeded["amount"] == "-4.50"
        assert seeded["src_category"] == "Food"
        assert seeded["src_subcategory"] == "Restaurants, convenience & coffee"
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
            "books_from": None, "adopts_profile": "",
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


# -----------------------------------------------------------------------------
# Booking. Real ledger files beside the database, checked with bean-check.
# -----------------------------------------------------------------------------

BUSINESS_CONTRA = "Equity:Owner-Contributions"
HOUSEHOLD_CONTRA = "Liabilities:Example:Everyday"


def two_routes(db_path, *, hold=True):
    business_tag(db_path)
    config_store.replace_ledger_routes(db_path, [
        {"ledger": "household", "takes": "all"},
        {"ledger": "studio", "takes": "tagged", "tag": "business",
         "default_contra": BUSINESS_CONTRA, "hold_model_routing": hold},
    ], known_ledgers=LEDGERS)


def software_rule(db_path):
    business_tag(db_path)
    return config_store.create_transaction_rule(
        db_path, source=SOURCE,
        conditions=[{"field": "description", "op": "contains", "value": "SOFTWARE CO"}],
        actions=[{"type": "rename", "payee": "Sample Software"},
                 {"type": "tags", "add": ["business"]}],
    )


def a_category(db_path, name="Supplies", account="Expenses:Studio:Supplies"):
    return config_store.create_category(
        db_path, name=name, group_name="Studio", kind="expense", account=account,
    )


def software(date="Dec-03-2026", amount="-21.00", account=EVERYDAY):
    return Row("Sample Software Co", date, "Business", "Software", "EXPENSE", account, amount)


def mystery(date="Dec-04-2026"):
    return Row("Mystery Shop", date, "Uncharted", "Nothing Known", "EXPENSE", EVERYDAY, "-3.00")


def import_rows(db_path, tmp_path, rows, name="t.csv", **overrides):
    batch = stage(db_path, export(tmp_path, rows, name=name))
    return commit(db_path, batch.batch_id, **overrides)


def ref(txn_id):
    return f"{SOURCE}:{txn_id}"


def imported_entries(db_path, name):
    """The ledger's transactions that carry an import-ref, as lists by ref."""
    from beancount.core.data import Transaction

    from istota.money.core.bean_guard import load_ledger

    entries, _errors, _ = load_ledger(ledger_path(db_path, name))
    out: dict[str, list] = {}
    for entry in entries:
        if isinstance(entry, Transaction) and "import-ref" in entry.meta:
            out.setdefault(entry.meta["import-ref"], []).append(entry)
    return out


def one_entry(db_path, name, txn_id):
    found = imported_entries(db_path, name).get(ref(txn_id), [])
    assert len(found) == 1, found
    return found[0]


def accounts_of(entry):
    return {posting.account for posting in entry.postings}


def entry_text(entry):
    """An entry as beancount prints it, with no file position."""
    from beancount.parser import printer

    return printer.format_entry(entry)


def check_clean(db_path, *names):
    from istota.money.core.ledger import run_bean_check

    for name in names:
        ok, errors = run_bean_check(ledger_path(db_path, name))
        assert ok, (name, errors)


def bookings(db_path, txn_id):
    with get_db(db_path) as conn:
        return {r["ledger"]: dict(r) for r in conn.execute(
            "SELECT * FROM money_bookings WHERE transaction_id = ?", (txn_id,),
        ).fetchall()}


def row(db_path, txn_id):
    with get_db(db_path) as conn:
        return dict(conn.execute(
            "SELECT * FROM money_transactions WHERE id = ?", (txn_id,),
        ).fetchone())


def flags(db_path, txn_id):
    return json.loads(row(db_path, txn_id)["review_flags_json"])


def update_row(db_path, txn_id, **columns):
    sets = ", ".join(f"{column} = ?" for column in columns)
    with get_db(db_path) as conn:
        conn.execute(
            f"UPDATE money_transactions SET {sets} WHERE id = ?",
            (*columns.values(), txn_id),
        )


def sync(db_path, txn_id, **overrides):
    with get_db(db_path) as conn:
        return intake.sync_bookings(conn, txn_id, **booking_config(db_path, **overrides))


def ledger_bytes(db_path):
    return {name: ledger_path(db_path, name).read_bytes() for name in LEDGERS}


def assert_store_matches_ledgers(db_path):
    """Every booked booking is one entry in its ledger, and every imported
    entry in a ledger is a stored row's booked booking."""
    with get_db(db_path) as conn:
        booked = {
            (r["ledger"], r["entry_id"]): r["transaction_id"]
            for r in conn.execute("SELECT * FROM money_bookings WHERE state = 'booked'")
        }
    found = {}
    for name in LEDGERS:
        for import_ref, entries in imported_entries(db_path, name).items():
            for entry in entries:
                found[(name, entry.meta["id"])] = import_ref
    assert {key: ref(txn_id) for key, txn_id in booked.items()} == found


class TestTargetLedgers:
    ROUTES = [
        {"ledger": "household", "takes": "all", "tag": "", "default_contra": "",
         "hold_model_routing": True, "archived_at": None},
        {"ledger": "studio", "takes": "tagged", "tag": "business",
         "default_contra": BUSINESS_CONTRA, "hold_model_routing": True, "archived_at": None},
    ]

    @staticmethod
    def cls(**fields):
        from istota.money.core.rules import Classification

        return Classification(**fields)

    def test_no_routes_books_into_the_first_ledger(self):
        assert intake.target_ledgers(self.cls(), [], LEDGERS).ledgers == ["household"]

    def test_an_untagged_row_goes_to_the_ledger_taking_everything(self):
        assert intake.target_ledgers(self.cls(), self.ROUTES, LEDGERS).ledgers == ["household"]

    def test_the_routing_tag_adds_the_tagged_ledger(self):
        targets = intake.target_ledgers(self.cls(tags=("business",)), self.ROUTES, LEDGERS)
        assert targets.ledgers == ["household", "studio"]
        assert targets.routes[1]["default_contra"] == BUSINESS_CONTRA

    def test_tags_compare_ignoring_case(self):
        routes = [self.ROUTES[0], {**self.ROUTES[1], "tag": "Business"}]
        targets = intake.target_ledgers(self.cls(tags=("business",)), routes, LEDGERS)
        assert targets.ledgers == ["household", "studio"]

    def test_a_skip_books_nowhere(self):
        targets = intake.target_ledgers(
            self.cls(skip=True, tags=("business",)), self.ROUTES, LEDGERS,
        )
        assert targets.ledgers == []

    def test_a_ledger_skip_leaves_that_ledger_out(self):
        cls = self.cls(tags=("business",), skip_ledgers=frozenset({"household"}))
        assert intake.target_ledgers(cls, self.ROUTES, LEDGERS).ledgers == ["studio"]

    def test_a_ledger_taking_nothing_does_not_route(self):
        routes = [{**self.ROUTES[0], "takes": "none"}, self.ROUTES[1]]
        assert intake.target_ledgers(self.cls(), routes, LEDGERS).ledgers == []
        tagged = intake.target_ledgers(self.cls(tags=("business",)), routes, LEDGERS)
        assert tagged.ledgers == ["studio"]

    def test_an_archived_route_is_left_out_and_counted(self):
        routes = [self.ROUTES[0], {**self.ROUTES[1], "archived_at": "2026-12-12T00:00:00Z"}]
        targets = intake.target_ledgers(self.cls(tags=("business",)), routes, LEDGERS)
        assert targets.ledgers == ["household"]
        assert targets.archived == ["studio"]
        untagged = intake.target_ledgers(self.cls(), routes, LEDGERS)
        assert untagged.archived == []

    def test_a_route_to_a_ledger_that_is_not_there_is_missing(self):
        targets = intake.target_ledgers(self.cls(tags=("business",)), self.ROUTES, ["household"])
        assert targets.ledgers == ["household"]
        assert targets.missing == ["studio"]


class TestPreviewLedgers:
    def test_each_row_names_the_ledgers_it_would_book_into(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        batch = stage(db_path, export(tmp_path, [coffee(), software()]))
        rows = {r["description"]: r for r in preview(db_path, batch.batch_id).rows}
        booked = {"held": False, "state": "book", "reason": ""}
        assert rows["Riverside Coffee"]["ledgers"] == [{"ledger": "household", **booked}]
        assert rows["Sample Software Co"]["ledgers"] == [
            {"ledger": "household", **booked}, {"ledger": "studio", **booked},
        ]
        assert count(db_path, "money_bookings") == 0


class TestCommitBooks:
    def test_books_each_row_into_the_ledgers_it_routes_to(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee(), software()])
        assert result.booking.appended == 3
        assert result.booking.failed == {}
        coffee_id, software_id = (r["id"] for r in stored(db_path))

        assert set(imported_entries(db_path, "household")) == {ref(coffee_id), ref(software_id)}
        assert set(imported_entries(db_path, "studio")) == {ref(software_id)}
        studio = one_entry(db_path, "studio", software_id)
        household = one_entry(db_path, "household", software_id)
        assert studio.payee == "Sample Software"
        assert studio.tags == {"business"}
        assert BUSINESS_CONTRA in accounts_of(studio)
        assert HOUSEHOLD_CONTRA in accounts_of(household)
        assert studio.meta["id"] != household.meta["id"]
        check_clean(db_path, "household", "studio")

        booked = bookings(db_path, software_id)
        assert booked["studio"]["state"] == "booked"
        assert booked["studio"]["entry_id"] == studio.meta["id"]
        assert booked["studio"]["contra_account"] == BUSINESS_CONTRA
        assert booked["studio"]["booked_at"]
        assert booked["household"]["entry_id"] == household.meta["id"]
        assert set(bookings(db_path, coffee_id)) == {"household"}

    def test_payee_narration_and_accounts_follow_the_classification(self, db_path, tmp_path):
        from istota.money.core.transactions import uncategorized_account

        map_account(db_path, EVERYDAY)
        config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "coffee"}],
            actions=[{"type": "notes", "notes": "Morning coffee"}],
        )
        import_rows(db_path, tmp_path, [coffee(), mystery()])
        coffee_row, mystery_row = stored(db_path)
        categories = config_store.load_categories(db_path)

        coffee_entry = one_entry(db_path, "household", coffee_row["id"])
        assert coffee_entry.payee == "Riverside Coffee"
        assert coffee_entry.narration == "Morning coffee"
        assert categories[coffee_row["category_id"]].account in accounts_of(coffee_entry)

        mystery_entry = one_entry(db_path, "household", mystery_row["id"])
        assert mystery_entry.narration == "Uncharted"
        assert uncategorized_account("Uncharted") in accounts_of(mystery_entry)
        assert flags(db_path, mystery_row["id"]) == ["uncategorized"]
        check_clean(db_path, "household")

    def test_the_import_accounts_contra_wins_over_the_routes_default(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        config_store.create_import_account(
            db_path, source=SOURCE, source_account=STUDIO_CARD,
            ledgers={"household": "Liabilities:Example:Studio-Card",
                     "studio": "Liabilities:Example:Studio-Card"},
        )
        import_rows(db_path, tmp_path, [software(account=STUDIO_CARD)])
        txn_id = stored(db_path)[0]["id"]
        assert "Liabilities:Example:Studio-Card" in accounts_of(one_entry(db_path, "studio", txn_id))

    def test_a_possible_duplicate_is_stored_but_not_booked(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee()], name="a.csv")
        result = import_rows(
            db_path, tmp_path, [coffee(date="Dec-03-2026", description="RIVERSIDE COFFEE POS")],
            name="b.csv",
        )
        assert result.possible_duplicates == 1
        assert result.booking.waiting_duplicates == 1
        duplicate = stored(db_path)[1]
        assert bookings(db_path, duplicate["id"]) == {}
        assert ref(duplicate["id"]) not in imported_entries(db_path, "household")

    def test_a_skipped_row_is_not_booked(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "coffee"}],
            actions=[{"type": "skip"}],
        )
        ledger_files(db_path)
        before = ledger_bytes(db_path)
        result = import_rows(db_path, tmp_path, [coffee()])
        assert result.booking.appended == 0
        assert ledger_bytes(db_path) == before

    def test_a_failed_check_restores_that_ledger_and_a_retry_books_it(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        studio = ledger_path(db_path, "studio")
        ledger_files(db_path)
        # A balance assertion the entry breaks makes it fail the check. (An
        # `open` excluding its currency would hold it instead: TestCurrency.)
        studio.write_text(
            LEDGER_TEXT.format(name="studio") + f"2000-01-01 open {BUSINESS_CONTRA}\n"
            f"2026-12-31 balance {BUSINESS_CONTRA} 0.00 USD\n"
        )
        before = studio.read_bytes()
        result = import_rows(db_path, tmp_path, [software()])
        txn_id = stored(db_path)[0]["id"]
        assert list(result.booking.failed) == ["studio"]
        assert result.booking.failed["studio"]
        assert studio.read_bytes() == before
        assert set(bookings(db_path, txn_id)) == {"household"}
        one_entry(db_path, "household", txn_id)

        studio.write_text(LEDGER_TEXT.format(name="studio"))
        with get_db(db_path) as conn:
            retry = intake.sync_batch(conn, result.batch_id, **booking_config(db_path))
        assert retry.appended == 1
        assert retry.unchanged == 1
        assert bookings(db_path, txn_id)["studio"]["state"] == "booked"
        check_clean(db_path, "household", "studio")

    def test_a_route_to_a_missing_ledger_is_skipped_with_a_warning(self, db_path, tmp_path):
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        routes = TestTargetLedgers.ROUTES + [{
            "ledger": "gone", "takes": "tagged", "tag": "business",
            "default_contra": BUSINESS_CONTRA, "hold_model_routing": True, "archived_at": None,
        }]
        result = import_rows(db_path, tmp_path, [software()], routes=routes)
        assert result.booking.missing == {"gone": 1}
        assert any("gone" in warning for warning in result.booking.warnings)
        assert result.booking.appended == 2

    def test_an_archived_route_is_counted_and_left_alone(self, db_path, tmp_path):
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        routes = [TestTargetLedgers.ROUTES[0],
                  {**TestTargetLedgers.ROUTES[1], "archived_at": "2026-12-12T00:00:00Z"}]
        before = ledger_files(db_path)[1]["path"].read_bytes()
        result = import_rows(db_path, tmp_path, [software(), coffee()], routes=routes)
        assert result.booking.archived == {"studio": 1}
        assert result.booking.appended == 2
        assert ledger_path(db_path, "studio").read_bytes() == before

    def test_a_ledger_file_that_is_gone_fails_alone(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        ledger_files(db_path)
        ledger_path(db_path, "studio").unlink()
        result = import_rows(db_path, tmp_path, [software()])
        txn_id = stored(db_path)[0]["id"]
        assert list(result.booking.failed) == ["studio"]
        assert set(bookings(db_path, txn_id)) == {"household"}

    def test_the_batch_counts_record_the_booking(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        with get_db(db_path) as conn:
            counts = json.loads(conn.execute(
                "SELECT counts_json FROM money_import_batches WHERE id = ?", (result.batch_id,),
            ).fetchone()[0])
        assert counts["booking"]["appended"] == 1
        assert counts["booking"]["failed"] == {}


class TestSyncBookings:
    @pytest.fixture
    def booked(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [software()])
        return stored(db_path)[0]["id"]

    def test_an_unchanged_row_writes_nothing(self, db_path, booked):
        before = ledger_bytes(db_path)
        result = sync(db_path, booked)
        assert result.unchanged == 2
        assert (result.appended, result.replaced, result.removed) == (0, 0, 0)
        assert ledger_bytes(db_path) == before

    def test_a_renamed_contra_account_leaves_the_next_sync_nothing_to_do(self, db_path, booked):
        from istota.money.account_rename import rename_account

        old, new = "Liabilities:Example:Everyday", "Liabilities:Example:Daily-Card"
        result = rename_account(db_path, ledger_files(db_path), "household", old, new)
        assert result["status"] == "ok", result
        assert result["rows"]["money_bookings"] == 1
        before = ledger_bytes(db_path)
        assert old.encode() not in before["household"]

        synced = sync(db_path, booked)

        assert synced.unchanged == 2
        assert (synced.appended, synced.replaced, synced.removed) == (0, 0, 0)
        assert ledger_bytes(db_path) == before
        assert bookings(db_path, booked)["household"]["contra_account"] == new
        check_clean(db_path, *LEDGERS)

    def test_a_changed_classification_rewrites_each_entry_under_its_id(self, db_path, booked):
        before = {name: one_entry(db_path, name, booked).meta["id"] for name in LEDGERS}
        category = a_category(db_path)
        update_row(db_path, booked, category_id=category["id"])
        result = sync(db_path, booked)
        assert result.replaced == 2
        for name in LEDGERS:
            entry = one_entry(db_path, name, booked)
            assert entry.meta["id"] == before[name]
            assert "Expenses:Studio:Supplies" in accounts_of(entry)
            assert entry.narration == "Studio › Supplies"
        assert bookings(db_path, booked)["studio"]["posting_account"] == "Expenses:Studio:Supplies"
        check_clean(db_path, *LEDGERS)

    def test_a_ledger_no_longer_wanted_loses_its_entry(self, db_path, booked):
        update_row(db_path, booked, tags_json="[]", rule_tags_json="[]")
        result = sync(db_path, booked)
        assert result.removed == 1
        assert result.replaced == 1
        assert ref(booked) not in imported_entries(db_path, "studio")
        assert one_entry(db_path, "household", booked).tags == frozenset()
        assert bookings(db_path, booked)["studio"]["state"] == "removed"
        check_clean(db_path, *LEDGERS)

    def test_a_removed_booking_wanted_again_gets_a_new_entry(self, db_path, booked):
        old_id = one_entry(db_path, "studio", booked).meta["id"]
        update_row(db_path, booked, tags_json="[]", rule_tags_json="[]")
        sync(db_path, booked)
        update_row(db_path, booked, tags_json='["business"]', rule_tags_json='["business"]')
        result = sync(db_path, booked)
        assert result.appended == 1
        entry = one_entry(db_path, "studio", booked)
        assert entry.meta["id"] != old_id
        studio = bookings(db_path, booked)["studio"]
        assert (studio["state"], studio["entry_id"]) == ("booked", entry.meta["id"])

    def test_an_entry_edited_by_hand_is_left_and_the_booking_diverges(self, db_path, booked):
        from istota.money.core.edit import edit_transaction

        studio_id = one_entry(db_path, "studio", booked).meta["id"]
        studio = ledger_path(db_path, "studio")
        assert edit_transaction(studio, studio_id, new_narration="By hand")["status"] == "ok"
        update_row(db_path, booked, tags_json="[]", rule_tags_json="[]")
        result = sync(db_path, booked)
        assert result.diverged == 1
        assert one_entry(db_path, "studio", booked).narration == "By hand"
        assert bookings(db_path, booked)["studio"]["state"] == "diverged"
        assert "diverged" in flags(db_path, booked)

        before = studio.read_bytes()
        again = sync(db_path, booked)
        assert again.diverged == 0
        assert studio.read_bytes() == before
        assert "diverged" in flags(db_path, booked)

    def test_accepting_a_hand_edit_takes_the_row_out_of_review(self, db_path, booked):
        from istota.money.core.edit import edit_transaction

        studio_id = one_entry(db_path, "studio", booked).meta["id"]
        studio = ledger_path(db_path, "studio")
        assert edit_transaction(studio, studio_id, new_narration="By hand")["status"] == "ok"
        update_row(db_path, booked, category_id=a_category(db_path)["id"])
        sync(db_path, booked)
        assert "diverged" in flags(db_path, booked)

        before = studio.read_bytes()
        with get_db(db_path) as conn:
            intake.accept(conn, [booked], **booking_config(db_path))
        assert "diverged" not in flags(db_path, booked)
        assert bookings(db_path, booked)["studio"]["state"] == "diverged"
        assert studio.read_bytes() == before
        sync(db_path, booked)
        assert "diverged" not in flags(db_path, booked)

        with get_db(db_path) as conn:
            intake.reset_bookings(conn, booked, **booking_config(db_path))
        reset = bookings(db_path, booked)["studio"]
        assert (reset["state"], reset["reason"]) == ("booked", "")
        assert one_entry(db_path, "studio", booked).narration != "By hand"

    def test_an_entry_deleted_by_hand_is_not_booked_again(self, db_path, booked):
        from istota.money.core.edit import remove_entry

        studio_id = one_entry(db_path, "studio", booked).meta["id"]
        assert remove_entry(ledger_path(db_path, "studio"), studio_id)["status"] == "ok"
        update_row(db_path, booked, category_id=a_category(db_path)["id"])
        result = sync(db_path, booked)
        assert result.diverged == 1
        assert bookings(db_path, booked)["studio"]["state"] == "diverged"
        sync(db_path, booked)
        assert ref(booked) not in imported_entries(db_path, "studio")
        assert bookings(db_path, booked)["studio"]["state"] == "diverged"

    def test_crash_adoption_takes_the_entry_already_in_the_ledger(self, db_path, booked):
        ids = {name: one_entry(db_path, name, booked).meta["id"] for name in LEDGERS}
        # A crash between the ledger write and the booking row leaves no row.
        with get_db(db_path) as conn:
            conn.execute("DELETE FROM money_bookings WHERE transaction_id = ?", (booked,))
        before = ledger_bytes(db_path)
        result = sync(db_path, booked)
        assert result.adopted == 2
        assert result.appended == 0
        assert ledger_bytes(db_path) == before
        for name in LEDGERS:
            assert bookings(db_path, booked)[name]["entry_id"] == ids[name]
            assert bookings(db_path, booked)[name]["state"] == "booked"

    def test_a_removal_recorded_late_is_removed_not_diverged(self, db_path, booked, monkeypatch):
        import sqlite3

        real = intake._record_outcome
        failures = []

        def locked_once(conn, ledger, *args, **kwargs):
            if ledger == "studio" and not failures:
                failures.append(ledger)
                raise sqlite3.OperationalError("database is locked")
            return real(conn, ledger, *args, **kwargs)

        monkeypatch.setattr(intake, "_record_outcome", locked_once)
        update_row(db_path, booked, tags_json="[]", rule_tags_json="[]")
        with pytest.raises(sqlite3.OperationalError):
            sync(db_path, booked)
        # The entry is gone from the ledger and its booking still says booked.
        assert ref(booked) not in imported_entries(db_path, "studio")
        assert bookings(db_path, booked)["studio"]["state"] == "booked"

        result = sync(db_path, booked)
        assert (result.removed, result.diverged) == (1, 0)
        assert bookings(db_path, booked)["studio"]["state"] == "removed"
        assert "diverged" not in flags(db_path, booked)

    def test_an_unknown_row_is_an_error(self, db_path):
        with pytest.raises(intake.TransactionNotFound):
            sync(db_path, 999)


class TestHeldRouting:
    def model_tagged(self, db_path, tmp_path, *, hold=True):
        two_routes(db_path, hold=hold)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        # What the model pass leaves: a tag no rule supplied.
        update_row(
            db_path, txn_id, tags_json='["business"]', class_method="model",
            model_json=json.dumps({"tags": ["business"], "confidence": 0.9}),
        )
        return txn_id

    def test_a_tag_only_the_model_supplied_holds_the_tagged_booking(self, db_path, tmp_path):
        txn_id = self.model_tagged(db_path, tmp_path)
        before = ledger_path(db_path, "studio").read_bytes()
        result = sync(db_path, txn_id)
        assert result.held == 1
        held = bookings(db_path, txn_id)["studio"]
        assert held["state"] == "held"
        assert held["entry_id"] is None
        assert held["booked_at"] is None
        assert ledger_path(db_path, "studio").read_bytes() == before
        assert one_entry(db_path, "household", txn_id).tags == {"business"}
        assert "held" in flags(db_path, txn_id)

    def test_accepting_the_row_books_the_held_ledger(self, db_path, tmp_path):
        txn_id = self.model_tagged(db_path, tmp_path)
        sync(db_path, txn_id)
        with get_db(db_path) as conn:
            result = intake.accept(conn, [txn_id], **booking_config(db_path))
        assert result.appended == 1
        assert bookings(db_path, txn_id)["studio"]["state"] == "booked"
        assert BUSINESS_CONTRA in accounts_of(one_entry(db_path, "studio", txn_id))
        assert row(db_path, txn_id)["confirmed_at"]
        assert "held" not in flags(db_path, txn_id)
        check_clean(db_path, *LEDGERS)

    def test_with_the_hold_off_the_model_tag_books(self, db_path, tmp_path):
        txn_id = self.model_tagged(db_path, tmp_path, hold=False)
        result = sync(db_path, txn_id)
        assert result.held == 0
        assert bookings(db_path, txn_id)["studio"]["state"] == "booked"

    def test_a_held_booking_no_longer_wanted_is_removed(self, db_path, tmp_path):
        txn_id = self.model_tagged(db_path, tmp_path)
        sync(db_path, txn_id)
        before = ledger_path(db_path, "studio").read_bytes()
        update_row(db_path, txn_id, tags_json="[]")
        result = sync(db_path, txn_id)
        assert result.removed == 1
        assert bookings(db_path, txn_id)["studio"]["state"] == "removed"
        assert ledger_path(db_path, "studio").read_bytes() == before
        assert "held" not in flags(db_path, txn_id)


class TestReclassify:
    @pytest.fixture
    def booked(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [software()])
        return stored(db_path)[0]["id"]

    def reclassify(self, db_path, txn_id, changes, **kwargs):
        with get_db(db_path) as conn:
            return intake.reclassify(conn, txn_id, changes, **booking_config(db_path), **kwargs)

    def test_dropping_the_business_tag_moves_the_row_out_of_the_tagged_ledger(
        self, db_path, booked,
    ):
        household_id = one_entry(db_path, "household", booked).meta["id"]
        result = self.reclassify(db_path, booked, {"tags": []})
        assert result.removed == 1
        assert result.replaced == 1
        assert ref(booked) not in imported_entries(db_path, "studio")
        household = one_entry(db_path, "household", booked)
        assert household.meta["id"] == household_id
        assert household.tags == frozenset()
        stored_row = row(db_path, booked)
        assert stored_row["class_method"] == "user"
        assert stored_row["confirmed_at"]
        assert json.loads(stored_row["tags_json"]) == []
        assert json.loads(stored_row["review_flags_json"]) == []
        check_clean(db_path, *LEDGERS)

    def test_an_edited_tagged_entry_is_kept_and_flagged(self, db_path, booked):
        from istota.money.core.edit import edit_transaction

        studio_id = one_entry(db_path, "studio", booked).meta["id"]
        edit_transaction(ledger_path(db_path, "studio"), studio_id, new_narration="By hand")
        result = self.reclassify(db_path, booked, {"tags": []})
        assert result.diverged == 1
        assert one_entry(db_path, "studio", booked).narration == "By hand"
        assert flags(db_path, booked) == ["diverged"]

    def test_payee_category_and_notes_rewrite_every_ledger(self, db_path, booked):
        category = a_category(db_path)
        result = self.reclassify(db_path, booked, {
            "payee": "Example Tools", "category_id": category["id"], "notes": "Annual plan",
        })
        assert result.replaced == 2
        for name in LEDGERS:
            entry = one_entry(db_path, name, booked)
            assert entry.payee == "Example Tools"
            assert entry.narration == "Annual plan"
            assert "Expenses:Studio:Supplies" in accounts_of(entry)

    def test_a_ledger_skip_and_a_global_skip(self, db_path, booked):
        self.reclassify(db_path, booked, {"skip_ledgers": ["Household"]})
        assert ref(booked) not in imported_entries(db_path, "household")
        one_entry(db_path, "studio", booked)
        self.reclassify(db_path, booked, {"skip": True})
        assert ref(booked) not in imported_entries(db_path, "studio")
        assert row(db_path, booked)["skip"] == 1

    def test_a_possible_duplicate_stays_unbooked(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee()], name="a.csv")
        import_rows(db_path, tmp_path, [coffee(date="Dec-03-2026", description="RIVERSIDE COFFEE POS")],
                    name="b.csv")
        duplicate = stored(db_path)[1]["id"]
        self.reclassify(db_path, duplicate, {"payee": "Riverside"})
        assert flags(db_path, duplicate) == ["possible_duplicate"]
        assert bookings(db_path, duplicate) == {}

    @pytest.mark.parametrize("changes, field", [
        ({"category_id": 999999}, "category_id"),
        ({"category_id": True}, "category_id"),
        ({"tags": ["no-such-tag"]}, "tags"),
        ({"tags": "business"}, "tags"),
        ({"skip": "yes"}, "skip"),
        ({"payee": "two\nlines"}, "payee"),
        ({"colour": "red"}, "colour"),
    ])
    def test_refuses_a_bad_change_and_writes_nothing(self, db_path, booked, changes, field):
        before_row = row(db_path, booked)
        before = ledger_bytes(db_path)
        known_tags = {t["name"] for t in config_store.list_tags(db_path)}
        with pytest.raises(ValueError) as exc:
            self.reclassify(db_path, booked, changes, known_tags=known_tags)
        assert getattr(exc.value, "field", None) == field
        assert row(db_path, booked) == before_row
        assert ledger_bytes(db_path) == before

    def test_an_unknown_row_is_an_error(self, db_path):
        with pytest.raises(intake.TransactionNotFound):
            self.reclassify(db_path, 999, {"payee": "x"})


class TestApplyRule:
    @pytest.fixture
    def imported(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee(), mystery()])
        coffee_row, mystery_row = stored(db_path)
        return {"coffee": coffee_row["id"], "mystery": mystery_row["id"]}

    def new_rule(self, db_path, *, rename=True):
        category = a_category(db_path, name="Odds", account="Expenses:Studio:Odds")
        actions = [{"type": "category", "category_id": category["id"]}]
        if rename:
            actions.append({"type": "rename", "payee": "Mystery Goods"})
        rule = config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "MYSTERY"}],
            actions=actions,
        )
        return rule, category

    def apply(self, db_path, rule_id, *, dry_run):
        config = setup(db_path)
        with get_db(db_path) as conn:
            return intake.apply_rule(conn, rule_id, dry_run=dry_run, **config)

    def test_the_dry_run_reports_and_writes_nothing(self, db_path, imported):
        rule, category = self.new_rule(db_path)
        before_rows = stored(db_path)
        before = ledger_bytes(db_path)
        result = self.apply(db_path, rule["id"], dry_run=True)
        # The scope is the rows the rule matches, not every row of its source.
        assert result.in_scope == 1
        assert result.changed == 1
        change = result.changes[0]
        assert change["id"] == imported["mystery"]
        assert change["before"]["category_id"] is None
        assert change["after"]["category_id"] == category["id"]
        assert change["after"]["payee"] == "Mystery Goods"
        assert change["kinds"] == ["category_changed", "payee_changed"]
        (booking,) = change["bookings"]
        assert booking["ledger"] == "household"
        assert booking["after"]["posting"] == "Expenses:Studio:Odds"
        assert result.summary["booking_moved"] == {"household": 1}
        assert result.token
        assert result.booking is None
        assert stored(db_path) == before_rows
        assert ledger_bytes(db_path) == before

    def test_the_real_run_reclassifies_and_rebooks(self, db_path, imported):
        rule, category = self.new_rule(db_path)
        coffee_before = one_entry(db_path, "household", imported["coffee"])
        result = self.apply(db_path, rule["id"], dry_run=False)
        assert result.changed == 1
        assert result.booking.replaced == 1
        entry = one_entry(db_path, "household", imported["mystery"])
        assert entry.payee == "Mystery Goods"
        assert "Expenses:Studio:Odds" in accounts_of(entry)
        stored_row = row(db_path, imported["mystery"])
        assert stored_row["class_method"] == "rule"
        assert stored_row["category_id"] == category["id"]
        assert json.loads(stored_row["rule_ids_json"]) == [rule["id"]]
        assert "uncategorized" not in json.loads(stored_row["review_flags_json"])
        # The entry as written, not its line: the mystery row's account, which
        # the import opened and nothing posts to now, has its `open` taken back.
        assert entry_text(one_entry(db_path, "household", imported["coffee"])) == (
            entry_text(coffee_before)
        )
        check_clean(db_path, "household")

    def test_rows_the_user_classified_are_left_alone(self, db_path, imported):
        with get_db(db_path) as conn:
            intake.reclassify(conn, imported["mystery"], {"payee": "Mine"}, **booking_config(db_path))
        rule, _category = self.new_rule(db_path)
        before = ledger_bytes(db_path)
        result = self.apply(db_path, rule["id"], dry_run=False)
        assert result.in_scope == 1
        assert result.changed == 0
        assert self.apply(db_path, rule["id"], dry_run=True).summary["user_rows_left"] == 1
        assert row(db_path, imported["mystery"])["payee"] == "Mine"
        assert ledger_bytes(db_path) == before

    def test_slots_the_model_filled_and_no_rule_fills_are_kept(self, db_path, imported):
        update_row(
            db_path, imported["mystery"], payee="Model Payee", class_method="model",
            model_json=json.dumps({"payee": "Model Payee", "confidence": 0.9}),
        )
        rule, category = self.new_rule(db_path, rename=False)
        self.apply(db_path, rule["id"], dry_run=False)
        stored_row = row(db_path, imported["mystery"])
        assert stored_row["payee"] == "Model Payee"
        assert stored_row["category_id"] == category["id"]
        assert stored_row["class_method"] == "model"

    def test_an_unknown_rule_is_an_error(self, db_path, imported):
        with pytest.raises(intake.RuleNotFound):
            self.apply(db_path, 999999, dry_run=True)


class TestUndo:
    def undo(self, db_path, batch_id):
        with get_db(db_path) as conn:
            return intake.undo_batch(conn, batch_id, ledgers=ledger_files(db_path))

    def test_removes_the_entries_and_the_rows(self, db_path, tmp_path):
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee(), software()])
        undone = self.undo(db_path, result.batch_id)
        assert undone.state == "undone"
        assert undone.deleted == 2
        assert undone.kept == []
        for name in LEDGERS:
            assert imported_entries(db_path, name) == {}
        check_clean(db_path, *LEDGERS)
        assert count(db_path, "money_transactions") == 0
        assert count(db_path, "money_bookings") == 0
        with get_db(db_path) as conn:
            state = conn.execute(
                "SELECT state FROM money_import_batches WHERE id = ?", (result.batch_id,),
            ).fetchone()[0]
        assert state == "undone"

    def test_keeps_user_classified_and_hand_edited_rows(self, db_path, tmp_path):
        from istota.money.core.edit import edit_transaction

        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee(), software(), mystery()])
        coffee_id, software_id, mystery_id = (r["id"] for r in stored(db_path))
        with get_db(db_path) as conn:
            intake.reclassify(conn, coffee_id, {"payee": "Mine"}, **booking_config(db_path))
        studio_id = one_entry(db_path, "studio", software_id).meta["id"]
        edit_transaction(ledger_path(db_path, "studio"), studio_id, new_narration="By hand")

        undone = self.undo(db_path, result.batch_id)
        assert undone.state == "undone"
        assert undone.deleted == 1
        assert {k["id"]: k["reason"] for k in undone.kept} == {
            coffee_id: "user", software_id: "diverged",
        }
        assert {r["id"] for r in stored(db_path)} == {coffee_id, software_id}
        one_entry(db_path, "household", coffee_id)
        assert one_entry(db_path, "studio", software_id).narration == "By hand"
        assert ref(mystery_id) not in imported_entries(db_path, "household")
        assert bookings(db_path, software_id)["studio"]["state"] == "diverged"
        check_clean(db_path, *LEDGERS)

    def test_undo_takes_back_an_account_the_batch_opened(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY, contra="Liabilities:Example:Fresh")
        ledger_files(db_path)
        before = ledger_path(db_path, "household").read_bytes()
        result = import_rows(db_path, tmp_path, [coffee()])
        text = ledger_path(db_path, "household").read_text()
        assert 'open Liabilities:Example:Fresh\n  opened-by: "import"\n' in text
        self.undo(db_path, result.batch_id)
        assert ledger_path(db_path, "household").read_bytes() == before
        check_clean(db_path, "household")

    def test_a_held_booking_needs_no_ledger_change(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        update_row(db_path, txn_id, tags_json='["business"]', class_method="model")
        sync(db_path, txn_id)
        assert bookings(db_path, txn_id)["studio"]["state"] == "held"
        undone = self.undo(db_path, result.batch_id)
        assert undone.deleted == 1
        assert imported_entries(db_path, "household") == {}

    def test_undoing_a_staged_batch_deletes_it(self, db_path, tmp_path):
        batch = stage(db_path, export(tmp_path, [coffee()]))
        undone = self.undo(db_path, batch.batch_id)
        assert undone.state == "deleted"
        assert count(db_path, "money_import_batches") == 0
        assert count(db_path, "money_import_staged_rows") == 0

    def test_a_committed_batch_is_not_discarded_as_staged(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        with get_db(db_path) as conn, pytest.raises(intake.BatchStateError):
            intake.discard_staged(conn, result.batch_id)
        assert count(db_path, "money_transactions") == 1

    def test_an_undone_batch_cannot_be_undone_again(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        self.undo(db_path, result.batch_id)
        with pytest.raises(intake.BatchStateError):
            self.undo(db_path, result.batch_id)

    def test_a_ledger_that_fails_keeps_its_rows_and_the_batch(self, db_path, tmp_path, monkeypatch):
        import istota.money.core.edit as edit_mod

        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        monkeypatch.setattr(edit_mod, "run_bean_check", lambda p: (False, ["boom"]))
        undone = self.undo(db_path, result.batch_id)
        assert undone.state == "committed"
        assert undone.failed == {"household": ["boom"]}
        assert count(db_path, "money_transactions") == 1
        assert len(imported_entries(db_path, "household")) == 1
        assert self.batch_state(db_path, result.batch_id) == "committed"

    def test_an_entry_already_gone_is_taken_as_removed(self, db_path, tmp_path):
        from istota.money.core.edit import remove_entry

        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        # An undo whose ledger write landed and whose booking write did not.
        entry_id = one_entry(db_path, "household", txn_id).meta["id"]
        assert remove_entry(ledger_path(db_path, "household"), entry_id)["status"] == "ok"
        undone = self.undo(db_path, result.batch_id)
        assert (undone.state, undone.deleted, undone.kept) == ("undone", 1, [])
        assert count(db_path, "money_transactions") == 0

    def batch_state(self, db_path, batch_id):
        with get_db(db_path) as conn:
            return conn.execute(
                "SELECT state FROM money_import_batches WHERE id = ?", (batch_id,),
            ).fetchone()[0]

    def set_batch_state(self, db_path, batch_id, state):
        with get_db(db_path) as conn:
            conn.execute(
                "UPDATE money_import_batches SET state = ? WHERE id = ?", (state, batch_id),
            )

    def test_an_undo_cut_short_holds_its_rows_and_finishes_when_run_again(
        self, db_path, tmp_path,
    ):
        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        # What an undo that stopped after its first write leaves.
        self.set_batch_state(db_path, result.batch_id, "undoing")
        before = ledger_bytes(db_path)
        update_row(db_path, txn_id, category_id=a_category(db_path)["id"])
        booked = sync(db_path, txn_id)
        assert booked.warnings == [f"transaction {txn_id}: its import is being undone; not booked"]
        assert ledger_bytes(db_path) == before
        with get_db(db_path) as conn, pytest.raises(intake.BatchStateError):
            intake.sync_batch(conn, result.batch_id, **booking_config(db_path))

        undone = self.undo(db_path, result.batch_id)
        assert undone.state == "undone"
        assert count(db_path, "money_transactions") == 0
        assert imported_entries(db_path, "household") == {}
        assert self.batch_state(db_path, result.batch_id) == "undone"

    def test_a_sync_that_loses_the_race_to_undo_takes_its_entry_back(
        self, db_path, tmp_path, monkeypatch,
    ):
        import istota.money.core.edit as edit_mod

        map_account(db_path, EVERYDAY)
        result = import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        entry_id = one_entry(db_path, "household", txn_id).meta["id"]
        assert edit_mod.remove_entry(ledger_path(db_path, "household"), entry_id)["status"] == "ok"
        with get_db(db_path) as conn:
            conn.execute("UPDATE money_bookings SET state = 'removed' WHERE transaction_id = ?",
                         (txn_id,))

        real = edit_mod.apply_entry_changes

        def undo_starts_first(path, **kwargs):
            # The sync has read the row; undo marks the batch before the write.
            self.set_batch_state(db_path, result.batch_id, "undoing")
            return real(path, **kwargs)

        monkeypatch.setattr(edit_mod, "apply_entry_changes", undo_starts_first)
        sync(db_path, txn_id)
        monkeypatch.setattr(edit_mod, "apply_entry_changes", real)
        assert imported_entries(db_path, "household") == {}
        assert bookings(db_path, txn_id)["household"]["state"] == "removed"
        check_clean(db_path, "household")

    def test_a_classifier_pass_during_undo_leaves_no_entry_behind(
        self, db_path, tmp_path, monkeypatch,
    ):
        import istota.money.core.edit as edit_mod
        from istota.money import classifier

        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        category = a_category(db_path)
        result = import_rows(db_path, tmp_path, [coffee(), software()], model_pass=True)
        coffee_id, _software_id = (r["id"] for r in stored(db_path))
        assert row(db_path, coffee_id)["model_state"] == "pending"

        real = edit_mod.apply_entry_changes
        calls = []

        def racing(path, **kwargs):
            outcome = real(path, **kwargs)
            calls.append(path)
            # Undo has recorded the household removal and not yet deleted the rows.
            if len(calls) == 2:
                with get_db(db_path) as other:
                    classifier.apply_answers(
                        other,
                        {coffee_id: classifier.ModelAnswer(category_id=category["id"],
                                                           confidence=0.9)},
                        sent=[coffee_id],
                    )
                    intake.sync_rows(other, [coffee_id], **booking_config(db_path))
            return outcome

        monkeypatch.setattr(edit_mod, "apply_entry_changes", racing)
        undone = self.undo(db_path, result.batch_id)
        assert len(calls) >= 2
        assert undone.state == "undone"
        for name in LEDGERS:
            assert ref(coffee_id) not in imported_entries(db_path, name)
        assert count(db_path, "money_transactions") == 0
        assert_store_matches_ledgers(db_path)
        check_clean(db_path, *LEDGERS)


# -----------------------------------------------------------------------------
# Monarch rows: the store takes API rows. Payloads are synthetic, in the shape
# the vendored GraphQL query returns; ids and names are invented.
# -----------------------------------------------------------------------------

MONARCH = "monarch-api"
CARD_ID = "160000000000000101"
OTHER_CARD_ID = "160000000000000202"


def monarch_payload(
    txn_id, *, date="2026-12-02", amount=-4.5, merchant="Riverside Coffee",
    statement="RIVERSIDE COFFEE 0042", category="Coffee Shops", account_id=CARD_ID,
    account_name="Everyday Card", notes="", tags=(), pending=False,
):
    return {
        "id": txn_id, "date": date, "amount": amount, "pending": pending,
        "merchant": {"name": merchant}, "plaidName": statement,
        "category": {"name": category},
        "account": {"id": account_id, "displayName": account_name},
        "notes": notes, "tags": [{"name": tag} for tag in tags],
    }


def monarch_rows(*payloads):
    from istota.money.core.transactions import normalize_monarch_for_store

    return [normalize_monarch_for_store(payload) for payload in payloads]


def map_monarch(db_path, account_id=CARD_ID, *, label="Everyday Card", contra=HOUSEHOLD_CONTRA):
    return config_store.create_import_account(
        db_path, source=MONARCH, source_account=account_id, label=label,
        ledgers={"household": contra},
    )


def all_rules(db_path):
    from istota.money import intake_ops

    return intake_ops.load_rules(db_path)


def ingest(db_path, rows, *, kind="sync", model_pass=False, **overrides):
    config = {**setup(db_path), "rules": all_rules(db_path), **overrides}
    with get_db(db_path) as conn:
        return intake.ingest_rows(conn, MONARCH, rows, kind=kind, model_pass=model_pass, **config)


def monarch_entry(db_path, name, txn_id):
    found = imported_entries(db_path, name).get(f"{MONARCH}:{txn_id}", [])
    assert len(found) == 1, found
    return found[0]


def batches(db_path):
    with get_db(db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM money_import_batches ORDER BY id")]


def ids_digest(ids):
    import hashlib

    return hashlib.sha256(json.dumps(sorted(ids)).encode("utf-8")).hexdigest()


class TestMonarchStoreRow:
    def test_the_account_is_the_account_id_and_the_display_name_stays_in_raw(self):
        (row,) = monarch_rows(monarch_payload("m-1", notes="Team lunch", tags=["Studio"]))
        assert row.account_name == CARD_ID
        assert row.raw["account"]["displayName"] == "Everyday Card"
        assert row.source_id == "m-1"
        assert row.payee == "Riverside Coffee"
        assert row.description == "RIVERSIDE COFFEE 0042"
        assert row.category == "Coffee Shops"
        assert row.notes == "Team lunch"
        assert row.tags == ["Studio"]

    def test_a_pending_row_and_an_unreadable_date_are_dropped(self):
        assert monarch_rows(
            monarch_payload("m-1", pending=True), monarch_payload("m-2", date="soon"),
        ) == [None, None]


class TestIntakeSources:
    def test_monarch_is_an_intake_source_but_not_a_file_to_stage(self, db_path, tmp_path):
        assert intake.INTAKE_SOURCES == (SOURCE, "standard-csv", MONARCH)
        with pytest.raises(intake.StagingError):
            stage(db_path, export(tmp_path, [coffee()]), source=MONARCH)

    def test_an_import_account_can_be_a_monarch_account(self, db_path):
        account = map_monarch(db_path)
        assert (account["source"], account["source_account"]) == (MONARCH, CARD_ID)

    def test_monarch_rules_are_loaded_and_meet_only_monarch_rows(self, db_path, tmp_path):
        category = a_category(db_path, name="Coffee", account="Expenses:Example:Coffee")
        rule = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "description", "op": "contains", "value": "RIVERSIDE"}],
            actions=[{"type": "category", "category_id": category["id"]}],
        )
        assert rule["id"] in {compiled.id for compiled in all_rules(db_path)}
        map_account(db_path, EVERYDAY)
        map_monarch(db_path)
        import_rows(db_path, tmp_path, [coffee()], rules=all_rules(db_path))
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        file_row, monarch_row = stored(db_path)
        assert file_row["category_id"] != category["id"]
        assert monarch_row["category_id"] == category["id"]
        assert monarch_row["class_method"] == "rule"
        assert json.loads(monarch_row["rule_ids_json"]) == [rule["id"]]


class TestPlanRows:
    def plan(self, db_path, source, rows):
        config = setup(db_path)
        config.pop("categories")
        with get_db(db_path) as conn:
            return intake.plan_rows(conn, source, rows, **config)

    def test_file_rows_plan_as_the_preview_does(self, db_path):
        map_account(db_path, EVERYDAY, starts_on="2026-12-02")
        rows = [
            txn(), txn(), txn(date=datetime(2026, 12, 1).date()),
            txn(account_name=CHECKING),
        ]
        plan = self.plan(db_path, SOURCE, rows)
        assert [(r.n, r.state, r.occurrence) for r in plan] == [
            (1, "new", 1), (2, "new", 2), (3, "before_start", 1), (4, "unmapped", 1),
        ]

    def test_a_stored_monarch_id_is_already_imported(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        # The same id under a changed description: the id decides, not the fingerprint.
        plan = self.plan(db_path, MONARCH, monarch_rows(
            monarch_payload("m-1", statement="RIVERSIDE COFFEE #42"), monarch_payload("m-2"),
        ))
        assert [r.state for r in plan] == ["already_imported", "new"]
        assert plan[1].occurrence == 2


class TestIngestRows:
    def test_stores_and_books_monarch_rows_as_one_sync_batch(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1"),
            monarch_payload("m-2", merchant="Sample Bookshop", statement="SAMPLE BOOKS 7",
                            category="Books", amount=-18.25, notes="Gift", tags=["Family"]),
        ))
        assert result.inserted == 2
        assert result.booking.appended == 2
        (batch,) = batches(db_path)
        assert batch["id"] == result.batch_id
        assert (batch["source"], batch["kind"], batch["filename"], batch["state"]) == (
            MONARCH, "sync", "", "committed",
        )
        assert batch["sha256"] == ids_digest(["m-1", "m-2"])
        first, second = stored(db_path)
        assert (first["source_id"], first["source_account"]) == ("m-1", CARD_ID)
        assert first["src_payee"] == "Riverside Coffee"
        assert first["description"] == "RIVERSIDE COFFEE 0042"
        assert second["src_notes"] == "Gift"
        assert json.loads(second["src_tags_json"]) == ["Family"]
        assert second["src_category"] == "Books"
        entry = monarch_entry(db_path, "household", first["id"])
        assert entry.payee == "Riverside Coffee"
        assert HOUSEHOLD_CONTRA in accounts_of(entry)
        check_clean(db_path, "household")

    def test_appended_entries_are_the_matcher_input_and_stay_out_of_the_counts(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1", amount=250.0, merchant="Example Client", category="Paychecks"),
        ))
        (appended,) = result.booking.appended_entries
        entry = monarch_entry(db_path, "household", stored(db_path)[0]["id"])
        assert appended == {
            "ledger": "household", "date": "2026-12-02", "amount": 250.0,
            "payee": "Example Client", "account": HOUSEHOLD_CONTRA,
            "income_account": next(p.account for p in entry.postings
                                   if p.account != HOUSEHOLD_CONTRA),
            "ledger_txn_id": entry.meta["id"], "source_id": "m-1", "currency": "USD",
        }
        assert "appended_entries" not in result.booking.as_dict()
        counts = json.loads(batches(db_path)[0]["counts_json"])
        assert "appended_entries" not in counts["booking"]

    def test_a_file_commit_answer_carries_no_appended_entries(self, db_path, tmp_path):
        from istota.money import intake_ops

        map_account(db_path, EVERYDAY)
        batch = stage(db_path, export(tmp_path, [coffee()]))
        answer = intake_ops.commit(
            ops_ctx(db_path), batch.batch_id, framework_config=None, user_id="alice",
        )
        assert answer["result"]["booking"]["appended"] == 1
        assert "appended_entries" not in answer["result"]["booking"]

    def test_a_second_sync_of_the_same_ids_stores_nothing_and_makes_no_batch(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        before = ledger_bytes(db_path)
        result = ingest(db_path, monarch_rows(monarch_payload("m-1")))
        assert (result.inserted, result.already_imported, result.batch_id) == (0, 1, None)
        assert len(batches(db_path)) == 1
        assert count(db_path, "money_transactions") == 1
        assert ledger_bytes(db_path) == before

    def test_identical_rows_get_consecutive_occurrences_within_and_across_syncs(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1"), monarch_payload("m-2")))
        ingest(db_path, monarch_rows(
            monarch_payload("m-1"), monarch_payload("m-2"), monarch_payload("m-3"),
        ))
        rows = stored(db_path)
        assert [(r["source_id"], r["occurrence"]) for r in rows] == [
            ("m-1", 1), ("m-2", 2), ("m-3", 3),
        ]
        assert len({r["fingerprint"] for r in rows}) == 1
        assert len(imported_entries(db_path, "household")) == 3
        check_clean(db_path, "household")

    def test_two_identical_rows_in_one_backfill_month(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1", date="2025-03-04"), monarch_payload("m-2", date="2025-03-04"),
        ), kind="backfill")
        assert result.inserted == 2
        assert [b["kind"] for b in batches(db_path)] == ["backfill"]
        assert [r["occurrence"] for r in stored(db_path)] == [1, 2]

    def test_same_amount_charges_days_apart_on_one_card_are_not_duplicates(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-2", date="2026-12-04", statement="RIVERSIDE COFFEE 0043"),
        ))
        assert result.possible_duplicates == 0
        second = stored(db_path)[1]
        assert flags(db_path, second["id"]) == []
        assert bookings(db_path, second["id"])["household"]["state"] == "booked"

    def test_unmapped_rows_are_stored_flagged_and_counted(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        assert (result.inserted, result.unmapped) == (1, 1)
        (stored_row,) = stored(db_path)
        assert json.loads(stored_row["review_flags_json"]) == ["unmapped_account"]
        assert bookings(db_path, stored_row["id"]) == {}

    @pytest.mark.parametrize("source, kind", [
        (MONARCH, "file"), (MONARCH, ""), ("monarch-csv", "sync"),
    ])
    def test_refuses_a_file_kind_or_a_source_the_store_does_not_take(self, db_path, source, kind):
        config = {**setup(db_path), "rules": all_rules(db_path)}
        rows = monarch_rows(monarch_payload("m-1"))
        with get_db(db_path) as conn, pytest.raises(ValueError):
            intake.ingest_rows(conn, source, rows, kind=kind, **config)
        assert batches(db_path) == []

    def test_the_model_pass_marks_rows_and_the_batch_pending(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1", category="Nothing Known", merchant="Mystery Shop",
                            statement="MYSTERY SHOP"),
        ), model_pass=True)
        assert stored(db_path)[0]["model_state"] == "pending"
        assert batches(db_path)[0]["model_state"] == "pending"
        assert result.by_method.get("none", 0) + result.by_method.get("seed", 0) == 1

    def test_a_tag_rule_matches_on_ingest_and_again_when_rules_rerun(self, db_path):
        category = a_category(db_path)
        rule = config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "tag", "op": "iexact", "value": "Studio"}],
            actions=[{"type": "category", "category_id": category["id"]}],
        )
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", tags=["Studio"])))
        txn_id = stored(db_path)[0]["id"]
        assert row(db_path, txn_id)["category_id"] == category["id"]
        config = {**setup(db_path), "rules": all_rules(db_path)}
        with get_db(db_path) as conn:
            result = intake.apply_rule(conn, rule["id"], dry_run=True, **config)
            intake.reset_to_rules(conn, txn_id, **config)
        assert result.changed == 0
        assert row(db_path, txn_id)["category_id"] == category["id"]

    def test_the_entry_falls_back_to_the_source_payee_and_notes(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", notes="Team lunch")))
        txn_id = stored(db_path)[0]["id"]
        assert row(db_path, txn_id)["payee"] is None
        entry = monarch_entry(db_path, "household", txn_id)
        assert entry.payee == "Riverside Coffee"
        assert entry.narration == "Team lunch"

    def test_undo_refuses_a_sync_batch(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(monarch_payload("m-1")))
        before = ledger_bytes(db_path)
        with get_db(db_path) as conn, pytest.raises(intake.BatchStateError):
            intake.undo_batch(conn, result.batch_id, ledgers=ledger_files(db_path))
        assert batches(db_path)[0]["state"] == "committed"
        assert count(db_path, "money_transactions") == 1
        assert ledger_bytes(db_path) == before

    def test_batch_status_names_the_kind(self, db_path, tmp_path):
        map_monarch(db_path)
        map_account(db_path, EVERYDAY)
        synced = ingest(db_path, monarch_rows(monarch_payload("m-1")))
        imported = import_rows(db_path, tmp_path, [coffee()])
        with get_db(db_path) as conn:
            assert intake.batch_status(conn, synced.batch_id)["kind"] == "sync"
            assert intake.batch_status(conn, synced.batch_id)["source_label"] == "Monarch"
            assert intake.batch_status(conn, imported.batch_id)["kind"] == "file"

    def test_file_rows_store_their_source_payee(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee()])
        (stored_row,) = stored(db_path)
        assert stored_row["src_payee"] == "Riverside Coffee"
        assert (stored_row["src_notes"], stored_row["src_tags_json"], stored_row["source_id"]) == (
            "", "[]", "",
        )


class TestAccountRange:
    def test_rows_on_or_after_ends_on_are_after_end_and_counted_per_account(
        self, db_path, tmp_path,
    ):
        map_account(db_path, EVERYDAY, starts_on="2026-12-02", ends_on="2026-12-04")
        rows = [
            coffee(date="Dec-01-2026"), coffee(date="Dec-02-2026"),
            coffee(date="Dec-03-2026"), coffee(date="Dec-04-2026"),
            coffee(date="Dec-09-2026"),
        ]
        batch = stage(db_path, export(tmp_path, rows))
        result = preview(db_path, batch.batch_id)
        assert (result.counts["before_start"], result.counts["after_end"],
                result.counts["new"]) == (1, 2, 2)
        assert result.out_of_range == [{
            "source_account": EVERYDAY, "label": "", "before_start": 1, "after_end": 2,
        }]
        committed = commit(db_path, batch.batch_id)
        assert (committed.inserted, committed.before_start, committed.after_end) == (2, 1, 2)
        assert committed.out_of_range == result.out_of_range
        assert sorted(r["txn_date"] for r in stored(db_path)) == ["2026-12-02", "2026-12-03"]
        counts = json.loads(batches(db_path)[0]["counts_json"])
        assert (counts["before_start"], counts["after_end"]) == (1, 2)

    def test_an_api_sync_drops_rows_after_the_end_too(self, db_path):
        account = map_monarch(db_path)
        config_store.update_import_account(db_path, account["id"], ends_on="2026-12-03")
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1", date="2026-12-02"), monarch_payload("m-2", date="2026-12-03"),
        ))
        assert (result.inserted, result.after_end) == (1, 1)
        assert [r["source_id"] for r in stored(db_path)] == ["m-1"]
        assert result.out_of_range == [{
            "source_account": CARD_ID, "label": "Everyday Card",
            "before_start": 0, "after_end": 1,
        }]

    def test_a_replaced_account_hands_over_on_the_date(self, db_path, tmp_path):
        old = map_monarch(db_path)
        config_store.create_import_account(
            db_path, source=SOURCE, source_account=EVERYDAY, starts_on="2026-12-03",
            ledgers={"household": HOUSEHOLD_CONTRA}, replaces=old["id"],
        )
        synced = ingest(db_path, monarch_rows(
            monarch_payload("m-1", date="2026-12-02"), monarch_payload("m-2", date="2026-12-03"),
        ))
        assert (synced.inserted, synced.after_end) == (1, 1)
        imported = import_rows(db_path, tmp_path, [
            coffee(date="Dec-02-2026", amount="-7.00"), coffee(date="Dec-03-2026", amount="-8.00"),
        ])
        assert (imported.inserted, imported.before_start) == (1, 1)
        assert [(r["source"], r["txn_date"]) for r in stored(db_path)] == [
            (MONARCH, "2026-12-02"), (SOURCE, "2026-12-03"),
        ]


def overlap_accounts(db_path):
    monarch = map_monarch(db_path)
    fidelity = map_account(db_path, EVERYDAY, contra=HOUSEHOLD_CONTRA, label="Everyday")
    return monarch, fidelity


def overlaps(db_path, **overrides):
    config = {**booking_config(db_path), **overrides}
    return intake.source_overlaps(config["accounts"], config["routes"], config["ledgers"])


class TestSourceOverlaps:
    def test_two_sources_on_one_household_account_overlap(self, db_path):
        monarch, fidelity = overlap_accounts(db_path)
        config_store.update_import_account(db_path, monarch["id"], starts_on="2026-01-01")
        config_store.update_import_account(db_path, fidelity["id"], ends_on="2026-09-01")
        assert overlaps(db_path) == [{
            "ledger": "household", "account": HOUSEHOLD_CONTRA,
            "from": "2026-01-01", "until": "2026-09-01",
            "import_accounts": [
                {"id": monarch["id"], "source": MONARCH, "source_account": CARD_ID,
                 "label": "Everyday Card", "starts_on": "2026-01-01", "ends_on": None},
                {"id": fidelity["id"], "source": SOURCE, "source_account": EVERYDAY,
                 "label": "Everyday", "starts_on": None, "ends_on": "2026-09-01"},
            ],
        }]

    def test_a_replacement_date_ends_the_overlap(self, db_path):
        monarch, fidelity = overlap_accounts(db_path)
        config_store.update_import_account(
            db_path, fidelity["id"], starts_on="2026-06-01", replaces=monarch["id"],
        )
        assert overlaps(db_path) == []

    @pytest.mark.parametrize("case", ["disabled", "same_source", "other_account", "default_contra"])
    def test_what_is_not_an_overlap(self, db_path, case):
        monarch, fidelity = overlap_accounts(db_path)
        if case == "disabled":
            config_store.update_import_account(db_path, fidelity["id"], enabled=False)
        elif case == "same_source":
            config_store.delete_import_account(db_path, fidelity["id"])
            map_monarch(db_path, OTHER_CARD_ID, label="Other Card")
        elif case == "other_account":
            config_store.update_import_account(
                db_path, fidelity["id"], ledgers={"household": "Liabilities:Example:Other"},
            )
        else:
            # Two accounts falling back to the route's default contra are not
            # mapped to one account: that fallback must not collide.
            config_store.replace_ledger_routes(db_path, [
                {"ledger": "household", "takes": "all",
                 "default_contra": "Liabilities:Example:Fallback"},
            ], known_ledgers=LEDGERS)
            for account in (monarch, fidelity):
                config_store.update_import_account(db_path, account["id"], ledgers={})
        assert overlaps(db_path) == []

    def test_the_preview_and_the_commit_carry_the_overlaps_their_accounts_are_in(
        self, db_path, tmp_path,
    ):
        overlap_accounts(db_path)
        map_account(db_path, STUDIO_CARD, contra="Liabilities:Example:Studio")
        studio_only = stage(db_path, export(tmp_path, [coffee(account=STUDIO_CARD)], name="s.csv"))
        assert preview(db_path, studio_only.batch_id).overlaps == []
        batch = stage(db_path, export(tmp_path, [coffee()], name="e.csv"))
        (notice,) = preview(db_path, batch.batch_id).overlaps
        assert notice["account"] == HOUSEHOLD_CONTRA
        assert commit(db_path, batch.batch_id).overlaps == [notice]
        synced = ingest(db_path, monarch_rows(monarch_payload("m-1", date="2026-11-01")))
        assert synced.overlaps == [notice]


class TestCrossSourceDuplicate:
    def test_a_file_row_near_a_stored_monarch_row_on_the_same_household_account(
        self, db_path, tmp_path,
    ):
        overlap_accounts(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", date="2026-12-01")))
        (monarch_row,) = stored(db_path)
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 1
        assert result.rows[0]["duplicate_of"] == {"kind": "import", "id": monarch_row["id"]}

    def test_a_monarch_row_near_a_stored_file_row(self, db_path, tmp_path):
        overlap_accounts(db_path)
        import_rows(db_path, tmp_path, [coffee()])
        result = ingest(db_path, monarch_rows(monarch_payload("m-1", date="2026-12-04")))
        assert (result.inserted, result.possible_duplicates) == (1, 1)
        file_row, monarch_row = stored(db_path)
        assert "possible_duplicate" in json.loads(monarch_row["review_flags_json"])
        with get_db(db_path) as conn:
            view = intake.get_imported(conn, monarch_row["id"], **booking_config(db_path))
        assert view["duplicate_of"]["kind"] == "import"
        assert view["duplicate_of"]["id"] == file_row["id"]

    @pytest.mark.parametrize("change", [
        {"date": "2026-12-06"},
        {"amount": -4.6},
        {"household": "Liabilities:Example:Other"},
        {"household": None},
    ])
    def test_rows_that_do_not_match_are_new(self, db_path, tmp_path, change):
        monarch, _fidelity = overlap_accounts(db_path)
        if "household" in change:
            ledgers = {"household": change["household"]} if change["household"] else {}
            config_store.update_import_account(db_path, monarch["id"], ledgers=ledgers)
        payload = {k: v for k, v in change.items() if k in ("date", "amount")}
        ingest(db_path, monarch_rows(monarch_payload("m-1", **payload)))
        result = preview(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        assert result.counts["possible_duplicate"] == 0

    @pytest.mark.parametrize("monarch_first", [True, False])
    def test_one_purchase_from_both_sources_books_once(self, db_path, tmp_path, monarch_first):
        overlap_accounts(db_path)
        if monarch_first:
            ingest(db_path, monarch_rows(monarch_payload("m-1")))
            import_rows(db_path, tmp_path, [coffee()])
        else:
            import_rows(db_path, tmp_path, [coffee()])
            ingest(db_path, monarch_rows(monarch_payload("m-1")))
        first, second = stored(db_path)
        assert json.loads(first["review_flags_json"]) == []
        assert "possible_duplicate" in json.loads(second["review_flags_json"])
        assert set(bookings(db_path, first["id"])) == {"household"}
        assert bookings(db_path, second["id"]) == {}
        entries = imported_entries(db_path, "household")
        assert sum(len(found) for found in entries.values()) == 1
        check_clean(db_path, "household")


class TestApplyAccountMappingsReplaces:
    def test_a_commit_mapping_can_replace_a_monarch_account(self, db_path):
        from types import SimpleNamespace

        from istota.money import intake_ops

        old = map_monarch(db_path)
        ctx = SimpleNamespace(db_path=db_path, ledgers=ledger_files(db_path))
        (written,) = intake_ops.apply_account_mappings(ctx, SOURCE, [{
            "source_account": EVERYDAY, "ledgers": {"household": HOUSEHOLD_CONTRA},
            "starts_on": "2026-06-01", "replaces": old["id"],
        }])
        assert written["starts_on"] == "2026-06-01"
        assert config_store.get_import_account(db_path, old["id"])["ends_on"] == "2026-06-01"

    def test_a_bad_replacement_names_its_mapping(self, db_path):
        from types import SimpleNamespace

        from istota.money import intake_ops

        ctx = SimpleNamespace(db_path=db_path, ledgers=ledger_files(db_path))
        with pytest.raises(ValueError) as exc:
            intake_ops.apply_account_mappings(ctx, SOURCE, [{
                "source_account": EVERYDAY, "starts_on": "2026-06-01", "replaces": 999,
            }])
        assert exc.value.field == "account_mappings[0].replaces"


# -----------------------------------------------------------------------------
# The ledger boundary: `books_from`, legacy adoption, held reasons and the
# explicit release. `studio` is the business ledger; its Monarch profile's
# bookings are written as the legacy sync records them.
# -----------------------------------------------------------------------------

CUTOVER = "2026-12-01"
PROFILE = "studio-monarch"
STUDIO_TAG = "Studio Work"


def boundary(db_path, *, books_from=CUTOVER, adopts=PROFILE, lookback=None):
    two_routes(db_path)
    if adopts:
        config_store.upsert_monarch_profile(
            db_path, adopts, ledger="studio", lookback_days=lookback,
        )
    config_store.set_ledger_cutover(
        db_path, "studio", books_from=books_from, adopts_profile=adopts or "",
    )


def studio_tag_rule(db_path):
    """What the switch writes for the include tag: a Monarch tag routes to studio."""
    business_tag(db_path)
    return config_store.create_transaction_rule(
        db_path, source=MONARCH,
        conditions=[{"field": "tag", "op": "iexact", "value": STUDIO_TAG}],
        actions=[{"type": "tags", "add": ["business"]}],
    )


def studio_payload(txn_id, date, *, amount=-21.0, tags=(STUDIO_TAG,)):
    return monarch_payload(
        txn_id, date=date, amount=amount, merchant="Sample Software",
        statement="SAMPLE SOFTWARE 7", category="Software", tags=tags,
    )


def legacy_synced(db_path, monarch_id, *, date, profile=PROFILE, amount=-21.0,
                  posted="Expenses:Software", contra=BUSINESS_CONTRA, recategorized=False):
    with get_db(db_path) as conn:
        track_monarch_transactions_batch(conn, [{
            "id": monarch_id, "amount": amount, "merchant": "Sample Software",
            "posted_account": posted, "contra_account": contra, "txn_date": date,
        }], profile=profile)
        if recategorized:
            conn.execute(
                "UPDATE monarch_synced_transactions SET recategorized_at = '2026-12-05' "
                "WHERE monarch_transaction_id = ?", (monarch_id,),
            )


def boundary_monarch(db_path, *payloads, **kwargs):
    """Monarch rows on a mapped card, ingested; their store ids by Monarch id."""
    map_monarch(db_path)
    ingest(db_path, monarch_rows(*payloads), **kwargs)
    return {r["source_id"]: r["id"] for r in stored(db_path)}


def release(db_path, fn, txn_ids, ledger="studio"):
    with get_db(db_path) as conn:
        return fn(conn, txn_ids, ledger, **booking_config(db_path))


def routes_by_ledger(db_path):
    return {r["ledger"]: r for r in config_store.list_ledger_settings(db_path)}


def studio_state(db_path, txn_id):
    booking = bookings(db_path, txn_id).get("studio")
    return (booking["state"], booking["reason"]) if booking else None


class TestBooksFrom:
    def test_a_legacy_booking_is_adopted_by_id_at_any_date(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "m-1", date="2026-11-20")
        legacy_synced(db_path, "m-2", date="2026-12-05")
        ledger_files(db_path)
        before = ledger_path(db_path, "studio").read_bytes()
        ids = boundary_monarch(
            db_path,
            studio_payload("m-1", "2026-11-20"), studio_payload("m-2", "2026-12-05"),
        )
        for monarch_id in ("m-1", "m-2"):
            booking = bookings(db_path, ids[monarch_id])["studio"]
            assert (booking["state"], booking["entry_id"]) == ("legacy", None)
            assert booking["posting_account"] == "Expenses:Software"
            assert "held" not in flags(db_path, ids[monarch_id])
            monarch_entry(db_path, "household", ids[monarch_id])
        assert ledger_path(db_path, "studio").read_bytes() == before

        # Synced again, a legacy booking is never written, rewritten or removed.
        with get_db(db_path) as conn:
            again = intake.sync_rows(conn, list(ids.values()), **booking_config(db_path))
        assert (again.appended, again.removed) == (0, 0)
        assert ledger_path(db_path, "studio").read_bytes() == before

    def test_a_recategorized_or_another_profiles_row_is_not_adopted(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "m-1", date="2026-12-05", recategorized=True)
        legacy_synced(db_path, "m-2", date="2026-12-05", profile="household")
        ids = boundary_monarch(
            db_path,
            studio_payload("m-1", "2026-12-05"), studio_payload("m-2", "2026-12-05", amount=-9.0),
        )
        assert studio_state(db_path, ids["m-1"]) == ("booked", "")
        assert studio_state(db_path, ids["m-2"]) == ("booked", "")
        check_clean(db_path, *LEDGERS)

    def test_on_or_after_books_from_books_and_before_it_is_held_or_excluded(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        ids = boundary_monarch(
            db_path,
            # 33 days of grace: the global lookback (30) plus the duplicate window.
            studio_payload("recent", "2026-11-20"),
            studio_payload("edge", "2026-10-29", amount=-22.0),
            studio_payload("older", "2026-10-28", amount=-23.0),
            studio_payload("after", CUTOVER, amount=-24.0),
        )
        assert studio_state(db_path, ids["recent"]) == ("held", "before_books_from")
        assert studio_state(db_path, ids["edge"]) == ("held", "before_books_from")
        assert studio_state(db_path, ids["older"]) == ("excluded", "before_books_from")
        assert studio_state(db_path, ids["after"]) == ("booked", "")
        assert "held" in flags(db_path, ids["recent"])
        # Excluded is terminal: no review flag of its own.
        assert "held" not in flags(db_path, ids["older"])
        assert bookings(db_path, ids["older"])["studio"]["entry_id"] is None
        for txn_id in ids.values():
            assert bookings(db_path, txn_id)["household"]["state"] == "booked"
        assert set(imported_entries(db_path, "studio")) == {f"{MONARCH}:{ids['after']}"}
        check_clean(db_path, *LEDGERS)

    def test_the_grace_follows_the_adopted_profiles_lookback(self, db_path):
        boundary(db_path, lookback=5)
        studio_tag_rule(db_path)
        ids = boundary_monarch(
            db_path, studio_payload("m-1", "2026-11-23"),
            studio_payload("m-2", "2026-11-22", amount=-22.0),
        )
        assert studio_state(db_path, ids["m-1"]) == ("held", "before_books_from")
        assert studio_state(db_path, ids["m-2"]) == ("excluded", "before_books_from")

    def test_a_ledger_without_books_from_books_every_date(self, db_path):
        boundary(db_path, books_from=None, adopts=None)
        studio_tag_rule(db_path)
        ids = boundary_monarch(db_path, studio_payload("m-1", "2024-02-01"))
        assert studio_state(db_path, ids["m-1"]) == ("booked", "")

    def test_accept_and_reclassify_do_not_release(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        ids = boundary_monarch(
            db_path, studio_payload("recent", "2026-11-20"),
            studio_payload("older", "2026-09-01", amount=-22.0),
        )
        with get_db(db_path) as conn:
            intake.accept(conn, [ids["recent"]], **booking_config(db_path))
            intake.reclassify(conn, ids["older"], {"notes": "Annual plan"},
                              **booking_config(db_path))
        assert studio_state(db_path, ids["recent"]) == ("held", "before_books_from")
        assert "held" in flags(db_path, ids["recent"])
        assert studio_state(db_path, ids["older"]) == ("excluded", "before_books_from")
        assert set(imported_entries(db_path, "studio")) == set()

    def test_book_into_releases_one_row_or_several(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        ids = boundary_monarch(
            db_path, studio_payload("recent", "2026-11-20"),
            studio_payload("older", "2026-09-01", amount=-22.0),
            studio_payload("oldest", "2026-08-01", amount=-23.0),
        )
        one = release(db_path, intake.book_into, [ids["recent"]])
        assert one.appended == 1
        assert studio_state(db_path, ids["recent"]) == ("booked", "")
        assert json.loads(row(db_path, ids["recent"])["book_into_json"]) == ["studio"]
        assert "held" not in flags(db_path, ids["recent"])
        several = release(db_path, intake.book_into, [ids["older"], ids["oldest"]])
        assert several.appended == 2
        for monarch_id in ("older", "oldest"):
            monarch_entry(db_path, "studio", ids[monarch_id])
        with get_db(db_path) as conn:
            intake.accept(conn, list(ids.values()), **booking_config(db_path))
        assert len(imported_entries(db_path, "studio")) == 3
        check_clean(db_path, *LEDGERS)

    def test_book_into_refuses_what_it_cannot_release_and_writes_nothing(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "legacy", date="2026-11-20")
        ids = boundary_monarch(
            db_path, studio_payload("legacy", "2026-11-20"),
            studio_payload("recent", "2026-11-21", amount=-22.0),
            studio_payload("untagged", "2026-11-22", amount=-23.0, tags=()),
        )
        before = (ledger_bytes(db_path), stored(db_path))
        for other in (ids["legacy"], ids["untagged"]):
            with pytest.raises(intake.ReleaseRefused):
                release(db_path, intake.book_into, [ids["recent"], other])
        with pytest.raises(intake.TransactionNotFound):
            release(db_path, intake.book_into, [ids["recent"], 999])
        with pytest.raises(ValueError) as exc:
            release(db_path, intake.book_into, [ids["recent"]], ledger="")
        assert exc.value.field == "ledger"
        assert (ledger_bytes(db_path), stored(db_path)) == before

    def test_leave_out_takes_the_row_out_of_the_ledger_for_good(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        ids = boundary_monarch(
            db_path, studio_payload("recent", "2026-11-20"),
            studio_payload("after", "2026-12-03", amount=-22.0),
            studio_payload("later", "2026-12-04", amount=-23.0),
        )
        one = release(db_path, intake.leave_out, [ids["recent"]])
        assert one.removed == 1
        several = release(db_path, intake.leave_out, [ids["after"], ids["later"]])
        assert several.removed == 2
        for txn_id in ids.values():
            stored_row = row(db_path, txn_id)
            assert json.loads(stored_row["skip_ledgers_json"]) == ["studio"]
            assert stored_row["class_method"] == "user"
            assert bookings(db_path, txn_id)["studio"]["state"] == "removed"
            assert bookings(db_path, txn_id)["household"]["state"] == "booked"
            assert "held" not in flags(db_path, txn_id)
        assert imported_entries(db_path, "studio") == {}
        check_clean(db_path, *LEDGERS)

    def test_leave_out_refuses_a_legacy_booking(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "m-1", date="2026-12-03")
        ids = boundary_monarch(db_path, studio_payload("m-1", "2026-12-03"))
        with pytest.raises(intake.ReleaseRefused):
            release(db_path, intake.leave_out, [ids["m-1"]])
        assert json.loads(row(db_path, ids["m-1"])["skip_ledgers_json"]) == []

    def test_a_routing_change_removes_a_held_or_excluded_booking_and_keeps_a_legacy_one(
        self, db_path,
    ):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "legacy", date="2026-12-03")
        ids = boundary_monarch(
            db_path, studio_payload("legacy", "2026-12-03"),
            studio_payload("recent", "2026-11-20", amount=-22.0),
            studio_payload("older", "2026-09-01", amount=-23.0),
        )
        for txn_id in ids.values():
            update_row(db_path, txn_id, tags_json="[]", rule_tags_json="[]")
        with get_db(db_path) as conn:
            intake.sync_rows(conn, list(ids.values()), **booking_config(db_path))
        assert studio_state(db_path, ids["legacy"]) == ("legacy", "")
        assert studio_state(db_path, ids["recent"]) == ("removed", "")
        assert studio_state(db_path, ids["older"]) == ("removed", "")

    def test_an_entry_booked_before_books_from_was_set_stays_flagged(self, db_path):
        two_routes(db_path)
        studio_tag_rule(db_path)
        ids = boundary_monarch(db_path, studio_payload("m-1", "2026-11-20"))
        assert studio_state(db_path, ids["m-1"]) == ("booked", "")
        config_store.set_ledger_cutover(db_path, "studio", books_from=CUTOVER)
        before = ledger_bytes(db_path)
        result = sync(db_path, ids["m-1"])
        assert result.flagged == 1
        assert studio_state(db_path, ids["m-1"]) == ("booked", "before_books_from")
        assert "held" in flags(db_path, ids["m-1"])
        assert ledger_bytes(db_path) == before
        # Accept does not settle it; Book into keeps the entry and clears it.
        with get_db(db_path) as conn:
            intake.accept(conn, [ids["m-1"]], **booking_config(db_path))
        assert "held" in flags(db_path, ids["m-1"])
        release(db_path, intake.book_into, [ids["m-1"]])
        assert studio_state(db_path, ids["m-1"]) == ("booked", "")
        assert "held" not in flags(db_path, ids["m-1"])
        assert ledger_bytes(db_path) == before

    def test_the_model_hold_carries_its_reason(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [coffee()])
        txn_id = stored(db_path)[0]["id"]
        update_row(db_path, txn_id, tags_json='["business"]', class_method="model")
        sync(db_path, txn_id)
        assert studio_state(db_path, txn_id) == ("held", "model_tag")
        release(db_path, intake.book_into, [txn_id])
        assert studio_state(db_path, txn_id) == ("booked", "")


class TestPossibleLegacyDuplicate:
    @pytest.fixture
    def business_card(self, db_path):
        boundary(db_path, books_from="2026-11-01")
        software_rule(db_path)
        map_account(db_path, EVERYDAY)

    def test_a_file_row_near_a_legacy_entry_is_held_for_that_ledger(
        self, db_path, tmp_path, business_card,
    ):
        legacy_synced(db_path, "m-1", date="2026-12-01")
        import_rows(db_path, tmp_path, [software(date="Dec-03-2026")])
        txn_id = stored(db_path)[0]["id"]
        assert studio_state(db_path, txn_id) == ("held", "possible_legacy_duplicate")
        assert bookings(db_path, txn_id)["household"]["state"] == "booked"
        assert "held" in flags(db_path, txn_id)
        with get_db(db_path) as conn:
            view = intake.get_imported(conn, txn_id, **booking_config(db_path))
        studio = next(b for b in view["bookings"] if b["ledger"] == "studio")
        assert studio["reason"] == "possible_legacy_duplicate"
        release(db_path, intake.book_into, [txn_id])
        assert studio_state(db_path, txn_id) == ("booked", "")
        check_clean(db_path, *LEDGERS)

    @pytest.mark.parametrize("legacy", [
        {"amount": -21.5}, {"date": "2026-12-07"}, {"contra": "Liabilities:Example:Other"},
        {"profile": "household"}, {"recategorized": True},
    ])
    def test_what_does_not_hold(self, db_path, tmp_path, business_card, legacy):
        legacy_synced(db_path, "m-1", **{"date": "2026-12-01", **legacy})
        import_rows(db_path, tmp_path, [software(date="Dec-03-2026")])
        assert studio_state(db_path, stored(db_path)[0]["id"]) == ("booked", "")

    def test_the_preview_says_where_a_row_would_be_held_or_excluded(
        self, db_path, tmp_path, business_card,
    ):
        legacy_synced(db_path, "m-1", date="2026-12-01")
        batch = stage(db_path, export(tmp_path, [
            software(date="Dec-03-2026"), software(date="Sep-03-2026", amount="-30.00"),
        ]))
        rows = {r["date"]: r["ledgers"] for r in preview(db_path, batch.batch_id).rows}
        assert rows["2026-12-03"] == [
            {"ledger": "household", "held": False, "state": "book", "reason": ""},
            {"ledger": "studio", "held": True, "state": "held",
             "reason": "possible_legacy_duplicate"},
        ]
        assert rows["2026-09-03"][1] == {
            "ledger": "studio", "held": False, "state": "excluded",
            "reason": "before_books_from",
        }


class TestAdoptedProfileDeletedAfterTheSwitch:
    def test_adoption_stays_and_the_grace_takes_the_global_lookback(self, db_path):
        boundary(db_path, lookback=5)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "m-legacy", date="2026-11-10")
        with get_db(db_path) as conn:
            conn.execute(
                "INSERT INTO monarch_settings(key, value) VALUES ('intake_mode', '\"store\"')"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        assert config_store.delete_monarch_profile(db_path, PROFILE) is True
        assert routes_by_ledger(db_path)["studio"]["adopts_profile"] == PROFILE
        ids = boundary_monarch(
            db_path, studio_payload("m-legacy", "2026-11-10"),
            # Nine days before the cutover: past the profile's 5-day grace,
            # inside the global 30 + 3.
            studio_payload("m-recent", "2026-11-22", amount=-22.0),
        )
        assert studio_state(db_path, ids["m-legacy"]) == ("legacy", "")
        assert studio_state(db_path, ids["m-recent"]) == ("held", "before_books_from")


class TestRecreatedBesideALegacyEntry:
    """Monarch re-creates a transaction the legacy sync booked: the new id has
    no legacy row of its own, and must not book beside the legacy entry."""

    def test_a_new_id_near_a_legacy_entry_is_held(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        # The legacy sync booked m-old after the cutover; Monarch re-created
        # it as m-new before the first store sync, so m-old is never stored.
        legacy_synced(db_path, "m-old", date="2026-12-05")
        ledger_files(db_path)
        before = ledger_path(db_path, "studio").read_bytes()
        ids = boundary_monarch(db_path, studio_payload("m-new", "2026-12-05"))
        assert studio_state(db_path, ids["m-new"]) == ("held", "possible_legacy_duplicate")
        assert "held" in flags(db_path, ids["m-new"])
        assert bookings(db_path, ids["m-new"])["household"]["state"] == "booked"
        assert ledger_path(db_path, "studio").read_bytes() == before

    def test_use_the_new_one_carries_the_legacy_booking_over(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "m-old", date="2026-12-05")
        ids = boundary_monarch(db_path, studio_payload("m-old", "2026-12-05"))
        assert studio_state(db_path, ids["m-old"]) == ("legacy", "")
        before = ledger_path(db_path, "studio").read_bytes()
        # Monarch returns the same transaction under a new id only.
        ingest(db_path, monarch_rows(studio_payload("m-new", "2026-12-05")))
        new_id = next(r["id"] for r in stored(db_path) if r["source_id"] == "m-new")
        assert "possible_duplicate" in flags(db_path, new_id)
        with get_db(db_path) as conn:
            intake.decide_duplicate(conn, new_id, "replace", **booking_config(db_path))
        legacy = bookings(db_path, new_id)["studio"]
        assert (legacy["state"], legacy["entry_id"]) == ("legacy", None)
        assert legacy["posting_account"] == "Expenses:Software"
        assert "studio" not in bookings(db_path, ids["m-old"])
        assert ledger_path(db_path, "studio").read_bytes() == before
        assert set(imported_entries(db_path, "household")) == {f"{MONARCH}:{new_id}"}
        # Later passes leave the carried booking alone.
        with get_db(db_path) as conn:
            intake.sync_rows(conn, [new_id, ids["m-old"]], **booking_config(db_path))
        assert studio_state(db_path, new_id) == ("legacy", "")
        assert ledger_path(db_path, "studio").read_bytes() == before
        check_clean(db_path, *LEDGERS)


class TestReclassifyPreviewAtTheBoundary:
    def test_legacy_and_excluded_ledgers_are_shown_as_such(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        legacy_synced(db_path, "legacy", date="2026-12-03")
        ids = boundary_monarch(
            db_path, studio_payload("legacy", "2026-12-03"),
            studio_payload("older", "2026-09-01", amount=-22.0),
        )
        with get_db(db_path) as conn:
            legacy = intake.preview_reclassify(
                conn, ids["legacy"], {"notes": "x"}, **booking_config(db_path),
            )
            older = intake.preview_reclassify(
                conn, ids["older"], {"notes": "x"}, **booking_config(db_path),
            )
        studio = {p["ledger"]: p for p in legacy["ledgers"]}["studio"]
        assert (studio["action"], studio["entry"], studio["posting_account"]) == (
            "legacy", None, "Expenses:Software",
        )
        studio = {p["ledger"]: p for p in older["ledgers"]}["studio"]
        assert (studio["action"], studio["reason"], studio["entry"]) == (
            "excluded", "before_books_from", None,
        )



# -----------------------------------------------------------------------------
# Monarch changing a stored transaction: rewritten in place, flagged where the
# user or a ledger owns the answer, missing rows flagged, re-created ids held,
# rows on an unmapped account stored and booked once the account is mapped.
# -----------------------------------------------------------------------------

WINDOW = ("2026-11-01", "2026-12-10")
THIRD_CARD_ID = "160000000000000303"


def monarch_category_rule(db_path, monarch_name, category):
    return config_store.create_transaction_rule(
        db_path, source=MONARCH,
        conditions=[{"field": "category", "op": "iexact", "value": monarch_name}],
        actions=[{"type": "category", "category_id": category["id"]}],
    )


def apply_changes(db_path, rows, *, window=WINDOW, model_pass=False, **overrides):
    config = {**setup(db_path), "rules": all_rules(db_path), **overrides}
    with get_db(db_path) as conn:
        return intake.apply_source_changes(
            conn, rows, window_start=window[0], window_end=window[1],
            model_pass=model_pass, **config,
        )


def detail(db_path, txn_id):
    return json.loads(row(db_path, txn_id)["review_detail_json"])


def ops_ctx(db_path):
    from types import SimpleNamespace

    return SimpleNamespace(db_path=db_path, ledgers=ledger_files(db_path))


def entry_amounts(entry):
    return {abs(posting.units.number) for posting in entry.postings}


@pytest.fixture
def monarch_categories(db_path):
    coffee_category = a_category(db_path, name="Coffee", account="Expenses:Example:Coffee")
    dining = a_category(db_path, name="Dining", account="Expenses:Example:Dining")
    monarch_category_rule(db_path, "Example Coffee", coffee_category)
    monarch_category_rule(db_path, "Example Dining", dining)
    map_monarch(db_path)
    return {"coffee": coffee_category, "dining": dining}


def coffee_payload(txn_id="m-1", **fields):
    return monarch_payload(txn_id, **{"category": "Example Coffee", **fields})


class TestApplySourceChanges:
    def test_a_recategorized_row_is_rewritten_in_place(self, db_path, monarch_categories):
        ingest(db_path, monarch_rows(coffee_payload()))
        (stored_row,) = stored(db_path)
        txn_id = stored_row["id"]
        entry_id = monarch_entry(db_path, "household", txn_id).meta["id"]
        result = apply_changes(db_path, monarch_rows(coffee_payload(category="Example Dining")))
        assert (result.changed, result.reclassified, result.source_changed) == (1, 1, 0)
        assert result.booking.replaced == 1
        changed = row(db_path, txn_id)
        assert changed["src_category"] == "Example Dining"
        assert changed["category_id"] == monarch_categories["dining"]["id"]
        assert changed["class_method"] == "rule"
        assert flags(db_path, txn_id) == []
        entry = monarch_entry(db_path, "household", txn_id)
        assert entry.meta["id"] == entry_id
        assert "Expenses:Example:Dining" in accounts_of(entry)
        assert count(db_path, "money_transactions") == 1
        check_clean(db_path, "household")

    def test_an_unchanged_fetch_writes_nothing(self, db_path, monarch_categories):
        ingest(db_path, monarch_rows(coffee_payload()))
        before = (ledger_bytes(db_path), stored(db_path))
        result = apply_changes(db_path, monarch_rows(coffee_payload()))
        assert result.changed == 0
        assert (ledger_bytes(db_path), stored(db_path)) == before

    def test_an_amount_change_takes_the_next_free_occurrence(self, db_path, monarch_categories):
        ingest(db_path, monarch_rows(coffee_payload("m-1"), coffee_payload("m-2", amount=-5.0)))
        first, second = stored(db_path)
        assert first["fingerprint"] != second["fingerprint"]
        apply_changes(db_path, monarch_rows(
            coffee_payload("m-1"), coffee_payload("m-2", amount=-4.5),
        ))
        moved = row(db_path, second["id"])
        assert moved["amount"] == "-4.50"
        assert (moved["fingerprint"], moved["occurrence"]) == (first["fingerprint"], 2)
        assert entry_amounts(monarch_entry(db_path, "household", second["id"])) == {Decimal("4.50")}
        check_clean(db_path, "household")

    def test_a_user_classified_row_keeps_its_classification_and_is_flagged(
        self, db_path, monarch_categories,
    ):
        supplies = a_category(db_path)
        ingest(db_path, monarch_rows(coffee_payload()))
        txn_id = stored(db_path)[0]["id"]
        with get_db(db_path) as conn:
            intake.reclassify(conn, txn_id, {"category_id": supplies["id"]},
                              **booking_config(db_path))
        result = apply_changes(db_path, monarch_rows(
            coffee_payload(category="Example Dining", amount=-6.0),
        ))
        assert (result.changed, result.reclassified, result.source_changed) == (1, 0, 1)
        changed = row(db_path, txn_id)
        assert (changed["category_id"], changed["class_method"]) == (supplies["id"], "user")
        assert changed["amount"] == "-6.00"
        assert flags(db_path, txn_id) == ["source_changed"]
        flagged = detail(db_path, txn_id)["source_changed"]
        assert flagged["changes"] == {
            "amount": {"old": "-4.50", "new": "-6.00"},
            "src_category": {"old": "Example Coffee", "new": "Example Dining"},
        }
        assert flagged["reasons"] == [{"reason": "user_classified"}]
        # The amount still rebooks; the category stays the user's.
        entry = monarch_entry(db_path, "household", txn_id)
        assert entry_amounts(entry) == {Decimal("6.00")}
        assert "Expenses:Studio:Supplies" in accounts_of(entry)

        # A later change before review folds into the same flag.
        apply_changes(db_path, monarch_rows(
            coffee_payload(category="Example Dining", amount=-6.0, notes="Refill"),
        ))
        flagged = detail(db_path, txn_id)["source_changed"]
        assert flagged["changes"]["amount"] == {"old": "-4.50", "new": "-6.00"}
        assert flagged["changes"]["src_notes"] == {"old": "", "new": "Refill"}
        with get_db(db_path) as conn:
            view = intake.get_imported(conn, txn_id, **booking_config(db_path))
        assert view["review_detail"]["source_changed"] == flagged
        check_clean(db_path, "household")

    def test_the_guarded_update_loses_to_a_concurrent_reclassify(
        self, db_path, monarch_categories, monkeypatch,
    ):
        supplies = a_category(db_path)
        ingest(db_path, monarch_rows(coffee_payload()))
        txn_id = stored(db_path)[0]["id"]
        real = intake._reset_columns

        def racing(*args, **kwargs):
            answer = real(*args, **kwargs)
            # The user's edit lands between the sync's read and its write.
            with get_db(db_path) as other:
                intake.reclassify(other, txn_id, {"category_id": supplies["id"]},
                                  **booking_config(db_path))
            return answer

        monkeypatch.setattr(intake, "_reset_columns", racing)
        result = apply_changes(db_path, monarch_rows(coffee_payload(category="Example Dining")))
        assert result.lost_races == 1
        changed = row(db_path, txn_id)
        assert (changed["category_id"], changed["class_method"]) == (supplies["id"], "user")
        assert changed["src_category"] == "Example Dining"
        assert flags(db_path, txn_id) == ["source_changed"]
        assert "Expenses:Studio:Supplies" in accounts_of(
            monarch_entry(db_path, "household", txn_id),
        )

    def test_a_diverged_entry_is_never_rewritten(self, db_path, monarch_categories):
        ingest(db_path, monarch_rows(coffee_payload("m-1"), coffee_payload("m-2", amount=-8.0)))
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        with get_db(db_path) as conn:
            conn.execute("UPDATE money_bookings SET state = 'diverged'")
        before = ledger_bytes(db_path)
        result = apply_changes(db_path, monarch_rows(
            coffee_payload("m-1", amount=-6.0),
            coffee_payload("m-2", amount=-8.0, category="Example Dining"),
        ))
        assert result.changed == 2
        assert ledger_bytes(db_path) == before
        assert "source_changed" in flags(db_path, ids["m-1"])
        assert detail(db_path, ids["m-1"])["source_changed"]["reasons"] == [
            {"reason": "diverged_entry", "ledger": "household"},
        ]
        # Not an amount, date or account: nothing in the ledger would be wrong.
        assert "source_changed" not in flags(db_path, ids["m-2"])
        assert row(db_path, ids["m-2"])["category_id"] == monarch_categories["dining"]["id"]

    def test_a_legacy_entry_is_never_rewritten_and_flagged(self, db_path):
        boundary(db_path)
        studio_tag_rule(db_path)
        for monarch_id in ("untagged", "amount", "notes"):
            legacy_synced(db_path, monarch_id, date="2026-12-05")
        ids = boundary_monarch(
            db_path, studio_payload("untagged", "2026-12-05"),
            studio_payload("amount", "2026-12-05", amount=-22.0),
            studio_payload("notes", "2026-12-05", amount=-23.0),
        )
        for txn_id in ids.values():
            assert studio_state(db_path, txn_id) == ("legacy", "")
        studio_before = ledger_path(db_path, "studio").read_bytes()
        notes = studio_payload("notes", "2026-12-05", amount=-23.0)
        notes["notes"] = "Annual plan"
        apply_changes(db_path, monarch_rows(
            studio_payload("untagged", "2026-12-05", tags=()),
            studio_payload("amount", "2026-12-05", amount=-25.0),
            notes,
        ))
        assert ledger_path(db_path, "studio").read_bytes() == studio_before
        for monarch_id in ("untagged", "amount"):
            txn_id = ids[monarch_id]
            assert studio_state(db_path, txn_id) == ("legacy", "")
            assert "source_changed" in flags(db_path, txn_id), monarch_id
            assert detail(db_path, txn_id)["source_changed"]["reasons"] == [
                {"reason": "legacy_entry", "ledger": "studio"},
            ]
        assert "source_changed" not in flags(db_path, ids["notes"])
        # Household is the store's own entry: rewritten.
        assert entry_amounts(monarch_entry(db_path, "household", ids["amount"])) == {
            Decimal("25.00"),
        }
        check_clean(db_path, *LEDGERS)

    def test_source_missing_inside_the_window_and_not_at_its_edge(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("inside", date="2026-11-10"),
            monarch_payload("edge", date="2026-11-03", amount=-5.0),
            monarch_payload("kept", date="2026-12-05", amount=-6.0),
        ))
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        before = ledger_bytes(db_path)
        kept = monarch_rows(monarch_payload("kept", date="2026-12-05", amount=-6.0))
        # Absent once is not missing yet: a fetch can drop a row at a page edge.
        first = apply_changes(db_path, kept)
        assert (first.missing, first.absent) == (0, 1)
        assert flags(db_path, ids["inside"]) == []
        result = apply_changes(db_path, kept)
        assert result.missing == 1
        assert flags(db_path, ids["inside"]) == ["source_missing"]
        assert "source_absent" not in detail(db_path, ids["inside"])
        assert flags(db_path, ids["edge"]) == []
        assert flags(db_path, ids["kept"]) == []
        # Nothing is removed on its own.
        assert bookings(db_path, ids["inside"])["household"]["state"] == "booked"
        assert ledger_bytes(db_path) == before

        # "Keep it" clears the flag, and the next sync does not raise it again.
        with get_db(db_path) as conn:
            intake.accept(conn, [ids["inside"]], **booking_config(db_path))
        assert apply_changes(db_path, kept).missing == 0
        assert flags(db_path, ids["inside"]) == []

        # Back in a fetch, then gone again twice: flagged again.
        back = apply_changes(db_path, monarch_rows(
            monarch_payload("inside", date="2026-11-10"),
            monarch_payload("kept", date="2026-12-05", amount=-6.0),
        ))
        assert back.returned == 1
        assert "source_missing" not in detail(db_path, ids["inside"])
        assert apply_changes(db_path, kept).missing == 0
        assert apply_changes(db_path, kept).missing == 1
        assert flags(db_path, ids["inside"]) == ["source_missing"]

    def test_a_row_skipped_for_the_user_is_not_raised_as_changed(self, db_path):
        """A row the system skipped on the user's behalf (an out-of-range
        mapping, a removed duplicate) is `user` only by that skip."""
        map_monarch(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("m-1", date="2026-11-10"),
            monarch_payload("m-2", date="2026-11-12", amount=-8.0, account_id=OTHER_CARD_ID),
        ))
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        # Mapped from a date after it: the row is skipped for the user.
        config_store.create_import_account(
            db_path, source=MONARCH, source_account=OTHER_CARD_ID, label="Other Card",
            ledgers={"household": HOUSEHOLD_CONTRA}, starts_on="2026-12-01",
        )
        with get_db(db_path) as conn:
            intake.rebook_unmapped(conn, rules=all_rules(db_path), **booking_config(db_path))
        assert (row(db_path, ids["m-2"])["skip"], row(db_path, ids["m-2"])["class_method"]) == (
            1, "user",
        )
        update_row(db_path, ids["m-1"], skip=1, class_method="user")
        changed = monarch_rows(
            monarch_payload("m-1", date="2026-11-10", notes="Split in Monarch"),
            monarch_payload("m-2", date="2026-11-12", amount=-8.0, account_id=OTHER_CARD_ID,
                            notes="Renamed"),
        )
        result = apply_changes(db_path, changed)
        assert result.changed == 2
        assert result.source_changed == 0
        for txn_id in ids.values():
            assert "source_changed" not in flags(db_path, txn_id)
        assert row(db_path, ids["m-1"])["src_notes"] == "Split in Monarch"

    def test_a_row_absent_from_one_fetch_only_is_never_flagged(self, db_path):
        map_monarch(db_path)
        both = monarch_rows(
            monarch_payload("a", date="2026-11-10"),
            monarch_payload("b", date="2026-11-12", amount=-5.0),
        )
        ingest(db_path, both)
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        apply_changes(db_path, both[1:])
        assert "source_absent" in detail(db_path, ids["a"])
        apply_changes(db_path, both)
        assert "source_absent" not in detail(db_path, ids["a"])
        # The count starts again: one more absence is still not missing.
        assert apply_changes(db_path, both[1:]).missing == 0
        assert flags(db_path, ids["a"]) == []

    def test_a_row_rules_no_longer_settle_goes_back_to_the_model(
        self, db_path, monarch_categories,
    ):
        result = ingest(db_path, monarch_rows(coffee_payload()))
        txn_id = stored(db_path)[0]["id"]
        assert row(db_path, txn_id)["class_method"] == "rule"
        changes = apply_changes(
            db_path, monarch_rows(coffee_payload(category="Nothing Known")), model_pass=True,
        )
        changed = row(db_path, txn_id)
        assert changed["class_method"] in intake.MODEL_PASS_METHODS
        assert changed["model_state"] == "pending"
        assert changes.pending == [txn_id]
        assert changes.pending_batches == [result.batch_id]
        assert batches(db_path)[0]["model_state"] == "pending"


class TestReplacedId:
    @pytest.fixture
    def replaced(self, db_path):
        """m-1 stored, then Monarch returns the same transaction as m-2 only."""
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        result = ingest(db_path, monarch_rows(monarch_payload("m-2")))
        old, new = stored(db_path)
        return result, old["id"], new["id"]

    def test_a_new_id_with_a_missing_rows_fingerprint_is_held(self, db_path, replaced):
        result, old_id, new_id = replaced
        assert (result.inserted, result.possible_duplicates, result.replaced) == (1, 1, 1)
        assert flags(db_path, new_id) == ["possible_duplicate"]
        # The old row is not missing until a second fetch also lacks it.
        assert flags(db_path, old_id) == []
        assert detail(db_path, old_id)["source_absent"]["replaced_by"] == new_id
        with get_db(db_path) as conn:
            view = intake.get_imported(conn, new_id, **booking_config(db_path))
        assert (view["duplicate_of"]["kind"], view["duplicate_of"]["id"]) == ("replaced", old_id)
        # Nothing books twice meanwhile.
        assert bookings(db_path, new_id) == {}
        assert sum(len(found) for found in imported_entries(db_path, "household").values()) == 1

    def test_the_old_row_is_flagged_missing_on_the_second_absence(self, db_path, replaced):
        _result, old_id, new_id = replaced
        fetched = monarch_rows(monarch_payload("m-2"))
        assert apply_changes(db_path, fetched).missing == 0
        assert apply_changes(db_path, fetched).missing == 1
        assert flags(db_path, old_id) == ["source_missing"]
        assert detail(db_path, old_id)["source_missing"]["replaced_by"] == new_id

    def test_the_pairing_is_released_when_the_old_row_comes_back(self, db_path, replaced):
        """The old id dropped out of one fetch at a page edge: both are real."""
        _result, old_id, new_id = replaced
        result = apply_changes(
            db_path, monarch_rows(monarch_payload("m-1"), monarch_payload("m-2")),
        )
        assert result.released == 1
        assert "possible_duplicate" not in flags(db_path, new_id)
        assert "source_absent" not in detail(db_path, old_id)
        assert set(imported_entries(db_path, "household")) == {
            f"{MONARCH}:{old_id}", f"{MONARCH}:{new_id}",
        }

    def test_after_use_the_new_one_the_old_row_is_not_flagged_later(self, db_path, replaced):
        _result, old_id, new_id = replaced
        with get_db(db_path) as conn:
            intake.decide_duplicate(conn, new_id, "replace", **booking_config(db_path))
        fetched = monarch_rows(monarch_payload("m-2"))
        apply_changes(db_path, fetched)
        assert apply_changes(db_path, fetched).missing == 0
        assert flags(db_path, old_id) == []

    def test_an_identical_row_beside_a_fetched_one_is_new(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        result = ingest(db_path, monarch_rows(monarch_payload("m-2")), fetched_ids=["m-1", "m-2"])
        assert (result.inserted, result.possible_duplicates, result.replaced) == (1, 0, 0)

    def test_use_the_new_one(self, db_path, replaced):
        _result, old_id, new_id = replaced
        with get_db(db_path) as conn:
            intake.decide_duplicate(conn, new_id, "replace", **booking_config(db_path))
        assert row(db_path, old_id)["skip"] == 1
        assert flags(db_path, old_id) == []
        assert bookings(db_path, old_id)["household"]["state"] == "removed"
        assert flags(db_path, new_id) == []
        assert set(imported_entries(db_path, "household")) == {f"{MONARCH}:{new_id}"}
        check_clean(db_path, "household")

    def test_keep_both(self, db_path, replaced):
        _result, old_id, new_id = replaced
        with get_db(db_path) as conn:
            intake.decide_duplicate(conn, new_id, "book", **booking_config(db_path))
        assert flags(db_path, old_id) == []
        assert flags(db_path, new_id) == []
        assert set(imported_entries(db_path, "household")) == {
            f"{MONARCH}:{old_id}", f"{MONARCH}:{new_id}",
        }

    def test_replace_is_only_for_a_re_created_row(self, db_path, tmp_path):
        overlap_accounts(db_path)
        import_rows(db_path, tmp_path, [coffee()])
        ingest(db_path, monarch_rows(monarch_payload("m-1", date="2026-12-04")))
        monarch_row = stored(db_path)[1]
        with get_db(db_path) as conn, pytest.raises(ValueError) as exc:
            intake.decide_duplicate(conn, monarch_row["id"], "replace", **booking_config(db_path))
        assert exc.value.field == "decision"
        assert flags(db_path, monarch_row["id"]) == ["possible_duplicate"]


class TestUnmappedAccount:
    def test_skipped_by_sync_even_with_a_default_contra(self, db_path):
        config_store.replace_ledger_routes(db_path, [
            {"ledger": "household", "takes": "all",
             "default_contra": "Liabilities:Example:Fallback"},
        ], known_ledgers=LEDGERS)
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        txn_id = stored(db_path)[0]["id"]
        assert bookings(db_path, txn_id) == {}
        assert sync(db_path, txn_id).waiting_unmapped == 1
        with get_db(db_path) as conn:
            intake.accept(conn, [txn_id], **booking_config(db_path))
        assert flags(db_path, txn_id) == ["unmapped_account"]
        assert bookings(db_path, txn_id) == {}
        assert imported_entries(db_path, "household") == {}

    def test_mapping_the_account_books_its_rows(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("m-1", account_id=OTHER_CARD_ID),
            monarch_payload("m-2", account_id=OTHER_CARD_ID, date="2026-12-03", amount=-7.0),
        ))
        answer = intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID, label="Other Card",
            ledgers={"household": "Liabilities:Example:Other"},
        )
        assert answer["import_account"]["source_account"] == OTHER_CARD_ID
        assert answer["rebook"]["booked"] == 2
        for stored_row in stored(db_path):
            assert flags(db_path, stored_row["id"]) == []
            entry = monarch_entry(db_path, "household", stored_row["id"])
            assert "Liabilities:Example:Other" in accounts_of(entry)
        check_clean(db_path, "household")

    def test_mapping_classifies_waiting_rows_by_a_ledger_account_rule(self, db_path):
        """ISSUE-1309: a waiting row had no ledger account when it was
        classified, so a `ledger_account` rule could only reach it once the
        mapping classifies it again."""
        from istota.money import intake_ops

        map_monarch(db_path)
        supplies = a_category(db_path)
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "ledger_account", "op": "starts_with",
                         "value": "Liabilities:Example:Other"}],
            actions=[{"type": "category", "category_id": supplies["id"]}],
        )
        ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        txn_id = stored(db_path)[0]["id"]
        assert row(db_path, txn_id)["category_id"] != supplies["id"]

        answer = intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        assert answer["rebook"]["booked"] == 1
        mapped = row(db_path, txn_id)
        assert (mapped["category_id"], mapped["class_method"]) == (supplies["id"], "rule")
        assert flags(db_path, txn_id) == []
        entry = monarch_entry(db_path, "household", txn_id)
        assert accounts_of(entry) == {"Liabilities:Example:Other", "Expenses:Studio:Supplies"}
        check_clean(db_path, "household")

    def test_a_row_the_user_classified_while_waiting_keeps_it(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        supplies = a_category(db_path)
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "ledger_account", "op": "starts_with",
                         "value": "Liabilities:Example:Other"}],
            actions=[{"type": "category", "category_id": supplies["id"]},
                     {"type": "tags", "add": ["business"]}],
        )
        ingest(db_path, monarch_rows(
            monarch_payload("mine", account_id=OTHER_CARD_ID),
            monarch_payload("dup", account_id=OTHER_CARD_ID, date="2026-12-03", amount=-7.0),
        ))
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        with get_db(db_path) as conn:
            intake.reclassify(conn, ids["mine"], {"payee": "Mine"}, **booking_config(db_path))
        update_row(db_path, ids["dup"], skip=1, class_method="user")
        before = {txn_id: row(db_path, txn_id) for txn_id in ids.values()}

        answer = intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        assert answer["rebook"]["booked"] == 2
        for txn_id, was in before.items():
            now = row(db_path, txn_id)
            for column in ("category_id", "tags_json", "payee", "skip", "class_method"):
                assert now[column] == was[column], column
            assert flags(db_path, txn_id) == []
        assert row(db_path, ids["mine"])["payee"] == "Mine"
        assert bookings(db_path, ids["dup"]) == {}

    def test_an_accepted_waiting_row_keeps_its_acceptance_when_nothing_changes(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        supplies = a_category(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        txn_id = stored(db_path)[0]["id"]
        update_row(
            db_path, txn_id, class_method="model", category_id=supplies["id"],
            model_json=json.dumps({"category_id": supplies["id"], "tags": [], "payee": None,
                                   "confidence": 0.95}),
        )
        with get_db(db_path) as conn:
            intake.accept(conn, [txn_id], **booking_config(db_path))
        accepted = row(db_path, txn_id)
        assert accepted["confirmed_at"] is not None
        assert flags(db_path, txn_id) == ["unmapped_account"]

        intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        mapped = row(db_path, txn_id)
        assert mapped["confirmed_at"] == accepted["confirmed_at"]
        assert (mapped["category_id"], mapped["class_method"]) == (supplies["id"], "model")
        assert flags(db_path, txn_id) == []
        monarch_entry(db_path, "household", txn_id)

    def test_an_accepted_waiting_row_a_rule_changes_goes_back_to_review(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        supplies = a_category(db_path)
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "ledger_account", "op": "starts_with",
                         "value": "Liabilities:Example:Other"}],
            actions=[{"type": "category", "category_id": supplies["id"]}],
        )
        ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        txn_id = stored(db_path)[0]["id"]
        with get_db(db_path) as conn:
            intake.accept(conn, [txn_id], **booking_config(db_path))
        assert row(db_path, txn_id)["confirmed_at"] is not None

        intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        mapped = row(db_path, txn_id)
        assert mapped["category_id"] == supplies["id"]
        assert mapped["confirmed_at"] is None

    def test_a_sync_classifies_rows_whose_account_was_mapped_without_a_rebook(self, db_path):
        """The path a busy save leaves its rows to: the next sync's
        `apply_source_changes` classifies them again and queues the model."""
        map_monarch(db_path)
        config_store.create_transaction_rule(
            db_path, source=MONARCH,
            conditions=[{"field": "ledger_account", "op": "starts_with",
                         "value": "Liabilities:Example:Other"}],
            actions=[{"type": "tags", "add": ["business"]}],
        )
        rows = monarch_rows(
            monarch_payload("m-1", account_id=OTHER_CARD_ID),
            monarch_payload("m-2", account_id=OTHER_CARD_ID, date="2026-12-03", amount=-7.0,
                            category="Nothing Known"),
        )
        ingested = ingest(db_path, rows)
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        config_store.create_import_account(
            db_path, source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        result = apply_changes(db_path, rows, model_pass=True)
        assert result.remapped["booked"] == 2
        for txn_id in ids.values():
            assert json.loads(row(db_path, txn_id)["tags_json"]) == ["business"]
            assert "unmapped_account" not in flags(db_path, txn_id)
            monarch_entry(db_path, "household", txn_id)
        assert ids["m-2"] in result.pending
        assert result.pending_batches == [ingested.batch_id]

    def test_a_waiting_row_the_model_never_answered_goes_to_it(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, monarch_rows(
            monarch_payload("m-1", account_id=OTHER_CARD_ID, category="Nothing Known"),
        ))
        txn_id = stored(db_path)[0]["id"]
        assert row(db_path, txn_id)["model_state"] == ""
        config_store.create_import_account(
            db_path, source=MONARCH, source_account=OTHER_CARD_ID,
            ledgers={"household": "Liabilities:Example:Other"},
        )
        with get_db(db_path) as conn:
            rebooked = intake.rebook_unmapped(
                conn, rules=all_rules(db_path), model_pass=True, **booking_config(db_path),
            )
        assert rebooked.booked == 1
        assert row(db_path, txn_id)["model_state"] == "pending"
        assert (rebooked.pending, rebooked.pending_batches) == ([txn_id], [result.batch_id])
        assert batches(db_path)[0]["model_state"] == "pending"

    def test_rows_out_of_range_or_disabled_are_skipped_with_the_reason(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("early", account_id=OTHER_CARD_ID, date="2026-11-20"),
            monarch_payload("late", account_id=OTHER_CARD_ID, date="2026-12-05", amount=-7.0),
            monarch_payload("off", account_id=THIRD_CARD_ID, amount=-8.0),
        ))
        ids = {r["source_id"]: r["id"] for r in stored(db_path)}
        answer = intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
            starts_on="2026-12-01", ledgers={"household": "Liabilities:Example:Other"},
        )
        assert (answer["rebook"]["booked"], answer["rebook"]["skipped"]) == (
            1, {"before_start": 1},
        )
        early = row(db_path, ids["early"])
        assert (early["skip"], early["class_method"]) == (1, "user")
        assert flags(db_path, ids["early"]) == []
        assert detail(db_path, ids["early"]) == {"unmapped_account": {"skipped": "before_start"}}
        assert bookings(db_path, ids["early"]) == {}
        monarch_entry(db_path, "household", ids["late"])

        disabled = intake_ops.create_import_account(
            ops_ctx(db_path), source=MONARCH, source_account=THIRD_CARD_ID, enabled=False,
            ledgers={"household": "Liabilities:Example:Third"},
        )
        assert disabled["rebook"]["skipped"] == {"not_imported": 1}
        assert row(db_path, ids["off"])["skip"] == 1

    def test_renaming_an_account_onto_the_unmapped_one_books_its_rows(self, db_path):
        from istota.money import intake_ops

        account = map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        answer = intake_ops.update_import_account(
            ops_ctx(db_path), account["id"], source_account=OTHER_CARD_ID,
        )
        assert answer["rebook"]["booked"] == 1
        monarch_entry(db_path, "household", stored(db_path)[0]["id"])

    def test_a_busy_import_leaves_the_rebook_to_the_next_sync(self, db_path):
        from istota.money import intake_ops

        map_monarch(db_path)
        rows = monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID))
        ingest(db_path, rows)
        txn_id = stored(db_path)[0]["id"]
        with intake_ops.import_lock(db_path):
            answer = intake_ops.create_import_account(
                ops_ctx(db_path), source=MONARCH, source_account=OTHER_CARD_ID,
                ledgers={"household": "Liabilities:Example:Other"},
            )
        assert answer["rebook"] == {"status": "skipped", "reason": "busy"}
        assert flags(db_path, txn_id) == ["unmapped_account"]
        result = apply_changes(db_path, rows)
        assert result.remapped["booked"] == 1
        assert flags(db_path, txn_id) == []
        monarch_entry(db_path, "household", txn_id)

    def test_a_row_moved_onto_an_unmapped_account_waits_for_it(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        txn_id = stored(db_path)[0]["id"]
        before = ledger_bytes(db_path)
        apply_changes(db_path, monarch_rows(monarch_payload("m-1", account_id=OTHER_CARD_ID)))
        assert row(db_path, txn_id)["source_account"] == OTHER_CARD_ID
        assert "unmapped_account" in flags(db_path, txn_id)
        assert ledger_bytes(db_path) == before


class TestImportsForThePage:
    """What the Import and Review pages read beside the rows: the recent
    batches with their kind, and a Monarch row's account as Monarch names it."""

    def test_recent_batches_lists_committed_ones_newest_first_with_their_kind(
        self, db_path, tmp_path,
    ):
        setup(db_path)
        map_account(db_path, EVERYDAY)
        file_batch = stage(db_path, export(tmp_path, [coffee()])).batch_id
        commit(db_path, file_batch)
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        stage(db_path, export(tmp_path, [coffee(date="Dec-05-2026")], name="later.csv"))
        with get_db(db_path) as conn:
            recent = intake.recent_batches(conn)
        assert [(b["source"], b["kind"], b["state"]) for b in recent] == [
            (MONARCH, "sync", "committed"),
            (SOURCE, "file", "committed"),
        ]
        assert recent[0]["source_label"] == "Monarch"
        assert recent[1]["id"] == file_batch

    def test_recent_batches_stops_at_the_limit(self, db_path, tmp_path):
        setup(db_path)
        map_account(db_path, EVERYDAY)
        for day in ("02", "03", "04"):
            commit(db_path, stage(
                db_path, export(tmp_path, [coffee(date=f"Dec-{day}-2026")], name=f"{day}.csv"),
            ).batch_id)
        with get_db(db_path) as conn:
            assert len(intake.recent_batches(conn, limit=2)) == 2

    def test_a_monarch_row_carries_the_account_name_monarch_gave(self, db_path, tmp_path):
        setup(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("m-1", account_id=OTHER_CARD_ID, account_name="Travel Card"),
        ))
        map_account(db_path, EVERYDAY)
        commit(db_path, stage(db_path, export(tmp_path, [coffee()])).batch_id)
        with get_db(db_path) as conn:
            listed = intake.list_imported(conn, **booking_config(db_path))["transactions"]
        by_source = {r["source"]: r for r in listed}
        assert by_source[MONARCH]["source_account"] == OTHER_CARD_ID
        assert by_source[MONARCH]["source_account_name"] == "Travel Card"
        assert by_source[SOURCE]["source_account_name"] == ""

    def test_a_row_carries_the_payee_its_source_gave(self, db_path, tmp_path):
        # Monarch's merchant is not in the statement text, so a rule drafted
        # from the row needs it to match on rather than the description.
        setup(db_path)
        ingest(db_path, monarch_rows(
            monarch_payload("m-1", merchant="Riverside Coffee", statement="POS 0314 #4417"),
        ))
        with get_db(db_path) as conn:
            (row,) = intake.list_imported(conn, **booking_config(db_path))["transactions"]
        assert row["description"] == "POS 0314 #4417"
        assert row["src_payee"] == "Riverside Coffee"


# -----------------------------------------------------------------------------
# Splits: a row's classification booked as parts, one entry per ledger.
# -----------------------------------------------------------------------------


class TestUnsplitEntriesAreUnchanged:
    """Splits rewrite nothing booked before them. The golden text was written
    by the booking code before splits existed, so it pins today's bytes."""

    GOLDEN_HOUSEHOLD = (
        'option "title" "household"\n'
        'option "operating_currency" "USD"\n'
        '\n'
        '2000-01-01 open Expenses:Food:Restaurants\n'
        '  opened-by: "import"\n'
        '\n'
        '2000-01-01 open Liabilities:Example:Everyday\n'
        '  opened-by: "import"\n'
        '\n'
        '2000-01-01 open Expenses:Uncategorized:Business\n'
        '  opened-by: "import"\n'
        '\n'
        '2000-01-01 open Expenses:Uncategorized:Uncharted\n'
        '  opened-by: "import"\n'
        '\n'
        '2026-12-02 * "Riverside Coffee" "Food › Restaurants"\n'
        '  id: "guard-001"\n'
        '  import-ref: "fidelity-fullview-csv:1"\n'
        '  Expenses:Food:Restaurants  4.50 USD\n'
        '  Liabilities:Example:Everyday\n'
        '\n'
        '2026-12-03 * "Sample Software" "Business" #business\n'
        '  id: "guard-002"\n'
        '  import-ref: "fidelity-fullview-csv:2"\n'
        '  Expenses:Uncategorized:Business  21.00 USD\n'
        '  Liabilities:Example:Everyday\n'
        '\n'
        '2026-12-04 * "Mystery Shop" "Uncharted"\n'
        '  id: "guard-004"\n'
        '  import-ref: "fidelity-fullview-csv:3"\n'
        '  Expenses:Uncategorized:Uncharted  3.00 USD\n'
        '  Liabilities:Example:Everyday\n'
        '\n'
        '2026-12-05 * "Riverside Coffee Refund" "Returned cups"\n'
        '  id: "guard-005"\n'
        '  import-ref: "fidelity-fullview-csv:4"\n'
        '  Liabilities:Example:Everyday  12.00 USD\n'
        '  Expenses:Food:Restaurants\n'
    )
    GOLDEN_STUDIO = (
        'option "title" "studio"\n'
        'option "operating_currency" "USD"\n'
        '\n'
        '2000-01-01 open Expenses:Uncategorized:Business\n'
        '  opened-by: "import"\n'
        '\n'
        '2000-01-01 open Equity:Owner-Contributions\n'
        '  opened-by: "import"\n'
        '\n'
        '2026-12-03 * "Sample Software" "Business" #business\n'
        '  id: "guard-003"\n'
        '  import-ref: "fidelity-fullview-csv:2"\n'
        '  Expenses:Uncategorized:Business  21.00 USD\n'
        '  Equity:Owner-Contributions\n'
    )

    def test_booked_rows_sync_unchanged_and_byte_identical(self, db_path, tmp_path, monkeypatch):
        ids = iter(range(1, 100))
        monkeypatch.setattr(intake, "new_txn_id", lambda: f"guard-{next(ids):03d}")
        two_routes(db_path)
        software_rule(db_path)
        map_account(db_path, EVERYDAY)
        config_store.create_transaction_rule(
            db_path, source=SOURCE,
            conditions=[{"field": "description", "op": "contains", "value": "REFUND"}],
            actions=[{"type": "notes", "notes": "Returned cups"}],
        )
        import_rows(db_path, tmp_path, [
            coffee(), software(), mystery(),
            coffee(date="Dec-05-2026", description="Riverside Coffee Refund", amount="12.00"),
        ])
        written = {name: text.decode() for name, text in ledger_bytes(db_path).items()}
        assert written == {"household": self.GOLDEN_HOUSEHOLD, "studio": self.GOLDEN_STUDIO}

        with get_db(db_path) as conn:
            result = intake.sync_rows(
                conn, [r["id"] for r in stored(db_path)], **booking_config(db_path),
            )
        assert result.unchanged == 5
        assert (result.appended, result.replaced, result.removed, result.diverged) == (0, 0, 0, 0)
        assert {name: text.decode() for name, text in ledger_bytes(db_path).items()} == written
        check_clean(db_path, *LEDGERS)


PHONE_HOUSEHOLD = "Expenses:Utilities:Phone"
PHONE_STUDIO = "Expenses:Phone"
BUSINESS_HALF = [{"percent": "50", "tags": ["business"]}, {"rest": True}]


def phone_category(db_path):
    """A category booking to one account in the household ledger and another
    in the studio ledger, as `category_ledger_accounts` maps it."""
    return config_store.create_category(
        db_path, name="Phone", group_name="Utilities", kind="expense",
        account=PHONE_HOUSEHOLD, ledger_accounts={"studio": PHONE_STUDIO},
    )


def home_category(db_path, name, account):
    return config_store.create_category(
        db_path, name=name, group_name="Home", kind="expense", account=account,
    )


def phone_bill(date="Dec-06-2026", amount="-80.00"):
    return Row("Example Phone Co", date, "Bills", "Phone", "EXPENSE", EVERYDAY, amount)


def set_split(db_path, txn_id, parts):
    update_row(db_path, txn_id, splits_json=json.dumps(parts))


def postings_of(entry):
    return [(posting.account, posting.units.number) for posting in entry.postings]


def user_category(db_path, txn_id, category_id):
    with get_db(db_path) as conn:
        intake.reclassify(conn, txn_id, {"category_id": category_id}, **booking_config(db_path))


def imported_view(db_path, txn_id):
    with get_db(db_path) as conn:
        return intake.get_imported(conn, txn_id, **booking_config(db_path))


class TestSplitBooking:
    @pytest.fixture
    def phone(self, db_path, tmp_path):
        """A phone bill the user put in Utilities › Phone, booked whole into
        the household ledger only."""
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [phone_bill()])
        txn_id = stored(db_path)[0]["id"]
        user_category(db_path, txn_id, phone_category(db_path)["id"])
        assert set(bookings(db_path, txn_id)) == {"household"}
        return txn_id

    def test_the_business_half_books_into_the_tagged_ledger_alone(self, db_path, phone):
        household_before = ledger_path(db_path, "household").read_bytes()
        set_split(db_path, phone, BUSINESS_HALF)

        result = sync(db_path, phone)

        assert (result.appended, result.unchanged, result.replaced) == (1, 1, 0)
        assert ledger_path(db_path, "household").read_bytes() == household_before
        studio = one_entry(db_path, "studio", phone)
        assert studio.tags == {"business"}
        assert studio.narration == "Utilities › Phone"
        assert studio.meta["full-amount"] == "80.00 USD"
        assert postings_of(studio) == [
            (PHONE_STUDIO, Decimal("40.00")), (BUSINESS_CONTRA, Decimal("-40.00")),
        ]
        household = one_entry(db_path, "household", phone)
        assert "full-amount" not in household.meta
        assert household.tags == frozenset()
        booked = bookings(db_path, phone)
        assert booked["studio"]["posting_account"] == PHONE_STUDIO
        assert booked["studio"]["contra_account"] == BUSINESS_CONTRA
        assert json.loads(booked["studio"]["postings_json"]) == [
            {"account": PHONE_STUDIO, "amount": "40.00"},
        ]
        # Every part lands on one account: the unsplit entry, but a split row.
        assert json.loads(booked["household"]["postings_json"]) == [
            {"account": PHONE_HOUSEHOLD, "amount": "80.00"},
        ]
        check_clean(db_path, *LEDGERS)

    def test_a_whole_tagged_part_beside_an_empty_rest_leaves_the_household_untagged(
        self, db_path, phone,
    ):
        # The rest resolves to 0.00 and posts nothing, but it is still a part
        # of the household entry, so #business is not shared by every part.
        set_split(db_path, phone, [{"percent": "100", "tags": ["business"]}, {"rest": True}])

        sync(db_path, phone)

        household = one_entry(db_path, "household", phone)
        assert household.tags == frozenset()
        assert postings_of(household) == [
            (PHONE_HOUSEHOLD, Decimal("80.00")), (HOUSEHOLD_CONTRA, Decimal("-80.00")),
        ]
        studio = one_entry(db_path, "studio", phone)
        assert studio.tags == {"business"}
        assert "full-amount" not in studio.meta
        check_clean(db_path, *LEDGERS)

    def test_a_tag_every_part_carries_still_tags_the_entry(self, db_path, phone):
        set_split(db_path, phone, [
            {"percent": "50", "tags": ["business", "travel"]}, {"rest": True, "tags": ["travel"]},
        ])

        sync(db_path, phone)

        assert one_entry(db_path, "household", phone).tags == {"travel"}
        assert one_entry(db_path, "studio", phone).tags == {"business", "travel"}
        check_clean(db_path, *LEDGERS)

    def test_the_row_and_its_bookings_show_the_split(self, db_path, phone):
        unsplit = imported_view(db_path, phone)
        assert unsplit["splits"] == []
        assert (unsplit["bookings"][0]["postings"], unsplit["bookings"][0]["amount"]) == (None, None)

        set_split(db_path, phone, BUSINESS_HALF)
        sync(db_path, phone)

        view = imported_view(db_path, phone)
        assert view["splits"] == BUSINESS_HALF
        by_ledger = {b["ledger"]: b for b in view["bookings"]}
        assert by_ledger["studio"]["postings"] == [{"account": PHONE_STUDIO, "amount": "40.00"}]
        assert by_ledger["studio"]["amount"] == "40.00"
        assert by_ledger["household"]["amount"] == "80.00"

    def test_clearing_the_split_takes_the_share_back_out(self, db_path, phone):
        set_split(db_path, phone, BUSINESS_HALF)
        sync(db_path, phone)
        set_split(db_path, phone, [])

        result = sync(db_path, phone)

        assert (result.removed, result.unchanged) == (1, 1)
        assert ref(phone) not in imported_entries(db_path, "studio")
        assert bookings(db_path, phone)["household"]["postings_json"] is None
        check_clean(db_path, *LEDGERS)

    def test_a_ledger_reached_through_a_parts_tag_is_not_held(self, db_path, phone):
        # A part's tag comes from a firm rule or the user, never the model.
        update_row(db_path, phone, class_method="rule", confirmed_at=None, rule_tags_json="[]")
        set_split(db_path, phone, BUSINESS_HALF)
        result = sync(db_path, phone)
        assert result.held == 0
        studio = bookings(db_path, phone)["studio"]
        assert (studio["state"], studio["reason"]) == ("booked", "")

    def test_a_routing_tag_the_model_put_on_the_row_still_holds(self, db_path, phone):
        update_row(
            db_path, phone, class_method="model", confirmed_at=None,
            tags_json='["business"]', rule_tags_json="[]",
        )
        set_split(db_path, phone, [{"percent": "50", "skip_ledgers": ["household"]},
                                   {"rest": True}])
        result = sync(db_path, phone)
        assert result.held == 1
        studio = bookings(db_path, phone)["studio"]
        assert (studio["state"], studio["reason"]) == ("held", "model_tag")

    def test_a_diverged_entry_is_compared_with_its_own_ledgers_header(self, db_path, phone):
        from istota.money.core.edit import edit_transaction

        set_split(db_path, phone, BUSINESS_HALF)
        sync(db_path, phone)
        studio_id = one_entry(db_path, "studio", phone).meta["id"]
        edit_transaction(ledger_path(db_path, "studio"), studio_id, new_narration="By hand")
        update_row(db_path, phone, notes="Line rental")
        sync(db_path, phone)
        assert bookings(db_path, phone)["studio"]["state"] == "diverged"

        view = {b["ledger"]: b for b in imported_view(db_path, phone)["bookings"]}
        # The studio entry carries #business by right; only the narration moved.
        assert [d["field"] for d in view["studio"]["in_ledger"]["differs"]] == ["narration"]

    def test_the_business_half_reaches_the_tax_estimate(self, db_path, phone):
        from istota.money.core.models import TaxConfig
        from istota.money.core.tax import query_se_income

        config = TaxConfig(
            tax_year=2026, se_income_accounts=["Income:Studio"],
            se_expense_accounts=[PHONE_STUDIO],
        )
        studio = ledger_path(db_path, "studio")
        before = query_se_income(studio, config, 12)
        set_split(db_path, phone, BUSINESS_HALF)
        sync(db_path, phone)
        assert before - query_se_income(studio, config, 12) == pytest.approx(40.0)

    def test_the_preview_shows_the_entries_the_write_then_makes(self, db_path, phone):
        import re

        set_split(db_path, phone, BUSINESS_HALF)
        with get_db(db_path) as conn:
            preview = intake.preview_reclassify(
                conn, phone, {"notes": "Line rental"}, **booking_config(db_path),
            )
        planned = {p["ledger"]: p for p in preview["ledgers"]}
        assert (planned["household"]["action"], planned["studio"]["action"]) == ("replace", "append")
        with get_db(db_path) as conn:
            intake.reclassify(conn, phone, {"notes": "Line rental"}, **booking_config(db_path))

        assert planned["household"]["entry"] == entry_block(db_path, "household", phone)
        studio_text = planned["studio"]["entry"]
        preview_id = re.search(r'id: "([^"]+)"', studio_text).group(1)
        booked_id = bookings(db_path, phone)["studio"]["entry_id"]
        assert studio_text.replace(preview_id, booked_id) == entry_block(db_path, "studio", phone)
        assert planned["studio"]["posting_account"] == PHONE_STUDIO


def entry_block(db_path, name, txn_id):
    """The entry's text exactly as the ledger file holds it."""
    text = ledger_path(db_path, name).read_text()
    for block in text.split("\n\n"):
        if f'import-ref: "{ref(txn_id)}"' in block:
            return block.strip("\n")
    raise AssertionError(f"no entry for {txn_id} in {name}")


class TestMultiCategorySplit:
    @pytest.fixture
    def receipt(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        supplies = a_category(db_path)
        groceries = home_category(db_path, "Groceries", "Expenses:Home:Groceries")
        electronics = home_category(db_path, "Electronics", "Expenses:Home:Electronics")
        import_rows(db_path, tmp_path, [
            Row("Example Warehouse", "Dec-07-2026", "Shopping", "General", "EXPENSE",
                EVERYDAY, "-100.00"),
        ])
        txn_id = stored(db_path)[0]["id"]
        user_category(db_path, txn_id, supplies["id"])
        return txn_id, supplies["id"], groceries["id"], electronics["id"]

    def test_parts_post_by_category_and_one_account_merges(self, db_path, receipt):
        txn_id, supplies, groceries, electronics = receipt
        set_split(db_path, txn_id, [
            {"amount": "62.40", "category_id": groceries},
            {"amount": "18.99", "category_id": electronics},
            {"amount": "5.00", "category_id": supplies},
            {"rest": True},
        ])

        result = sync(db_path, txn_id)

        assert result.replaced == 1
        entry = one_entry(db_path, "household", txn_id)
        assert postings_of(entry) == [
            ("Expenses:Home:Groceries", Decimal("62.40")),
            ("Expenses:Home:Electronics", Decimal("18.99")),
            ("Expenses:Studio:Supplies", Decimal("18.61")),
            (HOUSEHOLD_CONTRA, Decimal("-100.00")),
        ]
        # The parts disagree on the category, so the chain skips its label.
        assert entry.narration == "Shopping"
        assert "full-amount" not in entry.meta
        booked = bookings(db_path, txn_id)["household"]
        assert booked["posting_account"] == "Expenses:Home:Groceries"
        assert [p["amount"] for p in json.loads(booked["postings_json"])] == [
            "62.40", "18.99", "18.61",
        ]
        check_clean(db_path, "household")

    def test_a_refund_keeps_its_sign_on_every_part(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        supplies = a_category(db_path)
        groceries = home_category(db_path, "Groceries", "Expenses:Home:Groceries")
        import_rows(db_path, tmp_path, [
            Row("Example Warehouse Return", "Dec-08-2026", "Shopping", "General", "EXPENSE",
                EVERYDAY, "20.01"),
        ])
        txn_id = stored(db_path)[0]["id"]
        user_category(db_path, txn_id, supplies["id"])
        set_split(db_path, txn_id, [{"percent": "50", "category_id": groceries["id"]},
                                    {"rest": True}])

        sync(db_path, txn_id)

        assert postings_of(one_entry(db_path, "household", txn_id)) == [
            ("Expenses:Home:Groceries", Decimal("-10.00")),
            ("Expenses:Studio:Supplies", Decimal("-10.01")),
            (HOUSEHOLD_CONTRA, Decimal("20.01")),
        ]
        check_clean(db_path, "household")


class TestSplitUnfit:
    @pytest.fixture
    def small(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [phone_bill(amount="-35.00")])
        return stored(db_path)[0]["id"]

    def test_a_split_that_does_not_fit_waits_and_books_once_it_does(self, db_path, small):
        before = ledger_bytes(db_path)
        booked_before = bookings(db_path, small)
        set_split(db_path, small, [{"amount": "40.00", "tags": ["business"]}, {"rest": True}])

        result = sync(db_path, small)

        assert result.waiting_split == 1
        assert (result.appended, result.replaced, result.removed, result.unchanged) == (0, 0, 0, 0)
        assert ledger_bytes(db_path) == before
        assert bookings(db_path, small) == booked_before
        assert "split_unfit" in flags(db_path, small)
        detail = json.loads(row(db_path, small)["review_detail_json"])
        assert detail["split_unfit"] == {"total": "35.00", "fixed": "40.00"}
        view = imported_view(db_path, small)
        assert view["review_detail"]["split_unfit"] == {"total": "35.00", "fixed": "40.00"}
        with get_db(db_path) as conn:
            listed = intake.list_imported(conn, flag="split_unfit", **booking_config(db_path))
        assert [r["id"] for r in listed["transactions"]] == [small]

        set_split(db_path, small, [{"amount": "20.00", "tags": ["business"]}, {"rest": True}])
        again = sync(db_path, small)

        assert again.waiting_split == 0
        assert again.appended == 1
        assert "split_unfit" not in flags(db_path, small)
        assert "split_unfit" not in json.loads(row(db_path, small)["review_detail_json"])
        studio = one_entry(db_path, "studio", small)
        assert studio.meta["full-amount"] == "35.00 USD"
        assert postings_of(studio)[0][1] == Decimal("20.00")
        check_clean(db_path, *LEDGERS)

    def test_the_import_preview_says_the_row_waits_as_the_commit_does(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        split_rule(db_path, [{"amount": "40.00", "tags": ["business"]}, {"rest": True}])
        batch = stage(db_path, export(tmp_path, [phone_bill(amount="-35.00")]))

        (previewed,) = preview(db_path, batch.batch_id).rows
        before = ledger_bytes(db_path)

        assert previewed["ledgers"] == [
            {"ledger": name, "held": True, "state": "held", "reason": "split_unfit"}
            for name in LEDGERS
        ]

        commit(db_path, batch.batch_id)

        (stored_row,) = stored(db_path)
        assert "split_unfit" in flags(db_path, stored_row["id"])
        assert bookings(db_path, stored_row["id"]) == {}
        assert ledger_bytes(db_path) == before

    def test_reset_leaves_a_row_whose_split_does_not_fit(self, db_path, small):
        set_split(db_path, small, [{"amount": "40.00", "tags": ["business"]}, {"rest": True}])
        with get_db(db_path) as conn:
            assert intake.preview_reset(conn, small, **booking_config(db_path))["blocked"] \
                == "split_unfit"


def reclassify(db_path, txn_id, changes):
    with get_db(db_path) as conn:
        return intake.reclassify(conn, txn_id, changes, **booking_config(db_path))


def preview_reclassify(db_path, txn_id, changes):
    with get_db(db_path) as conn:
        return intake.preview_reclassify(conn, txn_id, changes, **booking_config(db_path))


class TestReclassifySplit:
    """The user's split through `reclassify`: checked, fitted to the row's
    amount, then booked by the same pass as any other change."""

    @pytest.fixture
    def phone(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        import_rows(db_path, tmp_path, [phone_bill()])
        txn_id = stored(db_path)[0]["id"]
        user_category(db_path, txn_id, phone_category(db_path)["id"])
        return txn_id

    def test_the_users_split_is_written_and_books_the_business_half(self, db_path, phone):
        household_before = ledger_path(db_path, "household").read_bytes()

        result = reclassify(db_path, phone, {"splits": BUSINESS_HALF})

        assert (result.appended, result.unchanged) == (1, 1)
        stored_row = row(db_path, phone)
        assert json.loads(stored_row["splits_json"]) == BUSINESS_HALF
        assert stored_row["class_method"] == "user"
        assert ledger_path(db_path, "household").read_bytes() == household_before
        studio = one_entry(db_path, "studio", phone)
        assert studio.tags == {"business"}
        assert studio.meta["full-amount"] == "80.00 USD"
        assert postings_of(studio) == [
            (PHONE_STUDIO, Decimal("40.00")), (BUSINESS_CONTRA, Decimal("-40.00")),
        ]
        assert json.loads(bookings(db_path, phone)["studio"]["postings_json"]) == [
            {"account": PHONE_STUDIO, "amount": "40.00"},
        ]
        check_clean(db_path, *LEDGERS)

    def test_the_preview_is_what_reclassify_then_writes(self, db_path, phone):
        before = ledger_bytes(db_path)
        previewed = preview_reclassify(db_path, phone, {"splits": BUSINESS_HALF})
        assert ledger_bytes(db_path) == before
        assert previewed["classification"]["splits"] == BUSINESS_HALF
        by_ledger = {entry["ledger"]: entry for entry in previewed["ledgers"]}
        assert by_ledger["studio"]["action"] == "append"

        reclassify(db_path, phone, {"splits": BUSINESS_HALF})

        # An appended entry's id is drawn when it is written, so the preview's differs.
        def without_id(text):
            return re.sub(r'  id: "[0-9a-f]+"\n', "", text)

        for name in LEDGERS:
            assert without_id(by_ledger[name]["entry"].strip()) in without_id(
                ledger_path(db_path, name).read_text()
            )

    def test_an_empty_list_clears_the_split(self, db_path, phone):
        reclassify(db_path, phone, {"splits": BUSINESS_HALF})

        result = reclassify(db_path, phone, {"splits": []})

        assert result.removed == 1
        assert row(db_path, phone)["splits_json"] == "[]"
        assert ref(phone) not in imported_entries(db_path, "studio")

    def test_fixed_amounts_over_the_amount_are_refused_and_nothing_is_written(
        self, db_path, phone,
    ):
        from istota.money.core.splits import SplitUnfit

        before = (ledger_bytes(db_path), row(db_path, phone), bookings(db_path, phone))
        too_much = [
            {"percent": "10", "skip_ledgers": ["studio"]},
            {"amount": "90.00", "tags": ["business"]},
            {"rest": True},
        ]
        for call in (reclassify, preview_reclassify):
            with pytest.raises(SplitUnfit) as exc:
                call(db_path, phone, {"splits": too_much, "payee": "Phone"})
            assert exc.value.field == "splits[1].amount"
            assert "90" not in str(exc.value)
        assert (ledger_bytes(db_path), row(db_path, phone), bookings(db_path, phone)) == before

    def test_a_write_keeping_a_stored_split_that_does_not_fit_is_refused(self, db_path, phone):
        from istota.money.core.splits import SplitUnfit

        # As a rule's fixed part on a smaller charge leaves it.
        set_split(db_path, phone, [{"amount": "90.00", "tags": ["business"]}, {"rest": True}])
        sync(db_path, phone)
        assert "split_unfit" in flags(db_path, phone)

        with pytest.raises(SplitUnfit):
            reclassify(db_path, phone, {"payee": "Phone"})
        assert row(db_path, phone)["payee"] != "Phone"

        result = reclassify(db_path, phone, {"payee": "Phone", "splits": BUSINESS_HALF})

        assert result.appended == 1
        assert "split_unfit" not in flags(db_path, phone)

    def test_a_part_is_checked_with_its_path(self, db_path, phone):
        categories = booking_config(db_path)["categories"]
        cases = [
            ([{"percent": "50"}, {"percent": "abc", "tags": ["x"]}, {"rest": True}],
             "splits[1].percent"),
            ([{"percent": "50", "category_id": 99999}, {"rest": True}], "splits[0].category_id"),
            ([{"percent": "50", "tags": ["business"]}], "splits"),
            ({"percent": "50"}, "splits"),
        ]
        for splits, field in cases:
            with pytest.raises(ValueError) as exc:
                intake.validate_changes({"splits": splits}, categories=categories)
            assert exc.value.field == field
        with pytest.raises(ValueError) as exc:
            intake.validate_changes(
                {"splits": [{"percent": "50", "tags": ["nope"]}, {"rest": True}]},
                categories=categories, known_tags={"business"},
            )
        assert exc.value.field == "splits[0].tags[0]"
        assert intake.validate_changes({"splits": []}, categories=categories) == {"splits": []}


# -----------------------------------------------------------------------------
# Splits from rules: every writer of a row's classification writes the split
# the rules give, and only a firm rule gives one.
# -----------------------------------------------------------------------------


def phone_rule(db_path, category, *, source=SOURCE, value="PHONE CO", **fields):
    return config_store.create_transaction_rule(
        db_path, source=source,
        conditions=[{"field": "description", "op": "contains", "value": value}],
        actions=[{"type": "category", "category_id": category["id"]}],
        **fields,
    )


def split_rule(db_path, parts=BUSINESS_HALF, *, source=SOURCE, value="EXAMPLE PHONE", **fields):
    return config_store.create_transaction_rule(
        db_path, source=source,
        conditions=[{"field": "description", "op": "contains", "value": value}],
        actions=[{"type": "split", "parts": parts}],
        **fields,
    )


class TestSplitRules:
    @pytest.fixture
    def routed(self, db_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        category = phone_category(db_path)
        phone_rule(db_path, category)
        return category

    def apply(self, db_path, rule_id, *, dry_run, token=None):
        config = setup(db_path)
        with get_db(db_path) as conn:
            return intake.apply_rule(conn, rule_id, dry_run=dry_run, token=token, **config)

    def test_an_import_books_the_rules_split(self, db_path, tmp_path, routed):
        split_rule(db_path)

        import_rows(db_path, tmp_path, [phone_bill()])

        (stored_row,) = stored(db_path)
        assert json.loads(stored_row["splits_json"]) == BUSINESS_HALF
        assert "split" in json.loads(stored_row["firm_slots_json"])
        assert stored_row["class_method"] == "rule"
        studio = one_entry(db_path, "studio", stored_row["id"])
        assert studio.meta["full-amount"] == "80.00 USD"
        assert postings_of(studio) == [
            (PHONE_STUDIO, Decimal("40.00")), (BUSINESS_CONTRA, Decimal("-40.00")),
        ]
        household = one_entry(db_path, "household", stored_row["id"])
        assert postings_of(household)[0] == (PHONE_HOUSEHOLD, Decimal("80.00"))
        check_clean(db_path, *LEDGERS)

    def test_a_hints_split_is_not_written(self, db_path, tmp_path, routed):
        rule = split_rule(db_path)
        with get_db(db_path) as conn:
            # As `_mark_source_category_hints` or a hand edit leaves a rule.
            conn.execute("UPDATE transaction_rules_v2 SET hint = 1 WHERE id = ?", (rule["id"],))

        import_rows(db_path, tmp_path, [phone_bill()])

        (stored_row,) = stored(db_path)
        assert stored_row["splits_json"] == "[]"
        assert ref(stored_row["id"]) not in imported_entries(db_path, "studio")

    def test_a_rules_split_that_does_not_fit_waits_until_the_user_fixes_it(
        self, db_path, tmp_path, routed,
    ):
        split_rule(db_path, [{"amount": "90.00", "tags": ["business"]}, {"rest": True}])

        import_rows(db_path, tmp_path, [phone_bill()])

        (stored_row,) = stored(db_path)
        txn_id = stored_row["id"]
        assert "split_unfit" in flags(db_path, txn_id)
        assert bookings(db_path, txn_id) == {}
        assert ledger_path(db_path, "studio").read_text().count("import-ref") == 0

        result = reclassify(db_path, txn_id, {"splits": BUSINESS_HALF})

        assert result.appended == 2
        assert "split_unfit" not in flags(db_path, txn_id)
        assert postings_of(one_entry(db_path, "studio", txn_id))[0] == (
            PHONE_STUDIO, Decimal("40.00"),
        )

    def test_a_model_pass_leaves_a_row_whose_parts_all_name_a_category(self, db_path, tmp_path):
        two_routes(db_path)
        map_account(db_path, EVERYDAY)
        groceries = home_category(db_path, "Groceries", "Expenses:Home:Groceries")
        supplies = home_category(db_path, "Supplies", "Expenses:Home:Supplies")
        split_rule(db_path, [
            {"amount": "30.00", "category_id": groceries["id"]},
            {"rest": True, "category_id": supplies["id"]},
        ])

        batch = stage(db_path, export(tmp_path, [phone_bill(), mystery()]))
        result = commit(db_path, batch.batch_id, model_pass=True)

        assert result.model_pending == 1
        split_row, mystery_row = stored(db_path)
        assert split_row["model_state"] == ""
        assert "uncategorized" not in json.loads(split_row["review_flags_json"])
        assert mystery_row["model_state"] == "pending"
        household = one_entry(db_path, "household", split_row["id"])
        assert postings_of(household)[:2] == [
            ("Expenses:Home:Groceries", Decimal("30.00")),
            ("Expenses:Home:Supplies", Decimal("50.00")),
        ]
        check_clean(db_path, *LEDGERS)

    def test_apply_rule_previews_the_split_and_writes_it(self, db_path, tmp_path, routed):
        import_rows(db_path, tmp_path, [phone_bill(), phone_bill(date="Dec-08-2026")])
        first, second = (r["id"] for r in stored(db_path))
        reclassify(db_path, second, {"payee": "Mine"})
        household_before = ledger_path(db_path, "household").read_bytes()
        rule = split_rule(db_path)

        preview_result = self.apply(db_path, rule["id"], dry_run=True)

        assert (preview_result.in_scope, preview_result.changed) == (2, 1)
        (change,) = preview_result.changes
        assert change["id"] == first
        assert change["kinds"] == ["split_changed"]
        # The household entry books both parts on one account: the same entry, no move.
        assert change["bookings"] == [{
            "ledger": "studio",
            "before": None,
            "after": {
                "posting": PHONE_STUDIO, "contra": BUSINESS_CONTRA,
                "postings": [{"account": PHONE_STUDIO, "amount": "40.00"}], "amount": "40.00",
            },
        }]
        assert preview_result.summary["split_changed"] == 1
        assert preview_result.summary["booking_moved"] == {"studio": 1}
        assert preview_result.summary["user_rows_left"] == 1

        result = self.apply(db_path, rule["id"], dry_run=False, token=preview_result.token)

        assert (result.booking.appended, result.booking.unchanged) == (1, 1)
        applied = row(db_path, first)
        assert json.loads(applied["splits_json"]) == BUSINESS_HALF
        assert "split" in json.loads(applied["firm_slots_json"])
        assert row(db_path, second)["splits_json"] == "[]"
        assert ledger_path(db_path, "household").read_bytes() == household_before
        assert postings_of(one_entry(db_path, "studio", first))[0] == (
            PHONE_STUDIO, Decimal("40.00"),
        )
        check_clean(db_path, *LEDGERS)

    def test_apply_rule_previews_an_unfit_split_as_waiting(self, db_path, tmp_path, routed):
        import_rows(db_path, tmp_path, [phone_bill()])
        (txn_id,) = (r["id"] for r in stored(db_path))
        household_before = ledger_path(db_path, "household").read_bytes()
        rule = split_rule(db_path, [{"amount": "100.00", "tags": ["business"]}, {"rest": True}])

        preview_result = self.apply(db_path, rule["id"], dry_run=True)

        (change,) = preview_result.changes
        assert change["kinds"] == ["split_changed", "split_unfit"]
        # The pass leaves an unfit row's entries where they are, so nothing moves.
        assert change["bookings"] == []
        assert preview_result.summary["split_unfit"] == 1
        assert preview_result.summary["booking_moved"] == {}

        self.apply(db_path, rule["id"], dry_run=False, token=preview_result.token)

        assert "split_unfit" in flags(db_path, txn_id)
        assert ledger_path(db_path, "household").read_bytes() == household_before

    def test_a_skipped_row_is_never_held_for_its_split(self, db_path, tmp_path, routed):
        import_rows(db_path, tmp_path, [phone_bill()])
        (txn_id,) = (r["id"] for r in stored(db_path))
        reclassify(db_path, txn_id, {"skip": True})
        # A split larger than the row, as a later source change leaves a user's row.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE money_transactions SET splits_json = ? WHERE id = ?",
                (json.dumps([{"amount": "100.00", "tags": ["business"]}, {"rest": True}]), txn_id),
            )

        result = reclassify(db_path, txn_id, {"payee": "Mine"})

        assert result.waiting_split == 0
        assert "split_unfit" not in flags(db_path, txn_id)

    def test_the_apply_token_covers_the_split(self, db_path, tmp_path, routed):
        import_rows(db_path, tmp_path, [phone_bill()])
        rule = split_rule(db_path)
        token = self.apply(db_path, rule["id"], dry_run=True).token
        # An earlier rule now takes the split slot, so the target would write nothing.
        split_rule(
            db_path, [{"percent": "25", "tags": ["business"]}, {"rest": True}],
            value="PHONE", priority=10,
        )

        with pytest.raises(intake.ApplyPreviewStale):
            self.apply(db_path, rule["id"], dry_run=False, token=token)
        assert stored(db_path)[0]["splits_json"] == "[]"

    def test_reset_to_rules_writes_the_rules_split_or_clears_the_users(
        self, db_path, tmp_path, routed,
    ):
        import_rows(db_path, tmp_path, [phone_bill()])
        txn_id = stored(db_path)[0]["id"]
        quarter = [{"percent": "25", "tags": ["business"]}, {"rest": True}]
        reclassify(db_path, txn_id, {"splits": quarter})

        def reset():
            config = setup(db_path)
            with get_db(db_path) as conn:
                return intake.reset_to_rules(conn, txn_id, **config)

        reset()
        assert row(db_path, txn_id)["splits_json"] == "[]"
        assert ref(txn_id) not in imported_entries(db_path, "studio")

        reclassify(db_path, txn_id, {"splits": quarter})
        split_rule(db_path)
        reset()
        assert json.loads(row(db_path, txn_id)["splits_json"]) == BUSINESS_HALF
        assert row(db_path, txn_id)["class_method"] == "rule"
        assert postings_of(one_entry(db_path, "studio", txn_id))[0] == (
            PHONE_STUDIO, Decimal("40.00"),
        )
        check_clean(db_path, *LEDGERS)

    def test_a_source_amount_under_the_rules_fixed_part_waits(self, db_path):
        two_routes(db_path)
        map_monarch(db_path)
        category = phone_category(db_path)
        phone_rule(db_path, category, source=MONARCH, value="Example Phone")
        split_rule(
            db_path, [{"amount": "40.00", "tags": ["business"]}, {"rest": True}],
            source=MONARCH, value="Example Phone Co",
        )
        payload = {"merchant": "Example Phone Co", "statement": "EXAMPLE PHONE CO",
                   "category": "Phone", "date": "2026-12-06"}
        ingest(db_path, monarch_rows(monarch_payload("m-9", amount=-80.0, **payload)))
        (stored_row,) = stored(db_path)
        txn_id = stored_row["id"]
        studio_before = monarch_entry(db_path, "studio", txn_id)
        assert postings_of(studio_before)[0][1] == Decimal("40.00")

        result = apply_changes(db_path, monarch_rows(monarch_payload("m-9", amount=-30.0, **payload)))

        assert result.reclassified == 1
        assert result.booking.waiting_split == 1
        assert "split_unfit" in flags(db_path, txn_id)
        assert json.loads(row(db_path, txn_id)["splits_json"])[0] == {
            "amount": "40.00", "tags": ["business"],
        }
        assert entry_text(monarch_entry(db_path, "studio", txn_id)) == entry_text(studio_before)

    def test_rebooking_an_unmapped_row_writes_the_rules_split(self, db_path):
        two_routes(db_path)
        category = phone_category(db_path)
        phone_rule(db_path, category, source=MONARCH, value="Example Phone")
        payload = {"merchant": "Example Phone Co", "statement": "EXAMPLE PHONE CO",
                   "category": "Phone", "date": "2026-12-06"}
        ingest(db_path, monarch_rows(monarch_payload("m-9", amount=-80.0, **payload)))
        txn_id = stored(db_path)[0]["id"]
        assert "unmapped_account" in flags(db_path, txn_id)
        split_rule(db_path, source=MONARCH, value="Example Phone Co")
        map_monarch(db_path)

        with get_db(db_path) as conn:
            intake.rebook_unmapped(conn, rules=all_rules(db_path), **booking_config(db_path))

        assert json.loads(row(db_path, txn_id)["splits_json"]) == BUSINESS_HALF
        assert postings_of(monarch_entry(db_path, "studio", txn_id))[0] == (
            PHONE_STUDIO, Decimal("40.00"),
        )


# -----------------------------------------------------------------------------
# Currency: a row books in its own currency, and an `open` that excludes it
# holds the row rather than breaking the ledger.
# -----------------------------------------------------------------------------


def in_currency(rows, currency):
    from dataclasses import replace

    return [replace(r, currency=currency) for r in rows]


def constrain_household(db_path, currencies):
    """Open the household contra for `currencies` only, as a user's ledger may."""
    ledger_files(db_path)
    path = ledger_path(db_path, "household")
    text = path.read_text()
    kept = "".join(
        line for line in text.splitlines(keepends=True)
        if not line.startswith(f"2000-01-01 open {HOUSEHOLD_CONTRA}")
    )
    path.write_text(kept + f"2000-01-01 open {HOUSEHOLD_CONTRA} {currencies}\n")


def check_household_commodities(db_path, *declared, plugin="check_commodity", config=None):
    """Load `plugin` in the household ledger, declaring the `declared` commodities only."""
    ledger_files(db_path)
    path = ledger_path(db_path, "household")
    kept = "".join(
        line for line in path.read_text().splitlines(keepends=True)
        if not line.startswith(("plugin ", "2000-01-01 commodity "))
    )
    line = f'plugin "beancount.plugins.{plugin}"' + (f' "{config}"' if config else "")
    commodities = "".join(f"2000-01-01 commodity {code}\n" for code in declared)
    path.write_text(kept + line + "\n" + commodities)


class TestCurrency:
    def test_a_pln_row_is_stored_and_books_in_pln_on_both_legs(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1", amount=-100.0)), "PLN"))

        assert result.booking.appended == 1
        (stored_row,) = stored(db_path)
        assert stored_row["currency"] == "PLN"
        entry = monarch_entry(db_path, "household", stored_row["id"])
        assert {(p.account, str(p.units)) for p in entry.postings if p.account == HOUSEHOLD_CONTRA} == {
            (HOUSEHOLD_CONTRA, "-100.00 PLN"),
        }
        assert {p.units.currency for p in entry.postings} == {"PLN"}
        check_clean(db_path, "household")

    def test_the_matcher_input_carries_the_row_currency(self, db_path):
        map_monarch(db_path)
        result = ingest(db_path, in_currency(monarch_rows(
            monarch_payload("m-1", amount=250.0, merchant="Example Client", category="Paychecks"),
        ), "PLN"))
        (appended,) = result.booking.appended_entries
        assert (appended["amount"], appended["currency"]) == (250.0, "PLN")

    def test_a_usd_row_stores_usd(self, db_path):
        map_monarch(db_path)
        ingest(db_path, monarch_rows(monarch_payload("m-1")))
        assert stored(db_path)[0]["currency"] == "USD"

    def test_the_same_row_in_two_currencies_imports_twice(self, db_path):
        map_monarch(db_path)
        (usd,) = monarch_rows(monarch_payload("m-1"))
        (pln,) = in_currency(monarch_rows(monarch_payload("m-2")), "PLN")

        result = ingest(db_path, [usd, pln])

        assert result.inserted == 2
        first, second = stored(db_path)
        assert first["fingerprint"] != second["fingerprint"]
        assert (first["occurrence"], second["occurrence"]) == (1, 1)
        assert [first["currency"], second["currency"]] == ["USD", "PLN"]

    def test_an_open_that_excludes_the_currency_holds_the_row(self, db_path):
        map_monarch(db_path)
        constrain_household(db_path, "USD")
        before = ledger_bytes(db_path)

        result = ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))

        txn_id = stored(db_path)[0]["id"]
        assert result.booking.appended == 0
        assert result.booking.held == 1
        booking = bookings(db_path, txn_id)["household"]
        assert (booking["state"], booking["reason"]) == ("held", "currency_not_allowed")
        assert "held" in flags(db_path, txn_id)
        assert detail(db_path, txn_id)["currency_not_allowed"] == {
            "household": {"account": HOUSEHOLD_CONTRA, "currency": "PLN", "allowed": ["USD"]},
        }
        assert ledger_bytes(db_path) == before
        check_clean(db_path, "household")
        # Review reads the account and what it allows from the row's view.
        assert imported_view(db_path, txn_id)["review_detail"]["currency_not_allowed"] == {
            "household": {"account": HOUSEHOLD_CONTRA, "currency": "PLN", "allowed": ["USD"]},
        }

    def test_a_currency_check_commodity_has_no_directive_for_holds_the_row(self, db_path):
        map_monarch(db_path)
        check_household_commodities(db_path, "USD")
        (usd,) = monarch_rows(monarch_payload("m-1"))
        (pln,) = in_currency(monarch_rows(monarch_payload("m-2", amount=-20.0)), "PLN")

        result = ingest(db_path, [usd, pln])

        usd_id, pln_id = (r["id"] for r in stored(db_path))
        assert result.booking.failed == {}
        assert (result.booking.appended, result.booking.held) == (1, 1)
        assert bookings(db_path, usd_id)["household"]["state"] == "booked"
        booking = bookings(db_path, pln_id)["household"]
        assert (booking["state"], booking["reason"]) == ("held", "currency_not_allowed")
        assert "held" in flags(db_path, pln_id)
        refusal = {"household": {"directive": "commodity", "currency": "PLN"}}
        assert detail(db_path, pln_id)["currency_not_allowed"] == refusal
        assert imported_view(db_path, pln_id)["review_detail"]["currency_not_allowed"] == refusal
        assert "currency_not_allowed" not in detail(db_path, usd_id)
        check_clean(db_path, "household")

    def test_declaring_the_commodity_books_it_on_the_next_sync(self, db_path):
        map_monarch(db_path)
        check_household_commodities(db_path, "USD")
        ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))
        txn_id = stored(db_path)[0]["id"]
        assert bookings(db_path, txn_id)["household"]["reason"] == "currency_not_allowed"

        check_household_commodities(db_path, "USD", "PLN")
        result = sync(db_path, txn_id)

        assert result.appended == 1
        assert bookings(db_path, txn_id)["household"]["state"] == "booked"
        assert "held" not in flags(db_path, txn_id)
        assert "currency_not_allowed" not in detail(db_path, txn_id)
        check_clean(db_path, "household")

    def test_pedantic_checks_commodities_too(self, db_path):
        map_monarch(db_path)
        check_household_commodities(db_path, "USD", plugin="pedantic")

        ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))

        booking = bookings(db_path, stored(db_path)[0]["id"])["household"]
        assert (booking["state"], booking["reason"]) == ("held", "currency_not_allowed")
        check_clean(db_path, "household")

    def test_a_currency_the_plugin_ignores_on_every_account_books(self, db_path):
        map_monarch(db_path)
        check_household_commodities(db_path, "USD", config="{'.*': 'PLN'}")

        result = ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))

        assert result.booking.appended == 1
        check_clean(db_path, "household")

    def test_a_currency_the_plugin_ignores_on_one_account_only_is_held(self, db_path):
        map_monarch(db_path)
        check_household_commodities(db_path, "USD", config="{'Liabilities:.*': 'PLN'}")

        result = ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))

        assert (result.booking.appended, result.booking.held) == (0, 1)
        check_clean(db_path, "household")

    def test_book_into_does_not_release_it(self, db_path):
        map_monarch(db_path)
        constrain_household(db_path, "USD")
        ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))
        txn_id = stored(db_path)[0]["id"]

        release(db_path, intake.book_into, [txn_id], ledger="household")

        assert bookings(db_path, txn_id)["household"]["reason"] == "currency_not_allowed"
        assert imported_entries(db_path, "household") == {}

        # What Review tells the user: widen the open, then Accept (a Book
        # into for this hold) books it.
        constrain_household(db_path, "USD,PLN")
        release(db_path, intake.book_into, [txn_id], ledger="household")
        assert bookings(db_path, txn_id)["household"]["state"] == "booked"
        check_clean(db_path, "household")

    def test_widening_the_open_books_it_on_the_next_pass(self, db_path):
        map_monarch(db_path)
        constrain_household(db_path, "USD")
        ingest(db_path, in_currency(monarch_rows(monarch_payload("m-1")), "PLN"))
        txn_id = stored(db_path)[0]["id"]

        constrain_household(db_path, "USD,PLN")
        result = sync(db_path, txn_id)

        assert result.appended == 1
        assert bookings(db_path, txn_id)["household"]["state"] == "booked"
        assert "held" not in flags(db_path, txn_id)
        assert "currency_not_allowed" not in detail(db_path, txn_id)
        assert {p.units.currency for p in monarch_entry(db_path, "household", txn_id).postings} == {"PLN"}
        check_clean(db_path, "household")

    def test_a_usd_row_into_a_usd_open_books_as_before(self, db_path):
        map_monarch(db_path)
        constrain_household(db_path, "USD")
        result = ingest(db_path, monarch_rows(monarch_payload("m-1")))
        assert result.booking.appended == 1
        assert "currency_not_allowed" not in detail(db_path, stored(db_path)[0]["id"])

    def test_another_ledger_the_row_routes_to_is_unaffected(self, db_path):
        two_routes(db_path)
        map_monarch(db_path)
        studio_tag_rule(db_path)
        constrain_household(db_path, "USD")

        ingest(db_path, in_currency(monarch_rows(studio_payload("m-1", "2026-12-02")), "PLN"))

        txn_id = stored(db_path)[0]["id"]
        states = {name: (b["state"], b["reason"]) for name, b in bookings(db_path, txn_id).items()}
        assert states["household"] == ("held", "currency_not_allowed")
        assert states["studio"] == ("booked", "")
        assert set(detail(db_path, txn_id)["currency_not_allowed"]) == {"household"}

    def test_the_import_preview_says_where_it_would_be_held(self, db_path, tmp_path):
        map_account(db_path, EVERYDAY)
        constrain_household(db_path, "EUR")
        batch = stage(db_path, export(tmp_path, [coffee()]))

        (preview_row,) = preview(db_path, batch.batch_id).rows

        assert preview_row["ledgers"] == [{
            "ledger": "household", "held": True, "state": "held",
            "reason": "currency_not_allowed",
        }]
