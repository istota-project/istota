#!/usr/bin/env bash
# Move the WhatsApp sidecar's Baileys pin to <version> (#1010).
#
#   scripts/bump-baileys.sh 7.0.1
#
# Updates docker/whatsapp-baileys/package.json and package-lock.json together
# (no node_modules in the tree), runs the sidecar's vendoring tests, builds the
# sidecar image and imports the library inside it to check the exports the
# sidecar uses. Prints what changed and commits nothing.
#
# Needs node and npm on the host, uv, and Docker. Refuses anything but an exact
# version on the 7.x line or later: 6.7.x has no PN to LID mapping, and a range
# would let npm pick the version (.claude/rules/whatsapp.md, Residuals).
#
# A release less than 7 days old fails with npm's ETARGET, "No matching version
# found", because of min-release-age in docker/whatsapp-baileys/.npmrc. To take
# an urgent fix sooner, lift the wait for that run (it is lifted for every
# package the run resolves, not only Baileys):
#
#   npm_config_min_release_age=0 scripts/bump-baileys.sh 7.0.1
set -euo pipefail

PACKAGE="@whiskeysockets/baileys"
MIN_MAJOR=7

usage() {
    echo "usage: scripts/bump-baileys.sh <version>   (an exact version, $MIN_MAJOR.x or later)" >&2
    exit 64
}

[[ $# -eq 1 ]] || usage
version=$1
if [[ ! $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(-[0-9A-Za-z-]+(\.[0-9A-Za-z-]+)*)?$ ]]; then
    echo "bump-baileys: '$version' is not an exact version; the pin is never a range or a tag" >&2
    exit 64
fi
major=${BASH_REMATCH[1]}
if (( major < MIN_MAJOR )); then
    echo "bump-baileys: $version is below $MIN_MAJOR; 6.x has no PN to LID mapping, which this surface needs" >&2
    exit 64
fi

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
dir="$root/docker/whatsapp-baileys"

for tool in node npm uv docker; do
    command -v "$tool" >/dev/null || { echo "bump-baileys: $tool is not on PATH" >&2; exit 69; }
done
if [[ -e "$dir/node_modules" ]]; then
    echo "bump-baileys: $dir/node_modules exists; remove it first so the lockfile is resolved from the registry" >&2
    exit 1
fi

read_pin() {
    node -e 'process.stdout.write(require(process.argv[1]).dependencies[process.argv[2]] || "")' \
        "$dir/package.json" "$PACKAGE"
}

old=$(read_pin)
if [[ $old == "$version" ]]; then
    echo "bump-baileys: $PACKAGE is already pinned to $version"
    exit 0
fi

published=$(npm view "$PACKAGE@$version" version 2>/dev/null || true)
if [[ $published != "$version" ]]; then
    echo "bump-baileys: npm has no $PACKAGE@$version" >&2
    exit 1
fi

echo "bump-baileys: $old -> $version"
image="istota-whatsapp-baileys:bump-check-$$"
verified=0
on_exit() {
    docker image rm -f "$image" >/dev/null 2>&1 || true
    if (( ! verified )); then
        echo "bump-baileys: stopped before the bump was verified; package.json and package-lock.json" \
            "may already name $version. Restore them with:" >&2
        echo "  git checkout -- docker/whatsapp-baileys/package.json docker/whatsapp-baileys/package-lock.json" >&2
    fi
}
trap on_exit EXIT
(cd "$dir" && npm install --package-lock-only --save-exact --ignore-scripts --no-audit --no-fund \
    "$PACKAGE@$version")
rm -rf "$dir/node_modules"

new=$(read_pin)
if [[ $new != "$version" ]]; then
    echo "bump-baileys: package.json pins '$new' after the install, not $version" >&2
    exit 1
fi

echo "bump-baileys: running the sidecar's vendoring tests"
(cd "$root" && uv run pytest tests/test_whatsapp_sidecar_vendoring.py -q --no-header)

echo "bump-baileys: building the sidecar image"
docker build --quiet -t "$image" "$dir" >/dev/null

# The exports index.js reaches: the socket, its key store and media download,
# the live WhatsApp Web version, the close reasons it branches on, image
# thumbnails (which need sharp), and what useAtomicAuthState needs in place of
# useMultiFileAuthState.
echo "bump-baileys: importing $PACKAGE in the image"
docker run --rm --network none --entrypoint node "$image" --input-type=module -e '
const b = await import("@whiskeysockets/baileys");
const missing = [];
const fn = (name) => { if (typeof b[name] !== "function") missing.push(name); };
["makeWASocket", "makeCacheableSignalKeyStore", "downloadMediaMessage",
 "fetchLatestWaWebVersion", "initAuthCreds"].forEach(fn);
for (const reason of ["loggedOut", "connectionReplaced"]) {
  if (!b.DisconnectReason || typeof b.DisconnectReason[reason] !== "number") {
    missing.push("DisconnectReason." + reason);
  }
}
if (!b.BufferJSON || typeof b.BufferJSON.replacer !== "function" || typeof b.BufferJSON.reviver !== "function") {
  missing.push("BufferJSON.replacer/reviver");
}
if (!b.proto || !b.proto.Message || !b.proto.Message.AppStateSyncKeyData) {
  missing.push("proto.Message.AppStateSyncKeyData");
}
// sharp is an optional peer; without it an image goes out with no thumbnail.
const pixel = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==", "base64");
try {
  const thumb = await b.extractImageThumb(pixel);
  if (!thumb.buffer.length || thumb.original.width !== 1) missing.push("a usable extractImageThumb");
} catch (err) {
  missing.push("extractImageThumb (" + err.message + ")");
}
if (missing.length) {
  console.error("missing: " + missing.join(", "));
  process.exit(1);
}
const { readFileSync } = await import("node:fs");
const installed = JSON.parse(readFileSync("node_modules/@whiskeysockets/baileys/package.json", "utf8")).version;
console.log("installed " + installed + "; every export the sidecar uses is there");
'
verified=1

echo
git -C "$root" --no-pager diff --stat -- docker/whatsapp-baileys
echo
echo "bump-baileys: $PACKAGE $old -> $version. Review the lockfile diff and commit it yourself."

# Only configs on this machine are read. On the stack the config is
# /srv/app/istota/config/config.toml on the VM, which this cannot see.
echo "bump-baileys: if the deployment's config sets [whatsapp.baileys] library_version, clear it or set it" \
    "to $version: doctor's whatsapp.baileys_bridge warns while it differs from the pin."
config_value=""
for candidate in "${ISTOTA_CONFIG_PATH:-}" "$root/config/config.toml" \
    "$HOME/src/config/config.toml" "$HOME/.config/istota/config.toml" /etc/istota/config.toml; do
    [[ -n $candidate && -f $candidate ]] || continue
    config_value=$(uv run --project "$root" --quiet python -I -c '
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
print(((data.get("whatsapp") or {}).get("baileys") or {}).get("library_version") or "")
' "$candidate" 2>/dev/null || true)
    if [[ -n $config_value ]]; then
        echo "bump-baileys: $candidate sets [whatsapp.baileys] library_version = \"$config_value\";" \
            "doctor's whatsapp.baileys_bridge will WARN until it is cleared or set to $version."
    fi
    break
done
