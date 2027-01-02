"""The quoted history of a mail: where it starts, and the text above it.

Runs on installs without the ``feeds`` extra, for
``transport/email/threads.py``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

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
# <…> napisał(a):". It is known by the day or the date it opens with, or on one
# line by an email address: "W sprawie faktury 12/2026 Anna napisała:" is none.
_POLISH_BARE = re.compile(r"\bnapisał(a|\(a\))?\s*:\s*$", re.IGNORECASE)
_POLISH_BARE_HEAD = re.compile(
    r"^\s*((pon|wt|śr|czw|pt|sob|niedz|nd)\w*\.?,?\s+\d|\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\b)",
    re.IGNORECASE,
)
_ADDRESS = re.compile(r"\w@\w")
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
        if _POLISH_BARE_HEAD.match(line):
            return 1
        return _dated_lines(line, above, _POLISH_BARE_HEAD) or int(bool(_ADDRESS.search(line)))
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


# -- folding, for HTML and plain text alike -----------------------------------

# Apple Mail's marker as it is translated. Used for what is shown alone, and not
# for the cut above.
_FORWARDED_ELSEWHERE = re.compile(
    r"^\s*(Anfang der weitergeleiteten Nachricht|Début du message réexpédié|Początek przekazywanej wiadomości"
    r"|Inicio del mensaje reenviado|Inizio messaggio inoltrato|Inizio del messaggio inoltrato)\s*:",
    re.IGNORECASE,
)
_FORWARD_SUBJECT = re.compile(
    r"^\s*(\[[^\]]{0,40}\]\s*)?(FWD?|WG|TR|RV|PD|I|ENC|VB|VS|VL|DOORST)\s*:", re.IGNORECASE,
)
_MAX_LINE_CHARS = 1000
# An attribution over three lines, with a separator above it.
_HELD_LINES = 4


def is_forward_line(text: str) -> bool:
    """Whether a line says that the mail below it is forwarded.

    Any title between two rows of dashes counts when it is not a reply's, since
    a forward nobody recognised would be hidden.
    """
    if _FORWARDED.match(text) or _FORWARDED_ELSEWHERE.match(text):
        return True
    text = text.strip()
    return (
        text.startswith("----") and text.endswith("----") and bool(text.strip("- "))
        and not _REPLY_SEPARATOR.match(text)
    )


def is_reply_separator(text: str) -> bool:
    return bool(_REPLY_SEPARATOR.match(text))


def is_reply_line(text: str) -> bool:
    """Whether a line stands over a quoted mail: an attribution or a separator."""
    return bool(_attribution_lines(text, ())) or is_reply_separator(text)


@dataclass(frozen=True)
class _Line:
    text: str
    part: object
    is_signature: bool
    is_attribution: bool


@dataclass
class Trail:
    """What a walk over a mail has met so far, to find its trailing history.

    The walk reports the lines, pictures and quotes in order. What it passes as
    ``part`` is its own affair, and comes back from ``folded_parts``.
    """

    subject: str
    #: The newest lines, held back: they may be the attribution of a quote.
    held: list[_Line] = field(default_factory=list)
    folded: list[object] = field(default_factory=list)
    has_own: bool = False
    in_signature: bool = False
    has_forward: bool = False


def add_line(trail: Trail, text: str, part: object, *, is_attribution: bool = False) -> None:
    """A line with words that no client marked as quoted."""
    if is_forward_line(text):
        trail.has_forward = True
    if _SIGNATURE.match(text.strip()):
        trail.in_signature = True
    short = text if len(text) <= _MAX_LINE_CHARS else ""
    trail.held.append(_Line(short, part, trail.in_signature, is_attribution))
    if len(trail.held) > _HELD_LINES:
        _let_go(trail, 1)


def add_picture(trail: Trail) -> None:
    _let_go(trail, len(trail.held))
    if not trail.in_signature:
        _meet_own(trail)


def add_quote(
    trail: Trail, part: object, *, first_line: str, needs_attribution: bool = False,
) -> bool:
    """A quote. ``False`` when it is not one to fold, and the walk then reads
    what is in it as the sender's own."""
    length = _attribution_length(trail.held)
    if needs_attribution:
        words = " ".join(line.text for line in trail.held[len(trail.held) - length:])
        # "On the pier Carol wrote:" or a rule can stand over a passage the
        # sender cites.
        if not length or not (_DATED.search(words) or "original message" in words.lower()):
            return False
    if not length and is_forward_line(first_line):
        trail.has_forward = True
        return False
    _let_go(trail, len(trail.held) - length)
    trail.folded += [line.part for line in trail.held]
    trail.folded.append(part)
    trail.held.clear()
    # One above the quote says nothing about what stands below it.
    trail.in_signature = False
    return True


def folded_parts(trail: Trail) -> list[object]:
    """What to fold, in order. Empty when the history is the message: a forward,
    or nothing of the sender's own above it."""
    _let_go(trail, len(trail.held))
    if trail.has_forward or not trail.has_own or _FORWARD_SUBJECT.match(trail.subject):
        return []
    return trail.folded


def _let_go(trail: Trail, count: int) -> None:
    """Take the oldest held lines for what they are."""
    for line in trail.held[:count]:
        if not line.is_signature:
            _meet_own(trail)
    del trail.held[:count]


def _meet_own(trail: Trail) -> None:
    """The sender's own words or picture: a quote above them is answered there."""
    trail.has_own = True
    trail.folded.clear()


def _attribution_length(held: list[_Line]) -> int:
    length = 0
    while length < len(held) and held[-1 - length].is_attribution:
        length += 1
    texts = [line.text for line in reversed(held)]
    if not length and texts:
        length = _attribution_lines(texts[0], texts[1:3])
    if length < len(texts) and _REPLY_SEPARATOR.match(texts[length]):
        length += 1
    return length
