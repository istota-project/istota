"""Relics on disk and in the framework database: the one place either is written.

A relic is one row of `relics` and one file, `{db_path.parent}/relics/<id>.html`,
in a directory every sandbox masks. Every function but `allow_device` and
`share` takes the database's path and opens its own connection.

`save` renames the new file into place inside the row's write transaction, so a
crash can leave a file without its row, or one row behind its file, and never a
torn file. `reconcile` repairs both. A caller that binds a decision to
`Relic.digest` must still hash the bytes it acts on.

A device is a browser the owner let in for one relic, a row of `relic_devices`.
Its cookie holds a random value of which the row has the digest. The key its
home-screen icon opens with is made from that value, so the manifest can name
the key without the key being stored, and nobody who has the key can work back
to the cookie. An icon may start in a storage of its own, where the key itself
then becomes the cookie: one row, two values that open it.

A share is a row of `relic_shares`, its token in a `secrets` row, and, unless it
follows the relic, a copy named by the relic and the copy's own digest,
`<id>.<digest>.shared.html`. A visitor is only ever served the copy whose digest
the row has, so no crash, save or restore can put other content behind a link.
The two keys of a link are apart because the page can read its own address: it
learns the one its document is loaded with, and never the one people open.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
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

from istota.credentials import store as credential_store
from istota.db import database_present, get_db
from istota.lib.atomic_write import write_bytes_atomic
from istota.lib.tokens import hash_token, new_token
from istota.sandbox.confined import open_dir, open_regular
from istota.webui.auth import current_epoch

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

MAX_DEVICES = 10
#: As long as the cookie, renewed by use.
DEVICE_DAYS = 400
_LAST_USED_SECONDS = 60

#: The lengths a share can be given; None is until its owner stops it.
SHARE_DAYS = (7, 30, None)
#: Of the `secrets` rows with the tokens, keyed by share id. Registered nowhere
#: else, which is what keeps them out of the credentials a user or a task has.
SHARE_SERVICE = "relic_share"

_ID = re.compile(r"[0-9a-f]{16}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PAGE_FILE = re.compile(r"([0-9a-f]{16})\.html")
_COPY_FILE = re.compile(r"([0-9a-f]{16})\.[0-9a-f]{64}\.shared\.html")
# What `write_bytes_atomic` leaves behind when the process dies before its rename.
_STAGING_FILE = re.compile(r"\.[0-9a-f]{16}(?:\.[0-9a-f]{64}\.shared)?\.html\..+")

_COLUMNS = "id, user_id, slug, title, source_path, size, digest, data_version, created_at, updated_at"


class RelicError(ValueError):
    """A refusal with a fixed ``reason``: ``bad_name``, ``not_utf8``, ``too_large``, ``too_many``,
    ``too_many_devices``, ``not_found``, ``missing``, ``changed`` or ``no_key``."""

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
    #: Raised by each change to the saved data. Compare it with "not equal" alone:
    #: a restored database can have a lower one.
    data_version: int
    created_at: str
    updated_at: str
    #: The row is there and the file is not, as after a database restore.
    missing: bool


@dataclass(frozen=True)
class Device:
    id: int
    relic_id: str
    user_id: str
    label: str
    created_at: str
    last_used_at: str | None
    #: What this browser's home-screen icon opens with; empty in a list.
    launch_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class Share:
    #: Public, and says nothing of the relic: a visitor's browser files its entries under it.
    id: str
    relic_id: str
    user_id: str
    title: str
    #: Serves each later version too, rather than the copy.
    follows: bool
    #: Of the version that was shared.
    digest: str
    expires_at: str | None
    created_at: str
    #: What it would serve is not on disk, so it is refused.
    missing: bool


@dataclass(frozen=True)
class DataChange:
    """What one page changed in its saved data: ``clear`` first, then the keys."""

    set: Mapping[str, str] = field(default_factory=dict)
    remove: tuple[str, ...] = ()
    clear: bool = False


@dataclass(frozen=True)
class Merged:
    """`Relic.data_version` on both sides of one merge, equal when it changed nothing."""

    before: int
    after: int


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


def _copy_name(relic_id: str, digest: str) -> str:
    return f"{relic_id}.{digest}.shared.html"


def _has_file(db_path: Path | str, name: str) -> bool:
    try:
        return stat.S_ISREG(os.lstat(relics_dir(db_path) / name).st_mode)
    except OSError:
        return False


def _relic(db_path: Path | str, row: sqlite3.Row) -> Relic:
    return Relic(**dict(row), missing=not _has_file(db_path, _file_name(row["id"])))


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
    return _read(db_path, _file_name(relic_id)) if valid_id(relic_id) else None


def _read(db_path: Path, name: str) -> bytes | None:
    fd = open_regular(relics_dir(db_path), (name,))
    if fd is None:
        return None
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


def document_digest(db_path: Path, relic_id: str) -> str | None:
    """The digest of the relic's own bytes, which the row's can be behind after a crash."""
    content = read_document(db_path, relic_id)
    return None if content is None else hashlib.sha256(content).hexdigest()


def remove(db_path: Path, user_id: str, relic_id: str) -> bool:
    """Delete the relic with its saved data, devices, share and files. False when it is not the user's."""
    with get_db(db_path) as conn:
        gone = conn.execute(
            "DELETE FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).rowcount == 1
        if gone:
            conn.execute("DELETE FROM relic_devices WHERE relic_id = ?", (relic_id,))
            end_shares(conn, "relic_id = ?", (relic_id,))
    if gone:
        delete_files(db_path, relic_id)
    return gone


def delete_files(db_path: Path | str, relic_id: str) -> None:
    """Delete what is on disk for a relic whose row is gone."""
    if not valid_id(relic_id):
        return
    folder = relics_dir(db_path)
    for path in (folder / _file_name(relic_id), *folder.glob(f"{relic_id}.*.shared.html")):
        path.unlink(missing_ok=True)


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


def merge_data(db_path: Path, user_id: str, relic_id: str, change: DataChange) -> Merged | None:
    """Apply one page's change, key by key. None when the relic is not the user's."""
    with get_db(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT data, data_version FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
        ).fetchone()
        if row is None:
            return None
        former, before = json.loads(row["data"]), row["data_version"]
        data = merged(former, change)
        if data == former:
            return Merged(before, before)
        conn.execute(
            "UPDATE relics SET data = ?, data_version = ? WHERE id = ?", (json.dumps(data), before + 1, relic_id),
        )
        return Merged(before, before + 1)


# --- devices -----------------------------------------------------------------


def launch_key(cookie: str) -> str:
    """The key the home-screen icon of the browser holding ``cookie`` opens with."""
    made = hmac.new(cookie.encode("utf-8"), b"istota relic launch key", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(made).rstrip(b"=").decode("ascii")


def _device(row: sqlite3.Row, launch_key: str = "") -> Device:
    return Device(id=row["id"], relic_id=row["relic_id"], user_id=row["user_id"], label=row["label"],
                  created_at=row["created_at"], last_used_at=row["last_used_at"], launch_key=launch_key)


_IN_USE = f"COALESCE(d.last_used_at, d.created_at) > datetime('now', '-{DEVICE_DAYS} days')"


def _live(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    return row["epoch"] == current_epoch(conn, row["user_id"])


def allow_device(conn: sqlite3.Connection, user_id: str, relic_id: str, label: str) -> str:
    """Let one browser open the relic and return the value of its cookie, which is not stored.

    In the caller's ``BEGIN IMMEDIATE``, so a link is spent and its device made
    together. Raises `RelicError` ``not_found`` or ``too_many_devices``. A
    device that has ended is taken out and does not count.
    """
    if not conn.in_transaction:
        raise ValueError("allow_device requires the caller's write transaction")
    epoch = current_epoch(conn, user_id)
    if epoch is None or conn.execute(
        "SELECT 1 FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
    ).fetchone() is None:
        raise RelicError("not_found")
    _forget_ended(conn, "d.relic_id = ?", (relic_id,))
    held = conn.execute("SELECT COUNT(*) FROM relic_devices WHERE relic_id = ?", (relic_id,)).fetchone()[0]
    if held >= MAX_DEVICES:
        raise RelicError("too_many_devices")
    cookie, cookie_hash, _tail = new_token()
    conn.execute(
        "INSERT INTO relic_devices (relic_id, user_id, cookie_hash, launch_hash, label, epoch) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (relic_id, user_id, cookie_hash, hash_token(launch_key(cookie)), label, epoch),
    )
    return cookie


def device_for_cookie(db_path: Path, relic_id: str, cookie: str) -> Device | None:
    """The live device of this relic whose browser sent ``cookie``, or None."""
    return _find_device(db_path, relic_id, cookie, ("cookie_hash", "launch_hash"))


def device_for_launch_key(db_path: Path, relic_id: str, key: str) -> Device | None:
    """The live device of this relic whose icon opens with ``key``, or None."""
    return _find_device(db_path, relic_id, key, ("launch_hash",))


def _find_device(db_path: Path, relic_id: str, value: str, columns: tuple[str, ...]) -> Device | None:
    if not 0 < len(value) <= 256:
        return None
    digest = hash_token(value)
    with get_db(db_path, busy_timeout_ms=2000) as conn:
        row = conn.execute(
            "SELECT d.* FROM relic_devices d JOIN relics r ON r.id = d.relic_id AND r.user_id = d.user_id "
            f"WHERE d.relic_id = ? AND ({' OR '.join(f'd.{column} = ?' for column in columns)}) AND {_IN_USE}",
            (relic_id, *[digest] * len(columns)),
        ).fetchone()
        if row is None or not _live(conn, row):
            return None
        try:
            conn.execute(
                "UPDATE relic_devices SET last_used_at = datetime('now') WHERE id = ? AND "
                "(last_used_at IS NULL OR last_used_at <= datetime('now', ?))",
                (row["id"], f"-{_LAST_USED_SECONDS} seconds"),
            )
        except sqlite3.OperationalError as exc:
            logger.debug("a relic device's last use was not recorded: %s", exc)
    return _device(row, value if row["launch_hash"] == digest else launch_key(value))


def list_devices(db_path: Path, user_id: str, relic_id: str) -> list[Device]:
    """The browsers that may open the relic, the last allowed first."""
    with get_db(db_path) as conn:
        rows = conn.execute(
            f"SELECT d.* FROM relic_devices d WHERE d.relic_id = ? AND d.user_id = ? AND {_IN_USE} "
            "ORDER BY d.id DESC", (relic_id, user_id),
        ).fetchall()
        return [_device(row) for row in rows if _live(conn, row)]


def remove_device(db_path: Path, user_id: str, relic_id: str, device_id: int) -> bool:
    """Shut one browser out. False when it is not one of this user's relic."""
    with get_db(db_path) as conn:
        return conn.execute(
            "DELETE FROM relic_devices WHERE id = ? AND relic_id = ? AND user_id = ?",
            (device_id, relic_id, user_id),
        ).rowcount == 1


def _forget_ended(conn: sqlite3.Connection, where: str = "1", params: tuple = ()) -> int:
    """Delete the devices nothing can open with again: unused too long, or from before a sign-out everywhere."""
    ended = [
        row["id"] for row in conn.execute(
            f"SELECT d.*, {_IN_USE} AS in_use FROM relic_devices d WHERE {where}", params,
        ).fetchall()
        if not row["in_use"] or not _live(conn, row)
    ]
    conn.executemany("DELETE FROM relic_devices WHERE id = ?", [(device_id,) for device_id in ended])
    return len(ended)


# --- shares ------------------------------------------------------------------


_SHARE_LIVE = "(s.expires_at IS NULL OR s.expires_at > datetime('now'))"
_SHARE_ROWS = (
    "SELECT s.*, r.title AS live_title FROM relic_shares s "
    f"JOIN relics r ON r.id = s.relic_id AND r.user_id = s.user_id WHERE {_SHARE_LIVE}"
)


def frame_key(token: str) -> str:
    """What the document of the link ``token`` is loaded with."""
    made = hmac.new(token.encode("utf-8"), b"istota relic share document", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(made).rstrip(b"=").decode("ascii")


def _share(db_path: Path, row: sqlite3.Row) -> Share:
    follows = bool(row["follows"])
    name = _file_name(row["relic_id"]) if follows else _copy_name(row["relic_id"], row["digest"])
    return Share(
        id=row["id"], relic_id=row["relic_id"], user_id=row["user_id"],
        title=row["live_title"] if follows else row["title"], follows=follows, digest=row["digest"],
        expires_at=row["expires_at"], created_at=row["created_at"], missing=not _has_file(db_path, name),
    )


def share(
    conn: sqlite3.Connection, db_path: Path, user_id: str, relic_id: str, *,
    digest: str, follows: bool, days: int | None, via: str,
) -> tuple[Share, str]:
    """Share the version a person was shown, and return the share with its token.

    ``digest`` is of the bytes they saw, and the file's own bytes are held to it.
    A relic already shared keeps its link. In the caller's ``BEGIN IMMEDIATE``,
    so a one-use link is spent and its share made together; call
    `drop_old_copies` after the commit. Raises `RelicError` ``not_found``,
    ``missing``, ``changed`` or ``no_key``.
    """
    if not conn.in_transaction:
        raise ValueError("share requires the caller's write transaction")
    if type(days) not in (int, type(None)) or days not in SHARE_DAYS:
        raise ValueError("a share lasts 7 days, 30 days or until it is stopped")
    relic = conn.execute(
        "SELECT title FROM relics WHERE id = ? AND user_id = ?", (relic_id, user_id),
    ).fetchone()
    if relic is None:
        raise RelicError("not_found")
    content = read_document(db_path, relic_id)
    if content is None:
        raise RelicError("missing")
    if hashlib.sha256(content).hexdigest() != digest:
        raise RelicError("changed")
    if not credential_store.secret_key_available():
        raise RelicError("no_key")

    def held() -> sqlite3.Row | None:
        return conn.execute(f"{_SHARE_ROWS} AND s.relic_id = ?", (relic_id,)).fetchone()

    current = held()
    token = None if current is None else _token(conn, _share(db_path, current))
    if token is None:
        end_shares(conn, "relic_id = ?", (relic_id,))
        token, token_hash, _tail = new_token()
        share_id = secrets.token_hex(8)
        conn.execute(
            "INSERT INTO relic_shares (id, relic_id, user_id, token_hash, frame_hash, title, follows, digest, "
            "created_via) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (share_id, relic_id, user_id, token_hash, hash_token(frame_key(token)), relic["title"], follows,
             digest, via),
        )
        credential_store.set_secret(None, user_id, SHARE_SERVICE, share_id, token, connection=conn)
    conn.execute(
        "UPDATE relic_shares SET title = ?, follows = ?, digest = ?, "
        "expires_at = CASE WHEN ? IS NULL THEN NULL ELSE datetime('now', '+' || ? || ' days') END "
        "WHERE relic_id = ?",
        (relic["title"], follows, digest, days, days, relic_id),
    )
    if not follows:
        write_bytes_atomic(relics_dir(db_path) / _copy_name(relic_id, digest), content, mode=0o600, fsync=True)
    return _share(db_path, held()), token


def drop_old_copies(db_path: Path, relic_id: str) -> None:
    """Delete the copies of a relic that no share serves any more."""
    if not valid_id(relic_id):
        return
    with get_db(db_path) as conn:
        # The write lock, since a share writes its copy before its row is visible.
        conn.execute("BEGIN IMMEDIATE")
        served = _served_copies(conn)
        for path in relics_dir(db_path).glob(f"{relic_id}.*.shared.html"):
            if path.name not in served:
                path.unlink(missing_ok=True)


def _served_copies(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT relic_id, digest FROM relic_shares WHERE NOT follows")
    return {_copy_name(row["relic_id"], row["digest"]) for row in rows}


def unshare(db_path: Path, user_id: str, relic_id: str) -> bool:
    """End the relic's link for good. False when the user has none for it."""
    with get_db(db_path) as conn:
        ended = end_shares(conn, "relic_id = ? AND user_id = ?", (relic_id, user_id))
    if ended:
        drop_old_copies(db_path, relic_id)
    return bool(ended)


def end_shares(conn: sqlite3.Connection, where: str, params: tuple = ()) -> list[str]:
    """Delete the shares ``where`` finds, with their tokens. Returns whose copies are to go."""
    rows = conn.execute(f"SELECT id, relic_id, user_id FROM relic_shares WHERE {where}", params).fetchall()
    for row in rows:
        credential_store.delete_secret(None, row["user_id"], SHARE_SERVICE, row["id"], connection=conn)
        conn.execute("DELETE FROM relic_shares WHERE id = ?", (row["id"],))
    return [row["relic_id"] for row in rows]


def share_of(db_path: Path, user_id: str, relic_id: str) -> Share | None:
    """The relic's share, for its owner."""
    with get_db(db_path) as conn:
        row = conn.execute(f"{_SHARE_ROWS} AND s.relic_id = ? AND s.user_id = ?", (relic_id, user_id)).fetchone()
    return None if row is None else _share(db_path, row)


def share_token(db_path: Path, share: Share) -> str | None:
    """The token of a share, for its owner to copy again. None when it cannot be read."""
    with get_db(db_path) as conn:
        return _token(conn, share)


def share_tokens(db_path: Path, user_id: str) -> dict[str, str]:
    """The token of each of the user's shares by the share's id, for a program that has no key to read one."""
    with get_db(db_path) as conn:
        rows = conn.execute(f"{_SHARE_ROWS} AND s.user_id = ?", (user_id,)).fetchall()
        found = {row["id"]: _token(conn, _share(db_path, row)) for row in rows}
    return {share_id: token for share_id, token in found.items() if token}


def _token(conn: sqlite3.Connection, share: Share) -> str | None:
    return credential_store.get_secret(None, share.user_id, SHARE_SERVICE, share.id, connection=conn, touch=False)


def share_for_token(db_path: Path, token: str) -> Share | None:
    """The share a visitor's link opens, or None for one that never was or has ended."""
    return _find_share(db_path, "token_hash", token)


def share_for_frame(db_path: Path, key: str) -> Share | None:
    """The share whose document is loaded with ``key``, or None."""
    return _find_share(db_path, "frame_hash", key)


def _find_share(db_path: Path, column: str, value: str) -> Share | None:
    if not _TOKEN.fullmatch(value):
        return None
    with get_db(db_path, busy_timeout_ms=2000) as conn:
        row = conn.execute(f"{_SHARE_ROWS} AND s.{column} = ?", (hash_token(value),)).fetchone()
        if row is None or current_epoch(conn, row["user_id"]) is None:
            return None
    return _share(db_path, row)


def shared_document(db_path: Path, share: Share) -> bytes | None:
    """The HTML a visitor gets, or None. A copy that is lost or altered is refused, never the live page instead."""
    if share.follows:
        return read_document(db_path, share.relic_id)
    content = _read(db_path, _copy_name(share.relic_id, share.digest))
    if content is None or hashlib.sha256(content).hexdigest() != share.digest:
        return None
    return content


# --- upkeep ------------------------------------------------------------------


def reconcile(db_path: Path) -> Reconciled:
    """Bring the files and the rows back into step after a crash or a restore.

    A file no row names is deleted once it is `ORPHAN_SECONDS` old, a row whose
    file holds something else gets the file's size and digest, and a row whose
    file is missing stays, for its owner to save again. A device or a share that
    has ended, or whose relic is gone, is deleted, a share with its token and copy.
    """
    if not database_present(db_path):
        return Reconciled()
    with get_db(db_path) as conn:
        conn.execute("DELETE FROM relic_devices WHERE relic_id NOT IN (SELECT id FROM relics)")
        _forget_ended(conn)
        ended = end_shares(
            conn, "(expires_at IS NOT NULL AND expires_at <= datetime('now')) OR NOT EXISTS "
            "(SELECT 1 FROM relics r WHERE r.id = relic_shares.relic_id AND r.user_id = relic_shares.user_id)",
        )
        conn.execute("DELETE FROM secrets WHERE service = ? AND key NOT IN (SELECT id FROM relic_shares)",
                     (SHARE_SERVICE,))
    for relic_id in ended:
        drop_old_copies(db_path, relic_id)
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
        served = _served_copies(conn)
    removed = 0
    for name in names:
        page = _PAGE_FILE.fullmatch(name)
        orphan = page[1] not in digests if page else _COPY_FILE.fullmatch(name) and name not in served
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
