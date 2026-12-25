"""What an install with a public name writes for somebody else to open or call.

Each generator is run with `[site] hostname = "localhost:8181"` alone and with
`public_hostname` beside it. An id, or an address registered elsewhere, keeps
the configured name; a link to open on this machine is at 127.0.0.1.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

from istota import db, doctor
from istota.config import Config, SiteConfig, load_config, sms_structural_config_errors
from istota.sharing import events, ocm
from istota.webui.mobile_auth import pairing_server
from istota.workspace.places import share_index_shown
from tests import test_sms_core as sms_core

LOCAL = "localhost:8181"
PUBLIC = "istota.example.com"
ALONE = SiteConfig(hostname=LOCAL)
BOTH = SiteConfig(hostname=LOCAL, public_hostname=PUBLIC)
both_ways = pytest.mark.parametrize("site, host", [(ALONE, LOCAL), (BOTH, PUBLIC)], ids=["alone", "public"])


@both_ways
class TestTheGenerators:
    def test_the_sms_status_callback(self, tmp_path, site, host):
        sent = []

        def send(request):
            sent.append(request)
            return sms_core.SmsSendResult("opaque-1", "accepted", 1)

        config = sms_core._config(tmp_path)
        config.site = site
        asyncio.run(sms_core.deliver_sms(
            config, sms_core._providers(sms_core._adapter(send)),
            logical_key="task-result:1", user_id="alice", text="done",
        ))
        assert sent[0].status_callback_url == f"https://{host}/webhooks/sms/twilio"

    def test_the_address_a_twilio_signature_is_held_to(self, tmp_path, monkeypatch, site, host):
        from urllib.parse import urlencode

        pytest.importorskip("twilio")
        from fastapi.testclient import TestClient
        from twilio.request_validator import RequestValidator

        from istota.transport.sms.providers.registry import make_provider_registry
        from istota.webui import webhook_receiver as receiver
        from tests import test_sms_twilio as twilio

        config = twilio._config(tmp_path)
        config.site = site
        monkeypatch.setattr(receiver, "_config", config)
        monkeypatch.setattr(receiver, "_sms_providers", make_provider_registry(config))
        monkeypatch.setattr(receiver, "reload_config", lambda: None)
        monkeypatch.setattr(receiver.signal, "signal", lambda *_args: None)
        params = twilio._inbound_params(NumMedia="0")

        def post(client, signed_for):
            url = f"https://{signed_for}/webhooks/sms/twilio"
            return client.post("/webhooks/sms/twilio", content=urlencode(params).encode(), headers={
                "content-type": "application/x-www-form-urlencoded",
                "x-twilio-signature": RequestValidator("webhook-secret").compute_signature(url, params),
                "host": "elsewhere.example.net",
            }).status_code

        with TestClient(receiver.app) as client:
            assert post(client, "elsewhere.example.net") == 403
            assert post(client, LOCAL if host == PUBLIC else PUBLIC) == 403
            assert post(client, host) == 200

    def test_the_location_webhook(self, monkeypatch, site, host):
        import istota.webui.app as web

        monkeypatch.setattr(web, "_config", Config(site=site))
        assert web._location_webhook_url("t0ken") == f"https://{host}/webhooks/location?token=t0ken"

    def test_an_event_on_istotas_calendar(self, monkeypatch, site, host):
        from istota.skills import calendar

        built = {}
        monkeypatch.setattr(calendar, "_queue_istota_op", lambda _user, build: built.update(
            build(None, [], Config(site=site))) or {"status": "queued"})
        args = calendar.build_parser().parse_args(
            ["create", "--calendar", "istota", "--summary", "Tax review", "--start", "2026-10-29", "--all-day"])
        calendar._istota_create(args, "alice")
        assert built["uid"].endswith("@" + host.split(":")[0])

    def test_the_calendar_feed(self, site, host):
        base = f"https://{PUBLIC}" if host == PUBLIC else "http://127.0.0.1:8181"
        assert events.feed_url(Config(site=site), "t").startswith(f"{base}/")
        assert events.feed_reachable_elsewhere(Config(site=site)) is (host == PUBLIC)

    def test_an_offer_is_for_the_name_the_id_carries(self, site, host):
        """The endpoint, the federated id and the recipient a sender names are one host."""
        from istota.config import UserConfig

        config = Config(site=site, users={"alice": UserConfig()})
        assert ocm.discovery_document(config)["endPoint"].endswith(f"://{host}/ocm")
        assert ocm._recipient(config, f"alice@https://{host}") == "alice"
        with pytest.raises(ocm._RecipientRefused):
            ocm._recipient(config, f"alice@https://{LOCAL if host == PUBLIC else PUBLIC}")

    def test_the_sharing_page(self, tmp_path, monkeypatch, site, host):
        import istota.webui.app as web

        config = Config(db_path=tmp_path / "istota.db", site=site)
        db.init_db(config.db_path)
        config.sharing.ocm.enabled = True
        monkeypatch.setattr(web, "_config", config)
        listing = web._sharing_listing("alice")
        assert listing["ocm"]["federated_id"] == f"alice@{host}"
        assert listing["ocm"]["enabled"] is True and listing["calendar"]["can_link"] is True
        assert share_index_shown(config, []) is True


def test_a_phone_pairs_with_the_public_name():
    assert pairing_server(Config(site=BOTH)) == f"https://{PUBLIC}/istota/"
    with pytest.raises(ValueError):
        pairing_server(Config(site=ALONE))


def test_a_phone_pairs_with_an_internationalized_name():
    """The loader takes such a name in its xn-- form alone, which is the form a payload carries."""
    site = SiteConfig(hostname=LOCAL, public_hostname="xn--bcher-kva.example")
    assert pairing_server(Config(site=site)) == "https://xn--bcher-kva.example/istota/"


# --- the gates --------------------------------------------------------------------


def _sms(tmp_path, site):
    config = sms_core._config(tmp_path)
    config.site = site
    config.sms.twilio.account_sid = "AC-example"
    config.sms.twilio.auth_token = "auth-secret"
    config.sms.twilio.api_key_sid = "SK-example"
    config.sms.twilio.api_key_secret = "api-secret"
    config.sms.twilio.messaging_service_sid = "MG-example"
    return config


class TestSms:
    def test_a_local_install_still_loads_with_it_on(self, tmp_path):
        """Sending works from there; only the provider's calls back do not arrive."""
        from tests.test_sms_foundation import _valid_sms_config

        path = tmp_path / "config.toml"
        path.write_text(_valid_sms_config().replace("assistant.example.com", LOCAL))
        assert load_config(path).sms.enabled is True

    @pytest.mark.parametrize("site, errors", [
        (ALONE, []), (BOTH, []), (SiteConfig(), ["site.hostname is required"]),
    ])
    def test_only_no_name_at_all_is_an_error(self, tmp_path, site, errors):
        assert sms_structural_config_errors(_sms(tmp_path, site)) == errors

    @pytest.mark.parametrize("site, status", [
        (ALONE, doctor.WARN), (BOTH, doctor.OK), (SiteConfig(hostname="bot.example.com"), doctor.OK),
        (SiteConfig(), doctor.FAIL),
    ], ids=["local", "public_name", "public_hostname", "none"])
    def test_doctor_says_when_a_provider_cannot_call_back(self, tmp_path, site, status):
        result = doctor.check_sms_common(_sms(tmp_path, site), False)
        assert result.status == status
        assert bool(result.remedy) is (status != doctor.OK)


class TestFolderShares:
    @staticmethod
    def _config(site):
        config = Config(site=site)
        config.sharing.ocm.enabled = True
        return config

    def test_the_check_asks_the_public_name(self, monkeypatch):
        config, asked = self._config(BOTH), []

        def fetch(url):
            asked.append(url)
            return 200, ocm.discovery_document(config)

        monkeypatch.setattr(doctor, "_fetch_ocm_discovery", fetch)
        assert doctor.check_sharing_ocm(config, True).status == doctor.OK
        assert asked == [f"https://{PUBLIC}/ocm-provider/"]

    def test_a_local_install_without_one_fails_and_names_the_command(self):
        result = doctor.check_sharing_ocm(self._config(ALONE), True)
        assert result.status == doctor.FAIL and "istota-stack public-address" in result.remedy

    def test_the_nextclouds_own_name_fails(self):
        config = self._config(BOTH)
        config.nextcloud.url = f"https://{PUBLIC}"
        result = doctor.check_sharing_ocm(config, True)
        assert result.status == doctor.FAIL and "public_hostname" in result.detail


class TestWebAuth:
    @staticmethod
    def _results(site, hops=1):
        config = Config(site=site)
        config.web.auth = ["email"]
        config.web.trusted_proxy_hops = hops
        return {r.name.removeprefix("web.auth."): r for r in doctor.check_web_auth(config, False)}

    def test_which_name_mails_link_to(self):
        assert PUBLIC in self._results(BOTH)["site_hostname"].detail
        local = self._results(ALONE)["site_hostname"]
        assert local.status == doctor.OK and "this machine" in local.detail

    def test_the_hop_count_leaves_out_the_front(self):
        """The app counts one more at the public name by itself (`app._client_ip`)."""
        assert "public" in self._results(BOTH, hops=0)["proxy_ip"].remedy
        assert self._results(BOTH)["proxy_ip"].status == doctor.OK


# --- the check's target ------------------------------------------------------------


@pytest.mark.parametrize("local_code", [True, False])
async def test_the_state_route_answers_at_the_public_name_without_a_session(monkeypatch, local_code):
    pytest.importorskip("fastapi")
    from httpx import ASGITransport, AsyncClient

    import istota.webui.app as web

    config = Config(site=BOTH)
    config.web.auth = (["local_code"] if local_code else []) + ["email"]
    monkeypatch.setattr(web, "_config", config)
    async with AsyncClient(transport=ASGITransport(app=web.app), base_url=f"https://{PUBLIC}") as client:
        answer = await client.get("/istota/api/setup/state", headers={
            "X-Forwarded-For": "198.51.100.7, 172.18.0.5", "CF-Connecting-IP": "198.51.100.7"})
        local = await client.get("/istota/api/setup/state", headers={"Host": "localhost:8181"})
    assert (answer.status_code, answer.json()) == (200, {
        "phase": "configured", "public_name": True, "visitor": "unknown"})
    # Doctor reads this as a front that replaced the Host header.
    assert (local.status_code, local.json()) == (200, {"phase": "configured", "public_name": False})


# --- who may still read `[site] hostname` ------------------------------------------


#: Everything here means the local name, or hands both out. A new reader that
#: builds a link, an id or a "is there a public name" gate takes `link_hostname`
#: or `webui.origin.external_origin`.
LOCAL_NAME_READERS = {
    "config.py": {
        "_validate_local_login",      # the codes need localhost:<port>
        "_validate_public_hostname",  # a public name goes beside a loopback one alone
    },
    "doctor.py": {
        "check_web_tls",              # the certificate under `direct` ingress, which has one name
        "own_front_service",         # the local port a person's own front is pointed at
    },
    "webui/app.py": {
        "_trusted_hosts",             # what the host guard answers at
        "_verify_origin",             # whether there is a name to compare with at all
        "_public_address_connection_payload",  # whether this install takes a public name
    },
    "webui/origin.py": {"site_origins"},
    # Names the address a Nextcloud sign-in stops working at.
    "setup_wizard.py": {"_public_address_guide"},
}


def _hostname_readers(tree: ast.AST) -> set[str]:
    """The functions reading `.hostname` off something called `site`."""
    found = set()

    def walk(node, function):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Attribute) and node.attr == "hostname":
            owner = node.value
            if (owner.attr if isinstance(owner, ast.Attribute) else getattr(owner, "id", "")) == "site":
                found.add(function)
        for child in ast.iter_child_nodes(node):
            walk(child, function)

    walk(tree, "<module>")
    return found


def test_only_these_read_the_local_name():
    root = Path(doctor.__file__).parent
    readers = {}
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if ".hostname" in text and "site" in text:
            found = _hostname_readers(ast.parse(text))
            if found:
                readers[path.relative_to(root).as_posix()] = found
    assert readers == LOCAL_NAME_READERS


def test_the_reader_scan_sees_both_spellings():
    source = "def a(config):\n    return config.site.hostname\n\ndef b(site):\n    return site.hostname\n" \
             "\ndef c(url):\n    return url.hostname, config.site.link_hostname\n"
    assert _hostname_readers(ast.parse(source)) == {"a", "b"}
