"""The type gate: what `[tool.mypy]` covers, and that it can fail (#1505).

A checker that reads nothing reports success, so beside the configuration there
is a probe with deliberately wrong arguments, checked with the repository's own
settings. Every line of it must be reported.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PYPROJECT = REPO / "pyproject.toml"

#: One wrong call per line, `line -> error code`.
PROBE = '''\
import sqlite3
from pathlib import Path

from istota import db
from istota.credentials.store import get_secret
from istota.rooms.policy import get_policy
from istota.sandbox.peer_process import parent_pid


def probe(conn: sqlite3.Connection, room: db.Room | None) -> None:
    get_policy(conn, 7)  # arg-type
    get_policy(conn, room)  # arg-type
    parent_pid("1")  # arg-type
    get_secret(Path("x"), "alice", "feeds", "key").upper()  # union-attr


def probe_untyped(conn):
    get_policy(conn, 7)  # arg-type
'''

#: The write behind #1501, given a conversation nobody asked about.
CONVERSATION_PROBE = '''\
from istota.config import Config
from istota.nextcloud.shares import create_talk_share
from istota.rooms.conversations import AskedConversation, PrivateConversation
from istota.skills import nextcloud


async def post(client, token: str) -> None: ...


def probe(config: Config, token: str, asked: AskedConversation, private: PrivateConversation) -> None:
    create_talk_share(config, token, path="/a.txt")  # arg-type
    create_talk_share(config, nextcloud._postable_conversation(token), path="/a.txt")  # arg-type
    nextcloud._post_into(token, post)  # arg-type
    nextcloud._change_conversation(asked, post)  # arg-type
    create_talk_share(config, asked, path="/a.txt")
    nextcloud._post_into(private, post)
    nextcloud._change_conversation(private, post)
'''


def _config() -> dict:
    with PYPROJECT.open("rb") as fh:
        return tomllib.load(fh)


def _reported(output: str) -> set[tuple[int, str]]:
    return {
        (int(line), code)
        for line, code in re.findall(r"probe\.py:(\d+): error: .*\[([a-z-]+)\]", output)
    }


def _expected(source: str) -> set[tuple[int, str]]:
    return {
        (number, match.group(1))
        for number, line in enumerate(source.splitlines(), 1)
        if (match := re.search(r"  # ([a-z-]+)$", line))
    }


@pytest.fixture(scope="module")
def run_probe(tmp_path_factory):
    def run(source: str) -> set[tuple[int, str]]:
        work = tmp_path_factory.mktemp("types")
        probe = work / "probe.py"
        probe.write_text(source)
        env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "PY_COLORS")}
        done = subprocess.run(
            [sys.executable, "-m", "mypy", "--config-file", str(PYPROJECT),
             "--cache-dir", str(work / "cache"), "--no-pretty", str(probe)],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=300,
        )
        assert done.returncode in (0, 1), done.stdout + done.stderr
        return _reported(done.stdout)

    return run


@pytest.mark.parametrize("source", [PROBE, CONVERSATION_PROBE], ids=["packages", "conversations"])
def test_a_wrong_argument_is_reported(run_probe, source):
    assert _expected(source)
    assert run_probe(source) == _expected(source)


def test_the_security_packages_are_covered_as_directories():
    files = _config()["tool"]["mypy"]["files"]
    assert {"src/istota/sandbox", "src/istota/credentials", "src/istota/rooms",
            "src/istota/skills/nextcloud"} <= set(files)
    assert all((REPO / path).is_dir() for path in files), files


def test_untyped_bodies_are_checked_and_a_suppression_names_its_code():
    settings = _config()["tool"]["mypy"]
    assert settings["check_untyped_defs"] is True
    assert settings["warn_unused_ignores"] is True
    assert "ignore-without-code" in settings["enable_error_code"]


def test_mypy_is_pinned_exactly_in_the_dev_group():
    pins = [r for r in _config()["dependency-groups"]["dev"] if r.startswith("mypy")]
    assert len(pins) == 1 and re.fullmatch(r"mypy==\d+\.\d+\.\d+", pins[0]), pins


@pytest.mark.parametrize("path", ["AGENTS.md", "docs/development/testing.md", "scripts/setup.sh"])
def test_the_documented_verification_names_it(path):
    assert "uv run mypy" in (REPO / path).read_text()
