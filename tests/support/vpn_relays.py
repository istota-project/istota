"""The file in which the host publishes Mullvad's relays, as a test writes it."""

from __future__ import annotations

import json
import os

FETCHED_AT = 1798300000

# Name, country, city and owned, as gluetun's list spells them. Not in order.
RELAYS = [
    ["se-mma-wg-002", "Sweden", "Malmö", True],
    ["se-mma-wg-001", "Sweden", "Malmö", True],
    ["se-mma-wg-101", "Sweden", "Malmö", False],
    ["se-sto-wg-001", "Sweden", "Stockholm", True],
    ["us-nyc-wg-301", "USA", "New York NY", False],
    ["us-nyc-wg-501", "USA", "New York NY", True],
    ["us-pdx-wg-001", "USA", "Portland OR", False],
    ["pl-waw-wg-101", "Poland", "Warsaw", False],
    ["pl-waw-wg-001", "Poland", "Warsaw", True],
    ["pl-waw-wg-002", "Poland", "Warsaw", True],
]


def document(relays=RELAYS, **changes) -> dict:
    return {"version": 1, "fetched_at": FETCHED_AT, "relays": relays, **changes}


class RelaysFile:
    """The list at ``path``, replaced by a rename as the host replaces it."""

    def __init__(self, path):
        self.path = path

    def used_by(self, monkeypatch, module) -> RelaysFile:
        """Have ``module``, `vpn_route` or the browser's copy, read this file, with
        nothing kept from another."""
        monkeypatch.setattr(module, "RELAYS_FILE", str(self.path))
        monkeypatch.setattr(module, "_relays_kept", {})
        monkeypatch.setattr(module, "_relays_unusable", set())
        return self

    def write(self, relays=RELAYS, **changes):
        self.write_text(json.dumps(document(relays, **changes)))

    def write_text(self, text):
        new = self.path.with_suffix(".new")
        new.write_text(text)
        os.replace(new, self.path)

    def remove(self):
        self.path.unlink()
