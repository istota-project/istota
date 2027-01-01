"""Copies of the transcripts behind a traffic finding: `traffic_evidence` and its files.

The page or mail that made a task send something is only in the run's transcript, which
the brains' own clean-up deletes within days. When a rule hits, `Checkpoint.close` has
`keep` copy it to `{db_path.parent}/traffic-evidence/<user>/`, where it stays while
`store.kept_tasks` names the task. The database mask covers the place and nothing binds
it. It is not under `logs/`, which `sweep_session_logs` empties.

A copy never makes room for another: the writer may be an attacker, and could push out
the evidence of an earlier task. No log line here names a file, a path or a destination.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import astuple, dataclass, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from istota import db
from istota.lib import du
from istota.outbound import store
from istota.sandbox import confined
from istota.session.session_log import resolve_session_log_dir
from istota.session.session_log_read import find_logs, parse_log_name

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

DIR_NAME = "traffic-evidence"
NATIVE, CLAUDE_CODE = "native", "claude_code"

MAX_COPY_BYTES = 32 * 1024 * 1024
#: Of a longer one: this much from the start, which explains the task, and the rest from
#: the end, where the send is.
HEAD_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 1024 * 1024 * 1024
ORPHAN_SECONDS = 3600
BUSY_TIMEOUT_MS = 5000

#: The type of a line that this module wrote, where it left something out.
MARK = "traffic_evidence"
_STAGED = ".part"

#: The CLI writes others about the account, the sign-in and its requests.
_CONVERSATION = ("user", "assistant", "system", "attachment")
_HARNESS = re.compile(r"h-(\d{1,9})-")


@dataclass(frozen=True)
class Copy:
    """A row."""

    task_id: int
    user_id: str
    attempt: int
    format: str     # native | claude_code
    source: str
    file: str
    bytes: int
    left_out: int
    created_at: str
    id: int = 0


@dataclass(frozen=True)
class _Source:
    format: str
    attempt: int
    name: str
    root: Path
    parts: tuple[str, ...]


_COLUMNS = ", ".join(column.name for column in fields(Copy))


def root(config: Config) -> Path:
    return Path(config.db_path).parent / DIR_NAME


def is_full(config: Config) -> bool:
    """Whether there is no room for one more copy of the largest size."""
    return du.tree_bytes(root(config)) + MAX_COPY_BYTES > MAX_TOTAL_BYTES


def copies(conn: sqlite3.Connection, task_ids: Iterable[int] | None = None) -> list[Copy]:
    """Those of ``task_ids``, or all, the oldest first."""
    asked = None if task_ids is None else json.dumps(list(task_ids))
    return [Copy(*row) for row in conn.execute(
        f"SELECT {_COLUMNS} FROM traffic_evidence "
        "WHERE ?1 IS NULL OR task_id IN (SELECT value FROM json_each(?1)) ORDER BY id", (asked,))]


def open_copy(config: Config, copy: Copy) -> int:
    """A read-only descriptor, which the caller closes. Raises ``OSError``."""
    fd = confined.open_regular(
        root(config).parent, (DIR_NAME, copy.user_id, copy.file), raise_errors=True)
    assert fd is not None  # raise_errors
    return fd


# --- keeping ---------------------------------------------------------------------


def keep(config: Config, task: db.Task, *, attempt: int | None) -> int:
    """Copy the transcripts of the task's ``attempt`` and return how many were copied.

    None is for a send after the attempt: then it is the newest that left any. A source
    that is held already is left, and one that is gone is no error. Nothing is kept for a
    task that no finding keeps. Never raises: a failure is one WARNING and costs the copy.
    """
    made: list[Copy] = []
    failure: Exception | None = None
    try:
        with db.get_db(config.db_path, busy_timeout_ms=BUSY_TIMEOUT_MS) as conn:
            if not _is_kept(conn, config, task.id):
                return 0
            held = {copy.source for copy in copies(conn, [task.id])}
        for source in _sources(config, task, attempt):
            if source.name in held:
                continue
            if is_full(config):
                logger.warning("traffic_evidence_full task=%s", task.id)
                break
            try:
                copied = _copy(config, task, source)
            except Exception as exc:  # noqa: BLE001 - the others may still be copied
                failure = exc
                continue
            if copied is not None:
                made.append(copied)
        if made:
            made = _record(config, task, made)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        failure = exc
        remove_files(config, made)
        made = []
    if failure is not None:
        logger.warning("traffic_evidence_failed task=%s: %s", task.id, type(failure).__name__)
    return len(made)


def _is_kept(conn: sqlite3.Connection, config: Config, task_id: int) -> bool:
    return task_id in store.kept_tasks(conn, config.scheduler.traffic_retention_days)


def _record(config: Config, task: db.Task, made: list[Copy]) -> list[Copy]:
    """Write the rows and return those written. Asked again whether the task is kept,
    since an admin or the user can have given it up during the copy."""
    written = []
    with db.get_db(config.db_path, busy_timeout_ms=BUSY_TIMEOUT_MS) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if _is_kept(conn, config, task.id):
            for copy in made:
                # Another process can have copied the same source in between.
                if conn.execute(
                    f"INSERT OR IGNORE INTO traffic_evidence ({_COLUMNS}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)", astuple(copy)[:-1],
                ).rowcount:
                    written.append(copy)
    remove_files(config, [copy for copy in made if copy not in written])
    return written


def _sources(config: Config, task: db.Task, attempt: int | None) -> list[_Source]:
    found = [*_native_sources(config, task), *_cli_sources(config, task)]
    if attempt is None:
        attempt = max((source.attempt for source in found), default=0)
    return [source for source in found if source.attempt == attempt]


def _native_sources(config: Config, task: db.Task) -> Iterator[_Source]:
    logs = resolve_session_log_dir(config.db_path, config.brain.native.session_log.dir)
    for path in reversed(find_logs(logs, task.user_id, task_id=task.id)):
        name = parse_log_name(path.name)
        if name is not None:
            yield _Source(NATIVE, name["attempt"], path.name, logs, (task.user_id, path.name))


def _cli_sources(config: Config, task: db.Task) -> Iterator[_Source]:
    """``h-<attempt>-<token>/config/projects/<project>/<session>.jsonl`` in the task's
    harness directory. A task can write there where it runs without a sandbox."""
    from istota.executor import get_task_harness_dir

    temp = Path(config.temp_dir)
    harness = get_task_harness_dir(config, task.user_id, task.id)
    above = confined.parts_below(harness, temp) if harness is not None else None
    if not above:
        return
    for run in _names(temp, above):
        made_by = _HARNESS.match(run)
        if made_by is None:
            continue
        projects = (*above, run, "config", "projects")
        for project in _names(temp, projects):
            for name in _names(temp, (*projects, project)):
                if name.endswith(".jsonl"):
                    parts = (*projects, project, name)
                    yield _Source(
                        CLAUDE_CODE, int(made_by[1]), "/".join(parts[len(above):]), temp, parts)


def _names(base: Path, parts: tuple[str, ...]) -> list[str]:
    fd = confined.open_dir(base, *parts)
    if fd is None:
        return []
    try:
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def _copy(config: Config, task: db.Task, source: _Source) -> Copy | None:
    """Copy one, under a name that exists only once the whole file is on disk. None when
    the source is gone, or is no regular file."""
    source_fd = confined.open_regular(source.root, source.parts)
    if source_fd is None:
        return None
    with os.fdopen(source_fd, "rb") as original:
        folder = confined.open_or_create_dirs(
            root(config).parent, (DIR_NAME, task.user_id), mode=0o700)
        try:
            name, staged = _stage(folder, f"task-{task.id}-{source.attempt}")
            try:
                with os.fdopen(staged, "wb") as out:
                    pieces = _pieces(original)
                    left_out = _write(
                        out, pieces if source.format == NATIVE else _conversation(pieces))
                    out.flush()
                    os.fsync(out.fileno())
                    size = out.tell()
                os.rename(name + _STAGED, name, src_dir_fd=folder, dst_dir_fd=folder)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(name + _STAGED, dir_fd=folder)
                raise
        finally:
            os.close(folder)
    return Copy(
        task.id, task.user_id, source.attempt, source.format, source.name, name, size, left_out,
        db.iso_utc_now())


def _stage(folder: int, prefix: str) -> tuple[str, int]:
    """A name that is free, and its staging file, which reserves it. The name is looked at
    after that, so that no other process can have taken it in between."""
    for number in range(1, 1000):
        name = f"{prefix}-{number}.jsonl"
        try:
            fd = os.open(
                name + _STAGED, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                dir_fd=folder)
        except FileExistsError:
            continue
        try:
            os.stat(name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            return name, fd
        os.close(fd)
        os.unlink(name + _STAGED, dir_fd=folder)
    raise FileExistsError("no free name")


# --- what is copied ----------------------------------------------------------------


def _pieces(handle: BinaryIO) -> Iterator[bytes]:
    """The lines, each with its end. One that is longer than a copy comes in pieces."""
    while piece := handle.readline(MAX_COPY_BYTES):
        yield piece


def _mark(event: str, count: int) -> bytes:
    return json.dumps({"type": MARK, "event": event, "bytes": count}).encode() + b"\n"


def _write(out: BinaryIO, pieces: Iterable[bytes]) -> int:
    """Write all of it, or its start, a mark and its end, cut between lines. How many
    bytes are left out."""
    head = held = left_out = 0
    tail: deque[bytes] = deque()
    ended = True
    for piece in pieces:
        if not tail and not left_out and head + len(piece) <= HEAD_BYTES:
            out.write(piece)
            head += len(piece)
            continue
        tail.append(piece)
        held += len(piece)
        # A line that has lost its first piece goes whole.
        while tail and (head + held > MAX_COPY_BYTES or not ended):
            dropped = tail.popleft()
            held -= len(dropped)
            left_out += len(dropped)
            ended = dropped.endswith(b"\n")
    if left_out:
        out.write(_mark("cut", left_out))
    out.writelines(tail)
    return left_out


def _conversation(pieces: Iterable[bytes]) -> Iterator[bytes]:
    """The CLI's lines that are part of the conversation. One that cannot be read, such as
    the last one of a CLI that was killed, is not copied and leaves a mark."""
    unread = 0
    for piece in pieces:
        ended = piece.endswith(b"\n")
        line = None if unread or not ended else _conversation_line(piece)
        if line is not None:
            yield line
            continue
        unread += len(piece)
        if ended:
            yield _mark("unreadable", unread)
            unread = 0
    if unread:
        yield _mark("unreadable", unread)


def _conversation_line(line: bytes) -> bytes | None:
    """The line without the data of its images, nothing for one that is no conversation,
    or None for one that cannot be read."""
    if not line.strip():
        return b""
    try:
        record = json.loads(line)
        if not isinstance(record, dict):
            return None
        if record.get("type") not in _CONVERSATION:
            return b""
        return json.dumps(record).encode() + b"\n" if _drop_image_data(record) else line
    except (ValueError, RecursionError):
        return None


def _drop_image_data(value: Any) -> bool:
    """Put the size in place of base64 data, in an API block and in the CLI's own form of
    a result. Whether there was any. What the model called a tool with stays as it is."""
    if isinstance(value, list):
        return any([_drop_image_data(item) for item in value])
    if not isinstance(value, dict) or value.get("type") == "tool_use":
        return False
    found = False
    for name in ("data", "base64"):
        data = value.get(name)
        if isinstance(data, str) and (name == "base64" or value.get("type") in ("base64", "image")):
            del value[name]
            value["bytes"] = len(data) * 3 // 4 - data[-2:].count("=")
            found = True
    return any([found, *(_drop_image_data(item) for item in value.values())])


# --- giving up -----------------------------------------------------------------------


def drop_rows(conn: sqlite3.Connection, config: Config, task_ids: Iterable[int]) -> list[Copy]:
    """Delete the rows of those of ``task_ids`` that no finding keeps, in the caller's
    transaction. What it returns is for `remove_files`, after the commit."""
    return _drop(conn, config, copies(conn, task_ids), set())


def drop_unkept(config: Config, task_ids: Iterable[int] | None = None) -> None:
    """Delete the copies of tasks that no finding keeps: of ``task_ids``, or of all, and
    then also rows without a file and files without a row that are over an hour old.
    Raises where the kept tasks or the directory cannot be read, and deletes nothing."""
    orphans: list[tuple[str, str]] = []
    with db.get_db(config.db_path) as conn:
        rows = copies(conn, task_ids)
        lost: set[int] = set()
        if task_ids is None:
            # After the rows: a file is there before its row is.
            there = _files(config)
            lost = {copy.id for copy in rows if (copy.user_id, copy.file) not in there}
            known = {(copy.user_id, copy.file) for copy in rows}
            before = time.time() - ORPHAN_SECONDS
            orphans = [key for key, at in there.items() if key not in known and at < before]
        gone = _drop(conn, config, rows, lost)
    _unlink(config, [*((copy.user_id, copy.file) for copy in gone if copy.id not in lost), *orphans])


def _drop(
    conn: sqlite3.Connection, config: Config, rows: list[Copy], lost: set[int],
) -> list[Copy]:
    kept = store.kept_tasks(conn, config.scheduler.traffic_retention_days) if rows else set()
    gone = [copy for copy in rows if copy.task_id not in kept or copy.id in lost]
    conn.executemany("DELETE FROM traffic_evidence WHERE id = ?", [(copy.id,) for copy in gone])
    return gone


def remove_files(config: Config, gone: Iterable[Copy]) -> None:
    """Delete the files of rows that are gone. One that stays has no row any more, so the
    next clean-up takes it."""
    _unlink(config, [(copy.user_id, copy.file) for copy in gone])


def delete_user(config: Config, user_id: str) -> bool:
    """Delete a removed user's files. Their rows go with the profile. Whether there were
    any. Raises ``OSError``."""
    if not confined.valid_part(user_id):
        return False
    try:
        # Takes no link for the directory, and follows none in it.
        shutil.rmtree(root(config) / user_id)
    except FileNotFoundError:
        return False
    return True


def _unlink(config: Config, files: list[tuple[str, str]]) -> None:
    for user_id, name in files:
        try:
            folder = confined.open_dir(
                root(config).parent, DIR_NAME, user_id, raise_errors=True)
            assert folder is not None  # raise_errors
            try:
                os.unlink(name, dir_fd=folder)
            finally:
                os.close(folder)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("traffic_evidence_not_removed: %s", type(exc).__name__)


def _files(config: Config) -> dict[tuple[str, str], float]:
    """Every file under the directory, by user and name, and when it was written. None
    when there is no directory, as after a restore. Raises ``OSError`` for one that
    cannot be read, since its files may all be there."""
    base, found = root(config), {}
    try:
        users = _listing(base.parent, DIR_NAME)
    except FileNotFoundError:
        return {}
    for user_id, info in users.items():
        if stat.S_ISDIR(info.st_mode):
            for name, entry in _listing(base, user_id).items():
                found[user_id, name] = entry.st_mtime
    return found


def _listing(base: Path, name: str) -> dict[str, os.stat_result]:
    fd = confined.open_dir(base, name, raise_errors=True)
    assert fd is not None  # raise_errors
    found = {}
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                # Gone again: a staging file that got its name, say.
                with contextlib.suppress(FileNotFoundError):
                    found[entry.name] = entry.stat(follow_symlinks=False)
    finally:
        os.close(fd)
    return found
