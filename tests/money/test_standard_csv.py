"""The standard CSV: the documented format any statement can be put into.

Every file here is written by hand in the test, with invented merchants,
accounts and figures, so the parser is checked against the format as the
documentation states it rather than against its own writer.
"""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from istota.money.core.importers import detect_source, parse_positions_file
from istota.money.core.importers.base import NormalizedTransaction
from istota.money.core.importers.positions_base import PositionParseError
from istota.money.core.importers.standard_csv import (
    COLUMNS,
    REQUIRED,
    SOURCE_NAME,
    StandardCsvParseError,
    detect_standard_csv,
    parse_standard_csv,
    parse_standard_csv_text,
    write_standard_csv,
)

from .fullview_export import Row, write_fullview_csv

CARD = "Example Card 4821"


def write(tmp_path, text, name="statement.csv", encoding="utf-8"):
    path = tmp_path / name
    path.write_bytes(text.encode(encoding))
    return path


def minimal(*rows):
    return "date,amount,description,account\n" + "".join(f"{row}\n" for row in rows)


class TestTheFormat:
    def test_the_source_name_and_columns(self):
        assert SOURCE_NAME == "standard-csv"
        assert REQUIRED == ("date", "amount", "description", "account")
        assert COLUMNS[:4] == REQUIRED
        assert set(COLUMNS[4:]) == {
            "payee", "category", "subcategory", "type", "notes",
            "currency", "reference", "posted_date",
        }


class TestParse:
    def test_every_column_is_read(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,description,account,payee,category,subcategory,type,"
            "notes,currency,reference,posted_date\n"
            f"2026-11-03,-4.50,EXAMPLE COFFEE 123,{CARD},Example Coffee,Food,"
            "Coffee shops,Debit,morning,USD,FIT-001,2026-11-04\n"
        ))
        parsed = parse_standard_csv(path)
        assert parsed.errors == []
        assert parsed.ignored_columns == []
        assert (parsed.renamed_by_fidelity, parsed.title) == (0, "")
        (row,) = parsed.rows
        assert row == NormalizedTransaction(
            date=date(2026, 11, 3),
            amount=Decimal("-4.50"),
            payee="Example Coffee",
            category="Food",
            account_name=CARD,
            notes="morning",
            raw={"reference": "FIT-001", "posted_date": "2026-11-04"},
            description="EXAMPLE COFFEE 123",
            subcategory="Coffee shops",
            txn_type="debit",
        )
        assert row.source_id == ""

    def test_the_payee_defaults_to_the_description(self, tmp_path):
        parsed = parse_standard_csv(write(tmp_path, minimal(
            f"2026-11-03,-4.50,EXAMPLE  COFFEE   123,{CARD}",
        )))
        (row,) = parsed.rows
        assert row.description == "EXAMPLE COFFEE 123"
        assert row.payee == "EXAMPLE COFFEE 123"
        assert row.raw == {}

    def test_columns_come_in_any_order_with_a_bom_and_any_case(self, tmp_path):
        path = write(tmp_path, (
            "﻿Account, Description ,AMOUNT,Date\n"
            f"{CARD},Example Grocer,-21.07,2026-11-05\n"
        ))
        (row,) = parse_standard_csv(path).rows
        assert (row.date, row.amount, row.description, row.account_name) == (
            date(2026, 11, 5), Decimal("-21.07"), "Example Grocer", CARD,
        )

    def test_columns_outside_the_format_are_ignored_and_named(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,Balance,description,account,Memo\n"
            f"2026-11-03,-4.50,95.50,Example Coffee,{CARD},x\n"
        ))
        parsed = parse_standard_csv(path)
        assert parsed.ignored_columns == ["Balance", "Memo"]
        assert len(parsed.rows) == 1

    def test_a_missing_required_column_is_not_a_standard_csv(self, tmp_path):
        path = write(tmp_path, "date,amount,description\n2026-11-03,-4.50,Example Coffee\n")
        with pytest.raises(StandardCsvParseError) as exc:
            parse_standard_csv(path)
        assert "account" in str(exc.value)

    def test_an_empty_file_is_refused(self, tmp_path):
        with pytest.raises(StandardCsvParseError):
            parse_standard_csv(write(tmp_path, ""))

    def test_a_column_named_twice_is_refused(self, tmp_path):
        path = write(tmp_path, f"date,amount,description,account,amount\n2026-11-03,1,x,{CARD},2\n")
        with pytest.raises(StandardCsvParseError) as exc:
            parse_standard_csv(path)
        assert "amount" in str(exc.value)

    def test_amounts_are_two_place_decimals_with_a_sign(self, tmp_path):
        parsed = parse_standard_csv(write(tmp_path, minimal(
            f"2026-11-03,12,Deposit,{CARD}",
            f"2026-11-03,+3.5,Refund,{CARD}",
            f"2026-11-03,-0,Nothing,{CARD}",
            f"2026-11-03,-1200.00,Rent,{CARD}",
        )))
        assert parsed.errors == []
        assert [r.amount for r in parsed.rows] == [
            Decimal("12.00"), Decimal("3.50"), Decimal("0.00"), Decimal("-1200.00"),
        ]
        assert [str(r.amount) for r in parsed.rows] == ["12.00", "3.50", "0.00", "-1200.00"]

    def test_bad_cells_are_reported_by_line_and_column_without_the_value(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,description,account,currency\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD},usd\n"
            f"11/04/2026,-5.25,Example Bakery,{CARD},\n"
            f"2026-11-05,\"1,234.00\",Example Furniture,{CARD},\n"
            f"2026-11-06,$9.99,Example Books,{CARD},\n"
            f"2026-11-07,-3.125,Example Snacks,{CARD},\n"
            "2026-11-08,-2.00,Example Bus,,\n"
            f"2026-11-09,-7.00,   ,{CARD},\n"
            f"2026-11-10,-8.00,Example Hotel,{CARD},ZL\n"
        ))
        parsed = parse_standard_csv(path)
        assert [r.description for r in parsed.rows] == ["Example Coffee"]
        assert [(e.line, e.column) for e in parsed.errors] == [
            (3, "date"), (4, "amount"), (5, "amount"), (6, "amount"),
            (7, "account"), (8, "description"), (9, "currency"),
        ]
        shown = json.dumps([e.message for e in parsed.errors])
        for value in ("11/04/2026", "1,234.00", "9.99", "3.125", "ZL"):
            assert value not in shown

    def test_a_bad_posted_date_is_an_error_for_that_row(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,description,account,posted_date\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD},Nov 4\n"
        ))
        parsed = parse_standard_csv(path)
        assert parsed.rows == []
        assert [(e.line, e.column) for e in parsed.errors] == [(2, "posted_date")]

    def test_blank_lines_are_skipped_and_line_numbers_stay_true(self, tmp_path):
        path = write(tmp_path, minimal(
            f"2026-11-03,-4.50,Example Coffee,{CARD}",
            "",
            f"2026-11-04,oops,Example Bakery,{CARD}",
        ))
        parsed = parse_standard_csv(path)
        assert len(parsed.rows) == 1
        assert [(e.line, e.column) for e in parsed.errors] == [(4, "amount")]

    def test_a_row_with_more_cells_than_the_header_is_an_error(self, tmp_path):
        path = write(tmp_path, minimal(
            f"2026-11-03,-4.50,Example Coffee,{CARD},extra",
            f"2026-11-04,-5.00,Example Bakery,{CARD}",
        ))
        parsed = parse_standard_csv(path)
        assert [r.description for r in parsed.rows] == ["Example Bakery"]
        assert [e.line for e in parsed.errors] == [2]

    def test_a_short_row_reads_its_missing_cells_as_empty(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,description,account,notes\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD}\n"
            "2026-11-04,-5.00,Example Bakery\n"
        ))
        parsed = parse_standard_csv(path)
        assert [r.description for r in parsed.rows] == ["Example Coffee"]
        assert [(e.line, e.column) for e in parsed.errors] == [(3, "account")]

    def test_a_file_that_is_not_utf8_is_refused(self, tmp_path):
        path = write(tmp_path, minimal(f"2026-11-03,-4.50,Café Example,{CARD}"),
                     encoding="cp1252")
        with pytest.raises(StandardCsvParseError):
            parse_standard_csv(path)


class TestDetect:
    def test_a_standard_csv_is_detected(self, tmp_path):
        path = write(tmp_path, minimal(f"2026-11-03,-4.50,Example Coffee,{CARD}"))
        assert detect_standard_csv(path) is True
        assert detect_source(path) == "standard-csv"

    def test_the_first_data_row_must_parse(self, tmp_path):
        """A bank export with a lookalike header and US dates goes to conversion."""
        path = write(tmp_path, (
            "Date,Amount,Description,Account\n"
            "12/01/2026,-4.50,Example Coffee,Checking\n"
        ))
        assert detect_standard_csv(path) is False
        assert detect_source(path) is None

    def test_an_amount_past_decimal_precision_is_not_detected(self, tmp_path):
        """A 29-digit amount used to raise InvalidOperation out of detection."""
        path = write(tmp_path, minimal(f"2026-11-03,{'1' * 29}.00,Example,{CARD}"))
        assert detect_standard_csv(path) is False
        assert detect_source(path) is None

    def test_an_amount_past_decimal_precision_is_a_row_error(self, tmp_path):
        path = write(tmp_path, minimal(
            f"2026-11-03,-4.50,Example Coffee,{CARD}",
            f"2026-11-04,{'9' * 29}.00,Example Grocer,{CARD}",
        ))
        parsed = parse_standard_csv(path)
        assert len(parsed.rows) == 1
        assert [(e.line, e.column) for e in parsed.errors] == [(3, "amount")]
        assert "9" * 29 not in parsed.errors[0].message

    def test_a_header_on_a_later_line_is_not_a_standard_csv(self, tmp_path):
        path = write(tmp_path, "Statement\n" + minimal(f"2026-11-03,-4.50,Example,{CARD}"))
        assert detect_standard_csv(path) is False

    def test_a_header_with_no_rows_is_not_detected(self, tmp_path):
        assert detect_standard_csv(write(tmp_path, minimal())) is False

    def test_blank_lines_before_the_first_row_are_skipped(self, tmp_path):
        path = write(tmp_path, minimal("", f"2026-11-03,-4.50,Example Coffee,{CARD}"))
        assert detect_standard_csv(path) is True

    def test_a_full_view_export_is_still_full_view(self, tmp_path):
        path = write_fullview_csv(tmp_path / "Transactions.csv", [Row()])
        assert detect_standard_csv(path) is False
        assert detect_source(path) == "fidelity-fullview-csv"

    def test_a_binary_file_is_not_detected(self, tmp_path):
        path = tmp_path / "x.csv"
        path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
        assert detect_standard_csv(path) is False

    def test_a_positions_import_points_at_import_file(self, tmp_path):
        path = write(tmp_path, minimal(f"2026-11-03,-4.50,Example Coffee,{CARD}"))
        with pytest.raises(PositionParseError) as exc:
            parse_positions_file(path)
        assert "import-file" in str(exc.value)


class TestCurrency:
    def test_any_iso_code_is_read_in_any_case_and_an_empty_cell_is_usd(self, tmp_path):
        path = write(tmp_path, (
            "date,amount,description,account,currency\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD},pln\n"
            f"2026-11-04,-5.25,Example Bakery,{CARD}, EUR \n"
            f"2026-11-05,-6.00,Example Books,{CARD},\n"
        ))
        parsed = parse_standard_csv(path)
        assert parsed.errors == []
        assert [r.currency for r in parsed.rows] == ["PLN", "EUR", "USD"]

    @pytest.mark.parametrize("cell", ["zł", "ZL", "$", "EURO", "XYZ"])
    def test_anything_but_an_iso_code_is_a_row_error_naming_the_column(self, tmp_path, cell):
        path = write(tmp_path, (
            "date,amount,description,account,currency\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD},{cell}\n"
        ))
        parsed = parse_standard_csv(path)
        assert parsed.rows == []
        assert [(e.line, e.column, e.message) for e in parsed.errors] == [
            (2, "currency", "Not an ISO 4217 currency code"),
        ]

    def test_an_account_currency_fills_an_empty_cell_and_refuses_another(self, tmp_path):
        other = "Example Checking 0042"
        path = write(tmp_path, (
            "date,amount,description,account,currency\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD},\n"
            f"2026-11-04,-5.25,Example Bakery,{CARD},pln\n"
            f"2026-11-05,-6.00,Example Books,{CARD},EUR\n"
            f"2026-11-06,-7.00,Example Hotel,{other},EUR\n"
            f"2026-11-07,-8.00,Example Taxi,{other},\n"
        ))
        parsed = parse_standard_csv(path, account_currencies={CARD: "PLN"})
        assert [(r.description, r.currency) for r in parsed.rows] == [
            ("Example Coffee", "PLN"), ("Example Bakery", "PLN"),
            ("Example Hotel", "EUR"), ("Example Taxi", "USD"),
        ]
        assert [(e.line, e.column, e.message) for e in parsed.errors] == [
            (4, "currency", "This account is set to PLN; the row is in EUR"),
        ]

    def test_text_read_without_accounts_keeps_an_unstated_currency(self):
        parsed = parse_standard_csv_text(minimal(f"2026-11-03,-4.50,Example Coffee,{CARD}"))
        (row,) = parsed.rows
        assert row.currency == ""


def txn(**fields):
    # A converter's row: it states no currency unless the statement did.
    base = {
        "date": date(2026, 11, 3), "amount": Decimal("-4.50"),
        "payee": "Example Coffee", "description": "Example Coffee", "account_name": CARD,
        "currency": "",
    }
    base.update(fields)
    return NormalizedTransaction(**base)


class TestWrite:
    def test_minimal_rows_write_only_the_required_columns(self):
        out = io.StringIO()
        assert write_standard_csv([txn(), txn(amount=Decimal("12"))], out) == 2
        assert out.getvalue() == (
            "date,amount,description,account\n"
            f"2026-11-03,-4.50,Example Coffee,{CARD}\n"
            f"2026-11-03,12.00,Example Coffee,{CARD}\n"
        )

    def test_a_round_trip_keeps_every_field(self, tmp_path):
        rows = [
            txn(
                description='EXAMPLE "DINER", 12\nMAIN ST', payee="Example Diner",
                category="Food", subcategory="Restaurants", txn_type="debit",
                notes="team lunch", raw={"reference": "FIT-9", "posted_date": "2026-11-04"},
            ),
            txn(date=date(2026, 11, 5), amount=Decimal("250.00"), description="Payment",
                payee="Payment", account_name="Example Checking 0042"),
        ]
        path = tmp_path / "out.csv"
        with open(path, "w", encoding="utf-8", newline="") as fh:
            write_standard_csv(rows, fh)
        assert detect_standard_csv(path) is True
        parsed = parse_standard_csv(path)
        assert parsed.errors == []
        first, second = parsed.rows
        assert first.description == 'EXAMPLE "DINER", 12 MAIN ST'
        # Staging reads an unstated currency as USD.
        assert first == txn(
            description='EXAMPLE "DINER", 12 MAIN ST', payee="Example Diner",
            category="Food", subcategory="Restaurants", txn_type="debit",
            notes="team lunch", raw={"reference": "FIT-9", "posted_date": "2026-11-04"},
            currency="USD",
        )
        assert second == replace(rows[1], currency="USD")

    def test_a_stated_currency_is_written_and_reads_back(self, tmp_path):
        rows = [txn(currency="PLN"), txn(currency="USD"), txn()]
        out = io.StringIO()
        write_standard_csv(rows, out)
        assert out.getvalue().splitlines()[0] == "date,amount,description,account,currency"
        parsed = parse_standard_csv_text(out.getvalue())
        assert [r.currency for r in parsed.rows] == ["PLN", "USD", ""]
        # Staged into an account fixed to PLN, the stated USD row is refused
        # rather than taken as PLN.
        path = write(tmp_path, out.getvalue())
        staged = parse_standard_csv(path, account_currencies={CARD: "PLN"})
        assert [r.currency for r in staged.rows] == ["PLN", "PLN"]
        assert [(e.line, e.column) for e in staged.errors] == [(3, "currency")]

    def test_columns_follow_the_documented_order(self):
        out = io.StringIO()
        write_standard_csv([txn(notes="x", category="Food", raw={"reference": "r"})], out)
        assert out.getvalue().splitlines()[0] == "date,amount,description,account,category,notes,reference"

    def test_a_row_that_would_not_parse_back_is_refused(self):
        for bad in (
            txn(account_name=""),
            txn(description="   "),
            txn(amount=Decimal("1.005")),
            txn(raw={"posted_date": "soon"}),
        ):
            with pytest.raises(ValueError):
                write_standard_csv([bad], io.StringIO())

    def test_a_float_amount_is_written_as_cents(self):
        out = io.StringIO()
        write_standard_csv([txn(amount=-4.5)], out)
        assert "-4.50" in out.getvalue()
