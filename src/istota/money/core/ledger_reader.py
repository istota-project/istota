"""One parse of a ledger answering several queries, with the answers kept in memory.

A page that shows balances asks a ledger several things: sums, opened
accounts, currencies, converted figures. `read_ledger` gives them all from one
``bean_guard.py serve`` child, started only when something is not cached.

Ledgers are written by other processes (the daemon, a skill CLI, a task, a
person in an editor), so no writer clears the cache. An answer is kept with
the size, mtime and ctime of every file the guard opened for it, and is used
only while they all still match on disk. The child says when that is not
enough to go by (`bean_guard._facts`), and then nothing is kept.

For pages and reports. Whatever writes a ledger reads it uncached.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date
from pathlib import Path

_BEAN_GUARD = Path(__file__).with_name("bean_guard.py")
# The child reads a ledger a task can write; it inherits none of the caller's
# secrets, and -I keeps the ledger's folder and PYTHON* variables off its path.
_CHILD_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "TZ")
_DEFAULT_TIMEOUT = 120.0
MAX_CACHE_CHARS = 32 * 1024 * 1024


def bean_argv(tool: str) -> list[str]:
    """bean-check or bean-query, run through the ledger guard (ISSUE-1022)."""
    return [sys.executable, "-I", str(_BEAN_GUARD), tool]


def bean_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _CHILD_ENV_KEYS if k in os.environ}
    env.setdefault("LANG", "C.UTF-8")
    env["BEANCOUNT_DISABLE_LOAD_CACHE"] = "1"
    return env


def parse_query_csv(output: str) -> list[dict]:
    """bean-query's CSV as a list of dicts."""
    output = output.strip()
    if not output:
        return []
    return [dict(row) for row in csv.DictReader(output.split("\n"))]


@dataclass(frozen=True)
class LedgerFacts:
    """What a load says about a ledger besides its postings."""

    # Each opened account with its earliest `open` date.
    opens: dict[str, date]
    operating_currency: str | None
    # Every currency a posting holds, tickers included, with its oldest posting.
    held: dict[str, date]


# (ledger path, query) -> (files, text). A query of None holds the facts.
_cache: OrderedDict[tuple[str, str | None], tuple[tuple, str]] = OrderedDict()
_cache_chars = 0
_cache_lock = threading.Lock()


def clear_cache() -> None:
    global _cache_chars
    with _cache_lock:
        _cache.clear()
        _cache_chars = 0


def _drop(key: tuple[str, str | None]) -> None:
    global _cache_chars
    entry = _cache.pop(key, None)
    if entry is not None:
        _cache_chars -= len(entry[1])


def _unchanged(files: tuple) -> bool:
    for name, size, mtime_ns, ctime_ns in files:
        try:
            st = os.lstat(name)
        except OSError:
            return False
        if (st.st_size, st.st_mtime_ns, st.st_ctime_ns) != (size, mtime_ns, ctime_ns):
            return False
    return True


def _cached(key: tuple[str, str | None]) -> str | None:
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        _cache.move_to_end(key)
    files, text = entry
    if _unchanged(files):
        return text
    with _cache_lock:
        if _cache.get(key) is entry:
            _drop(key)
    return None


def _keep(key: tuple[str, str | None], files: tuple, text: str) -> None:
    global _cache_chars
    if len(text) > MAX_CACHE_CHARS:
        return
    with _cache_lock:
        _drop(key)
        _cache[key] = (files, text)
        _cache_chars += len(text)
        while _cache_chars > MAX_CACHE_CHARS:
            _drop(next(iter(_cache)))


class LedgerReader:
    """Answers about one ledger; made by `read_ledger`."""

    def __init__(self, ledger_path: Path, timeout: float | None) -> None:
        self._path = os.path.abspath(ledger_path)
        self._timeout = timeout
        self._deadline = time.monotonic() + (_DEFAULT_TIMEOUT if timeout is None else timeout)
        self._child: subprocess.Popen | None = None
        self._facts_text = ""
        # The files the child read, or None when its answers must not be kept.
        self._files: tuple | None = None

    def facts(self) -> LedgerFacts:
        text = _cached((self._path, None))
        if text is None:
            self._start()
            text = self._facts_text
        raw = json.loads(text)
        return LedgerFacts(
            opens={name: date.fromisoformat(day) for name, day in raw["opens"].items()},
            operating_currency=raw["operating_currency"],
            held={code: date.fromisoformat(day) for code, day in raw["held"].items()},
        )

    def query(self, bql: str) -> list[dict]:
        """`run_bean_query`'s rows; ValueError when the query or the ledger is refused."""
        text = _cached((self._path, bql))
        if text is None:
            self._start()
            answer = self._ask(json.dumps(bql))
            if "error" in answer:
                raise ValueError(answer["error"])
            text = answer["csv"]
            if self._files is not None:
                _keep((self._path, bql), self._files, text)
        return parse_query_csv(text)

    def close(self) -> None:
        child, self._child = self._child, None
        if child is not None:
            child.kill()
            # Closes the pipes and reaps the child; a killed one may leave a
            # request unsent.
            with suppress(BrokenPipeError), child:
                pass

    def _start(self) -> None:
        if self._child is not None:
            return
        self._child = subprocess.Popen(
            [*bean_argv("serve"), self._path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=bean_env(),
            text=True,
            encoding="utf-8",
        )
        hello = self._ask(None)
        if "error" in hello:
            raise ValueError(hello["error"])
        self._facts_text = json.dumps(hello["facts"])
        if hello["files"] is not None:
            self._files = tuple(tuple(item) for item in hello["files"])
            _keep((self._path, None), self._files, self._facts_text)

    def _ask(self, line: str | None) -> dict:
        """Send ``line`` (None before the child's first answer) and read one answer."""
        child = self._child
        expired = threading.Event()

        def expire() -> None:
            expired.set()
            child.kill()

        timer = threading.Timer(max(0.0, self._deadline - time.monotonic()), expire)
        timer.start()
        try:
            if line is not None:
                child.stdin.write(line + "\n")
                child.stdin.flush()
            answer = child.stdout.readline()
        except BrokenPipeError:
            answer = ""
        finally:
            timer.cancel()
        if answer.endswith("\n"):
            return json.loads(answer)
        if expired.is_set():
            if self._timeout is not None:
                raise TimeoutError("bean-query timed out")
            raise ValueError("bean-query timed out")
        raise ValueError("the ledger could not be read")


@contextmanager
def read_ledger(ledger_path: Path, *, timeout: float | None = None) -> Iterator[LedgerReader]:
    """A `LedgerReader`, its child stopped on the way out.

    ``timeout`` bounds everything asked of it and raises TimeoutError; the
    default bound raises ValueError, as `run_bean_query` does.
    """
    reader = LedgerReader(ledger_path, timeout)
    try:
        yield reader
    finally:
        reader.close()
