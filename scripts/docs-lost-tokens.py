#!/usr/bin/env python3
"""What `docs/` named at an earlier commit and no longer names anywhere.

    scripts/docs-lost-tokens.py BASE

Collects every inline code span and every line of fenced shell and TOML from
`docs/` at BASE, and prints those that appear in no code span or fenced block
of the working tree's `docs/`, under the page each came from. Many removals are
right, so this is a list to go through and not a check: it exits 0 whatever it
finds, and 2 when BASE is not a commit.

For the documentation restructure only; its last stage deletes this script.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

COMMAND_LANGUAGES = {"bash", "sh", "shell", "zsh", "console", "toml"}

FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w+-]*)")
SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)


def normalise(text: str) -> str:
    return " ".join(text.replace(r"\|", "|").split())


def split_code(markdown: str) -> tuple[list[str], list[tuple[str, str]]]:
    """The inline code spans, and every fenced line with its block's language."""
    fenced: list[tuple[str, str]] = []
    prose: list[str] = []
    fence = ""
    language = ""
    for line in markdown.splitlines():
        match = FENCE.match(line)
        if fence:
            closes = match and match[1].startswith(fence) and line.strip() == match[1]
            if closes:
                fence = ""
            elif line.strip():
                fenced.append((language, normalise(line)))
        elif match:
            fence, language = match[1], match[2].lower()
            prose.append("")
        else:
            prose.append(line)

    spans: list[str] = []
    # A span may wrap a line but never crosses a blank one, so one stray
    # backtick cannot pair with another paragraph's.
    for paragraph in re.split(r"\n\s*\n", "\n".join(prose)):
        spans.extend(normalise(match[2]) for match in SPAN.finditer(paragraph))
    return spans, fenced


def tokens(markdown: str) -> list[str]:
    spans, fenced = split_code(markdown)
    commands = [line for language, line in fenced if language in COMMAND_LANGUAGES]
    return list(dict.fromkeys(filter(None, spans + commands)))


def lost_tokens(before: dict[str, str], after: dict[str, str]) -> dict[str, list[str]]:
    """Page at the earlier commit -> what it named that no page names now."""
    present: set[str] = set()
    for text in after.values():
        spans, fenced = split_code(text)
        present.update(spans)
        present.update(line for _, line in fenced)
    everything = "\n".join(sorted(present))

    def is_gone(token: str) -> bool:
        if token in present:
            return False
        return not re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", everything)

    lost: dict[str, list[str]] = {}
    for page, text in sorted(before.items()):
        gone = [token for token in tokens(text) if is_gone(token)]
        if gone:
            lost[page] = gone
    return lost


def git(root: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False,
    )
    return result.stdout if result.returncode == 0 else None


def pages_at(root: Path, commit: str) -> dict[str, str]:
    listing = git(root, "ls-tree", "-r", "-z", "--name-only", commit, "--", "docs") or ""
    names = [name for name in listing.split("\0") if name.endswith((".md", ".mdx"))]
    return {name: git(root, "show", f"{commit}:{name}") or "" for name in names}


def pages_now(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in (root / "docs").rglob("*")
        if path.suffix in (".md", ".mdx")
    }


def main(argv: list[str], root: Path) -> int:
    if len(argv) != 1:
        print("usage: scripts/docs-lost-tokens.py BASE", file=sys.stderr)
        return 2
    commit = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{argv[0]}^{{commit}}")
    if not commit:
        print(f"docs-lost-tokens: {argv[0]} is not a commit", file=sys.stderr)
        return 2
    lost = lost_tokens(pages_at(root, commit.strip()), pages_now(root))
    for page, gone in lost.items():
        print(page)
        for token in gone:
            print(f"    {token}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], Path(__file__).resolve().parent.parent))
