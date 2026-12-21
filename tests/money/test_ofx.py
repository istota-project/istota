"""OFX and QFX statements read without a model.

Files come from `tests/money/statement_files.py`; everything in them is invented.
"""

from __future__ import annotations

import time

from datetime import date
from decimal import Decimal

import pytest

from istota.money.core.conversion.result import ConversionError
from istota.money.core.importers import ofx

from . import statement_files as sf

HINT = "Example Bank …4821"


def parse(tmp_path, text, *, name="statement.ofx", encoding="utf-8"):
    return ofx.parse_ofx(sf.write(tmp_path / name, text, encoding=encoding))


def one_txn(tmp_path, txn, *, render=sf.ofx_sgml):
    statement = sf.ofx_statement(txns=[txn])
    return parse(tmp_path, render([statement]))


TXN_DAY = date(2026, 11, 4)


class TestDetect:
    @pytest.mark.parametrize("render", [sf.ofx_sgml, sf.ofx_xml])
    def test_both_forms(self, tmp_path, render):
        assert ofx.detect_ofx(sf.write(tmp_path / "s.ofx", render()))

    def test_a_qfx_file(self, tmp_path):
        assert ofx.detect_ofx(sf.write(tmp_path / "s.qfx", sf.ofx_sgml(qfx=True)))

    def test_a_bare_lowercase_root(self, tmp_path):
        path = sf.write(tmp_path / "s.ofx", "\n<ofx>\n<signonmsgsrsv1>\n")
        assert ofx.detect_ofx(path)

    def test_a_csv_is_not_ofx(self, tmp_path):
        assert not ofx.detect_ofx(sf.write(tmp_path / "c.csv", sf.checking_csv()))

    def test_the_root_past_the_first_4_kib_is_not_looked_for(self, tmp_path):
        path = sf.write(tmp_path / "s.txt", "x" * 5000 + "<OFX>")
        assert not ofx.detect_ofx(path)

    def test_a_missing_file(self, tmp_path):
        assert not ofx.detect_ofx(tmp_path / "missing.ofx")


class TestParse:
    @pytest.mark.parametrize("render", [sf.ofx_sgml, sf.ofx_xml])
    def test_both_forms_read_the_same_rows(self, tmp_path, render):
        result = parse(tmp_path, render())
        assert result.errors == []
        assert result.method == "ofx"
        assert [(r.date, format(r.amount, "f"), r.description) for r in result.rows] == [
            (line.date, f"{line.amount:.2f}", line.description) for line in sf.sample_lines()
        ]
        first = result.rows[0]
        assert isinstance(first.amount, Decimal)
        assert first.payee == first.description
        assert first.txn_type == "debit"
        assert result.rows[2].txn_type == "credit"
        assert first.raw == {"reference": "FIT0001"}
        assert first.source_id == ""

    def test_one_statement_names_no_account_and_hints_one(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml())
        assert {r.account_name for r in result.rows} == {""}
        assert result.accounts_in_file is False
        assert result.account_hint == HINT
        assert result.checks["accounts_in_file"] is False

    def test_the_hint_falls_back_to_the_account_type(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml(org=None))
        assert result.account_hint == "Checking …4821"

    def test_a_card_hint_without_an_org(self, tmp_path):
        statement = sf.ofx_statement(card=True, acctid="XXXXXXXXXXXX4821")
        result = parse(tmp_path, sf.ofx_sgml([statement], org=None))
        assert result.account_hint == "Credit card …4821"

    def test_a_qfx_file_reads_like_ofx(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml(qfx=True), name="s.qfx")
        assert len(result.rows) == 5
        assert result.account_hint == HINT

    def test_name_and_a_different_memo_are_joined(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(
            TXN_DAY, Decimal("-9.99"), "EXAMPLE STREAMING", memo="Monthly plan",
        ))
        assert result.rows[0].description == "EXAMPLE STREAMING Monthly plan"

    def test_a_memo_that_prefixes_the_name_is_dropped(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(
            TXN_DAY, Decimal("-9.99"), "EXAMPLE STREAMING 123", memo="example streaming",
        ))
        assert result.rows[0].description == "EXAMPLE STREAMING 123"

    def test_a_memo_carrying_a_cut_name_replaces_it(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(
            TXN_DAY, Decimal("-9.99"), "EXAMPLE GROCER MAI", memo="EXAMPLE GROCER MAIN ST 42",
        ))
        assert result.rows[0].description == "EXAMPLE GROCER MAIN ST 42"

    def test_the_check_number_is_appended(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(
            TXN_DAY, Decimal("-150.00"), "CHECK", trntype="CHECK", checknum="1042",
        ))
        assert result.rows[0].description == "CHECK 1042"
        assert result.rows[0].txn_type == "check"

    def test_a_check_number_already_in_the_name_is_not_repeated(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(
            TXN_DAY, Decimal("-150.00"), "CHECK 1042", checknum="1042",
        ))
        assert result.rows[0].description == "CHECK 1042"

    @pytest.mark.parametrize("render", [sf.ofx_sgml, sf.ofx_xml])
    def test_entities_are_unescaped(self, tmp_path, render):
        result = one_txn(
            tmp_path, sf.OfxTxn(TXN_DAY, Decimal("-20.00"), "Smith & Sons <Hardware>"),
            render=render,
        )
        assert result.rows[0].description == "Smith & Sons <Hardware>"

    def test_whitespace_in_a_description_is_collapsed(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(TXN_DAY, Decimal("-20.00"), "Corner   Bakery\t 9"))
        assert result.rows[0].description == "Corner Bakery 9"

    def test_an_empty_sgml_leaf_does_not_swallow_the_rest(self, tmp_path):
        text = sf.ofx_sgml().replace("<FITID>FIT0001", "<MEMO>\r\n<FITID>FIT0001", 1)
        result = parse(tmp_path, text)
        assert result.errors == []
        assert len(result.rows) == 5
        assert result.rows[0].raw == {"reference": "FIT0001"}

    def test_two_statements_name_their_own_accounts(self, tmp_path):
        checking = sf.ofx_statement()
        card = sf.ofx_statement(
            card=True, acctid="XXXXXXXXXXXX7710",
            txns=sf.ofx_txns(sf.sample_lines()[:2], fitid_prefix="CARD"),
        )
        result = parse(tmp_path, sf.ofx_sgml([checking, card]))
        assert result.accounts_in_file is True
        assert result.checks["accounts_in_file"] is True
        assert result.account_hint == ""
        by_account = {}
        for row in result.rows:
            by_account.setdefault(row.account_name, []).append(row.raw["reference"])
        assert by_account == {
            HINT: ["FIT0001", "FIT0002", "FIT0003", "FIT0004", "FIT0005"],
            "Example Bank …7710": ["CARD0001", "CARD0002"],
        }

    def test_the_same_account_in_two_statements_is_one_account(self, tmp_path):
        first = sf.ofx_statement(txns=sf.ofx_txns(sf.sample_lines()[:2]))
        second = sf.ofx_statement(txns=sf.ofx_txns(sf.sample_lines()[2:], fitid_prefix="B"))
        result = parse(tmp_path, sf.ofx_sgml([first, second]))
        assert result.accounts_in_file is False
        assert result.account_hint == HINT
        assert len(result.rows) == 5

    def test_a_cp1252_file(self, tmp_path):
        text = sf.ofx_sgml([sf.ofx_statement(txns=[
            sf.OfxTxn(TXN_DAY, Decimal("-3.20"), "Caf\xe9 Example"),
        ])])
        result = parse(tmp_path, text, encoding="cp1252")
        assert result.rows[0].description == "Caf\xe9 Example"


class TestChecks:
    def test_the_closing_balance_and_no_reconciliation(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml())
        checks = result.checks
        assert checks["rows"] == 5
        assert (checks["first_date"], checks["last_date"]) == ("2026-11-02", "2026-11-11")
        assert checks["reconciliation"] == {
            "state": "unavailable", "opening": None, "closing": "2563.99",
            "difference": None, "kind": "bank",
        }
        assert checks["balance_check"] == "unavailable"
        assert checks["warnings"] == []

    def test_a_card_statement(self, tmp_path):
        statement = sf.ofx_statement(card=True, ledger_balance=Decimal("-889.67"))
        checks = parse(tmp_path, sf.ofx_xml([statement])).checks
        assert checks["reconciliation"]["kind"] == "card"
        assert checks["reconciliation"]["closing"] == "-889.67"

    def test_no_ledger_balance(self, tmp_path):
        statement = sf.ofx_statement(ledger_balance=None)
        reconciliation = parse(tmp_path, sf.ofx_sgml([statement])).checks["reconciliation"]
        assert (reconciliation["state"], reconciliation["closing"]) == ("unavailable", None)

    def test_two_statements_record_no_single_closing_figure(self, tmp_path):
        statements = [sf.ofx_statement(), sf.ofx_statement(card=True, acctid="XXXXXXXXXXXX7710")]
        reconciliation = parse(tmp_path, sf.ofx_sgml(statements)).checks["reconciliation"]
        assert reconciliation["closing"] is None


class TestErrors:
    def test_a_curdef_that_is_not_a_code_makes_every_row_an_error(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml([sf.ofx_statement(curdef="EURO")]))
        assert result.rows == []
        assert len(result.errors) == 5
        assert {(e.column, e.message) for e in result.errors} == {
            ("CURDEF", "Not an ISO 4217 currency code"),
        }

    def test_each_statement_keeps_its_own_curdef(self, tmp_path):
        result = parse(tmp_path, sf.ofx_sgml([
            sf.ofx_statement(curdef="EUR"),
            sf.ofx_statement(
                curdef="pln", acctid="9900112233",
                txns=sf.ofx_txns(sf.sample_lines()[:2], fitid_prefix="PLN"),
            ),
        ]))
        assert result.errors == []
        assert [row.currency for row in result.rows] == ["EUR"] * 5 + ["PLN"] * 2

    def test_no_curdef_states_no_currency(self, tmp_path):
        text = sf.ofx_sgml().replace("<CURDEF>USD\r\n", "")
        assert "<CURDEF>" not in text
        result = parse(tmp_path, text)
        assert result.errors == []
        assert {row.currency for row in result.rows} == {""}

    def test_a_bad_date_and_amount_name_the_tag_and_line_but_no_value(self, tmp_path):
        text = sf.ofx_sgml()
        text = text.replace("<DTPOSTED>20261102", "<DTPOSTED>2026XX02", 1)
        text = text.replace("<TRNAMT>-1021.07", "<TRNAMT>-1O21.07", 1)
        result = parse(tmp_path, text)
        assert len(result.rows) == 3
        errors = sorted(result.errors, key=lambda e: e.line)
        assert [(e.column, e.message) for e in errors] == [
            ("DTPOSTED", "Not a date"),
            ("TRNAMT", "Not an amount"),
        ]
        lines = text.splitlines()
        assert lines[errors[0].line - 1] == "<STMTTRN>"
        assert errors[0].line < errors[1].line
        for error in errors:
            assert "2026XX02" not in error.message and "1O21" not in error.message

    def test_an_amount_past_cents_is_an_error(self, tmp_path):
        text = sf.ofx_sgml().replace("<TRNAMT>-4.50", "<TRNAMT>-4.505", 1)
        result = parse(tmp_path, text)
        assert [e.column for e in result.errors] == ["TRNAMT"]

    def test_trailing_zero_places_are_fine(self, tmp_path):
        text = sf.ofx_sgml().replace("<TRNAMT>-4.50", "<TRNAMT>-4.5000", 1)
        result = parse(tmp_path, text)
        assert result.errors == []
        assert format(result.rows[0].amount, "f") == "-4.50"

    def test_an_empty_description_is_an_error(self, tmp_path):
        result = one_txn(tmp_path, sf.OfxTxn(TXN_DAY, Decimal("-1.00"), " "))
        assert result.rows == []
        assert [e.column for e in result.errors] == ["NAME"]

    def test_a_file_with_no_bank_or_card_statement(self, tmp_path):
        text = sf.OFX_SGML_HEADER + "<OFX>\r\n<INVSTMTMSGSRSV1>\r\n</INVSTMTMSGSRSV1>\r\n</OFX>\r\n"
        with pytest.raises(ConversionError, match="no bank or card statement"):
            parse(tmp_path, text)

    def test_more_rows_than_the_cap(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ofx, "MAX_CONVERTED_ROWS", 3)
        with pytest.raises(ConversionError, match="more than 3 rows"):
            parse(tmp_path, sf.ofx_sgml())


class TestHostileInput:
    def test_deep_nesting_is_refused_quickly(self, tmp_path):
        """Unmatched closing tags used to rescan the open stack: quadratic."""
        text = "<OFX>" + "<A>" * 50_000 + "</B>" * 50_000
        started = time.monotonic()
        with pytest.raises(ConversionError, match="nests deeper"):
            parse(tmp_path, text)
        assert time.monotonic() - started < 2

    def test_too_many_aggregates_are_refused(self, tmp_path):
        text = "<OFX>" + "<A></A>" * (ofx.MAX_AGGREGATES + 1)
        with pytest.raises(ConversionError, match="too large"):
            parse(tmp_path, text)
