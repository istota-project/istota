"""Encrypted credential store (Phase 5 of the Docker onboarding spec).

Tier-2 secrets (Monarch creds, Karakeep API keys, Tumblr tokens, etc.) live
in the ``secrets`` table, encrypted at rest with a Fernet key derived from
``$ISTOTA_SECRET_KEY``.

The agent process needs the plaintext values to function — encryption here
does not change the access boundary, it just protects the on-disk DB file
(backups, decommissioned hardware, accidental log dumps).

Resolution order used by callers (see ``resolve_secret``):
    1. ``secrets`` table  (web-UI-managed, encrypted)
    2. resource-entry extras in config.toml  (Ansible-managed, plaintext)
    3. environment variables                 (legacy / tier-1 overlap)
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
import json
import secrets
from contextlib import AbstractContextManager, closing, nullcontext
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Literal, overload

from istota.lib import sqlite_util

logger = logging.getLogger(__name__)

# Env var that supplies the master key. The documented format is a hex-32
# (64-char) value generated via ``python3 -c "import secrets;
# print(secrets.token_hex(32))"``. Anything below ``_MIN_KEY_LEN`` is
# rejected outright — without a length floor a typo like
# ``ISTOTA_SECRET_KEY=test`` derives the well-known SHA-256 of "test".
_KEY_ENV_VAR = "ISTOTA_SECRET_KEY"
_MIN_KEY_LEN = 32
HISTORY_MAX_VERSIONS = 10

# scrypt cost factors. The numbers are conservative; the master key is
# expected to be high entropy already (the docs steer operators to
# ``token_hex(32)``), so we only need scrypt to (a) defeat the
# "ISTOTA_SECRET_KEY=changeme" footgun and (b) avoid the "raw single-round
# SHA-256" smell. A fixed salt is acceptable here because the master key is
# a per-deployment secret already — scrypt is just a key-stretcher to slow
# down brute force on a leaked DB + leaked weak passphrase.
_SCRYPT_SALT = b"istota-secrets-store-v1"
_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1


class SecretDecryptionError(RuntimeError):
    """A stored value cannot be decrypted; no credential data in the error."""


class SecretKeyMissingError(RuntimeError):
    """Raised when an encrypt/decrypt operation runs without ISTOTA_SECRET_KEY."""


class SecretKeyTooWeakError(RuntimeError):
    """Raised when ISTOTA_SECRET_KEY is shorter than the minimum length."""


@functools.lru_cache(maxsize=4)
def _derive_fernet_key(secret: str) -> bytes:
    """Derive a urlsafe-base64 Fernet key from the master secret via scrypt.

    For a high-entropy secret (the documented hex-32 format) scrypt is a
    no-op security-wise — the keyspace is already 256 bits. Its real job
    here is to slow down anyone who tries to brute-force a leaked DB
    against a guessable master passphrase. Fixed salt is deliberate (the
    master key is per-deployment). Kept per secret, because callers seal and
    open values while they hold the database's write lock.
    """
    derived = hashlib.scrypt(
        secret.encode("utf-8"),
        salt=_SCRYPT_SALT,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
    )
    return base64.urlsafe_b64encode(derived)


def _validated_key(secret: str | None = None) -> str:
    """Return the master key, after stripping whitespace and length-checking.

    ``secret`` is a key the caller holds (a restore's, from stdin); None reads
    ``$ISTOTA_SECRET_KEY``. Either way the same floor applies.
    """
    if secret is None:
        secret = os.environ.get(_KEY_ENV_VAR, "")
    secret = secret.strip()
    if not secret:
        raise SecretKeyMissingError(
            f"{_KEY_ENV_VAR} is not set; cannot encrypt or decrypt stored secrets."
        )
    if len(secret) < _MIN_KEY_LEN:
        raise SecretKeyTooWeakError(
            f"{_KEY_ENV_VAR} must be at least {_MIN_KEY_LEN} characters "
            f"(got {len(secret)}). Generate one with "
            f'`python3 -c "import secrets; print(secrets.token_hex(32))"`.'
        )
    return secret


def _get_fernet():
    """Build a Fernet instance from $ISTOTA_SECRET_KEY.

    Imported lazily so importing this module doesn't require ``cryptography``
    at all paths (e.g. CLI commands that never touch secrets).
    """
    from cryptography.fernet import Fernet  # noqa: PLC0415

    return Fernet(_derive_fernet_key(_validated_key()))


def seal(text: str) -> str:
    """`text` encrypted with the master key, as a Fernet token.

    For a value stored outside the ``secrets`` table, such as a config change
    request's new credentials. Raises `SecretKeyMissingError` without the key.
    """
    return _get_fernet().encrypt(text.encode("utf-8")).decode("ascii")


def unseal(token: str) -> str:
    """What `seal` sealed. Raises `cryptography.fernet.InvalidToken` on a token
    another key sealed or one that was altered."""
    return _get_fernet().decrypt(token.encode("ascii")).decode("utf-8")


def secret_key_available() -> bool:
    """True iff $ISTOTA_SECRET_KEY is present and meets the length floor.

    Safe to call at import time — never raises.
    """
    secret = os.environ.get(_KEY_ENV_VAR, "").strip()
    return bool(secret) and len(secret) >= _MIN_KEY_LEN


#: Every framework table holding ciphertext under the master key, with its
#: ciphertext columns: the store's two, Google's OAuth tokens
#: (``db.upsert_google_token``) and the Git accounts (``forge_accounts``).
#: A pending config change request is left out: it is answered or dropped, and
#: its values are nulled once the host takes it. ``tests/test_standalone_import.py`` holds the
#: list to the code that takes this module's Fernet.
MASTER_KEY_COLUMNS = {
    "secrets": ("encrypted_value",),
    "secrets_history": ("encrypted_value",),
    "google_oauth_tokens": ("access_token", "refresh_token"),
    "forge_accounts": ("sealed",),
}

# A Fernet token is base64url of version byte 0x80 and a big-endian
# timestamp, so every one begins with these bytes.
_FERNET_PREFIX = b"gAAAAA"


def count_master_key_rows(conn: sqlite3.Connection) -> dict[str, int]:
    """Rows per table holding a Fernet token, for each table that has any.

    Counted by shape, not by decrypting, so it needs no key: what it answers
    is whether a database would lose anything without the key it was written
    under. Google tokens stored before an install had a key are plaintext
    (``db._migrate_google_oauth_encryption`` encrypts them once one exists),
    so they do not count. A table the database predates is skipped.
    """
    counts: dict[str, int] = {}
    for table, columns in MASTER_KEY_COLUMNS.items():
        where = " OR ".join(f"substr(CAST({column} AS BLOB), 1, {len(_FERNET_PREFIX)}) = ?" for column in columns)
        try:
            (count,) = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}", (_FERNET_PREFIX,) * len(columns)
            ).fetchone()
        except sqlite3.OperationalError:
            continue
        if count:
            counts[table] = count
    return counts


@dataclass(frozen=True)
class SecretRef:
    """Identifies a stored secret. Plaintext value is never stored on this dataclass."""

    user_id: str
    service: str
    key: str


@contextmanager
def _connect(db_path: Path | None) -> Iterator[sqlite3.Connection]:
    """Open a sqlite3 connection with the same timeout settings as ``db.get_db``.

    ``timeout=30.0`` keeps ``get_secret``'s SELECT-then-UPDATE pattern
    coexistent with the main DB connection pool. No row factory: every query in
    this module indexes positionally. None is a caller that passed neither a
    path nor its own connection.
    """
    if db_path is None:
        raise ValueError("a database path or a connection is required")
    with sqlite_util.open_db(
        db_path, row_factory=False, busy_timeout_ms=None, foreign_keys=False,
        commit=True,
    ) as conn:
        yield conn


def upsert_secret(
    db_path: Path, user_id: str, service: str, key: str, value: str,
    *, binding: dict | None = None, actor: str = "system",
) -> str:
    """Idempotent secret upsert. Returns ``"created"``, ``"updated"``, or ``"noop"``.

    Same contract as ``user_briefings.ensure_briefing`` and
    ``db.upsert_user_resource``: compute the final state, only write when
    the value actually changes, return the state literal so the CLI / web UI
    can report it without re-deriving it.

    Empty ``value`` is rejected — use :func:`delete_secret` to clear.
    """
    if not value:
        raise ValueError("upsert_secret requires a non-empty value; use delete_secret to clear")

    existing = get_secret(db_path, user_id, service, key)
    if existing is None:
        state = "created"
    elif existing == value:
        state = "noop"
    else:
        state = "updated"

    if state != "noop":
        set_secret(db_path, user_id, service, key, value, binding=binding, actor=actor)
    elif binding is not None:
        from istota.credentials.broker.bindings import put_binding
        with _connect(db_path) as conn:
            put_binding(conn, user_id, key, binding)
    return state


def set_secret(
    db_path: Path | None, user_id: str, service: str, key: str, value: str,
    *, binding: dict | None = None, connection=None, actor: str = "system",
) -> None:
    """Encrypt and upsert a secret.

    Empty value deletes the row (UI sends ``""`` to clear). Idempotent.
    Bumps ``updated_at`` on overwrite.

    ``connection`` writes on the caller's connection, inside the caller's
    transaction: nothing is opened and nothing is committed here, so the value
    lands or rolls back with whatever else the caller wrote.
    """
    if not value:
        delete_secret(db_path, user_id, service, key, connection=connection, actor=actor)
        return

    fernet = _get_fernet()
    token = fernet.encrypt(value.encode("utf-8"))

    with (nullcontext(connection) if connection is not None else _connect(db_path)) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        if service == "vault_entries":
            row = conn.execute("SELECT encrypted_value FROM secrets WHERE user_id=? AND service=? AND key=?",
                               (user_id, service, key)).fetchone()
            if row is not None:
                try:
                    changed = fernet.decrypt(row[0]).decode("utf-8") != value
                except Exception:
                    changed = True
                if changed:
                    _archive_secret(conn, user_id, key, row[0], op="update", actor=actor)
        conn.execute(
            """
            INSERT INTO secrets (user_id, service, key, encrypted_value, created_at, updated_at)
            VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))
            ON CONFLICT(user_id, service, key) DO UPDATE SET
                encrypted_value = excluded.encrypted_value,
                updated_at = datetime('now')
            """,
            (user_id, service, key, token),
        )
        if binding is not None:
            from istota.credentials.broker.bindings import put_binding
            put_binding(conn, user_id, key, binding)


@overload
def get_secret(
    db_path: Path | None, user_id: str, service: str, key: str,
    *, binding: Literal[False] = False, connection=None, touch: bool = True, strict: bool = False,
) -> str | None: ...
@overload
def get_secret(
    db_path: Path | None, user_id: str, service: str, key: str,
    *, binding: Literal[True], connection=None, touch: bool = True, strict: bool = False,
) -> dict | None: ...
def get_secret(
    db_path: Path | None, user_id: str, service: str, key: str,
    *, binding: bool = False, connection=None, touch: bool = True, strict: bool = False,
) -> str | dict | None:
    """Decrypt and return a stored secret, or None if missing.

    ``binding=True`` returns the value and bound hosts from one transaction.
    Bumps ``last_accessed_at`` on every successful read so admins can see
    which credentials are actually in use. ``touch=False`` opens read-only and
    skips that write. ``strict=True`` raises safe errors instead of treating an
    unavailable key or undecryptable row as missing.
    """
    if not strict and not secret_key_available():
        return None

    try:
        fernet = _get_fernet()
    except SecretKeyMissingError:
        if strict:
            raise
        return None

    manager: AbstractContextManager
    if connection is not None:
        manager = nullcontext(connection)
    elif touch or db_path is None:
        manager = _connect(db_path)
    else:
        manager = closing(sqlite_util.connect_read_only(db_path))
    with manager as conn:
        if binding and not conn.in_transaction:
            # Hold a consistent value/binding view through the access-time write.
            conn.execute("BEGIN IMMEDIATE" if touch else "BEGIN")
        row = conn.execute(
            "SELECT id, encrypted_value FROM secrets "
            "WHERE user_id = ? AND service = ? AND key = ?",
            (user_id, service, key),
        ).fetchone()
        if row is None:
            return None

        secret_id, ciphertext = row[0], row[1]
        try:
            plaintext = fernet.decrypt(ciphertext).decode("utf-8")
        except Exception as e:
            if strict:
                raise SecretDecryptionError("secret decryption failed") from None
            logger.warning(
                "secret decrypt failed user=%s service=%s key=%s: %s "
                "(stale ISTOTA_SECRET_KEY?)",
                user_id, service, key, e,
            )
            return None

        # Bumping last_accessed_at is observability, not correctness — if
        # another writer holds the lock (e.g. a long-lived in-task
        # transaction), don't stall the read on it. Drop busy_timeout to
        # 100ms for this UPDATE so we fail fast and skip the bump.
        if touch:
            try:
                conn.execute("PRAGMA busy_timeout = 100")
                conn.execute(
                    "UPDATE secrets SET last_accessed_at = datetime('now') WHERE id = ?",
                    (secret_id,),
                )
            except sqlite3.OperationalError as e:
                logger.debug("skipped last_accessed_at update (locked?): %s", e)
        if binding:
            from istota.credentials.broker.bindings import get_binding
            metadata = get_binding(conn, user_id, key)
            return {"value": plaintext, "bound_hosts": (metadata or {}).get("hosts", [])}
        return plaintext


def delete_secret(
    db_path: Path | None, user_id: str, service: str, key: str, *, all_fields=False, connection=None, actor: str = "system",
) -> bool:
    """Delete a stored secret. Returns True if a row was removed.

    ``connection`` has :func:`set_secret`'s meaning.
    """
    with (nullcontext(connection) if connection is not None else _connect(db_path)) as conn:
        from istota.credentials.broker.bindings import credential_groups, credential_name
        from istota.credentials.broker.grants import delete_grant
        from istota.rooms.egress import forget_credential
        from istota import db
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        batch_id = secrets.token_hex(16)
        keys = [key]
        if service == "vault_entries" and all_fields:
            keys = credential_groups(conn, user_id).get(credential_name(conn, user_id, key), [key])
        deleted = False
        for member in keys:
            owner = credential_name(conn, user_id, member) if service == "vault_entries" else member
            if service == "vault_entries":
                row = conn.execute("SELECT encrypted_value FROM secrets WHERE user_id=? AND service=? AND key=?",
                                   (user_id, service, member)).fetchone()
                if row is not None:
                    _archive_secret(conn, user_id, member, row[0], op="delete", actor=actor, batch_id=batch_id)
            cur = conn.execute(
                "DELETE FROM secrets WHERE user_id=? AND service=? AND key=?",
                (user_id, service, member),
            )
            deleted |= cur.rowcount > 0
            if service == "vault_entries":
                if all_fields or not credential_groups(conn, user_id).get(owner):
                    delete_grant(conn, user_id, member)
                    forget_credential(conn, user_id, owner)
                conn.execute("DELETE FROM credential_bindings WHERE user_id=? AND name=?",
                             (user_id, member))
                db.kv_delete(conn, user_id, "_credential_fields", member)
        return deleted


def _archive_secret(conn, user_id, key, ciphertext, *, op, actor, batch_id=None):
    from istota.credentials.broker.bindings import get_binding, credential_name
    binding = get_binding(conn, user_id, key)
    # Ownership is stored outside the binding row and must survive a deletion.
    metadata = {**(binding or {}), "credential": credential_name(conn, user_id, key)}
    conn.execute("INSERT INTO secrets_history (user_id, service, key, encrypted_value, binding_json, op, batch_id, actor) "
                 "VALUES (?, 'vault_entries', ?, ?, ?, ?, ?, ?)",
                 (user_id, key, ciphertext, json.dumps(metadata), op, batch_id, actor))
    conn.execute("DELETE FROM secrets_history WHERE user_id=? AND service='vault_entries' AND key=? "
                 "AND id NOT IN (SELECT id FROM secrets_history WHERE user_id=? AND service='vault_entries' "
                 "AND key=? ORDER BY id DESC LIMIT ?)", (user_id, key, user_id, key, HISTORY_MAX_VERSIONS))


def _history_rows(conn, user_id):
    columns = "id, key, binding_json, op, batch_id, actor, replaced_at"
    rows = conn.execute(f"SELECT {columns} FROM secrets_history WHERE user_id=? AND service='vault_entries' ORDER BY id DESC",
                        (user_id,)).fetchall()
    return [{"id": r[0], "key": r[1], "binding": json.loads(r[2]) if r[2] else {},
             "op": r[3], "batch_id": r[4], "actor": r[5], "at": r[6]} for r in rows]


def list_history(db_path, user_id, name) -> list[dict]:
    with _connect(db_path) as conn:
        return _history_listing(conn, user_id, name)


def _history_listing(conn, user_id, name):
    result = {}
    for row in _history_rows(conn, user_id):
        owner = row["binding"].get("credential", row["key"])
        if name is not None and owner != name:
            continue
        group = row["batch_id"] or row["id"]
        if group not in result:
            result[group] = {"id": row["id"], "name": owner, "op": row["op"],
                             "actor": row["actor"], "at": row["at"], "fields": []}
        result[group]["fields"].append(row["key"])
    return list(result.values())


def list_deleted(db_path, user_id) -> list[dict]:
    from istota.credentials.broker.bindings import credential_groups
    with _connect(db_path) as conn:
        owners = credential_groups(conn, user_id)
        result: dict[str, dict] = {}
        for row in _history_listing(conn, user_id, None):
            if row["op"] == "delete" and row["name"] not in owners:
                result.setdefault(row["name"], row)
        return list(result.values())


def restore_history(db_path, user_id, history_id, *, actor, connection=None) -> list[str]:
    from istota.credentials.broker.bindings import get_binding, credential_name, effective_source
    with (nullcontext(connection) if connection is not None else _connect(db_path)) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT batch_id FROM secrets_history WHERE id=? AND user_id=? AND service='vault_entries'",
                           (history_id, user_id)).fetchone()
        if row is None:
            raise ValueError("history_not_found")
        rows = conn.execute("SELECT key, encrypted_value, binding_json FROM secrets_history "
                            "WHERE user_id=? AND service='vault_entries' AND (id=? OR (? IS NOT NULL AND batch_id=?)) ORDER BY id",
                            (user_id, history_id, row[0], row[0])).fetchall()
        restored = []
        for key, ciphertext, raw_binding in rows:
            binding = json.loads(raw_binding) if raw_binding else {}
            if binding.get("source") == "vault":
                binding["source"] = "local"
            owner = binding.get("credential", key)
            for candidate in {key, owner}:
                current = get_binding(conn, user_id, candidate)
                if current and (effective_source(current["source"]) != effective_source(binding.get("source", ""))
                                or credential_name(conn, user_id, candidate) != owner):
                    raise ValueError("history_name_taken")
            restored.append((key, _get_fernet().decrypt(ciphertext).decode("utf-8"), binding))
        for key, value, binding in restored:
            reset_recovery = (binding.get("kind") == "recovery"
                              and get_secret(db_path, user_id, "vault_entries", key, connection=conn) != value)
            before = conn.execute("SELECT max(id) FROM secrets_history").fetchone()[0] or 0
            set_secret(db_path, user_id, "vault_entries", key, value, connection=conn,
                       binding=binding if "hosts" in binding else None, actor=actor)
            if reset_recovery:
                # Historical ciphertext has no matching spent-code snapshot.
                # Falling back to a block prevents automatic code reuse.
                conn.execute("DELETE FROM recovery_code_state WHERE user_id=? AND name=?",
                             (user_id, binding.get("credential", key)))
            conn.execute("UPDATE secrets_history SET op='restore' WHERE id>? AND user_id=?", (before, user_id))
        return [key for key, _, _ in restored]


def purge_history(db_path, user_id, name, *, connection=None) -> int:
    with (nullcontext(connection) if connection is not None else _connect(db_path)) as conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        ids = [r["id"] for r in _history_rows(conn, user_id)
               if r["binding"].get("credential", r["key"]) == name]
        for history_id in ids:
            conn.execute("DELETE FROM secrets_history WHERE id=? AND user_id=?", (history_id, user_id))
        return len(ids)


def prune_history(conn, *, older_than_days: int) -> int:
    if older_than_days <= 0:
        raise ValueError("retention must be positive")
    return conn.execute("DELETE FROM secrets_history WHERE replaced_at < datetime('now', ?)",
                        (f"-{older_than_days} days",)).rowcount


#: Where a user's own native-brain key lived before provider keys.
LEGACY_NATIVE_KEY = ("native_brain", "api_key")


def move_legacy_native_keys(db_path: Path, provider_id: str) -> int:
    """Move every `native_brain/api_key` row to `provider_keys/<provider_id>`.

    Run by `istota init` with native's provider. The ciphertext moves as it is
    (a Fernet token is not bound to its row), so no key is decrypted. A user
    who already holds `provider_keys/<provider_id>` keeps it, and their legacy
    row is removed. Idempotent: once moved, there is nothing left to move.
    Returns how many rows moved.
    """
    service, key = LEGACY_NATIVE_KEY
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        moved = conn.execute(
            """
            UPDATE secrets SET service = 'provider_keys', key = ?, updated_at = datetime('now')
            WHERE service = ? AND key = ? AND NOT EXISTS (
                SELECT 1 FROM secrets AS current
                WHERE current.user_id = secrets.user_id
                  AND current.service = 'provider_keys' AND current.key = ?
            )
            """,
            (provider_id, service, key, provider_id),
        ).rowcount
        conn.execute("DELETE FROM secrets WHERE service = ? AND key = ?", (service, key))
    return moved


def secret_exists(db_path: Path, user_id: str, service: str, key: str) -> bool:
    """True if a row is present, regardless of whether it can be decrypted.

    Distinct from ``get_secret`` returning ``None`` — that's ambiguous
    between "row missing" and "row present but undecryptable" (e.g. after
    operator key rotation). The import path uses this so a key rotation
    does not silently overwrite web-UI-managed values with stale TOML
    defaults on the next startup.
    """
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM secrets WHERE user_id = ? AND service = ? AND key = ? LIMIT 1",
            (user_id, service, key),
        ).fetchone()
    return row is not None


def any_user_has_secret(db_path: Path, service: str, key: str) -> bool:
    """True if **any** user has a row at ``(service, key)``.

    ``secret_exists`` without the user, in one read rather than one connection
    per user. The scheduler's vault gate is what wants it: it asks "does
    anybody on this deployment have a vault passphrase" on every dispatch tick,
    and the shape it must not have is a lookup per user — which is what a loop
    costs on every deployment where the answer is no, which is every deployment
    by default.

    **A bounded scan, not an indexed seek**, and this says so because the
    difference is measurable. Every index on ``secrets`` is ``user_id``-
    prefixed, so a predicate naming only ``(service, key)`` plans as
    ``SCAN … USING COVERING INDEX`` — and on the deployment this shape exists
    for, where nobody has a vault, the ``LIMIT 1`` never short-circuits and the
    whole covering index is walked. One pass over a small table against one
    connection open per user is the trade; an index on ``(service, key)`` would
    make it a seek and is a schema change this does not take.

    Presence, never a value: no Fernet, so it answers the same with a missing
    or rotated master key, which is correct — a row that will not decrypt is
    still a vault somebody configured, and the class that says so is
    ``VaultNoPassphrase`` rather than silence.
    """
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM secrets WHERE service = ? AND key = ? LIMIT 1",
            (service, key),
        ).fetchone()
    return row is not None


def get_service_secrets(db_path: Path, user_id: str, service: str) -> dict[str, str]:
    """Return all decrypted (key, value) pairs for ``(user_id, service)``.

    Single-query, single-connection alternative to looping ``get_secret``
    once per key. Skips rows that fail to decrypt (e.g. after key rotation)
    and bumps ``last_accessed_at`` for every successfully decrypted row in
    one UPDATE. Returns ``{}`` when nothing is configured or the master key
    is missing.

    Notifications dispatch reads several keys per call (topic, server_url,
    token, username, password); using this avoids 5× connect+PRAGMA WAL
    overhead per send.
    """
    if not secret_key_available():
        return {}
    try:
        fernet = _get_fernet()
    except SecretKeyMissingError:
        return {}

    out: dict[str, str] = {}
    seen_ids: list[int] = []
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, key, encrypted_value FROM secrets "
            "WHERE user_id = ? AND service = ?",
            (user_id, service),
        ).fetchall()
        for secret_id, key, ciphertext in rows:
            try:
                out[key] = fernet.decrypt(ciphertext).decode("utf-8")
                seen_ids.append(secret_id)
            except Exception as e:
                logger.warning(
                    "secret decrypt failed user=%s service=%s key=%s: %s "
                    "(stale ISTOTA_SECRET_KEY?)",
                    user_id, service, key, e,
                )

        if seen_ids:
            try:
                conn.execute("PRAGMA busy_timeout = 100")
                placeholders = ",".join("?" * len(seen_ids))
                conn.execute(
                    f"UPDATE secrets SET last_accessed_at = datetime('now') "
                    f"WHERE id IN ({placeholders})",
                    seen_ids,
                )
            except sqlite3.OperationalError as e:
                logger.debug("skipped last_accessed_at update (locked?): %s", e)
    return out


def list_user_services(db_path: Path, user_id: str, *, connection=None) -> dict[str, list[dict]]:
    """List which (service, key) pairs the user has configured.

    Returns ``{service: [{"key": ..., "updated_at": ..., "last_accessed_at": ...}]}``.
    Plaintext values are NEVER returned here — this is the read shape the web UI
    uses to render "configured" / "missing" status badges.
    """
    out: dict[str, list[dict]] = {}
    with (nullcontext(connection) if connection is not None else closing(sqlite_util.connect_read_only(db_path))) as conn:
        rows = conn.execute(
            "SELECT service, key, updated_at, last_accessed_at FROM secrets "
            "WHERE user_id = ? ORDER BY service, key",
            (user_id,),
        ).fetchall()
        for service, key, updated_at, last_accessed_at in rows:
            out.setdefault(service, []).append({
                "key": key,
                "updated_at": updated_at,
                "last_accessed_at": last_accessed_at,
            })
    return out


def resolve_secret(
    db_path: Path,
    user_id: str,
    service: str,
    key: str,
    fallback_extras: dict | None = None,
    fallback_env: str | None = None,
) -> str | None:
    """Three-tier resolution (spec section 7).

    1. ``secrets`` table.
    2. ``fallback_extras[key]`` — typically a resource entry's extras dict.
    3. ``os.environ[fallback_env]`` — legacy/tier-1 overlap.
    """
    value = get_secret(db_path, user_id, service, key)
    if value:
        return value
    if fallback_extras and fallback_extras.get(key):
        return str(fallback_extras[key])
    if fallback_env:
        env_value = os.environ.get(fallback_env, "")
        if env_value:
            return env_value
    return None


# --- One-time import from config.toml resource entries --------------------
#
# When an existing TOML config carries credentials in resource extras
# (monarch_email/password, karakeep api_key, monarch session_token), this
# walks the user_config and copies them into the secrets table — but only
# when the (user, service, key) row is absent. Idempotent across restarts.
#
# We don't strip the values out of TOML afterwards. The resource entry stays
# valid for Ansible-managed deploys; the secrets table simply takes priority
# at resolution time.

# Per-resource-type credential field maps. For each resource type we list the
# secret_service it maps to plus (resource_attr, secret_key) pairs to copy.
# resource_attr "extra:foo" reads from the ResourceConfig.extra dict.
_IMPORT_MAP: dict[str, tuple[str, list[tuple[str, str]]]] = {
    # Monarch credentials moved to a cookie-pair (session_id + csrftoken)
    # auth model in 7c896c5; the legacy email/password/session_token columns
    # on the retired [[resources]] type=money/monarch blocks have nowhere
    # to land in the new schema. Empty lists keep the resource cleanup pass
    # in db.py:cleanup_obsolete_resources running, just with no field copies.
    "money": ("monarch", []),
    "monarch": ("monarch", []),
    # base_url / api_key for the retired ``karakeep`` [[resources]] type
    # live in ``ResourceConfig.extra`` after the Resources sunset (no longer
    # flat fields); the secrets table is the only place these values live
    # once the row is dropped by cleanup_obsolete_resources.
    "karakeep": ("karakeep", [
        ("extra:base_url", "base_url"),
        ("extra:api_key", "api_key"),
    ]),
    "feeds": ("feeds", [
        ("extra:tumblr_api_key", "tumblr_api_key"),
    ]),
    # Overland ingest token: per-user webhook auth for Overland GPS uploads.
    # The webhook receiver scans the secrets table at startup to build its
    # token → user_id map.
    "overland": ("overland", [
        ("extra:ingest_token", "ingest_token"),
    ]),
}


def _read_resource_attr(resource, attr: str) -> str:
    """Read either a flat field or an extras-dict entry from a ResourceConfig."""
    if attr.startswith("extra:"):
        key = attr[len("extra:"):]
        return str((resource.extra or {}).get(key, "") or "")
    return str(getattr(resource, attr, "") or "")


def import_from_user_configs(
    db_path: Path,
    user_configs: dict[str, "object"],
) -> int:
    """Walk loaded user configs; copy missing tier-2 credentials into secrets.

    ``user_configs`` is ``Config.users`` (dict[user_id, UserConfig]). Returns
    the number of new rows written. Skips users with no resources, skips
    fields that are empty in TOML, skips (user, service, key) rows that
    already exist. Safe to call on every startup.

    Hard requirement: ``ISTOTA_SECRET_KEY`` must be set. We log and return 0
    if not — the import is best-effort, and the resolver still works via
    fallback to TOML extras.
    """
    if not secret_key_available():
        # DEBUG, not INFO: this fires on every subprocess config load (the
        # feeds/money skill facades call load_config()), where the key is
        # intentionally absent — the master-key boundary. The daemon does the
        # real import at its own startup with the key present.
        logger.debug("secrets import skipped: ISTOTA_SECRET_KEY not set")
        return 0

    written = 0
    for user_id, user_config in user_configs.items():
        resources = getattr(user_config, "resources", []) or []
        for resource in resources:
            mapping = _IMPORT_MAP.get(getattr(resource, "type", ""))
            if not mapping:
                continue
            service, fields = mapping
            for attr, secret_key in fields:
                value = _read_resource_attr(resource, attr)
                if not value:
                    continue
                # Skip if a row is already present (idempotency). ``secret_exists``
                # is decrypt-free on purpose: ``get_secret`` returns ``None`` both
                # for "missing" and "undecryptable", and the latter triggers
                # unwanted re-writes of stale TOML over web-UI values whenever
                # the operator rotates ``ISTOTA_SECRET_KEY``. The presence check
                # also avoids bumping ``last_accessed_at`` on every startup, so
                # that column reflects real usage rather than import-loop noise.
                if secret_exists(db_path, user_id, service, secret_key):
                    continue
                try:
                    set_secret(db_path, user_id, service, secret_key, value)
                    written += 1
                except SecretKeyMissingError:
                    return written
                except Exception as e:
                    logger.warning(
                        "secrets import failed user=%s service=%s key=%s: %s",
                        user_id, service, secret_key, e,
                    )
    if written:
        logger.info("secrets import: wrote %d new secret(s) from config.toml", written)
    return written
