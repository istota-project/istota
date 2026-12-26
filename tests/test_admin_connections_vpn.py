"""The VPN entry on `GET /admin/connections`.

Built from loaded config, the two variables that say whether the keys are set,
and the daemon's stored `runtime.vpn` row; the web process asks the VPN
nothing. `status` is about the settings alone, and no key is in the answer.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("authlib")
pytest.importorskip("fastapi")

from httpx import ASGITransport, AsyncClient, AsyncHTTPTransport, HTTPTransport

from istota import db, doctor
from istota.config import Config, SiteConfig, UserConfig, VpnConfig, WebConfig
from istota.sandbox import vpn_route
from tests.support import vpn_relays
from tests.support.vpn_state import StateFile

INDEX = "/istota/api/admin/connections"
KEY = base64.b64encode(b"never-shown" + bytes(21)).decode()
EXIT = "the VPN's exit is 192.0.2.7 in Warsaw, Poland, through the relay pl-waw-wg-101"


@pytest.fixture
def config(tmp_path):
    config = Config(
        db_path=tmp_path / "istota.db",
        workspace_path=tmp_path / "workspace",
        site=SiteConfig(hostname="example.com"),
        users={"alice": UserConfig(), "bob": UserConfig()},
        web=WebConfig(
            enabled=True,
            oauth2_provider="https://cloud.example.com",
            oauth2_client_id="example-web-client",
            oauth2_client_secret="test-secret",
            session_secret_key="test-session-key",
        ),
        vpn=VpnConfig(
            enabled=True,
            provider="mullvad",
            hosts=["example.org"],
            countries=["Poland"],
            cities=["Warsaw"],
            address="10.64.0.2/32",
        ),
    )
    config.admin_users = {"alice"}
    db.init_db(config.db_path)
    return config


@pytest.fixture(autouse=True)
def key_variables(monkeypatch):
    monkeypatch.setenv(doctor.VPN_KEY_SET_ENV, "1")
    monkeypatch.setenv(doctor.VPN_PRESHARED_KEY_SET_ENV, "0")


@pytest.fixture(autouse=True)
def no_outbound_http(monkeypatch):
    sync = MagicMock(side_effect=AssertionError("Connections must not probe HTTP"))
    async_ = AsyncMock(side_effect=AssertionError("Connections must not probe HTTP"))
    monkeypatch.setattr(HTTPTransport, "handle_request", sync)
    monkeypatch.setattr(AsyncHTTPTransport, "handle_async_request", async_)
    yield
    sync.assert_not_called()
    async_.assert_not_called()


@pytest.fixture
def index(config, monkeypatch):
    import istota.webui.app as mod

    monkeypatch.setattr(mod, "_config", config)
    monkeypatch.setattr(mod.app.state, "istota_config", config, raising=False)
    oauth = MagicMock()
    monkeypatch.setattr(mod, "_oauth", oauth)

    async def get(username="alice"):
        async with AsyncClient(transport=ASGITransport(app=mod.app),
                               base_url="https://example.com") as client:
            if username is not None:
                oauth.nextcloud.authorize_access_token = AsyncMock(
                    return_value={"user_id": username},
                )
                login = await client.get("/istota/callback", follow_redirects=False)
                assert login.status_code == 302
            return await client.get(INDEX)

    return get


def _record(config, checks, *, at=None):
    stamp = at or datetime.now(timezone.utc)
    value = json.dumps({
        "at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "request_id": None,
        "checks": checks,
    })
    with db.get_db(config.db_path) as conn:
        db.shared_kv_set(conn, doctor.REPORT_NAMESPACE, "report", value, "daemon")


def _row(status="ok", detail=EXIT, remedy=""):
    return {"name": "runtime.vpn", "status": status, "detail": detail, "remedy": remedy,
            "scope": doctor.DEPLOYMENT}


def vpn_entry(response) -> dict:
    assert response.status_code == 200, response.text
    return next(e for e in response.json()["connections"] if e["id"] == "vpn")


async def test_the_configured_facts_and_the_exact_shape(index):
    entry = vpn_entry(await index())
    assert entry == {
        "id": "vpn",
        "label": "VPN",
        "enabled": True,
        "status": "configured",
        "provider": "mullvad",
        "uses": ["browser", "web_fetch", "feeds"],
        "all_sites": False,
        "hosts": ["example.org"],
        "direct_hosts": [],
        "when_down": "direct",
        "suspension": None,
        "countries": ["Poland"],
        "cities": ["Warsaw"],
        "relays": [],
        "owned_only": False,
        "exits": {},
        "host_exits": {},
        "exits_supported": True,
        "endpoint": "",
        "problem": None,
        "missing_keys": [],
        "key_set": True,
        "preshared_key_set": False,
        "check": None,
    }


async def test_off_is_disabled_and_keeps_the_settings(config, index):
    config.vpn.enabled = False
    entry = vpn_entry(await index())
    assert (entry["enabled"], entry["status"]) == (False, "disabled")
    assert entry["provider"] == "mullvad"
    assert entry["missing_keys"] == []


async def test_the_parts_that_use_it(config, index):
    config.vpn.uses = ["feeds"]
    assert vpn_entry(await index())["uses"] == ["feeds"]


@pytest.fixture
def relays(tmp_path, monkeypatch):
    """The host's list of relays. It is not there until a test writes it."""
    return vpn_relays.RelaysFile(tmp_path / "relays.json").used_by(monkeypatch, vpn_route)


def _exit(*relays, place="", problem="") -> dict:
    return {"place": place, "relays": list(relays), "problem": problem}


@pytest.mark.parametrize("provider,supported", [("mullvad", True), ("airvpn", False)])
async def test_the_written_exits_as_they_were_loaded(config, index, relays, caplog, provider, supported):
    """Broken ones included, since what is read through them fails. They need no list."""
    config.vpn.provider = provider
    config.vpn.exits = {"warsaw": ["pl-waw-wg-102", "pl-waw-wg-101"], "new_york": []}
    config.vpn.host_exits = {"pl": "warsaw", "shop.example.pl": "default", "example.net": "malmo", "example.com": ""}
    entry = vpn_entry(await index())
    assert entry["exits"] == {
        "warsaw": _exit("pl-waw-wg-102", "pl-waw-wg-101"),
        "new_york": _exit(problem="it names no relay"),
    }
    assert list(entry["exits"]) == ["warsaw", "new_york"]
    assert entry["host_exits"] == config.vpn.host_exits
    assert entry["exits_supported"] is supported
    assert "relays.json" not in caplog.text


async def test_a_place_has_the_relays_that_the_list_gives_it_now(config, index, relays):
    config.vpn.exits = {
        "malmo": {"country": "Sweden", "city": "malmo"}, "usa": {"country": "USA", "city": ""},
    }
    relays.write()
    assert vpn_entry(await index())["exits"] == {
        "malmo": _exit("se-mma-wg-001", "se-mma-wg-002", "se-mma-wg-101", place="malmo, Sweden"),
        "usa": _exit("us-nyc-wg-301", "us-nyc-wg-501", "us-pdx-wg-001", place="USA"),
    }
    relays.write([["se-mma-wg-007", "Sweden", "Malmö", False], ["us-pdx-wg-001", "USA", "Portland OR", False]])
    entry = vpn_entry(await index())
    assert entry["exits"]["malmo"]["relays"] == ["se-mma-wg-007"]


async def test_owned_only_keeps_the_owned_relays_of_both_forms(config, index, relays):
    config.vpn.owned_only = True
    config.vpn.exits = {
        "malmo": {"country": "Sweden", "city": "Malmö"},
        "portland": {"country": "USA", "city": "Portland OR"},
        "warsaw": ["pl-waw-wg-101", "pl-waw-wg-002"],
        "rented": ["pl-waw-wg-101"],
    }
    relays.write()
    entry = vpn_entry(await index())
    assert entry["owned_only"] is True
    assert entry["exits"] == {
        "malmo": _exit("se-mma-wg-001", "se-mma-wg-002", place="Malmö, Sweden"),
        "portland": _exit(
            place="Portland OR, USA", problem="mullvad has servers in Portland OR, USA, and owns none of them",
        ),
        "warsaw": _exit("pl-waw-wg-002"),
        "rented": _exit(problem="mullvad owns none of its relays"),
    }


async def test_a_place_without_a_relay_says_why(config, index, relays):
    config.vpn.exits = {"new_york": {"country": "USA", "city": "New York"}}
    entry = vpn_entry(await index())
    assert entry["exits"]["new_york"] == _exit(
        place="New York, USA", problem="there is no usable list of mullvad's servers",
    )
    assert entry["status"] == "configured"
    relays.write()
    assert vpn_entry(await index())["exits"]["new_york"]["problem"] == (
        'mullvad has no city "New York" in USA. Close to it: New York NY'
    )


async def test_a_key_pasted_as_a_place_is_not_shown(config, index, relays):
    config.vpn.exits = {
        "one": {"country": KEY, "city": ""},
        "two": {"country": "Sweden", "city": KEY},
        "three": {"country": KEY, "city": "Malmö"},
    }
    relays.write()
    response = await index()
    exits = vpn_entry(response)["exits"]
    assert KEY not in response.text
    assert [exits[name]["place"] for name in exits] == ["(a key)", "(a key), Sweden", "Malmö, (a key)"]
    assert exits["one"]["problem"].startswith('mullvad has no country "(a key)"')


@pytest.mark.parametrize("settings", [{"provider": "airvpn"}, {"enabled": False}, {"uses": []}])
async def test_a_place_that_nothing_reads_through_has_no_relay_and_no_reason(
    config, index, relays, caplog, settings,
):
    """`exits_supported`, or the VPN not being used, says it; and the list may well
    not be there, which is then no fault to log."""
    config.vpn.exits = {"malmo": {"country": "Sweden", "city": "Malmö"}}
    config.vpn.owned_only = True
    for name, value in settings.items():
        setattr(config.vpn, name, value)
    assert vpn_entry(await index())["exits"] == {"malmo": _exit(place="Malmö, Sweden")}
    assert "relays.json" not in caplog.text


async def test_a_problem_is_incomplete(config, index):
    config.vpn.address = ""
    entry = vpn_entry(await index())
    assert entry["status"] == "incomplete"
    assert entry["problem"] == config.vpn.problem()


@pytest.mark.parametrize("provider,key,preshared,status,missing", [
    ("mullvad", "0", "0", "incomplete", ["private"]),
    ("mullvad", "1", "0", "configured", []),
    ("airvpn", "1", "0", "incomplete", ["preshared"]),
    ("airvpn", "0", "0", "incomplete", ["private", "preshared"]),
    ("airvpn", "1", "1", "configured", []),
])
async def test_a_needed_key_that_is_not_set_is_incomplete(
    config, index, monkeypatch, provider, key, preshared, status, missing,
):
    config.vpn.provider = provider
    monkeypatch.setenv(doctor.VPN_KEY_SET_ENV, key)
    monkeypatch.setenv(doctor.VPN_PRESHARED_KEY_SET_ENV, preshared)
    entry = vpn_entry(await index())
    assert (entry["status"], entry["missing_keys"]) == (status, missing)


async def test_an_unset_variable_is_unknown_and_not_missing(index, monkeypatch):
    monkeypatch.delenv(doctor.VPN_KEY_SET_ENV)
    monkeypatch.setenv(doctor.VPN_PRESHARED_KEY_SET_ENV, "")
    entry = vpn_entry(await index())
    assert (entry["key_set"], entry["preshared_key_set"]) == (None, None)
    assert entry["missing_keys"] == []


async def test_the_server_is_named_for_custom_only(config, index):
    config.vpn.endpoint = "192.0.2.10:51820"
    assert vpn_entry(await index())["endpoint"] == ""
    config.vpn.provider = "custom"
    config.vpn.public_key = KEY
    response = await index()
    entry = vpn_entry(response)
    assert (entry["status"], entry["endpoint"]) == ("configured", "192.0.2.10:51820")
    assert KEY not in response.text


async def test_a_key_pasted_as_the_public_key_is_not_shown(config, index):
    config.vpn.provider = "custom"
    config.vpn.endpoint = "192.0.2.10:51820"
    config.vpn.public_key = f"PrivateKey = {KEY}"
    response = await index()
    assert vpn_entry(response)["status"] == "incomplete"
    assert KEY not in response.text


async def test_the_last_check_is_attached_and_redacted(config, index):
    at = datetime.now(timezone.utc).replace(microsecond=0)
    _record(config, [
        {"name": "runtime.egress_hold", "status": "ok", "detail": "x", "remedy": "",
         "scope": doctor.DEPLOYMENT},
        _row("warn", f"{EXIT}; saw {config.web.session_secret_key}", "Rotate."),
    ], at=at)
    assert vpn_entry(await index())["check"] == {
        "status": "warn",
        "detail": f"{EXIT}; saw [redacted]",
        "remedy": "Rotate.",
        "at": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stale": False,
    }


async def test_a_failed_check_leaves_the_settings_configured(config, index):
    _record(config, [_row("fail", "the VPN is not running or does not answer")])
    entry = vpn_entry(await index())
    assert (entry["status"], entry["check"]["status"]) == ("configured", "fail")


async def test_a_report_without_the_row_is_never_checked(config, index):
    """The boot run leaves `runtime.vpn` out."""
    _record(config, [])
    assert vpn_entry(await index())["check"] is None


async def test_an_old_report_is_stale(config, index):
    import istota.webui.app as mod

    bound = (config.scheduler.doctor_check_interval * mod._DOCTOR_STALE_INTERVALS
             + mod._DOCTOR_STALE_SLACK_SECONDS)
    _record(config, [_row()], at=datetime.now(timezone.utc) - timedelta(seconds=bound + 120))
    assert vpn_entry(await index())["check"]["stale"] is True


async def test_a_report_that_cannot_be_read_keeps_the_card(index, monkeypatch, caplog):
    monkeypatch.setattr(doctor, "read_reports", MagicMock(side_effect=OSError("disk")))
    entry = vpn_entry(await index())
    assert (entry["status"], entry["check"]) == ("configured", None)
    assert "vpn_connection_report_unread err=OSError" in caplog.text


@pytest.mark.parametrize("username,status", [("bob", 403), (None, 401)])
async def test_only_an_admin_reads_it(index, username, status):
    response = await index(username)
    assert response.status_code == status
    assert "mullvad" not in response.text


async def test_a_key_pasted_as_the_server_is_not_sent(index, config):
    key = base64.b64encode(b"k" * 32).decode()
    config.vpn = VpnConfig(enabled=True, provider="custom", address="10.64.0.2/32", endpoint=key)
    response = await index()
    assert vpn_entry(response)["status"] == "incomplete"
    assert key not in response.text


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(vpn_route, "STATE_FILE", str(tmp_path / "state.json"))
    return StateFile(tmp_path / "state.json")


async def test_what_reads_do_while_it_is_down(config, index):
    config.vpn.when_down = "block"
    assert vpn_entry(await index())["when_down"] == "block"


async def test_a_suspension_is_the_status(host, config, index):
    host.write(direct=False, servers=["192.0.2.10", "192.0.2.11"])
    entry = vpn_entry(await index())
    assert entry["status"] == "suspended"
    assert entry["suspension"] == {
        "phase": "suspended",
        "direct": False,
        "since": "2026-12-24T09:00:00Z",
        "reason": "no server connected",
        "servers_tried": 2,
        "next_retry_at": "2026-12-24T09:10:00Z",
    }


async def test_a_suspension_outranks_the_settings_that_caused_it(host, config, index):
    """The reason names what is wrong, and only it says what reads do now."""
    config.vpn.address = ""
    host.write(reason="[vpn] address is not set", next_retry_at="")
    entry = vpn_entry(await index())
    assert (entry["status"], entry["suspension"]["next_retry_at"]) == ("suspended", "")
    assert entry["problem"] == config.vpn.problem()


async def test_an_outage_that_is_not_a_suspension_keeps_the_status(host, index):
    host.write(phase="failing", direct=False, suspended_at="", next_retry_at="")
    entry = vpn_entry(await index())
    assert (entry["status"], entry["suspension"]["phase"]) == ("configured", "failing")


@pytest.mark.parametrize("settings", [{"enabled": False}, {"uses": []}, {"hosts": []}])
async def test_a_vpn_that_is_not_used_has_no_outage(host, config, index, settings):
    host.write()
    for name, value in settings.items():
        setattr(config.vpn, name, value)
    entry = vpn_entry(await index())
    assert entry["suspension"] is None and entry["status"] != "suspended"


async def test_the_reason_is_redacted(host, config, index):
    host.write(reason=f"ERROR saw {config.web.session_secret_key} and {KEY}")
    response = await index()
    assert vpn_entry(response)["suspension"]["reason"] == "ERROR saw [redacted] and (a key)"
    assert KEY not in response.text
