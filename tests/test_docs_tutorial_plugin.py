"""The plugin lesson works as printed: its files, its commands and its answers.

The files are read out of `docs/tutorials/first-plugin.md`, laid out as an
installed wheel would be, and taken through the loader, the tree check and the
program. The skeleton in the how-to guide goes through the same.
"""

from __future__ import annotations

import importlib.metadata
import json
import logging
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

from istota import cli, doctor
from istota.config import load_config
from istota.lib import skill_module
from istota.llm.providers import provider_key_variable
from istota.skills._loader import _reset_plugin_cache, discover_plugin_skills

ROOT = Path(__file__).resolve().parent.parent
LESSON = ROOT / "docs" / "tutorials" / "first-plugin.md"
GUIDE = ROOT / "docs" / "how-to" / "extend" / "write-a-plugin.md"


def lesson() -> str:
    return LESSON.read_text(encoding="utf-8")


def blocks(text: str) -> list[tuple[str, str, str]]:
    """Every fenced block as (the line above it, language, body)."""
    found = []
    for match in re.finditer(r"^( *)```(\w+)\n(.*?)^\1```$", text, re.M | re.S):
        above = text[:match.start()].rstrip().splitlines()[-1]
        found.append((above, match[2], textwrap.dedent(match[3])))
    return found


def files_of(page: Path) -> dict[str, str]:
    """The files a page has the reader write, by name without folders."""
    named = {}
    for above, _, body in blocks(page.read_text(encoding="utf-8")):
        name = re.search(r"(?:Save this as|\bWrite) `([^`]+)`(?:, the same for every plugin)?:$", above)
        if name:
            named[name[1].rsplit("/", 1)[-1]] = body
    assert set(named) == {"pyproject.toml", "skill.md", "__init__.py", "__main__.py"}
    return named


def bash(marker: str) -> str:
    """The one bash block of the lesson that has `marker`."""
    found = [body for _, language, body in blocks(lesson()) if language == "bash" and marker in body]
    assert len(found) == 1, (marker, len(found))
    return found[0]


def install(page: Path, site: Path) -> importlib.metadata.PathDistribution:
    """The page's package in `site`, with the metadata its pyproject makes."""
    files = files_of(page)
    project = tomllib.loads(files.pop("pyproject.toml"))["project"]
    assert project["dependencies"] == []
    [(skill, package)] = project["entry-points"][skill_module.PLUGIN_GROUP].items()
    (site / package).mkdir(parents=True)
    for name, body in files.items():
        (site / package / name).write_text(body, encoding="utf-8")
    info = site / f"{project['name'].replace('-', '_')}-{project['version']}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {project['name']}\nVersion: {project['version']}\n")
    (info / "entry_points.txt").write_text(f"[{skill_module.PLUGIN_GROUP}]\n{skill} = {package}\n")
    return importlib.metadata.PathDistribution(info)


@pytest.fixture(params=[LESSON, GUIDE], ids=["lesson", "guide"])
def installed(request, tmp_path, monkeypatch):
    site = tmp_path / "site"
    dist = install(request.param, site)
    monkeypatch.syspath_prepend(str(site))
    _reset_plugin_cache()
    yield request.param, site, dist
    _reset_plugin_cache()


def test_the_package_on_the_page_is_one_the_sync_and_the_loader_accept(installed):
    page, site, dist = installed
    assert skill_module.check_tree(site) == []
    plugins, problems = discover_plugin_skills(list(dist.entry_points))
    assert problems == []
    [meta] = plugins.values()
    assert meta.cli
    if page == LESSON:
        assert f"says `{doctor._plugin_line('wordcount', meta)}`" in lesson()
    else:
        [secret] = meta.env_specs
        assert secret.sensitive


@pytest.fixture
def reader(tmp_path):
    """The lesson's folder, with the poem written by the lesson's own command."""
    install(LESSON, tmp_path / "site")
    subprocess.run(["bash", "-c", bash("poem.txt <<'EOF'")], cwd=tmp_path, check=True)
    return tmp_path


def run_line(folder: Path, line: str) -> subprocess.CompletedProcess:
    """One command line of the page, with this Python as the reader's."""
    shell = f'python() {{ "{sys.executable}" -P "$@"; }}\n{line}'
    env = {"PATH": os.environ["PATH"], "HOME": str(folder), "PYTHONPATH": str(folder / "site")}
    return subprocess.run(["bash", "-c", shell], cwd=folder, env=env, capture_output=True, text=True)


def count_line() -> str:
    [line] = [x for x in bash("uv pip install -e").splitlines() if "wordcount_plugin count" in x]
    return line


def test_the_program_prints_what_the_page_shows(reader):
    [shown] = [body for _, language, body in blocks(lesson()) if language == "json"]
    ran = run_line(reader, count_line())
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout == shown
    assert json.loads(shown) == {"status": "ok", "words": 24, "seconds": 12}
    assert "It says 24 words and 12 seconds." in lesson()


def test_the_program_refuses_the_file_the_page_says_it_refuses(reader):
    ran = run_line(reader, bash("/etc/hosts"))
    assert ran.returncode == 1
    assert json.loads(ran.stdout)["status"] == "error"
    assert ran.stdout.rstrip().endswith('"reason": "host_path_refused"}')


def test_the_change_at_the_end_gives_the_number_on_the_page(reader):
    name, old, new = re.search(
        r"change the (?P<old>\d+) in `(?P<name>\w+)` to (?P<new>\d+)", lesson()).group("name", "old", "new")
    program = reader / "site" / "wordcount_plugin" / "__init__.py"
    source = program.read_text(encoding="utf-8")
    assert source.count(f"{name} = {old}\n") == 1
    program.write_text(source.replace(f"{name} = {old}\n", f"{name} = {new}\n"), encoding="utf-8")
    seconds = json.loads(run_line(reader, count_line()).stdout)["seconds"]
    assert f"there is a {seconds} behind `seconds` in the JSON, and the answer says {seconds} seconds" in lesson()


def test_the_settings_on_the_page_are_ones_the_config_reads(tmp_path, monkeypatch, caplog):
    for name in [n for n in os.environ if n.startswith("ISTOTA_")]:
        monkeypatch.delenv(name)
    (tmp_path / "istota" / "config").mkdir(parents=True)
    written = bash("config.toml <<EOF").split("\nexport ")[0]
    subprocess.run(["bash", "-c", written], cwd=tmp_path, check=True)
    with caplog.at_level(logging.WARNING):
        config = load_config(tmp_path / "istota" / "config" / "config.toml")
    assert [r.message for r in caplog.records if "unrecognised" in r.message] == []
    assert config.security.skill_proxy_enabled is False
    inside = (config.db_path, config.module_data_dir, config.temp_dir, config.workspace_path, config.skills_dir)
    assert all(Path(path).is_relative_to(tmp_path) for path in inside), inside
    assert (config.skills_dir.parent / "persona.md").relative_to(tmp_path / "istota") == Path("config/persona.md")
    assert set(config.users) == {"alice"}
    assert not config.security.sandbox_enabled and "**There is no sandbox here.**" in lesson()
    provider = config.brain.native.provider
    defaults = json.loads((ROOT / "src/istota/llm/data/setup_defaults.json").read_text(encoding="utf-8"))
    assert (config.brain.kind, config.brain.native.model) == ("native", defaults[provider])
    assert f"read -rs {provider_key_variable(provider)}\n" in bash("read -rs")
    assert f"export {provider_key_variable(provider)}\n" in bash("istota repl")


def test_the_conversation_looks_as_the_lesson_says():
    session = (ROOT / "src/istota/repl/session.py").read_text(encoding="utf-8")
    terminal = (ROOT / "src/istota/repl/terminal.py").read_text(encoding="utf-8")
    assert "It says `user=alice` and waits behind a `»`" in lesson()
    assert 'user={user_id}' in session and 'input_fn("» ")' in session
    assert "with `▸` stands for" in lesson() and "▸ {desc}" in terminal
    assert "type `/exit`" in lesson() and "/exit, /quit" in session


def test_the_commands_of_the_lesson_exist():
    parser = cli.build_parser()
    lines = [x for _, language, body in blocks(lesson()) if language == "bash" for x in body.splitlines()]
    called = [x.split()[1:] for x in lines if x.startswith("istota ") and x != "istota --version"]
    assert called == [["init"], ["doctor", "--only", "skills.plugins"], ["repl"]]
    for args in called:
        parser.parse_args(args)
    assert "skills.plugins" in dict(doctor.CHECKS)


def test_the_checkout_is_installed_with_what_the_lesson_needs():
    extra, python = re.search(r"uv sync --extra (\w+) --python ([\d.]+)", lesson()).groups()
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["optional-dependencies"]
    assert "istota[email]" in extras[extra], "a config with a user imports the mail transport"
    wanted = tomllib.loads(files_of(LESSON)["pyproject.toml"])["project"]["requires-python"]
    assert wanted == f">={python}"
