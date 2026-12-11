"""The one-time move of the Baileys state into `state_dir` (ISSUE-1216).

Before ISSUE-1216 the socket, the session with its archives, and the media
staging directory sat directly in `db_path.parent`. They now live in
`{db_path.parent}/whatsapp`, which on the compose stack is the `whatsapp`
volume. `settle` moves an existing install's copies there when the daemon
starts the bridge, once, and writes `state_dir.MOVED_MARKER` when it is done or
there was nothing to move. The sidecar will not start until the marker exists.

The session is a full WhatsApp account, so the move is copy, verify, mark, and
only then delete:

- It waits for the old session and media to stop changing first. On the
  stack's first start after the update, the previous release's sidecar can
  still be running against them; it appends to `sidecar.log` every two
  seconds while it has no daemon, so a quiet tree is one nothing holds.
- Each file is copied to a `PARTIAL_SUFFIX` name, flushed, and renamed into
  place, so a file at its final name is always a complete copy.
- Before the first copy, anything at a new path that is not a copy of the old
  refuses the move: a session assembled from two sources is worse than either.
  Staged media is the exception, since a Cloud install stages photos there
  too; there only a same-named file that differs refuses.
- `IN_PROGRESS` is written before the first copy and removed with the marker.
  Before the marker nothing but this module writes the new tree (the sidecar
  refuses without the marker, and `pair` comes through here), so a run that
  finds it treats the new tree as its own: it makes the copy match the old
  files again rather than refusing over a copy of a file that changed since.
- Both trees are compared in full before the marker is written, and the marker
  and its directory are flushed before anything old is deleted. A failure at
  any point leaves the old files where they were and the sidecar refused, and
  the next start tries again.
- Once marked, the move never runs again. A deletion that fails after the
  marker leaves the old copy behind, logged, and later starts say so; nothing
  retries it, because the new copy may since have changed.

One run at a time, under an `flock` on `LOCK_NAME`: the daemon and an
own-sidecar `istota whatsapp pair` can both get here.

The copy rather than a rename because on the stack the two paths are on
different filesystems (the state bind and the volume), where `rename(2)` is
`EXDEV`.
"""

from __future__ import annotations

import fcntl
import filecmp
import logging
import os
import shutil
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import baileys_bridge, media
from .state_dir import MOVED_MARKER, state_dir

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ...config import Config

logger = logging.getLogger(__name__)

#: The name a file is copied under before it is renamed into place.
PARTIAL_SUFFIX = ".istota-moving"

#: Written in the state directory before the first copy, removed after the
#: marker: the new tree is this module's own while it exists.
IN_PROGRESS = ".move-in-progress"

LOCK_NAME = ".move.lock"

#: How long the old tree must have gone unchanged before it is copied, and how
#: long to wait for that. A sidecar with no daemon writes every two seconds.
QUIET_SECONDS = 10.0
QUIET_WAIT_SECONDS = 90.0
QUIET_POLL_SECONDS = 2.0


class _Refused(Exception):
    """The move cannot go on without someone looking at it."""


def settle(config: "Config") -> bool:
    """Move the old layout into the state directory, once. Never raises.

    True when the directory is ready for the sidecar: marked now or earlier.
    False when it is not, with the reason logged; the old files are then where
    they were, and the caller starts no bridge.
    """
    root = state_dir(config)
    try:
        baileys_bridge.ensure_state_dir(root)
        lock_fd = os.open(
            root / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600,
        )
    except OSError as exc:
        _log_refusal(root, f"the directory could not be prepared ({exc})")
        return False
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        return _settle_locked(config, root)
    except Exception as exc:  # noqa: BLE001 — a boot path; the reason is logged
        _log_refusal(root, f"{type(exc).__name__}: {exc}")
        return False
    finally:
        os.close(lock_fd)


def unmoved_old_layout(config: "Config") -> list[Path]:
    """The old directories still waiting to be moved, for `doctor`. Never raises.

    Empty once the marker is written: what is left beside the database after
    that is a leftover copy, which `settle` logs, not a pending move.
    """
    try:
        if os.path.lexists(state_dir(config) / MOVED_MARKER):
            return []
        return [source for source, _name, _strict in _old_locations(config)]
    except (OSError, ValueError):
        return []


def _settle_locked(config: "Config", root: Path) -> bool:
    marker = root / MOVED_MARKER
    if os.path.lexists(marker):
        _note_leftovers(config)
        return True
    sentinel = root / IN_PROGRESS
    try:
        moves = _planned_moves(config, root)
        if moves:
            _wait_until_quiet([source for source, _dest, _strict in moves])
        resuming = os.path.lexists(sentinel)
        if not resuming:
            for source, dest, strict in moves:
                _refuse_foreign(source, dest, strict)
            _write_new_file(sentinel, "")
        for source, dest, strict in moves:
            _copy_tree(source, dest, strict=strict, resync=resuming)
        for source, dest, strict in moves:
            _verify_same(source, dest, strict)
        _fsync_dir(root)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        _write_new_file(marker, f"moved {stamp}\n")
    except _Refused as exc:
        _log_refusal(root, str(exc))
        return False

    # The marker exists from here, so nothing below may report the move failed:
    # the next start would take the marker's word and skip the deletes.
    durable = True
    try:
        os.unlink(sentinel)
        _fsync_dir(root)
    except OSError:
        durable = False
    for source, _dest, _strict in moves:
        if not durable:
            _warn_left(source, root, "the move's directory could not be flushed")
            continue
        try:
            shutil.rmtree(source)
        except OSError as exc:
            _warn_left(source, root, type(exc).__name__)
    if durable:
        _remove_old_socket(config)
    if moves:
        logger.info("whatsapp.state_moved count=%d to=%s", len(moves), root)
    return True


def _old_locations(config: "Config") -> list[tuple[Path, str, bool]]:
    """Each old directory: its path, its name under the state directory, and
    whether the new copy must match it exactly (a credential) or may hold
    more (staged media)."""
    old_root = Path(config.db_path).parent
    found: list[tuple[Path, str, bool]] = []
    if not (config.whatsapp.baileys.session_dir or "").strip():
        session = old_root / baileys_bridge.SESSION_DIR_NAME
        if os.path.lexists(session):
            found.append((session, session.name, True))
        for archive in baileys_bridge.session_archives(session):
            found.append((archive, archive.name, True))
    staging = old_root / media.MEDIA_DIR_NAME
    if os.path.lexists(staging):
        found.append((staging, staging.name, False))
    return found


def _planned_moves(config: "Config", root: Path) -> list[tuple[Path, Path, bool]]:
    moves = []
    for source, name, strict in _old_locations(config):
        if not stat.S_ISDIR(os.lstat(source).st_mode):
            raise _Refused(f"{source} is not a directory")
        moves.append((source, root / name, strict))
    return moves


def _wait_until_quiet(sources: list[Path]) -> None:
    deadline = time.monotonic() + QUIET_WAIT_SECONDS
    while True:
        now = time.time()
        idle = now - _newest_mtime(sources, now)
        if idle >= QUIET_SECONDS:
            return
        if time.monotonic() >= deadline:
            raise _Refused(
                f"the old files are still being written ({idle:.0f}s since the "
                "last change), most likely by a WhatsApp sidecar from the "
                "previous release; stop it, then restart the daemon"
            )
        time.sleep(QUIET_POLL_SECONDS)


def _newest_mtime(sources: list[Path], now: float) -> float:
    """The newest change in the trees, ignoring a stamp in the future: a
    writer running now stamps now, and a skewed copy would never go quiet."""
    newest = 0.0
    for source in sources:
        for directory, dirnames, filenames in os.walk(source):
            for name in [*dirnames, *filenames, "."]:
                try:
                    mtime = os.lstat(os.path.join(directory, name)).st_mtime
                except FileNotFoundError:
                    continue
                if mtime <= now + 1:
                    newest = max(newest, mtime)
    return newest


def _refuse_foreign(source: Path, dest: Path, strict: bool) -> None:
    """Refuse before copying anything if the new path holds something that is
    not a copy of the old; nothing is written into somebody else's tree."""
    if not os.path.lexists(dest):
        return
    if not stat.S_ISDIR(os.lstat(dest).st_mode):
        raise _Refused(f"{dest} exists and is not a directory")
    for name in sorted(os.listdir(dest)):
        if name.endswith(PARTIAL_SUFFIX):
            continue
        src, dst = source / name, dest / name
        if not os.path.lexists(src):
            if strict:
                raise _Refused(f"{dst} is not in {source}; the new path holds something else")
            continue
        if stat.S_ISDIR(os.lstat(dst).st_mode) and stat.S_ISDIR(os.lstat(src).st_mode):
            _refuse_foreign(src, dst, strict)
        elif not _same_file(src, dst):
            raise _Refused(f"{dst} already exists and differs from {src}")


def _copy_tree(source: Path, dest: Path, *, strict: bool, resync: bool) -> None:
    """Copy `source` into `dest`. With `resync`, `dest` is this module's own
    earlier copy: a differing file is replaced, and in a strict tree anything
    the source no longer has is removed."""
    if os.path.lexists(dest):
        if not stat.S_ISDIR(os.lstat(dest).st_mode):
            if not resync:
                raise _Refused(f"{dest} exists and is not a directory")
            os.unlink(dest)
            os.mkdir(dest, 0o700)
    else:
        os.mkdir(dest, 0o700)
    with os.scandir(source) as listing:
        entries = sorted(listing, key=lambda e: e.name)
    names = {entry.name for entry in entries}
    for name in sorted(os.listdir(dest)):
        stale = name.endswith(PARTIAL_SUFFIX) or (resync and strict and name not in names)
        if stale:
            _remove(dest / name)
    for entry in entries:
        src = Path(entry.path)
        dst = dest / entry.name
        mode = os.lstat(src).st_mode
        if stat.S_ISDIR(mode):
            _copy_tree(src, dst, strict=strict, resync=resync)
        elif stat.S_ISREG(mode):
            _copy_file(src, dst, resync=resync)
        else:
            raise _Refused(f"{src} is neither a file nor a directory")
    shutil.copystat(source, dest, follow_symlinks=False)
    _fsync_dir(dest)


def _copy_file(src: Path, dst: Path, *, resync: bool) -> None:
    if os.path.lexists(dst):
        if _same_file(src, dst):
            return
        if not resync:
            raise _Refused(f"{dst} already exists and differs from {src}")
    partial = dst.with_name(dst.name + PARTIAL_SUFFIX)
    if os.path.lexists(partial):
        os.unlink(partial)
    shutil.copy2(src, partial, follow_symlinks=False)
    fd = os.open(partial, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.path.lexists(dst) and stat.S_ISDIR(os.lstat(dst).st_mode):
        shutil.rmtree(dst)
    os.replace(partial, dst)


def _remove(path: Path) -> None:
    if stat.S_ISDIR(os.lstat(path).st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _same_file(left: Path, right: Path) -> bool:
    left_info, right_info = os.lstat(left), os.lstat(right)
    return (
        stat.S_ISREG(left_info.st_mode)
        and stat.S_ISREG(right_info.st_mode)
        and stat.S_IMODE(left_info.st_mode) == stat.S_IMODE(right_info.st_mode)
        and filecmp.cmp(left, right, shallow=False)
    )


def _verify_same(source: Path, dest: Path, strict: bool) -> None:
    """Every name in `source` is in `dest` with the same type, mode and bytes,
    and in a strict tree `dest` holds nothing else; otherwise raise."""
    if stat.S_IMODE(os.lstat(source).st_mode) != stat.S_IMODE(os.lstat(dest).st_mode):
        raise _Refused(f"{dest} does not have the mode of {source}")
    source_names = set(os.listdir(source))
    dest_names = set(os.listdir(dest))
    missing = sorted(source_names - dest_names)
    extra = sorted(dest_names - source_names) if strict else []
    if missing or extra:
        raise _Refused(
            f"{dest} does not match {source} "
            f"(only in the new copy: {extra}; missing from it: {missing})"
        )
    for name in sorted(source_names):
        src, dst = source / name, dest / name
        if stat.S_ISDIR(os.lstat(src).st_mode):
            if not stat.S_ISDIR(os.lstat(dst).st_mode):
                raise _Refused(f"{dst} is not a directory")
            _verify_same(src, dst, strict)
        elif not _same_file(src, dst):
            raise _Refused(f"{dst} differs from {src}")


def _write_new_file(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_old_socket(config: "Config") -> None:
    """The old socket is an inode, not data; nothing listens on it any more."""
    old = Path(config.db_path).parent / baileys_bridge.SOCKET_NAME
    try:
        if stat.S_ISSOCK(os.lstat(old).st_mode):
            os.unlink(old)
    except OSError:
        pass


def _warn_left(source: Path, root: Path, why: str) -> None:
    logger.warning(
        "whatsapp.state_move.old_copy_left path=%s (%s): the copy under %s is "
        "the one in use; remove this one by hand",
        source, why, root,
    )


def _note_leftovers(config: "Config") -> None:
    for source, _name, _strict in _old_locations(config):
        _warn_left(source, state_dir(config), "left after an earlier move")


def _log_refusal(root: Path, reason: str) -> None:
    logger.error(
        "whatsapp.state_move_failed to=%s reason=%s: the WhatsApp session and "
        "media were not moved there. The old files are left in place, the "
        "Baileys bridge is not started and the sidecar will not start until "
        "this is fixed and the daemon restarted",
        root, reason,
    )
