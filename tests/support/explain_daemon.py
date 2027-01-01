"""The daemon half of an explainer request, for a test that has only the web half."""

from __future__ import annotations

from istota.health import explain_requests


def answer_explains(monkeypatch) -> None:
    """Answer each request as it is left, so the first look finds the answer."""
    leave = explain_requests._leave_request

    def leave_and_answer(config, *args):
        request_id = leave(config, *args)
        explain_requests.answer_pending(config)
        return request_id

    monkeypatch.setattr(explain_requests, "_leave_request", leave_and_answer)
    monkeypatch.setattr(explain_requests, "_LOOK_SECONDS", 0)
