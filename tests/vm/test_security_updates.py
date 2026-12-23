"""Automatic security updates on a server (ISSUE-1439), in `direct` ingress.

`provision.sh` against the VM's real apt: a machine without the package gets
it, on, with Debian's and Docker's origins, while another program holds apt's
locks; a second run changes nothing; the opt-out turns it off, and an
operator's own no is left alone. And the stack, which nobody is watching at the
hour these run, comes back by itself after dockerd restarts under it.

The VM is made from Debian's cloud image, which ships the package turned on, so
the first class starts by taking that away, as a netinst machine has it.

Control `security-updates-local-only`: provision.sh with the call inside
INGRESS=local, which is what it did before.
"""

from __future__ import annotations

import time

import pytest

from . import lima

pytestmark = pytest.mark.vm

CONF = "/etc/apt/apt.conf.d"
FILES = f"{CONF}/00istota-auto-upgrades {CONF}/20auto-upgrades {CONF}/51istota-docker-upgrades"
CALL = 'security_updates "$(host_env SECURITY_UPDATES_ENABLED)"'
#: The package and Debian's own default, as the cloud image ships them.
DEBIANS_DEFAULT = (
    "dpkg -s unattended-upgrades >/dev/null 2>&1 "
    "|| DEBIAN_FRONTEND=noninteractive apt-get install -y -qq unattended-upgrades >/dev/null\n"
    "echo 'unattended-upgrades unattended-upgrades/enable_auto_updates boolean true' | debconf-set-selections\n"
    f"install -m 0644 /usr/share/unattended-upgrades/20auto-upgrades {CONF}/20auto-upgrades\n"
)


@pytest.fixture(scope="module")
def host(direct_stack):
    vm = direct_stack
    before = lima.STACK + "/host.env.vmtier-security-updates"
    vm.run(f"cp -p {lima.STACK}/host.env {before}")
    try:
        yield vm
    finally:
        vm.run(f"systemctl stop istota-vmtier-apt-lock 2>/dev/null || true\nmv {before} {lima.STACK}/host.env\nrm -f {FILES}\n"
               f"{DEBIANS_DEFAULT}{lima.STACK}/src/host/provision.sh", timeout=1800)


def provision(vm: lima.Vm, setting: str = "") -> str:
    lima.env_file_set(vm, f"{lima.STACK}/host.env", {"SECURITY_UPDATES_ENABLED": setting})
    script = f"{lima.STACK}/src/host/provision.sh"
    if lima.control() == "security-updates-local-only":
        copy = f"{lima.STACK}/src/host/.provision-local-only.sh"
        vm.run(f"""
awk -v call={CALL!r} 'index($0, call) == 1 {{ print "if [ \\"$(host_env INGRESS)\\" = local ]; then " $0 "; fi"; hit = 1; next }}
    {{ print }} END {{ exit !hit }}' {script} > {copy}
chmod 0755 {copy}""")
        script = copy
    output = vm.out(f"{script} 2>&1", timeout=1800)
    vm.run(f"rm -f {lima.STACK}/src/host/.provision-local-only.sh")
    return output


def switch(vm: lima.Vm) -> str:
    return vm.out("apt-config dump --format '%v%n' APT::Periodic::Unattended-Upgrade")


def state(vm: lima.Vm) -> str:
    return vm.out(f"stat -c '%n %a %Y' {FILES} 2>/dev/null; cat {FILES} 2>/dev/null; true")


class TestAMachineWithoutIt:
    @pytest.fixture(scope="class")
    def provisioned(self, host):
        """Provisioned with every one of apt's locks held for its first 20 seconds."""
        host.run("DEBIAN_FRONTEND=noninteractive apt-get purge -y -qq unattended-upgrades >/dev/null\n"
                 f"rm -f {FILES}")
        assert switch(host) == ""
        host.run("""
systemd-run --quiet --collect --unit=istota-vmtier-apt-lock python3 -I -c '
import fcntl, time
held = [open(path, "a") for path in
        ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock", "/var/lib/apt/lists/lock")]
for f in held:
    fcntl.lockf(f, fcntl.LOCK_EX)
open("/run/istota-vmtier-apt-lock", "w").close()
time.sleep(20)'
until [ -e /run/istota-vmtier-apt-lock ]; do sleep 0.2; done
rm -f /run/istota-vmtier-apt-lock""", timeout=60)
        return host, provision(host)

    def test_it_waits_for_apts_lock(self, provisioned):
        _, output = provisioned
        assert "another program holds apt's lock" in output, output

    def test_it_is_on_for_debian_and_for_docker(self, provisioned):
        vm, _ = provisioned
        assert switch(vm) == "1"
        dry_run = vm.out("unattended-upgrade --dry-run --debug 2>&1", timeout=900)
        allowed = next(line for line in dry_run.splitlines() if "Allowed origins are" in line)
        assert "origin=Debian,codename=trixie-security,label=Debian-Security" in allowed, allowed
        assert "o=Docker,l=Docker CE,a=trixie,c=stable" in allowed, allowed
        assert vm.out("systemctl is-enabled apt-daily-upgrade.timer") == "enabled"

    def test_nothing_reboots_the_machine(self, provisioned):
        vm, _ = provisioned
        assert vm.out("apt-config dump --format '%v%n' Unattended-Upgrade::Automatic-Reboot") in ("", "false")

    def test_a_second_provision_changes_nothing(self, provisioned):
        vm, _ = provisioned
        before = state(vm)
        time.sleep(1)
        provision(vm)
        assert state(vm) == before

    def test_opting_out_turns_it_off_and_back_in_on(self, provisioned):
        vm, _ = provisioned
        provision(vm, "0")
        assert switch(vm) == "0"
        assert not vm.ok(f"test -e {CONF}/51istota-docker-upgrades")
        provision(vm, "1")
        assert switch(vm) == "1"
        assert vm.ok(f"test -e {CONF}/51istota-docker-upgrades")

    def test_dpkg_reconfigures_no_is_the_operators(self, provisioned):
        vm, _ = provisioned
        # At the prompt, on a terminal: without one the package's config script
        # answers with what 20auto-upgrades already says.
        vm.run("script -qec 'dpkg-reconfigure -f readline unattended-upgrades' /dev/null <<< no")
        assert switch(vm) == "0"
        before = state(vm)
        output = provision(vm)
        assert output.count("automatic security updates stay off") == 1, output
        assert switch(vm) == "0" and state(vm) == before

    def test_a_purge_is_the_operators_too(self, provisioned):
        vm, _ = provisioned
        vm.run("DEBIAN_FRONTEND=noninteractive apt-get purge -y -qq unattended-upgrades >/dev/null")
        assert "was removed" in provision(vm)
        assert not vm.ok("dpkg -s unattended-upgrades >/dev/null 2>&1")


class TestDebiansCloudImage:
    def test_opting_out_leaves_what_the_image_had_on(self, host):
        host.run(f"rm -f {FILES}\n{DEBIANS_DEFAULT}")
        shipped = host.read(f"{CONF}/20auto-upgrades")
        provision(host)
        assert host.ok(f"test -e {CONF}/51istota-docker-upgrades && ! test -e {CONF}/00istota-auto-upgrades")
        output = provision(host, "0")
        assert "still on" in output
        assert host.read(f"{CONF}/20auto-upgrades") == shipped
        assert not host.ok(f"test -e {CONF}/51istota-docker-upgrades")


class TestTheStackComesBackAfterDockerRestarts:
    """What an unattended upgrade of Docker's packages does to a running stack."""

    CONTAINERS = "docker ps --format '{{.Names}}' --filter name=istota- | sort"
    IDS = "istota-stack compose ps -q | sort"

    def _comes_back(self, vm: lima.Vm, disturb: str) -> None:
        running = vm.out(self.CONTAINERS)
        ids = vm.out(self.IDS)
        assert "istota-daemon-1" in running
        vm.run(disturb, timeout=1200)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if (vm.out("systemctl is-active istota-stack.service || true") == "active"
                    and vm.out(self.CONTAINERS) == running
                    and vm.out("docker inspect -f '{{.State.Health.Status}}' istota-daemon-1 || true") == "healthy"):
                assert vm.out(self.IDS) != ids, "the containers never went away, so this showed nothing"
                return
            time.sleep(5)
        raise AssertionError(vm.out("systemctl status istota-stack.service docker.service --no-pager; docker ps -a", check=False))

    def test_after_systemctl_restart_docker(self, host):
        self._comes_back(host, "systemctl restart docker")

    def test_after_the_docker_packages_are_installed_over(self, host):
        """`--reinstall` runs the maintainer scripts an upgrade runs."""
        self._comes_back(host, "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --reinstall "
                               "docker-ce containerd.io >/dev/null")
