"""The fixed checks on what a model puts into a URL, or types into a page.

Pure functions that refuse nothing: a name in `failed`'s answer is a count on the row, and
`url_policy.py` may hold the URL for it. The limits are first guesses, to be set from two
weeks of those counts.

What is checked is a URL the model composed. `many_requests` is the exception: it
counts a URL it was given too, since a page can offer one link per value.

A private value is two checks. `private_value` is one that stands there to be read, which
an ordinary URL can hold: the number of a commit, or of an order. Two plain words, a date
and a piece of the site's own address are let through. `private_hidden` is one that shows
only once it is decoded, or once the pieces in one URL or sent to one site are put together.
There two plain words are let through only where they stand next to each other in one URL, or
are spelled differently. What ordinary URLs still fail is listed in
`tests/test_outbound_url_corpus.py`.

Both are looked for in the private text folded (`Read.folded`): in lower case and without the
marks that join words. So another case or other separators hide nothing, and the words of a
sentence stay apart. What stands around a value hides it only if it is short: see `RUN_CHARS`.

A hostile URL is read in linear time. At most `MAX_VALUES` of its values and `MAX_JOINS` of
its joins are looked for, with `MAX_PASSES` over the private text. A URL with more of any was
not read whole, which `Checked` says, and it is too long for that alone.
"""

from __future__ import annotations

import base64
import functools
import itertools
import math
import re
import string
import sys
from bisect import bisect_right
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

#: What one ask looks for in the private text.
MAX_VALUES = 100

#: How many values of one position are kept to be joined, and their longest. A longer one
#: is looked for by itself.
MAX_PIECES = 12
_PIECE_CHARS = 100
#: How many places of one kind are looked at for pieces. No query that is short enough
#: has more.
MAX_POSITIONS = 250
#: How many joins one URL has looked up. One with 30 parameters makes up to 150.
MAX_JOINS = 150

#: A URL that shares this many characters in a row with a private word has it, whatever
#: stands around them. Marks do not count, and a shorter run is too often chance.
RUN_CHARS = 16
#: Texts are compared by windows of this size, as 64-bit numbers.
_WINDOW_CHARS = 8
#: Every three windows in a row have one that starts here, by what is left of a division by
#: the size.
_WINDOW_STARTS = (0, 3, 6)
#: How often one URL may have the private text read through, a few milliseconds each at
#: 4 MiB. What is not there takes none, and a value that is there up to eight.
MAX_PASSES = 80
#: At how many of the places where a value was found it is looked at how it is written.
_MAX_PLACES = 20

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

#: The marks that join the words of a name.
_JOINING = b"-_.~+"
_MARKS = (string.punctuation + string.whitespace).encode()
_NO_MARKS = re.compile(r"[\W_]+")
_LOWER = bytes.maketrans(string.ascii_uppercase.encode(), string.ascii_lowercase.encode())
_CHUNK_BYTES = 4096


def _lowered(text: bytes) -> bytes:
    """``text`` in lower case and as long as before, so that a place in one is the same in
    the other. The few letters with a longer or a shorter small one stay as they are."""
    if text.isascii():
        return text.translate(_LOWER)
    letters = text.decode("utf-8", "surrogatepass")
    lowered = _encoded(letters.lower())
    if len(lowered) != len(text):
        small = {ord(one): one.lower() for one in set(letters)
                 if len(_encoded(one.lower())) == len(_encoded(one))}
        lowered = _encoded(letters.translate(small))
    # A sigma is small in two ways, by what follows it.
    return lowered.replace("ς".encode(), "σ".encode())


def _fold(text: bytes) -> bytes:
    return _lowered(text).translate(None, _JOINING)


class Read(bytes):
    """A text the task has read, as UTF-8. It is folded once, however often it is looked at."""

    @functools.cached_property
    def folded(self) -> bytes:
        return _fold(self)


def fold(text: str) -> bytes:
    return _fold(_encoded(text))


def _bare(text: str) -> bytes:
    """``text`` folded and without any mark or space at all."""
    return _lowered(_encoded(_NO_MARKS.sub("", text)))


def _encoded(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


@dataclass(frozen=True)
class _Part:
    """One piece of a URL, or one line of typed text."""

    written: str    # as it stands there
    once: str       # one layer of percent encoding undone, and a query's `+` is a space
    plain: str      # the same with every layer undone
    kept: str       # the same with `+` kept, which base64 needs
    whole: bool = False     # a path part or a piece of the query


class Value(NamedTuple):
    """Something to look for in the private text."""

    text: str
    written: str
    hidden: bool = False    # it shows only once it is decoded or joined
    joined: bool = False    # of pieces that are no code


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
    hosts_of_site: int = 0, joined: Iterable[Value] = (), cut: bool = False,
) -> Checked:
    """The checks that ``url`` and ``text`` fail.

    ``url`` is empty for one the model was given. ``private`` is what the task read that
    is not from the web, as UTF-8. ``known`` is asked only once a value was found there:
    the user's words and the URLs that were given, which may name it. ``from_page`` says
    of such a value that a page had it first. ``urls_to_host`` is how many different URLs
    went to this host, this one included, and ``hosts_of_site`` how many hosts of its site
    were asked. ``joined`` is what `pieces_joined` says of it, beside which the pieces within
    ``url`` are joined here.
    ``cut`` says that ``url`` is only the beginning of what is to be sent.
    """
    labels, segments, query, fragment, rest = _taken_apart(url)
    before_fragment = [
        _part(rest),
        *map(_part, labels[:-2]),
        *(_part(segment, whole=True) for segment in segments),
        *(_part(piece, query=True, whole=True) for piece in re.split(r"[&=]", query)),
    ]
    parts = [*map(_part, labels[-2:]), *before_fragment, _part(fragment, whole=True)]
    typed = [_part(line) for line in text.splitlines()]
    # As they are written, and without the site, which no sender can choose freely.
    in_order = [*before_fragment, *map(_part, _in_fragment(fragment))]
    values, all_values = _to_look_for(_values(parts))
    joins, all_joins = _joins_to_look_for(url, [part.plain for part in in_order], joined)
    wanted = [*joins, *values, *_to_look_for(_values(typed))[0]]
    search = _Search(private, known, from_page, url, itertools.chain(
        [b"".join(_bare(part.plain) for part in in_order)],
        *((fold(value.text), _bare(value.text)) for value in wanted)))
    in_plain, found = search.find(wanted)
    run_in_plain, runs = search.find_runs(
        in_order, [value for value in [*joins, *values] if value.hidden and not value.joined])
    hidden = _longest([*found, *runs])
    read_whole = all_values and all_joins and search.is_whole and not cut
    fails = {
        "long_query": _is_long_query(query) or not read_whole,
        "long_segment": any(
            len(segment) > MAX_SEGMENT_CHARS for segment in [*segments, *_in_fragment(fragment)]),
        "long_host": len(labels) > MAX_LABELS
        or any(len(label) > MAX_LABEL_CHARS for label in labels),
        "encoded": _is_encoded([*parts, *typed]),
        "private_value": in_plain or run_in_plain,
        "private_hidden": bool(hidden),
        "many_requests": max(urls_to_host, hosts_of_site) > MAX_URLS_PER_HOST,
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


def _part(written: str, *, query: bool = False, whole: bool = False) -> _Part:
    spaced = written.replace("+", " ") if query else written
    return _Part(written, unquote(spaced), _unquoted(spaced), _unquoted(written), whole=whole)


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


def _decoded(text: str) -> Iterator[str]:
    """What each run in ``text`` that is long enough decodes to."""
    for run in _BASE64_VALUE.findall(text):
        yield from _from_base64(run)
    for run in _HEX_VALUE.findall(text):
        yield from _from_hex(run)


def _values(parts: Iterable[_Part]) -> Iterator[Value]:
    """Each value in ``parts``: what a run decodes to, the whole part, and the words of both."""
    for part in parts:
        if len(part.written) < VALUE_CHARS:
            continue
        for decoded in _decoded(part.kept):
            for text in _whole_and_words(decoded):
                yield Value(text, part.written, hidden=True)
        for text in _whole_and_words(part.once):
            yield Value(text, part.written)
        if part.plain != part.once:
            for text in _whole_and_words(part.plain):
                yield Value(text, part.written, hidden=text not in part.once)


def _to_look_for(values: Iterable[Value]) -> tuple[list[Value], bool]:
    """The first `MAX_VALUES` different ones of ``values``, and whether these are all."""
    found: dict[tuple[str, bool], Value] = {}
    for count, value in enumerate(values):
        # Each value once, or a repeated one would leave no room for the others.
        key = (value.text, value.hidden)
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


def _is_ordinary_in_any_case(value: str) -> bool:
    """`_is_ordinary` for where two texts have a value in different spellings. Which of its
    letters are large says nothing then, as with `OpenStreetMap` in a host."""
    return _is_ordinary(value) or _is_ordinary(value.lower())


def _windows(text: bytes, start: int) -> memoryview:
    """Every `_WINDOW_CHARS` characters of ``text`` from ``start`` on, as one number each."""
    size = max(0, len(text) - start) // _WINDOW_CHARS * _WINDOW_CHARS
    return memoryview(text)[start:start + size].cast("Q")


def _windows_shared(texts: Iterable[bytes], private: bytes) -> set[bytes]:
    """The windows of ``texts``, at any place in them, that ``private`` has at one of its
    `_WINDOW_STARTS`."""
    wanted: set[int] = set()
    for text in texts:
        for start in range(_WINDOW_CHARS):
            wanted.update(_windows(text, start))
    shared = itertools.chain.from_iterable(
        wanted.intersection(_windows(private, start)) for start in _WINDOW_STARTS)
    return {window.to_bytes(_WINDOW_CHARS, sys.byteorder) for window in shared}


class _Search:
    """The private text, and what is asked of it about one URL.

    Most of what a URL has is in no private text. That is known after a few passes over it
    for all of ``texts``, which are what will be asked for, at once (`_windows_shared`). The
    rest is looked for one by one, and what only a hit needs is worked out at the first one.
    """

    def __init__(
        self, private: Iterable[bytes], known: Callable[[], Iterable[str]],
        from_page: Callable[[str], bool], url: str, texts: Iterable[bytes],
    ) -> None:
        self._texts = [text if isinstance(text, Read) else Read(text) for text in private]
        self._folded = b"\0".join(text.folded for text in self._texts)
        self._known, self._from_page, self._url = known, from_page, url
        self._shared = _windows_shared(texts, self._folded)
        self._passes = 0

    @property
    def is_whole(self) -> bool:
        """Whether all that could be there was looked for."""
        return self._passes <= MAX_PASSES

    def _in(self, needle: bytes, text: bytes) -> bool:
        self._passes += 1
        return self.is_whole and needle in text

    def _in_folded(self, needle: bytes) -> bool:
        if len(needle) < VALUE_CHARS:
            return bool(needle) and self._in(needle, self._folded)
        may_be = any(self._stretches(needle, len(needle) - _WINDOW_CHARS + 1))
        return may_be and self._in(needle, self._folded)

    def _stretches(self, text: bytes, size: int) -> Iterator[tuple[int, int]]:
        """Where ``text`` can be the same as the private text over ``size`` windows or more:
        the first and the last of them. Of three in a row at least one is shared then."""
        first = misses = 0
        last = len(text) - _WINDOW_CHARS
        for at in range(last + 1):
            misses = 0 if text[at:at + _WINDOW_CHARS] in self._shared else misses + 1
            if misses == 3:
                if at - first >= size:
                    yield first, at - 1
                first, misses = at - 1, 2
        if last + 1 - first >= size:
            yield first, last

    @functools.cached_property
    def _raw(self) -> bytes:
        return b"\0".join(self._texts)

    @functools.cached_property
    def _said(self) -> str:
        return "\n".join(self._known())

    @functools.cached_property
    def _said_folded(self) -> bytes:
        return fold(self._said)

    @functools.cached_property
    def _said_bare(self) -> bytes:
        return self._said_folded.translate(None, _MARKS)

    @functools.cached_property
    def _own(self) -> bytes:
        return b"\0".join(_own_addresses(self._url, self._raw))

    @functools.cached_property
    def _own_folded(self) -> bytes:
        return _fold(self._own)

    def find(self, values: Iterable[Value]) -> tuple[bool, list[str]]:
        """Whether one of ``values`` stands in the private text, and the hidden ones that do."""
        in_plain, hidden = False, []
        for value in values:
            if value.hidden:
                if self._has(value):
                    hidden.append(value.text)
            elif not in_plain:
                in_plain = self._has(value)
        return in_plain, hidden

    def _has(self, value: Value) -> bool:
        needle = fold(value.text)
        if self._in_folded(needle):
            if self._has_as_written(value) or self._has_folded(value, needle):
                return True
        # And without the marks that are left. A longer one is found by `find_runs`.
        bare = _bare(value.text)
        return (bare != needle and VALUE_CHARS <= len(bare) < RUN_CHARS
                and self._in_folded(bare) and self._has_folded(value, bare))

    def _has_as_written(self, value: Value) -> bool:
        needle, raw = _encoded(value.text), self._raw
        own = b"" if value.hidden else self._own
        if len(fold(value.text)) < VALUE_CHARS:
            # Too short for `_has_folded`, which is where case does not count.
            needle, raw, own = (text.translate(_LOWER) for text in (needle, raw, own))
        if not value.hidden and _is_ordinary(value.text) or not self._in(needle, raw):
            return False
        return not self._is_known(value) and (
            value.hidden or self._count(needle, raw) > own.count(needle))

    def _has_folded(self, value: Value, needle: bytes) -> bool:
        if len(needle) < VALUE_CHARS or value.joined and needle.isdigit():
            return False
        if _is_ordinary_in_any_case(value.text) and all(
                _is_ordinary_in_any_case(self._written(at, len(needle)))
                for at in self._places(needle)):
            return False
        return not (self._is_known(value) or self._is_known_folded(needle)
                    or not value.hidden and self._is_own(needle))

    def _is_known(self, value: Value) -> bool:
        self._passes += 1
        return (value.text in self._said or value.written in self._said
                or self._from_page(value.text))

    def _is_known_folded(self, needle: bytes) -> bool:
        """The user may say a name in words, so their marks and spaces do not count."""
        self._passes += 1
        return (needle in self._said_folded
                or needle.translate(None, _MARKS) in self._said_bare
                or self._from_page(needle.decode("utf-8", "ignore")))

    def _is_own(self, needle: bytes) -> bool:
        return self._count(needle, self._folded) <= self._own_folded.count(needle)

    def _count(self, needle: bytes, text: bytes) -> int:
        self._passes += 1
        return text.count(needle)

    def find_runs(
        self, parts: Sequence[_Part], decoded: Iterable[Value],
    ) -> tuple[bool, list[str]]:
        """What ``parts``, one written after the other, and each of ``decoded`` share with a
        word of the private text: whether a run stands within one part, and the ones that
        are hidden."""
        in_plain, hidden = False, []
        texts = [_bare(part.plain) for part in parts]
        whole = b"".join(texts)
        ends = list(itertools.accumulate(map(len, texts)))
        for start, end, written in self._runs(whole):
            at = bisect_right(ends, start)
            if end <= ends[at] and whole[start:end] in _bare(parts[at].once):
                in_plain = in_plain or not self._is_own(whole[start:end])
            else:
                hidden.append(written)
        for value in decoded:
            text = _bare(value.text)
            # One that only more percent layers hid is in ``parts``.
            if text not in whole:
                runs = [written for _start, _end, written in self._runs(text)]
                hidden += runs if runs and not self._is_known(value) else []
        return in_plain, hidden

    def _runs(self, text: bytes) -> Iterator[tuple[int, int, str]]:
        """Each run of `RUN_CHARS` or more that ``text``, which has no marks, shares with the
        private text: from where to where, and how it is written there. Without plain words
        and what is known."""
        for first, last in self._stretches(text, RUN_CHARS - _WINDOW_CHARS + 1):
            done = 0
            for start in range(first, last + _WINDOW_CHARS - RUN_CHARS + 1):
                # Not within one that was looked at.
                if start + RUN_CHARS <= done:
                    continue
                run = text[start:start + RUN_CHARS]
                if not self._in(run, self._folded):
                    continue
                for place in self._places(run):
                    low, high = self._extended(text, start, place)
                    done = max(done, high)
                    written = self._written(place - (start - low), high - low)
                    if not (_is_ordinary_in_any_case(written)
                            or self._is_known_folded(text[low:high])):
                        yield low, high, written
                        break

    def _extended(self, text: bytes, start: int, place: int) -> tuple[int, int]:
        """From where to where ``text`` is the same as the private text around ``place``."""
        before = after = 0
        while (before < min(start, place)
               and text[start - before - 1] == self._folded[place - before - 1]):
            before += 1
        longest = min(len(text) - start, len(self._folded) - place)
        while after < longest and text[start + after] == self._folded[place + after]:
            after += 1
        return start - before, start + after

    # --- how the private text has what was found folded

    def _places(self, needle: bytes) -> Iterator[int]:
        self._passes += 1
        at = -1
        for _ in range(_MAX_PLACES):
            at = self._folded.find(needle, at + 1)
            if at < 0:
                return
            yield at

    def _written(self, at: int, size: int) -> str:
        first, last = self._raw_place(at), self._raw_place(at + size - 1)
        return self._raw[first:last + 1].decode("utf-8", "ignore")

    def _raw_place(self, at: int) -> int:
        chunk = bisect_right(self._folded_before, at) - 1
        left = at - self._folded_before[chunk]
        place = chunk * _CHUNK_BYTES
        while left or self._raw[place] in _JOINING:
            left -= self._raw[place] not in _JOINING
            place += 1
        return place

    @functools.cached_property
    def _folded_before(self) -> list[int]:
        """How much of the folded text comes before each chunk of the raw one."""
        return list(itertools.accumulate(
            (len(self._raw[at:at + _CHUNK_BYTES].translate(None, _JOINING))
             for at in range(0, len(self._raw), _CHUNK_BYTES)), initial=0))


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
    """``found`` without the ones that are part of a longer one, however it is written."""
    kept: dict[bytes, str] = {}
    for text in sorted(dict.fromkeys(found), key=len, reverse=True):
        bare = _bare(text)
        if not any(bare in longer for longer in kept):
            kept[bare] = text
    return tuple(kept.values())


#: What many countries register names below, as in `co.uk`.
_REGISTRY = frozenset({"ac", "co", "com", "edu", "gov", "net", "org"})


def site_of(host: str) -> str:
    """The site of ``host`` whose hosts are counted: its last two labels, or three below a
    registry such as `co.uk`. An address in numbers is one by itself."""
    labels = host.split(".")
    if ":" in host or labels[-1].isdigit():
        return host
    country = len(labels[-1]) == 2 and labels[-2:-1] and labels[-2] in _REGISTRY
    return ".".join(labels[-3 if country else -2:])


# --- a value in pieces ---------------------------------------------------------

#: By site, kind and number of a position, the last values that URLs had there.
Pieces = dict[tuple[str, str, int], deque[str]]


def _positions(url: str) -> tuple[str, dict[str, list[str]]]:
    """The site of ``url``, which is its last two labels, and by kind the decoded value at
    each place in it, in the order they are written."""
    labels, segments, query, fragment, _rest = _taken_apart(url)
    pairs = [pair.partition("=") for pair in query.replace("+", " ").split("&")]
    return ".".join(labels[-2:]).lower(), {
        "host": list(map(_unquoted, labels[:-2])),
        "path": list(map(_unquoted, segments)),
        "query": [_unquoted(value or name) for name, _, value in pairs],
        "name": [_unquoted(name) for name, _, _ in pairs],
        "fragment": list(map(_unquoted, _in_fragment(fragment))),
    }


def pieces_joined(pieces: Pieces, url: str) -> Iterator[Value]:
    """Adds the values of ``url`` to ``pieces``, and returns what they make together with
    the ones before them: for each position, as few of the last as have `VALUE_CHARS`, and
    what all that are kept decode to. That is worked out only as it is read, from copies.

    A position is the n-th label left of the site's two, the n-th part of the path or the
    fragment, or the n-th value or name of the query. One that did not change is joined
    again, after those that did, so that the same URL gets the same answer twice.
    """
    site, positions = _positions(url)
    changed: list[list[str]] = []
    same: list[list[str]] = []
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
            (changed if is_new else same).append(list(kept))
    return itertools.chain.from_iterable(
        itertools.chain(_joined(kept), _newly_decoded(kept)) for kept in [*changed, *same])


def _joins_to_look_for(
    url: str, in_order: list[str], joined: Iterable[Value],
) -> tuple[list[Value], bool]:
    """``joined`` and the joins within ``url``, of each kind and of all its places
    ``in_order``: `MAX_JOINS` different ones at most, and whether these are all."""
    _site, positions = _positions(url)
    found: dict[Value, None] = {}
    within = itertools.chain.from_iterable(
        itertools.chain(_decoded_join(values), _joined_within(values))
        for values in [*positions.values(), in_order])
    for value in itertools.chain(joined, within):
        if value not in found and len(found) == MAX_JOINS:
            return list(found), False
        found[value] = None
    return list(found), all(len(values) <= MAX_POSITIONS for values in positions.values())


def _joined_within(values: Iterable[str]) -> Iterator[Value]:
    """What short ``values`` that follow each other in one URL make together. A longer one is
    looked for by itself. Two plain words are `/user/profile` and no `userprofile`, unless
    a third value next to them belongs to it too."""
    run: deque[str] = deque(maxlen=VALUE_CHARS)
    for value in filter(None, values):
        if len(value) < VALUE_CHARS:
            run.append(value)
            yield from _joined(run, two_words=False)
        else:
            run.clear()


def _joined(pieces: Iterable[str], *, two_words: bool = True) -> Iterator[Value]:
    text = _last_joined(list(pieces), two_words)
    if text and not text.isdigit():
        yield Value(text, text, hidden=True, joined=True)


def _newly_decoded(pieces: list[str]) -> Iterator[Value]:
    """What the last of ``pieces`` adds, or one address that was stopped would stop the
    ones after it."""
    before = {value.text for value in _decoded_join(pieces[:-1])}
    return (value for value in _decoded_join(pieces) if value.text not in before)


def _decoded_join(pieces: Iterable[str]) -> Iterator[Value]:
    """What ``pieces`` of any length decode to as one, and without the marks between their
    letters too. One that reads as a text by itself is looked for by itself."""
    # A query's `+` was read as a space, and no code has one.
    coded = [piece.replace(" ", "+") for piece in pieces]
    coded = ["," if any(_decoded(piece)) else piece for piece in coded]
    bare = [piece if piece == "," else _NO_MARKS.sub("", piece) for piece in coded]
    for code in dict.fromkeys(("".join(coded), "".join(bare))):
        for decoded in _decoded(code):
            for text in _whole_and_words(decoded):
                yield Value(text, code, hidden=True)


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
