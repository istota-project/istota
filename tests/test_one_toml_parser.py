"""One parser reads every TOML file istota takes: `tomli`, for TOML 1.1 (#1520).

The daemon's loader read TOML 1.1 while the config editor, `istota apply` and
others read 1.0, so a file the daemon ran on was refused or taken for empty
elsewhere. What istota writes stays TOML 1.0, which the host's own Python reads.
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import tomllib
from pathlib import Path

import pytest

from istota import apply, heartbeat, scheduler, setup_wizard
from istota.assignments import validators
from istota.config import Config, load_config
from istota.config_editor import backup, check, edits, handoff, secrets
from istota.config_editor.secrets import SENTINEL
from istota.lib import toml_write
from istota.maintenance import workspace_localize
from istota.webui import admin_config_view

SRC = Path(__file__).resolve().parent.parent / "src" / "istota"

PARSERS = {"tomllib", "tomli", "toml", "tomlkit", "pytoml", "rtoml", "qtoml"}

#: Functions that read TOML with another parser than `tomli`, each with why.
EXCEPTIONS = {
    ("scheduler.py", "_vpn_turned_off"):
        "it answers how the host's tomllib reads config.toml, and the host cannot import tomli",
}

#: Every form TOML 1.1 added, in a config the daemon loads. Two of the values
#: are credentials, one of them under a key written with an escape.
CONFIG_11 = (
    "# kept by hand\n"
    'bot_name = "Bot \\x41"\n'
    "[models.aliases]\n"
    'quick = {model = "example-model", effort = "low",}\n'
    "[email]\n"
    'imap_host = "old.example.org"\n'
    '"imap\\x5fpassword" = "INLINE\\x2dSECRET"\n'
    "[brain.native]\n"
    "extra_headers = {\n"
    '  "x-tenant" = "HEADER\\eSECRET", # a comment\n'
    "}\n"
)
DOCUMENT_11 = {
    "bot_name": "Bot A",
    "models": {"aliases": {"quick": {"model": "example-model", "effort": "low"}}},
    "email": {"imap_host": "old.example.org", "imap_password": "INLINE-SECRET"},
    "brain": {"native": {"extra_headers": {"x-tenant": "HEADER\x1bSECRET"}}},
}
SECRET_TEXTS = ("INLINE", "HEADER")


def _parser_uses(tree: ast.AST) -> set[tuple[str, str]]:
    """`(enclosing function, parser)` for every import and every use of a parser."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, inside: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inside = node.name
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]] if node.level == 0 else []
        elif isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            names = [node.args[0].value] if called in ("import_module", "__import__") else []
        else:
            names = []
        found.update((inside, name) for name in names if name in PARSERS)
        for child in ast.iter_child_nodes(node):
            visit(child, inside)

    visit(tree, "")
    return found


def test_only_tomli_reads_toml_under_src():
    seen, wrong = set(), []
    for path in sorted(SRC.rglob("*.py")):
        name = path.relative_to(SRC).as_posix()
        for function, parser in _parser_uses(ast.parse(path.read_text(encoding="utf-8"))):
            if parser == "tomli":
                continue
            if (name, function) in EXCEPTIONS:
                seen.add((name, function))
            elif function or not any(file == name for file, _ in EXCEPTIONS):
                wrong.append(f"{name}: {parser} in {function or 'the module'}")
    assert wrong == [], "import tomli: a second parser accepts different files"
    assert seen == set(EXCEPTIONS), "an exception that no longer reads TOML: remove it"


@pytest.mark.parametrize("source", [
    "import tomllib\n",
    "def read():\n    import tomllib\n",
    "from tomllib import loads\n",
    "try:\n    import tomli\nexcept ImportError:\n    import tomllib as tomli\n",
    "import importlib\nimportlib.import_module('tomllib')\n",
])
def test_the_guard_sees_every_way_to_import_another(source):
    assert "tomllib" in {parser for _, parser in _parser_uses(ast.parse(source))}


@pytest.mark.skipif(sys.version_info >= (3, 15), reason="tomllib reads TOML 1.1 from Python 3.15 on")
def test_the_sample_is_toml_1_1_and_the_daemon_loads_it(tmp_path):
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(CONFIG_11)
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_11)
    config = load_config(path, apply_db_overlays=False)
    assert (config.bot_name, config.email.imap_password) == ("Bot A", "INLINE-SECRET")


# --- istota apply -------------------------------------------------------------


@pytest.fixture
def config_path(tmp_path) -> Path:
    path = tmp_path / "config" / "config.toml"
    path.parent.mkdir()
    path.write_text(CONFIG_11)
    return path


def test_a_plan_with_the_same_values_leaves_the_file_as_written(config_path):
    plan = apply.plan_config(DOCUMENT_11, config_path)
    assert not plan.changed
    assert config_path.read_text() == CONFIG_11


def test_a_plan_changes_one_key_and_writes_toml_1_0(config_path):
    document = {**DOCUMENT_11, "bot_name": "Other"}
    plan = apply.plan_config(document, config_path, backup=1)
    changed = [line for line in plan.diff if line[:1] in "+-" and line[:3] not in ("+++", "---")]
    assert changed == ['-bot_name = "Bot A"', '+bot_name = "Other"']
    assert not any(text in "\n".join(plan.diff) for text in SECRET_TEXTS)
    plan.write()
    assert tomllib.loads(config_path.read_text()) == document
    [kept] = config_path.parent.glob("config.toml.bak.*")
    assert kept.read_text() == CONFIG_11


def test_a_plan_is_read_with_toml_1_1(tmp_path):
    path = tmp_path / "plan.toml"
    path.write_text('config = {\n  bot_name = "Bot \\x41",\n}\n')
    assert apply.load_plan(path) == {"config": {"bot_name": "Bot A"}}


def test_a_plan_that_does_not_parse_says_where_and_quotes_nothing(tmp_path):
    path = tmp_path / "plan.toml"
    path.write_text('[config]\nimap_password = "HUNTER" "TWO"\n')
    with pytest.raises(apply.PlanError) as refused:
        apply.load_plan(path)
    assert "line 2, column" in str(refused.value)
    assert "HUNTER" not in str(refused.value)


def test_a_moved_credential_is_scrubbed_from_a_copy_in_toml_1_1():
    scrubbed = apply.scrubbed_config(CONFIG_11.encode(), {"ISTOTA_EMAIL_IMAP_PASSWORD": "in-its-file"})
    assert scrubbed is not None
    text = scrubbed.decode()
    assert "INLINE" not in text
    assert "imap_password" not in tomllib.loads(text)["email"]


# --- the config editor --------------------------------------------------------


def _preview(current: str, change_set: dict) -> edits.Preview:
    async def run_check(document, **kwargs):
        return apply.CheckResult()

    return asyncio.run(edits.preview(
        current, change_set, config=Config(admin_users={"alice"}, db_path=Path("/nonexistent/istota.db")),
        acting_admin="alice", run_check=run_check, environ={},
    ))


@pytest.mark.parametrize("change_set", [
    {"ops": [{"op": "set", "path": ["bot_name"], "value": "Other"}]},
    {"raw": CONFIG_11.replace("Bot \\x41", "Other")},
    {"raw": CONFIG_11.replace("Bot \\x41", "Other").replace("INLINE\\x2dSECRET", SENTINEL)},
])
def test_an_edit_keeps_every_credential_and_shows_none(change_set):
    found = _preview(CONFIG_11, change_set)
    assert found.errors == []
    assert found.changed_keys == 1
    assert found.inline_secrets == {}
    shown = json.dumps(found.as_json()) + found.document_toml
    assert not any(text in shown for text in SECRET_TEXTS)
    stored = tomllib.loads(found.document_toml)
    assert stored["email"]["imap_password"] == SENTINEL
    assert stored["brain"]["native"]["extra_headers"] == {"x-tenant": SENTINEL}


def test_the_request_of_an_edit_reaches_the_host_whole():
    found = _preview(CONFIG_11, {"ops": [{"op": "set", "path": ["bot_name"], "value": "Other"}]})
    taken = type("Taken", (), {
        "id": 1, "document_toml": found.document_toml, "secrets": {}, "admins": None, "moves": [],
    })()
    plan, _files, _claude_code = handoff.build(taken, edits.apply_raw(CONFIG_11), {})
    assert plan["config"] == {**DOCUMENT_11, "bot_name": "Other"}


def test_a_new_credential_with_an_escape_is_sealed_and_not_shown():
    raw = CONFIG_11.replace("INLINE\\x2dSECRET", "BRAND\\x2dNEW")
    found = _preview(CONFIG_11, {"raw": raw})
    assert found.inline_secrets == {"email.imap_password": "BRAND-NEW"}
    assert "BRAND" not in json.dumps(found.as_json()) + found.document_toml
    raw = CONFIG_11.replace("HEADER\\eSECRET", "BRAND\\eNEW")
    found = _preview(CONFIG_11, {"raw": raw})
    assert "BRAND" not in json.dumps(found.as_json()) + found.document_toml


def test_the_view_shows_a_toml_1_1_file_without_its_credentials():
    shown = admin_config_view.build_config_view(Config(), document=CONFIG_11)
    assert tomllib.loads(shown["raw_toml"])["bot_name"] == "Bot A"
    assert tomllib.loads(shown["raw_toml"])["email"]["imap_password"] == SENTINEL
    assert shown["has_comments"]
    assert not any(text in json.dumps(shown, default=str) for text in SECRET_TEXTS)


def test_the_current_file_is_checked_rather_than_called_broken(monkeypatch):
    seen = []

    async def run_check(document, **kwargs):
        seen.append(document)
        return apply.CheckResult()

    monkeypatch.setattr(check, "run_check", run_check)
    check.forget_cached()
    try:
        assert asyncio.run(check.check_current(CONFIG_11, "digest-11")).error is None
        assert seen == [DOCUMENT_11]
        broken = asyncio.run(check.check_current("x = = 1\n", "digest-broken"))
    finally:
        check.forget_cached()
    assert "does not parse" in broken.error and "line 1" in broken.error


def test_an_uploaded_file_in_toml_1_1_with_a_credential_is_still_refused():
    with pytest.raises(backup.BackupError) as refused:
        backup.read_plain_backup(CONFIG_11.encode())
    assert refused.value.code == "plaintext_secrets"


@pytest.mark.parametrize("segment", ["a\n", "a\n\n", "line\nbreak"])
def test_a_key_with_a_line_break_is_written_quoted(segment):
    """`$` also matches before a last newline, so `a\\n` was written as a bare key."""
    assert tomllib.loads(toml_write.dumps({segment: {segment: 1}})) == {segment: {segment: 1}}
    assert secrets.parse_label(secrets.label((segment, "b"))) == (segment, "b")


# --- the other readers --------------------------------------------------------


def test_heartbeat_checks_in_toml_1_1_run():
    text = '```toml\n[[checks]]\nname = "\\x61"\ntype = "url-health"\nconfig = {url = "https://example.com",}\n```\n'
    assert heartbeat.heartbeat_document_errors(text, "alice") == []
    _settings, checks = heartbeat.parse_heartbeat_text(text, "alice")
    assert [item.name for item in checks] == ["a"]
    broken = heartbeat.heartbeat_document_errors("```toml\n[[checks]\n```\n", "alice")
    assert len(broken) == 1 and "TOML error" in broken[0]


def test_the_prompt_files_of_a_cron_file_in_toml_1_1_are_watched():
    block = '[[jobs]]\nname = "\\x61"\nprompt_file = "/Users/alice/prompts/a.md"\n'
    doc = type("Doc", (), {"block": block})()
    assert scheduler._cron_prompt_dirs(Config(), "alice", doc) == ["/Users/alice/prompts"]
    doc.block = "[[jobs]\n"
    assert scheduler._cron_prompt_dirs(Config(), "alice", doc) == []


def test_an_assignment_accepts_a_toml_1_1_file():
    assert validators._file_parses("a = {b = 1,}\n", "toml").status == "passing"
    assert validators._file_parses("a = = 1\n", "toml").status == "failing"


def test_setup_starts_again_from_a_toml_1_1_file(config_path):
    assert setup_wizard.prior_answers(config_path.parent.parent, None) is not None
    config_path.write_text("x = = 1\n")
    with pytest.raises(setup_wizard.PriorConfigUnreadable):
        setup_wizard.prior_answers(config_path.parent.parent, None)


def test_a_workspace_move_rewrites_a_toml_1_1_file():
    text = 'workspace_mount_path = "/mnt/shared"\nnextcloud = {url = "https://cloud.example.com",}\n'
    new = workspace_localize.localized_config_text(text, "/data/workspace", {})
    assert tomllib.loads(new)["workspace_path"] == "/data/workspace"
    with pytest.raises(workspace_localize.LocalizeRefused, match="does not parse"):
        workspace_localize.localized_config_text("x = = 1\n", "/data/workspace", {})
