#!/usr/bin/env bash
# Rotate the release key: the outgoing key signs off on its successor.
#
#   scripts/rotate-release-key.sh --from-key KEY --to-key KEY
#
# KEY is a private key file, a public key file whose private half is in
# ssh-agent, or one public key line whose private half is in ssh-agent. The
# outgoing key must be the one in host/release-signing-key.pub.
#
# Writes the next host/release-keys/NNNN.rotation and its two signatures, puts
# the incoming key in host/release-signing-key.pub and its five copies
# (install.sh's and host/mac/istota-stack's DEFAULT_SIGNING_KEY,
# host/cloud-init.yaml's RELEASE_SIGNING_KEY, ansible/defaults/main.yml's
# istota_release_signing_key, the key block in docs/reference/release-signing.md),
# rewrites both SUPERSEDED_SIGNING_KEYS lists from the records, and prints the
# new fingerprint for the docs. Nothing is written until both keys have signed
# the record in a scratch directory and both signatures verify. It commits
# nothing; `istota-stack update` follows the record on every install once a
# release signed by the new key carries it.
set -euo pipefail

NAMESPACE=istota-key-rotation
# The comment every copy of the key carries: not a key file's own, which is
# often an address.
COMMENT=istota-releases
# walk_release_key in host/istota-stack reads at most this many.
MAX_RECORDS=100
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PUB="${ROOT}/host/release-signing-key.pub"
RECORDS="${ROOT}/host/release-keys"

die() { echo "rotate-release-key: $*" >&2; exit 1; }
usage() { echo "usage: scripts/rotate-release-key.sh --from-key KEY --to-key KEY" >&2; exit 64; }

from_arg="" to_arg=""
while [ $# -gt 0 ]; do
    case "$1" in
        --from-key|--to-key)
            [ $# -ge 2 ] || usage
            if [ "$1" = --from-key ]; then from_arg="$2"; else to_arg="$2"; fi
            shift ;;
        *) usage ;;
    esac
    shift
done
[ -n "$from_arg" ] && [ -n "$to_arg" ] || usage
command -v ssh-keygen >/dev/null 2>&1 || die "ssh-keygen is not installed."
command -v python3 >/dev/null 2>&1 || die "python3 is not installed."

scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT

# The type and blob of one public key line, with no options in front: the
# release key types only, and one ssh-keygen reads.
bare_key() {
    local kind blob rest
    case "$1" in *$'\n'*|*$'\r'*) return 1 ;; esac
    read -r kind blob rest <<<"$1"
    case "$kind" in ssh-ed25519|ssh-rsa) ;; *) return 1 ;; esac
    [[ "$blob" =~ ^[A-Za-z0-9+/]+=*$ ]] || return 1
    printf '%s %s\n' "$kind" "$blob" | ssh-keygen -l -f - >/dev/null 2>&1 || return 1
    printf '%s %s\n' "$kind" "$blob"
}

fingerprint() {
    local line
    line="$(printf '%s\n' "$1" | ssh-keygen -l -E sha256 -f -)" || return 1
    line="${line#* }"
    printf '%s\n' "${line%% *}"
}

# Sets KEY_LINE (type and blob) and KEY_SIGNER (what `ssh-keygen -Y sign -f`
# is given) for one --from-key or --to-key.
resolve_key() {
    local arg="$1" which="$2" first public
    KEY_LINE="" KEY_SIGNER=""
    if [ -f "$arg" ]; then
        first="$(head -n 1 "$arg")"
        if KEY_LINE="$(bare_key "$first")"; then
            KEY_SIGNER="$arg"
            return 0
        fi
        if [ -f "${arg}.pub" ]; then
            public="$(head -n 1 "${arg}.pub")"
        else
            public="$(ssh-keygen -y -f "$arg" </dev/null)" || die "--${which}-key: cannot read the public half of ${arg}."
        fi
        KEY_LINE="$(bare_key "$public")" || die "--${which}-key: ${arg} is not an ssh-ed25519 or ssh-rsa key."
        KEY_SIGNER="$arg"
    elif KEY_LINE="$(bare_key "$arg")"; then
        KEY_SIGNER="${scratch}/${which}.pub"
        printf '%s %s\n' "$KEY_LINE" "$COMMENT" > "$KEY_SIGNER"
    else
        die "--${which}-key is neither a key file nor one bare ssh-ed25519 or ssh-rsa public key line."
    fi
}

[ -f "$PUB" ] || die "no host/release-signing-key.pub under ${ROOT}."
[ "$(wc -l < "$PUB" | tr -d ' ')" = 1 ] || die "host/release-signing-key.pub is not one line."
old_line="$(head -n 1 "$PUB")"
current="$(bare_key "$old_line")" || die "host/release-signing-key.pub is not one ssh-ed25519 or ssh-rsa key."

resolve_key "$from_arg" from
from_line="$KEY_LINE" from_signer="$KEY_SIGNER"
resolve_key "$to_arg" to
to_line="$KEY_LINE" to_signer="$KEY_SIGNER"

from_fp="$(fingerprint "$from_line")" || die "cannot fingerprint the outgoing key."
to_fp="$(fingerprint "$to_line")" || die "cannot fingerprint the incoming key."
[ "$from_line" = "$current" ] \
    || die "--from-key (${from_fp}) is not the key in host/release-signing-key.pub ($(fingerprint "$current"))."
[ "$to_line" != "$current" ] || die "--to-key is the key in host/release-signing-key.pub already."

# The records so far: contiguous from 0001, the last one naming the current key.
seq=1
if [ -d "$RECORDS" ]; then
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        [ "$name" = "$(printf '%04d.rotation' "$seq")" ] \
            || die "host/release-keys/ has ${name} where $(printf '%04d.rotation' "$seq") belongs."
        last="${RECORDS}/${name}"
        seq=$((seq + 1))
    done <<<"$(find "$RECORDS" -maxdepth 1 -type f -name '[0-9][0-9][0-9][0-9].rotation' -exec basename {} \; | sort)"
    if [ "$seq" -gt 1 ] && [ "$(sed -n '4s/^to //p' "$last")" != "$old_line" ]; then
        die "the last record in host/release-keys/ does not name the key in host/release-signing-key.pub."
    fi
fi
[ "$seq" -le "$MAX_RECORDS" ] || die "an install follows at most ${MAX_RECORDS} records."
name="$(printf '%04d.rotation' "$seq")"
for suffix in "" .from.sig .to.sig; do
    [ ! -e "${RECORDS}/${name}${suffix}" ] || die "host/release-keys/${name}${suffix} already exists."
done

# The record, signed by both keys and verified as an install's walk checks it,
# all in scratch.
record="${scratch}/${name}"
new_line="${to_line} ${COMMENT}"
printf 'istota-release-key-rotation 1\nsequence %s\nfrom %s\nto %s\n' "$seq" "$from_fp" "$new_line" > "$record"
for which in from to; do
    if [ "$which" = from ]; then signer="$from_signer" key="$from_line"; else signer="$to_signer" key="$to_line"; fi
    rm -f "${record}.sig"
    ssh-keygen -q -Y sign -f "$signer" -n "$NAMESPACE" "$record" </dev/null >/dev/null 2>&1 \
        || die "the ${which} key could not sign the record; nothing was written."
    mv "${record}.sig" "${record}.${which}.sig"
    printf 'rotation-%s namespaces="%s" %s\n' "$which" "$NAMESPACE" "$key" > "${scratch}/signers"
    ssh-keygen -Y verify -f "${scratch}/signers" -I "rotation-${which}" -n "$NAMESPACE" \
        -s "${record}.${which}.sig" < "$record" >/dev/null 2>&1 \
        || die "the ${which} key's signature on the record does not verify; nothing was written."
done

# Every new text is made and checked before the first write.
python3 -I - "$ROOT" "$scratch" "$name" "$old_line" "$new_line" <<'PY'
import pathlib, re, shutil, sys

root, scratch, name, old_line, new_line = sys.argv[1:]
root, scratch = pathlib.Path(root), pathlib.Path(scratch)
records = root / "host" / "release-keys"

COPIES = [
    "install.sh",
    "host/mac/istota-stack",
    "host/cloud-init.yaml",
    "ansible/defaults/main.yml",
    "docs/reference/release-signing.md",
]
SUPERSEDED = ["install.sh", "host/mac/istota-stack"]
LIST_RE = re.compile(r"^SUPERSEDED_SIGNING_KEYS='[^'\n]*'$", re.M)

froms = []
for path in sorted(records.glob("[0-9][0-9][0-9][0-9].rotation")) + [scratch / name]:
    line = path.read_text().split("\n")[2]
    if not line.startswith("from SHA256:"):
        sys.exit(f"rotate-release-key: {path.name} has no from line")
    froms.append(line[len("from "):])
listed = "SUPERSEDED_SIGNING_KEYS='" + " ".join(froms) + "'"

texts = {}
for rel in COPIES:
    text = (root / rel).read_text()
    count = text.count(old_line)
    if count != 1:
        sys.exit(f"rotate-release-key: {rel} names the current key {count} times, not once; nothing was written.")
    texts[rel] = text.replace(old_line, new_line)
for rel in SUPERSEDED:
    text = texts[rel]
    if len(LIST_RE.findall(text)) != 1:
        sys.exit(f"rotate-release-key: {rel} has no one SUPERSEDED_SIGNING_KEYS line; nothing was written.")
    texts[rel] = LIST_RE.sub(lambda _: listed, text)

records.mkdir(exist_ok=True)
for suffix in ("", ".from.sig", ".to.sig"):
    shutil.copyfile(scratch / (name + suffix), records / (name + suffix))
for rel, text in texts.items():
    path = root / rel
    mode = path.stat().st_mode
    tmp = path.with_name(path.name + ".rotate-tmp")
    tmp.write_text(text)
    tmp.chmod(mode & 0o7777)
    tmp.replace(path)
(root / "host" / "release-signing-key.pub").write_text(new_line + "\n")
PY

echo "Wrote host/release-keys/${name} (${from_fp} -> ${to_fp})."
echo "The release key is now:"
echo "  ${new_line}"
echo "  ${to_fp}"
stale="$(grep -rlF -- "$from_fp" "${ROOT}/docs" "${ROOT}/tests" 2>/dev/null || true)"
if [ -n "$stale" ]; then
    echo "These still name the old fingerprint; update them by hand:"
    while IFS= read -r path; do echo "  ${path#"${ROOT}"/}"; done <<<"$stale"
fi
echo "Then set user.signingkey to the new key, commit, and cut the release with scripts/release.sh."
