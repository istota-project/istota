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
- `files/`: `Users/<id>/` from the workspace, and the folders of the private
  and web rooms the removal deleted (`Channels/<token>/`).
- `modules/`: the per-user module databases (`{module_db_root}/<id>/`).
- `manifest.json`: whose archive it is, what each step did, and
  `completed_at` once every step finished.

The browser profile is on the browser's own volume, which this process does
not mount: the browser API moves it to `removed/<archive name>/profile` there.

Derived data is deleted rather than archived: the memory search index is
rebuilt from what the archive holds, and the task temp directories hold copies
and working files. So are the transcripts that traffic findings kept. A relic's HTML file is deleted too, since its source is in `files/`
and its row, saved data included, in `rows.db`. Held outbound mail is discarded before it is archived. The user's private SMS, WhatsApp and email rooms, and the web
rooms nobody else was ever in (#1373), are archived and then deleted; for the
private ones that leaves their derived alias a tombstone.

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
import stat
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from istota.lib.atomic_write import write_text_atomic
from istota.lib.sqlite_util import add_columns, connect_read_only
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
    #: Web rooms this run kept because it cannot be told who was in them.
    unknown_rooms: list[str] = field(default_factory=list)


@dataclass
class RemovalReport:
    user_id: str
    archive: Path
    profile_removed: bool
    complete: bool
    #: False when there was nothing under the id and no archive to continue:
    #: no such user, and nothing was written (#1372).
    found: bool = True
    done: list[str] = field(default_factory=list)
    #: What was deleted outside the database without a copy.
    deleted: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    #: What stays on purpose and the operator should know of. Never a failure.
    kept: list[str] = field(default_factory=list)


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
        with closing(connect_read_only(rows)) as aconn:
            archived = aconn.execute(
                "SELECT 1 FROM user_profiles WHERE user_id = ? LIMIT 1", (user_id,),
            ).fetchone()
    except sqlite3.Error:
        return False
    if not archived:
        return False
    try:
        with closing(connect_read_only(db_path)) as live:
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
    write_text_atomic(
        archive.path / MANIFEST_FILE, json.dumps(manifest, indent=2, sort_keys=True),
        mode=0o600, fsync=True,
    )


def ensure(archive: Archive) -> None:
    """Make the archive's directory and manifest if they are not there yet."""
    root = archive.path.parent
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    try:
        archive.path.mkdir(mode=0o700)
    except FileExistsError:
        # lstat: a link at the archive's name is not a directory.
        if not stat.S_ISDIR(os.lstat(archive.path).st_mode):
            raise
    os.chmod(archive.path, 0o700)
    if _read_manifest(archive.path) is None:
        _write_manifest(archive, {
            "user_id": archive.user_id, "created_at": _now(), "completed_at": None, "steps": {},
        })


def note(archive: Archive, step: str, value: object) -> None:
    """Record what ``step`` did in the manifest."""
    ensure(archive)
    manifest = _read_manifest(archive.path) or {}
    manifest.setdefault("steps", {})[step] = value
    _write_manifest(archive, manifest)


def recorded(archive: Archive) -> dict:
    """What the steps so far recorded in the manifest."""
    return (_read_manifest(archive.path) or {}).get("steps", {})


def note_counts(archive: Archive, step: str, counts: dict) -> None:
    """Add ``counts`` to what ``step`` recorded, so a resumed archive's manifest
    counts every run."""
    counts = {key: value for key, value in counts.items() if value}
    if not counts:
        return
    total = dict(recorded(archive).get(step) or {})
    for key, value in counts.items():
        total[key] = total.get(key, 0) + value
    note(archive, step, total)


def mark_complete(archive: Archive) -> None:
    ensure(archive)
    manifest = _read_manifest(archive.path) or {}
    manifest["completed_at"] = _now()
    _write_manifest(archive, manifest)


# --- rows -------------------------------------------------------------------


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def archive_rows(
    conn: sqlite3.Connection, archive: Archive, table: str, where: str, params: Iterable = (),
    *, delete: bool = True,
) -> int:
    """Move the rows of ``table`` matching ``where`` into the archive.

    In the caller's write transaction on ``conn``: the rows are copied into
    `rows.db` and committed there, checked, and then deleted on ``conn``,
    which the caller commits. ``delete=False`` copies only, for rows a
    module's own delete removes next (a room's) or that stay rewritten.
    ``table`` and ``where`` are the caller's SQL, never input. Returns the
    number of rows copied.
    """
    if not conn.in_transaction:
        raise ValueError("archive_rows requires the caller's write transaction")
    cursor = conn.execute(f"SELECT rowid AS _rowid, * FROM {table} WHERE {where}", tuple(params))
    columns = [d[0] for d in cursor.description]
    rows = [tuple(row) for row in cursor.fetchall()]
    if not rows:
        return 0
    ensure(archive)
    target = archive.path / ROWS_FILE
    aconn = sqlite3.connect(target, isolation_level=None)
    try:
        os.chmod(target, 0o600)
        aconn.execute("PRAGMA synchronous = FULL")
        aconn.execute("BEGIN IMMEDIATE")
        quoted = [_quote(c) for c in columns]
        aconn.execute(f"CREATE TABLE IF NOT EXISTS {_quote(table)} ({', '.join(quoted)})")
        present = {r[1] for r in aconn.execute(f"PRAGMA table_info({_quote(table)})")}
        add_columns(aconn, _quote(table), {_quote(c): "" for c in columns if c not in present})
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
    if not delete:
        return len(rows)
    rowids = [row[0] for row in rows]
    for start in range(0, len(rowids), 500):
        batch = rowids[start:start + 500]
        conn.execute(
            f"DELETE FROM {table} WHERE rowid IN ({', '.join('?' for _ in batch)})", batch,
        )
    return len(rows)


def archive_memory(conn: sqlite3.Connection, archive: Archive, user_id: str) -> dict:
    """The user's memory (#1196): the index deleted, the rest archived.

    A turn a room reads too belongs to the room and stays with it, though it
    counts as deleted here: the user no longer reads it.
    """
    from istota.memory.search import release_chunk_ids

    chunk_ids = [r[0] for r in conn.execute(
        "SELECT id FROM memory_chunks WHERE user_id = ?", (user_id,))]
    release_chunk_ids(conn, user_id, chunk_ids)
    moved = {"memory_chunks_deleted": len(chunk_ids)}
    for table in ("knowledge_facts", "knowledge_facts_audit", "sleep_cycle_state"):
        moved[table] = archive_rows(conn, archive, table, "user_id = ?", (user_id,))
    moved["istota_kv"] = archive_rows(
        conn, archive, "istota_kv",
        "user_id = ? AND namespace IN ('_memory_audit', '_memory_curation')", (user_id,),
    )
    return moved


#: Small per-user state, keyed on the user id alone (#1252).
PERSONAL_TABLES = (
    "trusted_email_senders",
    "email_sender_flags",
    "email_thread_grants",
    "email_own_sends",
    "mail_job_sends",
    "workspace_pins",
    "reading_prefs",
    "group_briefing_preferences",
    "group_briefing_group_preferences",
    "heartbeat_state",
    "reminder_state",
    "briefing_state",
    "user_skills_fingerprint",
    "istota_file_tasks",
    "monarch_synced_transactions",
    "csv_imported_transactions",
    "wallet_purchases",
    "signup_emails",
    "signup_tags",
    "alias_messages",
    "sent_as",
    "email_aliases",
    "speech_gate_decisions",
    "draft_answer_decisions",
)

#: Rows the install still needs without the person, archived and then kept
#: under `db.REMOVED_USER`. The `processed_*` tables stop a message being
#: handled twice. `sent_sms` and `sent_whatsapp` stop a second send, take late
#: delivery receipts and count toward the monthly limit. `task_usage` is the
#: install's token and cost totals.
LEDGER_TABLES = (
    "processed_emails",
    "processed_sms",
    "processed_whatsapp",
    "sent_sms",
    "sent_whatsapp",
    "task_usage",
)

#: What a relay or a WhatsApp request still waits in.
_OPEN_REQUEST_SQL = "('held', 'queued', 'sending', 'uncertain')"


def close_open_exchanges(conn: sqlite3.Connection, user_id: str) -> None:
    """End what could still bring the user something, in the removal's transaction.

    Signup tags and mail aliases stop taking mail and location shares stop showing. A relay
    question is cancelled whichever side the user is on, through the relay's
    own close, so the other person's notice settles; so is each request of the
    user's still waiting to be sent.
    """
    from istota.credentials.user_removal import BY
    from istota.relay import relays

    conn.execute(
        "UPDATE signup_tags SET closed_at = datetime('now') WHERE user_id = ? AND closed_at IS NULL",
        (user_id,),
    )
    conn.execute(
        "UPDATE email_aliases SET status = 'revoked', revoked_at = datetime('now') "
        "WHERE user_id = ? AND status != 'revoked'", (user_id,),
    )
    conn.execute(
        "UPDATE location_share_grants SET closed_at = datetime('now'), close_reason = ?, "
        "state = CASE WHEN state = 'held' THEN 'cancelled' ELSE 'revoked' END "
        "WHERE owner_user_id = ? AND state IN ('held', 'active')", (BY, user_id),
    )
    for row in conn.execute(
        f"SELECT id FROM message_relays WHERE state IN {relays._OPEN_SQL} "
        "AND (asker_user_id = ? OR recipient_user_id = ?)", (user_id, user_id),
    ).fetchall():
        relays._close_relay(conn, row[0], state="cancelled", reason=BY)
    conn.execute(
        "UPDATE whatsapp_skill_requests SET state = 'cancelled', error_code = ?, "
        "closed_at = datetime('now'), updated_at = datetime('now') "
        f"WHERE requester_user_id = ? AND state IN {_OPEN_REQUEST_SQL}", (BY, user_id),
    )


def archive_relays(conn: sqlite3.Connection, archive: Archive, user_id: str) -> int:
    """Archive the user's relay questions and requests, and keep the other person's half.

    A relay is two people's: the asker still reads the question and the answer
    they were given, or are about to be, and the recipient the question they
    were asked, which a late reply is matched to. The row stays for them, with
    this user as `db.REMOVED_USER` and without what only this user's side
    needed: as the asker, the room to return an answer to, and an undelivered
    return; as the recipient, the number and room the question went to. A
    relay whose other person is gone too is removed, and so is every request
    no relay refers to. After `close_open_exchanges`. Returns the rows copied.
    """
    from istota import db

    gone = db.REMOVED_USER
    involved = "asker_user_id = ? OR recipient_user_id = ?"
    moved = archive_rows(conn, archive, "message_relays", involved, (user_id, user_id), delete=False)
    moved += archive_rows(
        conn, archive, "whatsapp_skill_requests",
        "requester_user_id = ? OR recipient_user_id = ?", (user_id, user_id), delete=False,
    )
    conn.execute(
        "DELETE FROM message_relays WHERE (asker_user_id = ? AND recipient_user_id = ?) "
        "OR (asker_user_id = ? AND recipient_user_id = ?)", (user_id, gone, gone, user_id),
    )
    conn.execute(
        "UPDATE message_relays SET asker_user_id = ?, origin = NULL, audience = NULL, "
        "asker_display = CASE WHEN asker_display = asker_user_id THEN 'a removed user' "
        "ELSE asker_display END, "
        "return_state = CASE WHEN return_state IN ('pending', 'sending', 'blocked', 'uncertain') "
        "THEN 'expired' ELSE return_state END WHERE asker_user_id = ?", (gone, user_id),
    )
    conn.execute(
        "UPDATE message_relays SET recipient_user_id = ?, recipient_task_id = NULL, "
        "binding_fingerprint = '', inbound_answer_id = NULL, question_message_id = NULL, "
        "question_talk_id = NULL, "
        "destination = json_object('label', json_extract(destination, '$.label')) "
        "WHERE recipient_user_id = ?", (gone, user_id),
    )
    conn.execute(
        "UPDATE whatsapp_skill_requests SET requester_user_id = ?, text = NULL, service_body = NULL, "
        "template_body = NULL, preview = NULL, origin = NULL, destination = NULL "
        "WHERE requester_user_id = ?", (gone, user_id),
    )
    conn.execute(
        "UPDATE whatsapp_skill_requests SET recipient_user_id = ?, binding_fingerprint = '' "
        "WHERE recipient_user_id = ?", (gone, user_id),
    )
    conn.execute(
        "DELETE FROM whatsapp_skill_requests WHERE requester_user_id = ? "
        "AND id NOT IN (SELECT request_id FROM message_relays)", (gone,),
    )
    moved += archive_rows(
        conn, archive, "relay_blocks", involved, (user_id, user_id),
    )
    moved += archive_rows(
        conn, archive, "relay_reply_candidates", "recipient_user_id = ?", (user_id,),
    )
    return moved


def archive_sent_mail(conn: sqlite3.Connection, archive: Archive, user_id: str) -> int:
    """Archive the user's sent mail, and keep each Message-ID as a removed account's.

    A reply that comes later is told from new mail by that id alone, and
    without it would belong to nobody and so to everybody. The room stays on
    the row while it exists, since a thread room finds its replies by it.
    """
    from istota import db

    moved = archive_rows(conn, archive, "sent_emails", "user_id = ?", (user_id,), delete=False)
    conn.execute(
        "UPDATE sent_emails SET user_id = ?, task_id = NULL, to_addr = '', subject = NULL, "
        "thread_id = NULL, in_reply_to = NULL, \"references\" = NULL, "
        "talk_delivery_token = NULL, origin_target = NULL WHERE user_id = ?",
        (db.REMOVED_MAIL_OWNER, user_id),
    )
    return moved


def archive_records(conn: sqlite3.Connection, archive: Archive, user_id: str) -> dict:
    """The user's records outside memory (#1252), in the removal's transaction.

    Held mail is discarded first (through `drafts.discard`, so its bell row
    and card settle), since a held send must not survive the person, and the
    rows are then archived with the rest. Every KV value is archived but the
    `_credential_grants` revision counters, which outlive a deletion on
    purpose (`credentials.user_removal`). Runs after the credentials, whose
    rows are deleted rather than archived.
    """
    from istota import db
    from istota.credentials.user_removal import BY
    from istota.mail import drafts
    from istota.workspace import recent

    for row in conn.execute(
        "SELECT id FROM outbound_drafts WHERE user_id = ? AND status = ?",
        (user_id, drafts.STATUS_PENDING),
    ).fetchall():
        drafts.discard(conn, row[0], by=BY)
    moved = {"outbound_drafts": archive_rows(conn, archive, "outbound_drafts", "user_id = ?", (user_id,))}
    moved["istota_kv"] = archive_rows(
        conn, archive, "istota_kv",
        "user_id = ? AND NOT (namespace = '_credential_grants' AND substr(key, 1, 9) = 'revision:')",
        (user_id,),
    )
    for table in PERSONAL_TABLES:
        moved[table] = archive_rows(conn, archive, table, "user_id = ?", (user_id,))
    moved["workspace_file_index_deleted"] = recent.forget_user(conn, user_id)
    # The id is replaced, so an account re-created under it owns none of them.
    # `processed_emails` stays while the mail does: it says the mail had an owner.
    for table in LEDGER_TABLES:
        moved[table] = archive_rows(conn, archive, table, "user_id = ?", (user_id,), delete=False)
        conn.execute(
            f"UPDATE {table} SET user_id = ? WHERE user_id = ?", (db.REMOVED_USER, user_id),
        )
    conn.execute(
        "UPDATE processed_emails SET released_by = ? WHERE released_by = ?", (db.REMOVED_USER, user_id))
    moved["sent_emails"] = archive_sent_mail(conn, archive, user_id)
    # What the drafts discarded above added is among them.
    moved["mail_log_entries"] = archive_rows(
        conn, archive, "mail_log_entries", "account_id = ?", (user_id,),
    )
    # Before the requests, which a share names. A card's position stays in the
    # message it went out with.
    moved["location_shares"] = archive_rows(
        conn, archive, "location_share_grants", "owner_user_id = ?", (user_id,),
    )
    moved["location_shares"] += archive_rows(
        conn, archive, "location_share_cards", "owner_user_id = ?", (user_id,),
    )
    # A card the user asked for shows somebody else's position: no copy of it.
    conn.execute(
        "UPDATE location_share_cards SET actor_user_id = ? WHERE actor_user_id = ?",
        (db.REMOVED_USER, user_id),
    )
    # A group's exclusions would keep a new account out of its briefing.
    conn.execute(
        "UPDATE group_briefing_configs SET excluded_user_ids_json = ("
        "SELECT json_group_array(value) FROM json_each(excluded_user_ids_json) WHERE value != ?) "
        "WHERE EXISTS (SELECT 1 FROM json_each(excluded_user_ids_json) WHERE value = ?)",
        (user_id, user_id),
    )
    moved["relays"] = archive_relays(conn, archive, user_id)
    moved["relics"] = archive_relics(conn, archive, user_id)
    # A participant row elsewhere records who is on that surface's roster. A
    # past one is the person's history and goes; a present one still counts
    # as a reader of the room until the surface says they left, so it stays,
    # as the non-user it now is (`participants.classify`'s guest).
    moved["room_participants"] = archive_rows(
        conn, archive, "room_participants",
        "user_id = ? AND surface != 'web' AND left_at IS NOT NULL", (user_id,),
    )
    present = "user_id = ? AND surface != 'web' AND left_at IS NULL"
    moved["room_participants"] += archive_rows(
        conn, archive, "room_participants", present, (user_id,), delete=False,
    )
    conn.execute(
        "UPDATE room_participants SET user_id = NULL, "
        "kind = CASE WHEN kind = 'principal' THEN 'guest' ELSE kind END WHERE " + present,
        (user_id,),
    )
    return moved


def archive_relics(conn: sqlite3.Connection, archive: Archive, user_id: str) -> int:
    """Archive the user's relics, saved data included, and note their ids.

    The browsers let in to them and the shares they have are deleted and not
    archived: they are ways in, and no foreign key takes them along. The user is
    also taken out of what others shared with them, which can end such a share.
    The files are named by id alone, so the ids are in the manifest before the
    commit for `_delete_relic_files` to find them, on a rerun too.
    """
    from istota.relics import store as relic_store

    ids = [row[0] for row in conn.execute("SELECT id FROM relics WHERE user_id = ?", (user_id,))]
    if ids:
        note(archive, "relic_ids", sorted(set(recorded(archive).get("relic_ids") or []) | set(ids)))
    conn.execute("DELETE FROM relic_devices WHERE user_id = ?", (user_id,))
    conn.executemany("DELETE FROM relic_devices WHERE relic_id = ?", [(relic_id,) for relic_id in ids])
    relic_store.end_shares(conn, "user_id = ?", (user_id,))
    for relic_id in ids:
        relic_store.end_shares(conn, "relic_id = ?", (relic_id,))
    unshared = relic_store.forget_reader(conn, user_id)
    if unshared:
        note(archive, "relic_shares_ended", sorted(set(recorded(archive).get("relic_shares_ended") or []) | set(unshared)))
    return archive_rows(conn, archive, "relics", "user_id = ?", (user_id,))


#: What a deleted room takes with it, archived first; `db._delete_room_rows`
#: then removes every one of them. ``{refs}`` is the room's tokens.
ROOM_TABLES = (
    ("task_logs", "task_id IN (SELECT id FROM tasks WHERE conversation_token IN ({refs}))"),
    ("task_steers", "task_id IN (SELECT id FROM tasks WHERE conversation_token IN ({refs}))"),
    ("tasks", "conversation_token IN ({refs})"),
    ("message_stars", "message_id IN (SELECT id FROM messages WHERE room_token IN ({refs}))"),
    ("messages", "room_token IN ({refs})"),
    ("message_deletions", "room_token IN ({refs})"),
    ("web_chat_messages", "token IN ({refs})"),
    ("web_chat_rooms", "token IN ({refs})"),
    ("channel_sleep_cycle_state", "conversation_token IN ({refs})"),
    ("room_bindings", "room_token IN ({refs})"),
    ("room_members", "room_token IN ({refs})"),
    ("room_participants", "room_token IN ({refs})"),
    ("room_policy", "room_token IN ({refs})"),
    ("room_read_state", "room_token IN ({refs})"),
    ("room_dismissals", "room_token IN ({refs})"),
    ("room_vetoes", "room_token IN ({refs})"),
    ("room_notices", "room_token IN ({refs})"),
    ("room_epochs", "room_token IN ({refs})"),
    ("rooms", "token IN ({refs})"),
)

#: The user's own state in a room, which `leave_every_room` deletes from a
#: busy one in the same transaction, before the rerun that archives the room.
_LEFT_WITH_THE_ROOM = {
    "message_stars", "room_members", "web_chat_rooms", "room_read_state", "room_dismissals",
}


def _archive_room(
    conn: sqlite3.Connection, archive: Archive, token: str, user_id: str,
) -> tuple[list[str] | None, list[int]]:
    """Archive one room whole and delete it, or leave it if it is busy.

    Its unfinished tasks are stopped either way. A room still holding a
    locked or running one is not deleted: that task's worker could no longer
    be told to stop once its row is gone. Returns the room's tokens, or None
    for a busy one, and the worker pids to signal after the commit.
    """
    from istota import db
    from istota.groups.rooms import stop_room_tasks

    refs = db.room_ref_tokens(conn, token, include_surface_refs=False)
    marks = ", ".join("?" for _ in refs)
    pids = stop_room_tasks(conn, token)
    busy = conn.execute(
        f"SELECT 1 FROM tasks WHERE conversation_token IN ({marks}) "
        "AND status IN ('locked', 'running') LIMIT 1", refs,
    ).fetchone() is not None
    for table, where in ROOM_TABLES:
        if not busy or table in _LEFT_WITH_THE_ROOM:
            archive_rows(conn, archive, table, where.format(refs=marks), refs, delete=False)
    if busy:
        return None, pids
    # The user's rows of the ledgers a room's delete leaves behind went in
    # `archive_records`; only the kept Message-IDs still name the room.
    # Another member's rows stay as they are.
    conn.execute(
        "UPDATE sent_emails SET conversation_token = NULL WHERE user_id = ? "
        f"AND conversation_token IN ({marks})", (db.REMOVED_MAIL_OWNER, *refs),
    )
    db._delete_room_rows(conn, token)
    return refs, pids


def archive_private_rooms(
    conn: sqlite3.Connection, archive: Archive, user_id: str,
) -> tuple[list[str], list[str], list[int]]:
    """Archive and delete the user's own SMS, WhatsApp and email rooms.

    Each is found by a ref derived from the user id, so an account
    re-created under it would text straight back into the old room. Deleting
    the room leaves its pre-room alias in `room_token_migration` as a
    tombstone, so the next first text mints an empty room (`db._delete_room_rows`,
    the web delete's body). Before `leave_every_room`, which would drop the
    membership these are found through.

    A busy room is named for a rerun (`_archive_room`). A room another member
    was added to before the web refused that is deleted too: it is this
    person's thread with the bot, and unbinding it is not enough, since the
    next mint resolves the alias.

    Returns the refs of the deleted rooms (for their folders), the tokens of
    the busy ones, and the worker pids to signal after the commit.
    """
    from istota import db
    from istota.transport.routing import PRIVATE_ROOM_SURFACES, private_phone_ref

    refs_out: list[str] = []
    busy: list[str] = []
    pids: list[int] = []
    for surface in PRIVATE_ROOM_SURFACES:
        ref = private_phone_ref(surface, user_id)
        token = db.resolve_room_token(conn, surface, ref) if ref else None
        if not token or db.get_room(conn, token) is None:
            continue
        refs, stopped = _archive_room(conn, archive, token, user_id)
        pids.extend(stopped)
        if refs is None:
            busy.append(token)
        else:
            refs_out.extend(refs)
    return refs_out, busy, pids


def archive_kept_switches(
    conn: sqlite3.Connection, archive: Archive, user_id: str,
) -> dict[str, int]:
    """Archive and drop the off switches that rooms the user deleted left
    behind (`db._keep_switch`, #1381, #1403).

    Only the host can switch an email thread on again, so nobody could once
    they are gone, and an account re-created under the id must not find them.
    Before `leave_every_room`, which clears the host they are found by.
    """
    moved = {table: 0 for table in (
        "room_bindings", "room_policy", "room_vetoes", "room_participants",
    )}
    tokens = [row[0] for row in conn.execute(
        "SELECT p.room_token FROM room_policy p JOIN room_bindings b "
        "ON b.room_token = p.room_token "
        "WHERE p.host_user_id = ? "
        "AND NOT EXISTS (SELECT 1 FROM rooms r WHERE r.token = p.room_token)", (user_id,),
    )]
    for token in tokens:
        for table in moved:
            moved[table] += archive_rows(conn, archive, table, "room_token = ?", (token,))
    return moved


#: Where a room records a user by id: the token column and the id column.
_ROOM_USERS = (
    ("room_members", "room_token", "user_id"),
    ("web_chat_rooms", "token", "user_id"),
    ("messages", "room_token", "author_user_id"),
    ("tasks", "conversation_token", "user_id"),
    ("web_chat_messages", "token", "user_id"),
    ("message_deletions", "room_token", "deleted_by"),
    ("room_policy", "room_token", "host_user_id"),
    ("room_read_state", "room_token", "user_id"),
    ("room_dismissals", "room_token", "user_id"),
    ("speech_gate_decisions", "room_token", "user_id"),
    ("location_share_grants", "room_token", "owner_user_id"),
)


def _somebody_else_was_in(conn: sqlite3.Connection, refs: list[str], user_id: str) -> bool | None:
    """Whether the room shows anybody but ``user_id``, now or ever.

    Wider than `db.room_was_ever_shared`, because its answer deletes a
    transcript: besides the roster and the participant history (whose rows are
    never deleted for web), any trace by another account counts. None when a
    turn's author cannot be told: a `user` row from another surface with no
    author, from before authors were recorded. A web row without one is the
    room owner's (`db.add_message`), since authors were recorded before a web
    room could hold a second member.
    """
    marks = ", ".join("?" for _ in refs)
    for table, token_column, column in _ROOM_USERS:
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE {token_column} IN ({marks}) "
            f"AND {column} NOT IN (?, '') LIMIT 1", (*refs, user_id),
        ).fetchone():
            return True
    if conn.execute(
        f"SELECT 1 FROM room_participants WHERE room_token IN ({marks}) "
        "AND kind != 'agent' AND user_id IS NOT ? LIMIT 1", (*refs, user_id),
    ).fetchone():
        return True
    for table in ("room_epochs", "room_vetoes"):
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE room_token IN ({marks}) AND person != ? LIMIT 1",
            (*refs, f"u:{user_id}"),
        ).fetchone():
            return True
    if conn.execute(
        f"SELECT 1 FROM messages WHERE room_token IN ({marks}) AND author_label IS NOT NULL LIMIT 1",
        refs,
    ).fetchone():
        return True
    if conn.execute(
        f"SELECT 1 FROM messages WHERE room_token IN ({marks}) AND role = 'user' "
        "AND author_user_id IS NULL AND author_participant_id IS NULL "
        "AND origin_surface != 'web' LIMIT 1", refs,
    ).fetchone():
        return None
    return False


def archive_own_web_rooms(
    conn: sqlite3.Connection, archive: Archive, user_id: str,
) -> tuple[list[str], list[str], list[int]]:
    """Archive and delete the web rooms nobody but the user was ever in (#1373).

    Such a room would otherwise stay with every message and its index chunks,
    open to nobody. Only a room the user made on the web qualifies, bound to
    no other surface and not group-owned, with no trace of anybody else
    (`_somebody_else_was_in`). Found by its creator rather than its roster,
    so a rerun still finds a busy one after `leave_every_room` has emptied
    it, and so are the rooms a removal by an earlier release left. After
    `archive_private_rooms`, and returns what it does. A room where the answer
    is unknown is kept and named in ``archive.unknown_rooms``.
    """
    from istota import db

    refs_out: list[str] = []
    busy: list[str] = []
    pids: list[int] = []
    for (token,) in conn.execute(
        "SELECT token FROM rooms WHERE user_id = ? AND origin = 'web' ORDER BY created_at, token",
        (user_id,),
    ).fetchall():
        if db.is_group_owned_room(db.get_room(conn, token)):
            continue
        refs = db.room_ref_tokens(conn, token, include_surface_refs=False)
        marks = ", ".join("?" for _ in refs)
        if conn.execute(
            f"SELECT 1 FROM room_bindings WHERE room_token IN ({marks}) AND surface != 'web' LIMIT 1",
            refs,
        ).fetchone():
            continue
        shared = _somebody_else_was_in(conn, refs, user_id)
        if shared is None:
            archive.unknown_rooms.append(token)
        if shared is not False:
            continue
        deleted, stopped = _archive_room(conn, archive, token, user_id)
        pids.extend(stopped)
        if deleted is None:
            busy.append(token)
        else:
            refs_out.extend(deleted)
            note_counts(archive, "web_rooms", {"archived": 1})
    return refs_out, busy, pids


#: An assignment's own tables, keyed on its id (`schema.sql`).
ASSIGNMENT_TABLES = (
    "assignment_items",
    "assignment_frozen",
    "assignment_wakes",
    "assignment_snapshots",
    "assignment_inbox",
    "assignment_actions",
    "assignment_attempts",
    "assignment_events",
)


def archive_assignments(conn: sqlite3.Connection, archive: Archive, user_id: str) -> int:
    """Abandon the user's live assignments, archive every one, and remove them (#1251).

    Abandoned through `lifecycle`, the one writer of the state, so a held
    activation closes with the task parked on it and the archived row reads
    `abandoned` with its event (the user's notices are already deleted, so
    settling them finds nothing); then the assignment and its own tables are archived and leave the live tables, so
    a re-created account lists none of them. Their wake tasks are the user's
    tasks, stopped and archived by `archive_tasks`.
    """
    from istota.assignments import lifecycle, store

    ids = [row[0] for row in conn.execute(
        "SELECT id FROM assignments WHERE user_id = ? ORDER BY id", (user_id,))]
    if not ids:
        return 0
    for assignment_id in ids:
        assignment = store.get_assignment(conn, assignment_id)
        if assignment is None or assignment.state in lifecycle.TERMINAL_STATES:
            continue
        lifecycle.cancel_held_activation(conn, assignment_id, reason="user_removed")
        lifecycle.abandon(conn, assignment_id, user_id=user_id, reason="account removed")
    marks = ", ".join("?" for _ in ids)
    for table in ASSIGNMENT_TABLES:
        archive_rows(conn, archive, table, f"assignment_id IN ({marks})", ids)
    return archive_rows(conn, archive, "assignments", "user_id = ?", (user_id,))


def archive_tasks(
    conn: sqlite3.Connection, archive: Archive, user_id: str,
) -> tuple[int, list[int], list[int]]:
    """Stop the user's unfinished tasks and archive their finished ones (#1251).

    A queued or parked task is cancelled outright, a claimed or running one
    is flagged (`groups.rooms.stop_user_tasks`, the path a removed group
    member's tasks take). Every task then in a final state is archived with
    its logs and steers and leaves the live table, with its event stream and
    grants, so the sleep cycle and every task listing find nothing of the
    previous person's under the id. A flagged task stays with its worker; a
    rerun of the removal archives it once it has stopped, so its id is
    returned among the busy ones, which keep the archive open. Returns the
    count archived, the busy task ids and the worker pids to signal after
    the commit.
    """
    from istota.groups.rooms import stop_user_tasks
    from istota.rooms import approval_records

    pids = stop_user_tasks(conn, user_id)
    final = "user_id = ? AND status IN ('completed', 'failed', 'cancelled')"
    ids = f"(SELECT id FROM tasks WHERE {final})"
    for table in ("task_logs", "task_steers"):
        archive_rows(conn, archive, table, f"task_id IN {ids}", (user_id,))
    for table in ("task_events", "credential_task_grants"):
        conn.execute(f"DELETE FROM {table} WHERE task_id IN {ids}", (user_id,))
    moved = archive_rows(conn, archive, "tasks", final, (user_id,))
    approval_records.disown(conn, user_id)
    busy = [row[0] for row in conn.execute(
        "SELECT id FROM tasks WHERE user_id = ? AND status IN ('locked', 'running') ORDER BY id",
        (user_id,),
    )]
    return moved, busy, pids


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
    ensure(archive)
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


def archive_databases(archive: Archive, source: Path, dest: str) -> str | None:
    """Move a directory of SQLite databases into the archive.

    One rename where the two share a filesystem, which carries each WAL file
    with its database. Otherwise each `*.db` goes through SQLite's backup
    API, a consistent copy of a live database that a file copy is not, is
    checked, and only then is the source removed; anything else in the
    directory is refused rather than lost.
    """
    if not os.path.lexists(source):
        return None
    ensure(archive)
    target = archive.path / dest
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.path.islink(source) or not os.path.isdir(source):
        raise OSError(errno.ENOTDIR, f"{source} is not a directory; left in place")
    if not os.path.lexists(target):
        try:
            os.rename(source, target)
            return f"{source} -> {target}"
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
    names = sorted(os.listdir(source))
    databases = [n for n in names if n.endswith(".db") and os.path.isfile(source / n)
                 and not os.path.islink(source / n)]
    sidecars = {f"{n}{suffix}" for n in databases for suffix in ("-wal", "-shm", "-journal")}
    stray = [n for n in names if n not in databases and n not in sidecars]
    if stray:
        raise OSError(errno.EIO, f"{source} holds more than databases ({', '.join(stray[:5])}); left in place")
    target.mkdir(mode=0o700, exist_ok=True)
    for name in databases:
        src = connect_read_only(source / name)
        dst = sqlite3.connect(target / name)
        try:
            src.backup(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError(f"the copy of {name} failed its check")
        finally:
            src.close()
            dst.close()
        os.chmod(target / name, 0o600)
    shutil.rmtree(source)
    return f"{source} -> {target} (backed up {len(databases)} databases)"


def _workspace_problem(config: "Config") -> str | None:
    """Why the workspace cannot be trusted to show what is there, or None.

    An rclone mount that is down, or a host folder that went away, leaves an
    empty stand-in where nothing reads as "nothing to archive" and the files
    come back with the mount. The rule `db_backup` and the persona sync use.
    """
    from istota.storage import workspace_mount_problem

    problem = workspace_mount_problem(config)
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


def _delete_temp_dirs(config: "Config", archive: Archive, user_id: str,
                      report: RemovalReport) -> None:
    """Delete the user's task temp directories, which a new account's tasks would bind.

    `{temp_dir}/<id>` and the user's directory under each daemon-owned root
    there. Nothing a link names is touched, and `rmtree` follows none inside.
    Only once the removal found something of the user's, because a mistyped id
    may name another directory in `temp_dir`.
    """
    from istota.executor import _DAEMON_TEMP_ROOTS

    if user_id.casefold() in {name.casefold() for name in _DAEMON_TEMP_ROOTS}:
        report.problems.append(f"temp files were left in place: {user_id} names one of Istota's own directories")
        return
    base = Path(config.temp_dir).resolve()
    for root in (base, *(base / name for name in _DAEMON_TEMP_ROOTS)):
        path = root / user_id
        if not os.path.lexists(path):
            continue
        if root.is_symlink() or scoped_user_dir(root, user_id) is None:
            report.problems.append(f"{path} was left in place: it is not a directory of this user's own")
            continue
        try:
            shutil.rmtree(path)
        except OSError as exc:
            report.problems.append(f"{path} was not deleted: {exc}")
            continue
        report.deleted.append(f"temp files: {path}")


def _delete_kept_transcripts(config: "Config", user_id: str, report: RemovalReport) -> None:
    """Delete the copies that traffic findings kept. `delete_profile` took their rows."""
    from istota.outbound import evidence

    try:
        if evidence.delete_user(config, user_id):
            report.deleted.append("transcripts kept for traffic findings")
    except OSError as exc:
        report.problems.append(
            f"transcripts kept for traffic findings were not deleted: {type(exc).__name__}")


def _archive_module_databases(config: "Config", archive: Archive, user_id: str,
                              report: RemovalReport) -> None:
    try:
        source = scoped_user_dir(config.module_db_root(), user_id)
    except ValueError as exc:
        report.problems.append(f"module databases were left in place: {exc}")
        return
    if source is None:
        return
    try:
        moved = archive_databases(archive, source, f"{MODULES_DIR}/{user_id}")
    except (OSError, sqlite3.Error) as exc:
        report.problems.append(f"module databases were left in place: {exc}")
        return
    if moved:
        note(archive, "modules", moved)
        report.done.append(f"modules: {moved}")


def _archive_room_folders(config: "Config", archive: Archive, refs: list[str],
                          report: RemovalReport) -> None:
    """The `Channels/<token>/` folders of the rooms the removal deleted.

    The refs are in the manifest before the commit, so a run that rolled back
    left some of rooms that still exist; a live room keeps its folder.
    """
    from istota import db

    if refs:
        with closing(connect_read_only(config.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            refs = [ref for ref in refs if db.get_room(
                conn, db._canonical_room_token(conn, ref, cross_surface=False)) is None]
    if not refs or config.workspace_path is None:
        return
    problem = _workspace_problem(config)
    if problem:
        report.problems.append(f"{problem}; the deleted rooms' folders were left in place")
        return
    for ref in refs:
        source = scoped_user_dir(Path(config.workspace_path) / "Channels", ref)
        if source is None:
            continue
        try:
            moved = archive_tree(archive, source, f"{FILES_DIR}/Channels/{ref}")
        except OSError as exc:
            report.problems.append(f"Channels/{ref} was left in place: {exc}")
            continue
        if moved:
            report.done.append(f"room folder: {moved}")


def _delete_relic_files(config: "Config", archive: Archive, report: RemovalReport) -> None:
    """Delete the HTML files of the relics the removal archived, and the copies of the shares it ended.

    An id with a live row is one a rolled-back run noted, and keeps its file.
    """
    from istota.relics import store

    for relic_id in recorded(archive).get("relic_shares_ended") or []:
        try:
            store.drop_old_copies(config.db_path, relic_id)
        except OSError as exc:
            report.problems.append(f"the shared copy of relic {relic_id} was not deleted: {exc}")
    ids = recorded(archive).get("relic_ids") or []
    if not ids:
        return
    with closing(connect_read_only(config.db_path)) as conn:
        live = {row[0] for row in conn.execute("SELECT id FROM relics")}
    deleted = 0
    for relic_id in ids:
        if relic_id in live:
            continue
        try:
            store.delete_files(config.db_path, relic_id)
        except OSError as exc:
            report.problems.append(f"the file of relic {relic_id} was not deleted: {exc}")
            continue
        deleted += 1
    if deleted:
        report.deleted.append(f"relics: {deleted}")


def _archive_browser_profile(config: "Config", archive: Archive, user_id: str,
                             report: RemovalReport) -> None:
    """Ask the browser to move the user's Chrome profile into its own archive (#1253).

    The profile is on the browser's volume, which this process does not
    mount, and holds every site the user signed in to. The browser API closes
    the user's sessions, stops their Chrome and renames the profile to
    `removed/<archive name>/profile` on that volume, a path no user id can
    name. An unreachable browser leaves the archive open: the profile is
    still there, and a rerun asks again.
    """
    if not config.browser.enabled:
        report.done.append(
            "browser profile: not checked, the browser is not enabled; a profile left "
            "from when it was is still on its volume"
        )
        return
    import httpx

    from istota.browser import admission

    try:
        response = admission.browser_request(
            "delete", f"{config.browser.api_url.rstrip('/')}/state",
            db_path=config.db_path, headers={"X-Istota-User": user_id},
            json={"all": True, "profile": True, "force": True, "archive": archive.path.name},
            timeout=120,
        )
        payload = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError, TimeoutError, RuntimeError) as exc:
        report.problems.append(
            f"the browser profile was not archived (the browser API did not answer: {type(exc).__name__})"
        )
        return
    if not isinstance(payload, dict) or payload.get("status") != "ok" or "profile_archived" not in payload:
        report.problems.append(
            f"the browser profile was not archived (the browser API answered {response.status_code})"
        )
        return
    if payload["profile_archived"]:
        where = f"the browser's volume, {payload.get('archive')}"
        note(archive, "browser_profile", where)
        report.done.append(f"browser profile: {where}")


def _note_shared_addresses(config: "Config", report: RemovalReport) -> None:
    """The geocode caches have no user column, so nobody's rows can be picked out."""
    from istota import db

    try:
        with closing(connect_read_only(config.db_path)) as conn:
            if not db.has_cached_geocodes(conn):
                return
    except sqlite3.Error as exc:
        # The removal itself is done; a remark must not end it unreported.
        report.kept.append(f"looked-up addresses, if there are any: not checked ({exc})")
        return
    days = config.scheduler.location_ping_retention_days
    until = (
        f"each is deleted {days} days after it was looked up"
        if days > 0 else "nothing deletes them"
    )
    report.kept.append(
        "looked-up addresses of stops and calendar events: they are stored for all "
        "users together, without a name, "
        f"so this user's cannot be told apart; {until} (`location_ping_retention_days`)"
    )


def _reject_case_variant(config: "Config", user_id: str) -> None:
    """Refuse an id nobody has that differs only in case from a user's.

    On a case-insensitive workspace `Users/Alice` is alice's folder, so a
    mistyped id would move the files of the person who stays.
    """
    with closing(connect_read_only(config.db_path)) as conn:
        ids = {row[0] for row in conn.execute(
            "SELECT user_id FROM user_profiles UNION SELECT user_id FROM web_auth_identities")}
    ids |= set(config.users)
    if user_id in ids:
        return
    for other in ids:
        if other.casefold() == user_id.casefold():
            raise ValueError(f"no user {user_id!r}; did you mean {other!r}?")


def remove_user(config: "Config", user_id: str) -> RemovalReport:
    """Remove ``user_id`` and archive what was theirs. Safe to run again.

    The database half first (`user_profiles.delete_profile`), then the trees.
    The archive is marked complete only when every step finished; anything
    left is in ``problems``, and the next run resumes the same archive. An id
    with nothing under it and no archive to continue is reported as not
    ``found`` and leaves no archive (#1372): whether there was anything shows
    in the archive's directory, which `delete_profile` makes when it changed a
    row and each later step when it has something to move.
    """
    from istota import db, user_profiles
    from istota.workspace import recent

    archive = open_archive(config.db_path, user_id)
    _reject_case_variant(config, user_id)
    removed = user_profiles.delete_profile(config.db_path, user_id, archive=archive)
    report = RemovalReport(user_id, archive.path, removed, complete=False)
    steps = recorded(archive)
    for step in ("memory", "records", "web_rooms", "kept_switches", "work"):
        if steps.get(step):
            report.done.append(f"{step}: {steps[step]}")
    for task_id in steps.get("tasks_busy") or []:
        report.problems.append(
            f"task {task_id} was still running and has been told to stop; run the "
            "removal again once it has, to archive it"
        )
    for token in steps.get("private_rooms_busy") or []:
        report.problems.append(
            f"room {token} still has a running task and was not deleted; "
            "it has been told to stop"
        )
    for token in archive.unknown_rooms:
        report.kept.append(
            f"web room {token}: a message in it has no recorded author, so whether "
            "somebody else was in it cannot be told"
        )
    _archive_user_files(config, archive, user_id, report)
    # Again, now that the home has gone: a pass of the recent-files gate that
    # ran during the move may have written rows since `archive_records`.
    with db.get_db(config.db_path) as conn:
        recent.forget_user(conn, user_id)
    _archive_room_folders(config, archive, list(steps.get("private_room_refs") or []), report)
    _archive_module_databases(config, archive, user_id, report)
    _delete_relic_files(config, archive, report)
    _archive_browser_profile(config, archive, user_id, report)
    # A task that is still running works in them; the rerun takes them.
    if archive.path.exists() and not (steps.get("tasks_busy") or steps.get("private_rooms_busy")):
        _delete_temp_dirs(config, archive, user_id, report)
    if not archive.path.exists():
        report.found = False
        return report
    _delete_kept_transcripts(config, user_id, report)
    _note_shared_addresses(config, report)
    if not report.problems:
        mark_complete(archive)
        report.complete = True
    return report
