"""The daemon's answers to questions a web request is waiting on.

`start` runs one thread that looks for requests in every lane, and a few more per
lane that answer them, so a request is answered beside the others and not behind
them. It is a thread of its own and no scheduler gate, because the gates run once
per `poll_interval`, five seconds, and somebody waits for these.

A request is taken out of the database as it is found
(`daemon_requests.take`), so what it holds is then in this process alone. The
web half is `daemon_requests.ask`. No log line quotes a request or an answer.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from queue import SimpleQueue
from typing import TYPE_CHECKING

from istota.webui import daemon_requests

if TYPE_CHECKING:
    from istota.config import Config

logger = logging.getLogger(__name__)

#: One query per lane on a connection that stays open. Opening one reads the whole
#: schema, which costs more than a hundred of these looks.
LOOK_SECONDS = 0.2
#: A write lock held longer than this skips the look.
_BUSY_MS = 2000
_RETRY_SECONDS = 5.0


@dataclass(frozen=True)
class Lane:
    """One kind of question: its queue, what answers it, and how many at once."""

    namespace: str
    #: ``run(config, request, waited)``, ``waited`` being the seconds since it was
    #: asked. What it raises is logged by type and answered with ``{}``.
    run: Callable[["Config", dict, float], dict]
    at_once: int
    #: A request left lying for longer has nobody waiting for it.
    take_within: int
    #: Nor has any other row after this.
    keep: Callable[["Config"], int]


def start(config: "Config", lanes: Sequence[Lane]) -> Callable[[], None]:
    """Answer requests until the returned function is called.

    Daemon threads: a model call in flight does not hold up a shutdown, and the
    web half stops waiting by itself.
    """
    stop = threading.Event()
    threading.Thread(
        target=_look_for_requests, args=(config, lanes, stop), name="web-requests", daemon=True,
    ).start()
    return stop.set


def _look_for_requests(config: "Config", lanes: Sequence[Lane], stop: threading.Event) -> None:
    lines: dict[str, SimpleQueue] = {lane.namespace: SimpleQueue() for lane in lanes}
    for lane in lanes:
        for n in range(lane.at_once):
            threading.Thread(
                target=_answer_in_turn, args=(config, lane, lines[lane.namespace]),
                name=f"web-request{lane.namespace}-{n}", daemon=True,
            ).start()
    first = True
    while not stop.wait(LOOK_SECONDS):
        try:
            if first:
                _answer_left_over(config, lanes)
                first = False
            _look_until_stopped(config, lanes, lines, stop)
        except sqlite3.OperationalError as exc:
            logger.debug("web_request_look_skipped reason=%s", exc)
        except Exception as exc:  # noqa: BLE001 - the next look must still happen
            logger.warning("web_request_look_failed err=%s", type(exc).__name__)
            stop.wait(_RETRY_SECONDS)
    for lane in lanes:
        for _ in range(lane.at_once):
            lines[lane.namespace].put(None)


def _answer_left_over(config: "Config", lanes: Sequence[Lane]) -> None:
    from istota import db

    if db.database_present(config.db_path):
        for lane in lanes:
            daemon_requests.answer_left_over(config, lane.namespace)


def _look_until_stopped(
    config: "Config", lanes: Sequence[Lane], lines: dict[str, SimpleQueue],
    stop: threading.Event,
) -> None:
    from istota import db

    if not db.database_present(config.db_path):
        return
    with db.get_db(config.db_path, busy_timeout_ms=_BUSY_MS) as conn:
        while not stop.wait(LOOK_SECONDS):
            for lane in lanes:
                keep = lane.keep(config)
                if not daemon_requests.work_waiting(conn, lane.namespace, keep=keep):
                    continue
                for request in daemon_requests.take(
                    conn, lane.namespace, within=lane.take_within, keep=keep,
                ):
                    lines[lane.namespace].put(
                        (request, time.monotonic() - daemon_requests.age(request)))


def _answer_in_turn(config: "Config", lane: Lane, line: SimpleQueue) -> None:
    while (job := line.get()) is not None:
        answer(config, lane, *job)


def answer(config: "Config", lane: Lane, request: dict, asked_at: float) -> None:
    """Answer one request, unless it was taken back while it stood in line. Never raises.

    ``asked_at`` is on the monotonic clock.
    """
    from istota import db

    result: dict | None = None
    try:
        with db.get_db(config.db_path) as conn:
            if not daemon_requests.begin(conn, lane.namespace, request["id"]):
                return
        result = {}
        result = lane.run(config, request, time.monotonic() - asked_at)
    except Exception as exc:  # noqa: BLE001 - the thread answers the next one too
        # The type alone, since a message can quote the request.
        logger.warning("web_request_failed namespace=%s id=%s err=%s",
                       lane.namespace, request["id"], type(exc).__name__)
    daemon_requests.record_answered(config, lane.namespace, request, result)
