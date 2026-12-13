"""`pdftotext` (poppler-utils), the one place the binary is run.

`extract` runs `pdftotext -layout` over a file, or a page range of it, with a
hard timeout, and says why it got no text: the binary is missing, the call
ran out of time, the PDF is password-protected, or poppler could not read it.
`pdftotext` is the same call answering the text or None, for a caller that
only falls back. Poppler ends every page with a form feed, so a caller wanting
pages splits on `"\\f"`.

The callers: health's three extractors (`ocr.py`, `encounter_ocr.py`,
`immunization_ocr.py`), which keep their own `health_pdftotext_missing` log
line, and money's statement conversion (`money/core/conversion/pdf_text.py`).
Nothing here logs: the path names a user's file, and poppler's stderr can
quote the document. stdlib-only leaf, imports nothing from istota.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

MISSING = "missing"
TIMEOUT = "timeout"
PROTECTED = "protected"
FAILED = "failed"

DEFAULT_TIMEOUT = 30.0
# pdftotext's exit status for "error related to PDF permissions".
_PERMISSIONS_EXIT = 3


@dataclass(frozen=True)
class PdfText:
    """The text, or None with `error` set to one of the codes above."""
    text: str | None
    error: str = ""


def extract(
    path: Path | str, *, first: int | None = None, last: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> PdfText:
    """Run `pdftotext -layout` over `path`, pages `first` to `last` (1-based,
    either may be left out). Never raises."""
    binary = shutil.which("pdftotext")
    if not binary:
        return PdfText(None, MISSING)
    argv = [binary, "-layout"]
    if first is not None:
        argv += ["-f", str(int(first))]
    if last is not None:
        argv += ["-l", str(int(last))]
    argv += [str(path), "-"]
    try:
        out = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return PdfText(None, TIMEOUT)
    except OSError:
        return PdfText(None, FAILED)
    if out.returncode != 0:
        if out.returncode == _PERMISSIONS_EXIT or "password" in (out.stderr or "").lower():
            return PdfText(None, PROTECTED)
        return PdfText(None, FAILED)
    return PdfText(out.stdout)


def pdftotext(
    path: Path | str, *, first: int | None = None, last: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> str | None:
    """The text `extract` reads, or None for any failure."""
    return extract(path, first=first, last=last, timeout=timeout).text
