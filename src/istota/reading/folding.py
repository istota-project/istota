"""Where the quoted history of an HTML mail is in its tree.

One walk, in order, reports the sender's lines and the quotes to
``quotes.Trail``, which decides what trails. Every client marks its quotes in
its own way:

* Gmail, Proton, Apple Mail and Thunderbird write a ``blockquote``, and a sender
  who answers line by line splits it. Gmail and Proton put a ``div`` around it
  and the answers, so that ``div`` is never the quote itself.
* Yahoo's ``div`` is the history, unless there are words after a ``blockquote``
  in it.
* Outlook writes a header, and the history is all that follows it.

Linear, as ``clean.py`` asks: no element is read more than a fixed number of
times.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from itertools import islice
from typing import NamedTuple

from bs4.element import NavigableString, PageElement, PreformattedString, Tag

from istota.lib.html_clean import BLOCKS
from istota.reading.quotes import (
    Trail,
    add_line,
    add_picture,
    add_quote,
    folded_parts,
    is_header_block,
    is_reply_line,
)

_LINE_ENDS = BLOCKS | {"br", "hr", "table", "caption", "tr", "td", "th", "center"}

_QUOTES = frozenset({"gmail_quote", "protonmail_quote"})
_WRAPPERS = frozenset({"gmail_quote", "gmail_quote_container", "protonmail_quote"})
_YAHOO = "yahoo_quoted"
_ATTRIBUTIONS = frozenset({"gmail_attr", "moz-cite-prefix"})
_SIGNATURES = frozenset({"gmail_signature", "moz-signature", "protonmail_signature_block"})
_FORWARD = "moz-forward-container"
_OUTLOOK_HEADER_ID = "divrplyfwdmsg"
_NO_BORDER = frozenset({"none", "0", "0px", "0pt", "0in", "0cm"})
_SIDES = ("top", "right", "bottom", "left")

# An attribution in any language is shorter.
_MAX_ATTRIBUTION_CHARS = 400
# The nodes to look for the first lines of an element in.
_MAX_NODES = 60
_MAX_LINE_CHARS = 400
_MAX_SIBLINGS = 10


class Part(NamedTuple):
    """One piece of the history."""

    nodes: list[PageElement]
    #: For an attribution line, whose nodes can be in the middle of an element.
    text: str = ""


@dataclass
class _Walk:
    trail: Trail
    is_left_out: Callable[[Tag], bool]
    is_picture: Callable[[Tag], bool]
    line: list[NavigableString] = field(default_factory=list)
    in_attribution: bool = False
    in_wrapper: bool = False
    #: The lines, pictures and quotes so far.
    met: int = 0


def trailing_history(
    root: Tag, subject: str, *,
    is_left_out: Callable[[Tag], bool], is_picture: Callable[[Tag], bool],
) -> list[Part]:
    """The parts of the trailing history in order, empty when none is folded.

    The two callables say which elements are not shown at all, and which ones
    are a picture.
    """
    walk = _Walk(Trail(subject), is_left_out, is_picture)
    if _walk_children(walk, root):
        return []
    _end_line(walk)
    return [part for part in folded_parts(walk.trail) if isinstance(part, Part)]


def _walk_children(walk: _Walk, tag: Tag) -> bool:
    """Whether ``tag`` holds the start of Outlook's history and nothing else, so
    that the history goes on after it."""
    met = walk.met
    for i, child in enumerate(tag.contents):
        if not isinstance(child, Tag):
            if isinstance(child, NavigableString) and not isinstance(child, PreformattedString):
                walk.line.append(child)
            continue
        if not _walk_tag(walk, child):
            continue
        _end_line(walk)
        rest = tag.contents[i + 1:]
        if walk.met == met and not any(_shows_something(walk, node) for node in rest):
            return True
        first = i
        # The rule Outlook draws above its header.
        while first and _is_blank_or_rule(tag.contents[first - 1]):
            first -= 1
        add_quote(
            walk.trail, Part(tag.contents[first:]), first_line=next(iter(_first_lines(child)), ""),
        )
        walk.met += 1
        return False
    return False


def _walk_tag(walk: _Walk, tag: Tag) -> bool:
    """Read one element. ``True`` when Outlook's history starts with it."""
    if walk.is_left_out(tag):
        return False
    name = tag.name
    classes = set(tag.get("class", "").lower().split())
    if name == "img":
        if walk.is_picture(tag):
            _end_line(walk)
            add_picture(walk.trail)
            walk.met += 1
        return False
    if name in _LINE_ENDS:
        _end_line(walk)
    if _starts_outlook_history(tag):
        return True
    if classes & _SIGNATURES:
        _end_line(walk)
        walk.met += 1
        return False
    if _FORWARD in classes:
        walk.trail.has_forward = True
    if _add_if_quote(walk, tag, classes):
        walk.met += 1
        return False
    was_in = walk.in_attribution, walk.in_wrapper
    is_attribution = bool(classes & _ATTRIBUTIONS)
    if is_attribution:
        _end_line(walk)
        walk.in_attribution = True
    if classes & _WRAPPERS or _YAHOO in classes:
        walk.in_wrapper = True
    starts = _walk_children(walk, tag)
    if is_attribution or name in _LINE_ENDS:
        _end_line(walk)
    walk.in_attribution, walk.in_wrapper = was_in
    return starts


def _add_if_quote(walk: _Walk, tag: Tag, classes: set[str]) -> bool:
    if tag.name == "blockquote":
        is_marked = bool(classes & _QUOTES) or tag.get("type", "").strip().lower() == "cite"
        return _add_quote(walk, tag, needs_attribution=not is_marked)
    # Read once: not again for one wrapper inside another.
    if walk.in_wrapper:
        return False
    if _YAHOO in classes:
        before, has_quote, has_words_after = _read_wrapper(walk, tag)
        if has_quote and has_words_after and before <= _MAX_ATTRIBUTION_CHARS:
            return False
        return _add_quote(walk, tag)
    if classes & _WRAPPERS and not _read_wrapper(walk, tag)[1]:
        if is_reply_line(next(iter(_first_lines(tag)), "")):
            return _add_quote(walk, tag)
        # Gmail writes no `blockquote` around what it forwards.
        walk.trail.has_forward = True
    return False


def _add_quote(walk: _Walk, tag: Tag, *, needs_attribution: bool = False) -> bool:
    _end_line(walk)
    first_line = next(iter(_first_lines(tag)), "")
    return add_quote(
        walk.trail, Part([tag]), first_line=first_line, needs_attribution=needs_attribution,
    )


def _end_line(walk: _Walk) -> None:
    text = " ".join("".join(walk.line).split())
    if _has_words(text):
        part = Part(list(walk.line), text)
        add_line(walk.trail, text, part, is_attribution=walk.in_attribution)
        walk.met += 1
    walk.line.clear()


def _has_words(text: str) -> bool:
    # Drawn as nothing, as in `clean.py`.
    return bool(text.strip().strip("\u00ad\u034f\u200b\u200c\u200d\u2060\ufeff"))


def _shows_something(walk: _Walk, node: PageElement) -> bool:
    if not isinstance(node, Tag):
        return (
            isinstance(node, NavigableString) and not isinstance(node, PreformattedString)
            and _has_words(node)
        )
    if walk.is_left_out(node):
        return False
    if node.name == "img":
        return walk.is_picture(node)
    return any(_shows_something(walk, child) for child in node.contents)


def _is_blank_or_rule(node: PageElement) -> bool:
    if isinstance(node, Tag):
        return node.name in ("hr", "br")
    return isinstance(node, NavigableString) and not node.strip()


def _read_wrapper(walk: _Walk, tag: Tag) -> tuple[int, bool, bool]:
    """The characters before the first ``blockquote`` in a client's wrapper,
    whether there is one, and whether there are words after one."""
    before, has_quote, has_words_after = 0, False, False
    for child in tag.contents:
        if not isinstance(child, Tag):
            if _shows_something(walk, child):
                has_words_after = has_words_after or has_quote
                before += 0 if has_quote else len(child.strip())
            continue
        if walk.is_left_out(child) or set(child.get("class", "").lower().split()) & _SIGNATURES:
            continue
        if child.name == "blockquote":
            has_quote = True
            continue
        inside = _read_wrapper(walk, child)
        has_words_after = has_words_after or inside[2] or (has_quote and inside[0] > 0)
        before += 0 if has_quote else inside[0]
        has_quote = has_quote or inside[1]
    return before, has_quote, has_words_after


def _starts_outlook_history(tag: Tag) -> bool:
    found = tag.get("id", "").strip().lower()
    if found == _OUTLOOK_HEADER_ID:
        return True
    if found == "appendonsend":
        # Also in a mail with no history, where a company's footer can follow.
        after = [n for n in islice(tag.next_siblings, _MAX_SIBLINGS) if isinstance(n, Tag)]
        return any(
            n.get("id", "").strip().lower() == _OUTLOOK_HEADER_ID or _opens_with_header(n)
            for n in after
        )
    return (
        tag.name == "div" and _has_only_a_top_border(tag.get("style", ""))
        and _opens_with_header(tag)
    )


def _opens_with_header(tag: Tag) -> bool:
    lines = list(islice(_first_lines(tag), 4))
    return is_header_block(lines)


def _has_only_a_top_border(style: str) -> bool:
    if "border-top" not in style.lower():
        return False
    borders: dict[str, bool] = {}
    for declaration in style.lower().split(";"):
        name, _, value = declaration.partition(":")
        name = name.strip()
        sides = _SIDES if name == "border" else (name.removeprefix("border-"),)
        if sides[0] in _SIDES:
            drawn = bool(value.strip()) and not _NO_BORDER & set(value.split())
            borders.update(dict.fromkeys(sides, drawn))
    return [side for side, drawn in borders.items() if drawn] == ["top"]


def _first_lines(tag: Tag) -> Iterable[str]:
    """The lines with words at the start of an element."""
    parts: list[str] = []
    for node in islice(tag.descendants, _MAX_NODES):
        if not isinstance(node, Tag):
            if isinstance(node, NavigableString) and not isinstance(node, PreformattedString):
                parts.append(node[:_MAX_LINE_CHARS])
        elif node.name in _LINE_ENDS:
            line = " ".join("".join(parts).split())
            parts.clear()
            if _has_words(line):
                yield line
    line = " ".join("".join(parts).split())
    if _has_words(line):
        yield line
