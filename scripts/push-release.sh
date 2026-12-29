#!/usr/bin/env bash
# Verify a release tag scripts/release.sh cut, as an install verifies it, and
# push it with the current branch to every push address of origin. Then wait for
# the tag to reach the public repository installs read, which origin's forge
# mirrors to after the push (ISTOTA_PUBLIC_REPO_URL, and ISTOTA_PUBLIC_REPO_WAIT
# in seconds).
#
# Pushing again is safe: what a remote already has is left alone, so a push
# that reached one remote and not the other is finished by running this again.
#
# Usage: scripts/push-release.sh [--verify-only] v0.7.0

set -euo pipefail

VERIFY_ONLY=0
TAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --verify-only) VERIFY_ONLY=1 ;;
    -*) echo "unknown option: $1" >&2; exit 1 ;;
    *) TAG="$1" ;;
  esac
  shift
done
: "${TAG:?tag required, e.g. v0.7.0}"

TAG_SIGNERS=$(mktemp)
WALK_SECTION=$(mktemp)
trap 'rm -f "$TAG_SIGNERS" "$WALK_SECTION"' EXIT

# Read once and tested as text: under pipefail a `cat-file | grep -q` fails
# when grep closes the pipe early on a match.
TAG_BODY="$(git cat-file tag "$TAG")"
if ! grep -qx -- '-----BEGIN SSH SIGNATURE-----' <<<"$TAG_BODY"; then
  echo "the signature on $TAG is not on a line of its own; not pushing" >&2
  exit 1
fi
# Every install verifies the tag against the key it trusts, and a release moves
# that key only through a rotation record leading to host/release-signing-key.pub
# (host/release-keys/). A tag that does not verify against that file as it
# stands in the tagged commit would be refused everywhere. Checked as an
# install checks it: no global or system git config, OpenPGP and X.509 off.
RELEASE_KEY="$(git show "${TAG}:host/release-signing-key.pub" 2>/dev/null | head -n 1)" || RELEASE_KEY=""
printf 'releases namespaces="git,istota-images" %s\n' "$RELEASE_KEY" > "$TAG_SIGNERS"
if [ -z "$RELEASE_KEY" ] || ! GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 git \
    -c gpg.format=ssh \
    -c "gpg.ssh.allowedSignersFile=${TAG_SIGNERS}" \
    -c gpg.openpgp.program=false \
    -c gpg.x509.program=false \
    verify-tag "$TAG" >/dev/null 2>&1; then
  echo "$TAG does not verify against host/release-signing-key.pub in the tagged commit; not pushing." >&2
  echo "Every install would refuse it. The commit and the tag are local: delete the tag (git tag -d $TAG)," >&2
  echo "set user.signingkey to the key in host/release-signing-key.pub, and sign it again." >&2
  exit 1
fi
# An install trusting the previous release's key reaches the tagged key only
# through the records in the tagged tree. Followed with the tagged
# istota-stack's own walk, its release tags section run against this checkout.
PREVIOUS_TAG="$(git describe --tags --abbrev=0 --match 'v[0-9]*' "${TAG}^" 2>/dev/null)" || PREVIOUS_TAG=""
PREVIOUS_KEY=""
if [ -n "$PREVIOUS_TAG" ]; then
  PREVIOUS_KEY="$(git show "${PREVIOUS_TAG}:host/release-signing-key.pub" 2>/dev/null | head -n 1)" || PREVIOUS_KEY=""
fi
if [ -n "$PREVIOUS_KEY" ] && [ "$PREVIOUS_KEY" != "$RELEASE_KEY" ]; then
  git show "${TAG}:host/istota-stack" 2>/dev/null \
    | sed -n '/^# --- release tags ---/,/^# --- builds and images ---/p' > "$WALK_SECTION" || true
  if ! CHAIN_STOP="$(
    set +e
    # Read by the sourced section: the checkout it runs git in, and the
    # signers file it names, which the walk never verifies against.
    # shellcheck disable=SC2034
    SRC="$(git rev-parse --show-toplevel)"
    # shellcheck disable=SC2034
    ALLOWED_SIGNERS=/dev/null
    # shellcheck source=/dev/null
    . "$WALK_SECTION"
    if ! declare -F walk_release_key >/dev/null; then
      echo "the tagged host/istota-stack has no rotation walk"
      exit 1
    fi
    walk="$(walk_release_key "$TAG" "$PREVIOUS_KEY" 0)"
    reached="$(sed -n 's/^head //p' <<<"$walk")"
    reached_fp="$(key_fingerprint "$reached")"
    tagged_fp="$(key_fingerprint "$RELEASE_KEY")"
    if [ -n "$reached_fp" ] && [ "$reached_fp" = "$tagged_fp" ]; then
      exit 0
    fi
    stopped="$(sed -n 's/^stopped //p' <<<"$walk")"
    echo "${stopped:-no record leads from it to the tagged key}"
    exit 1
  )"; then
    echo "$TAG changes the release key from ${PREVIOUS_TAG}'s, but host/release-keys/ in the tagged commit does not chain from that key to host/release-signing-key.pub: ${CHAIN_STOP}; not pushing." >&2
    echo "Every install would refuse it. The commit and the tag are local: delete the tag (git tag -d $TAG)," >&2
    echo "commit the rotation record scripts/rotate-release-key.sh wrote, and cut again." >&2
    exit 1
  fi
fi
[ "$VERIFY_ONLY" = 0 ] || exit 0

# --follow-tags sends only tags reachable from what is pushed.
if ! git merge-base --is-ancestor "${TAG}^{commit}" HEAD; then
  echo "$TAG is not in the history of the checked out branch, so it would not be pushed" >&2
  exit 1
fi
git push --follow-tags

OBJECT="$(git rev-parse "refs/tags/$TAG")"
for URL in $(git remote get-url --push --all origin); do
  REMOTE_OBJECT="$(git ls-remote "$URL" "refs/tags/$TAG" | cut -f 1)"
  if [ "$REMOTE_OBJECT" != "$OBJECT" ]; then
    echo "a push address of origin does not have $TAG as it was signed here (it has ${REMOTE_OBJECT:-no such tag}); run scripts/push-release.sh $TAG again" >&2
    exit 1
  fi
done

PUBLIC_URL="${ISTOTA_PUBLIC_REPO_URL:-https://github.com/istota-project/istota.git}"
DEADLINE=$((SECONDS + ${ISTOTA_PUBLIC_REPO_WAIT:-120}))
while :; do
  PUBLIC_OBJECT="$(GIT_TERMINAL_PROMPT=0 git ls-remote "$PUBLIC_URL" "refs/tags/$TAG" | cut -f 1)" || PUBLIC_OBJECT=""
  [ "$PUBLIC_OBJECT" != "$OBJECT" ] || break
  if [ "$SECONDS" -ge "$DEADLINE" ]; then
    echo "$TAG is on origin, but $PUBLIC_URL does not have it as it was signed here (it has ${PUBLIC_OBJECT:-no such tag}), so no install can see the release." >&2
    echo "Look at the push mirror in the settings of origin's repository, then run scripts/push-release.sh $TAG again." >&2
    exit 1
  fi
  sleep 3
done
