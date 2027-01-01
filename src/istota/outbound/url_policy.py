"""What becomes of a composed address that fails a check, where `[security.outbound]
url_checks` is ``hold``.

`for_task` makes the policy of one attempt's checkpoint. WebFetch and the browser both
reach `decide` through it, before the name is looked up. Nothing here logs an address, a
host or a decoded text: the names of the checks are all a line has.
"""

from __future__ import annotations

import functools
import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from istota import db
from istota.outbound import client
from istota.outbound.checkpoint import Facts, Policy, allow_all
from istota.outbound.client import Outgoing, Verdict
from istota.rooms import scopes

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

HOLD = "hold"
#: A fetch waits for this read.
_READ_TIMEOUT_MS = 1000


@dataclass(frozen=True)
class Known:
    """What the database says of a task. The default is for one that cannot be read."""

    public_job: bool = False    # it holds nothing private, so nothing can leak


@dataclass
class TaskState:
    """One attempt's, shared by calls side by side."""

    config: Config
    task: db.Task
    known: Known | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


def for_task(config: Config, task: db.Task, *, limited: bool) -> Policy:
    """``limited`` is a task held to its approved hosts. Its owner approved each. Briefing
    research holds nothing private, as a public job, and reads many pages of one site."""
    if (
        config.security.outbound.url_checks != HOLD or limited
        or scopes.is_briefing_research(task)
    ):
        return allow_all
    return functools.partial(decide, TaskState(config, task))


def decide(state: TaskState, out: Outgoing, facts: Facts) -> Verdict:
    if not client.is_judged(out) or not facts.checks:
        return Verdict(True)
    if _known(state).public_job:
        return Verdict(True)
    logger.info("outbound_url_stopped task=%s checks=%s", state.task.id, ",".join(sorted(facts.checks)))
    return Verdict(False, client.STOPPED)


def _known(state: TaskState) -> Known:
    """Read once, at the first address that fails a check."""
    with state.lock:
        if state.known is None:
            try:
                with db.get_db(state.config.db_path, busy_timeout_ms=_READ_TIMEOUT_MS) as conn:
                    state.known = Known(public_job=scopes.is_public_job(conn, state.task))
            except Exception as exc:  # noqa: BLE001 - what cannot be read allows nothing
                logger.warning(
                    "outbound_url_state_unreadable task=%s: %s", state.task.id, type(exc).__name__)
                state.known = Known()
        return state.known
