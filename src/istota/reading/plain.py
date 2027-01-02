"""A plain text mail as HTML: paragraphs, nested quotes, links, and the trailing
history apart.

For a letter. A newsletter's plain part stays ``clean._plain_as_html``. Like
everything here the result still goes through the sanitizer, and every pass is
linear in the size of the text. Imports nothing from the ``feeds`` extra.
"""

from __future__ import annotations

import html as html_module
import re
from collections.abc import Callable
from typing import NamedTuple

from istota.lib.web_url import safe_http_url
from istota.reading.quotes import (
    Trail,
    add_line,
    add_quote,
    folded_parts,
    is_header_block,
    is_reply_separator,
)

MAX_QUOTE_DEPTH = 6

# How far below Outlook's separator to look for what it stands over.
_LINES_AHEAD = 8


class _Line(NamedTuple):
    depth: int
    text: str

    @property
    def is_blank(self) -> bool:
        return not self.text.strip()


def plain_as_html(
    text: str, *, flowed: bool = False, delsp: bool = False, subject: str = "",
    clean_url: Callable[[str], str] = lambda url: url,
) -> tuple[str, str]:
    """The message and its trailing history, which is ``""`` when none is folded.

    ``clean_url`` gives the address a link leads to. The text shows the one that
    was sent.
    """
    lines = _read_lines(text, flowed=flowed, delsp=delsp)
    folded = _folded_lines(lines, subject)
    above: list[_Line] = []
    history: list[_Line] = []
    side = above
    for i, line in enumerate(lines):
        # A blank line goes with the one before it.
        if not line.is_blank:
            side = history if i in folded else above
        side.append(line)
    return _to_html(above, clean_url), _to_html(history, clean_url)


# -- reading it ---------------------------------------------------------------

# ">> x" and "> > x". The second is not a quote in a quote in flowed text.
_MARKS_RE = re.compile(r"(?:> ?)+")
_FLOWED_MARKS_RE = re.compile(r">+")


def _read_lines(text: str, *, flowed: bool, delsp: bool) -> list[_Line]:
    raw = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if flowed:
        return _unwrapped(raw, delsp=delsp)
    lines = []
    for line in raw:
        marks = _MARKS_RE.match(line)
        depth = marks[0].count(">") if marks else 0
        lines.append(_Line(depth, line[marks.end():] if marks else line))
    return lines


def _unwrapped(raw: list[str], *, delsp: bool) -> list[_Line]:
    """RFC 3676: a line that ends in a space goes on in the next one of the same
    quote depth, and one space after the marks is padding."""
    lines: list[_Line] = []
    parts: list[str] = []
    open_depth = 0

    def _close() -> None:
        if parts:
            lines.append(_Line(open_depth, "".join(parts)))
            parts.clear()

    for line in raw:
        marks = _FLOWED_MARKS_RE.match(line)
        depth = marks.end() if marks else 0
        content = line[depth:].removeprefix(" ")
        is_signature = content == "-- "
        if depth != open_depth or is_signature:
            _close()
        open_depth = depth
        if content.endswith(" ") and not is_signature:
            parts.append(content[:-1] if delsp else content)
        else:
            parts.append(content)
            _close()
    _close()
    return lines


# -- its history --------------------------------------------------------------


def _folded_lines(lines: list[_Line], subject: str) -> set[int]:
    trail = Trail(subject)
    i = 0
    while i < len(lines):
        start, line = i, lines[i]
        i += 1
        if line.depth:
            while i < len(lines) and lines[i].depth:
                i += 1
            first = next((li.text for li in lines[start:i] if not li.is_blank), "")
            add_quote(trail, range(start, i), first_line=first)
        elif line.is_blank:
            continue
        elif _starts_outlook_history(lines, start):
            add_quote(trail, range(start, len(lines)), first_line=line.text)
            break
        else:
            add_line(trail, line.text, range(start, i))
    return {i for part in folded_parts(trail) if isinstance(part, range) for i in part}


def _starts_outlook_history(lines: list[_Line], start: int) -> bool:
    """Whether all below this line is an older mail with no marks."""
    text = lines[start].text
    has_header = is_header_block([line.text for line in lines[start:start + 4]])
    if not has_header and not is_reply_separator(text):
        return False
    ahead = lines[start:start + _LINES_AHEAD]
    if any(line.depth for line in ahead):
        # The marks say what is quoted, and words after them are an answer.
        return False
    # A row of underscores is also a rule, or the top of a list's footer.
    return has_header or not text.lstrip().startswith("_") or any(
        is_header_block([line.text for line in ahead[i:]]) for i in range(1, 4)
    )


# -- writing it ---------------------------------------------------------------

_ALIGNED_RE = re.compile(r"\S {3,}\S")
_ALIGNED_LINES = 3


def _to_html(lines: list[_Line], clean_url: Callable[[str], str]) -> str:
    is_aligned = _is_aligned(lines)
    out: list[str] = []
    paragraph: list[str] = []
    depth = 0

    def _close_paragraph() -> None:
        while paragraph and not paragraph[-1]:
            paragraph.pop()
        if paragraph and is_aligned and not depth:
            out.append("<pre>" + "\n".join(paragraph) + "</pre>")
        elif paragraph:
            out.append("<p>" + "<br>".join(paragraph) + "</p>")
        paragraph.clear()

    for line in lines:
        if line.is_blank:
            if is_aligned and not depth and paragraph:
                paragraph.append("")
            else:
                _close_paragraph()
            continue
        wanted = min(line.depth, MAX_QUOTE_DEPTH)
        if wanted != depth:
            _close_paragraph()
            out.append("<blockquote>" * (wanted - depth) + "</blockquote>" * (depth - wanted))
            depth = wanted
        paragraph.append(_linked(line.text.rstrip(), clean_url))
    _close_paragraph()
    out.append("</blockquote>" * depth)
    return "".join(out)


def _is_aligned(lines: list[_Line]) -> bool:
    """Whether the sender set something in columns with spaces."""
    run = 0
    for line in lines:
        run = run + 1 if not line.depth and _ALIGNED_RE.search(line.text) else 0
        if run == _ALIGNED_LINES:
            return True
    return False


_URL_RE = re.compile(r"(?<![A-Za-z0-9])https?://[^\s<>\"]+", re.IGNORECASE)
_AFTER_URL = frozenset(".,;:!?*'\u2019\u201d\u00bb\u2026")
_BRACKETS = {")": "(", "]": "[", "}": "{"}


def _linked(text: str, clean_url: Callable[[str], str]) -> str:
    """The text escaped, its web addresses as links."""
    out = []
    pos = 0
    for found in _URL_RE.finditer(text):
        url = _without_what_follows(found[0])
        href = safe_http_url(url) and safe_http_url(clean_url(url))
        if not href:
            continue
        out.append(html_module.escape(text[pos:found.start()], quote=False))
        shown = html_module.escape(url, quote=False)
        out.append(f'<a href="{html_module.escape(href)}">{shown}</a>')
        pos = found.start() + len(url)
    out.append(html_module.escape(text[pos:], quote=False))
    return "".join(out)


def _without_what_follows(url: str) -> str:
    """The address without the punctuation of the sentence it stands in. A
    bracket that was opened in the address is part of it."""
    unopened = {close: url.count(close) - url.count(opening) for close, opening in _BRACKETS.items()}
    end = len(url)
    while end:
        last = url[end - 1]
        if last in _BRACKETS and unopened[last] > 0:
            unopened[last] -= 1
        elif last not in _AFTER_URL:
            break
        end -= 1
    return url[:end]
