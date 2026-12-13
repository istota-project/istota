"""An XLSX statement read as delimited text, for the layout path.

The first worksheet is read with `openpyxl` in read-only mode, every cell
rendered as a string, and written out as comma-separated text, one sheet row
per line, so `layouts` and `transcribe` read it as they read a CSV. The
`TextFile` is marked `sheet`: its delimiter is ours, not the file's, so the
model's layout cannot change it, and its header signature is kept apart from
a CSV export with the same header, whose cells are written differently.

The workbook is somebody else's zip, so it is checked before `openpyxl`
opens it: a bounded member count and declared size (`zipfile` never inflates
a member past its declared size), and no DTD in any part, since no XLSX
part has one and an entity definition is the only way XML expands. Reading
then stops at `MAX_COLUMNS` columns, at a row past the converter's row cap,
and at `MAX_TEXT_CHARS` characters of output, which bounds a shared string
repeated across many cells. A file that does not read raises
`ConversionError` naming the exception's type, never a cell.
"""

from __future__ import annotations

import csv
import io
import math
import zipfile
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from . import layouts
from .result import ConversionError

WORKBOOK_PART = "xl/workbook.xml"
MAX_MEMBERS = 1_000
MAX_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_COLUMNS = 64
# Blank rows and lines above the header count toward a sheet's rows but not
# toward the converter's data rows, so the sheet gets some room past the cap.
MAX_SHEET_ROWS = layouts.MAX_CONVERTED_ROWS + 1_000
MAX_TEXT_CHARS = 25 * 1024 * 1024

UNREADABLE_SHEET = "This spreadsheet could not be read: save it again as .xlsx, or export the statement as CSV"
NO_TABLE = "The spreadsheet's first sheet holds no table"
TOO_LARGE = "This spreadsheet is too large to read; export the statement as CSV"

_DTD_MARKERS = tuple(
    marker.encode(encoding)
    for marker in ("<!DOCTYPE", "<!ENTITY")
    for encoding in ("ascii", "utf-16-le", "utf-16-be")
)
_OVERLAP = max(len(marker) for marker in _DTD_MARKERS)
_CHUNK = 1024 * 1024


def detect_xlsx(data: bytes) -> bool:
    """A zip whose members include the workbook part."""
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return WORKBOOK_PART in archive.namelist()
    except (zipfile.BadZipFile, OSError, ValueError, EOFError):
        return False


def _has_dtd(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bool:
    tail = b""
    with archive.open(member) as part:  # binary: a zip member is bytes; ZipFile.open refuses "rb"
        while chunk := part.read(_CHUNK):
            window = tail + chunk
            if any(marker in window for marker in _DTD_MARKERS):
                return True
            tail = window[-_OVERLAP:]
    return False


def _check_archive(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > MAX_MEMBERS:
                raise ConversionError(TOO_LARGE, reason="xlsx_too_large")
            if sum(member.file_size for member in members) > MAX_UNCOMPRESSED_BYTES:
                raise ConversionError(TOO_LARGE, reason="xlsx_too_large")
            # Every member, not only `.xml` names: the workbook's relationships
            # decide which part is a sheet, whatever its name.
            for member in members:
                if _has_dtd(archive, member):
                    raise ConversionError(UNREADABLE_SHEET, reason="xlsx_unreadable")
    except ConversionError:
        raise
    except Exception as exc:  # noqa: BLE001 - any failure of an untrusted zip is unreadable
        raise ConversionError(
            f"{UNREADABLE_SHEET} ({type(exc).__name__})", reason="xlsx_unreadable",
        ) from exc


def cell_text(value) -> str:
    """One cell as text: a date as `YYYY-MM-DD` (its time dropped), a number
    in plain decimal notation, never an exponent."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return str(value)
        text = format(Decimal(repr(value)), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"
    # A line break in a cell would make the CSV record span lines, and a
    # parse error's line number would no longer be the sheet's row.
    return " ".join(str(value).splitlines())


def _sheet_rows(data: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    rows: list[list[str]] = []
    chars = 0
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        if not workbook.worksheets:
            raise ConversionError(NO_TABLE, reason="xlsx_no_table")
        sheet = workbook.worksheets[0]
        for number, values in enumerate(sheet.iter_rows(
            min_row=1, max_row=MAX_SHEET_ROWS + 1, max_col=MAX_COLUMNS, values_only=True,
        ), 1):
            cells = [cell_text(value) for value in values]
            if number > MAX_SHEET_ROWS:
                if any(cells):
                    raise ConversionError(
                        f"This file has more than {layouts.MAX_CONVERTED_ROWS:,} rows; "
                        "split it into smaller files",
                        reason="too_many_rows",
                    )
                break
            chars += sum(len(cell) for cell in cells)
            if chars > MAX_TEXT_CHARS:
                raise ConversionError(TOO_LARGE, reason="xlsx_too_large")
            rows.append(cells)
    finally:
        workbook.close()
    while rows and not any(rows[-1]):
        rows.pop()
    # Every row at the sheet's used width, as a spreadsheet's own CSV export
    # writes it: the header guess compares a row's width with the rows after it.
    width = max((_used_width(cells) for cells in rows), default=0)
    return [cells[:width] + [""] * (width - len(cells)) for cells in rows]


def _used_width(cells: list[str]) -> int:
    for index in range(len(cells), 0, -1):
        if cells[index - 1]:
            return index
    return 0


def read_xlsx(data: bytes) -> layouts.TextFile:
    """The first worksheet as comma-separated text. Raises `ConversionError`."""
    _check_archive(data)
    try:
        rows = _sheet_rows(data)
    except ConversionError:
        raise
    except Exception as exc:  # noqa: BLE001 - openpyxl raises many types on a bad file
        raise ConversionError(
            f"{UNREADABLE_SHEET} ({type(exc).__name__})", reason="xlsx_unreadable",
        ) from exc
    if not rows or len(rows[0]) < 2:
        raise ConversionError(NO_TABLE, reason="xlsx_no_table")
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for cells in rows:
        writer.writerow(cells)
    return layouts.TextFile(
        encoding="utf-8-sig", delimiter=",", text=out.getvalue(), sheet=True,
    )
