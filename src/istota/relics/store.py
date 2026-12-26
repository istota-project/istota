"""Relics on disk and in the framework database: the one place either is written.

A relic is one row of `relics` and one file, `{db_path.parent}/relics/<id>.html`,
in a directory every sandbox masks. Every function takes the database's path
and opens its own connection.

`save` renames the new file into place inside the row's write transaction, so a
crash can leave a file without its row, or one row behind its file, and never a
torn file. `reconcile` repairs both. A caller that binds a decision to
`Relic.digest` must still hash the bytes it acts on.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from istota.db import database_present, get_db
from istota.lib.atomic_write import write_bytes_atomic
from istota.sandbox.confined import open_dir, open_regular

logger = logging.getLogger("istota.relics.store")

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TITLE_CHARS = 120
#: Saved data, counted as `data_size` does. The page's own storage has the
#: same two caps, so a write it accepts is one the server takes.
MAX_DATA_BYTES = 1024 * 1024
MAX_DATA_KEYS = 500

#: How old a file without a row must be before it goes: a save has renamed its
#: file before its row is visible.
ORPHAN_SECONDS = 3600

_ID = re.compile(r"[0-9a-f]{16}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PAGE_FILE = re.compile(r"([0-9a-f]{16})(?:\.shared)?\.html")
# What `write_bytes_atomic` leaves behind when the process dies before its rename.
_STAGING_FILE = re.compile(r"\.[0-9a-f]{16}(?:\.shared)?\.html\..+")

_COLUMNS = "id, user_id, slug, title, source_path, size, digest, created_at, updated_at"


class RelicError(ValueError):
    """A refusal with a fixed ``reason``: ``bad_name``, ``not_utf8``, ``too_large`` or ``too_many``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Relic:
    id: str
    user_id: str
    slug: str
    title: str
    source_path: str
    size: int
    digest: str
    created_at: str
    updated_at: str
    #: The row is there and the file is not, as after a database restore.
    missing: bool


@dataclass(frozen=True)
class DataChange:
    """What one page changed in its saved data: ``clear`` first, then the keys."""

    set: Mapping[str, str] = field(default_factory=dict)
    remove: tuple[str, ...] = ()
    clear: bool = False


@dataclass(frozen=True)
class Reconciled:
    removed: int = 0
    corrected: int = 0
    missing: int = 0


def relics_dir(db_path: Path | str) -> Path:
    return Path(db_path).parent / "relics"


def valid_id(relic_id: str) -> bool:
    return _ID.fullmatch(relic_id) is not None


def _file_name(relic_id: str) -> str:
    return f"{relic_id}.html"


def _has_file(db_path: Path | str, relic_id: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(relics_dir(db_path) / _file_name(relic_id)).st_mode)
    except OSError:
        return False


def _relic(db_path: Path | str, row: sqlite3.Row) -> Relic:
    return Relic(**dict(row), missing=not _has_file(db_path, row["id"]))


def save(
    db_path: Path, user_id: str, *, slug: str, title: str, source_path: str,
    content: bytes, max_per_user: int,
) -> Relic:
    """Make the relic ``slug`` of ``user_id``, or replace its content.

    A name already in use keeps its id and its saved data. Raises `RelicError`
    for a refusal, and leaves the former version in place on any failure.
    """
    title = " ".join(title.split())[:MAX_TITLE_CHARS]
    if not _SLUG.fullmatch(slug) or not title:
        raise RelicError("bad_name")
    if len(content) > MAX_FILE_BYTES:
        raise RelicError("too_large")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        raise RelicError("not_utf8") from None
    digest = hashlib.sha256(content).hexdigest()
    folder = relics_dir(db_path)
    folder.mkdir(mode=0o700, exist_ok=True)
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id FROM relics WHERE user_id = ? AND slug = ?", (user_id, slug),
        ).fetchone()
        if row is not None:
            relic_id = row["id"]
            conn.execute(
                "UPDATE relics SET title = ?, source_path = ?, size = ?, digest = ?, "
                "updated_at = datetime('now') WHERE id = ?",
                (title, source_path, len(content), digest, relic_id),
            )
        else:
            held = conn.execute(
                "SELECT COUNT(*) FROM relics WHERE user_id = ?", (user_id,),
            ).fetchone()[0]
            if held >= max_per_user:
                raise RelicError("too_many")
            relic_id = secrets.token_hex(8)
            conn.execute(
                "INSERT INTO relics (id, user_id, slug, title, source_path, size, digest) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (relic_id, user_id, slug, title, source_path, len(content), digest),
            )
        write_bytes_atomic(folder / _file_name(relic_id), content, mode=0o600, fsync=True)
        saved = conn.execute(f"SELECT {_COLUMNS} FROM relics WHERE id = ?", (relic_id,)).fetchone()
        return _relic(db_path, saved)


def get_for_owner(db_path: Path, user_id: str, relic_id: str) -> Relic | None:
    """The relic, or None when there is none or it is somebody else's."""
    with get_db(db_path) as conn:
        row = conn.execute(
            f"SELECT {_COLUMNS} FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).fetchone()
    return None if row is None else _relic(db_path, row)


def list_for_user(db_path: Path, user_id: str) -> list[Relic]:
    """The user's relics, the last saved first."""
    with get_db(db_path) as conn:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM relics WHERE user_id = ? ORDER BY updated_at DESC, slug", (user_id,),
        ).fetchall()
    return [_relic(db_path, row) for row in rows]


def read_document(db_path: Path, relic_id: str) -> bytes | None:
    """The relic's HTML as it was saved. The caller has checked who asks."""
    if not valid_id(relic_id):
        return None
    fd = open_regular(relics_dir(db_path), (_file_name(relic_id),))
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def remove(db_path: Path, user_id: str, relic_id: str) -> bool:
    """Delete the relic with its saved data and its file. False when it is not the user's."""
    with get_db(db_path) as conn:
        gone = conn.execute(
            "DELETE FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).rowcount == 1
    if gone:
        delete_files(db_path, relic_id)
    return gone


def delete_files(db_path: Path | str, relic_id: str) -> None:
    """Delete what is on disk for a relic whose row is gone."""
    if not valid_id(relic_id):
        return
    for name in (_file_name(relic_id), f"{relic_id}.shared.html"):
        (relics_dir(db_path) / name).unlink(missing_ok=True)


# --- saved data --------------------------------------------------------------


def data_size(data: Mapping[str, str]) -> int:
    """Bytes of the keys and values in UTF-8.

    ``surrogatepass`` because a page may store half of a surrogate pair, which
    is three bytes here and in the browser's `TextEncoder`.
    """
    return sum(len(text.encode("utf-8", "surrogatepass")) for pair in data.items() for text in pair)


def merged(data: Mapping[str, str], change: DataChange) -> dict[str, str]:
    """``data`` with ``change`` applied, or `RelicError` when that is over a cap."""
    result = {} if change.clear else dict(data)
    for key in change.remove:
        result.pop(key, None)
    result.update(change.set)
    if len(result) > MAX_DATA_KEYS or data_size(result) > MAX_DATA_BYTES:
        raise RelicError("too_large")
    return result


def read_data(db_path: Path, user_id: str, relic_id: str) -> dict[str, str] | None:
    """What the relic's page has saved, or None when the relic is not the user's."""
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT data FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).fetchone()
    return None if row is None else json.loads(row["data"])


def merge_data(db_path: Path, user_id: str, relic_id: str, change: DataChange) -> bool:
    """Apply one page's change, key by key. False when the relic is not the user's."""
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT data FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).fetchone()
        if row is None:
            return False
        data = merged(json.loads(row["data"]), change)
        conn.execute("UPDATE relics SET data = ? WHERE id = ?", (json.dumps(data), relic_id))
        return True


# --- upkeep ------------------------------------------------------------------


def reconcile(db_path: Path) -> Reconciled:
    """Bring the files and the rows back into step after a crash or a restore.

    A file no row names is deleted once it is `ORPHAN_SECONDS` old, a row whose
    file holds something else gets the file's size and digest, and a row whose
    file is missing stays, for its owner to save again.
    """
    if not database_present(db_path):
        return Reconciled()
    folder = open_dir(relics_dir(db_path))
    names = []
    if folder is not None:
        try:
            names = os.listdir(folder)
        finally:
            os.close(folder)
    # After the listing, so a file seen above whose save has finished has its row here.
    with get_db(db_path) as conn:
        digests = {row["id"]: row["digest"] for row in conn.execute("SELECT id, digest FROM relics")}
    removed = 0
    for name in names:
        page = _PAGE_FILE.fullmatch(name)
        orphan = page is not None and page[1] not in digests
        if (orphan or _STAGING_FILE.fullmatch(name)) and _delete_if_old(relics_dir(db_path) / name):
            removed += 1
    corrected = missing = 0
    for relic_id, digest in digests.items():
        content = read_document(db_path, relic_id)
        if content is None:
            missing += 1
        elif hashlib.sha256(content).hexdigest() != digest:
            corrected += _correct_row(db_path, relic_id)
    if removed or corrected:
        logger.info("relics reconciled: files_removed=%d rows_corrected=%d", removed, corrected)
    return Reconciled(removed=removed, corrected=corrected, missing=missing)


def _delete_if_old(path: Path) -> bool:
    try:
        if time.time() - path.lstat().st_mtime < ORPHAN_SECONDS:
            return False
        path.unlink()
    except OSError as exc:
        logger.warning("a stray relic file was not removed: %s", type(exc).__name__)
        return False
    return True


def _correct_row(db_path: Path, relic_id: str) -> bool:
    """Read the file again with the write lock held, since a save may have run since."""
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        content = read_document(db_path, relic_id)
        if content is None:
            return False
        digest = hashlib.sha256(content).hexdigest()
        return conn.execute(
            "UPDATE relics SET size = ?, digest = ? WHERE id = ? AND digest != ?",
            (len(content), digest, relic_id, digest),
        ).rowcount == 1
