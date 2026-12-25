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

A listing that could not be made deletes nothing. A folder or a file that
cannot be read is left for later, `RETRY_SECONDS` or `SETTLE_SECONDS`, and the
pass goes on with the others; only a server or a mount that does not answer at
all ends it. `run_pass` never raises.
"""

from __future__ import annotations

import errno
import hashlib
import heapq
import logging
import os
import re
import sqlite3
import stat
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path

from istota import db
from istota.config import Config
from istota.sandbox.confined import open_dir, open_regular
from istota.workspace.listing import ListingError, list_dir

logger = logging.getLogger("istota.workspace.recent")

LIST_LIMIT = 100
MARKDOWN = (".md", ".markdown")
#: A larger Markdown file goes by its modification time alone.
MAX_BODY_BYTES = 1024 * 1024
#: A full index gives up the file that has gone unchanged longest.
MAX_FILES = 50_000
MAX_DEPTH = 32
FOLDER_MAX_ENTRIES = 10_000
RELIST_SECONDS = 86_400
#: When a folder that could not be listed is asked for again.
RETRY_SECONDS = 300
#: How long a listed version that cannot be read is waited for, from when it was
#: first seen: the mount may lag behind the listing.
SETTLE_SECONDS = 3600
REQUEST_TIMEOUT = 10.0
#: How long a delete waits for the database to take its file off the list.
FORGET_WAIT_MS = 2000
SKIPPED_FOLDERS = frozenset({"node_modules", "__pycache__"})

#: `body_hash` of a file with no frontmatter rule: not Markdown, too large or
#: unreadable. NULL is a Markdown file whose body has not been read yet.
NO_BODY = ""

#: Per user, the listed versions (time, size) whose body could not be read, and
#: since when. In memory: a restart only starts a wait again.
_waiting: dict[str, dict[str, tuple[float, int, float]]] = {}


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


class FolderFailed(Exception):
    """One folder could not be listed, where its storage does answer."""


def _list_local(home: Path, folder: str) -> Folder | None:
    try:
        listing = list_dir(home, _split(folder), limit=FOLDER_MAX_ENTRIES)
    except ListingError:
        return None
    except OSError as exc:
        if exc.errno == errno.ENOTCONN or not os.path.isdir(home):
            raise
        raise FolderFailed(str(exc)) from exc
    files, folders = {}, {}
    for entry in listing.entries:
        if _skipped(entry.name):
            continue
        if entry.kind == "file":
            files[entry.name] = (entry.size or 0, entry.modified)
        elif entry.kind == "dir" and entry.name not in SKIPPED_FOLDERS:
            folders[entry.name] = ""
    return Folder(files, folders, truncated=listing.truncated)


def _list_nextcloud(config: Config, root: str, folder: str) -> Folder | None:
    from istota.nextcloud import OcsError, dav

    path = f"{root}/{folder}".rstrip("/")
    try:
        entries = dav.propfind(config, path, depth=1, timeout=REQUEST_TIMEOUT)
    except OcsError as exc:
        if exc.http_status in (403, 404):
            return None
        if exc.http_status is None and not _server_answers(config, root):
            raise
        raise FolderFailed(f"HTTP {exc.http_status}" if exc.http_status else str(exc)) from exc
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


def _server_answers(config: Config, root: str) -> bool:
    from istota.nextcloud import OcsError, dav

    try:
        dav.propfind(config, root, depth=0, timeout=REQUEST_TIMEOUT)
    except OcsError as exc:
        return exc.http_status is not None
    return True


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


def _still_there(home: Path, folder: str, names: set[str]) -> set[str]:
    """Which of `names` are in `folder`, all of them when it cannot be told."""
    fd = open_dir(home, *_split(folder))
    if fd is None:
        return names
    found = set()
    try:
        for name in names:
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                found.add(name)
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                found.add(name)
    finally:
        os.close(fd)
    return found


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
    waiting: dict[str, tuple[float, int, float]]
    #: Folders that could not be listed, and why.
    failed: dict[str, str] = field(default_factory=dict)
    #: (changed, path), oldest first, once the index is full.
    oldest: list[tuple[float, str]] | None = None

    def body_hash(self, path: str, size: int, modified: float) -> str | None:
        """The hash of the listed version's body, `NO_BODY` where there is no
        telling, or None to ask again in a later pass."""
        if size > MAX_BODY_BYTES:
            return NO_BODY
        if self.budget.reads <= 0:
            return None
        self.budget.reads -= 1
        try:
            data = self._read_version(path, size, modified)
        except PermissionError:
            return NO_BODY
        except OSError as exc:
            if exc.errno == errno.ENOTCONN:
                raise
            data = None
        if data is not None:
            self.waiting.pop(path, None)
            return hashlib.sha256(body_below_frontmatter(data)).hexdigest()
        since = self.now
        if self.waiting.get(path, ())[:2] == (modified, size):
            since = self.waiting[path][2]
        self.waiting[path] = (modified, size, since)
        if self.now - since < SETTLE_SECONDS:
            return None
        del self.waiting[path]
        return NO_BODY

    def _read_version(self, path: str, size: int, modified: float) -> bytes | None:
        """The listed version's bytes, or None where the file is another one:
        the mount still serves the one before, or a local file was written
        since it was listed."""
        fd = open_regular(self.home, _split(path), raise_errors=True)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_BODY_BYTES + 1)
            info = os.fstat(handle.fileno())
        # Nextcloud lists whole seconds.
        same_time = (int(info.st_mtime) == int(modified) if self.lags
                     else info.st_mtime == modified)
        return data if same_time and info.st_size == size == len(data) else None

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
        failed_before = len(self.failed)
        try:
            listing = self.list_folder(folder)
        except FolderFailed as exc:
            self.failed[folder] = str(exc)
            return True
        if listing is None:
            # Gone since its parent was listed, or closed to us. What is known
            # of it stays; its going moves the parent's ETag.
            return True
        self._drop_missing(folder, listing)
        settled = True
        for name, (size, modified) in listing.files.items():
            settled &= self._take_file(folder, name, size, modified)
        for name in sorted(listing.folders):
            settled &= self.visit(_join(folder, name), listing.folders[name], depth + 1)
        if settled and (etag or known is None):
            listed_at = self.now
            if len(self.failed) > failed_before:
                # Due again soon, and so is every folder above it.
                listed_at -= RELIST_SECONDS - RETRY_SECONDS
            self.index.folders[folder] = (etag, listed_at)
            self.index.touched_folders.add(folder)
        return settled

    def _take_file(self, folder: str, name: str, size: int, modified: float) -> bool:
        path = _join(folder, name)
        row = self.index.files.get(path)
        changed = min(modified, self.now)
        if row is None:
            if not self._make_room(changed):
                return True
        elif row.modified == modified and row.size == size:
            return True
        body = None if is_markdown(name) else NO_BODY
        if row is not None and row.body_hash and body is None:
            body = self.body_hash(path, size, modified)
            if body is None:
                return False
            if body == row.body_hash:
                changed = row.changed
        self.index.files[path] = FileRow(size, modified, changed, body)
        self.index.touched_files.add(path)
        if self.oldest is not None:
            heapq.heappush(self.oldest, (changed, path))
        return True

    def _make_room(self, changed: float) -> bool:
        """Whether a file that changed at `changed` has a place in the index,
        in a full one by dropping an older file."""
        files = self.index.files
        if len(files) < MAX_FILES:
            return True
        if self.oldest is None:
            self.oldest = [(row.changed, path) for path, row in files.items()]
            heapq.heapify(self.oldest)
        while self.oldest:
            oldest, path = self.oldest[0]
            row = files.get(path)
            if row is not None and row.changed == oldest:
                if oldest >= changed:
                    return False
                heapq.heappop(self.oldest)
                self._drop_file(path)
                return True
            heapq.heappop(self.oldest)
        return False

    def _drop_missing(self, folder: str, listing: Folder) -> None:
        index = self.index
        files = index.files_in[folder] - listing.files.keys()
        folders = index.folders_in[folder] - listing.folders.keys()
        if listing.truncated:
            files -= _still_there(self.home, folder, files)
            folders -= _still_there(self.home, folder, folders)
        for name in files:
            self._drop_file(_join(folder, name))
        gone = [_join(folder, name) for name in folders]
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
            self.waiting.pop(path, None)

    def read_bodies(self) -> None:
        """Read bodies not yet known, the newest files first, and after them
        the ones that could not be read before."""
        unread = sorted((path in self.waiting, -row.changed, path)
                        for path, row in self.index.files.items() if row.body_hash is None)
        for _tried, _changed, path in unread:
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
    """One pass over one user's home. Raises when the storage does not answer,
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
    work = _Pass(home, list_folder, budget, now, config.storage_is_nextcloud, index,
                 _waiting.setdefault(user_id, {}))
    try:
        work.visit("", etag)
        work.read_bodies()
    finally:
        _store(config, user_id, home, index)
        for folder, reason in work.failed.items():
            if (user_id, folder) not in _reported:
                _reported.add((user_id, folder))
                logger.warning("recent files: could not list folder=%r user=%s (%s)",
                               folder, user_id, reason)


#: Folders already reported, so one that keeps failing is logged once.
_reported: set[tuple[str, str]] = set()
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


def _store(config: Config, user_id: str, home: Path, index: _Index) -> None:
    if not index.touched_files and not index.touched_folders:
        return
    with db.get_db(config.db_path) as conn:
        # Looked at under the write lock: `istota user remove` moves the home,
        # then forgets the user, so a pass can leave no row behind either way.
        conn.execute("BEGIN IMMEDIATE")
        if not os.path.isdir(home):
            return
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


def forget_file(config: Config, user_id: str, path: Path) -> None:
    """Take a file deleted through istota off the list now rather than after
    the next pass. Never raises: the file is gone, and that pass drops the row
    as well. A pass already running may still store a file it saw before the
    delete, until the pass after it."""
    home = config.workspace_root(user_id)
    if home is None or not path.is_relative_to(home):
        return
    try:
        with db.get_db(config.db_path, busy_timeout_ms=FORGET_WAIT_MS) as conn:
            conn.execute("DELETE FROM workspace_file_index WHERE user_id = ? AND path = ?",
                         (user_id, path.relative_to(home).as_posix()))
    except sqlite3.Error as exc:
        logger.warning("recent files: a deleted file stays listed until the next pass (%s)",
                       type(exc).__name__)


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
