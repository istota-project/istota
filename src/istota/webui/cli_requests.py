"""The web process's classifier calls, asked of the daemon.

Two classifiers run while the web process handles a message: the speech gate for
a web room, and the reply classifier for an SMS or a WhatsApp webhook. On
`claude_code` each is a tool-less `claude` run. The stack's web container can
build no network namespace for one, so there the prompt goes to the daemon and the
daemon's answer comes back (`daemon_requests.ask`).

A request names the classifier, and the daemon takes the model and the time limit
from its own config. It holds a prompt, which quotes messages, so the daemon takes
it out of the database when it finds it, and every other way out removes it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from istota.webui import daemon_requests
from istota.webui.daemon_answers import Lane

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

NAMESPACE = "_web_cli"

#: One user's calls waiting at once. Past it a call fails.
MAX_PENDING_PER_USER = 10
#: How long the daemon may leave a request lying. The caller stores a message after
#: this call, so a daemon that is down must not hold it for the model's whole time.
TAKE_SECONDS = 3.0
#: What the caller waits on top of the model's time.
_MARGIN_SECONDS = 1.0
_BUSY_MS = 2000

_in_web_process = False


@contextmanager
def web_process() -> Iterator[None]:
    """Mark this process as the one that serves the web app, for its lifespan."""
    global _in_web_process
    _in_web_process = True
    try:
        yield
    finally:
        _in_web_process = False


def wanted(config: "Config") -> bool:
    """Whether the daemon has to run this process's CLI calls."""
    from istota.sandbox import cli_proxy

    return _in_web_process and cli_proxy.namespace_missing(config.brain.claude_code)


def ask(
    config: "Config", prompt: str, *, user_id: str, source_type: str, origin: str,
    timeout: float,
) -> str | None:
    """The CLI's answer to ``prompt`` from the daemon, or None as a failed call is.

    Blocks for up to ``timeout`` and a second.
    """
    answer = daemon_requests.ask(
        config, NAMESPACE, user_id,
        {"prompt": prompt, "source_type": source_type, "origin": origin},
        log_name="web_cli", max_pending=MAX_PENDING_PER_USER,
        wait_seconds=timeout + _MARGIN_SECONDS, take_seconds=TAKE_SECONDS,
        busy_timeout_ms=_BUSY_MS,
    )
    text = answer.get("text") if isinstance(answer, dict) else None
    return text if isinstance(text, str) else None


def _run(config: "Config", request: dict, waited: float) -> dict:
    from istota import executor

    prompt, user_id = request.get("prompt"), request.get("user_id")
    source_type, origin = request.get("source_type"), request.get("origin")
    calls = executor.web_classifier_calls(config)
    call = calls.get(origin) if isinstance(origin, str) else None
    texts = (prompt, user_id, source_type)
    if call is None or not all(isinstance(text, str) and text for text in texts):
        logger.warning("web_cli_request_refused id=%s", request["id"])
        return {}
    # The caller's time started when it asked, and `waited` counts from there.
    call["timeout"] -= waited
    if call["timeout"] < 1:
        logger.warning("web_cli_out_of_time id=%s user=%s", request["id"], user_id)
        return {}
    return {"text": executor.run_narrow_cli(
        config, prompt, user_id=user_id, source_type=source_type, origin=origin, **call,
    )}


def _keep_seconds(config: "Config") -> int:
    from istota import executor

    calls = executor.web_classifier_calls(config).values()
    return int(max(call["timeout"] for call in calls)) + 10


LANE = Lane(
    NAMESPACE, _run, at_once=4, take_within=int(TAKE_SECONDS) + 2, keep=_keep_seconds,
)
