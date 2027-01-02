"""The rows of a mail's layout tables, put back together.

A mail is laid out in tables, which ``clean.py`` writes as blocks. That would also
part what was side by side: a label from its value, a name from its price. So a
row whose cells are short is kept as a row here: several that follow each other
become a table, whatever tables the sender nested them in, and one alone becomes a
line with a dot between its cells. Any other row stays as blocks.

Works on the list ``clean.py`` writes, one tag or one text to an item, after the
publishers' modules had it. ``clean.py`` marks each row that had several cells.
Linear: only a row with something in two cells starts a read, which goes to
``_MAX_PIECES`` and not across another such row.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# A `div`, because a `<br>` after words only ends their line.
BLANK_LINE = "<div><br></div>"


class Row(str):
    """The opening tag of a row with more than one cell."""


class RowOfOne(Row):
    """A row in which only one cell holds something. It can follow another row in a
    table, and in another row's cell it is a line like any other."""


class RowEnd(str):
    """Its closing tag."""


class EmptyCell(str):
    """What stands for a cell with nothing in it. Written as nothing."""


EMPTY_CELL = EmptyCell("")
#: One that is as high as a line, which makes a row of them a gap.
EMPTY_LINE_CELL = EmptyCell("")

_MAX_PIECES = 600
_MAX_CELLS = 12
_MAX_CHARS = 100
# A cell with more in it than a name and a remark under it is a column of text.
_MAX_LINES = 3
_MAX_CHARS_IN_LINES = 60
BETWEEN_CELLS = " \u00b7 "

_TAG_RE = re.compile(r"<(/?)([a-z0-9]+)([^>]*)>")
_LINES = frozenset({"div", "p"})
_INLINE = frozenset({
    "a", "abbr", "b", "cite", "code", "del", "em", "i", "ins", "kbd", "mark", "q", "s",
    "samp", "small", "span", "strong", "sub", "sup", "time", "u",
})
# Drawn as nothing. Mail pads its hidden preview text and its spacers with them.
INVISIBLE = "\u00ad\u034f\u200b\u200c\u200d\u2060\ufeff"


@dataclass
class _Cell:
    attributes: str = ""
    pieces: list[str] = field(default_factory=list)
    lines: int = 0
    chars: int = 0
    is_new_line: bool = True

    def add_text(self, text: str) -> None:
        words = " ".join(text.split())
        if words.strip(INVISIBLE):
            if self.is_new_line:
                if self.lines:
                    self.pieces.append("<br>")
                self.lines += 1
                self.is_new_line = False
            self.chars += len(words)
        self.pieces.append(text)

    def is_short(self) -> bool:
        return self.chars <= (_MAX_CHARS if self.lines < 2 else _MAX_CHARS_IN_LINES)


@dataclass
class _Read:
    """A row that can be one, with where it starts and ends in the list."""

    start: int
    end: int
    cells: list[_Cell]

    def shown(self) -> list[int]:
        return [i for i, cell in enumerate(self.cells) if cell.lines]


def with_rows(out: list[str]) -> list[str]:
    """``out`` with each marked row as a part of a table, a line or its blocks."""
    written: list[str] = []
    pos = 0
    while pos < len(out):
        row = _read(out, pos) if type(out[pos]) is Row else None
        if row is None:
            written.append(out[pos])
            pos += 1
            continue
        rows = [row]
        while (start := _next_row(out, rows[-1].end + 1)) is not None:
            following = _read(out, start)
            if following is None or not _belongs(rows, following):
                break
            rows.append(following)
        table = _as_table(rows)
        if table:
            written += table
            pos = rows[-1].end + 1
            continue
        # All of them alone: what follows cannot make one with the later ones.
        for i, one in enumerate(rows):
            written += _as_line(out, one)
            following_at = rows[i + 1].start if i + 1 < len(rows) else one.end + 1
            written += out[one.end + 1:following_at]
        pos = rows[-1].end + 1
    return written


def _read(out: list[str], start: int) -> _Read | None:
    cells: list[_Cell] = []
    depth = 0
    for i in range(start + 1, min(len(out), start + _MAX_PIECES)):
        piece = out[i]
        if isinstance(piece, RowEnd) and not depth:
            return _Read(start, i, cells) if _is_row(cells) else None
        if isinstance(piece, EmptyCell):
            if not depth:
                cells.append(_Cell())
            continue
        if isinstance(piece, Row) and not isinstance(piece, RowOfOne):
            return None
        tag = _TAG_RE.fullmatch(piece)
        if piece == BLANK_LINE or (tag and tag[2] == "br"):
            if depth:
                cells[-1].is_new_line = True
        elif tag and tag[2] in _LINES:
            if not tag[1]:
                if not depth:
                    cells.append(_Cell(tag[3]))
                depth += 1
            else:
                depth -= 1
            if depth:
                cells[-1].is_new_line = True
        elif tag and tag[2] not in _INLINE:
            return None
        elif depth:
            if tag:
                cells[-1].pieces.append(piece)
            else:
                cells[-1].add_text(piece)
        elif piece.strip():
            return None
    return None


def _is_row(cells: list[_Cell]) -> bool:
    shown = [cell for cell in cells if cell.lines]
    return bool(shown) and len(cells) <= _MAX_CELLS and all(
        cell.lines <= _MAX_LINES and cell.is_short() for cell in shown
    )


def _next_row(out: list[str], pos: int) -> int | None:
    """The next row when only gaps and the edges of its tables are before it, as
    many closed as opened."""
    opened = 0
    is_opening = False
    while pos < len(out):
        piece = out[pos]
        if isinstance(piece, Row):
            return pos if opened == 0 else None
        if piece == "</div>" and not is_opening and not isinstance(piece, RowEnd):
            opened -= 1
        elif piece == "<div>":
            is_opening = True
            opened += 1
        elif piece.strip() and piece != BLANK_LINE:
            return None
        pos += 1
    return None


def _belongs(rows: list[_Read], row: _Read) -> bool:
    first = rows[0]
    if len(row.cells) == len(first.cells):
        # A label whose value is empty, and not a line under the table.
        return len(row.shown()) > 1 or row.shown()[0] == first.shown()[0]
    return len(row.shown()) == len(first.shown()) and not any(
        len(one.shown()) < 2 for one in rows
    )


def _as_table(rows: list[_Read]) -> list[str] | None:
    if sum(len(row.shown()) > 1 for row in rows) < 2:
        return None
    is_grid = len({len(row.cells) for row in rows}) == 1
    columns = sorted({i for row in rows for i in row.shown()})
    if not is_grid and len({len(row.shown()) for row in rows}) != 1:
        return None
    written = ["<table>"]
    for row in rows:
        written.append("<tr>")
        for i in columns if is_grid else row.shown():
            cell = row.cells[i]
            written += [f"<td{cell.attributes}>", *(cell.pieces if cell.lines else ()), "</td>"]
        written.append("</tr>")
    return [*written, "</table>"]


def _as_line(out: list[str], row: _Read) -> list[str]:
    shown = [cell for cell in row.cells if cell.lines]
    if len(shown) < 2 or any(cell.lines > 1 for cell in shown):
        return out[row.start:row.end + 1]
    attributes = out[row.start][len("<div"):-1]
    written = [f"<p{attributes}>"]
    for i, cell in enumerate(shown):
        written += [BETWEEN_CELLS] * bool(i) + cell.pieces
    return [*written, "</p>"]
