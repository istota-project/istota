"""`lib/pdf_text`: the one caller of `pdftotext`.

The default suite runs a stand-in `pdftotext` script (`tests/support/pdf_files`)
so the subprocess, its arguments, its exit status and its timeout are real.
The tests against poppler itself are marked `linux` and skip where the binary
is absent.
"""

from __future__ import annotations

import shutil

import pytest

from istota.lib import pdf_text

from .support.pdf_files import fake_pdftotext, text_pdf


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "statement.pdf"
    path.write_bytes(b"%PDF-1.4\n")
    return path


class TestTheBinary:
    def test_a_missing_binary_answers_none(self, pdf, monkeypatch):
        monkeypatch.setattr(pdf_text.shutil, "which", lambda name: None)
        assert pdf_text.pdftotext(pdf) is None
        assert pdf_text.extract(pdf).error == pdf_text.MISSING

    def test_the_whole_document_is_read_with_layout(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, 'printf "%s|" "$@"')
        assert pdf_text.pdftotext(pdf) == f"-layout|{pdf}|-|"

    def test_a_page_range_is_passed_on(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, 'printf "%s|" "$@"')
        assert pdf_text.pdftotext(pdf, first=2, last=5) == f"-layout|-f|2|-l|5|{pdf}|-|"

    def test_text_comes_back_as_written(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, r"printf 'page one\fpage two\f'")
        result = pdf_text.extract(pdf)
        assert result.error == ""
        assert result.text == "page one\fpage two\f"


class TestFailures:
    @pytest.mark.parametrize("body", [
        'echo "Command Line Error: Incorrect password" >&2; exit 1',
        "exit 3",
    ])
    def test_a_protected_pdf_says_so(self, pdf, tmp_path, monkeypatch, body):
        fake_pdftotext(tmp_path, monkeypatch, body)
        result = pdf_text.extract(pdf)
        assert result.error == pdf_text.PROTECTED
        assert result.text is None
        assert pdf_text.pdftotext(pdf) is None

    def test_any_other_failure_is_a_failure(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, 'echo "Syntax Error: broken" >&2; exit 1')
        assert pdf_text.extract(pdf).error == pdf_text.FAILED

    def test_a_call_past_its_timeout_is_stopped(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, "exec sleep 5")
        result = pdf_text.extract(pdf, timeout=0.3)
        assert result.error == pdf_text.TIMEOUT
        assert result.text is None


@pytest.mark.linux
@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="poppler-utils not installed")
class TestPoppler:
    def test_a_two_page_pdf_reads_page_by_page(self, tmp_path):
        path = text_pdf(tmp_path / "two.pdf", [
            ["Example Bank statement", "Page one line"],
            ["Riverside Coffee 4.50", "Page two line"],
        ])
        whole = pdf_text.pdftotext(path)
        assert whole is not None
        pages = whole.split("\f")
        assert "Page one line" in pages[0]
        assert "Page two line" in pages[1]

        second = pdf_text.pdftotext(path, first=2, last=2)
        assert "Page two line" in second
        assert "Page one line" not in second

    def test_a_file_that_is_not_a_pdf_fails(self, tmp_path):
        path = tmp_path / "not.pdf"
        path.write_bytes(b"not a pdf at all")
        assert pdf_text.extract(path).error == pdf_text.FAILED
