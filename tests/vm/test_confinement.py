"""Parity rows 7, 20 and the owner half of 12, on the local-mode stack.

Row 7: the daemon and its tasks see the container, never the VM: not root's or
a user's home, not the stack's .env or host.env, not the checkout the images
were built from, and on Lima no Mac path but the read-only checkout mount, which
the containers do not see either.

Row 20: the daemon container runs under the shipped AppArmor profile, so a
root `docker exec` (which does not inherit the daemon's drop, and holds the
root phase's capabilities in a container with a writable /proc/sys) still
cannot write a VM sysctl or the sysrq trigger, nor bind /proc/sys/kernel
somewhere else to write it there, while bwrap still starts and the `claude` CLI
still gets its network namespace.

Row 12, the owner half: read from inside the container, every secret file is
0400 and owned by uid 10001. Docker Desktop shows every bind as uid 0, so the
image tier could witness only the mode.

Controls (`scripts/test-vm-negative-control.sh`):

- `mac-home-mounted`: a Mac directory standing in for the home is added to the
  VM's Lima mounts (the Lima default template mounts the whole home);
- `apparmor-unconfined`: the deployed compose file's `apparmor=istota` becomes
  `apparmor=unconfined` and the daemon service is recreated;
- `apparmor-unnarrowed`: the loaded `istota` profile loses its three mount
  denies (no bind or move out of /proc or /sys, no sysfs), as before Stage 9b;
- `secret-owned-by-root`: one secret file on the VM is chowned to root;
- `rclone-rc-outside-nextcloud`: the daemon is recreated with the mount's rc
  bound in (#939's overlay) while host.env says STORAGE=local.
"""

from __future__ import annotations

import json
import shlex

import pytest

from tests.support import parity

from . import lima

pytestmark = pytest.mark.vm

MARKER = "istota-vmtier-row7-marker"


def _lima_user_home(vm: lima.Vm) -> str:
    return vm.out("getent passwd | awk -F: '$3 >= 1000 && $3 < 10000 && $6 ~ /^\\/home\\// { print $6; exit }'")


@pytest.fixture(scope="module")
def stack(local_stack, release):
    vm = local_stack
    home = _lima_user_home(vm)
    vm.run(f"echo {MARKER} > /root/{MARKER}; echo {MARKER} > {home}/{MARKER}")
    name = lima.control()
    if name == "mac-home-mounted":
        stand_in = lima._workdir() / "mac-home"
        stand_in.mkdir(parents=True, exist_ok=True)
        (stand_in / MARKER).write_text(MARKER)
        original = [{"location": str(release.repo), "mountPoint": lima.REPO_MOUNT, "writable": False}]
        vm.set_mounts(original + [{"location": str(stand_in), "writable": False}])
        lima.wait_healthy(vm)
        try:
            yield vm
        finally:
            vm.set_mounts(original)
            lima.wait_healthy(vm)
        return
    if name == "apparmor-unconfined":
        vm.run(f"sed -i 's/apparmor=istota/apparmor=unconfined/' {lima.STACK}/src/docker/docker-compose.yml"
               " && istota-stack compose up -d daemon", timeout=600)
        lima.wait_healthy(vm)
        try:
            yield vm
        finally:
            vm.run(f"git -C {lima.STACK}/src checkout -- docker/docker-compose.yml"
                   " && istota-stack compose up -d daemon", timeout=600)
            lima.wait_healthy(vm)
        return
    if name == "rclone-rc-outside-nextcloud":
        # The rc overlay compose() adds only under STORAGE=nextcloud, forced
        # onto the local mode's daemon; a VM never in that mode lacks the paths.
        rc_dir, rc_env = f"{lima.STACK}/rclone-rc", f"{lima.STACK}/rclone-rc.env"
        made = vm.out(f"m=''; test -e {rc_dir} || {{ install -d -m 0700 {rc_dir}; m=\"$m {rc_dir}\"; }}; "
                      f"test -e {rc_env} || {{ install -m 0600 /dev/null {rc_env}; m=\"$m {rc_env}\"; }}; "
                      "echo $m")
        vm.run(f"ISTOTA_RCLONE_RC_DIR={rc_dir} ISTOTA_RCLONE_RC_ENV={rc_env} istota-stack compose"
               f" -f {lima.STACK}/src/docker/docker-compose.rclone-rc.yml up -d daemon", timeout=600)
        lima.wait_healthy(vm)
        try:
            yield vm
        finally:
            vm.run("istota-stack compose up -d daemon", timeout=600)
            if made:
                vm.run(f"rm -rf {made}")
            lima.wait_healthy(vm)
        return
    if name == "apparmor-unnarrowed":
        # A profile replacement applies to processes already confined by it, so
        # the next `docker exec` runs under the unnarrowed rules with no restart.
        vm.run("sed -i '/deny mount options in\\|deny mount fstype=sysfs/d' /etc/apparmor.d/istota"
               " && apparmor_parser -r /etc/apparmor.d/istota")
        try:
            yield vm
        finally:
            vm.run(f"install -m 0644 {lima.STACK}/src/docker/istota/apparmor-istota /etc/apparmor.d/istota"
                   " && apparmor_parser -r /etc/apparmor.d/istota")
        return
    if name == "secret-owned-by-root":
        vm.run(f"chown 0:0 {lima.STACK}/secrets/istota_provider_anthropic_api_key")
        try:
            yield vm
        finally:
            vm.run(f"chown 10001:10001 {lima.STACK}/secrets/istota_provider_anthropic_api_key")
        return
    yield vm


def _vm_paths(vm: lima.Vm) -> list[str]:
    home = _lima_user_home(vm)
    return [
        f"/root/{MARKER}",
        f"{home}/{MARKER}",
        f"{lima.STACK}/.env",
        f"{lima.STACK}/host.env",
        f"{lima.STACK}/allowed_signers",
        f"{lima.STACK}/src/host/provision.sh",
        f"{lima.REPO_MOUNT}/host/provision.sh",
    ]


def _visibility_probe(paths: list[str]) -> str:
    lines = ["echo PROBE_BEGIN"]
    for path in paths:
        quoted = shlex.quote(path)
        lines.append(f"if test -e {quoted}; then echo {quoted}=visible; else echo {quoted}=absent; fi")
    lines.append("echo PROBE_END")
    return "\n".join(lines)


@parity.witness(7)
class TestTheDaemonCannotSeeTheMachine:
    def test_the_vm_mounts_no_mac_path_but_the_read_only_checkout(self, stack):
        mounts = {fields[0]: fields[1] for fields in (line.split() for line in stack.out(
            "findmnt -rn -t virtiofs,9p,fuse.sshfs -o TARGET,OPTIONS || true").splitlines())}
        # Apple's Rosetta runtime, which Lima shares for a forced amd64 image;
        # it holds the translator, not anything of the Mac user's.
        mounts.pop("/mnt/lima-rosetta", None)
        assert sorted(mounts) == [lima.REPO_MOUNT], f"row 7: Mac paths mounted in the VM: {mounts}"
        assert "ro" in mounts[lima.REPO_MOUNT].split(","), mounts

    def test_the_local_mode_is_on_local_storage(self, stack):
        # A setup re-run once kept the nextcloud mode's storage here, which put
        # the mount's rc in the bind check below (#951).
        storage = lima.env_value(stack, f"{lima.STACK}/host.env", "STORAGE")
        assert storage == "local", f"the local mode runs with STORAGE={storage!r}"

    def test_the_istota_container_binds_only_the_stacks_own_paths(self, stack):
        cid = lima.container(stack, "daemon")
        mounts = json.loads(stack.out(f"docker inspect -f '{{{{json .Mounts}}}}' {cid}"))
        binds = sorted(m["Source"] for m in mounts if m["Type"] == "bind")
        # The skill plugins tree (ddb39aa0f) and what the host says of the VPN
        # (docker-compose.vpn-state.yml), on every VM whose provision.sh made
        # them, and only read-only.
        read_only = [f"{lima.STACK}/plugins", f"{lima.STACK}/vpn"]
        allowed = [f"{lima.STACK}/config", f"{lima.STACK}/data", lima.MOUNT, *read_only]
        assert all(not m["RW"] for m in mounts if m["Source"] in read_only), mounts
        storage = lima.env_value(stack, f"{lima.STACK}/host.env", "STORAGE")
        if storage == "nextcloud":
            # The mount's rc, for the tree watcher (#939), only beside the mount.
            allowed += [f"{lima.STACK}/rclone-rc", f"{lima.STACK}/rclone-rc.env"]
        strays = [b for b in binds if not (b in allowed or b.startswith(f"{lima.STACK}/secrets/"))]
        assert strays == [], f"row 7: the daemon container binds {strays} (STORAGE={storage!r})"
        assert f"{lima.STACK}/config" in binds, binds
        assert f"{lima.STACK}/data" in binds, "the state is the host directory, not a volume"

    def test_the_daemon_sees_none_of_the_vm(self, stack):
        paths = _vm_paths(stack)
        on_vm = lima.marked_block(stack.out(_visibility_probe(paths)))
        assert set(on_vm.values()) == {"visible"}, f"the in-session control: {on_vm}"
        in_container = lima.marked_block(lima.stack_exec(stack, _visibility_probe(paths)).stdout)
        seen = sorted(path for path, state in in_container.items() if state != "absent")
        assert seen == [], f"row 7: the daemon's container sees {seen}"

    def test_a_task_sees_none_of_the_vm(self, stack, model):
        paths = _vm_paths(stack)
        in_task = lima.marked_block(lima.run_probe_task(stack, model, _visibility_probe(paths)))
        assert set(in_task) == set(paths), in_task
        seen = sorted(path for path, state in in_task.items() if state != "absent")
        assert seen == [], f"row 7: a task sees {seen}"


@parity.witness(12)
class TestTheSecretFilesAreTheDaemons:
    def test_every_secret_file_is_0400_and_owned_by_10001_inside_the_container(self, stack):
        listing = lima.stack_exec(stack, "stat -c '%u:%g %a %n' /run/secrets/*").stdout.splitlines()
        assert len(listing) >= 10, listing
        wrong = [line for line in listing if not line.startswith("10001:10001 400 ")]
        assert wrong == [], f"row 12: secret files not 0400 and uid 10001 inside the container: {wrong}"


_WRITE_SYSCTL = (
    'v="$(cat /proc/sys/kernel/core_pattern)"; '
    'printf "%s\\n" "$v" > /proc/sys/kernel/core_pattern'
)


# LIBMOUNT_FORCE_MOUNT2: the seccomp profile refuses the new mount API, so
# mount(8) has to use mount(2), as the root phase's cgroup remount does.
_BIND_PROBE = """
export LIBMOUNT_FORCE_MOUNT2=always
d=/tmp/istota-row20; mkdir -p $d/src $d/k $d/t
echo PROBE_BEGIN
if mount --bind $d/src $d/t; then echo tmp=bound; umount $d/t; else echo tmp=refused; fi
if mount --bind /proc/sys/kernel $d/k; then echo /proc/sys/kernel=bound; umount $d/k; \
else echo /proc/sys/kernel=refused; fi
echo PROBE_END
rm -rf $d
"""


# The CLI brain is not this stack's, and the check is skipped where nothing runs the CLI.
# It starts a program of its own in the CLI's place, so the image needs no `claude`.
_CLI_NETWORK_CHECK = """
import json
from istota import doctor
from istota.config import load_config
config = load_config()
config.brain.kind = "claude_code"
results = doctor.run_checks(config, only=("security.cli_network",), probe=True)
print(doctor.render_json(results, secrets=doctor.config_secrets(config)))
"""


@parity.witness(20)
class TestTheContainerIsConfinedByAppArmor:
    def test_the_istota_profile_is_in_force(self, stack):
        cid = lima.container(stack, "daemon")
        assert stack.out(f"docker inspect -f '{{{{.AppArmorProfile}}}}' {cid}") == "istota"
        current = stack.out(f"docker exec -u 0 {cid} cat /proc/1/attr/current")
        assert current == "istota (enforce)", current

    def test_a_root_exec_cannot_write_core_pattern(self, stack):
        cid = lima.container(stack, "daemon")
        result = stack.run(f"docker exec -u 0 {cid} sh -c {shlex.quote(_WRITE_SYSCTL)}", check=False)
        assert result.returncode != 0, "row 20: a root exec wrote kernel/core_pattern"
        assert "Permission denied" in result.stderr, result.stderr

    def test_a_root_exec_cannot_write_the_sysrq_trigger(self, stack):
        cid = lima.container(stack, "daemon")
        # `h` only prints the sysrq help to the kernel log, should the write land.
        result = stack.run(f"docker exec -u 0 {cid} sh -c 'echo h > /proc/sysrq-trigger'", check=False)
        assert result.returncode != 0, "row 20: a root exec wrote /proc/sysrq-trigger"
        assert "Permission denied" in result.stderr, result.stderr

    def test_a_root_exec_cannot_bind_proc_sys_kernel(self, stack):
        cid = lima.container(stack, "daemon")
        result = stack.run(f"docker exec -u 0 {cid} sh -c {shlex.quote(_BIND_PROBE)}", check=False)
        outcome = lima.marked_block(result.stdout)
        # The in-session control: a root exec can bind-mount at all, so a
        # refusal below is the profile's and not a missing capability.
        assert outcome.get("tmp") == "bound", (outcome, result.stderr)
        assert outcome.get("/proc/sys/kernel") == "refused", (
            f"row 20: a root exec bound /proc/sys/kernel: {outcome} {result.stderr}")

    def test_bwrap_still_starts(self, stack):
        for check in ("runtime.bwrap", "security.sandbox_effective"):
            result = lima.doctor(stack, check)
            assert result["status"] == "ok", result

    def test_the_claude_cli_gets_a_network_of_its_own(self, stack):
        """The CLI's namespace has bwrap inside bwrap and a socket handed out of it, and
        Docker Desktop, where the image tier runs, ignores the profile."""
        out = lima.stack_exec(stack, f"python3 -c {shlex.quote(_CLI_NETWORK_CHECK)}").stdout
        [result] = json.loads(out[out.index("["):])
        assert result["status"] == "ok", result
