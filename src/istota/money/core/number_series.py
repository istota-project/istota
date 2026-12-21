"""Invoice number patterns (spec money-currencies-and-eu-invoice-content, section 6).

An entity's ``number_pattern`` is literal text from ``[A-Za-z0-9/_.-]`` with
the tokens ``{seq}`` or ``{seq:N}`` (exactly once), ``{yyyy}`` and ``{mm}``.
``''`` is the legacy global ``INV-000001`` sequence, which this module does
not handle. The sequence resets yearly with ``{yyyy}`` and monthly with
``{mm}``, through the series key. Pure functions; the allocator that reads the
store is ``invoicing.allocate_number``.

This is the authoritative copy of the pattern rules. ``web/src/lib/money/
numberPattern.ts`` repeats them so a message lands on the field before a
save, and ``web/src/lib/money/numberPatternCases.json`` is the table of
patterns and verdicts both test suites read: a rule changed here changes
there first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

# FA(3) P_2 holds at most 256 characters.
MAX_NUMBER_CHARS = 256
# The digits counted for {seq} in the length check: a billion invoices.
SEQ_DIGITS_FOR_LENGTH = 9
MAX_SEQ_WIDTH = 20
# The legacy series' numbers start with this; a pattern may not, since every
# INV- parser in the tree would read a series number as a legacy one.
LEGACY_PREFIX = "INV-"

_LITERAL_CHAR = re.compile(r"[A-Za-z0-9/_.\-]")
# [0-9], not \d, which would read another script's digits as a width.
_SEQ_TOKEN = re.compile(r"seq(?::([0-9]{1,2}))?")


class PatternError(ValueError):
    """A number pattern that cannot be used, with the reason as its message."""


@dataclass(frozen=True)
class Part:
    kind: str  # "literal" | "seq" | "yyyy" | "mm"
    text: str = ""
    width: int = 0


def parse_pattern(pattern: str) -> list[Part]:
    """The pattern's parts, or :class:`PatternError` naming what is wrong."""
    parts: list[Part] = []
    literal: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "{":
            end = pattern.find("}", i + 1)
            if end < 0:
                raise PatternError("a { has no closing }")
            token = pattern[i + 1:end]
            if literal:
                parts.append(Part("literal", "".join(literal)))
                literal = []
            parts.append(_token_part(token))
            i = end + 1
            continue
        if char == "}":
            raise PatternError("a } has no opening {")
        if not _LITERAL_CHAR.fullmatch(char):
            raise PatternError(
                f"{char!r} is not allowed; use letters, digits and / _ . - between the tokens"
            )
        literal.append(char)
        i += 1
    if literal:
        parts.append(Part("literal", "".join(literal)))
    _check_parts(parts)
    return parts


def _token_part(token: str) -> Part:
    if token in ("yyyy", "mm"):
        return Part(token)
    match = _SEQ_TOKEN.fullmatch(token)
    if match is None:
        raise PatternError(f"{{{token}}} is not a token; use {{seq}}, {{seq:N}}, {{yyyy}} or {{mm}}")
    width = int(match.group(1)) if match.group(1) else 0
    if match.group(1) is not None and not 1 <= width <= MAX_SEQ_WIDTH:
        raise PatternError(f"{{seq:N}} pads to 1 to {MAX_SEQ_WIDTH} digits")
    return Part("seq", width=width)


def _check_parts(parts: list[Part]) -> None:
    kinds = [part.kind for part in parts]
    if kinds.count("seq") != 1:
        raise PatternError("{seq} must appear exactly once")
    if "mm" in kinds and "yyyy" not in kinds:
        raise PatternError("{mm} needs {yyyy} too, or the numbers repeat every year")
    if parts[0].kind == "literal" and parts[0].text.startswith(LEGACY_PREFIX):
        raise PatternError(
            f"{LEGACY_PREFIX} begins the shared INV-000001 sequence's numbers; use another prefix"
        )
    if _longest(parts) > MAX_NUMBER_CHARS:
        raise PatternError(f"its numbers could be longer than {MAX_NUMBER_CHARS} characters")


def _longest(parts: list[Part]) -> int:
    widths = {"yyyy": 4, "mm": 2}
    total = 0
    for part in parts:
        if part.kind == "literal":
            total += len(part.text)
        elif part.kind == "seq":
            total += max(part.width, SEQ_DIGITS_FOR_LENGTH)
        else:
            total += widths[part.kind]
    return total


def pattern_error(pattern: str) -> str | None:
    """Why ``pattern`` cannot be used, or None. ``''`` (the legacy series) is fine."""
    if not pattern:
        return None
    try:
        parse_pattern(pattern)
    except PatternError as exc:
        return str(exc)
    return None


def file_stem(number: str) -> str:
    """A number as its PDF's name holds it: ``/`` is the one character it cannot."""
    return number.replace("/", "_")


def same_file_names(pattern: str, other: str) -> bool:
    """Whether two patterns differ only by ``/`` against ``_`` or by ``{seq}``'s padding."""
    if not other or pattern_error(pattern) or pattern_error(other):
        return False

    def shape(value: str) -> list[tuple[str, str]]:
        return [(part.kind, file_stem(part.text)) for part in parse_pattern(value)]

    return shape(pattern) == shape(other)


def render(pattern: str, issue_date: date, seq: int) -> str:
    out: list[str] = []
    for part in parse_pattern(pattern):
        if part.kind == "literal":
            out.append(part.text)
        elif part.kind == "seq":
            out.append(str(seq).zfill(part.width))
        elif part.kind == "yyyy":
            out.append(f"{issue_date.year:04d}")
        else:
            out.append(f"{issue_date.month:02d}")
    return "".join(out)


def series_key(entity_key: str, pattern: str, issue_date: date) -> str:
    """``<entity>:<yyyy>-<mm>``, ``<entity>:<yyyy>`` or ``<entity>``, from the issue date."""
    kinds = {part.kind for part in parse_pattern(pattern)}
    if "mm" in kinds:
        return f"{entity_key}:{issue_date.year:04d}-{issue_date.month:02d}"
    if "yyyy" in kinds:
        return f"{entity_key}:{issue_date.year:04d}"
    return entity_key


def _regex(pattern: str) -> re.Pattern:
    pieces: list[str] = []
    for part in parse_pattern(pattern):
        if part.kind == "literal":
            pieces.append(re.escape(part.text))
        elif part.kind == "seq":
            digits = f"[0-9]{{{part.width},}}" if part.width else "[0-9]+"
            pieces.append(f"(?P<seq>{digits})")
        elif part.kind == "yyyy":
            pieces.append("[0-9]{4}")
        else:
            pieces.append("[0-9]{2}")
    return re.compile("".join(pieces))


def could_render(pattern: str, number: str) -> bool:
    """Whether some issue date and sequence number could make ``pattern`` render ``number``.

    Generous on purpose (any four digits for a year, any digits for the
    sequence): the store refuses a pattern on this, and a refusal it did not
    need is cheaper than an invoice number issued twice.
    """
    return _regex(pattern).fullmatch(number) is not None


def could_share_file_name(pattern: str, number: str) -> bool:
    """`could_render`, read as PDF names, where ``/`` and ``_`` are alike."""
    return could_render(file_stem(pattern), file_stem(number))


def seq_of(pattern: str, number: str, issue_date: date) -> int | None:
    """The sequence number ``pattern`` gives ``number`` on ``issue_date``, or None if it does not."""
    match = _regex(pattern).fullmatch(number)
    if match is None:
        return None
    seq = int(match.group("seq"))
    if seq < 1 or render(pattern, issue_date, seq) != number:
        return None
    return seq
