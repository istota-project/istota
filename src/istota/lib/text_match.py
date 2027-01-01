"""Literal search terms, SQLite predicates and plain-text snippet offsets."""

import functools
import re
import unicodedata
from dataclasses import dataclass

MARK_OPEN = "\ue000"
MARK_CLOSE = "\ue001"
_FTS_PUNCTUATION = frozenset('*^:()-+"')
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass(frozen=True)
class Term:
    text: str
    phrase: bool = False


def only_punctuation(value: str) -> bool:
    """A term with nothing to match: FTS operator characters and space only."""
    return all(c in _FTS_PUNCTUATION or c.isspace() for c in value)


def fts5_quote(value: str) -> str:
    """``value`` as one FTS5 string, an embedded ``"`` doubled. Without the
    doubling, an odd number of quotes leaves the string open and ``MATCH``
    raises a syntax error."""
    return '"' + value.replace('"', '""') + '"'


def parse_query(q: str, *, phrases: bool = True, max_terms: int = 8) -> list[Term]:
    query = unicodedata.normalize("NFC", q[:200])
    pattern = r'"([^"]*)"|(\S+)' if phrases else r'(\S+)'
    terms = []
    for match in re.finditer(pattern, query):
        if len(terms) >= max_terms:
            break
        phrase = phrases and match.group(1) is not None
        value = (match.group(1) if phrase or not phrases else match.group(2)).strip()
        if value and not only_punctuation(value):
            terms.append(Term(value, phrase))
    return terms


# Letters NFKD leaves whole. Applied after casefold, so lower case only;
# `web/src/lib/location-search.ts` carries the same table. Final sigma is a
# no-op here (casefold already maps it) and needed there (toLowerCase keeps it).
_FOLD_TABLE = str.maketrans(
    {"ł": "l", "đ": "d", "ø": "o", "ß": "ss", "æ": "ae", "œ": "oe", "ı": "i", "ς": "σ"}
)


def _is_mark(c: str) -> bool:
    # Every mark, spacing ones included, as the TypeScript side's `\p{M}`.
    return unicodedata.category(c).startswith("M")


@functools.lru_cache(maxsize=4096)
def _fold_char(c: str) -> str:
    decomposed = unicodedata.normalize("NFKD", c)
    stripped = "".join(d for d in decomposed if not _is_mark(d))
    return stripped.casefold().translate(_FOLD_TABLE)


def fold_with_map(s: str) -> tuple[str, list[int]]:
    """``fold_text(s)`` and, for each folded character, the index of the code
    point in ``s`` it came from.

    Folding one code point at a time gives the same string as folding the
    whole text: casefold and the table act per character, and the only
    thing NFKD reorders is marks, which are dropped.
    """
    folded = []
    source = []
    for index, char in enumerate(s):
        piece = _fold_char(char)
        folded.append(piece)
        source.extend([index] * len(piece))
    return "".join(folded), source


def fold_text(s: str) -> str:
    """Case- and accent-blind form of ``s``: NFKD, marks dropped,
    casefolded, then the table above (``Łódź`` → ``lodz``)."""
    return fold_with_map(s)[0]


def _check_mode(mode: str) -> None:
    if mode not in ("strict", "relaxed"):
        raise ValueError(f"unknown match mode: {mode!r}")


def fts5_match(terms: list[Term], mode: str) -> str:
    _check_mode(mode)
    quoted = []
    for term in terms:
        quoted.append(fts5_quote(term.text) + ("" if term.phrase else "*"))
    return (" " if mode == "strict" else " OR ").join(quoted) or '""'


def like_predicate(columns: list[str], terms: list[Term], mode: str) -> tuple[str, list[str]]:
    _check_mode(mode)
    for column in columns:
        if not re.fullmatch(r"[a-z_][a-z0-9_.]*", column):
            raise ValueError(f"invalid search column: {column!r}")
    if not terms or not columns:
        return "0", []
    predicates = []
    params = []
    for term in terms:
        value = term.text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        predicates.append("(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in columns) + ")")
        params.extend([f"%{value}%"] * len(columns))
    return (" AND " if mode == "strict" else " OR ").join(predicates), params


def text_matches(text: str | None, terms: list[Term], mode: str, *, fold: bool = False) -> bool:
    """Whether every term (``relaxed``: some term) is somewhere in ``text``.
    ``fold=True`` compares through ``fold_text``, and a term that folds to
    nothing is left out."""
    _check_mode(mode)
    if not text or not terms:
        return False
    if fold:
        folded = fold_text(text)
        needles = [needle for needle in (fold_text(term.text) for term in terms) if needle]
        found = [needle in folded for needle in needles]
        return bool(found) and (all(found) if mode == "strict" else any(found))
    value = text.translate(_ASCII_LOWER)
    matches = [term.text.translate(_ASCII_LOWER) in value for term in terms]
    return all(matches) if mode == "strict" else any(matches)


def says_name(text: str, name: str) -> bool:
    """Whether ``text`` holds ``name`` as whole words, in any case."""
    name = name.strip()
    # A one-character name would be matched by an article.
    if len(name) < 2:
        return False
    return re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, flags=re.IGNORECASE) is not None


def terms_to_plain(terms: list[Term]) -> str:
    return " ".join(term.text for term in terms)


def _offsets(marked: list[bool]) -> list[list[int]]:
    spans = []
    start = None
    for i, active in enumerate([*marked, False]):
        if active and start is None:
            start = i
        elif not active and start is not None:
            spans.append([start, i])
            start = None
    return spans


def markers_to_offsets(s: object) -> tuple[str, list[list[int]]]:
    raw = str(s) if s else ""
    chars = []
    spans = []
    start = None
    for char in raw:
        if char == MARK_OPEN:
            start = len(chars)
        elif char == MARK_CLOSE:
            if start is not None:
                spans.append((start, len(chars)))
                start = None
        else:
            chars.append(char)
    marked = [False] * len(chars)
    for start, end in spans:
        marked[start:end] = [True] * (end - start)
    normalized = []
    flags = []
    # Map the offsets while collapsing whitespace, so line breaks never shift marks.
    for match in re.finditer(r"\s+|\S+", "".join(chars)):
        value = match.group()
        if value.isspace():
            if normalized and match.end() < len(chars):
                normalized.append(" ")
                flags.append(any(marked[match.start():match.end()]))
        else:
            normalized.extend(value)
            flags.extend(marked[match.start():match.end()])
    return "".join(normalized), _offsets(flags)


def _folded_matches(value: str, terms: list[Term]) -> list[tuple[int, int]]:
    folded, source = fold_with_map(value)
    matches = []
    for term in terms:
        needle = fold_text(" ".join(term.text.split()))
        if not needle:
            continue
        for m in re.finditer(re.escape(needle), folded):
            start = source[m.start()]
            end = source[m.end() - 1] + 1
            # A mark folds to nothing; keep it with its base letter.
            while end < len(value) and _is_mark(value[end]):
                end += 1
            matches.append((start, end))
    return matches


def make_snippet(
    text: object, terms: list[Term], width: int = 160, *, fold: bool = False,
) -> tuple[str, list[list[int]]]:
    """A window of ``text`` around the first match, and the match offsets in
    code points. ``fold=True`` matches through ``fold_text`` (case- and
    accent-blind) and maps each match back onto the original characters."""
    raw = str(text) if text else ""
    value = " ".join(raw.replace(MARK_OPEN, "").replace(MARK_CLOSE, "").split())
    if not value or width <= 0:
        return "", []
    if fold:
        matches = _folded_matches(value, terms)
    else:
        matches = []
        for term in terms:
            needle = " ".join(term.text.split())
            if needle:
                matches.extend((m.start(), m.end()) for m in re.finditer(re.escape(needle), value, re.IGNORECASE))
    first = min((start for start, _ in matches), default=0)
    lo = max(0, first - width // 2)
    if lo:
        while lo < first and value[lo - 1] != " ":
            lo += 1
    if lo == first:
        while lo > 0 and value[lo - 1] != " ":
            lo -= 1
    hi = min(len(value), lo + width)
    if hi < len(value):
        while hi > first and value[hi] != " ":
            hi -= 1
    first_end = max((end for start, end in matches if start == first), default=first + 1)
    if hi < first_end:
        hi = first_end
        while hi < len(value) and value[hi] != " ":
            hi += 1
    while lo < hi and value[lo] == " ":
        lo += 1
    while hi > lo and value[hi - 1] == " ":
        hi -= 1
    snippet = ("…" if lo else "") + value[lo:hi] + ("…" if hi < len(value) else "")
    flags = [False] * len(snippet)
    shift = int(lo > 0)
    for start, end in matches:
        if lo <= start < end <= hi:
            flags[start - lo + shift:end - lo + shift] = [True] * (end - start)
    return snippet, _offsets(flags)
