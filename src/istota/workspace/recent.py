"""When the content of each file in a user's home last changed.

The Files page's Recent list. A file's modification time is not enough: a
notes app, a sync script or the playbook bookkeeping rewrites a Markdown file
to change a property in its frontmatter, and one bulk edit of that kind would
fill the list with files nobody wrote in. So the daemon keeps an index, one
row per file, and for Markdown a hash of the body below the frontmatter. When
such a file changes and the hash does not, the row keeps the time it had.
Everything else takes the file's modification time.

The hash has to be known *before* the edit to say anything about it, which is
why this is an index built by a background pass (`run_pass`, the scheduler's
`recent-files` gate) and not a scan when the page opens. Each pass reads some
of the bodies it has none for, the newest first; a frontmatter edit made
before a file was read counts as a change.

**Two ways to list, one walk.** On a local workspace a pass walks the home. On
the Nextcloud mount it never lists the mount, since a listing through rclone's
expired cache re-lists the tree (#934). It asks Nextcloud, and goes down only
folders whose ETag moved (`nextcloud.tree_watch` has the measurements); the
home's own ETag comes from the tree watcher, so a pass over an unchanged home
sends nothing. A folder's ETag is stored once everything below it has been
dealt with, so a pass that ran out of its budget is taken up by the next one.
Storage that does not move ETags is caught by listing each folder again once
in `RELIST_SECONDS`.

Bodies are read through the workspace in both cases, and checked against the
time and size that were listed: the mount can still serve the version before.

A pass never raises, and a listing it could not make deletes nothing.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path

from istota import db
from istota.config import Config
from istota.sandbox.confined import open_regular
from istota.workspace.listing import ListingError, list_dir

logger = logging.getLogger("istota.workspace.recent")

LIST_LIMIT = 100
MARKDOWN = (".md", ".markdown")
#: A larger Markdown file goes by its modification time alone.
MAX_BODY_BYTES = 1024 * 1024
MAX_FILES = 50_000
MAX_DEPTH = 32
FOLDER_MAX_ENTRIES = 10_000
RELIST_SECONDS = 86_400
#: How long the mount may lag behind a listing before its answer is accepted.
SETTLE_SECONDS = 3600
REQUEST_TIMEOUT = 10.0
SKIPPED_FOLDERS = frozenset({"node_modules", "__pycache__"})

#: `body_hash` of a file with no frontmatter rule: not Markdown, too large or
#: unreadable. NULL is a Markdown file whose body has not been read yet.
NO_BODY = ""


@dataclass
class FileRow:
    size: int
    modified: float
    changed: float
    body_hash: str | None


@dataclass(frozen=True)
class Folder:
    files: dict[str, tuple[int, float]]
    #: Name -> ETag, empty where the storage has none.
    folders: dict[str, str]
    truncated: bool = False


@dataclass
class Budget:
    """What one pass may spend on one user."""

    folders: int
    reads: int


@dataclass
class _Index:
    files: dict[str, FileRow] = field(default_factory=dict)
    #: Folder path -> (ETag, when it was listed). The home is "".
    folders: dict[str, tuple[str, float]] = field(default_factory=dict)
    files_in: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    folders_in: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    touched_files: set[str] = field(default_factory=set)
    touched_folders: set[str] = field(default_factory=set)


# --- the body below the frontmatter -------------------------------------------

_FENCE = re.compile(rb"---[ \t]*\n(.*?)(?<=\n)(?:---|\.\.\.)[ \t]*(?:\n|\Z)", re.S)
_PROPERTY = re.compile(rb"[^\s:][^:]*:(?:\s|\Z)")


def body_below_frontmatter(data: bytes) -> bytes:
    """A Markdown file's body, without surrounding blank lines.

    Looser than the skill loader's `_looks_like_frontmatter`, which refuses a
    key with a space in it and an unindented list item; both are ordinary in a
    notes app's properties. A leading `---` that is a horizontal rule stays
    part of the body.
    """
    text = data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n")
    match = _FENCE.match(text)
    if match:
        lines = [line for line in match[1].split(b"\n") if line.strip()]
        if all(line[:1] in b" \t#" or line[:2] == b"- " or line == b"-"
               or _PROPERTY.match(line) for line in lines):
            text = text[match.end():]
    return text.strip()


def is_markdown(name: str) -> bool:
    return name.lower().endswith(MARKDOWN)


# --- listing ------------------------------------------------------------------


def _skipped(name: str) -> bool:
    # A dot name, and the owner file an office program keeps beside a document.
    return name.startswith((".", "~$"))


def _split(path: str) -> list[str]:
    return [part for part in path.split("/") if part]


def _join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def _list_local(home: Path, folder: str) -> Folder | None:
    try:
        listing = list_dir(home, _split(folder), limit=FOLDER_MAX_ENTRIES)
    except ListingError:
        return None
    files, folders = {}, {}
    for entry in listing.entries:
        if _skipped(entry.name):
            continue
        if entry.kind == "file":
            files[entry.name] = (entry.size or 0, entry.modified)
        elif entry.kind == "dir" and entry.name not in SKIPPED_FOLDERS:
            folders[entry.name] = ""
    return Folder(files, folders, truncated=listing.truncated or listing.skipped_names > 0)


def _list_nextcloud(config: Config, root: str, folder: str) -> Folder | None:
    from istota.nextcloud import OcsError, dav

    path = f"{root}/{folder}".rstrip("/")
    try:
        entries = dav.propfind(config, path, depth=1, timeout=REQUEST_TIMEOUT)
    except OcsError as exc:
        if exc.http_status in (403, 404):
            return None
        raise
    files, folders = {}, {}
    for entry in entries:
        name = entry["name"]
        if entry["path"].rstrip("/") == path or not name or _skipped(name):
            continue
        if entry["is_dir"]:
            if name not in SKIPPED_FOLDERS:
                folders[name] = entry["etag"]
            continue
        try:
            modified = parsedate_to_datetime(entry["last_modified"]).timestamp()
        except (TypeError, ValueError):
            continue
        files[name] = (entry["size"] or 0, modified)
    return Folder(files, folders)


def _home_etag(config: Config, root: str) -> str | None:
    """The home's ETag, from the tree watcher where it has one, or None with
    no such home."""
    from istota.nextcloud import OcsError, dav, tree_watch

    etag = tree_watch.directory_etag(root)
    if etag is not None:
        return etag
    try:
        entries = dav.propfind(config, root, depth=0, timeout=REQUEST_TIMEOUT)
    except OcsError as exc:
        if exc.http_status == 404:
            return None
        raise
    return entries[0]["etag"] if entries else None


# --- one user's pass ----------------------------------------------------------


@dataclass
class _Pass:
    home: Path
    list_folder: Callable[[str], Folder | None]
    budget: Budget
    now: float
    #: Whether the workspace can lag behind the listing (the mount).
    lags: bool
    index: _Index

    def body_hash(self, path: str, size: int, modified: float) -> str | None:
        """The hash of the listed version's body, `NO_BODY` where there is no
        telling, or None to ask again in a later pass."""
        if size > MAX_BODY_BYTES:
            return NO_BODY
        if self.budget.reads <= 0:
            return None
        self.budget.reads -= 1
        later = None if self.lags and self.now - modified < SETTLE_SECONDS else NO_BODY
        fd = open_regular(self.home, _split(path), raise_mount_errors=True)
        if fd is None:
            return later
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_BODY_BYTES + 1)
            info = os.fstat(handle.fileno())
        # Nextcloud lists whole seconds.
        same_time = (int(info.st_mtime) == int(modified) if self.lags
                     else info.st_mtime == modified)
        if not same_time or info.st_size != size or len(data) != size:
            # On a local disk the file was written since it was listed: the
            # next pass lists the new version.
            return later if self.lags else None
        return hashlib.sha256(body_below_frontmatter(data)).hexdigest()

    def visit(self, folder: str, etag: str, depth: int = 0) -> bool:
        """Bring `folder` and what is below it up to date. False when some of
        it is left for a later pass."""
        known = self.index.folders.get(folder)
        if etag and known and known[0] == etag and self.now - known[1] < RELIST_SECONDS:
            return True
        if depth > MAX_DEPTH:
            return True
        if self.budget.folders <= 0:
            return False
        self.budget.folders -= 1
        listing = self.list_folder(folder)
        if listing is None:
            # Gone since its parent was listed, or closed to us. What is known
            # of it stays; its going moves the parent's ETag.
            return True
        if not listing.truncated:
            self._drop_missing(folder, listing)
        settled = True
        for name, (size, modified) in listing.files.items():
            settled &= self._take_file(folder, name, size, modified)
        for name in sorted(listing.folders):
            settled &= self.visit(_join(folder, name), listing.folders[name], depth + 1)
        if settled and (etag or known is None):
            self.index.folders[folder] = (etag, self.now)
            self.index.touched_folders.add(folder)
        return settled

    def _take_file(self, folder: str, name: str, size: int, modified: float) -> bool:
        path = _join(folder, name)
        row = self.index.files.get(path)
        if row is None:
            if len(self.index.files) >= MAX_FILES:
                return True
        elif row.modified == modified and row.size == size:
            return True
        body = None if is_markdown(name) else NO_BODY
        changed = min(modified, self.now)
        if row is not None and row.body_hash and body is None:
            body = self.body_hash(path, size, modified)
            if body is None:
                return False
            if body == row.body_hash:
                changed = row.changed
        self.index.files[path] = FileRow(size, modified, changed, body)
        self.index.touched_files.add(path)
        return True

    def _drop_missing(self, folder: str, listing: Folder) -> None:
        index = self.index
        for name in index.files_in[folder] - listing.files.keys():
            self._drop_file(_join(folder, name))
        gone = [_join(folder, name) for name in index.folders_in[folder] - listing.folders.keys()]
        while gone:
            path = gone.pop()
            for name in index.files_in[path]:
                self._drop_file(_join(path, name))
            gone.extend(_join(path, name) for name in index.folders_in[path])
            if index.folders.pop(path, None):
                index.touched_folders.add(path)

    def _drop_file(self, path: str) -> None:
        if self.index.files.pop(path, None):
            self.index.touched_files.add(path)

    def read_bodies(self) -> None:
        """Read bodies not yet known, the newest files first."""
        waiting = [(row.changed, path) for path, row in self.index.files.items()
                   if row.body_hash is None]
        for _changed, path in sorted(waiting, reverse=True):
            if self.budget.reads <= 0:
                return
            row = self.index.files[path]
            body = self.body_hash(path, row.size, row.modified)
            if body is not None:
                row.body_hash = body
                self.index.touched_files.add(path)


def scan_user(
    config: Config, user_id: str, *, now: float | None = None, budget: Budget | None = None,
) -> None:
    """One pass over one user's home. Raises what a listing or read raised,
    after storing what the pass had found by then."""
    home = config.workspace_root(user_id)
    if home is None:
        return
    now = time.time() if now is None else now
    if config.storage_is_nextcloud:
        root = f"/Users/{user_id}"
        etag = _home_etag(config, root)
        if etag is None:
            return
        budget = budget or Budget(folders=100, reads=100)

        def list_folder(folder: str) -> Folder | None:
            return _list_nextcloud(config, root, folder)
    else:
        etag = ""
        budget = budget or Budget(folders=20_000, reads=2_000)

        def list_folder(folder: str) -> Folder | None:
            return _list_local(home, folder)

    with db.get_db(config.db_path) as conn:
        if etag and _nothing_to_do(conn, user_id, etag, now):
            return
        index = _load(conn, user_id)
    work = _Pass(home, list_folder, budget, now, config.storage_is_nextcloud, index)
    try:
        work.visit("", etag)
        work.read_bodies()
    finally:
        _store(config, user_id, index)


#: Users whose last pass failed, so an outage is logged once.
_failing: set[str] = set()


def run_pass(config: Config) -> None:
    """Every user's pass, for the scheduler's gate. Never raises."""
    for user_id in list(config.users):
        try:
            scan_user(config, user_id)
        except Exception as exc:  # noqa: BLE001 - one user's storage must not stop the rest
            if user_id not in _failing:
                logger.warning(
                    "recent files: pass failed user=%s (%s)", user_id, type(exc).__name__)
            _failing.add(user_id)
        else:
            _failing.discard(user_id)


# --- the store ----------------------------------------------------------------


def _nothing_to_do(conn: sqlite3.Connection, user_id: str, etag: str, now: float) -> bool:
    row = conn.execute(
        "SELECT etag, listed_at FROM workspace_folder_index WHERE user_id = ? AND path = ''",
        (user_id,),
    ).fetchone()
    if row is None or row["etag"] != etag or now - row["listed_at"] >= RELIST_SECONDS:
        return False
    return conn.execute(
        "SELECT 1 FROM workspace_file_index WHERE user_id = ? AND body_hash IS NULL LIMIT 1",
        (user_id,),
    ).fetchone() is None


def _load(conn: sqlite3.Connection, user_id: str) -> _Index:
    index = _Index()
    for row in conn.execute(
        "SELECT path, size, modified_at, changed_at, body_hash FROM workspace_file_index "
        "WHERE user_id = ?", (user_id,),
    ):
        index.files[row["path"]] = FileRow(
            row["size"], row["modified_at"], row["changed_at"], row["body_hash"])
    for row in conn.execute(
        "SELECT path, etag, listed_at FROM workspace_folder_index WHERE user_id = ?", (user_id,),
    ):
        index.folders[row["path"]] = (row["etag"], row["listed_at"])

    folders = {path for path in index.folders if path}
    for path in index.files:
        folder, _, name = path.rpartition("/")
        index.files_in[folder].add(name)
        if folder:
            folders.add(folder)
    for path in folders:
        while path:
            parent, _, name = path.rpartition("/")
            index.folders_in[parent].add(name)
            path = parent
    return index


def _store(config: Config, user_id: str, index: _Index) -> None:
    if not index.touched_files and not index.touched_folders:
        return
    with db.get_db(config.db_path) as conn:
        for path in index.touched_files:
            row = index.files.get(path)
            if row is None:
                conn.execute("DELETE FROM workspace_file_index WHERE user_id = ? AND path = ?",
                             (user_id, path))
                continue
            conn.execute(
                "INSERT OR REPLACE INTO workspace_file_index "
                "(user_id, path, size, modified_at, changed_at, body_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, path, row.size, row.modified, row.changed, row.body_hash),
            )
        for path in index.touched_folders:
            state = index.folders.get(path)
            if state is None:
                conn.execute("DELETE FROM workspace_folder_index WHERE user_id = ? AND path = ?",
                             (user_id, path))
                continue
            conn.execute(
                "INSERT OR REPLACE INTO workspace_folder_index (user_id, path, etag, listed_at) "
                "VALUES (?, ?, ?, ?)", (user_id, path, *state),
            )


def forget_user(conn: sqlite3.Connection, user_id: str) -> int:
    """Delete a removed user's index. It is derived, so nothing is archived."""
    conn.execute("DELETE FROM workspace_folder_index WHERE user_id = ?", (user_id,))
    return conn.execute(
        "DELETE FROM workspace_file_index WHERE user_id = ?", (user_id,)).rowcount


def recent_files(conn: sqlite3.Connection, user_id: str, *, limit: int = LIST_LIMIT) -> dict:
    """The newest files by content change, and whether the home has been read
    to the end once."""
    rows = conn.execute(
        "SELECT path, size, changed_at FROM workspace_file_index WHERE user_id = ? "
        "ORDER BY changed_at DESC, path LIMIT ?", (user_id, limit),
    ).fetchall()
    complete = conn.execute(
        "SELECT 1 FROM workspace_folder_index WHERE user_id = ? AND path = ''", (user_id,),
    ).fetchone() is not None
    return {"files": [dict(row) for row in rows], "complete": complete}
