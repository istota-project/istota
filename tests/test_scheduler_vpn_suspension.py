"""The notices about a suspended VPN: one per outage when it is suspended and one
when it is over, whatever restarts in between."""

from __future__ import annotations

import logging
import sys

import pytest

from istota import db, doctor, scheduler
from istota.config import VpnConfig, WebConfig
from istota.sandbox import vpn_route
from istota.sandbox.kv_namespaces import is_reserved_namespace
from tests.support.vpn_state import StateFile

SECOND = "20261225T120000Z-4d5e6f"


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "vpn" / "state.json"))
    (tmp_path / "vpn").mkdir()
    return StateFile(tmp_path / "vpn" / "state.json")


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(scheduler, "_send_operator_alert",
                        lambda config, user_id, message, **kw: calls.append((user_id, message)))
    return calls


@pytest.fixture
def daemon(make_config):
    """A daemon's config; called again, that of one started later."""
    def start(*, admins=("alice",), config_path=None, **settings):
        config = make_config(admin_users=set(admins), config_path=config_path,
                             web=WebConfig(session_secret_key="test-session-key"))
        config.vpn = VpnConfig(**{"enabled": True, "provider": "mullvad", "hosts": ["example.com"],
                                  "address": "10.64.0.2/32", "countries": ["Poland"], **settings})
        db.init_db(config.db_path)
        return config
    return start


def test_one_notice_per_admin_and_none_after_a_restart(host, sent, daemon):
    host.write(servers=["192.0.2.10", "192.0.2.11"])
    config = daemon(admins=("alice", "bob"))
    scheduler.check_vpn_suspension(config)
    assert [user for user, _ in sent] == ["alice", "bob"]
    message = sent[0][1]
    for part in ("suspended: no server connected. 2 servers were tried.", "read directly",
                 "2026-12-24 09:10 UTC", "istota-stack vpn resume"):
        assert part in message
    # A retry that failed moves the time and keeps the outage.
    host.write(retries=1, next_retry_at="2026-12-24T09:20:00Z")
    scheduler.check_vpn_suspension(config)
    scheduler.check_vpn_suspension(daemon(admins=("alice", "bob")))
    assert len(sent) == 2


def test_doctor_sends_nothing_during_an_announced_suspension(host, sent, daemon, monkeypatch):
    host.write()
    config = daemon()
    scheduler.check_vpn_suspension(config)
    real = doctor.run_checks
    monkeypatch.setattr(doctor, "run_checks", lambda config, **kw: real(config, only=("runtime.vpn",)))
    (result,) = scheduler.check_doctor(config, {})
    assert result.status == doctor.WARN
    assert len(sent) == 1


def test_the_end_is_said_once(host, sent, daemon):
    host.write()
    scheduler.check_vpn_suspension(daemon())
    host.remove()
    config = daemon()
    scheduler.check_vpn_suspension(config)
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 2 and "back in use" in sent[1][1]


def test_an_outage_that_was_never_suspended_is_not_mentioned(host, sent, daemon):
    config = daemon()
    host.write(phase="failing", direct=False, suspended_at="", next_retry_at="")
    scheduler.check_vpn_suspension(config)
    host.remove()
    scheduler.check_vpn_suspension(config)
    assert sent == []


def test_another_outage_ends_the_first(host, sent, daemon):
    config = daemon()
    host.write()
    scheduler.check_vpn_suspension(config)
    host.write(id=SECOND, phase="failing", direct=False, suspended_at="", next_retry_at="")
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 2 and "back in use" in sent[1][1]
    host.write(id=SECOND)
    scheduler.check_vpn_suspension(config)
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 3 and "suspended" in sent[2][1]


def test_blocked_reads_and_a_settings_fault_are_said(host, sent, daemon):
    host.write(direct=False, reason="[vpn] address is not set", servers=[], next_retry_at="")
    scheduler.check_vpn_suspension(daemon())
    message = sent[0][1]
    for part in ("address is not set. No servers were tried.", "are blocked", "once that is corrected",
                 "istota-stack vpn resume"):
        assert part in message


@pytest.mark.parametrize("count,said", [(1, "1 server was tried"), (20, "At least 20 servers were tried")])
def test_how_many_servers_were_tried(host, sent, daemon, count, said):
    host.write(servers=[f"192.0.2.{n}" for n in range(count)])
    scheduler.check_vpn_suspension(daemon())
    assert said in sent[0][1]


def test_a_vpn_turned_off_ends_without_a_word(host, sent, daemon):
    host.write()
    scheduler.check_vpn_suspension(daemon())
    host.remove()
    scheduler.check_vpn_suspension(daemon(enabled=False))
    scheduler.check_vpn_suspension(daemon())
    assert len(sent) == 1


@pytest.mark.parametrize("after", [
    "[vpn]\nenabled = false\n",
    '[vpn]\nenabled = true\nhosts = ["example.com"]\nuses = []\n',
    "[vpn]\nenabled = true\nhosts = []\n",
    "vpn = 1\n",
    "[vpn\n",
    # TOML 1.1: the daemon reads it, and the host's tomllib does not.
    pytest.param(
        '[vpn]\nenabled = true\nhosts = ["example.com"]\nexits = {a = ["pl-waw-wg-101"],}\n',
        marks=pytest.mark.skipif(sys.version_info >= (3, 15), reason="tomllib reads TOML 1.1 there"),
    ),
])
def test_a_vpn_turned_off_in_the_file_ends_without_a_word(host, sent, daemon, tmp_path, after):
    """The host drops the state before the daemon restarts with the new config."""
    file = tmp_path / "config.toml"
    file.write_text("[vpn]\nenabled = true\n")
    config = daemon(config_path=file)
    host.write()
    scheduler.check_vpn_suspension(config)
    host.remove()
    file.write_text(after)
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 1


def test_the_end_is_said_by_what_the_file_says(host, sent, daemon, tmp_path):
    file = tmp_path / "config.toml"
    file.write_text('[vpn]\nenabled = true\nhosts = ["example.com"]\n')
    config = daemon(config_path=file)
    host.write()
    scheduler.check_vpn_suspension(config)
    host.remove()
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 2 and "back in use" in sent[1][1]


def test_a_file_that_cannot_be_read_ends_nothing(host, sent, daemon, monkeypatch, tmp_path):
    config = daemon()
    host.write()
    scheduler.check_vpn_suspension(config)
    host.path.write_text("{")
    scheduler.check_vpn_suspension(config)
    # Nor does a stack that no longer binds the directory.
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "none" / "state.json"))
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 1


def test_a_notice_that_cannot_be_sent_is_not_tried_every_minute(host, daemon, monkeypatch, caplog):
    tries = []

    def explode(*args, **kw):
        tries.append(1)
        raise RuntimeError("talk is down")

    monkeypatch.setattr(scheduler, "_send_operator_alert", explode)
    host.write()
    config = daemon()
    scheduler.check_vpn_suspension(config)
    scheduler.check_vpn_suspension(config)
    assert len(tries) == 1 and "vpn_alert_send_failed" in caplog.text


def test_without_admins_it_is_logged_once(host, sent, daemon, caplog):
    host.write()
    config = daemon(admins=())
    with caplog.at_level(logging.WARNING):
        scheduler.check_vpn_suspension(config)
        scheduler.check_vpn_suspension(config)
    assert sent == [] and caplog.text.count("vpn_alert_undeliverable") == 1


def test_a_database_that_cannot_be_read_is_logged(host, sent, daemon, monkeypatch, caplog):
    config = daemon()
    host.write()

    def refuse(*args, **kw):
        raise OSError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(scheduler.db, "get_db", refuse)
        scheduler.check_vpn_suspension(config)
    assert sent == [] and "vpn_suspension_check_failed" in caplog.text
    scheduler.check_vpn_suspension(config)
    assert len(sent) == 1


def test_the_reason_is_redacted(host, sent, daemon):
    host.write(reason="ERROR saw test-session-key")
    scheduler.check_vpn_suspension(daemon())
    assert "saw [redacted]." in sent[0][1]


def test_no_task_can_write_what_was_announced():
    assert is_reserved_namespace(scheduler.VPN_WATCH_NAMESPACE)
