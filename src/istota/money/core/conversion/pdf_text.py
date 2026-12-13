"""A PDF statement's text, page by page, and the refusals before any model call.

`page_texts` runs `pdftotext -layout` once over pages 1 to `max_pages + 1`
(`lib/pdf_text`), with a hard timeout, and splits poppler's output on the form
feed that ends each page. Reading one page past the limit is what tells a
statement at the limit from a longer one without reading all of a long file.
A PDF over the limit, one with too little text to be anything but a scan, a
password-protected one, one poppler cannot read, and a missing binary are
each refused with a message safe to show. The path is a file in the daemon's
private staging directory (`convert.convert_with_model`).
"""

from __future__ import annotations

from pathlib import Path

from istota.lib import pdf_text as lib_pdf_text

from .result import ConversionError

DEFAULT_MAX_PAGES = 30
CALL_TIMEOUT_SECONDS = 30.0
# Under this many non-space characters a page, on average, the PDF is a scan.
MIN_CHARS_PER_PAGE = 200

NO_TEXT_LAYER = (
    "This PDF has no text layer (it looks scanned). Export the statement as "
    "CSV, OFX or a downloaded PDF instead."
)
PASSWORD_PROTECTED = "This PDF is password-protected. Save an unprotected copy first."
UNREADABLE_PDF = "This PDF could not be read. Export the statement as CSV or OFX instead."
NO_PDFTOTEXT = "PDF statements cannot be read on this server (pdftotext is not installed)."
TOO_SLOW = "Reading this PDF took too long. Export the statement as CSV or OFX instead."


def too_many_pages(max_pages: int) -> str:
    return f"This PDF has more than {max_pages} pages, the most a statement may have."


def split_pages(text: str) -> list[str]:
    """Poppler's output as one string per page. Every page ends in a form
    feed, so the piece after the last one is not a page."""
    pages = text.split("\f")
    if pages and not pages[-1].strip():
        pages.pop()
    return pages


def _non_space(text: str) -> int:
    return sum(1 for char in text if not char.isspace())


def page_texts(
    path: Path | str, *, max_pages: int = DEFAULT_MAX_PAGES,
    timeout: float = CALL_TIMEOUT_SECONDS,
) -> list[str]:
    """The text of each page of the PDF at `path`. Raises `ConversionError`."""
    read = lib_pdf_text.extract(path, first=1, last=max_pages + 1, timeout=timeout)
    if read.error == lib_pdf_text.MISSING:
        raise ConversionError(NO_PDFTOTEXT, reason="pdftotext_missing")
    if read.error == lib_pdf_text.TIMEOUT:
        raise ConversionError(TOO_SLOW, reason="pdf_timeout")
    if read.error == lib_pdf_text.PROTECTED:
        raise ConversionError(PASSWORD_PROTECTED, reason="pdf_protected")
    if read.text is None:
        raise ConversionError(UNREADABLE_PDF, reason="pdf_unreadable")
    pages = split_pages(read.text)
    if len(pages) > max_pages:
        raise ConversionError(too_many_pages(max_pages), reason="pdf_too_many_pages")
    if not pages or sum(_non_space(page) for page in pages) < MIN_CHARS_PER_PAGE * len(pages):
        raise ConversionError(NO_TEXT_LAYER, reason="pdf_no_text")
    return pages
