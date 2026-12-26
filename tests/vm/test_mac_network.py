"""The VM's network toward the Mac, as the Mac's `istota-stack` leaves it.

Lima holds two settings of the instance. `networkOpts.hostLoopback` is off, so
nothing in the VM, root included, reaches a program on the Mac's localhost,
until `allow-host-port` turns it on; and `portForwards` ends with a rule that
ignores every port but the web UI's and the browser console's, so no other
listener in the VM appears on the Mac. The firewall rules for containers are a
layer of their own (row L2, `test_host_folder.py`).

The Mac CLI's own `stop` and `start` bring the tier's VM there, as they do an
instance made before the settings, with the CLI's state in a directory of this
module's. The scripted model needs the loopback, so the fixture gives the VM
back to `lima.Vm.start`, which turns it on again.

Control `mac-network-unsettled` (`scripts/test-vm-negative-control.sh`): the VM
runs without either setting.
"""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request

import pytest

from . import lima

pytestmark = pytest.mark.vm

CLOSE_LAST = ".portForwards = [.portForwards[] | select(.ignore != true)]"


@pytest.fixture(scope="module")
def mac_listener():
    """A listener on the Mac's loopback that answers with a line."""
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(0.5)
    stop = threading.Event()

    def accept() -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                continue
            with conn:
                conn.sendall(b"from-the-mac\n")

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    try:
        yield server.getsockname()[1]
    finally:
        stop.set()
        thread.join(timeout=2)
        server.close()


def _forward_web_port(vm: lima.Vm, port: int) -> None:
    """The Mac's side of the web port's forward; the VM has to be stopped."""
    vm.edit(f".portForwards[0].hostPort = {port}")


@pytest.fixture(scope="module")
def mac(local_stack, tmp_path_factory):
    """`istota-stack` on the Mac against the tier's VM, which it has stopped,
    settled and started; the VM's own list of allowed ports is emptied first."""
    vm = local_stack
    host_env = f"{lima.STACK}/host.env"
    allowed = lima.env_value(vm, host_env, "HOST_LOOPBACK_ALLOW")
    block = lima.env_value(vm, host_env, "HOST_LOOPBACK_BLOCK")
    lima.env_file_set(vm, host_env, {
        "HOST_LOOPBACK_BLOCK": "1", "HOST_GATEWAY_ADDR": lima.mac_address(vm), "HOST_LOOPBACK_ALLOW": ""})
    config = tmp_path_factory.mktemp("mac-config")
    # `start` refuses a web port another program holds, such as the VM of an
    # install in use, so this one's is moved to a free port for the module.
    port = lima.WEB_PORT
    if lima.web_port_is_taken(vm):
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
    state = config / "istota-stack" / f"{vm.name}.env"
    state.parent.mkdir()
    state.write_text(f"PORT={port}\n")

    def run(*argv: str) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [str(lima.mac_cli("")), *argv], capture_output=True, text=True, stdin=subprocess.DEVNULL,
            timeout=900, env={**os.environ, "ISTOTA_LIMA_INSTANCE": vm.name, "XDG_CONFIG_HOME": str(config)})
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    try:
        if lima.control() == "mac-network-unsettled":
            vm.stop()
            _forward_web_port(vm, port)
            vm.edit(CLOSE_LAST)
            vm.start()
        else:
            run("stop")
            _forward_web_port(vm, port)
            run("start")
        lima.wait_healthy(vm)
        run.web_port = port
        yield run
    finally:
        vm.stop()
        _forward_web_port(vm, lima.WEB_PORT)
        vm.start()
        lima.env_file_set(vm, host_env, {"HOST_LOOPBACK_BLOCK": block or "0", "HOST_LOOPBACK_ALLOW": allowed})
        vm.run("systemctl restart istota-devbox-egress.service")
        lima.wait_healthy(vm)


def _root_reaches(vm: lima.Vm, port: int) -> bool:
    probe = f"exec 3<>/dev/tcp/host.lima.internal/{port} && head -n 1 <&3"
    return "from-the-mac" in vm.run(f"timeout 10 bash -c {shlex.quote(probe)}", check=False).stdout


def _mac_connects(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            return True
    except OSError:
        return False


class TestTheMacsLocalhost:
    def test_root_in_the_vm_does_not_reach_it(self, local_stack, mac, mac_listener):
        assert not _root_reaches(local_stack, mac_listener)

    def test_the_vm_resolves_names_and_reaches_the_internet(self, local_stack, mac):
        assert local_stack.ok("curl -sf -o /dev/null --max-time 30 https://deb.debian.org/")

    def test_an_allowed_port_is_reached_until_it_is_denied(self, local_stack, mac, mac_listener):
        mac("allow-host-port", str(mac_listener))
        assert _root_reaches(local_stack, mac_listener)
        lima.wait_healthy(local_stack)
        cid = lima.container(local_stack, "daemon")
        probe = (f"import socket; s = socket.create_connection(('{lima.mac_address(local_stack)}', "
                 f"{mac_listener}), 10); print(s.recv(64).decode())")
        assert "from-the-mac" in local_stack.out(f"docker exec {cid} python3 -c {shlex.quote(probe)}")
        mac("deny-host-port", str(mac_listener))
        assert not _root_reaches(local_stack, mac_listener)
        lima.wait_healthy(local_stack)


class TestTheForwardedPorts:
    def test_the_web_port_is_on_the_mac(self, local_stack, mac):
        deadline = time.monotonic() + 60
        while True:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{mac.web_port}/istota/login", timeout=10) as answer:
                    assert answer.status == 200
                    return
            except (urllib.error.URLError, OSError):
                assert time.monotonic() < deadline, "the web port is not forwarded"
                time.sleep(2)

    @pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
    def test_another_listener_in_the_vm_is_not(self, local_stack, mac, address):
        """A free port on the Mac, so what answers can only be Lima."""
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        unit = f"vmtier-listener-{port}"
        local_stack.run(f"systemd-run --quiet --collect --unit={unit} "
                        f"python3 -m http.server --bind {address} {port}")
        try:
            lima.wait_for(lambda: local_stack.ok(f"curl -sf -o /dev/null http://127.0.0.1:{port}/"),
                          what="the listener in the VM", timeout=30)
            # Lima forwards a new listener within a few seconds.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                assert not _mac_connects(port), f"the VM's {address}:{port} is on the Mac"
                time.sleep(1)
        finally:
            local_stack.run(f"systemctl stop {unit}", check=False)
