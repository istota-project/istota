"""What Tesseract reads in one image that is already open.

The decode child (`sandbox/decode_child.py`) opens the image and calls this, so
the OCR of an attachment, of a health document and of the `transcribe` skill is
one implementation. It imports the standard library, Pillow and pytesseract, and
nothing from `istota`: the child is spawned once per image. `pytesseract` does
`try: import pandas` at its own module scope, for an output type this never asks
for, which is about 0.12s where pandas is installed.
"""

from __future__ import annotations

import sys

try:
    import pytesseract
    from PIL import ImageEnhance
except ImportError:  # pragma: no cover - exercised by the caller's error path
    pytesseract = None
    ImageEnhance = None

__all__ = ["preprocess_image", "read_text", "read_words", "text_from_data"]


def preprocess_image(image):
    """Apply preprocessing for better OCR results.

    Converts to grayscale and enhances contrast.
    """
    gray = image.convert("L")
    enhanced = ImageEnhance.Contrast(gray).enhance(1.5)
    return enhanced


def text_from_data(data: dict) -> str:
    """Reassemble Tesseract's word table into text, one line per OCR line.

    `image_to_data` already carries every word `image_to_string` would return,
    under `text`, alongside the page/block/paragraph/line numbers that say
    where each one sat. Grouping on those four reproduces the line breaks
    instead of paying for a second full pass over the same pixels.

    The line columns are read defensively rather than assumed: a caller that
    supplies only `text` and `conf` gets everything on one line, which is a
    worse transcript than the real table gives but not a crash.
    """
    words = data.get("text") or []
    keys = ("page_num", "block_num", "par_num", "line_num")
    grouped = all(len(data.get(key) or ()) == len(words) for key in keys)
    if not grouped and words:
        # pytesseract's `file_to_dict` drops a column for any short TSV row, so
        # one ragged row silently collapses the whole transcript onto a single
        # line. Say so rather than degrading in silence — the caller's word
        # count and confidence are still right, only the line structure is
        # gone.
        print(
            "warning: OCR line columns are incomplete; line breaks not reconstructed",
            file=sys.stderr,
        )

    lines: list[list[str]] = []
    previous: tuple | None = None
    for index, raw in enumerate(words):
        word = (raw or "").strip() if isinstance(raw, str) else str(raw).strip()
        if not word:
            continue
        current = tuple(data[key][index] for key in keys) if grouped else ()
        if not lines or (grouped and current != previous):
            # A blank line at a block change, so paragraph separation survives.
            # `image_to_string` returns "a\n\nb" across a block boundary and
            # "a\nb" within one, and losing that ran headings into body text.
            if lines and previous is not None and current[:2] != previous[:2]:
                lines.append([])
            lines.append([])
        previous = current
        lines[-1].append(word)

    return "\n".join(" ".join(line) for line in lines).strip()


def read_words(image, preprocess: bool = False, lang: str | None = None) -> dict:
    """`text`, `confidence` (0 to 1) and `word_count` of an open image.

    `lang` is Tesseract's own `code+code`, the main language first; None is its
    default, English.

    One Tesseract pass, not two: text, confidence and word count all come out
    of the word table, and automatic attachment OCR runs this once per image.
    """
    if preprocess:
        image = preprocess_image(image)
    data = pytesseract.image_to_data(image, lang=lang, output_type=pytesseract.Output.DICT)

    # -1 marks a row with no text.
    confidences = [c for c in data["conf"] if c > 0]
    average = sum(confidences) / len(confidences) if confidences else 0

    # Coerced the same way `text_from_data` coerces, so the two readings of
    # this one column cannot disagree about what counts as a word.
    word_count = len([w for w in data["text"] if str(w).strip()])
    return {
        "text": text_from_data(data),
        "confidence": round(average / 100, 2),
        "word_count": word_count,
    }


def read_text(image, lang: str | None = None) -> str:
    """Tesseract's own plain text of an open image."""
    return pytesseract.image_to_string(image, lang=lang)
