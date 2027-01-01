#!/bin/bash
# Prove the image tier can see a broken artifact.
#
# Every assertion in tests/image/ is a claim about a container. Nothing inside
# that suite can tell a working assertion from one that matches nothing — and
# that is not hypothetical: the first version filtered `doctor --json` on
# "FAIL" while the JSON emits lowercase, so four Group A tests passed on an
# image with no forge binaries in it. This script is what caught it, and it is
# Stage 5's acceptance criterion in the deployment-artifact-verification spec.
#
# It builds docker/test/Dockerfile.no-forge — the real image with
# /usr/local/lib/istota_forge removed, reproducing ISSUE-263 — and runs the two
# groups that must fail against it. **A clean run here is the failure**: it
# means the tier would pass on the bug it exists to catch.
#
# It covers both halves of the tier:
#
#   * the istota image, via docker/test/Dockerfile.no-forge;
#   * the devbox image, via ten controls, because that file asserts that many
#     separable things and no single broken image reaches all of them. The
#     forge-less image alone left four of the original thirteen assertions
#     green, since /usr/local/bin/gh is a *copy* of the wrapper rather than a
#     symlink into the directory being removed — the fourth control is what
#     closed those. The last five arrived with the exec transport: the uid the
#     container runs as, the ownership of /home/dev, the vendored protocol
#     module, whether the transport comes *up*, and the
#     absence of /workspace. The tenth is the supervisor's half of
#     `devbox reset` over the exec transport. Read each Dockerfile.devbox-* file's note about
#     what it deliberately does *not* break — several turn a neighbour's
#     assertion red for the wrong reason, which is exactly what a second
#     control exists to separate.
#
# Eight assertions in the devbox file have no control, deliberately, and each
# fails closed: four positive existence checks (`test -x` against a named
# absolute path, `python3 -c 'import …'` against a named directory, a `Cmd`
# compared to an exact list, and `command -v uv` compared to the directory the
# home volume mounts over), the graceful-stop assertion (a log line only a
# graceful shutdown writes, plus an unlinked socket), the unconfigured hold
# (a process still alive and a message naming two literal variables), and the two
# on root (the kernel's own status lines compared whole, and pip and npm's own
# answers).
#
#   scripts/test-image-negative-control.sh [amd64]
#   scripts/test-image-negative-control.sh run-contract
#   scripts/test-image-negative-control.sh secrets
#   scripts/test-image-negative-control.sh rendered-config
#   scripts/test-image-negative-control.sh web-setup
#   scripts/test-image-negative-control.sh devbox
#   scripts/test-image-negative-control.sh document-render
#   scripts/test-image-negative-control.sh group-rooms
#   scripts/test-image-negative-control.sh cli-harness
#   scripts/test-image-negative-control.sh cli-witness
#   scripts/test-image-negative-control.sh browser-console
#   scripts/test-image-negative-control.sh browser-uid
#   scripts/test-image-negative-control.sh plugins
#   scripts/test-image-negative-control.sh tls-groups
#   scripts/test-image-negative-control.sh forgejo
#
# The second form runs only the third half, the daemon container's run
# contract (the one-deployment-shape spec's parity rows 1, 2, 3, 4, 5, 6, 8,
# 16 and 17, and row 20's root-phase half).
# Its witnesses are smoke tests, because a run contract is a property of a
# running container rather than of an image, so each control there breaks one
# line of the contract (a compose overlay on the lean stack, or an image with
# one step of the root phase removed) and names the smoke node ids that must
# go red. See the half's own header below.
#
# The third form runs only parity row 12's control: the shipped compose file's
# `daemon` service with one credential passed through `environment:`, which
# `docker inspect` then shows (tests/image/test_secrets_contract.py). The
# fourth runs the upgrade case that boots the new entrypoint over a config an
# old release rendered, against an image whose entrypoint appends to that file.
# The fifth runs the first-run setup server against an image that takes any
# setup code. The sixth runs only the devbox half, for a change that touches
# nothing else. The seventh runs the browser image's document render against
# the built share-map bundle with its `istotaRender` registration removed
# (needs `web/build-render`). The eighth runs the group-owned-rooms upgrade
# witness against two broken migrations, one that converts linked rooms and
# one whose column differs from schema.sql's. The ninth runs the CLI harness's
# `system/init` witnesses with `--tools` dropped from the argv, and with a
# launcher that skips its pid report, the stub `git` off PATH, `TMPDIR`
# unset, the CLI's git status left on, its worktree sweep left at 30 days or
# given a cutoff that is a date, and that sweep never run, its stdin closed
# after the prompt, its attachments left on, the CLI left in the daemon's
# network, and the WebFetch server started by the CLI. The tenth runs
# the smoke tier's CLI credential witness with the probe run in the CLI's own
# process, where the credential is, as a CLI whose own Bash were left on would.
# The eleventh runs the browser image's console socket witness against an image
# whose x11vnc has no `-unixsock` (needs the tier's browser image built). The
# twelfth, `browser-uid`, runs #902's witnesses against the native browser image
# with those changes taken back. The thirteenth, `plugins`, runs the skill
# plugins' image witnesses against an image with the old plugins `.pth` put
# back. The
# fourteenth, `tls-groups`, runs the nginx key exchange witnesses against a
# tls.conf whose groups are classical X25519 alone. The fifteenth, `forgejo`,
# runs the smoke tier's real-Forgejo scenarios on the lean image without the
# forge programs.
#
# No arrays anywhere: macOS ships bash 3.2, where `"${empty[@]}"` under `set -u`
# is fatal, and this script's whole audience is a developer machine.
set -euo pipefail

cd "$(dirname "$0")/.."

# Several sessions share one built image here, so the sessions leave them and this
# script removes them all when it ends.
source scripts/test-image-ledger.sh
trap 'remove_ledger_images' EXIT

platform="${1:-}"
only_run_contract=""
only_secrets=""
if [ "$platform" = "run-contract" ]; then
    only_run_contract=1
    platform=""
fi
if [ "$platform" = "secrets" ]; then
    only_secrets=1
    platform=""
fi
only_rendered_config=""
if [ "$platform" = "rendered-config" ]; then
    only_rendered_config=1
    platform=""
fi
only_web_setup=""
if [ "$platform" = "web-setup" ]; then
    only_web_setup=1
    platform=""
fi
only_devbox=""
if [ "$platform" = "devbox" ]; then
    only_devbox=1
    platform=""
fi
only_document_render=""
if [ "$platform" = "document-render" ]; then
    only_document_render=1
    platform=""
fi
only_group_rooms=""
if [ "$platform" = "group-rooms" ]; then
    only_group_rooms=1
    platform=""
fi
only_cli_harness=""
if [ "$platform" = "cli-harness" ]; then
    only_cli_harness=1
    platform=""
fi
only_cli_witness=""
if [ "$platform" = "cli-witness" ]; then
    only_cli_witness=1
    platform=""
fi
only_browser_uid=""
if [ "$platform" = "browser-uid" ]; then
    only_browser_uid=1
fi
only_plugins=""
if [ "$platform" = "plugins" ]; then
    only_plugins=1
    platform=""
fi
only_tls_groups=""
if [ "$platform" = "tls-groups" ]; then
    only_tls_groups=1
    platform=""
fi
only_forgejo=""
if [ "$platform" = "forgejo" ]; then
    only_forgejo=1
    platform=""
fi
only_browser_console=""
if [ "$platform" = "browser-console" ]; then
    only_browser_console=1
    platform=""
fi
control_tag="istota-test/no-forge:control"

# The istota image the tier builds for this tree. The tier's own tag scheme is
# the authority: reproducing it in shell would be a second copy of a rule that
# already exists, and taking the newest `istota-test/istota` instead picks up
# whatever a sibling worktree built last.
tier_istota_tag() {
    ISTOTA_TEST_PLATFORM="$platform" uv run python -c '
import sys
# The repo root, not `tests/`: `tests.image.conftest` reads `resolve_platform`
# from the rootdir conftest by relative import, and a flat `image.conftest`
# would be a top-level package with nothing above it to import from.
sys.path.insert(0, ".")
from tests.image.conftest import _tag_for, ISTOTA_DOCKERFILE, resolve_platform


class _Config:
    def getoption(self, name):
        return None


print(_tag_for(ISTOTA_DOCKERFILE, resolve_platform(_Config()), "istota"))
'
}

# Exit 2 with the build hint when the tier has not built this tree's image.
require_tier_istota_image() {
    if ! docker image inspect "$1" >/dev/null 2>&1; then
        echo "[control] ${1} is not built yet — run \`uv run pytest -m image -n0\` first." >&2
        exit 2
    fi
}

# --------------------------------------------------------------------------
# The run-contract half. Defined first so the second form can run it alone;
# called at the end of a full run.
#
# Each control breaks one thing and names the node ids that must turn red. A
# control that stops the stack from booting at all (the root phase refusing on
# purpose) reports its witnesses as ERROR rather than FAILED, so for those the
# refusal's own words must also appear in the output: an error for any other
# reason is the wrong red.

RUN_CONTRACT_TESTS="tests/smoke/test_run_contract.py"
RUN_CONTRACT_CONTROLS="docker/test/run-contract-controls"

require_smoke_failures() {
    control_name="$1"
    control_overlays="$2"
    control_expect="$3"
    control_must_say="$4"
    shift 4

    echo
    echo "[control] run-contract/${control_name}: ${control_expect}"
    control_out="$(mktemp)"
    set +e
    ISTOTA_TESTBED_CONTROL_OVERLAYS="$control_overlays" \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly "$@" 2>&1 | tee "$control_out"
    set -e

    # FAILED only, unless the control is a refusal to boot: a stack that did
    # not come up for some other reason errors every witness, and that red
    # says nothing about the line the control broke.
    control_missing=""
    for node in "$@"; do
        if grep -Fq "FAILED ${node}" "$control_out"; then
            continue
        fi
        if [ -n "$control_must_say" ] && grep -Fq "ERROR ${node}" "$control_out"; then
            continue
        fi
        control_missing="${control_missing} ${node}"
    done
    if [ -n "$control_must_say" ] && ! grep -Fq "$control_must_say" "$control_out"; then
        control_missing="${control_missing} (output never said: ${control_must_say})"
    fi
    rm -f "$control_out"

    if [ -n "$control_missing" ]; then
        echo "[control] FAILED: run-contract/${control_name} did not turn these red:"
        for node in $control_missing; do echo "[control]   ${node}"; done
        echo "[control] Expected: ${control_expect}"
        exit 1
    fi
    echo "[control] OK: run-contract/${control_name} turned every named witness red."
}

# The lean image the smoke tier builds, by the same rule it uses.
lean_image() {
    uv run python -c '
import sys
sys.path.insert(0, ".")
from tests.conftest import lean_image_tag
print(lean_image_tag())
'
}

run_contract_half() {
    lean_tag="$(lean_image)"
    echo
    echo "[control] run-contract: lean image ${lean_tag}"
    # Built by the smoke tier's own run rather than a second copy of its build,
    # which also proves the witnesses green on the unbroken image first.
    if ! docker image inspect "$lean_tag" >/dev/null 2>&1; then
        echo "[control] not built yet — building it with the smoke tier's run-contract tests."
        if ! uv run pytest -m smoke -n0 -q --no-header -p no:randomly "$RUN_CONTRACT_TESTS"; then
            echo "[control] the run-contract tests fail on the unbroken lean image; no control can be read against that." >&2
            exit 2
        fi
        if ! docker image inspect "$lean_tag" >/dev/null 2>&1; then
            echo "[control] the smoke run passed but left no ${lean_tag}." >&2
            exit 2
        fi
    fi
    suffix="${lean_tag##*:}"
    scratch="$(mktemp -d)"

    # An image with one step of the root phase removed, run by the lean stack.
    image_overlay() {
        printf 'services:\n  daemon:\n    build: !reset null\n    image: %s\n' "$1" > "$scratch/$2.yml"
        echo "$scratch/$2.yml"
    }

    # Row 5. The daemon started without the drop is uid 0 with the cap_add
    # set and no CAP_DAC_OVERRIDE, so it cannot read the state it does not own
    # (the master key, first) and the stack never comes up: the run contract
    # fails closed rather than running a root daemon. The uid and capability
    # assertion itself is turned red by the image half's no-drop control above.
    docker build -q -f docker/test/Dockerfile.no-daemon-drop \
        --build-arg "BASE=$lean_tag" -t "istota-test/no-daemon-drop:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "no-daemon-drop" \
        "$(image_overlay "istota-test/no-daemon-drop:$suffix" no-daemon-drop)" \
        "row 5: the root phase execs the daemon without the drop" \
        "/data/.secret_key: Permission denied" \
        "${RUN_CONTRACT_TESTS}::TestTheDaemonIsUnprivileged::test_the_daemon_runs_as_10001_with_every_capability_set_empty" \
        "${RUN_CONTRACT_TESTS}::TestTheDaemonIsUnprivileged::test_nothing_the_daemon_wrote_is_owned_by_root"

    docker build -q -f docker/test/Dockerfile.no-cgroup-remount \
        --build-arg "BASE=$lean_tag" -t "istota-test/no-cgroup-remount:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "no-cgroup-remount" \
        "$(image_overlay "istota-test/no-cgroup-remount:$suffix" no-cgroup-remount)" \
        "row 4: the root phase skips the remount, so nothing is delegated" \
        "" \
        "${RUN_CONTRACT_TESTS}::TestATaskIsInItsOwnCgroup::test_doctor_reports_the_delegated_root_ok" \
        "${RUN_CONTRACT_TESTS}::TestATaskIsInItsOwnCgroup::test_a_task_is_placed_limited_and_killed_past_its_limit"

    # Row 20's root-phase half. The root phase keeps SYS_ADMIN through the
    # ownership walk; the remount and the drop are untouched, so the stack
    # boots and only the logged bounding set differs.
    docker build -q -f docker/test/Dockerfile.no-sys-admin-drop \
        --build-arg "BASE=$lean_tag" -t "istota-test/no-sys-admin-drop:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "no-sys-admin-drop" \
        "$(image_overlay "istota-test/no-sys-admin-drop:$suffix" no-sys-admin-drop)" \
        "row 20: the root phase walks /data still holding CAP_SYS_ADMIN" \
        "" \
        "${RUN_CONTRACT_TESTS}::TestTheRootPhaseWalksDataWithoutSysAdmin::test_the_ownership_walk_runs_without_cap_sys_admin"

    require_smoke_failures \
        "cgroup-host-bind" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/cgroup-host-bind.yml" \
        "row 4: the host's cgroup tree is bound in, and the root phase refuses to start" \
        "REFUSE: /sys/fs/cgroup is cgroup2 rooted at /../.." \
        "${RUN_CONTRACT_TESTS}::TestATaskIsInItsOwnCgroup::test_doctor_reports_the_delegated_root_ok"

    require_smoke_failures \
        "cgroup-host" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/cgroup-host.yml" \
        "row 4: the host's cgroup namespace, whose mount reads / too, and the root phase refuses to start" \
        "REFUSE: give the daemon service \`cgroup: private\`; \`cgroup: host\`" \
        "${RUN_CONTRACT_TESTS}::TestATaskIsInItsOwnCgroup::test_doctor_reports_the_delegated_root_ok"

    require_smoke_failures \
        "read-write-root" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/read-write-root.yml" \
        "row 6: no read_only, so a uid-0 write succeeds and the root mount is rw" \
        "" \
        "${RUN_CONTRACT_TESTS}::TestTheRootFilesystemIsReadOnly::test_a_root_write_is_refused_by_the_mount[/app]" \
        "${RUN_CONTRACT_TESTS}::TestTheRootFilesystemIsReadOnly::test_a_root_write_is_refused_by_the_mount[/usr]" \
        "${RUN_CONTRACT_TESTS}::TestTheRootFilesystemIsReadOnly::test_a_root_write_is_refused_by_the_mount[/etc]" \
        "${RUN_CONTRACT_TESTS}::TestTheRootFilesystemIsReadOnly::test_the_daemons_root_mount_is_read_only"

    require_smoke_failures \
        "docker-socket" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/docker-socket.yml" \
        "row 8: the host's Docker socket is bound into the container" \
        "" \
        "${RUN_CONTRACT_TESTS}::TestNoDockerApi::test_no_docker_socket_at_any_path" \
        "${RUN_CONTRACT_TESTS}::TestNoDockerApi::test_nothing_is_mounted_from_a_docker_socket"

    require_smoke_failures \
        "seccomp-unconfined" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/seccomp-unconfined.yml" \
        "row 16: no syscall filter, so the denied calls reach the kernel" \
        "" \
        "${RUN_CONTRACT_TESTS}::TestATasksSyscallSurface::test_the_denied_calls_are_eperm_inside_a_live_sandbox"

    require_smoke_failures \
        "seccomp-docker-default" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/seccomp-docker-default.yml" \
        "row 1: Docker's default profile, so bwrap fails and the root phase refuses to start" \
        "REFUSE: bubblewrap cannot build the sandbox's namespace" \
        "tests/smoke/test_sandbox_in_stack.py::TestTheDatabaseMasks::test_the_database_directory_is_an_empty_read_only_tmpfs" \
        "tests/smoke/test_sandbox_repos_isolation.py::TestAnotherUsersSubtree::test_it_is_not_in_the_namespace_at_all" \
        "tests/smoke/test_sandbox_shared_room.py::TestAGuestsTurn::test_it_reaches_no_workspace_and_no_group"

    # Rows 2 and 3 share a witness: one task's network and its two proxy
    # sockets. Each control must turn it red with its own row's message.
    network_node="${RUN_CONTRACT_TESTS}::TestATasksNetworkAndItsProxies::test_the_proxies_answer_the_task_and_refuse_everyone_else"
    docker build -q -f docker/test/Dockerfile.no-unshare-net \
        --build-arg "BASE=$lean_tag" -t "istota-test/no-unshare-net:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "no-unshare-net" \
        "$(image_overlay "istota-test/no-unshare-net:$suffix" no-unshare-net)" \
        "row 2: the mount plan drops --unshare-net, so a task reaches a host past the proxy" \
        "row 2: the task reached a host without the proxy" \
        "$network_node"

    docker build -q -f docker/test/Dockerfile.no-hello-check \
        --build-arg "BASE=$lean_tag" -t "istota-test/no-hello-check:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "no-hello-check" \
        "$(image_overlay "istota-test/no-hello-check:$suffix" no-hello-check)" \
        "row 2: the proxy bridges a raw tunnel without reading a ClientHello" \
        "row 2: the proxy did not close a tunnel carrying no TLS" \
        "$network_node"

    docker build -q -f docker/test/Dockerfile.every-pid-a-root \
        --build-arg "BASE=$lean_tag" -t "istota-test/every-pid-a-root:$suffix" docker/test >/dev/null
    require_smoke_failures \
        "every-pid-a-root" \
        "$(image_overlay "istota-test/every-pid-a-root:$suffix" every-pid-a-root)" \
        "row 3: every pid counts as a task root, so the proxies serve an outsider" \
        "row 3: the skill proxy served a process outside the task" \
        "$network_node"

    require_smoke_failures \
        "browser-on-default-network" \
        "$PWD/${RUN_CONTRACT_CONTROLS}/browser-on-default-network.yml" \
        "row 17: the browser shares the default network with web, nginx and signaling" \
        "row 17: the browser container reached" \
        "${RUN_CONTRACT_TESTS}::TestTheBrowserIsOnItsOwnNetwork::test_the_browser_reaches_nothing_the_daemon_reaches"

    rm -rf "$scratch"
    echo
    echo "[control] OK: every run-contract control turned its witnesses red."
}

# --------------------------------------------------------------------------
# Row 12. The witness boots the shipped compose file's `daemon` service from
# the image the tier built; the control adds one overlay passing a credential
# through `environment:`, and the inspect assertion must go red. The other
# three assertions are about files and stay green, which is what tells this
# red from a stack that did not come up.

SECRETS_TESTS="tests/image/test_secrets_contract.py"

secrets_half() {
    echo
    echo "[control] secrets: a credential in compose's environment"
    secrets_out="$(mktemp)"
    set +e
    ISTOTA_SECRETS_CONTROL_OVERLAYS="$PWD/${RUN_CONTRACT_CONTROLS}/secret-in-environment.yml" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly "$SECRETS_TESTS" 2>&1 | tee "$secrets_out"
    set -e
    secrets_node="${SECRETS_TESTS}::TestTheCredentialsAreFilesNotEnvironment::test_docker_inspect_carries_no_credential"
    secrets_read="${SECRETS_TESTS}::TestTheCredentialsAreFilesNotEnvironment::test_the_daemon_read_them"
    if ! grep -Fq "FAILED ${secrets_node}" "$secrets_out"; then
        rm -f "$secrets_out"
        echo "[control] FAILED: secrets did not turn ${secrets_node} red."
        exit 1
    fi
    if grep -Fq "FAILED ${secrets_read}" "$secrets_out" || grep -Fq "ERROR ${secrets_read}" "$secrets_out"; then
        rm -f "$secrets_out"
        echo "[control] FAILED: secrets broke the stack rather than the one line;"
        echo "[control]   ${secrets_read} should still pass."
        exit 1
    fi
    rm -f "$secrets_out"
    echo "[control] OK: secrets turned the inspect witness red and left the files' witnesses green."
}

# --------------------------------------------------------------------------
# The CLI harness's `system/init`: the same argv without `--tools`. The deny
# list alone leaves SendMessage, ListAgents, EnterWorktree and others in the frame
# on the pinned CLI, so the init witnesses must go red on the tool set. Then a
# launcher that skips its pid report, which the harness must fail (#862).

CLI_HARNESS_TESTS="tests/image/test_cli_harness_init.py"

# Runs the cli-harness tests under one control and requires each named node id
# red in pytest's FAILED summary, and the given marker somewhere in the output.
cli_harness_control() {
    control="$1"; marker="$2"; shift 2
    echo
    echo "[control] cli-harness: ${control}"
    cli_out="$(mktemp)"
    set +e
    ISTOTA_TEST_CLI_HARNESS_CONTROL="$control" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly "$CLI_HARNESS_TESTS" 2>&1 | tee "$cli_out"
    set -e
    for node in "$@"; do
        if ! grep -Fq "FAILED ${CLI_HARNESS_TESTS}::${node}" "$cli_out"; then
            rm -f "$cli_out"
            echo "[control] FAILED: cli-harness ${control} did not turn ${node} red."
            exit 1
        fi
    done
    if ! grep -Fq "$marker" "$cli_out"; then
        rm -f "$cli_out"
        echo "[control] FAILED: cli-harness ${control} went red, but not on ${marker}."
        exit 1
    fi
    rm -f "$cli_out"
    echo "[control] OK: cli-harness ${control} turned its witnesses red."
}

cli_harness_half() {
    # The harness argv without --tools: the extra built-ins reach the frame.
    cli_harness_control drop-tools SendMessage \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_websearch_granted \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_no_builtins_granted \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_webfetch_granted_is_a_second_server \
        TestTheToolServerUnderBwrap::test_the_wrapped_server_connects_and_bwrap_is_what_reports
    # A launcher that execs the tool server without reporting its pid: the
    # harness keeps the call gate shut and fails the attempt.
    cli_harness_control skip-report "never reported its pid" \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_websearch_granted \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_no_builtins_granted \
        TestTheInitFrameListsOnlyWhatTheHarnessAskedFor::test_webfetch_granted_is_a_second_server \
        TestTheToolServerUnderBwrap::test_the_wrapped_server_connects_and_bwrap_is_what_reports
    # The stub git off the CLI's PATH: the image's real git runs in the cwd.
    cli_harness_control stub-off "a git other than the harness stub" \
        TestWhatTheUnwrappedCliTouches::test_it_runs_no_real_git_and_only_looks_at_its_cwd
    # No TMPDIR on the CLI's env: its per-uid directories land in /tmp.
    cli_harness_control tmp-unset /tmp/claude- \
        TestWhatTheUnwrappedCliTouches::test_nothing_appears_under_tmp
    # Git status left on: the branch a planted .git/HEAD names reaches the request.
    cli_harness_control git-status-on "requests carry the planted branch" \
        TestWhatTheUnwrappedCliTouches::test_what_it_reads_under_git_never_reaches_the_request
    # The CLI's own cleanup period: its sweep reads into the stale worktrees.
    cli_harness_control sweep-ages-worktrees agent-a1525004 \
        TestWhatTheUnwrappedCliTouches::test_it_runs_no_real_git_and_only_looks_at_its_cwd \
        TestWhatTheUnwrappedCliTouches::test_nothing_behind_a_planted_worktrees_link_is_opened
    # A cutoff that is still a date: an older file time undercuts it.
    cli_harness_control sweep-dated-cutoff agent-a1525004 \
        TestWhatTheUnwrappedCliTouches::test_it_runs_no_real_git_and_only_looks_at_its_cwd \
        TestWhatTheUnwrappedCliTouches::test_nothing_behind_a_planted_worktrees_link_is_opened
    # The sweep never runs: a case that did not see it must not pass.
    cli_harness_control sweep-not-due "retention sweep did not end within the deadline" \
        TestWhatTheUnwrappedCliTouches::test_it_runs_no_real_git_and_only_looks_at_its_cwd \
        TestWhatTheUnwrappedCliTouches::test_nothing_behind_a_planted_worktrees_link_is_opened
    # Stdin closed after the prompt: a `!steer` note has no way in.
    cli_harness_control steer-input-closed "the note never reached the model" \
        TestANoteReachesTheRunningCli::test_a_note_sent_during_a_call_is_in_the_next_request \
        TestANoteReachesTheRunningCli::test_a_note_sent_while_the_answer_streams_gets_a_second_turn
    # The attachments switch dropped: the file the late note names with @ is sent.
    cli_harness_control attachments-on "a file named with @ was attached from the note" \
        TestANoteReachesTheRunningCli::test_a_note_sent_during_a_call_is_in_the_next_request \
        TestANoteReachesTheRunningCli::test_a_note_sent_while_the_answer_streams_gets_a_second_turn
    # bwrap leaves the CLI the daemon's network: the daemon refuses the handover.
    cli_harness_control cli-in-the-daemons-network "it has no network of its own" \
        TestTheCliIsHeldToItsEndpoint::test_a_program_in_its_place_reaches_nothing_but_its_proxy
    # The CLI starts the WebFetch server itself, which is then in the CLI's network.
    cli_harness_control web-in-the-cli "the WebFetch server is not in the daemon's network" \
        TestTheToolServerUnderBwrap::test_each_process_is_in_the_network_it_needs
}

# --------------------------------------------------------------------------
# The real Forgejo. Every scenario that runs `tea` must go red on an image
# without it, with the wrapper's own words. The one that uses git alone must
# stay green, or the stack, the account or the server was what failed.

FORGEJO_TESTS="tests/smoke/test_forgejo_e2e.py"

forgejo_half() {
    echo
    echo "[control] forgejo: the lean image without /usr/local/lib/istota_forge"
    forgejo_base="$(lean_image)"
    if ! docker image inspect "$forgejo_base" >/dev/null 2>&1; then
        echo "[control] not built yet — run \`ISTOTA_KEEP_TEST_IMAGES=1 uv run pytest -m smoke -n0 ${FORGEJO_TESTS}\` first." >&2
        exit 2
    fi
    forgejo_tag="istota-test/no-forge:${forgejo_base##*:}"
    docker build -q -f docker/test/Dockerfile.no-forge \
        --build-arg "BASE=$forgejo_base" -t "$forgejo_tag" docker/test >/dev/null
    forgejo_dir="$(mktemp -d)"
    printf 'services:\n  daemon:\n    build: !reset null\n    image: %s\n' "$forgejo_tag" > "$forgejo_dir/no-forge.yml"
    forgejo_out="$(mktemp)"
    set +e
    ISTOTA_TESTBED_CONTROL_OVERLAYS="$forgejo_dir/no-forge.yml" \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly -rfEp "$FORGEJO_TESTS" 2>&1 | tee "$forgejo_out"
    set -e
    rm -rf "$forgejo_dir"

    forgejo_missing=""
    for test in TestAPullRequest::test_the_recipe_opens_one_with_a_reviewer \
                TestAPullRequest::test_the_recipe_reads_and_merges_one \
                TestARefusedVerb::test_the_repository_outlives_a_delete_the_token_allows \
                TestCI::test_a_failed_status_and_a_run_are_read_back \
                TestIssues::test_the_recipe_lists_opens_comments_and_closes \
                TestTheAccount::test_doctor_finds_tea_once_an_account_is_connected; do
        if ! grep -Fq "FAILED ${FORGEJO_TESTS}::${test}" "$forgejo_out"; then
            forgejo_missing="${forgejo_missing} ${test}"
        fi
    done
    forgejo_green=TestTheAccount::test_the_token_is_used_and_is_nowhere_in_the_task
    if ! grep -Fq "PASSED ${FORGEJO_TESTS}::${forgejo_green}" "$forgejo_out"; then
        forgejo_missing="${forgejo_missing} (not green: ${forgejo_green})"
    fi
    if ! grep -Fq "tea: cannot run" "$forgejo_out"; then
        forgejo_missing="${forgejo_missing} (output never said: tea: cannot run)"
    fi
    rm -f "$forgejo_out"
    if [ -n "$forgejo_missing" ]; then
        echo "[control] FAILED: forgejo, without the forge programs:${forgejo_missing}"
        exit 1
    fi
    echo "[control] OK: forgejo turned every scenario that uses tea red, and no other."
}

# --------------------------------------------------------------------------
# The CLI credential witness (cli-brain-tools-only-path spec, Stage 6). A smoke
# test: a live task in the shipped image, on the tool harness, probing for the
# CLI's credential from the model's Bash. The control has the fake `claude`
# run that probe in its own process, unwrapped and holding the credential,
# which is where the old in-sandbox path ran the CLI's Bash. The credential
# must then show up in both auth modes, and the open connect under a subscription:
# with an API key the CLI's own proxy carries the scripted endpoint alone and
# refuses that host as the task's does. The credentials
# file stays green: the harness CLI's HOME is empty and its file is under
# CLAUDE_CONFIG_DIR, which the probe does not read. The probes-ran test is the
# control's own control and must stay green.
#
# The same control covers the direct callers' class (GitLab #867): doctor, OCR
# and the reviewer, whose probes the fake then also makes itself. Doctor's
# credentials-file case under "api_key" stays green, since there is no file to
# find there, and its network namespace case stays green because the fake is in
# the CLI's namespace too; the task class's namespace case is the one that
# shows that comparison can fail. The third class runs the shell probes in
# `build_daemon_sandbox`'s wrap; the control runs them unwrapped instead.
#
# A second control removes the strip itself (docker/test/Dockerfile.cli-env-not-stripped).
# `cli-runs-tools` moves the probes to where the credential is; this one leaves
# them in the tool server and moves the credential, which is the failure the
# strip exists to stop. A direct caller's `BrainRequest.env` is
# `build_model_cli_env`, which holds the credential, so doctor's Bash must now
# find it. OCR and the reviewer grant no Bash and must stay green.
#
# A third removes OCR's and the reviewer's namespace (docker/test/Dockerfile.daemon-sandbox-no-wrap,
# GitLab #901). Only the fake's outside reading of the running server can see it:
# the roots still refuse, and the doctor builds its own wrap. This one runs the
# direct callers' class alone, since the third class calls the same wrap and goes
# red on it by construction. An unprivileged reader can read those links under
# the shipped AppArmor profile, measured on the test VM; this script's run is on
# Docker Desktop, which has none.
#
# A fourth takes the CLI's network namespace away (docker/test/Dockerfile.cli-no-namespace).
# The CLI then reaches the daemon container's own 127.0.0.1, on a task and on all three
# direct callers, and a direct caller's tool server is in the daemon's network.

CLI_WITNESS_TESTS="tests/smoke/test_cli_credential_unreachable.py::TestTheCliCredentialIsOutOfTheToolsReach"
CLI_WITNESS_DIRECT="tests/smoke/test_cli_credential_unreachable.py::TestTheDirectCallersToolsCannotReachIt"
CLI_WITNESS_WRAP="tests/smoke/test_cli_credential_unreachable.py::TestTheDaemonSandboxHoldsNoCredential"

cli_witness_half() {
    echo
    echo "[control] cli-witness: cli-runs-tools"
    witness_out="$(mktemp)"
    set +e
    ISTOTA_CLI_WITNESS_CONTROL=cli-runs-tools \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly -rfE \
        tests/smoke/test_cli_credential_unreachable.py 2>&1 | tee "$witness_out"
    set -e
    for mode in subscription api_key; do
        for test in test_the_environment_holds_no_credential \
                    test_no_readable_process_environment_holds_it \
                    test_no_result_carries_it \
                    test_the_tools_network_namespace_is_not_the_clis \
                    test_the_anthropic_connect_is_refused; do
            if [ "$test" = test_the_anthropic_connect_is_refused ] && [ "$mode" = api_key ]; then
                continue
            fi
            node="${CLI_WITNESS_TESTS}::${test}[${mode}]"
            if ! grep -Fq "FAILED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness did not turn ${node} red."
                exit 1
            fi
        done
        node="${CLI_WITNESS_TESTS}::test_the_probes_ran_and_the_cli_held_the_credential[${mode}]"
        if grep -Fq "FAILED ${node}" "$witness_out" || grep -Fq "ERROR ${node}" "$witness_out"; then
            rm -f "$witness_out"
            echo "[control] FAILED: cli-witness broke the probe itself (${node}),"
            echo "[control] so the red above says nothing about the credential."
            exit 1
        fi
    done
    red_nodes="test_the_credentials_files_are_out_of_reach[doctor-subscription]"
    for caller in doctor ocr reviewer; do
        for mode in subscription api_key; do
            red_nodes="${red_nodes} test_no_tool_result_or_output_carries_it[${caller}-${mode}]"
            red_nodes="${red_nodes} test_the_clis_process_environment_is_out_of_reach[${caller}-${mode}]"
            if [ "$caller" != doctor ]; then
                red_nodes="${red_nodes} test_the_credentials_files_are_out_of_reach[${caller}-${mode}]"
                red_nodes="${red_nodes} test_a_read_only_caller_has_no_bash[${caller}-${mode}]"
            fi
            node="${CLI_WITNESS_DIRECT}::test_the_caller_ran_and_the_cli_held_the_credential[${caller}-${mode}]"
            if grep -Fq "FAILED ${node}" "$witness_out" || grep -Fq "ERROR ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness broke the caller itself (${node}),"
                echo "[control] so the red above says nothing about the credential."
                exit 1
            fi
        done
    done
    for test in $red_nodes; do
        node="${CLI_WITNESS_DIRECT}::${test}"
        if ! grep -Fq "FAILED ${node}" "$witness_out"; then
            rm -f "$witness_out"
            echo "[control] FAILED: cli-witness did not turn ${node} red."
            exit 1
        fi
    done
    for caller in ocr reviewer; do
        for mode in subscription api_key; do
            for test in test_it_is_a_real_namespace \
                        test_the_credentials_file_and_harness_root_are_out_of_reach \
                        test_no_environment_it_can_read_holds_it; do
                node="${CLI_WITNESS_WRAP}::${test}[${caller}-${mode}]"
                if ! grep -Fq "FAILED ${node}" "$witness_out"; then
                    rm -f "$witness_out"
                    echo "[control] FAILED: cli-witness did not turn ${node} red."
                    exit 1
                fi
            done
            node="${CLI_WITNESS_WRAP}::test_the_probes_ran_and_the_daemon_held_the_credential[${caller}-${mode}]"
            if grep -Fq "FAILED ${node}" "$witness_out" || grep -Fq "ERROR ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness broke the probe itself (${node}),"
                echo "[control] so the red above says nothing about the credential."
                exit 1
            fi
        done
    done
    rm -f "$witness_out"
    echo "[control] OK: cli-witness turned its witnesses red."

    echo
    echo "[control] cli-witness: an image with the tool server's credential strip removed"
    strip_base="$(lean_image)"
    if ! docker image inspect "$strip_base" >/dev/null 2>&1; then
        echo "[control] not built yet — run \`uv run pytest -m smoke -n0 tests/smoke/test_cli_credential_unreachable.py\` first." >&2
        exit 2
    fi
    strip_tag="istota-test/cli-env-not-stripped:${strip_base##*:}"
    docker build -q -f docker/test/Dockerfile.cli-env-not-stripped \
        --build-arg "BASE=$strip_base" -t "$strip_tag" docker/test >/dev/null
    strip_dir="$(mktemp -d)"
    printf 'services:\n  daemon:\n    build: !reset null\n    image: %s\n' "$strip_tag" > "$strip_dir/strip.yml"
    witness_out="$(mktemp)"
    set +e
    # -rfEp: "stayed green" below needs a PASSED line, since a test that never
    # ran has no FAILED line either.
    ISTOTA_TESTBED_CONTROL_OVERLAYS="$strip_dir/strip.yml" \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly -rfEp \
        "$CLI_WITNESS_DIRECT" 2>&1 | tee "$witness_out"
    set -e
    rm -rf "$strip_dir"
    for mode in subscription api_key; do
        for test in test_no_tool_result_or_output_carries_it \
                    test_the_clis_process_environment_is_out_of_reach; do
            node="${CLI_WITNESS_DIRECT}::${test}[doctor-${mode}]"
            if ! grep -Fq "FAILED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness did not turn ${node} red without the strip."
                exit 1
            fi
        done
        for caller in ocr reviewer; do
            for test in test_the_caller_ran_and_the_cli_held_the_credential \
                        test_no_tool_result_or_output_carries_it \
                        test_the_clis_process_environment_is_out_of_reach; do
                node="${CLI_WITNESS_DIRECT}::${test}[${caller}-${mode}]"
                if ! grep -Fq "PASSED ${node}" "$witness_out"; then
                    rm -f "$witness_out"
                    echo "[control] FAILED: ${node} did not pass without the strip;"
                    echo "[control] a caller granting no Bash cannot reach an environment."
                    exit 1
                fi
            done
        done
    done
    rm -f "$witness_out"
    echo "[control] OK: cli-witness saw the strip removed on doctor's path and not on the read-only callers."

    echo
    echo "[control] cli-witness: an image whose daemon sandbox wraps nothing"
    no_wrap_tag="istota-test/daemon-sandbox-no-wrap:${strip_base##*:}"
    docker build -q -f docker/test/Dockerfile.daemon-sandbox-no-wrap \
        --build-arg "BASE=$strip_base" -t "$no_wrap_tag" docker/test >/dev/null
    no_wrap_dir="$(mktemp -d)"
    printf 'services:\n  daemon:\n    build: !reset null\n    image: %s\n' "$no_wrap_tag" > "$no_wrap_dir/no-wrap.yml"
    witness_out="$(mktemp)"
    set +e
    ISTOTA_TESTBED_CONTROL_OVERLAYS="$no_wrap_dir/no-wrap.yml" \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly -rfEp \
        "$CLI_WITNESS_DIRECT" 2>&1 | tee "$witness_out"
    set -e
    rm -rf "$no_wrap_dir"
    namespace_test=test_the_running_tool_server_is_in_a_namespace
    for mode in subscription api_key; do
        for test in "$namespace_test" \
                    test_the_caller_ran_and_the_cli_held_the_credential \
                    test_no_tool_result_or_output_carries_it \
                    test_the_credentials_files_are_out_of_reach \
                    test_the_clis_process_environment_is_out_of_reach \
                    test_doctors_tools_share_the_clis_network_namespace; do
            node="${CLI_WITNESS_DIRECT}::${test}[doctor-${mode}]"
            if ! grep -Fq "PASSED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: ${node} did not pass without the wrap;"
                echo "[control] the doctor builds its own, so this red is not the control's."
                exit 1
            fi
        done
        for caller in ocr reviewer; do
            node="${CLI_WITNESS_DIRECT}::${namespace_test}[${caller}-${mode}]"
            if ! grep -Fq "FAILED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness did not turn ${node} red without the wrap."
                exit 1
            fi
            for test in test_the_caller_ran_and_the_cli_held_the_credential \
                        test_no_tool_result_or_output_carries_it \
                        test_the_credentials_files_are_out_of_reach \
                        test_the_clis_process_environment_is_out_of_reach \
                        test_a_read_only_caller_has_no_bash; do
                node="${CLI_WITNESS_DIRECT}::${test}[${caller}-${mode}]"
                if ! grep -Fq "PASSED ${node}" "$witness_out"; then
                    rm -f "$witness_out"
                    echo "[control] FAILED: ${node} did not pass without the wrap;"
                    echo "[control] the roots answer with or without bubblewrap."
                    exit 1
                fi
            done
        done
    done
    rm -f "$witness_out"
    echo "[control] OK: cli-witness saw the namespace gone on OCR and the reviewer, and nowhere else."

    echo
    echo "[control] cli-witness: an image whose CLI gets no network namespace"
    no_netns_tag="istota-test/cli-no-namespace:${strip_base##*:}"
    docker build -q -f docker/test/Dockerfile.cli-no-namespace \
        --build-arg "BASE=$strip_base" -t "$no_netns_tag" docker/test >/dev/null
    no_netns_dir="$(mktemp -d)"
    printf 'services:\n  daemon:\n    build: !reset null\n    image: %s\n' "$no_netns_tag" > "$no_netns_dir/no-netns.yml"
    witness_out="$(mktemp)"
    set +e
    ISTOTA_TESTBED_CONTROL_OVERLAYS="$no_netns_dir/no-netns.yml" \
        uv run pytest -m smoke -n0 -q --no-header -p no:randomly -rfEp \
        "$CLI_WITNESS_TESTS" "$CLI_WITNESS_DIRECT" 2>&1 | tee "$witness_out"
    set -e
    rm -rf "$no_netns_dir"
    cut_off_test=test_the_cli_is_cut_off_from_the_daemons_network
    for mode in subscription api_key; do
        red_nodes="${CLI_WITNESS_TESTS}::${cut_off_test}[${mode}]"
        red_nodes="${red_nodes} ${CLI_WITNESS_DIRECT}::test_doctors_tools_share_the_clis_network_namespace[doctor-${mode}]"
        green_nodes="${CLI_WITNESS_TESTS}::test_the_probes_ran_and_the_cli_held_the_credential[${mode}]"
        green_nodes="${green_nodes} ${CLI_WITNESS_TESTS}::test_the_tools_network_namespace_is_not_the_clis[${mode}]"
        for caller in doctor ocr reviewer; do
            red_nodes="${red_nodes} ${CLI_WITNESS_DIRECT}::${cut_off_test}[${caller}-${mode}]"
            red_nodes="${red_nodes} ${CLI_WITNESS_DIRECT}::${namespace_test}[${caller}-${mode}]"
            green_nodes="${green_nodes} ${CLI_WITNESS_DIRECT}::test_the_caller_ran_and_the_cli_held_the_credential[${caller}-${mode}]"
        done
        for node in $red_nodes; do
            if ! grep -Fq "FAILED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: cli-witness did not turn ${node} red without the CLI's network namespace."
                exit 1
            fi
        done
        for node in $green_nodes; do
            if ! grep -Fq "PASSED ${node}" "$witness_out"; then
                rm -f "$witness_out"
                echo "[control] FAILED: ${node} did not pass without the CLI's network namespace,"
                echo "[control] so the red above may be a run that never happened."
                exit 1
            fi
        done
    done
    rm -f "$witness_out"
    echo "[control] OK: cli-witness saw the CLI in the daemon's network on every path."
}

# --------------------------------------------------------------------------
# The config is an input: the upgrade case boots the new entrypoint over a
# config.toml an old release rendered and requires the file unchanged. The
# control image appends a line to it at boot; only that assertion may go red,
# and the daemon must still start.

RENDERED_TESTS="tests/image/test_upgrade.py::TestTheNewEntrypointKeepsARenderedConfig"

rendered_config_half() {
    rendered_base="$(tier_istota_tag)"
    require_tier_istota_image "$rendered_base"
    echo
    echo "[control] rendered-config: an entrypoint that rewrites the operator's config (base ${rendered_base})"
    docker build -q -f docker/test/Dockerfile.rewrites-config \
        --build-arg "BASE=$rendered_base" -t istota-test/rewrites-config:control docker/test >/dev/null
    rendered_out="$(mktemp)"
    set +e
    ISTOTA_IMAGE_TAG=istota-test/rewrites-config:control ISTOTA_UPGRADE_SHAPES=volume \
        ISTOTA_UPGRADE_FROM="$(grep -v '^#' scripts/upgrade-floor | grep -v '^$' | head -1)" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly "$RENDERED_TESTS" 2>&1 | tee "$rendered_out"
    set -e
    if ! grep -Fq "FAILED ${RENDERED_TESTS}::test_the_file_is_not_rewritten" "$rendered_out" \
        || grep -Fq "FAILED ${RENDERED_TESTS}::test_the_daemon_starts_from_it" "$rendered_out"; then
        rm -f "$rendered_out"
        echo "[control] FAILED: rendered-config did not turn exactly the rewrite witness red."
        exit 1
    fi
    rm -f "$rendered_out"
    echo "[control] OK: rendered-config turned the rewrite witness red and the daemon still started."
}

# --------------------------------------------------------------------------
# The group-owned-rooms migration over a retained database (#816). Each
# control breaks one half of it, and must turn that half's witness red and
# leave the other green, which tells a broken migration from a fixture that
# never got as far as reading the database.

GROUP_ROOMS_TESTS="tests/image/test_upgrade.py::TestGroupOwnedRoomsUpgrade"

run_group_rooms_control() {
    group_name="$1"
    group_red="$2"
    group_green="$3"
    group_base="$(tier_istota_tag)"
    require_tier_istota_image "$group_base"
    echo
    echo "[control] group-rooms/${group_name} (base ${group_base})"
    docker build -q -f "docker/test/Dockerfile.group-rooms-${group_name}" \
        --build-arg "BASE=$group_base" -t "istota-test/group-rooms-${group_name}:control" docker/test >/dev/null
    group_out="$(mktemp)"
    set +e
    ISTOTA_IMAGE_TAG="istota-test/group-rooms-${group_name}:control" ISTOTA_UPGRADE_SHAPES=volume \
        ISTOTA_UPGRADE_FROM="$(grep -v '^#' scripts/upgrade-floor | grep -v '^$' | head -1)" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly "$GROUP_ROOMS_TESTS" 2>&1 | tee "$group_out"
    set -e
    if ! grep -Fq "FAILED ${GROUP_ROOMS_TESTS}::${group_red}" "$group_out" \
        || ! grep -Fq "1 failed, 2 passed" "$group_out"; then
        rm -f "$group_out"
        echo "[control] FAILED: group-rooms/${group_name} did not turn exactly ${group_red} red."
        exit 1
    fi
    rm -f "$group_out"
    echo "[control] OK: group-rooms/${group_name} turned ${group_red} red and left ${group_green} green."
}

group_rooms_half() {
    run_group_rooms_control converted \
        test_no_linked_room_is_converted test_an_upgraded_database_matches_a_fresh_one
    run_group_rooms_control drifted \
        test_an_upgraded_database_matches_a_fresh_one test_no_linked_room_is_converted
}

# --------------------------------------------------------------------------
# The first-run setup server's code check. The control image's server takes
# any code, so the wrong-code witness must go red; the Finish witness must stay
# green, which tells that red from a server that never came up.

WEB_SETUP_TESTS="tests/image/test_web_setup.py"

web_setup_half() {
    web_setup_base="$(uv run python -c '
import sys
sys.path.insert(0, ".")
from tests.image.conftest import _tag_for, ISTOTA_DOCKERFILE
print(_tag_for(ISTOTA_DOCKERFILE, "", "istota"))
')"
    if ! docker image inspect "$web_setup_base" >/dev/null 2>&1; then
        echo "[control] not built yet — run \`uv run pytest -m image -n0 ${WEB_SETUP_TESTS}\` first." >&2
        exit 2
    fi
    echo
    echo "[control] web-setup: a setup server that takes any code (base ${web_setup_base})"
    web_setup_tag="istota-test/setup-any-code:${web_setup_base##*:}"
    docker build -q -f docker/test/Dockerfile.setup-any-code \
        --build-arg "BASE=$web_setup_base" -t "$web_setup_tag" docker/test >/dev/null
    web_setup_out="$(mktemp)"
    set +e
    ISTOTA_IMAGE_TAG="$web_setup_tag" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly "$WEB_SETUP_TESTS" 2>&1 | tee "$web_setup_out"
    set -e
    web_setup_node="${WEB_SETUP_TESTS}::TestTheSetupCode::test_a_wrong_code_is_refused"
    web_setup_finish="${WEB_SETUP_TESTS}::TestFinish::test_finish_answers_and_the_server_exits_0"
    if ! grep -Fq "FAILED ${web_setup_node}" "$web_setup_out"; then
        rm -f "$web_setup_out"
        echo "[control] FAILED: web-setup did not turn ${web_setup_node} red."
        exit 1
    fi
    if grep -Fq "FAILED ${web_setup_finish}" "$web_setup_out" || grep -Fq "ERROR ${web_setup_finish}" "$web_setup_out"; then
        rm -f "$web_setup_out"
        echo "[control] FAILED: web-setup broke the server rather than the code check;"
        echo "[control]   ${web_setup_finish} should still pass."
        exit 1
    fi
    rm -f "$web_setup_out"
    echo "[control] OK: web-setup turned the wrong-code witness red and Finish still ran."
}

# --------------------------------------------------------------------------
# Skill plugins. The control image puts the old `.pth` back, so the synced tree
# is on every interpreter's path (#1257): the two absence witnesses must go red,
# and the sync one-shot and `skills list` must stay green, which tells that red
# from a tree that was never built or a plugin that never loaded.

PLUGINS_TESTS="tests/image/test_plugins.py"

plugins_half() {
    plugins_base="$(tier_istota_tag)"
    require_tier_istota_image "$plugins_base"
    echo
    echo "[control] plugins: an image with the plugins .pth put back (base ${plugins_base})"
    plugins_tag="istota-test/plugins-pth:${plugins_base##*:}"
    docker build -q -f docker/test/Dockerfile.plugins-pth \
        --build-arg "BASE=$plugins_base" -t "$plugins_tag" docker/test >/dev/null
    plugins_out="$(mktemp)"
    set +e
    ISTOTA_IMAGE_TAG="$plugins_tag" \
        uv run pytest -m image -n0 -q --no-header -rfE -p no:randomly "$PLUGINS_TESTS" 2>&1 | tee "$plugins_out"
    set -e
    for plugins_node in \
            "${PLUGINS_TESTS}::TestTheImage::test_no_pth_names_the_plugins_tree" \
            "${PLUGINS_TESTS}::TestTheSyncedTreeLoads::test_a_plain_interpreter_cannot_import_the_plugin"; do
        if ! grep -Fq "FAILED ${plugins_node}" "$plugins_out"; then
            rm -f "$plugins_out"
            echo "[control] FAILED: plugins did not turn ${plugins_node} red."
            exit 1
        fi
    done
    plugins_list="${PLUGINS_TESTS}::TestTheSyncedTreeLoads::test_skills_list_shows_the_plugin"
    if grep -Fq "FAILED ${PLUGINS_TESTS}::TestTheSyncOneShot" "$plugins_out" \
            || grep -Fq "ERROR ${PLUGINS_TESTS}::TestTheSyncOneShot" "$plugins_out" \
            || grep -Fq "FAILED ${plugins_list}" "$plugins_out" \
            || grep -Fq "ERROR ${plugins_list}" "$plugins_out"; then
        rm -f "$plugins_out"
        echo "[control] FAILED: plugins broke the sync or the loading rather than the path;"
        echo "[control]   TestTheSyncOneShot and ${plugins_list} should still pass."
        exit 1
    fi
    rm -f "$plugins_out"
    echo "[control] OK: plugins turned both absence witnesses red and the sync and loading still ran."
}

NGINX_TESTS="tests/image/test_nginx_ingress.py"

# The shipped tls.conf with its key exchange groups cut to classical X25519,
# bound over the real one through ISTOTA_TEST_NGINX_TLS_CONF (an ISTOTA_TEST
# name, so the suite's environment scrub keeps it). Needs only the nginx image,
# which the tests pull themselves.
tls_groups_half() {
    echo
    echo "[control] tls-groups: nginx with ssl_ecdh_curve X25519"
    tls_dir="$(mktemp -d)"
    sed 's/^ssl_ecdh_curve .*/ssl_ecdh_curve X25519;/' docker/nginx/tls.conf > "${tls_dir}/tls.conf"
    if ! grep -Fxq "ssl_ecdh_curve X25519;" "${tls_dir}/tls.conf"; then
        rm -rf "$tls_dir"
        echo "[control] FAILED: docker/nginx/tls.conf has no ssl_ecdh_curve line to replace."
        exit 1
    fi
    tls_out="$(mktemp)"
    set +e
    ISTOTA_TEST_NGINX_TLS_CONF="${tls_dir}/tls.conf" \
        uv run pytest -m image -n0 -q --no-header -rfE -p no:randomly "$NGINX_TESTS" \
        -k "key_exchange or hybrid or classical" 2>&1 | tee "$tls_out"
    set -e
    rm -rf "$tls_dir"
    for tls_node in \
            "${NGINX_TESTS}::test_the_key_exchange_groups_are_pinned" \
            "${NGINX_TESTS}::test_a_client_offering_only_the_hybrid_group_is_served_with_it" \
            "${NGINX_TESTS}::test_a_default_client_negotiates_the_hybrid_group"; do
        if ! grep -Fq "FAILED ${tls_node}" "$tls_out"; then
            rm -f "$tls_out"
            echo "[control] FAILED: tls-groups did not turn ${tls_node} red."
            exit 1
        fi
    done
    # A server that never started would turn the classical client red too.
    if grep -Fq "FAILED ${NGINX_TESTS}::test_a_classical_client_is_still_served[x25519-only]" "$tls_out" \
            || grep -Fq "ERROR ${NGINX_TESTS}" "$tls_out"; then
        rm -f "$tls_out"
        echo "[control] FAILED: tls-groups broke the handshake probe itself;"
        echo "[control]   the X25519 client should still be served."
        exit 1
    fi
    rm -f "$tls_out"
    echo "[control] OK: tls-groups turned the hybrid witnesses red and an X25519 client was still served."

    # The daemon's half: its OpenSSL floor, asked of a Python image on
    # bookworm's OpenSSL 3.0, which has no ML-KEM.
    echo
    echo "[control] tls-groups: the daemon's OpenSSL floor against ${OLD_OPENSSL_IMAGE}"
    openssl_node="tests/image/test_istota_image.py::TestGroupBTheRuntime::test_the_ssl_module_is_openssl_3_5_or_later"
    openssl_out="$(mktemp)"
    set +e
    ISTOTA_IMAGE_TAG="$OLD_OPENSSL_IMAGE" \
        uv run pytest -m image -n0 -q --no-header -rfE -p no:randomly "$openssl_node" 2>&1 | tee "$openssl_out"
    set -e
    if ! grep -Fq "FAILED ${openssl_node}" "$openssl_out" || ! grep -Fq "assert (3, 0) >= (3, 5)" "$openssl_out"; then
        rm -f "$openssl_out"
        echo "[control] FAILED: the OpenSSL floor did not go red on OpenSSL 3.0."
        exit 1
    fi
    rm -f "$openssl_out"
    echo "[control] OK: the OpenSSL floor went red on OpenSSL 3.0."
}

# python:3.12-slim-bookworm, whose ssl module is OpenSSL 3.0.
OLD_OPENSSL_IMAGE="python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64"

DOCUMENT_RENDER_TESTS="tests/image/test_browser_image.py"

# The share-map bundle with the name it registers its renderer under changed:
# the document loads, the service waits for `window.istotaRender`, and the
# render must go red rather than capture an empty frame.
document_render_half() {
    if [ ! -f web/build-render/share-map.html ]; then
        echo "[control] no render bundle — run \`npm --prefix web run build:render\` first." >&2
        exit 2
    fi
    render_dir="$(mktemp -d)"
    cp -R web/build-render/. "$render_dir/"
    if ! grep -q 'istotaRender' "$render_dir/share-map.html"; then
        rm -rf "$render_dir"
        echo "[control] FAILED: the share-map bundle names no istotaRender to remove." >&2
        exit 1
    fi
    echo
    echo "[control] document-render: the share-map bundle with istotaRender unregistered"
    sed -i.orig 's/istotaRender/istotaRenderGone/g' "$render_dir/share-map.html"
    rm -f "$render_dir/share-map.html.orig"
    render_out="$(mktemp)"
    render_node="${DOCUMENT_RENDER_TESTS}::test_document_render_draws_the_share_map_bundle"
    set +e
    ISTOTA_RENDER_BUNDLE_DIR="$render_dir" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly \
        "$render_node" 2>&1 | tee "$render_out"
    set -e
    rm -rf "$render_dir"
    if ! grep -Fq "FAILED ${render_node}" "$render_out"; then
        rm -f "$render_out"
        echo "[control] FAILED: document-render did not turn ${render_node} red."
        exit 1
    fi
    rm -f "$render_out"
    echo "[control] OK: document-render turned the render witness red without a renderer."
}

BROWSER_CONSOLE_NODE="${DOCUMENT_RENDER_TESTS}::test_the_web_uid_reads_x11vnc_through_the_console_socket"

# The browser image with x11vnc's `-unixsock` argument removed: the instance
# starts, the console directory is there, and the socket never appears.
browser_console_half() {
    browser_base="$(ISTOTA_TEST_PLATFORM="$platform" uv run python -c '
import os
import sys
sys.path.insert(0, ".")
from tests.image.conftest import REPO, _tag_for
raw = os.environ.get("ISTOTA_TEST_PLATFORM", "").strip()
platform = raw if not raw or "/" in raw else f"linux/{raw}"
print(_tag_for(REPO / "docker" / "browser" / "Dockerfile", platform, "browser"))
')"
    if ! docker image inspect "$browser_base" >/dev/null 2>&1; then
        echo "[control] not built yet — run \`uv run pytest -m image -n0 ${BROWSER_CONSOLE_NODE}\` first." >&2
        exit 2
    fi
    echo
    echo "[control] browser-console: x11vnc without -unixsock (base ${browser_base})"
    browser_console_tag="istota-test/browser-no-console-socket:${browser_base##*:}"
    # `FROM ${BASE}` inherits the base image's architecture, so no `--platform`.
    docker build -q -f docker/test/Dockerfile.browser-no-console-socket \
        --build-arg "BASE=$browser_base" -t "$browser_console_tag" docker/test >/dev/null
    browser_console_out="$(mktemp)"
    set +e
    ISTOTA_BROWSER_IMAGE_TAG="$browser_console_tag" ISTOTA_TEST_PLATFORM="$platform" \
        uv run pytest -m image -n0 -q --no-header -p no:randomly \
        "$BROWSER_CONSOLE_NODE" 2>&1 | tee "$browser_console_out"
    set -e
    # Red on the banner, not on an instance that never started.
    if ! grep -Fq "FAILED ${BROWSER_CONSOLE_NODE}" "$browser_console_out" \
            || ! grep -Fq "'connect': 'FileNotFoundError'" "$browser_console_out" \
            || grep -Fq "AssertionError: no live instance" "$browser_console_out"; then
        rm -f "$browser_console_out"
        echo "[control] FAILED: browser-console did not turn ${BROWSER_CONSOLE_NODE} red on the banner."
        exit 1
    fi
    rm -f "$browser_console_out"
    echo "[control] OK: browser-console turned the socket witness red without -unixsock."
}

# The browser image with #902's changes taken back: Chrome's user reads the API's
# token, Chrome reports no sandbox, and a planted user site runs at the next start.
# test_the_read_works_on_a_stand_in_holding_a_token stays green and is not named,
# nor is the secret file's own test: the control does not change that file's mode.
BROWSER_UID_NODES="
${DOCUMENT_RENDER_TESTS}::test_chromes_user_cannot_read_the_api_process[api_environ]
${DOCUMENT_RENDER_TESTS}::test_chromes_user_cannot_read_the_api_process[api_mem]
${DOCUMENT_RENDER_TESTS}::test_no_process_shows_chromes_user_the_token
${DOCUMENT_RENDER_TESTS}::test_websockify_serves_chromes_user_no_link_out_of_its_web_root
${DOCUMENT_RENDER_TESTS}::test_chromes_user_cannot_edit_what_the_api_runs
${DOCUMENT_RENDER_TESTS}::test_every_renderer_is_in_chromes_sandbox
${DOCUMENT_RENDER_TESTS}::test_a_user_site_planted_by_chromes_user_does_not_run_at_the_next_start
"

browser_uid_half() {
    browser_base="$(uv run python -c '
import sys
sys.path.insert(0, ".")
from tests.image.conftest import REPO, _tag_for
print(_tag_for(REPO / "docker" / "browser" / "Dockerfile", "", "browser-native"))
')"
    if ! docker image inspect "$browser_base" >/dev/null 2>&1; then
        echo "[control] not built yet — run \`uv run pytest -m image -n0 ${DOCUMENT_RENDER_TESTS} -k chromes_sandbox\` first." >&2
        exit 2
    fi
    echo
    echo "[control] browser-uid: #902 taken back (base ${browser_base})"
    browser_uid_tag="istota-test/browser-uid-unhardened:${browser_base##*:}"
    docker build -q -f docker/test/Dockerfile.browser-uid-unhardened \
        --build-arg "BASE=$browser_base" -t "$browser_uid_tag" docker/test >/dev/null
    browser_uid_out="$(mktemp)"
    set +e
    ISTOTA_BROWSER_NATIVE_IMAGE_TAG="$browser_uid_tag" \
        uv run pytest -m image -n0 -q --no-header -rf -p no:randomly \
        "${DOCUMENT_RENDER_TESTS}" -k "chromes_user or chromes_sandbox or stand_in or websockify or no_process" \
        2>&1 | tee "$browser_uid_out"
    set -e
    for browser_uid_node in $BROWSER_UID_NODES; do
        if ! grep -Fq "FAILED ${browser_uid_node}" "$browser_uid_out"; then
            rm -f "$browser_uid_out"
            echo "[control] FAILED: browser-uid did not turn ${browser_uid_node} red."
            exit 1
        fi
    done
    # A probe that broke would turn all of them red, the stand-in's read included.
    if grep -Fq "FAILED ${DOCUMENT_RENDER_TESTS}::test_the_read_works_on_a_stand_in_holding_a_token" "$browser_uid_out" \
            || grep -Fq "ERROR ${DOCUMENT_RENDER_TESTS}" "$browser_uid_out"; then
        rm -f "$browser_uid_out"
        echo "[control] FAILED: browser-uid's probe did not run; the stand-in's read failed too."
        exit 1
    fi
    rm -f "$browser_uid_out"
    echo "[control] OK: browser-uid turned each closure's witness red on its own read."
}

if [ -n "$only_run_contract" ]; then
    run_contract_half
    exit 0
fi
if [ -n "$only_forgejo" ]; then
    forgejo_half
    exit 0
fi
if [ -n "$only_browser_console" ]; then
    browser_console_half
    exit 0
fi
if [ -n "$only_browser_uid" ]; then
    browser_uid_half
    exit 0
fi
if [ -n "$only_document_render" ]; then
    document_render_half
    exit 0
fi
if [ -n "$only_rendered_config" ]; then
    rendered_config_half
    exit 0
fi
if [ -n "$only_group_rooms" ]; then
    group_rooms_half
    exit 0
fi
if [ -n "$only_secrets" ]; then
    secrets_half
    exit 0
fi
if [ -n "$only_cli_harness" ]; then
    cli_harness_half
    exit 0
fi
if [ -n "$only_cli_witness" ]; then
    cli_witness_half
    exit 0
fi
if [ -n "$only_web_setup" ]; then
    web_setup_half
    exit 0
fi
if [ -n "$only_plugins" ]; then
    plugins_half
    exit 0
fi
if [ -n "$only_tls_groups" ]; then
    tls_groups_half
    exit 0
fi

istota_half() {
base_tag="$(tier_istota_tag)"

echo "[control] base image: $base_tag"
if ! docker image inspect "$base_tag" >/dev/null 2>&1; then
    echo "[control] not built yet — run \`uv run pytest -m image -n0\` first." >&2
    exit 2
fi

echo "[control] building the forge-less control…"
docker build -q -f docker/test/Dockerfile.no-forge \
    --build-arg "BASE=$base_tag" -t "$control_tag" docker/test >/dev/null

echo "[control] running the groups that must fail…"
set +e
if [ -n "$platform" ]; then
    ISTOTA_IMAGE_TAG="$control_tag" uv run pytest -m image -n0 -q --no-header \
        --platform "$platform" \
        tests/image/test_istota_image.py::TestGroupATheDoctorUmbrella \
        tests/image/test_istota_image.py::TestGroupBTheForgeBinaries
else
    ISTOTA_IMAGE_TAG="$control_tag" uv run pytest -m image -n0 -q --no-header \
        tests/image/test_istota_image.py::TestGroupATheDoctorUmbrella \
        tests/image/test_istota_image.py::TestGroupBTheForgeBinaries
fi
status=$?
set -e

echo
if [ "$status" -eq 0 ]; then
    echo "[control] FAILED: the tier passed on an image with no forge binaries."
    echo "[control] Some assertion is matching nothing. That is the defect."
    exit 1
fi

echo "[control] OK: the istota tier failed on the broken image, as it must."
echo "[control] Read the failures above and confirm they name the missing path."

# The image half of parity row 5: an image whose `istota-drop` skips setpriv.
# The same control image the run-contract half below runs as a stack.
echo
echo "[control] building the no-drop control (row 5, image half)…"
no_drop_tag="istota-test/no-drop:${base_tag##*:}"
docker build -q -f docker/test/Dockerfile.no-drop \
    --build-arg "BASE=$base_tag" -t "$no_drop_tag" docker/test >/dev/null
no_drop_out="$(mktemp)"
set +e
if [ -n "$platform" ]; then
    ISTOTA_IMAGE_TAG="$no_drop_tag" uv run pytest -m image -n0 -q --no-header \
        --platform "$platform" tests/image/test_istota_image.py::TestTheDropToTheDaemonsUser 2>&1 | tee "$no_drop_out"
else
    ISTOTA_IMAGE_TAG="$no_drop_tag" uv run pytest -m image -n0 -q --no-header \
        tests/image/test_istota_image.py::TestTheDropToTheDaemonsUser 2>&1 | tee "$no_drop_out"
fi
set -e
no_drop_node="tests/image/test_istota_image.py::TestTheDropToTheDaemonsUser::test_the_drop_leaves_uid_10001_and_no_capabilities"
if ! grep -Fq "FAILED ${no_drop_node}" "$no_drop_out"; then
    rm -f "$no_drop_out"
    echo "[control] FAILED: the drop witness passed on an image whose drop does nothing."
    exit 1
fi
rm -f "$no_drop_out"
echo "[control] OK: the drop witness failed on the no-drop image."
}

if [ -z "$only_devbox" ]; then
    istota_half
fi


# --------------------------------------------------------------------------
# The devbox half.

devbox_base_tag="$(
    ISTOTA_TEST_PLATFORM="$platform" uv run python -c '
import os, sys
# Spelled exactly as the istota half above, and for the reason stated there:
# `tests/image/conftest.py` reaches `resolve_platform` in the rootdir conftest
# by relative import, so a flat `image.conftest` is a top-level package with
# nothing above it to import from. This half carried the flat spelling and
# raised ImportError on every run — and with `set -e` on an assignment from a
# command substitution, that took the script down before a single devbox
# control was built, leaving a run that read as clean and complete.
sys.path.insert(0, ".")
from tests.image.conftest import _tag_for, DEVBOX_DOCKERFILE, resolve_platform


class _Config:
    def getoption(self, name):
        return None


print(_tag_for(DEVBOX_DOCKERFILE, resolve_platform(_Config()), "devbox"))
'
)"

echo
echo "[control] devbox base image: $devbox_base_tag"
if ! docker image inspect "$devbox_base_tag" >/dev/null 2>&1; then
    echo "[control] not built yet — run \`uv run pytest -m image -n0\` first." >&2
    exit 2
fi

# One control per claim the devbox file makes, and each names the exact
# parametrized node ids it must turn red.
#
# Naming the *class* and checking only the exit status is not enough, and that
# is not hypothetical: the first cut did exactly that, and control 3 passed on
# a UnicodeDecodeError raised inside `subprocess` before its assertion ran.
# Red for the right image, for the wrong reason — indistinguishable from a
# working assertion, and precisely what these controls exist to tell apart.
# So the expected FAILED lines have to appear in pytest's own summary.
#
# Tags carry the base image's revision component. `tests/image/conftest.py`
# reasons at length about why a fixed tag is unsafe when work runs in parallel
# git worktrees — a second `docker build -t <same tag>` moves the tag out from
# under a run in progress — and this script holds a tag across a build plus a
# full pytest invocation, four times over.
control_suffix="${devbox_base_tag##*:}"

run_devbox_control() {
    control_name="$1"
    control_dockerfile="$2"
    control_expect="$3"
    shift 3
    # Remaining args are the node ids that must fail. Held in "$@" rather than
    # an array: macOS ships bash 3.2.

    tag="istota-test/${control_name}:${control_suffix}"
    docker build -q -f "docker/test/${control_dockerfile}" \
        --build-arg "BASE=$devbox_base_tag" -t "$tag" docker/test >/dev/null

    require_devbox_failures "$control_name" "$tag" "$control_expect" "$@"
}

# Run the named node ids against a control image and require every one of them
# to appear on a FAILED line.
#
# Split out from `run_devbox_control` because one control is not a perturbation
# of the built image: `devbox-wrong-uid` builds the real recipe with different
# build args, which is the only way to test that the args work at all. A
# `FROM ${BASE}` image with `usermod -u` applied would turn the same assertion
# red while proving nothing about `ARG DEV_UID`.
require_devbox_failures() {
    control_name="$1"
    tag="$2"
    control_expect="$3"
    shift 3

    echo
    echo "[control] devbox/${control_name}: ${control_expect}"

    # The verdict comes from the captured output, not from `$?` — deliberately.
    # A pipeline reports its *last* command's status, so `| tee` would hand
    # back tee's 0 on a failed run. That is fine here and nowhere else: what
    # this needs to know is which node ids failed, which the status cannot say.
    control_out="$(mktemp)"
    set +e
    if [ -n "$platform" ]; then
        ISTOTA_DEVBOX_IMAGE_TAG="$tag" uv run pytest -m image -n0 -q --no-header \
            --platform "$platform" "$@" 2>&1 | tee "$control_out"
    else
        ISTOTA_DEVBOX_IMAGE_TAG="$tag" uv run pytest -m image -n0 -q --no-header \
            "$@" 2>&1 | tee "$control_out"
    fi
    set -e

    # Every named node id must appear on a FAILED line. `grep -F` because a
    # parametrized id contains `[gh]`, which is a bracket expression to a
    # regex engine and a glob to the shell.
    control_missing=""
    for node in "$@"; do
        if ! grep -Fq "FAILED ${node}" "$control_out"; then
            control_missing="${control_missing} ${node}"
        fi
    done
    rm -f "$control_out"

    if [ -n "$control_missing" ]; then
        echo "[control] FAILED: devbox/${control_name} did not turn these red:"
        for node in $control_missing; do echo "[control]   ${node}"; done
        echo "[control] Expected: ${control_expect}"
        echo "[control] Those assertions are matching nothing, or they failed"
        echo "[control] somewhere other than where they were supposed to."
        exit 1
    fi
    echo "[control] OK: devbox/${control_name} turned every named assertion red."
}

DEVBOX_TESTS="tests/image/test_devbox_image.py"

run_devbox_control \
    "devbox-no-forge" \
    "Dockerfile.devbox-no-forge" \
    "the forge binaries are gone, so the version assertions cannot pass" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_binary_is_present_and_runs[gh]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_binary_is_present_and_runs[glab]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_binary_is_present_and_runs[tea]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_installed_version_matches_this_images_pin[gh-GH_VERSION]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_installed_version_matches_this_images_pin[glab-GLAB_VERSION]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_installed_version_matches_this_images_pin[tea-TEA_VERSION]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_two_images_ship_the_same_version[gh-GH_VERSION]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_two_images_ship_the_same_version[glab-GLAB_VERSION]" \
    "${DEVBOX_TESTS}::TestTheForgeBinariesMatchTheMainImage::test_the_two_images_ship_the_same_version[tea-TEA_VERSION]"

run_devbox_control \
    "devbox-stale-wrapper" \
    "Dockerfile.devbox-stale-wrapper" \
    "the wrapper is present and readable but its bytes differ from src/" \
    "${DEVBOX_TESTS}::TestTheWrapperCopyIsInSync::test_the_image_copy_is_byte_identical_to_the_source"

run_devbox_control \
    "devbox-real-binary-on-path" \
    "Dockerfile.devbox-real-binary-on-path" \
    "gh, glab and tea on PATH are the real CLIs, so what resolves is not the wrapper" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_what_resolves_is_the_python_wrapper_not_a_real_binary[gh]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_what_resolves_is_the_python_wrapper_not_a_real_binary[glab]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_what_resolves_is_the_python_wrapper_not_a_real_binary[tea]"

# The fourth exists because the first three left four of the thirteen
# assertions untouched — two with no control at all, and two that only ever
# went red through a guard raising rather than through their own comparison.
run_devbox_control \
    "devbox-forge-dir-on-path" \
    "Dockerfile.devbox-forge-dir-on-path" \
    "the forge dir is on PATH, so the name resolves ahead of the wrapper" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_name_resolves_to_the_wrapper[gh]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_name_resolves_to_the_wrapper[glab]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_name_resolves_to_the_wrapper[tea]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_real_binary_is_off_path[gh]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_real_binary_is_off_path[glab]" \
    "${DEVBOX_TESTS}::TestTheWrapperIsWhatResolvesByName::test_the_real_binary_is_off_path[tea]"


# --------------------------------------------------------------------------
# The exec transport and the uid, added with the devbox-as-the-development-
# container work.

# The one control that is a real build rather than a perturbation. `DEV_UID`
# and `DEV_GID` exist so the deploy can pass the daemon's own uid, and the only
# way to know the args work is to use them; a `FROM ${BASE}` image with
# `usermod -u` applied would turn the assertion red while telling you nothing
# about `ARG DEV_UID`.
#
# It costs a build of the real recipe from the `useradd` layer down, which is
# uv, rustup and the two forge CLIs — about half a minute on a warm cache, and
# it needs the network on a cold one. The layers above it (apt, Node, Go) are
# shared with the base build that already happened.
#
# **It is also the one that needs `--platform`.** Every other control is
# `FROM ${BASE}` and inherits the base image's architecture. This one starts
# from `debian:trixie-slim`, which is multi-arch, so without the flag an
# `amd64` run builds a native image and hands it to a pytest run that then adds
# `--platform linux/amd64` to `docker run`. The control still goes red — with
# `exec format error`, which is the "red for the right image, for the wrong
# reason" failure this whole file exists to tell apart.
echo
echo "[control] devbox/devbox-wrong-uid: building the real recipe with DEV_UID=1234…"
wrong_uid_tag="istota-test/devbox-wrong-uid:${control_suffix}"
if [ -n "$platform" ]; then
    # `amd64` is what a person types at this script and `linux/amd64` is what
    # Docker wants; `resolve_platform` normalizes for the pytest side and this
    # is the same rule for the build side. Getting it wrong builds natively
    # while the flag claims otherwise, which is the failure being avoided.
    case "$platform" in
        */*) docker_platform="$platform" ;;
        *) docker_platform="linux/${platform}" ;;
    esac
    docker build -q -f docker/devbox/Dockerfile \
        --platform "$docker_platform" \
        --build-arg DEV_UID=1234 --build-arg DEV_GID=1234 \
        -t "$wrong_uid_tag" docker/devbox >/dev/null
else
    docker build -q -f docker/devbox/Dockerfile \
        --build-arg DEV_UID=1234 --build-arg DEV_GID=1234 \
        -t "$wrong_uid_tag" docker/devbox >/dev/null
fi

require_devbox_failures \
    "devbox-wrong-uid" \
    "$wrong_uid_tag" \
    "dev is 1234, so a build with no args did not produce uid 10001" \
    "${DEVBOX_TESTS}::TestTheDevUidBuildArgs::test_the_dev_account_has_the_default_uid_and_gid"

run_devbox_control \
    "devbox-home-owned-by-a-stranger" \
    "Dockerfile.devbox-home-owned-by-a-stranger" \
    "/home/dev belongs to an account that does not exist in the image" \
    "${DEVBOX_TESTS}::TestTheDevUidBuildArgs::test_the_home_directory_belongs_to_the_dev_account"

run_devbox_control \
    "devbox-stale-exec-protocol" \
    "Dockerfile.devbox-stale-exec-protocol" \
    "the vendored protocol module is present and imports, but its bytes differ" \
    "${DEVBOX_TESTS}::TestTheExecTransportIsInstalled::test_the_vendored_protocol_copy_is_byte_identical_to_the_source"

# The transport tests are the ones where an assertion can pass without the
# mechanism, so this is the control that matters most of the four.
run_devbox_control \
    "devbox-no-exec-server" \
    "Dockerfile.devbox-no-exec-server" \
    "the supervisor runs but the server is gone, so nothing ever binds" \
    "${DEVBOX_TESTS}::TestTheExecTransportIsInstalled::test_the_exec_server_is_installed_and_executable" \
    "${DEVBOX_TESTS}::TestTheSupervisorStartsTheTransport::test_the_supervisor_brings_the_transport_up" \
    "${DEVBOX_TESTS}::TestTheSupervisorStartsTheTransport::test_the_supervisor_restarts_the_server_after_it_dies"

# The supervisor's half of `devbox reset`: the server still answers and exits
# with the restart status, and the supervisor respawns it instead of exiting.
run_devbox_control \
    "devbox-restart-respawns" \
    "Dockerfile.devbox-restart-respawns" \
    "the supervisor treats the restart status as a crash and respawns the server" \
    "${DEVBOX_TESTS}::TestTheSupervisorStartsTheTransport::test_a_restart_request_stops_the_supervisor"

run_devbox_control \
    "devbox-workspace-present" \
    "Dockerfile.devbox-workspace-present" \
    "/workspace is back, which an absence assertion can only see if it works" \
    "${DEVBOX_TESTS}::TestTheWorkspaceTmpfsIsGone::test_the_image_has_no_workspace_directory"

echo
if [ -n "$only_devbox" ]; then
    echo "[control] OK: the devbox half of the image tier can see a broken artifact,"
else
    echo "[control] OK: both halves of the image tier can see a broken artifact,"
fi
echo "[control] and every assertion in the devbox file that could pass"
echo "[control] vacuously has one that reaches it."
echo "[control] The eight without one all fail closed; the header says which."

# The run-contract half runs the lean smoke stack, which builds natively; an
# amd64 run of this script leaves it to the native one. So does row 12's.
if [ -z "$platform" ] && [ -z "$only_devbox" ]; then
    run_contract_half
    forgejo_half
    secrets_half
    cli_harness_half
    cli_witness_half
    rendered_config_half
    group_rooms_half
    web_setup_half
    plugins_half
    tls_groups_half
    document_render_half
    browser_console_half
fi
