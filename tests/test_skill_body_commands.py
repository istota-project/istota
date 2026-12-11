"""Every `istota-skill` command in a skill's own body names a real subcommand and real flags.

The health body went on teaching `import-csv --on-collision replace` for
months after the CLI dropped the flag (ISSUE-1194): argparse refuses it with
usage text on stderr and exit 2, so the model saw an empty answer. Nothing
held a body's examples to the parser they describe.

This walks each bundled body, follows every `istota-skill <skill> ...` line
down that skill's argparse subcommands, and requires each subcommand word and
each `--flag` on the line to exist there. It does not parse whole lines: the
bodies write usage notation (`[--limit N]`, `<id>`, `a|b`) that no parser
accepts, and a whole-line parse fails on those rather than on a real drift.
Quoted arguments are skipped, since a flag inside one belongs to the command
being passed through (`devbox exec "pip install --user ..."`), and a `#` ends
the line only where it starts a word, as in a shell. Not walked: a body's
commands for another skill, and skills exposing a Click group instead of
`build_parser`.
"""

from __future__ import annotations

import argparse
import importlib
import re

import pytest

from tests.test_skill_host_paths_coverage import SKILLS_DIR, _module_for, _skill_dirs

_FLAG = re.compile(r"(?<![\w-])--[a-z][a-z0-9-]*")
_WORD = re.compile(r"[a-z][a-z0-9_-]*")
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'")
_COMMENT = re.compile(r"(?:^|\s)#.*")


def _subcommands(parser: argparse.ArgumentParser) -> dict | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return None


def _options(parser: argparse.ArgumentParser) -> set[str]:
    return {flag for action in parser._actions for flag in action.option_strings}


def _logical_lines(text: str) -> list[str]:
    """Lines with a trailing backslash joined to the next, as a shell reads them."""
    out, pending = [], ""
    for line in text.splitlines():
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        out.append(pending + line)
        pending = ""
    return out


def problems(skill: str, parser: argparse.ArgumentParser, body: str) -> list[str]:
    found = []
    command = re.compile(r"istota-skill\s+" + re.escape(skill) + r"\b([^`\n]*)")
    for line in _logical_lines(body):
        for match in command.finditer(line):
            rest = _COMMENT.sub("", _QUOTED.sub(" ", match.group(1)))
            current, allowed = parser, _options(parser)
            for token in rest.split():
                subs = _subcommands(current)
                if subs and token in subs:
                    current = subs[token]
                    allowed |= _options(current)
                    continue
                # `stat|list|mkdir` names alternatives; each has to exist.
                words = token.split("|")
                if subs and all(_WORD.fullmatch(word) for word in words):
                    for word in words:
                        if word not in subs:
                            found.append(f"unknown subcommand {word!r}: {line.strip()}")
                break
            for flag in _FLAG.findall(rest):
                if flag not in allowed:
                    found.append(f"unknown flag {flag}: {line.strip()}")
    return found


def _argparse_skills() -> list[str]:
    return [d.name for d in _skill_dirs() if _module_for(d) is not None]


@pytest.mark.parametrize("skill", _argparse_skills())
def test_a_skill_body_teaches_only_commands_its_cli_accepts(skill):
    parser = importlib.import_module(_module_for(SKILLS_DIR / skill)).build_parser()
    body = (SKILLS_DIR / skill / "skill.md").read_text()
    assert problems(skill, parser, body) == []


def test_the_walk_catches_a_removed_flag_and_subcommand():
    from istota.skills.health import build_parser

    body = (
        "istota-skill health import-csv /path/labs.csv --on-collision replace\n"
        "istota-skill health import-labs /path/labs.csv\n"
        "istota-skill health log weight 80 \\\n    --unit kg --bogus\n"
        'istota-skill health log weight 80 --unit kg  # a "--comment" is fine\n'
        'istota-skill health log weight 80 --unit "#kg" --bogus2\n'
        "istota-skill health panels|panel|panelz\n"
    )
    assert [p.split(":")[0] for p in problems("health", build_parser(), body)] == [
        "unknown flag --on-collision",
        "unknown subcommand 'import-labs'",
        "unknown flag --bogus",
        "unknown flag --bogus2",
        "unknown subcommand 'panelz'",
    ]


def test_the_documented_import_csv_line_parses():
    from istota.skills.health import build_parser

    body = (SKILLS_DIR / "health" / "skill.md").read_text()
    lines = [line for line in body.splitlines() if line.startswith("istota-skill health import-csv")]
    assert lines
    for line in lines:
        argv = line.split("#")[0].split()[2:]
        build_parser().parse_args(argv)
