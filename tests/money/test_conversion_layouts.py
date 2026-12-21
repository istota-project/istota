"""Layouts: reading a delimited statement export with no model in the loop.

Every file is built by `tests/money/statement_files.py`; banks, merchants,
accounts and figures are invented.
"""

from __future__ import annotations

import time

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from istota.money.core.conversion import layouts
from istota.money.core.conversion.layouts import LayoutError
from istota.money.core.conversion.result import ConversionError
from istota.money.core.importers import base, fidelity_fullview

from . import statement_files as sf

CELL_VALUES = ("Riverside", "Grocer", "4.50", "1,021.07", "1021.07", "2,450.00")


def text_file(text: str, delimiter: str = ",") -> layouts.TextFile:
    return layouts.TextFile(encoding="utf-8-sig", delimiter=delimiter, text=text)


def header_of(text: str, line: int, delimiter: str = ",") -> list[str]:
    return layouts.read_records(text, delimiter)[line - 1][1]


def apply(text: str, data: dict) -> layouts.ConvertResult:
    header = header_of(text, data["header_line"], data["delimiter"])
    layout = layouts.validate_layout(data, header)
    return layouts.apply_layout(text_file(text, data["delimiter"]), layout)


def amounts(result) -> list[str]:
    return [format(row.amount, "f") for row in result.rows]


def assert_no_values(messages):
    for message in messages:
        for value in CELL_VALUES:
            assert value not in message


# -----------------------------------------------------------------------------
# Sniffing
# -----------------------------------------------------------------------------


class TestSniff:
    def test_utf8_comma_file(self):
        found = layouts.sniff_text(sf.checking_csv().encode("utf-8"))
        assert (found.encoding, found.delimiter) == ("utf-8-sig", ",")

    def test_a_utf8_bom_is_dropped_from_the_text(self):
        found = layouts.sniff_text(b"\xef\xbb\xbf" + sf.card_csv().encode("utf-8"))
        assert found.encoding == "utf-8-sig"
        assert found.text.startswith("Transaction Date")

    def test_utf16_with_a_bom(self):
        found = layouts.sniff_text(sf.card_csv().encode("utf-16"))
        assert found.encoding == "utf-16"
        assert found.text.startswith("Transaction Date")

    def test_cp1252_when_not_utf8(self):
        text = sf.card_csv().replace("Riverside Coffee", "Caf\xe9 Riverside")
        found = layouts.sniff_text(text.encode("cp1252"))
        assert found.encoding == "cp1252"
        assert "Caf\xe9 Riverside" in found.text

    @pytest.mark.parametrize("build, delimiter", [
        (sf.euro_csv, ";"), (sf.typed_tsv, "\t"), (sf.split_csv, ","),
    ])
    def test_each_delimiter(self, build, delimiter):
        assert layouts.sniff_text(build().encode("utf-8")).delimiter == delimiter

    def test_a_binary_file_is_not_delimited_text(self):
        assert layouts.sniff_text(b"PK\x03\x04\x14\x00\x00\x00binary\x00\x01\x02" * 50) is None

    def test_one_column_is_not_a_table(self):
        assert layouts.sniff_text(b"just\nsome\nlines\nof\nprose\n") is None


class TestHeaderGuess:
    def test_title_lines_above_the_header(self):
        text = sf.checking_csv()
        records = [cells for _line, cells in layouts.read_records(text, ",")]
        assert layouts.guess_header_line(records) == 4

    def test_header_on_the_first_line(self):
        records = [cells for _line, cells in layouts.read_records(sf.card_csv(), ",")]
        assert layouts.guess_header_line(records) == 1

    def test_a_long_run_of_spaces_in_a_cell_is_quick(self):
        """The number check backtracked quadratically on a digit, spaces, a letter."""
        cell = "1" + " " * 50_000 + "x"
        records = [["Date", cell, "Amount"]] + [["11/02/2026", "Coffee", "-4.50"]] * 10
        started = time.monotonic()
        assert layouts.guess_header_line(records) == 1
        assert time.monotonic() - started < 1

    @pytest.mark.parametrize("cell", ["1 000.00", "($1,234.56)", "12.30-", "$ 5", "USD 5", "5 usd"])
    def test_amount_shaped_cells_still_rule_out_a_header(self, cell):
        records = [["Date", cell, "Amount"]] + [["11/02/2026", "Coffee", "-4.50"]] * 10
        assert layouts.guess_header_line(records) is None

    def test_no_header_when_every_line_holds_values(self):
        rows = [["11/02/2026", "Coffee", "-4.50"], ["11/03/2026", "Grocer", "-21.07"]] * 3
        assert layouts.guess_header_line(rows) is None


class TestSignature:
    def test_stable_across_whitespace_and_case(self):
        assert layouts.signature(",", ["Date", "Amount "]) == layouts.signature(
            ",", [" date", "AMOUNT"],
        )

    def test_the_delimiter_and_the_columns_change_it(self):
        base_sig = layouts.signature(",", ["Date", "Amount"])
        assert layouts.signature(";", ["Date", "Amount"]) != base_sig
        assert layouts.signature(",", ["Date", "Amount", "Balance"]) != base_sig


# -----------------------------------------------------------------------------
# Validation
# -----------------------------------------------------------------------------


class TestValidate:
    header = sf.CHECKING_HEADER

    def test_the_example_layout_validates(self):
        layout = layouts.validate_layout(sf.checking_layout(), self.header)
        assert layout.date.format == "%m/%d/%Y"
        assert layout.balance == "Balance"

    def test_unknown_keys_fail(self):
        with pytest.raises(LayoutError, match="Unknown layout field"):
            layouts.validate_layout({**sf.checking_layout(), "skip_rows": 2}, self.header)

    def test_unknown_keys_inside_a_field_fail(self):
        data = sf.checking_layout(date={"column": "Date", "format": "%m/%d/%Y", "tz": "UTC"})
        with pytest.raises(LayoutError, match="date"):
            layouts.validate_layout(data, self.header)

    def test_a_missing_column_fails_naming_the_field(self):
        data = sf.checking_layout(balance={"column": "Running Balance"})
        with pytest.raises(LayoutError, match="balance") as exc:
            layouts.validate_layout(data, self.header)
        assert "Running Balance" not in str(exc.value)

    def test_a_column_matches_case_insensitively_after_trimming(self):
        data = sf.checking_layout(description={"columns": [" description "]})
        assert layouts.validate_layout(data, self.header).description == ("description",)

    def test_a_format_off_the_allowlist_fails(self):
        data = sf.checking_layout(date={"column": "Date", "format": "%A %d %B"})
        with pytest.raises(LayoutError, match="date format"):
            layouts.validate_layout(data, self.header)

    @pytest.mark.parametrize("field, value", [
        ("header_line", 21), ("header_line", True), ("header_line", 0),
        ("encoding", "latin-1"), ("delimiter", ":"), ("data_ends", "footer"),
        ("version", 2), ("thousands", "'"),
    ])
    def test_values_off_their_list_fail(self, field, value):
        with pytest.raises(LayoutError, match=field):
            layouts.validate_layout(sf.checking_layout(**{field: value}), self.header)

    def test_a_missing_required_field_fails(self):
        data = sf.checking_layout()
        del data["amount"]
        with pytest.raises(LayoutError, match="amount"):
            layouts.validate_layout(data, self.header)

    def test_more_than_three_description_columns_fail(self):
        data = sf.checking_layout(description={"columns": ["Description"] * 4})
        with pytest.raises(LayoutError, match="description"):
            layouts.validate_layout(data, self.header)

    @pytest.mark.parametrize("amount", [
        {"mode": "signed"},
        {"mode": "split", "debit": "Amount"},
        {"mode": "split", "debit": "Amount", "credit": "Balance", "negate": True},
        {"mode": "type_signed", "column": "Amount", "type_column": "Description",
         "debit_values": []},
        {"mode": "reversed", "column": "Amount"},
        {"mode": "signed", "column": "Amount", "negate": "yes"},
    ])
    def test_amount_fields_follow_their_mode(self, amount):
        with pytest.raises(LayoutError, match="amount"):
            layouts.validate_layout(sf.checking_layout(amount=amount), self.header)

    def test_json_round_trip(self):
        for data, header in (
            (sf.checking_layout(), sf.CHECKING_HEADER),
            (sf.card_layout(), sf.CARD_HEADER),
            (sf.split_layout(), sf.SPLIT_HEADER),
            (sf.typed_layout(), sf.TYPED_HEADER),
            (sf.euro_layout(), sf.EURO_HEADER),
        ):
            layout = layouts.validate_layout(data, header)
            again = layouts.validate_layout(json.loads(layouts.layout_to_json(layout)), header)
            assert again == layout

    def test_without_a_header_only_the_structure_is_checked(self):
        data = sf.checking_layout(balance={"column": "Anything"})
        assert layouts.validate_layout(data, None).balance == "Anything"


# -----------------------------------------------------------------------------
# Applying a layout
# -----------------------------------------------------------------------------


class TestApply:
    def test_signed_amounts_with_thousands_and_title_lines(self):
        result = apply(sf.checking_csv(), sf.checking_layout())
        assert amounts(result) == ["-4.50", "-1021.07", "2450.00", "-48.10", "-12.34"]
        first = result.rows[0]
        assert first.date == date(2026, 11, 2)
        assert first.description == "Riverside Coffee 123"
        assert first.payee == first.description
        assert first.account_name == ""
        assert result.errors == []
        assert result.accounts_in_file is False

    def test_negate_reads_a_card_listing_charges_as_positive(self):
        result = apply(sf.card_csv(), sf.card_layout())
        assert amounts(result)[:2] == ["-4.50", "-1021.07"]
        row = result.rows[0]
        assert (row.category, row.txn_type) == ("Shopping", "sale")
        assert row.raw == {"posted_date": "2026-11-02"}

    def test_split_columns(self):
        result = apply(sf.split_csv(), sf.split_layout())
        assert amounts(result) == ["-4.50", "-1021.07", "2450.00", "-48.10", "-12.34"]
        assert result.rows[0].description == "Riverside Coffee 123 ref 0042"

    def test_split_with_both_columns_filled_is_an_error(self):
        text = sf.delimited(sf.SPLIT_HEADER, [
            ["2026-11-02", "Coffee", "", "4.50", "1.00", ""],
            ["2026-11-03", "Grocer", "", "21.07", "0.00", ""],
        ])
        result = apply(text, sf.split_layout())
        assert amounts(result) == ["-21.07"]
        assert [(e.line, e.column) for e in result.errors] == [(2, "Withdrawals")]

    def test_type_signed_with_named_month_dates_and_an_account_column(self):
        result = apply(sf.typed_tsv(), sf.typed_layout())
        assert amounts(result) == ["-4.50", "-1021.07", "2450.00", "-48.10", "-12.34"]
        assert result.rows[0].date == date(2026, 11, 2)
        assert result.rows[1].account_name == "Example Checking 0042"
        assert result.accounts_in_file is True
        assert result.checks["accounts_in_file"] is True

    def test_type_signed_honours_negate(self):
        data = sf.typed_layout()
        data["amount"] = {**data["amount"], "negate": True}
        assert amounts(apply(sf.typed_tsv(), data))[0] == "4.50"

    def test_decimal_comma_semicolons_and_a_currency_column(self):
        result = apply(sf.euro_csv(), sf.euro_layout())
        assert amounts(result) == ["-4.50", "-1021.07", "2450.00", "-48.10", "-12.34"]
        assert result.rows[0].date == date(2026, 11, 2)

    def test_any_iso_currency_is_kept_on_each_row(self):
        result = apply(sf.euro_csv(currency="eur"), sf.euro_layout())
        assert result.errors == []
        assert {row.currency for row in result.rows} == {"EUR"}

    def test_a_currency_cell_that_is_not_a_code_is_an_error_per_row(self):
        result = apply(sf.euro_csv(currency="zł"), sf.euro_layout())
        assert result.rows == []
        assert {e.message for e in result.errors} == {"Not an ISO 4217 currency code"}
        assert {e.column for e in result.errors} == {"Currency"}

    def test_no_currency_column_states_none(self):
        """Staging gives such a row its import account's currency, else USD."""
        layout = sf.euro_layout()
        del layout["currency"]
        result = apply(sf.euro_csv(), layout)
        assert {row.currency for row in result.rows} == {""}

    def test_bad_cells_are_reported_by_line_and_column_without_values(self):
        text = sf.delimited(sf.CARD_HEADER, [
            ["11/02/2026", "11/02/2026", "Riverside Coffee", "Food", "Sale", "4.50"],
            ["11/40/2026", "11/03/2026", "Example Grocer", "Food", "Sale", "21.07"],
            ["11/04/2026", "11/04/2026", "Example Grocer", "Food", "Sale", "lots"],
            ["11/05/2026", "11/05/2026", "  ", "Food", "Sale", "1,021.07"],
        ])
        result = apply(text, sf.card_layout())
        assert amounts(result) == ["-4.50"]
        assert [(e.line, e.column) for e in result.errors] == [
            (3, "Transaction Date"), (4, "Amount"), (5, "Description"),
        ]
        assert_no_values([e.message for e in result.errors])
        assert_no_values([json.dumps(result.checks["errors"])])

    def test_a_row_with_extra_filled_cells_is_an_error(self):
        text = sf.delimited(sf.CARD_HEADER, [
            ["11/02/2026", "11/02/2026", "Coffee", "Food", "Sale", "4.50", "extra"],
            ["11/03/2026", "11/03/2026", "Grocer", "Food", "Sale", "2.00", ""],
        ])
        result = apply(text, sf.card_layout())
        assert amounts(result) == ["-2.00"]
        assert [e.line for e in result.errors] == [2]

    def test_the_checks_summarise_the_rows(self):
        checks = apply(sf.checking_csv(), sf.checking_layout()).checks
        assert checks["rows"] == 5
        assert (checks["first_date"], checks["last_date"]) == ("2026-11-02", "2026-11-11")
        assert (checks["outflow_count"], checks["outflow_total"]) == (4, "-1086.01")
        assert (checks["inflow_count"], checks["inflow_total"]) == (1, "2450.00")


class TestAmountText:
    @pytest.mark.parametrize("text, decimal, thousands, expected", [
        ("1,234.56", ".", ",", "1234.56"),
        ("1.234,56", ",", ".", "1234.56"),
        ("1 234,56", ",", " ", "1234.56"),
        ("1234.5", ".", "", "1234.50"),
        ("(12.34)", ".", ",", "-12.34"),
        ("12.34-", ".", ",", "-12.34"),
        ("-$12.34", ".", ",", "-12.34"),
        ("$-12.34", ".", ",", "-12.34"),
        ("€ 12,34", ",", ".", "12.34"),
        ("\xa312.34", ".", ",", "12.34"),
        ("12.34 USD", ".", ",", "12.34"),
        ("+7.00", ".", ",", "7.00"),
        ("0.00", ".", ",", "0.00"),
        ("-0.00", ".", ",", "0.00"),
        ("4.500", ".", ",", "4.50"),
    ])
    def test_readable(self, text, decimal, thousands, expected):
        assert format(layouts.parse_amount(text, decimal, thousands), "f") == expected

    @pytest.mark.parametrize("text, decimal, thousands", [
        ("", ".", ","), ("abc", ".", ","), ("12.345", ".", ","), ("(-12.34)", ".", ","),
        ("-12.34-", ".", ","), ("1,234.56", ",", "."), ("12,34,5", ".", ","),
        ("1,234.56", ".", ""),
    ])
    def test_unreadable(self, text, decimal, thousands):
        assert layouts.parse_amount(text, decimal, thousands) is None


class TestDates:
    @pytest.mark.parametrize("text, fmt", [
        ("Nov 02, 2026", "%b %d, %Y"),
        ("02 nov 2026", "%d %b %Y"),
        ("NOV-02-2026", "%b-%d-%Y"),
        ("02-Nov-2026", "%d-%b-%Y"),
        ("20261102", "%Y%m%d"),
        ("02.11.26", "%d.%m.%y"),
    ])
    def test_formats(self, text, fmt):
        assert layouts.parse_date(text, fmt) == date(2026, 11, 2)

    def test_month_names_come_from_the_english_table(self):
        assert layouts.parse_date("Mai 02, 2026", "%b %d, %Y") is None
        assert layouts.parse_date("Nov 02, 2026", "%m/%d/%Y") is None

    def test_full_view_reads_the_same_month_table(self):
        assert fidelity_fullview.MONTHS is base.MONTHS
        assert layouts.MONTHS is base.MONTHS


class TestDataEnds:
    footer = ("Total charges this period", "Example Card Services")

    def rows(self):
        return [
            ["11/02/2026", "11/02/2026", "Coffee", "Food", "Sale", "4.50"],
            ["11/03/2026", "11/03/2026", "Grocer", "Food", "Sale", "21.07"],
        ]

    def test_first_short_row_stops_at_a_one_cell_footer(self):
        text = sf.delimited(sf.CARD_HEADER, self.rows() + [["Totals"], self.rows()[0]])
        result = apply(text, sf.card_layout(data_ends="first_short_row"))
        assert len(result.rows) == 2
        assert result.errors == []

    def test_first_blank_row_stops_at_a_blank_line(self):
        text = sf.delimited(sf.CARD_HEADER, self.rows() + [[], self.rows()[0]])
        result = apply(text, sf.card_layout(data_ends="first_blank_row"))
        assert len(result.rows) == 2

    def test_eof_reads_past_blank_and_short_rows(self):
        text = sf.delimited(sf.CARD_HEADER, self.rows() + [[], ["Totals"], self.rows()[0]])
        result = apply(text, sf.card_layout(data_ends="eof"))
        assert len(result.rows) == 3
        assert result.errors == []

    def test_the_row_cap(self, monkeypatch):
        monkeypatch.setattr(layouts, "MAX_CONVERTED_ROWS", 3)
        text = sf.delimited(sf.CARD_HEADER, self.rows() * 2)
        with pytest.raises(ConversionError, match="more than 3"):
            apply(text, sf.card_layout())


class TestBalanceCheck:
    def test_consistent_oldest_first(self):
        assert apply(sf.checking_csv(), sf.checking_layout()).checks["balance_check"] == (
            "consistent"
        )

    def test_consistent_newest_first(self):
        result = apply(sf.checking_csv(newest_first=True), sf.checking_layout())
        assert result.checks["balance_check"] == "consistent"

    def test_reversed_when_the_sign_is_wrong(self):
        data = sf.checking_layout(amount={"mode": "signed", "column": "Amount", "negate": True})
        assert apply(sf.checking_csv(), data).checks["balance_check"] == "reversed"

    def test_inconsistent_when_sorted_otherwise(self):
        lines = sf.sample_lines()
        lines[1], lines[3] = lines[3], lines[1]
        result = apply(sf.checking_csv(lines), sf.checking_layout())
        assert result.checks["balance_check"] == "inconsistent"

    def test_unavailable_without_a_balance_column(self):
        assert apply(sf.card_csv(), sf.card_layout()).checks["balance_check"] == "unavailable"

    def test_unavailable_under_three_rows(self):
        lines = sf.sample_lines()[:2]
        result = apply(sf.checking_csv(lines), sf.checking_layout())
        assert result.checks["balance_check"] == "unavailable"


class TestDateOrder:
    def test_ambiguous_dates_warn_naming_the_reading(self):
        warnings = apply(sf.euro_csv(), sf.euro_layout()).checks["warnings"]
        assert warnings == [
            "Dates could be read day-first or month-first; read as day-first"
        ]

    def test_a_day_over_twelve_settles_it(self):
        lines = sf.sample_lines()
        lines[0].date = date(2026, 11, 28)
        assert apply(sf.euro_csv(lines), sf.euro_layout()).checks["warnings"] == []

    def test_an_unambiguous_format_never_warns(self):
        assert apply(sf.split_csv(), sf.split_layout()).checks["warnings"] == []

    def test_a_date_contradicting_the_format_fails_the_layout(self):
        lines = sf.sample_lines()
        lines[0].date = date(2026, 11, 28)
        text = sf.checking_csv(lines)
        data = sf.checking_layout(date={"column": "Date", "format": "%d/%m/%Y"})
        with pytest.raises(LayoutError, match="month over 12"):
            apply(text, data)


class TestFlip:
    def test_signed_toggles_negate(self):
        layout = layouts.validate_layout(sf.checking_layout(), sf.CHECKING_HEADER)
        flipped = layouts.flip(layout)
        assert flipped.amount.negate is True
        assert layouts.flip(flipped) == layout
        result = layouts.apply_layout(text_file(sf.checking_csv()), flipped)
        assert amounts(result)[0] == "4.50"

    def test_split_swaps_the_columns(self):
        layout = layouts.validate_layout(sf.split_layout(), sf.SPLIT_HEADER)
        flipped = layouts.flip(layout)
        assert (flipped.amount.debit, flipped.amount.credit) == ("Deposits", "Withdrawals")
        assert amounts(layouts.apply_layout(text_file(sf.split_csv()), flipped))[0] == "4.50"

    def test_type_signed_stores_negate(self):
        layout = layouts.validate_layout(sf.typed_layout(), sf.TYPED_HEADER)
        flipped = layouts.flip(layout)
        assert flipped.amount.negate is True
        assert json.loads(layouts.layout_to_json(flipped))["amount"]["negate"] is True
        result = layouts.apply_layout(text_file(sf.typed_tsv(), "\t"), flipped)
        assert amounts(result)[0] == "4.50"

    def test_flip_keeps_every_other_field(self):
        layout = layouts.validate_layout(sf.card_layout(), sf.CARD_HEADER)
        assert replace(layouts.flip(layout), amount=layout.amount) == layout


def test_amounts_are_two_place_decimals():
    result = apply(sf.checking_csv(), sf.checking_layout())
    assert all(isinstance(row.amount, Decimal) for row in result.rows)
    assert all(row.amount.as_tuple().exponent == -2 for row in result.rows)
