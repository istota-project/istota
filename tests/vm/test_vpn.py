"""The VPN container on a VM: what it may reach, and what fails while it has no tunnel.

The key is made up and the server is a documentation address, so the container
runs, its proxy listens and no tunnel ever comes up. That is enough for the
rules in `host/istota-devbox-egress.sh` for the browser network's `.3`, which
need a real bridge, and for the rule that a listed site is never read directly.
What a working tunnel does is a check by hand (spec: vpn-for-web-reads).

Only addresses on the network it shares say anything about the rules: gluetun
sends the rest into the tunnel, where they go nowhere with or without them.

Control `no-vpn-firewall`: the rules are removed. Control `vpn-control-open`:
the container runs without its roles file, as gluetun ships.
"""

from __future__ import annotations

import base64
import json
import secrets
import shlex

import pytest

from . import lima
from .test_browser import _connect

pytestmark = pytest.mark.vm

LISTED = "example.com"
UNLISTED = "deb.debian.org"
PROXY = "172.29.0.3:8888"
KEY_FILE = f"{lima.STACK}/secrets/istota_vpn_wireguard_private_key"
DAEMON_PORT = 18904

PROXY_ASK = r"""
import json, socket, sys
target, request = sys.argv[1], sys.argv[2].encode()
s = socket.create_connection(("vpn", 8888), 5)
s.settimeout(15)
try:
    s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    answer = s.recv(1000).split(b"\r\n")[0].decode()
    if request and " 200 " in answer:
        s.sendall(request)
        answer = s.recv(1000).split(b"\r\n")[0].decode()
except OSError as exc:
    answer = type(exc).__name__
print("ANSWER=" + json.dumps(answer))
"""

BROWSE = r"""
import json, os, sys, urllib.error, urllib.request
request = urllib.request.Request("http://browser:9223/browse", method="POST",
    data=json.dumps({"url": sys.argv[1], "timeout": 60}).encode(),
    headers={"Content-Type": "application/json", "X-Istota-User": "vm-witness",
             "Authorization": "Bearer " + os.environ["ISTOTA_BROWSER_API_TOKEN"]})
try:
    answer = json.load(urllib.request.urlopen(request, timeout=200))
except urllib.error.HTTPError as exc:
    answer = json.load(exc)
print("ANSWER=" + json.dumps({k: answer.get(k) for k in ("status", "error", "reason", "http_status")}))
"""


def _answer(out: str):
    return json.loads(next(row for row in out.splitlines() if row.startswith("ANSWER="))[len("ANSWER="):])


def _ask_proxy(vm: lima.Vm, service: str, target: str, request: str = "") -> str:
    cid = lima.container(vm, service)
    return _answer(vm.out(
        f"docker exec {cid} python3 -c {shlex.quote(PROXY_ASK)} {target} {shlex.quote(request)}"))


def _browse(vm: lima.Vm, host: str) -> dict:
    return _answer(lima.stack_exec(
        vm, f"python3 -c {shlex.quote(BROWSE)} https://{host}/", timeout=300).stdout)


def _address(vm: lima.Vm, service: str) -> str:
    return vm.out("docker inspect -f '{{(index .NetworkSettings.Networks \"istota_browser\").IPAddress}}' "
                  + lima.container(vm, service))


def _up(vm: lima.Vm) -> None:
    lima.wait_healthy(vm)
    lima.wait_for(lambda: vm.ok("curl -sf -m 5 -o /dev/null http://172.29.0.2:9223/health"),
                  timeout=300, what="the browser to answer")


def _wait_for_the_proxy(vm: lima.Vm) -> None:
    lima.wait_for(
        lambda: _connect(vm, lima.container(vm, "daemon"), [PROXY], user="10001") == {PROXY: "reached"},
        timeout=120, what="the VPN container's proxy to listen")


@pytest.fixture(scope="module")
def vpn(local_stack):
    vm = local_stack
    if vm.out(f"stat -c %s {KEY_FILE}") != "0" or "vpn" in lima.stack_config(vm):
        pytest.skip("this VM has a VPN set up; the case would replace it")
    vm.write(KEY_FILE, base64.b64encode(secrets.token_bytes(32)), mode="0400", owner="10001")
    try:
        lima.apply_config(vm, {"vpn": {
            "enabled": True, "provider": "custom", "hosts": [LISTED], "address": "10.64.0.2/32",
            "endpoint": "192.0.2.10:51820", "public_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        }})
        _up(vm)
        _wait_for_the_proxy(vm)
        if lima.control() == "no-vpn-firewall":
            lima.remove_vpn_rules(vm)
        if lima.control() == "vpn-control-open":
            cid = lima.container(vm, "vpn")
            vm.run(f"docker exec {cid} rm /gluetun/auth/config.toml && docker restart {cid}")
            _wait_for_the_proxy(vm)
        yield vm
    finally:
        vm.run("systemctl restart istota-devbox-egress.service", check=False)
        lima.apply_config(vm, {}, drop=("vpn",))
        vm.run(f"truncate -s 0 {KEY_FILE}")
        lima.wait_healthy(vm)


class TestTheVpnContainersReach:
    @pytest.fixture(scope="class")
    def listener(self, vpn):
        """A port on the daemon's address, which nothing of the stack's listens on there."""
        cid = lima.container(vpn, "daemon")
        vpn.run(f"docker exec -d -u 10001 {cid} timeout 900 python3 -m http.server {DAEMON_PORT} --bind 0.0.0.0 "
                "--directory /usr/share")
        target = f"{_address(vpn, 'daemon')}:{DAEMON_PORT}"
        lima.wait_for(lambda: _connect(vpn, cid, [target], user="10001") == {target: "reached"},
                      timeout=30, interval=1, what="the listener on the daemon")
        with lima.listening_on_the_vm(vpn, lima.running_image(vpn, "browser")):
            yield target

    def test_it_has_its_fixed_address_on_the_browsers_network_alone(self, vpn):
        networks = json.loads(vpn.out(
            "docker inspect -f '{{json .NetworkSettings.Networks}}' " + lima.container(vpn, "vpn")))
        assert {name: n["IPAddress"] for name, n in networks.items()} == {"istota_browser": "172.29.0.3"}

    def test_no_other_container_mounts_its_key(self, vpn):
        for service, there in (("vpn", True), ("daemon", False), ("web", False), ("browser", False)):
            assert vpn.ok(f"docker exec {lima.container(vpn, service)} "
                          "test -e /run/secrets/istota_vpn_wireguard_private_key") is there, service

    def test_it_opens_nothing_on_the_network_it_shares(self, vpn, listener):
        gateway = vpn.out("docker network inspect -f '{{(index .IPAM.Config 0).Gateway}}' istota_browser")
        targets = [listener, "172.29.0.2:9223", f"{gateway}:{lima.VM_LISTENER_PORT}"]
        from_daemon = _connect(vpn, lima.container(vpn, "daemon"), targets, user="10001")
        assert set(from_daemon.values()) == {"reached"}, f"the in-session control: {from_daemon}"

        def reached(target: str) -> bool:
            host, port = target.split(":")
            return vpn.ok(f"docker exec {lima.container(vpn, 'vpn')} nc -w 5 {host} {port} </dev/null >/dev/null 2>&1")

        assert reached("127.0.0.1:8888"), "the probe itself does not connect"
        assert [t for t in targets if reached(t)] == []

    def test_its_proxy_connects_the_browser_to_no_private_address(self, vpn, listener):
        assert " 200 " not in _ask_proxy(vpn, "browser", listener)

    def test_the_browser_reaches_the_proxy_and_no_other_port(self, vpn):
        outcome = _connect(vpn, lima.container(vpn, "browser"), [PROXY, "172.29.0.3:53"])
        assert outcome[PROXY] == "reached", outcome
        assert outcome["172.29.0.3:53"] != "reached", outcome

    def test_the_browser_cannot_stop_it_through_its_proxy(self, vpn):
        """gluetun's control server is on its loopback, which its proxy connects to."""
        body = '{"status":"stopped"}'
        answer = _ask_proxy(vpn, "browser", "127.0.0.1:8000",
                            f"PUT /v1/vpn/status HTTP/1.0\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n{body}")
        assert " 401 " in answer, answer

    def test_a_devbox_does_not_reach_the_proxy(self, vpn):
        cid = lima.container(vpn, f"devbox-{lima.USER}")
        assert cid, "no devbox is running"
        outcome = _connect(vpn, cid, [PROXY, f"{UNLISTED}:80"])
        assert outcome[f"{UNLISTED}:80"] == "reached", outcome
        assert outcome[PROXY] != "reached", outcome


class TestWithoutATunnel:
    def test_the_browser_reads_the_other_sites_and_not_the_listed_one(self, vpn):
        unlisted, listed = _browse(vpn, UNLISTED), _browse(vpn, LISTED)
        assert unlisted["http_status"] == 200, unlisted
        assert (listed["error"], listed["reason"]) == ("navigation_failed", "vpn_unavailable"), listed

    def test_webfetch_reads_the_other_sites_and_not_the_listed_one(self, vpn, model):
        marker = "[e2e:vpnwebfetch]"
        model.rescript([{"when": marker, "turns": [
            {"tool_calls": [{"id": "listed", "name": "WebFetch", "arguments": {"url": f"https://{LISTED}/"}}]},
            {"tool_calls": [{"id": "unlisted", "name": "WebFetch", "arguments": {"url": f"https://{UNLISTED}/"}}]},
            {"text": "both were tried"},
        ]}])
        vpn.run(f"istota task {shlex.quote('vm tier vpn ' + marker)} -u {lima.USER} --source-type cli")
        lima.wait_for(lambda: "unlisted" in model.tool_results_by_id(), timeout=240,
                      what="the task's two fetches")
        results = model.tool_results_by_id()
        assert f"could not reach {LISTED} through the VPN" in results["listed"], results["listed"][:500]
        assert "HTTP 200" in results["unlisted"], results["unlisted"][:500]

    def test_doctor_and_vpn_status_say_so(self, vpn):
        check = lima.doctor(vpn, "runtime.vpn")
        assert check["status"] == "fail" and "reads of its sites fail" in check["detail"], check
        shown = vpn.out("istota-stack vpn status")
        assert "the server 192.0.2.10:51820" in shown and "not known" in shown, shown


class TestTurnedOff:
    def test_the_container_goes_and_the_site_is_read_directly(self, vpn):
        lima.apply_config(vpn, {"vpn": {"enabled": False}})
        try:
            _up(vpn)
            assert vpn.out("docker ps -aq --filter label=com.docker.compose.service=vpn") == ""
            assert vpn.out(f"stat -c %s {KEY_FILE}") != "0"
            listed = _browse(vpn, LISTED)
            assert listed["http_status"] == 200, listed
        finally:
            lima.apply_config(vpn, {"vpn": {"enabled": True}})
            _up(vpn)
            _wait_for_the_proxy(vpn)
