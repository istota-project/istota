"""Restore cold DB snapshots produced by ``db_backup`` back to local disk.

Counterpart to ``db_backup``: pick a dated snapshot (newest good copy by
default, or an explicit ``--date``), decrypt and decompress it
(``<rel>.gz.age``, with the master key), decompress it (``<rel>.gz``) or copy
it (a plain ``<rel>`` from before #988) into a new file beside the live local
path,
count its rows there, rename it over the live path, and let ``init_db``
re-flip it to WAL on the next service start — exactly what ``db_relocate``
does. A row-count sanity check refuses to restore an empty snapshot over a
live path unless ``--force`` is given, so a restore drill can't quietly wipe
data with a bad backup, and a snapshot that does not decompress leaves the
live path as it was. A framework restore records the restored database's
creation id beside it (stamping one into a snapshot from before the id), so
the backup takes the change from the last good snapshot as the restore's
rather than as a recreated database (ISSUE-1144). Without ``--date`` a snapshot that will not decrypt or
decompress (a rotated master key, a truncated upload) is skipped and named, and
the next older one is tried; with ``--date`` it is an error.

Restore the whole set after a disaster::

    python -m istota.maintenance.db_restore --all        # newest good snapshot of every DB

It restores the framework DB first and takes the users from it, and exits 1
unless that one was restored.

Or a single DB / point in time::

    python -m istota.maintenance.db_restore --user alice --module location --date 2026-07-11
    python -m istota.maintenance.db_restore --framework

Run with the services stopped (the live files are being replaced), the web
unit included: a process left running keeps the replaced file open and goes on
reading and writing it, not the restored one. The restore needs free space for
a second copy of each database beside the live one while it runs; a restore
killed partway leaves that copy as a ``.snapshot-*`` file there.
"""

from __future__ import annotations

import fcntl
import logging
import os
import sqlite3
import sys
from pathlib import Path

from .db_backup import (
    FRAMEWORK_REL,
    MODULES,
    SEALED_SUFFIX,
    SnapshotUnreadable,
    _dated_dirs,
    _data_row_count,
    _staging_parent,
    backup_destination,
    backup_passphrase,
    copy_rejection,
    plain_copy,
    record_accepted_creation_id,
    snapshot_file,
)

logger = logging.getLogger(__name__)

# Same flock the scheduler daemon holds (scheduler.run_daemon). Restoring over a
# live WAL DB corrupts it, so we refuse when the daemon is running.
_DAEMON_LOCK_PATH = Path("/tmp/istota-scheduler-daemon.lock")


def _daemon_running(lock_path: Path = _DAEMON_LOCK_PATH) -> bool:
    """True if the scheduler daemon holds its singleton flock. We test by trying
    to take the lock non-blocking; success means no daemon (we release it again)."""
    if not lock_path.exists():
        return False
    try:
        f = open(lock_path, "a")  # append: don't truncate the daemon's lock file
    except OSError:
        return False
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
    except BlockingIOError:
        return True
    finally:
        f.close()


def _clear_wal_sidecars(dest: Path) -> None:
    """Remove any stale ``-wal`` / ``-shm`` sidecars next to a restored DB. A
    leftover WAL from the old live DB would be replayed onto the just-restored
    file on next open and corrupt it; init_db re-creates a fresh WAL anyway."""
    for suffix in ("-wal", "-shm"):
        sidecar = dest.with_name(dest.name + suffix)
        try:
            sidecar.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001
            logger.warning("db_restore_sidecar_unlink_failed path=%s err=%s", sidecar, exc)


def _stamp_creation_id(path: Path) -> str | None:
    """The restored copy's creation id, stamping one into a snapshot from
    before the id so the next ``init_db`` does not give it another one
    (ISSUE-1144). None for a copy SQLite cannot write, which only ``--force``
    lets this far."""
    from istota.db import stamp_creation_id

    try:
        conn = sqlite3.connect(path)
        try:
            creation_id = stamp_creation_id(conn)
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("db_restore_creation_id_failed path=%s err=%s", path, exc)
        return None
    return creation_id


def list_snapshots(config) -> list[dict]:
    """Available dated snapshot dirs, newest first."""
    root = backup_destination(config)
    if root is None:
        return []
    return [{"date": d.name, "dir": str(d)} for d in _dated_dirs(root)]


def _snapshots(
    root: Path, rel: str, date: str | None, *, prefer_sealed: bool = False,
) -> list[tuple[str, Path]]:
    """The snapshots of ``rel`` a restore may take, in the order it tries
    them: the exact ``date`` alone if given, else every dated dir holding a
    non-suspect copy, newest first. Each is ``(date_str, path)``. A day with
    more than one form gives the later write, or with ``prefer_sealed`` the
    sealed one."""
    def of_day(dated: Path) -> Path | None:
        sealed = dated / (rel + SEALED_SUFFIX)
        return sealed if prefer_sealed and sealed.is_file() else snapshot_file(dated, rel)

    if date is not None:
        candidate = of_day(root / date)
        return [(date, candidate)] if candidate is not None else []
    found = []
    for d in _dated_dirs(root):  # newest first
        candidate = of_day(d)
        if candidate is not None:
            found.append((d.name, candidate))
    return found


def _newest_snapshot(root: Path, rel: str, date: str | None) -> tuple[str, Path] | None:
    """The first snapshot ``_snapshots`` would try, or None."""
    found = _snapshots(root, rel, date)
    return found[0] if found else None


def _target(config, *, label: str | None, user: str | None, module: str | None):
    """Map a restore request to (label, rel_path, dest_path)."""
    if label == "framework" or (user is None and module is None):
        return "framework", FRAMEWORK_REL, Path(config.db_path)
    if not (user and module):
        raise ValueError("restore needs either --framework or both --user and --module")
    dest = config.module_db_path(user, module)
    return f"{module}:{user}", f"{user}/{module}.db", Path(dest)


def restore_database(
    config,
    *,
    label: str | None = None,
    user: str | None = None,
    module: str | None = None,
    date: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    key: str | None = None,
    vet: bool = False,
    sealed: Path | None = None,
) -> dict:
    """Restore one DB from its cold snapshot. Returns a status dict:
    restored / would_restore / no_snapshot / rejected / refused_empty / error,
    with ``skipped`` naming each newer snapshot that would not decrypt or
    decompress. ``key`` is the backup passphrase
    (``db_backup.backup_passphrase``), needed for a sealed snapshot. ``vet``
    also passes over one ``db_backup.copy_rejection`` names, given the
    ``sealed`` copy the caller found, marked ``rejected`` in ``skipped``."""
    root = backup_destination(config)
    resolved_label, rel, dest = _target(config, label=label, user=user, module=module)
    result: dict = {"label": resolved_label, "dest": str(dest)}
    if root is None:
        return {**result, "status": "no_destination"}

    candidates = _snapshots(root, rel, date, prefer_sealed=vet)
    if not candidates:
        return {**result, "status": "no_snapshot"}
    snap_date, src = candidates[0]
    result = {**result, "date": snap_date, "src": str(src)}

    # Never overwrite a DB the scheduler has open in WAL — replacing the main
    # file under a live connection corrupts it once the next checkpoint replays
    # -wal. Asked before the snapshot is read, which can be a large download.
    if not dry_run and _daemon_running():
        logger.error(
            "db_restore refused label=%s — scheduler daemon is running; stop it first",
            resolved_label,
        )
        return {**result, "status": "daemon_running"}

    # Beside the live path so the rename is on one filesystem; a dry run
    # writes nothing there, and counts in the backup's own staging instead.
    work_dir = _staging_parent(config) if dry_run else dest.parent
    local = None
    skipped: list[dict] = []
    try:
        work_dir.mkdir(parents=True, exist_ok=True)
        # A key missing is not a reason to fall back: an older snapshot would
        # be restored in place of the one the operator could open with it.
        for snap_date, src in candidates:
            result = {**result, "date": snap_date, "src": str(src)}
            rejection = copy_rejection(snap_date, src, sealed) if vet else None
            if rejection is not None:
                skipped.append({"date": snap_date, "error": f"{src} {rejection}", "rejected": True})
                continue
            try:
                local = plain_copy(src, work_dir, key=key)
                break
            except SnapshotUnreadable as exc:
                if (snap_date, src) == candidates[-1]:
                    raise
                logger.warning("db_restore_skipped label=%s date=%s err=%s", resolved_label, snap_date, exc)
                skipped.append({"date": snap_date, "error": str(exc)})
        if skipped:
            result = {**result, "skipped": skipped}
        if local is None:
            return {**result, "status": "rejected", "error": skipped[-1]["error"]}
        rows = _data_row_count(local)
        result = {**result, "rows": rows}
        if rows <= 0 and not force:
            # An empty (or unreadable) snapshot over a live path is almost
            # certainly a mistake; make the operator opt in.
            return {**result, "status": "refused_empty"}
        if dry_run:
            return {**result, "status": "would_restore"}
        creation_id = _stamp_creation_id(local) if rel == FRAMEWORK_REL else None
        if creation_id is not None:
            # Before the rename: a backup after a restore whose record was
            # never written would quarantine the restored DB, every run.
            record_accepted_creation_id(config, creation_id)
            result = {**result, "creation_id": creation_id}
        os.replace(local, dest)
        local = None
        _clear_wal_sidecars(dest)
    except OSError as exc:  # noqa: BLE001
        logger.error("db_restore_failed label=%s err=%s", resolved_label, exc)
        if skipped:
            result = {**result, "skipped": skipped}
        return {**result, "status": "error", "error": str(exc)}
    finally:
        if local is not None:
            local.unlink(missing_ok=True)
    rows = result["rows"]
    logger.info(
        "db_restore restored label=%s date=%s rows=%d dest=%s",
        resolved_label, snap_date, rows, dest,
    )
    return {**result, "status": "restored"}


def _holds_no_rows(path: Path) -> bool:
    return not path.exists() or _data_row_count(path) == 0


def _restore_module(config, user_id: str, module: str, *, date, dry_run, force, key) -> dict:
    """One module of a whole-set restore. An empty snapshot is a module the
    user never used, and over nothing it loses nothing, so it is put back
    rather than counted as a refusal."""
    result = restore_database(
        config, user=user_id, module=module, date=date, dry_run=dry_run, force=force, key=key)
    if (
        result["status"] == "refused_empty"
        and result["rows"] == 0
        and _holds_no_rows(Path(result["dest"]))
    ):
        again = restore_database(
            config, user=user_id, module=module, date=result["date"],
            dry_run=dry_run, force=True, key=key)
        if "skipped" in result:
            again["skipped"] = result["skipped"]
        return again
    return result


def restore_all(
    config, *, load, date: str | None = None, dry_run: bool = False, force: bool = False,
    key: str | None = None,
) -> list[dict]:
    """Restore the framework DB, then every user's module DBs, from their
    newest good snapshot (or the given ``date``).

    ``load`` returns the config again once the framework DB is back: the users
    are its ``user_profiles`` rows, which a new machine has nowhere else
    (#1355). A dry run restores nothing to read them from, so it covers the
    users ``config`` already names. A label with no snapshot is reported
    ``no_snapshot``."""
    framework = restore_database(
        config, label="framework", date=date, dry_run=dry_run, force=force, key=key)
    if framework["status"] == "restored":
        config = load()
    results = [framework]
    problem = users_unread(config) if framework["status"] == "restored" else None
    if problem:
        results.append({"label": "users", "status": "error", "error": problem})
    for user_id in config.users:
        for module in MODULES:
            results.append(_restore_module(
                config, user_id, module, date=date, dry_run=dry_run, force=force, key=key))
    return results


def users_unread(config) -> str | None:
    """Why the restored framework database's users are not in ``config``, or
    None. The loader only logs a ``user_profiles`` table it cannot read (one
    from a much older release), and a restore that went on would leave every
    module database behind and still read as complete."""
    if config._user_registry_complete:
        return None
    return ("the users in the restored framework database could not be read, so their module "
            "databases were not restored; restore each with db_restore --user and --module")


def _cli_key() -> str | None:
    """The backup passphrase from this process's master key. A key the store
    refuses reads as none, so plain snapshots still restore and a sealed one
    says it needs the key."""
    from istota.credentials.store import SecretKeyTooWeakError

    try:
        return backup_passphrase()
    except SecretKeyTooWeakError as exc:
        print(f"warning: {exc}; encrypted snapshots cannot be read", file=sys.stderr)
        return None


def main() -> int:
    import argparse

    from istota.config import load_config

    parser = argparse.ArgumentParser(prog="istota.maintenance.db_restore")
    parser.add_argument("--list", action="store_true", help="List available snapshot dates and exit.")
    parser.add_argument("--all", action="store_true", help="Restore framework + every user's module DBs.")
    parser.add_argument("--framework", action="store_true", help="Restore the framework DB.")
    parser.add_argument("--user", help="User id (with --module).")
    parser.add_argument("--module", help="Module name (with --user).")
    parser.add_argument("--date", help="Restore this dated snapshot (default: newest good).")
    parser.add_argument("--dry-run", action="store_true", help="Report what would be restored without copying.")
    parser.add_argument("--force", action="store_true", help="Restore even an empty/unreadable snapshot.")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config = load_config()

    if args.list:
        snaps = list_snapshots(config)
        if not snaps:
            print("no snapshots found", file=sys.stderr)
            return 1
        for s in snaps:
            print(s["date"])
        return 0

    key = _cli_key()
    if args.all:
        results = restore_all(
            config, load=load_config, date=args.date, dry_run=args.dry_run, force=args.force, key=key,
        )
    else:
        results = [
            restore_database(
                config,
                label="framework" if args.framework else None,
                user=args.user,
                module=args.module,
                date=args.date,
                dry_run=args.dry_run,
                force=args.force,
                key=key,
            )
        ]

    failed = 0
    for r in results:
        for skip in r.get("skipped", ()):
            print(f"{r['label']}: skipped {skip['date']}: {skip['error']}", file=sys.stderr)
        status = r["status"]
        line = f"{r['label']}: {status}"
        if "date" in r:
            line += f" (date={r['date']}, rows={r.get('rows')})"
        if r.get("error"):
            line += f": {r['error']}"
        if status in ("error", "refused_empty", "no_destination", "daemon_running"):
            failed += 1
            print(line, file=sys.stderr)
        elif status == "no_snapshot" and (not args.all or r["label"] == "framework"):
            failed += 1
            print(line, file=sys.stderr)
        else:
            print(line)
    if args.all and args.dry_run:
        print("modules are listed for the users known now; a restore covers the users in the framework snapshot")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
