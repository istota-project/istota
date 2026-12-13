"""XLSX statements: the first sheet read into delimited rows for the layout
path, by a saved layout in the web process and by the model on the daemon.

Workbooks are built in the test with `openpyxl` (`statement_files.checking_xlsx`);
every bank, merchant, account and figure is invented.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from istota.money import config_store
from istota.money.core.conversion import convert, layouts, store, transcribe, xlsx
from istota.money.core.conversion.result import ConversionError
from istota.money.db import get_db, init_db

from . import statement_files as sf
from .test_conversion_transcribe import Canned, layout_reply

CHECKING = "Example Checking 0042"


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "money.db"
    config_store.init_db(path)
    init_db(path)
    return path


def rewrite(data: bytes, replace: dict[str, bytes]) -> bytes:
    """The workbook with some members' bytes replaced."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(out, "w") as target:
        for member in source.infolist():
            body = replace.get(member.filename, source.read(member))
            target.writestr(member.filename, body)
    return out.getvalue()


def records(text_file: layouts.TextFile) -> list[list[str]]:
    return [cells for _line, cells in layouts.read_records(text_file.text, text_file.delimiter)]


class TestClassify:
    def test_a_workbook_is_xlsx_whatever_its_name(self, tmp_path):
        path = tmp_path / "export.csv"
        path.write_bytes(sf.checking_xlsx())
        assert convert.classify_file(path) == convert.XLSX

    def test_a_zip_with_no_workbook_part_is_unknown(self, tmp_path):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("word/document.xml", "<w:document/>")
        path = tmp_path / "statement.xlsx"
        path.write_bytes(out.getvalue())
        assert convert.classify_file(path) == convert.UNKNOWN


class TestReadingTheSheet:
    def test_cells_are_written_as_text_one_sheet_row_per_line(self):
        text_file = xlsx.read_xlsx(sf.checking_xlsx())
        assert text_file.sheet and text_file.delimiter == ","
        rows = records(text_file)
        assert rows[0] == ["Example Bank", "", "", ""]
        assert rows[2] == ["", "", "", ""]
        assert rows[3] == sf.CHECKING_HEADER
        assert rows[4] == ["2026-11-02", "Riverside Coffee 123", "-4.5", "1195.5"]
        assert rows[5][2] == "-1021.07"
        assert len(rows) == 9

    def test_only_the_first_sheet_is_read(self):
        data = sf.checking_xlsx(before=[["Read me first", "please"]])
        assert records(xlsx.read_xlsx(data)) == [["Read me first", "please"]]

    def test_a_line_break_in_a_cell_keeps_the_row_on_one_line(self):
        lines = sf.sample_lines()
        lines[0].description = "Riverside\nCoffee 123"
        text_file = xlsx.read_xlsx(sf.checking_xlsx(lines))
        assert text_file.text.splitlines()[4].startswith("2026-11-02,Riverside Coffee 123,")

    @pytest.mark.parametrize("value, text", [
        (1e20, "100000000000000000000"), (0.1, "0.1"), (12.0, "12"), (-0.5, "-0.5"),
        (7, "7"), (True, "TRUE"), (None, ""),
    ])
    def test_numbers_are_plain_decimals(self, value, text):
        assert xlsx.cell_text(value) == text

    def test_columns_past_the_cap_are_not_read(self):
        from openpyxl import Workbook

        workbook = Workbook()
        sheet = workbook.active
        sheet.append(["Date", "Amount"])
        sheet.cell(row=1, column=xlsx.MAX_COLUMNS + 5, value="Far away")
        sheet.append(["2026-11-02", 1.5])
        buffer = io.BytesIO()
        workbook.save(buffer)
        assert records(xlsx.read_xlsx(buffer.getvalue())) == [["Date", "Amount"], ["2026-11-02", "1.5"]]


class TestRefusals:
    def test_a_workbook_that_does_not_parse_is_refused_with_a_message(self):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("xl/workbook.xml", "not a workbook")
        assert xlsx.detect_xlsx(out.getvalue())
        with pytest.raises(ConversionError, match="This spreadsheet could not be read"):
            xlsx.read_xlsx(out.getvalue())

    def test_an_xml_part_with_a_dtd_is_refused_before_openpyxl_reads_it(self):
        original = sf.checking_xlsx()
        part = "xl/worksheets/sheet1.xml"
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            sheet = archive.read(part)
        dtd = (
            b'<!DOCTYPE worksheet [<!ENTITY a "aaaaaaaaaa">'
            b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        )
        data = rewrite(original, {part: dtd + sheet})
        with pytest.raises(ConversionError, match="This spreadsheet could not be read"):
            xlsx.read_xlsx(data)

    def test_a_dtd_split_across_read_chunks_is_still_found(self, monkeypatch):
        monkeypatch.setattr(xlsx, "_CHUNK", 7)
        original = sf.checking_xlsx()
        part = "xl/styles.xml"
        with zipfile.ZipFile(io.BytesIO(original)) as archive:
            styles = archive.read(part)
        data = rewrite(original, {part: b"<!DOCTYPE styleSheet>" + styles})
        with pytest.raises(ConversionError, match="This spreadsheet could not be read"):
            xlsx.read_xlsx(data)

    def test_a_workbook_inflating_past_the_cap_is_refused(self, monkeypatch):
        monkeypatch.setattr(xlsx, "MAX_UNCOMPRESSED_BYTES", 1024)
        with pytest.raises(ConversionError, match="too large"):
            xlsx.read_xlsx(sf.checking_xlsx())

    def test_text_past_the_cap_is_refused(self, monkeypatch):
        monkeypatch.setattr(xlsx, "MAX_TEXT_CHARS", 60)
        with pytest.raises(ConversionError, match="too large"):
            xlsx.read_xlsx(sf.checking_xlsx())

    def test_rows_past_the_cap_are_refused(self, monkeypatch):
        monkeypatch.setattr(xlsx, "MAX_SHEET_ROWS", 6)
        with pytest.raises(ConversionError, match="more than"):
            xlsx.read_xlsx(sf.checking_xlsx())

    def test_a_sheet_with_one_column_holds_no_table(self):
        from openpyxl import Workbook

        workbook = Workbook()
        workbook.active.append(["Just a note"])
        buffer = io.BytesIO()
        workbook.save(buffer)
        with pytest.raises(ConversionError, match="holds no table"):
            xlsx.read_xlsx(buffer.getvalue())

    def test_a_bad_workbook_is_refused_on_the_web_path(self, db_path, tmp_path):
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as archive:
            archive.writestr("xl/workbook.xml", "not a workbook")
        path = tmp_path / "statement.xlsx"
        path.write_bytes(out.getvalue())
        with get_db(db_path) as conn, pytest.raises(ConversionError):
            convert.convert_deterministic(conn, path, convert.classify_file(path))


class TestWithTheModel:
    def test_the_model_writes_a_layout_and_code_reads_every_row(self):
        completer = Canned(layout_reply(sf.xlsx_layout(), hint="Example Bank ...0042"))
        result = convert.convert_with_model(sf.checking_xlsx(), convert.XLSX, completer)
        assert result.method == "model_layout"
        assert [str(row.amount) for row in result.rows] == [
            "-4.50", "-1021.07", "2450.00", "-48.10", "-12.34",
        ]
        assert result.rows[0].date.isoformat() == "2026-11-02"
        assert result.checks["balance_check"] == "consistent"
        assert result.account_hint == "Example Bank ...0042"
        assert result.signature == layouts.signature("xlsx", sf.CHECKING_HEADER)
        assert result.signature != layouts.signature(",", sf.CHECKING_HEADER)
        (prompt,) = completer.prompts
        assert "spreadsheet's first sheet" in prompt
        assert '"Riverside Coffee 123"' in prompt

    def test_the_delimiter_stays_a_comma_whatever_the_model_says(self):
        completer = Canned(layout_reply(sf.xlsx_layout(delimiter=";")))
        result = convert.convert_with_model(sf.checking_xlsx(), convert.XLSX, completer)
        assert json.loads(result.layout_json)["delimiter"] == ","
        assert len(result.rows) == 5

    def test_an_unreadable_workbook_makes_no_call(self):
        completer = Canned()
        with pytest.raises(ConversionError, match="This spreadsheet could not be read"):
            convert.convert_with_model(b"PK\x03\x04broken", convert.XLSX, completer)
        assert completer.prompts == []


class TestSavedLayout:
    def save(self, db_path, signature_delimiter="xlsx"):
        layout = layouts.validate_layout(sf.xlsx_layout(), sf.CHECKING_HEADER)
        with get_db(db_path) as conn:
            return store.save_layout(
                conn, signature=layouts.signature(signature_delimiter, sf.CHECKING_HEADER),
                label="Example Bank checking XLSX", layout=layout, account=CHECKING,
            )

    def convert(self, db_path, path):
        with get_db(db_path) as conn:
            return convert.convert_deterministic(conn, path, convert.classify_file(path))

    def test_a_saved_layout_reads_the_next_workbook_with_no_model(self, db_path, tmp_path):
        layout_id = self.save(db_path)
        path = tmp_path / "December.xlsx"
        path.write_bytes(sf.checking_xlsx(title=("Example Bank statement",)))
        result = self.convert(db_path, path)
        assert (result.method, result.layout_id, result.account_hint) == (
            "layout", layout_id, CHECKING,
        )
        assert json.loads(result.layout_json)["header_line"] == 2
        assert len(result.rows) == 5

    def test_a_workbook_layout_is_not_a_csv_layout(self, db_path, tmp_path):
        self.save(db_path)
        path = sf.write(tmp_path / "c.csv", sf.checking_csv())
        assert self.convert(db_path, path) is None

    def test_a_csv_layout_is_not_a_workbook_layout(self, db_path, tmp_path):
        self.save(db_path, signature_delimiter=",")
        path = tmp_path / "December.xlsx"
        path.write_bytes(sf.checking_xlsx())
        assert self.convert(db_path, path) is None

    def test_no_saved_layout_needs_the_model(self, db_path, tmp_path):
        path = tmp_path / "December.xlsx"
        path.write_bytes(sf.checking_xlsx())
        assert self.convert(db_path, path) is None


def test_the_prompt_for_a_csv_still_names_its_delimiter():
    text_file = layouts.sniff_text(sf.checking_csv().encode())
    assert "Detected delimiter: comma." in transcribe.layout_prompt(text_file, 4)
