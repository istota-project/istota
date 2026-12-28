#!/usr/bin/env python3
"""Say which commits the [Unreleased] entries of CHANGELOG.md come from.

    python3 scripts/trace-changelog.py [--rev REV]   # list them
    python3 scripts/trace-changelog.py --link        # turn hashes into links

The list has each entry with the commits that wrote it (`git blame`) and the
merge each of them landed in, then what landed since the last release and has no
entry. Run it before condensing the section: afterwards every line is blamed on
the commit that condensed it, and `--rev` names the last commit before that.

`--link` rewrites the hashes at the end of an entry, `... text. (1a2b3c4d5, 6e7f8a9b0)`,
as links to the commits on GitHub, in the working tree. `scripts/release.sh`
refuses a link to a commit that is not in the release.
How to write the section: .claude/rules/releases.md.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = "CHANGELOG.md"
COMMIT_URL = "https://github.com/istota-project/istota/commit/"
#: What an install does not run. A change to nothing else needs no entry.
NOT_SHIPPED = ("tests/", "testbed/", "docs/", "docs-site/", "scripts/", ".claude/", ".github/", ".githooks/", "AGENTS.md",
               CHANGELOG)
ENTRY_CHARS = 110
UNRELEASED = re.compile(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[|^\[Unreleased\]:|\Z)", re.M | re.S)
#: A branch that caught up with main: the commits it brought are other changes.
CATCH_UP = re.compile(r"Merge (?:remote-tracking )?(?:branch )?'?(?:origin/)?main\b")
TRAILING_HASHES = re.compile(r" \(([0-9a-f]{7,40}(?:, [0-9a-f]{7,40})*)\)$")


def git(*args: str) -> str:
    result = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    if result.returncode != 0:
        sys.exit(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def blamed_entries(rev: str) -> list[tuple[str, str, list[str]]]:
    """Each entry's heading, text and commits. An indented line under an entry
    belongs to it."""
    text = git("show", f"{rev}:{CHANGELOG}")
    section = UNRELEASED.search(text)
    if not section or not section.group(1).strip():
        sys.exit(f"{CHANGELOG} at {rev} has nothing under [Unreleased]")
    first = text.count("\n", 0, section.start(1)) + 1
    last = first + section.group(1).count("\n") - 1
    entries, heading, commit = [], "announcement", ""
    for line in git("blame", "--porcelain", "-L", f"{first},{last}", rev, "--", CHANGELOG).split("\n"):
        if found := re.match(r"([0-9a-f]{40}) \d+ \d+", line):
            commit = found.group(1)
        if not line.startswith("\t"):
            continue
        content = line[1:]
        if content.startswith("### "):
            heading = content[4:]
        elif content.startswith("- "):
            entries.append((heading, content[2:], [commit]))
        elif content.startswith("  ") and content.strip() and entries and commit not in entries[-1][2]:
            entries[-1][2].append(commit)
    return entries


def landed(last_release: str, rev: str) -> dict[str, str]:
    """The merge that brought each commit, or the commit itself. Of several the
    smallest, which is the change's own branch and not one that collected many."""
    span = f"{last_release}..{rev}"
    found = {commit: commit for commit in git("rev-list", "--no-merges", span).split()}
    size: dict[str, int] = {}
    for line in git("log", "--merges", "--format=%H %s", span).splitlines():
        merge, _, subject = line.partition(" ")
        if CATCH_UP.match(subject):
            continue
        brought = git("rev-list", "--no-merges", f"{merge}^1..{merge}").split()
        for commit in brought:
            if commit in found and len(brought) < size.get(commit, len(found) + 1):
                found[commit], size[commit] = merge, len(brought)
    return found


def is_shipped(commit: str) -> bool:
    files = git("show", "--format=", "--name-only", commit).splitlines()
    return any(not name.startswith(NOT_SHIPPED) for name in files)


def describe(commit: str) -> str:
    return git("log", "-1", "--abbrev=9", "--format=%h %s", commit).strip()


def show_trace(rev: str) -> None:
    last_release = git("describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", rev).strip()
    entries, landed_in = blamed_entries(rev), landed(last_release, rev)
    heading = ""
    for section, text, commits in entries:
        if section != heading:
            heading = section
            print(f"\n### {heading}")
        print(f"\n- {text if len(text) <= ENTRY_CHARS else text[:ENTRY_CHARS] + '...'}")
        for commit in commits:
            print(f"    {describe(commit)}")
            merge = landed_in.get(commit)
            if merge is None:
                print(f"        not in this release: it is older than {last_release}")
            elif merge != commit:
                print(f"        landed in {describe(merge)}")

    covered = {landed_in.get(commit) for _, _, commits in entries for commit in commits}
    missing: dict[str, list[str]] = {}
    for commit, merge in landed_in.items():
        if merge not in covered and is_shipped(commit):
            missing.setdefault(merge, []).append(commit)
    print(f"\n\nLanded since {last_release} with no entry, tests and docs left out: {len(missing)}")
    for merge, commits in missing.items():
        print(f"\n{describe(merge)}")
        for commit in commits:
            if commit != merge:
                print(f"    {describe(commit)}")


def linked(line: str) -> str:
    found = TRAILING_HASHES.search(line)
    if not line.startswith(("- ", "  ")) or not found:
        return line
    links = []
    for given in found.group(1).split(", "):
        commit = git("rev-parse", "--verify", "--short=9", f"{given}^{{commit}}").strip()
        links.append(f"[{commit}]({COMMIT_URL}{commit})")
    return f"{line[:found.start()]} ({', '.join(links)})"


def link_hashes() -> None:
    path = ROOT / CHANGELOG
    text = path.read_text()
    section = UNRELEASED.search(text)
    if not section:
        sys.exit(f"{CHANGELOG} has no [Unreleased] section")
    before = section.group(1).split("\n")
    after = [linked(line) for line in before]
    path.write_text(text[:section.start(1)] + "\n".join(after) + text[section.end(1):])
    print(f"{sum(old != new for old, new in zip(before, after))} entries now have links")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--rev", default="HEAD", help="the commit to read the changelog at (default HEAD)")
    parser.add_argument("--link", action="store_true", help="rewrite trailing hashes in the working tree as links")
    args = parser.parse_args()
    if args.link:
        link_hashes()
    else:
        show_trace(args.rev)


if __name__ == "__main__":
    main()
