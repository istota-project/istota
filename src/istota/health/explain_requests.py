"""The biomarker explainer's question, handed from the web process to the daemon.

On the `claude_code` brain the CLI runs in a network namespace of its own, and
the web container can build none. So `explainer._generate` leaves its fields
here and waits, and the daemon's `health-explain-request` gate builds the
prompt, asks the model and answers on its next tick. The queue is
`webui/daemon_requests.py`'s.

A request and its answer say which marker of a user's is out of range, and the
framework database is not where health data lives. So neither stays: reading an
answer removes it, a web process that stops waiting takes its request back, an
answer to a request taken back is not written, and what a killed web process
left is cleared by the daemon after `KEEP_SECONDS`. No log line names a field's
value.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import time
from typing import TYPE_CHECKING

from istota.webui import daemon_requests, shutdown

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

EXPLAIN_NAMESPACE = "_health_explain"

#: One user's questions waiting at once.
MAX_PENDING_PER_USER = 2
#: How long the page waits: the model call's own limit and five seconds.
WAIT_SECONDS = 125.0
_LOOK_SECONDS = 0.25
#: Past this nobody waits for a row, whichever half wrote it.
KEEP_SECONDS = 130


def ask(config: "Config | None", user_id: str, fields: dict) -> dict | None:
    """Have the daemon ask the model. Its answer, or None where there is none.

    `fields` are the arguments of `explainer._build_prompt`. Blocks for up to
    `WAIT_SECONDS`, so a route calls it on a thread. Every look is a connection
    of its own, and nothing is held open between two.
    """
    if config is None:
        return None
    try:
        request_id = _leave_request(config, user_id, fields)
    except daemon_requests.TooManyRequests:
        logger.warning("health_explain_too_many user=%s", user_id)
        return None
    except sqlite3.Error as exc:
        logger.warning("health_explain_not_left user=%s err=%s", user_id, type(exc).__name__)
        return None
    try:
        state = _wait(config, user_id, request_id)
    except sqlite3.Error as exc:
        logger.warning("health_explain_look_failed user=%s err=%s", user_id, type(exc).__name__)
        with contextlib.suppress(sqlite3.Error):
            daemon_requests.withdraw(config, EXPLAIN_NAMESPACE, request_id)
        return None
    if state["state"] != daemon_requests.ANSWERED:
        logger.warning("health_explain_unanswered user=%s", user_id)
        return None
    return state.get("result")


def _leave_request(config: "Config", user_id: str, fields: dict) -> str:
    return daemon_requests.queue(
        config, EXPLAIN_NAMESPACE, user_id, fields, max_pending=MAX_PENDING_PER_USER,
    )


def _wait(config: "Config", user_id: str, request_id: str) -> dict:
    """The request's last state. One still pending at the end is taken back."""
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline and not shutdown.is_shutting_down():
        state = daemon_requests.request_state(config, EXPLAIN_NAMESPACE, user_id, request_id)
        if state["state"] != daemon_requests.PENDING:
            return state
        time.sleep(_LOOK_SECONDS)
    if daemon_requests.withdraw(config, EXPLAIN_NAMESPACE, request_id):
        return {"state": daemon_requests.UNKNOWN}
    # The daemon answered after the last look.
    return daemon_requests.request_state(config, EXPLAIN_NAMESPACE, user_id, request_id)


def work_waiting(config: "Config") -> bool:
    """Whether a request waits or a row is to be cleared. One indexed read, for
    the dispatch loop."""
    return daemon_requests.requests_pending(
        config, EXPLAIN_NAMESPACE, older_than_seconds=KEEP_SECONDS,
    )


def answer_pending(config: "Config") -> None:
    """Clear what nobody waits for, then answer every request, oldest first."""
    daemon_requests.clear_older(config, EXPLAIN_NAMESPACE, KEEP_SECONDS)
    daemon_requests.answer_pending(
        config, EXPLAIN_NAMESPACE, lambda request: _run(config, request), failed={},
    )


def _run(config: "Config", request: dict) -> dict:
    """The model's answer as the explainer's fields, or `{}`."""
    from istota import db
    from istota.health import explainer

    # Again here, since this one may have grown old behind another's model call.
    daemon_requests.clear_older(config, EXPLAIN_NAMESPACE, KEEP_SECONDS)
    with db.get_db(config.db_path) as conn:
        if not daemon_requests.still_waiting(conn, EXPLAIN_NAMESPACE, request["id"]):
            return {}
    fields = _prompt_fields(request)
    user_id = request.get("user_id")
    if fields is None or not isinstance(user_id, str) or not user_id:
        logger.warning("health_explain_request_refused id=%s", request["id"])
        return {}
    raw = explainer._call_brain(explainer._build_prompt(**fields), config, user_id=user_id)
    return (explainer._parse_response(raw) if raw else None) or {}


def _prompt_fields(request: dict) -> dict | None:
    """`_build_prompt`'s arguments out of a request, or None where one is wrong."""
    fields = {key: request.get(key) for key in (
        "name", "display_name", "direction", "unit", "ref_low", "ref_high", "category",
    )}
    for key in ("name", "display_name"):
        if not isinstance(fields[key], str) or not fields[key]:
            return None
    if fields["direction"] not in ("high", "low"):
        return None
    for key in ("unit", "category"):
        if fields[key] is not None and not isinstance(fields[key], str):
            return None
    for key in ("ref_low", "ref_high"):
        value = fields[key]
        if value is not None and type(value) not in (int, float):
            return None
    return fields
