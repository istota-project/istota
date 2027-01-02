"""The quoted history of a mail: where it starts, and the text above it.

Runs on installs without the ``feeds`` extra, for
``transport/email/threads.py``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# An attribution line, in the forms the common clients write: English
# ("On … wrote:"), German ("Am … schrieb …:") and French ("Le … a écrit :").
# Every form here and below ends in a colon, and `_attribution_lines` asks for
# that first: without it some of these patterns are quadratic on a long line.
_ATTRIBUTION = re.compile(
    r"^\s*(On\b.*\bwrote:|Am\b.*\bschrieb\b.*:|Le\b.*\ba\s+écrit\s*:)\s*$",
    re.IGNORECASE,
)
# The tail of one a client wrapped, whose opening is up to two lines above.
_ATTRIBUTION_TAIL = re.compile(r"(\bwrote:|\bschrieb\b.*:|\ba\s+écrit\s*:)\s*$",
                               re.IGNORECASE)
_ATTRIBUTION_HEAD = re.compile(r"^\s*(On|Am|Le)\b", re.IGNORECASE)
# Polish, Spanish and Italian. "Il medico ha scritto:" is an ordinary sentence,
# so a line in these counts only with a digit or an email address.
_DATED_ATTRIBUTION = re.compile(
    r"^\s*(W\s+dniu\b.*\b(pisze|napisał(a|\(a\))?)|El\b.*\bescribió|Il\b.*\bha\s+scritto)\s*:\s*$",
    re.IGNORECASE,
)
# The tail of a wrapped one, and how the line it began on opens.
_DATED_WRAPPED = (
    (re.compile(r"\b(pisze|napisał(a|\(a\))?)\s*:\s*$", re.IGNORECASE),
     re.compile(r"^\s*W\s+dniu\b", re.IGNORECASE)),
    (re.compile(r"\bescribió\s*:\s*$", re.IGNORECASE), re.compile(r"^\s*El\b", re.IGNORECASE)),
    (re.compile(r"\bha\s+scritto\s*:\s*$", re.IGNORECASE), re.compile(r"^\s*Il\b", re.IGNORECASE)),
)
# Gmail's Polish one has no first word of its own: "pon., 5 sty 2026 o 12:00 Jan
# <…> napisał(a):". A wrapped one is known by the day or the date it opens with.
_POLISH_BARE = re.compile(r"\bnapisał(a|\(a\))?\s*:\s*$", re.IGNORECASE)
_POLISH_BARE_HEAD = re.compile(
    r"^\s*((pon|wt|śr|czw|pt|sob|niedz|nd)\w*\.?,?\s+\d|\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\b)",
    re.IGNORECASE,
)
_DATED = re.compile(r"\d|\w@\w")
# Not after a single letter: "5.01.2026 r.", "12:00 p. m.".
_SENTENCE_END = re.compile(r"(?<!\b\w)[.!?…]\s*$")

_FORWARDED = re.compile(
    r"^\s*(-{2,}\s*Forwarded message\s*-{2,}|Begin forwarded message:)", re.IGNORECASE,
)
_REPLY_SEPARATOR = re.compile(
    r"^\s*(-{2,}\s*Original Message\s*-{2,}|_{8,}\s*$)", re.IGNORECASE,
)
# Outlook's quoted header block: a From: line followed by Sent: or Date:.
_HEADER_FROM = re.compile(r"^\s*From:\s", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\s*(Sent|Date):\s", re.IGNORECASE)


def new_text(body: str | None) -> str:
    """The part of a mail its sender wrote now, above the quoted history.

    Cut at an attribution line in one of six languages (wrapped over up to
    three lines included), a forwarded or original-message marker, Outlook's
    underscore rule or its ``From:``/``Sent:`` header block, with every
    ``>``-quoted line dropped.
    Otherwise every later reply quoting a question to the bot would ask it
    again. A client quoting in some other form is read as new text.
    """
    kept, _cut, _lines = _cut_quoted(body)
    return "\n".join(kept)


def _cut_quoted(body: str | None) -> tuple[list[str], int, list[str]]:
    """`new_text`'s walk: the kept lines, the index the quoted history starts
    at (the line count when there is none), and the body's lines."""
    lines = (body or "").splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        above = [
            lines[index - back] if len(kept) >= back and kept[-back] == lines[index - back] else None
            for back in (1, 2)
        ]
        length = _attribution_lines(line, above)
        if length == 1 or _FORWARDED.match(line) or _REPLY_SEPARATOR.match(line):
            return kept, index, lines
        if is_header_block(lines[index:index + 4]):
            return kept, index, lines
        if length:
            del kept[-(length - 1):]
            return kept, index - length + 1, lines
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return kept, len(lines), lines


def _attribution_lines(line: str, above: Sequence[str | None]) -> int:
    """How many lines the attribution that ends with ``line`` takes, 0 for none.

    ``above`` is up to two lines over it, the nearest first, ``None`` for one
    it cannot have been wrapped from.
    """
    if not line.rstrip().endswith(":"):
        return 0
    if _ATTRIBUTION.match(line):
        return 1
    if _ATTRIBUTION_TAIL.search(line):
        for length, head in enumerate(above, 2):
            if head is not None and _ATTRIBUTION_HEAD.match(head):
                return length
    if line.lstrip().startswith(">"):
        return 0
    if _DATED_ATTRIBUTION.match(line):
        return 1 if _DATED.search(line) else 0
    for tail, opening in _DATED_WRAPPED:
        if tail.search(line):
            length = _dated_lines(line, above, opening)
            if length:
                return length
    if _POLISH_BARE.search(line):
        return _dated_lines(line, above, _POLISH_BARE_HEAD) or int(bool(_DATED.search(line)))
    return 0


def _dated_lines(line: str, above: Sequence[str | None], opening: re.Pattern) -> int:
    """`_attribution_lines` for a wrapped one that needs a digit or an address."""
    wrapped = line
    for length, head in enumerate(above, 2):
        # A line that ends a sentence was not wrapped there.
        if head is None or _SENTENCE_END.search(head):
            return 0
        wrapped = f"{head} {wrapped}"
        if opening.match(head):
            return length if _DATED.search(wrapped) else 0
    return 0


def is_header_block(lines: Sequence[str]) -> bool:
    """Whether these lines open with Outlook's header over a quoted mail."""
    return bool(lines) and bool(_HEADER_FROM.match(lines[0])) and any(
        _HEADER_NEXT.match(line) for line in lines[1:4]
    )


#: The signature separator, RFC 3676's ``-- `` or the bare form clients write.
_SIGNATURE = re.compile(r"^--\s?$")


def split_new_text(body: str | None) -> tuple[str, str]:
    """A mail's body as the mail card shows it: the new text, and the rest
    (the signature, then the quoted history) behind "Show quoted text".

    Cut where `new_text` cuts. Unlike `new_text`, ``>`` lines above the cut
    are kept in place: an inline reply answers them line by line, and a card
    that dropped them would show answers to nothing. The signature is a
    display matter too and does not change what intake reads as addressed.
    """
    _kept, cut, lines = _cut_quoted(body)
    kept, rest = lines[:cut], lines[cut:]
    for index, line in enumerate(kept):
        if _SIGNATURE.match(line):
            rest = kept[index:] + rest
            kept = kept[:index]
            break
    return "\n".join(kept).strip(), "\n".join(rest).strip()
