"""A sanitized body as one column of words: paragraphs, lists, quotes and links.

The rewriting comes before the sanitizer's last pass and not instead of it. The
cleaner writes lines and layout cells as ``div``, and a sanitizer that only took
those out would run a whole mail together.

Works on what ``sanitize_html`` returned, in which tags are closed and ``<``
never stands in a text or in a value. One pass over its tags.
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass, field

from istota.reading.rows import BETWEEN_CELLS, INVISIBLE
from istota.reading.sanitize import has_description

_TOKEN_RE = re.compile(r"<(/?)([a-z][a-z0-9]*)([^>]*)>|[^<]+|<")
_ATTRIBUTE_RE = re.compile(r'([a-z]+)="([^"]*)"')

_KEPT = frozenset({"blockquote", "ul", "ol", "li", "pre"})
_ROWS = frozenset({"tr", "caption"})
_CELLS = frozenset({"td", "th"})
# Where a line ends. Any other tag is emphasis, and goes.
_BLOCKS = _KEPT | _ROWS | {
    "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "figure",
    "figcaption", "details", "summary", "table", "thead", "tbody", "tfoot",
}


@dataclass
class _View:
    out: list[str] = field(default_factory=list)
    #: The open blocks, each with the text direction inside it.
    blocks: list[tuple[str, str]] = field(default_factory=list)
    #: The link the text is in, and whether its tag is written.
    link: str = ""
    link_is_open: bool = False
    #: A line has begun, and whether it is a paragraph with a tag to close.
    in_line: bool = False
    in_paragraph: bool = False
    #: A list item that has no line yet takes its first one without a paragraph.
    is_new_item: bool = False
    tables: int = 0
    in_pre: int = 0
    #: What parts the next words from the last ones of the line, in a table.
    gap: str = ""
    #: The ``<br>`` since the last words. Those at the end of a line show nothing.
    breaks: int = 0
    #: Lines in ``div`` are one paragraph, up to a blank one.
    join_lines: bool = False
    #: The last tag of a ``div``, with no words since. Two that open or close in
    #: a row are the edge of a group of lines.
    div_edge: str = ""
    line_direction: str = ""
    in_video: bool = False
    has_video_link: bool = False


def as_text_view(html: str, *, join_lines: bool = False) -> str:
    """``html`` with only the tags of the text view, for the sanitizer. With
    ``join_lines``, ``div`` lines that follow each other are one paragraph."""
    view = _View(join_lines=join_lines)
    for token in _TOKEN_RE.finditer(html):
        name = token[2]
        if name is None:
            if not view.in_video:
                _add_text(view, token[0])
        elif name in ("video", "source"):
            _add_video(view, name, is_end=bool(token[1]), attributes=token[3])
        elif view.in_video:
            continue
        elif name == "img":
            alt = html_module.unescape(_attribute(token[3], "alt")).strip()
            if has_description(alt):
                _add_text(view, html_module.escape(f"[{alt}]", quote=False))
        elif name == "br":
            if view.in_pre:
                view.out.append("\n")
            elif view.tables:
                view.gap = view.gap or " "
            elif view.in_line:
                view.breaks += 1
        elif name == "a":
            _end_link(view)
            view.link = f"<a{token[3]}>" if ' href="' in token[3] else ""
        elif name in _CELLS:
            # The first one of a row starts its line.
            view.gap = "" if view.breaks else BETWEEN_CELLS
        elif name == "hr" or name in _BLOCKS:
            _add_block(view, name, is_end=bool(token[1]), attributes=token[3])
    _end_line(view)
    return "".join(view.out)


def _attribute(attributes: str, name: str) -> str:
    return next((m[2] for m in _ATTRIBUTE_RE.finditer(attributes) if m[1] == name), "")


def _add_block(view: _View, name: str, *, is_end: bool, attributes: str) -> None:
    if view.in_pre and name != "pre":
        if is_end:
            view.out.append("\n")
            view.gap = ""
        return
    if view.tables and name not in _ROWS and name != "table":
        # A cell is part of its row's line, whatever is in it.
        view.gap = view.gap or " "
        return
    was_in = view.tables
    if name == "table":
        view.tables += -1 if is_end else 1
    if max(was_in, view.tables) > 1:
        view.gap = BETWEEN_CELLS
        return
    if name == "div" and view.join_lines:
        _end_div_line(view, "close" if is_end else "open")
    elif name == "tr" and view.in_line and was_in:
        # The rows are the lines of one paragraph.
        _end_link(view)
        view.gap, view.breaks = "", 1
    else:
        _end_line(view)
    if name == "hr":
        view.out.append("<hr>")
        return
    if name == "pre":
        view.in_pre += -1 if is_end else 1
    if is_end:
        if view.blocks:
            view.blocks.pop()
        if name in _KEPT:
            view.out.append(f"</{name}>")
        view.is_new_item = False
        return
    inherited = view.blocks[-1][1] if view.blocks else ""
    direction = _attribute(attributes, "dir") or inherited
    view.blocks.append((name, direction))
    if name in _KEPT:
        view.out.append(f"<{name}{_dir(direction)}>")
    view.is_new_item = name == "li" or (view.is_new_item and name not in _KEPT)


def _end_div_line(view: _View, edge: str) -> None:
    """Break the line, or end the paragraph at a blank line and at the edge of a
    group. A single ``<br>`` at the end of a line shows nothing."""
    is_edge = view.div_edge == edge
    if is_edge or view.breaks > 1 or not view.in_line:
        _end_line(view)
    else:
        _end_link(view)
        view.breaks = 1
    view.div_edge = edge


def _dir(direction: str) -> str:
    return f' dir="{direction}"' if direction else ""


def _add_text(view: _View, text: str) -> None:
    is_blank = not html_module.unescape(text).strip().strip(INVISIBLE)
    if is_blank and not view.in_pre:
        if view.in_line and not view.gap and not view.breaks:
            view.out.append(text)
        return
    direction = view.blocks[-1][1] if view.blocks else ""
    if view.in_line and view.breaks and direction != view.line_direction:
        _end_line(view)
    view.div_edge = ""
    if not view.in_line and not view.in_pre:
        view.in_line = True
        view.line_direction = direction
        view.in_paragraph = not view.is_new_item
        view.is_new_item = False
        if view.in_paragraph:
            view.out.append(f"<p{_dir(direction)}>")
    elif view.gap and not is_blank:
        _end_link(view)
        view.out.append(view.gap)
    elif view.breaks:
        view.out.append("<br>" * view.breaks)
    view.gap, view.breaks = "", 0
    if view.link and not view.link_is_open:
        view.out.append(view.link)
        view.link_is_open = True
    view.out.append(text)


def _add_video(view: _View, name: str, *, is_end: bool, attributes: str) -> None:
    """A link to its file. What is inside it is for browsers that play none."""
    if name == "video":
        view.in_video = not is_end
        view.has_video_link = False
    address = _attribute(attributes, "src")
    if not view.in_video or view.has_video_link or not address or address.lower().startswith("data:"):
        return
    view.has_video_link = True
    _end_link(view)
    around, view.link = view.link, f'<a href="{address}">'
    _add_text(view, address)
    _end_link(view)
    view.link = around


def _end_link(view: _View) -> None:
    if view.link_is_open:
        view.out.append("</a>")
        view.link_is_open = False


def _end_line(view: _View) -> None:
    _end_link(view)
    if view.in_paragraph:
        view.out.append("</p>")
    view.in_line = view.in_paragraph = False
    view.div_edge = ""
    view.gap, view.breaks = "", 0
