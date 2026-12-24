"""The file in which the host says the VPN is suspended, as a test writes it."""

from __future__ import annotations

import json
import os


def state(**changes) -> dict:
    """A suspension whose sites are read directly, as `istota-stack` writes one."""
    return {
        "version": 1, "phase": "suspended", "direct": True, "id": "20261224T090000Z-1a2b3c",
        "since": "2026-12-24T09:00:00Z", "suspended_at": "2026-12-24T09:05:00Z",
        "reason": "no server connected", "servers": ["192.0.2.10"], "misses": 2, "attempts": 3,
        "retries": 0, "next_retry_at": "2026-12-24T09:10:00Z", "settings": "0" * 64, **changes,
    }


class StateFile:
    """The state file at ``path``, replaced by a rename as the host replaces it."""

    def __init__(self, path):
        self.path = path

    def write(self, **changes):
        new = self.path.with_suffix(".new")
        new.write_text(json.dumps(state(**changes)))
        os.replace(new, self.path)

    def remove(self):
        self.path.unlink()
