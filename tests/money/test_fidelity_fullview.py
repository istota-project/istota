"""The Fidelity Full View "Spending" transactions export.

Every file here is built by `fullview_export`, synthetic and in the export's
shape: title row, header, rows, glossary footer.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from istota.money.core.importers import IMPORT_SOURCES, detect_source
from istota.money.core.importers.fidelity_fullview import (
    SOURCE_NAME,
    FullViewParseError,
    detect_fidelity_fullview_csv,
    parse_fidelity_fullview_csv,
)
from istota.money.core.importers.fidelity_positions import detect_fidelity_positions_csv
from istota.money.core.importers.fina_history import detect_fina_history_csv
from istota.money.core.importers.monarch_csv import detect_monarch_csv

from .fullview_export import HEADER, Row, fullview_csv, sample_rows, write_fullview_csv

FIXTURES = Path(__file__).parent / "fixtures"
POSITIONS_FIXTURES = [
    FIXTURES / "fidelity_positions_2025.csv",
    FIXTURES / "fidelity_positions_2026.csv",
]


@pytest.fixture
def export(tmp_path):
    return write_fullview_csv(tmp_path / "Transactions_Dec-12-2026.csv", sample_rows())


def _one(tmp_path, **row_fields):
    path = write_fullview_csv(tmp_path / "one.csv", [Row(**row_fields)])
    return parse_fidelity_fullview_csv(path)


class TestDetect:
    def test_accepts_the_export(self, export):
        assert detect_fidelity_fullview_csv(export) is True

    def test_accepts_a_header_with_no_title_row(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), title=None)
        assert detect_fidelity_fullview_csv(path) is True

    def test_modifications_column_is_optional(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), header=HEADER[:-1])
        assert detect_fidelity_fullview_csv(path) is True

    def test_accepts_a_byte_order_mark_on_the_header(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), title=None, bom=True)
        assert detect_fidelity_fullview_csv(path) is True

    def test_rejects_a_header_past_the_fifth_line(self, tmp_path):
        text = "\r\n".join(['"Spending Transactions"'] * 5) + "\r\n"
        text += fullview_csv(sample_rows(), title=None)
        path = tmp_path / "t.csv"
        path.write_text(text)
        assert detect_fidelity_fullview_csv(path) is False

    def test_rejects_a_header_missing_a_required_column(self, tmp_path):
        header = tuple(name for name in HEADER if name != "Subcategory")
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), header=header)
        assert detect_fidelity_fullview_csv(path) is False

    @pytest.mark.parametrize("fixture", POSITIONS_FIXTURES, ids=lambda p: p.name)
    def test_rejects_the_positions_export(self, fixture):
        assert detect_fidelity_fullview_csv(fixture) is False

    def test_positions_detector_rejects_this_export(self, export):
        assert detect_fidelity_positions_csv(export) is False

    def test_rejects_fina_history(self):
        assert detect_fidelity_fullview_csv(FIXTURES / "fina_history_small.csv") is False

    def test_neither_this_nor_monarch_matches_the_other(self, tmp_path, export):
        monarch = tmp_path / "monarch.csv"
        monarch.write_text(
            "Date,Merchant,Category,Account,Original Statement,Notes,Amount,Tags,Owner\n"
            "2026-01-15,Cafe Uno,Restaurants & Bars,Checking,CAFE UNO,,-42.00,,Alice\n"
        )
        assert detect_fidelity_fullview_csv(monarch) is False
        assert detect_monarch_csv(export) is False
        assert detect_fina_history_csv(export) is False

    def test_rejects_a_missing_file(self, tmp_path):
        assert detect_fidelity_fullview_csv(tmp_path / "nope.csv") is False

    def test_rejects_bytes_that_are_not_text(self, tmp_path):
        path = tmp_path / "t.csv"
        path.write_bytes(b"\xff\xfe\x00\x81" * 64)
        assert detect_fidelity_fullview_csv(path) is False


class TestRegistration:
    def test_registered_as_a_transactions_csv_source(self):
        source = IMPORT_SOURCES[SOURCE_NAME]
        assert SOURCE_NAME == "fidelity-fullview-csv"
        assert source.kind == "transactions"
        assert source.source_type == "csv"
        assert source.detect is detect_fidelity_fullview_csv

    def test_detect_source_names_it(self, export):
        assert detect_source(export) == "fidelity-fullview-csv"

    def test_detect_source_still_routes_the_positions_exports(self):
        for fixture in POSITIONS_FIXTURES:
            assert detect_source(fixture) == "fidelity-positions-csv"

    def test_a_positions_import_of_it_points_at_import_file(self, export):
        from istota.money.core.importers import parse_positions_file
        from istota.money.core.importers.positions_base import PositionParseError

        with pytest.raises(PositionParseError, match="use `import-file`"):
            parse_positions_file(export)


class TestParse:
    def test_maps_every_column(self, export):
        result = parse_fidelity_fullview_csv(export)

        assert result.errors == []
        assert result.title == "Spending Transactions"
        assert len(result.rows) == 6
        first = result.rows[0]
        assert first.date == date(2026, 12, 10)
        assert first.amount == Decimal("-12.34")
        assert first.description == "Corner Bakery Example"
        assert first.payee == "Corner Bakery Example"
        assert first.category == "Food & Dining"
        assert first.subcategory == "Groceries"
        assert first.txn_type == "expense"
        assert first.account_name == "Everyday Card (Example Bank)"
        assert first.raw == {"modifications": ""}
        assert first.source_id == ""
        assert result.rows[-1].txn_type == "income"

    def test_keeps_identical_rows(self, export):
        rows = parse_fidelity_fullview_csv(export).rows
        coffees = [r for r in rows if r.description == "Riverside Coffee"]
        assert len(coffees) == 2

    def test_stops_at_the_footer(self, tmp_path):
        # A full-width row after the glossary is not a transaction.
        footer = ("DATA GLOSSARY:", "Expense: money out.")
        text = fullview_csv(sample_rows(), footer=footer)
        text += fullview_csv([Row(description="After The Footer")], title=None, footer=())
        path = tmp_path / "t.csv"
        path.write_text(text)

        result = parse_fidelity_fullview_csv(path)

        assert len(result.rows) == 6
        assert all(r.description != "After The Footer" for r in result.rows)
        assert all(r.description != "DATA GLOSSARY:" for r in result.rows)
        assert result.errors == []

    def test_collapses_whitespace_in_the_description(self, tmp_path):
        result = _one(tmp_path, description="  Corner   Bakery\tExample  ")
        assert result.rows[0].description == "Corner Bakery Example"
        assert result.rows[0].payee == "Corner Bakery Example"

    def test_keeps_the_account_verbatim(self, tmp_path):
        result = _one(tmp_path, account="Studio Card  (Other Bank)")
        assert result.rows[0].account_name == "Studio Card  (Other Bank)"

    def test_counts_rows_fidelity_renamed(self, export):
        result = parse_fidelity_fullview_csv(export)
        assert result.renamed_by_fidelity == 2
        assert result.rows[1].raw == {"modifications": "Rule"}

    def test_without_a_modifications_column(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), header=HEADER[:-1])
        result = parse_fidelity_fullview_csv(path)
        assert len(result.rows) == 6
        assert result.renamed_by_fidelity == 0
        assert all(r.raw == {"modifications": ""} for r in result.rows)

    def test_columns_are_found_by_name(self, tmp_path):
        header = ("Amount", "Account", "Type", "Subcategory", "Category", "Date",
                  "Description", "Modifications")
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows()[:1], header=header)
        (row,) = parse_fidelity_fullview_csv(path).rows
        assert row.description == "Corner Bakery Example"
        assert row.amount == Decimal("-12.34")
        assert row.date == date(2026, 12, 10)

    def test_byte_order_mark_does_not_hide_the_first_column(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), title=None, bom=True)
        result = parse_fidelity_fullview_csv(path)
        assert result.title == ""
        assert result.rows[0].description == "Corner Bakery Example"

    def test_byte_order_mark_before_the_title(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), bom=True)
        result = parse_fidelity_fullview_csv(path)
        assert result.title == "Spending Transactions"
        assert len(result.rows) == 6

    def test_lf_line_endings(self, tmp_path):
        path = write_fullview_csv(tmp_path / "t.csv", sample_rows(), line_terminator="\n")
        assert len(parse_fidelity_fullview_csv(path).rows) == 6

    def test_not_an_export_raises(self, tmp_path):
        path = tmp_path / "t.csv"
        path.write_text("a,b,c\n1,2,3\n")
        with pytest.raises(FullViewParseError, match="header"):
            parse_fidelity_fullview_csv(path)

    def test_unreadable_file_raises(self, tmp_path):
        with pytest.raises(FullViewParseError):
            parse_fidelity_fullview_csv(tmp_path / "nope.csv")


class TestDates:
    @pytest.mark.parametrize("text, expected", [
        ("Dec-10-2026", date(2026, 12, 10)),
        ("Jan-02-2026", date(2026, 1, 2)),
        ("sep-30-2026", date(2026, 9, 30)),
        ("12/10/2026", date(2026, 12, 10)),
        ("1/2/2026", date(2026, 1, 2)),
    ])
    def test_both_formats(self, tmp_path, text, expected):
        assert _one(tmp_path, date=text).rows[0].date == expected

    def test_month_names_do_not_follow_the_locale(self, tmp_path):
        import locale

        original = locale.setlocale(locale.LC_TIME)
        try:
            locale.setlocale(locale.LC_TIME, "de_DE.UTF-8")
        except locale.Error:
            pytest.skip("no German locale here")
        try:
            assert _one(tmp_path, date="Dec-10-2026").rows[0].date == date(2026, 12, 10)
        finally:
            locale.setlocale(locale.LC_TIME, original)


class TestAmounts:
    @pytest.mark.parametrize("text, expected", [
        ("-12.34", "-12.34"),
        ("12.34", "12.34"),
        ("+5", "5.00"),
        ("+5.10", "5.10"),
        ("$1,234.56", "1234.56"),
        ("-$7.50", "-7.50"),
        ("$-7.50", "-7.50"),
        ("(12.34)", "-12.34"),
        ("($3.00)", "-3.00"),
        (" -0.99 ", "-0.99"),
        ("2,450", "2450.00"),
    ])
    def test_formats(self, tmp_path, text, expected):
        amount = _one(tmp_path, amount=text).rows[0].amount
        assert isinstance(amount, Decimal)
        assert amount == Decimal(expected)
        assert str(amount) == expected


class TestParseErrors:
    BAD_VALUES = {
        "date": ["2026-12-10x", "Dex-10-2026", "Feb-30-2026", ""],
        "amount": ["abc", "", "12.345", "NaN", "Infinity", "(-1.00)", "1.2.3"],
    }

    @pytest.mark.parametrize("column, value", [
        (column, value) for column, values in BAD_VALUES.items() for value in values
    ])
    def test_a_bad_cell_is_reported_not_dropped(self, tmp_path, column, value):
        rows = [Row(description="Fine Row One"), Row(**{column: value}),
                Row(description="Fine Row Two")]
        path = write_fullview_csv(tmp_path / "t.csv", rows)

        result = parse_fidelity_fullview_csv(path)

        assert [r.description for r in result.rows] == ["Fine Row One", "Fine Row Two"]
        (error,) = result.errors
        # Title is line 1, the header line 2, so the second row is line 4.
        assert error.line == 4
        assert error.column == column.capitalize()

    def test_errors_carry_no_cell_values(self, tmp_path):
        rows = [Row(description="Secret Merchant Name", account="Hidden Account (Bank)",
                    amount="99x.17", date="Dec-10-2026"),
                Row(description="Other Secret Merchant", amount="-31.29",
                    date="Smarch-77-2026")]
        path = write_fullview_csv(tmp_path / "t.csv", rows)

        result = parse_fidelity_fullview_csv(path)

        assert result.rows == []
        assert len(result.errors) == 2
        rendered = repr(result.errors) + "".join(str(vars(e)) for e in result.errors)
        for value in ("Secret", "Hidden", "99x", "31.29", "Smarch", "77"):
            assert value not in rendered

    def test_a_row_with_extra_cells_is_reported(self, tmp_path):
        text = fullview_csv([], footer=())
        text += '"Extra Cells Shop","Dec-10-2026","A","B","EXPENSE","Acct","-1.00","","surplus"\r\n'
        path = tmp_path / "t.csv"
        path.write_text(text)

        result = parse_fidelity_fullview_csv(path)

        assert result.rows == []
        (error,) = result.errors
        assert error.line == 3
        assert "surplus" not in repr(error)

    def test_a_trailing_empty_cell_is_tolerated(self, tmp_path):
        text = fullview_csv([], footer=())
        text += '"Trailing Comma Shop","Dec-10-2026","A","B","EXPENSE","Acct","-1.00","",\r\n'
        path = tmp_path / "t.csv"
        path.write_text(text)

        result = parse_fidelity_fullview_csv(path)

        assert result.errors == []
        assert [r.description for r in result.rows] == ["Trailing Comma Shop"]

    AFTER = '"After Shop","Dec-11-2026","A","B","EXPENSE","Acct","-2.00",""\r\n'

    def test_a_row_missing_its_trailing_modifications_cell_is_kept(self, tmp_path):
        text = fullview_csv([Row(description="Before Shop")], footer=())
        text += '"No Modifications Cell","Dec-10-2026","A","B","EXPENSE","Acct","-1.00"\r\n'
        text += self.AFTER
        path = tmp_path / "t.csv"
        path.write_text(text)

        result = parse_fidelity_fullview_csv(path)

        assert result.errors == []
        assert [r.description for r in result.rows] == [
            "Before Shop", "No Modifications Cell", "After Shop",
        ]
        assert result.rows[1].raw == {"modifications": ""}

    def test_a_row_missing_a_required_cell_is_reported_and_the_rest_read(self, tmp_path):
        text = fullview_csv([Row(description="Before Shop")], footer=())
        text += '"Short Row Shop","Dec-10-2026","A","B","EXPENSE"\r\n'
        text += self.AFTER
        path = tmp_path / "t.csv"
        path.write_text(text)

        result = parse_fidelity_fullview_csv(path)

        assert [r.description for r in result.rows] == ["Before Shop", "After Shop"]
        (error,) = result.errors
        assert (error.line, error.column) == (4, "Account")
        assert "Short Row" not in repr(error)


# Every (Category, Subcategory) pair a real Spending export was seen to carry,
# typed as the export spells it. Names only: Fidelity's taxonomy, no merchants.
EXPORTED_PAIRS = [
    ("Food", "Restaurants, convenience & coffee"),
    ("Food", "Groceries"),
    ("Food", "Alcoholic beverages"),
    ("Cash & ATM", "Online payment service"),
    ("Cash & ATM", "Checks & ATM"),
    ("Shopping", "Shopping"),
    ("Shopping", "General merchandise"),
    ("Shopping", "Clothing & accessories"),
    ("Shopping", "Electronics & software"),
    ("Business & services", "Internet Services"),
    ("Business & services", "Professional (legal, accounting & services)"),
    ("Business & services", "Shipping & handling"),
    ("Business & services", "Research and Reference"),
    ("Business & services", "Software"),
    ("Business & services", "Business Promotion"),
    ("Business & services", "Guild Membership"),
    ("Entertainment", "Streaming & subscriptions"),
    ("Entertainment", "Movies, music, books & games"),
    ("Entertainment", "Concerts, sports, events & attractions"),
    ("Entertainment", "Photo development"),
    ("Auto & transport", "Auto & Transport"),
    ("Auto & transport", "Gas, fuel, & charging"),
    ("Auto & transport", "Parts & auto services"),
    ("Auto & transport", "Public transit"),
    ("Auto & transport", "Parking, garages & tolls"),
    ("Auto & transport", "Taxi & rideshare"),
    ("Auto & transport", "Rentals"),
    ("Personal care", "Dry cleaning & laundry"),
    ("Personal care", "Gym & sports equipment"),
    ("Personal care", "Products & supplements"),
    ("Personal care", "Services (hair, nails, beauty)"),
    ("Pets", "Food & supplies"),
    ("Pets", "Pets"),
    ("Pets", "Veterinary"),
    ("Medical", "Doctors & hospitals"),
    ("Medical", "Wellness & therapy"),
    ("Medical", "Pharmacy"),
    ("Medical", "Dental"),
    ("Medical", "Vision"),
    ("Insurance premium", "Vehicle insurance premiums"),
    ("Insurance premium", "Renters Insurance"),
    ("Travel & vacation", "Flights, trains, & buses"),
    ("Travel & vacation", "Lodging"),
    ("Travel & vacation", "Travel agencies"),
    ("Travel & vacation", "Travel & Vacation"),
    ("Bills & utilities", "Phone, internet, cable & security"),
    ("Bills & utilities", "Internet"),
    ("Bills & utilities", "Heating, electric & gas"),
    ("Bills & utilities", "Water, sewer & sanitation"),
    ("Bills & utilities", "Cell Phone"),
    ("Home", "Home improvement & maintenance"),
    ("Home", "Mortgage & Rent"),
    # The typographic apostrophe, U+2019, as exported.
    ("Family care", "Children’s clothing, supplies & toys"),
    ("Charity & gifts", "Charity"),
    ("Taxes", "Federal, Social Security & Medicare tax"),
]


class TestSeedSpelling:
    """The shipped seed carries every exported pair byte for byte, and a parsed
    export row reaches its seed rule."""

    def test_the_list_is_the_whole_export(self):
        assert len(EXPORTED_PAIRS) == len(set(EXPORTED_PAIRS)) == 55

    def test_every_exported_pair_is_in_the_seed_as_spelled(self):
        from istota.money import config_store as cs

        seeded = {(p["category"], p["subcategory"]) for p in cs.fidelity_category_pairs()}
        assert set(EXPORTED_PAIRS) <= seeded
        assert ("Family care", "Children's clothing, supplies & toys") not in seeded

    def test_a_parsed_export_row_reaches_its_seed_rule(self, tmp_path):
        from istota.money import config_store as cs
        from istota.money.core import rules as rule_engine

        rows = [
            Row(f"Example Shop {n}", "Dec-10-2026", category, subcategory)
            for n, (category, subcategory) in enumerate(EXPORTED_PAIRS)
        ]
        parsed = parse_fidelity_fullview_csv(write_fullview_csv(tmp_path / "t.csv", rows))
        assert parsed.errors == []
        assert [(r.category, r.subcategory) for r in parsed.rows] == EXPORTED_PAIRS

        db_path = tmp_path / "money.db"
        cs.init_db(db_path)
        compiled, dropped = rule_engine.compile_rules_v2_reporting(
            cs.load_rules_for_run(db_path, "", SOURCE_NAME),
        )
        assert dropped == []
        in_scope = rule_engine.rules_v2_in_scope(compiled, SOURCE_NAME)
        for txn in parsed.rows:
            cls = rule_engine.classify(txn, in_scope)
            assert cls.category_id is not None, (txn.category, txn.subcategory)
