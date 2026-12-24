"""Commands istota prints for an operator to copy, held to the real parser (#1357).

`istota secret ensure` has no `-s`, `-k` or `-v`, and `-c` goes before the
subcommand. `doctor`'s remedy for a native brain with no key said otherwise, and
so did the example configurations.
"""

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from istota.cli import build_parser

REPO = Path(__file__).resolve().parent.parent
SECRET_ENSURE = re.compile(r"`((?:uv run |sudo )?istota (?:-c \S+ )?secret ensure [^`]*)`")


def parse(command: str):
    """The parsed arguments; a wrong option exits, which fails the test."""
    words = shlex.split(re.sub(r"<[^>]*>|\{[^}]*\}", "PLACEHOLDER", command))
    return build_parser().parse_args(words[words.index("istota") + 1:])


def one_line(path: Path) -> str:
    """The text with adjacent string literals joined and comments unwrapped."""
    text = path.read_text(encoding="utf-8")
    text = re.sub(r'"\s*\n\s*f?"', "", text)
    return re.sub(r"\n\s*#:? ?", " ", text)


def quoted_secret_commands() -> list[tuple[str, str]]:
    found = []
    for path in [*(REPO / "src").rglob("*.py"), *(REPO / "src").rglob("*.md"),
                 *(REPO / "config").glob("*.toml*")]:
        for command in SECRET_ENSURE.findall(one_line(path)):
            found.append((str(path.relative_to(REPO)), command))
    return sorted(set(found))


def test_every_quoted_secret_command_parses():
    commands = quoted_secret_commands()
    # An empty sweep would pass: these are the places the wrong form was in.
    assert {path for path, _ in commands} >= {
        "config/config.example.toml", "src/istota/doctor.py", "src/istota/llm/providers.py",
        "src/istota/credentials/schema.py", "src/istota/money/core/importers/monarch_api.py",
    }
    refused = []
    for path, command in commands:
        try:
            args = parse(command)
        except SystemExit:
            refused.append((path, command))
            continue
        if not (args.user and args.service and args.key and (args.value or args.value_stdin)):
            refused.append((path, command))
    assert refused == []


@pytest.mark.parametrize("subcommand", ["task", "secret"])
def test_the_dev_example_configs_commands_parse(subcommand):
    text = (REPO / "config" / "config.dev.toml.example").read_text(encoding="utf-8")
    [line] = re.findall(rf"(?m)^#\s+(?:uv run )?(istota (?:-c \S+ )?{subcommand}\b.*)$", text)
    args = parse(line)
    assert args.command == subcommand
    assert args.config == "config/config.dev.toml"


def test_setups_first_task_is_for_a_user_of_the_config_it_copies():
    """`istota task` refuses a user the config does not name (#1447)."""
    text = (REPO / "scripts" / "setup.sh").read_text(encoding="utf-8")
    [line] = re.findall(r'(?m)^echo "\s+(uv run istota task .*)"$', text)
    config = tomllib.loads((REPO / "config" / "config.example.toml").read_text(encoding="utf-8"))
    assert parse(line).user in config["users"]
