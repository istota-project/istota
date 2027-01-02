"""The notification inbox: the durable set of what is currently waiting on a user.

Not to be confused with :mod:`istota.notifications.delivery`, which is *delivery* and is
untouched by this module. The naming follows `credentials/store.py`: this is the
store, that is the dispatcher. Raising a notification writes a row here and,
separately, fans out through the delivery layer — so a user with no alerts
channel loses nothing (the bell is always there) and a user who lives in Talk
keeps getting system messages (the routing table is untouched).

**The write and the send are two calls, deliberately.** Most producers raise a
notification from inside an open write transaction: `outbound_drafts.hold` is an
INSERT on the caller's connection, `scheduler.py`'s confirmation gate sits
inside a transaction that has just run an UPDATE, and so do the cron
auto-disable sites. `db.get_db` uses `timeout=30.0` and Python's legacy
`isolation_level` mode, so a *second* connection opened from inside one of those
blocks waits the full thirty seconds on the write lock the caller is holding,
raises, and gets swallowed by the never-raises contract below — a silent
thirty-second stall per notification, on the dispatch loop. The hazard is
already documented in the tree: `run_cleanup_checks` buffers its expiry notices
for exactly this reason, with a comment saying so.

So a producer calls :func:`write_notification` on its own connection, buffers
the :class:`RaiseResult`, and calls :func:`deliver_pending` after its `with`
block closes. :func:`raise_notification` is the convenience for a caller that
holds no lock, and every use of it should say in a comment why that is true.

**Nothing in this module raises.** It is called from the scheduler's hot paths,
from `confirmations.approve`, and from best-effort daemon code. Every public
function wraps its body and logs at WARNING on failure, following the convention
already used by `host_pressure.py`, `process_group.py` and `git_remote_scrub.py`.
A producer never has to guard its call.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Collection, Iterable, Sequence

from istota import db
from istota.notifications import keepers, sources
from istota.notifications.sources import (
    NotificationAction,
    NotificationRow,
    NotificationView,
)

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)


STATE_OPEN = "open"
STATE_RESOLVED = "resolved"
STATE_DISMISSED = "dismissed"
STATE_STALE = "stale"
CLOSED_STATES = (STATE_RESOLVED, STATE_DISMISSED, STATE_STALE)

DEFAULT_SEVERITY = "info"

# Closed rows are kept for reopen and for post-hoc debugging, then deleted.
NOTIFICATION_RETENTION_DAYS = 30
# The backstop for the fire-and-forget class: a row that fell below the render
# limit, or one belonging to a user who never opens the panel, is never seen and
# so never auto-resolves. Without this the badge climbs monotonically forever.
NOTIFICATION_ALERT_MAX_AGE_DAYS = 14
# The liveness pass covers the *whole* open set, not just what renders — the
# rows most likely to have dead objects are the oldest ones, which a
# render-bounded sweep never reaches. Bounded anyway: reaching this many open
# rows is itself a fault to investigate.
LIVENESS_SCAN_MAX = 500
# Rows rendered for each account the reader keeps (`notifications.keepers`),
# beside the `limit` the reader's own rows have to themselves.
KEPT_RENDER_MAX = 20
# The panel-open GET must not wait the default thirty seconds on the scheduler's
# write lock to run its stale sweep. Same budget the room stream uses; dropping
# the sweep on contention is fine, since it runs again next time.
_STALE_SWEEP_BUSY_TIMEOUT_MS = 2000
# SQLite's default parameter limit is 999; stay well under it per statement.
_ID_CHUNK = 400
# Rows per DELETE in the retention sweep — see `sweep_retention`.
_RETENTION_DELETE_CHUNK = 500

#: Where a `room_free` push may go: the surfaces with no room behind them.
ROOM_FREE_SURFACES = ("ntfy", "email")

_UNREGISTERED_NOTE = "This notification's source is no longer available."
_UNRENDERABLE_NOTE = "This notification could not be rendered."
# On a kept account's row, whose source would say it clears itself once seen.
_KEPT_OPEN_NOTE = "This notice stays until somebody dismisses it."

# True for a row that is listed and counted nowhere. `substr`, as the prefix
# comparisons in `sweep_expired_alerts` are.
_QUIET_SQL = f"substr(dedup_key, 1, {len(sources.QUIET_PREFIX)}) = '{sources.QUIET_PREFIX}'"


@dataclass(frozen=True)
class RaiseResult:
    """What one :func:`write_notification` call produced, for later delivery.

    `deliver` is True only when this call is the one that should send: the
    insert branch and the reopen branch, never the bump. `user_id` rides along
    because :func:`deliver_pending` runs after the caller's connection is gone
    and has no other way to know whose routing table to resolve.

    `room_free` marks a push that must not land in any room: the question is
    already in one, and a second copy in the alerts room is the duplicate
    #625 recorded. Set by the confirmation source; in memory only.

    `skip_surfaces` drops surfaces from the push whatever the routing says. The
    scheduler sets it when an owed confirmation's SMS or WhatsApp send failed
    or came back unknown, since a ledger never resends an ambiguous send and a
    push on that surface would be one under a new key (#635).

    `episode` is the row's `occurrences` as this call left it, fixed here so a
    retried delivery of the same raise keeps its reference while a reopen gets
    a new one (`delivery_reference`, #1097).
    """

    notification_id: int
    user_id: str
    deliver: bool
    text: str
    title: str
    purpose: str
    room_free: bool = False
    skip_surfaces: tuple[str, ...] = ()
    episode: int = 1


def delivery_reference(result: RaiseResult, prefix: str = "notification") -> str:
    """The send's reference: per delivery episode, not per row (#1097).

    A reopen keeps the row's id, and the SMS and WhatsApp ledgers return a
    settled send for a reference they have seen, so `<prefix>:<id>` alone made
    every reopen a silent no-op stamped delivered. The first episode keeps the
    bare form every send before this used. Every send keyed on a notification
    row builds its reference here: `deliver_pending` (`notification`), the
    scheduler's parked question (`confirmation`) and `push_off_surface`.
    """
    if result.episode <= 1:
        return f"{prefix}:{result.notification_id}"
    return f"{prefix}:{result.notification_id}:{result.episode}"


@dataclass(frozen=True)
class ResolvedNotification:
    """A row as the panel renders it: stored fields plus the resolver's view."""

    id: int
    source: str
    severity: str
    actionable: bool
    title: str
    body: str
    link: str | None
    occurrences: int
    created_at: str
    updated_at: str
    seen_at: str | None
    object_type: str | None
    object_id: str | None
    actions: tuple[NotificationAction, ...] = ()
    status_note: str | None = None
    dismissible: bool = True
    # Not `actionable`, which is also false for a question this view offers no
    # button for.
    needs_action: bool = False
    approval: "sources.ApprovalRequest | None" = None
    # Listed, and left out of every count.
    quiet: bool = False
    # `{id, label}` of the account the row is on, when it is not the reader's own.
    from_account: dict[str, str] | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "source": self.source,
            "severity": self.severity,
            "quiet": self.quiet,
            "from_account": self.from_account,
            "actionable": self.actionable,
            "title": self.title,
            "body": self.body,
            "link": self.link,
            "occurrences": self.occurrences,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "seen_at": self.seen_at,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "actions": [a.to_dict() for a in self.actions],
            "status_note": self.status_note,
            "dismissible": self.dismissible,
            "needs_action": self.needs_action,
            "approval": self.approval.to_dict() if self.approval else None,
        }


# --- helpers -------------------------------------------------------------


def _read(conn: sqlite3.Connection, sql: str, params: Any = ()) -> sqlite3.Cursor:
    """Execute a SELECT on a cursor that yields `sqlite3.Row` regardless.

    Every read below indexes rows by name, which on a connection opened without
    `row_factory = sqlite3.Row` raises `TypeError` — swallowed by the
    never-raises contract into a store that looks like it is working. The insert
    branch needs no read at all, so the *first* write to a key would succeed and
    every subsequent one silently vanish; `counts` would report an empty bell
    over a table full of open rows, and `dismiss` would 404 the user their own
    notification.

    `db.get_db` sets the factory, but a producer opening its own connection is
    under no obligation to, and this module cannot mutate a caller's connection
    to find out. A per-cursor factory overrides the connection's without
    touching it.
    """
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(sql, params)


def _row_to_notification(row: sqlite3.Row) -> NotificationRow:
    try:
        params = json.loads(row["params"] or "{}")
    except (TypeError, ValueError):
        params = {}
    if not isinstance(params, dict):
        params = {}
    return NotificationRow(
        id=row["id"],
        user_id=row["user_id"],
        source=row["source"],
        dedup_key=row["dedup_key"],
        object_type=row["object_type"],
        object_id=row["object_id"],
        severity=row["severity"],
        actionable=bool(row["actionable"]),
        title=row["title"],
        body=row["body"],
        params=params,
        link=row["link"],
        room_token=row["room_token"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_delivered_at=row["last_delivered_at"],
        occurrences=row["occurrences"],
        seen_at=row["seen_at"],
        state=row["state"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
    )


def _delivery_text(title: str, body: str) -> str:
    return f"{title}\n\n{body}" if body else title


def _chunks(values: list[Any], size: int = _ID_CHUNK) -> Iterable[list[Any]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


# --- write path ----------------------------------------------------------


def write_notification(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    source: str,
    dedup_key: str,
    title: str,
    body: str = "",
    severity: str = DEFAULT_SEVERITY,
    actionable: bool = False,
    object_type: str | None = None,
    object_id: str | None = None,
    params: dict | None = None,
    link: str | None = None,
    room_token: str | None = None,
    purpose: str = "alert",
    push: bool = True,
) -> RaiseResult | None:
    """Write the row on the caller's connection, inside the caller's transaction.

    Read-modify-write, not a single-statement upsert: the branch depends on the
    row's state *before* the write, and SQLite gives no way to see that from an
    upsert (no `OLD.`, `RETURNING` reports the post-image, `lastrowid` and
    `rowcount` are identical on both branches). Since the caller is already
    holding a write lock, an honest SELECT-then-INSERT/UPDATE is both correct
    and free.

    Three branches, two of which deliver:

    - **No row.** Insert. Deliver.
    - **Row open.** Bump `occurrences`, refresh the text, refresh `updated_at`.
      Do *not* deliver — this is the deduplication a chat channel structurally
      cannot do: a nightly cron failure appends a message every night and
      updates one row in place here.
    - **Row closed.** Reopen, keeping `created_at`. Deliver — a second failure
      of the same nightly job is a second thing to hear about, and dismissing
      means "not now", not "never again".

    ``push=False`` writes a silent row: the two branches that deliver do not,
    neither through :func:`deliver_pending` nor as a native push.

    Returns None when the write was refused or failed; the caller carries on.
    """
    try:
        if not user_id or not source or not dedup_key or not title:
            logger.warning(
                "refusing a notification with incomplete identity "
                "(user=%r source=%r key=%r)",
                user_id, source, dedup_key,
            )
            return None

        # A late delivery receipt for mail, a text or a relay of a removed account.
        if user_id == db.REMOVED_USER:
            return None

        if severity not in sources.SEVERITIES:
            logger.warning(
                "notification source %r used unknown severity %r", source, severity
            )
            severity = DEFAULT_SEVERITY

        if purpose not in sources.DELIVERY_PURPOSES:
            logger.warning(
                "notification source %r used unknown purpose %r", source, purpose
            )
            purpose = sources.DEFAULT_PURPOSE

        try:
            params_json = json.dumps(params or {}, sort_keys=True, default=str)
        except (TypeError, ValueError):
            logger.warning("notification source %r sent unserializable params", source)
            params_json = "{}"

        now = db.iso_utc_now()
        existing = _read(
            conn,
            "SELECT id, state, occurrences FROM notifications "
            "WHERE user_id = ? AND source = ? AND dedup_key = ?",
            (user_id, source, dedup_key),
        ).fetchone()

        if existing is None:
            try:
                cursor = conn.execute(
                    """
                    INSERT INTO notifications (
                        user_id, source, dedup_key, object_type, object_id,
                        severity, actionable, title, body, params, link,
                        room_token, created_at, updated_at, push_pending
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id, source, dedup_key, object_type, object_id,
                        severity, 1 if actionable else 0, title, body or "",
                        params_json, link, room_token, now, now, 1 if push else 0,
                    ),
                )
                return RaiseResult(
                    notification_id=int(cursor.lastrowid),
                    user_id=user_id,
                    deliver=push,
                    text=_delivery_text(title, body or ""),
                    title=title,
                    purpose=purpose,
                )
            except sqlite3.IntegrityError:
                # Somebody inserted this key between the SELECT and the INSERT.
                # The module docstring says both callers hold a write lock and
                # SQLite therefore serialises them, and that is true of the
                # producers this store was designed around — but it is a
                # precondition nothing enforces, and a caller in autocommit (or
                # `raise_notification`, which opens its own connection and holds
                # no lock at the SELECT) can legitimately land here. Falling
                # through to the update branch turns a lost notification and a
                # swallowed error into the bump it should have been.
                logger.debug(
                    "notification insert raced on (%r, %r, %r), bumping instead",
                    user_id, source, dedup_key,
                )
                existing = _read(
                    conn,
                    "SELECT id, state, occurrences FROM notifications "
                    "WHERE user_id = ? AND source = ? AND dedup_key = ?",
                    (user_id, source, dedup_key),
                ).fetchone()
                if existing is None:
                    raise

        notification_id = int(existing["id"])
        reopening = existing["state"] != STATE_OPEN
        # `object_type`, `object_id`, `link` and `room_token` are deliberately
        # not rewritten: a dedup key names one object, so a change there is a
        # different row, not an update to this one.
        conn.execute(
            """
            UPDATE notifications
               SET occurrences = occurrences + 1,
                   title = ?, body = ?, params = ?, severity = ?,
                   updated_at = ?,
                   state = 'open',
                   resolved_at = NULL,
                   resolved_by = NULL,
                   seen_at = CASE WHEN ? THEN NULL ELSE seen_at END,
                   push_pending = CASE WHEN ? THEN ? ELSE push_pending END
             WHERE id = ?
            """,
            (
                title, body or "", params_json, severity, now,
                1 if reopening else 0, 1 if reopening else 0, 1 if push else 0, notification_id,
            ),
        )
        return RaiseResult(
            notification_id=notification_id,
            user_id=user_id,
            deliver=reopening and push,
            text=_delivery_text(title, body or ""),
            title=title,
            purpose=purpose,
            episode=int(existing["occurrences"] or 0) + 1,
        )
    except Exception:
        logger.warning(
            "write_notification failed (user=%r source=%r key=%r)",
            user_id, source, dedup_key, exc_info=True,
        )
        return None


def take_pending_pushes(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    """Read a bounded batch; flags stay durable until each row is attempted."""
    try:
        return [dict(row) for row in _read(
            conn, "SELECT * FROM notifications WHERE push_pending = 1 ORDER BY id LIMIT ?",
            (max(1, int(limit)),),
        )]
    except Exception:
        logger.warning("Reading pending native pushes failed", exc_info=True)
        return []


def clear_push_pending(
    conn: sqlite3.Connection, ids: Iterable[int], *, snapshots: list[dict] | None = None,
) -> None:
    """Acknowledge attempts without erasing a reopen during network I/O."""
    try:
        if snapshots is not None:
            for row in snapshots:
                conn.execute(
                    "UPDATE notifications SET push_pending = 0 WHERE id = ? "
                    "AND updated_at = ? AND occurrences = ?",
                    (row["id"], row["updated_at"], row["occurrences"]),
                )
        else:
            conn.executemany("UPDATE notifications SET push_pending = 0 WHERE id = ?",
                             [(int(item),) for item in ids])
    except Exception:
        logger.warning("Clearing pending native pushes failed", exc_info=True)


def release_push(config: "Config", result: RaiseResult | None) -> RaiseResult | None:
    """Make a row written with ``push=False`` owe its pushes after all.

    For a producer that had another way to announce it, which failed. The native
    push is owed from here; the returned result is for `deliver_pending`.
    """
    if result is None:
        return None
    try:
        with db.get_db(config.db_path) as conn:
            return owe_push(conn, result)
    except Exception:
        logger.warning("Could not release the push of notification %s", result.notification_id, exc_info=True)
        return None


def owe_push(conn: sqlite3.Connection, result: RaiseResult | None) -> RaiseResult | None:
    """`release_push` in the caller's transaction. Also for a write that only
    bumped an open row, where the producer wants each one heard."""
    if result is None:
        return None
    changed = conn.execute(
        "UPDATE notifications SET push_pending = 1 WHERE id = ? AND state = 'open'",
        (result.notification_id,),
    ).rowcount
    return replace(result, deliver=True) if changed else None


def deliver_pending(config: "Config", results: Iterable[RaiseResult | None]) -> None:
    """Send everything buffered, after the caller's write transaction has closed.

    Stamps `last_delivered_at` only where `send_notification` returned True.
    That return is False when the user has no destination configured, and
    suppressing a future re-delivery on the strength of a send that reached
    nobody is the exact failure the inbox exists to fix — the row stands either
    way, which is the point.

    Takes an iterable that may contain `None`, so a producer can hand over its
    buffer without filtering the refused writes out of it first.

    For an account with keepers, `send_notification` sends each of them the title
    and a pointer, and none of the text.

    A `room_free` result goes to ntfy and email only (`ROOM_FREE_SURFACES`).
    SMS and WhatsApp are left out too, since each mirrors the push into its
    phone room. A user routing alerts to neither gets no push; the row stands.

    **Each row is re-read before its send.** The result was handed back on the
    caller's still-open transaction, so a producer that went on to roll back —
    or whose row was closed on another surface in the meantime — would otherwise
    have this push a notice about something that never happened, with no inbox
    row left to explain or dismiss it. The re-read is one query for the whole
    buffer, on the connection the stamp needs anyway.
    """
    try:
        from istota.notifications import keepers
        from istota.notifications.delivery import send_notification

        pending = [r for r in (results or []) if r is not None and r.deliver]
        if not pending:
            return

        with db.get_db(config.db_path) as conn:
            live: dict[int, str] = {}
            for chunk in _chunks([r.notification_id for r in pending]):
                placeholders = ",".join("?" for _ in chunk)
                live.update(
                    (row[0], row[1])
                    for row in conn.execute(
                        f"SELECT id, source FROM notifications WHERE id IN ({placeholders}) "
                        "AND state = 'open'",
                        chunk,
                    ).fetchall()
                )

            delivered: list[int] = []
            for result in pending:
                if result.notification_id not in live:
                    logger.warning(
                        "skipping delivery for notification %s: no open row "
                        "(the producer's transaction rolled back, or it was "
                        "closed elsewhere)",
                        result.notification_id,
                    )
                    continue
                try:
                    ok = send_notification(
                        config,
                        result.user_id,
                        result.text,
                        purpose=result.purpose,
                        title=result.title,
                        reference_id=delivery_reference(result),
                        only_surfaces=ROOM_FREE_SURFACES if result.room_free else None,
                        skip_surfaces=result.skip_surfaces,
                        keeper_title=keepers.push_title(live[result.notification_id], result.title),
                    )
                except Exception:
                    logger.warning(
                        "notification delivery raised (id=%s user=%r)",
                        result.notification_id, result.user_id, exc_info=True,
                    )
                    continue
                if ok:
                    delivered.append(result.notification_id)

            mark_delivered(conn, delivered)
    except Exception:
        logger.warning("deliver_pending failed", exc_info=True)


def mark_delivered(
    conn: sqlite3.Connection, notification_ids: list[int]
) -> None:
    """Stamp `last_delivered_at` on rows a send actually reached somebody with.

    :func:`deliver_pending` uses this on its own results. It is public for the
    producers that keep their **own** delivery call, of which there are two
    kinds and both are deliberate:

    - the ones whose delivery gate is an in-process window rather than the
      store's dedup branch — the DMARC canary's 24-hour key, the mail throttle's
      per-window notice. The spec rejected replacing those windows with table
      dedup: the throttle stamp is written only on a *successful* delivery, so an
      open-row suppression would let one failed send silence every subsequent
      one, which is the exact failure the inbox exists to fix.
    - the ones whose send carries routing the store does not model, such as the
      expired-confirmation notice's `conversation_token`.

    The rule those callers have to keep is the one this name states: stamp only
    where `send_notification` returned True. `False` means no destination
    accepted it, and a row that records a send reaching nobody is a row a later
    re-delivery sweep would skip.
    """
    try:
        # Coerced per element rather than in one comprehension: a single bad id
        # from some future caller would otherwise raise before the first UPDATE
        # and cost the whole batch its stamp, logged only at WARNING. Every id
        # that is an id gets stamped.
        ids: list[int] = []
        for raw in notification_ids or []:
            try:
                ids.append(int(raw))
            except (TypeError, ValueError):
                logger.warning("mark_delivered skipping a non-numeric id %r", raw)
        if not ids:
            return
        now = db.iso_utc_now()
        for chunk in _chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                "UPDATE notifications SET last_delivered_at = ? "
                f"WHERE id IN ({placeholders})",
                [now, *chunk],
            )
    except Exception:
        logger.warning("mark_delivered failed (%r)", notification_ids, exc_info=True)


#: The `shared_kv` namespace a producer outside the daemon leaves its deliveries
#: in. Reserved (leading underscore), so no task reaches it through `kv`.
HANDOFF_NAMESPACE = "_notification_delivery"
_HANDOFF_PREFIX = "request:"
# Taken per pass; the gate runs every tick, so a longer queue drains over a few.
_HANDOFF_BATCH = 50


def hand_to_daemon(
    conn: sqlite3.Connection, results: Iterable[RaiseResult | None]
) -> None:
    """Leave the delivery of ``results`` to the daemon, in the caller's transaction.

    For a producer that is not the daemon: the web process holds no WhatsApp
    bridge, so its own send over a Baileys route is refused definitely and
    leaves a `failed` ledger row under `notification:<id>`, which refuses every
    later send under that key (ISSUE-702). Written on the caller's connection,
    so a producer that rolls back leaves no request behind, and nothing here
    opens a second connection under the caller's write lock.

    The push text and the delivery flags travel, since a producer may push less
    than the row holds (`_common.pushing_only`, #638); the daemon reads the user
    and the title off the row, so a request cannot reroute one. Never raises.
    """
    try:
        for result in results or []:
            if result is None or not result.deliver:
                continue
            value = json.dumps({
                "text": result.text,
                "purpose": result.purpose,
                "room_free": bool(result.room_free),
                "skip_surfaces": list(result.skip_surfaces),
                "episode": result.episode,
            })
            db.shared_kv_set(
                conn, HANDOFF_NAMESPACE,
                _HANDOFF_PREFIX + str(int(result.notification_id)), value, "producer",
            )
    except Exception:
        logger.warning("hand_to_daemon failed", exc_info=True)


def handoffs_pending(config: "Config") -> bool:
    """Whether a hand-off waits. One indexed read, for the dispatch loop.

    Raises `sqlite3.OperationalError` on a held lock, which the gate treats as
    "try next tick"; every other failure is False.
    """
    from pathlib import Path

    if not Path(config.db_path).exists():
        return False
    with db.get_db(config.db_path, busy_timeout_ms=_STALE_SWEEP_BUSY_TIMEOUT_MS) as conn:
        row = conn.execute(
            "SELECT 1 FROM shared_kv WHERE namespace = ? LIMIT 1",
            (HANDOFF_NAMESPACE,),
        ).fetchone()
    return row is not None


def _take_handoffs(config: "Config") -> list[RaiseResult]:
    """Remove up to a batch of requests and return what to send for them.

    Taken before the send, in one write transaction, so two passes never send
    one request twice and a request whose send keeps failing cannot repeat on
    every tick. A daemon stopped between the take and the send loses whatever
    of the batch it had not sent; the bell rows stand, as they do for any push
    that reached nobody.
    """
    taken: list[RaiseResult] = []
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        requests = conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? "
            "ORDER BY updated_at, key LIMIT ?",
            (HANDOFF_NAMESPACE, _HANDOFF_BATCH),
        ).fetchall()
        for request in requests:
            db.shared_kv_delete(conn, HANDOFF_NAMESPACE, request["key"])
            try:
                notification_id = int(request["key"][len(_HANDOFF_PREFIX):])
                flags = json.loads(request["value"])
                if not isinstance(flags, dict):
                    raise ValueError("not an object")
                text = flags.get("text")
                skip_surfaces = tuple(str(s) for s in flags.get("skip_surfaces") or ())
            except (TypeError, ValueError):
                logger.warning("dropping a malformed notification hand-off %r", request["key"])
                continue
            row = conn.execute(
                "SELECT user_id, title, body FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
            if row is None:
                continue
            purpose = flags.get("purpose")
            if purpose not in sources.DELIVERY_PURPOSES:
                purpose = sources.DEFAULT_PURPOSE
            if not isinstance(text, str):
                text = _delivery_text(row["title"], row["body"] or "")
            taken.append(RaiseResult(
                notification_id=notification_id,
                user_id=row["user_id"],
                deliver=True,
                text=text,
                title=row["title"],
                purpose=purpose,
                room_free=bool(flags.get("room_free")),
                skip_surfaces=skip_surfaces,
                episode=_episode(flags.get("episode")),
            ))
    return taken


def _episode(value: object) -> int:
    """A hand-off's episode; a request written before #1097 has none and is the first."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


def deliver_handed_off(config: "Config") -> None:
    """Send what producers outside the daemon handed over. Daemon side; never raises.

    :func:`deliver_pending` does the send, so a row closed in the meantime is
    skipped and `last_delivered_at` is stamped only on a send that reached
    somebody, exactly as for a producer in the daemon.
    """
    from pathlib import Path

    try:
        if not Path(config.db_path).exists():
            return
        while True:
            taken = _take_handoffs(config)
            if not taken:
                return
            deliver_pending(config, taken)
    except Exception:
        logger.warning("deliver_handed_off failed", exc_info=True)


def raise_notification(config: "Config", user_id: str, **kwargs) -> int | None:
    """Write and deliver in one call, on a connection of this function's own.

    For a caller that is **not** inside a write transaction. Every use must be
    justified in a comment naming why the caller holds no write lock — a caller
    that does hold one stalls for the full thirty-second busy timeout here, per
    notification, and the never-raises contract hides it.
    """
    try:
        with db.get_db(config.db_path) as conn:
            result = write_notification(conn, user_id, **kwargs)
        if result is None:
            return None
        deliver_pending(config, [result])
        return result.notification_id
    except Exception:
        logger.warning(
            "raise_notification failed (user=%r kwargs=%r)",
            user_id, sorted(kwargs), exc_info=True,
        )
        return None


# --- closing -------------------------------------------------------------


def resolve_notification(
    conn: sqlite3.Connection, user_id: str, source: str, dedup_key: str, *, by: str
) -> int:
    """Close the open row for `(user_id, source, dedup_key)`, if there is one.

    Idempotent: an already-closed row keeps the `resolved_at` / `resolved_by` of
    the surface that actually closed it.

    Returns how many rows it closed, so a producer that knows a row should have
    been there can say so. A close that matches nothing is otherwise invisible —
    the liveness pass eventually marks the row stale, and a broken close path
    then presents as "it went away on its own after a while" rather than as a
    defect. 0 is a normal answer for a repeat call.
    """
    try:
        now = db.iso_utc_now()
        cursor = conn.execute(
            "UPDATE notifications "
            "   SET state = 'resolved', resolved_at = ?, resolved_by = ?, "
            "       updated_at = ? "
            " WHERE user_id = ? AND source = ? AND dedup_key = ? AND state = 'open'",
            (now, by, now, user_id, source, dedup_key),
        )
        return cursor.rowcount or 0
    except Exception:
        logger.warning(
            "resolve_notification failed (user=%r source=%r key=%r)",
            user_id, source, dedup_key, exc_info=True,
        )
        return 0


def resolve_by_object(
    conn: sqlite3.Connection,
    user_id: str,
    source: str,
    object_type: str,
    object_id: str,
    *,
    by: str,
) -> int:
    """Close the open row a producer just closed the object of.

    `user_id` is first-class and required, and that is the whole point: panel
    ids come from the per-user health module DB, where every user has a panel
    `12`. Scoped by session user, never by a value from the request — inside the
    store as well as at the endpoint.

    Returns the number of rows closed, for the reason given on
    :func:`resolve_notification`. It matters more here: `object_id` is opaque
    `TEXT` written by the producer and matched with `str(object_id)`, so a
    producer that stored one rendering and closes with another matches nothing
    at all, silently and every time.
    """
    try:
        now = db.iso_utc_now()
        cursor = conn.execute(
            "UPDATE notifications "
            "   SET state = 'resolved', resolved_at = ?, resolved_by = ?, "
            "       updated_at = ? "
            " WHERE user_id = ? AND source = ? AND object_type = ? "
            "   AND object_id = ? AND state = 'open'",
            (now, by, now, user_id, source, object_type, str(object_id)),
        )
        return cursor.rowcount or 0
    except Exception:
        logger.warning(
            "resolve_by_object failed (user=%r source=%r %s=%r)",
            user_id, source, object_type, object_id, exc_info=True,
        )
        return 0


def dismiss(conn: sqlite3.Connection, notification_id: int, user_id: str,
            *, by: str = "web", accounts: Sequence[str] = ()) -> bool:
    """Dismiss a row the user cleared by hand. "Not now", not "never again".

    ``accounts`` are the others whose rows this reader may clear. The row is
    one, so clearing it clears it for everybody who reads it.

    Returns whether the row is the user's *at all* — so the endpoint can 404 an
    id belonging to someone else (never 403: the row's existence is not the
    other user's business to confirm) while a second dismiss of an
    already-dismissed row is still a 200.
    """
    try:
        owned, owners = _owned_by(user_id, accounts)
        row = _read(
            conn,
            f"SELECT id, state FROM notifications WHERE id = ? AND {owned}",
            [notification_id, *owners],
        ).fetchone()
        if row is None:
            return False
        if row["state"] == STATE_OPEN:
            now = db.iso_utc_now()
            conn.execute(
                "UPDATE notifications SET state = 'dismissed', resolved_at = ?, "
                f"resolved_by = ?, updated_at = ? WHERE id = ? AND {owned}",
                [now, by, now, notification_id, *owners],
            )
        return True
    except Exception:
        logger.warning(
            "dismiss failed (id=%r user=%r)", notification_id, user_id, exc_info=True
        )
        return False


def dismiss_many(
    conn: sqlite3.Connection, user_id: str, rendered: Sequence[tuple[int, str]],
    *, by: str = "web", accounts: Sequence[str] = (),
) -> int:
    """Dismiss the rendered rows, and return how many that closed.

    Takes the `(id, updated_at)` pairs the panel drew, as `mark_seen` does, so a
    row that fired again since stays open. Somebody else's row, a closed one and
    a changed one are skipped. Raises on failure, unlike `dismiss`: "0 closed"
    would read as done.
    """
    owned, owners = _owned_by(user_id, accounts)
    now = db.iso_utc_now()
    return sum(
        conn.execute(
            "UPDATE notifications SET state = 'dismissed', resolved_at = ?, "
            "resolved_by = ?, updated_at = ? "
            f"WHERE id = ? AND updated_at = ? AND state = 'open' AND {owned}",
            [now, by, now, notification_id, updated_at, *owners],
        ).rowcount
        for notification_id, updated_at in dict.fromkeys(rendered)
    )


def mark_stale(conn: sqlite3.Connection, notification_ids: list[int]) -> None:
    """Close rows whose resolver reported the underlying object gone.

    Ids come from the liveness pass, which has already scoped them to one user.
    """
    try:
        ids = [int(i) for i in notification_ids or []]
        if not ids:
            return None
        now = db.iso_utc_now()
        for chunk in _chunks(ids):
            placeholders = ",".join("?" for _ in chunk)
            conn.execute(
                "UPDATE notifications SET state = 'stale', resolved_at = ?, "
                "resolved_by = 'system', updated_at = ? "
                f"WHERE id IN ({placeholders}) AND state = 'open'",
                [now, now, *chunk],
            )
    except Exception:
        logger.warning("mark_stale failed (ids=%r)", notification_ids, exc_info=True)
    return None


def mark_seen(
    conn: sqlite3.Connection, user_id: str, seen: list[tuple[int, str]],
    *, accounts: Sequence[str] = (), keep_open: Collection[str] = (),
) -> None:
    """Stamp `seen_at`, and close the fire-and-forget rows that were rendered.

    Takes `(id, updated_at)` pairs, not bare ids. `seen_at` is stamped on every
    id belonging to the session user; rows whose source declares
    `auto_resolve_on_seen` are *additionally* resolved, but only where the
    stored `updated_at` still equals the one the client rendered.

    Without that version check two sequences close an occurrence nobody saw: a
    row bumped between the client's fetch and its POST (the bump does not
    deliver, so the new occurrence would vanish silently), and a late or retried
    POST arriving after the row was reopened and re-delivered.

    ``accounts`` are the others whose rows this reader is shown. Their rows are
    stamped and never closed, and nor are those of an account in ``keep_open``,
    which has other readers: one of them looking must not clear an alert for the
    rest. The caller names the reader there when that is what their account is.

    An id belonging to another user is skipped silently — a partial batch is not
    worth failing a panel open over. Both updates run on the caller's
    connection, so they land in one transaction.

    **Stamping never moves `updated_at`**, which is the sort key and the token
    the client hands back: moving it on a plain read would re-sort the panel
    under every other tab and invalidate the version they hold. The auto-resolve
    write does move it, along with every other close path — by then the row has
    left the open set, so there is no ordering left to disturb and no open-row
    version for another tab to match against.
    """
    try:
        wanted: dict[int, str] = {}
        for pair in seen or []:
            try:
                notification_id, rendered_at = pair
            except (TypeError, ValueError):
                continue
            if not isinstance(rendered_at, str):
                continue
            try:
                wanted[int(notification_id)] = rendered_at
            except (TypeError, ValueError):
                continue
        if not wanted:
            return None

        auto_sources = sources.auto_resolve_sources()
        kept = sources.kept_until_dismissed()
        shared = {*accounts, *keep_open}
        owned, owners = _owned_by(user_id, accounts)
        now = db.iso_utc_now()

        for chunk in _chunks(list(wanted)):
            placeholders = ",".join("?" for _ in chunk)
            rows = _read(
                conn,
                "SELECT id, user_id, source, dedup_key, state, updated_at FROM notifications "
                f"WHERE {owned} AND id IN ({placeholders})",
                [*owners, *chunk],
            ).fetchall()
            if not rows:
                continue

            mine = [r["id"] for r in rows]
            seen_placeholders = ",".join("?" for _ in mine)
            conn.execute(
                f"UPDATE notifications SET seen_at = ? WHERE id IN ({seen_placeholders})",
                [now, *mine],
            )

            closeable = [
                r["id"]
                for r in rows
                if r["source"] in auto_sources
                and r["user_id"] not in shared
                and not sources.is_kept_until_dismissed(r["source"], r["dedup_key"], kept)
                and r["state"] == STATE_OPEN
                and r["updated_at"] == wanted.get(r["id"])
            ]
            if closeable:
                close_placeholders = ",".join("?" for _ in closeable)
                conn.execute(
                    "UPDATE notifications SET state = 'resolved', resolved_at = ?, "
                    "resolved_by = 'web', updated_at = ? "
                    f"WHERE id IN ({close_placeholders})",
                    [now, now, *closeable],
                )
    except Exception:
        logger.warning("mark_seen failed (user=%r)", user_id, exc_info=True)
    return None


# --- sweeps --------------------------------------------------------------


def sweep_expired_alerts(conn: sqlite3.Connection) -> int:
    """Close open fire-and-forget rows older than the alert age. Returns the count.

    Ages from `updated_at`, so a row bumped yesterday is not an old row whatever
    its `created_at`. Object-backed sources are never swept here: their close
    condition is the object, not the clock.

    **A row whose source is not registered at all is deliberately exempt too**,
    and that is a decision rather than an oversight. `auto_resolve_sources()`
    reads the registry, so an unregistered source is in neither set and no clock
    closes its rows; `list_open` does not stale them either, since it falls back
    to stored text rather than calling a resolver that is not there. The
    alternative — sweeping them on the alert clock — was rejected: `_register_all`
    guards each import separately precisely so one broken resolver module costs
    only its own source, and this runs in the *scheduler* process, so a module
    that fails to import there and imports fine in the web process would silently
    close every open row of a live, object-backed source, fourteen days at a
    time, with the user's panel showing them the whole while. The failure modes
    are not symmetric: an unswept row renders from its stored title with a
    `status_note` and a working Dismiss, and the user can clear it in one click;
    a wrongly swept row is a held item nobody is told about again. `list_open`
    logs the source ids it could not resolve so the state is visible rather than
    merely tolerated.
    """
    try:
        auto_sources = sorted(sources.auto_resolve_sources())
        if not auto_sources:
            return 0
        kept = sources.kept_until_dismissed()
        cutoff = db.iso_utc_days_ago(NOTIFICATION_ALERT_MAX_AGE_DAYS)
        now = db.iso_utc_now()
        closed = 0
        for source in auto_sources:
            # `substr` rather than LIKE: a prefix carrying `_` or `%` would match
            # more than it names.
            prefixes = kept.get(source, ())
            exempt = "".join(
                " AND substr(dedup_key, 1, ?) != ?" for _ in prefixes
            )
            exempt_args = [v for p in prefixes for v in (len(p), p)]
            cursor = conn.execute(
                "UPDATE notifications SET state = 'resolved', resolved_at = ?, "
                "resolved_by = 'system', updated_at = ? "
                "WHERE state = 'open' AND source = ? AND updated_at < ?" + exempt,
                [now, now, source, cutoff, *exempt_args],
            )
            closed += cursor.rowcount or 0
        if closed:
            logger.info("notification alert sweep closed %d row(s)", closed)
        return closed
    except Exception:
        logger.warning("sweep_expired_alerts failed", exc_info=True)
        return 0


def sweep_retention(conn: sqlite3.Connection) -> int:
    """Delete closed rows past the retention window. Returns the count.

    Open rows are never deleted at any age — an object-backed item's close
    condition is the object. `COALESCE` because a row closed by an older version
    may carry no `resolved_at`.
    """
    try:
        cutoff = db.iso_utc_days_ago(NOTIFICATION_RETENTION_DAYS)
        placeholders = ",".join("?" for _ in CLOSED_STATES)
        deleted = 0
        # Chunked, because the first run after a long accumulation deletes the
        # whole backlog and this runs in the scheduler's cleanup pass, where one
        # large statement holds the write lock while every reader waits out its
        # busy timeout. `.claude/rules/scheduler.md` records the same hazard for
        # `prune_old_usage`. A `LIMIT` subselect rather than `DELETE … LIMIT`,
        # which needs a compile-time option SQLite does not always carry.
        while True:
            cursor = conn.execute(
                "DELETE FROM notifications WHERE id IN ("
                f"  SELECT id FROM notifications WHERE state IN ({placeholders}) "
                "    AND COALESCE(resolved_at, updated_at) < ? LIMIT ?"
                ")",
                [*CLOSED_STATES, cutoff, _RETENTION_DELETE_CHUNK],
            )
            removed = cursor.rowcount or 0
            deleted += removed
            if removed < _RETENTION_DELETE_CHUNK:
                break
        if deleted:
            logger.info("notification retention sweep deleted %d row(s)", deleted)
        return deleted
    except Exception:
        logger.warning("sweep_retention failed", exc_info=True)
        return 0


# --- read path -----------------------------------------------------------


def _owned_by(user_id: str, accounts: Sequence[str]) -> tuple[str, list[str]]:
    """The rows one reader is shown: their own, and those of ``accounts``."""
    owners = list(dict.fromkeys((user_id, *accounts)))
    return f"user_id IN ({','.join('?' for _ in owners)})", owners


def counted_rows(user_id: str, accounts: Sequence[str] = ()) -> tuple[str, list[str]]:
    """The WHERE clause for the rows a number is made of, and its parameters.

    The one definition: the bell, the stream's frame and the app badge
    (`push.preferences.push_badge_count`) have to agree.
    """
    owned, owners = _owned_by(user_id, accounts)
    return f"{owned} AND state = 'open' AND NOT {_QUIET_SQL}", owners


def counts(
    conn: sqlite3.Connection, user_id: str, *, accounts: Sequence[str] = (),
    strict: bool = False,
) -> dict[str, int]:
    """`{"open": N, "actionable": M}` — plain SQL, no resolvers.

    ``accounts`` are the others this reader reads for, their rows included.

    The bell polls this every thirty seconds, and a resolver pass on a timer
    would open per-user module DBs repeatedly. So it is exact immediately after
    any panel open (which runs the liveness pass) and can briefly over-count
    between one panel open and the next if a producer missed a close.

    **`strict=True` is the one exception to this module's never-raises rule,
    and it exists because zero is a meaningful answer here.** Everywhere else a
    swallowed failure costs a caller nothing — a producer's row is not written,
    a sweep does not run — but a caller that publishes this pair *pushes* the
    zero, and "you have nothing waiting" is a claim, not an absence. The room
    stream's `notifications` frame is that caller: it diffs against a baseline,
    so a `{0, 0}` returned for a two-second busy timeout differs from the real
    counts, goes out as a frame, and blanks the bell over items still waiting.
    Its two sibling readers on the same tick already let `OperationalError`
    through for exactly this reason, and the generator skips the tick. The
    default stays False so every existing caller is unchanged.
    """
    try:
        counted, owners = counted_rows(user_id, accounts)
        row = _read(
            conn,
            "SELECT COUNT(*) AS open_count, "
            "       COALESCE(SUM(actionable), 0) AS actionable_count "
            f"  FROM notifications WHERE {counted}",
            owners,
        ).fetchone()
        return {
            "open": int(row["open_count"] or 0),
            "actionable": int(row["actionable_count"] or 0),
        }
    except Exception:
        if strict:
            raise
        logger.warning("notification counts failed (user=%r)", user_id, exc_info=True)
        return {"open": 0, "actionable": 0}


def _fallback(row: NotificationRow, note: str) -> ResolvedNotification:
    """Stored text, no actions, and a note saying why. Never hidden — a row
    nobody can explain is still one the user should be able to clear.

    Rendered `actionable` is False whatever the stored column says: there are no
    actions here and there is no way to produce any, so leaving the flag set
    would file the row under "Needs action" with nothing to act on. The stored
    column keeps the write-time answer — this is only how it renders today.
    """
    return ResolvedNotification(
        id=row.id,
        source=row.source,
        severity=row.severity,
        actionable=False,
        title=row.title,
        body=row.body,
        link=None,
        occurrences=row.occurrences,
        created_at=row.created_at,
        updated_at=row.updated_at,
        seen_at=row.seen_at,
        object_type=row.object_type,
        object_id=row.object_id,
        actions=(),
        status_note=note,
        needs_action=row.actionable,
        quiet=row.dedup_key.startswith(sources.QUIET_PREFIX),
    )


def _rendered(row: NotificationRow, view: NotificationView) -> ResolvedNotification:
    severity = view.severity if view.severity in sources.SEVERITIES else row.severity
    # `actionable` is the *rendered* answer, not the stored one, exactly as in
    # `_fallback` and for the same reason: a view with no actions filed under
    # "Needs action" is a row the user is told to act on with no way to act. A
    # resolver returns an empty tuple for a real state — a draft mid-send is the
    # live case, and a `sending` row is terminal if the process died between the
    # claim and the finalize, so without this it would sit in that filter
    # forever. The stored column keeps the write-time answer.
    actionable = row.actionable and bool(view.actions)
    return ResolvedNotification(
        id=row.id,
        source=row.source,
        severity=severity,
        actionable=actionable,
        title=view.title or row.title,
        body=view.body if view.body is not None else row.body,
        link=view.link,
        occurrences=row.occurrences,
        created_at=row.created_at,
        updated_at=row.updated_at,
        seen_at=row.seen_at,
        object_type=row.object_type,
        object_id=row.object_id,
        actions=tuple(view.actions or ()),
        status_note=view.status_note,
        dismissible=view.dismissible,
        needs_action=row.actionable if view.needs_action is None else view.needs_action,
        approval=view.approval,
        quiet=row.dedup_key.startswith(sources.QUIET_PREFIX),
    )


@dataclass(frozen=True)
class _Scan:
    """One account's open rows, rendered, the ones to keep first."""

    items: list[ResolvedNotification]
    truncated: bool


def _held_open(row: NotificationRow, view: NotificationView) -> NotificationView:
    """``view`` on an account with other readers, where being seen closes
    nothing: the source's own note may say it does, and Dismiss is what will."""
    if row.source not in sources.auto_resolve_sources() or sources.is_kept_until_dismissed(
        row.source, row.dedup_key, sources.kept_until_dismissed(),
    ):
        return view
    return replace(view, status_note=_KEPT_OPEN_NOTE if view.status_note else None)


def _scan_open(
    config: "Config", conn: sqlite3.Connection, owner: str, *, held_open: bool,
    from_account: dict[str, str] | None = None,
) -> _Scan:
    """Resolve every open row of ``owner`` (to `LIVENESS_SCAN_MAX`), closing the
    dead ones. ``from_account`` names the owner when somebody else is reading.

    Quiet rows come last, and another account's questions first, so that a busy
    mailbox costs neither limit a row somebody has to answer.
    """
    questions_first = "actionable DESC, " if from_account else ""
    rows = _read(
        conn,
        "SELECT * FROM notifications WHERE user_id = ? AND state = 'open' "
        f"ORDER BY {_QUIET_SQL}, {questions_first}updated_at DESC, id DESC LIMIT ?",
        (owner, LIVENESS_SCAN_MAX),
    ).fetchall()

    items: list[ResolvedNotification] = []
    dead: list[int] = []
    unregistered: set[str] = set()

    for raw in rows:
        row = _row_to_notification(raw)
        resolver = sources.get_resolver(row.source)
        if resolver is None:
            unregistered.add(row.source)
            items.append(_fallback(row, _UNREGISTERED_NOTE))
            continue
        # The whole per-row pass is guarded, not just the `resolve` call:
        # a view is a resolver-supplied object, so validating and rendering
        # it are equally capable of raising on a malformed one (a `None`
        # action tuple is enough). Outside this block that lands in
        # `list_open`'s handler and returns an empty panel for the user —
        # one broken source blanking the bell for everything else.
        try:
            view = resolver.resolve(config, conn, row)
            if view is None:
                dead.append(row.id)
                continue
            bad = sources.invalid_paths(view)
            if bad:
                logger.error(
                    "notification resolver %r emitted an unsafe path on row %s: %s",
                    row.source, row.id, "; ".join(bad),
                )
                items.append(_fallback(row, _UNRENDERABLE_NOTE))
                continue
            if held_open:
                view = _held_open(row, view)
            if from_account:
                view = keepers.view_for_keeper(conn, row, view, from_account["label"])
            items.append(_rendered(row, view))
        except Exception:
            logger.warning(
                "notification resolver %r failed on row %s",
                row.source, row.id, exc_info=True,
            )
            items.append(_fallback(row, _UNRENDERABLE_NOTE))

    if unregistered:
        # Once per panel open, not once per row. Every registered source
        # ships with the package, so in practice this means a resolver module
        # that failed to import — which `_register_all` logs at ERROR and then
        # contains, so nothing else says the rows went dumb. It is also the
        # only visible sign of a row whose source was removed in an upgrade,
        # since neither sweep will ever close one; see `sweep_expired_alerts`
        # for why that exemption is deliberate.
        logger.warning(
            "notification rows for user %r name unregistered source(s) %s; "
            "they render from stored text with no actions and no sweep will "
            "close them",
            owner, ", ".join(sorted(unregistered)),
        )

    if dead:
        _sweep_stale(config, conn, dead)

    if from_account:
        items = [replace(item, from_account=from_account) for item in items]
    return _Scan(items, truncated=len(rows) >= LIVENESS_SCAN_MAX)


def _newest_first(items: list[ResolvedNotification]) -> list[ResolvedNotification]:
    return sorted(items, key=lambda item: (item.updated_at, item.id), reverse=True)


def list_open(
    config: "Config",
    conn: sqlite3.Connection,
    user_id: str,
    *,
    accounts: Sequence[str] = (),
    keep_open: Collection[str] = (),
    filter: str = "all",
    limit: int = 50,
) -> tuple[list[ResolvedNotification], int]:
    """The panel payload: `(rendered rows, total open after the stale sweep)`.

    Two passes, and the split is what makes the badge honest:

    1. **Liveness** over the whole open set (to `LIVENESS_SCAN_MAX`). Every open
       row gets its resolver called; rows returning `None` are collected and
       marked `stale`. It has to cover the whole set rather than just what
       renders, because the rows most likely to have dead objects are the oldest
       ones — exactly the ones a render-bounded sweep never reaches.
    2. **Render** over the survivors: filter, newest `updated_at` first, take
       `limit`.

    ``accounts`` are the others this reader reads for (`keepers`). Each is
    scanned on its own and renders at most `KEPT_RENDER_MAX`, so a flood there
    leaves the reader's own rows both of their limits. ``keep_open`` is as in
    :func:`mark_seen`.

    A resolver that raises degrades its own row to stored text and nothing else.
    A view carrying a URL that fails the allowlist is downgraded the same way and
    logged at ERROR — that check runs here, at runtime, on every view, because a
    test against a synthetic row cannot falsify the property it claims to
    protect.

    `total_open` is the honest open count, not the filtered or truncated one,
    and leaves quiet rows out as :func:`counts` does: the client derives both
    tab labels from it and the returned rows.
    """
    from istota.groups.policy import user_label

    try:
        # Coerced before the clamp rather than inside it: a `?limit=` arriving
        # unparsed from a query string would otherwise raise into the handler
        # below and return an empty list, which reads to the user as "nothing is
        # waiting on you" rather than as a bad request.
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 50
        limit = max(1, min(limit, LIVENESS_SCAN_MAX))

        def shown(scan: _Scan, most: int) -> list[ResolvedNotification]:
            wanted = scan.items
            if filter == "action":
                wanted = [item for item in wanted if item.actionable]
            return wanted[:most]

        own = _scan_open(config, conn, user_id, held_open=user_id in keep_open)
        scans = [own]
        rendered = shown(own, limit)
        kept: list[ResolvedNotification] = []
        for account in dict.fromkeys(accounts):
            if account == user_id:
                continue
            label = user_label(config, account)["display_name"]
            scan = _scan_open(config, conn, account, held_open=True,
                              from_account={"id": account, "label": label})
            scans.append(scan)
            kept.extend(shown(scan, min(limit, KEPT_RENDER_MAX)))
        # The page is reported back as one `seen` batch, which is capped at the
        # same number.
        rendered.extend(_newest_first(kept)[:LIVENESS_SCAN_MAX - len(rendered)])

        # Counted from what the pass actually observed, not re-queried. The
        # sweep runs on its own connection and commits, so a re-query would
        # already exclude the dead rows and subtracting them again would
        # under-count — and it would report the wrong number in the other
        # direction whenever the sweep was dropped on contention. Only a
        # truncated scan has to ask the DB, and there the badge is allowed to
        # over-count: 500 open rows is itself a fault to investigate.
        total_open = sum(not item.quiet for scan in scans for item in scan.items)
        if any(scan.truncated for scan in scans):
            total_open = max(counts(conn, user_id, accounts=accounts)["open"], total_open)
        return _newest_first(rendered), total_open
    except Exception:
        logger.warning("list_open failed (user=%r)", user_id, exc_info=True)
        return [], 0


def _sweep_stale(
    config: "Config", conn: sqlite3.Connection, notification_ids: list[int]
) -> None:
    """Close dead rows, on whichever connection can actually write them.

    The ordinary case is the panel-open GET: the reader holds no write lock, so
    the sweep goes on a second connection with a short lock budget rather than
    waiting the default thirty seconds on the scheduler's. Dropping it on
    contention is fine — it runs again next time — so that failure is swallowed.

    **Unless the caller is already in a transaction**, in which case a second
    connection is the one thing that cannot work: it would wait out the full
    2s budget on the caller's own write lock, fail, and leave the rows open
    while the panel reports them gone. The caller holds the lock, so the write
    is free on their connection; it commits when their transaction does.
    """
    if conn.in_transaction:
        mark_stale(conn, notification_ids)
        return
    try:
        with db.get_db(
            config.db_path, busy_timeout_ms=_STALE_SWEEP_BUSY_TIMEOUT_MS
        ) as own:
            mark_stale(own, notification_ids)
    except Exception:
        logger.warning(
            "notification stale sweep skipped (%d row(s))",
            len(notification_ids), exc_info=True,
        )


__all__ = [
    "CLOSED_STATES",
    "HANDOFF_NAMESPACE",
    "KEPT_RENDER_MAX",
    "LIVENESS_SCAN_MAX",
    "NOTIFICATION_ALERT_MAX_AGE_DAYS",
    "NOTIFICATION_RETENTION_DAYS",
    "RaiseResult",
    "ResolvedNotification",
    "STATE_DISMISSED",
    "STATE_OPEN",
    "STATE_RESOLVED",
    "STATE_STALE",
    "counted_rows",
    "counts",
    "take_pending_pushes",
    "clear_push_pending",
    "release_push",
    "deliver_handed_off",
    "deliver_pending",
    "dismiss",
    "dismiss_many",
    "hand_to_daemon",
    "handoffs_pending",
    "list_open",
    "mark_delivered",
    "mark_seen",
    "mark_stale",
    "raise_notification",
    "resolve_by_object",
    "resolve_notification",
    "sweep_expired_alerts",
    "sweep_retention",
    "write_notification",
]
