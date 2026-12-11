"""Pushing markdown headings down, so text somebody else wrote cannot open a
heading at the level of the section it was placed under.

`demote_headings` is the one rule, shared by the skill loader (a user's skill
overlay under `#### <user>'s configuration`) and the assignment wake prompt
(a charter under `### Charter (set by the user)`). Each caller says which
headings move and where to, through `max_level` and `level_for`.
"""

from __future__ import annotations

import re
from collections.abc import Callable

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")

#: Every line ending CommonMark counts, kept by the split so a rewrite
#: changes no ending: a file saved with CRLF or bare CR is still lines.
_LINE_ENDING_RE = re.compile(r"(\r\n|\r|\n)")

#: An ATX heading, in every form CommonMark accepts one: up to three leading
#: spaces, and a space, a tab or the end of the line after the hashes. Matching
#: a bare ``"## "`` prefix instead let five spellings through — ``" ## x"``,
#: ``"  ## x"``, ``"   ## x"``, ``"##\tx"`` and a bare ``"##"`` — each of which
#: is a real heading and so a real way out of the section.
_ATX_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)")

#: A setext underline: ``Text`` on one line and ``===`` (level 1) or ``---``
#: (level 2) under it is a heading, and the most compact way to write one.
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")

#: A list item marker: a bullet, or up to nine digits and ``.`` or ``)``,
#: followed by a space, a tab or the end of the line. Group 2 is the number.
_LIST_ITEM_RE = re.compile(r"([-*+]|(\d{1,9})[.)])(?:[ \t]|$)")

#: Three or more of one of ``-``, ``*`` or ``_``, spaces and tabs allowed
#: between them.
_THEMATIC_BREAK_RE = re.compile(r"([-*_])(?:[ \t]*\1){2,}[ \t]*$")


def _fence_opener(line: str) -> re.Match[str] | None:
    """The fence a line opens, or None.

    A backtick fence's info string may not hold a backtick, so ```` ```a``` ````
    is a code span in a paragraph; read as an opener it could close a block
    around a real heading and exempt it.
    """
    m = _FENCE_RE.match(line)
    if m is None:
        return None
    if m.group(1)[0] == "`" and "`" in line[m.end():]:
        return None
    return m


def _indent_width(line: str) -> int:
    """Columns of leading whitespace, a tab advancing to the next multiple of 4."""
    width = 0
    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4 - width % 4
        else:
            break
    return width


def _is_paragraph_line(line: str, after_paragraph: bool) -> bool:
    """Whether ``line`` is paragraph text, given whether the line above was.

    A setext underline makes a heading only under paragraph text, so this is
    the question that decides one (ISSUE-1240). CommonMark's answer: a line
    is paragraph text unless it is blank or starts another block, with up to
    three leading spaces allowed. A line indented further is code on its own
    and a continuation under paragraph text, since indented code cannot
    interrupt a paragraph; so is an empty list item or an ordered one not
    starting at 1. ``**My rules**``, ``#hashtag`` and ``+1`` are all text.
    """
    # Only a space or a tab is blank to CommonMark; `str.strip` would also
    # take a non-breaking space and end the paragraph early.
    if not line.strip(" \t"):
        return False
    if _indent_width(line) >= 4:
        return after_paragraph
    body = line.lstrip(" ")
    if _ATX_HEADING_RE.match(body) or _THEMATIC_BREAK_RE.match(body):
        return False
    # A table row is not here: a table needs a delimiter row under its
    # header, which an underline is not, so `|My rules|` over `===` is text.
    if body.startswith(">") or _fence_opener(body) is not None:
        return False
    item = _LIST_ITEM_RE.match(body)
    if item is None:
        return True
    empty = not body[item.end():].strip()
    number = item.group(2)
    cannot_interrupt = empty or (number is not None and int(number) != 1)
    return after_paragraph and cannot_interrupt


def closed_fence_lines(lines: list[str]) -> set[int]:
    """Indices of lines inside a code fence that is actually *closed*.

    An unterminated fence is not treated as one, and that is the whole reason
    this is a separate pass. Exempting it would hand the writer a way to switch
    the demotion off for everything after a single stray ``` line, and since
    the fence runs on past the end of the text, the heading it protects then
    sits as a sibling of the section it was placed under. The exemption exists
    to protect a sample, and there is no sample without a closing fence.

    Fence matching follows CommonMark on the three points that decide the
    pairing: the closer uses the same character as the opener, it is at least as
    long, and it carries no info string. Treating `````python`` as a closer would
    end the block early and rewrite a ``## `` that really is inside a sample.
    """
    fenced: set[int] = set()
    open_at: int | None = None
    opener = ""
    for i, line in enumerate(lines):
        if open_at is None:
            m = _fence_opener(line)
            if m is not None:
                open_at, opener = i, m.group(1)
            continue
        m = _FENCE_RE.match(line)
        if m is None:
            continue
        run = m.group(1)
        if (
            run[0] == opener[0]
            and len(run) >= len(opener)
            and not line[m.end():].strip()
        ):
            fenced.update(range(open_at, i + 1))
            open_at = None
    return fenced


def demote_headings(text: str, level_for: Callable[[int], int], *, max_level: int = 6) -> str:
    """Rewrite every heading of level ``max_level`` or shallower to ``level_for(level)``.

    ATX headings with up to three leading spaces and setext headings both
    count. Lines inside a closed fenced block are left alone, since a heading
    there is a sample; an unclosed fence earns no exemption.

    A setext heading's text line becomes an ATX heading and its underline is
    left where it is, so nothing written is deleted; what was a heading is then
    a heading plus a thematic break. Leading indentation is dropped with the
    demotion, since the point is that what comes out cannot be read as a
    shallower heading.
    """
    # Lines at even indexes, their endings at odd ones, so the text goes back
    # together with every ending it had.
    parts = _LINE_ENDING_RE.split(text)
    lines = parts[0::2]
    endings = parts[1::2]
    fenced = closed_fence_lines(lines)
    out: list[str] = []
    # Only the last line of a multi-line paragraph is rewritten; the lines
    # above it stay text, so the heading that remains is the demoted one.
    above_is_paragraph = False
    for i, line in enumerate(lines):
        if i in fenced:
            out.append(line)
            above_is_paragraph = False
            continue
        m = _ATX_HEADING_RE.match(line)
        if m is not None:
            level = len(m.group(1))
            if level <= max_level:
                line = "#" * level_for(level) + line[m.end():]
            out.append(line)
            above_is_paragraph = False
            continue
        underline = _SETEXT_UNDERLINE_RE.match(line)
        if underline is not None and above_is_paragraph:
            level = 1 if underline.group(1)[0] == "=" else 2
            if level <= max_level:
                out[-1] = "#" * level_for(level) + " " + out[-1].strip()
            out.append(line)
            above_is_paragraph = False
            continue
        above_is_paragraph = _is_paragraph_line(line, above_is_paragraph)
        out.append(line)
    rejoined = [out[0]]
    for ending, line in zip(endings, out[1:]):
        rejoined.append(ending)
        rejoined.append(line)
    return "".join(rejoined)
