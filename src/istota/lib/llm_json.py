"""Where a markdown code fence starts and ends in *model* output (F38).

``toml_fence.py`` answers this for a file the **user** writes. This module is
the same question about a string the **model** wrote, and it takes that
module's two decisions verbatim because they were paid for once already:

**The four expressions this replaces had two different defects, and each
one had only its own.** That is worth stating exactly, because the shapes
look alike and the obvious summary — "none of them was anchored, so all of
them truncated" — is false for three of the four. It was written that way
first, and two reviewers caught it by executing the old expressions rather
than by reading them.

``context._parse_relevant_ids`` carried ``r"```(?:json)?\\s*\\n?(.*?)\\n?```"``.
Its closer is a **bare** backtick run — the ``\\n`` in front of it is
optional — so a block ended at the first run appearing anywhere after the
fence opened, a stray one inside the JSON the block was carrying included.
Measured: ``'```json\\n{"note": "run ```make``` first"}\\n```'`` came back as
``'{"note": "run '``. That is the truncation, and it lived in one file.

The three health OCR modules carried ``r"```(?:[a-zA-Z]+)?\\s*\\n(.*?)\\n```"``,
whose closer needs a newline immediately in front of the run — effectively a
line anchor on its leading side. Handed the same input it returns the whole
object, correctly. What it has instead is **the quadratic shape**:
``open(.*?)close`` gives every opener a fresh start position and each rescans
to EOF when no closer matches. Measured on repeated openers with no closer:
0.10s at 16 KB, 1.64s at 64 KB, **26.5s at 256 KB**. Those modules feed it
whole OCR responses, so the input size is the model's to choose.
``context``'s expression is *not* quadratic (0.000s on the same input),
because a bare run closes it and a document of openers supplies its own
closers.

So the two halves of the fix land in different files, and the health
conversion rests on the quadratic half plus the dedup. What the anchoring
costs the health sites is a narrowing — a decorated closer (``` ``` note ```)
and a line-leading run inside the body no longer end the block — mitigated by
the relaxed arm and the fallbacks below, and bounded by the fact that valid
JSON cannot contain a raw newline in a string, so a line-leading run cannot
occur inside a payload that would have parsed.

**The opener is anchored only where a wrong answer would be returned rather
than tried**, which is where this module departs from ``toml_fence``.
Anchoring it buys nothing against either defect above and costs a shape
models emit — "Here you go: ```json". ``find_fenced_block`` keeps the anchor,
because its two callers take its answer or fall through and a wrongly opened
block would *be* the answer. ``candidate_json_blocks`` tries its candidates in
order and discards one that will not parse, so it can afford the relaxed arm
and it needs it: measured, an opener sharing its line with prose that carries
a ``{`` made it fall through to the widest-``[...]`` arm, which matches a
bloodwork panel's *inner* biomarker array. That fragment used to come back as
the whole payload, silently losing ``drawn_at`` and ``lab_name``; ISSUE-455
marks it and the OCR modules now refuse it, so the cost of falling through is
an empty panel and a warning rather than a wrong one. Either way the relaxed
arm is what stops the fall-through. See :func:`iter_fenced_blocks`.

``session/result._CODE_FENCE_PATTERN`` is the fourth and is **not converted
at all**: it *removes* every fenced block rather than unwrapping one, and it
does so to decide whether leaked tool-call XML sits inside a code block, so
line-anchoring it would flag an inline `````<invoke````` as a malformed
result. It is not the quadratic shape either (0.002s on the same input), for
``context``'s reason. A comment there names this module and says both.

**The bounds are loose, for ``toml_fence``'s reason.** The expressions being
replaced had no ``^`` at all, so almost any bound is a narrowing and a
narrowing breaks input that used to work. The indent is unbounded, a marker
is three-or-more backticks, the trailing class is every whitespace but a
newline (a CRLF's ``\\r``, a pasted non-breaking space), and a leading BOM is
named separately because it is not ``\\s``. The one deliberate difference from
``toml_fence`` is that the opener's language tag is *optional* here, since a
model writes `````json``, ``````` and `````JSON`` interchangeably.

stdlib-only leaf; imports nothing from the package. Never raises.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import NamedTuple

# Whitespace that is not a line break, which is what carries a CRLF's `\r`
# and a pasted non-breaking space.
_FENCE_INDENT = r"[^\S\n]*"
_FENCE_TICKS = r"`{3,}"
# An opener takes exactly three: the `[^\n]*` after it takes any more, so the
# same lines match, and `{3,}` there backtracked against `[^\n]*` over a long
# run with no newline after it (ISSUE-1237).
_OPENER_TICKS = r"`{3}"

# Nothing may precede either marker on its line but whitespace (and, at the
# very start, a BOM). The opener's info string is unconstrained: a model
# writes ```json, ``` and ```JSON interchangeably, and an unrecognised tag
# must not turn a well-formed block into no block at all.
FENCE_OPEN_RE = re.compile(
    rf"^﻿?{_FENCE_INDENT}{_OPENER_TICKS}[^\n]*\n", re.MULTILINE,
)
FENCE_CLOSE_RE = re.compile(
    rf"^{_FENCE_INDENT}{_FENCE_TICKS}[^\S\n]*$", re.MULTILINE,
)

# A backtick run at the very start, used only by `strip_fences`'s
# single-line branch.
_LEADING_RUN_RE = re.compile(rf"\A{_FENCE_TICKS}")

_LANG_OPENERS: dict[str, re.Pattern[str]] = {}


def _find_relaxed_opener(text: str, pos: int) -> tuple[int, int] | None:
    """The first opener at or after ``pos`` with the line anchor dropped.

    ``(start, end)``, where ``end`` is past the newline ending the opener's
    line, so a marker sharing its line with the prose in front of it still
    opens a block. Used only by ``candidate_json_blocks``, and only as an
    arm *after* the anchored one: see the note on ``relaxed`` in
    :func:`iter_fenced_blocks` for why that direction is the safe one.

    Two ``find`` calls rather than an expression, because an unanchored
    expression is tried from every position: over a long backtick run with
    no newline after it, each start rescanned the rest of the line, with the
    GIL held throughout (ISSUE-1237). Where the first marker has no newline
    after it no later one can, so one miss ends the search.
    """
    start = text.find("```", pos)
    if start == -1:
        return None
    newline = text.find("\n", start)
    if newline == -1:
        return None
    return start, newline + 1


def _opener_for(lang: str | None) -> re.Pattern[str]:
    """The anchored opener to use. ``lang`` selects a tag-filtered one.

    A tag filter keeps ``{3,}``, since ```` ````json ```` has to match and
    the tag must follow the run directly. That stays linear: the literal
    after the run fails at once, so the run never trades characters with
    ``[^\\n]*``.
    """
    if lang is None:
        return FENCE_OPEN_RE
    key = lang.lower()
    cached = _LANG_OPENERS.get(key)
    if cached is None:
        cached = re.compile(
            rf"^﻿?{_FENCE_INDENT}{_FENCE_TICKS}{re.escape(key)}[^\n]*\n",
            re.MULTILINE | re.IGNORECASE,
        )
        _LANG_OPENERS[key] = cached
    return cached


def iter_opener_delimited_blocks(text: str) -> Iterator[str]:
    """Bodies delimited by one opener and the **next opener**, stripped.

    The malformed shape the closer-based walk cannot recover: the model
    forgot a closer and started a second block, so ``` ```json …```json … ```
    reads as one block running to the final closer and parses as nothing.
    The old ``finditer`` form recovered the first block there, because its
    closer was any ``\\n``-led run — which a following opener line is. This
    restores that one shape and only for ``candidate_json_blocks``, whose
    candidates are tried and discarded rather than returned.

    Linear: each search resumes past the previous opener's line, then
    consecutive pairs.
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        span = _find_relaxed_opener(text, pos)
        if span is None:
            break
        spans.append(span)
        pos = span[1]
    for opener, following in zip(spans, spans[1:]):
        yield text[opener[1]:following[0]].strip()


def iter_fenced_blocks(
    text: str, *, lang: str | None = None, relaxed: bool = False,
) -> Iterator[str]:
    """Yield each fenced block's body, stripped, in document order.

    Linear in ``len(text)``: every search resumes past the previous closer,
    and a failed closer search ends the walk — nothing after a position with
    no closer can have one either. That holds under ``relaxed`` too, since a
    later opener cannot start before the current one's line ends.

    ``relaxed`` drops the line anchor from the *opener* only, so a marker
    sharing its line with the prose in front of it ("Here you go: ```json")
    still opens a block. **The closer stays anchored either way, and that
    asymmetry is the whole design**: F38's defect is a block ending too
    early at a stray backtick run inside the JSON it was carrying, which is
    a fact about the closer. Anchoring the opener buys nothing against it
    and costs a shape models emit — one measured to make
    ``candidate_json_blocks`` fall through to its widest-``[...]`` arm,
    which matches a bloodwork panel's inner biomarker array and used to
    hand it back as the whole payload, losing ``drawn_at`` and ``lab_name``
    in silence (ISSUE-455; that fragment is now marked and refused).

    ``lang`` and ``relaxed`` do not combine, deliberately, and ``lang`` is
    ignored under ``relaxed``: the relaxed opener exists for one caller that
    passes no tag, and a second untested branch crossing the two is surface
    with no reader.
    """
    opener_re = None if relaxed else _opener_for(lang)
    pos = 0
    while True:
        if opener_re is None:
            span = _find_relaxed_opener(text, pos)
        else:
            match = opener_re.search(text, pos)
            span = None if match is None else match.span()
        if span is None:
            return
        closer = FENCE_CLOSE_RE.search(text, span[1])
        if closer is None:
            return
        yield text[span[1]:closer.start()].strip()
        pos = closer.end()


def find_fenced_block(text: str, *, lang: str | None = None) -> str | None:
    """The first fenced block's body, stripped, or ``None``.

    ``None`` means no opener, or an opener with no closer. A caller needing
    to tell those apart uses the two expressions directly.
    """
    for block in iter_fenced_blocks(text, lang=lang):
        return block
    return None


def strip_fences(text: str) -> str:
    """Unwrap a fence the text *starts* with, or return it stripped.

    Only a leading fence, which is what both copies this replaces did — a
    fence in the middle of a longer answer is left where it is, because the
    prose around it is what the caller was told to parse.

    **The tail is deliberately looser than the head**, and that is the one
    place this module keeps a bound ``toml_fence`` would not. Both replaced
    copies dropped a trailing backtick run wherever it sat, and both handled
    an opener with no closer at all by returning the rest — a truncated model
    response is an ordinary event. Line-anchoring the *opener* is what stops a
    stray run mid-document being read as a fence; an unanchored closer at the
    very end of a string that already began with a fence can truncate
    nothing, so tightening it would only lose parses.
    """
    s = text.strip()

    opener = FENCE_OPEN_RE.match(s)
    if opener is None:
        # A degenerate single-line ```{"a": 1}``` has no newline for the
        # opener to end on. Strip the runs off both ends, which is what
        # `memory.curation.prompt` did for this case.
        if _LEADING_RUN_RE.match(s) and "\n" not in s:
            return s.strip("`").strip()
        return s

    body = s[opener.end():]
    closer = FENCE_CLOSE_RE.search(body)
    if closer is not None:
        return body[:closer.start()].strip()

    # `rstrip` rather than a `{3,}\Z` search, which was quadratic over a long
    # run that stops short of the end (ISSUE-1237).
    trimmed = body.rstrip()
    without_run = trimmed.rstrip("`")
    if len(trimmed) - len(without_run) >= 3:
        trimmed = without_run
    return trimmed.strip()


class JsonCandidate(NamedTuple):
    """One candidate, and whether anything outside it could enclose it.

    ``whole`` is true for every arm the response itself delimits — a fenced
    block, the span between two openers, the whole text — since nothing
    outside those is part of the same structure. A bracket scan is a
    substring, so it is whole only when no opener of the *other* kind sits
    outside its span: see :func:`_scanned`.

    A caller that identifies its payload by a key can take a candidate
    either way, the key being what says the match is the answer. One that
    accepts a bare list has no such mark and cannot tell an inner array from
    the whole answer, so it takes a list from a whole candidate only
    (ISSUE-455).
    """

    text: str
    whole: bool


def _widest_span(text: str, opener: str, closer: str) -> tuple[int, int] | None:
    """The outermost pair: the first ``opener`` to the last ``closer`` after it.

    What a greedy ``\\{.*\\}`` with ``DOTALL`` finds, without the search
    retrying from every opener when no closer follows, which was quadratic
    over a long run of them (ISSUE-1237).
    """
    start = text.find(opener)
    end = text.rfind(closer)
    if start == -1 or end < start:
        return None
    return start, end + 1


def widest_object(text: str) -> str | None:
    """The outermost ``{ ... }`` substring of ``text``, or ``None``.

    For a caller with its own fallback after a fence, in place of a
    ``re.search(r"\\{.*\\}", text, re.DOTALL)`` of its own, which is
    quadratic over a run of ``{`` with no ``}`` after it.
    """
    span = _widest_span(text, "{", "}")
    if span is None:
        return None
    return text[span[0]:span[1]]


def _scanned(text: str, span: tuple[int, int], enclosing: str) -> JsonCandidate:
    """A bracket-scan candidate, whole unless something could enclose it.

    ``enclosing`` is the opener of the other kind. One outside the span is
    the signature of a structure the scan could not parse and this match may
    be a fragment of — the object around the array it matched, whether the
    object failed on prose carrying a brace or on the model stopping
    mid-response. With none outside it there is nothing the match could be
    an inner part of, and a bare payload the model wrapped in prose is a
    shape all three OCR callers have always read.

    Cheap and deliberately not a parser. Where prose *around* a genuine bare
    array carries a brace of its own the answer is the conservative one, and
    that is the residual :func:`candidate_json_blocks` states.
    """
    start, end = span
    outside = text[:start] + text[end:]
    return JsonCandidate(text[start:end], enclosing not in outside)


def candidate_json_blocks(text: str) -> list[JsonCandidate]:
    """JSON candidates to try in order, de-duplicated, order preserved.

    Every well-formed fenced block first, then every block whose opener
    shared its line with prose, then every span between one opener and the
    next, then the whole text, then the widest ``{ ... }`` substring, then
    the widest ``[ ... ]``. The model occasionally prepends prose ("Here are
    the biomarkers I found:") or fences its answer after being told not to.

    **The relaxed arm exists because the widest-substring arms are not the
    safety net they look like.** Where prose in front of the fence contains
    a ``{`` of its own, the widest-``{...}`` span reaches from that brace
    into the JSON and is invalid, and the widest-``[...]`` arm then answers
    with an *inner* array — which ``ocr._parse_llm_response`` accepts as a
    whole payload through its bare-list branch, so a panel comes back
    having silently lost ``drawn_at``, ``lab_name`` and ``panel_type``.
    Measured, on ``"The row {x} was unclear. Here: ```json\\n{...}\\n```"``.
    The arm restores the shapes the unanchored opener read; a *decorated
    closer* stays unread, since that is the narrowing the shared closer rule
    brings. :func:`iter_opener_delimited_blocks` is the third arm and covers
    the other shape the old ``finditer`` reached and the closer-based walk
    does not — a block whose closer the model forgot before starting another.

    **The strict arm is not made redundant by the relaxed one and the order
    matters**, which is worth saying because it looks redundant: a backtick
    run *mentioned* in the prose steals the relaxed opener, and the block
    then runs from that mention to the real fence's closer, swallowing the
    opener line and parsing as nothing. Measured over 400k random inputs,
    the strict arm contributes a block the relaxed arm does not in 0.76% of
    them, and "wrap it in ``` when you paste it back" is what that looks
    like in prose a model would write.

    **The widest pair carries a ``whole`` flag rather than being dropped or
    trusted** (ISSUE-455). A bracket scan can match a fragment of a larger
    structure — most often the inner array of an object whose own span did
    not parse — and the OCR modules used to take that through their
    bare-list branch, returning a panel with ``drawn_at``, ``lab_name`` and
    ``panel_type`` silently gone. Dropping the arms would cost the shape
    they were added for, a bare payload sitting in prose, which is why the
    flag is positional rather than per-arm: see :func:`_scanned`.

    The **residual is worth stating rather than implying**, and there are
    two. Where the trailing prose after a decorated closer carries a ``{`` or
    a ``[`` of its own, both widest-substring arms span past the fence and
    there is no parseable candidate at all — not a fragment, nothing.
    Reaching that one means changing the fence rule rather than the
    fallbacks. And a genuine bare array whose surrounding prose carries a
    brace is refused by the flag, since it is indistinguishable from the
    ISSUE-455 shape by anything short of a parser. Both end at the OCR
    modules' empty payload, which reaches the user as a warning — that
    visibility is what makes them accepted losses rather than the silent one
    above.

    A candidate the response delimits is trusted by arm, so a *fenced* bare
    array followed by the real envelope would still be taken as the answer.
    Contrived, and unmeasured; the arms are ordered on the assumption that a
    model's first well-formed block is its answer.
    """
    candidates: list[JsonCandidate] = [
        JsonCandidate(block, True) for block in iter_fenced_blocks(text)
    ]
    candidates.extend(
        JsonCandidate(block, True)
        for block in iter_fenced_blocks(text, relaxed=True)
    )
    candidates.extend(
        JsonCandidate(block, True)
        for block in iter_opener_delimited_blocks(text)
    )
    candidates.append(JsonCandidate(text.strip(), True))
    obj = _widest_span(text, "{", "}")
    if obj:
        candidates.append(_scanned(text, obj, "["))
    arr = _widest_span(text, "[", "]")
    if arr:
        candidates.append(_scanned(text, arr, "{"))

    # First arm wins on a tie, so a candidate two arms both reach keeps the
    # earlier arm's `whole` — the bare payload that is its own widest span
    # stays whole.
    seen: set[str] = set()
    unique: list[JsonCandidate] = []
    for candidate in candidates:
        if candidate.text and candidate.text not in seen:
            seen.add(candidate.text)
            unique.append(candidate)
    return unique
