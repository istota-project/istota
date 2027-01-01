"""`host/istota-stack`: release integrity (parity row 13) and the stack verbs.

`istota-stack update <tag>` is the only way new code reaches a VM, so what it
refuses is the boundary: a branch name, a lightweight tag, an unsigned tag, a
tag signed by any key but the one in `allowed_signers`, and a tag ref pointing
at another tag's object. Each refusal must leave `.env`, the checkout and the
running images as they were, which here means `.env`'s bytes, the checkout's
HEAD and no `build` or `up` reaching Docker.

The repository is built in the test with a signing key `ssh-keygen` makes on
the spot (`gpg.format=ssh`, an `allowed_signers` file); nothing reads the
user's keys or git configuration. `docker` is a stub on PATH that records its
argv and answers the few questions the script asks.

The negative controls are `scripts/test-stack-negative-control.sh`: verification
skipped, and verification against the user's own git configuration instead of
`allowed_signers`, each of which must turn named node ids here red.
`rollback-without-object-pin` re-verifies the previous tag in place of the
pinned tag object, which must turn exactly two `TestRollback` tests red. Its
`setup-web` controls do the same for `setup --web`: staging installed without
the `setup-done` marker, the code and certificate minted into staging rather
than root's `.setup/`, and no setup lock. Each must turn exactly its named
node ids in the setup classes red.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import re
import select
import shutil
import signal
import stat
import subprocess
import sys
import termios
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.support import parity, rotation
from tests.support.host_stubs import HeldLock, install_flock, install_nft_stub, stub_text, write_stub

REPO = Path(__file__).resolve().parent.parent
#: The script under test. The negative-control driver points this at a broken copy.
SCRIPT = Path(os.environ.get("ISTOTA_STACK_SCRIPT") or REPO / "host" / "istota-stack")

pytestmark = pytest.mark.skipif(
    shutil.which("ssh-keygen") is None or shutil.which("git") is None,
    reason="needs ssh-keygen and git",
)

# No verb asks the network for anything through curl unless a test says so.
CURL_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_CALLS.curl"
exit 7
"""

DOCKER_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_CALLS"
[ -z "${COMPOSE_IGNORE_ORPHANS:-}" ] || printf '%s\n' "$*" >> "$STUB_CALLS.ignore-orphans"
args=" $* "
# An image is missing when STUB_MISSING_IMAGES names it and no build since
# made it.
for ref in ${STUB_MISSING_IMAGES:-}; do
  grep -qxF -- "$ref" "$STUB_CALLS.built" 2>/dev/null && continue
  case "$args" in *" image inspect $ref "*|*" image inspect "*" $ref "*) exit 1 ;; esac
done
case " $* " in
  *" image inspect "*"chrome-version"*)
    # The Chrome version a browser image was built for (its label).
    printf '%s\n' "${STUB_CHROME_LABEL:-}"
    exit 0 ;;
  *" build "*)
    # What a build was told: ISTOTA_IMAGE as compose would read it, the
    # Dockerfile on stdin (`-`), and the tag it made. The arm below exits.
    echo "ISTOTA_IMAGE=${ISTOTA_IMAGE-unset}" >> "$STUB_CALLS.build-image"
    if [ "${!#}" = - ]; then cat > "$STUB_CALLS.dockerfile"; fi
    if [ -n "${STUB_BUILD_FAIL:-}" ]; then
      case "$args" in *"$STUB_BUILD_FAIL"*) echo "npm ERR! network request failed"; exit 1 ;; esac
    fi
    prev=""
    for a in "$@"; do
      if [ "$prev" = -t ] && [ "${STUB_BUILD_RC:-0}" = 0 ]; then
        echo "$a" >> "$STUB_CALLS.built"
        if [ -n "${STUB_BUILD_NEW_ID:-}" ]; then echo "$a=$STUB_BUILD_NEW_ID" >> "$STUB_CALLS.ids"; fi
      fi
      prev="$a"
    done
    # The devbox image is a compose build, whose tag no argument names.
    case "$args" in *" build devbox-"*)
      [ "${STUB_BUILD_RC:-0}" != 0 ] || echo "istota-devbox:${ISTOTA_TAG:-v0}" >> "$STUB_CALLS.built" ;;
    esac ;;
  *" image inspect "*"-cc "*)
    # No Claude Code layer exists, as on a server, unless a build made one or
    # STUB_CC_IMAGES names it; STUB_IMAGE_ENV_CC is its environment.
    ref="${!#}"; present=""
    for r in ${STUB_CC_IMAGES:-} $(cat "$STUB_CALLS.built" 2>/dev/null); do
      if [ "$r" = "$ref" ]; then present=1; fi
    done
    [ -n "$present" ] || exit 1
    if [ -n "${STUB_IMAGE_ENV_CC+set}" ]; then printf '%s\n' "$STUB_IMAGE_ENV_CC"; fi
    exit 0 ;;
esac
case "$args" in
  *" setup --web "*)
    # The setup server: snapshot what root handed it, run STUB_DURING while it
    # "serves", then write what a finished (or a failed) run leaves behind.
    vm=""; prev=""
    for a in "$@"; do
      if [ "$prev" = -v ] && [ "${a%:/vm}" != "$a" ]; then vm="${a%:/vm}"; fi
      prev="$a"
    done
    echo "read-only=${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS"
    rm -rf "$STUB_CALLS.staging" "$STUB_CALLS.setup-dir"
    cp -Rp "$vm" "$STUB_CALLS.staging"
    cp -Rp "$ISTOTA_STACK_DIR/.setup" "$STUB_CALLS.setup-dir"
    if [ -n "${STUB_DURING:-}" ]; then
      # Unset for the child: a second setup run that is not refused must not
      # start a third. Its pid is the "container": `rm -f istota-setup-web`
      # kills it, as removing the real one ends the server.
      env -u STUB_DURING bash -c "$STUB_DURING" > "$STUB_CALLS.during" 2>&1 &
      echo "$!" > "$STUB_CALLS.server-pid"
      wait "$!"
      echo "rc=$?" >> "$STUB_CALLS.during"
    fi
    if [ -n "${STUB_CONFIG:-}" ]; then printf '%s' "$STUB_CONFIG" > "$ISTOTA_CONFIG_DIR/config.toml"; fi
    if [ -n "${STUB_SETUP_DONE:-}" ]; then
      printf '%s' "${STUB_STAGED_ENV:-}" > "$vm/.env"
      printf '%s' "${STUB_STAGED_HOST_ENV:-}" > "$vm/host.env"
      : > "$vm/setup-done"
    fi
    exit "${STUB_SETUP_RC:-0}" ;;
  *" setup --snapshot "*)
    echo "snapshot read-only=${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS"
    # What a re-run did before its snapshot: the stack-env backup.
    for d in "$ISTOTA_STACK_DIR"/backups/setup-*; do
      if [ -d "$d" ]; then echo "snapshot after a backup" >> "$STUB_CALLS"; break; fi
    done
    [ "${STUB_SNAPSHOT_RC:-0}" != 0 ] || mkdir "$ISTOTA_CONFIG_DIR/.setup-rerun"
    exit "${STUB_SNAPSHOT_RC:-0}" ;;
  *" setup --restore "*)
    echo "restore read-only=${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS"
    if [ -n "${STUB_SLOW_RESTORE:-}" ]; then touch "$STUB_CALLS.restoring"; sleep 2; fi
    [ "${STUB_RESTORE_SNAPSHOT_RC:-0}" != 0 ] || rm -rf "$ISTOTA_CONFIG_DIR/.setup-rerun"
    exit "${STUB_RESTORE_SNAPSHOT_RC:-0}" ;;
  *" rm -f istota-setup-web ")
    if [ -f "$STUB_CALLS.server-pid" ]; then kill "$(cat "$STUB_CALLS.server-pid")" 2>/dev/null; fi
    exit 0 ;;
  *" container inspect istota-setup-web ") exit "${STUB_NO_SETUP_CONTAINER:-0}" ;;
  *" stop ")
    # Whether a code was minted while the stack still held the port.
    if [ -e "$ISTOTA_STACK_DIR/.setup/code" ]; then echo "stopped after the mint" >> "$STUB_CALLS"; fi ;;
  *" migrate restore-workspace"*)
    cat > "$STUB_CALLS.stdin"
    vm=""; prev=""
    for a in "$@"; do
      if [ "$prev" = -v ] && [ "${a%:/vm}" != "$a" ]; then vm="${a%:/vm}"; fi
      prev="$a"
    done
    if [ -n "$vm" ] && [ -n "${STUB_RESTORED_STACK_ENV:-}" ]; then printf '%s' "$STUB_RESTORED_STACK_ENV" > "$vm/stack.env"; fi
    if [ -n "$vm" ] && [ -n "${STUB_RESTORED_HOST_ENV:-}" ]; then printf '%s' "$STUB_RESTORED_HOST_ENV" > "$vm/host.env"; fi
    exit "${STUB_RESTORE_RC:-0}" ;;
  *" istota push "*)
    echo "push read-only=${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS"
    cat > "$STUB_CALLS.stdin"
    echo "Key ID: stub-key-id"
    exit "${STUB_PUSH_RC:-0}" ;;
  *" migrate import-standalone"*)
    cat > "$STUB_CALLS.stdin"
    vm=""; prev=""
    for a in "$@"; do
      if [ "$prev" = -v ] && [ "${a%:/vm}" != "$a" ]; then vm="${a%:/vm}"; fi
      prev="$a"
    done
    if [ -n "$vm" ] && [ -n "${STUB_IMPORTED_ENV:-}" ]; then printf '%s' "$STUB_IMPORTED_ENV" > "$vm/.env"; fi
    if [ -n "$vm" ] && [ -n "${STUB_IMPORTED_HOST_ENV:-}" ]; then printf '%s' "$STUB_IMPORTED_HOST_ENV" > "$vm/host.env"; fi
    exit "${STUB_IMPORT_RC:-0}" ;;
  *" logs --no-color "*)
    [ -z "${STUB_COMPOSE_LOGS:-}" ] || cat "$STUB_COMPOSE_LOGS"
    [ -z "${STUB_COMPOSE_STDERR:-}" ] || echo "$STUB_COMPOSE_STDERR" >&2
    exit "${STUB_COMPOSE_LOGS_RC:-0}" ;;
  *" config --services "*)
    if [ -n "${STUB_SERVICES:-}" ]; then printf '%b' "$STUB_SERVICES"; else printf 'daemon\nweb\nnginx\n'; fi
    case "$args" in *compose.devbox.yml*) printf '%b' "${STUB_DEVBOX_SERVICES:-devbox-alice\n}" ;; esac ;;
  *" build "*) exit "${STUB_BUILD_RC:-0}" ;;
  *" up -d "*) exit "${STUB_UP_RC:-0}" ;;
  *" restart ") exit "${STUB_RESTART_RC:-0}" ;;
  *" builder prune "*|*" image prune "*)
    echo 'Total reclaimed space: 1.5GB'
    exit "${STUB_PRUNE_RC:-0}" ;;
  *" volume inspect "*)
    # STUB_VOLUMES holds name=mountpoint pairs; a volume not named does not exist.
    volume="${!#}"
    for pair in ${STUB_VOLUMES:-}; do
      if [ "${pair%%=*}" = "$volume" ]; then echo "${pair#*=}"; exit 0; fi
    done
    exit 1 ;;
  *" ps -aq --filter volume="*)
    for volume in ${STUB_VOLUME_USERS:-}; do
      case "$args" in *"volume=$volume "*) echo user-container ;; esac
    done ;;
  *" config --format json "*)
    [ -z "${STUB_COMPOSE_CONFIG_FAILS:-}" ] || exit 1
    if [ -n "${STUB_COMPOSE_CONFIG:-}" ]; then printf '%s\n' "$STUB_COMPOSE_CONFIG"
    else echo '{"volumes": {"data": {"name": "istota_data"}}}'; fi ;;
  *" info --format {{.Driver}} ") echo "${STUB_DRIVER:-overlay2}" ;;
  *" system df "*) printf '%b' "${STUB_SYSTEM_DF:-}" ;;
  *" info --format {{.DockerRootDir}} ") echo "${STUB_DOCKER_ROOT:-/nonexistent}" ;;
  *" devbox compose-file"*)
    if [ -n "${STUB_DEVBOX_COMPOSE:-}" ]; then printf '%s\n' "$STUB_DEVBOX_COMPOSE"
    else echo '{"services": {}}'; fi ;;
  *" ps -a --filter label=com.docker.compose.project=istota "*) printf '%b' "${STUB_PROJECT_CONTAINERS:-}" ;;
  *" ps -q daemon"*) [ -n "${STUB_STACK_DOWN:-}" ] || echo running-container ;;
  *" ps -q "*) [ -n "${STUB_STACK_DOWN:-}" ] || echo running-container ;;
  *" --check-schema"*)
    echo "ISTOTA_IMAGE=${ISTOTA_IMAGE-unset}" >> "$STUB_CALLS.check-env"
    exit "${STUB_CHECK_RC:-0}" ;;
  *" istota apply "*)
    # What each bind holds while apply runs: target, name, mode, contents.
    prev=""
    for a in "$@"; do
      if [ "$prev" = -v ]; then
        python3 -I -c 'import os, sys, json
src, dst = sys.argv[1].split(":")[:2]
for name in sorted(os.listdir(src)):
    path = os.path.join(src, name)
    if os.path.isfile(path):
        print(json.dumps([dst, name, oct(os.stat(path).st_mode & 0o777), open(path).read()]))' "$a" >> "$STUB_CALLS.seen"
      fi
      prev="$a"
    done
    rc="${STUB_APPLY_RC:-0}"
    case "$args" in
      *" --format json "*)
        if [ -n "${STUB_APPLY_RESULT+set}" ]; then
          printf '%s\n' "$STUB_APPLY_RESULT"
        else
          dry=false; changed=false; restart=false; errors="[]"
          case "$args" in *" --dry-run "*) dry=true ;; esac
          [ "$rc" != 2 ] || { changed=true; restart=true; }
          [ "$rc" != 1 ] || errors='[{"code": "validation_error", "path": []}]'
          printf '{"version": 1, "dry_run": %s, "changed": %s, "partial": false, "restart_required": %s, "counts": {}, "operations": [], "warnings": [], "errors": %s}\n' \
            "$dry" "$changed" "$restart" "$errors"
        fi ;;
    esac
    exit "$rc" ;;
  *" load -i "*)
    # A docker save archive: STUB_LOAD_IDS is what it holds, "ref=id" pairs
    # (an empty ref is an untagged image), and the IDs stay for inspect below.
    for pair in ${STUB_LOAD_IDS:-}; do
      if [ -n "${pair%%=*}" ]; then echo "Loaded image: ${pair%%=*}"; else echo "Loaded image ID: ${pair#*=}"; fi
      echo "$pair" >> "$STUB_CALLS.ids"
    done
    exit "${STUB_LOAD_RC:-0}" ;;
  *" image inspect --format {{.Id}} "*)
    # The ID a ref names: the last load's, else STUB_PRESENT_IDS (before any).
    ref="${!#}"; found=""
    for pair in ${STUB_PRESENT_IDS:-} $(cat "$STUB_CALLS.ids" 2>/dev/null); do
      if [ "${pair%%=*}" = "$ref" ]; then found="${pair#*=}"; fi
    done
    [ -n "$found" ] || exit 1
    echo "$found" ;;
  *" image ls "*) if [ -n "${STUB_IMAGES:-}" ]; then printf "%b" "$STUB_IMAGES"; exit 0; fi; printf 'istota:v0\nistota:v1\nistota:old\nistota-istota:v0\nistota-istota:older\nistota-browser:old\nnginx:alpine\n' ;;
  *" image tag "*) touch "${STUB_CALLS}.tagged" ;;
  *" image inspect istota:"*)
    if [ -n "${STUB_RENAMED_IMAGE_MISSING:-}" ] && [ ! -e "${STUB_CALLS}.tagged" ]; then exit 1; fi
    [ -z "${STUB_IMAGE_ENV:-}" ] || printf '%s\n' "$STUB_IMAGE_ENV" ;;
  *" image inspect "*) [ -z "${STUB_IMAGE_ENV:-}" ] || printf '%s\n' "$STUB_IMAGE_ENV" ;;
  *" istota memory compact "*)
    # STUB_COMPACTING runs while the container "works". Its pid is the container:
    # `rm -f istota-memory-compact` below kills it.
    if [ -n "${STUB_COMPACTING:-}" ]; then
      bash -c "$STUB_COMPACTING" > "$STUB_CALLS.compacting" 2>&1 &
      echo "$!" > "$STUB_CALLS.compact-pid"
      wait "$!"
    fi
    echo "the compact report"
    exit "${STUB_COMPACT_RC:-0}" ;;
  *" rm -f istota-memory-compact ")
    if [ -f "$STUB_CALLS.compact-pid" ]; then kill "$(cat "$STUB_CALLS.compact-pid")" 2>/dev/null; fi
    exit 0 ;;
  *" localize-config --check "*) exit "${STUB_LOCALIZE_CHECK_RC:-0}" ;;
  *" workspace localize --check "*) exit "${STUB_LOCALIZE_DEST_RC:-0}" ;;
  *" workspace localize "*) exit "${STUB_LOCALIZE_RC:-0}" ;;
  *" workspace moved-note "*) exit "${STUB_NOTE_RC:-0}" ;;
  *" workspace localize-config "*)
    printf 'config read-only=%s\n' "${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS" ;;
esac
exit 0
"""


def _git(cwd: Path, *args: str, env: dict | None = None) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        env=env, check=True,
    )
    return result.stdout.strip()


@dataclass
class Fixture:
    root: Path
    origin: Path
    stack: Path
    calls: Path
    env: dict
    release_key: Path
    other_key: Path

    @property
    def src(self) -> Path:
        return self.stack / "src"

    def run(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args], capture_output=True, text=True,
            env={**self.env, **extra_env}, timeout=60, stdin=subprocess.DEVNULL,
        )

    def tag(self, name: str, *, key: Path | None = None, annotated: bool = True) -> None:
        if not annotated:
            _git(self.origin, "tag", name, env=self.env)
        elif key is None:
            _git(self.origin, "tag", "-a", name, "-m", f"release {name}", env=self.env)
        else:
            _git(
                self.origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={key}.pub",
                "tag", "-s", name, "-m", f"release {name}", env=self.env,
            )

    def commit(self, message: str) -> str:
        (self.origin / "file.txt").write_text(message)
        _git(self.origin, "add", "file.txt", env=self.env)
        _git(self.origin, "commit", "-q", "-m", message, env=self.env)
        return _git(self.origin, "rev-parse", "HEAD", env=self.env)

    def head(self) -> str:
        return _git(self.src, "rev-parse", "HEAD", env=self.env)

    def env_text(self) -> str:
        return (self.stack / ".env").read_text()

    def docker_calls(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []


def _keygen(path: Path) -> Path:
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", str(path)],
        check=True, capture_output=True,
    )
    return path


GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Release", "GIT_AUTHOR_EMAIL": "releases@example.com",
    "GIT_COMMITTER_NAME": "Release", "GIT_COMMITTER_EMAIL": "releases@example.com",
}


_SIGNED_RELEASE: list[Path] = []


def _signed_release(tmp_path_factory) -> Path:
    """Two keys, an origin with a signed v0 and a checkout of it, made once per
    worker and copied by `fx`: making them takes eighteen processes. A function
    and not a fixture, since other files import `fx` by itself."""
    if _SIGNED_RELEASE:
        return _SIGNED_RELEASE[0]
    root = tmp_path_factory.mktemp("signed-release")
    env = {**GIT_ENV, "PATH": os.environ["PATH"], "HOME": str(root)}
    release_key = _keygen(root / "release_key")
    other_key = _keygen(root / "other_key")
    origin, src = root / "origin", root / "srv" / "src"
    origin.mkdir()
    src.parent.mkdir()
    _git(origin, "init", "-q", "-b", "main", "--template=", env=env)
    fixture = Fixture(root, origin, src.parent, root / "docker-calls", env, release_key, other_key)
    fixture.commit("v0")
    fixture.tag("v0", key=release_key)
    subprocess.run(["git", "clone", "-q", "--template=", str(origin), str(src)], check=True, env=env)
    (src / "docker").mkdir()
    _git(src, "checkout", "-q", "--detach", "v0", env=env)
    _SIGNED_RELEASE.append(root)
    return root


@pytest.fixture
def fx(tmp_path, tmp_path_factory) -> Fixture:
    signed_release = _signed_release(tmp_path_factory)
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    write_stub(bindir / "docker", DOCKER_STUB)
    write_stub(bindir / "curl", CURL_STUB)
    install_flock(bindir)
    # As root (the Linux tier) the script drops to uid 10001, which cannot reach
    # a root-owned tmp_path; run the command as the runner, as off root.
    # test_as_root_it_drops_to_10001_first replaces this to check the flags.
    write_stub(bindir / "setpriv", '#!/bin/bash\nwhile [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"\n')
    calls = tmp_path / "docker-calls"
    # On a machine with systemd, never its own units: every one answers active.
    if shutil.which("systemctl"):
        write_stub(bindir / "systemctl", "#!/bin/bash\nexit 0\n")
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(home),
        **GIT_ENV,
        "STUB_CALLS": str(calls),
        "LANG": "C.UTF-8",
    }
    shutil.copytree(signed_release, tmp_path, dirs_exist_ok=True)
    origin, stack = tmp_path / "origin", tmp_path / "srv"
    git_config = stack / "src" / ".git" / "config"
    git_config.write_text(git_config.read_text().replace(str(signed_release), str(tmp_path)))
    release_key = tmp_path / "release_key"
    fixture = Fixture(tmp_path, origin, stack, calls, env, release_key, tmp_path / "other_key")
    pubkey = (release_key.with_suffix(".pub")).read_text().strip()
    (stack / "allowed_signers").write_text(f'releases@example.com namespaces="git,istota-images" {pubkey}\n')
    (stack / ".env").write_text("COMPOSE_PROFILES=\nISTOTA_TAG=v0\nISTOTA_PREVIOUS_TAG=\n")
    (stack / "host.env").write_text("INGRESS=local\nCLAUDE_CODE_VERSION=2.1.296\n")
    (stack / "config").mkdir()
    (stack / "config" / "config.toml").write_text('[brain]\nkind = "native"\n')
    fixture.env["ISTOTA_STACK_DIR"] = str(stack)
    fixture.env["ISTOTA_MOUNT_DIR"] = str(tmp_path / "mount")
    return fixture


def _assert_unchanged(fx: Fixture, result, env_before: str, head_before: str) -> None:
    assert result.returncode == 65, result.stdout + result.stderr
    assert "REFUSE" in result.stderr
    assert fx.env_text() == env_before, ".env changed on a refused tag"
    assert fx.head() == head_before, "the checkout moved on a refused tag"
    touched = [call for call in fx.docker_calls() if " build" in call or " up " in f"{call} "]
    assert touched == [], f"a refused tag reached Docker: {touched}"


@parity.witness(13)
class TestARefusedTagChangesNothing:
    @pytest.fixture
    def before(self, fx):
        fx.commit("v1")
        return fx.env_text(), fx.head()

    def test_an_unsigned_tag_is_refused(self, fx, before):
        fx.tag("v1")
        _assert_unchanged(fx, fx.run("update", "v1"), *before)

    def test_a_lightweight_tag_is_refused(self, fx, before):
        fx.tag("v1", annotated=False)
        _assert_unchanged(fx, fx.run("update", "v1"), *before)

    def test_a_tag_signed_by_another_key_is_refused(self, fx, before):
        fx.tag("v1", key=fx.other_key)
        _assert_unchanged(fx, fx.run("update", "v1"), *before)

    def test_a_branch_name_is_refused(self, fx, before):
        _git(fx.origin, "branch", "release", env=fx.env)
        _assert_unchanged(fx, fx.run("update", "release"), *before)

    def test_another_key_in_the_users_own_git_config_is_not_trusted(self, fx, before):
        """The release key is allowed_signers', not whatever the operator's own
        git configuration trusts."""
        home = Path(fx.env["HOME"])
        pubkey = fx.other_key.with_suffix(".pub").read_text().strip()
        (home / "allowed_signers").write_text(f"me@example.com {pubkey}\n")
        (home / ".gitconfig").write_text(
            f"[gpg]\n\tformat = ssh\n[gpg \"ssh\"]\n\tallowedSignersFile = {home / 'allowed_signers'}\n"
        )
        fx.tag("v1", key=fx.other_key)
        _assert_unchanged(fx, fx.run("update", "v1"), *before)

    def test_an_inherited_release_tag_signers_is_not_trusted(self, fx, before, tmp_path):
        """RELEASE_TAG_SIGNERS is the rotation walk's per-call variable. A
        value exported by whoever runs istota-stack, naming a signers file
        with their own key, does not choose what a tag is verified against."""
        signers = tmp_path / "attacker_signers"
        signers.write_text(f'releases namespaces="git,istota-images" {rotation.pub(fx.other_key)}\n')
        fx.tag("v1", key=fx.other_key)
        _assert_unchanged(fx, fx.run("update", "v1", RELEASE_TAG_SIGNERS=str(signers)), *before)

    def test_a_tag_ref_naming_another_releases_object_is_refused(self, fx, before):
        """A downgrade by moving refs: v9 pointed at v0's signed object."""
        fx.tag("v1", key=fx.release_key)
        v0 = _git(fx.origin, "rev-parse", "refs/tags/v0", env=fx.env)
        _git(fx.origin, "update-ref", "refs/tags/v9", v0, env=fx.env)
        _assert_unchanged(fx, fx.run("update", "v9"), *before)


def _builds(fx: Fixture) -> list[str]:
    return [call for call in fx.docker_calls() if " build" in call or " up " in f"{call} "]


class TestUpdateToTheNewestRelease:
    """`istota-stack update` with no tag: the newest vX.Y.Z tag, verified as a
    named tag is, and nothing at all when the stack already runs it."""

    def release(self, fx: Fixture, name: str, **kwargs) -> None:
        fx.commit(name)
        fx.tag(name, **kwargs)

    def test_it_installs_the_newest_signed_release(self, fx):
        for name in ("v0.9.0", "v0.10.0", "v0.2.0"):
            self.release(fx, name, key=fx.release_key)
        _git(fx.origin, "tag", "-a", "v0.11.0-rc1", "-m", "candidate", env=fx.env)
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.10.0\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v0\n" in fx.env_text()
        assert fx.head() == _git(fx.origin, "rev-parse", "v0.10.0^{commit}", env=fx.env)
        assert any(" build " in f"{c} " for c in fx.docker_calls())

    def test_already_on_the_newest_it_builds_nothing(self, fx):
        self.release(fx, "v0.10.0", key=fx.release_key)
        assert fx.run("update", "v0.10.0").returncode == 0
        fx.calls.unlink()
        before = fx.env_text(), fx.head()
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "already on v0.10.0, the newest release" in result.stdout
        assert (fx.env_text(), fx.head()) == before
        assert _builds(fx) == []

    def test_already_on_a_release_the_present_key_did_not_sign_is_not_the_all_clear(self, fx):
        """#1369: after trust-signer replaced a key, a bare update on the newest
        release said "already on" and exited 0."""
        self.release(fx, "v0.10.0", key=fx.release_key)
        assert fx.run("update", "v0.10.0").returncode == 0
        assert fx.run("trust-signer", rotation.pub(fx.other_key)).returncode == 0
        fx.calls.unlink()
        before = fx.env_text(), fx.head()
        result = fx.run("update")
        _assert_unchanged(fx, result, *before)
        assert "already on" not in result.stdout
        assert "still runs v0.10.0, the newest release" in result.stderr
        self.release(fx, "v0.11.0", key=fx.other_key)
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.11.0\n" in fx.env_text()

    @pytest.mark.parametrize("args", [("update",), ("update", "v0.10.0")], ids=["newest", "named"])
    def test_a_fetch_that_would_replace_a_tag_names_it(self, fx, args):
        """#1369: a fork has v0.10.0 as another object, and git's reason was hidden."""
        self.release(fx, "v0.10.0", key=fx.release_key)
        assert fx.run("update", "v0.10.0").returncode == 0
        _git(fx.origin, "tag", "-d", "v0.10.0", env=fx.env)
        self.release(fx, "v0.9.0", key=fx.other_key)
        fx.tag("v0.10.0", key=fx.other_key)
        before = fx.env_text(), fx.head()
        result = fx.run(*args)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "would clobber existing tag" in result.stderr
        assert "does not replace it: v0.10.0. " in result.stderr
        assert "new tag" not in result.stderr
        assert "git fetch failed; nothing was changed." in result.stderr
        assert (fx.env_text(), fx.head()) == before

    def test_a_repository_that_cannot_be_read_says_why(self, fx):
        _git(fx.src, "remote", "set-url", "origin", str(fx.root / "no-such-origin"), env=fx.env)
        result = fx.run("update")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "no-such-origin' does not appear to be a git repository" in result.stderr
        assert "does not replace it" not in result.stderr

    def test_the_newest_installed_unsigned_is_installed_again_verified(self, fx):
        self.release(fx, "v0.10.0", key=fx.release_key)
        assert fx.run("update", "--unsigned", "v0.10.0").returncode == 0
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.10.0\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=\n" in fx.env_text()
        assert any(" build " in f"{c} " for c in fx.docker_calls())

    def test_an_unsigned_newest_tag_is_refused_without_falling_back(self, fx):
        self.release(fx, "v0.9.0", key=fx.release_key)
        self.release(fx, "v0.10.0")
        before = fx.env_text(), fx.head()
        result = fx.run("update")
        _assert_unchanged(fx, result, *before)
        assert "v0.10.0" in result.stderr
        assert "istota-stack update <tag>" in result.stderr
        assert "v0.9.0" not in fx.env_text()

    def test_a_stack_on_main_after_the_release_is_not_moved_back_to_it(self, fx):
        """ISSUE-1175: a stack following main, on a commit after the newest
        release, was switched back to that release by a bare update."""
        self.release(fx, "v0.10.0", key=fx.release_key)
        ahead = fx.commit("merged after the release")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        fx.calls.unlink()
        before = fx.env_text(), fx.head()
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.env_text(), fx.head()) == before
        assert fx.head() == ahead
        assert _builds(fx) == []
        assert f"main-{ahead[:12]} is ahead of v0.10.0" in result.stdout
        assert "istota-stack update --unsigned latest" in result.stdout
        assert "istota-stack update <tag>" in result.stdout

    def test_a_release_after_the_main_commit_running_is_installed(self, fx):
        behind = fx.commit("on main before the release")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        assert f"ISTOTA_TAG=main-{behind[:12]}\n" in fx.env_text()
        self.release(fx, "v0.10.0", key=fx.release_key)
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.10.0\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=\n" in fx.env_text()
        assert fx.head() == _git(fx.origin, "rev-parse", "v0.10.0^{commit}", env=fx.env)

    def test_a_main_commit_no_longer_on_main_does_not_hold_the_release_back(self, fx):
        self.release(fx, "v0.10.0", key=fx.release_key)
        fx.commit("merged, then force-pushed away")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        _git(fx.origin, "reset", "-q", "--hard", "v0.10.0", env=fx.env)
        fx.commit("main rewritten")
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.10.0\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=\n" in fx.env_text()

    def test_main_on_the_release_commit_itself_takes_the_signed_release(self, fx):
        self.release(fx, "v0.10.0", key=fx.release_key)
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        result = fx.run("update")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0.10.0\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=\n" in fx.env_text()

    def test_no_release_tag_changes_nothing(self, fx):
        before = fx.env_text(), fx.head()
        result = fx.run("update")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "istota-stack update <tag>" in result.stderr
        assert (fx.env_text(), fx.head()) == before
        assert _builds(fx) == []

    def test_unsigned_still_needs_a_tag(self, fx):
        result = fx.run("update", "--unsigned")
        assert result.returncode == 64
        assert fx.docker_calls() == []


class TestUpdateBuildCleanup:
    cache_prune = "builder prune --all --force --keep-storage 2GB"
    age_prune = re.compile(r"builder prune --all --force --filter until=\d+s$")
    image_prune = "image prune --force --filter label=com.docker.compose.project=istota"

    def test_cleanup_runs_before_build_and_after_old_tags_are_removed(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stderr
        calls = fx.docker_calls()
        build = next(i for i, c in enumerate(calls) if " build " in f"{c} ")
        up = next(i for i, c in enumerate(calls) if " up -d " in f"{c} ")
        assert calls.count(self.cache_prune) == 2
        assert calls.count(self.image_prune) == 2
        assert calls.index(self.image_prune) < calls.index(self.cache_prune) < build
        assert up < calls.index("image rm istota:old") < len(calls) - 3
        assert calls[-3] == self.image_prune
        assert self.age_prune.fullmatch(calls[-2]), calls[-2]
        assert calls[-1] == self.cache_prune
        assert "Total reclaimed space: 1.5GB" in result.stdout

    def test_the_age_covers_the_build_and_no_more(self, fx):
        result = _source(fx, 'ENV_FILE=/dev/null; prune_build_artifacts "$(( $(date +%s) - 300 ))"')
        assert result.returncode == 0, result.stderr
        age_call = next(c for c in fx.docker_calls() if self.age_prune.fullmatch(c))
        age = int(re.search(r"until=(\d+)s", age_call).group(1))
        assert 300 <= age <= 330, age

    def test_after_a_good_build_what_it_used_is_held_to_the_bound_too(self, fx):
        """The age filter keeps all a build used, on one install 4.9 GB beyond what
        images hold, so the bound follows it."""
        result = _source(fx, 'ENV_FILE=/dev/null; prune_build_artifacts "$(date +%s)"')
        assert result.returncode == 0, result.stderr
        calls = fx.docker_calls()
        assert self.age_prune.fullmatch(calls[-2]), calls
        assert calls[-1] == self.cache_prune

    def test_a_failed_build_keeps_the_cache_its_retry_wants(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        before = fx.env_text(), fx.head()
        result = fx.run("update", "v1", STUB_BUILD_RC="1")
        assert result.returncode == 1, result.stderr
        calls = fx.docker_calls()
        assert calls.count(self.cache_prune) == 2
        assert not any(self.age_prune.fullmatch(c) for c in calls)
        assert calls[-2:] == [self.image_prune, self.cache_prune]
        assert "image rm istota:v0" not in calls
        assert (fx.env_text(), fx.head()) == before
        assert "image rm istota:v1" in calls  # discard an incomplete candidate

    @pytest.mark.parametrize("failure", ["STUB_BUILD_RC", "STUB_UP_RC"])
    def test_a_failed_prune_keeps_a_failed_attempts_exit_status(self, fx, failure):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_PRUNE_RC="1", **{failure: "1"})
        assert result.returncode == 1, result.stderr
        assert "image rm istota:v0" not in fx.docker_calls()

    def test_what_a_prune_reclaimed_can_be_read_later(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        lines = (fx.stack / "reclaimed.log").read_text().splitlines()
        assert lines and all(line.endswith("build cache reclaimed 1.5GB") for line in lines)

    def test_cleanup_errors_warn_without_failing_a_successful_update(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_PRUNE_RC="1")
        assert result.returncode == 0, result.stderr
        assert "WARNING: could not prune dangling Istota images" in result.stdout
        assert "WARNING: could not prune build cache" in result.stdout
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_repeated_updates_and_same_tag_rebuild_preserve_rollback(self, fx):
        for tag, previous in [("v1", "v0"), ("v2", "v1"), ("v3", "v2"), ("v3", "v2")]:
            if tag != "v3" or "ISTOTA_TAG=v3\n" not in fx.env_text():
                fx.commit(tag)
                fx.tag(tag, key=fx.release_key)
            fx.calls.unlink(missing_ok=True)
            images = "".join(f"{repo}:{t}\n" for repo in ["istota", "istota-devbox", "istota-browser"]
                             for t in ["v0", "v1", "v2", "v3"])
            result = fx.run("update", tag, STUB_IMAGES=images + "unrelated:old\n")
            assert result.returncode == 0, result.stderr
            calls = fx.docker_calls()
            for ref in images.splitlines():
                assert (f"image rm {ref}" in calls) == (ref.split(":")[1] not in {tag, previous})
            assert "image rm unrelated:old" not in calls
            assert calls.count(self.cache_prune) == 2
            assert self.age_prune.fullmatch(calls[-2]), calls[-2]
            assert f"ISTOTA_PREVIOUS_TAG={previous}\n" in fx.env_text()
        fx.calls.unlink()
        result = fx.run("rollback")
        assert result.returncode == 0, result.stderr
        assert "ISTOTA_TAG=v2\n" in fx.env_text()
        assert not any(" build " in f"{c} " for c in fx.docker_calls())

    def test_failed_build_preserves_both_existing_deployment_tags(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        fx.calls.unlink()
        before = fx.env_text(), fx.head()
        result = fx.run("update", "v2", STUB_BUILD_RC="1",
                        STUB_IMAGES="istota:v0\nistota:v1\nistota:v2\n")
        assert result.returncode == 1
        assert (fx.env_text(), fx.head()) == before
        removed = [c for c in fx.docker_calls() if c.startswith("image rm ")]
        assert removed == ["image rm istota:v2"]

    def test_builds_use_the_same_default_builder_that_cleanup_prunes(self, fx, tmp_path):
        recorder = tmp_path / "builders"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            '*" build "*) exit',
            f'*" build "*) echo "$BUILDX_BUILDER" >> {recorder}; exit',
        ).replace(
            '*" builder prune "*|*" image prune "*)',
            f'*" builder prune "*|*" image prune "*) echo "$BUILDX_BUILDER" >> {recorder};',
        ))
        (fx.stack / "compose.devbox.yml").write_text('{"services": {"devbox-alice": {}}}')
        result = _source(fx, 'build_images v0; build_devbox_images v0; prune_build_artifacts', BUILDX_BUILDER="unrelated-builder")
        assert result.returncode == 0, result.stderr
        assert recorder.read_text().splitlines() == ["default", "default", "unrelated-builder", "default"]

    def test_an_unverified_tag_does_not_prune_anything(self, fx):
        fx.commit("v1")
        fx.tag("v1")
        result = fx.run("update", "v1")
        assert result.returncode == 65
        assert not fx.docker_calls()


class TestASignedTagIsDeployed:
    def test_it_is_checked_out_built_written_and_started(self, fx):
        commit = fx.commit("v1")
        fx.tag("v1", key=fx.release_key)

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == commit
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v0\n" in fx.env_text()
        calls = fx.docker_calls()
        builds = [call for call in calls if " build" in call]
        assert builds and builds[0].endswith("build daemon"), builds
        assert any(call.endswith("up -d --remove-orphans") for call in calls)
        # The previous tag's images are kept for rollback, everything older goes.
        removed = {call.removeprefix("image rm ") for call in calls if call.startswith("image rm ")}
        assert removed == {"istota:old", "istota-istota:older", "istota-browser:old"}, removed
        # A release before the rename built istota-istota; its image for the
        # previous tag is what a rollback to it runs.
        assert "istota-istota:v0" not in removed

    def test_a_failed_build_puts_the_checkout_back(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        env_before, head_before = fx.env_text(), fx.head()

        result = fx.run("update", "v1", STUB_BUILD_RC="1")

        assert result.returncode == 1
        assert fx.env_text() == env_before
        assert fx.head() == head_before
        assert not any(" up " in f"{call} " for call in fx.docker_calls())

    def test_a_secret_added_since_setup_exists_before_the_stack_starts(self, fx, tmp_path):
        """compose refuses to start a service whose secret file is missing, so a
        release that declares a new secret would leave every VM down."""
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text(
            "secrets:\n"
            "  old_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/old_one\n"
            "  new_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/new_one\n"
        )
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        secrets = fx.stack / "secrets"
        secrets.mkdir()
        (secrets / "old_one").write_text("kept")
        seen = tmp_path / "secrets-at-up"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            'case "$args" in\n',
            f'case "$args" in\n  *" up -d "*) ls "{secrets}" > "{seen}" ;;\n',
        ))

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert seen.read_text().split() == ["new_one", "old_one"]
        assert (secrets / "new_one").read_text() == ""
        assert (secrets / "old_one").read_text() == "kept"

    def _generated_secret_release(self, fx):
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text(
            "secrets:\n"
            "  new_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/new_one\n"
            "  istota_browser_api_token:\n"
            "    file: ${ISTOTA_SECRETS_DIR:-./secrets}/istota_browser_api_token\n"
            "  istota_browser_vnc_password:\n"
            "    file: ${ISTOTA_SECRETS_DIR:-./secrets}/istota_browser_vnc_password\n"
        )
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)

    def test_an_update_generates_the_vnc_password_once(self, fx):
        """#1245: an install that predates the console's password gets one, eight
        characters (all VNC reads) that x11vnc's password file takes as they are."""
        self._generated_secret_release(fx)

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        path = fx.stack / "secrets" / "istota_browser_vnc_password"
        password = path.read_text()
        assert re.fullmatch(r"[A-Za-z0-9]{8}", password), password
        assert stat.S_IMODE(path.stat().st_mode) == 0o400
        assert password not in result.stdout + result.stderr
        assert password not in fx.calls.read_text()
        assert (fx.stack / "secrets" / "istota_browser_api_token").read_text() != password

        again = fx.run("up")
        assert again.returncode == 0, again.stdout + again.stderr
        assert path.read_text() == password

    def test_the_generated_names_are_setups(self):
        """The script's list and `setup_wizard.GENERATED_SECRETS` are one list in
        two languages: a name in one only is either offered on the admin page or
        left empty by every update."""
        from istota import setup_wizard

        text = (REPO / "host" / "istota-stack").read_text(encoding="utf-8")
        found = re.findall(r'^GENERATED_SECRETS="([^"]*)"$', text, re.M)
        assert len(found) == 1
        assert set(found[0].split()) == setup_wizard.GENERATED_SECRETS

    def test_an_update_generates_the_browser_api_token_once(self, fx):
        """#884: an install that predates the token gets one from its first
        update, in the file compose mounts, and nothing else gets a value."""
        self._generated_secret_release(fx)

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        secrets = fx.stack / "secrets"
        token = (secrets / "istota_browser_api_token").read_text()
        assert re.fullmatch(r"[0-9a-f]{64}", token)
        assert stat.S_IMODE((secrets / "istota_browser_api_token").stat().st_mode) == 0o400
        assert (secrets / "new_one").read_text() == ""
        assert token not in result.stdout + result.stderr
        assert token not in fx.calls.read_text()

        again = fx.run("up")
        assert again.returncode == 0, again.stdout + again.stderr
        assert (secrets / "istota_browser_api_token").read_text() == token

    def test_an_emptied_token_file_is_generated_again_by_up(self, fx):
        """A restore or an import leaves the file empty and goes straight to `up`."""
        self._generated_secret_release(fx)
        assert fx.run("update", "v1").returncode == 0
        path = fx.stack / "secrets" / "istota_browser_api_token"
        _replace(path, "")

        result = fx.run("up")

        assert result.returncode == 0, result.stdout + result.stderr
        assert re.fullmatch(r"[0-9a-f]{64}", path.read_text())

    def test_a_link_planted_at_a_new_secret_is_replaced_not_followed(self, fx, tmp_path):
        """secrets/ is uid 10001's, so the missing-file pass goes through
        put-files rather than root's own install."""
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text("secrets:\n  new_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/new_one\n")
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        secrets = fx.stack / "secrets"
        secrets.mkdir()
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (secrets / "new_one").symlink_to(elsewhere)

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert not (secrets / "new_one").is_symlink()
        assert (secrets / "new_one").read_text() == ""
        assert list(elsewhere.iterdir()) == []

    def test_a_new_secret_exists_before_the_first_one_shot(self, fx, tmp_path):
        """compose refuses a `run` as it refuses an `up` when a declared secret
        file is missing, and the update starts a one-shot from the new tag's
        compose file (the devbox render) before it starts the stack."""
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        compose.write_text("secrets:\n  new_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/new_one\n")
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        secrets = fx.stack / "secrets"
        secrets.mkdir()
        runs = tmp_path / "one-shots"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            'case "$args" in\n',
            'case "$args" in\n'
            f'  *" run --rm "*) echo run >> "{runs}"; [ -e "{secrets}/new_one" ] || '
            '{ echo "bind source path does not exist: new_one" >&2; exit 1; } ;;\n',
            1,
        ))

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert runs.read_text().strip(), "no one-shot ran, so the test proved nothing"
        assert (secrets / "new_one").read_text() == ""

    def test_a_release_build_is_told_its_tag(self, fx, tmp_path):
        commit = fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        recorder = tmp_path / "build-env"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            '*" build "*) exit',
            f'*" build "*) echo "$ISTOTA_BUILD_REVISION $ISTOTA_BUILD_TAG" > {recorder}; exit',
        ))
        assert fx.run("update", "v1").returncode == 0
        assert recorder.read_text().split() == [commit, "v1"]

    def test_the_compose_file_and_dockerfile_carry_the_revision(self):
        compose = (REPO / "docker" / "docker-compose.yml").read_text()
        dockerfile = (REPO / "docker" / "istota" / "Dockerfile").read_text()
        for name in ("ISTOTA_BUILD_REVISION", "ISTOTA_BUILD_TAG"):
            assert f"    - {name}\n" in compose
            assert f"ARG {name}=" in dockerfile
        assert "ENV ISTOTA_BUILD_REVISION=${ISTOTA_BUILD_REVISION}" in dockerfile

    def test_native_only_builds_without_claude_code(self, fx, tmp_path):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        recorder = tmp_path / "build-env"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            '*" build "*) exit',
            f'*" build "*) echo "$INSTALL_CLAUDE_CODE $CLAUDE_CODE_VERSION" > {recorder}; exit',
        ))
        assert fx.run("update", "v1").returncode == 0
        assert recorder.read_text().split() == ["0", "2.1.296"]


PROVISION_STUB = """#!/bin/bash
if [ "${1:-}" = "--digest" ]; then echo "digest-$(git -C "$(dirname "$0")/.." rev-parse HEAD)"; exit 0; fi
echo "provision ran" >> "$STUB_CALLS"
exit "${STUB_PROVISION_RC:-0}"
"""


class TestAStaleDevboxFile:
    """compose.devbox.yml is rendered by the release that wrote it, so on an
    update it can name what the new compose file no longer has (the service
    was `istota` before the rename) and compose refuses the merged project.
    The core images and the render run without it; the devbox images are built
    from the fresh one."""

    def test_the_old_devbox_file_is_kept_out_until_it_is_rendered_again(self, fx):
        (fx.stack / "compose.devbox.yml").write_text('{"services": {"istota": {"volumes": ["x:/y"]}}}\n')
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        rendered = '{"services": {"devbox-alice": {"image": "istota-devbox:v1"}}}'

        result = fx.run("update", "v1", STUB_DEVBOX_COMPOSE=rendered)

        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        render = next(i for i, c in enumerate(calls) if "devbox compose-file" in c)
        core = next(i for i, c in enumerate(calls) if " build " in f"{c} " and "devbox-alice" not in c)
        assert "compose.devbox.yml" not in calls[core], calls[core]
        assert "compose.devbox.yml" not in calls[render], calls[render]
        devbox = [c for c in calls[render:] if " build " in f"{c} " and "devbox-alice" in c]
        assert devbox and "compose.devbox.yml" in devbox[0], calls
        assert rendered in (fx.stack / "compose.devbox.yml").read_text()


class TestAnUpdateReprovisionsTheHost:
    """`provision.sh` installs istota-stack, the units and the host scripts, so
    an update that never ran it left them at whatever tag last provisioned."""

    @pytest.fixture
    def with_provision(self, fx):
        script = fx.origin / "host" / "provision.sh"
        script.parent.mkdir(parents=True)
        script.write_text(PROVISION_STUB)
        script.chmod(0o755)
        _git(fx.origin, "add", "host/provision.sh", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        return fx

    def test_a_release_whose_host_inputs_changed_is_provisioned(self, with_provision):
        fx = with_provision
        (fx.stack / ".provisioned").write_text("digest-of-the-previous-release\n")
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "provision ran" in fx.docker_calls()
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_unchanged_inputs_are_not_provisioned_again(self, with_provision):
        fx = with_provision
        head = _git(fx.origin, "rev-parse", "v1^{commit}", env=fx.env)
        (fx.stack / ".provisioned").write_text(f"digest-{head}\n")
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "provision ran" not in fx.docker_calls()

    def test_a_failed_provision_fails_the_update_with_the_stack_on_the_tag(self, with_provision):
        fx = with_provision
        result = fx.run("update", "v1", STUB_PROVISION_RC="1")
        assert result.returncode == 1
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "provision.sh" in result.stdout + result.stderr

    def test_a_stack_that_fails_to_start_still_provisions_the_host(self, with_provision):
        """Provision installs the new istota-stack. An update whose `up` failed
        used to stop before it, so the host kept the old script, and the next
        update ran that script again and failed the same way."""
        fx = with_provision
        result = fx.run("update", "v1", STUB_UP_RC="1")
        assert "provision ran" in fx.docker_calls()
        assert "did not come up" in result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    def test_a_stack_that_fails_to_start_fails_an_update_with_nothing_to_provision(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_UP_RC="1")
        assert result.returncode == 1
        assert "did not come up" in result.stdout + result.stderr

    def test_a_release_without_provision_sh_updates_as_before(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr


RELEASE_STACK_STUB = """#!/bin/bash
# ISTOTA_STACK_LOCK_INHERITED
echo "release istota-stack: $* inherited=$(printenv | grep -c '^ISTOTA_STACK_LOCK_INH')" >> "$STUB_CALLS"
"""


HANDOFF_STUB = """#!/bin/bash
# ISTOTA_STACK_LOCK_INHERITED ISTOTA_STACK_UPDATE_HANDOFF
lock="$(python3 -c '
import fcntl, sys
with open(sys.argv[1], "a") as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print("free")
    except BlockingIOError:
        print("held")
' "$ISTOTA_STACK_DIR/.stack.lock")"
echo "release istota-stack: $* lock=${lock}" >> "$STUB_CALLS"
"""


class TestTheReleasesOwnScriptBringsTheStackUp:
    """The istota-stack running an update is the previous release's. When its
    `up` and the new one's (run by provision.sh) pass compose different
    variables, the containers were recreated twice. The checkout's own script
    brings the stack up instead, on the lock the update holds."""

    def _release_with(self, fx, script: str) -> None:
        path = fx.origin / "host" / "istota-stack"
        path.parent.mkdir(parents=True)
        path.write_text(script)
        path.chmod(0o755)
        _git(fx.origin, "add", "host/istota-stack", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)

    def test_the_checkouts_script_runs_up_under_the_held_lock(self, fx):
        self._release_with(fx, RELEASE_STACK_STUB)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert "release istota-stack: up inherited=1" in calls
        assert not any(" up -d " in f"{c} " for c in calls), calls

    def test_a_script_that_cannot_inherit_the_lock_is_not_asked_to(self, fx):
        """A rollback checks out an older script, which would wait on the lock."""
        self._release_with(fx, RELEASE_STACK_STUB.replace("# ISTOTA_STACK_LOCK_INHERITED\n", ""))
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(c.startswith("release istota-stack") for c in calls)
        assert any(c.endswith("up -d --remove-orphans") for c in calls)

    def test_the_real_script_comes_up_without_waiting_on_its_parent(self, fx):
        self._release_with(fx, SCRIPT.read_text())
        result = fx.run("update", "v1", ISTOTA_STACK_LOCK_WAIT="2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.endswith("up -d --remove-orphans") for c in fx.docker_calls()), result.stdout + result.stderr

    def test_the_releases_script_runs_the_rest_of_the_update_holding_the_lock(self, fx):
        """The running istota-stack is the previous release's. It fetches and
        verifies, then the release's own script builds, renders, starts and
        provisions: on zorg the old script's devbox render named a volume the
        new compose file no longer mounted."""
        self._release_with(fx, HANDOFF_STUB)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        handed = [c for c in calls if c.startswith("release istota-stack: update-from-checkout v1 ")]
        assert handed, calls
        commit = _git(fx.origin, "rev-parse", "v1^{commit}", env=fx.env)
        assert handed[0].endswith(f" {commit} lock=held"), handed
        assert not any(" build " in f" {c} " for c in calls), "the old script built the release itself"
        assert "ISTOTA_TAG=v0\n" in fx.env_text(), "the old script wrote .env itself"

    def test_a_release_without_the_handoff_is_finished_by_the_running_script(self, fx):
        self._release_with(fx, RELEASE_STACK_STUB)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any(" build " in f" {c} " for c in calls)
        assert not any("update-from-checkout" in c for c in calls)
        assert "ISTOTA_TAG=v1\n" in fx.env_text()

    @pytest.mark.parametrize("env", [{}, {"ISTOTA_STACK_UPDATE_HANDOFF": "1"}])
    def test_the_second_half_alone_is_refused(self, fx, env):
        """It skips the fetch and the tag check, so it runs only under the
        update that did them, holding that update's lock."""
        head = fx.head()
        result = fx.run("update-from-checkout", "v0", "", head, head, **env)
        assert result.returncode == 1
        assert "istota-stack update" in result.stderr
        assert fx.docker_calls() == []

    def test_the_second_half_refuses_a_checkout_that_moved(self, fx, tmp_path):
        """Holding the lock, as the handoff does, with a commit that is not
        the checkout's."""
        runner = tmp_path / "runner.sh"
        runner.write_text(
            f'exec 9>>"{fx.stack}/.stack.lock"; flock -n 9 || exit 99\n'
            f'ISTOTA_STACK_UPDATE_HANDOFF=1 bash "{SCRIPT}" update-from-checkout v0 "" '
            f'{fx.head()} 0000000000000000000000000000000000000000\n'
        )
        result = subprocess.run(["bash", str(runner)], capture_output=True, text=True,
                                env=fx.env, timeout=60)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "not the commit the update verified" in result.stderr
        assert fx.docker_calls() == []

    def test_the_variable_alone_does_not_skip_a_held_lock(self, fx):
        held = HeldLock(fx.stack / ".stack.lock", "update")
        try:
            result = fx.run("up", ISTOTA_STACK_LOCK_WAIT="0", ISTOTA_STACK_LOCK_INHERITED="1")
        finally:
            held.release()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "istota-stack update" in result.stderr
        assert fx.docker_calls() == []


def test_the_steps_without_the_devbox_file_ignore_its_running_containers(fx):
    """Without compose.devbox.yml, compose sees the devbox's containers as
    orphans and warns on every `run`; nothing in those steps removes orphans."""
    (fx.stack / "compose.devbox.yml").write_text('{"services": {"devbox-alice": {"image": "x"}}}\n')
    fx.commit("v1")
    fx.tag("v1", key=fx.release_key)
    result = fx.run("update", "v1")
    assert result.returncode == 0, result.stdout + result.stderr
    ignoring = Path(f"{fx.calls}.ignore-orphans").read_text().splitlines()
    assert any("devbox compose-file" in c for c in ignoring), ignoring
    assert not any("--remove-orphans" in c for c in ignoring), ignoring


class TestARollbackReprovisionsTheHost:
    """ISSUE-710: a rollback left the host's scripts and units at the newer ref
    while the stack ran the older one. It now applies update's rule to the
    checkout it returns to."""

    @pytest.fixture
    def rolled_forward(self, fx):
        script = fx.origin / "host" / "provision.sh"
        script.parent.mkdir(parents=True)
        script.write_text(PROVISION_STUB)
        script.chmod(0o755)
        _git(fx.origin, "add", "host/provision.sh", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        assert fx.run("update", "v2").returncode == 0
        v2 = _git(fx.origin, "rev-parse", "v2^{commit}", env=fx.env)
        (fx.stack / ".provisioned").write_text(f"digest-{v2}\n")
        fx.calls.unlink()
        return fx

    def test_the_older_checkouts_provision_runs_after_the_switch(self, rolled_forward):
        fx = rolled_forward
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        calls = fx.docker_calls()
        assert "provision ran" in calls, result.stdout + result.stderr
        up = next(i for i, call in enumerate(calls) if call.endswith("up -d --remove-orphans"))
        assert up < calls.index("provision ran")

    def test_unchanged_inputs_are_not_provisioned_again(self, rolled_forward):
        """A record naming v1 means a v1 provision finished: provision.sh drops
        the record before it acts (`test_host_units.py`)."""
        fx = rolled_forward
        v1 = _git(fx.origin, "rev-parse", "v1^{commit}", env=fx.env)
        (fx.stack / ".provisioned").write_text(f"digest-{v1}\n")
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "provision ran" not in fx.docker_calls()

    def test_a_failed_provision_fails_the_rollback_with_the_stack_on_the_older_tag(self, rolled_forward):
        fx = rolled_forward
        result = fx.run("rollback", STUB_PROVISION_RC="1")
        assert result.returncode == 1
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "provision.sh" in result.stdout + result.stderr

    def test_a_refused_rollback_provisions_nothing(self, rolled_forward):
        """A guard on the order: the schema refusal comes before any provision."""
        fx = rolled_forward
        result = fx.run("rollback", STUB_CHECK_RC="3")
        assert result.returncode == 3
        assert "provision ran" not in fx.docker_calls()


def _replace(path: Path, text: str) -> None:
    """put-files leaves a secret file 0400; replace it as the host would."""
    path.unlink()
    path.write_text(text)


class TestARollbackPastASecretFile:
    """ISSUE-768: a release from before a secret file's compose declaration
    exports nothing from it, so a value moved there stops being read."""

    @pytest.fixture
    def rolled_forward(self, fx):
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        old = "secrets:\n  old_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/old_one\n"
        compose.write_text(old)
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        compose.write_text(
            old + "  new_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/new_one\n"
            "  istota_browser_api_token:\n"
            "    file: ${ISTOTA_SECRETS_DIR:-./secrets}/istota_browser_api_token\n"
        )
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        assert fx.run("update", "v2").returncode == 0
        _replace(fx.stack / "secrets" / "old_one", "kept")
        return fx

    def test_a_secret_file_holding_a_value_is_named(self, rolled_forward):
        fx = rolled_forward
        _replace(fx.stack / "secrets" / "new_one", "moved-value")
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "WARNING: v1 does not read the secret files new_one." in result.stderr
        assert "moved-value" not in result.stdout + result.stderr
        assert (fx.stack / "secrets" / "new_one").read_text() == "moved-value"

    def test_an_update_to_the_older_tag_names_it_too(self, rolled_forward):
        fx = rolled_forward
        _replace(fx.stack / "secrets" / "new_one", "moved-value")
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "WARNING: v1 does not read the secret files new_one." in result.stderr

    def test_the_generated_browser_token_is_not_named(self, rolled_forward):
        """Nobody chose it and there is nothing to do about it; the older
        browser and daemon simply run without one."""
        fx = rolled_forward
        _replace(fx.stack / "secrets" / "istota_browser_api_token", "generated")
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" not in result.stderr
        assert (fx.stack / "secrets" / "istota_browser_api_token").read_text() == "generated"

    def test_a_rollback_past_the_vnc_password_says_the_console_has_none(self, fx):
        """#1245: the older browser starts x11vnc with no password, which on the
        local VM is the Mac's localhost:6080, so this one is named."""
        compose = fx.origin / "docker" / "docker-compose.yml"
        compose.parent.mkdir(parents=True)
        old = "secrets:\n  old_one:\n    file: ${ISTOTA_SECRETS_DIR:-./secrets}/old_one\n"
        compose.write_text(old)
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        compose.write_text(
            old + "  istota_browser_vnc_password:\n"
            "    file: ${ISTOTA_SECRETS_DIR:-./secrets}/istota_browser_vnc_password\n"
        )
        _git(fx.origin, "add", "docker/docker-compose.yml", env=fx.env)
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        assert fx.run("update", "v2").returncode == 0
        password = (fx.stack / "secrets" / "istota_browser_vnc_password").read_text()

        result = fx.run("rollback")

        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: v1 does not read the secret files istota_browser_vnc_password." in result.stderr
        assert "browser console (port 6080) asks for no password" in result.stderr
        assert password not in result.stdout + result.stderr
        assert (fx.stack / "secrets" / "istota_browser_vnc_password").read_text() == password

    def test_an_empty_secret_file_is_not_named(self, rolled_forward):
        result = rolled_forward.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" not in result.stderr


class TestAHardenedUmask:
    """A host whose umask is 027 (zorg's) checked the tree out root-only, and
    the image copied those modes in: uid 10001 could not import istota.cli."""

    def test_the_checkout_is_world_readable_whatever_the_callers_umask(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = subprocess.run(
            ["bash", str(SCRIPT), "update", "v1"], capture_output=True, text=True,
            env=fx.env, timeout=60, preexec_fn=lambda: os.umask(0o077),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.src / "file.txt").stat().st_mode & 0o777 == 0o644

    def test_provision_sets_it_before_cloning(self):
        text = (REPO / "host" / "provision.sh").read_text()
        assert text.index("\numask 022\n") < text.index("git clone")


class TestLatestFollowsMain:
    """`update --unsigned latest` deploys the tip of main with no tag at all, so
    a deployment tracking main needs nothing pushed but the merge. It is
    recorded as main-<12 hex>, a name for one commit that stays put, so a
    rollback has something to return to."""

    def _name(self, commit: str) -> str:
        return f"main-{commit[:12]}"

    def test_latest_deploys_the_tip_of_main(self, fx):
        commit = fx.commit("next")
        result = fx.run("update", "--unsigned", "latest")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == commit
        assert f"ISTOTA_TAG={self._name(commit)}\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=1\n" in fx.env_text()
        assert any(call.endswith("up -d --remove-orphans") for call in fx.docker_calls())

    def test_a_later_merge_moves_it_and_keeps_the_last(self, fx):
        first = fx.commit("first")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        second = fx.commit("second")
        result = fx.run("update", "--unsigned", "latest")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == second
        assert f"ISTOTA_PREVIOUS_TAG={self._name(first)}\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG_UNSIGNED=1\n" in fx.env_text()

    def test_rollback_returns_to_the_previous_commit_of_main(self, fx):
        first = fx.commit("first")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        fx.commit("second")
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == first
        assert f"ISTOTA_TAG={self._name(first)}\n" in fx.env_text()

    def test_the_build_is_told_the_commit_and_its_name(self, fx, tmp_path):
        """The image has no .git, so this is how a running stack on main can
        say which commit it is rather than the last release's number."""
        commit = fx.commit("next")
        recorder = tmp_path / "build-env"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            '*" build "*) exit',
            f'*" build "*) echo "$ISTOTA_BUILD_REVISION $ISTOTA_BUILD_TAG" > {recorder}; exit',
        ))
        result = fx.run("update", "--unsigned", "latest")
        assert result.returncode == 0, result.stdout + result.stderr
        assert recorder.read_text().split() == [commit, self._name(commit)]

    def test_latest_tag_names_the_tip_and_changes_nothing(self, fx):
        """What the management role compares with ISTOTA_TAG before it updates,
        since an update always rebuilds."""
        commit = fx.commit("next")
        before = fx.env_text(), fx.head(), fx.docker_calls()
        result = fx.run("latest-tag")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == self._name(commit)
        assert (fx.env_text(), fx.head(), fx.docker_calls()) == before

    def test_latest_tag_is_the_name_update_installs(self, fx):
        fx.commit("next")
        named = fx.run("latest-tag").stdout.strip()
        assert fx.run("update", "--unsigned", "latest").returncode == 0
        assert f"ISTOTA_TAG={named}\n" in fx.env_text()

    def test_latest_is_never_a_signed_release(self, fx):
        fx.commit("next")
        before = fx.env_text(), fx.head()
        result = fx.run("update", "latest")
        assert result.returncode == 65
        assert "--unsigned" in result.stderr
        assert (fx.env_text(), fx.head()) == before

    def test_a_named_commit_off_main_is_refused(self, fx):
        """main-<hex> names a commit of main; it is not a way to deploy any commit."""
        fx.commit("on main")
        _git(fx.origin, "checkout", "-q", "-b", "elsewhere", env=fx.env)
        stray = fx.commit("not on main")
        _git(fx.origin, "checkout", "-q", "main", env=fx.env)
        before = fx.env_text(), fx.head()
        _assert_unchanged(fx, fx.run("update", "--unsigned", self._name(stray)), *before)


class TestAnUnsignedTagOnRequest:
    """Only releases are signed. `--unsigned` installs any other tag, for that
    one run, and .env records it so a rollback can return to it."""

    def test_an_unsigned_annotated_tag_is_deployed(self, fx):
        commit = fx.commit("v1")
        fx.tag("v1")
        result = fx.run("update", "--unsigned", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == commit
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=1\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v0\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG_UNSIGNED=\n" in fx.env_text()
        assert "unsigned" in result.stdout + result.stderr
        assert any(call.endswith("up -d --remove-orphans") for call in fx.docker_calls())

    def test_a_lightweight_tag_is_deployed(self, fx):
        commit = fx.commit("v1")
        fx.tag("v1", annotated=False)
        result = fx.run("update", "--unsigned", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == commit

    def test_no_release_key_is_needed(self, fx):
        (fx.stack / "allowed_signers").unlink()
        commit = fx.commit("v1")
        fx.tag("v1")
        result = fx.run("update", "--unsigned", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.head() == commit

    def test_a_branch_is_still_refused(self, fx):
        fx.commit("v1")
        _git(fx.origin, "branch", "release", env=fx.env)
        before = fx.env_text(), fx.head()
        _assert_unchanged(fx, fx.run("update", "--unsigned", "release"), *before)

    def test_a_bad_name_is_still_refused(self, fx):
        before = fx.env_text(), fx.head()
        _assert_unchanged(fx, fx.run("update", "--unsigned", "../v0"), *before)

    def test_without_the_flag_the_refusal_names_it(self, fx):
        fx.commit("v1")
        fx.tag("v1")
        result = fx.run("update", "v1")
        assert result.returncode == 65
        assert "--unsigned" in result.stderr

    def test_a_signed_release_after_it_carries_the_mark_to_previous(self, fx):
        fx.commit("v1")
        fx.tag("v1")
        assert fx.run("update", "--unsigned", "v1").returncode == 0
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v2\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v1\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG_UNSIGNED=1\n" in fx.env_text()

    def test_rollback_returns_to_a_tag_installed_unsigned(self, fx):
        fx.commit("v1")
        fx.tag("v1")
        assert fx.run("update", "--unsigned", "v1").returncode == 0
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        assert fx.run("update", "v2").returncode == 0
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert "ISTOTA_TAG_UNSIGNED=1\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v2\n" in fx.env_text()
        assert "ISTOTA_PREVIOUS_TAG_UNSIGNED=\n" in fx.env_text()

    def test_rollback_to_an_unsigned_tag_nobody_accepted_is_refused(self, fx):
        """The mark is what accepted it; an unsigned previous tag without one
        (.env edited by hand) is verified like any release."""
        fx.commit("v1")
        fx.tag("v1")
        (fx.stack / ".env").write_text(
            "COMPOSE_PROFILES=\nISTOTA_TAG=v0\nISTOTA_PREVIOUS_TAG=v1\n"
        )
        _git(fx.src, "fetch", "-q", "--tags", "origin", env=fx.env)
        before = fx.env_text(), fx.head()
        result = fx.run("rollback")
        _assert_unchanged(fx, result, *before)


def _tag_object(fx: Fixture, tag: str) -> str:
    return _git(fx.origin, "rev-parse", f"refs/tags/{tag}", env=fx.env)


def _env_value(fx: Fixture, key: str) -> str | None:
    values = [line.split("=", 1)[1] for line in fx.env_text().splitlines() if line.startswith(f"{key}=")]
    return values[-1] if values else None


class TestRollback:
    @pytest.fixture
    def updated(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        fx.calls.unlink()
        return fx

    def test_an_older_image_that_refuses_the_database_changes_nothing(self, updated):
        env_before, head_before = updated.env_text(), updated.head()
        result = updated.run("rollback", STUB_CHECK_RC="3")
        assert result.returncode == 3, result.stdout + result.stderr
        assert "REFUSE" in result.stderr
        assert updated.env_text() == env_before
        assert updated.head() == head_before
        assert not any(" up " in f"{call} " for call in updated.docker_calls())

    def test_it_asks_the_older_image_before_switching(self, updated):
        result = updated.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v0\n" in updated.env_text()
        assert "ISTOTA_PREVIOUS_TAG=v1\n" in updated.env_text()
        calls = updated.docker_calls()
        check = next(i for i, call in enumerate(calls) if "--check-schema" in call)
        up = next(i for i, call in enumerate(calls) if call.endswith("up -d --remove-orphans"))
        assert check < up
        assert "--entrypoint istota-drop daemon istota init --check-schema" in calls[check]

    def test_a_release_from_before_the_rename_has_its_image_tagged_first(self, updated):
        """v0's image is istota-istota:v0. Unless it is tagged istota:v0 first,
        the schema check's `compose run` would build one from this checkout."""
        result = updated.run("rollback", STUB_RENAMED_IMAGE_MISSING="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = updated.docker_calls()
        tag = calls.index("image tag istota-istota:v0 istota:v0")
        check = next(i for i, call in enumerate(calls) if "--check-schema" in call)
        assert tag < check

    # By tag object: `update` records the tag object it installed, and
    # rollback returns by it rather than by a signature the key trusted now may
    # not accept (a release key rotation). A ref that moved since is refused; a
    # tag installed before the pin existed is verified as before.

    @pytest.fixture
    def two_releases(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        fx.calls.unlink()
        return fx

    def test_an_update_records_the_tag_object_and_moves_the_old_one(self, two_releases):
        fx = two_releases
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == _tag_object(fx, "v2")
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v1")

    def test_a_tag_from_before_the_pin_leaves_the_previous_object_empty(self, fx):
        """The fixture's .env names v0 with no object, as an install from
        before the spec does."""
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == _tag_object(fx, "v1")
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == ""

    def test_an_unsigned_tag_records_no_object(self, two_releases):
        fx = two_releases
        fx.commit("v3")
        fx.tag("v3")
        result = fx.run("update", "--unsigned", "v3")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == ""
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v2")

    def test_reinstalling_the_same_tag_keeps_the_previous_object(self, two_releases):
        fx = two_releases
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG") == "v1"
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v1")

    def test_a_rollback_across_a_rotation_follows_the_pin(self, fx):
        """v1 is signed by the old key, v2 by the new one with record 1; after
        v2 the old key is retired, and v1 would no longer verify."""
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        rotation.write_record(fx.origin / "host" / "release-keys", 1, fx.release_key, fx.other_key)
        _git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
        fx.commit("v2")
        fx.tag("v2", key=fx.other_key)
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert rotation.pub(fx.other_key) in (fx.stack / "allowed_signers").read_text()

        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        v1 = _tag_object(fx, "v1")
        assert f"v1 was verified when it was installed (tag object {v1[:12]})" in result.stdout
        assert _env_value(fx, "ISTOTA_TAG") == "v1"
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == v1
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG") == "v2"
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v2")
        assert fx.head() == _git(fx.origin, "rev-parse", "v1^{commit}", env=fx.env)
        assert rotation.pub(fx.other_key) in (fx.stack / "allowed_signers").read_text()

    def test_a_ref_that_moved_since_install_is_refused(self, two_releases):
        """Re-signed by the trusted key and naming itself v1: it would verify,
        and is still not what was installed."""
        fx = two_releases
        fx.commit("v1, again")
        _git(
            fx.origin, "-c", "gpg.format=ssh", "-c", f"user.signingkey={fx.release_key}.pub",
            "tag", "-f", "-s", "v1", "-m", "release v1", env=fx.env,
        )
        _git(fx.src, "fetch", "-q", "origin", "+refs/tags/v1:refs/tags/v1", env=fx.env)
        env_before, head_before = fx.env_text(), fx.head()
        result = fx.run("rollback")
        assert result.returncode == 65, result.stdout + result.stderr
        assert "REFUSE" in result.stderr and "moved" in result.stderr
        assert fx.env_text() == env_before
        assert fx.head() == head_before
        assert not any(" up " in f"{call} " or "--check-schema" in call for call in fx.docker_calls())

    def test_a_tag_from_before_the_pin_is_verified_against_the_key_trusted_now(self, fx):
        """v0 was installed with no object. After a rotation its old-key
        signature no longer verifies, and the refusal names the explicit way."""
        rotation.write_record(fx.origin / "host" / "release-keys", 1, fx.release_key, fx.other_key)
        _git(fx.origin, "add", "-A", "host/release-keys", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.other_key)
        assert fx.run("update", "v1").returncode == 0
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == ""
        env_before, head_before = fx.env_text(), fx.head()
        result = fx.run("rollback")
        assert result.returncode == 65, result.stdout + result.stderr
        assert "is not signed by the key" in result.stderr
        assert "`istota-stack update --unsigned v0`" in result.stderr
        assert fx.env_text() == env_before
        assert fx.head() == head_before

    def test_a_tag_from_before_the_pin_still_rolls_back_on_the_same_key(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _env_value(fx, "ISTOTA_TAG") == "v0"
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == _tag_object(fx, "v0")
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v1")

    def test_a_pin_for_another_tag_is_not_a_moved_ref(self, two_releases):
        """A release from before the pin rewrites the tags and leaves the
        objects, so the pin can name another tag. That is no pin at all: the
        previous tag is verified as before, rather than refused as moved."""
        fx = two_releases
        stale = (fx.stack / ".env").read_text().replace(
            f"ISTOTA_PREVIOUS_TAG_OBJECT={_tag_object(fx, 'v1')}",
            f"ISTOTA_PREVIOUS_TAG_OBJECT={_tag_object(fx, 'v0')}",
        )
        (fx.stack / ".env").write_text(stale)
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "moved" not in result.stderr
        assert _env_value(fx, "ISTOTA_TAG") == "v1"
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == _tag_object(fx, "v1")

    def test_an_unsigned_previous_tag_returns_without_an_object(self, two_releases):
        fx = two_releases
        fx.commit("v3")
        fx.tag("v3")
        assert fx.run("update", "--unsigned", "v3").returncode == 0
        fx.commit("v4")
        fx.tag("v4", key=fx.release_key)
        assert fx.run("update", "v4").returncode == 0
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == ""
        result = fx.run("rollback")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _env_value(fx, "ISTOTA_TAG") == "v3"
        assert _env_value(fx, "ISTOTA_TAG_OBJECT") == ""
        assert _env_value(fx, "ISTOTA_PREVIOUS_TAG_OBJECT") == _tag_object(fx, "v4")


class TestTheStateDirectory:
    """The state at /data is /srv/app/istota/data, made on first use and held
    at the mode the container's root phase needs on every start."""

    @staticmethod
    def _index(calls: list[str], test) -> int | None:
        return next((i for i, call in enumerate(calls) if test(call)), None)

    def _up(self, calls: list[str]) -> int | None:
        return self._index(calls, lambda c: c.endswith("up -d --remove-orphans"))

    def test_compose_is_told_the_directory(self, fx):
        result = _source(fx, 'docker() { echo "data=${ISTOTA_DATA_DIR}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"data={fx.stack / 'data'}"

    def test_the_first_start_makes_the_directory_at_the_mode_holding_only_db(self, fx):
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        data = fx.stack / "data"
        assert data.is_dir() and [p.name for p in data.iterdir()] == ["db"]
        assert stat.S_IMODE(data.stat().st_mode) == 0o711
        assert (data / "db").is_dir() and list((data / "db").iterdir()) == []
        assert self._up(fx.docker_calls()) is not None

    def test_db_is_made_before_any_container_names_the_whatsapp_volume(self, fx, tmp_path):
        """The whatsapp volume is mounted at /data/db/whatsapp; a missing db/
        is then made by Docker as root's, and the daemon cannot open its
        database in it (the restore one-shot could not stage in it either)."""
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = fx.run("apply", str(plan))
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.stack / "data" / "db").is_dir()
        assert stat.S_IMODE((fx.stack / "data" / "db").stat().st_mode) == 0o755

    def test_a_link_at_db_is_not_followed(self, fx, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(mode=0o700)
        data = fx.stack / "data"
        data.mkdir(mode=0o711)
        (data / "db").symlink_to(elsewhere)
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (data / "db").is_symlink()
        assert stat.S_IMODE(elsewhere.stat().st_mode) == 0o700
        assert list(elsewhere.iterdir()) == []

    def test_an_existing_directory_is_kept_and_used(self, fx):
        data = fx.stack / "data"
        (data / "db").mkdir(parents=True)
        (data / "db" / "istota.db").write_bytes(b"SQLite format 3\0framework")
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (data / "db" / "istota.db").read_bytes() == b"SQLite format 3\0framework"
        assert not any(" volume " in f" {c} " for c in fx.docker_calls()), "no volume is consulted"

    def test_a_one_shot_container_makes_it_too(self, fx, tmp_path):
        """`apply` or `setup` before any `up`: the bind needs the directory."""
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = fx.run("apply", str(plan))
        assert result.returncode == 0, result.stdout + result.stderr
        assert stat.S_IMODE((fx.stack / "data").stat().st_mode) == 0o711

    def test_up_renders_the_devbox_file_itself(self, fx):
        """The file an older istota-stack rendered names the state volume. The
        script that starts the stack renders it again, against its own /data,
        or compose creates an empty volume for the devbox's repos."""
        devbox = fx.stack / "compose.devbox.yml"
        devbox.write_text('{"services": {"devbox-alice": {"volumes": [{"source": "data"}]}}}\n')
        devbox.chmod(0o644)
        result = fx.run("up", STUB_DEVBOX_COMPOSE='{"services": {"devbox-alice": {"image": "x"}}}')
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        render = self._index(calls, lambda c: "devbox compose-file" in c)
        assert render is not None, calls
        assert calls[render].endswith(f"--state-dir {fx.stack / 'data'}")
        assert render < self._up(calls)
        assert '"image": "x"' in devbox.read_text()

    def test_up_without_a_devbox_renders_nothing(self, fx):
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not any("devbox compose-file" in c for c in fx.docker_calls())

    def test_update_renders_the_devbox_against_the_directory(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        render = [c for c in fx.docker_calls() if "devbox compose-file" in c]
        assert render and all(c.endswith(f"--state-dir {fx.stack / 'data'}") for c in render)

    def test_an_existing_directory_is_set_to_the_mode_the_root_phase_needs(self, fx):
        """The first release made it 0700, which the container's root phase,
        holding no DAC capability, cannot pass through to the mounts below
        /data: the daemon then failed at every start."""
        data = fx.stack / "data"
        data.mkdir(mode=0o700)
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert stat.S_IMODE(data.stat().st_mode) == 0o711

    def test_the_mode_lets_a_process_without_dac_capabilities_through(self):
        """The root phase runs as uid 0 with CHOWN and FOWNER but no
        DAC_OVERRIDE or DAC_READ_SEARCH, and the directory is uid 10001's, so
        what it gets is the bits for others: search, and nothing to list."""
        mode = int(re.search(r'^DATA_MODE=(\d+)$', SCRIPT.read_text(), re.M).group(1), 8)
        assert mode & stat.S_IXOTH
        assert not mode & (stat.S_IROTH | stat.S_IWOTH)

    def test_provision_makes_the_directory_with_the_same_mode(self):
        mode = re.search(r'^DATA_MODE=(\d+)$', SCRIPT.read_text(), re.M).group(1)
        provision = (REPO / "host" / "provision.sh").read_text()
        made = re.findall(r'install -d -m (\d+) .*"\$\{STACK\}/data"', provision)
        assert made == [mode], made


class TestTheServiceFollowsTheCheckout:
    """A rollback to a release from before the rename checks out a compose
    file whose daemon service is still called `istota`."""

    def test_an_old_checkout_is_exec_d_as_istota(self, fx):
        (fx.src / "docker" / "docker-compose.yml").write_text("services:\n  istota:\n    image: x\n")
        result = fx.run("exec", "istota", "doctor")
        assert result.returncode == 0, result.stderr
        assert fx.docker_calls()[-1].endswith("exec -T istota istota-drop istota doctor")

    def test_the_shipped_compose_file_is_exec_d_as_daemon(self, fx):
        shutil.copy(REPO / "docker" / "docker-compose.yml", fx.src / "docker" / "docker-compose.yml")
        result = fx.run("exec", "istota", "doctor")
        assert result.returncode == 0, result.stderr
        assert fx.docker_calls()[-1].endswith("exec -T daemon istota-drop istota doctor")


class TestApply:
    @pytest.mark.parametrize(("rc", "flags", "restarted"), [
        ("2", [], True), ("0", [], False), ("2", ["--dry-run"], False), ("1", [], False),
    ])
    def test_the_stack_restarts_only_on_a_real_change(self, fx, tmp_path, rc, flags, restarted):
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = fx.run("apply", str(plan), *flags, STUB_APPLY_RC=rc)
        assert result.returncode == int(rc), result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any(
            "--entrypoint istota-drop" in call and call.endswith(
                f"daemon istota apply -f /plan/plan.toml{''.join(' ' + f for f in flags)} --format json")
            for call in calls
        ), calls
        assert any(call.endswith(" restart") for call in calls) is restarted

    def test_an_added_devbox_user_is_rendered_and_brought_up(self, fx, tmp_path):
        """A change to [devbox] users needs the devbox services re-rendered and
        created, which a restart alone does not do."""
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        rendered = '{"services": {"devbox-alice": {}}}'
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_DEVBOX_COMPOSE=rendered)
        assert result.returncode == 2, result.stdout + result.stderr
        assert rendered in (fx.stack / "compose.devbox.yml").read_text()
        calls = fx.docker_calls()
        up = next(i for i, call in enumerate(calls) if call.endswith("up -d --remove-orphans"))
        restart = next(i for i, call in enumerate(calls) if call.endswith(" restart"))
        assert up < restart
        assert "compose.devbox.yml" in calls[up]

    def test_a_stack_that_is_down_stays_down(self, fx, tmp_path):
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_STACK_DOWN="1")
        assert result.returncode == 2, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(call.endswith(" restart") or " up " in f"{call} " for call in calls), calls


def _result(*, dry_run=False, changed=False, partial=False, restart=False, errors=()) -> dict:
    """`istota apply --format json`'s result document, as the stub prints it."""
    return {
        "version": 1, "dry_run": dry_run, "changed": changed, "partial": partial,
        "restart_required": restart, "counts": {}, "operations": [], "warnings": [],
        "errors": [{"code": code, "path": []} for code in errors],
    }


SIDECAR_VALUE = "sidecar-value-never-on-argv"


class TestApplyResult:
    """`istota-stack apply` reads the apply's structured result: stdout is
    that document alone, and the stack restarts once, only for a committed
    change the result says needs it (the declarative settings spec, Stage 17).
    """

    @pytest.fixture
    def plan(self, tmp_path) -> Path:
        plan = tmp_path / "plan.json"
        plan.write_text('{"config": {}}')
        return plan

    def _restarts(self, fx) -> int:
        return sum(call.endswith(" restart") for call in fx.docker_calls())

    @pytest.mark.parametrize(("rc", "document", "restarts", "says"), [
        ("2", _result(changed=True, restart=True), 1, ""),
        ("2", _result(changed=True), 0, "read without a restart"),
        ("0", _result(), 0, ""),
        ("0", _result(dry_run=True), 0, ""),
        ("2", _result(dry_run=True, changed=True, restart=True), 0, "dry run"),
        ("1", _result(errors=["validation_error"]), 0, "before any change was applied"),
    ], ids=["restart-required", "content-only", "unchanged-or-marker-only", "dry-run-unchanged",
            "dry-run-changed", "refused"])
    def test_one_restart_and_only_when_the_result_needs_it(self, fx, plan, rc, document, restarts, says):
        flags = ["--dry-run"] if document["dry_run"] else []
        result = fx.run("apply", str(plan), *flags, STUB_APPLY_RC=rc, STUB_APPLY_RESULT=json.dumps(document))
        assert result.returncode == int(rc), result.stdout + result.stderr
        assert json.loads(result.stdout) == document
        assert self._restarts(fx) == restarts
        assert says in result.stderr

    def test_a_partial_apply_restarts_nothing_and_says_what_to_do(self, fx, plan):
        document = _result(changed=True, partial=True, restart=True, errors=["state_changed"])
        result = fx.run("apply", str(plan), STUB_APPLY_RC="1", STUB_APPLY_RESULT=json.dumps(document))
        assert result.returncode == 1, result.stdout + result.stderr
        assert json.loads(result.stdout) == document
        assert self._restarts(fx) == 0
        assert "partially applied" in result.stderr
        assert "restart the stack" in result.stderr
        assert "nothing was written" not in result.stdout + result.stderr

    def test_a_restart_keeps_stdout_the_document_alone(self, fx, plan):
        document = _result(changed=True, restart=True)
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_APPLY_RESULT=json.dumps(document))
        assert result.returncode == 2, result.stderr
        assert result.stdout.splitlines() == [json.dumps(document)]
        assert "restarting the stack" in result.stderr

    @pytest.mark.parametrize("output", ["", "usage: istota apply [-h]", '{"version": 2}'])
    def test_no_result_document_is_a_failure_and_restarts_nothing(self, fx, plan, output):
        """An image older than the script exits 2 on an unknown --format, which
        must not read as a change."""
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_APPLY_RESULT=output)
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert "without a result document" in result.stderr

    def test_an_exit_the_result_contradicts_restarts_nothing(self, fx, plan):
        document = _result(changed=True, restart=True)
        result = fx.run("apply", str(plan), STUB_APPLY_RC="0", STUB_APPLY_RESULT=json.dumps(document))
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._restarts(fx) == 0

    def test_check_passes_through_without_a_result_or_a_restart(self, fx, plan):
        result = fx.run("apply", str(plan), "--check", "--json", STUB_APPLY_RC="0")
        assert result.returncode == 0, result.stdout + result.stderr
        call = next(c for c in fx.docker_calls() if " istota apply " in f"{c} ")
        assert call.endswith("istota apply -f /plan/plan.json --check --json")
        assert self._restarts(fx) == 0

    def test_format_text_is_refused(self, fx, plan):
        result = fx.run("apply", str(plan), "--format", "text")
        assert result.returncode == 64
        assert not any(" istota apply " in f"{c} " for c in fx.docker_calls())


class TestApplyNoRestart:
    """`apply --no-restart` leaves the restart a committed change needs to the
    next apply, so the management role's two applies (the config, then the
    user settings) restart the stack once between them (ISSUE-741). What is
    owed is a file in the stack directory, so a play that fails between the
    two still has the restart taken by the next apply that runs."""

    @pytest.fixture
    def plan(self, tmp_path) -> Path:
        plan = tmp_path / "plan.json"
        plan.write_text('{"config": {}}')
        return plan

    def _restarts(self, fx) -> int:
        return sum(call.endswith(" restart") for call in fx.docker_calls())

    def _owed(self, fx) -> Path:
        return fx.stack / ".restart-owed"

    def _apply(self, fx, plan, *flags, rc="2", **document):
        return fx.run("apply", str(plan), *flags, STUB_APPLY_RC=rc,
                      STUB_APPLY_RESULT=json.dumps(_result(**document)))

    def test_a_change_needing_a_restart_is_owed_not_restarted(self, fx, plan):
        document = _result(changed=True, restart=True)
        result = fx.run("apply", str(plan), "--no-restart", STUB_APPLY_RC="2", STUB_APPLY_RESULT=json.dumps(document))
        assert result.returncode == 2, result.stdout + result.stderr
        assert json.loads(result.stdout) == document
        assert self._restarts(fx) == 0
        assert self._owed(fx).is_file()
        assert "--no-restart" in result.stderr
        # The flag is istota-stack's own: istota apply is never handed it.
        assert not any("--no-restart" in call for call in fx.docker_calls())

    def test_the_config_and_the_user_settings_restart_once(self, fx, plan):
        """The role's play: a config change, then a profile change."""
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, changed=True, restart=True)
        assert result.returncode == 2, result.stdout + result.stderr
        assert self._restarts(fx) == 1
        assert not self._owed(fx).exists()

    def test_an_unchanged_apply_takes_the_owed_restart(self, fx, plan):
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, rc="0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._restarts(fx) == 1
        assert "an earlier apply" in result.stderr
        assert not self._owed(fx).exists()

    def test_a_refused_apply_still_takes_the_owed_restart(self, fx, plan):
        """A refusal wrote nothing, and what the earlier apply committed is
        in place, so the stack is restarted onto it."""
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, rc="1", errors=["validation_error"])
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._restarts(fx) == 1
        assert not self._owed(fx).exists()

    def test_a_partial_apply_leaves_the_owed_restart_owed(self, fx, plan):
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, rc="1", changed=True, partial=True, errors=["state_changed"])
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert self._owed(fx).is_file()
        assert "an earlier apply" in result.stderr

    def test_a_dry_run_leaves_the_owed_restart_owed(self, fx, plan):
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, "--dry-run", dry_run=True, changed=True, restart=True)
        assert result.returncode == 2, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert self._owed(fx).is_file()

    def test_a_second_no_restart_apply_keeps_it_owed(self, fx, plan):
        """A play that failed before its user settings: the next play's
        config apply, unchanged, still defers to the user settings after it."""
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = self._apply(fx, plan, "--no-restart", rc="0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert self._owed(fx).is_file()

    def test_a_change_read_without_a_restart_owes_nothing(self, fx, plan):
        result = self._apply(fx, plan, "--no-restart", changed=True)
        assert result.returncode == 2, result.stdout + result.stderr
        assert not self._owed(fx).exists()

    def test_a_stack_that_is_down_owes_nothing(self, fx, plan):
        """The role's first converge: the stack starts on the new config, so
        the user settings apply after it has nothing more to restart for."""
        result = fx.run("apply", str(plan), "--no-restart", STUB_APPLY_RC="2", STUB_STACK_DOWN="1",
                        STUB_APPLY_RESULT=json.dumps(_result(changed=True, restart=True)))
        assert result.returncode == 2, result.stdout + result.stderr
        assert not self._owed(fx).exists()
        assert self._apply(fx, plan, rc="0").returncode == 0
        assert self._restarts(fx) == 0

    def test_a_stack_that_is_down_clears_what_is_owed(self, fx, plan):
        """Its next start reads the config as it is."""
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = fx.run("apply", str(plan), STUB_APPLY_RC="0", STUB_STACK_DOWN="1",
                        STUB_APPLY_RESULT=json.dumps(_result()))
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert not self._owed(fx).exists()

    def test_check_neither_takes_nor_clears_it(self, fx, plan):
        assert self._apply(fx, plan, "--no-restart", changed=True, restart=True).returncode == 2
        result = fx.run("apply", str(plan), "--check", "--json", STUB_APPLY_RC="0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._restarts(fx) == 0
        assert self._owed(fx).is_file()


class TestApplySidecar:
    """A credential sidecar reaches the one-shot as a read-only file of uid
    10001's at /secrets, its path on argv and its value nowhere else; the
    staging is gone afterwards, whatever the outcome."""

    @pytest.fixture
    def files(self, tmp_path):
        plan = tmp_path / "plan.json"
        plan.write_text('{"users": {"alice": {"secrets": [{"service": "karakeep", "keys": ["api_key"]}]}}}')
        sidecar = tmp_path / "creds" / "plan.json"
        sidecar.parent.mkdir()
        sidecar.write_text(json.dumps({"users": {"alice": {"karakeep": {"api_key": SIDECAR_VALUE}}}}))
        sidecar.chmod(0o600)
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        return plan, sidecar, scratch

    def _seen(self, fx) -> list[list[str]]:
        path = Path(f"{fx.calls}.seen")
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @pytest.mark.parametrize("rc", ["2", "1"])
    def test_the_sidecar_is_bound_read_only_and_its_value_stays_off_argv(self, fx, files, rc):
        plan, sidecar, scratch = files
        result = fx.run("apply", str(plan), "--secrets-file", str(sidecar), "--dry-run",
                        STUB_APPLY_RC=rc, TMPDIR=str(scratch))
        assert result.returncode == int(rc), result.stdout + result.stderr
        call = next(c for c in fx.docker_calls() if " istota apply " in f"{c} ")
        assert ":/secrets:ro " in call and ":/plan:ro " in call
        assert call.endswith(
            "istota apply -f /plan/plan.json --secrets-file /secrets/plan.json --dry-run --format json")
        seen = {(target, name): (mode, text) for target, name, mode, text in self._seen(fx)}
        # The same basename as the plan: each is kept in a directory of its own.
        assert seen[("/secrets", "plan.json")] == ("0o400", sidecar.read_text())
        assert seen[("/plan", "plan.json")] == ("0o400", plan.read_text())
        assert SIDECAR_VALUE not in fx.calls.read_text()
        assert SIDECAR_VALUE not in result.stdout + result.stderr
        assert list(scratch.iterdir()) == [], "the staging directory was left behind"

    def test_the_equals_form_is_the_same(self, fx, files):
        plan, sidecar, _ = files
        result = fx.run("apply", str(plan), f"--secrets-file={sidecar}", "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any("--secrets-file /secrets/plan.json" in c for c in fx.docker_calls())

    @pytest.mark.parametrize("problem", ["group-readable", "link", "missing"])
    def test_a_sidecar_that_is_not_a_private_file_reaches_nothing(self, fx, files, problem):
        plan, sidecar, scratch = files
        if problem == "group-readable":
            sidecar.chmod(0o640)
        elif problem == "link":
            link = sidecar.with_name("link.json")
            link.symlink_to(sidecar)
            sidecar = link
        else:
            sidecar = sidecar.with_name("absent.json")
        result = fx.run("apply", str(plan), "--secrets-file", str(sidecar), TMPDIR=str(scratch))
        assert result.returncode == 1
        assert "private regular file" in result.stderr
        assert not any(" istota apply " in f"{c} " for c in fx.docker_calls())
        assert list(scratch.iterdir()) == []

    @pytest.mark.parametrize(("mode", "reached"), [(0o600, True), (0o644, False)])
    def test_a_role_vars_input_meets_the_same_rule(self, fx, files, mode, reached):
        plan, _, _ = files
        plan.chmod(mode)
        result = fx.run("apply", str(plan), "--input-format", "role-vars", "--dry-run")
        assert any(" istota apply " in f"{c} " for c in fx.docker_calls()) is reached, result.stderr
        assert (result.returncode == 0) is reached


class TestAProfileTurnedOffStopsItsService:
    """Compose leaves a container running when its service's profile is no
    longer active: `down` and `up --remove-orphans` both count it as defined.
    Found by the vm tier with the browser profile (ISTOTA_VM_CONTROL unset,
    `tests/vm/test_management_role.py`)."""

    CONTAINERS = "c-daemon daemon\\nc-web web\\nc-browser browser\\n"

    def test_up_removes_the_container_of_a_service_no_profile_names(self, fx):
        result = fx.run("up", STUB_PROJECT_CONTAINERS=self.CONTAINERS)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        up = next(i for i, call in enumerate(calls) if call.endswith("up -d --remove-orphans"))
        removed = [i for i, call in enumerate(calls) if call.startswith("rm -f ")]
        assert [calls[i] for i in removed] == ["rm -f c-browser"], calls
        assert removed[0] > up

    def test_a_config_change_does_the_same(self, fx, tmp_path):
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_PROJECT_CONTAINERS=self.CONTAINERS)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "rm -f c-browser" in fx.docker_calls()

    def test_an_update_does_the_same(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_PROJECT_CONTAINERS=self.CONTAINERS)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "rm -f c-browser" in fx.docker_calls()

    def test_nothing_is_removed_when_every_service_is_active(self, fx):
        result = fx.run("up", STUB_PROJECT_CONTAINERS="c-daemon daemon\\nc-web web\\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not [call for call in fx.docker_calls() if call.startswith("rm ")]


class TestImportBareMetal:
    """The import replaces the database and the master key, so it runs only
    while the stack is down: the daemon's own lock is in a /tmp the one-shot
    container does not share."""

    def test_it_refuses_while_the_stack_is_up(self, fx, tmp_path):
        export = tmp_path / "import"
        export.mkdir()
        result = fx.run("import-bare-metal", str(export), "--ingress", "proxied")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "running" in result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls()), fx.docker_calls()

    def test_it_runs_in_a_one_shot_with_the_export_and_secrets_mounted(self, fx, tmp_path):
        export = tmp_path / "import"
        export.mkdir()
        result = fx.run(
            "import-bare-metal", str(export), "--ingress", "proxied", "--dry-run",
            STUB_STACK_DOWN="1",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.docker_calls()[-1].endswith(
            f"run --rm --no-deps -T --entrypoint istota-drop "
            f"-v {export}:/import:ro -v {fx.stack}/secrets:/secrets "
            "daemon istota migrate import-bare-metal --source /import --ingress proxied --dry-run"
        ), fx.docker_calls()

    def test_a_missing_export_directory_is_refused(self, fx, tmp_path):
        result = fx.run("import-bare-metal", str(tmp_path / "nowhere"), STUB_STACK_DOWN="1")
        assert result.returncode == 1
        assert fx.docker_calls() == []


class TestRestore:
    """The local VM's recovery, VM half: the master key on stdin, the config and
    the databases from the workspace's backups, in a one-shot container with the
    stack down (`istota migrate restore-workspace`)."""

    KEY = "5e" * 32

    def _restore(self, fx: Fixture, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), "restore", *args], capture_output=True, text=True,
            input=self.KEY + "\n", env={**fx.env, **extra_env}, timeout=60,
        )

    def test_it_refuses_while_the_stack_is_up(self, fx):
        result = self._restore(fx)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "running" in result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls()), fx.docker_calls()

    def test_the_key_reaches_the_one_shot_on_stdin_alone(self, fx):
        result = self._restore(fx, "--date", "2026-10-10", STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        run = next(call for call in calls if "restore-workspace" in call)
        assert re.search(
            r"run --rm --no-deps -T --entrypoint istota-drop -v \S+/\.restore\.\w+:/vm "
            r"-v \S+/secrets:/vm/secrets "
            r"daemon istota migrate restore-workspace --vm-dir /vm --date 2026-10-10$", run), run
        assert Path(f"{fx.calls}.stdin").read_text() == self.KEY + "\n"
        assert not any(self.KEY in call for call in calls)
        assert (fx.stack / "config").is_dir()

    def test_its_exit_status_comes_back(self, fx):
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORE_RC="1")
        assert result.returncode == 1, result.stdout + result.stderr

    def test_without_an_image_nothing_runs(self, fx):
        (fx.stack / ".env").write_text("COMPOSE_PROFILES=\n")
        result = self._restore(fx, STUB_STACK_DOWN="1")
        assert result.returncode == 1, result.stdout + result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls())

    def test_the_stack_files_go_back_with_this_vms_tag(self, fx):
        """The backed-up .env names the old VM's tag, whose images this VM never
        built."""
        result = self._restore(
            fx, STUB_STACK_DOWN="1",
            STUB_RESTORED_STACK_ENV="COMPOSE_PROFILES=browser\nNGINX_PUBLISH=127.0.0.1:8181:80\n"
                                    "ISTOTA_TAG=v-old\nISTOTA_PREVIOUS_TAG=v-older\n"
                                    "ISTOTA_TAG_OBJECT=0ld0\nISTOTA_PREVIOUS_TAG_OBJECT=0ld1\n",
            STUB_RESTORED_HOST_ENV="STORAGE=host-folder\nINGRESS=local\nHOST_LOOPBACK_ALLOW=11434\n")
        assert result.returncode == 0, result.stdout + result.stderr
        env = fx.env_text()
        assert "COMPOSE_PROFILES=browser\n" in env
        assert "NGINX_PUBLISH=127.0.0.1:8181:80\n" in env
        assert "ISTOTA_TAG=v0\n" in env and "v-old" not in env and "v-older" not in env
        # The pins are this VM's too: a pin is what lets rollback skip the
        # signature check.
        assert "0ld0" not in env and "0ld1" not in env
        assert "INGRESS=local\n" in (fx.stack / "host.env").read_text()
        assert not list(fx.stack.glob(".restore.*")), "the staging directory was left behind"

    # What decides whom this machine trusts, what it runs and who reaches it.
    KEPT_HOST = {
        "RELEASE_SIGNING_KEY": ("ssh-ed25519 AAAAmine releases", "ssh-ed25519 AAAAother releases"),
        "HOST_LOOPBACK_BLOCK": ("1", "0"),
        "HOST_GATEWAY_ADDR": ("192.168.5.2", "192.0.2.1"),
        "HOST_LOOPBACK_ALLOW": ("", "11434"),
        "HOST_PRIVATE_BLOCK": ("1", "0"),
        "HOST_PRIVATE_ALLOW": ("10.0.0.5", "10.0.0.0/8 192.168.1.4:443"),
        "SECURITY_UPDATES_ENABLED": ("1", "0"),
        "SITE_DIR": ("", "/srv/site"),
        "APT_MIRROR": ("", "http://mirror.example.test/debian"),
        "ACME_SERVER": ("", "https://ca.example.test/dir"),
        "SSL_CERT_FILE": ("", "/data/ca.pem"),
        "STORAGE": ("host-folder", "local"),
        "ISTOTA_DEVBOX_SUBNET": ("", "192.0.2.0/24"),
        "CLAUDE_CODE_VERSION": ("", "0.0.1"),
        "INSTALL_NODE": ("", "1"),
    }
    KEPT_ENV = {
        "ISTOTA_IMAGE": ("", "registry.example.test/other:1"),
        "BROWSER_VNC_BIND": ("", "0.0.0.0"),
        "BROWSER_API_BIND": ("", "0.0.0.0"),
    }

    def test_what_guards_the_machine_keeps_the_machines_value(self, fx):
        with (fx.stack / "host.env").open("w") as fh:
            fh.write("INGRESS=local\n")
            fh.writelines(f"{k}={mine}\n" for k, (mine, _) in self.KEPT_HOST.items() if mine)
        result = self._restore(
            fx, STUB_STACK_DOWN="1",
            STUB_RESTORED_STACK_ENV="COMPOSE_PROFILES=browser\n"
            + "".join(f"{k}={theirs}\n" for k, (_, theirs) in self.KEPT_ENV.items()),
            STUB_RESTORED_HOST_ENV="INGRESS=local\n"
            + "".join(f"{k}={theirs}\n" for k, (_, theirs) in self.KEPT_HOST.items()))
        assert result.returncode == 0, result.stdout + result.stderr
        host = dict(line.split("=", 1) for line in (fx.stack / "host.env").read_text().splitlines())
        env = dict(line.split("=", 1) for line in fx.env_text().splitlines() if "=" in line)
        assert {k: host.get(k, "") for k in self.KEPT_HOST} == {k: mine for k, (mine, _) in self.KEPT_HOST.items()}
        assert not set(self.KEPT_ENV) & {k for k, v in env.items() if v}
        assert env["COMPOSE_PROFILES"] == "browser"
        said = result.stdout
        for key, (_, theirs) in self.KEPT_HOST.items():
            assert f"{key}={theirs} (host.env)" in said, key
        for key in ("BROWSER_VNC_BIND", "BROWSER_API_BIND"):
            assert f"{key}=0.0.0.0 (.env)" in said
        assert "istota-stack host-env" in said and "provision.sh" in said

    def test_a_setting_that_is_already_so_is_not_reported(self, fx):
        (fx.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\nHOST_LOOPBACK_BLOCK=1\n")
        result = self._restore(
            fx, STUB_STACK_DOWN="1",
            STUB_RESTORED_HOST_ENV="STORAGE=host-folder\nINGRESS=local\nHOST_LOOPBACK_BLOCK=1\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "not restored" not in result.stdout

    def test_a_credential_or_a_control_byte_is_not_printed(self, fx):
        result = self._restore(
            fx, STUB_STACK_DOWN="1",
            STUB_RESTORED_STACK_ENV="VNC_PASSWORD=stub-value-one\nODD=\u009bstub\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "VNC_PASSWORD (.env)" in result.stdout and "stub-value-one" not in result.stdout + result.stderr
        assert "ODD (.env)" in result.stdout and "\u009b" not in result.stdout

    DIRECT_ENV = ("DOMAIN=bot.example.test\nNGINX_PUBLISH=80:80\nNGINX_PUBLISH_TLS=443:443\n"
                  "ISTOTA_WEB_INSECURE_COOKIES=0\nCOMPOSE_PROFILES=browser,signaling\n"
                  "NGINX_CLIENT_MAX_BODY_SIZE=1g\nWEB_PORT=8800\n")
    DIRECT_HOST = ("INGRESS=direct\nDOMAIN=bot.example.test\nTLS_CERT_SOURCE=acme\n"
                   "ACME_EMAIL=ops@example.test\n")

    def test_a_direct_server_comes_back_as_it_was(self, fx):
        """A new server's host.env names a release key and the mount, no ingress."""
        (fx.stack / "host.env").write_text("STORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\n")
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=self.DIRECT_ENV,
                               STUB_RESTORED_HOST_ENV="STORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\n" + self.DIRECT_HOST)
        assert result.returncode == 0, result.stdout + result.stderr
        for line in self.DIRECT_ENV.splitlines():
            assert f"{line}\n" in fx.env_text(), line
        host = (fx.stack / "host.env").read_text()
        assert host == "STORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\n" + self.DIRECT_HOST
        assert "not restored" not in result.stdout
        assert "served on every address" in result.stdout

    PROXIED_ENV = ("NGINX_PUBLISH=127.0.0.1::80\nNGINX_PUBLISH_TLS=10.0.0.5:8443:443\n"
                   "ISTOTA_WEB_INSECURE_COOKIES=0\n")
    PROXIED_HOST = ("INGRESS=proxied\nDOMAIN=bot.example.test\nTLS_CERT_SOURCE=self-signed\n"
                    "LISTEN_ADDR=10.0.0.5\nLISTEN_PORT=8443\nUPSTREAM_PROXY=10.0.0.9\n")

    def test_a_proxied_way_in_waits_for_this_machines_addresses(self, fx):
        """The address it listens on and the proxies it accepts are never the
        backup's, and proxied ingress cannot start without them."""
        (fx.stack / "host.env").write_text("STORAGE=nextcloud\n")
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=self.PROXIED_ENV,
                               STUB_RESTORED_HOST_ENV=self.PROXIED_HOST)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.stack / "host.env").read_text() == "STORAGE=nextcloud\n"
        assert "NGINX_PUBLISH" not in fx.env_text()
        for line in self.PROXIED_HOST.splitlines():
            assert f"{line} (host.env)" in result.stdout, line
        assert "NGINX_PUBLISH_TLS=10.0.0.5:8443:443 (.env)" in result.stdout

    def test_with_them_set_the_rest_of_a_proxied_way_in_comes_back(self, fx):
        (fx.stack / "host.env").write_text("LISTEN_ADDR=10.0.0.7\nUPSTREAM_PROXY=10.0.0.9\n")
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=self.PROXIED_ENV,
                               STUB_RESTORED_HOST_ENV=self.PROXIED_HOST)
        assert result.returncode == 0, result.stdout + result.stderr
        host = (fx.stack / "host.env").read_text()
        assert "INGRESS=proxied\n" in host and "LISTEN_PORT=8443\n" in host
        assert "LISTEN_ADDR=10.0.0.7\n" in host and "10.0.0.5" not in host
        assert "NGINX_PUBLISH=127.0.0.1::80\n" in fx.env_text()
        assert "NGINX_PUBLISH_TLS=10.0.0.7:8443:443\n" in fx.env_text()

    @pytest.mark.parametrize("own", ["LISTEN_ADDR=10.0.0.7", "UPSTREAM_PROXY=10.0.0.9"])
    def test_a_machine_behind_a_proxy_is_not_opened(self, fx, own):
        (fx.stack / "host.env").write_text(f"{own}\n")
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=self.DIRECT_ENV,
                               STUB_RESTORED_HOST_ENV=self.DIRECT_HOST)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.stack / "host.env").read_text() == f"{own}\n"
        assert "NGINX_PUBLISH" not in fx.env_text()
        assert "INGRESS=direct (host.env)" in result.stdout

    def test_an_emptied_layer_list_is_reported(self, fx):
        """Absent means every layer, so an empty one is a choice to repeat."""
        result = self._restore(fx, STUB_STACK_DOWN="1",
                               STUB_RESTORED_HOST_ENV="INGRESS=local\nISTOTA_LOCAL_LAYERS=\nSITE_DIR=\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_LOCAL_LAYERS= (host.env)" in result.stdout
        assert "SITE_DIR" not in result.stdout

    def test_an_ingress_this_machine_has_is_not_changed(self, fx):
        (fx.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\n")
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=self.DIRECT_ENV,
                               STUB_RESTORED_HOST_ENV=self.DIRECT_HOST)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.stack / "host.env").read_text() == "STORAGE=host-folder\nINGRESS=local\n"
        assert "NGINX_PUBLISH" not in fx.env_text()
        assert "INGRESS=direct (host.env)" in result.stdout

    @pytest.mark.parametrize("line", [
        "NGINX_PUBLISH=0.0.0.0:8080:80", "NGINX_PUBLISH=8080:80", "NGINX_PUBLISH=127.0.0.1:99999:80",
        "NGINX_PUBLISH_TLS=443:443", "ISTOTA_WEB_INSECURE_COOKIES=yes", "WEB_PORT=0", "WEB_PORT=${X}",
        "COMPOSE_PROFILES=browser,other", "DOMAIN=a b", "NGINX_CLIENT_MAX_BODY_SIZE=0",
    ])
    def test_a_value_of_another_shape_is_not_taken(self, fx, line):
        before = fx.env_text()
        result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=f"{line}\n",
                               STUB_RESTORED_HOST_ENV="INGRESS=local\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.env_text() == before
        assert f"{line} (.env)" in result.stdout

    def test_the_profiles_are_setups(self):
        from istota.setup_wizard import CONTAINER_PROFILES

        rule = re.search(r"^PROFILES = (\{.*\})$", SCRIPT.read_text(), re.M)
        import ast

        assert ast.literal_eval(rule.group(1)) == set(CONTAINER_PROFILES)

    def test_what_setup_writes_for_each_ingress_is_taken(self, fx):
        """Held to the wizard, so a changed publish form is not lost on restore."""
        from istota.setup_wizard import ContainerAnswers, render_host_env, render_stack_env

        for ingress, tls in (("local", ""), ("direct", "acme"), ("direct", "files"),
                             ("proxied", ""), ("proxied", "self-signed"), ("proxied", "files")):
            local = ingress == "local"
            answers = ContainerAnswers(
                user_id="alice", hostname="localhost:8181" if local else "bot.example.test",
                ingress=ingress, tls_cert_source=tls, session_secret="s" * 64, profiles=("browser",),
                **({"upstream_proxy": "10.0.0.9", "listen_addr": "10.0.0.5", "listen_port": 8443}
                   if ingress == "proxied" else {}))
            own = "LISTEN_ADDR=10.0.0.5\nUPSTREAM_PROXY=10.0.0.9\n" if ingress == "proxied" else ""
            (fx.stack / "host.env").write_text(f"STORAGE=local\n{own}")
            (fx.stack / ".env").write_text("ISTOTA_TAG=v0\n")
            result = self._restore(fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV=render_stack_env(answers),
                                   STUB_RESTORED_HOST_ENV=render_host_env(answers))
            assert result.returncode == 0, result.stdout + result.stderr
            assert "not restored" not in result.stdout, (ingress, tls, result.stdout)
            assert "NGINX_PUBLISH_TLS=" in fx.env_text()

    def test_the_backups_own_files_are_kept_for_reading(self, fx):
        """The next start copies this machine's files over the day's copies."""
        result = self._restore(fx, STUB_STACK_DOWN="1",
                               STUB_RESTORED_HOST_ENV="INGRESS=local\nHOST_LOOPBACK_ALLOW=11434\n")
        assert result.returncode == 0, result.stdout + result.stderr
        (kept,) = (fx.stack / "backups").glob("restore-*")
        assert str(kept) in result.stdout
        assert (kept / "host.env").read_text() == "INGRESS=local\nHOST_LOOPBACK_ALLOW=11434\n"
        assert kept.stat().st_mode & 0o777 == 0o700
        assert (kept / "host.env").stat().st_mode & 0o777 == 0o600

    def test_the_mac_apps_vm_stays_the_mac_apps(self, fx):
        """ISTOTA_DESKTOP_APP says this VM's images came from a release archive,
        a fact about the VM and not the backed-up install, so it is kept as the
        tag is: without it a config needing Claude Code rebuilds the release."""
        (fx.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\nISTOTA_DESKTOP_APP=1\n")
        result = self._restore(
            fx, STUB_STACK_DOWN="1",
            STUB_RESTORED_HOST_ENV="STORAGE=host-folder\nINGRESS=local\nISTOTA_DESKTOP_APP=\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (fx.stack / "host.env").read_text() == "STORAGE=host-folder\nINGRESS=local\nISTOTA_DESKTOP_APP=1\n"

    def test_without_stack_files_the_vms_own_stay(self, fx):
        env_before = fx.env_text()
        host_before = (fx.stack / "host.env").read_text()
        result = self._restore(fx, STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.env_text() == env_before
        assert (fx.stack / "host.env").read_text() == host_before

    def test_a_refused_restore_puts_nothing_in_place(self, fx):
        result = self._restore(
            fx, STUB_STACK_DOWN="1", STUB_RESTORE_RC="1",
            STUB_RESTORED_STACK_ENV="COMPOSE_PROFILES=browser\n")
        assert result.returncode == 1
        assert "COMPOSE_PROFILES=browser" not in fx.env_text()

    def test_a_profile_the_restored_env_turns_on_is_built(self, fx):
        result = self._restore(
            fx, STUB_STACK_DOWN="1", STUB_RESTORED_STACK_ENV="COMPOSE_PROFILES=browser\n",
            STUB_SERVICES="daemon\\nweb\\nnginx\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0")
        assert result.returncode == 0, result.stdout + result.stderr
        builds = [call for call in fx.docker_calls() if " build " in f"{call} "]
        assert builds and builds[-1].endswith(" build browser"), builds


class TestPushKey:
    """#948: the private push signing key on a stack the management role does
    not manage. `push-key create|import` runs `istota push keygen` or
    `istota push import-key` in a one-shot container with the config
    directory open; import's key arrives on stdin and is on no argv."""

    KEY = "-----BEGIN PRIVATE KEY-----\nstub-not-a-real-key\n-----END PRIVATE KEY-----\n"

    def _run(self, fx: Fixture, *args: str, stdin: str = "", **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), "push-key", *args], capture_output=True, text=True,
            input=stdin, env={**fx.env, **extra_env}, timeout=60,
        )

    def _push_run(self, fx: Fixture) -> str:
        return next(call for call in fx.docker_calls() if " istota push " in f"{call} ")

    @pytest.mark.parametrize("args, command", [
        (("create",), "keygen"),
        (("create", "--force"), "keygen --force"),
        (("import",), "import-key"),
        (("import", "--force"), "import-key --force"),
    ])
    def test_each_action_runs_its_cli_verb_with_the_config_open(self, fx, args, command):
        result = self._run(fx, *args, stdin=self.KEY if args[0] == "import" else "")
        assert result.returncode == 0, result.stdout + result.stderr
        assert re.search(
            r"run --rm --no-deps -T --entrypoint istota-drop daemon istota push " + re.escape(command) + "$",
            self._push_run(fx)), fx.docker_calls()
        assert "push read-only=false" in fx.docker_calls()
        assert "Key ID: stub-key-id" in result.stdout

    def test_the_imported_key_reaches_the_one_shot_on_stdin_alone(self, fx):
        result = self._run(fx, "import", stdin=self.KEY)
        assert result.returncode == 0, result.stdout + result.stderr
        assert Path(f"{fx.calls}.stdin").read_text() == self.KEY
        assert not any("stub-not-a-real-key" in call for call in fx.docker_calls())
        assert "stub-not-a-real-key" not in result.stdout + result.stderr

    def test_import_refuses_a_terminal_on_stdin_even_with_stdout_piped(self, fx):
        """With stdout piped, oneshot passes -T and the container would read
        an echoing terminal as a plain stream, so the refusal is in bash."""
        import pty

        primary, secondary = pty.openpty()
        try:
            result = subprocess.run(
                ["bash", str(SCRIPT), "push-key", "import"], capture_output=True, text=True,
                stdin=secondary, env=fx.env, timeout=60,
            )
        finally:
            os.close(secondary)
            os.close(primary)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "pipe the key on stdin" in result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls()), fx.docker_calls()

    def test_its_exit_status_comes_back(self, fx):
        result = self._run(fx, "create", STUB_PUSH_RC="1")
        assert result.returncode == 1, result.stdout + result.stderr

    @pytest.mark.parametrize("args", [(), ("rotate",), ("create", "--bogus"), ("import", "--force", "extra"),
                                      ("import", "/path/to/key.pem")])
    def test_anything_else_is_a_usage_error(self, fx, args):
        result = self._run(fx, *args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls()), fx.docker_calls()

    def test_without_an_image_nothing_runs(self, fx):
        (fx.stack / ".env").write_text("COMPOSE_PROFILES=\n")
        result = self._run(fx, "create")
        assert result.returncode == 1, result.stdout + result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls())

    def test_the_usage_names_it_on_one_line(self, fx):
        result = fx.run("help")
        lines = [line for line in result.stdout.splitlines() if "push-key" in line]
        assert len(lines) == 1, lines
        assert lines[0].strip().startswith("istota-stack push-key create|import [--force]")


class TestImportStandalone:
    """A standalone install the Mac staged, its istota.env on stdin, in a
    one-shot container with the stack down (`istota migrate import-standalone`);
    the .env and host.env it stages go in place as setup's do."""

    ENV = "ISTOTA_SECRET_KEY=" + "6a" * 32 + "\n"

    def _import(self, fx: Fixture, source: Path, *args: str, **extra_env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), "import-standalone", str(source), "--hostname", "localhost:8080", *args],
            capture_output=True, text=True, input=self.ENV, env={**fx.env, **extra_env}, timeout=60,
        )

    @pytest.fixture
    def source(self, tmp_path) -> Path:
        staged = tmp_path / "standalone"
        staged.mkdir()
        return staged

    def test_it_refuses_while_the_stack_is_up(self, fx, source):
        result = self._import(fx, source)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "running" in result.stderr
        assert not any(" run " in f"{call} " for call in fx.docker_calls()), fx.docker_calls()

    def test_the_env_file_reaches_the_one_shot_on_stdin_alone(self, fx, source):
        result = self._import(fx, source, STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        run = next(call for call in calls if "import-standalone" in call)
        assert re.search(
            rf"run --rm --no-deps -T --entrypoint istota-drop -v {source}:/import:ro "
            rf"-v \S+/\.setup\.\w+:/vm -v {fx.stack}/secrets:/vm/secrets "
            r"daemon istota migrate import-standalone --source /import --vm-dir /vm "
            r"--hostname localhost:8080$", run), run
        assert Path(f"{fx.calls}.stdin").read_text() == self.ENV
        assert not any("6a" * 32 in call for call in calls)

    def test_the_staged_stack_files_go_in_place_with_this_vms_tag(self, fx, source):
        result = self._import(
            fx, source, STUB_STACK_DOWN="1",
            STUB_IMPORTED_ENV="COMPOSE_PROFILES=\nNGINX_PUBLISH=127.0.0.1:8080:80\nISTOTA_TAG=v0\n",
            STUB_IMPORTED_HOST_ENV="STORAGE=host-folder\nINGRESS=local\n")
        assert result.returncode == 0, result.stdout + result.stderr
        env = fx.env_text()
        assert "NGINX_PUBLISH=127.0.0.1:8080:80\n" in env and "ISTOTA_TAG=v0\n" in env
        assert (fx.stack / "host.env").read_text() == "STORAGE=host-folder\nINGRESS=local\n"
        assert not list(fx.stack.glob(".setup.*")), "the staging directory was left behind"

    def test_a_refused_import_puts_nothing_in_place(self, fx, source):
        env_before = fx.env_text()
        result = self._import(
            fx, source, STUB_STACK_DOWN="1", STUB_IMPORT_RC="1",
            STUB_IMPORTED_ENV="COMPOSE_PROFILES=browser\n")
        assert result.returncode == 1
        assert fx.env_text() == env_before

    def test_a_dry_run_puts_nothing_in_place(self, fx, source):
        env_before = fx.env_text()
        result = self._import(
            fx, source, "--dry-run", STUB_STACK_DOWN="1", STUB_IMPORTED_ENV="COMPOSE_PROFILES=browser\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.env_text() == env_before

    def test_a_missing_staging_directory_is_refused(self, fx, tmp_path):
        result = self._import(fx, tmp_path / "nowhere", STUB_STACK_DOWN="1")
        assert result.returncode == 1
        assert fx.docker_calls() == []


def _utc_today() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date().isoformat()


@pytest.fixture
def mounted(fx) -> Fixture:
    """A host-folder VM whose folder is mounted and marked."""
    bindir = Path(fx.env["PATH"].split(":")[0])
    write_stub(bindir / "mountpoint", '#!/bin/bash\n[ -z "${STUB_NOT_MOUNTED:-}" ]\n')
    (fx.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\n")
    mount = Path(fx.env["ISTOTA_MOUNT_DIR"])
    mount.mkdir()
    (mount / ".istota-workspace").write_text("")
    return fx


SYSTEMCTL_STUB = r"""#!/bin/bash
printf 'systemctl %s\n' "$*" >> "$STUB_CALLS"
case "$*" in
  "is-active --quiet istota-stack.service") [ -n "${STUB_UNIT_ACTIVE:-}" ] ;;
  *) exit 0 ;;
esac
"""


@pytest.fixture
def held(fx) -> Fixture:
    """A VM with the hold's script installed, `nft` and `systemctl` stubbed."""
    bindir = Path(fx.env["PATH"].split(":")[0])
    install_nft_stub(bindir)
    write_stub(bindir / "systemctl", SYSTEMCTL_STUB)
    fx.env.update({
        "ISTOTA_EGRESS_HOLD_BIN": str(REPO / "host" / "istota-egress-hold.sh"),
        "NFT_STATE": str(fx.root / "nft-table"),
        "NFT_CALLS": str(fx.root / "nft-calls"),
    })
    return fx


class TestTheEgressHold:
    """#946: `istota-stack hold`, the state file it keeps beside `.env`, and the
    rules that keep a held stack from starting unheld."""

    @staticmethod
    def _state(fx: Fixture) -> Path:
        return fx.stack / ".egress-hold"

    @staticmethod
    def _table(fx: Fixture) -> Path:
        return Path(fx.env["NFT_STATE"])

    @staticmethod
    def _started(fx: Fixture) -> bool:
        return any(call.endswith("up -d --remove-orphans") for call in fx.docker_calls())

    def test_hold_on_writes_the_state_and_puts_the_table_in(self, held):
        result = held.run("hold", "on", STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._state(held).read_text() == "1\n"
        assert "hook forward" in self._table(held).read_text()
        assert held.run("hold").stdout.startswith("held:")
        assert not self._started(held), "a stopped stack stays stopped"

    def test_hold_off_clears_both(self, held):
        assert held.run("hold", "on", STUB_STACK_DOWN="1").returncode == 0
        result = held.run("hold", "off", STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not self._state(held).exists()
        assert not self._table(held).exists()
        assert held.run("hold").stdout.strip() == "not held"

    def test_a_running_stack_is_brought_up_again_on_the_change(self, held):
        """The daemon's ISTOTA_EGRESS_HOLD, which doctor reads, follows the hold."""
        result = held.run("hold", "on")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._started(held)

    @pytest.mark.parametrize("unit", ["inside the unit", "unit active"])
    def test_up_refuses_a_hold_whose_table_is_not_in(self, held, unit):
        self._state(held).write_text("1\n")
        env = {"ISTOTA_STACK_UNIT": "1"} if unit == "inside the unit" else {"STUB_UNIT_ACTIVE": "1"}
        result = held.run("up", **env)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "table is not in" in result.stderr
        assert not self._started(held)

    def test_up_refuses_a_hold_with_no_script_to_read_it(self, held):
        self._state(held).write_text("1\n")
        result = held.run("up", ISTOTA_STACK_UNIT="1", ISTOTA_EGRESS_HOLD_BIN=str(held.root / "nowhere"))
        assert result.returncode == 1, result.stdout + result.stderr
        assert not self._started(held)

    def test_a_held_up_starts_through_the_unit(self, held):
        """So the unit's ExecStop downs the stack at a clean shutdown, and the
        restart policy does not bring it back at the next boot."""
        assert held.run("hold", "on", STUB_STACK_DOWN="1").returncode == 0
        result = held.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "systemctl start istota-stack.service" in held.docker_calls()
        assert not self._started(held), "the unit's own `up` starts the stack"

    def test_an_up_on_its_callers_lock_starts_directly_while_held(self, held):
        """update and rollback run the release's `up` on the lock they hold;
        sent through the unit, its `up` would wait on that lock for 600 s."""
        assert held.run("hold", "on", STUB_STACK_DOWN="1").returncode == 0
        result = held.run("up", ISTOTA_STACK_LOCK_INHERITED="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "systemctl start istota-stack.service" not in held.docker_calls()
        assert self._started(held)

    def test_the_held_unit_starts_the_stack_and_tells_the_daemon(self, held):
        assert held.run("hold", "on", STUB_STACK_DOWN="1").returncode == 0
        result = held.run("up", ISTOTA_STACK_UNIT="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._started(held)
        told = _source(held, 'docker() { echo "hold=${ISTOTA_EGRESS_HOLD}"; }; compose ps')
        assert told.stdout.strip() == "hold=1"

    def test_an_unheld_stack_tells_the_daemon_nothing(self, held):
        told = _source(held, 'docker() { echo "hold=${ISTOTA_EGRESS_HOLD-unset}"; }; compose ps')
        assert told.stdout.strip() == "hold="

    def test_an_unheld_up_starts_directly(self, held):
        result = held.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._started(held)
        assert "systemctl start istota-stack.service" not in held.docker_calls()

    def test_restore_hold_survives_the_backups_host_env(self, held):
        """The hold is not in host.env, so no backup's copy lifts it."""
        result = subprocess.run(
            ["bash", str(SCRIPT), "restore", "--hold", "--date", "2026-10-10"],
            capture_output=True, text=True, input=TestRestore.KEY + "\n",
            env={**held.env, "STUB_STACK_DOWN": "1",
                 "STUB_RESTORED_HOST_ENV": "STORAGE=host-folder\nINGRESS=local\n"}, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "INGRESS=local\n" in (held.stack / "host.env").read_text()
        assert self._state(held).read_text() == "1\n"
        assert "hook forward" in self._table(held).read_text()
        run = next(call for call in held.docker_calls() if "restore-workspace" in call)
        assert run.endswith("restore-workspace --vm-dir /vm --date 2026-10-10"), run

    @pytest.mark.parametrize("failure", ["restore", "build"])
    def test_a_restore_that_fails_part_way_stays_held(self, held, failure):
        """The hold goes in before anything is restored: a build that fails
        after the config is in place must not leave it unheld."""
        env = {"STUB_STACK_DOWN": "1"}
        if failure == "restore":
            env["STUB_RESTORE_RC"] = "1"
        else:
            env.update(STUB_RESTORED_STACK_ENV="COMPOSE_PROFILES=browser\n",
                       STUB_SERVICES="daemon\\nweb\\nnginx\\nbrowser\\n",
                       STUB_MISSING_IMAGES="istota-browser:v0", STUB_BUILD_RC="1")
        result = subprocess.run(
            ["bash", str(SCRIPT), "restore", "--hold"], capture_output=True, text=True,
            input=TestRestore.KEY + "\n", env={**held.env, **env}, timeout=60)
        assert result.returncode != 0, result.stdout + result.stderr
        assert self._state(held).read_text() == "1\n"
        assert "hook forward" in self._table(held).read_text()

    def test_a_plain_restore_is_not_held(self, held):
        result = subprocess.run(
            ["bash", str(SCRIPT), "restore"], capture_output=True, text=True,
            input=TestRestore.KEY + "\n", env={**held.env, "STUB_STACK_DOWN": "1"}, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not self._state(held).exists()

    def test_the_backup_copy_does_not_carry_it(self, held, mounted):
        """A copy taken while held, restored later as an ordinary restore, must
        not leave a production stack with no egress."""
        assert held.run("hold", "on", STUB_STACK_DOWN="1").returncode == 0
        copied = _source(held, "copy_stack_env_out")
        assert copied.returncode == 0, copied.stderr
        day = Path(held.env["ISTOTA_MOUNT_DIR"]) / "Backups" / "config" / _utc_today()
        assert sorted(p.name for p in day.iterdir()) == ["host.env", "stack.env"]
        assert "HOLD" not in (day / "host.env").read_text()


class TestTheStackFilesAreCopiedOut:
    """`.env` and `host.env` are the VM's, outside anything db_backup reads, so
    istota-stack copies them into the workspace's `Backups/config/<date>/` on
    every verb that changes them, update, setup and apply, and on every `up`.
    Only where the workspace is a mount, as db_backup's own copy."""

    def _copied(self, fx: Fixture) -> Path:
        return Path(fx.env["ISTOTA_MOUNT_DIR"]) / "Backups" / "config" / _utc_today()

    def test_apply_copies_both_private(self, mounted, tmp_path):
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = mounted.run("apply", str(plan))
        assert result.returncode == 0, result.stdout + result.stderr
        day = self._copied(mounted)
        assert (day / "stack.env").read_text() == mounted.env_text()
        assert (day / "host.env").read_text() == (mounted.stack / "host.env").read_text()
        assert stat.S_IMODE(day.stat().st_mode) == 0o700
        for name in ("stack.env", "host.env"):
            assert stat.S_IMODE((day / name).stat().st_mode) == 0o600, name

    def test_update_copies_them_with_the_new_tag(self, mounted):
        mounted.commit("v1")
        mounted.tag("v1", key=mounted.release_key)
        result = mounted.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in (self._copied(mounted) / "stack.env").read_text()

    def test_a_vm_with_no_config_keeps_the_days_set(self, mounted):
        """The Mac's restore runs `create --no-setup`, whose update runs on a
        new VM with no config: its tag-only `.env` and bare `host.env` must
        not replace the set the old VM copied in that day, which the restore
        is about to read."""
        (mounted.stack / "config" / "config.toml").unlink()
        day = self._copied(mounted)
        day.mkdir(parents=True)
        old_stack_env = "COMPOSE_PROFILES=browser\nNGINX_PUBLISH=127.0.0.1:8080\nISTOTA_TAG=v0\n"
        old_host_env = "STORAGE=host-folder\nHOST_LOOPBACK_ALLOW=11434\nCLAUDE_CODE_VERSION=2.1.296\n"
        (day / "stack.env").write_text(old_stack_env)
        (day / "host.env").write_text(old_host_env)
        mounted.commit("v1")
        mounted.tag("v1", key=mounted.release_key)
        result = mounted.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_TAG=v1\n" in mounted.env_text()
        assert (day / "stack.env").read_text() == old_stack_env
        assert (day / "host.env").read_text() == old_host_env

    def test_a_dry_run_apply_copies_them_too(self, mounted, tmp_path):
        """Nothing in either file changes under apply; the copy is what keeps
        the newest set within the snapshots' retention."""
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        assert mounted.run("apply", str(plan), "--dry-run").returncode == 0
        assert (self._copied(mounted) / "stack.env").is_file()

    @pytest.mark.parametrize("change", ["not-mounted", "local", "no-marker"])
    def test_nothing_is_copied_off_a_mount(self, mounted, tmp_path, change):
        env = {}
        if change == "not-mounted":
            env["STUB_NOT_MOUNTED"] = "1"
        elif change == "local":
            (mounted.stack / "host.env").write_text("STORAGE=local\n")
        else:
            (Path(mounted.env["ISTOTA_MOUNT_DIR"]) / ".istota-workspace").unlink()
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = mounted.run("apply", str(plan), **env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (Path(mounted.env["ISTOTA_MOUNT_DIR"]) / "Backups").exists()

    def test_a_link_in_the_path_is_not_followed_and_fails_nothing(self, mounted, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (Path(mounted.env["ISTOTA_MOUNT_DIR"]) / "Backups").symlink_to(elsewhere)
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        result = mounted.run("apply", str(plan))
        assert result.returncode == 0, result.stdout + result.stderr
        assert list(elsewhere.iterdir()) == []
        assert "WARNING" in result.stdout + result.stderr

    def test_setup_web_copies_them(self, web, tmp_path):
        bindir = Path(web.env["PATH"].split(":")[0])
        write_stub(bindir / "mountpoint", "#!/bin/bash\nexit 0\n")
        mount = Path(web.env["ISTOTA_MOUNT_DIR"])
        mount.mkdir()
        (mount / ".istota-workspace").write_text("")
        result = web.run("setup", "--web", **_finished(
            STUB_STAGED_HOST_ENV="STORAGE=host-folder\nINGRESS=local\n"))
        assert result.returncode == 0, result.stdout + result.stderr
        day = mount / "Backups" / "config" / _utc_today()
        assert (day / "host.env").read_text() == "STORAGE=host-folder\nINGRESS=local\n"
        assert (day / "stack.env").read_text() == web.env_text()

    def _on_nextcloud(self, fx: Fixture) -> Path:
        """The rclone mount, which has no marker file."""
        host_env = "STORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\nINGRESS=direct\nDOMAIN=istota.example.com\n"
        (fx.stack / "host.env").write_text(host_env)
        (Path(fx.env["ISTOTA_MOUNT_DIR"]) / ".istota-workspace").unlink()
        return self._copied(fx)

    def test_the_start_after_a_first_nextcloud_setup_copies_them(self, mounted):
        """#1354: setup's own copy runs before provision.sh has mounted the
        workspace, so the `up` that follows has to be the one that copies."""
        day = self._on_nextcloud(mounted)
        early = _source(mounted, "copy_stack_env_out", STUB_NOT_MOUNTED="1")
        assert early.returncode == 0, early.stderr
        assert "is not mounted" in early.stdout + early.stderr
        assert not day.exists()

        result = mounted.run("up", ISTOTA_STACK_UNIT="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert (day / "host.env").read_text() == (mounted.stack / "host.env").read_text()
        assert (day / "stack.env").read_text() == mounted.env_text()

    def test_a_start_whose_copy_fails_still_starts(self, mounted, tmp_path):
        self._on_nextcloud(mounted)
        (Path(mounted.env["ISTOTA_MOUNT_DIR"]) / "Backups").write_text("not a directory")
        result = mounted.run("up", ISTOTA_STACK_UNIT="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: could not copy" in result.stdout + result.stderr
        assert any("up -d" in call for call in mounted.docker_calls())

    def test_a_copy_that_blocks_ends_at_its_timeout(self, mounted, tmp_path):
        """Blocked on its source here; a FUSE mount may not let go this readily."""
        self._on_nextcloud(mounted)
        fifo = tmp_path / "never-written"
        os.mkfifo(fifo)
        result = _source(
            mounted,
            f'COPY_STACK_ENV_TIMEOUT=1; ENV_FILE="{fifo}"; copy_stack_env_out')
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING: could not copy" in result.stdout + result.stderr


class TestReclaim:
    """`reclaim` lists by default and removes only what it is told to, by name."""

    @pytest.fixture
    def leftovers(self, fx, tmp_path):
        (fx.stack / "data").mkdir(exist_ok=True)
        (fx.stack / "data" / ".secret_key").write_text("the-key")
        old_state = tmp_path / "old-state-volume"
        old_state.mkdir()
        (old_state / ".secret_key").write_text("the-key")
        browser = tmp_path / "browser-volume"
        (browser / "legacy-profile" / "Default").mkdir(parents=True)
        (browser / "users" / "alice").mkdir(parents=True)
        home = tmp_path / "root-home"
        (home / ".cache" / "uv").mkdir(parents=True)
        (home / ".npm").mkdir()
        (home / ".local" / "bin").mkdir(parents=True)
        return {
            "browser": browser,
            "home": home,
            "old_state": old_state,
            "env": {
                "STUB_VOLUMES": f"istota_istota_data={old_state} istota-test-cache=/nonexistent "
                                f"istota_browser_profile={browser}",
                "ISTOTA_RECLAIM_HOME": str(home),
            },
        }

    def _removed(self, fx):
        return [c for c in fx.docker_calls() if c.startswith("volume rm ")]

    def test_listing_names_each_item_and_removes_nothing(self, fx, leftovers):
        result = fx.run("reclaim", **leftovers["env"])
        assert result.returncode == 0, result.stderr
        for item in ["old-state-volume", "test-cache-volume", "legacy-browser-profile", "root-caches"]:
            assert item in result.stdout
        assert not self._removed(fx)
        assert (leftovers["browser"] / "legacy-profile").is_dir()
        assert (leftovers["home"] / ".npm").is_dir()

    def test_listing_takes_no_lock_and_applying_does(self, fx, leftovers):
        lock = fx.stack / ".stack.lock"
        lock.unlink(missing_ok=True)
        assert fx.run("reclaim", **leftovers["env"]).returncode == 0
        assert not lock.exists()
        assert fx.run("reclaim", "--apply", "root-caches", **leftovers["env"]).returncode == 0
        assert lock.exists()

    def test_apply_removes_only_what_it_names(self, fx, leftovers):
        result = fx.run("reclaim", "--apply", "legacy-browser-profile", "root-caches", **leftovers["env"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (leftovers["browser"] / "legacy-profile").exists()
        assert (leftovers["browser"] / "users" / "alice").is_dir()
        assert not (leftovers["home"] / ".cache" / "uv").exists()
        assert not (leftovers["home"] / ".npm").exists()
        assert (leftovers["home"] / ".local" / "bin").is_dir()
        assert not self._removed(fx)
        log = (fx.stack / "reclaimed.log").read_text()
        assert "legacy-browser-profile reclaimed" in log and "root-caches reclaimed" in log

    def test_a_volume_nothing_uses_goes(self, fx, leftovers):
        result = fx.run("reclaim", "--apply", "old-state-volume", "test-cache-volume", **leftovers["env"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._removed(fx) == ["volume rm istota_istota_data", "volume rm istota-test-cache"]

    @pytest.mark.parametrize("why, env, says", [
        ("a container", {"STUB_VOLUME_USERS": "istota_istota_data"}, "a container uses it"),
        ("compose", {"STUB_COMPOSE_CONFIG": '{"volumes": {"old": {"name": "istota_istota_data"}}}'},
         "a compose file names it"),
        ("unreadable compose", {"STUB_COMPOSE_CONFIG_FAILS": "1"}, "could not read the compose files"),
    ])
    def test_a_volume_something_names_stays(self, fx, leftovers, why, env, says):
        result = fx.run("reclaim", "--apply", "old-state-volume", **{**leftovers["env"], **env})
        assert result.returncode == 1, result.stdout + result.stderr
        assert says in result.stdout
        assert not self._removed(fx)

    def test_the_old_state_stays_when_the_stack_started_fresh_beside_it(self, fx, leftovers):
        """An update onto an empty state directory mints a new key and leaves the
        volume the only copy of the state, with the stack up and nothing using it."""
        (fx.stack / "data" / ".ownership-10001").write_text("")
        (fx.stack / "data" / ".secret_key").write_text("a-new-key")
        result = fx.run("reclaim", "--apply", "old-state-volume", **leftovers["env"])
        assert result.returncode == 1
        assert "may be the only copy" in result.stdout
        assert not self._removed(fx)

    @pytest.mark.parametrize("missing", ["old_state", "data"])
    def test_the_old_state_stays_when_a_key_cannot_be_compared(self, fx, leftovers, missing):
        holder = leftovers["old_state"] if missing == "old_state" else fx.stack / "data"
        (holder / ".secret_key").unlink()
        assert fx.run("reclaim", "--apply", "old-state-volume", **leftovers["env"]).returncode == 1
        assert not self._removed(fx)

    def test_a_link_at_a_key_does_not_count_as_the_same_key(self, fx, leftovers):
        key = fx.stack / "data" / ".secret_key"
        key.unlink()
        key.symlink_to(leftovers["old_state"] / ".secret_key")
        assert fx.run("reclaim", "--apply", "old-state-volume", **leftovers["env"]).returncode == 1
        assert not self._removed(fx)

    def test_a_stopped_docker_does_not_read_as_a_clean_disk(self, fx, leftovers):
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, "#!/bin/bash\nexit 1\n")
        assert fx.run("reclaim", **leftovers["env"]).returncode == 1
        assert fx.run("reclaim", "--apply", "old-state-volume", **leftovers["env"]).returncode == 1

    def test_a_failed_containerd_removal_is_not_reported_as_removed(self, fx, leftovers, tmp_path):
        stub = Path(fx.env["PATH"].split(":")[0]) / "ctr"
        write_stub(stub,
            '#!/bin/bash\ncase " $* " in\n'
            '  *" images ls "*) printf "first:1\\nlast:1\\n" ;;\n'
            '  *" first:1 "*) exit 1 ;;\nesac\n'
        )
        result = fx.run("reclaim", "--apply", "containerd-images", **leftovers["env"])
        assert result.returncode == 1
        assert "could not remove" in result.stdout

    def test_a_link_at_the_legacy_profile_removes_nothing_behind_it(self, fx, leftovers, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep").write_text("kept")
        parked = leftovers["browser"] / "legacy-profile"
        shutil.rmtree(parked)
        parked.symlink_to(outside, target_is_directory=True)
        result = fx.run("reclaim", "--apply", "legacy-browser-profile", **leftovers["env"])
        assert result.returncode == 1
        assert parked.is_symlink()
        assert (outside / "keep").read_text() == "kept"

    def test_a_second_run_finds_nothing_and_succeeds(self, fx, leftovers):
        assert fx.run("reclaim", "--apply", "root-caches", **leftovers["env"]).returncode == 0
        result = fx.run("reclaim", "--apply", "root-caches", **leftovers["env"])
        assert result.returncode == 0
        assert "nothing to remove" in result.stdout

    def test_an_unknown_name_removes_nothing_at_all(self, fx, leftovers):
        result = fx.run("reclaim", "--apply", "root-caches", "everything", **leftovers["env"])
        assert result.returncode == 64
        assert (leftovers["home"] / ".npm").is_dir()

    def test_apply_needs_a_name(self, fx, leftovers):
        assert fx.run("reclaim", "--apply", **leftovers["env"]).returncode == 64

    def _ctr(self, fx, tmp_path, images="docker.io/library/old-browser:latest"):
        log = tmp_path / "ctr-calls"
        stub = Path(fx.env["PATH"].split(":")[0]) / "ctr"
        write_stub(stub,
            f'#!/bin/bash\nprintf "%s\\n" "$*" >> {log}\n'
            f'case " $* " in *" images ls "*) printf "%s\\n" {images} ;; esac\n'
        )
        return log

    def test_containerd_images_go_where_docker_does_not_use_containerd(self, fx, leftovers, tmp_path):
        log = self._ctr(fx, tmp_path)
        result = fx.run("reclaim", "--apply", "containerd-images", **leftovers["env"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert "-n moby images rm --sync docker.io/library/old-browser:latest" in log.read_text()

    def test_containerd_images_are_docker_s_own_on_its_image_store(self, fx, leftovers, tmp_path):
        log = self._ctr(fx, tmp_path)
        result = fx.run("reclaim", "--apply", "containerd-images", STUB_DRIVER="overlayfs", **leftovers["env"])
        assert result.returncode == 0
        assert "nothing to remove" in result.stdout
        assert not log.exists() or "images rm" not in log.read_text()

    def test_layers_nothing_holds_are_reported_and_left(self, fx, leftovers, tmp_path):
        root = tmp_path / "docker-root"
        db = root / "image" / "overlay2" / "layerdb" / "sha256"
        for chain, directory, size in [("heldchain", "recordsdir", 500), ("lostchain", "lostdir", 3_000_000)]:
            (db / chain).mkdir(parents=True)
            (db / chain / "cache-id").write_text(directory)
            (db / chain / "size").write_text(str(size))
        (root / "buildkit").mkdir()
        (root / "buildkit" / "snapshots.db").write_bytes(b"\x00\x01heldchain\x00")
        (root / "overlay2" / "lostdir").mkdir(parents=True)
        result = fx.run("reclaim", STUB_DOCKER_ROOT=str(root), **leftovers["env"])
        assert result.returncode == 0, result.stderr
        assert "holds 1 layers (3 MB)" in result.stdout
        assert (root / "overlay2" / "lostdir").is_dir()

    # As the real command prints them, from a healthy install on this store.
    SYSTEM_DF = (
        "Images|1MB|0B (0%)\\nContainers|500kB|0B (0%)\\n"
        "Local Volumes|3.075GB|0B (0%)\\nBuild Cache|9GB|1MB\\n"
    )

    def _store(self, tmp_path, mb):
        store = tmp_path / "containerd"
        store.mkdir()
        (store / "blob").write_bytes(b"x" * (mb * 1024 * 1024))
        return str(store)

    def test_a_store_holding_more_than_docker_accounts_for_is_reported_and_left(self, fx, tmp_path):
        store = self._store(tmp_path, 9)
        result = _source(
            fx, 'RECLAIM_UNCLAIMED_WARN_MB=2; reclaim_unclaimed_store',
            STUB_DRIVER="overlayfs", STUB_SYSTEM_DF=self.SYSTEM_DF, ISTOTA_CONTAINERD_ROOT=store,
        )
        assert result.returncode == 0, result.stderr
        assert "containerd holds 9 MB, and Docker's images, containers and build cache account for 2 MB" in result.stdout
        assert (tmp_path / "containerd" / "blob").is_file()

    def test_a_store_docker_accounts_for_says_nothing(self, fx, tmp_path):
        store = self._store(tmp_path, 3)
        result = _source(
            fx, 'RECLAIM_UNCLAIMED_WARN_MB=2; reclaim_unclaimed_store',
            STUB_DRIVER="overlayfs", STUB_SYSTEM_DF=self.SYSTEM_DF, ISTOTA_CONTAINERD_ROOT=store,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize("env", [
        {"STUB_DRIVER": "overlay2"},
        {"STUB_DRIVER": "overlayfs", "STUB_SYSTEM_DF": ""},
    ], ids=["other driver", "no figures"])
    def test_with_nothing_to_compare_it_says_nothing(self, fx, tmp_path, env):
        env = {"STUB_SYSTEM_DF": self.SYSTEM_DF, **env}
        result = _source(
            fx, 'RECLAIM_UNCLAIMED_WARN_MB=2; reclaim_unclaimed_store',
            ISTOTA_CONTAINERD_ROOT=self._store(tmp_path, 9), **env,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""

    def test_both_the_listing_and_an_update_run_the_check(self, fx, leftovers, tmp_path):
        store = self._store(tmp_path, 9)
        env = {**leftovers["env"], "STUB_DRIVER": "overlayfs", "STUB_SYSTEM_DF": self.SYSTEM_DF,
               "ISTOTA_CONTAINERD_ROOT": store, "ISTOTA_RECLAIM_UNCLAIMED_MB": "2"}
        listing = fx.run("reclaim", **env)
        assert listing.returncode == 0, listing.stderr
        assert "containerd holds 9 MB" in listing.stdout
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        update = fx.run("update", "v1", **env)
        assert update.returncode == 0, update.stdout + update.stderr
        assert "containerd holds 9 MB" in update.stdout

    def test_an_update_says_what_is_left_and_removes_none_of_it(self, fx, leftovers):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", **leftovers["env"])
        assert result.returncode == 0, result.stdout + result.stderr
        assert "left behind on this disk: old-state-volume" in result.stdout
        assert not self._removed(fx)
        assert (leftovers["browser"] / "legacy-profile").is_dir()


class TestAnUpdateSaysAReboot:
    """Automatic updates never reboot (ISSUE-1439), so a new kernel waits for
    somebody to do it, and an update is where somebody is looking."""

    SAYS = "only after this machine restarts"

    def _release(self, fx):
        fx.commit("v0.1.0")
        fx.tag("v0.1.0", key=fx.release_key)

    def test_after_an_update_and_when_there_is_none(self, fx, tmp_path):
        due = tmp_path / "reboot-required"
        due.touch()
        self._release(fx)
        for _ in ("installs it", "already on it"):
            result = fx.run("update", ISTOTA_REBOOT_REQUIRED=str(due))
            assert result.returncode == 0, result.stdout + result.stderr
            assert result.stdout.count(self.SAYS) == 1
        assert "already on v0.1.0" in result.stdout and "on the Mac" not in result.stdout

    def test_the_local_vm_is_restarted_from_the_mac(self, fx, tmp_path):
        due = tmp_path / "reboot-required"
        due.touch()
        (fx.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\n")
        assert "on the Mac, run `istota-stack stop`" in _source(fx, "reboot_hint", ISTOTA_REBOOT_REQUIRED=str(due)).stdout

    def test_it_says_nothing_when_none_is_due(self, fx, tmp_path):
        self._release(fx)
        result = fx.run("update", ISTOTA_REBOOT_REQUIRED=str(tmp_path / "absent"))
        assert result.returncode == 0 and self.SAYS not in result.stdout


class TestExec:
    def test_every_exec_goes_through_the_drop(self, fx):
        result = fx.run("exec", "istota", "doctor")
        assert result.returncode == 0, result.stderr
        assert fx.docker_calls()[-1].endswith("exec -T daemon istota-drop istota doctor")

    def test_the_vm_wrapper_is_the_exec_path(self, fx):
        wrapper = REPO / "host" / "istota"
        result = subprocess.run(
            ["sh", str(wrapper), "user", "list"], capture_output=True, text=True,
            env={**fx.env, "ISTOTA_STACK_BIN": str(SCRIPT)}, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert fx.docker_calls()[-1].endswith("exec -T daemon istota-drop istota user list")


JOURNALCTL_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$STUB_CALLS.journalctl"
[ -z "${STUB_JOURNAL:-}" ] || cat "$STUB_JOURNAL"
[ -z "${STUB_JOURNAL_STDERR:-}" ] || echo "$STUB_JOURNAL_STDERR" >&2
exit "${STUB_JOURNAL_RC:-0}"
"""

NC_PASSWORD = "nc-app-password-for-the-test"
MASTER_KEY = "master-key-for-the-test-0123456789"
WEB_TOKEN_KEY = "web-token-key-for-the-test-0123456789"
SIGNALING_SECRET = "signaling-secret-for-the-test"
RC_PASS = "rclone-rc-pass-for-the-test"
SETUP_CODE = "ABCDE-FGHJK-MNPQR-STVWX"


@pytest.fixture
def logs(fx) -> Fixture:
    """A stack with secrets, and two sources whose lines carry them."""
    journalctl = fx.root / "bin" / "journalctl"
    write_stub(journalctl, JOURNALCTL_STUB)
    # The filter is the checkout's own module, imported from its src/.
    (fx.src / "src").symlink_to(REPO / "src")
    secrets = fx.stack / "secrets"
    secrets.mkdir()
    (secrets / "istota_nextcloud_app_password").write_text(NC_PASSWORD)
    (secrets / "istota_email_smtp_password").write_text("")
    (fx.stack / "data").mkdir()
    (fx.stack / "data" / ".secret_key").write_text(MASTER_KEY)
    (fx.stack / "data" / ".web_token_key").write_text(WEB_TOKEN_KEY)
    (fx.stack / ".setup").mkdir()
    (fx.stack / ".setup" / "code").write_text(SETUP_CODE + "\n")
    with (fx.stack / ".env").open("a") as env:
        env.write(f'ISTOTA_TALK_SIGNALING_SECRET="{SIGNALING_SECRET}"\nISTOTA_SECRETS_DIR=/srv/app/istota/secrets\n')
    (fx.stack / "rclone-rc.env").write_text(f"RCLONE_RC_USER=istota\nRCLONE_RC_PASS={RC_PASS}\n")
    compose_logs = fx.root / "compose.log"
    compose_logs.write_text(
        f"daemon-1  | 2026-11-14T08:00:00Z nextcloud: login as bot with {NC_PASSWORD} refused\n"
        f"web-1  | 2026-11-14T08:00:01Z GET https://bot:{NC_PASSWORD}@cloud.example.com/remote.php?user=bot\n"
        "web-1  | 2026-11-14T08:00:02Z \"GET /istota/set-password?token=set-password-token HTTP/1.1\" 200\n"
        f"signaling-1  | backend secret {SIGNALING_SECRET}, web key {WEB_TOKEN_KEY}\n"
        "daemon-1  | wrote /srv/app/istota/secrets/istota_caldav_password\n"
    )
    journal = fx.root / "journal.log"
    journal.write_text(
        "2026-11-14T07:00:00+0000 vm istota-stack[1]: open https://192.0.2.10/istota/setup#SETUP-CODE-ABCDE\n"
        f"2026-11-14T07:00:01+0000 vm istota-stack[1]: ISTOTA_SECRET_KEY={MASTER_KEY}\n"
        f"2026-11-14T07:00:02+0000 vm istota-stack[1]: Setup code (if you open the page some other way): {SETUP_CODE}\n"
        f"2026-11-14T07:00:03+0000 vm rclone[2]: rc auth istota:{RC_PASS}\n"
    )
    fx.env.update(STUB_COMPOSE_LOGS=str(compose_logs), STUB_JOURNAL=str(journal))
    return fx


class TestLogs:
    """`logs [--since DURATION]` prints the containers' logs and the journal of
    istota's units, every line redacted (#968). The Mac app hands the output to
    whoever it is reporting to, so nothing a secret file holds, no userinfo and
    no query or fragment may reach stdout, on any path."""

    def _journal_args(self, fx) -> list[str]:
        path = Path(f"{fx.calls}.journalctl")
        return path.read_text().split() if path.exists() else []

    def test_every_line_is_redacted(self, logs):
        result = logs.run("logs")
        assert result.returncode == 0, result.stdout + result.stderr
        for leaked in (NC_PASSWORD, MASTER_KEY, WEB_TOKEN_KEY, SIGNALING_SECRET, RC_PASS, SETUP_CODE,
                       "user=bot", "set-password-token", "SETUP-CODE-ABCDE"):
            assert leaked not in result.stdout, leaked
            assert leaked not in result.stderr, leaked
        lines = result.stdout.splitlines()
        assert "daemon-1  | 2026-11-14T08:00:00Z nextcloud: login as bot with [redacted] refused" in lines
        assert "web-1  | 2026-11-14T08:00:01Z GET https://[redacted]@cloud.example.com/remote.php?[redacted]" in lines
        assert 'web-1  | 2026-11-14T08:00:02Z "GET /istota/set-password?[redacted] HTTP/1.1" 200' in lines
        assert "2026-11-14T07:00:00+0000 vm istota-stack[1]: open https://192.0.2.10/istota/setup#[redacted]" in lines
        assert "2026-11-14T07:00:01+0000 vm istota-stack[1]: ISTOTA_SECRET_KEY=[redacted]" in lines
        assert "2026-11-14T07:00:02+0000 vm istota-stack[1]: Setup code (if you open the page some other way): [redacted]" in lines
        # A .env line naming a path is not a credential.
        assert "daemon-1  | wrote /srv/app/istota/secrets/istota_caldav_password" in lines

    def test_what_a_source_writes_to_stderr_is_redacted_on_stdout(self, logs):
        result = logs.run(
            "logs",
            STUB_COMPOSE_STDERR=f"compose: auth {NC_PASSWORD} refused",
            STUB_JOURNAL_STDERR=f"journalctl: key {MASTER_KEY}",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "compose: auth [redacted] refused" in result.stdout.splitlines()
        assert "journalctl: key [redacted]" in result.stdout.splitlines()
        assert NC_PASSWORD not in result.stdout + result.stderr
        assert MASTER_KEY not in result.stdout + result.stderr

    def test_the_containers_come_first_then_the_journal(self, logs):
        lines = logs.run("logs").stdout.splitlines()
        heads = [i for i, line in enumerate(lines) if line.startswith("--- ")]
        assert len(heads) == 2
        assert "docker compose logs" in lines[heads[0]] and "journal" in lines[heads[1]]
        assert any("nextcloud: login" in line for line in lines[heads[0]:heads[1]])
        assert any("istota/setup" in line for line in lines[heads[1]:])

    def test_the_default_window_is_a_day_in_both_sources(self, logs):
        before = int(time.time())
        result = logs.run("logs")
        after = int(time.time())
        assert result.returncode == 0, result.stderr
        call = next(c for c in logs.docker_calls() if " logs " in f" {c} ")
        assert call.endswith("logs --no-color --timestamps --since 86400s")
        args = self._journal_args(logs)
        since = int(args[args.index("--since") + 1].lstrip("@"))
        assert before - 86400 <= since <= after - 86400

    def test_since_sets_both_windows(self, logs):
        before = int(time.time())
        result = logs.run("logs", "--since", "2h")
        after = int(time.time())
        assert result.returncode == 0, result.stderr
        assert any(c.endswith("--since 7200s") for c in logs.docker_calls())
        args = self._journal_args(logs)
        since = int(args[args.index("--since") + 1].lstrip("@"))
        assert before - 7200 <= since <= after - 7200
        assert ["-u", "istota-*"] == args[args.index("-u"):args.index("-u") + 2]
        assert "mount-nextcloud.service" in args

    @pytest.mark.parametrize("window", ["", "24", "1w", "-1h", "0h", "1.5h", "1234567h", "24H", "1h "])
    def test_a_malformed_window_is_a_usage_error(self, logs, window):
        result = logs.run("logs", "--since", window)
        assert result.returncode == 64, result.stdout + result.stderr
        assert result.stdout == ""
        assert not [c for c in logs.docker_calls() if " logs " in f" {c} "]

    @pytest.mark.parametrize("args", [("--since",), ("--follow",), ("extra",)])
    def test_other_arguments_are_a_usage_error(self, logs, args):
        assert logs.run("logs", *args).returncode == 64

    def test_a_secret_file_it_cannot_read_prints_nothing(self, logs):
        (logs.stack / "secrets" / "istota_caldav_password").symlink_to(logs.stack / "data" / ".secret_key")
        result = logs.run("logs")
        assert result.returncode == 78, result.stdout + result.stderr
        assert result.stdout == ""
        assert NC_PASSWORD not in result.stderr and MASTER_KEY not in result.stderr
        assert "istota_caldav_password" in result.stderr
        # The sources died on the pipe; that is not their failure to report.
        assert "failed" not in result.stderr

    def test_a_filter_that_cannot_start_prints_nothing(self, logs):
        # A checkout whose filter fails to import; it is first on the path, so
        # the istota this test runs under cannot stand in for it.
        broken = logs.root / "broken-src"
        (broken / "istota" / "maintenance").mkdir(parents=True)
        (broken / "istota" / "__init__.py").write_text("")
        (broken / "istota" / "maintenance" / "__init__.py").write_text("")
        (broken / "istota" / "maintenance" / "log_redact.py").write_text("raise ImportError('broken')\n")
        (logs.src / "src").unlink()
        (logs.src / "src").symlink_to(broken)
        result = logs.run("logs")
        assert result.returncode != 0
        assert result.stdout == ""
        assert NC_PASSWORD not in result.stderr

    def test_a_source_that_fails_still_leaves_the_other_and_fails_the_verb(self, logs):
        result = logs.run("logs", STUB_JOURNAL_RC="1")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "nextcloud: login as bot with [redacted] refused" in result.stdout
        assert "journalctl" in result.stderr
        assert NC_PASSWORD not in result.stdout + result.stderr

    def test_it_takes_no_lock(self, logs):
        held = HeldLock(logs.stack / ".stack.lock", "update")
        try:
            result = logs.run("logs", ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr

    def test_every_unit_provision_installs_is_in_the_journal_it_reads(self):
        units = sorted(
            p.name for p in (REPO / "host").iterdir()
            if p.suffix in (".service", ".timer", ".path")
        )
        assert units
        assert [u for u in units if not u.startswith("istota-") and u != "mount-nextcloud.service"] == []

    def test_the_usage_block_documents_the_verb_and_its_exit_codes(self):
        usage = SCRIPT.read_text().split("# --- end usage ---")[0]
        assert "istota-stack logs [--since DURATION]" in usage
        entry = usage[usage.index("istota-stack logs"):]
        entry = entry[:entry.index("#   istota-stack", 1)]
        assert "64" in entry and "78" in entry


def _source(fx: Fixture, script: str, **extra_env: str) -> subprocess.CompletedProcess:
    """Run `script` with istota-stack's functions defined (the main guard keeps
    sourcing inert)."""
    return subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; {script}'], capture_output=True, text=True,
        env={**fx.env, **extra_env}, timeout=60,
    )


def _unit_changes(fx: Fixture) -> list[str]:
    """The `systemctl` calls that do something; `compose` asks `is-active` each time."""
    return [
        call for call in fx.docker_calls()
        if call.startswith("systemctl ") and not call.startswith("systemctl is-active ")
    ]


#: The egress unit as systemd has it: active while the state file exists, and a
#: start makes it so unless STUB_EGRESS_BROKEN.
EGRESS_SYSTEMCTL_STUB = r"""#!/bin/bash
printf 'systemctl %s\n' "$*" >> "$STUB_CALLS"
case "$*" in
  "is-active --quiet istota-devbox-egress.service") [ -e "$STUB_EGRESS_STATE" ] ;;
  "start istota-devbox-egress.service")
    [ -z "${STUB_EGRESS_BROKEN:-}" ] || exit 1
    touch "$STUB_EGRESS_STATE" ;;
esac
"""

SERVICES = "daemon\\nweb\\nnginx\\nbrowser\\n"


@pytest.fixture
def ruled(fx) -> Fixture:
    """A VM whose egress unit did not come up at boot, with the browser on."""
    systemctl = fx.root / "bin" / "systemctl"
    write_stub(systemctl, EGRESS_SYSTEMCTL_STUB)
    fx.env.update({"STUB_EGRESS_STATE": str(fx.root / "egress-active"), "STUB_SERVICES": SERVICES})
    return fx


class TestTheEgressRules:
    """What the egress unit's rules hold is started only while that unit is active."""

    @staticmethod
    def _up(fx: Fixture) -> str:
        return next(call for call in fx.docker_calls() if " up -d " in f"{call} ")

    @staticmethod
    def _told(fx: Fixture) -> str:
        script = 'docker() { echo "rules=${ISTOTA_EGRESS_RULES-unset}"; }; compose ps'
        return _source(fx, script).stdout.strip()

    def test_an_active_unit_starts_everything(self, ruled):
        Path(ruled.env["STUB_EGRESS_STATE"]).touch()
        result = ruled.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._up(ruled).endswith("up -d --remove-orphans")
        assert "systemctl start istota-devbox-egress.service" not in ruled.docker_calls()
        assert self._told(ruled) == "rules=1"

    def test_up_starts_the_unit_first(self, ruled):
        result = ruled.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = ruled.docker_calls()
        rules = calls.index("systemctl start istota-devbox-egress.service")
        # The grants unit writes the same chain, so it is asked for after.
        assert rules < calls.index("systemctl start --no-block istota-browser-grants.service")
        assert rules < calls.index(self._up(ruled))
        assert self._up(ruled).endswith("up -d --remove-orphans")

    @pytest.mark.parametrize("ingress,started,withheld", [
        ("local", ["daemon", "web", "nginx"], "browser"),
        ("direct", ["daemon", "web", "nginx"], "browser"),
        ("proxied", ["daemon", "web"], "nginx browser"),
        ('"proxied"', ["daemon", "web"], "nginx browser"),
    ])
    def test_a_unit_that_does_not_start_withholds_what_it_holds(self, ruled, ingress, started, withheld):
        (ruled.stack / "host.env").write_text(f"INGRESS={ingress}\n")
        result = ruled.run("up", STUB_EGRESS_BROKEN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._up(ruled).split("--remove-orphans", 1)[1].split() == started
        assert f"not started: {withheld}" in result.stdout
        assert "systemctl status istota-devbox-egress" in result.stdout
        assert self._told(ruled) == "rules=0"

    def test_a_unit_that_failed_on_the_local_network_settings_withholds_nothing(self, ruled):
        """The rules the two rely on are in, and nginx is an admin's way in."""
        (ruled.stack / "host.env").write_text("INGRESS=proxied\n")
        mark = ruled.root / "gated-rules-in"
        mark.touch()
        ruled.env["ISTOTA_EGRESS_GATED_MARK"] = str(mark)
        result = ruled.run("up", STUB_EGRESS_BROKEN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._up(ruled).endswith("up -d --remove-orphans")
        assert "HOST_PRIVATE_ALLOW" in result.stdout and "not started" not in result.stdout
        assert "systemctl start istota-devbox-egress.service" in ruled.docker_calls()
        assert self._told(ruled) == "rules=private"

    def test_the_mark_has_one_name_in_both_scripts(self):
        line = 'EGRESS_GATED_MARK="${ISTOTA_EGRESS_GATED_MARK:-/run/istota-egress-gated-rules-in}"\n'
        assert line in SCRIPT.read_text()
        assert line in (REPO / "host" / "istota-devbox-egress.sh").read_text()

    def test_a_withheld_container_that_runs_is_removed_before_the_up(self, ruled):
        """Docker's restart policy brings it back at boot, ahead of any unit."""
        result = ruled.run("up", STUB_EGRESS_BROKEN="1",
                           STUB_PROJECT_CONTAINERS="b1 browser\\nd1 daemon\\n")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = ruled.docker_calls()
        assert calls.index("rm -f b1") < calls.index(self._up(ruled))
        assert "rm -f d1" not in calls

    def test_a_withheld_container_that_cannot_be_removed_stops_the_up(self, ruled):
        script = ('docker() { [ "$1" != rm ] || return 1; command docker "$@"; }; '
                  'set -e; stack_up')
        result = _source(ruled, script, STUB_EGRESS_BROKEN="1",
                         STUB_PROJECT_CONTAINERS="b1 browser\\n")
        assert result.returncode != 0
        assert not any(" up -d " in f"{call} " for call in ruled.docker_calls())

    def test_a_service_list_that_fails_starts_nothing(self, ruled):
        """`stack_up || ...` runs with set -e off, so the failure has to be seen."""
        script = ('compose() { echo "compose $*" >> "$STUB_CALLS"; [ "$1" != config ]; }; '
                  'stack_up || echo "rc=$?"')
        result = _source(ruled, script, STUB_EGRESS_BROKEN="1")
        assert "rc=1" in result.stdout, result.stdout + result.stderr
        assert not any(c.startswith("compose up") for c in ruled.docker_calls())

    def test_the_release_of_a_vpn_that_fails_withholds_too(self, ruled):
        """The second `up`, without the VPN, starts the same services as the first."""
        script = ('vpn_can_start() { return 0; }; compose() { echo "compose $*" >> "$STUB_CALLS"; '
                  'case "$*" in "config --services") printf "daemon\\nweb\\nbrowser\\n"; '
                  '[ "$WITH_VPN" != 1 ] || echo vpn ;; up*) [ "$WITH_VPN" != 1 ] ;; esac; }; stack_up')
        result = _source(ruled, script, STUB_EGRESS_BROKEN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        ups = [c for c in ruled.docker_calls() if c.startswith("compose up")]
        assert ups == ["compose up -d --remove-orphans daemon web vpn", "compose up -d --remove-orphans daemon web"]

    @pytest.mark.skipif(shutil.which("systemctl") is not None, reason="needs a machine without systemd")
    def test_without_systemd_there_is_no_unit_to_ask(self, fx):
        result = fx.run("up", STUB_SERVICES=SERVICES)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._up(fx).endswith("up -d --remove-orphans")
        assert self._told(fx) == "rules="


class TestTheBrowsersFixedAddress:
    """The VM's firewall names the browser by address (#884), so the VM alone gives
    it one, through an overlay: the base file's network stays unpinned, or the
    testbed's stacks on one machine would all ask for the same subnet."""

    OVERLAY = "docker-compose.browser-network.yml"
    SEEN = ('docker() { [ "$1" != network ] || return 0; '
            'echo "addr=${ISTOTA_BROWSER_ADDR-unset} subnet=${ISTOTA_BROWSER_SUBNET-unset} '
            'gw=${ISTOTA_BROWSER_GATEWAY-unset} range=${ISTOTA_BROWSER_IP_RANGE-unset} args=$*"; }; compose ps')

    @staticmethod
    def _with_network(subnet: str, verb: str) -> str:
        """compose, with Docker reporting the network on this subnet."""
        return (f'docker() {{ if [ "$1" = network ]; then echo "{subnet}"; return 0; fi; '
                f'echo "args=$*"; }}; compose {verb}')

    def _overlay(self, fx):
        shutil.copy(REPO / "docker" / self.OVERLAY, fx.src / "docker")

    def test_a_checkout_with_the_file_uses_it(self, fx):
        self._overlay(fx)
        result = _source(fx, self.SEEN)
        assert result.returncode == 0, result.stderr
        assert f"-f {fx.src}/docker/{self.OVERLAY}" in result.stdout
        assert ("addr=172.29.0.2 subnet=172.29.0.0/24 gw=172.29.0.1 range=172.29.0.128/25"
                in result.stdout)

    def test_a_rollback_to_a_checkout_without_it_does_not_name_it(self, fx):
        result = _source(fx, self.SEEN)
        assert result.returncode == 0, result.stderr
        assert self.OVERLAY not in result.stdout

    def test_host_env_moves_the_subnet(self, fx):
        self._overlay(fx)
        (fx.stack / "host.env").write_text("ISTOTA_BROWSER_SUBNET=10.77.3.0/24\n")
        result = _source(fx, self.SEEN)
        assert ("addr=10.77.3.2 subnet=10.77.3.0/24 gw=10.77.3.1 range=10.77.3.128/25"
                in result.stdout)

    @pytest.mark.parametrize("bad", ["172.29.0.0/16", "172.29.0.1/24", "not-a-subnet", "300.29.0.0/24"])
    def test_a_malformed_subnet_keeps_the_default_the_firewall_keeps(self, fx, bad):
        self._overlay(fx)
        (fx.stack / "host.env").write_text(f"ISTOTA_BROWSER_SUBNET={bad}\n")
        result = _source(fx, self.SEEN)
        assert "addr=172.29.0.2 " in result.stdout
        assert "ISTOTA_BROWSER_SUBNET" in result.stderr + result.stdout

    def test_a_one_shot_leaves_an_existing_unpinned_network_alone(self, fx):
        """Found by the vm tier: an update's one-shot runs against the live stack,
        and compose cannot replace a network with containers on it. Only `up` can."""
        self._overlay(fx)
        result = _source(fx, self._with_network("172.20.0.0/16", "run --rm --no-deps daemon true"))
        assert result.returncode == 0, result.stderr
        assert "args=" in result.stdout
        assert self.OVERLAY not in result.stdout

    def test_up_moves_an_existing_unpinned_network(self, fx):
        self._overlay(fx)
        result = _source(fx, self._with_network("172.20.0.0/16", "up -d"))
        assert self.OVERLAY in result.stdout

    def test_a_one_shot_uses_the_overlay_on_the_pinned_network(self, fx):
        """Without it, a pinned network diverges from the base file the other way."""
        self._overlay(fx)
        result = _source(fx, self._with_network("172.29.0.0/24", "run --rm --no-deps daemon true"))
        assert self.OVERLAY in result.stdout

    def test_a_one_shot_with_no_network_yet_creates_it_pinned(self, fx):
        self._overlay(fx)
        result = _source(fx, self._with_network("", "run --rm --no-deps daemon true"))
        assert self.OVERLAY in result.stdout

    def test_the_address_is_outside_what_docker_hands_out(self):
        import yaml

        doc = yaml.safe_load((REPO / "docker" / self.OVERLAY).read_text())
        pool = doc["networks"]["browser"]["ipam"]["config"][0]
        assert pool == {"subnet": "${ISTOTA_BROWSER_SUBNET:?}", "gateway": "${ISTOTA_BROWSER_GATEWAY:?}",
                        "ip_range": "${ISTOTA_BROWSER_IP_RANGE:?}"}
        assert doc["services"]["browser"]["networks"]["browser"]["ipv4_address"] == "${ISTOTA_BROWSER_ADDR:?}"
        assert list(doc["services"]) == ["browser"]

    def test_the_base_file_pins_nothing(self):
        import yaml

        doc = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
        assert doc["networks"]["browser"] is None

    def test_the_firewall_and_the_stack_share_a_default(self):
        firewall = (REPO / "host" / "istota-devbox-egress.sh").read_text()
        for text in (firewall, SCRIPT.read_text()):
            assert 'BROWSER_SUBNET_DEFAULT="172.29.0.0/24"' in text


class TestTheBrowsersGrantReachesTheFirewall:
    """A host granted to the browser is the one setting (#884): this verb turns its
    names into the addresses the firewall opens, since a firewall cannot read a name."""

    def _lookup(
        self, fx, tmp_path, hosts: str, answers: dict[str, str], config: str | None = None,
    ) -> subprocess.CompletedProcess:
        (fx.stack / "config").mkdir(parents=True, exist_ok=True)
        (fx.stack / "config" / "config.toml").write_text(config or f"[browser]\nprivate_hosts = {hosts}\n")
        bindir = tmp_path / "getent-bin"
        bindir.mkdir()
        cases = "".join(f"  {name}) printf '{answer}' ;;\n" for name, answer in answers.items())
        stub = bindir / "getent"
        write_stub(stub, f'#!/bin/bash\necho "$*" >> {tmp_path}/getent-calls\ncase "${{@: -1}}" in\n{cases}  *) exit 2 ;;\nesac\n')
        return subprocess.run(
            ["bash", str(SCRIPT), "browser-grant-addresses"], capture_output=True, text=True,
            env={**fx.env, "PATH": f"{bindir}:{fx.env['PATH']}"}, timeout=60,
        )

    def test_a_name_gives_its_private_addresses(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, '["wiki.example.internal"]', {
            "wiki.example.internal": "10.0.0.5 STREAM wiki\\n10.0.0.5 DGRAM\\n192.168.8.7 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5", "192.168.8.7"]

    def test_a_name_granted_in_the_table_gives_its_addresses(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, "[]", {
            "wiki.example.internal": "10.0.0.5 STREAM\\n",
            "arr.example.internal": "10.0.0.6 STREAM\\n",
        }, config=(
            '[private_hosts]\n"wiki.example.internal" = ["browser", "feeds"]\n'
            '"arr.example.internal" = ["servarr"]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5"]

    def test_a_public_or_loopback_answer_needs_no_rule(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, '["a.example"]', {
            "a.example": "198.51.100.7 STREAM\\n127.0.0.1 STREAM\\n10.0.0.5 STREAM\\n",
        })
        assert result.stdout.split() == ["10.0.0.5"]

    def test_a_name_that_will_not_resolve_grants_nothing_and_says_so(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, '["gone.example", "a.example"]', {"a.example": "10.0.0.5 STREAM\\n"})
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5"]
        assert "gone.example" in result.stderr

    def _on_the_local_vm(self, fx, gateway: str = "192.168.5.2") -> None:
        host_env = fx.stack / "host.env"
        host_env.write_text(host_env.read_text() + f"HOST_LOOPBACK_BLOCK=1\nHOST_GATEWAY_ADDR={gateway}\n")

    @pytest.mark.parametrize("spelling", ["192.168.5.2 ", '"192.168.5.2"', "192.168.005.2"])
    def test_the_gateway_is_read_as_the_units_read_it(self, fx, tmp_path, spelling):
        """systemd strips quotes and padding and the egress script takes leading
        zeros; a gateway this verb could not parse would switch its refusal off."""
        self._on_the_local_vm(fx, spelling)
        result = self._lookup(fx, tmp_path, '["mac.example.internal"]', {
            "mac.example.internal": "10.0.0.7 STREAM\\n192.168.5.2 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == []
        assert "mac.example.internal" in result.stderr

    def test_an_unreadable_gateway_is_said(self, fx, tmp_path):
        self._on_the_local_vm(fx, "not-an-address")
        result = self._lookup(fx, tmp_path, '["wiki.example.internal"]', {
            "wiki.example.internal": "10.0.0.5 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5"]
        assert "HOST_GATEWAY_ADDR" in result.stderr

    def test_a_name_resolving_to_the_gateway_is_left_out_and_named(self, fx, tmp_path):
        """#953: a grant's rule names no port and sits above the loopback block, so the
        gateway would open every port on the Mac's loopback to the browser."""
        self._on_the_local_vm(fx)
        result = self._lookup(fx, tmp_path, '["mac.example.internal", "wiki.example.internal"]', {
            "mac.example.internal": "192.168.5.2 STREAM\\n",
            "wiki.example.internal": "10.0.0.5 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5"]
        assert "mac.example.internal" in result.stderr
        assert "10.0.0.5" not in result.stderr
        assert "wiki.example.internal" not in result.stderr

    def test_a_name_with_the_gateway_among_its_addresses_is_left_out_whole(self, fx, tmp_path):
        self._on_the_local_vm(fx)
        result = self._lookup(fx, tmp_path, '["both.example.internal"]', {
            "both.example.internal": "10.0.0.7 STREAM\\n192.168.5.2 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == []
        assert "both.example.internal" in result.stderr

    def test_the_literal_gateway_is_refused_the_same_way(self, fx, tmp_path):
        self._on_the_local_vm(fx)
        result = self._lookup(fx, tmp_path, "[]", {"192.168.5.2": "192.168.5.2 STREAM\\n"},
                              config='[private_hosts]\n"192.168.5.2" = ["browser"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == []
        assert "192.168.5.2" in result.stderr

    def test_with_no_gateway_set_the_same_address_is_an_ordinary_grant(self, fx, tmp_path):
        """A server has no Mac behind it: there 192.168.5.2 is just a private address."""
        result = self._lookup(fx, tmp_path, '["nas.example.internal"]', {
            "nas.example.internal": "192.168.5.2 STREAM\\n",
        })
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["192.168.5.2"]

    def test_a_name_cannot_be_read_as_an_option(self, fx, tmp_path):
        self._lookup(fx, tmp_path, '["-s"]', {"-s": "10.0.0.5 STREAM\\n"})
        assert (tmp_path / "getent-calls").read_text().strip() == "ahostsv4 -- -s"

    def test_a_wildcard_is_not_looked_up_and_the_address_beside_it_is(self, fx, tmp_path):
        """A firewall cannot open a name nobody has asked for yet."""
        result = self._lookup(fx, tmp_path, "[]", {"10.0.0.5": "10.0.0.5 STREAM\\n"}, config=(
            '[private_hosts]\n"*.corp.example" = ["browser"]\n"10.0.0.5" = ["browser"]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.split() == ["10.0.0.5"]
        assert result.stderr == ""
        assert (tmp_path / "getent-calls").read_text().splitlines() == ["ahostsv4 -- 10.0.0.5"]

    def test_a_wildcard_alone_opens_nothing(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, "[]", {}, config='[private_hosts]\n"*.corp.example" = ["browser"]\n')
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        assert not (tmp_path / "getent-calls").exists()

    def test_no_grant_looks_nothing_up(self, fx, tmp_path):
        result = self._lookup(fx, tmp_path, "[]", {})
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""
        assert not (tmp_path / "getent-calls").exists()

    def test_it_takes_no_lock(self, fx, tmp_path):
        """The timer's unit must not wait on an update holding the stack lock."""
        lock = HeldLock(fx.stack / ".stack.lock", "update")
        try:
            result = self._lookup(fx, tmp_path, "[]", {})
        finally:
            lock.release()
        assert result.returncode == 0, result.stderr

    def test_up_refreshes_the_firewall_without_waiting_for_the_timer(self, fx, tmp_path):
        bindir = tmp_path / "systemctl-bin"
        bindir.mkdir()
        calls = tmp_path / "systemctl-calls"
        stub = bindir / "systemctl"
        write_stub(stub, f'#!/bin/bash\necho "$*" >> {calls}\n')
        result = fx.run("up", PATH=f"{bindir}:{fx.env['PATH']}")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "start --no-block istota-browser-grants.service" in calls.read_text()

    def test_it_keeps_what_the_firewall_drops(self):
        """A copy, since one script cannot read the other's list on a host."""
        import re

        stack = re.search(r'DROPPED = "([^"]+)"', SCRIPT.read_text()).group(1)
        egress = (REPO / "host" / "istota-devbox-egress.sh").read_text()
        firewall = re.search(r'^PRIVATE_RANGES="([^"]+)"', egress, re.M).group(1)
        assert "for dest in $PRIVATE_RANGES; do\n    browser_rule" in egress
        assert stack == firewall

    def test_the_second_setting_is_gone(self):
        assert "ISTOTA_BROWSER_EGRESS_ALLOW" not in SCRIPT.read_text()
        assert "ISTOTA_BROWSER_EGRESS_ALLOW" not in (REPO / "host" / "provision.sh").read_text()
        assert "EGRESS_ALLOW" not in (REPO / "ansible" / "defaults" / "main.yml").read_text()
        assert "egress_allow" not in (REPO / "ansible" / "defaults" / "main.yml").read_text()


class TestLeavingThePinnedBrowserNetwork:
    """An older release's script runs one-shots with no overlay, which compose
    cannot do while a pinned network has containers on it."""

    SCRIPT_BODY = (
        'exec 3>&1; docker() {{ echo "docker $*" >&3; '
        'if [ "$1" = network ] && [ "$2" = inspect ]; then echo "{pinned}"; fi; }}; '
        'compose() {{ echo "compose $*"; }}; release_pinned_browser_network'
    )

    def _overlay(self, fx):
        shutil.copy(REPO / "docker" / "docker-compose.browser-network.yml", fx.src / "docker")

    def test_a_pinned_network_is_removed_after_the_stack_stops(self, fx):
        result = _source(fx, self.SCRIPT_BODY.format(pinned="172.29.0.128/25"))
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        stop = lines.index("compose stop")
        remove = next(i for i, line in enumerate(lines) if line.startswith("docker network rm "))
        assert stop < remove

    def test_an_older_release_does_not_keep_the_grants_timer(self, fx, tmp_path):
        """Its egress script ignores the flag, so the timer would re-run the whole
        chain, a gap in every rule, every five minutes."""
        result = _source(fx, (
            'systemctl() { echo "systemctl $*"; }; docker() { :; }; compose() { :; }; '
            'release_pinned_browser_network'
        ))
        assert result.returncode == 0, result.stderr
        assert "systemctl disable --now istota-browser-grants.timer" in result.stdout

    def test_a_checkout_with_the_overlay_keeps_the_grants_timer(self, fx):
        self._overlay(fx)
        result = _source(fx, (
            'systemctl() { echo "systemctl $*"; }; docker() { :; }; compose() { :; }; '
            'release_pinned_browser_network'
        ))
        assert "systemctl" not in result.stdout

    def test_an_unpinned_network_is_left_alone(self, fx):
        result = _source(fx, 'docker() { :; }; compose() { echo "compose $*"; }; release_pinned_browser_network')
        assert result.returncode == 0, result.stderr
        assert "compose stop" not in result.stdout

    def test_a_checkout_that_has_the_overlay_keeps_the_network(self, fx):
        self._overlay(fx)
        result = _source(fx, self.SCRIPT_BODY.format(pinned="172.29.0.128/25"))
        assert result.returncode == 0, result.stderr
        assert "compose stop" not in result.stdout

    def test_rollback_releases_it_before_the_older_script_runs(self):
        body = SCRIPT.read_text().split("cmd_rollback() {", 1)[1].split("\n}\n", 1)[0]
        assert body.index('verified_git checkout --quiet --detach "${object}^{commit}"') \
            < body.index("release_pinned_browser_network") < body.index("release_stack_up")

    def test_an_update_to_an_older_tag_refuses_rather_than_stopping_for_a_build(self):
        body = SCRIPT.read_text().split("cmd_update() {", 1)[1].split("\n}\n", 1)[0]
        assert body.index("refuse_older_checkout_on_pinned_browser_network") < body.index("hand_update_to_release")
        assert "release_pinned_browser_network" not in body

    def test_the_refusal_puts_the_checkout_back_and_names_down(self, fx):
        result = _source(fx, (
            'docker() { echo "172.29.0.128/25"; }; verified_git() { echo "git $*"; }; '
            'refuse_older_checkout_on_pinned_browser_network abc123 v1'
        ))
        assert result.returncode != 0
        assert "git checkout --quiet --detach abc123" in result.stdout
        assert "istota-stack down" in result.stderr

    def test_no_refusal_on_an_unpinned_network(self, fx):
        result = _source(fx, (
            'docker() { :; }; verified_git() { echo "git $*"; }; '
            'refuse_older_checkout_on_pinned_browser_network abc123 v1; echo went-on'
        ))
        assert "went-on" in result.stdout
        assert "git checkout" not in result.stdout


class TestTheBrowsersPrivateHostsComeFromTheConfig:
    """The config is the one place a grant lives (#884): the container mounts no
    config, so compose() hands it the hosts granted to the browser and nothing else."""

    def _hosts(self, fx, config: str | None) -> subprocess.CompletedProcess:
        path = fx.stack / "config" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        if config is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(config)
        return _source(fx, 'docker() { echo "hosts=${BROWSER_PRIVATE_HOSTS-unset}"; }; compose ps')

    def test_the_configs_list_reaches_compose(self, fx):
        result = self._hosts(fx, '[browser]\nprivate_hosts = ["wiki.example.internal", "10.0.0.5"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=wiki.example.internal,10.0.0.5"

    @pytest.mark.parametrize("config", [
        None, "", "[browser]\nenabled = true\n", "this is not toml [", '[browser]\nprivate_hosts = "a.example"\n',
    ])
    def test_no_list_grants_nothing(self, fx, config):
        result = self._hosts(fx, config)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts="

    def test_a_malformed_entry_does_not_cross(self, fx):
        result = self._hosts(fx, (
            '[browser]\nprivate_hosts = ["ok.example", "https://a.example", "b.example:80", '
            '"*.example", "c.example,d.example", "e.example\\nX=1", 7]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=ok.example"

    def test_a_link_at_the_config_is_not_followed(self, fx, tmp_path):
        """Root reads this, and uid 10001 owns the directory."""
        target = tmp_path / "elsewhere.toml"
        target.write_text('[browser]\nprivate_hosts = ["planted.example"]\n')
        path = fx.stack / "config" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.symlink_to(target)
        result = _source(fx, 'docker() { echo "hosts=${BROWSER_PRIVATE_HOSTS-unset}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts="

    def test_a_grant_in_dot_env_is_never_reached(self, fx):
        """compose reads .env too; the environment outranks it only when set."""
        (fx.stack / ".env").write_text(fx.env_text() + "BROWSER_PRIVATE_HOSTS=internal.example\n")
        result = self._hosts(fx, "")
        assert result.stdout.strip() == "hosts="

    def test_the_tables_grant_reaches_compose(self, fx):
        result = self._hosts(fx, (
            '[private_hosts]\n"wiki.example.internal" = ["browser"]\n'
            '"rss.example.internal" = ["feeds", "browser"]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=wiki.example.internal,rss.example.internal"

    def test_a_host_for_another_consumer_stays_out(self, fx):
        result = self._hosts(fx, '[private_hosts]\n"10.0.0.5" = ["servarr", "feeds"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts="

    def test_both_spellings_are_a_union_in_order_without_duplicates(self, fx):
        result = self._hosts(fx, (
            '[browser]\nprivate_hosts = ["old.example", "both.example", " old.example "]\n'
            '[private_hosts]\n"new.example" = ["browser"]\n"both.example" = ["browser"]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=new.example,both.example,old.example"

    def test_a_bad_browser_section_does_not_lose_the_tables_grants(self, fx):
        result = self._hosts(fx, 'browser = 3\n[private_hosts]\n"a.example" = ["browser"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=a.example"

    def test_a_bad_table_does_not_lose_the_old_keys_grants(self, fx):
        result = self._hosts(fx, 'private_hosts = ["shared.example"]\n[browser]\nprivate_hosts = ["a.example"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=a.example"

    @pytest.mark.parametrize("config", [
        'private_hosts = ["shared.example"]\n',
        "private_hosts = 3\n",
        '[[private_hosts]]\nhost = "a.example"\n',
        '[private_hosts]\n"a.example" = "browser"\n',
        '[private_hosts]\nwiki.example = ["browser"]\n',
        '[private_hosts]\n"a.example" = []\n',
        '[private_hosts]\n"a.example" = ["Browser", "browsr", "browser "]\n',
        '[private_hosts]\n"a.example" = [1, {browser = true}, ["browser"]]\n',
    ])
    def test_a_table_of_any_other_shape_grants_nothing(self, fx, config):
        result = self._hosts(fx, config)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts="

    def test_a_malformed_table_key_does_not_cross(self, fx):
        result = self._hosts(fx, (
            '[private_hosts]\n"ok.example" = ["browser"]\n"https://a.example" = ["browser"]\n'
            '"b.example:80" = ["browser"]\n"*.example" = ["browser"]\n'
            '"c.example,d.example" = ["browser"]\n"e.example\\nX=1" = ["browser"]\n'
        ))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=ok.example"

    def test_a_wildcard_crosses_whole(self, fx):
        """Unexpanded: a shell that globbed it would list the working directory."""
        result = self._hosts(fx, '[private_hosts]\n"*.corp.example" = ["browser"]\n"10.0.0.5" = ["browser"]\n')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "hosts=*.corp.example,10.0.0.5"

    # Each with the grant both readers must reach, so that two readers granting
    # nothing cannot pass as agreement.
    PARITY_DOCUMENTS = {
        "empty": ("", set()),
        "table": ('[private_hosts]\n"wiki.example" = ["browser"]\n"10.0.0.5" = ["servarr"]\n', {"wiki.example"}),
        "old-key": ('[browser]\nprivate_hosts = ["wiki.example", "10.0.0.5"]\n', {"wiki.example", "10.0.0.5"}),
        "union": (
            '[browser]\nprivate_hosts = ["old.example", "both.example"]\n'
            '[private_hosts]\n"new.example" = ["browser"]\n"both.example" = ["browser"]\n',
            {"old.example", "both.example", "new.example"},
        ),
        "empty-old-key": ('[browser]\nprivate_hosts = []\n[private_hosts]\n"a.example" = ["browser"]\n', {"a.example"}),
        "browser-not-a-table": ('browser = 3\n[private_hosts]\n"a.example" = ["browser"]\n', {"a.example"}),
        "top-level-list": ('private_hosts = ["shared.example"]\n', set()),
        "top-level-list-and-old-key": (
            'private_hosts = ["shared.example"]\n[browser]\nprivate_hosts = ["a.example"]\n', {"a.example"},
        ),
        "top-level-number": ("private_hosts = 3\n", set()),
        "array-of-tables": ('[[private_hosts]]\nhost = "a.example"\n', set()),
        "host-not-a-list": ('[private_hosts]\n"a.example" = "browser"\n', set()),
        "host-not-a-list-and-old-key": (
            '[browser]\nprivate_hosts = ["a.example"]\n[private_hosts]\n"a.example" = "browser"\n', {"a.example"},
        ),
        "unquoted-dotted-key": ('[private_hosts]\nwiki.example = ["browser"]\n', set()),
        "another-consumer-only": ('[private_hosts]\n"a.example" = ["feeds", "servarr"]\n', set()),
        "unknown-consumer": ('[private_hosts]\n"a.example" = ["browsr"]\n', set()),
        "unknown-consumer-beside-browser": ('[private_hosts]\n"a.example" = ["browsr", "browser"]\n', {"a.example"}),
        "duplicate-consumer": ('[private_hosts]\n"a.example" = ["browser", "browser"]\n', {"a.example"}),
        "consumer-not-a-string": ('[private_hosts]\n"a.example" = [1, {browser = true}, ["browser"]]\n', set()),
        "no-consumers": ('[private_hosts]\n"a.example" = []\n', set()),
        "old-key-not-a-list": (
            '[browser]\nprivate_hosts = "a.example"\n[private_hosts]\n"b.example" = ["browser"]\n', {"b.example"},
        ),
        "old-entry-not-a-string": (
            '[browser]\nprivate_hosts = ["a.example", 1, {b = 1}, ["c.example"], true]\n', {"a.example"},
        ),
        "malformed-hosts": (
            '[browser]\nprivate_hosts = ["https://old.example"]\n'
            '[private_hosts]\n"ok.example" = ["browser"]\n"b.example:80" = ["browser"]\n',
            {"ok.example"},
        ),
        "whitespace": (
            '[browser]\nprivate_hosts = [" a.example "]\n[private_hosts]\n" b.example " = ["browser"]\n',
            {"a.example", "b.example"},
        ),
        "wildcards": (
            '[browser]\nprivate_hosts = [" *.old.example "]\n[private_hosts]\n"*.corp.example" = ["browser"]\n'
            '"*" = ["browser"]\n"*.example" = ["browser"]\n"*.0.0.5" = ["browser"]\n"a.*.example" = ["browser"]\n'
            '"*.feeds.example" = ["feeds"]\n',
            {"*.old.example", "*.corp.example"},
        ),
        "two-spellings-of-one-name": (
            '[private_hosts]\n"wiki.example" = ["browser"]\n"WIKI.EXAMPLE." = ["browser"]\n',
            {"wiki.example", "WIKI.EXAMPLE."},
        ),
    }

    @pytest.mark.parametrize("document,expected", PARITY_DOCUMENTS.values(), ids=PARITY_DOCUMENTS.keys())
    def test_the_script_and_the_loader_grant_the_same_hosts(self, fx, document, expected):
        """Root reads the TOML here with no istota to import, so this is what holds
        the two readers in step."""
        from istota.config import PRIVATE_HOST_PATTERN, load_config
        from istota.sandbox.net_guard import is_wildcard_host

        result = self._hosts(fx, document)
        assert result.returncode == 0, result.stderr
        from_script = {h for h in result.stdout.strip().removeprefix("hosts=").split(",") if h}

        loaded = load_config(fx.stack / "config" / "config.toml", apply_db_overlays=False)
        from_loader = {
            h for h in loaded.browser.private_hosts if re.fullmatch(PRIVATE_HOST_PATTERN, h) or is_wildcard_host(h)
        }

        assert from_script == from_loader
        assert from_script == expected

    def test_its_pattern_is_the_configs(self):
        from istota.config import PRIVATE_HOST_PATTERN

        from istota.sandbox.net_guard import WILDCARD_HOST_PATTERN

        assert f'PATTERN = r"{PRIVATE_HOST_PATTERN}"' in SCRIPT.read_text()
        assert f'WILDCARD = r"{WILDCARD_HOST_PATTERN}"' in SCRIPT.read_text()


class _VpnStack:
    """A stack whose `[vpn]` can start: `test_what_it_needs` takes one thing away at a time."""

    CONFIG = (
        '[vpn]\nenabled = true\nprovider = "mullvad"\nhosts = ["example.com"]\n'
        'countries = ["Poland"]\naddress = "10.64.0.2/32"\n'
    )
    OVERLAY = "docker-compose.vpn.yml"
    KEY = "istota_vpn_wireguard_private_key"
    PRESHARED = "istota_vpn_wireguard_preshared_key"

    def __init__(self, fx: Fixture) -> None:
        self.fx = fx
        for name in (self.OVERLAY, "docker-compose.browser-network.yml", "docker-compose.yml"):
            shutil.copy(REPO / "docker" / name, fx.src / "docker")
        # All there is of istota on the host's side: `vpn status` reads this one file.
        self.route = fx.src / "src" / "istota" / "sandbox" / "vpn_route.py"
        self.route.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / "src" / "istota" / "sandbox" / "vpn_route.py", self.route)
        self.config(self.CONFIG)
        self.secret(self.KEY, "stub-key")
        # A list of today, so that only TestTheVpnServerList sees one fetched.
        self.servers = fx.stack / "vpn-servers" / "servers.json"
        self.server_list(self.servers, ["pl-waw-wg-002", "pl-waw-wg-101", "pl-waw-wg-102"])
        # Any character device: the one the service needs is not on every machine.
        fx.env["ISTOTA_VPN_TUN_DEVICE"] = "/dev/null"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            'case "$args" in\n',
            'case "$args" in\n'
            '  *" compose "*" up -d "*) env > "$STUB_CALLS.up-env" ;;\n'
            '  *" pull "*) [ -z "${STUB_PULL_FAILS:-}" ] || { echo "first"; echo "no such host"; } >&2\n'
            '    exit "${STUB_PULL_FAILS:-0}" ;;\n'
            '  *"label=com.docker.compose.service=vpn "*) echo "${STUB_VPN_CONTAINER:-}"; exit 0 ;;\n'
            '  *" ps -q daemon "*) echo "${STUB_DAEMON-daemon1}"; exit 0 ;;\n'
            '  *" exec "*" istota.sandbox.vpn_exit "*)\n'
            '    answer="${STUB_EXIT:-}"\n'
            '    if grep -q "^restart " "$STUB_CALLS"; then answer="${STUB_NEW_EXIT-$answer}"; fi\n'
            '    printf "%b" "$answer"; case "$answer" in address=*) exit 0 ;; *) exit 1 ;; esac ;;\n'
            '  *" inspect "*RestartCount*) echo "${STUB_VPN_STATE:-running healthy 0}"; exit 0 ;;\n'
            '  *" logs --tail "*) printf "%b" "${STUB_VPN_LOGS:-}" >&2; exit 0 ;;\n'
            # gluetun's updater: STUB_SERVERS is the file it leaves in the mounted directory.
            '  *" run "*" update -enduser "*)\n'
            '    for a in "$@"; do case "$a" in *:/gluetun) dir="${a%:/gluetun}" ;; esac; done\n'
            '    [ -z "${STUB_SERVERS:-}" ] || cp "$STUB_SERVERS" "$dir/servers.json"\n'
            '    [ -z "${STUB_UPDATE_FAILS:-}" ] || echo "2026-01-01T00:00:00Z ERROR not enough servers found"\n'
            '    exit "${STUB_UPDATE_FAILS:-0}" ;;\n'
            '  *"docker-compose.vpn.yml"*" config --services "*) printf "daemon\\nweb\\nnginx\\nvpn\\n"; exit 0 ;;\n',
            1,
        ))

    def config(self, text: str) -> None:
        (self.fx.stack / "config" / "config.toml").write_text(text)

    def secret(self, name: str, value: str) -> None:
        path = self.fx.stack / "secrets" / name
        path.parent.mkdir(exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_text(value)

    PLACES = {"pl": ("Poland", "Warsaw"), "se": ("Sweden", "Malmö"), "us": ("USA", "New York NY")}

    @classmethod
    def server_list(cls, path: Path, names: list, *, age: int = 0, provider: str = "mullvad") -> Path:
        """A list as gluetun writes it. A name stands for a rented server where the name says."""
        def server(name: str) -> dict:
            country, city = cls.PLACES[name[:2]]
            return {"hostname": name, "country": country, "city": city}

        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"version": 1, provider: {
            "version": 4, "timestamp": int(time.time()) - age,
            "servers": [
                {"vpn": "wireguard", **(name if isinstance(name, dict) else server(name))} for name in names
            ],
        }}))
        return path

    @property
    def relays(self) -> Path:
        return self.fx.stack / "vpn" / "relays.json"

    def publish(self, *, age: int = 0, **changes) -> None:
        """The relays of `tests/support/vpn_relays.py`, published that many seconds ago."""
        from tests.support.vpn_relays import document

        self.relays.parent.mkdir(exist_ok=True)
        self.relays.write_text(json.dumps(document(**{"fetched_at": int(time.time()) - age, **changes})))

    def published(self):
        """What the script published, as the readers in the containers take it: None for a refused file."""
        from istota.sandbox.vpn_route import read_relays

        return read_relays(str(self.relays))

    def updates(self) -> list[str]:
        return [call for call in self.fx.docker_calls() if " update -enduser " in call]

    def up(self, **env: str) -> tuple[subprocess.CompletedProcess, str, dict[str, str]]:
        """The run, the `compose up` it made and that call's environment."""
        self.fx.calls.unlink(missing_ok=True)
        result = self.fx.run("up", **env)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = [call for call in self.fx.docker_calls() if " up -d " in f"{call} "]
        assert len(calls) == 1, calls
        text = Path(f"{self.fx.calls}.up-env").read_text()
        return result, calls[0], dict(line.split("=", 1) for line in text.splitlines() if "=" in line)

    def image(self) -> str:
        import yaml

        doc = yaml.safe_load((REPO / "docker" / self.OVERLAY).read_text())
        return doc["services"]["vpn"]["image"]


@pytest.fixture
def vpn(fx) -> _VpnStack:
    return _VpnStack(fx)


class TestTheVpnVerb:
    """`vpn status` reads and `vpn rotate` restarts the one container (spec: vpn-for-web-reads)."""

    WARSAW = "address=198.51.100.7\\nexit=198.51.100.7, Warsaw, Poland, Example Hosting, relay pl-waw-wg-101\\n"
    KRAKOW = "address=198.51.100.9\\nexit=198.51.100.9, Krakow, Poland, Example Hosting\\n"
    # What gluetun v3.41.3 prints around a failure, its key shown as it shows one.
    LOGS = (
        "|       |-- Private key: xL4...ps=\\n"
        "2026-12-24T00:14:03Z INFO [http proxy] listening on :8888\\n"
        "2026-12-24T00:14:03Z ERROR VPN settings: the country specified is not valid: polandia\\n"
        "2026-12-24T00:14:09Z ERROR VPN settings: the country specified is not valid: polandia\\n"
        "2026-12-24T00:14:09Z INFO Shutdown successful\\n"
    )

    @staticmethod
    def _run(vpn, verb, **env):
        env = {"STUB_VPN_CONTAINER": "vpn1", "STUB_EXIT": TestTheVpnVerb.WARSAW, **env}
        return vpn.fx.run("vpn", verb, **env)

    @staticmethod
    def _restarts(vpn) -> list[str]:
        return [call for call in vpn.fx.docker_calls() if call.startswith("restart ")]

    def test_status_of_a_working_vpn(self, vpn):
        vpn.config(vpn.CONFIG.replace('"example.com"', '"example.com", "example.org"') + 'cities = ["Warsaw"]\n')
        result = self._run(vpn, "status")
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines() == [
            "VPN:        on",
            "provider:   mullvad",
            "exit from:  cities Warsaw; countries Poland",
            "used by:    browser, web_fetch, feeds",
            "sites:      example.com, example.org",
            "if it fails: its sites are read directly, from this server's own address (fail open)",
            "container:  healthy",
            "exit:       198.51.100.7, Warsaw, Poland, Example Hosting, relay pl-waw-wg-101",
        ]

    @pytest.mark.parametrize("extra,sites", [
        ("all_sites = true\n", "all"),
        ('all_sites = true\ndirect_hosts = ["a.example", "b.example"]\n', "all, except a.example, b.example"),
        ('direct_hosts = ["cdn.example.com"]\n', "example.com, except cdn.example.com"),
    ])
    def test_status_says_which_sites(self, vpn, extra, sites):
        vpn.config(vpn.CONFIG + extra)
        assert f"sites:      {sites}" in self._run(vpn, "status").stdout.splitlines()

    @pytest.mark.parametrize("extra,used,browser", [
        ('uses = ["feeds", "browser"]\n', "feeds, browser", "example.com"),
        ('uses = ["feeds"]\n', "feeds", ""),
        ("uses = []\n", "nothing, so every website is read directly", ""),
    ])
    def test_status_says_what_uses_it_and_the_browser_follows(self, vpn, extra, used, browser):
        vpn.config(vpn.CONFIG + extra)
        lines = self._run(vpn, "status").stdout.splitlines()
        assert f"used by:    {used}" in lines
        assert "sites:      example.com" in lines
        _result, call, env = vpn.up()
        assert vpn.OVERLAY in call
        assert env["VPN_HOSTS"] == browser

    EXITS = (
        '[vpn.exits]\nwarsaw = ["pl-waw-wg-101", "pl-waw-wg-102"]\nnew_york = ["us-nyc-wg-301"]\n'
        '[vpn.host_exits]\n"*.pl" = "warsaw"\n"news.example.org" = "warsaw"\n"shop.example.pl" = "default"\n'
    )
    LISTED = ["pl-waw-wg-101", "pl-waw-wg-102", "us-nyc-wg-301"]

    def _exit_lines(self, vpn, **env) -> list[str]:
        """What status prints between the sites and what happens when the VPN fails."""
        result = self._run(vpn, "status", **env)
        assert (result.returncode, result.stderr) == (0, "")
        lines = result.stdout.splitlines()
        first = next(n for n, line in enumerate(lines) if line.startswith("sites:")) + 1
        return lines[first:next(n for n, line in enumerate(lines) if line.startswith("if it fails:"))]

    def test_status_lists_the_named_exits(self, vpn):
        vpn.server_list(vpn.servers, self.LISTED)
        vpn.config(vpn.CONFIG + self.EXITS)
        assert self._exit_lines(vpn) == [
            "exits:      warsaw (pl-waw-wg-101, pl-waw-wg-102) for pl, news.example.org",
            "            new_york (us-nyc-wg-301)",
            "            default, the VPN's own, for shop.example.pl",
        ]

    def test_status_lists_exits_that_only_the_feeds_can_use(self, vpn):
        vpn.server_list(vpn.servers, self.LISTED)
        vpn.config(vpn.CONFIG + 'uses = ["feeds"]\n' + self.EXITS)
        assert self._exit_lines(vpn)[0] == "exits:      warsaw (pl-waw-wg-101, pl-waw-wg-102) for pl, news.example.org"

    def test_status_names_the_relays_the_provider_no_longer_has(self, vpn):
        vpn.server_list(vpn.servers, ["pl-waw-wg-102", "se-mma-wg-101"])
        vpn.config(vpn.CONFIG + self.EXITS)
        assert self._exit_lines(vpn)[3:] == [
            "warning:    mullvad has no server pl-waw-wg-101, so the exit warsaw uses its other relays",
            "warning:    mullvad has none of the relays of the exit new_york (us-nyc-wg-301), "
            "so what is read through it fails",
        ]

    @pytest.mark.parametrize("known", ["absent", "damaged", "another provider's"])
    def test_status_says_nothing_of_relays_without_a_list(self, vpn, known):
        vpn.config(vpn.CONFIG + self.EXITS)
        if known == "absent":
            vpn.servers.unlink()
        elif known == "damaged":
            vpn.servers.write_text("{")
        else:
            vpn.server_list(vpn.servers, ["pl-waw-wg-101"], provider="ivpn")
        assert not any("warning" in line for line in self._exit_lines(vpn))

    def test_status_with_another_provider(self, vpn):
        """Its list has none of these relays, and that is not what is wrong."""
        vpn.config(vpn.CONFIG.replace("mullvad", "nordvpn") + self.EXITS)
        vpn.server_list(vpn.servers, ["pl128"], provider="nordvpn")
        assert self._exit_lines(vpn)[3:] == [
            "warning:    named exits need provider mullvad, so what is read through them fails",
        ]

    def test_status_of_exits_that_cannot_work(self, vpn):
        vpn.server_list(vpn.servers, self.LISTED)
        vpn.config(vpn.CONFIG + (
            '[vpn.exits]\noslo = ["NO-OSL-1"]\n[vpn.host_exits]\nno = "oslo"\nse = "malmo"\ndk = "$HOME"\n'
        ))
        assert self._exit_lines(vpn) == [
            "exits:      oslo (no relay, so what is read through it fails) for no",
            "warning:    no exit in [vpn.exits] for se, dk, so their reads fail",
        ]

    def test_status_of_hosts_alone(self, vpn):
        vpn.config(vpn.CONFIG + 'host_exits = { uk = "default" }\n')
        assert self._exit_lines(vpn) == ["exits:      default, the VPN's own, for uk"]
        vpn.config(vpn.CONFIG + 'host_exits = { uk = "oslo" }\n')
        assert self._exit_lines(vpn) == ["warning:    no exit in [vpn.exits] for uk, so their reads fail"]

    def test_status_lists_the_exits_of_a_vpn_that_cannot_start(self, vpn):
        vpn.config(vpn.CONFIG.replace("10.64.0.2/32", "nowhere") + self.EXITS)
        assert len(self._exit_lines(vpn)) == 3

    PLACED = (
        '[vpn.exits]\nmalmo = { country = "sweden", city = "Malmo" }\nusa = { country = "USA" }\n'
        'warsaw = ["pl-waw-wg-101", "pl-waw-wg-002"]\n[vpn.host_exits]\n"*.se" = "malmo"\n"news.example.org" = "malmo"\n'
    )
    NO_RELAY = "has no relay, so what is read through it fails:"

    def _exits_and_list(self, vpn, **env) -> tuple[list[str], str]:
        """`_exit_lines` without the line about the list, and what that says of its age."""
        lines = self._exit_lines(vpn, **env)
        (told,) = [line for line in lines if line.startswith("server list:")]
        return [line for line in lines if line != told], told.removeprefix("server list: ")

    @pytest.mark.parametrize("uses", ["", 'uses = ["feeds"]\n'], ids=["all", "feeds"])
    def test_status_shows_a_place_with_the_relays_it_has_now(self, vpn, uses):
        vpn.publish(age=3 * 3600 + 60)
        vpn.config(vpn.CONFIG + uses + self.PLACED)
        # The C locale is a systemd unit's.
        lines, age = self._exits_and_list(vpn, LC_ALL="C", LANG="C")
        assert lines == [
            "exits:      malmo (Malmo, sweden: se-mma-wg-001, se-mma-wg-002, se-mma-wg-101) for se, news.example.org",
            "            usa (USA: us-nyc-wg-301, us-nyc-wg-501, us-pdx-wg-001)",
            "            warsaw (pl-waw-wg-101, pl-waw-wg-002)",
        ]
        assert re.fullmatch(r"from 20[0-9]{2}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} UTC, 3 hours old", age)

    def test_status_with_owned_only(self, vpn):
        vpn.publish()
        vpn.config(vpn.CONFIG + "owned_only = true\n" + self.PLACED)
        lines, _age = self._exits_and_list(vpn)
        assert lines == [
            "exits:      malmo (Malmo, sweden: se-mma-wg-001, se-mma-wg-002) for se, news.example.org",
            "            usa (USA: us-nyc-wg-501)",
            "            warsaw (pl-waw-wg-002)",
            "warning:    the exit warsaw does not use pl-waw-wg-101, which mullvad is not known to own",
        ]
        assert "exit from:  countries Poland, owned servers only" in self._run(vpn, "status").stdout.splitlines()

    @pytest.mark.parametrize("extra,shown,why", [
        ('x = { country = "USA", city = "New York" }\n', "New York, USA",
         'mullvad has no city "New York" in USA. Close to it: New York NY'),
        ('x = { country = "Swedn" }\n', "Swedn", 'mullvad has no country "Swedn". Close to it: Sweden'),
        ('x = { country = "USA", city = "Portland, OR" }\n', "Portland, OR, USA",
         "mullvad has servers in Portland OR, USA, and owns none of them"),
        ('x = ["pl-waw-wg-101", "pl-waw-wg-999"]\n', "pl-waw-wg-101, pl-waw-wg-999", "mullvad owns none of its relays"),
    ], ids=["city", "country", "none owned", "a list with none owned"])
    def test_status_says_why_an_exit_has_no_relay(self, vpn, extra, shown, why):
        vpn.publish()
        vpn.config(vpn.CONFIG + "owned_only = true\n[vpn.exits]\n" + extra)
        lines, _age = self._exits_and_list(vpn)
        assert lines == [f"exits:      x ({shown})", f"warning:    the exit x {self.NO_RELAY} {why}"]

    @pytest.mark.parametrize("damage", [None, "{", '{"version": 2}', "a control character"])
    def test_status_without_a_usable_list(self, vpn, damage):
        """What is in the file reaches the terminal through the strict reader alone."""
        if damage == "a control character":
            vpn.publish(relays=[["se-mma-wg-001", "Swe\x1b[2Jden", "Malmö", True]])
        elif damage:
            vpn.publish()
            vpn.relays.write_text(damage)
        vpn.config(vpn.CONFIG + self.PLACED)
        lines, age = self._exits_and_list(vpn)
        assert age == "none that can be used"
        assert lines[0] == "exits:      malmo (Malmo, sweden) for se, news.example.org"
        assert lines[3:] == [
            f"warning:    the exit {name} {self.NO_RELAY} there is no usable list of mullvad's servers"
            for name in ("malmo", "usa")
        ]

    @pytest.mark.parametrize("age,said", [
        (30, "under 2 minutes old"), (600, "10 minutes old"), (47 * 3600, "47 hours old"), (4 * 86400 + 60, "4 days old"),
        (-3600, "ahead of this machine's clock"),
    ])
    def test_status_says_how_old_the_list_is(self, vpn, age, said):
        """With owned_only it counts without an exit as well."""
        vpn.publish(age=age)
        vpn.config(vpn.CONFIG + "owned_only = true\n")
        (line,) = self._exit_lines(vpn)
        assert line.startswith("server list: from ") and line.endswith(f" UTC, {said}")

    @pytest.mark.parametrize("why", ["missing", "damaged", "an older release's"])
    def test_status_without_the_checkouts_vpn_route(self, vpn, why):
        vpn.publish()
        vpn.config(vpn.CONFIG + "owned_only = true\n" + self.PLACED)
        if why == "missing":
            vpn.route.unlink()
        else:
            vpn.route.write_text("def (" if why == "damaged" else "VPN_PROXY = None\n")
        assert self._exit_lines(vpn) == [
            "exits:      malmo (Malmo, sweden) for se, news.example.org",
            "            usa (USA)",
            "            warsaw (pl-waw-wg-101, pl-waw-wg-002)",
            f"warning:    {vpn.route} cannot be loaded, so the exits' relays and the age of the "
            "server list are not known",
        ]

    def test_status_uses_the_checkouts_own_vpn_route(self, vpn):
        """The python3 of these tests can import istota; a VM's cannot."""
        text = vpn.route.read_text()
        assert "\nMAX_EXIT_RELAYS = 10\n" in text
        vpn.route.write_text(text.replace("\nMAX_EXIT_RELAYS = 10\n", "\nMAX_EXIT_RELAYS = 1\n"))
        vpn.publish()
        vpn.config(vpn.CONFIG + self.PLACED)
        assert "malmo (Malmo, sweden: se-mma-wg-001) for" in self._exit_lines(vpn)[0]
        # Root's Python leaves nothing in the checkout.
        assert [p.name for p in vpn.route.parent.iterdir()] == ["vpn_route.py"]

    @pytest.mark.parametrize("extra", [
        'owned_only = "{key}"\n[vpn.exits]\nx = {{ country = "{key}" }}\n',
        '[vpn.exits]\nx = {{ country = "Sweden", city = "{key}" }}\n',
        '[vpn.exits]\nx = {{ "{key}" = "Sweden" }}\n',
        '[vpn.exits]\nx = "{key}"\ny = {{ country = "Sweden" }}\n',
    ])
    def test_a_key_pasted_into_an_exit_is_not_shown(self, vpn, extra):
        key = "xL4" + "Ab9+" * 10 + "="
        vpn.publish()
        vpn.config(vpn.CONFIG + extra.format(key=key))
        assert "exits:      x (no relay, so what is read through it fails)" in self._exit_lines(vpn)
        up, _call, _env = vpn.up()
        assert "xL4" not in self._run(vpn, "status").stdout + up.stdout + up.stderr

    @pytest.mark.parametrize("change,warnings", [
        (("10.64.0.2/32", "nowhere"), []),
        (("mullvad", "nordvpn"), ["warning:    named exits need provider mullvad, so what is read through them fails"]),
    ])
    def test_status_looks_no_place_up_that_cannot_be_used(self, vpn, change, warnings):
        vpn.publish()
        vpn.config(vpn.CONFIG.replace(*change) + self.PLACED)
        assert self._exit_lines(vpn) == [
            "exits:      malmo (Malmo, sweden) for se, news.example.org",
            "            usa (USA)",
            "            warsaw (pl-waw-wg-101, pl-waw-wg-002)",
            *warnings,
        ]

    def test_status_while_off_asks_docker_nothing(self, vpn):
        vpn.config("[vpn]\nenabled = false\n")
        result = self._run(vpn, "status")
        assert (result.returncode, result.stdout.split()) == (0, ["VPN:", "off"])
        assert vpn.fx.docker_calls() == []

    def test_status_takes_no_lock_and_rotate_does(self, vpn):
        held = HeldLock(vpn.fx.stack / ".stack.lock", "update")
        try:
            status = self._run(vpn, "status", ISTOTA_STACK_LOCK_WAIT="0")
            rotate = self._run(vpn, "rotate", ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert status.returncode == 0, status.stderr
        assert rotate.returncode == 1 and "istota-stack update" in rotate.stderr
        assert self._restarts(vpn) == []

    def test_status_of_a_restarting_container_shows_its_error_and_no_key(self, vpn):
        result = self._run(vpn, "status", STUB_VPN_STATE="restarting unhealthy 7", STUB_VPN_LOGS=self.LOGS)
        assert result.returncode == 0, result.stderr
        assert "restarting, unhealthy (restarted 7 times)" in result.stdout
        assert result.stdout.count("the country specified is not valid: polandia") == 1
        assert "xL4" not in result.stdout + result.stderr
        assert "exit:" not in result.stdout

    def test_status_shows_every_country_there_is_and_not_gluetuns_own_shutdown(self, vpn):
        """gluetun v3.41.3's lines for a misspelt country and for a restart."""
        countries = "Albania, " + ", ".join(f"Country {n}" for n in range(45)) + ", Ukraine"
        logs = (
            f"2026-12-24T00:14:03Z ERROR VPN settings: none of polandia is one of the choices available {countries}\\n"
            "2026-12-24T00:14:04Z WARN Caught OS signal terminated, shutting down\\n"
            "2026-12-24T00:14:04Z WARN other: group shutdown timed out: 1 out of 3 goroutines\\n"
            "2026-12-24T00:14:04Z WARN Shutdown failed: ordered shutdown timed out\\n"
        )
        result = self._run(vpn, "status", STUB_VPN_STATE="restarting unhealthy 7", STUB_VPN_LOGS=logs)
        assert result.returncode == 0, result.stderr
        assert f"{countries}\n" in result.stdout
        assert "hutdown" not in result.stdout and "OS signal" not in result.stdout

    @pytest.mark.parametrize("missing,said", [
        ("key", "istota_vpn_wireguard_private_key is empty"),
        ("up", "`istota-stack up` starts it"),
    ])
    def test_status_without_a_container_says_why(self, vpn, missing, said):
        if missing == "key":
            vpn.secret(vpn.KEY, "")
        result = self._run(vpn, "status", STUB_VPN_CONTAINER="")
        assert result.returncode == 0, result.stderr
        assert "container:  none" in result.stdout and said in result.stdout

    @pytest.mark.parametrize("env,said", [
        ({"STUB_EXIT": "reason=the tunnel said no\\n"}, "not known: the tunnel said no"),
        ({"STUB_EXIT": ""}, "not known: the daemon's container could not ask"),
        ({"STUB_DAEMON": ""}, "not known: the daemon's container, which asks for it, does not run"),
    ])
    def test_status_when_the_exit_cannot_be_read(self, vpn, env, said):
        result = self._run(vpn, "status", **env)
        assert result.returncode == 0, result.stderr
        assert said in result.stdout

    def test_the_exits_words_reach_the_terminal_without_control_characters(self, vpn):
        result = self._run(vpn, "status", STUB_EXIT="address=198.51.100.7\\nexit=\\0033[2Jwarsaw\\n")
        assert "warsaw" in result.stdout and "\x1b" not in result.stdout

    def test_rotate_restarts_the_container_and_names_both_exits(self, vpn):
        result = self._run(vpn, "rotate", STUB_NEW_EXIT=self.KRAKOW)
        assert result.returncode == 0, result.stderr
        assert self._restarts(vpn) == ["restart vpn1"]
        assert "old exit: 198.51.100.7, Warsaw" in result.stdout
        assert "new exit: 198.51.100.9, Krakow" in result.stdout
        assert "same exit" not in result.stdout
        assert not any(" up -d " in f"{call} " for call in vpn.fx.docker_calls())

    def test_rotate_onto_the_same_relay_says_so(self, vpn):
        assert "That is the same exit" in self._run(vpn, "rotate").stdout

    def test_two_unread_exits_are_not_called_the_same(self, vpn):
        result = self._run(vpn, "rotate", STUB_EXIT="reason=no answer\\n")
        assert result.returncode == 0, result.stderr
        assert result.stdout.count("not known: no answer") == 2
        assert "same exit" not in result.stdout

    @pytest.mark.parametrize("config", ["relay", "custom"])
    def test_one_server_leaves_nothing_to_rotate(self, vpn, config):
        if config == "relay":
            vpn.config(vpn.CONFIG + 'relays = ["pl-waw-wg-101"]\n')
        else:
            vpn.config(vpn.CONFIG.replace("mullvad", "custom")
                       + f'endpoint = "192.0.2.10:51820"\npublic_key = "{"A" * 43}="\n')
            assert "the server 192.0.2.10:51820" in self._run(vpn, "status").stdout
        result = self._run(vpn, "rotate")
        assert result.returncode == 0, result.stderr
        assert "Nothing was restarted" in result.stdout
        assert self._restarts(vpn) == []

    @pytest.mark.parametrize("owned,restarts", [(1, []), (2, ["restart vpn1"])])
    def test_one_owned_server_leaves_nothing_to_rotate(self, vpn, owned, restarts):
        names = ["pl-waw-wg-001", "pl-waw-wg-002", "pl-waw-wg-101"]
        vpn.server_list(vpn.servers, [
            {"hostname": name, "country": "Poland", "city": "Warsaw", "owned": n < owned}
            for n, name in enumerate(names)
        ])
        vpn.config(vpn.CONFIG + f"relays = {json.dumps(names)}\nowned_only = true\n")
        result = self._run(vpn, "rotate")
        assert result.returncode == 0, result.stderr
        assert ("Nothing was restarted" in result.stdout) is (not restarts)
        assert self._restarts(vpn) == restarts

    def test_two_relays_can_rotate(self, vpn):
        vpn.config(vpn.CONFIG + 'relays = ["pl-waw-wg-101", "pl-waw-wg-102"]\n')
        self._run(vpn, "rotate")
        assert self._restarts(vpn) == ["restart vpn1"]

    @pytest.mark.parametrize("why,said", [
        ("off", "is off"), ("key", "is empty"), ("container", "no VPN container"), ("held", "hold off"),
    ])
    def test_rotate_refuses_with_the_reason(self, vpn, why, said):
        env = {}
        if why == "off":
            vpn.config("")
        elif why == "key":
            vpn.secret(vpn.KEY, "")
        elif why == "container":
            env["STUB_VPN_CONTAINER"] = ""
        else:
            # No istota-egress-hold to read it with counts as held.
            (vpn.fx.stack / ".egress-hold").write_text("1\n")
            env["ISTOTA_EGRESS_HOLD_BIN"] = str(vpn.fx.root / "nowhere")
        result = self._run(vpn, "rotate", **env)
        assert result.returncode == 1, result.stdout
        assert said in result.stderr
        assert self._restarts(vpn) == []

    def test_a_tunnel_that_does_not_come_up_fails_the_rotate(self, vpn):
        result = self._run(vpn, "rotate", ISTOTA_VPN_ROTATE_WAIT="0",
                           STUB_VPN_STATE="restarting unhealthy 3", STUB_VPN_LOGS=self.LOGS)
        assert result.returncode == 1
        assert "was not up after 0 seconds" in result.stderr and "polandia" in result.stderr
        assert "xL4" not in result.stdout + result.stderr

    @pytest.mark.parametrize("args", [(), ("stop",), ("status", "now")])
    def test_anything_else_is_usage(self, vpn, args):
        assert vpn.fx.run("vpn", *args).returncode == 64

    def test_the_exit_is_asked_as_the_daemon_with_a_fixed_command(self, vpn):
        self._run(vpn, "status")
        (call,) = [c for c in vpn.fx.docker_calls() if "vpn_exit" in c]
        assert call.endswith("exec -T daemon istota-drop /app/.venv/bin/python -P -m istota.sandbox.vpn_exit")
        assert (REPO / "src" / "istota" / "sandbox" / "vpn_exit.py").is_file()


class _WatchedVpn(_VpnStack):
    """A `vpn` whose one container has a state: a start gives it `after_start`, a
    stop ends it. The state file is `path`, made by the script alone."""

    ARMS = (
        '  *" ps -q --filter "*"com.docker.compose.service=daemon "*)\n'
        '    [ -z "${STUB_DOCKER_DOWN:-}" ] || exit 1\n'
        '    echo "${STUB_DAEMON-daemon1}"; exit 0 ;;\n'
        '  *" restart vpn1 "|*" start vpn1 ") cat "$STUB_VPN/after-start" > "$STUB_VPN/now"; exit 0 ;;\n'
        '  *" stop vpn1 ") [ -z "${STUB_STOP_FAILS:-}" ] || exit 1\n'
        '    echo "exited unhealthy 0" > "$STUB_VPN/now"; exit 0 ;;\n'
        '  *" inspect "*RestartCount*) cat "$STUB_VPN/now"; exit 0 ;;\n'
        '  *" logs "*) cat "$STUB_VPN/logs" >&2; exit 0 ;;\n'
        '  *" istota.sandbox.vpn_exit --watch ")\n'
        '    echo "verdict=${STUB_VERDICT:-down}"; exit 0 ;;\n'
    )
    HEALTHY, DEAD, CRASHING = "running healthy 0", "running unhealthy 0", "restarting unhealthy 4"
    LOGS = "".join(
        f"2026-12-24T09:00:{n:02}Z INFO [wireguard] Connecting to 192.0.2.{10 + n % 3}:51820\n" for n in range(9)
    ) + "2026-12-24T09:01:00Z WARN [vpn] restarting VPN because it failed to pass the healthcheck\n"

    def __init__(self, fx: Fixture) -> None:
        super().__init__(fx)
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace('case "$args" in\n', 'case "$args" in\n' + self.ARMS, 1))
        self.container = fx.root / "vpn-container"
        self.container.mkdir()
        self.path = fx.stack / "vpn" / "state.json"
        self.path.parent.mkdir()
        self.now(self.DEAD)
        self.after_start(self.DEAD)
        self.logs(self.LOGS)
        fx.env.update(STUB_VPN=str(self.container), STUB_VPN_CONTAINER="vpn1", ISTOTA_VPN_ROTATE_WAIT="0")

    def now(self, text: str) -> None:
        (self.container / "now").write_text(text + "\n")

    def after_start(self, text: str) -> None:
        (self.container / "after-start").write_text(text + "\n")

    def logs(self, text: str) -> None:
        (self.container / "logs").write_text(text)

    def watch(self, times: int = 1, **env: str) -> str:
        """What that many runs of the timer print."""
        output = ""
        for _ in range(times):
            result = self.fx.run("vpn", "watch", **env)
            assert result.returncode == 0, result.stdout + result.stderr
            output += result.stdout + result.stderr
        return output

    def state(self) -> dict:
        """What the script wrote, which the daemon's reader has to accept."""
        from istota.sandbox.vpn_state import read_state

        written, read = json.loads(self.path.read_text()), read_state(str(self.path))
        assert read is not None, written
        for name in ("phase", "direct", "id", "since", "suspended_at", "misses", "attempts", "next_retry_at"):
            assert getattr(read, name) == written[name]
        return written

    def change(self, **fields) -> None:
        self.path.write_text(json.dumps({**self.state(), **fields}))

    def acts(self) -> list[str]:
        """What was done to the container, forgetting what came before."""
        acts = [c for c in self.fx.docker_calls() if re.fullmatch(r"(re)?start vpn1|stop vpn1", c)]
        self.fx.calls.unlink(missing_ok=True)
        return acts

    def minutes_to_retry(self) -> int:
        from datetime import datetime, timezone

        due = datetime.fromisoformat(self.state()["next_retry_at"])
        return round((due - datetime.now(timezone.utc)).total_seconds() / 60)

    def reads_direct(self) -> bool:
        from istota.sandbox.vpn_route import reads_go_direct

        return reads_go_direct(str(self.path))


@pytest.fixture
def watched(fx) -> _WatchedVpn:
    return _WatchedVpn(fx)


class TestTheVpnWatch:
    """`vpn watch`, one run a minute: when the tunnel is dead it restarts the
    container three times, then suspends the VPN and says what reads do
    (spec: vpn-failover)."""

    PAST = "2026-01-01T00:00:00Z"
    REFUSED = "2026-12-24T09:00:03Z ERROR VPN settings: the country specified is not valid: polandia\n"

    def _suspended(self, watched, **env) -> None:
        watched.watch(4, **env)
        assert watched.state()["phase"] == "suspended"
        watched.acts()

    def test_a_working_vpn_costs_no_lock_and_no_request(self, watched):
        watched.now(watched.HEALTHY)
        held = HeldLock(watched.fx.stack / ".stack.lock", "update")
        try:
            assert watched.watch() == ""
        finally:
            held.release()
        assert not any("exec" in call for call in watched.fx.docker_calls())
        assert not watched.path.exists()

    def test_a_dead_server_is_replaced_by_the_first_restart(self, watched):
        assert watched.watch() == ""
        assert (watched.state()["phase"], watched.state()["misses"]) == ("failing", 1)
        assert watched.acts() == []
        assert not watched.reads_direct()
        watched.after_start(watched.HEALTHY)
        output = watched.watch()
        assert watched.acts() == ["restart vpn1"]
        assert not watched.path.exists()
        assert len(output.splitlines()) == 1 and "WARNING" not in output
        assert watched.watch() == ""

    @pytest.mark.parametrize("extra,direct,said", [
        ("", True, "read directly"), ('when_down = "block"\n', False, "refused"),
    ])
    def test_three_failed_restarts_suspend_it(self, watched, extra, direct, said):
        from tests.support.vpn_state import state as example

        watched.config(watched.CONFIG + extra)
        output = watched.watch(3)
        assert output == "" and not watched.reads_direct()
        assert watched.acts() == ["restart vpn1"] * 2
        output = watched.watch()
        assert watched.acts() == ["restart vpn1", "stop vpn1"]
        assert output.count("WARNING") == 1
        assert "3 servers" in output and "no server connected" in output and said in output
        state = watched.state()
        assert set(state) == set(example())
        assert (state["version"], state["phase"], state["direct"]) == (1, "suspended", direct)
        assert (state["misses"], state["attempts"], state["retries"]) == (4, 3, 0)
        assert state["servers"] == ["192.0.2.10", "192.0.2.11", "192.0.2.12"]
        assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{6}", state["id"])
        assert state["since"] <= state["suspended_at"]
        assert watched.minutes_to_retry() == 5
        assert watched.reads_direct() is direct
        assert stat.S_IMODE(watched.path.stat().st_mode) == 0o644
        assert [p.name for p in watched.path.parent.iterdir()] == ["state.json"]
        # Later runs say it once and do nothing until the retry is due.
        assert watched.watch(2) == ""
        assert watched.acts() == []
        assert watched.state() == state

    @pytest.mark.parametrize("count,said", [(0, "0 servers"), (1, "1 server"), (30, "at least 20 servers")])
    def test_the_warning_counts_the_servers(self, watched, count, said):
        watched.logs("".join(f"2026-12-24T09:00:00Z INFO [wireguard] Connecting to 192.0.2.{n}:51820\n"
                             for n in range(1, count + 1)))
        assert f"({said} tried)" in watched.watch(4)

    def test_the_logs_are_read_from_the_first_miss_on(self, watched):
        watched.watch()
        since = watched.state()["since"]
        watched.watch(3)
        assert f"logs --since {since} vpn1" in watched.fx.docker_calls()

    @pytest.mark.parametrize("why", ["unknown", "up", "nonsense", "held", "lock", "no daemon"])
    @pytest.mark.parametrize("outage", [False, True])
    def test_what_says_nothing_about_the_vpn_changes_nothing(self, watched, why, outage):
        if outage:
            watched.watch(2)
        before = watched.path.read_bytes() if outage else None
        watched.acts()
        env, held = {}, None
        if why == "held":
            (watched.fx.stack / ".egress-hold").write_text("1\n")
            env["ISTOTA_EGRESS_HOLD_BIN"] = str(watched.fx.root / "nowhere")
        elif why == "lock":
            held = HeldLock(watched.fx.stack / ".stack.lock", "update")
        elif why == "no daemon":
            env["STUB_DAEMON"] = ""
        else:
            env["STUB_VERDICT"] = why
        try:
            assert watched.watch(3, **env) == ""
        finally:
            if held:
                held.release()
        assert watched.acts() == []
        assert (watched.path.read_bytes() if outage else None) == before
        assert watched.path.exists() is outage

    def test_a_retry_waits_while_the_stack_is_held(self, watched):
        self._suspended(watched)
        watched.change(next_retry_at=self.PAST)
        (watched.fx.stack / ".egress-hold").write_text("1\n")
        assert watched.watch(ISTOTA_EGRESS_HOLD_BIN=str(watched.fx.root / "nowhere")) == ""
        assert watched.acts() == [] and watched.reads_direct()

    def test_docker_not_answering_is_a_failed_run(self, watched):
        result = watched.fx.run("vpn", "watch", STUB_DOCKER_DOWN="1")
        assert result.returncode == 1 and "docker" in result.stderr

    def test_a_state_it_cannot_write_is_a_failed_run(self, watched):
        shutil.rmtree(watched.path.parent)
        result = watched.fx.run("vpn", "watch")
        assert result.returncode == 1 and "state.json" in result.stderr

    @pytest.mark.parametrize("why,said", [("key", "is empty"), ("crash", "polandia")])
    def test_settings_that_cannot_work_suspend_it_at_once(self, watched, why, said):
        if why == "key":
            watched.secret(watched.KEY, "")
        else:
            watched.now(watched.CRASHING)
            watched.logs(self.REFUSED + "2026-12-24T09:00:04Z WARN something else\n")
        output = watched.watch()
        assert output.count("WARNING") == 1 and said in output
        assert watched.reads_direct()
        assert said in watched.state()["reason"]
        assert watched.acts() == ["stop vpn1"]
        if why == "key":
            assert watched.state()["next_retry_at"] == ""
        else:
            assert watched.minutes_to_retry() == 60
        assert watched.watch(2) == "" and watched.acts() == []
        if why == "key":
            watched.secret(watched.KEY, "another")
        else:
            watched.config(watched.CONFIG.replace("Poland", "Norway"))
        watched.watch()
        assert (watched.state()["phase"], watched.state()["misses"]) == ("failing", 1)
        assert not watched.reads_direct()

    def test_an_error_that_was_not_the_settings_does_not_suspend_it_for_ever(self, watched):
        watched.now(watched.CRASHING)
        watched.after_start(watched.CRASHING)
        watched.logs("2026-12-24T09:00:03Z ERROR [wireguard] cannot allocate memory\n")
        watched.watch()
        watched.change(next_retry_at=self.PAST)
        watched.watch()
        assert {"start vpn1", "restart vpn1"} & set(watched.acts())
        assert watched.minutes_to_retry() == 60
        watched.after_start(watched.HEALTHY)
        watched.change(next_retry_at=self.PAST)
        watched.watch()
        assert not watched.path.exists() and not watched.reads_direct()

    def test_a_few_restarts_without_an_error_are_not_a_settings_failure(self, watched):
        watched.now("running unhealthy 4")
        watched.watch()
        assert watched.state()["phase"] == "failing"

    def test_a_machine_that_gets_its_device_back_is_retried(self, watched):
        self._suspend_without_tun(watched)
        assert watched.watch(ISTOTA_VPN_TUN_DEVICE="/nonexistent/tun") == ""
        assert watched.acts() == []
        watched.after_start(watched.HEALTHY)
        watched.watch()
        assert watched.acts() == ["start vpn1"] and not watched.path.exists()

    def _suspend_without_tun(self, watched):
        watched.watch(ISTOTA_VPN_TUN_DEVICE="/nonexistent/tun")
        assert "/nonexistent/tun" in watched.state()["reason"]
        watched.acts()

    def test_without_a_container_it_says_to_run_up(self, watched):
        output = watched.watch(4, STUB_VPN_CONTAINER="")
        assert output.count("WARNING") == 1 and "istota-stack up" in watched.state()["reason"]
        assert watched.acts() == [] and watched.reads_direct()
        watched.change(next_retry_at=self.PAST)
        assert watched.watch(STUB_VPN_CONTAINER="") == ""
        assert watched.minutes_to_retry() == 10
        # `up` started one.
        watched.now(watched.HEALTHY)
        watched.watch()
        assert not watched.path.exists()

    def test_the_delay_grows_to_an_hour(self, watched):
        self._suspended(watched)
        delays = [watched.minutes_to_retry()]
        for _ in range(5):
            watched.change(next_retry_at=self.PAST)
            assert watched.watch() == ""
            assert watched.acts() == ["start vpn1", "stop vpn1"]
            assert watched.reads_direct()
            delays.append(watched.minutes_to_retry())
        assert delays == [5, 10, 20, 40, 60, 60]

    def test_a_retry_restarts_a_container_an_up_has_started(self, watched):
        self._suspended(watched)
        watched.now("running starting 0")
        watched.change(next_retry_at=self.PAST)
        watched.watch()
        assert watched.acts() == ["restart vpn1", "stop vpn1"]

    @pytest.mark.parametrize("how", ["retry", "by itself"])
    def test_it_comes_back(self, watched, how):
        self._suspended(watched)
        if how == "retry":
            watched.after_start(watched.HEALTHY)
            watched.change(next_retry_at=self.PAST)
        else:
            watched.now(watched.HEALTHY)
        output = watched.watch()
        assert len(output.splitlines()) == 1 and "WARNING" not in output
        assert not watched.path.exists() and not watched.reads_direct()

    def test_a_clock_that_was_set_back_does_not_put_a_retry_off(self, watched):
        self._suspended(watched)
        watched.change(next_retry_at="2099-01-01T00:00:00Z")
        watched.watch()
        assert "start vpn1" in watched.acts()

    def test_a_run_cut_short_after_the_third_restart_still_suspends(self, watched):
        watched.watch(3)
        watched.change(attempts=3)
        watched.acts()
        assert "WARNING" in watched.watch()
        assert watched.acts() == ["stop vpn1"]

    def test_a_container_that_does_not_stop_is_suspended_all_the_same(self, watched):
        assert "did not stop" in watched.watch(4, STUB_STOP_FAILS="1")
        assert watched.reads_direct()

    @pytest.mark.parametrize("first,then", [("direct", "block"), ("block", "direct")])
    @pytest.mark.parametrize("verb", ["watch", "up"])
    def test_a_changed_when_down_reaches_a_suspension(self, watched, first, then, verb):
        """The `up` of a config apply does not leave it to the next minute."""
        watched.config(watched.CONFIG + f'when_down = "{first}"\n')
        self._suspended(watched)
        assert watched.reads_direct() is (first == "direct")
        before = watched.state()
        watched.config(watched.CONFIG + f'when_down = "{then}"\n')
        result = watched.fx.run(*(["vpn", "watch"] if verb == "watch" else ["up"]))
        assert result.returncode == 0, result.stderr
        assert watched.state() == {**before, "direct": then == "direct"}
        assert watched.reads_direct() is (then == "direct")

    def test_a_resume_on_a_config_that_cannot_be_read_changes_nothing(self, watched):
        """It said that nothing was suspended, and dropped the state."""
        self._suspended(watched)
        before = watched.state()
        watched.config("[vpn\n")
        result = watched.fx.run("vpn", "resume")
        assert result.returncode == 1 and "not suspended" not in result.stdout + result.stderr
        assert "config.toml could not be read on this machine (at line 1, column " in result.stderr
        assert watched.state() == before and watched.acts() == []

    @pytest.mark.parametrize(("change", "verb"), [
        (change, verb)
        for change in ("off", "no uses", "no sites", "no config", "country", "owned", "key", "damaged")
        for verb in ("watch", "up", "resume")
        if (change, verb) != ("no config", "resume")
    ])
    def test_no_suspension_outlives_the_settings_it_was_for(self, watched, change, verb):
        self._suspended(watched)
        if change == "off":
            watched.config(watched.CONFIG.replace("enabled = true", "enabled = false"))
        elif change == "no uses":
            watched.config(watched.CONFIG + "uses = []\n")
        elif change == "no sites":
            watched.config(watched.CONFIG.replace('["example.com"]', "[]"))
        elif change == "no config":
            watched.config("[vpn\n")
        elif change == "country":
            watched.config(watched.CONFIG.replace("Poland", "Norway"))
        elif change == "owned":
            watched.config(watched.CONFIG + "owned_only = true\n")
        elif change == "key":
            watched.secret(watched.KEY, "another")
        else:
            watched.path.write_text(watched.path.read_text()[:-4])
        result = watched.fx.run(*{"watch": ("vpn", "watch"), "up": ("up",), "resume": ("vpn", "resume")}[verb])
        assert result.returncode == 0, result.stderr
        assert not watched.reads_direct()
        if watched.path.exists():
            assert verb == "watch" and watched.state()["misses"] == 1
            assert change in ("country", "owned", "key", "damaged")

    def test_turned_off_during_a_long_update_it_is_cleared_at_once(self, watched):
        self._suspended(watched)
        watched.config("")
        held = HeldLock(watched.fx.stack / ".stack.lock", "update")
        try:
            assert watched.watch() == ""
        finally:
            held.release()
        assert not watched.path.exists() and watched.fx.docker_calls() == []

    @pytest.mark.parametrize("change", [
        'uses = ["feeds"]\n', 'direct_hosts = ["cdn.example.com"]\n',
        'exits = { malmo = ["se-mma-wg-101"] }\n', 'host_exits = { pl = "default" }\n',
        'exits = { malmo = { country = "Sweden", city = "Malmö" } }\n',
    ])
    def test_what_the_vpn_is_for_is_not_a_setting_of_the_tunnel(self, watched, change):
        self._suspended(watched)
        before = watched.state()
        watched.config(watched.CONFIG + change)
        watched.watch()
        assert watched.state() == before

    @pytest.mark.parametrize("extra,digest", [
        ("", "4938d86043b0fbf11ecffb4f122f8fb4814a2ec2736c3b3a4157edc166fc89b1"),
        ('cities = ["Warsaw"]\nrelays = ["pl-waw-wg-101"]\nexits = { malmo = ["se-mma-wg-101"] }\n'
         'host_exits = { pl = "malmo" }\n', "609fa7a7309f612ded4fda655db9e6543317ced449ab961db7c33f99d45a2471"),
        ("owned_only = false\n", "4938d86043b0fbf11ecffb4f122f8fb4814a2ec2736c3b3a4157edc166fc89b1"),
    ])
    def test_a_suspension_lives_through_the_update_that_added_owned_only(self, watched, extra, digest):
        """The digests of the release before it: another one here drops the outage it was
        recorded with, and reads wait for a dead tunnel again."""
        watched.config(watched.CONFIG + extra)
        os.utime(watched.fx.stack / "secrets" / watched.KEY, ns=(0, 1_700_000_000_000_000_000))
        assert _source(watched.fx, 'vpn_state settings "$(vpn_settings)"').stdout.strip() == digest

    EXITS = 'exits = { malmo = { country = "Sweden", city = "Malmö" } }\n'

    @pytest.fixture
    def listed(self, watched):
        """A VPN that works, with a named exit and a list two days old."""
        watched.config(watched.CONFIG + self.EXITS)
        watched.now(watched.HEALTHY)
        watched.server_list(watched.servers, ["se-mma-wg-001"], age=2 * 86400)
        result = _source(watched.fx, 'vpn_publish_relays "$(vpn_settings)"')
        assert (result.returncode, result.stdout + result.stderr) == (0, "")
        assert watched.published()
        fetched = watched.server_list(watched.fx.stack / "fetched.json", ["se-mma-wg-001", "se-mma-wg-002"])
        watched.fx.env["STUB_SERVERS"] = str(fetched)
        watched.tried = watched.servers.parent / ".tried"
        return watched

    def test_a_list_that_is_a_day_old_is_fetched_and_the_vpn_left_alone(self, listed):
        assert listed.watch() == ""
        assert len(listed.updates()) == 1
        assert [relay.name for relay in listed.published().relays] == ["se-mma-wg-001", "se-mma-wg-002"]
        assert listed.acts() == [] and not listed.path.exists()
        assert listed.watch(2) == "" and listed.updates() == []

    def test_a_failed_fetch_is_tried_again_after_an_hour(self, listed):
        output = listed.watch(3, STUB_UPDATE_FAILS="1", STUB_SERVERS="")
        assert output.count("WARNING") == 1 and len(listed.updates()) == 1
        assert len(listed.published().relays) == 1
        an_hour_ago = time.time() - 3601
        os.utime(listed.tried, (an_hour_ago, an_hour_ago))
        assert listed.watch() == "" and len(listed.updates()) == 2
        assert len(listed.published().relays) == 2

    def test_an_attempt_from_a_clock_that_was_set_back_does_not_put_a_fetch_off(self, listed):
        listed.tried.touch()
        os.utime(listed.tried, (time.time() + 86400,) * 2)
        listed.watch()
        assert len(listed.updates()) == 1

    def test_a_list_that_was_never_published_costs_no_request_when_it_is_fresh(self, listed):
        listed.server_list(listed.servers, ["se-mma-wg-001"], age=3600)
        listed.relays.unlink()
        assert listed.watch() == ""
        assert listed.published() and listed.updates() == []

    @pytest.mark.parametrize("why", ["written lists", "no exits", "another provider", "no directory"])
    def test_with_nothing_to_fetch_a_working_vpn_costs_no_lock_and_no_container(self, listed, why):
        if why == "written lists":
            listed.config(listed.CONFIG + 'exits = { malmo = ["se-mma-wg-001"] }\n')
            os.utime(listed.relays, (time.time() - 80000,) * 2)
        elif why == "no exits":
            listed.config(listed.CONFIG + 'host_exits = { pl = "default" }\n')
        elif why == "another provider":
            listed.config(listed.CONFIG.replace("mullvad", "nordvpn") + self.EXITS)
        else:
            shutil.rmtree(listed.relays.parent)
        # A lock that was asked for has the watch's name in its file.
        (listed.fx.stack / ".stack.lock").unlink(missing_ok=True)
        assert listed.watch() == ""
        assert not (listed.fx.stack / ".stack.lock").exists() and not listed.tried.exists()
        assert not any(call.startswith("run ") or "exec" in call for call in listed.fx.docker_calls())

    @pytest.mark.parametrize("why", ["held", "lock", "no daemon", "failing", "suspended"])
    def test_what_puts_a_fetch_off(self, listed, why):
        env, held = {}, None
        if why == "held":
            (listed.fx.stack / ".egress-hold").write_text("1\n")
            env["ISTOTA_EGRESS_HOLD_BIN"] = str(listed.fx.root / "nowhere")
        elif why == "lock":
            held = HeldLock(listed.fx.stack / ".stack.lock", "update")
        elif why == "no daemon":
            env["STUB_DAEMON"] = ""
        else:
            listed.now(listed.DEAD)
        try:
            listed.watch(1 if why == "failing" else 5, **env)
        finally:
            if held:
                held.release()
        if why in ("failing", "suspended"):
            assert listed.state()["phase"] == why
        assert listed.updates() == [] and not listed.tried.exists()
        if why == "lock":
            listed.watch()
            assert len(listed.updates()) == 1

    def test_a_fetch_follows_an_outage_that_is_over(self, listed):
        listed.now(listed.DEAD)
        listed.watch()
        listed.now(listed.HEALTHY)
        assert "the VPN is up" in listed.watch()
        assert len(listed.updates()) == 1

    def test_without_a_place_to_note_the_attempt_nothing_is_fetched(self, listed):
        """Or a full disk would ask the provider every minute."""
        shutil.rmtree(listed.servers.parent)
        listed.servers.parent.write_text("")
        output = listed.watch()
        assert len(output.splitlines()) == 1 and "WARNING" in output
        assert listed.updates() == []

    @pytest.mark.parametrize("log", [
        "ERROR wireguard: SENTINEL-KEY is refused", "ERROR settings: Private key: xL4...ps=",
        "ERROR \\033[31mred\\u202e " + "x" * 2000,
    ])
    def test_no_key_and_nothing_unprintable_is_in_the_state(self, watched, log):
        watched.secret(watched.KEY, "SENTINEL-KEY\n")
        watched.now(watched.CRASHING)
        watched.logs(f"2026-12-24T09:00:03Z {log}\n".encode().decode("unicode_escape"))
        output = watched.watch()
        text = watched.path.read_text()
        assert "SENTINEL" not in text + output and "xL4" not in text + output
        reason = watched.state()["reason"]
        assert reason.isprintable() and 0 < len(reason) <= 300
        assert watched.reads_direct()

    def test_at_most_twenty_servers_are_kept(self, watched):
        watched.logs("".join(
            f"2026-12-24T09:00:00Z INFO [wireguard] Connecting to 192.0.2.{n}:51820\n" for n in range(1, 60)
        ) + "2026-12-24T09:00:00Z INFO [wireguard] Connecting to 999.0.2.1:51820\n"
            "2026-12-24T09:00:00Z INFO [wireguard] Connecting to example.com:51820\n")
        self._suspended(watched)
        assert watched.state()["servers"] == [f"192.0.2.{n}" for n in range(1, 21)]

    @pytest.mark.parametrize("verb", ["setup --web", "config-apply"])
    def test_a_verb_that_never_waits_waits_for_the_watch(self, fx, tmp_path, verb):
        """Nobody started the watch, so nobody can be told to run this again later."""
        held = HeldLock(fx.stack / ".stack.lock", "vpn watch")
        try:
            run = subprocess.Popen(
                ["bash", str(SCRIPT), *verb.split()], text=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env={**fx.env, "ISTOTA_CONFIG_APPLY_RUN_DIR": str(tmp_path)},
            )
            first = run.stdout.readline()
        finally:
            held.release()
        rest, _ = run.communicate(timeout=60)
        assert "waiting for `istota-stack vpn watch`" in first
        assert "run this again once" not in rest and "still holds" not in rest

    def test_a_verb_that_never_waits_gives_way_to_what_follows_the_watch(self, fx):
        lock = fx.stack / ".stack.lock"
        held = HeldLock(lock, "vpn watch")
        try:
            run = subprocess.Popen(
                ["bash", str(SCRIPT), "setup", "--web"], text=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=fx.env,
            )
            assert "waiting for `istota-stack vpn watch`" in run.stdout.readline()
            # An update that was in line has the lock now.
            lock.write_text("update\n")
            rest, _ = run.communicate(timeout=30)
        finally:
            held.release()
        assert run.returncode != 0 and "istota-stack update" in rest


class TestVpnResume:
    """`vpn resume` retries a suspension at once, and `vpn rotate` gives way to it."""

    @pytest.fixture
    def suspended(self, watched):
        watched.watch(4)
        watched.change(retries=3)
        watched.acts()
        return watched

    def test_it_brings_the_vpn_back(self, suspended):
        suspended.after_start(suspended.HEALTHY)
        result = suspended.fx.run("vpn", "resume")
        assert result.returncode == 0, result.stderr
        assert suspended.acts() == ["start vpn1"]
        assert not suspended.path.exists()

    def test_a_try_brings_an_old_server_list_up_to_date(self, suspended):
        suspended.server_list(suspended.servers, ["pl-waw-wg-101"], age=2 * 86400)
        suspended.after_start(suspended.HEALTHY)
        suspended.fx.calls.unlink(missing_ok=True)
        suspended.fx.run("vpn", "resume")
        calls = suspended.fx.docker_calls()
        (update,) = [c for c in calls if " update -enduser " in c]
        assert calls.index(update) < calls.index("start vpn1")

    def test_one_that_came_back_by_itself_is_not_restarted(self, suspended):
        suspended.now(suspended.HEALTHY)
        assert suspended.fx.run("vpn", "resume").returncode == 0
        assert suspended.acts() == [] and not suspended.path.exists()

    def test_one_that_stays_down_stays_suspended(self, suspended):
        before = suspended.state()
        result = suspended.fx.run("vpn", "resume")
        assert result.returncode == 1
        assert "failed to pass the healthcheck" in result.stderr
        assert suspended.acts() == ["start vpn1", "stop vpn1"]
        assert suspended.minutes_to_retry() == 5
        assert suspended.state() == {**before, "retries": 0, "next_retry_at": suspended.state()["next_retry_at"]}

    def test_settings_that_still_cannot_work_are_named(self, watched):
        watched.secret(watched.KEY, "")
        watched.watch()
        watched.acts()
        before = watched.state()
        result = watched.fx.run("vpn", "resume")
        assert result.returncode == 1 and "is empty" in result.stderr
        assert watched.acts() == [] and watched.state() == before

    def test_refused_settings_are_tried_once_an_hour(self, watched):
        watched.now(watched.CRASHING)
        watched.after_start(watched.CRASHING)
        watched.logs(TestTheVpnWatch.REFUSED)
        watched.watch()
        result = watched.fx.run("vpn", "resume")
        assert result.returncode == 1 and "polandia" in result.stderr
        assert watched.minutes_to_retry() == 60

    def test_with_nothing_suspended_it_does_nothing(self, watched):
        for runs in (0, 1):
            watched.watch(runs)
            result = watched.fx.run("vpn", "resume")
            assert result.returncode == 0 and "not suspended" in result.stdout
        assert watched.acts() == []
        assert watched.state()["misses"] == 1

    @pytest.mark.parametrize("why,said", [("held", "hold off"), ("container", "istota-stack up"), ("lock", "update")])
    def test_what_it_cannot_do_changes_nothing(self, suspended, why, said):
        before, env, held = suspended.state(), {}, None
        if why == "held":
            (suspended.fx.stack / ".egress-hold").write_text("1\n")
            env["ISTOTA_EGRESS_HOLD_BIN"] = str(suspended.fx.root / "nowhere")
        elif why == "container":
            env["STUB_VPN_CONTAINER"] = ""
        else:
            env["ISTOTA_STACK_LOCK_WAIT"] = "0"
            held = HeldLock(suspended.fx.stack / ".stack.lock", "update")
        try:
            result = suspended.fx.run("vpn", "resume", **env)
        finally:
            if held:
                held.release()
        assert result.returncode == 1 and said in result.stderr
        assert suspended.acts() == [] and suspended.state() == before

    def test_rotate_names_it(self, suspended):
        result = suspended.fx.run("vpn", "rotate")
        assert result.returncode == 1 and "istota-stack vpn resume" in result.stderr
        assert suspended.acts() == []

    def test_a_first_miss_does_not_stop_a_rotate(self, watched):
        watched.watch()
        watched.after_start(watched.HEALTHY)
        assert watched.fx.run("vpn", "rotate").returncode == 0
        assert watched.acts() == ["restart vpn1"]

    @pytest.mark.parametrize("extra,if_it_fails,state", [
        ("", "fail open", "read directly"), ('when_down = "block"\n', "fail closed", "refused"),
    ])
    def test_status_says_it(self, watched, extra, if_it_fails, state):
        watched.config(watched.CONFIG + extra)

        def line(label):
            shown = watched.fx.run("vpn", "status").stdout.splitlines()
            return next((entry for entry in shown if entry.startswith(label)), "")

        assert if_it_fails in line("if it fails:")
        assert line("state:") == ""
        watched.watch()
        assert "1 failed check" in line("state:")
        watched.watch(3)
        shown = line("state:")
        assert "suspended since" in shown and "no server connected" in shown and state in shown
        assert watched.state()["next_retry_at"] in shown and "vpn resume" in shown


class TestTheVpnOverlay:
    """`[vpn]` adds one container, and only where it can start. Nothing about it
    may stop the rest of the stack, and its hosts are passed on either way: a
    listed host that cannot use the VPN fails instead of going out directly."""

    LEFT_OUT = "[vpn] is enabled and does not start"

    def test_an_enabled_vpn_is_started(self, vpn):
        result, call, env = vpn.up()
        assert f"-f {vpn.fx.src}/docker/{vpn.OVERLAY}" in call
        assert self.LEFT_OUT not in result.stdout + result.stderr
        assert env["VPN_HOSTS"] == "example.com"
        assert env["ISTOTA_VPN_ADDR"] == "172.29.0.3"
        assert not any(" pull " in c for c in vpn.fx.docker_calls())

    def test_a_vpn_container_that_cannot_start_does_not_cost_the_stack(self, vpn):
        stub = Path(vpn.fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            '  *" compose "*" up -d "*) ',
            '  *"docker-compose.vpn.yml"*" up -d "*) echo "Address already in use" >&2; exit 1 ;;\n'
            '  *" compose "*" up -d "*) ', 1,
        ))
        result = vpn.fx.run("up")
        assert result.returncode == 0, result.stderr
        assert "did not start with the VPN" in result.stdout + result.stderr
        ups = [call for call in vpn.fx.docker_calls() if " up -d " in f"{call} "]
        assert [vpn.OVERLAY in call for call in ups] == [True, False]

    def test_a_stack_that_cannot_start_at_all_still_fails(self, vpn):
        stub = Path(vpn.fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            '  *" compose "*" up -d "*) ', '  *" compose "*" up -d "*) exit 7 ;;\n  *" never "*) ', 1,
        ))
        assert vpn.fx.run("up").returncode == 7

    @pytest.mark.parametrize("config", ["", "[vpn]\nenabled = false\n", '[vpn]\nenabled = "true"\n'])
    def test_off_adds_nothing_and_says_nothing(self, vpn, config):
        vpn.config(config + 'hosts = ["example.com"]\n' if config else "")
        result, call, env = vpn.up(STUB_MISSING_IMAGES=vpn.image())
        assert vpn.OVERLAY not in call
        assert "vpn" not in (result.stdout + result.stderr).lower()
        assert env["VPN_HOSTS"] == ""
        assert not any("pull" in c for c in vpn.fx.docker_calls())

    @pytest.mark.parametrize("missing,reason", [
        ("provider", "provider is not set"),
        ("address", "address is not one IPv4 address"),
        ("exit", "countries has no valid entry"),
        ("key", "istota_vpn_wireguard_private_key is empty"),
        ("key file", "istota_vpn_wireguard_private_key is empty"),
        ("overlay", "this release has no VPN service"),
        ("network", "this release has no VPN service"),
        ("tun", "this machine has no"),
        ("image", "could not be pulled (no such host)"),
    ])
    def test_what_it_needs(self, vpn, missing, reason):
        env = {}
        if missing == "provider":
            vpn.config(vpn.CONFIG.replace('"mullvad"', '""'))
        elif missing == "address":
            vpn.config(vpn.CONFIG.replace("10.64.0.2/32", "vpn.example.com"))
        elif missing == "exit":
            vpn.config(vpn.CONFIG.replace("Poland", "Pol4nd"))
        elif missing == "key":
            vpn.secret(vpn.KEY, "")
        elif missing == "key file":
            (vpn.fx.stack / "secrets" / vpn.KEY).unlink()
        elif missing == "overlay":
            (vpn.fx.src / "docker" / vpn.OVERLAY).unlink()
        elif missing == "network":
            (vpn.fx.src / "docker" / "docker-compose.browser-network.yml").unlink()
        elif missing == "tun":
            env["ISTOTA_VPN_TUN_DEVICE"] = "/nonexistent/tun"
        elif missing == "image":
            env = {"STUB_MISSING_IMAGES": vpn.image(), "STUB_PULL_FAILS": "1"}
        result, call, seen = vpn.up(**env)
        output = result.stdout + result.stderr
        assert vpn.OVERLAY not in call
        assert output.count(self.LEFT_OUT) == 1, output
        assert reason in output
        assert seen["VPN_HOSTS"] == "example.com"

    def test_gluetuns_control_server_takes_nothing_but_a_version_request(self):
        """Its proxy connects to its own loopback, so the browser's container can ask it."""
        import tomllib

        import yaml

        doc = yaml.safe_load((REPO / "docker" / _VpnStack.OVERLAY).read_text())
        mounted = {c["target"]: c["source"] for c in doc["services"]["vpn"]["configs"]}
        roles = tomllib.loads(doc["configs"][mounted["/gluetun/auth/config.toml"]]["content"])["roles"]
        assert [role["routes"] for role in roles] == [["GET /v1/version"]]

    def test_the_guide_lists_the_servers_of_the_version_that_runs(self, vpn):
        guide = (REPO / "docs/how-to/operate/send-web-reads-through-a-vpn.md").read_text()
        assert f"{vpn.image().split('@')[0]} format-servers" in guide

    def test_the_image_is_pulled_before_the_up_when_it_is_missing(self, vpn):
        _result, call, _env = vpn.up(STUB_MISSING_IMAGES=vpn.image())
        assert vpn.OVERLAY in call
        calls = vpn.fx.docker_calls()
        pull = calls.index(f"pull --quiet {vpn.image()}")
        assert pull < calls.index(call)

    def test_a_vpn_that_cannot_start_pulls_nothing(self, vpn):
        vpn.secret(vpn.KEY, "")
        vpn.up(STUB_MISSING_IMAGES=vpn.image())
        assert not any("pull" in c for c in vpn.fx.docker_calls())

    def test_the_service_that_was_just_started_is_not_removed(self, vpn):
        """`stack_up` removes containers its service list does not name, so the list
        and the `up` have to agree on the VPN."""
        container = "abc123 vpn\\n"
        vpn.up(STUB_PROJECT_CONTAINERS=container)
        assert "rm -f abc123" not in vpn.fx.docker_calls()
        vpn.config("")
        vpn.up(STUB_PROJECT_CONTAINERS=container)
        assert "rm -f abc123" in vpn.fx.docker_calls()

    def test_named_provider_variables(self, vpn):
        vpn.config(
            vpn.CONFIG + 'cities = ["Warsaw", "Łódź"]\nendpoint = "192.0.2.10:51820"\n'
            f'public_key = "{"A" * 43}="\n'
        )
        _result, _call, env = vpn.up(LC_ALL="C")
        assert env["ISTOTA_VPN_PROVIDER"] == "mullvad"
        assert env["ISTOTA_VPN_ADDRESS"] == "10.64.0.2/32"
        assert env["ISTOTA_VPN_COUNTRIES"] == "Poland"
        assert env["ISTOTA_VPN_CITIES"] == "Warsaw,Łódź"
        assert env["ISTOTA_VPN_RELAYS"] == ""
        # An endpoint would pin a named provider to one server.
        assert env["ISTOTA_VPN_ENDPOINT_IP"] == env["ISTOTA_VPN_ENDPOINT_PORT"] == env["ISTOTA_VPN_PUBLIC_KEY"] == ""

    def test_relays_leave_out_countries_and_cities(self, vpn):
        vpn.config(vpn.CONFIG + 'cities = ["Warsaw"]\nrelays = ["pl-waw-wg-101", "pl-waw-wg-102"]\n')
        _result, _call, env = vpn.up()
        assert env["ISTOTA_VPN_RELAYS"] == "pl-waw-wg-101,pl-waw-wg-102"
        assert env["ISTOTA_VPN_COUNTRIES"] == env["ISTOTA_VPN_CITIES"] == ""

    def test_custom_variables(self, vpn):
        key = "A" * 43 + "="
        vpn.config(vpn.CONFIG.replace("mullvad", "custom") + f'endpoint = "192.0.2.10:51820"\npublic_key = "{key}"\n')
        _result, call, env = vpn.up()
        assert vpn.OVERLAY in call
        assert env["ISTOTA_VPN_ENDPOINT_IP"] == "192.0.2.10"
        assert env["ISTOTA_VPN_ENDPOINT_PORT"] == "51820"
        assert env["ISTOTA_VPN_PUBLIC_KEY"] == key
        assert env["ISTOTA_VPN_COUNTRIES"] == ""

    def test_the_preshared_key(self, vpn):
        _result, _call, env = vpn.up()
        assert (env["ISTOTA_VPN_KEY_SET"], env["ISTOTA_VPN_PRESHARED_KEY_SET"]) == ("1", "0")
        assert env["ISTOTA_VPN_PRESHARED_KEY_FILE"] == ""

        vpn.config(vpn.CONFIG.replace("mullvad", "airvpn"))
        result, call, _env = vpn.up()
        assert vpn.OVERLAY not in call
        assert vpn.PRESHARED in result.stdout + result.stderr

        vpn.secret(vpn.PRESHARED, "stub-preshared")
        _result, call, env = vpn.up()
        assert vpn.OVERLAY in call
        assert env["ISTOTA_VPN_PRESHARED_KEY_SET"] == "1"
        assert env["ISTOTA_VPN_PRESHARED_KEY_FILE"] == f"/run/secrets/{vpn.PRESHARED}"

    def test_a_link_in_place_of_the_key_is_no_key(self, vpn, tmp_path):
        """uid 10001 owns the directory, and the vpn container's root would read
        whatever it points at."""
        target = tmp_path / "elsewhere"
        target.write_text("planted")
        path = vpn.fx.stack / "secrets" / vpn.KEY
        path.unlink()
        path.symlink_to(target)
        result = _source(vpn.fx, 'vpn_left_out "$(vpn_settings)"')
        assert "is empty" in result.stdout
        script = 'docker() { echo "keyset=${ISTOTA_VPN_KEY_SET:-}"; }; compose ps'
        assert _source(vpn.fx, script).stdout.strip() == "keyset=0"

    def test_no_key_is_on_an_argv_or_in_the_environment(self, vpn):
        vpn.secret(vpn.KEY, "SENTINEL-KEY")
        vpn.secret(vpn.PRESHARED, "SENTINEL-PSK")
        result, _call, env = vpn.up()
        assert "SENTINEL" not in result.stdout + result.stderr + vpn.fx.calls.read_text() + str(env)

    def test_the_browser_gets_the_exits(self, vpn):
        _result, _call, before = vpn.up()
        assert before["VPN_EXITS"] == ""
        vpn.config(vpn.CONFIG + 'exits = { malmo = ["se-mma-wg-101"] }\nhost_exits = { "*.pl" = "malmo" }\n')
        _result, _call, env = vpn.up()
        assert env["VPN_EXITS"] == '{"exits":{"malmo":["se-mma-wg-101"]},"hosts":{"pl":"malmo"},"owned_only":false}'
        changed = {name for name in env if name.startswith(("VPN_", "ISTOTA_VPN_")) and env[name] != before.get(name)}
        assert changed == {"VPN_EXITS", "VPN_HOSTS"}

    def test_the_browser_gets_a_place_and_owned_only(self, vpn):
        vpn.config(vpn.CONFIG + 'owned_only = true\nexits = { malmo = { country = "Sweden", city = "Malmö" } }\n')
        _result, _call, env = vpn.up(LC_ALL="C")
        assert json.loads(env["VPN_EXITS"]) == {
            "exits": {"malmo": {"country": "Sweden", "city": "Malmö"}}, "hosts": {}, "owned_only": True,
        }

    @pytest.mark.parametrize("extra,passed", [("", ""), ("owned_only = false\n", ""), ("owned_only = true\n", "on")])
    def test_gluetun_is_told_owned_only(self, vpn, extra, passed):
        """gluetun v3.41.3 reads an empty value as off, and "on" as owned servers only."""
        import yaml

        vpn.config(vpn.CONFIG + extra)
        _result, _call, env = vpn.up()
        assert env["ISTOTA_VPN_OWNED_ONLY"] == passed
        service = yaml.safe_load((REPO / "docker" / vpn.OVERLAY).read_text())["services"]["vpn"]
        assert service["environment"]["OWNED_ONLY"] == "${ISTOTA_VPN_OWNED_ONLY:-}"

    def test_owned_only_with_another_provider_leaves_the_vpn_out(self, vpn):
        vpn.config(vpn.CONFIG.replace("mullvad", "nordvpn") + "owned_only = true\n")
        result, call, env = vpn.up()
        assert vpn.OVERLAY not in call and "owned_only needs provider mullvad" in result.stdout + result.stderr
        assert env["ISTOTA_VPN_OWNED_ONLY"] == "" and env["VPN_HOSTS"] == "example.com"

    def test_a_key_pasted_into_a_wrong_field_is_not_printed(self, vpn):
        vpn.config(vpn.CONFIG.replace("mullvad", "SENTINEL").replace("10.64.0.2/32", "SENTINEL"))
        result, _call, env = vpn.up()
        assert "SENTINEL" not in result.stdout + result.stderr + str(env)

    def test_dot_env_supplies_none_of_the_variables(self, vpn):
        """compose reads .env too, and the environment outranks it only when set."""
        import yaml

        text = "".join((REPO / "docker" / n).read_text() for n in (vpn.OVERLAY, "docker-compose.yml"))
        names = set(re.findall(r"\$\{((?:ISTOTA_)?VPN_[A-Z_]+)", text))
        assert len(names) == 16, sorted(names)
        for config in ("", vpn.CONFIG):
            vpn.config(config)
            _result, _call, env = vpn.up()
            assert names <= set(env), sorted(names - set(env))
        doc = yaml.safe_load((REPO / "docker" / vpn.OVERLAY).read_text())
        assert doc["services"]["vpn"]["networks"]["browser"]["ipv4_address"] == "${ISTOTA_VPN_ADDR:?}"

    @pytest.mark.parametrize("verb", ["run --rm --no-deps daemon true", "down", "ps", "stop"])
    def test_other_verbs_take_the_stack_as_it_is(self, vpn, verb):
        """`down` has to see a vpn container to stop it, whatever the config says by
        then, and no other verb pulls or adds one."""
        without = self._compose(vpn, verb, STUB_MISSING_IMAGES=vpn.image())
        assert vpn.OVERLAY not in without
        vpn.config("")
        running = self._compose(vpn, verb, STUB_VPN_CONTAINER="abc123")
        assert vpn.OVERLAY in running
        assert not any("pull" in call for call in vpn.fx.docker_calls())

    def _compose(self, vpn, verb, **env) -> str:
        """The one `docker compose` call that `compose <verb>` makes."""
        vpn.fx.calls.unlink(missing_ok=True)
        result = _source(vpn.fx, f"compose {verb}", **env)
        assert result.returncode == 0, result.stderr
        calls = [call for call in vpn.fx.docker_calls() if f" {verb} " in f"{call} "]
        assert len(calls) == 1, vpn.fx.docker_calls()
        return calls[0]

    def test_a_hand_run_compose_up_asks_the_same_question(self, vpn):
        assert vpn.OVERLAY in self._compose(vpn, "up -d")
        assert vpn.OVERLAY not in self._compose(vpn, "up -d", STUB_MISSING_IMAGES=vpn.image())
        vpn.config("")
        assert vpn.OVERLAY not in self._compose(vpn, "up -d", STUB_VPN_CONTAINER="abc123")

    def test_an_older_checkout_never_names_the_file(self, vpn):
        (vpn.fx.src / "docker" / vpn.OVERLAY).unlink()
        for verb in ("up -d", "down"):
            result = _source(vpn.fx, f'WITH_VPN=1; docker() {{ echo "docker $*"; }}; compose {verb}')
            assert result.returncode == 0, result.stderr
            assert vpn.OVERLAY not in result.stdout

    def test_leaving_the_pinned_network_takes_the_container_off_it(self, fx):
        """An older checkout has neither overlay, so its `stop` misses the vpn
        container, and Docker removes no network with a running container on it."""
        result = _source(fx, (
            'exec 3>&1; docker() { echo "docker $*" >&3; '
            'case "$*" in *IPRange*) echo 172.29.0.128/25 ;; *service=vpn*) echo abc123 ;; esac; }; '
            'compose() { :; }; release_pinned_browser_network'
        ))
        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines.index("docker rm -f abc123") < lines.index("docker network rm istota_browser")

    def test_it_is_not_an_image_this_stack_builds(self, vpn):
        result = _source(vpn.fx, "build_services", STUB_VPN_CONTAINER="abc123")
        assert result.stdout.split() == ["daemon"]

    def test_the_two_keys_are_mounted_on_the_vpn_alone(self):
        import yaml

        from istota.setup_wizard import VPN_SECRETS

        docker = REPO / "docker"
        overlay = yaml.safe_load((docker / _VpnStack.OVERLAY).read_text())
        assert list(overlay["services"]) == ["vpn"]
        assert set(overlay["services"]["vpn"]["secrets"]) == set(VPN_SECRETS)
        assert set(VPN_SECRETS) == {_VpnStack.KEY, _VpnStack.PRESHARED}
        for name, service in yaml.safe_load((docker / "docker-compose.yml").read_text())["services"].items():
            assert not set(service.get("secrets", [])) & set(VPN_SECRETS), name

    def test_the_service(self):
        import yaml

        from istota.sandbox.vpn_route import VPN_PROXY

        docker = REPO / "docker"
        service = yaml.safe_load((docker / _VpnStack.OVERLAY).read_text())["services"]["vpn"]
        assert VPN_PROXY == ("vpn", 8888)
        assert re.fullmatch(r"qmcgaw/gluetun:v[0-9.]+@sha256:[0-9a-f]{64}", service["image"])
        # An `up` that pulled would fail offline, with the whole stack.
        assert service["pull_policy"] == "never"
        assert "ports" not in service
        assert service["cap_add"] == ["NET_ADMIN"]
        # Its root reads the 0400 files of uid 10001 with DAC_OVERRIDE.
        assert "cap_drop" not in service
        base = yaml.safe_load((docker / "docker-compose.yml").read_text())
        assert service["logging"] == base["services"]["daemon"]["logging"]
        assert base["services"]["browser"]["environment"]["VPN_HOSTS"] == "${VPN_HOSTS:-}"
        assert base["services"]["browser"]["environment"]["VPN_EXITS"] == "${VPN_EXITS:-}"


class TestTheVpnServerList:
    """gluetun knows only the servers its release was built with, and leaves out a
    relay it does not know. `up` has its updater write a newer list first."""

    OWNED = ["pl-waw-wg-001", "pl-waw-wg-002"]

    @pytest.fixture
    def listed(self, vpn):
        vpn.servers.unlink()
        vpn.servers.parent.rmdir()
        vpn.config(vpn.CONFIG + f"relays = {json.dumps(self.OWNED)}\n")
        return vpn

    def fetched(self, vpn, names, **kwargs) -> str:
        """The file the updater leaves, for STUB_SERVERS."""
        return str(vpn.server_list(vpn.fx.stack / "fetched.json", names, **kwargs))

    def updates(self, vpn) -> list[str]:
        return vpn.updates()

    def test_a_missing_list_is_fetched_before_the_up(self, listed):
        fetched = self.fetched(listed, self.OWNED)
        result, call, env = listed.up(STUB_SERVERS=fetched)
        assert listed.servers.read_text() == Path(fetched).read_text()
        assert listed.servers.stat().st_mode & 0o777 == 0o644
        assert [p.name for p in listed.servers.parent.iterdir()] == ["servers.json"]
        assert env["ISTOTA_VPN_SERVERS_DIR"] == str(listed.servers.parent)
        (update,) = self.updates(listed)
        assert listed.image() in update and update.endswith("-providers mullvad -minratio 0.5")
        # It talks to the provider's site, so it gets no key and no capability.
        assert "secret" not in update and "--cap-drop ALL" in update
        calls = listed.fx.docker_calls()
        assert calls.index(update) < calls.index(call)
        assert "WARNING" not in result.stdout + result.stderr

    @pytest.mark.parametrize("names,age,fetches", [
        (["pl-waw-wg-001", "pl-waw-wg-002"], 3600, 0),
        (["pl-waw-wg-001", "pl-waw-wg-002"], 2 * 86400, 1),
        (["pl-waw-wg-001"], 3600, 1),
        (["pl-waw-wg-001", "pl-waw-wg-002"], -3600, 1),
    ])
    def test_it_is_fetched_again_when_old_or_short_of_a_relay(self, listed, names, age, fetches):
        listed.server_list(listed.servers, names, age=age)
        listed.up(STUB_SERVERS=self.fetched(listed, self.OWNED))
        assert len(self.updates(listed)) == fetches

    @pytest.mark.parametrize("env", [{"STUB_UPDATE_FAILS": "1"}, {}], ids=["fails", "leaves nothing"])
    def test_a_failed_fetch_keeps_the_old_list_and_starts_the_vpn(self, listed, env):
        listed.server_list(listed.servers, self.OWNED, age=2 * 86400)
        before = listed.servers.read_text()
        result, call, _env = listed.up(**env)
        output = result.stdout + result.stderr
        assert "mullvad's server list could not be updated" in output
        assert ("not enough servers found" in output) == bool(env)
        assert listed.servers.read_text() == before
        assert [p.name for p in listed.servers.parent.iterdir()] == ["servers.json"]
        assert listed.OVERLAY in call

    def test_a_list_of_another_provider_is_not_taken(self, listed):
        listed.up(STUB_SERVERS=self.fetched(listed, self.OWNED, provider="ivpn"))
        assert not listed.servers.exists()

    def test_a_relay_the_provider_does_not_have_is_named(self, listed):
        fetched = self.fetched(listed, ["pl-waw-wg-001"])
        result, _call, _env = listed.up(STUB_SERVERS=fetched)
        warning = "mullvad has no server pl-waw-wg-002"
        assert warning in result.stdout + result.stderr
        assert "leaves from the others" in result.stdout + result.stderr
        assert warning in listed.fx.run("vpn", "status").stdout

    def test_no_relay_the_provider_has(self, listed):
        fetched = self.fetched(listed, ["se-mma-wg-001"])
        result, _call, _env = listed.up(STUB_SERVERS=fetched)
        assert "none of the relays" in result.stdout + result.stderr

    @pytest.mark.parametrize("provider", ["custom", "protonvpn"])
    def test_a_provider_whose_list_cannot_be_fetched(self, vpn, provider):
        """`custom` has none, and Proton's needs the account's password."""
        vpn.config(vpn.CONFIG.replace("mullvad", provider)
                   + f'endpoint = "192.0.2.10:51820"\npublic_key = "{"A" * 43}="\n')
        result, call, _env = vpn.up()
        assert vpn.OVERLAY in call
        assert self.updates(vpn) == []
        assert "could not be updated" not in result.stdout + result.stderr

    def test_a_vpn_that_is_left_out_fetches_nothing(self, listed):
        listed.secret(listed.KEY, "")
        listed.up()
        assert self.updates(listed) == []

    def test_the_container_reads_it_and_cannot_write_it(self):
        import yaml

        service = yaml.safe_load((REPO / "docker" / _VpnStack.OVERLAY).read_text())["services"]["vpn"]
        (mount,) = service["volumes"]
        assert mount["read_only"] is True
        assert service["environment"]["STORAGE_FILEPATH"] == f"{mount['target']}/servers.json"

    def test_gluetuns_warning_about_the_read_only_list_is_not_a_problem(self, listed):
        logs = (
            "2026-01-01T00:00:00Z WARN [storage] failed writing servers to file: open "
            "/servers/servers.json: read-only file system\\n"
        )
        result = listed.fx.run(
            "vpn", "status", STUB_VPN_CONTAINER="vpn1", STUB_VPN_STATE="running unhealthy 0", STUB_VPN_LOGS=logs,
        )
        assert "failed writing" not in result.stdout

    @pytest.mark.parametrize("change,extra,matching", [
        ("Poland", "", "2"),
        ("pOLAND", 'cities = ["WARSAW", "Oslo"]\n', "2"),
        ("Poland", "owned_only = true\n", "1"),
        ("Sweden", 'cities = ["MALMÖ"]\n', "1"),
        # An exit takes this spelling, and gluetun does not.
        ("Sweden", 'cities = ["Malmo"]\n', "0"),
        ("Poland", 'cities = ["Malmö"]\n', "0"),
        ("Sweden", "owned_only = true\n", "0"),
        ("Poland", 'relays = ["pl-waw-wg-001", "pl-waw-wg-101"]\nowned_only = true\n', "1"),
        ("Poland", 'relays = ["pl-waw-wg-001", "pl-waw-wg-101"]\n', ""),
    ])
    def test_how_many_servers_gluetun_could_choose_from(self, vpn, change, extra, matching):
        vpn.server_list(vpn.servers, [
            {"hostname": "pl-waw-wg-001", "country": "Poland", "city": "Warsaw", "owned": True}, self.WARSAW,
            {"hostname": "se-mma-wg-101", "country": "Sweden", "city": "Malmö"}, {**self.WARSAW, "vpn": "openvpn"},
        ])
        vpn.config(vpn.CONFIG.replace("Poland", change) + extra)
        result = _source(vpn.fx, 'vpn_field "$(vpn_servers "$(vpn_settings)")" matching', LC_ALL="C")
        assert result.stdout.strip() == matching

    @pytest.mark.parametrize("extra,said", [
        ('cities = ["Malmö"]\n', "mullvad has no server for cities Malmö; countries Poland, so the VPN cannot connect"),
        ('cities = ["Warsaw"]\nowned_only = true\n',
         "mullvad owns no server for cities Warsaw; countries Poland, so the VPN cannot connect"),
        ('relays = ["pl-waw-wg-101"]\nowned_only = true\n',
         "mullvad owns no server for relays pl-waw-wg-101, so the VPN cannot connect"),
        ('relays = ["pl-waw-wg-101", "pl-waw-wg-009"]\nowned_only = true\n',
         "mullvad owns no server for relays pl-waw-wg-101, pl-waw-wg-009, so the VPN cannot connect"),
    ])
    def test_no_server_for_the_tunnel_is_one_warning_and_the_vpn_starts(self, vpn, extra, said):
        vpn.config(vpn.CONFIG + extra)
        result, call, _env = vpn.up(STUB_SERVERS=str(vpn.servers), LC_ALL="C")
        output = result.stdout + result.stderr
        assert output.count("WARNING") == output.count(said) == 1, output
        assert vpn.OVERLAY in call
        status = vpn.fx.run("vpn", "status", LC_ALL="C").stdout
        assert status.count("warning:") == 1 and f"warning:    {said}\n" in status

    def test_owned_only_with_any_country(self, vpn):
        vpn.config(vpn.CONFIG.replace('countries = ["Poland"]\n', "owned_only = true\n"))
        status = vpn.fx.run("vpn", "status").stdout
        assert "exit from:  any country, owned servers only\n" in status
        assert "warning:    mullvad owns no server, so the VPN cannot connect\n" in status

    def test_without_a_list_nothing_is_said_of_the_place(self, vpn):
        vpn.servers.unlink()
        vpn.config(vpn.CONFIG + 'cities = ["Malmö"]\n')
        assert "warning:" not in vpn.fx.run("vpn", "status").stdout

    MALMO = {"hostname": "se-mma-wg-001", "country": "Sweden", "city": "Malmö", "owned": True}
    WARSAW = {"hostname": "pl-waw-wg-101", "country": "Poland", "city": "Warsaw"}

    @pytest.fixture
    def publishing(self, vpn):
        """A stack whose `vpn/` exists, as provision.sh makes it."""
        vpn.relays.parent.mkdir()
        return vpn

    @staticmethod
    def refresh(vpn, **env) -> str:
        """What the step of an `up` that brings the list up to date prints."""
        result = _source(vpn.fx, 'vpn_refresh_servers "$(vpn_settings)"; echo "went on"', LC_ALL="C", **env)
        assert result.returncode == 0 and result.stdout.endswith("went on\n"), result.stderr
        return result.stdout.removesuffix("went on\n") + result.stderr

    def test_a_fetched_list_is_published(self, publishing):
        from istota.sandbox.vpn_route import Relay

        publishing.servers.unlink()
        openvpn = {**self.WARSAW, "vpn": "openvpn", "hostname": "pl-waw-ovpn-101"}
        fetched = self.fetched(publishing, [self.WARSAW, openvpn, self.MALMO])
        result, _call, _env = publishing.up(STUB_SERVERS=fetched, LC_ALL="C")
        assert "WARNING" not in result.stdout + result.stderr
        known = publishing.published()
        assert known.relays == (
            Relay("pl-waw-wg-101", "Poland", "Warsaw", False), Relay("se-mma-wg-001", "Sweden", "Malmö", True),
        )
        # The file is as old as its list, which is how the watch and a person see its age.
        assert known.fetched_at == json.loads(Path(fetched).read_text())["mullvad"]["timestamp"]
        assert publishing.relays.stat().st_mtime == known.fetched_at
        assert stat.S_IMODE(publishing.relays.stat().st_mode) == 0o644
        assert [p.name for p in publishing.relays.parent.iterdir()] == ["relays.json"]

    def test_a_list_that_is_fresh_is_published_once_and_not_fetched(self, publishing):
        """How a stack that updates to this gets its first file."""
        publishing.server_list(publishing.servers, [self.MALMO], age=3600)
        publishing.up()
        assert self.updates(publishing) == []
        assert [relay.name for relay in publishing.published().relays] == ["se-mma-wg-001"]
        before = publishing.relays.stat()
        assert self.refresh(publishing) == ""
        after = publishing.relays.stat()
        assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)

    def test_a_failed_fetch_publishes_the_list_there_is(self, publishing):
        publishing.server_list(publishing.servers, [self.MALMO], age=2 * 86400)
        output = self.refresh(publishing, STUB_UPDATE_FAILS="1")
        assert output.count("WARNING") == 1 and "could not be updated" in output
        assert publishing.published().fetched_at < time.time() - 86400

    def test_a_held_stack_publishes_and_fetches_nothing(self, publishing):
        publishing.server_list(publishing.servers, [self.MALMO], age=2 * 86400)
        (publishing.fx.stack / ".egress-hold").write_text("1\n")
        assert self.refresh(publishing, ISTOTA_EGRESS_HOLD_BIN=str(publishing.fx.root / "nowhere")) == ""
        assert self.updates(publishing) == [] and publishing.published()

    @pytest.mark.parametrize("why", ["no directory", "another provider", "no list"])
    def test_what_publishes_nothing_and_says_nothing_of_it(self, vpn, why):
        if why != "no directory":
            vpn.relays.parent.mkdir()
        if why == "another provider":
            vpn.config(vpn.CONFIG.replace("mullvad", "nordvpn"))
            vpn.server_list(vpn.servers, ["pl-waw-wg-101"], provider="nordvpn")
        elif why == "no list":
            vpn.servers.unlink()
        assert "relays.json" not in self.refresh(vpn)
        assert not vpn.relays.exists()

    ODD = {
        "another name": {"hostname": "pl-waw-wg-1001"},
        "a name in capitals": {"hostname": "PL-WAW-WG-001"},
        "a name with a line break": {"hostname": "pl-waw-wg-001\n"},
        "no name": {"hostname": None},
        "listed twice": {"hostname": "se-mma-wg-001"},
        "a long city": {"city": "x" * 65},
        "a long country": {"country": "x" * 65},
        "an unprintable city": {"city": "Mal\x1bmo"},
        "half a character": {"country": "\ud800"},
        "a number for a city": {"city": 7},
    }

    @pytest.mark.parametrize("odd", ODD.values(), ids=ODD.keys())
    def test_a_server_the_reader_would_refuse_is_left_out(self, publishing, odd):
        """gluetun's list is not ours, and the reader refuses a whole file for one entry."""
        entry = {"hostname": "pl-waw-wg-001", "country": "Poland", "city": "Warsaw", **odd}
        publishing.server_list(publishing.servers, [self.MALMO, entry, self.WARSAW])
        assert self.refresh(publishing) == ""
        assert [relay.name for relay in publishing.published().relays] == ["se-mma-wg-001", "pl-waw-wg-101"]

    @pytest.mark.parametrize("owned", ["true", 1, None])
    def test_only_a_real_true_is_owned(self, publishing, owned):
        publishing.server_list(publishing.servers, [{**self.MALMO, "owned": owned}])
        self.refresh(publishing)
        assert [relay.owned for relay in publishing.published().relays] == [False]

    @pytest.mark.parametrize("why", ["nothing usable", "damaged", "no time", "too large", "not writable"])
    def test_a_list_that_cannot_be_published_leaves_the_file_there_is(self, publishing, why):
        self.refresh(publishing)
        before = publishing.published()
        assert before is not None
        servers = json.loads(publishing.servers.read_text())
        if why == "nothing usable":
            servers["mullvad"]["servers"] = [{"vpn": "wireguard", "hostname": "pl128"}]
        elif why == "no time":
            servers["mullvad"]["timestamp"] = 1.5
        elif why == "too large":
            servers["mullvad"]["servers"] = [
                {**self.WARSAW, "vpn": "wireguard", "hostname": f"pl-w{chr(97 + n // 1000)}w-wg-{n % 1000:03}"}
                for n in range(15000)
            ]
        elif why == "not writable":
            publishing.relays.unlink()
            publishing.relays.mkdir()
        publishing.servers.write_text("{" if why == "damaged" else json.dumps(servers))
        result, call, _env = publishing.up()
        output = result.stdout + result.stderr
        assert len([line for line in output.splitlines() if "WARNING" in line and "relays.json" in line]) == 1, output
        assert "Traceback" not in output and publishing.OVERLAY in call
        assert [p.name for p in publishing.relays.parent.iterdir()] == ["relays.json"]
        if why != "not writable":
            assert publishing.published() == before

    def test_a_link_in_place_of_the_file_is_replaced(self, publishing, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_text("kept")
        publishing.relays.symlink_to(target)
        self.refresh(publishing)
        assert target.read_text() == "kept" and publishing.published() is not None


class TestTheVpnReader:
    """Root reads `[vpn]` with no istota to import, so these hold it to the loader."""

    BASE = 'enabled = true\nprovider = "mullvad"\naddress = "10.64.0.2/32"\n'
    CUSTOM = 'enabled = true\nprovider = "custom"\naddress = "10.64.0.2/32"\n'
    KEY = "A" * 43 + "="

    DOCUMENTS = {
        "no-table": "",
        "not-a-table": "vpn = 3\n",
        "off": "[vpn]\nenabled = false\nprovider = 3\n",
        "enabled-quoted": '[vpn]\nenabled = "true"\n',
        "enabled-number": "[vpn]\nenabled = 1\n",
        "enabled-alone": "[vpn]\nenabled = true\n",
        "good": f'[vpn]\n{BASE}hosts = ["example.com"]\ncountries = ["Poland"]\n',
        "hosts-normalised": f'[vpn]\n{BASE}hosts = [" WWW.Example.COM. ", "www.example.com", "a.example"]\n',
        "hosts-malformed": (
            f'[vpn]\n{BASE}hosts = ["https://a.example", "b.example:80", "*.example", "c.example,d.example", '
            '"e.example\\nX=1", "", "ok.example", "10.0.0.5", "2001:db8::1"]\n'
        ),
        "hosts-with-wildcards": (
            f'[vpn]\n{BASE}hosts = [" *.PL. ", "pl", "*.example.com", "*.", "*.*.example.org", "a.*.example.org", "*b.example"]\n'
            'direct_hosts = ["*.gov.pl"]\n'
        ),
        "hosts-of-other-types": f'[vpn]\n{BASE}hosts = ["a.example", 7, 1.5, true, ["b.example"], {{c = 1}}]\n',
        "hosts-a-string": f'[vpn]\n{BASE}hosts = "a.example"\n',
        "all-sites": f'[vpn]\n{BASE}all_sites = true\nhosts = ["a.example"]\ndirect_hosts = [" B.Example. ", "*", "!c.example"]\n',
        "all-sites-a-string": f'[vpn]\n{BASE}all_sites = "true"\nhosts = ["a.example"]\n',
        "all-sites-a-number": f'[vpn]\n{BASE}all_sites = 1\n',
        "direct-beside-hosts": f'[vpn]\n{BASE}hosts = ["a.example"]\ndirect_hosts = ["cdn.a.example"]\n',
        "direct-alone": f'[vpn]\n{BASE}direct_hosts = ["a.example"]\n',
        "hosts-with-the-marks": f'[vpn]\n{BASE}hosts = ["*", "!a.example"]\n',
        "uses-one": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = ["feeds"]\n',
        "uses-the-browser": f'[vpn]\n{BASE}all_sites = true\nuses = [" browser ", "browser"]\n',
        "uses-none": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = []\n',
        "uses-some-unknown": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = ["feeds", "calendar", 3]\n',
        "uses-all-unknown": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = ["Browser"]\n',
        "uses-a-string": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = "feeds"\n',
        "uses-an-empty-string": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = ""\n',
        "uses-other-types": f'[vpn]\n{BASE}hosts = ["a.example"]\nuses = [true, []]\n',
        "uses-with-no-provider": '[vpn]\nenabled = true\nhosts = ["a.example"]\nuses = ["web_fetch"]\n',
        "when-down-direct": f'[vpn]\n{BASE}when_down = "direct"\n',
        "when-down-block": f'[vpn]\n{BASE}when_down = " block "\n',
        "when-down-unknown": f'[vpn]\n{BASE}when_down = "closed"\n',
        "when-down-capital": f'[vpn]\n{BASE}when_down = "Direct"\n',
        "when-down-empty": f'[vpn]\n{BASE}when_down = ""\n',
        "when-down-a-number": f"[vpn]\n{BASE}when_down = 0\n",
        "when-down-a-boolean": f"[vpn]\n{BASE}when_down = false\n",
        "when-down-a-list": f'[vpn]\n{BASE}when_down = ["direct"]\n',
        "when-down-with-no-provider": '[vpn]\nenabled = true\nwhen_down = "block"\n',
        "places": f"""[vpn]\n{BASE}countries = ["Côte d'Ivoire", " Poland ", "Poland"]\ncities = ["St. John's", "Łódź"]\n""",
        "places-some-bad": f'[vpn]\n{BASE}countries = ["Poland", "Pol,and", "A=B", "$X", "-", "Pol\\nand"]\n',
        "countries-all-bad": f'[vpn]\n{BASE}countries = ["P0land"]\n',
        "countries-a-string": f'[vpn]\n{BASE}countries = "Poland"\n',
        "countries-empty-string": f'[vpn]\n{BASE}countries = ""\n',
        "countries-a-number": f"[vpn]\n{BASE}countries = 0\n",
        "cities-all-bad-beside-relays": f'[vpn]\n{BASE}cities = ["1"]\nrelays = ["pl-waw-wg-101"]\n',
        "relays": f'[vpn]\n{BASE}relays = ["pl-waw-wg-101", "PL-1", "a b"]\ncountries = ["Poland"]\n',
        "relays-all-bad": f'[vpn]\n{BASE}relays = ["PL_1"]\n',
        "address-bare": f'[vpn]\n{BASE.replace("/32", "")}',
        "address-padded": f'[vpn]\n{BASE.replace("10.64.0.2/32", " 10.64.0.2/32 ")}',
        "address-netmask": f'[vpn]\n{BASE.replace("/32", "/255.255.255.0")}',
        "address-ipv6": f'[vpn]\n{BASE.replace("10.64.0.2/32", "2001:db8::2/128")}',
        "address-both": f'[vpn]\n{BASE.replace("10.64.0.2/32", "10.64.0.2/32,2001:db8::2/128")}',
        "address-a-list": '[vpn]\nenabled = true\nprovider = "mullvad"\naddress = ["10.64.0.2/32"]\n',
        "provider-unknown": f'[vpn]\n{BASE.replace("mullvad", "Mullvad")}hosts = ["a.example"]\n',
        "provider-padded": f'[vpn]\n{BASE.replace("mullvad", " mullvad ")}',
        "provider-a-number": '[vpn]\nenabled = true\nprovider = 3\naddress = "10.64.0.2/32"\n',
        "windscribe-countries": f'[vpn]\n{BASE.replace("mullvad", "windscribe")}countries = ["Poland"]\n',
        "windscribe-cities": f'[vpn]\n{BASE.replace("mullvad", "windscribe")}cities = ["Warsaw"]\n',
        "windscribe-relays": (
            f'[vpn]\n{BASE.replace("mullvad", "windscribe")}countries = ["Poland"]\nrelays = ["waw.example.com"]\n'
        ),
        "custom": f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:51820"\npublic_key = "{KEY}"\n',
        "custom-with-bad-exits": (
            f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:51820"\npublic_key = "{KEY}"\ncountries = ["1"]\n'
        ),
        "custom-nothing": f"[vpn]\n{CUSTOM}",
        "custom-named-endpoint": f'[vpn]\n{CUSTOM}endpoint = "vpn.example.com:51820"\npublic_key = "{KEY}"\n',
        "custom-port-too-big": f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:65536"\npublic_key = "{KEY}"\n',
        "custom-port-zero": f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:0"\npublic_key = "{KEY}"\n',
        "custom-short-key": f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:51820"\npublic_key = "AAAA"\n',
        "custom-key-not-base64": f'[vpn]\n{CUSTOM}endpoint = "192.0.2.10:51820"\npublic_key = "{"é" * 44}"\n',
        "exits": (
            f'[vpn]\n{BASE}[vpn.exits]\nmalmo = ["se-mma-wg-101", " se-mma-wg-102 ", "se-mma-wg-101"]\noslo = ["no-osl-wg-001"]\n'
            '[vpn.host_exits]\n" *.PL. " = " malmo "\n"Example.com" = "oslo"\nuk = "default"\n"2001:db8::1" = "oslo"\n'
        ),
        "exits-beside-hosts": (
            f'[vpn]\n{BASE}hosts = ["a.example", "pl"]\ndirect_hosts = ["bank.pl"]\n'
            'exits = { malmo = ["se-mma-wg-101"] }\nhost_exits = { pl = "malmo", uk = "malmo" }\n'
        ),
        "exits-and-all-sites": f'[vpn]\n{BASE}all_sites = true\nexits = {{ malmo = ["se-mma-wg-101"] }}\nhost_exits = {{ pl = "malmo" }}\n',
        "exits-alone": f'[vpn]\n{BASE}exits = {{ malmo = ["se-mma-wg-101"] }}\n',
        "exits-alone-for-feeds": f'[vpn]\n{BASE}uses = ["feeds"]\nexits = {{ malmo = ["se-mma-wg-101"] }}\n',
        "host-exits-for-feeds": f'[vpn]\n{BASE}uses = ["feeds"]\nhost_exits = {{ pl = "default" }}\n',
        "host-exits-for-nothing": f'[vpn]\n{BASE}uses = []\nhost_exits = {{ pl = "default" }}\n',
        "exits-with-bad-names": (
            f'[vpn]\n{BASE}[vpn.exits]\ndefault = ["se-mma-wg-101"]\nMalmo = ["se-mma-wg-101"]\n1a = ["se-mma-wg-101"]\n'
            '"" = ["se-mma-wg-101"]\n"ok\\n" = ["se-mma-wg-101"]\n"a-b" = ["se-mma-wg-101"]\n'
            + "x" * 32 + ' = ["se-mma-wg-101"]\n' + "x" * 33 + ' = ["se-mma-wg-101"]\n'
        ),
        "exits-with-bad-relays": (
            f'[vpn]\n{BASE}[vpn.exits]\nsome = ["se-mma-wg-101", "SE-MMA-WG-102", "$HOME", "se-mma-wg-1", 7, ["a"], "se-mma-wg-101\\n"]\n'
            'none = ["bad"]\nempty = []\ntext = "se-mma-wg-101"\nnumber = 3\ntable = { a = 1 }\n'
        ),
        "exits-over-the-limits": (
            f"[vpn]\n{BASE}[vpn.exits]\nten = {json.dumps([f'se-mma-wg-{n:03}' for n in range(10)])}\n"
            f"eleven = {json.dumps([f'se-mma-wg-{n:03}' for n in range(11)])}\n"
            + "".join(f'e{n} = ["se-mma-wg-101"]\n' for n in range(20))
        ),
        "host-exits-bad": (
            f'[vpn]\n{BASE}[vpn.exits]\nmalmo = ["se-mma-wg-101"]\n[vpn.host_exits]\n"https://a.example" = "malmo"\n"*" = "malmo"\n'
            '"" = "malmo"\nunquoted.example = "malmo"\nb = "nobody"\nc = "Malmo"\nd = 3\ne = ["malmo"]\nf = ""\ng = "$HOME"\n'
        ),
        "host-exits-twice": (
            f'[vpn]\n{BASE}[vpn.exits]\na = ["se-mma-wg-101"]\nb = ["se-mma-wg-102"]\n'
            '[vpn.host_exits]\npl = "a"\n"*.pl" = "b"\nPL = "a"\nuk = "a"\nUK = "a"\n'
        ),
        "exits-not-tables": f'[vpn]\n{BASE}exits = ["malmo"]\nhost_exits = "malmo"\n',
        "exits-with-another-provider": (
            f'[vpn]\n{BASE.replace("mullvad", "nordvpn")}exits = {{ malmo = ["se-mma-wg-101"] }}\n'
            'host_exits = { pl = "malmo", uk = "default" }\n'
        ),
        "exits-with-no-provider": (
            '[vpn]\nenabled = true\nexits = { malmo = ["se-mma-wg-101"] }\nhost_exits = { pl = "malmo" }\n'
        ),
        "places-as-exits": (
            f'[vpn]\n{BASE}[vpn.exits]\nmalmo = {{ country = " Sweden ", city = "Malmö" }}\nnorway = {{ country = "Norway" }}\n'
            'new_york = { country = "USA", city = "New York, NY" }\nblank = { country = "Côte d\'Ivoire", city = " " }\n'
            'relay = ["se-mma-wg-101"]\n[vpn.host_exits]\nse = "malmo"\n'
        ),
        "places-as-exits-bad": (
            f'[vpn]\n{BASE}[vpn.exits]\ntown = {{ country = "Sweden", town = "Malmö" }}\nowned = {{ country = "Sweden", owned_only = true }}\n'
            'no_country = { city = "Malmö" }\nblank = { country = " " }\nnothing = {}\nnumber = { country = 7 }\n'
            'a_list = { country = ["Sweden"] }\ncity_number = { country = "Sweden", city = 7 }\ndigit = { country = "Sweden", city = "Malm0" }\n'
            'dollar = { country = "$HOME" }\nline = { country = "Swe\\nden" }\ncommas = { country = ",," }\n'
            "[vpn.host_exits]\nse = 'town'\n"
        ),
        "places-as-exits-too-long": (
            f'[vpn]\n{BASE}[vpn.exits]\nfits = {{ country = "{"a" * 64}", city = "{"é" * 64}" }}\n'
            f'country = {{ country = "{"a" * 65}" }}\ncity = {{ country = "a", city = "{"é" * 65}" }}\n'
        ),
        "places-over-the-limit": f"[vpn]\n{BASE}[vpn.exits]\n" + "".join(
            f'e{n} = {{ country = "Sweden" }}\n' for n in range(17)
        ),
        "places-with-another-provider": (
            f'[vpn]\n{BASE.replace("mullvad", "nordvpn")}exits = {{ malmo = {{ country = "Sweden", city = "Malmö" }} }}\n'
        ),
        "places-for-feeds": f'[vpn]\n{BASE}uses = ["feeds"]\nexits = {{ malmo = {{ country = "Sweden", city = "Malmö" }} }}\n',
        "owned-only": f'[vpn]\n{BASE}owned_only = true\ncities = ["Warsaw"]\nexits = {{ malmo = ["se-mma-wg-101"] }}\n',
        "owned-only-false": f"[vpn]\n{BASE}owned_only = false\n",
        "owned-only-quoted-false": f'[vpn]\n{BASE}owned_only = "false"\nhost_exits = {{ pl = "default" }}\n',
        "owned-only-zero": f"[vpn]\n{BASE}owned_only = 0\n",
        "owned-only-a-list": f"[vpn]\n{BASE}owned_only = []\n",
        "owned-only-with-another-provider": (
            f'[vpn]\n{BASE.replace("mullvad", "nordvpn")}owned_only = true\nexits = {{ malmo = ["se-mma-wg-101"] }}\n'
        ),
        "owned-only-false-with-another-provider": f'[vpn]\n{BASE.replace("mullvad", "nordvpn")}owned_only = false\n',
        "owned-only-with-custom": (
            f'[vpn]\n{CUSTOM}owned_only = 1\nendpoint = "192.0.2.10:51820"\npublic_key = "{KEY}"\n'
        ),
        "endpoint-with-a-named-provider": f'[vpn]\n{BASE}endpoint = "nonsense"\npublic_key = "nonsense"\n',
    }

    def _read(self, fx, document: str) -> dict[str, str] | None:
        (fx.stack / "config" / "config.toml").write_text(document, encoding="utf-8")
        # The C locale is a systemd unit's.
        result = _source(fx, "vpn_settings", LC_ALL="C", LANG="C")
        assert result.returncode == 0, result.stderr
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def _loaded(self, fx):
        from istota.config import load_config

        return load_config(fx.stack / "config" / "config.toml", apply_db_overlays=False).vpn

    @pytest.mark.parametrize("document", DOCUMENTS.values(), ids=DOCUMENTS.keys())
    def test_the_script_and_the_loader_agree(self, fx, document):
        read = self._read(fx, document)
        vpn = self._loaded(fx)
        assert (read.get("enabled") == "1") == vpn.enabled
        if not vpn.enabled:
            assert read == {}
            return
        from istota.sandbox.vpn_route import Place

        route = vpn.route("browser")
        assert read["hosts"] == ",".join(route.hosts)
        exits = {
            "exits": {n: dataclasses.asdict(e) if isinstance(e, Place) else list(e) for n, e in route.exits},
            "hosts": dict(route.host_exits), "owned_only": route.owned_only,
        }
        assert read["exits"] == (
            json.dumps(exits, separators=(",", ":")) if route.exits or route.host_exits else ""
        )
        # For `vpn status`, whichever part uses them and whoever the provider is.
        assert json.loads(read.get("exit_wanted", "{}")) == vpn.exits
        assert read.get("exit_names", "") == ",".join(vpn.exits)
        for name, written in vpn.exits.items():
            shown = (read.get(f"exit_place_{name}"), read.get(f"exit_relays_{name}"))
            if isinstance(written, dict):
                assert shown == (", ".join(filter(None, (written["city"], written["country"]))), None)
            else:
                assert shown == (None, ",".join(written))
        hosts: dict[str, list[str]] = {}
        for host, name in vpn.host_exits.items():
            key = f"exit_hosts_{name}" if name == "default" or name in vpn.exits else "exit_unknown"
            hosts.setdefault(key, []).append(host)
        assert {k: v for k, v in read.items() if k.startswith(("exit_hosts_", "exit_unknown"))} == {
            key: ",".join(names) for key, names in hosts.items()
        }
        read = {key: value for key, value in read.items() if not key.startswith("exit_")}
        used = _source(fx, 'vpn_is_used "$(vpn_settings)" && echo yes || echo no')
        assert used.stdout == ("yes\n" if vpn.in_use() else "no\n")
        assert read["sites"] == ",".join(vpn.sites())
        assert read["uses"] == ",".join(vpn.uses)
        assert read["when_down"] == vpn.when_down
        assert bool(read.get("problem")) == (vpn.problem() is not None), (read, vpn.problem())
        if vpn.problem():
            assert set(read) == {"enabled", "uses", "when_down", "sites", "hosts", "exits", "problem"}
            return
        assert read["provider"] == vpn.provider
        assert read["address"] == vpn.address
        custom = vpn.provider == "custom"
        exits = {} if custom else {
            "relays": vpn.relays,
            "countries": [] if vpn.relays else vpn.countries,
            "cities": [] if vpn.relays else vpn.cities,
        }
        for name in ("relays", "countries", "cities"):
            assert read.get(name, "") == ",".join(exits.get(name, [])), name
        assert read.get("owned_only") == ("1" if vpn.owned_only else None)
        endpoint = f"{read['endpoint_ip']}:{read['endpoint_port']}" if custom else ""
        assert endpoint == (vpn.endpoint if custom else "")
        assert read.get("public_key", "") == (vpn.public_key if custom else "")

    def test_the_documents_reach_both_answers(self, fx):
        """Two readers refusing everything would agree as well."""
        answers = {name: self._read(fx, document) for name, document in self.DOCUMENTS.items()}
        assert answers["good"] == {
            "enabled": "1", "uses": "browser,web_fetch,feeds", "when_down": "direct", "sites": "example.com",
            "hosts": "example.com", "exits": "", "provider": "mullvad",
            "address": "10.64.0.2/32", "countries": "Poland", "cities": "",
        }
        assert answers["hosts-with-wildcards"]["sites"] == "pl,example.com,!gov.pl"
        assert answers["custom"]["endpoint_ip"] == "192.0.2.10"
        assert answers["countries-all-bad"]["problem"]
        assert answers["uses-none"]["uses"] == answers["uses-none"]["hosts"] == ""
        assert answers["uses-one"]["hosts"] == "" and answers["uses-one"]["sites"] == "a.example"
        assert answers["uses-all-unknown"]["hosts"] == "a.example"
        assert answers["when-down-direct"]["when_down"] == "direct"
        assert answers["when-down-unknown"]["when_down"] == "block"
        assert answers["places"]["cities"] == "St. John's,Łódź"
        assert json.loads(answers["exits"]["exits"]) == {
            "exits": {"malmo": ["se-mma-wg-101", "se-mma-wg-102"], "oslo": ["no-osl-wg-001"]},
            "hosts": {"pl": "malmo", "example.com": "oslo", "uk": "default", "2001:db8::1": "oslo"},
            "owned_only": False,
        }
        assert answers["exits-beside-hosts"]["sites"] == "a.example,pl,uk,!bank.pl"
        assert answers["exits-alone"]["sites"] == "" and answers["exits-alone-for-feeds"]["exits"] == ""
        assert json.loads(answers["exits-with-bad-names"]["exits"])["exits"] == {"x" * 32: ["se-mma-wg-101"]}
        assert len(json.loads(answers["exits-over-the-limits"]["exits"])["exits"]) == 16
        assert json.loads(answers["host-exits-bad"]["exits"])["hosts"] == {
            "b": "nobody", "c": "", "d": "", "e": "", "f": "", "g": "",
        }
        assert json.loads(answers["host-exits-twice"]["exits"])["hosts"] == {"pl": "", "uk": "a"}
        assert json.loads(answers["places-as-exits"]["exits"])["exits"] == {
            "malmo": {"country": "Sweden", "city": "Malmö"}, "norway": {"country": "Norway", "city": ""},
            "new_york": {"country": "USA", "city": "New York, NY"}, "blank": {"country": "Côte d'Ivoire", "city": ""},
            "relay": ["se-mma-wg-101"],
        }
        assert answers["places-as-exits"]["exit_place_malmo"] == "Malmö, Sweden"
        assert answers["places-as-exits"]["exit_place_norway"] == "Norway"
        bad = json.loads(answers["places-as-exits-bad"]["exits"])["exits"]
        assert len(bad) == 12 and not any(bad.values())
        assert [n for n, e in json.loads(answers["places-as-exits-too-long"]["exits"])["exits"].items() if e] == ["fits"]
        assert len(json.loads(answers["places-over-the-limit"]["exits"])["exits"]) == 16
        assert json.loads(answers["places-with-another-provider"]["exits"])["exits"] == {"malmo": []}
        for name in ("owned-only", "owned-only-quoted-false", "owned-only-zero", "owned-only-a-list"):
            assert answers[name]["owned_only"] == "1", name
        assert json.loads(answers["owned-only"]["exits"])["owned_only"] is True
        assert "owned_only" not in answers["owned-only-false"]
        assert "owned_only" in answers["owned-only-with-custom"]["problem"]
        # It becomes an environment variable that compose reads.
        assert not any("$" in a.get("exits", "") for a in answers.values())

    def test_every_provider_the_loader_knows(self, fx):
        from istota.config import VPN_PROVIDERS

        for provider in VPN_PROVIDERS:
            read = self._read(fx, f'[vpn]\n{self.BASE.replace("mullvad", provider)}')
            assert ("provider" in read) == (self._loaded(fx).problem() is None), provider
            assert "provider is" not in read.get("problem", ""), provider

    def test_its_pattern_is_the_configs(self):
        from istota.config import PRIVATE_HOST_PATTERN

        assert f'HOST = r"{PRIVATE_HOST_PATTERN}"' in SCRIPT.read_text()

    @pytest.mark.parametrize("shape", ["link", "fifo", "not toml", "absent"])
    def test_a_config_that_cannot_be_read_is_an_off_vpn(self, fx, tmp_path, shape):
        """Root reads this, and uid 10001 owns the directory."""
        path = fx.stack / "config" / "config.toml"
        path.unlink()
        if shape == "link":
            target = tmp_path / "elsewhere.toml"
            target.write_text(f"[vpn]\n{self.BASE}")
            path.symlink_to(target)
        elif shape == "fifo":
            os.mkfifo(path)
        elif shape == "not toml":
            path.write_text("[vpn\nenabled = true\n")
        result = _source(fx, "vpn_settings")
        assert result.returncode == 0, result.stderr
        assert result.stdout == ""


class _TunnelStack(_VpnStack):
    """A stack whose `[site] tunnel` can start, with `[vpn]` off."""

    CONFIG = '[site]\nhostname = "localhost:8181"\npublic_hostname = "istota.example.com"\ntunnel = "cloudflare"\n'
    OVERLAY = "docker-compose.tunnel.yml"
    TOKEN = "istota_cloudflare_tunnel_token"

    def __init__(self, fx: Fixture) -> None:
        super().__init__(fx)
        shutil.copy(REPO / "docker" / _VpnStack.OVERLAY, fx.src / "docker")
        self.secret(self.TOKEN, "stub-token")
        bindir = Path(fx.env["PATH"].split(":")[0])
        write_stub(bindir / "systemctl",
            '#!/bin/sh\ncase "$*" in *is-active*istota-devbox-egress*) exit "${STUB_EGRESS_DOWN:-0}" ;; esac\nexit 0\n')
        write_stub(bindir / "curl",
            '#!/bin/sh\necho "curl $*" >> "$STUB_CALLS"\nexit "${STUB_WEB_DOWN:-0}"\n')
        stub = bindir / "docker"
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n',
            'case "$args" in\n'
            '  *"label=com.docker.compose.service=cloudflared "*) echo "${STUB_TUNNEL_CONTAINER:-}"; exit 0 ;;\n'
            '  *"docker-compose.vpn.yml"*"docker-compose.tunnel.yml"*" config --services "*)\n'
            '    printf "daemon\\nweb\\nnginx\\nvpn\\ncloudflared\\n"; exit 0 ;;\n'
            '  *"docker-compose.tunnel.yml"*" config --services "*) printf "daemon\\nweb\\nnginx\\ncloudflared\\n"; exit 0 ;;\n',
            1,
        ))

    def image(self) -> str:
        return self.document()["services"]["cloudflared"]["image"]

    def document(self) -> dict:
        import yaml

        return yaml.safe_load((REPO / "docker" / self.OVERLAY).read_text())

    def host_env(self, line: str) -> None:
        path = self.fx.stack / "host.env"
        path.write_text((path.read_text() if path.exists() else "") + line + "\n")

    def fail_up_with(self, *overlays: str) -> None:
        """Every `up` naming one of these files fails, as compose does at a container that does not start."""
        stub = Path(self.fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n',
            'case "$args" in\n' + "".join(f'  *"{name}"*" up -d "*) echo "no" >&2; exit 1 ;;\n' for name in overlays),
            1,
        ))


@pytest.fixture
def tunnel(fx) -> _TunnelStack:
    return _TunnelStack(fx)


class TestTheTunnelOverlay:
    """`[site] tunnel = "cloudflare"` adds one container that reaches nginx, and
    costs the stack nothing where it cannot start. The public name goes to nginx
    either way, since a front of the person's own uses the same listener."""

    LEFT_OUT = "the public address has no tunnel"

    def test_a_tunnel_that_can_start_is_started(self, tunnel):
        result, call, env = tunnel.up()
        assert f"-f {tunnel.fx.src}/docker/{tunnel.OVERLAY}" in call
        assert self.LEFT_OUT not in result.stdout + result.stderr
        assert env["ISTOTA_PUBLIC_HOSTNAME"] == "istota.example.com"
        assert not any(" pull " in f" {c} " for c in tunnel.fx.docker_calls())

    def test_a_front_of_the_persons_own_gets_the_name_and_no_container(self, tunnel):
        tunnel.config(tunnel.CONFIG.replace('"cloudflare"', '""'))
        result, call, env = tunnel.up(STUB_MISSING_IMAGES=tunnel.image())
        assert tunnel.OVERLAY not in call
        assert "tunnel" not in (result.stdout + result.stderr).lower()
        assert env["ISTOTA_PUBLIC_HOSTNAME"] == "istota.example.com"
        assert not any("pull" in c for c in tunnel.fx.docker_calls())

    @pytest.mark.parametrize("config", ["", '[site]\nhostname = "localhost:8181"\n'])
    def test_off_adds_nothing_and_says_nothing(self, tunnel, config):
        tunnel.config(config)
        (tunnel.fx.stack / ".env").open("a").write("ISTOTA_PUBLIC_HOSTNAME=planted.example.com\n")
        result, call, env = tunnel.up()
        assert tunnel.OVERLAY not in call
        assert "tunnel" not in (result.stdout + result.stderr).lower()
        # Empty rather than unset, so compose does not take the one in .env.
        assert env["ISTOTA_PUBLIC_HOSTNAME"] == ""

    @pytest.mark.parametrize("missing,reason", [
        ("token", "istota_cloudflare_tunnel_token is empty"),
        ("token file", "istota_cloudflare_tunnel_token is empty"),
        ("overlay", "this release has no tunnel service"),
        ("ingress", "is for INGRESS=local"),
        ("image", "could not be pulled (no such host)"),
        ("config", "it must be a bare DNS name"),
        ("firewall", "the firewall rules that keep it from your network are not in place"),
    ])
    def test_what_it_needs(self, tunnel, missing, reason):
        env = {}
        if missing == "token":
            tunnel.secret(tunnel.TOKEN, "")
        elif missing == "token file":
            (tunnel.fx.stack / "secrets" / tunnel.TOKEN).unlink()
        elif missing == "overlay":
            (tunnel.fx.src / "docker" / tunnel.OVERLAY).unlink()
        elif missing == "ingress":
            tunnel.host_env("INGRESS=direct")
        elif missing == "image":
            env = {"STUB_MISSING_IMAGES": tunnel.image(), "STUB_PULL_FAILS": "1"}
        elif missing == "firewall":
            env = {"STUB_EGRESS_DOWN": "3"}
        elif missing == "config":
            tunnel.config(tunnel.CONFIG.replace("istota.example.com", "https://istota.example.com"))
        result, call, seen = tunnel.up(**env)
        output = result.stdout + result.stderr
        assert tunnel.OVERLAY not in call
        assert output.count(self.LEFT_OUT) == 1, output
        assert reason in output
        # nginx and the entrypoint refuse the name under another ingress, so it still crosses.
        assert seen["ISTOTA_PUBLIC_HOSTNAME"] == ("" if missing == "config" else "istota.example.com")

    def test_the_image_is_pulled_before_the_up_when_it_is_missing(self, tunnel):
        _result, call, _env = tunnel.up(STUB_MISSING_IMAGES=tunnel.image())
        assert tunnel.OVERLAY in call
        calls = tunnel.fx.docker_calls()
        assert calls.index(f"pull --quiet {tunnel.image()}") < calls.index(call)

    def test_a_tunnel_container_that_cannot_start_does_not_cost_the_stack(self, tunnel):
        tunnel.fail_up_with(tunnel.OVERLAY)
        result = tunnel.fx.run("up")
        assert result.returncode == 0, result.stderr
        assert "did not start with the tunnel" in result.stdout + result.stderr
        ups = [call for call in tunnel.fx.docker_calls() if " up -d " in f"{call} "]
        assert [tunnel.OVERLAY in call for call in ups] == [True, False]

    @pytest.mark.parametrize("broken,tried", [
        ((_VpnStack.OVERLAY,), [(True, True), (False, True)]),
        ((_TunnelStack.OVERLAY,), [(True, True), (False, True), (True, False)]),
        ((_VpnStack.OVERLAY, _TunnelStack.OVERLAY), [(True, True), (False, True), (True, False), (False, False)]),
    ])
    def test_neither_of_them_costs_the_other(self, tunnel, broken, tried):
        tunnel.config(tunnel.CONFIG + _VpnStack.CONFIG)
        tunnel.fail_up_with(*broken)
        result = tunnel.fx.run("up")
        assert result.returncode == 0, result.stderr
        ups = [call for call in tunnel.fx.docker_calls() if " up -d " in f"{call} "]
        assert [(_VpnStack.OVERLAY in call, tunnel.OVERLAY in call) for call in ups] == tried

    def test_the_service_that_was_just_started_is_not_removed(self, tunnel):
        container = "abc123 cloudflared\n"
        tunnel.up(STUB_PROJECT_CONTAINERS=container)
        assert "rm -f abc123" not in tunnel.fx.docker_calls()
        tunnel.config("")
        tunnel.up(STUB_PROJECT_CONTAINERS=container)
        assert "rm -f abc123" in tunnel.fx.docker_calls()

    @pytest.mark.parametrize("verb", ["run --rm --no-deps daemon true", "down", "ps", "stop", "up -d"])
    def test_a_stopped_or_running_container_is_seen_by_every_verb_but_up(self, tunnel, verb):
        """`down` has to see it to stop it, whatever the config says by then."""
        def files(**env):
            tunnel.fx.calls.unlink(missing_ok=True)
            assert _source(tunnel.fx, f"compose {verb}", **env).returncode == 0
            calls = [call for call in tunnel.fx.docker_calls() if f" {verb} " in f"{call} "]
            assert len(calls) == 1, tunnel.fx.docker_calls()
            return tunnel.OVERLAY in calls[0]

        assert files() == (verb == "up -d")
        tunnel.config("")
        assert files(STUB_TUNNEL_CONTAINER="abc123") == (verb != "up -d")

    def test_an_older_checkout_never_names_the_file(self, tunnel):
        (tunnel.fx.src / "docker" / tunnel.OVERLAY).unlink()
        for verb in ("up -d", "down"):
            result = _source(tunnel.fx, f'WITH_TUNNEL=1; docker() {{ echo "docker $*"; }}; compose {verb}')
            assert result.returncode == 0, result.stderr
            assert tunnel.OVERLAY not in result.stdout

    def test_it_is_not_an_image_this_stack_builds(self, tunnel):
        result = _source(tunnel.fx, "build_services", STUB_TUNNEL_CONTAINER="abc123")
        assert result.stdout.split() == ["daemon"]

    def test_the_token_is_on_no_argv_in_no_environment_and_not_printed(self, tunnel):
        tunnel.secret(tunnel.TOKEN, "SENTINEL-TOKEN")
        result, _call, env = tunnel.up()
        assert "SENTINEL" not in result.stdout + result.stderr + tunnel.fx.calls.read_text() + str(env)

    def test_a_link_in_place_of_the_token_is_no_token(self, tunnel, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_text("planted")
        path = tunnel.fx.stack / "secrets" / tunnel.TOKEN
        path.unlink()
        path.symlink_to(target)
        result = _source(tunnel.fx, 'tunnel_left_out "$(public_address_settings)"')
        assert "is empty" in result.stdout

    def test_the_service(self, tunnel):
        import yaml

        doc = tunnel.document()
        service = doc["services"]["cloudflared"]
        base = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
        assert re.fullmatch(r"cloudflare/cloudflared:[0-9.]+@sha256:[0-9a-f]{64}", service["image"])
        assert service["pull_policy"] == "never"
        # The token's file is 0400 and 10001's, and no capability is left to read past that.
        assert service["user"] == "10001:10001"
        assert service["cap_drop"] == ["ALL"]
        assert service["read_only"] is True
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert not {"cap_add", "ports", "volumes", "env_file"} & set(service)
        assert service["secrets"] == [tunnel.TOKEN]
        assert service["environment"]["TUNNEL_TOKEN_FILE"] == f"/run/secrets/{tunnel.TOKEN}"
        assert service["environment"]["TUNNEL_METRICS"].startswith("127.0.0.1:")
        assert service["environment"]["TUNNEL_METRICS"] in service["healthcheck"]["test"]
        assert "--no-autoupdate" in service["command"]
        assert service["logging"] == base["services"]["daemon"]["logging"]
        # nginx is all it shares a network with, and nginx keeps the network it had.
        assert list(service["networks"]) == ["tunnel"]
        assert set(doc["services"]) == {"cloudflared", "nginx"}
        assert set(doc["services"]["nginx"]) == {"networks"}
        assert set(doc["services"]["nginx"]["networks"]) == {"default", "tunnel"}
        assert "networks" not in base["services"]["nginx"]
        for name, other in base["services"].items():
            assert tunnel.TOKEN not in other.get("secrets", []), name

    def test_the_service_url_doctor_names_is_the_one_nginx_answers(self, tunnel):
        """A person types it into Cloudflare's dashboard, so it cannot move."""
        from istota.doctor import TUNNEL_SERVICE_URL

        host, _, port = TUNNEL_SERVICE_URL.removeprefix("http://").partition(":")
        assert host in tunnel.document()["services"]["nginx"]["networks"]["tunnel"]["aliases"]
        listener = (REPO / "docker" / "nginx" / "listen-public.conf").read_text()
        ports = re.findall(r"^\s*listen (\d+)[ ;]", listener, re.M)
        assert ports and set(ports) == {port}

    def test_the_firewall_and_the_hold_see_the_networks_bridge(self, tunnel):
        """Both match on the interface, so its name is fixed, at Linux's 15 characters or fewer."""
        network = tunnel.document()["networks"]["tunnel"]
        name = network["driver_opts"]["com.docker.network.bridge.name"]
        assert name.startswith("br-") and len(name) <= 15
        assert f'TUNNEL_BRIDGE="{name}"' in (REPO / "host" / "istota-devbox-egress.sh").read_text()


class TestTheTunnelAcrossReleases:
    """A release with the tunnel, over one without it and back again, on the
    files the release ships (spec: public-address, "What keeps it")."""

    SHIPPED = ("docker-compose.yml", _TunnelStack.OVERLAY)

    @pytest.fixture
    def updated(self, tunnel):
        """v1 as before the tunnel, v2 with it; the stack updated through both."""
        fx = tunnel.fx
        shutil.rmtree(fx.src / "docker")  # the harness's copies, which a checkout would not overwrite
        docker = fx.origin / "docker"
        docker.mkdir()
        base = (REPO / "docker" / "docker-compose.yml").read_text()
        declared = re.search(rf"^  {tunnel.TOKEN}:\n    file: .*\n", base, re.M)
        assert declared, "the base file declares the token, so an update makes its file"
        (docker / "docker-compose.yml").write_text(base.replace(declared.group(0), ""))
        _git(fx.origin, "add", "docker", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        for name in self.SHIPPED:
            shutil.copy(REPO / "docker" / name, docker)
        _git(fx.origin, "add", "docker", env=fx.env)
        fx.commit("v2")
        fx.tag("v2", key=fx.release_key)
        tunnel.config(_PublicStack.OFF)
        (fx.stack / "secrets" / tunnel.TOKEN).unlink()
        assert fx.run("update", "v1").returncode == 0
        assert not (fx.stack / "secrets" / tunnel.TOKEN).exists()
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        # What was there when a compose file naming the secret was first brought up.
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n',
            'case "$args" in\n  *" up -d "*) ls "$ISTOTA_STACK_DIR/secrets" >> "$STUB_CALLS.secrets-at-up" ;;\n', 1))
        result = fx.run("update", "v2")
        assert result.returncode == 0, result.stdout + result.stderr
        return tunnel

    def test_an_update_makes_the_tokens_file_before_the_stack_starts(self, updated):
        fx = updated.fx
        assert updated.TOKEN in Path(f"{fx.calls}.secrets-at-up").read_text().split()
        assert (fx.stack / "secrets" / updated.TOKEN).read_text() == ""

    def test_a_rollback_past_it_takes_the_container_away(self, updated):
        fx = updated.fx
        updated.config(updated.CONFIG)
        _replace(fx.stack / "secrets" / updated.TOKEN, "SENTINEL-TOKEN")
        assert fx.run("up").returncode == 0
        assert any(updated.OVERLAY in call for call in fx.docker_calls() if " up -d " in f"{call} ")
        fx.calls.unlink()

        result = fx.run("rollback", STUB_PROJECT_CONTAINERS="abc123 cloudflared\n", STUB_TUNNEL_CONTAINER="abc123")

        said = result.stdout + result.stderr
        assert result.returncode == 0, said
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        calls = fx.docker_calls()
        up = next(call for call in calls if " up -d " in f"{call} ")
        assert updated.OVERLAY not in up and "--remove-orphans" in up
        assert "rm -f abc123" in calls
        # Kept for the way forward, and named, since the older release reads neither.
        assert (fx.stack / "secrets" / updated.TOKEN).read_text() == "SENTINEL-TOKEN"
        assert f"v1 does not read the secret files {updated.TOKEN}." in said and "SENTINEL" not in said
        assert updated.CONFIG in (fx.stack / "config" / "config.toml").read_text()


def _tunnel_token(filler: str = "filler") -> str:
    """What cloudflared takes as a token, made of filler."""
    fields = {"a": filler * 5, "t": "00000000-0000-4000-8000-000000000000", "s": filler * 6}
    return base64.b64encode(json.dumps(fields).encode()).decode()


#: `istota setup --public-address` as the script sees it: `[site]` rewritten,
#: exit 3 when that changed it, and a guide on stdout.
PUBLIC_ADDRESS_ONESHOT = r'''
import os, sys
args = sys.argv[1:]
path = os.path.join(os.environ["ISTOTA_STACK_DIR"], "config", "config.toml")
name = args[args.index("--public-address") + 1] if "--public-address" in args else ""
text = '[site]\nhostname = "localhost:8181"\n'
if name:
    text += f'public_hostname = "{name.lower()}"\n'
    if args[args.index("--public-front") + 1] == "cloudflare":
        text += 'tunnel = "cloudflare"\n'
    print("GUIDE for", name)
before = open(path).read()
if before != text:
    open(path, "w").write(text)
    sys.exit(3)
'''


class _PublicStack(_TunnelStack):
    """A local stack with no public name yet, and one tunnel container once `up` ran."""

    OFF = '[site]\nhostname = "localhost:8181"\n'

    def __init__(self, fx: Fixture) -> None:
        super().__init__(fx)
        self.config(self.OFF)
        self.secret(self.TOKEN, "")
        (fx.root / "oneshot.py").write_text(PUBLIC_ADDRESS_ONESHOT)
        fx.env.update(STUB_TUNNEL_CONTAINER="tun1", ISTOTA_TUNNEL_WAIT="0")
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n',
            'case "$args" in\n'
            '  *" istota setup --vm-dir /vm "*"-public-address "*)\n'
            '    echo "one-shot read-only=${ISTOTA_CONFIG_READ_ONLY:-unset}" >> "$STUB_CALLS"\n'
            '    if [ -n "${STUB_PUBLIC_RC:-}" ]; then echo "Error: the reason" >&2; exit "$STUB_PUBLIC_RC"; fi\n'
            f'    exec {sys.executable} -I "{fx.root}/oneshot.py" "$@" ;;\n'
            '  *" compose "*" up -d "*) env > "$STUB_CALLS.up-env"; exit "${STUB_UP_RC:-0}" ;;\n'
            '  *" cloudflared tunnel "*" ready "*) exit "${STUB_READY_RC:-0}" ;;\n'
            '  *" istota doctor "*)\n'
            '    [ -z "${STUB_DOCTOR_SLEEP:-}" ] || sleep "$STUB_DOCTOR_SLEEP"\n'
            '    printf "%s" "${STUB_DOCTOR:-}"; exit "${STUB_DOCTOR_RC:-0}" ;;\n',
            1,
        ))

    def verb(self, *args: str, stdin: str = "", **env: str) -> subprocess.CompletedProcess:
        self.fx.calls.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(SCRIPT), "public-address", *args], capture_output=True, text=True,
            input=stdin, env={**self.fx.env, **env}, timeout=60,
        )

    def site(self) -> dict:
        return tomllib.loads((self.fx.stack / "config" / "config.toml").read_text())["site"]

    def token(self) -> str:
        return (self.fx.stack / "secrets" / self.TOKEN).read_text()

    def owed(self) -> bool:
        return (self.fx.stack / ".restart-owed").exists()

    def acts(self) -> list[str]:
        """What the last run did to containers, in order."""
        seen = []
        for call in self.fx.docker_calls():
            for mark, name in ((" istota setup ", "config"), ("rm -f tun1", "remove"), (" up -d ", "up"),
                               (" restart daemon web", "restart"), (" ready", "ready")):
                if mark in f" {call} ":
                    seen.append(name)
            if call.endswith(" restart"):
                seen.append("restart all")
        return seen

    def snapshot(self) -> dict:
        return {str(path): path.read_bytes() for path in sorted(self.fx.stack.rglob("*"))
                if path.is_file() and ".git" not in path.parts and path.name != ".stack.lock"}


@pytest.fixture
def public(fx) -> _PublicStack:
    return _PublicStack(fx)


class TestPublicAddressSet:
    NAME = "istota.example.com"

    def test_a_tunnel_is_set_with_the_token_on_stdin(self, public):
        token = _tunnel_token()
        result = public.verb("set", self.NAME, "--tunnel", stdin=token + "\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.site() == {"hostname": "localhost:8181", "public_hostname": self.NAME, "tunnel": "cloudflare"}
        assert public.token() == token
        # The container is made anew, since one reads its token when it starts.
        assert public.acts() == ["config", "remove", "up", "restart", "ready"]
        assert "one-shot read-only=false" in public.fx.docker_calls()
        assert "GUIDE for" in result.stdout and "the tunnel is connected" in result.stdout
        assert not public.owed()
        assert not list(public.fx.stack.glob(".setup.*"))

    def test_a_front_of_the_persons_own_needs_no_token_and_no_container(self, public):
        public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token())
        result = public.verb("set", self.NAME, "--proxy")
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.site() == {"hostname": "localhost:8181", "public_hostname": self.NAME}
        assert public.acts() == ["config", "remove", "up", "restart"]
        assert public.token() == _tunnel_token()

    @pytest.mark.parametrize("stdin", ["same token", ""])
    def test_the_same_values_restart_nothing(self, public, stdin):
        public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token())
        result = public.verb("set", self.NAME, "--tunnel", stdin=stdin and _tunnel_token())
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.acts() == ["config", "ready"]
        assert public.token() == _tunnel_token()
        assert not public.owed()

    def test_a_replaced_token_makes_the_container_anew_and_restarts_nothing_else(self, public):
        public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token())
        result = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token("second"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.token() == _tunnel_token("second")
        assert public.acts() == ["config", "remove", "up", "ready"]

    def test_the_same_values_start_a_stopped_tunnel(self, public):
        public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token())
        result = public.verb("set", self.NAME, "--tunnel", STUB_VPN_STATE="exited none 0")
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.acts() == ["config", "up", "ready"]

    @pytest.mark.parametrize("wrap", [
        "{}", "  {}\n\n", "cloudflared tunnel run --token {}", "sudo cloudflared service install {}",
        "docker run cloudflare/cloudflared:latest tunnel --no-autoupdate run --token {}",
        "brew install cloudflared && \nsudo cloudflared service install {}\n", "--token={}", "'{}'",
        "{} {}",
    ])
    def test_the_token_is_found_in_what_the_dashboard_gives(self, public, wrap):
        result = public.verb("set", self.NAME, "--tunnel", stdin=wrap.replace("{}", _tunnel_token()))
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.token() == _tunnel_token()

    @pytest.mark.parametrize("pasted", [
        "SENTINEL-not-a-token",
        base64.b64encode(b"SENTINEL, long enough to look like a token").decode(),
        base64.b64encode(b'{"a": "SENTINEL", "t": "only two of the three"}').decode(),
        base64.b64encode(b'["SENTINEL", "SENTINEL", "SENTINEL"]').decode(),
        _tunnel_token("SENTINEL")[:-9],
        _tunnel_token("SENTINEL") + " " + _tunnel_token("another"),
        "\x00\xff\n",
    ])
    def test_what_is_not_one_token_is_refused_and_not_repeated(self, public, pasted):
        before = public.snapshot()
        result = public.verb("set", self.NAME, "--tunnel", stdin=pasted)
        assert result.returncode == 78, result.stdout + result.stderr
        assert "not a tunnel token" in result.stderr and "Traceback" not in result.stderr
        output = result.stdout + result.stderr
        assert "SENTINEL" not in output and not any(len(word) > 60 for word in output.split())
        assert public.snapshot() == before and public.acts() == []

    def test_no_token_and_none_stored_is_refused(self, public):
        result = public.verb("set", self.NAME, "--tunnel")
        assert result.returncode == 78 and "no token was given" in result.stderr
        assert public.acts() == []

    def test_the_token_is_in_no_argv_environment_output_or_other_file(self, public):
        """Every process the verb starts is asked, not only docker."""
        bindir = Path(public.fx.env["PATH"].split(":")[0])
        seen = public.fx.root / "seen"
        for name in ("python3", "docker", "setpriv"):
            real = shutil.which(name, path=public.fx.env["PATH"])
            kept = public.fx.root / f"real-{name}"
            if Path(real).parent == bindir:
                write_stub(kept, stub_text(Path(real)))
                real = str(kept)
            write_stub(bindir / name,
                f'#!/bin/bash\n{{ printf "%s\\n" "$0 $*"; env; }} >> "{seen}"\nexec "{real}" "$@"\n')
        token = _tunnel_token("SENTINEL")
        first = public.verb("set", self.NAME, "--tunnel", stdin=token)
        assert first.returncode == 0, first.stderr
        failed = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token("sentinel"), STUB_UP_RC="1")
        assert failed.returncode == 1
        text = seen.read_text() + "".join(r.stdout + r.stderr for r in (first, failed))
        assert " -I -c " in text and "public-address" in text
        assert token not in text and _tunnel_token("sentinel") not in text
        holders = [path for path, held in public.snapshot().items() if _tunnel_token("sentinel").encode() in held]
        assert [Path(path).name for path in holders] == [public.TOKEN]

    @pytest.mark.parametrize("shape", ["private", "readable", "link", "absent", "empty"])
    def test_a_token_file(self, public, tmp_path, shape):
        path = tmp_path / "SENTINEL-path"
        path.write_text("" if shape == "empty" else _tunnel_token())
        path.chmod(0o644 if shape == "readable" else 0o600)
        if shape == "link":
            path = tmp_path / "SENTINEL-link"
            path.symlink_to(tmp_path / "SENTINEL-path")
        elif shape == "absent":
            path.unlink()
        # A stored one is not what somebody naming a file asked for.
        public.secret(public.TOKEN, "stored")
        result = public.verb("set", self.NAME, "--tunnel", "--token-file", str(path), stdin="not read")
        if shape == "private":
            assert result.returncode == 0, result.stderr
            assert public.token() == _tunnel_token()
        else:
            assert result.returncode == 78, result.stderr
            assert public.token() == "stored" and public.acts() == []
        # Somebody may give the token itself in place of a path.
        assert "SENTINEL" not in result.stdout + result.stderr

    @pytest.mark.parametrize("name", ["https://istota.example.com", "istota.example.com:443", "istota", "a.b/c", "a b.c",
                                      "SENTINELtoken==", "x." * 130 + "com"])
    def test_what_is_no_name_is_refused_before_a_token_is_asked_for(self, public, name):
        result = public.verb("set", name, "--tunnel", stdin="not read")
        assert result.returncode == 78, result.stderr
        assert "bare DNS name" in result.stderr and "SENTINEL" not in result.stderr
        assert public.acts() == []

    @pytest.mark.parametrize("args", [
        ("set",), ("set", "istota.example.com"), ("set", "--tunnel"), ("set", "istota.example.com", "--tunnel", "--proxy"),
        ("set", "istota.example.com", "--proxy", "--token-file", "/x"), ("set", "istota.example.com", "--tunnel", "extra"),
        ("set", "istota.example.com", "--tunnel", "--token-file"), ("off", "extra"), ("off", "--forget-token", "x"),
        ("status", "--bogus"), ("bogus",), ("--json", "extra"),
    ])
    def test_anything_else_is_a_usage_error(self, public, args):
        result = public.verb(*args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert public.fx.docker_calls() == []

    @pytest.mark.parametrize("case,message", [
        ("direct", "its own address already"), ("proxied", "its own address already"), ("no config", "not set up yet"),
    ])
    def test_an_install_it_cannot_be_for(self, public, case, message):
        if case == "no config":
            (public.fx.stack / "config" / "config.toml").unlink()
        else:
            path = public.fx.stack / "host.env"
            path.write_text(path.read_text().replace("INGRESS=local", f"INGRESS={case}"))
        result = public.verb("set", self.NAME, "--proxy")
        assert result.returncode == 78 and message in result.stderr, result.stderr
        assert public.fx.docker_calls() == []

    def test_a_refusal_of_the_one_shots_changes_nothing(self, public):
        public.verb("off")  # every one-shot makes the generated secrets that are missing
        before = public.snapshot()
        result = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token(), STUB_PUBLIC_RC="78")
        assert result.returncode == 78, result.stdout + result.stderr
        assert "the reason" in result.stderr
        assert public.acts() == ["config"]
        assert public.snapshot() == before

    @pytest.mark.parametrize("fails", [{"STUB_UP_RC": "1"}, {"STUB_PUBLIC_RC": "1"}])
    def test_a_run_that_failed_after_the_write_is_finished_by_the_next(self, public, fails):
        # The write itself may have been done before the one-shot died.
        if "STUB_PUBLIC_RC" in fails:
            public.config(f'{public.OFF}public_hostname = "{self.NAME}"\n')
        result = public.verb("set", self.NAME, "--proxy", **fails)
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"public-address set {self.NAME} --proxy` again" in result.stderr
        assert public.owed()
        again = public.verb("set", self.NAME, "--proxy")
        assert again.returncode == 0, again.stderr
        assert "restart all" in public.acts()
        assert not public.owed()

    def test_a_stopped_stack_stays_stopped(self, public):
        result = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token(), STUB_DAEMON="")
        assert result.returncode == 0, result.stderr
        assert public.acts() == ["config", "remove"]
        assert public.site()["public_hostname"] == self.NAME and public.token()
        assert "istota-stack up" in result.stdout
        assert not public.owed()

    def test_a_tunnel_that_does_not_connect_says_why(self, public):
        result = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token(), STUB_READY_RC="1",
                             STUB_VPN_LOGS=TestPublicAddressStatus.LOGS)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "is set, and its tunnel was not connected" in result.stderr
        assert "Unauthorized: Invalid tunnel secret" in result.stderr
        assert public.site()["public_hostname"] == self.NAME and not public.owed()

    def test_a_tunnel_left_out_says_why(self, public):
        result = public.verb("set", self.NAME, "--tunnel", stdin=_tunnel_token(), STUB_TUNNEL_CONTAINER="",
                             STUB_MISSING_IMAGES=public.image(), STUB_PULL_FAILS="1")
        assert result.returncode == 1
        assert "its tunnel did not start: its image is not on this machine" in result.stderr

    @staticmethod
    def _in_terminal(public, *sent: str) -> tuple[int, str]:
        """The verb with a terminal, each line sent once the prompt or the last one is out."""
        import pty

        primary, secondary = pty.openpty()
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "public-address", "set", TestPublicAddressSet.NAME, "--tunnel"],
            stdin=secondary, stdout=secondary, stderr=secondary, env=public.fx.env,
        )
        shown = b""
        deadline = time.monotonic() + 40

        def read() -> bool:
            nonlocal shown
            assert time.monotonic() < deadline, shown
            if not select.select([primary], [], [], 0.2)[0]:
                return False
            shown += os.read(primary, 4096)
            return True

        try:
            while b"Paste the tunnel" not in shown:
                assert read() or proc.poll() is None, shown
            for line in sent:
                time.sleep(0.2)
                os.write(primary, line.encode())
            while read() or proc.poll() is None:
                pass
            echo = bool(termios.tcgetattr(secondary)[3] & termios.ECHO)
        finally:
            if proc.poll() is None:
                proc.kill()
            os.close(secondary)
            os.close(primary)
        assert echo, "the terminal was left without echo"
        return proc.returncode, shown.decode(errors="replace")

    def test_a_terminal_is_asked_without_echo(self, public):
        token = _tunnel_token()
        rc, shown = self._in_terminal(public, token + "\n")
        assert rc == 0, shown
        assert public.token() == token
        assert token not in shown and token[:20] not in shown

    def test_a_paste_over_several_lines_is_read_whole(self, public):
        token = _tunnel_token()
        rc, shown = self._in_terminal(public, "brew install cloudflared && \n",
                                      f"sudo cloudflared service install {token}\n")
        assert rc == 0, shown
        assert public.token() == token and token[:20] not in shown

    def test_enter_alone_keeps_the_stored_token(self, public):
        public.secret(public.TOKEN, _tunnel_token())
        rc, shown = self._in_terminal(public, "\n")
        assert rc == 0, shown
        assert "Enter alone keeps the stored one" in shown and public.token() == _tunnel_token()

    def test_the_one_shot_itself(self, public, tmp_path):
        """The script and the real `istota setup`: its options, its exit codes, its refusal."""
        from istota import db, user_profiles
        from istota.webui import auth as web_auth

        db_path = tmp_path / "data" / "db" / "istota.db"
        db_path.parent.mkdir(parents=True)
        db.init_db(db_path)
        user_profiles.ensure_profile(db_path, "alice")
        web_auth.upsert_identity(db_path, "alice", "alice@example.com")
        public.config('db_path = "/data/db/istota.db"\n[site]\nhostname = "localhost:8181"\n[web]\nenabled = true\nauth = ["email"]\n')
        (tmp_path / "data" / "config").symlink_to(public.fx.stack / "config")
        (public.fx.root / "oneshot.py").write_text(
            "import os, sys\n"
            f"sys.path.insert(0, {str(REPO / 'src')!r})\n"
            "args = sys.argv[1:]\n"
            "vm = next(a[:-4] for a in args if a.endswith(':/vm'))\n"
            "args = args[args.index('setup'):]\n"
            "args[args.index('/vm')] = vm\n"
            f"sys.argv = ['istota', *args, '--data-dir', {str(tmp_path / 'data')!r}]\n"
            "from istota.cli import main\nmain()\n"
        )
        env = {"ISTOTA_SETUP_SHAPE": "container"}
        refused = public.verb("set", self.NAME, "--proxy", **env)
        assert refused.returncode == 78, refused.stdout + refused.stderr
        assert "istota auth set-password alice" in refused.stderr
        web_auth.set_password(db_path, "alice", "a long enough passphrase")
        result = public.verb("set", self.NAME, "--proxy", **env)
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.site()["public_hostname"] == self.NAME
        assert "http://127.0.0.1:8181" in result.stdout and "X-Forwarded-Proto" in result.stdout
        assert public.acts() == ["config", "remove", "up", "restart"]
        assert public.verb("set", self.NAME, "--proxy", **env).returncode == 0
        assert public.acts() == ["config", "remove"]
        assert public.verb("off", **env).returncode == 0
        assert public.site() == {"hostname": "localhost:8181"}


class TestPublicAddressWaitsForWeb:
    """The Mac app calls the change done when the verb ends, and nginx answers
    503 until the restarted web listens."""

    def verbs(self, public, **env):
        yield public.verb("set", "istota.example.com", "--tunnel", stdin=_tunnel_token(), **env)
        yield public.verb("off", **env)

    def test_it_asks_until_web_answers(self, public):
        for result in self.verbs(public):
            assert result.returncode == 0, result.stderr
            asked = [c for c in public.fx.docker_calls() if c.startswith("curl ")]
            assert asked and asked[-1].endswith("/istota/api/setup/state")
            assert "does not answer yet" not in result.stdout + result.stderr
            public.fx.calls.unlink()

    def test_one_that_never_answers_is_said_and_does_not_undo_the_change(self, public):
        for result in self.verbs(public, STUB_WEB_DOWN="22", ISTOTA_WEB_WAIT="0"):
            assert result.returncode == 0, result.stderr
            assert "does not answer yet" in result.stdout + result.stderr


class TestPublicAddressOff:
    @pytest.mark.parametrize("forget", [False, True])
    def test_it_takes_the_name_and_the_container_away(self, public, forget):
        public.verb("set", "istota.example.com", "--tunnel", stdin=_tunnel_token())
        result = public.verb("off", *(["--forget-token"] if forget else []))
        assert result.returncode == 0, result.stdout + result.stderr
        assert public.site() == {"hostname": "localhost:8181"}
        # Closed before anything that can fail, and once more after the config.
        assert public.acts() == ["remove", "config", "remove", "up", "restart"]
        assert public.token() == ("" if forget else _tunnel_token())

    def test_twice_restarts_nothing(self, public):
        result = public.verb("off", STUB_TUNNEL_CONTAINER="")
        assert result.returncode == 0, result.stderr
        assert public.acts() == ["config"]

    @pytest.mark.parametrize("fails", [{"STUB_PUBLIC_RC": "1"}, {"STUB_UP_RC": "1"}])
    def test_one_that_fails_has_closed_the_tunnel_and_status_says_so(self, public, fails):
        public.verb("set", "istota.example.com", "--tunnel", stdin=_tunnel_token())
        if "STUB_PUBLIC_RC" in fails:
            public.config(public.OFF)  # written before the one-shot died
        result = public.verb("off", "--forget-token", **fails)
        assert result.returncode == 1, result.stdout + result.stderr
        assert public.acts()[0] == "remove" and public.owed()
        state = json.loads(public.verb("status", "--json", STUB_TUNNEL_CONTAINER="").stdout)
        assert (state["tunnel"], state["problem"], state["reachable"]) == ("off", "off_unfinished", None)
        assert "public-address off" in state["message"]
        assert public.verb("off", "--forget-token").returncode == 0
        state = json.loads(public.verb("status", "--json", STUB_TUNNEL_CONTAINER="").stdout)
        assert (state["problem"], public.owed()) == ("", False)

    def test_a_tunnel_still_there_while_the_settings_say_off_is_reported(self, public):
        assert json.loads(public.verb("status", "--json").stdout)["problem"] == "off_unfinished"

    def test_containers_that_cannot_be_listed_are_not_a_stopped_stack(self, public):
        stub = Path(public.fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n', 'case "$args" in\n  *" ps -q daemon web nginx "*) echo "no daemon" >&2; exit 1 ;;\n', 1))
        result = public.verb("off")
        assert result.returncode == 1 and "could not be listed" in result.stderr
        assert public.owed()

    @pytest.mark.parametrize("web, restarted", [("web1", True), ("", False)])
    def test_an_up_finishes_a_change_that_died(self, public, web, restarted):
        public.verb("set", "istota.example.com", "--proxy", STUB_UP_RC="1")
        assert public.owed()
        stub = Path(public.fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace(
            'case "$args" in\n', f'case "$args" in\n  *" ps -q web "*) echo "{web}"; exit 0 ;;\n', 1))
        public.fx.calls.unlink()
        assert public.fx.run("up").returncode == 0
        assert "up" in public.acts() and ("restart all" in public.acts()) == restarted
        assert not public.owed()

    def test_a_refused_change_leaves_a_restart_owed_by_something_else(self, public):
        mark = public.fx.stack / ".restart-owed"
        mark.touch()
        assert public.verb("set", "istota.example.com", "--proxy", STUB_PUBLIC_RC="78").returncode == 78
        assert mark.read_text() == ""


class TestPublicAddressStatus:
    """`status --json` is read by the Mac app: one object, these keys, and exit
    0 whenever the state could be read."""

    KEYS = ["hostname", "local_address", "tunnel", "tunnel_state", "tunnel_problem", "reachable", "problem", "message"]
    LOGS = (
        "2026-12-24T20:01:02Z INF Starting tunnel tunnelID=00000000-0000-4000-8000-000000000000\\n"
        "2026-12-24T20:01:03Z ERR Register tunnel error from server side error=\"Unauthorized: Invalid tunnel secret\" ip=198.51.100.7\\n"
        "2026-12-24T20:01:04Z INF Retrying connection in up to 4s\\n"
    )

    @staticmethod
    def _doctor(status: str, code: str, detail: str = "the detail", remedy: str = "the remedy") -> str:
        from istota import doctor

        return doctor.render_json([doctor.CheckResult("web.public_address", status, detail, remedy, code=code)], secrets=())

    def _json(self, public, *args, **env) -> dict:
        result = public.verb(*(args or ("status", "--json")), **env)
        assert result.returncode == 0, result.stdout + result.stderr
        document = json.loads(result.stdout)
        assert list(document) == self.KEYS
        assert result.stdout.count("\n") == 1
        return document

    @pytest.fixture
    def on(self, public) -> _PublicStack:
        public.config(public.CONFIG)
        public.secret(public.TOKEN, _tunnel_token())
        return public

    def test_a_tunnel_that_works(self, on):
        assert self._json(on, STUB_DOCTOR=self._doctor("ok", "", "https://istota.example.com answers with Istota", "")) == {
            "hostname": "istota.example.com", "local_address": "http://127.0.0.1:8080", "tunnel": "cloudflare",
            "tunnel_state": "connected", "tunnel_problem": "", "reachable": True, "problem": "",
            "message": "https://istota.example.com answers with Istota.",
        }
        assert any(call.endswith("istota-drop istota doctor --only web.public_address --json")
                   for call in on.fx.docker_calls()), on.fx.docker_calls()

    def test_the_old_spelling_without_the_word_status(self, on):
        assert self._json(on, "--json")["tunnel_state"] == "connected"

    def test_a_tunnel_that_has_not_connected(self, on):
        document = self._json(on, STUB_READY_RC="1", STUB_VPN_LOGS=self.LOGS, STUB_DOCTOR_RC="1",
                              STUB_DOCTOR=self._doctor("warn", "tunnel_down"))
        assert document["tunnel_state"] == "connecting"
        assert "Invalid tunnel secret" in document["tunnel_problem"] and "INF" not in document["tunnel_problem"]
        assert (document["reachable"], document["problem"], document["message"]) == (
            False, "tunnel_down", "The detail. the remedy.")

    def test_a_log_line_cannot_carry_a_token_or_a_control_character(self, on):
        document = self._json(on, STUB_READY_RC="1",
                              STUB_VPN_LOGS=f"2026-12-24T20:01:03Z ERR bad \\033[31m{_tunnel_token()} \\007x\\n")
        assert document["tunnel_problem"] == "bad [removed] x"

    @pytest.mark.parametrize("env,state,problem", [
        ({"STUB_VPN_STATE": "exited none 0"}, "stopped", "tunnel_stopped"),
        ({"STUB_TUNNEL_CONTAINER": ""}, "stopped", "tunnel_stopped"),
        ({"STUB_DAEMON": ""}, "connected", "stack_stopped"),
    ])
    def test_what_is_known_without_asking_from_outside(self, on, env, state, problem):
        document = self._json(on, **env)
        assert (document["tunnel_state"], document["problem"], document["reachable"]) == (state, problem, False)
        assert document["message"]
        assert not any("doctor" in call for call in on.fx.docker_calls())

    def test_a_tunnel_left_out(self, on):
        document = self._json(on, STUB_TUNNEL_CONTAINER="", STUB_MISSING_IMAGES=on.image())
        assert (document["tunnel_state"], document["problem"]) == ("left_out", "tunnel_left_out")
        assert "image" in document["tunnel_problem"]
        on.secret(on.TOKEN, "")
        document = self._json(on, STUB_TUNNEL_CONTAINER="")
        assert (document["tunnel_state"], document["problem"], document["reachable"]) == ("left_out", "no_token", False)

    @pytest.mark.parametrize("verb", ["restore", "import-standalone"])
    def test_a_config_brought_back_without_its_token(self, on, tmp_path, verb):
        """The spec's "What keeps it": neither carries the token, the stack
        starts all the same, and this says what is missing."""
        on.secret(on.TOKEN, "")
        fx = on.fx
        if verb == "restore":
            result = TestRestore()._restore(fx, STUB_STACK_DOWN="1")
        else:
            staged = tmp_path / "standalone"
            staged.mkdir()
            result = TestImportStandalone()._import(fx, staged, STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        started = fx.run("up", STUB_TUNNEL_CONTAINER="")
        assert started.returncode == 0, started.stdout + started.stderr
        ups = [call for call in fx.docker_calls() if " up -d " in f"{call} "]
        assert ups and not any(on.OVERLAY in call for call in ups)
        document = self._json(on, STUB_TUNNEL_CONTAINER="")
        assert (document["hostname"], document["tunnel_state"], document["problem"]) == (
            "istota.example.com", "left_out", "no_token")

    def test_a_front_of_the_persons_own(self, on):
        on.config(on.CONFIG.replace('tunnel = "cloudflare"\n', ""))
        document = self._json(on, STUB_DOCTOR=self._doctor("fail", "service_unreachable"), STUB_DOCTOR_RC="1")
        assert (document["tunnel"], document["tunnel_state"], document["tunnel_problem"]) == ("proxy", "", "")
        assert (document["reachable"], document["problem"]) == (False, "service_unreachable")

    def test_no_public_address(self, public):
        document = self._json(public, STUB_TUNNEL_CONTAINER="")
        assert (document["hostname"], document["tunnel"], document["tunnel_state"]) == ("", "off", "")
        assert (document["reachable"], document["problem"]) == (None, "")
        assert not any("doctor" in call for call in public.fx.docker_calls())

    def test_its_port_is_the_published_one(self, public):
        with (public.fx.stack / ".env").open("a") as env:
            env.write("NGINX_PUBLISH=127.0.0.1:8181:80\n")
        assert self._json(public)["local_address"] == "http://127.0.0.1:8181"

    def test_an_install_with_an_address_of_its_own(self, public):
        path = public.fx.stack / "host.env"
        path.write_text(path.read_text().replace("INGRESS=local", "INGRESS=direct"))
        document = self._json(public, STUB_TUNNEL_CONTAINER="")
        assert (document["local_address"], document["tunnel"], document["problem"]) == ("", "off", "")
        assert "own address" in document["message"]

    @pytest.mark.parametrize("answer", ["", "not json", "[]", "{}", '[{"name": "config.loaded", "status": "fail"}]'])
    def test_an_answer_that_did_not_come_is_not_a_no(self, on, answer):
        document = self._json(on, STUB_DOCTOR=answer, STUB_DOCTOR_RC="1")
        assert (document["reachable"], document["problem"]) == (None, "check_failed")

    def test_without_the_check_it_answers_at_once_and_asks_nobody(self, on):
        result = on.verb("status", "--json", "--no-check")
        document = json.loads(result.stdout)
        assert (document["hostname"], document["tunnel"]) == ("istota.example.com", "cloudflare")
        assert (document["reachable"], document["problem"]) == (None, "not_checked")
        assert not any("doctor" in call for call in on.fx.docker_calls())

    def test_a_name_the_loader_would_refuse(self, on):
        on.config(on.CONFIG.replace("istota.example.com", "https://istota.example.com"))
        document = self._json(on)
        assert (document["hostname"], document["problem"], document["reachable"]) == ("", "config", False)
        assert "bare DNS name" in document["message"]

    def test_before_setup(self, public):
        (public.fx.stack / "config" / "config.toml").unlink()
        assert self._json(public)["problem"] == "not_set_up"

    def test_a_config_that_cannot_be_read_is_a_failure(self, public):
        public.config("not toml [")
        result = public.verb("status", "--json")
        assert result.returncode == 1 and result.stdout == ""
        assert "could not be read" in result.stderr

    def test_it_waits_for_no_lock_and_writes_nothing(self, on):
        before = on.snapshot()
        held = HeldLock(on.fx.stack / ".stack.lock", "update")
        try:
            assert self._json(on, ISTOTA_STACK_LOCK_WAIT="0", STUB_DOCTOR=self._doctor("ok", ""))["reachable"] is True
        finally:
            held.release()
        assert on.snapshot() == before

    def test_the_check_from_outside_has_a_limit(self, on):
        """`timeout` is coreutils', absent on macOS, so a stand-in shows the wiring."""
        stub = Path(on.fx.env["PATH"].split(":")[0]) / "timeout"
        write_stub(stub, '#!/bin/bash\necho "limit $1 $(basename "$2")" >> "$STUB_CALLS"\n'
                        'case "$*" in *doctor*) exit 124 ;; esac\nshift\nexec "$@"\n')
        document = self._json(on)
        assert (document["reachable"], document["problem"]) == (None, "check_failed")
        assert "limit 30 bash" in on.fx.docker_calls() and "limit 10 docker" in on.fx.docker_calls()

    def test_for_a_person(self, on):
        result = on.verb(STUB_DOCTOR=self._doctor("ok", "", "https://istota.example.com answers with Istota", ""))
        assert result.returncode == 0
        for said in ("https://istota.example.com", "http://127.0.0.1:8080", "Cloudflare tunnel", "connected", "answers with Istota"):
            assert said in result.stdout, result.stdout
        on.config(on.OFF)
        assert "no public address" in on.verb(STUB_TUNNEL_CONTAINER="").stdout

    def test_a_name_this_network_answers_itself_is_not_a_no(self, on):
        document = self._json(on, STUB_DOCTOR=self._doctor("warn", "private_address", "leads to 192.168.1.10", "Try a phone"))
        assert (document["reachable"], document["problem"]) == (None, "private_address")


class TestThePublicAddressReader:
    """Root reads `[site]` with no istota to import, so these hold it to the loader."""

    LOCAL = '[site]\nhostname = "localhost:8181"\n'

    DOCUMENTS = {
        "no-table": "",
        "not-a-table": "site = 3\n",
        "off": LOCAL,
        "good": f'{LOCAL}public_hostname = "istota.example.com"\ntunnel = "cloudflare"\n',
        "front-of-ones-own": f'{LOCAL}public_hostname = "istota.example.com"\n',
        "capitals": f'{LOCAL}public_hostname = "Istota.Example.COM"\ntunnel = "cloudflare"\n',
        "padded": f'{LOCAL}public_hostname = " istota.example.com"\n',
        "trailing-newline": f'{LOCAL}public_hostname = "istota.example.com\\n"\n',
        "trailing-dot": f'{LOCAL}public_hostname = "istota.example.com."\n',
        "scheme": f'{LOCAL}public_hostname = "https://istota.example.com"\n',
        "port": f'{LOCAL}public_hostname = "istota.example.com:443"\n',
        "path": f'{LOCAL}public_hostname = "istota.example.com/x"\n',
        "nginx-syntax": f'{LOCAL}public_hostname = "a.example.com; return 200"\n',
        "wildcard": f'{LOCAL}public_hostname = "*.example.com"\n',
        "underscore": f'{LOCAL}public_hostname = "a_b.example.com"\n',
        "one-label": f'{LOCAL}public_hostname = "istota"\n',
        "loopback-name": f'{LOCAL}public_hostname = "istota.localhost"\n',
        "an-address": f'{LOCAL}public_hostname = "192.0.2.10"\n',
        "numeric-last-label": f'{LOCAL}public_hostname = "istota.0x7f"\n',
        "international": f'{LOCAL}public_hostname = "\u0142.example.com"\n',
        "kelvin-sign": f'{LOCAL}public_hostname = "\u212a.example.com"\n',
        "punycode": f'{LOCAL}public_hostname = "xn--uda.example.com"\n',
        "long-label": f'{LOCAL}public_hostname = "{"a" * 64}.example.com"\n',
        "longest-label": f'{LOCAL}public_hostname = "{"a" * 63}.example.com"\n',
        "too-long": f'{LOCAL}public_hostname = "{".".join(["a" * 62] * 4)}.example.com"\n',
        "edge-hyphen": f'{LOCAL}public_hostname = "-a.example.com"\n',
        "a-number": f"{LOCAL}public_hostname = 3\n",
        "a-float": f"{LOCAL}public_hostname = 1.5\n",
        "a-boolean": f"{LOCAL}public_hostname = true\ntunnel = \"cloudflare\"\n",
        "a-list": f'{LOCAL}public_hostname = ["istota.example.com"]\n',
        "tunnel-unknown": f'{LOCAL}public_hostname = "istota.example.com"\ntunnel = "wireguard"\n',
        "tunnel-capital": f'{LOCAL}public_hostname = "istota.example.com"\ntunnel = "Cloudflare"\n',
        "tunnel-padded": f'{LOCAL}public_hostname = "istota.example.com"\ntunnel = " cloudflare"\n',
        "tunnel-a-boolean": f'{LOCAL}public_hostname = "istota.example.com"\ntunnel = true\n',
        "tunnel-alone": f'{LOCAL}tunnel = "cloudflare"\n',
        "loopback-v4": '[site]\nhostname = "127.0.0.1:8181"\npublic_hostname = "istota.example.com"\n',
        "loopback-v6": '[site]\nhostname = "[::1]:8181"\npublic_hostname = "istota.example.com"\n',
        "loopback-v6-bare": '[site]\nhostname = "::1"\npublic_hostname = "istota.example.com"\n',
        "loopback-capital": '[site]\nhostname = "LocalHost"\npublic_hostname = "istota.example.com"\n',
        "own-address": '[site]\nhostname = "own.example.com"\npublic_hostname = "istota.example.com"\n',
        "no-hostname": '[site]\npublic_hostname = "istota.example.com"\ntunnel = "cloudflare"\n',
        "hostname-unparsable": '[site]\nhostname = "[::1"\npublic_hostname = "istota.example.com"\n',
        "hostname-a-boolean": '[site]\nhostname = true\npublic_hostname = "istota.example.com"\n',
    }

    def _read(self, fx, document: str) -> dict[str, str]:
        (fx.stack / "config" / "config.toml").write_text(document, encoding="utf-8")
        result = _source(fx, "public_address_settings", LC_ALL="C", LANG="C")
        assert result.returncode == 0, result.stderr
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    @pytest.mark.parametrize("document", DOCUMENTS.values(), ids=DOCUMENTS.keys())
    def test_the_script_and_the_loader_agree(self, fx, document):
        from istota.config import load_config

        read = self._read(fx, document)
        try:
            site = load_config(fx.stack / "config" / "config.toml", apply_db_overlays=False).site
        except ValueError:
            # The daemon does not start on it, so nothing is served at the name.
            assert read["problem"] and "hostname" not in read, read
            return
        assert "problem" not in read
        assert read.get("hostname", "") == site.public_hostname
        assert read.get("tunnel", "") == site.tunnel

    def test_the_documents_reach_both_answers(self, fx):
        answers = {name: self._read(fx, document) for name, document in self.DOCUMENTS.items()}
        assert answers["good"] == {"hostname": "istota.example.com", "tunnel": "cloudflare"}
        assert answers["capitals"] == answers["good"]
        assert answers["front-of-ones-own"] == {"hostname": "istota.example.com"}
        assert answers["scheme"]["problem"] and answers["own-address"]["problem"]
        assert answers["off"] == answers["no-table"] == {}

    def test_a_refused_value_is_not_printed(self, fx):
        read = self._read(fx, f'{self.LOCAL}public_hostname = "SENTINEL/x"\n')
        assert read["problem"] and "SENTINEL" not in str(read)

    @pytest.mark.parametrize("shape", ["link", "fifo", "malformed", "missing"])
    def test_a_file_root_should_not_read_gives_nothing(self, fx, tmp_path, shape):
        path = fx.stack / "config" / "config.toml"
        path.unlink(missing_ok=True)
        if shape == "link":
            target = tmp_path / "elsewhere.toml"
            target.write_text(self.DOCUMENTS["good"])
            path.symlink_to(target)
        elif shape == "fifo":
            os.mkfifo(path)
        elif shape == "malformed":
            path.write_text("[site\n")
        result = _source(fx, "public_address_settings")
        assert (result.returncode, result.stdout) == (0, "")


class TestTheBrowserIsToldTheInstallsOwnNames:
    """`browser_own_hosts` reads `[site]` as `webui.origin.own_hosts` does, for a
    container that mounts no config."""

    DOCUMENTS = {
        "server": '[site]\nhostname = "istota.example.com"\n',
        "local": '[site]\nhostname = "localhost:8181"\n',
        "loopback-v6": '[site]\nhostname = "[::1]:8181"\n',
        "both": '[site]\nhostname = "localhost:8181"\npublic_hostname = "Istota.example.com"\n',
        "port-and-capitals": '[site]\nhostname = "ISTOTA.example.com:8443"\n',
        "root-dot": '[site]\nhostname = "istota.example.com."\n',
        "international": '[site]\nhostname = "b\u00fccher.example"\n',
        "underscore": '[site]\nhostname = "my_host.example"\n',
        "address": '[site]\nhostname = "10.0.0.5:8080"\n',
        "address-v6": '[site]\nhostname = "[fd00::1]:8080"\n',
        "empty": '[site]\nhostname = ""\n',
        "no-table": "",
        "unparsable": '[site]\nhostname = "[::1"\n',
    }

    def _own(self, fx, document):
        path = fx.stack / "config" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document, encoding="utf-8")
        result = _source(fx, 'docker() { echo "own=${BROWSER_OWN_HOSTS-unset}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    @pytest.mark.parametrize("document", DOCUMENTS.values(), ids=DOCUMENTS.keys())
    def test_the_script_and_the_daemon_agree(self, fx, document):
        from istota.config import load_config
        from istota.webui.origin import own_hosts

        read = self._own(fx, document)
        config = load_config(fx.stack / "config" / "config.toml", apply_db_overlays=False)
        assert read == "own=" + ",".join(own_hosts(config))

    def test_it_says_the_public_name(self, fx):
        assert self._own(fx, self.DOCUMENTS["both"]) == "own=istota.example.com"
        assert self._own(fx, self.DOCUMENTS["international"]) == "own=xn--bcher-kva.example"

    def test_dot_env_supplies_none(self, fx):
        (fx.stack / ".env").write_text(fx.env_text() + "BROWSER_OWN_HOSTS=planted.example\n")
        assert self._own(fx, "") == "own="

    def test_the_compose_file_hands_it_over(self):
        import yaml

        base = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
        assert base["services"]["browser"]["environment"]["BROWSER_OWN_HOSTS"] == "${BROWSER_OWN_HOSTS:-}"


class TestContainerLogsReachTheJournal:
    """On the VM container output goes to the journal, which is what a host's
    log shipping reads; json-file kept it out of it (#712). Docker Desktop has
    no journald, so the compose file defaults to json-file and only
    `istota-stack` names journald."""

    def test_every_service_logs_through_the_selected_driver_with_its_name(self):
        import yaml

        compose = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())
        for name, service in compose["services"].items():
            assert service.get("logging") == {
                "driver": "${ISTOTA_LOG_DRIVER:-json-file}",
                "options": {"tag": "{{.Name}}"},
            }, name

    def test_istota_stack_selects_journald(self, fx):
        result = _source(fx, 'docker() { echo "driver=${ISTOTA_LOG_DRIVER-unset}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "driver=journald"


class TestTheMount:
    def test_compose_binds_the_mount_from_outside_the_stack_directory(self, fx):
        result = _source(fx, 'docker() { echo "mount=${ISTOTA_MOUNT_DIR}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"mount={fx.root / 'mount'}"

    @pytest.mark.parametrize("storage,mount,fstype,marker", [
        ("host-folder", "/srv/mount/host-folder", "virtiofs", "1"),
        ("nextcloud", "/srv/mount/nextcloud/content", "fuse.rclone", ""),
        ("local", "/srv/mount/nextcloud/content", "", ""),
    ])
    def test_storage_decides_what_the_containers_are_told_about_the_mount(
        self, fx, storage, mount, fstype, marker,
    ):
        """What host.env's STORAGE means for the workspace bind: the directory
        on the VM, the filesystem type the entrypoint requires there, and
        whether the folder must carry `.istota-workspace`."""
        (fx.stack / "host.env").write_text(f"STORAGE={storage}\nINGRESS=local\n")
        env = {k: v for k, v in fx.env.items() if k != "ISTOTA_MOUNT_DIR"}
        result = subprocess.run(
            ["bash", "-c", f'source "{SCRIPT}"; docker() {{ echo "mount=${{ISTOTA_MOUNT_DIR}} '
             'fstype=${ISTOTA_WORKSPACE_FSTYPE-unset} marker=${ISTOTA_WORKSPACE_MARKER_REQUIRED-unset}"; }; '
             "compose ps"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"mount={mount} fstype={fstype} marker={marker}"

    def test_the_daemon_and_web_receive_both_from_compose(self):
        import yaml

        from istota.lib import workspace_marker

        services = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())["services"]
        for name in ("daemon", "web"):
            environment = services[name]["environment"]
            assert environment["ISTOTA_WORKSPACE_FSTYPE"] == "${ISTOTA_WORKSPACE_FSTYPE:-}", name
            assert environment[workspace_marker.REQUIRED_ENV] == (
                "${" + workspace_marker.REQUIRED_ENV + ":-}"), name


class TestTheOperatorSite:
    """host.env's SITE_DIR: a hand-maintained static site nginx serves at `/`
    (#804). It reaches compose only when nothing the agent can write is inside
    it or around it, since a publicly served directory the agent could write to
    is the egress channel ISSUE-194 removed."""

    def _site(self, fx, value: str | None) -> subprocess.CompletedProcess:
        text = "INGRESS=local\n" + ("" if value is None else f"SITE_DIR={value}\n")
        (fx.stack / "host.env").write_text(text)
        return _source(fx, 'docker() { echo "site=${ISTOTA_SITE_DIR:-unset}"; }; compose ps')

    def _refused(self, result: subprocess.CompletedProcess) -> None:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "site=unset"
        assert "WARNING: SITE_DIR" in result.stderr

    @pytest.mark.parametrize("value", [None, ""])
    def test_unset_passes_nothing(self, fx, value):
        result = self._site(fx, value)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "site=unset"
        assert "SITE_DIR" not in result.stderr

    def test_a_site_in_dot_env_is_never_reached(self, fx):
        """compose reads .env too, and the environment outranks it only when
        the variable is set: an unset one would let .env name the mount."""
        (fx.stack / ".env").write_text(
            fx.env_text() + f"ISTOTA_SITE_DIR={fx.root / 'mount'}\n")
        (fx.stack / "host.env").write_text("INGRESS=local\n")
        result = _source(fx, 'docker() { echo "site=${ISTOTA_SITE_DIR-unset}"; }; compose ps')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "site="

    def test_a_site_inside_dockers_root_is_refused(self, fx):
        """The named volumes (the browser profile, the devboxes) are there."""
        docker_root = fx.root / "docker-root"
        site = docker_root / "volumes"
        site.mkdir(parents=True)
        stub = fx.root / "bin" / "docker"
        write_stub(stub, stub_text(stub).replace(
            'args=" $* "\n',
            f'args=" $* "\ncase "$args" in *" info -f "*) echo "{docker_root}"; exit 0 ;; esac\n', 1))
        self._refused(self._site(fx, str(docker_root)))
        self._refused(self._site(fx, str(site)))

    def test_a_directory_of_its_own_is_passed_resolved(self, fx):
        site = fx.root / "site"
        site.mkdir()
        (fx.root / "site-link").symlink_to(site)
        result = self._site(fx, str(fx.root / "site-link"))
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == f"site={site.resolve()}"

    def test_a_site_beside_the_stacks_own_directories_is_passed(self, fx):
        site = fx.stack / "site"
        site.mkdir()
        result = self._site(fx, str(site))
        assert result.stdout.strip() == f"site={site.resolve()}"

    @pytest.mark.parametrize("inside", ["mount", "data", "config", "secrets", "requests", "src"])
    def test_a_site_inside_a_directory_the_containers_write_is_refused(self, fx, inside):
        parent = fx.root / "mount" if inside == "mount" else fx.stack / inside
        site = parent / "Users" / "alice" / "site"
        site.mkdir(parents=True)
        self._refused(self._site(fx, str(site)))

    def test_a_site_holding_the_stack_is_refused(self, fx):
        self._refused(self._site(fx, str(fx.stack)))
        self._refused(self._site(fx, str(fx.root)))

    def test_a_symlink_into_the_mount_is_refused(self, fx):
        target = fx.root / "mount" / "public"
        target.mkdir(parents=True)
        (fx.root / "innocent").symlink_to(target)
        self._refused(self._site(fx, str(fx.root / "innocent")))

    @pytest.mark.parametrize("value", ["relative/site", "/nonexistent/site"])
    def test_a_path_that_is_not_an_absolute_directory_is_refused(self, fx, value):
        self._refused(self._site(fx, value))

    def test_compose_mounts_it_read_only_on_nginx_alone(self):
        import yaml

        services = yaml.safe_load((REPO / "docker" / "docker-compose.yml").read_text())["services"]
        nginx = services["nginx"]
        assert "${ISTOTA_SITE_DIR:-./nginx/no-site}:/srv/site:ro" in nginx["volumes"]
        assert nginx["environment"]["ISTOTA_SITE"] == "${ISTOTA_SITE_DIR:+1}"
        assert (REPO / "docker" / "nginx" / "no-site").is_dir()
        for name, service in services.items():
            if name == "nginx":
                continue
            assert "ISTOTA_SITE_DIR" not in json.dumps(service), name
            assert "/srv/site" not in json.dumps(service), name


class TestRootNeverReadsWhatUid10001Can:
    """Root on the VM must not act on a file uid 10001 can write or replace.

    `/srv/app/istota/config` is 10001's (the one-shot setup and apply containers
    write it), and so is the setup staging directory. A process on the VM
    running as 10001, the rclone mount above all, can plant anything in either.
    The devbox compose file is passed to `docker compose` by root, so a copy in
    the config directory is a container definition 10001 chooses; and root
    copying the wizard's `.env` out of staging follows a planted symlink into
    whatever root can read.
    """

    def test_the_devbox_compose_file_is_rendered_outside_the_config_directory(self, fx, tmp_path):
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        rendered = '{"services": {"devbox-alice": {}}}'
        result = fx.run("apply", str(plan), STUB_APPLY_RC="2", STUB_DEVBOX_COMPOSE=rendered)
        assert result.returncode == 2, result.stdout + result.stderr
        assert rendered in (fx.stack / "compose.devbox.yml").read_text()
        assert not (fx.stack / "config" / "compose.devbox.yml").exists()

    def test_a_compose_file_planted_in_the_config_directory_is_never_used(self, fx):
        (fx.stack / "config" / "compose.devbox.yml").write_text('{"services": {"devbox-evil": {}}}\n')
        assert fx.run("compose", "ps").returncode == 0
        assert not any("compose.devbox.yml" in call for call in fx.docker_calls()), fx.docker_calls()

    def test_a_linked_devbox_compose_file_is_refused(self, fx, tmp_path):
        elsewhere = tmp_path / "elsewhere.yml"
        elsewhere.write_text('{"services": {"devbox-evil": {}}}\n')
        (fx.stack / "compose.devbox.yml").symlink_to(elsewhere)
        result = fx.run("compose", "ps")
        assert result.returncode != 0
        assert "compose.devbox.yml" in result.stderr
        assert fx.docker_calls() == []

    def test_a_group_writable_devbox_compose_file_is_refused(self, fx):
        path = fx.stack / "compose.devbox.yml"
        path.write_text('{"services": {"devbox-alice": {}}}\n')
        path.chmod(0o664)
        result = fx.run("compose", "ps")
        assert result.returncode != 0
        assert fx.docker_calls() == []

    def test_a_staged_file_that_is_a_link_is_not_followed(self, fx, tmp_path):
        secret = tmp_path / "shadow"
        secret.write_text("root:secret-hash:\n")
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".env").symlink_to(secret)
        dest = fx.stack / ".env"
        before = dest.read_text()

        result = _source(fx, f'install_staged "{staging}/.env" "{dest}"')

        assert result.returncode != 0
        assert dest.read_text() == before
        assert "secret-hash" not in dest.read_text()

    def test_a_staged_regular_file_is_installed(self, fx, tmp_path):
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".env").write_text("COMPOSE_PROFILES=\nISTOTA_TAG=v0\n")
        dest = fx.stack / ".env"

        result = _source(fx, f'install_staged "{staging}/.env" "{dest}"')

        assert result.returncode == 0, result.stderr
        assert dest.read_text() == "COMPOSE_PROFILES=\nISTOTA_TAG=v0\n"
        assert (dest.stat().st_mode & 0o777) == 0o644

    @staticmethod
    def _staging(tmp_path: Path) -> Path:
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / ".env").write_text("COMPOSE_PROFILES=\nISTOTA_TAG=v0\n")
        (staging / "host.env").write_text("STORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\n")
        return staging

    def test_setup_installs_a_staged_rclone_conf_private(self, fx, tmp_path):
        staging = self._staging(tmp_path)
        conf = "[nextcloud]\ntype = webdav\npass = obscured\n"
        (staging / "rclone.conf").write_text(conf)
        chown = tmp_path / "bin" / "chown"
        write_stub(chown, '#!/bin/bash\necho "chown $*" >> "$STUB_CALLS"\n')

        result = _source(fx, f'install_setup_staging "{staging}"')

        assert result.returncode == 0, result.stderr
        installed = fx.stack / "rclone.conf"
        assert installed.read_text() == conf
        assert (installed.stat().st_mode & 0o777) == 0o600
        assert "RCLONE_REMOTE=nextcloud" in (fx.stack / "host.env").read_text()
        # Handed back to the mount's user: provision.sh, which would also do
        # it, does not run when a re-run kept the same bytes (#720).
        assert f"chown 10001:10001 {installed}" in fx.calls.read_text().splitlines()

    def test_setup_without_a_staged_rclone_conf_leaves_the_existing_one(self, fx, tmp_path):
        staging = self._staging(tmp_path)
        (fx.stack / "rclone.conf").write_text("[mine]\n")

        result = _source(fx, f'install_setup_staging "{staging}"')

        assert result.returncode == 0, result.stderr
        assert (fx.stack / "rclone.conf").read_text() == "[mine]\n"

    def test_new_staging_carries_the_installed_rclone_conf(self, fx):
        """The wizard keeps an rclone.conf that says the same thing, so a
        re-run leaves `provision.sh --digest` unchanged (#720); it can only
        compare against the installed file if staging holds a copy."""
        (fx.stack / "rclone.conf").write_text("[nextcloud]\npass = obscured\n")

        result = _source(fx, 'new_staging; cat "${staging}/rclone.conf"; rm -rf "$staging"')

        assert result.returncode == 0, result.stderr
        assert result.stdout == "[nextcloud]\npass = obscured\n"

    def test_a_staged_rclone_conf_that_is_a_link_is_not_followed(self, fx, tmp_path):
        secret = tmp_path / "shadow"
        secret.write_text("root:secret-hash:\n")
        staging = self._staging(tmp_path)
        (staging / "rclone.conf").symlink_to(secret)

        result = _source(fx, f'install_setup_staging "{staging}"')

        assert result.returncode != 0
        assert not (fx.stack / "rclone.conf").exists()

    def test_cmd_setup_installs_through_the_same_function(self):
        text = SCRIPT.read_text()
        setup = text.split("\ncmd_setup() {", 1)[1].split("\n}\n", 1)[0]
        assert 'install_setup_staging "$staging"' in setup


class TestAProfileThatFailsToLoadChangesNothing:
    """`.env` names a tag only once that tag's AppArmor profile is loaded.

    Written the other way round, a profile the kernel refused left `.env`
    naming the new tag while the old profile stayed loaded, and the next
    `istota-stack up` started containers under `apparmor=istota` from a profile
    that never matched them.
    """

    @pytest.fixture
    def apparmor(self, fx, tmp_path):
        sysfs = tmp_path / "apparmor-sysfs"
        sysfs.mkdir()
        profiles = tmp_path / "apparmor.d"
        profiles.mkdir()
        (profiles / "istota").write_text("profile istota old\n")
        parser = Path(fx.env["PATH"].split(":")[0]) / "apparmor_parser"
        write_stub(parser, '#!/bin/bash\necho "$*" >> "$STUB_CALLS.apparmor"\nexit "${STUB_APPARMOR_RC:-0}"\n')
        fx.env.update(ISTOTA_APPARMOR_SYSFS=str(sysfs), ISTOTA_APPARMOR_DIR=str(profiles))
        profile = fx.origin / "docker" / "istota" / "apparmor-istota"
        profile.parent.mkdir(parents=True)
        profile.write_text("profile istota new\n")
        _git(fx.origin, "add", "docker/istota/apparmor-istota", env=fx.env)
        commit = fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        return profiles, commit

    def test_a_refused_profile_leaves_env_the_checkout_and_the_file(self, fx, apparmor):
        profiles, _ = apparmor
        env_before, head_before = fx.env_text(), fx.head()

        result = fx.run("update", "v1", STUB_APPARMOR_RC="1")

        assert result.returncode == 1, result.stdout + result.stderr
        assert "AppArmor" in result.stderr
        assert fx.env_text() == env_before
        assert fx.head() == head_before
        assert (profiles / "istota").read_text() == "profile istota old\n"
        assert not any(" up " in f"{call} " for call in fx.docker_calls())

    def test_a_loaded_profile_is_installed_before_env_names_the_tag(self, fx, apparmor):
        profiles, commit = apparmor

        result = fx.run("update", "v1")

        assert result.returncode == 0, result.stdout + result.stderr
        assert (profiles / "istota").read_text() == "profile istota new\n"
        assert "ISTOTA_TAG=v1\n" in fx.env_text()
        assert fx.head() == commit


class TestPutFiles:
    """`istota-stack put-files` writes `secrets/` and `config/admins`, the two
    places in the stack uid 10001 owns, from JSON on stdin. Run as root it drops
    to 10001 before it opens anything, so a link 10001 planted there gains
    nothing; and it replaces a link rather than following it either way. Exit
    0 is no change, 2 a change, as for `apply`."""

    @pytest.fixture
    def secrets(self, fx):
        path = fx.stack / "secrets"
        path.mkdir(mode=0o700)
        return path

    def _put(self, fx, payload: dict, *args: str) -> subprocess.CompletedProcess:
        import json

        return subprocess.run(
            ["bash", str(SCRIPT), "put-files", *args], input=json.dumps(payload),
            capture_output=True, text=True, env=fx.env, timeout=60,
        )

    def test_it_writes_each_value_and_the_admins(self, fx, secrets):
        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1", "istota_caldav_password": None},
                                "admins": "alice\nbob\n"})
        assert result.returncode == 2, result.stdout + result.stderr
        assert (secrets / "anthropic_api_key").read_text() == "sk-1"
        assert (secrets / "anthropic_api_key").stat().st_mode & 0o777 == 0o400
        assert (secrets / "istota_caldav_password").read_text() == ""
        assert (fx.stack / "config" / "admins").read_text() == "alice\nbob\n"
        assert (fx.stack / "config" / "admins").stat().st_mode & 0o777 == 0o600
        assert "sk-1" not in result.stdout + result.stderr

    def test_a_second_run_changes_nothing(self, fx, secrets):
        payload = {"secrets": {"anthropic_api_key": "sk-1", "istota_caldav_password": None}, "admins": "alice\n"}
        assert self._put(fx, payload).returncode == 2
        result = self._put(fx, payload)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_a_null_value_leaves_an_existing_file_alone(self, fx, secrets):
        (secrets / "istota_caldav_password").write_text("from-the-wizard")
        result = self._put(fx, {"secrets": {"istota_caldav_password": None}})
        assert result.returncode == 0, result.stdout + result.stderr
        assert (secrets / "istota_caldav_password").read_text() == "from-the-wizard"

    def test_the_dry_run_reports_and_writes_nothing(self, fx, secrets):
        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1"}, "admins": "alice\n"}, "--dry-run")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "anthropic_api_key" in result.stdout
        assert list(secrets.iterdir()) == []
        assert not (fx.stack / "config" / "admins").exists()

    def test_a_link_to_a_directory_is_replaced_not_followed(self, fx, secrets, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        (secrets / "anthropic_api_key").symlink_to(elsewhere)
        (fx.stack / "config" / "admins").symlink_to(elsewhere)

        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1"}, "admins": "alice\n"})

        assert result.returncode == 2, result.stdout + result.stderr
        assert list(elsewhere.iterdir()) == []
        assert not (secrets / "anthropic_api_key").is_symlink()
        assert (secrets / "anthropic_api_key").read_text() == "sk-1"
        assert not (fx.stack / "config" / "admins").is_symlink()

    def test_a_name_that_is_not_a_secret_name_is_refused(self, fx, secrets):
        result = self._put(fx, {"secrets": {"../config/admins": "x"}})
        assert result.returncode == 1
        assert not (fx.stack / "config" / "admins").exists()

    def _marker(self, fx) -> dict:
        import json

        return json.loads((fx.stack / "config" / "managed.json").read_text())

    def test_the_managed_entries_are_written_for_the_resources_named(self, fx, secrets):
        import json

        config = {"managed": False, "source": "plan", "at": "2026-10-01T00:00:00Z"}
        (fx.stack / "config" / "managed.json").write_text(json.dumps({"config": config}))

        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1"},
                                "managed": {"source": "ansible", "secrets": True, "admins": False}})

        assert result.returncode == 2, result.stdout + result.stderr
        marker = self._marker(fx)
        assert marker["config"] == config
        assert (marker["secrets"]["managed"], marker["secrets"]["source"]) == (True, "ansible")
        assert (marker["admins"]["managed"], marker["admins"]["source"]) == (False, "ansible")
        assert (fx.stack / "config" / "managed.json").stat().st_mode & 0o777 == 0o600

    def test_a_marker_only_change_answers_0(self, fx, secrets):
        """As for `apply`: who manages a file is not a change to it, so a role
        claiming an unchanged install does not restart the stack."""
        payload = {"secrets": {"anthropic_api_key": "sk-1"}}
        assert self._put(fx, payload).returncode == 2
        result = self._put(fx, dict(payload, managed={"source": "ansible", "secrets": True}))
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._marker(fx)["secrets"]["managed"] is True
        assert "management marker" in result.stdout

    def test_the_same_marker_again_rewrites_nothing(self, fx, secrets):
        payload = {"secrets": {}, "managed": {"source": "ansible", "secrets": True}}
        self._put(fx, payload)
        marker = fx.stack / "config" / "managed.json"
        before = (marker.read_bytes(), marker.stat().st_mtime_ns)
        result = self._put(fx, payload)
        assert result.returncode == 0, result.stdout + result.stderr
        assert (marker.read_bytes(), marker.stat().st_mtime_ns) == before

    def test_the_dry_run_writes_no_marker(self, fx, secrets):
        result = self._put(fx, {"managed": {"source": "ansible", "secrets": True}}, "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (fx.stack / "config" / "managed.json").exists()

    @pytest.mark.parametrize("managed", [
        "ansible", {"source": 7, "secrets": True}, {"source": "x" * 65, "secrets": True},
        {"source": "ansible", "secrets": "yes"}, {"source": "ansible", "config": True},
    ])
    def test_a_bad_marker_is_refused_before_anything_is_written(self, fx, secrets, managed):
        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1"}, "managed": managed})
        assert result.returncode == 1, result.stdout + result.stderr
        assert list(secrets.iterdir()) == []
        assert not (fx.stack / "config" / "managed.json").exists()

    def test_as_root_it_drops_to_10001_first(self, fx, secrets, tmp_path):
        bindir = Path(fx.env["PATH"].split(":")[0])
        write_stub(bindir / "id", '#!/bin/bash\nif [ "$1" = "-u" ]; then echo 0; else exec /usr/bin/id "$@"; fi\n')
        recorded = tmp_path / "setpriv"
        write_stub(bindir / "setpriv",
            f'#!/bin/bash\necho "$*" > "{recorded}"\n'
            'while [ "${1#--}" != "$1" ]; do shift; done\nexec "$@"\n'
        )

        result = self._put(fx, {"secrets": {"anthropic_api_key": "sk-1"}})

        assert result.returncode == 2, result.stdout + result.stderr
        flags = recorded.read_text().split()
        assert {"--reuid=10001", "--regid=10001", "--clear-groups", "--no-new-privs"} <= set(flags)
        assert (secrets / "anthropic_api_key").read_text() == "sk-1"


class TestCheckImage:
    """Whether the deployed image has what config.toml needs: Claude Code, at
    host.env's pin when it names one. `istota-stack setup` says so in words;
    the management role runs this after its apply and rebuilds on exit 2."""

    def _check(self, fx, image_env: str) -> subprocess.CompletedProcess:
        return fx.run("check-image", STUB_IMAGE_ENV=image_env)

    @pytest.fixture
    def claude_code(self, fx):
        (fx.stack / "config" / "config.toml").write_text('[brain]\nkind = "claude_code"\n')
        return fx

    def test_a_native_config_needs_nothing(self, fx):
        assert self._check(fx, "ISTOTA_CLAUDE_CODE_INSTALLED=0").returncode == 0

    def test_claude_code_missing_from_the_image(self, claude_code):
        result = self._check(claude_code, "ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "istota-stack update v0" in result.stdout + result.stderr

    def test_claude_code_in_the_image_at_the_pin(self, claude_code):
        result = self._check(claude_code, "ISTOTA_CLAUDE_CODE_INSTALLED=1\nISTOTA_CLAUDE_CODE_VERSION=2.1.296")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_claude_code_at_another_version_than_the_pin(self, claude_code):
        result = self._check(claude_code, "ISTOTA_CLAUDE_CODE_INSTALLED=1\nISTOTA_CLAUDE_CODE_VERSION=2.0.1")
        assert result.returncode == 2, result.stdout + result.stderr

    def test_no_pin_takes_whatever_version_the_release_built(self, claude_code):
        (claude_code.stack / "host.env").write_text("INGRESS=local\nCLAUDE_CODE_VERSION=\n")
        result = self._check(claude_code, "ISTOTA_CLAUDE_CODE_INSTALLED=1\nISTOTA_CLAUDE_CODE_VERSION=2.0.1")
        assert result.returncode == 0, result.stdout + result.stderr

    def test_on_the_desktop_app_it_names_the_local_layer(self, claude_code):
        (claude_code.stack / "host.env").write_text("INGRESS=local\nISTOTA_DESKTOP_APP=1\n")
        result = self._check(claude_code, "ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "istota-stack local-layers" in result.stdout + result.stderr
        assert "istota-stack update" not in result.stdout + result.stderr

    def test_setup_uses_the_same_check(self):
        text = SCRIPT.read_text()
        setup = text.split("\ncmd_setup() {", 1)[1].split("\n}\n", 1)[0]
        assert "image_lacks_what_config_needs" in setup
        assert "ISTOTA_CLAUDE_CODE_INSTALLED" not in setup


class TestTheClaudeCodePin:
    def test_an_empty_pin_leaves_the_dockerfiles_default(self, fx):
        """An empty build arg overrides the Dockerfile's ARG default, and the
        build then refuses ("CLAUDE_CODE_VERSION is empty"). host.env with no
        pin, which is what `istota setup` writes, must build the release's."""
        (fx.stack / "host.env").write_text("INGRESS=local\nCLAUDE_CODE_VERSION=\n")
        result = _source(fx, 'docker() { echo "pin=${CLAUDE_CODE_VERSION-unset}"; }; compose build')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "pin=unset"

    def test_a_pin_is_passed(self, fx):
        result = _source(fx, 'docker() { echo "pin=${CLAUDE_CODE_VERSION-unset}"; }; compose build')
        assert result.stdout.strip() == "pin=2.1.296"


class TestTheAptMirror:
    """host.env's APT_MIRROR reaches the builds as a build arg (test_apt_mirror.py
    has the Dockerfiles and provision.sh)."""

    def _mirror(self, fx, value: str | None) -> subprocess.CompletedProcess:
        text = "INGRESS=local\n" + ("" if value is None else f"APT_MIRROR={value}\n")
        (fx.stack / "host.env").write_text(text)
        return _source(fx, 'docker() { echo "mirror=${APT_MIRROR-unset}"; }; compose build')

    def test_a_mirror_is_passed(self, fx):
        result = self._mirror(fx, "http://mirror.example.net/debian")
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "mirror=http://mirror.example.net/debian"

    @pytest.mark.parametrize("value", [None, ""])
    def test_no_mirror_leaves_the_dockerfiles_default(self, fx, value):
        assert self._mirror(fx, value).stdout.strip() == "mirror=unset"

    def test_an_invalid_mirror_is_a_warning_and_not_passed(self, fx):
        """It is interpolated into a sed expression in the Dockerfiles."""
        result = self._mirror(fx, "http://mirror.example.net/debian#x")
        assert result.returncode == 0, result.stderr
        assert "mirror=unset" in result.stdout
        assert "WARNING: APT_MIRROR" in result.stdout + result.stderr


class TestThePrivateCertificateAuthority:
    """#1380: host.env's trust store reaches compose for the web service."""

    SEEN = ('docker() { echo "file=${ISTOTA_SSL_CERT_FILE-unset} dir=${ISTOTA_SSL_CERT_DIR-unset} '
            'own=${SSL_CERT_FILE-unset}"; }; compose up')

    def _seen(self, fx, host_env: str) -> str:
        (fx.stack / "host.env").write_text("INGRESS=local\n" + host_env)
        result = _source(fx, self.SEEN)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def test_both_are_passed(self, fx):
        """Under other names: a container's path must not become docker's own
        trust store on the host."""
        seen = self._seen(
            fx, "SSL_CERT_FILE=/data/config/ca.pem\nSSL_CERT_DIR=/data/config/certs\n")
        assert seen == "file=/data/config/ca.pem dir=/data/config/certs own=unset"

    def test_quotes_are_dropped_as_compose_drops_them_for_the_daemon(self, fx):
        assert self._seen(fx, 'SSL_CERT_FILE="/data/config/ca.pem"\n') == (
            "file=/data/config/ca.pem dir= own=unset")

    def test_host_env_is_the_only_source(self, fx):
        """Empty rather than unset, or `.env` would supply one the daemon lacks."""
        assert self._seen(fx, "") == "file= dir= own=unset"


class TestTheChromeVersion:
    """The browser's Chrome is the one the checkout's Dockerfile pins (#1394):
    no build asks Google for the current one or passes another."""

    BROWSER = "daemon\\nweb\\nnginx\\nbrowser\\n"
    PIN = "158.0.8127.107"

    @pytest.fixture(autouse=True)
    def _pinned(self, fx):
        dockerfile = fx.src / "docker" / "browser" / "Dockerfile"
        dockerfile.parent.mkdir(parents=True, exist_ok=True)
        dockerfile.write_text(f"ARG BROWSER_BASE=base\nARG CHROME_VERSION={self.PIN}\nFROM x AS base\nARG CHROME_VERSION\n")

    def _layers(self, fx, label, **env):
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV,
                        STUB_CHROME_LABEL=label, **env)
        return result, [b for b in _layer_builds(fx) if "--target chrome" in b]

    def test_a_build_asks_google_nothing(self, fx):
        result = _source(fx, "build_images v0", STUB_SERVICES=self.BROWSER)
        assert result.returncode == 0, result.stderr
        assert any("build" in line and "browser" in line for line in fx.docker_calls())
        assert not any("CHROME_VERSION" in line for line in fx.docker_calls())
        assert not Path(f"{fx.calls}.curl").exists()

    def test_a_layer_for_another_version_is_built_again(self, fx):
        """An older pin or a newer Chrome: moving the pin back has to take too."""
        result, builds = self._layers(fx, "159.0.8154.112")
        assert result.returncode == 0, result.stdout + result.stderr
        assert builds == ["build --build-arg BROWSER_BASE=istota-browser-base:v0 "
                          f"--target chrome -t istota-browser:v0 {fx.src}/docker/browser"]
        assert not Path(f"{fx.calls}.curl").exists()

    def test_a_layer_for_the_pin_is_kept(self, fx):
        result, builds = self._layers(fx, self.PIN)
        assert result.returncode == 0, result.stdout + result.stderr
        assert builds == []

    def test_a_failed_build_keeps_the_existing_layer_and_says_so(self, fx):
        env = dict(STUB_BUILD_FAIL="--target chrome", STUB_PRESENT_IDS="istota-browser:v0=sha256:old")
        result, _ = self._layers(fx, "159.0.8154.112", **env)
        assert result.returncode == 1
        status = _status(fx, STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV, **env)["chrome"]
        assert status["state"] == "failed"
        assert "previous layer is still in use" in status["detail"]

    def test_a_rebuilt_layer_removes_the_image_it_replaced(self, fx):
        result, _ = self._layers(fx, "159.0.8154.112", STUB_PRESENT_IDS="istota-browser:v0=sha256:old",
                                 STUB_BUILD_NEW_ID="sha256:new")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "image rm sha256:old" in fx.docker_calls()


class TestTheWrapperPassesStdin:
    def test_stdin_reaches_the_exec(self, fx, tmp_path):
        """`istota secret ensure --value-stdin` reads the value through every
        layer: the wrapper, `istota-stack exec`, `docker compose exec -T`."""
        seen = tmp_path / "stdin"
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace(
            'case "$args" in\n', f'case "$args" in\n  *" exec "*) cat > "{seen}" ;;\n'))
        result = subprocess.run(
            ["sh", str(REPO / "host" / "istota"), "secret", "ensure", "--value-stdin"],
            input="the-value", capture_output=True, text=True,
            env={**fx.env, "ISTOTA_STACK_BIN": str(SCRIPT)}, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert seen.read_text() == "the-value"


class TestHostEnv:
    """`istota-stack host-env`: how the Mac CLI writes the local VM's host.env
    keys (STORAGE, INGRESS, the loopback block) and edits the allow list."""

    def test_it_sets_keys_and_keeps_every_other_line(self, fx):
        (fx.stack / "host.env").write_text("# operator's note\nINGRESS=direct\nCLAUDE_CODE_VERSION=2.1.296\n")
        result = fx.run("host-env", "INGRESS=local", "HOST_LOOPBACK_ALLOW=1234 11434")
        assert result.returncode == 0, result.stderr
        assert (fx.stack / "host.env").read_text() == (
            "# operator's note\nINGRESS=local\nCLAUDE_CODE_VERSION=2.1.296\nHOST_LOOPBACK_ALLOW=1234 11434\n")

    def test_it_prints_one_value(self, fx):
        result = fx.run("host-env", "CLAUDE_CODE_VERSION")
        assert result.returncode == 0, result.stderr
        assert result.stdout == "2.1.296\n"

    @pytest.mark.parametrize("arg", ["lower=1", "=1", "A-B=1", "lower"])
    def test_a_key_not_in_host_envs_shape_is_refused(self, fx, arg):
        before = (fx.stack / "host.env").read_text()
        result = fx.run("host-env", arg)
        assert result.returncode != 0
        assert (fx.stack / "host.env").read_text() == before

    @pytest.mark.parametrize("value", ["a\nRELEASE_SIGNING_KEY=x", "a\rRELEASE_SIGNING_KEY=x"])
    def test_a_value_with_a_line_break_is_refused(self, fx, value):
        before = (fx.stack / "host.env").read_text()
        result = fx.run("host-env", f"HOST_LOOPBACK_ALLOW={value}")
        assert result.returncode != 0
        assert (fx.stack / "host.env").read_text() == before

    def test_a_backslash_in_a_value_is_written_as_it_is(self, fx):
        result = fx.run("host-env", "HOST_LOOPBACK_ALLOW=a\\nRELEASE_SIGNING_KEY=x")
        assert result.returncode == 0, result.stderr
        lines = (fx.stack / "host.env").read_text().splitlines()
        assert "HOST_LOOPBACK_ALLOW=a\\nRELEASE_SIGNING_KEY=x" in lines
        assert not any(line.startswith("RELEASE_SIGNING_KEY=") for line in lines)

    def test_a_mix_of_reads_and_writes_is_a_usage_error(self, fx):
        assert fx.run("host-env", "INGRESS=local", "STORAGE").returncode == 64

    def test_setting_the_release_key_writes_allowed_signers(self, fx):
        """The Mac's create on a VM that has no key yet: the signed build
        that follows reads allowed_signers, not host.env."""
        signers = fx.stack / "allowed_signers"
        signers.unlink(missing_ok=True)
        key = rotation.pub(fx.other_key)
        result = fx.run("host-env", f"RELEASE_SIGNING_KEY={key}")
        assert result.returncode == 0, result.stderr
        assert f"RELEASE_SIGNING_KEY={key}\n" in (fx.stack / "host.env").read_text()
        assert signers.read_text() == f'releases namespaces="git,istota-images" {key}\n'
        assert signers.stat().st_mode & 0o777 == 0o644

    def test_a_new_release_key_is_recorded_in_the_history(self, fx):
        """As trust-signer records it: the key host-env replaced is retired."""
        result = fx.run("host-env", f"RELEASE_SIGNING_KEY={rotation.pub(fx.other_key)}")
        assert result.returncode == 0, result.stdout + result.stderr
        (line,) = (fx.stack / "release-key-history").read_text().splitlines()
        assert re.fullmatch(
            rf"- {re.escape(rotation.fp(fx.release_key))} {re.escape(rotation.fp(fx.other_key))} "
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ trust-signer", line), line

    def test_a_retired_release_key_is_refused_and_nothing_is_written(self, fx):
        history = fx.stack / "release-key-history"
        line = f"1 {rotation.fp(fx.other_key)} {rotation.fp(fx.release_key)} 2027-01-15T10:22:03Z rotation\n"
        history.write_text(line)
        signers = (fx.stack / "allowed_signers").read_text()
        host_env = (fx.stack / "host.env").read_text()
        result = fx.run("host-env", "INGRESS=direct", f"RELEASE_SIGNING_KEY={rotation.pub(fx.other_key)}")
        assert result.returncode == 1, result.stdout + result.stderr
        assert rotation.fp(fx.other_key) in result.stderr and "--force" in result.stderr
        assert (fx.stack / "allowed_signers").read_text() == signers
        assert (fx.stack / "host.env").read_text() == host_env
        assert history.read_text() == line

    def test_the_key_already_trusted_writes_no_history_line(self, fx):
        """provision.sh's repair writes allowed_signers' own key back."""
        result = fx.run("host-env", f"RELEASE_SIGNING_KEY={rotation.pub(fx.release_key)}")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not (fx.stack / "release-key-history").exists()

    def test_other_keys_leave_allowed_signers_alone(self, fx):
        signers = fx.stack / "allowed_signers"
        before = signers.read_text()
        assert fx.run("host-env", "INGRESS=local").returncode == 0
        assert signers.read_text() == before


class TestStaging:
    """`stage` and `unstage`: the Mac CLI's file arguments land in a fresh
    0700 directory under staging/, and only such a directory is removed."""

    def test_stage_moves_the_path_into_a_fresh_private_directory(self, fx, tmp_path):
        incoming = tmp_path / "incoming"
        incoming.mkdir()
        (incoming / "plan.toml").write_text("[config]\n")
        result = fx.run("stage", str(incoming / "plan.toml"))
        assert result.returncode == 0, result.stderr
        staged = Path(result.stdout.strip())
        assert staged.name == "plan.toml"
        assert staged.parent.parent == fx.stack / "staging"
        assert staged.read_text() == "[config]\n"
        assert staged.parent.stat().st_mode & 0o777 == 0o700
        assert not (incoming / "plan.toml").exists()

    def test_a_link_is_not_staged(self, fx, tmp_path):
        link = tmp_path / "plan.toml"
        link.symlink_to("/etc/hosts")
        result = fx.run("stage", str(link))
        assert result.returncode != 0
        assert not (fx.stack / "staging").exists() or not any((fx.stack / "staging").iterdir())

    def test_unstage_removes_the_staged_directory(self, fx, tmp_path):
        source = tmp_path / "export"
        source.mkdir()
        staged = Path(fx.run("stage", "--daemon", str(source)).stdout.strip())
        assert staged.is_dir()
        result = fx.run("unstage", str(staged))
        assert result.returncode == 0, result.stderr
        assert not staged.parent.exists()
        assert (fx.stack / "staging").is_dir()

    @pytest.mark.parametrize("path", ["{stack}/config/config.toml", "{stack}/staging/x/../../config/x", "/tmp/x"])
    def test_unstage_removes_nothing_outside_staging(self, fx, path):
        (fx.stack / "staging" / "x").mkdir(parents=True)
        result = fx.run("unstage", path.format(stack=fx.stack))
        assert result.returncode != 0
        assert (fx.stack / "config" / "config.toml").exists()
        assert (fx.stack / "staging" / "x").is_dir()


class TestReleaseKey:
    """`release-key [--json]`: the key allowed_signers holds, its fingerprint,
    the last rotation record adopted and every retired fingerprint, in history
    order. Read-only, for the management role and the Mac CLI (the release key
    rotation spec, "trust-signer and a read-only verb")."""

    def _keys(self, fx, tmp_path):
        return rotation.keygen(tmp_path / "key_a"), rotation.keygen(tmp_path / "key_b")

    def _history(self, fx, *lines: str) -> None:
        (fx.stack / "release-key-history").write_text("".join(f"{line}\n" for line in lines))

    def test_an_install_with_no_history(self, fx):
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == [
            f"key={rotation.pub(fx.release_key)}",
            f"fingerprint={rotation.fp(fx.release_key)}",
            "sequence=0",
        ]

    def test_the_retired_keys_in_history_order(self, fx, tmp_path):
        a, b = self._keys(fx, tmp_path)
        self._history(
            fx,
            f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation",
            f"- {rotation.fp(b)} {rotation.fp(fx.release_key)} 2027-03-02T08:00:11Z trust-signer",
        )
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == [
            f"key={rotation.pub(fx.release_key)}",
            f"fingerprint={rotation.fp(fx.release_key)}",
            "sequence=1",
            f"retired={rotation.fp(a)}",
            f"retired={rotation.fp(b)}",
        ]

    def test_json_is_the_same_as_one_object(self, fx, tmp_path):
        a, b = self._keys(fx, tmp_path)
        self._history(
            fx,
            f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation",
            f"2 {rotation.fp(b)} {rotation.fp(fx.release_key)} 2027-03-02T08:00:11Z rotation",
        )
        result = fx.run("release-key", "--json")
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == {
            "key": rotation.pub(fx.release_key),
            "fingerprint": rotation.fp(fx.release_key),
            "sequence": 2,
            "retired": [rotation.fp(a), rotation.fp(b)],
        }

    def test_no_allowed_signers_prints_empty_values(self, fx):
        (fx.stack / "allowed_signers").unlink()
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["key=", "fingerprint=", "sequence=0"]
        as_json = fx.run("release-key", "--json")
        assert json.loads(as_json.stdout) == {"key": "", "fingerprint": "", "sequence": 0, "retired": []}

    def test_a_line_that_does_not_parse_is_skipped_with_a_warning(self, fx, tmp_path):
        a, b = self._keys(fx, tmp_path)
        self._history(
            fx,
            f"7 {rotation.fp(b)} {rotation.fp(fx.release_key)} yesterday rotation",
            f"1 {rotation.fp(a)} {rotation.fp(fx.release_key)} 2027-01-15T10:22:03Z rotation",
        )
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "line 1 does not parse" in result.stderr
        assert result.stdout.splitlines()[2:] == ["sequence=1", f"retired={rotation.fp(a)}"]

    def test_a_record_in_the_deployed_release_retires_its_from_key(self, fx, tmp_path):
        """A VM with no history (a restore, a new VM made on the new key)
        still knows the key the release it runs rotated away from."""
        a, b = self._keys(fx, tmp_path)
        (fx.stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(b)}\n')
        rotation.deployed_checkout(fx.src, (a, b))
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == [
            f"key={rotation.pub(b)}",
            f"fingerprint={rotation.fp(b)}",
            "sequence=0",
            f"retired={rotation.fp(a)}",
        ]
        as_json = json.loads(fx.run("release-key", "--json").stdout)
        assert as_json["retired"] == [rotation.fp(a)]

    def test_a_record_never_retires_the_key_allowed_signers_holds(self, fx, tmp_path):
        """trust-signer --force brought A back: the history makes it current
        again, and the record from A does not undo that."""
        a, b = self._keys(fx, tmp_path)
        (fx.stack / "allowed_signers").write_text(f'releases namespaces="git,istota-images" {rotation.pub(a)}\n')
        self._history(
            fx,
            f"1 {rotation.fp(a)} {rotation.fp(b)} 2027-01-15T10:22:03Z rotation",
            f"- {rotation.fp(b)} {rotation.fp(a)} 2027-03-02T08:00:11Z trust-signer",
        )
        rotation.deployed_checkout(fx.src, (a, b))
        result = fx.run("release-key")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [line for line in result.stdout.splitlines() if line.startswith("retired=")] == [
            f"retired={rotation.fp(b)}"]

    @pytest.mark.parametrize("args", [("--yaml",), ("--json", "--json"), ("key",)])
    def test_anything_else_is_a_usage_error(self, fx, args):
        assert fx.run("release-key", *args).returncode == 64

    def test_the_usage_block_documents_both_verbs(self):
        """istota-mac's contract test holds its command table to this text."""
        usage = SCRIPT.read_text().split("# --- end usage ---")[0]
        assert "#   istota-stack release-key [--json]\n" in usage
        assert "#   istota-stack trust-signer [--force] KEY\n" in usage


class TestTheStackLock:
    """Every verb that writes takes one lock, `flock` on `.stack.lock`, so a
    config-apply cannot interleave with an update, a setup, a put-files or an
    import. A waiter gives up after a bound and names the holder's verb."""

    def _lock(self, fx) -> Path:
        return fx.stack / ".stack.lock"

    def test_the_holder_writes_its_verb(self, fx):
        result = fx.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._lock(fx).read_text().split() == ["up"]

    def test_a_verb_that_writes_waits_then_names_the_holder(self, fx):
        held = HeldLock(self._lock(fx), "update")
        try:
            result = fx.run("up", ISTOTA_STACK_LOCK_WAIT="1")
        finally:
            held.release()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "istota-stack update" in result.stderr
        assert fx.docker_calls() == []

    def test_a_waiter_proceeds_once_the_holder_finishes(self, fx):
        import threading

        held = HeldLock(self._lock(fx), "update")
        timer = threading.Timer(0.5, held.release)
        timer.start()
        try:
            result = fx.run("up", ISTOTA_STACK_LOCK_WAIT="20")
        finally:
            timer.join()
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(call.endswith("up -d --remove-orphans") for call in fx.docker_calls())

    @pytest.mark.parametrize("args", [
        ("update",), ("rollback",), ("setup",), ("apply",), ("import-bare-metal",),
        ("restore",), ("import-standalone",), ("retire-bare-metal",), ("put-files",),
        ("localize-workspace",), ("up",), ("down",), ("host-env", "STORAGE=local"),
        ("push-key", "create"), ("push-key", "import"), ("plugins", "sync"), ("vpn", "resume"),
        ("compact", "--apply"),
        ("public-address", "off"), ("public-address", "set", "istota.example.com", "--proxy"),
    ])
    def test_every_writing_verb_is_locked(self, fx, args):
        before = (fx.stack / "host.env").read_text()
        held = HeldLock(self._lock(fx), "update")
        try:
            result = fx.run(*args, ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert result.returncode == 1, (args, result.stdout, result.stderr)
        assert "istota-stack update" in result.stderr, args
        assert (fx.stack / "host.env").read_text() == before, args

    @pytest.mark.parametrize("args", [("exec", "istota", "doctor"), ("compose", "ps"), ("check-image",),
                                      ("host-env", "INGRESS"), ("release-key",), ("release-key", "--json"),
                                      ("public-address",), ("public-address", "status", "--json"), ("compact",)])
    def test_a_verb_that_writes_nothing_takes_no_lock(self, fx, args):
        held = HeldLock(self._lock(fx), "update")
        try:
            result = fx.run(*args, ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr

    def test_staging_takes_no_lock(self, fx, tmp_path):
        """stage and unstage make and remove a directory of their own; the verb
        the staged path is handed to takes the lock."""
        plan = tmp_path / "plan.toml"
        plan.write_text("[config]\n")
        held = HeldLock(self._lock(fx), "update")
        try:
            staged = fx.run("stage", str(plan), ISTOTA_STACK_LOCK_WAIT="0")
            assert staged.returncode == 0, staged.stdout + staged.stderr
            removed = fx.run("unstage", staged.stdout.strip(), ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert removed.returncode == 0, removed.stdout + removed.stderr

    def test_a_restore_releases_the_lock_before_provisioning(self, fx):
        """restore runs provision.sh as a child, which may start
        istota-stack.service, whose `up` would wait on the lock restore holds."""
        script = fx.stack / "src" / "host" / "provision.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "#!/bin/bash\n"
            'if [ "${1:-}" = "--digest" ]; then echo new; exit 0; fi\n'
            "python3 -c 'import fcntl, sys\n"
            "f = open(sys.argv[1], \"a\")\n"
            "try:\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print(\"lock free\")\n"
            "except BlockingIOError:\n"
            "    print(\"lock held\")' \"$ISTOTA_STACK_DIR/.stack.lock\" >> \"$STUB_CALLS\"\n"
        )
        script.chmod(0o755)
        result = subprocess.run(
            ["bash", str(SCRIPT), "restore"], capture_output=True, text=True,
            input=TestRestore.KEY + "\n", env={**fx.env, "STUB_STACK_DOWN": "1"}, timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "lock free" in fx.docker_calls(), fx.docker_calls()

    def test_an_update_releases_the_lock_before_provisioning(self, fx):
        """provision.sh, exec'd last, runs `istota-stack up` (and may restart
        istota-stack.service, whose ExecStart is `up`): with the lock still held
        through the inherited descriptor, that `up` would wait on its own parent."""
        script = fx.origin / "host" / "provision.sh"
        script.parent.mkdir(parents=True)
        script.write_text(
            "#!/bin/bash\n"
            'if [ "${1:-}" = "--digest" ]; then echo new; exit 0; fi\n'
            "python3 -c 'import fcntl, sys\n"
            "f = open(sys.argv[1], \"a\")\n"
            "try:\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print(\"lock free\")\n"
            "except BlockingIOError:\n"
            "    print(\"lock held\")' \"$ISTOTA_STACK_DIR/.stack.lock\" >> \"$STUB_CALLS\"\n"
        )
        script.chmod(0o755)
        _git(fx.origin, "add", "host/provision.sh", env=fx.env)
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "lock free" in fx.docker_calls(), fx.docker_calls()


#: Arms the config-apply tests add in front of the docker stub's own: `take`
#: hands over the next request a test queued, as real files in the bound /out,
#: so no later step can be skipped vacuously; `finish` keeps the output it was
#: given; the dry run and the real apply answer separately.
CONFIG_APPLY_ARMS = r"""  *" config-request take "*)
    out=""; prev=""
    for a in "$@"; do
      if [ "$prev" = -v ]; then case "$a" in *:/out) out="${a%:/out}" ;; esac; fi
      prev="$a"
    done
    next="$(ls "$STUB_REQUESTS" 2>/dev/null | sort -n | head -n 1)"
    if [ -z "$next" ]; then
      [ -z "${STUB_TRIGGER_DURING_TAKE:-}" ] || echo 99 > "$STUB_TRIGGER_DURING_TAKE"
      exit 0
    fi
    ls -ld "$out" > "${STUB_CALLS}.staging-$next"
    for f in plan.json files.json claude-code push-key.pem push-key-force; do
      [ -e "$STUB_REQUESTS/$next/$f" ] || continue
      cp "$STUB_REQUESTS/$next/$f" "$out/$f"; chmod 0400 "$out/$f"
    done
    rm -rf "${STUB_REQUESTS:?}/$next"
    echo "$next"
    exit 0 ;;
  *" config-request finish "*)
    out=""; prev=""; id=""
    for a in "$@"; do
      if [ "$prev" = -v ]; then case "$a" in *:/out:ro) out="${a%:/out:ro}" ;; esac; fi
      if [ "$prev" = --id ]; then id="$a"; fi
      prev="$a"
    done
    cp "$out/output" "${STUB_CALLS}.output-$id"
    exit 0 ;;
  *" istota apply "*" --dry-run "*) exit "${STUB_DRY_RC:-0}" ;;
  *" istota apply "*" --backup "*)
    ls "$STUB_SECRETS" > "${STUB_CALLS}.secrets-at-apply"
    exit "${STUB_APPLY_RC:-0}" ;;
"""


class TestConfigApply:
    """`istota-stack config-apply`: the host half of the web config editor.

    Under the stack lock it loops: take a request in a one-shot, check
    everything (both dry runs), build the image if the new config needs Claude
    Code and the image lacks it, write credentials and admins through put-files
    and the config through `istota apply --backup`, record the outcome, restart.
    Nothing is written unless every check passed."""

    @pytest.fixture
    def ca(self, fx, tmp_path):
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub,
            DOCKER_STUB
            .replace('case "$args" in\n', 'case "$args" in\n' + CONFIG_APPLY_ARMS, 1)
            .replace('*" build "*) exit',
                     '*" build "*) echo "INSTALL_CLAUDE_CODE=${INSTALL_CLAUDE_CODE:-}" >> "${STUB_CALLS}.build-env"; exit')
        )
        queue = tmp_path / "queue"
        queue.mkdir()
        run = tmp_path / "run"
        run.mkdir()
        secrets = fx.stack / "secrets"
        secrets.mkdir(mode=0o700)
        fx.env.update(STUB_REQUESTS=str(queue), STUB_SECRETS=str(secrets),
                      ISTOTA_CONFIG_APPLY_RUN_DIR=str(run))
        fx.queue, fx.rundir, fx.secrets = queue, run, secrets
        return fx

    def _queue(self, fx, request_id: int, *, secrets=None, admins=None, claude_code=False,
               push_key=None, force=False):
        import json

        d = fx.queue / str(request_id)
        d.mkdir()
        if push_key is not None:
            (d / "push-key.pem").write_text(push_key)
            (d / "push-key-force").write_text("1\n" if force else "0\n")
        brain = {"kind": "claude_code" if claude_code else "native"}
        (d / "plan.json").write_text(json.dumps(
            {"meta": {"managed": False, "source": "web", "request": request_id},
             "config": {"brain": brain}}))
        files = {}
        if secrets:
            files["secrets"] = secrets
        if admins is not None:
            files["admins"] = admins
        resources = {name: False for name in ("secrets", "admins") if name in files}
        if resources:
            files["managed"] = {"source": "web", **resources}
        (d / "files.json").write_text(json.dumps(files))
        (d / "claude-code").write_text("1\n" if claude_code else "0\n")

    def _index(self, calls, needle):
        return next(i for i, call in enumerate(calls) if needle in call)

    def test_the_order_and_the_outcome(self, ca):
        fx = ca
        self._queue(fx, 7, secrets={"istota_email_imap_password": "pw-7"}, claude_code=True)

        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0")

        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        take = self._index(calls, "config-request take --out /out")
        dry = self._index(calls, "istota apply -f /plan/plan.json --dry-run")
        mark = self._index(calls, "config-request mark --id 7 --status building")
        build = self._index(calls, " build ")
        apply = self._index(calls, "istota apply -f /plan/plan.json --backup 10")
        finish = self._index(calls, "config-request finish --id 7 --status applied --output-file /out/output")
        restart = next(i for i, call in enumerate(calls) if call.endswith(" restart"))
        assert take < dry < mark < build < apply < finish < restart, calls
        assert "--entrypoint istota-drop" in calls[apply]
        assert (fx.root / "docker-calls.build-env").read_text().split() == ["INSTALL_CLAUDE_CODE=1"]
        # put-files wrote the credential before the config was applied, and
        # never through the dry run.
        assert (fx.root / "docker-calls.secrets-at-apply").read_text().split() == ["istota_email_imap_password"]
        assert (fx.secrets / "istota_email_imap_password").read_text() == "pw-7"
        assert "pw-7" not in result.stdout + result.stderr
        output = (fx.root / "docker-calls.output-7").read_text()
        assert "would write istota_email_imap_password" in output
        assert "wrote istota_email_imap_password" in output
        assert "pw-7" not in output
        assert list(fx.rundir.iterdir()) == []

    PUSH_KEY = "-----BEGIN PRIVATE KEY-----\nstub-restored-push-key\n-----END PRIVATE KEY-----\n"

    @pytest.mark.parametrize("force, command", [(False, "import-key"), (True, "import-key --force")])
    def test_a_restored_push_key_is_imported_after_the_config_on_stdin(self, ca, force, command):
        """#947: the key goes through `istota push import-key` in a one-shot with
        the config directory open, after the config it is written under, and
        reaches it on stdin alone."""
        fx = ca
        self._queue(fx, 21, push_key=self.PUSH_KEY, force=force)
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        apply = self._index(calls, "istota apply -f /plan/plan.json --backup 10")
        push = next(i for i, call in enumerate(calls) if call.endswith(f"istota push {command}"))
        finish = self._index(calls, "config-request finish --id 21 --status applied")
        restart = next(i for i, call in enumerate(calls) if call.endswith(" restart"))
        assert apply < push < finish < restart, calls
        assert "--entrypoint istota-drop" in calls[push]
        assert "push read-only=false" in calls
        assert Path(f"{fx.calls}.stdin").read_text() == self.PUSH_KEY
        assert not any("stub-restored-push-key" in call for call in calls)
        assert "stub-restored-push-key" not in result.stdout + result.stderr
        assert f"$ istota push {command}" in (fx.root / "docker-calls.output-21").read_text()

    def test_a_failed_import_fails_the_request_and_restarts_for_the_config(self, ca):
        fx = ca
        self._queue(fx, 22, push_key=self.PUSH_KEY)
        result = fx.run("config-apply", STUB_APPLY_RC="2", STUB_PUSH_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 22 --status failed" in call for call in calls), calls
        assert any(call.endswith(" restart") for call in calls), calls
        output = (fx.root / "docker-calls.output-22").read_text()
        assert "the push signing key was not" in output

    def test_no_key_is_imported_when_the_config_apply_fails(self, ca):
        fx = ca
        self._queue(fx, 23, push_key=self.PUSH_KEY)
        result = fx.run("config-apply", STUB_APPLY_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(" istota push " in f"{call} " for call in calls), calls
        assert any("config-request finish --id 23 --status failed" in call for call in calls), calls

    def test_a_push_key_with_no_force_file_is_refused(self, ca):
        fx = ca
        self._queue(fx, 24, push_key=self.PUSH_KEY)
        (fx.queue / "24" / "push-key-force").unlink()
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 24 --status refused" in call for call in calls), calls
        assert not any("--backup" in call for call in calls), calls

    def test_an_unchanged_config_records_unchanged_and_does_not_restart(self, ca):
        fx = ca
        self._queue(fx, 3)
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 3 --status unchanged" in call for call in calls), calls
        assert not any(call.endswith(" restart") for call in calls), calls
        assert not any(" build " in f"{call} " for call in calls), calls

    def test_no_build_when_the_image_already_has_claude_code(self, ca):
        fx = ca
        self._queue(fx, 4, claude_code=True)
        result = fx.run("config-apply", STUB_APPLY_RC="2",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=1\nISTOTA_CLAUDE_CODE_VERSION=2.1.296")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(" build " in f"{call} " for call in calls), calls
        assert not any("--status building" in call for call in calls), calls
        assert any("config-request finish --id 4 --status applied" in call for call in calls), calls

    def test_a_refused_dry_run_writes_nothing_and_does_not_restart(self, ca):
        fx = ca
        self._queue(fx, 5, secrets={"istota_email_imap_password": "pw-5"}, admins="alice\n")
        result = fx.run("config-apply", STUB_DRY_RC="1", STUB_APPLY_RC="2")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 5 --status refused" in call for call in calls), calls
        assert not any("--backup" in call for call in calls), calls
        assert not any(call.endswith(" restart") for call in calls), calls
        assert list(fx.secrets.iterdir()) == []
        assert not (fx.stack / "config" / "admins").exists()

    def test_a_refused_put_files_dry_run_writes_nothing(self, ca):
        fx = ca
        self._queue(fx, 6, secrets={"../escape": "x"})
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 6 --status refused" in call for call in calls), calls
        assert not any("--backup" in call for call in calls), calls
        assert not any(call.endswith(" restart") for call in calls), calls

    def test_a_failed_build_writes_nothing(self, ca):
        fx = ca
        self._queue(fx, 8, secrets={"istota_email_imap_password": "pw-8"}, claude_code=True)
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2", STUB_BUILD_RC="1",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("--status building" in call for call in calls), calls
        assert any("config-request finish --id 8 --status refused" in call for call in calls), calls
        assert not any("--backup" in call for call in calls), calls
        assert not any(call.endswith(" restart") for call in calls), calls
        assert list(fx.secrets.iterdir()) == []
        assert "build" in (fx.root / "docker-calls.output-8").read_text()

    def _desktop(self, fx):
        host = fx.stack / "host.env"
        host.write_text(host.read_text() + "ISTOTA_DESKTOP_APP=1\n")

    def test_the_apps_vm_gets_the_claude_code_layer_not_a_build(self, ca):
        """The release's image came from its archive: a build from source
        would replace it. The layer goes on top, as setup's does."""
        fx = ca
        self._desktop(fx)
        self._queue(fx, 11, claude_code=True)
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0", STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(call.startswith("compose ") and " build " in f"{call} " for call in calls), calls
        layer = self._index(calls, "build --build-arg CLAUDE_CODE_VERSION=2.1.296 -t istota:v0-cc")
        assert layer < self._index(calls, "istota apply -f /plan/plan.json --backup 10"), calls
        assert any("config-request finish --id 11 --status applied" in call for call in calls), calls
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in fx.env_text()

    def test_on_the_apps_vm_a_failed_layer_writes_nothing(self, ca):
        fx = ca
        self._desktop(fx)
        self._queue(fx, 12, secrets={"istota_email_imap_password": "pw-12"}, claude_code=True)
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2", STUB_BUILD_FAIL="istota:v0-cc",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(call.startswith("compose ") and " build " in f"{call} " for call in calls), calls
        assert any("config-request finish --id 12 --status refused" in call for call in calls), calls
        assert not any("--backup" in call for call in calls), calls
        assert list(fx.secrets.iterdir()) == []

    def test_node_it_would_need_is_named_and_not_built(self, ca):
        """A change is not refused, or held for a build, over Node: the request's
        output says what tasks go without and the command that adds it."""
        fx = ca
        self._queue(fx, 13)
        plan = fx.queue / "13" / "plan.json"
        document = json.loads(plan.read_text())
        document["config"]["developer"] = {"enabled": True, "repos_dir": "/data/repos"}
        plan.write_text(json.dumps(document))
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2",
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_NODE_INSTALLED=0")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not any(" build " in f"{call} " for call in calls), calls
        assert any("config-request finish --id 13 --status applied" in call for call in calls), calls
        assert "`istota-stack update v0`" in (fx.root / "docker-calls.output-13").read_text()

    def test_a_failure_after_put_files_wrote_restarts(self, ca):
        fx = ca
        self._queue(fx, 9, secrets={"istota_email_imap_password": "pw-9"})
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any("config-request finish --id 9 --status failed" in call for call in calls), calls
        assert any(call.endswith(" restart") for call in calls), calls
        assert (fx.secrets / "istota_email_imap_password").read_text() == "pw-9"

    def test_a_failed_restart_is_logged_and_leaves_an_owed_restart(self, ca):
        """restart_for_config runs on the left of `||` here, where set -e is
        off: a failed restart must still fail it (ISSUE-741's review)."""
        fx = ca
        (fx.stack / ".restart-owed").touch()
        self._queue(fx, 10)
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="2", STUB_RESTART_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "request 10: the restart failed" in result.stdout + result.stderr
        assert (fx.stack / ".restart-owed").is_file()

    def test_the_loop_takes_two_requests_in_one_run(self, ca):
        fx = ca
        self._queue(fx, 11)
        self._queue(fx, 12)
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        finished = [call for call in fx.docker_calls() if "config-request finish" in call]
        assert [call.split("--id ")[1].split()[0] for call in finished] == ["11", "12"]
        takes = [call for call in fx.docker_calls() if "config-request take" in call]
        assert len(takes) == 3, takes

    def test_nothing_pending_ends_at_once(self, ca):
        fx = ca
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert len([call for call in calls if "config-request take" in call]) == 1
        assert not any("istota apply" in call for call in calls), calls
        assert list(fx.rundir.iterdir()) == []

    def test_a_busy_lock_exits_0_without_a_container(self, ca):
        fx = ca
        self._queue(fx, 13)
        held = HeldLock(fx.stack / ".stack.lock", "update")
        try:
            result = fx.run("config-apply")
        finally:
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.docker_calls() == []
        assert (fx.queue / "13").is_dir()

    def test_before_setup_it_takes_no_lock_and_starts_nothing(self, ca):
        fx = ca
        (fx.stack / "config" / "config.toml").unlink()
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        assert fx.docker_calls() == []
        assert not (fx.stack / ".stack.lock").exists()

    def test_staging_is_private_and_removed_when_a_step_fails(self, ca):
        fx = ca
        self._queue(fx, 14)
        result = fx.run("config-apply", STUB_DRY_RC="2", STUB_APPLY_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        take = next(call for call in fx.docker_calls() if "config-request take" in call)
        staging = Path(take.split("-v ", 1)[1].split(":/out", 1)[0])
        assert staging.parent == fx.rundir
        assert staging.name.startswith("istota-config.")
        assert (fx.root / "docker-calls.staging-14").read_text().startswith("drwx------")
        assert list(fx.rundir.iterdir()) == []

    def test_staging_defaults_to_run(self, fx):
        result = _source(fx, 'echo "$CONFIG_APPLY_RUN"')
        assert result.stdout.strip() == "/run"

    def test_a_failed_take_stops_the_loop(self, ca):
        fx = ca
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, stub_text(stub).replace('  *" config-request take "*)\n',
                                                 '  *" config-request take "*)\n    exit 1\n', 1))
        self._queue(fx, 15)
        result = fx.run("config-apply")
        assert result.returncode == 1, result.stdout + result.stderr
        assert len([call for call in fx.docker_calls() if "config-request take" in call]) == 1
        assert list(fx.rundir.iterdir()) == []


class TestAnIdleConfigApply:
    """The timer runs config-apply every five minutes, and each run started a
    one-shot container to ask the database whether anything was pending. A run
    that found nothing records what the trigger file looked like; the next
    starts no container while the trigger is unchanged and that run is under
    an hour old. The hour stands in for a trigger the web failed to write."""

    @pytest.fixture
    def idle(self, fx, tmp_path):
        queue = tmp_path / "queue"
        queue.mkdir()
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace('case "$args" in\n', 'case "$args" in\n' + CONFIG_APPLY_ARMS, 1))
        run = tmp_path / "run"
        run.mkdir()
        (fx.stack / "requests").mkdir()
        fx.env.update(STUB_REQUESTS=str(queue), ISTOTA_CONFIG_APPLY_RUN_DIR=str(run))
        fx.trigger = fx.stack / "requests" / "config-apply"
        return fx

    def _takes(self, fx) -> int:
        return len([call for call in fx.docker_calls() if "config-request take" in call])

    def _age(self, path: Path, seconds: int) -> None:
        then = time.time() - seconds
        os.utime(path, (then, then))

    def test_an_unchanged_trigger_starts_no_container(self, idle):
        fx = idle
        fx.trigger.write_text("1\n")
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 1
        result = fx.run("config-apply")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._takes(fx) == 1, fx.docker_calls()

    def test_no_trigger_ever_written_is_idle_too(self, idle):
        fx = idle
        assert fx.run("config-apply").returncode == 0
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 1

    def test_a_newer_trigger_is_taken(self, idle):
        fx = idle
        fx.trigger.write_text("1\n")
        self._age(fx.trigger, 100)
        assert fx.run("config-apply").returncode == 0
        fx.trigger.write_text("2\n")
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 2

    def test_a_trigger_written_during_the_empty_take_is_taken_next_time(self, idle):
        fx = idle
        fx.trigger.write_text("1\n")
        self._age(fx.trigger, 100)
        assert fx.run("config-apply", STUB_TRIGGER_DURING_TAKE=str(fx.trigger)).returncode == 0
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 2

    def test_an_hour_old_idle_run_checks_again(self, idle):
        fx = idle
        assert fx.run("config-apply").returncode == 0
        for marker in fx.stack.glob(".config-apply-*"):
            self._age(marker, 3700)
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 2

    def test_a_failed_run_is_not_idle(self, idle):
        fx = idle
        assert fx.run("config-apply").returncode == 0
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        original = stub_text(stub)
        fx.trigger.write_text("1\n")
        write_stub(stub, original.replace('  *" config-request take "*)\n',
                                         '  *" config-request take "*)\n    exit 1\n', 1))
        assert fx.run("config-apply").returncode == 1
        write_stub(stub, original)
        assert fx.run("config-apply").returncode == 0
        assert self._takes(fx) == 3


class TestTheConfigApplyComposeFile:
    """The web container gets the requests bind and ISTOTA_CONFIG_APPLIER=host
    only from docker-compose.config-apply.yml, and istota-stack adds that file
    only on a VM provision.sh has made a requests directory on."""

    PROBE = 'docker() { echo "requests=${ISTOTA_REQUESTS_DIR-unset} $*"; }; compose ps'

    def test_it_is_added_only_when_the_requests_directory_exists(self, fx):
        shutil.copy(REPO / "docker" / "docker-compose.config-apply.yml", fx.src / "docker")

        without = _source(fx, self.PROBE)
        assert without.returncode == 0, without.stderr
        assert "docker-compose.config-apply.yml" not in without.stdout
        assert "requests=unset" in without.stdout

        (fx.stack / "requests").mkdir()
        with_dir = _source(fx, self.PROBE)
        assert with_dir.returncode == 0, with_dir.stderr
        assert f"-f {fx.src}/docker/docker-compose.config-apply.yml" in with_dir.stdout
        assert f"requests={fx.stack}/requests" in with_dir.stdout

    def test_a_checkout_without_the_file_is_not_given_it(self, fx):
        """A rollback to a release from before the applier."""
        (fx.stack / "requests").mkdir()
        result = _source(fx, self.PROBE)
        assert result.returncode == 0, result.stderr
        assert "config-apply" not in result.stdout

    def test_the_file_binds_the_requests_directory_into_web_alone(self):
        import yaml

        doc = yaml.safe_load((REPO / "docker" / "docker-compose.config-apply.yml").read_text())
        assert set(doc["services"]) == {"web"}
        web = doc["services"]["web"]
        assert web["environment"] == {"ISTOTA_CONFIG_APPLIER": "host"}
        assert len(web["volumes"]) == 1
        source, target = web["volumes"][0].rsplit(":", 1)
        assert target == "/data/requests"
        assert source.startswith("${ISTOTA_REQUESTS_DIR")

    def test_the_base_file_carries_no_applier(self):
        text = (REPO / "docker" / "docker-compose.yml").read_text()
        assert "ISTOTA_CONFIG_APPLIER" not in text
        assert "/data/requests" not in text

    def test_the_web_writes_where_the_bind_lands(self):
        from istota.config_editor import applier

        assert applier.DEFAULT_REQUESTS_DIR == "/data/requests"


class TestTheVpnStateComposeFile:
    """What the host says of the VPN reaches the readers through a bind that
    docker-compose.vpn-state.yml alone has, and istota-stack adds."""

    PROBE = 'docker() { echo "state=${ISTOTA_VPN_STATE_DIR-unset} $*"; }; compose ps'
    OVERLAY = REPO / "docker" / "docker-compose.vpn-state.yml"

    def test_it_is_added_only_when_the_directory_exists(self, fx):
        shutil.copy(self.OVERLAY, fx.src / "docker")
        without = _source(fx, self.PROBE)
        assert without.returncode == 0, without.stderr
        assert "vpn-state.yml" not in without.stdout and "state=unset" in without.stdout

        (fx.stack / "vpn").mkdir()
        with_dir = _source(fx, self.PROBE)
        assert with_dir.returncode == 0, with_dir.stderr
        assert f"-f {fx.src}/docker/docker-compose.vpn-state.yml" in with_dir.stdout
        assert f"state={fx.stack}/vpn " in with_dir.stdout

    def test_a_checkout_without_the_file_is_not_given_it(self, fx):
        """A rollback to a release from before it."""
        (fx.stack / "vpn").mkdir()
        result = _source(fx, self.PROBE)
        assert result.returncode == 0, result.stderr
        assert "vpn-state" not in result.stdout and "state=unset" in result.stdout

    def test_it_does_not_wait_for_the_vpn_to_be_on(self, fx):
        """Turning the VPN on must not be what recreates the daemon."""
        shutil.copy(self.OVERLAY, fx.src / "docker")
        (fx.stack / "vpn").mkdir()
        result = _source(fx, self.PROBE)
        assert "vpn-state.yml" in result.stdout and "docker-compose.vpn.yml" not in result.stdout

    def test_the_directory_is_bound_read_only_where_the_readers_look(self):
        import yaml

        from istota.sandbox.vpn_route import STATE_FILE

        services = yaml.safe_load(self.OVERLAY.read_text())["services"]
        assert set(services) == {"daemon", "web", "browser"}
        for name, service in services.items():
            assert service == {"volumes": [
                "${ISTOTA_VPN_STATE_DIR:?istota-stack sets ISTOTA_VPN_STATE_DIR}"
                f":{Path(STATE_FILE).parent}:ro"]}, name

    def test_no_other_compose_file_names_it(self):
        for path in sorted((REPO / "docker").glob("docker-compose*.yml")):
            if path != self.OVERLAY:
                assert "istota-vpn:" not in path.read_text(), path.name
                assert "ISTOTA_VPN_STATE_DIR" not in path.read_text(), path.name


class TestTheRcloneRcComposeFile:
    """#939. The mount's rc reaches the daemon only from
    docker-compose.rclone-rc.yml, which istota-stack adds only for the Nextcloud
    mount once provision.sh has made the socket directory and the password."""

    PROBE = ('docker() { echo "rc=${ISTOTA_RCLONE_RC_DIR-unset},'
             '${ISTOTA_RCLONE_RC_ENV-unset} $*"; }; compose ps')

    def _ready(self, fx, storage="nextcloud"):
        shutil.copy(REPO / "docker" / "docker-compose.rclone-rc.yml", fx.src / "docker")
        (fx.stack / "host.env").write_text(f"STORAGE={storage}\nINGRESS=local\n")
        (fx.stack / "rclone-rc").mkdir()
        (fx.stack / "rclone-rc.env").write_text("RCLONE_RC_USER=istota\nRCLONE_RC_PASS=x\n")

    def test_it_is_added_for_the_nextcloud_mount(self, fx):
        self._ready(fx)
        result = _source(fx, self.PROBE)
        assert result.returncode == 0, result.stderr
        assert f"-f {fx.src}/docker/docker-compose.rclone-rc.yml" in result.stdout
        assert f"rc={fx.stack}/rclone-rc,{fx.stack}/rclone-rc.env" in result.stdout

    @pytest.mark.parametrize("missing", ["storage", "dir", "env", "file"])
    def test_it_is_left_out_when_anything_is_missing(self, fx, missing):
        self._ready(fx, storage="local" if missing == "storage" else "nextcloud")
        if missing == "dir":
            (fx.stack / "rclone-rc").rmdir()
        elif missing == "env":
            (fx.stack / "rclone-rc.env").unlink()
        elif missing == "file":
            (fx.src / "docker" / "docker-compose.rclone-rc.yml").unlink()
        result = _source(fx, self.PROBE)
        assert result.returncode == 0, result.stderr
        assert "rclone-rc.yml" not in result.stdout
        assert "rc=unset,unset" in result.stdout

    def test_the_file_binds_the_rc_into_the_daemon_alone_read_only(self):
        import yaml

        from istota.nextcloud import rclone_rc

        doc = yaml.safe_load((REPO / "docker" / "docker-compose.rclone-rc.yml").read_text())
        assert set(doc["services"]) == {"daemon"}
        daemon = doc["services"]["daemon"]
        assert daemon["environment"] == {rclone_rc.RC_ENV_VAR: "1"}
        targets = {}
        for volume in daemon["volumes"]:
            source, target, mode = volume.rsplit(":", 2)
            assert mode == "ro"
            targets[target] = source
        assert targets == {
            str(rclone_rc.RC_SOCKET.parent): "${ISTOTA_RCLONE_RC_DIR:?istota-stack sets ISTOTA_RCLONE_RC_DIR}",
            str(rclone_rc.RC_CREDENTIALS): "${ISTOTA_RCLONE_RC_ENV:?istota-stack sets ISTOTA_RCLONE_RC_ENV}",
        }

    def test_nothing_else_names_the_rc(self):
        for name in ("docker-compose.yml", "docker-compose.config-apply.yml",
                     "docker-compose.browser-network.yml"):
            text = (REPO / "docker" / name).read_text()
            assert "rclone-rc" not in text and "istota-rclone" not in text, name


#: Arms the plugins tests add in front of the docker stub's own: the sync's
#: one-shot (its script names check-tree) fails on STUB_PLUGINS_RC, printing
#: STUB_PLUGINS_OUTPUT, and the two-service restart fails on
#: STUB_PLUGINS_RESTART_RC.
PLUGINS_ARMS = r"""  *" check-tree "*)
    [ -z "${STUB_PLUGINS_OUTPUT:-}" ] || echo "$STUB_PLUGINS_OUTPUT"
    exit "${STUB_PLUGINS_RC:-0}" ;;
  *" restart daemon web ") exit "${STUB_PLUGINS_RESTART_RC:-0}" ;;
"""

WHEEL = "example_plugin-0.1.0-py3-none-any.whl"


class TestPlugins:
    """`istota-stack plugins sync|status` (spec: external-skill-packages, Stage 5).

    `sync` refuses anything in `plugins/src/` but root's own wheels before any
    container starts, hashes them, and when the set changed runs one one-shot
    as uid 10001 that installs them into `plugins/installed/next`, checks the
    tree and renames it to `site`. Root writes `.synced` only after that
    succeeded and touches nothing under `installed/`. A change restarts the
    daemon and web, the two services that read plugins, and exits 2. Nothing
    here runs a container: the docker stub records argv."""

    @pytest.fixture
    def pl(self, fx):
        stub = Path(fx.env["PATH"].split(":")[0]) / "docker"
        write_stub(stub, DOCKER_STUB.replace('case "$args" in\n', 'case "$args" in\n' + PLUGINS_ARMS, 1))
        shutil.copy(REPO / "docker" / "docker-compose.plugins.yml", fx.src / "docker")
        for name in ("plugins", "plugins/src", "plugins/installed"):
            (fx.stack / name).mkdir()
            (fx.stack / name).chmod(0o755)
        wheel = fx.stack / "plugins" / "src" / WHEEL
        wheel.write_bytes(b"PK\x03\x04 example wheel")
        wheel.chmod(0o644)
        return fx

    @staticmethod
    def _src(fx) -> Path:
        return fx.stack / "plugins" / "src"

    @staticmethod
    def _synced(fx) -> Path:
        return fx.stack / "plugins" / ".synced"

    @staticmethod
    def _oneshots(fx) -> list[str]:
        return [c for c in fx.docker_calls() if " run --rm " in c and " check-tree " in c]

    @staticmethod
    def _restarts(fx) -> list[str]:
        return [c for c in fx.docker_calls() if re.search(r" restart( |$)", c)]

    @staticmethod
    def _ups(fx) -> list[str]:
        return [c for c in fx.docker_calls() if " up -d " in f"{c} "]

    # --- compose ---

    PROBE = 'docker() { echo "plugins=${ISTOTA_PLUGINS_DIR-unset} $*"; }; compose ps'

    def test_compose_adds_the_overlay_once_the_installed_tree_exists(self, fx):
        shutil.copy(REPO / "docker" / "docker-compose.plugins.yml", fx.src / "docker")
        without = _source(fx, self.PROBE)
        assert without.returncode == 0, without.stderr
        assert "docker-compose.plugins.yml" not in without.stdout
        assert "plugins=unset" in without.stdout

        (fx.stack / "plugins" / "installed").mkdir(parents=True)
        with_tree = _source(fx, self.PROBE)
        assert with_tree.returncode == 0, with_tree.stderr
        assert f"-f {fx.src}/docker/docker-compose.plugins.yml" in with_tree.stdout
        assert f"plugins={fx.stack}/plugins " in with_tree.stdout

    def test_a_checkout_without_the_file_is_not_given_it(self, fx):
        """A rollback to a release from before plugins."""
        (fx.stack / "plugins" / "installed").mkdir(parents=True)
        result = _source(fx, self.PROBE)
        assert result.returncode == 0, result.stderr
        assert "plugins.yml" not in result.stdout
        assert "plugins=unset" in result.stdout

    # --- refusals ---

    @pytest.mark.parametrize("entry", ["not-a-wheel", "symlink", "directory", "group-writable",
                                       "world-writable", "bad-name", "src-group-writable",
                                       "foreign-owner"])
    def test_a_bad_entry_is_refused_before_any_container(self, pl, entry):
        src = self._src(pl)
        if entry == "not-a-wheel":
            (src / "README.txt").write_text("notes\n")
        elif entry == "symlink":
            (src / "link-0.1.0-py3-none-any.whl").symlink_to(src / WHEEL)
        elif entry == "directory":
            (src / "dir-0.1.0-py3-none-any.whl").mkdir()
        elif entry == "group-writable":
            (src / WHEEL).chmod(0o664)
        elif entry == "world-writable":
            (src / WHEEL).chmod(0o646)
        elif entry == "bad-name":
            (src / "a b-0.1.0-py3-none-any.whl").write_bytes(b"PK")
            (src / "a b-0.1.0-py3-none-any.whl").chmod(0o644)
        elif entry == "src-group-writable":
            src.chmod(0o775)
        elif entry == "foreign-owner":
            # Every file then reads as somebody else's, as a file 10001 owns does to root.
            bindir = Path(pl.env["PATH"].split(":")[0])
            write_stub(bindir / "id", '#!/bin/sh\ncase "$1" in -u) echo 4242 ;; -un) echo other ;; esac\n')
        result = pl.run("plugins", "sync")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "update" not in result.stderr, result.stderr
        assert pl.docker_calls() == []
        assert not self._synced(pl).exists()

    def test_a_vm_without_the_layout_names_provision(self, fx):
        result = fx.run("plugins", "sync")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "provision.sh" in result.stderr
        assert fx.docker_calls() == []

    # --- the one-shot ---

    def test_a_change_runs_the_one_shot_writes_synced_and_exits_2(self, pl):
        result = pl.run("plugins", "sync")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "changed" in result.stdout.splitlines()
        [call] = self._oneshots(pl)
        assert " -e ISTOTA_SECRETS_DIR=/nonexistent " in call
        assert f" -v {pl.stack}/plugins/installed:/plugins-out " in call
        assert " --entrypoint istota-drop " in call
        assert f"-f {pl.src}/docker/docker-compose.plugins.yml" in call
        install = ("uv pip install --python /app/.venv/bin/python --no-deps --no-index --no-cache"
                   ' --target "$out/next" "$@"')
        check = '/app/.venv/bin/python -P -m istota.lib.skill_module check-tree "$out/next"'
        # uv leaves its lock in the target, mode 0666 (the image tier saw it).
        unlock = 'rm -f "$out/next/.lock"'
        assert install in call and check in call and unlock in call
        assert (call.index(install) < call.index(unlock) < call.index(check)
                < call.index('mv "$out/next" "$out/site"'))
        assert call.endswith(f"plugins-sync /app/plugins/src/{WHEEL}")
        assert re.fullmatch(r"[0-9a-f]{64}\n", self._synced(pl).read_text())

    def test_a_run_killed_between_the_two_renames_loses_no_tree(self, tmp_path):
        """The one-shot's own body, run here with its two absolute paths replaced.

        A run killed after `site` became `prev` and before `next` became `site`
        leaves the last good tree as `prev` alone. The next run puts it back
        before it removes anything, so a refused install still leaves a tree.
        """
        from tests.image import conftest as image_support

        out = tmp_path / "installed"
        (out / "prev").mkdir(parents=True)
        (out / "prev" / "marker").write_text("last good")
        refusing = tmp_path / "python"
        write_stub(refusing, "#!/bin/sh\nexit 1\n")
        script = image_support.plugins_sync_script()
        assert "out=/plugins-out" in script and "/app/.venv/bin/python" in script
        script = script.replace("out=/plugins-out", f"out={out}")
        script = script.replace("/app/.venv/bin/python", str(refusing))
        result = subprocess.run(
            ["sh", "-c", script, "plugins-sync"], capture_output=True, text=True, timeout=30,
        )
        assert result.returncode != 0, result.stdout + result.stderr
        assert (out / "site" / "marker").read_text() == "last good"
        assert not (out / "prev").exists()

    def test_an_unchanged_set_starts_nothing(self, pl):
        assert pl.run("plugins", "sync").returncode == 2
        pl.calls.unlink()
        again = pl.run("plugins", "sync")
        assert again.returncode == 0, again.stdout + again.stderr
        assert "unchanged" in again.stdout.splitlines()
        assert pl.docker_calls() == []

    def test_a_changed_wheel_is_a_change(self, pl):
        assert pl.run("plugins", "sync").returncode == 2
        first = self._synced(pl).read_text()
        (self._src(pl) / WHEEL).write_bytes(b"PK\x03\x04 a rebuilt wheel")
        result = pl.run("plugins", "sync")
        assert result.returncode == 2, result.stdout + result.stderr
        assert self._synced(pl).read_text() != first

    def test_force_runs_the_one_shot_on_an_unchanged_set(self, pl):
        assert pl.run("plugins", "sync").returncode == 2
        result = pl.run("plugins", "sync", "--force")
        assert result.returncode == 2, result.stdout + result.stderr
        assert len(self._oneshots(pl)) == 2

    def test_an_empty_source_builds_an_empty_tree_once(self, pl):
        (self._src(pl) / WHEEL).unlink()
        result = pl.run("plugins", "sync")
        assert result.returncode == 2, result.stdout + result.stderr
        [call] = self._oneshots(pl)
        assert call.endswith("plugins-sync")
        assert pl.run("plugins", "sync").returncode == 0

    def test_a_failed_one_shot_changes_nothing_root_owns_and_removes_nothing(self, pl):
        installed = pl.stack / "plugins" / "installed"
        (installed / "site").mkdir()
        (installed / "site" / "kept").write_text("the running tree\n")
        (installed / "next").mkdir()
        (installed / "next" / "left").write_text("a killed run's\n")
        self._synced(pl).write_text("earlier\n")
        result = pl.run("plugins", "sync", STUB_PLUGINS_RC="1",
                        STUB_PLUGINS_OUTPUT="example-plugin: declares no istota.skills entry point")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "declares no istota.skills entry point" in result.stderr
        assert self._synced(pl).read_text() == "earlier\n"
        assert (installed / "site" / "kept").is_file()
        assert (installed / "next" / "left").is_file()
        assert self._restarts(pl) == [] and self._ups(pl) == []
        assert "changed" not in result.stdout.splitlines()

    # --- the restart ---

    def test_a_running_stack_restarts_the_daemon_and_web_alone(self, pl):
        result = pl.run("plugins", "sync")
        assert result.returncode == 2, result.stdout + result.stderr
        restarts = self._restarts(pl)
        assert len(restarts) == 1 and restarts[0].endswith(" restart daemon web"), restarts
        ups = self._ups(pl)
        assert ups, "stack_up brings the overlay onto a stack started without it"
        calls = pl.docker_calls()
        assert calls.index(ups[-1]) < calls.index(restarts[0])

    def test_no_restart_restarts_nothing_and_leaves_the_owed_restart(self, pl):
        owed = pl.stack / ".restart-owed"
        owed.write_text("")
        result = pl.run("plugins", "sync", "--no-restart")
        assert result.returncode == 2, result.stdout + result.stderr
        assert self._restarts(pl) == [] and self._ups(pl) == []
        assert owed.exists()
        assert self._synced(pl).exists()

    def test_a_stopped_stack_stays_stopped(self, pl):
        result = pl.run("plugins", "sync", STUB_STACK_DOWN="1")
        assert result.returncode == 2, result.stdout + result.stderr
        assert self._restarts(pl) == [] and self._ups(pl) == []

    def test_a_failed_restart_is_1_with_the_install_kept(self, pl):
        result = pl.run("plugins", "sync", STUB_PLUGINS_RESTART_RC="1")
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._synced(pl).exists()
        assert "istota-stack up" in result.stderr

    # --- status, the lock, usage ---

    def test_status_lists_the_wheels_and_whether_they_are_synced(self, pl):
        before = pl.run("plugins", "status")
        assert before.returncode == 0, before.stdout + before.stderr
        assert before.stdout.splitlines() == [WHEEL, "not synced"]
        assert pl.run("plugins", "sync").returncode == 2
        after = pl.run("plugins", "status")
        assert after.stdout.splitlines() == [WHEEL, "synced"]

    def test_status_takes_no_lock(self, pl):
        held = HeldLock(pl.stack / ".stack.lock", "update")
        try:
            result = pl.run("plugins", "status", ISTOTA_STACK_LOCK_WAIT="0")
        finally:
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr
        assert pl.docker_calls() == []

    @pytest.mark.parametrize("args", [("plugins",), ("plugins", "install"), ("plugins", "sync", "--all"),
                                      ("plugins", "status", "--force")])
    def test_anything_else_is_a_usage_error(self, pl, args):
        result = pl.run(*args)
        assert result.returncode == 64, result.stdout + result.stderr
        assert pl.docker_calls() == []

    def test_the_usage_block_documents_both_and_the_exit_codes(self):
        usage = SCRIPT.read_text().split("# --- end usage ---")[0]
        assert "istota-stack plugins sync [--force] [--no-restart]" in usage
        entry = usage[usage.index("istota-stack plugins sync"):]
        entry = entry[:entry.index("#   istota-stack", 1)]
        for code in ("0", "2", "1"):
            assert re.search(rf"\b{code}\b", entry), code
        assert "istota-stack plugins status" in usage


def _path_python_reads_toml_1_1() -> bool:
    """Of the `python3` the script finds, which need not be the one running pytest."""
    probe = "import tomllib; tomllib.loads('a = {b = 1,}')"
    return subprocess.run(["python3", "-I", "-c", probe], capture_output=True).returncode == 0


@pytest.mark.skipif(_path_python_reads_toml_1_1(), reason="this machine's python3 reads TOML 1.1")
class TestAConfigThisMachineCannotRead:
    """The host's tomllib reads TOML 1.0 and the daemon TOML 1.1 (#1520), so a
    file the daemon runs on can fail here. Every reader then finds nothing, and
    the operator is told which line it is."""

    CONFIG = (
        '[vpn]\nenabled = true\n[brain.native]\n'
        'extra_headers = {"x-tenant" = "HEADER-SECRET",}\n'
    )
    PLACE = "config.toml could not be read on this machine (at line 4, column "

    @pytest.fixture
    def unread(self, fx):
        path = fx.stack / "config" / "config.toml"
        path.write_text(self.CONFIG)
        return fx

    @pytest.mark.parametrize(("text", "says"), [
        (CONFIG, "(at line 4, column "),
        ("a = 1\n[x]\nb = \n", "(at line 3, column "),
        ('a = "', "(at end of document)"),
        ("a = 1\n", ""),
        ("", ""),
    ])
    def test_the_reason_names_the_place_and_quotes_nothing(self, fx, text, says):
        (fx.stack / "config" / "config.toml").write_text(text)
        result = _source(fx, "config_unread")
        assert result.returncode == 0 and result.stderr == ""
        assert says in result.stdout and bool(result.stdout) == bool(says)
        assert "SECRET" not in result.stdout

    def test_no_file_is_no_reason(self, fx):
        assert _source(fx, "config_unread").stdout == ""

    @pytest.mark.parametrize("args", [
        ("vpn", "status"), ("vpn", "rotate"), ("vpn", "resume"), ("public-address", "status"),
    ])
    def test_a_verb_that_would_say_off_says_the_line(self, unread, args):
        result = unread.run(*args)
        assert result.returncode == 1
        assert self.PLACE in result.stderr
        assert "VPN:        off" not in result.stdout
        assert "SECRET" not in result.stdout + result.stderr

    def test_a_start_goes_on_and_warns(self, unread):
        result = _source(unread, (
            "ensure_data_dir() { :; }; ensure_secret_files() { :; }; up_with_what_starts() { echo started; }; "
            "remove_containers_of() { :; }; stack_up"
        ))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "started" in result.stdout
        assert result.stdout.count(self.PLACE) == 1

    def test_a_readable_config_starts_without_the_warning(self, fx):
        (fx.stack / "config" / "config.toml").write_text('bot_name = "Bot"\n')
        result = _source(fx, (
            "ensure_data_dir() { :; }; ensure_secret_files() { :; }; up_with_what_starts() { echo started; }; "
            "remove_containers_of() { :; }; stack_up"
        ))
        assert "started" in result.stdout and "could not be read" not in result.stdout

    def test_a_build_takes_claude_code_along(self, unread):
        """An image with it runs either config, and one without it may not run this one."""
        result = _source(unread, "needs_claude_code")
        assert (result.returncode, result.stdout) == (1, "")
        assert self.PLACE in result.stderr and "Traceback" not in result.stderr
        result = _source(
            unread, 'docker() { case " $* " in *" build "*) echo "icc=$INSTALL_CLAUDE_CODE" ;; esac; }; '
            "build_images v1",
        )
        assert "icc=1" in result.stdout, result.stdout + result.stderr

    #: A `docker` that says what a build is told about Node.
    NODE_BUILD = ('docker() { case " $* " in *" build "*) echo "node=$INSTALL_NODE" ;; esac; }; '
                  "build_images v1")

    def test_node_is_neither_needed_nor_not(self, unread):
        result = _source(unread, "needs_node")
        assert (result.returncode, result.stdout, result.stderr) == (1, "", "")

    @pytest.mark.parametrize(("host", "node"), [("", "1"), ("INSTALL_NODE=0\n", "0"), ("INSTALL_NODE=1\n", "1")])
    def test_a_build_takes_node_along_unless_host_env_says_no(self, unread, host, node):
        (unread.stack / "host.env").write_text(f"INGRESS=local\n{host}")
        result = _source(unread, self.NODE_BUILD)
        assert f"node={node}" in result.stdout, result.stdout + result.stderr
        assert result.stderr.count("could not be read") == 1

    def test_check_image_says_nothing_of_node(self, unread):
        result = _source(unread, "image_lacks_node v0", STUB_IMAGE_ENV=BARE_ENV)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")

    @pytest.mark.parametrize("node", [True, False])
    @pytest.mark.parametrize("env", [
        "ISTOTA_IMAGE=istota:v0-cc\n",
        # An update has cleared the image by now: the last tag's layer says.
        "ISTOTA_IMAGE=\nISTOTA_PREVIOUS_TAG=v-1\n",
    ])
    def test_a_layer_keeps_the_node_it_had_and_is_given_none(self, unread, env, node):
        (unread.stack / ".env").write_text(unread.env_text() + env)
        result = _source(unread, "if tag_wants_node v0; then echo yes; else echo no; fi",
                         STUB_IMAGE_ENV=BARE_ENV, STUB_IMAGE_ENV_CC=CC_NODE_ENV if node else CC_NO_NODE_ENV,
                         STUB_CC_IMAGES="istota:v0-cc istota:v-1-cc")
        assert (result.stdout.strip(), result.stderr) == ("yes" if node else "no", "")

    def test_with_no_layer_yet_node_is_not_added(self, unread):
        result = _source(unread, "if tag_wants_node v0; then echo yes; else echo no; fi", STUB_IMAGE_ENV=BARE_ENV)
        assert (result.stdout.strip(), result.stderr) == ("no", "")

    @pytest.mark.parametrize("node", [True, False])
    def test_local_layers_builds_nothing_again_over_it(self, unread, node):
        layer = CC_NODE_ENV if node else CC_NO_NODE_ENV
        (unread.stack / "host.env").write_text("INGRESS=local\nCLAUDE_CODE_VERSION=2.1.296\n")
        shutil.copytree(REPO / "docker" / "istota", unread.src / "docker" / "istota")
        (unread.stack / ".env").write_text(unread.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = unread.run("local-layers", STUB_IMAGE_ENV=BARE_ENV, STUB_IMAGE_ENV_CC=layer,
                            STUB_CC_IMAGES="istota:v0-cc")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [call for call in _layer_builds(unread) if "istota:v0-cc" in call] == []

    @pytest.mark.parametrize("front", [("--proxy",), ("--tunnel",)])
    def test_a_name_is_refused_before_anything_changes(self, public, front):
        """The daemon's parser takes the file, so the one-shot would go through and
        the tunnel's container be removed as one no config names."""
        public.verb("set", "istota.example.com", "--tunnel", stdin=_tunnel_token())
        config = public.fx.stack / "config" / "config.toml"
        config.write_text(config.read_text() + '[models.aliases]\nquick = {model = "example-model",}\n')
        line = config.read_text().count("\n")
        before = public.snapshot()
        result = public.verb("set", "istota.example.com", *front, stdin=_tunnel_token("second"))
        assert result.returncode == 78
        assert f"config.toml could not be read on this machine (at line {line}, column " in result.stderr
        assert "Nothing was changed." in result.stderr
        assert public.acts() == [] and public.snapshot() == before


class TestNeedsClaudeCode:
    """`needs_claude_code` reads a config path, or a plan's `config` table, so
    config-apply decides on the new config rather than the one on disk."""

    def test_a_linked_config_is_followed(self, fx):
        config = fx.stack / "config" / "config.toml"
        (fx.root / "elsewhere.toml").write_text('[brain]\nkind = "native"\n')
        config.unlink(missing_ok=True)
        config.symlink_to(fx.root / "elsewhere.toml")
        result = _source(fx, "needs_claude_code")
        assert (result.returncode, result.stdout.strip(), result.stderr) == (0, "0", "")

    @pytest.mark.parametrize(("kind", "expected"), [("native", "0"), ("claude_code", "1")])
    def test_it_reads_a_plan(self, fx, tmp_path, kind, expected):
        import json

        plan = tmp_path / "plan.json"
        plan.write_text(json.dumps({"meta": {}, "config": {"brain": {"kind": kind}}}))
        result = _source(fx, f'needs_claude_code "{plan}"')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == expected

    def test_it_defaults_to_the_config_on_disk(self, fx):
        assert _source(fx, "needs_claude_code").stdout.strip() == "0"
        (fx.stack / "config" / "config.toml").write_text('[brain]\nkind = "claude_code"\n')
        assert _source(fx, "needs_claude_code").stdout.strip() == "1"

    def test_an_explicit_install_claude_code_wins_in_a_build(self, fx):
        result = _source(
            fx, 'docker() { case " $* " in *" build "*) echo "icc=$INSTALL_CLAUDE_CODE" ;; esac; }; '
                'INSTALL_CLAUDE_CODE=1 build_images v0')
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "icc=1"


class TestLocalizeWorkspace:
    """`localize-workspace`: the offline move off the rclone mount.

    The copy, the config edit and the reindex are `istota workspace` verbs in
    one-shot containers, so what is held here is the order, what each step's
    exit code does to the next, and that host.env changes only after the copy
    and the config edit have both succeeded."""

    COPY = (
        "--entrypoint istota-drop daemon istota workspace localize "
        "--from /mnt/shared --to /data/workspace"
    )
    CHECK = (
        "--entrypoint istota-drop daemon istota workspace localize --check "
        "--from /mnt/shared --to /data/workspace"
    )
    NOTE = "--entrypoint istota-drop daemon istota workspace moved-note --from /mnt/shared"

    @pytest.fixture
    def mounted(self, fx):
        (fx.stack / "host.env").write_text("INGRESS=local\nSTORAGE=nextcloud\nRCLONE_REMOTE=nextcloud\n")
        provision = fx.src / "host" / "provision.sh"
        provision.parent.mkdir(parents=True, exist_ok=True)
        provision.write_text(PROVISION_STUB)
        provision.chmod(0o755)
        return fx

    @staticmethod
    def _index(calls: list[str], fragment: str) -> int:
        matches = [i for i, call in enumerate(calls) if fragment in call]
        assert matches, f"no call with {fragment!r}: {calls}"
        return matches[0]

    def test_the_steps_run_in_order(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        order = [
            self._index(calls, "istota workspace localize-config --check --workspace /data/workspace"),
            self._index(calls, self.CHECK),
            self._index(calls, " stop daemon web"),
            self._index(calls, f"{self.COPY} --scheduler-stopped"),
            self._index(calls, "config read-only=false"),
            self._index(calls, self.NOTE),
            self._index(calls, "provision ran"),
            self._index(calls, "up -d --remove-orphans"),
            self._index(calls, "exec -T daemon istota-drop istota workspace reindex --forget-root /mnt/shared"),
        ]
        assert order == sorted(order), calls
        host_env = (fx.stack / "host.env").read_text()
        assert "STORAGE=local\n" in host_env
        assert "RCLONE_REMOTE=nextcloud\n" in host_env and "INGRESS=local\n" in host_env
        assert "config.toml.pre-localize" in result.stdout

    def test_the_daemon_is_stopped_when_the_service_list_outruns_the_pipe(self, mounted):
        """ISSUE-736: a `grep -q` on `compose config --services` exits at
        `daemon`, the writer still has more than a pipe buffer to print and
        takes SIGPIPE, and under pipefail the match read as "no daemon"."""
        fx = mounted
        # Past a 64 KiB pipe buffer once printed, and under Linux's 128 KiB
        # limit on one environment string (MAX_ARG_STRLEN). Few long lines:
        # macOS's grep is quadratic in the number of services.
        filler = "".join(f"filler-{i:0193d}\\n" for i in range(500))
        result = fx.run("localize-workspace", STUB_SERVICES=f"daemon\\n{filler}web\\n")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(call.endswith(" stop daemon web") for call in fx.docker_calls()), fx.docker_calls()

    def test_the_lock_is_released_while_provision_runs_and_taken_back(self, mounted):
        """provision.sh can start istota-stack.service, whose `up` takes the
        stack lock: held through the move, that `up` would wait on its parent."""
        fx = mounted
        (fx.src / "host" / "provision.sh").write_text(
            "#!/bin/bash\n"
            "python3 -c 'import fcntl, sys\n"
            "f = open(sys.argv[1], \"a\")\n"
            "try:\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print(\"provision ran, lock free\")\n"
            "except BlockingIOError:\n"
            "    print(\"provision ran, lock held\")' \"$ISTOTA_STACK_DIR/.stack.lock\" >> \"$STUB_CALLS\"\n"
        )
        result = fx.run("localize-workspace")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "provision ran, lock free" in fx.docker_calls(), fx.docker_calls()
        assert (fx.stack / ".stack.lock").read_text().split() == ["localize-workspace"]

    def test_a_config_the_plan_owns_is_refused_before_anything_stops(self, mounted):
        fx = mounted
        from istota import apply
        (fx.stack / "config" / "config.toml").write_text(apply.CONFIG_HEADER + '[brain]\nkind = "native"\n')
        result = fx.run("localize-workspace", STUB_LOCALIZE_CHECK_RC="1")
        assert result.returncode == 1
        assert "--copy-only" in result.stderr and "istota_storage: local" in result.stderr
        calls = fx.docker_calls()
        assert not [c for c in calls if " stop " in f"{c} " or "workspace localize " in f"{c} "], calls
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()

    def test_copy_only_copies_and_changes_nothing_else(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--copy-only", STUB_LOCALIZE_CHECK_RC="1")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any(c.endswith(f"{self.COPY} --scheduler-stopped") for c in calls), calls
        assert not [c for c in calls if "localize-config" in c or "config read-only" in c or " up " in f"{c} "], calls
        assert "provision ran" not in calls
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()
        assert "change the plan" in result.stdout.lower()

    @pytest.mark.parametrize("rc", ["1", "3"])
    def test_a_failed_copy_leaves_the_config_and_host_env(self, mounted, rc):
        fx = mounted
        result = fx.run("localize-workspace", STUB_LOCALIZE_RC=rc)
        assert result.returncode == 1
        assert "--resume" in result.stderr and "istota-stack up" in result.stderr
        calls = fx.docker_calls()
        assert "config read-only=false" not in calls
        assert not [c for c in calls if " up " in f"{c} "], calls
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()

    def test_skipped_entries_stop_before_the_config_without_a_terminal(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", STUB_LOCALIZE_RC="2")
        assert result.returncode == 1
        assert "--accept-skipped" in result.stderr
        assert "config read-only=false" not in fx.docker_calls()
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()

    def test_skipped_entries_go_on_when_accepted(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--resume", "--accept-skipped", STUB_LOCALIZE_RC="2")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any(c.endswith(f"{self.COPY} --resume --scheduler-stopped") for c in calls), calls
        assert "config read-only=false" in calls
        assert "STORAGE=local\n" in (fx.stack / "host.env").read_text()

    def test_a_destination_with_files_is_refused_before_anything_stops(self, mounted):
        """ISSUE-722: the empty-destination refusal came from the copy, after
        `compose stop`, so a VM with leftovers in /data/workspace was left down."""
        fx = mounted
        result = fx.run("localize-workspace", STUB_LOCALIZE_DEST_RC="1")
        assert result.returncode == 1
        assert "nothing was stopped" in result.stderr
        calls = fx.docker_calls()
        assert any(c.endswith(self.CHECK) for c in calls), calls
        assert not [c for c in calls if " stop " in f"{c} " or c.endswith("--scheduler-stopped")], calls
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()

    def test_the_destination_check_is_asked_with_resume(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--resume")
        assert result.returncode == 0, result.stdout + result.stderr
        assert any(c.endswith(f"{self.CHECK} --resume") for c in fx.docker_calls()), fx.docker_calls()

    def test_copy_only_checks_the_destination_and_writes_no_note(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--copy-only", STUB_LOCALIZE_DEST_RC="1")
        assert result.returncode == 1
        assert not [c for c in fx.docker_calls() if " stop " in f"{c} "], fx.docker_calls()
        fx.calls.unlink()
        result = fx.run("localize-workspace", "--copy-only")
        assert result.returncode == 0, result.stdout + result.stderr
        assert not [c for c in fx.docker_calls() if "moved-note" in c], fx.docker_calls()

    @pytest.mark.parametrize("rc", ["1", "2", "3"])
    def test_a_copy_that_stops_writes_no_note(self, mounted, rc):
        """ISSUE-722: exit 2 wrote the note and then stopped before the config,
        so `istota-stack up` ran on the mount with a note saying edits there
        were ignored."""
        fx = mounted
        result = fx.run("localize-workspace", STUB_LOCALIZE_RC=rc)
        assert result.returncode == 1
        assert not [c for c in fx.docker_calls() if "moved-note" in c], fx.docker_calls()

    def test_no_note_skips_the_note(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--no-note")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert "config read-only=false" in calls
        assert not [c for c in calls if "moved-note" in c or "--no-note" in c], calls

    def test_a_failed_note_does_not_stop_the_move(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", STUB_NOTE_RC="2")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "WARNING" in result.stdout + result.stderr
        assert "STORAGE=local\n" in (fx.stack / "host.env").read_text()
        assert "provision ran" in fx.docker_calls()

    def test_a_dry_run_stops_nothing_and_writes_nothing(self, mounted):
        fx = mounted
        result = fx.run("localize-workspace", "--dry-run")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert any(c.endswith(f"{self.COPY} --dry-run") for c in calls), calls
        assert not [c for c in calls if " stop " in f"{c} " or "localize-config" in c], calls
        assert "STORAGE=nextcloud\n" in (fx.stack / "host.env").read_text()

    def test_a_local_install_has_nothing_to_move(self, fx):
        result = fx.run("localize-workspace")
        assert result.returncode == 1
        assert "STORAGE=nextcloud" in result.stderr
        assert fx.docker_calls() == []


class TestCompact:
    """`compact`: `istota memory compact` in a one-shot, and with --apply the
    stack stopped around it, since the one-shot cannot see the daemon's lock."""

    REPORT = "--entrypoint istota-drop daemon istota memory compact"
    APPLY = "--entrypoint istota-drop --name istota-memory-compact daemon istota memory compact --apply"
    REMOVE = "rm -f istota-memory-compact"

    @staticmethod
    def _one(calls: list[str], ending: str) -> int:
        matches = [i for i, call in enumerate(calls) if call.endswith(ending)]
        assert len(matches) == 1, f"{len(matches)} calls end with {ending!r}: {calls}"
        return matches[0]

    @staticmethod
    def _stops_and_ups(calls: list[str]) -> list[str]:
        return [c for c in calls if " stop " in f"{c} " or " up -d" in c or " down" in c]

    def _break(self, fx, arm: str) -> None:
        """A docker whose answer to one call is `arm`, a line of a case."""
        head = 'args=" $* "\n'
        assert DOCKER_STUB.count(head) == 1
        write_stub(Path(fx.env["PATH"].split(":")[0]) / "docker",
                   DOCKER_STUB.replace(head, f'{head}case "$args" in\n  {arm}\nesac\n'))

    @pytest.mark.parametrize("rc", [0, 1])
    def test_the_report_stops_nothing(self, fx, rc):
        result = fx.run("compact", STUB_COMPACT_RC=str(rc))
        assert result.returncode == rc, result.stdout + result.stderr
        assert "the compact report" in result.stdout
        calls = fx.docker_calls()
        self._one(calls, self.REPORT)
        assert self._stops_and_ups(calls) == [], calls
        assert not (fx.stack / ".stack.lock").exists()

    def test_apply_stops_the_writers_then_compacts_then_starts(self, fx):
        result = fx.run("compact", "--apply")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "the compact report" in result.stdout
        calls = fx.docker_calls()
        order = [self._one(calls, " stop daemon web"), self._one(calls, self.APPLY),
                 self._one(calls, " up -d --remove-orphans")]
        assert order == sorted(order), calls
        assert (fx.stack / ".stack.lock").read_text().split() == ["compact"]

    def test_the_sidecar_is_stopped_where_it_runs(self, fx):
        result = fx.run("compact", "--apply", STUB_SERVICES="daemon\\nweb\\nnginx\\nwhatsapp-baileys\\n")
        assert result.returncode == 0, result.stdout + result.stderr
        self._one(fx.docker_calls(), " stop daemon web whatsapp-baileys")

    def test_the_lock_is_held_while_it_compacts(self, fx):
        probe = (
            "python3 -c 'import fcntl, sys\n"
            "f = open(sys.argv[1], \"a\")\n"
            "try:\n"
            "    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print(\"free\")\n"
            "except BlockingIOError:\n"
            "    print(\"held\")' \"$ISTOTA_STACK_DIR/.stack.lock\""
        )
        result = fx.run("compact", "--apply", STUB_COMPACTING=probe)
        assert result.returncode == 0, result.stdout + result.stderr
        assert Path(f"{fx.calls}.compacting").read_text().split() == ["held"]

    @pytest.mark.parametrize("rc", [1, 2, 137])
    def test_a_refusal_or_a_failure_still_starts_the_stack(self, fx, rc):
        result = fx.run("compact", "--apply", STUB_COMPACT_RC=str(rc))
        assert result.returncode == rc, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert self._one(calls, self.APPLY) < self._one(calls, " up -d --remove-orphans"), calls

    @pytest.mark.parametrize("rc,expected", [(0, 1), (2, 2)])
    def test_a_start_that_fails_names_up(self, fx, rc, expected):
        result = fx.run("compact", "--apply", STUB_COMPACT_RC=str(rc), STUB_UP_RC="1")
        assert result.returncode == expected, result.stdout + result.stderr
        assert "the stack did not start" in result.stderr and "`istota-stack up`" in result.stderr

    def test_a_start_that_is_refused_names_up(self, fx):
        """A held stack with no rules in: `up` ends there, and not this verb."""
        (fx.stack / ".egress-hold").write_text("1\n")
        result = fx.run("compact", "--apply", ISTOTA_EGRESS_HOLD_BIN="/nonexistent")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "the stack did not start" in result.stderr and "`istota-stack up`" in result.stderr
        assert not [c for c in fx.docker_calls() if " up -d" in c]

    @staticmethod
    def _signalled(fx, *signals: int, **env: str):
        """Run it, and send each signal once the marker of its step is there:
        first while it compacts, then while the stack starts."""
        compacting, starting = Path(f"{fx.calls}.at-work"), Path(f"{fx.calls}.starting")
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "compact", "--apply"], text=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**fx.env, "STUB_COMPACTING": f'touch "{compacting}"; exec sleep 30', **env},
        )
        began = time.monotonic()
        for number, marker in zip(signals, (compacting, starting)):
            while not marker.exists():
                if proc.poll() is not None or time.monotonic() - began > 60:
                    proc.kill()
                    raise AssertionError(f"never reached {marker.name}: {proc.communicate()}")
                time.sleep(0.05)
            proc.send_signal(number)
        sent = time.monotonic()
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out + err, time.monotonic() - sent

    @pytest.mark.parametrize("number,code", [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)])
    def test_an_interrupt_ends_the_container_and_starts_the_stack(self, fx, number, code):
        rc, output, elapsed = self._signalled(fx, number)
        assert rc == code, output
        assert elapsed < 20, f"it waited {elapsed:.0f}s for the container"
        assert "compact was interrupted" in output
        calls = fx.docker_calls()
        removed = calls.index(self.REMOVE, self._one(calls, self.APPLY))
        assert removed < self._one(calls, " up -d --remove-orphans"), calls

    def test_a_second_interrupt_does_not_cut_the_start_short(self, fx):
        self._break(fx, '*" up -d "*) touch "$STUB_CALLS.starting"; sleep 2; echo started >> "$STUB_CALLS"; exit 0 ;;')
        rc, output, _ = self._signalled(fx, signal.SIGTERM, signal.SIGTERM)
        assert rc == 143, output
        assert "started" in fx.docker_calls()
        assert "the stack did not start" not in output

    def test_a_reader_that_went_away_does_not_stop_the_start(self, fx):
        """`compact --apply 2>&1 | tee log`, then Ctrl-C: tee goes too, and
        compose ends on the first progress line it cannot write."""
        self._break(fx, '*" up -d "*) echo up >&2 || exit 255; echo up || exit 255; '
                        'echo started >> "$STUB_CALLS"; exit 0 ;;')
        compacting = Path(f"{fx.calls}.at-work")
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "compact", "--apply"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**fx.env, "STUB_COMPACTING": f'touch "{compacting}"; exec sleep 30'},
        )
        began = time.monotonic()
        while not compacting.exists():
            assert proc.poll() is None and time.monotonic() - began < 60, "never compacted"
            time.sleep(0.05)
        proc.stdout.close()
        proc.stderr.close()
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=60) == 130
        assert "started" in fx.docker_calls()

    def test_a_stack_that_was_down_stays_down(self, fx):
        result = fx.run("compact", "--apply", STUB_STACK_DOWN="1", STUB_COMPACT_RC="2")
        assert result.returncode == 2, result.stdout + result.stderr
        calls = fx.docker_calls()
        self._one(calls, self.APPLY)
        assert not [c for c in calls if " up -d" in c], calls
        assert "was not running" in result.stdout

    @pytest.mark.parametrize("arm", [
        '*" config --services "*) exit 1 ;;', '*" ps -q daemon "*) exit 1 ;;',
    ])
    def test_a_docker_that_does_not_answer_stops_nothing(self, fx, arm):
        self._break(fx, arm)
        result = fx.run("compact", "--apply")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "nothing was stopped" in result.stderr and "starting the stack" not in result.stdout
        calls = fx.docker_calls()
        assert self._stops_and_ups(calls) == [] and not [c for c in calls if "memory compact" in c], calls

    def test_a_stop_that_fails_compacts_nothing_and_starts_the_stack(self, fx):
        self._break(fx, '*" stop daemon web "*) exit 1 ;;')
        result = fx.run("compact", "--apply")
        assert result.returncode == 1, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert not [c for c in calls if "memory compact" in c], calls
        self._one(calls, " up -d --remove-orphans")

    @pytest.mark.parametrize("args", [("--force",), ("--apply", "--force"), ("apply",), ("",)])
    def test_anything_else_is_a_usage_error(self, fx, args):
        result = fx.run("compact", *args)
        assert result.returncode == 64
        assert "istota-stack compact [--apply]" in result.stderr
        assert fx.docker_calls() == []

    @pytest.mark.parametrize("args", [(), ("--apply",)])
    def test_a_stack_never_set_up_has_nothing_to_compact(self, fx, args):
        (fx.stack / "config" / "config.toml").unlink()
        result = fx.run("compact", *args)
        assert result.returncode == 1
        assert "config.toml" in result.stderr
        assert fx.docker_calls() == []

    def test_every_service_that_mounts_the_database_is_stopped(self):
        import yaml

        writers = re.search(r'^STACK_WRITERS="([^"]*)"$', SCRIPT.read_text(), re.M).group(1).split()
        mounts: dict[str, set[str]] = {}
        for path in sorted((REPO / "docker").glob("docker-compose*.yml")):
            for name, service in (yaml.safe_load(path.read_text()).get("services") or {}).items():
                for volume in service.get("volumes") or []:
                    target = volume["target"] if isinstance(volume, dict) else re.sub(r":r[ow]$", "", volume).rsplit(":", 1)[1]
                    if target.rstrip("/") in ("/data", "/data/db"):
                        mounts.setdefault(name, set()).add(target)
        assert set(mounts) == {"daemon", "web"}
        assert set(mounts) <= set(writers)


NATIVE_CONFIG = '[brain]\nkind = "native"\n'
STAGED_ENV = "COMPOSE_PROFILES=browser\nISTOTA_SECRETS_DIR=./secrets\n"
STAGED_HOST_ENV = "STORAGE=local\nINGRESS=local\nRCLONE_REMOTE=\n"
CODE = re.compile(r"[0-9A-HJKMNP-TV-Z]{5}(?:-[0-9A-HJKMNP-TV-Z]{5}){3}")


def _finished(**env: str) -> dict:
    """What a setup server that reached Finish leaves: the config, the staged
    env files and the marker."""
    return {"STUB_SETUP_DONE": "1", "STUB_CONFIG": NATIVE_CONFIG,
            "STUB_STAGED_ENV": STAGED_ENV, "STUB_STAGED_HOST_ENV": STAGED_HOST_ENV, **env}


@pytest.fixture
def web(fx) -> Fixture:
    """A VM after `update`, before any config. Ownership is root's to change,
    so `install -o` and `chown` are stubs that drop or record it; `ip` answers
    the route lookup; `systemctl` records."""
    bindir = Path(fx.env["PATH"].split(":")[0])
    real_install = shutil.which("install")
    write_stub(bindir / "install",
        "#!/bin/bash\nargs=()\n"
        'while [ $# -gt 0 ]; do case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac; done\n'
        f'exec {real_install} "${{args[@]}}"\n'
    )
    write_stub(bindir / "chown", '#!/bin/bash\necho "chown $*" >> "$STUB_CALLS"\n')
    write_stub(bindir / "systemctl", '#!/bin/bash\necho "systemctl $*" >> "$STUB_CALLS"\n')
    write_stub(bindir / "ip",
        "#!/bin/bash\n"
        'case "$*" in\n'
        '  "-4 route get "*) [ -n "${STUB_IP4:-}" ] || exit 2; echo "1.1.1.1 via 10.0.0.1 dev eth0 src $STUB_IP4 uid 0" ;;\n'
        '  "-6 route get "*) [ -n "${STUB_IP6:-}" ] || exit 2; echo "2606:4700:4700::1111 from :: via fe80::1 dev eth0 src $STUB_IP6 metric 1024" ;;\n'
        "esac\n"
    )
    (fx.stack / "config" / "config.toml").unlink()
    fx.env["STUB_IP4"] = "203.0.113.5"
    return fx


def _staged(fx: Fixture) -> Path:
    return Path(f"{fx.calls}.staging")


def _setup_call(fx: Fixture) -> str:
    return next(call for call in fx.docker_calls() if " setup --web " in f"{call} ")


def _x509(cert: Path, *args: str) -> str:
    return subprocess.run(["openssl", "x509", "-in", str(cert), "-noout", *args],
                          capture_output=True, text=True, check=True).stdout


needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


@needs_openssl
class TestSetupWebRefuses:
    def test_a_config_in_place_is_refused_before_anything(self, web):
        (web.stack / "config" / "config.toml").write_text(NATIVE_CONFIG)
        result = web.run("setup", "--web")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "already set up" in result.stderr
        assert "istota-stack setup --force" in result.stderr
        assert web.docker_calls() == []
        assert not (web.stack / ".setup").exists()

    def test_the_refusal_names_the_browser_re_run(self, web):
        (web.stack / "config" / "config.toml").write_text(NATIVE_CONFIG)
        result = web.run("setup", "--web")
        assert "istota-stack setup --web --force" in result.stderr

    def test_force_with_no_config_has_nothing_to_change(self, web):
        result = web.run("setup", "--web", "--force")
        assert result.returncode == 1
        assert "nothing to change" in result.stderr
        assert "istota-stack setup --web`" in result.stderr
        assert web.docker_calls() == []
        assert not (web.stack / "backups").exists()

    def test_an_unknown_argument_is_a_usage_error(self, web):
        result = web.run("setup", "--web", "--yes")
        assert result.returncode == 64
        assert web.docker_calls() == []

    def test_a_second_run_is_refused_while_the_first_serves(self, web):
        result = web.run("setup", "--web", **_finished(STUB_DURING=f'bash "{SCRIPT}" setup --web'))
        assert result.returncode == 0, result.stdout + result.stderr
        during = Path(f"{web.calls}.during").read_text()
        assert "a setup is already running" in during and during.endswith("rc=1\n"), during
        # The refused run left the first one's files alone: it went on to finish.
        assert "systemctl enable --now istota-stack" in web.docker_calls()
        assert len([c for c in web.docker_calls() if " setup --web " in f"{c} "]) == 1

    def test_another_verb_holding_the_stack_lock_refuses_at_once(self, web):
        """A setup --web can hold the lock for an hour, so it never queues
        behind another verb either: it refuses straight away, naming it."""
        held = HeldLock(web.stack / ".stack.lock", "update")
        try:
            started = time.monotonic()
            result = web.run("setup", "--web", ISTOTA_STACK_LOCK_WAIT="30", **_finished())
            elapsed = time.monotonic() - started
        finally:
            held.release()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "istota-stack update" in result.stderr
        assert elapsed < 15
        assert web.docker_calls() == []
        assert not (web.stack / ".setup").exists()

    def test_up_without_a_config_names_both_ways_in(self, web):
        result = web.run("up")
        assert result.returncode == 1
        assert "istota-stack setup --web" in result.stderr
        assert "systemctl start istota-setup" in result.stderr


@needs_openssl
class TestSetupWebMints:
    """Root mints the code and the certificate in its own .setup/, prints from
    there, and hands uid 10001 read-only copies in staging."""

    def test_the_code_and_certificate_are_root_s_and_the_copies_read_only(self, web):
        result = web.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr

        setup_dir = Path(f"{web.calls}.setup-dir")
        assert setup_dir.stat().st_mode & 0o777 == 0o700
        for name in ("code", "cert.pem", "key.pem", "instructions"):
            assert (setup_dir / name).stat().st_mode & 0o777 == 0o600, name
        code = (setup_dir / "code").read_text().strip()
        assert CODE.fullmatch(code), code

        staged = _staged(web)
        for name in ("setup-code", "cert.pem", "key.pem"):
            assert (staged / name).stat().st_mode & 0o777 == 0o400, name
        assert (staged / "setup-code").read_text().strip() == code
        assert (staged / "cert.pem").read_bytes() == (setup_dir / "cert.pem").read_bytes()
        calls = web.docker_calls()
        staging = re.search(r" -v (\S+):/vm ", _setup_call(web)).group(1)
        assert calls.index(f"chown -R 10001:10001 {staging}") < calls.index(_setup_call(web))
        assert calls.index(_setup_call(web)) < calls.index(f"chown root:root {staging}")

    def test_the_instructions_carry_the_address_code_and_fingerprint(self, web):
        result = web.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        setup_dir = Path(f"{web.calls}.setup-dir")
        code = (setup_dir / "code").read_text().strip()
        cert = setup_dir / "cert.pem"
        fingerprint = _x509(cert, "-fingerprint", "-sha256").split("=", 1)[1].strip()
        instructions = (setup_dir / "instructions").read_text()

        assert f"  https://203.0.113.5/istota/setup#code={code}\n" in instructions
        assert f"  {fingerprint}\n" in instructions
        assert f"Setup code (if you open the page some other way): {code}" in instructions
        assert instructions in result.stdout
        assert "CN=istota-setup" in _x509(cert, "-subject").replace(" ", "")
        assert "IP Address:203.0.113.5" in _x509(cert, "-ext", "subjectAltName")

    def test_a_domain_in_host_env_is_offered_and_named_in_the_certificate(self, web):
        (web.stack / "host.env").write_text("INGRESS=local\nDOMAIN=istota.example.com\n")
        assert web.run("setup", "--web", **_finished()).returncode == 0
        setup_dir = Path(f"{web.calls}.setup-dir")
        code = (setup_dir / "code").read_text().strip()
        assert f"https://istota.example.com/istota/setup#code={code}" in (setup_dir / "instructions").read_text()
        assert "DNS:istota.example.com" in _x509(setup_dir / "cert.pem", "-ext", "subjectAltName")

    def test_an_ipv6_only_machine_gets_a_bracketed_address(self, web):
        result = web.run("setup", "--web", **_finished(STUB_IP4="", STUB_IP6="2001:db8::5"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "https://[2001:db8::5]/istota/setup#code=" in result.stdout
        # An IPv4 publish would not answer the address it printed.
        assert " -p [::]:443:8443 " in _setup_call(web)

    def test_it_publishes_443_to_the_server_with_the_config_open(self, web):
        assert web.run("setup", "--web", **_finished()).returncode == 0
        call = _setup_call(web)
        assert re.search(
            r"run --rm --no-deps -T --entrypoint istota-drop --name istota-setup-web -p 0\.0\.0\.0:443:8443 "
            r"-e ISTOTA_SECRETS_DIR=/nonexistent "
            rf"-v \S+/\.setup\.\w+:/vm -v {re.escape(str(web.stack))}/secrets:/vm/secrets "
            r"daemon istota setup --web --vm-dir /vm$", call), call
        assert "read-only=false" in web.docker_calls()

    def test_the_publish_address_can_be_moved(self, web):
        result = web.run("setup", "--web", **_finished(ISTOTA_SETUP_PUBLISH="0.0.0.0:8443"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert " -p 0.0.0.0:8443:8443 " in _setup_call(web)
        assert "https://203.0.113.5:8443/istota/setup#code=" in result.stdout

    def test_a_malformed_publish_address_is_refused(self, web):
        result = web.run("setup", "--web", ISTOTA_SETUP_PUBLISH="443")
        assert result.returncode == 1
        assert "ISTOTA_SETUP_PUBLISH" in result.stderr
        assert web.docker_calls() == []


class TestSetupWebLocal:
    def test_local_is_plain_http_on_loopback_with_no_certificate(self, web):
        result = web.run("setup", "--web", "--local", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        call = _setup_call(web)
        assert " -p 127.0.0.1:8080:8080 " in call
        assert call.endswith("daemon istota setup --web --vm-dir /vm --local")
        staged = _staged(web)
        assert (staged / "setup-code").exists()
        assert not (staged / "cert.pem").exists() and not (staged / "key.pem").exists()
        code = (staged / "setup-code").read_text().strip()
        assert f"  http://127.0.0.1:8080/istota/setup#code={code}\n" in result.stdout
        assert "fingerprint" not in result.stdout

    def test_local_publishes_on_the_port_lima_forwards(self, web):
        (web.stack / "host.env").write_text("STORAGE=host-folder\nINGRESS=local\nLOCAL_FORWARD_PORT=8181\n")
        result = web.run("setup", "--web", "--local", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        assert " -p 127.0.0.1:8181:8080 " in _setup_call(web)
        code = (_staged(web) / "setup-code").read_text().strip()
        assert f"  http://127.0.0.1:8181/istota/setup#code={code}\n" in result.stdout

    @pytest.mark.parametrize("value", ["", "0", "eighty"])
    def test_no_usable_forward_keeps_8080(self, web, value):
        (web.stack / "host.env").write_text(f"INGRESS=local\nLOCAL_FORWARD_PORT={value}\n")
        assert web.run("setup", "--web", "--local", **_finished()).returncode == 0
        assert " -p 127.0.0.1:8080:8080 " in _setup_call(web)

    def test_an_explicit_publish_wins_over_the_forward(self, web):
        (web.stack / "host.env").write_text("INGRESS=local\nLOCAL_FORWARD_PORT=8181\n")
        result = web.run("setup", "--web", "--local", **_finished(ISTOTA_SETUP_PUBLISH="127.0.0.1:9090"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert " -p 127.0.0.1:9090:8080 " in _setup_call(web)


@needs_openssl
class TestSetupWebUnfinished:
    """Without setup-done nothing reaches the host: the server may have stopped
    anywhere, and only the marker says the first admin exists."""

    def test_a_failed_run_changes_neither_env_file_and_cleans_up(self, web):
        env_before = web.env_text()
        host_before = (web.stack / "host.env").read_text()
        result = web.run("setup", "--web", STUB_SETUP_RC="1", STUB_CONFIG=NATIVE_CONFIG,
                         STUB_STAGED_ENV="COMPOSE_PROFILES=evil\n")
        assert result.returncode == 1, result.stdout + result.stderr
        assert web.env_text() == env_before
        assert (web.stack / "host.env").read_text() == host_before
        assert not (web.stack / ".setup").exists()
        assert list(web.stack.glob(".setup.*")) == []
        assert _unit_changes(web) == []
        assert "setup did not finish; nothing was installed on the host" in result.stdout
        assert f"{web.stack}/config/config.toml" in result.stdout
        assert "ISTOTA_SETUP_PUBLISH" in result.stdout

    def test_a_clean_exit_without_the_marker_is_still_a_failure(self, web):
        env_before = web.env_text()
        result = web.run("setup", "--web", STUB_SETUP_RC="0")
        assert result.returncode == 1
        assert web.env_text() == env_before

    def test_a_timeout_says_so_and_keeps_its_code(self, web):
        result = web.run("setup", "--web", STUB_SETUP_RC="3")
        assert result.returncode == 3
        assert "timed out" in result.stdout
        assert "Run `istota-stack setup --web` again" in result.stdout
        assert not (web.stack / ".setup").exists()

    def test_a_lockout_says_to_run_again_and_keeps_its_code(self, web):
        result = web.run("setup", "--web", STUB_SETUP_RC="4")
        assert result.returncode == 4
        assert "too many wrong setup codes" in result.stdout
        assert "istota-stack setup --web" in result.stdout
        assert not (web.stack / ".setup").exists()

    def test_a_secret_written_before_the_failure_is_named(self, web):
        secret = web.stack / "secrets" / "istota_brain_native_api_key"
        result = web.run("setup", "--web", STUB_SETUP_RC="1",
                         STUB_DURING=f'sleep 1; echo key > "{secret}"')
        assert result.returncode == 1, result.stdout + result.stderr
        assert f"{secret} before it stopped" in result.stdout


@needs_openssl
class TestSetupWebFinished:
    def test_the_staged_files_are_installed_and_the_stack_started(self, web):
        result = web.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        assert web.env_text() == STAGED_ENV + "ISTOTA_TAG=v0\n"
        assert (web.stack / "host.env").read_text() == STAGED_HOST_ENV
        calls = web.docker_calls()
        assert calls.index("systemctl enable --now istota-stack") > calls.index(_setup_call(web))
        assert not (web.stack / ".setup").exists()
        assert list(web.stack.glob(".setup.*")) == []

    def test_a_linked_marker_is_not_a_finished_setup(self, web, tmp_path):
        """setup-done is uid 10001's; a link is not the file the server writes."""
        elsewhere = tmp_path / "marker"
        elsewhere.touch()
        result = web.run("setup", "--web", STUB_CONFIG=NATIVE_CONFIG, STUB_DURING=(
            f'ln -s "{elsewhere}" "$(ls -d "{web.stack}"/.setup.*)/setup-done"'))
        assert result.returncode == 1, result.stdout + result.stderr
        assert "rc=0" in Path(f"{web.calls}.during").read_text()
        assert _unit_changes(web) == []

    def test_an_image_the_new_profile_needs_is_built_alone(self, web):
        result = web.run("setup", "--web", **_finished(
            STUB_SERVICES="daemon\\nweb\\nnginx\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0"))
        assert result.returncode == 0, result.stdout + result.stderr
        calls = web.docker_calls()
        builds = [call for call in calls if " build " in f"{call} "]
        assert len(builds) == 1 and builds[0].endswith(" build browser"), builds
        assert calls.index(builds[0]) < calls.index("systemctl enable --now istota-stack")

    def test_claude_code_rebuilds_every_image(self, web):
        result = web.run("setup", "--web", **_finished(
            STUB_CONFIG='[brain]\nkind = "claude_code"\n',
            STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0",
            STUB_SERVICES="daemon\\nweb\\nnginx\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0"))
        assert result.returncode == 0, result.stdout + result.stderr
        builds = [call for call in web.docker_calls() if " build " in f"{call} "]
        assert len(builds) == 1 and builds[0].endswith(" build daemon browser"), builds

    def test_nothing_missing_builds_nothing(self, web):
        assert web.run("setup", "--web", **_finished()).returncode == 0
        assert not [call for call in web.docker_calls() if " build " in f"{call} "]

    DESKTOP_HOST_ENV = STAGED_HOST_ENV + "ISTOTA_DESKTOP_APP=1\n"

    def test_on_the_desktop_app_claude_code_is_the_local_layer(self, web):
        """The app's images came from the release's archive, built without
        Claude Code; a full build would fetch everything again. The layer is
        Claude Code on the loaded image, and the browser the Chrome layer."""
        result = web.run("setup", "--web", **_finished(
            STUB_STAGED_HOST_ENV=self.DESKTOP_HOST_ENV,
            STUB_CONFIG='[brain]\nkind = "claude_code"\n',
            STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296",
            STUB_IMAGE_ENV_CC=CC_ENV,
            STUB_SERVICES="daemon\\nweb\\nnginx\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0"))
        assert result.returncode == 0, result.stdout + result.stderr
        calls = web.docker_calls()
        assert not [call for call in calls if call.endswith((" build daemon browser", " build browser"))]
        layers = _layer_builds(web)
        assert layers[0] == "build --build-arg CLAUDE_CODE_VERSION=2.1.296 -t istota:v0-cc -"
        assert layers[1].startswith("build --build-arg BROWSER_BASE=istota-browser-base:v0 --target chrome")
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in web.env_text()
        assert calls.index(layers[0]) < calls.index("systemctl enable --now istota-stack")

    def test_on_the_desktop_app_a_failed_layer_does_not_stop_the_start(self, web):
        """No network at first launch: the layer is reported, retried later,
        and the stack runs on the release's own image meanwhile."""
        result = web.run("setup", "--web", **_finished(
            STUB_STAGED_HOST_ENV=self.DESKTOP_HOST_ENV,
            STUB_CONFIG='[brain]\nkind = "claude_code"\n',
            STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296",
            STUB_BUILD_FAIL="istota:v0-cc"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "local-layers" in result.stdout + result.stderr
        assert "systemctl enable --now istota-stack" in web.docker_calls()
        assert "ISTOTA_IMAGE=istota:v0-cc" not in web.env_text()

    def test_on_the_desktop_app_nothing_lacking_builds_nothing(self, web):
        assert web.run("setup", "--web", **_finished(STUB_STAGED_HOST_ENV=self.DESKTOP_HOST_ENV)).returncode == 0
        assert not [call for call in web.docker_calls() if " build " in f"{call} "]
        assert _layer_builds(web) == []

    def test_a_failed_build_stops_before_the_start(self, web):
        result = web.run("setup", "--web", **_finished(
            STUB_SERVICES="daemon\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0", STUB_BUILD_RC="1"))
        assert result.returncode == 1
        assert "config is in place" in result.stderr
        assert _unit_changes(web) == []
        assert not (web.stack / ".setup").exists()

    @pytest.fixture
    def with_provision(self, web):
        script = web.src / "host" / "provision.sh"
        script.parent.mkdir()
        script.write_text(PROVISION_STUB)
        script.chmod(0o755)
        return web

    def test_changed_host_inputs_are_provisioned_before_the_start(self, with_provision):
        fx = with_provision
        (fx.stack / ".provisioned").write_text("digest-of-the-update\n")
        result = fx.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        calls = fx.docker_calls()
        assert calls.index("provision ran") < calls.index("systemctl enable --now istota-stack")

    def test_unchanged_host_inputs_are_not_provisioned_again(self, with_provision):
        fx = with_provision
        (fx.stack / ".provisioned").write_text(f"digest-{fx.head()}\n")
        result = fx.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        assert "provision ran" not in fx.docker_calls()
        assert "systemctl enable --now istota-stack" in fx.docker_calls()

    def test_a_failed_provision_does_not_start_the_stack(self, with_provision):
        fx = with_provision
        result = fx.run("setup", "--web", **_finished(STUB_PROVISION_RC="1"))
        assert result.returncode == 1
        assert "provision.sh failed" in result.stderr
        assert _unit_changes(fx) == []


#: Runs `istota-stack up` as the unit's ExecStart would, with no wait: an `up`
#: that inherited the caller's held lock fails at once instead of hanging.
STACK_UP_PROBE = f'ISTOTA_STACK_LOCK_WAIT=0 bash "{SCRIPT}" up >/dev/null 2>&1; echo "up rc=$?" >> "$STUB_CALLS"\n'


@needs_openssl
class TestSetupWebReleasesTheStackLock:
    """setup --web holds the stack lock, and both of its last steps start
    `istota-stack up`: provision.sh directly, `systemctl enable --now` through
    the unit. Neither may wait on the lock its caller still holds."""

    def test_before_the_unit_is_started(self, web):
        write_stub(
            Path(web.env["PATH"].split(":")[0]) / "systemctl",
            '#!/bin/bash\necho "systemctl $*" >> "$STUB_CALLS"\n'
            'if [ "$*" = "enable --now istota-stack" ]; then ' + STACK_UP_PROBE.rstrip("\n") + "; fi\n")
        result = web.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        calls = web.docker_calls()
        assert "up rc=0" in calls, calls
        assert calls.index("systemctl enable --now istota-stack") < calls.index("up rc=0")

    def test_before_provision_sh(self, web):
        script = web.src / "host" / "provision.sh"
        script.parent.mkdir()
        script.write_text(
            "#!/bin/bash\n"
            'if [ "${1:-}" = "--digest" ]; then echo new; exit 0; fi\n'
            'echo "provision ran" >> "$STUB_CALLS"\n' + STACK_UP_PROBE)
        script.chmod(0o755)
        result = web.run("setup", "--web", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        calls = web.docker_calls()
        assert calls.index("provision ran") < calls.index("up rc=0"), calls
        assert calls.index("up rc=0") < calls.index("systemctl enable --now istota-stack")


@needs_openssl
class TestSetupCode:
    def test_with_no_setup_it_says_so(self, web):
        result = web.run("setup-code")
        assert result.returncode == 1
        assert "no setup in progress" in result.stderr

    def test_files_a_dead_run_left_are_not_a_setup_in_progress(self, web):
        setup_dir = web.stack / ".setup"
        setup_dir.mkdir()
        (setup_dir / "lock").touch()
        (setup_dir / "instructions").write_text("stale\n")
        result = web.run("setup-code")
        assert result.returncode == 1
        assert "no setup in progress" in result.stderr

    def test_during_a_setup_it_prints_the_instructions(self, web):
        result = web.run("setup", "--web", **_finished(STUB_DURING=f'bash "{SCRIPT}" setup-code'))
        assert result.returncode == 0, result.stdout + result.stderr
        during = Path(f"{web.calls}.during").read_text()
        instructions = Path(f"{web.calls}.setup-dir", "instructions").read_text()
        assert during == instructions + "rc=0\n"


def _first(calls: list[str], needle: str) -> int:
    return next(i for i, call in enumerate(calls) if needle in call)


def _ups(calls: list[str]) -> list[int]:
    return [i for i, call in enumerate(calls) if " up -d " in f"{call} "]


SNAPSHOT_CALL = " setup --snapshot /data/config/.setup-rerun --vm-dir /vm"
RESTORE_CALL = " setup --restore /data/config/.setup-rerun --vm-dir /vm"
WATCHDOG_STOP = "systemctl stop istota-browser-watchdog.timer"
WATCHDOG_START = "systemctl start istota-browser-watchdog.timer"
REMOVE_SERVER = "rm -f istota-setup-web"


@pytest.fixture
def rerun(web) -> Fixture:
    """A configured, running stack: `setup --web --force` changes it."""
    (web.stack / "config" / "config.toml").write_text(NATIVE_CONFIG)
    return web


def _term_while_serving(fx: Fixture, *args: str, **env: str):
    """Run istota-stack, and SIGTERM it while the setup server is serving.
    The server would serve twenty seconds more; the run must not wait for it."""
    serving = Path(f"{fx.calls}.serving")
    during = f'touch "{serving}"; sleep 20; echo "server finished" >> "$STUB_CALLS"'
    proc = subprocess.Popen(
        ["bash", str(SCRIPT), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**fx.env, "STUB_DURING": during, **env}, stdin=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 120
    while not serving.exists():
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            raise AssertionError(f"the server never started: {proc.communicate()}")
        time.sleep(0.05)
    signalled = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    out, err = proc.communicate(timeout=60)
    return proc.returncode, out + err, time.monotonic() - signalled


@needs_openssl
class TestSetupWebRerun:
    """`setup --web --force`: the browser over a configured stack, stopped for
    the run, and put back as it was when the run does not finish."""

    def test_backup_snapshot_watchdog_and_stop_come_before_the_mint(self, rerun):
        result = rerun.run("setup", "--web", "--force", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        calls = rerun.docker_calls()
        snapshot = _first(calls, SNAPSHOT_CALL)
        assert calls[snapshot + 1:snapshot + 3] == ["snapshot read-only=false", "snapshot after a backup"], calls
        stop = next(i for i, call in enumerate(calls) if call.endswith(" stop"))
        server = calls.index(_setup_call(rerun))
        assert snapshot < calls.index(WATCHDOG_STOP) < stop < server, calls
        assert "stopped after the mint" not in calls

    def test_the_server_is_named_and_reads_no_exported_secrets(self, rerun):
        assert rerun.run("setup", "--web", "--force", **_finished()).returncode == 0
        call = _setup_call(rerun)
        assert " --name istota-setup-web " in call
        assert " -e ISTOTA_SECRETS_DIR=/nonexistent " in call
        assert call.endswith("daemon istota setup --web --force --vm-dir /vm"), call

    def test_local_passes_both_flags(self, rerun):
        assert rerun.run("setup", "--web", "--force", "--local", **_finished()).returncode == 0
        assert _setup_call(rerun).endswith("daemon istota setup --web --force --vm-dir /vm --local")

    def test_a_finished_run_installs_and_starts_the_stack_again(self, rerun):
        env_before = (rerun.stack / ".env").read_bytes()
        result = rerun.run("setup", "--web", "--force", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        assert rerun.env_text() == STAGED_ENV + "ISTOTA_TAG=v0\n"
        assert (rerun.stack / "host.env").read_text() == STAGED_HOST_ENV
        calls = rerun.docker_calls()
        server = calls.index(_setup_call(rerun))
        ups = _ups(calls)
        assert ups and ups[0] > server, calls
        assert calls.index(WATCHDOG_START) > ups[-1]
        assert "systemctl enable --now istota-stack" not in calls
        assert not [call for call in calls if RESTORE_CALL in call]
        assert not (rerun.stack / "config" / ".setup-rerun").exists()
        assert not (rerun.stack / ".setup").exists()
        assert list(rerun.stack.glob(".setup.*")) == []
        backups = list((rerun.stack / "backups").glob("setup-*"))
        assert len(backups) == 1 and (backups[0] / ".env").read_bytes() == env_before

    def test_without_the_marker_the_previous_setup_is_put_back(self, rerun):
        env_before = rerun.env_text()
        host_before = (rerun.stack / "host.env").read_text()
        result = rerun.run("setup", "--web", "--force", STUB_SETUP_RC="3",
                           STUB_STAGED_ENV="COMPOSE_PROFILES=evil\n")
        assert result.returncode == 3, result.stdout + result.stderr
        calls = rerun.docker_calls()
        server = calls.index(_setup_call(rerun))
        remove = calls.index(REMOVE_SERVER, server)
        restore = _first(calls, RESTORE_CALL)
        assert calls[restore + 1] == "restore read-only=false"
        ups = _ups(calls)
        assert remove < restore < ups[0] < calls.index(WATCHDOG_START), calls
        assert rerun.env_text() == env_before
        assert (rerun.stack / "host.env").read_text() == host_before
        backup = next((rerun.stack / "backups").glob("setup-*"))
        assert "the previous setup is back" in result.stdout
        assert str(backup) in result.stdout
        assert "istota-stack setup --web --force" in result.stdout
        assert "before setting up again" not in result.stdout
        assert not (rerun.stack / ".setup").exists()

    def test_a_signal_during_the_wait_puts_the_previous_setup_back_at_once(self, rerun):
        rc, output, elapsed = _term_while_serving(rerun, "setup", "--web", "--force")
        assert rc == 143, output
        assert elapsed < 10, f"the run waited {elapsed:.0f}s for the server"
        calls = rerun.docker_calls()
        assert "server finished" not in calls
        remove = calls.index(REMOVE_SERVER, calls.index(_setup_call(rerun)))
        restore = _first(calls, RESTORE_CALL)
        assert remove < restore < _ups(calls)[0] < calls.index(WATCHDOG_START), calls
        assert "the previous setup is back" in output

    def test_a_second_signal_does_not_cut_the_restore_short(self, rerun):
        restoring = Path(f"{rerun.calls}.restoring")
        serving = Path(f"{rerun.calls}.serving")
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "setup", "--web", "--force"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL,
            env={**rerun.env, "STUB_SLOW_RESTORE": "1",
                 "STUB_DURING": f'touch "{serving}"; sleep 20'},
        )
        for marker in (serving, restoring):
            deadline = time.monotonic() + 120
            while not marker.exists():
                if proc.poll() is not None or time.monotonic() > deadline:
                    proc.kill()
                    raise AssertionError(f"never reached {marker.name}: {proc.communicate()}")
                time.sleep(0.05)
            proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 143, out + err
        calls = rerun.docker_calls()
        assert _ups(calls) and _ups(calls)[0] > _first(calls, RESTORE_CALL), calls
        assert WATCHDOG_START in calls
        assert "the previous setup is back" in out

    def test_a_failure_after_the_install_neither_restores_nor_starts(self, rerun):
        result = rerun.run("setup", "--web", "--force", **_finished(
            STUB_SERVICES="daemon\\nbrowser\\n", STUB_MISSING_IMAGES="istota-browser:v0", STUB_BUILD_RC="1"))
        assert result.returncode == 1
        assert "config is in place" in result.stderr
        calls = rerun.docker_calls()
        assert not [call for call in calls if RESTORE_CALL in call]
        assert _ups(calls) == []
        assert WATCHDOG_START not in calls
        assert "watchdog is paused" in result.stdout
        # Committed: the new .env stays, and the snapshot is gone.
        assert rerun.env_text() == STAGED_ENV + "ISTOTA_TAG=v0\n"
        assert not (rerun.stack / "config" / ".setup-rerun").exists()

    def test_a_failed_restore_leaves_the_stack_stopped_and_names_the_snapshot(self, rerun):
        result = rerun.run("setup", "--web", "--force", STUB_SETUP_RC="1", STUB_RESTORE_SNAPSHOT_RC="1")
        assert result.returncode == 1
        calls = rerun.docker_calls()
        assert _ups(calls) == []
        assert WATCHDOG_START not in calls
        assert f"{rerun.stack}/config/.setup-rerun" in result.stdout

    def test_a_failed_start_after_the_restore_says_to_run_up(self, rerun):
        result = rerun.run("setup", "--web", "--force", STUB_SETUP_RC="3", STUB_UP_RC="1")
        assert result.returncode == 3
        assert "the previous setup is back" in result.stdout
        assert "istota-stack up" in result.stdout

    def test_a_failed_snapshot_stops_nothing(self, rerun):
        result = rerun.run("setup", "--web", "--force", STUB_SNAPSHOT_RC="1")
        assert result.returncode == 1
        assert "nothing was changed" in result.stderr
        calls = rerun.docker_calls()
        assert not [call for call in calls if call.endswith(" stop") or " setup --web " in f"{call} "], calls
        assert WATCHDOG_STOP not in calls
        assert not [call for call in calls if RESTORE_CALL in call]

    def test_provision_runs_unlocked_and_the_start_takes_the_lock_again(self, rerun):
        script = rerun.src / "host" / "provision.sh"
        script.parent.mkdir()
        script.write_text(
            "#!/bin/bash\n"
            'if [ "${1:-}" = "--digest" ]; then echo new; exit 0; fi\n'
            'echo "provision ran" >> "$STUB_CALLS"\n' + STACK_UP_PROBE)
        script.chmod(0o755)
        result = rerun.run("setup", "--web", "--force", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        calls = rerun.docker_calls()
        assert calls.index("provision ran") < calls.index("up rc=0") < _ups(calls)[-1], calls
        assert "systemctl enable --now istota-stack" not in calls


@needs_openssl
class TestSetupWebFirstRunSignal:
    def test_a_signal_removes_the_server_and_restores_nothing(self, web):
        rc, output, elapsed = _term_while_serving(web, "setup", "--web")
        assert rc == 143, output
        assert elapsed < 10
        calls = web.docker_calls()
        assert REMOVE_SERVER in calls[calls.index(_setup_call(web)):]
        assert not [call for call in calls if RESTORE_CALL in call]
        assert _ups(calls) == []
        assert not (web.stack / ".setup").exists()


@needs_openssl
class TestSetupWebRerunDirect:
    """In direct ingress the domain has served this stack, whose nginx sends a
    year of HSTS: a self-signed certificate cannot be clicked through there."""

    @pytest.fixture
    def direct(self, rerun):
        (rerun.stack / "host.env").write_text(
            "INGRESS=direct\nDOMAIN=istota.example.com\nTLS_CERT_SOURCE=acme\n")
        return rerun

    def test_the_acme_certificate_is_used_and_only_the_domain_printed(self, direct):
        live = direct.stack / "letsencrypt" / "live" / "istota.example.com"
        live.mkdir(parents=True)
        (live / "fullchain.pem").write_text("the chain\n")
        (live / "privkey.pem").write_text("the key\n")
        result = direct.run("setup", "--web", "--force", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        staged = _staged(direct)
        assert (staged / "cert.pem").read_text() == "the chain\n"
        assert (staged / "key.pem").read_text() == "the key\n"
        code = (staged / "setup-code").read_text().strip()
        assert f"  https://istota.example.com/istota/setup#code={code}\n" in result.stdout
        assert "203.0.113.5" not in result.stdout
        assert "not private" not in result.stdout and "fingerprint" not in result.stdout

    def test_without_a_certificate_only_the_address_is_printed(self, direct):
        result = direct.run("setup", "--web", "--force", **_finished())
        assert result.returncode == 0, result.stdout + result.stderr
        code = (_staged(direct) / "setup-code").read_text().strip()
        assert f"  https://203.0.113.5/istota/setup#code={code}\n" in result.stdout
        assert "https://istota.example.com/" not in result.stdout
        assert "istota.example.com is left out" in result.stdout


class TestSetupCancel:
    def test_it_removes_the_server_without_waiting_for_the_lock(self, web):
        held = HeldLock(web.stack / ".stack.lock", "setup --web")
        try:
            started = time.monotonic()
            result = web.run("setup-cancel", ISTOTA_STACK_LOCK_WAIT="30")
            elapsed = time.monotonic() - started
        finally:
            held.release()
        assert result.returncode == 0, result.stdout + result.stderr
        assert elapsed < 15
        assert REMOVE_SERVER in web.docker_calls()

    def test_with_no_setup_running_it_says_so(self, web):
        result = web.run("setup-cancel", STUB_NO_SETUP_CONTAINER="1")
        assert result.returncode == 1
        assert "no browser setup is running" in result.stderr
        assert REMOVE_SERVER not in web.docker_calls()

    @needs_openssl
    def test_a_cancel_during_a_re_run_puts_the_previous_setup_back(self, rerun):
        result = rerun.run("setup", "--web", "--force", STUB_DURING=(
            f'bash "{SCRIPT}" setup-cancel; sleep 20; echo "server finished" >> "$STUB_CALLS"'))
        assert result.returncode == 1, result.stdout + result.stderr
        calls = rerun.docker_calls()
        assert "server finished" not in calls
        restore = _first(calls, RESTORE_CALL)
        assert restore < _ups(calls)[0], calls
        assert "the previous setup is back" in result.stdout


class TestSetupInTheTerminal:
    """`istota-stack setup [--force]`: the wizard's one-shot, and what a
    re-run keeps of the files root owns."""

    @staticmethod
    def _wizard_call(fx: Fixture) -> str:
        return next(call for call in fx.docker_calls() if " istota setup --vm-dir /vm" in call)

    def test_the_one_shot_switches_the_secrets_export_off(self, web):
        result = web.run("setup", "--yes")
        assert result.returncode == 0, result.stdout + result.stderr
        call = self._wizard_call(web)
        assert " -e ISTOTA_SECRETS_DIR=/nonexistent " in f" {call} "
        assert call.index("ISTOTA_SECRETS_DIR=/nonexistent") < call.index(" istota setup ")

    def test_an_own_providers_key_is_handed_through_by_name(self, web):
        """An operator's own provider has no secret file, so its key variable
        is in no `SECRET_NAMES` entry; the wizard reads it all the same."""
        sentinel = "own-provider-key-sentinel"
        result = web.run(
            "setup", "--yes",
            ISTOTA_PROVIDER_LOCAL_API_KEY=sentinel,
            ISTOTA_PROVIDER_LOCAL_BASE_URL="http://not-a-credential",
        )
        assert result.returncode == 0, result.stdout + result.stderr
        call = f" {self._wizard_call(web)} "
        assert " -e ISTOTA_PROVIDER_LOCAL_API_KEY " in call, call
        assert sentinel not in "\n".join(web.docker_calls())
        assert "ISTOTA_PROVIDER_LOCAL_BASE_URL" not in call, call

    def test_a_forced_run_backs_up_the_stack_files_first(self, web):
        (web.stack / "rclone.conf").write_text("[nextcloud]\npass = obscured\n")
        env_before = (web.stack / ".env").read_bytes()
        host_before = (web.stack / "host.env").read_bytes()

        result = web.run("setup", "--yes", "--force")

        assert result.returncode == 0, result.stdout + result.stderr
        backups = sorted((web.stack / "backups").glob("setup-*"))
        assert len(backups) == 1
        assert stat.S_IMODE(backups[0].stat().st_mode) == 0o700
        assert (backups[0] / ".env").read_bytes() == env_before
        assert (backups[0] / "host.env").read_bytes() == host_before
        assert (backups[0] / "rclone.conf").read_text() == "[nextcloud]\npass = obscured\n"
        assert str(backups[0]) in result.stdout

    def test_the_newest_ten_backups_are_kept(self, web):
        backups = web.stack / "backups"
        backups.mkdir()
        for day in range(1, 11):
            (backups / f"setup-202601{day:02d}T000000Z.aaaaaa").mkdir()

        assert web.run("setup", "--yes", "--force").returncode == 0

        kept = sorted(path.name for path in backups.iterdir())
        assert len(kept) == 10
        assert "setup-20260101T000000Z.aaaaaa" not in kept
        assert "setup-20260102T000000Z.aaaaaa" in kept

    def test_a_first_run_takes_no_backup(self, web):
        assert web.run("setup", "--yes").returncode == 0
        assert not (web.stack / "backups").exists()


# --- local layers --------------------------------------------------------------

CC_ENV = "ISTOTA_CLAUDE_CODE_INSTALLED=1\nISTOTA_CLAUDE_CODE_VERSION=2.1.296"


def _status(fx: Fixture, **env: str) -> dict[str, dict]:
    result = fx.run("local-layers", "--status", **env)
    assert result.returncode == 0, result.stdout + result.stderr
    lines = [json.loads(line) for line in result.stdout.splitlines()]
    assert [line["layer"] for line in lines] == ["claude-code", "chrome"]
    return {line["layer"]: line for line in lines}


def _layer_builds(fx: Fixture) -> list[str]:
    return [call for call in fx.docker_calls() if call.startswith("build ")]


def _stubfile(fx: Fixture, suffix: str) -> str:
    path = Path(f"{fx.calls}.{suffix}")
    return path.read_text() if path.exists() else ""


class TestLocalLayers:
    """`istota-stack local-layers`: what a release's images leave out because
    it may not be redistributed, built on the VM. Claude Code becomes
    istota:<tag>-cc, which .env's ISTOTA_IMAGE makes the stack run; Chrome
    becomes istota-browser:<tag>, the browser Dockerfile's chrome stage on the
    release's istota-browser-base:<tag>."""

    MISSING = "istota-browser:v0"

    def test_with_nothing_built_both_are_absent(self, fx):
        status = _status(fx, STUB_MISSING_IMAGES=self.MISSING)
        assert status["claude-code"]["state"] == "absent"
        assert status["chrome"]["state"] == "absent"

    def test_status_is_a_read_and_waits_for_no_lock(self, fx):
        lock = HeldLock(fx.stack / ".stack.lock", "update")
        try:
            status = _status(fx, STUB_MISSING_IMAGES=self.MISSING, ISTOTA_STACK_LOCK_WAIT="1")
        finally:
            lock.release()
        assert status["chrome"]["state"] == "absent"

    def test_claude_code_is_built_on_the_release_image_and_run(self, fx):
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        builds = _layer_builds(fx)
        assert builds[0] == "build --build-arg CLAUDE_CODE_VERSION=2.1.296 -t istota:v0-cc -"
        dockerfile = _stubfile(fx, "dockerfile").splitlines()
        assert dockerfile[0] == "FROM istota:v0"
        assert 'npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}"' in dockerfile[2]
        assert "ISTOTA_CLAUDE_CODE_INSTALLED=1" in dockerfile[3]
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in fx.env_text()
        calls = fx.docker_calls()
        layer = calls.index(builds[0])
        assert any(" up -d " in f"{c} " for c in calls[layer:]), "the stack was not recreated on the layer"
        status = _status(fx, STUB_MISSING_IMAGES=self.MISSING, STUB_IMAGE_ENV_CC=CC_ENV)
        assert status["claude-code"]["state"] == "ready"

    def test_chrome_is_the_chrome_stage_on_the_releases_base(self, fx):
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _layer_builds(fx)[1] == (
            "build --build-arg BROWSER_BASE=istota-browser-base:v0 --target chrome "
            f"-t istota-browser:v0 {fx.src}/docker/browser"
        )
        assert _status(fx, STUB_MISSING_IMAGES=self.MISSING)["chrome"]["state"] == "ready"

    def test_the_version_is_the_releases_when_host_env_pins_none(self, fx):
        (fx.stack / "host.env").write_text("INGRESS=local\n")
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING,
                        STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.300",
                        STUB_IMAGE_ENV_CC="ISTOTA_CLAUDE_CODE_VERSION=2.1.300")
        assert result.returncode == 0, result.stdout + result.stderr
        assert _layer_builds(fx)[0] == "build --build-arg CLAUDE_CODE_VERSION=2.1.300 -t istota:v0-cc -"

    def test_ready_layers_are_not_built_again(self, fx):
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _layer_builds(fx) == []
        assert not any(" up -d " in f"{c} " for c in fx.docker_calls())

    def test_a_layer_at_another_version_than_the_pin_is_built_again(self, fx):
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("local-layers", STUB_CC_IMAGES="istota:v0-cc",
                        STUB_IMAGE_ENV_CC="ISTOTA_CLAUDE_CODE_VERSION=2.0.1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert [b for b in _layer_builds(fx) if "istota:v0-cc" in b]

    def test_a_failed_layer_leaves_the_stack_on_the_release_image(self, fx):
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_BUILD_FAIL="istota:v0-cc")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=istota" not in fx.env_text()
        assert not any(" up -d " in f"{c} " for c in fx.docker_calls())
        status = _status(fx, STUB_MISSING_IMAGES=self.MISSING)
        assert status["claude-code"]["state"] == "failed"
        assert "npm ERR! network request failed" in status["claude-code"]["detail"]
        assert status["chrome"]["state"] == "ready", "one failed layer stopped the other"

    def test_a_failed_layer_is_tried_again_on_the_next_run(self, fx):
        fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_BUILD_FAIL="istota:v0-cc")
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _status(fx, STUB_IMAGE_ENV_CC=CC_ENV)["claude-code"]["state"] == "ready"

    def test_chrome_without_the_releases_base_image_fails(self, fx):
        result = fx.run("local-layers", STUB_MISSING_IMAGES=f"{self.MISSING} istota-browser-base:v0",
                        STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 1
        assert not [b for b in _layer_builds(fx) if "istota-browser" in b]
        status = _status(fx, STUB_MISSING_IMAGES=f"{self.MISSING} istota-browser-base:v0")
        assert status["chrome"]["state"] == "failed"
        assert "istota-browser-base:v0" in status["chrome"]["detail"]

    def test_a_run_that_died_reads_as_failed_and_a_live_one_as_building(self, fx):
        layers = fx.stack / "local-layers"
        layers.mkdir()
        dead = subprocess.Popen(["true"])
        dead.wait()
        (layers / "chrome.state").write_text(f"state=building\ntag=v0\npid={dead.pid}\n")
        (layers / "claude-code.state").write_text(f"state=building\ntag=v0\npid={os.getpid()}\n")
        status = _status(fx, STUB_MISSING_IMAGES=self.MISSING)
        assert status["chrome"]["state"] == "failed"
        assert status["claude-code"]["state"] == "building"

    def test_opting_out_of_claude_code_removes_the_layer(self, fx):
        (fx.stack / "host.env").write_text('INGRESS=local\nCLAUDE_CODE_VERSION=2.1.296\nISTOTA_LOCAL_LAYERS="chrome"\n')
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=\n" in fx.env_text()
        calls = fx.docker_calls()
        assert not [b for b in _layer_builds(fx) if "-cc" in b]
        up = next(i for i, c in enumerate(calls) if " up -d " in f"{c} ")
        assert up < calls.index("image rm istota:v0-cc")
        status = _status(fx)
        assert status["claude-code"]["state"] == "absent"
        assert "ISTOTA_LOCAL_LAYERS" in status["claude-code"]["detail"]

    def test_a_stopped_stack_is_not_started(self, fx):
        result = fx.run("local-layers", STUB_MISSING_IMAGES=self.MISSING, STUB_IMAGE_ENV_CC=CC_ENV,
                        STUB_STACK_DOWN="1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in fx.env_text()
        assert not any(" up -d " in f"{c} " for c in fx.docker_calls())

    def test_it_takes_the_stack_lock(self, fx):
        lock = HeldLock(fx.stack / ".stack.lock", "update")
        try:
            result = fx.run("local-layers", ISTOTA_STACK_LOCK_WAIT="1")
        finally:
            lock.release()
        assert result.returncode == 1
        assert "istota-stack update" in result.stderr
        assert _layer_builds(fx) == []


class TestDevboxesOnTheAppsVm:
    """The app's VM starts with `up --no-build`, which fails for the whole stack
    when one service has no image, and no release carries the devbox's (#1645).
    The stack comes up without it, and then the image is built and started."""

    MISSING = "istota-devbox:v0"
    RENDERED = '{"services": {"devbox-alice": {"image": "x"}, "devbox-bob": {"image": "x"}}}'

    @pytest.fixture
    def app(self, fx) -> Fixture:
        host = fx.stack / "host.env"
        host.write_text(host.read_text() + "ISTOTA_DESKTOP_APP=1\n")
        fx.env |= {"STUB_MISSING_IMAGES": self.MISSING, "STUB_DEVBOX_COMPOSE": self.RENDERED,
                   "STUB_DEVBOX_SERVICES": "devbox-alice\\ndevbox-bob\\n"}
        return fx

    @staticmethod
    def _enabled(fx: Fixture) -> None:
        path = fx.stack / "compose.devbox.yml"
        path.write_text(TestDevboxesOnTheAppsVm.RENDERED)
        path.chmod(0o644)

    @staticmethod
    def _apply(fx: Fixture, **env: str) -> subprocess.CompletedProcess:
        plan = fx.root / "plan.toml"
        plan.write_text("[config]\n")
        return fx.run("apply", str(plan), STUB_APPLY_RC="2", **env)

    @staticmethod
    def _ups(calls: list[str]) -> list[int]:
        return [i for i, call in enumerate(calls) if " up -d " in f"{call} "]

    @staticmethod
    def _builds(calls: list[str]) -> list[int]:
        return [i for i, call in enumerate(calls) if call.endswith(" build devbox-alice devbox-bob")]

    def test_a_config_change_starts_the_stack_then_builds_and_starts_them(self, app):
        """One image for every devbox: none of them has it, and one build
        gives it to all."""
        result = self._apply(app)
        assert result.returncode == 2, result.stdout + result.stderr
        calls = app.docker_calls()
        first, last = self._ups(calls)
        restart = next(i for i, call in enumerate(calls) if call.endswith(" restart"))
        [build] = self._builds(calls)
        assert first < restart < build < last
        assert calls[first].split()[-3:] == ["daemon", "web", "nginx"]
        assert "no image for devbox-alice devbox-bob" in result.stderr
        assert "--no-build" in calls[last].split() and "daemon" not in calls[last].split()

    def test_a_failed_build_is_a_warning_and_owes_no_restart(self, app):
        owed = app.stack / ".restart-owed"
        owed.touch()
        result = self._apply(app, STUB_BUILD_FAIL="build devbox-alice")
        assert result.returncode == 2, result.stdout + result.stderr
        assert "WARNING" in result.stderr and "`istota-stack local-layers`" in result.stderr
        assert not owed.exists()
        calls = app.docker_calls()
        assert any(call.endswith(" restart") for call in calls)
        assert len(self._ups(calls)) == 1
        assert "network request failed" in (app.stack / "local-layers" / "devbox.log").read_text()

    def test_a_start_that_fails_after_the_build_is_a_warning(self, app):
        """The stack is up already, so the config change did not fail."""
        write_stub(Path(app.env["PATH"].split(":")[0]) / "docker", DOCKER_STUB.replace(
            '*" up -d "*) exit "${STUB_UP_RC:-0}" ;;',
            '*" up -d "*) ! grep -qx "istota-devbox:v0" "$STUB_CALLS.built" 2>/dev/null; exit ;;'))
        result = self._apply(app)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "WARNING" in result.stderr and "`istota-stack up`" in result.stderr
        assert not (app.stack / ".restart-owed").exists()

    def test_a_stack_that_is_down_waits_for_no_build(self, app):
        """A restore runs `local-layers` for Claude Code before the first
        start, with the devbox file in place already."""
        result = self._apply(app, STUB_STACK_DOWN="1")
        assert result.returncode == 2, result.stdout + result.stderr
        layers = app.run("local-layers", STUB_IMAGE_ENV_CC=CC_ENV, STUB_STACK_DOWN="1")
        assert layers.returncode == 0, layers.stdout + layers.stderr
        calls = app.docker_calls()
        assert not self._builds(calls) and not self._ups(calls), calls
        for output in (result.stderr, layers.stdout):
            assert "not built while the stack is down" in output and "`istota-stack local-layers`" in output

    @pytest.mark.parametrize("address_owed", [False, True])
    def test_an_up_starts_the_rest_and_builds_nothing(self, app, address_owed):
        """A boot too, whose unit has a start timeout no build may use up: a
        change of the public address that died is finished there."""
        self._enabled(app)
        if address_owed:
            (app.stack / ".restart-owed").write_text("public-address\n")
        result = app.run("up")
        assert result.returncode == 0, result.stdout + result.stderr
        calls = app.docker_calls()
        [up] = self._ups(calls)
        assert calls[up].split()[-3:] == ["daemon", "web", "nginx"]
        assert any(call.endswith(" restart") for call in calls) is address_owed
        assert not self._builds(calls)
        assert "no image for devbox-alice devbox-bob" in result.stdout
        assert "`istota-stack local-layers`" in result.stdout

    def test_with_the_image_they_come_up_with_the_rest(self, app):
        self._enabled(app)
        result = app.run("up", STUB_MISSING_IMAGES="")
        assert result.returncode == 0, result.stdout + result.stderr
        [up] = self._ups(app.docker_calls())
        assert app.docker_calls()[up].endswith("up -d --remove-orphans --no-build")

    def test_local_layers_is_the_retry(self, app):
        self._enabled(app)
        failed = app.run("local-layers", STUB_IMAGE_ENV_CC=CC_ENV, STUB_BUILD_FAIL="build devbox-alice")
        assert failed.returncode == 1, failed.stdout + failed.stderr
        assert "WARNING" in failed.stdout
        app.calls.unlink()
        result = app.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        calls = app.docker_calls()
        [build] = self._builds(calls)
        assert [i for i in self._ups(calls) if i > build]
        assert not (app.stack / "local-layers" / "devbox.log").exists()
        # The app reads the layers' names, and this is none.
        _status(app)

    def test_local_layers_with_a_failed_layer_still_builds_them(self, app):
        self._enabled(app)
        result = app.run("local-layers", STUB_BUILD_FAIL="istota:v0-cc")
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._builds(app.docker_calls())

    def test_services_compose_cannot_list_build_nothing(self, app):
        """With no list of the release's own services, every service would count
        as a devbox, and the build would replace the release's images."""
        self._enabled(app)
        bindir = Path(app.env["PATH"].split(":")[0])
        write_stub(bindir / "docker", DOCKER_STUB.replace(
            'args=" $* "\n',
            'args=" $* "\ncase "$args" in *compose.devbox.yml*) ;; *" config --services "*) exit 1 ;; esac\n', 1))
        result = _source(app, "build_devbox_images v0 || echo refused")
        assert result.stdout.strip() == "refused", result.stdout + result.stderr
        assert not any(" build " in f"{call} " for call in app.docker_calls())

    def test_a_server_builds_with_the_up_as_before(self, app):
        (app.stack / "host.env").write_text("INGRESS=local\n")
        result = self._apply(app)
        assert result.returncode == 2, result.stdout + result.stderr
        calls = app.docker_calls()
        [up] = self._ups(calls)
        assert calls[up].endswith("up -d --remove-orphans")
        assert not self._builds(calls)

    def test_the_image_is_the_one_the_services_name(self, fx):
        from istota.devbox.compose_file import IMAGE

        assert _source(fx, 'echo "$DEVBOX_IMAGE"').stdout.strip() == IMAGE.partition(":")[0]


# Development tasks that run in the daemon's container: no devbox takes them.
DEVELOPER_CONFIG = """[brain]
kind = "native"

[developer]
enabled = true
repos_dir = "/data/repos"
"""
#: The environment of a release's image from this one on, and of its layers.
BARE_ENV = "ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.300\nISTOTA_NODE_INSTALLED=0"
CC_NODE_ENV = f"{CC_ENV}\nISTOTA_NODE_INSTALLED=1"
CC_NO_NODE_ENV = f"{CC_ENV}\nISTOTA_NODE_INSTALLED=0"


class TestNeedsNode:
    """ISSUE-1521: the image has no Node unless something here needs one."""

    def _needs(self, fx, config: str, host: str = "") -> subprocess.CompletedProcess:
        (fx.stack / "host.env").write_text(f"INGRESS=local\n{host}")
        (fx.stack / "config" / "config.toml").write_text(config)
        result = _source(fx, "needs_node")
        assert result.returncode == 0, result.stderr
        return result

    @pytest.mark.parametrize(("config", "expected"), [
        ('[brain]\nkind = "claude_code"\n', "0"),
        (DEVELOPER_CONFIG, "1"),
        (DEVELOPER_CONFIG + "\n[devbox]\nenabled = false\n", "1"),
        (DEVELOPER_CONFIG + "\n[devbox]\nenabled = true\n", "0"),
        (DEVELOPER_CONFIG.replace("enabled = true", "enabled = false"), "0"),
        (DEVELOPER_CONFIG.replace("/data/repos", ""), "0"),
    ])
    def test_the_config_decides(self, fx, config, expected):
        assert self._needs(fx, config).stdout.strip() == expected

    @pytest.mark.parametrize("told", ["0", "1", '"1"'])
    def test_host_env_wins_either_way(self, fx, told):
        for config in (DEVELOPER_CONFIG, '[brain]\nkind = "native"\n'):
            assert self._needs(fx, config, f"INSTALL_NODE={told}\n").stdout.strip() == told.strip('"')

    def test_a_word_that_is_neither_leaves_it_to_the_config(self, fx):
        result = self._needs(fx, DEVELOPER_CONFIG, "INSTALL_NODE=yes\n")
        assert result.stdout.strip() == "1"
        assert "INSTALL_NODE 'yes'" in result.stderr

    def test_the_rule_is_the_daemons(self, fx, tmp_path):
        """The daemon sends development commands to the devbox by
        `devbox_container_backend`; Node is for the installs where it does not."""
        from istota.config import devbox_container_backend, load_config

        for config in (DEVELOPER_CONFIG, DEVELOPER_CONFIG + "\n[devbox]\nenabled = true\n"):
            path = tmp_path / "config.toml"
            path.write_text(config)
            assert self._needs(fx, config).stdout.strip() == ("0" if devbox_container_backend(load_config(path)) else "1")

    def test_a_build_is_told(self, fx):
        script = 'docker() { case " $* " in *" build "*) echo "node=$INSTALL_NODE" ;; esac; }; %s build_images v0'
        assert _source(fx, script % "").stdout.strip() == "node=0"
        (fx.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        assert _source(fx, script % "").stdout.strip() == "node=1"
        assert _source(fx, script % "INSTALL_NODE=0").stdout.strip() == "node=0"

    def test_check_image_says_when_the_image_lacks_it(self, fx):
        (fx.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        result = fx.run("check-image", STUB_IMAGE_ENV=BARE_ENV)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "Node" in result.stdout and "istota-stack update v0" in result.stdout
        assert fx.run("check-image", STUB_IMAGE_ENV=f"{BARE_ENV[:-1]}1").returncode == 0

    def test_an_older_releases_image_says_nothing_and_has_node(self, fx):
        (fx.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        assert fx.run("check-image", STUB_IMAGE_ENV="ISTOTA_CLAUDE_CODE_INSTALLED=0").returncode == 0

    def test_claude_code_missing_is_said_first(self, fx):
        (fx.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG.replace("native", "claude_code"))
        result = fx.run("check-image", STUB_IMAGE_ENV=BARE_ENV)
        assert result.returncode == 2 and "Claude Code" in result.stdout


class TestTheToolsLayer:
    """`local-layers` on a release whose Dockerfile has the `tools` stage: that
    stage on the release's image, with Claude Code, Node or both. The status
    lines and the layers' names stay as the Mac app reads them."""

    ONLY_CHROME = 'INGRESS=local\nCLAUDE_CODE_VERSION=2.1.296\nISTOTA_LOCAL_LAYERS="chrome"\n'

    @pytest.fixture
    def tools(self, fx):
        shutil.copytree(REPO / "docker" / "istota", fx.src / "docker" / "istota")
        fx.env.update(STUB_IMAGE_ENV=BARE_ENV, STUB_MISSING_IMAGES="istota-browser:v0")
        return fx

    def _expected(self, fx, claude: int, node: int) -> str:
        version = "--build-arg CLAUDE_CODE_VERSION=2.1.296 " if claude else ""
        return (f"build --target tools --build-arg TOOLS_BASE=istota:v0 --build-arg INSTALL_CLAUDE_CODE={claude} "
                f"{version}--build-arg INSTALL_NODE={node} -f {fx.src}/docker/istota/Dockerfile "
                f"-t istota:v0-cc {fx.src}")

    def _cc_builds(self, fx) -> list[str]:
        return [call for call in _layer_builds(fx) if "istota:v0-cc" in call]

    def test_claude_code_is_the_dockerfiles_own_step(self, tools):
        result = tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=0)]
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in tools.env_text()
        assert _status(tools, STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV)["claude-code"]["state"] == "ready"

    @pytest.mark.parametrize("says", ["", "\nISTOTA_NODE_INSTALLED=1"])
    def test_a_layer_on_an_image_that_has_node_still_says_so(self, tools, says):
        """An older release's image has Node and no word of it."""
        result = tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NODE_ENV,
                           STUB_IMAGE_ENV=f"ISTOTA_CLAUDE_CODE_INSTALLED=0{says}")
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=1)]

    def test_node_goes_into_the_same_image(self, tools):
        (tools.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        result = tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NODE_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=1)]

    def test_a_layer_without_node_is_built_again_when_tasks_come_to_need_it(self, tools):
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        env = {"STUB_CC_IMAGES": "istota:v0-cc", "STUB_MISSING_IMAGES": ""}
        assert tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV, **env).returncode == 0
        assert self._cc_builds(tools) == []
        (tools.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        tools.calls.unlink()
        # The stub's image keeps its old environment, so the run also says that
        # Node is still not there.
        tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV, **env)
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=1)]
        calls = tools.docker_calls()
        assert any(" up -d " in f"{call} " for call in calls), "the stack still runs the image it replaced"
        tools.calls.unlink()
        assert tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NODE_ENV, **env).returncode == 0
        assert self._cc_builds(tools) == []

    def test_a_layer_with_node_is_built_again_when_tasks_no_longer_need_it(self, tools):
        (tools.stack / "host.env").write_text((tools.stack / "host.env").read_text() + "INSTALL_NODE=0\n")
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        env = {"STUB_CC_IMAGES": "istota:v0-cc", "STUB_MISSING_IMAGES": ""}
        assert tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NODE_ENV, **env).returncode == 0
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=0)]
        tools.calls.unlink()
        assert tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV, **env).returncode == 0
        assert self._cc_builds(tools) == []

    def test_the_layer_takes_the_hosts_debian_mirror(self, tools):
        host_env = tools.stack / "host.env"
        host_env.write_text(host_env.read_text() + "APT_MIRROR=http://mirror.example.net/debian\n")
        assert tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV).returncode == 0
        [build] = self._cc_builds(tools)
        assert "--build-arg APT_MIRROR=http://mirror.example.net/debian " in build

    def test_node_that_fails_does_not_cost_claude_code(self, tools):
        (tools.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        result = tools.run("local-layers", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV, STUB_BUILD_FAIL="INSTALL_NODE=1")
        assert result.returncode == 1, result.stdout + result.stderr
        assert self._cc_builds(tools) == [
            self._expected(tools, claude=1, node=1), self._expected(tools, claude=1, node=0)]
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in tools.env_text()
        assert "need Node" in result.stdout
        assert "network request failed" in (tools.stack / "local-layers" / "node.log").read_text()
        assert _status(tools, STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV)["claude-code"]["state"] == "ready"

    def test_node_that_fails_leaves_a_claude_code_that_was_there(self, tools):
        (tools.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = tools.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV,
                           STUB_BUILD_FAIL="istota:v0-cc")
        assert result.returncode == 1
        assert self._cc_builds(tools) == [self._expected(tools, claude=1, node=1)]
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in tools.env_text()
        status = _status(tools, STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_NO_NODE_ENV)
        assert status["claude-code"]["state"] == "ready"

    def test_everything_failing_leaves_the_stack_on_the_release_image(self, tools):
        (tools.stack / "config" / "config.toml").write_text(DEVELOPER_CONFIG)
        result = tools.run("local-layers", STUB_BUILD_FAIL="istota:v0-cc")
        assert result.returncode == 1
        assert "ISTOTA_IMAGE=istota" not in tools.env_text()
        assert _status(tools)["claude-code"]["state"] == "failed"

    def test_node_alone_where_claude_code_is_not_wanted(self, tools):
        (tools.stack / "host.env").write_text(self.ONLY_CHROME + "INSTALL_NODE=1\n")
        node_only = BARE_ENV[:-1] + "1"
        result = tools.run("local-layers", STUB_IMAGE_ENV_CC=node_only)
        assert result.returncode == 0, result.stdout + result.stderr
        assert self._cc_builds(tools) == [self._expected(tools, claude=0, node=1)]
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in tools.env_text()
        # What the app reads: Claude Code is absent because nobody wants it.
        status = _status(tools, STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=node_only)["claude-code"]
        assert status["state"] == "absent" and status["detail"].startswith("not wanted")
        tools.calls.unlink()
        assert tools.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=node_only).returncode == 0
        assert self._cc_builds(tools) == []

    def test_node_alone_is_not_claude_code(self, tools):
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        node_only = "ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296\nISTOTA_NODE_INSTALLED=1"
        env = {"STUB_CC_IMAGES": "istota:v0-cc", "STUB_IMAGE_ENV_CC": node_only}
        assert _status(tools, **env)["claude-code"]["state"] == "absent"

    def test_opting_out_of_claude_code_drops_it_even_when_node_fails(self, tools):
        (tools.stack / "host.env").write_text(self.ONLY_CHROME + "INSTALL_NODE=1\n")
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = tools.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_NODE_ENV,
                           STUB_BUILD_FAIL="istota:v0-cc")
        assert result.returncode == 1
        assert "ISTOTA_IMAGE=\n" in tools.env_text()

    def test_node_is_dropped_with_nothing_left_that_wants_the_image(self, tools):
        (tools.stack / "host.env").write_text(self.ONLY_CHROME)
        (tools.stack / ".env").write_text(tools.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = tools.run("local-layers", STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=BARE_ENV[:-1] + "1")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=\n" in tools.env_text()


class TestTheClaudeCodeLayerAcrossTags:
    """ISTOTA_IMAGE names one tag's layer. A switch to another tag points it at
    that tag's layer or clears it, and nothing that names a tag of its own (a
    build, rollback's schema check) runs or tags the running tag's layer."""

    def test_a_build_ignores_the_running_layer(self, fx):
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_CC_IMAGES="istota:v0-cc")
        assert result.returncode == 0, result.stdout + result.stderr
        seen = _stubfile(fx, "build-image").splitlines()
        assert seen and set(seen) == {"ISTOTA_IMAGE="}, seen
        assert "ISTOTA_IMAGE=\n" in fx.env_text()
        assert not _layer_builds(fx), "a server update built a local layer"

    def test_an_update_to_the_running_tag_keeps_its_layer(self, fx):
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("update", "v0", STUB_CC_IMAGES="istota:v0-cc")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in fx.env_text()

    @pytest.fixture
    def updated(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        assert fx.run("update", "v1").returncode == 0
        (fx.stack / ".env").write_text(fx.env_text().replace("ISTOTA_IMAGE=\n", "ISTOTA_IMAGE=istota:v1-cc\n"))
        fx.calls.unlink()
        return fx

    def test_rollback_runs_the_previous_tags_layer(self, updated):
        result = updated.run("rollback", STUB_CC_IMAGES="istota:v0-cc istota:v1-cc")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=istota:v0-cc\n" in updated.env_text()
        assert _stubfile(updated, "check-env") == "ISTOTA_IMAGE=\n", "the schema check ran another image"

    def test_rollback_to_a_tag_without_a_layer_clears_it(self, updated):
        result = updated.run("rollback", STUB_CC_IMAGES="istota:v1-cc")
        assert result.returncode == 0, result.stdout + result.stderr
        assert "ISTOTA_IMAGE=\n" in updated.env_text()

    def test_a_layer_is_kept_and_pruned_with_its_tag(self, fx):
        fx.commit("v1")
        fx.tag("v1", key=fx.release_key)
        result = fx.run("update", "v1", STUB_IMAGES="istota:v0\nistota:v0-cc\nistota:v1\nistota:old\nistota:old-cc\n")
        assert result.returncode == 0, result.stdout + result.stderr
        removed = [c for c in fx.docker_calls() if c.startswith("image rm ")]
        assert "image rm istota:old-cc" in removed
        assert "image rm istota:v0-cc" not in removed

    def test_check_image_reads_the_layer_the_stack_runs(self, fx):
        (fx.stack / "config" / "config.toml").write_text('[brain]\nkind = "claude_code"\n')
        without = "ISTOTA_CLAUDE_CODE_INSTALLED=0\nISTOTA_CLAUDE_CODE_VERSION=2.1.296"
        assert fx.run("check-image", STUB_IMAGE_ENV=without).returncode == 2
        (fx.stack / ".env").write_text(fx.env_text() + "ISTOTA_IMAGE=istota:v0-cc\n")
        result = fx.run("check-image", STUB_IMAGE_ENV=without,
                        STUB_CC_IMAGES="istota:v0-cc", STUB_IMAGE_ENV_CC=CC_ENV)
        assert result.returncode == 0, result.stdout + result.stderr
