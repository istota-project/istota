"""A removed user's data, moved into a dated archive (#1196, #1252, #1253, #1251).

`istota user remove` archives the person rather than deleting them: their
records leave the live tables and their files leave the workspace, so an
account re-created under the same id starts empty, and a removal of the wrong
id can still be put back by hand. Purging an archive is a later, separate step.

**Where.** `{db_path.parent}/removed/<user_id>-<UTC date>[-N]/`, 0700, beside
the framework database. That directory is masked in every sandbox and served
by no route, and it is local disk, so nothing in it is on the Nextcloud
account (where a moved folder would keep its shares). An archive holds:

- `rows.db`: the person's rows, one table per live table, every column as
  stored plus `_rowid`, the live row's rowid.
- `files/`: `Users/<id>/` from the workspace.
- `manifest.json`: whose archive it is, what each step did, and
  `completed_at` once every step finished.

Derived data is deleted rather than archived: the memory search index is
rebuilt from what the archive holds.

**Safe to re-run after a partial failure.** An archive with no `completed_at`
is resumed by the next removal of the same id rather than a second one opened.
Rows are copied with the removal's write lock held, committed and read back in
the archive, and only then deleted in the removal's transaction, so a crash
leaves them in both places, never in neither; a rerun copies only rows the
archive does not already hold. A tree is moved with one rename when it can be,
and otherwise copied (`workspace_localize`'s no-follow copier), compared with
its source and only then removed. A workspace mount that is not mounted is a
problem reported, never an empty tree to archive.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from istota.sandbox.user_scope import is_scopable_user_id, scoped_user_dir

if TYPE_CHECKING:
    from istota.config import Config

ARCHIVE_DIRNAME = "removed"
ROWS_FILE = "rows.db"
FILES_DIR = "files"
MODULES_DIR = "modules"
MANIFEST_FILE = "manifest.json"

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


@dataclass
class Archive:
    """One removal's archive directory. Created on the first write."""

    path: Path
    user_id: str


@dataclass
class RemovalReport:
    user_id: str
    archive: Path
    profile_removed: bool
    complete: bool
    done: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def archive_root(db_path: Path | str) -> Path:
    return Path(db_path).parent.resolve() / ARCHIVE_DIRNAME


def _read_manifest(path: Path) -> dict | None:
    try:
        data = json.loads((path / MANIFEST_FILE).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _recreated_since(db_path: Path | str, path: Path, user_id: str) -> bool:
    """Whether the open archive at ``path`` already holds a profile row for
    ``user_id`` while the live database has one again: the id was re-created
    after the removal stopped, and the new person's data is not the old one's."""
    rows = path / ROWS_FILE
    if not rows.exists():
        return False
    try:
        with sqlite3.connect(f"file:{rows}?mode=ro", uri=True) as aconn:
            archived = aconn.execute(
                "SELECT 1 FROM user_profiles WHERE user_id = ? LIMIT 1", (user_id,),
            ).fetchone()
    except sqlite3.Error:
        return False
    if not archived:
        return False
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as live:
            return live.execute(
                "SELECT 1 FROM user_profiles WHERE user_id = ?", (user_id,),
            ).fetchone() is not None
    except sqlite3.Error:
        return False


def open_archive(db_path: Path | str, user_id: str) -> Archive:
    """The unfinished archive of ``user_id`` to resume, else a new dated one.

    Writes nothing: the directory appears with the first row or tree archived.
    """
    if not is_scopable_user_id(user_id):
        raise ValueError(f"cannot archive user id {user_id!r}")
    root = archive_root(db_path)
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if not entry.name.startswith(f"{user_id}-") or entry.is_symlink():
                continue
            manifest = _read_manifest(entry)
            if (manifest and manifest.get("user_id") == user_id and not manifest.get("completed_at")
                    and not _recreated_since(db_path, entry, user_id)):
                return Archive(entry, user_id)
    base = f"{user_id}-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
    name, n = base, 1
    while (root / name).exists() or (root / name).is_symlink():
        n += 1
        name = f"{base}-{n}"
    path = scoped_user_dir(root, name)
    if path is None:
        raise ValueError(f"cannot archive user id {user_id!r}")
    return Archive(path, user_id)


def _write_manifest(archive: Archive, manifest: dict) -> None:
    staging = archive.path / f".{MANIFEST_FILE}.tmp"
    fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(manifest, handle, indent=2, sort_keys=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(staging, archive.path / MANIFEST_FILE)


def _ensure(archive: Archive) -> None:
    root = archive.path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    try:
        archive.path.mkdir(mode=0o700)
    except FileExistsError:
        if archive.path.is_symlink() or not archive.path.is_dir():
            raise
    os.chmod(archive.path, 0o700)
    if _read_manifest(archive.path) is None:
        _write_manifest(archive, {
            "user_id": archive.user_id, "created_at": _now(), "completed_at": None, "steps": {},
        })


def note(archive: Archive, step: str, value: object) -> None:
    """Record what ``step`` did in the manifest."""
    _ensure(archive)
    manifest = _read_manifest(archive.path) or {}
    manifest.setdefault("steps", {})[step] = value
    _write_manifest(archive, manifest)


def mark_complete(archive: Archive) -> None:
    _ensure(archive)
    manifest = _read_manifest(archive.path) or {}
    manifest["completed_at"] = _now()
    _write_manifest(archive, manifest)


# --- rows -------------------------------------------------------------------


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def archive_rows(
    conn: sqlite3.Connection, archive: Archive, table: str, where: str, params: Iterable = (),
) -> int:
    """Move the rows of ``table`` matching ``where`` into the archive.

    In the caller's write transaction on ``conn``: the rows are copied into
    `rows.db` and committed there, checked, and then deleted on ``conn``,
    which the caller commits. ``table`` and ``where`` are the caller's SQL,
    never input. Returns the number of rows moved.
    """
    if not conn.in_transaction:
        raise ValueError("archive_rows requires the caller's write transaction")
    cursor = conn.execute(f"SELECT rowid AS _rowid, * FROM {table} WHERE {where}", tuple(params))
    columns = [d[0] for d in cursor.description]
    rows = [tuple(row) for row in cursor.fetchall()]
    if not rows:
        return 0
    _ensure(archive)
    target = archive.path / ROWS_FILE
    aconn = sqlite3.connect(target, isolation_level=None)
    try:
        os.chmod(target, 0o600)
        aconn.execute("PRAGMA synchronous = FULL")
        aconn.execute("BEGIN IMMEDIATE")
        quoted = [_quote(c) for c in columns]
        aconn.execute(f"CREATE TABLE IF NOT EXISTS {_quote(table)} ({', '.join(quoted)})")
        present = {r[1] for r in aconn.execute(f"PRAGMA table_info({_quote(table)})")}
        for column in columns:
            if column not in present:
                aconn.execute(f"ALTER TABLE {_quote(table)} ADD COLUMN {_quote(column)}")
        aconn.execute(
            f"CREATE INDEX IF NOT EXISTS {_quote(table + '__rowid')} ON {_quote(table)}(_rowid)"
        )
        match = " AND ".join(f"{q} IS ?" for q in quoted)
        insert = (f"INSERT INTO {_quote(table)} ({', '.join(quoted)}) "
                  f"VALUES ({', '.join('?' for _ in columns)})")
        for row in rows:
            # A rerun after a failed removal finds the rows it already copied.
            if aconn.execute(f"SELECT 1 FROM {_quote(table)} WHERE {match} LIMIT 1", row).fetchone():
                continue
            aconn.execute(insert, row)
        aconn.execute("COMMIT")
        missing = [row for row in rows if aconn.execute(
            f"SELECT 1 FROM {_quote(table)} WHERE {match} LIMIT 1", row).fetchone() is None]
    finally:
        aconn.close()
    if missing:
        raise RuntimeError(f"{len(missing)} {table} rows did not reach the archive; nothing deleted")
    rowids = [row[0] for row in rows]
    for start in range(0, len(rowids), 500):
        batch = rowids[start:start + 500]
        conn.execute(
            f"DELETE FROM {table} WHERE rowid IN ({', '.join('?' for _ in batch)})", batch,
        )
    return len(rows)


def archive_memory(conn: sqlite3.Connection, archive: Archive, user_id: str) -> dict:
    """The user's memory (#1196): the index deleted, the rest archived.

    The `channel:<token>` copies of a room's turns belong to the room and stay.
    """
    from istota.memory.search import delete_chunk_ids

    chunk_ids = [r[0] for r in conn.execute(
        "SELECT id FROM memory_chunks WHERE user_id = ?", (user_id,))]
    delete_chunk_ids(conn, chunk_ids)
    moved = {"memory_chunks_deleted": len(chunk_ids)}
    for table in ("knowledge_facts", "knowledge_facts_audit", "sleep_cycle_state"):
        moved[table] = archive_rows(conn, archive, table, "user_id = ?", (user_id,))
    moved["istota_kv"] = archive_rows(
        conn, archive, "istota_kv",
        "user_id = ? AND namespace IN ('_memory_audit', '_memory_curation')", (user_id,),
    )
    return moved


# --- trees ------------------------------------------------------------------


def _tally(path: Path):
    """Regular files and bytes under ``path``, no link followed."""
    from istota.maintenance import workspace_localize as wl

    report = wl.Report(str(path), "", dry_run=True)
    copier = wl._Copier(report, dry_run=True, resume=False, bot_dir_name="")
    count = wl.EntryCount()
    parent = os.open(path.parent, _DIR_FLAGS)
    try:
        copier.copy_subdir(parent, None, path.name, (path.name,), count)
    except wl._CopyError as exc:
        raise OSError(errno.EIO, f"could not read {exc}; left in place") from exc
    finally:
        os.close(parent)
    return count, report.skipped


def archive_tree(archive: Archive, source: Path, dest: str) -> str | None:
    """Move the directory ``source`` to ``dest`` inside the archive.

    Returns None when there is nothing at ``source``, else a line saying what
    moved. A rename where the two are on one filesystem and nothing is at the
    destination yet; otherwise a copy that follows no link and skips anything
    that is not a regular file or directory, a comparison of the two, and only
    then the removal of ``source``. Raises `OSError` with the source left in
    place when the copy falls short.
    """
    from istota.maintenance import workspace_localize as wl

    if not os.path.lexists(source):
        return None
    _ensure(archive)
    target = archive.path / dest
    if target.name != source.name:
        raise ValueError("an archived tree keeps its own name")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not os.path.isdir(source) or os.path.islink(source):
        raise OSError(errno.ENOTDIR, f"{source} is not a directory; left in place")
    if not os.path.lexists(target):
        try:
            os.rename(source, target)
            return f"{source} -> {target}"
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    before, skipped = _tally(source)
    report = wl.Report(str(source), str(target), dry_run=False)
    copier = wl._Copier(report, dry_run=False, resume=True, bot_dir_name="")
    count = wl.EntryCount()
    src_parent = os.open(source.parent, _DIR_FLAGS)
    dst_parent = os.open(target.parent, _DIR_FLAGS)
    try:
        copier.copy_subdir(src_parent, dst_parent, source.name, (target.name,), count)
    except wl._CopyError as exc:
        raise OSError(errno.EIO, f"copy of {source} failed at {exc}; left in place") from exc
    finally:
        os.close(src_parent)
        os.close(dst_parent)
    # A skip the source's own tally did not have is something the copy could
    # not place (the destination held another kind of entry at that name).
    unplaced = [entry for entry in report.skipped
                if (entry[0].split("/", 1)[-1], entry[1]) not in
                {(path.split("/", 1)[-1], why) for path, why in skipped}]
    after, _ = _tally(target)
    if unplaced or after.files < before.files or after.bytes < before.bytes:
        raise OSError(
            errno.EIO,
            f"copy of {source} fell short ({after.files}/{before.files} files"
            f"{', ' + str(len(unplaced)) + ' not placed' if unplaced else ''}); left in place",
        )
    shutil.rmtree(source)
    line = f"{source} -> {target} (copied {before.files} files)"
    if skipped:
        line += f"; not archived: {', '.join(f'{p} ({why})' for p, why in skipped[:20])}"
    return line


def _workspace_problem(config: "Config") -> str | None:
    """Why the workspace cannot be trusted to show what is there, or None.

    An rclone mount that is down, or a host folder that went away, leaves an
    empty stand-in where nothing reads as "nothing to archive" and the files
    come back with the mount. The rule `db_backup` and the persona sync use.
    """
    from istota.lib.workspace_marker import mount_problem

    mount = config.workspace_mount_path
    if mount is None:
        return None
    try:
        resolved = Path(mount).resolve()
    except OSError as exc:
        return f"the workspace mount {mount} cannot be resolved ({exc.strerror or exc})"
    problem = mount_problem(resolved, config.storage_is_nextcloud)
    return f"the workspace mount is not usable: {problem}" if problem else None


def _archive_user_files(config: "Config", archive: Archive, user_id: str,
                        report: RemovalReport) -> None:
    problem = _workspace_problem(config)
    if problem:
        report.problems.append(f"{problem}; Users/{user_id} was left in place")
        return
    root = config.workspace_root(user_id)
    if root is None:
        return
    try:
        moved = archive_tree(archive, root, f"{FILES_DIR}/Users/{user_id}")
    except OSError as exc:
        report.problems.append(f"Users/{user_id} was left in place: {exc}")
        return
    if moved:
        note(archive, "files", moved)
        report.done.append(f"files: {moved}")


def remove_user(config: "Config", user_id: str) -> RemovalReport:
    """Remove ``user_id`` and archive what was theirs. Safe to run again.

    The database half first (`user_profiles.delete_profile`), then the trees.
    The archive is marked complete only when every step finished; anything
    left is in ``problems``, and the next run resumes the same archive.
    """
    from istota import user_profiles

    archive = open_archive(config.db_path, user_id)
    _ensure(archive)
    removed = user_profiles.delete_profile(config.db_path, user_id, archive=archive)
    report = RemovalReport(user_id, archive.path, removed, complete=False)
    steps = (_read_manifest(archive.path) or {}).get("steps", {})
    for step in ("memory",):
        if steps.get(step):
            report.done.append(f"{step}: {steps[step]}")
    _archive_user_files(config, archive, user_id, report)
    if not report.problems:
        mark_complete(archive)
        report.complete = True
    return report
