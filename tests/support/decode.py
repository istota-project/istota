"""The decode child, run in this process, for a test that patches the decoder."""

from __future__ import annotations

from istota.sandbox import child_pipe, decode_child


def decode_in_process(monkeypatch) -> list[str]:
    """Answer each request with `decode_child.serve` here. Returns the operations asked for."""
    ran: list[str] = []

    def exchange(argv, feed, **kwargs):
        ran.append(argv[-2])
        return decode_child.serve(argv[-2], b"".join(feed))

    monkeypatch.setattr(child_pipe, "exchange", exchange)
    return ran
