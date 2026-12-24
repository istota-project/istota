"""The reader of the host's `[vpn]` outage file, which doctor, the notices and the
Connections card share. What the host writes is in `tests/test_istota_stack.py`."""

from __future__ import annotations

import json
import os

import pytest

from istota.sandbox import vpn_route, vpn_state
from tests.support.vpn_state import StateFile, state


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "vpn" / "state.json"))
    (tmp_path / "vpn").mkdir()
    return StateFile(tmp_path / "vpn" / "state.json")


def test_a_suspension_is_read(host):
    host.write(servers=["192.0.2.10", "192.0.2.11"])
    found = vpn_state.read_state()
    assert (found.phase, found.suspended, found.direct) == ("suspended", True, True)
    assert found.id == "20261224T090000Z-1a2b3c"
    assert found.servers == ("192.0.2.10", "192.0.2.11")
    assert (found.misses, found.attempts, found.retries) == (2, 3, 0)
    assert found.next_retry_at == "2026-12-24T09:10:00Z"


def test_an_outage_before_it_is_suspended(host):
    host.write(phase="failing", direct=True, suspended_at="", next_retry_at="", servers=[])
    found = vpn_state.read_state()
    assert (found.suspended, found.direct) == (False, False)


def test_a_suspension_for_its_settings_has_no_next_try(host):
    host.write(next_retry_at="")
    assert "once that is corrected" in vpn_state.next_try(vpn_state.read_state())


@pytest.mark.parametrize("changes", [
    {"version": 2}, {"version": True}, {"phase": "other"}, {"direct": 1}, {"id": "a b"}, {"id": ""},
    {"since": ""}, {"since": "yesterday"}, {"suspended_at": ""}, {"next_retry_at": "soon"},
    {"reason": None}, {"servers": "192.0.2.10"}, {"servers": ["example.org"]}, {"servers": [1]},
    {"servers": ["192.0.2.10"] * 21}, {"misses": -1}, {"attempts": True}, {"retries": "1"},
])
def test_anything_the_host_does_not_write_is_no_state(host, changes):
    host.write(**changes)
    assert vpn_state.read_state() is None
    assert vpn_state.present()


def _missing_field(path):
    kept = state()
    del kept["servers"]
    path.write_text(json.dumps(kept))


@pytest.mark.parametrize("make", [
    lambda path: None,
    lambda path: path.mkdir(),
    lambda path: os.mkfifo(path),
    lambda path: path.write_text("[]"),
    lambda path: path.write_bytes(b"\xff{"),
    lambda path: path.write_text(json.dumps(state()) + " " * 64 * 1024),
    _missing_field,
], ids=["missing", "directory", "fifo", "list", "not-text", "oversize", "missing-field"])
def test_no_usable_file_is_no_state(host, make):
    make(host.path)
    assert vpn_state.read_state() is None


def test_a_link_is_not_followed(host, tmp_path):
    StateFile(tmp_path / "elsewhere.json").write()
    host.path.symlink_to(tmp_path / "elsewhere.json")
    assert vpn_state.read_state() is None


def test_the_reason_is_one_short_line_with_no_key(host):
    key = "A" * 43 + "="
    host.write(reason=f"ERROR \x1b[31mbad\n{key}\u202e " + "x" * 400)
    reason = vpn_state.read_state().reason
    assert reason.startswith("ERROR [31mbad (a key) xxx") and len(reason) == 300


def test_whether_the_host_watches(host, monkeypatch, tmp_path):
    assert vpn_state.watched() and not vpn_state.present()
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "none" / "state.json"))
    assert not vpn_state.watched()
