"""A public name beside `localhost`, and the tunnel container's reach.

The stack is the local VM's (`lima.host_folder_mode`) with sign-in as the Mac
app sets it up: a local code or an email password. `istota-stack public-address`
turns the name on and off, as a person runs it.

With `--proxy` the front is the person's own and reaches the loopback port with
the public name as the `Host`, which is what these cases send: a password signs
in there, a local code does not, and `localhost` keeps both.

With `--tunnel` the token is well formed and made up. Cloudflare refuses it, so
cloudflared gives up and Docker starts it again, about once a minute: enough for
`status`, and for the network the rules in `host/istota-devbox-egress.sh` match
by its bridge. The probes run beside it on that network, from the daemon's
image: cloudflared's has no shell, and a restart would take a shared namespace's
interface away under a probe, which then reads as a refusal. A tunnel that
connects needs an account at Cloudflare and is not witnessed here.

Control `no-tunnel-firewall`: those rules are removed.
"""

from __future__ import annotations

import base64
import json
import shlex
import uuid

import pytest

from tests.support import web_sign_in

from . import lima
from .test_browser import CONNECT_PROBE
from .test_host_folder import _connect
from .web import API, WebSession, sign_in, sign_in_with

pytestmark = pytest.mark.vm

NAME = "istota.example.com"
NGINX = "istota:8080"  # where the tunnel sends the public name
TOKEN_FILE = f"{lima.STACK}/secrets/istota_cloudflare_tunnel_token"

HTTP_PROBE = r"""
import json, sys, urllib.error, urllib.request
out = {}
for host in json.loads(sys.argv[1]):
    request = urllib.request.Request("http://istota:8080/istota/api/setup/state", headers={"Host": host})
    try:
        answer = urllib.request.urlopen(request, timeout=10)
        out[host] = [answer.status, json.load(answer)["phase"]]
    except urllib.error.HTTPError as exc:
        out[host] = [exc.code, ""]
print("ANSWER=" + json.dumps(out))
"""


def _site(vm: lima.Vm) -> dict:
    return lima.stack_config(vm)["site"]


def _address_status(vm: lima.Vm) -> dict:
    return json.loads(vm.out("istota-stack public-address status --json"))


def _code(vm: lima.Vm) -> str:
    return lima.stack_exec(vm, "istota web login-code").stdout.strip().splitlines()[-1]


def _spend(web: WebSession, code: str):
    return web_sign_in.post_sync(web, web_sign_in.LOCAL_SIGN_IN, {"code": code},
                                 web_sign_in.csrf_sync(web, "local"), web.origin)


def _methods(web: WebSession) -> list[str]:
    return web.get(web_sign_in.CONTEXT, params={"page": "login"}).json()["methods"]


@pytest.fixture(scope="module")
def stack(host_folder_stack):
    """The host-folder stack with the Mac app's sign-in methods and somebody who
    has a password, which `public-address set` asks for. Yields the VM and the password."""
    vm = host_folder_stack
    lima.ensure_metadata_namespace(vm)
    before = lima.stack_config(vm).get("web", {})
    assert "public_hostname" not in _site(vm), "a session before this one left a public address on"
    lima.apply_config(vm, {"web": {"auth": ["local_code", "email"]}})
    web = WebSession()
    try:
        lima.wait_healthy(vm)
        web.answer(f"{API}/setup/state", timeout=300)
        sign_in(vm, web)
        yield vm, web.password
    finally:
        web.close()
        vm.run("istota-stack public-address off --forget-token", timeout=1200)
        lima.apply_config(vm, {"web": before})
        lima.wait_healthy(vm)


@pytest.fixture
def sessions():
    """The two names an install answers at, one browser each."""
    public, local = WebSession(NAME), WebSession()
    try:
        yield public, local
    finally:
        public.close()
        local.close()


class TestAFrontOfThePersonsOwn:
    @pytest.fixture(scope="class")
    def fronted(self, stack):
        vm, password = stack
        said = vm.out(f"istota-stack public-address set {NAME} --proxy", timeout=1200)
        lima.wait_healthy(vm)
        web = WebSession()
        try:
            web.answer(f"{API}/setup/state", timeout=300)
        finally:
            web.close()
        return vm, password, said

    def test_it_is_set_and_no_tunnel_runs(self, fronted):
        vm, _, said = fronted
        assert _site(vm) == {"hostname": "localhost:8080", "public_hostname": NAME}
        assert "http://localhost:8080" in said, said
        assert lima.container(vm, "cloudflared") == ""
        status = _address_status(vm)
        assert (status["hostname"], status["tunnel"], status["tunnel_state"]) == (NAME, "proxy", ""), status

    def test_a_password_signs_in_at_both_names(self, fronted, sessions):
        _, password, _ = fronted
        public, local = sessions
        sign_in_with(public, password)
        assert "; secure" in public.set_cookie.lower(), "the public name's session cookie is not Secure"
        sign_in_with(local, password)
        assert "; secure" not in local.set_cookie.lower(), "a Secure cookie on plain http"

    def test_a_page_at_one_name_cannot_post_to_the_other(self, fronted, sessions):
        _, password, _ = fronted
        public, local = sessions
        refused = web_sign_in.sign_in_sync(public, "nobody@example.test", password, local.origin)
        assert refused.status_code == 403, refused.text[:500]

    def test_a_local_code_works_at_localhost_and_not_at_the_public_name(self, fronted, sessions):
        vm, _, _ = fronted
        public, local = sessions
        assert "local_code" not in _methods(public) and "local_code" in _methods(local)
        assert public.get("/istota/auth/local").status_code == 404
        code = _code(vm)
        refused = public.post(web_sign_in.LOCAL_SIGN_IN, json={"code": code})
        assert (refused.status_code, refused.json()["state"]) == (404, "method_off"), refused.text[:500]
        # The refusal spent nothing: the same code signs in where it is for.
        accepted = _spend(local, code)
        assert web_sign_in.redirected(accepted), accepted.text[:500]
        assert local.get(f"{API}/me").json()["username"] == lima.USER

    def test_a_front_that_rewrites_the_host_is_refused(self, fronted, sessions):
        """The codes would be on the internet: nginx adds one address for the
        caller, and a second says another proxy came first."""
        _, local = sessions
        assert local.get("/istota/login").status_code == 200
        for header in ({"X-Forwarded-For": "203.0.113.9"}, {"CF-Connecting-IP": "203.0.113.9"}):
            assert local.get("/istota/login", headers=header).status_code == 403, header


@pytest.fixture(scope="module")
def tunneled(stack):
    """The name with the stack's own tunnel, whose token no Cloudflare account has."""
    vm, _ = stack
    fields = {"a": uuid.uuid4().hex, "t": str(uuid.uuid4()),
              "s": base64.b64encode(uuid.uuid4().bytes * 2).decode()}
    token = base64.b64encode(json.dumps(fields).encode()).decode()
    path = f"{lima.SCRATCH}/made-up"
    vm.write(path, token, mode="0600")
    try:
        result = vm.run(f"istota-stack public-address set {NAME} --tunnel --token-file {path}",
                        check=False, timeout=1200)
    finally:
        vm.run(f"rm -f {path}")
    said = result.stdout + result.stderr
    assert result.returncode == 1 and "was not connected after" in said, said
    assert token not in said
    lima.wait_healthy(vm)
    applied = lima.control() == "no-tunnel-firewall"
    if applied:
        lima.remove_tunnel_rules(vm)
    try:
        yield vm, token
    finally:
        if applied:
            vm.run("systemctl restart istota-devbox-egress.service")


def _from_the_tunnel(vm: lima.Vm, probe: str, argument: list[str], *, mark: str) -> dict:
    """A probe's answer from a container on the tunnel's network."""
    image = lima.running_image(vm, "daemon")
    out = vm.out(f"docker run --rm --network istota_tunnel --user 10001 --entrypoint python3 {shlex.quote(image)} "
                 f"-c {shlex.quote(probe)} {shlex.quote(json.dumps(argument))}")
    line = next(row for row in out.splitlines() if row.startswith(mark))
    return json.loads(line[len(mark):])


def _reached(vm: lima.Vm, targets: list[str]) -> list[str]:
    """Which of `targets` answer. nginx is asked last, so that a probe with no
    network cannot pass for one that was refused."""
    outcome = _from_the_tunnel(vm, CONNECT_PROBE, [*targets, NGINX], mark="CONNECT=")
    assert outcome.pop(NGINX) == "reached", f"the in-session control: the probe has no network: {outcome}"
    return sorted(target for target, result in outcome.items() if result == "reached")


class TestATunnelCloudflareRefuses:
    def test_it_runs_and_status_says_it_is_connecting(self, tunneled):
        vm, token = tunneled
        assert lima.container(vm, "cloudflared")
        status = _address_status(vm)
        assert (status["hostname"], status["tunnel"], status["tunnel_state"], status["reachable"]) == (
            NAME, "cloudflare", "connecting", False), status
        assert status["tunnel_problem"], status
        assert token not in json.dumps(status)

    def test_its_token_is_the_containers_alone(self, tunneled):
        vm, token = tunneled
        assert vm.out(f"stat -c '%a %u' {TOKEN_FILE}") == "400 10001"
        cid = lima.container(vm, "cloudflared")
        assert token not in vm.out(f"docker inspect {cid}") + vm.out(f"docker logs {cid} 2>&1")
        for service in ("daemon", "web", "nginx", "browser"):
            mounts = vm.out(f"docker inspect -f '{{{{json .Mounts}}}}' {lima.container(vm, service)}")
            assert "tunnel_token" not in mounts, service


class TestWhatTheTunnelReaches:
    """Whoever holds the Cloudflare account chooses what cloudflared connects
    to, so this is what a route written there could reach. The VM answering the
    same targets is each case's in-session control."""

    def test_it_reaches_nginx_at_the_public_name_alone(self, tunneled):
        vm, _ = tunneled
        answers = _from_the_tunnel(vm, HTTP_PROBE, [NAME, "localhost:8080", "other.example.com"], mark="ANSWER=")
        assert answers == {NAME: [200, "configured"], "localhost:8080": [421, ""], "other.example.com": [421, ""]}

    def test_it_reaches_no_other_port_of_nginx(self, tunneled):
        """Port 80 takes any Host. Two containers on one bridge meet the rules
        only while the kernel passes bridged traffic to iptables."""
        vm, _ = tunneled
        assert vm.out("sysctl -n net.bridge.bridge-nf-call-iptables") == "1"
        assert _reached(vm, ["istota:80"]) == []

    def test_it_reaches_the_internet(self, tunneled):
        vm, _ = tunneled
        targets = ["deb.debian.org:80", "region1.v2.argotunnel.com:7844"]
        assert _reached(vm, targets) == targets

    def test_it_finds_no_other_service_by_name(self, tunneled):
        vm, _ = tunneled
        targets = ["daemon:8767", "web:8766", "browser:9223"]
        outcome = _from_the_tunnel(vm, CONNECT_PROBE, targets, mark="CONNECT=")
        assert set(outcome.values()) == {"gaierror"}, outcome

    def test_it_reaches_no_listener_on_the_vm(self, tunneled):
        """On every address the VM holds, its own network's gateway among them."""
        vm, _ = tunneled
        with lima.listening_on_the_vm(vm, lima.running_image(vm, "browser")):
            targets = [f"{address}:{port}" for address in lima.vm_addresses(vm)
                       for port in (lima.VM_LISTENER_PORT, lima.VM_PUBLISHED_PORT)]
            assert any(vm.out("ip -4 -o addr show br-istota-tun | awk '{print $4}' | cut -d/ -f1") in t for t in targets)
            from_vm = _connect(vm, targets)
            assert set(from_vm.values()) == {"reached"}, f"the in-session control: {from_vm}"
            assert _reached(vm, targets) == []

    def test_it_reaches_no_port_on_the_mac(self, tunneled, model, mac_listener):
        """HOST_LOOPBACK_ALLOW opens the model's port to the stack, and not to this."""
        vm, _ = tunneled
        gateway = lima.mac_address(vm)
        allowed = f"{gateway}:{model.port}"
        targets = [f"{gateway}:{mac_listener}", allowed]
        from_vm = _connect(vm, targets)
        assert set(from_vm.values()) == {"reached"}, f"the in-session control: {from_vm}"
        from_daemon = _connect(vm, [allowed], cid=lima.container(vm, "daemon"), user="10001")
        assert from_daemon == {allowed: "reached"}, f"the in-session control: {from_daemon}"
        assert _reached(vm, targets) == []

    def test_it_reaches_no_private_range(self, tunneled):
        vm, _ = tunneled
        targets = [f"{lima.METADATA_ADDR}:80", f"{lima.PRIVATE_ADDR}:80"]
        from_daemon = _connect(vm, targets, cid=lima.container(vm, "daemon"), user="10001")
        assert set(from_daemon.values()) == {"reached"}, f"the in-session control: {from_daemon}"
        assert _reached(vm, targets) == []


class TestOffPutsItBack:
    def test_the_public_name_is_refused_and_localhost_is_as_it_was(self, tunneled, sessions):
        vm, _ = tunneled
        vm.run("istota-stack public-address off --forget-token", timeout=1200)
        lima.wait_healthy(vm)
        public, local = sessions
        local.answer(f"{API}/setup/state", timeout=300)
        assert _site(vm) == {"hostname": "localhost:8080"}
        assert vm.out("docker ps -aq --filter label=com.docker.compose.project=istota "
                      "--filter label=com.docker.compose.service=cloudflared") == ""
        assert vm.out(f"stat -c %s {TOKEN_FILE}") == "0"
        assert public.get("/istota/login").status_code == 403
        assert web_sign_in.redirected(_spend(local, _code(vm)))
        status = _address_status(vm)
        assert (status["hostname"], status["tunnel"], status["reachable"]) == ("", "off", None), status
