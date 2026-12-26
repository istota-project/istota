"""The daemon half of an avatar upload, for a test that has only the web half."""

from __future__ import annotations

import threading

from istota.webui import avatar_requests


def answer_uploads(monkeypatch) -> None:
    """Answer each upload on a thread of its own as soon as it is left, and look often."""
    leave = avatar_requests._leave_request

    def leave_and_answer(config, *args):
        left = leave(config, *args)
        threading.Thread(target=avatar_requests.answer_pending, args=(config,)).start()
        return left

    monkeypatch.setattr(avatar_requests, "_leave_request", leave_and_answer)
    monkeypatch.setattr(avatar_requests, "_LOOK_SECONDS", 0.02)
