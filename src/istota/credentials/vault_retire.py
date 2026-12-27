"""Retire shared KeePass files after one non-deleting import.

Keep this migration until the release after the single-store upgrade.
"""
from dataclasses import dataclass, field
import json
import logging
import os
import time

from istota import db, storage
from istota.credentials import audit, kdbx_import, kdbx_worker, store, names as vault
from istota.credentials import store as secrets_store
from istota.credentials.names import VaultError
from istota.credentials.kdbx_import import VaultCorrupt, VAULT_READ_CAP_BYTES
from pathlib import Path
import hashlib
from istota.notifications.resolvers import connected_service, task_alert
from istota.notifications.store import deliver_pending

logger = logging.getLogger(__name__)
NAMESPACE = "_credential_migration"
MARKER = "vault_retired"
RETRY_SECONDS = 7 * 86400
_FAILURE_TEXT = {
    "VaultLocked": "the stored passphrase did not unlock the file, or the file needs a key file",
    "VaultCorrupt": "the file could not be read as a KeePass database",
    "VaultTwofish": "the file is encrypted with Twofish, which Istota does not read. "
                    "Save it again with AES or ChaCha20",
    "VaultTooCostly": "opening the file needs too much memory",
    "WorkerTimeout": "opening the file took too long for seven days",
    "WorkerTooLarge": "the file holds more than an import reads",
    "WorkerBusy": "another file was being opened for seven days",
    "WorkerUnavailable": "the server could not open files for seven days",
    "WorkerFailed": "opening the file failed for seven days",
    "VaultPassphraseMissing": "no passphrase was stored",
    "VaultKeyUnusable": "the server could not decrypt the stored passphrase",
    "VaultPathRefused": "the configured file location was refused",
    "VaultLibraryMissing": "KeePass support is not installed on the server",
    "VaultIsolationRequired": "credential isolation is not available on this server",
    "VaultMissing": "the file remained unavailable for seven days",
    "VaultUnreadable": "the file remained unreadable for seven days",
    "OSError": "the file storage remained unavailable for seven days",
}


@dataclass(frozen=True)
class RetireResult:
    user_id: str
    outcome: str
    reason: str = ""
    imported: list[str] = field(default_factory=list)


def pending_users(config) -> list[str]:
    if not config.db_path or not config.users:
        return []
    with db.get_db(config.db_path) as conn:
        retired = {row[0] for row in conn.execute(
            "SELECT user_id FROM istota_kv WHERE namespace=? AND key=?", (NAMESPACE, MARKER))}
        configured = {row[0] for row in conn.execute(
            "SELECT user_id FROM secrets WHERE service='vault' AND key='passphrase'")}
        configured.update(row[0] for row in conn.execute(
            "SELECT DISTINCT user_id FROM credential_bindings WHERE source='vault'"))
    return [user_id for user_id in config.users if user_id not in retired
            and (user_id in configured or config.vault_path_for(user_id))]


def retire_user(config, user_id, *, now: float | None = None) -> RetireResult:
    now = time.time() if now is None else now
    with db.get_db(config.db_path) as conn:
        if db.kv_get(conn, user_id, NAMESPACE, MARKER) is not None:
            return RetireResult(user_id, "already_retired")
    if user_id not in pending_users(config):
        return RetireResult(user_id, "not_configured")
    data, passphrase, preview = None, None, None
    filename = "Your KeePass file"
    reason = ""
    try:
        refusal = vault.vault_isolation_refusal(config, user_id)
        if refusal:
            raise vault.VaultIsolationRequired("isolation required")
        passphrase = _resolve_passphrase(config.db_path, user_id)
        resolution = storage.vault_location_for(config, user_id)
        if resolution.location is None:
            if resolution.refusal in (storage.VAULT_DIR_EMPTY, storage.VAULT_PATH_NO_SUCH_DIRECTORY):
                raise VaultMissing("file unavailable")
            raise VaultPathRefused("file selection unavailable")
        location = resolution.location
        filename = vault.label_for_display(location.path.name)
        try:
            data, _ = read_vault_bytes(location.path, dir_fd=location.dir_fd)
        finally:
            if location.dir_fd is not None:
                os.close(location.dir_fd)
        preview = kdbx_import.preview(config.db_path, user_id, data, passphrase)
    except (VaultMissing, VaultUnreadable, OSError, kdbx_worker.WorkerError) as exc:
        reason = type(exc).__name__
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            first = db.kv_get(conn, user_id, NAMESPACE, "first_attempt_at")
            if first is None:
                db.kv_set(conn, user_id, NAMESPACE, "first_attempt_at", str(now))
                first = {"value": str(now)}
        if now - float(first["value"]) < RETRY_SECONDS:
            logger.warning("Credential migration for %s will retry: %s", vault._label(user_id), reason)
            return RetireResult(user_id, "retry", reason)
    except (kdbx_import.VaultLocked, kdbx_import.VaultCorrupt, VaultPassphraseMissing,
            VaultKeyUnusable, VaultPathRefused, kdbx_import.VaultLibraryMissing,
            vault.VaultIsolationRequired) as exc:
        reason = type(exc).__name__

    imported = []
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if db.kv_get(conn, user_id, NAMESPACE, MARKER) is not None:
            return RetireResult(user_id, "already_retired")
        if preview is not None:
            selected = []
            for item in preview.items:
                if item.origin == "generated":
                    meta = db.kv_get(conn, user_id, "_generated_credentials", item.name)
                    if meta is not None and json.loads(meta["value"]).get("state") == "retired":
                        continue
                    if item.status != "new":
                        continue
                elif item.status not in ("new", "changed"):
                    continue
                selected.append(item.name)
            if selected:
                if data is None or passphrase is None:
                    raise RuntimeError("a preview without the file it read")
                imported = kdbx_import.apply(config.db_path, user_id, data, passphrase,
                    selected=selected, expected_digest=preview.digest, actor="migration",
                    migration=True, connection=conn).imported
        conn.execute("UPDATE credential_bindings SET source='local' WHERE user_id=? AND source='vault'",
                     (user_id,))
        store.delete_secret(None, user_id, "vault", "passphrase", connection=conn, actor="migration")
        conn.execute("DELETE FROM istota_kv WHERE user_id=? AND namespace IN (?, ?, ?)",
                     (user_id, "_vault_sync", "_vault_file", "_generated_credentials"))
        outcome = "skipped" if reason else "ok"
        db.kv_set(conn, user_id, NAMESPACE, MARKER, json.dumps(
            {"at": now, "outcome": outcome, "reason": reason, "imported": imported}))
        audit.record(conn, user_id, action="migration", actor="migration",
                     detail={"outcome": outcome, "reason": reason, "imported": len(imported)})
        connected_service.resolve_for_service(conn, user_id, "vault", by="migration")
        failure_text = _FAILURE_TEXT.get(reason, _FAILURE_TEXT["OSError"])
        ending = (f"The final import could not run because {failure_text}. "
                  "You can import the file by hand."
                  if reason else f"The final import saved {len(imported)} credentials. No credentials were deleted.")
        notice = task_alert.write(conn, user_id, dedup_key="vault-sync-retired",
            title="Live KeePass sync has ended",
            body=(f"{filename} is now yours alone. Istota will not read or write it again. "
                  "Use Settings, Credentials to import a file or export a new copy. " + ending),
            severity="warning", actionable=False, params={"status": "vault_sync_retired"})
    del data, passphrase
    if notice is not None:
        try:
            deliver_pending(config, [notice])
        except Exception:
            logger.warning("Credential migration notice could not be delivered for %s", vault._label(user_id))
    logger.info("Credential migration for %s: %s (%s)", vault._label(user_id), outcome, reason)
    return RetireResult(user_id, outcome, reason, imported)


def retire_all(config) -> list[RetireResult]:
    results = []
    for user_id in pending_users(config):
        try:
            results.append(retire_user(config, user_id))
        except Exception as exc:
            reason = type(exc).__name__
            logger.warning("Credential migration for %s failed: %s", vault._label(user_id), reason)
            results.append(RetireResult(user_id, "retry", reason))
    return results


VAULT_PASSPHRASE_SERVICE = "vault"


VAULT_PASSPHRASE_KEY = "passphrase"


class VaultMissing(VaultError):
    """No file at the path. The path is wrong, or nothing has been put there."""


class VaultUnreadable(VaultError):
    """The read was refused: a symlink, a FIFO, an oversize or unreadable file."""


class VaultPathRefused(VaultError):
    """The configured ``vault_path`` is one the resolver may not open."""


class VaultPassphraseMissing(VaultError):
    """No ``vault/passphrase`` row for this user, so nothing can be opened."""


class VaultKeyUnusable(VaultError):
    """``ISTOTA_SECRET_KEY`` cannot read this deployment's stored passphrase."""


def read_vault_bytes(path: Path, *, dir_fd: int | None = None) -> tuple[bytes, str]:
    """The file's bytes and their SHA-256, or a mapped ``VaultError``."""
    from istota.skills._loader import OVERLAY_UNREADABLE, read_overlay_bytes

    try:
        data, refusal, size = read_overlay_bytes(
            path, max_bytes=VAULT_READ_CAP_BYTES, dir_fd=dir_fd
        )
    except (ValueError, NotImplementedError) as exc:
        raise VaultUnreadable(OVERLAY_UNREADABLE) from exc
    if refusal is not None:
        raise VaultUnreadable(refusal)
    if size is None:
        raise VaultMissing("no file at the configured vault path")
    if not data:
        raise VaultCorrupt("the vault file is empty")
    return data, hashlib.sha256(data).hexdigest()


def _resolve_passphrase(db_path, user_id: str) -> str:
    """The stored passphrase, or the class that says why there is not one."""
    try:
        # The store's own validator, so the message matches the condition — the
        # The key itself is not bound.
        secrets_store._validated_key()
    except (
        secrets_store.SecretKeyMissingError,
        secrets_store.SecretKeyTooWeakError,
    ) as exc:
        # The store's own message is logged and does not become the `reason`.
        # It names the key's *length* on the too-weak arm, and `reason` is
        # notification row — so a deployment-level fact about the master key
        # would be published on a per-user surface. §3's rule is about values
        # and this is adjacent to it rather than a breach of it; the daemon log
        # is the right place for the detail.
        logger.warning("vault: the master key is unusable: %s", exc)
        raise VaultKeyUnusable(
            "this deployment's ISTOTA_SECRET_KEY cannot read stored "
            "credentials; see the daemon log"
        ) from exc

    value = secrets_store.get_secret(
        db_path, user_id, VAULT_PASSPHRASE_SERVICE, VAULT_PASSPHRASE_KEY
    )
    if value is not None:
        # `is not None` rather than truthiness. An empty string cannot be
        # written through `upsert_secret` — `set_secret` reads it as a deletion —
        # but a hand-edited row can hold one, and passing it through gets
        # `VaultLocked` from the parse, which is the right remedy. Falling
        # through instead would report a wrong master key for a row the master
        # key had just decrypted perfectly.
        return value
    if secrets_store.secret_exists(
        db_path, user_id, VAULT_PASSPHRASE_SERVICE, VAULT_PASSPHRASE_KEY
    ):
        raise VaultKeyUnusable(
            "a vault passphrase is stored but will not decrypt; "
            "check ISTOTA_SECRET_KEY"
        )
    raise VaultPassphraseMissing(
        "no vault passphrase is provisioned for this user"
    )
