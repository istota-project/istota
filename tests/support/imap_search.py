"""An IMAP SEARCH string read the way a server's parser reads it.

Holds a search to the limits of Stalwart 1.2.4 (``parse_filters`` in
``crates/imap-proto/src/parser/search.rs``), the strictest server we know of:
a parenthesis, an ``OR`` and a ``NOT`` are one level each, and all three count as
one criterion, as every search key does.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_DEPTH = 32
MAX_CRITERIA = 256

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+')
_ARGUMENTS = {"TO": 1, "CC": 1, "FROM": 1, "SINCE": 1, "HEADER": 2, "UNSEEN": 0}


@dataclass
class Search:
    keys: list[str]
    depth: int
    criteria: int


def parse_search(criteria) -> Search:
    """Every key of ``criteria`` in order, and what the whole of it costs."""
    tokens = _TOKEN.findall(str(criteria))
    found = Search(keys=[], depth=0, criteria=0)

    def one_key(at: int, level: int) -> int:
        found.criteria += 1
        name = tokens[at]
        if name in ("(", "OR", "NOT"):
            level += 1
            found.depth = max(found.depth, level)
        if name == "(":
            at += 1
            assert tokens[at] != ")", "empty parentheses"
            while tokens[at] != ")":
                at = one_key(at, level)
            found.criteria += 1
            return at + 1
        if name in ("OR", "NOT"):
            at += 1
            for _ in range(2 if name == "OR" else 1):
                at = one_key(at, level)
            return at
        end = at + 1 + _ARGUMENTS[name]
        assert end <= len(tokens), f"{name} without its argument"
        found.keys.append(" ".join(tokens[at:end]))
        return end

    at = 0
    while at < len(tokens):
        at = one_key(at, 0)
    return found


def assert_a_server_takes(criteria) -> Search:
    found = parse_search(criteria)
    assert found.depth <= MAX_DEPTH, f"{found.depth} levels"
    assert found.criteria <= MAX_CRITERIA, f"{found.criteria} criteria"
    return found
