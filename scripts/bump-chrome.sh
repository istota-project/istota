#!/usr/bin/env bash
# Move the browser image's Chrome pin to <version>, once it clears a live
# Cloudflare challenge (#1394).
#
#   scripts/bump-chrome.sh 159.0.8154.112   # test it, then move the pin
#   scripts/bump-chrome.sh --check          # test the pinned version again
#
# Builds the browser image with that Chrome and starts it three times, each with
# a fresh profile. Every run has to meet the challenge on the demo page and get
# through it, by the same /browse call a task makes. Only then are the pin in
# docker/browser/Dockerfile and docker/browser/chrome-verified written, together;
# tests/test_chrome_pin.py fails while they differ. Commits nothing.
#
# Needs Docker, curl and python3. Run it from the network the browser is
# deployed on: Cloudflare scores the exit address as well as the browser.
# CHROME_CHECK_RUNS and CHROME_CHECK_URL change the number of runs and the page.
set -euo pipefail

usage() {
    echo "usage: scripts/bump-chrome.sh <version> | --check   (an exact version, such as 158.0.8127.107)" >&2
    exit 64
}

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
dir="$root/docker/browser"
runs=${CHROME_CHECK_RUNS:-3}
url=${CHROME_CHECK_URL:-https://nopecha.com/demo/cloudflare}

[[ $# -eq 1 ]] || usage
[[ $runs =~ ^[1-9][0-9]*$ ]] || { echo "bump-chrome: CHROME_CHECK_RUNS is not a positive number" >&2; exit 64; }
old=$(sed -n 's/^ARG CHROME_VERSION=//p' "$dir/Dockerfile")
version=$1
[[ $version != --check ]] || version=$old
[[ $version =~ ^[0-9]+(\.[0-9]+){3}$ ]] || usage

for tool in docker curl python3; do
    command -v "$tool" >/dev/null || { echo "bump-chrome: $tool is not on PATH" >&2; exit 69; }
done

pool="https://dl.google.com/linux/chrome/deb/pool/main/g/google-chrome-stable"
for arch in amd64 arm64; do
    curl -fsSI --max-time 30 -o /dev/null "$pool/google-chrome-stable_${version}-1_${arch}.deb" \
        || { echo "bump-chrome: Google does not serve Chrome $version for $arch" >&2; exit 1; }
done

image="istota-browser:chrome-check-$$"
container="istota-chrome-check-$$"
token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
cleanup() {
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker image rm -f "$image" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "bump-chrome: building the browser image with Chrome $version"
docker build --quiet --build-arg "CHROME_VERSION=$version" -t "$image" "$dir" >/dev/null

for ((run = 1; run <= runs; run++)); do
    docker rm -f "$container" >/dev/null 2>&1 || true
    docker run -d --name "$container" --init --shm-size 1g \
        --security-opt "seccomp=$root/docker/istota/seccomp-istota.json" \
        --security-opt no-new-privileges:true \
        -e "ISTOTA_BROWSER_API_TOKEN=$token" "$image" >/dev/null
    for ((i = 0; i < 60; i++)); do
        docker exec "$container" curl -sf http://localhost:9224/live >/dev/null 2>&1 && break
        sleep 1
    done
    answer=$(docker exec "$container" curl -s --max-time 120 http://localhost:9223/browse \
        -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
        -H 'X-Istota-User: chrome-check' -H 'X-Istota-Owner: chrome-check' \
        -d "{\"url\": \"$url\"}" || true)
    verdict=$(printf '%s' "$answer" | python3 -I -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    data = {}
print(data.get("status") or "no answer", data.get("challenge_press") or data.get("error") or "")')
    if [[ $verdict != "ok " ]]; then
        echo "bump-chrome: Chrome $version did not get through on run $run: ${verdict% }" >&2
        echo "bump-chrome: the pin stays at $old" >&2
        exit 1
    fi
    # A run that needed no press would pass and show nothing.
    if ! grep -q "Challenge solve on .*: cleared after a press" <<<"$(docker logs "$container" 2>&1)"; then
        echo "bump-chrome: run $run pressed no challenge, so it tests nothing; try CHROME_CHECK_URL" >&2
        exit 1
    fi
    echo "bump-chrome: run $run of $runs cleared the challenge"
done

python3 -I - "$dir/Dockerfile" "$old" "$version" <<'PY'
import sys
path, old, new = sys.argv[1:]
with open(path) as f:
    text = f.read()
with open(path, "w") as f:
    f.write(text.replace(f"\nARG CHROME_VERSION={old}\n", f"\nARG CHROME_VERSION={new}\n", 1))
PY
printf '%s %s\n' "$version" "$(date -u +%F)" > "$dir/chrome-verified"

echo
if [[ $version == "$old" ]]; then
    echo "bump-chrome: Chrome $version still clears the challenge."
else
    echo "bump-chrome: Chrome $old -> $version. Review the diff and commit it yourself."
fi
