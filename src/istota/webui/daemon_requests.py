"""Work the web process leaves for the daemon, with the answer it waits for.

A reserved `shared_kv` namespace per kind of work, written by the web route and
the daemon and never by a task. Keys are `request:<id>` and `answered:<id>`. A
request names its user and stays until it is answered, so a daemon restarted
mid-run answers it on its next tick. An answer is removed when its owner reads
it; one never collected is pruned after a day, and an answer to a request taken
back is not written. Callers: `health/extract_requests.py`,
`health/explain_requests.py` and `webui/avatar_requests.py`.

An upload that goes with a request is staged in a daemon-private directory
(`sandbox/daemon_staging.py`), which both containers see through `/data` and no
task binds. The request carries the file's bare name, never a path, and
`read_staged` opens it once without following a link.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
import tempfile
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from istota.sandbox.daemon_staging import staging_dir

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

REQUEST_PREFIX = "request:"
ANSWERED_PREFIX = "answered:"
# The poll runs on the scheduler's dispatch loop every tick, so a held write
# lock skips the tick rather than stalling it.
_POLL_BUSY_MS = 2000
_ANSWER_RETENTION = "-1 day"

PENDING = "pending"
ANSWERED = "answered"
UNKNOWN = "unknown"


class TooManyRequests(Exception):
    """The user already has as many requests waiting as one user may."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the queue --------------------------------------------------------------


def queue(
    config: "Config", namespace: str, user_id: str, fields: dict, *, max_pending: int,
) -> str:
    """Leave one request of `user_id`'s. Returns its id, or raises `TooManyRequests`."""
    from istota import db

    request_id = uuid.uuid4().hex[:16]
    request = {"id": request_id, "user_id": user_id, "at": _now(), **fields}
    with db.get_db(config.db_path) as conn:
        # One write transaction from the count, so two uploads cannot both
        # take the last slot.
        conn.execute("BEGIN IMMEDIATE")
        pending = 0
        for row in conn.execute(
            "SELECT value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (namespace, REQUEST_PREFIX + "%"),
        ):
            try:
                owner = json.loads(row["value"]).get("user_id")
            except (ValueError, AttributeError):
                continue
            if owner == user_id:
                pending += 1
        if pending >= max_pending:
            raise TooManyRequests(user_id)
        db.shared_kv_set(conn, namespace, REQUEST_PREFIX + request_id,
                         json.dumps(request), "web")
    return request_id


def withdraw(config: "Config", namespace: str, request_id: str) -> bool:
    """Take back a request nobody will wait for. Whether it was still waiting."""
    from istota import db

    with db.get_db(config.db_path) as conn:
        return bool(db.shared_kv_delete(conn, namespace, REQUEST_PREFIX + request_id))


def still_waiting(conn, namespace: str, request_id: str) -> bool:
    """Whether a request has not been taken back."""
    from istota import db

    return db.shared_kv_get(conn, namespace, REQUEST_PREFIX + request_id) is not None


def requests_pending(
    config: "Config", namespace: str, *, older_than_seconds: int | None = None,
) -> bool:
    """Whether any request is waiting, or a row of either kind is older than
    `older_than_seconds`. One indexed read, for the dispatch loop."""
    if not Path(config.db_path).exists():
        return False
    from istota import db

    # A NULL modifier makes `datetime` NULL, so then no row counts as old.
    age = None if older_than_seconds is None else f"-{older_than_seconds} seconds"
    with db.get_db(config.db_path, busy_timeout_ms=_POLL_BUSY_MS) as conn:
        row = conn.execute(
            "SELECT 1 FROM shared_kv WHERE namespace = ? "
            "AND (key LIKE ? OR updated_at < datetime('now', ?)) LIMIT 1",
            (namespace, REQUEST_PREFIX + "%", age),
        ).fetchone()
    return row is not None


def clear_older(config: "Config", namespace: str, seconds: int) -> None:
    """Remove requests and answers older than `seconds`, for a namespace whose
    web half has stopped waiting by then."""
    from istota import db

    with db.get_db(config.db_path) as conn:
        conn.execute(
            "DELETE FROM shared_kv WHERE namespace = ? AND updated_at < datetime('now', ?)",
            (namespace, f"-{seconds} seconds"),
        )


def next_request(config: "Config", namespace: str) -> dict | None:
    """The oldest pending request, left in place until it is answered.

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
                (namespace, REQUEST_PREFIX + "%"),
            ).fetchone()
            if row is None:
                return None
            try:
                request = json.loads(row["value"])
            except ValueError:
                request = None
            if isinstance(request, dict) and request.get("id"):
                return request
            logger.warning("daemon_request_dropped namespace=%s key=%s", namespace, row["key"])
            db.shared_kv_delete(conn, namespace, row["key"])


def record_answered(config: "Config", namespace: str, request: dict, result: dict) -> None:
    """Record a request's result and remove the request, in one transaction,
    pruning answers nobody collected. A request taken back meanwhile gets none,
    since nobody would read it. Never raises."""
    from istota import db

    request_id = request["id"]
    value = json.dumps({
        "id": request_id, "user_id": request.get("user_id", ""),
        "at": _now(), "result": result,
    })
    try:
        with db.get_db(config.db_path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM shared_kv WHERE namespace = ? AND key LIKE ? "
                "AND updated_at < datetime('now', ?)",
                (namespace, ANSWERED_PREFIX + "%", _ANSWER_RETENTION),
            )
            if db.shared_kv_delete(conn, namespace, REQUEST_PREFIX + request_id):
                db.shared_kv_set(conn, namespace, ANSWERED_PREFIX + request_id, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record of the run, not the run
        logger.warning(
            "daemon_answer_unwritten namespace=%s id=%s err=%s", namespace, request_id, exc,
        )


def request_state(config: "Config", namespace: str, user_id: str, request_id: str) -> dict:
    """Where one of `user_id`'s requests stands: `pending`, `answered` with its
    result, which removes it, or `unknown`, as another user's request is."""
    from istota import db

    # The request first: the daemon swaps it for the answer in one transaction,
    # and read the other way round that swap could hide both.
    with db.get_db(config.db_path) as conn:
        for state, prefix in ((PENDING, REQUEST_PREFIX), (ANSWERED, ANSWERED_PREFIX)):
            row = db.shared_kv_get(conn, namespace, prefix + request_id)
            if row is None:
                continue
            try:
                value = json.loads(row["value"])
            except ValueError:
                continue
            if not isinstance(value, dict) or value.get("user_id") != user_id:
                continue
            if state == ANSWERED:
                db.shared_kv_delete(conn, namespace, prefix + request_id)
                return {"state": ANSWERED, "result": value.get("result")}
            return {"state": PENDING}
    return {"state": UNKNOWN}


def answer_pending(
    config: "Config", namespace: str, run: Callable[[dict], dict], *, failed: dict,
) -> None:
    """Answer every pending request, oldest first, with `run(request)`.

    `failed` is the answer where `run` raises, so the next one is still answered.
    """
    answered: set[str] = set()
    while True:
        request = next_request(config, namespace)
        # A request seen twice is one whose answer could not be written; leave
        # it for the next tick rather than spinning on it.
        if request is None or request["id"] in answered:
            return
        answered.add(request["id"])
        try:
            result = run(request)
        except Exception:  # noqa: BLE001 - the next request must still be answered
            logger.error(
                "daemon_request_failed namespace=%s id=%s", namespace, request["id"],
                exc_info=True,
            )
            result = failed
        record_answered(config, namespace, request, result)


# --- the staged upload ------------------------------------------------------


def stage_upload(config: "Config", directory: str, raw: bytes, suffix: str) -> str:
    """Write an upload where the daemon can read it, and return its bare file name."""
    with tempfile.NamedTemporaryFile(
        dir=staging_dir(config, directory), prefix="upload-", suffix=suffix or ".bin",
        delete=False,
    ) as tmp:
        tmp.write(raw)
    return Path(tmp.name).name


def staged_path(config: "Config", directory: str, name: object) -> Path | None:
    """The staged upload a request names, or None when the name is not a bare
    file name in the staging directory."""
    if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
        return None
    staging = staging_dir(config, directory)
    path = staging / name
    return path if path.parent == staging else None


def discard_staged(config: "Config", directory: str, name: str) -> None:
    """Remove a staged upload no request will name. Never raises."""
    with contextlib.suppress(OSError, RuntimeError):
        path = staged_path(config, directory, name)
        if path is not None:
            path.unlink()


def read_staged(path: Path) -> bytes | None:
    """The staged file's bytes, from one open that follows no link, or None
    when it is missing or not a regular file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            return None
        return fh.read()
