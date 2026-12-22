"""The name and value rules for a skill plugin's entry point, and where a skill runs.

A plugin registers ``<skill> = "<package>"`` in the ``istota.skills`` entry-point
group. The entry point name is the skill name and the value is one top-level
package (spec: external-skill-packages). The loader validates both with the
functions here, and so does :func:`resolve_unindexed_skill_module`, the
resolver ``skill_client`` uses with no index. That client must not import
``istota.skills``, which is why this is a stdlib-only leaf.

This module and ``skills._loader.resolve_skill_module`` are the only places
that spell a bundled skill's package; ``tests/test_skill_cli_facade.py`` pins
that, so a new dispatch site cannot run a plugin as a module that is not there.

``RESERVED_SKILL_NAMES`` is a literal copy of the scope tokens the room model
withholds by string, held to the constants it copies by
``tests/test_skill_plugins.py``. A plugin taking one of those names would be
withheld on every restricted task along with the scope, and ``room_notes``
would take the ``Channels/<token>`` bind with it.

:func:`check_tree` and ``python -m istota.lib.skill_module check-tree DIR`` are
what ``istota-stack plugins sync`` runs, in its one-shot, on the tree it has
just installed and before that tree becomes the synced one.

:func:`parse_frontmatter` and :func:`env_problem` are here rather than in the
loader so that ``check_tree`` reads a manifest as the loader will.

**The synced tree is on no interpreter's path** (#1257). Discovery reads it by
name (:func:`plugin_entry_points`, :func:`find_plugin_spec`), and only what
runs a plugin adds it to ``sys.path``: a plugin's CLI through the ``run`` verb
:func:`skill_argv` builds, the daemon's hook dispatch through
:func:`add_plugin_path`, and doctor's import probe through ``import``. The web
process loads the skill index and so cannot import a plugin by any name, an
optional import of one of its dependencies included.
"""

import importlib
import importlib.machinery
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import runpy
import sys
from collections.abc import Iterable
from pathlib import Path

logger = logging.getLogger("istota.skills_loader")

#: The entry-point group a plugin registers in.
PLUGIN_GROUP = "istota.skills"

#: This module, as the ``run`` and ``import`` verbs are reached.
_SELF = "istota.lib.skill_module"

#: Where the synced plugins are in the image: `docker-compose.plugins.yml` binds
#: the stack's `plugins/` at `/app/plugins`, held equal by tests/test_docker_plugins.py.
PLUGIN_SITE_DIR = "/app/plugins/installed/site"

#: A skill name: what `cron_loader` accepts in `command: istota-skill <name>`.
SKILL_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")

#: A single top-level package name. No dot: `find_spec("pkg.sub")` executes
#: `pkg/__init__.py`, and discovery must run no plugin code.
MODULE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: A plugin's secret service: what the loader accepts in a plugin manifest and
#: what `credentials.schema.plugin_service_keys` admits to the writable
#: registry. A prefix rather than a denylist, because the registry does not
#: list every service name the code stores under.
PLUGIN_SERVICE_RE = re.compile(r"plugin_[a-z0-9_]+")

#: A key under a plugin's secret service, held by the same two readers. The web
#: writes a secret at `/settings/secrets/<service>/<key>`, where a `/` has no
#: route and a `#` or `?` cuts the key short.
PLUGIN_SECRET_KEY_RE = re.compile(r"[a-z0-9_]+")

#: `rooms.scopes.SYNTHETIC_SCOPES`, `sandbox.user_scope.ROOM_NOTES_WITHHELD`,
#: `user_profiles.CORRESPONDENT_REFUSED_SCOPES`, and `web`.
RESERVED_SKILL_NAMES = frozenset({
    "files", "memory", "recall", "memory_search", "developer", "room_notes", "web",
})


def plugin_name_problem(name: object) -> str | None:
    """``"bad_name"``, ``"reserved_name"`` or ``None`` for an entry point name."""
    if not isinstance(name, str) or SKILL_NAME_RE.fullmatch(name) is None:
        return "bad_name"
    if name in RESERVED_SKILL_NAMES:
        return "reserved_name"
    return None


#: What `site` imports by itself at interpreter start. The tree is on no path
#: at start any more (#1257), but a package of either name would run in every
#: process that had it there, web included (#1238), so the names stay refused.
STARTUP_HOOK_MODULES = frozenset({"sitecustomize", "usercustomize"})


def valid_plugin_value(value: object) -> bool:
    """Whether an entry point value names one top-level package, no attribute,
    and not one the interpreter imports at startup."""
    return (
        isinstance(value, str)
        and MODULE_NAME_RE.fullmatch(value) is not None
        and value not in STARTUP_HOOK_MODULES
    )


def normalize_dist_name(name: str) -> str:
    """A distribution name as PEP 503 compares it: lower case, runs of ``-_.`` as ``-``."""
    return re.sub(r"[-_.]+", "-", name).lower()


def wheel_dist_name(filename: str) -> str | None:
    """The normalized distribution name a wheel's filename carries, or None.

    The name is everything before the first ``-`` (PEP 427 escapes a ``-``
    inside it to ``_``), so a filename with no ``-`` or ending other than
    ``.whl`` names nothing.
    """
    if not filename.endswith(".whl"):
        return None
    head, sep, _ = filename[: -len(".whl")].partition("-")
    if not head or not sep:
        return None
    return normalize_dist_name(head)


def bundled_skill_module(name: str) -> str:
    """The package a bundled skill lives in."""
    return f"istota.skills.{name}"


def _is_istota_module(module: str) -> bool:
    return module.split(".", 1)[0] == "istota"


def add_plugin_path(site_dir: str | None = None) -> None:
    """Append the synced tree to this process's ``sys.path``, once.

    Only for a process that runs plugin code: last, as the `.pth` that used
    to put it on every interpreter's path did, so the venv's modules win.
    """
    path = PLUGIN_SITE_DIR if site_dir is None else site_dir
    if path not in sys.path:
        sys.path.append(path)


def plugin_search_path() -> list[str]:
    """``sys.path`` with the synced tree last, for reading plugins without importing one."""
    if PLUGIN_SITE_DIR in sys.path:
        return list(sys.path)
    return [*sys.path, PLUGIN_SITE_DIR]


def plugin_entry_points() -> list[importlib.metadata.EntryPoint]:
    """The ``istota.skills`` entry points on ``sys.path`` and in the synced tree.

    The first distribution of a normalized name wins, as with
    ``importlib.metadata.entry_points``, so a plugin whose distribution the
    venv already has stays invisible (doctor's wheel comparison reports it).
    Raises when a distribution's metadata cannot be read.
    """
    seen: set[str] = set()
    found = []
    for dist in importlib.metadata.distributions(path=plugin_search_path()):
        # The stdlib's own key, from the folder name: reading every METADATA
        # made each direct `istota-skill` run several times slower.
        name = getattr(dist, "_normalized_name", None) or dist.metadata.get("Name")
        if name:
            key = normalize_dist_name(name)
            if key in seen:
                continue
            seen.add(key)
        found.extend(dist.entry_points.select(group=PLUGIN_GROUP))
    return found


def find_plugin_spec(name: str):  # noqa: ANN201 - a ModuleSpec or None
    """Where ``import name`` would find a plugin's package, the synced tree last.

    A regular package in the tree wins over namespace portions earlier on the
    path, as it does for the ``run`` child, which has the tree last. For a
    top-level name nothing is executed. May raise what ``find_spec`` raises.
    """
    spec = importlib.util.find_spec(name)
    if (spec is None or spec.origin is None) and PLUGIN_SITE_DIR not in sys.path:
        in_tree = importlib.machinery.PathFinder.find_spec(name, [PLUGIN_SITE_DIR])
        if in_tree is not None and in_tree.origin is not None:
            return in_tree
    return spec


def skill_argv(module: str, args: Iterable[str]) -> list[str]:
    """The argv a host-side launcher runs a skill CLI with.

    `-P` keeps the working directory off `sys.path`: the scheduler runs a
    skill job in the temp root, whose entries are per-user directories each
    user's sandbox writes, so a user named after a module could plant it
    (#1063). The proxy and the direct client use it too, so no launcher
    depends on its cwd. A plugin's package runs through this module's ``run``
    verb, which puts the synced tree on the child's path first (#1257).
    """
    if _is_istota_module(module):
        return [sys.executable, "-P", "-m", module, *args]
    return [sys.executable, "-P", "-m", _SELF, "run", PLUGIN_SITE_DIR, module, *args]


def plugin_import_argv(module: str) -> list[str]:
    """The argv that imports a plugin's package with the synced tree on the path, and nothing else."""
    return [sys.executable, "-P", "-m", _SELF, "import", PLUGIN_SITE_DIR, module]


def resolve_unindexed_skill_module(name: str, bundled_dir: Path) -> str:
    """The package that runs skill ``name``, for a caller with no skill index.

    A bundled skill wins, as in the loader. Otherwise exactly one entry point
    of that name in the group, under the loader's name and value rules, names
    the package. Anything else is the bundled spelling, and the subprocess
    reports the missing module itself. Never raises.
    """
    default = bundled_skill_module(name)
    if not isinstance(name, str) or SKILL_NAME_RE.fullmatch(name) is None:
        return default
    try:
        if (bundled_dir / name / "skill.md").is_file():
            return default
    except OSError:
        return default
    if name in RESERVED_SKILL_NAMES:
        return default
    try:
        matches = [ep for ep in plugin_entry_points() if ep.name == name]
    except Exception:
        return default
    # Two distributions claiming one name: picking one would depend on sys.path order.
    if len(matches) != 1 or not valid_plugin_value(matches[0].value):
        return default
    return matches[0].value


#: What an entry of a manifest's `env` may say: `skills._types.EnvSpec`, held to
#: it by tests/test_skills_loader.py.
ENV_SPEC_BOOLEANS = frozenset({
    "sensitive", "by_name", "admin_only", "proxy_only", "gate_has_discovered_calendars",
})
#: The sources `skills._env` resolves, each with the fields it reads nothing without.
ENV_SPEC_SOURCES = {
    "config": ("config_path",), "secret": ("service", "key"),
    "setup_env": (), "template_file": (), "user_id": (),
}
ENV_SPEC_FIELDS = ENV_SPEC_BOOLEANS | {
    "var", "from", "config_path", "when", "template", "user_path_fn", "service", "key", "fallback_var",
}


def env_problem(raw: object) -> str | None:
    """Why a manifest's ``env`` cannot be used, or None; ``[]`` and ``""`` are no env.

    One bad entry refuses the whole value: a misspelled ``sensitive`` read as
    an entry without one would put a credential in the model's environment.
    The answer quotes nothing from the manifest.
    """
    if raw == [] or raw == "":
        return None
    if raw is None:
        return "could not be read"
    if not isinstance(raw, list):
        return "is not a list"
    for number, entry in enumerate(raw, start=1):
        if not isinstance(entry, dict):
            return f"entry {number} is not a JSON object"
        if set(entry) - ENV_SPEC_FIELDS:
            return f"entry {number} has an unknown field"
        for name, value in entry.items():
            if name in ENV_SPEC_BOOLEANS:
                valid = isinstance(value, bool)
            elif name == "when" and isinstance(value, list):
                valid = all(isinstance(path, str) for path in value)
            else:
                valid = value is None or isinstance(value, str)
            if not valid:
                return f"entry {number} has a {name} of the wrong type"
        for name in ("var", "from"):
            if not entry.get(name):
                return f"entry {number} has no {name}"
        if entry["from"] not in ENV_SPEC_SOURCES:
            return f"entry {number} has an unknown from"
        for name in ENV_SPEC_SOURCES[entry["from"]]:
            if not entry.get(name):
                return f"entry {number} has no {name}"
    return None


def _block_items(lines: list[str], idx: int) -> tuple[list[str], int]:
    """The ``- item`` lines from ``idx``, and the index after the last one.

    Goes on past blank lines and comments between items: ending there would
    lose the rest, and a gate such as ``requires_capability`` would open.
    """
    items = []
    end = idx
    while idx < len(lines):
        line = lines[idx].strip()
        idx += 1
        if line.startswith("- "):
            items.append(line[2:].strip().strip("'\""))
            end = idx
        elif line and not line.startswith("#"):
            break
    return items, end


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _goes_on(lines: list[str], idx: int, indent: int) -> bool:
    """Whether the next line with content belongs to the key at ``indent`` above it."""
    for raw_line in lines[idx:]:
        line = raw_line.strip()
        if line and not line.startswith("#"):
            return _indent(raw_line) > indent or line.startswith(("-", "]", "[", "{", "}"))
    return False


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object, refused when a key repeats: ``json`` would keep the last
    one, so two entries run together would lose the first and its mark."""
    entry = dict(pairs)
    if len(entry) != len(pairs):
        raise ValueError("a repeated key")
    return entry


def _env_value(value: str, items: list[str]) -> list | str | None:
    """``env:`` from its inline value or its block items, None when it is no JSON.

    Anything else comes back as it was written, for :func:`env_problem`.
    """
    if value in ("", "''") and not items:
        return ""
    try:
        if value:
            return json.loads(value, object_pairs_hook=_unique_keys)
        return [json.loads(item, object_pairs_hook=_unique_keys) for item in items]
    except (ValueError, RecursionError):
        return None


def parse_frontmatter(md_path: Path) -> dict | None:
    """The YAML frontmatter of a skill.md, or None with none or a parse error.

    A minimal subset: scalars, booleans, lists as ``[a, b, c]`` or one
    ``- item`` per line, and ``env``, whose entries are JSON objects in either
    form of list. An ``env`` that cannot be read in full is None, never the
    part that could, and stays in the result for :func:`env_problem` to refuse.
    """
    if not md_path.exists():
        return None
    try:
        text = md_path.read_text()
    except Exception:
        return None
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end == -1:
        return None
    yaml_text = text[3:end]
    try:
        data = {}
        lines = yaml_text.split("\n")
        idx = 0
        while idx < len(lines):
            raw_line = lines[idx]
            line = raw_line.strip()
            idx += 1
            if not line or line.startswith("#"):
                continue
            colon = line.find(":")
            if colon == -1:
                continue
            key = line[:colon].strip()
            value = line[colon + 1:].strip()
            items = []
            if value == "":
                items, idx = _block_items(lines, idx)
            if key.strip("'\"").lower() == "env":
                # The lines that go on are still read as keys below: a gate such
                # as `admin_only` among them must not be lost with the env.
                whole = "env" not in data and not _goes_on(lines, idx, _indent(raw_line))
                data["env"] = _env_value(value, items) if whole else None
            elif value == "":
                data[key] = items if items else ""
            elif value.lower() == "true":
                data[key] = True
            elif value.lower() == "false":
                data[key] = False
            # Parse inline list: [a, b, c]
            elif value.startswith("[") and value.endswith("]"):
                inner = value[1:-1].strip()
                if not inner:
                    data[key] = []
                # Check if it looks like JSON (contains { })
                elif "{" in inner:
                    data[key] = json.loads(value)
                else:
                    data[key] = [item.strip().strip("'\"") for item in inner.split(",") if item.strip()]
            elif value.startswith("["):
                # Malformed list (unclosed bracket) — skip this field
                logger.warning("Malformed list in frontmatter key %r in %s", key, md_path)
            else:
                data[key] = value.strip("'\"")
        return data if data else None
    except Exception as e:
        logger.warning("Failed to parse frontmatter in %s: %s", md_path, e)
        return None


def _venv_path(site_dir: Path, ignore: Iterable[str]) -> list[str]:
    """``sys.path`` without the tree being checked and the plugin trees in ``ignore``.

    A re-sync installs what the synced tree already holds, and that tree is not
    the venv, wherever it is on the path.
    """
    skip = [str(path) for path in (site_dir, *ignore)]
    return [
        entry for entry in sys.path
        if not any(same_dir(entry or os.curdir, path) for path in skip)
    ]


def same_dir(left: str | os.PathLike, right: str | os.PathLike) -> bool:
    """Whether two names are one directory, asked of the file system.

    False when either is missing. Not a comparison of resolved spellings,
    which `tests/test_confined_file_access.py` refuses in new code.
    """
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError):
        return False


def _package_resolves(name: str, search_path: list[str]) -> bool:
    """Whether ``import name`` would find something other than a namespace portion.

    A namespace portion does not count: a regular package later on the path
    wins over one.
    """
    for finder in sys.meta_path:
        try:
            if finder is importlib.machinery.PathFinder:
                spec = importlib.machinery.PathFinder.find_spec(name, search_path)
            else:
                find_spec = getattr(finder, "find_spec", None)
                spec = find_spec(name, None) if find_spec is not None else None
        except Exception:
            continue
        if spec is not None and spec.origin is not None:
            return True
    return False


def check_tree(site_dir: Path, *, ignore: Iterable[str] = (PLUGIN_SITE_DIR,)) -> list[str]:
    """Why a freshly installed plugin tree must not replace the synced one.

    One line per reason, empty when the tree may go in. Refused: a
    distribution with no ``istota.skills`` entry point (the directory is for
    plugins, not for adding libraries to the daemon), one whose normalized name
    the venv already has, and one whose entry point names a package the venv
    already imports. The plugins directory is appended last on ``sys.path``,
    so in the last two the venv's copy wins and discovery cannot see the
    plugin at all. Also refused: any top-level entry that is neither a
    ``.dist-info`` directory nor a package an entry point names, since the tree
    is on the path of every process that runs a plugin, and a second module
    there would answer any import of its name in the daemon. And a plugin whose
    ``env`` cannot be read (:func:`env_problem`); the loader's rules for what a
    plugin may ask for are not checked here. Never raises.
    """
    site_dir = Path(site_dir)
    if not site_dir.is_dir():
        return [f"{site_dir}: not a directory"]
    search_path = _venv_path(site_dir, ignore)
    try:
        installed = {
            normalize_dist_name(name)
            for dist in importlib.metadata.distributions(path=search_path)
            if (name := dist.metadata.get("Name"))
        }
    except Exception as exc:
        return [f"{site_dir}: the venv's distributions could not be read ({type(exc).__name__})"]
    reasons = []
    packages = set()
    for dist_info in sorted(site_dir.glob("*.dist-info")):
        dist = importlib.metadata.PathDistribution(dist_info)
        try:
            name = dist.metadata.get("Name")
            entry_points = list(dist.entry_points.select(group=PLUGIN_GROUP))
        except Exception as exc:
            reasons.append(f"{dist_info.name}: unreadable metadata ({type(exc).__name__})")
            continue
        if not name:
            reasons.append(f"{dist_info.name}: no distribution name in its metadata")
            continue
        if not entry_points:
            reasons.append(f"{name}: declares no {PLUGIN_GROUP} entry point; plugins/src/ is for skill plugins alone")
            continue
        if normalize_dist_name(name) in installed:
            reasons.append(f"{name}: the image's venv already has a distribution of this name, which would hide this one")
        for ep in entry_points:
            if not valid_plugin_value(ep.value):
                continue
            packages.add(ep.value)
            if _package_resolves(ep.value, search_path):
                reasons.append(
                    f"{name}: entry point {ep.name} names {ep.value}, which the image's venv already imports"
                    " and which would hide this one"
                )
            manifest = parse_frontmatter(site_dir / ep.value / "skill.md")
            problem = env_problem(manifest.get("env", [])) if manifest else None
            if problem is not None:
                reasons.append(f"{name}: entry point {ep.name}: env in {ep.value}/skill.md {problem}")
    try:
        entries = sorted(site_dir.iterdir())
    except OSError as exc:
        return [*reasons, f"{site_dir}: could not be listed ({type(exc).__name__})"]
    for entry in entries:
        is_dir = entry.is_dir() and not entry.is_symlink()
        if is_dir and (entry.name.endswith(".dist-info") or entry.name in packages):
            continue
        reasons.append(
            f"{entry.name}: not a plugin's package or its metadata; a plugin wheel puts one package"
            " at the top level and nothing else (no second module, sitecustomize.py, .pth file or script)"
        )
    return reasons


_USAGE = (
    "usage: python -m istota.lib.skill_module check-tree DIR\n"
    "       python -m istota.lib.skill_module run SITE_DIR MODULE [ARG...]\n"
    "       python -m istota.lib.skill_module import SITE_DIR MODULE"
)


def main(argv: list[str]) -> int:
    verb = argv[0] if argv else ""
    if verb == "check-tree" and len(argv) == 2:
        reasons = check_tree(Path(argv[1]))
        for reason in reasons:
            print(reason, file=sys.stderr)
        return 1 if reasons else 0
    if verb in ("run", "import") and len(argv) >= 3 and (verb == "run" or len(argv) == 3):
        module = argv[2]
        if not valid_plugin_value(module):
            print(f"{module!r} is not one top-level package name", file=sys.stderr)
            return 64
        add_plugin_path(argv[1])
        if verb == "import":
            importlib.import_module(module)
            return 0
        sys.argv = [module, *argv[3:]]
        runpy.run_module(module, run_name="__main__", alter_sys=True)
        return 0
    print(_USAGE, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
