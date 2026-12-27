#!/bin/bash
# Prove the vm tier can see a broken VM.
#
# Each control breaks one thing a parity row depends on, on the tier's own VM,
# runs the witness nodes it must turn red, and requires every one of them on a
# FAILED line of pytest's summary (the convention of
# scripts/test-image-negative-control.sh: a control can otherwise pass on an
# unrelated failure). **A clean run of a witness here is the failure.**
#
# The break and its undo live in the witness module's own fixture, keyed on
# ISTOTA_VM_CONTROL, so each is written beside the assertion it targets. Every
# control restores what it broke when its session ends.
#
#   scripts/test-vm-negative-control.sh            # every control
#   scripts/test-vm-negative-control.sh <name>     # one, by name
#
# Controls, grouped by the stack mode they run in:
#
#   local:     mac-home-mounted, rclone-rc-outside-nextcloud (row 7),
#              secret-owned-by-root (row 12),
#              apparmor-unconfined, apparmor-unnarrowed (row 20), no-egress-unit (row 10),
#              every-cred-volume-everywhere (row 11), exec-socket-symlink (row 11),
#              private-block-off (HOST_PRIVATE_BLOCK),
#              devbox-repos-bind (the devbox's repositories mount),
#              browser-on-default-network, no-browser-firewall (row 17),
#              mac-network-unsettled (what the VM and the Mac reach of each other),
#              browser-uid-unhardened (#902), no-vm-reach-rule (#903),
#              no-vpn-firewall, vpn-control-open, vpn-state-unbound (the VPN for web reads),
#              update-without-up, update-without-reprovision (istota-stack update),
#              rollback-without-reprovision (istota-stack rollback)
#              config-apply-not-triggered (the web config editor's host applier)
#              apply-restart-on-any-change, apply-sidecar-not-passed (istota-stack apply)
#              compact-leaves-the-stack-up (istota-stack compact)
#   direct:    certbot-disabled (row 19),
#              security-updates-local-only (ISSUE-1439)
#   any:       no-host-bounds (row 15)
#   nextcloud: no-storage-refusal (row 9), localize-without-config and
#              localize-stops-mount-at-once (istota-stack localize-workspace)
#   host-folder: no-workspace-marker (row L1), host-loopback-unblocked,
#              no-browser-firewall-on-host-folder, gateway-grant-not-refused (row L2),
#              default-mounts-in-template (row L3), mac-shim-without-drop (row L4),
#              no-tunnel-firewall (the public address's tunnel)
#   proxied:   no-allow-list, no-docker-user-rule (row 18),
#              role-user-settings-unchecked (the management role's --check)
#
# The appliance mode's controls (row L3 for the release directory, row M11)
# live with their witnesses in the Mac app's repository, istota-mac.
#
# Run scripts/test-vm.sh first: the controls reuse its VM and images. No arrays:
# macOS ships bash 3.2.
set -euo pipefail

cd "$(dirname "$0")/.."

only="${1:-}"
VM=tests/vm
# Each pytest session leaves the VM running for the next; this script stops it
# at the end unless the caller asked to keep it.
keep="${ISTOTA_VM_KEEP_RUNNING:-}"
export ISTOTA_VM_KEEP_RUNNING=1
ran=0

control() {
    name="$1"
    expect="$2"
    shift 2
    if [ -n "$only" ] && [ "$only" != "$name" ]; then
        return 0
    fi
    ran=1
    echo
    echo "[control] ${name}: ${expect}"
    out="$(mktemp)"
    set +e
    ISTOTA_VM_CONTROL="$name" uv run pytest -m vm -n0 -p no:randomly -q --no-header -rfE "$@" 2>&1 | tee "$out"
    set -e
    missing=""
    for node in "$@"; do
        if ! grep -Fq "FAILED ${node}" "$out"; then
            missing="${missing} ${node}"
        fi
    done
    rm -f "$out"
    if [ -n "$missing" ]; then
        echo "[control] FAILED: ${name} did not turn these red:"
        for node in $missing; do echo "[control]   ${node}"; done
        echo "[control] Expected: ${expect}"
        exit 1
    fi
    echo "[control] OK: ${name} turned every named witness red."
}

C="$VM/test_confinement.py"
control mac-home-mounted \
    "row 7: a Mac directory mounted into the VM" \
    "$C::TestTheDaemonCannotSeeTheMachine::test_the_vm_mounts_no_mac_path_but_the_read_only_checkout"
control rclone-rc-outside-nextcloud \
    "row 7: the mount's rc bound into the daemon under STORAGE=local" \
    "$C::TestTheDaemonCannotSeeTheMachine::test_the_istota_container_binds_only_the_stacks_own_paths"
control secret-owned-by-root \
    "row 12: a secret file on the VM owned by root" \
    "$C::TestTheSecretFilesAreTheDaemons::test_every_secret_file_is_0400_and_owned_by_10001_inside_the_container"
control apparmor-unconfined \
    "row 20: the daemon service with apparmor=unconfined" \
    "$C::TestTheContainerIsConfinedByAppArmor::test_the_istota_profile_is_in_force" \
    "$C::TestTheContainerIsConfinedByAppArmor::test_a_root_exec_cannot_write_core_pattern" \
    "$C::TestTheContainerIsConfinedByAppArmor::test_a_root_exec_cannot_write_the_sysrq_trigger" \
    "$C::TestTheContainerIsConfinedByAppArmor::test_a_root_exec_cannot_bind_proc_sys_kernel"

control apparmor-unnarrowed \
    "row 20: the istota profile without its bind and sysfs mount denies" \
    "$C::TestTheContainerIsConfinedByAppArmor::test_a_root_exec_cannot_bind_proc_sys_kernel"

D="$VM/test_devbox.py"
control no-egress-unit \
    "row 10: the VM without the devbox egress rules" \
    "$D::TestADevboxReachesNoPrivateRange::test_a_devbox_reaches_neither_and_does_reach_the_internet" \
    "$D::TestADevboxReachesNoPrivateRange::test_doctor_reports_the_egress_probe_ok" \
    "$D::TestADevboxReachesNoListenerOnTheVm::test_a_devbox_reaches_no_published_port_on_the_vm"
control every-cred-volume-everywhere \
    "row 11: every credential volume mounted into every devbox" \
    "$D::TestACredentialSocketReachesOnlyItsOwner::test_each_devbox_mounts_only_its_own_credential_volume" \
    "$D::TestACredentialSocketReachesOnlyItsOwner::test_the_one_socket_a_devbox_sees_answers_as_its_owner"
control exec-socket-symlink \
    "row 11: the skill without the no-follow open at the exec socket's leaf" \
    "$D::TestAPlantedSocketSymlinkDoesNotReachAnotherDevbox::test_admins_socket_linked_to_bobs_is_refused"

control private-block-off \
    "HOST_PRIVATE_BLOCK=0, the egress unit re-run" \
    "$D::TestTheLocalNetworkBlock::test_the_daemon_reaches_the_listed_address_only"

control devbox-repos-bind \
    "the devbox's repositories bound by host path rather than as a volume's subpath" \
    "$D::TestTheRepositoriesMount::test_a_repos_directory_linked_out_of_the_state_does_not_start"

control browser-on-default-network \
    "row 17: the browser container on the default network" \
    "$VM/test_browser.py::TestTheBrowserReachesNoPublishedPort::test_the_browser_reaches_nothing_on_the_default_network_by_address"
control no-browser-firewall \
    "row 17: the VM without the firewall outside Chrome" \
    "$VM/test_browser.py::TestTheFirewallOutsideChrome::test_a_raw_socket_reaches_no_private_range_and_does_reach_the_internet" \
    "$VM/test_browser.py::TestTheVmsOwnAddresses::test_the_browser_reaches_no_published_port_on_the_vm"
control no-vm-reach-rule \
    "#903: the VM without the INPUT rules for the browser and the devbox" \
    "$VM/test_browser.py::TestTheVmsOwnAddresses::test_the_browser_reaches_no_listener_on_the_vm" \
    "$D::TestADevboxReachesNoListenerOnTheVm::test_a_devbox_reaches_no_listener_on_the_vm"

control browser-uid-unhardened \
    "#902: the browser with its sandbox and the API's closure taken back" \
    "$VM/test_browser.py::TestWhatChromesUserCanReach::test_every_renderer_is_in_chromes_sandbox" \
    "$VM/test_browser.py::TestWhatChromesUserCanReach::test_chromes_user_cannot_read_the_api_process" \
    "$VM/test_browser.py::TestWhatChromesUserCanReach::test_websockify_serves_chromes_user_no_link_out_of_its_web_root" \
    "$VM/test_browser.py::TestWhatChromesUserCanReach::test_chromes_user_cannot_edit_what_the_api_runs"

N="$VM/test_vpn.py"
control no-vpn-firewall \
    "the VM without the firewall rules for the VPN container" \
    "$N::TestTheVpnContainersReach::test_it_opens_nothing_on_the_network_it_shares" \
    "$N::TestTheVpnContainersReach::test_its_proxy_connects_the_browser_to_no_private_address" \
    "$N::TestTheVpnContainersReach::test_the_browser_reaches_the_proxy_and_no_other_port"
control vpn-control-open \
    "the VPN container without its roles file, so its control server takes a stop from anyone" \
    "$N::TestTheVpnContainersReach::test_the_browser_cannot_stop_it_through_its_proxy"

control vpn-state-unbound \
    "the stack without docker-compose.vpn-state.yml: the host suspends the VPN and no reader learns of it" \
    "$N::TestAVpnThatStaysDown::test_every_reader_sees_the_state_and_cannot_change_it" \
    "$N::TestAVpnThatStaysDown::test_the_browser_reads_the_listed_site_directly" \
    "$N::TestAVpnThatStaysDown::test_webfetch_reads_the_listed_site_directly"

control config-apply-not-triggered \
    "the config editor's applier with istota-config-apply.path and .timer disabled: still pending at the threshold" \
    "$VM/test_config_editor.py::TestAChangeFromTheWeb::test_the_host_picks_the_request_up"

U="$VM/test_update.py::TestAnUpdateToAnotherRef"
control update-without-up \
    "istota-stack update: .env names the new ref and nothing starts it" \
    "$U::test_the_stack_runs_the_new_tags_image_and_is_healthy"
control update-without-reprovision \
    "istota-stack update: the stack moves and provision.sh never runs from the new checkout" \
    "$U::test_the_host_runs_the_new_refs_istota_stack"
R="$VM/test_update.py::TestARollbackToTheRelease"
control rollback-without-reprovision \
    "istota-stack rollback: the stack returns and provision.sh never runs from the older checkout" \
    "$R::test_a_rollback_returns_the_hosts_istota_stack"

control certbot-disabled \
    "row 19: certbot masked before the first issuance" \
    "$VM/test_direct.py::TestDirectIngressServesTls::test_the_certificate_is_issued_and_served" \
    "$VM/test_direct.py::TestDirectIngressServesTls::test_doctor_reports_web_tls_ok"

control security-updates-local-only \
    "ISSUE-1439: provision.sh turning automatic updates on for INGRESS=local alone" \
    "$VM/test_security_updates.py::TestAMachineWithoutIt::test_it_is_on_for_debian_and_for_docker"

control no-host-bounds \
    "row 15: provision.sh without the journal cap and zram" \
    "$VM/test_host.py::TestTheHostIsBounded::test_the_journal_is_capped" \
    "$VM/test_host.py::TestTheHostIsBounded::test_zram_swap_is_on_at_the_roles_priority"

S="$VM/test_settings_apply.py"
control apply-restart-on-any-change \
    "istota-stack apply: a content-only settings change restarts the stack" \
    "$S::TestASidecarReachesTheContainer::test_a_content_only_change_restarts_nothing"
control apply-sidecar-not-passed \
    "istota-stack apply: the sidecar is staged and its path never reaches istota apply" \
    "$S::TestASidecarReachesTheContainer::test_the_credential_changed_and_the_result_says_no_restart"

control compact-leaves-the-stack-up \
    "istota-stack compact --apply: the database is compacted with the daemon and web still running" \
    "$VM/test_compact.py::TestCompact::test_the_stack_was_stopped_and_is_back"

L="$VM/test_localize.py::TestAMountedVmMovesToALocalWorkspace"
control localize-without-config \
    "istota-stack localize-workspace: the copy and the mount change run and config.toml still names the mount" \
    "$L::test_the_config_names_the_local_workspace" \
    "$L::test_a_file_written_before_the_move_is_read_from_the_local_workspace"
control localize-stops-mount-at-once \
    "istota-stack localize-workspace: the mount stopped straight after MOVED.md is written, before rclone uploads it" \
    "$L::test_moved_md_is_in_the_users_nextcloud_folder"

control no-storage-refusal \
    "row 9: an entrypoint without the mount refusal" \
    "$VM/test_nextcloud.py::TestNothingIsWrittenIntoAnUnmountedStore::test_with_the_mount_stopped_the_daemon_does_not_start"

control no-workspace-marker \
    "row L1: an entrypoint without the host folder's marker refusal" \
    "$VM/test_host_folder.py::TestAFolderThatWentAwayIsNotWritten::test_without_its_marker_the_daemon_does_not_start"

H="$VM/test_host_folder.py::TestTheMacLoopbackIsClosedToContainers"
control host-loopback-unblocked \
    "row L2: HOST_LOOPBACK_BLOCK=0, the egress unit re-run" \
    "$H::test_the_daemon_reaches_the_allowed_port_only"
control no-browser-firewall-on-host-folder \
    "row L2: the browser's own DOCKER-USER rules removed, so the allow list opens the model port to it" \
    "$H::test_the_browser_reaches_neither_port"
G="$VM/test_host_folder.py::TestABrowserGrantCannotOpenTheMac"
control gateway-grant-not-refused \
    "row L2: the host gateway's refusal removed from browser-grant-addresses and the grants unit (#953)" \
    "$G::test_the_lookup_leaves_the_gateway_out" \
    "$G::test_the_browser_reaches_neither_mac_port"
M="$VM/test_host_folder.py::TestOnlyTheFolderCrossesFromTheMac"
control default-mounts-in-template \
    "row L3: the template with template:_default/mounts in its base, so the Mac home is mounted" \
    "$M::test_the_vm_mounts_the_read_only_checkout_and_the_folder_alone" \
    "$M::test_the_vm_reads_nothing_of_the_mac_outside_the_folder"
control mac-shim-without-drop \
    "row L4: the Mac CLI's exec sent to compose exec daemon, past istota-drop" \
    "$VM/test_host_folder.py::TestTheMacCliExecsAsTheDaemon::test_the_mac_cli_execs_as_10001_with_no_capabilities"

T="$VM/test_public_address.py::TestWhatTheTunnelReaches"
control no-tunnel-firewall \
    "the VM without the firewall rules for the tunnel's container" \
    "$T::test_it_reaches_no_other_port_of_nginx" \
    "$T::test_it_reaches_no_listener_on_the_vm" \
    "$T::test_it_reaches_no_port_on_the_mac" \
    "$T::test_it_reaches_no_private_range"

control mac-network-unsettled \
    "the VM without hostLoopback off and without the forward that ignores the rest" \
    "$VM/test_mac_network.py::TestTheMacsLocalhost::test_root_in_the_vm_does_not_reach_it" \
    "$VM/test_mac_network.py::TestTheForwardedPorts::test_another_listener_in_the_vm_is_not"

P="$VM/test_proxied.py"
control no-allow-list \
    "row 18: nginx without the UPSTREAM_PROXY allow list" \
    "$P::TestTheProxiedListenerAnswersOnlyTheUpstream::test_nginx_refuses_a_peer_outside_upstream_proxy"
control no-docker-user-rule \
    "row 18: the VM without the proxied listener's DOCKER-USER rule" \
    "$P::TestTheProxiedListenerAnswersOnlyTheUpstream::test_an_outsider_cannot_connect_and_the_upstream_can"
# No userland-proxy control: on Docker Engine 29.9 the setting does not change
# the address an upstream on another host arrives from (tests/vm/test_proxied.py).
control role-user-settings-unchecked \
    "the management role with its user settings skipped under --check, as the ensure loops were" \
    "$VM/test_management_role.py::TestASnapshotIsTheRolesPlan::test_a_check_sees_the_changed_timezone_and_writes_nothing"

if [ "$ran" -eq 0 ]; then
    echo "[control] no control named '${only}'" >&2
    exit 64
fi
if [ "$keep" != "1" ]; then
    limactl stop "${ISTOTA_VM_NAME:-istota-vm-1}" >/dev/null 2>&1 || true
fi
echo
echo "[control] all controls OK"
