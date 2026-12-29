"""A check of a mailbox, handed from the web process to the daemon and answered.

The web process signs in to no mail server. A route leaves a request here, a
gate in the daemon answers it on its next tick, and the page polls for the
answer. A request stays until it is answered, so a daemon restarted meanwhile
answers it on the next tick.

Two callers, each with a `Queue` of its own: a connected account's connection
test (`mail/account_tests.py`) and the probe of the bot's mailbox
(`mail/probe.py`). Each is a reserved ``shared_kv`` namespace, written by the
web route and the daemon and never by a task. Keys are ``request:<id>``,
``answered:<id>`` and ``recent:<user_id>``, the last holding the times of that
user's requests in the past hour for the hourly cap. An answer is removed when
its owner reads it.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

REQUEST_PREFIX = "request:"
_ANSWERED_PREFIX = "answered:"
_RECENT_PREFIX = "recent:"
# The poll runs on the scheduler's dispatch loop every tick, so a held write
# lock skips the tick rather than stalling it.
POLL_BUSY_MS = 2000
_ANSWER_RETENTION = "-1 day"
_REQUEST_ID = re.compile(r"^[0-9a-f]{16}$")
_WINDOW_SECONDS = 3600

PENDING = "pending"
ANSWERED = "answered"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Queue:
    namespace: str
    #: What the log lines are called: ``<log_name>_answered`` and so on.
    log_name: str
    #: One request waiting for the whole installation, rather than one per user.
    one_for_all: bool = False
    #: Whether a stored request has what the caller put in it.
    valid: Callable[[dict], bool] = lambda request: True


class TooManyRequests(Exception):
    """A request is already waiting for the daemon."""


class RateLimited(Exception):
    """The user has asked for the most allowed in the past hour."""

    def __init__(self, retry_after: int):
        super().__init__(f"retry after {retry_after}s")
        self.retry_after = retry_after


def _now_text() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _recent_times(value: str | None, now: float) -> list[float]:
    try:
        times = json.loads(value) if value else []
    except ValueError:
        times = []
    if not isinstance(times, list):
        return []
    return sorted(t for t in times
                  if isinstance(t, (int, float)) and now - _WINDOW_SECONDS < t <= now)


def request(
    config: "Config", queue: Queue, user_id: str, fields: dict, *, max_per_hour: int,
    now: float | None = None,
) -> str:
    """Leave a request with ``fields`` for the daemon's next tick. Returns its id.

    Raises `TooManyRequests` while one is waiting (the user's, or anybody's for
    a ``one_for_all`` queue), and `RateLimited` past ``max_per_hour`` of the
    user's in the past hour.
    """
    from istota import db

    now = time.time() if now is None else now
    request_id = uuid.uuid4().hex[:16]
    value = {"id": request_id, "user_id": user_id, **fields, "at": _now_text()}
    with db.get_db(config.db_path) as conn:
        # One write transaction from the counts, so two clicks cannot both
        # take the last slot.
        conn.execute("BEGIN IMMEDIATE")
        for row in conn.execute(
            "SELECT value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (queue.namespace, REQUEST_PREFIX + "%"),
        ):
            try:
                owner = json.loads(row["value"]).get("user_id")
            except (ValueError, AttributeError):
                continue
            if queue.one_for_all or owner == user_id:
                raise TooManyRequests(user_id)
        recent = db.shared_kv_get(conn, queue.namespace, _RECENT_PREFIX + user_id)
        times = _recent_times(recent["value"] if recent else None, now)
        if len(times) >= max_per_hour:
            oldest = times[len(times) - max_per_hour]
            raise RateLimited(max(1, int(oldest + _WINDOW_SECONDS - now)))
        times.append(now)
        db.shared_kv_set(conn, queue.namespace, _RECENT_PREFIX + user_id,
                         json.dumps(times), "web")
        db.shared_kv_set(conn, queue.namespace, REQUEST_PREFIX + request_id,
                         json.dumps(value), "web")
    return request_id


def requests_pending(config: "Config", queue: Queue) -> bool:
    """Whether any request is waiting. One indexed read, for the dispatch loop."""
    if not Path(config.db_path).exists():
        return False
    from istota import db

    with db.get_db(config.db_path, busy_timeout_ms=POLL_BUSY_MS) as conn:
        row = conn.execute(
            "SELECT 1 FROM shared_kv WHERE namespace = ? AND key LIKE ? LIMIT 1",
            (queue.namespace, REQUEST_PREFIX + "%"),
        ).fetchone()
    return row is not None


def take_pending(config: "Config", queue: Queue) -> dict | None:
    """The oldest waiting request, left in place until it is answered.

    A value that is not a request is removed rather than returned, so one bad
    row cannot block the queue behind it.
    """
    if not Path(config.db_path).exists():
        return None
    from istota import db

    with db.get_db(config.db_path) as conn:
        while True:
            row = conn.execute(
                "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ? "
                "ORDER BY updated_at, key LIMIT 1",
                (queue.namespace, REQUEST_PREFIX + "%"),
            ).fetchone()
            if row is None:
                return None
            try:
                found = json.loads(row["value"])
            except ValueError:
                found = None
            if (isinstance(found, dict) and found.get("id")
                    and isinstance(found.get("user_id"), str) and queue.valid(found)):
                return found
            logger.warning("%s_request_dropped key=%s", queue.log_name, row["key"])
            db.shared_kv_delete(conn, queue.namespace, row["key"])


def record_answer(config: "Config", queue: Queue, request: dict, result: dict) -> None:
    """Record a request's answer and remove the request, in one transaction,
    pruning answers nobody collected. Never raises."""
    from istota import db

    request_id = request["id"]
    value = json.dumps({
        "id": request_id, "user_id": request.get("user_id", ""),
        "at": _now_text(), "result": result,
    })
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM shared_kv WHERE namespace = ? AND key LIKE ? "
                "AND updated_at < datetime('now', ?)",
                (queue.namespace, _ANSWERED_PREFIX + "%", _ANSWER_RETENTION),
            )
            db.shared_kv_set(conn, queue.namespace, _ANSWERED_PREFIX + request_id,
                             value, "daemon")
            db.shared_kv_delete(conn, queue.namespace, REQUEST_PREFIX + request_id)
    except Exception as exc:  # noqa: BLE001 - a record of the check, not the check
        logger.warning("%s_answer_unwritten id=%s err=%s",
                       queue.log_name, request_id, type(exc).__name__)


def read_answer(config: "Config", queue: Queue, user_id: str, request_id: str) -> dict:
    """Where one of ``user_id``'s requests stands: ``{"status": "pending"}``,
    ``{"status": "answered", "result": ...}`` (removed once read), or
    ``{"status": "unknown"}``, which is also what another user's id reads."""
    from istota import db

    if not isinstance(request_id, str) or not _REQUEST_ID.match(request_id):
        return {"status": UNKNOWN}
    with db.get_db(config.db_path) as conn:
        for state, prefix in ((ANSWERED, _ANSWERED_PREFIX), (PENDING, REQUEST_PREFIX)):
            row = db.shared_kv_get(conn, queue.namespace, prefix + request_id)
            if row is None:
                continue
            try:
                value = json.loads(row["value"])
            except ValueError:
                continue
            if not isinstance(value, dict) or value.get("user_id") != user_id:
                continue
            if state == ANSWERED:
                db.shared_kv_delete(conn, queue.namespace, prefix + request_id)
                return {"status": ANSWERED, "result": value.get("result")}
            return {"status": PENDING}
    return {"status": UNKNOWN}


def answer_pending(
    config: "Config", queue: Queue, run: Callable[[dict], dict], failed: Callable[[], dict],
) -> None:
    """Answer every waiting request with ``run``, oldest first, and one whose
    ``run`` raises with ``failed``. Never raises."""
    answered: set[str] = set()
    while True:
        try:
            found = take_pending(config, queue)
        except Exception:  # noqa: BLE001 - the gate retries on the next tick
            logger.warning("%s_queue_unreadable", queue.log_name, exc_info=True)
            return
        # A request seen twice is one whose answer could not be written; leave
        # it for the next tick rather than spinning on it.
        if found is None or found["id"] in answered:
            return
        answered.add(found["id"])
        try:
            result = run(found)
        except Exception as exc:  # noqa: BLE001 - the next request must still be answered
            logger.error("%s_failed id=%s err=%s", queue.log_name, found["id"], type(exc).__name__)
            result = failed()
        logger.info("%s_answered id=%s user=%s ok=%s", queue.log_name, found["id"],
                    found["user_id"], result.get("ok"))
        record_answer(config, queue, found, result)
