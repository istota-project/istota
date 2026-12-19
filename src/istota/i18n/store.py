"""The `i18n_strings` table: each language's translation of each registry template.

A row is keyed by ``(language, template_id)`` and carries the registry's
`source_sha256` from when it was written. Only an ``ok`` row whose hash is
still the registry's is ever rendered (`current`); anything else renders as
English. The translator job asks `due` what to translate next and records each
answer with `store_ok` or `store_failure`; the admin page reads `rows` and
writes with `store_ok(origin="admin")`, `mark_reviewed`, `reject` and `forget`.

Every write is its own short transaction, so the job never holds a write lock
across a model call. A model write checks two things inside it: the template it
translated is still the registry's (an English edited since the batch began
writes nothing), and no current admin row is in the way (an admin's text wins).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from istota.i18n import registry, validate
from istota.i18n.languages import ENGLISH
from istota.i18n.registry import Template

MAX_ATTEMPTS = 3

# The wait after the n-th failed attempt. The third is the last, so its wait
# only matters once the template's English changes and the count starts over.
_BACKOFF = (timedelta(hours=1), timedelta(hours=6), timedelta(hours=24))

_ORIGINS = ("model", "admin")
_FAILURE_STATUSES = ("rejected", "failed")


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(timezone.utc)


def backoff(attempts: int) -> timedelta:
    """How long a string waits after its ``attempts``-th failure."""
    return _BACKOFF[min(max(attempts, 1), len(_BACKOFF)) - 1]


def _language(language: str) -> str:
    if not isinstance(language, str) or not language or language == ENGLISH:
        raise ValueError("i18n_strings holds translations only, never English")
    return language


def _registered(template: Template) -> bool:
    """Whether ``template`` is still what the registry holds under its id."""
    now = registry.TEMPLATES.get(template.id)
    return now is not None and registry.source_sha256(now) == registry.source_sha256(template)


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[None]:
    """One short write transaction, or the caller's when it already holds one."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _row(conn: sqlite3.Connection, language: str, template_id: str) -> sqlite3.Row | None:
    cursor = conn.execute(
        "SELECT * FROM i18n_strings WHERE language = ? AND template_id = ?",
        (language, template_id),
    )
    cursor.row_factory = sqlite3.Row
    return cursor.fetchone()


def _admin_holds(existing: sqlite3.Row | None, template: Template) -> bool:
    return (
        existing is not None
        and existing["origin"] == "admin"
        and existing["source_sha256"] == registry.source_sha256(template)
    )


def current(conn: sqlite3.Connection, language: str) -> dict[str, str]:
    """``template_id -> text`` for the ``ok`` rows made from the registry's English as it is now."""
    found: dict[str, str] = {}
    for template_id, sha, text in conn.execute(
        "SELECT template_id, source_sha256, text FROM i18n_strings"
        " WHERE language = ? AND status = 'ok' AND text IS NOT NULL",
        (language,),
    ):
        template = registry.TEMPLATES.get(template_id)
        if template is not None and sha == registry.source_sha256(template):
            found[template_id] = text
    return found


def rows(conn: sqlite3.Connection, language: str) -> list[dict]:
    """Every row for ``language``, by template id, with ``stale`` when its English has changed."""
    cursor = conn.execute(
        "SELECT * FROM i18n_strings WHERE language = ? ORDER BY template_id", (language,),
    )
    cursor.row_factory = sqlite3.Row
    out = []
    for row in cursor.fetchall():
        item = dict(row)
        template = registry.TEMPLATES.get(item["template_id"])
        item["stale"] = template is None or item["source_sha256"] != registry.source_sha256(template)
        out.append(item)
    return out


def due(conn: sqlite3.Connection, language: str, now: datetime) -> list[Template]:
    """The registry templates the translator should try for ``language`` at ``now``.

    A template with no row or a stale one is due. A current model row that
    failed is due once its backoff has passed, until `MAX_ATTEMPTS`. A current
    ``ok`` row and a current admin row are never due.
    """
    cursor = conn.execute(
        "SELECT template_id, source_sha256, status, origin, attempts, next_attempt_at"
        " FROM i18n_strings WHERE language = ?",
        (language,),
    )
    cursor.row_factory = sqlite3.Row
    existing = {row["template_id"]: row for row in cursor.fetchall()}
    stamp = _stamp(now)
    out = []
    for template in registry.TEMPLATES.values():
        row = existing.get(template.id)
        if row is None or row["source_sha256"] != registry.source_sha256(template):
            out.append(template)
            continue
        if row["status"] == "ok" or row["origin"] == "admin":
            continue
        if row["attempts"] >= MAX_ATTEMPTS:
            continue
        if row["next_attempt_at"] is None or row["next_attempt_at"] <= stamp:
            out.append(template)
    return out


def summary(conn: sqlite3.Connection, language: str) -> dict[str, int]:
    """How far ``language`` is translated: a count per state over the registry.

    ``ok``, ``rejected`` and ``failed`` count current rows by status; ``pending``
    counts templates with no row or a stale one. ``stuck`` counts the current
    model rows `due` will not try again (`MAX_ATTEMPTS` reached), which only a
    changed English or an admin moves on; an admin's own rejection is not stuck.
    """
    cursor = conn.execute(
        "SELECT template_id, source_sha256, status, origin, attempts"
        " FROM i18n_strings WHERE language = ?",
        (language,),
    )
    cursor.row_factory = sqlite3.Row
    existing = {row["template_id"]: row for row in cursor.fetchall()}
    counts = {"ok": 0, "rejected": 0, "failed": 0, "pending": 0, "stuck": 0}
    for template in registry.TEMPLATES.values():
        row = existing.get(template.id)
        if row is None or row["source_sha256"] != registry.source_sha256(template):
            counts["pending"] += 1
            continue
        counts[row["status"]] += 1
        if row["status"] != "ok" and row["origin"] == "model" and row["attempts"] >= MAX_ATTEMPTS:
            counts["stuck"] += 1
    return counts


def store_ok(conn: sqlite3.Connection, language: str, template: Template, text: str, *,
             origin: str, model: str | None, by: str | None = None,
             now: datetime | None = None) -> bool:
    """Store a usable translation. True when a row was written.

    ``text`` must pass `validate.check`; ValueError naming the code otherwise,
    since the store is the last place an unchecked string could get in. An
    admin's write (``origin="admin"``, ``by`` the admin) counts as reviewed by
    them. A model write is dropped when the template changed since the batch
    began or a current admin row is in the way.
    """
    language = _language(language)
    if origin not in _ORIGINS:
        raise ValueError(f"unknown origin {origin!r}")
    failure = validate.check(template, text)
    if failure is not None:
        raise ValueError(f"translation refused: {failure}")
    stored = validate.clean(text)
    stamp = _stamp(_now(now))
    reviewed_at = stamp if origin == "admin" and by else None
    reviewed_by = by if reviewed_at else None
    with _write(conn):
        if not _registered(template):
            return False
        if origin == "model" and _admin_holds(_row(conn, language, template.id), template):
            return False
        conn.execute(
            "INSERT INTO i18n_strings (language, template_id, source_sha256, text, status, origin,"
            " failure, model, attempts, next_attempt_at, reviewed_at, reviewed_by, updated_at)"
            " VALUES (?, ?, ?, ?, 'ok', ?, NULL, ?, 0, NULL, ?, ?, ?)"
            " ON CONFLICT (language, template_id) DO UPDATE SET"
            " source_sha256 = excluded.source_sha256, text = excluded.text, status = 'ok',"
            " origin = excluded.origin, failure = NULL, model = excluded.model, attempts = 0,"
            " next_attempt_at = NULL, reviewed_at = excluded.reviewed_at,"
            " reviewed_by = excluded.reviewed_by, updated_at = excluded.updated_at",
            (language, template.id, registry.source_sha256(template), stored, origin,
             model if origin == "model" else None, reviewed_at, reviewed_by, stamp),
        )
    return True


def store_failure(conn: sqlite3.Connection, language: str, template: Template, *,
                  status: str, failure: str, model: str | None,
                  now: datetime | None = None) -> bool:
    """Record a model attempt that produced nothing usable. True when a row was written.

    The attempt count goes up while the row's hash is current and starts over
    at one when it is not, and the row is not due again until `backoff` has
    passed. Dropped like a model `store_ok`: a changed template or a current
    admin row. A current ``ok`` row is left alone too: a failed retry of a
    string that already has a translation does not take it away.
    """
    language = _language(language)
    if status not in _FAILURE_STATUSES:
        raise ValueError(f"unknown failure status {status!r}")
    if failure not in validate.FAILURES:
        raise ValueError(f"unknown failure code {failure!r}")
    moment = _now(now)
    sha = registry.source_sha256(template)
    with _write(conn):
        if not _registered(template):
            return False
        existing = _row(conn, language, template.id)
        if _admin_holds(existing, template):
            return False
        if existing is not None and existing["source_sha256"] == sha:
            if existing["status"] == "ok":
                return False
            attempts = existing["attempts"] + 1
        else:
            attempts = 1
        conn.execute(
            "INSERT INTO i18n_strings (language, template_id, source_sha256, text, status, origin,"
            " failure, model, attempts, next_attempt_at, reviewed_at, reviewed_by, updated_at)"
            " VALUES (?, ?, ?, NULL, ?, 'model', ?, ?, ?, ?, NULL, NULL, ?)"
            " ON CONFLICT (language, template_id) DO UPDATE SET"
            " source_sha256 = excluded.source_sha256, text = NULL, status = excluded.status,"
            " origin = 'model', failure = excluded.failure, model = excluded.model,"
            " attempts = excluded.attempts, next_attempt_at = excluded.next_attempt_at,"
            " reviewed_at = NULL, reviewed_by = NULL, updated_at = excluded.updated_at",
            (language, template.id, sha, status, failure, model, attempts,
             _stamp(moment + backoff(attempts)), _stamp(moment)),
        )
    return True


def mark_reviewed(conn: sqlite3.Connection, language: str, template_id: str, by: str, *,
                  now: datetime | None = None) -> bool:
    """Record that ``by`` read the ``ok`` translation. False when there is none.

    ``updated_at`` stays: the text did not change, and a model row touched
    here must not count against the translator's hourly cap.
    """
    stamp = _stamp(_now(now))
    with _write(conn):
        cursor = conn.execute(
            "UPDATE i18n_strings SET reviewed_at = ?, reviewed_by = ?"
            " WHERE language = ? AND template_id = ? AND status = 'ok'",
            (stamp, by, language, template_id),
        )
    return cursor.rowcount == 1


def reject(conn: sqlite3.Connection, language: str, template_id: str, by: str, *,
           now: datetime | None = None) -> bool:
    """Set the translation aside so the string renders as English. False when there is no row.

    The row becomes an admin row made from the English as it is now, so the
    job leaves it alone until the English changes or `forget` deletes it.
    """
    template = registry.TEMPLATES.get(template_id)
    if template is None:
        return False
    stamp = _stamp(_now(now))
    with _write(conn):
        cursor = conn.execute(
            "UPDATE i18n_strings SET source_sha256 = ?, text = NULL, status = 'rejected',"
            " origin = 'admin', failure = 'admin_rejected', next_attempt_at = NULL,"
            " reviewed_at = ?, reviewed_by = ?, updated_at = ?"
            " WHERE language = ? AND template_id = ?",
            (registry.source_sha256(template), stamp, by, stamp, language, template_id),
        )
    return cursor.rowcount == 1


def forget(conn: sqlite3.Connection, language: str, template_id: str) -> bool:
    """Delete the row, so the job translates the string again on its next tick."""
    with _write(conn):
        cursor = conn.execute(
            "DELETE FROM i18n_strings WHERE language = ? AND template_id = ?",
            (language, template_id),
        )
    return cursor.rowcount == 1


def model_attempts_since(conn: sqlite3.Connection, since: datetime) -> int:
    """How many strings the model has been asked for since ``since``, for the hourly cap."""
    row = conn.execute(
        "SELECT COUNT(*) FROM i18n_strings WHERE origin = 'model' AND updated_at >= ?",
        (_stamp(since),),
    ).fetchone()
    return int(row[0])
