"""Work the web process leaves for the daemon, with the answer it waits for.

A reserved `shared_kv` namespace per kind of work, written by the web route and
the daemon and never by a task. Keys are `request:<id>` and `answered:<id>`. A
request names its user and stays until it is answered, so a daemon restarted
mid-run answers it on its next tick. An answer is removed when its owner reads
it; one never collected is pruned after a day, and an answer to a request taken
back is not written. Callers: `health/extract_requests.py` and
`webui/avatar_requests.py`.

`ask` and `take` are for a question somebody is waiting on and whose text should
not stay here: the biomarker explainer (`health/explain_requests.py`) and the
classifiers (`webui/cli_requests.py`). `ask` leaves the request, waits for the
answer and leaves no row behind. The daemon (`webui/daemon_answers.py`) takes
the request out and keeps it in memory, and a bare `taken:<id>` holds its place.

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
import sqlite3
import stat
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from istota.sandbox.daemon_staging import staging_dir
from istota.webui import shutdown

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

REQUEST_PREFIX = "request:"
TAKEN_PREFIX = "taken:"
ANSWERED_PREFIX = "answered:"
# The poll runs on the scheduler's dispatch loop every tick, so a held write
# lock skips the tick rather than stalling it.
_POLL_BUSY_MS = 2000
_ANSWER_RETENTION = "-1 day"

#: How often `ask` looks for its answer, on a connection it keeps open meanwhile.
LOOK_SECONDS = 0.05

PENDING = "pending"
TAKEN = "taken"
ANSWERED = "answered"
UNKNOWN = "unknown"


class TooManyRequests(Exception):
    """The user already has as many requests waiting as one user may."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def age(request: dict) -> float:
    """How many seconds ago a request was left. 0 for one that does not say."""
    try:
        left = datetime.fromisoformat(request["at"])
        return max(0.0, (datetime.now(timezone.utc) - left).total_seconds())
    except (KeyError, TypeError, ValueError):
        return 0.0


# --- the queue --------------------------------------------------------------


def queue(
    config: "Config", namespace: str, user_id: str, fields: dict, *, max_pending: int,
    busy_timeout_ms: int | None = None,
) -> str:
    """Leave one request of `user_id`'s. Returns its id, or raises `TooManyRequests`."""
    from istota import db

    request_id = uuid.uuid4().hex[:16]
    request = {**fields, "id": request_id, "user_id": user_id, "at": _now()}
    with db.get_db(config.db_path, busy_timeout_ms=busy_timeout_ms) as conn:
        # One write transaction from the count, so two uploads cannot both
        # take the last slot.
        conn.execute("BEGIN IMMEDIATE")
        pending = 0
        for row in conn.execute(
            "SELECT value FROM shared_kv WHERE namespace = ? AND (key LIKE ? OR key LIKE ?)",
            (namespace, REQUEST_PREFIX + "%", TAKEN_PREFIX + "%"),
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


def ask(
    config: "Config", namespace: str, user_id: str, fields: dict, *, log_name: str,
    max_pending: int, wait_seconds: float, take_seconds: float | None = None,
    busy_timeout_ms: int | None = None,
) -> dict | None:
    """Leave a request, wait for the daemon's answer and return it.

    None where no question was answered or is still being worked on, for a full queue, a
    daemon that is down or was restarted, or a database error, so the caller may ask again
    at once. ``{}`` where the daemon was still at work on it as the wait ended.

    Blocks for up to ``wait_seconds``, so never on an event loop and never with
    a transaction open. ``take_seconds`` is how long the daemon may leave the
    request lying, for a caller who should not wait long for one that is down.
    No row stays behind, and nothing is held open between two looks.
    """
    from istota import db

    request_id = None
    try:
        request_id = queue(config, namespace, user_id, fields, max_pending=max_pending,
                           busy_timeout_ms=busy_timeout_ms)
        with db.get_db(config.db_path, busy_timeout_ms=busy_timeout_ms) as conn:
            state = _wait_for_answer(
                conn, namespace, user_id, request_id,
                wait_seconds=wait_seconds, take_seconds=take_seconds,
            )
    except TooManyRequests:
        logger.warning("%s_too_many user=%s", log_name, user_id)
        return None
    except sqlite3.Error as exc:
        logger.warning("%s_failed user=%s err=%s", log_name, user_id, type(exc).__name__)
        if request_id is not None:
            with contextlib.suppress(sqlite3.Error):
                withdraw(config, namespace, request_id, busy_timeout_ms=busy_timeout_ms)
        return None
    result = state.get("result")
    if result is None:
        logger.warning("%s_unanswered user=%s", log_name, user_id)
        return {} if state.get("begun") else None
    return result


def _wait_for_answer(
    conn: sqlite3.Connection, namespace: str, user_id: str, request_id: str, *,
    wait_seconds: float, take_seconds: float | None,
) -> dict:
    """Where the request stands when nobody waits for it any longer."""
    started = time.monotonic()
    while not shutdown.is_shutting_down():
        state = _read_state(conn, namespace, user_id, request_id)
        if state["state"] in (ANSWERED, UNKNOWN):
            return state
        waited = time.monotonic() - started
        if waited >= wait_seconds:
            break
        if take_seconds is not None and state["state"] == PENDING and waited >= take_seconds:
            break
        time.sleep(LOOK_SECONDS)
    # One transaction, so an answer written since the last look is either used or
    # never written.
    conn.execute("BEGIN IMMEDIATE")
    state = _read_state(conn, namespace, user_id, request_id)
    _delete_request(conn, namespace, request_id)
    return state


def _delete_request(conn: sqlite3.Connection, namespace: str, request_id: str) -> bool:
    """Remove a request that has no answer yet. Whether there was one."""
    return conn.execute(
        "DELETE FROM shared_kv WHERE namespace = ? AND key IN (?, ?)",
        (namespace, REQUEST_PREFIX + request_id, TAKEN_PREFIX + request_id),
    ).rowcount > 0


def withdraw(
    config: "Config", namespace: str, request_id: str, *, busy_timeout_ms: int | None = None,
) -> bool:
    """Take back a request nobody will wait for. Whether it was still waiting."""
    from istota import db

    with db.get_db(config.db_path, busy_timeout_ms=busy_timeout_ms) as conn:
        return _delete_request(conn, namespace, request_id)


def still_waiting(conn: sqlite3.Connection, namespace: str, request_id: str) -> bool:
    """Whether a request has been neither taken back nor answered."""
    return conn.execute(
        "SELECT 1 FROM shared_kv WHERE namespace = ? AND key IN (?, ?)",
        (namespace, REQUEST_PREFIX + request_id, TAKEN_PREFIX + request_id),
    ).fetchone() is not None


def begin(conn: sqlite3.Connection, namespace: str, request_id: str) -> bool:
    """Note on a request that was taken that its answer is being worked on.

    False, and nothing to do, where it was taken back. Commits.
    """
    noted = conn.execute(
        "UPDATE shared_kv SET value = json_set(value, '$.begun', json('true')) "
        "WHERE namespace = ? AND key = ?",
        (namespace, TAKEN_PREFIX + request_id),
    ).rowcount > 0
    conn.commit()
    return noted


def requests_pending(config: "Config", namespace: str) -> bool:
    """Whether any request is waiting. One indexed read, for the dispatch loop."""
    if not Path(config.db_path).exists():
        return False
    from istota import db

    with db.get_db(config.db_path, busy_timeout_ms=_POLL_BUSY_MS) as conn:
        row = conn.execute(
            "SELECT 1 FROM shared_kv WHERE namespace = ? AND key LIKE ? LIMIT 1",
            (namespace, REQUEST_PREFIX + "%"),
        ).fetchone()
    return row is not None


def work_waiting(conn: sqlite3.Connection, namespace: str, *, keep: int) -> bool:
    """Whether there is something for `take`: a request, or a row older than ``keep``."""
    return conn.execute(
        "SELECT 1 FROM shared_kv WHERE namespace = ? "
        "AND (key LIKE ? OR updated_at < datetime('now', ?)) LIMIT 1",
        (namespace, REQUEST_PREFIX + "%", f"-{keep} seconds"),
    ).fetchone() is not None


def take(conn: sqlite3.Connection, namespace: str, *, within: int, keep: int) -> list[dict]:
    """Take every waiting request out of the database, oldest first.

    What nobody waits for any more is removed on the way: a request older than
    ``within`` seconds, and a row of any kind older than ``keep``, which is how a
    killed web process's rows go. Commits.
    """
    from istota import db

    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "DELETE FROM shared_kv WHERE namespace = ? "
        "AND (updated_at < datetime('now', ?) "
        "     OR (key LIKE ? AND updated_at < datetime('now', ?)))",
        (namespace, f"-{keep} seconds", REQUEST_PREFIX + "%", f"-{within} seconds"),
    )
    taken = []
    for row in conn.execute(
        "SELECT key, value FROM shared_kv WHERE namespace = ? AND key LIKE ? "
        "ORDER BY updated_at, key",
        (namespace, REQUEST_PREFIX + "%"),
    ).fetchall():
        db.shared_kv_delete(conn, namespace, row["key"])
        request = _as_request(row["value"])
        if request is None:
            logger.warning("daemon_request_dropped namespace=%s key=%s", namespace, row["key"])
            continue
        place = {key: request.get(key) for key in ("id", "user_id", "at")}
        db.shared_kv_set(conn, namespace, TAKEN_PREFIX + request["id"], json.dumps(place), "daemon")
        taken.append(request)
    conn.commit()
    return taken


def answer_left_over(config: "Config", namespace: str) -> None:
    """Answer None to what an earlier daemon took and did not finish, so that
    nobody waits for it. Only for a daemon that has taken nothing itself yet."""
    from istota import db

    with db.get_db(config.db_path) as conn:
        rows = conn.execute(
            "SELECT value FROM shared_kv WHERE namespace = ? AND key LIKE ?",
            (namespace, TAKEN_PREFIX + "%"),
        ).fetchall()
    for row in rows:
        request = _as_request(row["value"])
        if request is not None:
            record_answered(config, namespace, request, None)


def _as_request(value: str) -> dict | None:
    try:
        request = json.loads(value)
    except ValueError:
        return None
    if isinstance(request, dict) and isinstance(request.get("id"), str) and request["id"]:
        return request
    return None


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
            request = _as_request(row["value"])
            if request is not None:
                return request
            logger.warning("daemon_request_dropped namespace=%s key=%s", namespace, row["key"])
            db.shared_kv_delete(conn, namespace, row["key"])


def record_answered(
    config: "Config", namespace: str, request: dict, result: dict | None,
) -> None:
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
            if _delete_request(conn, namespace, request_id):
                db.shared_kv_set(conn, namespace, ANSWERED_PREFIX + request_id, value, "daemon")
    except Exception as exc:  # noqa: BLE001 - a record of the run, not the run
        logger.warning(
            "daemon_answer_unwritten namespace=%s id=%s err=%s", namespace, request_id, exc,
        )


def request_state(config: "Config", namespace: str, user_id: str, request_id: str) -> dict:
    """Where one of `user_id`'s requests stands: `pending`, `taken`, `answered`
    with its result, which removes it, or `unknown`, as another user's request is."""
    from istota import db

    with db.get_db(config.db_path) as conn:
        return _read_state(conn, namespace, user_id, request_id)


def _read_state(
    conn: sqlite3.Connection, namespace: str, user_id: str, request_id: str,
) -> dict:
    from istota import db

    # In the order a request moves. The daemon moves it in one transaction, and
    # read the other way round such a move could hide both rows.
    for state, prefix in (
        (PENDING, REQUEST_PREFIX), (TAKEN, TAKEN_PREFIX), (ANSWERED, ANSWERED_PREFIX),
    ):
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
        return {"state": state, "begun": True} if value.get("begun") else {"state": state}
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
