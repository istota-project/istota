"""The public address entry on `GET /admin/connections`.

Built from `[site]` and the daemon's stored `web.public_address` row; the web
process fetches nothing. Only an install that answers at `localhost` has one.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from istota import db, doctor
from istota.config import Config, SiteConfig


@pytest.fixture
def config(tmp_path):
    config = Config(
        db_path=tmp_path / "istota.db",
        site=SiteConfig(hostname="localhost:8181", public_hostname="istota.example.com", tunnel="cloudflare"),
    )
    db.init_db(config.db_path)
    return config


def _record(config, status, detail="answers", remedy=""):
    row = {"name": "web.public_address", "status": status, "detail": detail, "remedy": remedy,
           "scope": doctor.DEPLOYMENT}
    value = json.dumps({
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "request_id": None, "checks": [row],
    })
    with db.get_db(config.db_path) as conn:
        db.shared_kv_set(conn, doctor.REPORT_NAMESPACE, "report", value, "daemon")


def _entry(config):
    from istota.webui.app import _public_address_connection_payload

    return _public_address_connection_payload(config)


def test_the_settings_and_the_daemons_last_check(config):
    _record(config, "warn", "no connected tunnel", "Check the token.")
    entry = _entry(config)
    check = entry.pop("check")
    assert entry == {
        "id": "public_address",
        "label": "Public address",
        "status": "configured",
        "address": "https://istota.example.com",
        "local_address": "http://localhost:8181",
        "tunnel": "cloudflare",
        "service_url": "http://istota:8080",
    }
    assert (check["status"], check["detail"], check["remedy"], check["stale"]) == (
        "warn", "no connected tunnel", "Check the token.", False)


def test_a_front_of_the_persons_own_sends_to_the_local_port(config):
    config.site.tunnel = ""
    entry = _entry(config)
    assert (entry["tunnel"], entry["service_url"]) == ("", "http://localhost:8181")


def test_off_shows_no_earlier_check(config):
    _record(config, "ok")
    config.site = SiteConfig(hostname="localhost:8181")
    entry = _entry(config)
    assert (entry["status"], entry["address"], entry["check"]) == ("off", "", None)


def test_a_skip_from_before_the_name_was_set_reads_as_unchecked(config):
    _record(config, "skip")
    assert _entry(config)["check"] is None


def test_a_server_at_its_own_address_has_no_entry(config):
    config.site = SiteConfig(hostname="istota.example.com")
    assert _entry(config) is None


async def test_the_index_lists_it_last(config, monkeypatch):
    import istota.webui.app as mod

    monkeypatch.setattr(mod, "_config", config)
    ids = [entry["id"] for entry in (await mod.admin_connections({}))["connections"]]
    assert ids[-1] == "public_address"
