"""`host/mac/istota-stack` and `host/mac/istota`: the local VM's commands on the Mac.

The Mac CLI creates and controls a Lima VM and forwards every other verb to
the VM's own `istota-stack`, so what is held here is what it hands to
`limactl`, `security`, `lsof` and `open`, each replaced by a recording stub on
PATH. PATH is otherwise only the system directories, so a test can never reach
a real `limactl` or the real login Keychain.

What a stub answers comes from a JSON state file the test writes: the
instance and its status, what the VM's probe reports (deployed tag, whether a
config exists, the first admin), the master key `istota-stack exec cat`
returns, and the fake Keychain's items. Every stub appends its argv to one
calls file; `security -i` reads its command from stdin, which is not recorded,
and that is the route the master key takes.

Row L4 (the shims run as uid 10001 with no capabilities) is witnessed in the
vm tier (`tests/vm/test_host_folder.py::TestTheMacCliExecsAsTheDaemon`); the
default suite holds the argv the shim and the forward produce.
"""

from __future__ import annotations

import io
import json
import os
import signal
import shutil
import subprocess
import time
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from tests.support import rotation as rotation_records
from tests.support.host_stubs import write_stub

REPO = Path(__file__).resolve().parent.parent
# A negative control hands a broken copy in here (scripts/test-stack-negative-control.sh).
MAC_CLI = Path(os.environ.get("ISTOTA_MAC_STACK_SCRIPT") or REPO / "host" / "mac" / "istota-stack")
MAC_SHIM = REPO / "host" / "mac" / "istota"
TEMPLATE = REPO / "host" / "lima" / "istota.yaml"
# The Mac's own bash is 3.2; run the scripts under it wherever there is one.
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"

KEY = "7f" * 32
PROJECT_KEY = (REPO / "host" / "release-signing-key.pub").read_text().rstrip("\n")
SIGNING_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIStageSixTestKeyOnly releases"

# What most calls get, without starting Python for it. Anything the test's state
# file has a say in, or an argument that would need escaping, goes to STUB.
FRONT_STUB = r'''#!/bin/bash
name="${0##*/}"
state="$(<"$STUB_STATE")"
says() { case "$state" in *"\"$1\""*) return 0 ;; esac; return 1; }
line=""
for arg in "$@"; do
  case "$arg" in *[!A-Za-z0-9_./:=,@+%{}\ -]*) exec "${0%/*}/stub" "$name" "$@" ;; esac
  line="${line:+$line, }\"$arg\""
done
answer() { printf '%s\n' "{\"cmd\": \"$name\", \"argv\": [$line]}" >> "$STUB_CALLS"; }
case "$name" in
  uname)
    if ! says arch && ! says system; then
      answer; case " $* " in *" -m "*) echo arm64 ;; *) echo Darwin ;; esac; exit 0
    fi ;;
  sysctl)
    if ! says sysctl_rc && ! says ncpu && ! says memory_gib; then
      case "${!#}" in
        hw.ncpu) answer; echo 10; exit 0 ;;
        hw.memsize) answer; echo 34359738368; exit 0 ;;
      esac
    fi ;;
  df)
    if ! says df_rc && ! says free_gib; then
      answer
      echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
      echo "/dev/disk3s5 970000000 1000 419430400 10% /System/Volumes/Data"
      exit 0
    fi ;;
  netstat)
    if ! says root_holders; then
      answer
      echo "Active Internet connections (including servers)"
      echo "Proto Recv-Q Send-Q  Local Address  Foreign Address  (state)  rxbytes txbytes rhiwat shiwat process:pid"
      exit 0
    fi ;;
  security)
    if [ "${1:-}" = find-generic-password ] && ! says keychain; then
      answer
      echo "security: The specified item could not be found in the keychain." >&2
      exit 44
    fi ;;
  limactl)
    if [ "$*" = --version ] && ! says version; then answer; echo "limactl version 2.3.1"; exit 0; fi
    if [ "$1 ${2:-}" = "list --format" ]; then
      if ! says instance; then answer; exit 0; fi
      known='"instance": \{"name": "([^"]*)", "status": "([^"]*)"'
      if [[ $state =~ $known ]]; then
        answer; [ "${BASH_REMATCH[1]}" != "${!#}" ] || echo "${BASH_REMATCH[2]}"; exit 0
      fi
    fi ;;
  lsof)
    if ! says lock_holder && ! says port_holder && ! says port_holders; then answer; exit 1; fi ;;
esac
exec "${0%/*}/stub" "$name" "$@"
'''

STUB = r'''#!{python} -IS
import json, os, sys, time

name = sys.argv[1]
argv = sys.argv[2:]
state_path = os.environ["STUB_STATE"]
with open(state_path) as fh:
    state = json.load(fh)
with open(os.environ["STUB_CALLS"], "a") as fh:
    fh.write(json.dumps({"cmd": name, "argv": argv}) + "\n")


def save():
    # Through a rename: a running `setup --web` stub reads the state while others write it.
    tmp = f"{state_path}.{os.getpid()}"
    with open(tmp, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, state_path)


def reload():
    with open(state_path) as fh:
        return json.load(fh)


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


if name == "uname":
    out((state.get("arch", "arm64") if "-m" in argv else state.get("system", "Darwin")) + "\n")
    sys.exit(0)

if name == "sysctl":
    if state.get("sysctl_rc"):
        sys.exit(state["sysctl_rc"])
    facts = {"hw.ncpu": state.get("ncpu", 10), "hw.memsize": state.get("memory_gib", 32) * 1024 ** 3}
    out(f"{facts[argv[-1]]}\n")
    sys.exit(0)

if name == "df":
    if state.get("df_rc"):
        sys.exit(state["df_rc"])
    free_kb = state.get("free_gib", 400) * 1024 ** 2
    out("Filesystem 1024-blocks Used Available Capacity Mounted on\n"
        f"/dev/disk3s5 970000000 1000 {free_kb} 10% /System/Volumes/Data\n")
    sys.exit(0)

if name == "du":
    out(f"{state.get('instance_kb', 0)}\t{argv[-1]}\n")
    sys.exit(0)

if name == "lsof":
    if any(a.endswith("istota-scheduler-daemon.lock") for a in argv):
        if state.get("lock_holder"):
            out(f"{state['lock_holder']}\n")
            sys.exit(0)
        sys.exit(1)
    port = next((a.split(":", 1)[1] for a in argv if a.startswith("-iTCP:")), "")
    holder = state.get("port_holders", {}).get(port) or state.get("port_holder")
    if holder:
        out(f"COMMAND   PID USER   FD   TYPE\n{holder} 4242 me 5u IPv4 TCP 127.0.0.1:{port} (LISTEN)\n")
        sys.exit(0)
    sys.exit(1)

if name == "netstat":
    # A listener the user's lsof cannot see: root's, or another user's.
    out("Active Internet connections (including servers)\n"
        "Proto Recv-Q Send-Q  Local Address  Foreign Address  (state)  rxbytes txbytes rhiwat shiwat process:pid\n")
    for port, holder in state.get("root_holders", {}).items():
        out(f"tcp4 0 0 127.0.0.1.{port} *.* LISTEN 0 0 131072 131072 {holder}:88\n"
            f"tcp4 0 0 127.0.0.1.1{port} *.* LISTEN 0 0 131072 131072 other:89\n")
    sys.exit(0)

if name == "open":
    state["opened"] = True
    save()
    sys.exit(0)

if name == "curl":
    # The setup page's state, one entry of page_states per call, the last
    # repeated; an empty entry is a page that does not answer yet.
    with open(os.environ["STUB_CALLS"]) as fh:
        asked = sum(1 for line in fh if json.loads(line)["cmd"] == "curl")
    states = state.get("page_states", [])
    phase = states[min(asked, len(states)) - 1] if states else ""
    if not phase:
        sys.exit(7)
    out(json.dumps({"phase": phase, "rerun": True}))
    sys.exit(0)

if name == "git":
    out(state.get("ls_remote", ""))
    sys.exit(state.get("ls_remote_rc", 0))

if name == "zstd":
    # The appliance disk unpacked: a sparse file of the image's virtual size.
    if state.get("zstd_rc"):
        sys.exit(state["zstd_rc"])
    with open(argv[argv.index("-o") + 1], "wb") as fh:
        fh.truncate(state.get("raw_size", 40 * 1024 ** 3))
    sys.exit(0)

if name == "security":
    keychain = state.setdefault("keychain", {})
    if argv[:1] == ["-i"]:
        words = sys.stdin.read().split()
        if words and words[0] == "add-generic-password":
            opts = {}
            i = 1
            while i < len(words):
                if words[i] in ("-s", "-a", "-w") and i + 1 < len(words):
                    opts[words[i]] = words[i + 1]
                    i += 2
                else:
                    i += 1
            item = f"{opts.get('-s')}/{opts.get('-a')}"
            if item in keychain and "-U" not in words:
                sys.exit(45)
            keychain[item] = "" if state.get("short_read") else opts.get("-w", "")
            save()
        sys.exit(0)
    if argv[:1] == ["delete-generic-password"]:
        item = f"{argv[argv.index('-s') + 1]}/{argv[argv.index('-a') + 1]}"
        if item not in keychain:
            sys.exit(44)
        del keychain[item]
        save()
        sys.exit(0)
    if argv[:1] == ["find-generic-password"]:
        item = f"{argv[argv.index('-s') + 1]}/{argv[argv.index('-a') + 1]}"
        if item not in keychain:
            print("security: The specified item could not be found in the keychain.", file=sys.stderr)
            sys.exit(44)
        if "-w" in argv:
            if item in state.get("denied", []):
                sys.exit(51)
            out(keychain[item] + "\n")
        sys.exit(0)
    sys.exit(0)

# limactl
instance = state.get("instance")
if argv[:1] == ["--version"]:
    out(f"limactl version {state.get('version', '2.3.1')}\n")
    sys.exit(0)
verb = argv[0]
if verb == "list":
    if "--yq" in argv:
        # NETWORK_QUERY's answer: hostLoopback, and whether a last rule ignores
        # every other port. An instance a test wrote by hand has both settled.
        if not instance or state.get("facts_rc"):
            sys.exit(1)
        out(json.dumps(instance.get("loopback", False)) + "," + json.dumps(instance.get("closed", True)) + "\n")
        sys.exit(0)
    if instance and instance["name"] == argv[-1]:
        out(instance["status"] + "\n")
    sys.exit(0)
if verb == "create":
    name_arg = next(a for a in argv if a.startswith("--name="))
    with open(argv[-1]) as fh:
        template = fh.read()
    state["instance"] = {"name": name_arg.split("=", 1)[1], "status": "Stopped",
                         "loopback": "hostLoopback: false" not in template,
                         "closed": "ignore: true" in template}
    save()
    sys.exit(state.get("create_rc", 0))
if verb in ("start", "stop"):
    if verb == "stop" and state.get("stop_rc"):
        sys.exit(state["stop_rc"])
    instance["status"] = "Running" if verb == "start" else "Stopped"
    # An enabled istota-stack.service brings the containers up at boot.
    state.setdefault("vm", {})["stack_up"] = verb == "start" and state.get("unit_enabled", True)
    save()
    sys.exit(0)
if verb == "delete":
    # What the VM's own host agent listened on goes with it.
    state["port_holders"] = {port: holder for port, holder in state.get("port_holders", {}).items()
                             if holder != f"hostagent-{argv[-1]}"}
    state["instance"] = None
    state["vm"] = {}
    # Deleting a VM frees what its disk took.
    state["free_gib"] = state.get("free_gib", 400) + state.pop("instance_kb", 0) // 1024 ** 2
    save()
    sys.exit(0)
if verb == "autostart":
    sys.exit(0)
if verb == "edit":
    # Lima refuses to edit a running instance.
    if instance["status"] == "Running":
        print("cannot edit a running instance", file=sys.stderr)
        sys.exit(1)
    if state.get("edit_rc"):
        sys.exit(state["edit_rc"])
    if "--set" in argv:
        expression = argv[argv.index("--set") + 1]
        if "hostLoopback" in expression or '"ignore"' in expression:
            if state.get("network_edit_rc"):
                sys.exit(state["network_edit_rc"])
            instance.setdefault("network_edits", []).append(expression)
            for value in (True, False):
                if f".networkOpts.hostLoopback = {json.dumps(value)}" in expression:
                    instance["loopback"] = value
            if '"ignore": true' in expression:
                instance["closed"] = True
        else:
            instance["edited"] = expression
    for flag in ("--cpus", "--memory", "--disk"):
        if flag in argv:
            instance[flag[2:]] = argv[argv.index(flag) + 1]
    save()
    sys.exit(0)
if verb == "copy":
    source, target = argv[-2], argv[-1]
    if ":" in source and not source.startswith("/"):
        guest = source.split(":", 1)[1]
        with open(target, "w") as fh:
            fh.write(state.get("guest_files", {}).get(guest, f"#!/bin/bash\n# copied from the VM: {guest}\n"))
    else:
        state.setdefault("copied", []).append(source)
        save()
        time.sleep(state.get("copy_sleep", 0))
        if state.get("vm_root") and os.path.isdir(source):
            import shutil
            shutil.copytree(source, os.path.join(state["vm_root"], os.path.basename(source.rstrip("/"))))
    sys.exit(0)
if verb == "shell":
    rest = argv[1:]
    if rest[:1] == ["--workdir"]:
        rest = rest[2:]
    command = rest[1:]
    if not instance or instance["status"] != "Running":
        print(f"instance {rest[0]} is not running", file=sys.stderr)
        sys.exit(1)
    if not command or command[0] != "sudo":
        if command[:1] == ["mktemp"]:
            out("/tmp/tmp.stub\n")
        sys.exit(0)
    command = command[1:]
    vm = state.setdefault("vm", {})
    if command[:2] == ["sh", "-c"]:
        if state.get("probe_rc"):
            sys.exit(state["probe_rc"])
        out(f"tag={vm.get('tag', '')}\nunsigned={vm.get('unsigned', '')}\n"
            f"key={vm.get('host_env', {}).get('RELEASE_SIGNING_KEY', '')}\n"
            f"publish={vm.get('publish', '')}\n"
            f"config={1 if vm.get('config') else 0}\nadmin={vm.get('admin', '')}\n"
            f"moves_port={0 if state.get('old_release') else 1}\n")
        sys.exit(0)
    if command[:2] == ["systemctl", "is-active"]:
        sys.exit(state.get("stack_active_rc", 0))
    if command[:3] in (["systemctl", "start", "istota-stack"], ["systemctl", "enable", "--now"]):
        vm["stack_up"] = True
        save()
        sys.exit(0)
    if command[:1] == ["git"] and "cat-file" in command:
        tag = command[-1].removeprefix("refs/tags/")
        if tag not in state.get("tag_objects", {}):
            sys.exit(128)
        out(state["tag_objects"][tag])
        sys.exit(0)
    if command[:1] == ["head"]:
        guest = command[-1]
        text = state.get("guest_files", {}).get(guest)
        if text is None and guest.endswith(("/host/mac/istota-stack", "/host/mac/istota", "/host/lima/istota.yaml")):
            text = f"#!/bin/bash\n# copied from the VM: {guest}\n"
        if text is None:
            sys.exit(1)
        out(text)
        sys.exit(0)
    if command == ["test", "-s", "/srv/app/istota/compose.devbox.yml"]:
        sys.exit(0 if state.get("devboxes") else 1)
    if command[:1] != ["istota-stack"]:
        sys.exit(0)
    stack = command[1:]
    if stack == ["exec", "cat", "/data/.secret_key"]:
        if state.get("key_rc"):
            print("service daemon is not running", file=sys.stderr)
            sys.exit(state["key_rc"])
        if state.get("swap_marker"):  # what root in the VM can do meanwhile
            marker, target = state["swap_marker"]
            if not os.path.islink(marker):
                os.remove(marker)
                os.symlink(target, marker)
        out(state.get("key", ""))
        sys.exit(0)
    if stack[:3] == ["exec", "istota", "doctor"]:
        out("doctor ran\n")
        sys.exit(state.get("doctor_rc", 0))
    if stack[:4] == ["exec", "istota", "auth", "list"]:
        out(state.get("auth_list", "") + "state=unchanged\n")
        sys.exit(0)
    if stack[:3] == ["exec", "istota", "auth"]:
        out(state.get("invite_link", "http://127.0.0.1:8080/istota/auth/set-password?token=t0k3n") + "\nstate=updated\n")
        sys.exit(0)
    if stack[:1] == ["update"]:
        sys.stdout.write("building\n" * 30)
        rc = state.get("update_rc", 0)
        if rc == 0:
            words = [w for i, w in enumerate(stack[1:], 1)
                     if not w.startswith("--") and stack[i - 1] not in ("--bundle", "--images")]
            if vm.get("tag"):
                vm["previous"], vm["previous_unsigned"] = vm["tag"], vm.get("unsigned", "")
            vm["tag"] = state.get("update_tag") or (words[-1] if words else stack[-1])
            vm["unsigned"] = "1" if "--unsigned" in stack else ""
            # The tag carried a rotation record the VM followed.
            if state.get("update_key"):
                vm.setdefault("host_env", {})["RELEASE_SIGNING_KEY"] = state["update_key"]
        save()
        sys.exit(rc)
    if stack[:1] == ["trust-signer"] and not state.get("forward_rc"):
        vm.setdefault("host_env", {})["RELEASE_SIGNING_KEY"] = stack[-1]
        save()
        sys.exit(0)
    if stack == ["rollback"] and not state.get("forward_rc") and vm.get("previous"):
        vm["tag"], vm["previous"] = vm["previous"], vm["tag"]
        vm["unsigned"], vm["previous_unsigned"] = vm.get("previous_unsigned", ""), vm.get("unsigned", "")
        save()
        sys.exit(0)
    if stack[:1] == ["setup-cancel"]:
        state["cancelled"] = True
        save()
        time.sleep(state.get("cancel_reply_sleep", 0))
        sys.exit(0)
    if stack[:2] == ["setup", "--web"]:
        code = "ABCDE-FGHJK-MNPQR-STVWX"
        out("Open this address in your browser to set up Istota:\n\n"
            f"  http://127.0.0.1:{state.get('setup_url_port', 8080)}/istota/setup#code={code}\n\n"
            f"Setup code (if you open the page some other way): {code}\n")
        deadline = time.time() + state.get("setup_web_sleep", 0)
        while time.time() < deadline:
            time.sleep(0.05)
            now = reload()
            if now.get("cancelled"):
                sys.exit(now.get("cancel_rc", 1))
            if now.get("opened") and state.get("finish_on_open"):
                break
        rc = state.get("setup_web_rc", 0)
        if rc == 0:
            state = reload()
            state.setdefault("vm", {})["config"] = True
            state["vm"]["admin"] = state.get("admin", "alice")
            save()
        sys.exit(rc)
    if stack[:1] == ["setup"]:
        rc = state.get("setup_rc", 0)
        if rc == 0:
            vm["config"] = True
            vm["admin"] = state.get("admin", "alice")
            if "--hostname" in stack:
                port = stack[stack.index("--hostname") + 1].rpartition(":")[2]
                vm["publish"] = f"127.0.0.1:{port}:80"
            if "--forwarded-port" in stack:
                port = stack[stack.index("--forwarded-port") + 1]
                vm["publish"] = f"127.0.0.1:{port}:80"
                vm.setdefault("host_env", {})["LOCAL_FORWARD_PORT"] = port
        save()
        sys.exit(rc)
    if stack[:1] == ["hold"]:
        sys.exit(state.get("hold_rc", 0))
    if stack[:1] == ["check-image"]:
        rcs = state.get("check_image_rcs", [0])
        rc = rcs.pop(0) if rcs else 0
        save()
        sys.exit(rc)
    if stack[:1] == ["host-env"]:
        time.sleep(state.get("host_env_sleep", 0))
        env = vm.setdefault("host_env", {})
        if len(stack) == 2 and "=" not in stack[1]:
            out(env.get(stack[1], "") + "\n")
        else:
            for pair in stack[1:]:
                key, _, value = pair.partition("=")
                env[key] = value
            save()
        sys.exit(0)
    if stack[:1] == ["restore"]:
        state["restore_stdin"] = sys.stdin.read()
        rc = state.get("restore_rc", 0)
        if rc == 0:
            vm["config"] = True
            state["key"] = state["restore_stdin"].strip()
            # The backup's host.env goes in place of the one create wrote.
            if "installed_host_env" in state:
                vm["host_env"] = dict(state["installed_host_env"])
            # So does its .env, with the publish nginx had on the old VM.
            if "installed_publish" in state:
                vm["publish"] = state["installed_publish"]
        save()
        sys.exit(rc)
    if stack[:1] == ["import-standalone"]:
        state["import_stdin"] = sys.stdin.read()
        rc = state.get("import_rc", 0)
        if rc == 0 and "--dry-run" not in stack:
            vm["config"] = True
            vm["admin"] = state.get("admin", "alice")
            if "installed_host_env" in state:
                vm["host_env"] = dict(state["installed_host_env"])
        save()
        sys.exit(rc)
    if stack[:1] == ["stage"]:
        if os.path.basename(stack[-1]) in state.get("stage_fail", []):
            sys.exit(1)
        out(f"/srv/app/istota/staging/AbCd1234/{os.path.basename(stack[-1])}\n")
        sys.exit(0)
    if stack == ["compose", "ps", "-q", "daemon"]:
        if vm.get("stack_up", True):
            out("c0ffee\n")
        sys.exit(0)
    if stack[:1] == ["up"] and state.get("up_rcs"):
        rc = state["up_rcs"].pop(0)
        save()
        if rc:
            print(f"forwarded {stack}", file=sys.stderr)
            sys.exit(rc)
    if stack[:1] in (["down"], ["up"]) and not state.get("forward_rc"):
        vm["stack_up"] = stack == ["up"]
        save()
    if stack[:1] == ["down"] and state.get("down_sleep"):
        time.sleep(state["down_sleep"])
    print(f"forwarded {stack}", file=sys.stderr)
    sys.exit(state.get("forward_rc", 0))
sys.exit(0)
'''


@dataclass
class Mac:
    root: Path
    home: Path
    env: dict
    state_path: Path
    calls_path: Path

    @property
    def bin_dir(self) -> Path:
        return self.home / ".local" / "bin"

    @property
    def data_dir(self) -> Path:
        return self.root / "xdg-data" / "istota"

    def state(self) -> dict:
        return json.loads(self.state_path.read_text())

    def set(self, **values) -> None:
        state = self.state()
        state.update(values)
        self.state_path.write_text(json.dumps(state))

    def run(self, *args: str, script: Path = MAC_CLI, stdin: str | None = None,
            **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [BASH, str(script), *args], capture_output=True, text=True,
            input=stdin if stdin is not None else "", env={**self.env, **extra_env}, timeout=60,
        )

    def calls(self, cmd: str | None = None) -> list[list[str]]:
        if not self.calls_path.exists():
            return []
        found = [json.loads(line) for line in self.calls_path.read_text().splitlines()]
        return [c["argv"] for c in found if cmd is None or c["cmd"] == cmd]

    def all_calls(self) -> list[dict]:
        if not self.calls_path.exists():
            return []
        return [json.loads(line) for line in self.calls_path.read_text().splitlines()]

    def vm_calls(self) -> list[list[str]]:
        """What each `limactl shell ... sudo` ran in the VM."""
        found = []
        for argv in self.calls("limactl"):
            if argv[:1] != ["shell"]:
                continue
            rest = argv[1:]
            if rest[:1] == ["--workdir"]:
                rest = rest[2:]
            if rest[1:2] == ["sudo"]:
                found.append(rest[2:])
        return found

    def stack_calls(self) -> list[list[str]]:
        return [c[1:] for c in self.vm_calls() if c[:1] == ["istota-stack"]]


@pytest.fixture
def mac(tmp_path) -> Mac:
    home = tmp_path / "home"
    home.mkdir()
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    stub = stubs / "stub"
    write_stub(stub, STUB.replace("{python}", sys._base_executable))
    for name in ("limactl", "security", "lsof", "netstat", "open", "uname", "git", "curl", "sysctl", "df", "du", "zstd"):
        write_stub(stubs / name, FRONT_STUB)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"key": KEY}))
    calls = tmp_path / "calls"
    env = {
        # The system directories only: nothing here may find a real limactl.
        "PATH": f"{stubs}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        # No XDG_CONFIG_HOME, as on a Mac: ~/.config is shared with the
        # standalone install's ~/.config/istota, and a fixture that moved it
        # away hid a state file written over that install's istota.env.
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "TMPDIR": str(tmp_path),
        "LANG": "C",
        "STUB_STATE": str(state),
        "STUB_CALLS": str(calls),
    }
    return Mac(tmp_path, home, env, state, calls)


def _create(mac: Mac, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
    return mac.run("create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, *args, **extra_env)


_CREATED: dict[tuple[str, ...], Path] = {}


def _created(mac: Mac, *args: str) -> None:
    """What `_create` with these arguments leaves behind, for a test that starts
    from a VM. The script runs once per worker and each test gets a copy, with
    its own paths in it. Only for an untouched `mac`: a test of `create` itself,
    or of one with other facts, calls `_create`."""
    assert mac.state() == {"key": KEY} and not mac.calls_path.exists() and not any(mac.home.iterdir()), \
        "the facts were changed first: use _create"
    template = _CREATED.get(args)
    if template is None:
        result = _create(mac, *args)
        assert result.returncode == 0, result.stdout + result.stderr
        template = Path(tempfile.mkdtemp(prefix="created-", dir=mac.root.parent))
        _copy_mac(mac.root, template)
        (template / "was").write_text(str(mac.root))
        _CREATED[args] = template
        return
    _copy_mac(template, mac.root)
    old, new = (template / "was").read_text(), str(mac.root)
    made = [mac.state_path, mac.calls_path, *mac.home.rglob("*"), *(mac.root / "xdg-data").rglob("*")]
    for path in made:
        if path.is_symlink():
            target = os.readlink(path)
            if old in target:
                path.unlink()
                path.symlink_to(target.replace(old, new))
        elif path.is_file():
            data = path.read_bytes()
            if old.encode() in data:
                times = path.stat()
                path.write_bytes(data.replace(old.encode(), new.encode()))
                os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))


def _copy_mac(source: Path, target: Path) -> None:
    """The home, the script's own state and the stub's, and not the stubs: a copy
    of one is an executable macOS scans again."""
    for name in ("home", "xdg-data"):
        if (source / name).exists():
            shutil.copytree(source / name, target / name, symlinks=True, dirs_exist_ok=True)
    for name in ("state.json", "calls"):
        shutil.copy2(source / name, target / name)


def _resolved(path: Path) -> str:
    return str(path.resolve())


class TestForwarding:
    def test_a_server_verb_reaches_the_vm_verbatim(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"})
        result = mac.run("exec", "sh", "-c", "grep -E '^Uid:' /proc/self/status")
        assert result.returncode == 0, result.stderr
        assert mac.calls("limactl")[-1] == [
            "shell", "--workdir", "/", "istota", "sudo", "istota-stack",
            "exec", "sh", "-c", "grep -E '^Uid:' /proc/self/status",
        ]

    def test_a_bare_update_reaches_the_vms_newest_release_update(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"})
        result = mac.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in mac.stack_calls() if c[:1] == ["update"]] == [["update"]]

    def test_the_vms_exit_status_comes_back_unchanged(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"}, forward_rc=3)
        result = mac.run("rollback")
        assert result.returncode == 3, result.stderr
        assert mac.stack_calls()[-1] == ["rollback"]

    def test_the_instance_name_is_overridable(self, mac):
        mac.set(instance={"name": "istota-vm-1", "status": "Running"})
        result = mac.run("compose", "ps", ISTOTA_LIMA_INSTANCE="istota-vm-1")
        assert result.returncode == 0, result.stderr
        assert mac.calls("limactl")[-1][:4] == ["shell", "--workdir", "/", "istota-vm-1"]

    def test_the_shim_is_the_vms_istota_wrapper(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"}, forward_rc=4)
        result = subprocess.run(
            ["sh", str(MAC_SHIM), "user", "list"], capture_output=True, text=True,
            env=mac.env, input="", timeout=60,
        )
        assert result.returncode == 4, result.stderr
        assert mac.stack_calls()[-1] == ["exec", "istota", "user", "list"]


class TestPublicAddress:
    """The VM's verb, forwarded: its token arrives on stdin and is on no argv."""

    ARGS = ("public-address", "set", "istota.example.com", "--tunnel")

    @pytest.fixture
    def reading(self, mac, tmp_path) -> Path:
        """`limactl` as the VM's verb: it says what stdin is and keeps what came on it."""
        kept = tmp_path / "arrived"
        stub = Path(mac.env["PATH"].split(":")[0]) / "limactl"
        write_stub(stub,
            "#!/bin/bash\n"
            'case " $* " in *" public-address "*)\n'
            f'  if [ -t 0 ]; then echo terminal; read -r line; else line="$(cat)"; fi\n'
            f'  printf "%s" "$line" > "{kept}" ;;\n'
            "esac\n"
            f'exec "{stub.parent}/stub" limactl "$@" </dev/null\n'
        )
        mac.set(instance={"name": "istota", "status": "Running"})
        return kept

    def test_a_piped_token_arrives_and_is_on_no_argv(self, mac, reading):
        result = subprocess.run([BASH, str(MAC_CLI), *self.ARGS], capture_output=True, text=True,
                                env=mac.env, input="filler-token\n", timeout=60)
        assert result.returncode == 0, result.stderr
        assert reading.read_text() == "filler-token"
        assert mac.stack_calls()[-1] == list(self.ARGS)
        assert "filler-token" not in str(mac.calls("limactl"))

    def test_a_terminal_stays_one(self, mac, reading):
        """limactl gives the VM a terminal when it has one, which the prompt's hidden typing needs."""
        rc, shown = _run_in_terminal(mac, *self.ARGS, typed="filler-token\n")
        assert rc == 0 and "terminal" in shown
        assert reading.read_text() == "filler-token"

    def test_the_usage_names_it(self, mac):
        usage = mac.run("help").stdout
        assert "public-address" in usage and "--token-file is a file in the VM" in usage


class TestFileArguments:
    """`apply <plan>` and `import-bare-metal <dir>` name paths on the Mac; the
    VM is handed a copy under its staging directory, removed afterwards."""

    def test_a_plan_is_copied_in_and_the_vm_path_passed(self, mac, tmp_path):
        mac.set(instance={"name": "istota", "status": "Running"}, forward_rc=2)
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = mac.run("apply", str(plan), "--dry-run")
        assert result.returncode == 2, result.stderr
        copies = [c for c in mac.calls("limactl") if c[:1] == ["copy"]]
        assert copies == [["copy", str(plan), "istota:/tmp/tmp.stub/"]]
        staged = "/srv/app/istota/staging/AbCd1234/plan.toml"
        assert mac.stack_calls() == [
            ["stage", "/tmp/tmp.stub/plan.toml"],
            ["apply", staged, "--dry-run"],
            ["unstage", staged],
        ]

    def test_an_export_is_copied_recursively_for_the_daemon(self, mac, tmp_path):
        mac.set(instance={"name": "istota", "status": "Running"})
        export = tmp_path / "export"
        export.mkdir()
        (export / "manifest.json").write_text("{}")
        result = mac.run("import-bare-metal", str(export), "--ingress", "local")
        assert result.returncode == 0, result.stderr
        assert ["copy", "-r", str(export), "istota:/tmp/tmp.stub/"] in mac.calls("limactl")
        staged = "/srv/app/istota/staging/AbCd1234/export"
        assert mac.stack_calls() == [
            ["stage", "--daemon", "/tmp/tmp.stub/export"],
            ["import-bare-metal", staged, "--ingress", "local"],
            ["unstage", staged],
        ]

    @pytest.fixture
    def sidecar(self, tmp_path) -> Path:
        path = tmp_path / "creds.json"
        path.write_text('{"users": {"alice": {"karakeep": {"api_key": "mac-sidecar-value"}}}}')
        path.chmod(0o600)
        return path

    @pytest.mark.parametrize("spelling", ["separate", "equals"])
    @pytest.mark.parametrize("forward_rc", [2, 1])
    def test_a_sidecar_is_staged_beside_the_plan_and_both_removed(self, mac, tmp_path, sidecar, spelling, forward_rc):
        """The declarative settings spec, Stage 17: the sidecar crosses as a
        file, the VM is handed its staged path, and both are unstaged on any
        outcome. No limactl argv carries a value."""
        mac.set(instance={"name": "istota", "status": "Running"}, forward_rc=forward_rc)
        plan = tmp_path / "plan.json"
        plan.write_text('{"users": {"alice": {"secrets": [{"service": "karakeep", "keys": ["api_key"]}]}}}')
        option = ["--secrets-file", str(sidecar)] if spelling == "separate" else [f"--secrets-file={sidecar}"]
        result = mac.run("apply", str(plan), *option, "--dry-run")
        assert result.returncode == forward_rc, result.stderr
        copies = [c for c in mac.calls("limactl") if c[:1] == ["copy"]]
        assert copies == [["copy", str(plan), "istota:/tmp/tmp.stub/"], ["copy", str(sidecar), "istota:/tmp/tmp.stub/"]]
        staged_plan = "/srv/app/istota/staging/AbCd1234/plan.json"
        staged_sidecar = "/srv/app/istota/staging/AbCd1234/creds.json"
        assert mac.stack_calls() == [
            ["stage", "/tmp/tmp.stub/plan.json"],
            ["stage", "/tmp/tmp.stub/creds.json"],
            ["apply", staged_plan, "--secrets-file", staged_sidecar, "--dry-run"],
            ["unstage", staged_plan],
            ["unstage", staged_sidecar],
        ]
        assert "mac-sidecar-value" not in mac.calls_path.read_text()

    @pytest.mark.parametrize("problem", ["group-readable", "link"])
    def test_a_sidecar_that_is_not_private_reaches_nothing(self, mac, tmp_path, sidecar, problem):
        mac.set(instance={"name": "istota", "status": "Running"})
        plan = tmp_path / "plan.json"
        plan.write_text("{}")
        if problem == "group-readable":
            sidecar.chmod(0o644)
        else:
            link = tmp_path / "link.json"
            link.symlink_to(sidecar)
            sidecar = link
        result = mac.run("apply", str(plan), "--secrets-file", str(sidecar))
        assert result.returncode == 1
        assert "private regular file" in result.stderr
        assert mac.calls("limactl") == []

    def test_a_role_vars_input_must_be_private(self, mac, tmp_path):
        mac.set(instance={"name": "istota", "status": "Running"})
        plan = tmp_path / "role.json"
        plan.write_text("{}")
        plan.chmod(0o644)
        result = mac.run("apply", str(plan), "--input-format", "role-vars")
        assert result.returncode == 1
        assert mac.calls("limactl") == []

    def test_a_sidecar_that_fails_to_stage_still_unstages_the_plan(self, mac, tmp_path, sidecar):
        mac.set(instance={"name": "istota", "status": "Running"}, stage_fail=["creds.json"])
        plan = tmp_path / "plan.json"
        plan.write_text("{}")
        result = mac.run("apply", str(plan), "--secrets-file", str(sidecar))
        assert result.returncode == 1
        calls = mac.stack_calls()
        assert ["unstage", "/srv/app/istota/staging/AbCd1234/plan.json"] in calls
        assert not any(c[:1] == ["apply"] for c in calls)
        # The VM user's copy of the sidecar is removed too.
        removed = [c for c in mac.calls("limactl") if c[:1] == ["shell"] and "rm" in c]
        assert len(removed) == 2, removed

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_an_interrupt_mid_stage_removes_the_vm_users_copy(self, mac, tmp_path, sig):
        """The copy in the VM user's directory may hold credentials, and the
        EXIT trap is all that runs after an interrupt."""
        mac.set(instance={"name": "istota", "status": "Running"}, copy_sleep=30)
        plan = tmp_path / "role.json"
        plan.write_text("{}")
        plan.chmod(0o600)
        process = subprocess.Popen(
            [BASH, str(MAC_CLI), "apply", str(plan), "--input-format", "role-vars"], env=mac.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 20
            while not any(c[:1] == ["copy"] for c in mac.calls("limactl")):
                assert time.monotonic() < deadline and process.poll() is None, "the copy never started"
                time.sleep(0.05)
            os.killpg(process.pid, sig)
            process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
        assert process.returncode != 0
        copy = next(i for i, c in enumerate(mac.calls("limactl")) if c[:1] == ["copy"])
        after = mac.calls("limactl")[copy + 1:]
        assert any(c[:1] == ["shell"] and c[-3:] == ["rm", "-rf", "/tmp/tmp.stub"] for c in after), after
        assert not any(c[:1] == ["apply"] for c in mac.stack_calls())

    def test_a_missing_path_reaches_nothing(self, mac, tmp_path):
        mac.set(instance={"name": "istota", "status": "Running"})
        result = mac.run("apply", str(tmp_path / "nope.toml"))
        assert result.returncode == 64, result.stderr
        assert mac.calls("limactl") == []


REFUSED = {
    "icloud": "Library/Mobile Documents/com~apple~CloudDocs/Istota",
    "cloud storage": "Library/CloudStorage/Dropbox/Istota",
    "documents": "Documents/Istota",
    "desktop": "Desktop/Istota",
    "downloads": "Downloads/Istota",
    "the standalone root": ".istota",
    "inside the standalone root": ".istota/workspace",
    "the home directory": ".",
    "inside ~/.ssh": ".ssh/istota",
}


class TestTheFolder:
    @pytest.mark.parametrize("relative", REFUSED.values(), ids=REFUSED.keys())
    def test_a_refused_location_is_refused_before_limactl(self, mac, relative):
        target = mac.home / relative
        result = _create(mac, "--workspace", str(target))
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.calls("limactl") == []
        assert not (target / ".istota-workspace").exists()

    @pytest.mark.parametrize("path", ["/", "PARENT"], ids=["root", "parent of ~/.lima"])
    def test_a_parent_of_the_home_is_refused(self, mac, path):
        target = str(mac.home.parent) if path == "PARENT" else path
        result = _create(mac, "--workspace", target)
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.calls("limactl") == []

    def test_a_link_into_a_refused_place_is_refused(self, mac):
        real = mac.home / "Documents" / "real"
        real.mkdir(parents=True)
        link = mac.home / "Istota"
        link.symlink_to(real)
        result = _create(mac, "--workspace", str(link))
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.calls("limactl") == []

    def test_a_folder_with_files_and_no_marker_needs_adopt(self, mac):
        folder = mac.home / "Istota"
        folder.mkdir()
        (folder / "notes.txt").write_text("mine")
        result = _create(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "--adopt" in result.stderr
        assert not (folder / ".istota-workspace").exists()
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))

        result = _create(mac, "--adopt")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (folder / ".istota-workspace").is_file()
        assert (folder / "notes.txt").read_text() == "mine"

    def test_a_new_folder_is_made_with_its_marker(self, mac):
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (mac.home / "Istota" / ".istota-workspace").is_file()


def _limactl_create(mac: Mac) -> list[str]:
    return next(c for c in mac.calls("limactl") if c[:1] == ["create"])


class TestCreate:
    def test_a_release_create_runs_the_server_sequence(self, mac):
        result = _create(mac, "--port", "8181", "--cpus", "6", "--memory", "8", "--terminal-setup")
        assert result.returncode == 0, result.stdout + result.stderr

        folder = _resolved(mac.home / "Istota")
        create = _limactl_create(mac)
        assert "--name=istota" in create
        assert create[create.index("--cpus") + 1] == "6"
        assert create[create.index("--memory") + 1] == "8"
        assert f"--param=WORKSPACE={folder}" in create
        assert "--param=ISTOTA_TAG=v1.2.0" in create
        assert f"--param=RELEASE_SIGNING_KEY={SIGNING_KEY}" in create
        assert not any(a.startswith("--param=ISTOTA_REPO=") for a in create)
        expression = create[create.index("--set") + 1]
        assert ".portForwards[0].guestPort = 8181" in expression
        assert ".portForwards[0].hostPort = 8181" in expression
        assert 'del(.mounts[] | select(.mountPoint == "/mnt/istota-repo"))' in expression
        # A release is cloned, not mounted: no release directory crosses either.
        assert 'del(.mounts[] | select(.mountPoint == "/mnt/istota-release"))' in expression
        assert ".images" not in expression
        assert not any(a.startswith(("--param=IMAGE=", "--param=RELEASE_DIR=")) for a in create)
        assert create[-1] == str(TEMPLATE)
        assert ["start", "--tty=false", "istota"] in mac.calls("limactl")

        assert mac.stack_calls()[:7] == [
            ["host-env", "RELEASE_SIGNING_KEY"],
            ["host-env", "STORAGE=host-folder", "INGRESS=local",
             "HOST_LOOPBACK_BLOCK=1", "HOST_GATEWAY_ADDR=192.168.5.2", "LOCAL_FORWARD_PORT=8181",
             f"RELEASE_SIGNING_KEY={SIGNING_KEY}"],
            ["update", "v1.2.0"],
            ["setup", "--storage", "host-folder", "--ingress", "local", "--hostname", "localhost:8181"],
            ["check-image"],
            ["exec", "cat", "/data/.secret_key"],
            ["exec", "istota", "auth", "list"],
        ]
        vm = mac.vm_calls()
        provision = vm.index(["/srv/app/istota/src/host/provision.sh"])
        enable = vm.index(["systemctl", "enable", "--now", "istota-stack"])
        assert vm.index(["istota-stack", "check-image"]) < provision < enable
        assert enable < vm.index(["istota-stack", "exec", "cat", "/data/.secret_key"])

    def test_the_browser_setup_is_the_default(self, mac):
        """#732: one run, the browser opened on the setup page. The VM's
        `setup --web` builds, provisions and starts the stack itself, so create
        only checks the stack is up, then escrows the key and refreshes."""
        result = _create(mac, "--port", "8181")
        assert result.returncode == 0, result.stdout + result.stderr
        stack = mac.stack_calls()
        assert ["setup", "--web", "--local"] in stack
        assert not any(c[:1] == ["setup"] and "--web" not in c for c in stack)
        assert ["check-image"] not in stack
        vm = mac.vm_calls()
        assert ["/srv/app/istota/src/host/provision.sh"] not in vm
        assert ["systemctl", "enable", "--now", "istota-stack"] not in vm
        active = vm.index(["systemctl", "is-active", "istota-stack"])
        assert vm.index(["istota-stack", "setup", "--web", "--local"]) < active
        assert active < vm.index(["istota-stack", "exec", "cat", "/data/.secret_key"])
        assert mac.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert "http://127.0.0.1:8080/istota/setup#code=" in result.stdout

    def test_terminal_setup_runs_the_wizard_and_no_browser(self, mac):
        result = _create(mac, "--terminal-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        stack = mac.stack_calls()
        assert ["setup", "--storage", "host-folder", "--ingress", "local",
                "--hostname", "localhost:8080"] in stack
        assert not any(c[:2] == ["setup", "--web"] for c in stack)
        assert ["systemctl", "enable", "--now", "istota-stack"] in mac.vm_calls()
        assert mac.calls("curl") == []

    def test_a_stack_not_running_after_the_browser_setup_stops_create(self, mac):
        mac.set(stack_active_rc=3)
        result = _create(mac)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "systemctl is-active istota-stack" in result.stderr
        assert "keychain" not in mac.state()

    def test_an_abandoned_browser_setup_stops_create_with_its_status(self, mac):
        """The probe still says config=0, so the next create reaches the setup
        step again and the VM mints a new code."""
        mac.set(setup_web_rc=3)
        result = _create(mac)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "istota-stack create" in result.stderr
        vm = mac.vm_calls()
        assert ["/srv/app/istota/src/host/provision.sh"] not in vm
        assert not any(c[:1] == ["systemctl"] for c in vm)
        assert "keychain" not in mac.state()

        mac.set(setup_web_rc=0)
        mac.calls_path.unlink()
        result = mac.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["setup", "--web", "--local"] in mac.stack_calls()
        assert ["systemctl", "enable", "--now", "istota-stack"] not in mac.vm_calls()

    def test_a_run_resumed_past_a_finished_setup_runs_the_steps(self, mac):
        """A config at the start is a setup an earlier run finished: whatever
        failed after it is not known, so the build, provision and start run as
        they always did, and no setup runs again."""
        _created(mac)
        mac.calls_path.unlink()
        result = mac.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["setup"] for c in mac.stack_calls())
        assert ["check-image"] in mac.stack_calls()
        vm = mac.vm_calls()
        assert ["/srv/app/istota/src/host/provision.sh"] in vm
        assert ["systemctl", "enable", "--now", "istota-stack"] in vm

    def test_the_master_key_goes_to_the_keychain_and_never_on_an_argv(self, mac):
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        for call in mac.all_calls():
            assert not any(KEY in arg for arg in call["argv"]), call
        assert KEY not in result.stdout + result.stderr
        assert ["-i"] in mac.calls("security")

    def test_nothing_writes_a_host_folder_uid(self, mac):
        _created(mac)
        assert "HOST_FOLDER_UID" not in json.dumps(mac.all_calls())

    def test_a_short_keychain_write_is_caught_on_the_read_back(self, mac):
        mac.set(short_read=True)
        result = _create(mac)
        assert result.returncode != 0
        assert "Keychain" in result.stderr

    def test_an_image_without_what_the_config_needs_is_rebuilt(self, mac):
        mac.set(check_image_rcs=[2])
        result = _create(mac, "--terminal-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = mac.stack_calls()
        check = calls.index(["check-image"])
        assert calls[check + 1] == ["update", "v1.2.0"]

    def test_a_rerun_continues_from_the_first_missing_step(self, mac):
        _created(mac)
        mac.calls_path.unlink()
        result = mac.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        limactl = [c[0] for c in mac.calls("limactl") if c[0] != "shell"]
        assert "create" not in limactl and "start" not in limactl
        verbs = [c[0] for c in mac.stack_calls()]
        assert "update" not in verbs and "setup" not in verbs
        assert "check-image" in verbs
        assert ["/srv/app/istota/src/host/provision.sh"] in mac.vm_calls()

    def test_a_stopped_instance_is_started_and_not_created_again(self, mac):
        _created(mac)
        mac.set(instance={"name": "istota", "status": "Stopped"})
        mac.calls_path.unlink()
        assert mac.run("create").returncode == 0
        limactl = [c[0] for c in mac.calls("limactl") if c[0] != "shell"]
        assert "create" not in limactl and "start" in limactl

    def test_a_stopped_instance_whose_port_was_taken_is_not_started(self, mac):
        """#969, create's half: a re-run starts a stopped VM the same way."""
        _created(mac)
        mac.set(instance={"name": "istota", "status": "Stopped"}, port_holders={"8080": "ollama"})
        mac.calls_path.unlink()
        result = mac.run("create")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "ollama" in result.stderr
        assert not any(c[:1] == ["start"] for c in mac.calls("limactl"))

    def test_a_browser_port_is_refused_before_limactl(self, mac):
        """nginx would publish it on the guest's loopback beside the browser."""
        result = _create(mac, "--port", "9223")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))

    def test_a_taken_port_is_refused_with_its_holder(self, mac):
        mac.set(port_holder="ollama")
        result = _create(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "ollama" in result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))

    def test_another_architecture_is_refused(self, mac):
        mac.set(arch="x86_64")
        result = _create(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.calls("limactl") == []

    def test_without_limactl_it_exits_69(self, mac):
        (Path(mac.env["PATH"].split(":")[0]) / "limactl").unlink()
        result = _create(mac)
        assert result.returncode == 69, result.stdout + result.stderr
        assert "brew install lima" in result.stderr

    def test_an_old_limactl_is_refused(self, mac):
        for version in ("1.2.1", "2.2.9"):
            mac.set(version=version)
            result = _create(mac)
            assert result.returncode == 69, result.stdout + result.stderr
            assert f"limactl {version} is too old; Lima 2.3.0 or later" in result.stderr
            assert "brew upgrade lima" in result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))

    @pytest.mark.parametrize("version", ["2.3.0", "2.10.0", "3.0.0", "2.3.0-beta.1"])
    def test_a_current_limactl_is_taken(self, mac, version):
        mac.set(version=version)
        assert _create(mac).returncode == 0

    def test_the_script_and_the_template_name_one_lima(self):
        template = yaml.safe_load(TEMPLATE.read_text())
        assert f"\nMIN_LIMA={template['minimumLimaVersion']}\n" in MAC_CLI.read_text()

    def test_a_release_without_a_signing_key_takes_the_projects(self, mac):
        result = mac.run("create", "--tag", "v1.2.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={PROJECT_KEY}" in _limactl_create(mac)
        state = (mac.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert f"SIGNING_KEY={PROJECT_KEY}\n" in state

    def test_an_existing_vm_with_no_key_is_given_one_before_the_build(self, mac):
        """A VM made from a checkout, or before the key was recorded, has no
        allowed_signers; the signed build refused with 65."""
        mac.set(instance={"name": "istota", "status": "Running"})
        result = mac.run("create", "--tag", "v1.2.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))
        calls = mac.stack_calls()
        write = next(c for c in calls if c[:1] == ["host-env"] and len(c) > 2)
        assert f"RELEASE_SIGNING_KEY={PROJECT_KEY}" in write
        assert calls.index(write) < calls.index(["update", "v1.2.0"])

    def test_an_existing_stack_on_another_port_is_reported_on_its_own(self, mac):
        """A VM set up earlier for `localhost` publishes on 8080; the forward
        made for 8181 has nothing behind it, and the sign-in line said 8181."""
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"tag": "v1.2.0", "config": True, "admin": "alice",
                    "publish": "127.0.0.1:8080:80"},
                auth_list="alice email=a@example.com password_set=True")
        result = mac.run("create", "--tag", "v1.2.0", "--port", "8181")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "sign in at http://127.0.0.1:8080/istota" in result.stdout
        state = (mac.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert "PORT=8080\n" in state

    def test_a_stack_on_the_port_asked_for_says_nothing_more(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"tag": "v1.2.0", "config": True, "admin": "alice",
                    "publish": "127.0.0.1:8181:80"},
                auth_list="alice email=a@example.com password_set=True")
        result = mac.run("create", "--tag", "v1.2.0", "--port", "8181")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "set up for" not in result.stdout
        assert "http://127.0.0.1:8181/istota" in result.stdout

    def test_a_recorded_key_is_not_replaced(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"host_env": {"RELEASE_SIGNING_KEY": SIGNING_KEY}})
        result = mac.run("create", "--tag", "v1.2.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["vm"]["host_env"]["RELEASE_SIGNING_KEY"] == SIGNING_KEY

    def test_with_no_tag_it_installs_the_newest_release(self, mac):
        mac.set(ls_remote="".join(f"{i:040x}\trefs/tags/{name}\n" for i, name in
                                  enumerate(["v1.2.0", "v1.10.0", "v1.11.0-rc1", "v1.9.3"])))
        result = mac.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.calls("git") == [
            ["ls-remote", "--tags", "--refs", "https://github.com/istota-project/istota.git", "v*"]]
        create = _limactl_create(mac)
        assert "--param=ISTOTA_TAG=v1.10.0" in create
        assert f"--param=RELEASE_SIGNING_KEY={PROJECT_KEY}" in create
        assert not any(a.startswith("--param=ISTOTA_REPO_URL=") for a in create)
        assert ["update", "v1.10.0"] in mac.stack_calls()

    def test_a_repo_url_is_asked_and_handed_to_the_vm(self, mac):
        mac.set(ls_remote=f"{0:040x}\trefs/tags/v2.0.0\n")
        result = mac.run("create", ISTOTA_REPO_URL="https://example.com/fork.git")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.calls("git")[0][3] == "https://example.com/fork.git"
        assert "--param=ISTOTA_REPO_URL=https://example.com/fork.git" in _limactl_create(mac)

    @pytest.mark.parametrize(("listing", "rc"), [("", 128), ("", 0), ("abc\trefs/tags/v1.2\n", 0)])
    def test_with_no_release_to_find_it_says_to_name_one(self, mac, listing, rc):
        mac.set(ls_remote=listing, ls_remote_rc=rc)
        result = mac.run("create")
        assert result.returncode != 0
        assert "--tag" in result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))

    def test_a_rerun_asks_no_remote(self, mac):
        _created(mac)
        assert mac.run("create").returncode == 0
        assert mac.calls("git") == []

    def test_a_checkout_create_mounts_it_and_follows_main(self, mac):
        result = mac.run("create", "--repo", str(REPO))
        assert result.returncode == 0, result.stdout + result.stderr
        create = _limactl_create(mac)
        assert f"--param=ISTOTA_REPO={REPO.resolve()}" in create
        assert not any(a.startswith("--param=ISTOTA_TAG=") for a in create)
        assert "istota-repo" not in create[create.index("--set") + 1]
        assert 'del(.mounts[] | select(.mountPoint == "/mnt/istota-release"))' in create[create.index("--set") + 1]
        assert ["update", "--unsigned", "latest"] in mac.stack_calls()

    def test_a_failed_step_names_itself_and_passes_its_status(self, mac):
        mac.set(update_rc=5)
        result = _create(mac)
        assert result.returncode == 5, result.stdout + result.stderr
        assert "istota-stack update v1.2.0" in result.stderr
        assert "exit 5" in result.stderr
        assert "building" in result.stderr
        assert ["setup", "--storage", "host-folder", "--ingress", "local",
                "--hostname", "localhost:8080"] not in mac.stack_calls()

    def test_the_enrolment_link_is_printed(self, mac):
        mac.set(auth_list="alice email=alice@example.com password_set=False disabled=False last_login=- live\n")
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["exec", "istota", "auth", "invite", "alice", "--print-link"] in mac.stack_calls()
        assert "http://127.0.0.1:8080/istota/auth/set-password?token=t0k3n" in result.stdout

    @pytest.mark.parametrize("link", [
        "http://elsewhere.example/istota/auth/set-password?token=t0k3n",
        "https://127.0.0.1:8080/istota/auth/set-password?token=t0k3n",
        "http://127.0.0.1:8081/istota/auth/set-password?token=t0k3n",
        "http://127x0.0.1:8080/istota/auth/set-password?token=t0k3n",
        "http://[::1]:8080/istota/auth/set-password?token=t0k3n",
        "http://127.0.0.1:8080@elsewhere.example/istota/auth/set-password?token=t0k3n",
        "http://127.0.0.1:8080/istota/auth/set-password?token=\x1b]0;t0k3n",
    ])
    def test_an_enrolment_link_elsewhere_is_neither_shown_nor_opened(self, mac, link):
        mac.set(auth_list="alice email=alice@example.com password_set=False disabled=False last_login=- live\n",
                vm={"config": True, "admin": "alice"}, instance={"name": "istota", "status": "Running"},
                invite_link=link)
        rc, output = _run_in_terminal(mac, "create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY)
        assert rc == 0, output
        assert mac.calls("open") == []
        assert link not in output and "is not at http://127.0.0.1:8080/" in output

    def test_an_older_releases_localhost_link_still_opens(self, mac):
        link = "http://localhost:8080/istota/auth/set-password?token=t0k3n"
        mac.set(auth_list="alice email=alice@example.com password_set=False disabled=False last_login=- live\n",
                vm={"config": True, "admin": "alice"}, instance={"name": "istota", "status": "Running"},
                invite_link=link)
        rc, output = _run_in_terminal(mac, "create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY)
        assert rc == 0, output
        assert mac.calls("open") == [[link]]

    def test_the_enrolment_link_opens_on_a_terminal(self, mac):
        mac.set(auth_list="alice email=alice@example.com password_set=False disabled=False last_login=- live\n",
                vm={"config": True, "admin": "alice"}, instance={"name": "istota", "status": "Running"})
        rc, output = _run_in_terminal(mac, "create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY)
        assert rc == 0, output
        assert mac.calls("open") == [["http://127.0.0.1:8080/istota/auth/set-password?token=t0k3n"]]

    def test_without_a_login_it_says_how_to_make_one(self, mac):
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "istota auth add alice --email" in result.stdout


def _size(create: list[str]) -> tuple[str, str, str]:
    return tuple(create[create.index(flag) + 1] for flag in ("--cpus", "--memory", "--disk"))


def _create_on_a_terminal(mac: Mac, answers: str, *args: str) -> subprocess.CompletedProcess:
    """`create --no-setup` with a terminal on stdin, the answers already typed."""
    import pty

    primary, secondary = pty.openpty()
    try:
        os.write(primary, answers.encode())
        return subprocess.run(
            [BASH, str(MAC_CLI), "create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY,
             "--no-setup", *args],
            stdin=secondary, capture_output=True, text=True, env=mac.env, timeout=60,
        )
    finally:
        os.close(secondary)
        os.close(primary)


class TestTheVmsSize:
    """A new VM takes the smallest size the stack is known to run at, 4 CPUs,
    4 GiB and a disk of up to 40 GiB, on any Mac and without asking, as the
    Mac app does; the flags and `set-size` give another."""

    @pytest.mark.parametrize("facts", [
        dict(ncpu=10, memory_gib=32, free_gib=200),
        dict(ncpu=24, memory_gib=128, free_gib=2000),
        dict(ncpu=8, memory_gib=8, free_gib=100),
    ])
    def test_with_nothing_given_the_size_is_the_same_on_any_mac(self, mac, facts):
        mac.set(**facts)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _size(_limactl_create(mac)) == ("4", "4", "40")
        state = (mac.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert "CPUS=4\n" in state and "MEMORY=4\n" in state and "DISK=40\n" in state

    def test_a_mac_it_cannot_read_gets_the_same_size(self, mac):
        mac.set(sysctl_rc=1)
        assert _create(mac).returncode == 0
        assert _size(_limactl_create(mac)) == ("4", "4", "40")

    def test_a_disk_past_the_free_space_is_warned_about(self, mac):
        mac.set(free_gib=30)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "may grow to 40 GiB and this Mac has 30 GiB free" in result.stdout + result.stderr

    def test_given_sizes_win(self, mac):
        result = _create(mac, "--cpus", "6", "--memory", "12", "--disk", "80GiB")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _size(_limactl_create(mac)) == ("6", "12", "80")

    @pytest.mark.parametrize("args", [("--cpus", "12"), ("--memory", "31")])
    def test_more_than_the_mac_has_is_refused_first(self, mac, args):
        mac.set(ncpu=10, memory_gib=32)
        result = _create(mac, *args)
        assert result.returncode == 78, result.stdout + result.stderr
        assert not mac.calls("limactl")

    def test_a_disk_too_small_is_a_usage_error(self, mac):
        assert _create(mac, "--disk", "5").returncode == 64

    def test_a_terminal_is_not_asked(self, mac):
        mac.set(ncpu=10, memory_gib=32, free_gib=200)
        result = _create_on_a_terminal(mac, "6\n12\n60\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "CPUs [" not in result.stderr and "memory, GiB [" not in result.stderr
        assert _size(_limactl_create(mac)) == ("4", "4", "40")

    def test_a_terminal_takes_what_was_given(self, mac):
        mac.set(ncpu=10, memory_gib=32, free_gib=200)
        result = _create_on_a_terminal(mac, "", "--cpus", "3", "--memory", "6")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _size(_limactl_create(mac)) == ("3", "6", "40")

    def test_an_existing_vm_is_not_resized(self, mac):
        _created(mac)
        mac.calls_path.unlink()
        result = _create_on_a_terminal(mac, "", "--cpus", "2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))
        state = (mac.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert "CPUS=4\n" in state


class TestFreeSpace:
    """A new VM needs 25 GiB free where Lima keeps its disks, the Mac app's
    own floor, and is refused before anything is made without it."""

    def test_too_little_is_refused_before_anything_is_made(self, mac):
        mac.set(free_gib=24)
        result = _create(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "needs 25 GiB free" in result.stderr and "24 GiB is free" in result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))
        assert not (mac.home / "Istota").exists()

    def test_the_floor_itself_is_enough(self, mac):
        mac.set(free_gib=25)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_free_space_it_cannot_read_is_not_a_refusal(self, mac):
        mac.set(df_rc=1)
        assert _create(mac).returncode == 0

    def test_a_made_vm_is_not_refused_on_a_rerun(self, mac):
        _created(mac)
        mac.set(free_gib=5)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr


SIZE_KEYS = [
    "HOST_CPUS", "HOST_MEMORY_GIB", "HOST_FREE_DISK_GIB",
    "DEFAULT_CPUS", "DEFAULT_MEMORY_GIB", "DEFAULT_DISK_GIB",
    "MIN_CPUS", "MAX_CPUS", "MIN_MEMORY_GIB", "MAX_MEMORY_GIB", "MIN_DISK_GIB", "MAX_DISK_GIB",
    "CPUS", "MEMORY_GIB", "DISK_GIB",
]


def _size_report(mac: Mac) -> dict:
    result = mac.run("size")
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert [line.partition("=")[0] for line in lines] == SIZE_KEYS
    return dict(line.partition("=")[::2] for line in lines)


class TestTheSizeVerb:
    """`size` says what a VM may take and what it has, for the Mac app: the
    host facts, create's defaults, the bounds create and set-size check, and
    the recorded size. Read-only, and it asks Lima nothing."""

    def test_it_prints_every_key_in_order(self, mac):
        mac.set(ncpu=12, memory_gib=32, free_gib=410)
        assert _size_report(mac) == {
            "HOST_CPUS": "12", "HOST_MEMORY_GIB": "32", "HOST_FREE_DISK_GIB": "410",
            "DEFAULT_CPUS": "4", "DEFAULT_MEMORY_GIB": "4", "DEFAULT_DISK_GIB": "40",
            "MIN_CPUS": "1", "MAX_CPUS": "12", "MIN_MEMORY_GIB": "1", "MAX_MEMORY_GIB": "30",
            "MIN_DISK_GIB": "10", "MAX_DISK_GIB": "999",
            "CPUS": "", "MEMORY_GIB": "", "DISK_GIB": "",
        }

    def test_it_asks_lima_nothing(self, mac):
        _size_report(mac)
        assert mac.calls("limactl") == []

    def test_a_recorded_disk_is_the_smallest_it_offers(self, mac):
        _created(mac, "--cpus", "3", "--memory", "6", "--disk", "120")
        mac.calls_path.unlink()
        report = _size_report(mac)
        assert report["MIN_DISK_GIB"] == "120"
        assert (report["CPUS"], report["MEMORY_GIB"], report["DISK_GIB"]) == ("3", "6", "120")
        assert mac.calls("limactl") == []

    def test_a_mac_it_cannot_read_gets_the_widest_bounds_and_the_templates_size(self, mac):
        mac.set(sysctl_rc=1, df_rc=1)
        report = _size_report(mac)
        assert (report["HOST_CPUS"], report["HOST_MEMORY_GIB"], report["HOST_FREE_DISK_GIB"]) == ("", "", "")
        assert (report["MAX_CPUS"], report["MAX_MEMORY_GIB"]) == ("99", "999")
        assert (report["DEFAULT_CPUS"], report["DEFAULT_MEMORY_GIB"], report["DEFAULT_DISK_GIB"]) == ("4", "4", "40")

    @pytest.mark.parametrize("args", [["--cpus", "4"], ["now"], [""]])
    def test_it_takes_no_arguments(self, mac, args):
        result = mac.run("size", *args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert result.stdout == ""

    def test_the_usage_names_size_and_set_size(self, mac):
        usage = mac.run("--help").stdout
        assert "istota-stack size " in usage
        assert "istota-stack set-size [--cpus N] [--memory GIB] [--disk GIB]" in usage


class TestSetSize:
    """`set-size` changes a made VM's CPUs, memory and disk with `limactl
    edit`, which Lima allows only on a stopped instance: a running VM is
    stopped for it and started again, a stopped one is left stopped. A disk
    grows but never shrinks."""

    @pytest.fixture
    def made(self, mac):
        mac.set(ncpu=10, memory_gib=32, free_gib=400)
        assert _create(mac, "--cpus", "5", "--memory", "8", "--disk", "100").returncode == 0
        assert "CPUS=5\n" in _state_file(mac) and "DISK=100\n" in _state_file(mac)
        mac.calls_path.unlink()
        return mac

    def test_a_running_vm_is_stopped_resized_and_started(self, made):
        # A unit that does not start the stack at boot, so the `up` is seen.
        made.set(unit_enabled=False)
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = made.calls("limactl")
        down = calls.index(["shell", "--workdir", "/", "istota", "sudo", "istota-stack", "down"])
        stop = calls.index(["stop", "istota"])
        edit = calls.index(["edit", "--tty=false", "--cpus", "8", "istota"])
        start = calls.index(["start", "--tty=false", "istota"])
        up = calls.index(["shell", "--workdir", "/", "istota", "sudo", "istota-stack", "up"])
        assert down < stop < edit < start < up
        assert "CPUS=8\n" in _state_file(made) and "MEMORY=8\n" in _state_file(made)
        assert made.state()["instance"]["status"] == "Running"
        assert made.state()["vm"]["stack_up"] is True
        assert "8 CPUs" in result.stdout.splitlines()[-1]

    def test_only_what_changed_is_edited(self, made):
        result = made.run("set-size", "--cpus", "5", "--memory", "12GiB", "--disk", "200")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["edit", "--tty=false", "--memory", "12", "--disk", "200", "istota"] in made.calls("limactl")
        state = _state_file(made)
        assert "CPUS=5\n" in state and "MEMORY=12\n" in state and "DISK=200\n" in state

    def test_a_stopped_vm_is_edited_and_left_stopped(self, made):
        made.set(instance={"name": "istota", "status": "Stopped"})
        result = made.run("set-size", "--disk", "150")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in made.calls("limactl") if c[:1] != ["list"]] == [
            ["edit", "--tty=false", "--disk", "150", "istota"]]
        assert "DISK=150\n" in _state_file(made)
        assert made.state()["instance"]["status"] == "Stopped"

    def test_a_failed_edit_starts_the_vm_again_and_records_nothing(self, made):
        made.set(edit_rc=3)
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 3, result.stdout + result.stderr
        assert made.state()["instance"]["status"] == "Running"
        assert "CPUS=5\n" in _state_file(made)
        assert "set-size --cpus 8" in result.stderr
        made.set(edit_rc=0)
        assert made.run("set-size", "--cpus", "8").returncode == 0
        assert "CPUS=8\n" in _state_file(made)

    def test_a_failed_stop_puts_the_stack_back_up(self, made):
        # `down` ran before the stop failed; a re-run must not read the stack
        # it left down as one that was down before.
        made.set(stop_rc=1)
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 1, result.stdout + result.stderr
        assert made.state()["vm"]["stack_up"] is True
        assert "CPUS=5\n" in _state_file(made)
        assert "set-size --cpus 8` again goes on" in result.stderr
        made.set(stop_rc=0)
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.state()["instance"]["status"] == "Running"
        assert made.state()["vm"]["stack_up"] is True
        assert "CPUS=8\n" in _state_file(made)

    def test_a_failed_up_after_the_start_is_tried_again(self, made):
        made.set(unit_enabled=False, up_rcs=[1])
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 1, result.stdout + result.stderr
        assert made.state()["vm"]["stack_up"] is True
        assert "CPUS=8\n" in _state_file(made)
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.state()["vm"]["stack_up"] is True

    def test_an_up_that_keeps_failing_names_the_way_on(self, made):
        # The size is recorded, so set-size again would change nothing.
        made.set(unit_enabled=False, up_rcs=[1, 1])
        result = made.run("set-size", "--cpus", "8")
        assert result.returncode == 1, result.stdout + result.stderr
        assert made.state()["vm"]["stack_up"] is False
        assert "`istota-stack up` starts it" in result.stdout + result.stderr
        assert "again goes on" not in result.stderr
        assert made.run("up").returncode == 0
        assert made.state()["vm"]["stack_up"] is True

    def test_an_unchanged_size_asks_lima_nothing(self, made):
        result = made.run("set-size", "--cpus", "5", "--disk", "100")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.calls("limactl") == []
        assert "already has 5 CPUs, 8 GiB of memory and a disk of 100 GiB" in result.stdout

    def test_without_an_option_it_is_a_usage_error(self, made):
        result = made.run("set-size")
        assert result.returncode == 64, result.stdout + result.stderr
        assert made.calls("limactl") == []

    @pytest.mark.parametrize("args", [
        ["--cpus"], ["--cpus", ""], ["--cpus", "08"], ["--memory", "lots"], ["--disk", "5"], ["--swap", "4"],
    ])
    def test_a_size_that_is_not_one_is_a_usage_error(self, made, args):
        result = made.run("set-size", *args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert made.calls("limactl") == []

    @pytest.mark.parametrize("args", [["--cpus", "12"], ["--memory", "31"]])
    def test_more_than_the_mac_has_is_refused_and_nothing_changes(self, made, args):
        result = made.run("set-size", *args)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Nothing was changed" in result.stderr
        assert made.calls("limactl") == []
        assert "CPUS=5\n" in _state_file(made) and "MEMORY=8\n" in _state_file(made)

    def test_a_smaller_disk_is_refused(self, made):
        result = made.run("set-size", "--disk", "60")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Lima cannot shrink a disk: this VM's is 100 GiB. Nothing was changed." in result.stderr
        assert made.calls("limactl") == []
        assert "DISK=100\n" in _state_file(made)

    def test_without_a_vm_it_says_to_create_one(self, mac):
        result = mac.run("set-size", "--cpus", "4")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "istota-stack create" in result.stderr


def _past(bound: str, end: str) -> str:
    return str(int(bound) - 1 if end == "MIN" else int(bound) + 1)


@pytest.mark.parametrize("axis", ["CPUS", "MEMORY_GIB", "DISK_GIB"])
@pytest.mark.parametrize("end", ["MIN", "MAX"])
def test_create_and_set_size_check_the_bounds_size_prints(mac, axis, end):
    """One set of bounds: whatever `size` prints, `create` and `set-size`
    each take the bound and refuse one past it, so neither path can carry a
    bound of its own."""
    mac.set(ncpu=10, memory_gib=32, free_gib=400)
    flag = {"CPUS": "--cpus", "MEMORY_GIB": "--memory", "DISK_GIB": "--disk"}[axis]
    bound = _size_report(mac)[f"{end}_{axis}"]
    refused = _create(mac, "--no-setup", flag, _past(bound, end))
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))
    taken = _create(mac, "--no-setup", flag, bound)
    assert taken.returncode == 0, taken.stdout + taken.stderr
    create = _limactl_create(mac)
    assert create[create.index(flag) + 1] == bound

    bound = _size_report(mac)[f"{end}_{axis}"]
    before = _state_file(mac)
    mac.calls_path.unlink()
    refused = mac.run("set-size", flag, _past(bound, end))
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert not any(c[:1] == ["edit"] for c in mac.calls("limactl"))
    assert _state_file(mac) == before
    taken = mac.run("set-size", flag, bound)
    assert taken.returncode == 0, taken.stdout + taken.stderr
    assert f"{axis.removesuffix('_GIB')}={bound}\n" in _state_file(mac)


def test_create_of_a_new_vm_may_take_a_smaller_disk_than_the_last(mac):
    """Only a made VM's disk cannot shrink: `restore`, or a `create` after
    `destroy`, makes a new one and takes any disk create takes."""
    _created(mac, "--disk", "120")
    mac.set(instance=None)
    mac.calls_path.unlink()
    result = _create(mac, "--disk", "60")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _size(_limactl_create(mac))[2] == "60"


class TestTheDeployedTagIsKept:
    """`create` is given a release to bootstrap from; `update` moves the VM on
    from it. A later `create` or `restore` installs what was last deployed,
    not the bootstrap tag: an older image refuses a newer database's schema
    and the daemon never starts."""

    @pytest.fixture
    def updated(self, mac):
        _created(mac)
        result = mac.run("update", "v1.3.0")
        assert result.returncode == 0, result.stdout + result.stderr
        mac.calls_path.unlink()
        return mac

    def test_an_update_is_recorded(self, updated):
        state = (updated.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert "DEPLOYED_TAG=v1.3.0\n" in state
        assert "\nTAG=v1.2.0\n" in state

    def test_a_bare_create_on_the_vm_leaves_the_deployed_tag_alone(self, updated):
        result = updated.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["update"] for c in updated.stack_calls())

    def test_a_bare_create_of_a_new_vm_installs_the_deployed_tag(self, updated):
        updated.set(instance=None, vm={})
        result = updated.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "--param=ISTOTA_TAG=v1.2.0" in _limactl_create(updated)
        assert [c for c in updated.stack_calls() if c[:1] == ["update"]] == [["update", "v1.3.0"]]

    def test_restore_installs_the_deployed_tag(self, updated):
        _back_up(updated)
        result = updated.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in updated.stack_calls() if c[:1] == ["update"]] == [["update", "v1.3.0"]]

    def test_an_unsigned_update_is_restored_unsigned(self, mac):
        _created(mac)
        assert mac.run("update", "--unsigned", "latest").returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in mac.stack_calls() if c[:1] == ["update"]] == [["update", "--unsigned", "latest"]]

    def test_a_tag_given_to_create_is_still_installed(self, updated):
        result = updated.run("create", "--tag", "v1.4.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["update", "v1.4.0"] in updated.stack_calls()
        state = (updated.home / ".config" / "istota-stack" / "istota.env").read_text()
        assert "DEPLOYED_TAG=v1.4.0\n" in state


class TestARollbackIsReadBack:
    """`rollback` is the VM's own verb, forwarded with nothing on the Mac
    watching, so what the VM runs is read back before a release is chosen:
    a later `create`, `restore` or `update --appliance` sees the release the
    VM rolled back to, not the newer one (ISSUE-941)."""

    @pytest.fixture
    def rolled_back(self, mac):
        _created(mac)
        assert mac.run("update", "v1.3.0").returncode == 0
        result = mac.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        mac.calls_path.unlink()
        return mac

    def test_the_rollback_is_a_plain_forward(self, rolled_back):
        assert "DEPLOYED_TAG=v1.3.0\n" in _state_text(rolled_back)

    def test_restore_installs_the_tag_rolled_back_to(self, rolled_back):
        _back_up(rolled_back)
        result = rolled_back.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in rolled_back.stack_calls() if c[:1] == ["update"]] == [["update", "v1.2.0"]]

    def test_restore_from_the_release_rolled_back_to(self, mac, release, tmp_path):
        assert _appliance_create(mac, release).returncode == 0
        # A whole signed release: restore checks the recorded one before it can read the VM.
        newer = _release_dir(tmp_path, tag="v1.4.0").dir
        assert mac.run("update", "--appliance", str(newer)).returncode == 0
        assert mac.run("rollback").returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=IMAGE={_staged_raw(mac)}" in _limactl_create(mac)
        assert f"APPLIANCE={_resolved(release.dir)}\n" in _state_text(mac)

    def test_a_stopped_vm_is_not_read_before_it_starts(self, rolled_back):
        rolled_back.set(instance={"name": "istota", "status": "Stopped"})
        result = rolled_back.run("create", "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        start = rolled_back.calls("limactl").index(["start", "--tty=false", "istota"])
        assert not any(c[:1] == ["shell"] for c in rolled_back.calls("limactl")[:start])

    def test_a_create_that_started_the_vm_does_not_hide_the_rollback(self, mac, release, tmp_path):
        """create on a stopped VM reads its tag back only after starting it,
        which records DEPLOYED_TAG and leaves APPLIANCE; restore still moves
        APPLIANCE to the release the VM runs."""
        assert _appliance_create(mac, release).returncode == 0
        newer = _release_dir(tmp_path, tag="v1.4.0").dir
        assert mac.run("update", "--appliance", str(newer)).returncode == 0
        assert mac.run("rollback").returncode == 0
        mac.set(instance={"name": "istota", "status": "Stopped"})
        assert mac.run("create").returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=IMAGE={_staged_raw(mac)}" in _limactl_create(mac)
        assert f"APPLIANCE={_resolved(release.dir)}\n" in _state_text(mac)

    def test_create_takes_the_release_rolled_back_to(self, mac, release):
        """The guard reads the VM, not the newer tag the state last saw."""
        assert _appliance_create(mac, release, "--no-setup").returncode == 0
        newer = TestUpdateFromARelease._another(release.root / "v1.4.0")
        assert mac.run("update", "--appliance", str(newer)).returncode == 0
        assert mac.run("rollback").returncode == 0
        result = _appliance_create(mac, release, "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        state = _state_text(mac)
        assert f"APPLIANCE={_resolved(release.dir)}\n" in state
        assert f"DEPLOYED_TAG={APPLIANCE_TAG}\n" in state


MAC_FILES = ("host/mac/istota-stack", "host/mac/istota", "host/lima/istota.yaml")
VM_SRC = "/srv/app/istota/src"
INSTALLED = "#!/bin/bash\n# installed\n"


def _served(name: str) -> str:
    """What the stub's VM prints for a checkout file."""
    return f"#!/bin/bash\n# copied from the VM: {VM_SRC}/{name}\n"


def _text_sha256(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def _sign_release(mac: Mac, tag: str, key: Path, *, named: str | None = None,
                  digests: dict[str, str] | None = None) -> None:
    """The VM's checkout has the release `tag`, signed by `key` as
    `scripts/release.sh` signs one: the digests of the Mac files in the tag."""
    if digests is None:
        digests = {name: _text_sha256(_served(name)) for name in MAC_FILES}
    body = (f"object {'0' * 40}\ntype commit\ntag {named or tag}\ntagger r <r@example.invalid> 1700000000 +0000\n\n"
            f"Release {tag}\n\n### Fixed\n\n- A fix.\n\n"
            + "".join(f"istota-mac-sha256 {digest} {name}\n" for name, digest in digests.items()))
    payload = mac.root / "tag-payload"
    payload.write_text(body)
    Path(f"{payload}.sig").unlink(missing_ok=True)
    _ssh_keygen("-Y", "sign", "-f", str(key), "-n", "git", str(payload))
    mac.set(tag_objects={**mac.state().get("tag_objects", {}), tag: body + Path(f"{payload}.sig").read_text()})


class TestTheScriptsRefresh:
    """After an update to a signed release the Mac scripts are that release's,
    written beside the old ones and renamed over them. This Mac checks each
    file itself, against the digest in the release's signed tag and with the
    key it holds; what does not check out leaves the scripts as they were,
    and the update still succeeds."""

    @pytest.fixture
    def key(self, tmp_path) -> Path:
        return rotation_records.keygen(tmp_path / "mac_release_key")

    @pytest.fixture
    def installed(self, mac, key):
        assert mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation_records.pub(key),
                       "--no-setup").returncode == 0
        mac.calls_path.unlink()
        mac.bin_dir.mkdir(parents=True)
        for name in ("istota-stack", "istota"):
            (mac.bin_dir / name).write_text(INSTALLED)
        mac.data_dir.mkdir(parents=True, exist_ok=True)
        (mac.data_dir / "istota.yaml").write_text("installed: true\n")
        return mac

    def _assert_unchanged(self, mac: Mac, result, said: str) -> None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "the Mac scripts were not changed" in result.stdout and said in result.stdout, result.stdout
        for name in ("istota-stack", "istota"):
            assert (mac.bin_dir / name).read_text() == INSTALLED, name
        assert (mac.data_dir / "istota.yaml").read_text() == "installed: true\n"
        assert not list(mac.root.glob("istota-mac-files.*"))

    def test_update_refreshes_the_scripts_and_the_template(self, installed, key):
        _sign_release(installed, "v1.3.0", key)
        result = installed.run("update", "v1.3.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert installed.stack_calls() == [["update", "v1.3.0"]]
        for name in ("istota-stack", "istota"):
            path = installed.bin_dir / name
            assert path.read_text() == _served(f"host/mac/{name}")
            assert os.access(path, os.X_OK)
        assert (installed.data_dir / "istota.yaml").read_text() == _served("host/lima/istota.yaml")
        assert (installed.data_dir / "scripts-release").read_text() == "v1.3.0\n"

    def test_a_failed_update_refreshes_nothing(self, installed, key):
        _sign_release(installed, "v1.3.0", key)
        installed.set(update_rc=65)
        result = installed.run("update", "v1.3.0")
        assert result.returncode == 65
        assert (installed.bin_dir / "istota-stack").read_text() == INSTALLED

    def test_create_refreshes_them_too(self, installed, key):
        _sign_release(installed, "v1.2.0", key)
        assert installed.run("create").returncode == 0
        assert (installed.bin_dir / "istota").read_text() == _served("host/mac/istota")

    @pytest.mark.parametrize("name", MAC_FILES)
    def test_a_file_that_is_not_the_signed_one_changes_none(self, installed, key, name):
        _sign_release(installed, "v1.3.0", key)
        installed.set(guest_files={f"{VM_SRC}/{name}": "#!/bin/bash\n# another file\n"})
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), f"{name} in the VM is not the file")

    def test_a_release_with_no_tag_object_to_read(self, installed):
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), "is not signed by the release key")

    def test_a_release_signed_by_a_key_only_the_vm_names(self, installed, key, tmp_path):
        other = rotation_records.keygen(tmp_path / "other_key")
        _sign_release(installed, "v1.3.0", other)
        installed.set(update_key=rotation_records.pub(other))
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), rotation_records.fp(key))
        assert _recorded_key(installed) == rotation_records.pub(key)

    def test_a_changed_tag_message_is_not_signed(self, installed, key):
        _sign_release(installed, "v1.3.0", key)
        objects = installed.state()["tag_objects"]
        installed.set(tag_objects={"v1.3.0": objects["v1.3.0"].replace("- A fix.", "- Another fix.")})
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), "is not signed by the release key")

    def test_another_releases_tag_object_is_refused(self, installed, key):
        _sign_release(installed, "v1.3.0", key, named="v1.2.9")
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), "is not signed by the release key")

    def test_a_release_without_digests_says_how_to_update_them(self, installed, key):
        _sign_release(installed, "v1.3.0", key, digests={})
        result = installed.run("update", "v1.3.0")
        self._assert_unchanged(installed, result, "carries no signed digests")
        assert "install.sh | bash -s -- --local --scripts-only" in result.stdout

    def test_a_release_that_leaves_one_file_out(self, installed, key):
        _sign_release(installed, "v1.3.0", key, digests={
            name: _text_sha256(_served(name)) for name in MAC_FILES[:2]})
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), "host/lima/istota.yaml")

    def test_an_unsigned_update_leaves_them_and_says_how(self, installed, key):
        _sign_release(installed, "v1.3.0", key)
        result = installed.run("update", "--unsigned", "v1.3.0")
        self._assert_unchanged(installed, result, "without a signature")
        assert "--scripts-only" in result.stdout

    def test_an_older_release_than_the_installed_scripts_is_refused(self, installed, key):
        _sign_release(installed, "v1.3.0", key)
        (installed.data_dir / "scripts-release").write_text("v1.10.0\n")
        self._assert_unchanged(installed, installed.run("update", "v1.3.0"), "they are from v1.10.0")
        assert (installed.data_dir / "scripts-release").read_text() == "v1.10.0\n"

    def test_an_rsa_key_signs_one_too(self, installed, tmp_path):
        rsa = tmp_path / "rsa_key"
        _ssh_keygen("-t", "rsa", "-b", "3072", "-N", "", "-C", "releases", "-f", str(rsa))
        _set_recorded_key(installed, rotation_records.pub(rsa))
        installed.set(update_key=rotation_records.pub(rsa))
        _sign_release(installed, "v1.3.0", rsa)
        assert installed.run("update", "v1.3.0").returncode == 0
        assert (installed.bin_dir / "istota").read_text() == _served("host/mac/istota")


class TestTheVmsLife:
    @pytest.fixture
    def running(self, mac):
        _created(mac, "--port", "8181")
        mac.calls_path.unlink()
        return mac

    def test_start(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"})
        assert running.run("start").returncode == 0
        reads = (["--version"], ["list", "--format", "json"])
        assert [c for c in running.calls("limactl") if c[:1] != reads[0] and c[:3] != reads[1]] == [
            ["list", "--format", "{{.Status}}", "istota"], ["start", "--tty=false", "istota"]]

    def test_start_refuses_a_web_port_taken_since_create(self, running):
        """#969: Lima's host agent logs the bind failure and starts anyway, and
        whatever holds the port answers the web UI's address."""
        running.set(instance={"name": "istota", "status": "Stopped"},
                    port_holders={"8181": "limactl-vm1"})
        result = running.run("start")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "port 8181" in result.stderr and "limactl-vm1" in result.stderr
        assert "--port" not in result.stderr
        assert not any(c[:1] == ["start"] for c in running.calls("limactl"))

    def test_start_sees_a_root_listener_lsof_cannot(self, running):
        """The user's lsof sees only their own sockets; netstat sees them all."""
        running.set(instance={"name": "istota", "status": "Stopped"}, root_holders={"8181": "nginx"})
        result = running.run("start")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "nginx 127.0.0.1.8181" in result.stderr
        assert "other" not in result.stderr
        assert not any(c[:1] == ["start"] for c in running.calls("limactl"))

    def test_start_warns_about_the_browser_consoles_port(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"},
                    port_holders={"6080": "com.docker", "9223": "com.docker"})
        result = running.run("start")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: port 6080" in result.stdout
        assert "9223" not in result.stdout
        assert ["start", "--tty=false", "istota"] in running.calls("limactl")

    def test_a_running_vm_holds_its_own_port(self, running):
        running.set(port_holders={"8181": "limactl"})
        result = running.run("start")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "already running" in result.stdout
        assert running.calls("lsof") == []

    def test_stop_takes_the_stack_down_first(self, running):
        assert running.run("stop").returncode == 0
        calls = running.calls("limactl")
        down = calls.index(["shell", "--workdir", "/", "istota", "sudo", "istota-stack", "down"])
        assert down < calls.index(["stop", "istota"])

    def test_stop_does_not_wait_forever_on_the_stack(self, running):
        running.set(down_sleep=30)
        result = running.run("stop", ISTOTA_STOP_TIMEOUT="1")
        assert result.returncode == 0, result.stderr
        assert ["stop", "istota"] in running.calls("limactl")

    @pytest.mark.parametrize("word,verb", [("on", "enable"), ("off", "disable")])
    def test_autostart(self, running, word, verb):
        assert running.run("autostart", word).returncode == 0
        assert running.calls("limactl")[-1] == ["autostart", verb, "istota"]

    def test_allow_and_deny_a_host_port(self, running):
        assert running.run("allow-host-port", "1234").returncode == 0
        assert running.run("allow-host-port", "11434").returncode == 0
        assert running.state()["vm"]["host_env"]["HOST_LOOPBACK_ALLOW"] == "1234 11434"
        assert ["systemctl", "restart", "istota-devbox-egress.service"] in running.vm_calls()
        assert running.run("deny-host-port", "1234").returncode == 0
        assert running.state()["vm"]["host_env"]["HOST_LOOPBACK_ALLOW"] == "11434"

    @pytest.mark.parametrize("port", ["0", "65536", "80a", ""])
    def test_a_bad_port_is_a_usage_error(self, running, port):
        assert running.run("allow-host-port", port).returncode == 64
        assert running.calls("limactl") == []

    def test_status(self, running):
        result = running.run("status")
        assert result.returncode == 0, result.stderr
        assert "Running" in result.stdout
        assert "v1.2.0" in result.stdout
        assert _resolved(running.home / "Istota") in result.stdout
        assert ["compose", "ps"] in running.stack_calls()

    def test_status_names_a_publish_port_that_is_not_the_forward(self, running):
        """#749: nginx on a port Lima does not forward is not Lima's fault."""
        running.set(vm={**running.state()["vm"], "publish": "127.0.0.1:8080:80"})
        result = running.run("status")
        assert result.returncode == 0, result.stderr
        assert ("nginx publishes on 8080, but Lima forwards 8181: run "
                "`istota-stack setup --web --force` and keep localhost:8181") in result.stdout
        assert "Lima's forward is not up" not in result.stdout

    def test_status_blames_the_forward_when_the_publish_port_is_right(self, running):
        running.set(vm={**running.state()["vm"], "publish": "127.0.0.1:8181:80"})
        result = running.run("status")
        assert "nothing listens on 8181: Lima's forward is not up" in result.stdout
        assert "nginx publishes" not in result.stdout

    def test_status_says_when_the_marker_is_gone(self, running):
        (running.home / "Istota" / ".istota-workspace").unlink()
        result = running.run("status")
        assert "marker" in result.stdout

    def test_open(self, running):
        assert running.run("open").returncode == 0
        assert running.calls("open") == [["http://127.0.0.1:8181/istota"]]

    def test_open_files_reveals_the_users_folder(self, running):
        (running.home / "Istota" / "Users" / "alice").mkdir(parents=True)
        assert running.run("open", "--files").returncode == 0
        assert running.calls("open") == [["-R", _resolved(running.home / "Istota" / "Users" / "alice")]]

    @pytest.mark.parametrize("users", [("alice.app",), ("alice", "bob.app"), ()])
    def test_open_files_only_ever_reveals(self, running, users):
        """Whatever a folder is named, Finder selects it."""
        for name in users:
            (running.home / "Istota" / "Users" / name / "Contents" / "MacOS").mkdir(parents=True)
        assert running.run("open", "--files").returncode == 0
        (argv,) = running.calls("open")
        assert argv[0] == "-R" and len(argv) == 2

    def test_open_files_refuses_a_users_link(self, running, tmp_path):
        (tmp_path / "Tool.app").mkdir()
        (running.home / "Istota" / "Users").symlink_to(tmp_path / "Tool.app")
        result = running.run("open", "--files")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "is a link" in result.stderr
        assert running.calls("open") == []

    def test_open_files_passes_over_a_users_link_to_elsewhere(self, running, tmp_path):
        users = running.home / "Istota" / "Users"
        users.mkdir()
        (users / "alice").symlink_to(tmp_path)
        assert running.run("open", "--files").returncode == 0
        assert running.calls("open") == [["-R", _resolved(users)]]

    def test_shell(self, running):
        assert running.run("shell").returncode == 0
        assert running.calls("limactl")[-1] == ["shell", "istota"]


def _state_file(mac: Mac) -> str:
    return (mac.home / ".config" / "istota-stack" / "istota.env").read_text()


def _older_vm(mac: Mac, status: str, *, allow: str = "", block: str = "1") -> None:
    """A made VM whose lima.yaml has neither network setting, and no list of
    allowed ports on the Mac."""
    state = mac.state()
    env = {**state["vm"].get("host_env", {}), "HOST_LOOPBACK_BLOCK": block, "HOST_LOOPBACK_ALLOW": allow}
    mac.set(vm={**state["vm"], "host_env": env},
            instance={"name": "istota", "status": status, "loopback": True, "closed": False})
    path = mac.home / ".config" / "istota-stack" / "istota.env"
    path.write_text("".join(line for line in path.read_text().splitlines(True)
                            if not line.startswith("HOST_PORTS=")))


def _instance(mac: Mac) -> dict:
    return mac.state()["instance"]


class TestTheVmsNetwork:
    """The VM reaches programs on the Mac's localhost only while a port is
    allowed, and the Mac forwards the web port and the browser console alone.
    Lima holds both settings and takes an edit only of a stopped VM."""

    @pytest.fixture
    def running(self, mac):
        _created(mac, "--port", "8181")
        mac.calls_path.unlink()
        return mac

    @staticmethod
    def _edits(mac: Mac) -> list[str]:
        return [c[c.index("--set") + 1] for c in mac.calls("limactl") if c[:1] == ["edit"] and "--set" in c]

    @staticmethod
    def _restarts(mac: Mac) -> int:
        return sum(1 for c in mac.calls("limactl") if c[:1] == ["start"])

    def test_a_new_vm_needs_no_edit(self, running):
        assert _instance(running)["loopback"] is False and _instance(running)["closed"] is True
        assert "HOST_PORTS=none\n" in _state_file(running)
        assert running.run("stop").returncode == 0
        assert running.run("start").returncode == 0
        assert self._edits(running) == []

    def test_stop_settles_an_older_vm_once(self, running):
        _older_vm(running, "Running")
        assert running.run("stop").returncode == 0
        assert _instance(running)["loopback"] is False and _instance(running)["closed"] is True
        (edit,) = self._edits(running)
        assert edit.startswith(".portForwards += [")
        assert edit.endswith(" | .networkOpts.hostLoopback = false")
        calls = running.calls("limactl")
        assert calls.index(["stop", "istota"]) < next(i for i, c in enumerate(calls) if c[:1] == ["edit"])
        assert not any(c[:1] in (["create"], ["delete"]) for c in calls)
        assert running.run("start").returncode == 0
        assert running.run("stop").returncode == 0
        assert len(self._edits(running)) == 1

    def test_the_appended_forwards_are_the_templates(self, running):
        _older_vm(running, "Running")
        assert running.run("stop").returncode == 0
        (edit,) = self._edits(running)
        appended = json.loads(edit.split(".portForwards += ", 1)[1].split(" | ", 1)[0])
        assert appended == yaml.safe_load(TEMPLATE.read_text())["portForwards"][1:]

    def test_an_older_vms_allowed_ports_keep_working(self, running):
        _older_vm(running, "Running", allow="11434,1234 80a")
        result = running.run("stop")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _instance(running)["loopback"] is True and _instance(running)["closed"] is True
        assert "HOST_PORTS=11434 1234\n" in _state_file(running)
        assert "stays open to istota for port 11434 1234" in result.stdout

    def test_a_vm_with_the_block_off_keeps_its_access(self, running):
        _older_vm(running, "Running", block="0")
        result = running.run("stop")
        assert _instance(running)["loopback"] is True and _instance(running)["closed"] is True
        assert "HOST_LOOPBACK_BLOCK is not 1" in result.stdout
        assert "HOST_PORTS" not in _state_file(running)
        assert running.run("start").returncode == 0
        assert "Network:    istota reaches every program on this Mac's localhost" in running.run("status").stdout

    def test_create_on_a_stopped_older_vm_reads_its_ports(self, running):
        _older_vm(running, "Stopped", allow="11434")
        assert _create(running).returncode == 0
        assert "HOST_PORTS=11434\n" in _state_file(running)

    def test_a_vm_lima_is_too_old_for_is_not_called_missing(self, running):
        """Lima lists an instance below its minimumLimaVersion with no status."""
        made = running.home / ".lima" / "istota"
        made.mkdir(parents=True)
        (made / "lima.yaml").write_text("minimumLimaVersion: 2.3.0\n")
        running.set(version="2.2.1", instance={"name": "istota", "status": ""})
        result = running.run("start")
        assert result.returncode == 69, result.stdout + result.stderr
        assert "istota needs Lima 2.3.0 or later" in result.stderr

    def test_a_vm_that_does_not_stop_is_said_so(self, running):
        """set-port stops a VM it started; the edit after a stop hides no failure."""
        running.set(instance={"name": "istota", "status": "Stopped"}, setup_rc=3, stop_rc=1)
        result = running.run("set-port", "8282")
        assert result.returncode == 3, result.stdout + result.stderr
        assert "the VM did not stop" in result.stdout

    def test_starting_a_stopped_older_vm_closes_the_forwards_and_reads_its_ports(self, running):
        """host.env is readable only once the VM runs, so the loopback waits."""
        _older_vm(running, "Stopped")
        result = running.run("start")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _instance(running)["closed"] is True and _instance(running)["loopback"] is True
        assert "HOST_PORTS=none\n" in _state_file(running)
        assert "takes new network settings at its next stop" in result.stdout
        assert running.run("stop").returncode == 0
        assert _instance(running)["loopback"] is False

    @pytest.mark.parametrize("args", [("set-port", "8282"), ("set-size", "--cpus", "3")])
    def test_a_verb_that_restarts_the_vm_settles_it(self, running, args):
        _older_vm(running, "Running", allow="11434")
        result = running.run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _instance(running)["closed"] is True and _instance(running)["loopback"] is True
        assert _instance(running)["status"] == "Running"

    def test_what_the_vm_writes_later_is_not_read(self, running):
        env = running.state()["vm"]["host_env"]
        running.set(vm={**running.state()["vm"], "host_env": {**env, "HOST_LOOPBACK_ALLOW": "5432"}})
        assert running.run("stop").returncode == 0
        assert running.run("start").returncode == 0
        assert _instance(running)["loopback"] is False
        assert running.run("allow-host-port", "11434").returncode == 0
        assert running.state()["vm"]["host_env"]["HOST_LOOPBACK_ALLOW"] == "11434"

    def test_the_first_port_and_the_last_restart_the_vm(self, running):
        result = running.run("allow-host-port", "11434")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _instance(running) == {**_instance(running), "loopback": True, "status": "Running"}
        assert running.state()["vm"]["stack_up"] is True
        assert "root in the VM can then reach every program that listens there" in result.stdout
        assert self._restarts(running) == 1
        assert running.run("allow-host-port", "1234").returncode == 0
        assert running.run("deny-host-port", "11434").returncode == 0
        assert self._restarts(running) == 1 and _instance(running)["loopback"] is True
        assert running.run("deny-host-port", "1234").returncode == 0
        assert self._restarts(running) == 2 and _instance(running)["loopback"] is False
        assert running.state()["vm"]["host_env"]["HOST_LOOPBACK_ALLOW"] == ""
        assert "HOST_PORTS=none\n" in _state_file(running)

    def test_a_stopped_stack_stays_stopped_across_the_restart(self, running):
        running.set(vm={**running.state()["vm"], "stack_up": False})
        assert running.run("allow-host-port", "11434").returncode == 0
        assert running.state()["vm"]["stack_up"] is False

    def test_a_refused_edit_fails_the_verb_and_a_rerun_goes_on(self, running):
        running.set(network_edit_rc=1)
        result = running.run("allow-host-port", "11434")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "`istota-stack allow-host-port 11434` again" in result.stderr
        assert _instance(running)["status"] == "Running"
        assert running.state()["vm"]["stack_up"] is True
        running.set(network_edit_rc=0)
        assert running.run("allow-host-port", "11434").returncode == 0
        assert _instance(running)["loopback"] is True

    def test_a_refused_edit_does_not_fail_a_stop(self, running):
        _older_vm(running, "Running")
        running.set(network_edit_rc=1)
        result = running.run("stop")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: Lima did not take istota's network settings" in result.stdout

    def test_a_stopped_vm_is_told_to_start_first(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"})
        result = running.run("allow-host-port", "11434")
        assert result.returncode == 1 and "istota-stack start" in result.stderr

    def test_an_older_lima_still_runs_a_made_vm(self, running):
        _older_vm(running, "Running", allow="11434")
        running.set(version="2.2.1")
        stopped = running.run("stop")
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert "limactl 2.2.1 cannot close this Mac's localhost" in stopped.stdout
        assert running.run("start").returncode == 0
        assert running.run("allow-host-port", "1234").returncode == 0
        assert running.state()["vm"]["host_env"]["HOST_LOOPBACK_ALLOW"] == "11434 1234"
        assert self._edits(running) == []

    def test_a_vm_that_does_not_answer_still_stops(self, running):
        _older_vm(running, "Running", allow="11434")
        running.set(host_env_sleep=30)
        result = running.run("stop", ISTOTA_STOP_TIMEOUT="1")
        assert result.returncode == 0, result.stderr
        assert _instance(running)["status"] == "Stopped"
        assert _instance(running)["loopback"] is True

    @pytest.mark.parametrize("args", [("status",), ("start",), ("update", "v1.3.0")])
    def test_a_running_older_vm_is_named(self, running, args):
        _older_vm(running, "Running")
        assert "takes new network settings at its next stop" in running.run(*args).stdout
        assert running.run("stop").returncode == 0
        assert running.run("start").returncode == 0
        assert "network settings" not in running.run("status").stdout

    def test_a_new_vm_starts_with_no_port_allowed(self, running):
        assert running.run("allow-host-port", "11434").returncode == 0
        assert running.run("destroy", "--force", stdin="istota\n").returncode == 0
        assert _create(running).returncode == 0
        assert "HOST_PORTS=none\n" in _state_file(running)
        assert _instance(running)["loopback"] is False


class TestSetPort:
    """#970: `set-port N` moves an install to another web port, in each place
    the port lives: Lima's forward, host.env, the setup's hostname and nginx's
    publish, and the Mac's state."""

    # Never `setup --force`, which writes config.toml anew (#1363).
    SETUP = ["setup", "--forwarded-port", "8282"]

    @pytest.fixture
    def running(self, mac):
        _created(mac, "--port", "8181")
        mac.set(vm={**mac.state()["vm"], "publish": "127.0.0.1:8181:80"})
        mac.calls_path.unlink()
        return mac

    def test_a_running_vm_is_moved_and_running_again(self, running):
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.calls("limactl")
        stack = [["shell", "--workdir", "/", "istota", "sudo", "istota-stack", *c] for c in
                 (self.SETUP, ["down"])]
        edit = next(c for c in calls if c[:1] == ["edit"])
        assert calls.index(stack[0]) < calls.index(stack[1])
        assert calls.index(stack[1]) < calls.index(["stop", "istota"]) < calls.index(edit)
        assert calls.index(edit) < calls.index(["start", "--tty=false", "istota"])
        assert "--tty=false" in edit and edit[-1] == "istota"
        expression = edit[edit.index("--set") + 1]
        assert expression == ".portForwards[0].guestPort = 8282 | .portForwards[0].hostPort = 8282"
        assert "PORT=8282\n" in _state_file(running)
        assert running.state()["instance"]["status"] == "Running"
        assert "http://127.0.0.1:8282/istota" in result.stdout

    def test_a_stopped_vm_is_moved_and_stopped_again(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"})
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.calls("limactl")
        edit = next(i for i, c in enumerate(calls) if c[:1] == ["edit"])
        start = calls.index(["start", "--tty=false", "istota"])
        setup = calls.index(["shell", "--workdir", "/", "istota", "sudo", "istota-stack", *self.SETUP])
        down = calls.index(["shell", "--workdir", "/", "istota", "sudo", "istota-stack", "down"])
        # The unit starts the stack at boot; it is taken down before the setup.
        assert start < down < setup < calls.index(["stop", "istota"]) < edit
        assert "PORT=8282\n" in _state_file(running)
        assert running.state()["instance"]["status"] == "Stopped"

    def test_a_stopped_vm_is_stopped_again_when_a_step_fails(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"}, setup_rc=3)
        result = running.run("set-port", "8282")
        assert result.returncode == 3, result.stdout + result.stderr
        assert running.state()["instance"]["status"] == "Stopped"
        assert "set-port 8282" in result.stderr

    @pytest.mark.parametrize("status", ["Running", "Stopped"])
    def test_a_release_that_would_reset_settings_is_refused(self, running, status):
        """A VM on a release without `setup --forwarded-port` could only move
        by `setup --force`; the port stays where it is instead."""
        running.set(old_release=True, instance={"name": "istota", "status": status})
        before = running.state()["vm"]["host_env"]
        result = running.run("set-port", "8282")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "update" in result.stderr and "Nothing was changed" in result.stderr
        assert "goes on from where this stopped" not in result.stderr
        # The Mac app shows the last line of the output.
        assert "Update Istota first" in result.stderr.splitlines()[-1]
        assert not any(c[:1] == ["setup"] for c in running.stack_calls())
        assert running.state()["vm"]["host_env"] == before
        assert not any(c[:1] == ["edit"] for c in running.calls("limactl"))
        assert "PORT=8181\n" in _state_file(running)
        assert running.state()["instance"]["status"] == status

    def test_a_stopped_vm_whose_forward_does_not_move_is_finished_by_a_re_run(self, running):
        running.set(instance={"name": "istota", "status": "Stopped"}, edit_rc=1)
        assert running.run("set-port", "8282").returncode == 1
        assert running.state()["instance"]["status"] == "Stopped"
        assert "PORT=8181\n" in _state_file(running)
        running.set(edit_rc=0)
        assert running.run("set-port", "8282").returncode == 0
        assert "PORT=8282\n" in _state_file(running)
        assert running.state()["instance"]["status"] == "Stopped"

    def test_a_taken_port_is_refused_and_nothing_changes(self, running):
        running.set(port_holders={"8282": "ollama"})
        result = running.run("set-port", "8282")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "ollama" in result.stderr
        assert running.stack_calls() == []
        assert not any(c[:1] in (["edit"], ["stop"]) for c in running.calls("limactl"))
        assert "PORT=8181\n" in _state_file(running)

    def test_a_running_vm_stopped_for_the_edit_is_started_again_when_it_fails(self, running):
        running.set(edit_rc=1)
        result = running.run("set-port", "8282")
        assert result.returncode == 1, result.stdout + result.stderr
        assert running.state()["instance"]["status"] == "Running"
        assert "PORT=8181\n" in _state_file(running)
        running.set(edit_rc=0)
        assert running.run("set-port", "8282").returncode == 0
        assert running.state()["instance"]["status"] == "Running"
        assert "PORT=8282\n" in _state_file(running)

    @pytest.mark.parametrize("port", ["6080", "9223"])
    def test_a_browser_port_inside_the_vm_is_refused(self, running, port):
        result = running.run("set-port", port)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "browser" in result.stderr
        assert running.calls("limactl") == []

    @pytest.mark.parametrize("args", [["80"], ["65536"], ["8o80"], ["08080"], [""], [], ["8282", "8383"]])
    def test_a_port_that_is_not_one_is_a_usage_error(self, running, args):
        result = running.run("set-port", *args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert running.calls("limactl") == []

    def test_without_a_vm_it_says_to_create_one(self, mac):
        result = mac.run("set-port", "8282")
        assert result.returncode == 1
        assert "istota-stack create" in result.stderr

    def test_a_failed_setup_leaves_the_forward_and_the_state_alone(self, running):
        """The state's PORT is written once Lima's forward is, so a run that
        stops earlier is redone by running it again."""
        running.set(setup_rc=2)
        result = running.run("set-port", "8282")
        assert result.returncode == 2, result.stdout + result.stderr
        assert not any(c[:1] == ["edit"] for c in running.calls("limactl"))
        assert "PORT=8181\n" in _state_file(running)
        running.set(setup_rc=0)
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PORT=8282\n" in _state_file(running)
        assert running.state()["instance"]["status"] == "Running"

    def test_a_vm_already_on_the_port_is_not_restarted(self, running):
        result = running.run("set-port", "8181")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] in (["edit"], ["stop"], ["start"]) for c in running.calls("limactl"))
        assert not any(c[:1] == ["setup"] for c in running.stack_calls())
        assert "already" in result.stdout

    def test_a_run_that_stopped_after_the_forward_finishes_the_setup(self, running):
        """Lima forwards 8282 and the state says so, but nginx still publishes
        on 8181: only the setup is redone, and the containers restarted on it,
        since daemon and web read the hostname at start."""
        state = _state_file(running).replace("PORT=8181\n", "PORT=8282\n")
        (running.home / ".config" / "istota-stack" / "istota.env").write_text(state)
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.stack_calls()
        assert calls.index(self.SETUP) < calls.index(["down"]) < calls.index(["up"])
        assert running.state()["vm"]["stack_up"] is True
        assert not any(c[:1] in (["edit"], ["stop"]) for c in running.calls("limactl"))

    def test_a_vm_not_set_up_has_no_setup_to_redo(self, running):
        running.set(vm={**running.state()["vm"], "config": False, "publish": ""})
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["setup"] for c in running.stack_calls())
        assert ["host-env", "LOCAL_FORWARD_PORT=8282"] in running.stack_calls()
        assert "PORT=8282\n" in _state_file(running)

    def test_a_stack_started_by_hand_is_started_again_after_the_restart(self, running):
        """A disabled unit (restore --no-start, then `up`) does not start the
        stack at boot."""
        running.set(unit_enabled=False)
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.stack_calls()
        assert ["up"] in calls[calls.index(["down"]) + 1:]
        assert running.state()["vm"]["stack_up"] is True

    def test_a_stack_that_was_down_is_down_again(self, running):
        """A forwarded `down` leaves the oneshot unit active and enabled, and
        the boot starts the stack; it is taken down again."""
        running.set(vm={**running.state()["vm"], "stack_up": False})
        result = running.run("set-port", "8282")
        assert result.returncode == 0, result.stdout + result.stderr
        assert running.state()["vm"]["stack_up"] is False
        assert running.state()["instance"]["status"] == "Running"
        assert ["up"] not in running.stack_calls()

    def test_the_usage_names_it(self, mac):
        assert "istota-stack set-port N" in mac.run("--help").stdout


def _vm_probe_text() -> str:
    text = MAC_CLI.read_text()
    start = text.index("VM_PROBE='") + len("VM_PROBE='")
    return text[start:text.index("'\n", start)]


class TestTheProbe:
    """VM_PROBE is shell text run in the VM; here it runs against a stand-in
    for /srv/app/istota."""

    def test_it_reports_the_host_port_nginx_publishes_on(self, tmp_path):
        stack = tmp_path / "stack"
        (stack / "config").mkdir(parents=True)
        (stack / ".env").write_text(
            "ISTOTA_TAG=v1.2.0\nNGINX_PUBLISH=127.0.0.1:8080:80\nNGINX_PUBLISH_TLS=\n"
            "NGINX_PUBLISH=127.0.0.1:8181:80\n"
        )
        probe = _vm_probe_text().replace("s=/srv/app/istota", f"s={stack}")
        result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert "tag=v1.2.0" in lines
        assert "publish=127.0.0.1:8181:80" in lines

    @pytest.mark.parametrize("known", [True, False])
    def test_it_says_whether_the_release_moves_the_port_alone(self, tmp_path, known):
        cli = tmp_path / "src" / "src" / "istota" / "cli.py"
        cli.parent.mkdir(parents=True)
        text = (REPO / "src" / "istota" / "cli.py").read_text()
        cli.write_text(text if known else text.replace("--forwarded-port", "--gone"))
        probe = _vm_probe_text().replace("s=/srv/app/istota", f"s={tmp_path}")
        result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, timeout=30)
        assert f"moves_port={int(known)}" in result.stdout.splitlines()

    def test_no_env_reports_an_empty_publish(self, tmp_path):
        probe = _vm_probe_text().replace("s=/srv/app/istota", f"s={tmp_path}")
        result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, timeout=30)
        assert "publish=" in result.stdout.splitlines()
        assert "key=" in result.stdout.splitlines()

    def test_it_reports_the_release_key_host_env_names(self, tmp_path):
        """The last line wins, as the Lima template and install.sh read it."""
        (tmp_path / "host.env").write_text(
            f"RELEASE_SIGNING_KEY={PROJECT_KEY}\nINGRESS=local\nRELEASE_SIGNING_KEY={SIGNING_KEY}\n")
        probe = _vm_probe_text().replace("s=/srv/app/istota", f"s={tmp_path}")
        result = subprocess.run(["sh", "-c", probe], capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert f"key={SIGNING_KEY}" in result.stdout.splitlines()


def _run_in_terminal(mac: Mac, *args: str, timeout: float = 60, typed: str = "", **extra_env: str) -> tuple[int, str]:
    """The script with a terminal on stdin and stdout, as a person runs it."""
    import threading

    master, slave = os.openpty()
    proc = subprocess.Popen(
        [BASH, str(MAC_CLI), *args], stdin=slave, stdout=slave, stderr=slave,
        env={**mac.env, **extra_env},
    )
    os.close(slave)
    if typed:
        os.write(master, typed.encode())
    chunks: list[bytes] = []

    def read() -> None:
        while True:
            try:
                data = os.read(master, 4096)
            except OSError:
                return
            if not data:
                return
            chunks.append(data)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        rc = proc.wait(timeout=timeout)
    finally:
        if proc.poll() is None:
            proc.kill()
    reader.join(10)
    # Closing the terminal now would wait for whatever still has it open.
    assert not reader.is_alive(), "a process the script left behind still holds the terminal"
    os.close(master)
    return rc, b"".join(chunks).decode(errors="replace")


SETUP_URL = "http://127.0.0.1:8181/istota/setup#code=ABCDE-FGHJK-MNPQR-STVWX"
SETUP_STATE_URL = "http://127.0.0.1:8181/istota/api/setup/state"


class TestTheSetupVerb:
    """The Mac's `setup`: the forwarded port written first, then the VM's
    setup, and with --web the browser opened on the page once it answers."""

    @pytest.fixture
    def running(self, mac):
        _created(mac, "--port", "8181")
        mac.calls_path.unlink()
        mac.set(setup_url_port=8181)
        return mac

    def _old_port(self, mac: Mac) -> None:
        vm = mac.state()["vm"]
        mac.set(vm={**vm, "host_env": {**vm.get("host_env", {}), "LOCAL_FORWARD_PORT": "8080"}})

    def test_web_force_runs_the_vms_local_web_setup(self, running):
        result = running.run("setup", "--web", "--force")
        assert result.returncode == 0, result.stdout + result.stderr
        setups = [c for c in running.stack_calls() if c[:1] == ["setup"]]
        assert setups == [["setup", "--web", "--local", "--force"]]
        assert SETUP_URL in result.stdout

    def test_a_local_given_by_hand_is_passed_once(self, running):
        assert running.run("setup", "--web", "--local", "--force").returncode == 0
        setups = [c for c in running.stack_calls() if c[:1] == ["setup"]]
        assert setups == [["setup", "--web", "--local", "--force"]]

    def test_the_forwarded_port_is_written_first_when_it_differs(self, running):
        self._old_port(running)
        result = running.run("setup", "--web", "--force")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.stack_calls()
        write = calls.index(["host-env", "LOCAL_FORWARD_PORT=8181"])
        assert write < calls.index(["setup", "--web", "--local", "--force"])
        assert running.state()["vm"]["host_env"]["LOCAL_FORWARD_PORT"] == "8181"

    def test_a_port_already_right_is_only_read(self, running):
        """A write takes the stack lock and would wait behind a running setup."""
        assert running.run("setup", "--web", "--force").returncode == 0
        calls = running.stack_calls()
        assert ["host-env", "LOCAL_FORWARD_PORT"] in calls
        assert not any(c[:1] == ["host-env"] and "=" in c[-1] for c in calls)

    def test_the_terminal_setup_writes_the_port_then_forwards(self, running):
        self._old_port(running)
        result = running.run("setup", "--force")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = running.stack_calls()
        assert calls.index(["host-env", "LOCAL_FORWARD_PORT=8181"]) < calls.index(["setup", "--force"])
        assert running.calls("curl") == []

    def test_the_vms_status_comes_back(self, running):
        running.set(setup_web_rc=3)
        result = running.run("setup", "--web", "--force")
        assert result.returncode == 3

    def test_no_vm_is_refused_before_anything(self, mac):
        result = mac.run("setup", "--web")
        assert result.returncode == 1
        assert "istota-stack create" in result.stderr
        assert mac.stack_calls() == []

    def test_it_opens_the_page_only_once_it_answers_locked(self, running):
        """A code minted while the old stack still held the port would open
        the running app, which answers `configured`; the page is opened when
        the setup server itself answers, and not before."""
        running.set(page_states=["", "configured", "locked"], setup_web_sleep=20, finish_on_open=True)
        rc, output = _run_in_terminal(running, "setup", "--web", "--force")
        assert rc == 0, output
        assert running.calls("open") == [[SETUP_URL]]
        order = [c["cmd"] for c in running.all_calls() if c["cmd"] in ("curl", "open")]
        assert order == ["curl", "curl", "curl", "open"]
        assert all(SETUP_STATE_URL in argv for argv in running.calls("curl"))

    def test_without_a_terminal_nothing_is_opened(self, running):
        running.set(page_states=["locked"], setup_web_sleep=3)
        result = running.run("setup", "--web", "--force")
        assert result.returncode == 0, result.stderr
        assert running.calls("open") == []
        assert SETUP_URL in result.stdout

    def test_it_stops_waiting_for_the_page(self, running):
        running.set(page_states=["configured"], setup_web_sleep=4)
        rc, output = _run_in_terminal(running, "setup", "--web", "--force", ISTOTA_SETUP_PAGE_WAIT="1")
        assert rc == 0, output
        assert running.calls("open") == []
        assert "did not answer" in output
        assert SETUP_URL in output

    def test_nothing_is_left_behind(self, running):
        running.set(page_states=["locked"], setup_web_sleep=20, finish_on_open=True)
        rc, output = _run_in_terminal(running, "setup", "--web", "--force")
        assert rc == 0, output
        assert list(running.root.glob("istota-setup.*")) == []

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
    def test_a_signal_cancels_the_vms_setup(self, running, sig):
        """Where a signal does not cross limactl, `setup-cancel` ends the VM's
        run, whose abort branch puts the old setup back; its status comes back."""
        running.set(setup_web_sleep=30, cancel_rc=1, cancel_reply_sleep=0.3)
        proc = subprocess.Popen(
            [BASH, str(MAC_CLI), "setup", "--web", "--force"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=running.env,
        )
        deadline = time.time() + 20
        while not any(c[:2] == ["setup", "--web"] for c in running.stack_calls()):
            assert time.time() < deadline, "the VM's setup never started"
            time.sleep(0.05)
        time.sleep(0.3)
        started = time.time()
        proc.send_signal(sig)
        stdout, stderr = proc.communicate(timeout=20)
        assert time.time() - started < 10
        assert proc.returncode == 1, stdout + stderr
        assert ["setup-cancel"] in running.stack_calls()
        assert running.state().get("cancelled") is True


class TestDestroy:
    @pytest.fixture
    def made(self, mac):
        _created(mac)
        mac.calls_path.unlink()
        return mac

    def test_without_a_key_copy_it_refuses(self, made):
        made.set(keychain={})
        result = made.run("destroy", stdin="istota\n")
        assert result.returncode == 78, result.stderr
        assert "cannot be decrypted without this key" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))

    def test_a_keychain_key_that_is_not_this_vms_is_refused(self, made):
        made.set(keychain={"istota.local/secret-key-istota": "ab" * 32})
        result = made.run("destroy", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "cannot be decrypted without this key" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        assert KEY not in result.stdout + result.stderr
        assert "ab" * 32 not in result.stdout + result.stderr
        for call in made.all_calls():
            assert not any(KEY in arg or "ab" * 32 in arg for arg in call["argv"]), call

    def test_force_deletes_with_a_key_that_is_not_this_vms(self, made):
        made.set(keychain={"istota.local/secret-key-istota": "ab" * 32})
        result = made.run("destroy", "--force", stdin="istota\n")
        assert result.returncode == 0, result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")

    def test_a_vm_key_that_cannot_be_read_is_refused(self, made):
        """A running VM whose stack is down: nothing says the Keychain's key
        is this VM's, so the delete waits for the stack or --force."""
        made.set(key_rc=1)
        result = made.run("destroy", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))

    def test_a_stopped_vm_is_checked_for_the_item_alone(self, made):
        made.set(instance={"name": "istota", "status": "Stopped"})
        result = made.run("destroy", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")
        assert not any(c[:1] == ["shell"] for c in made.calls("limactl"))

    def test_force_deletes_without_a_key_copy(self, made):
        made.set(keychain={})
        result = made.run("destroy", "--force", stdin="istota\n")
        assert result.returncode == 0, result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")

    def test_the_name_has_to_be_typed(self, made):
        result = made.run("destroy", stdin="yes\n")
        assert result.returncode != 0
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))

    def test_it_deletes_the_vm_and_leaves_the_folder_and_the_key(self, made):
        result = made.run("destroy", stdin="istota\n")
        assert result.returncode == 0, result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert "Keychain" in result.stdout


class TestDestroyPurge:
    @pytest.fixture
    def made(self, mac):
        _created(mac)
        mac.calls_path.unlink()
        # What Lima leaves for the VM being purged: its own lima.yaml names
        # the folder, and the purge must not count it as another owner.
        self.lima_yaml(mac.home / ".lima" / "istota", mac.home / "Istota")
        return mac

    @staticmethod
    def state_file(mac: Mac, instance: str = "istota") -> Path:
        return mac.home / ".config" / "istota-stack" / f"{instance}.env"

    @staticmethod
    def lima_yaml(instance_dir: Path, workspace: Path) -> Path:
        yaml = instance_dir / "lima.yaml"
        yaml.parent.mkdir(parents=True, exist_ok=True)
        yaml.write_text(
            "param:\n"
            "  ISTOTA_TAG: \"v1.2.0\"\n"
            f"  WORKSPACE: \"{_resolved(workspace)}\"\n"
            "mounts:\n"
            "- location: \"{{.Param.WORKSPACE}}\"\n"
        )
        return yaml

    def test_it_removes_the_vm_the_folder_the_key_and_the_state(self, made):
        (made.home / "Istota" / "Users" / "alice").mkdir(parents=True)
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")
        assert not (made.home / "Istota").exists()
        assert made.state()["keychain"] == {}
        assert not self.state_file(made).exists()
        prompt = result.stderr
        assert _resolved(made.home) + "/Istota" in prompt
        assert "secret-key-istota" in prompt
        assert str(self.state_file(made)) in prompt

    def test_a_folder_without_the_marker_is_kept(self, made):
        """The guard that holds the folder: the marker create wrote. Without
        it the folder may be something else, so the rest goes and it stays."""
        (made.home / "Istota" / ".istota-workspace").unlink()
        (made.home / "Istota" / "notes.txt").write_text("mine")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / "notes.txt").read_text() == "mine"
        assert not self.state_file(made).exists()
        assert "kept" in result.stdout + result.stderr

    def test_a_kept_folder_keeps_the_key_its_backups_need(self, made):
        (made.home / "Istota" / ".istota-workspace").unlink()
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert "Keychain" in result.stdout

    def test_a_folder_an_old_location_state_file_records_is_kept(self, made):
        """The first releases kept state in ~/.config/istota/, which
        state_source still reads for an instance not yet moved."""
        old = made.home / ".config" / "istota" / "other.env"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text(f"WORKSPACE={_resolved(made.home / 'Istota')}\nPORT=8181\n")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert "other" in result.stdout + result.stderr

    def test_an_old_location_state_file_is_named_and_left(self, made):
        old = made.home / ".config" / "istota" / "istota.env"
        old.parent.mkdir(parents=True, exist_ok=True)
        self.state_file(made).rename(old)
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert old.exists()
        assert str(old) in result.stderr
        assert not (made.home / "Istota").exists()

    def test_the_name_has_to_be_typed_even_with_force(self, made):
        result = made.run("destroy", "--force", "--purge", stdin="yes\n")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Type istota to go on" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert self.state_file(made).exists()

    def test_after_a_plain_destroy_it_removes_the_leftovers(self, made):
        assert made.run("destroy", stdin="istota\n").returncode == 0
        made.calls_path.unlink()
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        assert not (made.home / "Istota").exists()
        assert made.state()["keychain"] == {}
        assert not self.state_file(made).exists()

    def test_with_nothing_left_it_says_so(self, mac):
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 1
        assert "nothing" in result.stderr

    def test_an_instance_with_no_recorded_folder_deletes_no_folder(self, made):
        """`~/Istota` is only the default: an instance whose state names no
        folder must not take it. The state of the instance that made it is
        gone too, as after a plain destroy and a hand cleanup, so nothing
        else stands between the purge and that folder's backups."""
        self.state_file(made).unlink()
        keychain = made.state()["keychain"]
        made.set(keychain={**keychain, "istota.local/secret-key-other": "cd" * 32})
        result = made.run("destroy", "--purge", stdin="other\n", ISTOTA_LIMA_INSTANCE="other")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}

    def test_a_folder_another_instance_records_is_kept(self, made):
        other = self.state_file(made, "other")
        other.write_text(f"WORKSPACE={_resolved(made.home / 'Istota')}\n")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert "other" in result.stdout + result.stderr

    @staticmethod
    def app_dir(mac: Mac) -> Path:
        return mac.home / "Library" / "Application Support" / "Istota"

    def test_a_folder_the_mac_app_records_is_kept(self, made):
        """ISSUE-975: after a move into the app, the app's state names the
        same folder and its VM the same Keychain item. The command-line
        install's purge must keep both."""
        app_state = self.app_dir(made) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(f"WORKSPACE={_resolved(made.home / 'Istota')}\nPORT=8080\n")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert str(app_state) in result.stderr
        assert not self.state_file(made).exists()

    def test_a_folder_the_mac_apps_vm_mounts_is_kept(self, made):
        """The app's Lima directory is the other record: a VM whose state
        file is gone still mounts the folder it was made with."""
        yaml = self.lima_yaml(self.app_dir(made) / "lima" / "istota", made.home / "Istota")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert str(yaml.parent.parent) in result.stderr

    def test_the_keychain_item_another_lima_instance_shares_is_kept(self, made):
        """An app VM with its state file gone still holds this key, whatever
        folder it mounts: the folder may go, the item stays."""
        elsewhere = made.home / "Elsewhere"
        elsewhere.mkdir()
        self.lima_yaml(self.app_dir(made) / "lima" / "istota", elsewhere)
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (made.home / "Istota").exists()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert str(self.app_dir(made) / "lima") in result.stderr

    def test_a_legacy_command_line_state_file_is_seen_from_the_app(self, made):
        """A command-line install whose state is still in ~/.config/istota/
        is another owner to the app's purge too."""
        app = self.app_dir(made)
        (app / "lima").mkdir(parents=True)
        app_state = app / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(self.state_file(made).read_text())
        legacy = made.home / ".config" / "istota" / "istota.env"
        legacy.parent.mkdir(parents=True)
        legacy.write_text(f"WORKSPACE={_resolved(made.home / 'Istota')}\nPORT=8080\n")
        self.state_file(made).unlink()
        (made.home / ".lima" / "istota" / "lima.yaml").unlink()
        result = made.run("destroy", "--purge", stdin="istota\n",
                          XDG_CONFIG_HOME=str(app / "config"), LIMA_HOME=str(app / "lima"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert str(legacy) in result.stderr

    def test_no_keychain_item_is_not_reported_as_kept(self, made):
        made.set(keychain={})
        elsewhere = made.home / "Elsewhere"
        elsewhere.mkdir()
        app_state = self.app_dir(made) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(f"WORKSPACE={_resolved(elsewhere)}\n")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "keeps the master key" not in result.stderr
        assert "kept the Keychain key" not in result.stdout + result.stderr

    def test_the_keychain_item_another_install_shares_is_kept(self, made):
        """The Keychain item is named by the instance alone, so an install of
        the same name elsewhere uses this key whatever folder it has."""
        elsewhere = made.home / "Elsewhere"
        elsewhere.mkdir()
        app_state = self.app_dir(made) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(f"WORKSPACE={_resolved(elsewhere)}\n")
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (made.home / "Istota").exists()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert "secret-key-istota" in result.stderr
        assert str(app_state) in result.stderr

    def test_the_apps_purge_keeps_what_the_command_line_install_uses(self, made):
        """The other direction: the app runs this script with its own
        XDG_CONFIG_HOME and LIMA_HOME, and the command-line install's state
        in ~/.config/istota-stack is then the other owner."""
        app = self.app_dir(made)
        (app / "lima").mkdir(parents=True)
        app_state = app / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(self.state_file(made).read_text())
        # Only the state here: the command-line VM is gone.
        (made.home / ".lima" / "istota" / "lima.yaml").unlink()
        (made.home / ".lima" / "istota").rmdir()
        result = made.run("destroy", "--purge", stdin="istota\n",
                          XDG_CONFIG_HOME=str(app / "config"), LIMA_HOME=str(app / "lima"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert not app_state.exists()
        assert self.state_file(made).exists()
        assert str(self.state_file(made)) in result.stderr

    def test_the_apps_purge_keeps_what_the_command_line_vm_mounts(self, made):
        app = self.app_dir(made)
        (app / "lima").mkdir(parents=True)
        app_state = app / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(self.state_file(made).read_text())
        # Only the VM here: its state file was removed by hand.
        self.state_file(made).unlink()
        result = made.run("destroy", "--purge", stdin="istota\n",
                          XDG_CONFIG_HOME=str(app / "config"), LIMA_HOME=str(app / "lima"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert str(made.home / ".lima") in result.stderr

    @pytest.mark.requires_dac
    def test_an_unreadable_lima_yaml_keeps_the_folder(self, made):
        yaml = self.app_dir(made) / "lima" / "istota" / "lima.yaml"
        yaml.parent.mkdir(parents=True)
        yaml.write_text("param:\n  WORKSPACE: \"/nowhere\"\n")
        yaml.chmod(0)
        try:
            result = made.run("destroy", "--purge", stdin="istota\n")
        finally:
            yaml.chmod(0o600)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / ".istota-workspace").is_file()
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}

    def test_a_linked_folder_is_not_followed(self, made):
        real = made.home / "Elsewhere"
        real.mkdir()
        (real / ".istota-workspace").touch()
        (real / "notes.txt").write_text("mine")
        link = made.home / "Linked"
        link.symlink_to(real)
        text = self.state_file(made).read_text()
        workspace = _resolved(made.home / "Istota")
        assert f"WORKSPACE={workspace}" in text
        self.state_file(made).write_text(text.replace(f"WORKSPACE={workspace}", f"WORKSPACE={link}"))
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (real / "notes.txt").read_text() == "mine"
        assert (real / ".istota-workspace").is_file()

    @pytest.mark.parametrize("recorded", ["{link}/", "{link}/Inner"])
    def test_a_path_through_a_link_is_not_followed(self, made, recorded):
        """A trailing slash makes `[ -L ]` follow the link, and a link in a
        parent is never a link at the leaf: only the resolved path counts."""
        real = made.home / "Elsewhere"
        (real / "Inner").mkdir(parents=True)
        for folder in (real, real / "Inner"):
            (folder / ".istota-workspace").touch()
            (folder / "notes.txt").write_text("mine")
        link = made.home / "Linked"
        link.symlink_to(real)
        text = self.state_file(made).read_text()
        workspace = _resolved(made.home / "Istota")
        self.state_file(made).write_text(
            text.replace(f"WORKSPACE={workspace}", "WORKSPACE=" + recorded.format(link=link)))
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (real / "notes.txt").read_text() == "mine"
        assert (real / "Inner" / "notes.txt").read_text() == "mine"

    def test_a_keychain_key_that_is_not_this_vms_is_left(self, made):
        """A VM from before the state recorded an item, whose `create` stopped
        at an earlier VM's key: that key is not the purge's to delete."""
        keychain = {"istota.local/secret-key-istota": "ab" * 32}
        made.set(keychain=keychain)
        result = made.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.state()["keychain"] == keychain
        assert "secret-key-istota" in result.stderr
        assert not (made.home / "Istota").exists()


class TestDestroyPurgeOfAKeptFolder:
    """#1364: a folder --purge keeps keeps its backups, so the VM that may hold
    the only copy of their key goes under `destroy`'s own check."""

    OTHER_KEY = "ab" * 32

    @pytest.fixture(params=["no marker", "through a link", "used by another VM"])
    def kept(self, mac, request) -> Mac:
        _created(mac)
        mac.calls_path.unlink()
        folder = mac.home / "Istota"
        state = TestDestroyPurge.state_file(mac)
        if request.param == "no marker":
            (folder / ".istota-workspace").unlink()
        elif request.param == "through a link":
            link = mac.home / "Linked"
            link.symlink_to(folder)
            state.write_text(state.read_text().replace(f"WORKSPACE={_resolved(folder)}", f"WORKSPACE={link}"))
            assert str(link) in state.read_text()
        else:
            TestDestroyPurge.lima_yaml(mac.home / ".lima" / "other", folder)
        (folder / "notes.txt").write_text("mine")
        return mac

    @staticmethod
    def _nothing_went(mac: Mac, keychain: dict) -> None:
        assert not any(c[:1] == ["delete"] for c in mac.calls("limactl"))
        assert not any(c[:1] == ["delete-generic-password"] for c in mac.calls("security"))
        assert mac.state()["keychain"] == keychain
        assert (mac.home / "Istota" / "notes.txt").read_text() == "mine"
        assert TestDestroyPurge.state_file(mac).exists()

    def test_without_a_key_copy_it_refuses(self, kept):
        kept.set(keychain={})
        result = kept.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "cannot be decrypted without this key" in result.stderr and "--force" in result.stderr
        assert "Type istota" not in result.stderr
        self._nothing_went(kept, {})

    def test_with_another_vms_key_it_refuses(self, kept):
        keychain = {"istota.local/secret-key-istota": self.OTHER_KEY}
        kept.set(keychain=keychain)
        result = kept.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert KEY not in result.stdout + result.stderr and self.OTHER_KEY not in result.stdout + result.stderr
        self._nothing_went(kept, keychain)

    def test_with_a_vm_key_it_cannot_read_it_refuses(self, kept):
        kept.set(key_rc=1)
        result = kept.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        self._nothing_went(kept, {"istota.local/secret-key-istota": KEY})

    def test_force_goes_on_and_does_not_claim_a_key(self, kept):
        kept.set(keychain={})
        result = kept.run("destroy", "--purge", "--force", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in kept.calls("limactl")
        assert (kept.home / "Istota" / "notes.txt").read_text() == "mine"
        assert "WARNING" in result.stderr and "cannot be decrypted without this key" in result.stderr
        assert "the Keychain key its backups need" not in result.stderr
        assert "Keychain key" not in result.stdout

    def test_force_keeps_a_key_that_is_not_this_vms(self, kept):
        keychain = {"istota.local/secret-key-istota": self.OTHER_KEY}
        kept.set(keychain=keychain)
        result = kept.run("destroy", "--purge", "--force", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert kept.state()["keychain"] == keychain
        assert "WARNING" in result.stderr
        assert "the Keychain key its backups need" not in result.stderr

    @pytest.mark.parametrize("lost", ["moved", "not recorded"])
    def test_a_folder_that_is_not_found_keeps_the_key(self, mac, lost):
        """The VM's folder is moved, on a disk that is not mounted, or no
        longer in the state: its backups still need the key."""
        _created(mac)
        folder = mac.home / "Istota"
        TestDestroyPurge.lima_yaml(mac.home / ".lima" / "istota", folder)
        if lost == "moved":
            folder.rename(mac.home / "Unplugged")
        else:
            TestDestroyPurge.state_file(mac).unlink()
        keychain = {"istota.local/secret-key-istota": KEY}
        mac.set(keychain={})
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] == ["delete"] for c in mac.calls("limactl"))
        mac.set(keychain=keychain)
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == keychain
        assert str(folder.name) in result.stderr and "Keychain key" in result.stderr
        assert (folder if lost == "not recorded" else mac.home / "Unplugged").is_dir()

    def test_with_the_vm_gone_the_leftovers_still_go(self, kept):
        """No VM holds a key any more, so there is nothing left to protect."""
        kept.set(instance=None, keychain={})
        result = kept.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not TestDestroyPurge.state_file(kept).exists()
        assert "Keychain key" not in result.stdout + result.stderr


BACKUP_DATE = "2026-10-10"


def _back_up(mac: Mac, date: str = BACKUP_DATE, name: str = "Istota") -> Path:
    """What db_backup leaves in the folder: a config copy and a framework snapshot."""
    folder = mac.home / name
    copy = folder / "Backups" / "config" / date
    copy.mkdir(parents=True)
    (copy / "config.toml").write_text("bot_name = 'Istota'\n")
    (copy / "admins").write_text("alice\n")
    snapshot = folder / "Backups" / "db" / "snapshots" / date / "framework"
    snapshot.mkdir(parents=True)
    (snapshot / "istota.db").write_bytes(b"SQLite format 3\x00")
    return folder


def _back_up_stack_env(mac: Mac, port: str, date: str = BACKUP_DATE) -> None:
    """The .env copy copy_stack_env_out leaves beside the config copy, which
    the VM's restore installs as the new VM's .env."""
    copy = mac.home / "Istota" / "Backups" / "config" / date
    copy.mkdir(parents=True, exist_ok=True)
    (copy / "stack.env").write_text(f"ISTOTA_TAG=v1.2.0\nNGINX_PUBLISH=127.0.0.1:{port}:80\n")


class TestCreateWithoutSetup:
    def test_no_setup_leaves_the_stack_unconfigured_and_stopped(self, mac):
        result = _create(mac, "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        verbs = [c[0] for c in mac.stack_calls()]
        assert verbs == ["host-env", "host-env", "update"]
        vm = mac.vm_calls()
        assert ["/srv/app/istota/src/host/provision.sh"] in vm
        assert ["systemctl", "enable", "--now", "istota-stack"] not in vm
        assert "keychain" not in mac.state()

    def test_the_signing_key_is_kept_for_a_rerun(self, mac):
        _created(mac)
        mac.set(instance=None)
        mac.calls_path.unlink()
        result = mac.run("create")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={SIGNING_KEY}" in _limactl_create(mac)


class TestRestore:
    """A new VM from the folder's backups and the Keychain's copy of the key.
    Everything that can refuse is asked before the old VM is deleted."""

    @pytest.fixture
    def made(self, mac):
        _created(mac)
        _back_up(mac)
        mac.calls_path.unlink()
        return mac

    @pytest.mark.parametrize("suffix", [".gz", ".gz.age"])
    def test_a_compressed_or_encrypted_framework_snapshot_is_a_backup(self, made, suffix):
        """#988: db_backup writes `istota.db.gz`, and `istota.db.gz.age` with a
        master key; a folder holding only that form is still one a restore can
        use."""
        framework = made.home / "Istota" / "Backups" / "db" / "snapshots" / BACKUP_DATE / "framework"
        (framework / "istota.db").rename(framework / f"istota.db{suffix}")
        if suffix == ".gz.age":
            for name in ("config.toml", "admins"):
                copy = made.home / "Istota" / "Backups" / "config" / BACKUP_DATE / name
                copy.rename(copy.with_name(f"{name}.age"))
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore"] in made.stack_calls()

    def test_an_encrypted_config_copy_is_a_backup(self, made):
        """With a master key db_backup writes `config.toml.age` and no plain
        copy; a folder holding only that is still one a restore can use."""
        copy = made.home / "Istota" / "Backups" / "config" / BACKUP_DATE
        (copy / "config.toml").rename(copy / "config.toml.age")
        (copy / "admins").rename(copy / "admins.age")
        framework = made.home / "Istota" / "Backups" / "db" / "snapshots" / BACKUP_DATE / "framework"
        (framework / "istota.db").rename(framework / "istota.db.gz.age")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore"] in made.stack_calls()

    @pytest.mark.parametrize("name", ["config.toml.gz", "config.toml.gz.age"])
    def test_a_config_copy_in_a_snapshots_form_is_not_one(self, made, name):
        copy = made.home / "Istota" / "Backups" / "config" / BACKUP_DATE
        (copy / "config.toml").rename(copy / name)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Backups/config" in result.stderr
        assert ["restore"] not in made.stack_calls()

    def test_a_folder_with_no_framework_snapshot_is_refused(self, made):
        framework = made.home / "Istota" / "Backups" / "db" / "snapshots" / BACKUP_DATE / "framework"
        (framework / "istota.db").rename(framework / "istota.db.gz.suspect")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode != 0
        assert "nothing to restore" in result.stderr
        assert ["restore"] not in made.stack_calls()

    @pytest.mark.parametrize("which", ["config", "db", "date"])
    def test_a_backup_dated_in_the_future_is_refused_before_the_old_vm_goes(self, made, which):
        """The VM's restore refuses it too, but by then the old VM is gone."""
        folder = _back_up(made, "2099-01-01")
        if which == "config":
            shutil.rmtree(folder / "Backups" / "db" / "snapshots" / "2099-01-01")
        elif which == "db":
            shutil.rmtree(folder / "Backups" / "config" / "2099-01-01")
        args = ("--date", "2099-01-01") if which == "date" else ()
        result = made.run("restore", *args, stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "2099-01-01" in result.stderr and "--date" in result.stderr and "--force" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        result = made.run("restore", *args, "--force", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("rel", ["config/{}/config.toml", "config/{}/admins", "db/snapshots/{}/framework/istota.db"])
    def test_a_plain_copy_beside_encrypted_ones_is_refused_before_the_old_vm_goes(self, made, rel):
        folder = _back_up(made, "2026-10-08")
        older = folder / "Backups" / rel.format("2026-10-08")
        older.rename(older.with_name(older.name + (".gz.age" if older.name == "istota.db" else ".age")))
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "not encrypted" in result.stderr and "--force" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        result = made.run("restore", "--force", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr

    @pytest.mark.parametrize("sealed", ["config", "snapshot"])
    def test_a_plain_copy_of_one_kind_beside_encrypted_ones_of_the_other_is_refused(self, made, sealed):
        backups = made.home / "Istota" / "Backups"
        if sealed == "config":
            for name in ("config.toml", "admins"):
                copy = backups / "config" / BACKUP_DATE / name
                copy.rename(copy.with_name(f"{name}.age"))
        else:
            framework = backups / "db" / "snapshots" / BACKUP_DATE / "framework"
            (framework / "istota.db").rename(framework / "istota.db.gz.age")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "not encrypted" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))

    def test_a_port_from_a_future_env_copy_is_not_forwarded(self, made):
        _back_up_stack_env(made, "9191", "2099-01-01")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert "9191" not in expression

    def test_older_plain_copies_do_not_stop_an_encrypted_one(self, made):
        folder = _back_up(made, "2026-10-12")
        for rel, suffix in (("config/2026-10-12/config.toml", ".age"), ("config/2026-10-12/admins", ".age"),
                            ("db/snapshots/2026-10-12/framework/istota.db", ".gz.age")):
            path = folder / "Backups" / rel
            path.rename(path.with_name(path.name + suffix))
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_too_little_free_space_is_refused_before_the_old_vm_goes(self, made):
        made.set(free_gib=10)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "needs 25 GiB free" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))

    def test_what_the_old_vm_frees_counts_toward_the_room(self, made):
        (made.home / ".lima" / "istota").mkdir(parents=True)
        made.set(free_gib=10, instance_kb=20 * 1024 ** 2)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")

    def test_the_new_vm_takes_the_old_ones_size(self, made):
        resized = made.run("set-size", "--cpus", "5", "--memory", "8", "--disk", "100")
        assert resized.returncode == 0, resized.stdout + resized.stderr
        made.calls_path.unlink()
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _size(_limactl_create(made)) == ("5", "8", "100")

    def test_it_replaces_the_vm_from_the_folder_and_the_keychain(self, made):
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        limactl = [c[0] for c in made.calls("limactl") if c[0] not in ("shell", "list", "--version", "copy")]
        assert limactl[:3] == ["delete", "create", "start"], limactl
        calls = made.stack_calls()
        verbs = [c[0] for c in calls]
        assert "setup" not in verbs
        assert verbs.index("update") < verbs.index("restore") < verbs.index("check-image")
        assert ["restore"] in calls
        assert made.state()["restore_stdin"] == KEY + "\n"
        vm = made.vm_calls()
        restore = vm.index(["istota-stack", "restore"])
        assert restore < vm.index(["systemctl", "enable", "--now", "istota-stack"])
        assert made.state()["keychain"] == {"istota.local/secret-key-istota": KEY}

    def test_the_backups_host_env_gets_this_vms_forwarded_port(self, made):
        """The backup's host.env replaces create's, and may name no port or an
        older VM's: the port Lima forwards now is written back before the start."""
        made.set(installed_host_env={"STORAGE": "host-folder", "LOCAL_FORWARD_PORT": "9999"})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.state()["vm"]["host_env"]["LOCAL_FORWARD_PORT"] == "8080"
        vm = made.vm_calls()
        write = vm.index(["istota-stack", "host-env", "LOCAL_FORWARD_PORT=8080"])
        assert vm.index(["istota-stack", "restore"]) < write
        assert write < vm.index(["systemctl", "enable", "--now", "istota-stack"])

    def test_the_new_vm_forwards_the_port_the_backup_publishes_on(self, made):
        """ISSUE-1223: the restored .env publishes nginx on the old VM's port,
        and nothing on the restore path moves it, so the new VM forwards that
        port rather than the recorded or the default one."""
        _back_up_stack_env(made, "9191")
        made.set(installed_publish="127.0.0.1:9191:80")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert ".portForwards[0].hostPort = 9191" in expression
        assert "PORT=9191\n" in _state_file(made)
        assert made.state()["vm"]["host_env"]["LOCAL_FORWARD_PORT"] == "9191"
        assert "open http://127.0.0.1:9191/istota" in result.stdout
        status = made.run("status")
        assert "nginx publishes on" not in status.stdout, status.stdout

    def test_with_no_saved_settings_the_backups_port_is_still_forwarded(self, made):
        """A new Mac, or ~/.config/istota-stack removed: nothing records the
        old VM's port but the backup."""
        _back_up_stack_env(made, "9191")
        (made.home / ".config" / "istota-stack" / "istota.env").unlink()
        made.set(instance=None)
        result = made.run("restore", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert ".portForwards[0].hostPort = 9191" in expression

    def test_another_port_is_refused_before_the_old_vm_goes(self, made):
        _back_up_stack_env(made, "9191")
        result = made.run("restore", "--port", "8181", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "9191" in result.stderr and "set-port 8181" in result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_the_backups_own_port_may_be_given(self, made):
        _back_up_stack_env(made, "9191")
        result = made.run("restore", "--port", "9191", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert ".portForwards[0].hostPort = 9191" in expression

    def test_the_port_is_read_from_the_env_copy_the_restore_installs(self, made):
        """The set in effect on the restored config's date: the newest at or
        before it, as workspace_restore.stack_files picks it."""
        _back_up_stack_env(made, "9191", "2026-10-08")
        _back_up(made, "2026-10-12")
        _back_up_stack_env(made, "7070", "2026-10-14")
        result = made.run("restore", "--date", BACKUP_DATE, stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert ".portForwards[0].hostPort = 9191" in expression

    def test_without_a_date_the_env_copy_follows_the_newest_config(self, made):
        _back_up_stack_env(made, "9191", "2026-10-08")
        _back_up(made, "2026-10-12")
        _back_up_stack_env(made, "7070", "2026-10-14")
        (made.home / "Istota" / "Backups" / "config" / "2026-10-14" / "notes").write_text("x\n")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        expression = _limactl_create(made)[_limactl_create(made).index("--set") + 1]
        assert ".portForwards[0].hostPort = 9191" in expression

    def test_a_running_vm_holding_the_backups_port_is_not_in_the_way(self, made):
        """Lima forwards what the guest listens on, so a VM left in the #1223
        state holds the backup's port itself; it goes before the new one."""
        _back_up_stack_env(made, "9191")
        made.set(port_holders={"9191": "hostagent-istota"})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")

    def test_the_backups_port_taken_on_the_mac_is_refused_before_the_old_vm_goes(self, made):
        _back_up_stack_env(made, "9191")
        made.set(instance={"name": "istota", "status": "Stopped"}, port_holders={"9191": "otherapp"})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "otherapp" in result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_a_port_already_right_is_not_rewritten(self, made):
        made.set(installed_host_env={"STORAGE": "host-folder", "LOCAL_FORWARD_PORT": "8080"})
        assert made.run("restore", stdin="istota\n").returncode == 0
        calls = made.stack_calls()
        assert ["host-env", "LOCAL_FORWARD_PORT"] in calls
        assert ["host-env", "LOCAL_FORWARD_PORT=8080"] not in calls

    def test_the_key_is_on_no_argv(self, made):
        assert made.run("restore", stdin="istota\n").returncode == 0
        for call in made.all_calls():
            assert not any(KEY in arg for arg in call["argv"]), call

    def test_a_date_and_force_reach_the_vm(self, made):
        result = made.run("restore", "--date", BACKUP_DATE, "--force", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore", "--date", BACKUP_DATE, "--force"] in made.stack_calls()

    def test_with_no_vm_it_makes_one_without_asking(self, made):
        made.set(instance=None)
        result = made.run("restore")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        assert ["restore"] in made.stack_calls()

    def test_without_the_keychain_item_nothing_is_touched(self, made):
        made.set(keychain={})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Keychain" in result.stderr
        assert [c[0] for c in made.calls("limactl")
                if c[0] in ("delete", "create", "start", "shell")] == []

    def test_without_backups_nothing_is_touched(self, made):
        import shutil

        shutil.rmtree(made.home / "Istota" / "Backups" / "config")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Backups/config" in result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_a_date_with_no_snapshot_is_refused_first(self, made):
        result = made.run("restore", "--date", "2026-01-01", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_a_folder_without_its_marker_is_refused_first(self, made):
        (made.home / "Istota" / ".istota-workspace").unlink()
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    @pytest.mark.parametrize("date", ["yesterday", "2026-1-1", "2026-10-10x"])
    def test_a_date_that_is_not_one_is_a_usage_error(self, made, date):
        assert made.run("restore", "--date", date).returncode == 64
        assert made.calls("limactl") == []

    def test_the_name_has_to_be_typed_before_the_old_vm_goes(self, made):
        result = made.run("restore", stdin="yes\n")
        assert result.returncode != 0
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_a_failed_restore_does_not_start_the_stack(self, made):
        made.set(restore_rc=2)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "istota-stack restore" in result.stderr
        assert ["systemctl", "enable", "--now", "istota-stack"] not in made.vm_calls()

    def test_no_start_restores_and_leaves_the_stack_stopped(self, made):
        """A restored database holds working credentials, so an operator who
        wants to block the VM's egress first needs the stack not to start, and
        not to start either when the VM next boots."""
        made.set(check_image_rcs=[2])
        result = made.run("restore", "--no-start", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore", "--hold"] in made.stack_calls()
        vm = made.vm_calls()
        restore = vm.index(["istota-stack", "restore", "--hold"])
        assert ["systemctl", "enable", "--now", "istota-stack"] not in vm
        assert restore < vm.index(["systemctl", "disable", "istota-stack"])
        calls = made.stack_calls()
        assert not any(c[:1] == ["update"] for c in calls[calls.index(["restore", "--hold"]):]), calls
        assert not any(c[:1] in (["up"], ["local-layers"]) for c in calls), calls
        assert calls.index(["restore", "--hold"]) < calls.index(["check-image"])
        out = result.stdout + result.stderr
        assert "needs more than this VM's image has" in out
        assert "istota-stack up" in out and "istota-stack create" in out
        assert "istota-stack hold off" in out

    def test_no_start_refuses_a_release_with_no_hold(self, made):
        """An older VM script reads --hold as a restore option and fails after
        the old VM is gone; say why before anything is restored."""
        made.set(hold_rc=64)
        result = made.run("restore", "--no-start", stdin="istota\n")
        assert result.returncode != 0
        assert "no `istota-stack hold`" in result.stderr
        assert not any(c[:1] == ["restore"] for c in made.stack_calls())

    def test_a_restore_that_starts_the_stack_is_not_held(self, made):
        """The hold is for a stack the operator checks before it runs; a plain
        restore starts it at once."""
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore"] in made.stack_calls()
        assert not any("--hold" in c for c in made.stack_calls())

    @pytest.mark.parametrize("rc, says", [(0, None), (1, "check-image` failed (exit 1)")])
    def test_no_start_reports_the_image_check(self, made, rc, says):
        made.set(check_image_rcs=[rc])
        result = made.run("restore", "--no-start", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        out = result.stdout + result.stderr
        assert "needs more than this VM's image has" not in out
        assert says is None or says in out

    def test_no_start_is_not_passed_to_the_vm(self, made):
        result = made.run("restore", "--no-start", "--date", BACKUP_DATE, stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["restore", "--date", BACKUP_DATE, "--hold"] in made.stack_calls()

    def test_the_usage_names_no_start(self, made):
        assert "--no-start" in made.run("--help").stdout

    def test_a_restored_config_that_needs_claude_code_gets_its_rebuild(self, made):
        made.set(check_image_rcs=[2])
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = made.stack_calls()
        check = calls.index(["check-image"])
        assert calls[check + 1] == ["update", "v1.2.0"]

    def test_a_keychain_key_that_is_not_the_old_vms_is_refused_first(self, made):
        """The folder's snapshots are the running VM's; a Keychain key that is
        not its key cannot decrypt them."""
        made.set(keychain={"istota.local/secret-key-istota": "ab" * 32})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))
        assert KEY not in result.stdout + result.stderr

    def test_a_stopped_old_vm_is_not_compared(self, made):
        made.set(instance={"name": "istota", "status": "Stopped"})
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["delete", "--force", "istota"] in made.calls("limactl")

    @pytest.mark.parametrize("args", [
        ("--port", "80"),
        ("--memory", "lots"),
        ("--repo", "/nowhere/at/all"),
        ("--tag", "bad tag"),
    ])
    def test_create_options_are_checked_before_the_old_vm_goes(self, made, args):
        result = made.run("restore", *args, stdin="istota\n")
        assert result.returncode == 64, result.stdout + result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_a_release_without_its_signing_key_takes_the_projects(self, mac):
        assert mac.run("create", "--repo", str(REPO)).returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", "--tag", "v1.3.0", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={PROJECT_KEY}" in _limactl_create(mac)

    def test_a_missing_template_is_refused_before_the_old_vm_goes(self, made):
        result = made.run("restore", stdin="istota\n", ISTOTA_LIMA_TEMPLATE="/nowhere/istota.yaml")
        assert result.returncode != 0, result.stdout + result.stderr
        assert "template" in result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))

    def test_it_says_what_the_backups_do_not_hold(self, made):
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0
        assert "secrets/" in result.stdout


STAGED = "/srv/app/istota/staging/AbCd1234/standalone"


def _import(mac: Mac, *args: str) -> subprocess.CompletedProcess:
    return mac.run("import-standalone", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, *args)


class TestEachVmsKeyHasAnItem:
    """#1533: a new VM makes a new master key, and the Keychain may hold an
    earlier VM's, which still opens that VM's backups. The new one gets an
    item of its own; the state names the VM's, and the folder's marker says
    which item opens the backups written from when on."""

    FIRST = "istota.local/secret-key-istota"
    SECOND = "istota.local/secret-key-istota:2"
    OTHER_KEY = "ab" * 32

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    @staticmethod
    def _forget(mac: Mac) -> None:
        """The state as a release from before the record left it."""
        path = TestDestroyPurge.state_file(mac)
        lines = path.read_text().splitlines(keepends=True)
        path.write_text("".join(x for x in lines if not x.startswith(("KEYCHAIN_ACCOUNT=", "MADE_AT="))))

    @staticmethod
    def _marker(mac: Mac, name: str = "Istota") -> Path:
        return mac.home / name / ".istota-workspace"

    @pytest.fixture
    def second(self, mac) -> Mac:
        """A VM on ~/Istota, backed up and destroyed, then another on the same folder."""
        _created(mac)
        _back_up(mac)
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        mac.set(key=self.OTHER_KEY)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        mac.calls_path.unlink()
        return mac

    def test_create_finishes_and_leaves_the_earlier_item(self, mac):
        mac.set(keychain={self.FIRST: self.OTHER_KEY})
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {self.FIRST: self.OTHER_KEY, self.SECOND: KEY}
        assert "KEYCHAIN_ACCOUNT=secret-key-istota:2\n" in _state_file(mac)
        assert KEY not in result.stdout + result.stderr
        for call in mac.all_calls():
            assert not any(KEY in arg or self.OTHER_KEY in arg for arg in call["argv"]), call

    def test_a_first_vm_takes_the_plain_name_and_an_empty_marker(self, mac):
        _created(mac)
        assert mac.state()["keychain"] == {self.FIRST: KEY}
        assert self._marker(mac).read_text() == ""

    def test_a_third_key_goes_beside_the_two(self, mac):
        keychain = {self.FIRST: self.OTHER_KEY, self.SECOND: "cd" * 32}
        mac.set(keychain=keychain)
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {**keychain, "istota.local/secret-key-istota:3": KEY}

    def test_running_create_again_makes_no_other_item(self, second):
        keychain, marker = second.state()["keychain"], self._marker(second).read_text()
        result = _create(second)
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["keychain"] == keychain
        assert self._marker(second).read_text() == marker

    def test_an_item_that_cannot_be_read_stops_it(self, mac):
        """Access denied, or a locked Keychain: whose key it is is unknown."""
        mac.set(keychain={self.FIRST: KEY}, denied=[self.FIRST])
        result = _create(mac)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "could not read" in result.stderr
        assert mac.state()["keychain"] == {self.FIRST: KEY}

    def test_two_folders_each_restore_with_their_own_key(self, mac):
        _created(mac)
        _back_up(mac)
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        mac.set(key=self.OTHER_KEY)
        result = _create(mac, "--workspace", str(mac.home / "Second"))
        assert result.returncode == 0, result.stdout + result.stderr
        _back_up(mac, self._today(), "Second")
        keychain = {self.FIRST: KEY, self.SECOND: self.OTHER_KEY}
        for name, key in (("Istota", KEY), ("Second", self.OTHER_KEY), ("Istota", KEY)):
            result = mac.run("restore", "--workspace", str(mac.home / name), stdin="istota\n")
            assert result.returncode == 0, result.stdout + result.stderr
            assert mac.state()["restore_stdin"] == key + "\n"
            assert mac.state()["keychain"] == keychain
        assert "KEYCHAIN_ACCOUNT=secret-key-istota\n" in _state_file(mac)
        assert self._marker(mac).read_text() == ""

    def test_one_folder_restores_each_backup_with_the_key_of_its_day(self, second):
        _back_up(second, self._today())
        result = second.run("restore", "--date", BACKUP_DATE, stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["restore_stdin"] == KEY + "\n"
        # The first key is the folder's again from here on.
        assert self._marker(second).read_text().endswith(" secret-key-istota\n")

    def test_the_newest_backup_restores_with_the_newer_key(self, second):
        _back_up(second, self._today())
        result = second.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["restore_stdin"] == self.OTHER_KEY + "\n"

    def test_a_backup_of_the_same_day_from_before_the_vm_has_the_earlier_key(self, second):
        folder = _back_up(second, self._today())
        for path in (folder / "Backups").rglob("*"):
            if path.is_file():
                os.utime(path, (time.time() - 3600, time.time() - 3600))
        made_at = next(x for x in _state_file(second).splitlines() if x.startswith("MADE_AT="))
        if made_at.removeprefix("MADE_AT=")[:10] != self._today():
            pytest.skip("midnight UTC passed during the test")
        result = second.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["restore_stdin"] == KEY + "\n"

    def test_a_config_copy_and_a_snapshot_under_two_keys_are_refused(self, second):
        """The new VM's first database backup is held back as another
        database, so the newest snapshot is still the earlier VM's."""
        folder = _back_up(second, self._today())
        shutil.rmtree(folder / "Backups" / "db" / "snapshots" / self._today())
        result = second.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "Name a day on which one VM wrote both with --date" in result.stderr
        assert not any(c[:1] == ["delete"] for c in second.calls("limactl"))

    def test_a_line_that_is_not_text_does_not_hide_the_next(self, second):
        _back_up(second, self._today())
        marker = self._marker(second)
        marker.write_bytes(b"\xff\xfe\x80 x\n" + marker.read_bytes())
        result = second.run("restore", stdin="istota\n", LC_ALL="en_US.UTF-8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["restore_stdin"] == self.OTHER_KEY + "\n"

    def test_a_stopped_vm_whose_key_was_never_copied_is_not_replaced(self, mac):
        """Its create stopped at an unreadable item, with the stack up and
        backing up: its key is in the VM alone."""
        mac.set(keychain={self.FIRST: self.OTHER_KEY}, denied=[self.FIRST])
        assert _create(mac).returncode == 1
        _back_up(mac, self._today())
        mac.set(denied=[], instance={"name": "istota", "status": "Stopped"})
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "istota-stack start" in result.stderr and "istota-stack create" in result.stderr
        assert not any(c[:1] == ["delete"] for c in mac.calls("limactl"))

    def test_a_vm_left_half_made_by_a_restore_is_replaced(self, mac):
        _created(mac)
        _back_up(mac)
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        assert _create(mac, "--no-setup").returncode == 0
        mac.set(instance={"name": "istota", "status": "Stopped"})
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["restore_stdin"] == KEY + "\n"

    def test_a_name_older_backups_need_is_not_taken(self, mac):
        """The earlier key is not in this Mac's Keychain now, and the user may
        put it back under the name the backups go by."""
        _created(mac)
        _back_up(mac)
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        mac.set(key=self.OTHER_KEY, keychain={})
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {self.SECOND: self.OTHER_KEY}
        assert self._marker(mac).read_text().endswith(" secret-key-istota:2\n")
        result = mac.run("restore", "--date", BACKUP_DATE, stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "secret-key-istota)" in result.stderr

    def test_a_vms_own_item_that_is_gone_is_made_again(self, second):
        second.set(keychain={self.FIRST: KEY})
        marker = self._marker(second).read_text()
        result = _create(second)
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["keychain"] == {self.FIRST: KEY, self.SECOND: self.OTHER_KEY}
        assert self._marker(second).read_text() == marker

    @pytest.mark.parametrize("kind", ["file", "directory"])
    def test_a_marker_swapped_for_a_link_is_not_followed(self, mac, kind):
        target = mac.home / "Elsewhere"
        if kind == "file":
            target.write_text("mine")
        else:
            target.mkdir()
        mac.set(keychain={self.FIRST: self.OTHER_KEY}, swap_marker=[str(self._marker(mac)), str(target)])
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: could not write" in result.stdout + result.stderr
        if kind == "file":
            assert target.read_text() == "mine"
        else:
            assert not list(target.iterdir())
        assert self._marker(mac).is_symlink()

    @pytest.mark.parametrize("content", [
        "2020-01-01T00:00:00Z secret-key-other\n",
        "2020-01-01T00:00:00Z secret-key-istota:2x\n",
        "2020-01-01T00:00:00Z secret-key-istota:2 -w\n",
        "secret-key-istota:2\n",
        b"\xff\xfe\x80 x\n",
    ])
    def test_a_marker_line_of_another_form_counts_for_nothing(self, mac, content):
        """The VM can write the folder."""
        _created(mac)
        _back_up(mac)
        mac.set(keychain={self.FIRST: KEY, self.SECOND: self.OTHER_KEY, "istota.local/secret-key-other": "cd" * 32})
        self._marker(mac).write_bytes(content if isinstance(content, bytes) else content.encode())
        result = mac.run("restore", stdin="istota\n", LC_ALL="en_US.UTF-8")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["restore_stdin"] == KEY + "\n"

    def test_the_mac_app_restores_a_folder_with_a_second_key(self, second):
        """The move from the command-line install: the app has a state and a
        LIMA_HOME of its own, so only the folder names the key."""
        _back_up(second, self._today())
        assert second.run("destroy", stdin="istota\n").returncode == 0
        app = TestDestroyPurge.app_dir(second)
        (app / "lima").mkdir(parents=True)
        result = second.run("restore", "--workspace", str(second.home / "Istota"),
                            "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, stdin="istota\n",
                            XDG_CONFIG_HOME=str(app / "config"), LIMA_HOME=str(app / "lima"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["restore_stdin"] == self.OTHER_KEY + "\n"

    def test_a_state_without_a_record_means_the_plain_name(self, mac):
        _created(mac)
        _back_up(mac)
        self._forget(mac)
        assert _create(mac).returncode == 0
        assert mac.state()["keychain"] == {self.FIRST: KEY}
        self._forget(mac)
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {}

    def test_a_vm_whose_create_stopped_at_the_earlier_key_is_finished(self, mac):
        """The failure as reported: the VM has run since, and its backups from
        before the record are its own key's, not the earlier VM's."""
        _created(mac)
        _back_up(mac)
        self._forget(mac)
        mac.set(keychain={self.FIRST: self.OTHER_KEY})
        version = mac.home / ".lima" / "istota" / "lima-version"
        version.parent.mkdir(parents=True)
        version.write_text("2.3.1")
        os.utime(version, (1790000000, 1790000000))  # 2026-09-21, before BACKUP_DATE
        result = _create(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {self.FIRST: self.OTHER_KEY, self.SECOND: KEY}
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["restore_stdin"] == KEY + "\n"

    def test_purge_deletes_only_the_item_of_the_vm_it_removes(self, second):
        result = second.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["keychain"] == {self.FIRST: KEY}
        assert not (second.home / "Istota").exists()
        assert "It leaves" in result.stderr

    @pytest.mark.parametrize("status", ["Running", "Stopped"])
    def test_a_vm_with_no_item_yet_takes_no_other_with_it(self, mac, status):
        """A create that never reached the key."""
        mac.set(keychain={self.FIRST: self.OTHER_KEY})
        assert _create(mac, "--no-setup").returncode == 0
        mac.set(instance={"name": "istota", "status": status})
        result = mac.run("destroy", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "holds no copy" in result.stderr
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {self.FIRST: self.OTHER_KEY}

    def test_purge_beside_the_app_deletes_an_item_only_it_uses(self, second):
        """The app's install of the same name is on the first key."""
        (second.home / "Elsewhere").mkdir()
        app_state = TestDestroyPurge.app_dir(second) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(f"WORKSPACE={_resolved(second.home)}/Elsewhere\n")
        (TestDestroyPurge.app_dir(second) / "lima" / "istota").mkdir(parents=True)
        result = second.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["keychain"] == {self.FIRST: KEY}

    @pytest.mark.parametrize("folder", ["older backups", "listed", "not there"])
    def test_purge_beside_the_app_keeps_an_item_its_older_backups_need(self, mac, folder):
        """The app is on another item now, and its folder has been on this one."""
        _created(mac)
        elsewhere = mac.home / "Elsewhere"
        if folder != "not there":
            _back_up(mac, name="Elsewhere")
            first = "2026-10-01T09:30:00Z secret-key-istota\n" if folder == "listed" else ""
            (elsewhere / ".istota-workspace").write_text(first + "2026-10-20T09:30:00Z secret-key-istota:2\n")
        app_state = TestDestroyPurge.app_dir(mac) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(f"WORKSPACE={_resolved(elsewhere)}\nKEYCHAIN_ACCOUNT=secret-key-istota:2\n")
        result = mac.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {self.FIRST: KEY}
        assert "may need it" in result.stderr

    def test_purge_beside_the_app_keeps_an_item_the_app_uses(self, second):
        app_state = TestDestroyPurge.app_dir(second) / "config" / "istota-stack" / "istota.env"
        app_state.parent.mkdir(parents=True)
        app_state.write_text(
            f"WORKSPACE={_resolved(second.home)}/Elsewhere\nKEYCHAIN_ACCOUNT=secret-key-istota:2\n")
        result = second.run("destroy", "--purge", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert second.state()["keychain"] == {self.FIRST: KEY, self.SECOND: self.OTHER_KEY}
        assert str(app_state) in result.stderr


@dataclass
class Standalone:
    root: Path
    config: Path
    env_text: str
    conn: object

    def tree(self) -> dict[str, bytes]:
        """Every path under the root, with the bytes of each file that is not a
        database (an open WAL connection may touch those)."""
        out = {}
        for path in sorted(self.root.rglob("*")):
            rel = str(path.relative_to(self.root))
            out[rel] = b"" if path.is_dir() or ".db" in path.name else path.read_bytes()
        return out


@pytest.fixture
def standalone(mac):
    """A standalone install as `istota setup` leaves one: ~/.istota with the
    framework database in WAL mode holding a row only its -wal file has, a
    module database, scratch, transcripts and snapshots, and the config,
    istota.env and admins in ~/.config/istota."""
    import shutil
    import sqlite3

    from istota import db

    if shutil.which("sqlite3", path="/usr/bin:/bin") is None:
        pytest.skip("needs the sqlite3 command")
    root = (mac.home / ".istota")
    (root / "Users" / "alice" / "inbox").mkdir(parents=True)
    root = root.resolve()
    (root / "Users" / "alice" / "inbox" / "a.txt").write_text("from the standalone install")
    (root / "PERSONA.md").write_text("persona")
    (root / "tmp").mkdir()
    (root / "tmp" / "scratch").write_text("scratch")
    (root / "logs" / "alice").mkdir(parents=True)
    (root / "logs" / "alice" / "20261001_task-1-1.jsonl").write_text('{"type": "session"}\n')
    (root / "Backups" / "db" / "snapshots" / "2026-10-01" / "framework").mkdir(parents=True)
    (root / "modules" / "alice").mkdir(parents=True)
    module = sqlite3.connect(root / "modules" / "alice" / "feeds.db")
    module.execute("CREATE TABLE feeds (url TEXT)")
    module.execute("INSERT INTO feeds VALUES ('https://example.test/feed.xml')")
    module.commit()
    module.close()
    db.init_db(root / "istota.db")
    conn = sqlite3.connect(root / "istota.db")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("INSERT INTO user_profiles (user_id, display_name) VALUES ('alice', 'Alice')")
    conn.execute(
        "INSERT INTO tasks (id, status, source_type, user_id, prompt, attachments) VALUES "
        "(1, 'completed', 'web', 'alice', 'only in the wal', ?)",
        (json.dumps([f"{root}/Users/alice/inbox/a.txt"]),),
    )
    conn.commit()
    config_dir = mac.home / ".config" / "istota"
    config_dir.mkdir(parents=True)
    config = config_dir / "config.toml"
    config.write_text(
        f'db_path = "{root}/istota.db"\nworkspace_path = "{root}"\ntemp_dir = "{root}/tmp"\n\n'
        '[web]\nauth = "none"\n\n[brain]\nkind = "claude_code"\n\n'
        '[users.alice]\ndisplay_name = "Alice"\ntimezone = "UTC"\n'
    )
    env_text = f"ISTOTA_SECRET_KEY={KEY}\nISTOTA_WEB_INSECURE_COOKIES=1\nANTHROPIC_API_KEY=sk-test-only\n"
    (config_dir / "istota.env").write_text(env_text)
    (config_dir / "admins").write_text("alice\n")
    made = Standalone(root, config, env_text, conn)
    yield made
    conn.close()


class TestImportStandalone:
    """A standalone install into a new VM: everything that can refuse is asked
    before the VM is made, istota.env goes on stdin alone, the files are copied
    into the folder, and ~/.istota is never changed."""

    def test_it_moves_into_a_new_vm(self, mac, standalone):
        before = standalone.tree()
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c[:1] == ["create"] for c in mac.calls("limactl"))
        calls = mac.stack_calls()
        verbs = [c[0] for c in calls]
        assert "setup" not in verbs
        assert ["import-standalone", STAGED, "--hostname", "localhost:8080"] in calls
        assert ["unstage", STAGED] in calls
        assert ["stage", "--daemon", "/tmp/tmp.stub/standalone"] in calls
        assert mac.state()["import_stdin"] == standalone.env_text
        vm = mac.vm_calls()
        assert vm.index(["istota-stack", "import-standalone", STAGED, "--hostname", "localhost:8080"]) \
            < vm.index(["systemctl", "enable", "--now", "istota-stack"]) \
            < vm.index(["istota-stack", "exec", "istota", "doctor"])
        assert mac.state()["keychain"] == {"istota.local/secret-key-istota": KEY}
        assert "Trash" in result.stdout
        assert standalone.tree() == before

    def test_the_imported_host_env_gets_this_vms_forwarded_port(self, mac, standalone):
        mac.set(installed_host_env={"STORAGE": "host-folder"})
        result = _import(mac, "--port", "8181")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["vm"]["host_env"]["LOCAL_FORWARD_PORT"] == "8181"
        vm = mac.vm_calls()
        write = vm.index(["istota-stack", "host-env", "LOCAL_FORWARD_PORT=8181"])
        assert vm.index(["istota-stack", "import-standalone", STAGED, "--hostname", "localhost:8181"]) < write
        assert write < vm.index(["systemctl", "enable", "--now", "istota-stack"])

    def test_the_files_are_copied_and_the_state_stays_behind(self, mac, standalone):
        assert _import(mac).returncode == 0
        folder = mac.home / "Istota"
        assert (folder / "Users" / "alice" / "inbox" / "a.txt").read_text() == "from the standalone install"
        assert (folder / "PERSONA.md").read_text() == "persona"
        assert (folder / ".istota-workspace").is_file()
        for left in ("istota.db", "tmp", "logs", "modules", "Backups/db"):
            assert not (folder / left).exists(), left
        assert (standalone.root / "Users" / "alice" / "inbox" / "a.txt").exists()

    def test_no_secret_is_on_an_argv(self, mac, standalone):
        assert _import(mac).returncode == 0
        for call in mac.all_calls():
            for secret in (KEY, "sk-test-only"):
                assert not any(secret in arg for arg in call["argv"]), call

    def test_what_it_stages_is_what_the_vms_import_reads(self, mac, standalone, tmp_path):
        """The seam: the Mac's staging read by `istota migrate import-standalone`,
        with a row only the source's WAL file held."""
        from istota.maintenance import standalone_import as si
        from istota.setup_wizard import SECRET_NAMES

        vm_root = tmp_path / "vm-root"
        vm_root.mkdir()
        mac.set(vm_root=str(vm_root))
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        staged = vm_root / "standalone"
        manifest = (staged / "MANIFEST").read_text()
        assert f"source_root={standalone.root}\n" in manifest
        assert (staged / "workspace-users").read_text() == "alice\n"
        assert (staged / "admins").read_text() == "alice\n"
        assert not (staged / "istota.env").exists()
        assert KEY not in "".join(p.read_text(errors="replace") for p in staged.rglob("*") if p.is_file())
        (snapshot,) = (staged / "db").iterdir()
        assert (snapshot / "alice" / "feeds.db").is_file()
        # The VM mounts staging read-only, where SQLite cannot open a WAL file
        # (measured in the VM; a macOS directory without write bits does not
        # reproduce it). Header bytes 18 and 19 are 2 in WAL mode, 1 otherwise.
        for copy in staged.rglob("*.db"):
            assert copy.read_bytes()[18:20] == b"\x01\x01", copy

        data, vm = tmp_path / "data", tmp_path / "vm"
        (data / "config").mkdir(parents=True)
        (vm / "secrets").mkdir(parents=True)
        for name in SECRET_NAMES:
            (vm / "secrets" / name).write_text("")
        out, err = io.StringIO(), io.StringIO()
        code = si.main(
            ["--source", str(staged), "--hostname", "localhost:8080", "--config",
             str(data / "config" / "config.toml"), "--vm-dir", str(vm), "--data-dir", str(data)],
            stdin=io.StringIO(mac.state()["import_stdin"]), out=out, err=err,
        )
        assert code == 0, out.getvalue() + err.getvalue()
        import sqlite3

        conn = sqlite3.connect(data / "db" / "istota.db")
        try:
            rows = conn.execute("SELECT prompt, attachments FROM tasks").fetchall()
        finally:
            conn.close()
        assert rows == [("only in the wal", json.dumps(["/mnt/shared/Users/alice/inbox/a.txt"]))]
        assert (data / ".secret_key").read_text() == KEY
        assert (vm / "secrets" / "anthropic_api_key").read_text() == "sk-test-only"

    def test_no_plain_copy_is_left_in_tmpdir(self, mac, standalone):
        """The staging directory holds plain copies of the databases, the
        config and the transcripts; it goes on every path, success included."""
        assert _import(mac).returncode == 0
        assert list(mac.root.glob("istota-standalone.*")) == []

    def _interrupt(self, mac, sig, started) -> list[list[str]]:
        """Run the import, signal its process group once `started` holds, and
        return the limactl calls made after that point."""
        mac.set(instance={"name": "istota", "status": "Running"})
        process = subprocess.Popen(
            [BASH, str(MAC_CLI), "import-standalone"], env=mac.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 20
            while not started():
                assert time.monotonic() < deadline and process.poll() is None, "the stage never started"
                time.sleep(0.05)
            mark = len(mac.calls("limactl"))
            os.killpg(process.pid, sig)
            process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
        assert process.returncode != 0
        assert list(mac.root.glob("istota-standalone.*")) == []
        return mac.calls("limactl")[mark:]

    @pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
    def test_an_interrupt_mid_stage_removes_the_vm_users_copy(self, mac, standalone, sig):
        """The copy in the VM user's directory is the staged install, and the
        EXIT trap is all that runs after an interrupt."""
        mac.set(copy_sleep=30)
        after = self._interrupt(mac, sig, lambda: any(c[:1] == ["copy"] for c in mac.calls("limactl")))
        assert any(c[:1] == ["shell"] and c[-3:] == ["rm", "-rf", "/tmp/tmp.stub"] for c in after), after
        assert not any(c[:1] == ["import-standalone"] for c in mac.stack_calls())

    def test_no_plain_copy_is_left_in_tmpdir_after_a_dry_run(self, mac, standalone):
        assert _create(mac, "--no-setup").returncode == 0
        assert _import(mac, "--dry-run").returncode == 0
        assert list(mac.root.glob("istota-standalone.*")) == []

    def test_a_running_standalone_install_is_refused_first(self, mac, standalone):
        mac.set(lock_holder="4242")
        result = _import(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "istota serve" in result.stderr
        assert mac.calls("limactl") == []
        assert not (mac.home / "Istota").exists()

    def test_no_standalone_install_is_refused_first(self, mac, standalone):
        result = _import(mac, "--from", str(mac.home / "elsewhere"))
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.calls("limactl") == []

    def test_an_env_file_without_a_key_goes_to_the_vm_to_decide(self, mac, standalone):
        """An older install has no master key; the VM's import makes one when
        nothing in the database needs the old one, and refuses otherwise."""
        env_text = "ANTHROPIC_API_KEY=sk-test-only\n"
        (standalone.config.parent / "istota.env").write_text(env_text)
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["import_stdin"] == env_text
        assert mac.state()["keychain"] == {"istota.local/secret-key-istota": KEY}

    @pytest.mark.parametrize("env_text", [None, "ANTHROPIC_API_KEY=sk-test-only\n"], ids=["with a key", "without one"])
    def test_an_earlier_vms_key_in_the_keychain_is_left(self, mac, standalone, env_text):
        if env_text:
            (standalone.config.parent / "istota.env").write_text(env_text)
        mac.set(keychain={"istota.local/secret-key-istota": "ab" * 32})
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["keychain"] == {
            "istota.local/secret-key-istota": "ab" * 32, "istota.local/secret-key-istota:2": KEY}

    def test_a_key_line_that_is_not_usable_is_refused_first(self, mac, standalone):
        (standalone.config.parent / "istota.env").write_text("ISTOTA_SECRET_KEY=short\nANTHROPIC_API_KEY=sk-test-only\n")
        result = _import(mac)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "ISTOTA_SECRET_KEY" in result.stderr
        assert mac.calls("limactl") == []

    def test_a_refused_import_copies_nothing_and_starts_nothing(self, mac, standalone):
        mac.set(import_rc=1)
        result = _import(mac)
        assert result.returncode == 1, result.stdout + result.stderr
        assert ["unstage", STAGED] in mac.stack_calls()
        assert not (mac.home / "Istota" / "Users").exists()
        assert ["systemctl", "enable", "--now", "istota-stack"] not in mac.vm_calls()

    def test_a_file_already_in_the_folder_is_named_and_kept(self, mac, standalone):
        folder = mac.home / "Istota"
        (folder / "Users" / "alice" / "inbox").mkdir(parents=True)
        (folder / ".istota-workspace").write_text("")
        (folder / "Users" / "alice" / "inbox" / "a.txt").write_text("already here")
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (folder / "Users" / "alice" / "inbox" / "a.txt").read_text() == "already here"
        assert "Users/alice/inbox/a.txt" in result.stdout

    def test_a_failing_doctor_leaves_the_old_install_named(self, mac, standalone):
        mac.set(doctor_rc=1)
        result = _import(mac)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Trash" not in result.stdout + result.stderr
        assert "run again" in result.stdout + result.stderr

    def test_a_dry_run_changes_nothing(self, mac, standalone):
        assert _create(mac, "--no-setup").returncode == 0
        mac.calls_path.unlink()
        result = _import(mac, "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["import-standalone", STAGED, "--hostname", "localhost:8080", "--dry-run"] in mac.stack_calls()
        assert not (mac.home / "Istota" / "Users").exists()
        assert ["systemctl", "enable", "--now", "istota-stack"] not in mac.vm_calls()
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))


class TestImportStandaloneOntoAMadeVm:
    """With a VM already made (the documented path, since `--dry-run` needs
    one), create's options reach nothing: the files go into the folder the VM
    mounts, and an option that differs from what the VM was made with is
    refused before anything is staged rather than dropped (#1231)."""

    @pytest.fixture
    def made(self, mac, standalone):
        assert _create(mac, "--no-setup").returncode == 0
        assert _import(mac, "--dry-run").returncode == 0
        mac.calls_path.unlink()
        return mac

    def _nothing_staged(self, mac):
        assert not any(c[:1] == ["copy"] for c in mac.calls("limactl"))
        assert not any(c[:1] in (["stage"], ["import-standalone"]) for c in mac.stack_calls())
        assert list(mac.root.glob("istota-standalone.*")) == []

    def test_another_workspace_is_refused_naming_the_vms(self, made):
        other = made.home / "Bot"
        result = _import(made, "--workspace", str(other))
        assert result.returncode == 78, result.stdout + result.stderr
        assert _resolved(made.home / "Istota") in result.stderr
        self._nothing_staged(made)
        assert not (other / "Users").exists()
        assert not (made.home / "Istota" / "Users").exists()

    def test_another_port_is_refused_naming_set_port(self, made):
        result = _import(made, "--port", "8181")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "8080" in result.stderr and "set-port" in result.stderr
        self._nothing_staged(made)

    @pytest.mark.parametrize("args", [("--cpus", "2"), ("--memory", "6"), ("--disk", "60")])
    def test_another_size_is_refused_naming_set_size(self, made, args):
        result = _import(made, *args)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "set-size" in result.stderr
        self._nothing_staged(made)

    def test_another_release_is_refused(self, made):
        result = made.run("import-standalone", "--tag", "v1.3.0", "--signing-key", SIGNING_KEY)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "v1.2.0" in result.stderr
        self._nothing_staged(made)

    def test_the_options_it_was_made_with_are_accepted(self, made):
        result = _import(made, "--workspace", str(made.home / "Istota"), "--port", "8080", "--cpus", "4")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / "Users" / "alice" / "inbox" / "a.txt").exists()

    @staticmethod
    def _lima_yaml(mac, workspace, port):
        """The instance's lima.yaml as Lima writes it back: what the VM mounts
        and forwards, which a create re-run on a made VM does not change."""
        instance = mac.home / ".lima" / "istota"
        instance.mkdir(parents=True, exist_ok=True)
        (instance / "lima.yaml").write_text(
            f'param:\n  WORKSPACE: "{workspace}"\nmounts: []\n'
            "portForwards:\n  - guestIP: 127.0.0.1\n    # the web port\n"
            f"    guestPort: {port}\n    hostIP: 127.0.0.1\n    hostPort: {port}\n"
            "  - guestPort: 6080\n    hostPort: 6080\n"
        )

    def test_the_files_go_to_the_folder_the_vm_mounts(self, made):
        """Lima's own record of the mount wins over a state file that drifted."""
        bot = made.home / "Bot"
        bot.mkdir()
        (bot / ".istota-workspace").write_text("")
        self._lima_yaml(made, bot, 8080)
        result = _import(made)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (bot / "Users" / "alice" / "inbox" / "a.txt").exists()
        assert not (made.home / "Istota" / "Users").exists()

    def test_a_port_a_create_rerun_recorded_is_not_the_forward(self, made):
        """`create --port` on a made VM records the port without moving
        Lima's forward; the import checks against the forward."""
        self._lima_yaml(made, made.home / "Istota", 8080)
        assert _create(made, "--no-setup", "--port", "9090").returncode == 0
        result = _import(made, "--port", "9090")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "port 8080" in result.stderr
        self._nothing_staged(made)

    def test_the_import_uses_the_port_the_vm_forwards(self, made):
        self._lima_yaml(made, made.home / "Istota", 8080)
        assert _create(made, "--no-setup", "--port", "9090").returncode == 0
        result = _import(made)
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["import-standalone", STAGED, "--hostname", "localhost:8080"] in made.stack_calls()
        assert made.state()["vm"]["host_env"]["LOCAL_FORWARD_PORT"] == "8080"
        assert "PORT=8080\n" in (made.home / ".config" / "istota-stack" / "istota.env").read_text()

    def test_a_workspace_differing_only_in_case_is_the_same_folder(self, made):
        if not (made.home / "ISTOTA").exists():
            pytest.skip("a case-sensitive filesystem")
        result = _import(made, "--workspace", str(made.home / "istota"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (made.home / "Istota" / "Users" / "alice" / "inbox" / "a.txt").exists()

    def test_a_dry_run_with_no_vm_names_create_no_setup_with_the_options(self, mac, standalone):
        bot = mac.home / "Bot"
        result = _import(mac, "--dry-run", "--workspace", str(bot), "--port", "8181")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "create --no-setup" in result.stderr
        assert f"--workspace {_resolved(bot)}" in result.stderr and "--port 8181" in result.stderr
        assert not any(c[:1] == ["create"] for c in mac.calls("limactl"))


class TestTheStandaloneConfigIsNeverWritten:
    """`~/.config/istota/` is the standalone install's: `config.toml`,
    `istota.env` (the master key and every credential) and `install.json`. The
    Mac CLI keeps what `create` was given somewhere else, and nothing it does
    changes a byte there."""

    @staticmethod
    def _config_dir(mac: Mac) -> dict[str, bytes]:
        root = mac.home / ".config" / "istota"
        return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}

    def test_create_import_and_destroy_leave_it_byte_identical(self, mac, standalone):
        (mac.home / ".config" / "istota" / "install.json").write_text('{"source": "checkout"}\n')
        before = self._config_dir(mac)
        assert "istota.env" in before

        assert _create(mac, "--no-setup").returncode == 0
        assert self._config_dir(mac) == before
        result = _import(mac, "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["import_stdin"] == standalone.env_text
        assert self._config_dir(mac) == before
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["import_stdin"] == standalone.env_text
        assert self._config_dir(mac) == before
        result = mac.run("destroy", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._config_dir(mac) == before

    def test_an_import_with_no_vm_yet_carries_the_key(self, mac, standalone):
        """The import makes the VM itself; what goes on stdin is still the
        standalone istota.env, not create's state."""
        before = self._config_dir(mac)
        result = _import(mac)
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.state()["import_stdin"] == standalone.env_text
        assert self._config_dir(mac) == before

    def test_the_state_is_kept_in_a_directory_of_its_own(self, mac):
        _created(mac, "--port", "9090", "--no-setup")
        state = mac.home / ".config" / "istota-stack" / "istota.env"
        assert "PORT=9090\n" in state.read_text()
        assert not (mac.home / ".config" / "istota").exists()

    def test_a_state_file_at_the_old_path_is_read_and_left(self, mac):
        old = mac.home / ".config" / "istota" / "istota.env"
        old.parent.mkdir(parents=True)
        text = f"WORKSPACE={mac.home / 'Elsewhere'}\nPORT=9191\nTAG=v1.2.0\nREPO=\nSIGNING_KEY={SIGNING_KEY}\n"
        old.write_text(text)
        result = mac.run("status")
        assert result.returncode == 0, result.stderr
        assert "127.0.0.1:9191/istota" in result.stdout
        assert str(mac.home / "Elsewhere") in result.stdout
        assert _create(mac, "--no-setup").returncode == 0
        assert old.read_text() == text
        assert "PORT=9191\n" in (mac.home / ".config" / "istota-stack" / "istota.env").read_text()

    def test_a_standalone_env_at_the_old_path_is_not_read_as_state(self, mac, standalone):
        """A key=value file with WORKSPACE in it is still not state when it
        carries the standalone install's names."""
        env = standalone.config.parent / "istota.env"
        env.write_text(f"ISTOTA_SECRET_KEY={KEY}\nWORKSPACE=/tmp/nowhere\nPORT=9393\n")
        result = mac.run("status")
        assert result.returncode == 0, result.stderr
        assert "http://127.0.0.1:8080/istota" in result.stdout
        assert "/tmp/nowhere" not in result.stdout


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="install.sh --local refuses root by design, and the Linux tier's container runs as root",
)
class TestInstallLocal:
    def test_it_installs_the_mac_scripts_and_runs_create(self, mac):
        result = subprocess.run(
            [BASH, str(REPO / "install.sh"), "--local", "--tag", "v1.2.0",
             "--signing-key", SIGNING_KEY, "--port", "8282"],
            capture_output=True, text=True, env=mac.env, input="", timeout=120,
            # No controlling terminal, so install.sh cannot reattach one.
            start_new_session=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        for name in ("istota-stack", "istota"):
            installed = mac.bin_dir / name
            assert os.access(installed, os.X_OK), name
        template = mac.data_dir / "istota.yaml"
        create = _limactl_create(mac)
        assert create[-1] == str(template)
        assert "--param=ISTOTA_TAG=v1.2.0" in create
        assert ".portForwards[0].hostPort = 8282" in create[create.index("--set") + 1]
        # The stubbed VM has no signed release to refresh them from.
        assert (mac.bin_dir / "istota-stack").read_text() == (REPO / "host" / "mac" / "istota-stack").read_text()
        assert ["setup", "--web", "--local"] in mac.stack_calls()

    def test_terminal_setup_is_passed_to_create(self, mac):
        result = subprocess.run(
            [BASH, str(REPO / "install.sh"), "--local", "--tag", "v1.2.0",
             "--signing-key", SIGNING_KEY, "--terminal-setup"],
            capture_output=True, text=True, env=mac.env, input="", timeout=120,
            start_new_session=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        setups = [c for c in mac.stack_calls() if c[:1] == ["setup"]]
        assert setups == [["setup", "--storage", "host-folder", "--ingress", "local",
                           "--hostname", "localhost:8080"]]

    def test_scripts_only_makes_no_vm(self, mac):
        result = subprocess.run(
            [BASH, str(REPO / "install.sh"), "--local", "--scripts-only"],
            capture_output=True, text=True, env=mac.env, input="", timeout=120, start_new_session=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (mac.bin_dir / "istota").read_text() == MAC_SHIM.read_text()
        assert (mac.data_dir / "istota.yaml").read_text() == TEMPLATE.read_text()
        assert mac.calls("limactl") == [] and mac.calls("git") == []

    def test_scripts_only_is_the_macs(self, mac):
        result = subprocess.run([BASH, str(REPO / "install.sh"), "--server", "--scripts-only"],
                                capture_output=True, text=True, env=mac.env, input="", timeout=60)
        assert result.returncode != 0 and "--scripts-only goes with --local" in result.stdout + result.stderr

    @pytest.mark.parametrize("args,branch", [((), "main"), (("--tag", "v1.3.0"), "v1.3.0")])
    def test_scripts_only_from_a_pipe_takes_main_or_the_release_named(self, mac, args, branch):
        """The stubbed curl fails, so what it was asked for is what is held;
        with a file:// source the copies land, with the release they belong to."""
        script = (REPO / "install.sh").read_text()
        command = [BASH, "-s", "--", "--local", "--scripts-only", *args]
        asked = subprocess.run(command, capture_output=True, text=True, env=mac.env, input=script, timeout=120,
                               cwd=mac.root, start_new_session=True)
        assert asked.returncode != 0
        assert mac.calls("curl")[0][1] == (
            f"https://raw.githubusercontent.com/istota-project/istota/{branch}/host/mac/istota-stack")
        (mac.root / "stubs" / "curl").unlink()
        done = subprocess.run(command, capture_output=True, text=True, input=script, timeout=120, cwd=mac.root,
                              env={**mac.env, "ISTOTA_RAW_URL": REPO.as_uri()}, start_new_session=True)
        assert done.returncode == 0, done.stdout + done.stderr
        assert (mac.bin_dir / "istota").read_text() == MAC_SHIM.read_text()
        version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
        assert (mac.data_dir / "scripts-release").read_text() == f"v{version}\n"
        assert not list(mac.data_dir.glob(".scripts-release*"))

    def test_it_refuses_a_machine_that_is_not_an_apple_silicon_mac(self, mac):
        mac.set(system="Linux")
        result = subprocess.run(
            [BASH, str(REPO / "install.sh"), "--local", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY],
            capture_output=True, text=True, env=mac.env, input="", timeout=60,
            start_new_session=True,
        )
        assert result.returncode != 0
        assert mac.calls("limactl") == []
        assert not (mac.bin_dir / "istota-stack").exists()


# --- appliance mode: a VM from a release directory ------------------------------

APPLIANCE_TAG = "v1.3.0"
RELEASE_MOUNT = "/mnt/istota-release"
APPLIANCE_RAW_NAME = f"istota-appliance-{APPLIANCE_TAG}.raw"


def _canonical(doc: dict) -> str:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def _sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ssh_keygen(*args: str) -> None:
    subprocess.run(["ssh-keygen", "-q", *args], check=True, capture_output=True, timeout=30)


@dataclass
class ReleaseDir:
    """A release directory as the app unpacks one, `release/<tag>/`, inside
    the release root the VM mounts read-only."""

    root: Path
    dir: Path
    key: Path
    public: str

    def file(self, name: str) -> Path:
        return self.dir / name.replace("TAG", self.dir.name)

    def sign(self, doc: dict, key: Path | None = None) -> None:
        manifest = self.file("images-TAG.json")
        manifest.write_text(_canonical(doc))
        Path(f"{manifest}.sig").unlink(missing_ok=True)
        _ssh_keygen("-Y", "sign", "-f", str(key or self.key), "-n", "istota-images", str(manifest))

    def manifest(self) -> dict:
        return {
            "tag": self.dir.name,
            "archive_sha256": _sha256(self.file("images-TAG.tar")),
            "appliance_sha256": _sha256(self.file("istota-appliance-TAG.raw.zst")),
            "images": [],
            "claude_code_version": "2.1.296",
        }


def _release_dir(tmp_path: Path, tag: str = APPLIANCE_TAG) -> ReleaseDir:
    key = tmp_path / "release_key"
    if not key.exists():
        _ssh_keygen("-t", "ed25519", "-N", "", "-C", "releases", "-f", str(key))
    root = tmp_path / "app" / "release"
    directory = root / tag
    directory.mkdir(parents=True)
    release = ReleaseDir(root, directory, key, Path(f"{key}.pub").read_text().strip())
    release.file("istota-TAG.bundle").write_bytes(b"a git bundle\n")
    release.file("istota-appliance-TAG.raw.zst").write_bytes(b"the appliance disk, compressed\n")
    release.file("images-TAG.tar").write_bytes(b"docker save output\n")
    release.sign(release.manifest())
    return release


@pytest.fixture
def release(tmp_path) -> ReleaseDir:
    return _release_dir(tmp_path)


def _appliance_create(mac: Mac, release: ReleaseDir, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
    return mac.run("create", "--appliance", str(release.dir), "--signing-key", release.public, *args, **extra_env)


def _staged_raw(mac: Mac) -> Path:
    return mac.home / ".lima" / "_istota-appliance" / APPLIANCE_RAW_NAME


def _made_vm(mac: Mac) -> bool:
    return any(c[:1] == ["create"] for c in mac.calls("limactl"))


def _state_text(mac: Mac) -> str:
    return (mac.home / ".config" / "istota-stack" / "istota.env").read_text()


class TestAnApplianceRecoversFromItsReleases:
    """A VM made from a release directory: the releases on this Mac decide
    what a new one is made from, whatever the running VM reports."""

    @pytest.fixture
    def made(self, mac, release):
        assert _appliance_create(mac, release).returncode == 0
        _back_up(mac)
        return mac

    @staticmethod
    def _reports(mac: Mac, **values: str) -> None:
        mac.set(vm={**mac.state()["vm"], **values})

    @staticmethod
    def _restore(mac: Mac, release: ReleaseDir, *args: str) -> subprocess.CompletedProcess:
        return mac.run("restore", "--appliance", str(release.dir), *args, stdin="istota\n")

    @pytest.mark.parametrize("unsigned", ["", "1"])
    def test_a_tag_with_no_release_here_does_not_stop_a_restore(self, made, release, unsigned):
        self._reports(made, tag="v999.0.0", unsigned=unsigned)
        made.calls_path.unlink()
        result = self._restore(made, release)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=IMAGE={_staged_raw(made)}" in _limactl_create(made)
        assert "v999.0.0" not in _state_text(made)
        assert f"reports v999.0.0, and the new VM gets {APPLIANCE_TAG}" in result.stdout

    def test_a_key_nothing_vouches_for_does_not_stop_a_restore(self, made, release, tmp_path):
        _vm_trusts(made, rotation_records.pub(rotation_records.keygen(tmp_path / "other_key")))
        made.calls_path.unlink()
        result = self._restore(made, release)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={release.public}" in _limactl_create(made)

    def test_an_update_from_a_release_records_that_release(self, made, release):
        newer = TestUpdateFromARelease._another(release.root / "v1.4.0")
        made.set(update_tag="v999.0.0")
        assert made.run("update", "--appliance", str(newer)).returncode == 0
        state = _state_text(made)
        assert "DEPLOYED_TAG=v1.4.0\n" in state and f"APPLIANCE={_resolved(newer)}\n" in state

    def test_a_newer_release_that_is_here_still_stops_an_older_one(self, made, release):
        TestUpdateFromARelease._another(release.root / "v1.4.0")
        self._reports(made, tag="v1.4.0")
        made.calls_path.unlink()
        result = self._restore(made, release)
        assert result.returncode == 78 and "last ran v1.4.0" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))


class TestADestroyForgetsTheRelease:
    """A plain destroy keeps where the workspace is and drops the release and
    the key the VM ran on, so the next VM starts from this Mac's own."""

    def test_the_state_keeps_the_workspace_alone_of_the_two(self, mac):
        _created(mac)
        before = _state_text(mac)
        assert "DEPLOYED_TAG=v1.2.0\n" in before
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        after = _state_text(mac)
        assert [line for line in before.splitlines() if line.startswith("WORKSPACE=")][0] in after.splitlines()
        for name in ("DEPLOYED_TAG", "DEPLOYED_UNSIGNED", "UNSIGNED_OK", "SIGNING_KEY"):
            assert f"{name}=" not in after, name

    def test_a_restore_after_it_installs_the_newest_release(self, mac):
        """Not the one the VM was first made from, whose schema may be older
        than the backups'."""
        _created(mac)
        assert mac.run("update", "v1.3.0").returncode == 0
        _back_up(mac)
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        mac.set(ls_remote="".join(f"{0:040x}\trefs/tags/{t}\n" for t in ("v1.2.0", "v1.10.0", "v1.3.0")))
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [c for c in mac.stack_calls() if c[:1] == ["update"]] == [["update", "v1.10.0"]]

    def test_a_destroy_not_confirmed_keeps_them(self, mac):
        _created(mac)
        before = _state_text(mac)
        assert mac.run("destroy", stdin="no\n").returncode != 0
        assert _state_text(mac) == before

    @pytest.mark.parametrize("verb", ["create", "restore"])
    def test_a_recorded_newer_release_does_not_outlive_the_vm(self, mac, release, verb):
        assert _appliance_create(mac, release).returncode == 0
        _back_up(mac)
        state = mac.home / ".config" / "istota-stack" / "istota.env"
        state.write_text(state.read_text().replace(f"DEPLOYED_TAG={APPLIANCE_TAG}", "DEPLOYED_TAG=v999.0.0"))
        assert mac.run("destroy", stdin="istota\n").returncode == 0
        result = mac.run(verb, "--appliance", str(release.dir), "--signing-key", release.public, stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr


class TestCreateFromARelease:
    """`create --appliance DIR`: the VM from the release directory's appliance
    disk, with no network. The disk is unpacked here, sparse, after the signed
    manifest vouches for it; the VM mounts the release root read-only and
    installs the release from its bundle and images archive."""

    def test_it_makes_the_vm_from_the_appliance_disk(self, mac, release):
        result = _appliance_create(mac, release, "--port", "8181", "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        raw = _staged_raw(mac)
        (unpack,) = mac.calls("zstd")
        assert unpack[unpack.index("-o") + 1] == str(raw)
        assert _resolved(release.file("istota-appliance-TAG.raw.zst")) in unpack
        assert "--sparse" in unpack

        create = _limactl_create(mac)
        assert f"--param=IMAGE={raw}" in create
        assert f"--param=RELEASE_DIR={_resolved(release.root)}" in create
        assert f"--param=ISTOTA_TAG={APPLIANCE_TAG}" in create
        assert f"--param=RELEASE_SIGNING_KEY={release.public}" in create
        expression = create[create.index("--set") + 1]
        # The appliance alone: base's Debian images would be downloaded beside it.
        assert f'.images = [{{"location": "{raw}", "arch": "aarch64"}}]' in expression
        assert 'del(.mounts[] | select(.mountPoint == "/mnt/istota-repo"))' in expression
        assert "/mnt/istota-release" not in expression
        assert create[-1] == str(TEMPLATE)
        # Lima copies the disk into the instance; the unpacked copy goes.
        assert not raw.exists()

    def test_it_asks_no_network(self, mac, release):
        assert _appliance_create(mac, release, "--no-setup").returncode == 0
        assert mac.calls("git") == []

    def test_the_release_is_installed_from_the_mounted_directory(self, mac, release):
        result = _appliance_create(mac, release, "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        assert mac.stack_calls()[2] == [
            "update", APPLIANCE_TAG,
            "--bundle", f"{RELEASE_MOUNT}/{APPLIANCE_TAG}/istota-{APPLIANCE_TAG}.bundle",
            "--images", f"{RELEASE_MOUNT}/{APPLIANCE_TAG}",
        ]

    def test_host_env_marks_the_desktop_app(self, mac, release):
        assert _appliance_create(mac, release, "--port", "8181", "--no-setup").returncode == 0
        (written,) = [c for c in mac.stack_calls() if c[:1] == ["host-env"] and len(c) > 2]
        assert written[1:] == [
            "STORAGE=host-folder", "INGRESS=local", "HOST_LOOPBACK_BLOCK=1",
            "HOST_GATEWAY_ADDR=192.168.5.2", "LOCAL_FORWARD_PORT=8181",
            "ISTOTA_DESKTOP_APP=1", f"RELEASE_SIGNING_KEY={release.public}",
        ]

    def test_a_rerun_takes_the_recorded_release_directory(self, mac, release):
        assert _appliance_create(mac, release, "--no-setup").returncode == 0
        assert f"APPLIANCE={_resolved(release.dir)}\n" in _state_text(mac)
        mac.set(instance=None)
        mac.calls_path.unlink()
        result = mac.run("create", "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(a.startswith("--param=IMAGE=") for a in _limactl_create(mac))
        assert mac.calls("git") == []

    def test_a_disk_below_the_appliances_size_is_raised_to_it(self, mac, release):
        """Lima grows a raw disk to `--disk` and refuses to shrink one
        (measured, Lima 2.2.1: "disk shrinking is not supported")."""
        mac.set(raw_size=40 * 1024 ** 3)
        result = _appliance_create(mac, release, "--disk", "20", "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _size(_limactl_create(mac))[2] == "40"
        assert "40 GiB" in result.stdout

    def test_a_larger_disk_is_left_for_lima_to_grow(self, mac, release):
        mac.set(raw_size=40 * 1024 ** 3)
        assert _appliance_create(mac, release, "--disk", "80", "--no-setup").returncode == 0
        assert _size(_limactl_create(mac))[2] == "80"


class TestAReleaseThatDoesNotVerify:
    """The disk is booted only when the release's manifest, signed by the key
    this VM will trust, names this tag and this disk's digest. Each refusal
    comes before anything is unpacked or made."""

    def _refused(self, mac: Mac, result: subprocess.CompletedProcess, code: int = 65) -> None:
        assert result.returncode == code, result.stdout + result.stderr
        assert mac.calls("zstd") == []
        assert not _made_vm(mac)
        assert not _staged_raw(mac).exists()

    def test_a_manifest_signed_by_another_key_is_refused(self, mac, release, tmp_path):
        other = tmp_path / "other_key"
        _ssh_keygen("-t", "ed25519", "-N", "", "-C", "other", "-f", str(other))
        release.sign(release.manifest(), key=other)
        self._refused(mac, _appliance_create(mac, release))

    def test_a_manifest_for_another_tag_is_refused(self, mac, release):
        release.sign({**release.manifest(), "tag": "v9.9.9"})
        self._refused(mac, _appliance_create(mac, release))

    def test_a_disk_that_is_not_the_manifests_is_refused(self, mac, release):
        release.file("istota-appliance-TAG.raw.zst").write_bytes(b"another disk\n")
        self._refused(mac, _appliance_create(mac, release))

    def test_a_manifest_naming_no_disk_is_refused(self, mac, release):
        doc = release.manifest()
        del doc["appliance_sha256"]
        release.sign(doc)
        self._refused(mac, _appliance_create(mac, release))

    def test_an_unsigned_manifest_is_refused(self, mac, release):
        Path(f"{release.file('images-TAG.json')}.sig").unlink()
        self._refused(mac, _appliance_create(mac, release), code=78)

    @pytest.mark.parametrize("missing", [
        "istota-TAG.bundle", "istota-appliance-TAG.raw.zst", "images-TAG.tar", "images-TAG.json",
    ])
    def test_a_directory_missing_a_file_is_refused(self, mac, release, missing):
        release.file(missing).unlink()
        result = _appliance_create(mac, release)
        self._refused(mac, result, code=78)
        assert missing.replace("TAG", APPLIANCE_TAG) in result.stderr

    def test_no_zstd_is_refused_first(self, mac, release):
        import shutil

        if shutil.which("zstd", path="/usr/bin:/bin:/usr/sbin:/sbin"):
            pytest.skip("this machine has a zstd in the system directories")
        (mac.root / "stubs" / "zstd").unlink()
        self._refused(mac, _appliance_create(mac, release), code=69)

    def test_a_failed_unpack_makes_no_vm(self, mac, release):
        mac.set(zstd_rc=1)
        result = _appliance_create(mac, release)
        assert result.returncode == 1, result.stdout + result.stderr
        assert not _made_vm(mac)


class TestTheReleaseDirectorysOptions:
    def test_a_checkout_and_a_release_directory_are_not_both_taken(self, mac, release):
        result = _appliance_create(mac, release, "--repo", str(REPO))
        assert result.returncode == 64, result.stdout + result.stderr
        assert not _made_vm(mac)

    def test_a_tag_that_is_not_the_directorys_is_refused(self, mac, release):
        result = _appliance_create(mac, release, "--tag", "v1.2.0")
        assert result.returncode == 64, result.stdout + result.stderr
        assert not _made_vm(mac)

    def test_the_same_tag_is_accepted(self, mac, release):
        assert _appliance_create(mac, release, "--tag", APPLIANCE_TAG, "--no-setup").returncode == 0

    def test_a_directory_not_named_for_a_tag_is_refused(self, mac, tmp_path):
        release = _release_dir(tmp_path, tag="latest build")
        result = _appliance_create(mac, release)
        assert result.returncode == 64, result.stdout + result.stderr
        assert not _made_vm(mac)

    def test_a_release_root_that_is_the_home_is_refused(self, mac, release):
        """The VM mounts the directory above the release, read-only; the home
        would hand it every Mac file."""
        moved = mac.home / APPLIANCE_TAG
        release.dir.rename(moved)
        result = mac.run("create", "--appliance", str(moved), "--signing-key", release.public)
        assert result.returncode == 78, result.stdout + result.stderr
        assert not _made_vm(mac)

    def test_a_workspace_inside_the_release_root_is_refused(self, mac, release):
        result = _appliance_create(mac, release, "--workspace", str(release.root / "ws"))
        assert result.returncode == 78, result.stdout + result.stderr
        assert not _made_vm(mac)

    def test_a_newer_release_already_deployed_is_refused(self, mac, release):
        """A VM made again from an older release would meet a database a newer
        one migrated (SchemaTooNew)."""
        state = mac.home / ".config" / "istota-stack" / "istota.env"
        state.parent.mkdir(parents=True)
        state.write_text(f"WORKSPACE={mac.home / 'Istota'}\nDEPLOYED_TAG=v1.4.0\nDEPLOYED_UNSIGNED=\n")
        result = _appliance_create(mac, release)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "v1.4.0" in result.stderr
        assert not _made_vm(mac)


class TestOtherSourcesMountNoRelease:
    def test_a_server_vm_has_no_desktop_app_marker(self, mac):
        _created(mac, "--no-setup")
        assert "ISTOTA_DESKTOP_APP" not in json.dumps(mac.stack_calls())
        assert "APPLIANCE=\n" in _state_text(mac)


class TestUpdateFromARelease:
    """`update --appliance DIR`: the VM's own update, from the bundle and
    images of a newer release directory in the root the VM already mounts."""

    @pytest.fixture
    def made(self, mac, release):
        assert _appliance_create(mac, release, "--no-setup").returncode == 0
        mac.calls_path.unlink()
        return mac

    @staticmethod
    def _another(directory: Path) -> Path:
        directory.mkdir(parents=True)
        tag = directory.name
        for name in (f"istota-{tag}.bundle", f"images-{tag}.tar", f"images-{tag}.json",
                     f"images-{tag}.json.sig"):
            (directory / name).write_text("x")
        return directory

    def test_it_installs_the_newer_release_from_the_mount(self, made, release):
        newer = self._another(release.root / "v1.4.0")
        result = made.run("update", "--appliance", str(newer))
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.stack_calls()[0] == [
            "update", "v1.4.0",
            "--bundle", f"{RELEASE_MOUNT}/v1.4.0/istota-v1.4.0.bundle",
            "--images", f"{RELEASE_MOUNT}/v1.4.0",
        ]
        state = _state_text(made)
        assert f"APPLIANCE={_resolved(newer)}\n" in state
        assert "DEPLOYED_TAG=v1.4.0\n" in state

    def test_a_directory_outside_the_mounted_root_is_refused(self, made, tmp_path):
        elsewhere = self._another(tmp_path / "elsewhere" / "v1.4.0")
        result = made.run("update", "--appliance", str(elsewhere))
        assert result.returncode == 78, result.stdout + result.stderr
        assert made.stack_calls() == []

    def test_a_failed_update_records_nothing(self, made, release):
        newer = self._another(release.root / "v1.4.0")
        made.set(update_rc=65)
        result = made.run("update", "--appliance", str(newer))
        assert result.returncode == 65
        assert f"APPLIANCE={_resolved(release.dir)}\n" in _state_text(made)

    def test_an_older_release_is_refused(self, made, release):
        """The database a newer release migrated may not open on an older
        one (SchemaTooNew), and the VM's update has no schema check (ISSUE-940)."""
        older = self._another(release.root / "v1.2.0")
        result = made.run("update", "--appliance", str(older))
        assert result.returncode == 78, result.stdout + result.stderr
        assert APPLIANCE_TAG in result.stderr
        assert made.stack_calls() == []
        assert f"APPLIANCE={_resolved(release.dir)}\n" in _state_text(made)

    def test_an_unsigned_deployed_tag_is_not_ordered(self, made, release):
        made.set(vm={**made.state()["vm"], "tag": "main-0a1b2c3", "unsigned": "1"})
        state = made.home / ".config" / "istota-stack" / "istota.env"
        state.write_text(state.read_text().replace("DEPLOYED_UNSIGNED=\n", "DEPLOYED_UNSIGNED=1\n"))
        older = self._another(release.root / "v1.2.0")
        assert made.run("update", "--appliance", str(older)).returncode == 0
        assert made.stack_calls()[0][:2] == ["update", "v1.2.0"]

    def test_an_update_read_back_from_nowhere_still_records_its_release(self, made, release):
        newer = self._another(release.root / "v1.4.0")
        made.set(probe_rc=1)
        result = made.run("update", "--appliance", str(newer))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "DEPLOYED_TAG=v1.4.0\n" in _state_text(made)

    def test_the_release_rolled_back_to_installs_again(self, made, release):
        newer = self._another(release.root / "v1.4.0")
        assert made.run("update", "--appliance", str(newer)).returncode == 0
        assert made.run("rollback").returncode == 0
        made.calls_path.unlink()
        result = made.run("update", "--appliance", str(release.dir))
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.stack_calls()[0][:2] == ["update", APPLIANCE_TAG]

    def test_a_vm_made_from_a_release_tag_has_no_release_mount(self, mac, release):
        _created(mac, "--no-setup")
        mac.calls_path.unlink()
        result = mac.run("update", "--appliance", str(release.dir))
        assert result.returncode == 78, result.stdout + result.stderr
        assert mac.stack_calls() == []


class TestRestoreFromARelease:
    @pytest.fixture
    def made(self, mac, release):
        assert _appliance_create(mac, release).returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        return mac

    def test_the_new_vm_is_made_from_the_release_directory(self, made):
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(a.startswith("--param=IMAGE=") for a in _limactl_create(made))
        assert made.calls("git") == []

    def test_restore_takes_the_option_too(self, mac, release):
        _created(mac)
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", "--appliance", str(release.dir), "--signing-key", release.public,
                         stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(a.startswith("--param=IMAGE=") for a in _limactl_create(mac))

    def test_a_config_that_needs_claude_code_gets_the_local_layer(self, made):
        """No rebuild of the release: its images came from the archive, and
        Claude Code is the layer the VM installs on top of them."""
        made.set(check_image_rcs=[2])
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = made.stack_calls()
        check = calls.index(["check-image"])
        assert calls[check + 1] == ["local-layers"]
        assert [c for c in calls[check:] if c[:1] == ["update"]] == []

    @pytest.mark.parametrize("devboxes", [True, False])
    def test_devboxes_are_built_once_the_stack_is_up(self, made, devboxes):
        """No release carries their image, so the VM's `up` leaves them out
        (#1645). A build that fails is the restore's warning, not its failure."""
        made.set(devboxes=devboxes, forward_rc=1)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        vm = made.vm_calls()
        start = vm.index(["systemctl", "enable", "--now", "istota-stack"])
        assert [c for c in vm[start:] if c == ["istota-stack", "local-layers"]] == (
            [["istota-stack", "local-layers"]] if devboxes else [])
        assert ("WARNING: the devboxes" in result.stdout) is devboxes
        if devboxes:
            assert result.stdout.index("open http://") < result.stdout.index("WARNING: the devboxes")

    def test_create_builds_them_after_everything_it_still_had_to_do(self, made):
        """After the key's copy and the sign-in link, which an interrupted
        build would otherwise skip."""
        made.set(devboxes=True)
        result = made.run("create", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert made.vm_calls()[-1] == ["istota-stack", "local-layers"]
        assert ["istota-stack", "exec", "cat", "/data/.secret_key"] in made.vm_calls()

    def test_the_restored_install_becomes_the_apps(self, made):
        """The backup is a command-line install's: its config has no login
        codes and its .env an older cookie setting. `setup --desktop-app` adds
        what a new app install has, before the stack starts."""
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        vm = made.vm_calls()
        adopt = vm.index(["istota-stack", "setup", "--desktop-app"])
        assert vm.index(["istota-stack", "restore"]) < adopt
        assert adopt < vm.index(["systemctl", "enable", "--now", "istota-stack"])

    def test_an_install_that_cannot_become_the_apps_still_starts(self, made):
        made.set(setup_rc=1)
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" in result.stdout and "setup --desktop-app" in result.stdout
        assert ["systemctl", "enable", "--now", "istota-stack"] in made.vm_calls()

    def test_a_release_that_does_not_verify_is_refused_before_the_old_vm_goes(self, made, release):
        release.file("istota-appliance-TAG.raw.zst").write_bytes(b"another disk\n")
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 65, result.stdout + result.stderr
        assert not any(c[:1] in (["delete"], ["create"]) for c in made.calls("limactl"))


class TestImportStandaloneTakesARelease:
    def test_the_option_is_one_of_creates(self, mac, release):
        result = mac.run("import-standalone", "--appliance", str(release.dir), "--signing-key", release.public)
        # No standalone install here: refused before any VM, and not for the option.
        assert result.returncode == 78, result.stdout + result.stderr
        assert "no standalone install" in result.stderr

    def test_the_imported_install_becomes_the_apps(self, mac, release, standalone):
        result = mac.run("import-standalone", "--appliance", str(release.dir), "--signing-key", release.public)
        assert result.returncode == 0, result.stdout + result.stderr
        vm = mac.vm_calls()
        adopt = vm.index(["istota-stack", "setup", "--desktop-app"])
        assert vm.index(["istota-stack", "import-standalone", STAGED, "--hostname", "localhost:8080"]) < adopt
        assert adopt < vm.index(["systemctl", "enable", "--now", "istota-stack"])

    def test_an_import_from_a_release_tag_is_left_as_it_was(self, mac, standalone):
        assert _import(mac).returncode == 0
        assert not any(c[:2] == ["setup", "--desktop-app"] for c in mac.stack_calls())


class TestTheSetupInTheApp:
    """`--web-setup-in-app`: the app shows the setup page in its own window,
    so create prints its address on a line of its own once the page answers,
    and opens no browser."""

    def test_the_address_is_printed_once_the_page_answers(self, mac, release):
        mac.set(page_states=["", "locked"], setup_web_sleep=4)
        result = _appliance_create(mac, release, "--web-setup-in-app")
        assert result.returncode == 0, result.stdout + result.stderr
        lines = [line for line in result.stdout.splitlines() if line.startswith("ISTOTA_SETUP_URL=")]
        assert lines == ["ISTOTA_SETUP_URL=http://127.0.0.1:8080/istota/setup#code=ABCDE-FGHJK-MNPQR-STVWX"]
        assert mac.calls("open") == []

    def test_a_terminal_is_not_a_reason_to_open_a_browser(self, mac, release):
        # A login already made, so the enrolment step asks nothing on the terminal.
        mac.set(page_states=["locked"], setup_web_sleep=4,
                auth_list="alice email=alice@example.com password_set=True disabled=False last_login=- live\n")
        rc, output = _run_in_terminal(
            mac, "create", "--appliance", str(release.dir), "--signing-key", release.public,
            "--web-setup-in-app", "--cpus", "4", "--memory", "4", "--disk", "40")
        assert rc == 0, output
        assert mac.calls("open") == []
        assert "ISTOTA_SETUP_URL=http://127.0.0.1:8080/istota/setup#code=" in output

    def test_without_it_no_address_line_is_printed(self, mac, release):
        mac.set(page_states=["locked"], setup_web_sleep=2)
        result = _appliance_create(mac, release)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_SETUP_URL=" not in result.stdout


class TestTheStateDirectoryFollowsXdg:
    def test_the_app_keeps_its_state_apart(self, mac, tmp_path):
        """The app runs the CLI with XDG_CONFIG_HOME under its own Application
        Support directory, so the command-line install's state is not touched."""
        app_config = tmp_path / "app-config"
        result = _create(mac, "--port", "9090", "--no-setup", XDG_CONFIG_HOME=str(app_config))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PORT=9090\n" in (app_config / "istota-stack" / "istota.env").read_text()
        assert not (mac.home / ".config" / "istota-stack").exists()


def _public_key(directory: Path, name: str) -> str:
    directory.mkdir(parents=True, exist_ok=True)
    key = directory / name
    _ssh_keygen("-t", "ed25519", "-N", "", "-C", "istota-releases", "-f", str(key))
    return Path(f"{key}.pub").read_text().strip()


def _fingerprint(public: str) -> str:
    listing = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", "-"], input=public + "\n",
                             capture_output=True, text=True, check=True, timeout=30).stdout
    return listing.split()[1]


@dataclass
class Rotation:
    """A Mac CLI from a release that rotated the project's key from `old` to
    `new`: `new` is its DEFAULT_SIGNING_KEY and `old`'s fingerprint its
    SUPERSEDED_SIGNING_KEYS, as a rotation writes them."""

    script: Path
    old: str
    new: str


def _rotated_cli(directory: Path, old: str, new: str) -> Rotation:
    import re

    text = MAC_CLI.read_text()
    text, defaults = re.subn(r"^DEFAULT_SIGNING_KEY='[^']*'$", lambda _: f"DEFAULT_SIGNING_KEY='{new}'",
                             text, flags=re.M)
    text, lists = re.subn(r"^SUPERSEDED_SIGNING_KEYS='[^']*'$",
                          lambda _: f"SUPERSEDED_SIGNING_KEYS='{_fingerprint(old)}'", text, flags=re.M)
    assert (defaults, lists) == (1, 1)
    script = directory / "rotated-istota-stack"
    script.write_text(text)
    return Rotation(script, old, new)


@pytest.fixture
def rotation(mac, tmp_path) -> Rotation:
    keys = tmp_path / "rotation"
    # The copy is not beside a template; the checkout's is the one it would find.
    mac.env["ISTOTA_LIMA_TEMPLATE"] = str(TEMPLATE)
    return _rotated_cli(keys, _public_key(keys, "old"), _public_key(keys, "new"))


def _set_recorded_key(mac: Mac, key: str) -> None:
    """A state file from before the read-back: it names the key create was
    given, whatever the VM moved to since."""
    path = mac.home / ".config" / "istota-stack" / "istota.env"
    lines = [line for line in path.read_text().splitlines() if not line.startswith("SIGNING_KEY=")]
    path.write_text("\n".join([*lines, f"SIGNING_KEY={key}"]) + "\n")


def _recorded_key(mac: Mac) -> str:
    return next(line.split("=", 1)[1] for line in _state_text(mac).splitlines()
                if line.startswith("SIGNING_KEY="))


def _host_env_writes(mac: Mac) -> list[list[str]]:
    return [c for c in mac.stack_calls() if c[:1] == ["host-env"] and len(c) > 2]


def _vm_trusts(mac: Mac, key: str) -> None:
    state = mac.state()
    state["vm"].setdefault("host_env", {})["RELEASE_SIGNING_KEY"] = key
    mac.set(vm=state["vm"])


def _serve_records(mac: Mac, directory: Path) -> None:
    """The rotation records in `directory`, in the VM's checkout."""
    mac.set(guest_files={f"{VM_SRC}/host/release-keys/{p.name}": p.read_text() for p in directory.iterdir()})


class TestARotationIsCheckedOnTheMac:
    """The records are the VM's and count by their signatures alone."""

    @pytest.fixture
    def keys(self, tmp_path) -> dict[str, Path]:
        directory = tmp_path / "chain"
        directory.mkdir()
        return {name: rotation_records.keygen(directory / name) for name in ("a", "b", "c")}

    @pytest.fixture
    def on_a(self, mac, keys):
        assert mac.run("create", "--tag", "v1.2.0", "--no-setup",
                       "--signing-key", rotation_records.pub(keys["a"])).returncode == 0
        return mac

    def _update(self, mac: Mac, key: Path) -> tuple[str, str]:
        mac.set(update_key=rotation_records.pub(key))
        result = mac.run("update", "v1.3.0")
        assert result.returncode == 0, result.stdout + result.stderr
        return _recorded_key(mac), result.stdout

    def test_a_chain_of_records_is_followed(self, on_a, keys, tmp_path):
        records = tmp_path / "records"
        rotation_records.write_record(records, 1, keys["a"], keys["b"])
        rotation_records.write_record(records, 2, keys["b"], keys["c"])
        _serve_records(on_a, records)
        recorded, _ = self._update(on_a, keys["c"])
        assert recorded == rotation_records.pub(keys["c"])

    def test_a_refreshed_release_after_a_rotation_is_checked_with_the_new_key(self, on_a, keys, tmp_path):
        rotation_records.write_record(tmp_path / "records", 1, keys["a"], keys["b"])
        _serve_records(on_a, tmp_path / "records")
        _sign_release(on_a, "v1.3.0", keys["b"])
        on_a.bin_dir.mkdir(parents=True)
        (on_a.bin_dir / "istota-stack").write_text(INSTALLED)
        self._update(on_a, keys["b"])
        assert (on_a.bin_dir / "istota-stack").read_text() == _served("host/mac/istota-stack")

    def test_a_key_with_no_record_is_not_recorded(self, on_a, keys):
        recorded, said = self._update(on_a, keys["b"])
        assert recorded == rotation_records.pub(keys["a"])
        assert rotation_records.fp(keys["b"]) in said and "was not recorded" in said

    @pytest.mark.parametrize("broken", ["from", "to", "missing", "extra-line", "gap"])
    def test_a_record_that_does_not_check_out_is_not_followed(self, on_a, keys, tmp_path, broken):
        records = tmp_path / "records"
        a, b, c = keys["a"], keys["b"], keys["c"]
        if broken == "from":
            rotation_records.write_record(records, 1, a, b, sign_from=c)
        elif broken == "to":
            rotation_records.write_record(records, 1, a, b, sign_to=c)
        elif broken == "missing":
            rotation_records.write_record(records, 1, a, b, unsigned=("from",))
        elif broken == "extra-line":
            text = (f"istota-release-key-rotation 1\nsequence 1\nfrom {rotation_records.fp(a)}\n"
                    f"to {rotation_records.pub(b)}\nmore\n")
            rotation_records.write_record(records, 1, a, b, text=text)
        else:
            rotation_records.write_record(records, 2, a, b)
        _serve_records(on_a, records)
        recorded, _ = self._update(on_a, b)
        assert recorded == rotation_records.pub(a)

    def test_a_record_signed_by_a_superseded_key_is_not_followed(self, mac, rotation, tmp_path):
        """The project moved from old to new; old signs nothing after that."""
        old = tmp_path / "rotation" / "old"
        other = rotation_records.keygen(tmp_path / "other")
        assert mac.run("create", "--tag", "v1.2.0", "--no-setup", "--signing-key", rotation.old,
                       script=rotation.script).returncode == 0
        rotation_records.write_record(tmp_path / "records", 1, old, other)
        _serve_records(mac, tmp_path / "records")
        mac.set(update_key=rotation_records.pub(other))
        assert mac.run("update", "v1.3.0", script=rotation.script).returncode == 0
        assert _recorded_key(mac) == rotation.old

    def test_trust_signer_on_this_mac_records_the_key_named(self, on_a, keys):
        key = rotation_records.pub(keys["b"])
        result = on_a.run("trust-signer", key)
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["trust-signer", key] in on_a.stack_calls()
        assert _recorded_key(on_a) == key

    def test_a_refused_trust_signer_records_nothing(self, on_a, keys):
        on_a.set(forward_rc=65)
        assert on_a.run("trust-signer", rotation_records.pub(keys["b"])).returncode == 65
        assert _recorded_key(on_a) == rotation_records.pub(keys["a"])

    def test_create_records_a_key_named_with_signing_key(self, on_a, keys):
        key = rotation_records.pub(keys["b"])
        _vm_trusts(on_a, key)
        assert on_a.run("create", "--no-setup", "--signing-key", key).returncode == 0
        assert _recorded_key(on_a) == key

    def test_restore_waits_for_the_key_to_be_named(self, on_a, keys):
        assert on_a.run("create").returncode == 0
        _back_up(on_a)
        _vm_trusts(on_a, rotation_records.pub(keys["b"]))
        on_a.calls_path.unlink()
        result = on_a.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "--signing-key" in result.stderr and rotation_records.fp(keys["b"]) in result.stderr
        assert not any(c[:1] == ["delete"] for c in on_a.calls("limactl"))


class TestAnUnsignedTagIsRecordedOnlyWhereItWasAskedFor:
    """A new VM installs a tag recorded as unsigned with no signature check."""

    @pytest.fixture
    def made(self, mac):
        _created(mac)
        _back_up(mac)
        return mac

    def test_one_the_mac_never_asked_for_is_not_recorded(self, made):
        made.set(vm={**made.state()["vm"], "tag": "v9.0.0", "unsigned": "1"})
        made.calls_path.unlink()
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "v9.0.0" in result.stderr and "--tag" in result.stderr
        assert not any(c[:1] == ["delete"] for c in made.calls("limactl"))
        assert "DEPLOYED_TAG=v1.2.0\nDEPLOYED_UNSIGNED=\n" in _state_text(made)

    def test_a_rollback_to_one_asked_for_earlier_is_recorded(self, made):
        assert made.run("update", "--unsigned", "latest").returncode == 0
        assert made.run("update", "v1.3.0").returncode == 0
        assert made.run("rollback").returncode == 0
        made.calls_path.unlink()
        result = made.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert ["update", "--unsigned", "latest"] in made.stack_calls()

    def test_a_deployed_tag_that_is_no_tag_name_is_not_recorded(self, made):
        made.set(vm={**made.state()["vm"], "tag": "../../elsewhere"})
        assert made.run("create", "--no-setup").returncode == 0
        assert "DEPLOYED_TAG=v1.2.0\n" in _state_text(made)


class TestTheReleaseKeyIsReadBack:
    """The VM follows a key rotation on its own during `update`, so the key
    it trusts is read back with the deployed tag: a later `restore` or
    `create` of a new VM trusts the key the VM moved to, not the one this Mac
    was first given (release-key-rotation, Stage 6). It is recorded when this
    Mac can check the way there (TestARotationIsCheckedOnTheMac)."""

    @pytest.fixture
    def rotated(self, mac, tmp_path) -> tuple[Mac, str]:
        """A made VM on key a, and the record that leads from it to key b."""
        a, b = (rotation_records.keygen(tmp_path / name) for name in ("key_a", "key_b"))
        assert mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation_records.pub(a)).returncode == 0
        rotation_records.write_record(tmp_path / "records", 1, a, b)
        _serve_records(mac, tmp_path / "records")
        return mac, rotation_records.pub(b)

    def test_an_update_that_rotated_the_key_records_the_new_one(self, rotated):
        mac, new = rotated
        mac.set(update_key=new)
        result = mac.run("update", "v1.3.0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _recorded_key(mac) == new

    def test_a_refused_update_still_records_the_key_the_vm_moved_to(self, rotated):
        """An update with no release from the new key yet exits 65."""
        mac, new = rotated
        _vm_trusts(mac, new)
        mac.set(update_rc=65)
        result = mac.run("update")
        assert result.returncode == 65, result.stdout + result.stderr
        assert _recorded_key(mac) == new

    def test_create_records_the_key_the_vm_holds(self, mac):
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"tag": "v1.2.0", "host_env": {"RELEASE_SIGNING_KEY": PROJECT_KEY}})
        result = mac.run("create", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, "--no-setup")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _recorded_key(mac) == PROJECT_KEY
        assert not any("RELEASE_SIGNING_KEY" in " ".join(c) for c in _host_env_writes(mac))
        assert "--signing-key reaches only a new VM" in result.stdout

    def test_a_rotation_nothing_on_the_mac_watched_is_read_before_a_restore(self, rotated):
        """The role, or an update run in the VM, moved the key: restore reads
        it back before the old VM goes, and the new VM trusts it."""
        mac, new = rotated
        _back_up(mac)
        _vm_trusts(mac, new)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={new}" in _limactl_create(mac)
        assert _recorded_key(mac) == new

    def test_a_stopped_vm_keeps_the_recorded_key(self, mac):
        """Nothing to read: the recorded key stands, as it always did."""
        _created(mac)
        state = mac.state()
        state["vm"]["host_env"]["RELEASE_SIGNING_KEY"] = PROJECT_KEY
        mac.set(vm=state["vm"], instance={"name": "istota", "status": "Stopped"})
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={SIGNING_KEY}" in _limactl_create(mac)


class TestASupersededKey:
    """A key the project's releases rotated away from, recorded here or
    inherited from RELEASE_SIGNING_KEY, gives way to the project's key when
    no VM can be read; a VM that can be read is the authority instead."""

    def test_create_of_a_gone_vm_takes_the_projects_key_and_says_so(self, mac, rotation):
        result = mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation.old, "--no-setup",
                         script=rotation.script)
        assert result.returncode == 0, result.stdout + result.stderr
        # Given on the command line to a new VM, it is used as given.
        assert f"--param=RELEASE_SIGNING_KEY={rotation.old}" in _limactl_create(mac)
        mac.set(instance=None, vm={})
        mac.calls_path.unlink()
        result = mac.run("create", "--no-setup", script=rotation.script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={rotation.new}" in _limactl_create(mac)
        assert _fingerprint(rotation.old) in result.stdout and "rotated away from" in result.stdout
        assert _recorded_key(mac) == rotation.new

    def test_an_inherited_key_is_held_to_the_same_rule(self, mac, rotation):
        result = mac.run("create", "--tag", "v1.2.0", "--no-setup", script=rotation.script,
                         RELEASE_SIGNING_KEY=rotation.old)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={rotation.new}" in _limactl_create(mac)

    def test_restore_of_a_gone_vm_takes_the_projects_key(self, mac, rotation):
        assert mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation.old,
                       script=rotation.script).returncode == 0
        _back_up(mac)
        mac.set(instance=None, vm={})
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n", script=rotation.script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={rotation.new}" in _limactl_create(mac)
        assert result.stdout.count("rotated away from") == 1

    def test_restore_of_a_running_vm_keeps_the_key_it_trusts(self, mac, rotation):
        """A VM still on the old key runs a release that key signed; the new
        VM installs that release, so it trusts the same key, and its first
        update follows the rotation."""
        assert mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation.old,
                       script=rotation.script).returncode == 0
        _back_up(mac)
        mac.calls_path.unlink()
        result = mac.run("restore", stdin="istota\n", script=rotation.script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"--param=RELEASE_SIGNING_KEY={rotation.old}" in _limactl_create(mac)
        assert "rotated away from" not in result.stdout

    def test_it_never_goes_into_a_made_vms_host_env(self, mac, rotation):
        """host-env has no retired-key check: a made VM with no key (one made
        from a checkout) is given the project's key, not the superseded one."""
        assert mac.run("create", "--repo", str(REPO), "--no-setup", script=rotation.script).returncode == 0
        _set_recorded_key(mac, rotation.old)
        for given in ((), ("--signing-key", rotation.old)):
            mac.calls_path.unlink()
            result = mac.run("create", "--tag", "v1.3.0", "--no-setup", *given, script=rotation.script)
            assert result.returncode == 0, result.stdout + result.stderr
            write = _host_env_writes(mac)[0]
            assert f"RELEASE_SIGNING_KEY={rotation.new}" in write
            assert not any(rotation.old in arg for c in mac.stack_calls() for arg in c)
            state = mac.state()
            state["vm"]["host_env"].pop("RELEASE_SIGNING_KEY")
            mac.set(vm=state["vm"])

    def test_a_stale_signing_key_on_a_made_vm_is_no_change(self, mac, rotation):
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"tag": "v1.2.0", "host_env": {"RELEASE_SIGNING_KEY": rotation.new}})
        result = mac.run("create", "--tag", "v1.2.0", "--signing-key", rotation.old, "--no-setup",
                         script=rotation.script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "reaches only a new VM" not in result.stdout
        assert not any(rotation.old in arg for c in mac.stack_calls() for arg in c)
        assert _recorded_key(mac) == rotation.new

    def test_import_onto_a_made_vm_accepts_a_stale_signing_key(self, mac, standalone, rotation):
        mac.set(instance={"name": "istota", "status": "Running"},
                vm={"tag": "v1.2.0", "host_env": {"RELEASE_SIGNING_KEY": rotation.new}})
        assert mac.run("create", "--tag", "v1.2.0", "--no-setup", script=rotation.script).returncode == 0
        _set_recorded_key(mac, rotation.old)
        for key in (rotation.old, rotation.new):
            result = mac.run("import-standalone", "--tag", "v1.2.0", "--signing-key", key, "--dry-run",
                             script=rotation.script)
            assert result.returncode == 0, result.stdout + result.stderr
        result = mac.run("import-standalone", "--tag", "v1.2.0", "--signing-key", SIGNING_KEY, "--dry-run",
                         script=rotation.script)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "signing-key" in result.stderr


class TestTheApplianceIsVerifiedWithTheChosenKey:
    def test_a_superseded_recorded_key_verifies_against_the_projects(self, mac, release, tmp_path):
        """The release directory is signed by the key the project rotated to;
        the state still names the old one and there is no VM to ask."""
        old = _public_key(tmp_path / "rotation", "old")
        rotated = _rotated_cli(tmp_path / "rotation", old, release.public)
        mac.env["ISTOTA_LIMA_TEMPLATE"] = str(TEMPLATE)
        assert _appliance_create(mac, release, "--no-setup").returncode == 0
        _set_recorded_key(mac, old)
        mac.set(instance=None, vm={})

        unrotated = mac.run("create", "--no-setup")
        assert unrotated.returncode == 65, unrotated.stdout + unrotated.stderr

        mac.calls_path.unlink()
        result = mac.run("create", "--no-setup", script=rotated.script)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "signed by the release key" in result.stdout
        assert f"--param=RELEASE_SIGNING_KEY={release.public}" in _limactl_create(mac)
