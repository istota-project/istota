"""A PDF statement's page texts, and the refusals before any model call.

A stand-in `pdftotext` (`tests/support/pdf_files`) answers what poppler would
print: each page's text followed by a form feed. The tests against poppler
itself are marked `linux` and skip where the binary is absent. Banks,
merchants and figures are invented.
"""

from __future__ import annotations

import shutil

import pytest

from istota.money.core.conversion import pdf_text
from istota.money.core.conversion.result import ConversionError

from ..support.pdf_files import fake_pdftotext, text_pdf
from . import statement_files as sf


def _install(tmp_path, monkeypatch, pages: list[str], *, exit_code: int = 0) -> tuple:
    out = tmp_path / "pdftotext-out.txt"
    out.write_text("".join(page + "\f" for page in pages))
    argv = tmp_path / "pdftotext-argv.txt"
    fake_pdftotext(
        tmp_path, monkeypatch,
        f'printf "%s\\n" "$@" > "{argv}"\ncat "{out}"\nexit {exit_code}',
    )
    return argv


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "statement.pdf"
    path.write_bytes(b"%PDF-1.4\n")
    return path


class TestPageTexts:
    def test_pages_come_back_one_string_each(self, pdf, tmp_path, monkeypatch):
        pages = sf.card_statement_pages()
        _install(tmp_path, monkeypatch, pages)
        assert pdf_text.page_texts(pdf, max_pages=30) == pages

    def test_one_call_reads_one_page_past_the_limit(self, pdf, tmp_path, monkeypatch):
        argv = _install(tmp_path, monkeypatch, sf.card_statement_pages())
        pdf_text.page_texts(pdf, max_pages=4)
        assert argv.read_text().split("\n")[:5] == ["-layout", "-f", "1", "-l", "5"]

    def test_a_blank_page_keeps_its_place(self, pdf, tmp_path, monkeypatch):
        first, second = sf.card_statement_pages()[:2]
        _install(tmp_path, monkeypatch, [first, "", second])
        assert pdf_text.page_texts(pdf, max_pages=30) == [first, "", second]

    def test_more_pages_than_the_limit_are_refused(self, pdf, tmp_path, monkeypatch):
        _install(tmp_path, monkeypatch, sf.card_statement_pages() * 2)
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=3)
        assert raised.value.reason == "pdf_too_many_pages"
        assert "3 pages" in str(raised.value)

    def test_a_pdf_with_no_text_layer_is_refused(self, pdf, tmp_path, monkeypatch):
        _install(tmp_path, monkeypatch, ["Page 1 of 2", "  ", "Page 2 of 2"])
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=30)
        assert raised.value.reason == "pdf_no_text"
        assert str(raised.value) == pdf_text.NO_TEXT_LAYER

    def test_a_password_protected_pdf_says_so(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(
            tmp_path, monkeypatch,
            'echo "Command Line Error: Incorrect password" >&2; exit 1',
        )
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=30)
        assert str(raised.value) == pdf_text.PASSWORD_PROTECTED
        assert raised.value.reason == "pdf_protected"

    def test_a_pdf_poppler_cannot_read_is_refused(self, pdf, tmp_path, monkeypatch):
        _install(tmp_path, monkeypatch, [], exit_code=1)
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=30)
        assert raised.value.reason == "pdf_unreadable"

    def test_a_missing_pdftotext_is_refused(self, pdf, monkeypatch):
        from istota.lib import pdf_text as lib_pdf_text

        monkeypatch.setattr(lib_pdf_text.shutil, "which", lambda name: None)
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=30)
        assert raised.value.reason == "pdftotext_missing"

    def test_a_slow_pdftotext_is_stopped(self, pdf, tmp_path, monkeypatch):
        fake_pdftotext(tmp_path, monkeypatch, "exec sleep 5")
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(pdf, max_pages=30, timeout=0.3)
        assert raised.value.reason == "pdf_timeout"


@pytest.mark.linux
@pytest.mark.skipif(shutil.which("pdftotext") is None, reason="poppler-utils not installed")
class TestPoppler:
    def _statement(self, tmp_path):
        pages = [page.splitlines() for page in sf.card_statement_pages()]
        return text_pdf(tmp_path / "card.pdf", pages)

    def test_a_real_statement_reads_page_by_page(self, tmp_path):
        pages = pdf_text.page_texts(self._statement(tmp_path), max_pages=30)
        assert len(pages) == 2
        assert "RIVERSIDE COFFEE 123" in pages[0]
        assert "1,021.07" in pages[0]
        assert "HILLTOP HARDWARE" in pages[1]

    def test_a_real_statement_over_the_limit_is_refused(self, tmp_path):
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(self._statement(tmp_path), max_pages=1)
        assert raised.value.reason == "pdf_too_many_pages"

    def test_a_page_with_no_text_is_a_scan(self, tmp_path):
        path = text_pdf(tmp_path / "scan.pdf", [[], []])
        with pytest.raises(ConversionError) as raised:
            pdf_text.page_texts(path, max_pages=30)
        assert raised.value.reason == "pdf_no_text"
