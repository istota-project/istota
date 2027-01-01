"""What becomes of a composed address that fails a check, where `[security.outbound]
url_checks` is ``hold``.

`for_task` makes the policy of one attempt's checkpoint. WebFetch and the browser both
reach `decide` through it, before the name is looked up. Where a person is there, they are
asked (`holds`), and the address stays closed in this attempt. Nothing here logs an
address, a host or a decoded text: the names of the checks are all a line has.
"""

from __future__ import annotations

import functools
import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from istota import db
from istota.outbound import client, holds
from istota.outbound.checkpoint import Facts, Policy, allow_all
from istota.outbound.client import Outgoing, Verdict
from istota.outbound.origin import sent_key
from istota.relay.requests import RequestError
from istota.rooms import scopes

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

HOLD = "hold"
#: A fetch waits for this read.
_READ_TIMEOUT_MS = 1000
#: And for the question to be stored.
_WRITE_TIMEOUT_MS = 3000
#: For the checks and the database. A sender waits no longer, and refuses then.
_VERDICT_SECONDS = 10.0


@dataclass(frozen=True)
class Known:
    """What the database says of a task. The default is for one that cannot be read."""

    public_job: bool = False    # it holds nothing private, so nothing can leak
    can_ask: bool = False
    approved: holds.Approved = holds.Approved()


@dataclass
class TaskState:
    """One attempt's, shared by calls side by side."""

    config: Config
    task: db.Task
    known: Known | None = None
    # The question of this attempt: each address in it by `origin.sent_key`, and its id.
    held: dict[str, holds.Held] = field(default_factory=dict)
    request_id: str | None = None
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


def hold_seconds(config: Config, policy: Policy) -> float:
    """How long a sender waits for ``policy``, 0 where it refuses nothing."""
    if policy is allow_all:
        return 0.0
    outbound = config.security.outbound
    return _VERDICT_SECONDS + (
        outbound.url_classifier_timeout_seconds if outbound.url_classifier else 0.0)


def decide(state: TaskState, out: Outgoing, facts: Facts) -> Verdict:
    if not client.is_judged(out) or not facts.checks:
        return Verdict(True)
    known = _known(state)
    if known.public_job or known.approved.allows(out.url, facts.checks):
        return Verdict(True)
    reason = client.HELD if known.can_ask and _ask(state, out, facts) else client.STOPPED
    logger.info(
        "outbound_url_%s task=%s checks=%s", reason, state.task.id, ",".join(sorted(facts.checks)))
    return Verdict(False, reason)


def _known(state: TaskState) -> Known:
    """Read once, at the first address that fails a check."""
    with state.lock:
        if state.known is None:
            try:
                with db.get_db(state.config.db_path, busy_timeout_ms=_READ_TIMEOUT_MS) as conn:
                    state.known = _read(conn, state.config, state.task)
            except Exception as exc:  # noqa: BLE001 - what cannot be read allows nothing
                logger.warning(
                    "outbound_url_state_unreadable task=%s: %s", state.task.id, type(exc).__name__)
                state.known = Known()
        return state.known


def _read(conn: sqlite3.Connection, config: Config, task: db.Task) -> Known:
    if scopes.is_public_job(conn, task):
        return Known(public_job=True)
    return Known(can_ask=holds.can_ask(conn, config, task), approved=holds.approved(conn, task))


def _ask(state: TaskState, out: Outgoing, facts: Facts) -> bool:
    """Whether the user is asked about ``out``, in the one question of this attempt. It is
    committed before the sender has its answer. Calls side by side wait for each other, or
    each would store a question."""
    if out.url_length is not None:
        return False    # only its beginning is here, so nobody could say yes to it
    key = sent_key(out.url)
    with state.lock:
        if key in state.held:
            return True
        held = {**state.held, key: holds.Held(out.url, facts.checks, facts.hidden)}
        try:
            with db.get_db(state.config.db_path, busy_timeout_ms=_WRITE_TIMEOUT_MS) as conn:
                request_id = holds.ask(
                    conn, state.config, state.task, list(held.values()), state.request_id)
        except RequestError:
            return False
        except Exception as exc:  # noqa: BLE001 - a question that is not stored is not asked
            logger.warning("outbound_url_not_asked task=%s: %s", state.task.id, type(exc).__name__)
            return False
        state.held, state.request_id = held, request_id
        return True
