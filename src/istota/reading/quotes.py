"""The quoted history of a mail: where it starts, and the text above it.

Runs on installs without the ``feeds`` extra, for
``transport/email/threads.py``.
"""

from __future__ import annotations

import re

# An attribution line, in the forms the common clients write: English
# ("On … wrote:"), German ("Am … schrieb …:") and French ("Le … a écrit :").
_ATTRIBUTION = re.compile(
    r"^\s*(On\b.*\bwrote:|Am\b.*\bschrieb\b.*:|Le\b.*\ba\s+écrit\s*:)\s*$",
    re.IGNORECASE,
)
# The tail of one a client wrapped, whose opening is up to two lines above.
_ATTRIBUTION_TAIL = re.compile(r"(\bwrote:|\bschrieb\b.*:|\ba\s+écrit\s*:)\s*$",
                               re.IGNORECASE)
_ATTRIBUTION_HEAD = re.compile(r"^\s*(On|Am|Le)\b", re.IGNORECASE)
_FORWARD = re.compile(
    r"^\s*(-{2,}\s*(Original Message|Forwarded message)\s*-{2,}"
    r"|Begin forwarded message:|_{8,}\s*$)",
    re.IGNORECASE,
)
# Outlook's quoted header block: a From: line followed by Sent: or Date:.
_HEADER_FROM = re.compile(r"^\s*From:\s", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\s*(Sent|Date):\s", re.IGNORECASE)


def new_text(body: str | None) -> str:
    """The part of a mail its sender wrote now, above the quoted history.

    Cut at an attribution line (wrapped over up to three lines included), a
    forwarded or original-message marker, Outlook's underscore rule or its
    ``From:``/``Sent:`` header block, with every ``>``-quoted line dropped.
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
        if _ATTRIBUTION.match(line) or _FORWARD.match(line):
            return kept, index, lines
        if _HEADER_FROM.match(line) and any(
            _HEADER_NEXT.match(following) for following in lines[index + 1:index + 4]
        ):
            return kept, index, lines
        if _ATTRIBUTION_TAIL.search(line):
            head = next(
                (back for back in (1, 2) if index - back >= 0
                 and _ATTRIBUTION_HEAD.match(lines[index - back])
                 and len(kept) >= back and kept[-back] == lines[index - back]),
                None,
            )
            if head is not None:
                del kept[-head:]
                return kept, index - head, lines
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
    return kept, len(lines), lines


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
