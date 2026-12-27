"""A cleaned mail body as the text between its block tags, for the modules that
take a publisher's own parts out of it (``substack.py``, ``semafor.py``, ``platforms.py``).

The body is the list ``clean.py`` writes: one tag or one text to an item. Every
pass is linear, as there.
"""

from __future__ import annotations

import html as html_module
import re
from typing import NamedTuple

_MAX_LINE_CHARS = 400

_TAG_RE = re.compile(r"<(/?)([a-z0-9]+)")
_BLOCKS = frozenset({
    "div", "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote",
    "figure", "figcaption", "hr", "table", "tr", "td", "th", "pre",
})
_EMPTIED = _BLOCKS - {"hr", "table", "tr", "td", "th"}
_MEDIA = frozenset({"img", "video", "hr", "table"})


class Segment(NamedTuple):
    """What stands between two block tags, by its place in the list."""

    start: int
    end: int
    #: The tag of the block it is directly in.
    block: str
    text: str
    #: Where its link goes, when all of its text is one link.
    href: str
    picture: bool


def letters(text: str) -> str:
    """The text to compare by: no case, spaces or punctuation."""
    return re.sub(r"[\W_]+", "", text).casefold()


def segments_of(out: list[str]) -> list[Segment]:
    segments: list[Segment] = []
    block, start = "", 0
    for i, piece in enumerate(out):
        tag = _TAG_RE.match(piece)
        if not tag or tag[2] not in _BLOCKS:
            continue
        _add_segment(segments, out, start, i, block)
        block, start = "" if tag[1] else tag[2], i + 1
    _add_segment(segments, out, start, len(out), block)
    return segments


def _add_segment(
    segments: list[Segment], out: list[str], start: int, end: int, block: str,
) -> None:
    words: list[str] = []
    links: list[str] = []
    in_link = picture = False
    outside = False
    for piece in out[start:end]:
        if piece.startswith("<a "):
            links.append(piece)
            in_link = True
        elif piece == "</a>":
            in_link = False
        elif piece.startswith(("<img", "<video")):
            picture = True
        elif not piece.startswith("<"):
            words.append(piece)
            outside = outside or (not in_link and bool(piece.strip()))
    text = " ".join(html_module.unescape("".join(words)).split())
    if not text and not picture:
        return
    href = ""
    if len(links) == 1 and not outside:
        href = html_module.unescape(links[0].partition('href="')[2].partition('"')[0])
    if len(text) > _MAX_LINE_CHARS:
        text = ""
    segments.append(Segment(start, end, block, text, href, picture))


def blank(out: list[str], segment: Segment) -> None:
    pieces = out[segment.start:segment.end]
    # An inline element can go on past the block, and then only its text goes.
    opened = sum(1 for p in pieces if p.startswith("<a "))
    whole = opened == pieces.count("</a>")
    for i in range(segment.start, segment.end):
        piece = out[i]
        if whole or not piece.startswith(("<a ", "</a>")):
            if not piece.startswith("<") or piece.startswith(("<a ", "</a>", "<img", "<video", "<br")):
                out[i] = ""


def drop_empty_blocks(out: list[str]) -> None:
    """Take out the blocks left with nothing in them."""
    # Where each open block started, and whether anything was in it.
    opened: list[list[int]] = []
    for i, piece in enumerate(out):
        tag = _TAG_RE.match(piece)
        if not tag:
            if opened and piece.strip():
                opened[-1][1] = 1
        elif tag[2] in _MEDIA:
            if opened:
                opened[-1][1] = 1
        elif tag[2] in _EMPTIED:
            if not tag[1]:
                opened.append([i, 0])
            elif opened:
                start, filled = opened.pop()
                if not filled:
                    out[start] = out[i] = ""
                elif opened:
                    opened[-1][1] = 1
