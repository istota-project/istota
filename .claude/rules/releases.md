---
paths:
  - "scripts/release.sh"
  - "scripts/push-release.sh"
  - "scripts/trace-changelog.py"
  - "CHANGELOG.md"
  - ".github/workflows/release.yml"
  - ".github/workflows/advisories.yml"
  - "scripts/check-advisories.py"
  - "scripts/accepted-advisories.toml"
---

# Cutting a release, and the announcement that opens one

`scripts/release.sh 0.41.0` does the mechanics: moves `## [Unreleased]` to `## [0.41.0] - DATE`, opens a fresh empty `[Unreleased]`, bumps `pyproject.toml`, reconciles `uv.lock` and `web/vite-mock-api.ts`, commits, signs the tag (`git tag -s`) with `--cleanup=verbatim` so the `###` headings survive, and calls `scripts/push-release.sh`, which verifies the tag, pushes with `--follow-tags` to every push address of origin, reads the tag back from each, and then waits up to two minutes for the public GitHub repository to have it, since a mirror carries it there after the push. `--check` stops after the refusals and a trial signature. `--no-push` stops after the cut, and `scripts/push-release.sh vX.Y.Z` publishes it; that script can be run again after a push that did not reach every repository. **The tag signature is the release's trust root**: every install builds its images from a tag only after `istota-stack update` has checked it with `git verify-tag` against the one SSH key in `/srv/app/istota/allowed_signers`, so `release.sh` refuses to cut without `gpg.format=ssh` and a `user.signingkey`, and an annotated but unsigned tag would be refused by every install. `.github/workflows/release.yml` builds each image on amd64 and arm64 as a check and pushes nothing (no image is published; `tests/test_release_signing.py`), then builds the GitHub Release from `CHANGELOG.md` in the checked-out tag — never from the tag annotation, which `actions/checkout` does not reliably fetch as an object. Neither the annotation nor the release body is the chronological file: both extractors consolidate duplicate `### Added` / `### Changed` / … sections into one of each in Keep-a-Changelog order, while `CHANGELOG.md` itself stays as merged.

**The tag's annotation ends with `istota-mac-sha256 <digest> <path>` lines**, one per file a Mac takes from the VM's checkout (`MAC_FILES` in `host/mac/istota-stack`, held equal by `tests/test_release_signing.py`), computed from the bump commit. The tag's own signature covers them, so there is no second artifact and no second signing step. A tag cut any other way lacks them, and Macs on it keep the scripts they have.

## The release key, and rotating it

**`release.sh` refuses to push a tag that does not verify against `host/release-signing-key.pub` as it stands in the tagged commit.** The check is in `scripts/push-release.sh`, before `git push --follow-tags`; on a refusal the bump commit and the tag stay local, and the message says to delete the tag and sign again with the right key. It used to warn only, and a release signed by the wrong key is refused by every install, so this is a hard stop. When the tagged `.pub` differs from the previous release tag's (`git describe` of the tag's parent), it also follows the tagged tree's records from the previous key with the tagged `host/istota-stack`'s own `walk_release_key` (its release tags section, sourced against this checkout) and refuses unless the walk ends at the tagged key: a release whose record was never committed verifies against its own `.pub` and is still refused everywhere. Before anything is committed it refuses uncommitted or untracked changes under `host/release-keys/` or to the `.pub`, which the dirty-tree check misses for an untracked record. `scripts/sign-images-manifest.sh` likewise verifies the signature it just wrote against the `.pub` in the tree it runs from, so it needs the checkout's `host/release-signing-key.pub` beside it (istota-mac's `build-appliance.sh` runs it from the tag it builds).

**The key moves by a signed rotation, never by editing the `.pub`.** An install follows `host/release-keys/NNNN.rotation` records during `istota-stack update` (`docs/reference/release-signing.md`, "How an update follows them"); a release whose key changed with no record is refused everywhere. To rotate:

1. Make the new key (`ssh-keygen -t rsa -b 4096 -C istota-releases` for the move off ed25519) and keep its private half where the current one lives.
2. With both keys available (key files, or public keys whose private halves are in `ssh-agent`), run `scripts/rotate-release-key.sh --from-key OLD --to-key NEW`. It refuses unless OLD is the key in `host/release-signing-key.pub` and the last record ends at it, and writes nothing until both keys have signed a scratch record and both signatures verify. Then it writes the next record and its two signatures, puts NEW (with the comment `istota-releases`) in the `.pub` and its five copies (`install.sh`'s and `host/mac/istota-stack`'s `DEFAULT_SIGNING_KEY`, cloud-init's `RELEASE_SIGNING_KEY`, the role's `istota_release_signing_key`, the key block in `docs/reference/release-signing.md`), rebuilds both `SUPERSEDED_SIGNING_KEYS` lists from the records, prints the new fingerprint, and lists the files under `docs/` and `tests/` still naming the old one. It commits nothing.
3. Update those fingerprint lines (`docs/reference/release-signing.md`, `docs/how-to/install/install-on-a-server.md`, `docs/how-to/install/install-on-a-mac-from-the-command-line.md`, `RELEASE_KEY_FINGERPRINT` in `tests/test_host_units.py`), add the outgoing fingerprint with the last release it signed under "Former keys" in `docs/reference/release-signing.md`, run `TestTheProjectReleaseKey`, commit, set `user.signingkey` to the new key, and cut the release with `release.sh`, whose check above refuses a tag still signed by the old key.
4. Keep the old private key offline. It can sign the same record again if the record is ever lost from the tree, and nothing else.

**The first rotation has an order.** An install follows a record only if its installed `istota-stack` has the walk, so the release that ships rotation support goes out first with `host/release-keys/` empty and signed by the old key, and its announcement says the key will change in a later release and that installs on it or later follow on their own. Wait until the installs that matter run it; the Mac app must ship that release before the rotated one, since a VM's installed script verifies the bundle. Then rotate and cut the next release, whose announcement says installs older than the first one must run `istota-stack update v<that release>` first. istota-mac then moves its `ISTOTA_RELEASE_KEY` at the pin that reaches the rotated release and takes the two new usage lines (`trust-signer [--force] KEY`, `release-key [--json]`) in its contract test.

## Known advisories in the lock files

`release.sh` runs `scripts/check-advisories.py` before it writes anything and refuses the cut unless the script exits 0. The script reads `uv.lock`, `docker/browser/requirements.txt` and the three `package-lock.json` files; a test compares that list with the lock files git tracks. Python packages are looked up per version in PyPI's JSON API, the npm locks go through `npm audit --package-lock-only`. The report comes from the live services, so two runs on one commit can differ. `.github/workflows/advisories.yml` runs it every Monday and on dispatch, since an advisory usually appears while nobody is changing a lock.

- **Exit 3 is an advisory nobody accepted, or an entry past its date.** Update the package, or accept the advisory in `scripts/accepted-advisories.toml` and commit that. An entry is `id`, `package`, `reason` and `review_by`. Any id the report prints for the advisory works. The entry holds for every lock file that has the package, so the reason has to be true of all of them. An entry past `review_by` fails even when the advisory is gone.
- **Exit 4 is "not checked":** PyPI or npm gave no usable answer for something, and nothing was found in the rest. It is never reported as clean. Run it again later.
- **Exit 1** is a lock file or the accepted file that cannot be read, or a script that failed.
- `--skip-advisory-check` passes all three, for a release that cannot wait. It leaves no record in the release.

**npm's exit status does not say which case it is**: 1 means findings and also a failed request, so the script reads the shape of the report. An `offline = true` in any npmrc is worse, since npm then asks nobody and exits 0 with an empty report. The audit therefore runs on a copy of the lock in a scratch directory, with none of the caller's npm settings.

Not covered: a package from a source other than PyPI and npm (the report names it; `@minot/ui` is one), what the browser image installs beyond the lines of its requirements file, the programs the Dockerfiles pin themselves (Claude Code, Chrome, `gh`, `glab`, `tea`, `gitleaks`, `gws`, Go), and the Debian packages in the images.

**Moving the Claude Code pin**: `python3 docker/istota/install-claude-code.py pins X.Y.Z` prints the three `ARG` lines for `docker/istota/Dockerfile`, the version and the registry's sha512 for each architecture. A test refuses a version changed without its hashes.

## Codenames

Versions follow semver. A headline release, one with a large change at its centre (0.44.0's single install shape), also gets a codename, always a species of octopus: `scripts/release.sh 0.44.0 --codename "Coconut octopus"`. It goes on the version heading as `## [0.44.0] - DATE (Coconut octopus)`, the tag subject and the GitHub Release title, which `release.yml` reads back off the heading. Use a common name, and don't reuse one; the headings in `CHANGELOG.md` list the ones taken. A routine release gets none.

## The announcement

Every release opens with prose describing what happened, before the changeset. A release section is 460 bullets in the large case, each written by whoever merged it and correct on its own; nobody reads that and comes away knowing what the release *is*, and an upgrade note that wants an action from an operator is one bullet among hundreds with nothing marking it as urgent. The announcement is the only place the release is described as a whole.

**It is the `[Unreleased]` section's preamble: everything between the `## [Unreleased]` line and the first `### `.** That location is not arbitrary — both extractors already bucket pre-`###` content under a `None` key and emit it first, so an announcement written there reaches the tag annotation and the GitHub Release body with no change to either, and reaches anyone reading `CHANGELOG.md` in the repository at the same time. One text, four surfaces.

**No headings inside it.** A `### Highlights` is read by both extractors as a changeset subsection, bucketed, and emitted *after* `### Security` — the announcement would arrive at the bottom of the release notes it is meant to open. A `#` or `##` outranks the version heading it sits under. Paragraphs and bold lead-ins only. `scripts/release.sh` refuses a cut with either mistake in it, and refuses one with no announcement at all; `--no-announcement` is the escape for a hotfix that genuinely needs none (a single-bullet patch release), not a way past a cut you have not written yet.

**Write it last, against the finished section.** Bullets accumulate per merge over weeks from branches that never see each other; the announcement is written once, immediately before running `release.sh`, by someone who has just read the whole of `[Unreleased]`. Written earlier it describes a release that then kept changing.

## Writing one

Read the entire `[Unreleased]` section first. Not the headings, not the first sentence of each bullet — the whole thing. The themes are not the Keep-a-Changelog buckets and cannot be derived from them: in 0.41 the largest single theme was spread across `Security`, `Fixed` and `Changed`, and the `Added` bullets for offline web chat, the notification bell and usage reporting are three separate features that arrived interleaved.

Then, in order:

1. **Open with a feature.** The first sentence is something new a person can now do, in their words — "web chat works on a phone with no connection", not a count and not a problem. Never open with what was broken. A release whose real weight is security or bug fixing still opens on its best feature; the fixing is named in a clause near the end and carried by the changeset, which is where a reader goes for it.
2. **Two paragraphs of prose, and no more.** The first is the features that reach the most people, the second is the rest plus one closing clause for the scale of the release and what the remainder was — the commit count against the two previous releases (`git log --oneline --no-merges vPREV..HEAD | wc -l`) belongs there, not in the opening. Group across buckets: a feature is usually spread over `Added`, `Changed` and `Fixed`. A theme that will not fit is not a third paragraph; it is a clause, or it is left to the changeset.
3. **`**Before you upgrade.**` last**, as a list of at most ten one-line entries. One entry per thing that wants a decision or an action: a credential to rotate, a setting that is gone, a migration with refusal conditions, a default that flipped. Say what to do in one or two sentences and name the docs page for the rest. Every `**Upgrade note:**` bullet in the section is a candidate; keep the ones that stop a deploy or change behaviour for everyone, and fold or drop the rest. A bullet that merely says something is fixed is not one, however large the fix.

What to leave out: anything with no reader outside this repository (a refactor, a test-only change, a rule file), and the enumeration itself — the changeset is directly below and the announcement does not summarise all of it. An entry that matters and did not make a paragraph is not lost; it is one screen down.

Voice is the changelog's own: second person, plain, specific, what it does rather than what it enables. Bold is for the `Before you upgrade` lead-ins and nothing else. The full checklist is the `writing-style` skill, which is worth invoking before drafting rather than after.

The prose is two paragraphs whatever the release: 755 commits earned about 230 words in 0.44.0, and 36 commits earn three sentences and no upgrade list at all. **The worked example is the 0.44.0 section in `CHANGELOG.md`**, announcement and changeset both; aim at its length and its level of detail.

## Links to commits

Every entry of the changeset ends in links to the commits it is about: `... text. ([1a2b3c4d5](https://github.com/istota-project/istota/commit/1a2b3c4d5))`. A feature branch adds its entry without one, since a commit cannot name itself. They go in when the section is condensed:

1. **Run `python3 scripts/trace-changelog.py` before condensing** and keep its output. It lists each entry with the commits that wrote it and the merge that brought them, then what landed with no entry. Read that second list for anything a user would notice. Once the section is condensed and committed, every line is blamed on that commit; `--rev` with the commit before it still gives the list.
2. **End each condensed entry in one to three hashes**, `(1a2b3c4d5, 6e7f8a9b0)`. Take the merge where there is one, since its page shows the whole change, and the commit itself where a merge carried unrelated work or there was none. For an entry that groups small things, take the ones that matter most.
3. **Run `python3 scripts/trace-changelog.py --link`**, which writes the links.

`scripts/release.sh` refuses a link that is not to a commit of this repository on GitHub, a commit that is not in the checkout's history or was in an earlier release, and any link in the announcement, which the Mac app shows as plain text. No link to an issue: name the change, not the ticket. The links count toward none of the length limits. A commit rewritten after the links were made breaks them, so the check runs at the cut.

## Consolidating the changeset

Bullets are written per merge, so by release time the section holds many entries about one feature, each long and correct on its own: 0.44.0 arrived at 116 KB with ten separate `istota apply` bullets. Before writing the announcement, trace the entries ("Links to commits"), then rewrite the section as release notes for someone skimming what's new:

- **One bullet per feature.** Merge every entry about the same thing into one, across merges and across `Added`, `Changed` and `Fixed` (put it where most of it belongs). Ten `istota apply` bullets become one line ending in `See docs/reference/settings-plan.md`.
- **A sentence or two each, at most 50 words.** Bold lead-in for features in `Added` and `Changed`, plain for the rest. What a user can now do or what changed for them; no flags lists, env vars, columns, thresholds, issue numbers or implementation history. The detail lives in `docs/` and in the commits, so name the docs page instead.
- **Group the small things.** Related fixes go in one bullet ("WhatsApp messages survive a restart, mentions show as names, …"), and minor UI additions in one "Smaller additions" line.
- **`**Upgrade note:**` lines come out of the bullets.** The ones that matter go to the "Before you upgrade" list; the rest are dropped, since the docs page carries them.
- **Do it before `release.sh`.** The tag annotation is signed with the section in it, so a section shortened after the cut means re-signing the tag or leaving the long version in the annotation.

`scripts/release.sh` refuses a cut over the limits 0.44.0 sets with headroom: announcement prose over 300 words, more than ten upgrade entries, any entry over 50 words, or a section over 20,000 characters, commit links left out. The refusal lists the long entries by their first words. These are checks of the edit, not a target to pad up to.

## Three gotchas that have already cost a release

- **A tag force-push does not re-trigger `push: tags:`.** A workflow that ran with bad input cannot be fixed by re-pushing the tag; re-run it through `workflow_dispatch` with the tag as input.
- **`git tag -a -m` strips lines starting with `#`** unless `--cleanup=verbatim` is passed, which `release.sh` does. Anything else building an annotation from the changeset needs it too.
- **A GitHub Release body is capped at 125,000 characters**, and the API refuses the whole body rather than truncating it — 0.41's first run failed with a 422 and published nothing. `release.yml` now cuts a larger section down: the announcement goes in whole, what is left is split between the `###` sections in proportion to their size so a long `Fixed` cannot crowd `Security` out, each cut section says how many entries it is missing, and a footer links `CHANGELOG.md` at the tag. The tag annotation is not capped and still carries everything. A release under the cap is byte-identical to what the old extractor produced.
