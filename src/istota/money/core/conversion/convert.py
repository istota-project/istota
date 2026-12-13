"""Where a dropped file goes, and the conversions that need no model.

`classify_file` names a file's kind: `native` (a source `intake.stage_file`
reads as it is), `pdf`, `ofx`, `xlsx`, `delimited` or `unknown`.
`convert_deterministic` converts what code alone can: an OFX or QFX
statement, and a delimited file or XLSX workbook whose header signature has a
saved layout. It answers None when the file needs the model, and raises
`ConversionError` for a file nothing can read. `convert_with_model` is the
daemon's half for such a file (`money/convert_requests.py`): for a delimited
file or a workbook the model writes a layout and code reads the rows with it;
for a PDF the model transcribes rows from the page text and code checks each
against its page (`transcribe.check_rows`). A workbook's first sheet becomes
delimited text (`xlsx.read_xlsx`) before either path sees it.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable

from istota.money.core import intake
from istota.money.core.importers import detect_source, ofx

from . import layouts, pdf_text, store, transcribe, xlsx
from .result import ConversionError, ConvertResult, failed_share

NATIVE = "native"
OFX = "ofx"
PDF = "pdf"
DELIMITED = "delimited"
XLSX = "xlsx"
UNKNOWN = "unknown"

UNREADABLE = "Not a file Istota can read: export the statement as CSV, XLSX, OFX or PDF."
NO_TRANSACTIONS = "No transactions found in the file"
NONE_GROUNDED = (
    "None of the transactions read from this PDF could be found on its pages. "
    "Export the statement as CSV or OFX instead."
)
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
    if xlsx.detect_xlsx(data):
        return XLSX
    if ofx.detect_ofx(path):
        return OFX
    if layouts.sniff_text(data) is not None:
        return DELIMITED
    return UNKNOWN


def require_transactions(result: ConvertResult) -> None:
    """Refuse a conversion with no rows, or only zero amounts. With no rows and
    some errors, the first error says why."""
    if not result.rows and result.errors:
        raise ConversionError(
            f"No transactions could be read: {result.errors[0].message}",
            reason="no_transactions",
        )
    if not result.rows or all(not row.amount for row in result.rows):
        raise ConversionError(NO_TRANSACTIONS, reason="no_transactions")


def _saved_layout(
    conn: sqlite3.Connection, text_file: layouts.TextFile,
) -> tuple[dict, layouts.Layout] | None:
    """The saved layout for this file's header, set to where the header is now.

    The detected delimiter is tried first, then the others, since the model
    may have read the file with a delimiter `csv.Sniffer` did not pick. A
    spreadsheet's delimiter is fixed, so it alone is tried.
    """
    candidates = [text_file.delimiter]
    if not text_file.sheet:
        candidates += [d for d in layouts.DELIMITERS if d != text_file.delimiter]
    for delimiter in candidates:
        try:
            head = layouts.read_records(text_file.text, delimiter, layouts.HEAD_RECORDS)
        except ConversionError:
            continue
        records = [cells for _line, cells in head]
        found = _saved_at_any_line(conn, text_file, delimiter, records)
        if found is None:
            continue
        saved, header_line = found
        header = records[header_line - 1]
        try:
            layout = layouts.validate_layout(json.loads(saved["layout_json"]), header)
        except (ValueError, TypeError):
            return None
        return saved, replace(
            layout, header_line=header_line, delimiter=delimiter, encoding=text_file.encoding,
        )
    return None


def _saved_at_any_line(
    conn: sqlite3.Connection, text_file: layouts.TextFile, delimiter: str,
    records: list[list[str]],
) -> tuple[dict, int] | None:
    """The saved layout and its 1-based header line, trying the guessed header
    first and then every other line a header can be on. A layout is saved
    under the model's header line, which the guess misses when a preamble row
    is as wide as the data."""
    guess = layouts.guess_header_line(records)
    lines = [guess] if guess is not None else []
    for index, cells in enumerate(records[:layouts.MAX_HEADER_LINE]):
        if index + 1 != guess and sum(1 for cell in cells if cell.strip()) >= 2:
            lines.append(index + 1)
    for line in lines:
        signature = layouts.file_signature(text_file, delimiter, records[line - 1])
        saved = store.find_layout(conn, signature)
        if saved is not None:
            return saved, line
    return None


def _text_file(data: bytes, kind: str) -> layouts.TextFile:
    if kind == XLSX:
        return xlsx.read_xlsx(data)
    text_file = layouts.sniff_text(data)
    if text_file is None:
        raise ConversionError(UNREADABLE, reason="unreadable")
    return text_file


def _convert_delimited(
    conn: sqlite3.Connection, text_file: layouts.TextFile,
) -> ConvertResult | None:
    found = _saved_layout(conn, text_file)
    if found is None:
        return None
    saved, layout = found
    try:
        result = layouts.apply_layout(text_file, layout)
    except layouts.LayoutError:
        return None
    if failed_share(result) > SAVED_LAYOUT_MAX_FAILED:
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
    if kind in (DELIMITED, XLSX):
        return _convert_delimited(conn, _text_file(_read(path), kind))
    if kind == OFX:
        result = ofx.parse_ofx(path)
        require_transactions(result)
        return result
    if kind == PDF:
        return None
    if kind == NATIVE:
        raise ValueError("a native file is staged as it is, not converted")
    raise ConversionError(UNREADABLE, reason="unreadable")


def _delimited_with_model(
    text_file: layouts.TextFile, completer: Callable[[str], str | None],
) -> ConvertResult:
    inferred = transcribe.infer_layout(text_file, completer)
    result = inferred.result
    require_transactions(result)
    result.method = "model_layout"
    result.layout_json = layouts.layout_to_json(inferred.layout)
    result.layout_id = None
    result.signature = inferred.signature
    result.label = inferred.label
    if not result.accounts_in_file:
        result.account_hint = inferred.account_hint or inferred.label
    return result


@dataclass(frozen=True)
class PdfSettings:
    """What a PDF conversion needs beyond the bytes: the daemon-private
    directory the bytes are written to for `pdftotext`, the page limit, and
    the user's `standard-csv` import accounts for the account hint."""
    staging: Path
    max_pages: int = pdf_text.DEFAULT_MAX_PAGES
    known_accounts: tuple[str, ...] = ()


@contextlib.contextmanager
def _staged_pdf(data: bytes, staging: Path):
    """`data` as a file in `staging`, removed when the block ends."""
    with tempfile.NamedTemporaryFile(
        dir=staging, prefix="statement-", suffix=".pdf", delete=False,
    ) as tmp:
        path = Path(tmp.name)
        try:
            tmp.write(data)
        except BaseException:
            tmp.close()
            path.unlink(missing_ok=True)
            raise
    try:
        yield path
    finally:
        with contextlib.suppress(OSError):
            path.unlink()


def _pdf_with_model(
    data: bytes, completer: Callable[[str], str | None], settings: PdfSettings,
) -> ConvertResult:
    with _staged_pdf(data, settings.staging) as path:
        pages = pdf_text.page_texts(path, max_pages=settings.max_pages)
    replies = [
        transcribe.transcribe_chunk(chunk, completer) for chunk in transcribe.chunk_pages(pages)
    ]
    result = transcribe.check_rows(replies, pages, known_accounts=settings.known_accounts)
    if not result.rows and result.checks.get("ungrounded"):
        raise ConversionError(NONE_GROUNDED, reason="pdf_ungrounded")
    require_transactions(result)
    return result


def convert_with_model(
    data: bytes, kind: str, completer: Callable[[str], str | None], *,
    pdf: PdfSettings | None = None,
) -> ConvertResult:
    """Convert an upload no saved layout or parser reads, with the model.

    `data` is the upload's bytes (`source_blob`). `completer` makes one model
    call per invocation and answers None on failure. A PDF needs `pdf`, whose
    staging directory the caller owns. Raises `ConversionError` with a
    message safe to show.
    """
    if kind in (DELIMITED, XLSX):
        return _delimited_with_model(_text_file(data, kind), completer)
    if kind == PDF:
        if pdf is None:
            raise ValueError("a PDF conversion needs PdfSettings")
        return _pdf_with_model(data, completer, pdf)
    raise ConversionError(UNREADABLE, reason="unreadable")
