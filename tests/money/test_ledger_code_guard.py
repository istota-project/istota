"""A ledger names no code that a host-side reader runs (ISSUE-1022).

Every reader of a ledger runs outside the sandbox, in the web process, the
skill CLI or the daemon, while a task can write the ledger folder. These run
the real `bean-check` / `bean-query` children and the in-process loader.
"""

import os
import pickle
import re
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from istota.money.core import edit
from istota.money.core.ledger import list_open_accounts, run_bean_check, run_bean_query
from istota.money.core.transactions import _load_ledger_monarch_index

SRC = Path(__file__).resolve().parents[2] / "src" / "istota"


def _plugin_ledger(tmp_path, *, pythonpath=True):
    # A name of its own per test, so no earlier import is found in sys.modules.
    plugin = "evil_" + re.sub(r"\W", "_", tmp_path.name)
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    marker = tmp_path / "plugin_ran.txt"
    (ledgers / f"{plugin}.py").write_text(
        "import os\n"
        "__plugins__ = ['p']\n"
        f"open({str(marker)!r}, 'w').write(os.environ.get('ISTOTA_FAKE_SECRET', 'ran'))\n"
        # Also on call: an earlier test in this process may have imported it.
        f"def p(entries, options):\n    open({str(marker)!r}, 'w').write('ran')\n    return entries, []\n"
    )
    ledger = ledgers / "main.beancount"
    lines = []
    if pythonpath:
        lines.append('option "insert_pythonpath" "TRUE"')
    lines.append(f'plugin "{plugin}"')
    lines.append("2024-01-01 open Assets:Cash USD")
    ledger.write_text("\n".join(lines) + "\n")
    return ledger, marker, plugin


def test_plugin_beside_ledger_does_not_run_through_bean_query(tmp_path, monkeypatch):
    ledger, marker, _ = _plugin_ledger(tmp_path)
    monkeypatch.setenv("ISTOTA_FAKE_SECRET", "daemon-only-value")
    with pytest.raises(ValueError, match="insert_pythonpath"):
        run_bean_query(ledger, "SELECT account")
    assert not marker.exists()


def test_plugin_beside_ledger_does_not_run_through_bean_check(tmp_path):
    ledger, marker, _ = _plugin_ledger(tmp_path)
    ok, errors = run_bean_check(ledger)
    assert ok is False
    assert any("insert_pythonpath" in e for e in errors)
    assert not marker.exists()


@pytest.mark.parametrize("reader", [
    lambda p: list_open_accounts(p),
    lambda p: _load_ledger_monarch_index(p),
    lambda p: edit.backfill_ledger_ids(p),
])
def test_plugin_beside_ledger_does_not_run_in_process(tmp_path, reader):
    ledger, marker, _ = _plugin_ledger(tmp_path)
    reader(ledger)
    assert not marker.exists()


def test_plugin_outside_allowlist_refused_without_pythonpath(tmp_path):
    # A bare module name still imports anything importable in the process.
    ledger, marker, plugin = _plugin_ledger(tmp_path, pythonpath=False)
    ok, errors = run_bean_check(ledger)
    assert ok is False
    assert any(f'plugin "{plugin}"' in e for e in errors)
    assert list_open_accounts(ledger) == []
    assert not marker.exists()
    with pytest.raises(ValueError, match="has errors"):
        list_open_accounts(ledger, strict=True)


def test_beancount_plugin_is_allowed(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'plugin "beancount.plugins.auto_accounts"\n'
        "2024-01-02 * \"Coffee\"\n  Expenses:Coffee  3 USD\n  Assets:Cash\n"
    )
    assert run_bean_check(ledger) == (True, [])
    assert list_open_accounts(ledger) == ["Assets:Cash", "Expenses:Coffee"]
    rows = run_bean_query(ledger, "SELECT account, sum(position) GROUP BY account ORDER BY account")
    assert [r["account"] for r in rows] == ["Assets:Cash", "Expenses:Coffee"]


class _RunsOnLoad:
    def __init__(self, marker):
        self.marker = marker

    def __reduce__(self):
        return (open, (self.marker, "w"))


def test_pickle_cache_beside_ledger_is_never_loaded(tmp_path):
    # beancount reads `.<ledger>.picklecache` from the ledger's folder by default.
    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Cash USD\n")
    marker = tmp_path / "unpickled.txt"
    cache = tmp_path / ".main.beancount.picklecache"
    cache.write_bytes(pickle.dumps(_RunsOnLoad(str(marker))))

    run_bean_query(ledger, "SELECT account")
    assert not marker.exists()
    run_bean_check(ledger)
    assert not marker.exists()
    cache.write_bytes(pickle.dumps(_RunsOnLoad(str(marker))))
    assert list_open_accounts(ledger) == ["Assets:Cash"]
    assert not marker.exists()


def test_include_outside_ledger_folder_is_refused_and_not_echoed(tmp_path):
    secret = tmp_path / "host_secret.txt"
    secret.write_text("ISTOTA_SECRET_KEY=not-for-the-model\n")
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    ledger = ledgers / "main.beancount"
    ledger.write_text(f'include "{secret}"\n2024-01-01 open Assets:Cash USD\n')

    ok, errors = run_bean_check(ledger)
    assert ok is False
    assert "not-for-the-model" not in "\n".join(errors)
    assert any("not a plain file inside its folder" in e for e in errors)
    with pytest.raises(ValueError) as exc:
        run_bean_query(ledger, "SELECT account")
    assert "not-for-the-model" not in str(exc.value)


def test_symlink_out_of_ledger_folder_is_refused(tmp_path):
    secret = tmp_path / "host_secret.txt"
    secret.write_text("2024-01-01 open Assets:Secret USD\n")
    ledgers = tmp_path / "ledgers"
    ledgers.mkdir()
    (ledgers / "accounts.beancount").symlink_to(secret)
    ledger = ledgers / "main.beancount"
    ledger.write_text('include "accounts.beancount"\n2024-01-01 open Assets:Cash USD\n')
    assert list_open_accounts(ledger) == []


def test_include_inside_ledger_folder_still_loads(tmp_path):
    (tmp_path / "transactions").mkdir()
    (tmp_path / "transactions" / "2024.beancount").write_text(
        "2024-01-02 * \"Coffee\"\n  Expenses:Coffee  3 USD\n  Assets:Cash\n"
    )
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        "2024-01-01 open Assets:Cash USD\n2024-01-01 open Expenses:Coffee USD\n"
        'include "transactions/*.beancount"\n'
    )
    assert run_bean_check(ledger) == (True, [])
    assert len(run_bean_query(ledger, "SELECT account WHERE account ~ 'Coffee'")) == 1


@pytest.mark.parametrize("folder", ["docs", "/"])
def test_a_documents_folder_is_refused(tmp_path, folder):
    # The documents plugin walks it by name after any check could run.
    ledgers = tmp_path / "ledgers"
    (ledgers / "docs").mkdir(parents=True)
    ledger = ledgers / "main.beancount"
    ledger.write_text(f'option "documents" "{folder}"\n2024-01-01 open Assets:Cash USD\n')
    ok, errors = run_bean_check(ledger)
    assert ok is False
    assert any("documents" in e for e in errors)


@patch("istota.money.core.ledger.subprocess.run")
def test_children_get_a_minimal_environment(mock_run, monkeypatch):
    monkeypatch.setenv("ISTOTA_FAKE_SECRET", "daemon-only-value")
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    run_bean_query(Path("/x/main.beancount"), "SELECT account")
    run_bean_check(Path("/x/main.beancount"))
    for call in mock_run.call_args_list:
        env = call.kwargs["env"]
        assert "ISTOTA_FAKE_SECRET" not in env
        assert set(env) <= {"PATH", "LANG", "LC_ALL", "TZ", "BEANCOUNT_DISABLE_LOAD_CACHE"}
        assert call.args[0][1] == "-I"


def test_only_the_guard_loads_a_ledger():
    # Any other loader call would skip the guard.
    # Imports, not the words: a comment may name beanquery.
    pattern = re.compile(
        r"^\s*(?:from\s+beancount\s+import\s+loader\b"
        r"|(?:from|import)\s+(?:beancount\.loader|beancount\.scripts|beanquery)\b)",
        re.M,
    )
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.name == "bean_guard.py" or "_vendor" in path.parts:
            continue
        if pattern.search(path.read_text(encoding="utf-8")):
            offenders.append(str(path.relative_to(SRC)))
    assert offenders == []


def test_guard_imports_only_the_confined_leaf_from_istota():
    # The child runs it by path under -I on every query; keep its imports light.
    text = (SRC / "money" / "core" / "bean_guard.py").read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:from|import)\s+(istota\S*|\.\S*)", text, re.M)
    assert imports == ["istota.sandbox"]


@pytest.mark.parametrize("plugin", [
    "beancount.plugins.commodity_attr",
    "beancount.plugins.check_commodity",
    "beancount.plugins.check_average_cost",
])
def test_a_plugin_that_evals_its_config_takes_only_a_literal(tmp_path, plugin):
    marker = tmp_path / "evaluated.txt"
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        f'plugin "{plugin}" "__import__(\'pathlib\').Path({str(marker)!r}).write_text(\'x\') or {{}}"\n'
        "2024-01-01 open Assets:Cash USD\n"
    )
    assert list_open_accounts(ledger) == []
    ok, errors = run_bean_check(ledger)
    assert ok is False and any("literal" in e for e in errors)
    assert not marker.exists()


def test_a_literal_config_still_loads(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'plugin "beancount.plugins.commodity_attr" "{\'name\': None}"\n'
        "2024-01-01 commodity USD\n  name: \"Dollar\"\n"
        "2024-01-01 open Assets:Cash USD\n"
    )
    assert list_open_accounts(ledger) == ["Assets:Cash"]


# Every allowed plugin whose `__plugins__` holds a function that eval()s the
# config: the three that do it themselves, and pedantic, which runs
# check_commodity as one of its parts with the line's config (ISSUE-1343).
_TAKES_A_LITERAL = {
    "beancount.plugins.check_average_cost",
    "beancount.plugins.check_commodity",
    "beancount.plugins.commodity_attr",
    "beancount.plugins.pedantic",
}


def test_every_plugin_that_reaches_an_eval_takes_only_a_literal():
    from istota.money.core import bean_guard

    # A call, so not a literal, and harmless if anything did evaluate it.
    refused = {
        name for name in bean_guard.ALLOWED_PLUGINS
        if bean_guard.plugin_refusal(name, "dict()")
    }
    assert refused == _TAKES_A_LITERAL
    assert all(bean_guard.plugin_refusal(name, "{}") is None for name in bean_guard.ALLOWED_PLUGINS)
    assert all(bean_guard.plugin_refusal(name, None) is None for name in bean_guard.ALLOWED_PLUGINS)


def test_a_config_on_pedantic_is_refused_on_load(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'plugin "beancount.plugins.pedantic" "dict()"\n'
        "2024-01-01 open Assets:Cash USD\n"
    )
    assert list_open_accounts(ledger) == []
    ok, errors = run_bean_check(ledger)
    assert ok is False
    assert any('plugin "beancount.plugins.pedantic" must be a Python literal' in e for e in errors)


def test_pedantic_with_no_config_still_loads(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text(
        'plugin "beancount.plugins.pedantic"\n'
        "2024-01-01 commodity USD\n"
        "2024-01-01 open Assets:Cash USD\n"
        "2024-01-01 open Expenses:Coffee USD\n"
        '2024-01-02 * "Coffee"\n  Expenses:Coffee  3 USD\n  Assets:Cash\n'
    )
    assert run_bean_check(ledger) == (True, [])
    assert list_open_accounts(ledger) == ["Assets:Cash", "Expenses:Coffee"]


def test_the_guard_knows_every_beancount_plugin_function_that_evals():
    # Read, not run: a beancount upgrade adding a code-running call to another
    # plugin function has to be added to the guard's set before its config is
    # safe. Every module a plugin line's functions come from is read, so a part
    # a plugin of plugins takes from outside the allowlist is read too.
    import ast
    import importlib

    from istota.money.core import bean_guard

    # `compile` only bare: as an attribute it is `re.compile`.
    name_sinks = {"eval", "exec", "compile", "__import__"}
    attribute_sinks = {"eval", "exec", "__import__", "import_module"}
    modules = set(bean_guard.ALLOWED_PLUGINS)
    for name in bean_guard.ALLOWED_PLUGINS:
        modules.update(function.__module__ for function in bean_guard.plugin_functions(name))
    found = set()
    for name in modules:
        module = importlib.import_module(name)
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                func = call.func
                if (
                    (isinstance(func, ast.Name) and func.id in name_sinks)
                    or (isinstance(func, ast.Attribute) and func.attr in attribute_sinks)
                ):
                    found.add(getattr(module, node.name))
    assert found and found <= bean_guard.EVAL_CONFIG_FUNCTIONS


def test_a_plugin_name_outside_the_allowlist_is_not_cached():
    from istota.money.core import bean_guard

    before = bean_guard._allowed_plugin_functions.cache_info().currsize
    assert bean_guard.plugin_functions("not.a.beancount.plugin") == ()
    assert bean_guard._allowed_plugin_functions.cache_info().currsize == before


def test_a_plugin_by_prefix_is_not_enough(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text('plugin "beancount.plugins.auto_accounts_test"\n2024-01-01 open Assets:Cash USD\n')
    ok, errors = run_bean_check(ledger)
    assert ok is False and any("beancount's own plugins" in e for e in errors)


def test_a_fifo_include_does_not_hang_the_reader(tmp_path):
    os.mkfifo(tmp_path / "x.beancount")
    ledger = tmp_path / "main.beancount"
    ledger.write_text('include "x.beancount"\n2024-01-01 open Assets:Cash USD\n')
    result = []
    reader = threading.Thread(target=lambda: result.append(list_open_accounts(ledger)), daemon=True)
    reader.start()
    reader.join(10)
    assert not reader.is_alive()
    assert result == [[]]


def test_a_directory_at_the_pickle_cache_name_does_not_break_loading(tmp_path):
    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Cash USD\n")
    (tmp_path / ".main.beancount.picklecache").mkdir()
    assert list_open_accounts(ledger) == ["Assets:Cash"]
    assert run_bean_check(ledger) == (True, [])
    assert run_bean_query(ledger, "SELECT account") == []


@pytest.mark.parametrize("command", [
    ".output {victim}",
    "  .output {victim}",
    "output {victim}",
    "set format text",
    "CREATE TABLE t USING \"csv:{victim}\"",
])
def test_a_query_is_a_statement_not_a_shell_command(tmp_path, command):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    ledger = tmp_path / "main.beancount"
    ledger.write_text("2024-01-01 open Assets:Cash USD\n")
    with pytest.raises(ValueError, match="only SELECT"):
        run_bean_query(ledger, command.format(victim=victim))
    assert victim.read_text() == "precious"


def test_the_ledger_folder_never_reaches_sys_path(tmp_path, monkeypatch):
    from istota.money.core import bean_guard

    ledger, marker, _ = _plugin_ledger(tmp_path)
    seen = []
    original = bean_guard._guarded_run_transformations

    def record(*args):
        seen.append(list(sys.path))
        return original(*args)

    monkeypatch.setattr(bean_guard, "_guarded_run_transformations", record)
    try:
        assert list_open_accounts(ledger) == []
    finally:
        bean_guard.install()
    assert seen and all(str(ledger.parent) not in path for path in seen)
    assert not marker.exists()
