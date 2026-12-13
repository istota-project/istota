"""Where a dropped file goes, and the conversions that need no model.

`classify_file` names a file's kind: `native` (a source `intake.stage_file`
reads as it is), `pdf`, `ofx`, `delimited` or `unknown`. `convert_deterministic`
converts what code alone can: an OFX or QFX statement, and a delimited file
whose header signature has a saved layout. It answers None when the file needs
the model, and raises `ConversionError` for a file nothing can read.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path

from istota.money.core import intake
from istota.money.core.importers import detect_source, ofx

from . import layouts, store
from .result import ConversionError, ConvertResult

NATIVE = "native"
OFX = "ofx"
PDF = "pdf"
DELIMITED = "delimited"
XLSX = "xlsx"
UNKNOWN = "unknown"

UNREADABLE = "Not a file Istota can read: export the statement as CSV, OFX or PDF."
NO_TRANSACTIONS = "No transactions found in the file"
# A saved layout under which more rows than this fail no longer fits the
# file (the same header, cells in another format): the file goes to the model.
SAVED_LAYOUT_MAX_FAILED = 0.2

_HEAD_BYTES = 8 * 1024


def _read(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise ConversionError(f"Cannot read the file ({type(exc).__name__})") from exc


def classify_file(path: Path | str) -> str:
    """The file's kind, from its content and never its name."""
    path = Path(path)
    data = _read(path)
    if detect_source(path) in intake.INTAKE_SOURCES:
        return NATIVE
    if data[:_HEAD_BYTES].startswith(b"%PDF-"):
        return PDF
    if ofx.detect_ofx(path):
        return OFX
    if layouts.sniff_text(data) is not None:
        return DELIMITED
    return UNKNOWN


def require_transactions(result: ConvertResult) -> None:
    """Refuse a conversion with no rows, or only zero amounts. With no rows and
    some errors, the first error says why."""
    if not result.rows and result.errors:
        raise ConversionError(f"No transactions could be read: {result.errors[0].message}")
    if not result.rows or all(not row.amount for row in result.rows):
        raise ConversionError(NO_TRANSACTIONS)


def _failed_share(result: ConvertResult) -> float:
    failed = len({error.line for error in result.errors})
    total = failed + len(result.rows)
    return failed / total if total else 0.0


def _saved_layout(
    conn: sqlite3.Connection, text_file: layouts.TextFile,
) -> tuple[dict, layouts.Layout] | None:
    """The saved layout for this file's header, set to where the header is now.

    The detected delimiter is tried first, then the others, since the model
    may have read the file with a delimiter `csv.Sniffer` did not pick.
    """
    candidates = [text_file.delimiter] + [
        d for d in layouts.DELIMITERS if d != text_file.delimiter
    ]
    for delimiter in candidates:
        try:
            head = layouts.read_records(text_file.text, delimiter, layouts.HEAD_RECORDS)
        except ConversionError:
            continue
        records = [cells for _line, cells in head]
        header_line = layouts.guess_header_line(records)
        if header_line is None:
            continue
        header = records[header_line - 1]
        saved = store.find_layout(conn, layouts.signature(delimiter, header))
        if saved is None:
            continue
        try:
            layout = layouts.validate_layout(json.loads(saved["layout_json"]), header)
        except (ValueError, TypeError):
            return None
        return saved, replace(
            layout, header_line=header_line, delimiter=delimiter, encoding=text_file.encoding,
        )
    return None


def _convert_delimited(conn: sqlite3.Connection, path: Path) -> ConvertResult | None:
    text_file = layouts.sniff_text(_read(path))
    if text_file is None:
        raise ConversionError(UNREADABLE)
    found = _saved_layout(conn, text_file)
    if found is None:
        return None
    saved, layout = found
    try:
        result = layouts.apply_layout(text_file, layout)
    except layouts.LayoutError:
        return None
    if _failed_share(result) > SAVED_LAYOUT_MAX_FAILED:
        return None
    require_transactions(result)
    store.touch_layout(conn, saved["id"])
    result.method = "layout"
    result.layout_id = saved["id"]
    result.layout_json = layouts.layout_to_json(layout)
    result.signature = saved["signature"]
    result.label = saved["label"]
    result.account_hint = saved["account"]
    return result


def convert_deterministic(
    conn: sqlite3.Connection | None, path: Path | str, kind: str,
) -> ConvertResult | None:
    """Convert with code alone, or None when the file needs the model."""
    path = Path(path)
    if kind == DELIMITED:
        return _convert_delimited(conn, path)
    if kind == OFX:
        result = ofx.parse_ofx(path)
        require_transactions(result)
        return result
    if kind in (PDF, XLSX):
        return None
    if kind == NATIVE:
        raise ValueError("a native file is staged as it is, not converted")
    raise ConversionError(UNREADABLE)
