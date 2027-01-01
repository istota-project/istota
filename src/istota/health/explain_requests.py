"""The biomarker explainer's question, handed from the web process to the daemon.

On the `claude_code` brain the CLI runs in a network namespace of its own, and
the web container can build none. So `explainer.get_or_generate` leaves its
fields here and waits, and the daemon builds the prompt, asks the model and answers
(`webui/daemon_answers.py`).

A request and its answer say which marker of a user's is out of range, and the
framework database is not where health data lives. So neither stays: the daemon
takes the request out when it finds it, reading an answer removes it, a web
process that stops waiting takes its request back, and what a killed web process
left is cleared after `KEEP_SECONDS`. No log line names a field's value.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from istota.webui import daemon_requests
from istota.webui.daemon_answers import Lane

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

EXPLAIN_NAMESPACE = "_health_explain"

#: One user's questions waiting at once.
MAX_PENDING_PER_USER = 2
#: How long the page waits: the model call's own limit and five seconds.
WAIT_SECONDS = 125.0
#: How long the daemon may leave a request lying. One that is down takes none.
TAKE_SECONDS = 10.0
#: Past this nobody waits for a row, whichever half wrote it.
KEEP_SECONDS = 130


def ask(config: "Config | None", user_id: str, fields: dict) -> dict | None:
    """Have the daemon ask the model. Its answer, ``{}`` where the model gave nothing
    usable in time, or None where no model was asked or its daemon was stopped.

    `fields` are the arguments of `explainer._build_prompt`. Blocks for up to
    `WAIT_SECONDS`, so a route calls it on a thread.
    """
    if config is None:
        return None
    return daemon_requests.ask(
        config, EXPLAIN_NAMESPACE, user_id, fields, log_name="health_explain",
        max_pending=MAX_PENDING_PER_USER, wait_seconds=WAIT_SECONDS,
        take_seconds=TAKE_SECONDS,
    )


def _run(config: "Config", request: dict, _waited: float) -> dict:
    """The model's answer as the explainer's fields, or `{}`."""
    from istota.health import explainer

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


#: One more than a user may have waiting, so nobody's slow calls hold up the others.
LANE = Lane(
    EXPLAIN_NAMESPACE, _run, at_once=MAX_PENDING_PER_USER + 1,
    take_within=int(TAKE_SECONDS) + 2, keep=lambda config: KEEP_SECONDS,
)
