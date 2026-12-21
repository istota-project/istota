"""Conversions and saved layouts: the rows, their states and staging.

The database is a real `money.db`. Files come from
`tests/money/statement_files.py`; everything in them is invented.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from istota.money import config_store
from istota.money.core import intake
from istota.money.core.conversion import convert, layouts, store
from istota.money.core.conversion.result import ConversionError
from istota.money.db import get_db, init_db

from . import statement_files as sf

CHECKING = "Example Checking 0042"
LABEL = "Example Bank checking CSV"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


def model_result(text=None, data=None, header=None, delimiter=","):
    """What the daemon makes of a file: the model's layout, applied by code."""
    text = sf.checking_csv() if text is None else text
    data = sf.checking_layout() if data is None else data
    records = layouts.read_records(text, delimiter)
    header = records[data["header_line"] - 1][1] if header is None else header
    layout = layouts.validate_layout(data, header)
    result = layouts.apply_layout(layouts.TextFile("utf-8-sig", delimiter, text), layout)
    result.method = "model_layout"
    result.layout_json = layouts.layout_to_json(layout)
    result.signature = layouts.signature(delimiter, header)
    result.label = LABEL
    return result


def done_conversion(db_path, text=None, data=None, *, filename="Checking.csv"):
    text = sf.checking_csv() if text is None else text
    result = model_result(text, data)
    with get_db(db_path) as conn:
        return store.create_conversion(
            conn, filename=filename, data=text.encode(), kind="delimited", result=result,
        )


def pending_conversion(db_path, data=b"Date,Amount\n", filename="Checking.csv"):
    with get_db(db_path) as conn:
        return store.create_conversion(conn, filename=filename, data=data, kind="delimited")


def row(db_path, conversion_id):
    with get_db(db_path) as conn:
        return store.get_conversion(conn, conversion_id)


def stage(db_path, conversion_id, **options):
    with get_db(db_path) as conn:
        return store.stage_conversion(conn, conversion_id, **options)


def staged_rows(db_path, batch_id):
    with get_db(db_path) as conn:
        return [
            json.loads(r[0]) for r in conn.execute(
                "SELECT raw_json FROM money_import_staged_rows WHERE batch_id = ? ORDER BY n",
                (batch_id,),
            )
        ]


def saved_layouts(db_path):
    with get_db(db_path) as conn:
        return store.list_layouts(conn)


# -----------------------------------------------------------------------------
# States
# -----------------------------------------------------------------------------


class TestStates:
    def test_a_pending_conversion_holds_the_bytes(self, db_path):
        conversion_id = pending_conversion(db_path, b"Date,Amount\n1,2\n")
        found = row(db_path, conversion_id)
        assert found["state"] == "pending"
        assert found["source_blob"] == b"Date,Amount\n1,2\n"
        assert len(found["sha256"]) == 64

    def test_claim_finish_clears_the_bytes(self, db_path):
        first = pending_conversion(db_path)
        second = pending_conversion(db_path)
        with get_db(db_path) as conn:
            claimed = store.claim_pending(conn)
        assert claimed["id"] == first
        assert claimed["source_blob"] == b"Date,Amount\n"
        assert row(db_path, first)["state"] == "running"
        with get_db(db_path) as conn:
            assert store.finish_conversion(conn, first, model_result()) is True
        done = row(db_path, first)
        assert (done["state"], done["method"], done["label"]) == ("done", "model_layout", LABEL)
        assert done["source_blob"] is None
        assert done["finished_at"]
        assert json.loads(done["checks_json"])["rows"] == 5
        assert row(db_path, second)["state"] == "pending"

    def test_nothing_to_claim(self, db_path):
        with get_db(db_path) as conn:
            assert store.claim_pending(conn) is None

    def test_a_conversion_cancelled_during_its_run_takes_no_result(self, db_path):
        conversion_id = pending_conversion(db_path)
        with get_db(db_path) as conn:
            store.claim_pending(conn)
            store.delete_conversion(conn, conversion_id)
            assert store.finish_conversion(conn, conversion_id, model_result()) is False
            assert store.fail_conversion(conn, conversion_id, "Conversion failed") is False
            count = conn.execute("SELECT COUNT(*) FROM money_import_conversions").fetchone()[0]
        assert count == 0

    def test_finish_needs_a_running_conversion(self, db_path):
        conversion_id = pending_conversion(db_path)
        with get_db(db_path) as conn:
            assert store.finish_conversion(conn, conversion_id, model_result()) is False
        assert row(db_path, conversion_id)["state"] == "pending"

    def test_fail_records_the_message_and_clears_the_bytes(self, db_path):
        conversion_id = pending_conversion(db_path)
        with get_db(db_path) as conn:
            assert store.fail_conversion(conn, conversion_id, "Statement conversion is off")
        failed = row(db_path, conversion_id)
        assert (failed["state"], failed["error"]) == ("failed", "Statement conversion is off")
        assert failed["source_blob"] is None

    def test_unknown_ids(self, db_path):
        with get_db(db_path) as conn:
            with pytest.raises(store.ConversionNotFound):
                store.get_conversion(conn, 99)
            with pytest.raises(store.ConversionNotFound):
                store.delete_conversion(conn, 99)
            with pytest.raises(store.ConversionNotFound):
                store.stage_conversion(conn, 99, account=CHECKING)

    def test_the_view_carries_a_sample_and_no_bytes(self, db_path):
        conversion_id = done_conversion(db_path)
        with get_db(db_path) as conn:
            view = store.conversion_view(conn, conversion_id)
        assert "source_blob" not in view and "csv_text" not in view
        assert view["state"] == "done"
        assert view["checks"]["rows"] == 5
        assert view["accounts_in_file"] is False
        assert view["rows"][0] == {
            "date": "2026-11-02", "amount": "-4.50",
            "description": "Riverside Coffee 123", "account": "",
        }
        assert view["previously_imported_at"] is None


# -----------------------------------------------------------------------------
# Classifying a file, and the saved-layout branch
# -----------------------------------------------------------------------------


class TestAccountHint:
    """The account the conversion step suggests, when the file names none."""

    def view(self, db_path, conversion_id):
        with get_db(db_path) as conn:
            return store.conversion_view(conn, conversion_id)

    def test_read_off_the_filename(self, db_path):
        conversion_id = done_conversion(db_path, filename="Example5309_Activity_20261213.csv")
        assert self.view(db_path, conversion_id)["account_hint"] == "Example …5309"

    def test_an_existing_account_with_the_same_digits_wins(self, db_path):
        config_store.create_import_account(
            db_path, source="standard-csv", source_account="Example Card 5309",
        )
        conversion_id = done_conversion(db_path, filename="Example5309_Activity_20261213.csv")
        assert self.view(db_path, conversion_id)["account_hint"] == "Example Card 5309"

    def test_the_converters_hint_beats_the_filename(self, db_path):
        result = model_result()
        result.account_hint = "Example Bank …0042"
        with get_db(db_path) as conn:
            conversion_id = store.create_conversion(
                conn, filename="Example5309.csv", data=b"x", kind="delimited", result=result,
            )
        assert self.view(db_path, conversion_id)["account_hint"] == "Example Bank …0042"

    def test_a_filename_with_only_a_date_leaves_the_label(self, db_path):
        conversion_id = done_conversion(db_path, filename="statement_2026-11-30.csv")
        assert self.view(db_path, conversion_id)["account_hint"] == LABEL

    def test_a_row_stored_with_the_label_as_its_hint_reads_the_filename(self, db_path):
        result = model_result()
        result.account_hint = LABEL
        with get_db(db_path) as conn:
            conversion_id = store.create_conversion(
                conn, filename="Example5309.csv", data=b"x", kind="delimited", result=result,
            )
        assert self.view(db_path, conversion_id)["account_hint"] == "Example …5309"


class TestClassify:
    def test_native_sources(self, tmp_path):
        standard = tmp_path / "statement.csv"
        standard.write_text("date,amount,description,account\n2026-11-02,-4.50,Coffee,Card\n")
        assert convert.classify_file(standard) == "native"

    def test_a_bank_export_is_delimited(self, tmp_path):
        assert convert.classify_file(sf.write(tmp_path / "c.csv", sf.checking_csv())) == (
            "delimited"
        )

    def test_a_lookalike_standard_header_with_us_dates_is_delimited(self, tmp_path):
        path = tmp_path / "c.csv"
        path.write_text("Date,Amount,Description,Account\n12/01/2026,-4.50,Coffee,Card\n")
        assert convert.classify_file(path) == "delimited"

    def test_pdf_by_its_magic(self, tmp_path):
        path = tmp_path / "statement.csv"
        path.write_bytes(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\nbinary")
        assert convert.classify_file(path) == "pdf"

    def test_source_detection_survives_a_file_that_is_not_utf8(self, tmp_path):
        from istota.money.core.importers import detect_source

        path = sf.write(tmp_path / "c.csv", "Caf\xe9,Amount\n1,2\n", encoding="cp1252")
        assert detect_source(path) is None

    def test_anything_else_is_unknown(self, tmp_path):
        path = tmp_path / "statement.csv"
        path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" * 20)
        assert convert.classify_file(path) == "unknown"
        with pytest.raises(ConversionError, match="Not a file Istota can read"):
            convert.convert_deterministic(None, path, "unknown")


class TestSavedLayout:
    def save(self, db_path, data=None, header=None, account=CHECKING):
        layout = layouts.validate_layout(data or sf.checking_layout(), header or sf.CHECKING_HEADER)
        with get_db(db_path) as conn:
            return store.save_layout(
                conn, signature=layouts.signature(",", header or sf.CHECKING_HEADER),
                label=LABEL, layout=layout, account=account,
            )

    def convert(self, db_path, path):
        with get_db(db_path) as conn:
            return convert.convert_deterministic(conn, path, convert.classify_file(path))

    def test_no_saved_layout_needs_the_model(self, db_path, tmp_path):
        assert self.convert(db_path, sf.write(tmp_path / "c.csv", sf.checking_csv())) is None

    def test_a_saved_layout_converts_with_no_model(self, db_path, tmp_path):
        layout_id = self.save(db_path)
        result = self.convert(db_path, sf.write(tmp_path / "c.csv", sf.checking_csv()))
        assert result.method == "layout"
        assert result.layout_id == layout_id
        assert (result.label, result.account_hint) == (LABEL, CHECKING)
        assert len(result.rows) == 5
        assert result.checks["balance_check"] == "consistent"
        used = saved_layouts(db_path)[0]
        assert used["use_count"] == 1 and used["last_used_at"]

    def test_found_when_the_title_lines_change(self, db_path, tmp_path):
        self.save(db_path)
        text = sf.checking_csv(title=("Example Bank statement",))
        result = self.convert(db_path, sf.write(tmp_path / "c.csv", text))
        assert result is not None
        assert json.loads(result.layout_json)["header_line"] == 2
        assert len(result.rows) == 5

    def test_found_under_a_preamble_as_wide_as_the_data(self, db_path, tmp_path):
        """A layout is saved under the model's header line; the guess alone stops
        at a preamble row with as many cells as the header."""
        text = "Statement for,Example Checking,Period,November\n\n" + sf.checking_csv(title=())
        records = [cells for _line, cells in layouts.read_records(text, ",")]
        assert layouts.guess_header_line(records) == 1
        layout_id = self.save(db_path, data=sf.checking_layout(header_line=3))
        result = self.convert(db_path, sf.write(tmp_path / "c.csv", text))
        assert result is not None and result.method == "layout"
        assert result.layout_id == layout_id
        assert json.loads(result.layout_json)["header_line"] == 3
        assert len(result.rows) == 5

    def test_a_cp1252_file_reads_with_its_own_encoding(self, db_path, tmp_path):
        self.save(db_path)
        text = sf.checking_csv().replace("Riverside Coffee", "Caf\xe9 Riverside")
        result = self.convert(db_path, sf.write(tmp_path / "c.csv", text, encoding="cp1252"))
        assert result.rows[0].description.startswith("Caf\xe9")
        assert json.loads(result.layout_json)["encoding"] == "cp1252"

    def test_a_layout_that_no_longer_fits_needs_the_model(self, db_path, tmp_path):
        self.save(db_path)
        lines = sf.sample_lines()
        rows = [
            [line.date.isoformat(), line.description, f"{line.amount:.2f}", f"{line.balance:.2f}"]
            for line in lines
        ]
        text = sf.delimited(sf.CHECKING_HEADER, rows, title=sf.CHECKING_TITLE)
        assert self.convert(db_path, sf.write(tmp_path / "c.csv", text)) is None
        assert saved_layouts(db_path)[0]["use_count"] == 0

    def test_every_amount_zero_is_no_transactions(self, db_path, tmp_path):
        self.save(db_path)
        lines = [sf.Line(line.date, line.description, line.amount * 0) for line in sf.sample_lines()]
        path = sf.write(tmp_path / "c.csv", sf.checking_csv(lines))
        with pytest.raises(ConversionError, match="No transactions found"):
            self.convert(db_path, path)

    def test_a_pdf_needs_the_model(self, db_path, tmp_path):
        path = tmp_path / "s.pdf"
        path.write_bytes(b"%PDF-1.7\n")
        with get_db(db_path) as conn:
            assert convert.convert_deterministic(conn, path, "pdf") is None


class TestOfx:
    def convert(self, db_path, path):
        with get_db(db_path) as conn:
            kind = convert.classify_file(path)
            result = convert.convert_deterministic(conn, path, kind)
            conversion_id = store.create_conversion(
                conn, filename=path.name, data=path.read_bytes(), kind=kind, result=result,
            )
        return kind, conversion_id

    @pytest.mark.parametrize("render", [sf.ofx_sgml, sf.ofx_xml])
    def test_classified_as_ofx_whatever_its_name(self, tmp_path, render):
        assert convert.classify_file(sf.write(tmp_path / "export.csv", render())) == "ofx"

    def test_converted_and_staged_with_the_account_named(self, db_path, tmp_path):
        kind, conversion_id = self.convert(db_path, sf.write(tmp_path / "Nov.qfx", sf.ofx_sgml()))
        assert kind == "ofx"
        with get_db(db_path) as conn:
            view = store.conversion_view(conn, conversion_id)
        assert (view["state"], view["method"], view["kind"]) == ("done", "ofx", "ofx")
        assert view["account_hint"] == "Example Bank …4821"
        assert view["accounts_in_file"] is False
        assert view["checks"]["reconciliation"]["closing"] == "2563.99"
        assert view["rows"][0]["reference"] == "FIT0001"
        assert row(db_path, conversion_id)["source_blob"] is None

        batch = stage(db_path, conversion_id, account="Example Bank …4821")
        assert (batch.source, batch.filename, batch.row_count) == ("standard-csv", "Nov.qfx", 5)
        rows = staged_rows(db_path, batch.batch_id)
        assert {r["account_name"] for r in rows} == {"Example Bank …4821"}
        assert [r["amount"] for r in rows][:3] == ["-4.50", "-1021.07", "2450.00"]
        with get_db(db_path) as conn:
            counts = intake.batch_status(conn, batch.batch_id)["counts"]
        assert counts["conversion"]["method"] == "ofx"
        assert counts["conversion"]["layout_id"] is None
        assert saved_layouts(db_path) == []

    def test_two_statements_stage_under_their_own_accounts(self, db_path, tmp_path):
        statements = [
            sf.ofx_statement(),
            sf.ofx_statement(
                card=True, acctid="XXXXXXXXXXXX7710",
                txns=sf.ofx_txns(sf.sample_lines()[:2], fitid_prefix="CARD"),
            ),
        ]
        _kind, conversion_id = self.convert(
            db_path, sf.write(tmp_path / "all.ofx", sf.ofx_xml(statements)),
        )
        batch = stage(db_path, conversion_id)
        accounts = [r["account_name"] for r in staged_rows(db_path, batch.batch_id)]
        assert sorted(set(accounts)) == ["Example Bank …4821", "Example Bank …7710"]
        assert len(accounts) == 7

    def test_a_euro_statement_stages_in_euros(self, db_path, tmp_path):
        path = sf.write(tmp_path / "s.ofx", sf.ofx_sgml([sf.ofx_statement(curdef="EUR")]))
        _kind, conversion_id = self.convert(db_path, path)
        batch = stage(db_path, conversion_id, account="Example Bank …4821")
        assert batch.errors == []
        rows = staged_rows(db_path, batch.batch_id)
        assert {r["currency"] for r in rows} == {"EUR"}
        assert len(rows) == 5

    def test_an_import_account_currency_fills_and_refuses_at_staging(self, db_path, tmp_path):
        account = "Example Bank …4821"
        config_store.create_import_account(
            db_path, source="standard-csv", source_account=account, currency="PLN",
        )
        unstated = sf.ofx_sgml().replace("<CURDEF>USD\r\n", "")
        _kind, conversion_id = self.convert(db_path, sf.write(tmp_path / "a.ofx", unstated))
        batch = stage(db_path, conversion_id, account=account)
        assert batch.errors == []
        assert {r["currency"] for r in staged_rows(db_path, batch.batch_id)} == {"PLN"}

        euro = sf.ofx_sgml([sf.ofx_statement(curdef="EUR")])
        _kind, conversion_id = self.convert(db_path, sf.write(tmp_path / "b.ofx", euro))
        batch = stage(db_path, conversion_id, account=account)
        assert batch.row_count == 0
        assert {e["message"] for e in batch.errors} == {
            "This account is set to PLN; the row is in EUR",
        }

    def test_a_statement_in_no_known_currency_says_why_nothing_was_read(self, db_path, tmp_path):
        path = sf.write(tmp_path / "s.ofx", sf.ofx_sgml([sf.ofx_statement(curdef="EURO")]))
        with get_db(db_path) as conn:
            with pytest.raises(ConversionError) as raised:
                convert.convert_deterministic(conn, path, convert.classify_file(path))
        assert str(raised.value) == (
            "No transactions could be read: Not an ISO 4217 currency code"
        )

    def test_an_empty_statement_has_no_transactions(self, db_path, tmp_path):
        path = sf.write(tmp_path / "s.ofx", sf.ofx_sgml([sf.ofx_statement(txns=[])]))
        with get_db(db_path) as conn:
            with pytest.raises(ConversionError, match="No transactions found"):
                convert.convert_deterministic(conn, path, convert.classify_file(path))


# -----------------------------------------------------------------------------
# Staging a conversion
# -----------------------------------------------------------------------------


class TestStage:
    def test_fills_the_account_and_records_the_conversion(self, db_path):
        conversion_id = done_conversion(db_path)
        batch = stage(db_path, conversion_id, account=CHECKING)
        assert (batch.source, batch.filename, batch.row_count) == (
            "standard-csv", "Checking.csv", 5,
        )
        rows = staged_rows(db_path, batch.batch_id)
        assert {r["account_name"] for r in rows} == {CHECKING}
        assert rows[0]["amount"] == "-4.50"
        converted = row(db_path, conversion_id)
        assert (converted["state"], converted["batch_id"]) == ("staged", batch.batch_id)
        with get_db(db_path) as conn:
            counts = intake.batch_status(conn, batch.batch_id)["counts"]
        assert counts["conversion"] == {
            "id": conversion_id, "method": "model_layout", "filename": "Checking.csv",
            "sha256": converted["sha256"], "layout_id": converted["layout_id"],
        }

    def test_flips_every_amount(self, db_path):
        conversion_id = done_conversion(db_path)
        batch = stage(db_path, conversion_id, account=CHECKING, flip_signs=True)
        assert [r["amount"] for r in staged_rows(db_path, batch.batch_id)] == [
            "4.50", "1021.07", "-2450.00", "48.10", "12.34",
        ]

    def test_the_account_is_required_when_the_file_names_none(self, db_path):
        conversion_id = done_conversion(db_path)
        with pytest.raises(ConversionError, match="account"):
            stage(db_path, conversion_id, account="  ")
        assert row(db_path, conversion_id)["state"] == "done"

    def test_a_file_naming_its_accounts_keeps_them(self, db_path):
        text = sf.typed_tsv()
        result = model_result(text, sf.typed_layout(), delimiter="\t")
        with get_db(db_path) as conn:
            conversion_id = store.create_conversion(
                conn, filename="Activity.tsv", data=text.encode(), kind="delimited",
                result=result,
            )
        batch = stage(db_path, conversion_id, account="ignored")
        assert {r["account_name"] for r in staged_rows(db_path, batch.batch_id)} == set(
            sf.TYPED_ACCOUNTS
        )
        assert saved_layouts(db_path)[0]["account"] == ""

    def test_staging_twice_is_refused(self, db_path):
        conversion_id = done_conversion(db_path)
        stage(db_path, conversion_id, account=CHECKING)
        with pytest.raises(store.ConversionStateError, match="already staged"):
            stage(db_path, conversion_id, account=CHECKING)
        with get_db(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM money_import_batches").fetchone()[0] == 1

    def test_a_conversion_not_done_is_refused(self, db_path):
        conversion_id = pending_conversion(db_path)
        with pytest.raises(store.ConversionStateError, match="pending"):
            stage(db_path, conversion_id, account=CHECKING)

    def test_a_staged_conversion_cannot_be_deleted(self, db_path):
        conversion_id = done_conversion(db_path)
        stage(db_path, conversion_id, account=CHECKING)
        with get_db(db_path) as conn:
            with pytest.raises(store.ConversionStateError):
                store.delete_conversion(conn, conversion_id)


class TestRememberLayout:
    def test_a_model_layout_is_saved_with_the_label_and_account(self, db_path):
        conversion_id = done_conversion(db_path)
        stage(db_path, conversion_id, account=CHECKING, layout_label="My checking")
        [saved] = saved_layouts(db_path)
        assert (saved["label"], saved["account"]) == ("My checking", CHECKING)
        assert row(db_path, conversion_id)["layout_id"] == saved["id"]

    def test_the_label_defaults_to_the_models(self, db_path):
        stage(db_path, done_conversion(db_path), account=CHECKING)
        assert saved_layouts(db_path)[0]["label"] == LABEL

    def test_not_remembered_when_declined(self, db_path):
        stage(db_path, done_conversion(db_path), account=CHECKING, remember_layout=False)
        assert saved_layouts(db_path) == []

    def test_a_second_layout_for_the_same_header_replaces_the_first(self, db_path):
        stage(db_path, done_conversion(db_path), account=CHECKING)
        stage(db_path, done_conversion(db_path), account="Example Checking 0042 (joint)",
              layout_label="Joint")
        [saved] = saved_layouts(db_path)
        assert (saved["label"], saved["account"]) == ("Joint", "Example Checking 0042 (joint)")

    def test_a_flip_is_saved_into_the_layout(self, db_path, tmp_path):
        stage(db_path, done_conversion(db_path), account=CHECKING, flip_signs=True)
        with get_db(db_path) as conn:
            saved = store.get_layout(conn, saved_layouts(db_path)[0]["id"])
            assert json.loads(saved["layout_json"])["amount"]["negate"] is True
            path = sf.write(tmp_path / "c.csv", sf.checking_csv())
            result = convert.convert_deterministic(conn, path, "delimited")
        assert format(result.rows[0].amount, "f") == "4.50"

    def test_a_flip_on_a_saved_layout_conversion_updates_it(self, db_path, tmp_path):
        stage(db_path, done_conversion(db_path), account=CHECKING)
        path = sf.write(tmp_path / "c.csv", sf.checking_csv())
        with get_db(db_path) as conn:
            result = convert.convert_deterministic(conn, path, "delimited")
            conversion_id = store.create_conversion(
                conn, filename="c.csv", data=path.read_bytes(), kind="delimited", result=result,
            )
        stage(db_path, conversion_id, account=CHECKING, flip_signs=True)
        with get_db(db_path) as conn:
            saved = store.get_layout(conn, result.layout_id)
        assert json.loads(saved["layout_json"])["amount"]["negate"] is True
        assert len(saved_layouts(db_path)) == 1


class TestLayoutRows:
    def test_update_and_delete(self, db_path):
        stage(db_path, done_conversion(db_path), account=CHECKING)
        layout_id = saved_layouts(db_path)[0]["id"]
        with get_db(db_path) as conn:
            store.update_layout(conn, layout_id, label="Renamed", account="Other 0042")
        assert {k: saved_layouts(db_path)[0][k] for k in ("label", "account")} == {
            "label": "Renamed", "account": "Other 0042",
        }
        with get_db(db_path) as conn:
            store.delete_layout(conn, layout_id)
            with pytest.raises(store.LayoutNotFound):
                store.delete_layout(conn, layout_id)
            with pytest.raises(store.LayoutNotFound):
                store.update_layout(conn, layout_id, label="x")
        assert saved_layouts(db_path) == []

    def test_a_label_must_be_one_line(self, db_path):
        stage(db_path, done_conversion(db_path), account=CHECKING)
        layout_id = saved_layouts(db_path)[0]["id"]
        with get_db(db_path) as conn:
            with pytest.raises(ConversionError):
                store.update_layout(conn, layout_id, label="two\nlines")
            with pytest.raises(ConversionError):
                store.update_layout(conn, layout_id, label=" ")


# -----------------------------------------------------------------------------
# The sweep
# -----------------------------------------------------------------------------


def age(db_path, conversion_id, hours):
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    with get_db(db_path) as conn:
        conn.execute(
            "UPDATE money_import_conversions SET created_at = ? WHERE id = ?",
            (when.strftime("%Y-%m-%dT%H:%M:%SZ"), conversion_id),
        )


class TestSweep:
    def test_removes_unstaged_conversions_older_than_a_day(self, db_path):
        old_pending = pending_conversion(db_path)
        old_done = done_conversion(db_path)
        old_staged = done_conversion(db_path)
        fresh = done_conversion(db_path)
        stage(db_path, old_staged, account=CHECKING)
        for conversion_id in (old_pending, old_done, old_staged):
            age(db_path, conversion_id, 25)
        with get_db(db_path) as conn:
            assert store.sweep_stale_conversions(conn) == 2
            left = {r[0] for r in conn.execute("SELECT id FROM money_import_conversions")}
        assert left == {old_staged, fresh}

    def test_discarding_the_batch_takes_its_conversion(self, db_path):
        conversion_id = done_conversion(db_path)
        batch = stage(db_path, conversion_id, account=CHECKING)
        with get_db(db_path) as conn:
            intake.discard_staged(conn, batch.batch_id)
            count = conn.execute("SELECT COUNT(*) FROM money_import_conversions").fetchone()[0]
        assert count == 0

    def test_the_batch_sweep_takes_its_conversion(self, db_path):
        conversion_id = done_conversion(db_path)
        batch = stage(db_path, conversion_id, account=CHECKING)
        later = datetime.now(timezone.utc) + timedelta(hours=25)
        with get_db(db_path) as conn:
            assert intake.sweep_stale_batches(conn, now=later) == 1
            assert store.sweep_stale_conversions(conn, now=later) == 0
            count = conn.execute("SELECT COUNT(*) FROM money_import_conversions").fetchone()[0]
        assert count == 0
        assert batch.batch_id

    def test_run_scheduled_sweeps_stale_conversions(self, db_path, tmp_path):
        from click.testing import CliRunner

        from istota.money.cli import Context, UserContext, cli

        age(db_path, done_conversion(db_path), 30)
        ledger = tmp_path / "main.beancount"
        ledger.write_text("")
        obj = Context()
        obj.users["default"] = UserContext(
            data_dir=tmp_path, ledgers=[{"name": "main", "path": ledger}], db_path=db_path,
        )
        obj.activate_user("default")
        result = CliRunner().invoke(cli, ["-u", "default", "run-scheduled"], obj=obj)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["import_staging_swept"] == 1
        with get_db(db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM money_import_conversions").fetchone()[0] == 0
