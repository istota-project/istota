#!/bin/bash
# Provision a Debian 13 machine dedicated to one istota install. Run as root.
# Idempotent: a failed run can be re-run, and a run after `istota-stack setup`
# picks up host.env (the mount, the firewall rules, the certificate units).
# `istota-stack setup --web` runs it itself when host.env changed.
#
#   host/provision.sh                  # from a checkout, by hand or from Lima
#   ISTOTA_REPO_URL=... provision.sh   # cloud-init clones first, then runs this
#   host/provision.sh --digest         # what a run would act on; changes nothing
#
# Ported from the Ansible role's host tasks (Docker Engine, the userns sysctl,
# zram, the journald cap, the auditd bound, the rclone mount unit, the devbox
# egress rules, the browser watchdog), with the role's values. It installs
# plain files from host/; the units read /srv/app/istota/host.env for the few
# values that differ per machine, so nothing here is a template.
#
# The machine's choices come from /srv/app/istota/host.env, written by
# `istota setup --vm-dir`:
#
#   STORAGE              local | nextcloud (the workspace is the rclone mount;
#                        Talk and the nextcloud skill work in both) |
#                        host-folder (a folder Lima shares in, the local VM)
#   INGRESS              local | proxied | direct
#   DOMAIN, TLS_CERT_SOURCE, UPSTREAM_PROXY, LISTEN_ADDR, LISTEN_PORT
#   RELEASE_SIGNING_KEY  the release key, one line of an SSH public key
#   CLAUDE_CODE_VERSION  the Claude Code pin a build uses, when it uses one
#   INSTALL_NODE         1 for Node.js and npm in the image, 0 for neither; when
#                        absent, in the image only where the developer skill is on
#                        and [devbox] is off (istota-stack)
#   APT_MIRROR           a Debian mirror (http(s)://host/.../debian) in place of
#                        deb.debian.org, for this host's apt and the images'
#                        builds; removing it goes back to deb.debian.org
#   APT_SNAPSHOT         a snapshot.debian.org id (YYYYMMDDTHHMMSSZ) this host's
#                        apt reads Debian's archives at; set by release builds
#                        only, so the source of what they ship stays available
#   SSL_CERT_FILE, SSL_CERT_DIR   certificates the daemon and web trust in place
#                        of the image's, as paths in the container; istota-stack
#   ACME_EMAIL, ACME_SERVER   optional, for certbot in direct mode
#   RCLONE_REMOTE        the rclone remote name in /srv/app/istota/rclone.conf
#   ZRAM_ENABLED         0 to leave swap alone
#   SECURITY_UPDATES_ENABLED  0 to leave automatic updates alone; otherwise
#                        unattended-upgrades installs Debian's security updates
#                        and Docker's, unless apt here is set not to run it
#   HOST_LOOPBACK_BLOCK  1 to drop container traffic to HOST_GATEWAY_ADDR but
#                        its DNS and HOST_LOOPBACK_ALLOW (the local VM, where
#                        Lima's gateway is the Mac's loopback); the egress unit
#   HOST_GATEWAY_ADDR    the host gateway's IPv4 address, for that block
#   HOST_LOOPBACK_ALLOW  TCP ports on it containers may still reach, separated
#                        by spaces or commas
#   HOST_PRIVATE_BLOCK   1 to drop what containers open to private addresses
#                        but for DNS and HOST_PRIVATE_ALLOW; off by default,
#                        since a Nextcloud or a model server may be on the
#                        local network
#   HOST_PRIVATE_ALLOW   addresses they may still reach, ADDRESS[/PREFIX][:PORT]
#                        in IPv4, separated by spaces or commas
#   ISTOTA_BROWSER_SUBNET  a x.y.z.0/24 for the browser's network, when the default
#                        172.29.0.0/24 is taken here; the browser is its .2
#   LOCAL_FORWARD_PORT   the Mac port Lima forwards to this VM, written by the
#                        Mac's istota-stack and empty on a server; setup
#                        publishes nginx and its setup page on it
#   ISTOTA_LOCAL_LAYERS  the layers `istota-stack local-layers` builds on a
#                        release's loaded images, separated by spaces or commas
#                        (claude-code, chrome); all of them when absent, none
#                        when empty. A server builds neither and never reads it
#   ISTOTA_DESKTOP_APP   1 on a VM the Mac's `istota-stack create --appliance`
#                        made, whose images are a release's: a setup or
#                        check-image adds what they lack as local layers rather
#                        than rebuilding them. Empty on a server
#   SITE_DIR             a directory of static files nginx serves read-only at /,
#                        in place of the redirect to the web UI; istota-stack
#                        refuses one that overlaps a directory the stack writes
#
# /srv/app/istota/release-key-history, beside it and never in host.env, records
# each change of release key (istota-stack's header says how). A
# RELEASE_SIGNING_KEY that history retired is not written to allowed_signers:
# the key allowed_signers holds goes back into host.env instead, since a role
# or an operator may still write the old key there.
set -euo pipefail
# The checkout it clones is what the images are built from: under a hardened
# umask (027) it would be root-only, and out of uid 10001's reach in them.
umask 022

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$HERE")"
STACK="${ISTOTA_STACK_DIR:-/srv/app/istota}"
HOST_ENV="${STACK}/host.env"
ISTOTA_UID=10001
UNITS=/etc/systemd/system

log() { echo "[provision] $*"; }
die() { echo "[provision] $*" >&2; exit 1; }

# What this run acts on: host.env, rclone.conf, .env's COMPOSE_PROFILES (the
# browser watchdog) and the checkout's commit (the release's host/ files). A
# successful run records it in .provisioned, so the management role can tell
# a run a failed play never finished from one already done. `--digest` prints
# it and changes nothing.
inputs_digest() {
    {
        printf 'host.env\n'; cat "$HOST_ENV" 2>/dev/null || true
        printf '\0rclone.conf\n'; cat "${STACK}/rclone.conf" 2>/dev/null || true
        printf '\0profiles\n'; grep -E '^COMPOSE_PROFILES=' "${STACK}/.env" 2>/dev/null || true
        printf '\0release\n'; cat "${STACK}/src/.git/HEAD" 2>/dev/null || true
    } | sha256sum | cut -d' ' -f1
}

if [ "${1:-}" = "--digest" ]; then
    inputs_digest
    exit 0
fi

[ "$(id -u)" -eq 0 ] || die "run as root"
digest="$(inputs_digest)"
[ -r /etc/debian_version ] || die "this is for Debian 13"
# A run that dies partway may already have installed this checkout's host files.
# With the old record left in place, a rollback to the inputs it names would
# read as provisioned and keep them (ISSUE-710).
rm -f "${STACK}/.provisioned"

# host.env, if setup has written one. Values only; the file is not executed.
host_env() {
    [ -f "$HOST_ENV" ] || return 0
    awk -F= -v k="$1" '$1 == k { sub(/^[^=]*=/, ""); v = $0 } END { if (v != "") print v }' "$HOST_ENV"
}

# The workspace mount's directory on this VM, by host.env's STORAGE: the
# rclone mount's for nextcloud (and for local, which mounts nothing there), the
# folder Lima shares in for host-folder. provision.sh installs istota-stack and
# cannot source it, so each carries this; tests/test_host_units.py holds the
# two equal.
mount_dir_for_storage() {
    case "$1" in
        host-folder) echo /srv/mount/host-folder ;;
        *) echo /srv/mount/nextcloud/content ;;
    esac
}

# The workspace mount, outside the stack directory: the rclone mount at the
# path the bare-metal installs use (mount-nextcloud.service names it too), or
# the local VM's shared folder. The override is the tests'.
MOUNT_DIR="${ISTOTA_MOUNT_DIR:-$(mount_dir_for_storage "$(host_env STORAGE)")}"
# The folder is the user's own on the Mac: a mode or owner set on it here
# reaches their home directory, so nothing here creates or changes it.
host_folder=""
[ "$(host_env STORAGE)" != "host-folder" ] || host_folder=1

changed_file() {
    # Write $2 to $1 when it differs; answer whether it did. The mode is set
    # either way: a file written under a hardened umask keeps its content, so
    # an unchanged one would otherwise stay root-only for good.
    local path="$1" content="$2"
    if [ -f "$path" ] && [ "$(cat "$path")" = "$content" ]; then
        chmod 0644 "$path"
        return 1
    fi
    install -d "$(dirname "$path")"
    printf '%s\n' "$content" > "$path"
    chmod 0644 "$path"
    return 0
}

# allowed_signers from host.env's RELEASE_SIGNING_KEY ($1), unless the history
# retired it. What is retired is istota-stack's rule, read through its
# `release-key` verb from the checkout this runs from, so the rule exists once.
# A retired key, with allowed_signers on a current one, puts that one back into
# host.env (through `istota-stack host-env`, its writer for other scripts) and
# sets release_key_repaired; with no current key to keep, nothing is written.
# Otherwise the key is written, a change of key with a history line first, the
# order an update writes them in. Without a fingerprint (no ssh-keygen) it
# writes as before the history existed: an update's own check is the safety.
write_release_key() {
    local signing_key="$1" state key_fp current current_fp retired
    state="$(ISTOTA_STACK_DIR="$STACK" bash "${HERE}/istota-stack" release-key)" || state=""
    key_fp="$(printf '%s\n' "$signing_key" | ssh-keygen -l -E sha256 -f - 2>/dev/null | awk '{ print $2 }')" || key_fp=""
    if [ -z "$state" ] || [ -z "$key_fp" ]; then
        log "WARNING: could not check RELEASE_SIGNING_KEY against ${STACK}/release-key-history; writing allowed_signers from it."
        changed_file "${STACK}/allowed_signers" "releases namespaces=\"git,istota-images\" ${signing_key}" || true
        return 0
    fi
    current="$(sed -n 's/^key=//p' <<<"$state")"
    current_fp="$(sed -n 's/^fingerprint=//p' <<<"$state")"
    retired="$(sed -n 's/^retired=//p' <<<"$state")"
    if grep -qxF -- "$key_fp" <<<"$retired"; then
        if [ -n "$current" ] && [ -n "$current_fp" ] && ! grep -qxF -- "$current_fp" <<<"$retired"; then
            if ISTOTA_STACK_DIR="$STACK" bash "${HERE}/istota-stack" host-env "RELEASE_SIGNING_KEY=${current}" >/dev/null; then
                release_key_repaired=1
                log "RELEASE_SIGNING_KEY in host.env is a retired key (${key_fp}); kept ${current_fp} from allowed_signers"
            else
                log "WARNING: RELEASE_SIGNING_KEY in host.env is a retired key (${key_fp}), and putting ${current_fp} back into ${HOST_ENV} failed; allowed_signers is unchanged."
            fi
        else
            log "WARNING: RELEASE_SIGNING_KEY in host.env is a retired key (${key_fp}) and allowed_signers holds no current one; nothing written. Run istota-stack trust-signer with the release key."
        fi
        return 0
    fi
    if [ -n "$current_fp" ] && [ "$current_fp" != "$key_fp" ]; then
        printf -- '- %s %s %s provision\n' "$current_fp" "$key_fp" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "${STACK}/release-key-history"
        chmod 0644 "${STACK}/release-key-history"
    fi
    changed_file "${STACK}/allowed_signers" "releases namespaces=\"git,istota-images\" ${signing_key}" || true
}

# An install the old Ansible role converged has its own mount-nextcloud.service,
# at this path, run as its service user. While that unit is enabled or running
# the install is live: replacing, stopping or chowning it pulls the workspace
# from under its daemon. The export disables it; the run after that takes over.
bare_metal_mount_live() {
    local unit="${UNITS}/mount-nextcloud.service"
    [ -f "$unit" ] || return 1
    grep -qx "User=${ISTOTA_UID}" "$unit" && return 1
    systemctl is-enabled --quiet mount-nextcloud.service 2>/dev/null \
        || systemctl is-active --quiet mount-nextcloud.service 2>/dev/null
}

# The certificate a reverse proxy pins (INGRESS=proxied, TLS_CERT_SOURCE=
# self-signed): made once and never replaced, since a new one breaks the pin.
# Ten years, for the same reason; the proxy trusts this one certificate, not a
# chain, so its lifetime is the only expiry there is.
ensure_self_signed_cert() {
    local dir="$1" domain="$2" addr="$3" names fingerprint
    if [ ! -s "${dir}/fullchain.pem" ] || [ ! -s "${dir}/privkey.pem" ]; then
        names="DNS:${domain}"
        [ -n "$addr" ] && names="${names},IP:${addr}"
        install -d -m 0755 "$dir"
        (umask 077; openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
            -days 3650 -subj "/CN=${domain}" -addext "subjectAltName=${names}" \
            -keyout "${dir}/privkey.pem" -out "${dir}/fullchain.pem" 2>/dev/null)
        chmod 0600 "${dir}/privkey.pem"
        chmod 0644 "${dir}/fullchain.pem"
        log "made a self-signed certificate for ${names} in ${dir}"
    fi
    fingerprint="$(openssl x509 -in "${dir}/fullchain.pem" -noout -fingerprint -sha256 | cut -d= -f2)"
    log "the reverse proxy pins ${dir}/fullchain.pem (SHA-256 ${fingerprint}): copy that file to it,"
    log "  forward to https://, and verify against it, e.g. in nginx: proxy_ssl_verify on;"
    log "  proxy_ssl_trusted_certificate <the copy>; proxy_ssl_name ${domain}; (docs/how-to/operate/set-up-ingress-and-tls.md)"
}

export DEBIAN_FRONTEND=noninteractive

# --- Packages and Docker Engine ----------------------------------------------
# Docker's own apt repository, not Debian's docker.io: the compose plugin and a
# current Engine come from there, as in the role.
#
# The offline rule: apt-get update runs only when a package this run installs
# is missing, and an installed one is left at its version. The Mac app's
# appliance disk has every package already, so its first boot makes no network
# request (row M11). Updates to what is installed come from unattended-upgrades
# (below), or the operator's own apt where that is off.
#
# unattended-upgrades and apt-daily hold apt's locks for minutes at a time.
# apt's DPkg::Lock::Timeout covers neither the package lists' lock nor dpkg and
# apt-mark, so each command that takes one is retried here instead.
apt_wait() {
    local timeout="${ISTOTA_APT_LOCK_TIMEOUT:-1200}" waited=0 rc err
    while :; do
        rc=0
        err="$(LC_ALL=C "$@" 2>&1 >/dev/null)" || rc=$?
        if [ "$rc" -eq 0 ] || [ "$waited" -ge "$timeout" ] \
                || ! grep -qiE 'could not get lock|unable to (lock|acquire)|was locked by' <<<"$err"; then
            break
        fi
        [ "$waited" -gt 0 ] || log "another program holds apt's lock (automatic updates, usually); waiting up to ${timeout}s"
        sleep 5
        waited=$((waited + 5))
    done
    [ -z "$err" ] || printf '%s\n' "$err" >&2
    return "$rc"
}
apt_lists_fresh=""
package_installed() {
    [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null)" = installed ]
}
apt_install() {
    local package missing=()
    for package in "$@"; do
        package_installed "$package" || missing+=("$package")
    done
    [ "${#missing[@]}" -gt 0 ] || return 0
    if [ -z "$apt_lists_fresh" ]; then
        # `|| return`: a caller that tolerates a failure suspends errexit in here.
        apt_wait apt-get update -qq || return
        apt_lists_fresh=1
    fi
    apt_wait apt-get install -y -qq --no-install-recommends "${missing[@]}"
}

# istota-stack carries the same check for the build arg; tests hold the two equal.
valid_apt_mirror() {
    [[ "$1" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~%-]+)+$ ]]
}

# APT_MIRROR: Debian's main archive at that mirror instead of deb.debian.org,
# whose CDN stalls some connections. Only deb.debian.org/debian and the mirror
# this set last (recorded in STATE) are replaced, so a third-party repository
# whose path also ends in /debian stays, and so does the security archive. An
# empty value puts deb.debian.org back where a mirror was recorded.
use_apt_mirror() {
    local mirror="$1" state="$2" root="$3" previous="" target file pattern
    if [ -n "$mirror" ] && ! valid_apt_mirror "$mirror"; then
        log "WARNING: APT_MIRROR '${mirror}' is not an http(s) URL ending in a path; apt keeps its sources."
        return 0
    fi
    if [ -f "$state" ]; then previous="$(cat "$state")"; fi
    [ -n "$mirror" ] || [ -n "$previous" ] || return 0
    target="${mirror:-https://deb.debian.org/debian}"
    pattern='https?://deb\.debian\.org/debian'
    if [ -n "$previous" ] && valid_apt_mirror "$previous"; then
        pattern="${pattern}|${previous//./\\.}"
    fi
    for file in "${root}/etc/apt/mirrors/debian.list" "${root}/etc/apt/sources.list.d/debian.sources" \
                "${root}/etc/apt/sources.list"; do
        [ -f "$file" ] || continue
        sed -i -E "s#(^|[[:space:]])(${pattern})/?([[:space:]]|\$)#\1${target}\3#" "$file"
    done
    if [ -n "$mirror" ]; then
        [ "$mirror" = "$previous" ] || log "apt uses ${mirror} for Debian's main archive"
        printf '%s\n' "$mirror" > "$state"
    else
        log "apt uses deb.debian.org again"
        rm -f "$state"
    fi
}

# APT_SNAPSHOT: apt 3's own snapshot support, so a release build installs what
# snapshot.debian.org held at that moment and the source of every package it
# ships can still be fetched. Snapshot Release files are past their Valid-Until,
# hence the second line; both go when the key does, so a user's VM made from
# such a disk reads the live archives again on its first provision.
use_apt_snapshot() {
    local snapshot="$1" conf="$2"
    if [ -z "$snapshot" ]; then
        if [ -e "$conf" ]; then
            rm -f "$conf"
            log "apt reads Debian's live archives again"
        fi
        return 0
    fi
    if ! [[ "$snapshot" =~ ^[0-9]{8}T[0-9]{6}Z$ ]]; then
        log "WARNING: APT_SNAPSHOT '${snapshot}' is not a snapshot id (YYYYMMDDTHHMMSSZ); apt is left as it was."
        return 0
    fi
    if changed_file "$conf" "APT::Snapshot \"${snapshot}\";
Acquire::Check-Valid-Until \"false\";"; then
        log "apt reads Debian's archives at snapshot ${snapshot}"
    fi
}

# rclone for the Nextcloud mount: rclone.org's own .deb, pinned by version and
# per-arch SHA-256 (from the release's signed SHA256SUMS), never Debian's
# package (#694). Debian builds rclone against its own 2016 bazil.org/fuse,
# which answers any plain errno with EIO, so every xattr call on a workspace
# file fails and shutil.copy2 out of the mount breaks. rclone.org's builds use
# the fuse rclone pins, which passes the errno through. Held, so apt never
# swaps Debian's build back in.
RCLONE_VERSION=1.75.2
RCLONE_SHA256_AMD64=efbfe852181f7191eb3c9043ed1ab49c9b2d0ba045c61c926a5da111c939ec5c
RCLONE_SHA256_ARM64=b8ba161d5c837206fad79ff1aabf0a81aa02a5fb164cdbc0ff5db4160aecd278
# The package's binary, which the mount unit runs, asked by path: a host moved
# from the Ansible role keeps that role's rclone in /usr/local/bin, ahead on PATH,
# and asking that one would reinstall the package on every run.
RCLONE_BIN=/usr/bin/rclone
install_rclone() {
    local have arch sha tmp
    have="$("$RCLONE_BIN" version 2>/dev/null || true)"
    if [ "${have%%$'\n'*}" = "rclone v${RCLONE_VERSION}" ]; then
        # A run killed between the install and the hold left it unheld.
        apt_wait apt-mark hold rclone
        return 0
    fi
    arch="$(dpkg --print-architecture)"
    case "$arch" in
        amd64) sha="$RCLONE_SHA256_AMD64" ;;
        arm64) sha="$RCLONE_SHA256_ARM64" ;;
        *) die "no pinned rclone checksum for ${arch}" ;;
    esac
    tmp="$(mktemp -d)"
    curl -fsSL -o "${tmp}/rclone.deb" \
        "https://downloads.rclone.org/v${RCLONE_VERSION}/rclone-v${RCLONE_VERSION}-linux-${arch}.deb"
    if ! echo "${sha}  ${tmp}/rclone.deb" | sha256sum -c - >/dev/null 2>&1; then
        rm -rf "$tmp"
        die "rclone ${RCLONE_VERSION} for ${arch} does not match its pinned SHA-256"
    fi
    apt_wait dpkg -i "${tmp}/rclone.deb"
    rm -rf "$tmp"
    apt_wait apt-mark hold rclone
    log "installed rclone ${RCLONE_VERSION} from rclone.org (was: ${have%%$'\n'*})"
}

# Whether the running mount's process is an rclone other than the one on disk:
# dpkg replaced it under the mount, in this run or one that died before the
# restart. Read off the process, so a re-run still sees it.
mount_runs_stale_rclone() {
    local pid exe
    pid="$(systemctl show -p MainPID --value mount-nextcloud.service 2>/dev/null || true)"
    [ -n "$pid" ] && [ "$pid" != 0 ] || return 1
    exe="$(readlink "/proc/${pid}/exe" 2>/dev/null)" || return 1
    [ "$exe" != "$RCLONE_BIN" ]
}

# rclone uploads a closed file 5 seconds after its last close, and a stop
# before then leaves it dirty in the VFS cache, where nothing uploads it while
# the mount stays off: localize-workspace's MOVED.md did that (#739). Only the
# current remote's cache counts; another's is never uploaded by this mount.
# export-bare-metal.sh carries the same Dirty pattern (held by a test).
RCLONE_CACHE="${ISTOTA_RCLONE_CACHE_DIR:-/var/cache/istota-rclone}"

# The name rclone keeps the mount's cache under. With a dav_prefix the wizard
# writes RCLONE_REMOTE as an alias of `<webdav>:<prefix>`, and the cache is
# keyed by the webdav remote, not the alias.
mount_cache_name() {
    local remote target
    remote="$(host_env RCLONE_REMOTE)"
    [ -n "$remote" ] || return 0
    target="$(awk -v section="[${remote}]" '
        $0 == section { inside = 1; next }
        /^\[/ { inside = 0 }
        inside && $1 == "type" { sub(/^[^=]*=[ \t]*/, ""); type = $0 }
        inside && $1 == "remote" { sub(/^[^=]*=[ \t]*/, ""); target = $0 }
        END { if (type == "alias") { sub(/:.*/, "", target); print target } }
    ' "${STACK}/rclone.conf" 2>/dev/null || true)"
    echo "${target:-$remote}"
}

# The mount's rc (#939): the socket's directory, the daemon's uid's alone, and
# the password file systemd hands rclone and the daemon reads, root's and
# readable by group 10001. Prints "new" when it wrote a password, which a
# running mount does not have yet.
RCLONE_RC_DIR="${STACK}/rclone-rc"
RCLONE_RC_ENV="${STACK}/rclone-rc.env"
ensure_rclone_rc() {
    install -d -m 0700 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "$RCLONE_RC_DIR"
    if ! grep -Eq '^RCLONE_RC_PASS=.+' "$RCLONE_RC_ENV" 2>/dev/null; then
        (umask 077; printf 'RCLONE_RC_USER=istota\nRCLONE_RC_PASS=%s\n' \
            "$(openssl rand -hex 32)" > "${RCLONE_RC_ENV}.new")
        mv -f "${RCLONE_RC_ENV}.new" "$RCLONE_RC_ENV"
        echo new
    fi
    chown "root:${ISTOTA_UID}" "$RCLONE_RC_ENV"
    chmod 0640 "$RCLONE_RC_ENV"
}

# One line per entry not yet uploaded, relative to the cache's vfsMeta.
mount_pending_uploads() {
    local name meta
    name="$(mount_cache_name)"
    meta="${RCLONE_CACHE}/vfsMeta"
    [ -n "$name" ] && [ -d "${meta}/${name}" ] || return 0
    { grep -rlE '"Dirty"[[:space:]]*:[[:space:]]*true' "${meta}/${name}" 2>/dev/null || true; } \
        | sed "s|^${meta}/||"
}

# Bounded, so a Nextcloud that stopped answering cannot hold provision: what is
# left uploads when the mount next starts, since rclone queues dirty entries then.
wait_for_mount_uploads() {
    local timeout="${ISTOTA_RCLONE_UPLOAD_TIMEOUT:-120}" waited=0 pending
    case "$timeout" in ''|*[!0-9]*) timeout=120 ;; esac
    systemctl is-active --quiet mount-nextcloud.service || return 0
    while :; do
        pending="$(mount_pending_uploads)"
        [ -z "$pending" ] && return 0
        if [ "$waited" -ge "$timeout" ]; then
            log "WARNING: $(printf '%s\n' "$pending" | wc -l | tr -d ' ') file(s) written through the Nextcloud mount not uploaded after ${timeout}s; the mount stops anyway, and they upload only if it is started again. Waiting in ${RCLONE_CACHE}/vfsMeta:"
            printf '%s\n' "$pending" | head -20 | sed 's/^/[provision]   /' || true
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
}

use_apt_mirror "$(host_env APT_MIRROR)" "${STACK}/.apt-mirror" ""
use_apt_snapshot "$(host_env APT_SNAPSHOT)" /etc/apt/apt.conf.d/50istota-snapshot
apt_install ca-certificates curl git python3 iptables nftables apparmor apparmor-utils openssl

if [ ! -f /etc/apt/sources.list.d/docker.sources ]; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
    chmod 0644 /etc/apt/keyrings/docker.asc
    cat > /etc/apt/sources.list.d/docker.sources <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: $(sed -n 's/^VERSION_CODENAME=//p' /etc/os-release)
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    # Lists read before the source existed know none of Docker's packages.
    apt_lists_fresh=""
fi
chmod 0644 /etc/apt/sources.list.d/docker.sources
apt_install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

# Lima's own rootless containerd, where this runs in a Lima VM: nothing but
# Docker Engine runs containers here.
if [ -n "${SUDO_USER:-}" ] && id "$SUDO_USER" >/dev/null 2>&1; then
    sudo -u "$SUDO_USER" XDG_RUNTIME_DIR="/run/user/$(id -u "$SUDO_USER")" \
        systemctl --user disable --now containerd.service buildkit.service >/dev/null 2>&1 || true
fi

# The userland proxy off, so nginx sees the client's real address: with it on,
# some connections arrive from the bridge gateway, and the proxied listener's
# allow list then refuses the upstream or admits everything.
daemon_json_changed="$(python3 -I - <<'PY'
import json, os
path = "/etc/docker/daemon.json"
try:
    with open(path) as f:
        conf = json.load(f)
except FileNotFoundError:
    conf = {}
want = dict(conf, **{"userland-proxy": False})
if want != conf:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(want, f, indent=2)
        f.write("\n")
    print("1")
PY
)"
chmod 0644 /etc/docker/daemon.json
systemctl enable --now docker.service >/dev/null
if [ -n "$daemon_json_changed" ]; then
    log "docker: userland-proxy off, restarting dockerd"
    systemctl restart docker.service
fi

# --- Security updates --------------------------------------------------------
# Debian's security updates and Docker's, through unattended-upgrades, on every
# machine. The choice made on the machine wins: where apt is set not to run it,
# it stays off, and a file somebody edited is never overwritten.
file_holds() {
    [ -f "$1" ] && [ "$(cat "$1")" = "$2" ]
}

apt_periodic() {
    apt-config dump --format '%v%n' "APT::Periodic::$1"
}

# What keeps apt here from running unattended-upgrades, if somebody chose that.
# An unset value is not a choice: it is what a machine without the package has.
# Neither is a timer masked until the next boot, which set-up scripts do. $1 is
# the Docker file, there only once a run had the package installed.
security_updates_refused() {
    local docker="$1" key timer state
    for key in Enable Update-Package-Lists Unattended-Upgrade; do
        if [ "$(apt_periodic "$key")" = 0 ]; then
            echo "APT::Periodic::${key} is 0"
            return 0
        fi
    done
    for timer in apt-daily.timer apt-daily-upgrade.timer; do
        state="$(systemctl is-enabled "$timer" 2>/dev/null || true)"
        case "$state" in
            disabled|masked) echo "${timer} is ${state}"; return 0 ;;
        esac
    done
    if ! package_installed unattended-upgrades && { [ -e "$docker" ] \
            || [ "$(dpkg-query -W -f='${db:Status-Status}' unattended-upgrades 2>/dev/null || true)" = config-files ]; }; then
        echo "the package unattended-upgrades was removed"
        return 0
    fi
    return 1
}

# $1 is host.env's SECURITY_UPDATES_ENABLED, $2 apt.conf.d. The switch is
# istota's own file, named to be read first so that any other file overrides it,
# and is there only where istota turned updates on: an image that ships them on
# has none, and opting out leaves those on. Installing the package writes its
# default beside the switch, so an opt-out turns that back too, with the text
# `dpkg-reconfigure unattended-upgrades` writes for no.
security_updates() {
    local wanted="$1" switch="$2/00istota-auto-upgrades" debian="$2/20auto-upgrades"
    local docker="$2/51istota-docker-upgrades" refused turn_on=""
    local note="// Written by istota's host/provision.sh, from SECURITY_UPDATES_ENABLED in
// /srv/app/istota/host.env. A later file in this directory overrides this one."
    local debian_on='APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";'
    local debian_off='APT::Periodic::Update-Package-Lists "0";
APT::Periodic::Unattended-Upgrade "0";'
    local on="${note}
${debian_on}" off="${note}
APT::Periodic::Unattended-Upgrade \"0\";"
    # Docker Engine and containerd.io (runc) too: apt_install never upgrades
    # them, and Debian's patterns name only Debian. Docker's Release file has
    # Origin, Label and Suite but no Codename, so the suite is what matches.
    # ${distro_codename} is unattended-upgrades' own variable, not the shell's.
    # shellcheck disable=SC2016
    local origins_before=$'Unattended-Upgrade::Origins-Pattern {\n        "o=Docker,l=Docker CE,a=${distro_codename},c=stable";\n};'
    local origins="${note}
${origins_before}"

    # Up to v0.58 the local VM's block wrote Debian's own file, beside a Docker
    # file with no note, so there the switch istota turned on is that one. A
    # rollback to such a release writes both over an opt-out.
    if file_holds "$docker" "$origins_before" && { [ ! -e "$switch" ] || file_holds "$switch" "$off"; }; then
        changed_file "$switch" "$on" || true
    fi

    local docker_ours=""
    if file_holds "$docker" "$origins" || file_holds "$docker" "$origins_before"; then docker_ours=1; fi

    if [ "$wanted" = 0 ]; then
        [ -z "$docker_ours" ] || rm -f "$docker"
        if file_holds "$switch" "$on"; then
            ! file_holds "$debian" "$debian_on" || changed_file "$debian" "$debian_off" || true
            changed_file "$switch" "$off" || true
            log "automatic security updates are off (SECURITY_UPDATES_ENABLED=0)"
        fi
        case "$(apt_periodic Unattended-Upgrade)" in
            ''|0) ;;
            *) log "SECURITY_UPDATES_ENABLED is 0, and automatic updates are still on by this machine's own apt configuration" ;;
        esac
        return 0
    fi

    if file_holds "$switch" "$off"; then
        ! file_holds "$debian" "$debian_off" || changed_file "$debian" "$debian_on" || true
        changed_file "$switch" "$on" || true
    fi
    if refused="$(security_updates_refused "$docker")"; then
        log "automatic security updates stay off, as set on this machine: ${refused}"
        return 0
    fi
    # Read before the install, which writes Debian's own file.
    if [ ! -e "$switch" ] && [ -z "$(apt_periodic Unattended-Upgrade)" ]; then turn_on=1; fi
    if ! apt_install unattended-upgrades; then
        log "WARNING: unattended-upgrades did not install, so nothing installs security updates here; run this again."
        return 0
    fi
    if [ -n "$turn_on" ]; then
        changed_file "$switch" "$on" || true
        log "automatic security updates are on; SECURITY_UPDATES_ENABLED=0 in ${HOST_ENV} turns them off"
    fi
    if [ ! -e "$docker" ] || [ -n "$docker_ours" ]; then
        changed_file "$docker" "$origins" || true
    fi
}
security_updates "$(host_env SECURITY_UPDATES_ENABLED)" /etc/apt/apt.conf.d

# --- Kernel settings ---------------------------------------------------------
# bubblewrap creates an unprivileged user namespace for every task. Debian 13's
# kernel allows it by default; the key is written so a host that disabled it is
# set back, and its absence on a kernel without the knob is not an error.
if changed_file /etc/sysctl.d/99-istota-sandbox.conf "kernel.unprivileged_userns_clone = 1"; then
    sysctl -q -p /etc/sysctl.d/99-istota-sandbox.conf 2>/dev/null || true
fi

# --- Swap: zram --------------------------------------------------------------
# Compressed swap in RAM, as the role installs it (robustness spec, Track A):
# with no swap, cold tmpfs and shmem pages cannot be evicted at all.
if [ "$(host_env ZRAM_ENABLED)" != "0" ]; then
    apt_install systemd-zram-generator
    changed_file /etc/systemd/zram-generator.conf "$(cat <<'EOF'
# Installed by istota's host/provision.sh. zram-size is the device's
# uncompressed capacity; at zstd's ~3:1 half of RAM costs about a sixth of it.
[zram0]
zram-size = ram / 2
compression-algorithm = zstd
fs-type = swap
swap-priority = 100
EOF
)" || true
    # The generator runs on daemon-reload; the swap unit it writes has no
    # [Install], so starting it is what activates it now and the generator what
    # brings it back at boot.
    systemctl daemon-reload
    systemctl start dev-zram0.swap || log "zram: dev-zram0.swap did not start; see journalctl -u dev-zram0.swap"
fi

# --- Logs: the journald cap and the auditd bound -----------------------------
if changed_file /etc/systemd/journald.conf.d/istota.conf "$(cat <<'EOF'
# Installed by istota's host/provision.sh. Without it SystemMaxUse defaults to
# 10% of the filesystem, which the journal reaches and then holds.
[Journal]
SystemMaxUse=500M
SystemMaxFileSize=50M
EOF
)"; then
    systemctl restart systemd-journald
fi

if [ -f /etc/audit/auditd.conf ]; then
    # Anchored, so a key is replaced rather than a second one appended: auditd
    # reads the first.
    for setting in "num_logs = 5" "max_log_file = 6" "max_log_file_action = ROTATE"; do
        key="${setting%% =*}"
        if grep -qE "^\s*${key}\s*=" /etc/audit/auditd.conf; then
            sed -i -E "s|^\s*${key}\s*=.*|${setting}|" /etc/audit/auditd.conf
        else
            echo "$setting" >> /etc/audit/auditd.conf
        fi
    done
    # ROTATE reclaims nothing above the new bound; remove what an older
    # keep_logs setting stranded there.
    for old in /var/log/audit/audit.log.*; do
        [ -e "$old" ] || continue
        n="${old##*.}"
        case "$n" in *[!0-9]*) continue ;; esac
        [ "$n" -ge 5 ] && rm -f "$old"
    done
    systemctl try-restart auditd.service 2>/dev/null || true
fi

# --- The daemon's uid on the host --------------------------------------------
# uid and gid 10001 own the secret files, the config directory and, in full
# Nextcloud integration, the rclone mount, so the containers' daemon reads and
# writes them as itself.
getent group "$ISTOTA_UID" >/dev/null || groupadd -g "$ISTOTA_UID" istota
getent passwd "$ISTOTA_UID" >/dev/null \
    || useradd -u "$ISTOTA_UID" -g "$ISTOTA_UID" -M -d "$STACK" -s /usr/sbin/nologin istota

bare_metal_mount=""
bare_metal_mount_live && bare_metal_mount=1
[ -z "$bare_metal_mount" ] \
    || log "a bare-metal install's mount-nextcloud.service is live: left alone until the export disables it, then re-run this."

# --- /srv/app/istota ---------------------------------------------------------
install -d -m 0755 "$STACK" "${STACK}/certs" "${STACK}/letsencrypt" "${STACK}/acme"
[ -n "$bare_metal_mount" ] || [ -n "$host_folder" ] || install -d -m 0755 "$MOUNT_DIR"
install -d -m 0750 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/config"
install -d -m 0700 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/secrets"
# The state, bound at /data. Empty here on a VM from before it; istota-stack's
# next `up` copies the old volume in. 0711 is istota-stack's DATA_MODE.
install -d -m 0711 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/data"
# The web config editor's trigger, bound into web at /data/requests; its
# existence is what makes istota-stack add docker-compose.config-apply.yml.
install -d -m 0700 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/requests"
# Skill plugins: wheels in src/ only root writes, since root hashes them, and the
# tree `istota-stack plugins sync` installs them into, which only its uid 10001
# one-shot writes. installed/ is what makes istota-stack add docker-compose.plugins.yml.
install -d -m 0755 -o root -g root "${STACK}/plugins" "${STACK}/plugins/src"
install -d -m 0755 -o "$ISTOTA_UID" -g "$ISTOTA_UID" "${STACK}/plugins/installed"
# Where istota-stack, as root, says the VPN is suspended. 0755: the browser reads
# it as a uid of its own. Its existence is what makes istota-stack add
# docker-compose.vpn-state.yml.
install -d -m 0755 -o root -g root "${STACK}/vpn"
[ -f "${STACK}/.env" ] || install -m 0644 /dev/null "${STACK}/.env"

# The checkout istota-stack builds from. Cloned from the checkout this script
# runs from (or ISTOTA_REPO_URL), then pointed at ISTOTA_REPO_URL when one is
# given, so `istota-stack update` fetches release tags from there.
if [ ! -d "${STACK}/src/.git" ]; then
    source_repo="${ISTOTA_REPO_URL:-$REPO}"
    log "cloning ${source_repo} into ${STACK}/src"
    git clone --quiet --no-checkout "$source_repo" "${STACK}/src"
    git -C "${STACK}/src" checkout --quiet --detach "$(git -C "${STACK}/src" rev-parse HEAD)"
fi
if [ -n "${ISTOTA_REPO_URL:-}" ]; then
    git -C "${STACK}/src" remote set-url origin "$ISTOTA_REPO_URL"
fi

# The release key. `istota-stack update` verifies every tag against this file
# and nothing else.
signing_key="$(host_env RELEASE_SIGNING_KEY)"
release_key_repaired=""
if [ -n "$signing_key" ]; then
    write_release_key "$signing_key"
    # host.env changed under this run: record what it now holds.
    [ -z "$release_key_repaired" ] || digest="$(inputs_digest)"
elif [ ! -s "${STACK}/allowed_signers" ]; then
    log "no RELEASE_SIGNING_KEY in ${HOST_ENV} yet: istota-stack update refuses every tag until there is one, except with --unsigned."
fi

# --- Commands and units ------------------------------------------------------
stack_command_changed=""
cmp -s "${HERE}/istota-stack" /usr/local/sbin/istota-stack || stack_command_changed=1
install -m 0755 "${HERE}/istota-stack" /usr/local/sbin/istota-stack
install -m 0755 "${HERE}/istota" /usr/local/bin/istota
install -m 0755 "${HERE}/istota-devbox-egress.sh" /usr/local/sbin/istota-devbox-egress
install -m 0755 "${HERE}/istota-egress-hold.sh" /usr/local/sbin/istota-egress-hold
install -m 0755 "${HERE}/istota-browser-watchdog.sh" /usr/local/sbin/istota-browser-watchdog
install -m 0755 "${HERE}/istota-certbot" /usr/local/sbin/istota-certbot
mount_unit_changed=""
for unit in istota-stack.service istota-devbox-egress.service istota-egress-hold.service \
        istota-browser-grants.service istota-browser-grants.timer \
        istota-browser-watchdog.service istota-browser-watchdog.timer \
        istota-certbot.service istota-certbot.timer mount-nextcloud.service \
        istota-config-apply.service istota-config-apply.path istota-config-apply.timer \
        istota-vpn-watch.service istota-vpn-watch.timer istota-setup.service; do
    if [ "$unit" = mount-nextcloud.service ] && [ -n "$bare_metal_mount" ]; then
        continue
    fi
    if [ "$unit" = mount-nextcloud.service ] && ! cmp -s "${HERE}/${unit}" "${UNITS}/${unit}"; then
        mount_unit_changed=1
    fi
    install -m 0644 "${HERE}/${unit}" "${UNITS}/${unit}"
done

# The AppArmor profile, loaded before the stack starts (istota-stack.service is
# ordered after apparmor.service, and `istota-stack up` reloads it from the
# deployed tag's checkout).
if [ -d /sys/kernel/security/apparmor ]; then
    profile="${STACK}/src/docker/istota/apparmor-istota"
    [ -f "$profile" ] || profile="${REPO}/docker/istota/apparmor-istota"
    install -m 0644 "$profile" /etc/apparmor.d/istota
    apparmor_parser -r /etc/apparmor.d/istota
else
    log "no AppArmor on this kernel; the stack's apparmor=istota option is ignored."
fi

# --- The local VM: a host folder as the workspace ----------------------------
# Lima mounts it before the stack can start; the stack waits for it, and the
# entrypoint refuses an empty stand-in for a folder that went away.
dropin="${UNITS}/istota-stack.service.d"
if [ "$(host_env STORAGE)" = "host-folder" ]; then
    changed_file "${dropin}/host-folder.conf" "$(cat <<EOF
[Unit]
RequiresMountsFor=${MOUNT_DIR}
EOF
)" || true
else
    rm -f "${dropin}/host-folder.conf"
fi

# --- Full Nextcloud integration: the rclone mount ----------------------------
if [ "$(host_env STORAGE)" = "nextcloud" ]; then
    [ -n "$(host_env RCLONE_REMOTE)" ] \
        || die "STORAGE=nextcloud needs RCLONE_REMOTE in ${HOST_ENV}: the remote's name in ${STACK}/rclone.conf."
    apt_install fuse3
    install_rclone
    grep -qx 'user_allow_other' /etc/fuse.conf || sed -i 's/^#\s*user_allow_other$/user_allow_other/' /etc/fuse.conf
    grep -qx 'user_allow_other' /etc/fuse.conf || echo 'user_allow_other' >> /etc/fuse.conf
    if [ -f "${STACK}/rclone.conf" ]; then
        chown "$ISTOTA_UID:$ISTOTA_UID" "${STACK}/rclone.conf"
        chmod 0600 "${STACK}/rclone.conf"
    else
        log "STORAGE=nextcloud: no ${STACK}/rclone.conf yet. \`istota-stack setup\` writes it from the Nextcloud answers (the management role writes it from istota_rclone_conf); then re-run this."
    fi
    [ -n "$bare_metal_mount" ] || [ -z "$(ensure_rclone_rc)" ] || mount_unit_changed=1
    # Never write into an unmounted path: the stack requires the mount.
    changed_file "${dropin}/mount.conf" "$(cat <<'EOF'
[Unit]
Requires=mount-nextcloud.service
After=mount-nextcloud.service
EOF
)" || true
    systemctl daemon-reload
    if [ -n "$bare_metal_mount" ]; then
        : # left alone, logged above
    elif [ -f "${STACK}/rclone.conf" ]; then
        chown "$ISTOTA_UID:$ISTOTA_UID" "$MOUNT_DIR"
        # The role left the parent 0770 to its own group; fusermount refuses a
        # mountpoint the mount's user cannot reach.
        chmod o+x "$(dirname "$MOUNT_DIR")"
        systemctl enable --now mount-nextcloud.service
        # A running mount keeps the flags and the binary it started with.
        # Restarting it restarts the stack too (Requires=), so only on a
        # changed unit or a replaced rclone.
        if [ -n "$mount_unit_changed" ] || mount_runs_stale_rclone; then
            log "mount-nextcloud.service or rclone changed; restarting the mount"
            systemctl restart mount-nextcloud.service
        fi
    fi
else
    rm -f "${dropin}/mount.conf"
    systemctl daemon-reload
    [ -n "$bare_metal_mount" ] || wait_for_mount_uploads
    [ -n "$bare_metal_mount" ] || systemctl disable --now mount-nextcloud.service >/dev/null 2>&1 || true
fi

if [ "$(host_env INGRESS)" = "proxied" ] && [ "$(host_env TLS_CERT_SOURCE)" = "self-signed" ]; then
    ensure_self_signed_cert "${STACK}/certs" "$(host_env DOMAIN)" "$(host_env LISTEN_ADDR)"
fi

# --- Firewall: the egress hold, devbox egress, the proxied listener, the host's loopback
# The hold's unit is required by docker.service, so restarting it would restart
# dockerd and the stack: it is started (a no-op once active) and the script is
# run itself, which replaces the table in one step and leaves a held stack held.
systemctl enable istota-egress-hold.service >/dev/null
systemctl start istota-egress-hold.service
/usr/local/sbin/istota-egress-hold apply
systemctl enable istota-devbox-egress.service >/dev/null
systemctl restart istota-devbox-egress.service
systemctl enable --now istota-browser-grants.timer >/dev/null

# --- The web config editor's applier -----------------------------------------
# The path unit runs istota-stack config-apply when the web writes a request;
# the timer is the backstop. Before setup, config-apply exits at once.
systemctl enable --now istota-config-apply.path istota-config-apply.timer >/dev/null

# --- The VPN's watch ---------------------------------------------------------
# Whatever [vpn] says, which can change without a provision: a check with the VPN
# off reads config.toml and ends.
systemctl enable --now istota-vpn-watch.timer >/dev/null

# --- Browser watchdog, when the browser profile is on ------------------------
if grep -Eq '^COMPOSE_PROFILES=.*\bbrowser\b' "${STACK}/.env"; then
    systemctl enable --now istota-browser-watchdog.timer >/dev/null
else
    systemctl disable --now istota-browser-watchdog.timer >/dev/null 2>&1 || true
fi

# --- Certificates: certbot on the host, for INGRESS=direct with acme ---------
if [ "$(host_env INGRESS)" = "direct" ] && [ "$(host_env TLS_CERT_SOURCE)" = "acme" ]; then
    apt_install certbot
    systemctl enable --now istota-certbot.timer >/dev/null
else
    systemctl disable --now istota-certbot.timer >/dev/null 2>&1 || true
fi
# --- apt's package cache ------------------------------------------------------
# Downloaded .debs, kept by nothing that needs them. The package lists stay, so
# the offline rule above is unaffected.
apt-get clean >/dev/null 2>&1 || log "WARNING: apt-get clean failed; its cache stays."

# --- The stack ---------------------------------------------------------------
# Enabled only once there is something to start: without a config the
# entrypoint refuses, and compose's restart policy would loop on it.
if [ -f "${STACK}/config/config.toml" ] && [ -n "$(awk -F= '$1 == "ISTOTA_TAG" { print $2 }' "${STACK}/.env")" ]; then
    systemctl enable istota-stack.service >/dev/null
    log "provisioned. The stack starts with istota-stack.service."
else
    log "provisioned. Next: istota-stack update <tag>, then istota-stack setup --web, which"
    log "sets istota up in a browser and starts it. (In the terminal instead: istota-stack setup,"
    log "re-run this script, then systemctl start istota-stack.)"
fi
# An update runs the previous release's istota-stack and execs this last, so
# what the new one's compose() passes reaches a running stack only here. Only
# then: a play provisions before its apply, and an `up` there would start the
# stack on a host.env its config does not match yet.
if [ -n "$stack_command_changed" ] && systemctl is-active --quiet istota-stack.service; then
    /usr/local/sbin/istota-stack up \
        || log "WARNING: istota-stack up failed; the stack runs what the previous istota-stack started."
fi

# Last, so a run that failed anywhere above leaves no record and the next
# update, rollback or play provisions again.
printf '%s\n' "$digest" > "${STACK}/.provisioned.tmp"
mv "${STACK}/.provisioned.tmp" "${STACK}/.provisioned"
