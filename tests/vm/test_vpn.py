"""The VPN container on a VM: what it may reach, and what fails while it has no tunnel.

The key is made up and the server is a documentation address, so the container
runs, its proxy listens and no tunnel ever comes up. That is enough for the
rules in `host/istota-devbox-egress.sh` for the browser network's `.3`, which
need a real bridge, and for what `istota-stack vpn watch` does about a VPN that
stays down: three restarts, a suspension, and reads that follow it. The cases of
`TestATunnelThatDies` have a tunnel that works, to a WireGuard server in a
network namespace of the VM (`lima.wireguard_peer`), which then stops answering.

Only addresses on the network it shares say anything about the rules: gluetun
sends the rest into the tunnel, where they go nowhere with or without them.

Control `no-vpn-firewall`: the rules are removed. Control `vpn-control-open`:
the container runs without its roles file, as gluetun ships. Control
`vpn-state-unbound`: the stack starts without docker-compose.vpn-state.yml, so
the host suspends the VPN and nothing that reads learns of it.
"""

from __future__ import annotations

import base64
import errno
import json
import secrets
import shlex
import time
import uuid
from datetime import datetime

import pytest

from . import lima
from .test_browser import _connect
from .web import API, WebSession, db_read, sign_in

pytestmark = pytest.mark.vm

LISTED = "example.com"
# Under the listed one, and read only once a tunnel is back: Chrome keeps the direct
# connections it opened during a suspension, so a site it read then says nothing.
LISTED_TOO = f"www.{LISTED}"
UNLISTED = "deb.debian.org"
PROXY = "172.29.0.3:8888"
KEY_FILE = f"{lima.STACK}/secrets/istota_vpn_wireguard_private_key"
STATE_FILE = f"{lima.STACK}/vpn/state.json"
SERVER = "192.0.2.10"
TUNNEL_ADDRESS = "10.64.0.2"
EVENTS_FILE = f"{lima.SCRATCH}/vpn-events"
READERS = ("daemon", "web", "browser")
STATE_OVERLAY = f"{lima.STACK}/src/docker/docker-compose.vpn-state.yml"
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
    """A page nobody asked for before: Chrome answers a repeated one from its cache."""
    return _answer(lima.stack_exec(
        vm, f"python3 -c {shlex.quote(BROWSE)} https://{host}/?{uuid.uuid4().hex}", timeout=300).stdout)


def _web_fetch(vm: lima.Vm, model) -> tuple[str, str]:
    """What WebFetch returned for the listed site and for the other one, in one task."""
    marker = f"e2e:vpnwebfetch-{uuid.uuid4().hex[:8]}"
    model.rescript([{"when": marker, "turns": [
        {"tool_calls": [{"id": "listed", "name": "WebFetch", "arguments": {"url": f"https://{LISTED}/"}}]},
        {"tool_calls": [{"id": "unlisted", "name": "WebFetch", "arguments": {"url": f"https://{UNLISTED}/"}}]},
        {"text": "both were tried"},
    ]}])
    vm.run(f"istota task {shlex.quote(f'vm tier vpn [{marker}]')} -u {lima.USER} --source-type cli")
    lima.wait_for(lambda: "unlisted" in model.tool_results_by_id(), timeout=240, what="the task's two fetches")
    results = model.tool_results_by_id()
    return results["listed"], results["unlisted"]


def _address(vm: lima.Vm, service: str) -> str:
    return vm.out("docker inspect -f '{{(index .NetworkSettings.Networks \"istota_browser\").IPAddress}}' "
                  + lima.container(vm, service))


def _up(vm: lima.Vm) -> None:
    lima.wait_healthy(vm)
    lima.wait_for(lambda: vm.ok("curl -sf -m 5 -o /dev/null http://172.29.0.2:9223/health"),
                  timeout=300, what="the browser to answer")


def _stop_the_watch(vm: lima.Vm) -> None:
    """The timer off and no check left running."""
    vm.run("systemctl stop istota-vpn-watch.timer istota-vpn-watch.service")


def _state(vm: lima.Vm) -> dict:
    """The outage as the host recorded it, {} for none."""
    return json.loads(vm.read(STATE_FILE) or "{}")


def _announced(vm: lima.Vm) -> str:
    """The outage the daemon last told the admins about."""
    return db_read(vm, "SELECT value FROM shared_kv WHERE namespace = '_vpn_watch'")


def _vpn_container(vm: lima.Vm) -> tuple[str, str, int]:
    """The VPN container's state, its health and Docker's count of restarts, running or not."""
    status, health, restarts = vm.out(
        "docker inspect -f '{{.State.Status}} {{.State.Health.Status}} {{.RestartCount}}' istota-vpn-1").split()
    return status, health, int(restarts)


def _now(vm: lima.Vm) -> float:
    return float(vm.out("date +%s.%N"))


def _stamp(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def _started(vm: lima.Vm) -> dict[str, str]:
    return {service: vm.out(f"docker inspect -f '{{{{.State.StartedAt}}}}' {lima.container(vm, service)}")
            for service in READERS}


def _watch_log(vm: lima.Vm, since: float) -> str:
    return vm.out(f"journalctl -u istota-vpn-watch.service --since @{since:.0f} -o cat --no-pager")


def _vpn_events(vm: lima.Vm, since: float, event: str) -> list[float]:
    """When Docker said this happened to the VPN container, from what `vpn` records."""
    rows = [row.split(" ", 1) for row in vm.read(EVENTS_FILE).splitlines()]
    return [int(when) / 1e9 for when, what in rows if what == event and int(when) / 1e9 >= since]


def _suspended_by_the_timer(vm: lima.Vm, *, timeout: float = 900) -> dict:
    """The state once the watch has suspended the VPN, with the timer stopped again
    so that nothing retries it under the cases."""
    try:
        lima.wait_for(lambda: _state(vm).get("phase") == "suspended" and _vpn_container(vm)[0] == "exited",
                      timeout=timeout, what="the watch to suspend the VPN")
    finally:
        _stop_the_watch(vm)
    return _state(vm)


def _turn_on(vm: lima.Vm, endpoint: str, public_key: str) -> None:
    lima.apply_config(vm, {"vpn": {
        "enabled": True, "provider": "custom", "hosts": [LISTED], "address": f"{TUNNEL_ADDRESS}/32",
        "endpoint": endpoint, "public_key": public_key,
    }})


def _wait_for_the_proxy(vm: lima.Vm) -> None:
    lima.wait_for(
        lambda: _connect(vm, lima.container(vm, "daemon"), [PROXY], user="10001") == {PROXY: "reached"},
        timeout=120, what="the VPN container's proxy to listen")


@pytest.fixture(scope="module")
def notices(local_stack):
    """What the daemon tells the admin: a function of the room it goes to, whose
    alerts otherwise go to Talk, which this stack has none of."""
    vm = local_stack
    web = WebSession()
    try:
        sign_in(vm, web)
        room = web.post(f"{API}/chat/rooms", json={"name": f"vm tier vpn {uuid.uuid4().hex[:6]}"}).json()
        token = db_read(vm, "SELECT token FROM rooms WHERE name = ?", (room.get("room") or room)["name"])
        vm.run(f"istota user ensure --name {lima.USER} --route {shlex.quote(f'alert=web:{token}')}")
        yield lambda: json.loads(db_read(
            vm, "SELECT json_group_array(body) FROM (SELECT body FROM messages WHERE room_token = ? ORDER BY id)", token))
    finally:
        web.close()
        vm.run(f"istota user ensure --name {lima.USER} --route alert=")


@pytest.fixture(scope="module")
def vpn(local_stack, notices):
    vm = local_stack
    if vm.out(f"stat -c %s {KEY_FILE}") != "0" or "vpn" in lima.stack_config(vm):
        pytest.skip("this VM has a VPN set up; the case would replace it")
    vm.write(KEY_FILE, base64.b64encode(secrets.token_bytes(32)), mode="0400", owner="10001")
    # Within minutes the watch would suspend it, and the cases about a VPN that is
    # merely down would race that. The cases about the watch start it.
    _stop_the_watch(vm)
    # Recorded as they come: Docker remembers its last 256 events, and health checks fill that in minutes.
    vm.run("systemctl stop istota-vmtier-events.service 2>/dev/null || true; "
           f"systemd-run --unit istota-vmtier-events --collect --quiet -p StandardOutput=truncate:{EVENTS_FILE} "
           "docker events --filter container=istota-vpn-1 --format '{{.TimeNano}} {{.Action}}'")
    try:
        if lima.control() == "vpn-state-unbound":
            vm.run(f"mv {STATE_OVERLAY} {lima.SCRATCH}/")
        _turn_on(vm, f"{SERVER}:51820", base64.b64encode(secrets.token_bytes(32)).decode())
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
        vm.run("systemctl stop istota-vmtier-events.service", check=False)
        vm.run("systemctl restart istota-devbox-egress.service", check=False)
        vm.run(f"[ -e {STATE_OVERLAY} ] || mv {lima.SCRATCH}/docker-compose.vpn-state.yml {STATE_OVERLAY}")
        lima.apply_config(vm, {}, drop=("vpn",))
        vm.run(f"truncate -s 0 {KEY_FILE}")
        vm.run(f"rm -f {STATE_FILE}; systemctl start istota-vpn-watch.timer")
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
        listed, unlisted = _web_fetch(vpn, model)
        assert f"could not reach {LISTED} through the VPN" in listed, listed[:500]
        assert "HTTP 200" in unlisted, unlisted[:500]

    def test_doctor_and_vpn_status_say_so(self, vpn):
        check = lima.doctor(vpn, "runtime.vpn")
        assert check["status"] == "warn" and "The host checks the VPN every minute" in check["detail"], check
        shown = vpn.out("istota-stack vpn status")
        assert f"the server {SERVER}:51820" in shown and "not known" in shown, shown


class TestAVpnThatStaysDown:
    """In order: the timer suspends it once, and the later cases act on that suspension."""

    @pytest.fixture(scope="class")
    def outage(self, vpn, notices):
        """The suspension, by the timer as provision.sh installed it."""
        lima.wait_for(lambda: _vpn_container(vpn)[:2] == ("running", "unhealthy"), timeout=120,
                      what="the container to say it has no tunnel")
        assert _state(vpn) == {}
        assert vpn.out("systemctl is-enabled istota-vpn-watch.timer") == "enabled"
        started, since = _started(vpn), _now(vpn)
        vpn.run("systemctl start istota-vpn-watch.timer")
        state = _suspended_by_the_timer(vpn)
        print(f"MEASURED never connected: suspended {_stamp(state['suspended_at']) - since:.0f}s after the timer started, "
              f"{_stamp(state['suspended_at']) - _stamp(state['since']):.0f}s after the first miss")
        return {"state": state, "started": started, "since": since}

    def test_it_is_restarted_three_times_then_suspended_and_stopped(self, vpn, outage):
        state = outage["state"]
        assert (state["phase"], state["direct"], state["attempts"]) == ("suspended", True, 3), state
        assert (state["reason"], state["servers"]) == ("no server connected", [SERVER]), state
        assert 240 < _stamp(state["next_retry_at"]) - _stamp(state["suspended_at"]) <= 300, state
        assert len(_vpn_events(vpn, outage["since"], "restart")) == 3
        assert vpn.out(f"stat -c '%a %U' {STATE_FILE}") == "644 root"
        said = _watch_log(vpn, outage["since"])
        assert said.count("WARNING") == 1 and "the VPN is suspended: no server connected" in said, said

    def test_every_reader_sees_the_state_and_cannot_change_it(self, vpn, outage):
        """The host replaces the file by a rename, which a bind of the file itself would miss."""
        probe = ("import json\ntry:\n    open('/run/istota-vpn/state.json', 'a'); refused = 0\n"
                 "except OSError as exc:\n    refused = exc.errno\n"
                 "print('ANSWER=' + json.dumps([json.load(open('/run/istota-vpn/state.json'))['id'], refused]))")
        try:
            for wanted in (outage["state"]["id"], "20260101T000000Z-replaced"):
                vpn.run(f"python3 - {STATE_FILE} {wanted} <<'PY'\n"
                        "import json, os, sys\npath = sys.argv[1]\nstate = json.load(open(path)) | {'id': sys.argv[2]}\n"
                        "json.dump(state, open(path + '.new', 'w'))\nos.chmod(path + '.new', 0o644)\n"
                        "os.replace(path + '.new', path)\nPY")
                for service in READERS:
                    seen = _answer(vpn.out(
                        f"docker exec -u 0 {lima.container(vpn, service)} python3 -c {shlex.quote(probe)}"))
                    assert seen == [wanted, errno.EROFS], service
        finally:
            vpn.write(STATE_FILE, json.dumps(outage["state"]))

    def test_the_browser_reads_the_listed_site_directly(self, vpn, outage):
        assert _browse(vpn, LISTED)["http_status"] == 200

    def test_webfetch_reads_the_listed_site_directly(self, vpn, outage, model):
        listed, _unlisted = _web_fetch(vpn, model)
        assert "HTTP 200" in listed, listed[:500]

    def test_no_reader_was_restarted_for_it(self, vpn, outage):
        assert _started(vpn) == outage["started"]

    def test_the_admin_is_told_once_and_doctor_does_not_alert(self, vpn, outage, notices):
        lima.wait_for(notices, timeout=150, what="the daemon's notice")
        time.sleep(75)  # the gate runs again
        told = notices()
        assert len(told) == 1, told
        for part in ("the VPN is suspended: no server connected. 1 server was tried", "read directly",
                     "istota-stack vpn resume"):
            assert part in told[0], told
        check = lima.doctor(vpn, "runtime.vpn")
        assert check["status"] == "warn" and check["detail"].startswith("the VPN is suspended"), check

    def test_vpn_status_says_so_and_rotate_refuses(self, vpn, outage):
        shown = vpn.out("istota-stack vpn status")
        assert f"suspended since {outage['state']['suspended_at']}: no server connected" in shown, shown
        refused = vpn.run("istota-stack vpn rotate", check=False)
        assert refused.returncode == 1 and "istota-stack vpn resume" in refused.stderr, refused
        assert _vpn_container(vpn)[0] == "exited"

    def test_resume_fails_and_leaves_it_suspended(self, vpn, outage):
        began = _now(vpn)
        result = vpn.run("istota-stack vpn resume", check=False)
        assert result.returncode == 1 and "stays suspended" in result.stderr, result
        state = _state(vpn)
        assert (state["phase"], state["direct"], state["id"]) == ("suspended", True, outage["state"]["id"]), state
        assert 0 < _stamp(state["next_retry_at"]) - began - 300 < 120, state
        assert _vpn_container(vpn)[0] == "exited"

    def test_block_refuses_the_reads_and_direct_lets_them_out_again(self, vpn, outage, model):
        lima.apply_config(vpn, {"vpn": {"when_down": "block"}})
        try:
            _up(vpn)
            state = _state(vpn)
            assert (state["phase"], state["direct"], state["id"]) == ("suspended", False, outage["state"]["id"]), state
            listed = _browse(vpn, LISTED)
            assert (listed["error"], listed["reason"]) == ("navigation_failed", "vpn_unavailable"), listed
            fetched, unlisted = _web_fetch(vpn, model)
            assert f"could not reach {LISTED} through the VPN" in fetched, fetched[:500]
            assert "HTTP 200" in unlisted, unlisted[:500]
        finally:
            lima.apply_config(vpn, {"vpn": {"when_down": "direct"}})
            _up(vpn)
        assert _state(vpn)["direct"] is True
        assert _browse(vpn, LISTED)["http_status"] == 200

    def test_turning_the_vpn_off_ends_it_without_a_notice(self, vpn, outage, notices):
        before = notices()
        lima.apply_config(vpn, {"vpn": {"enabled": False}})
        try:
            _up(vpn)
            assert _state(vpn) == {}
            lima.wait_for(lambda: _announced(vpn) == "", timeout=150,
                          what="the daemon to notice that the outage is over")
            assert notices() == before
        finally:
            lima.apply_config(vpn, {"vpn": {"enabled": True}})
            _up(vpn)
            _wait_for_the_proxy(vpn)


class TestASettingGluetunRefuses:
    def test_it_is_suspended_at_once_with_gluetuns_reason_and_no_key(self, vpn):
        key, wrong = vpn.read(KEY_FILE), f"made-up-{uuid.uuid4().hex}"
        try:
            vpn.write(KEY_FILE, wrong, mode="0400", owner="10001")
            vpn.run("docker restart istota-vpn-1")
            lima.wait_for(lambda: _vpn_container(vpn)[2] >= 2, timeout=120, what="Docker to restart the container twice")
            vpn.run("istota-stack vpn watch")
            state = _state(vpn)
            print(f"REFUSED {state['reason']}")
            assert (state["phase"], state["misses"], state["attempts"]) == ("suspended", 1, 0), state
            assert 3540 < _stamp(state["next_retry_at"]) - _stamp(state["suspended_at"]) <= 3600, state
            assert state["reason"].startswith("ERROR ") and wrong not in json.dumps(state), state
            assert _vpn_container(vpn)[0] == "exited"
        finally:
            vpn.write(KEY_FILE, key, mode="0400", owner="10001")
        # The other key ends that outage, so the VPN is used again and counted from nothing.
        vpn.run("istota-stack up")
        assert _state(vpn) == {}
        _wait_for_the_proxy(vpn)


class TestATunnelThatDies:
    """In order: it works, its server stops answering, and it comes back twice."""

    @pytest.fixture(scope="class")
    def peer(self, vpn):
        addresses = sorted(set(vpn.out(f"for site in {LISTED} {LISTED_TOO}; do getent ahostsv4 $site; done | awk '{{ print $1 }}'").split()))
        with lima.wireguard_peer(vpn, f"{TUNNEL_ADDRESS}/32") as peer:
            peer.count(addresses)
            vpn.write(KEY_FILE, peer.private_key, mode="0400", owner="10001")
            _turn_on(vpn, f"{lima.WG_PEER}:{lima.WG_PORT}", peer.server_public_key)
            _up(vpn)
            lima.wait_for(lambda: _vpn_container(vpn)[1] == "healthy", timeout=180, what="the tunnel to come up")
            yield peer

    def _read_through_the_tunnel(self, vpn, peer, site=LISTED) -> bool:
        before = peer.counted()
        assert _browse(vpn, site)["http_status"] == 200
        return peer.counted() > before

    def test_the_listed_site_is_read_through_it_and_the_watch_does_nothing(self, vpn, peer):
        since = _now(vpn)
        assert self._read_through_the_tunnel(vpn, peer)
        vpn.run("systemctl start istota-vpn-watch.service")
        assert _state(vpn) == {}
        assert "[istota-stack]" not in _watch_log(vpn, since)

    def test_a_server_that_stops_answering_is_noticed_and_the_vpn_suspended(self, vpn, peer):
        vpn.run("systemctl start istota-vpn-watch.timer")
        died = _now(vpn)
        peer.kill()
        state = _suspended_by_the_timer(vpn)
        unhealthy = _vpn_events(vpn, died, "health_status: unhealthy")[0]
        print(f"MEASURED server gone: container unhealthy after {unhealthy - died:.0f}s, "
              f"first miss after {_stamp(state['since']) - died:.0f}s, "
              f"first restart after {_vpn_events(vpn, died, 'restart')[0] - died:.0f}s, "
              f"suspended after {_stamp(state['suspended_at']) - died:.0f}s")
        assert (state["reason"], state["servers"]) == ("no server connected", [lima.WG_PEER]), state
        assert _stamp(state["suspended_at"]) - _stamp(state["since"]) < 360, state
        assert not self._read_through_the_tunnel(vpn, peer)

    def test_the_timers_retry_brings_it_back_and_says_so(self, vpn, peer, notices):
        lima.wait_for(lambda: _announced(vpn) == _state(vpn)["id"], timeout=150, what="the daemon's notice")
        peer.revive()
        since = _now(vpn)
        # Due now rather than in five minutes.
        vpn.write(STATE_FILE, json.dumps(_state(vpn) | {"next_retry_at": "2026-01-01T00:00:00Z"}))
        vpn.run("systemctl start istota-vpn-watch.service")
        print(f"MEASURED server back: {_now(vpn) - since:.0f}s for the retry")
        assert _state(vpn) == {} and "the VPN is up" in _watch_log(vpn, since)
        assert self._read_through_the_tunnel(vpn, peer, LISTED_TOO)
        lima.wait_for(lambda: "the VPN is back in use" in notices()[-1], timeout=150, what="the daemon's notice")

    def test_resume_brings_it_back(self, vpn, peer):
        peer.kill()
        lima.wait_for(lambda: _vpn_container(vpn)[1] == "unhealthy", timeout=400, what="the container to notice")
        for _ in range(4):
            vpn.run("istota-stack vpn watch")
        assert _state(vpn).get("phase") == "suspended", _state(vpn)
        peer.revive()
        vpn.run("istota-stack vpn resume")
        assert _state(vpn) == {} and self._read_through_the_tunnel(vpn, peer, LISTED_TOO)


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
