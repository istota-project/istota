#!/usr/bin/env bash
# Cut a new release: move CHANGELOG [Unreleased] to a versioned section,
# bump pyproject.toml, commit, sign a tag with the section as its body,
# push to origin. The GitHub mirror's release.yml workflow creates the
# GitHub Release from the tag annotation.
#
# The [Unreleased] section must open with the release announcement: prose
# before the first ### heading, which both extractors emit ahead of the
# changeset. Write it last, immediately before cutting. How to write one:
# .claude/rules/releases.md.
#
# A headline release carries a codename, always a species of octopus. It goes
# on the version heading as `## [0.7.0] - DATE (Name)`, which both extractors
# already tolerate, and from there into the tag subject and the release title.
#
# The shipped Anthropic model catalogue must be current before a tag: the
# release runs `scripts/update-anthropic-catalog.py --check` and refuses on a
# stale file. A models.dev outage only warns. --skip-catalog-check bypasses it.
#
# The lock files must hold no known advisory that scripts/accepted-advisories.toml
# does not accept: the release runs `scripts/check-advisories.py` and refuses on
# one, and also when PyPI or npm gave no answer. --skip-advisory-check bypasses it.
#
# Usage: scripts/release.sh 0.7.0 [--codename "Name"] [--no-announcement] [--skip-catalog-check] [--skip-advisory-check]

set -euo pipefail

REQUIRE_ANNOUNCEMENT=1
CHECK_CATALOG=1
CHECK_ADVISORIES=1
NEW=""
CODENAME=""
while [ $# -gt 0 ]; do
  case "$1" in
    --no-announcement) REQUIRE_ANNOUNCEMENT=0 ;;
    --skip-catalog-check) CHECK_CATALOG=0 ;;
    --skip-advisory-check) CHECK_ADVISORIES=0 ;;
    --codename)
      [ $# -ge 2 ] || { echo "--codename needs a name" >&2; exit 1; }
      CODENAME="$2"; shift ;;
    -*) echo "unknown option: $1" >&2; exit 1 ;;
    *) NEW="$1" ;;
  esac
  shift
done
: "${NEW:?version required, e.g. 0.7.0}"
# The codename is read back out of the heading by release.yml, so it is kept to
# characters that cannot end the parenthesis or the line early.
CODENAME_RE="^[A-Za-z][A-Za-z .'-]{0,59}\$"
if [ -n "$CODENAME" ] && ! [[ "$CODENAME" =~ $CODENAME_RE ]]; then
  echo "codename must be letters, spaces, dots, hyphens or apostrophes: $CODENAME" >&2
  exit 1
fi
DATE=$(date +%Y-%m-%d)
TAG="v$NEW"
REPO_URL="https://github.com/istota-project/istota"

if ! git diff-index --quiet HEAD --; then
  echo "working tree dirty — commit or stash first" >&2
  exit 1
fi
# The check above passes an untracked file. A rotation record left out of the
# tagged commit is missing from the release, and every install then refuses a
# tag signed by the new key.
if [ -n "$(git status --porcelain --untracked-files=all -- host/release-keys host/release-signing-key.pub)" ]; then
  echo "host/release-keys/ or host/release-signing-key.pub has changes that are not committed; commit them first" >&2
  exit 1
fi
if git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "tag $TAG already exists" >&2
  exit 1
fi
# Release tags are signed with an SSH key: every install verifies the tag with
# `git verify-tag` against that one key before it builds anything
# (host/istota-stack), and refuses an unsigned tag or another signature format.
if [ "$(git config gpg.format)" != "ssh" ] || [ -z "$(git config user.signingkey)" ]; then
  echo "release tags are signed with an SSH key: set gpg.format=ssh and user.signingkey" >&2
  exit 1
fi
if [ "$CHECK_CATALOG" = 1 ]; then
  set +e
  uv run scripts/update-anthropic-catalog.py --check
  catalog_status=$?
  set -e
  case "$catalog_status" in
    0) ;;
    2)
      echo "the Anthropic model catalogue is out of date: run uv run scripts/update-anthropic-catalog.py, review and commit it (or pass --skip-catalog-check)" >&2
      exit 1 ;;
    *)
      echo "warning: could not check the Anthropic model catalogue (exit $catalog_status); releasing with the committed file" >&2 ;;
  esac
fi
if [ "$CHECK_ADVISORIES" = 1 ]; then
  advisory_status=0
  python3 scripts/check-advisories.py || advisory_status=$?
  case "$advisory_status" in
    0) ;;
    3)
      echo "the lock files hold known advisories: update the packages, or accept what has to stay in scripts/accepted-advisories.toml with a reason and a date, and commit it (or pass --skip-advisory-check)" >&2
      exit 1 ;;
    4)
      echo "some packages were not checked for advisories: run python3 scripts/check-advisories.py until PyPI and npm answer (or pass --skip-advisory-check)" >&2
      exit 1 ;;
    *)
      echo "the advisory check failed (exit $advisory_status): python3 scripts/check-advisories.py says why (or pass --skip-advisory-check)" >&2
      exit 1 ;;
  esac
fi
if ! grep -q '^## \[Unreleased\]$' CHANGELOG.md; then
  echo "no [Unreleased] section in CHANGELOG.md" >&2
  exit 1
fi

# The announcement is the prose between the [Unreleased] heading and the first
# ### subsection. A cut without one publishes hundreds of bullets and no summary.
if [ "$REQUIRE_ANNOUNCEMENT" = 1 ]; then
  python3 - <<'ANNOUNCEMENT_CHECK'
import re, sys, pathlib

CANONICAL = {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"}

text = pathlib.Path("CHANGELOG.md").read_text()
m = re.search(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
section = m.group(1) if m else ""
preamble = re.split(r"^### ", section, maxsplit=1, flags=re.M)[0].strip()

if len(preamble) < 200:
    sys.exit(
        "no release announcement in the [Unreleased] section.\n"
        "Write it as prose between '## [Unreleased]' and the first '### ' heading.\n"
        "How: .claude/rules/releases.md. What one looks like: the announcement under\n"
        "the most recent version in CHANGELOG.md. Pass --no-announcement for a hotfix\n"
        "that genuinely needs none."
    )

# The prose is two paragraphs at most, whatever the size of the release. Only
# the "Before you upgrade" list grows with it, because each entry there is an
# action somebody has to take.
prose = re.split(r"^\*\*Before you upgrade\.\*\*", preamble, maxsplit=1, flags=re.M)[0]
paragraphs = [p for p in re.split(r"\n\s*\n", prose) if p.strip()]
if len(paragraphs) > 2:
    sys.exit(
        f"the announcement is {len(paragraphs)} paragraphs; it is two at most.\n"
        "The first opens on a feature, the second carries the rest and one clause\n"
        "for the scale of the release. Everything else belongs in the changeset or\n"
        "in the 'Before you upgrade' list. How: .claude/rules/releases.md."
    )

# The section is read by people skimming what's new; detail lives in docs/.
# Limits are 0.44.0's condensed section with headroom.
PROSE_WORDS, UPGRADE_ITEMS, ENTRY_WORDS, SECTION_CHARS = 300, 10, 50, 20000

def entries(text):
    """Top-level `- ` bullets, each with its indented continuation lines."""
    out = []
    for line in text.splitlines():
        if line.startswith("- "):
            out.append(line)
        elif out and line.startswith("  ") and line.strip():
            out[-1] += " " + line.strip()
    return out

problems = []
prose_words = len(prose.split())
if prose_words > PROSE_WORDS:
    problems.append(f"the announcement prose is {prose_words} words; keep it under {PROSE_WORDS}")
upgrade = preamble[len(prose):]
items = entries(upgrade)
if len(items) > UPGRADE_ITEMS:
    problems.append(f"'Before you upgrade' has {len(items)} entries; keep the {UPGRADE_ITEMS} actions that matter most")
changeset = section[len(re.split(r"^### ", section, maxsplit=1, flags=re.M)[0]):]
for item in items + entries(changeset):
    words = len(item.split())
    if words > ENTRY_WORDS:
        problems.append(f"{words} words: {' '.join(item.split()[:10])} ...")
if len(section) > SECTION_CHARS:
    problems.append(f"the section is {len(section)} characters; keep it under {SECTION_CHARS}")
if problems:
    sys.exit(
        "the [Unreleased] section is too long to read as release notes:\n"
        + "\n".join("  " + p for p in problems[:25])
        + (f"\n  ... and {len(problems) - 25} more" if len(problems) > 25 else "")
        + f"\nMerge the bullets about one feature into one, a sentence or two each\n"
        f"(at most {ENTRY_WORDS} words) that names the docs page for the detail.\n"
        "How: .claude/rules/releases.md; the model is the 0.44.0 section."
    )

# A heading inside the announcement does not stay inside it. Both extractors
# split the section on '### ', so one is read as a changeset subsection and
# emitted after the real ones; a '#' or '##' stays put and outranks the
# version heading it sits under.
stray = [h for h in re.findall(r"^### (.+)$", section, re.M) if h.strip() not in CANONICAL]
stray += re.findall(r"^#{1,2} .+$", preamble, re.M)
if stray:
    sys.exit(
        "headings in the [Unreleased] section that the extractors will misplace:\n"
        + "\n".join("  " + s for s in stray)
        + "\nThe announcement is prose — use paragraphs and bold lead-ins, not headings."
    )
ANNOUNCEMENT_CHECK
fi

# Move [Unreleased] → [NEW] - DATE, add fresh empty [Unreleased] above,
# update link references at bottom.
python3 - "$NEW" "$DATE" "$REPO_URL" "$CODENAME" <<'PY'
import re, sys, pathlib
new, date, url, codename = sys.argv[1:]
path = pathlib.Path("CHANGELOG.md")
text = path.read_text()
suffix = f" ({codename})" if codename else ""
text = text.replace(
    "## [Unreleased]",
    f"## [Unreleased]\n\n## [{new}] - {date}{suffix}",
    1,
)
old_unrel = re.search(r"^\[Unreleased\]:.*$", text, re.M).group(0)
new_unrel = f"[Unreleased]: {url}/compare/v{new}...main"
new_link = f"[{new}]: {url}/releases/tag/v{new}"
text = text.replace(old_unrel, f"{new_unrel}\n{new_link}")
path.write_text(text)
PY

# Bump pyproject.toml version (canonical source; src/istota/__init__.py
# derives __version__ from package metadata at runtime).
sed -i.bak -E "s/^version = \".*\"/version = \"$NEW\"/" pyproject.toml
rm pyproject.toml.bak

# Reconcile the lockfile to the bumped version so the tagged tree isn't born
# dirty (the editable root package pins its own version in uv.lock).
if command -v uv >/dev/null 2>&1; then
  uv lock --quiet
fi

# Bump the dev-mode mock backend so VITE_MOCK_API=1 reports the new version.
if [ -f web/vite-mock-api.ts ]; then
  sed -i.bak -E "s/^([[:space:]]+version: ')[^']*(',)/\\1$NEW\\2/" web/vite-mock-api.ts
  rm web/vite-mock-api.ts.bak
fi

# Extract just-published version's section as the tag body, consolidating
# duplicate ### subsections (Added/Changed/Fixed/...) into one of each in
# Keep-a-Changelog order. The CHANGELOG file itself is left chronological.
NOTES=$(python3 - "$NEW" <<'PY'
import re, sys, pathlib
version = sys.argv[1]
text = pathlib.Path("CHANGELOG.md").read_text()

m = re.search(rf"^## \[{re.escape(version)}\][^\n]*\n(.*?)(?=^## \[|\Z)", text, re.M | re.S)
if not m:
    sys.exit(f"section for {version} not found")
section = m.group(1)

# Split into (header, body) chunks. Content before the first ### (if any) is
# kept under a None bucket and emitted first.
parts = re.split(r"^(### .+)$", section, flags=re.M)
buckets: dict[str | None, list[str]] = {}
order: list[str | None] = []

def add(key, body):
    body = body.strip("\n")
    if not body.strip():
        return
    if key not in buckets:
        buckets[key] = []
        order.append(key)
    buckets[key].append(body)

# parts[0] is preamble; then alternating header, body
add(None, parts[0])
for i in range(1, len(parts), 2):
    add(parts[i].strip(), parts[i + 1])

CANONICAL = ["### Added", "### Changed", "### Deprecated", "### Removed", "### Fixed", "### Security"]
ordered_keys = [None] + [h for h in CANONICAL if h in buckets] + [k for k in order if k not in CANONICAL and k is not None]

out = []
for key in ordered_keys:
    if key not in buckets:
        continue
    if key is not None:
        out.append(key)
        out.append("")
    out.append("\n\n".join(buckets[key]))
    out.append("")
print("\n".join(out).strip("\n"))
PY
)

if [ -z "$(printf '%s' "$NOTES" | tr -d '[:space:]')" ]; then
  echo "extracted release notes for $TAG are empty" >&2
  exit 1
fi

# The tag annotation is not capped, but the GitHub Release body is: over
# 125,000 characters the API refuses it outright. release.yml cuts a larger
# section down to fit; say so here so a partial release body is expected.
NOTES_CHARS=$(printf '%s' "$NOTES" | wc -c | tr -d ' ')
if [ "$NOTES_CHARS" -gt 125000 ]; then
  echo "note: the $TAG section is $NOTES_CHARS characters; the GitHub Release body"
  echo "      is capped at 125,000, so release.yml will publish a cut-down changeset"
  echo "      with a link to CHANGELOG.md. The tag annotation carries all of it."
fi

git add CHANGELOG.md pyproject.toml
# Stage the reconciled lockfile too (only changes when uv is present).
[ -f uv.lock ] && git add uv.lock || true
# vite-mock-api.ts is bumped above only when present; stage it the same way so
# the version bump lands in this commit instead of leaving the tree dirty.
[ -f web/vite-mock-api.ts ] && git add web/vite-mock-api.ts || true
git commit -m "Bump version to $NEW"
# A Mac takes its copies of these from a VM and checks each one itself against
# the digest signed here, in the tag (host/mac/istota-stack, fetch_mac_files).
MAC_DIGESTS=""
for MAC_FILE in host/mac/istota-stack host/mac/istota host/lima/istota.yaml; do
  MAC_DIGEST=$(git show "HEAD:$MAC_FILE" | python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())')
  MAC_DIGESTS="${MAC_DIGESTS}istota-mac-sha256 ${MAC_DIGEST} ${MAC_FILE}"$'\n'
done
TITLE="Release $TAG"
[ -n "$CODENAME" ] && TITLE="Release $TAG ($CODENAME)"
# The message goes in through a file so it ends in a newline: `$(...)` strips
# it, verbatim cleanup does not add one back, and git appends the signature
# straight after the message, where `git verify-tag` cannot find it.
TAG_MSG=$(mktemp)
TAG_SIGNERS=$(mktemp)
WALK_SECTION=$(mktemp)
trap 'rm -f "$TAG_MSG" "$TAG_SIGNERS" "$WALK_SECTION"' EXIT
printf '%s\n\n%s\n\n%s' "$TITLE" "$NOTES" "$MAC_DIGESTS" > "$TAG_MSG"
git tag -s "$TAG" --cleanup=verbatim -F "$TAG_MSG"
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
git push --follow-tags

echo
echo "Released ${TITLE#Release } to origin."
echo "GitHub Release will be created when the mirror picks up the tag."
