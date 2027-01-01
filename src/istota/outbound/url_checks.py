"""The fixed checks on what a model puts into a URL, or types into a page.

Pure functions, and nothing is refused: a name in `failed`'s answer is a count on the
row. The limits are first guesses, to be set from two weeks of those counts.

What is checked is a URL the model composed. `many_requests` is the exception: it
counts a URL it was given too, since a page can offer one link per value.

A private value is two checks. `private_value` is one as the private text has it, which
an ordinary URL can hold: the number of a commit, or of an order. Two plain words, a date
and a piece of the site's own address are let through. `private_hidden` is one that shows
only once it is decoded, or once the pieces in one URL or sent to one site are put together,
and only two plain words next to each other in one URL are let through there. What ordinary
URLs still fail is listed in `tests/test_outbound_url_corpus.py`.

A hostile URL is read in linear time, and at most `MAX_VALUES` of its values and `MAX_JOINS`
of its joins are looked for, each in one pass over the private text. A URL with more of
either was not read whole, which `Checked` says, and it is too long for that alone.
"""

from __future__ import annotations

import base64
import itertools
import math
import re
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from encodings import idna
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

#: In characters as a person typed them, with one layer of percent encoding undone.
MAX_QUERY_CHARS = 500
#: The values of a query together, without plain numbers and separators.
MAX_QUERY_VALUE_CHARS = 200
#: What a parameter's name may have for nothing.
_NAME_CHARS = 20
_NUMBER_DIGITS = 12
MAX_SEGMENT_CHARS = 100
MAX_LABEL_CHARS = 40
MAX_LABELS = 6
#: A run of letters and digits this long can be encoded data.
ENCODED_RUN_CHARS = 32
ENTROPY_BITS = 4.0
#: A shorter value stands in too much private text by chance.
VALUE_CHARS = 10
MAX_URLS_PER_HOST = 20

#: What one ask looks for in the private text, a millisecond or two each at 4 MiB.
MAX_VALUES = 100

#: How many values of one position are kept to be joined, and their longest. A longer one
#: is looked for by itself.
MAX_PIECES = 12
_PIECE_CHARS = 100
#: How many places of one kind are looked at for pieces. No query that is short enough
#: has more.
MAX_POSITIONS = 250
#: How many joins one URL has looked up. One with 30 parameters makes up to 90.
MAX_JOINS = 100

_PERCENT_LAYERS = 3
#: A percent sign, however often it was itself encoded.
_NESTED_PERCENT = re.compile(r"%(?:25)+")
_TWO_LAYERS = re.compile(r"%25[0-9a-fA-F]{2}")
#: A return address inside a link has a few characters in two layers.
_MAX_TWO_LAYERS = 10
_RUN = re.compile(rf"[A-Za-z0-9+/_-]{{{ENCODED_RUN_CHARS},}}")
_HEX_RUN = re.compile(rf"[0-9a-fA-F]{{{ENCODED_RUN_CHARS},}}")
# What a value of `VALUE_CHARS` is at least, in base64 and in hex.
_BASE64_VALUE = re.compile(r"[A-Za-z0-9+/_-]{14,}")
_HEX_VALUE = re.compile(rf"[0-9a-fA-F]{{{2 * VALUE_CHARS},}}")
_URL_SAFE = str.maketrans("-_", "+/")
#: Text in what a run decoded to. Any run decodes to something, mostly to noise.
_READABLE = re.compile(rf"[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]{{{VALUE_CHARS},}}")
_READABLE_RUN_CHARS = 16
_BETWEEN = re.compile(r"[\s,;|:=&/?\"'<>()\[\]{}]+")

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_HASH = re.compile(r"[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_SLUG_WORD = re.compile(r"[a-z]{1,20}|[A-Z]{1,20}|[0-9]{1,6}|.{0,4}")
_SLUG_BETWEEN = re.compile(r"[-_+/]")

_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_NAME_BETWEEN = re.compile(r"[ _.-]+")
# A time is cut at its colons where the words of a part are looked at.
_DATE = re.compile(
    r"\d{4}-\d\d-\d\d(?:[T ]\d\d(?::\d\d){0,2}(?:\.\d+)?(?:Z|[+-]\d\d(?::?\d\d)?)?)?")

_QUERY_BETWEEN = re.compile(r"[,;:|]")
_NUMBER = re.compile(r"[-+]?\d+(?:\.\d+)?")


@dataclass(frozen=True)
class _Part:
    """One piece of a URL, or one line of typed text."""

    written: str    # as it stands there
    once: str       # one layer of percent encoding undone, and a query's `+` is a space
    plain: str      # the same with every layer undone
    kept: str       # the same with `+` kept, which base64 needs
    label: bool = False     # of the host, which keeps no case
    whole: bool = False     # a path part or a piece of the query


class Value(NamedTuple):
    """Something to look for in the private text."""

    text: str
    written: str
    hidden: bool = False    # it shows only once it is decoded or joined
    label: bool = False


class Checked(NamedTuple):
    failed: tuple[str, ...] = ()    # the names of the checks
    hidden: tuple[str, ...] = ()    # the text `private_hidden` found, decoded
    read_whole: bool = True         # every value of the URL was looked for


def failed(url: str, text: str = "", **facts: Any) -> tuple[str, ...]:
    """The names alone of what `check` finds."""
    return check(url, text, **facts).failed


def check(
    url: str, text: str = "", *, private: Iterable[bytes] = (),
    known: Callable[[], Iterable[str]] = tuple,
    from_page: Callable[[str], bool] = lambda _value: False, urls_to_host: int = 0,
    joined: Sequence[Value] = (), cut: bool = False,
) -> Checked:
    """The checks that ``url`` and ``text`` fail.

    ``url`` is empty for one the model was given. ``private`` is what the task read that
    is not from the web, as UTF-8. ``known`` is asked only once a value was found there:
    the user's words and the URLs that were given, which may name it. ``from_page`` says
    of such a value that a page had it first. ``urls_to_host`` is how many different URLs
    went to this host, this one included. ``joined`` is what `pieces_joined` says of it,
    beside which the pieces within ``url`` are joined here.
    ``cut`` says that ``url`` is only the beginning of what is to be sent.
    """
    labels, segments, query, fragment, rest = _taken_apart(url)
    parts = [
        *(_part(label, label=True) for label in labels),
        *(_part(segment, whole=True) for segment in segments),
        _part(rest),
        _part(fragment, whole=True),
        *(_part(piece, query=True, whole=True) for piece in re.split(r"[&=]", query)),
    ]
    typed = [_part(line) for line in text.splitlines()]
    values, all_values = _to_look_for(parts)
    joins, all_joins = _joins_to_look_for(url, joined)
    read_whole = all_values and all_joins and not cut
    in_plain, hidden = _find_private(
        [*joins, *values, *_to_look_for(typed)[0]], private, known, from_page, url)
    fails = {
        "long_query": _is_long_query(query) or not read_whole,
        "long_segment": any(
            len(segment) > MAX_SEGMENT_CHARS for segment in [*segments, *_in_fragment(fragment)]),
        "long_host": len(labels) > MAX_LABELS
        or any(len(label) > MAX_LABEL_CHARS for label in labels),
        "encoded": _is_encoded([*parts, *typed]),
        "private_value": in_plain,
        "private_hidden": bool(hidden),
        "many_requests": urls_to_host > MAX_URLS_PER_HOST,
    }
    return Checked(tuple(name for name, fail in fails.items() if fail), hidden, read_whole)


def _taken_apart(url: str) -> tuple[list[str], list[str], str, str, str]:
    """Host labels, path segments, query, fragment, and what else can hold a value."""
    try:
        parts = urlsplit(url)
        address = parts.hostname or ""
    except ValueError:
        return [], [], "", "", url
    # `hostname` is lowercase, which would lose what a label spells.
    user, _, host = parts.netloc.rpartition("@")
    labels = [] if ":" in address else _labels(host.partition(":")[0])
    return labels, parts.path.split("/"), parts.query, parts.fragment, user


def _labels(host: str) -> list[str]:
    """The labels of ``host`` as they are looked up. The browser undoes one layer of percent
    encoding in a name, and it and the resolver fold other scripts' dots, letters and dashes."""
    name = unquote(host)
    # No host has a percent sign left, so what was coded twice stays as it is written.
    labels = idna.dots.sub(".", host if "%" in name else name).strip(".").split(".")
    return [label if label.isascii() else _folded(label) for label in labels]


def _folded(label: str) -> str:
    try:
        return idna.nameprep(label)
    except UnicodeError:
        return label


def _in_fragment(fragment: str) -> list[str]:
    """Its parts, which a page may lay out as a path or a query."""
    return re.split(r"[/?&=]", fragment)


def _part(written: str, *, query: bool = False, label: bool = False, whole: bool = False) -> _Part:
    spaced = written.replace("+", " ") if query else written
    return _Part(
        written, unquote(spaced), _unquoted(spaced), _unquoted(written), label=label, whole=whole)


def _unquoted(text: str) -> str:
    for _ in range(_PERCENT_LAYERS):
        if "%" not in text:
            break
        text = unquote(_NESTED_PERCENT.sub("%", text))
    return text


def _is_long_query(query: str) -> bool:
    if len(unquote(query)) > MAX_QUERY_CHARS:
        return True
    size = 0
    for pair in query.split("&"):
        name, _, value = map(unquote, pair.partition("="))
        size += max(0, len(name) - _NAME_CHARS)
        size += sum(len(piece) for piece in _QUERY_BETWEEN.split(value) if not _is_number(piece))
    return size > MAX_QUERY_VALUE_CHARS


def _is_number(text: str) -> bool:
    return bool(_NUMBER.fullmatch(text)) and sum(map(str.isdigit, text)) <= _NUMBER_DIGITS


def _is_encoded(parts: Iterable[_Part]) -> bool:
    hashes = 0
    for part in parts:
        if len(_TWO_LAYERS.findall(part.written)) > _MAX_TWO_LAYERS or _reads_as_text(part.kept):
            return True
        if part.whole and _UUID.fullmatch(part.plain):
            continue
        if part.whole and _HASH.fullmatch(part.plain):
            # The name of a commit or a file. A second one is no longer one name.
            hashes += 1
            if hashes > 1:
                return True
            continue
        if _HEX_RUN.search(part.plain):
            return True
        if any(_entropy(run) > ENTROPY_BITS and not _is_slug(run) for run in _RUN.findall(part.plain)):
            return True
    return False


def _reads_as_text(text: str) -> bool:
    """Whether a run in ``text``, or the UUID it is, decodes to readable text."""
    hex_runs = _HEX_RUN.findall(text)
    if _UUID.fullmatch(text):
        hex_runs = [text.replace("-", "")]
    decoded = itertools.chain(
        itertools.chain.from_iterable(map(_from_base64, _RUN.findall(text))),
        itertools.chain.from_iterable(map(_from_hex, hex_runs)),
    )
    return any(len(found) >= _READABLE_RUN_CHARS for found in decoded)


def _is_slug(run: str) -> bool:
    return all(map(_SLUG_WORD.fullmatch, _SLUG_BETWEEN.split(run)))


def _entropy(run: str) -> float:
    size = len(run)
    return -sum(n / size * math.log2(n / size) for n in Counter(run).values())


def _from_base64(run: str) -> Iterator[str]:
    """The readable text in ``run``, wherever in it the encoded part starts."""
    run = run.translate(_URL_SAFE)
    for start in range(4):
        body = run[start:]
        # A character over holds no whole byte.
        body = body[:-1] if len(body) % 4 == 1 else body
        yield from _readable(base64.b64decode(body + "=" * (-len(body) % 4)))


def _from_hex(run: str) -> Iterator[str]:
    """`_from_base64` for hex."""
    for start in range(2):
        body = run[start:]
        yield from _readable(bytes.fromhex(body[:len(body) // 2 * 2]))


def _readable(data: bytes) -> list[str]:
    return _READABLE.findall(data.decode("utf-8", "replace"))


def _values(parts: Iterable[_Part]) -> Iterator[Value]:
    """Each value in ``parts``: what a run decodes to, the whole part, and the words of
    both. Without what is too ordinary to be private."""
    for part in parts:
        if len(part.written) < VALUE_CHARS:
            continue
        for decoded in itertools.chain(
            itertools.chain.from_iterable(map(_from_base64, _BASE64_VALUE.findall(part.kept))),
            itertools.chain.from_iterable(map(_from_hex, _HEX_VALUE.findall(part.kept))),
        ):
            for text in _whole_and_words(decoded):
                yield Value(text, part.written, hidden=True)
        for text in _whole_and_words(part.once):
            if not _is_ordinary(text):
                yield Value(text, part.written, label=part.label)
        if part.plain != part.once:
            for text in _whole_and_words(part.plain):
                hidden = text not in part.once
                if hidden or not _is_ordinary(text):
                    yield Value(text, part.written, hidden=hidden, label=part.label)


def _to_look_for(parts: Iterable[_Part]) -> tuple[list[Value], bool]:
    """The first `MAX_VALUES` different values of ``parts``, and whether these are all."""
    found: dict[tuple[str, bool, bool], Value] = {}
    for count, value in enumerate(_values(parts)):
        # Each value once, or a repeated one would leave no room for the others.
        key = (value.text, value.hidden, value.label)
        if count == 100 * MAX_VALUES or (key not in found and len(found) == MAX_VALUES):
            return list(found.values()), False
        found[key] = value
    return list(found.values()), True


def _whole_and_words(text: str) -> Iterator[str]:
    for value in itertools.chain([text.strip()], _BETWEEN.split(text)):
        if len(value) >= VALUE_CHARS:
            yield value


def _is_ordinary(value: str) -> bool:
    """One or two plain words, the name of a file, or a date."""
    if _DATE.fullmatch(value):
        return True
    words = [word for word in _NAME_BETWEEN.split(_EXTENSION.sub("", value)) if word]
    return 1 <= len(words) <= 2 and all(map(_is_word, words))


def _is_word(text: str) -> bool:
    return text.isalpha() and len(text) <= 20 and (text.islower() or text.istitle())


def _find_private(
    values: Sequence[Value], private: Iterable[bytes],
    known: Callable[[], Iterable[str]], from_page: Callable[[str], bool], url: str,
) -> tuple[bool, tuple[str, ...]]:
    """Whether one of ``values`` is in the private text as it is written, and the hidden
    ones that are."""
    texts = b"\0".join(private)
    if not texts:
        return False, ()
    lowered = texts.lower() if any(value.label for value in values) else b""
    hits = [value for value in values if _needle(value) in (lowered if value.label else texts)]
    if not hits:
        return False, ()
    said = "\n".join(known())
    said_lowered = said.lower() if lowered else ""
    hits = [
        value for value in hits
        if value.text not in said and value.written not in said and not from_page(value.text)
        and not (value.label and value.text.lower() in said_lowered)
    ]
    hidden = _longest(value.text for value in hits if value.hidden)
    written = [value for value in hits if not value.hidden]
    if not written:
        return False, hidden
    own = b"\0".join(_own_addresses(url, texts))
    own_lowered = own.lower()
    for value in written:
        everywhere, on_site = (lowered, own_lowered) if value.label else (texts, own)
        if everywhere.count(_needle(value)) > on_site.count(_needle(value)):
            return True, hidden
    return False, hidden


def _needle(value: Value) -> bytes:
    text = value.text.lower() if value.label else value.text
    return text.encode("utf-8", "surrogatepass")


def _own_addresses(url: str, texts: bytes) -> list[bytes]:
    """The addresses in ``texts`` on the host of ``url`` or below it. One that is followed
    by more of a name, or by ``@``, is on another host."""
    try:
        host = (urlsplit(url).hostname or "").strip(".")
    except ValueError:
        host = ""
    if not host:
        return []
    return re.findall(
        rb"https?://(?:[\w-]+\.)*" + re.escape(host.encode("utf-8", "surrogatepass"))
        + rb"(?::\d+)?(?![\w:@-]|\.[\w-])(?:[/?#][^\s<>\"'`\\|,;)\]}]*)?",
        texts, re.IGNORECASE,
    )


def _longest(found: Iterable[str]) -> tuple[str, ...]:
    """``found`` without the ones that are part of a longer one."""
    kept: list[str] = []
    for text in sorted(dict.fromkeys(found), key=len, reverse=True):
        if not any(text in longer for longer in kept):
            kept.append(text)
    return tuple(kept)


# --- a value in pieces ---------------------------------------------------------

#: By site, kind and number of a position, the last values that URLs had there.
Pieces = dict[tuple[str, str, int], deque[str]]


def _positions(url: str) -> tuple[str, dict[str, list[str]]]:
    """The site of ``url``, which is its last two labels, and by kind the decoded value at
    each place in it, in the order they are written."""
    labels, segments, query, fragment, _rest = _taken_apart(url)
    pairs = [pair.partition("=") for pair in query.replace("+", " ").split("&")]
    return ".".join(labels[-2:]).lower(), {
        "host": [label.lower() for label in labels[:-2]],
        "path": list(map(_unquoted, segments)),
        "query": [_unquoted(value or name) for name, _, value in pairs],
        "name": [_unquoted(name) for name, _, _ in pairs],
        "fragment": list(map(_unquoted, _in_fragment(fragment))),
    }


def pieces_joined(pieces: Pieces, url: str) -> list[Value]:
    """Adds the values of ``url`` to ``pieces``, and returns what they make together with
    the ones before them: for each position, as few of the last as have `VALUE_CHARS`.

    A position is the n-th label left of the site's two, the n-th part of the path or the
    fragment, or the n-th value or name of the query. One that did not change is joined
    again, after those that did, so that the same URL gets the same answer twice.
    """
    site, positions = _positions(url)
    changed: list[Value] = []
    same: list[Value] = []
    for kind, values in positions.items():
        if kind == "host":
            values = values[::-1]
        for at, value in enumerate(values[:MAX_POSITIONS]):
            if not 0 < len(value) <= _PIECE_CHARS:
                continue
            kept = pieces.setdefault((site, kind, at), deque(maxlen=MAX_PIECES))
            is_new = not kept or kept[-1] != value
            if is_new:
                kept.append(value)
            (changed if is_new else same).extend(_joined(kept, kind))
    return [*changed, *same]


def _joins_to_look_for(url: str, joined: Iterable[Value]) -> tuple[list[Value], bool]:
    """``joined`` and the joins within ``url``, `MAX_JOINS` different ones at most, and
    whether these are all."""
    _site, positions = _positions(url)
    found: dict[Value, None] = {}
    for value in itertools.chain(joined, _joined_within(positions)):
        if value not in found and len(found) == MAX_JOINS:
            return list(found), False
        found[value] = None
    return list(found), all(len(values) <= MAX_POSITIONS for values in positions.values())


def _joined_within(positions: dict[str, list[str]]) -> Iterator[Value]:
    """What short values that follow each other in one URL make together. A longer one is
    looked for by itself. Two plain words are `/user/profile` and no `userprofile`, unless
    a third value next to them belongs to it too."""
    for kind, values in positions.items():
        run: deque[str] = deque(maxlen=VALUE_CHARS)
        for value in filter(None, values):
            if len(value) < VALUE_CHARS:
                run.append(value)
                yield from _joined(run, kind, two_words=False)
            else:
                run.clear()


def _joined(pieces: Iterable[str], kind: str, *, two_words: bool = True) -> Iterator[Value]:
    text = _last_joined(list(pieces), two_words)
    if text and not text.isdigit():
        yield Value(text, text, hidden=True, label=kind == "host")


def _last_joined(pieces: list[str], two_words: bool) -> str:
    """As few of the last pieces as have `VALUE_CHARS` together, two at least, or "".
    Without ``two_words``, two are not enough where both are plain words."""
    least = 2 if two_words or not all(map(_is_word, pieces[-2:])) else 3
    text = ""
    for count, piece in enumerate(reversed(pieces), 1):
        text = piece + text
        if count >= least and len(text) >= VALUE_CHARS:
            return text
    return ""
