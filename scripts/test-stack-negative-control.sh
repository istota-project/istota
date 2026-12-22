#!/usr/bin/env bash
# The mutations are literal script text, single-quoted on purpose.
# shellcheck disable=SC2016,SC1003
# Negative controls for host/istota-stack: each breaks one property in a copy of
# the script and requires the tests that witness it to turn red.
#
#   scripts/test-stack-negative-control.sh            # both row 13 controls
#   scripts/test-stack-negative-control.sh skip-verify
#   scripts/test-stack-negative-control.sh user-keyring
#   scripts/test-stack-negative-control.sh bundle-skip-verify   # row M5, update --bundle
#   scripts/test-stack-negative-control.sh images-skip-signature   # row M10, update --images
#   scripts/test-stack-negative-control.sh rotation   # the four release key rotation controls
#   scripts/test-stack-negative-control.sh rotation-without-to-signature
#   scripts/test-stack-negative-control.sh rotation-adopted-before-tag-verifies
#   scripts/test-stack-negative-control.sh retired-key-trusted
#   scripts/test-stack-negative-control.sh rollback-without-object-pin   # rollback across a key rotation
#   scripts/test-stack-negative-control.sh no-drop    # row 5's wrapper half, image tier
#   scripts/test-stack-negative-control.sh rollback   # the upgrade tier's rollback case
#   scripts/test-stack-negative-control.sh setup-web  # the five setup --web controls
#   scripts/test-stack-negative-control.sh setup-unmarked
#   scripts/test-stack-negative-control.sh setup-mint-in-staging
#   scripts/test-stack-negative-control.sh setup-no-lock
#   scripts/test-stack-negative-control.sh setup-no-restore
#   scripts/test-stack-negative-control.sh setup-server-in-foreground
#   scripts/test-stack-negative-control.sh mac-purge  # the nine destroy --purge guards
#   scripts/test-stack-negative-control.sh mac-purge-unmarked
#   scripts/test-stack-negative-control.sh mac-purge-default-folder
#   scripts/test-stack-negative-control.sh mac-purge-app-state
#   scripts/test-stack-negative-control.sh mac-purge-cli-state
#   scripts/test-stack-negative-control.sh mac-purge-own-lima-folder
#   scripts/test-stack-negative-control.sh mac-purge-own-lima-key
#   scripts/test-stack-negative-control.sh mac-purge-lima-key
#   scripts/test-stack-negative-control.sh mac-purge-legacy-state
#   scripts/test-stack-negative-control.sh mac-purge-cli-lima
#
# Row 13 (release integrity) runs in the default suite against a fixture
# repository: tests/test_istota_stack.py. The broken copy is handed over in
# ISTOTA_STACK_SCRIPT. A control passes only when every named node id appears on
# a FAILED line of pytest's summary, so an unrelated failure cannot stand in.
#
# The setup --web controls run the same file's setup classes, and pass only when
# the FAILED and ERROR lines are exactly the named node ids: each breaks one
# property, and a neighbour turning red for the wrong reason fails the control.
#
# The mac-purge controls break host/mac/istota-stack instead, handed to
# tests/test_mac_istota_stack.py in ISTOTA_MAC_STACK_SCRIPT, and pass on the
# same exact-set rule over the purge class.
#
# no-drop runs the image tier's wrapper witness (tests/image/test_stack_wrapper.py)
# against a copy whose exec path skips `istota-drop`, so it needs Docker and a
# built image, and takes minutes.
set -euo pipefail

cd "$(dirname "$0")/.."
SCRIPT=host/istota-stack
mode="${1:-row13}"
work="$(mktemp -d)"
source scripts/test-image-ledger.sh
trap 'rm -rf "$work"; remove_ledger_images' EXIT

ROW13=tests/test_istota_stack.py::TestARefusedTagChangesNothing
BUNDLE_TESTS=tests/test_istota_stack_bundle.py
IMAGES_TESTS=tests/test_istota_stack_images.py
IMAGES_M10="${IMAGES_TESTS}::TestOnlyImagesTheSignedManifestNamesLoad"
STACK_TESTS=tests/test_istota_stack.py
ROTATION_TESTS=tests/test_release_key_rotation.py
MAC_SCRIPT=host/mac/istota-stack
MAC_PURGE=tests/test_mac_istota_stack.py::TestDestroyPurge
SETUP_WEB=(
    "${STACK_TESTS}::TestSetupWebRefuses"
    "${STACK_TESTS}::TestSetupWebMints"
    "${STACK_TESTS}::TestSetupWebLocal"
    "${STACK_TESTS}::TestSetupWebUnfinished"
    "${STACK_TESTS}::TestSetupWebFinished"
    "${STACK_TESTS}::TestSetupCode"
    "${STACK_TESTS}::TestSetupWebRerun"
    "${STACK_TESTS}::TestSetupWebFirstRunSignal"
    "${STACK_TESTS}::TestSetupWebRerunDirect"
    "${STACK_TESTS}::TestSetupCancel"
)

mutate() {
    local expression="$2" copy="$work/istota-stack.$1" source="${3:-$SCRIPT}"
    # A command substitution does not inherit `set -e`: without the exit, a
    # mutation that no longer applies ran the tests against a missing file.
    python3 - "$source" "$copy" "$expression" <<'PY' || exit 1
import re, sys
source, dest, expression = sys.argv[1], sys.argv[2], sys.argv[3]
old, new = expression.split("\n=>\n")
text = open(source).read()
if old not in text:
    sys.exit(f"control mutation does not apply: {old!r}")
open(dest, "w").write(text.replace(old, new, 1))
PY
    chmod +x "$copy"
    echo "$copy"
}

require_red() {
    local label="$1" output="$2"
    shift 2
    local missing=0 node
    for node in "$@"; do
        if ! grep -Fq "FAILED ${node}" "$output"; then
            echo "[control] ${label} did not turn ${node} red" >&2
            missing=1
        fi
    done
    if [ "$missing" -ne 0 ]; then
        tail -40 "$output" >&2
        exit 1
    fi
    echo "[control] OK: ${label} turned every named witness red"
}

require_exactly_red() {
    local label="$1" output="$2"
    shift 2
    local expected actual
    expected="$(printf '%s\n' "$@" | sort -u)"
    actual="$(sed -n -E 's/^(FAILED|ERROR) ([^ ]+).*/\2/p' "$output" | sort -u)"
    if [ "$expected" != "$actual" ]; then
        echo "[control] ${label} did not turn exactly its witnesses red" >&2
        diff <(echo "$expected") <(echo "$actual") | sed -n 's/^</  still green: /p; s/^>/  also red:    /p' >&2 || true
        tail -40 "$output" >&2
        exit 1
    fi
    echo "[control] OK: ${label} turned exactly its named witnesses red ($#)"
}

run_setup_web() {
    local label="$1" copy="$2"
    local output="$work/${label}.out"
    shift 2
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "${SETUP_WEB[@]}" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red "$label" "$output" "$@"
}

run_row13() {
    local label="$1" copy="$2"
    local output="$work/${label}.out"
    shift 2
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "$ROW13" -q --no-header -rf -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_red "$label" "$output" "$@"
}

skip_verify() {
    # Verification gone: whatever the ref names is deployed.
    local copy
    copy="$(mutate skip-verify 'verify_release_tag() {
    local tag="$1" object kind named
=>
verify_release_tag() {
    verified_git rev-parse "refs/tags/$1^{}" 2>/dev/null || verified_git rev-parse "$1"; return
    local tag="$1" object kind named')"
    run_row13 skip-verify "$copy" \
        "${ROW13}::test_an_unsigned_tag_is_refused" \
        "${ROW13}::test_a_lightweight_tag_is_refused" \
        "${ROW13}::test_a_tag_signed_by_another_key_is_refused" \
        "${ROW13}::test_a_branch_name_is_refused" \
        "${ROW13}::test_another_key_in_the_users_own_git_config_is_not_trusted" \
        "${ROW13}::test_a_tag_ref_naming_another_releases_object_is_refused"
}

user_keyring() {
    # Verify against whatever the operator's own git configuration trusts.
    local copy
    copy="$(mutate user-keyring 'GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "$SRC" \
        -c gpg.format=ssh \
        -c "gpg.ssh.allowedSignersFile=${RELEASE_TAG_SIGNERS:-$ALLOWED_SIGNERS}" \
=>
git -C "$SRC" \
        -c gpg.format=ssh \')"
    run_row13 user-keyring "$copy" \
        "${ROW13}::test_another_key_in_the_users_own_git_config_is_not_trusted"
}

bundle_skip_verify() {
    # Row M5: a tag taken from a bundle installed without verify_release_tag.
    # Exactly the three signature witnesses go red; the bundle's other refusals
    # (no such tag, a tag already here, --unsigned) come before the check.
    local copy output="$work/bundle-skip-verify.out"
    copy="$(mutate bundle-skip-verify '    if [ -n "$unsigned" ]; then
        object="$(resolve_unsigned_tag "$tag")"
=>
    if [ -n "$unsigned" ] || [ -n "$bundle" ]; then
        object="$(resolve_unsigned_tag "$tag")"')"
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "$BUNDLE_TESTS" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red bundle-skip-verify "$output" \
        "${BUNDLE_TESTS}::TestABundledTagIsVerified::test_an_unsigned_tag_is_refused" \
        "${BUNDLE_TESTS}::TestABundledTagIsVerified::test_a_lightweight_tag_is_refused" \
        "${BUNDLE_TESTS}::TestABundledTagIsVerified::test_a_tag_signed_by_another_key_is_refused"
}

images_skip_signature() {
    # Row M10: an images manifest loaded without its signature checked. Exactly
    # the four signature witnesses go red; a missing .sig is refused before the
    # check, and the tag, digest and ID refusals do not depend on it.
    local copy output="$work/images-skip-signature.out"
    copy="$(mutate images-skip-signature '    if ! images_manifest_signed "$manifest" "$signature"; then
=>
    if false; then')"
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "$IMAGES_TESTS" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red images-skip-signature "$output" \
        "${IMAGES_M10}::test_a_manifest_signed_by_another_key_is_refused" \
        "${IMAGES_M10}::test_a_signature_that_is_not_one_is_refused" \
        "${IMAGES_M10}::test_the_release_keys_git_signature_is_not_an_images_signature" \
        "${IMAGES_M10}::test_a_key_trusted_for_git_alone_does_not_sign_images"
}

setup_unmarked() {
    # Whatever staging holds is installed, setup-done or not.
    local copy
    copy="$(mutate setup-unmarked '    if [ ! -f "${staging}/setup-done" ] || [ -L "${staging}/setup-done" ]; then
        setup_did_not_finish "$rc"
    fi
=>
')"
    run_setup_web setup-unmarked "$copy" \
        "${STACK_TESTS}::TestSetupWebUnfinished::test_a_failed_run_changes_neither_env_file_and_cleans_up" \
        "${STACK_TESTS}::TestSetupWebUnfinished::test_a_clean_exit_without_the_marker_is_still_a_failure" \
        "${STACK_TESTS}::TestSetupWebUnfinished::test_a_timeout_says_so_and_keeps_its_code" \
        "${STACK_TESTS}::TestSetupWebUnfinished::test_a_lockout_says_to_run_again_and_keeps_its_code" \
        "${STACK_TESTS}::TestSetupWebUnfinished::test_a_secret_written_before_the_failure_is_named" \
        "${STACK_TESTS}::TestSetupWebFinished::test_a_linked_marker_is_not_a_finished_setup" \
        "${STACK_TESTS}::TestSetupWebRerun::test_without_the_marker_the_previous_setup_is_put_back" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_failed_restore_leaves_the_stack_stopped_and_names_the_snapshot" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_failed_start_after_the_restore_says_to_run_up" \
        "${STACK_TESTS}::TestSetupCancel::test_a_cancel_during_a_re_run_puts_the_previous_setup_back"
}

setup_mint_in_staging() {
    # The code, certificate and key minted straight into staging, which is
    # handed to uid 10001, rather than into root's .setup/. Root gets copies
    # back, so printing and setup-code still work and the witness is the
    # staged files' mode, not a file missing from .setup/.
    local copy
    copy="$(mutate setup-mint-in-staging '    mint_setup_files "$publish" "$local_mode" "$setup_rerun"
    new_staging
    install -m 0400 "${SETUP_DIR}/code" "${staging}/setup-code"
    if [ -z "$local_mode" ]; then
        install -m 0400 "${SETUP_DIR}/cert.pem" "${staging}/cert.pem"
        install -m 0400 "${SETUP_DIR}/key.pem" "${staging}/key.pem"
    fi
=>
    new_staging
    SETUP_DIR="$staging" mint_setup_files "$publish" "$local_mode" "$setup_rerun"
    mv "${staging}/code" "${staging}/setup-code"
    cp "${staging}/setup-code" "${SETUP_DIR}/code"
    for f in instructions cert.pem key.pem; do
        if [ -e "${staging}/${f}" ]; then cp "${staging}/${f}" "${SETUP_DIR}/${f}"; fi
    done
')"
    run_setup_web setup-mint-in-staging "$copy" \
        "${STACK_TESTS}::TestSetupWebMints::test_the_code_and_certificate_are_root_s_and_the_copies_read_only"
}

setup_no_lock() {
    # No setup lock taken: setup-code, which answers only while it is held,
    # says no setup is running. A second run is still refused, by the stack
    # lock, so the second-run test is not this control's witness.
    local copy
    copy="$(mutate setup-no-lock '    setup_lock take || die "could not take ${SETUP_DIR}/lock; nothing was done."
=>
')"
    run_setup_web setup-no-lock "$copy" \
        "${STACK_TESTS}::TestSetupCode::test_during_a_setup_it_prints_the_instructions"
}

setup_no_restore() {
    # An abandoned re-run starts the stack without putting the snapshot back,
    # so it would run whatever config a Finish that failed partway wrote.
    local copy
    copy="$(mutate setup-no-restore '    if ! ISTOTA_CONFIG_READ_ONLY=false oneshot -v "${SECRETS_DIR}:/vm/secrets" \
            "$(main_service)" istota setup --restore "/data/config/${RERUN_SNAPSHOT}" --vm-dir /vm; then
=>
    if ! true; then
')"
    run_setup_web setup-no-restore "$copy" \
        "${STACK_TESTS}::TestSetupWebRerun::test_without_the_marker_the_previous_setup_is_put_back" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_signal_during_the_wait_puts_the_previous_setup_back_at_once" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_second_signal_does_not_cut_the_restore_short" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_failed_restore_leaves_the_stack_stopped_and_names_the_snapshot" \
        "${STACK_TESTS}::TestSetupCancel::test_a_cancel_during_a_re_run_puts_the_previous_setup_back"
}

setup_server_in_foreground() {
    # The server in the foreground: bash holds a trapped signal until the
    # foreground command returns, so a Ctrl-C or a stop waits for the server,
    # up to an idle hour, and nothing removes its container.
    local copy
    copy="$(mutate setup-server-in-foreground '"$(main_service)" istota setup --web "${force_arg[@]}" --vm-dir /vm "${local_arg[@]}" &
    setup_server_pid=$!
    wait "$setup_server_pid" || rc=$?
=>
"$(main_service)" istota setup --web "${force_arg[@]}" --vm-dir /vm "${local_arg[@]}" || rc=$?
')"
    run_setup_web setup-server-in-foreground "$copy" \
        "${STACK_TESTS}::TestSetupWebRerun::test_a_signal_during_the_wait_puts_the_previous_setup_back_at_once" \
        "${STACK_TESTS}::TestSetupWebFirstRunSignal::test_a_signal_removes_the_server_and_restores_nothing"
}

run_mac_purge() {
    local label="$1" copy="$2"
    local output="$work/${label}.out" dir="$work/${label}"
    shift 2
    # The script finds its Lima template at ../lima beside itself.
    mkdir -p "${dir}/mac" "${dir}/lima"
    cp host/lima/istota.yaml "${dir}/lima/istota.yaml"
    mv "$copy" "${dir}/mac/istota-stack"
    copy="${dir}/mac/istota-stack"
    ISTOTA_MAC_STACK_SCRIPT="$copy" uv run pytest "$MAC_PURGE" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red "$label" "$output" "$@"
}

mac_purge_unmarked() {
    # Any folder the state names is deleted, workspace or not.
    local copy
    copy="$(mutate mac-purge-unmarked '    if [ ! -f "${folder}/${MARKER}" ] || [ -L "${folder}/${MARKER}" ]; then
        echo "it has no ${MARKER}, so it may not be a workspace"
        return 0
    fi
=>
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-unmarked "$copy" \
        "${MAC_PURGE}::test_a_folder_without_the_marker_is_kept" \
        "${MAC_PURGE}::test_a_kept_folder_keeps_the_key_its_backups_need"
}

mac_purge_default_folder() {
    # The folder comes from workspace_or_default, so an instance with no state
    # of its own takes ~/Istota, which another instance may be using.
    local copy
    copy="$(mutate mac-purge-default-folder '    local status="$1" folder refusal="" key="" key_refusal="" state="" old="" answer=""
    folder="$(state_get WORKSPACE)"
=>
    local status="$1" folder refusal="" key="" key_refusal="" state="" old="" answer=""
    folder="$(workspace_or_default)"
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-default-folder "$copy" \
        "${MAC_PURGE}::test_an_instance_with_no_recorded_folder_deletes_no_folder"
}

mac_purge_app_state() {
    # The guard looks only at the command-line install's state, so a purge
    # after a move into the Mac app deletes the folder and key the app uses.
    local copy
    copy="$(mutate mac-purge-app-state 'APP_STATE_DIR="${ISTOTA_DESKTOP_STATE_DIR:-${HOME}/Library/Application Support/Istota}"
=>
APP_STATE_DIR=/nonexistent
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-app-state "$copy" \
        "${MAC_PURGE}::test_a_folder_the_mac_app_records_is_kept" \
        "${MAC_PURGE}::test_a_folder_the_mac_apps_vm_mounts_is_kept" \
        "${MAC_PURGE}::test_the_keychain_item_another_install_shares_is_kept" \
        "${MAC_PURGE}::test_the_keychain_item_another_lima_instance_shares_is_kept" \
        "${MAC_PURGE}::test_an_unreadable_lima_yaml_keeps_the_folder"
}

mac_purge_cli_lima() {
    # The app's purge, with LIMA_HOME moved, no longer sees the command-line
    # install's VM in ~/.lima.
    local copy
    copy="$(mutate mac-purge-cli-lima '"${LIMA_HOME:-${HOME}/.lima}"/*/lima.yaml "${HOME}/.lima"/*/lima.yaml \
=>
"${LIMA_HOME:-${HOME}/.lima}"/*/lima.yaml \' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-cli-lima "$copy" \
        "${MAC_PURGE}::test_the_apps_purge_keeps_what_the_command_line_vm_mounts"
}

mac_purge_legacy_state() {
    # The app's purge no longer reads a command-line install's state that is
    # still in ~/.config/istota/.
    local copy
    copy="$(mutate mac-purge-legacy-state '"${old_dir}"/*.env "${HOME}/.config/istota"/*.env; do
=>
"${old_dir}"/*.env; do' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-legacy-state "$copy" \
        "${MAC_PURGE}::test_a_legacy_command_line_state_file_is_seen_from_the_app"
}

mac_purge_cli_state() {
    # The app's own purge, with XDG_CONFIG_HOME moved, no longer sees the
    # command-line install's state in ~/.config/istota-stack.
    local copy
    copy="$(mutate mac-purge-cli-state '    for file in "${STATE_DIR}"/*.env "${HOME}/.config/istota-stack"/*.env \
=>
    for file in "${STATE_DIR}"/*.env \' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-cli-state "$copy" \
        "${MAC_PURGE}::test_the_apps_purge_keeps_what_the_command_line_install_uses"
}

mac_purge_own_lima_folder() {
    # The VM being purged counts as another owner of its own folder, so a
    # real purge never deletes it: its own lima.yaml names the folder.
    local copy
    copy="$(mutate mac-purge-own-lima-folder '        if [ "$(dirname "$file")" -ef "${LIMA_HOME:-${HOME}/.lima}/${INSTANCE}" ]; then continue; fi
=>
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-own-lima-folder "$copy" \
        "${MAC_PURGE}::test_it_removes_the_vm_the_folder_the_key_and_the_state" \
        "${MAC_PURGE}::test_an_old_location_state_file_is_named_and_left" \
        "${MAC_PURGE}::test_after_a_plain_destroy_it_removes_the_leftovers" \
        "${MAC_PURGE}::test_a_folder_the_mac_apps_vm_mounts_is_kept" \
        "${MAC_PURGE}::test_the_keychain_item_another_install_shares_is_kept" \
        "${MAC_PURGE}::test_the_keychain_item_another_lima_instance_shares_is_kept" \
        "${MAC_PURGE}::test_no_keychain_item_is_not_reported_as_kept" \
        "${MAC_PURGE}::test_a_keychain_key_that_is_not_this_vms_does_not_stop_it"
}

mac_purge_own_lima_key() {
    # The same for the Keychain item: the VM's own Lima directory keeps it.
    local copy
    copy="$(mutate mac-purge-own-lima-key '        if [ "$file" -ef "${LIMA_HOME:-${HOME}/.lima}/${INSTANCE}" ]; then continue; fi
=>
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-own-lima-key "$copy" \
        "${MAC_PURGE}::test_it_removes_the_vm_the_folder_the_key_and_the_state" \
        "${MAC_PURGE}::test_after_a_plain_destroy_it_removes_the_leftovers" \
        "${MAC_PURGE}::test_the_keychain_item_another_lima_instance_shares_is_kept" \
        "${MAC_PURGE}::test_a_keychain_key_that_is_not_this_vms_does_not_stop_it"
}

mac_purge_lima_key() {
    # Another install's VM with no state file left no longer holds the key.
    local copy
    copy="$(mutate mac-purge-lima-key '    for file in "${HOME}/.lima/${INSTANCE}" "${APP_STATE_DIR}/lima/${INSTANCE}"; do
=>
    for file in ; do
' "$MAC_SCRIPT")"
    run_mac_purge mac-purge-lima-key "$copy" \
        "${MAC_PURGE}::test_the_keychain_item_another_lima_instance_shares_is_kept"
}

rollback_without_object_pin() {
    # Rollback ignores the tag object update recorded and verifies the previous
    # tag's signature again. Exactly two witnesses go red: the tag the rotation
    # retired the key of is refused, and a moved ref re-signed by the trusted
    # key is accepted. A stale pin and a tag from before the pin are verified
    # either way.
    local copy output="$work/rollback-without-object-pin.out"
    copy="$(mutate rollback-without-object-pin '    pinned="$(env_get "$ENV_FILE" ISTOTA_PREVIOUS_TAG_OBJECT)"
=>
    pinned=""')"
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "${STACK_TESTS}::TestRollback" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red rollback-without-object-pin "$output" \
        "${STACK_TESTS}::TestRollback::test_a_rollback_across_a_rotation_follows_the_pin" \
        "${STACK_TESTS}::TestRollback::test_a_ref_that_moved_since_install_is_refused"
}

run_rotation() {
    local label="$1" copy="$2"
    local output="$work/${label}.out"
    shift 2
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest "$ROTATION_TESTS" -q --no-header -rfE -p no:randomly -n0 --color=no \
        > "$output" 2>&1 || true
    require_exactly_red "$label" "$output" "$@"
}

rotation_without_to_signature() {
    # The walk no longer checks that the incoming key signed the record, so a
    # record whose to line names a key nobody signed with moves the install.
    # A missing .to.sig still stops the walk, at the blob read, so the one
    # witness is a .to.sig made by another key.
    local copy
    copy="$(mutate rotation-without-to-signature '        if ! rotation_signed rotation-to "$to" "${scratch}/${name}.to.sig"; then
            reason="host/release-keys/${name}.to.sig is not a good signature by the key it names"; break
        fi
=>
')"
    run_rotation rotation-without-to-signature "$copy" \
        "${ROTATION_TESTS}::TestARefusedRotationChangesNothing::test_a_to_signature_by_another_key"
}

rotation_adopted_before_tag_verifies() {
    # The walk's head key is adopted before the tag is checked against it, so
    # a tag the head key did not sign still moves host.env, the history and
    # allowed_signers before the refusal. Exactly the five refusals that
    # follow a good record go red; every other refusal stops the walk before
    # it reaches a new key, so there is nothing to adopt.
    local copy
    copy="$(mutate rotation-adopted-before-tag-verifies '    object="$(RELEASE_TAG_SIGNERS="${scratch}/allowed_signers" verify_release_tag "$tag")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        [ -z "$stopped" ] || rotation_log "the release key did not move: ${stopped}"
        [ -z "$object" ] || echo "$object"
        exit "$rc"
    fi
    adopt_release_key "$head" "$followed"
=>
    adopt_release_key "$head" "$followed"
    object="$(RELEASE_TAG_SIGNERS="${scratch}/allowed_signers" verify_release_tag "$tag")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        [ -z "$stopped" ] || rotation_log "the release key did not move: ${stopped}"
        [ -z "$object" ] || echo "$object"
        exit "$rc"
    fi')"
    run_rotation rotation-adopted-before-tag-verifies "$copy" \
        "${ROTATION_TESTS}::TestARefusedRotationChangesNothing::test_a_sequence_gap" \
        "${ROTATION_TESTS}::TestARefusedRotationChangesNothing::test_a_tag_signed_by_a_third_key" \
        "${ROTATION_TESTS}::TestARefusedRotationChangesNothing::test_a_tag_signed_by_the_old_key_carrying_a_record_to_the_new" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_rotation_that_ends_on_it_is_refused" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_key_the_deployed_release_rotated_away_from_is_refused"
}

retired_key_trusted() {
    # No key counts as retired when a signature is checked, so a tag or an
    # images manifest signed by one installs. The rotation signed by a retired
    # key stays refused: verify_and_rotate_release_tag reads the history itself.
    local copy
    copy="$(mutate retired-key-trusted '    [ -n "$1" ] || return 1
    if [ -e "${SRC}/.git/index" ]; then
=>
    return 1
    if [ -e "${SRC}/.git/index" ]; then')"
    run_rotation retired-key-trusted "$copy" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_its_release_is_refused[named]" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_its_release_is_refused[newest]" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_whatever_retired_it[rotation]" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_whatever_retired_it[provision]" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_the_newest_release_already_running_is_refused_too" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_its_bundle_and_its_images_are_refused" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_the_current_keys_release_waits_for_trust_signer" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_second_line_in_allowed_signers_does_not_bring_it_back" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_rotation_that_ends_on_it_is_refused" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_key_the_deployed_release_rotated_away_from_is_refused" \
        "${ROTATION_TESTS}::TestARetiredKeyIsNotTrusted::test_a_rollback_with_no_recorded_object_is_refused"
}

no_drop() {
    local copy output="$work/no-drop.out"
    copy="$(mutate no-drop '${ISTOTA_STACK_EXEC} istota-drop "$@"
=>
${ISTOTA_STACK_EXEC} "$@"')"
    ISTOTA_STACK_SCRIPT="$copy" uv run pytest -m image -n0 tests/image/test_stack_wrapper.py \
        -q --no-header -rf -p no:randomly > "$output" 2>&1 || true
    # Only the uid witness: a root CLI call on this volume reuses the daemon's
    # existing database sidecars, so the root-owned sweep has nothing new to
    # find and stays green under this control. It fails closed (it can only
    # report files that exist).
    require_red no-drop "$output" \
        "tests/image/test_stack_wrapper.py::TestTheVmWrapperExecsAsTheDaemon::test_the_wrapper_runs_as_10001_with_no_capabilities"
}

rollback() {
    # The upgrade tier's rollback case against an image that never refuses.
    local base output="$work/rollback.out" node=tests/image/test_upgrade.py::TestAnOlderImageRefusesANewerSchema
    # Built here: a test run removes its images, so the image tier's is gone.
    base=istota-test/rollback-base:control
    docker build -q -f docker/istota/Dockerfile -t "$base" . >/dev/null
    docker build -q -f docker/test/Dockerfile.no-schema-refusal --build-arg "BASE=$base" \
        -t istota-test/no-schema-refusal:control docker/test >/dev/null
    ISTOTA_IMAGE_TAG=istota-test/no-schema-refusal:control uv run pytest -m image -n0 \
        "$node" -q --no-header -rf -p no:randomly > "$output" 2>&1 || true
    require_red rollback "$output" \
        "${node}::test_the_boot_exits_with_the_schema_refusal" \
        "${node}::test_the_database_keeps_the_newer_stamp" \
        "${node}::test_the_rollback_preflight_says_so_without_writing"
}

case "$mode" in
    row13) skip_verify; user_keyring ;;
    rollback) rollback ;;
    skip-verify) skip_verify ;;
    user-keyring) user_keyring ;;
    bundle-skip-verify) bundle_skip_verify ;;
    images-skip-signature) images_skip_signature ;;
    rollback-without-object-pin) rollback_without_object_pin ;;
    rotation-without-to-signature) rotation_without_to_signature ;;
    rotation-adopted-before-tag-verifies) rotation_adopted_before_tag_verifies ;;
    retired-key-trusted) retired_key_trusted ;;
    rotation) rotation_without_to_signature; rotation_adopted_before_tag_verifies; retired_key_trusted; rollback_without_object_pin ;;
    no-drop) no_drop ;;
    setup-web) setup_unmarked; setup_mint_in_staging; setup_no_lock; setup_no_restore; setup_server_in_foreground ;;
    setup-unmarked) setup_unmarked ;;
    setup-mint-in-staging) setup_mint_in_staging ;;
    setup-no-lock) setup_no_lock ;;
    setup-no-restore) setup_no_restore ;;
    setup-server-in-foreground) setup_server_in_foreground ;;
    mac-purge) mac_purge_unmarked; mac_purge_default_folder; mac_purge_app_state; mac_purge_cli_state
        mac_purge_own_lima_folder; mac_purge_own_lima_key; mac_purge_lima_key; mac_purge_legacy_state; mac_purge_cli_lima ;;
    mac-purge-unmarked) mac_purge_unmarked ;;
    mac-purge-default-folder) mac_purge_default_folder ;;
    mac-purge-app-state) mac_purge_app_state ;;
    mac-purge-cli-state) mac_purge_cli_state ;;
    mac-purge-own-lima-folder) mac_purge_own_lima_folder ;;
    mac-purge-own-lima-key) mac_purge_own_lima_key ;;
    mac-purge-lima-key) mac_purge_lima_key ;;
    mac-purge-legacy-state) mac_purge_legacy_state ;;
    mac-purge-cli-lima) mac_purge_cli_lima ;;
    *) echo "unknown control: $mode" >&2; exit 64 ;;
esac
