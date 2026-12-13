"""Per-user wake-up requests in a reserved `shared_kv` namespace.

The money hand-offs from the web process to the daemon (the classifier pass in
`classify_requests`, statement conversion in `convert_requests`) leave a
request here and the daemon's gate runs one background thread per user with a
request. The work list lives in the user's `money.db`; a request only says
that a user has work. These are the namespace-generic halves those callers
share, each taking the namespace and, where it logs, the caller's log-event
prefix.

Keys are `request:<user_id>:<item_id>` and, once answered,
`answered:<user_id>:<item_id>`: item ids count per user database, so two
users' first items share an id. A request's value is a JSON object naming its
user. `answered:` keys exist only so a gate does not pick a request up twice;
`sweep_answered` removes them after a day.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

REQUEST_PREFIX = "request:"
ANSWERED_PREFIX = "answered:"
ANSWER_RETENTION = timedelta(hours=24)
# The poll runs on the scheduler's dispatch loop every tick, so a held write
# lock skips the tick rather than stalling it.
_POLL_BUSY_MS = 2000
# shared_kv.updated_at is written by SQLite's datetime('now').
_KV_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


SOURCE_TYPE = "money"


def narrow_completer(
    config: "Config", user_id: str, *, model: str, timeout: float, origin: str, label: str,
) -> Callable[[str], str | None]:
    """A completer that builds `executor.build_narrow_completer` afresh for
    each call, since a native provider closes after its call."""

    def _call(prompt: str) -> str | None:
        from istota import executor

        completer = executor.build_narrow_completer(
            config, user_id=user_id, source_type=SOURCE_TYPE, model=model,
            timeout=timeout, origin=origin, label=label,
        )
        return completer(prompt)

    return _call


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_key(user_id: str, item_id: int) -> str:
    return f"{REQUEST_PREFIX}{user_id}:{item_id}"


def parse(value: str) -> dict | None:
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def user_requests(conn: sqlite3.Connection, namespace: str, user_id: str) -> dict[str, dict]:
    out = {}
    for row in conn.execute(
        "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
        (namespace, REQUEST_PREFIX + "%"),
    ):
        request = parse(row["value"])
        if request is not None and request.get("user_id") == user_id:
            out[row["key"]] = request
    return out


def queue_request(
    config: "Config", namespace: str, user_id: str, item_id: int, fields: dict,
    *, max_pending: int,
) -> str | None:
    """Write `user_id`'s request for `item_id`, its value `{"user_id", **fields,
    "at"}`. Returns the key, or None when the user already holds
    `max_pending` other requests in `namespace`."""
    from istota import db

    key = request_key(user_id, item_id)
    value = json.dumps({"user_id": user_id, **fields, "at": now()})
    with db.get_db(config.db_path) as conn:
        # One write transaction from the count, so two callers cannot both
        # take the last slot.
        conn.execute("BEGIN IMMEDIATE")
        held = user_requests(conn, namespace, user_id)
        if key not in held and len(held) >= max_pending:
            return None
        db.shared_kv_set(conn, namespace, key, value, "money")
    return key


def pending_users(config: "Config", namespace: str, *, log_prefix: str) -> list[str]:
    """The users with a request waiting. One indexed read, for the dispatch loop.

    A value that names no user is removed rather than kept, so one bad row
    cannot stay in the queue.
    """
    if not Path(config.db_path).exists():
        return []
    from istota import db

    users: set[str] = set()
    bad: list[str] = []
    with db.get_db(config.db_path, busy_timeout_ms=_POLL_BUSY_MS) as conn:
        for row in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (namespace, REQUEST_PREFIX + "%"),
        ):
            request = parse(row["value"])
            user_id = request.get("user_id") if request else None
            if isinstance(user_id, str) and user_id:
                users.add(user_id)
            else:
                bad.append(row["key"])
        for key in bad:
            logger.warning("%s_request_dropped key=%s", log_prefix, key)
            db.shared_kv_delete(conn, namespace, key)
    return sorted(users)


def record_answered(config: "Config", namespace: str, user_id: str, *, log_prefix: str) -> None:
    """Move every request `user_id` holds in `namespace` to `answered:`. Never raises."""
    from istota import db

    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            for key, request in user_requests(conn, namespace, user_id).items():
                answered = ANSWERED_PREFIX + key[len(REQUEST_PREFIX):]
                db.shared_kv_set(
                    conn, namespace, answered,
                    json.dumps({**request, "answered_at": now()}), "daemon",
                )
                db.shared_kv_delete(conn, namespace, key)
    except Exception as exc:  # noqa: BLE001 - the work is done whatever this says
        logger.warning("%s_answer_unwritten user=%s err=%s", log_prefix, user_id, exc)


def sweep_answered(
    config: "Config", namespace: str, user_id: str, *, now: datetime | None = None,
    max_age: timedelta = ANSWER_RETENTION,
) -> int:
    """Delete `user_id`'s answered keys older than `max_age`. Returns how many."""
    from istota import db

    if not Path(config.db_path).exists():
        return 0
    cutoff = ((now or datetime.now(timezone.utc)) - max_age).strftime(_KV_TIME_FORMAT)
    swept = 0
    with db.get_db(config.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute(
            "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ?"
            " AND updated_at < ?",
            (namespace, ANSWERED_PREFIX + "%", cutoff),
        ).fetchall():
            answered = parse(row["value"])
            if answered is not None and answered.get("user_id") == user_id:
                db.shared_kv_delete(conn, namespace, row["key"])
                swept += 1
    return swept
