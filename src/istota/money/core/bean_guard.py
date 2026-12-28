"""Load a beancount ledger without running code the ledger names (ISSUE-1022).

Every reader of a ledger runs host-side, outside the sandbox, while a task can
write the ledger's folder. beancount would run code from there, or read past
it, in five ways, and this module shuts each where beancount acts on it:

- ``option "insert_pythonpath"`` puts the ledger's folder on ``sys.path`` and
  ``plugin "<name>"`` imports ``<name>``. ``aggregate_options_map`` is wrapped
  so the folder never reaches ``sys.path``, and the ledger is refused.
- a plugin is one of beancount's own, by exact name. A plugin line's config
  goes to every function in that plugin's ``__plugins__``, and three of those
  functions ``eval()`` it, so the config of any plugin that runs one (theirs,
  and ``pedantic``, which runs ``check_commodity``) must be a Python literal.
- the pickle cache, ``.<ledger>.picklecache`` beside the ledger, is unpickled
  on every load: the loader is pointed at its uncached function.
- every file the parser opens (the ledger, each ``include``) is opened through
  ``sandbox.confined`` from the top-level ledger's folder: no link, no FIFO,
  nothing outside the folder, capped in size. A refused file's text is never
  parsed, so no error quotes it. ``.gpg`` and ``.asc`` are read as plain text.
- ``option "documents"`` walks folders by name after any check could run, so
  it is refused.

A refused ledger loads as no entries and one error. Run as a script it is
``bean-check`` or ``bean-query`` with the guard in place:
``python -I bean_guard.py check|query LEDGER ...``. A query must be one
statement of the query language, not a shell command (``.output`` writes a
file). ``serve LEDGER`` loads once and answers a query per line, for
``ledger_reader``. The script imports only the stdlib-only
``istota.sandbox.confined``.
"""

from __future__ import annotations

import ast
import functools
import glob
import importlib
import io
import json
import os
import sys
import threading
import time
import types
from pathlib import Path

from beancount import loader
from beancount.core import data
from beancount.parser import parser
from beancount.plugins import check_average_cost, check_commodity, commodity_attr

from istota.sandbox import confined

# beancount.plugins, less the three test helpers; `auto` imports two of these.
ALLOWED_PLUGINS = frozenset({
    "beancount.plugins.auto",
    "beancount.plugins.auto_accounts",
    "beancount.plugins.check_average_cost",
    "beancount.plugins.check_closing",
    "beancount.plugins.check_commodity",
    "beancount.plugins.check_drained",
    "beancount.plugins.close_tree",
    "beancount.plugins.coherent_cost",
    "beancount.plugins.commodity_attr",
    "beancount.plugins.currency_accounts",
    "beancount.plugins.implicit_prices",
    "beancount.plugins.leafonly",
    "beancount.plugins.noduplicates",
    "beancount.plugins.nounused",
    "beancount.plugins.onecommodity",
    "beancount.plugins.pedantic",
    "beancount.plugins.sellgains",
    "beancount.plugins.unique_prices",
})
# The plugin functions that pass their config string to eval(), whichever
# plugin line reaches them.
EVAL_CONFIG_FUNCTIONS = frozenset({
    check_average_cost.validate_average_cost,
    check_commodity.validate_commodity_directives,
    commodity_attr.validate_commodity_attr,
})
QUERY_STATEMENTS = frozenset({"select", "balances", "journal", "print"})
MAX_FILE_BYTES = 64 * 1024 * 1024
# A file changed this recently can change again without its timestamps showing
# it, on a filesystem that keeps them coarsely.
SETTLED_NS = 2_000_000_000

_original_parse_file = parser.parse_file
_original_aggregate = loader.aggregate_options_map
_original_run_transformations = loader.run_transformations
_NO_DECRYPTION = types.SimpleNamespace(is_encrypted_file=lambda _name: False)

# One load at a time per thread: the web process loads on a thread pool.
_load = threading.local()


def _refuse(reason: str) -> None:
    refusals = getattr(_load, "refusals", None)
    if refusals is not None:
        refusals.append(reason)


def _read_confined(filename: str) -> bytes | None:
    root = getattr(_load, "root", None)
    if root is None:
        _refuse("the ledger was loaded outside the guard")
        return None
    parts = confined.parts_below(filename, root)
    fd = confined.open_regular(root, parts) if parts else None
    if fd is None:
        _refuse(f'the ledger reads "{filename}", which is not a plain file inside its folder')
        return None
    with os.fdopen(fd, "rb") as handle:
        # Before the read, so an edit during it leaves a stat that no longer matches.
        st = os.fstat(fd)
        _load.files.append((filename, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        if time.time_ns() - max(st.st_mtime_ns, st.st_ctime_ns) < SETTLED_NS:
            _load.cacheable = False
        content = handle.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        _refuse(f'"{filename}" is larger than {MAX_FILE_BYTES // (1024 * 1024)} MiB')
        return None
    return content


def _confined_parse_file(file, report_filename=None, report_firstline=1, encoding=None, debug=False, **kw):
    if isinstance(file, io.IOBase):
        # parse_string, and the bytes this function read below.
        return _original_parse_file(file, report_filename, report_firstline, encoding, debug, **kw)
    filename = os.fspath(file)
    content = _read_confined(filename)
    if content is None:
        content = b""
    parsed = _original_parse_file(
        io.BytesIO(content), filename, report_firstline, encoding, debug, **kw,
    )
    if any(glob.has_magic(name) for name in parsed[2]["include"]):
        # A new file could match it, and no file read here would show that.
        _load.cacheable = False
    return parsed


def _aggregate_without_pythonpath(options_map, other_options_map):
    aggregated = _original_aggregate(options_map, other_options_map)
    if aggregated.get("pythonpath"):
        _refuse('the ledger sets option "insert_pythonpath", which is not allowed')
    aggregated["pythonpath"] = []
    return aggregated


def plugin_functions(name: str) -> tuple:
    """The functions beancount calls, each with the line's config, for an
    allowed plugin line naming ``name``; none for any other name.

    Resolved as ``loader.run_transformations`` resolves them: a plugin of
    plugins (``pedantic``, ``auto``) lists its parts' functions.
    """
    if name not in ALLOWED_PLUGINS:
        return ()
    return _allowed_plugin_functions(name)


# Only allowed names reach the cache, so a ledger's plugin names cannot grow it.
@functools.cache
def _allowed_plugin_functions(name: str) -> tuple:
    module = importlib.import_module(name)
    return tuple(
        getattr(module, function) if isinstance(function, str) else function
        for function in module.__plugins__
    )


def plugin_refusal(name: str, config: object) -> str | None:
    if name not in ALLOWED_PLUGINS:
        return f'the ledger loads plugin "{name}"; only beancount\'s own plugins are allowed'
    if config is not None and EVAL_CONFIG_FUNCTIONS.intersection(plugin_functions(name)):
        try:
            ast.literal_eval(config)
        except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
            return f'the config of plugin "{name}" must be a Python literal'
    return None


def _guarded_run_transformations(entries, parse_errors, options_map, log_timings):
    for name, config in options_map.get("plugin", []):
        reason = plugin_refusal(name, config)
        if reason:
            _refuse(reason)
    if options_map.get("documents"):
        _refuse('the ledger sets option "documents", which is not allowed')
    refusals = getattr(_load, "refusals", None)
    if refusals is None or refusals:
        reason = refusals[0] if refusals else "the ledger was loaded outside the guard"
        # Drops the parse errors too: they can quote what was read.
        meta = data.new_metadata(options_map.get("filename") or "<load>", 0)
        return [], [GuardRefusal(meta, reason)]
    return _original_run_transformations(entries, parse_errors, options_map, log_timings)


def install() -> None:
    """Put the guard into beancount for this process. Idempotent.

    ``_load_file`` is set directly rather than through ``initialize``, whose
    uncached form deletes the cache name and fails when that is a directory.
    """
    loader._load_file = loader._uncached_load_file
    loader.encryption = _NO_DECRYPTION
    loader.aggregate_options_map = _aggregate_without_pythonpath
    loader.run_transformations = _guarded_run_transformations
    parser.parse_file = _confined_parse_file


def _begin(path) -> None:
    _load.root = Path(os.path.dirname(os.path.abspath(os.fspath(path))))
    _load.refusals = []
    _load.files = []
    _load.cacheable = True


def _end() -> list[str]:
    refusals = getattr(_load, "refusals", None) or []
    _load.root = None
    _load.refusals = None
    return refusals


def load_ledger(path) -> tuple[list, list, dict]:
    """``beancount.loader.load_file`` with the guard in place."""
    install()
    _begin(path)
    try:
        return loader.load_file(os.path.abspath(os.fspath(path)))
    finally:
        _end()


class GuardRefusal(loader.LoadError):
    """The one error a load the guard refused returns, in place of its entries.

    A subclass so it still reads as a `LoadError` everywhere, and can be told
    apart from beancount's own: an include whose glob matches nothing, or a
    missing included file, is a `LoadError` too, on a ledger that was read.
    """

    __slots__ = ()


def is_refusal(error) -> bool:
    """Whether a load error means the guard refused the ledger and read nothing."""
    return isinstance(error, GuardRefusal)


def held_currencies(entries) -> dict:
    """Every currency a posting holds, with the date of its oldest posting."""
    held: dict = {}
    for entry in entries:
        if not isinstance(entry, data.Transaction):
            continue
        for posting in entry.postings:
            if posting.units is None or not isinstance(posting.units.currency, str):
                continue
            code = posting.units.currency
            held[code] = min(entry.date, held.get(code, entry.date))
    return held


def _facts(entries, errors, options) -> dict:
    """The first answer of ``serve``: `ledger_reader.LedgerFacts`, and the files read.

    ``files`` is None when their stats cannot show that the ledger changed: a
    wildcard include, a file still settling, or a load error (a missing
    include that later appears).
    """
    opens: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, data.Open):
            day = entry.date.isoformat()
            opens[entry.account] = min(day, opens.get(entry.account, day))
    cacheable = _load.cacheable and not any(isinstance(e, loader.LoadError) for e in errors)
    return {
        "facts": {
            "opens": opens,
            "operating_currency": (options.get("operating_currency") or [None])[0],
            "held": {code: day.isoformat() for code, day in held_currencies(entries).items()},
        },
        "files": _load.files if cacheable else None,
    }


def _format_inventory(renderer, value) -> str:
    """The positions an inventory holds, as ``97.00 EUR, 12.00 USD``.

    beanquery gives every currency of the result a column of its own, padded
    to line up in a table, so a row without one kept that column's comma.
    """
    positions = sorted(value.get_positions(), key=renderer.positionsortkey)
    texts = (renderer.renderers[pos.units.currency].format(pos) for pos in positions)
    return ", ".join(" ".join(text.split()).replace("{ ", "{").replace(" }", "}") for text in texts)


def _install_inventory_format() -> None:
    from beanquery.query_render import InventoryRenderer

    InventoryRenderer.format = _format_inventory


def serve(path: str) -> int:
    """Load ``path`` once, then answer each JSON query line on stdin with a JSON line."""
    from beanquery.shell import BQLShell

    # Only answers may reach the pipe, whatever beancount or a plugin prints.
    answers, sys.stdout = sys.stdout, sys.stderr

    def answer(value: dict) -> None:
        answers.write(json.dumps(value) + "\n")
        answers.flush()

    install()
    _install_inventory_format()
    _begin(path)
    try:
        shell = BQLShell("beancount:" + path, io.StringIO(), False, False, "csv", errors=False)
        table = shell.context.tables["entries"]
        first = _facts(table.entries, shell.context.errors, table.options)
    except Exception as exc:
        answer({"error": f"{type(exc).__name__}: {exc}"})
        return 1
    finally:
        refusals = _end()
    if refusals:
        answer({"error": refusals[0]})
        return 2
    answer(first)
    for line in sys.stdin:
        query = json.loads(line)
        reason = query_refusal(query)
        if reason:
            answer({"error": reason})
            continue
        shell.outfile = io.StringIO()
        try:
            shell.onecmd(query)
        except Exception as exc:
            answer({"error": f"{type(exc).__name__}: {exc}"})
        else:
            # The newlines bean-query's own output has once read as text.
            text = shell.outfile.getvalue().replace("\r\n", "\n").replace("\r", "\n")
            answer({"csv": text})
    return 0


def query_refusal(query: str) -> str | None:
    words = query.replace("(", " ").split()
    if not words or words[0].lower() not in QUERY_STATEMENTS:
        return "only SELECT, BALANCES, JOURNAL and PRINT statements are allowed"
    return None


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] not in ("check", "query", "serve"):
        print("usage: bean_guard.py check|query|serve LEDGER ...", file=sys.stderr)
        return 2
    tool, args = argv[0], argv[1:]
    args[0] = os.path.abspath(args[0])
    if tool == "serve":
        return serve(args[0])
    if tool == "check":
        from beancount.scripts.check import main as command
    else:
        if len(args) < 2 or (reason := query_refusal(args[1])):
            print(reason or "no query given", file=sys.stderr)
            return 2
        from beanquery.shell import main as command

        _install_inventory_format()
    install()
    _begin(args[0])
    try:
        command.main(args=args, prog_name=f"bean-{tool}", standalone_mode=False)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 1
    else:
        code = 0
    refusals = _end()
    if refusals:
        # bean-query reports load errors and still exits 0.
        print(refusals[0], file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
