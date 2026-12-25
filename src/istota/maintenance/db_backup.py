"""Snapshot local SQLite DBs to a backup directory.

The framework ``istota.db`` and every per-user module DB (the set is
``modules.MODULE_NAMES``, never a copy of it) live on local disk
(``Config.module_db_path``) so they can run WAL without SIGBUSing on a FUSE
mount. On a timer this snapshots each live DB into ``db_backup_dir``, by
default ``{workspace}/Backups/db/snapshots``. Under the Nextcloud mount that
is off the host. On a local workspace it is the same volume as the databases,
which still protects against a corrupted DB file but not against losing the
volume; ``doctor``'s ``backups.off_volume`` says so, and
``_destination_is_durable`` deliberately does not refuse it.

The snapshot uses SQLite's online backup API (``Connection.backup``), which
produces a consistent copy of a *live* WAL DB without stopping writers and
without copying the ``-wal`` / ``-shm`` sidecars. The copy is a plain
rollback-journal DB file — safe to sit on a FUSE mount because nothing ever
opens it in WAL there; it's cold storage. A ``wal_checkpoint(TRUNCATE)`` runs
first to keep the source WAL small.

**Each snapshot is taken on local disk and uploaded once** (ISSUE-935). The
backup API writes into a staging directory beside the framework DB, one
database at a time, the collapse guard counts rows there, and only then is the
file copied to the destination under a temporary name and renamed into place,
so no SQLite write happens on the mount and a partial upload never carries a
snapshot's name. The guard's prior count comes from ``manifest.json`` in the
newest older dated dir that records the DB, written at the end of each run.
Reading the prior snapshot itself, as the guard did before, downloads it
several times over from an rclone mount; that read is now only the fallback
for a DB no manifest records whose fresh snapshot is empty, and it copies the
file to staging in one sequential read before counting (ISSUE-937).

**The uploaded file is gzip-compressed** (#988): ``<rel>.gz``, compressed in
staging after the guard has counted the plain copy, so the manifest and the
guard count real rows. gzip rather than zstd because the standard library has
it and the image's Python is 3.12. A quarantined copy is ``<rel>.gz.suspect``.
Snapshots from before the change are plain ``<rel>`` files, and every reader
here and in ``db_restore`` and the importers takes both through
``snapshot_file`` and ``plain_copy``; where one dated dir holds both forms (a
rollback the same day), the later write wins. The manifest stays keyed by
``rel``.

**With a master key the upload is encrypted** (spec:
encryption-audit-and-pq-hardening): ``<rel>.gz.age``, the gzip stream sealed
with age's scrypt passphrase recipient, the passphrase derived from the master
key (``backup_passphrase``). Symmetric, so nothing a quantum computer breaks,
and standard age, so the stock ``age -d`` opens one with the derived
passphrase. Every seal and open runs in a disposable child (``age_worker``):
pyrage holds the GIL for the whole scrypt derivation, which age sizes at
1 GiB and up to two seconds, and in the scheduler's process that stalled
every thread beside the backup. This process streams the file through the
child's pipes and holds none of it. The child holds it twice over, input and
output, since pyrage takes bytes, beside the scrypt buffer: production's
largest compressed snapshot was about 243 MiB when this was chosen, so a child
peaks near 1.5 GiB, and anything far past that needs a streaming design
rather than a bigger box.
There is no switch: without a key the snapshot stays ``<rel>.gz``, and with a
key that cannot seal (too short, pyrage missing, a failed seal) that database
fails, never a plaintext fallback. Every reader takes all three forms through
``snapshot_file``; a sealed one needs ``key=``, and reading one without it
raises ``SnapshotKeyMissing``. The config copies beside the snapshots
(``copy_config_files``) are sealed the same way, as ``config.toml.age`` and
``admins.age``, through the same two helpers (``_encrypt``, ``_decrypt``).

Each run writes to its own dated directory (``<root>/<YYYY-MM-DD>/…``) so the
history isn't a single overwritten slot: a corrupted or emptied live DB can't
destroy the last good copy on the next run. Retention keeps the N newest dated
dirs, but never prunes a dir that still holds the newest *good* copy of a DB.

A collapse guard reuses ``db_relocate._data_row_count``: if a fresh snapshot of
a DB that previously held data comes back empty (or unreadable), the fresh file
is quarantined as ``*.suspect`` and flagged ``status="suspect"`` rather than
treated as latest-good — the same empty-shadow signal that protects relocation
(ISSUE-156/159). The check is deliberately exact-zero (prior had data, now has
none): the framework ``tasks`` table legitimately shrinks under retention
cleanup, so a fractional-drop guard would false-positive there.

A framework DB recreated over a lost one is not empty by the time it is backed
up: the entrypoint and the scheduler's startup write profile rows first. So the
framework DB also carries a creation id, stamped once by ``init_db``
(``db.CREATION_ID_DDL``), recorded per snapshot in the manifest, and a snapshot
whose id differs from the last good one's is quarantined too (ISSUE-1144). A
restore records the id it put in place (``record_accepted_creation_id``), and
``--accept-new-framework`` records the live one, so the next run takes that
change as good; the record is spent once a good snapshot carries it.

Restore decompresses back beside the local path and renames it in (see
``db_restore``); then ``init_db`` re-flips it to WAL on next start.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
import zlib
from collections.abc import Iterator
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from pathlib import Path

from istota.lib.atomic_write import atomic_writer, write_bytes_atomic, write_text_atomic
from istota.lib.sqlite_util import connect_read_only
from istota.lib.workspace_marker import mount_problem
from istota.maintenance import age_worker
from istota.modules import MODULE_NAMES
from istota.sandbox.user_scope import is_within

logger = logging.getLogger(__name__)

# Straight from the module registry rather than a second copy of the list. The
# Ansible backup script kept its own hand-maintained bash array of the same
# names and had already silently lost ``briefings`` (ISSUE-262); this tuple was
# correct only by coincidence. Sorted because MODULE_NAMES is a frozenset and
# the snapshot order should be stable across runs.
MODULES = tuple(sorted(MODULE_NAMES))

# How far back to look for evidence that a now-missing DB used to be covered.
# Bounded on purpose: ``_prune_old_snapshots`` protects the dir holding the
# newest good copy of a DB from ever being pruned, so an unbounded lookback
# would keep finding that copy and alert once per interval forever for a module
# a user legitimately stopped using. The point is to notice coverage shrinking,
# which is a thing you notice within days or not at all.
_VANISHED_LOOKBACK_DAYS = 7

# A dated snapshot directory, e.g. ``2026-07-12``.
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Cold snapshots aggregate every user's raw DB in one place on a mount with
# allow_other; lock the tree down so local OS users / group can't read it.
_DIR_MODE = 0o700
_FILE_MODE = 0o600

# The last-run timestamp is persisted next to the framework DB (local disk) so
# the daily-backup clock survives scheduler restarts. Without this the in-memory
# clock reset to "now" on every boot, and a host that deploys more than once a
# day (auto-update cron) would defer the backup forever.
_LAST_RUN_FILENAME = ".db_backup_last_run"
# The framework creation id a restore put in place (ISSUE-1144).
_ACCEPTED_ID_FILENAME = ".db_backup_accepted_id"
FRAMEWORK_REL = "framework/istota.db"

#: Row counts of a dated dir's good snapshots, keyed by relpath.
MANIFEST_NAME = "manifest.json"
# Format 1 counted the rows init_db writes itself (ISSUE-1144), so a DB nobody
# used reads 0 now against 3 or 30 then; its counts are ignored, not compared.
_MANIFEST_FORMAT = 2
#: Local staging for snapshots before upload, beside the framework DB.
_STAGING_DIRNAME = ".backup-staging"
# A run directory older than this was left by a process that died mid-run.
_STALE_STAGING_SECONDS = 24 * 3600
# An upload's staging name in a dated dir: ``atomic_writer`` puts a dot and the
# target's name before ``mkstemp``'s eight characters.
_UPLOAD_STAGING_RE = re.compile(
    r"^\.(?:[^/]+\.db(?:\.gz(?:\.age)?)?(?:\.suspect)?|" + re.escape(MANIFEST_NAME) + r")\.[a-z0-9_]{8}$"
)
# A writer renames straight after its last write, so a staging file untouched
# this long has none.
_STALE_UPLOAD_SECONDS = 3600

#: What an uploaded snapshot carries after its relpath (#988).
COMPRESSED_SUFFIX = ".gz"
#: After ``COMPRESSED_SUFFIX`` when the run had a master key.
ENCRYPTED_SUFFIX = ".age"
SEALED_SUFFIX = COMPRESSED_SUFFIX + ENCRYPTED_SUFFIX
SUSPECT_SUFFIX = ".suspect"
#: The forms of one snapshot, the newest format first, so it wins a tie.
_SNAPSHOT_SUFFIXES = (SEALED_SUFFIX, COMPRESSED_SUFFIX, "")
# gzip -6 took 14 s on a 708 MB framework file; -9 buys little for much more.
_GZIP_LEVEL = 6
_CHUNK = 1024 * 1024
_PLAIN_COPY_PREFIX = ".snapshot-"
#: HKDF's ``info`` for the backup passphrase. Changing it makes every sealed
#: snapshot unreadable; the recovery recipe in the docs states it.
_PASSPHRASE_INFO = b"istota-db-backup-v1"


class SnapshotUnreadable(OSError):
    """A snapshot or config copy that will not decompress or decrypt: damaged,
    truncated, or sealed under another master key. Never carries a key or a
    passphrase."""


class SnapshotKeyMissing(OSError):
    """A sealed snapshot or config copy read with no key to open it."""


def backup_passphrase(master_key: str | None = None) -> str | None:
    """The passphrase a snapshot is sealed with, or None with no master key.

    ``HKDF-SHA256(ikm=key, salt=None, info=b"istota-db-backup-v1", length=32)``
    as 64 hex characters, from ``credentials.store._validated_key``: of
    ``master_key`` when given (a restore's, from stdin), else of
    ``$ISTOTA_SECRET_KEY``. A key under the store's floor raises
    ``SecretKeyTooWeakError`` rather than reading as absent, since snapshots
    sealed under it would be no better than plaintext and plaintext is not
    what an operator who set a key asked for.
    """
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    from istota.credentials.store import SecretKeyMissingError, _validated_key

    try:
        secret = _validated_key(master_key)
    except SecretKeyMissingError:
        return None
    derived = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_PASSPHRASE_INFO)
    return derived.derive(secret.encode("utf-8")).hex()


def _forms(dated_dir: Path, rel: str) -> list[Path]:
    plain = dated_dir / rel
    return [plain.with_name(plain.name + suffix) for suffix in _SNAPSHOT_SUFFIXES]


def _later_write(candidates: list[Path]) -> Path | None:
    found = [p for p in candidates if p.is_file()]
    if len(found) < 2:
        return found[0] if found else None
    return max(found, key=lambda p: p.stat().st_mtime)


def snapshot_file(dated_dir: Path, rel: str) -> Path | None:
    """The good snapshot of ``rel`` in ``dated_dir``, or None: ``<rel>.gz.age``,
    ``<rel>.gz``, or a plain ``<rel>`` from before #988. With more than one
    there (releases or keys changed the same day) the later write is the
    snapshot."""
    return _later_write(_forms(dated_dir, rel))


def config_copy_file(dated_dir: Path, name: str) -> Path | None:
    """The copy of ``name`` (``config.toml``, ``admins``) in a dated config
    dir, or None: ``<name>.age`` from a run with a master key, or the plain
    ``<name>``. With both there the later write is the copy."""
    return _later_write([dated_dir / (name + ENCRYPTED_SUFFIX), dated_dir / name])


def latest_copy_date() -> str:
    """The last date a copy can carry: tomorrow in UTC, for one dated in a time
    zone ahead of this clock."""
    return (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()


def sealed_copy(*roots: Path | None) -> Path | None:
    """A sealed config copy or snapshot in the dated dirs of ``roots``, if there
    is one: it says that this install writes its backups sealed."""
    for root in roots:
        for dated in _dated_dirs(root) if root is not None else ():
            for pattern in ("*" + ENCRYPTED_SUFFIX, "*/*" + ENCRYPTED_SUFFIX):
                for found in dated.glob(pattern):
                    if found.is_file():
                        return found
    return None


def copy_rejection(date_str: str, copy: Path, sealed: Path | None) -> str | None:
    """Why ``copy``, of the dated dir ``date_str``, is not one to restore
    unasked, or None. The dirs are in a shared folder, so a name proves
    nothing: a date to come would always be the newest, and a plain file is not
    this install's own writing where it has ``sealed`` another copy, of
    whichever file."""
    if date_str > latest_copy_date():
        return "is dated in the future"
    if sealed is not None and not copy.name.endswith(ENCRYPTED_SUFFIX):
        return f"is not encrypted, and other backups are ({sealed})"
    return None


def _compress(plain: Path, packed: Path) -> None:
    with open(plain, "rb") as source, open(packed, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", compresslevel=_GZIP_LEVEL, fileobj=raw, mtime=0) as target:
            shutil.copyfileobj(source, target, _CHUNK)


def _encrypt(data: bytes, passphrase: str, what: str = "the snapshot") -> bytes:
    """``data`` sealed to ``passphrase`` as standard age, in the age worker.
    Each call derives an scrypt key at age's calibrated work factor. A failure
    is a RuntimeError naming ``what``, never the passphrase."""
    try:
        return age_worker.run_bytes(age_worker.SEAL, passphrase, data)
    except (age_worker.AgeWorkerError, OSError) as exc:
        raise RuntimeError(f"encrypting {what} failed: {exc}") from exc


def _require_key(source: Path, key: str | None) -> None:
    if key is None:
        raise SnapshotKeyMissing(
            f"{source} is encrypted; reading it needs the master key "
            "(ISTOTA_SECRET_KEY, or the key a restore is given)"
        )


def _unreadable(source: Path, exc: age_worker.AgeWorkerError) -> SnapshotUnreadable:
    if isinstance(exc, age_worker.AgeRefused):
        return SnapshotUnreadable(
            f"{source} does not decrypt: it was sealed under another master key, "
            "or the file is damaged"
        )
    return SnapshotUnreadable(f"{source} could not be decrypted: {exc}")


def _decrypt(data: bytes, source: Path, key: str | None) -> bytes:
    """``data``, read from the sealed ``source``, decrypted with ``key`` (the
    backup passphrase) in the age worker."""
    _require_key(source, key)
    try:
        return age_worker.run_bytes(age_worker.OPEN, key, data)
    except age_worker.AgeWorkerError as exc:
        raise _unreadable(source, exc) from exc


def unsealed(source: Path, data: bytes, key: str | None) -> bytes:
    """``data`` as read from ``source``: decrypted when ``source`` is a sealed
    form (``.age``), else as it is. The config copies' read path."""
    if not source.name.endswith(ENCRYPTED_SUFFIX):
        return data
    return _decrypt(data, source, key)


def _seal(packed: Path, sealed: Path, passphrase: str) -> None:
    """``packed`` encrypted to a new ``sealed`` (0600), streamed through the
    age worker. A failure is a RuntimeError and leaves no ``sealed``."""
    fd = os.open(sealed, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as target, open(packed, "rb") as source:
            age_worker.run(
                age_worker.SEAL, passphrase, source,
                lambda out: shutil.copyfileobj(out, target, _CHUNK))
    except age_worker.AgeWorkerError as exc:
        sealed.unlink(missing_ok=True)
        raise RuntimeError(f"encrypting the snapshot failed: {exc}") from exc
    except BaseException:
        sealed.unlink(missing_ok=True)
        raise


def _open_sealed(snapshot: Path, key: str | None, target) -> None:
    """A sealed snapshot decrypted in the age worker and decompressed into
    ``target`` as it streams back."""
    _require_key(snapshot, key)

    def _decompress(out) -> None:
        with gzip.GzipFile(fileobj=out, mode="rb") as source:
            shutil.copyfileobj(source, target, _CHUNK)

    try:
        with open(snapshot, "rb") as sealed:
            age_worker.run(age_worker.OPEN, key, sealed, _decompress)
    except age_worker.AgeWorkerError as exc:
        raise _unreadable(snapshot, exc) from exc


def plain_copy(snapshot: Path, directory: Path, *, suffix: str = ".db", key: str | None = None) -> Path:
    """A plain copy of ``snapshot`` in any form, in a new file in ``directory``.

    One sequential read of the snapshot (ISSUE-937's reason). ``key`` is the
    backup passphrase (``backup_passphrase``), needed only for a sealed one.
    The caller removes the file. A failed read raises ``OSError`` with nothing
    left behind: ``SnapshotUnreadable`` for a truncated or corrupt gzip or age
    stream and for the wrong key, ``SnapshotKeyMissing`` for a sealed snapshot
    and no key.
    """
    fd, name = tempfile.mkstemp(dir=directory, prefix=_PLAIN_COPY_PREFIX, suffix=suffix)
    local = Path(name)
    try:
        with os.fdopen(fd, "wb") as target:
            if snapshot.name.endswith(SEALED_SUFFIX):
                _open_sealed(snapshot, key, target)
            elif snapshot.name.endswith(COMPRESSED_SUFFIX):
                with gzip.open(snapshot, "rb") as source:
                    shutil.copyfileobj(source, target, _CHUNK)
            else:
                with open(snapshot, "rb") as source:
                    shutil.copyfileobj(source, target, _CHUNK)
    except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
        local.unlink(missing_ok=True)
        raise SnapshotUnreadable(f"{snapshot} does not decompress: {exc}") from exc
    except BaseException:
        local.unlink(missing_ok=True)
        raise
    return local


@contextlib.contextmanager
def plain_snapshot(snapshot: Path, directory: Path, *, key: str | None = None):
    """``snapshot`` as a plain file SQLite can open: itself when it is plain,
    else a decompressed (and decrypted) copy in ``directory`` removed on exit."""
    if not snapshot.name.endswith((COMPRESSED_SUFFIX, ENCRYPTED_SUFFIX)):
        yield snapshot
        return
    local = plain_copy(snapshot, directory, key=key)
    try:
        yield local
    finally:
        local.unlink(missing_ok=True)


def _data_row_count(path: Path) -> int:
    """User-data row count of a cold snapshot (delegates to db_relocate's helper
    so backup and relocation share one definition of 'empty shadow')."""
    from .db_relocate import _data_row_count as _count

    return _count(path)


def _last_run_path(config) -> Path | None:
    db_path = getattr(config, "db_path", None)
    if not db_path:
        return None
    return Path(db_path).parent / _LAST_RUN_FILENAME


def last_backup_time(config) -> float:
    """Epoch seconds of the last successful backup attempt, or 0.0 if never /
    unreadable. The scheduler seeds its in-memory clock from this at boot, so an
    overdue backup fires promptly and a recent one is not repeated."""
    path = _last_run_path(config)
    if path is None or not path.exists():
        return 0.0
    try:
        return float(path.read_text().strip())
    except (OSError, ValueError):
        return 0.0


def _write_last_run(config, ts: float) -> None:
    path = _last_run_path(config)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(ts))
    except OSError as exc:  # best-effort — a write failure just risks an extra backup
        logger.warning("db_backup_last_run_write_failed path=%s err=%s", path, exc)


def _creation_id(path: Path) -> str | None:
    """The creation id `init_db` stamped in a framework DB file, or None."""
    from istota.db import read_creation_id

    try:
        conn = connect_read_only(path)
    except sqlite3.Error:
        return None
    try:
        return read_creation_id(conn)
    finally:
        conn.close()


def accepted_creation_id_path(config) -> Path:
    """Where a restore, or an operator accepting a new database, records the
    framework creation id the next backup is to take as good. Beside the
    framework DB, so it is lost with the DB's volume and accepts nothing then."""
    return Path(config.db_path).parent / _ACCEPTED_ID_FILENAME


def _accepted_creation_id(config) -> str | None:
    try:
        return accepted_creation_id_path(config).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def record_accepted_creation_id(config, creation_id: str) -> None:
    """Record ``creation_id`` as the framework DB the next backup takes as good
    even though the last good snapshot holds another. Raises on a failed write:
    a restore that cannot record its change would leave every backup after it
    quarantined."""
    write_text_atomic(accepted_creation_id_path(config), creation_id + "\n", mode=_FILE_MODE)


def accept_framework_database(config) -> str | None:
    """Accept the live framework DB as the one to back up from now on, when a
    backup has quarantined it as a different database from the last good
    snapshot and it is the one the operator means to keep. Returns its id, or
    None when there is no stamped DB to accept."""
    db_path = Path(config.db_path)
    if not db_path.is_file():
        return None
    creation_id = _creation_id(db_path)
    if creation_id is None:
        return None
    record_accepted_creation_id(config, creation_id)
    return creation_id


def _spend_accepted_creation_id(config, creation_id: str) -> None:
    """Remove the record once a good snapshot carries the id it accepted; the
    last good snapshot then says it, and a later DB with another id is caught."""
    if _accepted_creation_id(config) != creation_id:
        return
    try:
        accepted_creation_id_path(config).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("db_backup_accepted_id_unlink_failed err=%s", exc)


def backup_destination(config) -> Path | None:
    """Resolve the backup root, or None if backups can't be placed durably."""
    explicit = (getattr(config.scheduler, "db_backup_dir", "") or "").strip()
    if explicit:
        return Path(explicit)
    mount = getattr(config, "workspace_path", None)
    if mount:
        return Path(mount) / "Backups" / "db" / "snapshots"
    return None


def _resolve_or_none(path) -> Path | None:
    """``Path(path).resolve()``, or None when it cannot be resolved.

    ``Path.resolve`` raises ``ValueError`` on an embedded NUL and, before 3.13,
    ``RuntimeError`` on a symlink cycle; a dead or hung filesystem underneath
    gives ``OSError``. Every caller here treats None as "can't tell" and errs
    toward keeping the mount check, so the failure is a skipped run rather than
    a snapshot written to local disk.
    """
    try:
        return Path(path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("db_backup_path_unresolvable path=%s err=%s", path, exc)
        return None


def _destination_is_under_mount(dest: Path, mount: Path) -> bool:
    """Whether ``dest`` lands at or inside ``mount``, both sides already resolved.

    The comparison is :func:`~istota.sandbox.user_scope.is_within`, which is lexical —
    the discipline that module's docstring asks each caller to choose for its
    own boundary. ``mount`` arrives resolved from
    :func:`_destination_problem`, which resolves it once and then uses that
    one value for this test *and* for ``os.path.ismount``. Resolving here
    instead would split them, and the two answers disagree in a way that is not
    obvious: ``posixpath.ismount`` short-circuits to False for a symlink ("a
    symlink can never be a mount point"), so a symlinked ``workspace_mount_path``
    would be judged to contain the destination and to be permanently down, and
    every backup under a healthy mount would be skipped forever.

    **Unresolvable means inside.** A destination that cannot be proved outside
    the mount gets ismount-tested anyway: the worst case is a skipped run,
    against a silent write onto local disk under a stale mountpoint.
    """
    resolved_dest = _resolve_or_none(dest)
    if resolved_dest is None:
        return True
    return is_within(resolved_dest, mount)


def _destination_is_durable(config) -> bool:
    """True when the backup destination is a real off-host target.

    Durability is decided by where the destination *points*, not by which config
    branch produced it (ISSUE-480). If the rclone FUSE mount is down, the
    mountpoint reverts to an ordinary local directory, and a naive ``mkdir``
    would write the "backup" to local disk under the stale mountpoint — silently
    defeating off-host durability with no error, the copies vanishing when the
    mount returns. That exposure belongs to any destination under the mount, so
    ``os.path.ismount`` gates the mount-derived default and an explicit
    ``db_backup_dir`` under the mount alike.

    A destination outside the mount is trusted as the operator's claim: an
    explicit ``/mnt/backup-nas/...`` asserts a durability this module has no way
    to check, and the ismount test would be asking about the wrong filesystem.

    """
    dest = backup_destination(config)
    if dest is None:
        return False
    problem = _destination_problem(config, dest)
    if problem:
        logger.error(
            "db_backup skipped: backup destination %s is under the workspace mount, "
            "and %s — refusing to write backups where they would be lost", dest, problem,
        )
        return False
    return True


def _destination_problem(config, dest: Path) -> str | None:
    """Why the mount ``dest`` is under is not there now, or None."""
    mount = getattr(config, "workspace_mount_path", None)
    if not mount:
        return None
    # Resolved once, then used for both the containment test and the liveness
    # test — see _destination_is_under_mount for why splitting them breaks a
    # symlinked mount path. An unresolvable mount falls back to the raw
    # spelling, which keeps both halves consistent with each other.
    resolved_mount = _resolve_or_none(mount) or Path(mount)
    if not _destination_is_under_mount(dest, resolved_mount):
        return None
    return _mount_problem(config, resolved_mount)


def _mount_problem(config, resolved_mount: Path) -> str | None:
    """Why the workspace mount cannot take a backup now, or None
    (``workspace_marker.mount_problem``, which the persona sync asks too)."""
    return mount_problem(resolved_mount, bool(getattr(config, "storage_is_nextcloud", False)))


#: Where the config copies go, beside ``Backups/db/snapshots``.
_CONFIG_COPY_DIR = Path("Backups") / "config"
#: The one config copy the ISSUE-769 scrub reads.
CONFIG_COPY = "config.toml"
#: The names ``istota-stack`` gives the stack's ``.env`` and ``host.env`` in a
#: dated config copy (``copy_stack_env_out``); a restore puts them back.
STACK_ENV_COPY = "stack.env"
HOST_ENV_COPY = "host.env"


def _config_sources(config) -> list[Path]:
    """``config.toml`` and the admins file, as this process loaded them."""
    sources = []
    config_path = getattr(config, "config_path", None)
    if config_path:
        sources.append(Path(config_path))
    admins = os.environ.get("ISTOTA_ADMINS_FILE")
    if admins:
        sources.append(Path(admins))
    elif config_path:
        sources.append(Path(config_path).parent / "admins")
    return sources


def copy_config_files(config, date_str: str) -> Path | None:
    """Copy ``config.toml`` and ``admins`` to ``Backups/config/<date>/`` in the workspace.

    A restore after the VM is lost needs the config as well as the databases,
    and the snapshots alone cannot rebuild a stack. Only where the workspace is
    a mount (it is then off the machine the stack runs on) and the mount can
    take a write now. ``secrets/`` and the master key are never copied: a
    credential beside the snapshots would put both halves in one place. Kept
    to the snapshots' retention, newest first. Never raises.

    With a master key each copy is sealed as the snapshots are
    (``config.toml.age``, ``admins.age``), and the day's other form of it is
    removed, so the later write wins as it does for a snapshot. A key the
    store refuses, or a failed seal, writes no copy rather than a plain one.
    ``config.toml`` is scrubbed of moved credentials before it is written.
    """
    mount = getattr(config, "workspace_mount_path", None)
    workspace = getattr(config, "workspace_path", None)
    if not mount or not workspace:
        return None
    resolved_mount = _resolve_or_none(mount) or Path(mount)
    root = Path(workspace) / _CONFIG_COPY_DIR
    if not _destination_is_under_mount(root, resolved_mount):
        return None
    problem = _mount_problem(config, resolved_mount)
    if problem:
        logger.error("db_backup config copy skipped: %s", problem)
        return None
    passphrase, key_problem = _run_passphrase()
    if key_problem is not None:
        logger.error("db_backup config copy skipped: not encrypted, so not copied: %s", key_problem)
        return None
    dated = root / date_str
    try:
        _secure_mkdir(root)
        _secure_mkdir(dated)
        for source in _config_sources(config):
            if not source.is_file():
                continue
            _write_config_copy(dated, source.name, source.read_bytes(), passphrase)
    except (OSError, RuntimeError) as exc:
        logger.error("db_backup config copy failed dir=%s err=%s", dated, exc)
        return None
    _scrub_config_copies(root, passphrase, skip=dated)
    keep = getattr(config.scheduler, "db_backup_retention", 7)
    if keep > 0:
        dated_dirs = _dated_dirs(root)
        # istota-stack copies the stack's .env and host.env in only on up,
        # update, setup and apply, so the newest set can be older than every day kept.
        newest_stack_files = next(
            (d for d in dated_dirs if (d / STACK_ENV_COPY).is_file()), None)
        for old in dated_dirs[keep:]:
            if old == newest_stack_files:
                continue
            try:
                shutil.rmtree(old)
            except OSError as exc:
                logger.warning("db_backup_config_prune_failed dir=%s err=%s", old, exc)
    return dated


def _write_config_copy(dated: Path, name: str, data: bytes, passphrase: str | None) -> None:
    """One config copy into ``dated``, sealed when there is a passphrase, then
    the day's other form of it removed."""
    from istota.apply import scrubbed_config

    if name == CONFIG_COPY:
        data = scrubbed_config(data) or data
    plain = dated / name
    sealed = dated / (name + ENCRYPTED_SUFFIX)
    if passphrase is not None:
        target, other = sealed, plain
        data = _encrypt(data, passphrase, f"the {name} copy")
    else:
        target, other = plain, sealed
    write_bytes_atomic(target, data, mode=_FILE_MODE)
    try:
        other.unlink(missing_ok=True)
    except OSError as exc:  # config_copy_file picks the later write anyway
        logger.warning("db_backup_old_form_unlink_failed path=%s err=%s", other, exc)


def _scrub_config_copies(root: Path, passphrase: str | None, *, skip: Path) -> None:
    """Remove a credential moved to its secret file from every earlier day's
    copy of ``config.toml`` (ISSUE-769); ``skip``, today's, was scrubbed before
    it was written. One sealed under another key is left. Never raises.

    A sealed copy is opened, scrubbed and sealed again, two scrypt derivations,
    so only one that could hold a moved credential is opened: one no newer
    than the newest secret file the scrub keys on (``newest_credential_move``).
    A later copy was scrubbed under that value before it was sealed. A copy
    opened and found clean has its mtime moved past the move, so the next run
    leaves it; not where the dated dir also holds the plain form, since the
    later write is the copy a restore takes. The residual: a copy written
    between a secret file's write and the restart that loads it was scrubbed
    without that value, and is newer than the file.
    """
    from istota.apply import newest_credential_move, scrub_moved_credentials, scrubbed_config

    moved_at = newest_credential_move() if passphrase is not None else None
    for dated in _dated_dirs(root):
        if dated == skip:
            continue
        copy = dated / CONFIG_COPY
        if not copy.is_symlink() and copy.is_file():
            try:
                scrub_moved_credentials(copy)
            except OSError as exc:
                logger.warning("db_backup_config_scrub_failed file=%s err=%s", copy, exc)
        sealed = dated / (CONFIG_COPY + ENCRYPTED_SUFFIX)
        if moved_at is None or sealed.is_symlink() or not sealed.is_file():
            continue
        try:
            if sealed.stat().st_mtime > moved_at:
                continue
            scrubbed = scrubbed_config(_decrypt(sealed.read_bytes(), sealed, passphrase))
            if scrubbed is not None:
                write_bytes_atomic(
                    sealed, _encrypt(scrubbed, passphrase, f"the {CONFIG_COPY} copy"), mode=_FILE_MODE)
            elif not math.isinf(moved_at) and not copy.exists():
                os.utime(sealed)
        except (OSError, RuntimeError) as exc:
            logger.warning("db_backup_config_scrub_failed file=%s err=%s", sealed, exc)


def _date_str(today: str | None) -> str:
    if today:
        return today
    return _date.today().isoformat()


def _secure_mkdir(path: Path) -> None:
    """Create a directory (and parents) and lock it to 0700."""
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, _DIR_MODE)
    except OSError:  # some mounts ignore chmod — best-effort
        pass


def _dated_dirs(root: Path) -> list[Path]:
    """Existing ``<root>/<YYYY-MM-DD>`` dirs, newest first."""
    if not root.exists():
        return []
    dirs = [p for p in root.iterdir() if p.is_dir() and _DATE_RE.match(p.name)]
    return sorted(dirs, key=lambda p: p.name, reverse=True)




def _prior_good_dir(root: Path, date_str: str, rel: str) -> Path | None:
    """Newest dated dir strictly older than ``date_str`` holding a non-suspect
    snapshot of ``rel``, which is like ``framework/istota.db`` or
    ``alice/location.db``."""
    for d in _dated_dirs(root):
        if d.name >= date_str:
            continue
        if snapshot_file(d, rel) is not None:
            return d
    return None


def _was_recently_covered(root: Path, date_str: str, rel: str) -> bool:
    """Whether ``rel`` has a good snapshot from the last ``_VANISHED_LOOKBACK_DAYS``.

    Separate from ``_prior_good_dir``, which the collapse guard uses and
    where looking arbitrarily far back is the right behaviour: comparing row
    counts against the last good copy is worth doing however old it is. Here the
    question is different — did coverage just shrink — and that only has a
    useful answer while it is recent.
    """
    try:
        floor = (_date.fromisoformat(date_str) - timedelta(days=_VANISHED_LOOKBACK_DAYS)).isoformat()
    except ValueError:  # a caller-supplied `today` that isn't a date
        return False
    # Today's dir counts: on a same-day rerun (a shortened interval, or a manual
    # `python -m istota.maintenance.db_backup` after a scheduled run) the copy that proves
    # coverage is the one this morning's run wrote. Nothing writes it *this*
    # run — the source is missing, which is why we're here.
    if snapshot_file(root / date_str, rel) is not None:
        return True
    for d in _dated_dirs(root):
        if d.name >= date_str or d.name < floor:
            continue
        if snapshot_file(d, rel) is not None:
            return True
    return False


def _snapshot_one(src: Path, dest: Path, label: str) -> dict:
    result = {"label": label, "src": str(src), "dest": str(dest)}
    if not src.exists():
        return {**result, "status": "skip_missing"}
    _secure_mkdir(dest.parent)
    src_conn = sqlite3.connect(src, timeout=30.0)
    dst_conn = sqlite3.connect(dest)
    try:
        # Shrink the WAL first so the snapshot is cheap; ignore failure (a
        # checkpoint can be blocked by a long reader — the backup still works).
        try:
            src_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass
        src_conn.backup(dst_conn)
        # The backup API copies the source header verbatim, so the cold copy
        # inherits WAL journal_mode. Force it to DELETE: a WAL-headed file would
        # try to create a -shm on the FUSE mount if ever opened in place, which
        # SIGBUSes (the very reason the live DBs moved off the mount). The cold
        # copy is single-file rollback-journal; restore copies it back and
        # init_db re-flips to WAL locally.
        dst_conn.execute("PRAGMA journal_mode=DELETE")
    finally:
        dst_conn.close()
        src_conn.close()
    try:
        os.chmod(dest, _FILE_MODE)
    except OSError:
        pass
    return {**result, "status": "ok"}


def _load_manifest(dated_dir: Path) -> dict | None:
    """A dated dir's manifest of the current format, parsed, or None.

    A manifest of another format is None: its counts were made by another
    definition of a row. An unreadable one is None too, and the caller then
    looks further back, and in the end reads the snapshot.
    """
    path = dated_dir / MANIFEST_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        logger.warning("db_backup_manifest_unreadable path=%s err=%s", path, exc)
        return None
    if not isinstance(data, dict):
        logger.warning("db_backup_manifest_malformed path=%s", path)
        return None
    if data.get("format") != _MANIFEST_FORMAT:
        logger.info("db_backup_manifest_other_format path=%s format=%r", path, data.get("format"))
        return None
    return data


def _manifest_rows(data: dict | None) -> dict[str, int] | None:
    """The row counts a loaded manifest records; an entry that is not an int
    is left out, and a manifest with no counts at all is None."""
    if data is None:
        return None
    rows = data.get("rows")
    if not isinstance(rows, dict):
        logger.warning("db_backup_manifest_malformed rows=%r", type(rows).__name__)
        return None
    return {
        rel: count for rel, count in rows.items()
        if isinstance(rel, str) and isinstance(count, int) and not isinstance(count, bool)
    }


def _manifest_ids(data: dict | None) -> dict[str, str]:
    """The creation ids a loaded manifest records (ISSUE-1144). A manifest from
    before them records none, and a DB it has no id for is not compared."""
    ids = data.get("ids") if data else None
    if not isinstance(ids, dict):
        return {}
    return {rel: value for rel, value in ids.items() if isinstance(rel, str) and isinstance(value, str)}


def _read_manifest(dated_dir: Path) -> dict[str, int] | None:
    """The row counts a dated dir's manifest records, or None when it has none."""
    return _manifest_rows(_load_manifest(dated_dir))


def _write_manifest(dated_dir: Path, rows: dict[str, int], ids: dict[str, str]) -> None:
    body = json.dumps({"format": _MANIFEST_FORMAT, "rows": rows, "ids": ids}, indent=2, sort_keys=True)
    try:
        write_text_atomic(dated_dir / MANIFEST_NAME, body + "\n", mode=_FILE_MODE)
    except OSError as exc:  # the next run falls back to reading the snapshot
        logger.warning("db_backup_manifest_write_failed dir=%s err=%s", dated_dir, exc)


def _records_in_any_format(dated_dir: Path, rel: str) -> bool:
    """Whether ``dated_dir`` has a manifest of any format recording ``rel``."""
    try:
        data = json.loads((dated_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    rows = data.get("rows") if isinstance(data, dict) else None
    return isinstance(rows, dict) and rel in rows


def _cached_manifest(dated_dir: Path, manifests: dict) -> dict | None:
    """``dated_dir``'s loaded manifest; ``manifests`` caches each for the run."""
    if dated_dir not in manifests:
        manifests[dated_dir] = _load_manifest(dated_dir)
    return manifests[dated_dir]


def _recorded_row_count(dated_dir: Path, rel: str, manifests: dict) -> int | None:
    """The row count ``dated_dir``'s manifest records for ``rel``, or None."""
    recorded = _manifest_rows(_cached_manifest(dated_dir, manifests))
    if recorded is not None and rel in recorded:
        return recorded[rel]
    return None


def _recorded_creation_id(dated_dir: Path, rel: str, manifests: dict) -> str | None:
    """The creation id ``dated_dir``'s manifest records for ``rel``, or None."""
    return _manifest_ids(_cached_manifest(dated_dir, manifests)).get(rel)


def _copied_facts(snapshot: Path, scratch: Path, key: str | None) -> tuple[int, str | None]:
    """Rows in ``snapshot`` and its creation id, read from a copy in
    ``scratch`` (ISSUE-937).

    SQLite opened on an rclone mount reads scattered pages, which rclone turns
    into overlapping range requests, 3.8 times the framework DB's size on
    production; one sequential copy downloads it once. A failed copy raises,
    so the DB errors and is retried next run rather than passing the guard.
    """
    local = plain_copy(snapshot, scratch, suffix=".prior", key=key)
    try:
        return _data_row_count(local), _creation_id(local)
    finally:
        local.unlink(missing_ok=True)


def _upload(staged: Path, dest: Path) -> None:
    """Copy ``staged`` to ``dest`` under a temporary name, then rename it in.

    On the rclone mount a rename once found no staging file to move while the
    bytes went on to upload under the staging name (#986), so a
    ``FileNotFoundError`` is retried once under a fresh name. The lost file may
    only appear once its upload ends; ``_sweep_upload_leftovers`` takes it on a
    later run.
    """
    _secure_mkdir(dest.parent)
    try:
        _copy_to(staged, dest)
    except FileNotFoundError as exc:
        logger.warning("db_backup_upload_retry dest=%s err=%s", dest, exc)
        _copy_to(staged, dest)


def _copy_to(staged: Path, dest: Path) -> None:
    with open(staged, "rb") as source, atomic_writer(dest, mode=_FILE_MODE) as target:
        shutil.copyfileobj(source, target, 1024 * 1024)


def _sweep_upload_leftovers(root: Path) -> None:
    """Remove staging files an upload left in the dated dirs: a run killed
    mid-copy, or a rename that lost its file (#986). Regular files only, named
    as ``atomic_writer`` names them, and untouched for ``_STALE_UPLOAD_SECONDS``,
    so a run beside this one keeps the file it is writing."""
    cutoff = time.time() - _STALE_UPLOAD_SECONDS
    for dated in _dated_dirs(root):
        dirs = [dated]
        try:
            dirs += [p for p in dated.iterdir() if p.is_dir() and not p.is_symlink()]
        except OSError as exc:
            logger.warning("db_backup_leftover_scan_failed dir=%s err=%s", dated, exc)
            continue
        for directory in dirs:
            try:
                entries = list(directory.iterdir())
            except OSError as exc:
                logger.warning("db_backup_leftover_scan_failed dir=%s err=%s", directory, exc)
                continue
            for entry in entries:
                if not _UPLOAD_STAGING_RE.match(entry.name):
                    continue
                try:
                    st = entry.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_mtime >= cutoff:
                        continue
                    entry.unlink()
                    logger.info("db_backup_leftover_removed path=%s", entry)
                except OSError as exc:
                    logger.warning("db_backup_leftover_unlink_failed path=%s err=%s", entry, exc)


def _guard_and_upload(
    root: Path, date_str: str, rel: str, staged: Path, result: dict, manifests: dict,
    scratch: Path, passphrase: str | None, accepted_id: str | None = None,
) -> tuple[dict, int, str | None]:
    """Check the staged snapshot against the prior good one, then upload it:
    to ``dest`` when it is good, to ``dest.suspect`` when a DB that held data
    now holds none (or cannot be read), or when it is another database than
    the one last snapshotted. Returns the result, the staged row count and its
    creation id; the result carries the two counts only where the prior was
    read.

    The newest older dir holding a good copy of ``rel`` decides, as the guard
    always compared against the newest good copy. Its manifest answers when it
    records ``rel``. A dir without that entry (one from before manifests, or
    whose manifest write failed) has its snapshot downloaded and counted, but
    only when the staged snapshot is empty: the guard acts on nothing else.
    Skipping such a dir for an older manifest would compare against a count
    from before it, which can be 0.

    **The creation id** (ISSUE-1144) is the framework DB's: a recreated one has
    rows written to it before its first backup, so the count cannot tell it
    from the real one. A staged id that differs from the last good one is
    quarantined, unless it is ``accepted_id``, which a restore records, and
    today's good copy of the old database is kept with its manifest entry.
    The last good id is today's, where this morning's run left a good copy,
    else the prior dir's: from its manifest, or read off its snapshot when
    no manifest records the DB at all. A manifest from before ids, or a DB from
    before the stamp, is not compared, so the first snapshot after the
    upgrade passes.

    The counting is on the plain ``staged`` file; what is uploaded is its
    compressed copy, sealed under ``passphrase`` when there is one, and every
    other form of ``rel`` an earlier run left in today's dir goes with the
    upload. A seal that fails raises before anything is uploaded.
    """
    dest = Path(result["dest"])
    other_forms = [p for p in _forms(root / date_str, rel) if p != dest]
    new_rows = _data_row_count(staged)
    new_id = _creation_id(staged)
    packed = staged.with_name(staged.name + COMPRESSED_SUFFIX)
    _compress(staged, packed)
    if passphrase is not None:
        sealed = staged.with_name(staged.name + SEALED_SUFFIX)
        _seal(packed, sealed, passphrase)
        packed.unlink()
        packed = sealed

    def _drop_other_forms() -> None:
        for old_form in other_forms:
            try:
                old_form.unlink(missing_ok=True)
            except OSError as exc:  # the newer upload is what snapshot_file picks anyway
                logger.warning("db_backup_old_form_unlink_failed path=%s err=%s", old_form, exc)

    def _upload_good() -> None:
        _upload(packed, dest)
        _drop_other_forms()

    def _quarantine(*, keep_good: bool) -> None:
        suspect = dest.with_name(dest.name + SUSPECT_SUFFIX)
        try:
            _upload(packed, suspect)
            if keep_good:
                return
            # A good copy from earlier today, in either form, is replaced by
            # the quarantine, as when the fresh file was renamed over it.
            dest.unlink(missing_ok=True)
            for old_form in other_forms:
                old_form.unlink(missing_ok=True)
        except OSError as exc:  # noqa: BLE001
            logger.error("db_backup_quarantine_failed label=%s err=%s", result["label"], exc)

    dated_dir = _prior_good_dir(root, date_str, rel)
    today = root / date_str
    # A good copy from earlier today is the last good one for the id: a DB
    # lost after this morning's run is recreated and backed up the same day,
    # since its volume took the last-run clock with it.
    today_id = (
        _recorded_creation_id(today, rel, manifests)
        if new_id is not None and snapshot_file(today, rel) is not None else None
    )
    if dated_dir is None and today_id is None:
        _upload_good()  # first-ever snapshot — nothing to compare against
        return result, new_rows, new_id
    prior_rows = _recorded_row_count(dated_dir, rel, manifests) if dated_dir else None
    prior_id = today_id
    if prior_id is None and dated_dir is not None:
        if prior_rows is not None:
            # A manifest from before ids records the rows and no id.
            prior_id = _recorded_creation_id(dated_dir, rel, manifests)
        elif new_id is not None and not _records_in_any_format(dated_dir, rel):
            # No manifest speaks for the prior framework snapshot (a write
            # that failed), so read it. A format-1 one is from before ids.
            prior_rows, prior_id = _copied_facts(snapshot_file(dated_dir, rel), scratch, passphrase)
    if prior_id is not None and new_id is not None and new_id != prior_id:
        if new_id != accepted_id:
            # Another database: today's good copy of the old one stays.
            _quarantine(keep_good=True)
            logger.error(
                "db_backup_suspect label=%s prior_creation_id=%s creation_id=%s — "
                "another database than the last good snapshot; quarantined as .suspect",
                result["label"], prior_id, new_id,
            )
            return {
                **result, "status": "suspect", "reason": "creation_id_changed",
                "prior_creation_id": prior_id, "creation_id": new_id, "new_rows": new_rows,
            }, new_rows, new_id
        # Another database's row count says nothing about this one.
        logger.info(
            "db_backup_accepted_creation_id label=%s prior_creation_id=%s creation_id=%s",
            result["label"], prior_id, new_id,
        )
        _upload_good()
        return result, new_rows, new_id
    if dated_dir is None:
        _upload_good()  # the same database as this morning's copy, and no older one
        return result, new_rows, new_id
    if prior_rows is None:
        if new_rows > 0:
            _upload_good()
            return result, new_rows, new_id
        prior_rows, _ = _copied_facts(snapshot_file(dated_dir, rel), scratch, passphrase)
    result = {**result, "prior_rows": prior_rows, "new_rows": new_rows}
    if prior_rows > 0 and new_rows <= 0:
        _quarantine(keep_good=False)
        logger.error(
            "db_backup_suspect label=%s prior_rows=%d new_rows=%d — quarantined as .suspect",
            result["label"], prior_rows, new_rows,
        )
        return {**result, "status": "suspect", "reason": "rows_collapsed"}, new_rows, new_id
    _upload_good()
    return result, new_rows, new_id


def _staging_parent(config) -> Path:
    db_path = getattr(config, "db_path", None)
    if db_path:
        return Path(db_path).parent / _STAGING_DIRNAME
    return Path(tempfile.gettempdir()) / f"istota{_STAGING_DIRNAME}"


def _sweep_stale_staging(parent: Path) -> None:
    """Remove run dirs a killed process left, and the ``plain_copy`` files a
    killed restore or dry run left; a live one's is younger."""
    cutoff = time.time() - _STALE_STAGING_SECONDS
    try:
        entries = list(parent.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.lstat()
            if st.st_mtime >= cutoff:
                continue
            if stat.S_ISDIR(st.st_mode):
                shutil.rmtree(entry)
            elif stat.S_ISREG(st.st_mode) and entry.name.startswith(_PLAIN_COPY_PREFIX):
                entry.unlink()
        except OSError as exc:
            logger.warning("db_backup_staging_sweep_failed dir=%s err=%s", entry, exc)


def _good_db_relpaths(dated_dir: Path) -> set[str]:
    return set(_iter_good_db_relpaths(dated_dir))


def _iter_good_db_relpaths(dated_dir: Path) -> Iterator[str]:
    """Yield the relative paths (POSIX) of the non-suspect snapshots under a dated dir,
    ``<rel>.gz.age``, ``<rel>.gz`` and a plain ``<rel>`` all named ``rel``. No
    snapshot's name starts with a dot: those are upload staging files, and the
    ``._`` files a macOS tar adds beside each member."""
    for p in dated_dir.rglob("*"):
        if p.name.startswith("."):
            continue
        rel = p.relative_to(dated_dir).as_posix()
        for suffix in _SNAPSHOT_SUFFIXES:
            if suffix and rel.endswith(".db" + suffix):
                rel = rel.removesuffix(suffix)
                break
        if not rel.endswith(".db"):
            continue
        if p.is_file():
            yield rel


def snapshot_count(config) -> int | None:
    """How many dated dirs hold at least one good snapshot; 0 when there is no
    destination, None when it cannot be read or its mount is gone, which leaves
    an empty mountpoint that would count as zero. A run creates its dated dir before
    snapshotting, so a run where every DB failed leaves an empty one that must
    not count. Stops at the first good snapshot in each dir, since every
    directory below it is another listing on the mount. For the admin
    dashboard: never raises, never writes."""
    root = backup_destination(config)
    if root is None:
        return 0
    try:
        if _destination_problem(config, root):
            return None
        return sum(1 for d in _dated_dirs(root) if any(_iter_good_db_relpaths(d)))
    except OSError:
        return None


def _prune_old_snapshots(root: Path, keep: int) -> None:
    """Keep the ``keep`` newest dated dirs, plus any older dir that still holds
    the newest good copy of some DB (so a run of suspect snapshots can't age out
    the last good history)."""
    if keep <= 0:
        return
    dated = _dated_dirs(root)  # newest first
    if len(dated) <= keep:
        return

    # Walk newest -> oldest; a dir is "protected" if it contributes the newest
    # good copy of a relpath not yet seen in a newer dir.
    protected: set[Path] = set()
    seen: set[str] = set()
    for d in dated:
        contributes = False
        for rel in _good_db_relpaths(d):
            if rel not in seen:
                seen.add(rel)
                contributes = True
        if contributes:
            protected.add(d)

    for d in dated[keep:]:
        if d in protected:
            continue
        try:
            shutil.rmtree(d)
        except OSError as exc:  # noqa: BLE001
            logger.warning("db_backup_prune_failed dir=%s err=%s", d, exc)


def backup_databases(
    config, *, today: str | None = None, record_last_run: bool = True,
) -> list[dict]:
    """Snapshot the framework DB + every user's module DBs into a dated dir.
    Never raises per DB — one failure doesn't abort the sweep. Returns per-DB
    status dicts (ok / skip_missing / vanished / suspect / error)."""
    if not getattr(config.scheduler, "db_backup_enabled", True):
        return []
    root = backup_destination(config)
    if root is None:
        logger.warning(
            "db_backup skipped: no db_backup_dir and no workspace_path — "
            "local DBs have no durable backup target configured"
        )
        return []
    if not _destination_is_durable(config):
        # Not a real off-host target right now (mount down). Do NOT write to a
        # stale mountpoint, and do NOT advance the persisted clock — leaving it
        # stale is what lets the staleness alert fire on a deployment that has
        # backed up successfully before. It does not fire on one that never has:
        # `_maybe_alert_backup_stale` is gated on `persisted > 0` so a fresh
        # deploy cannot false-alarm, so an install whose mount has been down
        # since first boot has only the ERROR logged above. Pre-existing, and
        # widened by ISSUE-480 to explicit destinations under the mount.
        return []

    date_str = _date_str(today)
    dated_root = root / date_str
    # Lock down the aggregate tree (issue #4): the backup root and today's dated
    # dir to 0700 up front, then each per-DB subdir + file as it's written.
    _secure_mkdir(root)
    _secure_mkdir(dated_root)
    staging_parent = _staging_parent(config)
    _secure_mkdir(staging_parent)
    _sweep_stale_staging(staging_parent)
    # Per run, so a manual run beside the scheduler's cannot share a file.
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=staging_parent))
    passphrase, key_problem = _run_passphrase()
    try:
        results, good_rows, good_ids, suspect_rels = _snapshot_all(
            config, root, date_str, dated_root, run_dir, passphrase, key_problem)
    finally:
        shutil.rmtree(run_dir, ignore_errors=True)

    # A same-day rerun keeps the counts of what it did not retake: a DB that
    # errored this time still has this morning's file in the dir.
    earlier = _load_manifest(dated_root)
    manifest_rows = _manifest_rows(earlier) or {}
    manifest_ids = _manifest_ids(earlier)
    for rel in suspect_rels:
        manifest_rows.pop(rel, None)
        manifest_ids.pop(rel, None)
    manifest_rows.update(good_rows)
    for rel in good_rows:
        manifest_ids.pop(rel, None)
    manifest_ids.update(good_ids)
    if manifest_rows:
        _write_manifest(dated_root, manifest_rows, manifest_ids)
    framework_id = good_ids.get(FRAMEWORK_REL)
    if framework_id is not None:
        _spend_accepted_creation_id(config, framework_id)

    _prune_old_snapshots(root, getattr(config.scheduler, "db_backup_retention", 7))
    _sweep_upload_leftovers(root)
    copy_config_files(config, date_str)

    ok = sum(1 for r in results if r["status"] == "ok")
    suspect = sum(1 for r in results if r["status"] == "suspect")
    errored = sum(1 for r in results if r["status"] == "error")
    vanished = sum(1 for r in results if r["status"] == "vanished")
    # Persist the clock only when at least one DB actually snapshotted OK.
    # A run where every DB errored (or there was nothing to back up) must leave
    # the clock stale so the staleness alert can eventually fire — advancing it
    # on a fully-failed run would silently suppress that safety net.
    if ok > 0:
        # A snapshot taken for someone else (the bare-metal export) is not the
        # install's backup and must not defer it.
        if record_last_run:
            _write_last_run(config, time.time())
    else:
        logger.error(
            "db_backup produced no OK snapshot (%d error) — leaving last-run "
            "clock stale so staleness alerting can fire", errored,
        )
    logger.info(
        "db_backup complete: %d snapshotted, %d suspect, %d error, %d vanished, "
        "encrypted=%s, root=%s",
        ok, suspect, errored, vanished, "yes" if passphrase else "no", dated_root,
    )
    return results


def _run_passphrase() -> tuple[str | None, str | None]:
    """The run's passphrase, and why there cannot be one when a key is set
    that the store refuses. The reason names the key's length, never it."""
    from istota.credentials.store import SecretKeyTooWeakError

    try:
        return backup_passphrase(), None
    except SecretKeyTooWeakError as exc:
        return None, str(exc)


def _snapshot_all(
    config, root: Path, date_str: str, dated_root: Path, run_dir: Path,
    passphrase: str | None = None, key_problem: str | None = None,
) -> tuple[list[dict], dict[str, int], dict[str, str], set[str]]:
    """Snapshot every DB through ``run_dir``, one at a time. Returns the per-DB
    results, the row counts and creation ids of the good ones, and the
    relpaths quarantined.
    With ``key_problem`` every DB that exists fails: the key is there and
    cannot seal, and an unencrypted upload is not the fallback."""
    results: list[dict] = []
    good_rows: dict[str, int] = {}
    good_ids: dict[str, str] = {}
    suspect_rels: set[str] = set()
    accepted_id = _accepted_creation_id(config) if getattr(config, "db_path", None) else None
    manifests: dict[Path, dict[str, int] | None] = {}
    suffix = SEALED_SUFFIX if passphrase is not None else COMPRESSED_SUFFIX

    def _run(src: Path, rel: str, label: str) -> None:
        dest = dated_root / (rel + suffix)
        staged = run_dir / rel
        try:
            if key_problem is not None and src.exists():
                raise RuntimeError(f"not encrypted, so not uploaded: {key_problem}")
            res = _snapshot_one(src, staged, label)
            res = {**res, "dest": str(dest)}
            if res["status"] == "ok":
                res, rows, creation_id = _guard_and_upload(
                    root, date_str, rel, staged, res, manifests, run_dir, passphrase,
                    accepted_id if rel == FRAMEWORK_REL else None)
                if res["status"] == "ok":
                    good_rows[rel] = rows
                    if creation_id is not None:
                        good_ids[rel] = creation_id
                elif res.get("reason") != "creation_id_changed":
                    # That quarantine keeps today's good copy, and its entry.
                    suspect_rels.add(rel)
            elif res["status"] == "skip_missing" and _was_recently_covered(root, date_str, rel):
                # A DB nobody ever created is a skip; one that was being
                # snapshotted days ago and now isn't there is coverage
                # disappearing, which is the failure ISSUE-262 was about.
                res = {**res, "status": "vanished"}
                logger.error(
                    "db_backup_vanished label=%s src=%s — had a snapshot within "
                    "%d days and the source is now gone",
                    label, res["src"], _VANISHED_LOOKBACK_DAYS,
                )
            results.append(res)
        except Exception as exc:  # noqa: BLE001
            logger.error("db_backup_failed label=%s err=%s", label, exc)
            results.append({"label": label, "status": "error", "error": str(exc)})
        finally:
            # Local disk holds one staged DB at a time, the largest at most.
            for leftover in (
                staged,
                staged.with_name(staged.name + "-journal"),
                staged.with_name(staged.name + COMPRESSED_SUFFIX),
                staged.with_name(staged.name + SEALED_SUFFIX),
            ):
                try:
                    leftover.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("db_backup_staging_unlink_failed path=%s err=%s", leftover, exc)

    if getattr(config, "db_path", None):
        _run(Path(config.db_path), FRAMEWORK_REL, "framework")

    for user_id in config.users:
        for module in MODULES:
            try:
                src = config.module_db_path(user_id, module)
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "db_backup_path_failed user=%s module=%s err=%s",
                    user_id, module, exc,
                )
                continue
            _run(src, f"{user_id}/{module}.db", f"{module}:{user_id}")

    return results, good_rows, good_ids, suspect_rels


def main() -> int:
    """Force an immediate backup, ignoring the interval clock. Useful right
    after a deploy to close the gap before the first scheduled run."""
    import argparse

    from istota.config import load_config

    parser = argparse.ArgumentParser(prog="istota.maintenance.db_backup")
    parser.add_argument(
        "--accept-new-framework", action="store_true",
        help="Take the live framework database as good although it is another "
        "database than the last good snapshot (it was quarantined as suspect). "
        "Restore instead if the old one is the one to keep.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    config = load_config()

    if args.accept_new_framework:
        accepted = accept_framework_database(config)
        if accepted is None:
            print("db_backup: no framework database with a creation id to accept", file=sys.stderr)
            return 1
        print(f"db_backup: accepted framework database {accepted}", file=sys.stderr)

    results = backup_databases(config)
    if not results:
        print("db_backup: nothing done (disabled, no destination, or mount down)", file=sys.stderr)
        return 1
    ok = sum(1 for r in results if r["status"] == "ok")
    suspect = [r for r in results if r["status"] == "suspect"]
    errored = [r for r in results if r["status"] == "error"]
    # A vanished DB is reported but doesn't fail the run: the snapshot of every
    # DB that is still there worked, and a source that a user deliberately
    # removed shouldn't give a manual force-run a non-zero exit.
    vanished = [r for r in results if r["status"] == "vanished"]
    for r in suspect + errored + vanished:
        print(f"{r['label']}: {r['status']}", file=sys.stderr)
    print(
        f"done: {ok} snapshotted, {len(suspect)} suspect, {len(errored)} error, "
        f"{len(vanished)} vanished",
        file=sys.stderr,
    )
    return 1 if errored else 0


if __name__ == "__main__":
    raise SystemExit(main())
