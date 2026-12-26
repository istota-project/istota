"""Rendering a registry template in a user's language.

`render` returns the stored translation for the language when a current
``ok`` row exists and the registry's English otherwise, then fills in the
values. Nothing here waits on a model or writes: rendering runs inside
callers' write transactions (a notice is recorded under one), so a write here
would be a nested writer. Missing strings are found by the translator job.

English reads no database. Any other language reads its translations through
a per-process cache keyed by ``(db_path, language)``, checked against the row
count and ``MAX(updated_at)`` on every render. A database error renders English.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterable, Mapping

from istota.i18n import registry, store
from istota.i18n.languages import ENGLISH
from istota.i18n.validate import PLACEHOLDER

logger = logging.getLogger("istota.i18n")

# (db file, language) -> (freshness stamp, the registry it was read against, translations)
_cache: dict[tuple[str, str], tuple[tuple, dict, dict[str, str]]] = {}
_cache_lock = threading.Lock()


def safe_format(template: str, values: Mapping[str, object]) -> str:
    """``template`` with each ``{name}`` replaced by ``str(values[name])``.

    One regex pass rather than `str.format`, so a value holding braces is
    inserted as it is and never read again. KeyError for a placeholder with
    no value (a programming error); a value with no placeholder is ignored.
    """
    return PLACEHOLDER.sub(lambda match: str(values[match.group(1)]), template)


def _db_file(conn: sqlite3.Connection) -> str:
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            return path or ""
    return ""


def _translations(conn: sqlite3.Connection, language: str) -> dict[str, str]:
    try:
        path = _db_file(conn)
        count, latest = conn.execute(
            "SELECT COUNT(*), MAX(updated_at) FROM i18n_strings WHERE language = ?", (language,),
        ).fetchone()
        stamp = (count, latest)
        key = (path, language)
        # An in-memory database has no path to key on, so it is never cached.
        if path:
            with _cache_lock:
                hit = _cache.get(key)
            if hit is not None and hit[0] == stamp and hit[1] is registry.TEMPLATES:
                return hit[2]
        found = store.current(conn, language)
    except sqlite3.Error as exc:
        logger.warning("Could not read the %s translations; using English: %s",
                       language, type(exc).__name__)
        return {}
    if path:
        with _cache_lock:
            _cache[key] = (stamp, registry.TEMPLATES, found)
    return found


def render(conn: sqlite3.Connection | None, language: str, template_id: str, /, **values: object) -> str:
    """The template ``template_id`` in ``language`` with ``values`` filled in.
    Without a ``conn``, in English.

    KeyError for an unknown id or a missing value. Never raises for a database reason.
    """
    template = registry.get(template_id)
    if conn is None or language == ENGLISH:
        return safe_format(template.english, values)
    text = _translations(conn, language).get(template_id, template.english)
    return safe_format(text, values)


def strings_for(conn: sqlite3.Connection, language: str, ids: Iterable[str]) -> dict[str, str]:
    """Each id's template, translated where it can be, else English, with nothing filled in.

    For a page that fills in its own values. KeyError for an unknown id.
    """
    templates = [registry.get(template_id) for template_id in ids]
    if language == ENGLISH:
        return {template.id: template.english for template in templates}
    found = _translations(conn, language)
    return {template.id: found.get(template.id, template.english) for template in templates}
