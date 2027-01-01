"""The daemon half of a question the web process waits on, for a test that has
only the web half."""

from __future__ import annotations

import time

from istota import db
from istota.webui import daemon_answers, daemon_requests


def answer_waiting(config, lane) -> None:
    """Take what waits in ``lane`` and answer it on this thread."""
    with db.get_db(config.db_path) as conn:
        requests = daemon_requests.take(
            conn, lane.namespace, within=lane.take_within, keep=lane.keep(config),
        )
    for request in requests:
        asked_at = time.monotonic() - daemon_requests.age(request)
        daemon_answers.answer(config, lane, request, asked_at)


def answer_at_once(monkeypatch, lane) -> None:
    """Answer each request of ``lane`` as it is left, so the first look finds the answer."""
    leave = daemon_requests.queue

    def leave_and_answer(config, namespace, *args, **kwargs):
        request_id = leave(config, namespace, *args, **kwargs)
        if namespace == lane.namespace:
            answer_waiting(config, lane)
        return request_id

    monkeypatch.setattr(daemon_requests, "queue", leave_and_answer)
    monkeypatch.setattr(daemon_requests, "LOOK_SECONDS", 0)
