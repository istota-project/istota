"""One OCR pass through the confined decode child, and what each failure says.

`tests/test_decode_worker.py` covers the child process itself.
"""

import shutil

import pytest
from PIL import Image, ImageDraw, ImageFont

from istota.sandbox import decode_child, decode_worker
from istota.skills.transcribe import out_of_process
from istota.skills.transcribe.out_of_process import ocr_image_out_of_process, ocr_text

needs_tesseract = pytest.mark.skipif(
    shutil.which("tesseract") is None, reason="tesseract is not installed",
)


@pytest.fixture
def shot(tmp_path):
    path = tmp_path / "shot.png"
    picture = Image.new("RGB", (900, 240), "white")
    draw = ImageDraw.Draw(picture)
    font = ImageFont.load_default(size=60)
    draw.text((30, 20), "Account 12345", fill="black", font=font)
    draw.text((30, 130), "Balance 42", fill="black", font=font)
    picture.save(path)
    return str(path)


def _answers(monkeypatch, fields=None, error=None, name=""):
    calls = []

    def decode(op, source, params, **kwargs):
        calls.append((op, params, kwargs))
        if error:
            raise decode_worker.DecodeError(error, name)
        return decode_worker.Answer(fields, [])

    monkeypatch.setattr(decode_worker, "decode", decode)
    return calls


@needs_tesseract
class TestTheRealPass:
    def test_text_lines_confidence_and_word_count(self, shot):
        result = ocr_image_out_of_process(shot)

        assert result["status"] == "ok"
        assert result["text"].split("\n")[0] == "Account 12345"
        assert "Balance 42" in result["text"]
        assert result["word_count"] == 4
        assert 0.5 < result["confidence"] <= 1

    def test_the_plain_text_and_the_enhanced_pass(self, shot):
        assert "Account 12345" in ocr_text(shot, 60)
        assert "Account 12345" in ocr_image_out_of_process(shot, preprocess=True)["text"]


class TestResults:
    def test_a_result_comes_back_intact(self, monkeypatch, shot):
        fields = {"text": "Grüße — 日本語", "confidence": 0.94, "word_count": 2}
        calls = _answers(monkeypatch, fields)

        assert ocr_image_out_of_process(shot, timeout=12.5) == {"status": "ok", **fields}
        # Automatic OCR runs the normal mode once, never a second enhanced pass.
        [(op, params, kwargs)] = calls
        assert (op, params) == ("ocr", {"words": True, "preprocess": False, "languages": []})
        assert kwargs["timeout"] == 12.5

    @pytest.mark.parametrize("change", [
        {"text": 5}, {"confidence": 7}, {"confidence": float("nan")}, {"confidence": "0.9"},
        {"word_count": -1}, {"word_count": 1.5}, {"word_count": True},
    ])
    def test_a_field_of_the_wrong_kind_is_no_result(self, monkeypatch, shot, change):
        _answers(monkeypatch, {"text": "x", "confidence": 0.9, "word_count": 1, **change})
        assert ocr_image_out_of_process(shot)["status"] == "error"

    def test_text_that_cannot_be_encoded_is_made_so(self, monkeypatch, shot):
        _answers(monkeypatch, {"text": "a\ud800b", "confidence": 0, "word_count": 1})
        assert ocr_image_out_of_process(shot)["text"] == "a?b"


class TestFailures:
    @pytest.mark.parametrize("code, words", [
        ("timeout", "timed out after 3s"),
        ("tesseract_missing", "tesseract is not installed"),
        ("ocr_missing", "pytesseract not installed"),
        ("unidentified", "cannot identify image file"),
        ("unconfined", "cannot confine"),
        ("crashed", "could not be read (crashed)"),
    ])
    def test_each_code_is_an_error_result(self, monkeypatch, shot, code, words):
        _answers(monkeypatch, error=code)
        result = ocr_image_out_of_process(shot, timeout=3)
        assert result["status"] == "error"
        assert words in result["error"]

    def test_every_refusal_of_the_child_has_words(self):
        named = {"ocr_missing", "tesseract_missing", "tesseract_failed", "unidentified"}
        assert named <= set(out_of_process._ERRORS) & decode_child.ERRORS

    def test_a_missing_file(self, tmp_path):
        assert "not found" in ocr_image_out_of_process(str(tmp_path / "gone.png"))["error"]

    def test_a_fifo_does_not_hang_the_caller(self, tmp_path):
        import os

        os.mkfifo(tmp_path / "pipe.png")
        assert ocr_image_out_of_process(str(tmp_path / "pipe.png"))["status"] == "error"

    @pytest.mark.parametrize("boom", [OSError("no"), ValueError("no"), RuntimeError("no")])
    def test_it_never_raises(self, monkeypatch, shot, boom):
        def decode(*args, **kwargs):
            raise boom

        monkeypatch.setattr(decode_worker, "decode", decode)
        assert ocr_image_out_of_process(shot)["status"] == "error"
