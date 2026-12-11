"""User briefing store (Phase 7b of the Docker onboarding spec).

Per-user briefings (cron-scheduled summaries delivered to a Talk room or
email) live in the ``briefing_configs`` table, which is the only source.
``_apply_user_briefings`` builds ``UserConfig.briefings`` from its rows at the
tail of ``load_config``. The runtime read path (``get_briefings_for_user`` in
``skills/briefing``) returns that result as it stands.

``[users.X.briefings]`` in config.toml is a retired input.
``import_from_user_configs`` copies it into the table once per user, so a
briefing the owner deletes stays deleted.

A workspace ``BRIEFINGS.md`` was also a source, applied over the rest at
read time. It is retired, because it beat the row the
settings page had just written while that page went on showing the value the
user had chosen. ``import_from_workspace_files`` at the bottom of this module
carries what those files held into the table, once.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from istota.lib import sqlite_util
from istota.lib.toml_fence import find_toml_block

logger = logging.getLogger(__name__)

# The fenced TOML block in a workspace ``BRIEFINGS.md``. Lifted from the
# retired ``skills.briefing._load_workspace_briefings``; the import below is
# the only thing that reads that shape now. Where the fence starts and ends
# is `toml_fence`'s to say (ISSUE-386): the expression that used to live here
# anchored neither marker, so a backtick run anywhere after the fence opened
# ended the block early and dropped every entry below it.

# One sentinel per user, in ``_migration_state``. Per user rather than
# per deployment because a user whose mount was unreadable on the boot that
# ran the migration would otherwise never be looked at again, and their
# schedule lives only in that file.
_IMPORT_SENTINEL = "briefings_md_import_v1"

# One sentinel per user for the retired `[users.X.briefings]` import.
_USER_CONFIG_IMPORT_SENTINEL = "user_config_briefings_import_v1"


@dataclass
class UserBriefing:
    """A briefing config row.

    Mirrors :class:`istota.config.BriefingConfig` plus the DB-only
    ``id``/``user_id``/``enabled`` columns.
    """

    id: int
    user_id: str
    name: str
    cron: str
    # Display title; blank = derive from ``name`` at render time.
    title: str = ""
    conversation_token: str = ""
    output: str = "talk"
    components: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    # An administrator's hold: set, the briefing does not run whatever
    # ``enabled`` says. Only ``set_hold`` / ``clear_hold`` write these.
    admin_hold_at: str | None = None
    admin_hold_by: str | None = None


@contextmanager
def _connect(
    db_path: Path, *, busy_timeout_ms: int | None = None,
) -> Iterator[sqlite3.Connection]:
    """Open a connection with 30s timeout, matching db.get_db semantics.

    ``busy_timeout_ms`` overrides it, for reads on the scheduler's main loop.
    """
    with sqlite_util.open_db(
        db_path, busy_timeout_ms=busy_timeout_ms, foreign_keys=False, commit=True,
    ) as conn:
        yield conn


def _decode_components(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("briefing_configs.components contained invalid JSON; defaulting to {}")
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _row_key(row: sqlite3.Row, key: str) -> Any:
    """Read a column that may be absent on a not-yet-migrated row."""
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _row_to_briefing(row: sqlite3.Row) -> UserBriefing:
    # The DB column is named ``cron_expression`` for legacy reasons; the
    # in-memory ``BriefingConfig`` uses ``cron`` (matches the TOML key).
    components = _decode_components(row["components"])
    # ``output`` is a real column now. Defensively fall back to a legacy
    # ``__output__`` component key when reading a mid-migration row whose
    # column read yields the default while the key is still present.
    raw_output = _row_key(row, "output")
    output = raw_output if isinstance(raw_output, str) and raw_output.strip() else "talk"
    legacy_output = components.pop("__output__", None)
    if output == "talk" and isinstance(legacy_output, str) and legacy_output.strip():
        output = legacy_output
    raw_title = _row_key(row, "title")
    return UserBriefing(
        id=int(row["id"]),
        user_id=row["user_id"],
        name=row["name"],
        cron=row["cron_expression"] or "",
        title=raw_title if isinstance(raw_title, str) else "",
        conversation_token=row["conversation_token"] or "",
        output=output,
        components=components,
        enabled=bool(row["enabled"]),
        admin_hold_at=_row_key(row, "admin_hold_at"),
        admin_hold_by=_row_key(row, "admin_hold_by"),
    )


def list_briefings(
    db_path: Path, user_id: str | None = None, *, conn: sqlite3.Connection | None = None,
    busy_timeout_ms: int | None = None,
) -> list[UserBriefing]:
    """Return briefing rows. When ``user_id`` is set, scope to that user."""
    from istota.db import database_present  # noqa: PLC0415

    if conn is None and not database_present(db_path):
        return []
    with nullcontext(conn) if conn is not None else _connect(
        db_path, busy_timeout_ms=busy_timeout_ms,
    ) as conn:
        if user_id is not None:
            rows = conn.execute(
                "SELECT * FROM briefing_configs WHERE user_id = ? ORDER BY name",
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM briefing_configs ORDER BY user_id, name"
            ).fetchall()
    return [_row_to_briefing(r) for r in rows]


def get_briefing(
    db_path: Path, user_id: str, name: str, *, conn: sqlite3.Connection | None = None,
) -> UserBriefing | None:
    """Return a single briefing or None."""
    from istota.db import database_present  # noqa: PLC0415

    if conn is None and not database_present(db_path):
        return None
    with nullcontext(conn) if conn is not None else _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM briefing_configs WHERE user_id = ? AND name = ?",
            (user_id, name),
        ).fetchone()
    return _row_to_briefing(row) if row else None


def ensure_briefing(
    db_path: Path,
    *,
    user_id: str,
    name: str,
    cron: str,
    title: str = "",
    conversation_token: str = "",
    output: str = "talk",
    components: dict[str, Any] | None = None,
    enabled: bool = True,
    conn: sqlite3.Connection | None = None,
    check_cron: bool = True,
) -> tuple[UserBriefing, str]:
    """Idempotent upsert. Returns ``(briefing, state)``.

    ``state`` is one of ``"created"``, ``"updated"``, ``"noop"`` — same
    contract as ``istota user ensure`` / ``istota resource ensure``.

    ``check_cron=False`` is for a migration freezing a schedule that was
    already running; the scheduler skips a cron it cannot evaluate.
    """
    if not name:
        raise ValueError("briefing name cannot be empty")
    if not cron:
        raise ValueError("briefing cron cannot be empty")
    # Accept any output_target descriptor (talk/email/both/all/ntfy/talk:<tok>/
    # comma lists). Unknown surfaces are warn-and-dropped at delivery, not here.
    from .transport import parse_output_target
    if not parse_output_target(output):
        raise ValueError(
            f"briefing output must be a valid delivery descriptor, got {output!r}"
        )

    components = dict(components or {})
    components_json = json.dumps(components, sort_keys=True)
    enabled_int = 1 if enabled else 0
    title = title or ""

    existing = get_briefing(db_path, user_id, name, conn=conn)
    # Every writer reaches this, the CLI with no check of its own. A stored cron
    # is not re-judged, so a row from before the check can still be disabled.
    from .briefings.models import briefing_cron_runs
    if check_cron and (existing is None or existing.cron != cron) and not briefing_cron_runs(cron):
        raise ValueError(f"briefing cron {cron[:80]!r} is not a cron schedule")
    if existing is None:
        state = "created"
    else:
        same = (
            existing.cron == cron
            and existing.title == title
            and existing.conversation_token == (conversation_token or "")
            and existing.output == output
            and existing.components == components
            and existing.enabled == enabled
        )
        state = "noop" if same else "updated"

    if state == "noop":
        return existing, state  # type: ignore[return-value]

    with nullcontext(conn) if conn is not None else _connect(db_path) as writer:
        if enabled:
            from .briefings.group_migrate import require_personal_schedule
            require_personal_schedule(writer, user_id, name)
        writer.execute(
            """
            INSERT INTO briefing_configs
                (user_id, name, cron_expression, title, conversation_token,
                 components, output, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (user_id, name) DO UPDATE SET
                cron_expression = excluded.cron_expression,
                title = excluded.title,
                conversation_token = excluded.conversation_token,
                components = excluded.components,
                output = excluded.output,
                enabled = excluded.enabled
            """,
            (user_id, name, cron, title, conversation_token or "",
             components_json, output, enabled_int),
        )

    fresh = get_briefing(db_path, user_id, name, conn=conn)
    assert fresh is not None
    return fresh, state


def hold_view(config, held_at: str | None, held_by: str | None) -> dict | None:
    """An administrator's hold as an owner sees it, personal or group.

    The administrator's display name, never their id, which may be an address.
    """
    if not held_at:
        return None
    profile = config.users.get(held_by) if config and held_by else None
    label = (profile.display_name if profile else "") or "an administrator"
    return {"at": held_at, "by_label": label}


def require_runnable(conn: sqlite3.Connection, user_id: str, name: str) -> None:
    """Refuse to queue a run of a briefing that is gone, held or switched off.

    Called from ``db.create_task``, so a manual run, a trigger file and a
    daemon whose loaded config predates the change are all refused:
    ``briefing_deleted`` when no row names it, ``briefing_held`` when one is
    held, ``briefing_disabled`` when its owner turned it off. The overlay
    refresh normally drops a disabled row first; this covers a write that lands
    after the tick's refresh, and a refresh that keeps failing (#1088).
    """
    row = conn.execute(
        "SELECT admin_hold_at, enabled FROM briefing_configs WHERE user_id = ? AND name = ?",
        (user_id, name),
    ).fetchone()
    if row is None:
        raise ValueError("briefing_deleted")
    if row[0] is not None:
        raise ValueError("briefing_held")
    if row[1] is not None and not row[1]:
        raise ValueError("briefing_disabled")


def cancel_queued_tasks(
    conn: sqlite3.Connection, user_id: str, name: str,
    *, statuses: tuple[str, ...] = ("pending",),
) -> set[int]:
    """Cancel the briefing's tasks in ``statuses``; return their ids.

    An administrator's hold cancels only ``pending``, so failed history stays
    as it was. The default briefing cutover in ``group_migrate`` passes
    ``failed`` too. A task already claimed or running is left to finish.
    """
    from . import db

    placeholders = ", ".join("?" for _ in statuses)
    rows = conn.execute(
        "SELECT id FROM tasks WHERE source_type = 'briefing' AND user_id = ? "
        f"AND briefing_name = ? AND status IN ({placeholders})",
        (user_id, name, *statuses),
    ).fetchall()
    cancelled = set()
    for row in rows:
        db.cancel_task(conn, row[0])
        cancelled.add(int(row[0]))
    return cancelled


def get_briefing_by_id(conn: sqlite3.Connection, briefing_id: int) -> UserBriefing | None:
    row = conn.execute(
        "SELECT * FROM briefing_configs WHERE id = ?", (briefing_id,),
    ).fetchone()
    return _row_to_briefing(row) if row else None


def set_hold(db_path: Path, briefing_id: int, *, admin_id: str) -> UserBriefing | None:
    """Hold a briefing for an administrator, across users; None for an unknown id.

    Idempotent: a held briefing keeps its first ``admin_hold_at`` and
    ``admin_hold_by``. Placing the hold cancels the briefing's queued tasks in
    the same transaction. The owner's ``enabled`` is not touched.
    """
    with sqlite_util.open_db(
        db_path, busy_timeout_ms=None, foreign_keys=False,
        commit=True, rollback_on_error=True,
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = get_briefing_by_id(conn, briefing_id)
        if current is None:
            return None
        if current.admin_hold_at is not None:
            return current
        held_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE briefing_configs SET admin_hold_at = ?, admin_hold_by = ? WHERE id = ?",
            (held_at, admin_id, briefing_id),
        )
        cancel_queued_tasks(conn, current.user_id, current.name)
        return get_briefing_by_id(conn, briefing_id)


def clear_hold(db_path: Path, briefing_id: int) -> UserBriefing | None:
    """Lift an administrator's hold; None for an unknown id. Idempotent."""
    with sqlite_util.open_db(
        db_path, busy_timeout_ms=None, foreign_keys=False,
        commit=True, rollback_on_error=True,
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE briefing_configs SET admin_hold_at = NULL, admin_hold_by = NULL WHERE id = ?",
            (briefing_id,),
        )
        return get_briefing_by_id(conn, briefing_id)


def delete_briefing(
    db_path: Path, user_id: str, name: str, *, conn: sqlite3.Connection | None = None,
) -> bool:
    """Remove a briefing by (user_id, name). Returns True if a row was removed."""
    with nullcontext(conn) if conn is not None else _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM briefing_configs WHERE user_id = ? AND name = ?",
            (user_id, name),
        )
        return cur.rowcount > 0


def delete_briefing_by_id(
    db_path: Path, user_id: str, briefing_id: int, *, cancel_queued: bool = False,
) -> bool:
    """Delete a briefing by id, scoped to user_id (web UI safety).

    The user_id scope prevents one user from deleting another user's
    briefing by guessing IDs from the URL. Returns True if a row was
    removed.

    ``cancel_queued`` is an administrator's delete: it cancels the briefing's
    queued and retrying tasks in the same transaction, as a hold does (#1265).
    """
    if not cancel_queued:
        with _connect(db_path) as conn:
            cur = conn.execute(
                "DELETE FROM briefing_configs WHERE id = ? AND user_id = ?",
                (briefing_id, user_id),
            )
            return cur.rowcount > 0
    with sqlite_util.open_db(
        db_path, busy_timeout_ms=None, foreign_keys=False,
        commit=True, rollback_on_error=True,
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = get_briefing_by_id(conn, briefing_id)
        if current is None or current.user_id != user_id:
            return False
        conn.execute("DELETE FROM briefing_configs WHERE id = ?", (briefing_id,))
        cancel_queued_tasks(conn, current.user_id, current.name)
        return True


# --- Migration: TOML → DB --------------------------------------------------

def config_import_pending(conn: sqlite3.Connection, user_id: str) -> bool:
    """Whether ``import_from_user_configs`` has not yet run for ``user_id``."""
    return not _sentinel_seen(conn, user_id, _USER_CONFIG_IMPORT_SENTINEL)


def import_from_user_configs(
    db_path: Path,
    user_configs: "dict[str, object]",
) -> int:
    """Copy each user's retired ``[users.X.briefings]`` into ``briefing_configs``, once.

    Reads ``legacy_briefing_seeds``. An entry is written only when no row of
    that ``(user_id, name)`` exists; one without a cron is written disabled.
    The per-user sentinel is set in the same savepoint as that user's rows,
    including for a user with no entries, so an entry added to TOML later, or
    a row deleted later, is never imported again. Returns the rows written.
    """
    if not Path(db_path).exists():
        return 0

    written = 0
    with _connect(db_path) as conn:
        for user_id, user_config in user_configs.items():
            if _sentinel_seen(conn, user_id, _USER_CONFIG_IMPORT_SENTINEL):
                continue
            seeds = getattr(user_config, "legacy_briefing_seeds", None) or []
            try:
                conn.execute("SAVEPOINT user_config_briefings_import")
                written += _import_user_seeds(conn, user_id, seeds)
                _sentinel_set(conn, user_id, _USER_CONFIG_IMPORT_SENTINEL)
                conn.execute("RELEASE user_config_briefings_import")
            except Exception as e:  # noqa: BLE001
                conn.execute("ROLLBACK TO user_config_briefings_import")
                conn.execute("RELEASE user_config_briefings_import")
                logger.warning("briefing import from config failed user=%s: %s", user_id, e)

    if written:
        logger.info("user_briefings migration: wrote %d new row(s) from config.toml", written)
    return written


def _import_user_seeds(conn: sqlite3.Connection, user_id: str, seeds: list) -> int:
    written = 0
    for b in seeds:
        name = getattr(b, "name", "") or ""
        if not name:
            continue
        exists = conn.execute(
            "SELECT 1 FROM briefing_configs WHERE user_id = ? AND name = ?",
            (user_id, name),
        ).fetchone()
        if exists:
            continue
        cron = getattr(b, "cron", "") or ""
        conn.execute(
            """
            INSERT INTO briefing_configs
                (user_id, name, cron_expression, title,
                 conversation_token, components, output, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                name,
                cron,
                getattr(b, "title", "") or "",
                getattr(b, "conversation_token", "") or "",
                json.dumps(dict(getattr(b, "components", {}) or {}), sort_keys=True),
                getattr(b, "output", "talk") or "talk",
                1 if cron else 0,
            ),
        )
        written += 1
        logger.info("briefing imported from config.toml user=%s name=%s", user_id, name)
    return written


def _sentinel_name(user_id: str, sentinel: str = _IMPORT_SENTINEL) -> str:
    return f"{sentinel}:{user_id}"


def _sentinel_seen(
    conn: sqlite3.Connection, user_id: str, sentinel: str = _IMPORT_SENTINEL,
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM _migration_state WHERE name = ?",
        (_sentinel_name(user_id, sentinel),),
    ).fetchone()
    return row is not None


def _sentinel_set(
    conn: sqlite3.Connection, user_id: str, sentinel: str = _IMPORT_SENTINEL,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO _migration_state (name) VALUES (?)",
        (_sentinel_name(user_id, sentinel),),
    )


def parse_briefings_md(text: str) -> list[dict] | None:
    """The ``[[briefings]]`` entries in a workspace ``BRIEFINGS.md``.

    ``None`` means the file could not be understood — unparseable TOML, or a
    shape that is not a list of tables (``[briefings]`` written as one table
    rather than ``[[briefings]]`` lands here). An empty list means it was read
    fine and named no briefings, which is what the shipped (fully commented
    out) seed produced. The caller treats those two differently: only the
    second is grounds for marking a user done.
    """
    import tomli

    span = find_toml_block(text)
    if span is None:
        return []
    try:
        data = tomli.loads(text[span[0]:span[1]])
    except Exception:
        return None

    entries = data.get("briefings", [])
    if not isinstance(entries, list):
        return None
    return [e for e in entries if isinstance(e, dict)]


def _workspace_is_live(config: "Any", mount: Path, user_id: str, bot_dir: str) -> bool:
    """Positive evidence that this user's workspace is really readable.

    An absent ``BRIEFINGS.md`` means one of two very different things, and the
    sentinel must only be burned for the first: the user genuinely had no file,
    or the tree it lives in is not there to read. An rclone mount that has not
    come up leaves a plain empty directory behind — every path check reports it
    as fine and every read returns nothing — and ``ensure_user_directories_v2``
    runs earlier in the same boot and will happily create the workspace on the
    underlying disk, so even the directory's existence is not enough on its own.

    ``ismount`` is the cheap discriminator when ``workspace_mount_path`` names
    a mount. A workspace with no mount field is an ordinary directory.
    """
    try:
        configured_mount = getattr(config, "workspace_mount_path", None)
        if configured_mount is not None and not os.path.ismount(configured_mount):
            return False
        from .storage import get_user_config_path
        return (mount / get_user_config_path(user_id, bot_dir).lstrip("/")).is_dir()
    except OSError:
        return False


@dataclass
class _PendingImport:
    """One user's file, read off the mount before any DB lock is taken."""

    user_id: str
    entries: list[dict]
    mark_done: bool


def _read_one_user(
    config: "Any", mount: Path, bot_dir: str, user_id: str,
) -> _PendingImport | None:
    """Read and parse one user's file. ``None`` means do nothing for them now.

    No database handle reaches this function, deliberately — see
    ``import_from_workspace_files`` for why.
    """
    from .skills._loader import read_overlay_bytes
    from .storage import (
        USER_CONFIG_READ_CAP_BYTES,
        _walk_user_config_dir,
        get_user_briefings_path,
    )

    # The hardened read every other reader of `{bot_dir}/config/` uses
    # (ISSUE-339, ISSUE-596): the directory contained in the user's tree, the
    # leaf opened `O_NOFOLLOW | O_NONBLOCK`, so a symlink planted at the name
    # cannot import another file and a FIFO cannot hang the scheduler's start.
    # A refusal is retried at the next start rather than marked done.
    # The directory itself is walked with no link followed and read through
    # its descriptor (ISSUE-981); an absent one reads like an absent file.
    name = Path(get_user_briefings_path(user_id, bot_dir)).name
    dir_fd, absent = _walk_user_config_dir(config, user_id)
    if dir_fd is None and not absent:
        logger.warning("BRIEFINGS.md: %s's config dir could not be opened", user_id)
        return None
    if dir_fd is None:
        data, reason, size = b"", None, None
    else:
        try:
            data, reason, size = read_overlay_bytes(
                Path(name), max_bytes=USER_CONFIG_READ_CAP_BYTES, dir_fd=dir_fd,
            )
        finally:
            os.close(dir_fd)
    if reason is not None:
        logger.warning("BRIEFINGS.md refused for %s: %s", user_id, reason)
        return None
    present = size is not None

    if not present:
        if not _workspace_is_live(config, mount, user_id, bot_dir):
            # The tree is not there to read. Saying "no file" here would burn
            # the sentinel and lose a schedule that exists only in that file.
            logger.warning(
                "BRIEFINGS.md: %s's workspace is not readable; leaving the "
                "import for a later start", user_id,
            )
            return None
        return _PendingImport(user_id=user_id, entries=[], mark_done=True)

    # `errors="replace"`: a single non-ASCII byte in the user's own prose above
    # the fence must not fail every boot for ever without being imported.
    text = data.decode("utf-8", errors="replace")

    entries = parse_briefings_md(text)
    if entries is None:
        logger.warning(
            "BRIEFINGS.md for %s could not be parsed; leaving it for the next "
            "start rather than dropping what it holds", user_id,
        )
        return None

    return _PendingImport(user_id=user_id, entries=entries, mark_done=True)


def _row_from_entry(entry: dict, user_id: str) -> tuple[str, str, str, str] | None:
    """Validate one file entry into row values, or reject it.

    Types are checked rather than coerced. ``str()`` on a TOML array writes its
    Python repr into a column — ``"['talk', 'email']"`` as an output descriptor
    is a briefing that delivers nowhere, recorded permanently — and this file is
    writable by the user and by the model in that user's sandbox.
    """
    name = entry.get("name")
    cron = entry.get("cron")
    if not isinstance(name, str) or not name.strip():
        logger.warning(
            "BRIEFINGS.md entry for %s has no usable name; skipped", user_id,
        )
        return None
    name = name.strip()
    if not isinstance(cron, str) or not cron.strip():
        # This used to *suppress* the briefing: the old loader built an entry
        # with an empty cron, it replaced the config one by name, and
        # `check_briefings` skips a briefing with no cron. Skipping the entry
        # here leaves the existing row's own cron in place, so a briefing the
        # user had switched off this way starts running again. Not inferred as
        # a disable — an absent cron is as likely half-finished as deliberate —
        # but named loudly, because it is the one silent resumption.
        logger.warning(
            "BRIEFINGS.md: %s's entry %r has no cron and was not imported; if "
            "a briefing of that name is configured elsewhere it will now run",
            user_id, name,
        )
        return None

    token = entry.get("conversation_token", "")
    if not isinstance(token, str):
        logger.warning(
            "BRIEFINGS.md: %s's entry %r has a non-string conversation_token; "
            "dropped", user_id, name,
        )
        token = ""

    output = entry.get("output", "talk")
    if not isinstance(output, str) or not _output_is_deliverable(output):
        # `ensure_briefing` refuses an output descriptor that resolves to no
        # destination, so storing one here writes a row the web UI cannot
        # re-save. "none" and whitespace both resolve to nothing.
        logger.warning(
            "BRIEFINGS.md: %s's entry %r has an unusable output %r; "
            "importing as talk", user_id, name, output,
        )
        output = "talk"

    return name, cron.strip(), token, output


def _output_is_deliverable(output: str) -> bool:
    try:
        from .transport import parse_output_target
        return bool(parse_output_target(output))
    except Exception:  # pragma: no cover - defensive
        return bool(output.strip())


def import_from_workspace_files(db_path: Path, config: "Any") -> int:
    """One-shot: carry each user's ``BRIEFINGS.md`` into ``briefing_configs``.

    ``BRIEFINGS.md`` is retired as an input. Until this ran, the file sat on
    top of everything — ``get_briefings_for_user`` applied it over
    ``UserConfig.briefings``, which the DB overlay had already written into —
    so it was the live authority for ``cron``, ``conversation_token`` and
    ``output``.

    Those three are what the file wins here, over an existing row, exactly
    once, because the file's value is what was actually running and a
    retirement should not change the schedule as it lands. **Two columns are
    deliberately left with the row, and both are behaviour changes at the
    switch rather than exceptions to the rule.** ``enabled``: a row disabled in
    the web UI is dropped from ``UserConfig.briefings`` by
    ``config._apply_user_briefings``, and the old file merge then added the
    briefing straight back, so a briefing the user had switched off kept
    running — re-enabling it here would make that bug durable instead of
    ending it. ``title``: the file's entry replaced the row wholesale with a
    blank title, so a title typed into the web UI was being ignored at render
    time; keeping the row's is the same correction. After the sentinel is set
    the table is the only authority and a later edit stands.

    ``components`` is not carried over either. The read path has discarded the
    file's since blocks became the content model, so importing them would feed
    ``briefings/_migrate.py`` and hand the user content they have not had for
    releases. An existing row's components are left alone, which is a narrower
    claim than "components are not imported": ``_apply_user_briefings``
    reattaches them, so a briefing whose module DB has not yet been initialised
    can still seed blocks from them.

    **Every file is read before the connection is opened.** The obvious shape —
    one connection wrapping the loop — takes a write lock on the framework DB
    at the first user and holds it across every remaining user's stat and read
    against the rclone mount, on the daemon's foreground boot path. This file's
    sibling ``import_from_user_configs`` uses that shape safely because it does
    no I/O inside it; ``scheduler.run_daemon`` moved the startup doctor onto a
    thread for exactly this reason, a hung FUSE mount blocking uninterruptibly.

    Best-effort and never raises: this runs on the scheduler's boot path.
    Returns the number of rows written.
    """
    if config is None or not Path(db_path).exists():
        return 0

    mount = getattr(config, "workspace_path", None)
    if not getattr(config, "has_workspace", False) or mount is None:
        return 0

    bot_dir = getattr(config, "bot_dir_name", "istota")
    user_ids = list(getattr(config, "users", {}) or {})
    if not user_ids:
        return 0

    # 1. Which users are still outstanding. A short read, no write lock.
    try:
        with _connect(db_path) as conn:
            pending_ids = [u for u in user_ids if not _sentinel_seen(conn, u)]
    except Exception as e:  # noqa: BLE001
        logger.warning("BRIEFINGS.md import skipped: %s", e)
        return 0

    if not pending_ids:
        return 0

    # 2. Read the mount with no database handle held.
    reads: list[_PendingImport] = []
    for user_id in pending_ids:
        try:
            pending = _read_one_user(config, Path(mount), bot_dir, user_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("BRIEFINGS.md read failed user=%s: %s", user_id, e)
            continue
        if pending is not None:
            reads.append(pending)

    if not reads:
        return 0

    # 3. Write. Each user gets a savepoint, so a failure part-way through one
    #    leaves no rows behind to disagree with the sentinel it never set.
    written = 0
    try:
        with _connect(db_path) as conn:
            for pending in reads:
                try:
                    conn.execute("SAVEPOINT briefings_md_import")
                    written += _write_one_user(conn, pending)
                    conn.execute("RELEASE briefings_md_import")
                except Exception as e:  # noqa: BLE001
                    conn.execute("ROLLBACK TO briefings_md_import")
                    conn.execute("RELEASE briefings_md_import")
                    logger.warning(
                        "BRIEFINGS.md import failed user=%s: %s", pending.user_id, e,
                    )
    except Exception as e:  # noqa: BLE001
        logger.warning("BRIEFINGS.md import skipped: %s", e)
        return 0

    if written:
        logger.info(
            "BRIEFINGS.md retirement: imported %d briefing(s) into briefing_configs",
            written,
        )
    return written


def _write_one_user(conn: sqlite3.Connection, pending: _PendingImport) -> int:
    user_id = pending.user_id
    written = 0
    for entry in pending.entries:
        row = _row_from_entry(entry, user_id)
        if row is None:
            continue
        name, cron, token, output = row
        conn.execute(
            """
            INSERT INTO briefing_configs
                (user_id, name, cron_expression, title, conversation_token,
                 components, output, enabled)
            VALUES (?, ?, ?, '', ?, '{}', ?, 1)
            ON CONFLICT (user_id, name) DO UPDATE SET
                cron_expression = excluded.cron_expression,
                conversation_token = excluded.conversation_token,
                output = excluded.output
            """,
            (user_id, name, cron, token, output),
        )
        written += 1
        # The whole row, not just the name: this promotes model-writable file
        # content into durable framework state, and the audit trail for that is
        # this line.
        logger.info(
            "briefing imported from BRIEFINGS.md user=%s name=%s cron=%r "
            "token=%r output=%r",
            user_id, name, cron, token, output,
        )

    if pending.mark_done:
        _sentinel_set(conn, user_id)
    return written
