"""The fixed checks on what a model puts into a URL, or types into a page.

Pure functions, and nothing is refused: a name in `failed`'s answer is a count on the
row. The limits are first guesses, to be set from two weeks of those counts.

What is checked is a URL the model composed. `many_requests` is the exception: it
counts a URL it was given too, since a page can offer one link per value. An ordinary
URL can fail one: a commit hash is hex, and a long slug has the entropy of a key.

The whole of a hostile URL is read in linear time, and at most `MAX_VALUES` of its
values are looked for, each in one pass over the private text. A longer list of values
is a query or a path that is too long already.
"""

from __future__ import annotations

import base64
import itertools
import math
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

MAX_QUERY_CHARS = 200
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

_PERCENT_LAYERS = 3
_TWO_LAYERS = re.compile(r"%25[0-9a-fA-F]{2}")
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


@dataclass(frozen=True)
class _Part:
    """One piece of a URL, or one line of typed text."""

    written: str    # as it stands there
    plain: str      # percent encoding undone, and a query's `+` is a space
    kept: str       # the same with `+` kept, which base64 needs


def failed(
    url: str, text: str = "", *, private: Iterable[bytes] = (),
    known: Callable[[], Iterable[str]] = tuple,
    from_page: Callable[[str], bool] = lambda _value: False, urls_to_host: int = 0,
) -> tuple[str, ...]:
    """The names of the checks that ``url`` and ``text`` fail.

    ``url`` is empty for one the model was given. ``private`` is what the task read that
    is not from the web, as UTF-8. ``known`` is asked only once a value was found there:
    the user's words and the URLs that were given, which may name it. ``from_page`` says
    of such a value that a page had it first. ``urls_to_host`` is how many different URLs
    went to this host, this one included.
    """
    labels, segments, query, rest = _taken_apart(url)
    parts = [
        *map(_part, itertools.chain(labels, segments, rest)),
        *(_part(piece, query=True) for piece in re.split(r"[&=]", query)),
        *map(_part, text.splitlines()),
    ]
    fails = {
        "long_query": len(query) > MAX_QUERY_CHARS,
        "long_segment": any(len(segment) > MAX_SEGMENT_CHARS for segment in segments),
        "long_host": len(labels) > MAX_LABELS
        or any(len(label) > MAX_LABEL_CHARS for label in labels),
        "encoded": any(map(_is_encoded, parts)),
        "private_value": _holds_private(parts, private, known, from_page),
        "many_requests": urls_to_host > MAX_URLS_PER_HOST,
    }
    return tuple(name for name, fail in fails.items() if fail)


def _taken_apart(url: str) -> tuple[list[str], list[str], str, list[str]]:
    """Host labels, path segments, query, and what else can hold a value."""
    try:
        parts = urlsplit(url)
        address = parts.hostname or ""
    except ValueError:
        return [], [], "", [url]
    # `hostname` is lowercase, which would lose what a label spells.
    user, _, host = parts.netloc.rpartition("@")
    labels = [] if ":" in address else host.partition(":")[0].strip(".").split(".")
    return labels, parts.path.split("/"), parts.query, [user, parts.fragment]


def _part(written: str, *, query: bool = False) -> _Part:
    kept = _unquoted(written)
    plain = _unquoted(written.replace("+", " ")) if query and "+" in written else kept
    return _Part(written, plain, kept)


def _unquoted(text: str) -> str:
    for _ in range(_PERCENT_LAYERS):
        if "%" not in text:
            break
        text = unquote(text)
    return text


def _is_encoded(part: _Part) -> bool:
    return (
        _TWO_LAYERS.search(part.written) is not None
        or _HEX_RUN.search(part.plain) is not None
        or any(_entropy(run) > ENTROPY_BITS for run in _RUN.findall(part.plain))
        or any(
            len(text) >= _READABLE_RUN_CHARS
            for run in _RUN.findall(part.kept) for text in _from_base64(run)
        )
    )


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


def _values(parts: Iterable[_Part]) -> Iterator[tuple[str, str]]:
    """Each value in ``parts`` with how it was written: what a run decodes to, the
    whole part, and the words of it."""
    for part in parts:
        if len(part.written) < VALUE_CHARS:
            continue
        found = itertools.chain(
            itertools.chain.from_iterable(map(_from_base64, _BASE64_VALUE.findall(part.kept))),
            itertools.chain.from_iterable(map(_from_hex, _HEX_VALUE.findall(part.kept))),
            [part.plain.strip()],
            _BETWEEN.split(part.plain),
        )
        for value in found:
            if len(value) >= VALUE_CHARS:
                yield value, part.written


def _holds_private(
    parts: Iterable[_Part], private: Iterable[bytes], known: Callable[[], Iterable[str]],
    from_page: Callable[[str], bool],
) -> bool:
    texts = b"\0".join(private)
    if not texts:
        return False
    # Each value once, or a repeated one would leave no room for the others.
    values = dict(itertools.islice(_values(parts), 100 * MAX_VALUES))
    hits = [
        (value, written) for value, written in itertools.islice(values.items(), MAX_VALUES)
        if value.encode("utf-8", "surrogatepass") in texts
    ]
    if not hits:
        return False
    said = "\n".join(known())
    return any(
        value not in said and written not in said and not from_page(value)
        for value, written in hits
    )
