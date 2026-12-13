"""Renaming a tag in the text of every ledger entry that carries it (ISSUE-1294).

A tag rename re-books the stored rows that carry the tag, but a booking pass
leaves an entry stamped ``edited:``, a ``legacy`` entry and anything typed by
hand as it is, so those kept ``#old``. Renaming one token in an entry's tags
overrides no hand edit, so this rewrites it in every file of each ledger's
include tree: header lines, the indented tag lines beancount takes under a
header, and ``pushtag``/``poptag``. Strings, ``;`` comments and other
undated lines (options, org headings) are left alone, and ``edited:`` stamps
stay. Each ledger is rewritten under its lock and ``bean-check``ed; a ledger
that fails is restored, and its entries are reported as left behind.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Iterable

from .bean_guard import is_refusal, load_ledger
from .dedup import QUOTED_STRING
from .edit import LedgerLocked, _atomic_write, _ledger_lock, restore_snapshots
from .ledger import run_bean_check
from .transactions import _read_ledger_bytes, backup_ledger

logger = logging.getLogger(__name__)

# The characters beancount takes in a tag after the `#`.
_TAG_CHARS = r"A-Za-z0-9\-_/."


def rename_tag_in_text(text: str, old: str, new: str) -> tuple[str, int]:
    """``#old`` as ``#new`` wherever beancount reads a tag; the text and the count."""
    pattern = re.compile(
        rf"(?P<skip>{QUOTED_STRING}|;[^\n]*|^(?![0-9]|pushtag\b|poptag\b)\S[^\n]*)"
        rf"|(?<!\S)#{re.escape(old)}(?![{_TAG_CHARS}])",
        re.DOTALL | re.MULTILINE,
    )
    count = 0

    def replace(match: re.Match) -> str:
        nonlocal count
        if match.group("skip") is not None:
            return match.group(0)
        count += 1
        return f"#{new}"

    return pattern.sub(replace, text), count


def _carrying(entries, tag: str) -> list:
    from beancount.core.data import Transaction

    return [e for e in entries if isinstance(e, Transaction) and tag in (e.tags or ())]


def _entry_ref(entry) -> str:
    """The entry's `id:`, else where it sits."""
    found = entry.meta.get("id")
    if found:
        return str(found)
    return f"{Path(entry.meta.get('filename', '')).name}:{entry.meta.get('lineno', 0)}"


def _left(ledger: str, entries, reason: str) -> list[dict]:
    return [{"ledger": ledger, "entry": _entry_ref(e), "reason": reason} for e in entries]


def rename_tag_in_ledgers(ledgers: Iterable[Any], old: str, new: str) -> dict:
    """Rewrite ``#old`` as ``#new`` in every entry of every ledger.

    ``ledgers`` are ``{name, path}`` entries. ``{"in_place", "left"}``:
    ``in_place`` counts the entries that carried ``old`` and no longer do,
    and ``left`` names each one that still does by its ``id:`` (else its
    file and line), with a reason: ``invalid`` (the ledger had errors, or
    the rewrite would have left it invalid) or ``unchanged`` (the rewrite did
    not reach it). A ledger that refused to load (``unreadable``), whose
    lock was held (``locked``) or whose rewrite raised (``error``, its files
    restored) is named with an empty ``entry``; the other ledgers still go.
    The tag is already renamed in the store when this runs, so a failure here
    is reported rather than raised.
    """
    in_place = 0
    left: list[dict] = []
    for ledger in ledgers:
        name = ledger["name"]
        path = Path(ledger["path"])
        if not path.is_file():
            continue
        try:
            with _ledger_lock(path):
                count, still = _rename_in_ledger(name, path, old, new)
        except LedgerLocked:
            left.append({"ledger": name, "entry": "", "reason": "locked"})
            continue
        except Exception as exc:
            logger.warning(
                "money_tag_rename_ledger_failed ledger=%r error=%s", name, type(exc).__name__,
            )
            left.append({"ledger": name, "entry": "", "reason": "error"})
            continue
        in_place += count
        left += still
    return {"in_place": in_place, "left": left}


def _rename_in_ledger(name: str, path: Path, old: str, new: str) -> tuple[int, list[dict]]:
    """One ledger, under its lock: the entries renamed and those left behind."""
    entries, errors, options = load_ledger(path)
    if any(is_refusal(error) for error in errors):
        return 0, [{"ledger": name, "entry": "", "reason": "unreadable"}]
    before = _carrying(entries, old)
    if not before:
        return 0, []
    if errors:
        return 0, _left(name, before, "invalid")
    snapshots: dict[Path, bytes | None] = {}
    new_texts: dict[Path, str] = {}
    for filename in options.get("include", []):
        file_path = Path(filename)
        data = _read_ledger_bytes(file_path)
        if data is None:
            continue
        original = data.decode("utf-8")
        text, count = rename_tag_in_text(original, old, new)
        if count:
            snapshots[file_path] = data
            new_texts[file_path] = text
    if not new_texts:
        return 0, _left(name, before, "unchanged")
    try:
        for file_path, text in new_texts.items():
            backup_ledger(file_path)
            _atomic_write(file_path, text)
        ok, _ = run_bean_check(path)
        if not ok:
            restore_snapshots(snapshots)
            return 0, _left(name, before, "invalid")
    except BaseException:
        restore_snapshots(snapshots)
        raise
    after = _carrying(load_ledger(path)[0], old)
    return len(before) - len(after), _left(name, after, "unchanged")
