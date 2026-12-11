"""`istota-stack retire-bare-metal`: removing what the old Ansible role installed.

Run against a scratch root (`ISTOTA_RETIRE_ROOT`) with `systemctl`, `docker`,
`ufw`, `getent`, `userdel`, `groupdel` and `nginx` stubbed on PATH; each stub
records its calls. What a real host does with those calls is the vm tier's.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.support.host_stubs import install_flock

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "host" / "istota-stack"

ROLE_FILES = [
    "etc/systemd/system/oldbox-scheduler.service",
    "etc/systemd/system/oldbox-web.service",
    "etc/systemd/system/oldbox-webhooks.service",
    "etc/systemd/system/oldbox-whatsapp-baileys.service",
    "etc/systemd/system/oldbox-devbox-iptables.service",
    "etc/systemd/system/oldbox-devbox-proxy@.service",
    "etc/cron.d/oldbox-backup",
    "etc/logrotate.d/oldbox",
    "etc/systemd/journald.conf.d/99-oldbox.conf",
    "etc/tmpfiles.d/oldbox-exec.conf",
    "etc/sysctl.d/99-oldbox-sandbox.conf",
    "etc/modules-load.d/oldbox-devbox.conf",
    "etc/nginx/conf.d/oldbox.example.com.conf",
    "usr/local/bin/oldbox",
    "usr/local/bin/oldbox-run",
    "usr/local/bin/oldbox-update.sh",
    "usr/local/sbin/istota-devbox-iptables",
    "etc/oldbox/secrets.env",
    "var/lib/oldbox/last-deployed-sha",
    "srv/app/oldbox/data/istota.db",
]
KEPT_FILES = [
    "etc/systemd/system/mount-nextcloud.service",
    "etc/systemd/system/istota-stack.service",
    "etc/systemd/zram-generator.conf",
    "etc/sysctl.d/99-istota-sandbox.conf",
    "etc/cron.d/e2scrub_all",
    "etc/nginx/conf.d/other.example.com.conf",
    "srv/app/istota/host.env",
    "usr/local/bin/istota",
]

SYSTEMCTL = r"""#!/bin/bash
echo "systemctl $*" >> "$STUB_CALLS"
unit="${@: -1}"
case "$1 $2" in
  "is-active --quiet")
    [ "$unit" = istota-stack.service ] && exit "${STUB_STACK_INACTIVE:-0}"
    case " ${STUB_ACTIVE:-} " in *" $unit "*) exit 0 ;; esac; exit 3 ;;
  "is-enabled --quiet")
    case " ${STUB_ENABLED:-} " in *" $unit "*) exit 0 ;; esac; exit 1 ;;
esac
exit 0
"""
# Each listing is `name<TAB>compose project`, as the script's --format asks for;
# a listing asked for by name alone gets the first column.
DOCKER = r"""#!/bin/bash
echo "docker $*" >> "$STUB_CALLS"
case "$1 $2" in
  "ps -a") list=containers ;;
  "volume ls") list=volumes ;;
  "network ls") list=networks ;;
  "image ls") list=images ;;
  *) exit 0 ;;
esac
case "$*" in
  *Label*) cat "$STUB_DOCKER/$list" ;;
  *) cut -f1 "$STUB_DOCKER/$list" ;;
esac
exit 0
"""
# The role made two compose projects: NS for the browser and NS-devbox for the
# devboxes. oldbox-demo is a second install still running on the old role.
DOCKER_LISTS = {
    "containers": ["oldbox-browser\toldbox", "devbox-bob\toldbox-devbox", "istota-daemon-1\tistota",
                   "devbox-alice\tistota", "oldboxish\t", "oldbox-demo-browser\toldbox-demo"],
    "volumes": ["oldbox-devbox-home-bob\toldbox-devbox", "istota_istota_data\tistota",
                "oldbox-demo_data\toldbox-demo", "oldbox-demo-devbox_devbox_home_carol\toldbox-demo-devbox"],
    "networks": ["bridge\t", "oldbox_default\toldbox", "oldbox-devbox-net\toldbox-devbox",
                 "istota_default\tistota", "oldbox-demo_default\toldbox-demo"],
    "images": ["oldbox-browser:latest", "oldbox-demo-browser:latest", "istota:t1", "nginx:1"],
}

UFW = r"""#!/bin/bash
echo "ufw $*" >> "$STUB_CALLS"
if [ "$*" = "status numbered" ]; then
  echo "[ 1] 22/tcp                     ALLOW IN    Anywhere"
  [ -n "${STUB_NO_UFW_RULE:-}" ] && exit 0
  echo "[ 2] Anywhere                   ALLOW IN    172.18.0.0/16              # Docker containers (oldbox)"
  echo "[ 3] 443/tcp                    ALLOW IN    192.168.100.10"
fi
exit 0
"""
GETENT = r"""#!/bin/bash
[ "$1 $2" = "passwd oldbox" ] && echo "oldbox:x:999:989::${STUB_HOME:-/srv/app/oldbox}:/bin/bash" && exit 0
exit 2
"""
RECORD = '#!/bin/bash\necho "$(basename "$0") $*" >> "$STUB_CALLS"\nexit 0\n'


@pytest.fixture
def host(tmp_path):
    root = tmp_path / "root"
    for rel in ROLE_FILES + KEPT_FILES:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    (root / "srv/app/istota/host.env").write_text("DOMAIN=oldbox.example.com\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("systemctl", SYSTEMCTL), ("docker", DOCKER), ("ufw", UFW), ("getent", GETENT),
                       ("userdel", RECORD), ("groupdel", RECORD), ("nginx", RECORD)):
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    install_flock(bindir)
    docker = tmp_path / "docker"
    docker.mkdir()
    for name, lines in DOCKER_LISTS.items():
        (docker / name).write_text("".join(f"{line}\n" for line in lines))
    calls = tmp_path / "calls"
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "ISTOTA_RETIRE_ROOT": str(root),
        "ISTOTA_STACK_DIR": str(root / "srv/app/istota"),
        "ISTOTA_MOUNT_DIR": str(root / "srv/mount/nextcloud/content"),
        "STUB_CALLS": str(calls),
        "STUB_DOCKER": str(docker),
        "LANG": "C.UTF-8",
    }

    class Host:
        pass

    h = Host()
    h.root, h.env, h.calls, h.docker = root, env, calls, docker

    def run(*args, **extra):
        return subprocess.run(["bash", str(SCRIPT), "retire-bare-metal", *args],
                              capture_output=True, text=True, env={**env, **extra}, timeout=60)

    def recorded():
        return calls.read_text().splitlines() if calls.exists() else []

    h.run, h.recorded = run, recorded
    return h


def _all_present(h, files):
    return [rel for rel in files if not (h.root / rel).exists()]


class TestRefusals:
    @pytest.mark.parametrize("ns", ["", "istota", "../etc", "Zorg"])
    def test_a_namespace_that_is_not_a_plain_old_install_name(self, host, ns):
        result = host.run("--namespace", ns)
        assert result.returncode in (1, 64), result.stderr
        assert _all_present(host, ROLE_FILES + KEPT_FILES) == []

    def test_while_the_stack_is_not_running(self, host):
        result = host.run("--namespace", "oldbox", STUB_STACK_INACTIVE="3")
        assert result.returncode == 1
        assert "istota-stack" in result.stderr
        assert _all_present(host, ROLE_FILES) == []

    @pytest.mark.parametrize("state", ["STUB_ENABLED", "STUB_ACTIVE"])
    def test_while_an_old_unit_is_enabled_or_running(self, host, state):
        result = host.run("--namespace", "oldbox", **{state: "oldbox-scheduler.service"})
        assert result.returncode == 1
        assert "oldbox-scheduler" in result.stderr
        assert _all_present(host, ROLE_FILES) == []
        assert not any(c.startswith(("docker", "ufw", "userdel")) and " rm" in c or c.startswith("userdel")
                       for c in host.recorded())

    def test_docker_objects_named_like_it_with_no_compose_project(self, host):
        # Nothing carries the label, and a name prefix is not trusted to say
        # whose these are (ISSUE-1179).
        (host.docker / "containers").write_text("oldbox-browser\t\nistota-daemon-1\tistota\n")
        (host.docker / "volumes").write_text("oldbox_data\t\n")
        (host.docker / "networks").write_text("bridge\t\n")
        result = host.run("--namespace", "oldbox")
        assert result.returncode == 1
        assert "oldbox-browser" in result.stderr and "oldbox_data" in result.stderr
        assert _all_present(host, ROLE_FILES) == []
        assert [c for c in host.recorded() if c.startswith("userdel") or c.startswith("docker") and " rm " in f"{c} "] == []

    def test_while_another_install_owns_the_devbox_project_name(self, host):
        # oldbox's devbox project is oldbox-devbox, which is also the browser
        # project of an install named oldbox-devbox.
        unit = host.root / "etc/systemd/system/oldbox-devbox-scheduler.service"
        unit.write_text("x\n")
        result = host.run("--namespace", "oldbox")
        assert result.returncode == 1
        assert "oldbox-devbox-scheduler.service" in result.stderr
        assert _all_present(host, ROLE_FILES) == []

    def test_an_install_named_like_its_devboxes_while_that_install_is_there(self, host):
        # Retiring oldbox-devbox would take oldbox's devboxes: same project.
        result = host.run("--namespace", "oldbox-devbox")
        assert result.returncode == 1
        assert "oldbox-scheduler.service" in result.stderr
        assert _all_present(host, ROLE_FILES) == []
        assert not any(c.startswith("docker") and " rm " in f"{c} " for c in host.recorded())

    def test_a_home_outside_srv_app_namespace_is_left(self, host):
        result = host.run("--namespace", "oldbox", STUB_HOME="/srv/app/istota")
        assert result.returncode == 0, result.stderr
        assert (host.root / "srv/app/istota/host.env").exists()
        assert not any(c.startswith("userdel") for c in host.recorded())


class TestADryRun:
    def test_it_lists_everything_and_changes_nothing(self, host):
        result = host.run("--namespace", "oldbox", "--dry-run")
        assert result.returncode == 0, result.stderr
        assert _all_present(host, ROLE_FILES + KEPT_FILES) == []
        assert "oldbox-scheduler.service" in result.stdout
        assert "/srv/app/oldbox" in result.stdout
        changing = [c for c in host.recorded()
                    if c.startswith(("userdel", "groupdel")) or " rm " in f"{c} " or "delete" in c]
        assert changing == []


class TestRetiring:
    def test_it_removes_what_the_role_installed_and_nothing_else(self, host):
        result = host.run("--namespace", "oldbox")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [rel for rel in ROLE_FILES if (host.root / rel).exists()] == []
        assert not (host.root / "srv/app/oldbox").exists()
        assert not (host.root / "etc/oldbox").exists()
        assert _all_present(host, KEPT_FILES) == []

    def test_the_old_containers_volumes_networks_and_images_go(self, host):
        assert host.run("--namespace", "oldbox").returncode == 0
        calls = host.recorded()
        assert "docker rm -f oldbox-browser" in calls
        assert "docker rm -f devbox-bob" in calls
        assert "docker volume rm oldbox-devbox-home-bob" in calls
        assert "docker network rm oldbox_default" in calls
        assert "docker network rm oldbox-devbox-net" in calls
        assert "docker image rm oldbox-browser:latest" in calls
        touched = " ".join(c for c in calls if c.startswith("docker") and " rm " in f"{c} ")
        for kept in ("istota", "devbox-alice", "oldboxish", "bridge", "nginx:1"):
            assert kept not in touched

    def test_another_install_whose_name_starts_with_it_is_left(self, host):
        # ISSUE-1179: a name prefix took oldbox-demo's containers, volumes,
        # networks and images with oldbox's.
        result = host.run("--namespace", "oldbox", STUB_ACTIVE="oldbox-demo-scheduler.service")
        assert result.returncode == 0, result.stdout + result.stderr
        touched = [c for c in host.recorded() if c.startswith("docker") and " rm " in f"{c} "]
        assert [c for c in touched if "oldbox-demo" in c] == []
        assert "oldbox-demo" not in result.stdout

    def test_an_install_with_no_docker_objects_is_still_retired(self, host):
        # The role's browser and devbox were off by default.
        for name in ("containers", "volumes", "networks"):
            lines = (host.docker / name).read_text().splitlines()
            (host.docker / name).write_text("".join(
                f"{line}\n" for line in lines if line.split("\t")[1] not in ("oldbox", "oldbox-devbox")))
        (host.docker / "images").write_text("istota:t1\n")
        # The role's ufw rule came with the browser or the devbox, too.
        result = host.run("--namespace", "oldbox", STUB_NO_UFW_RULE="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [rel for rel in ROLE_FILES if (host.root / rel).exists()] == []
        calls = host.recorded()
        assert [c for c in calls if c.startswith("docker") and " rm " in f"{c} "] == []
        assert "no Docker container" in result.stdout
        assert "userdel oldbox" in calls and "systemctl daemon-reload" in calls

    def test_the_shared_devbox_firewall_script_stays_for_another_install(self, host):
        other = host.root / "etc/systemd/system/oldbox-demo-devbox-iptables.service"
        other.write_text("x\n")
        result = host.run("--namespace", "oldbox")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (host.root / "usr/local/sbin/istota-devbox-iptables").exists()
        assert not (host.root / "etc/systemd/system/oldbox-devbox-iptables.service").exists()
        assert "oldbox-demo-devbox-iptables.service" in result.stdout

    def test_the_roles_docker_ufw_rule_goes_and_no_other(self, host):
        assert host.run("--namespace", "oldbox").returncode == 0
        deletes = [c for c in host.recorded() if c.startswith("ufw") and "delete" in c]
        assert deletes == ["ufw --force delete 2"]

    def test_the_service_user_goes_and_nginx_reloads(self, host):
        assert host.run("--namespace", "oldbox").returncode == 0
        calls = host.recorded()
        assert "userdel oldbox" in calls
        assert "nginx -t" in calls
        assert "systemctl daemon-reload" in calls
