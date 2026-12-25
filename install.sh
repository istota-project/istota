#!/bin/bash
# Istota installer. The usage is show_help's heredoc, not a comment: through
# `curl | bash -s --`, $0 is the shell, so a comment cannot be read back.

show_help() {
    cat <<'EOF'
Istota installer

  Server      One istota install on a Debian 13 machine of its own (a VM, a
              VPS or a bare-metal box): the Docker stack, with per-user
              bubblewrap isolation, set up by host/provision.sh and run by
              istota-stack. Needs root.

  Local       Istota in a Lima VM on your Apple silicon Mac: the same stack as a
              server, with a folder in your home (~/Istota) as its workspace.
              Installs the Mac's istota-stack and istota into ~/.local/bin and
              runs `istota-stack create`. Needs Lima (brew install lima); no root.

  The standalone install (--standalone) was removed. An existing one moves
  into the local VM with `istota-stack import-standalone`.

Server (as root, on the machine that will run it):
  curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh | sudo bash -s -- --server

Local (WITHOUT sudo, on the Mac):
  curl -fsSL https://raw.githubusercontent.com/istota-project/istota/main/install.sh | bash -s -- --local

Both install the newest signed release (the highest vX.Y.Z tag), verified
against the project's release key (host/release-signing-key.pub). --tag and
--signing-key override them, for a specific release or a fork's releases.

Usage:
  install.sh [--server | --local] [other flags...]
    --server             Server install (needs root, Debian 13)
      --tag TAG          the signed release tag to install (or ISTOTA_RELEASE_TAG);
                         default: the newest release
      --signing-key KEY  the release signing key, one line of an SSH public key
                         (or RELEASE_SIGNING_KEY); default: the one host.env
                         records, else the project's
      --terminal-setup   set up in the terminal (`istota-stack setup`) rather
                         than in a browser
    --local              Local VM install on an Apple silicon Mac (no root); takes
                         --tag and --signing-key too, with the same defaults, and
                         forwards every other flag to `istota-stack create`
                         (--workspace, --port, --cpus, ...); sets up in a
                         browser, or with --terminal-setup in the terminal
      --scripts-only     install the Mac's istota-stack and istota and stop: no
                         VM is made or changed; --tag TAG takes them from that
                         release rather than from main
    --help               Show this help
  With no mode flag on a terminal you are asked to choose; with no mode flag
  and no terminal, --server is used.

The server path does what host/cloud-init.yaml does: clones the repository
into /srv/app/istota/src, picks the newest release tag unless --tag names one,
verifies its signature against the key before running anything from it,
runs host/provision.sh, then `istota-stack update <tag>` (builds the
images), and starts the setup in a browser (`systemctl start
istota-setup`). It prints the address to open, the one-use setup code and
the certificate fingerprint, and `istota-stack setup-code` prints them
again. The setup installs the config, builds what it needs, provisions again
and starts the stack.

With --terminal-setup it runs `istota-stack setup` (the wizard) instead, then
rebuilds if the config needs it, runs provision.sh again for host.env, and
`systemctl enable --now istota-stack`. Without a terminal that path stops
after the build and prints the rest.

Environment overrides:
  ISTOTA_REPO_URL     Repo to clone (default: https://github.com/istota-project/istota.git)
  ISTOTA_REPO_BRANCH  Branch --local fetches the Mac scripts from when not run
                      from a checkout (default: main)
  ISTOTA_RAW_URL      Where --local fetches the Mac scripts when not run from a
                      checkout (default: raw.githubusercontent.com, this branch)
EOF
}

set -euo pipefail

REPO_URL="${ISTOTA_REPO_URL:-https://github.com/istota-project/istota.git}"
REPO_BRANCH="${ISTOTA_REPO_BRANCH:-main}"
RELEASE_TAG="${ISTOTA_RELEASE_TAG:-}"
SIGNING_KEY="${RELEASE_SIGNING_KEY:-}"
# host/release-signing-key.pub, which is authoritative; tests/test_host_units.py
# holds this copy equal to it.
DEFAULT_SIGNING_KEY='ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAACAQCgNzGBKCwSlLWoIOzcbt9Dt3gg4O2Gz1YJVfSgMBsCzDY/jNqgo96qDoucG1wDLBscCFtrARcUijCHFVfuemQHBylQqcrQBrp8vm5mqVsjAMMzx8iw5W00pQgE/9+AfSyw9xmo6pud5AAGAIBSf6yukc4I8TQk97OezAf4OD+//dOa3U5b0J2NpGz1ouQmYm4rEV9onT3hswiS46H66OyJ45EXtQv8DjTE1uFWq1PDHVxQvea+teauQoEaeSZJTQIk2XRbvpkLYQo/R+TDZAUzj7zMsJKpV+4QIV7MtoyahBqC9hUSsxyyEgMB9jeXy8bjE2AyBK9BhZhTklmBaXtWA9PH7HWCLu4SAw11kGT/xTyDaXz9R/IOrFokSz3W7qb8C7TT7fl9pZDSPtf89hOxayNWDffrYWnfbHTcpjZs3YOvAoujciYaMjeVgP+91AlvKVduXGqeIY2UofwPUQoRoyaPF1xmVAwM642lt4oGsEEecz+Jc0RSTPsFTazkTlYpY5eapCsH3POAXeEj3ia+/lrWsM23KHhFR2IjL5YlZrnqJxBJRWgbCHtJYkLgtYF4lH0E+x8/grFJanky8mhPqFP0wkG9CVrGNh4ZaYqi2owafyqpll3R8l5PH6khPOw1Md4TvpePsCsCcOWujfXuG39Oza0Tkxld9fTbmp1q3w== istota-releases'
# The fingerprints of the keys host/release-keys/ rotated away from, in
# sequence order, space-separated: a host recording one of them reaches
# DEFAULT_SIGNING_KEY by following the records.
SUPERSEDED_SIGNING_KEYS='SHA256:msQ02X7UFfotEHfGWtElonM/WEQxCXCMBdLhBAjsX88'

STACK=/srv/app/istota
SRC="${STACK}/src"
ALLOWED_SIGNERS="${STACK}/allowed_signers"
RELEASE_KEY_HISTORY="${STACK}/release-key-history"
HOST_ENV="${STACK}/host.env"

_BOLD="\033[1m"; _BLUE="\033[1;34m"; _GREEN="\033[1;32m"
_YELLOW="\033[1;33m"; _RED="\033[1;31m"; _DIM="\033[2m"; _RESET="\033[0m"
info()    { echo -e "${_BLUE}==>${_RESET} $*"; }
ok()      { echo -e "${_GREEN}  ✓${_RESET} $*"; }
warn()    { echo -e "${_YELLOW}  !${_RESET} $*"; }
error()   { echo -e "${_RED}ERROR:${_RESET} $*" >&2; }
die()     { error "$@"; exit 1; }
refuse_tag() { error "REFUSE: $*"; exit 65; }
section() { echo; echo -e "${_BOLD}━━━ $* ━━━${_RESET}"; echo; }

# Parse only the flags this script cares about; everything else forwards to
# `istota-stack create` on the local path.
MODE="server"
MODE_EXPLICIT=false
SETUP_IN_TERMINAL=false
SCRIPTS_ONLY=false
FORWARD_ARGS=()
while [ $# -gt 0 ]; do
    case "$1" in
        --server)     MODE="server";     MODE_EXPLICIT=true; shift ;;
        --standalone)
            die "--standalone is gone: the standalone install was removed.
  On an Apple silicon Mac, install the local VM: --local --tag <release> --signing-key '<key>'.
  An existing standalone install moves into it with \`istota-stack import-standalone\`
  (docs/how-to/install/move-from-the-standalone-install.md)." ;;
        --local)      MODE="local";      MODE_EXPLICIT=true; shift ;;
        --tag)
            [ $# -ge 2 ] || die "--tag needs a value"
            RELEASE_TAG="$2"; shift 2 ;;
        --signing-key)
            [ $# -ge 2 ] || die "--signing-key needs a value"
            SIGNING_KEY="$2"; shift 2 ;;
        --terminal-setup) SETUP_IN_TERMINAL=true; shift ;;
        --scripts-only) SCRIPTS_ONLY=true; shift ;;
        --bare|--docker)
            die "$1 is gone: a server is one Debian 13 machine running the stack.
  Use --server (see --help)." ;;
        --help|-h) show_help; exit 0 ;;
        *) FORWARD_ARGS+=("$1"); shift ;;
    esac
done

# --local run from a checkout installs that checkout's Mac scripts.
script_path="${BASH_SOURCE[0]:-}"
if [ -n "$script_path" ] && [ -f "$script_path" ]; then
    SCRIPT_DIR="$(cd "$(dirname "$script_path")" && pwd)"
else
    SCRIPT_DIR=""
fi

repo_root_or_empty() {
    local d="$1"
    if [ -n "$d" ] && [ -f "$d/pyproject.toml" ] && [ -d "$d/src/istota" ]; then
        echo "$d"
    fi
}

REPO_ROOT="$(repo_root_or_empty "$SCRIPT_DIR")"

reattach_tty_if_needed() {
    # Already interactive — nothing to do.
    [ -t 0 ] && return 0
    # /dev/tty can exist as a device node yet be unopenable when there's no
    # controlling terminal (cron, CI, a detached pipe). Probe in a subshell so a
    # failed open doesn't abort the script under `set -e`; only reattach for real
    # once we know it opens.
    if [ -e /dev/tty ] && (exec < /dev/tty) 2>/dev/null; then
        exec < /dev/tty
    fi
}

# --- Server ------------------------------------------------------------------

# Copied from host/istota-stack, which is authoritative: nothing from the
# checkout may run before its tag is verified, so this cannot source it.
# tests/test_host_units.py holds the copy byte for byte equal to the original.
# --- release tags ------------------------------------------------------------

# Set only by the walk, per call; a value from the caller's environment
# would choose the signers file a tag is verified against.
unset RELEASE_TAG_SIGNERS

# git against the checkout, reading no configuration but this. The tags are
# verified against RELEASE_TAG_SIGNERS when the rotation walk sets it.
verified_git() {
    GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git -C "$SRC" \
        -c gpg.format=ssh \
        -c "gpg.ssh.allowedSignersFile=${RELEASE_TAG_SIGNERS:-$ALLOWED_SIGNERS}" \
        -c gpg.openpgp.program=false \
        -c gpg.x509.program=false \
        "$@"
}

check_tag_name() {
    case "$1" in
        ""|-*|*[!A-Za-z0-9._-]*|*..*) refuse_tag "'$1' is not a release tag name." ;;
    esac
}

# Refuse because of a key retired on this machine. The word on stdout, where a
# good tag's object goes, tells the caller not to suggest --unsigned.
refuse_retired_key() {
    echo retired-key
    refuse_tag "$1 Give the machine the current release key with \`istota-stack trust-signer KEY\`."
}

# The fingerprint of the key a good SSH signature in namespace $1 was made by,
# from the line ssh-keygen prints for it ($2).
signature_fingerprint() {
    awk -v start="Good \"$1\" signature " 'index($0, start) == 1 && $NF ~ /^SHA256:/ { fp = $NF } END { print fp }' <<<"$2"
}

# Print the object id of a release tag that passes every check, or refuse.
verify_release_tag() {
    local tag="$1" object kind named body checked signer key
    check_tag_name "$tag"
    if ! object="$(verified_git rev-parse -q --verify "refs/tags/${tag}" 2>/dev/null)"; then
        refuse_tag "${tag} is not a tag in the checkout. Only a signed release tag is deployed, never a branch or a commit."
    fi
    kind="$(verified_git cat-file -t "$object")"
    if [ "$kind" != "tag" ]; then
        refuse_tag "${tag} is a lightweight tag; a release tag is annotated and signed."
    fi
    # Read once and tested as text: a `cat-file | grep -q` under pipefail
    # reads a match as a failure when grep closes the pipe early.
    body="$(verified_git cat-file tag "$object")"
    named="$(awk '/^tag / { print $2; exit } /^$/ { exit }' <<<"$body")"
    if [ "$named" != "$tag" ]; then
        refuse_tag "the ref ${tag} points at a tag object named '${named}'."
    fi
    if ! grep -qx -- '-----BEGIN SSH SIGNATURE-----' <<<"$body"; then
        refuse_tag "${tag} carries no SSH signature."
    fi
    if [ ! -s "${RELEASE_TAG_SIGNERS:-$ALLOWED_SIGNERS}" ]; then
        refuse_tag "${ALLOWED_SIGNERS} is missing or empty; provision.sh writes it from RELEASE_SIGNING_KEY."
    fi
    if ! checked="$(verified_git verify-tag "$object" 2>&1)"; then
        key="$(allowed_signers_key)"
        if [ -n "$key" ] && fingerprint_retired "$(key_fingerprint "$key")"; then
            refuse_retired_key "${tag} is not signed by the key in ${ALLOWED_SIGNERS}, and that key is retired on this machine."
        fi
        refuse_tag "${tag} is not signed by the key in ${ALLOWED_SIGNERS}."
    fi
    signer="$(signature_fingerprint git "$checked")"
    [ -n "$signer" ] || refuse_tag "could not read which key signed ${tag}."
    if fingerprint_retired "$signer"; then
        refuse_retired_key "${tag} is signed by ${signer}, a key retired on this machine."
    fi
    echo "$object"
}

# A release key rotation is host/release-keys/NNNN.rotation in a release's
# tree: four lines naming the outgoing key's fingerprint and the incoming key,
# signed by both in the istota-key-rotation namespace (NNNN.rotation.from.sig,
# NNNN.rotation.to.sig). The walk follows the records signed by the key this
# install holds; the tag is then verified against the key it reached, and only
# a tag that verifies moves the install. The caller sets HOST_ENV,
# ALLOWED_SIGNERS and RELEASE_KEY_HISTORY; messages go to stderr, since
# verify_and_rotate_release_tag's stdout is the tag object.
ROTATION_NAMESPACE=istota-key-rotation
ROTATION_MAX_RECORDS=100
ROTATION_MAX_BYTES=16384

rotation_log() { echo "[release-key] $*" >&2; }

# Whether $1 is one bare line of an SSH public key that ssh-keygen reads:
# 1 when its shape is wrong, 2 when ssh-keygen cannot read it. A leading
# option (cert-authority, namespaces=...) would widen what a signers file
# trusts. bash's =~ has no REG_NEWLINE, so a line break is refused before the
# match, and the comment takes no control character or backslash.
check_bare_key() {
    local key="$1"
    local bare_key='^(ssh-[a-z0-9-]+|ecdsa-sha2-[a-z0-9-]+|sk-[a-z0-9@.-]+) [A-Za-z0-9+/]+=*( [^"\\[:cntrl:]]*)?$'
    case "$key" in
        *$'\n'*|*$'\r'*) return 1 ;;
    esac
    [[ "$key" =~ $bare_key ]] || return 1
    printf '%s\n' "$key" | ssh-keygen -l -f - >/dev/null 2>&1 || return 2
}

# The SHA-256 fingerprint of a key line, as `ssh-keygen -l -E sha256` prints it.
key_fingerprint() {
    local line
    line="$(printf '%s\n' "$1" | ssh-keygen -l -E sha256 -f - 2>/dev/null)" || return 1
    line="${line#* }"
    printf '%s\n' "${line%% *}"
}

# The key on allowed_signers' one line, without its principal and options;
# nothing when the file is missing, holds another line, or the key is not bare.
allowed_signers_key() {
    local line key
    [ -s "$ALLOWED_SIGNERS" ] || return 0
    [ "$(grep -c . "$ALLOWED_SIGNERS")" = 1 ] || return 0
    line="$(grep . "$ALLOWED_SIGNERS")"
    key="${line#* }"
    case "$key" in
        namespaces=\"*\"\ *) key="${key#namespaces=\"*\" }" ;;
    esac
    check_bare_key "$key" || return 0
    printf '%s\n' "$key"
}

# host.env's RELEASE_SIGNING_KEY, when it is a bare key.
host_env_release_key() {
    local key
    [ -f "$HOST_ENV" ] || return 0
    key="$(sed -n 's/^RELEASE_SIGNING_KEY=//p' "$HOST_ENV" | tail -n 1)"
    [ -n "$key" ] && check_bare_key "$key" || return 0
    printf '%s\n' "$key"
}

# The history's lines that parse: "<sequence or -> <from fp> <to fp> <UTC
# time> <rotation|trust-signer|provision>". Any other line is skipped with a
# warning and does not count.
release_key_history_lines() {
    [ -f "$RELEASE_KEY_HISTORY" ] || return 0
    awk -v file="$RELEASE_KEY_HISTORY" '
        /^$/ { next }
        NF == 5 && ($1 == "-" || $1 ~ /^[1-9][0-9]*$/) \
            && $2 ~ /^SHA256:[A-Za-z0-9+\/]+$/ && $3 ~ /^SHA256:[A-Za-z0-9+\/]+$/ \
            && $4 ~ /^[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z$/ \
            && ($5 == "rotation" || $5 == "trust-signer" || $5 == "provision") { print; next }
        { print "[release-key] WARNING: " file " line " NR " does not parse; it is ignored." > "/dev/stderr" }
    ' "$RELEASE_KEY_HISTORY"
}

# The highest sequence the history records as adopted, 0 for none.
last_rotation_sequence() {
    release_key_history_lines | awk '$1 != "-" && $1 + 0 > max { max = $1 + 0 } END { print max + 0 }'
}

# The `from` fingerprint of every rotation record in the deployed checkout's
# tree, read by the walk's own rules with no key to follow. Before the clone
# there is no checkout, and so no record.
recorded_from_fingerprints() {
    walk_release_key HEAD "" 0 2>/dev/null | awk '$1 == "record" { print $3 }'
}

# Fingerprints that some history line moved away from and no later line moved
# back to, in history order, one per line.
history_retired_fingerprints() {
    release_key_history_lines | awk '
        { from[NR] = $2; to[NR] = $3; n = NR }
        END {
            for (i = 1; i <= n; i++) {
                if (from[i] in done) continue
                back = 0
                for (j = i + 1; j <= n; j++) if (to[j] == from[i]) back = 1
                last = 1
                for (j = i + 1; j <= n; j++) if (from[j] == from[i]) last = 0
                if (!back && last) { print from[i]; done[from[i]] = 1 }
            }
        }'
}

# The history's retired fingerprints, then the `from` of each record in the
# deployed checkout, one per line. A record never retires the current key:
# allowed_signers', or the fingerprint $1 when given. The records' signatures
# go unchecked, since marking a key retired can only take trust away.
# shellcheck disable=SC2120 # the Lima template passes host.env's key's
retired_fingerprints() {
    local current_fp="${1-}" key
    if [ "$#" -eq 0 ]; then
        key="$(allowed_signers_key)"
        if [ -n "$key" ]; then
            current_fp="$(key_fingerprint "$key")" || current_fp=""
        fi
    fi
    {
        history_retired_fingerprints
        recorded_from_fingerprints | awk -v current="$current_fp" '$0 != current'
    } | awk '!seen[$0]++'
}

# Whether fingerprint $1 is retired on this machine. A clone with nothing
# checked out yet, as on a first boot, has no deployed release: its HEAD is the
# branch's tip, whose records retire nothing here. The history's warnings are
# the caller's to print.
fingerprint_retired() {
    local retired
    [ -n "$1" ] || return 1
    if [ -e "${SRC}/.git/index" ]; then
        retired="$(retired_fingerprints 2>/dev/null)"
    else
        retired="$(history_retired_fingerprints 2>/dev/null)"
    fi
    grep -qxF -- "$1" <<<"$retired"
}

# The fingerprint a retired fingerprint was replaced by, on the last line that
# moved away from it.
successor_fingerprint() {
    release_key_history_lines | awk -v fp="$1" '$2 == fp { next_fp = $3 } END { if (next_fp != "") print next_fp }'
}

# The fingerprint the history ends on, followed from the last line that moved
# away from fingerprint $1.
latest_successor_fingerprint() {
    release_key_history_lines | awk -v fp="$1" '
        $2 == fp || (at != "" && $2 == at) { at = $3 }
        END { if (at != "") print at }'
}

# walk_release_key OBJECT KEY LAST_SEQ: follow the rotation records in
# OBJECT's tree from KEY, skipping sequences up to LAST_SEQ. Prints "record
# <seq> <from fp>" for each record that parses, one "followed <seq> <from fp>
# <to fp>" line per record followed, "stopped <reason>" when a record stopped
# the walk, and last "head <key>". An empty KEY follows nothing. A subshell,
# so its scratch directory goes with it.
walk_release_key() (
    local object="$1" current="$2" last_seq="$3"
    local scratch listing names name num expected=1 count=0 reason="" record
    local first version seq from to current_fp
    scratch="$(mktemp -d)" || { echo "stopped no scratch directory for the walk"; echo "head ${current}"; exit 0; }
    trap 'rm -rf "$scratch"' EXIT
    rotation_blob() {
        local entry mode type id size
        entry="$(awk -F '\t' -v n="$1" '$2 == n { print $1; exit }' <<<"$listing")"
        if [ -z "$entry" ]; then reason="host/release-keys/$1 is missing"; return 1; fi
        read -r mode type id <<<"$entry"
        if [ "$type" != blob ] || { [ "$mode" != 100644 ] && [ "$mode" != 100755 ]; }; then
            reason="host/release-keys/$1 is not a regular file"; return 1
        fi
        if [ "$(verified_git cat-file -t "$id" 2>/dev/null)" != blob ]; then
            reason="host/release-keys/$1 is not a blob"; return 1
        fi
        size="$(verified_git cat-file -s "$id" 2>/dev/null)" || size=""
        if [ -z "$size" ] || [ "$size" -gt "$ROTATION_MAX_BYTES" ]; then
            reason="host/release-keys/$1 is larger than ${ROTATION_MAX_BYTES} bytes"; return 1
        fi
        if ! verified_git cat-file blob "$id" > "${scratch}/$1"; then
            reason="host/release-keys/$1 could not be read"; return 1
        fi
    }
    rotation_signed() {
        local principal="$1" key="$2" sig="$3"
        printf '%s namespaces="%s" %s\n' "$principal" "$ROTATION_NAMESPACE" "$key" > "${scratch}/signers"
        ssh-keygen -Y verify -f "${scratch}/signers" -I "$principal" -n "$ROTATION_NAMESPACE" \
            -s "$sig" < "$record" >/dev/null 2>&1
    }
    if listing="$(verified_git ls-tree "${object}:host/release-keys" 2>/dev/null)"; then
        names="$(awk -F '\t' '{ print $2 }' <<<"$listing" | grep -E '^[0-9]{4}\.rotation$' || true)"
    else
        names=""
    fi
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        count=$((count + 1))
        if [ "$count" -gt "$ROTATION_MAX_RECORDS" ]; then
            reason="more than ${ROTATION_MAX_RECORDS} rotation records"; break
        fi
        num=$((10#${name%%.*}))
        if [ "$num" -ne "$expected" ]; then
            reason="host/release-keys/${name} follows a gap: record ${expected} is missing"; break
        fi
        expected=$((expected + 1))
        rotation_blob "$name" && rotation_blob "${name}.from.sig" && rotation_blob "${name}.to.sig" || break
        [ "$num" -gt "$last_seq" ] || continue
        record="${scratch}/${name}"
        first="$(head -n 1 "$record")"
        if [[ "$first" =~ ^istota-release-key-rotation\ ([0-9]+)$ ]]; then
            version="${BASH_REMATCH[1]}"
        else
            version=""
        fi
        if [ "$version" != 1 ]; then
            reason="host/release-keys/${name} is not a version 1 record: this release's key rotation needs a newer istota-stack"
            break
        fi
        seq="$(sed -n '2s/^sequence //p' "$record")"
        from="$(sed -n '3s/^from //p' "$record")"
        to="$(sed -n '4s/^to //p' "$record")"
        # Byte for byte the record these fields make: four lines, each
        # LF-terminated, no blank line, no trailing space, no other byte.
        printf 'istota-release-key-rotation 1\nsequence %s\nfrom %s\nto %s\n' "$seq" "$from" "$to" > "${scratch}/expected"
        if ! [[ "$seq" =~ ^[1-9][0-9]*$ ]] || [ "$seq" != "$num" ] \
                || ! [[ "$from" =~ ^SHA256:[A-Za-z0-9+/]+$ ]] \
                || [[ "$to" == *[[:space:]] ]] \
                || ! cmp -s "$record" "${scratch}/expected"; then
            reason="host/release-keys/${name} does not parse: this release's key rotation needs a newer istota-stack"
            break
        fi
        echo "record ${num} ${from}"
        [ -n "$current" ] || continue
        current_fp="$(key_fingerprint "$current")" || { reason="the current key has no fingerprint"; break; }
        # Another key's rotation: an install already past it, or on a fork's key.
        [ "$from" = "$current_fp" ] || continue
        if ! check_bare_key "$to"; then
            reason="host/release-keys/${name} names a key that is not one bare public key line"; break
        fi
        if ! rotation_signed rotation-from "$current" "${scratch}/${name}.from.sig"; then
            reason="host/release-keys/${name}.from.sig is not a good signature by ${current_fp}"; break
        fi
        if ! rotation_signed rotation-to "$to" "${scratch}/${name}.to.sig"; then
            reason="host/release-keys/${name}.to.sig is not a good signature by the key it names"; break
        fi
        echo "followed ${num} ${current_fp} $(key_fingerprint "$to")"
        current="$to"
    done <<<"$names"
    [ -z "$reason" ] || echo "stopped ${reason}"
    echo "head ${current}"
)

# host.env's RELEASE_SIGNING_KEY set to $1, every other line kept, through a
# rename. file_set is istota-stack's general host.env writer; this one exists
# because this section also runs in the first-boot copies, which have none.
set_release_key_in_host_env() {
    local key="$1" tmp
    case "$key" in *$'\n'*|*$'\r'*) return 1 ;; esac
    if [ -L "$HOST_ENV" ] || { [ -e "$HOST_ENV" ] && [ ! -f "$HOST_ENV" ]; }; then
        return 1
    fi
    tmp="$(mktemp "${HOST_ENV}.XXXXXX")" || return 1
    if ! { [ ! -f "$HOST_ENV" ] || cat "$HOST_ENV"; } | RELEASE_KEY_VALUE="$key" awk -F= '
            BEGIN { v = ENVIRON["RELEASE_KEY_VALUE"] }
            $1 == "RELEASE_SIGNING_KEY" { if (!done) { print "RELEASE_SIGNING_KEY=" v; done = 1 }; next }
            { print }
            END { if (!done) print "RELEASE_SIGNING_KEY=" v }' > "$tmp"; then
        rm -f "$tmp"; return 1
    fi
    chmod 0644 "$tmp" && mv "$tmp" "$HOST_ENV" || { rm -f "$tmp"; return 1; }
}

# adopt_release_key HEAD_KEY FOLLOWED_LINES: host.env first, since provision.sh
# rewrites allowed_signers from it; the history second, so whatever key
# allowed_signers holds, the history already says how it got there;
# allowed_signers last. A stop between two writes is completed by the next
# update's walk.
adopt_release_key() {
    local head="$1" followed="$2" lines="" now seq from to tmp
    set_release_key_in_host_env "$head" \
        || { rotation_log "could not write RELEASE_SIGNING_KEY into ${HOST_ENV}; nothing else was changed."; exit 1; }
    now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    while read -r _ seq from to; do
        [ -n "$seq" ] || continue
        lines+="${seq} ${from} ${to} ${now} rotation"$'\n'
    done <<<"$followed"
    if [ -n "$lines" ]; then
        if ! printf '%s' "$lines" >> "$RELEASE_KEY_HISTORY" || ! chmod 0644 "$RELEASE_KEY_HISTORY"; then
            rotation_log "could not append to ${RELEASE_KEY_HISTORY}; ${HOST_ENV} names the new key, and the next update finishes the rotation."
            exit 1
        fi
    fi
    tmp="$(mktemp "${ALLOWED_SIGNERS}.XXXXXX")" \
        || { rotation_log "could not write ${ALLOWED_SIGNERS}; the next update finishes the rotation."; exit 1; }
    if ! printf 'releases namespaces="git,istota-images" %s\n' "$head" > "$tmp" \
            || ! chmod 0644 "$tmp" || ! mv "$tmp" "$ALLOWED_SIGNERS"; then
        rm -f "$tmp"
        rotation_log "could not write ${ALLOWED_SIGNERS}; the next update finishes the rotation."
        exit 1
    fi
    while read -r _ seq from to; do
        [ -n "$seq" ] || continue
        rotation_log "release key rotated: ${from} -> ${to} (record ${seq})"
    done <<<"$followed"
}

# verify_release_tag after following the rotation records the tag carries:
# prints the tag object, or refuses with nothing written. The walk starts from
# allowed_signers' key, or from host.env's when allowed_signers holds a key the
# history retired in favour of it (a stop after the history lines). A record
# signed by a key the history retired is followed only to the key the history
# replaced it by: the holder of a compromised key can sign any other. A
# subshell, so a refusal or a failed write ends only this call.
verify_and_rotate_release_tag() (
    local tag="$1" object start allowed host_key allowed_fp walk head followed stopped scratch rc=0
    local retired from to
    check_tag_name "$tag"
    allowed="$(allowed_signers_key)"
    object="$(verified_git rev-parse -q --verify "refs/tags/${tag}" 2>/dev/null)" || object=""
    if [ -z "$allowed" ] || [ -z "$object" ]; then
        verify_release_tag "$tag"
        exit $?
    fi
    start="$allowed"
    allowed_fp="$(key_fingerprint "$allowed")" || allowed_fp=""
    host_key="$(host_env_release_key)"
    if [ -n "$allowed_fp" ] && [ -n "$host_key" ] && [ "$host_key" != "$allowed" ] \
            && grep -qxF -- "$allowed_fp" <<<"$(retired_fingerprints)" \
            && [ "$(latest_successor_fingerprint "$allowed_fp")" = "$(key_fingerprint "$host_key")" ]; then
        start="$host_key"
    fi
    walk="$(walk_release_key "$object" "$start" "$(last_rotation_sequence)")"
    head="$(sed -n 's/^head //p' <<<"$walk")"
    followed="$(grep '^followed ' <<<"$walk" || true)"
    stopped="$(sed -n 's/^stopped //p' <<<"$walk")"
    [ -n "$head" ] || head="$start"
    [ -z "$stopped" ] || rotation_log "the key rotation walk stopped: ${stopped}"
    if [ "$head" = "$allowed" ] && [ -z "$followed" ]; then
        verify_release_tag "$tag"
        exit $?
    fi
    retired="$(history_retired_fingerprints 2>/dev/null)"
    while read -r _ _ from to; do
        if [ -n "$from" ] && grep -qxF -- "$from" <<<"$retired" && [ "$(successor_fingerprint "$from" 2>/dev/null)" != "$to" ]; then
            refuse_retired_key "${tag} reaches its key through a rotation signed by ${from}, a key retired on this machine."
        fi
    done <<<"$followed"
    scratch="$(mktemp -d)" || { rotation_log "no scratch directory to verify ${tag}"; exit 1; }
    trap 'rm -rf "$scratch"' EXIT
    printf 'releases namespaces="git,istota-images" %s\n' "$head" > "${scratch}/allowed_signers"
    object="$(RELEASE_TAG_SIGNERS="${scratch}/allowed_signers" verify_release_tag "$tag")" || rc=$?
    if [ "$rc" -ne 0 ]; then
        [ -z "$stopped" ] || rotation_log "the release key did not move: ${stopped}"
        [ -z "$object" ] || echo "$object"
        exit "$rc"
    fi
    adopt_release_key "$head" "$followed"
    echo "$object"
)

# --- newest release ---
# The newest release among the tag names on stdin, one bare name per line: the
# highest vX.Y.Z by number (v0.10.0 is newer than v0.9.9). Prints nothing and
# fails when no name is one. It only picks: the caller verifies the tag. Not
# `sort -V`, which macOS's sort lacks.
newest_release_tag() {
    local newest
    newest="$(grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sed 's/^v//' \
        | sort -t. -k1,1n -k2,2n -k3,3n | tail -n 1)" || true
    [ -n "$newest" ] || return 1
    echo "v${newest}"
}
# --- end newest release ---

# --- server setup ---
# The first run after the build: in a browser by default, as cloud-init does,
# or the wizard in the terminal with --terminal-setup.

server_setup() {
    if [ "$SETUP_IN_TERMINAL" = true ]; then
        server_setup_in_terminal
    else
        server_setup_in_browser
    fi
}

# What host/cloud-init.yaml's bootstrap does after its build. The unit runs
# `istota-stack setup --web`, which installs the config, builds what it needs,
# provisions again and starts the stack once the page finishes.
server_setup_in_browser() {
    # The unit is skipped once a config exists, so a re-run only updates.
    if [ -e "${STACK}/config/config.toml" ]; then
        section "Done"
        ok "istota is already set up; ${RELEASE_TAG} is installed"
        echo
        exit 0
    fi
    section "Setup"
    systemctl start istota-setup.service
    # The unit mints the code and the certificate first; print its
    # instructions once they exist.
    local _
    for _ in $(seq 1 60); do
        if istota-stack setup-code 2>/dev/null; then
            echo
            echo -e "  ${_DIM}\`istota-stack setup-code\` prints this again; \`journalctl -u istota-setup\` follows the setup.${_RESET}"
            echo
            exit 0
        fi
        # A setup that refused or failed has exited and will never print one.
        systemctl is-active --quiet istota-setup.service || break
        sleep 5
    done
    die "the setup page is not running. \`systemctl status istota-setup\` and \`journalctl -u istota-setup\` say why."
}

server_setup_in_terminal() {
    reattach_tty_if_needed
    if [ ! -t 0 ]; then
        cat <<EOF

No terminal for the setup wizard. On the machine, as root:

  istota-stack setup
  istota-stack check-image || istota-stack update ${RELEASE_TAG}
  ${SRC}/host/provision.sh
  systemctl enable --now istota-stack

EOF
        exit 0
    fi

    section "Setup"
    istota-stack setup
    # The build ran before config.toml existed, so it left Claude Code out.
    local image_rc=0
    istota-stack check-image || image_rc=$?
    if [ "$image_rc" -eq 2 ]; then
        section "Rebuilding ${RELEASE_TAG} for the new config"
        istota-stack update "$RELEASE_TAG"
    elif [ "$image_rc" -ne 0 ]; then
        die "istota-stack check-image failed (exit ${image_rc})."
    fi
    "${SRC}/host/provision.sh"
    systemctl enable --now istota-stack

    section "Done"
    ok "istota ${RELEASE_TAG} is running"
    echo
    echo -e "  ${_BOLD}Check it:${_RESET}  istota doctor"
    echo -e "  ${_BOLD}Update:${_RESET}    istota-stack update"
    echo
    # stdin may now be the terminal; exit rather than read on from it.
    exit 0
}
# --- end server setup ---

host_env_key() {
    [ -f "$HOST_ENV" ] || return 0
    sed -n 's/^RELEASE_SIGNING_KEY=//p' "$HOST_ENV" | tail -n 1
}

# Whether key $1 is one a release rotated away from.
superseded_signing_key() {
    local fp
    fp="$(key_fingerprint "$1")" || return 1
    [ -n "$fp" ] || return 1
    case " ${SUPERSEDED_SIGNING_KEYS} " in
        *" ${fp} "*) return 0 ;;
    esac
    return 1
}

# Whether key $1 is one this host's release-key-history retired, by the
# release tags section's rule.
retired_on_this_host() {
    local retired fp
    retired="$(retired_fingerprints)"
    [ -n "$retired" ] || return 1
    fp="$(key_fingerprint "$1")" || return 1
    [ -n "$fp" ] && grep -qxF -- "$fp" <<<"$retired"
}

# provision.sh's retired-key rule, applied before allowed_signers is written,
# since provision.sh runs only after the tag verifies: a host.env key this
# host's history retired (a restored or stale host.env) is replaced by the
# current key allowed_signers holds, or, with none there, nothing is written.
keep_current_release_key() {
    local recorded current
    recorded="$(host_env_key)"
    [ -n "$recorded" ] && retired_on_this_host "$recorded" || return 0
    current="$(allowed_signers_key)"
    if [ -z "$current" ] || retired_on_this_host "$current"; then
        die "RELEASE_SIGNING_KEY in ${HOST_ENV} is a retired key ($(key_fingerprint "$recorded")) and ${ALLOWED_SIGNERS} holds no current one; nothing was written. Run istota-stack trust-signer with the release key."
    fi
    set_release_key_in_host_env "$current" || die "could not write RELEASE_SIGNING_KEY into ${HOST_ENV}."
    warn "RELEASE_SIGNING_KEY in ${HOST_ENV} is a retired key ($(key_fingerprint "$recorded")); kept $(key_fingerprint "$current") from ${ALLOWED_SIGNERS}." >&2
}

# The key every tag is verified against. host.env holds it once written, and
# then wins over the project's; a different key given here is refused rather
# than swapped in. Two given keys are not a different key, and the recorded
# one is kept: the project's key over one it rotated away from (the
# verification follows the rotation records to it), and a key this host's own
# history retired (the host moved past it, as the role and the Mac CLI treat it).
server_signing_key() {
    local recorded
    recorded="$(host_env_key)"
    if [ -n "$recorded" ]; then
        if [ -n "$SIGNING_KEY" ] && [ "$SIGNING_KEY" != "$recorded" ]; then
            if [ "$SIGNING_KEY" = "$DEFAULT_SIGNING_KEY" ] && superseded_signing_key "$recorded"; then
                warn "${HOST_ENV} names a release key the project has rotated away from; the verification follows the rotation to the given key." >&2
            elif retired_on_this_host "$SIGNING_KEY"; then
                warn "the given release key is one this host has rotated away from; ${HOST_ENV}'s key is kept." >&2
            else
                die "${HOST_ENV} already names a different RELEASE_SIGNING_KEY; edit it there if the key changed."
            fi
        fi
        echo "$recorded"
    else
        echo "${SIGNING_KEY:-$DEFAULT_SIGNING_KEY}"
    fi
}

# host.env's key, and allowed_signers from it in the form provision.sh writes.
# On a re-run, a retired key is never written back first.
trust_server_release_key() {
    local recorded
    keep_current_release_key
    recorded="$(host_env_key)"
    SIGNING_KEY="$(server_signing_key)"
    case "$SIGNING_KEY" in
        *$'\n'*) die "The signing key is one line of an SSH public key." ;;
    esac

    install -d -m 0755 "$STACK"
    if [ -z "$recorded" ]; then
        printf 'RELEASE_SIGNING_KEY=%s\n' "$SIGNING_KEY" >> "$HOST_ENV"
        chmod 0644 "$HOST_ENV"
    fi
    printf 'releases namespaces="git,istota-images" %s\n' "$SIGNING_KEY" > "$ALLOWED_SIGNERS"
    chmod 0644 "$ALLOWED_SIGNERS"
}

run_server() {
    if [ ${#FORWARD_ARGS[@]} -gt 0 ]; then
        die "The server install does not take ${FORWARD_ARGS[*]} (see --help)."
    fi
    [ "$(id -u)" -eq 0 ] || die "The server install needs root. Re-run under sudo."
    if [ ! -r /etc/debian_version ] || ! command -v apt-get >/dev/null 2>&1; then
        die "The server install is for Debian 13."
    fi

    trust_server_release_key

    info "Installing git"
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git openssh-client ca-certificates

    if [ -d "${SRC}/.git" ]; then
        info "Fetching tags into ${SRC}"
        # Shown when it fails: --quiet hides a tag git would not replace.
        local fetched
        fetched="$(verified_git fetch --tags origin 2>&1)" \
            || { printf '%s\n' "$fetched" >&2; die "fetching tags into ${SRC} failed."; }
    else
        info "Cloning ${REPO_URL} into ${SRC}"
        git clone --quiet --no-checkout "$REPO_URL" "$SRC"
    fi
    if [ -z "$RELEASE_TAG" ]; then
        RELEASE_TAG="$(verified_git tag --list | newest_release_tag)" \
            || die "${REPO_URL} has no release tag (vX.Y.Z). Name the release to install with --tag."
    fi
    section "Server install: ${RELEASE_TAG}"
    local object
    # A rotation the release carries moves host.env's key before
    # provision.sh reads it.
    if ! object="$(verify_and_rotate_release_tag "$RELEASE_TAG")"; then
        error "nothing was installed. --tag picks another release."
        exit 65
    fi
    verified_git checkout --quiet --detach "${object}^{commit}"
    ok "${RELEASE_TAG} is signed by the release key"

    section "Provisioning the host"
    ISTOTA_REPO_URL="$REPO_URL" "${SRC}/host/provision.sh"

    section "Building ${RELEASE_TAG}"
    istota-stack update "$RELEASE_TAG"

    server_setup
}

# --- Local VM (macOS) ---------------------------------------------------------

# The newest release on the remote, read without a clone: the VM verifies it.
newest_remote_release_tag() {
    local listing
    listing="$(git ls-remote --tags --refs "$REPO_URL" 'v*')" \
        || die "could not list the release tags at ${REPO_URL}. Name the release to install with --tag."
    sed 's|^.*refs/tags/||' <<<"$listing" | newest_release_tag \
        || die "${REPO_URL} has no release tag (vX.Y.Z). Name the release to install with --tag."
}

# One file of the Mac half, from the checkout this ran from or else from the
# branch this script was fetched from, put in place through a rename. Only to
# run `create`: after an update to a signed release, istota-stack replaces
# itself and the template with that release's copies, checked on this Mac.
install_mac_file() {
    local source="$1" target="$2" mode="$3" tmp
    tmp="$(mktemp "$(dirname "$target")/.$(basename "$target").XXXXXX")"
    if [ -n "$REPO_ROOT" ]; then
        cp "${REPO_ROOT}/${source}" "$tmp"
    elif ! curl -fsSL "${ISTOTA_RAW_URL:-https://raw.githubusercontent.com/istota-project/istota/${REPO_BRANCH}}/${source}" -o "$tmp"; then
        rm -f "$tmp"
        die "could not fetch ${source}."
    fi
    chmod "$mode" "$tmp"
    mv -f "$tmp" "$target"
}

# The release the Mac half installed from the same place belongs to, which is
# the newest one cut where it is main's. An update never installs an older one.
write_scripts_release() {
    local data="$1" tmp version
    tmp="$(mktemp "${data}/.scripts-release.XXXXXX")"
    install_mac_file pyproject.toml "$tmp" 0644
    version="$(sed -n 's/^version = "\([0-9][0-9.]*\)"$/\1/p' "$tmp" | head -n 1)"
    if [ -z "$version" ]; then
        rm -f "$tmp"
        die "could not read the release version from pyproject.toml."
    fi
    printf 'v%s\n' "$version" > "$tmp"
    mv -f "$tmp" "${data}/scripts-release"
}

run_local() {
    [ "$(id -u)" -ne 0 ] || die "The local install runs as you, not root. Re-run it without sudo."
    if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
        die "The local install is for an Apple silicon Mac. A Debian 13 machine takes --server."
    fi
    # A release's own copies, when it is named and nothing else says where from.
    if [ "$SCRIPTS_ONLY" = true ] && [ -n "$RELEASE_TAG" ] && [ -z "$REPO_ROOT" ]; then
        case "$RELEASE_TAG" in -*|*[!A-Za-z0-9._-]*) die "'${RELEASE_TAG}' is not a tag name." ;; esac
        REPO_BRANCH="$RELEASE_TAG"
    fi
    if [ "$SCRIPTS_ONLY" = false ] && ! command -v limactl >/dev/null 2>&1; then
        error "Lima is not installed: brew install lima, then re-run this."
        exit 69
    fi
    if [ -z "$RELEASE_TAG" ] && [ "$SCRIPTS_ONLY" = false ]; then
        command -v git >/dev/null 2>&1 \
            || die "git is needed to find the newest release: xcode-select --install, or name the release with --tag."
        RELEASE_TAG="$(newest_remote_release_tag)"
    fi

    local bin="${ISTOTA_MAC_BIN_DIR:-$HOME/.local/bin}"
    local data="${XDG_DATA_HOME:-$HOME/.local/share}/istota"
    section "Local install: ${RELEASE_TAG:-the commands alone}"
    mkdir -p "$bin" "$data"
    install_mac_file host/mac/istota-stack "${bin}/istota-stack" 0755
    install_mac_file host/mac/istota "${bin}/istota" 0755
    install_mac_file host/lima/istota.yaml "${data}/istota.yaml" 0644
    write_scripts_release "$data"
    ok "istota-stack and istota in ${bin}"
    case ":${PATH}:" in
        *":${bin}:"*) ;;
        *) warn "${bin} is not on your PATH; add it in your shell's profile: export PATH=\"${bin}:\$PATH\"" ;;
    esac

    [ "$SCRIPTS_ONLY" = false ] || exit 0

    # The setup runs in the VM: the browser opens on its page, or with
    # --terminal-setup the wizard asks on this terminal.
    reattach_tty_if_needed
    local rc=0
    # Without --signing-key, create takes the key it recorded, else the project's.
    local key_args=() setup_args=()
    [ -z "$SIGNING_KEY" ] || key_args=(--signing-key "$SIGNING_KEY")
    [ "$SETUP_IN_TERMINAL" = false ] || setup_args=(--terminal-setup)
    "${bin}/istota-stack" create --tag "$RELEASE_TAG" "${key_args[@]+"${key_args[@]}"}" \
        "${setup_args[@]+"${setup_args[@]}"}" "${FORWARD_ARGS[@]+"${FORWARD_ARGS[@]}"}" || rc=$?
    # stdin may now be the terminal; exit rather than read on from it.
    exit "$rc"
}

# --- Interactive mode selection --------------------------------------------

# When no mode flag was given and we have a terminal, ask which install shape
# the user wants. Sets $MODE. With no terminal, leaves the default (server).
#
# IMPORTANT: we must NOT `exec < /dev/tty` here. Under `curl | bash`, the shell
# is still reading the rest of this script (the dispatch `case` below) from the
# pipe on stdin; swapping stdin to the terminal mid-script makes bash try to
# read the remaining script from the keyboard, which hangs. So we read the
# choice with a redirect on the `read` command alone and leave stdin untouched.
prompt_install_mode() {
    local tty_src
    if [ -t 0 ]; then
        tty_src="/dev/stdin"                                   # already interactive
    elif [ -e /dev/tty ] && (exec < /dev/tty) 2>/dev/null; then
        tty_src="/dev/tty"                                     # curl-pipe: prompt on the terminal
    else
        return 0                                               # no terminal: keep the default
    fi

    local root_note=""
    if [ "$(id -u)" -eq 0 ]; then
        root_note="  ${_DIM}(run without sudo for this option)${_RESET}"
    fi

    echo
    echo -e "${_BOLD}How do you want to install Istota?${_RESET}"
    echo
    echo -e "  ${_BOLD}1) Server${_RESET} ${_DIM}(default)${_RESET}"
    echo "     One install on a Debian 13 machine of its own, multi-user, with"
    echo "     per-user bubblewrap isolation. Needs root."
    echo
    echo -e "  ${_BOLD}2) Local VM${_RESET}${root_note}"
    echo "     Istota in a Lima VM on your Apple silicon Mac: the server's stack,"
    echo "     sandbox included, with ~/Istota as its workspace. Needs Lima."
    echo
    local choice=""
    read -rp "  Choose [1/2, default 1]: " choice < "$tty_src" || true
    case "$choice" in
        2|l|L|local|Local)           MODE="local" ;;
        ""|1|server|Server)          MODE="server" ;;
        *) warn "Unrecognized choice '$choice'; defaulting to Server."; MODE="server" ;;
    esac
}

if [ "$MODE_EXPLICIT" = false ]; then
    prompt_install_mode
fi

case "$MODE" in
    server)
        [ "$SCRIPTS_ONLY" = false ] || die "--scripts-only goes with --local (see --help)."
        run_server ;;
    local)      run_local ;;
    *)          die "Unknown mode: $MODE" ;;
esac
